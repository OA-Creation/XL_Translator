"""Connection allocation and failover decisions for one role's pool.

A pool is an ordered list of whole endpoints.  Two questions live here:

* which entry a starting task should occupy, and
* where to go next when the one in use stops working.

Both answers are pure functions over the pool plus the state passed in, so the
task manager can decide without this module reaching into settings or tasks.
"""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from config import normalize_cloud_base_url
from core.api_concurrency_control import is_used_up_429_error
from core.connection_outage import never_connected

if TYPE_CHECKING:
    # 只用作类型标注；运行时不导入 settings，免得本模块和订阅模块被拉进 settings 所在的大环。
    from settings import ModelConnection

# A dead endpoint takes every account on it down with it, so the next
# candidate has to be a different Base URL.  A rejected credential, an
# exhausted period quota, or an invalidated sign-in only burns its own
# account/entry.  Rate limits and blips are not a pool problem at all:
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


class ConnectionPolicy(Protocol):
    """Pool rules for one kind of connection, registered by the module that owns it.

    Every method answers "not mine" (``None`` / ``False``) for other kinds, so
    with nothing registered the pool treats every entry as a plain API-key
    connection.
    """

    def classify_failure(
        self,
        exc: BaseException,
        status: int,
        connection: ModelConnection | None,
    ) -> str | None: ...

    def endpoint_identity(self, connection: ModelConnection) -> str | None: ...

    def account_key(self, connection: ModelConnection | None) -> Hashable | None: ...

    def is_unavailable(self, connection: ModelConnection | None, now: float | None) -> bool: ...

    def record_result(self, connection: ModelConnection, exc: BaseException | None) -> None: ...


_CONNECTION_POLICIES: list[ConnectionPolicy] = []


def register_connection_policy(policy: ConnectionPolicy) -> None:
    """Plug in the pool rules of one kind of connection (see :class:`ConnectionPolicy`)."""
    if policy not in _CONNECTION_POLICIES:
        _CONNECTION_POLICIES.append(policy)


def record_connection_result(
    connection: ModelConnection,
    exc: BaseException | None = None,
) -> None:
    """Tell the registered policies how one call on ``connection`` ended (``exc`` None: success)."""
    for policy in _CONNECTION_POLICIES:
        policy.record_result(connection, exc)


def _account_key(connection: ModelConnection | None) -> Hashable | None:
    for policy in _CONNECTION_POLICIES:
        key = policy.account_key(connection)
        if key is not None:
            return key
    return None


def _is_unavailable(connection: ModelConnection | None, now: float | None) -> bool:
    return any(policy.is_unavailable(connection, now) for policy in _CONNECTION_POLICIES)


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
) -> str:
    """Classify why a request failed, in pool terms."""
    # The status comes first: the text transport marks every failure it
    # raises no_replay (it never resends by itself), including a 503 or a
    # 401.  Checking the marker first kept every OpenAI-compatible connection
    # from ever handing over to its backup.
    status = _status_code(exc)
    for policy in _CONNECTION_POLICIES:
        kind = policy.classify_failure(exc, status, connection)
        if kind is not None:
            return kind
    if status in _CREDENTIAL_STATUS:
        return FAILURE_CREDENTIAL
    if status == 429:
        # 余额、额度用完也有发成 429 的（OpenAI、Kimi）：和 402 一样，等多久都不会好。
        return FAILURE_CREDENTIAL if is_used_up_429_error(exc) else FAILURE_TRANSIENT
    if status in _ENDPOINT_STATUS:
        return FAILURE_ENDPOINT
    if never_connected(exc):
        # Nothing was sent, so nothing can be paid twice.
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
    name when no URL exists at all.  A registered :class:`ConnectionPolicy` may
    name the endpoint of its own kind of connection instead.
    """
    for policy in _CONNECTION_POLICIES:
        identity = policy.endpoint_identity(connection)
        if identity is not None:
            return identity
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
    Entries a registered :class:`ConnectionPolicy` reports unavailable (an
    account cooling down, say) are skipped while other candidates remain.
    """
    usable = [conn for conn in connections if conn is not None]
    if not usable:
        raise ValueError("连接池为空，无法分配连接。")

    available = [conn for conn in usable if not _is_unavailable(conn, now)]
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
    server that is down does not care which account asks.  A non-recoverable
    failure removes the other entries a registered :class:`ConnectionPolicy`
    puts on the same account, and entries it reports unavailable are skipped.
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
    dead_account = (
        _account_key(failed)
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
        if dead_account is not None and _account_key(connection) == dead_account:
            continue
        if _is_unavailable(connection, now):
            continue
        remaining.append(connection)
    return remaining
