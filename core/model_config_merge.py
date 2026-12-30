"""把配置文件里的连接加进本机设置（maple 2026-12-30 定的规则）。

- 本机自己的连接全部保留，名称、地址、模型、密钥都不变；文件里的新连接排在它们前面。
- 需要密钥、文件里又没写的新连接，和还没登录账号的订阅连接排到最后：填好或登录之前用不了，
  不能顶掉本机能用的那条。
- 服务商、地址、模型、密钥都相同的不重复添加，保留本机那条和它的名称。文件里没写密钥时
  只比前三项：本机已有的那条就是它。
- 文件里没写密钥的新连接等用户自己填，不借用本机存着的密钥（``ModelConnection.own_key_only``）。
- 文件里空着的用途不改。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from loguru import logger

from config import normalize_cloud_base_url
from core.model_roles import (
    MODEL_ROLES,
    ROLE_LIGHT_REVIEW,
    ROLE_TRANSLATION,
    SOURCE_INDEPENDENT,
    EffectiveModelConfig,
    _apply_primary_to_legacy_fields,
    list_role_connections,
    normalize_source_role,
    resolve_effective_model_config,
    role_pool_owner,
)
from settings import (
    API_KEY_SCOPE_SEPARATOR,
    AppSettings,
    ModelConnection,
    api_key_scope,
    configured_cloud_base_url,
    connection_key_scope,
    get_connection_scoped_key,
    get_key,
    key_scope_reaches,
    load_keys,
    provider_key_overrides,
)


@dataclass
class MergeResult:
    """这次加了什么，以及要一起写盘的密钥。"""

    # 用途 → 新加的连接 id，按文件里的顺序。
    added: dict[str, list[str]] = field(default_factory=dict)
    # 连接 id → 密钥。
    connection_keys: dict[str, str] = field(default_factory=dict)

    @property
    def added_count(self) -> int:
        return sum(map(len, self.added.values()))


def _resolve(settings: AppSettings, role: str, connection: ModelConnection) -> EffectiveModelConfig | None:
    try:
        return resolve_effective_model_config(
            settings, role, connection_id=connection.id, check_capability=False
        )
    except Exception as exc:  # noqa: BLE001 - 解析不了的连接不参与比较
        logger.debug(f"[导入配置] {role} 的一条连接解析不了：{type(exc).__name__}")
        return None


def _target(config: EffectiveModelConfig) -> tuple[str, str, str, str]:
    """连到哪里、用哪个模型；密钥另外比。"""
    base_url = str(config.base_url or "").strip()
    if config.mode == "cloud":
        base_url = normalize_cloud_base_url(config.provider, base_url)
    return config.mode, str(config.provider or "").strip(), base_url.rstrip("/"), str(config.model or "").strip()


def _follow_source(role: str, connection: ModelConnection) -> str:
    if connection.connection_mode != "follow":
        return ""
    source = normalize_source_role(role, connection.source_role)
    return "" if source == SOURCE_INDEPENDENT else source


def _own_model(connection: ModelConnection) -> str:
    return str(connection.follow_model or connection.model or "").strip()


def _is_blank(settings: AppSettings, role: str, connection: ModelConnection) -> bool:
    """这条连接什么也没配过（新装时的样子）。"""
    config = _resolve(settings, role, connection)
    if config is None:
        return False
    source = _follow_source(role, connection)
    if source:
        if _is_blank(settings, source, list_role_connections(settings, source)[0]):
            return True
        return role != ROLE_LIGHT_REVIEW and not config.model
    if config.model or config.mode != "cloud":
        return False
    return str(config.base_url or "").rstrip("/") in {
        "", configured_cloud_base_url(config.provider, "").rstrip("/")
    }


def _is_untouched(settings: AppSettings, role: str, connection: ModelConnection, saved_scopes: set[str]) -> bool:
    """新装时自带、没人动过的那条：加进新连接后不用留着。起过名、存过密钥的都留。"""
    scope = connection_key_scope(connection.id)
    factory = list_role_connections(AppSettings(), role)[0]
    return (
        not connection.label
        and connection.cloud_provider in {"", factory.cloud_provider}
        and connection.local_base_url in {"", factory.local_base_url}
        and not connection.sub_account_id
        and not any((
            connection.cloud_model, connection.cloud_base_url, connection.local_model,
            connection.sub_model, _own_model(connection),
        ))
        and not any(
            saved == scope or saved.startswith(f"{scope}{API_KEY_SCOPE_SEPARATOR}") for saved in saved_scopes
        )
        and _is_blank(settings, role, connection)
    )


def _pin(connection: ModelConnection, wanted: EffectiveModelConfig) -> None:
    """把跟随的连接改成独立连接，地址和模型写成它原来实际用的。"""
    connection.connection_mode = wanted.mode
    connection.source_role = SOURCE_INDEPENDENT
    connection.provider = wanted.provider
    connection.model = wanted.model
    connection.base_url = wanted.base_url
    connection.api_mode = wanted.api_mode
    connection.thinking = wanted.thinking
    connection.follow_model = ""
    if str(connection.label or "").startswith("跟随"):
        connection.label = ""
    if wanted.mode == "cloud":
        connection.cloud_provider = wanted.provider
        connection.cloud_model = wanted.model
        connection.cloud_base_url = wanted.base_url
        connection.cloud_api_mode = wanted.api_mode
    elif wanted.mode == "local":
        connection.local_provider = wanted.provider
        connection.local_model = wanted.model
        connection.local_base_url = wanted.base_url
    else:
        connection.sub_provider = wanted.sub_provider
        connection.sub_model = wanted.model
        connection.sub_account_id = wanted.sub_account_id
        connection.sub_account_label = wanted.sub_account_label
        connection.sub_max_concurrency = wanted.sub_max_concurrency
    connection.availability_status = "unknown"
    connection.availability_message = "当前配置尚未测试。"
    connection.availability_signature = ""
    connection.availability_checked_at = ""


def _keep_own_key(
    connection: ModelConnection, before: EffectiveModelConfig, former_provider: str, keys: dict[str, str],
) -> None:
    """本机的跟随连接改成独立后，用的仍是来源那把密钥；它自己以前填的挪到一边，不发到新地址。"""
    if not before.api_key:
        connection.own_key_only = connection.own_key_only or before.key_withheld
    reachable = get_connection_scoped_key(connection.id, before.provider)
    # 换了服务商时，保存设置会把它名下那把挪到原服务商名下：即使是同一把也要重新写一次。
    moves_away = former_provider != before.provider and connection_key_scope(connection.id) in load_keys()
    if reachable == before.api_key and not moves_away:
        return
    if not reachable and not connection.own_key_only and get_key(before.provider, before.base_url) == before.api_key:
        return  # 按地址本来就取得到
    saved = load_keys()
    kept_scope = f"{connection.id}{API_KEY_SCOPE_SEPARATOR}{before.provider}"
    kept = saved.get(connection_key_scope(kept_scope), "")
    previous = saved.get(connection_key_scope(connection.id), "")
    # 清空一个位置会连它下面留着的一起清掉，所以先清空，再写要留的。
    if before.api_key or previous:
        keys[connection.id] = before.api_key
    if not before.api_key:
        prefix = connection_key_scope(connection.id) + API_KEY_SCOPE_SEPARATOR
        for scope, value in saved.items():
            if scope.startswith(prefix):
                keys[f"{connection.id}{API_KEY_SCOPE_SEPARATOR}{scope.removeprefix(prefix)}"] = value
    if kept:
        keys[kept_scope] = ""
    if previous and former_provider != before.provider:
        # 换回原来的服务商时还找得到。
        keys[f"{connection.id}{API_KEY_SCOPE_SEPARATOR}{former_provider}"] = previous
        previous = ""
    if former := previous or kept:
        # 同一个服务商、不同的地址：留着，但不能再按服务商取到。
        keys[f"{kept_scope}{API_KEY_SCOPE_SEPARATOR}former"] = former


def _overrides(keys: dict[str, str]) -> dict[str, str]:
    return {connection_key_scope(connection_id): key for connection_id, key in keys.items()}


def merge_imported_connections(
    settings: AppSettings, incoming: AppSettings, file_keys: dict[str, str], roles: set[str]
) -> MergeResult:
    """把 ``incoming``（只由文件得来的一份设置）的连接加进 ``settings``，就地改。

    ``file_keys``：``incoming`` 里的连接 id → 文件写给它的密钥。``roles``：文件里写到的用途。
    """
    result = MergeResult()
    saved_scopes = set(load_keys())
    # 跟随的连接原来实际用的地址、模型和密钥。来源的主用连接一换，它们会跟着变，下面要对回来。
    wanted: dict[tuple[str, str], EffectiveModelConfig] = {}
    fresh: dict[str, list[ModelConnection]] = {}
    not_ready: set[str] = set()  # 还不能用的新连接（含跟随到它们的）：云端的没有密钥，订阅的没有账号
    kept: dict[str, list[ModelConnection]] = {}

    for role in MODEL_ROLES:
        own_targets: set[tuple[str, ...]] = set()
        own_exact: set[tuple[tuple[str, ...], str]] = set()
        kept[role] = []
        for connection in list_role_connections(settings, role):
            if _is_untouched(settings, role, connection, saved_scopes):
                continue
            kept[role].append(connection)
            config = _resolve(settings, role, connection)
            if config is None:
                continue
            own_targets.add(_target(config))
            own_exact.add((_target(config), config.api_key))
            # 轻度复核没填自己的模型名时，就是要一直跟着来源走。
            if _follow_source(role, connection) and (role != ROLE_LIGHT_REVIEW or _own_model(connection)):
                wanted[role, connection.id] = config

        fresh[role] = []
        if role not in roles:
            continue
        with provider_key_overrides(_overrides(file_keys)):
            for connection in list_role_connections(incoming, role):
                config = _resolve(incoming, role, connection)
                # 没有模型名的用不了，排到最前面还会顶掉能用的那条：当作文件里空着。
                if config is None or not config.model or _is_blank(incoming, role, connection):
                    continue
                if role == ROLE_LIGHT_REVIEW and _follow_source(role, connection) and not _own_model(connection):
                    continue  # 「跟随文本翻译」是没单独设置，不动本机的
                target = _target(config)
                known = (target, config.api_key) in own_exact if config.api_key else target in own_targets
                if known:
                    continue
                fresh[role].append(connection.model_copy(deep=True))
                # 文件里的订阅连接都不带账号，见 parse_model_config_import。
                if not {"cloud": config.api_key, "subscription": config.sub_account_id}.get(config.mode, True):
                    not_ready.add(connection.id)
                if connection.id in file_keys:
                    result.connection_keys[connection.id] = file_keys[connection.id]
                if _follow_source(role, connection):
                    wanted[role, connection.id] = config

    for role, connections in fresh.items():
        if not connections:
            continue
        owner = role_pool_owner(settings, role)
        former_primary = owner.connections[0].id
        owner.connections = [
            *(row for row in connections if row.id not in not_ready),
            *kept[role],
            *(row for row in connections if row.id in not_ready),
        ] if kept[role] else connections  # 本机没有自己的连接：照文件里的顺序
        primary = owner.connections[0]
        if primary.id != former_primary:  # 主用没换时，用途上记着的那份不用动
            _apply_primary_to_legacy_fields(owner)
            if role == ROLE_TRANSLATION and primary.connection_mode == "local":
                settings.engine.ollama_model = primary.model  # 改名前的旧字段，只有文本翻译有
        result.added[role] = [connection.id for connection in connections]

    for role in MODEL_ROLES:
        owner = role_pool_owner(settings, role)
        for index, connection in enumerate(owner.connections):
            before = wanted.get((role, connection.id))
            if before is None:
                continue
            with provider_key_overrides(_overrides(result.connection_keys)):
                now = _resolve(settings, role, connection)
                same = now is not None and (_target(now), now.api_key) == (_target(before), before.api_key)
            if same:
                continue
            former_provider = connection.provider
            _pin(connection, before)
            if connection.id in result.added.get(role, []):
                result.connection_keys.pop(connection.id, None)  # 文件里它以前的密钥，不是这个地址的
                if before.api_key:
                    result.connection_keys[connection.id] = before.api_key
            else:
                _keep_own_key(connection, before, former_provider, result.connection_keys)
            if index == 0:
                _apply_primary_to_legacy_fields(owner)
    return result


def merge_provider_memory(
    settings: AppSettings, incoming: AppSettings, role: str, keys: dict[str, str]
) -> dict[str, str]:
    """带上文件里这个用途记住的其他服务商；本机记过的不动。返回新加的：服务商 → 地址。

    ``keys``：服务商 → 文件写给它的密钥。只带有地址、有密钥、密钥又影响不到本机连接的：
    少了密钥，以后换到这个服务商就会把本机的密钥发到文件里的地址。
    """
    owner = role_pool_owner(settings, role)
    configs = dict(owner.cloud_provider_configs)
    # 本机有一条用着这个服务商、地址还没填：记上文件里的地址，它做主用时就会接上，把自己的密钥发过去。
    in_use = {
        provider
        for row in list_role_connections(settings, role) if not row.own_key_only
        for provider in (row.provider, row.cloud_provider)
    }
    added = {
        provider: config
        for provider, config in role_pool_owner(incoming, role).cloud_provider_configs.items()
        if provider not in configs
        and provider not in in_use
        and keys.get(provider)
        and _address_key_is_free(settings, provider, config.cloud_base_url)
    }
    owner.cloud_provider_configs = {**configs, **added}
    return {provider: config.cloud_base_url for provider, config in added.items()}


def _address_key_is_free(settings: AppSettings, provider: str, base_url: str) -> bool:
    scope = api_key_scope(provider, base_url)
    return API_KEY_SCOPE_SEPARATOR in scope and scope not in load_keys() and not any(
        not connection.own_key_only
        and key_scope_reaches(scope, connection.provider, connection.base_url)
        for role in MODEL_ROLES
        for connection in list_role_connections(settings, role)
    )
