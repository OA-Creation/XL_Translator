"""Word-specific batching and retry helpers."""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field as dataclass_field
from math import ceil
from typing import Callable, Sequence

from loguru import logger

from core.zh_hant import is_chinese_lang
from core.api_concurrency_control import (
    ApiKeyTemporarilyUnavailableError,
    credential_rejection,
    handle_api_concurrency_limit,
    is_local_descriptor_limit_error,
    LIMIT_RETRY_BATCH_WINDOW_SECONDS,
    limit_scheduler_for,
    note_limit_progress,
    wait_for_upstream_retry_after,
)
from core.api_scheduler import (
    API_CONCURRENCY_ACTION_REDUCED,
    API_REQUEST_CATEGORY_NORMAL,
    ApiConcurrencyLimitDecision,
    ApiSchedulerAcquireCancelled,
    WeightedApiScheduler,
)
from core.engine_dispatcher import (
    _SLOW_ANSWER_KINDS,
    _should_retry_transient,
    _wait_before_transient_retry,
    is_local_engine_name,
    user_facing_batch_reason,
)
from core.language_preflight import TranslationLanguageResult
from core.prompt_cache import carry_meter
from core.request_progress import (
    BATCH_EVENT_DONE,
    BATCH_EVENT_PLAN,
    BATCH_EVENT_SENT,
    BatchRequestEvent,
    notify_batch_event,
)
from engines.base_engine import TranslationEngine
from core.call_ledger import ledger_scope, note_plan
from core.numbered_batch import PartialBatchError, stop_between_items
from core.batch_tiers import BatchFeed, FixedSizer, WaveFeed, report_error, report_ok, waves
from core.unit_order import UnitOrder, plan_batches
from core.context_pack import ContextPack
from settings import WordBatchSettings

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_SPLIT_AFTER_CHARS = set("\n。！？；;")
_SOFT_SPLIT_CHARS = set("，,、")

ProgressCallback = Callable[[int, int], None]
ErrorCallback = Callable[[str], None]
CandidateCallback = Callable[[str, str], None]
SourceResultCallback = Callable[[str, TranslationLanguageResult], None]
DrainedCallback = Callable[[], None]

_API_WEIGHT_CHARS_PER_SLOT = 4000
_API_WEIGHT_PROMPT_CHAR_CAP = 900
_API_WEIGHT_OUTPUT_MULTIPLIER = 1.15


@dataclass(frozen=True)
class WordTranslationUnit:
    source: str
    text: str
    part_index: int = 0
    part_total: int = 1

    @property
    def is_split_part(self) -> bool:
        return self.part_total > 1


@dataclass
class WordBatchRunStats:
    original_count: int = 0
    unit_count: int = 0
    batch_count: int = 0
    split_source_count: int = 0
    retry_count: int = 0
    # 接口临时故障（5xx、超时、回答中断）后同一批原样重发的次数。
    transient_retry_count: int = 0
    failed_unit_count: int = 0
    adaptive_concurrency_reductions: int = 0
    adaptive_lowest_concurrency: int = 0
    local_resource_retry_count: int = 0
    # 拆到单段仍失败、按原文交回的片段（source, part_index），逐批日志据此数「未获得译文」。
    failed_unit_keys: set[tuple[str, int]] = dataclass_field(default_factory=set)
    # 最后一个拆到单段仍失败的原因（一句人话）：全部失败时任务的失败提示用它（core/nothing_translated）。
    last_failure_reason: str = ""
    _local_resource_notice_sent: bool = False
    _resource_lock: threading.Lock = dataclass_field(default_factory=threading.Lock, repr=False)

    def record_transient_retry(self) -> None:
        with self._resource_lock:
            self.transient_retry_count += 1

    def record_local_resource_retry(self) -> bool:
        """Count local capacity retries; announce the episode only once."""
        with self._resource_lock:
            self.local_resource_retry_count += 1
            first = not self._local_resource_notice_sent
            self._local_resource_notice_sent = True
            return first

    def record_adaptive_concurrency_decision(
        self,
        decision: ApiConcurrencyLimitDecision,
    ) -> None:
        if decision.action != API_CONCURRENCY_ACTION_REDUCED:
            return
        self.adaptive_concurrency_reductions += 1
        if self.adaptive_lowest_concurrency <= 0:
            self.adaptive_lowest_concurrency = decision.current_capacity
        else:
            self.adaptive_lowest_concurrency = min(
                self.adaptive_lowest_concurrency,
                decision.current_capacity,
            )


class WordBatchIntegrityError(RuntimeError):
    """Raised when a Word batch response cannot be mapped back to every input."""


# transient_retries 的特别值：这一半来自等不到回答的批，不重发也不再拆。
_HALF_OF_SLOW_BATCH = -1


def translate_word_texts(texts: list[str], engine: TranslationEngine, *args, **kwargs) -> dict[str, str]:
    """见 ``_translate_word_texts_plain``。有「我的规则」时：保留原文的不送、原样交回；送出去的
    每批经 ``RuleEngine`` 遮住受保护片段、附上命中的附加要求。核对、免于复核在
    ``core.word_recovery_pool._evaluate_word_translation`` 里（Word 的复查重译走那里）。"""
    from core.user_rules.session import RuleEngine, current as current_rules

    session = current_rules()
    if session is None or not texts:
        return _translate_word_texts_plain(texts, engine, *args, **kwargs)
    send, kept = session.split_kept(list(texts))
    results = _translate_word_texts_plain(send, RuleEngine(engine, session), *args, **kwargs) if send else {}  # pyright: ignore[reportArgumentType] 包装同接口
    results.update({text: text for text in kept})
    return results


def _translate_word_texts_plain(
    texts: list[str],
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    batch_settings: WordBatchSettings,
    concurrency: int,
    progress_callback: ProgressCallback | None = None,
    error_callback: ErrorCallback | None = None,
    should_stop=None,
    source_lang: str = "zh",
    stats: WordBatchRunStats | None = None,
    api_scheduler: WeightedApiScheduler | None = None,
    request_category: str = API_REQUEST_CATEGORY_NORMAL,
    candidate_callback: CandidateCallback | None = None,
    report_source_languages: bool = False,
    source_result_callback: SourceResultCallback | None = None,
    drained_callback: DrainedCallback | None = None,
    request_callback: Callable[[BatchRequestEvent], None] | None = None,
    transient_retries: int = 0,
    unit_order: UnitOrder | None = None,
    sizer: FixedSizer | None = None,
    context_pack: ContextPack | None = None,
) -> dict[str, str]:
    """Translate Word paragraphs using character-budgeted batches with fallback retries.

    ``transient_retries`` resends the same batch after a 5xx, a timeout or an
    answer cut off mid-stream (翻译参数 → 失败重试次数), before it is split.

    ``request_callback`` gets the same per-batch events as ``translate_texts``
    (plan / sent / done); entries are request units, so a long paragraph split
    into parts counts once per part.

    ``unit_order`` (工作包 2a): ``texts`` are already in document order; batches
    stay inside one file and, where they can, inside one chapter or table
    (``core.unit_order.plan_batches``).  The parts of a long paragraph stay
    next to each other.

    ``sizer`` (工作包 3b): paragraphs and characters per batch follow its tier
    (core.batch_tiers); long paragraphs are still split by ``batch_settings``,
    so only the grouping changes.  Without it the batches are exactly as before.

    ``context_pack`` (工作包 3a): every request carries this batch's context
    (``core.context_pack``); with "skeleton first" on, headings and table
    headers go out as a first wave and the body waits for them.
    """
    if not texts:
        return {}
    if context_pack is not None:
        engine = context_pack.wrap(engine)

    run_stats = stats or WordBatchRunStats()
    run_stats.original_count = len(texts)

    units = _build_translation_units(texts, batch_settings)
    run_stats.unit_count = len(units)
    run_stats.split_source_count = len({unit.source for unit in units if unit.is_split_part})
    if context_pack is not None:
        parts: dict[str, list[str]] = {}
        for unit in units:
            if unit.is_split_part:
                parts.setdefault(unit.source, []).append(unit.text)
        for source, texts_of_parts in parts.items():
            context_pack.alias_parts(source, texts_of_parts)

    feed = _word_feed(units, batch_settings, unit_order=unit_order, sizer=sizer, context_pack=context_pack)
    run_stats.batch_count = feed.total
    total_units = max(len(units), 1)
    done_units = 0
    done_lock = threading.Lock()
    unit_results: dict[tuple[str, int], str] = {}
    drained_notified = False

    def _record_progress(completed: int) -> None:
        nonlocal done_units
        with done_lock:
            done_units += completed
            if progress_callback:
                progress_callback(min(done_units, total_units), total_units)

    def _notify_drained() -> None:
        nonlocal drained_notified
        if drained_notified:
            return
        drained_notified = True
        if drained_callback:
            drained_callback()

    def _translate_one_batch(index: int, batch: list[WordTranslationUnit], tier: int) -> dict[tuple[str, int], str]:
        notify_batch_event(
            request_callback,
            BatchRequestEvent(BATCH_EVENT_SENT, index=index, batch_total=feed.total, items=len(batch)),
        )
        started = time.monotonic()
        partial = feed.run(tier, lambda: _translate_units_with_fallback(
            batch,
            engine=engine,
            target_lang=target_lang,
            system_prompt=system_prompt,
            source_lang=source_lang,
            api_scheduler=api_scheduler,
            request_category=request_category,
            candidate_callback=candidate_callback,
            report_source_languages=report_source_languages,
            source_result_callback=source_result_callback,
            should_stop=should_stop,
            error_callback=error_callback,
            stats=run_stats,
            transient_retries=transient_retries,
        ))
        if request_callback is not None:
            keys = [(unit.source, unit.part_index) for unit in batch]
            notify_batch_event(
                request_callback,
                BatchRequestEvent(
                    BATCH_EVENT_DONE,
                    index=index,
                    batch_total=feed.total,
                    items=len(batch),
                    elapsed=time.monotonic() - started,
                    failed=sum(1 for key in keys if key in run_stats.failed_unit_keys),
                    # 停止后没发出去的片段不在返回结果里。
                    stopped=sum(1 for key in keys if key not in partial),
                ),
            )
        _record_progress(len(batch))
        if context_pack is not None and feed.in_first_wave(index):
            context_pack.learn(
                {unit.source: partial[(unit.source, 0)] for unit in batch if not unit.is_split_part and (unit.source, 0) in partial}
            )
        return partial

    max_workers = 1 if is_local_engine_name(engine.engine_name) else max(1, int(concurrency))
    max_workers = min(max_workers, feed.total)
    notify_batch_event(
        request_callback,
        BatchRequestEvent(BATCH_EVENT_PLAN, batch_total=feed.total, items=len(units), concurrency=max_workers),
    )
    note_plan(
        items=len(units),
        batches=feed.total,
        batch_items=feed.start_items,
        batch_chars=feed.start_chars,
        concurrency=max_workers,
    )

    try:
        _run_batches(
            feed,
            max_workers=max_workers,
            translate_one_batch=_translate_one_batch,
            notify_drained=_notify_drained,
            unit_results=unit_results,
            should_stop=should_stop,
        )
    except ApiKeyTemporarilyUnavailableError as exc:
        # 接口持续限流整轮放弃时，把已经付费拿到、整段都翻完的译文随异常带给调用方，
        # 由它决定写出已翻部分还是整批失败。
        missing_sources = {
            unit.source for unit in units if (unit.source, unit.part_index) not in unit_results
        }
        merged = _merge_unit_results(texts, units, unit_results, target_lang=target_lang)
        exc.partial_results = {  # type: ignore[attr-defined]
            source: merged[source] for source in texts if source not in missing_sources
        }
        raise
    finally:
        run_stats.batch_count = feed.total

    return _merge_unit_results(texts, units, unit_results, target_lang=target_lang)


def _run_batches(
    feed: WaveFeed[WordTranslationUnit],
    *,
    max_workers: int,
    translate_one_batch: Callable[[int, list[WordTranslationUnit], int], dict[tuple[str, int], str]],
    notify_drained: Callable[[], None],
    unit_results: dict[tuple[str, int], str],
    should_stop,
) -> None:
    if max_workers <= 1:
        for index, batch, tier in feed:
            if should_stop and should_stop():
                logger.info("Word 翻译任务收到停止信号，停止提交后续批次。")
                break
            unit_results.update(translate_one_batch(index, batch, tier))
        notify_drained()
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map: dict = {}
            # 先翻骨架时，第一波（标题、表头）全部回来之前不发正文批（core.batch_tiers.WaveFeed）。
            drained = False

            def _submit_next() -> bool:
                nonlocal drained
                if should_stop and should_stop():
                    return False
                entry = feed.take()
                if entry is None:
                    if feed.exhausted and not drained:
                        drained = True
                        notify_drained()
                    return False
                index, batch, tier = entry
                future = executor.submit(carry_meter(translate_one_batch), index, batch, tier)
                future_map[future] = index
                return True

            def _fill() -> None:
                while len(future_map) < max_workers and _submit_next():
                    pass

            _fill()

            while future_map:
                done_futures, _ = wait(tuple(future_map.keys()), return_when=FIRST_COMPLETED)
                for future in done_futures:
                    feed.finish(future_map.pop(future, 0))
                    unit_results.update(future.result())
                if not (should_stop and should_stop()):
                    _fill()


def _build_translation_units(
    texts: list[str],
    batch_settings: WordBatchSettings,
) -> list[WordTranslationUnit]:
    units: list[WordTranslationUnit] = []
    for source in texts:
        parts = _split_long_word_text(
            source,
            split_threshold=batch_settings.max_chars_per_batch,
            part_char_budget=batch_settings.max_chars_per_batch,
        )
        if len(parts) <= 1:
            units.append(WordTranslationUnit(source=source, text=source))
            continue
        for index, part in enumerate(parts):
            units.append(
                WordTranslationUnit(
                    source=source,
                    text=part,
                    part_index=index,
                    part_total=len(parts),
                )
            )
    return units


def _word_single_threshold(max_chars: int) -> int:
    """一段够这么长就自己一批。"""
    return max(max_chars // 2, min(max_chars, 1200))


def _word_feed(
    units: list[WordTranslationUnit],
    batch_settings: WordBatchSettings,
    *,
    unit_order: UnitOrder | None = None,
    sizer: FixedSizer | None = None,
    context_pack: ContextPack | None = None,
) -> WaveFeed[WordTranslationUnit]:
    if sizer is None:
        sizer = FixedSizer(min(8, batch_settings.max_paragraphs_per_batch), batch_settings.max_chars_per_batch)
    chosen = sizer

    def make(part) -> BatchFeed[WordTranslationUnit]:
        return BatchFeed(
            part,
            sizer=chosen,
            size_of=lambda unit: len(unit.text),
            place_of=(lambda unit: unit_order.place(unit.source)) if unit_order is not None else None,
            single_for=_word_single_threshold,
        )

    return waves(units, context_pack=context_pack, make=make, source_of=lambda unit: unit.source)


def _build_word_batches(
    units: list[WordTranslationUnit],
    batch_settings: WordBatchSettings,
    *,
    unit_order: UnitOrder | None = None,
) -> list[list[WordTranslationUnit]]:
    """一次切完（测试和核对用；翻译时走 ``_word_feed``，切法相同）。"""
    max_chars = max(1, batch_settings.max_chars_per_batch)
    return plan_batches(
        units,
        place_of=(lambda unit: unit_order.place(unit.source)) if unit_order is not None else (lambda _unit: None),
        size_of=lambda unit: len(unit.text),
        max_items=max(1, min(8, batch_settings.max_paragraphs_per_batch)),
        max_chars=max_chars,
        single_threshold=_word_single_threshold(max_chars),
    )


def _translate_units_with_fallback(
    units: list[WordTranslationUnit],
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    source_lang: str,
    api_scheduler: WeightedApiScheduler | None,
    request_category: str,
    candidate_callback: CandidateCallback | None,
    report_source_languages: bool,
    source_result_callback: SourceResultCallback | None,
    should_stop,
    error_callback: ErrorCallback | None,
    stats: WordBatchRunStats,
    local_resource_retry_round: int = 0,
    transient_retries: int = 0,
    transient_round: int = 0,
    limit_since: float = 0.0,
) -> dict[tuple[str, int], str]:
    if not units:
        return {}
    if should_stop and should_stop():
        return {}

    request_generation: int | None = None
    try:
        payloads = _unique_unit_texts(units)
        request_weight = estimate_api_request_weight(payloads, system_prompt)
        reported_results: dict[str, TranslationLanguageResult] = {}

        def _request_translation() -> dict[str, str]:
            if report_source_languages:
                reported = engine.translate_batch_with_sources(
                    payloads,
                    target_lang,
                    system_prompt,
                    source_lang="auto",
                )
                if len(reported) != len(payloads):
                    raise WordBatchIntegrityError(
                        f"语言回报条数不足：输入 {len(payloads)}，返回 {len(reported)}"
                    )
                reported_results.update(
                    {item.source_text: item for item in reported}
                )
                return {item.source_text: item.translation for item in reported}
            return engine.translate_batch(
                payloads,
                target_lang,
                system_prompt,
                source_lang=source_lang,
            )

        with ledger_scope(payloads), stop_between_items(should_stop):
            if api_scheduler is None:
                raw_results = _request_translation()
            else:
                with api_scheduler.slot(
                    request_weight,
                    category=request_category,
                    should_stop=should_stop,
                ) as lease:
                    request_generation = lease.generation
                    if should_stop and should_stop():
                        return {}
                    raw_results = _request_translation()
            _validate_batch_integrity(payloads, raw_results)
        note_limit_progress(api_scheduler, engine)
        report_ok()
        if source_result_callback:
            for unit in units:
                result = reported_results.get(unit.text)
                if result is not None:
                    source_result_callback(unit.source, result)
        _notify_whole_paragraph_candidates(units, raw_results, candidate_callback)
        return {
            (unit.source, unit.part_index): raw_results.get(unit.text, unit.text)
            for unit in units
        }
    except Exception as exc:  # noqa: BLE001 - fallback decides how to recover the batch
        report_error(exc)
        if isinstance(exc, ApiSchedulerAcquireCancelled):
            return {}
        if isinstance(exc, ApiKeyTemporarilyUnavailableError):
            raise
        rejected = credential_rejection(exc)
        if rejected is not None:
            # Key 被拒时拆小批次重试只会把同一个 401 再收十几遍。
            raise rejected from exc
        if isinstance(exc, PartialBatchError) and not (should_stop and should_stop()):
            done_units = [unit for unit in units if unit.text in exc.partial]
            rest_units = [unit for unit in units if unit.text not in exc.partial]
            if done_units and rest_units:
                # 带编号返回（工作包 2b）：拿到的先收下，只把缺的几条交给下面原来的拆批重试。
                logger.debug(f"Word 一批 {len(units)} 段里有 {len(rest_units)} 段没返回译文，只补这几段")
                got: dict[str, str] = {}
                for text, value in exc.partial.items():
                    if isinstance(value, TranslationLanguageResult):
                        got[text] = value.translation
                        if source_result_callback:
                            for unit in done_units:
                                if unit.text == text:
                                    source_result_callback(unit.source, value)
                    else:
                        got[text] = str(value)
                _notify_whole_paragraph_candidates(done_units, got, candidate_callback)
                more = _translate_units_with_fallback(
                    rest_units,
                    engine=engine,
                    target_lang=target_lang,
                    system_prompt=system_prompt,
                    source_lang=source_lang,
                    api_scheduler=api_scheduler,
                    request_category=request_category,
                    candidate_callback=candidate_callback,
                    report_source_languages=report_source_languages,
                    source_result_callback=source_result_callback,
                    should_stop=should_stop,
                    error_callback=error_callback,
                    stats=stats,
                    local_resource_retry_round=local_resource_retry_round,
                    transient_retries=transient_retries,
                )
                return {
                    **{(unit.source, unit.part_index): got[unit.text] for unit in done_units},
                    **more,
                }
        # Local descriptor exhaustion can include HTTP sockets and other open
        # resources. Splitting the text would start even more requests.
        if (
            api_scheduler is not None
            and is_local_descriptor_limit_error(exc)
            and local_resource_retry_round < 6
        ):
            decision = api_scheduler.register_concurrency_limit_hit(request_generation)
            stats.record_adaptive_concurrency_decision(decision)
            if stats.record_local_resource_retry() and error_callback:
                error_callback("本机同时打开的连接过多，已暂时降低发送速度并重试。")
            if should_stop and should_stop():
                return {}
            time.sleep(min(0.2 * (2 ** local_resource_retry_round), 1.5))
            return _translate_units_with_fallback(
                units,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                candidate_callback=candidate_callback,
                report_source_languages=report_source_languages,
                source_result_callback=source_result_callback,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                local_resource_retry_round=local_resource_retry_round + 1,
                transient_retries=transient_retries,
                transient_round=transient_round,
            )
        # 模型地址是本机时没有任务调度器（core.local_endpoint.settings_runs_locally），以前
        # 遇到 429 就拆批、最后放弃；本机地址也可能是转发到云端的中转程序，同样走
        # 「降到最低速度 + 120 秒宽限」。真正在本机算的模型不回 429，不受影响。
        decision = handle_api_concurrency_limit(
            exc,
            scheduler=limit_scheduler_for(api_scheduler, engine),
            request_generation=request_generation,
            context_label="Word",
            error_callback=error_callback,
            should_stop=should_stop,
        )
        if decision is not None:
            stats.record_adaptive_concurrency_decision(decision)
            limit_now = time.monotonic()
            limit_since = limit_since or limit_now
            if limit_now - limit_since >= LIMIT_RETRY_BATCH_WINDOW_SECONDS:
                # 别的批次还在过，只有这一批一直被限流（core.api_concurrency_control
                # LIMIT_RETRY_BATCH_WINDOW_SECONDS）：保留原文，任务接着走；拆小批救不了限流。
                reason = user_facing_batch_reason(exc)
                stats.failed_unit_count += len(units)
                with stats._resource_lock:
                    stats.failed_unit_keys.update((item.source, item.part_index) for item in units)
                    stats.last_failure_reason = reason
                logger.warning(f"Word 这一批已被限流 {int(limit_now - limit_since)} 秒，不再重试，保留原文")
                if error_callback:
                    error_callback(f"有 {len(units)} 段一直被限流，暂时保留原文：" + reason)
                return {(unit.source, unit.part_index): unit.text for unit in units}
            if decision.action == API_CONCURRENCY_ACTION_REDUCED:
                # 服务商说了多久后再试就按它说的等，不然立刻重发只会刷新限流窗口。
                wait_for_upstream_retry_after(exc, should_stop)
            if should_stop and should_stop():
                return {}
            return _translate_units_with_fallback(
                units,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                candidate_callback=candidate_callback,
                report_source_languages=report_source_languages,
                source_result_callback=source_result_callback,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                local_resource_retry_round=local_resource_retry_round,
                transient_retries=transient_retries,
                transient_round=transient_round,
                limit_since=limit_since,
            )

        # 服务暂时不可用（5xx、超时、回答中断）：先整批原样重发，拆小批救不了宕机的服务。
        if _should_retry_transient(exc, transient_round, transient_retries):
            if not _wait_before_transient_retry(
                exc,
                transient_round,
                transient_retries,
                stats=stats,
                error_callback=error_callback,
                should_stop=should_stop,
            ):
                return {}
            return _translate_units_with_fallback(
                units,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                candidate_callback=candidate_callback,
                report_source_languages=report_source_languages,
                source_result_callback=source_result_callback,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                local_resource_retry_round=local_resource_retry_round,
                transient_retries=transient_retries,
                transient_round=transient_round + 1,
                limit_since=limit_since,
            )

        # 一直等不到回答的：只对半拆一次，拆后不再重发（同 core.engine_dispatcher），不然一路拆到单段，每层都可能计费。
        slow = getattr(exc, "kind", "") in _SLOW_ANSWER_KINDS
        if len(units) > 1 and not (slow and transient_retries == _HALF_OF_SLOW_BATCH):
            stats.retry_count += 1
            midpoint = max(1, len(units) // 2)
            logger.debug(
                f"Word 批次响应不完整，已缩小批次重试（{len(units)} -> {midpoint}+{len(units) - midpoint}）：{exc!r}"
            )
            if error_callback:
                error_callback(
                    "一批翻译结果不完整，已拆分为更小的批次重试："
                    + user_facing_batch_reason(exc, fallback="模型返回的内容不完整。")
                )
            left = _translate_units_with_fallback(
                units[:midpoint],
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                candidate_callback=candidate_callback,
                report_source_languages=report_source_languages,
                source_result_callback=source_result_callback,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                local_resource_retry_round=local_resource_retry_round,
                transient_retries=_HALF_OF_SLOW_BATCH if slow else transient_retries,
            )
            right = _translate_units_with_fallback(
                units[midpoint:],
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                candidate_callback=candidate_callback,
                report_source_languages=report_source_languages,
                source_result_callback=source_result_callback,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                local_resource_retry_round=local_resource_retry_round,
                transient_retries=_HALF_OF_SLOW_BATCH if slow else transient_retries,
            )
            return {**left, **right}

        stats.failed_unit_count += len(units)
        reason = user_facing_batch_reason(exc)
        with stats._resource_lock:
            stats.failed_unit_keys.update((item.source, item.part_index) for item in units)
            stats.last_failure_reason = reason
        for unit in units:
            logger.debug(f"Word 单段翻译仍失败，已暂时保留原文：{unit.text[:40]}... | {exc!r}")
            if error_callback:
                error_callback(f"有一个段落仍未翻译成功，暂时保留原文（如「{unit.text[:40]}…」）：" + reason)
        return {(unit.source, unit.part_index): unit.text for unit in units}


def _unique_unit_texts(units: list[WordTranslationUnit]) -> list[str]:
    seen: set[str] = set()
    payloads: list[str] = []
    for unit in units:
        if unit.text in seen:
            continue
        seen.add(unit.text)
        payloads.append(unit.text)
    return payloads


def estimate_api_request_weight(
    texts: list[str],
    system_prompt: str = "",
    *,
    chars_per_slot: int = _API_WEIGHT_CHARS_PER_SLOT,
) -> int:
    """Estimate API request weight for the shared weighted scheduler."""
    input_chars = sum(len(str(text or "")) for text in texts)
    prompt_chars = min(len(str(system_prompt or "")), _API_WEIGHT_PROMPT_CHAR_CAP)
    estimated_output_chars = int(ceil(input_chars * _API_WEIGHT_OUTPUT_MULTIPLIER))
    total_chars = max(1, input_chars + prompt_chars + estimated_output_chars)
    return max(1, int(ceil(total_chars / max(1, int(chars_per_slot)))))


def _notify_whole_paragraph_candidates(
    units: list[WordTranslationUnit],
    raw_results: dict[str, str],
    candidate_callback: CandidateCallback | None,
) -> None:
    if candidate_callback is None:
        return
    for unit in units:
        if unit.is_split_part:
            continue
        if unit.text not in raw_results:
            continue
        try:
            candidate_callback(unit.source, raw_results[unit.text])
        except Exception as exc:  # noqa: BLE001 - callbacks must not break translation
            logger.warning(f"Word 候选译文回调失败：{exc}")


def _validate_batch_integrity(payloads: list[str], results: dict[str, str]) -> None:
    missing = [text for text in payloads if text not in results]
    if missing:
        raise WordBatchIntegrityError(f"缺少 {len(missing)} 条译文")
    if len(results) < len(payloads):
        raise WordBatchIntegrityError(
            f"返回条数不足：输入 {len(payloads)} 条，返回 {len(results)} 条"
        )


def _merge_unit_results(
    originals: list[str],
    units: list[WordTranslationUnit],
    unit_results: dict[tuple[str, int], str],
    *,
    target_lang: str,
) -> dict[str, str]:
    units_by_source: dict[str, list[WordTranslationUnit]] = {}
    for unit in units:
        units_by_source.setdefault(unit.source, []).append(unit)

    merged: dict[str, str] = {}
    for source in originals:
        source_units = sorted(
            units_by_source.get(source, [WordTranslationUnit(source=source, text=source)]),
            key=lambda unit: unit.part_index,
        )
        translated_parts = [
            str(unit_results.get((unit.source, unit.part_index), unit.text)).strip()
            for unit in source_units
        ]
        if len(source_units) == 1:
            merged[source] = translated_parts[0] if translated_parts else source
        elif any((unit.source, unit.part_index) not in unit_results for unit in source_units):
            # 停止时有几块还没发出去：整段算没翻，译文就是原文。拼出来的半截会被当成定稿，接着翻时不再翻它。
            merged[source] = source
        else:
            merged[source] = _join_translated_parts(
                translated_parts, target_lang=target_lang, source=source, source_parts=[unit.text for unit in source_units]
            )
    return merged


def _join_translated_parts(
    parts: list[str], *, target_lang: str, source: str = "", source_parts: Sequence[str] = ()
) -> str:
    """各块译文拼回一段。给了原文和它的切块时，正好在换行处切开的（单元格里的两段之间）拼回换行，
    不然译文比原文少一行，这一格就对不上了。"""
    glue = "" if is_chinese_lang(target_lang) or any(_CJK_RE.search(part) for part in parts) else " "
    breaks = _line_break_seams(source, source_parts) if len(source_parts) == len(parts) else set()
    joined = ""
    new_line = False
    for index, part in enumerate(parts):
        new_line = new_line or index in breaks
        if not part:
            continue
        if joined:
            joined += "\n" if new_line else glue
        joined += part
        new_line = False
    return joined


def _line_break_seams(source: str, source_parts: Sequence[str]) -> set[int]:
    """切块里，哪几块和前一块之间原来隔着换行（返回后一块的序号）。"""
    seams: set[int] = set()
    end = 0
    for index, part in enumerate(source_parts):
        start = source.find(part, end)
        if start < 0:
            return set()
        if index and "\n" in source[end:start]:
            seams.add(index)
        end = start + len(part)
    return seams


def _split_long_word_text(
    text: str,
    *,
    split_threshold: int,
    part_char_budget: int,
) -> list[str]:
    normalized = str(text or "").strip()
    if len(normalized) <= split_threshold:
        return [normalized]

    sentences = _split_into_safe_sentences(normalized)
    return _pack_sentences(sentences, max(1, part_char_budget))


def _split_into_safe_sentences(text: str) -> list[str]:
    sentences: list[str] = []
    buffer: list[str] = []
    length = len(text)

    for index, char in enumerate(text):
        buffer.append(char)
        should_split = char in _SPLIT_AFTER_CHARS
        if char in ".!?":
            previous_char = text[index - 1] if index > 0 else ""
            next_char = text[index + 1] if index + 1 < length else ""
            is_decimal_dot = (
                char == "."
                and previous_char.isdigit()
                and next_char.isdigit()
            )
            should_split = not is_decimal_dot and (not next_char or next_char.isspace())

        if should_split:
            _append_raw_sentence(sentences, buffer)

    _append_raw_sentence(sentences, buffer)
    return sentences or [text]


def _pack_sentences(sentences: list[str], part_char_budget: int) -> list[str]:
    """把切好的句子重新打包成不超预算的 part，**保留句间的原始分隔符**。

    分隔符（空格、换行）是句与句之间的边界信息，模型靠它判断哪里是一句话的结束、
    哪里是新的一行。原来逐句 strip 后 ``"".join`` 会把 ``'A.\\nB.\\nC.'`` 送成
    ``'A.B.C.'``——被破坏的是喂给模型的原文，译文质量下降却完全看不出来。这里的句子
    自带前导分隔符（切分点落在终止符之后），原样拼接即可复原原文，只在 part 的首尾
    去空白。
    """
    parts: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            merged = "".join(current).strip()
            if merged:
                parts.append(merged)
        current = []
        current_len = 0

    for sentence in sentences:
        stripped = sentence.strip()
        if not stripped:
            # 纯空白片段本身不是内容，但若正处在一个 part 中间，它就是句间分隔符。
            if current:
                current.append(sentence)
                current_len += len(sentence)
            continue
        if len(stripped) > part_char_budget:
            flush()
            parts.extend(_split_oversized_sentence(stripped, part_char_budget))
            continue
        if current and current_len + len(sentence) > part_char_budget:
            flush()
        current.append(sentence)
        current_len += len(sentence)

    flush()
    return [part for part in parts if part]


def _split_oversized_sentence(sentence: str, part_char_budget: int) -> list[str]:
    chunks = _split_by_delimiters(sentence, part_char_budget, _SOFT_SPLIT_CHARS)
    if chunks:
        return chunks
    chunks = _split_by_delimiters(sentence, part_char_budget, {" "})
    if chunks:
        return chunks
    return [
        sentence[index: index + part_char_budget].strip()
        for index in range(0, len(sentence), part_char_budget)
        if sentence[index: index + part_char_budget].strip()
    ]


def _split_by_delimiters(
    text: str,
    part_char_budget: int,
    delimiters: set[str],
) -> list[str]:
    chunks: list[str] = []
    buffer: list[str] = []
    for char in text:
        buffer.append(char)
        if char in delimiters and len(buffer) >= part_char_budget // 2:
            _append_sentence(chunks, buffer)
    _append_sentence(chunks, buffer)
    if len(chunks) <= 1 or any(len(chunk) > part_char_budget for chunk in chunks):
        return []
    return chunks


def _append_raw_sentence(target: list[str], buffer: list[str]) -> None:
    """原样收下这一段（含前后空白），保证 ``"".join(sentences)`` 能还原原文。"""
    if not buffer:
        return
    value = "".join(buffer)
    buffer.clear()
    if value:
        target.append(value)


def _append_sentence(target: list[str], buffer: list[str]) -> None:
    if not buffer:
        return
    value = "".join(buffer).strip()
    buffer.clear()
    if value:
        target.append(value)
