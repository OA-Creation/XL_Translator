"""改动前（main 3a45366e）的排版算法原样留底，供 test_cad_callout_speed 逐项对比新算法结果不变。

只在测试里用；不要在业务代码里引用。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from core.formats.cad.cad_bilingual_v3 import (
    C3_ARRAY_ALIGN_TOLERANCE_RATIO,
    C3_ARRAY_MAX_SPACING_RATIO,
    C3_COMPANION_MAX_GAP_RATIO,
    CalloutItem,
    OrientedBox,
    Segment2D,
)
from core.formats.cad.cad_geometry import to_local as _to_local
from core.formats.cad.cad_notes_layout import (
    Box,
    NoteTextItem,
    Segment,
    _crossed_by_vertical_line,
    _is_short_kv_value,
    cad_display_text,
)

class OldSpatialGridIndex:
    """2D 均匀网格空间哈希，加速 OBB 与线段碰撞查询。"""

    def __init__(
        self,
        cell_size: float,
        hard_segments: Sequence[Segment2D],
        bg_segments: Sequence[Segment2D],
        text_boxes: Sequence[OrientedBox],
        **_ignored: object,
    ) -> None:
        self.cell_size = max(cell_size, 1e-3)
        self._hard_segs: list[Segment2D] = list(hard_segments)
        self._bg_segs: list[Segment2D] = list(bg_segments)
        self._texts: list[OrientedBox] = list(text_boxes)
        self._hard_grid: dict[tuple[int, int], list[int]] = {}
        self._bg_grid: dict[tuple[int, int], list[int]] = {}
        self._text_grid: dict[tuple[int, int], list[int]] = {}
        for idx, seg in enumerate(self._hard_segs):
            self._insert_bbox(self._hard_grid, idx, min(seg[0], seg[2]), min(seg[1], seg[3]), max(seg[0], seg[2]), max(seg[1], seg[3]))
        for idx, seg in enumerate(self._bg_segs):
            self._insert_bbox(self._bg_grid, idx, min(seg[0], seg[2]), min(seg[1], seg[3]), max(seg[0], seg[2]), max(seg[1], seg[3]))
        for idx, box in enumerate(self._texts):
            self._insert_bbox(self._text_grid, idx, *box.aabb())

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
        idx: int,
        min_x: float, min_y: float, max_x: float, max_y: float,
    ) -> None:
        ix0, ix1, iy0, iy1 = self._cells(min_x, min_y, max_x, max_y)
        # 避免超长贯穿全图的线段撑爆哈希桶，超过 256 格的放入公共溢出桶 (-10^9, -10^9)。
        if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) > 256:
            grid.setdefault((-10**9, -10**9), []).append(idx)
            return
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                grid.setdefault((ix, iy), []).append(idx)

    def add_text_box(self, box: OrientedBox) -> None:
        idx = len(self._texts)
        self._texts.append(box)
        self._insert_bbox(self._text_grid, idx, *box.aabb())

    def _query_indices(self, grid: dict[tuple[int, int], list[int]], bbox: tuple[float, float, float, float]) -> set[int]:
        ix0, ix1, iy0, iy1 = self._cells(*bbox)
        found: set[int] = set(grid.get((-10**9, -10**9), ()))
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = grid.get((ix, iy))
                if bucket:
                    found.update(bucket)
        return found

    def hits_hard_obstacle(self, candidate: OrientedBox, text_pad: float, extra_boxes: Sequence[OrientedBox] = ()) -> bool:
        """硬红线：命中任意其他文字（含保护垫）、尺寸线或表格格线即返回 True（一票否决）。"""
        padded = candidate.expanded(text_pad, text_pad)
        pbbox = padded.aabb()
        for idx in self._query_indices(self._text_grid, pbbox):
            if padded.intersects(self._texts[idx]):
                return True
        for box in extra_boxes:
            if padded.intersects(box):
                return True
        cbbox = candidate.aabb()
        for idx in self._query_indices(self._hard_grid, cbbox):
            if candidate.intersects_segment(*self._hard_segs[idx], pad=text_pad * 0.5):
                return True
        return False

    def count_background_crossings(self, candidate: OrientedBox) -> int:
        """统计候选框穿过的背景虚线/墙线/细钢筋线数量（不否决，用于平局计分与 90=3 判定）。"""
        cbbox = candidate.aabb()
        count = 0
        for idx in self._query_indices(self._bg_grid, cbbox):
            if candidate.intersects_segment(*self._bg_segs[idx]):
                count += 1
        return count


def old_find_companion_below(
    src_obb: OrientedBox,
    exempt_boxes: Sequence[OrientedBox],
) -> float | None:
    """查找紧贴原文正下方 ``≤ 1.2H`` 处的免译短副标（如 ``L=2.20m``），返回其局部底边 y。"""
    rot = src_obb.rotation_deg
    s_left, s_right, s_bottom, s_top = src_obb.local_bounds()
    h = max(s_top - s_bottom, 1e-6)
    lowest_companion_bottom: float | None = None
    for box in exempt_boxes:
        angle_diff = abs((box.rotation_deg - rot + 90.0) % 180.0 - 90.0)
        if angle_diff > 10.0:
            continue
        corners = [_to_local(x, y, rot) for x, y in box.corners()]
        b_left = min(pt[0] for pt in corners)
        b_right = max(pt[0] for pt in corners)
        b_bottom = min(pt[1] for pt in corners)
        b_top = max(pt[1] for pt in corners)
        # 水平重叠且上沿紧贴原文底边下方 ≤ 1.2H
        if min(s_right, b_right) - max(s_left, b_left) <= 0.0:
            continue
        vertical_gap = s_bottom - b_top
        if (
            -0.25 * h <= vertical_gap <= C3_COMPANION_MAX_GAP_RATIO * h
            and (lowest_companion_bottom is None or b_bottom < lowest_companion_bottom)
        ):
            lowest_companion_bottom = b_bottom
    return lowest_companion_bottom


def old_detect_array_clusters(items: Sequence[CalloutItem], _check_stop: object = None) -> list[list[int]]:
    """识别同排（``Δy < 0.5H``）或同列（``Δx < 0.5H``）重复/同类标注阵列，返回下标簇。"""
    n = len(items)
    if n < 2:
        return []
    # 按旋转角归组（0° 与 180° 同轴，90° 与 270° 同轴）。
    by_angle: dict[float, list[int]] = {}
    for idx, item in enumerate(items):
        angle_key = round(item.source_obb.rotation_deg % 180.0, 1)
        by_angle.setdefault(angle_key, []).append(idx)

    assigned: set[int] = set()
    clusters: list[list[int]] = []

    for angle_key, indices in by_angle.items():
        if len(indices) < 2:
            continue
        locals_map = {
            idx: _to_local(items[idx].source_obb.cx, items[idx].source_obb.cy, angle_key)
            for idx in indices
        }
        # 先检测同水平排（Δy < 0.5H），再检测同垂直列（Δx < 0.5H）。
        for axis in ("row", "col"):
            remaining = [idx for idx in indices if idx not in assigned]
            if len(remaining) < 2:
                continue
            if axis == "row":
                remaining.sort(key=lambda i: (locals_map[i][1], locals_map[i][0]))
            else:
                remaining.sort(key=lambda i: (locals_map[i][0], locals_map[i][1]))
            visited: set[int] = set()
            for seed in remaining:
                if seed in visited:
                    continue
                seed_h = max(items[seed].source_obb.height, 1e-6)
                sx, sy = locals_map[seed]
                band = [seed]
                visited.add(seed)
                for other in remaining:
                    if other in visited:
                        continue
                    oh = max(items[other].source_obb.height, 1e-6)
                    if abs(oh - seed_h) > 0.20 * max(oh, seed_h):
                        continue
                    ox, oy = locals_map[other]
                    perp = abs(oy - sy) if axis == "row" else abs(ox - sx)
                    if perp < C3_ARRAY_ALIGN_TOLERANCE_RATIO * min(seed_h, oh):
                        band.append(other)
                if len(band) < 2:
                    continue
                # 按主轴排序并按间距上限切分连续阵列。
                band.sort(key=lambda i: locals_map[i][0] if axis == "row" else locals_map[i][1])
                run = [band[0]]
                for nxt in band[1:]:
                    prev = run[-1]
                    step = abs(
                        (locals_map[nxt][0] - locals_map[prev][0])
                        if axis == "row"
                        else (locals_map[nxt][1] - locals_map[prev][1])
                    )
                    ref_h = max(items[prev].source_obb.height, 1e-6)
                    if step <= C3_ARRAY_MAX_SPACING_RATIO * ref_h:
                        run.append(nxt)
                    else:
                        if len(run) >= 2:
                            clusters.append(run)
                            assigned.update(run)
                            visited.update(run)
                        run = [nxt]
                if len(run) >= 2:
                    clusters.append(run)
                    assigned.update(run)
                    visited.update(run)
    return clusters


def old_pair_right_kv_values(
    items: Sequence[NoteTextItem],
    local_boxes: Mapping[int, Box],
    local_segs: Sequence[Segment],
    height_tolerance: float,
) -> tuple[dict[int, NoteTextItem], set[int]]:
    """识别同行右侧紧邻短数值项，将其与左侧说明描述锚定配对。"""
    paired: dict[int, NoteTextItem] = {}
    consumed_right_ids: set[int] = set()

    ordered = sorted(items, key=lambda it: (-local_boxes[it.entity_id][3], local_boxes[it.entity_id][0]))
    for left_it in ordered:
        if left_it.entity_id in consumed_right_ids:
            continue
        left_text = left_it.text.strip()
        if not left_text or _is_short_kv_value(left_text):
            continue
        lb = local_boxes[left_it.entity_id]
        lh = left_it.height
        left_w = max(lb[1] - lb[0], lh)
        best_right: NoteTextItem | None = None
        best_dx = math.inf
        for cand in ordered:
            if cand.entity_id == left_it.entity_id or cand.entity_id in consumed_right_ids:
                continue
            if abs(cand.height - lh) / max(lh, 1e-9) > height_tolerance:
                continue
            if not _is_short_kv_value(cand.text):
                continue
            rb = local_boxes[cand.entity_id]
            dx = rb[0] - lb[1]
            if dx <= -0.1 * lh or dx > max(25.0 * lh, 2.0 * left_w):
                continue
            v_overlap = min(lb[3], rb[3]) - max(lb[2], rb[2])
            if v_overlap < 0.45 * min(lb[3] - lb[2], rb[3] - rb[2]):
                continue
            if _crossed_by_vertical_line(local_segs, lb, rb, lh):
                continue
            # 确认左侧行具备说明键值特征（以 - / • / : 开头结尾，或较长描述文本）
            is_kv_desc = (
                left_text.startswith(("-", "–", "•", "·"))
                or left_text.endswith((":", "：", "."))
                or len(cad_display_text(left_text).replace(" ", "")) >= 8
            )
            if not is_kv_desc:
                continue
            if dx < best_dx:
                best_dx = dx
                best_right = cand
        if best_right is not None:
            paired[left_it.entity_id] = best_right
            consumed_right_ids.add(best_right.entity_id)
    return paired, consumed_right_ids


class OldCompanionLookup:
    """接口同新的 _CompanionIndex，内部照旧把全部免译文字挨个比一遍。"""

    def __init__(self, boxes: Sequence[OrientedBox], _cell_size: float) -> None:
        self._boxes = list(boxes)

    def find_below(self, src_obb: OrientedBox) -> float | None:
        return old_find_companion_below(src_obb, self._boxes)
