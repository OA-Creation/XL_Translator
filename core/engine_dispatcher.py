"""
翻译引擎调度层（统一入口）。
根据用户配置实例化对应引擎，对外暴露统一的 translate_batch() 接口。
云端引擎使用 ThreadPoolExecutor 并发发送批次，Ollama 保持原有 asyncio 逻辑不变。
"""
import contextvars
import inspect
import math
import random
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace

from loguru import logger

from core.text_transport import (
    FAILED_REQUEST_CACHE_SECONDS,
    TRUNCATED_ANSWER,
    cancellable_text_operation,
)
from core.request_progress import (
    BATCH_EVENT_DONE,
    BATCH_EVENT_PLAN,
    BATCH_EVENT_SENT,
    BatchRequestEvent,
    notify_batch_event,
)
from config import (
    CORE_TRANSLATION_PROMPT,
    EXTRA_PROMPT_HEADER,
    NO_EXTRA_PROMPT,
    CHUNK_CLOUD_MAX,
    CHUNK_LOCAL_MAX,
    LM_STUDIO_BASE_URL,
    OLLAMA_BASE_URL,
    REQUEST_RETRY_ATTEMPTS_DEFAULT,
)
from core.api_scheduler import (
    API_CONCURRENCY_ACTION_REDUCED,
    API_REQUEST_CATEGORY_NORMAL,
    API_REQUEST_CATEGORY_RECOVERY,
    ApiConcurrencyLimitDecision,
    ApiSchedulerAcquireCancelled,
    WeightedApiScheduler,
)
from core.api_concurrency_control import (
    ApiKeyTemporarilyUnavailableError,
    credential_rejection,
    extract_retry_after,
    LIMIT_RETRY_BATCH_WINDOW_SECONDS,
    handle_api_concurrency_limit,
    is_api_concurrency_limit_error,
    limit_scheduler_for,
    note_limit_progress,
)
from core.language_registry import append_prompt_block, build_target_lang_note_block
from core.language_preflight import TranslationLanguageResult
from core.local_endpoint import is_this_computer_url
from core.call_ledger import REASON_RULE_FAILED, ledger_purpose, ledger_scope, note_plan, note_rejected
from core.prompt_cache import carry_meter
from core.length_anomaly import length_anomaly
from core.numbered_batch import PartialBatchError
from core.batch_tiers import FixedSizer, report_error, report_ok, text_feed
from core.unit_order import UnitOrder, plan_batches
from core.context_pack import ContextPack
from core.user_rules.session import RuleEngine, RuleSession, current as current_rules
from core.strong_retry import StrongRetry
from core.surface_settings import is_extension_key, surface_setting
from core.translation_protocol import should_apply_quality_filter
from core.user_facing_errors import humanize_error
from engines.base_engine import (
    TranslationEngine,
    engine_supports_chat,
    is_context_length_error,
    split_oversized_text,
)
from settings import AppSettings, get_cloud_provider_config, get_key
from core.translation_filter import (  # 质量闭环拦截
    VALIDATION_PROFILE_STRICT,
    validate_translation,
)
from core.translation_review import (  # 规则没过的交给模型复查
    OUTCOME_ACCEPTED,
    OUTCOME_FIXED,
    RuleFailure,
    describe_validation,
    hard_failure,
    retranslation_hint,
    review_and_repair,
    summarize_outcomes,
)

# 调用方没给每批字符上限时的兜底（v38 起 Excel、CAD、PDF 原位替换都按「翻译参数」
# 传入，见 core/surface_rate.py）。
_EXCEL_CLOUD_BATCH_CHAR_BUDGET = 3200
_EXCEL_LOCAL_BATCH_CHAR_BUDGET = 2400
_API_WEIGHT_CHARS_PER_SLOT = 4000
_API_WEIGHT_PROMPT_CHAR_CAP = 900
_API_WEIGHT_OUTPUT_MULTIPLIER = 1.15

# A batch of 30 used to bisect all the way down to singletons: 59 nodes, each
# with its own tenacity budget, so one upstream wobble turned into ~177
# requests.  Three levels isolate a poison item well enough while capping the
# tree at 15 nodes, and every retry now waits instead of hammering.
_MAX_BATCH_SPLIT_DEPTH = 3
# 上下文或输出 token 超限时（HTTP 400/413 context_length_exceeded / truncated），允许递归对半拆批直至单条，
# 且单条超长段落按句末自然标点最多递归切分 6 层（最多 64 段），严禁直接整批失败（Item 103 A-03）。
_MAX_CONTEXT_SPLIT_DEPTH = 16
_MAX_SINGLE_TEXT_SPLIT_DEPTH = 6
_SPLIT_RETRY_BASE_DELAY = 0.5
_SPLIT_RETRY_MAX_DELAY = 8.0
# Retries triggered by adaptive concurrency reduction.  They are bounded by
# time, not by a round count: 8 rounds used to run out after ~40 s, well before
# the scheduler's 120 s at-minimum grace window (core.api_concurrency_control
# LIMIT_RETRY_BATCH_WINDOW_SECONDS).
_CONCURRENCY_RETRY_BASE_DELAY = 0.5
_CONCURRENCY_RETRY_MAX_DELAY = 8.0
# A 5xx, a timeout or a connection dropped mid-answer is usually gone a few
# seconds later.  The text transport never resends on its own (it marks those
# errors no_replay), so this layer resends the same batch after a pause, as
# many times as 翻译参数 → 失败重试次数 says.  Splitting would not help a
# server that is down.
DEFAULT_TRANSIENT_RETRIES = REQUEST_RETRY_ATTEMPTS_DEFAULT
# The first wait must clear the transport's failed-request cache even at the
# low end of the jitter (x0.75), or the first resend never leaves the machine.
_TRANSIENT_RETRY_BASE_DELAY = FAILED_REQUEST_CACHE_SECONDS * 1.5
_TRANSIENT_RETRY_MAX_DELAY = 8.0
_TRANSIENT_TRANSPORT_KINDS = frozenset({
    "connect_timeout", "read_timeout", "total_timeout", "incomplete",
})
_SLOW_ANSWER_KINDS = frozenset({"read_timeout", "total_timeout"})
# Failed source samples are attached to the task result for the UI; the counts
# stay exact while the sample list stays bounded.
_FAILED_ITEM_SAMPLE_LIMIT = 200


def _run_batch_with_events(
    run, batch: list[str], *, index: int, batch_total: int, callback, stats: "TranslationBatchRunStats"
) -> dict[str, str]:
    """Wrap one top-level batch with ``sent`` / ``done`` events."""
    if callback is None:
        return run(batch)
    notify_batch_event(
        callback, BatchRequestEvent(BATCH_EVENT_SENT, index=index, batch_total=batch_total, items=len(batch))
    )
    started = time.monotonic()
    partial = run(batch)
    stopped = sum(1 for text in batch if text in stats.stopped_sources)
    failed = sum(1 for text in batch if text in stats.untranslated_sources)
    notify_batch_event(
        callback,
        BatchRequestEvent(
            BATCH_EVENT_DONE,
            index=index,
            batch_total=batch_total,
            items=len(batch),
            elapsed=time.monotonic() - started,
            failed=failed,
            stopped=stopped,
        ),
    )
    return partial


def _backoff_sleep(
    attempt: int,
    *,
    base: float,
    cap: float,
    should_stop=None,
    exc: BaseException | None = None,
) -> None:
    """Sleep for an exponentially growing, jittered delay.

    The wait is sliced so a stop request is honoured promptly instead of after
    the full backoff.  When ``exc`` carries a Retry-After header, upstream's own wait time wins if it is longer: resending earlier
    than the server asked for only refreshes the limit window.
    """
    delay = min(cap, base * (2 ** max(0, int(attempt))))
    delay *= 0.75 + random.random() * 0.5
    upstream_wait = extract_retry_after(exc) if exc is not None else None
    if upstream_wait is not None and upstream_wait > delay:
        logger.debug(f"上游要求等待 {upstream_wait:.1f}s，按其时间退避（本地退避 {delay:.1f}s）")
        delay = upstream_wait
    deadline = time.monotonic() + delay
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if should_stop and should_stop():
            return
        time.sleep(min(0.25, remaining))


@dataclass
class TranslationBatchRunStats:
    original_count: int = 0
    batch_count: int = 0
    retry_count: int = 0
    # Whole-batch resends after a 5xx / timeout; retry_count stays splits only.
    transient_retry_count: int = 0
    # 拆到最小仍没译出来、逐条单独重发的请求数（翻译参数 → 单段重试次数）。
    item_retry_count: int = 0
    failed_batch_count: int = 0
    untranslated_count: int = 0
    failed_items: list[dict[str, str]] = field(default_factory=list)
    quality_reset_count: int = 0
    quality_reset_items: list[str] = field(default_factory=list)
    # 规则没过、复查也没采用、最后恢复成原文的全部原文 → 原因（规则的问题或模型的理由）。
    # quality_reset_items 是限量采样，判断「这条是不是被退回的」要用这一份全集。
    quality_reset_reasons: dict[str, str] = field(default_factory=dict)
    # 规则没过、模型复查判「意思一致」而采用的译文：原文 → 模型的理由（core/translation_review）。
    # 不涂复核底色，报告里列一行，不存进记忆库。
    review_accepted: dict[str, str] = field(default_factory=dict)
    # 复查判「不一致」、带着问题重译后通过了规则的原文。
    review_fixed_sources: set[str] = field(default_factory=set)
    # 重译轮数用完、复查仍没通过，但有一版复查看过的真正译文：原文 → 最后一条意见（含修改建议）。
    # 译文写入（results 里是这一版），调用方标需复核、意见进报告、不存进记忆库（maple 2026-12-01）。
    review_drafts: dict[str, str] = field(default_factory=dict)
    # 送去复查的条数（含后来采用、重译、退回的）。
    review_checked_count: int = 0
    # API 失败回退（译文=原文）的全量源文集合。failed_items 是限量采样，
    # 质量校验去重必须用全集，否则超出采样上限的条目仍会被二次计数。
    untranslated_sources: set[str] = field(default_factory=set)
    # 用户按停止时还没翻、按原文占位交回的条目。它们不是接口出错（不进
    # untranslated_count / failed_items），调用方据此把占位从译文表里摘掉，
    # 写盘时保留原文、续译时重新排队，也不会被当成「API 没给译文」去吓用户。
    stopped_sources: set[str] = field(default_factory=set)
    max_request_weight: int = 1
    weighted_scheduler_used: bool = False
    adaptive_concurrency_reductions: int = 0
    adaptive_lowest_concurrency: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def record_request_weight(self, request_weight: int) -> None:
        with self._lock:
            self.max_request_weight = max(self.max_request_weight, request_weight)

    def record_retry(self) -> None:
        with self._lock:
            self.retry_count += 1

    def record_transient_retry(self) -> None:
        with self._lock:
            self.transient_retry_count += 1

    def record_item_retry(self) -> None:
        with self._lock:
            self.item_retry_count += 1

    def record_failed_batch(self, source_text: str = "", error: str = "") -> None:
        with self._lock:
            self.failed_batch_count += 1
            if source_text and len(self.failed_items) < _FAILED_ITEM_SAMPLE_LIMIT:
                self.failed_items.append(
                    {
                        "source": source_text,
                        "error": error,
                    }
                )

    def record_quality_reset(self, source_text: str, reason: str = "") -> None:
        """质量校验把译文重置回原文时留痕：条目必须能被任务层看见并上报。"""
        with self._lock:
            self.quality_reset_count += 1
            self.quality_reset_reasons[source_text] = str(reason or "")
            if source_text and len(self.quality_reset_items) < _FAILED_ITEM_SAMPLE_LIMIT:
                self.quality_reset_items.append(source_text)

    @property
    def quality_reset_sources(self) -> set[str]:
        return set(self.quality_reset_reasons)

    def record_review_accepted(self, source_text: str, reason: str = "") -> None:
        with self._lock:
            self.review_accepted[source_text] = str(reason or "")

    def record_review_draft(self, source_text: str, reason: str = "") -> None:
        with self._lock:
            self.review_drafts[source_text] = str(reason or "")

    def record_review_fixed(self, source_text: str) -> None:
        with self._lock:
            self.review_fixed_sources.add(source_text)

    def record_stopped(self, texts: Sequence[str]) -> None:
        """停止时整批没翻、原文占位交回——停止不是失败，不计入未翻译条数。"""
        with self._lock:
            self.stopped_sources.update(str(text or "") for text in texts)

    def record_untranslated(self, texts: Sequence[str], error: str = "") -> None:
        """Mark every entry of a batch as returned without a translation.

        The fallback still hands the source text back so the rest of the run
        can finish and the file gets written, but the run must never present
        that as a translation: these counts drive the task-level "N 条未翻译"
        warning, so a batch that silently degraded is impossible.
        """
        items = list(texts)
        for text in items:
            self.record_failed_batch(str(text or ""), error)
        with self._lock:
            self.untranslated_count += len(items)
            self.untranslated_sources.update(str(text or "") for text in items)

    def record_adaptive_concurrency_decision(
        self,
        decision: ApiConcurrencyLimitDecision,
    ) -> None:
        if decision.action != API_CONCURRENCY_ACTION_REDUCED:
            return
        with self._lock:
            self.adaptive_concurrency_reductions += 1
            if self.adaptive_lowest_concurrency <= 0:
                self.adaptive_lowest_concurrency = decision.current_capacity
            else:
                self.adaptive_lowest_concurrency = min(
                    self.adaptive_lowest_concurrency,
                    decision.current_capacity,
                )


def is_local_engine_name(engine_name: str) -> bool:
    return str(engine_name or "").startswith(("ollama/", "local_openai/"))


_SUBSCRIPTION_ENGINE_CLS: type[Any] | None = None


def _get_subscription_engine_class() -> type[Any]:
    """Lazily construct the OpenAI-backed subscription proxy engine class."""
    global _SUBSCRIPTION_ENGINE_CLS
    if _SUBSCRIPTION_ENGINE_CLS is not None:
        return _SUBSCRIPTION_ENGINE_CLS

    from core import subscription_accounts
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
            self._api_key = route.api_key
            self._base_url = route.base_url.rstrip("/")
            self._model = route.routed_model
            self._pending_error = route.pending_error

        def _invoke_with_token_refresh(self, invoke: Callable[[], str]) -> str:
            if self._pending_error is not None:
                raise self._pending_error
            generation = self._refresh_generation
            try:
                return invoke()
            except Exception as exc:  # noqa: BLE001 - classified for refresh or failover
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
                except Exception as retry_exc:  # noqa: BLE001 - map persistent auth/quota error for failover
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

    _SUBSCRIPTION_ENGINE_CLS = SubscriptionOpenAIEngine
    return _SUBSCRIPTION_ENGINE_CLS


def build_engine(settings: AppSettings) -> TranslationEngine:
    """根据当前配置构建并返回翻译引擎实例。"""
    s = settings.engine

    thinking = getattr(settings, "_runtime_thinking", "auto")

    if s.mode == "subscription":
        from core import internal_switches, subscription_accounts
        from core.model_roles import (
            ModelCapabilityError,
            role_label,
            role_supports_subscription,
        )

        if not internal_switches.subscription_accounts_enabled():
            raise ModelCapabilityError(internal_switches.SUBSCRIPTION_DISABLED_MESSAGE)
        model_role = str(getattr(settings, "_runtime_model_role", "translation") or "translation").strip()
        if not role_supports_subscription(model_role):
            raise ModelCapabilityError(
                f"{role_label(model_role)}只能使用云端 API，不能使用订阅账号。"
            )
        primary = s.connections[0] if s.connections else None
        sub_provider = str(
            (primary.sub_provider if primary is not None else "")
            or (primary.provider if primary is not None else "")
        ).strip().lower()
        sub_account_id = str(primary.sub_account_id if primary is not None else "").strip()
        sub_model = str(
            (primary.sub_model if primary is not None else "")
            or (primary.model if primary is not None else "")
        ).strip()
        connection_id = str(primary.id if primary is not None else "").strip()
        route = subscription_accounts.resolve_subscription_route(
            provider=sub_provider,
            account_id=sub_account_id,
            model=sub_model,
            allow_deferred_error=True,
        )
        engine_cls = _get_subscription_engine_class()
        return engine_cls(
            route=route,
            connection_id=connection_id,
            model_role=model_role,
            thinking=thinking,
        )

    if s.mode == "local":
        provider = str(s.local_provider or "ollama").strip()
        model = str(s.local_model or s.ollama_model or "").strip()
        base_url = str(s.local_base_url or "").strip()
        if provider == "ollama":
            from engines.ollama_engine import OllamaEngine
            return OllamaEngine(
                model=model,
                concurrency=s.ollama_concurrency,
                base_url=base_url or OLLAMA_BASE_URL,
                thinking=thinking,
            )
        if provider in {"lm_studio", "custom_local"}:
            from engines.openai_engine import OpenAIEngine
            return OpenAIEngine(
                api_key=get_key(provider) or "local-model",
                model=model,
                base_url=base_url or (LM_STUDIO_BASE_URL if provider == "lm_studio" else ""),
                engine_name_prefix=f"local_openai/{provider}",
                provider=provider,
                thinking=thinking,
            )
        raise ValueError(f"未知本地模型服务：{provider}")

    # 云端模式
    provider = str(s.cloud_provider or "").strip()
    provider_config = get_cloud_provider_config(s, provider)
    cloud_model = provider_config.cloud_model or s.cloud_model
    cloud_base_url = provider_config.cloud_base_url
    api_key = get_key(provider, cloud_base_url)

    if provider == "claude":
        from engines.claude_engine import ClaudeEngine
        return ClaudeEngine(
            api_key=api_key,
            model=cloud_model,
            base_url=cloud_base_url,
            thinking=thinking,
        )

    if provider in (
        "openai",
        "siliconflow",
        "custom_openai",
        "lanyi",
        "deepseek",
        "xiaomi",
        "volcengine",
        "kimi",
        "minimax",
        "tencent",
        "qianfan",
    ):
        from engines.openai_engine import OpenAIEngine
        # 本机的模型服务（如 Ollama 的 /v1 接口）接成了云端连接：引擎名按本地模型标，
        # 各板块据此一次只发一批、按本地的每批大小切分（core/local_endpoint.py）。
        on_this_computer = is_this_computer_url(cloud_base_url)
        return OpenAIEngine(
            api_key=api_key,
            model=cloud_model,
            base_url=cloud_base_url,
            api_mode=provider_config.api_mode,
            connection_id=s.connections[0].id if s.connections else "",
            model_role=getattr(settings, "_runtime_model_role", "translation"),
            provider=provider,
            thinking=thinking,
            **({"engine_name_prefix": f"local_openai/{provider}"} if on_this_computer else {}),
        )

    if provider == "zhipu":
        from engines.zhipu_engine import ZhipuEngine
        return ZhipuEngine(
            api_key=api_key,
            model=cloud_model,
            thinking=thinking,
            base_url=cloud_base_url,
        )

    if provider == "dashscope":
        from engines.dashscope_engine import DashscopeEngine
        return DashscopeEngine(
            api_key=api_key,
            model=cloud_model,
            thinking=thinking,
            base_url=cloud_base_url,
        )

    raise ValueError(f"未知翻译引擎：{provider}")


def build_role_engine(
    settings: AppSettings,
    role: str,
    *,
    connection_ids: Sequence[str] = (),
    on_switch=None,
) -> TranslationEngine:
    """Build an engine for one role, with failover when a chain is supplied.

    With fewer than two usable connections this returns the plain engine, so
    the common single-connection setup keeps exactly the behaviour it had.
    """
    from core.model_roles import (
        connection_key_overrides,
        list_effective_role_connections,
        resolve_effective_model_config,
        settings_for_text_role,
    )
    from settings import current_key_overrides, provider_key_overrides

    # A runtime switch builds the next engine on a pool worker thread, where
    # the task's thread-local key snapshot is invisible; capture it here and
    # re-enter it around every build so a running task keeps the credentials
    # it started with.
    key_overrides = current_key_overrides()
    # The task's switch reporter lives on this (task) thread too; the switch
    # itself fires on a pool worker, so capture it here like the keys above.
    from core.connection_switch_report import current_switch_reporter

    reporter = current_switch_reporter()

    def _engine_for(connection) -> TranslationEngine:
        with provider_key_overrides(key_overrides):
            # Resolve inside the snapshot so a running task keeps the credentials
            # it started with; the connection's own ``conn::`` key wins there too.
            role_settings = settings_for_text_role(
                settings,
                role,
                connection_id=connection.id,
            )
            config = resolve_effective_model_config(
                settings,
                role,
                connection_id=connection.id,
            )
        # ``build_engine`` only ever asks ``get_key(provider, base_url)``, and the
        # snapshot pins that scope to the connection the task started on.  Two pool
        # entries on one provider and Base URL — the same service, two accounts —
        # therefore both dialled the first entry's key, so failing over after a
        # quota rejection replayed the credential that had just been rejected.
        # Layer this candidate's own key over that scope for its own build.
        merged = dict(key_overrides or {})
        merged.update(connection_key_overrides(config))
        with provider_key_overrides(merged):
            return build_engine(role_settings)

    # The chain ids were generated from the effective (follow-resolved) pool,
    # so resolve them there too: a following role's own pool holds ids nothing
    # ever dialed, and resolving against it degraded every entry to the
    # primary, silently disabling failover.  An id that has since been removed
    # from the pool still degrades to the primary.
    pool = list_effective_role_connections(settings, role)
    by_id = {connection.id: connection for connection in pool}
    primary = pool[0] if pool else None
    chain = [
        by_id.get(str(connection_id or "").strip()) or primary
        for connection_id in connection_ids
        if str(connection_id or "").strip()
    ]
    # Drop repeats caused by ids that no longer exist and fell back to primary.
    unique: list = []
    seen: set[str] = set()
    for connection in chain:
        if connection is not None and connection.id not in seen:
            seen.add(connection.id)
            unique.append(connection)

    if len(unique) < 2:
        target = unique[0] if unique else primary
        if target is not None:
            return _engine_for(target)
        return build_engine(settings_for_text_role(settings, role))

    from core.failover_engine import FailoverTranslationEngine

    def _on_switch(previous, current, failure_kind, error) -> None:
        if on_switch is not None:
            on_switch(previous, current, failure_kind, error)
        if reporter is None:
            return
        try:
            # A backup connection can carry a different model than the primary.
            model = resolve_effective_model_config(settings, role, connection_id=current.id).model
        except Exception:  # noqa: BLE001 - the report never fails a translation
            model = ""
        try:
            reporter(role, str(current.id or ""), str(current.display_label or ""), str(model or ""))
        except Exception as exc:  # noqa: BLE001 - the report never fails a translation
            logger.debug(f"上报连接切换失败：{exc!r}")

    return FailoverTranslationEngine(
        build_engine_for=_engine_for,
        candidates=unique,
        on_switch=_on_switch,
    )


def core_prompt_for(settings: AppSettings, page_key: str = "", default: str = "") -> str:
    """这一页发给模型的内置规则。

    内置页面一律是 ``CORE_TRANSLATION_PROMPT``，用户改不了。运行时注册的类型依次取：
    用户在「翻译参数」里改过的（``extensions.<id>.prompt``，非空）→ ``default``（清单
    adapter.json 的 ``prompt``）→ ``CORE_TRANSLATION_PROMPT``。清空即回到默认。
    """
    if is_extension_key(page_key):
        custom = str(surface_setting(settings, page_key, "prompt", "") or "").strip()
        return custom or str(default or "").strip() or CORE_TRANSLATION_PROMPT
    return CORE_TRANSLATION_PROMPT


def get_system_prompt(
    settings: AppSettings,
    target_lang: str = "",
    source_lang: str = "zh",
    page_key: str = "",
    default_core_prompt: str = "",
) -> str:
    """拼出发给文本翻译模型的 System Prompt（不含返回格式，那段由引擎追加）。

    内置规则（``core_prompt_for``：内置页面是 CORE_TRANSLATION_PROMPT、用户改不了；运行时
    注册的类型用户可以改，没改过时用 ``default_core_prompt``，即清单里的 ``prompt``）始终
    在最前面；用户选了「补充要求」时接在后面，只追加、不替换。「自动识别场景」的文档说明由各任务在拿到之后用
    core.document_profile.append_profile 接上，不在这里。
    """
    normalized_page = str(page_key or "").strip().lower()
    # 有自己提示词设置的页面：Excel、Word、CAD 和运行时注册的类型；其余用全局那份。
    page = normalized_page if normalized_page in {"excel", "word", "cad"} or is_extension_key(normalized_page) else ""
    selected = str(
        (surface_setting(settings, page, "domain_preset", settings.domain_preset) if page else settings.domain_preset)
        or NO_EXTRA_PROMPT
    ).strip()
    extras = dict(
        (surface_setting(settings, page, "domain_custom_prompts", None) if page else settings.domain_custom_prompts)
        or {}
    )
    extra = ""
    entry = extras.get(selected) if selected != NO_EXTRA_PROMPT else None
    if isinstance(entry, dict):
        # 正常数据只有一份 ``_base``；旧版按目标语言存的映射仍按当前语言读。
        extra = str(entry.get("_base") or entry.get(target_lang) or "").strip()
        if not extra:
            extra = next(
                (str(value).strip() for value in entry.values() if isinstance(value, str) and value.strip()),
                "",
            )
    elif isinstance(entry, str):
        extra = entry.strip()
    elif selected == "自定义":
        # 没经过 v35 迁移的旧调用方（CLI 手工构造的设置）还可能用 V9 的单条自定义提示词。
        extra = str(
            (surface_setting(settings, page, "custom_prompt", settings.custom_prompt) if page else settings.custom_prompt)
            or ""
        ).strip()
    prompt = core_prompt_for(settings, page, default_core_prompt)
    if extra:
        prompt = f"{prompt}\n\n{EXTRA_PROMPT_HEADER}\n{extra}"
    return append_prompt_block(
        prompt,
        build_target_lang_note_block(target_lang, settings.custom_target_langs),
    )


def smart_context_enabled(settings: AppSettings, page_key: str) -> bool:
    """「自动识别场景」开关：这一页翻译前要不要先通读文档、写一段文档说明。"""
    normalized_page = str(page_key or "").strip().lower()
    if normalized_page in {"excel", "word", "cad"} or is_extension_key(normalized_page):
        return bool(surface_setting(settings, normalized_page, "smart_context", True))
    return bool(getattr(settings, "domain_smart_context", True))


def activate_translation_surface(settings: AppSettings, surface: str) -> AppSettings:
    """Select the page-owned domain/Prompt state for a frozen task copy."""
    normalized = str(surface or "").strip().lower()
    if normalized not in {"excel", "word"} and not is_extension_key(normalized):
        return settings
    settings.domain_preset = str(
        surface_setting(settings, normalized, "domain_preset", settings.domain_preset)
        or NO_EXTRA_PROMPT
    ).strip()
    settings.domain_smart_context = bool(
        surface_setting(settings, normalized, "smart_context", settings.domain_smart_context)
    )
    settings.custom_prompt = str(
        surface_setting(settings, normalized, "custom_prompt", settings.custom_prompt) or ""
    )
    settings.domain_name_overrides = dict(
        surface_setting(settings, normalized, "domain_name_overrides", settings.domain_name_overrides)
        or {}
    )
    settings.domain_prompt_overrides = dict(
        surface_setting(settings, normalized, "domain_prompt_overrides", settings.domain_prompt_overrides)
        or {}
    )
    settings.domain_custom_prompts = dict(
        surface_setting(settings, normalized, "domain_custom_prompts", {})
        or {}
    )
    settings.domain_disabled_presets = list(
        surface_setting(settings, normalized, "domain_disabled_presets", []) or []
    )
    return settings


def _translate_texts_plain(
    texts: list[str],
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    batch_size: int,
    concurrency: int,
    progress_callback=None,
    error_callback=None,
    should_stop=None,
    source_lang: str = "zh",
    api_scheduler: WeightedApiScheduler | None = None,
    request_category: str = API_REQUEST_CATEGORY_NORMAL,
    stats: TranslationBatchRunStats | None = None,
    throughput_unlocked: bool = False,
    request_callback=None,
    transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
    max_chars: int | None = None,
    item_retries: int = 0,
    resend_unchanged: Callable[[str, str | None], bool] | None = None,
    context_label: str = "Excel",
    extra_check: Callable[[str, str], str] | None = None,
    review: bool = True,
    reason_lang: str = "zh",
    review_contexts: Mapping[str, str] | None = None,
    unit_order: UnitOrder | None = None,
    sizer: FixedSizer | None = None,
    context_pack: ContextPack | None = None,
    strong_retry: StrongRetry | None = None,
) -> dict[str, str]:
    """
    将 texts 分批送入 engine，汇总返回 {原文: 译文}。

    - strong_retry：最后一轮重译换更强的模型（core.strong_retry，细则 Q4）；不给时每轮都用 engine。

    - review_contexts：``{原文: 前后文}``（core/review_context），复查时随条目给模型看，
      只用来看清这一条是什么，不复查、不翻译它。

    - 规则检查（``is_translation_redundant`` 的那一套，再加上 ``extra_check(原文, 译文)``
      返回的这一模式自己的问题）只负责放行；没通过的在全部批次回来后统一交给模型复查
      （``core.translation_review``，``review=False`` 时不复查）：意思一致的采用并记进
      ``stats.review_accepted``，不一致的带着问题重译（最多 ``item_retries`` 轮），仍不行的
      恢复成原文并记进 ``stats.quality_reset_reasons``。

    - max_chars：每批原文字符数之和的上限（翻译参数 → 每批字符上限）；不给时按
      云端 3200 / 本地 2400 兜底。
    - item_retries：拆到最小仍没译出来的条目逐条单独重发的次数（单段重试次数）。
    - resend_unchanged(原文, 译文或 None)：为真的条目在这一批返回后立刻再发一次（只一次），
      不等其它批次；算在这一批的用时里。PDF 原位替换用它补问原样退回的词。

    - Ollama（mode=local）：engine.translate_batch 内部已有 asyncio 并发，
      此处保持串行逐批调用，避免与 asyncio.run() 冲突。
    - 云端引擎：使用 ThreadPoolExecutor 并发提交所有批次，
      progress_callback 通过 Lock 保证线程安全。
    - request_callback（可选）收到每一批的 BatchRequestEvent：开始前一次 plan，
      每批发出时 sent、返回时 done（在执行该批的线程里调用，需自行线程安全）。
    - unit_order（可选，工作包 2a）：texts 已按原文先后排好，分批不跨文件、尽量不跨块
      （core.unit_order.plan_batches）。不给时照旧按 texts 的先后切。
    - sizer（可选，工作包 3b）：每批的条数、字数按档位走（core.batch_tiers），自适应时跟着
      格式失败率升降。不给时就是 batch_size / max_chars，和以前一样。
    - context_pack（可选，工作包 3a）：每批请求附上本批的前后文（core.context_pack）；
      开了「先翻骨架」时，标题、表头先翻成第一波，全部回来后再发正文。
    """
    if not texts:
        return {}
    if context_pack is not None:
        engine = context_pack.wrap(engine)

    # 最后一道参数钳位：强制将 batch_size 限制在合规区间，
    # 防止配置脏数据或 UI 传参异常导致越界请求。
    is_local = is_local_engine_name(engine.engine_name)
    if is_local:
        maximum = 2**31 - 1 if throughput_unlocked else CHUNK_LOCAL_MAX
        chunk = max(1, min(maximum, int(batch_size)))
    else:
        maximum = 2**31 - 1 if throughput_unlocked else CHUNK_CLOUD_MAX
        chunk = max(1, min(maximum, int(batch_size)))

    char_budget = _batch_char_budget(max_chars, is_local)
    feed = text_feed(
        texts, sizer=sizer or FixedSizer(chunk, char_budget), unit_order=unit_order, context_pack=context_pack
    )
    total = len(texts)
    run_stats = stats or TranslationBatchRunStats()
    run_stats.original_count = total
    run_stats.batch_count = feed.total

    # Ollama 走原有串行路径，不引入线程池（内部已有 asyncio 并发）
    if is_local:
        notify_batch_event(
            request_callback,
            BatchRequestEvent(BATCH_EVENT_PLAN, batch_total=feed.total, items=total, concurrency=1),
        )
        note_plan(items=total, batches=feed.total, batch_items=feed.start_items, batch_chars=feed.start_chars,
                  concurrency=1)
        results: dict[str, str] = {}
        done = 0
        for batch_index, batch, _tier in feed:
            if should_stop and should_stop():
                logger.info("翻译任务收到停止信号，停止提交后续本地批次。")
                break
            partial = _run_batch_with_events(
                lambda current: _with_unchanged_resend(
                    lambda items: _translate_batch_with_fallback(
                        items,
                        engine=engine,
                        target_lang=target_lang,
                        system_prompt=system_prompt,
                        source_lang=source_lang,
                        api_scheduler=None,
                        request_category=request_category,
                        should_stop=should_stop,
                        error_callback=error_callback,
                        stats=run_stats,
                        max_transient_retries=transient_retries,
                        item_retries=item_retries,
                        context_label=context_label,
                    ),
                    current, resend_unchanged, should_stop,
                ),
                batch,
                index=batch_index,
                batch_total=feed.total,
                callback=request_callback,
                stats=run_stats,
            )
            results.update(partial)
            if context_pack is not None and feed.in_first_wave(batch_index):
                context_pack.learn(partial)
            done += len(batch)
            if progress_callback:
                progress_callback(done, total)
        run_stats.batch_count = feed.total
        _apply_quality_filter(
            results, target_lang, source_lang=source_lang, stats=run_stats,
            review=_ReviewContext(
                engine=engine, system_prompt=system_prompt, api_scheduler=None,
                should_stop=should_stop, error_callback=error_callback,
                rounds=item_retries, concurrency=1, extra_check=extra_check,
                reason_lang=reason_lang, context_label=context_label,
                contexts=review_contexts or {}, strong=strong_retry,
            ) if review else None,
            extra_check=extra_check,
        )
        return results

    # 云端引擎：ThreadPoolExecutor 并发提交所有批次
    results: dict[str, str] = {}
    done_count = 0
    lock = threading.Lock()
    max_workers = max(1, int(concurrency))
    scheduler = api_scheduler or WeightedApiScheduler(max_workers)
    run_stats.weighted_scheduler_used = True

    def _submit_batch(batch_index: int, batch: list[str], tier: int) -> tuple[list[str], dict[str, str]]:
        """单批次执行，返回 (原始词条列表, 翻译结果)。失败时会缩小批次重试。"""
        return batch, feed.run(tier, lambda: _run_batch_with_events(
            lambda current: _with_unchanged_resend(
                lambda items: _translate_batch_with_fallback(
                    items,
                    engine=engine,
                    target_lang=target_lang,
                    system_prompt=system_prompt,
                    source_lang=source_lang,
                    api_scheduler=scheduler,
                    request_category=request_category,
                    should_stop=should_stop,
                    error_callback=error_callback,
                    stats=run_stats,
                    max_transient_retries=transient_retries,
                    item_retries=item_retries,
                    context_label=context_label,
                ),
                current, resend_unchanged, should_stop,
            ),
            batch,
            index=batch_index,
            batch_total=feed.total,
            callback=request_callback,
            stats=run_stats,
        ))

    notify_batch_event(
        request_callback,
        BatchRequestEvent(
            BATCH_EVENT_PLAN,
            batch_total=feed.total,
            items=total,
            concurrency=_planned_concurrency(scheduler, max_workers, feed.total),
        ),
    )
    note_plan(items=total, batches=feed.total, batch_items=feed.start_items, batch_chars=feed.start_chars,
              concurrency=_planned_concurrency(scheduler, max_workers, feed.total))
    executor = ThreadPoolExecutor(max_workers=max_workers)
    stopped_early = False
    try:
        future_map: dict = {}
        # 先翻骨架时，第一波（标题、表头）全部回来之前不发正文批（core.batch_tiers.WaveFeed）。

        def _submit_next() -> bool:
            if should_stop and should_stop():
                return False
            entry = feed.take()
            if entry is None:
                return False
            batch_index, batch, tier = entry
            future = executor.submit(carry_meter(_submit_batch), batch_index, batch, tier)
            future_map[future] = (batch_index, batch)
            return True

        def _fill() -> None:
            while len(future_map) < max_workers and _submit_next():
                pass

        _fill()

        # key 被判「暂时不能用」时整轮任务会以致命错误收场，但在那之前已经有批次
        # 翻好、付过钱了。以前第一个异常直接从这里抛出去，这些译文跟着局部变量
        # 一起丢掉（审计 高-6）。现在不再提交新批次，等已经在路上的批次落定，
        # 把拿到的译文挂在异常上带出去，由调用方决定怎么保住它们。
        fatal: ApiKeyTemporarilyUnavailableError | None = None

        def _harvest(done_set) -> None:
            nonlocal done_count, fatal
            for future in done_set:
                batch_index, _submitted_batch = future_map.pop(future)
                feed.finish(batch_index)
                try:
                    batch, partial = future.result()
                except ApiKeyTemporarilyUnavailableError as exc:
                    fatal = fatal or exc
                    continue
                with lock:
                    results.update(partial)
                    done_count += len(batch)
                    if progress_callback:
                        progress_callback(min(done_count, total), total)
                if context_pack is not None and feed.in_first_wave(batch_index):
                    context_pack.learn(partial)

        while future_map:
            done_futures, _ = wait(
                tuple(future_map.keys()),
                timeout=0.1 if should_stop is not None else None,
                return_when=FIRST_COMPLETED,
            )
            if done_futures:
                _harvest(done_futures)
            if should_stop and should_stop():
                if not done_futures and future_map:
                    stopped_early = True
                    for fut, (batch_index, batch) in list(future_map.items()):
                        if fut.done():
                            _harvest([fut])
                            continue
                        fut.cancel()
                        feed.finish(batch_index)
                        run_stats.record_stopped(batch)
                        with lock:
                            for text in batch:
                                results.setdefault(text, text)
                        future_map.pop(fut, None)
                    future_map.clear()
                    break
                continue
            if fatal is None:
                _fill()
    finally:
        executor.shutdown(wait=not stopped_early, cancel_futures=True)

    run_stats.batch_count = feed.total
    try:
        _apply_quality_filter(
            results, target_lang, source_lang=source_lang, stats=run_stats,
            # key 已经判「暂时不能用」时不再发复查请求，没过规则的照旧恢复原文。
            review=_ReviewContext(
                engine=engine, system_prompt=system_prompt, api_scheduler=scheduler,
                should_stop=should_stop, error_callback=error_callback,
                rounds=item_retries, concurrency=max_workers, extra_check=extra_check,
                reason_lang=reason_lang, context_label=context_label,
                contexts=review_contexts or {}, strong=strong_retry,
            ) if review and fatal is None else None,
            extra_check=extra_check,
        )
    except ApiKeyTemporarilyUnavailableError as exc:
        fatal = fatal or exc
    if fatal is not None:
        _attach_partial_results(fatal, results)
        raise fatal
    return results


def _with_unchanged_resend(run, batch: list[str], resend, should_stop) -> dict[str, str]:
    """One batch, then at once one more try for the entries ``resend`` picks (see translate_texts)."""
    partial = run(batch)
    if resend is None or (should_stop and should_stop()):
        return partial
    again = [text for text in batch if resend(text, partial.get(text))]
    if not again:
        return partial
    try:
        more = run(again)
    except ApiKeyTemporarilyUnavailableError:
        raise
    except Exception as exc:  # noqa: BLE001 - the first answer stands
        logger.debug(f"原样退回的条目补发失败：{exc!r}")
        return partial
    for text in again:
        value = more.get(text)
        if value and value != text:
            partial[text] = value
    return partial


def _attach_partial_results(exc: BaseException, results: dict) -> None:
    """Hand already-paid translations to the caller on a task-fatal API error."""
    try:
        exc.partial_results = dict(results)  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover - exceptions with __slots__
        pass


def _translate_texts_with_sources_plain(
    texts: list[str],
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    batch_size: int,
    concurrency: int,
    progress_callback=None,
    error_callback=None,
    should_stop=None,
    api_scheduler: WeightedApiScheduler | None = None,
    request_category: str = API_REQUEST_CATEGORY_NORMAL,
    stats: TranslationBatchRunStats | None = None,
    throughput_unlocked: bool = False,
    transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
    request_callback=None,
    max_chars: int | None = None,
    item_retries: int = 0,
    context_label: str = "Excel",
    unit_order: UnitOrder | None = None,
    sizer: FixedSizer | None = None,
    context_pack: ContextPack | None = None,
) -> dict[str, TranslationLanguageResult]:
    """Translate bounded batches while retaining model-reported source codes.

    This path is deliberately used only by automatic-language workflows.  It
    keeps the normal legacy string protocol intact and gives automatic TM
    insertion a real per-item language rather than an inferred ``auto-*``.
    ``request_callback`` gets the same per-batch events as ``translate_texts``,
    and ``context_pack`` works the same way (工作包 3a).
    """
    if not texts:
        return {}
    if context_pack is not None:
        engine = context_pack.wrap(engine)
    is_local = is_local_engine_name(engine.engine_name)
    item_limit = (
        max(1, min(2**31 - 1 if throughput_unlocked else CHUNK_LOCAL_MAX, batch_size))
        if is_local
        else max(1, min(2**31 - 1 if throughput_unlocked else CHUNK_CLOUD_MAX, batch_size))
    )
    char_budget = _batch_char_budget(max_chars, is_local)
    feed = text_feed(
        texts, sizer=sizer or FixedSizer(item_limit, char_budget), unit_order=unit_order, context_pack=context_pack
    )
    run_stats = stats or TranslationBatchRunStats()
    run_stats.original_count = len(texts)
    run_stats.batch_count = feed.total
    scheduler = None if is_local else (api_scheduler or WeightedApiScheduler(max(1, concurrency)))
    results: dict[str, TranslationLanguageResult] = {}
    done = 0

    def _run_batch(batch_index: int, batch: list[str], tier: int) -> dict[str, TranslationLanguageResult]:
        return feed.run(tier, lambda: _run_batch_with_events(
            lambda current: _translate_batch_with_sources_fallback(
                current,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                api_scheduler=scheduler,
                request_category=request_category,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=run_stats,
                max_transient_retries=transient_retries,
                item_retries=item_retries,
                context_label=context_label,
            ),
            batch,
            index=batch_index,
            batch_total=feed.total,
            callback=request_callback,
            stats=run_stats,
        ))

    def _record(batch_index: int, batch: list[str], partial: dict[str, TranslationLanguageResult]) -> None:
        nonlocal done
        results.update(partial)
        if context_pack is not None and feed.in_first_wave(batch_index):
            context_pack.learn(partial)
        done += len(batch)
        if progress_callback:
            progress_callback(min(done, len(texts)), len(texts))

    if is_local:
        notify_batch_event(
            request_callback,
            BatchRequestEvent(BATCH_EVENT_PLAN, batch_total=feed.total, items=len(texts), concurrency=1),
        )
        note_plan(items=len(texts), batches=feed.total, batch_items=feed.start_items,
                  batch_chars=feed.start_chars, concurrency=1)
        # 本地引擎同 translate_texts：串行提交，并发交给引擎自己。
        for batch_index, batch, tier in feed:
            if should_stop and should_stop():
                break
            try:
                partial = _run_batch(batch_index, batch, tier)
            except ApiKeyTemporarilyUnavailableError as exc:
                # 同 translate_texts：前面已付费的批次随异常带出去（审计 高-6）。
                _attach_partial_results(exc, results)
                raise
            _record(batch_index, batch, partial)
        return results

    # 云端引擎和 translate_texts 一样按并发数同时提交。这里以前是逐批串行：
    # 源语言选「自动识别」（Excel 的默认）时，并发设置形同虚设，一份 30 批的
    # 表格要排队等 30 次请求，比指定源语言慢好几倍。
    max_workers = max(1, int(concurrency))
    notify_batch_event(
        request_callback,
        BatchRequestEvent(
            BATCH_EVENT_PLAN,
            batch_total=feed.total,
            items=len(texts),
            concurrency=_planned_concurrency(scheduler, max_workers, feed.total),
        ),
    )
    note_plan(items=len(texts), batches=feed.total, batch_items=feed.start_items, batch_chars=feed.start_chars,
              concurrency=_planned_concurrency(scheduler, max_workers, feed.total))
    fatal: ApiKeyTemporarilyUnavailableError | None = None
    executor = ThreadPoolExecutor(max_workers=max_workers)
    stopped_early = False
    try:
        future_map: dict = {}

        def _submit_next() -> bool:
            if should_stop and should_stop():
                return False
            entry = feed.take()
            if entry is None:
                return False
            batch_index, batch, tier = entry
            future_map[executor.submit(carry_meter(_run_batch), batch_index, batch, tier)] = (batch_index, batch)
            return True

        def _fill() -> None:
            while len(future_map) < max_workers and _submit_next():
                pass

        _fill()

        def _harvest(done_set) -> None:
            nonlocal fatal
            for future in done_set:
                batch_index, batch = future_map.pop(future)
                feed.finish(batch_index)
                try:
                    partial = future.result()
                except ApiKeyTemporarilyUnavailableError as exc:
                    # 不再提交新批次，等在途的落定，已付费的译文随异常带出去（审计 高-6）。
                    fatal = fatal or exc
                    continue
                _record(batch_index, batch, partial)

        while future_map:
            done_futures, _ = wait(
                tuple(future_map.keys()),
                timeout=0.1 if should_stop is not None else None,
                return_when=FIRST_COMPLETED,
            )
            if done_futures:
                _harvest(done_futures)
            if should_stop and should_stop():
                if not done_futures and future_map:
                    stopped_early = True
                    for fut, (batch_index, batch) in list(future_map.items()):
                        if fut.done():
                            _harvest([fut])
                            continue
                        fut.cancel()
                        feed.finish(batch_index)
                        run_stats.record_stopped(batch)
                        for text, item in _untranslated_language_results(batch, target_lang).items():
                            results.setdefault(text, item)
                        future_map.pop(fut, None)
                    future_map.clear()
                    break
                continue
            if fatal is None:
                _fill()
    finally:
        executor.shutdown(wait=not stopped_early, cancel_futures=True)
    if fatal is not None:
        _attach_partial_results(fatal, results)
        raise fatal
    return results


def _batch_char_budget(max_chars: int | None, is_local: bool) -> int:
    if max_chars is not None:
        try:
            return max(1, int(max_chars))
        except (TypeError, ValueError):
            pass
    return _EXCEL_LOCAL_BATCH_CHAR_BUDGET if is_local else _EXCEL_CLOUD_BATCH_CHAR_BUDGET


def _build_text_batches(
    texts: list[str],
    *,
    max_items: int,
    max_chars: int,
    unit_order: UnitOrder | None = None,
) -> list[list[str]]:
    """一次切完（测试和核对用；翻译时走 core.batch_tiers.text_feed，切法相同）。"""
    return plan_batches(
        texts,
        place_of=unit_order.place if unit_order is not None else (lambda _text: None),
        size_of=lambda text: len(str(text or "")),
        max_items=max_items,
        max_chars=max_chars,
        single_threshold=max(1, int(max_chars or 1)),
    )


@cancellable_text_operation
def _translate_batch_with_fallback(
    batch: list[str],
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    source_lang: str,
    api_scheduler: WeightedApiScheduler | None,
    request_category: str,
    should_stop,
    error_callback,
    stats: TranslationBatchRunStats,
    split_depth: int = 0,
    concurrency_round: int = 0,
    limit_since: float = 0.0,
    transient_round: int = 0,
    max_transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
    item_retries: int = 0,
    context_label: str = "Excel",
    text_split_depth: int = 0,
) -> dict[str, str]:
    if not batch:
        return {}
    if should_stop and should_stop():
        stats.record_stopped(batch)
        return {text: text for text in batch}
    request_generation: int | None = None
    try:
        with ledger_scope(batch):
            request_weight = _estimate_api_request_weight(batch, system_prompt)
            stats.record_request_weight(request_weight)
            if api_scheduler is None:
                partial = engine.translate_batch(
                    batch, target_lang, system_prompt, source_lang=source_lang
                )
            else:
                with api_scheduler.slot(
                    request_weight,
                    category=request_category,
                    should_stop=should_stop,
                ) as lease:
                    request_generation = lease.generation
                    if should_stop and should_stop():
                        stats.record_stopped(batch)
                        return {text: text for text in batch}
                    partial = engine.translate_batch(
                        batch, target_lang, system_prompt, source_lang=source_lang
                    )
            _validate_batch_integrity(batch, partial)
        note_limit_progress(api_scheduler, engine)
        if split_depth == 0:
            report_ok()
        return partial
    except Exception as exc:  # noqa: BLE001 - fallback decides the safest degradation
        if split_depth == 0:
            report_error(exc)
        if isinstance(exc, ApiSchedulerAcquireCancelled):
            stats.record_stopped(batch)
            return {text: text for text in batch}
        if isinstance(exc, ApiKeyTemporarilyUnavailableError):
            raise
        if should_stop and should_stop():
            # 停止时在途请求被打断（连接被掐、读超时……）报出来的错不是接口坏了：
            # 记成「停止时尚未翻译」，不拆批重试、不计入未翻译条数，免得任务详情
            # 让用户去查一个没坏的 API 配置。
            logger.debug(f"停止期间批次请求中断：{exc!r}")
            stats.record_stopped(batch)
            return {text: text for text in batch}
        if isinstance(exc, PartialBatchError):
            in_batch = set(batch)
            kept = {text: value for text, value in exc.partial.items() if text in in_batch}
            rest = [text for text in batch if text not in kept]
            if kept and rest:
                # 带编号返回（工作包 2b）：拿到的先收下，只把缺的几条交给下面原来的拆批和逐条重试。
                logger.info(f"{context_label} 一批 {len(batch)} 条里有 {len(rest)} 条没返回译文，只补这几条")
                more = _translate_batch_with_fallback(
                    rest, engine=engine, target_lang=target_lang,
                    system_prompt=system_prompt, source_lang=source_lang,
                    api_scheduler=api_scheduler, request_category=request_category,
                    should_stop=should_stop, error_callback=error_callback, stats=stats,
                    split_depth=split_depth + 1,
                    limit_since=limit_since,
                    max_transient_retries=max_transient_retries,
                    item_retries=item_retries,
                    context_label=context_label,
                )
                return {**kept, **more}
        decision = handle_api_concurrency_limit(
            exc,
            scheduler=limit_scheduler_for(api_scheduler, engine),
            request_generation=request_generation,
            context_label=context_label,
            error_callback=error_callback,
            should_stop=should_stop,
        )
        if decision is not None:
            stats.record_adaptive_concurrency_decision(decision)
            limit_now = time.monotonic()
            limit_since = limit_since or limit_now
            if limit_now - limit_since >= LIMIT_RETRY_BATCH_WINDOW_SECONDS:
                # 别的批次还在过（不然调度器的 120 秒宽限早就停了任务），只有这一批一直被
                # 限流：不再拖着整个任务，照旧记为未翻译、保留原文，任务接着走。
                logger.warning(
                    f"{context_label} 这一批已被限流 {int(limit_now - limit_since)} 秒，不再重试，保留原文"
                )
                decision = None
        if decision is not None:
            if should_stop and should_stop():
                stats.record_stopped(batch)
                return {text: text for text in batch}
            # Retrying the identical batch the instant the cap dropped is
            # what turned upstream 429 jitter into a local request storm.
            _backoff_sleep(
                concurrency_round,
                base=_CONCURRENCY_RETRY_BASE_DELAY,
                cap=_CONCURRENCY_RETRY_MAX_DELAY,
                should_stop=should_stop,
                exc=exc,
            )
            if should_stop and should_stop():
                stats.record_stopped(batch)
                return {text: text for text in batch}
            return _translate_batch_with_fallback(
                batch,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                split_depth=split_depth,
                concurrency_round=concurrency_round + 1,
                limit_since=limit_since,
                transient_round=transient_round,
                max_transient_retries=max_transient_retries,
                item_retries=item_retries,
                context_label=context_label,
            )
        rejected = credential_rejection(exc)
        if rejected is not None:
            # 401/403、Key 无效、没额度：后面每一批都会同样被拒，整个任务直接失败。
            raise rejected from exc
        if _should_retry_transient(exc, transient_round, max_transient_retries):
            if not _wait_before_transient_retry(
                exc, transient_round, max_transient_retries,
                stats=stats, error_callback=error_callback, should_stop=should_stop,
            ):
                stats.record_stopped(batch)
                return {text: text for text in batch}
            return _translate_batch_with_fallback(
                batch,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                split_depth=split_depth,
                concurrency_round=concurrency_round,
                limit_since=limit_since,
                transient_round=transient_round + 1,
                max_transient_retries=max_transient_retries,
                item_retries=item_retries,
                context_label=context_label,
            )
        size_overflow = is_context_length_error(exc) or _is_truncated_answer(exc)
        if (
            _is_permanent_request_error(exc)
            and not _split_after_slow_answer(exc, batch, split_depth)
            and not size_overflow
        ):
            logger.error(f"{context_label} 翻译请求不再重发，已停止拆分批次：{exc}")
            if error_callback:
                error_callback(_unrecoverable_batch_message(exc, len(batch), transient_round))
            stats.record_untranslated(batch, str(exc))
            return {text: text for text in batch}

        max_depth = _MAX_CONTEXT_SPLIT_DEPTH if size_overflow else _MAX_BATCH_SPLIT_DEPTH
        can_split = (
            len(batch) > 1
            and split_depth < max_depth
            and not (should_stop and should_stop())
            and not _is_rate_limit_error(exc)
        )
        if can_split:
            midpoint = max(1, len(batch) // 2)
            stats.record_retry()
            logger.warning(
                f"{context_label} 批次翻译失败，已缩小批次重试"
                f"（{len(batch)} -> {midpoint}+{len(batch) - midpoint}）：{exc}"
            )
            message = f"一批翻译出错，已拆分为更小的批次重试：{_batch_failure_reason(exc)}"
            if error_callback:
                error_callback(message)
            if not size_overflow:
                _backoff_sleep(
                    split_depth,
                    base=_SPLIT_RETRY_BASE_DELAY,
                    cap=_SPLIT_RETRY_MAX_DELAY,
                    should_stop=should_stop,
                )
            left = _translate_batch_with_fallback(
                batch[:midpoint], engine=engine, target_lang=target_lang,
                system_prompt=system_prompt, source_lang=source_lang,
                api_scheduler=api_scheduler, request_category=request_category,
                should_stop=should_stop, error_callback=error_callback, stats=stats,
                split_depth=split_depth + 1,
                max_transient_retries=_split_retries(exc, max_transient_retries),
                item_retries=item_retries,
                context_label=context_label,
                text_split_depth=text_split_depth,
            )
            right = _translate_batch_with_fallback(
                batch[midpoint:], engine=engine, target_lang=target_lang,
                system_prompt=system_prompt, source_lang=source_lang,
                api_scheduler=api_scheduler, request_category=request_category,
                should_stop=should_stop, error_callback=error_callback, stats=stats,
                split_depth=split_depth + 1,
                max_transient_retries=_split_retries(exc, max_transient_retries),
                item_retries=item_retries,
                context_label=context_label,
                text_split_depth=text_split_depth,
            )
            return {**left, **right}
        if (
            len(batch) == 1
            and is_context_length_error(exc)
            and text_split_depth < _MAX_SINGLE_TEXT_SPLIT_DEPTH
            and not (should_stop and should_stop())
        ):
            pieces = split_oversized_text(batch[0])
            if pieces is not None:
                left_src, sep, right_src = pieces
                stats.record_retry()
                logger.warning(
                    f"{context_label} 单条超长文本触发上下文/输出上限，按标点切片重试"
                    f"（{len(batch[0])} 字 -> {len(left_src)}+{len(right_src)}，层 {text_split_depth + 1}）：{exc}"
                )
                left_res = _translate_batch_with_fallback(
                    [left_src], engine=engine, target_lang=target_lang,
                    system_prompt=system_prompt, source_lang=source_lang,
                    api_scheduler=api_scheduler, request_category=request_category,
                    should_stop=should_stop, error_callback=error_callback, stats=stats,
                    split_depth=0,
                    max_transient_retries=_split_retries(exc, max_transient_retries),
                    item_retries=item_retries,
                    context_label=context_label,
                    text_split_depth=text_split_depth + 1,
                )
                right_res = _translate_batch_with_fallback(
                    [right_src], engine=engine, target_lang=target_lang,
                    system_prompt=system_prompt, source_lang=source_lang,
                    api_scheduler=api_scheduler, request_category=request_category,
                    should_stop=should_stop, error_callback=error_callback, stats=stats,
                    split_depth=0,
                    max_transient_retries=_split_retries(exc, max_transient_retries),
                    item_retries=item_retries,
                    context_label=context_label,
                    text_split_depth=text_split_depth + 1,
                )
                if (
                    left_src not in stats.untranslated_sources
                    and right_src not in stats.untranslated_sources
                    and left_src not in stats.stopped_sources
                    and right_src not in stats.stopped_sources
                    and left_src in left_res
                    and right_src in right_res
                ):
                    return {batch[0]: f"{left_res[left_src]}{sep}{right_res[right_src]}"}
                if should_stop and should_stop():
                    stats.record_stopped(batch)
                    return {batch[0]: batch[0]}
        if item_retries > 0 and not _is_rate_limit_error(exc) and not (should_stop and should_stop()):
            def _send_one(text: str) -> str:
                with ledger_scope([text]):
                    partial = engine.translate_batch(
                        [text], target_lang, system_prompt, source_lang=source_lang
                    )
                    _validate_batch_integrity([text], partial)
                return partial[text]

            recovered, failed, stopped, exc = _retry_items_individually(
                batch,
                exc,
                attempts=item_retries,
                send=_send_one,
                system_prompt=system_prompt,
                api_scheduler=api_scheduler,
                request_category=request_category,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
            )
            results: dict[str, str] = dict(recovered)
            if stopped:
                stats.record_stopped(stopped)
                results.update({text: text for text in stopped})
            if not failed:
                return results
            batch = failed
        else:
            results = {}
        stats.record_untranslated(batch, str(exc))
        head = str(batch[0] if batch else "")[:40]
        logger.error(
            f"{context_label} 有 {len(batch)} 条未能翻译，已原样保留并计入未翻译条数："
            f"{head}... | {exc}"
        )
        err_msg = (
            f"有 {len(batch)} 条内容未能翻译，已保留原文（如「{head}…」）："
            f"{_batch_failure_reason(exc)}"
        )
        if error_callback:
            error_callback(err_msg)
        return {**results, **{text: text for text in batch}}


def _retry_items_individually(
    batch: list[str],
    first_error: BaseException,
    *,
    attempts: int,
    send,
    system_prompt: str,
    api_scheduler: WeightedApiScheduler | None,
    request_category: str,
    should_stop,
    error_callback,
    stats: TranslationBatchRunStats,
):
    """拆到最小仍没译出来的条目逐条单独重发（翻译参数 → 单段重试次数）。

    走到这里的是内容出错（返回条数不对、缺译文、格式坏了）：限流和接口拒绝在上面
    已经各有去处。一条单独发，模型更容易答对。重发中又遇到限流或接口拒绝，后面的
    条目不再重发，免得把一个已经在拒绝的端点再撞几十次。

    返回 (译好的, 仍失败的, 停止时没发的, 最后一个错误)。
    """
    recovered: dict = {}
    failed: list[str] = []
    stopped: list[str] = []
    last_error = first_error
    if error_callback:
        error_callback(
            f"有 {len(batch)} 条内容拆分后仍未译出，正在逐条重试（每条最多 {attempts} 次）："
            f"{_batch_failure_reason(first_error)}"
        )
    abort = False
    for index, text in enumerate(batch):
        if abort:
            failed.extend(batch[index:])
            break
        done = False
        for attempt in range(attempts):
            if should_stop and should_stop():
                break
            if attempt:
                _backoff_sleep(
                    attempt - 1,
                    base=_SPLIT_RETRY_BASE_DELAY,
                    cap=_SPLIT_RETRY_MAX_DELAY,
                    should_stop=should_stop,
                )
                if should_stop and should_stop():
                    break
            stats.record_item_retry()
            try:
                if api_scheduler is None:
                    recovered[text] = send(text)
                else:
                    with api_scheduler.slot(
                        _estimate_api_request_weight([text], system_prompt),
                        category=request_category,
                        should_stop=should_stop,
                    ):
                        if should_stop and should_stop():
                            break
                        recovered[text] = send(text)
                done = True
                break
            except ApiSchedulerAcquireCancelled:
                break
            except ApiKeyTemporarilyUnavailableError:
                raise
            except Exception as exc:  # noqa: BLE001 - the item keeps its source text
                rejected = credential_rejection(exc)
                if rejected is not None:
                    raise rejected from exc
                last_error = exc
                logger.debug(f"逐条重试第 {attempt + 1}/{attempts} 次失败：{exc!r}")
                if _is_rate_limit_error(exc) or (
                    _is_permanent_request_error(exc) and not _is_transient_request_error(exc)
                ):
                    abort = True
                    break
        if done:
            continue
        if should_stop and should_stop():
            stopped.append(text)
        else:
            failed.append(text)
    return recovered, failed, stopped, last_error


_REASON_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_REASON_URL_RE = re.compile(r"\b(?:https?|wss?)://", re.IGNORECASE)
_REASON_JSON_RE = re.compile(r"\{\s*[\"']")


def user_facing_batch_reason(value: object, *, fallback: str = "模型服务返回了错误。") -> str:
    """One plain sentence for the run log; the raw error only goes to the debug log.

    这些句子会经 error_callback 进用户的运行日志。原始异常里常有英文报文、请求
    地址和 JSON 错误体，对用户没用：humanize_error 认得出的换成中文原因，本来就是
    中文的照常显示，其余一律用兜底句（与 task_runner.user_facing_reason 同一标准，
    这里另写一份是因为 task_runner 反向依赖本模块）。
    """
    logger.debug(f"批次请求失败原始错误：{value!r}")
    sentence = humanize_error(value)
    if (
        not _REASON_CJK_RE.search(sentence)
        or _REASON_URL_RE.search(sentence)
        or _REASON_JSON_RE.search(sentence)
    ):
        return fallback
    return sentence


def _batch_failure_reason(exc: BaseException) -> str:
    """运行日志里那一行：人话 + 括号里接口的原话（HTTP 状态码 + 正文开头，已脱敏）。

    只用在运行日志（error_callback）里；给界面、报告的那句仍用 user_facing_batch_reason。
    反馈 #39：中转站每次都回 503，日志里只有「服务暂时不可用」，看不出它到底说了什么。
    """
    from core.raw_error_digest import with_raw_digest

    return with_raw_digest(user_facing_batch_reason(exc), exc)


@cancellable_text_operation
def _translate_batch_with_sources_fallback(
    batch: list[str],
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    api_scheduler: WeightedApiScheduler | None,
    request_category: str,
    should_stop,
    error_callback,
    stats: TranslationBatchRunStats,
    split_depth: int = 0,
    concurrency_round: int = 0,
    limit_since: float = 0.0,
    transient_round: int = 0,
    max_transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
    item_retries: int = 0,
    context_label: str = "Excel",
    unit_order: UnitOrder | None = None,
    context_pack: ContextPack | None = None,
    text_split_depth: int = 0,
) -> dict[str, TranslationLanguageResult]:
    if not batch:
        return {}
    if should_stop and should_stop():
        stats.record_stopped(batch)
        return {
            text: TranslationLanguageResult(text, text, source_lang="und", target_lang=target_lang)
            for text in batch
        }
    request_generation: int | None = None
    try:
        with ledger_scope(batch):
            weight = _estimate_api_request_weight(batch, system_prompt)
            stats.record_request_weight(weight)
            if api_scheduler is None:
                items = engine.translate_batch_with_sources(
                    batch, target_lang, system_prompt, source_lang="auto"
                )
            else:
                with api_scheduler.slot(
                    weight,
                    category=request_category,
                    should_stop=should_stop,
                ) as lease:
                    request_generation = lease.generation
                    if should_stop and should_stop():
                        stats.record_stopped(batch)
                        return {
                            text: TranslationLanguageResult(text, text, source_lang="und", target_lang=target_lang)
                            for text in batch
                        }
                    items = engine.translate_batch_with_sources(
                        batch, target_lang, system_prompt, source_lang="auto"
                    )
            if len(items) != len(batch):
                raise ValueError(f"返回条数不足：输入 {len(batch)}，返回 {len(items)}")
        note_limit_progress(api_scheduler, engine)
        if split_depth == 0:
            report_ok()
        return {item.source_text: item for item in items}
    except Exception as exc:  # noqa: BLE001 - retain a safe non-TM fallback
        if split_depth == 0:
            report_error(exc)
        if isinstance(exc, ApiSchedulerAcquireCancelled):
            stats.record_stopped(batch)
            return {
                text: TranslationLanguageResult(text, text, source_lang="und", target_lang=target_lang)
                for text in batch
            }
        if isinstance(exc, ApiKeyTemporarilyUnavailableError):
            raise
        if should_stop and should_stop():
            # 同 _translate_batch_with_fallback：停止打断的请求不算接口出错。
            logger.debug(f"停止期间批次请求中断：{exc!r}")
            stats.record_stopped(batch)
            return _untranslated_language_results(batch, target_lang)
        if isinstance(exc, PartialBatchError):
            in_batch = set(batch)
            kept_items = {
                text: item for text, item in exc.partial.items()
                if text in in_batch and isinstance(item, TranslationLanguageResult)
            }
            rest = [text for text in batch if text not in kept_items]
            if kept_items and rest:
                # 带编号返回（工作包 2b）：拿到的先收下，只把缺的几条交给下面原来的拆批和逐条重试。
                logger.info(f"{context_label} 一批 {len(batch)} 条里有 {len(rest)} 条没返回译文，只补这几条")
                more = _translate_batch_with_sources_fallback(
                    rest, engine=engine, target_lang=target_lang,
                    system_prompt=system_prompt, api_scheduler=api_scheduler,
                    request_category=request_category, should_stop=should_stop,
                    error_callback=error_callback, stats=stats,
                    split_depth=split_depth + 1,
                    limit_since=limit_since,
                    max_transient_retries=max_transient_retries,
                    item_retries=item_retries,
                    context_label=context_label,
                )
                return {**kept_items, **more}
        decision = handle_api_concurrency_limit(
            exc,
            scheduler=limit_scheduler_for(api_scheduler, engine),
            request_generation=request_generation,
            context_label=context_label,
            error_callback=error_callback,
            should_stop=should_stop,
        )
        if decision is not None:
            stats.record_adaptive_concurrency_decision(decision)
            limit_now = time.monotonic()
            limit_since = limit_since or limit_now
            if limit_now - limit_since >= LIMIT_RETRY_BATCH_WINDOW_SECONDS:
                # 别的批次还在过（不然调度器的 120 秒宽限早就停了任务），只有这一批一直被
                # 限流：不再拖着整个任务，照旧记为未翻译、保留原文，任务接着走。
                logger.warning(
                    f"{context_label} 这一批已被限流 {int(limit_now - limit_since)} 秒，不再重试，保留原文"
                )
                decision = None
        if decision is not None:
            if should_stop and should_stop():
                stats.record_stopped(batch)
                return _untranslated_language_results(batch, target_lang)
            _backoff_sleep(
                concurrency_round,
                base=_CONCURRENCY_RETRY_BASE_DELAY,
                cap=_CONCURRENCY_RETRY_MAX_DELAY,
                should_stop=should_stop,
                exc=exc,
            )
            if should_stop and should_stop():
                stats.record_stopped(batch)
                return _untranslated_language_results(batch, target_lang)
            return _translate_batch_with_sources_fallback(
                batch,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                api_scheduler=api_scheduler,
                request_category=request_category,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                split_depth=split_depth,
                concurrency_round=concurrency_round + 1,
                limit_since=limit_since,
                transient_round=transient_round,
                max_transient_retries=max_transient_retries,
                item_retries=item_retries,
                context_label=context_label,
            )
        # Splitting a batch cannot fix a rejected key or a missing model, and
        # the sources variant used to keep bisecting anyway — mirror the plain
        # path so a permanent failure costs one request, not fifteen.
        rejected = credential_rejection(exc)
        if rejected is not None:
            # 401/403、Key 无效、没额度：后面每一批都会同样被拒，整个任务直接失败。
            raise rejected from exc
        if _should_retry_transient(exc, transient_round, max_transient_retries):
            if not _wait_before_transient_retry(
                exc, transient_round, max_transient_retries,
                stats=stats, error_callback=error_callback, should_stop=should_stop,
            ):
                stats.record_stopped(batch)
                return _untranslated_language_results(batch, target_lang)
            return _translate_batch_with_sources_fallback(
                batch,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                api_scheduler=api_scheduler,
                request_category=request_category,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                split_depth=split_depth,
                concurrency_round=concurrency_round,
                limit_since=limit_since,
                transient_round=transient_round + 1,
                max_transient_retries=max_transient_retries,
                item_retries=item_retries,
                context_label=context_label,
            )
        size_overflow = is_context_length_error(exc) or _is_truncated_answer(exc)
        if (
            _is_permanent_request_error(exc)
            and not _split_after_slow_answer(exc, batch, split_depth)
            and not size_overflow
        ):
            logger.error(f"{context_label} 语言回报请求不再重发，已停止拆分批次：{exc}")
            if error_callback:
                error_callback(_unrecoverable_batch_message(exc, len(batch), transient_round))
            stats.record_untranslated(batch, str(exc))
            return _untranslated_language_results(batch, target_lang)

        max_depth = _MAX_CONTEXT_SPLIT_DEPTH if size_overflow else _MAX_BATCH_SPLIT_DEPTH
        can_split = (
            len(batch) > 1
            and split_depth < max_depth
            and not (should_stop and should_stop())
            and not _is_rate_limit_error(exc)
        )
        if can_split:
            stats.record_retry()
            midpoint = max(1, len(batch) // 2)
            if not size_overflow:
                _backoff_sleep(
                    split_depth,
                    base=_SPLIT_RETRY_BASE_DELAY,
                    cap=_SPLIT_RETRY_MAX_DELAY,
                    should_stop=should_stop,
                )
            left = _translate_batch_with_sources_fallback(
                batch[:midpoint], engine=engine, target_lang=target_lang,
                system_prompt=system_prompt, api_scheduler=api_scheduler,
                request_category=request_category, should_stop=should_stop,
                error_callback=error_callback, stats=stats,
                split_depth=split_depth + 1,
                max_transient_retries=_split_retries(exc, max_transient_retries),
                item_retries=item_retries,
                context_label=context_label,
                text_split_depth=text_split_depth,
            )
            right = _translate_batch_with_sources_fallback(
                batch[midpoint:], engine=engine, target_lang=target_lang,
                system_prompt=system_prompt, api_scheduler=api_scheduler,
                request_category=request_category, should_stop=should_stop,
                error_callback=error_callback, stats=stats,
                split_depth=split_depth + 1,
                max_transient_retries=_split_retries(exc, max_transient_retries),
                item_retries=item_retries,
                context_label=context_label,
                text_split_depth=text_split_depth,
            )
            return {**left, **right}
        if (
            len(batch) == 1
            and is_context_length_error(exc)
            and text_split_depth < _MAX_SINGLE_TEXT_SPLIT_DEPTH
            and not (should_stop and should_stop())
        ):
            pieces = split_oversized_text(batch[0])
            if pieces is not None:
                left_src, sep, right_src = pieces
                stats.record_retry()
                logger.warning(
                    f"{context_label} 语言回报单条超长文本触发上下文/输出上限，按标点切片重试"
                    f"（{len(batch[0])} 字 -> {len(left_src)}+{len(right_src)}，层 {text_split_depth + 1}）：{exc}"
                )
                left_res = _translate_batch_with_sources_fallback(
                    [left_src], engine=engine, target_lang=target_lang,
                    system_prompt=system_prompt, api_scheduler=api_scheduler,
                    request_category=request_category, should_stop=should_stop,
                    error_callback=error_callback, stats=stats,
                    split_depth=0,
                    max_transient_retries=_split_retries(exc, max_transient_retries),
                    item_retries=item_retries,
                    context_label=context_label,
                    text_split_depth=text_split_depth + 1,
                )
                right_res = _translate_batch_with_sources_fallback(
                    [right_src], engine=engine, target_lang=target_lang,
                    system_prompt=system_prompt, api_scheduler=api_scheduler,
                    request_category=request_category, should_stop=should_stop,
                    error_callback=error_callback, stats=stats,
                    split_depth=0,
                    max_transient_retries=_split_retries(exc, max_transient_retries),
                    item_retries=item_retries,
                    context_label=context_label,
                    text_split_depth=text_split_depth + 1,
                )
                if (
                    left_src not in stats.untranslated_sources
                    and right_src not in stats.untranslated_sources
                    and left_src not in stats.stopped_sources
                    and right_src not in stats.stopped_sources
                    and left_src in left_res
                    and right_src in right_res
                ):
                    li, ri = left_res[left_src], right_res[right_src]
                    langs = {lang for lang in (li.source_lang, ri.source_lang) if lang and lang != "und"}
                    merged_lang = next(iter(langs)) if len(langs) == 1 else ("mixed" if len(langs) > 1 else "und")
                    return {
                        batch[0]: TranslationLanguageResult(
                            batch[0],
                            f"{li.translation}{sep}{ri.translation}",
                            source_lang=merged_lang,
                            target_lang=target_lang,
                            tm_eligible=bool(li.tm_eligible and ri.tm_eligible and len(langs) == 1),
                        )
                    }
                if should_stop and should_stop():
                    stats.record_stopped(batch)
                    return _untranslated_language_results(batch, target_lang)
        recovered_items: dict[str, TranslationLanguageResult] = {}
        if item_retries > 0 and not _is_rate_limit_error(exc) and not (should_stop and should_stop()):
            def _send_one(text: str) -> TranslationLanguageResult:
                items = engine.translate_batch_with_sources(
                    [text], target_lang, system_prompt, source_lang="auto"
                )
                if len(items) != 1:
                    raise ValueError(f"返回条数不足：输入 1，返回 {len(items)}")
                return items[0]

            recovered, failed, stopped, exc = _retry_items_individually(
                batch,
                exc,
                attempts=item_retries,
                send=_send_one,
                system_prompt=system_prompt,
                api_scheduler=api_scheduler,
                request_category=request_category,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
            )
            recovered_items.update(recovered)
            if stopped:
                stats.record_stopped(stopped)
                recovered_items.update(_untranslated_language_results(stopped, target_lang))
            if not failed:
                return recovered_items
            batch = failed
        stats.record_untranslated(batch, str(exc))
        logger.error(f"{context_label} 有 {len(batch)} 条未能翻译，已原样保留并计入未翻译条数：{exc}")
        err_msg = (
            f"有 {len(batch)} 条内容未能翻译，已保留原文："
            f"{_batch_failure_reason(exc)}"
        )
        if error_callback:
            error_callback(err_msg)
        return {**recovered_items, **_untranslated_language_results(batch, target_lang)}


def _untranslated_language_results(
    batch: Sequence[str],
    target_lang: str,
) -> dict[str, TranslationLanguageResult]:
    """Hand the source text back, tagged so nothing downstream calls it a translation.

    ``source_lang="und"`` keeps these entries out of TM, and the run stats
    carry the matching untranslated count for the task result.
    """
    return {
        text: TranslationLanguageResult(
            text,
            text,
            source_lang="und",
            target_lang=target_lang,
        )
        for text in batch
    }


def _is_transient_request_error(exc: BaseException) -> bool:
    """A failure that the same request is likely to get past a few seconds later.

    5xx, 408 and timeouts / answers cut off mid-stream.  429 is not here: the
    adaptive concurrency path above owns rate limits.  Any other 4xx means the
    request itself was refused, which resending cannot change.
    """
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        status = int(status_code)
    except (TypeError, ValueError):
        status = 0
    if status:
        return status >= 500 or status == 408
    if getattr(exc, "kind", "") in _TRANSIENT_TRANSPORT_KINDS:
        return True
    return isinstance(exc, (TimeoutError, ConnectionError))


def _is_truncated_answer(exc: BaseException) -> bool:
    """模型的回答写到输出长度上限被截断（finish_reason=length / max_tokens）。

    同一批原样重发只会得到同样长、同样被截断的回答，还要再付一次钱；
    一半的量译文也短一半，所以这种错误不重发同一批，直接拆小（#281）。
    """
    return getattr(exc, "kind", "") == TRUNCATED_ANSWER


def _split_after_slow_answer(exc: BaseException, batch: Sequence[str], split_depth: int) -> bool:
    """A batch that still times out after its resends gets halved once.

    Half the items is half the answer to wait for.  Resending the same batch a
    third time would most likely time out again, and the batch was then kept
    as source text (feedback FB-20261013-UVW95F).
    """
    return (
        split_depth == 0
        and len(batch) > 1
        and getattr(exc, "kind", "") in _SLOW_ANSWER_KINDS
    )


def _split_retries(exc: BaseException, limit: int) -> int:
    # The halves of a slow batch do not resend on their own: if the server
    # does not answer at all, each batch costs two more requests, not six.
    return 0 if getattr(exc, "kind", "") in _SLOW_ANSWER_KINDS else limit


def _should_retry_transient(exc: BaseException, transient_round: int, limit: int) -> bool:
    # Only errors the layer below did not already resend: the text transport
    # marks every failure no_replay, and the failover engine marks the one
    # that ended a whole connection chain.  Engines with their own retry loop
    # (Claude, Ollama) raise unmarked errors and keep their old path.
    if transient_round >= limit or not getattr(exc, "no_replay", False):
        return False
    if is_context_length_error(exc):
        return False
    if _is_transient_request_error(exc):
        return True
    # 说不清是不是暂时的（中转站回 400、200 正文坏了、协议候选试完了……）：同一批原样再发
    # 一次。以前直接放弃，一次偶发报错就让整批原文写进文件（质量尺子 51-on，CAD 一批 10 条）。
    return transient_round == 0 and _worth_one_resend(exc)


# 换谁发、什么时候发都一样的失败：不值得再发一次。
_SETTLED_FAILURE_KINDS = frozenset({
    "cancelled", "credential", "model", "route", "parameter", TRUNCATED_ANSWER, "context_length_exceeded",
})
_SETTLED_FAILURE_STATUS = frozenset({401, 402, 403, 404, 405, 410, 429})


def _worth_one_resend(exc: BaseException) -> bool:
    """不像暂时故障、也不是密钥 / 额度 / 模型 / 权限这种定死了的拒绝。"""
    if getattr(exc, "kind", "") in _SETTLED_FAILURE_KINDS:
        return False
    if _status_of(exc) in _SETTLED_FAILURE_STATUS:
        return False
    message = str(exc or "").casefold()
    return not any(marker in message for marker in _PERMANENT_MARKERS)


def _wait_before_transient_retry(
    exc: BaseException,
    transient_round: int,
    limit: int,
    *,
    stats: TranslationBatchRunStats,
    error_callback,
    should_stop,
) -> bool:
    """Log the retry, back off, and return False if the task was stopped meanwhile."""
    stats.record_transient_retry()
    logger.warning(
        f"批次请求暂时失败，第 {transient_round + 1}/{limit} 次重发同一批：{exc!r}"
    )
    if error_callback:
        error_callback(
            f"一批翻译请求暂时失败，稍后自动重试（第 {transient_round + 1}/{limit} 次）："
            f"{_batch_failure_reason(exc)}"
        )
    _backoff_sleep(
        transient_round,
        base=_TRANSIENT_RETRY_BASE_DELAY,
        cap=_TRANSIENT_RETRY_MAX_DELAY,
        should_stop=should_stop,
        exc=exc,
    )
    return not (should_stop and should_stop())


def _unrecoverable_batch_message(exc: BaseException, count: int, transient_round: int) -> str:
    reason = _batch_failure_reason(exc)
    if transient_round:
        return f"一批翻译请求重试 {transient_round} 次后仍失败，该批 {count} 条内容已保留原文：{reason}"
    return f"一批翻译请求未成功，该批 {count} 条内容已保留原文：{reason}"


def _is_rate_limit_error(exc: BaseException) -> bool:
    """限流（429 / 并发上限）拆小批次救不了，只会把请求数放大好几倍（审计 高-7）。

    这类错误已经按退避节奏把同一批重试过了；重试用完仍被限流，这一批就记为未翻译，
    不再拆成 2、4、8 个请求去撞同一个正在限流的端点。
    """
    if is_api_concurrency_limit_error(exc):
        return True
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
    return str(status_code or "") == "429"


def _is_permanent_request_error(exc: BaseException) -> bool:
    """Return True when shrinking a batch cannot change the upstream outcome."""
    if is_context_length_error(exc):
        return False
    if getattr(exc, "no_replay", False):
        return True
    if _status_of(exc) in {400, 401, 402, 403, 404, 405, 410, 422}:
        return True
    message = str(exc or "").casefold()
    return any(marker in message for marker in _PERMANENT_MARKERS)


_PERMANENT_MARKERS = (
    "invalid api key",
    "incorrect api key",
    "unauthorized",
    "forbidden",
    "insufficient_quota",
    "billing hard limit",
    "model not found",
    "does not exist",
    "余额不足",
    "额度不足",
    "未授权",
    "模型不存在",
)


def _status_of(exc: BaseException) -> int:
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(status_code)
    except (TypeError, ValueError):
        return 0


def _validate_batch_integrity(batch: list[str], results: dict[str, str]) -> None:
    missing = [text for text in batch if text not in results]
    if missing:
        raise ValueError(f"缺少 {len(missing)} 条译文")
    if len(results) < len(set(batch)):
        raise ValueError(f"返回条数不足：输入 {len(set(batch))} 条，返回 {len(results)} 条")


def _estimate_api_request_weight(
    texts: list[str],
    system_prompt: str = "",
    *,
    chars_per_slot: int = _API_WEIGHT_CHARS_PER_SLOT,
) -> int:
    input_chars = sum(len(str(text or "")) for text in texts)
    prompt_chars = min(len(str(system_prompt or "")), _API_WEIGHT_PROMPT_CHAR_CAP)
    estimated_output_chars = int(math.ceil(input_chars * _API_WEIGHT_OUTPUT_MULTIPLIER))
    total_chars = max(1, input_chars + prompt_chars + estimated_output_chars)
    return max(1, int(math.ceil(total_chars / max(1, int(chars_per_slot)))))


@dataclass
class _ReviewContext:
    """``_apply_quality_filter`` 复查和重译要用的东西（见 core/translation_review）。"""

    engine: TranslationEngine
    system_prompt: str
    api_scheduler: WeightedApiScheduler | None
    should_stop: Callable[[], bool] | None
    error_callback: Callable[[str], None] | None
    rounds: int
    concurrency: int
    extra_check: Callable[[str, str], str] | None
    reason_lang: str
    context_label: str
    #: {原文: 前后文}：复查时随条目给模型看（core/review_context）；没有的条目不带。
    contexts: Mapping[str, str] = field(default_factory=dict)
    #: 最后一轮重译换更强的模型（core.strong_retry，细则 Q4）；``None`` 时每轮都用 ``engine``。
    strong: StrongRetry | None = None


def _harmless_echo(source: str, result, source_lang: str, target_lang: str) -> bool:
    """只因「和原文一样」没过、而原文本来就不是要翻的源语言文字（中译法文档里的英文行
    「MIT License」）：原样回来是对的，规则直接放行，不花钱问模型。各页面自己的「原样
    退回」判断（Excel 的未译标记、扩展格式的 _echoes_source、PDF 的 retained_by_model）照旧。"""
    codes = {issue.code for issue in result.issues}
    if codes != {"same_as_source"}:
        return False
    from core.translation_coverage import looks_like_source_text

    return not looks_like_source_text(source, source_lang=source_lang, target_lang=target_lang)


def quality_rule_problem(
    source: str,
    translation: str,
    target_lang: str,
    *,
    source_lang: str = "zh",
    extra_check: Callable[[str, str], str] | None = None,
    user_rules: RuleSession | None = None,
) -> str:
    """规则检查：通过返回空串，没通过返回给模型看的一句话。

    ``user_rules``：「我的规则」里的「免于复核」命中、且问题都在放行范围内的，不算没通过。"""
    problems: list[str] = []
    result = validate_translation(
        source, translation, target_lang=target_lang, source_lang=source_lang,
        profile=VALIDATION_PROFILE_STRICT,
    )
    if (
        result.is_fail
        and not _harmless_echo(source, result, source_lang, target_lang)
        and not (user_rules and user_rules.waive(source, {issue.code for issue in result.issues}))
    ):
        problems.append(describe_validation(result) or "译文没有通过自动检查")
    if extra_check is not None:
        extra = str(extra_check(source, translation) or "").strip()
        if extra and extra not in problems:
            problems.append(extra)
    return "；".join(problems)


def _retranslate_one(
    source: str,
    previous: str,
    reason: str | Sequence[str],
    *,
    review: _ReviewContext,
    target_lang: str,
    source_lang: str,
    strong: bool = False,
) -> str | None:
    """带着复查历轮指出的问题单独改稿／重译一条；失败返回 None（这一条按退回处理）。

    ``strong=True``：最后一轮，换 ``review.strong`` 的模型来改（用不了时返回 None，
    调用方照旧用翻译模型改）。"""
    engine = review.engine
    if strong:
        engine = review.strong.engine_for(review.engine) if review.strong is not None else None
        if engine is None:
            return None
    prompt = review.system_prompt + retranslation_hint(previous, reason, source=source)
    weight = _estimate_api_request_weight([source], prompt)
    try:
        with ledger_purpose("strong_retry" if strong else "revise"):
            if review.api_scheduler is None:
                partial = engine.translate_batch([source], target_lang, prompt, source_lang=source_lang)
            else:
                with review.api_scheduler.slot(
                    weight, category=API_REQUEST_CATEGORY_RECOVERY, should_stop=review.should_stop
                ):
                    partial = engine.translate_batch([source], target_lang, prompt, source_lang=source_lang)
    except ApiKeyTemporarilyUnavailableError:
        if strong:
            # 清洗模型的 key 不能用，不能让整个任务停下：这一轮改回翻译模型。
            logger.info("最后一轮重译：清洗模型的 key 暂时不能用，改回翻译模型")
            return None
        raise
    except Exception as exc:  # noqa: BLE001 - this one item keeps the old behaviour
        logger.debug(f"复查后重译失败{'（强模型）' if strong else ''}：{exc!r}")
        return None
    value = (partial or {}).get(source)
    return str(value) if value else None


def _apply_quality_filter(
    results: dict[str, str],
    target_lang: str,
    *,
    source_lang: str = "zh",
    stats: TranslationBatchRunStats | None = None,
    review: _ReviewContext | None = None,
    extra_check: Callable[[str, str], str] | None = None,
) -> None:
    """
    规则放行，没过的交给模型复查（maple 2026-10-31）：

    1. 规则（``is_translation_redundant`` 那一套 + ``extra_check``）通过的直接用；
    2. 没通过的：译文为空、有乱码这种硬伤，或者不能复查（``review`` 为空、引擎不支持
       对话、已按停止），照旧恢复成原文；
    3. 其余的一起交给 ``core.translation_review.review_and_repair``：意思一致的采用，
       不一致的带着问题重译，拿不准、出错的恢复成原文。

    恢复成原文不允许静默：每条都记入 ``stats.quality_reset_reasons``，由任务层汇入结果报告。
    """
    stats = stats if stats is not None else TranslationBatchRunStats()
    rules = _RULES.get()
    already_untranslated = stats.untranslated_sources | stats.stopped_sources
    failures: list[RuleFailure] = []
    reset_count = 0

    def reset(src: str, reason: str) -> None:
        nonlocal reset_count
        results[src] = src
        reset_count += 1
        stats.record_quality_reset(src, reason)
        # 账本：译出这条的那次调用只采用了一部分（规则不过）。
        note_rejected([src], REASON_RULE_FAILED)

    can_review = (
        review is not None
        and engine_supports_chat(review.engine)
        and not (review.should_stop and review.should_stop())
    )
    # 只因长度异常送复查的（工作包 2b）：复查不了、没答上就照用原译文，不恢复成原文。
    soft: set[str] = set()
    for src in list(results.keys()):
        if src in already_untranslated:
            # API 失败回退的条目已按「未翻译」上报过。这里译文必然等于原文，
            # 再计一次「质量校验回退」会把服务故障误报成译文质量问题，
            # 同一格子在报告里出现两条互相矛盾的 needs_action。
            # 停止时按原文占位交回的条目同理：那是还没翻，不是译坏了。
            continue
        if not should_apply_quality_filter(results[src]):
            continue
        problem = quality_rule_problem(
            src, results[src], target_lang, source_lang=source_lang, extra_check=extra_check, user_rules=rules,
        )
        if not problem:
            problem = length_anomaly(src, results[src])
            if problem:
                if not can_review:
                    continue
                soft.add(src)
        if not problem:
            continue
        if not can_review or hard_failure(results[src], src):
            reset(src, problem)
            continue
        failures.append(RuleFailure(src, results[src], problem))

    fatal: ApiKeyTemporarilyUnavailableError | None = None
    if failures and review is not None:
        stats.review_checked_count += len(failures)
        logger.info(f"{review.context_label}：{len(failures)} 条译文未通过自动检查，正在请模型复查")
        try:
            outcomes = review_and_repair(
                failures,
                engine=review.engine,
                rule_problem=lambda s, t: quality_rule_problem(
                    s, t, target_lang, source_lang=source_lang, extra_check=extra_check, user_rules=rules,
                ),
                retranslate=lambda s, prev, why: _retranslate_one(
                    s, prev, why, review=review, target_lang=target_lang, source_lang=source_lang,
                ),
                max_rounds=review.rounds,
                final_retranslate=(
                    (lambda s, prev, why: _retranslate_one(
                        s, prev, why, review=review, target_lang=target_lang, source_lang=source_lang, strong=True,
                    ))
                    if review.strong is not None
                    else None
                ),
                source_lang=source_lang,
                target_lang=target_lang,
                api_scheduler=review.api_scheduler,
                should_stop=review.should_stop,
                error_callback=review.error_callback,
                context_label=f"{review.context_label} 复查",
                reason_lang=review.reason_lang,
                concurrency=review.concurrency,
                contexts=review.contexts,
            )
        except ApiKeyTemporarilyUnavailableError as exc:
            fatal = exc
            outcomes = {}
        for failure in failures:
            outcome = outcomes.get(failure.source)
            if failure.source in soft and (
                outcome is None or (outcome.status not in {OUTCOME_ACCEPTED, OUTCOME_FIXED} and not outcome.draft)
            ):
                # 只是长度异常：没答上照用；判了不一致又没改成的，照用并标需复核，不恢复成原文。
                if outcome is not None:
                    stats.record_review_draft(failure.source, outcome.reason or failure.problem)
                continue
            if outcome is None:
                reset(failure.source, failure.problem)
            elif outcome.status == OUTCOME_ACCEPTED:
                results[failure.source] = outcome.translation
                stats.record_review_accepted(failure.source, outcome.reason)
            elif outcome.status == OUTCOME_FIXED:
                results[failure.source] = outcome.translation
                stats.record_review_fixed(failure.source)
                # 第一次的译文没用上（改稿后的才用上）：那次调用也算只采用了一部分。
                note_rejected([failure.source], REASON_RULE_FAILED)
            elif outcome.draft:
                results[failure.source] = outcome.translation
                stats.record_review_draft(failure.source, outcome.reason or failure.problem)
                note_rejected([failure.source], REASON_RULE_FAILED)
            else:
                reset(failure.source, outcome.reason or failure.problem)
        accepted, fixed, rejected = summarize_outcomes(outcomes)
        drafts = sum(1 for o in outcomes.values() if o.status not in {OUTCOME_ACCEPTED, OUTCOME_FIXED} and o.draft)
        logger.info(
            f"{review.context_label} 复查：{len(failures)} 条，意思一致已采用 {accepted} 条，"
            f"重译后通过 {fixed} 条，仍未通过 {len(failures) - accepted - fixed} 条"
            f"（其中 {drafts} 条写入最后一版、需复核）"
        )
    if reset_count > 0:
        logger.warning(f"因质量校验未通过，已强制保留 {reset_count} 条原文")
    if fatal is not None:
        raise fatal


# ── 我的规则（工作包 6.1，细则 10.8，core.user_rules） ─────────────────────────
#
# 各格式的文字翻译都经过下面这两个函数，「我的规则」只在这里接一次：同一条规则在 Excel、Word、
# PDF、CAD 和扩展格式上效果一样。没有规则（或内部开关关着）时原样调原来的函数，输出逐字节不变。

#: 规则检查（``_apply_quality_filter``）要知道这次用哪一份规则：在调用方的线程里设、用完就还原。
_RULES: contextvars.ContextVar[RuleSession | None] = contextvars.ContextVar("engine_dispatcher_rules", default=None)

_PLAIN_SIGNATURE = inspect.signature(_translate_texts_plain)
_SOURCES_SIGNATURE = inspect.signature(_translate_texts_with_sources_plain)


def _planned_concurrency(scheduler: Any, max_workers: int, batch_total: int) -> int:
    """运行日志「每次同时发送几批」：线程数、批数和调度器眼下的档位里最小的那个。

    「自动」档的线程数是能爬到的上限（64），一开始调度器只放 20 个，日志照实写 20。
    """
    planned = min(max_workers, batch_total)
    capacity = getattr(scheduler, "capacity", None)
    if isinstance(capacity, int) and capacity > 0:
        planned = min(planned, capacity)
    return planned


def translate_texts(*args, user_rules: RuleSession | None = None, **kwargs) -> dict[str, str]:
    """见 ``_translate_texts_plain``。``user_rules``：这次任务的「我的规则」（不给时看当前线程的）。"""
    session = user_rules if user_rules is not None else current_rules()
    if not session:
        return _translate_texts_plain(*args, **kwargs)
    bound = _PLAIN_SIGNATURE.bind(*args, **kwargs)
    bound.apply_defaults()
    params = bound.arguments
    stats = params.get("stats") or TranslationBatchRunStats()
    send, kept = session.split_kept(list(params["texts"] or []))
    results: dict[str, str] = {}
    if send:
        params.update(
            texts=send,
            engine=RuleEngine(params["engine"], session),
            extra_check=session.compose_check(params.get("extra_check")),
            stats=stats,
        )
        token = _RULES.set(session)
        try:
            results = _translate_texts_plain(**params)
        finally:
            _RULES.reset(token)
        _finish_user_rules(session, results, stats)
    results.update({text: text for text in kept})
    return results


def translate_texts_with_sources(
    *args, user_rules: RuleSession | None = None, **kwargs
) -> dict[str, TranslationLanguageResult]:
    """见 ``_translate_texts_with_sources_plain``。这一路没有规则检查：「核对」没通过的另走一遍
    ``translate_texts``（复查、重译，仍不行的保留原文、标需复核）。"""
    session = user_rules if user_rules is not None else current_rules()
    if not session:
        return _translate_texts_with_sources_plain(*args, **kwargs)
    bound = _SOURCES_SIGNATURE.bind(*args, **kwargs)
    bound.apply_defaults()
    params = bound.arguments
    stats = params.get("stats") or TranslationBatchRunStats()
    plain_engine = params["engine"]
    send, kept = session.split_kept(list(params["texts"] or []))
    results: dict[str, TranslationLanguageResult] = {}
    if send:
        params.update(texts=send, engine=RuleEngine(plain_engine, session), stats=stats)
        results = _translate_texts_with_sources_plain(**params)
        failing = [
            source for source, value in results.items()
            if source not in stats.untranslated_sources and session.check(source, str(value.translation or ""))
        ]
        if failing:
            logger.info(f"我的规则：{len(failing)} 条译文不符合「核对」规则，正在请模型复查")
            again = translate_texts(
                failing, plain_engine, params["target_lang"], params["system_prompt"], params["batch_size"],
                params["concurrency"], None, params.get("error_callback"),
                should_stop=params.get("should_stop"), api_scheduler=params.get("api_scheduler"),
                stats=stats, throughput_unlocked=params.get("throughput_unlocked", False),
                transient_retries=params.get("transient_retries", DEFAULT_TRANSIENT_RETRIES),
                max_chars=params.get("max_chars"), item_retries=params.get("item_retries", 0),
                context_label=params.get("context_label", "Excel"), user_rules=session,
                # 重新翻一遍：这一路有规则检查，不符合的交模型复查、带着问题重译。
                source_lang=next((str(results[s].source_lang) for s in failing if results[s].source_lang), "auto"),
            )
            for source in failing:
                if source in again:
                    results[source] = replace(results[source], translation=again[source])
        flat = {source: str(value.translation or "") for source, value in results.items()}
        _finish_user_rules(session, flat, stats)
        for source, translation in flat.items():
            if translation != results[source].translation:
                results[source] = replace(results[source], translation=translation)
    for text in kept:
        results[text] = TranslationLanguageResult(source_text=text, translation=text)
    return results


def _finish_user_rules(session: RuleSession, results: dict[str, str], stats: TranslationBatchRunStats) -> None:
    """定稿后：受保护片段再核对一遍（复查重译可能改过），不在的保留原文、标需复核；
    核对复查后仍不符合、已恢复成原文的计进报告。"""
    skip = stats.untranslated_sources | stats.stopped_sources
    for source, reason in session.verify_protected(results, skip=skip).items():
        stats.record_quality_reset(source, reason)
    session.note_check_failures({**stats.review_drafts, **stats.quality_reset_reasons})
