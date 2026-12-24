"""CAD 双语排版新核心（CAD 排版第 3 步，开关 ``cad_layout_core``，默认关）：标签、表格格、引线标注。

方案见 /mnt/project-files/cad-layout-rules/方案-2026-12-14.md 第 4④、6 节。和旧的 C3（局部标注）、
B3（封闭格）比：

- 只有一个硬约束（不压字）和一条容器约束（在格里就不出格）；离原文的距离、字号损失、穿过的线都只扣分；
- 每条译文只试少量固定位置：默认原文下方（「译文在上」时上方）→ 另一侧 → 缩字（到 ``size_min``）
  → 同一行左右 → 上下方向再外移（最多 ``max_shift`` 个字高）；都不行就缩到最小字号放在第一个位置，
  列进复核，不再推到远处，也不新拉引线；
- 译文比原文宽 ``wrap_ratio`` 倍以上就按词换行（先换行，后缩字），和原文同一对齐方式；
- 原文是一格里唯一的字：原文和译文在格内上下排，放不下两边一起缩（原文最多缩到 ``source_min``）；
- 原文下面紧贴一条肩线（引线标注）：译文整块放在肩线下 ``leader_gap``，宽度按肩线长换行。

这里只做规划（纯几何，不碰记录）；写回在 :func:`core.cad_bilingual_v3._apply_v3_bilingual_writeback`。
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from core.formats.cad.cad_bilingual_v3 import (
    ClosedCellBounds,
    estimate_clean_text_width,
)
from core.formats.cad.cad_geometry import from_local, to_local
from core.formats.cad.cad_spatial_index import OrientedBox, Segment2D, SpatialGridIndex

# ── 参数（方案第 6 节，【实测】来自原图样板） ──────────────────────────────────


@dataclass(frozen=True)
class LayoutParams:
    #: 译文在原文下方（``below``）还是上方（``above``）。
    side: str = "below"
    #: 译文字高 ÷ 原文字高。
    size_ratio: float = 0.8
    #: 缩字下限（相对原文字高）。
    size_min: float = 0.5
    #: 原文和译文之间的空（字高）：译文在下方 / 在上方。
    gap_below: float = 0.7
    gap_above: float = 0.35
    #: 引线标注：译文离肩线（字高）。
    leader_gap: float = 0.2
    #: 不在格内时最大行宽 ÷ 原文宽。
    wrap_ratio: float = 2.0
    #: 位置最多外移（字高）。
    max_shift: float = 2.0
    #: 格内留边（字高）。
    cell_padding: float = 0.15
    #: 格内原文最多缩到。
    source_min: float = 0.7
    #: 大段说明：译文字高从原文字高起缩，最小到这个比例；和原文块之间左右空、上下空（字高）。
    notes_min: float = 0.8
    notes_gap_side: float = 2.0
    notes_gap_below: float = 1.0
    #: 并排译文表离原表（字高）；表里字最多缩到这个比例（不缩最好）。
    table_gap: float = 1.4
    table_min: float = 0.6
    #: 多行译文的行距（CAD 多行文字一行占 1.67 个字高，再乘这个系数）。
    line_spacing: float = 1.0


#: CAD 多行文字默认行距：一行占几个字高。
MTEXT_PITCH = 1.67
#: 译文和别的文字之间至少留的空（译文字高的倍数）。
TEXT_PAD = 0.1
#: 兜底时重叠不到较小框的这个比例不算压字（和体检的压字口径一样）。
OVERLAP_SLIGHT = 0.05


# ── 输入、输出 ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LayoutItem:
    """一条要排的译文。``source`` 是原文（或合成一组的整组）外框；``halign`` 0 左 1 中 2 右。"""

    key: str
    translation: str
    source: OrientedBox
    char_height: float
    width_factor: float = 0.9
    font_class: str = "shx"
    halign: int = 0
    #: 原文所在的封闭格（文字局部坐标）；``sole`` 为 True 表示格里只有这一段原文。
    cell: ClosedCellBounds | None = None
    sole: bool = False
    #: 原文能不能在格内挪、缩（单段 TEXT / ATTRIB 才能）。
    movable: bool = False
    #: 原文下面紧贴的肩线（文字局部坐标）：``(left, right, y)``。
    shoulder: tuple[float, float, float] | None = None
    source_width: float = 0.0
    #: 大段说明（说明块、多行的多行文字）：整块对整块，放原文块右侧并排或下方。
    note: bool = False
    #: 原文所在图框（文字局部坐标 ``left, right, bottom, top``）：说明译文不出这个框。
    frame: tuple[float, float, float, float] | None = None


@dataclass(frozen=True)
class SourceMove:
    """格内上下排时原文的新位置：对齐点（世界坐标）、字高、对齐方式（TEXT 的 72/73）。"""

    x: float
    y: float
    height: float
    halign: int
    valign: int


@dataclass(frozen=True)
class Placement:
    key: str
    kind: str  # "label" | "leader" | "cell"
    slot: str
    lines: tuple[str, ...]
    height: float
    width_factor: float
    box: OrientedBox
    #: 多行文字的插入点（世界坐标）和对齐方式（MTEXT 71：1–9）。
    anchor: tuple[float, float]
    attachment: int
    source_move: SourceMove | None = None
    review: str = ""


@dataclass
class LayoutStats:
    labels: int = 0
    leaders: int = 0
    cells: int = 0
    wrapped: int = 0
    shrunk: int = 0
    unresolved: int = 0
    slots: dict[str, int] = field(default_factory=dict)


REVIEW_CROWDED = "附近空间不够，译文和别的文字有重叠，请核对"
REVIEW_CELL = "格内缩到最小字号仍放不下，留在格内，请核对"
REVIEW_NOTE_OUTSIDE = "说明在图框内放不下，译文放在图框外右侧，请核对"
REVIEW_NOTE_CROWDED = "说明译文附近放不下，放在原文右侧可能压字，请核对"


# ── 换行 ─────────────────────────────────────────────────────────────────────


def _wide(char: str) -> bool:
    return unicodedata.east_asian_width(char) in {"W", "F"}


def _tokens(text: str) -> list[str]:
    """换行的最小单位：西文按词（带后面的空格），汉字一个一个。"""
    tokens: list[str] = []
    for word in re.findall(r"\S+\s*", text):
        if any(_wide(char) for char in word):
            buffer = ""
            for char in word:
                if _wide(char):
                    if buffer:
                        tokens.append(buffer)
                        buffer = ""
                    tokens.append(char)
                else:
                    buffer += char
            if buffer:
                tokens.append(buffer)
        else:
            tokens.append(word)
    return tokens


def wrap_lines(
    text: str, max_width: float, height: float, width_factor: float, font_class: str,
) -> tuple[list[str], float]:
    """按 ``max_width`` 换行（不拆词；原有的换行保留）：``(各行, 最宽一行的宽)``。"""
    def measure(line: str) -> float:
        return estimate_clean_text_width(line.strip(), height, width_factor, font_class)

    lines: list[str] = []
    for paragraph in str(text).split("\n"):
        current = ""
        for token in _tokens(paragraph.strip()):
            trial = current + token
            if current and measure(trial) > max_width:
                lines.append(current.rstrip())
                current = token
            else:
                current = trial
        lines.append(current.rstrip())
    lines = [line for line in lines if line] or [str(text).strip()]
    return lines, max((measure(line) for line in lines), default=0.0)


def block_height(lines: int, height: float, params: LayoutParams) -> float:
    return height + max(0, lines - 1) * MTEXT_PITCH * params.line_spacing * height


# ── 排版器 ───────────────────────────────────────────────────────────────────


@dataclass
class _Candidate:
    slot: str
    score: float
    left: float
    right: float
    bottom: float
    top: float
    lines: tuple[str, ...]
    height: float
    attachment: int


class LayoutCore:
    """一个容器、一个方向上的排版：先排格内的、再排引线标注、最后排标签；排好的译文也算障碍。"""

    def __init__(
        self,
        rotation: float,
        text_boxes: Sequence[OrientedBox],
        lines: Sequence[Segment2D],
        params: LayoutParams | None = None,
        check_stop: Callable[[], None] | None = None,
        index: SpatialGridIndex | None = None,
    ) -> None:
        self.rotation = rotation % 360.0
        self.params = params or LayoutParams()
        self._check_stop = check_stop
        if index is not None:
            self.index = index
        else:
            heights = sorted(
                min(box.width, box.height)
                for box in text_boxes
                if math.isfinite(box.width) and math.isfinite(box.height) and box.width > 0 and box.height > 0
            ) or sorted(
                box.height for box in text_boxes if math.isfinite(box.height) and box.height > 0
            ) or [1.0]
            self.index = SpatialGridIndex(
                max(heights[len(heights) // 2] * 4.0, 1e-3), (), lines, text_boxes, check_stop=check_stop,
            )
        self.stats = LayoutStats()

    # 坐标换算：文字局部坐标（沿文字方向）↔ 世界坐标。
    def _box(self, left: float, right: float, bottom: float, top: float) -> OrientedBox:
        cx, cy = from_local((left + right) / 2, (bottom + top) / 2, self.rotation)
        return OrientedBox(cx, cy, max(right - left, 0.0), max(top - bottom, 0.0), self.rotation)

    def _blocked(self, box: OrientedBox, height: float, extra: Sequence[OrientedBox] = ()) -> bool:
        return self.index.hits_hard_obstacle(box, TEXT_PAD * height, extra)

    def _crossings(self, box: OrientedBox) -> int:
        return self.index.count_background_crossings(box)

    def place(
        self,
        items: Sequence[LayoutItem],
        *,
        progress: Callable[[int, int], None] | None = None,
    ) -> list[Placement]:
        if self._check_stop is not None:
            self._check_stop()
        order = sorted(
            items,
            key=lambda item: (-1 if item.note else
                              0 if item.cell is not None and item.sole and item.movable else
                              1 if item.shoulder is not None else 2,
                              -round(to_local(item.source.cx, item.source.cy, self.rotation)[1], 6),
                              round(to_local(item.source.cx, item.source.cy, self.rotation)[0], 6)),
        )
        placed: list[Placement] = []
        locked = self._place_rows(order)
        total = len(order)
        for done, item in enumerate(order, 1):
            if self._check_stop is not None:
                self._check_stop()
            result = locked.get(item.key)
            if result is not None:
                self._record(item, result, placed)
                if progress is not None:
                    progress(done, total)
                continue
            if item.note:
                result = self._place_note(item)
            elif item.cell is not None and item.sole and item.movable:
                result = self._place_in_cell(item)
            if result is None and item.shoulder is not None:
                result = self._place_leader(item)
            if result is None:
                result = self._place_label(item)
            self.index.add_text_box(result.box)
            self._record(item, result, placed)
            if progress is not None:
                progress(done, total)
        return placed

    def _record(self, item: LayoutItem, result: Placement, placed: list[Placement]) -> None:
        placed.append(result)
        self.stats.slots[result.slot] = self.stats.slots.get(result.slot, 0) + 1
        if len(result.lines) > 1:
            self.stats.wrapped += 1
        if result.height < self.params.size_ratio * item.char_height - 1e-9:
            self.stats.shrunk += 1
        if result.review:
            self.stats.unresolved += 1

    def _rows(self, items: Sequence[LayoutItem]) -> list[list[LayoutItem]]:
        """同一排的标签：同字高（差 10% 内）、文字中线差不到 0.25 个字高，至少两条。"""
        labels = [item for item in items
                  if not item.note and item.shoulder is None and not (item.cell is not None and item.sole)]
        mids = {id(item): sum(self._source_bounds(item)[2:]) / 2 for item in labels}
        labels.sort(key=lambda item: mids[id(item)])
        rows: list[list[LayoutItem]] = []
        for item in labels:
            middle = mids[id(item)]
            row = rows[-1] if rows else None
            if row is not None:
                head = row[0]
                if (abs(mids[id(head)] - middle) < 0.25 * head.char_height
                        and 0.9 <= item.char_height / head.char_height <= 1.1):
                    row.append(item)
                    continue
            rows.append([item])
        return [row for row in rows if len(row) >= 2]

    def _place_rows(self, items: Sequence[LayoutItem]) -> dict[str, Placement]:
        """同排同向（方案第 4④ 节）：一排标签都干净地放得下同一侧、同一字号，就一起放那一侧，译文排成一排。
        有一条放不下就整排各排各的。"""
        found: dict[str, Placement] = {}
        p = self.params
        first = p.side if p.side in {"below", "above"} else "below"
        for row in self._rows(items):
            if self._check_stop is not None:
                self._check_stop()
            size_of = {item.key: p.size_ratio * item.char_height for item in row}
            for slot in (first, "above" if first == "below" else "below"):
                boxes: list[OrientedBox] = []
                plans: list[tuple[LayoutItem, _Candidate]] = []
                for item in row:
                    size = size_of[item.key]
                    left, right, bottom, top, lines = self._label_geometry(item, slot, size, 0.0)
                    box = self._box(left, right, bottom, top)
                    # 一排一起放只在干净的位置：不出格、不压字、也不穿线（穿线的话各排各的，按分数挑）。
                    if (not self._inside_cell(item, left, right, bottom, top) or self._blocked(box, size, boxes)
                            or self._crossings(box)):
                        break
                    boxes.append(box)
                    plans.append((item, _Candidate(slot, 0.0, left, right, bottom, top, tuple(lines), size,
                                                   self._attachment(item, slot != "above"))))
                else:
                    for item, candidate in plans:
                        result = self._placement(item, "label", candidate, "")
                        self.index.add_text_box(result.box)
                        self.stats.labels += 1
                        found[item.key] = result
                    break
        return found

    # ── 标签 ──
    def _source_bounds(self, item: LayoutItem) -> tuple[float, float, float, float]:
        return item.source.local_bounds() if abs((item.source.rotation_deg - self.rotation + 180) % 360 - 180) < 1e-3 \
            else OrientedBox(item.source.cx, item.source.cy, item.source.width, item.source.height,
                             self.rotation).local_bounds()

    def _x_range(self, item: LayoutItem, left: float, right: float, width: float) -> tuple[float, float]:
        if item.halign == 1:
            middle = (left + right) / 2
            return middle - width / 2, middle + width / 2
        if item.halign == 2:
            return right - width, right
        return left, left + width

    def _attachment(self, item: LayoutItem, top_anchored: bool) -> int:
        column = {0: 1, 1: 2, 2: 3}.get(item.halign, 1)
        return column if top_anchored else column + 6

    def _wrap_width(self, item: LayoutItem, left: float, right: float) -> float:
        width = max(right - left, item.source_width, 1e-6) * self.params.wrap_ratio
        if item.cell is not None:
            pad = self.params.cell_padding * item.char_height
            width = min(width, max(item.cell.width - 2 * pad, 0.0)) or width
        return width

    def _inside_cell(self, item: LayoutItem, left: float, right: float, bottom: float, top: float) -> bool:
        cell = item.cell
        if cell is None:
            return True
        tol = 1e-6 * max(cell.width, cell.height, 1.0)
        return (cell.x_min - tol <= left and right <= cell.x_max + tol
                and cell.y_min - tol <= bottom and top <= cell.y_max + tol)

    def _label_candidates(self, item: LayoutItem) -> list[tuple[float, str, float, float, float]]:
        """``(基本分, 位置, 字高, 上下外移, 左右滑动)``，按基本分从小到大。

        基本分 = 外移距离（字高）+ 4×字号损失 + 位置偏好（另一侧 0.3、同一行左右 1）。原来只试「缩字不外移」
        和「原字号外移」两串，缩一点再挪一点、左右滑一点这类组合没试，挤的地方明明附近有空也只能压字。
        """
        p = self.params
        h = item.char_height
        first = p.side if p.side in {"below", "above"} else "below"
        other = "above" if first == "below" else "below"
        base = p.size_ratio * h
        sizes = []
        size = base
        while size >= p.size_min * h - 1e-9:
            sizes.append(size)
            size -= 0.1 * h
        steps = []
        step = 0.0
        while step <= p.max_shift + 1e-9:
            steps.append(step)
            step += 0.5
        found: list[tuple[float, str, float, float, float]] = []
        for slot, preference in ((first, 0.0), (other, 0.3)):
            for size in sizes:
                loss = 4.0 * max(0.0, base - size) / h
                for vshift in steps:
                    for hshift in steps:
                        if vshift + hshift > p.max_shift + 1e-9:
                            continue
                        for direction in ((0.0,) if hshift == 0 else (-1.0, 1.0)):
                            found.append((vshift + hshift + loss + preference, slot, size, vshift * h,
                                          direction * hshift * h))
        for slot in ("right", "left"):
            for size in sizes:
                found.append((1.0 + 4.0 * max(0.0, base - size) / h, slot, size, 0.0, 0.0))
        found.sort(key=lambda row: row[0])
        return found

    def _label_geometry(
        self,
        item: LayoutItem,
        slot: str,
        size: float,
        shift: float,
        slide: float = 0.0,
        *,
        bounds: tuple[float, float, float, float] | None = None,
        wrap_cache: dict[float, tuple[list[str], float, float]] | None = None,
        wrap_width: float | None = None,
    ) -> tuple[float, float, float, float, list[str]]:
        p = self.params
        h = item.char_height
        left, right, bottom, top = bounds if bounds is not None else self._source_bounds(item)
        cached = wrap_cache.get(size) if wrap_cache is not None else None
        if cached is not None:
            lines, width, total = cached
        else:
            w_limit = wrap_width if wrap_width is not None else self._wrap_width(item, left, right)
            lines, width = wrap_lines(item.translation, w_limit, size, item.width_factor, item.font_class)
            total = block_height(len(lines), size, p)
            if wrap_cache is not None:
                wrap_cache[size] = (lines, width, total)
        if slot in {"left", "right"}:
            middle = (bottom + top) / 2
            gap = 0.5 * h
            x0 = right + gap if slot == "right" else left - gap - width
            return x0, x0 + width, middle - total / 2, middle + total / 2, lines
        x0, x1 = self._x_range(item, left, right, width)
        x0, x1 = x0 + slide, x1 + slide
        # 矮格（表格一行）地方小：上下空按格内上下排的空（0.3 个译文字高），不按图面上的 0.7 / 0.35 个原文字高。
        tight = item.cell is not None and item.cell.height < 4.0 * h
        gap_below = 0.3 * size if tight else p.gap_below * h
        gap_above = 0.3 * size if tight else p.gap_above * h
        if slot == "below":
            upper = bottom - gap_below - shift
            return x0, x1, upper - total, upper, lines
        lower = top + gap_above + shift
        return x0, x1, lower, lower + total, lines

    def _score(self, item: LayoutItem, slot: str, size: float, shift: float, box: OrientedBox) -> float:
        h = item.char_height
        loss = max(0.0, self.params.size_ratio * h - size) / h
        side = 0.0 if slot == (self.params.side or "below") else 0.3 if slot in {"below", "above"} else 1.0
        return shift / h + 4.0 * loss + side + 0.25 * self._crossings(box)

    def _place_label(self, item: LayoutItem) -> Placement:
        best: _Candidate | None = None
        bounds = self._source_bounds(item)
        wrap_width = self._wrap_width(item, bounds[0], bounds[1])
        wrap_cache: dict[float, tuple[list[str], float, float]] = {}
        candidates = self._label_candidates(item)
        for base_score, slot, size, shift, slide in candidates:
            # 候选按基本分排好了，穿线只会加分：已有的比剩下的基本分还低，就不用再试。
            if best is not None and best.score <= base_score + 1e-9:
                break
            left, right, bottom, top, lines = self._label_geometry(
                item, slot, size, shift, slide, bounds=bounds, wrap_cache=wrap_cache, wrap_width=wrap_width,
            )
            if not self._inside_cell(item, left, right, bottom, top):
                continue
            box = self._box(left, right, bottom, top)
            if self._blocked(box, size):
                continue
            score = base_score + 0.25 * self._crossings(box)
            if best is None or score < best.score - 1e-9:
                best = _Candidate(slot, score, left, right, bottom, top, tuple(lines), size,
                                  self._attachment(item, slot != "above"))
        review = ""
        if best is None:
            best, overlaps = self._fallback(item, bounds=bounds, wrap_cache=wrap_cache, wrap_width=wrap_width,
                                            candidates=candidates)
            review = REVIEW_CROWDED if overlaps else ""
        self.stats.labels += 1
        return self._placement(item, "label", best, review)

    def _fallback(
        self,
        item: LayoutItem,
        *,
        bounds: tuple[float, float, float, float] | None = None,
        wrap_cache: dict[float, tuple[list[str], float, float]] | None = None,
        wrap_width: float | None = None,
        candidates: Sequence[tuple[float, str, float, float, float]] | None = None,
    ) -> tuple[_Candidate, bool]:
        """带保护垫都放不下：在同一批位置里挑压字最少的，返回 ``(位置, 是否真的压字)``。

        先看真的压不压字（不算保护垫，重叠不到较小框的 ``OVERLAP_SLIGHT`` 不算），再看在不在格里（格内的先
        贴着格放；还压字就出格也不压字，压字看不清，比出格糟），再按基本分。都压字就挑重叠面积最小的（一般是
        最小字号），列复核。不推远、不拉引线。

        以前兜底只试最小字号四个位置、带着保护垫判断，挤的地方只差一点点的也当压字放在第一个位置并列复核：
        图纸复测请复核从个位数涨到 86–220 条，合成密排样图 19 条里实际一条都没压到字。"""
        if bounds is None:
            bounds = self._source_bounds(item)
        if wrap_width is None:
            wrap_width = self._wrap_width(item, bounds[0], bounds[1])
        if wrap_cache is None:
            wrap_cache = {}
        if candidates is None:
            candidates = self._label_candidates(item)
        best: tuple[tuple[int, float, float], _Candidate] | None = None
        for base_score, slot, size, shift, slide in candidates:
            left, right, bottom, top, lines = self._label_geometry(
                item, slot, size, shift, slide, bounds=bounds, wrap_cache=wrap_cache, wrap_width=wrap_width,
            )
            spots = [(left, right, bottom, top)]
            if item.cell is not None:
                spots.insert(0, _clamp_into(item.cell, left, right, bottom, top))
            for rank, spot in enumerate(spots):
                box = self._box(*spot)
                ratio, area = self.index.text_overlap(box)
                clean = ratio <= OVERLAP_SLIGHT
                key = (0 if clean else 1, 0.0 if clean else area, rank * 10.0 + base_score)
                if best is None or key < best[0]:
                    best = (key, _Candidate(slot, math.inf, *spot, tuple(lines), size,
                                            self._attachment(item, slot != "above")))
                if clean:
                    break
            if best is not None and best[0][0] == 0 and best[0][2] <= base_score + 1e-9:
                break
        assert best is not None
        return best[1], best[0][0] == 1

    def _placement(self, item: LayoutItem, kind: str, best: _Candidate, review: str,
                   source_move: SourceMove | None = None) -> Placement:
        column = (best.attachment - 1) % 3
        x = (best.left, (best.left + best.right) / 2, best.right)[column]
        y = best.top if best.attachment <= 3 else best.bottom if best.attachment >= 7 else (best.top + best.bottom) / 2
        anchor = from_local(x, y, self.rotation)
        return Placement(
            key=item.key, kind=kind, slot=best.slot, lines=best.lines, height=best.height,
            width_factor=item.width_factor, box=self._box(best.left, best.right, best.bottom, best.top),
            anchor=anchor, attachment=best.attachment, source_move=source_move, review=review,
        )

    # ── 大段说明 ──
    def _place_note(self, item: LayoutItem) -> Placement:
        """方案第 4④ 节 D：整块对整块，宽度和原文块一样，字高从原文字高缩到 ``notes_min``。
        依次试：原文块右侧并排顶端对齐 → 原文块下方左对齐 → 附近空处（一个块宽、块高以内）→ 图框外右侧（列复核）。
        都在原文所在图框内，不压字。"""
        p = self.params
        h = item.char_height
        left, right, bottom, top = self._source_bounds(item)
        wrap = max(right - left, 15.0 * h)
        sizes = []
        ratio = 1.0
        while ratio >= p.notes_min - 1e-9:
            sizes.append(ratio * h)
            ratio -= 0.1
        layouts = []
        for size in sizes:
            lines, width = wrap_lines(item.translation, wrap, size, item.width_factor, item.font_class)
            layouts.append((size, lines, width, block_height(len(lines), size, p)))

        def fits(x0: float, top_y: float, layout) -> _Candidate | None:
            size, lines, width, total = layout
            box_l, box_r, box_b, box_t = x0, x0 + width, top_y - total, top_y
            if item.frame is not None:
                f_l, f_r, f_b, f_t = item.frame
                if box_l < f_l or box_r > f_r or box_b < f_b or box_t > f_t:
                    return None
            if self._blocked(self._box(box_l, box_r, box_b, box_t), size):
                return None
            return _Candidate("note", 0.0, box_l, box_r, box_b, box_t, tuple(lines), size, 1)

        side_x = right + p.notes_gap_side * h
        below_top = bottom - p.notes_gap_below * h
        for layout in layouts:
            for slot, x0, top_y in (("right", side_x, top), ("below", left, below_top)):
                found = fits(x0, top_y, layout)
                if found is not None:
                    found.slot = slot
                    return self._note_placement(item, found, "")
        # 附近空处：从右侧、下方两个位置往右、往下挪，步长 2 个字高，各方向最远一个块宽 / 块高，近的先试
        # （以前只试右侧往下、下方往右两串：右边紧挨着一段已有的法文说明时（图 A），绕过它的位置试不到）。
        smallest = layouts[-1]
        step = 2.0 * h
        block_w, block_h = right - left, top - bottom
        reach = max(block_w, block_h)
        tries: list[tuple[float, float, float]] = []
        n = int(reach / step + 1e-9)
        for i in range(n + 1):
            for j in range(n + 1):
                if i == j == 0:
                    continue
                dx, dy = i * step, j * step
                if dy <= block_h + 1e-9:
                    tries.append((dx + dy, side_x + dx, top - dy))
                if dx <= block_w + 1e-9:
                    tries.append((dx + dy, left + dx, below_top - dy))
        for _distance, x0, top_y in sorted(tries):
            found = fits(x0, top_y, smallest)
            if found is not None:
                found.slot = "nearby"
                return self._note_placement(item, found, "")
        size, lines, width, total = smallest
        if item.frame is not None and side_x + width > item.frame[1]:
            x0 = item.frame[1] + p.notes_gap_side * h
            candidate = _Candidate("outside", 0.0, x0, x0 + width, top - total, top, tuple(lines), size, 1)
            return self._note_placement(item, candidate, REVIEW_NOTE_OUTSIDE)
        candidate = _Candidate("right", 0.0, side_x, side_x + width, top - total, top, tuple(lines), size, 1)
        return self._note_placement(item, candidate, REVIEW_NOTE_CROWDED)

    def _note_placement(self, item: LayoutItem, candidate: _Candidate, review: str) -> Placement:
        self.stats.labels += 1
        return self._placement(item, "note", candidate, review)

    # ── 引线标注 ──
    def _place_leader(self, item: LayoutItem) -> Placement | None:
        assert item.shoulder is not None
        p = self.params
        h = item.char_height
        s_left, s_right, s_y = item.shoulder
        left, right, _bottom, _top = self._source_bounds(item)
        x0 = min(left, max(s_left, left - h))
        wrap = max(s_right - x0, right - left)
        size = p.size_ratio * h
        while size >= p.size_min * h - 1e-9:
            lines, width = wrap_lines(item.translation, wrap, size, item.width_factor, item.font_class)
            total = block_height(len(lines), size, p)
            for shift in (0.0, 0.5 * h, 1.0 * h):
                upper = s_y - p.leader_gap * h - shift
                box = self._box(x0, x0 + width, upper - total, upper)
                if not self._blocked(box, size):
                    self.stats.leaders += 1
                    candidate = _Candidate("leader", 0.0, x0, x0 + width, upper - total, upper,
                                           tuple(lines), size, 1)
                    return self._placement(item, "leader", candidate, "")
            size -= 0.1 * h
        return None

    # ── 格内上下排 ──
    def _place_in_cell(self, item: LayoutItem) -> Placement | None:
        assert item.cell is not None
        p = self.params
        cell = item.cell
        h = item.char_height
        pad = p.cell_padding * h
        inner_w = cell.width - 2 * pad
        inner_h = cell.height - 2 * pad
        if inner_w <= 0 or inner_h <= 0:
            return None
        left, right, bottom, top = self._source_bounds(item)
        centred = abs((left + right) / 2 - cell.x_mid) <= 0.15 * cell.width
        source_first = p.side != "above"
        scale = 1.0
        while True:
            s_h = max(p.source_min, scale) * h
            t_h = max(p.size_min, p.size_ratio * scale) * h
            s_w = item.source_width * (s_h / h)
            lines, t_w = wrap_lines(item.translation, inner_w, t_h, item.width_factor, item.font_class)
            gap = 0.3 * t_h
            total = s_h + gap + block_height(len(lines), t_h, p)
            if s_w <= inner_w + 1e-9 and t_w <= inner_w + 1e-9 and total <= inner_h + 1e-9:
                break
            if s_h <= p.source_min * h + 1e-9 and t_h <= p.size_min * h + 1e-9:
                return None
            scale -= 0.05
        top_y = cell.y_mid + total / 2
        if source_first:
            s_top, t_top = top_y, top_y - s_h - gap
        else:
            t_top = top_y
            s_top = top_y - block_height(len(lines), t_h, p) - gap
        t_bottom = t_top - block_height(len(lines), t_h, p)
        if centred:
            mid = cell.x_mid
            t_left, t_right = mid - t_w / 2, mid + t_w / 2
            s_x, s_halign, column = mid, 1, 2
        else:
            start = max(cell.x_min + pad, min(left, cell.x_max - pad - max(s_w, t_w)))
            t_left, t_right = start, start + t_w
            s_x, s_halign, column = start, 0, 1
        sx, sy = from_local(s_x, s_top - s_h / 2, self.rotation)
        move = SourceMove(sx, sy, s_h, s_halign, 2)
        self.stats.cells += 1
        candidate = _Candidate("cell", 0.0, t_left, t_right, t_bottom, t_top, tuple(lines), t_h, column)
        return self._placement(item, "cell", candidate, "", source_move=move)


def _clamp_into(cell: ClosedCellBounds, left: float, right: float, bottom: float, top: float):
    width, height = right - left, top - bottom
    left = min(max(left, cell.x_min), cell.x_max - width)
    bottom = min(max(bottom, cell.y_min), cell.y_max - height)
    return left, left + width, bottom, bottom + height


def find_shoulder(
    left: float, right: float, bottom: float, height: float, segments: Sequence[tuple[float, float, float, float]],
) -> tuple[float, float, float] | None:
    """原文下面紧贴的一条横线（文字局部坐标的线段 ``(x1, y1, x2, y2)``）：引线标注的肩线。"""
    width = max(right - left, 1e-9)
    best: tuple[float, float, float] | None = None
    for x1, y1, x2, y2 in segments:
        if abs(y1 - y2) > 0.05 * height:
            continue
        y = (y1 + y2) / 2
        if not bottom - 0.6 * height <= y <= bottom + 0.15 * height:
            continue
        s_left, s_right = min(x1, x2), max(x1, x2)
        overlap = min(right, s_right) - max(left, s_left)
        if overlap < 0.6 * width or s_right - s_left > 4.0 * width + 10 * height:
            continue
        if best is None or abs(bottom - y) < abs(bottom - best[2]):
            best = (s_left, s_right, y)
    return best



# ── 并排译文表（方案第 4④ 节 B0、第 11 节第 8 项） ─────────────────────────────


@dataclass(frozen=True)
class TableText:
    """表里的一段字：``cell`` 是它所在格在 ``cells`` 里的下标；``text`` 是译文（没翻的照抄原文）。"""

    key: str
    cell: int
    text: str
    char_height: float
    width_factor: float
    font_class: str
    halign: int = 1
    #: 原文中线的高度：一格里有几段字时按它从上到下排。
    source_y: float = 0.0
    #: 原文中线的横坐标：同格内同行左右并排的多段字按它保持水平排布（不强行竖叠）。
    source_x: float | None = None


@dataclass(frozen=True)
class SideTableText:
    key: str
    lines: tuple[str, ...]
    height: float
    anchor: tuple[float, float]
    attachment: int


@dataclass(frozen=True)
class SideTable:
    side: str
    dx: float
    box: OrientedBox
    lines: tuple[Segment2D, ...]
    texts: tuple[SideTableText, ...]


def side_table_candidate_boxes(
    cells: Sequence[ClosedCellBounds],
    char_height: float,
    *,
    sides: Sequence[str] = ("right", "left"),
    params: LayoutParams = LayoutParams(),
) -> list[tuple[float, float, float, float]]:
    """并排译文表在各候补侧的避线检查框 ``(left, bottom, right, top)``（含 ``0.3 * h`` 留边）。"""
    if not cells:
        return []
    left = min(c.x_min for c in cells)
    right = max(c.x_max for c in cells)
    bottom = min(c.y_min for c in cells)
    top = max(c.y_max for c in cells)
    gap = params.table_gap * char_height
    pad = 0.3 * char_height + 1e-6 * max(right - left, top - bottom, char_height, 1.0)
    boxes: list[tuple[float, float, float, float]] = []
    for side in sides:
        dx = (right + gap - left) if side == "right" else (left - gap - right)
        boxes.append((left + dx - pad, bottom - pad, right + dx + pad, top + pad))
    return boxes


def plan_side_table(
    cells: Sequence[ClosedCellBounds],
    texts: Sequence[TableText],
    *,
    text_boxes: Sequence[OrientedBox],
    segments: Sequence[Segment2D],
    frame: tuple[float, float, float, float] | None,
    sides: Sequence[str] = ("right", "left"),
    params: LayoutParams = LayoutParams(),
    text_index: SpatialGridIndex | None = None,
    segment_query: Callable[[tuple[float, float, float, float]], Sequence[Segment2D]] | None = None,
) -> SideTable | None:
    """旁边有同样大的空白，就在那里画一张同样格子的译文表（原图设计院的做法）。

    整张表平移到原表右边或左边，隔 ``table_gap`` 个字高；新表要在图框内，不压字、不碰别的线。
    格里的字和原文同字高，放不下按格宽换行，再不行一起缩，同一列同一档，最小到 ``table_min``；
    还放不下就不画并排表（返回 ``None``），退回格内上下排。只用于不斜的表。
    """
    if not cells or not texts:
        return None
    left = min(c.x_min for c in cells)
    right = max(c.x_max for c in cells)
    bottom = min(c.y_min for c in cells)
    top = max(c.y_max for c in cells)
    h = sorted(t.char_height for t in texts)[len(texts) // 2]
    gap = params.table_gap * h
    width = right - left
    pad = params.cell_padding

    # 一格里有几段字（图签「项目负责人 / P. MANAGER」）：从上到下叠着排，不画在同一点上。
    by_cell: dict[int, list[TableText]] = {}
    for text in texts:
        by_cell.setdefault(text.cell, []).append(text)
    for members in by_cell.values():
        members.sort(key=lambda t: -t.source_y)

    # 同一列（格左边对齐）统一一档字号。
    columns: dict[float, list[int]] = {}
    for index in by_cell:
        columns.setdefault(round(cells[index].x_min / max(h * 0.05, 1e-6)), []).append(index)
    ratios: dict[str, float] = {}
    for column_cells in columns.values():
        members = [t for index in column_cells for t in by_cell[index]]
        ratio = 1.0
        while True:
            if all(_fits_cell_stack(cells[index], by_cell[index], ratio, pad, params) for index in column_cells):
                break
            ratio = round(ratio - 0.1, 6)
            if ratio < params.table_min - 1e-9:
                return None
        for t in members:
            ratios[t.key] = ratio

    index = text_index if text_index is not None else SpatialGridIndex(max(h * 4.0, 1e-3), (), (), text_boxes)
    for side in sides:
        dx = (right + gap - left) if side == "right" else (left - gap - right)
        n_l, n_r = left + dx, right + dx
        if frame is not None and (n_l < frame[0] or n_r > frame[1] or bottom < frame[2] or top > frame[3]):
            continue
        box = OrientedBox((n_l + n_r) / 2, (bottom + top) / 2, width, top - bottom, 0.0)
        if index.hits_hard_obstacle(box, 0.5 * h, ()):
            continue
        roomy = box.expanded(0.3 * h)
        r_l, r_b, r_r, r_t = roomy.aabb()
        candidate_segments = segment_query((r_l, r_b, r_r, r_t)) if segment_query is not None else segments
        if any(
            not (max(x1, x2) < r_l or min(x1, x2) > r_r or max(y1, y2) < r_b or min(y1, y2) > r_t)
            and roomy.intersects_segment(x1, y1, x2, y2)
            for x1, y1, x2, y2 in candidate_segments
        ):
            continue
        placed = []
        for cell_no, members in by_cell.items():
            cell = cells[cell_no]
            visual_rows = _group_cell_rows(members)
            row_blocks: list[tuple[list[tuple[TableText, float, list[str], float, tuple[float, float] | None]], float, float]] = []
            for row in visual_rows:
                row_size = max(ratios[t.key] * t.char_height for t in row)
                if len(row) == 1:
                    t = row[0]
                    size = ratios[t.key] * t.char_height
                    lines, widest = wrap_lines(t.text, _inner_width(cell, t, pad), size, t.width_factor, t.font_class)
                    bh = block_height(len(lines), size, params)
                    row_blocks.append(([(t, size, lines, widest, None)], row_size, bh))
                else:
                    slots = _row_horizontal_slots(cell, row, ratios, pad)
                    entries: list[tuple[TableText, float, list[str], float, tuple[float, float] | None]] = []
                    row_bh = 0.0
                    for t, slot in zip(row, slots, strict=True):
                        size = ratios[t.key] * t.char_height
                        slot_w = max(slot[1] - slot[0], 0.0)
                        lines, widest = wrap_lines(t.text, slot_w, size, t.width_factor, t.font_class)
                        row_bh = max(row_bh, block_height(len(lines), size, params))
                        entries.append((t, size, lines, widest, slot))
                    row_blocks.append((entries, row_size, row_bh))
            gaps = sum(0.3 * row_size for _entries, row_size, _bh in row_blocks[1:])
            y_top = cell.y_mid + (sum(bh for *_rest, bh in row_blocks) + gaps) / 2
            for n, (entries, row_size, bh) in enumerate(row_blocks):
                if n:
                    y_top -= 0.3 * row_size
                row_y = y_top - bh / 2
                for t, size, lines, widest, slot in entries:
                    if slot is None:
                        placed.append(_side_text(t, cell, dx, pad, size, lines, row_y))
                    else:
                        placed.append(_side_row_text(t, slot, dx, size, lines, widest, row_y))
                y_top -= bh
        return SideTable(side, dx, box, tuple(_grid_lines(cells, dx)), tuple(placed))
    return None


def _group_cell_rows(members: Sequence[TableText]) -> list[list[TableText]]:
    """把同一格里的几段字按视觉行分组：``source_y`` 近乎相同且横坐标不同者归为同行，其余竖排。"""
    if len(members) <= 1:
        return [list(members)]
    ordered = sorted(members, key=lambda t: (-t.source_y, t.source_x if t.source_x is not None else 0.0))
    rows: list[list[TableText]] = [[ordered[0]]]
    for t in ordered[1:]:
        row = rows[-1]
        anchor = row[0]
        min_h = min(t.char_height, anchor.char_height)
        if (
            t.source_x is not None
            and anchor.source_x is not None
            and abs(t.source_y - anchor.source_y) <= 0.5 * min_h
            and all(
                abs(t.source_x - (prev.source_x if prev.source_x is not None else 0.0))
                > 1e-3 * min(t.char_height, prev.char_height)
                for prev in row
            )
        ):
            row.append(t)
        else:
            rows.append([t])
    for row in rows:
        if len(row) > 1:
            row.sort(key=lambda t: t.source_x if t.source_x is not None else 0.0)
    return rows


def _row_horizontal_slots(
    cell: ClosedCellBounds,
    row: Sequence[TableText],
    ratios: float | dict[str, float],
    pad: float,
) -> list[tuple[float, float]]:
    """同行左右并排的多段字在格内各自可用的水平区间 ``(slot_left, slot_right)``。"""
    row_h = max(t.char_height for t in row)
    margin = (pad + 0.1) * row_h
    inner_l = cell.x_min + margin
    inner_r = cell.x_max - margin
    xs = [t.source_x if t.source_x is not None else cell.x_mid for t in row]
    mids = [0.5 * (xs[i] + xs[i + 1]) for i in range(len(row) - 1)]
    slots: list[tuple[float, float]] = []
    for i, t in enumerate(row):
        ratio = ratios[t.key] if isinstance(ratios, dict) else ratios
        half_gap = 0.075 * ratio * t.char_height
        slot_l = inner_l if i == 0 else max(inner_l, mids[i - 1] + half_gap)
        slot_r = inner_r if i == len(row) - 1 else min(inner_r, mids[i] - half_gap)
        slots.append((slot_l, slot_r))
    return slots


def _side_row_text(
    t: TableText,
    slot: tuple[float, float],
    dx: float,
    size: float,
    lines: list[str],
    widest: float,
    y: float,
) -> SideTableText:
    """同行左右并排项的落点：尽量保持原横坐标平移 ``dx``，并夹紧在各自水平槽内不越界。"""
    slot_l, slot_r = slot
    orig_x = t.source_x if t.source_x is not None else (slot_l + slot_r) * 0.5
    lo = slot_l + widest * 0.5
    hi = slot_r - widest * 0.5
    x = (slot_l + slot_r) * 0.5 if lo > hi else max(lo, min(orig_x, hi))
    return SideTableText(t.key, tuple(lines), size, (x + dx, y), 5)


def _side_text(
    t: TableText, cell: ClosedCellBounds, dx: float, pad: float, size: float, lines: list[str], y: float,
) -> SideTableText:
    """并排表里一段字的落点：按原文左、中、右对齐，竖向中线在 ``y``。"""
    if t.halign == 0:
        anchor, attachment = (cell.x_min + dx + pad * t.char_height + 0.1 * t.char_height, y), 4
    elif t.halign == 2:
        anchor, attachment = (cell.x_max + dx - pad * t.char_height - 0.1 * t.char_height, y), 6
    else:
        anchor, attachment = (cell.x_mid + dx, y), 5
    return SideTableText(t.key, tuple(lines), size, anchor, attachment)


def _inner_width(cell: ClosedCellBounds, text: TableText, pad: float) -> float:
    return max(cell.width - 2.0 * (pad + 0.1) * text.char_height, 0.0)


def _fits_cell_stack(
    cell: ClosedCellBounds, members: Sequence[TableText], ratio: float, pad: float, params: LayoutParams,
) -> bool:
    """一格里的几段字按视觉行排布（行间 0.3 个字高；同行左右并排各占水平槽）放得下。"""
    if len(members) == 1:
        return _fits_cell(cell, members[0], ratio, pad, params)
    visual_rows = _group_cell_rows(members)
    total = 0.0
    for n, row in enumerate(visual_rows):
        row_size = max(ratio * t.char_height for t in row)
        if len(row) == 1:
            t = row[0]
            size = ratio * t.char_height
            inner = _inner_width(cell, t, pad)
            lines, widest = wrap_lines(t.text, inner, size, t.width_factor, t.font_class)
            if widest > inner + 1e-6:
                return False
            row_bh = block_height(len(lines), size, params)
        else:
            slots = _row_horizontal_slots(cell, row, ratio, pad)
            row_bh = 0.0
            for t, (slot_l, slot_r) in zip(row, slots, strict=True):
                slot_w = slot_r - slot_l
                if slot_w <= 1e-6:
                    return False
                size = ratio * t.char_height
                lines, widest = wrap_lines(t.text, slot_w, size, t.width_factor, t.font_class)
                if widest > slot_w + 1e-6:
                    return False
                row_bh = max(row_bh, block_height(len(lines), size, params))
        total += row_bh + (0.3 * row_size if n else 0.0)
    return total <= cell.height - 2.0 * pad * max(t.char_height for t in members) + 1e-6


def _fits_cell(cell: ClosedCellBounds, text: TableText, ratio: float, pad: float, params: LayoutParams) -> bool:
    size = ratio * text.char_height
    inner = _inner_width(cell, text, pad)
    lines, widest = wrap_lines(text.text, inner, size, text.width_factor, text.font_class)
    return widest <= inner + 1e-6 and block_height(len(lines), size, params) <= cell.height - 2.0 * pad * text.char_height + 1e-6


def _grid_lines(cells: Sequence[ClosedCellBounds], dx: float) -> list[Segment2D]:
    """各格四边去重、同一直线上相接的并成一段，平移 ``dx``。"""
    tol = 1e-6 * max(max(c.x_max for c in cells) - min(c.x_min for c in cells), 1.0)
    horizontal: dict[float, list[tuple[float, float]]] = {}
    vertical: dict[float, list[tuple[float, float]]] = {}
    for c in cells:
        for y in (c.y_min, c.y_max):
            horizontal.setdefault(round(y / tol) * tol, []).append((c.x_min, c.x_max))
        for x in (c.x_min, c.x_max):
            vertical.setdefault(round(x / tol) * tol, []).append((c.y_min, c.y_max))
    out: list[Segment2D] = []
    for y, spans in sorted(horizontal.items()):
        for a, b in _merge_spans(spans, tol):
            out.append((a + dx, y, b + dx, y))
    for x, spans in sorted(vertical.items()):
        for a, b in _merge_spans(spans, tol):
            out.append((x + dx, a, x + dx, b))
    return out


def _merge_spans(spans: Sequence[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    merged: list[list[float]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1] + tol:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


# ── 表格格内优先（原文同比缩小，maple 2026-12-14「这种有原始表格的，优先走放在表格里面的，可以缩小原表格的字」）──


@dataclass(frozen=True)
class CellText:
    """格里的一段原文（不斜的单行文字）：``box`` 是原文外框（世界坐标），``translation`` 空表示这段不翻。"""

    key: str
    box: OrientedBox
    char_height: float
    width: float
    translation: str = ""
    width_factor: float = 0.9
    font_class: str = "shx"


@dataclass(frozen=True)
class CellStack:
    """一格的排法：格里每段原文的新位置（没挪的不列），每条译文的位置；``scale`` 是原文缩到的比例。"""

    moves: tuple[tuple[str, SourceMove], ...]
    texts: tuple[SideTableText, ...]
    boxes: tuple[OrientedBox, ...]
    scale: float


def plan_cell_stack(
    cell: ClosedCellBounds, members: Sequence[CellText], *, params: LayoutParams = LayoutParams(),
) -> CellStack | None:
    """译文排进原文所在的那一格，格里别的字一起让位（只用于不斜的格）。

    先不动原文：每条译文放进它原文下方（「译文在上」时上方）到下一段字之间的空里，放得下就只加译文；
    放不下就把格里所有原文同一比例缩小（最小 ``source_min``），和译文一起从原来的顶边往下重排；
    原文本来居中的还居中，靠左的还靠左。同一行并排几段字的格、缩到下限还放不下的格返回 ``None``，
    交给并排译文表或格外标签。
    """
    if not members or not any(m.translation.strip() for m in members):
        return None
    p = params
    hmin = min(m.char_height for m in members)
    pad = p.cell_padding * hmin
    inner_left, inner_right = cell.x_min + pad, cell.x_max - pad
    inner_bottom, inner_top = cell.y_min + pad, cell.y_max - pad
    inner_w, inner_h = inner_right - inner_left, inner_top - inner_bottom
    if inner_w <= 0 or inner_h <= 0:
        return None
    order = sorted(members, key=lambda m: (-m.box.cy, m.box.cx))
    for upper, lower in zip(order, order[1:]):
        # 同一行左右并排的几段字（「设计 张三」）上下重排会改了原表的样子：不排。
        overlap = min(upper.box.cy + upper.box.height / 2, lower.box.cy + lower.box.height / 2) - max(
            upper.box.cy - upper.box.height / 2, lower.box.cy - lower.box.height / 2)
        if overlap > 0.3 * min(upper.box.height, lower.box.height):
            return None
    above = p.side == "above"

    def wrap_width(m: CellText, size: float, wide: bool) -> float:
        # 先按原文宽的 ``wrap_ratio`` 倍折行（原图样板法文约 2 倍宽）；这样排不下、要缩字时再放宽到格宽。
        return inner_w if wide else min(inner_w, max(p.wrap_ratio * m.width, 6.0 * size))

    def centred(m: CellText) -> bool:
        return abs(m.box.cx - cell.x_mid) <= 0.15 * cell.width

    def x_of(m: CellText, width: float) -> tuple[float, int]:
        if centred(m):
            return cell.x_mid, 1
        left = m.box.cx - m.box.width / 2
        return max(inner_left, min(left, inner_right - width)), 0

    def text_of(m: CellText, lines: Sequence[str], size: float, width: float, top: float) -> tuple[SideTableText, OrientedBox]:
        x, halign = x_of(m, width)
        bottom = top - block_height(len(lines), size, p)
        left = x - width / 2 if halign == 1 else x
        box = OrientedBox(left + width / 2, (top + bottom) / 2, width, top - bottom, 0.0)
        return SideTableText(m.key, tuple(lines), size, (x, top), 2 if halign == 1 else 1), box

    # 1. 原文不动，译文放进原文下方（上方）的空里（格里只有一段字的，原文和译文一起在格里居中，跳过这步）。
    def in_gaps(wide: bool) -> CellStack | None:
        texts: list[SideTableText] = []
        boxes: list[OrientedBox] = []
        for n, m in enumerate(order):
            if not m.translation.strip():
                continue
            size = p.size_ratio * m.char_height
            lines, width = wrap_lines(m.translation, wrap_width(m, size, wide), size, m.width_factor, m.font_class)
            x, halign = x_of(m, width)
            left = x - width / 2 if halign == 1 else x
            if width > inner_w + 1e-9 or left < inner_left - 1e-9 or left + width > inner_right + 1e-9:
                return None
            need = 0.3 * size + block_height(len(lines), size, p)
            m_top, m_bottom = m.box.cy + m.box.height / 2, m.box.cy - m.box.height / 2
            if above:
                limit = order[n - 1].box.cy - order[n - 1].box.height / 2 if n else inner_top
                if limit - m_top < need - 1e-9:
                    return None
                top = m_top + need
            else:
                limit = order[n + 1].box.cy + order[n + 1].box.height / 2 if n + 1 < len(order) else inner_bottom
                if m_bottom - limit < need - 1e-9:
                    return None
                top = m_bottom - 0.3 * size
            placed, box = text_of(m, lines, size, width, top)
            texts.append(placed)
            boxes.append(box)
        return CellStack((), tuple(texts), tuple(boxes), 1.0)

    if len(order) > 1:
        for wide in (False, True):
            found = in_gaps(wide)
            if found is not None:
                return found

    # 2. 原文同比缩小，和译文一起重排。
    def restack(scale: float, wide: bool) -> tuple[list[tuple[CellText, str, tuple[str, ...], float, float]], list[float], list[float]] | None:
        rows: list[tuple[CellText, str, tuple[str, ...], float, float]] = []  # (原文, 原文/译文, 各行, 字高, 宽)
        for m in order:
            s_h = scale * m.char_height
            s_w = m.width * scale
            if s_w > inner_w + 1e-9:
                return None
            source_row = (m, "source", ("",), s_h, s_w)
            if m.translation.strip():
                t_h = max(p.size_min, p.size_ratio * scale) * m.char_height
                lines, t_w = wrap_lines(m.translation, wrap_width(m, t_h, wide), t_h, m.width_factor, m.font_class)
                if t_w > inner_w + 1e-9:
                    return None
                pair = [source_row, (m, "translation", tuple(lines), t_h, t_w)]
                rows.extend(reversed(pair) if above else pair)
            else:
                rows.append(source_row)
        heights = [block_height(len(lines), size, p) for _m, _kind, lines, size, _w in rows]
        gaps = [0.3 * min(rows[i][3], rows[i + 1][3]) for i in range(len(rows) - 1)]
        if sum(heights) + sum(gaps) > inner_h + 1e-9:
            return None
        return rows, heights, gaps

    scale = 1.0
    stacked = None
    while scale >= p.source_min - 1e-9 and stacked is None:
        stacked = restack(scale, False) or restack(scale, True)
        if stacked is None:
            scale = round(scale - 0.05, 6)
    if stacked is None:
        return None
    rows, heights, gaps = stacked
    total = sum(heights) + sum(gaps)
    # 顶边不动：从格里第一段字原来的顶上往下排（图签的字多半靠上），排到格底不够再整体往上提。
    first = order[0]
    top = min(inner_top, first.box.cy + first.box.height / 2) if len(order) > 1 else cell.y_mid + total / 2
    if top - total < inner_bottom:
        top = inner_bottom + total
    moves: list[tuple[str, SourceMove]] = []
    texts, boxes = [], []
    for i, (m, kind, lines, size, width) in enumerate(rows):
        if kind == "source":
            x, halign = x_of(m, width)
            moves.append((m.key, SourceMove(x, top - size / 2, size, halign, 2)))
            left = x - width / 2 if halign == 1 else x
            boxes.append(OrientedBox(left + width / 2, top - size / 2, width, size, 0.0))
        else:
            placed, box = text_of(m, lines, size, width, top)
            texts.append(placed)
            boxes.append(box)
        top -= heights[i] + (gaps[i] if i < len(gaps) else 0.0)
    return CellStack(tuple(moves), tuple(texts), tuple(boxes), scale)
