"""软件重开后，把一个已结束任务的运行器按存盘的状态重建出来，让扫描页数字确认能接着重画。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import MISSING, fields, is_dataclass
from functools import partial
from pathlib import Path
import pickle
from types import SimpleNamespace
from typing import Any

from loguru import logger

from core.file_progress import file_progress_id
from core.formats.pdf.pdf_models import INTERRUPTED, SOURCE_TYPE_IMAGE, PdfPageActionError
from core.formats.pdf.review_edit import output_slots
from core.internal_switches import SCAN_NUMBER_CONFIRM, is_enabled
from core.review_edit import number_choices
from core.review_edit.store import RecordBusyError, _atomic_write_bytes, _read_bytes, delivered_path, rebuilt, task_dir

STATE_NAME = "scan-runner.pickle"
_VERSION = 1

# Named one by one: the runner also holds connections, resolved keys, locks and threads, which must stay out.
_ATTRIBUTES = (
    "_prepared_files", "_process_work_dir", "_finished_output_dir", "_finished_started_at", "_finished_elapsed_sec",
    "_finished_stopped", "_finished_stop_reason", "_finished_fatal_error", "_scan_numbers", "_scan_number_lines",
    "_scan_page_rotations", "_page_text_cache", "_page_text_review_cache", "_page_text_contexts",
    "_page_reread_cache", "_page_reread_failed", "_page_doc_contexts", "_document_contexts", "_document_langs",
    "_document_kinds", "_image_page_reviews", "_ocr_repaired_images", "_image_overlay_fallback_pages",
    "_layout_checked_pages", "_picked_fallback_pages", "_assembled_page_maps", "_review_inplace_pages",
    "_word_pages", "_word_inplace_pages", "_babeldoc_pages", "_babeldoc_batches", "_babeldoc_page_batch",
    "_babeldoc_verdict_reasons", "_babeldoc_stray_rules_pages", "_assigned_pdf_outputs", "_translated_pdf_names",
    "_api_call_count", "_review_api_call_count", "_text_retry_count", "_rate_limit_reduction_count",
    "_review_switched_off", "_busy_files", "_pages_behind", "_unused_pages",
)
# How this task was set up. Models and connections come from the settings in force when it is reopened.
_SETTINGS = {"pdf", "pdf_output", "source_lang", "target_lang", "custom_target_langs"}


def state_path(task_id: str) -> Path:
    return task_dir(task_id) / STATE_NAME


def save(runner: Any, task_id: str) -> None:
    """Never fails the caller. A state that cannot be written is removed: a stale one would rebuild old pages."""
    try:
        _write(task_id, {
            "version": _VERSION,
            "settings": runner._settings.model_dump(include=_SETTINGS),
            "source_root": runner._source_root,
            "runner": {name: getattr(runner, name) for name in _ATTRIBUTES if hasattr(runner, name)},
        })
    except Exception as exc:  # noqa: BLE001 - the finished translation does not depend on this file.
        logger.warning(f"[PDF] 重开后接着重画用的状态没存下，这次任务重开后只能查看：{exc!r}")
        forget(task_id)


def _write(task_id: str, state: dict[str, Any]) -> None:
    _atomic_write_bytes(state_path(task_id), pickle.dumps(state, protocol=pickle.HIGHEST_PROTOCOL))


def forget(task_id: str) -> None:
    try:
        state_path(task_id).unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        logger.warning(f"[PDF] 过期的重画状态没能删除：{exc!r}")


def load(task_id: str) -> dict[str, Any] | None:
    """Raises RecordBusyError when the file is there but cannot be read now: a text rewrite that took it for missing
    would delete it, and the pages could never be redrawn again."""
    try:
        state = pickle.loads(_read_bytes(state_path(task_id)))
        if state["version"] != _VERSION:
            return None
        _fill_new_fields(state["runner"])
        return state
    except RecordBusyError:
        raise
    except (FileNotFoundError, ValueError) as exc:
        logger.debug(f"[PDF] 没有可用的重画状态：{exc!r}")
    except Exception as exc:  # noqa: BLE001 - damaged, or written by an incompatible version.
        logger.warning(f"[PDF] 重画状态读不出来，这次任务只能查看：{exc!r}")
    return None


def _fill_new_fields(value: Any) -> None:
    """Records written before an update lack the fields it added. Without a default the state is unusable."""
    if is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            if item.name in value.__dict__:
                _fill_new_fields(value.__dict__[item.name])
            elif item.default_factory is not MISSING:
                value.__dict__[item.name] = item.default_factory()
            elif item.default is not MISSING:
                value.__dict__[item.name] = item.default
            else:
                raise TypeError(f"{type(value).__name__}.{item.name}")
    elif isinstance(value, dict):
        for child in value.values():
            _fill_new_fields(child)
    elif isinstance(value, (list, tuple, set)):
        for child in value:
            _fill_new_fields(child)


def update(task_id: str, state: dict[str, Any] | None, change: Callable[[Any], Any]) -> None:
    """Store a loaded state again, with a text rewrite made while the task is not loaded applied to its records."""
    if state is None:
        return
    try:
        runner = state["runner"]
        held = SimpleNamespace(_prepared_files=runner["_prepared_files"], _pages_behind=runner.get("_pages_behind", {}))
        change(held)
        runner["_pages_behind"] = held._pages_behind
        _write(task_id, state)
    except Exception as exc:  # noqa: BLE001 - the PDF is already written; do not keep records that disagree with it.
        logger.warning(f"[PDF] 改过译文后没能更新重画状态：{exc!r}")
        forget(task_id)


class SavedRun:
    """One finished run as stored on disk."""

    def __init__(self, task_id: str, state: dict[str, Any]) -> None:
        self.task_id = task_id
        self._state = state
        self._prepared: list[Any] = state["runner"]["_prepared_files"]
        self.files = [prepared.item for prepared in self._prepared]
        self.source_root = Path(state["source_root"] or self.files[0].path.parent)

    def settings(self, current: Any) -> Any:
        return type(current).model_validate({**current.model_dump(), **self._state["settings"]})

    def adopt_file_ids(self, entries: list[dict[str, Any]]) -> dict[str, str]:
        """Keep the ids in the history record: looking at the disk again may give others. Returns id -> source path."""
        recorded = {Path(entry["relative_path"]).as_posix(): entry["file_id"] for entry in entries if entry.get("relative_path")}
        for prepared in self._prepared:
            record = prepared.record
            record.file_id = (
                recorded.get(Path(record.relative_path).as_posix()) or record.file_id or file_progress_id(record.source_path)
            )
        return {prepared.record.file_id: str(prepared.item.path) for prepared in self._prepared}

    def require_files(self, relative_path: str) -> None:
        """Rebuilding the output needs every page of the file. Find out before a page is paid for."""
        prepared = next((p for p in self._prepared if p.record.relative_path == relative_path), None)
        if prepared is None:
            raise PdfPageActionError("该任务没有这个文件的逐页记录。")
        if relative_path in self._state["runner"]["_busy_files"]:
            raise PdfPageActionError(INTERRUPTED)
        record = prepared.record
        if not Path(prepared.final_output_dir).is_dir():
            raise PdfPageActionError("译文所在的文件夹找不到了，可能已移动或改名。请放回原处后再试，本次没有调用模型。")
        needed = [prepared.item.path if record.source_type == SOURCE_TYPE_IMAGE else record.source_copy_path]
        for page in record.pages:
            needed += [page.translated_image_path, page.previous_image_path, page.inplace_pdf_path, page.babeldoc_pdf_path]
        needed += [segment.get("pdf_path") for segment in record.word_segments if segment.get("status") == "done"]
        if record.translated_docx_path:  # the delivered Word is made again together with the PDF
            needed += [segment.get("docx_path") for segment in record.word_segments if segment.get("status") == "done"]
        missing = [Path(path).name for path in needed if path and not Path(path).is_file()]
        if missing:
            logger.warning(f"[PDF] 重开后不能重画，缺少过程文件：{missing[:5]}")
            raise PdfPageActionError(
                "这次任务的过程文件已清理，不能再单独重新生成一页，本次没有调用模型。请重新翻译这份文件。")

    def install(self, runner: Any) -> None:
        for name, value in self._state["runner"].items():
            setattr(runner, name, value)
        for prepared in self._prepared:
            runner._refresh_file_record_counts(prepared.record)
        runner._outputs.bind(delivered_path(self.task_id))
        if is_enabled(SCAN_NUMBER_CONFIRM):
            runner._save_number_pages = partial(number_choices.save_numbers, self.task_id)
        connect(runner, self.task_id)
        connect_slots(runner, self.task_id)
        runner._bilingual_written = partial(rebuilt, self.task_id)
        versions = number_choices.redrawn_pages(self.task_id)
        if versions:
            runner._number_versions = versions
            runner._restore_numbers = partial(number_choices.restore_numbers, self.task_id)
            runner._number_changes = number_choices.Changes(self.task_id)


def saved_run(task_id: str) -> SavedRun | None:
    state = load(task_id)
    return SavedRun(task_id, state) if state else None


def track(runner: Any, task_id: str) -> None:
    """The task has just been delivered."""
    runner._busy_files = set()
    connect(runner, task_id)
    save(runner, task_id)


def connect_slots(runner: Any, task_id: str) -> None:
    runner._output_slots_path = output_slots.replay_path(task_id)
    runner._save_output_slots = partial(output_slots.update, task_id, runner._outputs)


def connect(runner: Any, task_id: str) -> None:
    runner._run_state_path = state_path(task_id)
    runner._save_run_state = partial(save, runner, task_id)
