"""Task-manager runner for the optional CAD translation plugin."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Mapping

from loguru import logger

from core.source_layout import SourceLayout
from core.runner_base import BaseTaskRunner
from core.formats.cad.cad_parse_cache import hash_cad_file, resolve_parse_cache
from core.formats.cad.cad_translation import (
    CadPipelineError,
    CadPipelineOptions,
    CadProgress,
    CadStopRequested,
    CadTranslationPipeline,
    read_profile_inputs,
)
from core.formats.cad.cad_review import pipeline_options_snapshot
from core.component_download import replace_file
from core.concurrent_calls import wait_result
from core.file_progress import FileProgressReporter
from core.language_registry import get_target_lang_display
from core.output_name_translation import translate_names, output_stem_from_translation
from core.task_runner import (
    DoneMsg,
    ErrorMsg,
    LogMsg,
    ProgressMsg,
    StatusMsg,
    StoppedMsg,
    user_facing_reason,
)
from core.process_artifacts import ProcessArtifacts, find_process_dirs
from core.output_guard import wrote
from core.output_metadata import build_translation_metadata, read_translation_metadata, write_translation_metadata
from core.translation_core import resume_ledger
from core.translation_core.drawing_flow import attach_resume_ledger


# 每个图纸内部的 5 步，归到所有翻译页面共用的阶段名（读取文件 / 翻译 / 生成文件）
# 下面：进度卡上的阶段名和 Excel / Word / PDF 一致，具体在做哪一步写在后半句里。
_PHASES = {
    "scan": ("读取文件", "正在读取图纸"),
    "match": ("翻译", "正在查找记忆库和术语表中的译文"),
    "translate": ("翻译", "正在翻译图纸文字"),
    "write": ("生成文件", "正在将译文写入图纸"),
    "verify": ("生成文件", "正在校验结果"),
}

# 暂停真正生效时发出的状态行。api/task_manager.py 靠这个前缀确认「已暂停」，
# 改措辞时两边一起改（那边直接 import 这个常量）。
# 两处生效点：两张图纸之间，以及一张图纸翻译途中的两批请求之间（只有一张图纸时，
# 以前要等整张图翻完才停，等于点了没用）。
CAD_PAUSED_STATUS = "已暂停：当前文件已翻译完成，可继续翻译或停止任务。"
CAD_PAUSED_IN_FILE_STATUS = "已暂停：不再发出新的翻译请求，可以继续翻译或停止任务。"
CAD_PAUSED_STATUS_PREFIX = "已暂停"

# 摘要里给人看的状态；manifest / report 里仍存内部状态码。
_CAD_STATUS_LABELS = {
    "done": "已完成",
    "completed_with_issues": "已完成，部分内容需复核",
    "stopped": "已停止",
    "error": "未能完成",
    "succeeded": "已完成",
    "needs_review": "需复核",
    "failed": "失败",
}

# 问题清单里不用用户处理的两档：已自动处理的、只是说明的。
_NOT_PENDING = {"resolved", "info"}

# 单个图纸失败时给用户看的兜底句；原始异常写进日志文件。
_CAD_FILE_FAILURE_FALLBACK = "出现意外问题，此图纸未能翻译。"


def _unresolved_problem(reason: Any) -> str:
    """需复核清单里「没译出来」那一条的说明：原因本身就是「未获得译文」时不再前缀「未能翻译」。"""
    reason = str(reason or "").strip()
    if not reason or reason == "未获得译文":
        return "未获得译文，图纸中保留原文"
    return f"未能翻译：{reason}"


def _unresolved_issues(source: Path, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"file": source.name, **entry, "severity": "needs_review", "problem": _unresolved_problem(entry.get("reason"))}
        for entry in entries
    ]


def _cad_failure_message(exc: BaseException, *, fallback: str = _CAD_FILE_FAILURE_FALLBACK) -> str:
    """把 CAD 失败换成一句人话：管线自己的中文报错原样用，其它异常走 humanize。"""
    if isinstance(exc, CadPipelineError) and str(exc).strip():
        return str(exc).strip()
    return user_facing_reason(exc, fallback=fallback)


# 整批进度条的分母。step_done/step_total 只当比例用（界面和任务中心都只取比值）。
_BATCH_PROGRESS_SCALE = 10000
# 译文对照表里补齐的质量工序（quality_review 的 kind）→ 结果报告里的问题类型。
_QUALITY_REASONS = {
    "key_info": "key_info", "residual": "residual_foreign_text",
    "wrong_language": "wrong_target_language", "number": "number_mismatch",
    "deterministic_qa": "deterministic_qa", "format_code": "deterministic_qa",
}


def _file_progress_weight(path: Path) -> float:
    """One drawing's share of the batch progress bar.

    0.2 + size in MB, where a DXF counts a fifth of its size: an ASCII DXF is
    several times larger than the same drawing as DWG, and reading it takes no
    converter.  The 0.2 floor keeps a tiny drawing from being invisible; the
    size term keeps a 40 MB drawing from getting the same share as a 100 KB one.
    """
    try:
        size_mb = path.stat().st_size / (1024 * 1024)
    except OSError:
        size_mb = 0.0
    if path.suffix.lower() == ".dxf":
        size_mb /= 5
    return 0.2 + size_mb


def _target_filename_label(target_lang: str) -> str:
    """Return a stable, filesystem-safe target-language suffix."""
    label = get_target_lang_display(str(target_lang or "").strip()) or str(target_lang or "").strip()
    safe = "".join(char for char in label if char.isalnum() or char in {"_", "-", "."})
    return safe or "中文"


def _output_candidates(base: Path, used: set[Path]) -> Iterator[Path]:
    candidate = base
    index = 2
    while True:
        if candidate not in used and not candidate.exists():
            used.add(candidate)
            yield candidate
        candidate = base.with_name(f"{base.stem}_{index}{base.suffix}")
        index += 1


def _publish_new(staged: Path, target: Path) -> None:
    # Windows rename refuses existing targets. POSIX rename would replace them.
    if os.name == "nt":
        staged.rename(target)
        return
    try:
        os.link(staged, target)
        return
    except OSError as exc:
        if exc.errno not in {errno.ENOTSUP, errno.EPERM, errno.ENOSYS}:
            raise
        logger.debug("CAD 交付目录不支持硬链接，改用独占创建：{}", exc)
    # Some removable volumes and network mounts do not support hard links.
    with staged.open("rb") as src:
        dst = target.open("xb")
        created = os.fstat(dst.fileno())
        try:
            with dst:
                shutil.copyfileobj(src, dst)
        except OSError:
            # Only remove our partial copy if it is still at this path.
            if target.exists() and os.path.samestat(created, target.lstat()):
                target.unlink(missing_ok=True)
            raise


def _publish_drawing(
    source: Path, output: Path, alternatives: Iterator[Path] | None = None,
    *, previous_output: Path | None = None,
) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".publish", delete=False) as temp:
        staged = Path(temp.name)
    try:
        shutil.copy2(source, staged)
        if previous_output == output:
            replace_file(staged, output)
            return output
        if alternatives is None:
            alternatives = _output_candidates(output, {output})
        while True:
            try:
                _publish_new(staged, output)
                return output
            except FileExistsError:
                logger.debug("CAD 交付时文件已存在，继续编号：{}", output)
                output = next(alternatives)
    finally:
        staged.unlink(missing_ok=True)


def _update_output_links(output: Path, reports: list[Path], summary: Path | None) -> None:
    # Diagnostics stay private, including when copied from a previous run.
    for path in reports:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                payload["output"] = str(output)
                if summary:
                    payload["summary"] = str(summary)
                path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("CAD 报告输出路径更新失败：{}", exc)
    if summary:
        try:
            text = summary.read_text(encoding="utf-8")
            updated = re.sub(r"(?m)^- 输出：`.*`$", lambda _: f"- 输出：`{output.name}`", text, count=1)
            if updated != text:
                summary.write_text(updated, encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            logger.debug("CAD 摘要输出路径更新失败：{}", exc)


class CadTaskRunner(BaseTaskRunner):
    """Run one or more CAD files while exposing the shared runner protocol."""

    _thread_name = "cad-translation"
    # CAD calls the translation engine through a closure the task manager
    # builds, which already carries the task's connection keys.
    _uses_key_overrides = False

    def __init__(
        self,
        files: list[Any],
        *,
        source_root: Path,
        output_dir: Path,
        converter: Any = None,
        memory_lookup: Any = None,
        term_memory: Any = None,
        translator: Any = None,
        language_translator: Any = None,
        profile_requester: Any = None,
        profile_concurrency: int = 1,
        filename_translator: Any = None,
        translate_output_filename: bool = False,
        glossary: Mapping[str, str] | None = None,
        options: CadPipelineOptions | None = None,
        resume_output_dir: Path | None = None,
        translation_identity: Mapping[str, Any] | None = None,
        dxf_cache: Any = None,
        quality_steps: Any = None,
    ) -> None:
        self._files = files
        # 补齐的质量工序（残留补译、整句存记忆库），见 core.aligned_quality_steps。
        self._quality_steps = quality_steps
        self._dxf_cache = dxf_cache
        self._source_root = Path(source_root)
        # ``output_dir`` is already the unique task root selected by the
        # shared output-directory builder.  Keep the deliverable files at
        # that root, like Excel/Word/PDF; private CAD evidence is hidden
        # below it and never becomes a second visible output hierarchy.
        requested_output_dir = Path(output_dir)
        self._resume_output_dir = Path(resume_output_dir).expanduser() if resume_output_dir else None
        # 「直接放回源文件夹」时输出目录就是源文件夹，续译自然又落回同一处；这不是旧调用方
        # 复用旧输出目录，不另建 *_resume_* 文件夹（同名译文由 _2 编号避开，不会覆盖）。
        same_as_source = requested_output_dir.expanduser().resolve() == self._source_root.expanduser().resolve()
        if (
            self._resume_output_dir
            and not same_as_source
            and requested_output_dir.expanduser().resolve() == self._resume_output_dir.resolve()
        ):
            # Keep the direct runner API safe for callers that reuse the old
            # output path.  The task manager normally passes a fresh shared
            # output root already, so this branch is legacy compatibility.
            base = requested_output_dir.parent / f"{requested_output_dir.name}_resume_{time.strftime('%Y%m%d_%H%M%S')}"
            candidate = base
            suffix = 2
            while candidate.exists():
                candidate = requested_output_dir.parent / f"{base.name}_{suffix}"
                suffix += 1
            self._output_dir = candidate
        else:
            self._output_dir = requested_output_dir
        self._run_id = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        self._process_artifacts = ProcessArtifacts.create("cad", self._output_dir, self._run_id)
        self._run_dir = self._process_artifacts.work_dir
        self._translated_dir = self._output_dir
        self._review_dir = self._run_dir / ".cad-review"
        self._publication_dir = self._output_dir
        self._converter = converter
        self._memory_lookup = memory_lookup
        # 记忆库（core.term_session.DocumentTermMemory）：每张图纸一个会话，收尾合并成
        # 任务详情里的「记忆库」一节。
        self._term_memory = term_memory
        self._translator = translator
        self._language_translator = language_translator
        self._profile_requester = profile_requester
        self._profile_concurrency = max(1, int(profile_concurrency or 1))
        self._filename_translator = filename_translator
        self._translate_output_filename = bool(translate_output_filename)
        self._glossary = dict(glossary or {})
        if options is not None:
            self._options = options
        else:
            from settings import load_settings

            try:
                cad_out = load_settings().cad_output
                self._options = CadPipelineOptions(
                    display_mode=cad_out.display_mode,
                    layered_default=cad_out.layered_default,
                    layered_lock_others=cad_out.layered_lock_others,
                    notes_layout_mode=cad_out.notes_layout_mode,
                    bilingual_v3=True,
                )
            except Exception as exc:
                logger.debug("加载 CAD 默认输出设置失败，回落 V3 默认配置：%s", exc)
                self._options = CadPipelineOptions(display_mode="source_first", notes_layout_mode="auto", bilingual_v3=True)
        self._translation_identity = dict(translation_identity or {})
        self._checkpoint_path = self._run_dir / ".cad-checkpoint.json"
        self._last_stage: str | None = None
        self._queue: queue.Queue[Any] = queue.Queue()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._file_progress = FileProgressReporter(self._queue, files, self._source_root)
        self._file_progress.emit_many("waiting", "extract")
        # 每个文件在整批进度里占的份额（见 _file_progress_weight）和它之前所有文件的
        # 份额之和；_batch_shown 是已经报出去的最大值，进度只进不退。
        weights = [_file_progress_weight(Path(item.path)) for item in files]
        total_weight = sum(weights) or 1.0
        offsets: list[float] = []
        running = 0.0
        for weight in weights:
            offsets.append(running)
            running += weight
        self._file_weights = [weight / total_weight for weight in weights]
        self._file_offsets = [offset / total_weight for offset in offsets]
        self._batch_shown = 0
        self._last_label = ""

    def _file_identity(self, source: Path) -> dict[str, str]:
        """Name + file_id that the workspace uses to match a result to its scan row.

        ``source_path`` is blanked by the API privacy filter, so without these the
        file list cannot show which drawing produced what.
        """
        return {"name": source.name, "file_id": self._file_progress.file_id(source)}

    def _before_start(self) -> None:
        self._pause_event.clear()

    def stop(self) -> None:
        super().stop()
        self._pause_event.clear()

    def pause(self) -> None:
        self._pause_event.set()

    def resume(self) -> None:
        self._pause_event.clear()

    def end_paused(self) -> None:
        self.stop()

    def _wait_while_paused(self, status: str) -> None:
        """Block the runner thread while paused; return on resume or stop."""
        # 「已暂停」每次停下都要说一句：界面收到它才从「正在暂停」变成「已暂停」、才能点继续。
        # 这个标记只属于这一次等待；放在对象上由 resume() 清掉的话，「继续」恰好落在
        # 说出这句和记下「已说过」之间，下一次暂停就再也不说，任务卡在「正在暂停」。
        announced = False
        while self._pause_event.is_set() and not self._stop_event.is_set():
            if not announced:
                self._queue.put(StatusMsg(phase_desc=status))
                announced = True
            time.sleep(0.1)

    def _progress(self, progress: CadProgress, *, file_path: Path | None = None) -> None:
        stage_name, activity = _PHASES.get(progress.stage, ("翻译", ""))
        # 一批里每个文件都会把 5 个阶段从头走一遍。如果照 Excel/Word 的做法上报
        # 「阶段 i/5 + 阶段内进度」，界面按阶段折算出的总进度会在第二个文件回到
        # 「读取与扫描」时倒退一大截。CAD 这里直接上报整批的总进度：
        # step_done/step_total = 已完成文件 + 当前文件内的加权进度（CadProgress.percent
        # 已按各格式的阶段权重折算好，见 cad_stage_weights），phase_index=0 表示「没有
        # 跨文件的阶段划分」，界面就直接用这个比例画进度条。phase_name 写成「阶段名 ·
        # 具体一步：第 i / N 个文件」，界面取「 · 」前面的部分当阶段名，后半句当进度卡标题。
        # 文件之间不再平分：每个文件按大小占一份（_file_progress_weight），大图纸不会和
        # 小图纸各占一样多。
        file_count = max(1, len(self._files))
        index = next((i for i, item in enumerate(self._files) if file_path is not None and Path(item.path) == Path(file_path)), 0)
        local_percent = max(0.0, min(100.0, float(progress.percent)))
        detail = f"{activity}：第 {index + 1} / {file_count} 个文件" if file_count > 1 else activity
        label = f"{stage_name} · {detail}" if detail else stage_name
        self._last_stage = progress.stage
        self._put_batch_progress(index, local_percent / 100.0, label)
        # 具体说明（「发现 N 个可翻译文字实体」等）进运行日志，不再用状态消息覆盖进度卡标题——
        # 以前标题会在「AI 翻译」和「状态：[阶段 3/5] 翻译完成」之间来回跳。
        if progress.message:
            prefix = f"{Path(file_path).name}：" if file_path is not None else ""
            self._log(progress.level or "INFO", f"{prefix}{progress.message}")
        if file_path is not None:
            # 文件状态用全页共享的 "active"（见 ui/src/file-progress.ts），以前写成
            # "running"，界面认不出来，状态芯片上直接显示 undefined。
            self._file_progress.emit(
                file_path,
                "active",
                progress.stage,
                completed=max(0, int(progress.done)),
                total=max(1, int(progress.total)),
            )

    def _put_batch_progress(self, index: int, fraction: float, label: str | None = None) -> None:
        """Report the whole batch's progress: files before ``index`` plus ``fraction`` of it."""
        if self._file_weights:
            index = max(0, min(index, len(self._file_weights) - 1))
            share = self._file_offsets[index] + self._file_weights[index] * max(0.0, min(1.0, fraction))
        else:
            share = 1.0
        done = min(_BATCH_PROGRESS_SCALE, int(round(share * _BATCH_PROGRESS_SCALE)))
        # 只进不退：失败或沿用上次结果的文件之后，下一个文件从自己的起点开始报。
        done = max(done, self._batch_shown)
        self._batch_shown = done
        if label is not None:
            self._last_label = label
        self._queue.put(
            ProgressMsg(
                phase_index=0,
                phase_total=0,
                phase_name=self._last_label,
                step_done=done,
                step_total=_BATCH_PROGRESS_SCALE,
            )
        )

    def _log(self, level: str, message: str) -> None:
        self._queue.put(LogMsg(level=level, message=message))

    def _source_hash(self, source: Path) -> str:
        return hash_cad_file(
            source,
            parse_cache_instance=resolve_parse_cache(self._dxf_cache) if self._dxf_cache is not None else None,
        )

    def _options_fingerprint(self) -> str:
        payload = {
            "options": {key: value for key, value in vars(self._options).items()},
            "glossary": self._glossary,
            "translation_identity": self._translation_identity,
            "translate_output_filename": self._translate_output_filename,
        }
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    def _load_checkpoint(self) -> dict[str, Any]:
        """上次翻完的图纸：路径 → 记录。同一个文件夹里先后翻过几批时，每张取记着它的最近一份；
        那份的设置和这次不同，这张就不沿用；成品的位置后来给了别的图纸，也不沿用。"""
        if not self._resume_output_dir:
            return {}
        # New runs keep checkpoints in the shared process store.  Search only
        # runs associated with this output root; the root-level legacy files
        # remain readable for pre-process-store jobs.
        candidates: list[Path] = []
        try:
            candidates.extend(path / ".cad-checkpoint.json" for path in find_process_dirs(self._resume_output_dir, kind="cad"))
        except (OSError, TypeError, ValueError):
            pass
        candidates.extend([
            self._resume_output_dir / ".cad-checkpoint.json",
            self._resume_output_dir.parent / ".cad-checkpoint.json",
        ])
        try:
            candidates.extend(self._resume_output_dir.rglob(".cad-checkpoint.json"))
        except OSError:
            pass
        options = self._options_fingerprint()
        wanted = {str(Path(item.path).resolve()) for item in self._files}
        found: dict[str, Any] = {}
        owners: dict[str, str] = {}  # 成品路径 → 最近写它的那张图纸
        for path in candidates:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            files = value.get("files") if isinstance(value, dict) else None
            if not isinstance(files, dict):
                continue
            for name, entry in files.items():
                if isinstance(entry, dict) and entry.get("output_path"):
                    owners.setdefault(os.path.normcase(str(entry["output_path"])), name)
            current = value.get("options_fingerprint") == options
            for name in wanted & files.keys():
                found[name] = files[name] if current else None
            wanted -= files.keys()
            if not wanted:
                break
        return {
            name: entry for name, entry in found.items()
            if isinstance(entry, dict) and self._still_its_output(name, str(entry.get("output_path") or ""), owners)
        }

    @staticmethod
    def _still_its_output(name: str, output: str, owners: Mapping[str, str]) -> bool:
        if not output or owners.get(os.path.normcase(output), name) != name:
            return False
        # 写它的那次记录可能已清理，再看成品自己的标记；没有标记的旧成品照旧沿用。
        recorded = str((read_translation_metadata(output) or {}).get("source_path") or "")
        return not recorded or str(Path(recorded).resolve()) == name

    def _publish_result(
        self, result: Any, output: Path, alternatives: Iterator[Path] | None = None,
        *, previous_output: Path | None = None,
    ) -> Any:
        """Publish only the final drawing, keeping diagnostics in the process store."""
        work_output = Path(result.output)
        evidence_dir = work_output.parent / f"{work_output.stem}.cad-work"
        # A drawing that passed verification has no evidence folder left (the
        # pipeline removes its DXF copies and the then-empty folder).
        result.work_evidence_dir = evidence_dir if evidence_dir.is_dir() else None
        result.output = _publish_drawing(work_output, output, alternatives, previous_output=previous_output)
        wrote(result.output, work_output)
        _update_output_links(result.output, [Path(result.manifest), Path(result.report)], getattr(result, "summary", None))
        return result

    def _write_checkpoint(self, entries: Mapping[str, Any]) -> None:
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"schema_version": 1, "options_fingerprint": self._options_fingerprint(), "files": entries}, ensure_ascii=False, indent=2)
        self._checkpoint_path.write_text(payload, encoding="utf-8")
        # Legacy root-level checkpoints are read for compatibility, but new
        # runs never place private state in the user-visible output folder.

    def _write_batch_artifacts(self, *, status: str, files: list[dict[str, Any]], issues: list[dict[str, Any]]) -> dict[str, str]:
        """Publish stable batch-level manifest/report/summary entry points."""
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._run_dir.mkdir(parents=True, exist_ok=True)
        self._review_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 2,
            "status": status,
            "run_id": self._run_id,
            # 译文对照表「重新写回」按这份设置写，和第一次翻译的写法一致（见 core.cad_review）。
            "pipeline_options": pipeline_options_snapshot(self._options),
            "output_dir": str(self._output_dir),
            "translated_dir": str(self._translated_dir),
            "publication_dir": str(self._publication_dir),
            "review_dir": str(self._review_dir),
            "checkpoint_path": str(self._checkpoint_path),
            "files": files,
            "issues": issues,
        }
        manifest_path = self._run_dir / "manifest.json"
        report_path = self._run_dir / "report.json"
        summary_path = self._run_dir / "summary.md"
        manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        report_path.write_text(json.dumps({**payload, "report": str(report_path), "manifest": str(manifest_path)}, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = ["# CAD 翻译摘要", "", f"- 状态：{_CAD_STATUS_LABELS.get(status, status)}", f"- 结果目录：`{self._output_dir}`", f"- 已生成：{len([item for item in files if item.get('status') in {'succeeded', 'needs_review'}])} 个文件", f"- 需复核：{sum(1 for item in issues if item.get('severity') not in _NOT_PENDING)} 项", "", "| 文件 | 状态 | 输出 |", "|---|---|---|"]
        for item in files:
            lines.append(f"| {Path(str(item.get('source_path') or item.get('output_path') or 'CAD')).name} | {_CAD_STATUS_LABELS.get(str(item.get('status', '')), item.get('status', ''))} | {item.get('output_path', '')} |")
        summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"output_dir": str(self._output_dir), "translated_dir": str(self._translated_dir), "review_dir": str(self._review_dir), "manifest_path": str(manifest_path), "report_path": str(report_path), "summary_path": str(summary_path), "checkpoint_path": str(self._checkpoint_path)}

    def _run(self) -> None:
        started = time.monotonic()
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._translated_dir.mkdir(parents=True, exist_ok=True)
        self._review_dir.mkdir(parents=True, exist_ok=True)
        results: list[dict[str, Any]] = []
        issues: list[dict[str, Any]] = []
        translated_count = 0
        kept_count = 0
        memory_hits = 0
        batch_finals: dict[tuple[str, str], tuple[str, str] | None] = {}  # 本批前几张图纸已定稿的长句
        api_calls = 0
        failed_files = False
        used_outputs: set[Path] = set()
        previous_files = self._load_checkpoint()
        # 句/批级断点续译账本（resume_ledger）：单张万字大图翻译中途断网/停止/崩溃后，
        # 下次续译直接复用已落盘的句段与已付费回答，不再重复调用 API。
        resume_writer, resume_replay = resume_ledger.open_for_task(
            self._run_dir,
            kind="cad",
            surface="cad",
            target_lang=self._options.target_lang,
            files=self._files,
            resume_output_dir=self._resume_output_dir,
            log=self._log,
        )
        checkpoint_files: dict[str, Any] = {}
        target_label = _target_filename_label(self._options.target_lang)
        filename_translations: dict[str, str] = {}
        if self._translate_output_filename and self._filename_translator is not None:
            stems = list(dict.fromkeys(Path(item.path).stem for item in self._files))
            try:
                filename_translations = translate_names(
                    self._filename_translator,
                    stems,
                    self._options.target_lang,
                    self._options.source_lang,
                    kind="图纸文件名",
                )
            except Exception as exc:
                # A filename provider outage must not strand an active
                # process run; preserve source stems and continue the CAD
                # translation itself.
                logger.warning(f"[CAD] 输出文件名翻译失败：{exc!r}")
                self._log(
                    "WARN",
                    "图纸文件名未能翻译，已保留原文件名："
                    + user_facing_reason(exc, fallback="模型未返回可用的译名。"),
                )
        # 「自动识别场景」：后面几张图纸的图纸说明提前同时请求，翻到哪张时直接取用，
        # 不用每张图纸都先停下来等一次通读。接着上次继续的批次不提前请求：沿用
        # 上次结果的图纸用不着说明，提前请求就白花了。
        prefetch = (
            _ProfilePrefetch(
                self._profile_requester,
                [Path(item.path) for item in self._files[1:]],
                options=self._options,
                dxf_cache=self._dxf_cache,
                max_workers=self._profile_concurrency,
                stop_requested=self._stop_event.is_set,
                paused=self._pause_event.is_set,
            )
            if self._profile_requester is not None and len(self._files) > 1 and not previous_files
            else None
        )
        try:
            self._log("INFO", f"本次共翻译 {len(self._files)} 个图纸文件")
            source_layout = SourceLayout([Path(item.path) for item in self._files], self._source_root)
            for file_index, item in enumerate(self._files):
                self._wait_while_paused(CAD_PAUSED_STATUS)
                source = Path(item.path)
                if self._stop_event.is_set():
                    self._file_progress.emit(source, "stopped", "stopped", result={"status": "stopped"})
                    continue
                # 根外同名的图纸各放进来源文件夹名的子文件夹，不互相覆盖（#288）。
                relative = source_layout.relative(source)
                translated_stem = output_stem_from_translation(
                    source.stem, filename_translations.get(source.stem, source.stem)
                )
                # A drawing number is an identity anchor; retain the source name
                # if the model drops any digit sequence while translating it.
                source_numbers = re.findall(r"\d+", source.stem)
                if source_numbers and any(number not in translated_stem for number in source_numbers):
                    translated_stem = source.stem
                base_output = self._publication_dir / relative.parent / f"{translated_stem}_{target_label}{source.suffix.lower()}"
                candidates = _output_candidates(base_output, used_outputs)
                output = next(candidates)
                source_key = str(source.resolve())
                source_hash = self._source_hash(source)
                prior = previous_files.get(source_key)
                if isinstance(prior, dict) and prior.get("source_sha256") == source_hash:
                    prior_output = Path(str(prior.get("output_path") or ""))
                    prior_manifest = Path(str(prior.get("manifest_path") or ""))
                    if prior_output.is_file() and prior_manifest.is_file():
                        output = _publish_drawing(prior_output, output, candidates)
                        write_translation_metadata(
                            output,
                            build_translation_metadata(
                                surface="cad",
                                source_path=source,
                                target_lang=self._options.target_lang,
                                source_lang=self._options.source_lang,
                                parameters={
                                    "pipeline": pipeline_options_snapshot(self._options),
                                    "translation": self._translation_identity,
                                },
                                output_mode=str(self._translation_identity.get("output_mode") or "task_folder"),
                                fallback_used=str(self._translation_identity.get("fallback_used") or ""),
                            ),
                        )
                        copied_paths: dict[str, str] = {}
                        try:
                            output_relative = output.relative_to(self._publication_dir)
                            review_parent = self._review_dir / output_relative.parent
                        except ValueError:
                            review_parent = self._review_dir
                        review_parent.mkdir(parents=True, exist_ok=True)
                        for key in ("manifest_path", "report_path", "summary_path", "work_dxf"):
                            recorded = str(prior.get(key) or "")
                            old = Path(recorded)
                            if recorded and old.is_file():
                                target = review_parent / old.name
                                collision_index = 2
                                while target.exists() and target.resolve() != old.resolve():
                                    target = review_parent / f"{output.stem}.{key}_{collision_index}{old.suffix}"
                                    collision_index += 1
                                if target.resolve() != old.resolve():
                                    shutil.copy2(old, target)
                                copied_paths[key] = str(target)
                        _update_output_links(
                            output,
                            [Path(copied_paths[k]) for k in ("manifest_path", "report_path") if k in copied_paths],
                            Path(copied_paths["summary_path"]) if copied_paths.get("summary_path") else None,
                        )
                        # 空字符串变成 Path("") 就是当前目录：在应用里可能是 /，会把整个磁盘复制过来。
                        recorded_evidence = str(prior.get("work_evidence_dir") or "")
                        old_evidence = Path(recorded_evidence) if recorded_evidence else None
                        if old_evidence is None or not old_evidence.is_dir():
                            old_evidence = prior_output.parent / f"{prior_output.stem}.cad-work"
                        if old_evidence.is_dir():
                            evidence_target = review_parent / old_evidence.name
                            collision_index = 2
                            while evidence_target.exists() and evidence_target.resolve() != old_evidence.resolve():
                                evidence_target = review_parent / f"{output.stem}.cad-work_{collision_index}"
                                collision_index += 1
                            if evidence_target.resolve() != old_evidence.resolve():
                                shutil.copytree(old_evidence, evidence_target)
                            copied_paths["work_evidence_dir"] = str(evidence_target)
                        file_result = dict(prior.get("result") or {})
                        file_result.update({**self._file_identity(source), "source_path": str(source), "output_path": str(output), "resumed": True, **copied_paths})
                        # 旧断点没有逐图问题清单，且早期续译可能已把未解决项误标为成功。
                        file_issues = prior.get("issues") or _unresolved_issues(source, file_result.get("unresolved") or [])
                        if any(issue.get("severity") not in _NOT_PENDING for issue in file_issues):
                            file_result["status"] = "needs_review"
                        elif file_result.get("status") == "needs_review":
                            file_issues = [*file_issues, {
                                "file": source.name, "severity": "needs_review",
                                "problem": "上次翻译有待复核项，请查看图纸翻译报告",
                            }]
                        else:
                            file_result["status"] = "succeeded"
                        issues.extend(file_issues)
                        # 成品统计包含复用图纸，接口调用和记忆命中只计本次实际发生的工作。
                        prior_stats = file_result.get("stats") or {}
                        translated_count += prior_stats.get("changed", 0)
                        kept_count += prior_stats.get("kept_units", 0)
                        results.append(file_result)
                        self._file_progress.emit(source, "generated", "verify", completed=1, total=1, result=file_result)
                        self._put_batch_progress(file_index, 1.0)
                        self._log("INFO", f"{source.name}：上次已翻译完成，直接使用上次的结果")
                        checkpoint_files[source_key] = {**prior, "output_path": str(output), **copied_paths, "result": file_result, "issues": file_issues}
                        self._write_checkpoint(checkpoint_files)
                        continue
                self._file_progress.emit(source, "active", "scan")
                def progress(value: CadProgress, path: Path = source) -> None:
                    self._progress(value, file_path=path)

                pipeline = CadTranslationPipeline(
                    converter=self._converter,
                    memory_lookup=self._memory_lookup,
                    term_memory=self._term_memory,
                    translator=self._translator,
                    language_translator=self._language_translator,
                    profile_requester=(
                        prefetch.requester_for(source) if prefetch is not None else self._profile_requester
                    ),
                    progress=progress,
                    pause_gate=lambda: self._wait_while_paused(CAD_PAUSED_IN_FILE_STATUS),
                    dxf_cache=self._dxf_cache,
                    quality_steps=self._quality_steps,
                )
                attach_resume_ledger(pipeline, writer=resume_writer, replay=resume_replay, batch_finals=batch_finals)
                try:
                    work_output = self._run_dir / relative.parent / output.name
                    result = pipeline.translate_file(
                    source,
                    work_output,
                    options=self._options,
                    glossary=self._glossary,
                    stop_requested=self._stop_event.is_set,
                )
                    result = self._publish_result(result, output, candidates)
                    metadata = build_translation_metadata(
                        surface="cad",
                        source_path=source,
                        target_lang=self._options.target_lang,
                        source_lang=self._options.source_lang,
                        parameters={
                            "pipeline": pipeline_options_snapshot(self._options),
                            "translation": self._translation_identity,
                        },
                        output_mode=str(self._translation_identity.get("output_mode") or "task_folder"),
                        fallback_used=str(self._translation_identity.get("fallback_used") or ""),
                    )
                    if not write_translation_metadata(result.output, metadata):
                        logger.debug("CAD 输出不支持写入 XL_Translator 文件属性：%s", result.output)
                    if self._options.copy_related_files:
                        for related in source.parent.glob(f"{source.stem}.*"):
                            if related == source or related.suffix.lower() in {".dwg", ".dxf"}:
                                continue
                            target = result.output.parent / related.name
                            if not target.exists():
                                shutil.copy2(related, target)
                except CadStopRequested:
                    # 用户点了停止：当前文件记为"已停止"，不是"失败"，也不进问题清单。
                    self._file_progress.emit(source, "stopped", "stopped", result={"status": "stopped"})
                    results.append({**self._file_identity(source), "source_path": str(source), "status": "stopped", "message": "已停止"})
                    continue
                except Exception as exc:  # one bad drawing must not erase the batch
                    failed_files = True
                    logger.opt(exception=exc).warning(f"[CAD] {source.name} 翻译失败：{exc!r}")
                    message = _cad_failure_message(exc)
                    self._file_progress.emit(source, "failed", "error", result={"status": "failed", "message": message})
                    results.append({**self._file_identity(source), "source_path": str(source), "status": "failed", "message": message})
                    issues.append({"file": source.name, "stage": "cad", "message": message, "problem": message})
                    self._log("ERROR", f"{source.name}：{message}")
                    # 这张图纸已经处理完（失败也是结果）：进度到它的终点，下一张接着走。
                    self._put_batch_progress(file_index, 1.0)
                    continue
                stats = result.stats
                translated_count += stats.changed
                kept_count += getattr(stats, "kept_units", 0)
                memory_hits += stats.memory_hits
                api_calls += stats.ai_translated
                file_result = {
                    **self._file_identity(source),
                    "source_path": str(result.source),
                    "output_path": str(result.output),
                    "work_dxf": str(result.work_dxf),
                    "manifest_path": str(result.manifest),
                    "report_path": str(result.report),
                    "summary_path": str(result.summary) if result.summary else "",
                    "work_evidence_dir": str(getattr(result, "work_evidence_dir", "") or ""),
                    "status": "needs_review"
                    if result.unresolved
                    or getattr(result, "term_review", None)
                    or getattr(result, "review_drafts", None)
                    or getattr(result, "quality_review", None)
                    or stats.replacement_characters
                    or stats.residual_foreign_text_count
                    or stats.layout_unresolved
                    or getattr(stats, "content_lost", 0)
                    or getattr(stats, "bilingual_omitted", 0)
                    else "succeeded",
                    "stats": {
                        "candidate_entities": stats.candidate_entities,
                        "changed": stats.changed,
                        "kept_units": getattr(stats, "kept_units", 0),
                        "memory_hits": stats.memory_hits,
                        "glossary_hits": stats.glossary_hits,
                        "ai_translated": stats.ai_translated,
                        "untranslated": stats.untranslated,
                        "replacement_characters": stats.replacement_characters,
                        "residual_foreign_text_count": stats.residual_foreign_text_count,
                        "unsupported_entities": stats.unsupported_entities,
                        "unknown_entity_count": stats.unknown_entity_count,
                        "layout_fitted": stats.layout_fitted,
                        "layout_unresolved": stats.layout_unresolved,
                        "content_lost": getattr(stats, "content_lost", 0),
                        "term_not_applied": getattr(stats, "term_not_applied", 0),
                    },
                    "unresolved": result.unresolved,
                }
                results.append(file_result)
                checkpoint_files[source_key] = {"source_sha256": source_hash, "output_path": str(result.output), "manifest_path": str(result.manifest), "report_path": str(result.report), "summary_path": str(result.summary) if result.summary else "", "work_dxf": str(result.work_dxf), "work_evidence_dir": str(getattr(result, "work_evidence_dir", "") or ""), "result": file_result}
                issue_start = len(issues)
                # 每一条都让这张图纸的状态变成 needs_review，severity 跟着明说：界面只认
                # severity 判断是不是待办，不带它时徽章会退回「已完成」，和文件状态对不上。
                if result.unresolved:
                    issues.extend(_unresolved_issues(source, result.unresolved))
                if stats.replacement_characters:
                    issues.append({"file": source.name, "severity": "needs_review", "reason": "replacement_characters", "count": stats.replacement_characters, "problem": f"有 {stats.replacement_characters} 处译文出现乱码（无法显示的字符）"})
                for entry in getattr(result, "term_review", None) or ():
                    issues.append({
                        "file": source.name,
                        "source": entry.get("source", ""),
                        "reason": "term_not_applied",
                        "severity": "needs_review",
                        "problem": "未采用记忆库中设定的译法",
                        "status": entry.get("reason", ""),
                    })
                for entry in getattr(result, "review_drafts", None) or ():
                    # 复查几轮仍没通过：写入了最后一版译文，意见和修改建议列给用户核对
                    issues.append({
                        "file": source.name,
                        "source": entry.get("source", ""),
                        "reason": "review_draft",
                        "severity": "needs_review",
                        "problem": "复查未通过，已写入最后一版译文",
                        "status": entry.get("reason", ""),
                    })
                for entry in getattr(result, "quality_review", None) or ():
                    # 关键信息对不上（R5.12）、补译后仍夹着原文（R6.2）：译文已写入，逐条列给用户核对。
                    issues.append({
                        "file": source.name,
                        "source": entry.get("source", ""),
                        "reason": _QUALITY_REASONS.get(str(entry.get("kind", "")), "residual_foreign_text"),
                        "severity": "needs_review",
                        "problem": entry.get("problem", ""),
                        "status": entry.get("reason", ""),
                    })
                review_accepted = getattr(result, "review_accepted", None) or []
                if review_accepted:
                    # 规则没过、模型复查判意思一致而采用的：写进图纸、不标复核，报告里列一行。
                    issues.append({
                        "file": source.name,
                        "type": "model_review_accepted",
                        "severity": "resolved",
                        "count": len(review_accepted),
                        "problem": f"{len(review_accepted)} 处未通过自动检查，经复查意思一致，已采用",
                        "sources": review_accepted,
                    })
                    self._log("INFO", f"{source.name}：{len(review_accepted)} 处译文未通过自动检查，经复查意思一致，已采用")
                if stats.residual_foreign_text_count:
                    issues.append({"file": source.name, "severity": "needs_review", "reason": "residual_foreign_text", "count": stats.residual_foreign_text_count, "problem": f"有 {stats.residual_foreign_text_count} 处译文中仍夹有未翻译的原文"})
                if stats.layout_unresolved:
                    issues.append({"file": source.name, "severity": "needs_review", "reason": "layout_overflow", "count": stats.layout_unresolved, "problem": f"有 {stats.layout_unresolved} 处译文已缩到最小字号比例，仍与相邻文字重叠或超出图框，请复核"})
                for entry in getattr(result, "content_lost", None) or ():
                    # 写完读回来和写进去的对不上：转换工具丢了字，逐段列给用户核对。
                    issues.append({
                        "file": source.name,
                        "source": entry.get("source", ""),
                        "reason": "content_lost",
                        "severity": "needs_review",
                        "problem": "写入图纸后读回核对，这段文字不完整（可能丢字）",
                        "status": f"写入 {entry.get('written_chars', 0)} 字，读回 {entry.get('found_chars', 0)} 字",
                    })
                outside = getattr(result, "bilingual_outside", None) or []
                if outside:
                    # 原位放不下的说明英文放到了图框外：写进了图纸，报告里说一句打印时要注意。
                    title = outside[0].get("title") or "设计说明译文"
                    issues.append({
                        "file": source.name,
                        "reason": "bilingual_outside_frame",
                        "severity": "resolved",
                        "count": len(outside),
                        "problem": f"{len(outside)} 段分栏说明的英文在原位放不下，已按顺序放到图框外新开的「{title}」里，"
                                   "每段前标了对应的中文；只打印图框内时这块打不出来",
                    })
                    self._log("WARN", f"{source.name}：{len(outside)} 段分栏说明的英文放到了图框外，只打印图框内时这块打不出来")
                for entry in getattr(result, "bilingual_omitted", None) or ():
                    issues.append({
                        "file": source.name,
                        "source": entry.get("source", ""),
                        "reason": "bilingual_omitted",
                        "severity": "needs_review",
                        "problem": "分栏说明的英文在原位放不下，图框外也没有空地，未写进图纸",
                        "status": entry.get("translation", ""),
                    })
                fallback = getattr(stats, "output_version_fallback", "")
                if fallback:
                    issues.append({
                        "file": source.name,
                        "reason": "output_version_fallback",
                        "severity": "resolved",
                        "problem": f"存成 AutoCAD {fallback[4:]} 格式会丢字（分栏的多行文字），已改存为 AutoCAD 2018 格式；"
                                   "AutoCAD 2017 及更早的版本打不开",
                    })
                    self._log("WARN", f"{source.name}：存成 AutoCAD {fallback[4:]} 格式会丢字，已改存为 AutoCAD 2018 格式")
                if stats.unsupported_entities or stats.unknown_entity_count:
                    issues.append({"file": source.name, "severity": "info", "reason": "unsupported_entities", "count": stats.unsupported_entities + stats.unknown_entity_count, "problem": f"有 {stats.unsupported_entities + stats.unknown_entity_count} 处图纸内容的类型暂不支持翻译，已保持原样"})
                checkpoint_files[source_key]["issues"] = issues[issue_start:]
                self._write_checkpoint(checkpoint_files)
                self._file_progress.emit(source, "generated", "verify", completed=1, total=1, result=file_result)
                self._log("INFO", f"{source.name}：已生成翻译图纸")
            elapsed = round(time.monotonic() - started, 3)
            # 「复查后采用」（resolved）和提示（info，如程序读不了的图纸内容）只是报告里的一行说明，不算待复核。
            pending_issues = [item for item in issues if item.get("severity") not in _NOT_PENDING]
            batch_status = "stopped" if self._stop_event.is_set() else ("completed_with_issues" if pending_issues else "done")
            batch_paths = self._write_batch_artifacts(status=batch_status, files=results, issues=issues)
            process_status = (
                "cancelled" if self._stop_event.is_set()
                else "failed" if failed_files and not any(item.get("status") in {"succeeded", "needs_review"} for item in results)
                else "needs_review" if pending_issues
                else "succeeded"
            )
            self._finish_process_artifacts(process_status)
            for item in results:
                item.update({key: value for key, value in batch_paths.items() if key in {"output_dir", "translated_dir", "review_dir"}})
            if self._stop_event.is_set():
                completed_count = sum(1 for item in results if item.get("status") in {"succeeded", "needs_review"})
                # 第一张图写完之前就停下时，输出目录因为是空的被收掉；翻过的文字只在续译记录里，
                # 再打开这些图纸时能「继续上次翻译」。一句都没翻到才叫人重新开始。
                answered = resume_writer is not None and any(
                    done for _total, done in resume_ledger.file_progress(resume_writer.path).values()
                )
                stop_message = (
                    "已停止；已翻译的图纸均已保留，可使用「继续上次翻译」继续。"
                    if completed_count
                    else "任务已停止，尚无图纸完成翻译；已翻译的文字均已保留，可使用「继续上次翻译」继续。"
                    if answered
                    else "任务已停止，尚无图纸完成翻译；原图纸未改动，如有需要可重新开始翻译。"
                )
                self._queue.put(
                    StoppedMsg(
                        message=stop_message,
                        **batch_paths,
                        files=results,
                        issues=issues,
                        terms=self._finish_terms(),
                        # 与 Excel/Word 同一口径：还有几个文件没跑完，界面据此写「还有 N 个文件没跑到」。
                        kpi={"unstarted_file_count": sum(
                            1 for item in self._files
                            if not any(
                                entry.get("source_path") == str(Path(item.path))
                                and entry.get("status") in {"succeeded", "needs_review"}
                                for entry in results
                            )
                        )},
                    )
                )
            else:
                self._queue.put(
                    DoneMsg(
                        **batch_paths,
                        file_results=results,
                        files=results,
                        elapsed_sec=elapsed,
                        tm_hit_count=memory_hits,
                        api_call_count=api_calls,
                        issues=issues,
                        kpi={"translated_entities": translated_count, "kept_entities": kept_count, "file_count": len(results)},
                        terms=self._finish_terms(),
                    )
                )
        except Exception as exc:  # runner-level failures still become a task result
            batch_paths = self._write_batch_artifacts(status="error", files=results, issues=issues)
            self._finish_process_artifacts("failed")
            logger.opt(exception=exc).error(f"[CAD] 翻译流程失败：{exc!r}")
            self._queue.put(
                ErrorMsg(
                    message="CAD 翻译未能完成："
                    + _cad_failure_message(exc, fallback="出现了未预期的问题。"),
                    **batch_paths,
                    terms=self._finish_terms(),
                )
            )
        finally:
            if prefetch is not None:
                prefetch.close()


class _ProfilePrefetch:
    """「自动识别场景」：提前、同时请求后面几张图纸的图纸说明。

    图纸一张接一张翻译，每张开译前要先等模型通读、写好说明。这里在任务开始时
    就把后面每张图纸的通读请求按并发设置同时发出去；翻到那张时说明多半已经
    回来了，直接取用，并把当时的运行日志原样补上。

    提前读到的文字和翻译时取的不一样（或者没法提前读，比如没有转换缓存的
    DWG）时，就按原来的方式当场请求，结果不受影响。
    """

    def __init__(
        self,
        requester: Any,
        sources: list[Path],
        *,
        options: CadPipelineOptions,
        dxf_cache: Any,
        max_workers: int,
        stop_requested: Any,
        paused: Any,
    ) -> None:
        self._requester = requester
        self._options = options
        self._dxf_cache = dxf_cache
        self._stop_requested = stop_requested
        self._paused = paused
        # 读 DXF 很吃内存和 CPU：一次只读一张，模型请求才同时发。
        self._read_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers or 1)), thread_name_prefix="cad-profile"
        )
        self._futures: dict[str, Future] = {
            str(source): self._executor.submit(self._prefetch, source) for source in sources
        }

    def _dxf_for(self, source: Path) -> Path | None:
        if source.suffix.lower() == ".dxf":
            return source
        if self._dxf_cache is not None:
            return self._dxf_cache.lookup(source)
        return None

    def _prefetch(self, source: Path) -> tuple[list[str], list[str], str, list[tuple[str, str]]] | None:
        while self._paused() and not self._stop_requested():
            time.sleep(0.1)
        if self._stop_requested():
            return None
        dxf = self._dxf_for(source)
        if dxf is None:
            return None
        with self._read_lock:
            if self._stop_requested():
                return None
            try:
                inputs = read_profile_inputs(dxf, self._options, cache=self._dxf_cache)
            except OSError as exc:
                logger.debug(f"[CAD] 提前读取图纸说明输入失败（降级为现场请求）：{exc!r}")
                return None
        if inputs is None:
            return None
        texts, rows = inputs
        logs: list[tuple[str, str]] = []
        profile = self._requester(
            texts,
            lambda level, message: logs.append((level, message)),
            neighbor_rows=rows,
        )
        return texts, rows, str(profile or ""), logs

    def requester_for(self, source: Path) -> Any:
        """The ``profile_requester`` for this drawing's pipeline."""
        future = self._futures.get(str(source))

        def requester(texts: list[str], log: Any, *, neighbor_rows: Any = ()) -> str:
            prefetched = None
            if future is not None:
                try:
                    prefetched = wait_result(future, should_stop=self._stop_requested, default=None)
                except Exception as exc:  # noqa: BLE001 - fall back to asking now.
                    logger.debug(f"[CAD] 提前请求图纸说明失败：{exc!r}")
            if prefetched is not None:
                early_texts, early_rows, profile, logs = prefetched
                if early_texts == list(texts) and early_rows == list(neighbor_rows):
                    for level, message in logs:
                        log(level, message)
                    return profile
            return self._requester(texts, log, neighbor_rows=neighbor_rows)

        return requester

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
