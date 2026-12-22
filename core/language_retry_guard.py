"""错语重译的护栏：条数上限、连续失败熔断、限流等待和停止（Excel、Word、文件、PDF 原位替换共用）。

重译是可选的一步，译文都已经拿到：请求发不出去时保留初稿、交给人工复核，不能让整份文件失败或卡住。
上限和熔断次数与残留修复（``core.residual_repair``）相同；不从那里引用，免得多一条循环依赖。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from loguru import logger

from core.api_concurrency_control import (
    ApiKeyTemporarilyUnavailableError,
    _interruptible_sleep,
    handle_api_concurrency_limit,
    limit_scheduler_for,
    note_limit_progress,
    wait_for_upstream_retry_after,
)
from core.api_scheduler import API_REQUEST_CATEGORY_RECOVERY, ApiSchedulerAcquireCancelled
from core.request_stop import cancellable_text_operation

_T = TypeVar("_T")
MAX_RETRIES = 120
BREAKER_THRESHOLD = 4
_MAX_LIMIT_RETRIES = 3
_LIMIT_BACKOFF_SECONDS = 1.0


@cancellable_text_operation
def _call(request: Callable[[], _T], *, should_stop: Callable[[], bool] | None = None) -> _T:
    return request()


class LanguageRetryGuard:
    """一份文件（PDF 是一页）一个。``open`` 为假后不再发请求，剩下的句子直接标需复核。"""

    def __init__(
        self,
        *,
        should_stop: Callable[[], bool] | None = None,
        scheduler: Any = None,
        log: Callable[[str, str], None] | None = None,
    ) -> None:
        self._should_stop = should_stop
        self._scheduler = scheduler
        self._log = log
        self._sent = 0
        self._failures = 0
        self.last_error: Exception | None = None

    @property
    def open(self) -> bool:
        return (
            self._sent < MAX_RETRIES
            and self._failures < BREAKER_THRESHOLD
            and not self._stopped()
        )

    def _stopped(self) -> bool:
        return self._should_stop is not None and self._should_stop()

    def _say(self, level: str, message: str) -> None:
        if self._log is not None:
            self._log(level, message)

    def run(self, request: Callable[[], _T]) -> _T | None:
        """发一次重译请求；失败、停止或护栏已关返回 ``None``，不抛异常。"""
        if not self.open:
            return None
        self._sent += 1
        if self._sent == 1:
            self._say("INFO", "有译文不是目标语言，正在逐句重译一次。")
        self.last_error = None
        result = self._attempt(request)
        if self.last_error is None:
            self._failures = 0
        elif self._failures >= BREAKER_THRESHOLD:
            self._say("WARN", "错语重译请求连续失败，不再重译；其余译错语言的句子保留初稿，标为需复核。")
        if self._sent == MAX_RETRIES:
            self._say("WARN", f"错语重译已到上限 {MAX_RETRIES} 句，其余的保留初稿，标为需复核。")
        return result

    def _attempt(self, request: Callable[[], _T]) -> _T | None:
        for attempt in range(_MAX_LIMIT_RETRIES + 1):
            if self._stopped():
                return None
            generation: int | None = None
            try:
                if self._scheduler is None:
                    return _call(request, should_stop=self._should_stop)
                with self._scheduler.slot(
                    1, category=API_REQUEST_CATEGORY_RECOVERY, should_stop=self._should_stop
                ) as lease:
                    generation = lease.generation
                    result = _call(request, should_stop=self._should_stop)
                note_limit_progress(self._scheduler, self)
                return result
            except Exception as exc:  # noqa: BLE001 - 可选的一步，失败就保留初稿
                if isinstance(exc, ApiSchedulerAcquireCancelled) or self._stopped():
                    return None
                if self._wait_for_limit(exc, generation):
                    if attempt < _MAX_LIMIT_RETRIES:
                        self._back_off(exc, attempt)
                    continue
                return None
        # 等过几轮仍在限流：不再为后面的句子一轮轮等下去。
        self._failures = BREAKER_THRESHOLD
        self.last_error = self.last_error or RuntimeError("rate limited")
        return None

    def _back_off(self, exc: Exception, attempt: int) -> None:
        """没降到最低速度时调度器只降档、不等待：立刻重发会连吃几个 429。至少等 1、2、4 秒，服务商要求更久就听它的。"""
        waited = wait_for_upstream_retry_after(exc, self._should_stop)
        _interruptible_sleep(max(0.0, _LIMIT_BACKOFF_SECONDS * 2**attempt - waited), self._should_stop)

    def _wait_for_limit(self, exc: Exception, generation: int | None) -> bool:
        """限流就按调度器的规则等，等到了返回真；别的失败记一次，密钥暂时不能用直接熔断。"""
        try:
            if isinstance(exc, ApiKeyTemporarilyUnavailableError):
                raise exc
            if handle_api_concurrency_limit(
                exc,
                scheduler=limit_scheduler_for(self._scheduler, self),
                request_generation=generation,
                context_label="错语重译",
                should_stop=self._should_stop,
            ) is not None:
                return True
            self._failures += 1
        except ApiKeyTemporarilyUnavailableError as limited:
            exc = limited
            self._failures = BREAKER_THRESHOLD
        self.last_error = exc
        logger.warning("错语重译请求失败，保留原译文：{}", type(exc).__name__)
        return False
