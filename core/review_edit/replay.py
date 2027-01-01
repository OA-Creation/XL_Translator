"""写回时：核心不再翻译，从记录里取定稿状态，改过的那几段换成改后的译文。

写回线程里 :func:`current` 是这次的 :class:`Plan`。核心（``TaskCoreFlow.translate``、
``CoreFlow._translate``）看到它就不走翻译那一段，执行器建模型时换成 :class:`ReplayEngine`：
核心以外的请求（语言识别、文件名……）照记录原样交回；记录里没有的请求（多半是改过的文字
牵动的）记一笔，写回算失败、不覆盖输出文件。
"""

from __future__ import annotations

import pickle
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from loguru import logger

from core.api_concurrency_control import is_api_concurrency_limit_error
from core.review_edit import core_state
from core.review_edit import record as review_record
from core.review_edit.record import call_key, shell_runner
from core.review_edit.store import CONFIRMED, KEEP_SOURCE

_local = threading.local()


def current() -> Plan | None:
    return getattr(_local, "plan", None)


@contextmanager
def activated(plan: Plan | None) -> Iterator[None]:
    previous = current()
    _local.plan = plan
    try:
        yield
    finally:
        _local.plan = previous


def recall(step: str, about: list[Any], compute: Callable[[], Any]) -> Any:
    """核心以外的一步（文件名、页眉、编号写法……）：翻译时记下结果，写回时直接交回。

    按「哪一步、问的是什么」认，不看提示词：升级后提示词改了、设置改了、记忆库变了，都还找得到。
    以前的任务没有这份记录，照旧走 ``compute``，按请求的指纹找当时的回答。
    """
    key = call_key(step, tuple(about), {})
    plan = current()
    if plan is not None:
        data = (plan.replay.get("answers") or {}).get(key)
        return compute() if data is None else pickle.loads(data)
    result = compute()
    recorder = review_record.current()
    if recorder is not None and recorder.recording:
        recorder.note_answer(key, result)
    return result


def can_recall(step: str, about: list[Any]) -> bool:
    """翻译时总是 True；写回时，这一步当时问过、有记录才是 True。"""
    plan = current()
    return plan is None or call_key(step, tuple(about), {}) in (plan.replay.get("answers") or {})


def note_languages(results: list[Any]) -> None:
    """翻译时记下每个文件认出的语言（和任务的文件一一对应），写回时直接用。"""
    recorder = review_record.current()
    if recorder is not None:
        recorder.note_languages(results)


def _languages_in_result(result: Mapping[str, Any]) -> list[Any] | None:
    """任务结果里每个文件的语言识别结果。以前的任务只有这里记着，记录里只有请求的指纹。"""
    language = result.get("language")
    if not isinstance(language, Mapping) or language.get("mode") != "automatic":
        return None
    files = language.get("files")
    return [item.get("preflight") if isinstance(item, Mapping) else None for item in files] if isinstance(files, list) else None


class ReplayMiss(RuntimeError):
    """写回时要问模型的请求，记录里没有。"""


class _Chat:
    engine_name = ""

    def chat(self, system: str, user: str) -> str:  # pragma: no cover - 只为让 engine_supports_chat 认出来
        raise ReplayMiss("chat")


class _NoChat:
    engine_name = ""


class ReplayEngine:
    """写回时的「模型」：只按记录交回，不发任何请求。"""

    _delegates_capabilities = True

    def __init__(self, plan: Plan) -> None:
        self._plan = plan
        self.inner = _Chat() if plan.chat_capable else _NoChat()
        self.engine_name = plan.engine_name or "review-rewrite"

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        plan = self._plan

        def call(*args: Any, **kwargs: Any) -> Any:
            return plan.answer(name, args, kwargs)

        return call


def remask(text: str, found: list[str]) -> str:
    """改后的译文里，受保护的片段（行内代码、链接）换回 ``⟦i⟧``；编号按原文那次的顺序。"""
    if not found:
        return text
    used: set[int] = set()

    def index_for(fragment: str) -> int | None:
        for position, value in enumerate(found, start=1):
            if value == fragment and position not in used:
                used.add(position)
                return position
        return None

    pattern = re.compile("|".join(re.escape(item) for item in sorted(set(found), key=len, reverse=True)))

    def replace(match: re.Match[str]) -> str:
        position = index_for(match.group(0))
        return f"⟦{position}⟧" if position is not None else match.group(0)

    return pattern.sub(replace, text)


def _changed(edits: Mapping[str, str]) -> dict[str, str]:
    """译文真改了的那几条（「没问题」的译文没变，段内格式标记照用记录里的）。"""
    return {key: value for key, value in edits.items() if value != CONFIRMED}


class Plan:
    """一次写回：记录 + 用户的修改。``edits`` 按核心的原文键：整个任务去重时是原文，按文件时是
    ``{文件路径: {送去翻译的文字: 改后}}``。"""

    def __init__(
        self, replay: Mapping[str, Any], edits: Mapping[str, Any], task_result: Mapping[str, Any] | None = None
    ) -> None:
        self.replay = replay
        #: 以前版本留下的记录：没有每一步的结果，只有请求的指纹。
        self.legacy = "answers" not in replay
        self.task_result = task_result or {}
        self._languages = replay.get("languages") or _languages_in_result(task_result or {})
        self.edits = edits
        self.chat_capable = bool(replay.get("chat_capable"))
        self.engine_name = str(replay.get("engine_name") or "")
        self.misses: list[str] = []
        #: 以前的任务里推出来、不确定的步骤：原文件 → 核对（重新生成的, 现有成品）是否一样的函数。
        self.checks: dict[str, list[Callable[[Path, Path], bool]]] = {}
        self._asked: set[str] = set()
        self._lock = threading.Lock()

    def engine(self) -> ReplayEngine:
        return ReplayEngine(self)

    def miss(self, step: str) -> None:
        """记录里没有、或者分不清：这次写回算失败，不覆盖输出文件。"""
        with self._lock:
            self.misses.append(step)
        logger.info(f"[复核译文] 写回时记录里没有这次请求（{step}）")

    def unsure(self, path: Any, check: Callable[[Path, Path], bool]) -> None:
        """这份文件的这一步是推出来的：和现有成品核对过才能写回（``rewrite._check_guesses``）。"""
        with self._lock:
            self.checks.setdefault(str(path), []).append(check)

    def asked_before(self, step: str, *about: Any) -> bool:
        """这次写回里同样的问题是不是已经问过（以前的任务，同样的请求只记着第一次的回答）。"""
        key = call_key(step, about, {})
        with self._lock:
            seen = key in self._asked
            self._asked.add(key)
        return seen

    def file_languages(self, file_count: int) -> list[Mapping[str, Any]] | None:
        """每个文件当时认出的语言，和任务的文件一一对应；没记全就是 None（照旧按请求的指纹找）。"""
        found = self._languages
        if not isinstance(found, list) or len(found) != file_count:
            return None
        if not all(isinstance(item, Mapping) and isinstance(item.get("source_langs"), list) for item in found):
            return None
        return found

    def answer(self, method: str, args: tuple, kwargs: dict) -> Any:
        key = call_key(method, args, kwargs)
        entry = (self.replay.get("calls") or {}).get(key)
        if method == "chat" and entry is not None and entry[0] == "error" and is_api_concurrency_limit_error(pickle.loads(entry[1])):
            entry = None  # 页眉那步限流后会再问，这里只记着第一次的报错：不知道后来答了什么，当作没有
        if entry is None:
            self.miss(method)
            raise ReplayMiss(method)
        kind, data = entry
        value = pickle.loads(data)
        if kind == "error":
            raise value if isinstance(value, BaseException) else RuntimeError(str(value))
        return value

    # ── 整个任务去重（Excel、Word） ──

    def task_edits(self) -> dict[str, str]:
        return {str(key): str(value) for key, value in (self.edits.get("task") or {}).items()}

    def apply_task(self, job: Any) -> None:
        core = self.replay.get("task_core") or {}
        shell = job.shell
        runner = shell_runner(shell)
        recorded = (core.get("all_job") or {}).get("texts")
        if recorded is not None:
            then, now = set(pickle.loads(recorded)), set(job.texts)
            # 新版本读文件的办法变了（例如 Word 智能标记里的字以前读不到），记录里的原文就和这次读到的
            # 对不上：对不上的那几段会退回原文，不能覆盖成品。Word 多读出来的也算：以前可能缺了字、
            # 正好和别处的一段相同。
            if then - now or ((self.replay.get("request") or {}).get("surface") == "word" and now - then):
                self.miss("source_text")
        core_state.restore(job, core.get("job") or {})
        core_state.restore(shell, core.get("shell") or {})
        if runner is not None:
            core_state.restore(runner, core.get("runner") or {})
        edits = {key: value for key, value in self.task_edits().items() if key in job.translations or key in job.texts}
        for key, value in edits.items():
            if value != CONFIRMED:  # 「没问题」：译文照旧，只去掉复核记号
                job.translations[key] = key if value == KEEP_SOURCE else value
            job.marks.pop(key, None)
        if edits:
            sources = set(edits)
            job.issues[:] = [
                issue for issue in job.issues if not any(core_state.issue_is_about(issue, source) for source in sources)
            ]
            core_state.drop_from_collections(shell, sources)
            if runner is not None:
                core_state.drop_from_collections(runner, sources)
        if runner is not None and core.get("marks") is not None:
            self._restore_marks(runner, core.get("marks"), _changed(edits))

    def restore_after_marks(self, runner: Any) -> None:
        """Word：补段内格式标记那一步不再做，用记录里补好的那份。"""
        snapshot = self.replay.get("after_marks")
        if snapshot is not None:
            self._restore_marks(runner, snapshot, _changed(self.task_edits()))

    def _restore_marks(self, runner: Any, snapshot: Any, edits: Mapping[str, str]) -> None:
        from core.word_inline_marks import InlineMarkEngine

        engine = getattr(runner, "_inline_mark_engine", None)
        if engine is None:
            engine = InlineMarkEngine(self.engine(), dict(snapshot.get("_marked_sources") or {}))
            runner._inline_mark_engine = engine
        core_state.restore_mark_engine(engine, snapshot, edits)

    # ── 按文件（PPT、字幕、文本和其他扩展） ──

    def apply_file(self, job: Any) -> None:
        path = str(job.path)
        core = (self.replay.get("file_cores") or {}).get(path) or {}
        written = core.get("written")
        if written is not None and [tuple(entry[:2]) for entry in written] != [(unit.id, unit.text) for unit in job.units]:
            # 升级后读文件的分段变了：记录里的译文对不上现在的段，写回会把译好的变回原文。
            self.miss("units")
        core_state.restore(job, core.get("job") or {})
        runner = shell_runner(job.shell)
        if runner is not None:
            core_state.restore(runner, core.get("runner") or {})
        masks_by_sent: dict[str, list[str]] = {}
        for unit_id, sent in job.sent.items():
            masks_by_sent.setdefault(sent, list(job.masks.get(unit_id) or ()))
        for key, value in (self.edits.get("files") or {}).get(path, {}).items():
            if key not in job.texts:
                continue
            if value == KEEP_SOURCE:
                job.translations[key] = key
                job.origins[key] = "manual"
            elif value != CONFIRMED:
                job.translations[key] = remask(str(value), masks_by_sent.get(key) or [])
                job.origins[key] = "manual"
            for table in (job.reasons, job.review_drafts, job.review_accepted):
                table.pop(key, None)
            job.unfinished.discard(key)
            job.echoed.discard(key)

    def file_marks(self, job: Any) -> None:
        """补段内格式标记那一步不再做：译文没改的单元用记录里补好的，改了的按整段写。"""
        core = (self.replay.get("file_cores") or {}).get(str(job.path)) or {}
        marked = core.get("marked") or {}
        for unit in job.written:
            entry = marked.get(unit.id)
            if entry is not None and entry[0] == unit.translation:
                unit.marked_translation = entry[1]
            elif unit.translation == unit.text and job.marked.get(unit.id) is not None:
                source = next((item for item in job.units if item.id == unit.id), None)
                unit.marked_translation = getattr(source, "marked", None)
