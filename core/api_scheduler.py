"""Shared weighted API request scheduling helpers."""

from __future__ import annotations

import math
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator

from core import call_ledger
from core.adaptive_concurrency import AdaptiveConcurrency


API_REQUEST_CATEGORY_NORMAL = "normal"
API_REQUEST_CATEGORY_RECOVERY = "recovery"
API_CONCURRENCY_ACTION_REDUCED = "reduced"
API_CONCURRENCY_ACTION_RETRY_CURRENT = "retry_current"
API_CONCURRENCY_ACTION_UNAVAILABLE = "unavailable"


class ApiSchedulerAcquireCancelled(RuntimeError):
    """Raised when a queued request is cancelled before acquiring a slot."""


@dataclass(frozen=True)
class ApiSchedulerLease:
    weight: int
    generation: int
    # Which lane inside a shared group the request used (core/rate_lanes.py).
    lane: str = ""


@dataclass(frozen=True)
class ApiSchedulerSnapshot:
    capacity: int
    initial_capacity: int
    minimum_capacity: int
    generation: int
    active_total_weight: int
    active_normal_weight: int
    active_recovery_weight: int
    waiting_recovery_count: int


@dataclass(frozen=True)
class ApiConcurrencyLimitDecision:
    action: str
    previous_capacity: int
    current_capacity: int
    minimum_capacity: int
    generation: int
    request_generation: int | None = None

    @property
    def should_retry(self) -> bool:
        return self.action in {
            API_CONCURRENCY_ACTION_REDUCED,
            API_CONCURRENCY_ACTION_RETRY_CURRENT,
        }


class WeightedApiScheduler:
    """Limit concurrent API pressure by weighted request slots.

    The user-facing concurrency value remains the global capacity. Regular
    translation requests can use the full capacity while no recovery work is
    waiting; once recovery starts, new regular requests respect a soft cap so
    retry and semantic review work can make progress.
    """

    def __init__(
        self,
        capacity: int,
        *,
        normal_soft_ratio: float = 0.8,
        start: int | None = None,
    ) -> None:
        ceiling = max(1, int(capacity or 1))
        self.initial_capacity = ceiling
        self._adaptive_capacity_levels = build_adaptive_capacity_levels(self.initial_capacity)
        # 并发回升：降档按 0.7 倍、最低到 1，一段时间没被限流再升回去。
        # ``start``（「自动」档）：不设固定值，从 start 起、用满了才往上加到 capacity。
        self._recovery = AdaptiveConcurrency(ceiling, start=start, ramp=start is not None)
        self.capacity = self._recovery.capacity
        self.minimum_capacity = 1
        ratio = min(max(float(normal_soft_ratio or 0.8), 0.1), 1.0)
        self._normal_soft_ratio = ratio
        self.normal_soft_limit = max(1, int(math.floor(self.capacity * ratio)))
        self._active_total_weight = 0
        self._active_normal_weight = 0
        self._active_recovery_weight = 0
        self._waiting_recovery_count = 0
        self._generation = 0
        self._condition = threading.Condition()

    def normalize_weight(self, weight: int | float | None) -> int:
        try:
            normalized = int(math.ceil(float(weight or 1)))
        except (TypeError, ValueError, OverflowError):
            normalized = 1
        return min(max(1, normalized), self.capacity)

    @contextmanager
    def slot(
        self,
        weight: int | float | None = 1,
        *,
        category: str = API_REQUEST_CATEGORY_NORMAL,
        should_stop: Callable[[], bool] | None = None,
    ) -> Iterator[ApiSchedulerLease]:
        waited_from = time.monotonic()
        lease = self.acquire_lease(
            weight,
            category=category,
            should_stop=should_stop,
        )
        # 账本（core.call_ledger）：这次请求排了多久、当时的并发档位。
        call_ledger.note_slot(time.monotonic() - waited_from, self.capacity)
        try:
            yield lease
        finally:
            self.release(lease, category=category)
        # Only reached when the request inside the slot did not raise.
        self.record_success(lease)

    def acquire(
        self,
        weight: int | float | None = 1,
        *,
        category: str = API_REQUEST_CATEGORY_NORMAL,
    ) -> int:
        return self.acquire_lease(weight, category=category).weight

    def acquire_lease(
        self,
        weight: int | float | None = 1,
        *,
        category: str = API_REQUEST_CATEGORY_NORMAL,
        should_stop: Callable[[], bool] | None = None,
    ) -> ApiSchedulerLease:
        normalized_weight = self.normalize_weight(weight)
        normalized_category = _normalize_category(category)

        with self._condition:
            if normalized_category == API_REQUEST_CATEGORY_RECOVERY:
                self._waiting_recovery_count += 1
            try:
                # Adaptive reduction can shrink the capacity while we wait, so
                # the weight must be re-clamped on every check: a waiter sized
                # for the old capacity could otherwise never be admitted again.
                normalized_weight = min(normalized_weight, self.capacity)
                while not self._can_acquire(normalized_weight, normalized_category):
                    if self._active_total_weight + normalized_weight > self.capacity:
                        self._recovery.note_saturated()
                    if should_stop is not None and should_stop():
                        raise ApiSchedulerAcquireCancelled(
                            "API 请求在等待并发槽位期间已取消"
                        )
                    self._condition.wait(timeout=0.1 if should_stop is not None else None)
                    normalized_weight = min(normalized_weight, self.capacity)
                if should_stop is not None and should_stop():
                    raise ApiSchedulerAcquireCancelled(
                        "API 请求在获得并发槽位前已取消"
                    )
                self._active_total_weight += normalized_weight
                if self._active_total_weight >= self.capacity:
                    self._recovery.note_saturated()
                if normalized_category == API_REQUEST_CATEGORY_NORMAL:
                    self._active_normal_weight += normalized_weight
                else:
                    self._active_recovery_weight += normalized_weight
                return ApiSchedulerLease(
                    weight=normalized_weight,
                    generation=self._generation,
                )
            finally:
                if normalized_category == API_REQUEST_CATEGORY_RECOVERY:
                    self._waiting_recovery_count = max(0, self._waiting_recovery_count - 1)

    def release(
        self,
        weight: int | float | ApiSchedulerLease | None = 1,
        *,
        category: str = API_REQUEST_CATEGORY_NORMAL,
    ) -> None:
        if isinstance(weight, ApiSchedulerLease):
            normalized_weight = max(1, int(weight.weight))
        else:
            normalized_weight = _normalize_release_weight(weight)
        normalized_category = _normalize_category(category)

        with self._condition:
            self._active_total_weight = max(0, self._active_total_weight - normalized_weight)
            if normalized_category == API_REQUEST_CATEGORY_NORMAL:
                self._active_normal_weight = max(0, self._active_normal_weight - normalized_weight)
            else:
                self._active_recovery_weight = max(0, self._active_recovery_weight - normalized_weight)
            self._condition.notify_all()

    def snapshot(self) -> ApiSchedulerSnapshot:
        with self._condition:
            return ApiSchedulerSnapshot(
                capacity=self.capacity,
                initial_capacity=self.initial_capacity,
                minimum_capacity=self.minimum_capacity,
                generation=self._generation,
                active_total_weight=self._active_total_weight,
                active_normal_weight=self._active_normal_weight,
                active_recovery_weight=self._active_recovery_weight,
                waiting_recovery_count=self._waiting_recovery_count,
            )

    def record_success(self, lease: ApiSchedulerLease | int | None = 1) -> None:
        """A request finished without error: may let concurrency climb back."""
        weight = lease.weight if isinstance(lease, ApiSchedulerLease) else _normalize_release_weight(lease)
        with self._condition:
            raised = self._recovery.record_success(weight, self.capacity)
            if raised is not None and raised > self.capacity:
                self.capacity = raised
                self.normal_soft_limit = max(
                    1,
                    int(math.floor(self.capacity * self._normal_soft_ratio)),
                )
                self._condition.notify_all()

    def set_capacity(self, capacity: int) -> None:
        """Update the group-level capacity while preserving active leases."""
        with self._condition:
            normalized = max(1, int(capacity or 1))
            # The configured value is the ceiling; a lower value applies
            # at once, a higher one is climbed to like any recovery.
            was_reduced = self.capacity < self._recovery.ceiling
            self._recovery.set_ceiling(normalized)
            self.initial_capacity = normalized
            # 自动递增时上限变了也不跳过去，照样一步步爬。
            target = (
                min(self.capacity, normalized)
                if was_reduced or self._recovery.ramp
                else normalized
            )
            self.capacity = max(target, 1)
            self.normal_soft_limit = max(
                1,
                int(math.floor(self.capacity * self._normal_soft_ratio)),
            )
            self._condition.notify_all()

    def register_concurrency_limit_hit(
        self,
        request_generation: int | None,
    ) -> ApiConcurrencyLimitDecision:
        """Adjust runtime capacity after an upstream concurrency-limit signal.

        The decision itself is :func:`decide_concurrency_limit_hit`, shared with
        the per-connection group scheduler in :mod:`core.task_resources`.
        """
        with self._condition:
            self._recovery.note_limit_signal()
            decision = decide_concurrency_limit_hit(
                capacity=self.capacity,
                minimum_capacity=self.minimum_capacity,
                levels=self._adaptive_capacity_levels,
                generation=self._generation,
                request_generation=request_generation,
                reduce=self._recovery.reduce,
            )
            if decision.action == API_CONCURRENCY_ACTION_REDUCED:
                self.capacity = decision.current_capacity
                self.normal_soft_limit = max(
                    1,
                    int(math.floor(self.capacity * self._normal_soft_ratio)),
                )
                self._generation = decision.generation
                self._condition.notify_all()
            return decision

    def _can_acquire(self, weight: int, category: str) -> bool:
        if self._active_total_weight + weight > self.capacity:
            return False

        if category != API_REQUEST_CATEGORY_NORMAL:
            return True

        recovery_pressure = (
            self._waiting_recovery_count > 0
            or self._active_recovery_weight > 0
        )
        if not recovery_pressure:
            return True

        if self._active_normal_weight + weight <= self.normal_soft_limit:
            return True

        # Allow one overweight regular request through if it can fit globally.
        # This avoids deadlock when a single large batch exceeds the soft cap.
        return self._active_normal_weight == 0


def _normalize_category(category: str) -> str:
    if category == API_REQUEST_CATEGORY_RECOVERY:
        return API_REQUEST_CATEGORY_RECOVERY
    return API_REQUEST_CATEGORY_NORMAL


def _normalize_release_weight(weight: int | float | None) -> int:
    try:
        normalized = int(math.ceil(float(weight or 1)))
    except (TypeError, ValueError, OverflowError):
        normalized = 1
    return max(1, normalized)


def next_reduced_capacity(capacity: int, minimum_capacity: int, levels: tuple[int, ...]) -> int:
    """Step down to the next adaptive level below ``capacity``."""
    for level in levels:
        if level < capacity:
            return max(minimum_capacity, level)
    return max(minimum_capacity, capacity - 1)


def decide_concurrency_limit_hit(
    *,
    capacity: int,
    minimum_capacity: int,
    levels: tuple[int, ...],
    generation: int,
    request_generation: int | None,
    reduce: Callable[[int], int] | None = None,
) -> ApiConcurrencyLimitDecision:
    """What to do when upstream says "too many concurrent requests".

    Shared by :class:`WeightedApiScheduler` and the per-connection group
    scheduler in :mod:`core.task_resources`, so both paths back off the same way.

    - The request was acquired under an older generation: the signal belongs to
      an earlier burst, so only retry under the current capacity.
    - Already at the minimum: the connection is unavailable for now.
    - Otherwise: step down one adaptive level and start a new generation.
      The caller applies ``current_capacity`` / ``generation`` and wakes waiters.
      ``reduce`` (concurrency recovery on) picks the lower level instead of
      the fixed 80/60/40/20 % steps.
    """
    if request_generation is not None and request_generation != generation:
        action = API_CONCURRENCY_ACTION_RETRY_CURRENT
    elif capacity <= minimum_capacity:
        action = API_CONCURRENCY_ACTION_UNAVAILABLE
    else:
        return ApiConcurrencyLimitDecision(
            action=API_CONCURRENCY_ACTION_REDUCED,
            previous_capacity=capacity,
            current_capacity=(
                max(minimum_capacity, reduce(capacity))
                if reduce is not None
                else next_reduced_capacity(capacity, minimum_capacity, levels)
            ),
            minimum_capacity=minimum_capacity,
            generation=generation + 1,
            request_generation=request_generation,
        )
    return ApiConcurrencyLimitDecision(
        action=action,
        previous_capacity=capacity,
        current_capacity=capacity,
        minimum_capacity=minimum_capacity,
        generation=generation,
        request_generation=request_generation,
    )


def build_adaptive_capacity_levels(initial_capacity: int) -> tuple[int, ...]:
    """Steps to walk concurrency down through on upstream limit feedback.

    Shared with :mod:`core.task_resources` so the group scheduler backs off in
    the same few meaningful steps.  Stepping down by one instead turned a
    single busy minute into dozens of near-identical reductions, each of which
    reported itself to the user.
    """
    capacity = max(1, int(initial_capacity or 1))
    levels: list[int] = []
    for ratio in (0.8, 0.6, 0.4, 0.2):
        level = max(1, int(math.floor(capacity * ratio)))
        if level >= capacity:
            level = capacity - 1
        if level < 1:
            level = 1
        if not levels or level < levels[-1]:
            levels.append(level)
    if not levels:
        levels.append(1)
    return tuple(levels)
