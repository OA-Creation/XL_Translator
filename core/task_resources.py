"""Shared reservations for upstream model API resources."""

from __future__ import annotations

import math
import threading
import uuid
from collections import deque
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

from core.adaptive_concurrency import (
    AdaptiveConcurrency,
    recall_stable_level,
    remember_stable_level,
)
from core.api_scheduler import (
    API_CONCURRENCY_ACTION_REDUCED,
    API_REQUEST_CATEGORY_NORMAL,
    ApiConcurrencyLimitDecision,
    ApiSchedulerAcquireCancelled,
    ApiSchedulerLease,
    ApiSchedulerSnapshot,
    build_adaptive_capacity_levels,
    decide_concurrency_limit_hit,
)
from core.rate_lanes import LANE_TEXT, lane_fits


# 与 WeightedApiScheduler 的默认 normal_soft_ratio 一致：只要有恢复请求
# 在等或在跑，普通请求就最多占到组容量的八成，留下两成给重试 / 仲裁线程。
_NORMAL_SOFT_RATIO = 0.8


@dataclass(frozen=True)
class TaskResourceReservation:
    """Immutable view of one task's reserved upstream resources."""

    owner_key: str
    owner_label: str
    resources: frozenset[Hashable]
    conservative: bool = False


@dataclass(frozen=True)
class ScheduledTaskReservation:
    """One active task in the Phase 7 scheduler.

    ``resources`` are opaque connection identities.  They deliberately retain
    no API keys; callers may only turn them into a user-facing summary through
    the frozen model snapshot kept by the task manager.
    """

    owner_key: str
    owner_label: str
    task_type: str
    resources: frozenset[Hashable]
    group_capacities: tuple[tuple[Hashable, int], ...]

    def capacity_for(self, resource: Hashable) -> int:
        return dict(self.group_capacities).get(resource, 1)


@dataclass(frozen=True)
class TaskReservationAttempt:
    lease: "ScheduledTaskLease | None"
    reason: str | None
    revision: int


class TaskResourceLease:
    """Idempotent handle returned by :class:`TaskResourceRegistry`."""

    def __init__(self, registry: TaskResourceRegistry, token: str) -> None:
        self._registry = registry
        self._token = token
        self._release_lock = threading.Lock()
        self._released = False

    @property
    def released(self) -> bool:
        with self._release_lock:
            return self._released

    def release(self) -> bool:
        """Release once and report whether this call owned the release."""
        with self._release_lock:
            if self._released:
                return False
            self._released = True
        self._registry._release(self._token)
        return True


class TaskGroupScheduler:
    """Per-task facade over a shared, fair upstream connection scheduler.

    Runners already depend on the small ``WeightedApiScheduler`` protocol.
    This facade intentionally exposes that protocol so Excel, Word, PDF and
    TM cleaning can use the same connection group without knowing about one
    another.
    """

    def __init__(
        self,
        group: "FairApiGroupScheduler",
        owner_key: str,
        lane: str = LANE_TEXT,
    ) -> None:
        self._group = group
        self._owner_key = owner_key
        self._lane = lane or LANE_TEXT

    def for_lane(self, lane: str) -> "TaskGroupScheduler":
        """The same task's budget, for requests of one lane (text / vision / image_gen)."""
        return TaskGroupScheduler(self._group, self._owner_key, lane)

    @property
    def capacity(self) -> int:
        return self._group.capacity

    def normalize_weight(self, weight: int | float | None) -> int:
        return self._group.normalize_weight(weight)

    @contextmanager
    def slot(
        self,
        weight: int | float | None = 1,
        *,
        category: str = API_REQUEST_CATEGORY_NORMAL,
        should_stop: Callable[[], bool] | None = None,
    ) -> Iterator[ApiSchedulerLease]:
        lease = self.acquire_lease(weight, category=category, should_stop=should_stop)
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
        return self._group.acquire_lease(
            self._owner_key,
            weight,
            category=category,
            should_stop=should_stop,
            lane=self._lane,
        )

    def release(
        self,
        weight: int | float | ApiSchedulerLease | None = 1,
        *,
        category: str = API_REQUEST_CATEGORY_NORMAL,
    ) -> None:
        self._group.release(weight, category=category, lane=self._lane)

    def snapshot(self) -> ApiSchedulerSnapshot:
        return self._group.snapshot()

    def set_capacity(self, capacity: int) -> None:
        self._group.set_capacity(capacity)

    def record_success(self, lease: ApiSchedulerLease | int | None = 1) -> None:
        self._group.record_success(lease)

    def register_concurrency_limit_hit(
        self,
        request_generation: int | None,
    ) -> ApiConcurrencyLimitDecision:
        return self._group.register_concurrency_limit_hit(request_generation)


class FairApiGroupScheduler:
    """One connection-group budget shared fairly among active tasks.

    The capacity is the largest of the frozen per-task throughput values, not
    their sum: several tasks on one connection must not multiply the request
    rate the user set for any single one of them (two types at 30 each used to
    send 60 at once and get rate-limited).  Each task still never exceeds its
    own value; when one finishes, the others take over its share.  A
    simple task FIFO sits in front of the weighted capacity check, so a busy
    task cannot continuously re-acquire slots ahead of another task waiting on
    the same API connection.  Once recovery (retry / review) work is waiting or
    active, regular requests respect a soft cap so that work can make progress
    instead of being squeezed out by main translation traffic.  429 feedback
    changes only this in-memory group.
    """

    def __init__(self, resource_key: Hashable | None = None) -> None:
        self.capacity = 1
        self.initial_capacity = 1
        self.minimum_capacity = 1
        # 并发回升（细则 3.1）：档位跟着连接走，同一连接上的任务共用一个档位；
        # 连接上的任务都结束时把档位记 10 分钟，下一个任务从它起步。
        self._resource_key = resource_key
        self._recovery: AdaptiveConcurrency | None = None
        self._adaptive_capacity_levels = build_adaptive_capacity_levels(1)
        self._normal_soft_ratio = _NORMAL_SOFT_RATIO
        self.normal_soft_limit = _normal_soft_limit(self.capacity, self._normal_soft_ratio)
        self._generation = 0
        self._active_total_weight = 0
        self._active_normal_weight = 0
        self._active_recovery_weight = 0
        self._waiting_recovery_count = 0
        self._task_capacities: dict[str, int] = {}
        # 「自动」档的起始并发（core.surface_rate）；有任务给了起始值，这个组就自动递增。
        self._task_starts: dict[str, int] = {}
        # 池里图像请求的子上限（core.rate_lanes），按任务存，组里取各任务最大的。
        self._task_lane_caps: dict[str, dict[str, int]] = {}
        self._lane_caps: dict[str, int] = {}
        self._active_lane_weight: dict[str, int] = {}
        self._waiting_tasks: deque[str] = deque()
        self._waiting_task_set: set[str] = set()
        # Weights every waiting thread asked for, per task: lets a later task's
        # small request go first while the head task's request cannot fit.
        self._waiting_weights: dict[str, list[int]] = {}
        # The lane of each waiting weight, same order as ``_waiting_weights``.
        self._waiting_lanes: dict[str, list[str]] = {}
        # Requests let past the head task since it last got a slot.  Capped at
        # the capacity so the head cannot be overtaken forever.
        self._bypassed_head = 0
        self._condition = threading.Condition()

    def add_task(
        self,
        owner_key: str,
        capacity: int,
        start: int | None = None,
        lane_caps: Mapping[str, int] | None = None,
    ) -> TaskGroupScheduler:
        with self._condition:
            self._task_capacities[owner_key] = max(1, int(capacity or 1))
            if start is not None:
                self._task_starts[owner_key] = max(1, int(start))
            if lane_caps:
                self._task_lane_caps[owner_key] = {
                    lane: max(1, int(cap)) for lane, cap in lane_caps.items()
                }
            self._reset_capacity_locked()
        return TaskGroupScheduler(self, owner_key)

    def remove_task(self, owner_key: str) -> None:
        with self._condition:
            self._task_capacities.pop(owner_key, None)
            self._task_starts.pop(owner_key, None)
            self._task_lane_caps.pop(owner_key, None)
            self._remove_waiter_locked(owner_key)
            if self._task_capacities:
                self._reset_capacity_locked()
            elif self._recovery is not None and self._resource_key is not None:
                remember_stable_level(
                    self._resource_key,
                    self._recovery.stable_level,
                    self._recovery.ceiling,
                    keep_at_ceiling=self._recovery.ramp,
                )
            self._condition.notify_all()

    @property
    def empty(self) -> bool:
        with self._condition:
            return not self._task_capacities

    def normalize_weight(self, weight: int | float | None) -> int:
        try:
            normalized = int(math.ceil(float(weight or 1)))
        except (TypeError, ValueError, OverflowError):
            normalized = 1
        with self._condition:
            return min(max(1, normalized), max(1, self.capacity))

    def acquire_lease(
        self,
        owner_key: str,
        weight: int | float | None = 1,
        *,
        category: str = API_REQUEST_CATEGORY_NORMAL,
        should_stop: Callable[[], bool] | None = None,
        lane: str = LANE_TEXT,
    ) -> ApiSchedulerLease:
        normalized_weight = self.normalize_weight(weight)
        normalized_category = _normalize_category(category)
        lane = lane or LANE_TEXT
        with self._condition:
            if owner_key not in self._task_capacities:
                raise ApiSchedulerAcquireCancelled("任务资源预约已释放")
            if normalized_category != API_REQUEST_CATEGORY_NORMAL:
                self._waiting_recovery_count += 1
            self._add_waiter_locked(owner_key)
            entry_weight = normalized_weight
            waiting_weights = self._waiting_weights.setdefault(owner_key, [])
            waiting_weights.append(entry_weight)
            waiting_lanes = self._waiting_lanes.setdefault(owner_key, [])
            waiting_lanes.append(lane)
            try:
                # Capacity can shrink while we wait (429 feedback); re-clamp
                # the weight on every check or a waiter sized for the old
                # capacity can never be admitted again.
                normalized_weight = min(normalized_weight, max(1, self.capacity))
                while not self._can_acquire_locked(
                    owner_key, normalized_weight, normalized_category, lane
                ):
                    if (
                        self._recovery is not None
                        and self._active_total_weight + normalized_weight > self.capacity
                    ):
                        self._recovery.note_saturated()
                    if should_stop is not None and should_stop():
                        raise ApiSchedulerAcquireCancelled("API 请求在等待并发槽位期间已取消")
                    self._condition.wait(timeout=0.1 if should_stop is not None else None)
                    if owner_key not in self._task_capacities:
                        raise ApiSchedulerAcquireCancelled("任务资源预约已释放")
                    # A sibling thread of the same task that just acquired its
                    # slot removed the shared queue entry on the way out; put
                    # the owner back or this waiter can never reach the
                    # front-of-queue check again.
                    self._add_waiter_locked(owner_key)
                    normalized_weight = min(normalized_weight, max(1, self.capacity))
                if should_stop is not None and should_stop():
                    raise ApiSchedulerAcquireCancelled("API 请求在获得并发槽位前已取消")
                if self._waiting_tasks and self._waiting_tasks[0] == owner_key:
                    self._bypassed_head = 0
                else:
                    self._bypassed_head += 1
                self._remove_waiter_locked(owner_key)
                self._active_total_weight += normalized_weight
                self._active_lane_weight[lane] = (
                    self._active_lane_weight.get(lane, 0) + normalized_weight
                )
                if self._recovery is not None and self._active_total_weight >= self.capacity:
                    self._recovery.note_saturated()
                if normalized_category == API_REQUEST_CATEGORY_NORMAL:
                    self._active_normal_weight += normalized_weight
                else:
                    self._active_recovery_weight += normalized_weight
                return ApiSchedulerLease(
                    weight=normalized_weight, generation=self._generation, lane=lane
                )
            finally:
                if normalized_category != API_REQUEST_CATEGORY_NORMAL:
                    self._waiting_recovery_count = max(0, self._waiting_recovery_count - 1)
                index = waiting_weights.index(entry_weight)
                del waiting_weights[index]
                if index < len(waiting_lanes):
                    del waiting_lanes[index]
                if not waiting_weights:
                    self._waiting_weights.pop(owner_key, None)
                    self._waiting_lanes.pop(owner_key, None)
                self._remove_waiter_locked(owner_key)

    def release(
        self,
        weight: int | float | ApiSchedulerLease | None = 1,
        *,
        category: str = API_REQUEST_CATEGORY_NORMAL,
        lane: str = LANE_TEXT,
    ) -> None:
        if isinstance(weight, ApiSchedulerLease):
            normalized_weight = max(1, int(weight.weight))
            lane = weight.lane or lane
        else:
            normalized_weight = _normalize_weight(weight)
        lane = lane or LANE_TEXT
        normalized_category = _normalize_category(category)
        with self._condition:
            self._active_total_weight = max(0, self._active_total_weight - normalized_weight)
            self._active_lane_weight[lane] = max(
                0, self._active_lane_weight.get(lane, 0) - normalized_weight
            )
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
        if self._recovery is None:
            return
        weight = lease.weight if isinstance(lease, ApiSchedulerLease) else _normalize_weight(lease)
        with self._condition:
            raised = self._recovery.record_success(weight, self.capacity)
            if raised is not None and raised > self.capacity:
                self.capacity = raised
                self._refresh_normal_soft_limit_locked()
                self._condition.notify_all()

    def set_capacity(self, capacity: int) -> None:
        with self._condition:
            if self._recovery is not None:
                normalized = max(1, int(capacity or 1))
                was_reduced = self.capacity < self._recovery.ceiling
                self._recovery.set_ceiling(normalized)
                self.initial_capacity = normalized
                self.capacity = (
                    min(self.capacity, normalized)
                    if was_reduced or self._recovery.ramp
                    else normalized
                )
                self._refresh_normal_soft_limit_locked()
                self._condition.notify_all()
                return
            self.capacity = max(int(capacity or 1), self._active_total_weight, 1)
            self.initial_capacity = max(self.initial_capacity, self.capacity)
            self._adaptive_capacity_levels = build_adaptive_capacity_levels(
                self.initial_capacity
            )
            self.minimum_capacity = _minimum_capacity(self.initial_capacity)
            self._refresh_normal_soft_limit_locked()
            self._condition.notify_all()

    def register_concurrency_limit_hit(
        self,
        request_generation: int | None,
    ) -> ApiConcurrencyLimitDecision:
        with self._condition:
            if self._recovery is not None:
                self._recovery.note_limit_signal()
            decision = decide_concurrency_limit_hit(
                capacity=self.capacity,
                minimum_capacity=self.minimum_capacity,
                levels=self._adaptive_capacity_levels,
                generation=self._generation,
                request_generation=request_generation,
                reduce=self._recovery.reduce if self._recovery is not None else None,
            )
            if decision.action == API_CONCURRENCY_ACTION_REDUCED:
                self.capacity = decision.current_capacity
                self._refresh_normal_soft_limit_locked()
                self._generation = decision.generation
                self._condition.notify_all()
            return decision

    def _reset_capacity_locked(self) -> None:
        total = max(1, max(self._task_capacities.values(), default=1))
        # 「自动」档：有任务给了起始值，组就不设固定值，从起始值爬到上限（Lantern 的做法）。
        # 起始值取各任务里最大的（没给起始值的任务按它的固定值算），不超过上限。
        ramp = bool(self._task_starts)
        ramp_start = (
            min(
                total,
                max(
                    self._task_starts.get(owner, capacity)
                    for owner, capacity in self._task_capacities.items()
                ),
            )
            if ramp
            else None
        )
        # Concurrency recovery: the level belongs to the connection, so
        # a task joining or leaving keeps it (only the ceiling follows the
        # tasks' values), and a fresh group starts from the level the last
        # tasks on this connection ended at, if that was recent.
        if self._recovery is None:
            remembered = (
                recall_stable_level(self._resource_key)
                if self._resource_key is not None
                else None
            )
            start = remembered if remembered is not None else ramp_start
            self._recovery = AdaptiveConcurrency(total, start=start, ramp=ramp)
            self.capacity = self._recovery.capacity
        else:
            was_reduced = self.capacity < self._recovery.ceiling
            self._recovery.set_ceiling(total)
            self._recovery.ramp = ramp
            if ramp:
                # A ramped group keeps the level it has climbed to; a task
                # joining raises only the ceiling, never jumps to it.
                self.capacity = min(self.capacity, total)
            else:
                self.capacity = min(self.capacity, total) if was_reduced else total
            self._recovery.capacity = self.capacity
        self.initial_capacity = total
        lane_caps: dict[str, int] = {}
        for caps in self._task_lane_caps.values():
            for lane, cap in caps.items():
                lane_caps[lane] = max(lane_caps.get(lane, 0), cap)
        self._lane_caps = lane_caps
        self._adaptive_capacity_levels = build_adaptive_capacity_levels(total)
        self.minimum_capacity = 1
        self._refresh_normal_soft_limit_locked()
        self._generation += 1
        self._condition.notify_all()

    def _refresh_normal_soft_limit_locked(self) -> None:
        self.normal_soft_limit = _normal_soft_limit(self.capacity, self._normal_soft_ratio)

    def _can_acquire_locked(
        self,
        owner_key: str,
        weight: int,
        category: str,
        lane: str = LANE_TEXT,
    ) -> bool:
        if self._active_total_weight + weight > self.capacity:
            return False
        if not lane_fits(lane, weight, self._active_lane_weight, self._lane_caps):
            return False
        if not self._waiting_tasks or self._waiting_tasks[0] != owner_key:
            if not self._may_pass_head_locked():
                return False
        return self._passes_normal_soft_limit_locked(weight, category)

    def _may_pass_head_locked(self) -> bool:
        """A later task may go first while the head task's request cannot fit.

        Strict first-come order used to leave free slots idle: a head request
        needing 8 of the 3 free slots kept another task's 1-slot request
        waiting until enough leases came back (#281).  Overtaking is allowed
        only while the head's smallest request still does not fit, and at
        most ``capacity`` times before the head gets its slot.
        """
        if not self._waiting_tasks:
            return True
        if self._bypassed_head >= max(1, self.capacity):
            return False
        head = self._waiting_tasks[0]
        weights = self._waiting_weights.get(head)
        if not weights:
            return True
        lanes = self._waiting_lanes.get(head, [])
        # A head whose requests all wait on an image sub-limit cannot use the
        # free slots either: let other tasks' requests through meanwhile.
        if lanes and len(lanes) == len(weights) and not any(
            lane_fits(lane, min(w, max(1, self.capacity)), self._active_lane_weight, self._lane_caps)
            for w, lane in zip(weights, lanes)
        ):
            return True
        need = min(min(weights), max(1, self.capacity))
        return self._active_total_weight + need > self.capacity

    def _passes_normal_soft_limit_locked(self, weight: int, category: str) -> bool:
        """Leave recovery work a share of the group once it becomes active.

        Mirrors ``WeightedApiScheduler._can_acquire``: without this the recovery
        bookkeeping above is written and reported but never decides anything,
        so retry / review threads of a task compete with its own main
        translation traffic and lose.
        """
        if category != API_REQUEST_CATEGORY_NORMAL:
            return True
        recovery_pressure = self._waiting_recovery_count > 0 or self._active_recovery_weight > 0
        if not recovery_pressure:
            return True
        if self._active_normal_weight + weight <= self.normal_soft_limit:
            return True
        # Allow one overweight regular request through if it fits globally.
        # This avoids deadlock when a single large batch exceeds the soft cap.
        return self._active_normal_weight == 0

    def _add_waiter_locked(self, owner_key: str) -> None:
        if owner_key not in self._waiting_task_set:
            self._waiting_tasks.append(owner_key)
            self._waiting_task_set.add(owner_key)

    def _remove_waiter_locked(self, owner_key: str) -> None:
        if owner_key not in self._waiting_task_set:
            return
        self._waiting_task_set.discard(owner_key)
        try:
            self._waiting_tasks.remove(owner_key)
        except ValueError:
            pass
        self._condition.notify_all()


class ScheduledTaskLease:
    """Idempotent ownership handle for an active scheduled task."""

    def __init__(
        self,
        registry: "TaskResourceRegistry",
        token: str,
        schedulers: Mapping[Hashable, TaskGroupScheduler],
    ) -> None:
        self._registry = registry
        self._token = token
        self._schedulers = dict(schedulers)
        self._released = False
        self._release_lock = threading.Lock()

    @property
    def released(self) -> bool:
        with self._release_lock:
            return self._released

    def scheduler_for(self, resource: Hashable) -> TaskGroupScheduler | None:
        return self._schedulers.get(resource)

    def release(self) -> bool:
        with self._release_lock:
            if self._released:
                return False
            self._released = True
        self._registry._release_scheduled(self._token)
        return True


class TaskResourceRegistry:
    """Atomically reserve model API groups for background translation tasks.

    An empty or unknown resource set is treated conservatively: it conflicts
    with every other task. Known disjoint API groups may run concurrently.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._reservations: dict[str, TaskResourceReservation] = {}
        self._scheduled: dict[str, ScheduledTaskReservation] = {}
        self._groups: dict[Hashable, FairApiGroupScheduler] = {}
        self._revision = 0

    def acquire(
        self,
        *,
        owner_key: str,
        owner_label: str,
        resources: Iterable[Hashable] | None,
    ) -> TaskResourceLease | None:
        resource_set = frozenset(resources or ())
        candidate = TaskResourceReservation(
            owner_key=str(owner_key or "").strip(),
            owner_label=str(owner_label or "").strip() or "Other task",
            resources=resource_set,
            conservative=not resource_set,
        )
        with self._lock:
            if any(
                self._conflicts(candidate, held)
                for held in self._reservations.values()
            ):
                return None
            token = uuid.uuid4().hex
            self._reservations[token] = candidate
        return TaskResourceLease(self, token)

    def reservations(self) -> tuple[TaskResourceReservation, ...]:
        with self._lock:
            return tuple(self._reservations.values())

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def reserve_task(
        self,
        *,
        owner_key: str,
        owner_label: str,
        task_type: str,
        group_capacities: Mapping[Hashable, int] | None,
        expected_revision: int | None = None,
        group_starts: Mapping[Hashable, int] | None = None,
        group_lane_caps: Mapping[Hashable, Mapping[str, int]] | None = None,
    ) -> TaskReservationAttempt:
        """Atomically enforce the same-type slot and reserve shared groups.

        ``group_starts``: groups on the 「自动」 rate preset, with the level to
        start from; their capacity is the ceiling they may climb to.
        ``group_lane_caps``: image sub-limits inside a group (core.rate_lanes).
        """
        starts = dict(group_starts or {})
        lane_caps = dict(group_lane_caps or {})
        normalized_type = str(task_type or "").strip() or "other"
        capacities = {
            resource: max(1, int(capacity or 1))
            for resource, capacity in (group_capacities or {}).items()
        }
        candidate = ScheduledTaskReservation(
            owner_key=str(owner_key or "").strip(),
            owner_label=str(owner_label or "").strip() or "Other task",
            task_type=normalized_type,
            resources=frozenset(capacities),
            group_capacities=tuple(capacities.items()),
        )
        with self._lock:
            if expected_revision is not None and expected_revision != self._revision:
                return TaskReservationAttempt(None, "stale", self._revision)
            if any(item.task_type == normalized_type for item in self._scheduled.values()):
                return TaskReservationAttempt(None, "surface_busy", self._revision)
            token = uuid.uuid4().hex
            schedulers: dict[Hashable, TaskGroupScheduler] = {}
            self._scheduled[token] = candidate
            for resource, capacity in capacities.items():
                group = self._groups.get(resource)
                if group is None:
                    group = self._groups[resource] = FairApiGroupScheduler(resource)
                schedulers[resource] = group.add_task(
                    candidate.owner_key,
                    capacity,
                    starts.get(resource),
                    lane_caps.get(resource),
                )
            self._revision += 1
            return TaskReservationAttempt(
                ScheduledTaskLease(self, token, schedulers),
                None,
                self._revision,
            )

    def scheduling_risk(
        self,
        *,
        task_type: str,
        group_capacities: Mapping[Hashable, int] | None,
    ) -> dict[str, object]:
        """Return a non-secret view of active shared groups for preflight."""
        capacities = dict(group_capacities or {})
        with self._lock:
            busy = any(
                item.task_type == str(task_type or "").strip()
                for item in self._scheduled.values()
            )
            shared: list[dict[str, object]] = []
            for resource, candidate_capacity in capacities.items():
                participants = [
                    item
                    for item in self._scheduled.values()
                    if resource in item.resources
                ]
                if not participants:
                    continue
                # 同一条连接上的总并发取各任务里最大的那个（见 FairApiGroupScheduler）。
                active_capacity = max(item.capacity_for(resource) for item in participants)
                candidate = max(1, int(candidate_capacity or 1))
                shared.append(
                    {
                        "resource": resource,
                        "active_owner_keys": [item.owner_key for item in participants],
                        "active_capacity": active_capacity,
                        "candidate_capacity": candidate,
                        "total_potential_capacity": max(active_capacity, candidate),
                    }
                )
            return {
                "surface_busy": busy,
                "shared_groups": shared,
                "revision": self._revision,
            }

    def _release(self, token: str) -> None:
        with self._lock:
            self._reservations.pop(token, None)

    def _release_scheduled(self, token: str) -> None:
        with self._lock:
            reservation = self._scheduled.pop(token, None)
            if reservation is None:
                return
            for resource in reservation.resources:
                group = self._groups.get(resource)
                if group is None:
                    continue
                group.remove_task(reservation.owner_key)
                if group.empty:
                    self._groups.pop(resource, None)
            self._revision += 1

    @staticmethod
    def _conflicts(
        candidate: TaskResourceReservation,
        held: TaskResourceReservation,
    ) -> bool:
        return bool(
            candidate.conservative
            or held.conservative
            or candidate.resources.intersection(held.resources)
        )


def _normalize_category(category: str) -> str:
    return API_REQUEST_CATEGORY_NORMAL if category == API_REQUEST_CATEGORY_NORMAL else "recovery"


def _normalize_weight(weight: int | float | None) -> int:
    try:
        return max(1, int(math.ceil(float(weight or 1))))
    except (TypeError, ValueError, OverflowError):
        return 1


def _minimum_capacity(initial_capacity: int) -> int:
    return max(1, int(math.floor(max(1, initial_capacity) * 0.2)))


def _normal_soft_limit(capacity: int, ratio: float) -> int:
    return max(1, int(math.floor(max(1, capacity) * ratio)))
