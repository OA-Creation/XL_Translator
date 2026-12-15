"""批的大小按模型自适应（翻译升级工作包 3b，细则第七节）。

以前每批的条数和字数是定死的（Word 8 段、Excel 20 格，每批 1,000 字）。当年定得小，是因为
早期的轻量模型一次写很多条时常常不按格式回答，整批作废。现在分成两件事：

- **上限由尺子定**：测过的模型写进下面的 ``TESTED_MODELS``（按模型名前缀），上限是它在尺子上
  质量不降、格式失败率不超过 1% 的那一档。没测过的模型、本地模型上限是第 1 档，和以前一样。
- **实际值跟着失败率走**（``AdaptiveSizer``）：从这个模型上次稳住的档起步（记在模型档案
  ``model_throughput_profiles`` 里）；连续 30 批没有格式失败，就拿之后每十批里的一批试上一档，
  试满 10 批都没失败才整体升上去；最近 20 批里格式失败超过 1 批，立刻降一档。
- **格式失败**：回答解析不了、缺条超过一半、被截断。只缺一两条不算，那是带编号返回的补缺
  （core.numbered_batch）。超时、限流、服务端出错和格式无关，不算。

用户在「翻译参数」里填了每批条数或字符上限，完全按用户的，不自适应。

实验 E1 用环境变量 ``TRANSLATOR_BATCH_TIER=<1-5>`` 把档位钉死（不升不降、不看上限、
不写模型档案），用来逐档过尺子。
"""

from __future__ import annotations

import math
import os
import threading
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Generic, TypeVar

from loguru import logger

from core.context_pack import ContextPack, split_skeleton
from core.unit_order import BatchCursor, UnitOrder

T = TypeVar("T")

# 档位：第 1 档就是以前的定值（「翻译参数」不填时的默认），往上按倍数放大条数和字数。
# Word 8 → 12 → 16 → 24 → 32 段，Excel 20 → 30 → 40 → 60 → 80 格（细则 7.2）。
TIER_FACTORS: tuple[float, ...] = (1.0, 1.5, 2.0, 3.0, 4.0)
MAX_TIER = len(TIER_FACTORS)

# 运行时怎么调（细则 7.3）【初始值】
UPGRADE_STREAK = 30  # 当前档连续这么多批没有格式失败，开始试上一档
TRIAL_EVERY = 10  # 试的时候每十批里有一批用上一档（「接下来的一成批次」）
TRIAL_BATCHES = 10  # 试满这么多批
TRIAL_FAILURE_RATE = 0.01  # 试的那些批失败率不超过 1% 才升（10 批里就是一批都不能失败）
DOWNGRADE_WINDOW = 20  # 看最近这么多批
DOWNGRADE_FAILURES = 2  # 里面格式失败超过 1 批（5%）就降一档
STALE_DAYS = 30  # 档案里的记录超过这么多天，从低一档重新试起（中转站可能悄悄换了底层模型）

SURFACES = frozenset({"excel", "word"})
FIXED_TIER_ENV = "TRANSLATOR_BATCH_TIER"

RETURN_NUMBERED = "numbered"
RETURN_LEGACY = "legacy"


@dataclass(frozen=True)
class ModelCeiling:
    """尺子量过的模型（实验 E1）。``prefix`` 按模型名开头匹配，不分大小写。"""

    prefix: str
    max_tier: int = 1
    # 带编号返回（工作包 2b）对它是否更稳：某个模型用新格式失败率更高，就记 legacy（细则 5.3）。
    return_format: str = RETURN_NUMBERED


# 随版本更新。没有列在这里的模型：上限第 1 档，带编号返回。
# gpt-6-luna（2026-12-02，E1 两轮）：第 3 档两轮都不比第 1 档差、格式失败 1/240；第 4 档第一轮法译中
# 检查点变差（照抄缩写），第 5 档第二轮法译中盲评变差，所以上限取第 3 档。
TESTED_MODELS: tuple[ModelCeiling, ...] = (ModelCeiling("gpt-6-luna", max_tier=3),)


def tested_model(model: str) -> ModelCeiling | None:
    name = str(model or "").strip().casefold()
    if not name:
        return None
    best: ModelCeiling | None = None
    for entry in TESTED_MODELS:
        prefix = entry.prefix.casefold()
        if name.startswith(prefix) and (best is None or len(prefix) > len(best.prefix)):
            best = entry
    return best


def model_return_format(model: str) -> str:
    entry = tested_model(model)
    return entry.return_format if entry is not None else RETURN_NUMBERED


def fixed_tier() -> int | None:
    """实验用：环境变量钉死的档位。"""
    raw = str(os.environ.get(FIXED_TIER_ENV, "") or "").strip()
    if not raw:
        return None
    try:
        tier = int(raw)
    except ValueError:
        return None
    return tier if 1 <= tier <= MAX_TIER else None


def tier_limits(base_items: int, base_chars: int, tier: int) -> tuple[int, int]:
    """第 ``tier`` 档的（每批条数, 每批字数）。第 1 档就是 ``base``。"""
    factor = TIER_FACTORS[max(1, min(MAX_TIER, int(tier))) - 1]
    return max(1, round(int(base_items) * factor)), max(1, round(int(base_chars) * factor))


# ---------------------------------------------------------------------------
# 这一批的回答格式好不好（翻译那一层报进来）
# ---------------------------------------------------------------------------


class _Probe:
    """一个顶层批第一次回答的结论。``failed`` 为 None：还没回答，或者第一次是超时、限流这类
    和格式无关的错误（这一批不算数，后面重发、拆小的回答也不算）。"""

    __slots__ = ("failed", "missing", "settled", "truncated")

    def __init__(self) -> None:
        self.failed: bool | None = None
        self.settled = False
        self.missing = 0  # 第一次回答缺了几条（实验 E1 记录用）
        self.truncated = False


_PROBE: ContextVar[_Probe | None] = ContextVar("batch_tier_probe", default=None)


@contextmanager
def watching_batch() -> Iterator[_Probe]:
    """包住一个顶层批：里面第一次有结论的回答记成这一批的结果。"""
    probe = _Probe()
    token = _PROBE.set(probe)
    try:
        yield probe
    finally:
        _PROBE.reset(token)


@contextmanager
def not_watching() -> Iterator[None]:
    """拆小、补缺、逐条重发这些后续请求不算这一批的格式结果。"""
    token = _PROBE.set(None)
    try:
        yield
    finally:
        _PROBE.reset(token)


def _report(failed: bool | None) -> None:
    probe = _PROBE.get()
    if probe is not None and not probe.settled:
        probe.settled = True
        probe.failed = failed


def report_answer(missing: int, total: int, *, truncated: bool = False) -> None:
    """回答能解析：缺了 ``missing`` 条（共 ``total`` 条）。被截断、缺条超过一半算格式失败。"""
    probe = _PROBE.get()
    if probe is not None and not probe.settled:
        probe.missing, probe.truncated = int(missing), bool(truncated)
    _report(bool(truncated) or (total > 0 and missing * 2 > total))


def report_ok() -> None:
    _report(False)


FORMAT_FAILURE_REASONS = frozenset({"bad_format", "count_mismatch", "truncated"})


def report_error(exc: BaseException) -> None:
    """请求出错：解析不了、条数对不上（旧格式整批作废）、被截断算格式失败；别的错误这一批不算数。"""
    from core.call_ledger import classify_failure

    _report(True if classify_failure(exc) in FORMAT_FAILURE_REASONS else None)


# ---------------------------------------------------------------------------
# 档位
# ---------------------------------------------------------------------------


class FixedSizer:
    """档位不变：不自适应时（以及实验 E1 钉死档位时）用。"""

    adaptive = False

    def __init__(self, base_items: int, base_chars: int, tier: int = 1) -> None:
        self.base_items = max(1, int(base_items))
        self.base_chars = max(1, int(base_chars))
        self.tier = max(1, min(MAX_TIER, int(tier)))

    def next_tier(self) -> int:
        return self.tier

    def limits(self, tier: int) -> tuple[int, int]:
        return tier_limits(self.base_items, self.base_chars, tier)

    def record(self, tier: int, failed: bool | None) -> None:
        return None

    def summary(self) -> dict[str, Any]:
        return {"tier": self.tier, "adaptive": False}


class AdaptiveSizer(FixedSizer):
    """跟着格式失败率升降档（细则 7.3）。线程安全：几批同时在路上。"""

    adaptive = True

    def __init__(
        self,
        base_items: int,
        base_chars: int,
        *,
        start_tier: int = 1,
        ceiling: int = 1,
        streak: int = 0,
    ) -> None:
        self.ceiling = max(1, min(MAX_TIER, int(ceiling)))
        super().__init__(base_items, base_chars, min(int(start_tier), self.ceiling))
        self.streak = max(0, int(streak))
        self._lock = threading.Lock()
        self._recent: deque[bool] = deque(maxlen=DOWNGRADE_WINDOW)
        self._trialing = False
        self._since_trial = 0
        self._trial_sent = 0
        self._trial_done = 0
        self._trial_failed = 0
        self.batches = 0
        self.failures = 0
        self.changes: list[tuple[int, int]] = []  # (第几批之后, 换到的档)

    def next_tier(self) -> int:
        with self._lock:
            self._maybe_start_trial()
            if self._trialing and self._trial_done + self._pending_trials() < TRIAL_BATCHES:
                self._since_trial += 1
                if self._since_trial >= TRIAL_EVERY:
                    self._since_trial = 0
                    self._trial_sent += 1
                    return self.tier + 1
            return self.tier

    def _pending_trials(self) -> int:
        return self._trial_sent - self._trial_done

    def _maybe_start_trial(self) -> None:
        if not self._trialing and self.tier < self.ceiling and self.streak >= UPGRADE_STREAK:
            self._trialing = True
            self._since_trial = 0
            self._trial_sent = 0
            self._trial_done = 0
            self._trial_failed = 0

    def record(self, tier: int, failed: bool | None) -> None:
        if failed is None:
            return
        with self._lock:
            self.batches += 1
            self.failures += int(failed)
            if self._trialing and tier == self.tier + 1:
                self._record_trial(failed)
                return
            if tier > self.tier:
                return  # 降档之前发出去的大批：已经降过了，不再算
            if failed:
                self.streak = 0
                self._recent.append(True)
                if sum(self._recent) >= DOWNGRADE_FAILURES and self.tier > 1:
                    self._switch(self.tier - 1)
                return
            self._recent.append(False)
            self.streak += 1

    def _record_trial(self, failed: bool) -> None:
        self._trial_done += 1
        self._trial_failed += int(failed)
        if self._trial_failed > math.floor(TRIAL_FAILURE_RATE * TRIAL_BATCHES):
            # 试失败：留在这一档，从头再数连续成功的批。
            self._trialing = False
            self.streak = 0
            return
        if self._trial_done >= TRIAL_BATCHES:
            self._switch(self.tier + 1)

    def _switch(self, tier: int) -> None:
        logger.info(f"[批大小] 第 {self.batches} 批之后从第 {self.tier} 档换到第 {tier} 档")
        self.tier = tier
        self.streak = 0
        self._recent.clear()
        self._trialing = False
        self.changes.append((self.batches, tier))

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tier": self.tier,
                "adaptive": True,
                "ceiling": self.ceiling,
                "batches": self.batches,
                "format_failures": self.failures,
                "changes": [list(change) for change in self.changes],
            }


# ---------------------------------------------------------------------------
# 一批一批地切
# ---------------------------------------------------------------------------


class BatchFeed(Generic[T]):
    """按当前档位一批一批地切（几个线程同时取，内部加锁）。

    ``single_for(每批字数)`` 给单条够长就自己一批的门槛（Excel 是每批字数，Word 另有算法）。
    档位不变时，切出来的批和以前一次切完的一样。
    """

    def __init__(
        self,
        items: Sequence[T],
        *,
        sizer: FixedSizer,
        size_of: Callable[[T], int],
        place_of: Callable[[T], Any] | None = None,
        single_for: Callable[[int], int] = lambda chars: chars,
    ) -> None:
        self.sizer = sizer
        self._single_for = single_for
        self._cursor = BatchCursor(items, place_of=place_of or (lambda _item: None), size_of=size_of)
        self._lock = threading.Lock()
        self.sent = 0
        start_items, start_chars = sizer.limits(sizer.tier)
        self.start_items = start_items
        self.start_chars = start_chars
        self.total = self._cursor.count_left(start_items, start_chars, single_for(start_chars))
        self._total_tier = sizer.tier

    def next(self) -> tuple[int, list[T], int] | None:
        """下一批：（第几批，条目，档位）；切完了是 None。"""
        with self._lock:
            if self._cursor.done:
                return None
            tier = self.sizer.next_tier()
            items, chars = self.sizer.limits(tier)
            batch = self._cursor.take(items, chars, self._single_for(chars))
            self.sent += 1
            if self.sizer.tier != self._total_tier:
                # 档位变了：日志里「第几批 / 共几批」按新的档位重估剩下的。
                base_items, base_chars = self.sizer.limits(self.sizer.tier)
                left = self._cursor.count_left(base_items, base_chars, self._single_for(base_chars))
                self.total = self.sent + left
                self._total_tier = self.sizer.tier
            self.total = max(self.total, self.sent)
            return self.sent, batch, tier

    @property
    def done(self) -> bool:
        return self._cursor.done

    def __iter__(self) -> Iterator[tuple[int, list[T], int]]:
        while True:
            entry = self.next()
            if entry is None:
                return
            yield entry

    def run(self, tier: int, call: Callable[[], Any]) -> Any:
        """跑一个顶层批，并把它的格式结果报给档位。"""
        if not self.sizer.adaptive:
            return call()
        with watching_batch() as probe:
            result = call()
        self.sizer.record(tier, probe.failed)
        return result


class WaveFeed(Generic[T]):
    """一波或两波的批。开了「先翻骨架」（工作包 3a，core.context_pack）时，标题、表头是第一波，
    第一波的批全部回来（``finish``）之前，正文批先不发（``take`` 返回 None）。两波共用一个档位。

    批的序号两波连着编；``in_first_wave`` 说某一批是不是骨架。只有一波时就是那个 ``BatchFeed``。
    """

    def __init__(self, waves: Sequence[BatchFeed[T]]) -> None:
        self._waves = list(waves)
        self._lock = threading.Lock()
        self._wave = 0
        self._offset = 0
        self._first: set[int] = set()
        self._waiting = 0
        self.sizer = self._waves[0].sizer
        self.start_items = self._waves[0].start_items
        self.start_chars = self._waves[0].start_chars

    @property
    def total(self) -> int:
        return sum(wave.total for wave in self._waves)

    @property
    def exhausted(self) -> bool:
        return all(wave.done for wave in self._waves)

    def take(self) -> tuple[int, list[T], int] | None:
        """下一批（第几批，条目，档位）；切完了、或者还在等第一波回来时是 None。"""
        with self._lock:
            while self._wave < len(self._waves):
                feed = self._waves[self._wave]
                entry = feed.next()
                if entry is not None:
                    index, batch, tier = entry
                    index += self._offset
                    if self._wave == 0 and len(self._waves) > 1:
                        self._first.add(index)
                        self._waiting += 1
                    return index, batch, tier
                if self._wave == 0 and self._waiting > 0:
                    return None
                self._offset += feed.sent
                self._wave += 1
            return None

    next = take

    def finish(self, index: int) -> None:
        with self._lock:
            if index in self._first:
                self._waiting -= 1

    def in_first_wave(self, index: int) -> bool:
        return index in self._first

    def __iter__(self) -> Iterator[tuple[int, list[T], int]]:
        """一批一批按顺序跑（单线程）：取下一批前，上一批已经回来了。"""
        while True:
            entry = self.take()
            if entry is None:
                return
            yield entry
            self.finish(entry[0])

    def run(self, tier: int, call: Callable[[], Any]) -> Any:
        return self._waves[0].run(tier, call)


def waves(
    items: Sequence[T],
    *,
    context_pack: ContextPack | None,
    make: Callable[[Sequence[T]], BatchFeed[T]],
    source_of: Callable[[T], str] = lambda item: item,  # type: ignore[assignment,return-value]
) -> WaveFeed[T]:
    """按「先翻骨架」分成一波或两波（不开或者没有骨架时一波）。"""
    skeleton, rest = split_skeleton(items, context_pack, source_of)
    return WaveFeed([make(skeleton), make(rest)] if skeleton else [make(list(items))])


def text_feed(
    texts: Sequence[str],
    *,
    sizer: FixedSizer,
    unit_order: UnitOrder | None = None,
    context_pack: ContextPack | None = None,
) -> WaveFeed[str]:
    """Excel 那条路（engine_dispatcher.translate_texts）：单条够一批字数就自己一批。"""

    def make(part: Sequence[str]) -> BatchFeed[str]:
        return BatchFeed(
            part,
            sizer=sizer,
            size_of=lambda text: len(str(text or "")),
            place_of=unit_order.place if unit_order is not None else None,
        )

    return waves(texts, context_pack=context_pack, make=make)


# ---------------------------------------------------------------------------
# 一个任务用哪种档位、任务结束后记进模型档案
# ---------------------------------------------------------------------------


def _parse_time(raw: str) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(raw or ""))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _now() -> datetime:
    return datetime.now(UTC)


def _user_fixed(settings: Any, surface: str) -> bool:
    stored = getattr(getattr(settings, "rate", None), surface, None)
    return stored is not None and (
        getattr(stored, "batch_items", None) is not None or getattr(stored, "batch_chars", None) is not None
    )


def task_sizer(settings: Any, surface: str, rate: Any, model_config: Any) -> FixedSizer:
    """一个任务主翻译那一步的档位。

    ``rate`` 是 core.surface_rate.SurfaceRate（第 1 档的条数、字数就是它的）。
    """
    base_items, base_chars = int(rate.batch_items), int(rate.batch_chars)
    pinned = fixed_tier()
    if surface not in SURFACES or _user_fixed(settings, surface) or getattr(rate, "mode", "cloud") == "local":
        return FixedSizer(base_items, base_chars)
    if pinned is not None:
        return FixedSizer(base_items, base_chars, pinned)
    if model_config is None:
        return FixedSizer(base_items, base_chars)
    entry = tested_model(getattr(model_config, "model", ""))
    ceiling = entry.max_tier if entry is not None else 1
    if ceiling <= 1:
        return FixedSizer(base_items, base_chars)
    start, streak = _remembered(settings, model_config)
    return AdaptiveSizer(base_items, base_chars, start_tier=start, ceiling=ceiling, streak=streak)


def _remembered(settings: Any, model_config: Any) -> tuple[int, int]:
    """模型档案里记的（起步档位，连续成功的批数）。没记过是第 1 档。"""
    from core.model_throughput import model_throughput_key

    profiles = getattr(settings, "model_throughput_profiles", {}) or {}
    profile = profiles.get(model_throughput_key(model_config))
    tier = getattr(profile, "batch_tier", None)
    if not tier:
        return 1, 0
    at = _parse_time(getattr(profile, "batch_tier_at", "") or "")
    if at is None or _now() - at > timedelta(days=STALE_DAYS):
        return max(1, int(tier) - 1), 0
    return int(tier), int(getattr(profile, "batch_streak", 0) or 0)


def remember(sizer: FixedSizer | None, model_config: Any) -> bool:
    """任务结束后把稳住的档位记进模型档案（只改这一条，不碰用户正在改的别的设置）。"""
    if not isinstance(sizer, AdaptiveSizer) or model_config is None or sizer.batches == 0:
        return False
    from core.model_throughput import model_throughput_key
    from settings import ModelThroughputSettings, update_settings_atomically

    key = model_throughput_key(model_config)
    tier, streak, at = sizer.tier, sizer.streak, _now().isoformat(timespec="seconds")

    def update(current: Any) -> bool:
        stored = current.model_throughput_profiles.get(key)
        profile = stored.model_copy() if isinstance(stored, ModelThroughputSettings) else ModelThroughputSettings()
        profile.batch_tier = tier
        profile.batch_streak = streak
        profile.batch_tier_at = at
        current.model_throughput_profiles[key] = profile
        return True

    try:
        return bool(update_settings_atomically(update))
    except Exception as exc:  # noqa: BLE001 - 记不下来下次从低档起步，不影响这次任务
        logger.debug(f"[批大小] 记模型档案失败：{exc!r}")
        return False
