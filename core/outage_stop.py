"""一直连不上模型服务、又没有备用连接可换时：先等一等，还不通就让任务自己停下（maple 2027-01-02 定）。

一个任务一个 ``OutageWatch``，翻译用的引擎外面包一层 ``guarded``：

- 请求根本没发出去（``core.connection_outage.never_connected``，备用连接那一层已经换过、也都不通）才算。这个任务
  的请求一起等，隔一会儿各自原样再发一次（没发出去的不收费）；任何一个有了回应就接着翻。
- 等满时间还不通，就替用户按一次这个任务自己的「停止」，没有另外的报错。各格式本来就会处理停止：翻好的写进
  文件、没发出去的留给「继续上次翻译」。让每个调用方各自去接一种新的错误，试过，总有一处把付过钱的译文丢掉。

图像翻译的 PDF 页面有自己的等法（``core.network_wait.waiting_requests``），不走这里。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from core.active_outage_watch import ACTIVE_WATCH
from core.api_concurrency_control import http_status_of
from core.batch_errors import PartialBatchError
from core.connection_outage import never_connected
from core.network_wait import FAULT_CERTIFICATE, GAVE_UP, READY, NetworkGate, NetworkWaitLeft, network_fault

#: 连不上时总共等多久（不算每次试连本身花的时间）。
OUTAGE_WAIT_SECONDS = 90.0

WAITING = "连不上模型服务，正在等待恢复；恢复后自动继续。"
RECOVERED = "已重新连上模型服务，继续翻译。"
STOPPING = "一直连不上模型服务，任务自动停止。已翻译的内容会保留。"


class OutageWatch:
    def __init__(
        self,
        *,
        stop: Callable[[], None],
        stopped: Callable[[], bool],
        notify: Callable[[str, str], None],
        gate: Callable[..., NetworkGate] = NetworkGate,
    ) -> None:
        self._stop = stop
        self._stopped = stopped
        self._notify = notify
        self._lock = threading.Lock()
        self._announced = False
        #: 任务是因为一直连不上才停的：网络故障的种类（``core.network_wait``），否则为空。
        self.stopped_by = ""
        # 到点就放行，拿真的请求去试：没发出去的不收费，备用连接先恢复了也用得上。
        self._gate = gate(lambda: "", self._changed, wait_limit=OUTAGE_WAIT_SECONDS)

    def _changed(self, down: bool) -> None:
        # 放行去试不等于恢复：收到回应才算（_answered）。
        with self._lock:
            first, self._announced = down and not self._announced, self._announced or down
        if first:
            self._notify("WARN", WAITING)

    def _answered(self) -> None:
        self._gate.connected()
        with self._lock:
            recovered, self._announced = self._announced, False
        if recovered and not self._stopped():
            self._notify("INFO", RECOVERED)

    def call(self, send: Callable[[], Any]) -> Any:
        cause: BaseException | None = None
        while True:
            outcome = self._gate.wait(self._stopped)
            if outcome != READY:
                if outcome == GAVE_UP:
                    self._give_up()
                raise NetworkWaitLeft("连不上模型服务，任务已停止，这个请求没有发出。") from cause
            try:
                answer = send()
            except Exception as exc:
                if never_connected(exc):
                    if self._stopped():
                        raise
                    cause = exc
                    self._gate.report(network_fault(exc))
                    continue
                if isinstance(exc, PartialBatchError) or http_status_of(exc):
                    self._answered()
                raise
            self._answered()
            return answer

    def _give_up(self) -> None:
        with self._lock:
            first = not self.stopped_by and not self._stopped()
            if first:
                self.stopped_by = self._gate.kind
        if first:
            self._notify("WARN", STOPPING)
            self._stop()

    def explain(self, message: str) -> str:
        """任务停下后给用户的那句话，前面写明是连不上才停的。"""
        if not self.stopped_by:
            return message
        # 只说了「已停止」的那几类（按文件走的格式）：换成完整的一句。
        body = message if message.endswith("。") else "已停止；已完成的部分已保留。"
        if self.stopped_by == FAULT_CERTIFICATE:
            return f"没能确认模型服务的安全证书：{body}请检查系统时间、代理和安全软件，处理好后再继续。"
        return f"一直连不上模型服务：{body}请检查网络和模型服务，恢复后再继续。"


@contextmanager
def watching(watch: OutageWatch) -> Iterator[None]:
    token = ACTIVE_WATCH.set(watch)
    try:
        yield
    finally:
        ACTIVE_WATCH.reset(token)


def guarded(engine: Any) -> Any:
    """这个任务翻译用的引擎；不在任务里（没有 ``OutageWatch``）时原样交回。"""
    watch = ACTIVE_WATCH.get()
    return engine if watch is None or engine is None else _GuardedEngine(engine, watch)


def guarded_later(engine: Any) -> Any:
    """任务线程开始之前就要建好的引擎（CAD）：到发请求时再认是哪个任务。"""
    return _GuardedEngine(engine, None)


class _GuardedEngine:
    _delegates_capabilities = True  # engines.base_engine.engine_supports_chat 看里面那个引擎
    #: 只管翻译这条连接：最后一轮换成别的模型时不套这一层（core.strong_retry），它连不上就照旧改回翻译模型。
    _own_connection_only = True

    def __init__(self, inner: Any, watch: OutageWatch | None) -> None:
        self.inner = inner
        self._watch = watch

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["inner"], name)

    def _call(self, send: Callable[[], Any]) -> Any:
        watch = self._watch or ACTIVE_WATCH.get()
        return send() if watch is None else watch.call(send)

    def translate_batch(self, *args: Any, **kwargs: Any) -> Any:
        return self._call(lambda: self.inner.translate_batch(*args, **kwargs))

    def translate_batch_with_sources(self, *args: Any, **kwargs: Any) -> Any:
        return self._call(lambda: self.inner.translate_batch_with_sources(*args, **kwargs))

    def chat(self, *args: Any, **kwargs: Any) -> Any:
        return self._call(lambda: self.inner.chat(*args, **kwargs))
