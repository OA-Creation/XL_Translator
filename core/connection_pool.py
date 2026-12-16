"""Connection allocation and failover decisions for one role's pool.

A pool is an ordered list of whole endpoints.  Two questions live here:

* which entry a starting task should occupy, and
* where to go next when the one in use stops working.

Both answers are pure functions over the pool plus the state passed in, so the
task manager can decide without this module reaching into settings or tasks.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

from config import normalize_cloud_base_url
from core.api_concurrency_control import (
    DEFAULT_QUOTA_COOLDOWN_SECONDS,
    ERROR_CLASS_AUTH_INVALID,
    ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED,
    ERROR_CLASS_SHORT_RATE_LIMIT,
    classify_upstream_error,
    subscription_rules_apply,
)
from settings import ModelConnection

# A dead endpoint takes every account on it down with it, so the next
# candidate has to be a different Base URL.  A rejected credential, an
# exhausted period quota, or an invalidated OAuth session only burns its own
# account/entry.  Short rate limits and blips are not a pool problem at all:
# the dispatcher already backs off and retries in place.
FAILURE_ENDPOINT = "endpoint"
FAILURE_CREDENTIAL = "credential"
FAILURE_QUOTA = "quota"
FAILURE_AUTH_INVALID = "auth_invalid"
FAILURE_TRANSIENT = "transient"

NON_RECOVERABLE_FAILURES = frozenset({
    FAILURE_CREDENTIAL,
    FAILURE_QUOTA,
    FAILURE_AUTH_INVALID,
})

SUBSCRIPTION_ACCOUNT_HEALTHY = "healthy"
SUBSCRIPTION_ACCOUNT_RATE_LIMITED = "rate_limited"
SUBSCRIPTION_ACCOUNT_COOLING_DOWN = "cooling_down"
SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED = "sign_in_required"

SubscriptionAccountKey = tuple[str, str]

_CREDENTIAL_STATUS = {401, 402, 403}
_ENDPOINT_STATUS = {500, 502, 503, 504}

_CREDENTIAL_MARKERS = (
    "invalid api key",
    "incorrect api key",
    "unauthorized",
    "forbidden",
    "insufficient_quota",
    "billing hard limit",
    "余额不足",
    "额度不足",
    "未授权",
)

_ENDPOINT_MARKERS = (
    "connection refused",
    "connection error",
    "name or service not known",
    "temporary failure in name resolution",
    "nodename nor servname",
    "failed to establish a new connection",
    "connect timeout",
    "bad gateway",
    "service unavailable",
    "无法连接",
    "连接被拒绝",
)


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


def _status_code(exc: BaseException) -> int:
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
    try:
        return int(status_code)
    except (TypeError, ValueError):
        return 0


def classify_connection_failure(
    exc: BaseException,
    *,
    connection: ModelConnection | None = None,
    subscription: bool | None = None,
) -> str:
    """Classify why a request failed, in pool terms."""
    # The status comes first: the text transport marks every failure it
    # raises no_replay (it never resends by itself), including a 503 or a
    # 401.  Checking the marker first kept every OpenAI-compatible connection
    # from ever handing over to its backup.
    is_sub = subscription_rules_apply(
        _is_subscription_connection(connection)
        if subscription is None
        else bool(subscription)
    )
    status = _status_code(exc)
    if not is_sub:
        return _legacy_classify_connection_failure(exc, status)
    classification = classify_upstream_error(exc, subscription=True)
    if classification.kind == ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED:
        return FAILURE_QUOTA
    if classification.kind == ERROR_CLASS_AUTH_INVALID:
        return FAILURE_AUTH_INVALID
    if classification.kind == ERROR_CLASS_SHORT_RATE_LIMIT:
        return FAILURE_TRANSIENT

    if status in _CREDENTIAL_STATUS:
        return FAILURE_AUTH_INVALID
    return _legacy_classify_connection_failure(exc, status)


def _legacy_classify_connection_failure(exc: BaseException, status: int) -> str:
    """main 上的判法：非订阅连接（或订阅登录开关关着）时照旧用它。"""
    if status in _CREDENTIAL_STATUS:
        return FAILURE_CREDENTIAL
    if status == 429:
        return FAILURE_TRANSIENT
    if status in _ENDPOINT_STATUS:
        return FAILURE_ENDPOINT
    if getattr(exc, "no_replay", False):
        # A timeout or a cut-off answer: the server may have done the work, and
        # one slow reply is no reason to burn the connection.
        return FAILURE_TRANSIENT

    message = str(exc or "").casefold()
    if any(marker in message for marker in _CREDENTIAL_MARKERS):
        return FAILURE_CREDENTIAL
    if any(marker in message for marker in _ENDPOINT_MARKERS):
        return FAILURE_ENDPOINT
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return FAILURE_ENDPOINT
    return FAILURE_TRANSIENT


def should_switch_connection(failure_kind: str) -> bool:
    """Return whether a failure justifies leaving the current connection."""
    return failure_kind in {
        FAILURE_ENDPOINT,
        FAILURE_CREDENTIAL,
        FAILURE_QUOTA,
        FAILURE_AUTH_INVALID,
    }


def endpoint_identity(connection: ModelConnection) -> str:
    """Return what "the same server" means when skipping a dead endpoint.

    Raw Base URLs cannot be compared: two providers with SDK-owned endpoints
    both leave the field empty without sharing a server, and one server can be
    written several ways.  Resolve the URL first and fall back to the provider
    name when no URL exists at all.

    Subscription connections all transit the local CLIProxyAPI port, so their
    endpoint identity is keyed by subscription vendor instead of the loopback URL.
    """
    if _is_subscription_connection(connection):
        vendor = str(
            getattr(connection, "sub_provider", "") or connection.provider or ""
        ).strip().lower()
        return f"subscription:{vendor}" if vendor else "subscription"
    normalized = normalize_cloud_base_url(
        connection.provider,
        connection.base_url,
    ).rstrip("/")
    if normalized:
        return normalized
    raw = str(connection.base_url or "").strip().rstrip("/")
    if raw:
        return raw
    return f"provider:{str(connection.provider or '').strip()}"


@dataclass(frozen=True)
class ConnectionAllocation:
    connection: ModelConnection
    # Every entry the task may fall back to, in the order it should try them.
    candidates: tuple[ModelConnection, ...]
    shared: bool


def allocate_connection(
    connections: list[ModelConnection],
    *,
    busy_connection_ids: frozenset[str] = frozenset(),
    spread: bool = False,
    now: float | None = None,
) -> ConnectionAllocation:
    """Choose the entry a starting task should occupy.

    With spreading off, every task takes the primary and the rest of the pool
    exists only as failover.  With it on, a task takes the first entry nobody
    is using, so a task running on its own still lands on the primary.
    Cooling-down or sign-in-required subscription accounts are skipped while
    healthy candidates remain in the pool.
    """
    usable = [conn for conn in connections if conn is not None]
    if not usable:
        raise ValueError("连接池为空，无法分配连接。")

    available = [
        conn
        for conn in usable
        if not is_subscription_connection_unavailable(conn, now=now)
    ]
    preferred = available or usable

    if not spread:
        chosen = preferred[0]
        return ConnectionAllocation(
            connection=chosen,
            candidates=tuple(preferred),
            shared=chosen.id in busy_connection_ids,
        )

    for connection in preferred:
        if connection.id not in busy_connection_ids:
            return ConnectionAllocation(
                connection=connection,
                candidates=_ordered_from(preferred, connection),
                shared=False,
            )

    # Everything is occupied; fall back to the first available entry and let
    # the caller warn about the shared connection rather than refusing to start.
    chosen = preferred[0]
    return ConnectionAllocation(
        connection=chosen,
        candidates=tuple(preferred),
        shared=True,
    )


def _ordered_from(
    connections: list[ModelConnection],
    start: ModelConnection,
) -> tuple[ModelConnection, ...]:
    """Return the pool starting at ``start``, wrapping around."""
    index = next(
        (position for position, conn in enumerate(connections) if conn.id == start.id),
        0,
    )
    return tuple(connections[index:] + connections[:index])


def failover_candidates(
    candidates: tuple[ModelConnection, ...] | list[ModelConnection],
    *,
    failed_connection_id: str,
    failure_kind: str,
    exhausted_connection_ids: frozenset[str] = frozenset(),
    now: float | None = None,
) -> list[ModelConnection]:
    """Return the entries still worth trying after a failure.

    An endpoint failure removes every entry sharing that Base URL, because a
    server that is down does not care which account asks.  A subscription
    quota or auth failure removes other entries referencing the exact same
    subscription account while keeping distinct accounts and backup API keys.
    """
    ordered = [conn for conn in candidates if conn is not None]
    failed = next(
        (conn for conn in ordered if conn.id == failed_connection_id),
        None,
    )
    dead_endpoint = (
        endpoint_identity(failed)
        if failed is not None and failure_kind == FAILURE_ENDPOINT
        else None
    )
    dead_sub_account = (
        subscription_account_key(failed)
        if failed is not None and failure_kind in NON_RECOVERABLE_FAILURES
        else None
    )

    remaining: list[ModelConnection] = []
    for connection in ordered:
        if connection.id == failed_connection_id:
            continue
        if connection.id in exhausted_connection_ids:
            continue
        if dead_endpoint and endpoint_identity(connection) == dead_endpoint:
            continue
        if dead_sub_account and subscription_account_key(connection) == dead_sub_account:
            continue
        if is_subscription_connection_unavailable(connection, now=now):
            continue
        remaining.append(connection)
    return remaining
