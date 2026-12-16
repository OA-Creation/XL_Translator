"""格式适配器的通用执行器（扩展性阶段 D）。

所有格式适配器共用这一个执行器：适配器只负责「取字」和「写回」（``core/format_adapter.py``
的 ``AdapterHost``）。执行器管整个任务（文件顺序、暂停停止、进度、需复核清单、结果）；每个文件
从取字到写出由统一翻译核心跑（``core.translation_core.pipeline.CoreFlow``，规则按登记表的顺序）。
旧的那一份流程在工作包 5.6 删掉了。一个文件经过的步骤——

1. ``host.extract`` 取出单元；``locked`` 的、没有文字的原样写回，其余登记进台账
   （``core/unit_ledger.py``）；
2. 源语言为「自动识别」时，每个文件一次语言预检（``core/language_preflight.py``），定下
   记忆库按哪些语言对查；
3. 「自动识别场景」时先通读写一段文档说明；记忆库会话（``DocumentTermMemory``）整段复用，
   其余经 ``TextTranslationService`` 分批翻译（速率与重试、提示词、逐批日志、句中词条核对）；
4. 残留体检（``run_residual_pass``）；
5. ``host.write`` 按「双语对照」开关写出；
6. 需复核的单元汇总成一份「需复核清单.txt」放在输出目录里。

复核口径与 CAD、PDF 原位替换一致：没拿到译文的单元保留原文、记「未获得译文」、计入需复核；
有译文但体检发现仍有原文、或未采用设定译法的，保留译文并计入需复核。模型原样还回原文（或质量
校验把译文退回原文）也算没拿到译文——原文确实是要翻的源语言文字时（与 Excel、Word 的「未译源文」
同一个判据），不算已翻译、不进记忆库。

``TextUnit.protected`` 里的片段（行内代码、链接地址）翻译前换成 ``⟦1⟧`` 这样的标记，
翻译后换回；标记没有原样回来的单元保留原文并计入需复核，保证这些片段一个字符不变。

段内格式（``TextUnit.marked``，``<g1>…</g1>``）与 Word 共用 ``core/word_inline_marks.py``：
``InlineMarkEngine`` 包住引擎，把带标记的原文发出去、收回带标记的译文；记忆库命中的、
仅译文模式下另走一路翻的、标记没完整回来的、体检改过的，定稿后用 ``place_marks`` 让模型只补
标记。补不上的 ``marked_translation`` 留空，适配器按整段写法写回。校验、记忆库和复核只看纯文本。

仅译文模式下，原文是中文时，已经夹着外文的内容（「土石方工程合计 Total of Earthworks」）
与 Excel、Word 同一套规则单独翻（``core/mixed_language.py``）：整体翻成目标语言、不用记忆库；
模型认为原文已有双语的再整体翻一遍，仍翻不出的保留原文、计入需复核；译文里仍夹着没翻的外文的
保留译文、计入需复核。双语对照模式不分流，照常翻译。

执行器不认识任何具体格式；暂停在文件之间和两批请求之间生效，停止时已拿到的译文照常写出。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from core.slide_review_positions import SlideTitles
from core.source_layout import SourceLayout
from core.bilingual_writer import bilingual_output_name
from core.output_metadata import build_translation_metadata
from core.document_terms import make_term_picker
from core.file_progress import FileProgressReporter, file_progress_id
from core.format_adapter import TARGET_LANG_OPTION_KEY, AdapterHost
from core.language_preflight import AUTO_SOURCE_LANG
from core.language_registry import get_target_lang_display
from core.request_progress import BATCH_EVENT_DONE
from core.runner_base import BaseTaskRunner
from core.user_facing_errors import user_facing_reason
from core.task_runner_messages import DoneMsg, ErrorMsg, LogMsg, ProgressMsg, StoppedMsg
from core.unit_ledger import (
    UnitLedger,
)
from engines.base_engine import engine_supports_chat
from translator_adapter import (
    MODE_BILINGUAL,
    MODE_TRANSLATION_ONLY,
    STATUS_MEMORY,
    STATUS_TRANSLATED,
    OutputFile,
    TextUnit,
    TranslatedUnit,
)

from core.translation_core.wording import (  # noqa: E402 - 和统一核心同一份文字
    PROGRESS_SCALE as _PROGRESS_SCALE,
    REASON_KEY_INFO,
    REASON_PROTECTED,
    REASON_RESIDUAL,
    REASON_TERM,
    REASON_UNTRANSLATED,
    REVIEW_ACCEPTED_TYPE,
    REVIEW_ITEMS_IN_RESULT,
    REVIEW_LIST_NAME,
    STAGE_WRITE as _STAGE_WRITE,
)
from core.translation_core.rules_units import mask_protected, unmask_protected  # noqa: E402
from core.translation_core.hooks import DedupScope  # noqa: E402
from core.translation_core.registry import TaskFacts, registered_rule  # noqa: E402

# ── 执行器 ──────────────────────────────────────────────────────────────────


@dataclass
class _ReviewEntry:
    file: str
    unit: str
    source: str
    reason: str
    #: True when the output keeps the source text here, False when it keeps the translation.
    kept_source: bool = True


class AdapterTaskRunner(BaseTaskRunner):
    """按文件逐个处理：取字 → 识别语言 → 记忆库 + 模型翻译 → 体检 → 写回。"""

    _thread_name = "adapter-translation"

    #: 「继续上次翻译」：上一次任务的输出文件夹；读那次没做完留下的续译记录（内部开关 resume_ledger 开着时才有用；
    #: 扫描接口和弹窗接上之前只由调用方设）。这次照常写进新的输出文件夹。
    resume_output_dir: str | Path | None = None

    def __init__(
        self,
        files: list[Any],
        *,
        host: AdapterHost,
        service: Any,
        source_root: Path,
        output_dir: Path,
        target_lang: str,
        source_lang: str = AUTO_SOURCE_LANG,
        bilingual: bool = False,
        options: Mapping[str, Any] | None = None,
        key_overrides: dict[str, str] | None = None,
        label: str = "",
        translation_parameters: Mapping[str, Any] | None = None,
        output_mode: str = "task_folder",
        fallback_used: str = "",
        surface_key: str = "extension",
    ) -> None:
        self._init_runner_shell()
        self._files = list(files)
        self._host = host
        self._service = service
        self._source_root = Path(source_root)
        self._layout: SourceLayout | None = None
        self._output_dir = Path(output_dir)
        # 本任务已经选定的译文路径（文件还没写出来时也要避开，见 _output_path）。
        self._reserved_outputs: set[Path] = set()
        self._target_lang = target_lang
        self._source_lang = str(source_lang or AUTO_SOURCE_LANG)
        self._mode = MODE_BILINGUAL if bilingual else MODE_TRANSLATION_ONLY
        # 交给适配器的开关值，带上目标语言（写回时改语言属性、断行规则用）。
        self._options = {**dict(options or {}), TARGET_LANG_OPTION_KEY: target_lang}
        self._key_overrides = dict(key_overrides or {})
        self._label = label
        self._translation_parameters = dict(translation_parameters or {})
        self._output_mode = str(output_mode or "task_folder")
        self._fallback_used = str(fallback_used or "")
        self._surface_key = str(surface_key or "extension")
        self._pause_event = threading.Event()
        self._file_progress = FileProgressReporter(self._queue, self._files, self._source_root)
        weights = [1.0 + self._size_kb(item) / 50 for item in self._files] or [1.0]
        total = sum(weights)
        self._file_shares = [weight / total for weight in weights]
        self._file_offsets = [sum(self._file_shares[:index]) for index in range(len(weights))]
        self._term_memory: Any = None
        self._api_calls = 0
        self._api_calls_lock = threading.Lock()
        self._tm_hits = 0
        self._review: list[_ReviewEntry] = []
        # 规则没过、复查判意思一致而采用的：不算需复核，结果报告里单列一行。
        self._review_accepted: list[_ReviewEntry] = []
        self._languages: dict[str, list[str]] = {}
        # 全文审校（R7.7，按文件走）每个文件的改动：相对路径 → core.full_review_step.report 的结果。
        self._full_review_reports: dict[str, dict[str, Any]] = {}
        self._core: Any = None
        self._process_artifacts: Any = None
        self._resume_writer: Any = None
        self._resume_replay: Any = None

    # ── 暂停 ─────────────────────────────────────────────────────────────

    def _before_start(self) -> None:
        self._pause_event.clear()

    def pause(self) -> None:
        self._pause_event.set()

    def resume(self) -> None:
        self._pause_event.clear()

    def _wait_if_paused(self) -> None:
        """暂停时在这里等：文件之间，或两批请求之间（批次回调里，不再发出新的一批）。"""
        while self._pause_event.is_set() and not self._stop_event.is_set():
            time.sleep(0.05)

    # ── 进度 ─────────────────────────────────────────────────────────────

    @staticmethod
    def _size_kb(item: Any) -> float:
        size = getattr(item, "size_kb", None)
        if isinstance(size, (int, float)):
            return float(size)
        try:
            return Path(item.path).stat().st_size / 1024
        except OSError:
            return 0.0

    def _progress(self, index: int, fraction: float, stage: str, activity: str) -> None:
        """整批进度：前面的文件 + 当前文件的 ``fraction``（phase_total = 0，界面直接用比例）。"""
        share = self._file_offsets[index] + self._file_shares[index] * max(0.0, min(1.0, fraction))
        total = len(self._files)
        detail = f"{activity}：第 {index + 1} / {total} 个文件" if total > 1 else activity
        self._queue.put(
            ProgressMsg(
                0,
                0,
                f"{stage} · {detail}",
                int(round(min(1.0, share) * _PROGRESS_SCALE)),
                _PROGRESS_SCALE,
            )
        )

    def _term_picker_option(self) -> dict[str, Any]:
        """「自动识别场景」：每个文件里反复出现的词先定统一译法，随批附上（R7.1，与 Excel、Word、CAD 相同）。"""
        service = self._service
        settings = getattr(service, "settings", None)
        # 条件以登记表 R7.1（按文件走那一行）为准：设置「翻译流程」表也照它显示。
        smart = bool(getattr(service, "smart_mode", False))
        facts = TaskFacts(target_lang=self._target_lang, source_lang="", mode="", smart=smart)
        if not registered_rule("R7.1", DedupScope.FILE).when.holds(facts) or settings is None:
            return {}
        engine = service.engine()
        if not engine_supports_chat(engine):
            return {}
        return {"term_picker": make_term_picker(settings, engine, target_lang=self._target_lang, log=self._log)}

    def _count_requests(self, event: Any) -> None:
        if getattr(event, "kind", "") == BATCH_EVENT_DONE:
            with self._api_calls_lock:
                self._api_calls += 1

    # ── 主流程 ───────────────────────────────────────────────────────────

    def _run(self) -> None:
        """任务包在一个过程目录里：没做完（停止、出错、软件退出）记录就留着，下次接着翻。"""
        self._open_resume()
        status = "interrupted"
        try:
            status = self._run_files()
        finally:
            if self._process_artifacts is not None:
                try:
                    self._process_artifacts.finish(status)
                except (OSError, ValueError) as exc:
                    logger.warning(f"[{self._label or '扩展'}] 续译记录收尾失败：{exc!r}")

    def _open_resume(self) -> None:
        from core.process_artifacts import ProcessArtifacts, latest_resumable
        from core.translation_core import resume_ledger

        if self.resume_output_dir:
            previous = latest_resumable(Path(self.resume_output_dir), "adapter")
            ledger = previous / resume_ledger.LEDGER_NAME if previous is not None else None
            if ledger is not None and ledger.is_file():
                self._resume_replay = resume_ledger.load([ledger])
                finals, answered = self._resume_replay.counts()
                self._log("INFO", f"接着上次翻译：上次已定稿 {finals} 段，另有 {answered} 段的回答已付费")
            else:
                self._log("INFO", "没有找到上次没翻完的记录，从头翻译")
        try:
            self._process_artifacts = ProcessArtifacts.create("adapter", self._output_dir)
        except (OSError, ValueError) as exc:
            logger.warning(f"[{self._label or '扩展'}] 建不了续译记录目录：{exc!r}，这次不记")
            return
        self._resume_writer = resume_ledger.LedgerWriter(self._process_artifacts.work_dir / resume_ledger.LEDGER_NAME)
        self._resume_writer.task(
            surface=self._surface_key,
            target_lang=self._target_lang,
            files=[str(Path(item.path)) for item in self._files],
        )

    def _run_files(self) -> str:
        """跑完所有文件，交回过程目录的收尾状态（succeeded / failed / cancelled）。"""
        started = time.monotonic()
        results: list[dict[str, Any]] = []
        try:
            self._output_dir.mkdir(parents=True, exist_ok=True)
            self._file_progress.emit_many("waiting", "extract")
            self._term_memory = self._service.term_memory(log=self._log, **self._term_picker_option())
            for index, item in enumerate(self._files):
                self._wait_if_paused()
                if self._stop_event.is_set():
                    self._stopped(results, index)
                    return "cancelled"
                results.append(self._process_file(index, item))
                if self._stop_event.is_set():
                    self._stopped(results, index + 1)
                    return "cancelled"
        except Exception as exc:  # noqa: BLE001 - a crash ends the task with a sentence
            logger.opt(exception=exc).error(f"[{self._label or '扩展'}] 任务出错：{exc!r}")
            message = user_facing_reason(exc, fallback="出现意外问题，任务未能完成。")
            self._log("ERROR", message)
            self._queue.put(
                ErrorMsg(
                    message=message,
                    output_dir=str(self._output_dir),
                    files=results,
                    review=self._review_summary(),
                    terms=self._finish_terms(),
                    full_review=self._full_review_summary(),
                )
            )
            return "failed"
        review = self._review_summary()
        if results and not any(result.get("success") for result in results):
            self._queue.put(
                ErrorMsg(
                    message=str(results[0].get("error") or "所有文件均未能生成。"),
                    output_dir=str(self._output_dir),
                    files=results,
                    review=review,
                    terms=self._finish_terms(),
                    full_review=self._full_review_summary(),
                )
            )
            return "failed"
        self._queue.put(
            DoneMsg(
                output_dir=str(self._output_dir),
                file_results=results,
                elapsed_sec=round(time.monotonic() - started, 2),
                tm_hit_count=self._tm_hits,
                api_call_count=self._api_calls,
                files=results,
                review=review,
                terms=self._finish_terms(),
                full_review=self._full_review_summary(),
                language={"detected": dict(self._languages)} if self._languages else {},
            )
        )
        # 有文件没做成（如额度用完）：记录留着，下次接着翻。
        return "succeeded" if all(result.get("success") for result in results) else "failed"

    def _stopped(self, results: list[dict[str, Any]], next_index: int) -> None:
        for item in self._files[next_index:]:
            results.append(self._file_result(item, status="unstarted", success=False))
        self._file_progress.emit_many("unstarted", "not_started")
        self._log("WARN", "任务已停止")
        self._queue.put(
            StoppedMsg(
                message="已停止",
                output_dir=str(self._output_dir),
                files=results,
                review=self._review_summary(),
                terms=self._finish_terms(),
                full_review=self._full_review_summary(),
            )
        )

    def _file_result(self, item: Any, *, status: str, success: bool, **extra: Any) -> dict[str, Any]:
        path = Path(item.path)
        return {
            "name": path.name,
            "file_id": file_progress_id(path),
            "output_path": "",
            "success": success,
            "status": status,
            "review_count": 0,
            **extra,
        }

    def _relative(self, path: Path) -> Path:
        # 根外同名的文件各放进来源文件夹名的子文件夹，不互相覆盖（#288）。
        if self._layout is None:
            self._layout = SourceLayout([item.path for item in self._files], self._source_root)
        return self._layout.relative(path)

    def _output_path(self, path: Path) -> Path:
        """译文的路径：``{原名}_{语言}[_双语].ext``；同名文件已存在（或本任务已选过）时依次加 ``_2``、``_3``。

        放回源文件夹（v43 起的默认）时，输出就和源文件、上次的译文以及用户自己的文件放在一起：
        再翻一次或碰巧同名，都另起一个名字，绝不覆盖已有文件，源文件更不会被写到。
        """
        relative = self._relative(path)
        directory = self._output_dir / relative.parent
        label = get_target_lang_display(self._target_lang) or self._target_lang
        translation_only = self._mode == MODE_TRANSLATION_ONLY
        source = Path(path)
        reserved = self._reserved_outputs
        candidate_stem = source.stem
        index = 2
        while True:
            candidate = directory / bilingual_output_name(
                candidate_stem + source.suffix, label, translation_only=translation_only
            )
            if candidate not in reserved and not candidate.exists() and candidate != source:
                break
            candidate_stem = f"{source.stem}_{index}"
            index += 1
        reserved.add(candidate)
        return candidate

    # ── 一个文件 ─────────────────────────────────────────────────────────

    def _process_file(self, index: int, item: Any) -> dict[str, Any]:
        """统一翻译核心（``core.translation_core``）跑一个文件；这里只把结果交回任务。"""
        from core.translation_core.hooks import DedupScope
        from core.translation_core.pipeline import CoreFlow, Failure, Stopped

        path = Path(item.path)
        if self._core is None:
            # 一个任务里同一句只翻一次。
            scope = DedupScope.TASK
            self._core = CoreFlow(
                _RunnerShell(self),
                dedup_scope=scope,
                resume_writer=self._resume_writer,
                resume_replay=self._resume_replay,
            )
        try:
            outcome = self._core.process_file(index, item, self._output_path(path))
        except Failure as failure:
            return self._failed(item, failure.cause, fallback=failure.fallback)
        except Stopped:
            self._file_progress.emit(path, "stopped", "not_started", force=True)
            return self._file_result(item, status="stopped", success=False)
        job, ledger, review_count = outcome.job, outcome.ledger, outcome.review_count
        return self._file_done(index, item, job.output, job.units, job.written, ledger, review_count)

    def _file_done(
        self,
        index: int,
        item: Any,
        output: OutputFile,
        units: list[TextUnit],
        written: list[TranslatedUnit],
        ledger: UnitLedger,
        review_count: int,
    ) -> dict[str, Any]:
        path = Path(item.path)
        name = path.name
        unfinished_count = sum(1 for record in ledger.records() if record.skip_reason == "stopped")
        result = self._file_result(
            item,
            status="needs_review" if review_count else "completed",
            success=True,
            output_path=str(output.path),
            review_count=review_count,
            unit_count=len(units),
            translated_count=sum(1 for unit in written if unit.status == STATUS_TRANSLATED),
            memory_count=sum(1 for unit in written if unit.status == STATUS_MEMORY),
            unfinished_text_count=unfinished_count,
            ledger=ledger.counts(),
        )
        self._file_progress.emit(path, "generated", "done", result=result)
        self._progress(index, 1.0, _STAGE_WRITE, "已写出")
        if review_count:
            self._log("WARN", f"{name}：已写出，{review_count} 段需复核")
        elif unfinished_count:
            self._log("WARN", f"{name}：已写出已翻译的部分，{unfinished_count} 段停止时尚未翻译，保留原文")
        else:
            self._log("OK", f"{name}：已写出")
        return result

    def _translation_metadata(self, path: Path) -> dict[str, Any]:
        return build_translation_metadata(
            surface=self._surface_key,
            source_path=path,
            target_lang=self._target_lang,
            source_lang=self._source_lang,
            parameters=self._translation_parameters,
            output_mode=self._output_mode,
            fallback_used=self._fallback_used,
        )

    def _forget_review(self, path: Path) -> None:
        relative = str(self._relative(path))
        self._full_review_reports.pop(relative, None)
        self._review = [entry for entry in self._review if entry.file != relative]
        self._review_accepted = [entry for entry in self._review_accepted if entry.file != relative]

    def _failed(self, item: Any, exc: BaseException, *, fallback: str) -> dict[str, Any]:
        path = Path(item.path)
        # 适配器的原始报错（可能是英文、带路径）只进日志文件；界面上是一句人话。
        logger.warning(f"[{self._label or '扩展'}] {path.name}：{exc!r}")
        message = user_facing_reason(exc, fallback=fallback)
        self._log("ERROR", f"{path.name}：{message}")
        result = self._file_result(item, status="failed", success=False, error=message)
        self._file_progress.emit(path, "failed", "done", result=result, force=True)
        return result

    # ── 全文审校改动 ─────────────────────────────────────────────────────

    def _full_review_summary(self) -> dict[str, Any]:
        """各文件的审校改动并成任务详情里的一节（和 Excel、Word 同一个样子，``ui/src/views/tasks-full-review.ts``）。

        一个任务里有几个文件时，位置前面写上文件名。一处都没审（全被小测验没跑完挡住）时才说「这次没做」。
        """
        reports = self._full_review_reports
        if not reports:
            return {}
        several = len(reports) > 1
        changes = [
            {**change, "location": " · ".join(part for part in (name if several else "", change.get("location") or "") if part)}
            for name, report in reports.items()
            for change in report.get("changes") or ()
        ]
        windows = sum(int(report.get("windows") or 0) for report in reports.values())
        reasons = {str(report.get("skipped_reason") or "") for report in reports.values()}
        return {
            "changes": changes,
            "windows": windows,
            "failed_windows": sum(int(report.get("failed_windows") or 0) for report in reports.values()),
            "rejected": sum(int(report.get("rejected") or 0) for report in reports.values()),
            "skipped_reason": "quiz_unfinished" if not windows and "quiz_unfinished" in reasons else "",
            "too_many_changes": any(report.get("too_many_changes") for report in reports.values()),
        }

    # ── 需复核清单 ───────────────────────────────────────────────────────

    def _review_position(self, entry: _ReviewEntry) -> dict[str, object]:
        """复核表「位置」：PPT 写「第 5 张幻灯片」+ 标题（core/slide_review_positions.py），只是显示。"""
        # 出错收尾时也会走到这里（_run 的 except 里算复核清单），这里绝不能再抛。
        try:
            if not hasattr(self, "_slide_titles"):
                self._slide_titles = SlideTitles()
                self._source_by_relative = {str(self._relative(item.path)): item.path for item in self._files}
            position = self._slide_titles.position(self._source_by_relative.get(entry.file), entry.unit)
        except Exception as exc:  # noqa: BLE001 - 位置只是显示
            logger.debug(f"[复核位置] PPT 位置补充失败：{exc!r}")
            return {}
        return {"position": position} if position else {}

    def _review_summary(self) -> dict[str, object]:
        accepted = [
            {
                "file": entry.file,
                **self._review_position(entry),
                "location": entry.unit,
                "excerpt": entry.source,
                "issue": REVIEW_ACCEPTED_TYPE,
                "action": entry.reason or "经复查意思一致，已采用译文",
                "severity": "resolved",
            }
            for entry in self._review_accepted[:REVIEW_ITEMS_IN_RESULT]
        ]
        if not self._review:
            summary_empty: dict[str, object] = {"total_count": 0}
            if accepted:
                summary_empty["items"] = accepted
                summary_empty["review_accepted_count"] = len(self._review_accepted)
            return summary_empty
        path = self._write_review_list()
        summary: dict[str, object] = {
            "total_count": len(self._review),
            # 任务中心「结果定位」表读这些键（ui/src/views/tasks.ts toReviewRow）；
            # 全部条目都在清单文件里，这里只带前一部分，任务记录不至于过大。
            "items": [
                {
                    "file": entry.file,
                    **self._review_position(entry),
                    "location": entry.unit,
                    "excerpt": entry.source,
                    "issue": entry.reason,
                    "action": "已保留原文" if entry.kept_source else "已保留译文",
                    "severity": "warning",
                }
                for entry in self._review[:REVIEW_ITEMS_IN_RESULT]
            ]
            + accepted,
        }
        if accepted:
            summary["review_accepted_count"] = len(self._review_accepted)
        if path is not None:
            # report_path 是任务记录脱敏时保留的产物路径键（api/task_manager.py）。
            summary["report_path"] = str(path)
        return summary

    def _write_review_list(self) -> Path | None:
        def cell(value: str) -> str:
            return " ".join(str(value).split())

        lines = [
            "需复核清单",
            f"{self._label or '翻译任务'} · 生成时间 {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            f"共 {len(self._review)} 处需复核。各列以制表符分隔：文件、单元、原文、原因。",
            "",
            "文件\t单元\t原文\t原因",
        ]
        lines.extend(
            "\t".join((cell(entry.file), cell(entry.unit), cell(entry.source), cell(entry.reason)))
            for entry in self._review
        )
        path = self._output_dir / REVIEW_LIST_NAME
        try:
            self._output_dir.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        except OSError as exc:
            self._log("WARN", f"无法写出需复核清单：{exc}")
            return None
        self._queue.put(LogMsg(level="INFO", message=f"需复核的 {len(self._review)} 处已列入「{REVIEW_LIST_NAME}」"))
        return path


class _CachedAdapterHost:
    """Thin AdapterHost proxy caching ``extract()`` under ``adapter.parse_facts`` (Tier A).

    - Skips ``pptx`` (already cached in ``core/pptx_text.py`` with ``slide_titles``).
    - Skips post-write readback calls (``_read_back=True``).
    - Skips synthetic/in-memory test hosts without an ``adapter.py`` file on disk.
    - Respects ``TRANSLATOR_PARSE_CACHE=0`` and password-protected files.
    """

    def __init__(self, host: AdapterHost) -> None:
        self._host = host
        self.manifest = host.manifest

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)

    def scan(self, path: Path, options: Mapping[str, Any] | None = None) -> Any:
        return self._host.scan(path, options)

    def extract(self, path: Path, options: Mapping[str, Any] | None = None) -> list[TextUnit]:
        from core.office_parse_cache import get_or_build_adapter_extract_facts
        from core.parse_cache import parse_cache_enabled

        if not parse_cache_enabled():
            return self._host.extract(path, options)
        if options and options.get("_read_back"):
            return self._host.extract(path, options)
        manifest = self._host.manifest
        if getattr(manifest, "id", "") == "pptx":
            return self._host.extract(path, options)
        if not getattr(manifest, "cacheable", True):
            return self._host.extract(path, options)
        directory = getattr(self._host, "directory", None)
        adapter_py = Path(directory) / "adapter.py" if directory is not None else None
        if adapter_py is None or not adapter_py.is_file():
            return self._host.extract(path, options)
        if not Path(path).is_file():
            return self._host.extract(path, options)

        raw_units = get_or_build_adapter_extract_facts(
            path,
            manifest_id=str(manifest.id),
            manifest_version=str(manifest.version),
            adapter_dir=adapter_py.parent,
            options=options,
            builder=lambda: [unit.to_dict() for unit in self._host.extract(path, options)],
        )
        return [TextUnit.from_dict(item) for item in raw_units]

    def write(
        self,
        path: Path,
        units: list[TranslatedUnit],
        mode: str,
        out_path: Path,
        options: Mapping[str, Any],
    ) -> OutputFile:
        return self._host.write(path, units, mode, out_path, options)


class _RunnerShell:
    """统一核心眼里的执行器（``core.translation_core.job.TaskShell``）：任务级的设置、日志、进度、清单。"""

    def __init__(self, runner: AdapterTaskRunner) -> None:
        self._runner = runner
        self.service = runner._service
        from core.parse_cache import parse_cache_enabled

        # 缓存关闭时原样用 host，和 main 一样。
        self.host = _CachedAdapterHost(runner._host) if parse_cache_enabled() else runner._host
        self.target_lang = runner._target_lang
        self.source_lang = runner._source_lang
        self.mode = runner._mode
        self.options = runner._options
        self.stop_event = runner._stop_event
        self.label = runner._label
        self.languages = runner._languages

    @property
    def term_memory(self) -> Any:
        return self._runner._term_memory

    def log(self, level: str, message: str) -> None:
        self._runner._log(level, message)

    def progress(self, index: int, fraction: float, stage: str, activity: str) -> None:
        self._runner._progress(index, fraction, stage, activity)

    def file_progress(self, path: Path, status: str, phase: str, **extra: Any) -> None:
        self._runner._file_progress.emit(path, status, phase, **extra)

    def wait_if_paused(self) -> None:
        self._runner._wait_if_paused()

    def add_api_calls(self, count: int) -> None:
        with self._runner._api_calls_lock:
            self._runner._api_calls += count

    def count_request(self, event: Any) -> None:
        self._runner._count_requests(event)

    def add_tm_hits(self, count: int) -> None:
        self._runner._tm_hits += count

    def add_review(self, path: Path, where: str, source: str, reason: str, *, kept_source: bool) -> None:
        runner = self._runner
        runner._review.append(_ReviewEntry(str(runner._relative(path)), where, source, reason, kept_source=kept_source))

    def add_review_accepted(self, path: Path, where: str, source: str, reason: str) -> None:
        runner = self._runner
        runner._review_accepted.append(
            _ReviewEntry(str(runner._relative(path)), where, source, reason, kept_source=False)
        )

    def forget_review(self, path: Path) -> None:
        self._runner._forget_review(path)

    def add_full_review(self, path: Path, report: dict[str, Any]) -> None:
        runner = self._runner
        runner._full_review_reports[str(runner._relative(path))] = report

    def translation_metadata(self, path: Path) -> dict[str, Any]:
        return self._runner._translation_metadata(path)


__all__ = [
    "REASON_KEY_INFO",
    "REASON_PROTECTED",
    "REASON_RESIDUAL",
    "REASON_TERM",
    "REASON_UNTRANSLATED",
    "REVIEW_LIST_NAME",
    "AdapterTaskRunner",
    "mask_protected",
    "unmask_protected",
]
