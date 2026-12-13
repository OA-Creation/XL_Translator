"""Let concurrency climb back after upstream rate limiting (work package 1.1).

Before this, every 429 walked the scheduler down 80 % → 60 % → 40 % → 20 % of
the configured value and nothing ever raised it again: a 20-second limit at the
start of a task kept a 30-request connection at 6 for the rest of the run
(209 s → 775 s on the same file, docs/PERF_ARCH_REVIEW_2026-12-01.md §4).

The rules (docs/TRANSLATION_UPGRADE_DESIGN_2026-12-02.md §3.1):

- Down: each limit step goes to ``floor(current × 0.7)``, never below 1.
- Up: after :data:`RECOVERY_QUIET_SECONDS` without any limit signal, and with
  at least ``current × 2`` worth of requests completed in that stretch, go up
  one step (``× 1.25``, at least +1), never above the configured value.
- Damping: a limit within :data:`PROBATION_SECONDS` of a raise goes straight
  back to the level held before that raise, and the next raise waits twice
  as long (15, 30, 60 … at most :data:`RECOVERY_MAX_WAIT_SECONDS`).
- Memory: when a connection's tasks all finish below the configured value, the
  level is kept for :data:`STABLE_LEVEL_MEMORY_SECONDS` and the next task on
  the same connection starts from it instead of hitting the limit again.

Request *weights* (not request counts) are what the schedulers budget, so the
"current × 2" requirement is counted in completed weight.

Ramp mode (the 「自动」 rate preset, maple 2026-12-13, after Lantern's
``src-tauri/src/ai/rate_limit.rs``): there is no fixed value.  The scheduler
starts below its ceiling (text 20 of 64) and climbs by the same steps, with one
extra condition taken from Lantern: a raise is only earned after the
scheduler was actually full (a request had to wait for a slot, or every slot
was taken) since the last change.  Growing a limit nobody is using would only
make the next burst hit the provider harder.  The level a ramped connection
reached is remembered even at the ceiling, so the next task starts there.

This class holds no lock: every method is called with the owning scheduler's
condition held.  Only the cross-task memory has its own lock.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Hashable

from loguru import logger


# 【初始值】，见细则 3.1；校准后写回细则。
REDUCE_FACTOR = 0.7
RAISE_FACTOR = 1.25
# 细则写的初始值是 30 秒；评审的限流脚本上 30 秒一档要 180 秒才回到设置值
# （292 秒，没到 260 秒的目标），校准成 15 秒。防抖窗口仍是 30 秒，见下。
RECOVERY_QUIET_SECONDS = 15.0
RECOVERY_MAX_WAIT_SECONDS = 600.0
PROBATION_SECONDS = 30.0
SUCCESS_WEIGHT_FACTOR = 2
STABLE_LEVEL_MEMORY_SECONDS = 600.0


def _now() -> float:
    """Module-level clock so tests can replace it."""
    return time.monotonic()


def reduced_capacity(capacity: int) -> int:
    """One step down: ``floor(capacity × 0.7)``, always at least one lower, min 1."""
    capacity = max(1, int(capacity))
    target = int(math.floor(capacity * REDUCE_FACTOR))
    if target >= capacity:
        target = capacity - 1
    return max(1, target)


def raised_capacity(capacity: int, ceiling: int) -> int:
    """One step up: ``× 1.25`` and at least +1, never above ``ceiling``."""
    capacity = max(1, int(capacity))
    return min(max(1, int(ceiling)), max(capacity + 1, int(math.floor(capacity * RAISE_FACTOR))))


class AdaptiveConcurrency:
    """Down/up policy for one scheduler (one connection group or one task)."""

    def __init__(
        self,
        ceiling: int,
        *,
        start: int | None = None,
        clock: Callable[[], float] | None = None,
        ramp: bool = False,
    ) -> None:
        self._clock = clock or (lambda: _now())
        # Ramp mode: climbing needs the slots to have been used (see the
        # module docstring).  ``_saturated`` is set by the owning scheduler.
        self.ramp = bool(ramp)
        self._saturated = False
        self.ceiling = max(1, int(ceiling or 1))
        self.capacity = self.ceiling if start is None else max(1, min(int(start), self.ceiling))
        self.recovery_wait = RECOVERY_QUIET_SECONDS
        now = self._clock()
        # Start of the current quiet stretch: the last limit signal or the last
        # level change, whichever came later.
        self._quiet_since = now
        self._completed_weight = 0
        self._raised_at: float | None = None
        self._level_before_raise: int | None = None

    # -- signals -----------------------------------------------------------

    def note_saturated(self) -> None:
        """Every slot was in use, or a request had to wait for one."""
        self._saturated = True

    def note_limit_signal(self) -> None:
        """Any limit feedback, including stale ones: restart the quiet clock."""
        self._quiet_since = self._clock()
        self._completed_weight = 0

    def reduce(self, capacity: int) -> int:
        """Return the level to drop to for a limit hit at ``capacity``.

        Within the probation window of a raise, go back to the level held
        before it and make the next raise wait twice as long.
        """
        now = self._clock()
        capacity = max(1, int(capacity))
        since_raise = None if self._raised_at is None else now - self._raised_at
        in_probation = since_raise is not None and since_raise < PROBATION_SECONDS
        if (
            in_probation
            and self._level_before_raise is not None
            and self._level_before_raise < capacity
        ):
            target = self._level_before_raise
            self.recovery_wait = min(RECOVERY_MAX_WAIT_SECONDS, self.recovery_wait * 2)
            logger.debug(
                f"并发回升后 {since_raise:.0f}s 内又被限流：退回 {target}，"
                f"下次回升前等 {self.recovery_wait:.0f}s"
            )
        else:
            target = reduced_capacity(capacity)
        self._raised_at = None
        self._level_before_raise = None
        self.capacity = target
        self._quiet_since = now
        self._completed_weight = 0
        self._saturated = False
        return target

    def record_success(self, weight: int, capacity: int) -> int | None:
        """Count one finished request; return a new, higher level when due."""
        now = self._clock()
        capacity = max(1, int(capacity))
        self.capacity = capacity
        if self._raised_at is not None and now - self._raised_at >= PROBATION_SECONDS:
            # The raised level held: it is the new stable level.
            self._raised_at = None
            self._level_before_raise = None
            if capacity >= self.ceiling:
                # Fully recovered: the episode is over.
                self.recovery_wait = RECOVERY_QUIET_SECONDS
        if capacity >= self.ceiling:
            self._completed_weight = 0
            return None
        self._completed_weight += max(1, int(weight or 1))
        if now - self._quiet_since < self.recovery_wait:
            return None
        if self._completed_weight < SUCCESS_WEIGHT_FACTOR * capacity:
            return None
        if self.ramp and not self._saturated:
            # Nothing waited for a slot: the current level is enough.
            return None
        target = raised_capacity(capacity, self.ceiling)
        # A limit during probation falls back one step, to this level.  (Falling
        # back to the last level that had fully held was tried: climbing every
        # 15 s keeps restarting probation, so one hit at 25 dropped straight
        # back to 11 in the periodic-limit run.)
        self._level_before_raise = capacity
        self._raised_at = now
        self._quiet_since = now
        self._completed_weight = 0
        self._saturated = False
        self.capacity = target
        logger.debug(f"一段时间没有再被限流：并发 {capacity} → {target}（上限 {self.ceiling}）")
        return target

    def set_ceiling(self, ceiling: int) -> None:
        self.ceiling = max(1, int(ceiling or 1))
        self.capacity = min(self.capacity, self.ceiling)

    @property
    def stable_level(self) -> int:
        """The level last known to hold (the pre-raise level while on probation)."""
        if self._raised_at is not None and self._level_before_raise is not None:
            return self._level_before_raise
        return self.capacity


# -- per-connection memory across tasks -----------------------------------

_MEMORY: dict[Hashable, tuple[int, float]] = {}
_MEMORY_LOCK = threading.Lock()


def remember_stable_level(
    key: Hashable,
    level: int,
    ceiling: int,
    *,
    clock: Callable[[], float] | None = None,
    keep_at_ceiling: bool = False,
) -> None:
    """Keep a connection's limited level for the next task on it.

    ``keep_at_ceiling``: a ramped connection (「自动」) keeps its level even
    at the ceiling, so the next task does not climb from the start again.
    """
    now = (clock or _now)()
    with _MEMORY_LOCK:
        if level >= ceiling and not keep_at_ceiling:
            _MEMORY.pop(key, None)
        else:
            _MEMORY[key] = (max(1, int(level)), now)


def recall_stable_level(
    key: Hashable,
    *,
    clock: Callable[[], float] | None = None,
) -> int | None:
    now = (clock or _now)()
    with _MEMORY_LOCK:
        entry = _MEMORY.get(key)
        if entry is None:
            return None
        level, stored_at = entry
        if now - stored_at > STABLE_LEVEL_MEMORY_SECONDS:
            _MEMORY.pop(key, None)
            return None
        return level


def forget_stable_levels() -> None:
    """Tests only."""
    with _MEMORY_LOCK:
        _MEMORY.clear()
