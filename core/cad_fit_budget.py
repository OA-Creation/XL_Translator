"""写回之前，按原图算每段单行文字最多能占多宽（给「放不下请模型改短」用，见 core.fit_shorten）。

边界和防溢出那一步（:func:`core.cad_layout.fit_translated_texts`）是同一套：同一行旁边的文字、四周的格线、
斜线和弧、引线肩线。这里还没有译文，就假设译文往对齐方向一直伸出去，看最先碰到哪条边界；
旁边那段文字后来也变长、两段平分中间的空的情况估不到，算出来的宽度只会偏宽，不会偏窄。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.cad_layout import (
    _PAD_EM,
    _SINGLE_LINE_TYPES,
    _allowed_width,
    _collect_entities,
    _horizontal_span,
    _local,
    _RoomFinder,
    _vertical_span,
    estimate_text_width,
)

# 「往对齐方向一直伸出去」按多少个字高算。
_REACH_EM = 1000.0


@dataclass(frozen=True)
class LabelRoom:
    """一段单行文字能用的宽度，和防溢出那一步算缩放比例用的同一组数。"""

    #: 能用的宽度（图纸单位，已扣掉留白）。
    room: float
    height: float
    width_factor: float
    font_class: str
    #: 估算的原文比可用宽度还宽时，译文估算同比例收一收（和防溢出那一步一样）。
    calibration: float

    def fit(self, translation: str) -> float:
        """译文要缩到原来的几倍才放得下（不小于 1 就不用缩）。"""
        needed = estimate_text_width(translation, self.height, self.width_factor, self.font_class) * self.calibration
        return self.room / needed if needed > 0 else math.inf


def label_rooms(
    records: Sequence[Any], sources: Mapping[int, str], plain_text: Callable[[str], str],
) -> dict[int, LabelRoom]:
    """``sources``：单行文字的序号（第几个 0 记录）→ 原文。返回四周有边界的那些各自能用多宽。

    多行文字、「对齐」「布满」的、四周什么都没挡着的不在结果里。"""
    if not sources:
        return {}
    entities = _collect_entities(records, plain_text)
    finder = _RoomFinder(records, entities, sources, plain_text)
    rooms: dict[int, LabelRoom] = {}
    for number, entity in enumerate(entities):
        finder.release(number)
        source = sources.get(entity.entity_no)
        if source is None or entity.entity_type not in _SINGLE_LINE_TYPES or entity.halign not in {0, 1, 2, 4}:
            continue
        height, width_factor = entity.height, entity.width_factor
        old_width = estimate_text_width(plain_text(source), height, width_factor, entity.font_class)
        if old_width <= 0:
            continue
        x, y = _local(entity)
        bottom, top = _vertical_span(entity.valign, y, height)
        old_span = _horizontal_span(entity.halign, x, old_width)
        reach = _horizontal_span(entity.halign, x, old_width + _REACH_EM * height)
        limits = finder.limits(entity, x, bottom, top, old_span, reach, shoulder=True)
        allowed = _allowed_width(entity.halign, x, limits)
        if not math.isfinite(allowed):
            continue
        calibration = max(0.5, min(1.0, allowed / old_width))
        room = allowed - _PAD_EM * height * width_factor
        if room <= 0:
            continue
        rooms[entity.entity_no] = LabelRoom(room, height, width_factor, entity.font_class, calibration)
    return rooms


__all__ = ["LabelRoom", "label_rooms"]
