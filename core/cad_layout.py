"""Keep translated single-line CAD text from running into the text next to it.

图纸里常见「标签 + 数值」两段文字紧挨着摆：「设备基坑：」后面紧跟一段单独的
「2830X1700mm」，「坑底标高」后面紧跟「-0.090」。中文四五个字的位置，换成
英文要十几二十个字母；单行文字（TEXT/ATTRIB）只会从插入点往一个方向伸长，
伸出去就压在后面那段数值上，两段叠成一团看不清。

这里在写回译文之后看一遍：译文估算的宽度会碰到同一行上相邻的文字时，按能用
的空间把这段译文的字宽比例（必要时连同字高）缩小，让它停在相邻文字前面。
没有碰到别的文字的译文一律不动。

没有字体文件可量，宽度按字体类型粗估（SHX 单线字体与 TrueType 各一套系数，
系数取自真实图纸的实测）。估算宁可偏宽：多缩一点只是字窄一些，少缩了就还是叠在
一起。

格线也是边界：「说明」一类贴着图框右边摆的文字旁边往往没有别的文字，表格、图签的
格子和房间的墙是用线画的，译文照样会伸出去。原文四周都有实线围着（图框内框、表格
格子、图签、房间，含插入的图块里画的）时，译文同样不越过这些线；双语时新增的译文行
也留在原文的格子里。

缩多少由用户设置决定（见 :class:`FitSettings`）：放不下时先缩到「默认比例」，同一张
图里缩过的字大小一致；还放不下就每次再缩 0.1，直到放下或到「最小比例」。到了最小
比例仍放不下的停在最小比例，并记进报告请人复核。
"""
from __future__ import annotations

import bisect
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.cad_geometry import (
    DESCENDER,
    MTEXT_LINE_SPACING,
    MTEXT_WIDTH_CODE_RE,
    PAD_EM,
    SINGLE_LINE_TYPES,
    WRAP_SLACK,
    CellIndex,
    RoomFinder,
    Segment,
    Segments as Segments,
    TextBox,
    TextEntity,
    allowed_width,
    collect_entities,
    entity_ranges,
    estimate_text_width,
    format_number,
    geometry as geometry,
    has_descender,
    horizontal_span,
    line_segments,
    local_anchor,
    mtext_extent,
    mtext_narrowing as mtext_narrowing,
    mtext_paragraphs,
    mtext_raw,
    parse_float,
    parse_int,
    pick_scale,
    read_style_fonts,
    scale_parts,
    scale_splits,
    table_block_names,
    text_box,
    vertical_span,
    write_mtext_size,
    write_size,
)
from core.cad_source_shrink import choose_source_scales

# 默认比例之后每档再缩多少。
_SCALE_STEP = 0.1
# 设置的取值范围（界面同样限制，这里兜底旧数据和手改的 settings.json）。
DEFAULT_SCALE_RANGE = (0.5, 1.0)
MIN_SCALE_RANGE = (0.3, 1.0)

def is_chinese_target(target_lang: str) -> bool:
    """目标语言是不是中文（简体、繁体都算）。"""
    return str(target_lang or "").strip().lower().startswith(("zh", "cn"))


@dataclass(frozen=True)
class FitSettings:
    """放不下时缩到多少：先到 ``default_scale``，再按 0.1 一档降到 ``min_scale``。"""

    default_scale: float = 0.7
    min_scale: float = 0.4

    def normalized(self) -> "FitSettings":
        default = min(max(parse_float(self.default_scale, 0.7), DEFAULT_SCALE_RANGE[0]), DEFAULT_SCALE_RANGE[1])
        minimum = min(max(parse_float(self.min_scale, 0.4), MIN_SCALE_RANGE[0]), default)
        return FitSettings(round(default, 2), round(minimum, 2))

    def tiers(self) -> list[float]:
        """从大到小的各档整体缩放比例，第一档是默认比例，最后一档是最小比例。"""
        settings = self.normalized()
        tiers = [settings.default_scale]
        current = settings.default_scale
        while current - _SCALE_STEP > settings.min_scale + 1e-9:
            current = round(current - _SCALE_STEP, 2)
            tiers.append(current)
        if tiers[-1] > settings.min_scale + 1e-9:
            tiers.append(settings.min_scale)
        return tiers


# 两套默认比例，按目标语言自动套用（2026-10-13 用 4 张真实图纸实测，见 PR 说明）：
# * 中文译成外文：译文普遍是原文的三四倍宽，同一张图里要缩的字成百上千，先统一缩到 0.7，
#   同一张图里缩过的字大小一致；再往下最多到 0.4；降到 0.3 也只多放下约一成，字却小得难认。
# * 外文译成中文：只有百分之几的译文比原文宽，多是「C → 丙」「N° → 序号」这类只长两三成的，
#   刚好放下要 0.8 上下。初始比例取 1.0：不预先统一缩小，放不下时从原字号起每次缩 0.1，
#   缩到刚好放下为止，整张图的观感和原图一致。最小比例同样 0.4：
#   双语时新增的中文行要挤进原文和下一行之间，提高到 0.5，放不下的行会从约四成升到六成多。
DEFAULT_FIT_SETTINGS = FitSettings(0.7, 0.4)
DEFAULT_FIT_SETTINGS_ZH = FitSettings(1.0, 0.4)


def default_fit_settings(target_lang: str) -> FitSettings:
    """目标语言对应的那套默认比例。"""
    return DEFAULT_FIT_SETTINGS_ZH if is_chinese_target(target_lang) else DEFAULT_FIT_SETTINGS



def fit_translated_texts(
    records: list[Any],
    originals: Mapping[int, str],
    plain_text: Callable[[str], str],
    settings: FitSettings | None = None,
    unresolved: list[dict[str, str]] | None = None,
    new_handle: Callable[[], str | None] | None = None,
    wrapped: list[dict[str, str]] | None = None,
) -> int:
    """Shrink translated TEXT/ATTRIB entities that would overlap a neighbour or leave their frame.

    ``originals`` maps the ordinal of each translated entity (its position
    among ``0`` records, stable across MTEXT write-back) to its source text.
    Edits ``records`` in place and returns how many entities were shrunk.
    The frame is the cell of solid lines around the source text (see
    :meth:`_CellIndex.cell`). Entities that still overlap at the minimum scale are appended to
    ``unresolved`` as ``{"source", "translation"}``.

    With ``new_handle`` (hands out entity handles), a TEXT inside a cell that does not fit even at
    the minimum scale is split at a space into two lines stacked in its place when they fit there
    (see :func:`_wrap_plan`); the second line is a new TEXT right after the first. Each split is
    appended to ``wrapped`` and is not counted in the return value.
    """
    if not originals:
        return 0
    settings = (settings or FitSettings()).normalized()
    entities = collect_entities(records, plain_text)
    finder = RoomFinder(records, entities, originals, plain_text)
    edits: list[tuple[TextEntity, float, float]] = []
    splits: list[_WrapPlan] = []
    for number, entity in enumerate(entities):
        finder.release(number)
        original = originals.get(entity.entity_no)
        if original is None or entity.entity_type not in SINGLE_LINE_TYPES or entity.halign not in {0, 1, 2, 4}:
            # 72=3（对齐）/5（布满）由 CAD 自己挤进两点之间，不会伸出去。
            continue
        height, width_factor = entity.height, entity.width_factor
        new_width = estimate_text_width(entity.text, height, width_factor, entity.font_class)
        old_width = estimate_text_width(plain_text(original), height, width_factor, entity.font_class)
        if new_width <= old_width:
            continue
        x, y = local_anchor(entity)
        bottom, top = vertical_span(entity.valign, y, height)
        new_span = horizontal_span(entity.halign, x, new_width)
        old_span = horizontal_span(entity.halign, x, old_width)
        limits = finder.limits(entity, x, bottom, top, old_span, new_span,
                               shoulder=entity.entity_type in {"ATTRIB", "TEXT"})
        cell = limits.cell
        allowed = allowed_width(entity.halign, x, limits)
        if not math.isfinite(allowed):
            continue
        # 估算的原文已经比可用空间宽：说明这套字体比系数窄，译文估算同比例收一收。
        calibration = max(0.5, min(1.0, allowed / old_width)) if old_width > 0 else 1.0
        needed = new_width * calibration
        room = allowed - PAD_EM * height * width_factor
        if needed <= room:
            continue
        scale, fits = pick_scale(max(room, 0.0) / needed, settings)
        # 引线上的长说明不折行，只缩到最小比例（仍放不下列入复核）：引线块多是动态块，AutoCAD 按块里
        # 的参数摆属性，折出来的第二行和属性对不齐、还会压到别的标注（反馈 #23，maple 2026-10-31
        # 在 AutoCAD 里看过两版后定的退路）。
        if not fits and new_handle is not None and entity.entity_type == "TEXT" and cell is not None:
            # 格子里最小比例一行仍放不下（窄房间的长房间名、图签格子里的长工程名）：在空格处分成两行，
            # 两行叠在原来那一行的位置上，上下不碰别的文字和格线时就这么放。不在格子里的（「标签：
            # 数值」这类挨着摆的）不折，照旧列入复核。
            plan = _wrap_plan(entity, records,
                              limits.nearby + _vertical_neighbours(finder.indexes[limits.group], entity, bottom, top),
                              cell, room, calibration, settings)
            if plan is not None:
                splits.append(plan)
                if wrapped is not None:
                    wrapped.append({"source": plain_text(original), "translation": entity.text, "entity": entity.entity_no})
                continue
        if not fits and unresolved is not None and not any(item.get("entity") == entity.entity_no for item in unresolved):
            unresolved.append({"source": plain_text(original), "translation": entity.text, "entity": entity.entity_no})
        height_scale, width_scale = scale_parts(scale)
        edits.append((entity, height * height_scale, width_factor * width_scale))

    # 从后往前改：改字高、插入第二行都会让后面的记录后移。
    changes = [(entity.start, entity, height, width, None) for entity, height, width in edits]
    changes += [(plan.entity.start, plan.entity, plan.height, plan.width_factor, plan) for plan in splits]
    for _start, entity, new_height, new_width_factor, plan in sorted(changes, key=lambda item: item[0], reverse=True):
        write_size(records, entity.start, entity.end, new_height, new_width_factor)
        if plan is not None:
            _apply_wrap(records, plan, new_handle)
    return len(edits)


# 折成两行时，两行之间的空（按新字高计）。
_WRAP_GAP = 0.5


@dataclass(frozen=True)
class _WrapPlan:
    entity: TextEntity
    first: str  # 第一行、第二行在 DXF 里的原始写法（转义照旧）
    second: str
    height: float
    width_factor: float
    first_shift: float  # 两行各自沿文字的上下方向挪多少
    second_shift: float


def _vertical_neighbours(index: tuple[list[float], list[TextBox], float], entity: TextEntity,
                         bottom: float, top: float) -> list[TextBox]:
    """上下各一行高范围内的文字：折成两行后会占到原来那一行的上下方。"""
    bottoms, boxes, tallest = index
    height = top - bottom
    lo = bisect.bisect_left(bottoms, bottom - height - tallest)
    hi = bisect.bisect_right(bottoms, top + height)
    return [box for box in boxes[lo:hi] if box.entity_no != entity.entity_no]


def _text_record(records: Sequence[Any], start: int, end: int) -> int | None:
    for index in range(start + 1, end):
        if records[index].code == 101:
            break
        if records[index].code == 1:
            return index
    return None


def _wrap_plan(
    entity: TextEntity,
    records: Sequence[Any],
    neighbours: Sequence[TextBox],
    cell: TextBox,
    room: float,
    calibration: float,
    settings: FitSettings,
) -> _WrapPlan | None:
    """一行放不下的译文在哪个空格处分成两行、缩到多大：两行都要放进 ``room`` 宽，
    叠起来的高度不碰原来上下方的文字和格线。放不下就是 None（照旧列入复核）。"""
    split = _split_words(entity, records)
    if split is None:
        return None
    raw, raw_spaces, words = split
    height, width_factor = entity.height, entity.width_factor
    best: tuple[float, int] | None = None
    for cut in range(1, len(words)):
        first, second = " ".join(words[:cut]).strip(), " ".join(words[cut:]).strip()
        if not first or not second:
            continue
        widest = max(estimate_text_width(part, height, width_factor, entity.font_class) for part in (first, second))
        if best is None or widest < best[0]:
            best = (widest, cut)
    if best is None:
        return None
    widest, cut = best
    x, y = local_anchor(entity)
    bottom, top = vertical_span(entity.valign, y, height)
    middle = (bottom + top) / 2
    old_anchor = {3: top, 2: middle}.get(entity.valign, bottom)
    fit = max(room, 0.0) / (widest * calibration)
    for tier in settings.tiers():
        if tier > fit + 1e-9:
            continue
        height_scale, width_scale = scale_parts(tier)
        new_height = height * height_scale
        offset = (1 + _WRAP_GAP) * new_height / 2
        left, right = horizontal_span(entity.halign, x, widest * tier)
        # 两行先以原来那一行为中心上下摊开；上方或下方有东西（双语时紧挨着的原文）时，
        # 改为顶对齐往下排、底对齐往上排。
        for centre in (middle, top - offset - new_height / 2, bottom + offset + new_height / 2):
            span_bottom = centre - offset - new_height / 2 - DESCENDER * new_height
            span_top = centre + offset + new_height / 2
            if span_bottom < cell.bottom or span_top > cell.top:
                continue
            if any(
                box.top > span_bottom and box.bottom < span_top and box.right > left and box.left < right
                # 和原来那一行同一行的左右邻居由横向的边界管，这里只看上下方。
                and min(box.top, top) - max(box.bottom, bottom) < 0.3 * min(box.top - box.bottom, top - bottom)
                for box in neighbours
            ):
                continue

            def shift(line_centre: float, new_height: float = new_height) -> float:
                box_bottom = line_centre - new_height / 2
                anchor = {3: box_bottom + new_height, 2: line_centre}.get(entity.valign, box_bottom)
                return anchor - old_anchor

            return _WrapPlan(
                entity, raw[:raw_spaces[cut - 1]], raw[raw_spaces[cut - 1] + 1:],
                new_height, width_factor * width_scale, shift(centre + offset), shift(centre - offset),
            )
    return None


def _split_words(entity: TextEntity, records: Sequence[Any]) -> tuple[str, list[int], list[str]] | None:
    """``(原始写法, 原始写法里空格的位置, 显示文字按空格分开的词)``；没法按空格分时返回 None。"""
    index = _text_record(records, entity.start, entity.end)
    if index is None:
        return None
    raw = records[index].value
    raw_spaces = [position for position, char in enumerate(raw) if char == " "]
    words = entity.text.split(" ")
    # 转义（%%c、\U+00E9）里没有空格：原始写法和显示文字的空格一一对应才分。
    if len(words) < 2 or len(raw_spaces) != len(words) - 1:
        return None
    return raw, raw_spaces, words


def _apply_wrap(records: list[Any], plan: _WrapPlan, new_handle: Callable[[], str | None] | None) -> None:
    """第一行写回原实体，第二行是紧跟在后面的一个副本（新句柄，不带原实体的反应器和扩展数据，
    双语新增行的标记照带：再翻一次时两行一起删掉）。"""
    from core.cad_writeback import MARK_ADDED, _strip_owned_extras, marker_records, read_marker

    entity = plan.entity
    start = entity.start
    end = next((index for index in range(start + 1, len(records)) if records[index].code == 0), len(records))
    index = _text_record(records, start, end)
    if index is None:
        return
    marked = read_marker(records[start + 1:end])
    copy = [replace(records[start]), *_strip_owned_extras(list(records[start + 1:end]))]
    copy_index = next(position for position, record in enumerate(copy) if record.code == 1)
    copy[copy_index] = replace(copy[copy_index], value=plan.second)
    handle = new_handle() if new_handle is not None else None
    copy = [record if record.code != 5 else replace(record, value=handle) for record in copy if record.code != 5 or handle]
    if marked is not None and marked[0] == MARK_ADDED:
        copy += marker_records(records[start], MARK_ADDED)
    _shift_entity(copy, 0, len(copy), entity.rotation, plan.second_shift)
    records[index] = replace(records[index], value=plan.first)
    _shift_entity(records, start, end, entity.rotation, plan.first_shift)
    records[end:end] = copy



# 双语新增的译文行和原文之间至少留这么多空（按原文字高计）；原本的空是 0.4。
_MIN_LINE_GAP = 0.15


def fit_added_lines(
    records: list[Any],
    added: Mapping[int, tuple[int, bool]],
    plain_text: Callable[[str], str],
    settings: FitSettings | None = None,
    unresolved: list[dict[str, str]] | None = None,
    *,
    shrink_source: bool = False,
    mark_scaled: Callable[[Any, str], list[Any]] | None = None,
    scaled: list[dict[str, Any]] | None = None,
) -> int:
    """Shrink and move bilingual translation lines that would cover the next line or cell border.

    ``added`` maps the ordinal of each added translation TEXT to
    ``(ordinal of its source TEXT, placed below)``.  表格和逐行说明里行距很紧，
    原文下方另起的一行会压到下一行的原文上：这时先把两行之间的空收窄，再按设置的
    档位（相对原文字号）缩小译文行，让它落在原文和下一行之间。到最小比例仍放不下的
    停在最小比例，记进 ``unresolved``。返回调整过的行数。

    ``shrink_source``：只缩译文仍放不下、或译文要小于原文 6 成时，把这一列的原文也一档档
    缩小（见 core.cad_source_shrink），原文顶边不动，译文贴着它。缩过的原文记进 ``scaled``
    （``{"source", "scale"}``），``mark_scaled(原文第一条记录, 原坐标和字高的 JSON)`` 给它加
    隐藏标记，再翻一次时恢复原字号。
    """
    if not added:
        return 0
    settings = (settings or FitSettings()).normalized()
    plan = _AddedLinePlan(records, added, plain_text)
    result = plan.solve(settings)
    scales: dict[int, float] = {}
    if shrink_source:
        scales = choose_source_scales(plan, settings, result.lines)
        if scales:
            result = plan.solve(settings, scales)
    if unresolved is not None:
        unresolved.extend(result.unresolved)

    # 同一个实体可能既缩字又挪位置（缩原文 + 格子里上挪）：合并成一次改动。
    merged: dict[int, tuple[TextEntity, float | None, float]] = {}
    for entity, new_height, shift in result.moves:
        old = merged.get(entity.entity_no)
        if old is None:
            merged[entity.entity_no] = (entity, new_height, shift)
        else:
            merged[entity.entity_no] = (entity, new_height if new_height is not None else old[1], old[2] + shift)
    marks: dict[int, str] = {}
    for source_no, scale in scales.items():
        source = plan.by_no[source_no]
        if scaled is not None:
            scaled.append({"source": source.text, "scale": scale})
        if mark_scaled is not None:
            marks[source_no] = json.dumps(_original_geometry(records, source.start, source.end), ensure_ascii=False)
    # 改字高可能多插一条记录，从后往前改，前面实体的位置不受影响。
    for entity, new_height, shift in sorted(merged.values(), key=lambda item: item[0].start, reverse=True):
        if entity.entity_no in marks and mark_scaled is not None:
            records[entity.end:entity.end] = mark_scaled(records[entity.start], marks[entity.entity_no])
        _shift_entity(records, entity.start, entity.end, entity.rotation, shift)
        if new_height is not None:
            write_size(records, entity.start, entity.end, new_height, entity.width_factor)
    return result.fitted


# 再翻一次时恢复缩过的原文：记下这几个组码原来的值（插入点、对齐点、字高）。
_GEOMETRY_CODES = (10, 20, 11, 21, 40)


def _original_geometry(records: Sequence[Any], start: int, end: int) -> dict[str, str]:
    found: dict[str, str] = {}
    for record in records[start + 1:end]:
        if record.code == 101:
            break
        if record.code in _GEOMETRY_CODES and str(record.code) not in found:
            found[str(record.code)] = record.value
    return found


class _Overlay(dict):
    """试排时改过的外框记在自己这里，没改过的从原外框里读：不用每试一次就复制整张表。"""

    def __init__(self, base: Mapping[int, TextBox]) -> None:
        super().__init__()
        self.base = base

    def __missing__(self, key: int) -> TextBox:
        return self.base[key]


@dataclass
class _FitResult:
    moves: list[tuple[TextEntity, float | None, float]]
    fitted: int
    unresolved: list[dict[str, Any]]
    # 译文行序号 → (放不放得下, 新字高, 原文现在的字高)
    lines: dict[int, tuple[bool, float, float]]


class _AddedLinePlan:
    """双语新增行排版要用的东西只量一遍；``solve`` 可以带不同的原文缩放比例反复试。"""

    def __init__(self, records: list[Any], added: Mapping[int, tuple[int, bool]],
                 plain_text: Callable[[str], str]) -> None:
        self.entities = collect_entities(records, plain_text)
        self.by_no = {entity.entity_no: entity for entity in self.entities}
        self.boxes = {entity.entity_no: text_box(entity) for entity in self.entities}
        self.groups: dict[tuple[tuple[str, str], float], list[int]] = {}
        for entity in self.entities:
            self.groups.setdefault((entity.container, round(entity.rotation, 1)), []).append(entity.entity_no)
        self.segments = line_segments(records)
        self.cell_indexes: dict[tuple[tuple[str, str], float], CellIndex] = {}
        # 从上往下排（译文在上时从下往上）：一行挪完，下一行按它的新位置让开。
        self.order = sorted(
            (item for item in added.items() if item[0] in self.by_no and item[1][0] in self.by_no),
            key=lambda item: -self.boxes[item[1][0]].top if item[1][1] else self.boxes[item[1][0]].bottom,
        )
        self.lines_of: dict[int, list[tuple[int, bool]]] = {}
        for added_no, (source_no, below) in self.order:
            self.lines_of.setdefault(source_no, []).append((added_no, below))

    def cell_index(self, group: tuple[tuple[str, str], float], container: tuple[str, str],
                   rotation: float) -> CellIndex:
        if group not in self.cell_indexes:
            boxes = [self.boxes[number] for number in self.groups[group]]
            self.cell_indexes[group] = CellIndex(
                self.segments.get(container, ()), rotation,
                (min(box.left for box in boxes), max(box.right for box in boxes),
                 min(box.bottom for box in boxes), max(box.top for box in boxes)),
            )
        return self.cell_indexes[group]

    def _scaled_boxes(self, scales: Mapping[int, float]) -> tuple[dict[int, TextBox], list[tuple[TextEntity, float | None, float]]]:
        """原文按比例缩小（顶边不动，译文在上时底边不动）、译文行跟着缩并贴回去之后的外框。"""
        current: dict[int, TextBox] = _Overlay(self.boxes)
        moves: list[tuple[TextEntity, float | None, float]] = []
        for source_no, scale in scales.items():
            if scale >= 1.0:
                continue
            for added_no, below in self.lines_of.get(source_no, ()):
                self._scale_pair(current, moves, added_no, source_no, below, scale)
        return current, moves

    def _scale_pair(self, current: dict[int, TextBox], moves: list[tuple[TextEntity, float | None, float]],
                    added_no: int, source_no: int, below: bool, scale: float) -> None:
        source, line = self.by_no[source_no], self.by_no[added_no]
        source_box, line_box = self.boxes[source_no], self.boxes[added_no]
        source_x, line_x = local_anchor(source)[0], local_anchor(line)[0]
        height = source.height * scale
        if below:
            bottom, top = source_box.top - height, source_box.top
        else:
            bottom, top = source_box.bottom, source_box.bottom + height
        current[source_no] = TextBox(source_no, *horizontal_span(
            source.halign, source_x, (source_box.right - source_box.left) * scale), bottom, top)
        old_bottom, old_top = vertical_span(source.valign, local_anchor(source)[1], source.height)
        old_anchor = {3: old_top, 2: (old_bottom + old_top) / 2}.get(source.valign, old_bottom)
        new_anchor = {3: top, 2: (bottom + top) / 2}.get(source.valign, bottom)
        moves.append((source, height, new_anchor - old_anchor))
        gap = (source_box.bottom - line_box.top if below else line_box.bottom - source_box.top) * scale
        line_height = line.height * scale
        if below:
            line_top = bottom - gap
            line_bottom = line_top - line_height
        else:
            line_bottom = top + gap
            line_top = line_bottom + line_height
        current[added_no] = TextBox(added_no, *horizontal_span(
            line.halign, line_x, (line_box.right - line_box.left) * scale), line_bottom, line_top)

    def solve(self, settings: FitSettings, scales: Mapping[int, float] | None = None,
              only: set[int] | None = None) -> _FitResult:
        """按 ``scales``（原文序号 → 比例）排一遍；``only`` 只排这些译文行（试比例时用）。"""
        scales = scales or {}
        by_no, groups = self.by_no, self.groups
        # 每段文字现在的外框：挪过的随时更新，后面的行按挪过之后的位置躲。
        current, moves = self._scaled_boxes(scales)
        fitted = 0
        unresolved: list[dict[str, Any]] = []
        lines: dict[int, tuple[bool, float, float]] = {}
        for added_no, (source_no, below) in self.order:
            if only is not None and added_no not in only:
                continue
            line, source = by_no[added_no], by_no[source_no]
            line_box, source_box = current[added_no], current[source_no]
            scale = scales.get(source_no, 1.0)
            source_height = source.height * scale
            line_height = line.height * scale
            obstacles = []
            group = (line.container, round(line.rotation, 1))
            # 原文在表格格子里：译文行也留在格子里，连 p、g 这类下伸的笔画都不压到格子的横线上。
            # 格子按原文原来的位置找，缩过的原文仍在同一个格子里。
            cell = self.cell_index(group, line.container, line.rotation).cell(self.boxes[source_no])
            # 译文行在下方、又有 p、g 这类往下伸的字母时，它下面要多留下伸的深度（随字高缩放）。
            drop = DESCENDER if below and has_descender(line.text) else 0.0
            descender = drop * line_height
            if cell is not None:
                if below and cell.bottom > line_box.bottom - descender:
                    obstacles.append(cell.bottom)
                elif not below and cell.top < line_box.top:
                    obstacles.append(cell.top)
            for box in (current[number] for number in groups[group]):
                if box.entity_no in {added_no, source_no}:
                    continue
                # 和原文在同一行的（左右相邻的文字）不算，那是横向防重叠管的。
                same_line = min(box.top, source_box.top) - max(box.bottom, source_box.bottom)
                if same_line > 0.3 * min(box.top - box.bottom, source_height):
                    continue
                if min(box.right, line_box.right) - max(box.left, line_box.left) <= 0.1 * source_height:
                    continue
                if below and box.top > line_box.bottom - descender and box.bottom < source_box.bottom:
                    obstacles.append(box.top)
                elif not below and box.bottom < line_box.top and box.top > source_box.top:
                    obstacles.append(box.bottom)
            current_gap = source_box.bottom - line_box.top if below else line_box.bottom - source_box.top
            if not obstacles:
                if scale >= 1.0:
                    lines[added_no] = (True, line.height, source.height)
                    continue
                # 原文缩了：译文行没碰到别的，只跟着缩、贴回原文旁边。
                new_height, fits, gap = line_height, True, current_gap
            else:
                if below:
                    available = source_box.bottom - max(obstacles)
                else:
                    available = min(obstacles) - source_box.top
                min_gap = _MIN_LINE_GAP * source_height
                # 下面那道空（下伸笔画）按字高算进去：放得下要 ``available - min_gap >= 字高 × reach``。
                reach = 1 + drop
                if cell is not None and available - min_gap < line_height * reach:
                    # 格子里原文另一侧还有空（表格行高往往是字高的两三倍，原文居中）：原文往那边挪，
                    # 给译文行腾地方，挪到离格线或那边的文字还留一道空为止。
                    if below:
                        limit = cell.top - min_gap
                        for box in (current[number] for number in groups[group]):
                            if box.entity_no not in {added_no, source_no} and source_box.top <= box.bottom < limit and \
                                    min(box.right, source_box.right) - max(box.left, source_box.left) > 0:
                                limit = box.bottom - min_gap
                        room = limit - source_box.top
                    else:
                        limit = cell.bottom + min_gap
                        for box in (current[number] for number in groups[group]):
                            if box.entity_no not in {added_no, source_no} and limit < box.top <= source_box.bottom and \
                                    min(box.right, source_box.right) - max(box.left, source_box.left) > 0:
                                limit = box.top + min_gap
                        room = source_box.bottom - limit
                    lift = max(0.0, min(room, line_height * reach + min_gap - available))
                    if lift:
                        available += lift
                        shift = lift if below else -lift
                        source_box = replace(source_box, bottom=source_box.bottom + shift, top=source_box.top + shift)
                        current[source_no] = source_box
                        moves.append((source, None, shift))
                if available - min_gap >= line_height * reach:
                    new_height = line_height
                    fits = True
                else:
                    fit = max(available - min_gap, 0.0) / reach / source_height
                    tiers = [tier * source_height for tier in settings.tiers() if tier * source_height < line_height]
                    tiers = tiers or [min(line_height, settings.min_scale * source_height)]
                    new_height = next((height for height in tiers if height <= fit * source_height + 1e-9), tiers[-1])
                    fits = new_height <= fit * source_height + 1e-9
                if not fits:
                    unresolved.append({"source": source.text, "translation": line.text, "entity": added_no})
                current_gap = source_box.bottom - line_box.top if below else line_box.bottom - source_box.top
                # 放得下时，挤出来的空上下各留一半，不贴着任何一边。
                gap = min(current_gap, max(min_gap, (available - new_height * reach) / 2)) if fits else min_gap
            lines[added_no] = (fits, new_height, source_height)
            if below:
                new_top = source_box.bottom - gap
                new_bottom = new_top - new_height
            else:
                new_bottom = source_box.top + gap
                new_top = new_bottom + new_height
            bottom, top = vertical_span(line.valign, local_anchor(line)[1], line.height)
            new_anchor = {3: new_top, 2: (new_bottom + new_top) / 2}.get(line.valign, new_bottom)
            old_anchor = {3: top, 2: (bottom + top) / 2}.get(line.valign, bottom)
            moves.append((line, new_height, new_anchor - old_anchor))
            ratio = new_height / line.height if line.height else 1.0
            line_original = self.boxes[added_no]
            current[added_no] = TextBox(
                added_no, *horizontal_span(line.halign, local_anchor(line)[0], (line_original.right - line_original.left) * ratio),
                new_bottom, new_top,
            )
            fitted += 1
        return _FitResult(moves, fitted, unresolved, lines)


def _shift_entity(records: list[Any], start: int, end: int, rotation: float, shift: float) -> None:
    """把单行文字沿它自己的「上下」方向移动 ``shift``（两个插入点一起移）。"""
    if not shift:
        return
    angle = math.radians(rotation)
    dx, dy = -shift * math.sin(angle), shift * math.cos(angle)
    for index in range(start + 1, end):
        record = records[index]
        if record.code == 101:
            break
        if record.code in {10, 11}:
            records[index] = replace(record, value=format_number(parse_float(record.value) + dx))
        elif record.code in {20, 21}:
            records[index] = replace(record, value=format_number(parse_float(record.value) + dy))


def short_text_rows(
    records: Sequence[Any],
    plain_text: Callable[[str], str],
    is_short: Callable[[str], bool],
    *,
    limit: int = 40,
) -> list[str]:
    """How short labels read together with the text beside them on the drawing.

    天正把门号「FM甲1021」存成「FM」「甲」「1021」三段紧挨着的单行文字。翻译时
    「甲」单独送去，连通读全图的模型也只看到一个孤立的「甲」，于是猜成合同甲方
    或火灾危险性类别。这里把每段短文字和同一行上紧挨着的文字按从左到右连起来
    （「FM 甲 1021」），按出现次数返回最常见的 ``limit`` 种，给写图纸说明的那次请求看。
    """
    entities = collect_entities(records, plain_text)
    groups: dict[tuple[tuple[str, str], float], list[TextEntity]] = {}
    for entity in entities:
        if entity.entity_type in SINGLE_LINE_TYPES:
            groups.setdefault((entity.container, round(entity.rotation, 1)), []).append(entity)
    rows: dict[str, int] = {}
    for group in groups.values():
        shorts = [entity for entity in group if is_short(entity.text)]
        if not shorts:
            continue
        boxes = {entity.entity_no: text_box(entity) for entity in group}
        # 按基线高度排好，只在上下差不多一行高的范围里找邻居。
        ordered = sorted(group, key=lambda entity: boxes[entity.entity_no].bottom)
        bottoms = [boxes[entity.entity_no].bottom for entity in ordered]
        for short in shorts:
            box = boxes[short.entity_no]
            line_height = box.top - box.bottom
            lo = bisect.bisect_left(bottoms, box.bottom - line_height)
            hi = bisect.bisect_right(bottoms, box.bottom + line_height)
            row = [short]
            for other in ordered[lo:hi]:
                if other is short:
                    continue
                other_box = boxes[other.entity_no]
                overlap = min(box.top, other_box.top) - max(box.bottom, other_box.bottom)
                if overlap < 0.5 * min(line_height, other_box.top - other_box.bottom):
                    continue
                gap = max(other_box.left - box.right, box.left - other_box.right)
                if gap > 1.5 * short.height:
                    continue
                row.append(other)
            if len(row) < 2:
                continue
            row.sort(key=lambda entity: boxes[entity.entity_no].left)
            text = " ".join(" ".join(entity.text.split()) for entity in row)
            rows[text] = rows.get(text, 0) + 1
    ranked = sorted(rows, key=lambda text: (-rows[text], text))
    return ranked[:limit]


def short_text_grid(
    records: Sequence[Any],
    plain_text: Callable[[str], str],
    is_short: Callable[[str], bool],
    *,
    limit: int = 40,
) -> list[str]:
    """图纸表格里的短文字在同一行、同一列上的邻居（core.grid_context）。

    :func:`short_text_rows` 只连「紧挨着」的文字（隔不到一个半字高）。设备表、开关柜状态表
    一格宽几十个字高，断路器一列的「合」「分」左右上下一段紧挨着的都没有，模型只看到孤零零
    一个字。这里按位置认行和列：同一行左右最近的文字、同一列往上连着的文字（最上面那段多半
    是表头），每种短文字一行，随每批翻译请求附上（只供理解）。
    """
    from core.grid_context import TextBox, grid_lines

    boxes: list[TextBox] = []
    targets: list[TextBox] = []
    for entity in collect_entities(records, plain_text):
        text = " ".join(entity.text.split())
        if not text:
            continue
        box = text_box(entity)
        # CAD 的 y 向上：取负换成阅读方向（y 向下）。
        item = TextBox(
            key=entity.entity_no, text=text, left=box.left, top=-box.top, right=box.right, bottom=-box.bottom,
            group=(entity.container, round(entity.rotation, 1)),
        )
        boxes.append(item)
        if is_short(text):
            targets.append(item)
    if not targets:
        return []
    return grid_lines(boxes, targets, limit=limit)


# ── 表格格子里的文字 ─────────────────────────────────────────
#
# ACAD_TABLE 显示的是一个匿名图块（*T…）：格线是 LINE，每格一段多行文字，宽度（组码 41）
# 就是格子宽度减去边距，CAD 按这个宽度自动换行。译文写进去以后（双语多了一行，英文又比
# 中文长、会折成两三行），格子本身不会跟着变高，字就压到下一行格子里。这里按格子高度
# 把这段多行文字整体缩小（字高，组码 40；双语那行是相对字高，跟着一起缩），档位和别处
# 防重叠一样，到最小比例还放不下的记进报告。

# 格子里文字最多占格子高度的多少（留出上下边距）。
_TABLE_CELL_FILL = 0.92

def _cell_content_height(
    paragraphs: Sequence[tuple[float, str]], height: float, ref_width: float, font_class: str,
) -> float:
    """按格子宽度自动换行后，这段多行文字从第一行顶到最后一行底大约多高。"""
    lines: list[float] = []
    for factor, text in paragraphs:
        line_height = height * factor
        width = estimate_text_width(text, line_height, 1.0, font_class) * WRAP_SLACK
        count = max(1, math.ceil(width / ref_width)) if ref_width > 0 and width > 0 else 1
        lines.extend([line_height] * count)
    if not lines:
        return 0.0
    return lines[0] + MTEXT_LINE_SPACING * sum(lines[1:])


def text_heights(records: Sequence[Any], plain_text: Callable[[str], str]) -> dict[int, float]:
    """每段单行文字（TEXT/ATTRIB）的字高，按实体序号：缩字前记下来，给 :func:`unify_column_heights` 用。"""
    return {entity.entity_no: entity.height for entity in collect_entities(records, plain_text)
            if entity.entity_type in SINGLE_LINE_TYPES}


# 同一列：上下相邻两行的插入点相距不超过原字高的这么多倍（双语时中间隔着一行原文）。
_COLUMN_SPACING = 4.0


def unify_column_heights(
    records: list[Any],
    translated: Mapping[int, tuple[str, float]],
    plain_text: Callable[[str], str],
) -> int:
    """同一列译文统一字高：左端对齐、上下相邻、原字高相同的一列单行译文（逐条说明、备注），
    有的缩小了、有的没缩时，整列都改成其中最小的字高和最小的宽度比例。

    ``translated`` 是实体序号 → ``(原文, 缩字前的字高)``，只看这些译文。原文以冒号结尾的
    （「说明：」「注：」这类标题）不算进列。只会让字变小，不会压到别处。返回改过的条数。
    """
    if not translated:
        return 0
    columns: dict[tuple[Any, ...], list[tuple[float, TextEntity]]] = {}
    for entity in collect_entities(records, plain_text):
        item = translated.get(entity.entity_no)
        if item is None or entity.entity_type != "TEXT" or entity.halign != 0:
            continue
        source, height = item
        if height <= 0 or plain_text(source).rstrip().endswith((":", "：")):
            continue
        x, y = local_anchor(entity)
        # 插入点横坐标、原字高按原字高的一成取整，差一点的也算同一列。
        key = (entity.container, round(entity.rotation, 1), entity.font_class,
               round(x / (0.1 * height)), round(height, 3))
        columns.setdefault(key, []).append((y, entity))
    edits: list[tuple[TextEntity, float, float]] = []
    for key, members in columns.items():
        height = key[-1]
        members.sort(key=lambda item: -item[0])
        run: list[TextEntity] = []
        for index, (y, entity) in enumerate(members):
            run.append(entity)
            last = index == len(members) - 1
            if last or y - members[index + 1][0] > _COLUMN_SPACING * height:
                if len(run) > 1:
                    target_height = min(member.height for member in run)
                    target_width = min(member.width_factor for member in run)
                    edits.extend((member, target_height, target_width) for member in run
                                 if (member.height, member.width_factor) != (target_height, target_width))
                run = []
    for entity, new_height, new_width_factor in sorted(edits, key=lambda item: item[0].start, reverse=True):
        write_size(records, entity.start, entity.end, new_height, new_width_factor)
    return len(edits)


def fit_table_cells(
    records: list[Any],
    originals: Mapping[int, str],
    plain_text: Callable[[str], str],
    settings: FitSettings | None = None,
    unresolved: list[dict[str, str]] | None = None,
) -> int:
    """Shrink translated MTEXT in table cells so it stays inside its row.

    ``originals`` maps the ordinal of each translated MTEXT entity (its position
    among ``0`` records) to its source text; only the ones inside a table's
    display block are looked at. 格子上下边界取这段文字上方、下方最近的横向格线。
    原文本来就放不下的格子按原文的高度算，不为译文多缩。返回缩小了几格。
    """
    if not originals:
        return 0
    settings = (settings or FitSettings()).normalized()
    blocks = table_block_names(records)
    if not blocks:
        return 0
    fonts = read_style_fonts(records)
    rules: dict[str, list[tuple[float, float, float]]] = {}
    candidates: list[tuple[str, int, int, int, dict[int, str], str]] = []
    block = ""
    for entity_no, (start, end) in enumerate(entity_ranges(records)):
        entity_type = records[start].value.strip().upper()
        if entity_type == "BLOCK":
            block = next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 2), "")
            continue
        if entity_type == "ENDBLK":
            block = ""
            continue
        if block not in blocks:
            continue
        fields: dict[int, str] = {}
        raw: list[str] = []
        for record in records[start + 1:end]:
            if record.code == 101:
                break
            if entity_type == "MTEXT" and record.code in {1, 3}:
                raw.append(record.value)
                continue
            fields.setdefault(record.code, record.value)
        if entity_type == "LINE":
            y1, y2 = parse_float(fields.get(20)), parse_float(fields.get(21))
            x1, x2 = parse_float(fields.get(10)), parse_float(fields.get(11))
            if abs(y1 - y2) <= 1e-6 * max(1.0, abs(y1)) and abs(x2 - x1) > 0:
                rules.setdefault(block, []).append((y1, min(x1, x2), max(x1, x2)))
        elif entity_type == "MTEXT" and entity_no in originals:
            candidates.append((block, entity_no, start, end, fields, "".join(raw)))

    edits: list[tuple[int, int, float]] = []
    for block, entity_no, start, end, fields, raw in candidates:
        if abs(parse_float(fields.get(50))) > 1e-6 or abs(parse_float(fields.get(21))) > 1e-6:
            continue  # 竖排、斜放的格子不管
        height = parse_float(fields.get(40))
        if height <= 0:
            continue
        x, y = parse_float(fields.get(10)), parse_float(fields.get(20))
        span = max(height * 0.01, 1e-6)
        crossing = [rule for rule, left, right in rules.get(block, []) if left - span <= x <= right + span]
        above = [rule for rule in crossing if rule > y + span]
        below = [rule for rule in crossing if rule < y - span]
        if not above or not below:
            continue
        available = (min(above) - max(below)) * _TABLE_CELL_FILL
        ref_width = parse_float(fields.get(41))
        font_class = fonts.get(str(fields.get(7, "STANDARD")).strip().upper(), "shx")
        paragraphs = mtext_paragraphs(raw, height)
        original = originals[entity_no]
        source_width, source_height = mtext_extent([(1.0, original)], height, ref_width, font_class)
        limit = max(available, _cell_content_height([(1.0, original)], height, ref_width, font_class), source_height)
        # 格子宽度就是换行宽度：一个词比它还宽时 CAD 不断开，伸过竖线压到旁边的格子。
        width_limit = max(ref_width, source_width) if ref_width > 0 else math.inf
        can_narrow = not MTEXT_WIDTH_CODE_RE.search(raw)

        def overflow(split: tuple[float, float]) -> float:
            """排好后比格子大多少倍（不大于 1 就放得下）。"""
            height_scale, width_factor = split
            width, _total = mtext_extent(paragraphs, height * height_scale, ref_width, font_class, width_factor)
            total = _cell_content_height(paragraphs, height * height_scale, ref_width / width_factor, font_class)
            return max(width / width_limit, total / limit if limit > 0 else math.inf)

        def fits(split: tuple[float, float]) -> bool:
            return overflow(split) <= 1 + 1e-9

        if fits((1.0, 1.0)):
            continue
        tiers = settings.tiers()
        split = next((split for tier in tiers for split in scale_splits(tier, can_narrow) if fits(split)), None)
        if split is None:
            split = min(scale_splits(tiers[-1], can_narrow), key=overflow)
            if unresolved is not None and not any(item.get("entity") == entity_no for item in unresolved):
                translation = " ".join(
                    text.strip() for _factor, text in paragraphs if text.strip() and text.strip() != original.strip()
                )
                unresolved.append({"source": original, "translation": translation or plain_text(raw), "entity": entity_no})
        edits.append((start, end, height * split[0], split[1]))

    for start, end, new_height, width_factor in sorted(edits, reverse=True):
        write_mtext_size(records, start, end, new_height, None, width_factor)
    return len(edits)


# ── 用线画的表格里的多行文字 ─────────────────────────────────
#
# 明细表、材料表很多不是 ACAD_TABLE，而是用线画出格子、每格放一段多行文字（MTEXT）。
# 多行文字设了宽度（组码 41）时 CAD 按这个宽度自动换行：中文四五个字的宽度，换成英文要
# 折成三四行，一路压到下一行格子里；没设宽度（或宽度比格子还宽）的不换行，一直往右伸过
# 格线。这里和单行文字一样认原文四周的格线：先把换行宽度改成格子能给的宽度（不越过格线），
# 还放不下再按档位整段缩小字高；到最小比例仍放不下的记进报告。


@dataclass
class _CellFit:
    entity: TextEntity
    source: str
    height_scale: float
    width_factor: float
    wrap: float | None
    can_narrow: bool


def _unify_cell_columns(fits: Sequence[_CellFit]) -> None:
    """同一列格子里的多行文字统一大小（和单行文字的 :func:`unify_column_heights` 一样）：
    对齐方式、插入点横坐标、原字高都相同、上下相邻的一列，有的缩了、有的没缩时，整列改成
    其中最小的字高比例和最小的整体缩放。只会让字变小，换行宽度不变，所以都还在格子里。原文以冒号
    结尾的（「备注：」这类标题）不算进列。"""
    columns: dict[tuple[Any, ...], list[_CellFit]] = {}
    for fit in fits:
        entity = fit.entity
        if fit.source.rstrip().endswith((":", "：")):
            continue
        x, _y = local_anchor(entity)
        key = (entity.container, round(entity.rotation, 1), entity.font_class, entity.halign,
               round(x / (0.1 * entity.height)), round(entity.height, 3))
        columns.setdefault(key, []).append(fit)
    for members in columns.values():
        members.sort(key=lambda fit: -local_anchor(fit.entity)[1])
        run: list[_CellFit] = []
        for index, fit in enumerate(members):
            run.append(fit)
            last = index == len(members) - 1
            if last or local_anchor(fit.entity)[1] - local_anchor(members[index + 1].entity)[1] > _COLUMN_SPACING * fit.entity.height:
                if len(run) > 1:
                    # 字高取最小的，整体缩放（字高 × 压窄）也取最小的：每格的字都不比它自己算出来的
                    # 更高、更宽，换行宽度不变就都还放得下。
                    height_scale = min(member.height_scale for member in run)
                    overall = min(member.height_scale * member.width_factor for member in run)
                    width_factor = min(1.0, overall / height_scale)
                    for member in run:
                        if member.can_narrow:
                            member.height_scale, member.width_factor = height_scale, width_factor
                        else:
                            member.height_scale = min(member.height_scale, height_scale * width_factor)
                run = []


def fit_cell_mtext(
    records: list[Any],
    originals: Mapping[int, str],
    plain_text: Callable[[str], str],
    settings: FitSettings | None = None,
    unresolved: list[dict[str, str]] | None = None,
) -> int:
    """Keep translated MTEXT inside the cell of lines drawn around its source text.

    ``originals`` maps the ordinal of each translated MTEXT entity to its source text; MTEXT in an
    ACAD_TABLE display block is left to :func:`fit_table_cells`, MTEXT without solid lines on all
    four sides is left alone. The wrapping width (group 41) is first changed to what the cell
    allows; if the text still does not fit it is shrunk by the usual tiers, narrowed first (an
    inline ``\\W`` code, down to 0.7) and then lowered (group 40), as :func:`scale_parts` splits
    them for single-line text. Cells of one column end up the same size. Returns how many
    entities were changed.
    """
    if not originals:
        return 0
    settings = (settings or FitSettings()).normalized()
    table_blocks = table_block_names(records)
    entities = collect_entities(records, plain_text)
    extents: dict[tuple[tuple[str, str], float], list[float]] = {}
    for entity in entities:
        box = text_box(entity)
        key = (entity.container, round(entity.rotation, 1))
        extent = extents.setdefault(key, [box.left, box.right, box.bottom, box.top])
        extent[:] = [min(extent[0], box.left), max(extent[1], box.right), min(extent[2], box.bottom), max(extent[3], box.top)]
    segments: dict[tuple[str, str], list[Segment]] | None = None
    cell_indexes: dict[tuple[tuple[str, str], float], CellIndex] = {}
    fits: list[_CellFit] = []
    for entity in entities:
        source = originals.get(entity.entity_no)
        if source is None or entity.entity_type != "MTEXT":
            continue
        if entity.container[0] == "BLOCK" and entity.container[1] in table_blocks:
            continue
        height, ref, font = entity.height, max(entity.ref_width, 0.0), entity.font_class
        x, y = local_anchor(entity)
        source_paragraphs = [(1.0, line) for line in plain_text(source).split("\n")]
        source_width, source_height = mtext_extent(source_paragraphs, height, ref, font)
        left, right = horizontal_span(entity.halign, x, source_width)
        bottom, top = vertical_span(entity.valign, y, source_height)
        key = (entity.container, round(entity.rotation, 1))
        if key not in cell_indexes:
            if segments is None:
                segments = line_segments(records)
            cell_indexes[key] = CellIndex(segments.get(entity.container, ()), entity.rotation, tuple(extents[key]))
        cell = cell_indexes[key].cell(TextBox(entity.entity_no, left, right, bottom, top))
        if cell is None:
            continue
        pad = PAD_EM * height
        if entity.halign == 1:
            room_width = 2 * min(cell.right - x, x - cell.left) - pad
        elif entity.halign == 2:
            room_width = x - cell.left - pad
        else:
            room_width = cell.right - x - pad
        if entity.valign == 2:
            room_height = 2 * min(y - cell.bottom, cell.top - y)
        elif entity.valign == 1:
            room_height = cell.top - y
        else:
            room_height = y - cell.bottom
        room_height -= pad / 2
        if room_width <= 0 or room_height <= 0:
            continue
        # 原文本来就放不下的格子按原文的大小算，不为译文多缩。
        room_width, room_height = max(room_width, source_width), max(room_height, source_height)
        raw = mtext_raw(records, entity.start, entity.end)
        paragraphs = mtext_paragraphs(raw, height)
        can_narrow = not MTEXT_WIDTH_CODE_RE.search(raw)
        # 先照原来的换行宽度，不行再换成格子给的宽度（没设宽度的原本不换行）。
        wraps = [ref] + ([room_width] if abs(room_width - ref) > 1e-6 * max(room_width, 1.0) else [])

        def overflow(split: tuple[float, float], wrap: float) -> float:
            """排好后比格子大多少倍（不大于 1 就放得下）。"""
            width, total = mtext_extent(paragraphs, height * split[0], wrap, font, split[1])
            return max(width / room_width, total / room_height)

        def fits_in(split: tuple[float, float], wrap: float) -> bool:
            return overflow(split, wrap) <= 1 + 1e-9

        scales = [1.0, *(tier for tier in settings.tiers() if tier < 1.0 - 1e-9)]
        choice = next(((split, wrap) for scale in scales for split in scale_splits(scale, can_narrow) for wrap in wraps
                       if fits_in(split, wrap)), None)
        if choice is None:
            # 最小比例也放不下：取超出最少的拆法和换行宽度。
            choice = min(((split, wrap) for split in scale_splits(scales[-1], can_narrow) for wrap in wraps),
                         key=lambda item: overflow(*item))
            if unresolved is not None and not any(item.get("entity") == entity.entity_no for item in unresolved):
                source_plain = plain_text(source)
                translation = " ".join(
                    text.strip() for _factor, text in paragraphs if text.strip() and text.strip() != source_plain.strip()
                )
                unresolved.append({"source": source_plain, "translation": translation or entity.text, "entity": entity.entity_no})
        (height_scale, width_factor), wrap = choice
        fits.append(_CellFit(entity, plain_text(source), height_scale, width_factor, None if wrap == ref else wrap, can_narrow))
    _unify_cell_columns(fits)
    changed = [fit for fit in fits if fit.wrap is not None or fit.height_scale < 1.0 - 1e-9 or fit.width_factor < 1.0 - 1e-9]
    for fit in sorted(changed, key=lambda fit: fit.entity.start, reverse=True):
        entity = fit.entity
        write_mtext_size(records, entity.start, entity.end, entity.height * fit.height_scale, fit.wrap, fit.width_factor)
    return len(changed)


# ── 对齐文字的起点 ────────────────────────────────────────────


def _single_line_fields(records: Sequence[Any]) -> list[tuple[int, int, str, dict[int, str]]]:
    """每段单行文字（TEXT/ATTRIB）的 ``(开始, 结束, 类型, 组码)``：组码只取第一次出现、到内嵌多行文字为止。"""
    out = []
    for start, end in entity_ranges(records):
        if start >= end:
            continue
        entity_type = records[start].value.strip().upper()
        if entity_type not in SINGLE_LINE_TYPES:
            continue
        fields: dict[int, str] = {}
        for record in records[start + 1:end]:
            if record.code == 101:
                break
            fields.setdefault(record.code, record.value)
        out.append((start, end, entity_type, fields))
    return out


def text_signatures(records: Sequence[Any]) -> dict[str, tuple[str, str, str]]:
    """写译文前记下每段单行文字的 ``句柄 → (文字, 字高, 宽度比例)``，见 :func:`sync_start_points`。"""
    return {
        str(fields.get(5, "")): (str(fields.get(1, "")), str(fields.get(40, "")), str(fields.get(41, "")))
        for _start, _end, _type, fields in _single_line_fields(records)
        if fields.get(5)
    }


def sync_start_points(
    records: list[Any], before: Mapping[str, tuple[str, str, str]], plain_text: Callable[[str], str],
) -> int:
    """右对齐、居中的单行文字换了译文（或字号、或是新加的）以后，把起点（组码 10/20）按新宽度重算。

    这类文字 AutoCAD 只认对齐点（11/21），起点是辅助值、打开时自己重算；但「CAD快速看图」这类
    看图软件直接拿起点摆文字，起点还停在原文的左端时，译文从那里往右写，右端对不齐（反馈 #23：
    引线说明折成两行后两行错开）。只沿文字方向挪，上下方向的偏移照旧。宽度是估算的。
    「对齐」「布满」（72=3/5）两点都是真位置，不动；没改过的文字不动。返回改了多少段。
    """
    fonts = read_style_fonts(records)
    changed = 0
    for start, end, _type, fields in reversed(_single_line_fields(records)):
        halign = parse_int(fields.get(72))
        if halign not in {1, 2, 4} or 11 not in fields:
            continue
        handle = str(fields.get(5, ""))
        now = (str(fields.get(1, "")), str(fields.get(40, "")), str(fields.get(41, "")))
        if handle and before.get(handle) == now:
            continue
        height = parse_float(fields.get(40))
        text = plain_text(str(fields.get(1, "")))
        if height <= 0 or not text:
            continue
        width = estimate_text_width(
            text, height, parse_float(fields.get(41), 1.0) or 1.0,
            fonts.get(str(fields.get(7, "STANDARD")).strip().upper(), "shx"),
        )
        offset = width / 2 if halign in {1, 4} else width
        angle = math.radians(parse_float(fields.get(50)))
        dx, dy = math.cos(angle), math.sin(angle)
        ax, ay = parse_float(fields.get(11)), parse_float(fields.get(21))
        vx, vy = parse_float(fields.get(10)) - ax, parse_float(fields.get(20)) - ay
        along = vx * dx + vy * dy
        x, y = ax + vx + (-offset - along) * dx, ay + vy + (-offset - along) * dy
        for index in range(start + 1, end):
            record = records[index]
            if record.code == 101:
                break
            if record.code == 10:
                records[index] = replace(record, value=format_number(x))
            elif record.code == 20:
                records[index] = replace(record, value=format_number(y))
        changed += 1
    return changed
