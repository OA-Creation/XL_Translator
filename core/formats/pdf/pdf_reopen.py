"""软件重开后，把一个已结束任务的运行器按存盘的状态重建出来，让扫描页数字确认能接着重画。"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from dataclasses import MISSING, fields, is_dataclass
from functools import partial
from pathlib import Path
import pickle
import shutil
from types import SimpleNamespace
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_models import SOURCE_TYPE_IMAGE, PdfPageActionError
from core.review_edit import number_choices
from core.review_edit.store import _atomic_write_bytes, task_dir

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
    "_review_switched_off",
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


def _outputs(prepared: Any) -> list[Path]:
    paths = (prepared.translated_pdf_path, prepared.compressed_pdf_path, prepared.bilingual_pdf_path,
             prepared.translated_image_path)
    return [Path(path) for path in paths if path and Path(path).is_file()]


def _stamp(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_size, info.st_mtime_ns


def _write(task_id: str, state: dict[str, Any]) -> None:
    state["outputs"] = {str(path): _stamp(path) for prepared in state["runner"]["_prepared_files"]
                        for path in _outputs(prepared)}
    _atomic_write_bytes(state_path(task_id), pickle.dumps(state, protocol=pickle.HIGHEST_PROTOCOL))


def forget(task_id: str) -> None:
    try:
        state_path(task_id).unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        logger.warning(f"[PDF] 过期的重画状态没能删除：{exc!r}")


def load(task_id: str) -> dict[str, Any] | None:
    try:
        state = pickle.loads(state_path(task_id).read_bytes())
        if state["version"] != _VERSION:
            return None
        _fill_new_fields(state["runner"])
        return state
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


def take(task_id: str) -> dict[str, Any] | None:
    state = load(task_id)
    forget(task_id)
    return state


def put_back(task_id: str, state: dict[str, Any] | None) -> None:
    if state is not None:
        update(task_id, state, lambda _held: None)


def update(task_id: str, state: dict[str, Any] | None, change: Callable[[Any], Any]) -> None:
    """Store a taken state again, with a text rewrite made while the task is not loaded applied to its records."""
    if state is None:
        return
    try:
        change(SimpleNamespace(_prepared_files=state["runner"]["_prepared_files"]))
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

    def require_files(self, relative_path: str) -> None:
        """Rebuilding the output needs every page of the file. Find out before a page is paid for."""
        prepared = next((p for p in self._prepared if p.record.relative_path == relative_path), None)
        if prepared is None:
            raise PdfPageActionError("该任务没有这个文件的逐页记录。")
        record = prepared.record
        if not Path(prepared.final_output_dir).is_dir():
            raise PdfPageActionError("译文所在的文件夹找不到了，可能已移动或改名。请放回原处后再试，本次没有调用模型。")
        needed = [prepared.item.path if record.source_type == SOURCE_TYPE_IMAGE else record.source_copy_path]
        for page in record.pages:
            needed += [page.translated_image_path, page.previous_image_path, page.inplace_pdf_path, page.babeldoc_pdf_path]
        needed += [segment.get("pdf_path") for segment in record.word_segments if segment.get("status") == "done"]
        missing = [Path(path).name for path in needed if path and not Path(path).is_file()]
        if missing:
            logger.warning(f"[PDF] 重开后不能重画，缺少过程文件：{missing[:5]}")
            raise PdfPageActionError(
                "这次任务的过程文件已清理，不能再单独重新生成一页，本次没有调用模型。请重新翻译这份文件。")

    def keep_edited_outputs(self, relative_path: str) -> list[Path]:
        """Outputs that something else changed since they were delivered are about to be replaced. Copy them first."""
        kept = []
        for prepared in self._prepared:
            if prepared.record.relative_path != relative_path:
                continue
            for path in _outputs(prepared):
                if self._state["outputs"].get(str(path)) != _stamp(path):
                    copy = path.with_name(f"{path.stem}_重画前_{datetime.now():%Y%m%d_%H%M%S}{path.suffix}")
                    shutil.copy2(path, copy)
                    kept.append(copy)
        return kept

    def install(self, runner: Any, kept: list[Path]) -> None:
        for name, value in self._state["runner"].items():
            setattr(runner, name, value)
        for prepared in self._prepared:
            runner._refresh_file_record_counts(prepared.record)
        runner._save_number_pages = partial(number_choices.save_numbers, self.task_id)
        connect(runner, self.task_id)
        versions = number_choices.redrawn_pages(self.task_id)
        if versions:
            runner._number_versions = versions
            runner._restore_numbers = partial(number_choices.restore_numbers, self.task_id)
            runner._number_changes = number_choices.Changes(self.task_id)
        for path in kept:
            runner._log("WARN", f"输出文件在交付后改动过，重画前已原样留了一份：{path.name}")


def saved_run(task_id: str) -> SavedRun | None:
    state = load(task_id)
    return SavedRun(task_id, state) if state else None


def connect(runner: Any, task_id: str) -> None:
    runner._run_state_path = state_path(task_id)
    runner._save_run_state = partial(save, runner, task_id)
