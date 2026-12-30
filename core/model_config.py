"""Portable model configuration import and export helpers.

The JSON schema is shared by the native Qt UI and the sidecar API so users can
move model profiles, scoped credentials, and throughput tuning without a UI
dependency.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from typing import Any

from loguru import logger

from app_meta import APP_NAME, APP_VERSION
from config import (
    CLOUD_ENGINES,
    SUBSCRIPTION_CONCURRENCY_DEFAULT,
    SUBSCRIPTION_CONCURRENCY_MAX,
    SUBSCRIPTION_CONCURRENCY_MIN,
    normalize_cloud_base_url,
)
from core.model_config_merge import (
    merge_imported_connections,
    merge_provider_memory,
)
from core.model_roles import (
    MODEL_ROLES,
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_LIGHT_REVIEW,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    SOURCE_INDEPENDENT,
    list_role_connections,
    normalize_source_role,
    resolve_effective_model_config,
    role_label,
    validate_all_model_roles,
)
from core.model_throughput import (
    batch_size_bounds,
    concurrency_bounds,
    get_model_throughput,
    model_throughput_key,
    set_model_throughput,
)
from settings import (
    KEY_ORIGIN_IMPORTED,
    KEY_ORIGIN_LOCAL,
    AppSettings,
    ModelRoleSettings,
    clamp_int,
    connection_key_scope,
    environment_api_keys,
    get_connection_scoped_key,
    get_key,
    is_imported_connection_key,
    is_imported_provider_key,
    load_imported_key_scopes,
    load_keys,
    new_connection_id,
    provider_key_overrides,
    save_connection_key,
    save_key,
)

MODEL_CONFIG_EXPORT_TYPE = "translator_model_config"
MODEL_CONFIG_EXPORT_VERSION = 3
# 版本号不能动：旧版软件拒收高于 3 的文件。v44 起逐页审核由统一与复核来做，导出文件
# 用这个顶层标记说明「pdf_review 那一节只是给旧版软件看的副本」，新版导入时不读它；
# 没有这个标记的旧文件，审核那一节按升级同样的规则并进统一与复核。
MODEL_CONFIG_REVIEW_MERGED_FLAG = "review_uses_cleaner"
MODEL_CONFIG_SETTING_KEYS = (
    "engine",
    "cleaner_model_role",
    "image_model_role",
    "pdf_review_model_role",
    "light_review_model_role",
)
MODEL_CONFIG_CLOUD_FIELDS = (
    "cloud_provider",
    "cloud_model",
    "cloud_base_url",
    "cloud_provider_configs",
)
MODEL_CONFIG_ROLE_CLOUD_FIELDS = (
    "source_role",
    *MODEL_CONFIG_CLOUD_FIELDS,
)
MODEL_PROFILE_ROLES = (
    ("translation", ROLE_TRANSLATION),
    ("cleaner", ROLE_CLEANER),
    ("pdf_translation", ROLE_IMAGE),
    ("pdf_review", ROLE_PDF_REVIEW),
    # 旧版软件不认识这一节，读文件时跳过；旧文件里没有它，导入时本机的轻度复核不动。
    ("light_review", ROLE_LIGHT_REVIEW),
)
MODEL_PROFILE_ROLE_BY_KEY = {
    profile_key: role for profile_key, role in MODEL_PROFILE_ROLES
}
MODEL_PROFILE_SETTING_KEY_BY_ROLE = {
    ROLE_TRANSLATION: "engine",
    ROLE_CLEANER: "cleaner_model_role",
    ROLE_IMAGE: "image_model_role",
    ROLE_PDF_REVIEW: "pdf_review_model_role",
    ROLE_LIGHT_REVIEW: "light_review_model_role",
}

ApiKeyGetter = Callable[[str, str], str]
ApiKeySaver = Callable[..., None]
ImportedApiKeyCheck = Callable[[str, str], bool]
# 参数是连接 id 和它现在的服务商：换过服务商的连接，各服务商的密钥分开存。
ScopedApiKeyGetter = Callable[[str, str], str]
ImportedScopedApiKeyCheck = Callable[[str, str], bool]


def _configured_base_url(value: object) -> str:
    """Keep the URL path as configured in portable model settings.

    ``normalize_cloud_base_url`` is intentionally reserved for credential
    scopes and legacy identity matching.  Export/import must not turn a user
    supplied root URL into a different request path by appending ``/v1``.
    """
    return str(value or "").strip().rstrip("/")

# ── 导出回执里每条连接的密钥去向 ──────────────────────────
# 「导出含 Key」现在会扣下从别人配置导入来的密钥（见 ``_exportable_provider_key``），
# 界面必须能逐条说清楚哪些带走了、哪些被扣下了，只报个数字用户无从对照。
API_KEY_EXPORT_INCLUDED = "exported"
API_KEY_EXPORT_WITHHELD_IMPORTED = "withheld_imported"
API_KEY_EXPORT_MISSING = "missing"
# 订阅账号的 OAuth 令牌与登录态永远不随配置导出，在回执里单独注明。
API_KEY_EXPORT_SKIPPED_SUBSCRIPTION = "skipped_subscription"
SUBSCRIPTION_EXPORT_NOTICE = "订阅账号登录态仅限本机，不会随配置导出。"
# 回执里这一行说的是哪种东西：界面上看得见的连接，还是「这个角色记住的其他服务商配置」。
API_KEY_EXPORT_KIND_CONNECTION = "connection"
API_KEY_EXPORT_KIND_PROVIDER_MEMORY = "provider_memory"


@dataclass(frozen=True)
class ImportedModelConfig:
    """Validated model-settings and key updates extracted from JSON."""

    model_config: dict[str, dict[str, Any]]
    scoped_api_keys: list[dict[str, str]]
    profile_throughputs: dict[str, dict[str, Any]]
    # 用途 → {第几条连接: 文件里写给它的密钥}。同一地址的几条连接可以各用各的。
    connection_api_keys: dict[str, dict[int, str]]
    # 用途 → {服务商: 密钥}：换服务商时记住的那些，不是连接。
    memory_api_keys: dict[str, dict[str, str]]
    # 文件是新版导出的（逐页审核用统一与复核）。旧文件为 False，审核那一节要并过去。
    review_merged: bool = False


def build_model_config_export_payload(
    settings: AppSettings,
    *,
    get_api_key: ApiKeyGetter = get_key,
    get_scoped_api_key: Callable[[str], str] | None = None,
    is_imported_api_key: ImportedApiKeyCheck = is_imported_provider_key,
    is_imported_scoped_api_key: Callable[[str], bool] | None = None,
    include_api_key: bool = False,
    include_api_keys: bool | None = None,
    api_key_report: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Build the current v3 export payload, omitting secrets by default.

    传入 ``api_key_report`` 可以收一份「每条连接的密钥去向」回执（仅在导出含 Key 时
    填充）。做成出参而不是改返回值，是因为返回的这份文档就是要原样写进文件的——回执
    绝不能混进导出文件里，否则收到文件的人反而多了一份本机连接清单。
    """
    if include_api_keys is not None:
        include_api_key = bool(include_api_keys)
    return {
        "type": MODEL_CONFIG_EXPORT_TYPE,
        "version": MODEL_CONFIG_EXPORT_VERSION,
        "app": APP_NAME,
        "app_version": APP_VERSION,
        MODEL_CONFIG_REVIEW_MERGED_FLAG: True,
        "model_profiles": _model_profiles_for_export(
            settings,
            get_api_key=get_api_key,
            get_scoped_api_key=(
                (lambda connection_id, _provider: get_scoped_api_key(connection_id))
                if get_scoped_api_key else get_connection_scoped_key
            ),
            is_imported_api_key=is_imported_api_key,
            is_imported_scoped_api_key=(
                (lambda connection_id, _provider: is_imported_scoped_api_key(connection_id))
                if is_imported_scoped_api_key else is_imported_connection_key
            ),
            include_api_key=include_api_key,
            api_key_report=api_key_report,
        ),
    }


def parse_model_config_import(raw: object) -> ImportedModelConfig:
    """Parse only the current v3 model-configuration payload."""
    if not isinstance(raw, dict):
        raise ValueError("Imported configuration must be a JSON object.")
    if raw.get("type") != MODEL_CONFIG_EXPORT_TYPE:
        # 按钮上不再写版本号，所以这里必须自己说清楚“文件不对”，而不是丢一个内部代号。
        raise ValueError("此文件不是当前版本的模型配置格式，无法导入。请使用本应用「导出（不含密钥）」或「导出（含密钥）」生成的配置文件。")
    try:
        version = int(raw.get("version"))
    except (TypeError, ValueError):
        raise ValueError("此文件不是当前版本的模型配置格式，无法导入。请使用本应用「导出（不含密钥）」或「导出（含密钥）」生成的配置文件。") from None
    if version > MODEL_CONFIG_EXPORT_VERSION:
        # 更新的版本才是真读不了；旧版本必须读得进来，否则一次格式升级就等于把
        # 用户手里所有导出文件作废，而这些文件常常是他唯一的一份配置备份。
        raise ValueError("此文件由更高版本的应用导出，当前版本无法读取。请先将应用升级到最新版本后再导入。")
    if isinstance(raw.get("model_profiles"), dict):
        parsed = _parse_model_profiles(raw)
        if raw.get(MODEL_CONFIG_REVIEW_MERGED_FLAG) is True:
            return dataclass_replace(parsed, review_merged=True)
        return parsed
    raise ValueError("model_profiles must be a JSON object.")


def _settings_from_file(imported: ImportedModelConfig) -> tuple[AppSettings, dict[str, str]]:
    """只用文件的内容拼出一份设置；同时返回「连接 id → 文件写给它的密钥」。"""
    payload = AppSettings().model_dump(mode="json")
    file_keys: dict[str, str] = {}
    review_key = MODEL_PROFILE_SETTING_KEY_BY_ROLE[ROLE_PDF_REVIEW]
    legacy_review = not imported.review_merged and review_key in imported.model_config
    if legacy_review:
        # 旧文件里审核是单独配置的。从旧版的默认审核（跟随文本翻译、模型留空）起步套上
        # 文件里那一节，下面再按升级同样的规则并进统一与复核。
        payload[review_key] = ModelRoleSettings(
            source_role="translation", cloud_model=""
        ).model_dump(mode="json")
    for key in MODEL_CONFIG_SETTING_KEYS:
        fields = imported.model_config.get(key, {})
        if key == review_key and not legacy_review:
            # 新版文件里那一节只是给旧版软件看的副本，审核跟着统一与复核走。
            fields = {}
        current = _merge_imported_fields(dict(payload[key]), fields)
        _synchronize_selected_provider_memory(current, fields)
        # id 只在本机有意义，每次导入都给新的；密钥只认文件里写给这条连接的，不借本机的。
        current["connections"] = [
            {**connection, "id": new_connection_id(), "own_key_only": True}
            for connection in current["connections"]
        ]
        if fields and "connections" not in fields:
            # 没有连接列表的旧文件：由用途上的那几项（含本地模型）得出主用连接。
            owner_type = type(getattr(AppSettings(), key))
            seeded = owner_type.model_validate({**current, "connections": []}).connections[0]
            current["connections"] = [{
                **seeded.model_dump(mode="json"), "id": new_connection_id(), "own_key_only": True,
            }]
        payload[key] = current
        if fields:
            for index, api_key in imported.connection_api_keys.get(key, {}).items():
                connection = current["connections"][index]
                if connection["connection_mode"] != "subscription":
                    file_keys[connection["id"]] = api_key
    if not legacy_review:
        return AppSettings.model_validate(payload), file_keys

    from core.model_roles_merge import merge_legacy_review_payload

    if MODEL_PROFILE_SETTING_KEY_BY_ROLE[ROLE_LIGHT_REVIEW] not in imported.model_config:
        # 有这一节就当成「已经设过轻度复核」，原来的审核模型接不过去。
        payload.pop(MODEL_PROFILE_SETTING_KEY_BY_ROLE[ROLE_LIGHT_REVIEW])
    # 合并时按文件里的密钥解析，搬走或改成独立的连接才带得上自己那把。
    with provider_key_overrides(
        {connection_key_scope(connection_id): key for connection_id, key in file_keys.items()}
    ):
        incoming, report = merge_legacy_review_payload(payload, imported_keys=file_keys)
    if report.moved_models or report.converted_followers:
        logger.info(
            "导入旧配置：图像翻译审核已并入统一与复核，挪进连接列表 {} 条，跟随审核的连接改独立 {} 条",
            len(report.moved_models),
            len(report.converted_followers),
        )
    for role in MODEL_ROLES:
        for connection in list_role_connections(incoming, role):
            connection.own_key_only = True
    return incoming, file_keys


def apply_model_config_import(
    settings: AppSettings,
    imported: ImportedModelConfig,
    *,
    save_api_key: ApiKeySaver = save_key,
    save_scoped_api_key: ApiKeySaver = save_connection_key,
    throughput_errors: list[str] | None = None,
    summary: dict[str, int] | None = None,
) -> AppSettings:
    """Add the file's connections to a copy of ``settings`` and save their keys.

    The importer's own connections stay as they are (``core.model_config_merge``
    has the rules).  The caller owns persistence of the returned settings object.
    ``summary`` receives how many connections and keys were added.
    """
    incoming, file_keys = _settings_from_file(imported)
    # What the file configures for a role directly must suit that role; checked
    # before anything local is touched.
    validate_all_model_roles(incoming, strict_independent=True)

    updated = AppSettings.model_validate(settings.model_dump(mode="json"))
    review_key = MODEL_PROFILE_SETTING_KEY_BY_ROLE[ROLE_PDF_REVIEW]
    legacy_review = not imported.review_merged and review_key in imported.model_config
    roles = {
        role for role in MODEL_ROLES
        if MODEL_PROFILE_SETTING_KEY_BY_ROLE[role] in imported.model_config
        # 旧文件里审核那一节已经并进这两个用途。
        or (legacy_review and role in (ROLE_CLEANER, ROLE_LIGHT_REVIEW))
    }
    merged = merge_imported_connections(updated, incoming, file_keys, roles)
    # 换服务商时记住的那些不是连接，密钥按地址存。
    memory_keys: dict[tuple[str, str], str] = {}
    for role in sorted(roles):
        setting_key = MODEL_PROFILE_SETTING_KEY_BY_ROLE[role]
        keys = imported.memory_api_keys.get(setting_key, {})
        for provider, base_url in merge_provider_memory(updated, incoming, role, keys).items():
            memory_keys[provider, base_url] = keys[provider]
    # Verify the complete follow graph before writing any imported secret.
    validate_all_model_roles(updated)
    updated.sync_review_with_cleaner()

    # 导入的密钥标成 imported：再「导出含 Key」时会被扣下，免得 A 的密钥经 B 之手传到 C。
    # 本机自己本来就有的同一把密钥不算导入的，照常能导出。标记只在内部用，界面上不显示。
    imported_scopes = load_imported_key_scopes()
    own_keys = environment_api_keys() | {
        value for scope, value in load_keys().items() if scope not in imported_scopes
    }

    def origin_of(api_key: str) -> str:
        return KEY_ORIGIN_LOCAL if api_key in own_keys else KEY_ORIGIN_IMPORTED

    for (provider, base_url), api_key in memory_keys.items():
        save_api_key(provider, api_key, base_url, origin=origin_of(api_key))
    for connection_id, api_key in merged.connection_keys.items():
        save_scoped_api_key(connection_id, api_key, origin=origin_of(api_key))
    if summary is not None:
        summary["connections"] = merged.added_count
        summary["keys"] = len(memory_keys) + sum(
            connection_id in merged.connection_keys
            for connection_ids in merged.added.values()
            for connection_id in connection_ids
        )

    for role, throughput in imported.profile_throughputs.items():
        if role == ROLE_PDF_REVIEW:
            # 审核没有自己的连接了；按审核那条端点写速率会改到统一与复核的连接上。
            continue
        primary = list_role_connections(incoming, role)[0].id
        if primary not in merged.added.get(role, []):
            continue  # 文件里的主用连接没加进来：这份速率不是说本机那条的
        try:
            config = resolve_effective_model_config(updated, role, connection_id=primary)
            if model_throughput_key(config) in settings.model_throughput_profiles:
                continue  # 本机已经给同一个模型设过速率
            # A model export does not need to carry the private unlock flag.  The
            # values themselves are the portable evidence: when an imported
            # batch/concurrency value is above the normal safety range, preserve
            # that deliberate unlocked configuration on the receiving machine.
            # Values that fit inside the normal range never grant the unlock by
            # themselves, even when the source machine happened to be unlocked.
            if not updated.engine.concurrency_unlocked:
                requested_values = [
                    value for value in (throughput.get("batch_size"), throughput.get("concurrency"))
                    if isinstance(value, int) and not isinstance(value, bool)
                ]
                locked_batch, locked_concurrency = (
                    batch_size_bounds(config),
                    concurrency_bounds(config),
                )
                exceeds_batch = bool(
                    locked_batch
                    and isinstance(throughput.get("batch_size"), int)
                    and throughput["batch_size"] > locked_batch[1]
                )
                exceeds_concurrency = bool(
                    locked_concurrency
                    and isinstance(throughput.get("concurrency"), int)
                    and throughput["concurrency"] > locked_concurrency[1]
                )
                if requested_values and (exceeds_batch or exceeds_concurrency):
                    updated.engine.concurrency_unlocked = True
            set_model_throughput(
                updated,
                config,
                batch_size=throughput.get("batch_size"),
                concurrency=throughput.get("concurrency"),
            )
        except Exception as exc:  # noqa: BLE001 - one role must not sink the import
            # The rest of the import still applies, but a silently dropped
            # batch_size/concurrency looks identical to a successful one.
            logger.warning("导入吞吐配置失败：role={} error={}", role, exc)
            if throughput_errors is not None:
                throughput_errors.append(role)
    return updated


def _merge_imported_fields(current: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """Merge only v3 fields explicitly present in an import payload.

    Model configuration import is additive: absent role fields, provider
    entries, and per-provider fields must remain untouched.  This recursive
    merge deliberately has no deletion semantics, which also keeps an empty
    object from erasing a user's stored connection memory.
    """
    merged = dict(current)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_imported_fields(dict(merged[key]), value)
        else:
            merged[key] = value
    return merged


def _synchronize_selected_provider_memory(
    owner: dict[str, Any], imported_fields: dict[str, Any]
) -> None:
    """Keep explicit selected connection values authoritative after a merge.

    Settings keep a remembered ``cloud_provider_configs`` entry for every
    provider.  Its normalization intentionally wins over the legacy/current
    fields, so importing a new selected model would otherwise be shadowed by
    an old entry for the same provider.  Mirror only explicitly imported
    selected values into that one provider entry; all other remembered
    connections remain untouched.
    """
    selected_fields = {
        field: imported_fields[field]
        for field in ("cloud_model", "cloud_base_url", "api_mode")
        if field in imported_fields
    }
    if selected_fields and "api_mode" not in selected_fields:
        selected_fields["api_mode"] = owner.get("api_mode", "auto")
    if not selected_fields:
        return
    provider = str(owner.get("cloud_provider") or "").strip()
    if not provider:
        return
    configs = dict(owner.get("cloud_provider_configs") or {})
    entry = dict(configs.get(provider) or {})
    entry.update(selected_fields)
    configs[provider] = entry
    owner["cloud_provider_configs"] = configs


def _model_profiles_for_export(
    settings: AppSettings,
    *,
    get_api_key: ApiKeyGetter,
    get_scoped_api_key: ScopedApiKeyGetter,
    is_imported_api_key: ImportedApiKeyCheck,
    is_imported_scoped_api_key: ImportedScopedApiKeyCheck,
    include_api_key: bool,
    api_key_report: list[dict[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    # Older callers may still mutate role-wide fields directly before
    # exporting.  Resolve primaries first so the exported rows mirror them.
    for role in MODEL_ROLES:
        try:
            resolve_effective_model_config(settings, role, check_capability=False)
        except Exception as exc:
            logger.debug(f"导出前解析角色模型配置失败，已忽略：{exc!r}")
            pass
    payload = settings.model_dump(mode="json")
    payload[MODEL_PROFILE_SETTING_KEY_BY_ROLE[ROLE_PDF_REVIEW]] = _review_owner_for_old_apps(settings)
    profiles: dict[str, dict[str, Any]] = {}
    for profile_key, role in MODEL_PROFILE_ROLES:
        setting_key = MODEL_PROFILE_SETTING_KEY_BY_ROLE[role]
        owner = dict(payload.get(setting_key) or {})
        primary_key, primary_status = _primary_key_for_export(
            owner,
            get_api_key=get_api_key,
            get_scoped_api_key=get_scoped_api_key,
            is_imported_api_key=is_imported_api_key,
            is_imported_scoped_api_key=is_imported_scoped_api_key,
        )
        profile: dict[str, Any] = {
            "role": role,
            "label": role_label(role),
            "cloud": _cloud_profile_for_export(
                owner,
                role=role,
                get_api_key=get_api_key,
                is_imported_api_key=is_imported_api_key,
                api_key_report=api_key_report,
                # The importer only reads keys from the cloud block, so a
                # connection-scoped key must be exported here or a with-keys
                # round-trip loses it.  这里拿到的已经是过滤后的结果：主用连接的
                # Key 若是导入来的，就当作「没有可导出的 Key」。
                scoped_api_key=primary_key if include_api_key else "",
                primary_key_exported=primary_status == API_KEY_EXPORT_INCLUDED,
                include_api_key=include_api_key,
            ),
            "effective": _effective_profile_for_export(settings, role),
            "throughput": _throughput_profile_for_export(settings, role),
        }
        # All four roles carry mode/source_role/local now, so the export is
        # uniform; a file written before that still imports because the reader
        # defaults every missing key.
        profile["connections"] = _connections_for_export(
            owner,
            role=role,
            get_api_key=get_api_key,
            get_scoped_api_key=get_scoped_api_key,
            is_imported_api_key=is_imported_api_key,
            is_imported_scoped_api_key=is_imported_scoped_api_key,
            include_api_key=include_api_key,
            api_key_report=api_key_report,
            payload=payload,
        )
        profile["mode"] = str(owner.get("mode") or "cloud").strip() or "cloud"
        profile["source_role"] = str(
            owner.get("source_role") or SOURCE_INDEPENDENT
        ).strip()
        profile["local"] = _local_profile_for_export(owner)
        profiles[profile_key] = profile
    return profiles


# 旧版软件导入时要求审核连接是它认得的「能看图」服务商，否则整份文件导不进去。这份名单
# 随版本变长过（2026-10-31 之前没有通义、智谱、蓝衣），按最早能读 v3 文件的那一版来定，
# 只写这几家进审核副本；别的服务商在统一与复核那一节里照样都有。
_REVIEW_PROVIDERS_EVERY_OLD_APP_ACCEPTS = frozenset(
    {"openai", "custom_openai", "siliconflow", "deepseek", "xiaomi"}
)


def _review_owner_for_old_apps(settings: AppSettings) -> dict[str, Any]:
    """导出文件里「审核」那一节：统一与复核的连接，去掉旧版软件导入时会拒收的。

    新版导入不读这一节。旧版软件读到它，逐页审核就用和统一与复核同一组连接。旧版导入
    时要求自己配了端点的审核连接必须是能看图的云端服务商，否则整份文件都导不进去，
    所以本地连接和看不了图的服务商不写进这一节（统一与复核那一节里照样都有）。一条都
    不剩时写旧版的默认值（跟随文本翻译、模型留空），旧版会提示审核模型没配。
    """
    from core.model_roles import _apply_primary_to_legacy_fields

    mirrored = settings.cleaner_model_role.model_copy(deep=True)
    kept = []
    for connection in mirrored.connections or []:
        if connection.connection_mode == "follow":
            kept.append(connection)
            continue
        if connection.connection_mode in {"local", "subscription"}:
            continue
        try:
            config = resolve_effective_model_config(
                settings, ROLE_CLEANER, connection_id=connection.id, check_capability=False
            )
        except Exception as exc:  # noqa: BLE001 - 解析不了的连接旧版也用不了
            logger.debug(f"导出审核副本时跳过一条连接：{exc!r}")
            continue
        if config.provider in _REVIEW_PROVIDERS_EVERY_OLD_APP_ACCEPTS:
            kept.append(connection)
    if not kept:
        return ModelRoleSettings(source_role="translation", cloud_model="").model_dump(mode="json")
    if len(kept) != len(mirrored.connections):
        mirrored.connections = kept
        mirrored.cloud_provider_configs = {}
        _apply_primary_to_legacy_fields(mirrored)
    return mirrored.model_dump(mode="json")


def _exportable_provider_key(
    provider: str,
    base_url: str,
    *,
    get_api_key: ApiKeyGetter,
    is_imported_api_key: ImportedApiKeyCheck,
) -> tuple[str, str]:
    """返回 (可以写进导出文件的密钥, 回执状态)。

    从别人的配置导入进来的密钥一律不导出。不这么做的话密钥会连环传播：A 把配置连
    Key 一起给了 B，B 再导一份给 C，A 的 Key 就到了 C 手上，而 A 从头到尾不知情。
    连接的其余信息（服务商、Base URL、模型名）照常导出，只是不带 Key。
    """
    api_key = str(get_api_key(provider, base_url) or "").strip()
    if not api_key:
        return "", API_KEY_EXPORT_MISSING
    if is_imported_api_key(provider, base_url):
        return "", API_KEY_EXPORT_WITHHELD_IMPORTED
    return api_key, API_KEY_EXPORT_INCLUDED


def _exportable_connection_key(
    connection_id: str,
    provider: str,
    base_url: str,
    *,
    get_api_key: ApiKeyGetter,
    get_scoped_api_key: ScopedApiKeyGetter,
    is_imported_api_key: ImportedApiKeyCheck,
    is_imported_scoped_api_key: ImportedScopedApiKeyCheck,
) -> tuple[str, str]:
    """一条连接实际会导出的密钥，按它自己的解析顺序判断来源。

    连接作用域的 Key 压过 provider 作用域（和拨号时的解析顺序一致）。若连接自己那把
    Key 是导入来的，就到此为止，**不再回退**到 provider 作用域：回退等于导出一把和
    本机这条连接实际在用的不是同一把的 Key，收到文件的人拨到的会是另一个账号。
    """
    scoped_id = str(connection_id or "").strip()
    if scoped_id:
        scoped_key = str(get_scoped_api_key(scoped_id, provider) or "").strip()
        if scoped_key:
            if is_imported_scoped_api_key(scoped_id, provider):
                return "", API_KEY_EXPORT_WITHHELD_IMPORTED
            return scoped_key, API_KEY_EXPORT_INCLUDED
    return _exportable_provider_key(
        provider,
        base_url,
        get_api_key=get_api_key,
        is_imported_api_key=is_imported_api_key,
    )


def _no_key(_provider: str, _base_url: str) -> str:
    """只认自己密钥的连接没有回退可用（``ModelConnection.own_key_only``）。"""
    return ""


def _would_borrow(owner: dict[str, Any], provider: str, base_url: str, get_api_key: ApiKeyGetter) -> bool:
    """这个用途记着的地址，按地址取密钥会不会取到不该写在它旁边的本机密钥。

    用这个地址的连接只认自己的密钥；或者连接已经换走，地址可能是从别人的文件来的，取到的
    又只是不分地址的那把。
    """
    rows = [
        raw for raw in owner.get("connections") or []
        if isinstance(raw, dict)
        and raw.get("connection_mode") != "local"
        and raw.get("provider") == provider
        and normalize_cloud_base_url(provider, str(raw.get("base_url") or "")) == base_url
    ]
    if rows:
        return any(raw.get("own_key_only") for raw in rows)
    return (
        base_url != normalize_cloud_base_url(provider, "")
        and get_api_key(provider, base_url) == get_api_key(provider, "")
    )


def _connection_report_name(raw: dict[str, Any], index: int, base_url: str) -> str:
    """回执里怎么称呼这条连接：连接名 → Base URL → 序号。

    只报数字（「有 2 个密钥没导出」）用户没法对照到界面上的哪一条，所以必须给个能
    定位的名字；连接没起名是常态，用它的地址兜底，再不行才用序号。
    """
    label = str(raw.get("label") or "").strip()
    if label:
        return label
    if base_url:
        return base_url
    return f"连接 {index + 1}"


def _connections_for_export(
    owner: dict[str, Any],
    *,
    role: str = "",
    get_api_key: ApiKeyGetter,
    get_scoped_api_key: ScopedApiKeyGetter,
    is_imported_api_key: ImportedApiKeyCheck,
    is_imported_scoped_api_key: ImportedScopedApiKeyCheck,
    include_api_key: bool,
    api_key_report: list[dict[str, str]] | None = None,
    payload: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Export a role's whole connection pool, not only its primary.

    The ``cloud`` block already describes entry 0, but a role can own several
    connections for failover and parallel spreading.  A bundle that carried
    only the primary would quietly halve the recipient's setup, which is
    exactly what a one-click whole-service bundle must not do.

    Ids are deliberately not exported: they scope the local key store, and
    reusing one machine's id on another would point at a key that is not there.
    The importing side mints a fresh id for every entry it adds and stores the
    entry's own ``api_key`` below under it.
    """
    entries: list[dict[str, Any]] = []
    for index, raw in enumerate(owner.get("connections") or []):
        if not isinstance(raw, dict):
            continue
        connection_mode = str(raw.get("connection_mode") or "cloud").strip() or "cloud"
        provider = str(raw.get("provider") or "").strip()
        base_url = _configured_base_url(raw.get("base_url"))
        entry: dict[str, Any] = {
            "label": str(raw.get("label") or "").strip(),
            "provider": provider,
            "model": str(raw.get("model") or "").strip(),
            "cloud_provider": str(raw.get("cloud_provider") or "").strip(),
            "cloud_model": str(raw.get("cloud_model") or "").strip(),
            "cloud_base_url": _configured_base_url(raw.get("cloud_base_url")),
            "cloud_api_mode": str(raw.get("cloud_api_mode") or "auto").strip() or "auto",
            "local_provider": str(raw.get("local_provider") or "").strip(),
            "local_model": str(raw.get("local_model") or "").strip(),
            "local_base_url": str(raw.get("local_base_url") or "").strip(),
            "follow_model": str(raw.get("follow_model") or "").strip(),
            "base_url": base_url,
            "api_mode": str(raw.get("api_mode") or "auto").strip() or "auto",
            "thinking": str(raw.get("thinking") or "auto").strip() or "auto",
            "connection_mode": connection_mode,
            "source_role": str(raw.get("source_role") or SOURCE_INDEPENDENT).strip(),
        }
        # 订阅连接仅导出非敏感结构（服务商、模型、并发上限）；绝不导出 OAuth 令牌、
        # subscription-auth 目录内容或本机账号标识/邮箱。
        if connection_mode == "subscription" or str(raw.get("sub_provider") or "").strip():
            entry["sub_provider"] = str(raw.get("sub_provider") or "").strip().lower()
            entry["sub_model"] = str(raw.get("sub_model") or "").strip()
            entry["sub_max_concurrency"] = clamp_int(
                raw.get("sub_max_concurrency"),
                minimum=SUBSCRIPTION_CONCURRENCY_MIN,
                maximum=SUBSCRIPTION_CONCURRENCY_MAX,
                fallback=SUBSCRIPTION_CONCURRENCY_DEFAULT,
            )
        if include_api_key:
            if connection_mode == "subscription":
                if api_key_report is not None:
                    api_key_report.append({
                        "kind": API_KEY_EXPORT_KIND_CONNECTION,
                        "role": role,
                        "role_label": role_label(role) if role else "",
                        "connection": _connection_report_name(raw, index, ""),
                        "provider": str(raw.get("sub_provider") or provider).strip(),
                        "status": API_KEY_EXPORT_SKIPPED_SUBSCRIPTION,
                    })
            else:
                api_key, status = _exportable_connection_key(
                    str(raw.get("id") or "").strip(),
                    provider,
                    base_url,
                    get_api_key=_no_key if raw.get("own_key_only") else get_api_key,
                    get_scoped_api_key=get_scoped_api_key,
                    is_imported_api_key=is_imported_api_key,
                    is_imported_scoped_api_key=is_imported_scoped_api_key,
                )
                if api_key:
                    entry["api_key"] = api_key
                source_role = _followed_role(raw, role)
                report_name = _connection_report_name(raw, index, base_url)
                if api_key_report is not None and source_role:
                    # 跟随的连接用的是来源那把密钥。上面查到的是它自己以前那个地址的
                    # 密钥，回执照那把说，会把用户自己填的密钥说成导入来的。
                    source_key, source_status = _followed_key_for_export(
                        payload or {},
                        source_role,
                        get_api_key=get_api_key,
                        get_scoped_api_key=get_scoped_api_key,
                        is_imported_api_key=is_imported_api_key,
                        is_imported_scoped_api_key=is_imported_scoped_api_key,
                    )
                    if api_key and api_key != source_key:
                        # 自己以前那把也随文件带走了，单列一行，不能悄悄带走。
                        api_key_report.append({
                            "kind": API_KEY_EXPORT_KIND_CONNECTION,
                            "role": role,
                            "role_label": role_label(role),
                            "connection": base_url or provider,
                            "provider": provider,
                            "status": status,
                        })
                    status = source_status
                    report_name = _connection_report_name(
                        raw, index, f"跟随{role_label(source_role)}"
                    )
                if api_key_report is not None:
                    api_key_report.append({
                        "kind": API_KEY_EXPORT_KIND_CONNECTION,
                        "role": role,
                        "role_label": role_label(role) if role else "",
                        "connection": report_name,
                        "provider": provider,
                        "status": status,
                    })
        entries.append(entry)
    return entries


def _followed_role(raw: dict[str, Any], role: str) -> str:
    """这条连接跟随哪个用途；不跟随（或存着已不合法的来源，按独立连接用）时返回空。"""
    if str(raw.get("connection_mode") or "").strip() != "follow":
        return ""
    source = normalize_source_role(role, str(raw.get("source_role") or "").strip())
    return "" if source == SOURCE_INDEPENDENT else source


def _followed_key_for_export(
    payload: dict[str, Any],
    source_role: str,
    **key_access: Any,
) -> tuple[str, str]:
    """跟随 ``source_role`` 的连接实际用的密钥和它的回执状态；来源也在跟随时接着往下找。"""
    seen: set[str] = set()
    while source_role not in seen:
        seen.add(source_role)
        owner = dict(payload.get(MODEL_PROFILE_SETTING_KEY_BY_ROLE.get(source_role, "")) or {})
        connections = owner.get("connections") or []
        primary = connections[0] if connections and isinstance(connections[0], dict) else {}
        following = _followed_role(primary, source_role)
        if following:
            source_role = following
            continue
        if str(primary.get("connection_mode") or "").strip() == "local":
            break
        return _primary_key_for_export(owner, **key_access)
    return "", API_KEY_EXPORT_MISSING


def _primary_key_for_export(
    owner: dict[str, Any],
    *,
    get_api_key: ApiKeyGetter,
    get_scoped_api_key: ScopedApiKeyGetter,
    is_imported_api_key: ImportedApiKeyCheck,
    is_imported_scoped_api_key: ImportedScopedApiKeyCheck,
) -> tuple[str, str]:
    """主用连接真正会被导出的那把 Key（导入来的已经在这里被过滤掉）和它的回执状态。

    导出文件的 ``cloud`` 块描述的就是连接池里的第 0 条（见 settings.py 的
    ``_sync_connection_pool``），所以它带的 Key 必须和那条连接的判定结果一致，
    否则会出现「连接列表里被扣下了、cloud 块里又漏出去」这种半拉子过滤。
    """
    connections = list(owner.get("connections") or [])
    primary = connections[0] if connections and isinstance(connections[0], dict) else {}
    if str(primary.get("connection_mode") or "").strip() == "subscription":
        return "", API_KEY_EXPORT_MISSING
    provider = str(owner.get("cloud_provider") or "").strip()
    base_url = normalize_cloud_base_url(
        provider,
        str(owner.get("cloud_base_url") or "").strip(),
    )
    if primary.get("connection_mode") == "local" and (provider, base_url) != (
        str(primary.get("cloud_provider") or "").strip(),
        normalize_cloud_base_url(provider, str(primary.get("cloud_base_url") or "").strip()),
    ):
        # 用途上记着的地址是别的连接留下的，这条连接以前填的云端密钥不能写到它旁边。
        return "", API_KEY_EXPORT_MISSING
    return _exportable_connection_key(
        str(primary.get("id") or "").strip(),
        provider,
        base_url,
        get_api_key=_no_key if primary.get("own_key_only") or _would_borrow(
            owner, provider, base_url, get_api_key
        ) else get_api_key,
        get_scoped_api_key=get_scoped_api_key,
        is_imported_api_key=is_imported_api_key,
        is_imported_scoped_api_key=is_imported_scoped_api_key,
    )


def _cloud_profile_for_export(
    owner: dict[str, Any],
    *,
    role: str = "",
    get_api_key: ApiKeyGetter,
    is_imported_api_key: ImportedApiKeyCheck,
    scoped_api_key: str = "",
    primary_key_exported: bool = False,
    include_api_key: bool,
    api_key_report: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    provider = str(owner.get("cloud_provider") or "").strip()
    profile: dict[str, Any] = {
        "provider": provider,
        "model": str(owner.get("cloud_model") or "").strip(),
        "base_url": _configured_base_url(owner.get("cloud_base_url")),
        "api_mode": str(owner.get("api_mode") or "auto").strip() or "auto",
        "provider_configs": _provider_configs_for_export(
            owner,
            role=role,
            get_api_key=get_api_key,
            is_imported_api_key=is_imported_api_key,
            include_api_key=include_api_key,
            api_key_report=api_key_report,
            primary_key_exported=primary_key_exported,
        ),
    }
    # The connection-scoped key is what the primary actually resolves, so it
    # outranks the provider-scoped store here.  ``scoped_api_key`` 已经由
    # ``_primary_key_for_export`` 做完来源过滤并含 provider 作用域的回退，
    # 这里不能再自己回退一次，否则被扣下的密钥会从这条路漏出去。
    api_key = scoped_api_key if include_api_key else ""
    if api_key:
        profile["api_key"] = api_key
    return profile


def _provider_configs_for_export(
    owner: dict[str, Any],
    *,
    role: str = "",
    get_api_key: ApiKeyGetter,
    is_imported_api_key: ImportedApiKeyCheck,
    include_api_key: bool,
    api_key_report: list[dict[str, str]] | None = None,
    primary_key_exported: bool = False,
) -> dict[str, dict[str, str]]:
    cloud_providers = set(CLOUD_ENGINES.values())
    provider_configs = dict(owner.get("cloud_provider_configs") or {})
    current_provider = str(owner.get("cloud_provider") or "").strip()
    if current_provider in cloud_providers:
        provider_configs.setdefault(
            current_provider,
            {
                "cloud_model": str(owner.get("cloud_model") or "").strip(),
                "cloud_base_url": str(owner.get("cloud_base_url") or "").strip(),
                "api_mode": str(owner.get("api_mode") or "auto").strip() or "auto",
            },
        )

    connections = owner.get("connections") or []
    primary = connections[0] if connections and isinstance(connections[0], dict) else {}
    follows = bool(_followed_role(primary, role))
    primary_base_url = normalize_cloud_base_url(
        current_provider, str(owner.get("cloud_base_url") or "").strip()
    )

    profiles: dict[str, dict[str, str]] = {}
    for provider, raw_config in sorted(provider_configs.items()):
        provider = str(provider or "").strip()
        if provider not in cloud_providers or not isinstance(raw_config, dict):
            continue
        base_url = normalize_cloud_base_url(
            provider,
            str(raw_config.get("cloud_base_url") or "").strip(),
        )
        entry = {
            "model": str(raw_config.get("cloud_model") or "").strip(),
            "base_url": _configured_base_url(raw_config.get("cloud_base_url")),
            "api_mode": str(raw_config.get("api_mode") or "auto").strip() or "auto",
        }
        # 这些是「这个角色记住的其他服务商配置」，同样要按来源过滤，否则一把导入来的
        # 密钥即使在连接列表里被扣下，也会从这条记忆里漏出去。它们不是界面上的连接，
        # 所以只在**被扣下**时进回执：全都列出来是噪音，一条都不列就成了「悄悄扣下」，
        # 而回执存在的意义就是不许有悄悄扣下的密钥。
        api_key = ""
        if include_api_key:
            api_key, status = _exportable_provider_key(
                provider,
                base_url,
                get_api_key=_no_key if _would_borrow(owner, provider, base_url, get_api_key) else get_api_key,
                is_imported_api_key=is_imported_api_key,
            )
            # 两种情况不进回执，文件里照样不写这把导入来的密钥：
            # 跟随其他用途时，这些记忆眼下用不到，界面上也没有地方重填；
            # 主用连接就在这个地址上、用的是自己填的那把，已经随文件带走了。
            irrelevant = follows or (
                primary_key_exported
                and provider == current_provider
                and base_url == primary_base_url
            )
            if (
                api_key_report is not None
                and status == API_KEY_EXPORT_WITHHELD_IMPORTED
                and not irrelevant
            ):
                api_key_report.append({
                    "kind": API_KEY_EXPORT_KIND_PROVIDER_MEMORY,
                    "role": role,
                    "role_label": role_label(role) if role else "",
                    "connection": base_url or provider,
                    "provider": provider,
                    "status": status,
                })
        if api_key:
            entry["api_key"] = api_key
        profiles[provider] = entry
    return profiles


def _local_profile_for_export(engine: dict[str, Any]) -> dict[str, str]:
    return {
        "provider": str(engine.get("local_provider") or "").strip(),
        "model": str(
            engine.get("local_model") or engine.get("ollama_model") or ""
        ).strip(),
        "base_url": str(engine.get("local_base_url") or "").strip(),
    }


def _throughput_profile_for_export(settings: AppSettings, role: str) -> dict[str, Any]:
    try:
        config = resolve_effective_model_config(settings, role, check_capability=False)
        throughput = get_model_throughput(settings, config)
    except Exception:
        return {}
    profile: dict[str, Any] = {
        "profile_key": throughput.profile_key,
        "concurrency": throughput.concurrency,
    }
    if throughput.batch_size is not None:
        profile["batch_size"] = throughput.batch_size
    return profile


def _effective_profile_for_export(
    settings: AppSettings,
    role: str,
) -> dict[str, Any]:
    """Describe the resolved configuration, never carrying a secret.

    The importer only reads keys from the ``cloud`` block, so a key here
    would be plaintext that no round-trip ever reads back.
    """
    try:
        config = resolve_effective_model_config(settings, role, check_capability=False)
    except Exception:
        return {}
    return {
        "mode": config.mode,
        "api_mode": config.api_mode,
        "provider": config.provider,
        "model": config.model,
        "base_url": config.base_url,
        "source_role": config.source_role,
        "follows": config.follows,
    }


def _parse_model_profiles(raw: dict[str, Any]) -> ImportedModelConfig:
    profiles_raw = raw.get("model_profiles")
    if not isinstance(profiles_raw, dict):
        raise ValueError("model_profiles must be a JSON object.")

    model_config: dict[str, dict[str, Any]] = {}
    scoped_api_keys: list[dict[str, str]] = []
    connection_api_keys: dict[str, dict[int, str]] = {}
    memory_api_keys: dict[str, dict[str, str]] = {}
    profile_throughputs: dict[str, dict[str, Any]] = {}

    def add_key(provider: str, base_url: str, api_key: str) -> str:
        """Collect one key; return it, or "" when it is not usable."""
        provider = str(provider or "").strip()
        if provider not in set(CLOUD_ENGINES.values()):
            return ""
        api_key = str(api_key or "").strip()
        if not api_key:
            return ""
        scoped_api_keys.append(
            {
                "provider": provider,
                "base_url": _configured_base_url(base_url),
                "api_key": api_key,
            }
        )
        return api_key

    def _first_present(mapping: dict[str, Any], *keys: str) -> tuple[bool, Any]:
        for key in keys:
            if key in mapping:
                return True, mapping[key]
        return False, None

    def cloud_values(
        profile: dict[str, Any], own_keys: dict[int, str], memory_keys: dict[str, str]
    ) -> dict[str, Any]:
        """Extract only fields that are explicitly present in ``cloud``.

        v3 configuration imports are merging imports.  In particular, a
        sparse file which names only ``source_role`` must not clear the
        recipient's remembered provider, model, Base URL, or provider history.
        """
        cloud = profile.get("cloud")
        if not isinstance(cloud, dict):
            return {}

        values: dict[str, Any] = {}
        has_provider, raw_provider = _first_present(cloud, "provider", "cloud_provider")
        provider = str(raw_provider or "").strip() if has_provider else ""
        if has_provider:
            values["cloud_provider"] = provider

        has_model, raw_model = _first_present(cloud, "model", "cloud_model")
        if has_model:
            values["cloud_model"] = str(raw_model or "").strip()

        has_base_url, raw_base_url = _first_present(cloud, "base_url", "cloud_base_url")
        base_url = str(raw_base_url or "").strip() if has_base_url else ""
        if has_base_url:
            values["cloud_base_url"] = _configured_base_url(base_url)
        has_api_mode, raw_api_mode = _first_present(cloud, "api_mode")
        if has_api_mode:
            values["api_mode"] = str(raw_api_mode or "auto").strip() or "auto"

        has_api_key, raw_api_key = _first_present(cloud, "api_key")
        if has_api_key:
            # ``cloud`` 块描述的就是主用连接（第 0 条）。
            if api_key := add_key(provider, base_url, str(raw_api_key or "")):
                own_keys[0] = api_key

        has_provider_configs, configs_raw = _first_present(
            cloud,
            "provider_configs",
            "cloud_provider_configs",
        )
        if has_provider_configs and isinstance(configs_raw, dict):
            provider_configs: dict[str, dict[str, str]] = {}
            for raw_provider, raw_config in configs_raw.items():
                config_provider = str(raw_provider or "").strip()
                if (
                    config_provider not in set(CLOUD_ENGINES.values())
                    or not isinstance(raw_config, dict)
                ):
                    continue
                entry: dict[str, str] = {}
                has_config_model, raw_config_model = _first_present(
                    raw_config,
                    "model",
                    "cloud_model",
                )
                if has_config_model:
                    entry["cloud_model"] = str(raw_config_model or "").strip()
                has_config_base, raw_config_base = _first_present(
                    raw_config,
                    "base_url",
                    "cloud_base_url",
                )
                config_base_url = str(raw_config_base or "").strip()
                if has_config_base:
                    entry["cloud_base_url"] = _configured_base_url(config_base_url)
                has_config_api_mode, raw_config_api_mode = _first_present(
                    raw_config, "api_mode"
                )
                if has_config_api_mode:
                    entry["api_mode"] = str(raw_config_api_mode or "auto").strip() or "auto"
                has_config_key, raw_config_key = _first_present(raw_config, "api_key")
                if has_config_key:
                    if api_key := add_key(config_provider, config_base_url, str(raw_config_key or "")):
                        memory_keys[config_provider] = api_key
                if entry:
                    provider_configs[config_provider] = entry
            if provider_configs:
                values["cloud_provider_configs"] = provider_configs
        return values

    def connection_values(
        profile: dict[str, Any], own_keys: dict[int, str]
    ) -> list[dict[str, Any]] | None:
        """Read a pool back, or ``None`` when the file does not describe one.

        Files written before pools were exported have no ``connections`` key at
        all; those must leave the reader's own pool alone rather than collapse
        it to a single entry.
        """
        raw_connections = profile.get("connections")
        if not isinstance(raw_connections, list):
            return None
        entries: list[dict[str, Any]] = []
        for raw in raw_connections:
            if not isinstance(raw, dict):
                continue
            connection_mode = str(raw.get("connection_mode") or "").strip()
            provider = str(raw.get("provider") or "").strip()
            base_url = str(raw.get("base_url") or "").strip()
            if "api_key" in raw and connection_mode != "subscription":
                if api_key := add_key(provider, base_url, str(raw.get("api_key") or "")):
                    own_keys[len(entries)] = api_key
            entry: dict[str, Any] = {
                "label": str(raw.get("label") or "").strip(),
                "provider": provider,
                "model": str(raw.get("model") or "").strip(),
                "cloud_provider": str(raw.get("cloud_provider") or "").strip(),
                "cloud_model": str(raw.get("cloud_model") or "").strip(),
                "cloud_base_url": _configured_base_url(raw.get("cloud_base_url")),
                "cloud_api_mode": str(raw.get("cloud_api_mode") or "auto").strip() or "auto",
                "local_provider": str(raw.get("local_provider") or "").strip(),
                "local_model": str(raw.get("local_model") or "").strip(),
                "local_base_url": str(raw.get("local_base_url") or "").strip(),
                "follow_model": str(raw.get("follow_model") or "").strip(),
                "base_url": "" if connection_mode == "subscription" else _configured_base_url(base_url),
                "api_mode": str(raw.get("api_mode") or "auto").strip() or "auto",
                "thinking": str(raw.get("thinking") or "auto").strip() or "auto",
                "connection_mode": connection_mode,
                "source_role": str(raw.get("source_role") or SOURCE_INDEPENDENT).strip(),
                "sub_provider": str(raw.get("sub_provider") or "").strip().lower(),
                "sub_model": str(raw.get("sub_model") or "").strip(),
                "sub_account_id": "",
                "sub_account_label": "",
                "sub_max_concurrency": clamp_int(
                    raw.get("sub_max_concurrency"),
                    minimum=SUBSCRIPTION_CONCURRENCY_MIN,
                    maximum=SUBSCRIPTION_CONCURRENCY_MAX,
                    fallback=SUBSCRIPTION_CONCURRENCY_DEFAULT,
                ),
            }
            entries.append(entry)
        return entries or None

    for profile_key, profile in profiles_raw.items():
        normalized_key = str(profile_key or "").strip()
        role = MODEL_PROFILE_ROLE_BY_KEY.get(normalized_key)
        if role is None and normalized_key == ROLE_IMAGE:
            role = ROLE_IMAGE
        if role is None or not isinstance(profile, dict):
            continue

        setting_key = MODEL_PROFILE_SETTING_KEY_BY_ROLE[role]
        # 池里的连接先读，``cloud`` 块后读：它描述的就是主用连接，以它为准。
        own_keys: dict[int, str] = {}
        connections = connection_values(profile, own_keys)
        memory_keys: dict[str, str] = {}
        values = cloud_values(profile, own_keys, memory_keys)
        if connections is not None:
            # A pool is a list, so this replaces rather than merges: the file
            # describes a complete pool, and appending would leave the reader
            # with both machines' connections mixed together.
            values["connections"] = connections
        # All four roles export mode/source_role/local, so all four have to read
        # them back.  Reading them per role is what keeps a round-trip lossless
        # now that translation can follow and the cleaner can run locally.
        if "mode" in profile:
            mode = str(profile.get("mode") or "").strip()
            if mode not in {"cloud", "local", "subscription"}:
                raise ValueError(f"{role} mode must be 'cloud', 'local', or 'subscription'.")
            values["mode"] = mode
        if "api_mode" in profile:
            values["api_mode"] = str(profile.get("api_mode") or "auto").strip() or "auto"
        local = profile.get("local")
        if isinstance(local, dict):
            has_local_provider, raw_local_provider = _first_present(local, "provider")
            if has_local_provider:
                values["local_provider"] = str(raw_local_provider or "").strip()
            has_local_model, raw_local_model = _first_present(local, "model")
            if has_local_model:
                values["local_model"] = str(raw_local_model or "").strip()
                if role == ROLE_TRANSLATION:
                    # Only the engine carries the pre-rename Ollama field.
                    values["ollama_model"] = values["local_model"]
            has_local_base, raw_local_base = _first_present(local, "base_url")
            if has_local_base:
                values["local_base_url"] = str(raw_local_base or "").strip()
        if "source_role" in profile:
            source_role = str(profile.get("source_role") or "").strip()
            values["source_role"] = (
                ROLE_IMAGE if source_role == "pdf_translation" else source_role
            )
        if isinstance(values.get("connections"), list) and values["connections"]:
            primary = values["connections"][0]
            # The role-wide fields remain a compatibility alias for entry 0.
            # Bundles written before row modes existed rely on this mapping.
            if "source_role" in values:
                primary["source_role"] = values["source_role"]
                primary["connection_mode"] = (
                    "follow" if values["source_role"] != SOURCE_INDEPENDENT
                    else str(values.get("mode") or primary.get("connection_mode") or "cloud")
                )
            elif "mode" in values and not primary.get("connection_mode"):
                primary["connection_mode"] = values["mode"]
        if values:
            model_config[setting_key] = values
            connection_api_keys[setting_key] = own_keys
            memory_api_keys[setting_key] = memory_keys

        throughput = profile.get("throughput")
        if isinstance(throughput, dict):
            profile_throughputs[role] = throughput

    if not model_config and not profile_throughputs and not scoped_api_keys:
        raise ValueError("No model configuration was found in the import.")
    return ImportedModelConfig(
        model_config=model_config,
        scoped_api_keys=scoped_api_keys,
        connection_api_keys=connection_api_keys,
        memory_api_keys=memory_api_keys,
        profile_throughputs=profile_throughputs,
    )
