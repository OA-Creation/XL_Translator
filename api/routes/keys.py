"""Provider API keys stored in keys.json."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from loguru import logger

from core import key_undo
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_LIGHT_REVIEW,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    list_role_connections,
    model_config_signature,
    reset_model_role_availability,
    reset_role_connection_availability,
    resolve_effective_model_config,
)
from settings import (
    AppSettings,
    KeyChanges,
    get_connection_scoped_key,
    is_kept_key_scope,
    get_key,
    load_keys,
    load_settings,
    parse_api_key_scope,
    refuse_unread_settings,
    restore_keys,
    save_key,
    save_settings,
)
from api.schemas import (
    ApiKeyPayload,
    KeyUndoPayload,
)
from api.routes._model_helpers import (
    _effective_role_signatures,
)


def register(app: FastAPI) -> None:
    """Register the keys routes on ``app``."""

    @app.get("/api/keys")
    def list_keys() -> dict[str, list[dict[str, str | bool]]]:
        scopes = []
        for scope, value in sorted(load_keys().items()):
            if is_kept_key_scope(scope):
                continue
            provider, base_url = parse_api_key_scope(scope)
            scopes.append(
                {
                    "scope": scope,
                    "provider": provider,
                    "base_url": base_url,
                    "has_key": bool(str(value or "").strip()),
                }
            )
        return {"keys": scopes}

    @app.put("/api/keys/{provider}")
    def put_key(provider: str, payload: ApiKeyPayload) -> dict[str, Any]:
        if not provider.strip():
            raise HTTPException(422, "请先选择服务商。")
        # 「自定义配置」没填地址时，不知道密钥是哪家的：存成共用的，会被每一条自定义连接借去发给别家。
        # 连接自己那份已经存了，这里不再另存。
        homeless = bool(
            provider.strip() == "custom_openai" and payload.api_key.strip() and not payload.base_url.strip()
        )
        changes = {} if homeless else _change_keys(lambda: _save(provider, payload.api_key, payload.base_url))
        return {
            "provider": provider,
            "base_url": payload.base_url,
            "has_key": bool(payload.api_key.strip()) and not homeless,
            "key_undo": key_undo.offer(changes, extend=payload.undo_token),
        }

    @app.delete("/api/keys/{provider}", status_code=204)
    def remove_key(provider: str, base_url: str = "") -> Response:
        _change_keys(lambda: _save(provider, "", base_url))
        return Response(status_code=204)

    @app.post("/api/keys/undo", status_code=204)
    def undo_key(payload: KeyUndoPayload) -> Response:
        """把刚保存的密钥换回保存前的那把。旧密钥只在内存里留几秒，不经过界面。"""
        try:
            key_undo.undo(payload.token, lambda changes: _change_keys(lambda: restore_keys(changes)))
        except key_undo.KeyUndoError as exc:
            raise HTTPException(410, str(exc)) from exc
        return Response(status_code=204)


def _save(provider: str, api_key: str, base_url: str) -> KeyChanges:
    changes: KeyChanges = {}
    save_key(provider, api_key, base_url, changes=changes)
    return changes


def _change_keys(change: Callable[[], KeyChanges]) -> KeyChanges:
    """改密钥，并把用到它的连接打回「未测试」。设置存不进时密钥也放回去，不留一半。"""
    settings = load_settings()
    refuse_unread_settings(settings)  # 先查，免得密钥改了、后面存设置才报错
    before_signatures = _effective_role_signatures(settings)
    before_credentials = _connection_credentials(settings)
    changes = change()
    if not changes:
        return changes
    message = "API 密钥已变化，请重新测试这条连接。"
    _reset_roles_with_changed_effective_signature(settings, before_signatures, message=message)
    _reset_connections_with_changed_credential(settings, before_credentials, message=message)
    try:
        save_settings(settings)
    except Exception:
        restore_keys(changes)
        raise
    return changes


def _connection_credentials(settings: AppSettings) -> dict[tuple[str, str], str]:
    """按 (角色, 连接 id) 记下每条连接**实际会用到**的密钥。

    角色级签名只覆盖四条主用连接，非主用连接靠 provider + Base URL 作用域回落取
    密钥（``core/model_roles.py::_connection_api_key``）。轮换那个作用域下的密钥
    时，它们的「测试通过」不属于任何角色签名，于是原样留着——面板上仍是绿点，可
    那把测出绿点的密钥已经不存在了。
    """
    snapshot: dict[tuple[str, str], str] = {}
    for role in (ROLE_TRANSLATION, ROLE_CLEANER, ROLE_IMAGE, ROLE_LIGHT_REVIEW, ROLE_PDF_REVIEW):
        try:
            connections = list_role_connections(settings, role)
        except Exception as exc:
            logger.debug(f"读取连接列表以记录当前密钥失败，已忽略：{exc!r}")
            continue
        for connection in connections:
            snapshot[(role, connection.id)] = get_connection_scoped_key(
                connection.id, connection.provider
            ) or get_key(connection.provider, connection.base_url)
    return snapshot


def _reset_connections_with_changed_credential(
    settings: AppSettings,
    before: dict[tuple[str, str], str],
    *,
    message: str,
) -> None:
    """Invalidate pool entries whose resolved key is no longer the tested one."""
    for (role, connection_id), previous in before.items():
        try:
            connections = list_role_connections(settings, role)
        except Exception as exc:
            logger.debug(f"读取连接列表以重置旧密钥的测试状态失败，已忽略：{exc!r}")
            continue
        for connection in connections:
            if connection.id != connection_id:
                continue
            current = get_connection_scoped_key(connection.id, connection.provider) or get_key(
                connection.provider, connection.base_url
            )
            if current != previous:
                reset_role_connection_availability(
                    settings, role, connection_id, message=message
                )


def _reset_roles_with_changed_effective_signature(
    settings: AppSettings,
    before_signatures: dict[str, str],
    *,
    message: str,
) -> None:
    """Invalidate only role tests whose effective connection identity changed."""
    for role in (ROLE_TRANSLATION, ROLE_CLEANER, ROLE_IMAGE, ROLE_LIGHT_REVIEW, ROLE_PDF_REVIEW):
        try:
            after_signature = model_config_signature(
                resolve_effective_model_config(settings, role, check_capability=False)
            )
        except Exception:
            after_signature = ""
        if before_signatures.get(role) != after_signature:
            reset_model_role_availability(settings, role, message=message)
