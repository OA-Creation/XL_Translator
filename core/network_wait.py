"""断网时等网络恢复，不把请求次数白白用完。

一个任务一个 ``NetworkGate``：任何一个请求报告断网，门就关上，别的请求也在门口等；到点由其中一个
去试连一下（不带密钥、不收费），连上了一起放行。总共等满 30 分钟还没连上，就由任务自己暂停。

电脑睡眠的时间不算进这 30 分钟，醒来马上再试一次。看的是系统时间：两次查看之间突然跳过一大段，
就是睡过了（有的系统上 ``time.monotonic`` 睡眠时不走，看不出来）。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time
from typing import Any

import httpx
from loguru import logger

from core import system_proxy

FAULT_UNSENT = "unsent"  # 没连上，请求没发出去：重发不会重复收费
FAULT_CERTIFICATE = "certificate"  # 对方的安全证书没通过验证
FAULT_DROPPED = "dropped"  # 发出去以后断了：可能已经收费

READY = "ready"
LEFT = "left"  # 停止、暂停：不等了
GAVE_UP = "gave_up"  # 等满了时间

RETRY_DELAYS = (5.0, 10.0, 20.0, 40.0, 60.0)
WAIT_LIMIT_SECONDS = 30 * 60.0
# 证书过期、名字不对、签发方不认识，等下去通常不会好：短短试几次就停。
CERTIFICATE_LIMIT_SECONDS = 60.0
CONNECT_TIMEOUT_SECONDS = 30.0
PROBE_TIMEOUT_SECONDS = 10.0
_TICK_SECONDS = 0.5
# 两次查看之间正常只隔半秒；试连最多几十秒。超过这么久就是电脑睡过了。
_SLEEP_GAP_SECONDS = 15.0
_PROBE_GAP_SECONDS = 120.0


class ImageDownloadError(RuntimeError):
    """The picture is made and paid for, but could not be fetched. Asking again would pay again."""


class NetworkWaitLeft(RuntimeError):
    """The wait for the network ended without a request: the task was paused or stopped."""

    # 文字翻译那层看这两样：不重发、不拆批。
    no_replay = True
    kind = "cancelled"


_WAITING: ContextVar[Any] = ContextVar("network_waiting_requests", default=None)


@contextmanager
def engines_wait(requests: Any) -> Iterator[None]:
    """Text engines handed out in this thread meanwhile go through ``requests.engine`` (see ``waiting_engine``)."""
    token = _WAITING.set(requests)
    try:
        yield
    finally:
        _WAITING.reset(token)


def waiting_requests() -> Any:
    return _WAITING.get()


def waiting_engine(engine: Any) -> Any:
    requests = _WAITING.get()
    return engine if requests is None else requests.engine(engine)


def network_fault(exc: BaseException) -> str:
    """What kind of network fault this is, or "" when the network is not to blame.

    Text requests hide the httpx error behind their own (``core.text_transport``): look at its causes too."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, (httpx.TransportError, ImageDownloadError)):
            return _transport_fault(seen)
        seen = seen.__cause__
    # 刚失败 2 秒内照收上一个失败的请求：没有原因可看，但它自己没有发出去。
    return FAULT_UNSENT if getattr(exc, "kind", "") in {"unreachable", "connect_timeout"} else ""


def _transport_fault(exc: BaseException) -> str:
    if isinstance(exc, ImageDownloadError):
        return FAULT_DROPPED
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError)):
        text = str(exc).lower()
        if "certificate" in text:
            return FAULT_CERTIFICATE
        # 代理要求登录：等多久都不会好。
        return "" if "407" in text else FAULT_UNSENT
    if isinstance(exc, (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)):
        return FAULT_DROPPED
    return ""


def request_timeout(seconds: float) -> httpx.Timeout:
    """Long enough for a slow model, but a dead connection is noticed within half a minute."""
    return httpx.Timeout(seconds, connect=min(seconds, CONNECT_TIMEOUT_SECONDS))


def probe(url: str) -> str:
    """Try to reach the server, without a key and without cost. Any answer counts, also an error page."""
    try:
        with system_proxy.http_client(
            timeout=PROBE_TIMEOUT_SECONDS, trust_env=system_proxy.uses_proxy_settings(url)
        ) as client:
            client.head(url)
    except httpx.TimeoutException as exc:
        return FAULT_UNSENT if isinstance(exc, httpx.ConnectTimeout) else ""
    except Exception as exc:  # noqa: BLE001 - whatever stopped the probe, the server was not reached
        logger.debug(f"[网络] 试连失败：{exc!r}")
        return network_fault(exc) or FAULT_UNSENT
    return ""


class NetworkGate:
    def __init__(
        self,
        probe_network: Callable[[], str],
        on_change: Callable[[bool], None],
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        wait_limit: float | None = None,
    ) -> None:
        self._probe = probe_network
        self._on_change = on_change  # True：断了，开始等；False：恢复了
        self._clock = clock
        self._sleep = sleep
        self._wait_limit = wait_limit  # None：WAIT_LIMIT_SECONDS
        self._lock = threading.Lock()
        self.closed = False
        self.kind = ""
        self._probing = False
        self._clear()

    def _clear(self) -> None:
        self._step = 0
        self._waited = 0.0
        self._certificate_waited = 0.0
        self._last = self._due = self._clock()

    def report(self, kind: str) -> None:
        """A request met a network fault: everyone waits now."""
        with self._lock:
            self.kind = kind
            if self.closed:
                return
            self.closed = True
            self._last = self._clock()
            self._schedule()
        self._on_change(True)

    def check(self) -> None:
        """Try the server once, free of charge, when nobody else would notice that the network is gone."""
        kind = self._probe()
        if kind:
            self.report(kind)

    def connected(self) -> None:
        """A server answered: the network works, and the next fault starts from the beginning."""
        with self._lock:
            was_closed, self.closed = self.closed, False
            self._clear()
        if was_closed:
            self._on_change(False)

    def reset(self) -> None:
        """The user pressed 继续: try at once, with the full time again."""
        with self._lock:
            self.closed = False
            self._clear()

    def wait(self, leave: Callable[[], bool]) -> str:
        """Hold the caller while the network is down. ``leave`` ends the wait early."""
        while True:
            with self._lock:
                if not self.closed:
                    return READY
                if leave():
                    return LEFT
                self._advance(_SLEEP_GAP_SECONDS)
                limit = WAIT_LIMIT_SECONDS if self._wait_limit is None else self._wait_limit
                if self._waited >= limit or self._certificate_waited >= CERTIFICATE_LIMIT_SECONDS:
                    return GAVE_UP
                turn = not self._probing and self._last >= self._due
                if turn:
                    self._probing = True
            if turn:
                self._try_network()
            else:
                self._sleep(_TICK_SECONDS)

    def _try_network(self) -> None:
        kind = FAULT_UNSENT
        try:
            kind = self._probe()
        finally:
            with self._lock:
                self._probing = False
                self._advance(_PROBE_GAP_SECONDS)
                # 通了只是先放行：真正收到回应（connected）才把等过的时间清零。
                reopened = not kind and self.closed
                if reopened:
                    self.closed = False
                elif kind:
                    self.kind = kind
                    self._schedule()
        if reopened:
            self._on_change(False)

    def _schedule(self) -> None:
        self._due = self._last + RETRY_DELAYS[min(self._step, len(RETRY_DELAYS) - 1)]
        self._step += 1

    def _advance(self, gap_limit: float) -> None:
        now = self._clock()
        passed, self._last = max(0.0, now - self._last), now
        if passed > gap_limit:
            self._step = 0
            self._due = now
            return
        self._waited += passed
        self._certificate_waited = self._certificate_waited + passed if self.kind == FAULT_CERTIFICATE else 0.0
