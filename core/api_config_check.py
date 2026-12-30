"""Preflight checks for translation backend configuration.

These checks only verify that required local configuration is present. They do
not send network requests or prove the API is reachable.
"""

from __future__ import annotations

from dataclasses import dataclass

from config import CLOUD_ENGINES, LM_STUDIO_BASE_URL, OLLAMA_BASE_URL, normalize_cloud_base_url
from core import subscription_gate
from settings import AppSettings, get_cloud_provider_config, get_connection_scoped_key, get_key


@dataclass(frozen=True)
class ApiConfigCheckResult:
    ok: bool
    message: str = ""
    status: str = "ok"
    detail: str = ""


def check_translation_api_config(settings: AppSettings) -> ApiConfigCheckResult:
    """Return whether the selected translation backend has required config."""
    engine = settings.engine
    if engine.mode == "subscription":
        target = subscription_gate.resolve_subscription_target(
            settings=settings,
            check_role=True,
            fallback_provider=False,
            require_account=True,
            require_model=True,
            missing_model_message="请先填写订阅账号要使用的模型名称。",
        )
        if not target.ok:
            return ApiConfigCheckResult(
                ok=False,
                status=target.status,
                message=target.message,
            )
        return ApiConfigCheckResult(ok=True)

    if engine.mode == "local":
        provider = str(engine.local_provider or "ollama").strip()
        model = str(engine.local_model or engine.ollama_model or "").strip()
        base_url = str(engine.local_base_url or "").strip()
        if not model:
            return ApiConfigCheckResult(
                ok=False,
                status="missing_local_model",
                message="请先填写本地模型名称。",
            )
        if provider == "ollama" and not base_url:
            engine.local_base_url = OLLAMA_BASE_URL
        elif provider == "lm_studio" and not base_url:
            engine.local_base_url = LM_STUDIO_BASE_URL
        elif provider == "custom_local" and not base_url:
            return ApiConfigCheckResult(
                ok=False,
                status="missing_local_base_url",
                message="请先填写本地模型 Base URL。",
            )
        return ApiConfigCheckResult(ok=True)

    provider = str(engine.cloud_provider or "").strip()
    provider_config = get_cloud_provider_config(engine, provider)
    provider_label = _provider_label(provider)
    if not str(provider_config.cloud_model or "").strip():
        return ApiConfigCheckResult(
            ok=False,
            status="missing_model",
            message=f"{provider_label} 尚未填写模型名称。",
        )

    base_url = normalize_cloud_base_url(provider, provider_config.cloud_base_url)
    if provider in {"custom_openai"} and not base_url:
        return ApiConfigCheckResult(
            ok=False,
            status="missing_base_url",
            message=f"{provider_label} 尚未填写 Base URL。",
        )

    connections = getattr(engine, "connections", None) or []
    shared_key = "" if connections and connections[0].own_key_only else get_key(provider, base_url)
    if not _primary_connection_key(settings) and not str(shared_key or "").strip():
        return ApiConfigCheckResult(
            ok=False,
            status="missing_api_key",
            message=f"{provider_label} 尚未填写 API 密钥。",
        )

    return ApiConfigCheckResult(ok=True)


def _primary_connection_key(settings: AppSettings) -> str:
    """The key the task will actually dial with, when the primary owns one.

    Keys saved through a connection row live under ``conn::<id>``; only the
    panel's legacy write-through also copies the primary's key to the
    provider/Base URL scope.  A connection added later and then promoted to
    primary (reorder, or deleting the old primary) therefore has no provider
    scope key, yet the runners resolve ``conn::<id>`` first and run fine — so
    checking only the provider scope blocked a start the task would survive.
    """
    connections = list(getattr(settings.engine, "connections", None) or [])
    if not connections:
        return ""
    return str(get_connection_scoped_key(connections[0].id, connections[0].provider) or "").strip()


def _provider_label(provider: str) -> str:
    for label, value in CLOUD_ENGINES.items():
        if value == provider:
            return label
    return provider or "当前云端 API"
