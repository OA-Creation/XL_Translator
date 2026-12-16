"""订阅账号连接（#661）的限流、额度与授权判断，以及按账号的健康表。

通用并发层（``core/api_concurrency_control.py``、``core/connection_pool.py``）只留中性扩展点；
本模块在被导入时把订阅的规则登记上去（``core/subscription_accounts.py`` 顶层导入本模块，也用它判周期额度）：

* ``register_limit_policy_resolver``：调度器键是 ``("subscription", 厂商, 账号, "")`` 时，按订阅规则
  分类限流反馈（周期额度用尽、授权失效直接停，短时限流放宽 Retry-After 与宽限窗口）；
* ``register_connection_policy``：订阅连接失败的分类（quota / auth_invalid）、端点身份、按账号的冷却与
  需重新登录标记，以及切换备用连接时跳过同一账号。

只有「订阅连接 且 订阅登录开关开着」（``subscription_rules_apply``）才用这些规则，其余与 API Key 连接相同。
"""

from __future__ import annotations

import json
import math
import threading
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from loguru import logger

from core import api_concurrency_control as acc
from core.subscription_gate import (
    is_subscription_enabled,
    subscription_account_cap as subscription_account_cap,
    subscription_effective_concurrency as subscription_effective_concurrency,
)
from core.api_concurrency_control import (
    CONCURRENCY_LIMIT_PATTERNS,
    MINIMUM_CAPACITY_EPISODE_RESET_SECONDS,
    UPSTREAM_RETRY_AFTER_MAX_SECONDS,
    ApiCredentialRejectedError,
    collect_exception_texts,
    exception_chain,
    has_non_temporary_limit_pattern_without_concurrency,
    http_status_of,
    parse_http_date_seconds,
    raw_retry_after_seconds,
    register_limit_policy_resolver,
)
from core.connection_pool import (
    FAILURE_AUTH_INVALID,
    FAILURE_QUOTA,
    FAILURE_TRANSIENT,
    register_connection_policy,
)
from core.user_facing_errors import is_quota_problem

if TYPE_CHECKING:
    from settings import ModelConnection


class SubscriptionQuotaExhaustedError(ApiCredentialRejectedError):
    """A subscription account exhausted its rolling period quota (5h/day/week)."""

    def __init__(
        self,
        message: str,
        *,
        reset_at: float | None = None,
        cooldown_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.reset_at = reset_at
        self.cooldown_seconds = cooldown_seconds


class SubscriptionAuthInvalidError(ApiCredentialRejectedError):
    """A subscription account's OAuth session expired or was revoked."""


ERROR_CLASS_NONE = "none"
ERROR_CLASS_SHORT_RATE_LIMIT = "short_rate_limit"
ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED = "period_quota_exhausted"
ERROR_CLASS_AUTH_INVALID = "auth_invalid"

# 订阅账号限流与周期冷却阈值（Issue #661 方案 §5.2）：
# - 短时 429 的 Retry-After 上限放宽至 90 秒，最低档宽限窗口放宽至 180 秒；
# - 冷却超过 5 分钟（300 秒）视为周期配额耗尽，冷却该账号并切换备用连接，不原地死等。
SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS = 90.0
SUBSCRIPTION_MINIMUM_CAPACITY_GRACE_SECONDS = 180.0
PERIOD_QUOTA_COOLDOWN_THRESHOLD_SECONDS = 300.0
DEFAULT_QUOTA_COOLDOWN_SECONDS = 1800.0


@dataclass(frozen=True)
class UpstreamErrorClassification:
    """Three-way classification for upstream rate-limit, quota, and auth failures."""

    kind: str
    retry_after_seconds: float | None = None
    reset_at: float | None = None
    cooldown_seconds: float | None = None
    requires_sign_in: bool = False
    explicit_period_quota: bool = False
    explicit_oauth_reauth: bool = False


# 与 connection_pool 相同：这几个状态码表示账号或密钥被拒。
_CREDENTIAL_STATUS = frozenset({401, 402, 403})


def subscription_rules_apply(subscription: bool) -> bool:
    """订阅账号的新分类（周期额度、OAuth 失效、放宽的限流等待）只对订阅连接、且订阅登录开关开着时生效。

    其余情况一律走通用并发层原来的判法，API Key 连接的行为不变。
    """
    return bool(subscription) and is_subscription_enabled()


_PERIOD_QUOTA_EXPLICIT_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\busage[_\s-]*limit[_\s-]*reached\b",
        r"\busage[_\s-]*cap[_\s-]*reached\b",
        r"\bquota[_\s-]*blocked\b",
        r'"?recovery_stage"?\s*[:=]\s*"?quota_blocked"?',
        r"\b(?:weekly|daily|5[\s-]*hour)\s+(?:usage\s+)?(?:limit|quota)\s*(?:reached|exceeded|exhausted)\b",
        r"周期额度",
    )
)


_QUOTA_EXHAUSTION_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"insufficient[_\s-]*(?:user[_\s-]*)?quota",
        r"\bquota\s+(?:is\s+)?(?:not\s+enough|exceeded|exhausted)\b",
        r"exceeded\s+your\s+current\s+quota",
        r"tokenstatusexhausted",
        r"\bbilling\s+hard\s+limit\b",
        r"\bbilling\b",
        r"\bpayment\s+required\b",
        r"insufficient\s+(?:account\s+)?balance",
        r"balance\s+(?:is\s+)?(?:not\s+enough|insufficient|too\s+low)",
        r"余额不足",
        r"额度不足",
        r"额度已用尽",
        r"额度已用完",
        r"令牌额度",
        r"欠费",
    )
)


_RATE_QUOTA_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"quota\s+exceeded\s+for\s+(?:quota\s+)?metric",
        r"per[_\s-]?minute",
        r"requests[_\s-]*per[_\s-]*minute",
        r"tokens[_\s-]*per[_\s-]*minute",
    )
)


_OAUTH_AUTH_INVALID_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\binvalid[_\s-]*grant\b",
        r'"?requires_sign_in"?\s*[:=]\s*true\b',
        r"\bsign[_\s-]*in[_\s-]*required\b",
        r"\breauth[_\s-]*required\b",
        r"\blogin[_\s-]*required\b",
        r"\brefresh[_\s-]*token[_\s-]*(?:expired|revoked|invalid)\b",
        r"\boauth\b.{0,32}\b(?:expired|revoked|invalid)\b",
        r"需要重新登录",
        r"授权已失效",
        r"登录已失效",
    )
)


_GENERAL_AUTH_INVALID_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"invalid\s+api\s+key",
        r"incorrect\s+api\s+key",
        r"invalid[_\s-]*api[_\s-]*key",
        r"\binvalid[_\s-]*token\b",
        r"\btoken[_\s-]*(?:expired|revoked)\b",
        r"\bunauthorized\b",
        r"未授权",
    )
)


_COOLDOWN_TEXT_RE = re.compile(
    r'"?(?:cooldown_until|reset_at|resets_at|quota_reset_at|next_available_at)"?\s*[:=]\s*"?([0-9T:\-+Z.]+)"?',
    re.IGNORECASE,
)


# 订阅账号额外认的限流写法（Issue #661 方案 §5.2），只在 classify_upstream_error（订阅路径）里用。
_SUBSCRIPTION_LIMIT_PATTERNS = CONCURRENCY_LIMIT_PATTERNS + tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\brate[_\s-]*limit(?:ed|ing|[_\s-]*exceeded)?\b",
        # 智谱 1302/1305 与 MiniMax 2045-2047 速率限流码。
        r'(?:["\']?(?:error[_\s-]*)?(?:status[_\s-]*)?code["\']?\s*[:=]\s*["\']?(?:1302|1305|2045|2046|2047)["\']?\b)',
    )
)


def _format_reset_time(reset_at: float | None) -> str:
    if reset_at is None or not math.isfinite(reset_at) or reset_at <= 0:
        return ""
    try:
        local_dt = datetime.fromtimestamp(reset_at).astimezone()
    except (OSError, OverflowError, ValueError):
        return ""
    return local_dt.strftime("%H:%M")


def _subscription_quota_error(
    reset_at: float | None = None,
    cooldown_seconds: float | None = None,
) -> SubscriptionQuotaExhaustedError:
    reset_label = _format_reset_time(reset_at)
    suffix = f"（预计 {reset_label} 恢复）" if reset_label else ""
    return SubscriptionQuotaExhaustedError(
        (
            f"该订阅账号的周期额度已用尽{suffix}。任务已停止，已完成进度已保留。"
            "请等待额度恢复，或在「设置 → 模型服务」中配置备用连接后继续。"
        ),
        reset_at=reset_at,
        cooldown_seconds=cooldown_seconds,
    )


def _subscription_auth_error() -> SubscriptionAuthInvalidError:
    return SubscriptionAuthInvalidError(
        "该订阅账号的授权已失效，需要重新登录。任务已停止，未生成仅含原文的文件。"
        "请在「设置 → 模型服务」中重新授权登录后重试。"
    )


def _iter_error_payloads(exc: BaseException) -> Iterable[dict[str, Any]]:
    """Yield structured dict payloads attached to ``exc`` or its causes."""
    queue: list[Any] = []
    for current in exception_chain(exc):
        body = getattr(current, "body", None)
        if body not in (None, ""):
            queue.append(body)
        response = getattr(current, "response", None)
        if response is not None:
            json_method = getattr(response, "json", None)
            if callable(json_method):
                try:
                    queue.append(json_method())
                except Exception as err:  # noqa: BLE001 - non-JSON or unread streaming body
                    logger.debug(f"解析限流/配额响应 JSON 失败，已忽略：{err!r}")
            else:
                try:
                    text = getattr(response, "text", None)
                except Exception as err:  # noqa: BLE001 - unread streaming response
                    logger.debug(f"读取限流/配额响应文本失败，已忽略：{err!r}")
                    text = None
                if isinstance(text, str) and text.strip().startswith("{"):
                    queue.append(text)

    seen_dicts: set[int] = set()
    while queue:
        item = queue.pop(0)
        if isinstance(item, bytes):
            item = item.decode("utf-8", errors="replace")
        if isinstance(item, str):
            stripped = item.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    item = json.loads(stripped)
                except ValueError as err:
                    logger.debug(f"解析嵌套错误 JSON 失败，已忽略：{err!r}")
                    continue
            else:
                continue
        if not isinstance(item, dict):
            continue
        item_id = id(item)
        if item_id in seen_dicts:
            continue
        seen_dicts.add(item_id)
        yield item
        for nested_key in ("error", "detail", "data", "credential", "base_resp"):
            nested = item.get(nested_key)
            if isinstance(nested, (dict, str)):
                queue.append(nested)


def _parse_timestamp_value(value: Any, *, now: float) -> float | None:
    """Parse an ISO-8601 timestamp or Unix epoch seconds/milliseconds value."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric) or numeric <= 0:
            return None
        if numeric > 1e12:
            numeric /= 1000.0
        if numeric > 1e9:
            return numeric
        return now + numeric
    text = str(value).strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        if not math.isfinite(numeric) or numeric <= 0:
            return None
        if numeric > 1e12:
            numeric /= 1000.0
        if numeric > 1e9:
            return numeric
        return now + numeric
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        seconds = parse_http_date_seconds(text)
        return (now + seconds) if seconds is not None and seconds > 0 else None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _extract_payload_signals(
    exc: BaseException,
    combined: str,
    *,
    now: float,
) -> tuple[bool, bool, float | None]:
    """Return ``(quota_blocked, requires_sign_in, reset_at)`` from payloads/text."""
    quota_blocked = False
    requires_sign_in = False
    reset_at: float | None = None
    for current in exception_chain(exc):
        if getattr(current, "quota_blocked", False):
            quota_blocked = True
        if getattr(current, "requires_sign_in", False):
            requires_sign_in = True
        if reset_at is None:
            attr_reset = getattr(current, "reset_at", None)
            if attr_reset not in (None, ""):
                parsed = _parse_timestamp_value(attr_reset, now=now)
                if parsed is not None:
                    reset_at = parsed
    for payload in _iter_error_payloads(exc):
        stage = str(payload.get("recovery_stage") or "").strip().lower()
        if stage == "quota_blocked":
            quota_blocked = True
        sign_in_flag = payload.get("requires_sign_in")
        if sign_in_flag is True or (
            isinstance(sign_in_flag, str) and sign_in_flag.strip().lower() == "true"
        ):
            requires_sign_in = True
        if reset_at is None:
            for key in ("cooldown_until", "reset_at", "resets_at", "quota_reset_at", "next_available_at"):
                if key in payload:
                    parsed = _parse_timestamp_value(payload.get(key), now=now)
                    if parsed is not None:
                        reset_at = parsed
                        break
        if reset_at is None:
            for key in ("cooldown_seconds", "reset_after_seconds"):
                raw_rel = payload.get(key)
                if raw_rel is None or isinstance(raw_rel, bool):
                    continue
                try:
                    rel = float(raw_rel)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(rel) and rel > 0:
                    reset_at = now + rel
                    break
    if reset_at is None:
        match = _COOLDOWN_TEXT_RE.search(combined)
        if match:
            reset_at = _parse_timestamp_value(match.group(1), now=now)
    return quota_blocked, requires_sign_in, reset_at


def _is_rate_quota_message(text: str) -> bool:
    return any(pattern.search(text) for pattern in _RATE_QUOTA_PATTERNS)


def _has_concurrency_wording(text: str) -> bool:
    return bool(re.search(r"concurr|并发|同时.{0,8}请求", text, re.IGNORECASE))


def _status_with_text_fallback(exc: BaseException, combined: str) -> int:
    status = http_status_of(exc)
    if status:
        return status
    for code in (429, 401, 402, 403):
        if f"'{code} " in combined or f" {code} " in combined or f"HTTP {code}" in combined:
            return code
    return 0


def classify_upstream_error(
    exc: BaseException,
    *,
    subscription: bool = False,
    now: float | None = None,
) -> UpstreamErrorClassification:
    """Classify an upstream error into short rate limit, period quota, or auth invalid.

    Priority order:
      1. Period quota exhausted (429/402/403 with ``usage_limit_reached``,
         ``insufficient_quota``, ``recovery_stage == "quota_blocked"``,
         ``cooldown_until > now + 5m``, or subscription 429 with ``Retry-After > 5m``)
      2. Auth invalid (``requires_sign_in``, ``invalid_grant``, 401/403, bad key)
      3. Short rate limit (429, ``rate_limit_exceeded``, Zhipu 1302/1305,
         MiniMax 2045-2047, concurrency limits, per-minute quotas)
      4. None (not a rate/quota/auth failure)
    """
    current_now = time.time() if now is None else now
    texts = list(collect_exception_texts(exc))
    combined = "\n".join(texts)
    status = _status_with_text_fallback(exc, combined)
    raw_retry_after = raw_retry_after_seconds(exc)
    quota_blocked, payload_sign_in, reset_at = _extract_payload_signals(
        exc, combined, now=current_now
    )
    cooldown_from_reset = (
        max(0.0, reset_at - current_now) if reset_at is not None else None
    )

    is_rate_quota = _is_rate_quota_message(combined)
    has_concurrency_word = _has_concurrency_wording(combined)
    explicit_period_quota = (
        quota_blocked
        or any(pattern.search(combined) for pattern in _PERIOD_QUOTA_EXPLICIT_PATTERNS)
        or (
            cooldown_from_reset is not None
            and cooldown_from_reset > PERIOD_QUOTA_COOLDOWN_THRESHOLD_SECONDS
        )
        or (
            subscription
            and status == 429
            and raw_retry_after is not None
            and raw_retry_after > PERIOD_QUOTA_COOLDOWN_THRESHOLD_SECONDS
        )
    )
    general_quota = (
        status == 402
        or (
            not is_rate_quota
            and not has_concurrency_word
            and (
                any(pattern.search(combined) for pattern in _QUOTA_EXHAUSTION_PATTERNS)
                or is_quota_problem(exc)
            )
        )
    )
    if explicit_period_quota or general_quota:
        effective_reset = reset_at
        effective_cooldown = cooldown_from_reset
        if effective_reset is None and raw_retry_after is not None and raw_retry_after > 0:
            effective_cooldown = raw_retry_after
            effective_reset = current_now + raw_retry_after
        return UpstreamErrorClassification(
            kind=ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED,
            reset_at=effective_reset,
            cooldown_seconds=effective_cooldown,
            explicit_period_quota=explicit_period_quota,
        )

    explicit_oauth_reauth = payload_sign_in or any(
        pattern.search(combined) for pattern in _OAUTH_AUTH_INVALID_PATTERNS
    )
    general_auth = (
        status == 401
        or (status == 403 and not has_concurrency_word)
        or any(pattern.search(combined) for pattern in _GENERAL_AUTH_INVALID_PATTERNS)
    )
    if explicit_oauth_reauth or general_auth:
        return UpstreamErrorClassification(
            kind=ERROR_CLASS_AUTH_INVALID,
            requires_sign_in=subscription or explicit_oauth_reauth,
            explicit_oauth_reauth=explicit_oauth_reauth,
        )

    if combined and (
        status == 429
        or any(pattern.search(combined) for pattern in _SUBSCRIPTION_LIMIT_PATTERNS)
        or is_rate_quota
    ):
        if is_rate_quota or not has_non_temporary_limit_pattern_without_concurrency(combined):
            cap = (
                SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS
                if subscription
                else UPSTREAM_RETRY_AFTER_MAX_SECONDS
            )
            capped_retry = (
                min(raw_retry_after, cap)
                if raw_retry_after is not None
                else None
            )
            return UpstreamErrorClassification(
                kind=ERROR_CLASS_SHORT_RATE_LIMIT,
                retry_after_seconds=capped_retry,
            )

    return UpstreamErrorClassification(kind=ERROR_CLASS_NONE)


def credential_rejection(
    exc: BaseException,
    *,
    subscription: bool = False,
) -> ApiCredentialRejectedError | None:
    """Return a task-fatal error when ``exc`` says the key/account was refused."""
    if not subscription_rules_apply(subscription):
        return acc.credential_rejection(exc)
    if isinstance(exc, ApiCredentialRejectedError):
        return exc
    classification = classify_upstream_error(exc, subscription=True)
    if classification.kind == ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED:
        return _subscription_quota_error(
            reset_at=classification.reset_at,
            cooldown_seconds=classification.cooldown_seconds,
        )
    if classification.kind == ERROR_CLASS_AUTH_INVALID:
        return _subscription_auth_error()
    return None


def is_api_concurrency_limit_error(
    exc: BaseException,
    *,
    subscription: bool = False,
) -> bool:
    """Return True for upstream feedback that lowering concurrency may fix."""
    if not subscription_rules_apply(subscription):
        return acc.is_api_concurrency_limit_error(exc)
    return classify_upstream_error(exc, subscription=True).kind == ERROR_CLASS_SHORT_RATE_LIMIT


def extract_retry_after(
    exc: BaseException,
    *,
    subscription: bool = False,
    max_seconds: float | None = None,
) -> float | None:
    """``acc.extract_retry_after``；订阅连接（开关开）按 :data:`SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS` 封顶。"""
    if max_seconds is None and subscription_rules_apply(subscription):
        max_seconds = SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS
    return acc.extract_retry_after(exc, max_seconds=max_seconds)


def wait_for_upstream_retry_after(
    exc: BaseException,
    should_stop: Callable[[], bool] | None = None,
    *,
    subscription: bool = False,
    max_seconds: float | None = None,
) -> float:
    """``acc.wait_for_upstream_retry_after``；订阅连接（开关开）按订阅的 Retry-After 上限等。"""
    if max_seconds is None and subscription_rules_apply(subscription):
        max_seconds = SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS
    return acc.wait_for_upstream_retry_after(exc, should_stop, max_seconds=max_seconds)


# ---- 按账号的健康表（只在内存里，进程重启即清空） ----


SUBSCRIPTION_ACCOUNT_HEALTHY = "healthy"
SUBSCRIPTION_ACCOUNT_RATE_LIMITED = "rate_limited"
SUBSCRIPTION_ACCOUNT_COOLING_DOWN = "cooling_down"
SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED = "sign_in_required"

SubscriptionAccountKey = tuple[str, str]


@dataclass(frozen=True)
class SubscriptionAccountHealth:
    """In-memory runtime health state for one subscription OAuth account."""

    provider: str
    account_id: str
    state: str = SUBSCRIPTION_ACCOUNT_HEALTHY
    reset_at: float | None = None
    updated_at: float = 0.0
    reason: str = ""

    def is_cooling_down(self, *, now: float | None = None) -> bool:
        if self.state != SUBSCRIPTION_ACCOUNT_COOLING_DOWN:
            return False
        if self.reset_at is None:
            return True
        current = time.time() if now is None else now
        return current < self.reset_at

    def is_unavailable(self, *, now: float | None = None) -> bool:
        if self.state == SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED:
            return True
        return self.is_cooling_down(now=now)


_ACCOUNT_HEALTH: dict[SubscriptionAccountKey, SubscriptionAccountHealth] = {}
_ACCOUNT_HEALTH_LOCK = threading.Lock()


def _is_subscription_connection(connection: object | None) -> bool:
    if connection is None:
        return False
    mode = getattr(connection, "connection_mode", None) or getattr(connection, "mode", "")
    return str(mode or "").strip().lower() == "subscription"


def subscription_account_key(connection: object | None) -> SubscriptionAccountKey | None:
    """Return ``(sub_provider, sub_account_id)`` for a subscription connection."""
    if not _is_subscription_connection(connection):
        return None
    provider = str(
        getattr(connection, "sub_provider", "") or getattr(connection, "provider", "")
    ).strip().lower()
    account_id = str(getattr(connection, "sub_account_id", "") or "").strip()
    if not account_id:
        conn_id = str(
            getattr(connection, "id", "") or getattr(connection, "connection_id", "")
        ).strip()
        account_id = f"conn:{conn_id}" if conn_id else ""
    if not account_id:
        return None
    return (provider, account_id)


def _normalize_account_key(
    target: object | SubscriptionAccountKey | None,
) -> SubscriptionAccountKey | None:
    if isinstance(target, tuple) and len(target) == 2:
        provider = str(target[0] or "").strip().lower()
        account_id = str(target[1] or "").strip()
        return (provider, account_id) if account_id else None
    return subscription_account_key(target)


def mark_subscription_account_cooling_down(
    provider: str,
    account_id: str,
    *,
    reset_at: float | None = None,
    cooldown_seconds: float | None = None,
    reason: str = "",
    now: float | None = None,
) -> SubscriptionAccountHealth:
    """Record a subscription account as cooling down after period quota exhaustion."""
    current = time.time() if now is None else now
    key = (str(provider or "").strip().lower(), str(account_id or "").strip())
    effective_reset = reset_at
    if effective_reset is None:
        duration = (
            float(cooldown_seconds)
            if cooldown_seconds is not None and math.isfinite(cooldown_seconds) and cooldown_seconds > 0
            else DEFAULT_QUOTA_COOLDOWN_SECONDS
        )
        effective_reset = current + duration
    health = SubscriptionAccountHealth(
        provider=key[0],
        account_id=key[1],
        state=SUBSCRIPTION_ACCOUNT_COOLING_DOWN,
        reset_at=effective_reset,
        updated_at=current,
        reason=str(reason or "").strip()[:240],
    )
    if key[1]:
        with _ACCOUNT_HEALTH_LOCK:
            _ACCOUNT_HEALTH[key] = health
    return health


def mark_subscription_account_sign_in_required(
    provider: str,
    account_id: str,
    *,
    reason: str = "",
    now: float | None = None,
) -> SubscriptionAccountHealth:
    """Record a subscription account as needing OAuth re-login."""
    current = time.time() if now is None else now
    key = (str(provider or "").strip().lower(), str(account_id or "").strip())
    health = SubscriptionAccountHealth(
        provider=key[0],
        account_id=key[1],
        state=SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED,
        reset_at=None,
        updated_at=current,
        reason=str(reason or "").strip()[:240],
    )
    if key[1]:
        with _ACCOUNT_HEALTH_LOCK:
            _ACCOUNT_HEALTH[key] = health
    return health


def mark_subscription_account_rate_limited(
    provider: str,
    account_id: str,
    *,
    retry_after_seconds: float | None = None,
    reason: str = "",
    now: float | None = None,
) -> SubscriptionAccountHealth:
    """Record a short-term rate-limit state (account remains usable with backoff)."""
    current = time.time() if now is None else now
    key = (str(provider or "").strip().lower(), str(account_id or "").strip())
    reset_at = (
        current + float(retry_after_seconds)
        if retry_after_seconds is not None and math.isfinite(retry_after_seconds) and retry_after_seconds > 0
        else None
    )
    health = SubscriptionAccountHealth(
        provider=key[0],
        account_id=key[1],
        state=SUBSCRIPTION_ACCOUNT_RATE_LIMITED,
        reset_at=reset_at,
        updated_at=current,
        reason=str(reason or "").strip()[:240],
    )
    if key[1]:
        with _ACCOUNT_HEALTH_LOCK:
            _ACCOUNT_HEALTH[key] = health
    return health


def mark_subscription_account_healthy(
    provider: str,
    account_id: str,
    *,
    now: float | None = None,
) -> SubscriptionAccountHealth:
    """Clear cooldown / rate-limit / sign-in-required state for an account."""
    current = time.time() if now is None else now
    key = (str(provider or "").strip().lower(), str(account_id or "").strip())
    health = SubscriptionAccountHealth(
        provider=key[0],
        account_id=key[1],
        state=SUBSCRIPTION_ACCOUNT_HEALTHY,
        reset_at=None,
        updated_at=current,
        reason="",
    )
    if key[1]:
        with _ACCOUNT_HEALTH_LOCK:
            _ACCOUNT_HEALTH.pop(key, None)
    return health


def get_subscription_account_health(
    provider: str,
    account_id: str,
    *,
    now: float | None = None,
) -> SubscriptionAccountHealth:
    """Return the current health state, auto-expiring finished cooldowns."""
    current = time.time() if now is None else now
    key = (str(provider or "").strip().lower(), str(account_id or "").strip())
    with _ACCOUNT_HEALTH_LOCK:
        stored = _ACCOUNT_HEALTH.get(key)
        if stored is None:
            return SubscriptionAccountHealth(provider=key[0], account_id=key[1])
        if (
            stored.state == SUBSCRIPTION_ACCOUNT_COOLING_DOWN
            and stored.reset_at is not None
            and current >= stored.reset_at
        ):
            _ACCOUNT_HEALTH.pop(key, None)
            return SubscriptionAccountHealth(provider=key[0], account_id=key[1])
        return stored


def record_subscription_account_failure(
    target: object | SubscriptionAccountKey | None,
    exc: BaseException,
    *,
    now: float | None = None,
) -> SubscriptionAccountHealth | None:
    """Update one subscription account's health registry from an upstream error."""
    key = _normalize_account_key(target)
    if key is None:
        return None
    current = time.time() if now is None else now
    classification = classify_upstream_error(exc, subscription=True, now=current)
    if classification.kind == ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED:
        return mark_subscription_account_cooling_down(
            key[0],
            key[1],
            reset_at=classification.reset_at,
            cooldown_seconds=classification.cooldown_seconds,
            reason=str(exc or ""),
            now=current,
        )
    if classification.kind == ERROR_CLASS_AUTH_INVALID:
        return mark_subscription_account_sign_in_required(
            key[0],
            key[1],
            reason=str(exc or ""),
            now=current,
        )
    if classification.kind == ERROR_CLASS_SHORT_RATE_LIMIT:
        return mark_subscription_account_rate_limited(
            key[0],
            key[1],
            retry_after_seconds=classification.retry_after_seconds,
            reason=str(exc or ""),
            now=current,
        )
    return get_subscription_account_health(key[0], key[1], now=current)


def record_subscription_account_success(
    target: object | SubscriptionAccountKey | None,
    *,
    now: float | None = None,
) -> SubscriptionAccountHealth | None:
    """Clear a transient rate-limit marker after a request succeeds.

    Preserves an active ``cooling_down`` or ``sign_in_required`` verdict
    recorded by a concurrent sibling request; those clear when cooldown expires
    or on explicit re-authentication via :func:`mark_subscription_account_healthy`.
    """
    key = _normalize_account_key(target)
    if key is None:
        return None
    current = time.time() if now is None else now
    with _ACCOUNT_HEALTH_LOCK:
        stored = _ACCOUNT_HEALTH.get(key)
        if stored is None:
            return SubscriptionAccountHealth(
                provider=key[0],
                account_id=key[1],
                updated_at=current,
            )
        if stored.state == SUBSCRIPTION_ACCOUNT_RATE_LIMITED or (
            stored.state == SUBSCRIPTION_ACCOUNT_COOLING_DOWN
            and stored.reset_at is not None
            and current >= stored.reset_at
        ):
            _ACCOUNT_HEALTH.pop(key, None)
            return SubscriptionAccountHealth(
                provider=key[0],
                account_id=key[1],
                updated_at=current,
            )
        return stored


def is_subscription_connection_unavailable(
    connection: ModelConnection | None,
    *,
    now: float | None = None,
) -> bool:
    """Return True when ``connection`` is a cooling-down or unauthenticated subscription."""
    key = subscription_account_key(connection)
    if key is None:
        return False
    return get_subscription_account_health(key[0], key[1], now=now).is_unavailable(now=now)


def clear_subscription_account_health() -> None:
    """Clear all in-memory subscription health records (for tests and reset)."""
    with _ACCOUNT_HEALTH_LOCK:
        _ACCOUNT_HEALTH.clear()


# ---- 登记到通用并发层的规则 ----


def _subscription_account_from_scheduler(scheduler: object) -> tuple[str, str] | None:
    group = getattr(scheduler, "_group", scheduler)
    key = getattr(group, "_resource_key", None)
    if isinstance(key, tuple) and len(key) >= 3 and key[0] == "subscription":
        return (str(key[1] or "").strip().lower(), str(key[2] or "").strip())
    return None


@dataclass(frozen=True)
class _SubscriptionLimitPolicy:
    """订阅账号调度器的限流规则（``acc.handle_api_concurrency_limit`` 经登记的解析器取得）。

    周期额度用尽：冷却该账号并抛 :class:`SubscriptionQuotaExhaustedError`；授权失效：标记需重新登录并抛
    :class:`SubscriptionAuthInvalidError`，不进重试风暴；短时限流：标记 rate_limited，按订阅的宽限窗口和
    Retry-After 上限退避。
    """

    account_key: tuple[str, str] | None
    grace_seconds: float = SUBSCRIPTION_MINIMUM_CAPACITY_GRACE_SECONDS
    episode_reset_seconds: float = max(
        MINIMUM_CAPACITY_EPISODE_RESET_SECONDS,
        SUBSCRIPTION_MINIMUM_CAPACITY_GRACE_SECONDS,
    )

    def screen(self, exc: BaseException) -> bool:
        account_key = self.account_key
        classification = classify_upstream_error(exc, subscription=True)
        if classification.kind == ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED:
            if account_key is not None and account_key[1]:
                mark_subscription_account_cooling_down(
                    account_key[0],
                    account_key[1],
                    reset_at=classification.reset_at,
                    cooldown_seconds=classification.cooldown_seconds,
                    reason=str(exc or ""),
                )
            raise _subscription_quota_error(
                reset_at=classification.reset_at,
                cooldown_seconds=classification.cooldown_seconds,
            ) from exc
        if classification.kind == ERROR_CLASS_AUTH_INVALID:
            if account_key is not None and account_key[1]:
                mark_subscription_account_sign_in_required(
                    account_key[0],
                    account_key[1],
                    reason=str(exc or ""),
                )
            raise _subscription_auth_error() from exc
        if classification.kind != ERROR_CLASS_SHORT_RATE_LIMIT:
            return False
        if account_key is not None and account_key[1]:
            mark_subscription_account_rate_limited(
                account_key[0],
                account_key[1],
                retry_after_seconds=classification.retry_after_seconds,
                reason=str(exc or ""),
            )
        return True

    def retry_after(self, exc: BaseException) -> float | None:
        return acc.extract_retry_after(exc, max_seconds=SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS)


def _limit_policy_for_scheduler(scheduler: object) -> _SubscriptionLimitPolicy | None:
    account_key = _subscription_account_from_scheduler(scheduler)
    if not subscription_rules_apply(account_key is not None):
        return None
    return _SubscriptionLimitPolicy(account_key)


class _SubscriptionConnectionPolicy:
    """订阅连接在连接池里的规则（``connection_pool.register_connection_policy``）。"""

    def classify_failure(
        self,
        exc: BaseException,
        status: int,
        connection: ModelConnection | None,
    ) -> str | None:
        if not subscription_rules_apply(_is_subscription_connection(connection)):
            return None
        classification = classify_upstream_error(exc, subscription=True)
        if classification.kind == ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED:
            return FAILURE_QUOTA
        if classification.kind == ERROR_CLASS_AUTH_INVALID:
            return FAILURE_AUTH_INVALID
        if classification.kind == ERROR_CLASS_SHORT_RATE_LIMIT:
            return FAILURE_TRANSIENT
        if status in _CREDENTIAL_STATUS:
            return FAILURE_AUTH_INVALID
        return None

    def endpoint_identity(self, connection: ModelConnection) -> str | None:
        # 订阅连接都经本机 CLIProxyAPI 端口转发，端点按订阅厂商区分，不按回环地址。
        if not _is_subscription_connection(connection):
            return None
        vendor = str(
            getattr(connection, "sub_provider", "") or connection.provider or ""
        ).strip().lower()
        return f"subscription:{vendor}" if vendor else "subscription"

    def account_key(self, connection: ModelConnection | None) -> SubscriptionAccountKey | None:
        return subscription_account_key(connection)

    def is_unavailable(self, connection: ModelConnection | None, now: float | None) -> bool:
        return is_subscription_connection_unavailable(connection, now=now)

    def record_result(self, connection: ModelConnection, exc: BaseException | None) -> None:
        if exc is None:
            record_subscription_account_success(connection)
        else:
            record_subscription_account_failure(connection, exc)


_CONNECTION_POLICY = _SubscriptionConnectionPolicy()
register_limit_policy_resolver(_limit_policy_for_scheduler)
register_connection_policy(_CONNECTION_POLICY)
