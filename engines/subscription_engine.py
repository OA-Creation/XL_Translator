"""OpenAI-compatible engine routed through the local subscription proxy (#661).

Extracted from ``core/engine_dispatcher.py`` so provider engines live under
``engines/`` while the dispatcher only calls :func:`build_subscription_engine`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from core import subscription_accounts, subscription_gate
from core.subscription_accounts import (
    SubscriptionAccountError,
    SubscriptionQuotaBlockedError,
    SubscriptionReauthRequiredError,
    SubscriptionRoute,
    is_quota_blocked_error,
    is_token_expired_error,
)
from core.subscription_proxy import SubscriptionProxyError
from core.text_transport import clear_protocol_cache
from engines.openai_engine import OpenAIEngine

if TYPE_CHECKING:
    from settings import AppSettings


class SubscriptionOpenAIEngine(OpenAIEngine):
    """OpenAI-compatible engine routed through local CLIProxyAPI with account prefix."""

    def __init__(
        self,
        *,
        route: SubscriptionRoute,
        connection_id: str = "",
        model_role: str = "translation",
        thinking: str = "auto",
    ) -> None:
        super().__init__(
            api_key=route.api_key,
            model=route.routed_model,
            base_url=route.base_url,
            api_mode="auto",
            connection_id=connection_id,
            model_role=model_role,
            engine_name_prefix=f"subscription/{route.provider}",
            response_label=f"Subscription({route.provider})",
            provider=route.provider,
            thinking=thinking,
        )
        self._route = route
        self._raw_model = route.raw_model
        self._pending_error: Exception | None = route.pending_error
        self._refresh_lock = threading.Lock()
        self._refresh_generation = 0

    @property
    def engine_name(self) -> str:
        return f"subscription/{self._route.provider}/{self._raw_model}"

    @property
    def subscription_route(self) -> SubscriptionRoute:
        return self._route

    def _apply_route(self, route: SubscriptionRoute) -> None:
        self._route = route
        self.rebind(route.api_key, route.base_url, route.routed_model)
        self._pending_error = route.pending_error

    def _invoke_with_token_refresh(self, invoke: Callable[[], str]) -> str:
        if self._pending_error is not None:
            raise self._pending_error
        generation = self._refresh_generation
        try:
            return invoke()
        except Exception as exc:
            # Classified for token refresh or failover.
            if is_quota_blocked_error(exc):
                raise SubscriptionQuotaBlockedError(
                    account_id=self._route.account_id,
                ) from exc
            if not is_token_expired_error(exc):
                raise

            with self._refresh_lock:
                if self._refresh_generation == generation:
                    try:
                        subscription_accounts.refresh_account_token(
                            self._route.credential_name or self._route.account_id,
                            provider=self._route.provider,
                        )
                        refreshed_route = subscription_accounts.resolve_subscription_route(
                            provider=self._route.provider,
                            account_id=self._route.account_id,
                            model=self._raw_model,
                            allow_deferred_error=False,
                        )
                    except SubscriptionReauthRequiredError as reauth_exc:
                        self._pending_error = reauth_exc
                        raise
                    except (SubscriptionAccountError, SubscriptionProxyError) as refresh_exc:
                        reauth_exc = SubscriptionReauthRequiredError(
                            f"订阅账号令牌刷新失败（{refresh_exc}），请重新授权登录或切换备用连接。",
                            account_id=self._route.account_id,
                        )
                        self._pending_error = reauth_exc
                        raise reauth_exc from refresh_exc
                    self._apply_route(refreshed_route)
                    clear_protocol_cache()
                    self._refresh_generation += 1

            try:
                return invoke()
            except Exception as retry_exc:
                # Map persistent auth/quota errors for failover.
                if is_token_expired_error(retry_exc):
                    reauth_exc = SubscriptionReauthRequiredError(
                        account_id=self._route.account_id,
                    )
                    self._pending_error = reauth_exc
                    raise reauth_exc from retry_exc
                if is_quota_blocked_error(retry_exc):
                    raise SubscriptionQuotaBlockedError(
                        account_id=self._route.account_id,
                    ) from retry_exc
                raise

    def _call_api(self, system: str, user_msg: str) -> str:
        return self._invoke_with_token_refresh(
            lambda: super(SubscriptionOpenAIEngine, self)._call_api(system, user_msg)
        )

    def _call_responses_api(self, system: str, user_msg: str) -> str:
        return self._invoke_with_token_refresh(
            lambda: super(SubscriptionOpenAIEngine, self)._call_responses_api(system, user_msg)
        )


def build_subscription_engine(
    settings: AppSettings,
    *,
    thinking: str = "auto",
    capability_error_cls: type[Exception] = ValueError,
) -> SubscriptionOpenAIEngine:
    """Validate the subscription target via ``core.subscription_gate`` and build an engine."""
    target = subscription_gate.resolve_subscription_target(
        settings=settings,
        check_role=True,
        fallback_provider=True,
        require_account=False,
        require_model=False,
    )
    if not target.ok:
        raise capability_error_cls(target.message)
    route = subscription_accounts.resolve_subscription_route(
        provider=target.provider,
        account_id=target.account_id,
        model=target.model,
        allow_deferred_error=True,
    )
    return SubscriptionOpenAIEngine(
        route=route,
        connection_id=target.connection_id,
        model_role=target.role,
        thinking=thinking,
    )


__all__ = [
    "SubscriptionOpenAIEngine",
    "build_subscription_engine",
]
