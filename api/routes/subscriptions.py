"""OAuth subscription sign-in, account status, prefix binding, and model catalog routes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException

from api.routes._shared import _json_safe
from api.schemas import (
    SubscriptionAccountActionPayload,
    SubscriptionOAuthCallbackPayload,
    SubscriptionOAuthStartPayload,
    SubscriptionPrefixBindPayload,
)
from config import (
    SUBSCRIPTION_CONCURRENCY_DEFAULT,
    SUBSCRIPTION_CONCURRENCY_MAX,
    SUBSCRIPTION_CONCURRENCY_MIN,
    SUBSCRIPTION_CONCURRENCY_WARN_THRESHOLD,
)
from core import internal_switches, subscription_accounts, subscription_proxy
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_TRANSLATION,
    list_role_connections,
    reset_role_connection_availability,
)
from core.subscription_accounts import (
    SubscriptionAccountError,
    SubscriptionAccountNotFoundError,
    SubscriptionProviderError,
    SubscriptionQuotaBlockedError,
    SubscriptionReauthRequiredError,
    list_subscription_providers,
)
from core.subscription_proxy import (
    SubscriptionProxyError,
    SubscriptionProxyNotInstalledError,
)
from settings import (
    AppSettings,
    SubscriptionRiskAck,
    load_settings,
    update_settings_atomically,
)


def _risk_ack_payload(settings: AppSettings) -> dict[str, Any]:
    ack = settings.subscription_risk_ack
    return {
        "acknowledged": bool(ack.acknowledged),
        "version": int(ack.version),
        "acknowledged_at": str(ack.acknowledged_at or ""),
    }


def _http_exception_for_subscription_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SubscriptionProxyNotInstalledError):
        return HTTPException(409, str(exc))
    if isinstance(exc, SubscriptionProviderError):
        return HTTPException(422, str(exc))
    if isinstance(exc, SubscriptionAccountNotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, SubscriptionReauthRequiredError):
        return HTTPException(401, str(exc))
    if isinstance(exc, SubscriptionQuotaBlockedError):
        return HTTPException(429, str(exc))
    if isinstance(exc, SubscriptionAccountError):
        status = exc.status_code if 400 <= exc.status_code < 600 else 502
        return HTTPException(status, str(exc))
    if isinstance(exc, SubscriptionProxyError):
        return HTTPException(502, str(exc))
    return HTTPException(500, str(exc))


def _unbind_signed_out_account(identifiers: set[str]) -> int:
    """Clear dangling ``sub_account_id`` references on local connections after sign-out."""
    targets = {item.strip() for item in identifiers if item and item.strip()}
    if not targets:
        return 0
    unbound_count = 0

    def _mutate(current: AppSettings) -> bool:
        nonlocal unbound_count
        changed = False
        for role in (ROLE_TRANSLATION, ROLE_CLEANER):
            for connection in list_role_connections(current, role):
                if connection.connection_mode != "subscription":
                    continue
                if connection.sub_account_id not in targets:
                    continue
                connection.sub_account_id = ""
                connection.sub_account_label = ""
                reset_role_connection_availability(
                    current,
                    role,
                    connection.id,
                    message="订阅账号已退出登录，请重新授权登录。",
                )
                unbound_count += 1
                changed = True
        return changed

    update_settings_atomically(_mutate)
    return unbound_count


def register(app: FastAPI) -> None:
    """Register OAuth subscription account management routes on ``app``.

    While the ``subscription_accounts_enabled`` switch is off nothing is registered, so every
    ``/api/subscriptions/*`` path answers 404.
    """
    if not internal_switches.subscription_accounts_enabled():
        return

    @app.get("/api/subscriptions/providers")
    def get_subscription_providers() -> dict[str, Any]:
        settings = load_settings()
        return {
            "providers": list_subscription_providers(),
            "concurrency": {
                "default": SUBSCRIPTION_CONCURRENCY_DEFAULT,
                "min": SUBSCRIPTION_CONCURRENCY_MIN,
                "max": SUBSCRIPTION_CONCURRENCY_MAX,
                "warn_above": SUBSCRIPTION_CONCURRENCY_WARN_THRESHOLD,
            },
            "risk_ack": _risk_ack_payload(settings),
        }

    @app.get("/api/subscriptions/risk-ack")
    def get_subscription_risk_ack() -> dict[str, Any]:
        return _risk_ack_payload(load_settings())

    @app.post("/api/subscriptions/risk-ack")
    def acknowledge_subscription_risk() -> dict[str, Any]:
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def _record(current: AppSettings) -> bool:
            current.subscription_risk_ack = SubscriptionRiskAck(
                version=1,
                acknowledged_at=timestamp,
            )
            return True

        update_settings_atomically(_record)
        return _risk_ack_payload(load_settings())

    @app.get("/api/subscriptions/accounts")
    def list_subscription_accounts(
        provider: str = "",
        ensure_started: bool = False,
    ) -> dict[str, Any]:
        try:
            accounts = subscription_accounts.list_accounts(
                provider=provider,
                ensure_started=ensure_started,
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        settings = load_settings()
        return {
            "accounts": [account.to_dict() for account in accounts],
            "proxy": subscription_proxy.proxy_status(),
            "risk_ack": _risk_ack_payload(settings),
        }

    @app.get("/api/subscriptions/accounts/{account_id}/status")
    def get_subscription_account_status(
        account_id: str,
        provider: str = "",
        ensure_started: bool = True,
    ) -> dict[str, Any]:
        try:
            account = subscription_accounts.get_account_status(
                account_id,
                provider=provider,
                ensure_started=ensure_started,
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        if account is None:
            raise HTTPException(404, "找不到指定的订阅账号。")
        return {
            "account": account.to_dict(),
            "usage": {
                "success": account.success_count,
                "failed": account.failed_count,
                "requests_total": account.success_count + account.failed_count,
            },
            "proxy": subscription_proxy.proxy_status(),
        }

    @app.post("/api/subscriptions/oauth/start")
    def start_subscription_oauth(payload: SubscriptionOAuthStartPayload) -> dict[str, Any]:
        try:
            started = subscription_accounts.start_oauth_login(
                payload.provider,
                target_account_id=payload.target_account_id,
                is_webui=payload.is_webui,
                verify=payload.verify,
                verify_model=payload.verify_model,
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        return started.to_dict()

    @app.post("/api/subscriptions/oauth/callback")
    def submit_subscription_oauth_callback(
        payload: SubscriptionOAuthCallbackPayload,
    ) -> dict[str, Any]:
        try:
            return subscription_accounts.submit_oauth_callback(
                provider=payload.provider,
                state=payload.state,
                code=payload.code,
                redirect_url=payload.redirect_url,
                error=payload.error,
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc

    @app.get("/api/subscriptions/oauth/status")
    def poll_subscription_oauth_status(
        state: str,
        bind_prefix: bool = True,
        fetch_models: bool = True,
    ) -> dict[str, Any]:
        try:
            polled = subscription_accounts.poll_oauth_status(
                state,
                bind_prefix=bind_prefix,
                fetch_models=fetch_models,
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        return polled.to_dict()

    @app.delete("/api/subscriptions/oauth/session")
    def cancel_subscription_oauth_session(state: str) -> dict[str, Any]:
        try:
            cancelled = subscription_accounts.cancel_oauth_login(state)
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        return {"ok": True, "cancelled": cancelled}

    @app.post("/api/subscriptions/accounts/{account_id}/prefix")
    def bind_subscription_account_prefix(
        account_id: str,
        payload: SubscriptionPrefixBindPayload | None = None,
    ) -> dict[str, Any]:
        try:
            account = subscription_accounts.bind_account_prefix(
                account_id,
                prefix=payload.prefix if payload is not None else "",
                provider=payload.provider if payload is not None else "",
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        return {"ok": True, "account": account.to_dict()}

    @app.post("/api/subscriptions/accounts/{account_id}/refresh")
    def refresh_subscription_account(
        account_id: str,
        payload: SubscriptionAccountActionPayload | None = None,
    ) -> dict[str, Any]:
        try:
            account = subscription_accounts.refresh_account_token(
                account_id,
                provider=payload.provider if payload is not None else "",
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        return {"ok": True, "account": account.to_dict()}

    @app.get("/api/subscriptions/accounts/{account_id}/models")
    def get_subscription_account_models(
        account_id: str,
        provider: str = "",
        refresh: bool = False,
    ) -> dict[str, Any]:
        try:
            result = subscription_accounts.fetch_account_models(
                account_id,
                provider=provider,
                refresh=refresh,
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        return _json_safe(result)

    @app.post("/api/subscriptions/accounts/{account_id}/models")
    def fetch_subscription_account_models(
        account_id: str,
        payload: SubscriptionAccountActionPayload | None = None,
    ) -> dict[str, Any]:
        try:
            result = subscription_accounts.fetch_account_models(
                account_id,
                provider=payload.provider if payload is not None else "",
                refresh=bool(payload.refresh) if payload is not None else False,
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        return _json_safe(result)

    @app.delete("/api/subscriptions/accounts/{account_id}")
    def sign_out_subscription_account(
        account_id: str,
        provider: str = "",
        unbind_connections: bool = True,
    ) -> dict[str, Any]:
        try:
            outcome = subscription_accounts.sign_out_account(
                account_id,
                provider=provider,
            )
        except Exception as exc:
            raise _http_exception_for_subscription_error(exc) from exc
        unbound = 0
        if unbind_connections:
            unbound = _unbind_signed_out_account(
                {
                    account_id,
                    str(outcome.get("account_id") or ""),
                    str(outcome.get("auth_id") or ""),
                }
            )
        return {
            **outcome,
            "unbound_connections": unbound,
        }


__all__ = ["register"]
