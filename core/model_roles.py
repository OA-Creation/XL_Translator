"""Model-role configuration helpers.

The UI lets one compact configuration surface switch between translation,
deep TM cleaning, and PDF image generation.  This module keeps the follow
rules and effective access resolution in one place so task code does not need
to duplicate sidebar behavior.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace as dataclass_replace

from config import (
    DEFAULT_CLOUD_MODEL,
    DEFAULT_CLOUD_PROVIDER,
    DEFAULT_SUBSCRIPTION_PROVIDER,
    MODEL_ROLE_LABELS,
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_LIGHT_REVIEW,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    SUBSCRIPTION_CONCURRENCY_DEFAULT,
    SUBSCRIPTION_CONCURRENCY_MAX,
    SUBSCRIPTION_CONCURRENCY_MIN,
    normalize_cloud_base_url,
)
from core.subscription_gate import (
    SUBSCRIPTION_ALLOWED_ROLES as SUBSCRIPTION_ALLOWED_ROLES,
    role_supports_subscription,
)
from settings import (
    KEY_WITHHELD,
    _PROVIDER_DISPLAY_NAMES,
    SUBSCRIPTION_PROVIDER_DISPLAY_NAMES,
    AppSettings,
    EngineSettings,
    ModelConnection,
    ModelRoleSettings,
    api_key_scope,
    clamp_int,
    connection_key_scope,
    get_cloud_provider_config,
    get_connection_scoped_key,
    get_key,
    normalize_thinking_mode,
    set_cloud_provider_config,
)

SOURCE_INDEPENDENT = "independent"

MODEL_ROLE_CAPABILITIES = {
    ROLE_TRANSLATION: "text",
    ROLE_CLEANER: "text",
    ROLE_IMAGE: "image",
    ROLE_PDF_REVIEW: "vision_text",
    ROLE_LIGHT_REVIEW: "vision_text",
}

# 用户能配置的用途。pdf_review 不在其中：它没有自己的连接，用轻度复核或统一与复核的
# （见 core/light_review.py），也不能被别的用途跟随。
MODEL_ROLES = (
    ROLE_TRANSLATION,
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_LIGHT_REVIEW,
)

FOLLOW_SOURCE_LABELS = {
    SOURCE_INDEPENDENT: "独立配置",
    ROLE_TRANSLATION: "跟随文本翻译模型",
    ROLE_CLEANER: "跟随统一与复核模型",
    ROLE_IMAGE: "跟随图像翻译模型",
    ROLE_PDF_REVIEW: "跟随统一与复核模型",
}

# 报错里给用户看的能力说法；内部能力代码（text / image / vision_text）不出现在句子里。
CAPABILITY_LABELS = {
    "text": "翻译文字",
    "image": "生成图片",
    "vision_text": "看图审核",
}


def capability_label(capability: str) -> str:
    return CAPABILITY_LABELS.get(str(capability or ""), "所需功能")


def provider_display_name(provider: str) -> str:
    """服务商的显示名；用户句子里不出现 provider id（如 custom_openai）。"""
    value = str(provider or "").strip()
    if not value:
        return "未选择的服务商"
    if value in _PROVIDER_DISPLAY_NAMES:
        return _PROVIDER_DISPLAY_NAMES[value]
    return SUBSCRIPTION_PROVIDER_DISPLAY_NAMES.get(value.lower(), value)


def unsupported_capability_message(label: str, provider: str, capability: str) -> str:
    """「这家服务商的这项功能本软件还没接入」的统一人话。

    以前说成「X 不支持…」，可智谱、Anthropic 等都有能看图的模型，没接上的是本软件，
    不是对方。「自定义配置」可以填任何兼容 OpenAI 接口的地址，是现成的出路。
    """
    ability = capability_label(capability)
    return (
        f"{provider_display_name(provider)}的{ability}功能尚未接入本软件。"
        f"如需使用，请在设置中为{label}改用「自定义配置」，填写兼容 OpenAI 接口的地址。"
    )


# Only a text role can run against a local runner or an OAuth subscription
# account.  Image generation and image understanding stay cloud-only.
LOCAL_CAPABLE_CAPABILITIES = frozenset({"text"})
SUBSCRIPTION_CAPABLE_CAPABILITIES = frozenset({"text"})


class ModelRoleConfigError(ValueError):
    """Raised when a role configuration cannot be resolved."""


class ChainedModelFollowError(ModelRoleConfigError):
    """Raised when a role tries to follow a role that already follows another."""


class LocalModelFollowNotAllowedError(ModelRoleConfigError):
    """Raised when a cloud-only role tries to follow a local translation model."""


class SubscriptionModelFollowNotAllowedError(ModelRoleConfigError):
    """Raised when a cloud-only role tries to follow a subscription model."""


class ModelCapabilityError(ModelRoleConfigError):
    """Raised when a provider cannot satisfy a role's required capability."""


@dataclass(frozen=True)
class EffectiveModelConfig:
    role: str
    label: str
    capability: str
    mode: str
    provider: str
    model: str
    base_url: str
    api_key: str
    source_role: str = SOURCE_INDEPENDENT
    follows: bool = False
    availability_status: str = "unknown"
    availability_message: str = ""
    availability_signature: str = ""
    # Which pool entry produced this config, so a task can record and log the
    # connection it actually ran on rather than just "the role's connection".
    connection_id: str = ""
    connection_label: str = ""
    api_mode: str = "auto"
    thinking: str = "auto"
    sub_provider: str = ""
    sub_account_id: str = ""
    sub_account_label: str = ""
    sub_max_concurrency: int = SUBSCRIPTION_CONCURRENCY_DEFAULT
    # 没有密钥，也不许按地址借用别的（ModelConnection.own_key_only）。
    key_withheld: bool = False

    @property
    def engine_label(self) -> str:
        if self.mode == "local":
            return f"{self.provider}/{self.model}"
        return f"{self.provider}/{self.model}"


def role_label(role: str) -> str:
    return MODEL_ROLE_LABELS.get(role, str(role or "模型"))


def role_capability(role: str) -> str:
    return MODEL_ROLE_CAPABILITIES.get(role, "text")


def _connection_api_key(connection: ModelConnection, provider: str, base_url: str) -> str:
    """Resolve a connection's key, falling back to this module's get_key.

    The fallback deliberately goes through the module-level ``get_key`` so the
    provider/Base URL lookup stays one substitutable seam for callers and tests.
    """
    own_key = get_connection_scoped_key(connection.id, provider)
    return own_key or ("" if connection.own_key_only else get_key(provider, base_url))


def role_pool_owner(settings: AppSettings, role: str):
    """Return the settings object that owns one role's connection pool."""
    if role == ROLE_TRANSLATION:
        return settings.engine
    owner = get_role_settings(settings, role)
    if owner is None:
        raise ModelRoleConfigError(f"未知模型用途：{role}")
    return owner


def list_role_connections(settings: AppSettings, role: str) -> list[ModelConnection]:
    """Return one role's ordered pool.

    Entry 0 is the primary.  The pool always has at least one entry because
    the settings validator seeds it from the legacy single connection.

    This is the *owned* pool: the entries a panel edit would write to.  A role
    that follows another still owns a pool nobody dials, so callers that want
    the connections actually used must go through ``pool_role`` /
    ``list_effective_role_connections``.
    """
    return list(role_pool_owner(settings, role).connections or [])


def pool_role(settings: AppSettings, role: str) -> str:
    """Each role owns its pool, including entries that follow another role."""
    return role if role in MODEL_ROLE_LABELS else ROLE_TRANSLATION


def list_effective_role_connections(
    settings: AppSettings,
    role: str,
) -> list[ModelConnection]:
    """Return the role's selectable connections, with their stable own ids."""
    return list_role_connections(settings, role)


def find_role_connection(
    settings: AppSettings,
    role: str,
    connection_id: str = "",
) -> ModelConnection:
    """Return the requested pool entry, or the primary when unspecified.

    An unknown id falls back to the primary rather than raising: a pool entry
    can be removed while a task still holds its id, and degrading to the
    primary is safer than failing the task outright.
    """
    connections = list_role_connections(settings, role)
    if not connections:
        raise ModelRoleConfigError(f"{role_label(role)}没有可用的连接。")
    wanted = str(connection_id or "").strip()
    if wanted:
        for connection in connections:
            if connection.id == wanted:
                return connection
    return connections[0]


def _refresh_primary_from_legacy(settings: AppSettings, owner, role: str) -> None:
    """Honor older callers that still mutate role-wide fields in memory.

    API pool edits mirror both sides immediately.  Direct integrations may
    still set ``owner.cloud_model`` or ``owner.source_role`` and call the
    resolver without rebuilding AppSettings; keep that compatibility path.
    """
    primary = owner.connections[0]
    stored_source = str(owner.source_role or SOURCE_INDEPENDENT).strip()
    source = normalize_source_role(role, stored_source)
    if source != stored_source:
        _adopt_stored_source_endpoint(settings, role, stored_source)
        owner.source_role = source
    if source != SOURCE_INDEPENDENT:
        primary.connection_mode = "follow"
        primary.source_role = source
        primary.follow_model = str(owner.cloud_model or "").strip()
        primary.model = primary.follow_model
        primary.local_model = str(owner.local_model or "").strip()
        return
    if primary.connection_mode == "follow":
        primary.connection_mode = "cloud"
        primary.source_role = SOURCE_INDEPENDENT
    desired_mode = str(getattr(owner, "mode", "cloud") or "cloud")
    if desired_mode == "subscription":
        primary.connection_mode = "subscription"
        primary.sub_provider = (
            primary.sub_provider
            or (primary.provider.lower() if primary.provider and primary.provider != DEFAULT_CLOUD_PROVIDER else DEFAULT_SUBSCRIPTION_PROVIDER)
        )
        primary.provider = primary.sub_provider
        primary.sub_model = primary.sub_model or primary.model
        primary.model = primary.sub_model
        primary.base_url = ""
        return
    if desired_mode == "local":
        primary.connection_mode = "local"
        primary.provider = str(owner.local_provider or "ollama").strip()
        primary.model = str(owner.local_model or "").strip()
        primary.base_url = str(owner.local_base_url or "").strip()
        primary.local_provider = primary.provider
        primary.local_model = primary.model
        primary.local_base_url = primary.base_url
        return
    primary.connection_mode = "cloud"
    primary.provider = str(owner.cloud_provider or DEFAULT_CLOUD_PROVIDER).strip()
    primary.model = str(owner.cloud_model or "").strip()
    primary.base_url = str(owner.cloud_base_url or "").strip()
    primary.api_mode = str(owner.api_mode or "auto").strip()
    primary.cloud_provider = primary.provider
    primary.cloud_model = primary.model
    primary.cloud_base_url = primary.base_url
    primary.cloud_api_mode = primary.api_mode


def _keep_own_cloud_fields(owner, primary) -> None:
    """Make the role-wide cloud fields exactly this connection's, blanks included."""
    owner.cloud_provider = primary.cloud_provider
    owner.cloud_model = primary.cloud_model
    owner.cloud_base_url = primary.cloud_base_url
    # The per-provider stash outranks the flat fields inside the validator.
    set_cloud_provider_config(
        owner,
        owner.cloud_provider,
        cloud_model=owner.cloud_model,
        cloud_base_url=owner.cloud_base_url,
        api_mode=primary.cloud_api_mode,
    )


def _apply_remembered_cloud(owner, primary, known) -> None:
    """The cloud setup a local or subscription primary switches back to.

    Blanks are filled from what the role remembers, as long as that address is
    one of the user's own connections (``known``).  An address from an imported
    file stays out: this connection's key would be sent there.
    """
    provider = primary.cloud_provider
    stash = owner.cloud_provider_configs.get(provider) if provider else None
    remembered = (
        stash.cloud_base_url
        if stash and (stash.cloud_model or stash.cloud_base_url)
        else primary.cloud_base_url or owner.cloud_base_url
    )
    own = {""} | {
        normalize_cloud_base_url(provider, address)
        for address in ["", primary.cloud_base_url]
        + [
            row.cloud_base_url or row.base_url
            for row in known
            if not row.own_key_only and row.cloud_provider == provider
        ]
    }
    if provider and (primary.own_key_only or normalize_cloud_base_url(provider, remembered) not in own):
        _keep_own_cloud_fields(owner, primary)
        return
    owner.cloud_provider = provider or owner.cloud_provider
    owner.cloud_model = primary.cloud_model or owner.cloud_model
    owner.cloud_base_url = primary.cloud_base_url or owner.cloud_base_url


def _apply_primary_to_legacy_fields(owner, known=()) -> None:
    """Copy entry 0 onto the legacy single-connection fields.

    The settings validator syncs legacy fields *onto* entry 0, so any edit that
    changes which entry is primary has to push the new primary outwards first
    or the validator will put the old values straight back.  ``known`` are the
    connections there were before the edit, when it removes or replaces some.
    """
    primary = owner.connections[0]
    owner.source_role = (
        primary.source_role if primary.connection_mode == "follow" else SOURCE_INDEPENDENT
    )
    owner.mode = (
        primary.connection_mode
        if primary.connection_mode in {"local", "subscription"}
        else "cloud"
    )
    if primary.connection_mode == "local":
        owner.local_provider = primary.provider
        owner.local_model = primary.model
        owner.local_base_url = primary.base_url
        _apply_remembered_cloud(owner, primary, [*known, *owner.connections])
    elif primary.connection_mode == "subscription":
        # Preserve the role's remembered cloud/local fallback fields so switching
        # back or rolling back to v44 does not lose them.
        _apply_remembered_cloud(owner, primary, [*known, *owner.connections])
        if primary.local_provider:
            owner.local_provider = primary.local_provider
        if primary.local_base_url:
            owner.local_base_url = primary.local_base_url
    else:
        owner.cloud_provider = primary.cloud_provider or primary.provider
        owner.cloud_model = (
            primary.follow_model if primary.connection_mode == "follow" else primary.model
        )
        owner.cloud_base_url = primary.cloud_base_url or primary.base_url
        if primary.connection_mode == "follow" and primary.local_model:
            owner.local_model = primary.local_model
        if primary.local_provider:
            owner.local_provider = primary.local_provider
        if primary.local_base_url:
            owner.local_base_url = primary.local_base_url
        # The per-provider stash outranks the flat fields inside the validator.
        set_cloud_provider_config(
            owner,
            owner.cloud_provider,
            cloud_model=owner.cloud_model,
            cloud_base_url=owner.cloud_base_url,
            api_mode=primary.cloud_api_mode,
        )
    owner.availability_status = primary.availability_status
    owner.availability_message = primary.availability_message
    owner.availability_checked_at = primary.availability_checked_at
    owner.availability_signature = primary.availability_signature


def restore_primary_connection(owner, primary: ModelConnection) -> None:
    """Put ``primary`` back as entry 0 and make the role-wide fields its own.

    For merging two windows' edits, where the role-wide fields may describe the
    other window's primary.  A blank cloud address therefore stays blank here:
    borrowing the role's would send this connection's key to that address.
    """
    owner.connections[0] = primary
    _apply_primary_to_legacy_fields(owner)
    if primary.connection_mode in {"local", "subscription"} and primary.cloud_provider:
        _keep_own_cloud_fields(owner, primary)


def add_role_connection(
    settings: AppSettings,
    role: str,
    *,
    label: str = "",
    provider: str = "",
    model: str = "",
    base_url: str = "",
    api_mode: str = "auto",
    connection_mode: str = "cloud",
    source_role: str = SOURCE_INDEPENDENT,
    thinking: str = "auto",
    sub_provider: str = "",
    sub_account_id: str = "",
    sub_account_label: str = "",
    sub_max_concurrency: int = SUBSCRIPTION_CONCURRENCY_DEFAULT,
) -> ModelConnection:
    """Append a new entry to one role's pool and return it."""
    owner = role_pool_owner(settings, role)
    local = connection_mode == "local"
    subscription = connection_mode == "subscription"
    if subscription:
        own_sub_provider = (
            str(sub_provider or provider or DEFAULT_SUBSCRIPTION_PROVIDER).strip().lower()
            or DEFAULT_SUBSCRIPTION_PROVIDER
        )
        own_provider = own_sub_provider
        own_model = str(model or "").strip()
        own_base_url = ""
    else:
        own_sub_provider = str(sub_provider or "").strip().lower()
        own_provider = provider or (
            owner.local_provider if local else owner.cloud_provider
        )
        own_model = model or (
            owner.local_model if local else owner.cloud_model
        )
        if role == ROLE_LIGHT_REVIEW and connection_mode == "follow":
            own_model = model  # 留空就是连模型名一起跟随，不借主用连接的名字
        own_base_url = base_url or (owner.local_base_url if local else "")
    preserve_cloud = local or subscription
    connection = ModelConnection(
        label=label,
        provider=own_provider,
        model=own_model,
        base_url=own_base_url,
        api_mode=api_mode,
        thinking=normalize_thinking_mode(thinking),
        connection_mode=connection_mode,
        source_role=source_role,
        cloud_provider=(owner.cloud_provider if preserve_cloud else own_provider),
        cloud_model=(owner.cloud_model if preserve_cloud else own_model),
        cloud_base_url=(owner.cloud_base_url if preserve_cloud else own_base_url),
        cloud_api_mode=(owner.api_mode if preserve_cloud else api_mode),
        local_provider=(own_provider if local else owner.local_provider),
        local_model=(own_model if local else owner.local_model),
        local_base_url=(own_base_url if local else owner.local_base_url),
        sub_provider=own_sub_provider,
        sub_model=(own_model if subscription else ""),
        sub_account_id=str(sub_account_id or "").strip(),
        sub_account_label=str(sub_account_label or "").strip(),
        sub_max_concurrency=clamp_int(
            sub_max_concurrency,
            minimum=SUBSCRIPTION_CONCURRENCY_MIN,
            maximum=SUBSCRIPTION_CONCURRENCY_MAX,
            fallback=SUBSCRIPTION_CONCURRENCY_DEFAULT,
        ),
        follow_model=(own_model if connection_mode == "follow" else ""),
    )
    if connection_mode == "follow" and source_role != SOURCE_INDEPENDENT:
        try:
            if resolve_effective_model_config(settings, source_role).mode == "local":
                connection.local_model = connection.model
        except ModelRoleConfigError:
            pass
    owner.connections = [*owner.connections, connection]
    return connection


def _remember_connection_mode(connection: ModelConnection) -> None:
    """Capture the active endpoint before changing this row's mode."""
    if connection.connection_mode == "local":
        connection.local_provider = connection.provider
        connection.local_model = connection.model
        connection.local_base_url = connection.base_url
    elif connection.connection_mode == "subscription":
        connection.sub_provider = (
            connection.sub_provider or connection.provider or DEFAULT_SUBSCRIPTION_PROVIDER
        ).strip().lower()
        connection.provider = connection.sub_provider
        connection.sub_model = connection.model
        connection.base_url = ""
    elif connection.connection_mode == "follow":
        connection.follow_model = connection.model
        connection.cloud_provider = connection.provider
        connection.cloud_base_url = connection.base_url
        connection.cloud_api_mode = connection.api_mode
    else:
        connection.cloud_provider = connection.provider
        connection.cloud_model = connection.model
        connection.cloud_base_url = connection.base_url
        connection.cloud_api_mode = connection.api_mode


def _restore_connection_mode(connection: ModelConnection, owner, mode: str) -> None:
    """Restore this row's previous endpoint for the requested mode."""
    if mode == "local":
        connection.provider = connection.local_provider or owner.local_provider
        connection.model = connection.local_model or owner.local_model
        connection.base_url = (
            connection.local_base_url if connection.local_provider
            else owner.local_base_url
        )
    elif mode == "subscription":
        connection.sub_provider = (
            connection.sub_provider or DEFAULT_SUBSCRIPTION_PROVIDER
        ).strip().lower()
        connection.provider = connection.sub_provider
        connection.model = connection.sub_model
        connection.base_url = ""
    else:
        connection.provider = connection.cloud_provider or owner.cloud_provider
        connection.model = connection.cloud_model or owner.cloud_model
        connection.base_url = (
            connection.cloud_base_url if connection.cloud_provider
            else owner.cloud_base_url
        )
        connection.api_mode = connection.cloud_api_mode or owner.api_mode
        if mode == "follow":
            connection.model = connection.follow_model or connection.model
            connection.follow_model = connection.model
    connection.connection_mode = mode


def update_role_connection(
    settings: AppSettings,
    role: str,
    connection_id: str,
    *,
    label: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_mode: str | None = None,
    connection_mode: str | None = None,
    source_role: str | None = None,
    thinking: str | None = None,
    sub_provider: str | None = None,
    sub_account_id: str | None = None,
    sub_account_label: str | None = None,
    sub_max_concurrency: int | None = None,
) -> ModelConnection:
    """Edit one pool entry in place."""
    owner = role_pool_owner(settings, role)
    connection = find_role_connection(settings, role, connection_id)
    if connection.id != str(connection_id or "").strip():
        raise ModelRoleConfigError("找不到要修改的连接。")
    if label is not None:
        connection.label = str(label).strip()
    if thinking is not None:
        # 只影响模型答题前想不想，不换端点、不换模型，测试结论照旧有效。
        connection.thinking = normalize_thinking_mode(thinking)
    if sub_account_label is not None:
        connection.sub_account_label = str(sub_account_label).strip()
    if sub_max_concurrency is not None:
        connection.sub_max_concurrency = clamp_int(
            sub_max_concurrency,
            minimum=SUBSCRIPTION_CONCURRENCY_MIN,
            maximum=SUBSCRIPTION_CONCURRENCY_MAX,
            fallback=SUBSCRIPTION_CONCURRENCY_DEFAULT,
        )
    changed_endpoint = False
    if connection_mode is not None:
        mode = str(connection_mode).strip()
        if mode not in {"cloud", "local", "follow", "subscription"}:
            raise ModelRoleConfigError("未知连接方式。")
        if mode != connection.connection_mode:
            changed_endpoint = True
            _remember_connection_mode(connection)
            _restore_connection_mode(connection, owner, mode)
    if source_role is not None:
        source = str(source_role).strip() or SOURCE_INDEPENDENT
        if source != connection.source_role:
            changed_endpoint = True
        connection.source_role = source
    if connection.connection_mode != "follow":
        connection.source_role = SOURCE_INDEPENDENT
    elif connection.source_role == SOURCE_INDEPENDENT:
        raise ModelRoleConfigError("跟随连接必须选择来源。")
    if sub_provider is not None:
        normalized_vendor = str(sub_provider).strip().lower()
        if normalized_vendor != connection.sub_provider:
            changed_endpoint = True
        connection.sub_provider = normalized_vendor
        if connection.connection_mode == "subscription":
            connection.provider = normalized_vendor or DEFAULT_SUBSCRIPTION_PROVIDER
    if sub_account_id is not None:
        normalized_acct = str(sub_account_id).strip()
        if normalized_acct != connection.sub_account_id:
            changed_endpoint = True
        connection.sub_account_id = normalized_acct
    for field_name, value in (
        ("provider", provider),
        ("model", model),
        ("base_url", base_url),
        ("api_mode", api_mode),
    ):
        if value is None:
            continue
        if connection.connection_mode == "subscription" and field_name == "base_url":
            continue
        normalized = str(value).strip()
        if field_name == "provider" and connection.connection_mode == "subscription":
            normalized = normalized.lower() or DEFAULT_SUBSCRIPTION_PROVIDER
            if sub_provider is None:
                connection.sub_provider = normalized
        if field_name == "api_mode":
            from core.text_transport import normalize_api_mode
            normalized = normalize_api_mode(normalized)
        # 只在值真的变了时才作数。面板每次保存都会把这三个字段整份提交，按「传了就算改」
        # 判定的话，光改个连接名字都会把「测试通过」打回「未测试」。
        target_field = field_name
        if field_name == "model" and connection.connection_mode == "follow":
            target_field = "follow_model"
            try:
                if resolve_effective_model_config(
                    settings, connection.source_role
                ).mode == "local":
                    connection.local_model = normalized
            except ModelRoleConfigError:
                pass
        if normalized != getattr(connection, target_field):
            changed_endpoint = True
        setattr(connection, target_field, normalized)
        if target_field == "follow_model":
            connection.model = normalized
    _remember_connection_mode(connection)
    if changed_endpoint:
        # The endpoint moved, so any prior test result no longer describes it.
        connection.availability_status = "unknown"
        connection.availability_message = "当前配置尚未测试。"
        connection.availability_signature = ""
        connection.availability_checked_at = ""
    if owner.connections[0].id == connection.id:
        _apply_primary_to_legacy_fields(owner)
    return connection


def reset_role_connection_availability(
    settings: AppSettings,
    role: str,
    connection_id: str,
    *,
    message: str = "当前配置尚未测试。",
) -> bool:
    """把一条连接的测试结论打回「未测试」，返回是否真的动过。

    换密钥不改 provider / model / base_url，所以 ``update_role_connection`` 的
    值比对看不到任何变化，那条连接会顶着上一把密钥测出来的「测试通过」继续显示绿
    点，连提示语都还是旧的成功消息。密钥换了，上一次的结论就不再描述这条连接。
    """
    owner = role_pool_owner(settings, role)
    wanted = str(connection_id or "").strip()
    for connection in owner.connections:
        if connection.id != wanted:
            continue
        connection.availability_status = "unknown"
        connection.availability_message = message
        connection.availability_signature = ""
        connection.availability_checked_at = ""
        # 校验器是「owner 的旧字段 → entry 0」单向覆盖的，主用连接只改连接对象上的
        # 那几个字段，下次载入就被旧结论原样盖回来。
        if owner.connections and owner.connections[0].id == connection.id:
            _apply_primary_to_legacy_fields(owner)
        return True
    return False


def remove_role_connection(settings: AppSettings, role: str, connection_id: str) -> None:
    """Remove one pool entry; a role must keep at least one."""
    owner = role_pool_owner(settings, role)
    wanted = str(connection_id or "").strip()
    remaining = [conn for conn in owner.connections if conn.id != wanted]
    if len(remaining) == len(owner.connections):
        raise ModelRoleConfigError("找不到要删除的连接。")
    if not remaining:
        raise ModelRoleConfigError(f"{role_label(role)}至少要保留一条连接。")
    known, owner.connections = owner.connections, remaining
    _apply_primary_to_legacy_fields(owner, known)


def reorder_role_connections(
    settings: AppSettings,
    role: str,
    ordered_ids: list[str],
) -> None:
    """Reorder a pool; entry 0 becomes the new primary."""
    owner = role_pool_owner(settings, role)
    by_id = {conn.id: conn for conn in owner.connections}
    wanted = [str(value or "").strip() for value in ordered_ids]
    if sorted(wanted) != sorted(by_id):
        raise ModelRoleConfigError("排序必须包含且只包含当前的全部连接。")
    owner.connections = [by_id[connection_id] for connection_id in wanted]
    _apply_primary_to_legacy_fields(owner)


def get_role_settings(settings: AppSettings, role: str) -> ModelRoleSettings | None:
    if role == ROLE_CLEANER:
        return settings.cleaner_model_role
    if role == ROLE_IMAGE:
        return settings.image_model_role
    if role == ROLE_PDF_REVIEW:
        return settings.pdf_review_model_role
    if role == ROLE_LIGHT_REVIEW:
        return settings.light_review_model_role
    return None


def model_role_owner(settings: AppSettings, role: str):
    """Return the settings object that owns one role's test state.

    The translation role is stored on ``engine`` while the other roles have
    their own settings objects.  Keeping this mapping here prevents callers
    that construct a temporary text-engine settings copy from accidentally
    persisting its test result on the translation role.
    """
    if role == ROLE_TRANSLATION:
        return settings.engine
    owner = get_role_settings(settings, role)
    if owner is None:
        raise ModelRoleConfigError(f"未知模型用途：{role}")
    return owner


def reset_model_role_availability(
    settings: AppSettings,
    role: str,
    *,
    message: str = "当前配置尚未测试。",
) -> None:
    """Mark one role as requiring an explicit connectivity re-test."""
    owner = model_role_owner(settings, role)
    owner.availability_status = "unknown"
    owner.availability_message = str(message or "当前配置尚未测试。").strip()
    owner.availability_signature = ""
    owner.availability_checked_at = ""


def reset_all_model_role_availability(
    settings: AppSettings,
    *,
    message: str = "当前配置尚未测试。",
) -> None:
    """Reset every role's test state after a configuration import.

    逐页审核没有自己的连接，但它对同一批连接记着自己的看图结论，导入后也要清掉。
    """
    for role in (*MODEL_ROLES, ROLE_PDF_REVIEW):
        reset_model_role_availability(settings, role, message=message)


def record_model_role_availability(
    settings: AppSettings,
    role: str,
    *,
    ok: bool,
    message: str,
    signature: str | None = None,
    checked_at: str = "",
    connection_id: str = "",
) -> None:
    """Persist an explicit test result on the connection that was tested.

    Without ``connection_id`` the result belongs to the role's primary, whose
    fields the settings validator mirrors both ways.  With one, it belongs to
    that pool entry alone: a second connection must not inherit the primary's
    「测试通过」, and testing it must not overwrite the primary's verdict.
    """
    target = _availability_record_target(settings, role, connection_id)
    target.availability_status = "available" if ok else "unavailable"
    target.availability_message = str(message or "").strip()
    target.availability_signature = signature or model_config_signature(
        resolve_effective_model_config(settings, role, connection_id=connection_id)
    )
    target.availability_checked_at = str(checked_at or "").strip()


def save_model_role_availability(
    settings: AppSettings,
    role: str,
    *,
    ok: bool,
    message: str,
    signature: str | None = None,
    checked_at: str = "",
) -> None:
    """Record a verdict a real task reached, on its copy and in settings.json.

    A task runs on its own settings copy, so recording alone is forgotten on
    restart and the settings page keeps saying 「未测试」.  The file write goes
    through ``update_settings_atomically`` and only lands while the role's
    primary connection is still the configuration the task used: the user may
    have switched models mid-task, and that newer choice has not been tested.
    """
    from loguru import logger

    from settings import update_settings_atomically

    record_model_role_availability(
        settings,
        role,
        ok=ok,
        message=message,
        signature=signature,
        checked_at=checked_at,
    )
    recorded = _availability_record_target(settings, role, "")
    verdict_signature = recorded.availability_signature

    def update(current: AppSettings) -> bool:
        try:
            current_signature = model_config_signature(resolve_effective_model_config(current, role))
        except Exception:  # noqa: BLE001 - the role is broken now; nothing to stamp
            return False
        if current_signature != verdict_signature:
            return False
        record_model_role_availability(
            current,
            role,
            ok=ok,
            message=message,
            signature=verdict_signature,
            checked_at=checked_at,
        )
        return True

    try:
        update_settings_atomically(update)
    except Exception as exc:  # noqa: BLE001 - an unsaved verdict is simply re-learned next task
        logger.warning(f"[模型检测] {role} 的可用性结论未能存入设置：{exc}")


def amend_model_role_availability_message(
    settings: AppSettings,
    role: str,
    message: str,
    *,
    connection_id: str = "",
) -> None:
    """Replace the reason of a verdict just recorded, keeping its status and time."""
    target = _availability_record_target(settings, role, connection_id)
    target.availability_message = str(message or "").strip()


def _availability_record_target(settings: AppSettings, role: str, connection_id: str):
    """Return whichever object owns the test verdict for one connection."""
    owner = model_role_owner(settings, role)
    wanted = str(connection_id or "").strip()
    if not wanted:
        return owner
    # 跟随其他角色时，拨的虽然是来源的端点，验的却是**本角色自己的模型名**，结果只能
    # 记在自己身上：写到来源那条连接上，等于用清洗模型的测试结论覆盖翻译模型的结论，
    # 而且跟随角色自己那份状态（resolve_effective_model_config 的 follow 分支读的是
    # owner）永远也刷不新。几个角色默认跟随翻译，这条路径是常态而非边角。
    connections = list_role_connections(settings, role)
    if not connections or connections[0].id == wanted:
        return owner
    return next((conn for conn in connections if conn.id == wanted), owner)


def validate_all_model_roles(
    settings: AppSettings,
    *,
    strict_connection: tuple[str, str] | None = None,
    strict_independent: bool = False,
) -> dict[str, EffectiveModelConfig]:
    """Resolve all roles before saving a shared configuration edit.

    Structural errors (a follow chain or cycle) anywhere still reject the save:
    such a graph cannot be resolved at all.  A capability mismatch is different.
    A translation connection can be followed by the review role, so switching
    translation to a provider that cannot read images makes the *review* role
    unusable without the user touching it.  Rejecting the translation save for
    that left the user unable to change the one thing they asked to change, so
    only the connection named by ``strict_connection`` — the one the user is
    editing right now — is held to its capability.  Every other role keeps
    whatever problem it has; ``model_role_config_problem`` reports it and the
    panel shows that role as unavailable.

    ``strict_independent`` holds every connection with its own endpoint (not a
    follower) to its capability, for an import that sets all roles at once:
    what the file configures for a role directly must suit that role.
    """
    primary: dict[str, EffectiveModelConfig] = {}
    for role in MODEL_ROLES:
        for index, connection in enumerate(list_role_connections(settings, role)):
            config = resolve_effective_model_config(
                settings,
                role,
                connection_id=connection.id,
                check_capability=strict_independent and not _connection_follows(connection),
            )
            if index == 0:
                primary[role] = config
    if strict_connection is not None:
        strict_role, strict_id = strict_connection
        resolve_effective_model_config(settings, strict_role, connection_id=strict_id)
    return primary


def _connection_follows(connection: ModelConnection) -> bool:
    return str(connection.connection_mode or "") == "follow"


def model_role_config_problem(
    settings: AppSettings,
    role: str,
    connection_id: str = "",
) -> str:
    """Why one connection cannot serve its role right now, or ``""``.

    Only capability problems are reported here (the provider cannot do what the
    role needs, or a cloud-only role follows a local model).  They can arise
    from another role's edit, so they are persisted and shown rather than
    blocking that edit.  Structural errors still raise.
    """
    try:
        resolve_effective_model_config(settings, role, connection_id=connection_id)
    except (
        ModelCapabilityError,
        LocalModelFollowNotAllowedError,
        SubscriptionModelFollowNotAllowedError,
    ) as exc:
        return str(exc).strip()
    return ""


def role_source_role(settings: AppSettings, role: str) -> str:
    """Return one role's stored follow source, for any role (pdf_review included).

    Translation keeps its configuration on ``engine`` rather than in a
    ``ModelRoleSettings``, so callers that reason about the follow graph need
    this instead of ``get_role_settings``, which returns ``None`` for it.
    """
    if role == ROLE_TRANSLATION:
        return str(settings.engine.source_role or SOURCE_INDEPENDENT).strip()
    role_settings = get_role_settings(settings, role)
    if role_settings is None:
        return SOURCE_INDEPENDENT
    return str(role_settings.source_role or SOURCE_INDEPENDENT).strip()


# 完全不参与跟随的角色：两个方向都禁。图像生成模型是特殊的一档——它出图，
# 不做文本，也读不了图。让它借别人的端点，或让别人借它的端点，总有一方会落在
# 一个服务不了自己的服务器上。跟随共用的是服务商 / Base URL / 密钥，正好是决定
# 「这台服务器能干什么」的那三样，所以只能把这个角色整个摘出去，而不是靠能力校验
# 事后拦截。这是全模块唯一一处按 role 名写死跟随规则的地方。
FOLLOW_ISOLATED_ROLES = frozenset({ROLE_IMAGE})


def allowed_source_roles(
    role: str,
    settings: AppSettings | None = None,
) -> list[str]:
    """Return the follow sources a role may select.

    Any role may follow any *other* role, except the roles in
    ``FOLLOW_ISOLATED_ROLES``: those can neither follow nor be followed, so they
    drop out of both the asking side and the candidate side.  Chains stay
    banned, so with ``settings`` the answer narrows further to the roles that
    are currently independent — those are the only ones that can legally be
    followed right now.
    """
    if role in FOLLOW_ISOLATED_ROLES:
        return [SOURCE_INDEPENDENT]
    if role == ROLE_LIGHT_REVIEW:
        # 轻度复核只跟随文本翻译，跟随关系永远合法：文本翻译自己又跟随统一与复核时，
        # 沿着它走到底（见 resolve_effective_model_config），不算链式跟随。
        return [SOURCE_INDEPENDENT, ROLE_TRANSLATION]
    candidates = [
        item
        for item in MODEL_ROLES
        if item not in {role, ROLE_LIGHT_REVIEW} and item not in FOLLOW_ISOLATED_ROLES
    ]
    if settings is not None:
        candidates = [
            item
            for item in candidates
            # 用规范化后的值判断：一条已经不合法的跟随（比如跟随了图像角色）读出来
            # 就是独立配置，按存下来的原值算会把一个实际独立的角色排除在候选之外。
            if normalize_source_role(item, role_source_role(settings, item))
            == SOURCE_INDEPENDENT
        ]
    return [SOURCE_INDEPENDENT, *candidates]


def _follow_rejection_message(role: str, source: str) -> str:
    isolated = role if role in FOLLOW_ISOLATED_ROLES else source
    if isolated in FOLLOW_ISOLATED_ROLES:
        return (
            f"{role_label(isolated)}只能独立配置，不能与其他用途共用连接。\n原因："
            "图像生成模型无法用于译文审核或文本翻译，"
            "共用连接会导致其中一方被发送到无法处理该请求的服务器。"
        )
    return f"{role_label(role)}不能跟随{role_label(source)}，请改为独立配置。"


def normalize_source_role(
    role: str,
    source_role: str,
    *,
    strict: bool = False,
) -> str:
    """Resolve one role's stored follow source into a usable value.

    Read paths (the default, ``strict=False``) must never raise: a settings file
    written by an older version can name a follow that today's rules forbid, and
    an exception on every read would mean the app cannot start — the one outcome
    the compatibility rule forbids.  An illegal source therefore degrades to
    独立配置, which is exactly how it will behave from now on.

    Write paths pass ``strict=True``: when the *user* is choosing this
    combination right now, silently storing something else would be a lie, so
    the choice is rejected with a message that says why.
    """
    source = str(source_role or SOURCE_INDEPENDENT).strip()
    if source == SOURCE_INDEPENDENT:
        return SOURCE_INDEPENDENT
    if source == role:
        if not strict:
            return SOURCE_INDEPENDENT
        raise ChainedModelFollowError(
            f"{role_label(role)}不能跟随自己，请选择其他角色或独立配置。"
        )
    if source not in allowed_source_roles(role):
        if not strict:
            return SOURCE_INDEPENDENT
        raise ChainedModelFollowError(_follow_rejection_message(role, source))
    return source


def source_label(source_role: str) -> str:
    return FOLLOW_SOURCE_LABELS.get(source_role, FOLLOW_SOURCE_LABELS[SOURCE_INDEPENDENT])


def _role_model_name(role_settings: ModelRoleSettings, role: str) -> str:
    model = str(role_settings.cloud_model or "").strip()
    if model:
        return model
    if role in {ROLE_IMAGE, ROLE_PDF_REVIEW, ROLE_LIGHT_REVIEW}:
        return ""
    return DEFAULT_CLOUD_MODEL


def _own_model_name(settings: AppSettings, role: str, mode: str) -> str:
    """Return the model name a role contributes itself.

    Following shares the provider, endpoint and key but never the model name:
    a cleaning or image role reusing a translation connection still runs its
    own model against it.
    """
    if role == ROLE_TRANSLATION:
        if mode == "local":
            return str(
                settings.engine.local_model or settings.engine.ollama_model or ""
            ).strip()
        return str(settings.engine.cloud_model or DEFAULT_CLOUD_MODEL).strip()
    role_settings = get_role_settings(settings, role)
    if role_settings is None:
        raise ModelRoleConfigError(f"未知模型用途：{role}")
    if mode == "local":
        return str(role_settings.local_model or "").strip()
    return _role_model_name(role_settings, role)


def _hash_secret(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def model_config_signature(config: EffectiveModelConfig) -> str:
    if config.mode == "subscription":
        return "|".join(
            [
                config.role,
                config.capability,
                config.mode,
                config.sub_provider or config.provider,
                config.model,
                config.sub_account_id,
            ]
        )
    return "|".join(
        [
            config.role,
            config.capability,
            config.mode,
            config.provider,
            config.model,
            config.base_url.rstrip("/"),
            config.api_mode,
            _hash_secret(config.api_key),
        ]
    )


def image_model_signature(settings: AppSettings, connection_id: str = "") -> str:
    return model_config_signature(
        resolve_effective_model_config(settings, ROLE_IMAGE, connection_id=connection_id)
    )


def pdf_review_model_signature(settings: AppSettings, connection_id: str = "") -> str:
    return model_config_signature(
        resolve_effective_model_config(
            settings,
            ROLE_PDF_REVIEW,
            connection_id=connection_id,
        )
    )


def provider_supports_capability(provider: str, capability: str) -> bool:
    """看图、出图是否已接入由统一的图片请求模块判断（core.image_requests）。"""
    from core.image_requests import supports_image_generation, supports_vision

    provider_value = str(provider or "").strip()
    if capability == "image":
        return supports_image_generation(provider_value)
    if capability == "vision_text":
        return supports_vision(provider_value)
    return provider_value in {
        "claude",
        "openai",
        "custom_openai",
        "zhipu",
        "dashscope",
        "volcengine",
        "kimi",
        "minimax",
        "tencent",
        "qianfan",
        "siliconflow",
        "lanyi",
        "deepseek",
        "xiaomi",
    }


def validate_model_capability(config: EffectiveModelConfig) -> None:
    """Reject a role/provider combination before a task or test can start.

    Model names are intentionally not treated as a capability guarantee.  The
    provider allow-list is the early, deterministic guard; the role-specific
    connectivity test remains the authoritative protocol check.
    """
    if config.mode == "local" and config.capability != "text":
        raise ModelCapabilityError(
            f"{config.label}只能使用云端模型（需要{capability_label(config.capability)}），不能使用本地模型。"
        )
    if config.mode == "subscription" and (
        config.capability not in SUBSCRIPTION_CAPABLE_CAPABILITIES
        or not role_supports_subscription(config.role)
    ):
        raise ModelCapabilityError(
            f"{config.label}只能使用云端 API（需要{capability_label(config.capability)}），不能使用订阅账号。"
        )
    if config.mode == "cloud" and not provider_supports_capability(
        config.provider,
        config.capability,
    ):
        raise ModelCapabilityError(
            unsupported_capability_message(config.label, config.provider, config.capability)
        )


def _availability_for_config(
    config: EffectiveModelConfig,
    role_settings: EngineSettings | ModelRoleSettings | ModelConnection | None,
) -> EffectiveModelConfig:
    if role_settings is None:
        return config
    current_signature = model_config_signature(config)
    if role_settings.availability_signature != current_signature:
        return dataclass_replace(
            config,
            availability_status="unknown",
            availability_message="当前配置尚未测试。",
            availability_signature=current_signature,
        )
    return dataclass_replace(
        config,
        availability_status=str(role_settings.availability_status or "unknown"),
        availability_message=str(role_settings.availability_message or ""),
        availability_signature=current_signature,
    )


def review_role_in_use(settings: AppSettings) -> str:
    """逐页审核这份设置里用的是哪一组连接：轻度复核，还是统一与复核。"""
    light_ids = {conn.id for conn in settings.light_review_model_role.connections or []}
    review = settings.pdf_review_model_role.connections or []
    return ROLE_LIGHT_REVIEW if review and review[0].id in light_ids else ROLE_CLEANER


def connection_fits_role(settings: AppSettings, role: str, connection_id: str) -> bool:
    """这条连接能不能用在这个用途上（只看种类：本地、订阅、服务商支不支持）。"""
    try:
        resolve_effective_model_config(settings, role, connection_id=connection_id)
    except ModelRoleConfigError:
        return False
    return True


def resolve_effective_model_config(
    settings: AppSettings,
    role: str,
    *,
    connection_id: str = "",
    check_capability: bool = True,
    _seen: tuple[str, ...] = (),
) -> EffectiveModelConfig:
    """Resolve one role's effective connection.

    ``connection_id`` selects a pool entry; omitting it resolves the primary,
    which is mirrored onto the legacy fields and therefore behaves exactly as
    it did before pools existed.

    ``check_capability=False`` skips the capability guard (provider cannot do
    what the role needs, cloud-only role following a local model) and returns
    the configuration as stored.  Save paths and the settings panel use it so
    a role made unusable by another role's edit can still be described;
    anything that is about to dial must keep the default.
    """
    normalized_role = role if role in MODEL_ROLE_LABELS else ROLE_TRANSLATION
    if normalized_role in _seen:
        raise ChainedModelFollowError("模型配置来源存在循环，请改为独立配置。")

    # Select this role's own row first.  A following row borrows only the
    # source primary's endpoint and credential; its model and id stay its own.
    owner = model_role_owner(settings, normalized_role)
    capability = role_capability(normalized_role)
    label = role_label(review_role_in_use(settings) if normalized_role == ROLE_PDF_REVIEW else normalized_role)
    connection = find_role_connection(settings, normalized_role, connection_id)
    is_primary = connection.id == list_role_connections(settings, normalized_role)[0].id
    if is_primary:
        _refresh_primary_from_legacy(settings, owner, normalized_role)
    availability_source = owner if is_primary else connection
    mode = connection.connection_mode or "cloud"
    stored_source = connection.source_role if mode == "follow" else SOURCE_INDEPENDENT
    source = normalize_source_role(normalized_role, stored_source)
    if mode == "follow" and source == SOURCE_INDEPENDENT:
        # Older invalid combinations remain readable as the row's own endpoint.
        mode = "cloud"

    if mode == "follow":
        # 来源自己那条跟随也要按规范化后的值看：它如果跟随的是一个已经不合法的角色，
        # 读出来就是独立配置，按存下来的原值算会把一份能用的配置报成链式跟随。
        # 轻度复核（和用着它的逐页审核）跟随文本翻译时例外：没设置过也得一直能用。
        through_translation = source == ROLE_TRANSLATION and normalized_role in {
            ROLE_LIGHT_REVIEW, ROLE_PDF_REVIEW,
        }
        if not through_translation and normalize_source_role(
            source, role_source_role(settings, source)
        ) != SOURCE_INDEPENDENT:
            raise ChainedModelFollowError(
                f"{role_label(normalized_role)}不能跟随已经跟随其他模型的{role_label(source)}，"
                "请直接选择最终来源。"
            )
        # The pool entry belongs to the source, so the id has to be resolved
        # against the source's pool; an id this role no longer matches degrades
        # to the source's primary, which is what following has always meant.
        source_config = resolve_effective_model_config(
            settings,
            source,
            check_capability=check_capability,
            _seen=(*_seen, normalized_role),
        )
        if (
            check_capability
            and source_config.mode == "local"
            and capability not in LOCAL_CAPABLE_CAPABILITIES
        ):
            raise LocalModelFollowNotAllowedError(
                _local_follow_not_allowed_message(normalized_role, source),
            )
        if (
            check_capability
            and source_config.mode == "subscription"
            and (
                capability not in SUBSCRIPTION_CAPABLE_CAPABILITIES
                or not role_supports_subscription(normalized_role)
            )
        ):
            raise SubscriptionModelFollowNotAllowedError(
                _subscription_follow_not_allowed_message(normalized_role, source),
            )
        config = EffectiveModelConfig(
            role=normalized_role,
            label=label,
            capability=capability,
            # Following a local runner or subscription is legal for a text role,
            # so the mode comes from the source rather than being pinned to cloud.
            mode=source_config.mode,
            provider=source_config.provider,
            model=(
                (connection.local_model or connection.model)
                if source_config.mode == "local"
                else (connection.follow_model or connection.model)
                if source_config.mode == "subscription"
                else connection.model
            ) or (
                # 只有轻度复核连模型名一起跟随；这条连接自己填了名字就用自己的。
                source_config.model
                if normalized_role == ROLE_LIGHT_REVIEW
                else _own_model_name(settings, normalized_role, source_config.mode)
            ),
            base_url=source_config.base_url,
            api_mode=source_config.api_mode,
            thinking=source_config.thinking,
            api_key=source_config.api_key,
            key_withheld=source_config.key_withheld,
            sub_provider=source_config.sub_provider,
            sub_account_id=source_config.sub_account_id,
            sub_account_label=source_config.sub_account_label,
            sub_max_concurrency=source_config.sub_max_concurrency,
            # Report the connection actually dialed rather than an entry from
            # this role's own idle pool, which is what made the panel label a
            # followed connection with a stale name.
            connection_id=connection.id,
            connection_label=connection.display_label,
            source_role=source,
            follows=True,
            availability_status=availability_source.availability_status,
            availability_message=availability_source.availability_message,
            availability_signature=availability_source.availability_signature,
        )
        if check_capability:
            validate_model_capability(config)
        return _availability_for_config(config, availability_source)

    if mode == "subscription":
        sub_vendor = (
            connection.sub_provider
            or (connection.provider.lower() if connection.provider and connection.provider != DEFAULT_CLOUD_PROVIDER else DEFAULT_SUBSCRIPTION_PROVIDER)
        )
        config = EffectiveModelConfig(
            role=normalized_role,
            label=label,
            capability=capability,
            mode="subscription",
            provider=sub_vendor,
            model=connection.sub_model or connection.model,
            base_url="",
            api_key="",
            thinking=connection.thinking,
            sub_provider=sub_vendor,
            sub_account_id=connection.sub_account_id,
            sub_account_label=connection.sub_account_label,
            sub_max_concurrency=connection.sub_max_concurrency,
            connection_id=connection.id,
            connection_label=connection.display_label,
            source_role=SOURCE_INDEPENDENT,
            follows=False,
            availability_status=availability_source.availability_status,
            availability_message=availability_source.availability_message,
            availability_signature=availability_source.availability_signature,
        )
        if check_capability:
            validate_model_capability(config)
        return _availability_for_config(config, availability_source)

    if mode == "local":
        config = EffectiveModelConfig(
            role=normalized_role,
            label=label,
            capability=capability,
            mode="local",
            provider=connection.provider or str(getattr(owner, "local_provider", "") or "ollama").strip(),
            model=connection.model or _own_model_name(settings, normalized_role, "local"),
            base_url=connection.base_url or str(getattr(owner, "local_base_url", "") or "").strip(),
            api_key="",
            connection_id=connection.id,
            connection_label=connection.display_label,
            source_role=SOURCE_INDEPENDENT,
            follows=False,
            availability_status=availability_source.availability_status,
            availability_message=availability_source.availability_message,
            availability_signature=availability_source.availability_signature,
        )
        if check_capability:
            validate_model_capability(config)
        return _availability_for_config(config, availability_source)

    # 主连接的测试结果镜像在 owner 上（校验器双向同步），其余连接各记各的：
    # 读错了这一处，新加的连接就会挂着主连接的「测试通过」。
    provider = connection.provider or DEFAULT_CLOUD_PROVIDER
    # The primary also has a legacy per-provider memory. Older settings may
    # store a different protocol or endpoint there than in the pool row; the
    # previous release dialed the provider memory, so keep that precedence.
    provider_config = get_cloud_provider_config(owner, provider) if is_primary else None
    model = (
        provider_config.cloud_model if provider_config and provider_config.cloud_model
        else connection.model or _own_model_name(settings, normalized_role, "cloud")
    )
    base_url = provider_config.cloud_base_url if provider_config else connection.base_url
    api_key = _connection_api_key(connection, provider, base_url)
    config = EffectiveModelConfig(
        role=normalized_role,
        label=label,
        capability=capability,
        mode="cloud",
        provider=provider,
        model=model,
        base_url=base_url,
        api_mode=provider_config.api_mode if provider_config else connection.api_mode,
        thinking=connection.thinking,
        api_key=api_key,
        key_withheld=connection.own_key_only and not api_key,
        connection_id=connection.id,
        connection_label=connection.display_label,
        source_role=SOURCE_INDEPENDENT,
        follows=False,
        availability_status=availability_source.availability_status,
        availability_message=availability_source.availability_message,
        availability_signature=availability_source.availability_signature,
    )
    if check_capability:
        validate_model_capability(config)
    return _availability_for_config(config, availability_source)


def _adopt_stored_source_endpoint(
    settings: AppSettings,
    role: str,
    stored_source: str,
    _seen: tuple[str, ...] = (),
) -> None:
    """把跟随时实际在用的端点固化到本角色自己的配置上。

    降级只解决「跟随谁」，不解决「往哪拨号」。跟随期间 provider / Base URL 全部来自
    来源，本角色自己那两份字段停在设置文件第一次迁移时抄过去的值上，用户后来换过
    服务商的话它就是错的——直接降级会让面板显示一份用户从来没配过的端点，PDF 翻译
    照着它拨号会打到另一家服务上。模型名不受影响：跟随从来不共用模型名，本角色自己
    那份一直都在。

    密钥抄不过来：主用连接的密钥存在 ``conn::<id>`` 作用域下，属于来源那条连接。
    端点抄过来之后本角色会按 provider + Base URL 作用域回落找密钥，找不到就得用户
    在面板上重填一次——这一步在界面上是看得见的（未配置密钥 + 未测试），不会静默失败。
    """
    if stored_source == role or stored_source not in MODEL_ROLE_LABELS:
        return
    try:
        source_config = resolve_effective_model_config(
            settings,
            stored_source,
            _seen=(*_seen, role),
        )
    except Exception:  # noqa: BLE001 - 抄不到就保留本角色自己那份，绝不因此读不出配置
        return
    if source_config.mode != "cloud":
        return
    provider = str(source_config.provider or "").strip()
    if not provider:
        return
    owner = model_role_owner(settings, role)
    if (
        str(owner.cloud_provider or "").strip() == provider
        and str(owner.cloud_base_url or "").strip() == source_config.base_url
    ):
        return
    owner.cloud_provider = provider
    set_cloud_provider_config(
        owner,
        provider,
        # 本角色自己的模型名跟着换到新服务商名下：跟随期间它就是配着在来源那台服务器
        # 上跑的，换个 key 存反而等于把它丢了。
        cloud_model=str(owner.cloud_model or "").strip(),
        cloud_base_url=source_config.base_url,
        api_mode=source_config.api_mode,
    )
    connections = list(owner.connections or [])
    if connections:
        primary = connections[0]
        primary.provider = owner.cloud_provider
        primary.model = owner.cloud_model
        primary.base_url = owner.cloud_base_url
        primary.availability_status = "unknown"
        primary.availability_message = "当前配置尚未测试。"
        primary.availability_signature = ""
        primary.availability_checked_at = ""
    # 端点变了，上一次的测试结论不再描述它。
    reset_model_role_availability(settings, role)


def _subscription_follow_not_allowed_message(role: str, source_role: str = "") -> str:
    role_name = role_label(role)
    reason = {
        ROLE_IMAGE: "图像翻译仅支持云端 API，不支持订阅账号。",
        ROLE_PDF_REVIEW: "逐页审核需要能看图的云端模型，不支持订阅账号。",
        ROLE_LIGHT_REVIEW: "轻度复核需要能识别图片的云端模型，不支持订阅账号。",
    }.get(role, f"{role_name}不支持订阅账号。")
    source_name = role_label(source_role) if source_role else "跟随来源"
    return (
        f"跟随来源不可用：{source_name}当前是订阅账号，请改为独立云端配置。"
        f"\n原因：{reason}"
    )


def _local_follow_not_allowed_message(role: str, source_role: str = "") -> str:
    role_name = role_label(role)
    reason = {
        ROLE_CLEANER: "统一与复核需要云端文本模型。",
        ROLE_IMAGE: "图像翻译需要支持图片生成的云端模型。",
        ROLE_PDF_REVIEW: "逐页审核需要能看图的云端模型。",
        ROLE_LIGHT_REVIEW: "轻度复核需要能识别图片的云端模型。",
    }.get(role, f"{role_name}只支持云端模型。")
    source_name = role_label(source_role) if source_role else "跟随来源"
    return (
        f"跟随来源不可用：{source_name}当前是本地模型，请改为独立云端配置。"
        f"\n原因：{reason}"
    )


def connection_key_overrides(config: EffectiveModelConfig) -> dict[str, str]:
    """Pin one resolved connection's key onto the scopes ``get_key`` will try.

    A pool connection's key is stored under ``conn::<id>``, which nothing built
    from a settings copy can find: engines and the connectivity probes only know
    a provider and a Base URL, so they call ``get_key(provider, base_url)`` and
    land on whatever that scope happens to hold — the primary's key, or nothing
    at all.  Handing the already-resolved key back through
    ``provider_key_overrides`` is how the task runners solve the same problem
    (see ``core.model_api_identity``); this is that mapping for one connection.
    """
    if getattr(config, "mode", "") != "cloud":
        return {}
    api_key = str(config.api_key or "").strip()
    if not api_key and config.key_withheld:
        api_key = KEY_WITHHELD
    if not api_key:
        return {}
    overrides: dict[str, str] = {}
    scope = connection_key_scope(config.connection_id)
    if scope and api_key != KEY_WITHHELD:
        overrides[scope] = api_key
    normalized_base_url = normalize_cloud_base_url(config.provider, config.base_url)
    for base_url in (normalized_base_url, config.base_url):
        provider_scope = api_key_scope(config.provider, base_url)
        if provider_scope:
            overrides.setdefault(provider_scope, api_key)
    return overrides


def settings_for_text_role(
    settings: AppSettings,
    role: str,
    *,
    connection_id: str = "",
) -> AppSettings:
    config = resolve_effective_model_config(settings, role, connection_id=connection_id)
    copy_settings = settings.model_copy(deep=True)
    copy_settings._runtime_model_role = role
    copy_settings._runtime_thinking = config.thinking
    copy_settings._runtime_key_withheld = config.key_withheld
    if config.mode == "subscription":
        copy_settings.engine.mode = "subscription"
        if copy_settings.engine.connections:
            primary = copy_settings.engine.connections[0]
            primary.id = config.connection_id
            primary.connection_mode = "subscription"
            primary.source_role = SOURCE_INDEPENDENT
            primary.provider = config.sub_provider or config.provider
            primary.model = config.model
            primary.base_url = ""
            primary.sub_provider = config.sub_provider or config.provider
            primary.sub_model = config.model
            primary.sub_account_id = config.sub_account_id
            primary.sub_account_label = config.sub_account_label
            primary.sub_max_concurrency = config.sub_max_concurrency
        return copy_settings
    if config.mode == "local":
        copy_settings.engine.mode = "local"
        copy_settings.engine.local_provider = config.provider
        copy_settings.engine.local_model = config.model
        copy_settings.engine.local_base_url = config.base_url
        copy_settings.engine.ollama_model = config.model
        return copy_settings
    copy_settings.engine.mode = "cloud"
    copy_settings.engine.cloud_provider = config.provider
    copy_settings.engine.cloud_model = config.model
    copy_settings.engine.cloud_base_url = config.base_url
    copy_settings.engine.api_mode = config.api_mode
    if copy_settings.engine.connections:
        copy_settings.engine.connections[0].id = config.connection_id
        copy_settings.engine.connections[0].own_key_only = config.key_withheld
    set_cloud_provider_config(
        copy_settings.engine,
        config.provider,
        cloud_model=config.model,
        cloud_base_url=config.base_url,
        api_mode=config.api_mode,
    )
    return copy_settings


def record_image_model_availability(
    settings: AppSettings,
    *,
    ok: bool,
    message: str,
    signature: str | None = None,
    checked_at: str = "",
    connection_id: str = "",
) -> None:
    record_model_role_availability(
        settings,
        ROLE_IMAGE,
        ok=ok,
        message=message,
        signature=signature or image_model_signature(settings, connection_id),
        checked_at=checked_at,
        connection_id=connection_id,
    )


def record_pdf_review_model_availability(
    settings: AppSettings,
    *,
    ok: bool,
    message: str,
    signature: str | None = None,
    checked_at: str = "",
    connection_id: str = "",
) -> None:
    record_model_role_availability(
        settings,
        ROLE_PDF_REVIEW,
        ok=ok,
        message=message,
        signature=signature or pdf_review_model_signature(settings, connection_id),
        checked_at=checked_at,
        connection_id=connection_id,
    )
