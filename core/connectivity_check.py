"""Lightweight connectivity checks for configured translation backends."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from loguru import logger

from config import (
    DASHSCOPE_OPENAI_BASE_URL,
    LM_STUDIO_BASE_URL,
    OLLAMA_BASE_URL,
    ZHIPU_OPENAI_BASE_URL,
    normalize_cloud_base_url,
)
from core import subscription_gate, system_proxy
from core.text_transport import request_text, TextTransportError, TOTAL_TIMEOUT
from core.user_facing_errors import QUOTA_EXHAUSTED_SENTENCE, humanize_error, is_quota_problem
from settings import AppSettings, get_cloud_provider_config, get_key

DEFAULT_TIMEOUT_SECONDS = TOTAL_TIMEOUT
TEST_SYSTEM_PROMPT = "你是连接测试助手。"
TEST_USER_PROMPT = "请只回复 OK，用于确认当前 API 配置可用。"
CLEANER_TEST_SYSTEM_PROMPT = (
    "你是模型连通性测试助手。严格只输出 JSON 数组，不要输出解释。"
    "数组中必须保留输入 id，并提供 suggested 字符串。"
)
CLEANER_TEST_USER_PROMPT = (
    '[{"id":"connectivity-probe","source":"Concrete","current":"Concrete"}]'
)

OPENAI_COMPATIBLE_PROVIDERS = {
    "openai",
    "custom_openai",
    "lanyi",
    "siliconflow",
    "deepseek",
    "xiaomi",
    "volcengine",
    "kimi",
    "minimax",
    "tencent",
    "qianfan",
}

@dataclass(frozen=True)
class ConnectivityResult:
    ok: bool
    status: str
    message: str
    provider: str = ""
    model: str = ""
    detail: str = ""


def _sanitize_error_message(exc: Exception, *, secret: str = "") -> str:
    message = str(exc).strip() or exc.__class__.__name__
    if secret:
        message = message.replace(secret, "***")
    if len(message) > 500:
        message = message[:497] + "..."
    return message


def _user_error(exc: Exception, *, secret: str = "") -> str:
    """连接测试失败时给设置页看的那一句话。

    设置页已经在胶囊上写了「测试失败」，这里不再重复；httpx 的英文原文
    （如 All connection attempts failed）换成能照着做的中文，认不出的原样给出。
    """
    # 中转站的额度用尽写在响应正文里，异常文字只有「401 Unauthorized」：连正文一起看。
    if is_quota_problem(exc):
        return QUOTA_EXHAUSTED_SENTENCE
    return humanize_error(_sanitize_error_message(exc, secret=secret))


def _normalize_base_url(base_url: str, *, default_url: str = "") -> str:
    normalized = str(base_url or "").strip().rstrip("/")
    if normalized:
        return normalized
    return default_url.rstrip("/")


def _append_url_path(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def _raise_for_status(response: httpx.Response) -> None:
    try:
        response.raise_for_status()
    except Exception as exc:
        body = str(getattr(response, "text", "") or "").strip()
        status_code = getattr(response, "status_code", "")
        if body:
            raise RuntimeError(f"HTTP {status_code}: {body[:300]}") from exc
        raise


def _extract_ollama_model_names(payload: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for item in payload.get("models") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        model = str(item.get("model") or "").strip()
        if name:
            names.add(name)
        if model:
            names.add(model)
    return names


def _check_ollama_model(
    model: str,
    *,
    base_url: str = OLLAMA_BASE_URL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> ConnectivityResult:
    model_name = str(model or "").strip()
    if not model_name:
        return ConnectivityResult(
            ok=False,
            status="missing_model",
            message="请先填写 Ollama 模型名称。",
            provider="ollama",
        )

    try:
        url = _append_url_path(base_url or OLLAMA_BASE_URL, "/api/tags")
        with system_proxy.http_client(
            timeout=timeout_seconds, trust_env=system_proxy.uses_proxy_settings(url)
        ) as client:
            response = client.get(url)
            _raise_for_status(response)
            payload = response.json()
    except Exception as exc:  # noqa: BLE001 - converted to UI-safe status.
        return ConnectivityResult(
            ok=False,
            status="unreachable",
            message=f"Ollama 服务不可用：{_user_error(exc)}",
            provider="ollama",
            model=model_name,
        )

    if not isinstance(payload, dict):
        return ConnectivityResult(
            ok=False,
            status="invalid_response",
            message="Ollama 返回格式异常。",
            provider="ollama",
            model=model_name,
        )

    installed_models = _extract_ollama_model_names(payload)
    if model_name not in installed_models:
        return ConnectivityResult(
            ok=False,
            status="model_missing",
            message=f"Ollama 服务可用，但未找到模型：{model_name}。",
            provider="ollama",
            model=model_name,
            detail="请先在终端运行 ollama pull 对应模型，或改选已安装模型。",
        )

    return ConnectivityResult(
        ok=True,
        status="ok",
        message=f"Ollama 服务可用，模型 {model_name} 已安装。",
        provider="ollama",
        model=model_name,
    )


def _check_openai_compatible(
    *,
    provider: str,
    api_key: str,
    model: str,
    base_url: str,
    timeout_seconds: float = TOTAL_TIMEOUT,
    require_api_key: bool = True,
    api_mode: str = "auto",
    connection_id: str = "",
) -> ConnectivityResult:
    if require_api_key and not api_key:
        return ConnectivityResult(
            ok=False,
            status="missing_api_key",
            message="请先填写 API 密钥。",
            provider=provider,
            model=model,
        )
    if not model:
        return ConnectivityResult(
            ok=False,
            status="missing_model",
            message="请先填写模型名称。",
            provider=provider,
        )

    normalized_base_url = normalize_cloud_base_url(provider, base_url)
    if not normalized_base_url:
        return ConnectivityResult(
            ok=False,
            status="missing_base_url",
            message="请先填写 Base URL。",
            provider=provider,
            model=model,
        )
    try:
        text, route = request_text(
            base_url=base_url or normalized_base_url, api_key=api_key, model=model,
            system=TEST_SYSTEM_PROMPT, user=TEST_USER_PROMPT,
            api_mode=api_mode, connection_id=connection_id,
            total_seconds=timeout_seconds,
        )
        if text.strip() != "OK":
            raise TextTransportError(
                "已连接，但模型未按要求回复「OK」，请确认模型名称是否正确。",
                kind="invalid_response",
            )
    except Exception as exc:  # noqa: BLE001 - converted to UI-safe status.
        return ConnectivityResult(
            ok=False,
            status=getattr(exc, "kind", "request_failed"),
            message=_user_error(exc, secret=api_key),
            provider=provider,
            model=model,
            detail=normalized_base_url,
        )

    return ConnectivityResult(
        ok=True,
        status="ok",
        message=f"连接可用，模型 {model} 有响应。",
        provider=provider,
        model=model,
        detail=f"{route.mode}: {route.url}",
    )


def _check_claude(
    *,
    api_key: str,
    model: str,
    base_url: str = "",
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> ConnectivityResult:
    if not api_key:
        return ConnectivityResult(
            ok=False,
            status="missing_api_key",
            message="请先填写 API 密钥。",
            provider="claude",
            model=model,
        )
    if not model:
        return ConnectivityResult(
            ok=False,
            status="missing_model",
            message="请先填写模型名称。",
            provider="claude",
        )

    normalized_base_url = normalize_cloud_base_url("claude", base_url)
    url = _append_url_path(normalized_base_url, "/messages")
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "max_tokens": 8,
        "system": TEST_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": TEST_USER_PROMPT}],
    }

    try:
        with system_proxy.http_client(
            timeout=timeout_seconds, trust_env=system_proxy.uses_proxy_settings(url)
        ) as client:
            response = client.post(url, headers=headers, json=payload)
            _raise_for_status(response)
    except Exception as exc:  # noqa: BLE001 - converted to UI-safe status.
        return ConnectivityResult(
            ok=False,
            status="request_failed",
            message=_user_error(exc, secret=api_key),
            provider="claude",
            model=model,
            detail=normalized_base_url,
        )

    return ConnectivityResult(
        ok=True,
        status="ok",
        message=f"连接可用，模型 {model} 有响应。",
        provider="claude",
        model=model,
        detail=normalized_base_url,
    )


def _check_zhipu(
    *,
    api_key: str,
    model: str,
    base_url: str = "",
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> ConnectivityResult:
    if not api_key:
        return ConnectivityResult(
            ok=False,
            status="missing_api_key",
            message="请先填写 API 密钥。",
            provider="zhipu",
            model=model,
        )
    if not model:
        return ConnectivityResult(
            ok=False,
            status="missing_model",
            message="请先填写模型名称。",
            provider="zhipu",
        )

    normalized_base_url = normalize_cloud_base_url("zhipu", base_url) or ZHIPU_OPENAI_BASE_URL
    url = _append_url_path(normalized_base_url, "/chat/completions")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": TEST_SYSTEM_PROMPT},
            {"role": "user", "content": TEST_USER_PROMPT},
        ],
    }

    try:
        with system_proxy.http_client(
            timeout=timeout_seconds, trust_env=system_proxy.uses_proxy_settings(url)
        ) as client:
            response = client.post(url, headers=headers, json=payload)
            _raise_for_status(response)
    except Exception as exc:  # noqa: BLE001 - converted to UI-safe status.
        return ConnectivityResult(
            ok=False,
            status="request_failed",
            message=_user_error(exc, secret=api_key),
            provider="zhipu",
            model=model,
            detail=normalized_base_url,
        )

    return ConnectivityResult(
        ok=True,
        status="ok",
        message=f"连接可用，模型 {model} 有响应。",
        provider="zhipu",
        model=model,
        detail=normalized_base_url,
    )


def _check_dashscope(
    *,
    api_key: str,
    model: str,
    base_url: str = "",
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    thinking: str = "auto",
) -> ConnectivityResult:
    if not api_key:
        return ConnectivityResult(
            ok=False,
            status="missing_api_key",
            message="请先填写 API 密钥。",
            provider="dashscope",
            model=model,
        )
    if not model:
        return ConnectivityResult(
            ok=False,
            status="missing_model",
            message="请先填写模型名称。",
            provider="dashscope",
        )

    normalized_base_url = normalize_cloud_base_url("dashscope", base_url) or DASHSCOPE_OPENAI_BASE_URL
    url = _append_url_path(normalized_base_url, "/chat/completions")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": TEST_SYSTEM_PROMPT},
            {"role": "user", "content": TEST_USER_PROMPT},
        ],
    }
    # 按连接的「深度思考」设置测，和翻译时发出去的请求一致；模型不接受这一项时，
    # 翻译会去掉它按模型默认重发（core.text_transport），这里同样处理。
    from engines.dashscope_engine import dashscope_thinking_params
    thinking_params = dashscope_thinking_params(thinking)

    try:
        with system_proxy.http_client(
            timeout=timeout_seconds, trust_env=system_proxy.uses_proxy_settings(url)
        ) as client:
            response = client.post(url, headers=headers, json={**payload, **thinking_params})
            if (
                thinking_params
                and response.status_code in {400, 422}
                and any(
                    token in str(response.text or "").casefold()
                    for token in ("enable_thinking", "thinking_budget")
                )
            ):
                response = client.post(url, headers=headers, json=payload)
            _raise_for_status(response)
    except Exception as exc:  # noqa: BLE001 - converted to UI-safe status.
        return ConnectivityResult(
            ok=False,
            status="request_failed",
            message=_user_error(exc, secret=api_key),
            provider="dashscope",
            model=model,
            detail=normalized_base_url,
        )

    return ConnectivityResult(
        ok=True,
        status="ok",
        message=f"连接可用，模型 {model} 有响应。",
        provider="dashscope",
        model=model,
        detail=normalized_base_url,
    )


def _check_local_openai_compatible(
    *,
    provider: str,
    model: str,
    base_url: str,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> ConnectivityResult:
    normalized_base_url = _normalize_base_url(
        base_url,
        default_url=LM_STUDIO_BASE_URL if provider == "lm_studio" else "",
    )
    if not normalized_base_url:
        return ConnectivityResult(
            ok=False,
            status="missing_base_url",
            message="请先填写本地模型服务 Base URL。",
            provider=provider,
            model=model,
        )
    return _check_openai_compatible(
        provider=provider,
        api_key="",
        model=model,
        base_url=normalized_base_url,
        timeout_seconds=timeout_seconds,
        require_api_key=False,
    )


def _check_subscription(
    *,
    provider: str,
    account_id: str,
    model: str,
    connection_id: str = "",
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> ConnectivityResult:
    from core import subscription_accounts
    from core.subscription_accounts import (
        SubscriptionAccountError,
        SubscriptionQuotaBlockedError,
        SubscriptionReauthRequiredError,
    )
    from core.subscription_proxy import (
        SubscriptionProxyError,
        SubscriptionProxyNotInstalledError,
    )

    clean_provider = str(provider or "").strip().lower()
    clean_account_id = str(account_id or "").strip()
    clean_model = str(model or "").strip()
    if not clean_account_id:
        return ConnectivityResult(
            ok=False,
            status="missing_subscription_account",
            message="请先登录并绑定订阅账号。",
            provider=clean_provider,
            model=clean_model,
        )
    if not clean_model:
        return ConnectivityResult(
            ok=False,
            status="missing_model",
            message="请先填写模型名称。",
            provider=clean_provider,
        )
    try:
        route = subscription_accounts.resolve_subscription_route(
            provider=clean_provider,
            account_id=clean_account_id,
            model=clean_model,
            allow_deferred_error=False,
        )
    except SubscriptionProxyNotInstalledError as exc:
        return ConnectivityResult(
            ok=False,
            status="component_not_installed",
            message=str(exc),
            provider=clean_provider,
            model=clean_model,
        )
    except SubscriptionReauthRequiredError as exc:
        return ConnectivityResult(
            ok=False,
            status="sign_in_required",
            message=str(exc),
            provider=clean_provider,
            model=clean_model,
        )
    except SubscriptionQuotaBlockedError as exc:
        return ConnectivityResult(
            ok=False,
            status="quota_blocked",
            message=str(exc),
            provider=clean_provider,
            model=clean_model,
        )
    except (SubscriptionAccountError, SubscriptionProxyError) as exc:
        return ConnectivityResult(
            ok=False,
            status="request_failed",
            message=str(exc),
            provider=clean_provider,
            model=clean_model,
        )

    probe = _check_openai_compatible(
        provider="custom_openai",
        api_key=route.api_key,
        model=route.routed_model,
        base_url=route.base_url,
        timeout_seconds=timeout_seconds,
        require_api_key=True,
        api_mode="auto",
        connection_id=connection_id,
    )
    if probe.ok:
        return ConnectivityResult(
            ok=True,
            status="ok",
            message=f"订阅账号连接可用，模型 {clean_model} 有响应。",
            provider=route.provider,
            model=clean_model,
            detail=f"subscription/{route.provider} ({route.prefix})",
        )
    return ConnectivityResult(
        ok=False,
        status=probe.status,
        message=probe.message,
        provider=route.provider,
        model=clean_model,
        detail=f"subscription/{route.provider}",
    )


def _check_connectivity(
    settings: AppSettings,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> ConnectivityResult:
    engine_settings = settings.engine

    if engine_settings.mode == "subscription":
        target = subscription_gate.resolve_subscription_target(
            settings=settings,
            check_role=False,
            fallback_provider=True,
            require_account=False,
            require_model=False,
        )
        if not target.ok:
            return ConnectivityResult(
                ok=False,
                status=target.status,
                message=target.message,
            )
        return _check_subscription(
            provider=target.provider,
            account_id=target.account_id,
            model=target.model,
            connection_id=target.connection_id,
            timeout_seconds=timeout_seconds,
        )

    if engine_settings.mode == "local":
        local_provider = str(engine_settings.local_provider or "ollama").strip()
        model = str(engine_settings.local_model or engine_settings.ollama_model or "").strip()
        if local_provider == "ollama":
            return _check_ollama_model(
                model,
                base_url=engine_settings.local_base_url or OLLAMA_BASE_URL,
                timeout_seconds=timeout_seconds,
            )
        if local_provider in {"lm_studio", "custom_local"}:
            return _check_local_openai_compatible(
                provider=local_provider,
                model=model,
                base_url=engine_settings.local_base_url,
                timeout_seconds=timeout_seconds,
            )
        return ConnectivityResult(
            ok=False,
            status="unsupported_provider",
            message=f"暂不支持该本地模型服务：{local_provider or '未设置'}。",
            provider=local_provider,
            model=model,
        )

    provider = str(engine_settings.cloud_provider or "").strip()
    provider_config = get_cloud_provider_config(engine_settings, provider)
    model = str(provider_config.cloud_model or "").strip()
    base_url = provider_config.cloud_base_url

    if provider in OPENAI_COMPATIBLE_PROVIDERS:
        return _check_openai_compatible(
            provider=provider,
            api_key=get_key(provider, base_url),
            model=model,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            api_mode=provider_config.api_mode,
            connection_id=engine_settings.connections[0].id if engine_settings.connections else "",
        )

    if provider == "claude":
        return _check_claude(
            api_key=get_key(provider, base_url),
            model=model,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
        )

    if provider == "zhipu":
        return _check_zhipu(
            api_key=get_key(provider, base_url),
            model=model,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
        )

    if provider == "dashscope":
        return _check_dashscope(
            api_key=get_key(provider, base_url),
            model=model,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            thinking=getattr(settings, "_runtime_thinking", "auto"),
        )

    return ConnectivityResult(
        ok=False,
        status="unsupported_provider",
        message=f"暂不支持该服务商的连接测试：{provider or '未设置'}。",
        provider=provider,
        model=model,
    )


def _check_cleaner_json_protocol(
    settings: AppSettings,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    connection_id: str = "",
) -> ConnectivityResult:
    """Verify that the cleaner model can return its required JSON contract.

    A generic ``OK`` text reply proves only transport.  TM cleaning also
    depends on a machine-readable item id and suggestion field, so its active
    user-initiated test sends one minimal synthetic item and validates that
    response shape before reporting success.
    """
    del timeout_seconds  # Engine adapters own their request timeout settings.
    from core.api_config_check import check_translation_api_config
    from core.engine_dispatcher import build_engine
    from core.model_roles import ROLE_CLEANER, resolve_effective_model_config, settings_for_text_role
    from engines.base_engine import strip_markdown_json

    config = resolve_effective_model_config(settings, ROLE_CLEANER, connection_id=connection_id)
    cleaner_settings = settings_for_text_role(settings, ROLE_CLEANER, connection_id=connection_id)
    preflight = check_translation_api_config(cleaner_settings)
    if not preflight.ok:
        return ConnectivityResult(
            ok=False,
            status=preflight.status,
            message=preflight.message,
            provider=config.provider,
            model=config.model,
            detail=preflight.detail,
        )
    cleaner_detail = (
        f"subscription/{config.sub_provider or config.provider}"
        if config.mode == "subscription"
        else normalize_cloud_base_url(config.provider, config.base_url)
    )
    try:
        raw = build_engine(cleaner_settings).chat(
            CLEANER_TEST_SYSTEM_PROMPT,
            CLEANER_TEST_USER_PROMPT,
        )
        payload = json.loads(strip_markdown_json(str(raw or "")))
        if (
            not isinstance(payload, list)
            or len(payload) != 1
            or not isinstance(payload[0], dict)
            or str(payload[0].get("id") or "") != "connectivity-probe"
            or not isinstance(payload[0].get("suggested"), str)
        ):
            raise ValueError("已连接，但模型的回复格式不正确，无法用于清洗记忆库，请更换其他模型。")
    except Exception as exc:  # noqa: BLE001 - converted to UI-safe result.
        return ConnectivityResult(
            ok=False,
            status="invalid_cleaner_protocol",
            message=_user_error(exc, secret=config.api_key),
            provider=config.provider,
            model=config.model,
            detail=cleaner_detail,
        )
    return ConnectivityResult(
        ok=True,
        status="ok",
        message="连接测试通过。",
        provider=config.provider,
        model=config.model,
        detail=cleaner_detail,
    )


def check_connectivity(
    settings: AppSettings,
    *,
    role: str = "translation",
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    connection_id: str = "",
) -> ConnectivityResult:
    """Run a text-role test and persist it on that role's owning settings.

    ``cleaner`` shares the text transport surface but has an additional JSON
    contract.  Its effective engine configuration is constructed from a
    temporary copy, while the availability result is deliberately written back
    to the original cleaner role instead of the copied translation engine.
    """
    from core.model_roles import (
        ROLE_CLEANER,
        ROLE_TRANSLATION,
        connection_key_overrides,
        model_config_signature,
        record_model_role_availability,
        resolve_effective_model_config,
        settings_for_text_role,
    )
    from settings import current_key_overrides, provider_key_overrides

    normalized_role = str(role or ROLE_TRANSLATION).strip()
    if normalized_role not in {ROLE_TRANSLATION, ROLE_CLEANER}:
        raise ValueError("连接测试只支持文本翻译模型或统一与复核模型。")
    config = resolve_effective_model_config(
        settings,
        normalized_role,
        connection_id=connection_id,
    )
    # 拨号前把**这条连接自己的**密钥钉在 get_key 会查的作用域上。底下的探测和引擎只
    # 认 provider + Base URL，看不见 conn::<id> 作用域：不钉的话，同一家两个账号会拿
    # 主用连接的 Key 去测第二条（测通了也毫无意义），换一家网关则直接报「缺少 API Key」。
    key_overrides = dict(current_key_overrides() or {})
    key_overrides.update(connection_key_overrides(config))
    with provider_key_overrides(key_overrides):
        result = (
            _check_cleaner_json_protocol(
                settings,
                timeout_seconds=timeout_seconds,
                connection_id=connection_id,
            )
            if normalized_role == ROLE_CLEANER
            else _check_connectivity(
                # Test the effective (follow-resolved) configuration — the raw
                # engine fields describe this role's idle own pool, while the
                # availability signature below is recorded for the resolved one.
                # ``connection_id`` picks the pool entry the panel has selected;
                # without it the test dialled the primary no matter which entry
                # the user was looking at.
                settings_for_text_role(
                    settings,
                    ROLE_TRANSLATION,
                    connection_id=connection_id,
                ),
                timeout_seconds=timeout_seconds,
            )
        )
    try:
        record_model_role_availability(
            settings,
            normalized_role,
            ok=result.ok,
            message=result.message,
            signature=model_config_signature(config),
            checked_at=datetime.now().isoformat(timespec="seconds"),
            connection_id=connection_id,
        )
    except Exception as exc:
        # A connectivity result is still useful even if status bookkeeping
        # cannot be updated for malformed settings.
        logger.debug(f"记录模型角色可用性失败，已忽略：{exc!r}")
        pass
    return result
