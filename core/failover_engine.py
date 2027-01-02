"""A translation engine that moves down a connection chain when one dies.

The wrapper keeps the frozen candidate chain a task started with, so a
runtime switch can only ever land on a connection that already existed and
was already validated at start.  It never reads settings again, which is what
keeps a running task insulated from edits made in the panel meanwhile.
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable, Sequence
from typing import TypeVar

from loguru import logger

from core.text_transport import cancellable_text_operation

from core.connection_outage import never_connected
from core.connection_pool import (
    FAILURE_ENDPOINT,
    NON_RECOVERABLE_FAILURES,
    classify_connection_failure,
    endpoint_identity,
    failover_candidates,
    record_connection_result,
    should_switch_connection,
)
from engines.base_engine import TranslationEngine
from core.language_preflight import TranslationLanguageResult
from settings import ModelConnection

_T = TypeVar("_T")
#: 这条连接的引擎建不起来（配置缺了、参数不对）：整个任务里都不会好。
_FAILURE_BUILD = "build"


def _brief(exc: BaseException) -> str:
    """日志里写的报错：状态码（有的话）和第一行，看得出是哪种错让连接切走的（429、503、断网……）。"""
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    first = (str(exc).strip().splitlines() or [""])[0][:160]
    text = f"{type(exc).__name__}: {first}"
    return f"HTTP {status} {text}" if status else text


def _mark_no_replay(exc: BaseException) -> None:
    try:
        exc.no_replay = True  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover - exceptions with __slots__
        pass


def concrete_base_engine_members() -> frozenset[str]:
    """Public members ``TranslationEngine`` already defines with a body.

    ``__getattr__`` only fires for names ordinary lookup fails to find, so
    every one of these shadows the wrapper's delegation and must be
    re-implemented on :class:`FailoverTranslationEngine`.  The test-suite
    asserts on this set, which turns a future concrete helper on the base
    class into a red test instead of a document that silently ships untouched
    source text.
    """
    abstract = getattr(TranslationEngine, "__abstractmethods__", frozenset())
    members: set[str] = set()
    for name, value in vars(TranslationEngine).items():
        if name.startswith("_") or name in abstract:
            continue
        if inspect.isfunction(value) or isinstance(value, (property, staticmethod, classmethod)):
            members.add(name)
    return frozenset(members)


class FailoverTranslationEngine(TranslationEngine):
    """Delegate to one connection's engine, moving on when it stops working."""

    def __init__(
        self,
        *,
        build_engine_for: Callable[[ModelConnection], TranslationEngine],
        candidates: Sequence[ModelConnection],
        on_switch: Callable[[ModelConnection, ModelConnection, str, str], None] | None = None,
    ) -> None:
        usable = [conn for conn in candidates if conn is not None]
        if not usable:
            raise ValueError("连接链为空，无法构建引擎。")
        self._build_engine_for = build_engine_for
        self._candidates = list(usable)
        self._on_switch = on_switch
        self._exhausted: set[str] = set()
        # 每条用过又失败的连接是怎么失败的：链上都试过以后，回到还可能恢复的那条（见 _recoverable）。
        self._failed_kind: dict[str, str] = {}
        # Batches run on a thread pool, so failures on one connection arrive
        # from several threads at once; every switch decision happens under
        # this lock and is attributed to the connection the call actually used.
        self._lock = threading.Lock()
        self._current = self._candidates[0]
        self._engine = build_engine_for(self._current)

    @property
    def current_connection(self) -> ModelConnection:
        with self._lock:
            return self._current

    @property
    def engine_name(self) -> str:
        with self._lock:
            engine = self._engine
        return getattr(engine, "engine_name", "")

    def __getattr__(self, item: str):
        # Anything the wrapper does not define belongs to the live engine.
        return getattr(self.__dict__["_engine"], item)

    @cancellable_text_operation
    def _call_with_failover(self, invoke: Callable[[TranslationEngine], _T]) -> _T:
        """Run ``invoke`` on the live engine, moving down the chain on failure."""
        tried: set[str] = set()
        unsent: dict[str, Exception] = {}  # 这一次里没连上的连接 → 它自己的错误
        while True:
            with self._lock:
                engine = self._engine
                connection = self._current
            tried.add(connection.id)
            try:
                result = invoke(engine)
            except Exception as exc:  # noqa: BLE001 - the failure is classified below
                record_connection_result(connection, exc)
                failure_kind = classify_connection_failure(exc, connection=connection)
                if never_connected(exc):
                    unsent[connection.id] = exc
                if not should_switch_connection(failure_kind):
                    # Rate limits and blips stay with the caller's own retry
                    # and backoff; burning a connection would not help.
                    raise
                if not self._switch_after(connection, exc, failure_kind, tried):
                    # 整条链都试过了。标成「不要拆批重发」：拆小这一批换不来别的结果，
                    # 以前这里会被引擎调度当成普通 5xx 二分重发，一批最多拨 15 次已知
                    # 失效的连接（审计 高-5）。保留原异常本身，用户看到的报错不变；
                    # 下一批仍会在当前连接上试一次，网关恢复后自然接上。
                    # 已经回到一条只是没连上的连接（备用的密钥失效、没余额）：报它自己的错误，照常重试；
                    # 报备用的「密钥被拒」会让主连接断一下网就停掉整个任务。
                    own = unsent.get(self.current_connection.id, exc)
                    _mark_no_replay(own)
                    if own is not exc:
                        raise own from None
                    raise
            else:
                record_connection_result(connection)
                return result

    def translate_batch(
        self,
        texts: list[str],
        target_lang: str,
        system_prompt: str,
        source_lang: str = "zh",
    ) -> dict[str, str]:
        return self._call_with_failover(
            lambda engine: engine.translate_batch(
                texts,
                target_lang,
                system_prompt,
                source_lang=source_lang,
            )
        )

    # ``chat`` and ``translate_batch_with_sources`` carry a body on
    # ``TranslationEngine``, so attribute lookup resolves them on the base class
    # and ``__getattr__`` never runs.  Without these overrides the wrapper
    # answered every automatic-language batch with the base class'
    # NotImplementedError, and the Excel fallback turned that into source text
    # presented as translation.  They must delegate to the *live* engine rather
    # than reuse the base implementation, because concrete engines override both.
    def chat(self, system: str, user: str) -> str:
        return self._call_with_failover(lambda engine: engine.chat(system, user))

    def translate_batch_with_sources(
        self,
        texts: list[str],
        target_lang: str,
        system_prompt: str,
        source_lang: str = "auto",
    ) -> list[TranslationLanguageResult]:
        return self._call_with_failover(
            lambda engine: engine.translate_batch_with_sources(
                texts,
                target_lang,
                system_prompt,
                source_lang=source_lang,
            )
        )

    def _recoverable(self) -> ModelConnection | None:
        """链上每条都失败过时该用哪条：按链的顺序第一条还可能恢复的。

        服务器连不上、断网（endpoint）过一会儿就好；密钥被拒（credential）、引擎建不起来的，整个任务里都
        不会好。以前链上都失败过就一直停在最后一条上：主连接断了一下网切到备用，备用的密钥早失效了，
        之后每一批都发给这条死掉的备用，主连接网好了也回不去，整份文件几乎没译（讲义 Mac 复查，2026-11-29）。"""
        for candidate in self._candidates:
            if self._failed_kind.get(candidate.id) not in (*NON_RECOVERABLE_FAILURES, _FAILURE_BUILD):
                return candidate
        return None

    def _switch_after(
        self,
        failed: ModelConnection,
        exc: BaseException,
        failure_kind: str,
        tried: set[str] | frozenset[str] = frozenset(),
    ) -> bool:
        """Move off ``failed``; return False when no viable connection is left.

        ``tried``: connections this call already used; going back to one that may
        have recovered skips them, so one call never circles the chain."""
        with self._lock:
            return self._switch_from_locked(failed, exc, failure_kind, tried)

    def _switch_from_locked(
        self,
        failed: ModelConnection,
        exc: BaseException,
        failure_kind: str,
        tried: set[str] | frozenset[str] = frozenset(),
    ) -> bool:
        self._exhausted.add(failed.id)
        self._failed_kind[failed.id] = failure_kind
        if failure_kind == FAILURE_ENDPOINT:
            # The server is down, so every account on it is out, not just this one.
            dead_endpoint = endpoint_identity(failed)
            for candidate in self._candidates:
                if endpoint_identity(candidate) == dead_endpoint:
                    self._exhausted.add(candidate.id)
                    self._failed_kind.setdefault(candidate.id, FAILURE_ENDPOINT)

        if self._current.id != failed.id and self._current.id not in self._exhausted:
            # Another thread already moved off the connection this call was
            # using; retry on the one it picked instead of burning it too.
            return True

        # 用循环而非递归尝试候选：某个候选「构建失败」只代表它自己不可用
        # (配置缺失、参数非法等自身问题),不代表它所在的网关宕机——不能
        # 像 FAILURE_ENDPOINT 那样牵连同网关的其它候选,否则一个候选构建
        # 失败会把整条网关的全部连接标成耗尽,可用的候选一次都没试就被
        # 跳过。
        while True:
            remaining = failover_candidates(
                self._candidates,
                failed_connection_id=failed.id,
                failure_kind=failure_kind,
                exhausted_connection_ids=frozenset(self._exhausted),
            )
            settle = False
            if remaining:
                target = remaining[0]
            else:
                recoverable = self._recoverable()
                if recoverable is None:
                    logger.error(
                        "连接链已全部失效：last={} kind={} error={}",
                        failed.display_label,
                        failure_kind,
                        _brief(exc),
                    )
                    return False
                target = recoverable
                # 这一次已经试过它：不再当场重试，只让之后的请求从它开始（不在链上来回兜圈）
                settle = target.id in tried
                if target.id == self._current.id:
                    return not settle
            try:
                engine = self._build_engine_for(target)
            except Exception as build_error:  # noqa: BLE001 - try the next candidate
                logger.warning(
                    "切换连接失败，跳过该候选继续尝试下一个：target={} error={}",
                    target.display_label,
                    build_error,
                )
                self._exhausted.add(target.id)
                self._failed_kind[target.id] = _FAILURE_BUILD
                continue

            previous, self._current = self._current, target
            self._engine = engine
            logger.warning(
                "已切换连接：{} -> {}（原因：{}，{} 报错：{}）",
                previous.display_label,
                target.display_label,
                failure_kind,
                failed.display_label,
                _brief(exc),
            )
            if self._on_switch is not None:
                self._on_switch(previous, target, failure_kind, str(exc))
            return not settle
