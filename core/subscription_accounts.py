"""OAuth subscription account management and local-proxy routing bridge.

Wraps the managed CLIProxyAPI ``/v8/management`` REST surface obtained through
:func:`core.subscription_proxy.ensure_proxy_started` and
:class:`core.subscription_proxy.ProxyEndpoint`:

- Start OAuth sign-in (browser callback and device-code flows)
- Submit manual OAuth callback & poll OAuth session status / cancel sessions
- Bind a unique per-account routing ``prefix`` (``acct_<id>``) so each
  connection deterministically hits its own account on the local proxy
- Query account status / health / cooldown / usage counters and sign out
- Fetch per-account model catalogs
- Actively refresh expired tokens once before raising a re-auth / fallback error

Security boundaries:
- Management requests only talk to loopback ``127.0.0.1`` with ``trust_env=False``.
- ``X-Management-Key``, local proxy ``api_key``, and OAuth tokens are never
  written to logs, exception messages, ``repr()``, or JSON responses.
- Any credential files written or refreshed by CLIProxyAPI have their OS
  permissions tightened via :mod:`core.subscription_auth_store`.

This module lives under ``core/`` and must not import from ``api/``.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from loguru import logger

from config import (
    SUBSCRIPTION_CONCURRENCY_DEFAULT,
    SUBSCRIPTION_CONCURRENCY_MAX,
    SUBSCRIPTION_CONCURRENCY_MIN,
    SUBSCRIPTION_CONCURRENCY_WARN_THRESHOLD,
    SUBSCRIPTION_PROVIDERS,
)
from core import subscription_auth_store, subscription_gate, subscription_proxy
# 导入时也把订阅连接的限流/额度/授权分类和账号健康表登记到通用并发层（见该模块说明）。
from core import subscription_concurrency
from core.model_catalog import ModelCatalogResult
from core.subscription_proxy import (
    ProxyEndpoint,
    SubscriptionProxyError,
    SubscriptionProxyNotInstalledError,
)

DEFAULT_MANAGEMENT_TIMEOUT_SECONDS = 15.0
DEFAULT_MODEL_FETCH_TIMEOUT_SECONDS = 15.0
ACCOUNT_PREFIX_HEADER = "acct_"

_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_TOKEN_FIELD_RE = re.compile(
    r'(?i)("?(?:access_token|refresh_token|id_token|client_secret|management_secret|secret_key|x-management-key)"?\s*[:=]\s*"?)([^\s",}&;]+)'
)
_SK_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")

_PROVIDER_FLOW: dict[str, str] = {
    "codex": "browser",
    "kimi": "device",
    "copilot": "device",
    "claude": "browser",
    "antigravity": "browser",
}
_HIGH_RISK_PROVIDERS = frozenset({"claude", "antigravity"})
_PROVIDER_ALIASES: dict[str, str] = {
    "codex": "codex",
    "openai": "codex",
    "chatgpt": "codex",
    "openai-codex": "codex",
    "kimi": "kimi",
    "kimi-ai": "kimi",
    "kimi-code": "kimi",
    "kimi_code": "kimi",
    "copilot": "copilot",
    "github-copilot": "copilot",
    "github_copilot": "copilot",
    "claude": "claude",
    "anthropic": "claude",
    "antigravity": "antigravity",
    "google": "antigravity",
    "gemini": "antigravity",
    "google-ultra": "antigravity",
    "google_ultra": "antigravity",
    "gemini-cli": "antigravity",
}
_CANONICAL_PROVIDERS = frozenset(SUBSCRIPTION_PROVIDERS.values())
_PROVIDER_LABELS: dict[str, str] = {
    value: label for label, value in SUBSCRIPTION_PROVIDERS.items()
}

_TOKEN_EXPIRED_MARKERS = (
    "invalid_grant",
    "token expired",
    "token_expired",
    "expired token",
    "access token expired",
    "refresh token invalid",
    "requires_sign_in",
    "re-authenticate",
    "reauthenticate",
    "unauthorized",
    "invalid_token",
    "oauth token",
    "sign in required",
)
_REFRESH_NEEDED_RENEWAL_STATES = frozenset(
    {
        "expired",
        "refresh_required",
        "refresh_due",
        "refresh_failed",
        "failed",
        "sign_in_required",
        "needs_refresh",
    }
)


class SubscriptionAccountError(RuntimeError):
    """Base error for subscription OAuth account management and routing."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        code: str = "subscription_error",
        no_replay: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code or "subscription_error")
        self.no_replay = bool(no_replay)


class SubscriptionProviderError(SubscriptionAccountError):
    """Raised when an unsupported subscription provider is requested."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            status_code=422,
            code="unsupported_provider",
            no_replay=True,
        )


class SubscriptionAccountNotFoundError(SubscriptionAccountError):
    """Raised when a configured subscription account cannot be found."""

    def __init__(self, message: str = "找不到已登录的订阅账号，请先重新授权登录。") -> None:
        super().__init__(
            message,
            status_code=401,
            code="account_not_found",
            no_replay=True,
        )


class SubscriptionReauthRequiredError(SubscriptionAccountError):
    """Raised when OAuth credentials expired or were revoked and refresh failed."""

    requires_sign_in = True

    def __init__(
        self,
        message: str = "订阅账号登录已失效，尝试刷新令牌失败，请重新授权登录或切换备用连接。",
        *,
        account_id: str = "",
    ) -> None:
        super().__init__(
            message,
            status_code=401,
            code="sign_in_required",
            no_replay=True,
        )
        self.account_id = str(account_id or "").strip()


class SubscriptionQuotaBlockedError(SubscriptionAccountError):
    """Raised when a subscription account's rolling quota window is exhausted."""

    quota_blocked = True

    def __init__(
        self,
        message: str = "订阅账号当前周期额度已用尽，请等待额度恢复或切换备用连接。",
        *,
        account_id: str = "",
        reset_at: str = "",
    ) -> None:
        super().__init__(
            message,
            status_code=402,
            code="quota_blocked",
            no_replay=True,
        )
        self.account_id = str(account_id or "").strip()
        self.reset_at = str(reset_at or "").strip()


class SubscriptionOAuthError(SubscriptionAccountError):
    """Raised when starting, completing, or polling an OAuth session fails."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(
            message,
            status_code=status_code,
            code="oauth_error",
            no_replay=True,
        )


def normalize_subscription_provider(provider: str, *, strict: bool = False) -> str:
    """Normalize a subscription provider key (e.g. ``anthropic`` -> ``claude``)."""
    raw = str(provider or "").strip().lower()
    if not raw:
        if strict:
            raise SubscriptionProviderError("请先选择订阅服务商。")
        return ""
    canonical = _PROVIDER_ALIASES.get(raw, raw)
    if canonical in _CANONICAL_PROVIDERS:
        return canonical
    if strict:
        supported = "、".join(sorted(_CANONICAL_PROVIDERS))
        raise SubscriptionProviderError(
            f"不支持的订阅服务商：{provider}（可选：{supported}）。"
        )
    return canonical


def subscription_provider_label(provider: str) -> str:
    canonical = normalize_subscription_provider(provider, strict=False)
    return _PROVIDER_LABELS.get(canonical, str(provider or "").strip())


def list_subscription_providers() -> list[dict[str, Any]]:
    """Return UI/API metadata for every supported OAuth subscription provider."""
    items: list[dict[str, Any]] = []
    for label, provider_id in SUBSCRIPTION_PROVIDERS.items():
        items.append(
            {
                "id": provider_id,
                "label": label,
                "auth_flow": _PROVIDER_FLOW.get(provider_id, "browser"),
                "high_risk": provider_id in _HIGH_RISK_PROVIDERS,
                "default_concurrency": SUBSCRIPTION_CONCURRENCY_DEFAULT,
                "min_concurrency": SUBSCRIPTION_CONCURRENCY_MIN,
                "max_concurrency": SUBSCRIPTION_CONCURRENCY_MAX,
                "warn_concurrency_above": SUBSCRIPTION_CONCURRENCY_WARN_THRESHOLD,
            }
        )
    return items


def list_available_subscription_providers() -> list[dict[str, Any]]:
    """Return supported OAuth subscription providers when the feature switch is on."""
    if not subscription_gate.is_subscription_enabled():
        return []
    return list_subscription_providers()


def is_valid_account_prefix(prefix: str) -> bool:
    return bool(_PREFIX_RE.match(str(prefix or "").strip()))


def make_account_prefix(
    auth_id: str,
    *,
    existing_prefixes: Iterable[str] = (),
) -> str:
    """Derive a stable, PII-free per-account routing prefix ``acct_<hash>``."""
    seed = str(auth_id or "").strip()
    if not seed:
        raise ValueError("auth_id 不能为空，无法生成账号路由前缀。")
    taken = {str(item or "").strip() for item in existing_prefixes if str(item or "").strip()}
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    candidate = f"{ACCOUNT_PREFIX_HEADER}{digest[:10]}"
    if candidate not in taken:
        return candidate
    for suffix in range(2, 100):
        alt = f"{ACCOUNT_PREFIX_HEADER}{digest[:10]}_{suffix}"
        if alt not in taken:
            return alt
    return f"{ACCOUNT_PREFIX_HEADER}{digest[:16]}"


def prefixed_model_name(prefix: str, model: str) -> str:
    """Prepend ``<prefix>/`` to ``model`` unless already prefixed."""
    clean_model = str(model or "").strip()
    clean_prefix = str(prefix or "").strip().strip("/")
    if not clean_model:
        return ""
    if not clean_prefix:
        return clean_model
    marker = f"{clean_prefix}/"
    if clean_model.startswith(marker):
        return clean_model
    return f"{marker}{clean_model}"


def strip_model_prefix(prefix: str, model: str) -> str:
    """Remove a leading ``<prefix>/`` from ``model`` when present."""
    clean_model = str(model or "").strip()
    clean_prefix = str(prefix or "").strip().strip("/")
    if not clean_model or not clean_prefix:
        return clean_model
    marker = f"{clean_prefix}/"
    if clean_model.startswith(marker):
        return clean_model[len(marker) :]
    return clean_model


def redact_subscription_secrets(
    text: str,
    *,
    endpoint: ProxyEndpoint | None = None,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Scrub management secrets, local API keys, and OAuth tokens from text."""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    secrets_to_hide: list[str] = []
    if endpoint is not None:
        if endpoint.management_secret:
            secrets_to_hide.append(endpoint.management_secret)
        if endpoint.api_key:
            secrets_to_hide.append(endpoint.api_key)
    for secret in extra_secrets:
        if secret:
            secrets_to_hide.append(str(secret))
    for secret in secrets_to_hide:
        cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = _BEARER_TOKEN_RE.sub("Bearer [redacted]", cleaned)
    cleaned = _TOKEN_FIELD_RE.sub(r"\1[redacted]", cleaned)
    cleaned = _SK_SECRET_RE.sub("[redacted]", cleaned)
    return cleaned


def _parse_iso_utc(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _status_code_from_exc(exc: BaseException) -> int:
    code = getattr(exc, "status_code", None)
    if code is None:
        response = getattr(exc, "response", None)
        code = getattr(response, "status_code", None)
    return _coerce_int(code, 0)


def is_token_expired_error(exc: BaseException) -> bool:
    """Return whether ``exc`` signals an expired or revoked OAuth token."""
    if isinstance(exc, SubscriptionReauthRequiredError):
        return True
    if _status_code_from_exc(exc) == 401:
        return True
    text = str(exc or "").casefold()
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            text = f"{text} {str(response.text or '').casefold()}"
        except Exception as inner:  # noqa: BLE001 - best-effort body inspection
            logger.debug(f"[订阅账号] 读取异常响应正文失败，已忽略：{type(inner).__name__}")
    return any(marker in text for marker in _TOKEN_EXPIRED_MARKERS)


def is_quota_blocked_error(exc: BaseException) -> bool:
    """Return whether ``exc`` signals periodic subscription quota exhaustion.

    Delegates to :func:`core.subscription_concurrency.classify_upstream_error`
    so short-term 429 messages (for example OpenAI's ``Rate limit reached`` or
    per-minute rate quotas) stay in the adaptive slowdown/retry path instead of
    being misclassified as periodic quota exhaustion.
    """
    if isinstance(exc, SubscriptionQuotaBlockedError):
        return True
    return (
        subscription_concurrency.classify_upstream_error(exc, subscription=True).kind
        == subscription_concurrency.ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED
    )


@dataclass(frozen=True)
class OAuthStartResult:
    """Result of initiating an OAuth browser or device-code login flow."""

    provider: str
    state: str
    flow: str
    auth_url: str
    user_code: str = ""
    verification_uri: str = ""
    expires_in: int = 0
    target_auth_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "state": self.state,
            "flow": self.flow,
            "auth_url": self.auth_url,
            "user_code": self.user_code,
            "verification_uri": self.verification_uri,
            "expires_in": self.expires_in,
            "target_auth_id": self.target_auth_id,
        }


@dataclass(frozen=True)
class SubscriptionAccount:
    """Sanitized status and routing metadata for one OAuth subscription account."""

    account_id: str
    auth_id: str
    name: str
    provider: str
    raw_provider: str
    prefix: str
    email: str = ""
    label: str = ""
    account_type: str = ""
    status: str = "active"
    raw_status: str = ""
    status_message: str = ""
    disabled: bool = False
    unavailable: bool = False
    requires_sign_in: bool = False
    quota_blocked: bool = False
    recovery_stage: str = ""
    renewal_state: str = ""
    next_retry_after: str = ""
    access_token_expires_at: str = ""
    last_refresh: str = ""
    success_count: int = 0
    failed_count: int = 0

    @property
    def display_label(self) -> str:
        base = self.label or self.email or self.prefix or self.auth_id
        if self.account_type and self.account_type.lower() not in base.lower():
            return f"{base} ({self.account_type})"
        return base

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "auth_id": self.auth_id,
            "name": self.name,
            "provider": self.provider,
            "provider_label": subscription_provider_label(self.provider),
            "prefix": self.prefix,
            "email": self.email,
            "label": self.label,
            "display_label": self.display_label,
            "account_type": self.account_type,
            "status": self.status,
            "status_message": self.status_message,
            "disabled": self.disabled,
            "unavailable": self.unavailable,
            "requires_sign_in": self.requires_sign_in,
            "quota_blocked": self.quota_blocked,
            "recovery_stage": self.recovery_stage,
            "renewal_state": self.renewal_state,
            "next_retry_after": self.next_retry_after,
            "access_token_expires_at": self.access_token_expires_at,
            "last_refresh": self.last_refresh,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
        }


@dataclass(frozen=True)
class OAuthPollResult:
    """Result of polling an active OAuth browser or device-code session."""

    state: str
    status: str
    error: str = ""
    auth_id: str = ""
    account: SubscriptionAccount | None = None
    models: list[str] = field(default_factory=list)
    adopted: bool = False
    requires_sign_in: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "status": self.status,
            "error": self.error,
            "auth_id": self.auth_id,
            "account": self.account.to_dict() if self.account is not None else None,
            "models": list(self.models),
            "adopted": self.adopted,
            "requires_sign_in": self.requires_sign_in,
        }


@dataclass(frozen=True)
class SubscriptionRoute:
    """Resolved loopback proxy target and prefixed model for one subscription account."""

    base_url: str
    api_key: str
    routed_model: str
    raw_model: str
    prefix: str
    account_id: str
    auth_id: str
    credential_name: str
    provider: str
    pending_error: SubscriptionAccountError | None = None

    def __repr__(self) -> str:
        return (
            f"SubscriptionRoute(base_url={self.base_url!r}, routed_model={self.routed_model!r}, "
            f"provider={self.provider!r}, account_id={self.account_id!r}, "
            f"prefix={self.prefix!r}, has_pending_error={self.pending_error is not None!r})"
        )


@dataclass
class _OAuthSessionMeta:
    provider: str
    flow: str
    target_prefix: str = ""
    target_auth_id: str = ""


def _read_prefix_from_auth_file(auth_dir: Path | None, filename: str) -> str:
    """Read ONLY the non-secret ``prefix`` field from a credential JSON inside ``auth_dir``."""
    if auth_dir is None or not filename:
        return ""
    cleaned = Path(filename).name
    if cleaned != filename or cleaned in {".", ".."}:
        return ""
    candidate = auth_dir / cleaned
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return ""
        candidate.resolve().relative_to(auth_dir.resolve())
        payload = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"[订阅账号] 读取凭据文件前缀失败，已忽略：{type(exc).__name__}")
        return ""
    if not isinstance(payload, dict):
        return ""
    raw_prefix = str(payload.get("prefix") or "").strip()
    return raw_prefix if is_valid_account_prefix(raw_prefix) else ""


def _account_needs_refresh(account: SubscriptionAccount, *, now: datetime | None = None) -> bool:
    """Return whether an account should trigger an active token refresh before routing."""
    if account.disabled:
        return False
    if account.requires_sign_in:
        return True
    if account.renewal_state.lower() in _REFRESH_NEEDED_RENEWAL_STATES:
        return True
    if "token expired" in account.status_message.lower():
        return True
    expires = _parse_iso_utc(account.access_token_expires_at)
    if expires is not None:
        current = now or _now_utc()
        if expires <= current:
            return True
    return False


class SubscriptionAccountService:
    """Client and coordinator over CLIProxyAPI ``/v8/management``."""

    def __init__(
        self,
        *,
        endpoint_provider: Callable[[], ProxyEndpoint] | None = None,
        running_endpoint_provider: Callable[[], ProxyEndpoint | None] | None = None,
        timeout_seconds: float = DEFAULT_MANAGEMENT_TIMEOUT_SECONDS,
    ) -> None:
        self._endpoint_provider = endpoint_provider or (lambda: subscription_proxy.ensure_proxy_started())
        self._running_endpoint_provider = (
            running_endpoint_provider or (lambda: subscription_proxy.get_default_proxy().endpoint())
        )
        self._timeout = float(timeout_seconds)
        self._lock = threading.RLock()
        self._oauth_sessions: dict[str, _OAuthSessionMeta] = {}
        self._bound_prefixes: dict[str, str] = {}
        self._refresh_locks: dict[str, threading.Lock] = {}

    def _endpoint(self, *, ensure_started: bool = True) -> ProxyEndpoint | None:
        if ensure_started:
            return self._endpoint_provider()
        return self._running_endpoint_provider()

    def _refresh_lock_for(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._refresh_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._refresh_locks[key] = lock
            return lock

    def _tighten_auth_dir(self, endpoint: ProxyEndpoint) -> None:
        try:
            subscription_auth_store.tighten_subscription_auth_permissions(endpoint.auth_dir)
        except Exception as exc:  # noqa: BLE001 - best-effort OS permission hardening
            logger.debug(f"[订阅账号] 收紧凭据目录权限失败，已忽略：{type(exc).__name__}")

    def _management_request(
        self,
        endpoint: ProxyEndpoint,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        url = f"{endpoint.management_base_url.rstrip('/')}/{path.lstrip('/')}"
        headers = {
            "X-Management-Key": endpoint.management_secret,
            "Accept": "application/json",
        }
        try:
            with httpx.Client(
                trust_env=False,
                follow_redirects=False,
                timeout=timeout or self._timeout,
            ) as client:
                response = client.request(
                    method.upper(),
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            safe_detail = redact_subscription_secrets(str(exc), endpoint=endpoint)
            logger.warning(f"[订阅账号] 本地管理接口请求失败：{method.upper()} {path} -> {safe_detail}")
            raise SubscriptionProxyError(f"订阅代理管理接口通信失败：{safe_detail}") from exc

        payload: Any = None
        if response.content:
            try:
                payload = response.json()
            except ValueError:
                payload = {"raw": redact_subscription_secrets(response.text[:300], endpoint=endpoint)}
        return response.status_code, payload

    def _extract_error(self, payload: Any, endpoint: ProxyEndpoint, fallback: str) -> str:
        if isinstance(payload, dict):
            raw = payload.get("error") or payload.get("message") or payload.get("detail") or ""
            if isinstance(raw, dict):
                raw = raw.get("message") or raw.get("error") or ""
            text = str(raw or "").strip()
            if text:
                return redact_subscription_secrets(text, endpoint=endpoint)
        return fallback

    def _parse_account(
        self,
        entry: dict[str, Any],
        endpoint: ProxyEndpoint,
    ) -> SubscriptionAccount | None:
        source = str(entry.get("source") or "").strip().lower()
        account_type = str(entry.get("account_type") or "").strip()
        if source == "config" or account_type.lower() == "api_key":
            return None

        auth_id = str(entry.get("id") or entry.get("name") or "").strip()
        name = str(entry.get("name") or auth_id).strip()
        if not auth_id:
            return None

        raw_provider = str(
            entry.get("oauth_provider")
            or entry.get("provider")
            or entry.get("type")
            or ""
        ).strip()
        provider = normalize_subscription_provider(raw_provider, strict=False)

        raw_prefix = str(entry.get("prefix") or "").strip()
        if not raw_prefix and isinstance(entry.get("metadata"), dict):
            raw_prefix = str(entry["metadata"].get("prefix") or "").strip()
        if not is_valid_account_prefix(raw_prefix):
            with self._lock:
                raw_prefix = self._bound_prefixes.get(auth_id) or self._bound_prefixes.get(name) or ""
        if not is_valid_account_prefix(raw_prefix):
            raw_prefix = _read_prefix_from_auth_file(endpoint.auth_dir, name)
        if is_valid_account_prefix(raw_prefix):
            with self._lock:
                self._bound_prefixes[auth_id] = raw_prefix
                self._bound_prefixes[name] = raw_prefix

        email = str(entry.get("email") or "").strip()
        account_name = str(entry.get("account") or "").strip()
        label = str(entry.get("label") or "").strip() or email or account_name or name
        if not account_type and isinstance(entry.get("id_token"), dict):
            account_type = str(entry["id_token"].get("plan_type") or "").strip()

        disabled = bool(entry.get("disabled"))
        unavailable = bool(entry.get("unavailable"))
        requires_sign_in = bool(entry.get("requires_sign_in"))
        recovery_stage = str(entry.get("recovery_stage") or "").strip()
        quota_blocked = bool(entry.get("quota_blocked")) or recovery_stage == "quota_blocked"
        renewal_state = str(entry.get("renewal_state") or "").strip()
        raw_status = str(entry.get("status") or "").strip().lower()
        status_message = redact_subscription_secrets(
            str(entry.get("status_message") or "").strip(),
            endpoint=endpoint,
        )
        next_retry_after = str(entry.get("next_retry_after") or "").strip()
        expires_at = str(entry.get("access_token_expires_at") or "").strip()
        last_refresh = str(entry.get("last_refresh") or "").strip()

        next_retry_dt = _parse_iso_utc(next_retry_after)
        cooling = quota_blocked or (
            next_retry_dt is not None and next_retry_dt > _now_utc() and (unavailable or raw_status != "active")
        )
        if disabled or raw_status == "disabled":
            unified_status = "disabled"
        elif requires_sign_in:
            unified_status = "sign_in_required"
        elif cooling:
            unified_status = "cooling_down"
        elif unavailable or raw_status == "error":
            unified_status = "error"
        else:
            unified_status = "active"

        return SubscriptionAccount(
            account_id=raw_prefix or auth_id,
            auth_id=auth_id,
            name=name,
            provider=provider,
            raw_provider=raw_provider,
            prefix=raw_prefix,
            email=email,
            label=label,
            account_type=account_type,
            status=unified_status,
            raw_status=raw_status,
            status_message=status_message,
            disabled=disabled,
            unavailable=unavailable,
            requires_sign_in=requires_sign_in,
            quota_blocked=quota_blocked,
            recovery_stage=recovery_stage,
            renewal_state=renewal_state,
            next_retry_after=next_retry_after,
            access_token_expires_at=expires_at,
            last_refresh=last_refresh,
            success_count=_coerce_int(entry.get("success"), 0),
            failed_count=_coerce_int(entry.get("failed"), 0),
        )

    def _find_account(
        self,
        accounts: list[SubscriptionAccount],
        account_id: str,
        *,
        provider: str = "",
    ) -> SubscriptionAccount | None:
        wanted = str(account_id or "").strip()
        wanted_provider = normalize_subscription_provider(provider, strict=False) if provider else ""
        if not wanted:
            return None
        for acct in accounts:
            if wanted_provider and acct.provider and acct.provider != wanted_provider:
                continue
            if wanted in {acct.account_id, acct.prefix, acct.auth_id, acct.name}:
                return acct
        return None

    def list_accounts(
        self,
        *,
        provider: str = "",
        ensure_started: bool = True,
    ) -> list[SubscriptionAccount]:
        """List OAuth subscription accounts currently known to CLIProxyAPI."""
        wanted_provider = normalize_subscription_provider(provider, strict=False) if provider else ""
        endpoint = self._endpoint(ensure_started=ensure_started)
        if endpoint is None:
            return []
        status_code, payload = self._management_request(endpoint, "GET", "/credentials")
        if status_code != 200 or not isinstance(payload, dict):
            detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
            raise SubscriptionAccountError(
                f"无法获取订阅账号列表：{detail}",
                status_code=status_code or 502,
            )
        raw_items = payload.get("files")
        if not isinstance(raw_items, list):
            creds = payload.get("credentials")
            raw_items = creds if isinstance(creds, list) else []
        accounts: list[SubscriptionAccount] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            parsed = self._parse_account(item, endpoint)
            if parsed is None:
                continue
            if wanted_provider and parsed.provider != wanted_provider:
                continue
            accounts.append(parsed)
        return accounts

    def get_account_status(
        self,
        account_id: str,
        *,
        provider: str = "",
        ensure_started: bool = True,
    ) -> SubscriptionAccount | None:
        """Query the latest health, cooldown, and usage counters for one account."""
        accounts = self.list_accounts(provider=provider, ensure_started=ensure_started)
        return self._find_account(accounts, account_id, provider=provider)

    def start_oauth_login(
        self,
        provider: str,
        *,
        target_account_id: str = "",
        is_webui: bool = True,
        verify: bool = False,
        verify_model: str = "",
    ) -> OAuthStartResult:
        """Initiate an OAuth browser callback or device-code login flow."""
        canonical = normalize_subscription_provider(provider, strict=True)
        endpoint = self._endpoint(ensure_started=True)
        assert endpoint is not None

        target_auth_id = ""
        target_prefix = ""
        if str(target_account_id or "").strip():
            existing = self.get_account_status(target_account_id, provider=canonical, ensure_started=True)
            if existing is not None:
                target_auth_id = existing.auth_id
                target_prefix = existing.prefix

        body: dict[str, Any] = {
            "provider": canonical,
            "is_webui": bool(is_webui),
        }
        if target_auth_id:
            body["target_auth_id"] = target_auth_id
        if verify:
            body["verify"] = True
            if str(verify_model or "").strip():
                body["verify_model"] = str(verify_model).strip()

        status_code, payload = self._management_request(
            endpoint,
            "POST",
            "/oauth/auth-url",
            json_body=body,
        )
        if status_code != 200 or not isinstance(payload, dict):
            detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
            raise SubscriptionOAuthError(f"发起 OAuth 登录失败：{detail}", status_code=status_code or 502)

        state = str(payload.get("state") or "").strip()
        auth_url = str(payload.get("url") or payload.get("auth_url") or payload.get("verification_uri") or "").strip()
        user_code = str(payload.get("user_code") or "").strip()
        raw_flow = str(payload.get("flow") or "").strip().lower()
        flow = "device" if (raw_flow == "device" or bool(user_code)) else _PROVIDER_FLOW.get(canonical, "browser")
        verification_uri = str(payload.get("verification_uri") or (auth_url if flow == "device" else "")).strip()
        expires_in = _coerce_int(payload.get("expires_in"), 0)

        if not state or not auth_url:
            raise SubscriptionOAuthError("代理未返回有效的 OAuth 授权地址或状态标识。")

        with self._lock:
            self._oauth_sessions[state] = _OAuthSessionMeta(
                provider=canonical,
                flow=flow,
                target_prefix=target_prefix,
                target_auth_id=target_auth_id,
            )

        logger.info(f"[订阅账号] 已发起 OAuth 登录：provider={canonical} flow={flow}")
        return OAuthStartResult(
            provider=canonical,
            state=state,
            flow=flow,
            auth_url=auth_url,
            user_code=user_code,
            verification_uri=verification_uri,
            expires_in=expires_in,
            target_auth_id=str(payload.get("target_auth_id") or target_auth_id).strip(),
        )

    def submit_oauth_callback(
        self,
        *,
        provider: str = "",
        state: str = "",
        code: str = "",
        redirect_url: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        """Forward a browser OAuth callback URL or code to CLIProxyAPI."""
        endpoint = self._endpoint(ensure_started=True)
        assert endpoint is not None
        body: dict[str, Any] = {}
        if str(provider or "").strip():
            body["provider"] = normalize_subscription_provider(provider, strict=False)
        if str(state or "").strip():
            body["state"] = str(state).strip()
        if str(code or "").strip():
            body["code"] = str(code).strip()
        if str(redirect_url or "").strip():
            body["redirect_url"] = str(redirect_url).strip()
        if str(error or "").strip():
            body["error"] = str(error).strip()

        status_code, payload = self._management_request(
            endpoint,
            "POST",
            "/oauth/callback",
            json_body=body,
        )
        if status_code not in {200, 202}:
            detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
            raise SubscriptionOAuthError(f"提交 OAuth 回调失败：{detail}", status_code=status_code or 502)
        return {
            "ok": True,
            "status": str((payload or {}).get("status") or "ok") if isinstance(payload, dict) else "ok",
        }

    def poll_oauth_status(
        self,
        state: str,
        *,
        bind_prefix: bool = True,
        fetch_models: bool = True,
    ) -> OAuthPollResult:
        """Poll an OAuth browser or device-code login session.

        When login completes (``status == "ok"``), OS permissions on
        ``subscription-auth/`` are tightened, a unique ``acct_<id>`` prefix is
        bound to the credential, and available models are fetched best-effort.
        """
        clean_state = str(state or "").strip()
        if not clean_state:
            raise SubscriptionOAuthError("缺少 OAuth 会话状态标识（state）。", status_code=422)

        endpoint = self._endpoint(ensure_started=True)
        assert endpoint is not None

        status_code, payload = self._management_request(
            endpoint,
            "GET",
            "/oauth/status",
            params={"state": clean_state},
        )
        if status_code != 200 or not isinstance(payload, dict):
            detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
            raise SubscriptionOAuthError(f"查询 OAuth 登录状态失败：{detail}", status_code=status_code or 502)

        status = str(payload.get("status") or "").strip().lower()
        if status == "wait":
            return OAuthPollResult(state=clean_state, status="wait")
        if status == "error":
            err_msg = self._extract_error(payload, endpoint, "OAuth 登录失败。")
            with self._lock:
                self._oauth_sessions.pop(clean_state, None)
            return OAuthPollResult(state=clean_state, status="error", error=err_msg)
        if status != "ok":
            return OAuthPollResult(
                state=clean_state,
                status="error",
                error=f"未知的 OAuth 状态：{status or 'empty'}",
            )

        self._tighten_auth_dir(endpoint)

        with self._lock:
            session_meta = self._oauth_sessions.pop(clean_state, None)

        auth_id = str(payload.get("auth_id") or (session_meta.target_auth_id if session_meta else "")).strip()
        adopted = bool(payload.get("adopted", True))
        requires_sign_in = bool(payload.get("requires_sign_in", False))

        all_accounts = self.list_accounts(ensure_started=True)
        account: SubscriptionAccount | None = None
        if auth_id:
            account = self._find_account(all_accounts, auth_id)
        if account is None and session_meta is not None:
            provider_matches = [acct for acct in all_accounts if acct.provider == session_meta.provider]
            if provider_matches:
                account = provider_matches[-1]

        if account is not None and bind_prefix:
            desired_prefix = ""
            if session_meta is not None and is_valid_account_prefix(session_meta.target_prefix):
                desired_prefix = session_meta.target_prefix
            elif is_valid_account_prefix(account.prefix):
                desired_prefix = account.prefix
            else:
                existing_prefixes = [
                    item.prefix for item in all_accounts if item.auth_id != account.auth_id and item.prefix
                ]
                desired_prefix = make_account_prefix(account.auth_id, existing_prefixes=existing_prefixes)
            account = self.bind_account_prefix(
                account.auth_id,
                prefix=desired_prefix,
                provider=account.provider,
            )

        models: list[str] = []
        if account is not None and fetch_models and not requires_sign_in:
            try:
                catalog = self.fetch_account_models(account.account_id, provider=account.provider)
                if catalog.ok:
                    models = list(catalog.models)
            except Exception as exc:  # noqa: BLE001 - login itself already succeeded
                logger.debug(f"[订阅账号] 登录后预拉取模型列表失败，已忽略：{type(exc).__name__}")

        return OAuthPollResult(
            state=clean_state,
            status="ok",
            auth_id=account.auth_id if account is not None else auth_id,
            account=account,
            models=models,
            adopted=adopted,
            requires_sign_in=requires_sign_in,
        )

    def cancel_oauth_login(self, state: str) -> bool:
        """Cancel an in-progress OAuth browser or device-code session."""
        clean_state = str(state or "").strip()
        if not clean_state:
            raise SubscriptionOAuthError("缺少 OAuth 会话状态标识（state）。", status_code=422)
        with self._lock:
            self._oauth_sessions.pop(clean_state, None)
        endpoint = self._endpoint(ensure_started=False)
        if endpoint is None:
            return False
        status_code, payload = self._management_request(
            endpoint,
            "DELETE",
            "/oauth/session",
            params={"state": clean_state},
        )
        if status_code != 200:
            detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
            raise SubscriptionOAuthError(f"取消 OAuth 登录失败：{detail}", status_code=status_code or 502)
        return bool(payload.get("cancelled", True)) if isinstance(payload, dict) else True

    def bind_account_prefix(
        self,
        account_id: str,
        *,
        prefix: str = "",
        provider: str = "",
    ) -> SubscriptionAccount:
        """Bind a deterministic ``acct_<id>`` prefix to one credential via PATCH."""
        endpoint = self._endpoint(ensure_started=True)
        assert endpoint is not None

        accounts = self.list_accounts(ensure_started=True)
        target = self._find_account(accounts, account_id, provider=provider)
        if target is None:
            raise SubscriptionAccountNotFoundError()

        clean_prefix = str(prefix or "").strip()
        if clean_prefix:
            if not is_valid_account_prefix(clean_prefix):
                raise SubscriptionAccountError(
                    "账号路由前缀格式不合法，仅允许字母、数字、下划线和连字符。",
                    status_code=422,
                    code="invalid_prefix",
                    no_replay=True,
                )
        else:
            existing_prefixes = [
                item.prefix for item in accounts if item.auth_id != target.auth_id and item.prefix
            ]
            clean_prefix = (
                target.prefix
                if is_valid_account_prefix(target.prefix)
                else make_account_prefix(target.auth_id, existing_prefixes=existing_prefixes)
            )

        status_code, payload = self._management_request(
            endpoint,
            "PATCH",
            "/credentials/fields",
            json_body={"name": target.name, "prefix": clean_prefix},
        )
        if status_code != 200:
            detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
            raise SubscriptionAccountError(
                f"绑定账号路由前缀失败：{detail}",
                status_code=status_code or 502,
            )

        with self._lock:
            self._bound_prefixes[target.auth_id] = clean_prefix
            self._bound_prefixes[target.name] = clean_prefix
        self._tighten_auth_dir(endpoint)

        refreshed = self.get_account_status(target.auth_id, provider=target.provider, ensure_started=True)
        if refreshed is not None:
            return refreshed
        return SubscriptionAccount(
            account_id=clean_prefix,
            auth_id=target.auth_id,
            name=target.name,
            provider=target.provider,
            raw_provider=target.raw_provider,
            prefix=clean_prefix,
            email=target.email,
            label=target.label,
            account_type=target.account_type,
            status=target.status,
            raw_status=target.raw_status,
            status_message=target.status_message,
            disabled=target.disabled,
            unavailable=target.unavailable,
            requires_sign_in=target.requires_sign_in,
            quota_blocked=target.quota_blocked,
            recovery_stage=target.recovery_stage,
            renewal_state=target.renewal_state,
            next_retry_after=target.next_retry_after,
            access_token_expires_at=target.access_token_expires_at,
            last_refresh=target.last_refresh,
            success_count=target.success_count,
            failed_count=target.failed_count,
        )

    def sign_out_account(
        self,
        account_id: str,
        *,
        provider: str = "",
    ) -> dict[str, Any]:
        """Sign out one subscription account by deleting its credential via CLIProxyAPI."""
        wanted = str(account_id or "").strip()
        if not wanted:
            raise SubscriptionAccountError("缺少要退出的订阅账号标识。", status_code=422)

        endpoint = self._endpoint(ensure_started=True)
        assert endpoint is not None

        accounts = self.list_accounts(ensure_started=True)
        target = self._find_account(accounts, wanted, provider=provider)
        if target is None:
            return {
                "ok": True,
                "deleted": False,
                "account_id": wanted,
                "auth_id": "",
            }

        query = urlencode({"name": target.name})
        status_code, payload = self._management_request(
            endpoint,
            "DELETE",
            f"/credentials?{query}",
        )
        if status_code not in {200, 204, 404}:
            detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
            raise SubscriptionAccountError(
                f"退出订阅账号失败：{detail}",
                status_code=status_code or 502,
            )

        with self._lock:
            self._bound_prefixes.pop(target.auth_id, None)
            self._bound_prefixes.pop(target.name, None)

        logger.info(f"[订阅账号] 已退出订阅账号：provider={target.provider} prefix={target.prefix or target.auth_id}")
        return {
            "ok": True,
            "deleted": status_code != 404,
            "account_id": target.account_id,
            "auth_id": target.auth_id,
        }

    def refresh_account_token(
        self,
        account_id: str,
        *,
        provider: str = "",
    ) -> SubscriptionAccount:
        """Trigger an active OAuth token refresh for one account via CLIProxyAPI."""
        endpoint = self._endpoint(ensure_started=True)
        assert endpoint is not None

        accounts = self.list_accounts(ensure_started=True)
        target = self._find_account(accounts, account_id, provider=provider)
        if target is None:
            raise SubscriptionAccountNotFoundError()

        lock = self._refresh_lock_for(target.auth_id)
        with lock:
            status_code, payload = self._management_request(
                endpoint,
                "POST",
                "/credentials/refresh",
                json_body={"name": target.name},
            )
            self._tighten_auth_dir(endpoint)

            if status_code != 200 or not isinstance(payload, dict) or payload.get("ok") is False:
                detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
                logger.warning(
                    f"[订阅账号] 令牌刷新失败，需要重新登录：provider={target.provider} detail={detail}"
                )
                raise SubscriptionReauthRequiredError(
                    f"订阅账号登录已失效且刷新失败（{detail}），请重新授权登录或切换备用连接。",
                    account_id=target.account_id,
                )

            refreshed: SubscriptionAccount | None = None
            raw_auth = payload.get("auth")
            if isinstance(raw_auth, dict):
                refreshed = self._parse_account(raw_auth, endpoint)
            if refreshed is None:
                refreshed = self.get_account_status(target.auth_id, provider=target.provider, ensure_started=True)
            if refreshed is None:
                raise SubscriptionReauthRequiredError(account_id=target.account_id)
            if refreshed.requires_sign_in or refreshed.status == "sign_in_required":
                reason = refreshed.status_message or "refresh token invalid"
                raise SubscriptionReauthRequiredError(
                    f"订阅账号需要重新授权登录（{reason}）。",
                    account_id=refreshed.account_id,
                )
            return refreshed

    def _fetch_models_via_v1_fallback(
        self,
        endpoint: ProxyEndpoint,
        prefix: str,
    ) -> list[str]:
        url = f"{endpoint.api_base_url.rstrip('/')}/models"
        headers = {"Authorization": f"Bearer {endpoint.api_key}"}
        try:
            with httpx.Client(
                trust_env=False,
                follow_redirects=False,
                timeout=DEFAULT_MODEL_FETCH_TIMEOUT_SECONDS,
            ) as client:
                response = client.get(url, headers=headers)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:  # noqa: BLE001 - fallback failure reported by caller
            safe = redact_subscription_secrets(str(exc), endpoint=endpoint)
            logger.debug(f"[订阅账号] /v1/models 回退拉取失败：{safe}")
            return []

        raw_items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(raw_items, list):
            return []

        marker = f"{prefix}/" if prefix else ""
        models: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            model_id = str(item.get("id") or "").strip() if isinstance(item, dict) else str(item or "").strip()
            if not model_id:
                continue
            if marker:
                if not model_id.startswith(marker):
                    continue
                model_id = model_id[len(marker) :]
            if model_id and model_id not in seen:
                seen.add(model_id)
                models.append(model_id)
        return models

    def fetch_account_models(
        self,
        account_id: str,
        *,
        provider: str = "",
        refresh: bool = False,
    ) -> ModelCatalogResult:
        """Fetch available text models for one authorized subscription account."""
        del refresh  # CLIProxyAPI serves live registry models per credential.
        try:
            endpoint = self._endpoint(ensure_started=True)
        except SubscriptionProxyNotInstalledError as exc:
            return ModelCatalogResult(
                ok=False,
                models=[],
                status="component_not_installed",
                message=str(exc),
            )
        except SubscriptionProxyError as exc:
            return ModelCatalogResult(
                ok=False,
                models=[],
                status="proxy_unavailable",
                message=str(exc),
            )
        assert endpoint is not None

        account = self.get_account_status(account_id, provider=provider, ensure_started=True)
        if account is None:
            return ModelCatalogResult(
                ok=False,
                models=[],
                status="account_not_found",
                message="找不到已登录的订阅账号，请先授权登录。",
            )

        if _account_needs_refresh(account):
            try:
                account = self.refresh_account_token(account.account_id, provider=account.provider)
            except SubscriptionReauthRequiredError as exc:
                return ModelCatalogResult(
                    ok=False,
                    models=[],
                    status="sign_in_required",
                    message=str(exc),
                )

        if not account.prefix:
            try:
                account = self.bind_account_prefix(account.auth_id, provider=account.provider)
            except SubscriptionAccountError as exc:
                logger.debug(f"[订阅账号] 拉取模型前补绑前缀失败，已忽略：{exc}")

        status_code, payload = self._management_request(
            endpoint,
            "GET",
            "/credentials/models",
            params={"name": account.name},
            timeout=DEFAULT_MODEL_FETCH_TIMEOUT_SECONDS,
        )

        models: list[str] = []
        seen: set[str] = set()
        if status_code == 200 and isinstance(payload, dict):
            raw_models = payload.get("models")
            if not isinstance(raw_models, list):
                data_models = payload.get("data")
                raw_models = data_models if isinstance(data_models, list) else []
            for item in raw_models:
                raw_id = (
                    str(item.get("id") or item.get("model") or item.get("name") or "").strip()
                    if isinstance(item, dict)
                    else str(item or "").strip()
                )
                clean_id = strip_model_prefix(account.prefix, raw_id)
                if clean_id and clean_id not in seen:
                    seen.add(clean_id)
                    models.append(clean_id)

        if not models and account.prefix:
            models = self._fetch_models_via_v1_fallback(endpoint, account.prefix)

        if not models:
            if status_code not in {200, 404}:
                detail = self._extract_error(payload, endpoint, f"HTTP {status_code}")
                return ModelCatalogResult(
                    ok=False,
                    models=[],
                    status="request_failed",
                    message=f"获取订阅账号模型列表失败：{detail}",
                )
            return ModelCatalogResult(
                ok=False,
                models=[],
                status="empty_models",
                message="订阅代理已响应，但未返回该账号的可用模型列表。",
            )

        return ModelCatalogResult(
            ok=True,
            models=models,
            status="ok",
            message=f"已获取 {len(models)} 个可用订阅模型。",
        )

    def resolve_subscription_route(
        self,
        *,
        provider: str,
        account_id: str,
        model: str,
        allow_deferred_error: bool = False,
    ) -> SubscriptionRoute:
        """Resolve local proxy endpoint and exact ``acct_<id>/<model>`` route.

        Handles:
        - Lazy proxy startup via ``ensure_proxy_started()``
        - Active single refresh when a token is expired
        - Deterministic per-account prefix binding when not yet bound
        - Clean fallback error signaling (``SubscriptionReauthRequiredError`` or
          ``SubscriptionQuotaBlockedError``) when ``allow_deferred_error=True``
          so ``FailoverTranslationEngine`` can immediately switch to a backup
          connection on the first translation call.
        """
        canonical = normalize_subscription_provider(provider, strict=True)
        clean_account_id = str(account_id or "").strip()
        clean_model = str(model or "").strip()
        if not clean_account_id:
            raise SubscriptionAccountNotFoundError("订阅连接尚未绑定已登录账号，请先完成授权登录。")
        if not clean_model:
            raise SubscriptionAccountError("订阅连接尚未选择模型名称。", status_code=422, no_replay=True)

        endpoint = self._endpoint(ensure_started=True)
        assert endpoint is not None

        account = self.get_account_status(clean_account_id, provider=canonical, ensure_started=True)
        if account is None:
            missing_err = SubscriptionAccountNotFoundError()
            if allow_deferred_error:
                return SubscriptionRoute(
                    base_url=endpoint.api_base_url,
                    api_key=endpoint.api_key,
                    routed_model=clean_model,
                    raw_model=clean_model,
                    prefix="",
                    account_id=clean_account_id,
                    auth_id="",
                    credential_name="",
                    provider=canonical,
                    pending_error=missing_err,
                )
            raise missing_err

        pending_error: SubscriptionAccountError | None = None
        if account.disabled:
            pending_error = SubscriptionReauthRequiredError(
                "该订阅账号已被停用，请重新授权登录或切换备用连接。",
                account_id=account.account_id,
            )
        elif _account_needs_refresh(account):
            try:
                account = self.refresh_account_token(account.account_id, provider=account.provider)
            except SubscriptionReauthRequiredError as exc:
                pending_error = exc

        if pending_error is None and (account.quota_blocked or account.status == "cooling_down"):
            reset_hint = f"（预计 {account.next_retry_after} 恢复）" if account.next_retry_after else ""
            pending_error = SubscriptionQuotaBlockedError(
                f"订阅账号周期额度已用尽{reset_hint}，将优先切换备用连接或请稍后重试。",
                account_id=account.account_id,
                reset_at=account.next_retry_after,
            )

        if pending_error is not None and not allow_deferred_error:
            raise pending_error

        prefix = account.prefix
        if not is_valid_account_prefix(prefix) and pending_error is None:
            account = self.bind_account_prefix(account.auth_id, provider=account.provider)
            prefix = account.prefix
        if not is_valid_account_prefix(prefix):
            prefix = make_account_prefix(account.auth_id)

        raw_model = strip_model_prefix(prefix, clean_model)
        routed_model = prefixed_model_name(prefix, raw_model)
        return SubscriptionRoute(
            base_url=endpoint.api_base_url,
            api_key=endpoint.api_key,
            routed_model=routed_model,
            raw_model=raw_model,
            prefix=prefix,
            account_id=account.account_id,
            auth_id=account.auth_id,
            credential_name=account.name,
            provider=account.provider or canonical,
            pending_error=pending_error,
        )


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_SERVICE: SubscriptionAccountService | None = None


def get_default_service() -> SubscriptionAccountService:
    global _DEFAULT_SERVICE
    with _DEFAULT_LOCK:
        if _DEFAULT_SERVICE is None:
            _DEFAULT_SERVICE = SubscriptionAccountService()
        return _DEFAULT_SERVICE


def list_accounts(
    *,
    provider: str = "",
    ensure_started: bool = True,
) -> list[SubscriptionAccount]:
    return get_default_service().list_accounts(provider=provider, ensure_started=ensure_started)


def get_account_status(
    account_id: str,
    *,
    provider: str = "",
    ensure_started: bool = True,
) -> SubscriptionAccount | None:
    return get_default_service().get_account_status(
        account_id,
        provider=provider,
        ensure_started=ensure_started,
    )


def start_oauth_login(
    provider: str,
    *,
    target_account_id: str = "",
    is_webui: bool = True,
    verify: bool = False,
    verify_model: str = "",
) -> OAuthStartResult:
    return get_default_service().start_oauth_login(
        provider,
        target_account_id=target_account_id,
        is_webui=is_webui,
        verify=verify,
        verify_model=verify_model,
    )


def submit_oauth_callback(
    *,
    provider: str = "",
    state: str = "",
    code: str = "",
    redirect_url: str = "",
    error: str = "",
) -> dict[str, Any]:
    return get_default_service().submit_oauth_callback(
        provider=provider,
        state=state,
        code=code,
        redirect_url=redirect_url,
        error=error,
    )


def poll_oauth_status(
    state: str,
    *,
    bind_prefix: bool = True,
    fetch_models: bool = True,
) -> OAuthPollResult:
    return get_default_service().poll_oauth_status(
        state,
        bind_prefix=bind_prefix,
        fetch_models=fetch_models,
    )


def cancel_oauth_login(state: str) -> bool:
    return get_default_service().cancel_oauth_login(state)


def bind_account_prefix(
    account_id: str,
    *,
    prefix: str = "",
    provider: str = "",
) -> SubscriptionAccount:
    return get_default_service().bind_account_prefix(
        account_id,
        prefix=prefix,
        provider=provider,
    )


def sign_out_account(account_id: str, *, provider: str = "") -> dict[str, Any]:
    return get_default_service().sign_out_account(account_id, provider=provider)


def refresh_account_token(account_id: str, *, provider: str = "") -> SubscriptionAccount:
    return get_default_service().refresh_account_token(account_id, provider=provider)


def fetch_account_models(
    account_id: str,
    *,
    provider: str = "",
    refresh: bool = False,
) -> ModelCatalogResult:
    return get_default_service().fetch_account_models(
        account_id,
        provider=provider,
        refresh=refresh,
    )


def resolve_subscription_route(
    *,
    provider: str,
    account_id: str,
    model: str,
    allow_deferred_error: bool = False,
) -> SubscriptionRoute:
    return get_default_service().resolve_subscription_route(
        provider=provider,
        account_id=account_id,
        model=model,
        allow_deferred_error=allow_deferred_error,
    )


__all__ = [
    "ACCOUNT_PREFIX_HEADER",
    "DEFAULT_MANAGEMENT_TIMEOUT_SECONDS",
    "DEFAULT_MODEL_FETCH_TIMEOUT_SECONDS",
    "OAuthPollResult",
    "OAuthStartResult",
    "SubscriptionAccount",
    "SubscriptionAccountError",
    "SubscriptionAccountNotFoundError",
    "SubscriptionAccountService",
    "SubscriptionOAuthError",
    "SubscriptionProviderError",
    "SubscriptionQuotaBlockedError",
    "SubscriptionReauthRequiredError",
    "SubscriptionRoute",
    "bind_account_prefix",
    "cancel_oauth_login",
    "fetch_account_models",
    "get_account_status",
    "get_default_service",
    "is_quota_blocked_error",
    "is_token_expired_error",
    "is_valid_account_prefix",
    "list_accounts",
    "list_available_subscription_providers",
    "list_subscription_providers",
    "make_account_prefix",
    "normalize_subscription_provider",
    "poll_oauth_status",
    "prefixed_model_name",
    "redact_subscription_secrets",
    "refresh_account_token",
    "resolve_subscription_route",
    "sign_out_account",
    "start_oauth_login",
    "strip_model_prefix",
    "submit_oauth_callback",
    "subscription_provider_label",
]
