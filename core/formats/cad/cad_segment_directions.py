"""按方向给线段建索引：只取在某个文字方向上「横平竖直」的那些线。

找设计说明的分隔线、表格格线时，每个文字方向都要把整张图的线段转到文字坐标系里，再挑出
在那个坐标系里横平竖直的线。市政总图沿管线走的标注方向五花八门，一张图几百个方向，
每个方向都把几十万条线转一遍坐标，光这一步就要几分钟。

一条线在文字坐标系里是横的或竖的，它在世界坐标里的方向就必然和文字方向（或再转 90°）
相差极小。这里先按世界方向把线段排好，每个文字方向只取方向在附近的那些线（加上太短、
坐标太大而方向算不准的线，这些一律带上），再交给原来的判定；原来判定为横或竖的线
一条不少，所以结果和以前逐条比完全一样。
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Sequence

Segment = tuple[float, float, float, float]

# 方向窗口（弧度）：比调用方判定横竖用的容差宽一个数量级以上。
_WINDOW = 1e-3
# 线太短或坐标相对线长太大时，方向算不准，直接带上。
_MAX_ANGLE_DOUBT = 1e-4
_HALF_TURN = math.pi


class SegmentDirections:
    """一组线段按世界方向排好的索引，供 :meth:`axis_aligned` 按文字方向取用。"""

    __slots__ = ("_segments", "_angles", "_order", "_always")

    def __init__(self, segments: Sequence[Segment], *, slope_tolerance: float) -> None:
        """``slope_tolerance``：调用方判横竖时允许的 ``|Δ纵| / max(|Δ横|, 1)`` 上限。"""
        self._segments = list(segments)
        keyed: list[tuple[float, int]] = []
        always: list[int] = []
        for idx, (x1, y1, x2, y2) in enumerate(self._segments):
            dx, dy = x2 - x1, y2 - y1
            length = math.hypot(dx, dy)
            magnitude = abs(x1) + abs(y1) + abs(x2) + abs(y2)
            if not (math.isfinite(length) and math.isfinite(magnitude)) or length <= 0.0:
                always.append(idx)
                continue
            doubt = slope_tolerance * max(1.0, 1.0 / length) + 1e-13 * magnitude / length
            if doubt > _MAX_ANGLE_DOUBT:
                always.append(idx)
                continue
            keyed.append((math.atan2(dy, dx) % _HALF_TURN, idx))
        keyed.sort()
        self._angles = [angle for angle, _ in keyed]
        self._order = [idx for _, idx in keyed]
        self._always = always

    def _near(self, angle: float, picked: set[int]) -> None:
        angle %= _HALF_TURN
        low, high = angle - _WINDOW, angle + _WINDOW
        ranges = [(low, high)]
        if low < 0.0:
            ranges = [(0.0, high), (low + _HALF_TURN, _HALF_TURN)]
        elif high > _HALF_TURN:
            ranges = [(low, _HALF_TURN), (0.0, high - _HALF_TURN)]
        for start, stop in ranges:
            lo = bisect.bisect_left(self._angles, start)
            hi = bisect.bisect_right(self._angles, stop)
            picked.update(self._order[lo:hi])

    def axis_aligned(self, rotation_deg: float) -> list[Segment]:
        """在旋转 ``rotation_deg`` 度的文字坐标系里可能横平竖直的线段，保持原来的先后顺序。"""
        if not self._segments:
            return []
        picked: set[int] = set(self._always)
        base = math.radians(rotation_deg)
        self._near(base, picked)
        self._near(base + _HALF_TURN / 2, picked)
        return [self._segments[idx] for idx in sorted(picked)]
