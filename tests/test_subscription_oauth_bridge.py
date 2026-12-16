"""End-to-end tests for #661 PR-4: OAuth sign-in, account management, and routing bridge.

Exercises a real loopback fake CLIProxyAPI v8 HTTP server (``/v8/management/*``
and ``/v1/*``) with isolated app data:
- Browser callback OAuth sign-in, status polling, automatic ``acct_<id>`` prefix
  binding, and OS permission tightening
- Device-code OAuth sign-in (Copilot / Kimi) and polling / cancellation
- Multi-account exact per-account prefix routing on the same provider
- ``translation`` and ``cleaner`` (统一与复核) support; ``image`` strictly cloud-only
- Token-expired active refresh (at route resolve and mid-run HTTP 401)
- Unrecoverable token expiry / quota exhaustion failover to a backup API-key connection
- Sign-out removing proxy credential and unbinding local settings connections
- Strict secret redaction (no management secret, local API key, or OAuth tokens in logs/responses)
- Byte-identical API-key fake-model translation output
"""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from loguru import logger

from api.app import create_app
from core import subscription_accounts, subscription_auth_store, subscription_proxy
from core.connectivity_check import check_connectivity
from core.engine_dispatcher import build_engine, build_role_engine, is_local_engine_name
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_TRANSLATION,
    ModelCapabilityError,
    add_role_connection,
    resolve_effective_model_config,
    settings_for_text_role,
)
from core.subscription_accounts import (
    SubscriptionAccountService,
    SubscriptionQuotaBlockedError,
    SubscriptionReauthRequiredError,
    make_account_prefix,
)
from core.subscription_proxy import ProxyEndpoint
from core.text_transport import clear_protocol_cache
from settings import AppSettings, load_settings, save_connection_key, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase


@pytest.fixture(autouse=True)
def _subscription_switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # 这些用例测订阅登录本身，打开开关（默认关，关时的行为见 test_subscription_flag.py）。
    monkeypatch.setenv("TRANSLATOR_ENABLE_SUBSCRIPTION", "1")


class _FakeCLIProxyState:
    """In-memory state backing the fake CLIProxyAPI v8 loopback HTTP server."""

    def __init__(
        self,
        *,
        auth_dir: Path,
        management_secret: str = "mgmt-secret-super-sensitive-998877",
        api_key: str = "local-proxy-apikey-super-sensitive-445566",
    ) -> None:
        self.auth_dir = auth_dir
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        self.management_secret = management_secret
        self.api_key = api_key
        self.lock = threading.Lock()
        self.sessions: dict[str, dict[str, Any]] = {}
        self.credentials: dict[str, dict[str, Any]] = {}
        self.models_by_name: dict[str, list[str]] = {}
        self.refresh_behavior: dict[str, str] = {}
        self.refresh_calls: list[str] = []
        self.patch_calls: list[dict[str, Any]] = []
        self.delete_calls: list[str] = []
        self.chat_requests: list[dict[str, Any]] = []
        self.fail_next_chat_401: dict[str, int] = {}
        self.echo_secret_on_error: bool = False
        self._seq = 0

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def add_credential(
        self,
        *,
        name: str,
        provider: str,
        email: str,
        account_type: str = "Plus",
        prefix: str = "",
        models: list[str] | None = None,
        status: str = "active",
        status_message: str = "",
        requires_sign_in: bool = False,
        quota_blocked: bool = False,
        recovery_stage: str = "healthy",
        renewal_state: str = "fresh",
        access_token_expires_at: str = "",
        next_retry_after: str = "",
        disabled: bool = False,
    ) -> dict[str, Any]:
        # Write a real auth file in isolated auth_dir with loose perms first so
        # tests verify our code tightens it to 0o600.
        auth_file = self.auth_dir / name
        file_payload = {
            "provider": provider,
            "email": email,
            "access_token": f"eyJ-fake-access-token-{name}",
            "refresh_token": f"rt-fake-refresh-token-{name}",
            "prefix": prefix,
        }
        auth_file.write_text(json.dumps(file_payload), encoding="utf-8")
        if os.name != "nt":
            auth_file.chmod(0o644)

        entry = {
            "id": name,
            "name": name,
            "provider": provider,
            "oauth_provider": provider,
            "email": email,
            "label": email,
            "account_type": account_type,
            "prefix": prefix,
            "status": status,
            "status_message": status_message,
            "disabled": disabled,
            "unavailable": status != "active" or quota_blocked or requires_sign_in,
            "requires_sign_in": requires_sign_in,
            "quota_blocked": quota_blocked,
            "recovery_stage": recovery_stage,
            "renewal_state": renewal_state,
            "access_token_expires_at": access_token_expires_at,
            "next_retry_after": next_retry_after,
            "source": "file",
            "path": str(auth_file),
            "success": 0,
            "failed": 0,
        }
        with self.lock:
            self.credentials[name] = entry
            self.models_by_name[name] = list(models or ["gpt-6.1-sol", "gpt-5-mini"])
        return entry


class _FakeCLIProxyServer:
    """Real loopback HTTP server simulating CLIProxyAPI v8 + optional backup cloud server."""

    def __init__(self, state: _FakeCLIProxyState) -> None:
        self.state = state
        self._server = self._build_server()
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    @property
    def endpoint(self) -> ProxyEndpoint:
        base_url = f"http://127.0.0.1:{self.port}"
        return ProxyEndpoint(
            base_url=base_url,
            port=self.port,
            api_base_url=f"{base_url}/v1",
            management_base_url=f"{base_url}/v8/management",
            api_key=self.state.api_key,
            management_secret=self.state.management_secret,
            pid=os.getpid(),
            auth_dir=self.state.auth_dir,
        )

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def _build_server(self) -> socketserver.ThreadingTCPServer:
        state = self.state

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                return json.loads(raw.decode("utf-8")) if raw else {}

            def _require_management_key(self) -> bool:
                provided = self.headers.get("X-Management-Key") or ""
                if provided != state.management_secret:
                    self._send_json(401, {"error": "invalid management key"})
                    return False
                return True

            def _require_api_key(self) -> bool:
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {state.api_key}":
                    self._send_json(401, {"error": "invalid api key"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)

                if path == "/healthz":
                    self._send_json(200, {"status": "ok"})
                    return

                if path == "/v8/management/credentials":
                    if not self._require_management_key():
                        return
                    with state.lock:
                        files = [dict(item) for item in state.credentials.values()]
                    self._send_json(200, {"observed_at": datetime.now(timezone.utc).isoformat(), "files": files})
                    return

                if path == "/v8/management/credentials/models":
                    if not self._require_management_key():
                        return
                    name = (query.get("name") or [""])[0]
                    with state.lock:
                        models = list(state.models_by_name.get(name, []))
                    self._send_json(200, {"models": [{"id": m} for m in models]})
                    return

                if path == "/v8/management/oauth/status":
                    if not self._require_management_key():
                        return
                    oauth_state = (query.get("state") or [""])[0]
                    with state.lock:
                        session = state.sessions.get(oauth_state)
                        if session is None:
                            self._send_json(200, {"status": "error", "error": "unknown or expired state"})
                            return
                        if session["status"] == "device_auto_approve_on_second_poll":
                            session["polls"] += 1
                            if session["polls"] >= 2:
                                provider = session["provider"]
                                seq = state.next_seq()
                                name = f"{provider}-device-{seq}.json"
                                email = f"{provider}-user-{seq}@example.com"
                                state.lock.release()
                                try:
                                    state.add_credential(
                                        name=name,
                                        provider=provider,
                                        email=email,
                                        account_type="Pro",
                                        models=[f"{provider}-model-a", f"{provider}-model-b"],
                                    )
                                finally:
                                    state.lock.acquire()
                                session["status"] = "ok"
                                session["auth_id"] = name
                            else:
                                self._send_json(200, {"status": "wait"})
                                return
                        if session["status"] == "wait":
                            self._send_json(200, {"status": "wait"})
                            return
                        if session["status"] == "error":
                            self._send_json(200, {"status": "error", "error": session.get("error", "failed")})
                            return
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "auth_id": session.get("auth_id", ""),
                                "saved": True,
                                "adopted": True,
                                "requires_sign_in": False,
                            },
                        )
                    return

                if path == "/v1/models":
                    if not self._require_api_key():
                        return
                    data: list[dict[str, str]] = []
                    with state.lock:
                        for name, cred in state.credentials.items():
                            prefix = cred.get("prefix") or ""
                            for m in state.models_by_name.get(name, []):
                                data.append({"id": f"{prefix}/{m}" if prefix else m})
                    self._send_json(200, {"object": "list", "data": data})
                    return

                self._send_json(404, {"error": f"not found: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                body = self._read_json()

                if path == "/v8/management/oauth/auth-url":
                    if not self._require_management_key():
                        return
                    provider = str(body.get("provider") or "").strip().lower()
                    seq = state.next_seq()
                    oauth_state = f"st-{provider}-{seq}"
                    is_device = provider in {"copilot", "kimi"}
                    with state.lock:
                        state.sessions[oauth_state] = {
                            "provider": provider,
                            "status": "device_auto_approve_on_second_poll" if is_device else "wait",
                            "polls": 0,
                            "target_auth_id": str(body.get("target_auth_id") or ""),
                            "auth_id": "",
                        }
                    if is_device:
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "state": oauth_state,
                                "flow": "device",
                                "url": f"https://auth.example.test/{provider}/device",
                                "user_code": f"ABCD-{seq:04d}",
                                "expires_in": 900,
                            },
                        )
                    else:
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "state": oauth_state,
                                "url": f"https://auth.example.test/{provider}/authorize?state={oauth_state}",
                            },
                        )
                    return

                if path == "/v8/management/oauth/callback":
                    if not self._require_management_key():
                        return
                    oauth_state = str(body.get("state") or "").strip()
                    code = str(body.get("code") or "").strip()
                    redirect_url = str(body.get("redirect_url") or "").strip()
                    if redirect_url and not oauth_state:
                        qs = parse_qs(urlsplit(redirect_url).query)
                        oauth_state = (qs.get("state") or [""])[0]
                        code = code or (qs.get("code") or [""])[0]
                    with state.lock:
                        session = state.sessions.get(oauth_state)
                        if session is None:
                            self._send_json(400, {"status": "error", "error": "unknown state"})
                            return
                        provider = session["provider"]
                        if body.get("error"):
                            session["status"] = "error"
                            session["error"] = str(body["error"])
                            self._send_json(200, {"status": "ok"})
                            return
                        if not code:
                            self._send_json(400, {"status": "error", "error": "missing code"})
                            return
                        target_auth_id = session.get("target_auth_id") or ""
                        seq = state.next_seq()
                        name = target_auth_id or f"{provider}-user-{seq}.json"
                        email = f"{provider}-{code}@example.com"
                    existing_prefix = ""
                    with state.lock:
                        if name in state.credentials:
                            existing_prefix = str(state.credentials[name].get("prefix") or "")
                    state.add_credential(
                        name=name,
                        provider=provider,
                        email=email,
                        account_type="Plus",
                        prefix=existing_prefix,
                        models=[f"{provider}-model-1", f"{provider}-model-2"],
                    )
                    with state.lock:
                        session["status"] = "ok"
                        session["auth_id"] = name
                    self._send_json(200, {"status": "ok"})
                    return

                if path == "/v8/management/credentials/refresh":
                    if not self._require_management_key():
                        return
                    name = str(body.get("name") or "").strip()
                    with state.lock:
                        state.refresh_calls.append(name)
                        cred = state.credentials.get(name)
                        if cred is None:
                            self._send_json(404, {"ok": False, "error": "auth file not found"})
                            return
                        behavior = state.refresh_behavior.get(name, "succeed")
                        if behavior == "fail":
                            cred["requires_sign_in"] = True
                            cred["status"] = "error"
                            cred["status_message"] = "invalid_grant: refresh token revoked"
                            cred["unavailable"] = True
                            err_msg = "invalid_grant: refresh token revoked"
                            if state.echo_secret_on_error:
                                err_msg += (
                                    f" X-Management-Key={state.management_secret}"
                                    f" access_token=eyJ-leaked-secret"
                                    f" refresh_token=rt-leaked-secret"
                                )
                            self._send_json(500, {"ok": False, "error": err_msg})
                            return
                        if behavior == "still_requires_sign_in":
                            cred["requires_sign_in"] = True
                            cred["status"] = "error"
                            cred["status_message"] = "requires_sign_in"
                            self._send_json(200, {"ok": True, "auth": dict(cred)})
                            return
                        # Successful refresh
                        cred["requires_sign_in"] = False
                        cred["status"] = "active"
                        cred["status_message"] = ""
                        cred["unavailable"] = False
                        cred["renewal_state"] = "fresh"
                        cred["access_token_expires_at"] = (
                            datetime.now(timezone.utc) + timedelta(hours=1)
                        ).isoformat()
                        cred["last_refresh"] = datetime.now(timezone.utc).isoformat()
                        state.fail_next_chat_401[name] = 0
                        self._send_json(200, {"ok": True, "auth": dict(cred)})
                    return

                if path == "/v1/chat/completions":
                    if not self._require_api_key():
                        return
                    requested_model = str(body.get("model") or "").strip()
                    messages = body.get("messages") or []
                    user_text = str(messages[-1].get("content") or "") if messages else ""
                    with state.lock:
                        state.chat_requests.append(
                            {
                                "model": requested_model,
                                "auth_header": self.headers.get("Authorization") or "",
                                "user_text": user_text,
                            }
                        )
                        if "/" not in requested_model:
                            self._send_json(400, {"error": {"message": "missing account prefix"}})
                            return
                        prefix, inner_model = requested_model.split("/", 1)
                        matched_name = ""
                        matched_cred: dict[str, Any] | None = None
                        for cname, cred in state.credentials.items():
                            if cred.get("prefix") == prefix:
                                matched_name = cname
                                matched_cred = cred
                                break
                        if matched_cred is None:
                            self._send_json(404, {"error": {"message": f"unknown prefix {prefix}"}})
                            return
                        if state.fail_next_chat_401.get(matched_name, 0) > 0:
                            state.fail_next_chat_401[matched_name] -= 1
                            matched_cred["failed"] += 1
                            self._send_json(
                                401,
                                {"error": {"message": "token expired: access token needs refresh"}},
                            )
                            return
                        if matched_cred.get("requires_sign_in"):
                            matched_cred["failed"] += 1
                            self._send_json(
                                401,
                                {"error": {"message": "invalid_grant: requires_sign_in"}},
                            )
                            return
                        if matched_cred.get("quota_blocked"):
                            matched_cred["failed"] += 1
                            self._send_json(
                                429,
                                {"error": {"message": "usage_limit_reached: quota_blocked"}},
                            )
                            return
                        matched_cred["success"] += 1
                        email = matched_cred.get("email") or matched_name

                    if "connectivity-probe" in user_text:
                        reply = json.dumps([{"id": "connectivity-probe", "suggested": "混凝土"}])
                    elif "只回复 OK" in user_text:
                        reply = "OK"
                    else:
                        reply = f"[{email}|{inner_model}] translated"
                    self._send_json(
                        200,
                        {
                            "id": "chatcmpl-fake-sub",
                            "object": "chat.completion",
                            "model": requested_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": reply},
                                    "finish_reason": "stop",
                                }
                            ],
                        },
                    )
                    return

                self._send_json(404, {"error": f"not found: {path}"})

            def do_PATCH(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                body = self._read_json()
                if path == "/v8/management/credentials/fields":
                    if not self._require_management_key():
                        return
                    name = str(body.get("name") or "").strip()
                    prefix = str(body.get("prefix") or "").strip()
                    with state.lock:
                        state.patch_calls.append({"name": name, "prefix": prefix})
                        cred = state.credentials.get(name)
                        if cred is None:
                            self._send_json(404, {"error": "auth file not found"})
                            return
                        cred["prefix"] = prefix
                    auth_file = state.auth_dir / name
                    if auth_file.is_file():
                        data = json.loads(auth_file.read_text(encoding="utf-8"))
                        data["prefix"] = prefix
                        auth_file.write_text(json.dumps(data), encoding="utf-8")
                    self._send_json(200, {"status": "ok"})
                    return
                self._send_json(404, {"error": f"not found: {path}"})

            def do_DELETE(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                if path == "/v8/management/oauth/session":
                    if not self._require_management_key():
                        return
                    oauth_state = (query.get("state") or [""])[0]
                    with state.lock:
                        existed = state.sessions.pop(oauth_state, None) is not None
                    self._send_json(200, {"status": "ok", "cancelled": existed})
                    return
                if path == "/v8/management/credentials":
                    if not self._require_management_key():
                        return
                    name = (query.get("name") or [""])[0]
                    with state.lock:
                        state.delete_calls.append(name)
                        existed = state.credentials.pop(name, None) is not None
                        state.models_by_name.pop(name, None)
                    auth_file = state.auth_dir / name
                    auth_file.unlink(missing_ok=True)
                    self._send_json(200 if existed else 404, {"status": "ok" if existed else "not_found"})
                    return
                self._send_json(404, {"error": f"not found: {path}"})

        class _ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        return _ReusableThreadingTCPServer(("127.0.0.1", 0), Handler)


class _FakeCloudBackupServer:
    """Minimal loopback OpenAI-compatible server used as failover backup connection."""

    def __init__(self, expected_api_key: str = "sk-backup-cloud-key-12345") -> None:
        self.expected_api_key = expected_api_key
        self.requests: list[dict[str, Any]] = []
        self._server = self._build_server()
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def _build_server(self) -> socketserver.ThreadingTCPServer:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {parent.expected_api_key}":
                    raw = json.dumps({"error": {"message": "invalid backup key"}}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                parent.requests.append({"model": body.get("model", ""), "path": self.path})
                reply = f"[backup-cloud|{body.get('model', '')}] translated"
                raw = json.dumps(
                    {
                        "id": "chatcmpl-backup",
                        "object": "chat.completion",
                        "model": body.get("model", ""),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": reply},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        class _ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        return _ReusableThreadingTCPServer(("127.0.0.1", 0), Handler)


class SubscriptionOAuthBridgeTests(IsolatedAppDataTestCase):
    """End-to-end PR-4 tests against a real loopback fake CLIProxyAPI server."""

    def setUp(self) -> None:
        super().setUp()
        clear_protocol_cache()
        self.auth_dir = subscription_auth_store.ensure_subscription_auth_dir()
        self.proxy_state = _FakeCLIProxyState(auth_dir=self.auth_dir)
        self.proxy_server = _FakeCLIProxyServer(self.proxy_state)
        self.service = SubscriptionAccountService(
            endpoint_provider=lambda: self.proxy_server.endpoint,
            running_endpoint_provider=lambda: self.proxy_server.endpoint,
        )
        self._service_patch = patch.object(
            subscription_accounts,
            "_DEFAULT_SERVICE",
            self.service,
        )
        self._proxy_status_patch = patch.object(
            subscription_proxy,
            "proxy_status",
            return_value={
                "running": True,
                "healthy": True,
                "port": self.proxy_server.port,
                "pid": os.getpid(),
                "started_at": time.time(),
                "proxy_configured": False,
            },
        )
        self._service_patch.start()
        self._proxy_status_patch.start()
        self.app = create_app()
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self._proxy_status_patch.stop()
        self._service_patch.stop()
        self.proxy_server.close()
        clear_protocol_cache()
        super().tearDown()

    def test_browser_oauth_callback_prefix_binding_and_permissions(self) -> None:
        # Providers catalog & risk acknowledgement
        providers_resp = self.client.get("/api/subscriptions/providers")
        self.assertEqual(providers_resp.status_code, 200)
        providers_data = providers_resp.json()
        provider_ids = [item["id"] for item in providers_data["providers"]]
        self.assertEqual(provider_ids, ["codex", "kimi", "copilot", "claude", "antigravity"])
        self.assertFalse(providers_data["risk_ack"]["acknowledged"])

        ack_resp = self.client.post("/api/subscriptions/risk-ack")
        self.assertEqual(ack_resp.status_code, 200)
        self.assertTrue(ack_resp.json()["acknowledged"])
        self.assertTrue(load_settings().subscription_risk_ack.acknowledged)

        # Start browser OAuth flow for codex
        start_resp = self.client.post("/api/subscriptions/oauth/start", json={"provider": "codex"})
        self.assertEqual(start_resp.status_code, 200)
        started = start_resp.json()
        self.assertEqual(started["provider"], "codex")
        self.assertEqual(started["flow"], "browser")
        self.assertIn("authorize?state=", started["auth_url"])
        state = started["state"]

        # Poll before callback -> wait
        wait_resp = self.client.get("/api/subscriptions/oauth/status", params={"state": state})
        self.assertEqual(wait_resp.status_code, 200)
        self.assertEqual(wait_resp.json()["status"], "wait")

        # Simulate browser OAuth callback
        cb_resp = self.client.post(
            "/api/subscriptions/oauth/callback",
            json={"provider": "codex", "state": state, "code": "alice-code"},
        )
        self.assertEqual(cb_resp.status_code, 200)
        self.assertTrue(cb_resp.json()["ok"])

        # Poll after callback -> ok, prefix automatically bound, models fetched
        done_resp = self.client.get("/api/subscriptions/oauth/status", params={"state": state})
        self.assertEqual(done_resp.status_code, 200)
        done = done_resp.json()
        self.assertEqual(done["status"], "ok")
        account = done["account"]
        self.assertIsNotNone(account)
        self.assertEqual(account["provider"], "codex")
        self.assertTrue(account["prefix"].startswith("acct_"))
        self.assertEqual(account["account_id"], account["prefix"])
        self.assertEqual(done["models"], ["codex-model-1", "codex-model-2"])
        self.assertEqual(len(self.proxy_state.patch_calls), 1)
        self.assertEqual(self.proxy_state.patch_calls[0]["prefix"], account["prefix"])

        # Auth file permissions tightened to 0o600 on POSIX
        if os.name != "nt":
            auth_file = self.auth_dir / account["name"]
            self.assertEqual(stat.S_IMODE(auth_file.stat().st_mode), 0o600)

        # Status query route returns live account & usage info
        status_resp = self.client.get(f"/api/subscriptions/accounts/{account['account_id']}/status")
        self.assertEqual(status_resp.status_code, 200)
        self.assertEqual(status_resp.json()["account"]["prefix"], account["prefix"])
        self.assertEqual(status_resp.json()["usage"]["requests_total"], 0)

    def test_device_code_oauth_polling_and_session_cancel(self) -> None:
        # Copilot device-code flow
        start_resp = self.client.post("/api/subscriptions/oauth/start", json={"provider": "copilot"})
        self.assertEqual(start_resp.status_code, 200)
        started = start_resp.json()
        self.assertEqual(started["flow"], "device")
        self.assertTrue(started["user_code"].startswith("ABCD-"))
        self.assertEqual(started["expires_in"], 900)
        state = started["state"]

        # First poll returns wait
        poll1 = self.client.get("/api/subscriptions/oauth/status", params={"state": state})
        self.assertEqual(poll1.status_code, 200)
        self.assertEqual(poll1.json()["status"], "wait")

        # Second poll succeeds and binds prefix
        poll2 = self.client.get("/api/subscriptions/oauth/status", params={"state": state})
        self.assertEqual(poll2.status_code, 200)
        done = poll2.json()
        self.assertEqual(done["status"], "ok")
        self.assertEqual(done["account"]["provider"], "copilot")
        self.assertTrue(done["account"]["prefix"].startswith("acct_"))
        self.assertEqual(done["models"], ["copilot-model-a", "copilot-model-b"])

        # Kimi device-code flow + cancel
        kimi_start = self.client.post("/api/subscriptions/oauth/start", json={"provider": "kimi"})
        self.assertEqual(kimi_start.status_code, 200)
        self.assertEqual(kimi_start.json()["flow"], "device")
        kimi_state = kimi_start.json()["state"]

        cancel_resp = self.client.delete(
            "/api/subscriptions/oauth/session",
            params={"state": kimi_state},
        )
        self.assertEqual(cancel_resp.status_code, 200)
        self.assertTrue(cancel_resp.json()["cancelled"])

    def test_exact_per_account_prefix_routing_for_two_accounts_same_provider(self) -> None:
        cred_a = self.proxy_state.add_credential(
            name="codex-alice.json",
            provider="codex",
            email="alice@example.com",
            models=["gpt-6.1-sol"],
        )
        cred_b = self.proxy_state.add_credential(
            name="codex-bob.json",
            provider="codex",
            email="bob@example.com",
            models=["gpt-6.1-sol"],
        )
        bound_a = self.service.bind_account_prefix(cred_a["id"])
        bound_b = self.service.bind_account_prefix(cred_b["id"])
        self.assertNotEqual(bound_a.prefix, bound_b.prefix)

        # Create two subscription connections on translation role via API
        r1 = self.client.post(
            "/api/models/roles/translation/connections",
            json={
                "label": "Alice ChatGPT",
                "connection_mode": "subscription",
                "sub_provider": "codex",
                "sub_account_id": bound_a.account_id,
                "sub_account_label": bound_a.display_label,
                "sub_max_concurrency": 10,
                "model": "gpt-6.1-sol",
            },
        )
        self.assertEqual(r1.status_code, 200)
        r2 = self.client.post(
            "/api/models/roles/translation/connections",
            json={
                "label": "Bob ChatGPT",
                "connection_mode": "subscription",
                "sub_provider": "codex",
                "sub_account_id": bound_b.account_id,
                "sub_account_label": bound_b.display_label,
                "sub_max_concurrency": 25,
                "model": "gpt-6.1-sol",
            },
        )
        self.assertEqual(r2.status_code, 200)
        conns = r2.json()["connections"]
        conn_a_id = next(c["id"] for c in conns if c["label"] == "Alice ChatGPT")
        conn_b_id = next(c["id"] for c in conns if c["label"] == "Bob ChatGPT")

        settings = load_settings()
        engine_a = build_engine(settings_for_text_role(settings, ROLE_TRANSLATION, connection_id=conn_a_id))
        engine_b = build_engine(settings_for_text_role(settings, ROLE_TRANSLATION, connection_id=conn_b_id))

        self.assertFalse(is_local_engine_name(engine_a.engine_name))
        self.assertEqual(engine_a.engine_name, "subscription/codex/gpt-6.1-sol")
        self.assertEqual(engine_b.engine_name, "subscription/codex/gpt-6.1-sol")

        out_a = engine_a.chat("sys", "hello")
        out_b = engine_b.chat("sys", "hello")
        self.assertEqual(out_a, "[alice@example.com|gpt-6.1-sol] translated")
        self.assertEqual(out_b, "[bob@example.com|gpt-6.1-sol] translated")

        self.assertEqual(len(self.proxy_state.chat_requests), 2)
        self.assertEqual(self.proxy_state.chat_requests[0]["model"], f"{bound_a.prefix}/gpt-6.1-sol")
        self.assertEqual(self.proxy_state.chat_requests[1]["model"], f"{bound_b.prefix}/gpt-6.1-sol")
        self.assertEqual(
            self.proxy_state.chat_requests[0]["auth_header"],
            f"Bearer {self.proxy_state.api_key}",
        )

    def test_roles_boundary_text_and_cleaner_allowed_image_strictly_cloud_only(self) -> None:
        cred = self.proxy_state.add_credential(
            name="claude-alice.json",
            provider="claude",
            email="alice-claude@example.com",
            models=["claude-sonnet-4-6"],
        )
        bound = self.service.bind_account_prefix(cred["id"])

        roles_resp = self.client.get("/api/models/roles")
        self.assertEqual(roles_resp.status_code, 200)
        roles = roles_resp.json()["roles"]
        self.assertTrue(roles[ROLE_TRANSLATION]["supports_subscription"])
        self.assertTrue(roles[ROLE_CLEANER]["supports_subscription"])
        self.assertFalse(roles[ROLE_IMAGE]["supports_subscription"])

        # Image role must reject subscription mode on create & role update
        img_create = self.client.post(
            "/api/models/roles/image/connections",
            json={
                "connection_mode": "subscription",
                "sub_provider": "claude",
                "sub_account_id": bound.account_id,
                "model": "claude-sonnet-4-6",
            },
        )
        self.assertEqual(img_create.status_code, 422)

        img_update = self.client.put(
            "/api/models/roles/image",
            json={
                "mode": "subscription",
                "sub_provider": "claude",
                "sub_account_id": bound.account_id,
                "model": "claude-sonnet-4-6",
            },
        )
        self.assertEqual(img_update.status_code, 422)

        # Direct build_engine guard rejects image role
        img_settings = AppSettings()
        img_settings.engine.mode = "subscription"
        img_settings.engine.connections[0].connection_mode = "subscription"
        img_settings.engine.connections[0].sub_provider = "claude"
        img_settings.engine.connections[0].sub_account_id = bound.account_id
        img_settings.engine.connections[0].sub_model = "claude-sonnet-4-6"
        img_settings.engine.connections[0].model = "claude-sonnet-4-6"
        img_settings._runtime_model_role = ROLE_IMAGE
        with self.assertRaises(ModelCapabilityError):
            build_engine(img_settings)

        # Cleaner (统一与复核) supports subscription: catalog + connectivity check
        cleaner_put = self.client.put(
            "/api/models/roles/cleaner",
            json={
                "source_role": "independent",
                "mode": "subscription",
                "sub_provider": "claude",
                "sub_account_id": bound.account_id,
                "sub_account_label": bound.display_label,
                "sub_max_concurrency": 12,
                "model": "claude-sonnet-4-6",
            },
        )
        self.assertEqual(cleaner_put.status_code, 200)
        cleaner_role = cleaner_put.json()
        self.assertEqual(cleaner_role["mode"], "subscription")
        self.assertEqual(cleaner_role["sub_account_id"], bound.account_id)
        self.assertEqual(cleaner_role["sub_max_concurrency"], 12)

        cat_resp = self.client.post("/api/models/catalog/cleaner", json={"refresh": True})
        self.assertEqual(cat_resp.status_code, 200)
        self.assertTrue(cat_resp.json()["ok"])
        self.assertEqual(cat_resp.json()["models"], ["claude-sonnet-4-6"])

        conn_resp = self.client.post("/api/models/connectivity/cleaner", json={})
        self.assertEqual(conn_resp.status_code, 200)
        self.assertTrue(conn_resp.json()["ok"])

        # Translation connectivity check also works
        tr_put = self.client.put(
            "/api/models/roles/translation",
            json={
                "source_role": "independent",
                "mode": "subscription",
                "sub_provider": "claude",
                "sub_account_id": bound.account_id,
                "model": "claude-sonnet-4-6",
            },
        )
        self.assertEqual(tr_put.status_code, 200)
        tr_check = check_connectivity(load_settings(), role=ROLE_TRANSLATION)
        self.assertTrue(tr_check.ok)
        self.assertEqual(tr_check.model, "claude-sonnet-4-6")

    def test_token_expired_refresh_at_resolve_and_mid_run_401(self) -> None:
        expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        cred = self.proxy_state.add_credential(
            name="codex-expiring.json",
            provider="codex",
            email="refresh-ok@example.com",
            prefix=make_account_prefix("codex-expiring.json"),
            models=["gpt-6.1-sol"],
            access_token_expires_at=expired_iso,
            renewal_state="expired",
        )
        prefix = cred["prefix"]

        settings = load_settings()
        sub_conn = add_role_connection(
            settings,
            ROLE_TRANSLATION,
            label="Expiring Sub",
            connection_mode="subscription",
            sub_provider="codex",
            sub_account_id=prefix,
            model="gpt-6.1-sol",
        )
        save_settings(settings)

        # Case 1: expired at build_engine -> automatically refreshed once before dialing
        engine = build_engine(settings_for_text_role(load_settings(), ROLE_TRANSLATION, connection_id=sub_conn.id))
        self.assertEqual(self.proxy_state.refresh_calls, ["codex-expiring.json"])
        self.assertEqual(engine.chat("sys", "hello"), "[refresh-ok@example.com|gpt-6.1-sol] translated")

        # Case 2: expires mid-run (first /v1/chat/completions returns HTTP 401) -> refreshes & retries
        self.proxy_state.fail_next_chat_401["codex-expiring.json"] = 1
        out = engine.chat("sys", "second call")
        self.assertEqual(out, "[refresh-ok@example.com|gpt-6.1-sol] translated")
        self.assertEqual(len(self.proxy_state.refresh_calls), 2)

    def test_token_expiry_refresh_failure_and_quota_blocked_failover_to_backup(self) -> None:
        backup = _FakeCloudBackupServer()
        try:
            # 1. Expired subscription whose refresh fails -> fails over to backup Cloud API
            cred = self.proxy_state.add_credential(
                name="codex-revoked.json",
                provider="codex",
                email="revoked@example.com",
                prefix=make_account_prefix("codex-revoked.json"),
                models=["gpt-6.1-sol"],
                requires_sign_in=True,
                status="error",
                status_message="token expired",
            )
            self.proxy_state.refresh_behavior["codex-revoked.json"] = "fail"

            settings = load_settings()
            sub_conn = add_role_connection(
                settings,
                ROLE_TRANSLATION,
                label="Revoked Sub",
                connection_mode="subscription",
                sub_provider="codex",
                sub_account_id=cred["prefix"],
                model="gpt-6.1-sol",
            )
            backup_conn = add_role_connection(
                settings,
                ROLE_TRANSLATION,
                label="Backup Cloud",
                connection_mode="cloud",
                provider="custom_openai",
                base_url=backup.base_url,
                model="gpt-backup-1",
            )
            save_settings(settings)
            save_connection_key(backup_conn.id, backup.expected_api_key)

            # Standalone engine without failover raises SubscriptionReauthRequiredError
            standalone = build_engine(
                settings_for_text_role(load_settings(), ROLE_TRANSLATION, connection_id=sub_conn.id)
            )
            with self.assertRaises(SubscriptionReauthRequiredError):
                standalone.chat("sys", "hi")

            # Role engine with failover chain switches cleanly to backup cloud connection
            switched: list[tuple[str, str, str]] = []
            failover_engine = build_role_engine(
                load_settings(),
                ROLE_TRANSLATION,
                connection_ids=[sub_conn.id, backup_conn.id],
                on_switch=lambda prev, cur, kind, _err: switched.append((prev.id, cur.id, kind)),
            )
            reply = failover_engine.chat("sys", "translate me")
            self.assertEqual(reply, "[backup-cloud|gpt-backup-1] translated")
            self.assertEqual(len(switched), 1)
            # #696：订阅账号刷新失败（invalid_grant / requires_sign_in）归为 auth_invalid，照样切备用连接。
            self.assertEqual(switched[0], (sub_conn.id, backup_conn.id, "auth_invalid"))
            self.assertEqual(len(backup.requests), 1)

            # 2. Quota-blocked subscription also fails over cleanly to backup
            quota_cred = self.proxy_state.add_credential(
                name="codex-quota.json",
                provider="codex",
                email="quota@example.com",
                prefix=make_account_prefix("codex-quota.json"),
                models=["gpt-6.1-sol"],
                quota_blocked=True,
                recovery_stage="quota_blocked",
                next_retry_after=(datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(),
            )
            updated = load_settings()
            quota_conn = add_role_connection(
                updated,
                ROLE_TRANSLATION,
                label="Quota Sub",
                connection_mode="subscription",
                sub_provider="codex",
                sub_account_id=quota_cred["prefix"],
                model="gpt-6.1-sol",
            )
            save_settings(updated)

            quota_standalone = build_engine(
                settings_for_text_role(load_settings(), ROLE_TRANSLATION, connection_id=quota_conn.id)
            )
            with self.assertRaises(SubscriptionQuotaBlockedError):
                quota_standalone.chat("sys", "hi")

            quota_failover = build_role_engine(
                load_settings(),
                ROLE_TRANSLATION,
                connection_ids=[quota_conn.id, backup_conn.id],
            )
            self.assertEqual(
                quota_failover.chat("sys", "translate me"),
                "[backup-cloud|gpt-backup-1] translated",
            )
        finally:
            backup.close()

    def test_sign_out_deletes_credential_and_unbinds_connections(self) -> None:
        cred = self.proxy_state.add_credential(
            name="codex-signout.json",
            provider="codex",
            email="bye@example.com",
            prefix=make_account_prefix("codex-signout.json"),
        )
        prefix = cred["prefix"]

        r = self.client.put(
            "/api/models/roles/translation",
            json={
                "source_role": "independent",
                "mode": "subscription",
                "sub_provider": "codex",
                "sub_account_id": prefix,
                "sub_account_label": "bye@example.com (Plus)",
                "model": "gpt-6.1-sol",
            },
        )
        self.assertEqual(r.status_code, 200)

        del_resp = self.client.delete(f"/api/subscriptions/accounts/{prefix}")
        self.assertEqual(del_resp.status_code, 200)
        payload = del_resp.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["deleted"])
        self.assertEqual(payload["unbound_connections"], 1)
        self.assertIn("codex-signout.json", self.proxy_state.delete_calls)

        reloaded = load_settings()
        cfg = resolve_effective_model_config(reloaded, ROLE_TRANSLATION)
        self.assertEqual(cfg.sub_account_id, "")
        self.assertEqual(cfg.sub_account_label, "")

    def test_secrets_and_tokens_never_logged_or_exposed(self) -> None:
        cred = self.proxy_state.add_credential(
            name="codex-secret-test.json",
            provider="codex",
            email="secret-check@example.com",
            prefix=make_account_prefix("codex-secret-test.json"),
        )
        self.proxy_state.refresh_behavior["codex-secret-test.json"] = "fail"
        self.proxy_state.echo_secret_on_error = True

        captured_logs: list[str] = []
        sink_id = logger.add(lambda msg: captured_logs.append(str(msg)), level="DEBUG")
        try:
            list_resp = self.client.get("/api/subscriptions/accounts", params={"ensure_started": True})
            self.assertEqual(list_resp.status_code, 200)

            refresh_resp = self.client.post(f"/api/subscriptions/accounts/{cred['prefix']}/refresh")
            self.assertEqual(refresh_resp.status_code, 401)

            route = self.service.resolve_subscription_route(
                provider="codex",
                account_id=cred["prefix"],
                model="gpt-6.1-sol",
                allow_deferred_error=True,
            )
            route_repr = repr(route)
        finally:
            logger.remove(sink_id)

        combined = "\n".join(
            [
                *captured_logs,
                list_resp.text,
                refresh_resp.text,
                route_repr,
                str(route.pending_error or ""),
            ]
        )
        forbidden = (
            self.proxy_state.management_secret,
            self.proxy_state.api_key,
            "eyJ-fake-access-token",
            "rt-fake-refresh-token",
            "eyJ-leaked-secret",
            "rt-leaked-secret",
        )
        for secret in forbidden:
            self.assertNotIn(secret, combined)

    def test_cleaner_following_subscription_translation_routes_with_prefix(self) -> None:
        cred = self.proxy_state.add_credential(
            name="codex-follow.json",
            provider="codex",
            email="follow@example.com",
            prefix=make_account_prefix("codex-follow.json"),
            models=["gpt-6.1-sol", "gpt-5-mini"],
        )
        tr_resp = self.client.put(
            "/api/models/roles/translation",
            json={
                "source_role": "independent",
                "mode": "subscription",
                "sub_provider": "codex",
                "sub_account_id": cred["prefix"],
                "model": "gpt-6.1-sol",
            },
        )
        self.assertEqual(tr_resp.status_code, 200)

        cleaner_resp = self.client.put(
            "/api/models/roles/cleaner",
            json={
                "source_role": ROLE_TRANSLATION,
                "model": "gpt-5-mini",
            },
        )
        self.assertEqual(cleaner_resp.status_code, 200)
        self.assertEqual(cleaner_resp.json()["mode"], "subscription")
        self.assertEqual(cleaner_resp.json()["sub_account_id"], cred["prefix"])

        cleaner_engine = build_role_engine(load_settings(), ROLE_CLEANER)
        out = cleaner_engine.chat("sys", "clean this")
        self.assertEqual(out, "[follow@example.com|gpt-5-mini] translated")
        self.assertEqual(
            self.proxy_state.chat_requests[-1]["model"],
            f"{cred['prefix']}/gpt-5-mini",
        )

    def test_missing_component_returns_409_and_clean_connectivity_status(self) -> None:
        def _not_installed():
            raise subscription_proxy.SubscriptionProxyNotInstalledError("订阅登录组件尚未安装。")

        not_installed_svc = SubscriptionAccountService(
            endpoint_provider=_not_installed,
            running_endpoint_provider=lambda: None,
        )
        with patch.object(subscription_accounts, "_DEFAULT_SERVICE", not_installed_svc):
            resp = self.client.post("/api/subscriptions/oauth/start", json={"provider": "codex"})
            self.assertEqual(resp.status_code, 409)

            settings = load_settings()
            sub_conn = add_role_connection(
                settings,
                ROLE_TRANSLATION,
                connection_mode="subscription",
                sub_provider="codex",
                sub_account_id="acct_missing01",
                model="gpt-6.1-sol",
            )
            save_settings(settings)
            check = check_connectivity(load_settings(), role=ROLE_TRANSLATION, connection_id=sub_conn.id)
            self.assertFalse(check.ok)
            self.assertEqual(check.status, "component_not_installed")

    def test_api_key_cloud_mode_output_stays_byte_identical(self) -> None:
        """Cloud API-key build_engine path stays completely untouched and deterministic."""
        backup = _FakeCloudBackupServer(expected_api_key="sk-cloud-deterministic-key")
        try:
            settings = load_settings()
            settings.engine.mode = "cloud"
            settings.engine.cloud_provider = "custom_openai"
            settings.engine.cloud_model = "gpt-cloud-det"
            settings.engine.cloud_base_url = backup.base_url
            save_settings(settings)
            save_connection_key(settings.engine.connections[0].id, backup.expected_api_key)

            engine = build_role_engine(load_settings(), ROLE_TRANSLATION)
            out1 = engine.chat("sys", "Concrete strength")
            out2 = engine.chat("sys", "Concrete strength")
            self.assertEqual(out1.encode("utf-8"), b"[backup-cloud|gpt-cloud-det] translated")
            self.assertEqual(out1.encode("utf-8"), out2.encode("utf-8"))
        finally:
            backup.close()
