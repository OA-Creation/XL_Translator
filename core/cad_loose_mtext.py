"""Keep translated MTEXT that has no cell around it from running into its neighbours (translation only).

图纸里的说明、图名、引出的注释大多是一段多行文字（MTEXT），四周没有格线。
:func:`core.cad_layout.fit_cell_mtext` 只管四面都有实线的格子，这类文字以前译文变长既不缩也不报告：

* 没设宽度（组码 41 为 0）的：CAD 不换行，每段一行，译文往对齐方向伸出去，压到同一行旁边的
  文字或横穿旁边的线。这里按和单行文字（:func:`core.cad_layout.fit_translated_texts`）同一套
  边界（相邻文字、斜线和弧、引线肩线）算能用的宽度，放不下就按档位缩（先压窄，到 0.7 再降字高），
  写回用多行文字自己的字高和压窄格式码。顶对齐、居中的一行字缩小后插入点往下挪，基线不动。
* 设了宽度的：CAD 在宽度里换行，译文变长就多折几行，往下（顶对齐）或往上（底对齐）伸。这里估算
  折行后的总高，和原文那一侧最近的文字、线比，超出就按档位缩，宽度不变。

到最小比例还放不下的记进报告请人复核，和别处一样。只在「仅译文」时用（双语的说明另有排法），
放在内部开关 ``cad_loose_mtext_fit`` 后面。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from core.cad_geometry import (
    MTEXT_WIDTH_CODE_RE,
    PAD_EM,
    RoomFinder,
    TextBox,
    TextEntity,
    allowed_width,
    collect_entities,
    format_number,
    horizontal_span,
    local_anchor,
    mtext_extent,
    mtext_paragraphs,
    mtext_raw,
    pick_scale,
    scale_parts,
    scale_splits,
    table_block_names,
    vertical_span,
    write_mtext_size,
)
from core.cad_layout import FitSettings

# 译文的估算宽度、高度比原文多出这么一点以内不算变长（估算误差）。
_GROWTH_TOLERANCE = 1.02


def _shift_insertion(records: list[Any], start: int, end: int, rotation: float, shift: float) -> None:
    """把多行文字的插入点（组码 10/20）沿文字自己的「上下」方向移动 ``shift``。

    多行文字的组码 11/21 是文字方向，不是第二个点，不能跟着挪（单行文字用 ``_shift_entity``）。"""
    if not shift:
        return
    angle = math.radians(rotation)
    dx, dy = -shift * math.sin(angle), shift * math.cos(angle)
    for index in range(start + 1, end):
        record = records[index]
        if record.code == 101:
            break
        if record.code == 10:
            records[index] = replace(record, value=format_number(float(record.value) + dx))
        elif record.code == 20:
            records[index] = replace(record, value=format_number(float(record.value) + dy))


def _vertical_room(
    finder: RoomFinder, entity: TextEntity, column: tuple[float, float], band: tuple[float, float], *, upward: bool,
) -> float:
    """从原文的上沿（``upward``）或下沿往外，同一栏 ``column`` 里最近的文字或线有多远（没有就是无穷大）。

    原文本来就压着的文字、穿过原文的线不算，和横向找边界一样。"""
    left, right = column
    bottom, top = band
    edge = top if upward else bottom
    best = math.inf
    _bottoms, boxes, _tallest = finder.indexes[(entity.container, round(entity.rotation, 1))]
    width = right - left
    for box in boxes:
        if box.entity_no == entity.entity_no:
            continue
        overlap = min(right, box.right) - max(left, box.left)
        if overlap < 0.1 * min(width, box.right - box.left):
            continue
        if upward and box.bottom >= edge - 1e-9:
            best = min(best, box.bottom - edge)
        elif not upward and box.top <= edge + 1e-9:
            best = min(best, edge - box.top)
    index = finder.obstacles(entity)
    bucket = math.floor((edge - index.low) / index.size)
    buckets = range(max(bucket, 0), index._BUCKETS + 1) if upward else range(min(bucket, index._BUCKETS), -1, -1)
    for number in buckets:
        near = index.low + (number if upward else number + 1) * index.size
        if abs(near - edge) > best and (near > edge if upward else near < edge):
            break
        for ax, ay, bx, by in index.segments(number):
            if max(ax, bx) < left or min(ax, bx) > right:
                continue
            # 线落在这一栏里的那一截。
            if ax == bx:
                low, high = min(ay, by), max(ay, by)
            else:
                ys = [ay + (by - ay) * (x - ax) / (bx - ax) for x in (max(min(ax, bx), left), min(max(ax, bx), right))]
                low, high = min(ys), max(ys)
            if high >= bottom and low <= top:
                continue
            if upward and low > top:
                best = min(best, low - top)
            elif not upward and high < bottom:
                best = min(best, bottom - high)
    return best


def fit_loose_mtext(
    records: list[Any],
    originals: Mapping[int, str],
    plain_text: Callable[[str], str],
    settings: FitSettings | None = None,
    unresolved: list[dict[str, Any]] | None = None,
) -> int:
    """Shrink translated MTEXT without a cell of lines around it so it stays clear of its neighbours.

    ``originals`` maps the ordinal of each translated MTEXT entity to its source text. MTEXT in an
    ACAD_TABLE display block or inside a cell of solid lines is left to the other fitting steps.
    Returns how many entities were changed; those that still collide at the minimum scale are
    appended to ``unresolved`` as ``{"source", "translation", "entity"}``.
    """
    if not originals:
        return 0
    settings = (settings or FitSettings()).normalized()
    table_blocks = table_block_names(records)
    entities = collect_entities(records, plain_text)
    finder = RoomFinder(records, entities, originals, plain_text)
    edits: list[tuple[TextEntity, float, float, float]] = []
    for number, entity in enumerate(entities):
        finder.release(number)
        source = originals.get(entity.entity_no)
        if source is None or entity.entity_type != "MTEXT":
            continue
        if entity.container[0] == "BLOCK" and entity.container[1] in table_blocks:
            continue
        height, ref, font = entity.height, max(entity.ref_width, 0.0), entity.font_class
        source_plain = plain_text(source)
        source_width, source_height = mtext_extent([(1.0, line) for line in source_plain.split("\n")], height, ref, font)
        x, y = local_anchor(entity)
        old_span = horizontal_span(entity.halign, x, source_width)
        bottom, top = vertical_span(entity.valign, y, source_height)
        # 四面有格线的归 fit_cell_mtext 管。
        if finder.cells(entity).cell(TextBox(entity.entity_no, *old_span, bottom, top)) is not None:
            continue
        raw = mtext_raw(records, entity.start, entity.end)
        paragraphs = mtext_paragraphs(raw, height)
        can_narrow = not MTEXT_WIDTH_CODE_RE.search(raw)
        new_width, new_height = mtext_extent(paragraphs, height, ref, font)
        if ref <= 0:
            choice = _fit_unwrapped(finder, entity, settings, old_span, (bottom, top), new_width, can_narrow)
        else:
            choice = _fit_wrapped(finder, entity, settings, paragraphs, old_span, (bottom, top),
                                  source_height, new_height, can_narrow)
        if choice is None:
            continue
        height_scale, width_factor, fits = choice
        if not fits and unresolved is not None and not any(item.get("entity") == entity.entity_no for item in unresolved):
            unresolved.append({"source": source_plain, "translation": entity.text, "entity": entity.entity_no})
        shift = 0.0
        if ref <= 0 and len(paragraphs) == 1:
            # 一行字缩小后基线不动：顶对齐的插入点在字顶，往下挪字高差；居中的挪一半。
            lowered = height * (1.0 - height_scale)
            shift = -lowered if entity.valign == 3 else (-lowered / 2 if entity.valign == 2 else 0.0)
        edits.append((entity, height_scale, width_factor, shift))
    for entity, height_scale, width_factor, shift in sorted(edits, key=lambda item: item[0].start, reverse=True):
        write_mtext_size(records, entity.start, entity.end, entity.height * height_scale, None, width_factor)
        end = next((index for index in range(entity.start + 1, len(records)) if records[index].code == 0), len(records))
        _shift_insertion(records, entity.start, end, entity.rotation, shift)
    return len(edits)


def _fit_unwrapped(
    finder: RoomFinder, entity: TextEntity, settings: FitSettings, old_span: tuple[float, float],
    band: tuple[float, float], new_width: float, can_narrow: bool,
) -> tuple[float, float, bool] | None:
    """没设宽度的：横向和单行文字一样找边界。``(字高比例, 压窄比例, 放不放得下)``，不用缩时 None。"""
    old_width = old_span[1] - old_span[0]
    if new_width <= old_width * _GROWTH_TOLERANCE:
        return None
    x, _y = local_anchor(entity)
    new_span = horizontal_span(entity.halign, x, new_width)
    limits = finder.limits(entity, x, band[0], band[1], old_span, new_span, shoulder=True)
    allowed = allowed_width(entity.halign, x, limits)
    if not math.isfinite(allowed):
        return None
    calibration = max(0.5, min(1.0, allowed / old_width)) if old_width > 0 else 1.0
    needed = new_width * calibration
    room = allowed - PAD_EM * entity.height
    if needed <= room:
        return None
    scale, fits = pick_scale(max(room, 0.0) / needed, settings)
    height_scale, width_factor = scale_parts(scale) if can_narrow else (scale, 1.0)
    return height_scale, width_factor, fits


def _fit_wrapped(
    finder: RoomFinder, entity: TextEntity, settings: FitSettings, paragraphs: Sequence[tuple[float, str]],
    old_span: tuple[float, float], band: tuple[float, float], source_height: float, new_height: float,
    can_narrow: bool,
) -> tuple[float, float, bool] | None:
    """设了宽度的：宽度不变，折行后的总高不越过伸出去那一侧最近的文字和线。"""
    if new_height <= source_height * _GROWTH_TOLERANCE:
        return None
    height, ref, font = entity.height, entity.ref_width, entity.font_class
    x, _y = local_anchor(entity)
    column = horizontal_span(entity.halign, x, max(ref, old_span[1] - old_span[0]))
    pad = PAD_EM * height / 2
    up = _vertical_room(finder, entity, column, band, upward=True)
    down = _vertical_room(finder, entity, column, band, upward=False)
    # 顶对齐往下长、底对齐往上长、居中两头各长一半。
    if entity.valign == 3:
        room = source_height + down - pad
    elif entity.valign == 1:
        room = source_height + up - pad
    else:
        room = source_height + 2 * min(up, down) - pad
    if not math.isfinite(room) or new_height <= room:
        return None
    room = max(room, source_height)

    def total(split: tuple[float, float]) -> float:
        return mtext_extent(paragraphs, height * split[0], ref, font, split[1])[1]

    for scale in settings.tiers():
        for split in scale_splits(scale, can_narrow):
            if total(split) <= room + 1e-9:
                return split[0], split[1], True
    split = min(scale_splits(settings.tiers()[-1], can_narrow), key=total)
    return split[0], split[1], False


__all__ = ["fit_loose_mtext"]
