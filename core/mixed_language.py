"""Mixed-language source routing and structured translation helpers."""

from __future__ import annotations

import json
import math
import re
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Callable

from loguru import logger

from config import (
    REVIEW_MARK_COLOR_FOREIGN_NOISE_DEFAULT,
    REVIEW_MARK_COLOR_UNRESOLVED_DEFAULT,
    REVIEW_MARK_FOREIGN_NOISE,
    REVIEW_MARK_UNRESOLVED,
)
from core.call_ledger import with_purpose
from core.zh_hant import is_chinese_lang
from core.api_concurrency_control import (
    ApiKeyTemporarilyUnavailableError,
    handle_api_concurrency_limit,
)
from core.api_scheduler import (
    API_REQUEST_CATEGORY_NORMAL,
    API_REQUEST_CATEGORY_RECOVERY,
    ApiSchedulerAcquireCancelled,
    WeightedApiScheduler,
)
from core.text_language import FOREIGN, classify_text_language, has_latin_words
from core.engine_dispatcher import user_facing_batch_reason
from core.language_registry import get_source_lang_display, get_target_lang_prompt_name
from core.prompt_cache import carry_meter
from core.translation_filter import (
    TranslationValidationResult,
    validate_translation,
)
from engines.base_engine import (
    TranslationEngine,
    engine_supports_chat,
    strip_markdown_json,
)

MIXED_ACTION_EXISTING_BILINGUAL = "existing_bilingual"
MIXED_ACTION_TRANSLATE = "translate"
MIXED_ACTION_FOREIGN_NOISE = "foreign_noise_suspected"
MIXED_ACTION_UNCERTAIN = "uncertain"
MIXED_LANGUAGE_ACTIONS = {
    MIXED_ACTION_EXISTING_BILINGUAL,
    MIXED_ACTION_TRANSLATE,
    MIXED_ACTION_FOREIGN_NOISE,
    MIXED_ACTION_UNCERTAIN,
}

MIXED_MARK_UNRESOLVED = REVIEW_MARK_UNRESOLVED
MIXED_MARK_FOREIGN_NOISE = REVIEW_MARK_FOREIGN_NOISE

MIXED_COLOR_UNRESOLVED = REVIEW_MARK_COLOR_UNRESOLVED_DEFAULT
MIXED_COLOR_FOREIGN_NOISE = REVIEW_MARK_COLOR_FOREIGN_NOISE_DEFAULT

SHORT_LABEL_MAX_CJK = 12
SHORT_LABEL_MAX_LENGTH = 60
LONG_BODY_RESIDUAL_LATIN_THRESHOLD = 4
DEFAULT_MIXED_RETRY_ATTEMPTS = 3
DEFAULT_MIXED_MAX_BATCH_CHARS = 6000
_API_WEIGHT_CHARS_PER_SLOT = 4000
_API_WEIGHT_PROMPT_CHAR_CAP = 5000
_API_WEIGHT_OUTPUT_MULTIPLIER = 1.4

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]")
_LATIN_LETTER_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]")
_WHITESPACE_RE = re.compile(r"\s+")

_STANDARD_RE = re.compile(r"\b(?:GB/T|ISO|EN|ASTM|DIN|IEC|JIS|BS)\b", re.IGNORECASE)
_UNIT_TOKEN_PATTERN = (
    r"(?:mpa|kpa|mm|cm|km|kg|kn|kv|kw|hz|m2|m3|m²|m³|pa|m|g|t|n|v|w)"
)
_UNIT_RE = re.compile(
    rf"(?<![A-Za-zÀ-ÖØ-öø-ÿ]){_UNIT_TOKEN_PATTERN}(?![A-Za-zÀ-ÖØ-öø-ÿ])",
    re.IGNORECASE,
)
_MODEL_RE = re.compile(
    r"\b(?:"
    r"C\d{1,3}|"
    r"DN\d+[A-Z]?|"
    r"PN\d+|"
    r"HRB\d+|"
    r"HPB\d+|"
    r"M\d+|"
    r"A\d+(?:\.\d+)?|"
    r"PDF-\d+|"
    r"[A-Z]{1,4}-\d+[A-Z0-9-]*"
    r")\b",
    re.IGNORECASE,
)
_UPPER_ABBR_RE = re.compile(r"\b[A-Z]{2,8}\b")


@dataclass(frozen=True)
class MixedLanguageDecision:
    is_mixed: bool
    reason: str = ""


@dataclass
class MixedLanguageResult:
    source: str
    action: str = MIXED_ACTION_UNCERTAIN
    translation: str = ""
    note: str = ""
    accepted_by: str = ""
    validation: TranslationValidationResult = field(default_factory=TranslationValidationResult)
    # 仅输出译文时，译文里原样留着的非目标语言外文片段（见 leftover_foreign_fragments）。
    leftover: tuple[str, ...] = ()
    # 模型真的这样答过。停止、请求失败时程序自己填的「拿不准」不是，续译时要再问。
    from_model: bool = False
    # 重试或复查有请求没答成（断线、限流、没余额）：这个结果还不算定，续译时再补。
    cut_short: bool = False

    @property
    def has_translation(self) -> bool:
        return self.action in {MIXED_ACTION_TRANSLATE, MIXED_ACTION_FOREIGN_NOISE} and bool(
            self.translation.strip()
        )

    @property
    def mark_kind(self) -> str | None:
        """要不要给这条上复核底色，上哪一种。

        只有两种情况值得上色：原文里混着疑似写错的外文（要对着原件看），或者
        程序拿不准、把原文原样留在了输出里（译文根本没出来）。

        语义仲裁判定"这条译文和原文等义"的那一类**不上色**——它是程序自己判过
        并放行的，用户没有任何事要做。以前它有自己的一种底色，实测下来一份文档
        里大半的标记都是这一类，用户挨个点开发现全都没事，下一次就整片跳过，
        真正的问题跟着一起被跳过。

        这个属性只有 Excel 那条路在读（core/task_runner.py 的混合语言分支）。
        Excel 的复核清单是跟着底色走的：不上色 = 不进清单，语义接受的单元格
        改完之后在结构化结果里只剩运行日志里的一个计数。这是有意的——那份清单
        叫"需复核"，一条已经判定没问题的内容本来就不该出现在里面，"需复核 N"
        这个数字也因此变准了。Word 侧不一样，它另有一份质量报告分"已自动处理"
        和"需人工复核"两栏，语义接受的段落照旧记在前一栏里。
        """
        if self.action == MIXED_ACTION_FOREIGN_NOISE:
            return MIXED_MARK_FOREIGN_NOISE
        if self.action == MIXED_ACTION_UNCERTAIN:
            return MIXED_MARK_UNRESOLVED
        if self.leftover:
            # 重试过仍夹着外文：译文照写，但这格要人看一眼。
            return MIXED_MARK_UNRESOLVED
        return None


@dataclass
class MixedLanguageRunStats:
    input_count: int = 0
    mixed_batch_count: int = 0
    retry_count: int = 0
    failed_count: int = 0
    semantic_check_count: int = 0
    semantic_accepted_count: int = 0
    action_counts: dict[str, int] = field(default_factory=dict)
    adaptive_concurrency_reductions: int = 0
    adaptive_lowest_concurrency: int = 0

    def record_result(self, result: MixedLanguageResult) -> None:
        self.action_counts[result.action] = self.action_counts.get(result.action, 0) + 1

    def record_adaptive_concurrency_decision(self, decision) -> None:
        self.adaptive_concurrency_reductions += 1
        current = int(getattr(decision, "current_capacity", 0) or 0)
        if self.adaptive_lowest_concurrency <= 0:
            self.adaptive_lowest_concurrency = current
        elif current > 0:
            self.adaptive_lowest_concurrency = min(self.adaptive_lowest_concurrency, current)


def classify_mixed_language_source(
    text: str,
    *,
    target_lang: str,
    source_lang: str = "zh",
) -> MixedLanguageDecision:
    """Return whether one source should use the mixed-language path."""
    source = str(text or "").strip()
    if not source or is_chinese_lang(target_lang):
        return MixedLanguageDecision(False)
    if source_lang != "zh":
        return MixedLanguageDecision(False)
    if not _CJK_RE.search(source) or not _LATIN_RE.search(source):
        return MixedLanguageDecision(False)

    compact = _WHITESPACE_RE.sub(" ", source)
    cjk_count = len(_CJK_RE.findall(source))
    if cjk_count <= SHORT_LABEL_MAX_CJK and len(compact) <= SHORT_LABEL_MAX_LENGTH:
        return MixedLanguageDecision(True, "short_label")

    residual = _strip_long_body_whitelist(source)
    residual_latin_count = len(_LATIN_LETTER_RE.findall(residual))
    if residual_latin_count > LONG_BODY_RESIDUAL_LATIN_THRESHOLD:
        return MixedLanguageDecision(True, "long_body")
    return MixedLanguageDecision(False)


def split_mixed_language_sources(
    texts: list[str],
    *,
    target_lang: str,
    source_lang: str = "zh",
) -> tuple[list[str], list[str]]:
    """Split sources into normal and mixed-language groups while preserving order."""
    normal: list[str] = []
    mixed: list[str] = []
    for text in texts:
        decision = classify_mixed_language_source(
            text,
            target_lang=target_lang,
            source_lang=source_lang,
        )
        if decision.is_mixed:
            mixed.append(text)
        else:
            normal.append(text)
    return normal, mixed


def translate_mixed_language_texts(texts: list[str], *, system_prompt: str, **kwargs) -> dict[str, MixedLanguageResult]:
    """混合语言翻译入口：有「我的规则」时先经 ``core.user_rules.mixed`` 处理，见那里的说明。"""
    from core.user_rules.session import current as current_rules

    session = current_rules()
    if session is None or not texts:
        return _translate_mixed_language_texts_plain(texts, system_prompt=system_prompt, **kwargs)
    from core.user_rules import mixed as rules_mixed

    return rules_mixed.run(session, list(texts), _translate_mixed_language_texts_plain, system_prompt, kwargs)


def _translate_mixed_language_texts_plain(
    texts: list[str],
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    source_lang: str = "zh",
    concurrency: int = 1,
    max_items_per_batch: int = 8,
    max_chars_per_batch: int = DEFAULT_MIXED_MAX_BATCH_CHARS,
    retry_attempts: int = DEFAULT_MIXED_RETRY_ATTEMPTS,
    progress_callback: Callable[[int, int], None] | None = None,
    error_callback: Callable[[str], None] | None = None,
    should_stop=None,
    api_scheduler: WeightedApiScheduler | None = None,
    request_category: str = API_REQUEST_CATEGORY_NORMAL,
    stats: MixedLanguageRunStats | None = None,
    drained_callback: Callable[[], None] | None = None,
    translation_only: bool = False,
) -> dict[str, MixedLanguageResult]:
    """Translate mixed-language sources with structured actions keyed by source text.

    ``translation_only``: the output file drops the source, so a result must
    carry the whole meaning in the target language — no ``existing_bilingual``
    and no foreign fragment left in the translation.
    """
    if not texts:
        return {}

    run_stats = stats or MixedLanguageRunStats()
    run_stats.input_count = len(texts)
    batches = _build_mixed_batches(
        texts,
        max_items=max_items_per_batch,
        max_chars=max_chars_per_batch,
    )
    run_stats.mixed_batch_count = len(batches)
    results: dict[str, MixedLanguageResult] = {}
    done_count = 0
    lock = threading.Lock()
    drained_notified = False

    def _record_progress(completed: int) -> None:
        nonlocal done_count
        with lock:
            done_count += completed
            if progress_callback:
                progress_callback(min(done_count, len(texts)), len(texts))

    def _notify_drained() -> None:
        nonlocal drained_notified
        if drained_notified:
            return
        drained_notified = True
        if drained_callback:
            drained_callback()

    # 续译记账（core.translation_core.resume_ledger.MixedMemo）：上次记过的不再问，这次问到的记下。不续译时没有。
    memo = getattr(engine, "mixed_memo", None)

    def _recall(batch: list[str]) -> tuple[dict[str, MixedLanguageResult], dict[str, MixedLanguageResult]]:
        """这一批里上次记过的：（已经定了的, 还要照常重试、复查的）。"""
        settled: dict[str, MixedLanguageResult] = {}
        answered: dict[str, MixedLanguageResult] = {}
        if memo is None:
            return settled, answered
        for source in batch:
            entry = memo.get(source, translation_only=translation_only)
            if entry is None or entry[0] not in MIXED_LANGUAGE_ACTIONS:
                continue
            action, translation, note, accepted_by, done = entry
            result = _check_mixed_result(
                MixedLanguageResult(
                    source=source, action=action, translation=translation, note=note, accepted_by=accepted_by,
                    from_model=True,
                ),
                target_lang=target_lang,
                source_lang=source_lang,
                translation_only=translation_only,
            )
            (settled if done else answered)[source] = result
        return settled, answered

    def _remember(result: MixedLanguageResult, *, settled: bool) -> None:
        if memo is not None and result.from_model:
            memo.put(
                result.source,
                (result.action, result.translation, result.note, result.accepted_by, settled),
                translation_only=translation_only,
            )

    def _finished(result: MixedLanguageResult, *, recovered: bool) -> None:
        """一句走完了：马上记下，后面的句子停在半路也不影响它。"""
        good = result.action != MIXED_ACTION_UNCERTAIN and not _mixed_result_needs_recovery(
            result, translation_only=translation_only
        )
        if recovered and not good and (result.cut_short or (should_stop and should_stop())):
            return  # 停止打断了重试或复查，或者它们没答成：没定，续译时接着做。
        _remember(result, settled=True)

    def _translate_one_batch(batch: list[str]) -> dict[str, MixedLanguageResult]:
        settled, answered = _recall(batch)
        partial = _translate_mixed_batch_with_fallback(
            [text for text in batch if text not in settled and text not in answered],
            engine=engine,
            target_lang=target_lang,
            system_prompt=system_prompt,
            source_lang=source_lang,
            api_scheduler=api_scheduler,
            request_category=request_category,
            retry_attempts=retry_attempts,
            should_stop=should_stop,
            error_callback=error_callback,
            stats=run_stats,
            translation_only=translation_only,
        )
        for result in partial.values():
            _remember(result, settled=False)
        partial = {**answered, **partial}
        recovered = _recover_failed_mixed_results(
            partial,
            engine=engine,
            target_lang=target_lang,
            system_prompt=system_prompt,
            source_lang=source_lang,
            api_scheduler=api_scheduler,
            retry_attempts=retry_attempts,
            should_stop=should_stop,
            error_callback=error_callback,
            stats=run_stats,
            translation_only=translation_only,
            on_finished=_finished,
        )
        _record_progress(len(batch))
        return {**settled, **recovered}

    max_workers = max(1, int(concurrency or 1))
    max_workers = min(max_workers, len(batches))

    if max_workers <= 1:
        for batch in batches:
            if should_stop and should_stop():
                break
            results.update(_translate_one_batch(batch))
        _notify_drained()
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map: dict = {}
            batch_iter = iter(batches)

            def _submit_next() -> bool:
                if should_stop and should_stop():
                    return False
                try:
                    batch = next(batch_iter)
                except StopIteration:
                    _notify_drained()
                    return False
                future = executor.submit(carry_meter(_translate_one_batch), batch)
                future_map[future] = batch
                return True

            for _ in range(max_workers):
                if not _submit_next():
                    break

            while future_map:
                done_futures, _ = wait(tuple(future_map.keys()), return_when=FIRST_COMPLETED)
                for future in done_futures:
                    future_map.pop(future, None)
                    results.update(future.result())
                    if not (should_stop and should_stop()):
                        _submit_next()

    for text in texts:
        result = results.setdefault(text, _uncertain_result(text, note="missing_result"))
        run_stats.record_result(result)
    return results


_LATIN_RUN_RE = re.compile(
    r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’-]*(?:[ \t]+[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’-]*)*"
)
_REPEATED_PHRASE_RE = re.compile(
    r"(?<!\w)(?P<phrase>\w[\w'’-]*(?:\s+\w[\w'’-]*){0,5})(?P<gap>\s+)(?P=phrase)(?!\w)",
    re.IGNORECASE,
)


def collapse_echoed_repeat(translation: str, source: str) -> str:
    """Drop a phrase the model wrote twice because it was already in the source.

    「合计 Total」译成法文时，模型把「合计」译成 Total、又把原文里的 Total 照抄，
    得到「Total Total」。只合并原文里出现过、原文本身又没有连写两遍的短语，
    正常的叠词不受影响。
    """
    text = str(translation or "")
    folded_source = _WHITESPACE_RE.sub(" ", str(source or "")).casefold()

    def _merge(match: re.Match) -> str:
        phrase = match.group("phrase")
        if not any(char.isalpha() for char in phrase):
            return match.group(0)  # 「1 1/2 inch」「2 2-core cables」：挨着的两个数不是重复
        folded = _WHITESPACE_RE.sub(" ", phrase).casefold()
        if folded not in folded_source or f"{folded} {folded}" in folded_source:
            return match.group(0)
        return phrase

    while True:
        merged = _REPEATED_PHRASE_RE.sub(_merge, text)
        if merged == text:
            return text
        text = merged


def leftover_foreign_fragments(source: str, translation: str, *, target_lang: str) -> list[str]:
    """Latin-script fragments of ``source`` copied verbatim into ``translation``
    although they are clearly not in the target language.

    只认有把握的：片段要有真正的词（型号、缩写不算），词表判成「不是目标语言」，
    并且整段原样出现在译文里。判不准的（如 Rebar）不报，避免把专名当成漏译。
    """
    found: list[str] = []
    for match in _LATIN_RUN_RE.finditer(str(source or "")):
        fragment = match.group(0).strip(" \t-'’")
        if not has_latin_words(fragment):
            continue
        if classify_text_language(fragment, target_lang) != FOREIGN:
            continue
        # 边界只看字母：「Rebar HRB400」里片段是「Rebar HRB」，后面紧跟数字。
        pattern = (
            r"(?<![A-Za-zÀ-ÖØ-öø-ÿ])"
            + r"\s+".join(re.escape(word) for word in fragment.split())
            + r"(?![A-Za-zÀ-ÖØ-öø-ÿ])"
        )
        if re.search(pattern, str(translation or ""), re.IGNORECASE) and fragment not in found:
            found.append(fragment)
    return found


def _check_mixed_result(
    result: MixedLanguageResult,
    *,
    target_lang: str,
    source_lang: str,
    translation_only: bool,
) -> MixedLanguageResult:
    if result.has_translation:
        result.translation = collapse_echoed_repeat(result.translation, result.source)
        result.validation = validate_translation(
            result.source,
            result.translation,
            target_lang=target_lang,
            source_lang=source_lang,
        )
        if translation_only:
            result.leftover = tuple(
                leftover_foreign_fragments(result.source, result.translation, target_lang=target_lang)
            )
        _apply_user_exemptions(result)
    return result


def _apply_user_exemptions(result: MixedLanguageResult) -> None:
    """「我的规则」里的「免于复核」：官方检查报的问题都被放行时，这条按通过处理。"""
    from core.user_rules.model import EXEMPT_RESIDUAL
    from core.user_rules.session import current as current_rules

    session = current_rules()
    if session is None:
        return
    if result.validation.is_fail and session.waive(result.source, {issue.code for issue in result.validation.issues}):
        result.validation = TranslationValidationResult()
    if result.leftover and EXEMPT_RESIDUAL in session.exempted(result.source):
        result.leftover = ()


def _strip_long_body_whitelist(text: str) -> str:
    stripped = _STANDARD_RE.sub(" ", text)
    stripped = _UNIT_RE.sub(" ", stripped)
    stripped = _MODEL_RE.sub(" ", stripped)
    stripped = _UPPER_ABBR_RE.sub(" ", stripped)
    return stripped


def _build_mixed_batches(
    texts: list[str],
    *,
    max_items: int,
    max_chars: int,
) -> list[list[str]]:
    batches: list[list[str]] = []
    current: list[str] = []
    current_chars = 0
    item_limit = max(1, int(max_items or 1))
    char_limit = max(1, int(max_chars or 1))

    def flush() -> None:
        nonlocal current, current_chars
        if current:
            batches.append(current)
        current = []
        current_chars = 0

    for text in texts:
        text_chars = len(str(text or ""))
        if text_chars >= char_limit:
            flush()
            batches.append([text])
            continue
        if len(current) >= item_limit or (current and current_chars + text_chars > char_limit):
            flush()
        current.append(text)
        current_chars += text_chars
    flush()
    return batches


def _translate_mixed_batch_with_fallback(
    batch: list[str],
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    source_lang: str,
    api_scheduler: WeightedApiScheduler | None,
    request_category: str,
    retry_attempts: int,
    should_stop,
    error_callback,
    stats: MixedLanguageRunStats,
    translation_only: bool = False,
) -> dict[str, MixedLanguageResult]:
    if not batch:
        return {}
    if should_stop and should_stop():
        return {text: _uncertain_result(text, note="stopped") for text in batch}

    request_generation: int | None = None
    try:
        request_weight = _estimate_mixed_request_weight(batch, system_prompt)
        if api_scheduler is None:
            raw_results = _translate_mixed_batch_once(
                batch,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                retry_hint=False,
                translation_only=translation_only,
            )
        else:
            with api_scheduler.slot(
                request_weight,
                category=request_category,
                should_stop=should_stop,
            ) as lease:
                request_generation = lease.generation
                if should_stop and should_stop():
                    return {text: _uncertain_result(text, note="stopped") for text in batch}
                raw_results = _translate_mixed_batch_once(
                    batch,
                    engine=engine,
                    target_lang=target_lang,
                    system_prompt=system_prompt,
                    source_lang=source_lang,
                    retry_hint=False,
                    translation_only=translation_only,
                )
        return _validate_mixed_results(
            raw_results,
            target_lang=target_lang,
            source_lang=source_lang,
            translation_only=translation_only,
        )
    except Exception as exc:  # noqa: BLE001 - fallback controls degradation
        if isinstance(exc, ApiSchedulerAcquireCancelled):
            return {text: _uncertain_result(text, note="stopped") for text in batch}
        if isinstance(exc, ApiKeyTemporarilyUnavailableError):
            raise
        if should_stop and should_stop():
            # 停止打断的在途请求不是「没能翻译」：按停止占位交回，调用方据此保留原文
            # 待续译，不标复核、不在日志里报失败。
            return {text: _uncertain_result(text, note="stopped") for text in batch}
        if api_scheduler is not None:
            decision = handle_api_concurrency_limit(
                exc,
                scheduler=api_scheduler,
                request_generation=request_generation,
                context_label="混合语言",
                error_callback=error_callback,
                # 限流退避一睡就是几十秒，不把停止标志交给它，用户点了停止也要
                # 先睡满才轮得到下面那句检查。
                should_stop=should_stop,
            )
            if decision is not None:
                stats.record_adaptive_concurrency_decision(decision)
                if should_stop and should_stop():
                    return {text: _uncertain_result(text, note="stopped") for text in batch}
                return _translate_mixed_batch_with_fallback(
                    batch,
                    engine=engine,
                    target_lang=target_lang,
                    system_prompt=system_prompt,
                    source_lang=source_lang,
                    api_scheduler=api_scheduler,
                    request_category=request_category,
                    retry_attempts=retry_attempts,
                    should_stop=should_stop,
                    error_callback=error_callback,
                    stats=stats,
                    translation_only=translation_only,
                )

        if len(batch) > 1 and not (should_stop and should_stop()):
            midpoint = max(1, len(batch) // 2)
            stats.retry_count += 1
            # 拆批的数字和原始异常只给排查用（见 core/word_batching.py 同一处），
            # 运行日志里说一句人话就够了。
            logger.debug(
                "混合语言批次响应无法解析，已缩小批次重试"
                f"（{len(batch)} -> {midpoint}+{len(batch) - midpoint}）：{exc!r}"
            )
            if error_callback:
                error_callback(
                    "有一批夹杂多种语言的内容未获得可用结果，已拆分为更小的批次重试："
                    + user_facing_batch_reason(exc, fallback="模型返回的内容不完整。")
                )
            left = _translate_mixed_batch_with_fallback(
                batch[:midpoint],
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                retry_attempts=retry_attempts,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                translation_only=translation_only,
            )
            right = _translate_mixed_batch_with_fallback(
                batch[midpoint:],
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                request_category=request_category,
                retry_attempts=retry_attempts,
                should_stop=should_stop,
                error_callback=error_callback,
                stats=stats,
                translation_only=translation_only,
            )
            return {**left, **right}

        stats.failed_count += len(batch)
        logger.debug(f"混合语言单条解析失败，已保留原文：{str(batch[0])[:40]}... | {exc!r}")
        if error_callback:
            error_callback(
                f"有一处夹杂多种语言的内容未能翻译，已保留原文（如「{str(batch[0])[:40]}…」）："
                + user_facing_batch_reason(exc, fallback="模型返回的内容不完整。")
            )
        return {text: _uncertain_result(text, note=str(exc)) for text in batch}


@with_purpose("mixed")
def _translate_mixed_batch_once(
    batch: list[str],
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    source_lang: str,
    retry_hint: bool,
    translation_only: bool = False,
) -> list[MixedLanguageResult]:
    if not engine_supports_chat(engine):
        raise NotImplementedError(f"{engine.__class__.__name__} 不支持混合语言结构化调用")

    entries = [
        {"id": f"m{index:04d}", "text": text}
        for index, text in enumerate(batch, 1)
    ]
    id_to_source = {entry["id"]: entry["text"] for entry in entries}
    raw = engine.chat(
        _build_mixed_translation_prompt(
            target_lang=target_lang,
            source_lang=source_lang,
            base_prompt=system_prompt,
            retry_hint=retry_hint,
            translation_only=translation_only,
        ),
        json.dumps(entries, ensure_ascii=False),
    )
    payload = _loads_json(raw)
    if not isinstance(payload, list):
        raise ValueError("混合语言响应不是 JSON 数组")

    seen: set[str] = set()
    results: list[MixedLanguageResult] = []
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("混合语言响应项不是对象")
        item_id = str(item.get("id") or "").strip()
        if item_id not in id_to_source:
            raise ValueError(f"混合语言响应包含未知 id：{item_id}")
        if item_id in seen:
            raise ValueError(f"混合语言响应重复 id：{item_id}")
        seen.add(item_id)
        action = str(item.get("action") or "").strip()
        if action not in MIXED_LANGUAGE_ACTIONS:
            raise ValueError(f"混合语言 action 无效：{action}")
        translation = str(item.get("translation") or "").strip()
        if action in {MIXED_ACTION_TRANSLATE, MIXED_ACTION_FOREIGN_NOISE} and not translation:
            raise ValueError(f"混合语言 action={action} 缺少译文")
        results.append(
            MixedLanguageResult(
                source=id_to_source[item_id],
                action=action,
                translation=translation,
                note=str(item.get("note") or "").strip(),
                from_model=True,
            )
        )

    missing = [entry_id for entry_id in id_to_source if entry_id not in seen]
    if missing:
        raise ValueError(f"混合语言响应缺少 {len(missing)} 条结果")
    return results


def _validate_mixed_results(
    raw_results: list[MixedLanguageResult],
    *,
    target_lang: str,
    source_lang: str,
    translation_only: bool = False,
) -> dict[str, MixedLanguageResult]:
    results: dict[str, MixedLanguageResult] = {}
    for result in raw_results:
        results[result.source] = _check_mixed_result(
            result,
            target_lang=target_lang,
            source_lang=source_lang,
            translation_only=translation_only,
        )
    return results


def _recover_failed_mixed_results(
    results: dict[str, MixedLanguageResult],
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    source_lang: str,
    api_scheduler: WeightedApiScheduler | None,
    retry_attempts: int,
    should_stop,
    error_callback,
    stats: MixedLanguageRunStats,
    translation_only: bool = False,
    on_finished: Callable[..., None] | None = None,
) -> dict[str, MixedLanguageResult]:
    recovered: dict[str, MixedLanguageResult] = {}
    for source, result in results.items():
        failed = _mixed_result_needs_recovery(result, translation_only=translation_only)
        recovered[source] = result if not failed else _recover_one_mixed_result(
            result,
            engine=engine,
            target_lang=target_lang,
            system_prompt=system_prompt,
            source_lang=source_lang,
            api_scheduler=api_scheduler,
            retry_attempts=retry_attempts,
            should_stop=should_stop,
            error_callback=error_callback,
            stats=stats,
            translation_only=translation_only,
        )
        if on_finished is not None:
            on_finished(recovered[source], recovered=failed)
    return recovered


def _mixed_result_needs_recovery(result: MixedLanguageResult, *, translation_only: bool = False) -> bool:
    if translation_only and result.action == MIXED_ACTION_EXISTING_BILINGUAL:
        return True
    return result.has_translation and (result.validation.is_fail or bool(result.leftover))


def _recover_one_mixed_result(
    result: MixedLanguageResult,
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    source_lang: str,
    api_scheduler: WeightedApiScheduler | None,
    retry_attempts: int,
    should_stop,
    error_callback,
    stats: MixedLanguageRunStats,
    translation_only: bool = False,
) -> MixedLanguageResult:
    if should_stop and should_stop():
        return _uncertain_result(result.source, note="stopped")

    futures = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures.append(
            executor.submit(
                carry_meter(_retry_one_mixed_source),
                result.source,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                api_scheduler=api_scheduler,
                retry_attempts=retry_attempts,
                should_stop=should_stop,
                stats=stats,
                translation_only=translation_only,
            )
        )
        if engine_supports_chat(engine):
            futures.append(
                executor.submit(
                    carry_meter(_semantic_review_mixed_result),
                    result,
                    engine=engine,
                    target_lang=target_lang,
                    source_lang=source_lang,
                    api_scheduler=api_scheduler,
                    stats=stats,
                    should_stop=should_stop,
                    translation_only=translation_only,
                )
            )
        pending = set(futures)
        fallback: MixedLanguageResult | None = None
        cut_short = False
        while pending:
            done, pending = wait(tuple(pending), return_when=FIRST_COMPLETED)
            for future in done:
                try:
                    candidate = future.result()
                except Exception as exc:  # noqa: BLE001 - another recovery branch may still succeed
                    # 另一条恢复分支可能还会成功，这里不打扰用户。
                    logger.debug(f"混合语言恢复分支失败：{exc!r}")
                    cut_short = True
                    continue
                if candidate is None:
                    continue
                cut_short = cut_short or candidate.cut_short
                if fallback is None:
                    fallback = candidate
                if (
                    not _mixed_result_needs_recovery(candidate, translation_only=translation_only)
                    and candidate.action != MIXED_ACTION_UNCERTAIN
                ):
                    return candidate

    stats.failed_count += 1
    if fallback is None:
        return _uncertain_result(result.source, note="recovery_failed")
    fallback.cut_short = cut_short
    return fallback


def _retry_one_mixed_source(
    source: str,
    *,
    engine: TranslationEngine,
    target_lang: str,
    system_prompt: str,
    source_lang: str,
    api_scheduler: WeightedApiScheduler | None,
    retry_attempts: int,
    should_stop,
    stats: MixedLanguageRunStats,
    translation_only: bool = False,
) -> MixedLanguageResult:
    attempts = max(1, int(retry_attempts or 1))
    last_result = _uncertain_result(source, note="retry_not_run")
    cut_short = False
    for _ in range(attempts):
        if should_stop and should_stop():
            return _uncertain_result(source, note="stopped")
        stats.retry_count += 1
        request_generation: int | None = None
        try:
            if api_scheduler is None:
                raw_results = _translate_mixed_batch_once(
                    [source],
                    engine=engine,
                    target_lang=target_lang,
                    system_prompt=system_prompt,
                    source_lang=source_lang,
                    retry_hint=True,
                    translation_only=translation_only,
                )
            else:
                with api_scheduler.slot(
                    1,
                    category=API_REQUEST_CATEGORY_RECOVERY,
                    should_stop=should_stop,
                ) as lease:
                    request_generation = lease.generation
                    raw_results = _translate_mixed_batch_once(
                        [source],
                        engine=engine,
                        target_lang=target_lang,
                        system_prompt=system_prompt,
                        source_lang=source_lang,
                        retry_hint=True,
                        translation_only=translation_only,
                    )
            result = _validate_mixed_results(
                raw_results,
                target_lang=target_lang,
                source_lang=source_lang,
                translation_only=translation_only,
            ).get(source, _uncertain_result(source, note="retry_missing_result"))
            result.accepted_by = "retry"
            last_result = result
            if not _mixed_result_needs_recovery(result, translation_only=translation_only):
                return result
        except Exception as exc:  # noqa: BLE001 - retry loop degrades safely
            cut_short = True
            if api_scheduler is not None:
                decision = handle_api_concurrency_limit(
                    exc,
                    scheduler=api_scheduler,
                    request_generation=request_generation,
                    context_label="混合语言重试",
                    error_callback=None,
                    # 同上：退避期间要能被停止打断，否则重试循环会睡满一整段。
                    should_stop=should_stop,
                )
                if decision is not None:
                    stats.record_adaptive_concurrency_decision(decision)
                    continue
            last_result = _uncertain_result(source, note=str(exc))
    last_result.cut_short = cut_short
    return last_result


@with_purpose("review")
def _semantic_review_mixed_result(
    result: MixedLanguageResult,
    *,
    engine: TranslationEngine,
    target_lang: str,
    source_lang: str,
    api_scheduler: WeightedApiScheduler | None,
    stats: MixedLanguageRunStats,
    should_stop=None,
    translation_only: bool = False,
) -> MixedLanguageResult | None:
    if should_stop and should_stop():
        return None
    if not engine_supports_chat(engine):
        return None
    stats.semantic_check_count += 1
    prompt = _build_mixed_semantic_prompt(
        target_lang=target_lang,
        source_lang=source_lang,
        translation_only=translation_only,
    )
    user_payload = json.dumps(
        {
            "source": result.source,
            "action": result.action,
            "translation": result.translation,
            "note": result.note,
        },
        ensure_ascii=False,
    )
    if api_scheduler is None:
        raw = engine.chat(prompt, user_payload)
    else:
        with api_scheduler.slot(
            1,
            category=API_REQUEST_CATEGORY_RECOVERY,
            should_stop=should_stop,
        ):
            if should_stop and should_stop():
                return None
            raw = engine.chat(prompt, user_payload)
    payload = _loads_json(raw)
    if not isinstance(payload, dict):
        return None

    verdict = str(payload.get("verdict") or "").strip()
    if verdict not in {"accept", "reject", "uncertain"}:
        return None
    if verdict != "accept":
        return None

    action = str(payload.get("corrected_action") or result.action).strip()
    translation = str(payload.get("corrected_translation") or result.translation).strip()
    if action not in MIXED_LANGUAGE_ACTIONS:
        return None
    if action in {MIXED_ACTION_TRANSLATE, MIXED_ACTION_FOREIGN_NOISE} and not translation:
        return None
    corrected = MixedLanguageResult(
        source=result.source,
        action=action,
        translation=translation,
        note=str(payload.get("reason") or result.note or "").strip(),
        accepted_by="semantic",
        from_model=True,
    )
    if translation_only and action == MIXED_ACTION_EXISTING_BILINGUAL:
        return None
    if corrected.has_translation:
        _check_mixed_result(
            corrected,
            target_lang=target_lang,
            source_lang=source_lang,
            translation_only=translation_only,
        )
        if (corrected.validation.is_fail or corrected.leftover) and action == MIXED_ACTION_TRANSLATE:
            return None
    stats.semantic_accepted_count += 1
    return corrected


def _build_mixed_translation_prompt(
    *,
    target_lang: str,
    source_lang: str,
    base_prompt: str,
    retry_hint: bool,
    translation_only: bool = False,
) -> str:
    source_lang_name = get_source_lang_display(source_lang)
    target_lang_name = get_target_lang_prompt_name(target_lang)
    retry_block = (
        "\n上一轮结果未通过质量校验。请重新判断 action，并确保 translation 完整翻译源语言主体、保留数字/单位/编号；"
        f"译文里不得留下不属于{target_lang_name}的普通外文词语，也不得把同一意思写两遍。"
        if retry_hint
        else ""
    )
    # 仅输出译文时原文不进输出文件，「已有双语、保留原样」等于这格没翻（反馈
    # FB-20261013-UVW95F）：这里不再允许 existing_bilingual。
    translation_only_block = (
        "\n本次输出只保留译文、不保留原文：不得使用 existing_bilingual；"
        f"text 已含{target_lang_name}对照时也使用 translate，translation 填一份完整的{target_lang_name}表达。"
        if translation_only
        else ""
    )
    return (
        f"{base_prompt}\n\n"
        "你正在处理疑似混合语言的翻译单元。输入是 JSON 数组，每项包含 id 和 text。\n"
        f"源语言：{source_lang_name}。目标语言：{target_lang_name}。\n"
        "请只输出 JSON 数组，不要输出 markdown 代码块、解释文字或额外字段。\n"
        "每个输出项必须包含：id、action、translation、note。\n"
        "action 只能是 existing_bilingual、translate、foreign_noise_suspected、uncertain。\n"
        "判定规则：\n"
        f"1. 只有 text 已经包含“{source_lang_name} + {target_lang_name}”且目标语言片段准确覆盖源语言主体时，才使用 existing_bilingual；translation 留空。\n"
        "2. 外文片段若只是专名、品牌、机构名、地点名、型号、标准号、单位或缩写，不得判为 existing_bilingual；请使用 translate，并在 translation 中保留这些片段。\n"
        f"2a. translation 只能使用{target_lang_name}：除第 2 条那些片段外，原文中不属于{target_lang_name}的普通外文词语也必须翻成{target_lang_name}，不得原样留在译文里。\n"
        "2b. 外文片段与中文是同一意思的对照时，translation 只写一份目标语言表达，不得重复（例如「合计 Total」译成法文是「Total」，不是「Total Total」）。\n"
        f"3. 外文片段若不是{target_lang_name}，不得判为 existing_bilingual；请使用 translate 或 uncertain。\n"
        "4. 外文片段疑似无意义误输入、键盘误敲或与上下文无关时，使用 foreign_noise_suspected，并返回源语言主体的目标语言译文。\n"
        "5. translate 和 foreign_noise_suspected 必须返回非空 translation；existing_bilingual 和 uncertain 的 translation 必须为空字符串。\n"
        "6. 必须保留原文中的编号、轴线、规格型号、工程专名与计量单位，一个字符都不能改动；"
        "日期、时间等数值中的数字保持不变，但其中的中文计量用语（年、月、日等）须换成目标语言的书写习惯；"
        "不得添加解释或多版本。\n"
        f"{translation_only_block}"
        f"{retry_block}"
    ).strip()


def _build_mixed_semantic_prompt(
    *,
    target_lang: str,
    source_lang: str,
    translation_only: bool = False,
) -> str:
    source_lang_name = get_source_lang_display(source_lang)
    target_lang_name = get_target_lang_prompt_name(target_lang)
    translation_only_line = (
        "\n本次输出只保留译文：不得接受 existing_bilingual。" if translation_only else ""
    )
    return (
        "你是混合语言翻译结果校验器。输入为 JSON 对象，包含 source、action、translation、note。\n"
        f"源语言：{source_lang_name}。目标语言：{target_lang_name}。\n"
        "请只输出 JSON 对象，不要输出 markdown。\n"
        "字段：verdict（accept/reject/uncertain）、reason、corrected_action、corrected_translation。\n"
        "只判断 action 与 translation 是否合理，不要重新自由发挥。\n"
        "如果 source 已含完整目标语言译文，可接受 existing_bilingual。\n"
        "如果 translation 完整表达源语言主体且保留数字/单位/编号，可接受 translate。\n"
        "如果外文片段明显是错误输入且 translation 已翻译源语言主体，可接受 foreign_noise_suspected。\n"
        f"translation 里留着不属于{target_lang_name}的普通外文词语、或把同一意思重复写了两遍，不可接受。\n"
        "只有高置信时才修正 corrected_action/corrected_translation；拿不准返回 uncertain。"
        f"{translation_only_line}"
    )


def _loads_json(raw: str):
    cleaned = strip_markdown_json(str(raw or ""))
    return json.loads(cleaned)


def _estimate_mixed_request_weight(texts: list[str], system_prompt: str = "") -> int:
    input_chars = sum(len(str(text or "")) for text in texts)
    prompt_chars = min(len(str(system_prompt or "")), _API_WEIGHT_PROMPT_CHAR_CAP)
    estimated_output_chars = int(math.ceil(input_chars * _API_WEIGHT_OUTPUT_MULTIPLIER))
    total_chars = max(1, input_chars + prompt_chars + estimated_output_chars)
    return max(1, int(math.ceil(total_chars / _API_WEIGHT_CHARS_PER_SLOT)))


def _uncertain_result(source: str, *, note: str = "") -> MixedLanguageResult:
    return MixedLanguageResult(
        source=source,
        action=MIXED_ACTION_UNCERTAIN,
        translation="",
        note=note,
    )
