"""CAD 2D 空间索引与有向包围盒（OBB）原语。

从 ``core/cad_bilingual_v3.py`` 抽出的独立空间索引模块，供 V3 双语排版、
新排版核心（``cad_layout_core``）、单元前判（``cad_layout_units``）与
断字合并（``cad_text_merge``）共享，避免跨模块引用私有名与循环依赖。
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from core.formats.cad.cad_geometry import Segment, to_local

Segment2D = Segment

COARSE_LEVELS = 12
# 排图上标注时每处理这么多个物件看一次停止。
STOP_CHECK_EVERY = 2000
COARSE_MAX_CELLS = 64
# 单次网格查询最多扫描的格数；超大或退化包围盒超过上限时退回线性扫描，防止百万次循环卡死。
QUERY_MAX_CELLS = 4096
# 查大物件时把查询框再放宽一点，抵消浮点舍入，保证不漏（多查出来的会被精确判定滤掉）。
COARSE_QUERY_SLACK = 1e-6


def segment_intersects_aabb(
    x1: float, y1: float, x2: float, y2: float,
    left: float, bottom: float, right: float, top: float,
) -> bool:
    """Liang-Barsky 精确判定 2D 线段与轴对齐矩形是否相交。"""
    dx = x2 - x1
    dy = y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x1 - left), (dx, right - x1), (-dy, y1 - bottom), (dy, top - y1)):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
            continue
        t = q / p
        if p < 0.0:
            if t > t1:
                return False
            t0 = max(t0, t)
        else:
            if t < t0:
                return False
            t1 = min(t1, t)
    return t0 <= t1


@dataclass(frozen=True, slots=True)
class OrientedBox:
    """任意旋转角的 2D 有向包围盒（OBB）。"""

    cx: float
    cy: float
    width: float
    height: float
    rotation_deg: float = 0.0

    def axes(self) -> tuple[tuple[float, float], tuple[float, float]]:
        angle = math.radians(self.rotation_deg)
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        return (cos_a, sin_a), (-sin_a, cos_a)

    def corners(self) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
        (ux, uy), (vx, vy) = self.axes()
        hw, hh = self.width * 0.5, self.height * 0.5
        return (
            (self.cx - ux * hw - vx * hh, self.cy - uy * hw - vy * hh),
            (self.cx + ux * hw - vx * hh, self.cy + uy * hw - vy * hh),
            (self.cx + ux * hw + vx * hh, self.cy + uy * hw + vy * hh),
            (self.cx - ux * hw + vx * hh, self.cy - uy * hw + vy * hh),
        )

    def aabb(self) -> tuple[float, float, float, float]:
        (ux, uy), (vx, vy) = self.axes()
        hw, hh = self.width * 0.5, self.height * 0.5
        ex = abs(ux) * hw + abs(vx) * hh
        ey = abs(uy) * hw + abs(vy) * hh
        return self.cx - ex, self.cy - ey, self.cx + ex, self.cy + ey

    def local_bounds(self) -> tuple[float, float, float, float]:
        """在自身旋转坐标系中的 ``(left, right, bottom, top)``。"""
        lx, ly = to_local(self.cx, self.cy, self.rotation_deg)
        hw, hh = self.width * 0.5, self.height * 0.5
        return lx - hw, lx + hw, ly - hh, ly + hh

    def expanded(self, pad_x: float, pad_y: float | None = None) -> OrientedBox:
        py = pad_x if pad_y is None else pad_y
        return OrientedBox(
            cx=self.cx,
            cy=self.cy,
            width=max(0.0, self.width + 2.0 * pad_x),
            height=max(0.0, self.height + 2.0 * py),
            rotation_deg=self.rotation_deg,
        )

    def intersects(self, other: OrientedBox, eps: float = 1e-6) -> bool:
        """2D 分离轴定理（SAT）精确判定两个任意角度 OBB 是否重叠。"""
        ax1, ay1, ax2, ay2 = self.aabb()
        bx1, by1, bx2, by2 = other.aabb()
        if ax2 <= bx1 + eps or bx2 <= ax1 + eps or ay2 <= by1 + eps or by2 <= ay1 + eps:
            return False
        dx = other.cx - self.cx
        dy = other.cy - self.cy
        u1, v1 = self.axes()
        u2, v2 = other.axes()
        hw1, hh1 = self.width * 0.5, self.height * 0.5
        hw2, hh2 = other.width * 0.5, other.height * 0.5
        for ax, ay in (u1, v1, u2, v2):
            dist = abs(dx * ax + dy * ay)
            r1 = hw1 * abs(u1[0] * ax + u1[1] * ay) + hh1 * abs(v1[0] * ax + v1[1] * ay)
            r2 = hw2 * abs(u2[0] * ax + u2[1] * ay) + hh2 * abs(v2[0] * ax + v2[1] * ay)
            if dist >= r1 + r2 - eps:
                return False
        return True

    def intersects_segment(self, x1: float, y1: float, x2: float, y2: float, pad: float = 0.0) -> bool:
        """将线段变换到 OBB 局部系后做精确相交判定。"""
        (ux, uy), (vx, vy) = self.axes()
        d1x, d1y = x1 - self.cx, y1 - self.cy
        d2x, d2y = x2 - self.cx, y2 - self.cy
        lx1, ly1 = d1x * ux + d1y * uy, d1x * vx + d1y * vy
        lx2, ly2 = d2x * ux + d2y * uy, d2x * vx + d2y * vy
        hw = self.width * 0.5 + pad
        hh = self.height * 0.5 + pad
        return segment_intersects_aabb(lx1, ly1, lx2, ly2, -hw, -hh, hw, hh)

    def edge_point_toward(self, tx: float, ty: float) -> tuple[float, float]:
        """从 OBB 中心射向目标点 ``(tx, ty)`` 与 OBB 外边界的交点（确保引线不压字）。"""
        (ux, uy), (vx, vy) = self.axes()
        dx, dy = tx - self.cx, ty - self.cy
        lx = dx * ux + dy * uy
        ly = dx * vx + dy * vy
        if abs(lx) < 1e-12 and abs(ly) < 1e-12:
            return self.cx, self.cy
        hw = max(self.width * 0.5, 1e-9)
        hh = max(self.height * 0.5, 1e-9)
        scale_x = hw / abs(lx) if abs(lx) > 1e-12 else math.inf
        scale_y = hh / abs(ly) if abs(ly) > 1e-12 else math.inf
        t = min(scale_x, scale_y)
        ex, ey = lx * t, ly * t
        return self.cx + ex * ux + ey * vx, self.cy + ex * uy + ey * vy


def safe_cell_size(cell_size: float) -> float:
    return cell_size if math.isfinite(cell_size) and cell_size > 1e-3 else 1e-3


def is_finite_obb(box: OrientedBox) -> bool:
    return (
        math.isfinite(box.cx)
        and math.isfinite(box.cy)
        and math.isfinite(box.width)
        and math.isfinite(box.height)
        and math.isfinite(box.rotation_deg)
    )


def grid_cell_range(
    min_x: float,
    min_y: float,
    max_x: float,
    max_y: float,
    inv_cell: float,
    max_cells: int,
) -> tuple[int, int, int, int] | None:
    """计算轴对齐框覆盖的网格下标范围 ``(ix0, ix1, iy0, iy1)``。

    - 坐标含 ``NaN`` 或包围盒倒置（``min > max``）时返回 ``(1, 0, 1, 0)``（空范围，0 次迭代）；
    - 坐标含 ``±inf``、乘以 ``inv_cell`` 溢出、或覆盖格数超过 ``max_cells`` 时返回 ``None``，
      由调用方退回线性扫描（不建百万次循环，也不抛 ``OverflowError`` / ``ValueError``）。
    """
    if math.isnan(min_x) or math.isnan(min_y) or math.isnan(max_x) or math.isnan(max_y):
        return (1, 0, 1, 0)
    if min_x > max_x or min_y > max_y:
        return (1, 0, 1, 0)
    sx0, sx1 = min_x * inv_cell, max_x * inv_cell
    sy0, sy1 = min_y * inv_cell, max_y * inv_cell
    if not (math.isfinite(sx0) and math.isfinite(sx1) and math.isfinite(sy0) and math.isfinite(sy1)):
        return None
    ix0, ix1 = math.floor(sx0), math.floor(sx1)
    iy0, iy1 = math.floor(sy0), math.floor(sy1)
    if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) > max_cells:
        return None
    return ix0, ix1, iy0, iy1


class CoarseBoxIndex:
    """跨很多格子的大物件（贯穿全图的长线、超大文字框）用的多层粗网格。

    以前这类物件全塞进一个「每次都查」的公共桶，市政总图里长管线、道路、等高线成千上万，
    每个候选框都要把它们挨个算一遍，几千条标注就排上半小时。这里按包围盒大小放进每格
    边长 ``base × 8^k`` 的那一层（盒子在该层不超过 ``COARSE_MAX_CELLS`` 格），只回包围盒
    和查询框所在格子相交的那些；真正相不相交仍由调用方逐个精确判定，所以结果与逐个比对相同。
    """

    __slots__ = ("_base", "_levels", "_level_items", "_everywhere")

    def __init__(self, base_cell: float) -> None:
        self._base = safe_cell_size(base_cell)
        self._levels: dict[int, dict[tuple[int, int], list[int]]] = {}
        self._level_items: dict[int, list[int]] = {}
        self._everywhere: list[int] = []

    def insert(self, idx: int, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
        if math.isnan(min_x) or math.isnan(min_y) or math.isnan(max_x) or math.isnan(max_y):
            return
        if min_x > max_x or min_y > max_y:
            return
        if not (math.isfinite(min_x) and math.isfinite(min_y) and math.isfinite(max_x) and math.isfinite(max_y)):
            self._everywhere.append(idx)
            return
        for level in range(1, COARSE_LEVELS + 1):
            size = self._base * (8.0 ** level)
            if not math.isfinite(size) or size <= 0.0:
                break
            cells = grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / size, COARSE_MAX_CELLS)
            if cells is not None:
                ix0, ix1, iy0, iy1 = cells
                grid = self._levels.setdefault(level, {})
                self._level_items.setdefault(level, []).append(idx)
                for ix in range(ix0, ix1 + 1):
                    for iy in range(iy0, iy1 + 1):
                        grid.setdefault((ix, iy), []).append(idx)
                return
        self._everywhere.append(idx)

    def query(self, min_x: float, min_y: float, max_x: float, max_y: float) -> set[int]:
        if math.isnan(min_x) or math.isnan(min_y) or math.isnan(max_x) or math.isnan(max_y):
            return set()
        if min_x > max_x or min_y > max_y:
            return set()
        found: set[int] = set(self._everywhere)
        for level, grid in self._levels.items():
            size = self._base * (8.0 ** level)
            if not math.isfinite(size) or size <= 0.0:
                found.update(self._level_items[level])
                continue
            cells = grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / size, QUERY_MAX_CELLS)
            if cells is None:
                found.update(self._level_items[level])
                continue
            ix0, ix1, iy0, iy1 = cells
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    bucket = grid.get((ix, iy))
                    if bucket:
                        found.update(bucket)
        return found


def bbox_slack(bbox: tuple[float, float, float, float], pad: float = 0.0) -> tuple[float, float, float, float]:
    min_x, min_y, max_x, max_y = bbox
    if math.isnan(pad) or math.isnan(min_x) or math.isnan(min_y) or math.isnan(max_x) or math.isnan(max_y):
        return (math.nan, math.nan, math.nan, math.nan)
    if min_x > max_x or min_y > max_y:
        return bbox
    if not (math.isfinite(min_x) and math.isfinite(min_y) and math.isfinite(max_x) and math.isfinite(max_y)):
        return bbox
    margin = pad + COARSE_QUERY_SLACK * (1.0 + abs(min_x) + abs(min_y) + abs(max_x) + abs(max_y))
    if not math.isfinite(margin):
        return (-math.inf, -math.inf, math.inf, math.inf) if margin > 0 else bbox
    return min_x - margin, min_y - margin, max_x + margin, max_y + margin


class SpatialGridIndex:
    """2D 均匀网格空间哈希，加速 OBB 与线段碰撞查询。"""

    def __init__(
        self,
        cell_size: float,
        hard_segments: Sequence[Segment2D],
        bg_segments: Sequence[Segment2D],
        text_boxes: Sequence[OrientedBox],
        check_stop: Callable[[], None] | None = None,
    ) -> None:
        self.cell_size = safe_cell_size(cell_size)
        self._hard_segs: list[Segment2D] = []
        self._bg_segs: list[Segment2D] = []
        self._texts: list[OrientedBox] = []
        self._hard_grid: dict[tuple[int, int], list[int]] = {}
        self._bg_grid: dict[tuple[int, int], list[int]] = {}
        self._text_grid: dict[tuple[int, int], list[int]] = {}
        self._hard_big = CoarseBoxIndex(self.cell_size)
        self._bg_big = CoarseBoxIndex(self.cell_size)
        self._text_big = CoarseBoxIndex(self.cell_size)
        for step, seg in enumerate(hard_segments):
            if check_stop is not None and step % STOP_CHECK_EVERY == 0:
                check_stop()
            if not (math.isfinite(seg[0]) and math.isfinite(seg[1]) and math.isfinite(seg[2]) and math.isfinite(seg[3])):
                continue
            idx = len(self._hard_segs)
            self._hard_segs.append(seg)
            self._insert_bbox(
                self._hard_grid, self._hard_big, idx,
                min(seg[0], seg[2]), min(seg[1], seg[3]), max(seg[0], seg[2]), max(seg[1], seg[3]),
            )
        for step, seg in enumerate(bg_segments):
            if check_stop is not None and step % STOP_CHECK_EVERY == 0:
                check_stop()
            if not (math.isfinite(seg[0]) and math.isfinite(seg[1]) and math.isfinite(seg[2]) and math.isfinite(seg[3])):
                continue
            idx = len(self._bg_segs)
            self._bg_segs.append(seg)
            self._insert_bbox(
                self._bg_grid, self._bg_big, idx,
                min(seg[0], seg[2]), min(seg[1], seg[3]), max(seg[0], seg[2]), max(seg[1], seg[3]),
            )
        for step, box in enumerate(text_boxes):
            if check_stop is not None and step % STOP_CHECK_EVERY == 0:
                check_stop()
            self.add_text_box(box)

    def _cells(self, min_x: float, min_y: float, max_x: float, max_y: float) -> tuple[int, int, int, int]:
        inv = 1.0 / self.cell_size
        return (
            math.floor(min_x * inv),
            math.floor(max_x * inv),
            math.floor(min_y * inv),
            math.floor(max_y * inv),
        )

    def _insert_bbox(
        self,
        grid: dict[tuple[int, int], list[int]],
        big: CoarseBoxIndex,
        idx: int,
        min_x: float, min_y: float, max_x: float, max_y: float,
    ) -> None:
        if not (math.isfinite(min_x) and math.isfinite(min_y) and math.isfinite(max_x) and math.isfinite(max_y)):
            return
        if min_x > max_x or min_y > max_y:
            return
        cells = grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / self.cell_size, 256)
        # 超过 256 格的大物件（贯穿全图的线段等）不铺满细网格，放进多层粗网格。
        if cells is None:
            big.insert(idx, min_x, min_y, max_x, max_y)
            return
        ix0, ix1, iy0, iy1 = cells
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                grid.setdefault((ix, iy), []).append(idx)

    def add_text_box(self, box: OrientedBox) -> None:
        if not is_finite_obb(box):
            return
        aabb = box.aabb()
        if not (math.isfinite(aabb[0]) and math.isfinite(aabb[1]) and math.isfinite(aabb[2]) and math.isfinite(aabb[3])):
            return
        idx = len(self._texts)
        self._texts.append(box)
        self._insert_bbox(self._text_grid, self._text_big, idx, *aabb)

    @staticmethod
    def _query_cells(
        grid: dict[tuple[int, int], list[int]],
        cells: tuple[int, int, int, int],
    ) -> set[int]:
        ix0, ix1, iy0, iy1 = cells
        found: set[int] = set()
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = grid.get((ix, iy))
                if bucket:
                    found.update(bucket)
        return found

    def _query_indices(self, grid: dict[tuple[int, int], list[int]], bbox: tuple[float, float, float, float]) -> set[int]:
        cells = grid_cell_range(*bbox, 1.0 / self.cell_size, QUERY_MAX_CELLS)
        if cells is None:
            found: set[int] = set()
            for bucket in grid.values():
                found.update(bucket)
            return found
        return self._query_cells(grid, cells)

    def hits_hard_obstacle(self, candidate: OrientedBox, text_pad: float, extra_boxes: Sequence[OrientedBox] = ()) -> bool:
        """硬红线：命中任意其他文字（含保护垫）、尺寸线或表格格线即返回 True（一票否决）。"""
        if not is_finite_obb(candidate) or not math.isfinite(text_pad):
            return False
        padded = candidate.expanded(text_pad, text_pad)
        if not is_finite_obb(padded):
            return False
        if self._texts:
            pbbox = padded.aabb()
            p_cells = grid_cell_range(*pbbox, 1.0 / self.cell_size, QUERY_MAX_CELLS)
            if p_cells is None:
                for box in self._texts:
                    if padded.intersects(box):
                        return True
            else:
                for idx in self._query_cells(self._text_grid, p_cells):
                    if padded.intersects(self._texts[idx]):
                        return True
                for idx in self._text_big.query(*bbox_slack(pbbox)):
                    if padded.intersects(self._texts[idx]):
                        return True
        for box in extra_boxes:
            if is_finite_obb(box) and padded.intersects(box):
                return True
        if self._hard_segs:
            cbbox = candidate.aabb()
            c_cells = grid_cell_range(*cbbox, 1.0 / self.cell_size, QUERY_MAX_CELLS)
            if c_cells is None:
                for seg in self._hard_segs:
                    if candidate.intersects_segment(*seg, pad=text_pad * 0.5):
                        return True
            else:
                for idx in self._query_cells(self._hard_grid, c_cells):
                    if candidate.intersects_segment(*self._hard_segs[idx], pad=text_pad * 0.5):
                        return True
                # 线段判定带 0.5×保护垫，候选框转任意角后包围盒最多外扩 √2 倍垫宽。
                for idx in self._hard_big.query(*bbox_slack(cbbox, abs(text_pad) * 0.75)):
                    if candidate.intersects_segment(*self._hard_segs[idx], pad=text_pad * 0.5):
                        return True
        return False

    def text_overlap(self, candidate: OrientedBox) -> tuple[float, float]:
        """候选框和已有文字的重叠（按外接矩形近似）：``(最大重叠比例, 重叠面积合计)``。

        比例 = 重叠面积 ÷ 两框中较小的那个的面积。排版核心兜底时用：挑压得最少的位置，只差保护垫、
        几乎碰不到字的不算压字。"""
        if not self._texts or not is_finite_obb(candidate):
            return 0.0, 0.0
        min_x, min_y, max_x, max_y = candidate.aabb()
        if not (math.isfinite(min_x) and math.isfinite(min_y) and math.isfinite(max_x) and math.isfinite(max_y)):
            return 0.0, 0.0
        area = max(0.0, max_x - min_x) * max(0.0, max_y - min_y)
        cells = grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / self.cell_size, QUERY_MAX_CELLS)
        if cells is None:
            candidates: Iterable[int] = range(len(self._texts))
        else:
            fine = self._query_cells(self._text_grid, cells)
            big = self._text_big.query(*bbox_slack((min_x, min_y, max_x, max_y)))
            candidates = [*fine, *(idx for idx in big if idx not in fine)]
        worst = 0.0
        total = 0.0
        for idx in candidates:
            o_min_x, o_min_y, o_max_x, o_max_y = self._texts[idx].aabb()
            w = min(max_x, o_max_x) - max(min_x, o_min_x)
            h = min(max_y, o_max_y) - max(min_y, o_min_y)
            if w <= 0 or h <= 0:
                continue
            other = (o_max_x - o_min_x) * (o_max_y - o_min_y)
            total += w * h
            worst = max(worst, w * h / max(1e-12, min(area, other)))
        return worst, total

    def count_background_crossings(self, candidate: OrientedBox) -> int:
        """统计候选框穿过的背景虚线/墙线/细钢筋线数量（不否决，用于平局计分与 90=3 判定）。"""
        if not self._bg_segs or not is_finite_obb(candidate):
            return 0
        cbbox = candidate.aabb()
        cells = grid_cell_range(*cbbox, 1.0 / self.cell_size, QUERY_MAX_CELLS)
        if cells is None:
            return sum(1 for seg in self._bg_segs if candidate.intersects_segment(*seg))
        count = 0
        for idx in self._query_cells(self._bg_grid, cells):
            if candidate.intersects_segment(*self._bg_segs[idx]):
                count += 1
        for idx in self._bg_big.query(*bbox_slack(cbbox)):
            if candidate.intersects_segment(*self._bg_segs[idx]):
                count += 1
        return count


def local_rect_world_aabb(
    left: float, right: float, bottom: float, top: float, rotation_deg: float,
) -> tuple[float, float, float, float]:
    """文字局部坐标系矩形 ``[left, right] × [bottom, top]`` 在世界坐标系里的外接轴对齐框。"""
    if abs(rotation_deg % 360.0) < 1e-9:
        return left, bottom, right, top
    angle = math.radians(rotation_deg)
    cos, sin = math.cos(angle), math.sin(angle)
    xs = (
        left * cos - bottom * sin,
        right * cos - bottom * sin,
        left * cos - top * sin,
        right * cos - top * sin,
    )
    ys = (
        left * sin + bottom * cos,
        right * sin + bottom * cos,
        left * sin + top * cos,
        right * sin + top * cos,
    )
    return min(xs), min(ys), max(xs), max(ys)


class SegmentBoxIndex:
    """世界坐标系线段的 2D 网格 + 多层粗网格索引，按原顺序返回包围盒相交的候选线段。"""

    __slots__ = ("_segs", "_cell", "_grid", "_big")

    def __init__(
        self,
        segments: Sequence[Segment2D],
        cell_size: float,
        check_stop: Callable[[], None] | None = None,
    ) -> None:
        self._segs = list(segments)
        self._cell = safe_cell_size(cell_size)
        self._grid: dict[tuple[int, int], list[int]] = {}
        self._big = CoarseBoxIndex(self._cell)
        inv = 1.0 / self._cell
        for idx, (x1, y1, x2, y2) in enumerate(self._segs):
            if check_stop is not None and idx % STOP_CHECK_EVERY == 0:
                check_stop()
            if not (math.isfinite(x1) and math.isfinite(y1) and math.isfinite(x2) and math.isfinite(y2)):
                continue
            min_x, max_x = (x1, x2) if x1 <= x2 else (x2, x1)
            min_y, max_y = (y1, y2) if y1 <= y2 else (y2, y1)
            cells = grid_cell_range(min_x, min_y, max_x, max_y, inv, 256)
            if cells is None:
                self._big.insert(idx, min_x, min_y, max_x, max_y)
                continue
            ix0, ix1, iy0, iy1 = cells
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    self._grid.setdefault((ix, iy), []).append(idx)

    def query(self, min_x: float, min_y: float, max_x: float, max_y: float) -> list[Segment2D]:
        if not self._segs:
            return []
        s_min_x, s_min_y, s_max_x, s_max_y = bbox_slack((min_x, min_y, max_x, max_y))
        cells = grid_cell_range(s_min_x, s_min_y, s_max_x, s_max_y, 1.0 / self._cell, QUERY_MAX_CELLS)
        if cells is None:
            return list(self._segs)
        ix0, ix1, iy0, iy1 = cells
        if ix0 > ix1 or iy0 > iy1:
            return []
        found: set[int] = set(self._big.query(s_min_x, s_min_y, s_max_x, s_max_y))
        grid = self._grid
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = grid.get((ix, iy))
                if bucket:
                    found.update(bucket)
        segs = self._segs
        return [segs[idx] for idx in sorted(found)]
