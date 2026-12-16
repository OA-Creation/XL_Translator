"""Neutral registry for connection-mode-specific endpoint, identity, and rate policies.

Generic modules (``core/local_endpoint.py``, ``core/model_api_identity.py``,
``core/surface_rate.py``) query this registry by connection mode instead of
hardcoding mode-specific branches.  A connection-mode module registers its
:class:`ModePolicy` when imported.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

ApiGroupSignature = tuple[str, str, str, str]


@dataclass(frozen=True)
class ModePolicy:
    """Behavior extensions registered for one non-standard connection mode."""

    mode: str
    # Loopback endpoint is a local forwarder to a remote service, not a local model.
    never_local: bool = False
    # Which built-in tier ("cloud" or "local") supplies rate defaults and bounds.
    base_rate_mode: str = "cloud"
    # Optional upstream scheduler group signature for connections of this mode.
    group_signature: Callable[[Any], ApiGroupSignature] | None = None
    # Optional per-connection hard concurrency cap and (ceiling, start) shaper.
    concurrency_cap: Callable[[Any | None], int] | None = None
    effective_concurrency: Callable[[int, int], tuple[int, int]] | None = None


_POLICIES: dict[str, ModePolicy] = {}


def _normalize_mode(mode: object) -> str:
    return str(mode or "").strip().lower()


def register_mode_policy(policy: ModePolicy) -> None:
    """Register (or replace) the policy for ``policy.mode``."""
    key = _normalize_mode(policy.mode)
    if key:
        _POLICIES[key] = policy


def get_mode_policy(mode: object) -> ModePolicy | None:
    """Return the registered :class:`ModePolicy` for ``mode``, or ``None``."""
    key = _normalize_mode(mode)
    if not key:
        return None
    return _POLICIES.get(key)


def is_non_local_mode(mode: object) -> bool:
    """Return whether ``mode`` explicitly opts out of local-endpoint detection."""
    policy = get_mode_policy(mode)
    return bool(policy is not None and policy.never_local)


__all__ = [
    "ApiGroupSignature",
    "ModePolicy",
    "get_mode_policy",
    "is_non_local_mode",
    "register_mode_policy",
]
