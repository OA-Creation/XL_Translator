"""统一翻译核心：每张图纸去重的走法（工作包 5.5，CAD）。

CAD 一张图纸一张图纸走：格式（``core.cad_translation``）读出图纸、取出文字、逐条定下翻不翻、去重成
``texts`` 交到这里；这里从上到下走一遍，结果写在 :class:`DrawingJob` 上，格式再按它写回图纸、缩字、
出译文对照表。没有登记成规则的几步是骨架（S 编号），写在流程里：

    文档说明(S6) → 记忆库整段套用(S7) → 术语表整段套用(S8) → ③前后文 → 分语种两路(S5)
    → 分批送模型(S9) → ⑤收下（含请模型确认语种的那一路） → 数一下拿到几条(S9)
    → ⑥修复 → ⑤定稿检查 → ⑨进记忆库

每到一个位置就把本次工序单里登记在那里的规则按登记表的顺序跑一遍。先后和接入前图纸执行器自己那一份
一字不差（当时假模型下写出的图纸、译文对照表逐字节相同）；那一份在工作包 5.6 删掉了，现在只有这一条。
"""

from __future__ import annotations

import functools
import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from loguru import logger

from core.length_anomaly import length_anomaly
from core.translation_core import resume_ledger
from core.translation_core.drawing_job import DrawingJob
from core.translation_core.hooks import DRAWING_POSITION_ORDER, DedupScope, Position
from core.translation_core.registry import StepSheet, TaskFacts, step_sheet
from core.translation_core.rules_text import _rule_masked
from core.user_rules.active import ACTIVE_RULES


#: 一批图纸里写法完全一样的长句至少多少字才沿用前一张的译文。短词离不开各张图纸的上下文，不沿用。
REUSE_MIN_CHARS = 30


def attach_resume_ledger(
    pipeline: Any,
    *,
    writer: resume_ledger.LedgerWriter | None,
    replay: resume_ledger.Replay | None,
    prompt: str = "",
    batch_finals: dict[tuple[str, str], tuple[str, str] | None] | None = None,
) -> None:
    """将续译账本句柄挂到图纸管线实例上，供 :class:`DrawingCoreFlow` 在翻译每张图纸时读写。

    ``batch_finals``：这一批图纸共用的一份（设置指纹, 原文）→（定稿译文, 固定译法签名）。几张图纸上
    一模一样的长说明只送一次；记忆库只存短句，帮不上这里。值为 None：这句在本批里带过复核标记，后面都
    重新问（和续译账本的 ``hold`` 一样，续译和一次跑完才一致）。
    """
    setattr(pipeline, "_resume_writer", writer)
    setattr(pipeline, "_resume_replay", replay)
    setattr(pipeline, "_batch_finals", batch_finals)
    if prompt:
        setattr(pipeline, "_resume_prompt", prompt)


def _extract_language_pair(value: Any) -> tuple[str | None, str]:
    """从 language_translator 的单条返回中取出 ``(译文, 原文语种)``。"""
    if isinstance(value, tuple) and len(value) >= 2:
        text, lang = value[0], value[1]
        return (str(text).strip() if text is not None else None, str(lang or "").strip())
    if isinstance(value, Mapping):
        raw_text = value.get("translation") or value.get("text")
        raw_lang = value.get("source_lang") or value.get("lang") or ""
        return (str(raw_text).strip() if raw_text is not None else None, str(raw_lang).strip())
    raw_text = getattr(value, "translation", None)
    if raw_text is not None:
        return (str(raw_text).strip(), str(getattr(value, "source_lang", "") or "").strip())
    if isinstance(value, str):
        return (value.strip(), "")
    return (None, "")


class DrawingCoreFlow:
    """一张图纸（每张图纸去重）的统一核心。"""

    dedup_scope = DedupScope.DRAWING
    label = "CAD"

    def __init__(
        self,
        *,
        resume_writer: resume_ledger.LedgerWriter | None = None,
        resume_replay: resume_ledger.Replay | None = None,
    ) -> None:
        self.resume_writer = resume_writer
        self.resume_replay = resume_replay

    def sheet(self, job: DrawingJob) -> StepSheet:
        """本次工序单：条件看语言方向、输出方式和内部开关。"""
        options = job.options
        facts = TaskFacts(
            target_lang=options.target_lang,
            source_lang=options.source_lang,
            # 分图层也要写一版「仅译文」：按仅译文的工序走（混排文字分流这类只对仅译文的工序）。
            mode="translation" if options.display_mode == "layered" else options.display_mode,
            smart=job.shell.profile_requester is not None,
            fmt="cad",
        )
        sheet = step_sheet(facts, scope=DedupScope.DRAWING)
        logger.debug(f"[{self.label}] 本次工序单（{len(sheet.rules)} 道）：{'、'.join(sheet.ids())}")
        return sheet

    @staticmethod
    def _run(sheet: StepSheet, position: Position, job: DrawingJob) -> None:
        assert position in DRAWING_POSITION_ORDER, position
        for rule in sheet.at(position):
            rule.run(job)

    def select(self, job: DrawingJob) -> None:
        """接入点①（翻不翻）：执行登记在 ``Position.TEXT_ROUTE`` 的规则（如 R1.16 已有译文第 2 层核对）。"""
        sheet = self.sheet(job)
        self._run(sheet, Position.TEXT_ROUTE, job)

    def translate(self, job: DrawingJob) -> None:
        shell = job.shell
        writer = self.resume_writer or getattr(shell, "_resume_writer", None)
        replay = self.resume_replay or getattr(shell, "_resume_replay", None)
        with resume_ledger.carry_if_cut(writer, replay, getattr(shell, "stop_requested", None)):
            self._translate(job, writer, replay)

    def _translate(self, job: DrawingJob, writer: Any, replay: Any) -> None:
        shell = job.shell
        sheet = self.sheet(job)
        shell._drawing_profile(job)  # S6
        shell._drawing_memory(job)  # S7
        shell._drawing_glossary(job)  # S8
        shell._check_stop()
        self._resume_prepare(job, writer=writer, replay=replay)
        shell._review_contexts = {}
        self._run(sheet, Position.CONTEXT, job)
        with self._wrap_translators(job, writer=writer, replay=replay):
            shell._drawing_route(job)  # S5
            if job.plain and shell.translator is not None:
                shell._drawing_send(job)  # S9
                self._hold_reviewed(job, writer=writer)
            self._run(sheet, Position.RECEIVE, job)
            self._hold(job, job.number_review, writer=writer)
        shell._drawing_translated(job)  # S9 收尾
        shell._drawing_quality_scope(job)
        self._run(sheet, Position.FIX, job)
        self._run(sheet, Position.FINAL_CHECK, job)
        self._run(sheet, Position.MEMORY, job)
        self._record_finals(job, writer=writer)
        shell._drawing_done(job)

    # ── 续译账本（resume_ledger）：每张图纸句/批级落盘与零模型复用 ──

    @staticmethod
    def _fingerprint(job: DrawingJob) -> str:
        """目标语言、源语言、输出模式、术语表与用户规则；模型与文档说明不入指纹。"""
        options = job.options
        extra_prompt = str(getattr(job.shell, "_resume_prompt", "") or "")
        glossary_json = json.dumps(sorted(job.glossary.items()), ensure_ascii=False)
        prompt_key = f"cad|{getattr(options, 'display_mode', '')}|{glossary_json}|{extra_prompt}"
        return resume_ledger.fingerprint(
            target_lang=str(getattr(options, "target_lang", "") or ""),
            source_lang=str(getattr(options, "source_lang", "") or ""),
            prompt=prompt_key,
            rules=ACTIVE_RULES.get(),
        )

    @staticmethod
    def _fixed_terms(job: DrawingJob) -> list[tuple[str, str]]:
        from core.tm_terms import USAGE_ALWAYS

        session = getattr(job.shell, "_term_session", None)
        index = getattr(session, "index", None)
        entries = getattr(index, "entries", None) or ()
        return [(e.source, e.target) for e in entries if e.origin == "manual" or e.usage == USAGE_ALWAYS]

    def _resume_prepare(
        self,
        job: DrawingJob,
        *,
        writer: resume_ledger.LedgerWriter | None,
        replay: resume_ledger.Replay | None,
    ) -> None:
        """记忆库与术语表之后、送模型之前：复用上次和本批前几张已定稿的句段，并记下本张图纸的待译总数。"""
        batch = getattr(job.shell, "_batch_finals", None)
        if writer is None and replay is None and batch is None:
            return
        fp = self._fingerprint(job)
        job.resume_fp = fp
        if writer is not None:
            writer.file(str(job.source), len(job.texts))
        if writer is not None and replay is not None:
            # 上次带过复查标记的句子接着记下：这次又中断时，下一次照样知道要重新问。
            writer.hold(fp, sorted(text for key, text in replay.held if key == fp))
        if batch is not None and replay is not None:  # 上次带过标记的，这次后面的图纸也不沿用
            batch.update({key: None for key in replay.held if key[0] == fp})
        if not job.remaining or (replay is None and not batch):
            return
        terms = self._fixed_terms(job)
        reused: dict[str, str] = {}
        for text in job.remaining:
            signature = resume_ledger.term_signature(terms, text)
            final = replay.final(fp, text) if replay is not None else None
            if final is None or final[2] != signature:
                shared = batch.get((fp, text)) if batch else None
                if shared is None or shared[1] != signature:
                    continue
                final = shared
            # 旧版本记下的定稿可能是写不进图里的（{}、看不见的字符）：不复用，重新译。
            if job.shell._check_translation(text, final[0], check_rules=False)[0]:
                reused[text] = final[0]
        if reused:
            job.resumed.update(reused)
            job.translations.update(reused)
            job.remaining = [text for text in job.remaining if text not in reused]
            logger.info(f"[CAD] {job.source.name}：{len(reused)} 条文字上次或本批前几张图纸已定稿，直接复用（零模型调用）")

    def _hold_reviewed(self, job: DrawingJob, *, writer: resume_ledger.LedgerWriter | None) -> None:
        """带复查标记的（写最后一版、复查后采用），和停止时长度异常、可能还没复查的：续译时重新问。

        同一句可能在别的图纸检查通过、记过定稿，标记和原因又没有记下来，所以不能沿用；回答不记是哪张图纸的，
        做完的图纸续译时整张跳过，后一张会取到前一张的，所以回答也不能沿用。"""
        if job.raw_results is None:
            return
        results = job.raw_results
        held = {*(getattr(results, "drafts", None) or {}), *(getattr(results, "review_accepted", None) or {})}
        stop_requested = getattr(job.shell, "stop_requested", None)
        if stop_requested is not None and stop_requested():
            held.update(text for text, value in dict(results).items() if length_anomaly(text, value))
        self._hold(job, held, writer=writer)

    @staticmethod
    def _hold(job: DrawingJob, held: set[str], *, writer: resume_ledger.LedgerWriter | None) -> None:
        batch = getattr(job.shell, "_batch_finals", None)
        if (writer is None and batch is None) or not held:
            return
        # 定稿按图纸里的原文记；回答按真正发出去的写法记：控制码冻结过，「我的规则」的保护片段也遮过。都记。
        rules = ACTIVE_RULES.get()
        both = set(held)
        for masked, originals in job.masked_to_originals.items():
            if masked in held or not held.isdisjoint(originals):
                both.update((masked, *originals))
        sent = {_rule_masked(rules, text)[0] for text in both} if rules else set()
        if batch is not None:
            batch.update({(job.resume_fp, text): None for text in both})
        if writer is not None:
            writer.hold(job.resume_fp, sorted(both | sent))

    def share_finals(self, job: DrawingJob) -> None:
        """这张图纸写好之后：没有标记的长句留给本批后面的图纸；写图时才查出问题的（会丢字、格式代码
        说不准），后面的图纸和续译都重新问。"""
        shell = job.shell
        flagged = {
            text for text in job.finals
            if text in job.invalid_reasons or text in job.quality_review or text in job.review_accepted
        }
        self._hold(job, flagged, writer=self.resume_writer or getattr(shell, "_resume_writer", None))
        batch = getattr(shell, "_batch_finals", None)
        if batch is None:
            return
        for text, final in job.finals.items():
            if text not in flagged and len(text) >= REUSE_MIN_CHARS:
                batch.setdefault((job.resume_fp, text), final)

    @contextmanager
    def _wrap_translators(
        self,
        job: DrawingJob,
        *,
        writer: resume_ledger.LedgerWriter | None,
        replay: resume_ledger.Replay | None,
    ) -> Iterator[None]:
        """将续译重放与逐批落盘接入普通翻译器和语种确认翻译器。"""
        if writer is None and replay is None:
            yield
            return
        shell = job.shell
        fp = job.resume_fp or self._fingerprint(job)
        orig_translator = shell.translator
        orig_language_translator = shell.language_translator
        # api/surfaces/cad.py 的两个翻译器都走 TextTranslationService：直接把 ReplayEngine 包在底层引擎上，
        # 每一批 API 返回当场 flush 到 translation_checkpoint.jsonl。没有这个能力的才在外面包一层。
        setters = [getattr(item, "_set_resume_context", None) for item in (orig_translator, orig_language_translator)]
        plain_setter, language_setter = (item if callable(item) else None for item in setters)
        for setter in (plain_setter, language_setter):
            if setter is not None:
                setter(fp=fp, replay=replay, writer=writer)

        if orig_translator is not None and plain_setter is None:
            shell.translator = self._wrap_plain_translator(orig_translator, fp=fp, replay=replay, writer=writer)

        if orig_language_translator is not None and language_setter is None:
            shell.language_translator = self._wrap_language_translator(
                orig_language_translator, fp=fp, replay=replay, writer=writer
            )
        try:
            yield
        finally:
            for setter in (plain_setter, language_setter):
                if setter is not None:
                    setter(fp="", replay=None, writer=None)
            shell.translator = orig_translator
            shell.language_translator = orig_language_translator

    @staticmethod
    def _wrap_plain_translator(
        inner: Any,
        *,
        fp: str,
        replay: resume_ledger.Replay | None,
        writer: resume_ledger.LedgerWriter | None,
    ) -> Any:
        from core.text_translation_service import TranslationResults

        @functools.wraps(inner)
        def wrapped(texts: Sequence[str], glossary: dict[str, str], *args: Any, **kwargs: Any) -> Any:
            items = list(texts)
            hits: dict[str, resume_ledger.Answer] = {}
            misses: list[str] = []
            for text in items:
                if text in hits:
                    continue
                entry = replay.take(fp, text) if replay is not None else None
                if entry is None:
                    misses.append(text)
                else:
                    hits[text] = entry
            answered: Any = {}
            if misses:
                try:
                    answered = inner(misses, glossary, *args, **kwargs)
                except BaseException:
                    if replay is not None:
                        for text, entry in hits.items():
                            replay.put_back(fp, text, entry)
                    raise
                if writer is not None and isinstance(answered, Mapping):
                    for text, value in answered.items():
                        if text in misses and isinstance(value, str) and value and value != text:
                            writer.answer(fp, text, value)
            merged: dict[str, str] = {text: entry[0] for text, entry in hits.items()}
            if isinstance(answered, Mapping):
                for text, value in answered.items():
                    merged[str(text)] = str(value)
            if hits:
                logger.info(f"[CAD] 续译账本命中 {len(hits)} 条已付费回答，跳过重复调用模型")
            return TranslationResults(
                merged,
                review_accepted=dict(getattr(answered, "review_accepted", {}) or {}),
                rejected=dict(getattr(answered, "rejected", {}) or {}),
                drafts=dict(getattr(answered, "drafts", {}) or {}),
                number_rejects=dict(getattr(answered, "number_rejects", {}) or {}),
            )

        return wrapped

    @staticmethod
    def _wrap_language_translator(
        inner: Any,
        *,
        fp: str,
        replay: resume_ledger.Replay | None,
        writer: resume_ledger.LedgerWriter | None,
    ) -> Any:
        @functools.wraps(inner)
        def wrapped(texts: Sequence[str], glossary: dict[str, str], *args: Any, **kwargs: Any) -> Any:
            items = list(texts)
            hits: dict[str, resume_ledger.Answer] = {}
            misses: list[str] = []
            for text in items:
                if text in hits:
                    continue
                entry = replay.take(fp, text) if replay is not None else None
                if entry is None:
                    misses.append(text)
                else:
                    hits[text] = entry
            answered: Mapping[str, Any] = {}
            if misses:
                try:
                    answered = inner(misses, glossary, *args, **kwargs) or {}
                except BaseException:
                    if replay is not None:
                        for text, entry in hits.items():
                            replay.put_back(fp, text, entry)
                    raise
                if writer is not None and isinstance(answered, Mapping):
                    for text, raw in answered.items():
                        val, lang = _extract_language_pair(raw)
                        if text in misses and val is not None and (val != text or lang):
                            writer.answer(fp, text, val, lang=lang, eligible=bool(getattr(raw, "tm_eligible", False)))
            merged: dict[str, Any] = {text: (entry[0], entry[2]) for text, entry in hits.items()}
            if isinstance(answered, Mapping):
                merged.update(answered)
            return merged

        return wrapped

    def _record_finals(
        self,
        job: DrawingJob,
        *,
        writer: resume_ledger.LedgerWriter | None,
    ) -> None:
        """将走完全部检查且无需复核的译文写入定稿账本，供续译时直接零模型复用；写好图再由 ``share_finals`` 留给本批后面的图纸。"""
        batch = getattr(job.shell, "_batch_finals", None)
        if writer is None and batch is None:
            return
        fp = job.resume_fp or self._fingerprint(job)
        flagged = (
            set(job.invalid_reasons)
            | set(job.review_drafts)
            | set(job.quality_review)
            | set(job.term_review)
        )
        pairs = {
            text: value
            for text, value in job.translations.items()
            if value
            and text not in job.memory_hits
            and text not in job.glossary_hits
            and text not in flagged
        }
        if not pairs:
            return
        terms = self._fixed_terms(job)
        signatures = {text: resume_ledger.term_signature(terms, text) for text in pairs}
        job.finals = {text: (value, signatures[text]) for text, value in pairs.items()}
        if writer is not None:
            writer.finals(fp, pairs, terms=signatures, file=str(job.source))
