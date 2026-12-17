"""「对齐」「布满」的单行文字换成译文后怎么摆（仅译文，内部开关 ``cad_aligned_text_fit``）。

单行文字的水平对齐是「对齐」（组码 72=3）或「布满」（72=5）时，两个点（组码 10/20、11/21）都是真位置：
CAD 把文字撑满两点之间。「对齐」按比例改字高，「布满」字高不变、改字宽。译文比原文长得多时，
「对齐」的字缩得很小，「布满」的字压得很窄；以前防溢出那一步（:func:`core.cad_layout.fit_translated_texts`）
整条跳过这类文字，不缩、也不进报告。

这里在防溢出之前先看两点间距 ÷ 译文自然宽度（按原字高、原字宽比例）算出的隐含压缩比：

* 比默认缩放比例还小（CAD 要压得比别处缩过的字还狠）：改成普通左对齐，插入点放在第一个点，
  字高不变（「布满」的字宽比例换回样式的），交给常规防溢出按旁边的文字和线去缩，到最小比例
  还放不下的进报告。
* 「对齐」的译文明显比原文短：CAD 会把字放大，可能顶到上面的线。改成居中，对齐点放在两点中点，
  字高不变。「布满」的变短只是字变宽一点，不动。
* 其余（压缩比在默认比例以上）照旧交给 CAD 撑满两点。

只改对齐方式和点，不改译文。CAD 打开我们写的 DXF 时是否真按两点重算字高、字宽，要在 AutoCAD 里看。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from core.formats.cad.cad_geometry import (
    collect_entities,
    estimate_text_width,
    format_number,
    parse_float,
)
from core.drawing import FitSettings

ALIGNED = 3
FIT = 5
# 「对齐」的译文比原文短到这个比例以下（CAD 要把字放大一成以上）才改成居中。
_GROW_LIMIT = 1.1


def _style_width_factors(records: Sequence[Any]) -> dict[str, float]:
    """``STYLE`` 表：样式名（大写）→ 样式里的宽度比例（组码 41，没写是 1）。"""
    factors: dict[str, float] = {}
    in_style_table = False
    current: dict[int, str] | None = None

    def flush() -> None:
        if current is not None and 2 in current:
            factors[current[2].strip().upper()] = parse_float(current.get(41), 1.0) or 1.0

    for index, record in enumerate(records):
        if record.code == 0:
            value = record.value.strip().upper()
            flush()
            current = None
            if value == "TABLE":
                following = records[index + 1] if index + 1 < len(records) else None
                in_style_table = bool(following and following.code == 2 and following.value.strip().upper() == "STYLE")
            elif value == "ENDTAB":
                in_style_table = False
            elif value == "STYLE" and in_style_table:
                current = {}
            elif value in {"ENDSEC", "ENTITIES"}:
                in_style_table = False
            continue
        if current is not None:
            current.setdefault(record.code, record.value)
    flush()
    return factors


def _fields(records: Sequence[Any], start: int, end: int) -> dict[int, int]:
    """组码 → 在 ``records`` 里第一次出现的位置（到内嵌多行文字为止）。"""
    positions: dict[int, int] = {}
    for index in range(start + 1, end):
        code = records[index].code
        if code == 101:
            break
        positions.setdefault(code, index)
    return positions


def _set(records: list[Any], positions: Mapping[int, int], code: int, value: float | int) -> None:
    index = positions[code]
    text = str(value) if isinstance(value, int) else format_number(value)
    records[index] = replace(records[index], value=text)


def settle_aligned_texts(
    records: list[Any],
    originals: Mapping[int, str],
    plain_text: Callable[[str], str],
    settings: FitSettings | None = None,
) -> list[dict[str, Any]]:
    """Turn translated ALIGNED/FIT single-line text that CAD would squeeze too hard into plain text.

    ``originals`` maps the ordinal of each translated TEXT/ATTRIB entity to its source text (as for
    :func:`core.cad_layout.fit_translated_texts`, which runs next and now fits the converted ones).
    Edits ``records`` in place (only group 72, the alignment point and, for FIT, group 41; the
    number of records stays the same) and returns one ``{"entity", "source", "translation", "to"}``
    per converted entity, ``to`` being ``"left"`` or ``"center"``.
    """
    if not originals:
        return []
    settings = (settings or FitSettings()).normalized()
    style_factors: dict[str, float] | None = None
    changed: list[dict[str, Any]] = []
    for entity in collect_entities(records, plain_text):
        source = originals.get(entity.entity_no)
        if source is None or entity.entity_type not in {"TEXT", "ATTRIB"} or entity.halign not in {ALIGNED, FIT}:
            continue
        positions = _fields(records, entity.start, entity.end)
        if not {10, 20, 11, 21, 72} <= positions.keys():
            continue
        x1, y1 = parse_float(records[positions[10]].value), parse_float(records[positions[20]].value)
        x2, y2 = parse_float(records[positions[11]].value), parse_float(records[positions[21]].value)
        span = math.hypot(x2 - x1, y2 - y1)
        if span <= 0:
            continue
        width_factor = entity.width_factor
        if entity.halign == FIT:
            # 「布满」存的宽度比例是 CAD 为原文算出来的，自然宽度按样式的算。
            if style_factors is None:
                style_factors = _style_width_factors(records)
            style = records[positions[7]].value.strip().upper() if 7 in positions else "STANDARD"
            width_factor = style_factors.get(style, 1.0)
        natural = estimate_text_width(entity.text, entity.height, width_factor, entity.font_class)
        if natural <= 0:
            continue
        ratio = span / natural
        if ratio < settings.default_scale - 1e-9:
            _set(records, positions, 72, 0)
            # 普通左对齐只认第一个点；第二个点也放过去，免得看图软件或垂直对齐码再拿它摆字。
            _set(records, positions, 11, x1)
            _set(records, positions, 21, y1)
            if entity.halign == FIT and 41 in positions:
                _set(records, positions, 41, width_factor)
            to = "left"
        elif entity.halign == ALIGNED and ratio > _GROW_LIMIT:
            _set(records, positions, 72, 1)
            _set(records, positions, 11, (x1 + x2) / 2)
            _set(records, positions, 21, (y1 + y2) / 2)
            to = "center"
        else:
            continue
        changed.append({"entity": entity.entity_no, "source": plain_text(source), "translation": entity.text, "to": to})
    return changed


__all__ = ["ALIGNED", "FIT", "settle_aligned_texts"]
