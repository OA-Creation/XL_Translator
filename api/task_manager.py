"""Task lifecycle and SSE event storage for the local API."""

from __future__ import annotations

import copy
import json
import hashlib
import os
from contextlib import contextmanager
import re
import threading
import time
import uuid
from collections.abc import Callable, Generator, Hashable
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core import bilingual_writer, diagnostics, tm_manager
from core.source_layout import SourceLayout
from core.output_dir_names import is_generated_output_dir_name
from core.file_progress import FileProgressMsg, FileProgressReporter, file_progress_entry, file_progress_id
from core.model_api_identity import task_api_context_for_page
from core.engine_dispatcher import activate_translation_surface, core_prompt_for
from core.language_registry import normalize_source_selection
from core.formats.pdf.pdf_models import PdfPageActionError
from core.task_logger import redact_absolute_paths, sanitize_task_log_message
from core.path_utils import normalize_user_path
from core.surface_settings import surface_output_mode, surface_setting
from core.term_session import (
    BatchTermContext,
    activate_batch_context,
    bind_batch_context,
    deactivate_batch_context,
    unbind_batch_context,
)
from core.user_rules.session import activate as activate_rules, deactivate as deactivate_rules
from core.rate_lanes import role_lane
from core.review_edit import cleanup as review_cleanup
from core.runner_base import BaseTaskRunner
from core.task_resources import ScheduledTaskLease, TaskResourceRegistry
from core.task_history import (
    MAX_TASK_LOG_LINES,
    TaskHistoryError,
    TaskHistoryStore,
    history_cache_enabled,
)
from loguru import logger
from core.tm_cleaning_task_runner import TmCleaningTaskRunner
from core.user_facing_errors import user_facing_reason
from core.task_runner_messages import (
    DoneMsg,
    ErrorMsg,
    LogMsg,
    PdfPageRecoveryStatusMsg,
    PdfReviewStatusMsg,
    ProgressMsg,
    StatusMsg,
    StoppedMsg,
    WordRecoveryStatusMsg,
)
from core.task_runner_messages import ConnectionSwitchMsg, PausedMsg
from api.pdf_reopen import rebuild_task
from api.surfaces import RunnerRequest, get_surface
from api.task_event_stream import SSE_FLUSH_PADDING, EventSignal, events_after, iter_shared_sse, sse_event
from core.review_edit.ledger import register_outputs
from core.review_edit.ledger import save as save_review_ledger
from core.review_edit.record import Recorder as ReviewRecorder
from core.review_edit.surfaces import uses_generic_review_recorder
from api.task_contracts import (  # noqa: F401 - re-exported
    Runner,
    TaskConflictError,
    TaskInputError,
    TaskNotFoundError,
    TaskOptions,
)
from settings import AppSettings, load_settings, refuse_unread_settings

if TYPE_CHECKING:
    from core.review_edit.number_choices import Redraw

# A surface key ("excel", "word", "pdf", "cad", "tm_clean").  What each
# surface does differently lives in api/surfaces/, not in this module.
TaskSurface = str

# Shortest gap between two history writes for the same task while it runs.
# Every event used to trigger a full sanitize + read + rewrite of the history
# file, so a task emitting thousands of events paid O(n^2) for a summary that
# only has to be roughly current until the task ends.
HISTORY_WRITE_INTERVAL_SECONDS = 1.0
# 细则 3.4（工作包 1.4）：历史在内存里常驻后，运行中的进度和日志尾巴只改内存，
# 由一个共用的写盘线程最多每 30 秒合并写一次；状态和阶段变化仍然立即写。
# 应用崩溃最多丢最近 30 秒的进度数字和日志尾巴，任务状态、输出和断点不受影响。
HISTORY_FLUSH_INTERVAL_SECONDS = 30.0
# How many finished tasks keep an in-memory record.  Older ones are dropped:
# their summary, result and logs are already on disk, and the task center
# falls back to that record.
MAX_RETAINED_TERMINAL_TASKS = 12
# Events kept for replay after a task ends.  The terminal event is the last
# one, so a late SSE consumer still sees how the task finished.
TERMINAL_EVENT_TAIL = 300


# Runner, the task errors and TaskOptions live in api/task_contracts.py
# (surfaces need them too); they are re-exported from here.


# 诊断记录只收 ASCII 类别；阶段名是中文（读取文件 / 翻译 / …），先换成固定代号。
_DIAGNOSTIC_PHASES = {
    "读取文件": "read",
    "翻译": "translate",
    "调整行高": "adjust",
    "生成文件": "generate",
    "记忆库清洗": "tm_clean",
}


@dataclass
class ApiTask:
    task_id: str
    surface: TaskSurface
    source_path: str
    source_label: str
    runner: Runner
    lease: ScheduledTaskLease
    created_at: float
    model_snapshot: dict[str, dict[str, object]] = field(default_factory=dict)
    role_groups: dict[str, object] = field(default_factory=dict)
    # Kept so a finished PDF task can reserve the same shared API groups again
    # for a single-page rerun.  The lease taken at start time is released the
    # moment the task ends, and its schedulers stop working with it.
    group_capacities: dict[object, int] = field(default_factory=dict)
    # 「自动」档的起始值和池里图像请求的子上限，页重做时照样带上。
    group_starts: dict[Hashable, int] = field(default_factory=dict)
    group_lane_caps: dict[Hashable, dict[str, int]] = field(default_factory=dict)
    task_snapshot: dict[str, object] = field(default_factory=dict)
    # 「翻译」页一键开始的一批任务共用的输出文件夹；单独开始的任务为空。
    batch_output_dir: str = ""
    #: 同批次跨格式任务内存级共享术语上下文（core.term_session.BatchTermContext）；单独任务为 None。
    batch_context: BatchTermContext | None = None
    #: 这次任务的「我的规则」（core.user_rules.session.RuleSession）；结束时把命中情况写进结果。
    user_rules: Any = None
    file_progress: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Used only to match runner results before sanitization; never serialized.
    file_sources: dict[str, str] = field(default_factory=dict)
    state: str = "running"
    result: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    next_event_id: int = 1
    terminal: bool = False
    updated_at: float = field(default_factory=time.time)
    logs: list[dict[str, Any]] = field(default_factory=list)
    progress: dict[str, Any] = field(default_factory=dict)
    condition: threading.Condition = field(default_factory=threading.Condition)
    # History throttling bookkeeping; only touched under ``condition``.
    last_persisted_at: float = 0.0
    last_persisted_state: str = ""
    history_dirty: bool = False
    # Snapshots are numbered under the task condition. Deletion is committed
    # under the history write lock, even if a writer still holds this task.
    history_version: int = 0
    history_deleted: bool = False
    # A finished PDF task regenerating one page.  Deliberately *not* a task
    # state: every active-task query filters on ``terminal``, and flipping this
    # task back to running would put it into the task center's concurrency
    # accounting, the busy-connection set and the risk payload all over again.
    rerun_active: bool = False
    # 与 ``rerun_active`` 同生同灭：占着锁的是哪种操作（"rerun" / "restore" / "review_rewrite"）。
    # 只用来把 409 文案说准——「有一页在重新生成」「有一页在换回上一版」「正在按修改更新译文」
    # 对用户是不同的事，等待时长也不同。
    rerun_kind: str = ""
    # 用户通过接口按了停止（或暂停后点「结束」）。runner 也会因故自行收尾成
    # stopped（Word 持续限流），界面靠这个分清「用户停的」和「被迫停的」：
    # 后者要把后端说明的原因原样给用户看，不能换成「任务已停止」。
    stop_requested: bool = False
    # 中途换过连接的用途：现在实际在用的连接和模型（role -> connection_id /
    # connection_label / model）。没换过的用途不在这里，以 model_snapshot 为准。
    # 顶栏「正在用的模型」据此标出「已换到备用连接」。
    live_connections: dict[str, dict[str, str]] = field(default_factory=dict)


class RetiredRunner:
    """Stand-in left behind when a finished task's runner is released.

    Keeping the real runner alive is what made ``_tasks`` leak: it holds the
    scanned file list, a deep copy of settings and every PDF page record.
    Nothing reads a runner once a task is terminal, but the attribute must
    stay callable so a stray ``stop()`` cannot raise.
    """

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def needs_poll(self) -> bool:
        return False

    def get_message(self, timeout: float = 0.05) -> Any:
        return None


@dataclass(frozen=True)
class PreparedTask:
    """Validated, immutable start input used by preflight and atomic start."""

    surface: TaskSurface
    source_path: str
    source_label: str
    files: list[Any]
    settings: AppSettings
    options: TaskOptions
    source_lang: str
    task_snapshot: dict[str, object]
    model_snapshot: dict[str, dict[str, object]]
    key_overrides: dict[str, str]
    role_groups: dict[str, object]
    group_capacities: dict[object, int]
    fingerprint: str
    # Frozen per-role fallback chain handed to the runner.
    connection_chains: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Groups on the 「自动」 rate preset and the level they start from
    # (core.model_api_identity.TaskApiContext.group_starts).
    group_starts: dict[Hashable, int] = field(default_factory=dict)
    # Image sub-limits inside a group (core.rate_lanes).
    group_lane_caps: dict[Hashable, dict[str, int]] = field(default_factory=dict)


@dataclass(frozen=True)
class ConfirmationToken:
    token: str
    prepared: PreparedTask
    registry_revision: int
    expires_at: float


class TranslationTaskManager:
    """Owns active runners, upstream locks, and replayable SSE event streams."""

    def __init__(
        self,
        *,
        settings_loader: Callable[[], AppSettings] = load_settings,
        registry: TaskResourceRegistry | None = None,
        history_store: TaskHistoryStore | None = None,
    ) -> None:
        self._settings_loader = settings_loader
        self._registry = registry or TaskResourceRegistry()
        self._history = history_store or TaskHistoryStore()
        self._tasks: dict[str, ApiTask] = {}
        self._confirmation_tokens: dict[str, ConfirmationToken] = {}
        self._lock = threading.RLock()
        # 维护页的清理正在进行时 >0：检查「没有活动任务」和清理本身之间，新任务和单页操作
        # 一律不让登记，否则清理会在一个刚开始的任务脚下删掉它要写的数据。
        self._maintenance_holds = 0
        # 重开后重建任务，和「不在内存里的任务按修改写回」互斥：两边都会改同一份输出。
        self._reopen_lock = threading.Lock()
        self._detached_rewrites: set[str] = set()
        # 复核服务（通用的和 CAD 的）各登记一个「正在按修改更新译文的任务」：这时不能删它的记录。
        self.review_rewrite_sources: list[Callable[[], set[str]]] = []
        # Set once the process is on its way out; SSE loops check it so an
        # open stream cannot hold up a graceful shutdown.
        self._shutdown = threading.Event()
        self._event_signal = EventSignal()
        # A complete sidecar restart cannot safely resume a frozen runner.  A
        # prior process may have recorded an active summary, so close that
        # state before this manager accepts fresh work.
        self._history_warning_tasks: set[str] = set()
        self._pending_history: dict[str, dict[str, Any]] = {}
        self._pending_history_lock = threading.RLock()
        self._history_versions = count(1)
        self._history_cleared_at = 0
        # 「复核译文」：运行中任务的译文记录器（任务结束时整理存盘，见 core.review_edit）。
        self._review_recorders: dict[str, tuple[Any, PreparedTask]] = {}
        # One background writer for every running task (see _history_writer_loop).
        self._history_flush_interval = HISTORY_FLUSH_INTERVAL_SECONDS
        self._history_writer: threading.Thread | None = None
        self._history_writer_guard = threading.Lock()
        self._history_writer_warned = False
        try:
            self._history.mark_active_interrupted()
        except (TaskHistoryError, OSError):
            logger.warning("任务历史暂时无法保存；本次任务仍可正常执行。")

    def preflight_task(
        self,
        *,
        surface: TaskSurface,
        source_path: str = "",
        selected_paths: list[str] | None = None,
        options: TaskOptions | None = None,
    ) -> dict[str, Any]:
        """Validate a candidate and issue a short-lived shared-risk token."""
        prepared = self._prepare_task(
            surface=surface,
            source_path=source_path,
            selected_paths=selected_paths,
            options=options,
        )
        risk = self._registry.scheduling_risk(
            task_type=prepared.surface,
            group_capacities=prepared.group_capacities,
        )
        if bool(risk["surface_busy"]):
            raise TaskConflictError(
                "同类翻译已有任务正在进行（包括已暂停和正在停止的任务），请待其结束后再开始。",
                reason="surface_busy",
            )
        response: dict[str, Any] = {
            "requires_confirmation": bool(risk["shared_groups"]),
            "risk": self._risk_payload(prepared, risk),
            "candidate_snapshot": _json_safe(prepared.task_snapshot),
        }
        if response["requires_confirmation"]:
            token = uuid.uuid4().hex
            with self._lock:
                self._purge_expired_tokens_locked()
                self._confirmation_tokens[token] = ConfirmationToken(
                    token=token,
                    prepared=prepared,
                    registry_revision=int(risk["revision"]),
                    expires_at=time.time() + 120,
                )
            response["confirmation_token"] = token
        return response

    def _task_settings(self) -> AppSettings:
        """任务用的设置副本。读不了设置文件就拒绝：默认设置里没有模型，会错报「尚未填写模型名称」。"""
        settings = self._settings_loader()
        refuse_unread_settings(settings)
        return settings.model_copy(deep=True)

    def saved_request_defaults(self, surface: str, *, target_lang: str | None = None) -> dict[str, Any]:
        """What the page's workspace would fill into a start request (``apply_saved_defaults``)."""
        spec = get_surface(surface)
        settings = self._task_settings()
        activate_translation_surface(settings, spec.key)
        target = _apply_target_lang(settings, spec, target_lang)
        return spec.saved_request_defaults(settings, target_lang=target)

    def saved_scan_defaults(
        self,
        surface: str,
        *,
        source_lang: str | None = None,
        target_lang: str | None = None,
    ) -> dict[str, Any]:
        """What the page's workspace would fill into a scan request (``apply_saved_defaults``)."""
        spec = get_surface(surface)
        settings = self._task_settings()
        activate_translation_surface(settings, spec.key)
        target = _apply_target_lang(settings, spec, target_lang)
        source = (
            source_lang
            if source_lang is not None
            else str(surface_setting(settings, spec.key, "source_lang", "auto") or "auto")
        )
        return spec.saved_scan_defaults(settings, source_lang=source, target_lang=target)

    def _raise_if_shutting_down(self) -> None:
        if self._shutdown.is_set():
            raise TaskConflictError("应用正在关闭，请重新打开后再操作。", reason="shutting_down")

    def start_task(
        self,
        *,
        surface: TaskSurface,
        source_path: str = "",
        selected_paths: list[str] | None = None,
        options: TaskOptions | None = None,
        confirmation_token: str | None = None,
    ) -> dict[str, Any]:
        self._raise_if_shutting_down()
        prepared = self._prepare_task(
            surface=surface,
            source_path=source_path,
            selected_paths=selected_paths,
            options=options,
        )
        expected_revision: int | None = None
        if confirmation_token:
            with self._lock:
                self._purge_expired_tokens_locked()
                token = self._confirmation_tokens.pop(str(confirmation_token), None)
            if token is None:
                raise TaskConflictError(
                    "本次确认已过期，请重新点击开始。",
                    reason="expired_or_consumed",
                )
            if token.prepared.fingerprint != prepared.fingerprint:
                raise TaskConflictError(
                    "确认后任务设置已更改，请重新点击开始。",
                    reason="stale",
                )
            expected_revision = token.registry_revision
        else:
            risk = self._registry.scheduling_risk(
                task_type=prepared.surface,
                group_capacities=prepared.group_capacities,
            )
            if bool(risk["surface_busy"]):
                raise TaskConflictError("同类翻译已有任务正在进行，请待其结束后再开始。", reason="surface_busy")
            if risk["shared_groups"]:
                raise TaskConflictError(
                    "此任务将与正在运行的任务共用同一条模型连接，请确认后再开始。",
                    reason="confirmation_required",
                )
            expected_revision = int(risk["revision"])
        return self._start_prepared(prepared, expected_revision=expected_revision)

    def start_batch(
        self,
        items: list[tuple[TaskSurface, str, list[str], TaskOptions]],
        *,
        allow_shared: bool = False,
    ) -> dict[str, Any]:
        """「翻译」页拖入混合文件夹后的「全部开始」：几种类型一起开始，写进同一个输出文件夹。

        每种类型的设置都是它自己页面上的（请求里各带各的），这里只做三件事：开始前看一眼
        会不会和这一批之外正在跑的任务共用连接（要确认）；建一个共用的输出文件夹；逐个
        准备并开始——逐个是为了「分散到不同连接」打开时，后开始的能看到前面已经占了哪条。
        同一批内部共用连接不再问：同一条连接上的总并发由调度器封顶（见 FairApiGroupScheduler）。
        某一类没能开始不影响其他类，结果里列出原因。
        """
        self._raise_if_shutting_down()
        if not items:
            raise TaskInputError("没有要开始的翻译。")
        seen: set[str] = set()
        for surface, _, _, _ in items:
            key = get_surface(surface).key
            if key in seen:
                raise TaskInputError("同一批里同一种类型只能有一个任务。")
            seen.add(key)
        roots: list[Path] = []
        for surface, source_path, _, _ in items:
            normalized = str(normalize_user_path(str(source_path or "")) or "").strip()
            if not normalized:
                raise TaskInputError("请先选择要翻译的文件或文件夹。")
            source = Path(normalized).expanduser().resolve()
            roots.append(source if source.is_dir() else source.parent)
        share_batch_output = True
        external_owners: list[str] = []
        for surface, _, _, options in items:
            spec = get_surface(surface)
            settings = self._task_settings()
            activate_translation_surface(settings, spec.key)
            _apply_target_lang(settings, spec, options.target_lang)
            if surface_output_mode(settings, spec.key) != bilingual_writer.OUTPUT_MODE_TASK_FOLDER:
                share_batch_output = False
            context = task_api_context_for_page(
                settings, spec.page_key, busy_connection_ids=self._busy_connection_ids()
            )
            risk = self._registry.scheduling_risk(
                task_type=spec.key,
                group_capacities=dict(getattr(context, "group_concurrency", {}) or {}),
            )
            if bool(risk["surface_busy"]):
                raise TaskConflictError(
                    "同类翻译已有任务正在进行，请待其结束后再开始。", reason="surface_busy"
                )
            for shared in risk["shared_groups"]:
                external_owners.extend(str(key) for key in shared.get("active_owner_keys") or ())
        if external_owners and not allow_shared:
            with self._lock:
                labels = sorted(
                    {
                        get_surface(task.surface).owner_label(task.task_snapshot)
                        for key, task in self._tasks.items()
                        if key in set(external_owners)
                    }
                )
            return {"requires_confirmation": True, "shared_with": labels}

        output_dir: Path | None = None
        if share_batch_output:
            common = Path(os.path.commonpath([str(root) for root in roots]))
            output_dir = bilingual_writer.resolve_output_directory(
                common,
                output_mode=bilingual_writer.OUTPUT_MODE_TASK_FOLDER,
            ).output_dir
        started: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        batch_context = BatchTermContext(
            batch_id=uuid.uuid4().hex,
            output_dir=str(output_dir) if output_dir is not None else "",
        )
        for surface, source_path, selected_paths, options in items:
            try:
                prepared = self._prepare_task(
                    surface=surface,
                    source_path=source_path,
                    selected_paths=selected_paths,
                    options=replace(
                        options,
                        batch_output_dir=str(output_dir) if output_dir is not None else "",
                    ),
                )
                started.append(
                    self._start_prepared(
                        prepared,
                        expected_revision=None,
                        batch_context=batch_context,
                    )
                )
            except (TaskInputError, TaskConflictError) as exc:
                failed.append(
                    {
                        "surface": get_surface(surface).key,
                        "message": str(exc),
                        "reason": str(getattr(exc, "reason", "") or ""),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - 一类出意外不拖累其他类
                logger.exception(f"[批量] {surface} 未能开始")
                failed.append(
                    {
                        "surface": get_surface(surface).key,
                        "message": user_facing_reason(exc, fallback="任务因意外问题未能启动，请重试。"),
                        "reason": "",
                    }
                )
        if not started and output_dir is not None:
            try:
                output_dir.rmdir()
            except OSError:
                pass
        return {
            "requires_confirmation": False,
            "output_dir": str(output_dir) if started and output_dir is not None else "",
            "tasks": started,
            "failed": failed,
        }

    def _prepare_task(
        self,
        *,
        surface: TaskSurface,
        source_path: str,
        selected_paths: list[str] | None,
        options: TaskOptions | None,
    ) -> PreparedTask:
        spec = get_surface(surface)
        normalized_surface = spec.key
        source_path = str(normalize_user_path(str(source_path or "")) or "")
        selected_paths = [
            str(normalize_user_path(str(path)))
            for path in (selected_paths or [])
            if str(path or "").strip()
        ]
        selected_options = options or TaskOptions()
        option_paths = {
            "resume_output_dir": normalize_user_path(selected_options.resume_output_dir),
            "cad_output_dir": normalize_user_path(selected_options.cad_output_dir),
            "cad_glossary_path": normalize_user_path(selected_options.cad_glossary_path),
        }
        if any(option_paths[key] != getattr(selected_options, key) for key in option_paths):
            selected_options = replace(selected_options, **option_paths)
        if selected_options.batch_output_dir:
            # 只认批量接口建的那个文件夹：已存在、名字带「_翻译输出_」。不让请求把结果写到任意目录。
            batch_dir = Path(str(normalize_user_path(selected_options.batch_output_dir))).expanduser().resolve()
            if not batch_dir.is_dir() or not is_generated_output_dir_name(batch_dir.name):
                raise TaskInputError("这一批的输出文件夹不可用，请重新开始。")
            selected_options = replace(selected_options, batch_output_dir=str(batch_dir))
        settings = self._task_settings()
        activate_translation_surface(settings, normalized_surface)

        if not spec.requires_source:
            lang_pair = str(selected_options.lang_pair or source_path or "").strip()
            if "-" not in lang_pair or not all(part.strip() for part in lang_pair.split("-", 1)):
                raise TaskInputError("请先选择要清洗的语言方向。")
            tm_manager.init_db()
            context = task_api_context_for_page(
                settings,
                spec.page_key,
                busy_connection_ids=self._busy_connection_ids(),
            )
            tm_job = (
                selected_options.tm_job
                if selected_options.tm_job in ("conflicts", "checkup")
                else "clean"
            )
            # 冲突裁决会直接改自动保存、未固定的条目（可撤销）；清洗和体检只出建议。
            tm_mode = {
                "conflicts": {"mode": "conflict_judge", "writes_on_start": True},
                "checkup": {
                    "mode": "checkup",
                    "writes_on_start": False,
                    "include_manual": bool(selected_options.tm_include_manual),
                    "only_new": bool(selected_options.tm_only_new),
                },
            }.get(tm_job, {"mode": "suggestion_only", "writes_on_start": False})
            task_snapshot: dict[str, object] = {
                "surface": normalized_surface,
                "lang_pair": lang_pair,
                "tm": tm_mode,
                "selected_file_count": 0,
                "connections": self._connection_summaries(context),
            }
            return self._prepared_from_context(
                surface=normalized_surface,
                source_path="",
                source_label=f"语言对 {lang_pair}"
                + {"conflicts": " · 冲突判断", "checkup": " · 体检"}.get(tm_job, ""),
                files=[],
                settings=settings,
                options=TaskOptions(
                    **{**selected_options.__dict__, "lang_pair": lang_pair, "tm_job": tm_job}
                ),
                source_lang="",
                task_snapshot=task_snapshot,
                context=context,
            )

        if not str(source_path or "").strip():
            # Path("").resolve() is the process cwd; never scan that.
            raise TaskInputError("请先选择要翻译的文件或文件夹。")
        root = Path(source_path).expanduser().resolve()
        if not root.exists():
            raise TaskInputError(f"找不到「{root.name or root}」，可能已被移动或删除。")
        # 没有自己源语言设置的页面（PDF：按每页识别原文语种）是自动识别。以前退回全局的
        # source_lang（默认中文），任务详情就写成「中文 → 中文」。
        default_surface_source = surface_setting(
            settings, normalized_surface, "source_lang", "auto"
        )
        source_selection = normalize_source_selection(
            selected_options.source_lang
            if selected_options.source_lang is not None
            else default_surface_source
        )
        if source_selection is None:
            raise TaskInputError("源语言必须是内置语言或自动识别；自定义语言只能作为目标语言。")
        _apply_target_lang(settings, spec, selected_options.target_lang)

        selected = {
            str(Path(path).expanduser().resolve())
            for path in (selected_paths or [])
            if str(path or "").strip()
        }
        # 跨文件夹多选/拖入：界面把第一个文件的上级目录当来源，其他文件夹里的文件不在
        # 它下面，只重扫这一个根再按 selected_paths 收窄，它们就被无声丢掉了。不在根下
        # 的那几个各扫一次补进来。来源根不换：换成共同上级会让窗口重载后的找回去扫整个
        # 主目录甚至整块盘、输出文件夹也跟着挪过去，跨盘符时还根本算不出共同上级。
        # 根外的文件译文按文件名放在输出文件夹顶层；同名的各放进来源文件夹名的子文件夹
        # （core/source_layout.py，#288），不再拦下。
        outside = sorted(
            path for path in selected if not _path_is_within(Path(path), root)
        )
        scan_roots = [root, *(Path(path) for path in outside)]
        files = []
        seen_files: set[str] = set()
        for scan_root in scan_roots:
            if spec.scan_honours_selection:
                found = self._scan(
                    scan_root,
                    normalized_surface,
                    selected_options,
                    selected_paths=selected if selected else None,
                )
            else:
                # Keep the established call shape for other surfaces; tests and
                # integrations may provide a narrow scan adapter for them.
                found = self._scan(scan_root, normalized_surface, selected_options)
            if not outside:
                files.extend(found)
                continue
            for item in found:
                key = str(Path(item.path).expanduser().resolve())
                if key not in seen_files:
                    seen_files.add(key)
                    files.append(item)
        if selected:
            files = [
                item
                for item in files
                if str(Path(item.path).expanduser().resolve()) in selected
            ]
        if not files:
            logger.info(f"[任务] 没有找到可翻译的 {normalized_surface} 文件：{root}")
            raise TaskInputError("未找到可翻译的文件，请选择其他文件或文件夹，或检查文件格式。")
        self._validate_preflight(
            normalized_surface, files=files, settings=settings, options=selected_options
        )
        if spec.uses_translation_memory:
            tm_manager.init_db()

        context = task_api_context_for_page(
            settings,
            spec.page_key,
            busy_connection_ids=self._busy_connection_ids(),
        )
        prompt_source = "|".join(
            (
                core_prompt_for(settings, normalized_surface, spec.default_prompt),
                str(surface_setting(settings, normalized_surface, "smart_context", "")),
                str(surface_setting(settings, normalized_surface, "domain_preset", "") or ""),
                str(
                    surface_setting(settings, normalized_surface, "domain_custom_prompts", {})
                    or {}
                ),
            )
        )
        task_snapshot = {
            "surface": normalized_surface,
            "source_lang": source_selection,
            "target_lang": (
                settings.pdf.target_lang
                if spec.target_lang_setting == "pdf"
                else settings.target_lang
            ),
            "domain_preset": (
                surface_setting(settings, normalized_surface, "domain_preset", "")
                if spec.domain_preset_in_snapshot
                else ""
            ),
            "smart_context": (
                bool(surface_setting(settings, normalized_surface, "smart_context", True))
                if spec.domain_preset_in_snapshot
                else None
            ),
            "prompt_signature": hashlib.sha256(prompt_source.encode("utf-8")).hexdigest()[:12],
            "connections": self._connection_summaries(context),
        }
        task_snapshot.update(
            spec.snapshot(settings=settings, files=files, options=selected_options)
        )
        return self._prepared_from_context(
            surface=normalized_surface,
            source_path=str(root),
            source_label=_selected_files_label(files),
            files=files,
            settings=settings,
            options=selected_options,
            source_lang=source_selection,
            task_snapshot=task_snapshot,
            context=context,
        )

    def _prepared_from_context(
        self,
        *,
        surface: TaskSurface,
        source_path: str,
        source_label: str,
        files: list[Any],
        settings: AppSettings,
        options: TaskOptions,
        source_lang: str,
        task_snapshot: dict[str, object],
        context: Any,
    ) -> PreparedTask:
        role_groups = dict(getattr(context, "role_groups", {}) or {})
        group_capacities = dict(getattr(context, "group_concurrency", {}) or {})
        if not group_capacities:
            groups = tuple(getattr(context, "api_groups", ()) or ())
            group_capacities = {group: 1 for group in groups}
        # A configuration that cannot identify a connection must never be
        # silently considered independent of all other unknown connections.
        if not group_capacities:
            group_capacities = {("unknown", "connection"): 1}
        fingerprint_payload = {
            "surface": surface,
            "snapshot": task_snapshot,
            "models": dict(getattr(context, "model_snapshot", {}) or {}),
            "groups": sorted((repr(key), value) for key, value in group_capacities.items()),
            "options": {
                "untranslated_only": options.untranslated_only,
                "protect_front_matter": options.protect_front_matter,
                "translate_headers_footers": options.translate_headers_footers,
                "allow_xls_fallback": options.allow_xls_fallback,
                "allow_doc_fallback": options.allow_doc_fallback,
                "include_images": options.include_images,
                "source_lang": source_lang,
                "target_lang": options.target_lang,
                "lang_pair": options.lang_pair,
                # 续译任务和全量任务即使源相同也不算重复提交；指纹整体会被
                # sha256 掉，这里的路径不会以明文进历史。
                "resume_output_dir": options.resume_output_dir,
            },
        }
        if files:
            extras = get_surface(surface).fingerprint_extras(files=files, options=options)
            if extras:
                fingerprint_payload["surface_extras"] = extras
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        return PreparedTask(
            surface=surface,
            source_path=source_path,
            source_label=source_label,
            files=files,
            settings=settings,
            options=options,
            source_lang=source_lang,
            task_snapshot=task_snapshot,
            model_snapshot=dict(getattr(context, "model_snapshot", {}) or {}),
            key_overrides=dict(getattr(context, "key_overrides", {}) or {}),
            role_groups=role_groups,
            group_capacities=group_capacities,
            fingerprint=fingerprint,
            connection_chains={
                role: tuple(chain)
                for role, chain in dict(
                    getattr(context, "role_connection_chains", {}) or {}
                ).items()
            },
            group_starts={
                group: start
                for group, start in dict(getattr(context, "group_starts", {}) or {}).items()
                if group in group_capacities
            },
            group_lane_caps={
                group: dict(caps)
                for group, caps in dict(getattr(context, "group_lane_caps", {}) or {}).items()
                if group in group_capacities
            },
        )

    def _start_prepared(
        self,
        prepared: PreparedTask,
        *,
        expected_revision: int | None,
        batch_context: BatchTermContext | None = None,
    ) -> dict[str, Any]:
        task_id = uuid.uuid4().hex
        spec = get_surface(prepared.surface)
        owner_label = spec.owner_label(prepared.task_snapshot)
        attempted = self._registry.reserve_task(
            owner_key=task_id,
            owner_label=owner_label,
            task_type=prepared.surface,
            group_capacities=prepared.group_capacities,
            expected_revision=expected_revision,
            group_starts=prepared.group_starts,
            group_lane_caps=prepared.group_lane_caps,
        )
        if attempted.lease is None:
            reason = attempted.reason or "conflict"
            messages = {
                "surface_busy": "同类翻译已有任务正在进行，请待其结束后再开始。",
                "stale": "确认后正在运行的任务发生了变化，请重新点击开始。",
            }
            raise TaskConflictError(
                messages.get(reason, "任务未能开始，请稍后重新点击开始。"), reason=reason
            )
        lease = attempted.lease
        # 「我的规则」在任务开始时取定（之后改规则不影响这次任务），随任务线程走（core.user_rules.active）。
        rule_session = (
            _start_rule_session(
                prepared.settings,
                prepared.surface,
                prepared.options,
                file_paths=[getattr(item, "path", "") for item in prepared.files],
            )
            if spec.requires_source
            else None
        )
        rules_token = activate_rules(rule_session)
        batch_token = activate_batch_context(batch_context)
        batch_file_paths = [getattr(item, "path", "") for item in prepared.files]
        if batch_context is not None:
            bind_batch_context(batch_context, task_id=task_id, file_paths=batch_file_paths)
        try:
            api_schedulers = _role_schedulers(lease, prepared.role_groups)
            if not spec.requires_source:
                runner = self._build_clean_runner(
                    lang_pair=str(prepared.options.lang_pair or ""),
                    job=str(prepared.options.tm_job or "clean"),
                    include_manual=bool(prepared.options.tm_include_manual),
                    only_new=bool(prepared.options.tm_only_new),
                    settings=prepared.settings,
                    key_overrides=prepared.key_overrides,
                    api_scheduler=api_schedulers.get("cleaner"),
                )
            else:
                source = Path(prepared.source_path)
                runner = self._build_runner(
                    surface=prepared.surface,
                    files=prepared.files,
                    settings=prepared.settings,
                    source_root=source if source.is_dir() else source.parent,
                    options=prepared.options,
                    source_lang=prepared.source_lang,
                    key_overrides=prepared.key_overrides,
                    api_schedulers=api_schedulers,
                    connection_chains=prepared.connection_chains,
                )
            self._attach_review_recorder(task_id, prepared, runner)
            task = ApiTask(
                task_id=task_id,
                surface=prepared.surface,
                source_path=prepared.source_path,
                source_label=prepared.source_label,
                runner=runner,
                lease=lease,
                created_at=time.time(),
                model_snapshot=prepared.model_snapshot,
                role_groups=prepared.role_groups,
                group_capacities=dict(prepared.group_capacities),
                group_starts=dict(prepared.group_starts),
                group_lane_caps=dict(prepared.group_lane_caps),
                task_snapshot=prepared.task_snapshot,
                batch_output_dir=str(prepared.options.batch_output_dir or ""),
                batch_context=batch_context,
                user_rules=rule_session,
            )
            source = Path(prepared.source_path)
            source_root = source if source.is_dir() else source.parent
            layout = SourceLayout(
                [item.path for item in prepared.files if getattr(item, "path", None) is not None],
                source_root,
            )
            reporter = getattr(runner, "_file_progress", None)
            for item in prepared.files:
                if getattr(item, "path", None) is None:
                    continue
                # 和运行器用同一份编号，不各看一次磁盘。
                file_id = reporter.file_id(item.path) if isinstance(reporter, FileProgressReporter) else ""
                entry = file_progress_entry(item, source_root, layout, file_id)
                task.file_progress[entry["file_id"]] = entry
                task.file_sources[entry["file_id"]] = str(item.path)
            if isinstance(runner, BaseTaskRunner):
                runner.prepare_start()
            with self._lock:
                self._raise_if_shutting_down()
                self._raise_if_maintenance_active()
                self._tasks[task_id] = task
            self._append_event(
                task,
                "start",
                {
                    "state": "running",
                    "model_snapshot": task.model_snapshot,
                    "task_snapshot": task.task_snapshot,
                },
            )
            # stop_task 和 begin_shutdown 在同一把锁下记录停止。这里只启动线程，
            # 不等线程结束；停止抢先时没有消息泵，直接走正常的停止结算。
            with task.condition:
                cancelled = task.terminal or task.stop_requested or self._shutdown.is_set()
                if not cancelled:
                    runner.start()
            if cancelled:
                self._handle_message(task, StoppedMsg(message="任务已停止"))
                return self.task_status(task_id)
            threading.Thread(
                target=self._pump_runner,
                args=(task,),
                daemon=True,
                name=f"api-task-{task_id[:8]}",
            ).start()
            return self.task_status(task_id)
        except Exception as exc:
            if batch_context is not None:
                unbind_batch_context(task_id=task_id, file_paths=batch_file_paths)
            lease.release()
            with self._lock:
                task = self._tasks.pop(task_id, None)
            if task is not None:
                # The "start" event has already been persisted with
                # state="running"; leave a terminal record instead of a ghost
                # forever-running task in the history.
                with task.condition:
                    failure_result = self._complete_file_progress(
                        task,
                        {
                            "message": user_facing_reason(
                                exc, fallback="任务因意外问题未能启动，请重试。"
                            )
                        },
                        "error",
                    )
                    task.state = "error"
                    task.terminal = True
                    task.updated_at = time.time()
                    task.result = _sanitize_task_data(failure_result)
                    # Terminal flag and terminal event must be visible together.
                    self._append_event(task, "error", task.result)
            raise
        finally:
            deactivate_batch_context(batch_token)
            deactivate_rules(rules_token)

    def _batch_dir_in_use(self, task: ApiTask) -> bool:
        if not task.batch_output_dir:
            return False
        with self._lock:
            return any(
                other is not task and not other.terminal and other.batch_output_dir == task.batch_output_dir
                for other in self._tasks.values()
            )

    def _build_clean_runner(self, **kwargs: Any) -> Runner:
        return TmCleaningTaskRunner(**kwargs)

    def _busy_connection_ids(self) -> frozenset[str]:
        """Return the pool entries active tasks are already running on.

        Read from the frozen snapshots rather than from settings, so a task
        that started before the pool was edited still counts as occupying the
        connection it actually uses.
        """
        busy: set[str] = set()
        with self._lock:
            active = [task for task in self._tasks.values() if not task.terminal]
        for task in active:
            for snapshot in (task.model_snapshot or {}).values():
                if not isinstance(snapshot, dict):
                    continue
                connection_id = str(snapshot.get("pool_connection_id") or "").strip()
                if connection_id:
                    busy.add(connection_id)
        return frozenset(busy)

    def _connection_summaries(self, context: Any) -> list[dict[str, object]]:
        values: list[dict[str, object]] = []
        for role, snapshot in dict(getattr(context, "model_snapshot", {}) or {}).items():
            if not isinstance(snapshot, dict):
                continue
            values.append(
                {
                    "role": role,
                    "connection_id": str(snapshot.get("connection_id") or "unknown"),
                    "mode": str(snapshot.get("mode") or ""),
                    "provider": str(snapshot.get("provider") or ""),
                    "base_url": str(snapshot.get("base_url") or ""),
                    # Which configured entry this run took, so a finished task
                    # can still say which connection produced its output.
                    "pool_connection_id": str(snapshot.get("pool_connection_id") or ""),
                    "pool_connection_label": str(
                        snapshot.get("pool_connection_label") or ""
                    ),
                    "pool_connection_count": len(
                        list(snapshot.get("pool_connection_chain") or [])
                    ),
                    "throughput": _json_safe(snapshot.get("throughput") or {}),
                }
            )
        return values

    def _risk_payload(self, prepared: PreparedTask, risk: dict[str, object]) -> dict[str, object]:
        with self._lock:
            active_by_id = {
                task.task_id: task for task in self._tasks.values() if not task.terminal
            }
        shared_connections: list[dict[str, object]] = []
        for item in list(risk.get("shared_groups") or []):
            if not isinstance(item, dict):
                continue
            resource = item.get("resource")
            roles = [role for role, group in prepared.role_groups.items() if group == resource]
            matching = [
                snapshot
                for role, snapshot in prepared.model_snapshot.items()
                if role in roles and isinstance(snapshot, dict)
            ]
            snapshot = matching[0] if matching else {}
            shared_connections.append(
                {
                    "connection_id": str(snapshot.get("connection_id") or "unknown"),
                    "summary": {
                        "mode": str(snapshot.get("mode") or "unknown"),
                        "provider": str(snapshot.get("provider") or "unknown"),
                        "base_url": str(snapshot.get("base_url") or ""),
                    },
                    "roles": roles,
                    "active_concurrency": int(item.get("active_capacity") or 0),
                    "candidate_concurrency": int(item.get("candidate_capacity") or 0),
                    "total_potential_concurrency": int(item.get("total_potential_capacity") or 0),
                }
            )
        active_tasks = [
            {
                "task_id": task.task_id,
                "surface": task.surface,
                "state": task.state,
                "source_label": task.source_label,
                "frozen_connections": task.task_snapshot.get("connections", []),
            }
            for task in active_by_id.values()
        ]
        return {
            "active_tasks": active_tasks,
            "shared_connections": shared_connections,
            "warnings": (
                ["两个任务共用同一条模型连接，可能出现变慢、排队或超时，且均会计费。"]
                if shared_connections
                else []
            ),
        }

    def _purge_expired_tokens_locked(self) -> None:
        now = time.time()
        self._confirmation_tokens = {
            token: value
            for token, value in self._confirmation_tokens.items()
            if value.expires_at > now
        }

    def task_status(self, task_id: str) -> dict[str, Any]:
        try:
            task = self._get_task(task_id)
        except TaskNotFoundError:
            # The in-memory record of a long-finished task is dropped to bound
            # memory; its persisted summary still answers the task center.
            record = self._history_record(task_id)
            if record is None:
                raise
            return record
        with task.condition:
            return self._status_payload(task, include_result=True)

    def task_source(self, task_id: str) -> dict[str, Any]:
        """Return the source location of a task still held by this sidecar.

        Task-center payloads and history never carry source paths.  The
        workspace keeps them in window memory instead, which a reload of the
        window loses: re-adopting a running or paused task then showed an
        empty source bar and "this task kept no source path".  Only live
        in-memory tasks answer here; nothing is read from or written to
        history, so persisted records stay path-free.
        """
        task = self._get_task(task_id)
        with task.condition:
            return {
                "task_id": task.task_id,
                "surface": task.surface,
                "source_path": task.source_path,
                "files": [
                    {"file_id": file_id, "path": path}
                    for file_id, path in task.file_sources.items()
                ],
            }

    def _history_record(self, task_id: str) -> dict[str, Any] | None:
        wanted = str(task_id or "")
        with self._pending_history_lock:
            pending = self._pending_history.get(wanted)
            if pending is not None:
                return dict(pending)
        try:
            return self._history.get(wanted)
        except OSError as exc:
            raise TaskHistoryError(_ARCHIVE_BUSY) from exc

    def _status_payload(self, task: ApiTask, *, include_result: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "task_id": task.task_id,
            "surface": task.surface,
            # Source paths are never exposed through task-center APIs.  The
            # UI receives an anonymous count/label and can use output refs for
            # local operations after completion.
            "source_label": task.source_label,
            "state": task.state,
            "terminal": task.terminal,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "model_snapshot": task.model_snapshot,
            "live_connections": {role: dict(item) for role, item in task.live_connections.items()},
            "task_snapshot": task.task_snapshot,
            "logs": list(task.logs),
            "file_progress": {
                "revision": max((entry.get("revision", 0) for entry in task.file_progress.values()), default=0),
                "files": list(task.file_progress.values()),
            },
            "progress": dict(task.progress),
            "stop_requested": task.stop_requested,
        }
        if include_result:
            result = _sanitize_task_data(task.result or {})
            if isinstance(result, dict):
                result["local_operations"] = _local_operation_descriptors(result)
            payload["result"] = result
        return _sanitize_task_data(payload)

    def _history_snapshot(self, task: ApiTask) -> tuple[int, dict[str, Any]]:
        """Called under task.condition. Keep ordering metadata out of the public record."""
        record = self._status_payload(task, include_result=True)
        task.history_version = next(self._history_versions)
        task.history_dirty = True
        return task.history_version, record

    def _history_current(self, task: ApiTask, version: int) -> bool:
        return not task.history_deleted and version == task.history_version and version > self._history_cleared_at

    def _write_task_history(self, task: ApiTask, version: int, record: dict[str, Any]) -> None:
        """History is optional bookkeeping, never a translation prerequisite."""
        failed = False
        # Serialize only history I/O and its retry cache. Never acquire a task
        # condition while holding this lock: event writers may already own it.
        with self._pending_history_lock:
            if not self._history_current(task, version):
                return
            self._pending_history.pop(task.task_id, None)
            try:
                self._history.upsert(record)
            except (TaskHistoryError, OSError):
                failed = True
                self._pending_history[task.task_id] = record
                while len(self._pending_history) > 200:
                    oldest = next(iter(self._pending_history))
                    self._pending_history.pop(oldest)
                    self._history_warning_tasks.discard(oldest)
                if task.task_id not in self._history_warning_tasks:
                    self._history_warning_tasks.add(task.task_id)
                    logger.warning("任务历史暂时无法保存；任务继续执行，结果保留在本次运行中。")
            else:
                self._history_warning_tasks.discard(task.task_id)
        with task.condition:
            if not self._history_current(task, version):
                return
            if failed:
                task.history_dirty = True
            else:
                task.last_persisted_at = time.time()
                task.last_persisted_state = _persisted_state_key(record)
                task.history_dirty = task.updated_at != record["updated_at"]

    def _retry_pending_history(self, key: str, record: dict[str, Any]) -> None:
        with self._pending_history_lock:
            # A successful newer write may have removed this snapshot while
            # flush was waiting, or a newer failed write may have replaced it.
            if self._pending_history.get(key) is not record:
                return
            try:
                self._history.upsert(record)
            except (TaskHistoryError, OSError):
                return
            self._pending_history.pop(key, None)
            self._history_warning_tasks.discard(key)

    def _persist_task(self, task: ApiTask) -> None:
        with task.condition:
            snapshot = self._history_snapshot(task)
        self._write_task_history(task, *snapshot)

    def list_tasks(self) -> dict[str, Any]:
        with self._lock:
            candidates = [task for task in self._tasks.values() if not task.terminal]
        active: list[dict[str, Any]] = []
        active_ids: set[str] = set()
        for task in candidates:
            with task.condition:
                if task.terminal:
                    continue
                payload = self._status_payload(task, include_result=False)
            tid = str(payload.get("task_id") or "")
            if tid and tid not in active_ids:
                active_ids.add(tid)
                active.append(payload)
        with self._pending_history_lock:
            unsaved = [dict(record) for record in self._pending_history.values() if record["terminal"]]
        recent = {
            str(record["task_id"]): record
            for record in self._history.records()
            if str(record.get("task_id") or "") not in active_ids
        }
        for record in unsaved:
            tid = str(record.get("task_id") or "")
            if tid and tid not in active_ids:
                recent[tid] = record
        # 任务列表每 4 秒轮询一次，界面上只用摘要；日志只在单个任务的状态里返回。
        # 以前每条记录都带整份日志，轮询报文随历史线性膨胀（审计 高-4）。
        recent_records = sorted(
            recent.values(), key=lambda record: record.get("updated_at", 0), reverse=True
        )  # 不截断：平时就是最近 200 条；归档写不进去时会多几条，那几条只有这里能给
        return {"active": [_without_logs(record) for record in active],
                "recent": [_without_logs(record) for record in recent_records],
                "active_work_count": self.active_task_count()}

    def archived_tasks(self, *, before: int | None = None, limit: int = 500) -> dict[str, Any]:
        """Older tasks for the task-center list: what a row shows, nothing only the detail pane needs."""
        try:
            records, following = self._history.archived(before=before, limit=limit)
        except OSError as exc:
            raise TaskHistoryError(_ARCHIVE_BUSY) from exc
        return {
            "tasks": [{key: value for key, value in record.items() if key not in _DETAIL_ONLY_FIELDS} for record in records],
            "next_before": following,
        }

    @contextmanager
    def maintenance_window(self) -> Generator[int, None, None]:
        """Hold off new work while a maintenance clean-up runs.

        Yields the number of active tasks seen at entry.  When it is 0 no task
        or page operation can register until the block exits, so the caller's
        "no active tasks" check stays true for the whole clean-up.
        """
        with self._lock:
            active = self.active_task_count()
            if not active:
                self._maintenance_holds += 1
        try:
            yield active
        finally:
            if not active:
                with self._lock:
                    self._maintenance_holds -= 1

    def _raise_if_maintenance_active(self) -> None:
        """Caller holds ``self._lock``."""
        if self._maintenance_holds:
            raise TaskConflictError(
                "正在清理本地数据，请稍候再开始。",
                reason="maintenance_active",
            )

    def _claim_page_operation(self, task: ApiTask) -> None:
        """Caller holds ``task.condition`` and ``self._lock``."""
        self._raise_if_maintenance_active()
        if task.history_deleted:
            raise TaskNotFoundError(task.task_id)
        task.rerun_active = True

    def _active_review_rewrites(self) -> set[str]:
        return self._detached_rewrites.union(*(source() for source in self.review_rewrite_sources))

    def active_task_count(self) -> int:
        """Count all work that can write data, including terminal page operations."""
        with self._lock:
            return sum(1 for task in self._tasks.values() if not task.terminal or task.rerun_active)

    def active_surfaces(self) -> frozenset[str]:
        """Keys of the types with a task still running or paused (an extension cannot be replaced then)."""
        with self._lock:
            return frozenset(task.surface for task in self._tasks.values() if not task.terminal or task.rerun_active)

    def clear_history(self) -> int:
        """Clear persisted task summaries, and the review data stored for them, once the caller enforced its guard."""
        with review_cleanup.DATA_LOCK, self._reopen_lock:
            if self._active_review_rewrites():
                raise TaskConflictError(
                    "仍有任务正在进行，请待其结束后再清理。", reason="active_tasks_block_task_history",
                )
            try:
                listed, complete = self._history.ids_to_clear()
            except OSError as exc:  # 只是暂时读不了：什么都不动，不然认不出的任务会留下复核数据
                raise TaskHistoryError(_ARCHIVE_BUSY) from exc
            if not complete:
                logger.warning("任务历史有一部分读不出来，认不出的那些任务，清空后复核数据可能会留下。")
            with self._lock:
                listed.update(self._tasks)
            with self._pending_history_lock:
                listed.update(self._pending_history)
            for task_id in listed:
                self._settle_review_data(task_id)
            marked = {task_id for task_id in listed if review_cleanup.mark(task_id)}
            removed = self._clear_records()
            for task_id in marked.union(review_cleanup.marked()):  # 上次没删完的也再试一次
                review_cleanup.remove(task_id)
            return removed

    def _clear_records(self) -> int:
        """Caller holds ``DATA_LOCK`` and ``self._reopen_lock``."""
        try:
            with self._pending_history_lock:
                removed = self._history.clear()
                self._history_cleared_at = next(self._history_versions)
                self._pending_history.clear()
                self._history_warning_tasks.clear()
        except OSError as exc:
            self._unmark_listed()
            raise TaskHistoryError("任务历史无法写入，暂时无法清空记录。") from exc
        except TaskHistoryError:
            self._unmark_listed()
            raise
        with self._lock:
            # 和删单条一样：已结束的任务也从内存里拿掉，晚到的保存和单页操作不会让它又长出来。
            for task in [task for task in self._tasks.values() if task.terminal]:
                task.history_deleted = True
                del self._tasks[task.task_id]
        return removed

    def reset_review_data(self) -> bool:
        """Full reset: the review data of every task, listed or not, and the shared edit history.

        False: a file is in use, or an unfinished redraw cannot be undone yet. The next start deletes the rest.
        """
        with review_cleanup.DATA_LOCK, self._reopen_lock:
            if self._active_review_rewrites():
                raise TaskConflictError(
                    "仍有任务正在进行，请待其结束后再清理。", reason="active_tasks_block_reset_full",
                )
            self._clear_records()  # 先清历史：清不掉就停在这里，一个标记都还没放
            try:
                return review_cleanup.remove_all()
            except OSError as exc:  # 历史已经清了，别的照样要重置完
                logger.warning(f"完整重置：复核目录读不了，复核数据没有清：{exc!r}")
                return False

    def clear_review_data(self) -> bool:
        """Maintenance page: the review data of every task. Task records and outputs stay.

        False: something is still in use. The next start deletes the rest.
        """
        with review_cleanup.DATA_LOCK, self._reopen_lock:
            if self._active_review_rewrites():
                raise TaskConflictError(
                    "仍有任务正在进行，请待其结束后再清理。", reason="active_tasks_block_review_data",
                )
            try:
                return review_cleanup.remove_all(review_cleanup.CLEAR_MARKER)
            except OSError as exc:
                logger.warning(f"复核目录读不了，复核数据没有清：{exc!r}")
                raise TaskConflictError(
                    "复核数据没有清空：存放的文件夹暂时读不了。请稍后再试。", reason="review_data_unreadable",
                ) from exc

    def _listed_task_ids(self) -> set[str]:
        with self._lock:
            listed = set(self._tasks)
        with self._pending_history_lock:
            try:
                listed.update(self._history.task_ids())
            except OSError as exc:
                raise TaskHistoryError(_ARCHIVE_BUSY) from exc
            listed.update(self._pending_history)
        return listed

    @staticmethod
    def _settle_review_data(task_id: str) -> None:
        try:
            review_cleanup.settle(task_id)
        except OSError as exc:
            logger.warning(f"任务 {task_id} 上次没做完的数字重画恢复不了，记录和复核数据都不删：{exc!r}")
            raise TaskConflictError(
                "上次没写完的文件还没恢复，可能正被其他程序打开。请关闭输出的 PDF 后再试。",
                reason="page_rerun_active",
            ) from exc

    def _unmark_listed(self) -> list[str]:
        """Take the mark off every task whose record is still there. Returns the marked ones whose record is gone."""
        marked = review_cleanup.marked()
        if not marked:
            return []
        # 前后各查一次：中间那次读取恰好失败时，不能把读出来的空表当成「都删了」。
        before = self._history.health_status(recover=False)["state"]
        try:
            listed = self._history.task_ids(recover=False)
        except OSError:
            return []
        if "unreadable" in (before, self._history.health_status(recover=False)["state"]):
            return []  # 分不清哪些还在：标记留着，下次启动再看
        for task_id in listed.intersection(marked):
            review_cleanup.unmark(task_id)
        return [task_id for task_id in marked if task_id not in listed]

    def resume_review_cleanup(self) -> None:
        """At start-up, finish deleting review data that was in use, or whose deletion a killed process left half done."""
        with review_cleanup.DATA_LOCK:
            for task_id in self._unmark_listed():
                review_cleanup.remove(task_id)
            review_cleanup.resume_clear()
            review_cleanup.finish_shared()

    def delete_task_record(self, task_id: str) -> dict[str, Any]:
        """删除单条任务记录，连同软件为它存的复核数据（core/review_edit/cleanup.py）。

        已经生成的译文、报告和诊断包都不属于这里，任何情况下都不删。
        运行中的任务不能删——它的记录还在被事件流改写，删掉只会在下一个事件里重新长出来。
        """
        with review_cleanup.DATA_LOCK, self._reopen_lock:
            return self._delete_task_record(str(task_id or "").strip())

    def _delete_task_record(self, key: str) -> dict[str, Any]:
        with self._lock:
            live = self._tasks.get(key)
            if live is not None and not live.terminal:
                raise TaskConflictError(
                    "任务仍在运行，请先停止，再删除这条记录。",
                    reason="task_active",
                )
            if live is not None and live.rerun_active:
                # Terminal, but still writing: the rerun, restore or review rewrite
                # rebuilds the output file and the report under this record.
                if live.rerun_kind == "review_rewrite":
                    message = "此任务正在按修改更新译文，请待其完成后再删除此记录。"
                elif live.rerun_kind == "restore":
                    message = "此任务正在将一页切换回上一版，请稍候几秒再删除此记录。"
                else:
                    message = "此任务正在重新生成某一页，请待其完成后再删除此记录。"
                raise TaskConflictError(
                    message,
                    reason="page_rerun_active",
                )
            if key in self._active_review_rewrites():
                raise TaskConflictError(
                    "此任务正在按修改更新译文，请待其完成后再删除此记录。", reason="review_rewrite_active",
                )
            if live is not None:
                live.history_deleted = True  # 从这里起不能再开始单页操作
        marked = False
        try:
            self._settle_review_data(key)
            listed = self._listed_task_ids()
            # 没有这条记录就是 404，同名目录是以前留下的，不碰。
            marked = key in listed and review_cleanup.mark(key, listed - {key})
            removed_from_history, removed_from_pending = self._remove_history_record(key)
        except BaseException:
            if marked:
                self._unmark_listed()
            if live is not None:
                live.history_deleted = False
            raise
        with self._lock:
            removed_from_memory = self._tasks.pop(key, None) is not None or removed_from_pending
        if not removed_from_history and not removed_from_memory:
            raise TaskNotFoundError(key)
        return {
            "task_id": key,
            "removed_count": 1,
            "outputs_affected": False,
            "restart_required": False,
            "review_data_pending": marked and not review_cleanup.remove(key),
        }

    def _remove_history_record(self, key: str) -> tuple[bool, bool]:
        """Returns: removed from the file, removed from the unsaved ones."""
        # 其它任务可能仍在运行并写历史，先把内存里挂着的脏记录落盘，
        # 免得下面的整表重写把它们回退成更旧的版本。
        self.flush_history()
        # 一次加锁内读改写，历史文件不会出现「只剩一半」的中间态：以前是先 clear 再
        # 逐条 upsert 回填，整表 200 条就是 201 次落盘（实测约 0.4 秒），这段时间里
        # 别的任务写进来的记录要么被挤到表尾，要么直接丢失。
        try:
            with self._pending_history_lock:
                removed_from_history = self._history.remove(key)
                removed_from_pending = self._pending_history.pop(key, None) is not None
                self._history_warning_tasks.discard(key)
        except OSError as exc:
            raise TaskHistoryError("任务历史无法写入，暂时无法删除记录。") from exc
        return removed_from_history, removed_from_pending

    def task_results(self, task_id: str) -> dict[str, Any]:
        try:
            task = self._get_task(task_id)
        except TaskNotFoundError:
            record = self._history_record(task_id)
            if record is None:
                raise
            return record
        with task.condition:
            return self._status_payload(task, include_result=True)

    def mark_active_tasks_interrupted(self) -> list[str]:
        """Mark live sidecar state non-resumable before a hard restart."""
        with self._lock:
            tasks = [task for task in self._tasks.values() if not task.terminal]
        interrupted: list[str] = []
        for task in tasks:
            with task.condition:
                if task.terminal:
                    continue
                result = self._complete_file_progress(task, {
                    "message": "应用中途关闭，任务未完成。已生成的文件和报告仍保留在输出目录中，可重新开始翻译。",
                    "recovery": {"can_resume": False, "reason": "sidecar_restarted"},
                }, "interrupted")
                task.state = "interrupted"
                task.result = result
                self._archive_diagnostics(task)
                task.terminal = True
                task.updated_at = time.time()
                # Terminal flag and terminal event must become visible together.
                self._append_event(task, "interrupted", task.result)
            task.lease.release()
            self._retire_terminal_task(task)
            interrupted.append(task.task_id)
        return interrupted

    def stop_task(self, task_id: str) -> dict[str, Any]:
        task = self._get_task(task_id)
        with task.condition:
            if task.terminal:
                return self.task_status(task_id)
            task.state = "stopping"
            task.stop_requested = True
            self._append_event(task, "stopping", {"state": "stopping"})
        task.runner.stop()
        return self.task_status(task_id)

    def pause_task(self, task_id: str) -> dict[str, Any]:
        """Pause PDF page submission while its sidecar and snapshot remain alive."""
        task = self._get_task(task_id)
        if not get_surface(task.surface).can_pause:
            raise TaskInputError("此任务不支持暂停。")
        with task.condition:
            if task.terminal:
                return self.task_status(task_id)
            if not hasattr(task.runner, "pause"):
                raise TaskInputError("此任务不支持暂停。")
            if task.state == "paused":
                return self.task_status(task_id)
            if task.state != "running":
                raise TaskInputError("任务当前无法暂停。")
            # A surface that pauses at its next safe point (CAD: between
            # drawings or between request batches) keeps the intermediate
            # state visible until the runner acknowledges it.
            task.state = (
                "pausing" if get_surface(task.surface).pause_mode == "file_boundary" else "paused"
            )
            self._append_event(task, task.state, {"state": task.state})
        task.runner.pause()  # type: ignore[attr-defined]
        return self.task_status(task_id)

    def resume_task(self, task_id: str) -> dict[str, Any]:
        """Resume a same-sidecar PDF task with its frozen settings."""
        task = self._get_task(task_id)
        if not get_surface(task.surface).can_resume:
            raise TaskInputError("当前任务不支持继续。")
        with task.condition:
            if task.terminal:
                raise TaskInputError("任务已结束，无法继续。")
            if not hasattr(task.runner, "resume"):
                raise TaskInputError("当前任务不支持继续。")
            if task.state != "paused":
                raise TaskInputError("只有已暂停的任务可以继续。")
            task.state = "running"
            self._append_event(task, "resumed", {"state": "running"})
        task.runner.resume()  # type: ignore[attr-defined]
        return self.task_status(task_id)

    def end_paused_task(self, task_id: str) -> dict[str, Any]:
        """End an intentionally paused PDF task and retain its partial evidence."""
        task = self._get_task(task_id)
        if not get_surface(task.surface).can_end_paused:
            raise TaskInputError("此任务暂停后无法直接结束，请点击「停止」。")
        with task.condition:
            if task.terminal:
                return self.task_status(task_id)
            if task.state != "paused":
                raise TaskInputError("只有已暂停的任务可以结束。")
            task.state = "stopping"
            task.stop_requested = True
            self._append_event(task, "stopping", {"state": "stopping", "reason": "end_paused"})
        if hasattr(task.runner, "end_paused"):
            task.runner.end_paused()  # type: ignore[attr-defined]
        else:
            task.runner.stop()
        return self.task_status(task_id)

    def pdf_page_review(self, task_id: str) -> dict[str, Any]:
        """Return the pull-only per-page snapshot backing the review panel."""
        try:
            task = self._get_task(task_id)
        except TaskNotFoundError:
            # 重启后历史任务没有 runner，逐页记录只剩运行结束时那份清单：把它读回来，
            # 而不是让界面只能写「此历史任务的逐页记录已不可用」。
            from core.formats.pdf.pdf_page_snapshot import restored_pdf_page_review  # 用到时再加载（工作包 1.9）

            restored = restored_pdf_page_review(self._history_record(task_id))
            if restored is None:
                raise
            return restored
        runner = self._pdf_review_runner(task)
        snapshot = runner.pdf_page_snapshot()
        with task.condition:
            state = task.state
            terminal = task.terminal
            rerun_active = task.rerun_active
        rerun = dict(snapshot.get("rerun") or {})
        # The panel polls this endpoint while a rerun runs, so the two flags
        # have to agree even in the window between the runner's thread finishing
        # and the pump clearing the task flag.
        rerun["active"] = bool(rerun.get("active")) or rerun_active
        return {
            "task_id": task.task_id,
            "state": state,
            "terminal": terminal,
            # 运行中点的单页操作排到下一个空位，暂停时点的等继续翻译。开始生成输出文件后不再接。
            "actionable": state in {"running", "paused"} and not terminal and bool(snapshot.get("accepts_page_actions", True)),
            "review_enabled": bool(snapshot.get("review_enabled")),
            # 终态任务的单页重生成走另一条路（不排队、立刻跑），可用性也另算：
            # actionable 说的是「没结束，可以排队页操作」，这一条说的是「已结束，
            # 但还能把某一页重跑一遍」。
            "rerun_actionable": bool(
                terminal and snapshot.get("can_rerun") and not rerun["active"]
            ),
            "check_actionable": bool(terminal and snapshot.get("can_rerun") and not rerun["active"]),
            "rerun": _json_safe(rerun),
            "files": _json_safe(snapshot.get("files") or []),
        }

    def pdf_page_image_path(
        self,
        task_id: str,
        *,
        relative_path: str,
        page_number: int,
        kind: str,
    ) -> Path | None:
        """Resolve one page image; comparison stays available after the run."""
        try:
            task = self._get_task(task_id)
        except TaskNotFoundError:
            # 同上：重启后的历史任务只能从清单和页图存档里找这一页，没有任何操作入口
            # （快照里 actionable / rerun_actionable 都是假），只回答「当时长什么样」。
            try:
                from core.formats.pdf.pdf_page_snapshot import restored_page_image_path  # 用到时再加载（工作包 1.9）

                return restored_page_image_path(
                    self._history_record(task_id),
                    relative_path=relative_path,
                    page_number=page_number,
                    kind=kind,
                )
            except PdfPageActionError as exc:
                raise TaskInputError(str(exc)) from exc
        runner = self._pdf_review_runner(task)
        try:
            return runner.resolve_page_image_path(
                relative_path=relative_path,
                page_number=page_number,
                kind=kind,
            )
        except PdfPageActionError as exc:
            raise TaskInputError(str(exc)) from exc

    def request_pdf_page_action(
        self,
        task_id: str,
        *,
        action: str,
        relative_path: str,
        page_number: int,
        number_redraw: Redraw | None = None,
    ) -> dict[str, Any]:
        """Queue an action of a running or paused task. Number choices are collected only at task completion."""
        if number_redraw is not None:
            return self.rerun_pdf_page(
                task_id, relative_path=relative_path, page_number=page_number, number_redraw=number_redraw,
            )
        normalized = str(action or "").strip().lower()
        if normalized not in {"regenerate", "skip", "cancel"}:
            raise TaskInputError("此页只能选择「重新生成」或「跳过」。")
        task = self._get_task(task_id)
        runner = self._pdf_review_runner(task)
        if normalized == "regenerate":
            method = runner.request_page_regenerate
        elif normalized == "skip":
            method = runner.request_page_skip
        else:
            method = getattr(runner, "cancel_page_action", None)
            if not callable(method):
                raise TaskInputError("此 PDF 任务不支持撤回已安排的单页操作。")
        # The state check and the queueing happen under the same task condition
        # that ``stop_task`` and ``pause_task`` use to flip the state.  The runner
        # itself refuses once it has started to write the output files.
        with task.condition:
            if task.terminal:
                raise TaskConflictError("任务已结束，无法再进行单页操作。", reason="task_terminal")
            if task.state not in {"running", "paused"}:
                raise TaskConflictError("任务正在停止，暂时无法操作单页。", reason="task_stopping")
            try:
                accepted = method(relative_path=relative_path, page_number=page_number)
            except PdfPageActionError as exc:
                raise TaskInputError(str(exc)) from exc
            self._append_event(
                task,
                "pdf_page_action",
                {
                    "action": normalized,
                    "page_number": int(accepted.get("page_number") or page_number),
                    "name": str(accepted.get("name") or ""),
                },
            )
        return {"task_id": task.task_id, "state": task.state, "accepted": accepted}

    def rerun_pdf_page(
        self,
        task_id: str,
        *,
        relative_path: str,
        page_number: int,
        number_redraw: Redraw | None = None,
        corrections: list[dict[str, Any]] | None = None,
        version: str = "",
    ) -> dict[str, Any]:
        """Regenerate one page of a task that already ended, output file included.

        The task stays terminal throughout.  A rerun is not the task running
        again — it is a bounded piece of extra work on an archived task, and
        every "is anything active?" query in this file keys off ``terminal``.
        """
        task = self._reopened_pdf_task(task_id, relative_path)
        runner = self._pdf_review_runner(task)
        if not callable(getattr(runner, "rerun_page", None)):
            raise TaskInputError("此任务的逐页记录已释放，无法再重新生成单页。")
        with task.condition:
            if self._shutdown.is_set():
                raise TaskConflictError("应用正在关闭，请重新打开后再操作。", reason="shutting_down")
            if not task.terminal:
                raise TaskConflictError(
                    "任务尚未结束；运行中的任务请先暂停，再进行单页操作。",
                    reason="task_not_terminal",
                )
            if task.rerun_active:
                if task.rerun_kind == "review_rewrite":
                    message = "此任务正在按修改更新译文，请待其完成后再重新生成单页。"
                elif task.rerun_kind == "restore":
                    message = "此任务正在将一页切换回上一版，即将完成，请稍候再重新生成。"
                else:
                    message = "此任务已有一页正在重新生成，请待其完成后再操作下一页。"
                raise TaskConflictError(
                    message,
                    reason="page_rerun_active",
                )
            with self._lock:
                self._claim_page_operation(task)
            task.rerun_kind = "rerun"
        lease: ScheduledTaskLease | None = None
        try:
            # A rerun spends real API budget, so it reserves the shared groups
            # exactly like a task does.  That also gives the right answer for
            # free when a real PDF task is running: the same-type slot is taken.
            attempted = self._registry.reserve_task(
                owner_key=f"{task.task_id}:page-rerun",
                owner_label=get_surface("pdf").label,
                task_type="pdf",
                group_capacities=task.group_capacities,
                group_starts=task.group_starts,
                group_lane_caps=task.group_lane_caps,
            )
            if attempted.lease is None:
                reason = attempted.reason or "conflict"
                messages = {
                    "surface_busy": "有 PDF 与图片翻译任务正在进行，请待其结束后再重新生成此页。",
                }
                raise TaskConflictError(
                    messages.get(reason, "此页未能开始重新生成，请稍后重试。"),
                    reason=reason,
                )
            lease = attempted.lease
            api_schedulers = _role_schedulers(lease, task.role_groups)
            try:
                accepted = runner.rerun_page(
                    relative_path=relative_path,
                    page_number=page_number,
                    api_scheduler=api_schedulers.get("image"),
                    review_api_scheduler=api_schedulers.get("pdf_review"),
                    **({"number_redraw": number_redraw} if number_redraw is not None else {}),
                    **({"corrections": corrections, "version": version} if corrections else {}),
                )
            except PdfPageActionError as exc:
                raise TaskInputError(str(exc)) from exc
        except Exception:
            if lease is not None:
                lease.release()
            with task.condition:
                task.rerun_active = False
                task.rerun_kind = ""
            raise
        self._append_event(
            task,
            "pdf_page_rerun",
            {
                "phase": "started",
                "page_number": int(accepted.get("page_number") or page_number),
                "name": str(accepted.get("name") or ""),
            },
        )
        threading.Thread(
            target=self._pump_page_rerun,
            args=(task, runner, lease),
            daemon=True,
            name=f"api-rerun-{task.task_id[:8]}",
        ).start()
        return {"task_id": task.task_id, "state": task.state, "accepted": accepted}

    def _reopened_pdf_task(self, task_id: str, relative_path: str) -> ApiTask:
        """The task itself, or one rebuilt from its saved state when it is no longer in memory."""
        with self._reopen_lock:
            try:
                return self._get_task(task_id)
            except TaskNotFoundError:
                if task_id in self._detached_rewrites:
                    raise TaskConflictError(
                        "此任务正在按修改更新译文，请待其完成后再重新生成单页。", reason="page_rerun_active",
                    ) from None
            task = rebuild_task(self, ApiTask, task_id, relative_path)
            with self._lock:
                self._tasks[task_id] = task
            return task

    def restore_pdf_page_previous(
        self,
        task_id: str,
        *,
        relative_path: str,
        page_number: int,
    ) -> dict[str, Any]:
        """把一页换回上一版译文，并按新的页图重新装配输出文件。

        和 ``rerun_pdf_page`` 共用同一把忙锁（``rerun_active``）：同一份输出文件
        不能同时被两件事重装。区别是这件事不调用模型、不花钱，所以既不预约资源
        组（``reserve_task``），也不需要后台线程＋轮询——同步做完就回，界面拿到
        响应时输出文件已经换好了。
        """
        task = self._reopened_pdf_task(task_id, relative_path)
        runner = self._pdf_review_runner(task)
        if not callable(getattr(runner, "restore_previous_page", None)):
            raise TaskInputError("此任务的逐页记录已释放，无法再切换回上一版。")
        with task.condition:
            if self._shutdown.is_set():
                raise TaskConflictError("应用正在关闭，请重新打开后再操作。", reason="shutting_down")
            if not task.terminal:
                raise TaskConflictError(
                    "任务尚未结束；运行中的任务请先暂停，再进行单页操作。",
                    reason="task_not_terminal",
                )
            if task.rerun_active:
                if task.rerun_kind == "review_rewrite":
                    message = "此任务正在按修改更新译文，请待其完成后再切换回上一版。"
                elif task.rerun_kind == "restore":
                    message = "此任务正在将另一页切换回上一版，即将完成，请稍候再操作。"
                else:
                    message = "此任务有一页正在重新生成，请待其完成后再切换回上一版。"
                raise TaskConflictError(
                    message,
                    reason="page_rerun_active",
                )
            with self._lock:
                self._claim_page_operation(task)
            task.rerun_kind = "restore"
        try:
            accepted = runner.restore_previous_page(
                relative_path=relative_path,
                page_number=page_number,
            )
        except PdfPageActionError as exc:
            self._settle_page_restore(task, runner, apply_patch=False)
            raise TaskInputError(str(exc)) from exc
        except Exception:
            self._settle_page_restore(task, runner, apply_patch=False)
            raise
        self._settle_page_restore(task, runner, apply_patch=True, closing_data={
            "phase": "finished",
            "page_number": int(accepted.get("page_number") or page_number),
            "name": str(accepted.get("name") or ""),
        })
        self._retire_terminal_task(task)
        return {"task_id": task.task_id, "state": task.state, "accepted": accepted}

    def _settle_page_restore(
        self, task: ApiTask, runner: Any, *, apply_patch: bool,
        closing_data: dict[str, Any] | None = None,
    ) -> None:
        """换回结束后放锁：把 runner 攒下的日志收走，成功时刷新任务结果。

        这里是换回路径上 ``rerun_active`` 唯一的释放点：排空消息要写任务历史，
        哪一步抛出去而锁没放掉，这个任务之后所有单页重生成/换回都会被 409 挡死，
        只能重启 sidecar。所以排空和取结果各自吞异常（最多丢几行日志或一次结果
        刷新），锁无条件释放——与 ``_pump_page_rerun`` 的 finally 收尾纪律对齐。
        """
        try:
            while True:
                message = runner.get_message(timeout=0.0)
                if message is None:
                    break
                self._handle_message(task, message)
        except Exception as exc:  # noqa: BLE001 - 排空失败只损失日志，锁必须照常放。
            logger.debug(f"换回后收走 runner 剩余消息失败，已忽略：{exc!r}")
            pass
        patch: dict[str, Any] = {}
        if apply_patch:
            try:
                patch = dict(runner.result_patch() or {})
            except Exception:  # noqa: BLE001 - 结果刷新失败不该让换回本身算失败。
                patch = {}
        try:
            with task.condition:
                self._apply_page_action_patch(task, patch)
            if closing_data is not None:
                self._append_event(task, "pdf_page_restore", closing_data)
            self._persist_task(task)
        finally:
            with task.condition:
                task.rerun_active = False
                task.rerun_kind = ""
                self._wake_streams(task)

    def _apply_page_action_patch(self, task: ApiTask, patch: dict[str, Any]) -> None:
        """单页重生成 / 换回上一版成功后，把新结果连同任务状态、逐文件状态一起换上（调用方持有 task.condition）。

        以前只把 patch 合进 task.result：任务状态停在结束时的 completed_with_issues，
        逐文件进度也还是旧结果，占位页重新生成成功后横幅和任务中心仍写着「需复核」。
        状态口径跟 DoneMsg 收尾一致：有 issues 就是 completed_with_issues，否则 done。
        停止、出错的任务状态是另一回事，不改。
        """
        if not patch or not isinstance(task.result, dict):
            return
        task.result.update(_sanitize_task_data(patch))
        if task.state in {"done", "completed_with_issues"}:
            task.state = "completed_with_issues" if task.result.get("issues") else "done"
        task.result = self._complete_file_progress(task, task.result, task.state)

    def check_pdf_page(
        self, task_id: str, *, relative_path: str, page_number: int, checked: bool, version: str
    ) -> dict[str, Any]:
        """用户看过一页、点了「没问题」（或撤回）：和单页操作共用一把锁，不调用模型，做完才返回。"""
        return self._run_page_note(
            task_id, relative_path, "check",
            lambda runner: runner.check_page(
                relative_path=relative_path, page_number=page_number, checked=checked, version=version))

    def sync_pdf_review_pages(self, task_id: str, *, relative_path: str) -> dict[str, Any]:
        """复核窗口关掉时：点过「没问题」的页，附在输出 PDF 里的复核页去掉；撤回的放回来。不调用模型。"""
        return self._run_page_note(
            task_id, relative_path, "review_pages",
            lambda runner: runner.sync_review_pages(relative_path=relative_path))

    def _run_page_note(
        self, task_id: str, relative_path: str, kind: str, act: Callable[[Any], dict[str, Any]],
    ) -> dict[str, Any]:
        task = self._reopened_pdf_task(task_id, relative_path)
        runner = self._pdf_review_runner(task)
        if not callable(getattr(runner, "check_page", None)):
            raise TaskInputError("此任务的逐页记录已释放，无法再操作。")
        with task.condition:
            if self._shutdown.is_set():
                raise TaskConflictError("应用正在关闭，请重新打开后再操作。", reason="shutting_down")
            if not task.terminal:
                raise TaskConflictError("任务还没有结束，请等它结束后再操作。", reason="task_not_terminal")
            if task.rerun_active:
                raise TaskConflictError("此任务有一页正在处理，请等它完成后再操作。", reason="page_rerun_active")
            with self._lock:
                self._claim_page_operation(task)
            task.rerun_kind = kind
        done: dict[str, Any] | None = None
        try:
            done = act(runner)
        except PdfPageActionError as exc:
            raise TaskInputError(str(exc)) from exc
        finally:
            self._settle_page_restore(task, runner, apply_patch=done is not None)
            self._retire_terminal_task(task)
        return {"task_id": task.task_id, "state": task.state, **(done or {})}

    def _pump_page_rerun(
        self,
        task: ApiTask,
        runner: Any,
        lease: ScheduledTaskLease,
    ) -> None:
        """Drain a rerun's messages without ever touching the terminal record.

        ``_pump_runner`` cannot be reused: it exits the moment it sees
        ``terminal``, and its finish path would try to give an already-finished
        task a second terminal state.
        """
        error = ""
        try:
            while True:
                message = runner.get_message(timeout=0.1)
                if message is not None:
                    self._handle_message(task, message)
                    continue
                if not runner.page_rerun_state().get("active"):
                    # Drain what settled between the last read and this check.
                    while True:
                        message = runner.get_message(timeout=0.05)
                        if message is None:
                            break
                        self._handle_message(task, message)
                    break
            error = str(runner.page_rerun_state().get("error") or "")
        except Exception as exc:  # noqa: BLE001 - a broken pump must not wedge the flag.
            error = str(exc) or exc.__class__.__name__
        finally:
            patch = {}
            if not error:
                try:
                    patch = dict(runner.result_patch() or {})
                except Exception:  # noqa: BLE001 - a stale result is not worth failing on.
                    patch = {}
            try:
                with task.condition:
                    self._apply_page_action_patch(task, patch)
                self._append_event(
                    task,
                    "pdf_page_rerun",
                    {"phase": "failed" if error else "finished", "message": error},
                )
                self._persist_task(task)
            finally:
                with task.condition:
                    task.rerun_active = False
                    task.rerun_kind = ""
                    self._wake_streams(task)
                lease.release()
            self._retire_terminal_task(task)

    @staticmethod
    def _pdf_review_runner(task: ApiTask) -> Any:
        if task.surface != "pdf":
            raise TaskInputError("只有 PDF 与图片翻译任务有逐页审核记录。")
        runner = task.runner
        required = (
            "pdf_page_snapshot",
            "resolve_page_image_path",
            "request_page_regenerate",
            "request_page_skip",
        )
        if not all(callable(getattr(runner, name, None)) for name in required):
            raise TaskInputError("此 PDF 任务没有逐页审核记录。")
        return runner

    def reservations(self) -> list[dict[str, Any]]:
        return self.resource_groups()

    def resource_groups(self) -> list[dict[str, Any]]:
        """Expose live group budgets without raw tuples or credential hashes."""
        groups: dict[object, dict[str, Any]] = {}
        with self._lock:
            active = [task for task in self._tasks.values() if not task.terminal]
        for task in active:
            for role, snapshot in task.model_snapshot.items():
                if not isinstance(snapshot, dict):
                    continue
                connection_id = str(snapshot.get("connection_id") or "unknown")
                key = connection_id
                entry = groups.setdefault(
                    key,
                    {
                        "connection_id": connection_id,
                        "summary": {
                            "mode": str(snapshot.get("mode") or "unknown"),
                            "provider": str(snapshot.get("provider") or "unknown"),
                            "base_url": str(snapshot.get("base_url") or ""),
                        },
                        "capacity": 0,
                        "active_weight": 0,
                        "tasks": [],
                    },
                )
                scheduler = task.lease.scheduler_for(task.role_groups.get(role))
                if scheduler is not None:
                    snapshot_value = scheduler.snapshot()
                    entry["capacity"] = snapshot_value.capacity
                    entry["active_weight"] = snapshot_value.active_total_weight
                entry["tasks"].append({"task_id": task.task_id, "surface": task.surface, "role": role})
            if not task.model_snapshot:
                # Test doubles and malformed legacy configurations can lack a
                # resolved role snapshot.  They remain conservative/visible
                # without publishing the underlying opaque resource tuple.
                for scheduler in task.lease._schedulers.values():  # noqa: SLF001
                    snapshot_value = scheduler.snapshot()
                    key = f"unknown-{task.task_id[:12]}"
                    entry = groups.setdefault(
                        key,
                        {
                            "connection_id": "unknown",
                            "summary": {"mode": "unknown", "provider": "unknown", "base_url": ""},
                            "capacity": snapshot_value.capacity,
                            "active_weight": snapshot_value.active_total_weight,
                            "tasks": [],
                        },
                    )
                    entry["tasks"].append({"task_id": task.task_id, "surface": task.surface, "role": "unknown"})
        return list(groups.values())

    def iter_sse(
        self,
        task_id: str,
        *,
        after_event_id: int = 0,
    ) -> Generator[str, None, None]:
        # Look up the task eagerly: inside the generator the failure would only
        # surface after the 200 response headers are already on the wire, where
        # the TaskNotFoundError -> 404 handler can no longer run.
        task = self._get_task(task_id)
        return self._iter_task_sse(task, after_event_id=after_event_id)

    def _iter_task_sse(
        self,
        task: ApiTask,
        *,
        after_event_id: int,
    ) -> Generator[str, None, None]:
        last_id = max(0, int(after_event_id or 0))
        while True:
            with task.condition:
                pending = events_after(task, last_id)
                terminal = task.terminal
                if not pending and not terminal:
                    task.condition.wait(timeout=15)
                    pending = events_after(task, last_id)
                    terminal = task.terminal
            if not pending:
                if terminal or self._shutdown.is_set():
                    return
                yield ": keepalive\n\n"
                continue
            for event in pending:
                last_id = event["id"]
                yield sse_event(event)
            # 每批事件后补一段 SSE 注释。macOS 的 WebView（WebKit）会把流里零碎的小块
            # 攒着，等后面再来数据才交给页面：一批事件里最后那条（常常是文件进度）就一直
            # 慢一拍，界面上计数比运行日志少一批。注释行界面直接忽略，只用来把前面的
            # 事件「推」出去。
            yield SSE_FLUSH_PADDING
            if terminal:
                return

    def iter_shared_sse(self, subscriptions: list[tuple[str, int]]) -> Generator[str, None, None]:
        """几个任务共用一条流（api/task_event_stream.py）；不在了的任务在流里说明，不影响别的。"""
        with self._lock:
            found = [(self._tasks.get(task_id), cursor) for task_id, cursor in subscriptions]
        return iter_shared_sse(found, signal=self._event_signal, shutting_down=self._shutdown.is_set)

    def _wake_streams(self, task: ApiTask) -> None:
        """叫醒等这个任务的事件流；调用方持有 ``task.condition``。"""
        task.condition.notify_all()
        self._event_signal.notify()

    def begin_shutdown(self) -> None:
        """Ask every live runner to stop, without waiting for any of them.

        Safe to call from a signal handler: it only flips flags, wakes the SSE
        loops so a graceful HTTP shutdown is not blocked by an open stream, and
        signals the runners.  The waiting happens in ``shutdown``.
        """
        with self._lock:
            self._shutdown.set()
            tasks = list(self._tasks.values())
        for task in tasks:
            with task.condition:
                terminal = task.terminal
                if not terminal and task.state != "stopping":
                    task.state = "stopping"
                self._wake_streams(task)
            if terminal and not task.rerun_active:
                continue
            try:
                task.runner.stop()
            except Exception as exc:
                # A runner that cannot be asked to stop is handled by the
                # interrupted bookkeeping in ``shutdown``.
                logger.debug(f"停止任务 runner 失败，已忽略：{exc!r}")
                pass

    def shutdown(self, *, timeout: float = 12.0) -> None:
        """Let live tasks unwind before the process goes away.

        Runners delete their own scratch state on the way out — the
        LibreOffice profile, the ``word_translator_temp`` docx directory, the
        PDF page workspaces — but only if they are allowed to unwind instead
        of being killed mid-run.  Whatever is still alive at the deadline is
        recorded as interrupted, so the task center never keeps showing a task
        that is running in no process.
        """
        self.begin_shutdown()
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            tasks = list(self._tasks.values())
        for task in tasks:
            with task.condition:
                while not task.terminal or task.rerun_active:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if task.rerun_active:
                            self._append_event(task, "pdf_page_shutdown_pending", {
                                "message": "等待关闭超时，单页操作尚未确认结束。",
                            })
                        break
                    task.condition.wait(timeout=min(remaining, 0.25))
        _log_threads_still_running(tasks)
        self.mark_active_tasks_interrupted()
        self.flush_history()

    # The three seams below are where the task manager hands over to a
    # surface (api/surfaces/).  Tests replace them on an instance to run the
    # lifecycle without real files, models or converters.

    def _scan(
        self,
        root: Path,
        surface: TaskSurface,
        options: TaskOptions,
        *,
        selected_paths: set[str] | None = None,
    ) -> list[Any]:
        return get_surface(surface).scan(root, options, selected_paths=selected_paths)

    def _validate_preflight(
        self,
        surface: TaskSurface,
        *,
        files: list[Any],
        settings: AppSettings,
        options: TaskOptions,
    ) -> None:
        get_surface(surface).validate_preflight(files=files, settings=settings, options=options)

    def _build_runner(
        self,
        *,
        surface: TaskSurface,
        files: list[Any],
        settings: AppSettings,
        source_root: Path,
        options: TaskOptions,
        source_lang: str,
        key_overrides: dict[str, str],
        api_schedulers: dict[str, Any] | None = None,
        connection_chains: dict[str, tuple[str, ...]] | None = None,
    ) -> Runner:
        return get_surface(surface).build_runner(
            RunnerRequest(
                files=files,
                settings=settings,
                source_root=source_root,
                options=options,
                source_lang=source_lang,
                key_overrides=key_overrides,
                api_schedulers=dict(api_schedulers or {}),
                connection_chains=dict(connection_chains or {}),
            )
        )

    def _pump_runner(self, task: ApiTask) -> None:
        try:
            while task.runner.needs_poll():
                message = task.runner.get_message(timeout=0.1)
                if message is not None:
                    self._handle_message(task, message)
                with task.condition:
                    if task.terminal:
                        return
            self._finish_if_needed(
                task,
                state="error",
                event_type="error",
                result={
                    "message": user_facing_reason(
                        "Translation runner ended without a terminal message.",
                        fallback="翻译意外中止，请重试。",
                    )
                },
            )
        except Exception as exc:  # noqa: BLE001 - task errors must be delivered to SSE.
            # 裸异常名（如 "RuntimeError"）和未识别的英文内部串一样，不能直接端给
            # 用户；user_facing_reason 只放行真正的中文说明，其余一律换成兜底句。
            self._finish_if_needed(
                task,
                state="error",
                event_type="error",
                result={
                    "message": user_facing_reason(
                        exc, fallback="任务运行时发生意外问题，请重试或查看运行日志。"
                    )
                },
            )

    def _handle_message(self, task: ApiTask, message: Any) -> None:
        event_type = _event_type_for_message(message)
        payload = _json_safe(asdict(message) if is_dataclass(message) else message)
        if isinstance(message, ProgressMsg):
            phase_total = int(message.phase_total)
            phase_index = max(1, int(message.phase_index))
            if phase_total > 0:
                phase_index = min(phase_total, phase_index)
            stage_percent = min(100.0, max(0.0, 100.0 * message.step_done / max(1, message.step_total)))
            overall_percent = overall_progress_percent(
                task.surface, phase_index, phase_total, stage_percent
            )
            # 事件本身也带上总进度：界面直接用它画进度条，不再各自按「阶段平均分」折算。
            if isinstance(payload, dict):
                payload["overall_percent"] = round(overall_percent, 1)
            with task.condition:
                task.progress = {
                    "phase_index": phase_index,
                    "phase_total": int(message.phase_total),
                    "phase_name": str(message.phase_name),
                    "stage_percent": round(stage_percent, 1),
                    "overall_percent": round(overall_percent, 1),
                    "step_done": int(message.step_done),
                    "step_total": int(message.step_total),
                }
            if get_surface(task.surface).pause_mode == "file_boundary":
                # The file-boundary pause is acknowledged through a status line,
                # and the page reads this surface's progress off the snapshot.
                with task.condition:
                    task.task_snapshot.update(task.progress)
        if isinstance(message, StatusMsg) and get_surface(task.surface).pause_mode == "file_boundary":
            from core.formats.cad.cad_task_runner import CAD_PAUSED_STATUS_PREFIX  # 用到时再加载（工作包 1.9）

            if str(message.phase_desc).startswith(CAD_PAUSED_STATUS_PREFIX):
                with task.condition:
                    if not task.terminal and task.state == "pausing":
                        task.state = "paused"
                        self._append_event(task, "paused", {"state": "paused"})
        if isinstance(message, PausedMsg):
            with task.condition:
                # The user may have paused or resumed in the same moment; then that is what counts.
                if not task.terminal and task.state == "running" and task.runner.paused_itself():  # type: ignore[attr-defined]
                    task.state = "paused"
                    self._append_event(task, "paused", {"state": "paused", "reason": str(message.reason)})
            return
        if isinstance(message, ConnectionSwitchMsg):
            live = {
                "connection_id": str(message.connection_id or ""),
                "connection_label": str(message.connection_label or ""),
                "model": str(message.model or ""),
            }
            with task.condition:
                if task.terminal:
                    return
                task.live_connections[str(message.role or "")] = live
                self._append_event(task, event_type, {"role": str(message.role or ""), **live})
            return
        if isinstance(message, FileProgressMsg):
            with task.condition:
                if task.terminal:
                    return
                payload["revision"] = task.next_event_id
                task.file_progress[message.file_id] = _sanitize_task_data(payload)
                self._append_event(task, "file_progress", payload)
            return
        if isinstance(message, DoneMsg):
            issues = payload.get("issues") if isinstance(payload, dict) else None
            has_issues = bool(issues)
            self._finish_if_needed(
                task,
                "completed_with_issues" if has_issues else "done",
                "completed_with_issues" if has_issues else event_type,
                payload,
            )
            return
        if isinstance(message, ErrorMsg):
            self._finish_if_needed(task, "error", event_type, payload)
            return
        if isinstance(message, StoppedMsg):
            self._finish_if_needed(task, "stopped", event_type, payload)
            return
        self._append_event(task, event_type, payload)

    def _finish_if_needed(
        self,
        task: ApiTask,
        state: str,
        event_type: str,
        result: dict[str, Any],
    ) -> None:
        with task.condition:
            if task.terminal:
                return
            result = self._complete_file_progress(task, result, state)
            if task.user_rules is not None:
                # 任务详情「我的规则」一节：每条规则命中几次（不带规则内容）。
                rows = task.user_rules.report()
                result = {**result, "user_rules": rows}
                from core.user_rules.store import record_last_hits

                record_last_hits(rows)
            if state in {"error", "stopped"} and not self._batch_dir_in_use(task):
                # 完成态不动：PDF 完成后还能单页重跑，会往同一个目录里写。同一批里别的
                # 任务还在往这个文件夹写时也不动（它可能还没写出第一个文件）。
                result = _drop_empty_output_dir(result)
            task.state = state
            task.result = _sanitize_task_data(result)
            # 赶在终态事件之前写好：界面一收到终态就会问「有没有诊断记录」，晚一步
            # 它就记成「没有」。也要赶在 runner 换成 RetiredRunner 之前（连接摘要
            # 用它冻结的那份设置）。
            self._archive_diagnostics(task)
            # 「复核译文」的译文记录也赶在终态之前存好：界面一看到任务结束就会问能不能打开。
            self._save_review_ledger(task, state, result)
            task.terminal = True
            task.updated_at = time.time()
            # Append while still holding the condition (it is reentrant): a
            # reader that observes terminal=True must also see the terminal
            # event, or an SSE stream ends cleanly without ever carrying it.
            self._append_event(task, event_type, task.result)
        task.lease.release()
        self._retire_terminal_task(task)

    # ── 复核译文：任务的译文记录 ─────────────────────────

    def _attach_review_recorder(self, task_id: str, prepared: PreparedTask, runner: Any) -> None:
        """Word、Excel 和扩展格式（PPT、字幕、文本……）的任务记下译文，翻完以后能「复核译文」。"""
        if not uses_generic_review_recorder(prepared.surface):
            return
        source = Path(prepared.source_path)
        request = {
            "surface": prepared.surface,
            "source_root": str(source if source.is_dir() else source.parent),
            "source_lang": prepared.source_lang,
            "target_lang": str(getattr(prepared.settings, "target_lang", "") or ""),
            "untranslated_only": bool(prepared.options.untranslated_only or prepared.options.resume_output_dir),
            "options": prepared.options,
            "settings": prepared.settings,
        }
        recorder = ReviewRecorder(task_id, request)
        runner.review_recorder = recorder
        self._review_recorders[task_id] = (recorder, prepared)

    def _save_review_ledger(self, task: ApiTask, state: str, result: dict[str, Any]) -> None:
        recorders = getattr(self, "_review_recorders", None)
        entry = recorders.pop(task.task_id, None) if recorders is not None else None
        if entry is not None or task.surface == "cad":
            register_outputs(task.task_id, result)
        if entry is None:
            if task.surface == "pdf":
                # 延迟导入：避免启动 create_app() 时提前加载 PIL / PDF 依赖（test_startup_lazy_imports）。
                from core.formats.pdf.review_edit.pdf_ledger import save as save_pdf_review_ledger

                save_pdf_review_ledger(
                    task.runner,
                    task_id=task.task_id,
                    state=state,
                    result=result,
                )
            return
        recorder, prepared = entry
        save_review_ledger(
            recorder,
            task_id=task.task_id,
            state=state,
            result=result,
            files=list(prepared.files),
            request=recorder.request,
        )

    def build_review_runner(
        self,
        *,
        surface: TaskSurface,
        files: list[Any],
        settings: AppSettings,
        source_root: Path,
        options: TaskOptions,
        source_lang: str,
    ) -> Runner:
        """「按修改写回」用的执行器：和原任务同样的设置和文件，不占资源组（不调用模型）。"""
        return self._build_runner(
            surface=surface,
            files=files,
            settings=settings,
            source_root=source_root,
            options=options,
            source_lang=source_lang,
            key_overrides={},
        )

    def acquire_pdf_review_rewrite(self, task_id: str) -> bool:
        """为 PDF「复核译文」无模型写回占用 ``task.rerun_active`` 互斥锁。

        与单页重新生成（``rerun``）、换回上一版（``restore``）共用同一把锁，防止并发
        写同一份输出 PDF。任务已不在内存（如重启后）时只登记一下，写回期间不许重建它。
        """
        key = str(task_id or "").strip()
        with self._reopen_lock, self._lock:
            task = self._tasks.get(key)
            if task is None:
                if key in self._detached_rewrites:
                    raise TaskConflictError("此任务正在按修改更新译文，请等它完成。", reason="review_rewrite_active")
                self._detached_rewrites.add(key)
                return True
        with task.condition:
            if self._shutdown.is_set():
                raise TaskConflictError("应用正在关闭，请重新打开后再操作。", reason="shutting_down")
            if not task.terminal:
                raise TaskConflictError("任务还没有结束，请等它结束后再更新译文。", reason="task_not_terminal")
            if task.rerun_active:
                if task.rerun_kind == "review_rewrite":
                    raise TaskConflictError("此任务正在按修改更新译文，请等它完成。", reason="review_rewrite_active")
                if task.rerun_kind == "restore":
                    raise TaskConflictError(
                        "此任务正在将一页切换回上一版，即将完成，请稍候再更新译文。",
                        reason="page_rerun_active",
                    )
                raise TaskConflictError(
                    "此任务正在重新生成某一页，请待其完成后再更新译文。",
                    reason="page_rerun_active",
                )
            with self._lock:
                self._claim_page_operation(task)
            task.rerun_kind = "review_rewrite"
        return True

    def release_pdf_review_rewrite(self, task_id: str) -> None:
        """释放 PDF「复核译文」写回占用的 ``task.rerun_active`` 互斥锁。"""
        key = str(task_id or "").strip()
        with self._lock:
            self._detached_rewrites.discard(key)
            task = self._tasks.get(key)
        if task is None:
            return
        with task.condition:
            if task.rerun_kind == "review_rewrite":
                task.rerun_active = False
                task.rerun_kind = ""
                self._wake_streams(task)

    @contextmanager
    def pdf_review_rewrite_lock(self, task_id: str) -> Generator[Any | None, None, None]:
        """在互斥锁保护下执行 PDF 复核写回，返回仍驻留内存的 PDF runner（或 None）。"""
        acquired = self.acquire_pdf_review_rewrite(task_id)
        try:
            yield self.live_pdf_runner(task_id)
        finally:
            if acquired:
                self.release_pdf_review_rewrite(task_id)

    def live_pdf_runner(self, task_id: str) -> Any | None:
        """返回仍驻留内存的 PDF 任务 runner；已回收或重启后返回 None。"""
        key = str(task_id or "").strip()
        with self._lock:
            task = self._tasks.get(key)
        if task is None or task.surface != "pdf":
            return None
        runner = task.runner
        if isinstance(runner, RetiredRunner) or not hasattr(runner, "_prepared_files"):
            return None
        return runner

    def task_result_snapshot(self, task_id: str) -> dict[str, Any]:
        """读取当前任务或历史记录中的 result 副本，供无 runner 写回刷新复核清单用。"""
        key = str(task_id or "").strip()
        with self._lock:
            task = self._tasks.get(key)
        if task is not None:
            with task.condition:
                return copy.deepcopy(dict(task.result or {}))
        record = self._history_record(key)
        if record is None:
            return {}
        return copy.deepcopy(dict(record.get("result") or {}))

    def apply_review_rewrite(
        self,
        task_id: str,
        result: dict[str, Any],
        log_lines: list[str],
        *,
        manual_count: int,
    ) -> None:
        """写回以后：任务结果换上新的复核清单和统计（多一格「手动修改」），运行日志末尾追加几行。"""
        patch: dict[str, Any] = {
            key: result[key]
            for key in ("review", "issues", "files", "file_results", "report_path", "manifest_path")
            if key in result
        }
        new_kpi = dict(result.get("kpi") or {})
        # 先按原文件路径认好是哪一份：存下来的结果不带这个路径，不同文件夹里的同名文件就分不清了。
        tagged = {
            key: [_with_file_id(item) for item in value] if key in ("files", "file_results") and isinstance(value, list) else value
            for key, value in patch.items()
        }

        def merged(old: dict[str, Any]) -> dict[str, Any]:
            out = dict(old)
            previous_kpi = dict(old.get("kpi") or {})
            out.update(_sanitize_task_data(tagged))
            kpi = {**previous_kpi, **new_kpi}
            for key in ("elapsed_sec", "tm_hit_count", "model_translation_text_count"):
                if key in previous_kpi:
                    kpi[key] = previous_kpi[key]
            kpi["manual_edit_count"] = int(manual_count)
            out["kpi"] = kpi
            return out

        try:
            task = self._get_task(task_id)
        except TaskNotFoundError:
            task = None
        if task is not None:
            with task.condition:
                task.result = merged(dict(task.result or {}))
                if "issues" in patch and task.state in {"done", "completed_with_issues"}:
                    task.state = "completed_with_issues" if task.result.get("issues") else "done"
                if "files" in patch or "file_results" in patch:
                    # 逐文件状态也换成写回后的：不换的话，都复核完了文件行仍写着「需复核」。
                    task.result = self._complete_file_progress(task, task.result, task.state)
            for line in log_lines:
                self._append_event(task, "log", {"level": "OK", "message": line})
            self._persist_task(task)
            return
        record = self._history_record(task_id)
        if record is None:
            return
        record["result"] = merged(dict(record.get("result") or {}))
        if "issues" in patch and record.get("state") in {"done", "completed_with_issues"}:
            record["state"] = "completed_with_issues" if record["result"].get("issues") else "done"
        snapshot: dict[str, Any] = record.get("file_progress") or {}
        files = [item for item in snapshot.get("files") or [] if isinstance(item, dict) and item.get("file_id")]
        if files and ("files" in patch or "file_results" in patch):
            blank = {"name": "", "relative_path": "", "state": "", "phase": ""}
            by_id = {str(item["file_id"]): {**blank, **item} for item in files}
            record["result"], updates = self._reconcile_files(by_id, {}, record["result"], str(record.get("state") or ""))
            revision = int(snapshot.get("revision") or 0) + 1
            record["file_progress"] = {
                "revision": revision,
                "files": [{**item, **updates[file_id], "revision": revision} for file_id, item in by_id.items()],
            }
        logs = list(record.get("logs") or [])
        next_id = max((int(item.get("event_id") or 0) for item in logs), default=0) + 1
        for offset, line in enumerate(log_lines):
            logs.append({
                "event_id": next_id + offset,
                "level": "OK",
                "stage": "runner",
                "message": sanitize_task_log_message(line),
            })
        record["logs"] = logs[-MAX_TASK_LOG_LINES:]
        record["updated_at"] = time.time()
        with self._pending_history_lock:
            try:
                self._history.upsert(record)
            except (TaskHistoryError, OSError) as exc:
                logger.warning(f"写回后的任务记录没存下：{exc!r}")

    def _archive_diagnostics(self, task: ApiTask) -> None:
        """Leave the anonymous support record that 「导出诊断」 exports.

        ``core.diagnostics`` 早就能写匿名诊断记录，任务中心也有导出按钮，但以前
        没有任何任务结束时真的去写，按钮对所有任务都是灰的。每个结束的任务都留
        一份（完成、出错、停止、中断），按诊断模块自己的上限滚动清理。记录里只有
        类型、阶段、计数和服务商类别，不含文件名、路径、原文译文或密钥。写失败
        只记日志：诊断是辅助信息，不能因为它让任务收不了尾。

        PDF 的清单/报告路径不用单独转交：终态消息本来就带着，而 ``_sanitize_task_data``
        把 ``output_dir``/``manifest_path``/``report_path`` 归在 ``_ARTIFACT_PATH_KEYS``
        里原样保留，诊断模块直接从严脱敏后的 result 取即可。
        """
        try:
            with task.condition:
                state = task.state
                result = dict(task.result or {})
                logs = list(task.logs)
                files = list(task.file_progress.values())
                progress = dict(task.progress)
            runner = task.runner
            settings = getattr(runner, "_settings", None) or getattr(runner, "settings", None)
            if settings is None:
                settings = self._settings_loader()
            diagnostics.archive_task_diagnostics(
                surface=str(task.surface),
                # CAD 的阶段名带后半句（「翻译 · 第 1 / 3 个文件」），只取「 · 」前面。
                phase=_DIAGNOSTIC_PHASES.get(str(progress.get("phase_name") or "").split(" · ")[0].strip(), "start"),
                task_id=task.task_id,
                settings=settings,
                selected_files=files,
                logs=logs,
                done=result,
                error_message=str(result.get("message") or "") if state in {"error", "interrupted"} else "",
                status=state,
                progress=progress or None,
            )
        except Exception:  # noqa: BLE001 - diagnostics must never break task teardown
            logger.opt(exception=True).warning("任务诊断记录写入失败；任务本身不受影响。")

    def _complete_file_progress(self, task: ApiTask, result: dict[str, Any], state: str) -> dict[str, Any]:
        """Reconcile each file against its output, never blanket-mark a task done."""
        ids = {path: file_id for file_id, path in task.file_sources.items()}
        result, updates = self._reconcile_files(task.file_progress, ids, result, state)
        for file_id, update in updates.items():
            progress = task.file_progress[file_id]
            progress.update(update, revision=task.next_event_id)
            self._append_event(task, "file_progress", progress)
        return result

    @staticmethod
    def _reconcile_files(
        file_progress: dict[str, dict[str, Any]], ids: dict[str, str], result: dict[str, Any], state: str
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """Tag the result's file entries with their ids; return it with each file's new state and result."""
        result = dict(result)
        matched: dict[str, dict[str, Any]] = {}
        for key in ("file_results", "files", "file_records"):
            entries = result.get(key)
            if not isinstance(entries, list):
                continue
            tagged = []
            for raw in entries:
                if not isinstance(raw, dict):
                    tagged.append(raw)
                    continue
                entry = dict(raw)
                file_id = str(entry.get("file_id") or "")
                if file_id not in file_progress:
                    file_id = ""
                source_path = entry.get("source_path")
                if not file_id and source_path:
                    candidate = ids.get(str(source_path)) or file_progress_id(source_path)
                    if candidate in file_progress:
                        file_id = candidate
                if not file_id:
                    relative = str(entry.get("source_relative_path") or entry.get("relative_path") or "")
                    candidates = [
                        fid for fid, descriptor in file_progress.items()
                        if relative and descriptor["relative_path"] == relative
                    ]
                    if len(candidates) != 1:
                        name = str(entry.get("name") or "")
                        candidates = [
                            fid for fid, descriptor in file_progress.items()
                            if name and name in {descriptor["name"], Path(descriptor["name"]).stem}
                        ]
                    if len(candidates) == 1:
                        file_id = candidates[0]
                if file_id:
                    entry["file_id"] = file_id
                    matched[file_id] = {**matched.get(file_id, {}), **entry}
                tagged.append(entry)
            result[key] = tagged
        updates: dict[str, dict[str, Any]] = {}
        for file_id, progress in file_progress.items():
            entry = matched.get(file_id, {})
            output = any(entry.get(key) for key in ("output", "output_path", "translated_image_path"))
            status = str(entry.get("status") or "")
            previous = progress["state"]
            if output:
                file_state = "generated"
            elif status == "unstarted":
                file_state = "unstarted"
            elif status in {"failed", "error"}:
                file_state = "failed"
            elif status == "stopped":
                file_state = "stopped"
            elif previous in {"generated", "failed", "unstarted", "stopped", "interrupted"}:
                file_state = previous
            elif state == "interrupted":
                file_state = "interrupted"
            elif state == "stopped":
                file_state = "unstarted" if progress["phase"] == "prepare" and previous == "waiting" else "stopped"
            else:
                file_state = "failed"
            updates[file_id] = {
                "state": file_state,
                "result": _sanitize_task_data(entry or progress.get("result") or {}),
            }
        return result, updates

    def _retire_terminal_task(self, task: ApiTask) -> None:
        """Release a finished task's heavy references and bound how many stay.

        ``_tasks`` never dropped a finished entry, and every entry pinned its
        runner — the scanned file list, a deep copy of settings and, for PDF,
        one record per page.  A day of ordinary use grew the sidecar
        monotonically.  What the task center still needs (summary, result,
        logs, the tail of the event stream) is kept here and on disk.
        """
        with task.condition:
            if not get_surface(task.surface).keeps_runner_after_finish:
                # PDF is the exception: page comparison images stay browsable
                # after the run and are resolved through the runner.  Those
                # runners are bounded by the retention cap below instead.
                task.runner = RetiredRunner()
            if len(task.events) > TERMINAL_EVENT_TAIL:
                del task.events[: len(task.events) - TERMINAL_EVENT_TAIL]
            batch_ctx = task.batch_context
            task.batch_context = None
            file_paths = list(task.file_sources.values())
        if batch_ctx is not None:
            unbind_batch_context(task_id=task.task_id, file_paths=file_paths)
        self._evict_retired_tasks()

    def _evict_retired_tasks(self) -> None:
        """Keep only the most recent finished tasks in memory."""
        with self._lock:
            terminal = [item for item in self._tasks.values()
                        if item.terminal and not item.rerun_active]
            excess = len(terminal) - MAX_RETAINED_TERMINAL_TASKS
            if excess <= 0:
                return
            terminal.sort(key=lambda item: item.updated_at)
            for stale in terminal[:excess]:
                self._tasks.pop(stale.task_id, None)

    def _append_event(self, task: ApiTask, event_type: str, data: Any) -> None:
        if event_type == "log" and isinstance(data, dict) and data.get("visible") is False:
            # 运行器标了 visible=False 的行（逐页「已渲染 / 已提交」、像素尺寸细节等）
            # 只给排查用：运行器自己已经写进任务日志和 app.log，这里不再推到界面的
            # 运行日志里。以前这个标记没人读，这些行照样显示给用户。
            return
        safe_data = _sanitize_task_data(data)
        if event_type == "log":
            level = "INFO"
            raw_message = ""
            if isinstance(data, dict):
                level = str(data.get("level") or level)
                raw_message = str(data.get("message") or "")
            # 逐条脱敏，而不是整条丢弃：凭据、绝对路径和引用了原文/译文/模型输出
            # 的行会被替换掉，阶段、文件名、计数和耗时保留下来，运行面板才有进度可看。
            safe_data = {
                "level": level,
                "stage": "runner",
                "message": sanitize_task_log_message(raw_message),
            }
        pending_record: tuple[int, dict[str, Any]] | None = None
        with task.condition:
            task.events.append(
                {
                    "id": task.next_event_id,
                    "type": event_type,
                    "data": safe_data,
                }
            )
            if event_type == "log":
                # 任务中心的历史日志与 SSE 事件用同一条脱敏结果，两处不会不一致。
                task.logs.append(
                    {
                        "event_id": task.next_event_id,
                        "level": str(safe_data.get("level") or "INFO"),
                        "stage": "runner",
                        "message": str(safe_data.get("message") or ""),
                    }
                )
                # 只留最近的一段：这份列表会整份写进 task_history.json，也会随任务
                # 状态返回。不封顶时长任务能把历史文件撑到几十 MB（审计 高-4）。
                # 完整日志另有任务日志文件和诊断包，这里只供界面回看。
                if len(task.logs) > MAX_TASK_LOG_LINES:
                    del task.logs[: len(task.logs) - MAX_TASK_LOG_LINES]
            now = time.time()
            task.updated_at = now
            task.next_event_id += 1
            if task.terminal and task.rerun_active:
                # A single-page rerun emits hundreds of log lines on a task that
                # is already terminal.  Without this the branch below would do a
                # full sanitize + read + rewrite of the history file for each
                # one; the page-operation settlement persists once before
                # releasing its busy flag.
                task.history_dirty = True
            elif task.terminal:
                # Persist before anyone can observe the event (the condition is
                # an RLock, so the nested acquire in _persist_task is fine).
                # Waking readers first let an SSE consumer see the terminal
                # event, tear down, and race the history write still in flight
                # on this thread.  This happens once per task, so the cost the
                # throttle below exists to avoid does not apply.
                self._persist_task(task)
            elif self._history_write_due(task, now):
                # Build the record under the condition so it is a consistent
                # snapshot, but keep the file read/rewrite outside: that is the
                # part that blocks this task's SSE stream and status endpoint.
                pending_record = self._history_snapshot(task)
            else:
                task.history_dirty = True
            self._wake_streams(task)
        if pending_record is not None:
            self._write_task_history(task, *pending_record)
        elif not task.terminal and history_cache_enabled():
            self._ensure_history_writer()

    @staticmethod
    def _history_write_due(task: ApiTask, now: float) -> bool:
        """Decide whether this event is worth a full history rewrite.

        A state or phase change is always worth it — the task center reads
        state from the persisted record.  Everything else (progress ticks, log
        lines) can wait, because it only makes the summary slightly stale,
        never wrong.  With the in-memory history the shared writer thread
        picks those up; without it, the per-task interval below does.
        """
        if _task_state_key(task) != task.last_persisted_state:
            return True
        if history_cache_enabled():
            return False
        return (now - task.last_persisted_at) >= HISTORY_WRITE_INTERVAL_SECONDS

    def _ensure_history_writer(self) -> None:
        """Start the shared history writer if it is not already running."""
        if self._shutdown.is_set():
            return
        with self._history_writer_guard:
            writer = self._history_writer
            if writer is not None and writer.is_alive():
                return
            writer = threading.Thread(
                target=self._history_writer_loop,
                name="task-history-writer",
                daemon=True,
            )
            self._history_writer = writer
            writer.start()

    def _history_writer_loop(self) -> None:
        """Every interval, fold all running tasks' held-back updates into one write.

        Two tasks running side by side still cost one file write per interval,
        not one each.  The thread ends once no task is running; the next held
        back event starts a new one.
        """
        while not self._shutdown.wait(self._history_flush_interval):
            self.flush_running_history()
            with self._lock:
                running = any(not task.terminal for task in self._tasks.values())
            if not running:
                break
        with self._history_writer_guard:
            if self._history_writer is threading.current_thread():
                self._history_writer = None

    def flush_running_history(self) -> None:
        """Snapshot every running task with unsaved updates, then write once."""
        with self._lock:
            tasks = [task for task in self._tasks.values() if not task.terminal]
        snapshots: list[tuple[ApiTask, int, dict[str, Any]]] = []
        for task in tasks:
            with task.condition:
                if task.terminal or not task.history_dirty:
                    continue
                snapshots.append((task, *self._history_snapshot(task)))
        if not snapshots:
            return
        try:
            with self._pending_history_lock:
                for task, version, record in snapshots:
                    if not self._history_current(task, version):
                        continue
                    self._history.upsert(record, write=False)
                    # A retry of an earlier failed write must not undo this update.
                    self._pending_history.pop(task.task_id, None)
                    self._history_warning_tasks.discard(task.task_id)
                self._history.flush()
        except (TaskHistoryError, OSError):
            if not self._history_writer_warned:
                self._history_writer_warned = True
                logger.warning("任务历史暂时无法保存；任务继续执行，结果保留在本次运行中。")
            return
        self._history_writer_warned = False
        now = time.time()
        for task, version, record in snapshots:
            with task.condition:
                if not self._history_current(task, version):
                    continue
                task.last_persisted_at = now
                task.history_dirty = task.updated_at != record["updated_at"]

    def flush_history(self) -> None:
        """Write out summaries whose last events were held back by the throttle."""
        with self._pending_history_lock:
            pending = list(self._pending_history.items())
        for key, record in pending:
            self._retry_pending_history(key, record)
        with self._lock:
            tasks = list(self._tasks.values())
        for task in tasks:
            with task.condition:
                if not task.history_dirty:
                    continue
            self._persist_task(task)

    def _get_task(self, task_id: str) -> ApiTask:
        with self._lock:
            task = self._tasks.get(str(task_id or ""))
        if task is None:
            raise TaskNotFoundError(task_id)
        return task


def _role_schedulers(lease: ScheduledTaskLease, role_groups: dict[str, object]) -> dict[str, Any]:
    """每个模型用途一个调度器：同一个池（同一地址 + 同一密钥）共用额度，按用途走各自的道。

    看图审核和生图在池里另有子上限（core.rate_lanes），文字请求不会被它们挤掉。
    """
    schedulers: dict[str, Any] = {}
    for role, group in role_groups.items():
        scheduler = lease.scheduler_for(group)
        schedulers[role] = scheduler.for_lane(role_lane(role)) if scheduler is not None else None
    return schedulers


def _apply_target_lang(settings: AppSettings, spec: Any, requested: str | None) -> str:
    """Put the task's target language where the surface reads it; return it.

    A requested language wins; otherwise a page with its own saved target
    (``per_surface``) copies it into the shared field.
    """
    if requested:
        if spec.target_lang_setting == "pdf":
            settings.pdf.target_lang = requested
        else:
            settings.target_lang = requested
    elif spec.target_lang_setting == "per_surface":
        settings.target_lang = surface_setting(settings, spec.key, "target_lang", settings.target_lang)
    return str(settings.pdf.target_lang if spec.target_lang_setting == "pdf" else settings.target_lang)


def _scanned_file_name(item: Any) -> str:
    """Return one scanned entry's file name without assuming a scanner type.

    Each surface returns its own item class (``FileItem`` / ``WordFileItem`` /
    the PDF scanner entry), and task-manager tests hand in bare objects.  Only
    the file name is taken: the task title must not leak a full local path.
    """
    raw = getattr(item, "path", None) or getattr(item, "name", "")
    value = str(raw or "").strip()
    return Path(value).name if value else ""


def _path_is_within(path: Path, root: Path) -> bool:
    """``path`` 是 ``root`` 本身或在它下面（两边都已 resolve）。"""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _selected_files_label(files: list[Any]) -> str:
    """任务标题里的来源说明：单文件报文件名，多文件报「首个文件名 等 N 个文件」。"""
    names = [name for name in (_scanned_file_name(item) for item in files) if name]
    if not names:
        # 扫描条目没有可读路径（测试替身或今后新增的条目形状）时退回计数说明，
        # 标题宁可粗略，也不能报错或落回英文占位串。
        return f"{len(files)} 个文件"
    if len(files) == 1:
        return names[0]
    return f"{names[0]} 等 {len(files)} 个文件"



# 各页面每个阶段在总进度条上占多少，见各 Surface 的 ``phase_weights``。阶段耗时差别
# 很大：PDF 的「翻译页面」要等图像模型一页页画，占了整个任务的绝大部分时间，按阶段
# 平均分的话进度条会在 25%~50% 之间爬完整个任务，最后一秒从 50% 冲到 100%。


def overall_progress_percent(
    surface: str, phase_index: int, phase_total: int, stage_percent: float
) -> float:
    """Fold one phase's progress into the whole task's 0-100 progress.

    ``phase_total <= 0`` means the runner reports whole-batch progress directly
    (CAD), so the stage percentage already is the overall one. Weights that do
    not line up with the reported phase count (a phase was added or dropped)
    fall back to equal weights rather than guessing.
    """
    if phase_total <= 0:
        return stage_percent
    try:
        weights = tuple(get_surface(surface).phase_weights)[:phase_total]
    except TaskInputError:
        weights = ()
    if len(weights) != phase_total:
        weights = (1.0,) * phase_total
    total = sum(weights) or 1.0
    index = max(1, min(phase_total, phase_index))
    done = sum(weights[: index - 1]) + weights[index - 1] * stage_percent / 100.0
    return min(100.0, max(0.0, 100.0 * done / total))


def _task_state_key(task: ApiTask) -> str:
    """What has to reach the file at once: the state and the current phase."""
    return f"{task.state}|{task.progress.get('phase_index', '')}"


def _persisted_state_key(record: dict[str, Any]) -> str:
    progress = record.get("progress")
    phase = progress.get("phase_index", "") if isinstance(progress, dict) else ""
    return f"{record.get('state')}|{phase}"


_ARCHIVE_BUSY = "较早的任务记录暂时读写不了，请稍后再试。"
#: 列表行用不到的字段；点开旧任务时界面再单独取整条记录。
def _with_file_id(entry: Any) -> Any:
    """逐文件结果带上文件标识（已有的不动）。"""
    if not isinstance(entry, dict) or entry.get("file_id") or not entry.get("source_path"):
        return entry
    return {**entry, "file_id": file_progress_id(entry["source_path"])}


_DETAIL_ONLY_FIELDS = frozenset({"logs", "model_snapshot", "live_connections", "file_progress", "progress"})


def _without_logs(record: dict[str, Any]) -> dict[str, Any]:
    if "logs" not in record:
        return record
    return {key: value for key, value in record.items() if key != "logs"}


def _event_type_for_message(message: Any) -> str:
    mapping = (
        (FileProgressMsg, "file_progress"),
        (ProgressMsg, "progress"),
        (StatusMsg, "status"),
        (ConnectionSwitchMsg, "connection_switch"),
        (LogMsg, "log"),
        (WordRecoveryStatusMsg, "word_recovery"),
        (PdfReviewStatusMsg, "pdf_review"),
        (PdfPageRecoveryStatusMsg, "pdf_page_recovery"),
        (DoneMsg, "done"),
        (ErrorMsg, "error"),
        (StoppedMsg, "stopped"),
    )
    for cls, event_type in mapping:
        if isinstance(message, cls):
            return event_type
    return "message"


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value):
        return _json_safe(asdict(value))
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


_SENSITIVE_VALUE_KEYS = {
    "api_key",
    "key_overrides",
    "source_text",
    "target_text",
    "old_target",
    "new_target",
    "raw_text",
    "raw_response",
    "model_response",
    "prompt",
    "system_prompt",
    "user_prompt",
    "source_path",
    "original_path",
    "input_path",
    "source_file",
}
_ARTIFACT_PATH_KEYS = {
    "output_dir",
    "translated_dir",
    "publication_dir",
    "review_dir",
    "summary_path",
    "checkpoint_path",
    # Word and PDF name their per-file artifact "output" (Excel uses "output_path").
    # Without it the redactor rewrote every Word output path to the literal
    # "[path]", and the task center printed that placeholder as if it were a path.
    "output",
    "output_path",
    # PDF 每份文件会写出两个产物：高清版走 "output"，压缩版走这个键。漏掉它的话产物表里
    # 压缩版那一行会显示成 "[path]"（界面把这个占位符当空值，等于压缩版从来没生成过）。
    "compressed_output",
    "translated_path",
    "report_path",
    "manifest_path",
    "custom_output_dir",
}
_API_SECRET_RE = re.compile(r"(?i)(?:bearer\s+|sk-[a-z0-9_-]{8,}|api[_ -]?key\s*[:=]\s*)[^\s,;]+")


_IGNORABLE_OUTPUT_LEFTOVERS = {".DS_Store", "Thumbs.db", "desktop.ini"}


def _drop_empty_output_dir(result: dict[str, Any]) -> dict[str, Any]:
    """Remove the timestamped output folder when the task wrote nothing into it.

    Runners create ``…_翻译输出_<时间>`` up front.  A task that failed or was
    stopped before its first file used to leave that empty folder next to the
    user's sources, and the banner still offered "打开输出目录" onto it.  Only
    a folder this app generated (the name marker) with no file anywhere inside
    is removed; anything else stays exactly as it is.
    """
    raw = result.get("output_dir") if isinstance(result, dict) else None
    if not raw:
        return result
    folder = Path(str(raw))
    if not is_generated_output_dir_name(folder.name):
        return result
    try:
        if not folder.is_dir():
            return result
        entries = list(folder.rglob("*"))
        if any(item.is_file() and item.name not in _IGNORABLE_OUTPUT_LEFTOVERS for item in entries):
            return result
        for item in sorted(entries, key=lambda path: len(path.parts), reverse=True):
            if item.is_dir():
                item.rmdir()
            else:
                item.unlink()
        folder.rmdir()
    except OSError:
        # 删不掉（权限、正好有人在往里写）就原样留着：多一个空文件夹不碍事，误删才碍事。
        return result
    cleaned = dict(result)
    cleaned["output_dir"] = ""
    for key in ("translated_dir", "publication_dir", "review_dir"):
        value = cleaned.get(key)
        if value and Path(str(value)).is_relative_to(folder):
            cleaned[key] = ""
    return cleaned


def _sanitize_task_data(value: Any, *, key: str = "") -> Any:
    """Remove content/credential/source-path fields from task-center data."""
    normalized_key = str(key or "").strip().lower()
    if normalized_key in _SENSITIVE_VALUE_KEYS:
        return None
    if isinstance(value, Path):
        return str(value) if normalized_key in _ARTIFACT_PATH_KEYS else None
    if is_dataclass(value):
        return _sanitize_task_data(asdict(value), key=key)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for child_key, child_value in value.items():
            child_name = str(child_key)
            lowered = child_name.lower()
            if lowered in _SENSITIVE_VALUE_KEYS:
                continue
            if (
                # 这两个字典的键是用途名（translation / image …），不是译文内容。
                normalized_key not in {"model_snapshot", "live_connections"}
                and lowered in {"source", "original", "translation", "translated", "content", "text"}
            ):
                continue
            if "prompt" in lowered or "response" in lowered and lowered != "response_status":
                continue
            if lowered == "local_operations":
                result[child_name] = _sanitize_local_operations(child_value)
                continue
            sanitized = _sanitize_task_data(child_value, key=lowered)
            if sanitized is not None:
                result[child_name] = sanitized
        return result
    if isinstance(value, (list, tuple, set)):
        return [
            item
            for item in (_sanitize_task_data(item, key=key) for item in value)
            if item is not None
        ]
    if isinstance(value, str):
        if normalized_key in _ARTIFACT_PATH_KEYS:
            return value
        text = _API_SECRET_RE.sub("[redacted]", value)
        text = redact_absolute_paths(text)
        return text[:300]
    return _json_safe(value)


def _local_operation_descriptors(result: dict[str, Any]) -> list[dict[str, str]]:
    """Return declarative operations for the Tauri shell; never execute them."""
    operations: list[dict[str, str]] = []
    mappings = (
        ("open_output", "output_dir"),
        ("reveal_output", "output_path"),
        ("open_report", "report_path"),
        ("open_manifest", "manifest_path"),
        ("open_summary", "summary_path"),
        ("open_review", "review_dir"),
        ("copy_output_path", "output_dir"),
    )
    for action, field_name in mappings:
        path = str(result.get(field_name) or "").strip()
        if path:
            operations.append({"action": action, "path": path})
    return operations


def _sanitize_local_operations(value: Any) -> list[dict[str, str]]:
    """Preserve only task-generated output artifact refs for Tauri actions."""
    if not isinstance(value, (list, tuple)):
        return []
    allowed_actions = {
        "open_output",
        "reveal_output",
        "open_report",
        "open_manifest",
        "open_summary",
        "open_review",
        "copy_output_path",
    }
    operations: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "")
        path = str(item.get("path") or "")
        if action in allowed_actions and path:
            operations.append({"action": action, "path": path})
    return operations


def _log_threads_still_running(tasks: list[Any]) -> None:
    """When a task did not stop in time, write down where its thread is waiting.

    A shutdown that uses its whole budget is otherwise a black box: the log
    only shows that it took 12 seconds, not which converter, model request or
    lock held it.  Only runs when something actually overstayed.
    """
    stuck = [task for task in tasks if not task.terminal or task.rerun_active]
    if not stuck:
        return
    import sys
    import traceback

    names = {thread.ident: thread.name for thread in threading.enumerate()}
    # The installed app records paths relative to its bundle ("core/x.py"), a
    # source run absolute ones; compare both the same way.
    markers = ("/core/", "/engines/", "/adapters/")
    for ident, frame in sys._current_frames().items():
        # The pump threads only wait on their runner's queue; the runner is what to show.
        if ident == threading.get_ident() or str(names.get(ident, "")).startswith(("api-task-", "api-rerun-")):
            continue
        frames = traceback.extract_stack(frame)
        # Only threads that are inside the app's own work, not uvicorn or idle pools.
        if not any(
            marker in "/" + entry.filename.replace("\\", "/") for entry in frames for marker in markers
        ):
            continue
        stack = "".join(traceback.format_list(frames[-12:]))
        logger.warning(f"关闭时任务未在时限内停下，线程 {names.get(ident, ident)} 停在：\n{stack}")


def _start_rule_session(
    settings: AppSettings, surface: str, options: TaskOptions, *, file_paths: list[Any] | None = None
) -> Any:
    """任务开始时取定「我的规则」：按这个页面的目标语言、补充要求挑出适用的规则。出错不影响开始任务。"""
    try:
        from core.user_rules.session import start_session

        if surface == "pdf":
            target_lang = str(getattr(settings.pdf, "target_lang", "") or settings.target_lang or "")
            preset = str(getattr(settings.pdf, "domain_preset", "") or "")
        else:
            target_lang = str(surface_setting(settings, surface, "target_lang", settings.target_lang) or "")
            preset = str(surface_setting(settings, surface, "domain_preset", "") or "")
        return start_session(
            target_lang=target_lang,
            surface=surface,
            preset=preset,
            use=bool(getattr(options, "use_user_rules", True)),
            file_paths=file_paths or (),
        )
    except Exception:  # noqa: BLE001 - 用户规则不能让任务开始不了
        logger.opt(exception=True).warning("我的规则：取规则失败，本次任务不用")
        return None
