"""The thread-and-queue shell every task runner shares.

A runner does its work on one background thread and reports through a
message queue: ``api.task_manager`` pumps ``get_message()`` while
``needs_poll()`` is true and turns each message into a task event.  Excel,
Word, PDF, CAD and TM cleaning used to each carry their own copy of that
shell; it lives here now so a new surface only writes ``_run()``.

Subclasses set ``self._queue``, ``self._thread`` and ``self._stop_event`` in
their ``__init__`` (``_init_runner_shell()`` does exactly that) and implement
``_run()``.  Optional capabilities stay optional: the task manager offers
pause, resume and end-paused only to runners that define ``pause()``,
``resume()`` and ``end_paused()``.
"""

from __future__ import annotations

import queue
import threading
from typing import Any

from loguru import logger

from core.connection_switch_report import connection_switch_reporting, current_switch_reporter
from core import call_ledger, outage_stop
from core.active_outage_watch import ACTIVE_WATCH
from core.call_ledger import format_timing_summary, format_usage_summary, task_ledger
from core.prompt_cache import usage_metering
from core.review_edit import record as review_record
from core.review_edit import replay as review_replay
from core.task_runner_messages import ConnectionSwitchMsg, DoneMsg, ErrorMsg, LogMsg, ProgressMsg, StatusMsg, StoppedMsg
from settings import provider_key_overrides


class BaseTaskRunner:
    """Background thread + message queue; subclasses implement ``_run()``."""

    # ``None`` keeps Python's default ``Thread-N`` name.
    _thread_name: str | None = None
    # Run ``_run()`` inside ``provider_key_overrides(self._key_overrides)`` so
    # the task's frozen connection keys win over keys.json for its lifetime.
    _uses_key_overrides = True

    _queue: queue.Queue
    _thread: threading.Thread | None
    _stop_event: threading.Event

    def _init_runner_shell(self) -> None:
        self._queue = queue.Queue()
        self._thread = None
        self._stop_event = threading.Event()

    # ── lifecycle ────────────────────────────────────────────────────────

    _start_prepared = False

    def prepare_start(self) -> None:
        """Reset flags before the manager makes this runner visible to stop()."""
        self._before_start()
        self._stop_event.clear()
        self._start_prepared = True

    def start(self) -> None:
        # Standalone callers still get the same reset on each start.
        if not self._start_prepared:
            self.prepare_start()
        self._start_prepared = False
        # 嵌在别的任务里跑时（PDF「转成 Word」开一个 Word 任务），调用记进外层任务的账本。
        self._parent_ledger_context = call_ledger.capture()
        self._parent_switch_reporter = current_switch_reporter()
        self._thread = threading.Thread(
            target=self._thread_main, daemon=True, name=self._thread_name
        )
        self._thread.start()

    def _before_start(self) -> None:
        """Reset subclass state (pause flags, stop reasons) before a start."""

    def _thread_main(self) -> None:
        # 任务里所有模型请求读回的缓存命中数，由 core.request_log 按翻译步骤写进日志。
        # 中途换到备用连接时报回任务（顶栏「正在用的模型」读它），见 core.connection_switch_report。
        # 账本（core.call_ledger）：每次模型调用一行，加各阶段用时；任务收尾时汇总进结果。
        parent = getattr(self, "_parent_ledger_context", None) or call_ledger.capture()
        with (
            call_ledger.restored(parent),
            usage_metering(),
            task_ledger() as ledger,
            connection_switch_reporting(getattr(self, "_parent_switch_reporter", None) or self._report_live_connection),
            # 嵌在外层任务里时用外层的：连不上时停的是外层，它再照用户按停止那样停里面的。
            outage_stop.watching(ACTIVE_WATCH.get() or self._watch_for_outage()),
        ):
            # 只有自己开的账本才由自己记阶段、收尾；嵌在外层任务里时交给外层。
            self._call_ledger = None if call_ledger.has_carried_values(parent) else ledger
            # 过程目录在线程开始前就建好的（CAD 在构造时建）：直接接上。
            existing = getattr(self, "_process_artifacts", None)
            work_dir = getattr(existing, "work_dir", None)
            if work_dir is not None and self._call_ledger is not None:
                ledger.attach(work_dir)
            # 「复核译文」：正常翻译时记下定稿状态，写回时按记录重走（core.review_edit）。
            with (
                review_record.activated(getattr(self, "review_recorder", None)),
                review_replay.activated(getattr(self, "review_replay_plan", None)),
            ):
                if self._uses_key_overrides:
                    with provider_key_overrides(getattr(self, "_key_overrides", None) or {}):
                        self._run()
                else:
                    self._run()

    def _review_engine(self, build: Any) -> Any:
        """建翻译模型。「复核译文」写回时不建，换成按记录交回的；正常翻译时外面包一层记录。"""
        plan = review_replay.current()
        if plan is not None:
            return plan.engine()
        engine = build()
        recorder = review_record.current()
        return outage_stop.guarded(recorder.wrap(engine) if recorder is not None else engine)

    def _stop_for_outage(self) -> None:
        self.stop()

    def _watch_for_outage(self) -> outage_stop.OutageWatch:
        """一直连不上模型服务时替用户按这个任务的「停止」（core.outage_stop）。"""

        def notify(level: str, text: str) -> None:
            self._log(level, text)
            self._queue.put(StatusMsg(f"状态：{text}"))

        self._outage = outage_stop.OutageWatch(stop=self._stop_for_outage, stopped=self._stop_event.is_set, notify=notify)
        return self._outage

    def _report_live_connection(self, role: str, connection_id: str, label: str, model: str) -> None:
        self._queue.put(
            ConnectionSwitchMsg(
                role=role, connection_id=connection_id, connection_label=label, model=model
            )
        )

    def _run(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        self._stop_event.set()

    def stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ── messages ─────────────────────────────────────────────────────────

    def needs_poll(self) -> bool:
        """Thread alive OR messages still queued, so a final DoneMsg is never missed."""
        return self.is_running() or not self._queue.empty()

    def get_message(self, timeout: float = 0.05) -> Any:
        """Next queued message, or ``None`` when nothing arrives within ``timeout``."""
        try:
            message = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        self._observe_for_ledger(message)
        watch = getattr(self, "_outage", None)
        if watch is not None and isinstance(message, StoppedMsg):
            message.message = watch.explain(message.message)
        self._note_output_fallback(message)
        return message

    def _note_output_fallback(self, message: Any) -> None:
        """收尾消息带上「首选输出位置写不进、改存到了哪里」（``output_fallback``）。

        各类 runner 记这件事的地方不一样（Excel/Word/PDF 的 ``_output_resolution``、扩展
        格式的 ``_fallback_used``、CAD 的 ``_translation_identity``），在取消息这一侧统一读，
        结果横幅和任务详情就能提示「已改存到桌面」并给出打开按钮。
        """
        if not isinstance(message, (DoneMsg, ErrorMsg, StoppedMsg)) or getattr(message, "output_fallback", "x"):
            return
        resolution = getattr(self, "_output_resolution", None)
        used = str(getattr(resolution, "fallback_used", "") or "") if resolution is not None else ""
        used = used or str(getattr(self, "_fallback_used", "") or "")
        identity = getattr(self, "_translation_identity", None)
        if not used and isinstance(identity, dict):
            used = str(identity.get("fallback_used") or "")
        message.output_fallback = used

    def _observe_for_ledger(self, message: Any) -> None:
        """阶段切换记进账本；任务收尾时把调用汇总和各阶段用时放进结果（``ledger``）。

        在取消息这一侧看（任务中心每 0.05 秒取一次），不用每个 runner 各自加计时点：
        阶段名就是进度条上的那几个（读取文件、翻译、生成文件……）。
        """
        ledger = getattr(self, "_call_ledger", None)
        if ledger is None:
            return
        if isinstance(message, ProgressMsg):
            ledger.mark_phase(message.phase_name.split(" · ")[0])
            return
        if isinstance(message, (DoneMsg, ErrorMsg, StoppedMsg)) and hasattr(message, "ledger"):
            try:
                data = ledger.summary(close=True)
            except Exception as exc:  # noqa: BLE001 - statistics never fail a finished task
                logger.warning(f"账本汇总失败：{exc!r}")
                return
            message.ledger = data
            for line in (format_usage_summary(data), format_timing_summary(data)):
                if line:
                    # 先只进 app.log；给用户看的那一行等 maple 定了措辞再放进运行日志。
                    logger.info(f"[账本] {line}")

    def _log(self, level: str, message: str, *, relay: bool = False) -> None:
        self._queue.put(LogMsg(level=level, message=message, relay=relay))
        logger.info(f"[{level}] {message}")

    def _finish_process_artifacts(self, status: str) -> None:
        """给过程目录（续译记录）记下收尾状态，要在发收尾消息之前调：

        界面一收到「完成」就可能去查有没有没翻完的任务，晚记一步，刚翻完的会被当成中断。
        记不上只写日志，不能挡住收尾消息；那份记录还算没做完，下次仍可接着翻。
        """
        artifacts = getattr(self, "_process_artifacts", None)
        if artifacts is None:
            return
        try:
            artifacts.finish(status)
        except Exception as exc:  # noqa: BLE001 - bookkeeping never blocks the terminal message
            logger.warning(f"续译记录收尾失败（{status}）：{exc!r}")

    def _retire_stale_terms(self) -> None:
        """本次重译的过期整段词条，在新译文入库前删掉（见 TaskTermSession.retire_stale_entries）。"""
        session = getattr(self, "_term_session", None)
        if session is not None:
            session.retire_stale_entries()

    def _finish_terms(self) -> dict[str, object]:
        """记忆库词条的采用情况（结果里的 ``terms``）；整个任务只算一次。

        停止、失败、完成三条收尾路都会走到这里；使用次数只能记一次。任务没走到
        查记忆库那一步时返回空字典。
        """
        cached = getattr(self, "_term_result", None)
        if cached is not None:
            return cached
        session = getattr(self, "_term_session", None)
        memory = getattr(self, "_term_memory", None)
        result: dict[str, object] = {}
        if memory is not None:
            # 一份文件一个会话的路径（CAD、PDF 原位替换）：见 core.term_session.DocumentTermMemory。
            try:
                result = memory.finish()
            except Exception as exc:  # noqa: BLE001 - statistics never fail a finished task
                logger.warning(f"汇总记忆库结果失败：{exc!r}")
                result = {}
        elif session is not None:
            pair_for_text = getattr(self, "_term_pair_for_text", None) or (lambda _text: None)
            result = session.finish(
                pair_for_text=pair_for_text,
                locations_for_text=getattr(self, "_term_locations_for_text", None),
            )
        self._term_result = result
        return result
