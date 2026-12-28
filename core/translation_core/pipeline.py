"""统一翻译核心的主流程：取文字 → 通用流程 → 写回（细则 10.1、10.3，工作包 5.1）。

**主流程只有这一份**，从上到下读就是一个文件翻译的全过程。格式插件（``AdapterHost``）只管
取文字和写回；规则只由这里调用，每到一个位置就把本次工序单里登记在那里的规则按顺序跑一遍
（``registry.REGISTRY``）。没有登记成规则的几步是骨架（工序清单里的 S 编号），写在流程里：

    取文字(S2) → ①每条翻不翻 → ②每条遮住 → 去重(S4) → 识别原文语言(S5) → 文档说明(S6)
    → ①专门通道分流 → 记忆库整段套用(S7) → ③上下文 → ④提示词 → 分批送模型(S9)
    → ⑤收下前检查 → 专门通道翻译 → 停止时没翻的(S15) → ⑥修复 → ⑦全文级 → ⑤定稿后检查
    → ⑨记忆库 → ②每条换回、记账 → ②补段内格式标记 → ⑧写回前核对 → 写回(S12) → 文件属性(S13)
    → ⑤写出以后的检查

和接入前 ``AdapterTaskRunner`` 自己的那一份流程只差一处，而且只在「残留修复阶梯」这个内部开关
关着时才有：确定性的残留体检排到了定稿后检查之前（原来排在存记忆库会话之后），和开关开着时同一个
位置——检查看的永远是改完的最终译文。默认开关下当时新旧输出逐字节相同；旧的那一份在工作包 5.6 删掉了。

去重的范围做成了参数（:class:`DedupScope`）。细则 10.3 和清单差异 1：Word、Excel 是整个任务
去重，扩展格式按每个文件；这三种格式先照旧按每个文件跑，要不要改成整个任务量过再问 maple。
整个任务去重的走法在 ``task_flow.py``（5.2 起 Excel 走那里），两种走法共用一张登记表。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from core import prompt_v2
from core.adapter_subprocess_host import AdapterStopped, stop_with
from core.document_profile import append_profile
from core.format_adapter import AdapterError
from core.language_preflight import AUTO_SOURCE_LANG, preflight_file_source_languages
from core.language_registry import get_source_lang_display
from core.nothing_translated import NothingTranslatedError
from core.output_metadata import write_translation_metadata
from core.request_log import BatchRequestLog
from core.review_edit import record as review_record
from core.review_edit import replay as review_replay
from core.translation_core import resume_ledger
from core.translation_core.hooks import DedupScope, Position
from core.translation_core.job import FileJob, TaskShell
from core.translation_core.registry import StepSheet, TaskFacts, step_sheet
from core.translation_core.rules_text import translate_mixed, translate_unit
from core.translation_core.rules_units import unit_label
from core.translation_core.wording import (
    EXTRACT_SHARE,
    REASON_CHECK_FAILED,
    REASON_REVIEW_DRAFT,
    REASON_UNTRANSLATED,
    STAGE_READ,
    STAGE_TRANSLATE,
    STAGE_WRITE,
    TRANSLATE_SHARE,
)
from core.unit_ledger import STATE_CLEAN, STATE_NEEDS_REVIEW, STATE_SKIPPED, UnitLedger
from engines.base_engine import engine_supports_chat
from translator_adapter import (
    STATUS_LOCKED,
    STATUS_MEMORY,
    STATUS_NEEDS_REVIEW,
    STATUS_TRANSLATED,
    STATUS_UNTRANSLATED,
    TranslatedUnit,
)


class Failure(Exception):
    """一个文件失败了：执行器按 ``fallback`` 给用户一句话。"""

    def __init__(self, cause: BaseException, fallback: str) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.fallback = fallback


class Stopped(Exception):
    """一处译文都没拿到就停了：不写一份和原文一样的文件。"""


@dataclass
class FileOutcome:
    job: FileJob
    ledger: UnitLedger
    #: 这个文件进需复核清单的条数（含格式自己报的、成品体检的）。
    review_count: int


class CoreFlow:
    """一个任务的统一核心。执行器（``TaskShell``）管文件循环和结束消息，这里管一个文件。"""

    def __init__(
        self,
        shell: TaskShell,
        *,
        dedup_scope: DedupScope = DedupScope.FILE,
        resume_writer: resume_ledger.LedgerWriter | None = None,
        resume_replay: resume_ledger.Replay | None = None,
    ) -> None:
        """``dedup_scope``：FILE 每个文件各翻各的；TASK 一个任务里前面文件定了稿的同一句，后面的文件直接沿用
        （整体审查 12-05 第 15 条②）。两种都按文件走完全程、逐个写出，
        工序单都是登记表里「按文件」那一段；Excel、Word 那种先取全部文件再统一翻的走法在 ``task_flow.py``。"""
        if dedup_scope not in (DedupScope.FILE, DedupScope.TASK):
            raise NotImplementedError(f"按文件走的流程不支持 {dedup_scope.value} 这种去重范围")
        self.shell = shell
        self.dedup_scope = dedup_scope
        #: 整个任务去重时：前面文件定了稿的原文 → (译文, 模型带回的段内格式版本或 None)。
        self.finals: dict[str, tuple[str, Any]] = {}
        #: 续译（内部开关 resume_ledger，第 15 条①）：这次记到哪里、上次记了什么；都为空就不记不读。
        self.resume_writer = resume_writer
        self.resume_replay = resume_replay

    def sheet_for(self, job: FileJob) -> StepSheet:
        """本次工序单：看完这个文件的全部翻译单元，列出条件满足的规则。"""
        shell = self.shell
        facts = TaskFacts.of(
            job.units,
            target_lang=shell.target_lang,
            source_lang=shell.source_lang,
            mode=shell.mode,
            smart=bool(getattr(shell.service, "smart_mode", False)),
        )
        sheet = step_sheet(facts, scope=DedupScope.FILE)
        # 过程记录只进日志文件；任务报告里给用户看的那一行，文案等 maple 定。
        logger.info(f"[{shell.label or '扩展'}] {job.name} 本次工序单（{len(sheet.rules)} 道）：{'、'.join(sheet.ids())}")
        return sheet

    @staticmethod
    def _run(sheet: StepSheet, position: Position, job: FileJob) -> None:
        for rule in sheet.at(position):
            rule.run(job)

    def process_file(self, index: int, item: Any, out_path: Path) -> FileOutcome:
        """一个文件走完主流程，写出成品。失败抛 :class:`Failure`，一处译文都没拿到就停了抛 :class:`Stopped`。"""
        shell = self.shell
        path = Path(item.path)
        name = path.name
        shell.file_progress(path, "active", "extract")
        shell.progress(index, 0.0, STAGE_READ, "正在读取")
        try:
            # 用户装的扩展在子进程里取字：按了停止就结束它，不等它取完（最长 120 秒）。
            with stop_with(shell.stop_event):
                units = shell.host.extract(path, shell.options)
        except AdapterStopped as exc:
            raise Stopped() from exc
        except AdapterError as exc:
            raise Failure(exc, "无法读取此文件。") from exc
        job = FileJob(shell=shell, index=index, item=item, path=path, units=units)
        sheet = self.sheet_for(job)

        # ①② 每条单元：翻不翻、遮住什么
        select, mask = sheet.at(Position.UNIT_SELECT), sheet.at(Position.UNIT_MASK)
        for unit in units:
            if any(rule.run(job, unit) for rule in select):
                continue
            job.sent[unit.id] = unit.text
            for rule in mask:
                rule.run(job, unit)
        literals = sum(1 for reason in job.skipped.values() if reason == "literal")
        shell.log("INFO", f"{name}：共 {len(units)} 段，需要翻译 {len(job.sent)} 段")
        if literals:
            shell.log("INFO", f"{name}：{literals} 段只是型号代码、标准号或网址路径，原样保留")
        target_kept = sum(1 for reason in job.skipped.values() if reason == "target_language")
        if target_kept:
            shell.log("INFO", f"{name}：{target_kept} 段已经是目标语言，原样保留")
        shell.progress(index, EXTRACT_SHARE, STAGE_READ, "读取完成")

        try:
            self._translate(job, sheet)
        except NothingTranslatedError as exc:
            raise Failure(exc, str(exc)) from exc

        ledger = self._assemble(job, sheet)
        plan = review_replay.current()
        if plan is not None:
            # 「复核译文」写回：段内格式标记不再请模型补，用记录里补好的（改过的按整段写）。
            plan.file_marks(job)
        else:
            self._run(sheet, Position.UNIT_MARKS, job)
            recorder = review_record.current()
            if recorder is not None:
                recorder.file_written(job)

        if shell.stop_event.is_set() and not any(unit.changed for unit in job.written):
            shell.forget_review(path)
            raise Stopped()

        self._run(sheet, Position.BEFORE_WRITE, job)
        shell.file_progress(path, "active", "generate")
        shell.progress(index, EXTRACT_SHARE + TRANSLATE_SHARE, STAGE_WRITE, "正在写出")
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            job.output = shell.host.write(path, job.written, shell.mode, out_path, shell.options)
            if not write_translation_metadata(job.output.path, shell.translation_metadata(path)):
                logger.debug("扩展输出不支持写入 XL_Translator 文件属性：%s", job.output.path)
        except (AdapterError, OSError) as exc:
            shell.forget_review(path)
            raise Failure(exc, "无法写出此文件。") from exc
        self._run(sheet, Position.AFTER_WRITE, job)
        return FileOutcome(job, ledger, job.extra_review_count)

    def _translate(self, job: FileJob, sheet: StepSheet) -> None:
        """记忆库 + 模型翻译 + 修复 + 检查，结果按送去翻译的文字记在 ``job`` 上。

        「复核译文」写回时不翻译，定稿状态从记录里取（``core.review_edit.replay``）；正常翻译时记下来。
        """
        plan = review_replay.current()
        if plan is not None:
            plan.apply_file(job)
            return
        recorder = review_record.current()
        if recorder is not None:
            recorder.file_core_begin(job)
        try:
            self._translate_file(job, sheet)
        except BaseException:
            if recorder is not None:
                recorder.file_core_failed(job)
            raise
        if recorder is not None:
            recorder.file_core_end(job)

    def _translate_file(self, job: FileJob, sheet: StepSheet) -> None:
        shell = self.shell
        service = shell.service
        stop = shell.stop_event
        index, path = job.index, job.path
        job.texts = texts = list(dict.fromkeys(job.sent.values()))
        if not texts:
            return
        job.lang_pairs = self._lang_pairs(job)
        if self.resume_writer is not None:
            self.resume_writer.file(str(path), len(texts))

        if service.smart_mode and not stop.is_set():
            shell.progress(index, EXTRACT_SHARE, STAGE_TRANSLATE, "正在通读文档，概括文档说明")
            job.profile = str(service.document_profile(texts, log=shell.log) or "").strip()
            shell.add_api_calls(1)

        self._run(sheet, Position.TEXT_ROUTE, job)
        mixed_set = set(job.mixed)
        normal_texts = [text for text in texts if text not in mixed_set]

        shell.file_progress(path, "active", "translate", completed=0, total=len(texts))
        translations, origins, reasons = job.translations, job.origins, job.reasons
        if shell.term_memory is not None:
            job.session = shell.term_memory.open(
                normal_texts,
                profile=job.profile,
                file_path=path,
                location=path.name,
                lang_pairs=job.lang_pairs,
                log=shell.log,
            )
            for text, value in job.session.hits.items():
                if value and text in normal_texts:
                    translations[text] = value
                    origins[text] = "memory"
        if translations:
            shell.add_tm_hits(len(translations))
            shell.log("INFO", f"{path.name}：记忆库已有译文 {len(translations)} 段")
        reused = self._reuse_finals(job, normal_texts)
        resumed = self._resume_finals(job, normal_texts)

        job.remaining = remaining = [text for text in normal_texts if text not in translations]
        already = len(translations)

        def report_from(offset: int):
            def report(done: int, total: int) -> None:
                completed = min(len(texts), already + offset + done)
                shell.file_progress(path, "active", "translate", completed=completed, total=len(texts))
                fraction = completed / max(1, len(texts))
                shell.progress(index, EXTRACT_SHARE + TRANSLATE_SHARE * fraction, STAGE_TRANSLATE, "正在翻译")
                # 批次回调跑在提交批次的线程里：在这里等着就不会再发出新的一批请求。
                shell.wait_if_paused()

            return report

        def on_error(message: str) -> None:
            shell.log("ERROR" if "未能翻译" in message else "WARN", f"{path.name}：{message}")

        job.prompt = service.system_prompt()
        if service.smart_mode and prompt_v2.full_text():
            job.prompt = prompt_v2.append_document(job.prompt, texts, local=service.runs_locally())
        self._run(sheet, Position.CONTEXT, job)
        self._run(sheet, Position.PROMPT, job)
        self._reuse_marks(job, reused)
        self._restore_resumed_marks(job, resumed)
        engine = self._resume_engine(job)
        request_log = BatchRequestLog(shell.log, unit="段", subject="内容", thread_name="adapter-translate-wait-log")

        def on_request(event: Any) -> None:
            request_log.on_event(event)
            shell.count_request(event)

        def model_translate(batch: list[str], offset: int, *, fail_if_nothing_translated: bool = False) -> Any:
            context_options: dict[str, Any] = {"review_contexts": job.review_contexts}
            if job.context_pack is not None:
                context_options["context_pack"] = job.context_pack
            return service.translate(
                batch,
                prompt=job.prompt,
                context=job.profile,
                term_session=job.session,
                progress=report_from(offset),
                should_stop=stop.is_set,
                error_callback=on_error,
                request_callback=on_request,
                engine=engine,
                fail_if_nothing_translated=fail_if_nothing_translated,
                **context_options,
            )

        with request_log:
            if remaining and not stop.is_set():
                # 记忆库没命中、也没有走专门通道的：这一轮就是这个文件唯一的翻译请求，
                # 每一条都因为请求失败没拿到译文时这个文件算失败（core/nothing_translated）。
                model = model_translate(remaining, 0, fail_if_nothing_translated=not translations and not job.mixed)
                job.accepted = accepted = dict(getattr(model, "review_accepted", {}) or {})
                for text, why in (getattr(model, "rejected", {}) or {}).items():
                    # 以前退回的译文按「译文 = 原文」交回，这里误报成「模型原样返回」。
                    reasons[text] = f"{REASON_CHECK_FAILED}：{why}" if why else REASON_CHECK_FAILED
                drafts = dict(getattr(model, "drafts", {}) or {})
                for text, why in drafts.items():
                    # 写入最后一版译文、计入需复核，意见带着修改建议进报告；不存记忆库
                    reasons[text] = f"{REASON_REVIEW_DRAFT}：{why}" if why else REASON_REVIEW_DRAFT
                job.review_drafts.update(drafts)
                if accepted:
                    job.review_accepted.update(accepted)
                    shell.log("INFO", f"{path.name}：{len(accepted)} 段未通过自动检查，经复查意思一致，已采用")
                for text in remaining:
                    value = str(model.get(text) or "").strip()
                    if value:
                        job.received[text] = value
                self._run(sheet, Position.RECEIVE, job)
                for text, value in job.received.items():
                    translations[text] = value
                    origins[text] = "model"
                job.received = {}
            if job.mixed and not stop.is_set():
                translate_mixed(
                    job,
                    prompt=append_profile(job.prompt, job.profile),
                    progress=report_from(len(remaining)),
                    on_error=on_error,
                    retranslate=lambda batch: model_translate(batch, len(remaining)),
                )
        if stop.is_set():
            job.unfinished = {
                text
                for text in [*remaining, *job.mixed]
                if text not in translations and text not in job.echoed and text not in reasons
            }

        self._run(sheet, Position.FIX, job)
        self._run(sheet, Position.WHOLE, job)
        self._run(sheet, Position.FINAL_CHECK, job)
        self._run(sheet, Position.MEMORY, job)
        self._remember_finals(job)
        self._record_finals(job)
        if isinstance(engine, resume_ledger.ReplayEngine) and engine.replayed:
            shell.log("INFO", f"{path.name}：{engine.replayed} 段用上次已付费的回答，没有再问模型")

    # ── 整个任务去重（DedupScope.TASK）：前面文件的定稿，后面文件直接沿用 ──

    def _reuse_finals(self, job: FileJob, normal_texts: list[str]) -> list[str]:
        """记忆库没命中、前面文件已经定了稿的同一句：用同一个译文，不再问模型（来源记成 ``task``）。"""
        if self.dedup_scope is not DedupScope.TASK or not self.finals:
            return []
        reused = [text for text in normal_texts if text not in job.translations and text in self.finals]
        for text in reused:
            job.translations[text] = self.finals[text][0]
            job.origins[text] = "task"
        if reused:
            self.shell.log("INFO", f"{job.name}：{len(reused)} 段前面的文件已经翻过，沿用同一译文")
        return reused

    def _reuse_marks(self, job: FileJob, reused: list[str]) -> None:
        """沿用的句子带着段内格式时，把前面文件模型带回的带标记译文也交给标记引擎，免得再请模型补标记。"""
        engine = job.mark_engine
        if engine is None:
            return
        for text in reused:
            marked = self.finals[text][1]
            if marked is not None:
                engine.marked_translations.setdefault(text, marked)

    def _remember_finals(self, job: FileJob) -> None:
        """这个文件模型翻的、各道检查都过了的（不需复核、不是复查后才采用、不是最后一版）记进任务的定稿表。"""
        if self.dedup_scope is not DedupScope.TASK:
            return
        marked = job.mark_engine.marked_translations if job.mark_engine is not None else {}
        excluded = {*job.reasons, *job.review_accepted, *job.review_drafts, *job.echoed, *job.unfinished, *job.mixed}
        for text in job.texts:
            value = job.translations.get(text)
            if value and job.origins.get(text) == "model" and text not in excluded:
                self.finals.setdefault(text, (value, marked.get(text)))


    # ── 续译（内部开关 resume_ledger）：上次记下的定稿直接用，记下的回答不再付费 ──

    def _resume_on(self) -> bool:
        return self.resume_writer is not None or self.resume_replay is not None

    def _fingerprint(self, job: FileJob) -> str:
        """决定这个文件译文对不对的设置（目标语言、源语言、提示词、我的规则）；模型不算。"""
        from core.user_rules.active import ACTIVE_RULES

        fp = getattr(job, "resume_fp", "")
        if not fp:
            shell = self.shell
            fp = resume_ledger.fingerprint(
                target_lang=str(shell.target_lang or ""),
                source_lang=str(shell.source_lang or ""),
                prompt=str(shell.service.system_prompt() or ""),
                rules=ACTIVE_RULES.get(),
            )
            job.resume_fp = fp
        return fp

    @staticmethod
    def _fixed_terms(job: FileJob) -> list[tuple[str, str]]:
        """这个文件记忆库会话里必须遵守的词条（手动维护的、始终采用的）。"""
        from core.tm_terms import USAGE_ALWAYS

        index = getattr(job.session, "index", None)
        entries = getattr(index, "entries", None) or ()
        return [
            (entry.source, entry.target)
            for entry in entries
            if entry.origin == "manual" or entry.usage == USAGE_ALWAYS
        ]

    def _resume_finals(self, job: FileJob, normal_texts: list[str]) -> list[str]:
        """上次这个设置下已经定稿的句子：直接用（来源记成 ``resume``），不问模型。

        原文改过的对不上、固定术语改过的签名对不上，都照常翻。"""
        replay = self.resume_replay
        if replay is None:
            return []
        fp = self._fingerprint(job)
        terms = self._fixed_terms(job)
        resumed: list[str] = []
        for text in normal_texts:
            if text in job.translations:
                continue
            final = replay.final(fp, text)
            if final is None or final[2] != resume_ledger.term_signature(terms, text):
                continue
            job.translations[text] = final[0]
            job.origins[text] = "resume"
            resumed.append(text)
        if resumed:
            self.shell.log("INFO", f"{job.name}：{len(resumed)} 段上次已经翻好，接着用")
        return resumed

    def _restore_resumed_marks(self, job: FileJob, resumed: list[str]) -> None:
        engine, replay = job.mark_engine, self.resume_replay
        if engine is None or replay is None:
            return
        fp = self._fingerprint(job)
        for text in resumed:
            final = replay.final(fp, text)
            if final is not None and final[1] is not None:
                engine.marked_translations.setdefault(text, tuple(final[1]))

    def _resume_engine(self, job: FileJob) -> Any:
        """开着续译时，在送模型的引擎外面包一层：记过的回答交回，新的回答记下来。"""
        if not self._resume_on():
            return job.mark_engine
        inner = job.mark_engine if job.mark_engine is not None else self.shell.service.engine()
        return resume_ledger.ReplayEngine(
            inner, fp=self._fingerprint(job), replay=self.resume_replay, writer=self.resume_writer
        )

    def _record_finals(self, job: FileJob) -> None:
        """这个文件定了稿、不需复核的句子记进续译记录（上次沿用的也再记一遍，最新一份记录自己就够用）。

        前面文件已经翻过、这里沿用的（``task``）也记：不然扫描时这个文件
        算成「翻了一半」，接着翻时也要再去前面文件的定稿里找。"""
        if self.resume_writer is None:
            return
        excluded = {*job.reasons, *job.review_accepted, *job.review_drafts, *job.echoed, *job.unfinished, *job.mixed}
        pairs = {
            text: value
            for text in job.texts
            if (value := job.translations.get(text))
            and job.origins.get(text) in ("model", "resume", "task")
            and text not in excluded
        }
        if not pairs:
            return
        terms = self._fixed_terms(job)
        marked = job.mark_engine.marked_translations if job.mark_engine is not None else {}
        self.resume_writer.finals(
            self._fingerprint(job),
            pairs,
            marked,
            {text: resume_ledger.term_signature(terms, text) for text in pairs},
            file=str(job.path),
        )

    def _lang_pairs(self, job: FileJob) -> list[str] | None:
        """S5 源语言为自动识别时：这个文件一次语言预检，返回记忆库要查的语言对。"""
        shell = self.shell
        if shell.source_lang != AUTO_SOURCE_LANG or not job.texts:
            return None
        engine = shell.service.engine()
        if not engine_supports_chat(engine):
            return None
        path = job.path
        shell.file_progress(path, "active", "detect")
        shell.progress(job.index, EXTRACT_SHARE, STAGE_TRANSLATE, "正在识别原文语言")
        result = preflight_file_source_languages(
            job.texts, target_lang=shell.target_lang, request=lambda system, user: engine.chat(system, user)
        )
        if result.requested:
            shell.add_api_calls(1)
        if result.source_langs:
            shell.languages[path.name] = list(result.source_langs)
            shell.log(
                "INFO",
                f"{path.name}：已识别原文语言：" + "、".join(get_source_lang_display(code) for code in result.source_langs),
            )
            pairs = list(result.tm_lang_pairs(shell.target_lang))
            return pairs or None
        if result.error:
            shell.log("WARN", f"{path.name}：未能识别原文语言，记忆库按常见原文语言查找")
        return None


    def _assemble(self, job: FileJob, sheet: StepSheet) -> UnitLedger:
        """②每条换回、记账：每处出现的单元拿到最终译文和状态，需复核的进清单。"""
        shell = self.shell
        restore = sheet.at(Position.UNIT_RESTORE)
        translations, reasons, unfinished = job.translations, job.reasons, job.unfinished
        ledger = UnitLedger()
        written = job.written
        review_count = 0
        for unit in job.units:
            ledger.register(unit.id, source_text=unit.text, source_anchor=unit.context or unit.id)
            sent = job.sent.get(unit.id)
            if sent is None:
                ledger.set_state(unit.id, STATE_SKIPPED, skip_reason=job.skipped.get(unit.id, "no_text"))
                written.append(TranslatedUnit(unit.id, unit.text, unit.text, STATUS_LOCKED))
                continue
            value = translations.get(sent)
            for rule in restore:
                value = rule.run(job, unit, sent, value)
            if value is None:
                if sent in unfinished:
                    ledger.set_state(unit.id, STATE_SKIPPED, skip_reason="stopped")
                    written.append(TranslatedUnit(unit.id, unit.text, unit.text, STATUS_UNTRANSLATED))
                    continue
                reason = reasons.get(sent) or REASON_UNTRANSLATED
                ledger.set_state(unit.id, STATE_NEEDS_REVIEW, evidence=reason)
                written.append(TranslatedUnit(unit.id, unit.text, unit.text, STATUS_UNTRANSLATED))
                shell.add_review(job.path, unit_label(unit), unit.text, reason, kept_source=True)
                review_count += 1
                continue
            reason = reasons.get(sent)
            if reason:
                ledger.set_state(unit.id, STATE_NEEDS_REVIEW, evidence=reason)
                written.append(TranslatedUnit(unit.id, unit.text, value, STATUS_NEEDS_REVIEW))
                shell.add_review(job.path, unit_label(unit), unit.text, reason, kept_source=False)
                review_count += 1
                continue
            if sent in job.review_accepted:
                shell.add_review_accepted(job.path, unit_label(unit), unit.text, job.review_accepted[sent])
            ledger.set_state(unit.id, STATE_CLEAN, evidence=job.origins.get(sent, ""))
            status = STATUS_MEMORY if job.origins.get(sent) == "memory" else STATUS_TRANSLATED
            written.append(TranslatedUnit(unit.id, unit.text, value, status))
        assert not ledger.unresolved(), "every unit must have a final state"
        job.extra_review_count = review_count
        return ledger


def translate_late_unit(unit: Any, *, service: Any, rules: Any, prompt: str, resume_writer: Any, resume_replay: Any,
                        **options: Any) -> tuple[TranslatedUnit | None, str]:
    """主流程走完以后才发现还缺译文的一条：守「我的规则」单独补译（``rules_text.translate_unit``），照样续译记账。"""
    fp = resume_ledger.fingerprint(target_lang=str(service.target_lang or ""), prompt=prompt, rules=rules,
                                   source_lang=str(service.source_lang or ""))

    def wrap(engine: Any) -> Any:
        return resume_ledger.ReplayEngine(engine, fp=fp, replay=resume_replay, writer=resume_writer)

    return translate_unit(unit, service=service, rules=rules, prompt=prompt, wrap=wrap, **options)
