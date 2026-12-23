"""任务运行时记下「复核译文」要用的东西。

任务管理器在任务开始前给执行器挂上一个 :class:`Recorder`，执行器线程里它是「当前记录器」：

- 核心翻译前后（``TaskCoreFlow.translate``、``CoreFlow._translate``）拍下定稿状态（``core_state``）；
- 模型外面包一层 :class:`RecordingEngine`：核心以外的请求（语言识别、文档说明、文件名和工作表名、
  页眉页脚、编号写法……）连同回答记下来，写回时同样的请求原样交回，不再问模型。核心里的请求不记
  （写回时核心不翻译）。

记不下来（回答存不下、出错）只影响能不能写回，不影响翻译本身。
"""

from __future__ import annotations

import hashlib
import json
import pickle
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from loguru import logger

from core.review_edit import core_state

_local = threading.local()


def current() -> Recorder | None:
    return getattr(_local, "recorder", None)


@contextmanager
def activated(recorder: Recorder | None) -> Iterator[None]:
    previous = current()
    _local.recorder = recorder
    try:
        yield
    finally:
        _local.recorder = previous


def shell_runner(shell: Any) -> Any:
    """核心那层壳背后的执行器（Excel、Word 的壳叫 ``runner``，扩展格式的叫 ``_runner``）。"""
    return getattr(shell, "runner", None) or getattr(shell, "_runner", None)


def call_key(method: str, args: tuple, kwargs: dict) -> str:
    """一次模型请求的指纹：方法名 + 参数（回调、对象只记类型）。"""

    def default(value: Any) -> Any:
        if isinstance(value, (set, frozenset)):
            return sorted(map(str, value))
        return f"<{type(value).__name__}>"

    payload = json.dumps([method, list(args), kwargs], ensure_ascii=False, sort_keys=True, default=default)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class RecordingEngine:
    """包住模型：转手每个请求；记录器开着时把请求和回答记下来。"""

    # engines.base_engine.engine_supports_chat、strong_retry.rewrap 据此看里面那个引擎
    _delegates_capabilities = True

    def __init__(self, inner: Any, recorder: Recorder) -> None:
        self.inner = inner
        self._review_recorder = recorder

    def __getattr__(self, name: str) -> Any:
        value = getattr(self.inner, name)
        if name.startswith("_") or not callable(value):
            return value
        recorder = self._review_recorder

        def call(*args: Any, **kwargs: Any) -> Any:
            if not recorder.recording:
                return value(*args, **kwargs)
            key = call_key(name, args, kwargs)
            try:
                result = value(*args, **kwargs)
            except Exception as exc:
                recorder.note_call(key, "error", exc)
                raise
            recorder.note_call(key, "ok", result)
            return result

        return call


class Recorder:
    """一个任务的记录：任务请求（任务管理器填）、核心状态和核心以外的模型回答（执行器线程里填）。"""

    def __init__(self, task_id: str, request: dict[str, Any]) -> None:
        self.task_id = task_id
        self.request = request
        self.calls: dict[str, tuple[str, bytes]] = {}
        #: 每一步的结果（``replay.recall``）和每个文件认出的语言：写回时先用这些，不靠请求的指纹。
        self.answers: dict[str, bytes] = {}
        self.languages: list[dict[str, Any]] | None = None
        self.failed = ""
        self.flow = ""
        self.task_core: dict[str, Any] | None = None
        self.file_cores: dict[str, dict[str, Any]] = {}
        self.after_marks: dict[str, Any] | None = None
        self.engine_name = ""
        self.chat_capable = False
        self._paused = 0
        self._lock = threading.Lock()
        self._before: dict[str, Any] = {}

    # ── 模型请求 ──

    @property
    def recording(self) -> bool:
        return self._paused == 0 and not self.failed

    def wrap(self, engine: Any) -> Any:
        if engine is None or isinstance(engine, RecordingEngine):
            return engine
        from engines.base_engine import engine_supports_chat

        self.engine_name = str(getattr(engine, "engine_name", "") or "")
        self.chat_capable = engine_supports_chat(engine)
        return RecordingEngine(engine, self)

    def note_call(self, key: str, kind: str, value: Any) -> None:
        try:
            data = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
        except Exception as exc:  # noqa: BLE001 - 存不下就写不回
            if kind == "error":
                data = pickle.dumps(RuntimeError(str(value)))
            else:
                self.fail(f"model_answer_unpicklable:{type(value).__name__}")
                logger.debug(f"[复核译文] 模型回答存不下：{exc!r}")
                return
        with self._lock:
            self.calls.setdefault(key, (kind, data))

    def note_answer(self, key: str, value: Any) -> None:
        try:
            self.answers[key] = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
        except Exception as exc:  # noqa: BLE001 - 存不下就照旧按请求的指纹找
            logger.debug(f"[复核译文] 这一步的结果存不下：{exc!r}")

    def note_languages(self, results: list[Any]) -> None:
        if all(result is not None for result in results):  # 缺一个文件就不记
            self.languages = [result.to_dict() for result in results]

    def fail(self, reason: str) -> None:
        if not self.failed:
            self.failed = reason
            logger.info(f"[复核译文] 这次任务不能直接写回：{reason}")

    # ── 核心（整个任务去重：Excel、Word） ──

    def task_core_begin(self, job: Any) -> None:
        self.flow = "task"
        self._paused += 1
        runner = shell_runner(job.shell)
        # 只记核心改过的字段：核心之前就有的（读文件时的临时副本路径、每个文件的原文）写回时会重新生成。
        self._before = {
            "issues": len(job.issues),
            "job": core_state.capture(job),
            "shell": core_state.capture(job.shell),
            "runner": core_state.capture(runner, plain_only=True) if runner is not None else {},
        }

    def task_core_end(self, job: Any) -> None:
        self._paused = max(0, self._paused - 1)
        shell = job.shell
        runner = shell_runner(shell)
        try:
            self.task_core = {
                "job": core_state.changed(self._before.get("job") or {}, core_state.capture(job)),
                "shell": core_state.changed(self._before.get("shell") or {}, core_state.capture(shell)),
                # 界面列表要用：哪段在哪个文件、按什么先后、在文中哪几处（核心没改过它们也要）。
                "layout": {
                    name: data
                    for name, data in core_state.capture(shell).items()
                    if name in {"file_texts", "segment_locations"}
                },
                "all_job": {
                    name: data for name, data in core_state.capture(job).items() if name in {"texts", "ordered"}
                },
                "runner": (
                    core_state.changed(self._before.get("runner") or {}, core_state.capture(runner, plain_only=True))
                    if runner is not None else {}
                ),
                "issues": pickle.dumps(list(job.issues[self._before.get("issues", 0):])),
                "marks": core_state.capture_mark_engine(getattr(runner, "_inline_mark_engine", None)),
            }
        except Exception as exc:  # noqa: BLE001 - 拍不下就只能看
            self.fail(f"core_state:{exc!r}")

    def task_core_failed(self) -> None:
        self._paused = max(0, self._paused - 1)
        self.fail("core_failed")

    def file_core_failed(self, job: Any) -> None:
        self._paused = max(0, self._paused - 1)
        self.file_cores.pop(str(job.path), None)

    def note_marks(self, mark_engine: Any) -> None:
        """Word：定稿后补完段内格式标记那一刻（写回时不再补，直接用这一份）。"""
        try:
            self.after_marks = core_state.capture_mark_engine(mark_engine)
        except Exception as exc:  # noqa: BLE001
            self.fail(f"marks:{exc!r}")

    @contextmanager
    def paused(self) -> Iterator[None]:
        self._paused += 1
        try:
            yield
        finally:
            self._paused = max(0, self._paused - 1)

    # ── 核心（按文件：PPT、字幕、文本和其他扩展） ──

    def file_core_begin(self, job: Any) -> None:
        self.flow = "file"
        self._paused += 1
        runner = shell_runner(job.shell)
        self._before[str(job.path)] = core_state.capture(runner, plain_only=True) if runner is not None else {}

    def file_core_end(self, job: Any) -> None:
        self._paused = max(0, self._paused - 1)
        runner = shell_runner(job.shell)
        try:
            self.file_cores[str(job.path)] = {
                "job": core_state.capture(job),
                "runner": (
                    core_state.changed(self._before.get(str(job.path)) or {}, core_state.capture(runner, plain_only=True))
                    if runner is not None else {}
                ),
            }
        except Exception as exc:  # noqa: BLE001
            self.fail(f"file_core:{exc!r}")

    def file_written(self, job: Any) -> None:
        """补完段内格式之后、写出之前：每个单元最后的带格式译文。"""
        entry = self.file_cores.get(str(job.path))
        if entry is None:
            return
        entry["marked"] = {
            unit.id: (unit.translation, unit.marked_translation)
            for unit in job.written
            if getattr(unit, "marked_translation", None)
        }
        entry["written"] = [
            (unit.id, unit.text, unit.translation, unit.status) for unit in job.written
        ]
        entry["sent"] = dict(job.sent)
        entry["masks"] = {key: list(value) for key, value in job.masks.items()}
        entry["reasons"] = dict(job.reasons)
