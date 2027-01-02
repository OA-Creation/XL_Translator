"""只看文字本身的规则（细则 10.6 第一类）：所有格式通用，条件不带标签。

每个函数收一个 :class:`~core.translation_core.job.FileJob`，读写它的字段。阈值、词表、
提示语在各自的共用模块里（``core.translation_filter``、``core.mixed_language``、
``core.typography_rules`` …），这里只是把它们接到接入点上。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any
from unicodedata import category, normalize

from loguru import logger

from core import typography_step
from core.aligned_quality_steps import ServiceQualitySteps, residual_reason
from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
from core.context_pack import ContextPack, with_context_note
from core.document_profile import append_profile, is_context_sensitive
from core.internal_switches import FILE_ADAPTER_BLOCKS, FILE_CONTEXT_PACK, is_enabled
from core.key_info_check import review_detail
from core.language_preflight import AUTO_SOURCE_LANG
from core.language_retry_guard import LanguageRetryGuard
from core.mixed_language import (
    DEFAULT_MIXED_MAX_BATCH_CHARS,
    MIXED_ACTION_EXISTING_BILINGUAL,
    MIXED_ACTION_FOREIGN_NOISE,
    MIXED_ACTION_TRANSLATE,
    MIXED_ACTION_UNCERTAIN,
    MixedLanguageResult,
    MixedLanguageRunStats,
    collapse_echoed_repeat,
    split_mixed_language_sources,
    translate_mixed_language_texts,
)
from core.number_units import is_kept_measurement
from core.review_context import contexts_by_block, sent_blocks
from core.target_language_check import (
    has_quantity,
    obvious_wrong_sentence,
    retry_target_language,
)
from core.translation_core.job import FileJob
from core.translation_core.rules_memory import final_for_session
from core.translation_core.rules_qa import (
    deterministic_qa_issues,
    self_heal_deterministic_qa,
)
from core.translation_core.rules_units import (
    InlineMarkEngine,
    has_text,
    marked_settled,
    mask_protected,
    same_text,
    strip_marks,
    unit_label,
    unmask_protected,
)
from core.translation_core.wording import (
    PROTECT_HINT,
    REASON_CHECK_FAILED,
    REASON_KEY_INFO,
    REASON_LANGUAGE_FAILED,
    REASON_LANGUAGE_RETRIED,
    REASON_MIXED_KEPT,
    REASON_MIXED_LEFTOVER,
    REASON_MIXED_NOISE,
    REASON_MIXED_UNCERTAIN,
    REASON_PROTECTED,
    REASON_QA,
    REASON_RESIDUAL,
    REASON_REVIEW_DRAFT,
    REASON_TERM,
    REASON_UNTRANSLATED,
)
from core.translation_coverage import looks_like_source_text
from core.translation_filter import is_standalone_literal
from core.unit_order import UnitOrder
from core.user_rules.session import MAX_SCAN_CHARS, RuleEngine, RuleSession
from core.user_rules.session import current as current_rules
from engines.base_engine import engine_supports_chat
from translator_adapter import MODE_TRANSLATION_ONLY, TextUnit, TranslatedUnit
from translator_adapter.labels import normalize_label


def lang_base(code: str) -> str:
    return re.split(r"[-_]", str(code or "").strip().lower(), maxsplit=1)[0]


# ── ① 翻不翻 ───────────────────────────────────────────────────────────────


def document_terms_in_memory_session(job: FileJob) -> None:
    """R7.1 按文件走的那一份：不在主流程里跑。

    执行器开任务时按登记表里这一条的条件把定词工具交给记忆库会话（``adapter_runner._term_picker_option``），
    会话在每个文件读完后定词、随批附上；主流程按文件走不访问 ``Position.PREPARE``。
    """


def skip_literal(job: FileJob, unit: TextUnit) -> bool:
    """R1.1：整段只是型号代码、标准号、网址路径的，原样写回，不送翻译。"""
    shell = job.shell
    if is_standalone_literal(unit.text, shell.target_lang, shell.source_lang):
        job.skipped[unit.id] = "literal"
        return True
    return False


def skip_target_language(job: FileJob, unit: TextUnit) -> bool:
    """R1.2：已经是目标语言的段落（中译英的 PPT 里本来就是英文的那几页）原样写回，不送翻译。

    和 Excel、Word、CAD 同一套判断：``core.translation_coverage``（像原文的一定翻、像译文才可能跳过）加
    ``core.text_language.classify_text_language``（要有目标语言独有的词或文字作证据）。三者都说是目标语言才跳过，
    拿不准的照常翻——模型原样还回时 R5.8 不会把它当没翻（不像原文）。原文语言是「自动识别」、目标是中文时，
    只有汉字的段落分不出是中文还是日文，照常翻。
    """
    from core.text_language import TARGET, classify_text_language
    from core.translation_coverage import (
        contains_cjk,
        looks_like_target_text,
        resolve_coverage_source_lang,
    )

    shell = job.shell
    target = shell.target_lang
    source = resolve_coverage_source_lang(shell.source_lang)
    if lang_base(source) == lang_base(target):
        return False
    text = unit.text
    if source == AUTO_SOURCE_LANG and lang_base(target) == "zh" and contains_cjk(text):
        return False
    if looks_like_source_text(text, source_lang=source, target_lang=target):
        return False
    if not looks_like_target_text(text, source_lang=source, target_lang=target):
        return False
    if classify_text_language(text, target) != TARGET:
        return False
    job.skipped[unit.id] = "target_language"
    return True


def route_mixed(job: FileJob) -> None:
    """R1.4：仅译文模式下，原文是中文、已经夹着外文的内容分出来单独翻，不用记忆库。

    判据与 Excel、Word 相同（``split_mixed_language_sources``，只认原文为中文）；原文语言为
    「自动识别」时看这个文件的预检结果里有没有中文。引擎不能按结构化 JSON 回答时不分流。
    """
    shell = job.shell
    if shell.mode != MODE_TRANSLATION_ONLY or not job.texts:
        return
    if shell.source_lang != AUTO_SOURCE_LANG:
        candidates = [shell.source_lang]
    else:
        candidates = shell.languages.get(job.name) or []
    if not any(lang_base(lang) == "zh" for lang in candidates):
        return
    if not engine_supports_chat(shell.service.engine()):
        return
    _normal, mixed = split_mixed_language_sources(job.texts, target_lang=shell.target_lang, source_lang="zh")
    job.mixed = list(mixed)
    if job.mixed:
        shell.log("INFO", f"有 {len(job.mixed)} 处内容夹杂多种语言，会单独翻译，不使用记忆库。")


def translate_mixed(
    job: FileJob,
    *,
    prompt: str,
    progress: Any,
    on_error: Any,
    retranslate: Callable[[list[str]], Any],
    engine: Any = None,
) -> None:
    """R1.4 的专门通道，带 R6.6（原文重复一遍的折叠掉）和 R6.7（「已有双语」的整体再翻一遍）。"""
    shell = job.shell
    service = shell.service
    stop = shell.stop_event
    stats = MixedLanguageRunStats()
    outcomes: dict[str, MixedLanguageResult] = translate_mixed_language_texts(
        job.mixed,
        engine=engine if engine is not None else service.engine(),
        target_lang=shell.target_lang,
        system_prompt=prompt,
        source_lang="zh",
        concurrency=service.rate.concurrency,
        max_items_per_batch=service.rate.batch_items,
        max_chars_per_batch=max(DEFAULT_MIXED_MAX_BATCH_CHARS, service.rate.batch_chars),
        retry_attempts=service.rate.item_retry,
        progress_callback=progress,
        error_callback=on_error,
        should_stop=stop.is_set,
        api_scheduler=service.api_scheduler,
        stats=stats,
        translation_only=True,
    )
    shell.add_api_calls(stats.mixed_batch_count + stats.retry_count)
    stopped = stop.is_set()
    kept_bilingual: list[str] = []
    leftover = 0
    for text in job.mixed:
        outcome = outcomes.get(text)
        if outcome is None or (stopped and outcome.note in ("stopped", "missing_result")):
            continue  # 停止时没发出去：不算复核，计入「停止时尚未翻译」
        if outcome.action == MIXED_ACTION_EXISTING_BILINGUAL:
            kept_bilingual.append(text)
        elif outcome.action in (MIXED_ACTION_TRANSLATE, MIXED_ACTION_FOREIGN_NOISE) and outcome.translation.strip():
            job.translations[text] = outcome.translation.strip()
            job.origins[text] = "model"
            if outcome.action == MIXED_ACTION_FOREIGN_NOISE:
                job.reasons[text] = REASON_MIXED_NOISE
            elif outcome.leftover:
                job.reasons[text] = REASON_MIXED_LEFTOVER
                leftover += 1
        else:
            job.reasons[text] = REASON_MIXED_UNCERTAIN
    if leftover:
        shell.log("WARN", f"仅输出译文：{leftover} 处译文中仍夹带未翻译的外文，已标记需复核。")
    if kept_bilingual and not stop.is_set():
        # 输出只留译文时，原样保留「中文 + 外文」，用户看到的就是没翻（反馈 FB-20261013-UVW95F）：
        # 整段当普通内容再翻一遍。
        shell.log("INFO", f"仅输出译文：{len(kept_bilingual)} 处已含两种语言的内容改为整体翻成目标语言。")
        again = retranslate(kept_bilingual)
        for text in kept_bilingual:
            value = collapse_echoed_repeat(str(again.get(text) or "").strip(), text)
            if value and not same_text(value, text):
                job.translations[text] = value
                job.origins[text] = "model"
            elif value or not stop.is_set():
                job.reasons[text] = REASON_MIXED_KEPT
    shell.log(
        "INFO",
        f"夹杂多种语言的内容 {stats.input_count} 处："
        f"已有双语 {stats.action_counts.get(MIXED_ACTION_EXISTING_BILINGUAL, 0)} 处，"
        f"原文疑似有误 {stats.action_counts.get(MIXED_ACTION_FOREIGN_NOISE, 0)} 处，"
        f"待人工确认 {stats.action_counts.get(MIXED_ACTION_UNCERTAIN, 0)} 处，"
        f"复查后采用 {stats.semantic_accepted_count} 处",
    )


# ── ③ 上下文 ───────────────────────────────────────────────────────────────


def _adapter_context_blocks(job: FileJob) -> bool:
    # Protocol-v1 adapters opt into context-only blocks. Existing v2 block semantics stay intact.
    shell = getattr(job, "shell", None)
    manifest = getattr(getattr(shell, "host", None), "manifest", None)
    return bool(
        is_enabled(FILE_ADAPTER_BLOCKS)
        and (getattr(shell, "options", None) or {}).get("_file_context_blocks")
        and getattr(manifest, "adapter_api_version", None) == 1
    )


def review_neighbours(job: FileJob) -> None:
    """R3.2：复查时带前后各 3 条原文（与 Word 同一个取法），按文件里的先后取。

    格式给了块（协议第 2 版的 ``TextUnit.block``：一页幻灯片、一节）时只在同一块里取，
    别的幻灯片上的字不当前后文。没给块就是整个文件一块，和以前一样。
    开关启用的第一版适配器块经过安全筛选，只提供可靠同块邻文。
    """
    if _adapter_context_blocks(job):
        pack = _same_block_context(job, with_translations=False)
        if pack is not None:
            job.review_contexts = pack.review_contexts(job.texts)
            return
    job.review_contexts = contexts_by_block(job.texts, sent_blocks(job.units, job.sent))


_CONTEXT_PUNCTUATION = frozenset(".,!?;:'\"-()\u3002\uff0c\uff01\uff1f\uff1b\uff1a\u3001\u2018\u2019\u201c\u201d\uff08\uff09\u2026\u2013\u2014")
_CONTEXT_CODE = re.compile(r"[A-Z]{2}|[-–—():：（）]|\.(?=\S)")


def _safe_context_text(value: object) -> bool:
    """Return whether a value can safely be exposed as added neighbour context."""
    text = str(value or "").strip()
    # Only the detector sees folded width and IDNA dots. Check the original as well:
    # NFKC turns superscript/subscript letters (e.g. xⁿ) into ordinary letters.
    folded = normalize("NFKC", text)
    # Decompose accents before stripping marks (including CGJ and variation selectors).
    # Format controls and the four default-ignorable Hangul fillers can also split a code.
    probe = "".join(
        char for char in normalize("NFD", folded)
        if not category(char).startswith(("M", "Cf")) and char not in "\u115f\u1160\u3164\uffa0"
    )
    if not probe or _CONTEXT_CODE.search(probe.replace("。", ".")) or folded != normalize("NFC", text):
        return False
    return bool(text) and all(
        not char.isnumeric()
        and (category(char) in {"Lu", "Ll", "Lt", "Lo", "Mn", "Mc"}
             or char.isspace() or char in _CONTEXT_PUNCTUATION)
        for char in text
    )


def _context_allowed(text: str, rules: RuleSession | None) -> bool:
    if rules:
        if len(text) > MAX_SCAN_CHARS or any(item.disabled for item in rules.rules):
            return False
        # Match exactly as the dispatcher does. A private snapshot keeps the task's hit
        # counters, kept set and timeout budget untouched. Masked units are barriers too.
        _, kept = rules.split_kept([text])
        if kept:
            return False
        text, fragments = rules.mask(text)
        if fragments or any(item.disabled for item in rules.rules):
            return False
    return _safe_context_text(text)


class _FileContextPack(ContextPack):
    def block(self, texts: Sequence[str]) -> str:
        # Batch boundaries stay unchanged. A batch spanning multiple blocks has no shared context.
        places = [self._order.place(text) for text in texts]
        if not places or any(place is None for place in places):
            return ""
        if len({(place.file, place.block) for place in places}) != 1:
            return ""
        return super().block(texts)


def _same_block_context(job: FileJob, *, with_translations: bool) -> _FileContextPack | None:
    if not job.sent:
        return None

    if any(not unit.block.strip() for unit in job.units if unit.id in job.sent):
        return None

    order = UnitOrder()
    pack = _FileContextPack(skeleton_first=False)
    counts = Counter(job.sent.values())
    active = current_rules()
    rules = RuleSession([replace(item, seconds=0.0, stuck=0.0) for item in active.rules]) if active else None
    safe_by_text: dict[str, bool] = {}
    previous = None
    run = 0
    for unit in job.units:
        scope = (unit.block, unit.parent)
        if scope != previous:
            run += 1
        previous = scope
        text = job.sent.get(unit.id)
        if text is None:
            run += 1
            continue
        masked, fragments = mask_protected(unit.text, unit.protected)
        safe = (
            counts[text] == 1 and not unit.locked and not fragments and not unit.protected
            and masked == text and _context_allowed(masked, rules)
        )
        safe_by_text[text] = safe
        if not safe:
            run += 1
        # Split at every skipped, protected or repeated occurrence, including duplicates which
        # UnitOrder cannot represent. Opaque adapter IDs never enter the prompt.
        order.add(text, file=job.index, block=(run,), parent=(), kind=normalize_label(unit.kind))
        pack.note(text, neighbours=safe, cross_blocks=False)
        if not safe:
            run += 1
    pack.attach_order(order)

    if not with_translations:
        return pack
    hits = getattr(job.session, "hits", {}) if job.session is not None else {}
    known: dict[str, str] = {}
    if isinstance(hits, dict):
        for source, translation in hits.items():
            source_text, translation_text = str(source or ""), str(translation or "")
            if (
                safe_by_text.get(source_text, False)
                and _context_allowed(translation_text, rules)
            ):
                known[source_text] = translation_text
    pack.learn(known)
    return pack


def file_context_pack(job: FileJob) -> None:
    """R3.6: attach reliable same-block context for the file flow.

    The protocol's explicit ``TextUnit.block`` is the only location signal used here. If any
    sent unit lacks that signal, the old file-flow behaviour remains in force. Unsafe units stay
    in the order as barriers, but their text and translations never enter the added context.
    """
    if not is_enabled(FILE_CONTEXT_PACK):
        return
    pack = _same_block_context(job, with_translations=True)
    if pack is None:
        return
    job.context_pack = pack
    job.review_contexts = pack.review_contexts(job.texts)
    if job.review_contexts:
        job.prompt = with_context_note(job.prompt)


# ── ⑤ 收下模型译文前 ───────────────────────────────────────────────────────


def _echo_source_langs(job: FileJob) -> list[str]:
    """按哪种源语言判断：选了就是它；自动识别时用这个文件的预检结果，没有结果按原文语言未知判断。

    与目标语言相同的不算（英译英表里的英文本来就不用翻）。
    """
    shell = job.shell
    if shell.source_lang != AUTO_SOURCE_LANG:
        candidates = [shell.source_lang]
    else:
        candidates = shell.languages.get(job.name) or [AUTO_SOURCE_LANG]
    target = lang_base(shell.target_lang)
    return [lang for lang in candidates if lang_base(lang) != target]


def reject_echoes(job: FileJob) -> None:
    """R5.8：模型原样还回了原文，原文又确实是要翻的源语言文字：不算译文，保留原文、计入需复核。

    判据与 Excel、Word 的「未译源文」相同（``looks_like_source_text``）。中译英文档里夹的英文行
    原样回来是对的，不算。复查后采用的不看。
    """
    shell = job.shell
    langs: list[str] | None = None
    for text, value in list(job.received.items()):
        if text in job.accepted or not same_text(text, value) or is_kept_measurement(text, value, shell.target_lang):
            continue
        if langs is None:
            langs = _echo_source_langs(job)
        if any(looks_like_source_text(text, source_lang=lang, target_lang=shell.target_lang) for lang in langs):
            job.echoed.add(text)
            del job.received[text]
    if job.echoed:
        shell.log("WARN", f"{job.name}：{len(job.echoed)} 段模型返回的译文与原文相同，已保留原文并标记需复核")


# ── ⑥ 修复 ─────────────────────────────────────────────────────────────────


def repair_residuals(job: FileJob) -> None:
    """R6.2 残留修复阶梯（含 R5.13 体检、R6.1 确定性修复）：修好的直接改，修不好的保留译文、计入需复核。

    只留了「万」「亿」的（12万 m²）Excel、Word 记一条提示放行；这里没有那份报告，一并计入需复核。
    """
    shell = job.shell
    translations, reasons = job.translations, job.reasons
    repaired = ServiceQualitySteps(shell.service).repair_residuals(
        # 复查几轮仍没通过的最后一版已经标了需复核，不再补译。
        [(text, translations[text]) for text in job.texts if text in translations and text not in job.review_drafts],
        target_lang=shell.target_lang,
        document_note=job.profile,
        should_stop=shell.stop_event.is_set,
        log=shell.log,
        label=job.name,
    )
    if repaired.requests:
        shell.add_api_calls(repaired.requests)
    translations.update(repaired.fixes)
    job.convention = repaired.convention
    for source, spans in repaired.remaining.items():
        reasons.setdefault(source, residual_reason(spans, REASON_RESIDUAL))
    for report_item in repaired.released:
        reasons.setdefault(report_item.source_text, REASON_RESIDUAL)


_MARK = re.compile(r"⟦[^⟧]*⟧|</?g\d+>|<x\d+\s*/>")


def _retry_sentence(job: FileJob, source: str, guard: LanguageRetryGuard) -> str | None:
    shell = job.shell
    target = shell.target_lang
    rules = current_rules()
    protected = rules.protected_fragments(source) if rules else []
    if rules and (rules.keeps_source(source) or (protected and "⟦R" in source)):
        return None
    index = getattr(job.session, "index", None)
    # 不带场景候选，只取必须遵守的词条和本文档统一用词。重译不再触发术语引擎的多轮重试。
    hits = index.scan(source, include_scene=False) if index is not None else []
    # 单独收取格式标记。新译文被退回时，旧译文和它的标记必须一起保留。
    marked = job.mark_sources.get(source)
    engine = shell.service.engine()
    trial = None
    sender = RuleEngine(engine, rules) if rules else engine
    if marked:
        if job.mark_engine is None:
            return None
        if rules and protected:
            # 先加格式再遮片段，收回时先还原片段再验格式，试译表始终用未遮的纯文本作键。
            # 格式切开了保护片段，或改变了匹配范围，就不发送。
            if rules.protected_fragments(marked) != protected or "⟦R" in marked:
                return None
            trial = type(job.mark_engine)(sender, {source: marked})
            sender = trial
        else:
            trial = type(job.mark_engine)(engine, {source: marked})
            sender = RuleEngine(trial, rules) if rules else trial

    def translate(text: str, hint: str) -> str | None:
        prompt = append_profile(job.prompt, job.profile)
        terms = "\n".join(
            f"{hit.source} = {hit.expected}" for hit in hits
            if not any(fragment in hit.source or fragment in hit.expected for fragment in protected)
        )
        if terms:
            prompt += f"\n固定术语（必须遵守）：\n{terms}"
        for fragment in protected:
            prompt = prompt.replace(fragment, "…")

        def request() -> str | None:
            shell.add_api_calls(1)
            result = sender.translate_batch([text], target, f"{prompt}\n{hint}", source_lang=shell.source_lang)
            return (result or {}).get(text)

        value = guard.run(request)
        return value if isinstance(value, str) else None

    def validate(value: str) -> bool:
        if rules and (rules.verify_protected({source: value}) or rules.check(source, value)):
            return False
        if trial is not None and source not in trial.marked_translations:
            return False
        if Counter(_MARK.findall(source)) != Counter(_MARK.findall(value)):
            return False
        # Q7 runs before final QA. Joining a spaced separator or turning a
        # leading comma into punctuation can change the amount or trigger a
        # separate unmasked repair. Check both forms before committing marks.
        formatted = typography_step.normalize_one(value, target, source_text=source)
        for candidate in dict.fromkeys((value, formatted)):
            if deterministic_qa_issues(source, candidate, target_lang=target, source_lang=shell.source_lang):
                return False
        # 新答案只能在能确认术语原样出现时替换旧答案，词形变化不确定时留给人工复核。
        for hit in hits:
            expected = re.escape(hit.expected)
            if not shell.target_lang.startswith(("ja", "zh", "ko")):
                expected = rf"(?<!\w){expected}(?!\w)"
            if not hit.expected or hit.applied(value, target) is False or not re.search(expected, value, re.IGNORECASE):
                return False
        return True

    fixed = retry_target_language(source, target, translate=translate, validate=validate, protected=protected)
    if fixed and trial is not None and job.mark_engine is not None:
        job.mark_engine.marked_translations.update(trial.marked_translations)
        job.mark_engine.partial_translations.pop(source, None)
        job.mark_engine.outcomes[source] = "ok"
    return fixed


def retry_wrong_language(job: FileJob) -> None:
    """R6.11：只看普通模型回答（含续译重放的未定稿回答），不动已有定稿和复核项。"""
    shell = job.shell
    excluded = {*job.reasons, *job.review_accepted, *job.review_drafts, *job.unfinished}
    if job.session is not None:
        excluded.update(job.session.not_applied_texts())
    # 格式遮住的片段里也可能有数字，按遮住前的原文看。
    originals: dict[str, list[str]] = {}
    for unit in job.units:
        originals.setdefault(job.sent.get(unit.id, unit.text), []).append(unit.text)
    guard = LanguageRetryGuard(
        should_stop=shell.stop_event.is_set,
        scheduler=getattr(shell.service, "api_scheduler", None),
        log=lambda level, message: shell.log(level, f"{job.name}：{message}"),
    )
    for source in job.remaining:
        if source in excluded or job.origins.get(source) != "model":
            continue
        if not obvious_wrong_sentence(source, job.translations[source], shell.target_lang):
            continue
        # 带数字的句子不重译：上下限、单位、数量级变了程序认不出来，直接留给人工复核。
        quantity = has_quantity(source, job.translations[source], *originals.get(source, ()))
        fixed = None if quantity or not guard.open else _retry_sentence(job, source, guard)
        if fixed:
            job.translations[source] = fixed
            job.language_retried.add(source)
        else:
            # 沿用草稿排除路径，整句入库、短词学习、跨文件和续译定稿都不能收下。
            job.add_reason(source, REASON_LANGUAGE_FAILED)
            job.review_drafts[source] = REASON_LANGUAGE_FAILED
            job.local_marks_only.add(source)


def typography(job: FileJob) -> None:
    """Q7 排印规则（按目标语言，``core.typography_step``）：定稿前把标点和空格归一，不调模型。

    排在残留修复之后、数字和关键信息核对之前。记忆库里拿来的译文不碰。模型带回的段内格式版本
    同样归一，免得两边对不上又去请模型补标记；归一后仍对不上的照旧补标记。
    """
    shell = job.shell
    engine = job.mark_engine
    changed = typography_step.apply(
        job.translations,
        shell.target_lang,
        skip={text for text, origin in job.origins.items() if origin == "memory"},
        marked=engine.marked_translations if engine is not None else None,
    )
    if changed:
        shell.log("INFO", f"{job.name}：{typography_step.log_line(len(changed))}")


# ── ⑦ 全文级 ───────────────────────────────────────────────────────────────


def full_review(job: FileJob) -> None:
    """R7.7 全文审校（按文件走）：和 Excel、Word 同一个审校（``core.full_review_step``），按文件里的先后、
    按格式给的块（一张幻灯片、一节）切窗口，只改窗口里看得出的问题，改动过了把关才采用。

    - 记忆库整段套用的、沿用前面文件定稿的、夹杂多种语言另走一路翻的、带受保护片段标记 ⟦n⟧ 的：只给模型看，不许改；
    - 已标需复核的、复查几轮仍没通过写最后一版的、模型原样还回的、停止时没翻的：不进窗口；
    - 改过的段落带段内格式的，补标记那一步（R2.2）发现对不上会请模型重补，不用这里管。
    审校出错、被停止：译文保持原样，任务照常往下走（细则 9.9）。
    """
    from core import full_review_step
    from core.unit_order import UnitOrder
    from translator_adapter.labels import normalize_label

    shell = job.shell
    if shell.stop_event.is_set() or not job.translations:
        return
    order = UnitOrder()
    # Newly supplied v1 blocks serve neighbour context without changing review windows.
    context_only_blocks = _adapter_context_blocks(job)
    counts: Counter[str] = Counter()
    where: dict[str, str] = {}
    for unit in job.units:
        text = job.sent.get(unit.id)
        if text is None:
            continue
        counts[text] += 1
        if order.add(
            text,
            file=0,
            block=("",) if context_only_blocks else (str(getattr(unit, "block", "") or ""),),
            parent=("",) if context_only_blocks else (str(getattr(unit, "parent", "") or ""),),
            kind=normalize_label(unit.kind),
        ):
            where[text] = unit_label(unit)
    # 记忆库套用的、沿用前面文件定稿的（整个任务去重）：改了就和别处对不上。
    readonly = {text for text, origin in job.origins.items() if origin in ("memory", "task", "resume")}
    readonly.update(job.mixed)
    readonly.update(text for text in job.translations if "⟦" in text)
    skip = {*job.reasons, *job.review_drafts, *job.echoed, *job.unfinished}
    service = shell.service
    rate = getattr(service, "rate", None)
    settings = getattr(service, "settings", None)
    try:
        result = full_review_step.run_step(
            engine=service.engine(),
            translations=job.translations,
            unit_order=order,
            occurrences=lambda text: counts.get(text, 1),
            readonly=readonly,
            skip=skip,
            term_session=job.session,
            source_lang=shell.source_lang,
            target_lang=shell.target_lang,
            document_note=job.profile,
            retry_prompt=job.prompt,
            api_scheduler=getattr(service, "api_scheduler", None),
            should_stop=shell.stop_event.is_set,
            # 和补译同一个并发：按翻译的并发设置，本地模型一次一个。
            concurrency=1 if getattr(rate, "mode", "") == "local" else int(getattr(rate, "concurrency", 1) or 1),
            reason_lang=str(getattr(settings, "ui_language", "zh") or "zh"),
            log=lambda level, message: shell.log(level, f"{job.name}：{message}"),
        )
    except ApiKeyTemporarilyUnavailableError:
        raise
    except Exception as exc:  # noqa: BLE001 - review is optional; the translations stay as they are
        logger.warning(f"[{shell.label or '扩展'}] {job.name} 全文审校出错（保持原译文）：{exc!r}")
        shell.log("WARN", f"{job.name}：全文审校没有完成，保持原译文。")
        return
    report = full_review_step.report(result, location=lambda source: where.get(source, ""))
    if report is None:
        return
    adopted = list(result.adopted_by_source()) if result is not None else []
    if adopted:
        # 排印规则（Q7）在修复那一步已经做过；审校改过的这几条再归一一次，和其余译文一样。
        reviewed = {source: job.translations[source] for source in adopted if source in job.translations}
        typography_step.apply(reviewed, shell.target_lang)
        job.translations.update(reviewed)
    keep = getattr(shell, "add_full_review", None)
    if callable(keep):
        keep(job.path, report)
    if result is not None and result.too_many_changes:
        shell.log("WARN", f"{job.name}：全文审校改动偏多，建议抽查任务详情里列出的改动。")


# ── ⑤ 定稿后的检查 ─────────────────────────────────────────────────────────


def terms_not_applied(job: FileJob) -> None:
    """R5.11：「始终采用」的词条没采用（已重译仍不符）：保留译文、计入需复核。"""
    session = job.session
    if session is None:
        return
    for text in session.not_applied_texts():
        if text in job.translations:
            detail = str(session.not_applied_detail(text) or "").strip()
            job.add_reason(text, f"{REASON_TERM}：{detail}" if detail else REASON_TERM)


def key_info(job: FileJob) -> None:
    """R5.12：证件号、日期、人名与原文对不上的：保留译文、计入需复核，不改、不重译；并执行统一确定性 QA 自愈。"""
    deterministic_qa(job)
    for text in job.language_retried:
        job.add_reason(text, REASON_LANGUAGE_RETRIED)
    session = job.session
    if session is None:
        return
    final = {text: job.translations[text] for text in job.texts if text in job.translations}
    for text, issues in session.check_key_info(final, source_lang=job.shell.source_lang).items():
        job.add_reason(text, f"{REASON_KEY_INFO}：{review_detail(issues)}")


def deterministic_qa(job: FileJob) -> None:
    """R5.17：统一确定性 QA（数字与小数点守恒、物理单位禁换算、成对括号、条款序号）与最后一轮换强模型自愈。"""

    shell = job.shell
    service = shell.service
    pairs = {
        text: job.translations[text]
        for text in job.texts
        if text in job.translations
        and job.origins.get(text) == "model"
        and text not in job.reasons
        and text not in job.review_accepted
        and text not in job.review_drafts
    }
    if not pairs:
        return
    engine = service.engine() if callable(getattr(service, "engine", None)) else None
    strong_fn = getattr(service, "strong_retry", None)
    strong = strong_fn() if callable(strong_fn) else None
    make_review: Callable[..., Any] | None = getattr(service, "amount_review", None)
    outcome = self_heal_deterministic_qa(
        pairs,
        target_lang=shell.target_lang,
        source_lang=shell.source_lang,
        engine=engine,
        strong_retry=strong,
        system_prompt=job.prompt,
        should_stop=shell.stop_event.is_set,
        log=lambda level, message: shell.log(level, f"{job.name}：{message}"),
        review_amounts=make_review(
            source_lang=shell.source_lang, target_lang=shell.target_lang, should_stop=shell.stop_event.is_set,
        ) if engine is not None and callable(make_review) else None,
    )
    if calls := outcome.retry_calls + outcome.amount_requests:
        shell.add_api_calls(calls)
    if outcome.fixed:
        job.translations.update(outcome.fixed)
    for text, detail in outcome.flagged.items():
        job.add_reason(text, f"{REASON_QA}：{detail}")


# ── ⑨ 进不进记忆库 ─────────────────────────────────────────────────────────


def store_sentences(job: FileJob) -> None:
    """R9.1、R9.2：整句最终译文存进记忆库（与 Excel、Word 相同），下次翻同一句直接复用。

    不存：需复核的（含未采用设定译法、关键信息对不上、仍有残留）、复查后才采用的、写最后一版的、
    夹杂多种语言的（不在 ``remaining`` 里）、带受保护片段标记的、「自动识别场景」下离开上下文会
    译错的短词（它们另存成带备注的词条）。
    """
    shell, session = job.shell, job.session
    if session is None:
        return
    translations = job.translations
    smart = bool(getattr(shell.service, "smart_mode", False))
    pairs = {
        text: translations[text]
        for text in job.remaining
        if text in translations
        and job.origins.get(text) == "model"
        and text not in job.reasons
        and text not in job.review_accepted
        and text not in job.review_drafts
        and "⟦" not in text
        and not (smart and is_context_sensitive(text))
    }
    if not pairs:
        return
    ServiceQualitySteps(shell.service).store_sentences(
        pairs,
        pair_for_text=shell.term_memory.pair_for(session),
        target_lang=shell.target_lang,
        convention=job.convention,
        log=lambda level, message: shell.log(level, f"{job.name}：{message}"),
    )


def close_memory_session(job: FileJob) -> None:
    """R9.3、R9.5：收尾记忆库会话。「自动识别场景」下模型新译的短词自动保存成带备注的词条；
    复查后才采用的、写最后一版的这次可以用，但不当作以后复用的标准译法。夹杂多种语言的、
    需复核的（``reasons``：仍有残留、数字单位括号对不上等）也不交，和整句入库同一个口径。
    """
    session = job.session
    if session is None:
        return
    mixed = set(job.mixed)
    finals = {text: value for text, value in final_for_session(job).items() if text not in job.reasons}
    job.shell.term_memory.close(
        session, finals, counts=Counter(text for text in job.sent.values() if text not in mixed)
    )


# ── 单独补译一条（不在主流程里） ─────────────────────────────────────────────


def translate_unit(
    unit: TextUnit, *, service: Any, rules: RuleSession, prompt: str, should_stop: Callable[[], bool],
    request_callback: Callable[[Any], None], wrap: Callable[[Any], Any],
) -> tuple[TranslatedUnit | None, str]:
    """主流程走完以后单独补译一条，守「我的规则」：(译文, 需复核的原因)，没有合格译文时前一项是 None。

    走统一翻译入口，遮盖、附加要求、核对、复查都有；规则按去掉段内格式标记的整段文字匹配（名称中间换了字体也
    认得出）。拿不到合格译文时只说原因，绝不改用明文再问。调用的线程里要有这次任务的规则。``wrap`` 是续译那一层。"""
    if not has_text(unit.text):
        return TranslatedUnit(unit.id, unit.text, unit.text, marked_translation=unit.marked), ""
    sent, masks = mask_protected(unit.text, unit.protected)
    marks = _marks_engine(service.engine(), unit, sent, masks, rules)
    engine = wrap(service.engine() if marks is None else marks)
    results = service.translate(
        [sent], prompt=f"{prompt}\n{PROTECT_HINT}" if masks else prompt, engine=engine,
        should_stop=should_stop, request_callback=request_callback,
    )
    value = str(results.get(sent) or "").strip()
    if not value:
        why = results.rejected.get(sent, "")
        return None, f"{REASON_CHECK_FAILED}：{why}" if why else REASON_UNTRANSLATED
    if (
        same_text(value, sent)
        and not is_kept_measurement(sent, value, service.target_lang)
        and looks_like_source_text(sent, source_lang=service.source_lang, target_lang=service.target_lang)
    ):
        return None, REASON_UNTRANSLATED
    restored = unmask_protected(value, masks)
    if restored is None or any(fragment not in restored for fragment in unit.protected):
        return None, REASON_PROTECTED
    draft = results.drafts.get(sent)
    reason = "" if draft is None else f"{REASON_REVIEW_DRAFT}：{draft}" if draft else REASON_REVIEW_DRAFT
    # 「保留原文」的连段内格式一起原样交回。
    marked = unit.marked if restored == unit.text else _marked(marks, sent, masks, restored, rules)
    return TranslatedUnit(unit.id, unit.text, restored, marked_translation=marked), reason


def _rule_masked(rules: RuleSession, text: str) -> tuple[str, list[str]]:
    """用一份副本试遮：不动这次任务的命中数和用时。"""
    return rules.masked_form(text)


def _marks_engine(engine: Any, unit: TextUnit, sent: str, masks: list[str], rules: RuleSession) -> Any:
    """带段内格式标记发出的那一层；它在「我的规则」里面，看到的是遮过的文字，所以按遮过的样子登记。

    名称跨在标记两边时两种写法遮不成一样，这一条就不带标记：宁可少个上标，不让名称漏出去。"""
    if not unit.marked:
        return None
    marked, marked_masks = mask_protected(unit.marked, unit.protected)
    ruled, fragments = _rule_masked(rules, sent)
    ruled_marked, marked_fragments = _rule_masked(rules, marked)
    if marked_masks != masks or marked_fragments != fragments or strip_marks(ruled_marked) != ruled:
        return None
    return InlineMarkEngine(engine, {ruled: ruled_marked})


def _marked(marks: Any, sent: str, masks: list[str], restored: str, rules: RuleSession) -> str:
    """带标记的译文；和定稿对不上（复查改过、标记没回全）时为空。"""
    ruled, fragments = _rule_masked(rules, sent)
    entry = marks.marked_translations.get(ruled) if marks is not None else None
    value = RuleSession.unmask(entry[1], fragments) if entry is not None else None
    value = unmask_protected(value, masks) if value is not None else None
    return value.strip() if value is not None and marked_settled(value, restored) else ""
