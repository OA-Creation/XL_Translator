"""v44：把「图像翻译审核」并进「统一与复核」（内部字段仍叫 cleaner / pdf_review）。

现在的模型都能看图，逐页审核不再需要一个单独的用途：审核改由统一与复核的主用连接
来做，``pdf_review_model_role`` 只是它的一份镜像（见 ``AppSettings.sync_review_with_cleaner``）。

老设置文件和老配置文件里，审核是单独配置的。这里把它并过去，并保证每个用途用到的模型
跟升级前一样：

1. 统一与复核保留原来清洗的主用连接和模型。
2. 审核单独配置过的连接不删，挪进统一与复核的连接列表，排在后面、不设为主用，
   用户以后可以自己「设为主用」。跟统一与复核已有连接完全一样的，不再重复添加。
3. 原来跟随审核的连接（例如文本翻译设成「跟随图像翻译审核」）改成一条独立连接，
   端点、协议和密钥都取自当时跟随的那条审核连接，模型名还是它自己的，用的模型不变。
4. 审核原来的主用模型同时设成轻度复核：逐页审核接着用用户为它选的那个模型。

升级（读到早于 v44 的设置文件）和导入旧配置文件走的是同一个函数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loguru import logger

from core.model_roles import (
    ROLE_CLEANER,
    ROLE_LIGHT_REVIEW,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    SOURCE_INDEPENDENT,
    EffectiveModelConfig,
    _own_model_name,
    list_role_connections,
    resolve_effective_model_config,
    role_pool_owner,
    update_role_connection,
)

if TYPE_CHECKING:
    from settings import AppSettings

# 用途键原来的跟随来源写法。v44 之后没有角色还能跟随它。
_LEGACY_REVIEW_SOURCE = ROLE_PDF_REVIEW


@dataclass
class ReviewMergeReport:
    """一次合并做了什么，给升级提示和测试用。"""

    moved_models: list[str] = field(default_factory=list)
    converted_followers: list[tuple[str, str]] = field(default_factory=list)
    skipped_duplicates: int = 0
    # 审核单独配过、但搬不过去的连接（本地、模型名空着、解析不了）：写回后就没了。
    dropped: int = 0
    # 原来的审核模型有没有设成轻度复核：逐页审核接着用它。
    light_review_set: bool = False


def _endpoint_key(config: EffectiveModelConfig) -> tuple[str, ...]:
    """判断两条连接是不是「同一个模型、同一个地方」。"""
    return (
        str(config.mode or ""),
        str(config.provider or "").strip().lower(),
        str(config.base_url or "").strip().rstrip("/").lower(),
        str(config.model or "").strip(),
        str(config.api_mode or "auto").strip().lower(),
    )


def _effective(settings: AppSettings, role: str, connection_id: str) -> EffectiveModelConfig | None:
    try:
        return resolve_effective_model_config(
            settings, role, connection_id=connection_id, check_capability=False
        )
    except Exception as exc:  # noqa: BLE001 - 解析不了的连接照旧留着，不因合并读不出配置
        logger.info(f"[模型用途合并] {role} 的连接 {connection_id} 解析不了，按原样保留：{exc}")
        return None


def _carry_connection_key(
    target_id: str, source: EffectiveModelConfig, *, imported_keys: dict[str, str] | None,
) -> None:
    """把来源连接实际用的密钥抄到 ``conn::<target_id>`` 下（目标已有自己的就不动）。

    跟随时密钥一直借的是来源那条连接的；改成独立连接后，如果来源的密钥存在它自己的
    ``conn::<id>`` 作用域里，按服务商 + 地址回落是找不到的。

    导入配置文件时（给了 ``imported_keys``）不碰密钥库，只改这张「连接 id → 文件里的密钥」表。
    """
    from settings import (
        KEY_ORIGIN_IMPORTED,
        KEY_ORIGIN_LOCAL,
        get_connection_scoped_key,
        get_key,
        load_imported_key_scopes,
        load_keys,
        save_connection_key,
    )

    api_key = str(source.api_key or "").strip()
    if imported_keys is not None:
        if api_key and api_key in imported_keys.values():
            imported_keys[target_id] = api_key
        else:
            # 来源在文件里没有密钥。这条连接已换成来源的地址，它原来那把不能跟过去。
            imported_keys.pop(target_id, None)
        return
    if not api_key or not target_id:
        return
    if get_connection_scoped_key(target_id, source.provider):
        return
    if get_key(source.provider, source.base_url) == api_key:
        return
    try:
        # 从别人的配置导入的密钥，抄过去还是别人的：标记跟着走，「导出含密钥」才不会带上它。
        imported = load_imported_key_scopes()
        own_keys = {str(value).strip() for scope, value in load_keys().items() if scope not in imported}
        origin = KEY_ORIGIN_LOCAL if api_key in own_keys else KEY_ORIGIN_IMPORTED
        save_connection_key(target_id, api_key, origin=origin)
    except Exception as exc:  # noqa: BLE001 - 抄不过去时面板会显示「未配置密钥」，用户重填即可
        logger.warning(f"[模型用途合并] 连接 {target_id} 的密钥未能带过去：{exc}")


def _follows_review(owner: Any, index: int, connection: Any) -> bool:
    if connection.connection_mode == "follow" and connection.source_role == _LEGACY_REVIEW_SOURCE:
        return True
    return index == 0 and str(getattr(owner, "source_role", "") or "") == _LEGACY_REVIEW_SOURCE


def _convert_review_followers(
    settings: AppSettings,
    review_primary: EffectiveModelConfig | None,
    report: ReviewMergeReport,
    *,
    imported_keys: dict[str, str] | None,
) -> None:
    """跟随审核的连接改成独立连接，端点取审核主用连接当时的那个。"""
    for role in (ROLE_TRANSLATION, ROLE_CLEANER):
        owner = role_pool_owner(settings, role)
        for index, connection in enumerate(list(owner.connections or [])):
            if not _follows_review(owner, index, connection):
                continue
            own_model = (
                connection.follow_model or connection.model
                or _own_model_name(settings, role, "cloud")
            )
            if review_primary is None or review_primary.mode != "cloud":
                # 审核本身解析不了：退回这条连接自己存着的端点，跟读旧文件时的降级一致。
                update_role_connection(
                    settings, role, connection.id,
                    connection_mode="cloud", source_role=SOURCE_INDEPENDENT, model=own_model,
                )
            else:
                update_role_connection(
                    settings, role, connection.id,
                    connection_mode="cloud",
                    source_role=SOURCE_INDEPENDENT,
                    provider=review_primary.provider,
                    base_url=review_primary.base_url,
                    api_mode=review_primary.api_mode,
                    thinking=review_primary.thinking,
                    model=own_model,
                )
                _carry_connection_key(connection.id, review_primary, imported_keys=imported_keys)
            _drop_follow_label(owner, connection.id)
            if index == 0:
                owner.source_role = SOURCE_INDEPENDENT
            report.converted_followers.append((role, connection.id))


def _drop_follow_label(owner: Any, connection_id: str) -> None:
    """界面给没起名的跟随连接存的是「跟随某用途」；改成独立连接后这个名字就不对了，
    清掉让它按服务商显示。用户自己起的名字不动。"""
    for connection in owner.connections or []:
        if connection.id == connection_id and str(connection.label or "").startswith("跟随"):
            connection.label = ""


def _is_default_review(connection: Any, config: EffectiveModelConfig | None) -> bool:
    """旧版的默认审核：跟随文本翻译、模型留空。这种什么也没配过，丢了不算丢。"""
    if config is None:
        return False
    return (
        bool(config.follows)
        and config.source_role == ROLE_TRANSLATION
        and not str(config.model or "").strip()
    )


def _move_review_connections(
    settings: AppSettings,
    review_configs: list[tuple[Any, EffectiveModelConfig | None]],
    report: ReviewMergeReport,
    *,
    imported_keys: dict[str, str] | None,
) -> None:
    """审核单独配置过的连接挪进统一与复核的连接列表，排在后面。"""
    cleaner_owner = role_pool_owner(settings, ROLE_CLEANER)
    existing_keys: set[tuple[str, ...]] = set()
    for connection in list_role_connections(settings, ROLE_CLEANER):
        config = _effective(settings, ROLE_CLEANER, connection.id)
        if config is not None:
            existing_keys.add(_endpoint_key(config))
    used_ids = {conn.id for conn in cleaner_owner.connections or []}

    for original, config in review_configs:
        if config is None or config.mode != "cloud" or not str(config.model or "").strip():
            # 没配过模型（默认的「跟随文本翻译、模型留空」）或者根本用不了，不搬。
            if not _is_default_review(original, config):
                report.dropped += 1
            continue
        key = _endpoint_key(config)
        if key in existing_keys:
            report.skipped_duplicates += 1
            if original.connection_mode != "follow":
                # 自己配的端点，可能存着自己的密钥：模型不变，但这条连接写回后就没了。
                report.dropped += 1
            continue
        existing_keys.add(key)
        moved = original.model_copy(deep=True)
        if moved.id in used_ids:
            # 每次读文件都会重新合并一遍（写回前），新 id 必须每次都一样，
            # 否则界面拿到的 id 下一次请求就找不到，密钥也会每读一次多抄一份。
            base_id = f"review-{original.id}"
            moved.id = base_id
            suffix = 2
            while moved.id in used_ids:
                moved.id = f"{base_id}-{suffix}"
                suffix += 1
        used_ids.add(moved.id)
        follows_translation = config.follows and config.source_role == ROLE_TRANSLATION
        if follows_translation:
            moved.connection_mode = "follow"
            moved.source_role = ROLE_TRANSLATION
            moved.model = config.model
            moved.follow_model = config.model
        else:
            # 独立的、或者原来跟随统一与复核（清洗）的：都写成它实际拨的那个端点。
            moved.connection_mode = "cloud"
            moved.source_role = SOURCE_INDEPENDENT
            moved.provider = config.provider
            moved.model = config.model
            moved.base_url = config.base_url
            moved.api_mode = config.api_mode
            moved.cloud_provider = config.provider
            moved.cloud_model = config.model
            moved.cloud_base_url = config.base_url
            moved.cloud_api_mode = config.api_mode
            moved.thinking = config.thinking
            moved.follow_model = ""
            if str(moved.label or "").startswith("跟随"):
                moved.label = ""
            if config.follows or moved.id != original.id:
                # 密钥原来借的是来源连接的，或者存在旧 id 下：抄到这条连接自己名下。
                _carry_connection_key(moved.id, config, imported_keys=imported_keys)
        moved.availability_status = "unknown"
        moved.availability_message = "当前配置尚未测试。"
        moved.availability_signature = ""
        moved.availability_checked_at = ""
        cleaner_owner.connections = [*cleaner_owner.connections, moved]
        report.moved_models.append(config.model)


def _keep_review_as_light(
    settings: AppSettings, config: EffectiveModelConfig | None, original: Any, report: ReviewMergeReport,
    *, imported_keys: dict[str, str] | None,
) -> None:
    """审核单独选过模型的，轻度复核就用它。已经有轻度复核设置的（导入到新版）不动。"""
    if "light_review_model_role" in settings.model_fields_set:
        return
    if config is None or config.mode != "cloud" or not str(config.model or "").strip():
        return
    light = role_pool_owner(settings, ROLE_LIGHT_REVIEW)
    # 每次读文件都会重新合并一遍，id 必须每次一样；不和挪进统一与复核的那条共用 id。
    light.connections[0].id = f"light-{original.id}"
    if config.follows and config.source_role == ROLE_TRANSLATION:
        update_role_connection(settings, ROLE_LIGHT_REVIEW, light.connections[0].id, model=config.model)
    else:
        update_role_connection(
            settings, ROLE_LIGHT_REVIEW, light.connections[0].id,
            connection_mode="cloud", source_role=SOURCE_INDEPENDENT, provider=config.provider,
            base_url=config.base_url, api_mode=config.api_mode, thinking=config.thinking, model=config.model,
        )
        _carry_connection_key(light.connections[0].id, config, imported_keys=imported_keys)
    report.light_review_set = True


def merge_review_into_cleaner(settings: AppSettings, *, imported_keys: dict[str, str] | None = None) -> ReviewMergeReport:
    """把一份 v44 之前的设置（审核单独配置）就地并成新结构，并套上镜像。

    调用前不能先套镜像：传进来的对象里 ``pdf_review_model_role`` 必须还是原来那份
    （``settings_version`` 低于 v44 时 AppSettings 不会自动套）。

    ``imported_keys``（连接 id → 文件里的密钥）只在导入配置文件时给：那时本机密钥库跟文件
    无关，连接搬家后该用文件里的哪一把，就地改在这张表里，由导入一起写盘。
    """
    report = ReviewMergeReport()
    review_connections = list(list_role_connections(settings, ROLE_PDF_REVIEW))
    review_configs = [
        (connection, _effective(settings, ROLE_PDF_REVIEW, connection.id))
        for connection in review_connections
    ]
    review_primary = review_configs[0][1] if review_configs else None
    _convert_review_followers(settings, review_primary, report, imported_keys=imported_keys)
    _move_review_connections(settings, review_configs, report, imported_keys=imported_keys)
    if review_configs:
        _keep_review_as_light(settings, review_primary, review_configs[0][0], report, imported_keys=imported_keys)
    settings.sync_review_with_cleaner()
    return report


def merge_legacy_review_payload(
    payload: dict, *, imported_keys: dict[str, str] | None = None
) -> tuple[AppSettings, ReviewMergeReport]:
    """从一份旧结构的设置字典得到合并后的 AppSettings。

    ``settings_version`` 先按旧版读，让校验器别套镜像；合并后换回原值，由调用方决定
    要不要盖上新版本号。
    """
    from settings import REVIEW_MERGED_SETTINGS_VERSION, AppSettings

    legacy = dict(payload)
    original_version = legacy.get("settings_version", 0)
    try:
        stored = int(original_version)
    except (TypeError, ValueError):
        stored = 0
    legacy["settings_version"] = min(stored, REVIEW_MERGED_SETTINGS_VERSION - 1)
    settings = AppSettings.model_validate(legacy)
    report = merge_review_into_cleaner(settings, imported_keys=imported_keys)
    settings.settings_version = stored
    return settings, report
