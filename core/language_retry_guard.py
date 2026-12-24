"""错语重译的护栏：条数上限、连续失败熔断、限流等待和停止（Excel、Word、文件、PDF 原位替换共用）。

重译是可选的一步，译文都已经拿到：请求发不出去时保留初稿、交给人工复核，不能让整份文件失败或卡住。
上限和熔断次数与残留修复（``core.residual_repair``）相同；不从那里引用，免得多一条循环依赖。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

import httpx
from loguru import logger

from core.api_concurrency_control import (
    MINIMUM_CAPACITY_GRACE_SECONDS,
    ApiKeyTemporarilyUnavailableError,
    _interruptible_sleep,
    credential_rejection,
    handle_api_concurrency_limit,
    is_limit_feedback,
    limit_retry_after,
    limit_scheduler_for,
    note_limit_progress,
)
from core.api_scheduler import API_REQUEST_CATEGORY_RECOVERY, ApiSchedulerAcquireCancelled
from core.request_stop import cancellable_text_operation

_T = TypeVar("_T")
MAX_RETRIES = 120
BREAKER_THRESHOLD = 4
# 限流时整份文件最多等这么久，和主翻译流程在最低速度下的宽限相同；间隔也和主流程一样逐次加长。
LIMIT_WAIT_SECONDS = MINIMUM_CAPACITY_GRACE_SECONDS
_LIMIT_BACKOFF_MAX_SECONDS = 8.0
_DOWN_KINDS = frozenset({"unreachable", "connect_timeout", "read_timeout", "total_timeout"})


def _service_down(exc: BaseException) -> bool:
    """服务明确用不了：连不上、超时、5xx、密钥被拒。

    其余都算「答了但不能用」（格式不对、被截断、内容被拦……），只影响这一句。不反过来列
    「不合格式」的种类：那份名单总有漏的，漏一种就把正常的服务当成断网。
    """
    if credential_rejection(exc) is not None:
        return True
    # 传输层把断线包成自己的错误，``incomplete`` 又和格式不对共用，所以看它的直接原因。
    current: BaseException | None = exc
    while current is not None:
        status = getattr(getattr(current, "response", None), "status_code", None) or getattr(current, "status_code", None)
        if isinstance(status, int) and (status >= 500 or status == 408):
            return True
        if getattr(current, "kind", "") in _DOWN_KINDS or isinstance(
            current, (httpx.TransportError, TimeoutError, ConnectionError)
        ):
            return True
        current = current.__cause__
    return False


class RetryBudget:
    """一份文件的额度：重译了几句、连续失败几次、限流一共等了多久。PDF 各页共用一份，可能同时在用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sent = 0
        self._failures = 0
        self._waits: list[tuple[float, float]] = []
        self._exhausted = False

    @property
    def left(self) -> float:
        """限流还能等几秒。几页同时在等时，重叠的时间只算一次。"""
        with self._lock:
            return 0.0 if self._exhausted else LIMIT_WAIT_SECONDS - sum(end - start for start, end in self._waits)

    @property
    def broken(self) -> bool:
        return self._failures >= BREAKER_THRESHOLD

    @property
    def open(self) -> bool:
        return self._sent < MAX_RETRIES and not self.broken and self.left > 0

    def take(self) -> int:
        """占一句，返回这是第几句；已到上限返回 0。"""
        with self._lock:
            if self._sent >= MAX_RETRIES:
                return 0
            self._sent += 1
            return self._sent

    def note(self, *, down: bool) -> None:
        with self._lock:
            self._failures = self._failures + 1 if down else 0

    def spend(self, started: float) -> None:
        """从 ``started`` 到现在都花在限流上。"""
        start, end = started, time.monotonic()
        with self._lock:
            apart = []
            for one in self._waits:
                if one[1] < start or one[0] > end:
                    apart.append(one)
                else:
                    start, end = min(start, one[0]), max(end, one[1])
            self._waits = [*apart, (start, end)]

    def exhaust(self) -> None:
        self._exhausted = True


@cancellable_text_operation
def _call(request: Callable[[], _T], *, should_stop: Callable[[], bool] | None = None) -> _T:
    return request()


class LanguageRetryGuard:
    """一份文件一个；PDF 每页一个，共用 ``budget``。``open`` 为假后不再发请求，剩下的句子直接标需复核。"""

    def __init__(
        self,
        *,
        should_stop: Callable[[], bool] | None = None,
        scheduler: Any = None,
        log: Callable[[str, str], None] | None = None,
        budget: RetryBudget | None = None,
    ) -> None:
        self.budget = budget or RetryBudget()
        self._should_stop = should_stop
        self._scheduler = scheduler
        self._log = log
        self.last_error: Exception | None = None
        #: 请求方自己排队时（PDF 的翻译服务），限流按它的调度器和规则处理：（调度器，请求是哪一代）。
        self.limited_by: tuple[Any, int | None] | None = None

    @property
    def open(self) -> bool:
        return self.budget.open and not self._stopped()

    def _stopped(self) -> bool:
        return self._should_stop is not None and self._should_stop()

    def _say(self, level: str, message: str) -> None:
        if self._log is not None:
            self._log(level, message)

    def run(self, request: Callable[[], _T]) -> _T | None:
        """发一次重译请求；失败、停止或护栏已关返回 ``None``，不抛异常。"""
        number = self.budget.take() if self.open else 0
        if not number:
            return None
        if number == 1:
            self._say("INFO", "有译文不是目标语言，正在逐句重译一次。")
        self.last_error = None
        result = self._attempt(request)
        if self.last_error is None:
            self.budget.note(down=False)
        elif self.budget.left <= 0:
            self._say("WARN", "模型服务一直繁忙，不再重译；其余译错语言的句子保留初稿，标为需复核。")
        elif self.budget.broken:
            self._say("WARN", "错语重译请求连续失败，不再重译；其余译错语言的句子保留初稿，标为需复核。")
        if number == MAX_RETRIES:
            self._say("WARN", f"错语重译已到上限 {MAX_RETRIES} 句，其余的保留初稿，标为需复核。")
        return result

    def _attempt(self, request: Callable[[], _T]) -> _T | None:
        attempt = 0
        while not self._stopped():
            started = time.monotonic()
            generation: int | None = None
            self.limited_by = None
            try:
                if self._scheduler is None:
                    return _call(request, should_stop=self._should_stop)
                with self._scheduler.slot(
                    1, category=API_REQUEST_CATEGORY_RECOVERY, should_stop=self._should_stop
                ) as lease:  # 排队等名额的时间不算限流
                    started, generation = time.monotonic(), lease.generation
                    result = _call(request, should_stop=self._should_stop)
                note_limit_progress(self._scheduler, self)
                return result
            except Exception as exc:  # noqa: BLE001 - 可选的一步，失败就保留初稿
                if isinstance(exc, ApiSchedulerAcquireCancelled) or self._stopped():
                    return None
                if not self._wait_for_limit(exc, generation, started, attempt):
                    return None
                attempt += 1
        return None

    def _wait_for_limit(self, exc: Exception, generation: int | None, started: float, attempt: int) -> bool:
        """限流就等一等，返回真表示再问同一句；额度等满、密钥暂时不能用就关掉护栏，别的失败看是不是断网。"""
        self.last_error = exc
        try:
            if isinstance(exc, ApiKeyTemporarilyUnavailableError):
                raise exc
            scheduler, generation = self.limited_by or (limit_scheduler_for(self._scheduler, self), generation)
            if is_limit_feedback(exc, scheduler):
                self.budget.spend(started)
                if self.budget.left <= 0:
                    return False
            handled, left = time.monotonic(), self.budget.left
            if handle_api_concurrency_limit(
                exc,
                scheduler=scheduler,
                request_generation=generation,
                context_label="错语重译",
                error_callback=lambda message: self._say("WARN", message),
                # 调度器自己等的时候，额度用完也马上结束。
                should_stop=lambda: self._stopped() or time.monotonic() - handled >= left,
            ) is not None:
                # 没降到最低速度时调度器只降档、不等待；降到最低时已经等过的要扣掉。
                delay = max(limit_retry_after(exc, scheduler) or 0.0, min(_LIMIT_BACKOFF_MAX_SECONDS, 2.0**attempt))
                delay -= time.monotonic() - handled
                self.budget.spend(started)
                if self.budget.left <= 0 or delay >= self.budget.left:
                    self.budget.exhaust()
                    return False
                waiting = time.monotonic()
                _interruptible_sleep(max(0.0, delay), self._should_stop)
                self.budget.spend(waiting)
                self.last_error = None
                return True
        except ApiKeyTemporarilyUnavailableError as limited:
            self.last_error = limited
            self.budget.exhaust()
            return False
        self.budget.note(down=_service_down(exc))
        logger.warning("错语重译请求失败，保留原译文：{}", type(exc).__name__)
        return False
