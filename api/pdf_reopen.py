"""软件重开后（或任务已从内存里清走后），按历史记录和存盘状态重建一个已结束的 PDF 任务。"""
from __future__ import annotations

import copy
import time
from typing import TYPE_CHECKING, Any

from api.task_contracts import TaskInputError, TaskNotFoundError, TaskOptions
from core.file_progress import file_progress_id
from core.formats.pdf.pdf_reopen import saved_run
from core.model_api_identity import task_api_context_for_page
from core.review_edit.number_choices import settle_changes

if TYPE_CHECKING:
    from api.task_manager import ApiTask, TranslationTaskManager

_HISTORY_FIELDS = ("source_label", "state", "model_snapshot", "live_connections", "task_snapshot", "logs", "progress")


def rebuild_task(
    manager: TranslationTaskManager, task_type: type[ApiTask], task_id: str, relative_path: str
) -> ApiTask:
    """Uses the models and connections set now; they may have been corrected since the task ran."""
    record: dict[str, Any] | None = manager._history_record(task_id)
    try:
        # A change that a killed process left half done must be undone before its state is read.
        settle_changes(task_id)
    except (OSError, ValueError) as exc:
        raise TaskInputError(
            "上次没写完的文件还没恢复，可能正被其他程序打开。请关闭输出的 PDF 后再试，本次没有调用模型。") from exc
    run = saved_run(task_id) if record and record.get("terminal") else None
    if record is None or run is None:
        raise TaskNotFoundError(task_id)
    try:
        run.require_files(relative_path)
    except ValueError as exc:
        raise TaskInputError(str(exc)) from exc
    try:
        kept = run.keep_edited_outputs(relative_path)
    except OSError as exc:
        raise TaskInputError("输出文件改动过，但没能先留一份，请检查磁盘空间和文件夹权限。本次没有调用模型。") from exc
    settings = run.settings(manager._settings_loader())
    prepared = manager._prepared_from_context(
        surface="pdf", source_path=str(run.source_root), source_label=str(record.get("source_label") or ""), files=[],
        settings=settings, options=TaskOptions(), source_lang=settings.source_lang, task_snapshot={},
        context=task_api_context_for_page(settings, "pdf_translate", busy_connection_ids=manager._busy_connection_ids()),
    )
    runner = manager._build_runner(
        surface="pdf", files=run.files, settings=settings, source_root=run.source_root, options=prepared.options,
        source_lang=prepared.source_lang, key_overrides=prepared.key_overrides,
        connection_chains=prepared.connection_chains,
    )
    run.install(runner, kept)
    result = copy.deepcopy(record.get("result") or {})
    result.pop("local_operations", None)
    progress = record.get("file_progress") or {}
    entries = progress.get("files") or []
    # Open windows ignore anything numbered below what they have already seen.
    seen = [entry.get("revision") or 0 for entry in entries] + [log.get("event_id") or 0 for log in record.get("logs") or []]
    return task_type(
        task_id=task_id, surface="pdf", source_path=prepared.source_path, runner=runner,
        lease=None,  # type: ignore[arg-type]  # a finished task holds none; each page operation takes its own
        created_at=float(record.get("created_at") or 0), updated_at=time.time(), terminal=True, result=result,
        role_groups=prepared.role_groups, group_capacities=prepared.group_capacities,
        group_starts=prepared.group_starts, group_lane_caps=prepared.group_lane_caps,
        file_progress={entry["file_id"]: entry for entry in entries},
        next_event_id=max(seen, default=0) + 1,
        file_sources={file_progress_id(item.path): str(item.path) for item in run.files},
        stop_requested=bool(record.get("stop_requested")),
        **{name: record[name] for name in _HISTORY_FIELDS if record.get(name)},
    )
