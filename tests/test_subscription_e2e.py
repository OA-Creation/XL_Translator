"""End-to-end integration tests for #661 PR-6: subscription sign-in stack.

Exercises the full stack against a real loopback fake CLIProxyAPI v8 HTTP server
and a real loopback backup Cloud API server (``FakeModelServer``) inside an
isolated ``TRANSLATOR_APP_DATA_DIR``:

1. Translate real Excel (``.xlsx``) and Word (``.docx``) samples end-to-end
   through a subscription connection backed by the fake CLIProxyAPI proxy;
   verify credential file permissions and config-export isolation.
2. Honour per-account concurrency caps (default 10, max 50 even with OA unlock,
   custom cap enforced by ``TaskResourceRegistry`` across concurrent callers)
   and isolate pools across distinct accounts.
3. Short HTTP 429 (including OpenAI's ``Rate limit reached`` wording) triggers
   adaptive concurrency reduction and retries to completion without tripping
   periodic quota cooldown.
4. Period quota exhaustion cools down the subscription account (preserving
   ``reset_at``) and seamlessly fails over to a backup Cloud API-key connection.
5. Auth invalid (HTTP 401 + failed single refresh) marks the account
   ``sign_in_required`` and stops or fails over immediately without a retry storm.
6. Image roles (``image``, ``pdf_review``) refuse subscription mode both directly
   and via role-following across API, preflight check, and engine build layers.
7. Cloud API-key fake-model Excel and Word outputs stay deterministic and
   byte-identical with zero subscription proxy activation.
"""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import stat
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import openpyxl
from docx import Document
from fastapi.testclient import TestClient

from api.app import create_app
from core import (
    api_concurrency_control,
    engine_dispatcher,
    subscription_accounts,
    subscription_auth_store,
    subscription_proxy,
)
from core.api_config_check import check_translation_api_config
from core.connection_pool import (
    FAILURE_AUTH_INVALID,
    FAILURE_QUOTA,
    allocate_connection,
)
from core.engine_dispatcher import (
    build_engine,
    build_role_engine,
    translate_texts,
)
from core.file_scanner import scan_path
from core.model_api_identity import (
    api_group_signature_from_config,
    task_api_context_for_page,
)
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    ModelCapabilityError,
    add_role_connection,
    resolve_effective_model_config,
    role_supports_subscription,
    settings_for_text_role,
)
from core.subscription_accounts import (
    SubscriptionAccountService,
    is_quota_blocked_error,
    make_account_prefix,
)
from core.subscription_concurrency import (
    SUBSCRIPTION_ACCOUNT_COOLING_DOWN,
    SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED,
    clear_subscription_account_health,
    get_subscription_account_health,
)
from core.subscription_proxy import ProxyEndpoint
from core.surface_rate import resolve_surface_rate
from core.task_resources import TaskResourceRegistry
from core.task_runner import TaskRunner
from core.task_runner_messages import DoneMsg, ErrorMsg
from core.text_transport import clear_protocol_cache
from core.word_document import scan_word_path
from core.word_task_runner import WordTaskRunner
from settings import (
    AppSettings,
    load_settings,
    save_connection_key,
    save_settings,
)
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.quality_bench.fake_model import FakeModelServer, _answer, fake_translation


class _FakeCLIProxyE2EState:
    """In-memory state for the loopback fake CLIProxyAPI v8 E2E server."""

    def __init__(
        self,
        *,
        auth_dir: Path,
        management_secret: str = "e2e-mgmt-secret-never-leak-778899",
        api_key: str = "e2e-proxy-apikey-never-leak-112233",
    ) -> None:
        self.auth_dir = auth_dir
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        self.management_secret = management_secret
        self.api_key = api_key
        self.lock = threading.Lock()
        self.credentials: dict[str, dict[str, Any]] = {}
        self.models_by_name: dict[str, list[str]] = {}
        self.refresh_behavior: dict[str, str] = {}
        self.refresh_calls: list[str] = []
        self.chat_requests: list[dict[str, Any]] = []
        # Per-prefix runtime fault injection & concurrency tracking
        self.chat_delay_seconds: float = 0.0
        self.in_flight: int = 0
        self.max_in_flight: int = 0
        self.short_429_remaining: dict[str, int] = {}
        self.short_429_retry_after: str = "0.05"
        self.quota_exhausted_prefixes: dict[str, str] = {}
        self.auth_invalid_prefixes: set[str] = set()

    def add_credential(
        self,
        *,
        name: str,
        provider: str = "codex",
        email: str = "alice@example.com",
        account_type: str = "Plus",
        prefix: str = "",
        models: list[str] | None = None,
        status: str = "active",
        requires_sign_in: bool = False,
        quota_blocked: bool = False,
        recovery_stage: str = "healthy",
        next_retry_after: str = "",
    ) -> dict[str, Any]:
        resolved_prefix = prefix or make_account_prefix(name)
        auth_file = self.auth_dir / name
        auth_file.write_text(
            json.dumps(
                {
                    "provider": provider,
                    "email": email,
                    "access_token": f"eyJ-e2e-access-{name}",
                    "refresh_token": f"rt-e2e-refresh-{name}",
                    "prefix": resolved_prefix,
                }
            ),
            encoding="utf-8",
        )
        subscription_auth_store.tighten_subscription_auth_permissions(self.auth_dir)
        entry = {
            "id": name,
            "name": name,
            "provider": provider,
            "oauth_provider": provider,
            "email": email,
            "label": email,
            "account_type": account_type,
            "prefix": resolved_prefix,
            "status": status,
            "status_message": "",
            "disabled": False,
            "unavailable": status != "active" or quota_blocked or requires_sign_in,
            "requires_sign_in": requires_sign_in,
            "quota_blocked": quota_blocked,
            "recovery_stage": recovery_stage,
            "renewal_state": "fresh",
            "access_token_expires_at": "",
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


class _FakeCLIProxyE2EServer:
    """Real loopback HTTP server simulating CLIProxyAPI v8 + fake translation model."""

    def __init__(self, state: _FakeCLIProxyE2EState) -> None:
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

            def _send_json(
                self,
                code: int,
                body: dict[str, Any],
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                for header_name, header_val in (extra_headers or {}).items():
                    self.send_header(header_name, header_val)
                self.end_headers()
                self.wfile.write(raw)

            def _send_stream(self, model: str, text: str) -> None:
                events: list[dict[str, Any]] = [
                    {"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
                ]
                for i in range(0, len(text), 8):
                    events.append(
                        {"choices": [{"index": 0, "delta": {"content": text[i : i + 8]}, "finish_reason": None}]}
                    )
                events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                data = b"".join(
                    b"data: "
                    + json.dumps(
                        {"id": "chatcmpl-sub-e2e", "object": "chat.completion.chunk", "model": model, **event},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    + b"\n\n"
                    for event in events
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                return json.loads(raw.decode("utf-8")) if raw else {}

            def _require_management_key(self) -> bool:
                if (self.headers.get("X-Management-Key") or "") != state.management_secret:
                    self._send_json(401, {"error": "invalid management key"})
                    return False
                return True

            def _require_api_key(self) -> bool:
                if (self.headers.get("Authorization") or "") != f"Bearer {state.api_key}":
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

                if path == "/v8/management/usage":
                    if not self._require_management_key():
                        return
                    with state.lock:
                        total = len(state.chat_requests)
                    self._send_json(200, {"total_requests": total, "total_tokens": total * 120})
                    return

                if path == "/v1/models":
                    if not self._require_api_key():
                        return
                    with state.lock:
                        entries: list[dict[str, str]] = []
                        for name, cred in state.credentials.items():
                            pref = cred.get("prefix") or ""
                            for m in state.models_by_name.get(name, []):
                                entries.append({"id": f"{pref}/{m}" if pref else m, "object": "model"})
                    self._send_json(200, {"object": "list", "data": entries})
                    return

                self._send_json(404, {"error": f"not found: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                body = self._read_json()

                if path == "/v8/management/credentials/refresh":
                    if not self._require_management_key():
                        return
                    name = str(body.get("name") or "").strip()
                    with state.lock:
                        state.refresh_calls.append(name)
                        behavior = state.refresh_behavior.get(name, "fail")
                        cred = state.credentials.get(name)
                        if cred is None:
                            self._send_json(404, {"error": "credential not found"})
                            return
                        if behavior == "fail":
                            cred["requires_sign_in"] = True
                            cred["status"] = "error"
                            self._send_json(
                                401,
                                {
                                    "error": "invalid_grant: refresh token revoked",
                                    "requires_sign_in": True,
                                },
                            )
                            return
                        cred["requires_sign_in"] = False
                        cred["status"] = "active"
                    self._send_json(200, {"status": "ok", "refreshed": True})
                    return

                if path == "/v1/chat/completions":
                    if not self._require_api_key():
                        return
                    model = str(body.get("model") or "")
                    prefix = model.split("/", 1)[0] if "/" in model else ""
                    with state.lock:
                        state.in_flight += 1
                        if state.in_flight > state.max_in_flight:
                            state.max_in_flight = state.in_flight
                        delay = state.chat_delay_seconds
                        state.chat_requests.append(
                            {
                                "model": model,
                                "prefix": prefix,
                                "authorization": self.headers.get("Authorization") or "",
                                "stream": bool(body.get("stream")),
                            }
                        )
                    try:
                        if delay > 0:
                            time.sleep(delay)
                        with state.lock:
                            if prefix in state.auth_invalid_prefixes:
                                self._send_json(
                                    401,
                                    {
                                        "error": {
                                            "code": "invalid_grant",
                                            "message": "OAuth token expired or revoked; requires_sign_in=true",
                                            "requires_sign_in": True,
                                        }
                                    },
                                )
                                return
                            if prefix in state.quota_exhausted_prefixes:
                                cooldown_until = state.quota_exhausted_prefixes[prefix]
                                self._send_json(
                                    429,
                                    {
                                        "error": {
                                            "code": "usage_limit_reached",
                                            "message": "5-hour usage limit reached for this subscription account.",
                                            "recovery_stage": "quota_blocked",
                                            "cooldown_until": cooldown_until,
                                        }
                                    },
                                )
                                return
                            remaining_429 = state.short_429_remaining.get(prefix, 0)
                            if remaining_429 > 0:
                                state.short_429_remaining[prefix] = remaining_429 - 1
                                retry_after = state.short_429_retry_after
                                self._send_json(
                                    429,
                                    {
                                        "error": {
                                            "code": "rate_limit_exceeded",
                                            "type": "requests",
                                            "message": (
                                                "Rate limit reached for gpt-6.1-sol on requests per min (RPM): "
                                                "Limit 6, Used 6, Requested 1. Please try again in 1s."
                                            ),
                                        }
                                    },
                                    extra_headers={"Retry-After": retry_after},
                                )
                                return

                        messages = body.get("messages") or []
                        system = "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
                        user = "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
                        content = _answer(system, user)
                        if body.get("stream"):
                            self._send_stream(model, content)
                            return
                        self._send_json(
                            200,
                            {
                                "id": "chatcmpl-sub-e2e",
                                "object": "chat.completion",
                                "model": model,
                                "choices": [
                                    {
                                        "index": 0,
                                        "finish_reason": "stop",
                                        "message": {"role": "assistant", "content": content},
                                    }
                                ],
                                "usage": {"prompt_tokens": 42, "completion_tokens": 24},
                            },
                        )
                    finally:
                        with state.lock:
                            state.in_flight -= 1
                    return

                self._send_json(404, {"error": f"not found: {path}"})

        class ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        return ReusableThreadingTCPServer(("127.0.0.1", 0), Handler)


def _create_sample_xlsx(path: Path, rows: list[tuple[str, str]]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "清单"
    for row_idx, (col_a, col_b) in enumerate(rows, start=1):
        ws.cell(row=row_idx, column=1, value=col_a)
        ws.cell(row=row_idx, column=2, value=col_b)
    wb.save(path)
    wb.close()
    return path


def _create_sample_docx(path: Path, paragraphs: list[str], table_rows: list[tuple[str, str]]) -> Path:
    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    if table_rows:
        table = doc.add_table(rows=len(table_rows), cols=2)
        for row_idx, (left, right) in enumerate(table_rows):
            table.cell(row_idx, 0).text = left
            table.cell(row_idx, 1).text = right
    doc.save(str(path))
    return path


def _drain_runner(runner: TaskRunner | WordTaskRunner, *, timeout: float = 45.0) -> list[Any]:
    """Run a runner on a background thread and collect all queued messages until terminal."""
    runner.start()
    messages: list[Any] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg = runner.get_message(timeout=0.1)
        if msg is None:
            continue
        messages.append(msg)
        if isinstance(msg, (DoneMsg, ErrorMsg)):
            break
    else:
        runner.request_stop()
        raise TimeoutError(f"Runner did not reach terminal state within {timeout}s")
    if runner._thread is not None:
        runner._thread.join(timeout=5.0)
    return messages


def _configure_clean_translation_settings(
    settings: AppSettings,
    *,
    output_dir: Path,
    target_lang: str = "en",
) -> None:
    """Keep output paths isolated and translation-only so fake-model checks are deterministic."""
    settings.source_lang = "zh"
    settings.target_lang = target_lang
    settings.excel_output.output_mode = "task_folder"
    settings.excel_output.use_custom_output_dir = True
    settings.excel_output.custom_output_dir = str(output_dir)
    settings.excel_output.output_translation_only = True
    settings.excel_output.translate_sheet_names = False
    settings.excel_output.enable_excel_autofit = False
    settings.word_output.output_mode = "task_folder"
    settings.word_output.use_custom_output_dir = True
    settings.word_output.custom_output_dir = str(output_dir)
    settings.word_output.output_translation_only = True


def _zip_member_bytes(archive_path: Path, members: tuple[str, ...]) -> dict[str, bytes]:
    with zipfile.ZipFile(archive_path, "r") as zf:
        present = set(zf.namelist())
        return {name: zf.read(name) for name in members if name in present}


class SubscriptionE2ETests(IsolatedAppDataTestCase):
    """Full-stack E2E tests for subscription sign-in (#661 PR-6)."""

    def setUp(self) -> None:
        super().setUp()
        clear_protocol_cache()
        clear_subscription_account_health()
        self.auth_dir = subscription_auth_store.subscription_auth_dir()
        self.proxy_state = _FakeCLIProxyE2EState(auth_dir=self.auth_dir)
        self.proxy_server = _FakeCLIProxyE2EServer(self.proxy_state)
        self.service = SubscriptionAccountService(
            endpoint_provider=lambda: self.proxy_server.endpoint,
            running_endpoint_provider=lambda: self.proxy_server.endpoint,
        )
        self._patches = [
            # 订阅登录开关默认关（core.internal_switches.subscription_accounts_enabled）；这些用例测的是开着时的
            # 整条链路，所以显式打开，不依赖外部环境。API Key 那条用例另外在关着时也跑一遍。
            patch.dict(os.environ, {"TRANSLATOR_ENABLE_SUBSCRIPTION": "1"}),
            patch.object(subscription_accounts, "_DEFAULT_SERVICE", self.service),
            patch.object(
                subscription_proxy,
                "ensure_proxy_started",
                side_effect=lambda: self.proxy_server.endpoint,
            ),
        ]
        for active_patch in self._patches:
            active_patch.start()

    def tearDown(self) -> None:
        for active_patch in reversed(self._patches):
            active_patch.stop()
        self.proxy_server.close()
        clear_subscription_account_health()
        clear_protocol_cache()
        super().tearDown()

    def _add_subscription_translation_connection(
        self,
        *,
        name: str = "codex-alice.json",
        email: str = "alice@example.com",
        label: str = "ChatGPT Plus Alice",
        model: str = "gpt-6.1-sol",
        max_concurrency: int = 10,
        quota_blocked: bool = False,
        next_retry_after: str = "",
        requires_sign_in: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        cred = self.proxy_state.add_credential(
            name=name,
            provider="codex",
            email=email,
            models=[model],
            quota_blocked=quota_blocked,
            recovery_stage="quota_blocked" if quota_blocked else "healthy",
            next_retry_after=next_retry_after,
            requires_sign_in=requires_sign_in,
            status="error" if requires_sign_in else "active",
        )
        settings = load_settings()
        settings.engine.connections.clear()
        conn = add_role_connection(
            settings,
            ROLE_TRANSLATION,
            label=label,
            connection_mode="subscription",
            sub_provider="codex",
            sub_account_id=cred["prefix"],
            sub_account_label=f"{email} (Plus)",
            sub_max_concurrency=max_concurrency,
            model=model,
        )
        save_settings(settings)
        return cred, conn

    # ── 1. Excel & Word E2E through fake CLIProxyAPI ─────────────────────────

    def test_excel_and_word_translation_e2e_through_fake_subscription_proxy(self) -> None:
        cred, _sub_conn = self._add_subscription_translation_connection(max_concurrency=4)
        prefix = cred["prefix"]

        work_dir = self.app_data_dir / "e2e_samples"
        out_dir = self.app_data_dir / "e2e_outputs"
        work_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        excel_rows = [
            ("项目名称", "钢筋混凝土基础 120"),
            ("给排水管道安装 25.5", "配电箱安装"),
        ]
        xlsx_in = _create_sample_xlsx(work_dir / "sample_boq.xlsx", excel_rows)

        settings = load_settings()
        _configure_clean_translation_settings(settings, output_dir=out_dir)
        save_settings(settings)

        # Reserve real TaskResourceRegistry scheduler for Excel
        registry = TaskResourceRegistry()
        api_ctx = task_api_context_for_page(load_settings(), "excel_translate")
        expected_sig = ("subscription", "codex", prefix, "")
        self.assertIn(expected_sig, api_ctx.api_groups)
        attempt = registry.reserve_task(
            owner_key="e2e-excel-1",
            owner_label="E2E Excel",
            task_type="excel",
            group_capacities=api_ctx.group_concurrency,
            group_starts=api_ctx.group_starts,
        )
        self.assertIsNotNone(attempt.lease)
        assert attempt.lease is not None
        excel_scheduler = attempt.lease.scheduler_for(api_ctx.role_groups[ROLE_TRANSLATION])
        self.assertIsNotNone(excel_scheduler)

        try:
            excel_items = scan_path(xlsx_in)
            runner = TaskRunner(
                excel_items,
                load_settings(),
                source_root=work_dir,
                source_lang="zh",
                api_scheduler=excel_scheduler,
            )
            msgs = _drain_runner(runner)
        finally:
            attempt.lease.release()

        done_msgs = [m for m in msgs if isinstance(m, DoneMsg)]
        error_msgs = [m for m in msgs if isinstance(m, ErrorMsg)]
        self.assertEqual(error_msgs, [])
        self.assertEqual(len(done_msgs), 1)
        out_xlsx_files = list(out_dir.rglob("*.xlsx"))
        self.assertEqual(len(out_xlsx_files), 1)

        wb_out = openpyxl.load_workbook(out_xlsx_files[0])
        ws_out = wb_out.active
        assert ws_out is not None
        for r_idx, (col_a, col_b) in enumerate(excel_rows, start=1):
            self.assertEqual(ws_out.cell(row=r_idx, column=1).value, fake_translation(col_a, "xx"))
            self.assertEqual(ws_out.cell(row=r_idx, column=2).value, fake_translation(col_b, "xx"))
        wb_out.close()

        # Verify Word E2E through the same subscription connection
        word_out_dir = self.app_data_dir / "e2e_word_outputs"
        word_out_dir.mkdir(parents=True, exist_ok=True)
        word_paras = ["建筑工程施工规范 2026", "主体结构验收标准 30"]
        word_table = [("材料名称", "钢筋混凝土 50")]
        docx_in = _create_sample_docx(work_dir / "sample_spec.docx", word_paras, word_table)

        word_settings = load_settings()
        _configure_clean_translation_settings(word_settings, output_dir=word_out_dir)
        save_settings(word_settings)

        word_ctx = task_api_context_for_page(load_settings(), "word_translate")
        word_attempt = registry.reserve_task(
            owner_key="e2e-word-1",
            owner_label="E2E Word",
            task_type="word",
            group_capacities=word_ctx.group_concurrency,
            group_starts=word_ctx.group_starts,
        )
        self.assertIsNotNone(word_attempt.lease)
        assert word_attempt.lease is not None
        word_scheduler = word_attempt.lease.scheduler_for(word_ctx.role_groups[ROLE_TRANSLATION])

        try:
            word_items = scan_word_path(docx_in)
            word_runner = WordTaskRunner(
                word_items,
                load_settings(),
                source_root=work_dir,
                source_lang="zh",
                api_scheduler=word_scheduler,
            )
            word_msgs = _drain_runner(word_runner)
        finally:
            word_attempt.lease.release()

        self.assertEqual([m for m in word_msgs if isinstance(m, ErrorMsg)], [])
        self.assertEqual(len([m for m in word_msgs if isinstance(m, DoneMsg)]), 1)
        out_docx_files = list(word_out_dir.rglob("*.docx"))
        self.assertEqual(len(out_docx_files), 1)

        doc_out = Document(str(out_docx_files[0]))
        actual_paras = [p.text.strip() for p in doc_out.paragraphs if p.text.strip()]
        self.assertEqual(actual_paras, [fake_translation(p, "xx") for p in word_paras])
        self.assertEqual(doc_out.tables[0].cell(0, 0).text.strip(), fake_translation("材料名称", "xx"))
        self.assertEqual(doc_out.tables[0].cell(0, 1).text.strip(), fake_translation("钢筋混凝土 50", "xx"))

        # Confirm every proxy request used the expected local bearer key and account prefix
        self.assertGreaterEqual(len(self.proxy_state.chat_requests), 2)
        for req in self.proxy_state.chat_requests:
            self.assertEqual(req["authorization"], f"Bearer {self.proxy_state.api_key}")
            self.assertEqual(req["model"], f"{prefix}/gpt-6.1-sol")

        # Verify isolated credential permissions (0600 on POSIX) and export exclusion
        auth_file = self.auth_dir / "codex-alice.json"
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(auth_file.stat().st_mode), 0o600)

        client = TestClient(create_app())
        export_resp = client.get(
            "/api/model-config/export",
            params={"include_api_key": "true", "confirm_sensitive": "true"},
        )
        self.assertEqual(export_resp.status_code, 200)
        export_payload = export_resp.json()
        report = export_payload.get("api_key_report") or {}
        self.assertGreaterEqual(int(report.get("subscription_skipped_count") or 0), 1)
        self.assertTrue(bool(report.get("subscription_notice")))
        export_text = json.dumps(export_payload, ensure_ascii=False)
        self.assertNotIn("eyJ-e2e-access", export_text)
        self.assertNotIn("rt-e2e-refresh", export_text)
        self.assertNotIn(self.proxy_state.management_secret, export_text)
        self.assertNotIn(self.proxy_state.api_key, export_text)

    # ── 2. Per-account concurrency cap honoured ──────────────────────────────

    def test_per_account_concurrency_cap_honoured_and_distinct_accounts_isolated(self) -> None:
        cred_a, _conn_a = self._add_subscription_translation_connection(
            name="codex-cap-a.json",
            email="cap-a@example.com",
            label="Sub A",
            max_concurrency=3,
        )
        prefix_a = cred_a["prefix"]

        # Verify OA unlock does NOT bypass per-account cap or hard max 50
        settings = load_settings()
        settings.engine.concurrency_unlocked = True
        settings.rate.excel.concurrency = 25
        save_settings(settings)

        rate_capped = resolve_surface_rate(load_settings(), "excel")
        self.assertEqual(rate_capped.mode, "subscription")
        self.assertEqual(rate_capped.concurrency, 3)
        self.assertEqual(rate_capped.concurrency_start, 3)

        # Even if raw sub_max_concurrency is above 50, clamp to 50 with smooth start 10
        settings_hi = load_settings()
        settings_hi.engine.connections[0].sub_max_concurrency = 99
        settings_hi.rate.excel.concurrency = 200
        save_settings(settings_hi)
        rate_max = resolve_surface_rate(load_settings(), "excel")
        self.assertEqual(rate_max.concurrency, 50)
        self.assertEqual(rate_max.concurrency_start, 10)

        # Restore cap=3 and prove real in-flight concurrency through TaskResourceRegistry <= 3
        settings_3 = load_settings()
        settings_3.engine.connections[0].sub_max_concurrency = 3
        settings_3.rate.excel.concurrency = 20
        save_settings(settings_3)

        self.proxy_state.chat_delay_seconds = 0.06
        registry = TaskResourceRegistry()
        ctx_excel = task_api_context_for_page(load_settings(), "excel_translate")
        ctx_word = task_api_context_for_page(load_settings(), "word_translate")
        sig_a = ("subscription", "codex", prefix_a, "")
        self.assertEqual(ctx_excel.group_concurrency[sig_a], 3)
        self.assertEqual(ctx_word.group_concurrency[sig_a], 3)

        lease_1 = registry.reserve_task(
            owner_key="cap-excel",
            owner_label="Cap Excel",
            task_type="excel",
            group_capacities=ctx_excel.group_concurrency,
            group_starts=ctx_excel.group_starts,
        ).lease
        lease_2 = registry.reserve_task(
            owner_key="cap-word",
            owner_label="Cap Word",
            task_type="word",
            group_capacities=ctx_word.group_concurrency,
            group_starts=ctx_word.group_starts,
        ).lease
        assert lease_1 is not None and lease_2 is not None

        try:
            sched_1 = lease_1.scheduler_for(sig_a)
            sched_2 = lease_2.scheduler_for(sig_a)
            assert sched_1 is not None and sched_2 is not None
            engine_1 = build_engine(settings_for_text_role(load_settings(), ROLE_TRANSLATION))
            engine_2 = build_engine(settings_for_text_role(load_settings(), ROLE_TRANSLATION))
            batch_1 = [f"测试条目甲 {i}" for i in range(6)]
            batch_2 = [f"测试条目乙 {i}" for i in range(6)]

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_1 = pool.submit(
                    translate_texts,
                    batch_1,
                    engine_1,
                    "en",
                    "Translate Chinese to English.",
                    batch_size=1,
                    concurrency=12,
                    api_scheduler=sched_1,
                )
                fut_2 = pool.submit(
                    translate_texts,
                    batch_2,
                    engine_2,
                    "en",
                    "Translate Chinese to English.",
                    batch_size=1,
                    concurrency=12,
                    api_scheduler=sched_2,
                )
                res_1 = fut_1.result()
                res_2 = fut_2.result()
        finally:
            lease_1.release()
            lease_2.release()

        self.assertEqual(len(res_1), 6)
        self.assertEqual(len(res_2), 6)
        self.assertGreaterEqual(self.proxy_state.max_in_flight, 2)
        self.assertLessEqual(self.proxy_state.max_in_flight, 3)

        # Verify a second distinct account on the same loopback proxy gets an isolated pool key
        cred_b = self.proxy_state.add_credential(
            name="codex-cap-b.json",
            provider="codex",
            email="cap-b@example.com",
            models=["gpt-6.1-sol"],
        )
        s_multi = load_settings()
        conn_b = add_role_connection(
            s_multi,
            ROLE_TRANSLATION,
            label="Sub B",
            connection_mode="subscription",
            sub_provider="codex",
            sub_account_id=cred_b["prefix"],
            sub_max_concurrency=8,
            model="gpt-6.1-sol",
        )
        save_settings(s_multi)
        cfg_a = resolve_effective_model_config(
            load_settings(), ROLE_TRANSLATION, connection_id=s_multi.engine.connections[0].id
        )
        cfg_b = resolve_effective_model_config(
            load_settings(), ROLE_TRANSLATION, connection_id=conn_b.id
        )
        self.assertNotEqual(
            api_group_signature_from_config(cfg_a),
            api_group_signature_from_config(cfg_b),
        )

    # ── 3. Short 429 slows down and retries ──────────────────────────────────

    def test_short_429_slows_down_and_retries_e2e(self) -> None:
        cred, _sub_conn = self._add_subscription_translation_connection(
            name="codex-429.json",
            email="rate@example.com",
            max_concurrency=6,
        )
        prefix = cred["prefix"]
        # First 2 calls return standard OpenAI short 429 ("Rate limit reached ...")
        self.proxy_state.short_429_remaining[prefix] = 2
        self.proxy_state.short_429_retry_after = "0.02"

        # Sanity regression check: OpenAI's "Rate limit reached" must NOT be classified as quota-blocked
        class _FakeShort429(RuntimeError):
            status_code = 429

        self.assertFalse(
            is_quota_blocked_error(
                _FakeShort429("Rate limit reached for gpt-6.1-sol on requests per min (RPM). Please try again in 1s.")
            )
        )

        work_dir = self.app_data_dir / "e2e_429"
        out_dir = self.app_data_dir / "e2e_429_out"
        work_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        rows = [(f"设备清单项目 {i}", f"管道长度 {i * 10}") for i in range(1, 5)]
        xlsx_in = _create_sample_xlsx(work_dir / "rate_limit.xlsx", rows)

        settings = load_settings()
        _configure_clean_translation_settings(settings, output_dir=out_dir)
        settings.rate.excel.batch_items = 2
        save_settings(settings)

        registry = TaskResourceRegistry()
        api_ctx = task_api_context_for_page(load_settings(), "excel_translate")
        sig = ("subscription", "codex", prefix, "")
        attempt = registry.reserve_task(
            owner_key="e2e-429-task",
            owner_label="E2E 429",
            task_type="excel",
            group_capacities=api_ctx.group_concurrency,
            group_starts=api_ctx.group_starts,
        )
        assert attempt.lease is not None
        scheduler = attempt.lease.scheduler_for(sig)
        assert scheduler is not None
        initial_cap = scheduler._group.capacity
        self.assertEqual(initial_cap, 6)

        with (
            patch.object(engine_dispatcher, "_CONCURRENCY_RETRY_BASE_DELAY", 0.02),
            patch.object(engine_dispatcher, "_CONCURRENCY_RETRY_MAX_DELAY", 0.05),
            patch.object(api_concurrency_control, "MINIMUM_CAPACITY_BASE_DELAY", 0.02),
            patch.object(api_concurrency_control, "MINIMUM_CAPACITY_MAX_DELAY", 0.05),
        ):
            try:
                runner = TaskRunner(
                    scan_path(xlsx_in),
                    load_settings(),
                    source_root=work_dir,
                    source_lang="zh",
                    api_scheduler=scheduler,
                )
                msgs = _drain_runner(runner)
                reduced_cap = scheduler._group.capacity
            finally:
                attempt.lease.release()

        self.assertEqual([m for m in msgs if isinstance(m, ErrorMsg)], [])
        self.assertEqual(len([m for m in msgs if isinstance(m, DoneMsg)]), 1)
        # Adaptive concurrency actually slowed down and retried to completion
        self.assertLess(reduced_cap, initial_cap)
        self.assertEqual(self.proxy_state.short_429_remaining[prefix], 0)

        out_xlsx = list(out_dir.rglob("*.xlsx"))[0]
        wb = openpyxl.load_workbook(out_xlsx)
        ws = wb.active
        assert ws is not None
        for r_idx, (col_a, col_b) in enumerate(rows, start=1):
            self.assertEqual(ws.cell(row=r_idx, column=1).value, fake_translation(col_a, "xx"))
            self.assertEqual(ws.cell(row=r_idx, column=2).value, fake_translation(col_b, "xx"))
        wb.close()

        health = get_subscription_account_health("codex", prefix)
        self.assertNotEqual(health.state, SUBSCRIPTION_ACCOUNT_COOLING_DOWN)
        self.assertNotEqual(health.state, SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED)

    # ── 4. Quota-exhausted cools down and fails over to backup API key ───────

    def test_quota_exhausted_cools_down_and_fails_over_to_backup_api_key_e2e(self) -> None:
        cred, sub_conn = self._add_subscription_translation_connection(
            name="codex-quota.json",
            email="quota@example.com",
            label="Primary Sub",
            max_concurrency=4,
        )
        prefix = cred["prefix"]
        cooldown_dt = datetime.now(timezone.utc) + timedelta(hours=2)
        cooldown_iso = cooldown_dt.isoformat()
        self.proxy_state.quota_exhausted_prefixes[prefix] = cooldown_iso

        with FakeModelServer() as backup_server:
            settings = load_settings()
            backup_conn = add_role_connection(
                settings,
                ROLE_TRANSLATION,
                label="Backup Cloud API",
                connection_mode="cloud",
                provider="custom_openai",
                base_url=backup_server.base_url,
                model="fake-model",
            )
            work_dir = self.app_data_dir / "e2e_quota"
            out_dir = self.app_data_dir / "e2e_quota_out"
            work_dir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            _configure_clean_translation_settings(settings, output_dir=out_dir)
            save_settings(settings)
            save_connection_key(backup_conn.id, "sk-backup-api-key")

            rows = [("主体钢结构 100", "混凝土强度等级 30")]
            xlsx_in = _create_sample_xlsx(work_dir / "quota_failover.xlsx", rows)

            registry = TaskResourceRegistry()
            api_ctx = task_api_context_for_page(load_settings(), "excel_translate")
            chain = api_ctx.role_connection_chains[ROLE_TRANSLATION]
            self.assertEqual(chain, (sub_conn.id, backup_conn.id))

            attempt = registry.reserve_task(
                owner_key="e2e-quota-task",
                owner_label="E2E Quota Failover",
                task_type="excel",
                group_capacities=api_ctx.group_concurrency,
                group_starts=api_ctx.group_starts,
            )
            assert attempt.lease is not None
            scheduler = attempt.lease.scheduler_for(api_ctx.role_groups[ROLE_TRANSLATION])

            try:
                runner = TaskRunner(
                    scan_path(xlsx_in),
                    load_settings(),
                    source_root=work_dir,
                    source_lang="zh",
                    api_scheduler=scheduler,
                    connection_chain=chain,
                )
                msgs = _drain_runner(runner)
            finally:
                attempt.lease.release()

            self.assertEqual([m for m in msgs if isinstance(m, ErrorMsg)], [])
            self.assertEqual(len([m for m in msgs if isinstance(m, DoneMsg)]), 1)
            self.assertGreaterEqual(backup_server.calls, 1)

            # Output Excel is completely translated via backup Cloud API key
            out_xlsx = list(out_dir.rglob("*.xlsx"))[0]
            wb = openpyxl.load_workbook(out_xlsx)
            ws = wb.active
            assert ws is not None
            self.assertEqual(ws.cell(row=1, column=1).value, fake_translation("主体钢结构 100", "xx"))
            self.assertEqual(ws.cell(row=1, column=2).value, fake_translation("混凝土强度等级 30", "xx"))
            wb.close()

            # Account is recorded as cooling_down with the parsed reset_at
            health = get_subscription_account_health("codex", prefix)
            self.assertEqual(health.state, SUBSCRIPTION_ACCOUNT_COOLING_DOWN)
            self.assertIsNotNone(health.reset_at)
            assert health.reset_at is not None
            self.assertAlmostEqual(health.reset_at, cooldown_dt.timestamp(), delta=5.0)

            # Subsequent allocation skips the cooling-down subscription and picks backup directly
            loaded = load_settings()
            alloc = allocate_connection(loaded.engine.connections)
            self.assertEqual(alloc.connection.id, backup_conn.id)

            # Also verify credential-level quota_blocked (deferred pending_error) preserves reset_at
            clear_subscription_account_health()
            cred_blocked_dt = datetime.now(timezone.utc) + timedelta(hours=3)
            cred_blocked = self.proxy_state.add_credential(
                name="codex-quota-cred.json",
                provider="codex",
                email="quota2@example.com",
                models=["gpt-6.1-sol"],
                quota_blocked=True,
                recovery_stage="quota_blocked",
                next_retry_after=cred_blocked_dt.isoformat(),
            )
            s2 = load_settings()
            blocked_conn = add_role_connection(
                s2,
                ROLE_TRANSLATION,
                label="Cred Quota Blocked",
                connection_mode="subscription",
                sub_provider="codex",
                sub_account_id=cred_blocked["prefix"],
                model="gpt-6.1-sol",
            )
            save_settings(s2)

            switches: list[tuple[str, str, str]] = []
            failover_engine = build_role_engine(
                load_settings(),
                ROLE_TRANSLATION,
                connection_ids=[blocked_conn.id, backup_conn.id],
                on_switch=lambda prev, cur, kind, _err: switches.append((prev.id, cur.id, kind)),
            )
            reply = failover_engine.chat("Translate Chinese to English.", '[{"id":"1","text":"测试 1"}]')
            self.assertIn(fake_translation("测试 1", "xx"), reply)
            self.assertEqual(switches, [(blocked_conn.id, backup_conn.id, FAILURE_QUOTA)])
            health_blocked = get_subscription_account_health("codex", cred_blocked["prefix"])
            self.assertEqual(health_blocked.state, SUBSCRIPTION_ACCOUNT_COOLING_DOWN)
            self.assertIsNotNone(health_blocked.reset_at)
            assert health_blocked.reset_at is not None
            self.assertAlmostEqual(health_blocked.reset_at, cred_blocked_dt.timestamp(), delta=5.0)

    # ── 5. Auth-invalid marks re-login without retry storm ───────────────────

    def test_auth_invalid_marks_relogin_without_retry_storm_e2e(self) -> None:
        cred, sub_conn = self._add_subscription_translation_connection(
            name="codex-revoked.json",
            email="revoked@example.com",
            label="Revoked Sub",
            max_concurrency=2,
        )
        prefix = cred["prefix"]
        self.proxy_state.auth_invalid_prefixes.add(prefix)
        self.proxy_state.refresh_behavior["codex-revoked.json"] = "fail"

        work_dir = self.app_data_dir / "e2e_auth"
        out_dir = self.app_data_dir / "e2e_auth_out"
        work_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        # 8 distinct cells with batch_items=1 would create 8 batches if a retry storm occurred
        rows = [(f"电气工程条目 {i}", f"编号 {i}") for i in range(1, 5)]
        xlsx_in = _create_sample_xlsx(work_dir / "auth_fail.xlsx", rows)

        settings = load_settings()
        _configure_clean_translation_settings(settings, output_dir=out_dir)
        settings.rate.excel.batch_items = 1
        save_settings(settings)

        registry = TaskResourceRegistry()
        api_ctx = task_api_context_for_page(load_settings(), "excel_translate")
        sig = ("subscription", "codex", prefix, "")
        attempt = registry.reserve_task(
            owner_key="e2e-auth-standalone",
            owner_label="E2E Auth Standalone",
            task_type="excel",
            group_capacities=api_ctx.group_concurrency,
            group_starts=api_ctx.group_starts,
        )
        assert attempt.lease is not None
        scheduler = attempt.lease.scheduler_for(sig)

        try:
            runner = TaskRunner(
                scan_path(xlsx_in),
                load_settings(),
                source_root=work_dir,
                source_lang="zh",
                api_scheduler=scheduler,
            )
            msgs = _drain_runner(runner)
        finally:
            attempt.lease.release()

        # Must fail fast with ErrorMsg (no bogus output file full of untranslated text)
        error_msgs = [m for m in msgs if isinstance(m, ErrorMsg)]
        done_msgs = [m for m in msgs if isinstance(m, DoneMsg)]
        self.assertEqual(done_msgs, [])
        self.assertEqual(len(error_msgs), 1)
        self.assertEqual(list(out_dir.rglob("*.xlsx")), [])

        # Marked sign_in_required and NO retry storm
        health = get_subscription_account_health("codex", prefix)
        self.assertEqual(health.state, SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED)
        self.assertEqual(len(self.proxy_state.refresh_calls), 1)
        self.assertLessEqual(len(self.proxy_state.chat_requests), 2)

        # With a backup API-key connection, failover switches immediately with auth_invalid
        clear_subscription_account_health()
        self.proxy_state.refresh_calls.clear()
        self.proxy_state.chat_requests.clear()
        with FakeModelServer() as backup_server:
            s_fb = load_settings()
            backup_conn = add_role_connection(
                s_fb,
                ROLE_TRANSLATION,
                label="Backup Cloud Key",
                connection_mode="cloud",
                provider="custom_openai",
                base_url=backup_server.base_url,
                model="fake-model",
            )
            save_settings(s_fb)
            save_connection_key(backup_conn.id, "sk-backup-auth-failover")

            switches: list[tuple[str, str, str]] = []
            engine = build_role_engine(
                load_settings(),
                ROLE_TRANSLATION,
                connection_ids=[sub_conn.id, backup_conn.id],
                on_switch=lambda prev, cur, kind, _err: switches.append((prev.id, cur.id, kind)),
            )
            reply = engine.chat("Translate Chinese to English.", '[{"id":"1","text":"配电箱"}]')
            self.assertIn(fake_translation("配电箱", "xx"), reply)
            self.assertEqual(switches, [(sub_conn.id, backup_conn.id, FAILURE_AUTH_INVALID)])
            self.assertEqual(
                get_subscription_account_health("codex", prefix).state,
                SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED,
            )
            self.assertLessEqual(len(self.proxy_state.refresh_calls), 1)

    # ── 6. Image roles refuse subscriptions ──────────────────────────────────

    def test_image_roles_refuse_subscriptions_end_to_end(self) -> None:
        self.assertTrue(role_supports_subscription(ROLE_TRANSLATION))
        self.assertTrue(role_supports_subscription(ROLE_CLEANER))
        self.assertFalse(role_supports_subscription(ROLE_IMAGE))
        self.assertFalse(role_supports_subscription(ROLE_PDF_REVIEW))

        cred, _sub_conn = self._add_subscription_translation_connection()
        prefix = cred["prefix"]

        client = TestClient(create_app())
        # Direct subscription mode on image role rejected via HTTP API
        direct_resp = client.put(
            "/api/models/roles/image",
            json={
                "source_role": "independent",
                "mode": "subscription",
                "sub_provider": "codex",
                "sub_account_id": prefix,
                "model": "gpt-6.1-sol",
            },
        )
        self.assertEqual(direct_resp.status_code, 422)

        # Following a subscription-backed translation role from image role also rejected
        follow_resp = client.put(
            "/api/models/roles/image",
            json={
                "source_role": ROLE_TRANSLATION,
                "model": "gpt-image-1",
            },
        )
        self.assertEqual(follow_resp.status_code, 422)

        # Preflight config check and build_engine enforce the same boundary
        for disallowed_role in (ROLE_IMAGE, ROLE_PDF_REVIEW):
            role_settings = settings_for_text_role(load_settings(), ROLE_TRANSLATION)
            setattr(role_settings, "_runtime_model_role", disallowed_role)
            check = check_translation_api_config(role_settings)
            self.assertFalse(check.ok)
            self.assertEqual(check.status, "unsupported_role")
            with self.assertRaises(ModelCapabilityError):
                build_engine(role_settings)

    # ── 7. API-key fake-model output deterministic & byte-identical ──────────

    def test_api_key_fake_model_excel_and_word_output_byte_identical(self) -> None:
        excel_rows = [
            ("工程名称", "桥梁下部结构 450"),
            ("混凝土浇筑", "钢筋加工安装 12.5"),
        ]
        word_paras = ["合同通用条款 2026", "质量验收与保修期 24"]
        word_table = [("项目", "施工单位")]

        with FakeModelServer() as cloud_server:
            def _run_once(tag: str, switch: str) -> tuple[dict[str, bytes], dict[str, bytes]]:
                with patch.dict(os.environ, {"TRANSLATOR_ENABLE_SUBSCRIPTION": switch}):
                    return _run_in_env(tag)

            def _run_in_env(tag: str) -> tuple[dict[str, bytes], dict[str, bytes]]:
                # Start each run from a clean TM database so both runs execute the identical API path
                for tm_name in ("tm.db", "tm.db-wal", "tm.db-shm"):
                    tm_file = self.app_data_dir / tm_name
                    if tm_file.exists():
                        tm_file.unlink()
                clear_protocol_cache()
                run_root = self.app_data_dir / f"cloud_det_{tag}"
                in_dir = run_root / "in"
                out_xlsx_dir = run_root / "out_xlsx"
                out_docx_dir = run_root / "out_docx"
                in_dir.mkdir(parents=True, exist_ok=True)
                out_xlsx_dir.mkdir(parents=True, exist_ok=True)
                out_docx_dir.mkdir(parents=True, exist_ok=True)

                xlsx_in = _create_sample_xlsx(in_dir / "det.xlsx", excel_rows)
                docx_in = _create_sample_docx(in_dir / "det.docx", word_paras, word_table)

                settings = load_settings()
                settings.engine.connections.clear()
                cloud_conn = add_role_connection(
                    settings,
                    ROLE_TRANSLATION,
                    label="Cloud Fake API",
                    connection_mode="cloud",
                    provider="custom_openai",
                    base_url=cloud_server.base_url,
                    model="fake-model",
                )
                settings.engine.mode = "cloud"
                settings.engine.cloud_provider = "custom_openai"
                settings.engine.cloud_model = "fake-model"
                settings.engine.cloud_base_url = cloud_server.base_url
                _configure_clean_translation_settings(settings, output_dir=out_xlsx_dir)
                settings.word_output.custom_output_dir = str(out_docx_dir)
                save_settings(settings)
                save_connection_key(cloud_conn.id, "sk-cloud-deterministic-e2e")

                # Subscription proxy must never be called for a Cloud API-key run
                with patch.object(
                    subscription_proxy,
                    "ensure_proxy_started",
                    side_effect=AssertionError("subscription proxy must not start for API-key mode"),
                ):
                    excel_msgs = _drain_runner(
                        TaskRunner(
                            scan_path(xlsx_in),
                            load_settings(),
                            source_root=in_dir,
                            source_lang="zh",
                        )
                    )
                    word_msgs = _drain_runner(
                        WordTaskRunner(
                            scan_word_path(docx_in),
                            load_settings(),
                            source_root=in_dir,
                            source_lang="zh",
                        )
                    )

                self.assertEqual([m for m in excel_msgs if isinstance(m, ErrorMsg)], [])
                self.assertEqual([m for m in word_msgs if isinstance(m, ErrorMsg)], [])
                out_xlsx = list(out_xlsx_dir.rglob("*.xlsx"))[0]
                out_docx = list(out_docx_dir.rglob("*.docx"))[0]
                xlsx_parts = _zip_member_bytes(
                    out_xlsx,
                    ("xl/worksheets/sheet1.xml", "xl/sharedStrings.xml"),
                )
                docx_parts = _zip_member_bytes(out_docx, ("word/document.xml",))
                return xlsx_parts, docx_parts

            # 订阅登录开关关（默认）和开两种情况下，API Key 连接的输出逐字节相同。
            xlsx_1, docx_1 = _run_once("run1", "0")
            xlsx_2, docx_2 = _run_once("run2", "1")

        self.assertTrue(xlsx_1)
        self.assertTrue(docx_1)
        self.assertEqual(xlsx_1, xlsx_2)
        self.assertEqual(docx_1, docx_2)
        # Verify the translated XML carries deterministic fake_translation outputs
        xlsx_blob = b"".join(xlsx_1.values()).decode("utf-8")
        for col_a, col_b in excel_rows:
            self.assertIn(fake_translation(col_a, "xx"), xlsx_blob)
            self.assertIn(fake_translation(col_b, "xx"), xlsx_blob)
        docx_blob = docx_1["word/document.xml"].decode("utf-8")
        for p in word_paras:
            self.assertIn(fake_translation(p, "xx"), docx_blob)
        for left, right in word_table:
            self.assertIn(fake_translation(left, "xx"), docx_blob)
            self.assertIn(fake_translation(right, "xx"), docx_blob)
