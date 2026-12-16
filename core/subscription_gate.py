"""Single entry point for the subscription-account login switch (#661) and target resolution.

All runtime checks of ``internal_switches.subscription_accounts_enabled()`` flow
through this module so the internal switch is evaluated in exactly one place.
This module also registers the ``"subscription"`` :class:`ModePolicy` with
``core.mode_policy`` so generic endpoint, identity, and rate modules stay free
of subscription-specific branches.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from config import (
    MODEL_ROLE_LABELS,
    ROLE_CLEANER,
    ROLE_TRANSLATION,
    SUBSCRIPTION_CONCURRENCY_DEFAULT,
    SUBSCRIPTION_CONCURRENCY_MAX,
    SUBSCRIPTION_CONCURRENCY_MIN,
)
from core import internal_switches
from core.mode_policy import ApiGroupSignature, ModePolicy, register_mode_policy

SUBSCRIPTION_MODE = "subscription"
SUBSCRIPTION_DISABLED_STATUS = "subscription_disabled"
SUBSCRIPTION_DISABLED_MESSAGE = internal_switches.SUBSCRIPTION_DISABLED_MESSAGE
SUBSCRIPTION_ALLOWED_ROLES = frozenset({ROLE_TRANSLATION, ROLE_CLEANER})


@dataclass(frozen=True)
class SubscriptionTarget:
    """Resolved subscription target fields or structured refusal reason."""

    ok: bool
    status: str = "ok"
    message: str = ""
    role: str = ""
    provider: str = ""
    account_id: str = ""
    model: str = ""
    connection_id: str = ""


def is_subscription_enabled() -> bool:
    """Return whether subscription-account login (#661) is currently enabled."""
    return internal_switches.subscription_accounts_enabled()


def role_supports_subscription(role: str) -> bool:
    """Return whether ``role`` may use a subscription OAuth connection."""
    return str(role or "").strip() in SUBSCRIPTION_ALLOWED_ROLES


def subscription_role_available(role: str) -> bool:
    """Return whether subscription login is enabled and allowed for ``role``."""
    return is_subscription_enabled() and role_supports_subscription(role)


def require_subscription_enabled(
    error_factory: Callable[[str], BaseException] = RuntimeError,
) -> None:
    """Raise ``error_factory(SUBSCRIPTION_DISABLED_MESSAGE)`` when the switch is off."""
    if not is_subscription_enabled():
        raise error_factory(SUBSCRIPTION_DISABLED_MESSAGE)


def resolve_subscription_target(
    *,
    role: str | None = None,
    connection: object | None = None,
    settings: object | None = None,
    check_role: bool = True,
    fallback_provider: bool = True,
    fallback_model: bool = True,
    require_account: bool = False,
    require_model: bool = False,
    missing_account_message: str = "请先登录并绑定订阅账号。",
    missing_model_message: str = "请先填写订阅账号要使用的模型名称。",
) -> SubscriptionTarget:
    """Gate and extract subscription routing fields from ``connection`` or ``settings``.

    Evaluates in order:
    1. Subscription feature switch (``is_subscription_enabled()``).
    2. Role eligibility when ``check_role=True`` (only ``translation`` and ``cleaner``).
    3. Field extraction from ``connection`` (or ``settings.engine.connections[0]``):
       ``sub_provider`` (with optional fallback to ``provider``), ``sub_account_id``,
       ``sub_model`` (with optional fallback to ``model``), and ``id``/``connection_id``.
    4. Optional presence validation for ``account_id`` and ``model``.
    """
    if not is_subscription_enabled():
        return SubscriptionTarget(
            ok=False,
            status=SUBSCRIPTION_DISABLED_STATUS,
            message=SUBSCRIPTION_DISABLED_MESSAGE,
        )

    resolved_role = (
        str(role or "").strip()
        if role is not None
        else str(getattr(settings, "_runtime_model_role", ROLE_TRANSLATION) or ROLE_TRANSLATION).strip()
    )
    if check_role and not role_supports_subscription(resolved_role):
        label = MODEL_ROLE_LABELS.get(resolved_role, str(resolved_role or "模型"))
        return SubscriptionTarget(
            ok=False,
            status="unsupported_role",
            message=f"{label}只能使用云端 API，不能使用订阅账号。",
            role=resolved_role,
        )

    source = connection
    if source is None and settings is not None:
        engine = getattr(settings, "engine", None)
        connections = getattr(engine, "connections", None) if engine is not None else None
        source = connections[0] if connections else None

    raw_provider = str(getattr(source, "sub_provider", "") or "") if source is not None else ""
    if not raw_provider and fallback_provider and source is not None:
        raw_provider = str(getattr(source, "provider", "") or "")
    provider = raw_provider.strip().lower()

    account_id = str(getattr(source, "sub_account_id", "") or "").strip() if source is not None else ""

    raw_model = str(getattr(source, "sub_model", "") or "") if source is not None else ""
    if not raw_model and fallback_model and source is not None:
        raw_model = str(getattr(source, "model", "") or "")
    model = raw_model.strip()

    raw_conn_id = ""
    if source is not None:
        raw_conn_id = str(getattr(source, "id", "") or getattr(source, "connection_id", "") or "")
    connection_id = raw_conn_id.strip()

    if require_account and not account_id:
        return SubscriptionTarget(
            ok=False,
            status="missing_subscription_account",
            message=missing_account_message,
            role=resolved_role,
            provider=provider,
            model=model,
            connection_id=connection_id,
        )
    if require_model and not model:
        return SubscriptionTarget(
            ok=False,
            status="missing_model",
            message=missing_model_message,
            role=resolved_role,
            provider=provider,
            account_id=account_id,
            connection_id=connection_id,
        )

    return SubscriptionTarget(
        ok=True,
        role=resolved_role,
        provider=provider,
        account_id=account_id,
        model=model,
        connection_id=connection_id,
    )


def subscription_account_cap(config: object | None) -> int:
    """Return one subscription account's hard concurrency cap (1..50, default 10).

    The hidden ``OA`` concurrency unlock code applies only to cloud API-key
    connections and never lifts a subscription account above 50.
    """
    raw = getattr(config, "sub_max_concurrency", SUBSCRIPTION_CONCURRENCY_DEFAULT)
    if raw is None or isinstance(raw, bool):
        value = SUBSCRIPTION_CONCURRENCY_DEFAULT
    else:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = SUBSCRIPTION_CONCURRENCY_DEFAULT
    return max(SUBSCRIPTION_CONCURRENCY_MIN, min(SUBSCRIPTION_CONCURRENCY_MAX, value))


def subscription_effective_concurrency(
    base_concurrency: int,
    account_cap: int,
) -> tuple[int, int]:
    """Compute ``(effective_ceiling, effective_start)`` for a subscription account.

    Applied as ``min(translation_param_concurrency, account_cap)`` with a smooth
    ramp-up starting from ``min(10, effective_ceiling)`` so high account caps
    (up to 50) never blast 50 requests on cold start.
    """
    clamped_cap = max(
        SUBSCRIPTION_CONCURRENCY_MIN,
        min(SUBSCRIPTION_CONCURRENCY_MAX, int(account_cap)),
    )
    ceiling = max(1, min(max(1, int(base_concurrency)), clamped_cap))
    start = min(SUBSCRIPTION_CONCURRENCY_DEFAULT, ceiling)
    return ceiling, start


def subscription_group_signature(config: object) -> ApiGroupSignature:
    """Return the upstream concurrency-pool signature for a subscription connection."""
    provider = str(getattr(config, "provider", "") or "").strip()
    sub_provider = str(getattr(config, "sub_provider", "") or provider).strip().lower()
    sub_account_id = str(getattr(config, "sub_account_id", "") or "").strip()
    if not sub_account_id:
        connection_id = str(getattr(config, "connection_id", "") or "").strip()
        sub_account_id = f"conn:{connection_id}" if connection_id else ""
    return (SUBSCRIPTION_MODE, sub_provider, sub_account_id, "")


register_mode_policy(
    ModePolicy(
        mode=SUBSCRIPTION_MODE,
        never_local=True,
        base_rate_mode="cloud",
        group_signature=subscription_group_signature,
        concurrency_cap=subscription_account_cap,
        effective_concurrency=subscription_effective_concurrency,
    )
)

__all__ = [
    "SUBSCRIPTION_ALLOWED_ROLES",
    "SUBSCRIPTION_DISABLED_MESSAGE",
    "SUBSCRIPTION_DISABLED_STATUS",
    "SUBSCRIPTION_MODE",
    "SubscriptionTarget",
    "is_subscription_enabled",
    "require_subscription_enabled",
    "resolve_subscription_target",
    "role_supports_subscription",
    "subscription_account_cap",
    "subscription_effective_concurrency",
    "subscription_group_signature",
    "subscription_role_available",
]
