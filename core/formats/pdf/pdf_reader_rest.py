"""看图读字的服务自己断了：先歇着，隔一阵用一页真的去试，通了就用回来。

只管和图像模型不在同一个地址的读字服务；同一个地址断了由 core/network_wait.py 等。
不用免费试连：有的服务试连有回应，真读字照样断开。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import threading
import time

from core.network_wait import GAVE_UP, LEFT, READY

RETRY_AFTER_SECONDS = (60.0, 120.0, 300.0)
# 没有别的服务能读时，扫描页最多一共等这么久（整个任务合计，暂停再继续也接着算）。0：不等。
HOLD_LIMIT_SECONDS = 10 * 60.0
_TICK_SECONDS = 0.5
# 等的时候没有别的请求，整个网络断了也没人发现：隔这么久免费试连一次图像服务。
_CHECK_SECONDS = 30.0
# 两次查看之间超过这么久就是电脑睡过了，不算等待。
_SLEEP_GAP_SECONDS = 15.0


@dataclass
class _Rest:
    due: float
    step: int = 1
    trying: bool = False


class ReaderRest:
    """Which reading services rest, and how long scanned pages have waited for them. One per task, thread-safe."""

    def __init__(self, *, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._resting: dict[str, _Rest] = {}
        self._told: set[str] = set()
        self._waited = 0.0
        self._last = clock()
        self._check_due = 0.0

    def resting(self, host: str = "") -> bool:
        """Without a host: does any service rest?"""
        with self._lock:
            return host in self._resting if host else bool(self._resting)

    def ask(self, host: str) -> bool:
        """May a page send its read there? A service that rests gets one page at a time, once that is due."""
        with self._lock:
            rest = self._resting.get(host)
            if rest is None:
                return True
            if rest.trying or self._clock() < rest.due:
                return False
            rest.trying = True
            return True

    def failed(self, host: str) -> None:
        """The connection failed, also when asked again: the service rests."""
        with self._lock:
            rest = self._resting.get(host)
            if rest is None:
                self._resting[host] = _Rest(self._clock() + RETRY_AFTER_SECONDS[0])
            elif rest.trying:  # 别的页早先发出的请求这时才失败，不推迟下一次试
                self._schedule(rest)

    def tried(self, host: str) -> None:
        """A try ended without saying whether the service works, e.g. the task stopped or it took too long."""
        with self._lock:
            rest = self._resting.get(host)
            if rest is not None and rest.trying:
                self._schedule(rest)

    def _schedule(self, rest: _Rest) -> None:
        rest.trying = False
        rest.due = self._clock() + RETRY_AFTER_SECONDS[min(rest.step, len(RETRY_AFTER_SECONDS) - 1)]
        rest.step += 1

    def answered(self, host: str, preferred: str) -> bool:
        """True: worth telling. Reading is as good as before the outage that the user was told about."""
        with self._lock:
            self._resting.pop(host, None)
            if preferred in self._resting or not self._told:
                return False
            self._told.clear()
            return True

    def tell(self, kind: str) -> bool:
        """True the first time in this outage."""
        with self._lock:
            new = kind not in self._told
            self._told.add(kind)
            return new

    def resume(self) -> None:
        """The user pressed 继续: try again at once. The time already waited still counts."""
        with self._lock:
            for rest in self._resting.values():
                rest.due = self._clock()

    def can_hold(self) -> bool:
        with self._lock:
            return self._waited < HOLD_LIMIT_SECONDS

    def hold(self, hosts: set[str], leave: Callable[[], bool], check: Callable[[], None] = lambda: None) -> str:
        """Wait until one of these services may be asked (READY). Pages that wait together count once.

        ``check`` looks now and then whether the network itself is still there."""
        with self._lock:
            now = self._clock()
            if now - self._last > 2 * _TICK_SECONDS:
                self._last = now  # nobody was waiting until now
                self._check_due = now + _CHECK_SECONDS
        while True:
            if leave():
                return LEFT
            with self._lock:
                now = self._clock()
                passed, self._last = now - self._last, now
                if 0 < passed <= _SLEEP_GAP_SECONDS:
                    self._waited += passed
                if any((rest := self._resting.get(host)) is None or (not rest.trying and now >= rest.due)
                       for host in hosts):
                    return READY
                if self._waited >= HOLD_LIMIT_SECONDS:
                    return GAVE_UP
                checks = now >= self._check_due
                if checks:
                    self._check_due = now + _CHECK_SECONDS
            if checks:
                check()
                continue
            self._sleep(_TICK_SECONDS)
