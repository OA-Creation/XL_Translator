"""统一翻译核心：每页去重的走法（工作包 5.4，PDF 原位替换）。

PDF 原位替换一页一页走：格式（``core.pdf_vector``）读出这一页的文字行、逐行定下翻不翻、把只差大小写
和空格的几行并成一条，连同这一页专属的判断（``PageJob.fmt``）交到这里；这里从上到下走一遍，结果写在每一行上，格式再按它擦字、写回。没有
登记成规则的几步是骨架（S 编号），写在流程里：

    基本提示词 → ④附加要求 → 文档说明(S6) → ③相邻文字 → 去重(S4) → 记忆库整段套用(S7)
    → 分批送模型(S9，含页面自己的数字、比较符号检查交给模型复查，原样还回的再问一次)
    → ⑤收下、核对 → ⑥修复 → ⑨进记忆库

每到一个位置就把本次工序单里登记在那里的规则按登记表的顺序跑一遍。顺序和接入前 ``classify.py`` 里
``_translate_rows`` 那一段一字不差（当时假模型下每一行、写出的 PDF 逐字节相同）；那一段在工作包 5.6 删掉了。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from loguru import logger

from core import prompt_v2
from core.length_anomaly import length_anomaly
from core.translation_core import resume_ledger
from core.translation_core.hooks import PAGE_POSITION_ORDER, DedupScope, Position
from core.translation_core.page_job import PageJob, prepare_page_terms
from core.translation_core.page_send import (
    supports_resend_unchanged,
    takes_extra_check,
    takes_source_lang,
    takes_review_contexts,
    takes_wrap_engine,
    translate_with_retry,
)
from core.translation_core.registry import StepSheet, TaskFacts, step_sheet
from core.user_rules.active import ACTIVE_RULES


def _sent_forms(texts: Iterable[str]) -> list[str]:
    """记录里这几句可能的写法：原文；「我的规则」遮过保护片段再发出去的，还有遮过的样子。"""
    texts = list(texts)
    rules = ACTIVE_RULES.get()
    return list(dict.fromkeys([*texts, *(rules.masked_form(text)[0] for text in texts if rules)]))


class _PageReplayTranslate:
    """包住每页走法的 translate 钩子：命中断点回答时零调用交回，新回答即时落盘。

    钩子收 ``wrap_engine`` 时把 ``ReplayEngine`` 包到引擎上，每一批回来就记，断在补问时不重付；收不了的
    （自带译文的钩子）等整页交回再记。"""

    def __init__(
        self,
        inner: Any,
        *,
        fp: str,
        replay: resume_ledger.Replay | None,
        writer: resume_ledger.LedgerWriter | None,
    ) -> None:
        self._inner = inner
        self._fp = fp
        self._replay = replay
        self._writer = writer
        self._replayed = 0
        self._engines: list[resume_ledger.ReplayEngine] = []
        self._by_batch = takes_wrap_engine(inner)
        # 透传外层钩子能力标记，让 translate_with_retry 保持原有行为。
        self.takes_source_lang = takes_source_lang(inner)
        self.takes_extra_check = takes_extra_check(inner)
        self.resends_unchanged = supports_resend_unchanged(inner)
        self.takes_review_contexts = takes_review_contexts(inner)
        self._should_stop = getattr(inner, "should_stop", None)

    @property
    def replayed(self) -> int:
        return self._replayed + sum(engine.replayed for engine in self._engines)

    def _wrap_engine(self, engine: Any) -> Any:
        wrapped = resume_ledger.ReplayEngine(engine, fp=self._fp, replay=self._replay, writer=self._writer)
        self._engines.append(wrapped)
        return wrapped

    def _stopped(self) -> bool:
        return self._should_stop is not None and self._should_stop()

    def _terms_for_unanswered(self, prepare: Any) -> Any:
        """按页定词只看真正送出的文字：上次已有回答的不算。"""
        replay = self._replay
        if prepare is None or replay is None:
            return prepare

        def unanswered(texts: list[str], *args: Any) -> None:
            left = [text for text in texts if not any(replay.has_answer(self._fp, form) for form in _sent_forms([text]))]
            if left:
                prepare(left, *args)

        return unanswered

    def _hold_reviewed(self, raw: Any) -> None:
        if self._writer is None:
            return
        stopped = self._stopped()
        # 停止后交回的长度异常译文可能还没复查过，也没有标记：续译时一样重新问、照常复查。
        unreviewed = [t for t, value in dict(raw).items() if stopped and length_anomaly(t, value)]
        flagged = [*(getattr(raw, "drafts", None) or {}), *(getattr(raw, "review_accepted", None) or {}), *unreviewed]
        self._writer.hold(self._fp, _sent_forms(flagged))

    def __call__(self, texts: list[str], system_prompt: str, **extra: Any) -> Any:
        from core.text_translation_service import TranslationResults

        if self._by_batch:
            token = prepare_page_terms.set(self._terms_for_unanswered(prepare_page_terms.get()))
            try:
                raw = self._inner(texts, system_prompt, wrap_engine=self._wrap_engine, **extra)
            except BaseException:
                if self._replay is not None:
                    self._replay.cut = True  # 外面会接住这个错，把这一页当没译出
                raise
            finally:
                prepare_page_terms.reset(token)
            if raw is None:  # 整批都没通过检查时是空的，但带着原因，不能用 ``or {}``
                raw = {}
            self._hold_reviewed(raw)
            # 停止时可能只是没来得及复查：回答留着，续译时交回并补上复查。
            if self._writer is not None and not self._stopped():
                void = _sent_forms(getattr(raw, "rejected", None) or {})
                self._writer.void(self._fp, void)
                if self._replay is not None:
                    self._replay.keep_unused(self._writer, self._fp, void)
            return raw

        hits: dict[str, resume_ledger.Answer] = {}
        misses: list[str] = []
        for text in texts:
            if text in hits:
                continue
            entry = self._replay.take(self._fp, text) if self._replay is not None else None
            if entry is None:
                misses.append(text)
            else:
                hits[text] = entry

        out: dict[str, str] = {}
        review_accepted: dict[str, str] = {}
        rejected: dict[str, str] = {}
        drafts: dict[str, str] = {}

        if misses:
            try:
                raw = self._inner(misses, system_prompt, **extra) or {}
            except BaseException:
                if self._replay is not None:
                    for text, entry in hits.items():
                        self._replay.put_back(self._fp, text, entry)
                raise
            review_accepted.update(getattr(raw, "review_accepted", None) or {})
            rejected.update(getattr(raw, "rejected", None) or {})
            drafts.update(getattr(raw, "drafts", None) or {})
            self._hold_reviewed(raw)
            for text, value in dict(raw).items():
                out[text] = value
                if (
                    self._writer is not None
                    and text in misses
                    and isinstance(value, str)
                    and value
                    and value != text
                    and text not in rejected
                ):
                    self._writer.answer(self._fp, text, value)

        self._replayed += len(hits)
        for text, (value, _marked, _lang, _eligible) in hits.items():
            out[text] = value

        return TranslationResults(
            out,
            review_accepted=review_accepted,
            rejected=rejected,
            drafts=drafts,
        )


def _page_fixed_terms(session: Any) -> list[tuple[str, str]]:
    """当前页记忆库会话里必须遵守的固定词条（手动维护 / 始终采用）。"""
    from core.tm_terms import USAGE_ALWAYS

    index = getattr(session, "index", None)
    entries = getattr(index, "entries", None) or ()
    return [
        (entry.source, entry.target)
        for entry in entries
        if entry.origin == "manual" or entry.usage == USAGE_ALWAYS
    ]


class PageCoreFlow:
    """一页（每页去重）的统一核心。"""

    dedup_scope = DedupScope.PAGE
    label = "PDF 原位替换"

    def sheet(self, job: PageJob) -> StepSheet:
        """本次工序单：条件看语言方向和内部开关（这一页没有输出方式、类型标签之分）。"""
        facts = TaskFacts(
            target_lang=job.target_lang,
            source_lang=job.source_lang,
            mode="",
            smart=bool(getattr(job.memory, "smart_mode", job.profile_fn is not None)),
            fmt="pdf_inplace",
        )
        sheet = step_sheet(facts, scope=DedupScope.PAGE)
        logger.debug(f"[{self.label}] 本次工序单（{len(sheet.rules)} 道）：{'、'.join(sheet.ids())}")
        return sheet

    @staticmethod
    def _run(sheet: StepSheet, position: Position, job: PageJob) -> None:
        assert position in PAGE_POSITION_ORDER, position
        for rule in sheet.at(position):
            rule.run(job)

    @staticmethod
    def _resume_fingerprint(job: PageJob, base_prompt: str) -> str:
        if not job.resume_fp:
            job.resume_fp = resume_ledger.fingerprint(
                target_lang=str(job.target_lang or ""),
                source_lang=str(job.source_lang or ""),
                prompt=base_prompt,
                rules=ACTIVE_RULES.get(),
            )
        return job.resume_fp

    @staticmethod
    def _record_page_finals(job: PageJob) -> None:
        writer = job.resume_writer
        if writer is None or not job.resume_fp:
            return
        # 同一输入可能既来自可信文字层，也来自低置信 OCR；后者不能把前者的问题重新存成定稿。
        flagged = {row["model_input"] for row in job.to_model if row.get("key_info_review")}
        finals = job.language_finals
        pairs: dict[str, str] = {}
        for row in job.to_model:
            if (
                row.get("decision") == "write"
                and row.get("decision_reason") in ("model_translation", "resume")
                and not row.get("term_review")
            ):
                src = str(row.get("model_input") or "")
                dst = str(row.get("translation") or "")
                if src and dst and src not in flagged and finals.get(src, row) is row:
                    pairs[src] = dst
        if not pairs:
            return
        terms = _page_fixed_terms(job.session)
        file_label = str(job.resume_file or job.memory_file or "")
        writer.finals(
            job.resume_fp,
            pairs,
            terms={text: resume_ledger.term_signature(terms, text) for text in pairs},
            file=file_label,
        )

    def translate(self, job: PageJob) -> None:
        with resume_ledger.carry_if_cut(
            job.resume_writer, job.resume_replay, getattr(job.translate, "should_stop", None)
        ):
            self._translate(job)

    def _translate(self, job: PageJob) -> None:
        """记忆库 + 模型翻译 + 收下 + 修复 + 存记忆库，结果写在 ``job.to_model`` 的每一行上。"""
        sheet = self.sheet(job)
        replay_wrapper: _PageReplayTranslate | None = None
        if job.to_model and job.translate is not None:
            job.prompt = job.fmt.prompt
            self._run(sheet, Position.PROMPT, job)
            # 指纹只基于稳定基础提示词（不含每页动态场景说明或邻居上下文），支持中断后续译命中。
            base_prompt = job.prompt
            # S6：「自动识别场景」时请模型读一遍这一页，写一段文档说明
            if job.profile_fn is not None:
                try:
                    job.scene = job.profile_fn(
                        [r["source_text"] for r in job.rows if any(ch.isalpha() for ch in r["source_text"])]
                    ) or ""
                except Exception as exc:  # noqa: BLE001 - the description is optional
                    job.errors.append(job.fmt.error_reason(exc))
                job.prompt = prompt_v2.append_document(
                    job.prompt,
                    [r["source_text"] for r in job.rows if any(ch.isalpha() for ch in r["source_text"])],
                    local=bool(getattr(job.translate, "runs_locally", False)),
                )
                if job.scene:
                    from core.document_profile import append_profile

                    job.prompt = append_profile(job.prompt, job.scene)
            self._run(sheet, Position.CONTEXT, job)
            # S4：去重
            inputs = sorted({r["model_input"] for r in job.to_model})
            # S7：记忆库整段套用
            if job.memory is not None:
                try:
                    job.session = job.memory.open(
                        inputs, profile=job.scene, file_path=job.memory_file, location=job.memory_location,
                        lang_pairs=[f"{job.source_lang}-{job.memory.target_lang}"], log=job.log,
                    )
                    job.from_memory = {k: v for k, v in job.session.hits.items() if v}
                except Exception as exc:  # noqa: BLE001 - the memory is optional, the page still translates
                    job.errors.append(job.fmt.error_reason(exc))
                    job.session = None

            resume_on = job.resume_writer is not None or job.resume_replay is not None
            fp = self._resume_fingerprint(job, base_prompt) if resume_on else ""
            if job.resume_writer is not None and inputs:
                file_label = str(job.resume_file or job.memory_file or "")
                if file_label:
                    job.resume_writer.file(file_label, len(inputs))

            if job.resume_writer is not None and job.resume_replay is not None and job.resume_replay.held:
                # 上次带过复查标记的句子接着记下：这次又中断时，下一次照样知道要重新问。
                job.resume_writer.hold(fp, [text for text in _sent_forms(inputs) if (fp, text) in job.resume_replay.held])

            # 续译定稿直接命中，跳过模型请求（零重复扣费）
            resumed_finals: dict[str, str] = {}
            if job.resume_replay is not None and fp:
                terms = _page_fixed_terms(job.session)
                for text in inputs:
                    if text in job.from_memory:
                        continue
                    final = job.resume_replay.final(fp, text)
                    if final is not None and final[2] == resume_ledger.term_signature(terms, text):
                        resumed_finals[text] = final[0]
                        job.from_resume.add(text)
                if resumed_finals and job.log is not None:
                    job.log("INFO", f"断点续译：{len(resumed_finals)} 条已定稿句段直接复用，跳过模型调用")

            # S9：分批送模型
            ask = [text for text in inputs if text not in job.from_memory and text not in resumed_finals]
            if ask:
                translate: Any = job.translate
                if resume_on and fp:
                    replay_wrapper = _PageReplayTranslate(
                        translate, fp=fp, replay=job.resume_replay, writer=job.resume_writer
                    )
                    translate = replay_wrapper
                extra = {"term_session": job.session} if job.session is not None else {}
                if job.fmt.named_source and takes_source_lang(translate):
                    extra["source_lang"] = job.source_lang
                if takes_extra_check(translate):
                    # 这一页的数字、比较符号、残留原文（R5.9）：和公共规则一起只放行，没过的交给模型复查。
                    extra["extra_check"] = job.fmt.page_rule_problem
                if job.review_context_map and takes_review_contexts(translate):
                    extra["review_contexts"] = job.review_context_map
                # 两种重发路径共用这个判据，按输入记录，避免修复阶段对同一句再问第三次。

                def needs_another_try(text: str, answer: str | None) -> bool:
                    if not job.fmt.needs_another_try(text, answer):
                        return False
                    job.resent_inputs.add(text)
                    return True

                token = prepare_page_terms.set(job.prepare_terms)
                try:
                    job.res, job.retried = translate_with_retry(
                        ask, job.prompt, translate, job.errors,
                        accepted=job.review_accepted, rejected=job.review_rejected, drafts=job.review_drafts,
                        needs_another_try=needs_another_try, error_reason=job.fmt.error_reason, **extra,
                    )
                finally:
                    prepare_page_terms.reset(token)
            job.res.update(resumed_finals)
            job.res.update(job.from_memory)
        self._run(sheet, Position.RECEIVE, job)
        self._run(sheet, Position.FIX, job)
        self._run(sheet, Position.MEMORY, job)
        self._record_page_finals(job)
        if replay_wrapper is not None and replay_wrapper.replayed and job.log is not None:
            job.log("INFO", f"断点续译：{replay_wrapper.replayed} 条沿用上次已付费回答，未重复请求模型")
