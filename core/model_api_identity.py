"""Helpers for comparing model API usage across translation tasks."""

from __future__ import annotations

import hashlib
from collections.abc import Hashable
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from config import (
    CONCURRENCY_AUTO_MAX,
    CONCURRENCY_AUTO_START,
    PDF_IMAGE_AUTO_WORKERS_MAX,
    normalize_cloud_base_url,
)
from core.connection_pool import allocate_connection
from core.mode_policy import ApiGroupSignature, ModePolicy, get_mode_policy
from core.model_roles import (
    EffectiveModelConfig,
    ROLE_IMAGE,
    ROLE_CLEANER,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    list_effective_role_connections,
    resolve_effective_model_config,
)
from core.rate_lanes import IMAGE_LANES, LANE_IMAGE_ALL, role_lane
from core.surface_rate import task_role_rate, task_role_start
from core.surface_settings import EXTENSION_PAGE_KEY
from settings import KEY_WITHHELD, AppSettings, api_key_scope, connection_key_scope


@dataclass(frozen=True)
class TaskApiContext:
    api_groups: frozenset[ApiGroupSignature]
    key_overrides: dict[str, str]
    # JSON-safe metadata frozen at task start.  Keys are represented only by
    # their scoped API identity and never by secret values.
    model_snapshot: dict[str, dict[str, object]] | None = None
    # The frozen role-to-connection mapping and the total request pressure for
    # each connection are required by the Phase 7 group scheduler.  They are
    # intentionally derived from the effective configuration, never from a
    # mutable settings object after a task has started.
    # One scheduler group per upstream (same Base URL + same key, maple
    # 2026-12-13): every role on it shares one budget, one limit back-off and
    # one remembered level.
    role_groups: dict[str, Hashable] = field(default_factory=dict)
    group_concurrency: dict[Hashable, int] = field(default_factory=dict)
    # Groups on the 「自动」 rate preset and the level they start from; their
    # ``group_concurrency`` is the ceiling they may climb to.
    group_starts: dict[Hashable, int] = field(default_factory=dict)
    # Sub-limits inside a group for image requests (core/rate_lanes.py):
    # vision review, image generation, and both together.
    group_lane_caps: dict[Hashable, dict[str, int]] = field(default_factory=dict)
    # The pool entry each role was allocated, plus the ordered fallback chain
    # frozen with it.  A task keeps its chain so a runtime switch stays inside
    # the set of connections that existed when it started.
    role_connection_ids: dict[str, str] = field(default_factory=dict)
    role_connection_chains: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # True when a role had to share a connection that another task already
    # occupies, which is what the concurrency warning is really about.
    shared_connection_roles: frozenset[str] = frozenset()


# Endpoint paths people paste after the Base URL; the upstream is the same.
_ENDPOINT_SUFFIXES = (
    "/chat/completions",
    "/completions",
    "/responses",
    "/messages",
    "/embeddings",
    "/images/generations",
    "/images/edits",
)


def upstream_url_key(base_url: str) -> str:
    """The Base URL as the scheduler compares it.

    Scheme and host compare case-insensitively, a trailing slash or a pasted
    endpoint path (``…/v1/chat/completions``) does not make another upstream.
    Only for grouping: requests still go to the URL the user configured.
    """
    text = str(base_url or "").strip().rstrip("/")
    if not text:
        return ""
    parts = urlsplit(text)
    path = parts.path.rstrip("/")
    lowered = path.lower()
    for suffix in _ENDPOINT_SUFFIXES:
        if lowered.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    if parts.scheme and parts.netloc:
        if not path:
            path = "/v1"
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, "")).rstrip("/")
    return text


def api_group_signature_from_config(config: EffectiveModelConfig) -> ApiGroupSignature:
    """Return a stable, non-secret identity for the upstream API used by a model.

    The identity is the Base URL plus the key (maple 2026-12-13): the same relay
    and the same key are one upstream whatever provider type, model or role
    they were entered under, so they share one concurrency pool.  A provider
    with no Base URL (an official API) is identified by its default address,
    or by its name when it has none.

    Connection modes registered via :mod:`core.mode_policy` may provide their
    own group signature (for instance, grouping loopback-proxied connections
    by remote provider and account rather than by the local proxy port).
    """
    mode = str(config.mode or "").strip() or "cloud"
    provider = str(config.provider or "").strip()
    policy = get_mode_policy(mode)
    if policy is not None and policy.group_signature is not None:
        return policy.group_signature(config)
    if mode == "cloud":
        base_url = upstream_url_key(normalize_cloud_base_url(provider, config.base_url))
        if not base_url:
            base_url = f"provider:{provider}"
        key_hash = _hash_secret(config.api_key)
        return ("cloud", "", base_url, key_hash)

    base_url = upstream_url_key(str(config.base_url or ""))
    return ("local", "", base_url or f"provider:{provider}", "")


def task_model_roles_for_page(settings: AppSettings, page_key: str) -> tuple[str, ...]:
    """Map one translation page to the model roles it will occupy."""
    normalized_page = str(page_key or "").strip()
    # 运行时注册的类型（EXTENSION_PAGE_KEY）只翻文字，与 Excel、Word、CAD 一样只用文本翻译模型。
    if normalized_page in {"excel_translate", "word_translate", "cad_translate", EXTENSION_PAGE_KEY}:
        return (ROLE_TRANSLATION,)
    if normalized_page == "tm_clean":
        return (ROLE_CLEANER,)
    if normalized_page == "pdf_translate":
        roles = [ROLE_IMAGE]
        if bool(settings.pdf.review_enabled):
            roles.append(ROLE_PDF_REVIEW)
        # 原位替换、转 Word（Beta 分支）用文本翻译模型翻文字
        if getattr(settings.pdf, "translation_route", "image") != "image":
            roles.append(ROLE_TRANSLATION)
        return tuple(roles)
    return ()


def task_api_context_for_page(
    settings: AppSettings,
    page_key: str,
    *,
    busy_connection_ids: frozenset[str] = frozenset(),
    spread: bool | None = None,
) -> TaskApiContext:
    """Resolve the API footprint and credential snapshot for one page.

    ``busy_connection_ids`` are the pool entries other active tasks already
    occupy.  Defaults keep the pre-pool behaviour: no spreading, primary
    connection, so callers that do not care are unaffected.
    """
    if spread is None:
        spread = bool(getattr(settings, "spread_tasks_across_connections", False))

    role_connection_ids: dict[str, str] = {}
    role_connection_chains: dict[str, tuple[str, ...]] = {}
    shared_roles: set[str] = set()
    configs: list[EffectiveModelConfig] = []
    # The entries a running task may switch to.  Kept apart from ``configs``
    # because only the allocated entry describes what the task is using now:
    # the API footprint, the model snapshot and the concurrency budget must not
    # count connections nothing has dialled.
    fallback_configs: list[EffectiveModelConfig] = []
    taken: set[str] = set(busy_connection_ids)
    for role in task_model_roles_for_page(settings, page_key):
        # A following role dials its source's pool, so allocate from that pool.
        # Allocating from its own idle pool recorded a connection id nothing
        # connected to, which both mislabelled the panel's "occupied" markers
        # and let a follower and its source double-book one endpoint while
        # spreading.
        allocation = allocate_connection(
            list_effective_role_connections(settings, role),
            busy_connection_ids=frozenset(taken),
            spread=spread,
        )
        # A task holding several roles must not hand the same connection to
        # two of them when the pool could have separated them.
        taken.add(allocation.connection.id)
        role_connection_ids[role] = allocation.connection.id
        role_connection_chains[role] = tuple(
            conn.id for conn in allocation.candidates
        )
        if allocation.shared:
            shared_roles.add(role)
        configs.append(
            resolve_effective_model_config(
                settings,
                role,
                connection_id=allocation.connection.id,
            )
        )
        for candidate in allocation.candidates:
            if candidate.id == allocation.connection.id:
                continue
            fallback_configs.append(
                resolve_effective_model_config(
                    settings,
                    role,
                    connection_id=candidate.id,
                )
            )

    api_groups = frozenset(api_group_signature_from_config(config) for config in configs)
    key_overrides: dict[str, str] = {}
    model_snapshot: dict[str, dict[str, object]] = {}
    role_groups: dict[str, Hashable] = {}
    group_concurrency: dict[Hashable, int] = {}
    group_starts: dict[Hashable, int] = {}
    group_lane_caps: dict[Hashable, dict[str, int]] = {}
    ramped_groups: set[Hashable] = set()
    image_auto_groups: set[Hashable] = set()
    capped_group_policies: dict[Hashable, tuple[ModePolicy, int]] = {}
    for config in configs:
        # 同时请求数和每批条数按这一页的「翻译参数」取（core/surface_rate.py）；清洗记忆库
        # 仍按模型速率。「自动」档时同时请求数是上限，另给起始值。
        concurrency, batch_size = task_role_rate(settings, page_key, config)
        start = task_role_start(settings, page_key, config)
        signature = api_group_signature_from_config(config)
        group = signature
        role_groups[config.role] = group
        policy = get_mode_policy(config.mode)
        if (
            policy is not None
            and policy.concurrency_cap is not None
            and policy.effective_concurrency is not None
        ):
            cap = policy.concurrency_cap(config)
            prev = capped_group_policies.get(group)
            capped_group_policies[group] = (
                policy,
                cap if prev is None else min(prev[1], cap),
            )
            group_concurrency[group] = min(
                group_concurrency.get(group, 0) + max(1, int(concurrency)),
                capped_group_policies[group][1],
            )
        else:
            group_concurrency[group] = (
                group_concurrency.get(group, 0) + max(1, int(concurrency))
            )
            if start is not None:
                ramped_groups.add(group)
        lane = role_lane(config.role)
        if lane in IMAGE_LANES:
            caps = group_lane_caps.setdefault(group, {})
            caps[lane] = caps.get(lane, 0) + max(1, int(concurrency))
            if start is not None:
                image_auto_groups.add(group)
        if config.mode == "cloud":
            base_url = normalize_cloud_base_url(
                config.provider,
                config.base_url,
            ).rstrip("/")
        else:
            base_url = str(config.base_url or "").strip().rstrip("/")
        model_snapshot[config.role] = {
            "role": config.role,
            "label": config.label,
            "capability": config.capability,
            "mode": config.mode,
            "provider": config.provider,
            "model": config.model,
            "base_url": base_url,
            "source_role": config.source_role,
            "follows": config.follows,
            "api_scope": (
                api_key_scope(config.provider, base_url)
                if config.mode == "cloud"
                else ""
            ),
            # This is a one-way identifier used solely to compare frozen
            # credential scopes.  It is not the API key or a recoverable form
            # of one.
            "connection_id": hashlib.sha256(
                repr(signature).encode("utf-8")
            ).hexdigest()[:16],
            # The pool entry this role ran on, and the chain it may fall back
            # to.  Distinct from "connection_id" above, which identifies the
            # upstream API rather than the configured entry.
            "pool_connection_id": role_connection_ids.get(config.role, ""),
            "pool_connection_label": config.connection_label,
            "pool_connection_chain": list(
                role_connection_chains.get(config.role, ())
            ),
            "throughput": {
                "batch_size": batch_size,
                "concurrency": concurrency,
                "concurrency_start": start,
            },
        }
        if config.mode != "cloud":
            continue
        api_key = str(config.api_key or "").strip()
        provider = str(config.provider or "").strip()
        base_url = normalize_cloud_base_url(provider, config.base_url).rstrip("/")
        if not api_key:
            if config.key_withheld and (scope := api_key_scope(provider, base_url)):
                key_overrides.setdefault(scope, KEY_WITHHELD)
            continue
        # Freeze under the connection scope first: two pool entries can share a
        # provider and Base URL, so the provider scope alone would let one
        # entry's key overwrite the other's for the whole task.
        pool_scope = connection_key_scope(config.connection_id)
        if pool_scope:
            key_overrides[pool_scope] = api_key
        scope = api_key_scope(provider, base_url)
        if scope and key_overrides.get(scope, KEY_WITHHELD) == KEY_WITHHELD:
            key_overrides[scope] = api_key

    # 「自动」档：同一个池从 20 起，最多 64，不管池里有几种用途（各用途的上限加起来
    # 超过 64 也按 64 算）；图像请求在池里另有子上限，看图和生图合计最多 32。
    for group in ramped_groups:
        ceiling = min(group_concurrency[group], CONCURRENCY_AUTO_MAX)
        group_concurrency[group] = ceiling
        group_starts[group] = min(CONCURRENCY_AUTO_START, ceiling)
    # 经 core.mode_policy 登记了自定义封顶与起步规则的模式池，按模式策略收敛，
    # 不受云端 20 起步或 64 封顶覆盖。
    for group, (policy, cap) in capped_group_policies.items():
        assert policy.effective_concurrency is not None
        ceiling, group_start = policy.effective_concurrency(group_concurrency[group], cap)
        group_concurrency[group] = ceiling
        group_starts[group] = group_start
    for group in image_auto_groups:
        group_lane_caps[group][LANE_IMAGE_ALL] = PDF_IMAGE_AUTO_WORKERS_MAX

    # A task that switches connections mid-run builds the next engine from this
    # snapshot, on a worker thread where nothing else is visible.  Without the
    # candidates' own keys in it, that build resolved through the provider scope
    # — which the allocated entry just pinned to its own key — so failing over
    # to a second account on the same service replayed the credential that had
    # already failed.  Only the ``conn::`` scopes are added: the provider scope
    # still belongs to the entry the task started on.
    for config in fallback_configs:
        if config.mode != "cloud":
            continue
        api_key = str(config.api_key or "").strip()
        scope = connection_key_scope(config.connection_id)
        if api_key and scope:
            key_overrides.setdefault(scope, api_key)

    return TaskApiContext(
        api_groups=api_groups,
        key_overrides=key_overrides,
        model_snapshot=model_snapshot,
        role_groups=role_groups,
        group_concurrency=group_concurrency,
        group_starts=group_starts,
        group_lane_caps=group_lane_caps,
        role_connection_ids=role_connection_ids,
        role_connection_chains=role_connection_chains,
        shared_connection_roles=frozenset(shared_roles),
    )


def _hash_secret(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
