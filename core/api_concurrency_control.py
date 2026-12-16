"""Adaptive handling for upstream API concurrency-limit feedback."""

from __future__ import annotations

import errno
import json
import math
import random
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from weakref import WeakKeyDictionary

from loguru import logger

from core.api_scheduler import (
    API_CONCURRENCY_ACTION_REDUCED,
    API_CONCURRENCY_ACTION_RETRY_CURRENT,
    ApiConcurrencyLimitDecision,
    WeightedApiScheduler,
)
from core import internal_switches
from core.user_facing_errors import humanize_error, is_quota_problem


class ApiKeyTemporarilyUnavailableError(RuntimeError):
    """Raised when an API key remains concurrency-limited at the minimum cap."""


class ApiCredentialRejectedError(ApiKeyTemporarilyUnavailableError):
    """The provider refused the key or account itself (401/403, bad key, no quota).

    Subclassing the rate-limit error is deliberate: every batch loop already
    stops submitting and every runner already turns that error into a failed
    task.  A wrong key used to be treated like any other bad batch instead: each
    batch fell back to its source text, the file was written full of source
    text, and the task finished as "完成但有问题 · N 处需复核", with the actual
    cause buried in the issue list.
    """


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


_CREDENTIAL_STATUS = {401, 402, 403}


def subscription_rules_apply(subscription: bool) -> bool:
    """订阅账号的新分类（周期额度、OAuth 失效、放宽的限流等待）只对订阅连接、且订阅登录开关开着时生效。

    其余情况一律走 main 上原来的判法（``_legacy_*``），API Key 连接的行为不变。
    """
    return bool(subscription) and internal_switches.subscription_accounts_enabled()
_CREDENTIAL_MARKERS = (
    "invalid api key",
    "incorrect api key",
    "invalid_api_key",
    "unauthorized",
    "insufficient_quota",
    "billing hard limit",
    "余额不足",
    "额度不足",
    "未授权",
)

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
    for current in _exception_chain(exc):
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
        seconds = _parse_http_date_seconds(text)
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
    for current in _exception_chain(exc):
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
    status = _http_status_of(exc)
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
    texts = list(_collect_exception_texts(exc))
    combined = "\n".join(texts)
    status = _status_with_text_fallback(exc, combined)
    raw_retry_after = _extract_raw_retry_after_seconds(exc)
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
        if is_rate_quota or not _has_non_temporary_limit_pattern_without_concurrency(combined):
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
        return _legacy_credential_rejection(exc)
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


def _legacy_credential_rejection(exc: BaseException) -> ApiCredentialRejectedError | None:
    """main 上 API Key 连接的判法，非订阅连接（或订阅登录开关关着）时照旧用它。"""
    if isinstance(exc, ApiCredentialRejectedError):
        return exc
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        status = int(status_code)
    except (TypeError, ValueError):
        status = 0
    message = str(exc or "")
    lowered = message.casefold()
    if status not in _CREDENTIAL_STATUS:
        status = next((code for code in _CREDENTIAL_STATUS if f"'{code} " in message or f" {code} " in message), 0)
    if not status and not any(marker in lowered for marker in _CREDENTIAL_MARKERS):
        return None
    if (
        status == 402
        or "quota" in lowered
        or "billing" in lowered
        or "余额" in message
        or "额度" in message
        # 中转站把原因写在响应正文里（「该令牌额度已用尽」「user quota is not enough」）。
        or is_quota_problem(exc)
    ):
        reason = "模型服务提示账户余额或额度不足"
    else:
        reason = "模型服务拒绝了此连接的 API 密钥，密钥可能有误、已失效或无权使用该模型"
    return ApiCredentialRejectedError(
        f"{reason}。任务已停止，未生成仅含原文的文件。请在「设置 → 模型服务」中检查此连接后重新开始。"
    )


# A rate-limited key that has already been walked down to the minimum cap is
# the normal state for a busy account, not a dead one.  Failing the whole task
# on the next 429 threw away every request already paid for, so the run now
# waits out a grace window and only gives up when the key stays limited for
# the whole of it.
MINIMUM_CAPACITY_GRACE_SECONDS = 120.0
MINIMUM_CAPACITY_BASE_DELAY = 2.0
MINIMUM_CAPACITY_MAX_DELAY = 30.0
# A quiet stretch this long means the previous limit episode is over; the next
# 429 starts a fresh grace window instead of inheriting an old deadline.
MINIMUM_CAPACITY_EPISODE_RESET_SECONDS = 120.0
# While one episode is being waited out, the run log gets a progress line at
# most this often.  Every retry used to write its own line, so a single busy
# key buried the log under ~20 near-identical warnings and pushed the lines
# that actually mattered out of view.
LIMIT_WAIT_NOTICE_INTERVAL_SECONDS = 60.0
_UPSTREAM_REASON_MAX_CHARS = 120
# 上游在 429/503 上会用 Retry-After 明确说「多久之后再来」。以前这个头没读过，本地
# 2 秒后又打过去，把限流窗口不断刷新。只认 Retry-After：OpenAI 系的
# x-ratelimit-reset-* 是「额度完全回满还要多久」，每个响应都带，不是重试间隔。
# 上限 30 秒，必须远小于最低档的 120 秒宽限窗口，否则一次等待就把窗口耗光。
UPSTREAM_RETRY_AFTER_MAX_SECONDS = 30.0
_RETRY_AFTER_HEADERS = ("retry-after",)


# 一批被限流后，按「这一批已经等了多久」决定还重不重试，不按轮数。以前按轮数
# （8 轮，间隔 0.5–8 秒）算，约 40 秒就用完，比上面 120 秒宽限先到，中转站限流
# 一分钟整个任务就失败了。全都过不去时由调度器的 120 秒宽限停下整个任务；这里只管
# 「别的批次在过、这一批一直被限流」：等满这么久就不再重试这一批，照旧保留原文、
# 任务接着走。多出的 120 秒留给从设置速度一档档降到最低速度，免得抢在宽限前面。
LIMIT_RETRY_BATCH_WINDOW_SECONDS = MINIMUM_CAPACITY_GRACE_SECONDS + 120.0


def still_rate_limited_error(elapsed: float) -> ApiKeyTemporarilyUnavailableError:
    """限流等满了还没恢复：整个任务停下，告诉用户等了多久。"""
    return ApiKeyTemporarilyUnavailableError(
        (
            f"模型服务持续提示繁忙：已降至最低速度，{int(elapsed)} 秒内仍未恢复。请稍后重试，"
            "或在设置中更换连接或 API 密钥后重新开始。"
        )
    )


_LIMIT_ONLY_SCHEDULERS: "WeakKeyDictionary[object, WeightedApiScheduler]" = WeakKeyDictionary()
_LIMIT_ONLY_LOCK = threading.Lock()


def limit_scheduler_for(
    api_scheduler: WeightedApiScheduler | None, owner: object
) -> WeightedApiScheduler:
    """限流处理用哪个调度器：有任务调度器就用它；没有时（模型地址是本机）按引擎给一个。

    本机地址（``core.local_endpoint.settings_runs_locally``）的任务不建调度器，以前遇到
    429 直接放弃。可本机地址也可能是转发到云端的中转程序，一样会限流。这里给每个引擎
    一个并发 1 的调度器，只用来走同一套「最低速度 + 120 秒宽限」，不拿它排队发请求。
    真正在本机算的模型不回 429，不受影响。
    """
    if api_scheduler is not None:
        return api_scheduler
    try:
        with _LIMIT_ONLY_LOCK:
            scheduler = _LIMIT_ONLY_SCHEDULERS.get(owner)
            if scheduler is None:
                scheduler = WeightedApiScheduler(1)
                _LIMIT_ONLY_SCHEDULERS[owner] = scheduler
            return scheduler
    except TypeError:  # 引擎不能弱引用：这一批单独记
        return WeightedApiScheduler(1)


def note_limit_progress(api_scheduler: WeightedApiScheduler | None, owner: object) -> None:
    """一批请求成功了：这一段限流算结束，最低速度下的 120 秒宽限从下一次限流重新算。

    以前只在调度器自己决定「重试」时清零，最低速度下中间有请求成功也不清：每分钟被限流
    一次、其余都成功，120 秒后整个任务照样被判「持续繁忙」。
    """
    scheduler = api_scheduler
    if scheduler is None:
        try:
            with _LIMIT_ONLY_LOCK:
                scheduler = _LIMIT_ONLY_SCHEDULERS.get(owner)
        except TypeError:  # 引擎不能弱引用：没有记过限流
            return
    if scheduler is None:
        return
    watch = _WATCHES.get(scheduler)
    if watch is not None and watch.first_hit:
        reset_minimum_capacity_watch(scheduler)


@dataclass
class _MinimumCapacityWatch:
    """Per-scheduler record of one continuous upstream rate-limit episode.

    ``first_hit``/``last_hit``/``hits`` drive the at-minimum grace window and
    are cleared whenever the caller makes progress.  The ``announced_*`` fields
    below drive what the *user* is told, and deliberately survive that reset:
    one limit episode is allowed to write two run-log lines (the slow-down and
    the slowest-setting notice) plus a progress line each minute, no matter how
    many individual retries it takes.
    """

    first_hit: float = 0.0
    last_hit: float = 0.0
    hits: int = 0
    last_signal: float = 0.0
    last_notice_at: float = 0.0
    announced_slowdown: bool = False
    announced_floor: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def start_new_episode_if_quiet(self, now: float) -> None:
        """Reset the user-visible announcements after a quiet stretch."""
        if self.last_signal and now - self.last_signal <= MINIMUM_CAPACITY_EPISODE_RESET_SECONDS:
            return
        self.last_notice_at = 0.0
        self.announced_slowdown = False
        self.announced_floor = False


_WATCHES: "WeakKeyDictionary[WeightedApiScheduler, _MinimumCapacityWatch]" = WeakKeyDictionary()
_WATCHES_LOCK = threading.Lock()


def _watch_for(scheduler: WeightedApiScheduler) -> _MinimumCapacityWatch:
    with _WATCHES_LOCK:
        watch = _WATCHES.get(scheduler)
        if watch is None:
            watch = _MinimumCapacityWatch()
            _WATCHES[scheduler] = watch
        return watch


def reset_minimum_capacity_watch(scheduler: WeightedApiScheduler) -> None:
    """Forget the current at-minimum grace window for ``scheduler``."""
    watch = _watch_for(scheduler)
    with watch.lock:
        watch.first_hit = 0.0
        watch.last_hit = 0.0
        watch.hits = 0


def _upstream_reason(exc: BaseException) -> str:
    """One short user-readable clause describing what upstream said."""
    reason = humanize_error(exc, fallback="")
    if not reason or "请求过于频繁" in reason:
        # The humanized sentence would only repeat what we are already saying.
        return ""
    if len(reason) > _UPSTREAM_REASON_MAX_CHARS:
        reason = reason[: _UPSTREAM_REASON_MAX_CHARS - 1] + "…"
    return f"（服务商反馈：{reason}）"


def _interruptible_sleep(delay: float, should_stop: Callable[[], bool] | None) -> None:
    deadline = time.monotonic() + delay
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if should_stop and should_stop():
            return
        time.sleep(min(0.25, remaining))


_CONCURRENCY_LIMIT_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\btoo\s+many\s+concurrent\b",
        r"\bmax(?:imum)?\s+concurrent\b",
        r"\bconcurrent(?:\s+\w+){0,4}\s+(?:limit|limited|exceeded|reached|quota|capacity)\b",
        r"\bconcurrency(?:\s+\w+){0,4}\s+(?:limit|limited|exceeded|reached|quota|capacity)\b",
        r"\b(?:limit|limited|exceeded|reached|quota|capacity)(?:\s+\w+){0,4}\s+concurren",
        r"\btoo\s+many\s+requests\b",
        r"\brate\s+limit(?:ed|ing)?\b",
        r"\bresource\s+exhausted\b",
        r"并发.{0,16}(?:上限|限制|限流|超限|过多|过高|达到|已满|超过|耗尽)",
        r"(?:上限|限制|限流|超限|过多|过高|达到|已满|超过|耗尽).{0,16}并发",
        r"同时.{0,12}请求.{0,12}(?:上限|限制|限流|超限|过多|过高|超过)",
        r"请求.{0,12}(?:过于频繁|太频繁|过多)",
    )
)

# 订阅账号额外认的限流写法（Issue #661 方案 §5.2），只在 classify_upstream_error（订阅路径）里用。
_SUBSCRIPTION_LIMIT_PATTERNS = _CONCURRENCY_LIMIT_PATTERNS + tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\brate[_\s-]*limit(?:ed|ing|[_\s-]*exceeded)?\b",
        # 智谱 1302/1305 与 MiniMax 2045-2047 速率限流码。
        r'(?:["\']?(?:error[_\s-]*)?(?:status[_\s-]*)?code["\']?\s*[:=]\s*["\']?(?:1302|1305|2045|2046|2047)["\']?\b)',
    )
)

_NON_TEMPORARY_LIMIT_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"insufficient[_\s-]*quota",
        r"\bquota\s+exceeded\b",
        r"\bbilling\b",
        r"\bpayment\b",
        r"\bbalance\b",
        r"余额不足",
        r"额度不足",
        r"欠费",
        r"未授权",
        r"unauthorized",
        r"forbidden",
        r"invalid\s+api\s+key",
        r"api\s+key\s+(?:invalid|expired|disabled)",
        r"model\s+(?:not\s+found|does\s+not\s+exist)",
        r"模型不存在",
    )
)


def is_api_concurrency_limit_error(
    exc: BaseException,
    *,
    subscription: bool = False,
) -> bool:
    """Return True for upstream feedback that lowering concurrency may fix."""
    if not subscription_rules_apply(subscription):
        return _legacy_is_api_concurrency_limit_error(exc)
    return classify_upstream_error(exc, subscription=True).kind == ERROR_CLASS_SHORT_RATE_LIMIT


def _legacy_is_api_concurrency_limit_error(exc: BaseException) -> bool:
    """main 上的判法，非订阅连接（或订阅登录开关关着）时照旧用它。"""
    texts = list(_collect_exception_texts(exc))
    if not texts:
        return False

    combined = "\n".join(texts)
    if _has_concurrency_pattern(combined) or _http_status_of(exc) == 429:
        # HTTP 429 本身就是「请求太多」：中转站的正文常常只有一句中文（「当前分组上游负载
        # 已饱和，请稍后再试」）或者空着，以前只认正文里的英文关键词，这种 429 被当成
        # 定死的拒绝、第一次就整批放弃（PDF 原位替换中译英一整份 26 秒「全部失败」）。
        # 余额、额度用完的 429 仍按「不是暂时的」处理。
        return not _has_non_temporary_limit_pattern_without_concurrency(combined)
    return False


def _subscription_account_from_scheduler(scheduler: object) -> tuple[str, str] | None:
    group = getattr(scheduler, "_group", scheduler)
    key = getattr(group, "_resource_key", None)
    if isinstance(key, tuple) and len(key) >= 3 and key[0] == "subscription":
        return (str(key[1] or "").strip().lower(), str(key[2] or "").strip())
    return None


def _is_subscription_scheduler(scheduler: object) -> bool:
    return _subscription_account_from_scheduler(scheduler) is not None


def _http_status_of(exc: BaseException) -> int:
    """``exc`` 或它的上一层原因带的 HTTP 状态码；没有时是 0。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status_code = getattr(current, "status_code", None)
        if status_code is None:
            status_code = getattr(getattr(current, "response", None), "status_code", None)
        if isinstance(status_code, int) and status_code:
            return status_code
        if isinstance(status_code, str) and status_code.strip().isdigit():
            return int(status_code)
        current = current.__cause__ or current.__context__
    return 0


def is_local_descriptor_limit_error(exc: BaseException) -> bool:
    """Recognize process/system descriptor exhaustion, including wrapped errors."""
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in {errno.EMFILE, errno.ENFILE}:
            return True
        if "too many open files" in str(current).casefold():
            return True
        for nested in (current.__cause__, current.__context__):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return False


def handle_api_concurrency_limit(
    exc: BaseException,
    *,
    scheduler: WeightedApiScheduler,
    request_generation: int | None,
    context_label: str,
    error_callback: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    subscription: bool | None = None,
) -> ApiConcurrencyLimitDecision | None:
    """Apply adaptive concurrency policy when an exception carries limit feedback.

    At the minimum cap the caller is told to retry after a backoff rather than
    being handed a task-fatal error immediately; only a key that stays limited
    for the whole grace window escalates to
    :class:`ApiKeyTemporarilyUnavailableError`.

    For subscription accounts, period quota exhaustion cools down the account
    and raises :class:`SubscriptionQuotaExhaustedError`, and invalid OAuth
    credentials mark the account ``sign_in_required`` and raise
    :class:`SubscriptionAuthInvalidError` without entering a retry storm.
    """
    account_key = _subscription_account_from_scheduler(scheduler)
    is_sub = subscription_rules_apply((account_key is not None) if subscription is None else bool(subscription))
    if not is_sub:
        account_key = None
    local_descriptor_limit = is_local_descriptor_limit_error(exc)
    if not local_descriptor_limit and not is_sub and not _legacy_is_api_concurrency_limit_error(exc):
        return None
    if not local_descriptor_limit and is_sub:
        classification = classify_upstream_error(exc, subscription=is_sub)
        if classification.kind == ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED:
            if account_key is not None and account_key[1]:
                from core.connection_pool import mark_subscription_account_cooling_down

                mark_subscription_account_cooling_down(
                    account_key[0],
                    account_key[1],
                    reset_at=classification.reset_at,
                    cooldown_seconds=classification.cooldown_seconds,
                    reason=str(exc or ""),
                )
            if is_sub:
                raise _subscription_quota_error(
                    reset_at=classification.reset_at,
                    cooldown_seconds=classification.cooldown_seconds,
                ) from exc
            return None
        if classification.kind == ERROR_CLASS_AUTH_INVALID:
            if account_key is not None and account_key[1]:
                from core.connection_pool import mark_subscription_account_sign_in_required

                mark_subscription_account_sign_in_required(
                    account_key[0],
                    account_key[1],
                    reason=str(exc or ""),
                )
            if is_sub:
                raise _subscription_auth_error() from exc
            return None
        if classification.kind != ERROR_CLASS_SHORT_RATE_LIMIT:
            return None
        if account_key is not None and account_key[1]:
            from core.connection_pool import mark_subscription_account_rate_limited

            mark_subscription_account_rate_limited(
                account_key[0],
                account_key[1],
                retry_after_seconds=classification.retry_after_seconds,
                reason=str(exc or ""),
            )

    decision = scheduler.register_concurrency_limit_hit(request_generation)
    if decision.action == API_CONCURRENCY_ACTION_REDUCED:
        _announce_slowdown(
            exc,
            scheduler=scheduler,
            decision=decision,
            context_label=context_label,
            error_callback=error_callback,
            local_descriptor_limit=local_descriptor_limit,
        )

    if decision.should_retry:
        # Progress was made (or the hit belonged to an older burst), so the
        # current limit episode is over.
        reset_minimum_capacity_watch(scheduler)
        return decision

    return _wait_out_minimum_capacity_limit(
        exc,
        scheduler=scheduler,
        decision=decision,
        context_label=context_label,
        error_callback=error_callback,
        should_stop=should_stop,
        local_descriptor_limit=local_descriptor_limit,
        subscription=is_sub,
    )


def _announce_slowdown(
    exc: BaseException,
    *,
    scheduler: WeightedApiScheduler,
    decision: ApiConcurrencyLimitDecision,
    context_label: str,
    error_callback: Callable[[str], None] | None,
    local_descriptor_limit: bool = False,
) -> None:
    """Report a slow-down to the user at most twice per limit episode.

    Upstream limit feedback arrives once per in-flight request, so one busy
    minute produces a whole burst of reductions.  Reporting every single step
    told the user nothing new and wrote a number — the group-level concurrency
    cap — that does not match anything they configured.  What they need to know
    is that we slowed down, why, and whether we have run out of room to slow
    down further; the exact step sizes stay in the debug log.
    """
    at_floor = decision.current_capacity <= decision.minimum_capacity
    now = time.monotonic()
    watch = _watch_for(scheduler)
    with watch.lock:
        watch.start_new_episode_if_quiet(now)
        watch.last_signal = now
        say_slowdown = not watch.announced_slowdown
        say_floor = at_floor and not watch.announced_floor
        watch.announced_slowdown = True
        watch.announced_floor = watch.announced_floor or at_floor
        if say_slowdown or say_floor:
            watch.last_notice_at = now

    reason = "本机句柄不足" if local_descriptor_limit else "上游限流"
    logger.debug(
        f"{context_label} {reason}：并发 {decision.previous_capacity} → "
        f"{decision.current_capacity}（最低 {decision.minimum_capacity}）"
    )
    if not error_callback:
        return

    if local_descriptor_limit:
        if say_slowdown:
            error_callback(
                f"{context_label} 本机同时打开的网络连接过多，已暂时降低速度并重试当前请求。"
            )
        return

    if say_slowdown and say_floor:
        error_callback(
            f"{context_label} 模型服务提示请求过于频繁，已降至最低速度并重试当前批次。{_upstream_reason(exc)}"
        )
    elif say_slowdown:
        error_callback(
            f"{context_label} 模型服务提示请求过于频繁，已自动降低发送速度并重试当前批次。{_upstream_reason(exc)}"
        )
    elif say_floor:
        error_callback(
            f"{context_label} 模型服务仍提示繁忙，已降至最低速度，正在继续重试当前批次。"
        )


def _wait_out_minimum_capacity_limit(
    exc: BaseException,
    *,
    scheduler: WeightedApiScheduler,
    decision: ApiConcurrencyLimitDecision,
    context_label: str,
    error_callback: Callable[[str], None] | None,
    should_stop: Callable[[], bool] | None,
    local_descriptor_limit: bool = False,
    subscription: bool = False,
) -> ApiConcurrencyLimitDecision:
    grace_seconds = (
        SUBSCRIPTION_MINIMUM_CAPACITY_GRACE_SECONDS
        if subscription
        else MINIMUM_CAPACITY_GRACE_SECONDS
    )
    episode_reset_seconds = (
        max(MINIMUM_CAPACITY_EPISODE_RESET_SECONDS, grace_seconds)
        if subscription
        else MINIMUM_CAPACITY_EPISODE_RESET_SECONDS
    )
    watch = _watch_for(scheduler)
    now = time.monotonic()
    with watch.lock:
        episode_expired = (
            watch.last_hit and now - watch.last_hit > episode_reset_seconds
        )
        if not watch.first_hit or episode_expired:
            watch.first_hit = now
            watch.hits = 0
        watch.last_hit = now
        watch.hits += 1
        elapsed = now - watch.first_hit
        attempt = watch.hits
        watch.start_new_episode_if_quiet(now)
        watch.last_signal = now
        # The first at-minimum hit of an episode still owes the user one line:
        # nothing was said yet if we started out at the slowest setting.
        say_floor = not watch.announced_floor
        # Afterwards keep a slow heartbeat so a long wait does not look like a
        # hang, without one line per retry.  Only while this wait has really
        # lasted that long: a batch that got through restarts ``first_hit``, and
        # the next hit used to say 「已等待 0 秒」 (本机验证 2026-10-21).
        say_heartbeat = (
            not say_floor
            and watch.last_notice_at
            and now - watch.last_notice_at >= LIMIT_WAIT_NOTICE_INTERVAL_SECONDS
            and elapsed >= LIMIT_WAIT_NOTICE_INTERVAL_SECONDS
        )
        watch.announced_slowdown = True
        watch.announced_floor = True
        if say_floor or say_heartbeat:
            watch.last_notice_at = now

    if elapsed >= grace_seconds:
        if local_descriptor_limit:
            raise ApiKeyTemporarilyUnavailableError(
                "本机同时打开的网络连接持续过多，已降至最低速度仍无法继续。"
                "请关闭其他占用网络的程序后重试。"
            ) from exc
        raise still_rate_limited_error(elapsed) from exc

    delay = min(
        MINIMUM_CAPACITY_MAX_DELAY,
        MINIMUM_CAPACITY_BASE_DELAY * (2 ** min(attempt - 1, 6)),
    )
    delay *= 0.75 + random.random() * 0.5
    # 上游给了 Retry-After 就按它说的等（取两者较大的），本地公式在它面前只会
    # 提前打过去、把限流窗口重新刷一遍。本机句柄不足与上游无关，不看这个头。
    upstream_wait = (
        None
        if local_descriptor_limit
        else extract_retry_after(exc, subscription=subscription)
    )
    if upstream_wait is not None and upstream_wait > delay:
        logger.debug(f"{context_label} 上游要求等待 {upstream_wait:.1f}s，按其时间退避")
        delay = upstream_wait
    reason = "本机句柄仍不足" if local_descriptor_limit else "上游仍在限流"
    logger.warning(
        f"{context_label} {reason}（并发已在最低档 {decision.current_capacity}）；"
        f"等待 {delay:.1f}s 后重试当前批次，已持续 {int(elapsed)}s。"
    )
    if error_callback:
        if local_descriptor_limit and say_floor:
            error_callback(
                f"{context_label} 本机同时打开的网络连接仍然过多，已降至最低速度，稍后将重试。"
            )
        elif local_descriptor_limit and say_heartbeat:
            error_callback(
                f"{context_label} 本机同时打开的网络连接仍然过多，已等待 {int(elapsed)} 秒，正在继续重试。"
            )
        elif say_floor:
            error_callback(
                f"{context_label} 模型服务仍提示繁忙，已降至最低速度，稍后将重试当前批次。{_upstream_reason(exc)}"
            )
        elif say_heartbeat:
            error_callback(
                f"{context_label} 模型服务仍提示繁忙，已等待 {int(elapsed)} 秒，正在继续重试当前批次。"
            )
    _interruptible_sleep(delay, should_stop)
    return replace(decision, action=API_CONCURRENCY_ACTION_RETRY_CURRENT)


def wait_for_upstream_retry_after(
    exc: BaseException,
    should_stop: Callable[[], bool] | None = None,
    *,
    subscription: bool = False,
    max_seconds: float | None = None,
) -> float:
    """Sleep for the Retry-After upstream sent with ``exc``, if any.

    For retry paths that otherwise resend right after a step down (Word):
    resending before the server's own wait only refreshes its limit window.
    Returns the seconds waited (0 when there was no header).
    """
    delay = extract_retry_after(exc, subscription=subscription, max_seconds=max_seconds)
    if not delay:
        return 0.0
    _interruptible_sleep(delay, should_stop)
    return delay


def _has_concurrency_pattern(text: str) -> bool:
    return any(pattern.search(text) for pattern in _CONCURRENCY_LIMIT_PATTERNS)


def _has_non_temporary_limit_pattern_without_concurrency(text: str) -> bool:
    if not any(pattern.search(text) for pattern in _NON_TEMPORARY_LIMIT_PATTERNS):
        return False
    return not re.search(r"concurr|并发|同时.{0,8}请求", text, re.IGNORECASE)


def _collect_exception_texts(exc: BaseException) -> Iterable[str]:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]

    while stack:
        current = stack.pop()
        current_id = id(current)
        if current_id in seen:
            continue
        seen.add(current_id)

        message = str(current).strip()
        if message:
            yield message
        yield current.__class__.__name__

        for attr in ("status_code", "code", "type"):
            value = getattr(current, attr, None)
            if value not in (None, ""):
                yield str(value)

        body = getattr(current, "body", None)
        if body not in (None, ""):
            yield _stringify_payload(body)

        response = getattr(current, "response", None)
        if response is not None:
            yield from _collect_response_texts(response)

        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                stack.append(linked)


def _extract_raw_retry_after_seconds(exc: BaseException) -> float | None:
    """Return the uncapped ``Retry-After`` seconds from ``exc``, or ``None``."""
    for current in _exception_chain(exc):
        for headers in _response_headers_candidates(current):
            for name in _RETRY_AFTER_HEADERS:
                seconds = _parse_raw_retry_after_value(_header_value(headers, name))
                if seconds is not None:
                    return seconds
    return None


def extract_retry_after(
    exc: BaseException,
    *,
    subscription: bool = False,
    max_seconds: float | None = None,
) -> float | None:
    """Return how many seconds upstream asked us to wait, or ``None``.

    上游在 429/503 上用 ``Retry-After``（秒数或 HTTP-date 两种格式）告诉客户端
    多久之后再来。这个头以前被完整丢弃，退避只按本地公式算。返回值按
    :data:`UPSTREAM_RETRY_AFTER_MAX_SECONDS`（订阅账号按
    :data:`SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS`）封顶，负数和解析不了的值当作没有。
    """
    raw = _extract_raw_retry_after_seconds(exc)
    if raw is None:
        return None
    cap = (
        float(max_seconds)
        if max_seconds is not None
        else (
            SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS
            if subscription_rules_apply(subscription)
            else UPSTREAM_RETRY_AFTER_MAX_SECONDS
        )
    )
    return min(raw, max(0.0, cap))


def _exception_chain(exc: BaseException) -> Iterable[BaseException]:
    """Yield ``exc`` and everything it wraps, the same walk the classifier does."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                stack.append(linked)


def _response_headers_candidates(exc: BaseException) -> Iterable[Any]:
    response = getattr(exc, "response", None)
    if response is not None:
        yield getattr(response, "headers", None)
    # 少数封装层把 headers 直接挂在异常上（不经过 response）。
    yield getattr(exc, "headers", None)


def _header_value(headers: Any, name: str) -> Any:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except Exception:
            value = None
        if value not in (None, ""):
            return value
    # 普通 dict 可能大小写和真实响应头不一样；httpx.Headers 本身不区分大小写。
    items = getattr(headers, "items", None)
    if callable(items):
        try:
            lowered = name.casefold()
            return next(
                (value for key, value in items() if str(key).casefold() == lowered and value not in (None, "")),
                None,
            )
        except Exception:
            return None
    return None


def _parse_raw_retry_after_value(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    seconds: float | None = None
    try:
        seconds = float(text)
    except ValueError:
        seconds = _parse_http_date_seconds(text)
    # ``inf``/``nan`` 来自畸形头，不能让它们进到 time.sleep 里。
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _parse_retry_after_value(value: Any) -> float | None:
    seconds = _parse_raw_retry_after_value(value)
    if seconds is None:
        return None
    return min(seconds, UPSTREAM_RETRY_AFTER_MAX_SECONDS)



def _parse_http_date_seconds(text: str) -> float | None:
    """Retry-After 的 HTTP-date 写法（``Wed, 21 Oct 2015 07:28:00 GMT``）。"""
    try:
        date = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if date is None:
        return None
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return (date - datetime.now(timezone.utc)).total_seconds()


def _collect_response_texts(response: Any) -> Iterable[str]:
    status_code = getattr(response, "status_code", None)
    if status_code not in (None, ""):
        yield f"HTTP {status_code}"

    # 限流响应里的 Retry-After 是上游给的「多久之后再来」，
    # 以前连头都没读过，判定和退避都只按本地公式走（审计 中-13）。
    headers = getattr(response, "headers", None)
    for name in _RETRY_AFTER_HEADERS:
        value = _header_value(headers, name)
        if value not in (None, ""):
            yield f"{name}: {value}"

    # 流式响应(httpx.Response 处于 stream 模式且未被读取)访问 .text/.content
    # 会抛 httpx.ResponseNotRead(RuntimeError 子类),不是 AttributeError,
    # getattr 的 default 参数拦不住——必须显式 try/except,否则限流分类器
    # 自身崩溃会穿透批次二分和降级阶梯,直接打崩整个翻译任务。
    for attr in ("text", "content"):
        try:
            value = getattr(response, attr, None)
        except Exception as exc:
            logger.debug(f"读取限流响应正文失败，已忽略：{exc!r}")
            continue
        if value not in (None, b"", ""):
            yield _stringify_payload(value)

    json_method = getattr(response, "json", None)
    if callable(json_method):
        try:
            yield _stringify_payload(json_method())
        except Exception:
            return


def _stringify_payload(payload: Any) -> str:
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    if isinstance(payload, (dict, list, tuple)):
        try:
            return json.dumps(payload, ensure_ascii=False)
        except Exception:
            return str(payload)
    return str(payload)
