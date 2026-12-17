"""分栏的多行文字（带「分栏」的 MTEXT）：双语时英文另起一段排在中文后面的空处；存老版本 DWG 前拆栏。

图纸里的「设计说明」常是一段很长的多行文字，设成几栏（AutoCAD 的「分栏」），一栏写满了
接着往右边下一栏写。天正导出的说明更是好几段这样的文字首尾相接，铺满整张图：

* 双语时译文以前接在中文最后、同一段文字里，跟着往下一栏流，流进的地方正是下一段
  说明的位置，英文压在别人的中文上，看起来像夹在中间换行翻译；
* 转换工具从 DXF 往 2018 以前的格式（2007、2010、2013 都试过）存分栏文字时会截掉一大段，
  没动过的原图也一样（写完读回核对的保底见 ``core.cad_translation``）。

这里两件事：

1. 双语（原文在上）时中文这段一个字不动，英文单独写成新的多行文字，排在中文后面：先是
   中文最后一栏剩下的地方，再往右是这段文字自己后面几栏的位置；下面和右边有别的文字、
   线（图框、表格）挡着的地方不用。放不下就按缩字设置一档档缩小英文；缩到最小还放不下
   的，同一个图框里的几段按顺序放到图框外的空地上，新开一块「设计说明英文译文」，每段
   英文前标对应的中文（只打印图框内时这块打不出来，报告里写明）；标题和「对应中文」都是
   中文后面跟一遍译文语言（:class:`OutsideLabels`）。图框四边都没有空地才不写进图纸，
   整段列进报告。都不盖到别的字。
2. 存 2018 以前的 DWG 时，按原图里存着的分栏（AutoCAD 当初排好的每栏各是哪些字）把分栏
   文字拆成每栏一段普通多行文字，放在各栏原来的位置：老格式里普通多行文字不会丢字。

没有字体文件可量，栏里能排几行按 :mod:`core.cad_layout` 的字宽估算；同一张图里只用了一栏
的分栏文字记着自己实际多高，拿它们校准估算。
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.formats.cad.cad_source_shrink import MIN_TRANSLATION_RATIO, SOURCE_TIERS
from core.formats.cad.cad_geometry import (
    MTEXT_CHUNK_TOKEN_RE,
    MTEXT_LINE_SPACING,
    MTEXT_TOKEN_RE,
    TextEntity,
    collect_entities,
    entity_ranges,
    extract_geometry,
    format_number,
    mtext_paragraphs,
    parse_float,
    parse_int,
    text_box,
    to_local,
    wrap_lines,
)
from core.drawing import FitSettings

# 中文最后一行和英文第一行之间空多少（按中文字高）。
_GAP = 0.5
# 离下面挡着的文字、线至少留多少（按英文字高）。
_PAD = 0.5
# 估算校准系数的范围：一行能排几个字按「字宽 × 系数」算。
_CALIBRATION_RANGE = (0.6, 1.1)
# 多行文字的内容超过 250 个字符时分成几条组码 3，最后一条是组码 1。
_CHUNK = 250
# 原位放不下、改放到图框外的英文：离图框和别的东西至少多远，上下两排之间空多少（按英文字高）。
_OUTSIDE_GAP = 6.0
# 图框外那一块的标题比正文大多少。
_TITLE_FACTOR = 1.5
# 图框外那一块最多排多少栏（一段话比一栏还高时排不下，不往下找）。
_OUTSIDE_COLUMNS = 64
# 每段英文开头标的「对应中文」取中文开头几个字。
_EXCERPT = 12
# 中文条目号：「一、」「6.4.1」「（3）」「(3)」「15、」。
_ITEM_NUMBER_RE = re.compile(
    r"^\s*(（\s*\d+\s*）|\(\s*\d+\s*\)|[一二三四五六七八九十百]+、|\d+(?:\.\d+)*(?=[、.．\s]|$))"
)
# 图框外那一块找空地时挨个试图框四边的顺序，CAD 设置里可以改（「图框外放置顺序」）。
# 默认先放下边，再右、左、上（maple 2026-12-04）。
OUTSIDE_SIDES = ("below", "right", "left", "above")


def outside_order(value: object) -> tuple[str, ...]:
    """设置里存的图框外放置顺序（``"below,right,left,above"``，或一串边）→ 四边都在、不重复的顺序。

    认不出的边丢掉，重复的只留第一次，没写到的边按默认顺序补在后面。
    """
    parts = value.split(",") if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else []
    order: list[str] = []
    for part in parts:
        side = str(part).strip().lower()
        if side in OUTSIDE_SIDES and side not in order:
            order.append(side)
    return (*order, *(side for side in OUTSIDE_SIDES if side not in order))


# 不按坐标点算占地方的实体：文字另按估算的框算；构造线（无限长）不算。
_POINT_SKIP = frozenset({"TEXT", "MTEXT", "ATTRIB", "ATTDEF", "SEQEND", "VIEWPORT", "XLINE", "RAY"})
# 这些组码是方向、相对位置（向量），不是图上的点。填充的第一个 10/20 是标高点（0,0）。
_VECTOR_CODES: dict[str, frozenset[int]] = {
    "HATCH": frozenset({11}),
    "ELLIPSE": frozenset({11}),
    "SPLINE": frozenset({12, 13}),
    "MLINE": frozenset({12, 13}),
    "IMAGE": frozenset({11, 12, 14}),
    "WIPEOUT": frozenset({11, 12, 14}),
    "TOLERANCE": frozenset({11}),
    "MULTILEADER": frozenset({11, 13, 14, 15, 16, 17, 18}),
    "MLEADER": frozenset({11, 13, 14, 15, 16, 17, 18}),
}


@dataclass(frozen=True)
class MTextColumns:
    """多行文字的分栏设置（DXF 里 ``101 Embedded Object`` 后面那一组）。"""

    kind: int  # 1 静态分栏（栏高固定）、2 动态分栏
    count: int
    width: float  # 每栏宽
    gutter: float  # 栏间距
    height: float  # 栏高
    extents_height: float  # AutoCAD 上次排好时实际用了多高（只用了一栏时就是这段文字的高）
    extents_width: float = 0.0  # AutoCAD 上次排好时实际用了多宽（101 Embedded Object 组码 42）


@dataclass(frozen=True)
class OutsideLabels:
    """图框外那一块的标题、每段开头「对应中文」的标注：中文一半，译文语言一半（maple 2026-12-04）。

    ``title_foreign`` / ``reference_foreign`` 为空时只标中文（译文本身是中文，或没翻成）。
    """

    title: str = "设计说明英文译文"
    reference: str = "对应中文"
    title_foreign: str = ""
    reference_foreign: str = ""

    def heading(self) -> str:
        """标题行：``设计说明英文译文 English Translation of Design Notes``。"""
        return f"{self.title} {self.title_foreign}".strip()

    def tag(self) -> str:
        """每段开头标注的名字：``对应中文 Chinese ref.``。"""
        return f"{self.reference} {self.reference_foreign}".strip()


@dataclass(frozen=True)
class ColumnTranslation:
    """一段改成双语的分栏多行文字：中文不动，英文等排版时单独排（见 :func:`place_column_translations`）。"""

    english: str  # 译文内容，带原来的格式代码
    source: str  # 原文纯文字（报告用）
    translation: str  # 译文纯文字（报告用）


def mtext_columns(body: Sequence[Any]) -> MTextColumns | None:
    """``body`` 是一段 MTEXT 的记录（不含开头的 0 记录）；不分栏时返回 None。"""
    seen = False
    fields: dict[int, str] = {}
    for record in body:
        if record.code == 101:
            seen = True
            continue
        if not seen:
            continue
        if record.code >= 1000:
            break
        fields.setdefault(record.code, record.value)
    if not seen:
        return None
    kind, count, width = parse_int(fields.get(71)), parse_int(fields.get(72)), parse_float(fields.get(44))
    if kind not in {1, 2} or count < 1 or width <= 0:
        return None
    return MTextColumns(
        kind,
        count,
        width,
        parse_float(fields.get(45)),
        parse_float(fields.get(41)),
        parse_float(fields.get(43)),
        parse_float(fields.get(42)),
    )


def is_placeable_column_mtext(
    columns: MTextColumns | None,
    *,
    container_kind: str,
    rotation_deg: float,
    attachment_point: int,
) -> bool:
    """判断一段 MTEXT 是否会被 :func:`place_column_translations` 接管排布。

    与 :func:`_column_texts` 保持同一口径：仅模型/图纸空间（``SPACE``）、近水平（``≤ 0.1°``）、
    栏高 ``> 0`` 且左上对齐（``71=1``）的分栏文字才会由分栏引擎处理；其余（如 AutoCAD 常见的
    单栏动态自动高度 ``71=2, 72=1, 41=0.0``、块内、旋转或非左上对齐 MTEXT）交过去会被静默丢弃。
    """
    if columns is None or getattr(columns, "height", 0.0) <= 0.0:
        return False
    if container_kind != "SPACE":
        return False
    if min(rotation_deg % 360.0, 360.0 - rotation_deg % 360.0) > 0.1:
        return False
    return attachment_point == 1


def _main_fields(body: Sequence[Any]) -> dict[int, str]:
    fields: dict[int, str] = {}
    for record in body:
        if record.code == 101 or record.code >= 1000:
            break
        if record.code not in {1, 3}:
            fields.setdefault(record.code, record.value)
    return fields


def _main_raw(body: Sequence[Any]) -> str:
    parts: list[str] = []
    for record in body:
        if record.code == 101 or record.code >= 1000:
            break
        if record.code in {1, 3}:
            parts.append(record.value)
    return "".join(parts)


def _line_spacing(fields: Mapping[int, str]) -> float:
    factor = parse_float(fields.get(44), 1.0)
    return factor if 0.25 <= factor <= 4.0 else 1.0


def _lines(paragraphs: Sequence[tuple[float, str]], height: float, wrap: float, font: str, calibration: float) -> list[float]:
    """按宽度换行后每一行的字高；``calibration`` 乘在字宽上（小于 1：一行能排更多字）。"""
    lines: list[float] = []
    for factor, text in paragraphs:
        line_height = height * factor
        count, _width = wrap_lines(text, line_height * calibration, wrap, font)
        lines.extend([line_height] * count)
    return lines


def _stack(lines: Sequence[float], spacing: float) -> float:
    if not lines:
        return 0.0
    return lines[0] + MTEXT_LINE_SPACING * spacing * sum(lines[1:])


def _flow_end(lines: Sequence[float], spacing: float, capacity: float, count: int) -> tuple[int, float]:
    """一栏一栏往下排：``(最后一栏的序号, 最后一栏用了多高)``。最后一栏放不下就接着往下长。"""
    column, used = 0, 0.0
    for line in lines:
        step = line if used == 0 else MTEXT_LINE_SPACING * spacing * line
        if used > 0 and used + step > capacity + 1e-6 and column < count - 1:
            column, used = column + 1, line
        else:
            used += step
    return column, used


@dataclass
class _ColumnText:
    """图上一段分栏多行文字：位置、分栏、按栏排好的中文占了哪些地方。"""

    entity: TextEntity
    columns: MTextColumns
    left: float
    top: float
    spacing: float
    paragraphs: list[tuple[float, str]]
    end_column: int = 0
    end_used: float = 0.0
    raw: str = ""

    def column_left(self, index: int) -> float:
        return self.left + index * (self.columns.width + self.columns.gutter)

    def boxes(self) -> list[tuple[float, float, float, float]]:
        """中文占的地方：每栏一个 ``(左, 右, 下, 上)``。"""
        out = []
        for index in range(self.end_column + 1):
            used = self.columns.height if index < self.end_column else self.end_used
            left = self.column_left(index)
            out.append((left, left + self.columns.width, self.top - used, self.top))
        return out


def _calibration(texts: Sequence[_ColumnText]) -> float:
    """同一张图里只用了一栏的分栏文字记着自己实际多高：挑一个系数，让估出的高度最接近。"""
    samples = [
        text for text in texts
        if 0 < text.columns.extents_height < 0.98 * text.columns.height and text.paragraphs
    ]
    if not samples:
        return 1.0
    best, best_error = 1.0, math.inf
    low, high = _CALIBRATION_RANGE
    steps = round((high - low) / 0.02)
    for step in range(steps + 1):
        factor = round(low + step * 0.02, 2)
        error = 0.0
        for text in samples:
            estimate = _stack(
                _lines(text.paragraphs, text.entity.height, text.columns.width, text.entity.font_class, factor),
                text.spacing,
            )
            error += abs(estimate - text.columns.extents_height) / text.columns.extents_height
        if error < best_error - 1e-9:
            best, best_error = factor, error
    return best


def _column_texts(
    records: Sequence[Any], entities: Sequence[TextEntity], plain_text: Callable[[str], str],
) -> dict[int, _ColumnText]:
    """模型空间、图纸空间里不旋转、左上对齐的分栏多行文字，按实体序号。"""
    out: dict[int, _ColumnText] = {}
    for entity in entities:
        if entity.entity_type != "MTEXT" or entity.container[0] != "SPACE":
            continue
        body = records[entity.start + 1:entity.end]
        columns = mtext_columns(body)
        fields = _main_fields(body)
        if not is_placeable_column_mtext(
            columns,
            container_kind=entity.container[0],
            rotation_deg=entity.rotation,
            attachment_point=parse_int(fields.get(71), 1),
        ):
            continue
        assert columns is not None
        raw = _main_raw(body)
        paragraphs = mtext_paragraphs(raw, entity.height)
        out[entity.entity_no] = _ColumnText(
            entity, columns, entity.anchor_x, entity.anchor_y, _line_spacing(fields), paragraphs, raw=raw,
        )
    return out


def _locate_ends(texts: Mapping[int, _ColumnText], calibration: float) -> None:
    for text in texts.values():
        _locate_end(text, calibration)


def _locate_end(text: _ColumnText, calibration: float, scale: float = 1.0) -> None:
    """中文排到哪一栏、那一栏用了多高。``scale``：中文按这个比例缩小之后（``text.entity`` 已是缩后的字高）。"""
    columns = text.columns
    if 0 < columns.extents_height < 0.98 * columns.height:
        # 只用了一栏：AutoCAD 记着实际多高，不用估。缩小后一行能排更多字，实际只会更矮，按比例算偏保守。
        text.end_column, text.end_used = 0, columns.extents_height * scale
        return
    # 末尾的空行看不见，不算占地方：英文接在最后一行字后面（奥特佳水图第 3 段末尾有 12 个
    # 空行，以前当成字算，那一栏下面的空地少算了约六分之一栏）。
    paragraphs = _visible_paragraphs(text.paragraphs)
    lines = _lines(paragraphs, text.entity.height, columns.width, text.entity.font_class, calibration)
    text.end_column, text.end_used = _flow_end(lines, text.spacing, columns.height, columns.count)


def _scaled_text(text: _ColumnText, scale: float, calibration: float) -> _ColumnText:
    """中文缩到 ``scale`` 之后的样子（顶边、分栏都不变，字小了排得更短）。"""
    out = replace(text, entity=replace(text.entity, height=text.entity.height * scale))
    _locate_end(out, calibration, scale)
    return out


# 中文内容里写死的字高（``\H2.5;``，不带 x）：只改整段字高缩不动它，这样的不缩中文。
_ABSOLUTE_HEIGHT_RE = re.compile(r"\\H(?![0-9.]*x)[0-9.]+;")


def _write_mtext_height(records: list[Any], start: int, end: int, height: float) -> str | None:
    """改多行文字的字高（组码 40，内嵌对象之前那一条），返回原值。"""
    for index in range(start + 1, end):
        record = records[index]
        if record.code == 101:
            break
        if record.code == 40:
            records[index] = replace(record, value=format_number(height))
            return record.value
    return None


def _visible_paragraphs(paragraphs: Sequence[tuple[float, str]]) -> list[tuple[float, str]]:
    """去掉末尾只有空白的段落。"""
    end = len(paragraphs)
    while end and not paragraphs[end - 1][1].strip():
        end -= 1
    return list(paragraphs[:end])


def _top_paragraphs(raw: str) -> list[str]:
    """按不在大括号里的 ``\\P`` 把内容切成段落（各段自己的格式代码跟着走）。"""
    cuts: list[tuple[int, int]] = []
    depth = 0
    for match in MTEXT_TOKEN_RE.finditer(raw):
        if match.group("open") is not None:
            depth += 1
        elif match.group("close") is not None:
            depth = max(0, depth - 1)
        elif match.group("para") is not None and depth == 0:
            cuts.append(match.span())
    parts: list[str] = []
    position = 0
    for start, end in cuts:
        parts.append(raw[position:start])
        position = end
    parts.append(raw[position:])
    return parts


def _english_paragraphs(raw: str, height: float) -> list[tuple[str, float, str]]:
    """英文按段：``(段落内容, 字高倍数, 纯文字)``；中文里给表格留的一串空行，英文里只留一行。"""
    out: list[tuple[str, float, str]] = []
    for part in _top_paragraphs(raw):
        factor, text = mtext_paragraphs(part, height)[0]
        if not text.strip() and (not out or not out[-1][2].strip()):
            continue
        out.append((part, factor, text))
    while out and not out[-1][2].strip():
        out.pop()
    return out


@dataclass
class _Slot:
    left: float
    top: float
    bottom: float

    @property
    def capacity(self) -> float:
        return max(0.0, self.top - self.bottom)


def _segments_in(segments: Sequence[tuple[float, float, float, float]], left: float, right: float, top: float) -> list[float]:
    """``[left, right]`` 范围内、``top`` 以下的线挡在哪些高度（横线是它自己，竖线是它的上端）。"""
    found: list[float] = []
    for x1, y1, x2, y2 in segments:
        horizontal = abs(y1 - y2) <= 1e-6 * max(abs(x2 - x1), 1.0)
        vertical = not horizontal and abs(x1 - x2) <= 1e-6 * max(abs(y2 - y1), 1.0)
        if horizontal and min(x1, x2) < right and max(x1, x2) > left and y1 < top:
            found.append(y1)
        elif vertical and left < x1 < right and min(y1, y2) < top:
            found.append(min(top, max(y1, y2)))
    return found


def _slots(
    text: _ColumnText,
    obstacles: Sequence[tuple[float, float, float, float]],
    segments: Sequence[tuple[float, float, float, float]],
    *,
    avoid: bool,
) -> list[_Slot]:
    """英文能排的地方：中文最后一栏剩下的，再往右是这段文字自己后面几栏的位置。

    ``avoid`` 时每一块往下到第一个挡着的文字或线为止（被挡住顶的那栏不用）；栏下面没有
    东西挡着时到栏底为止。
    """
    columns = text.columns
    bottom = text.top - columns.height
    gap = _GAP * text.entity.height
    starts = [(text.end_column, text.top - text.end_used - gap)]
    starts.extend((index, text.top) for index in range(text.end_column + 1, columns.count))
    slots: list[_Slot] = []
    for index, top in starts:
        left = text.column_left(index)
        right = left + columns.width
        if not avoid:
            slots.append(_Slot(left, top, bottom if index < columns.count - 1 else -math.inf))
            continue
        limits: list[float] = []
        blocked = False
        for box_left, box_right, box_bottom, box_top in obstacles:
            if box_right <= left or box_left >= right:
                continue
            if box_bottom < top < box_top:
                blocked = True
                break
            if box_top <= top:
                limits.append(box_top)
        if blocked:
            continue
        limits.extend(_segments_in(segments, left, right, top))
        slots.append(_Slot(left, top, max(limits) if limits else bottom))
    return slots


def _fill(
    paragraphs: Sequence[tuple[str, float, str]],
    slots: Sequence[_Slot],
    *,
    height: float,
    wrap: float,
    font: str,
    spacing: float,
    pad: float,
) -> list[tuple[_Slot, list[str]]] | None:
    """按段往各块里排：一段放不下就整段挪到下一块。都放下了返回每块排了哪几段，否则 None。"""
    placed: list[tuple[_Slot, list[str]]] = []
    index, used, current = 0, 0.0, []
    pitch = MTEXT_LINE_SPACING * spacing
    for part, factor, text in paragraphs:
        line = height * factor
        count, _width = wrap_lines(text, line, wrap, font)
        while True:
            if index >= len(slots):
                return None
            capacity = slots[index].capacity - pad
            need = (line + pitch * line * (count - 1)) if used == 0 else pitch * line * count
            if used + need <= capacity + 1e-6:
                current.append(part)
                used += need
                break
            if current:
                placed.append((slots[index], current))
            index, used, current = index + 1, 0.0, []
    if current:
        placed.append((slots[index], current))
    return placed


def _text_records(template: Any, raw: str) -> list[Any]:
    chunks: list[str] = []
    current = ""
    for token in MTEXT_CHUNK_TOKEN_RE.findall(raw):
        if current and len(current) + len(token) > _CHUNK:
            chunks.append(current)
            current = ""
        current += token
    chunks.append(current)
    code_text = template.code_text or ""

    def record(code: int, value: str) -> Any:
        return replace(template, code=code, value=value, code_text=str(code).rjust(len(code_text)) if code_text else str(code))

    return [record(3, chunk) for chunk in chunks[:-1]] + [record(1, chunks[-1])]


def plain_mtext(
    entity: Sequence[Any],
    *,
    raw: str,
    x: float,
    y: float,
    width: float,
    height: float | None,
    handle: str | None,
    keep_handle: bool,
) -> list[Any]:
    """照着一段多行文字（``entity`` 含 0 记录）做一段不分栏的：左上对齐放在 ``(x, y)``，换行宽 ``width``。

    ``keep_handle`` 时是原来那段改过来（句柄、扩展数据都留着）；否则是新的一段：换句柄，
    去掉反应器、扩展字典和扩展数据（那些属于原来那段）。
    """
    from core.formats.cad.cad_writeback import _strip_owned_extras

    head, body = entity[0], list(entity[1:])
    if not keep_handle:
        head = replace(head)
        body = _strip_owned_extras(body)
    # 分栏的那一组（101 起到扩展数据前）整个不要；扩展数据（1000 起）留在最后。
    main: list[Any] = []
    extras: list[Any] = []
    in_columns = False
    for record in body:
        if record.code >= 1000:
            extras.append(record)
            continue
        if record.code == 101:
            in_columns = True
            continue
        if in_columns:
            continue
        main.append(record)
    template = next((record for record in main if record.code in {1, 3}), None)
    out: list[Any] = []
    texts_written = False
    for record in main:
        code = record.code
        if code in {1, 3}:
            if not texts_written and template is not None:
                out.extend(_text_records(template, raw))
                texts_written = True
            continue
        if code == 5:
            if keep_handle:
                out.append(record)
            elif handle is not None:
                out.append(replace(record, value=handle))
            continue
        if code == 46:
            # 原来的栏高：不分栏以后这段文字按内容自己长高。
            continue
        if code == 10:
            record = replace(record, value=format_number(x))
        elif code == 20:
            record = replace(record, value=format_number(y))
        elif code == 40 and height is not None:
            record = replace(record, value=format_number(height))
        elif code == 41:
            record = replace(record, value=format_number(width))
        elif code == 71:
            record = replace(record, value="1".rjust(len(record.value)))
        out.append(record)
    return [head, *out, *extras]


_Box = tuple[float, float, float, float]  # (左, 右, 下, 上)


def _world_box(entity: TextEntity) -> _Box:
    """文字大约占的地方，图纸坐标。斜着写的按它转过去以后的外框算。"""
    box = text_box(entity)
    if min(entity.rotation % 360.0, 360.0 - entity.rotation % 360.0) <= 0.1:
        return box.left, box.right, box.bottom, box.top
    corners = [to_local(x, y, -entity.rotation) for x in (box.left, box.right) for y in (box.bottom, box.top)]
    xs = [x for x, _y in corners]
    ys = [y for _x, y in corners]
    return min(xs), max(xs), min(ys), max(ys)


def _union(boxes: Sequence[_Box]) -> _Box:
    return (
        min(box[0] for box in boxes), max(box[1] for box in boxes),
        min(box[2] for box in boxes), max(box[3] for box in boxes),
    )


def _straight_lines(
    segments: Sequence[tuple[float, float, float, float]], tolerance: float,
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """横线、竖线各一组 ``(位置, 起, 止)``；同一条线上首尾相接的几段（多段线中间的顶点）连成一条。"""
    horizontal: list[tuple[float, float, float]] = []
    vertical: list[tuple[float, float, float]] = []
    for x1, y1, x2, y2 in segments:
        if abs(y1 - y2) <= 1e-6 * max(abs(x2 - x1), 1.0):
            horizontal.append((y1, min(x1, x2), max(x1, x2)))
        elif abs(x1 - x2) <= 1e-6 * max(abs(y2 - y1), 1.0):
            vertical.append((x1, min(y1, y2), max(y1, y2)))

    def merge(lines: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
        merged: list[tuple[float, float, float]] = []
        for position, low, high in sorted(lines):
            if merged and abs(merged[-1][0] - position) <= tolerance and low <= merged[-1][2] + tolerance:
                last = merged[-1]
                merged[-1] = (last[0], last[1], max(last[2], high))
            else:
                merged.append((position, low, high))
        return merged

    return merge(horizontal), merge(vertical)


def _frame_around(
    box: _Box,
    horizontal: Sequence[tuple[float, float, float]],
    vertical: Sequence[tuple[float, float, float]],
    tolerance: float,
) -> _Box | None:
    """把 ``box`` 围在里面的最大的线框（图框外框），没有返回 None。

    上下两条横线一样长、两头各有一条竖线连着才算一个框。
    """
    left, right, bottom, top = box

    def covers(low: float, high: float, start: float, end: float) -> bool:
        return low <= start + tolerance and high >= end - tolerance

    tops = [line for line in horizontal if line[0] >= top - tolerance and covers(line[1], line[2], left, right)]
    bottoms = [line for line in horizontal if line[0] <= bottom + tolerance and covers(line[1], line[2], left, right)]
    best: _Box | None = None
    for top_y, top_low, top_high in tops:
        for bottom_y, bottom_low, bottom_high in bottoms:
            if abs(top_low - bottom_low) > tolerance or abs(top_high - bottom_high) > tolerance:
                continue
            frame_left, frame_right = max(top_low, bottom_low), min(top_high, bottom_high)
            sides = [
                any(
                    abs(x - edge) <= tolerance and covers(low, high, bottom_y, top_y)
                    for x, low, high in vertical
                )
                for edge in (frame_left, frame_right)
            ]
            if not all(sides):
                continue
            area = (frame_right - frame_left) * (top_y - bottom_y)
            if best is None or area > (best[1] - best[0]) * (best[3] - best[2]):
                best = (frame_left, frame_right, bottom_y, top_y)
    return best


def _entity_points(records: Sequence[Any]) -> dict[str, list[tuple[float, float]]]:
    """模型空间、图纸空间里除文字以外各种实体的坐标点（填充、标注、图块插入点、虚线……）。

    线和圆弧另有 :func:`core.cad_layout._geometry` 算成线段；这里多看一眼它没算的（虚线、
    点划线不算格线，填充、标注、样条线它不看），挑图框外的空白时宁可多躲。
    """
    out: dict[str, list[tuple[float, float]]] = {}
    section = ""
    for start, end in entity_ranges(records):
        kind = records[start].value.strip().upper()
        body = records[start + 1:end]
        if kind == "SECTION":
            section = next((record.value.strip().upper() for record in body if record.code == 2), "")
            continue
        if kind == "ENDSEC":
            section = ""
            continue
        if section != "ENTITIES" or kind in _POINT_SKIP:
            continue
        space = "0"
        vectors = _VECTOR_CODES.get(kind, frozenset())
        xs: dict[int, float] = {}
        points: list[tuple[float, float]] = []
        major: tuple[float, float] | None = None
        for record in body:
            code = record.code
            if code >= 1000:
                break
            if code == 67:
                space = "1" if record.value.strip() == "1" else "0"
            elif 10 <= code <= 18:
                xs[code] = parse_float(record.value)
            elif 20 <= code <= 28 and code - 10 in xs:
                point = (xs.pop(code - 10), parse_float(record.value))
                if kind == "ELLIPSE" and code == 21:
                    major = point
                elif code - 10 not in vectors:
                    points.append(point)
        if kind == "HATCH" and points:
            points = points[1:]
        if kind == "ELLIPSE" and major is not None and points:
            # 椭圆：中心加减长轴（11/21 是长轴端点相对中心的向量）。
            radius = math.hypot(*major)
            cx, cy = points[0]
            points = [(cx - radius, cy - radius), (cx + radius, cy + radius)]
        out.setdefault(space, []).extend(points)
    return out


def _reference(source: str, labels: OutsideLabels | None = None) -> str:
    """英文那段对应的中文：``【对应中文 Chinese ref.：开头几个字 ～ 最后一条的条目号】``。

    用「～」不用「至」：中文、外文读者都看得懂。
    """
    tag = (labels or OutsideLabels()).tag()
    paragraphs = [line for line in source.split("\n") if line.strip()]
    if not paragraphs:
        return ""
    # 「设   计   说   明」这种字间空格去掉，别的空白并成一个。
    first = re.sub(r"(?<=[^\x00-\x7f])\s+(?=[^\x00-\x7f])", "", " ".join(paragraphs[0].split()))
    excerpt = first if len(first) <= _EXCERPT else first[:_EXCERPT] + "…"
    last = ""
    for line in reversed(paragraphs[1:]):
        match = _ITEM_NUMBER_RE.match(line)
        if match:
            last = re.sub(r"\s+", "", match.group(1)).rstrip("、.．")
            break
    return f"【{tag}：{excerpt} ～ {last}】" if last else f"【{tag}：{excerpt}】"


def _literal(text: str) -> str:
    """纯文字放进多行文字内容：反斜杠、大括号转义。"""
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


@dataclass
class _Unfit:
    """原位放不下的一段：改放到图框外。"""

    number: int
    entity: TextEntity
    text: _ColumnText
    item: ColumnTranslation
    english: list[tuple[str, float, str]]


def _free(region: _Box, occupied: Sequence[_Box]) -> bool:
    left, right, bottom, top = region
    return not any(
        box[0] <= right and box[1] >= left and box[2] <= top and box[3] >= bottom for box in occupied
    )


def _place_outside(
    group: Sequence[_Unfit],
    anchor: _Box,
    occupied: Sequence[_Box],
    *,
    scale: float,
    labels: OutsideLabels,
    encode: Callable[[str], str],
    sides: Sequence[str] = OUTSIDE_SIDES,
) -> tuple[str, list[tuple[float, float, list[str]]], float, _Box] | None:
    """图框外找一块空地把这几段英文按顺序排进去：``(哪一边, [(左, 上, 各段内容)], 字高, 占的地方)``。

    每段英文前标一行对应的中文，最上面一行标题。栏宽、栏间距、栏高照第一段的分栏，一排
    最多排图框那么宽，多了往下再起一排。四边都没有空地返回 None。
    """
    first = group[0]
    columns = first.text.columns
    height = first.entity.height * scale
    width, gutter, column_height = columns.width, columns.gutter, columns.height
    title = labels.heading()
    paragraphs: list[tuple[str, float, str]] = [
        (f"{{\\H{_TITLE_FACTOR:g}x;{encode(_literal(title))}}}", _TITLE_FACTOR, title),
    ]
    for unfit in group:
        reference = _reference(unfit.item.source, labels)
        paragraphs.append(("", 1.0, ""))
        if reference:
            paragraphs.append((encode(_literal(reference)), 1.0, reference))
        ratio = unfit.entity.height / first.entity.height if first.entity.height > 0 else 1.0
        for part, factor, plain in unfit.english:
            if abs(ratio - 1.0) > 1e-6:
                part = f"{{\\H{ratio:g}x;{part}}}"
            paragraphs.append((part, factor * ratio, plain))
    slots = [_Slot(float(index), 0.0, -column_height) for index in range(_OUTSIDE_COLUMNS)]
    placement = _fill(
        paragraphs, slots, height=height, wrap=width, font=first.entity.font_class,
        spacing=first.text.spacing, pad=0.0,
    )
    if not placement:
        return None
    gap = _OUTSIDE_GAP * height
    anchor_left, anchor_right, anchor_bottom, anchor_top = anchor
    per_row = max(1, int((anchor_right - anchor_left + gutter) // (width + gutter)))
    count = len(placement)
    rows = math.ceil(count / per_row)
    block_width = min(count, per_row) * (width + gutter) - gutter
    block_height = rows * column_height + (rows - 1) * gap
    corners = {
        "right": (anchor_right + gap, anchor_top),
        "above": (anchor_left, anchor_top + gap + block_height),
        "below": (anchor_left, anchor_bottom - gap),
        "left": (anchor_left - gap - block_width, anchor_top),
    }
    for side in sides:
        left, top = corners[side]
        margin = gap / 2
        region = (left - margin, left + block_width + margin, top - block_height - margin, top + margin)
        if not _free(region, occupied):
            continue
        pieces = []
        for index, (_slot, parts) in enumerate(placement):
            row, column = divmod(index, per_row)
            pieces.append((left + column * (width + gutter), top - row * (column_height + gap), parts))
        return side, pieces, height, (left, left + block_width, top - block_height, top)
    return None


def _swap_boxes(
    obstacles: dict[str, list[tuple[int, _Box]]], space: str, number: int, text: _ColumnText,
    texts: dict[int, _ColumnText],
) -> None:
    """换成缩放后（或恢复原样）的中文：别的段躲的是它现在占的地方。"""
    texts[number] = text
    obstacles[space] = [item for item in obstacles.get(space, []) if item[0] != number]
    obstacles[space].extend((number, box) for box in text.boxes())


def _english_heights(
    height: float, source_scale: float, bilingual_scale: float, settings: FitSettings | None, *, shrink: bool,
) -> list[float]:
    """英文从大到小试的字高。``shrink``：不小于（缩后）中文的 6 成，也不小于最小比例。"""
    tiers = [bilingual_scale]
    if settings is not None:
        normal = settings.normalized()
        tiers += [tier for tier in normal.tiers() if tier < bilingual_scale - 1e-9]
    if not shrink or settings is None:
        return [height * tier for tier in tiers]
    floor = max(MIN_TRANSLATION_RATIO * source_scale, settings.normalized().min_scale) * height
    out = [height * source_scale * tier for tier in tiers]
    return [value for value in out if value >= floor - 1e-9]


def _fit_english(
    text: _ColumnText,
    entity: TextEntity,
    english: Sequence[tuple[str, float, str]],
    others: Sequence[_Box],
    lines: Sequence[tuple[float, float, float, float]],
    heights: Sequence[float],
    *,
    avoid: bool,
) -> tuple[list[tuple[_Slot, list[str]]], float] | None:
    """英文按 ``heights`` 一档档试着排进中文后面的空处：``(怎么排, 字高)``，都不行 None。"""
    slots = _slots(text, others, lines, avoid=avoid)
    for height in heights:
        placement = _fill(
            english, slots, height=height, wrap=text.columns.width, font=entity.font_class,
            spacing=text.spacing, pad=_PAD * height if avoid else 0.0,
        )
        if placement is not None:
            return placement, height
    return None


def _choose_column_scales(
    pending: Mapping[int, ColumnTranslation],
    texts: Mapping[int, _ColumnText],
    by_number: Mapping[int, TextEntity],
    obstacles: Mapping[str, Sequence[tuple[int, _Box]]],
    segments: Mapping[tuple[str, str], Sequence[tuple[float, float, float, float]]],
    *,
    bilingual_scale: float,
    settings: FitSettings,
    calibration: float,
) -> dict[int, float]:
    """每段说明中文要缩到哪一档（不用缩、缩到底也不行的不在里面）；同一组取最小的一档。"""
    chosen: dict[int, float] = {}
    fits: set[int] = set()
    groups: dict[tuple[Any, ...], list[int]] = {}
    for number in sorted(pending):
        text, entity = texts.get(number), by_number.get(number)
        if text is None or entity is None:
            continue
        english = _english_paragraphs(pending[number].english, entity.height)
        if not english:
            continue
        space = entity.container[1]
        key = (space, round(entity.height, 3), round(text.columns.width, 3))
        groups.setdefault(key, []).append(number)
        others = [box for owner, box in obstacles.get(space, []) if owner != number]
        lines = segments.get(("SPACE", space), [])

        def fit(trial: _ColumnText, scale: float, entity: TextEntity = entity,
                english: list[tuple[str, float, str]] = english, others: list[_Box] = others,
                lines: Sequence[tuple[float, float, float, float]] = lines) -> bool:
            heights = _english_heights(entity.height, scale, bilingual_scale, settings, shrink=True)
            return _fit_english(trial, entity, english, others, lines, heights, avoid=True) is not None

        if fit(text, 1.0):
            fits.add(number)
            continue
        if _ABSOLUTE_HEIGHT_RE.search(text.raw):
            continue
        for scale in SOURCE_TIERS:
            if fit(_scaled_text(text, scale, calibration), scale):
                chosen[number] = scale
                break
    out: dict[int, float] = {}
    for members in groups.values():
        scales = [chosen[number] for number in members if number in chosen]
        if not scales:
            continue
        scale = min(scales)
        # 同一组在原位的（本来就放得下的也算）都用这一档，字一样大。
        for number in members:
            if (number in chosen or number in fits) and not _ABSOLUTE_HEIGHT_RE.search(texts[number].raw):
                out[number] = scale
    return out


def place_column_translations(
    records: list[Any],
    pending: Mapping[int, ColumnTranslation],
    plain_text: Callable[[str], str],
    *,
    bilingual_scale: float,
    settings: FitSettings | None,
    new_handle: Callable[[], str | None],
    marker: Callable[[Any], list[Any]],
    unresolved: list[dict[str, Any]],
    outside: list[dict[str, Any]] | None = None,
    labels: OutsideLabels | Callable[[], OutsideLabels] | None = None,
    encode: Callable[[str], str] = lambda text: text,
    sides: Sequence[str] = OUTSIDE_SIDES,
    shrink_source: bool = False,
    mark_scaled: Callable[[Any, str], list[Any]] | None = None,
    scaled: list[dict[str, Any]] | None = None,
) -> tuple[int, int]:
    """把改成双语的分栏多行文字的英文排上去：``(新增的段数, 缩小了英文的条数)``。

    ``pending``：实体序号 → 它的英文。``settings`` 为 None（「排版调整」关着）时英文按双语
    字号接着往后面几栏排，不躲别的字、不缩小。

    缩到最小比例仍放不下的，同一个图框里的几段按顺序一起放到图框外的空地上，新开一块
    （标题、每段英文前的对应中文按 ``labels`` 标；传函数时真要往图框外放才调用一次，
    译文语言那半可能要问模型），记进 ``outside``
    （``{"source", "translation", "entity", "side", "title"}``，``title`` 是中文标题）。
    图框四边按 ``sides`` 的顺序挨个试（见 :func:`outside_order`），都没有空地的不写，记进
    ``unresolved``（``{"source", "translation", "entity", "omitted": True}``）。``encode`` 把标题、对应中文这些纯文字转成多行文字内容（老版本 DXF
    里汉字要写成 ``\\U+XXXX``）。

    ``shrink_source``（要 ``settings``）：先后顺序按 maple 2026-12-04 定的——英文先缩到中文的
    6 成为止；还放不下，中文按 90/80/70/60% 一档档缩（英文跟着缩、不小于缩后中文的 6 成，
    也不小于最小比例）；仍放不下才挪到图框外，中文不动。同一组说明（同一空间、同字高、同栏宽）
    在原位的用同一个比例。缩过的中文记进 ``scaled``（``{"source", "scale"}``），
    ``mark_scaled(中文第一条记录, 原字高的 JSON)`` 给它加标记，再翻一次时恢复。
    """
    if not pending:
        return 0, 0
    entities = collect_entities(records, plain_text)
    by_number = {entity.entity_no: entity for entity in entities}
    texts = _column_texts(records, entities, plain_text)
    calibration = _calibration(list(texts.values()))
    _locate_ends(texts, calibration)
    geometry = extract_geometry(records)
    segments = geometry[0]
    # 挡着英文的：别的文字（分栏文字按它中文实际占的各栏），已经排上去的英文。
    obstacles: dict[str, list[tuple[int, _Box]]] = {}
    for entity in entities:
        if entity.container[0] != "SPACE":
            continue
        if entity.entity_no in texts:
            boxes = texts[entity.entity_no].boxes()
        else:
            boxes = [_world_box(entity)]
        obstacles.setdefault(entity.container[1], []).extend((entity.entity_no, box) for box in boxes)

    additions: list[tuple[int, list[list[Any]]]] = []
    unfit: list[_Unfit] = []
    added = fitted = 0
    shrink = shrink_source and settings is not None
    # 中文缩放比例：先每段各自试出要缩到哪一档，同一组取最小的一档。
    source_scales: dict[int, float] = {}
    originals = dict(texts)
    if shrink:
        assert settings is not None
        source_scales = _choose_column_scales(
            pending, texts, by_number, obstacles, segments,
            bilingual_scale=bilingual_scale, settings=settings, calibration=calibration,
        )
        for number, scale in source_scales.items():
            _swap_boxes(obstacles, by_number[number].container[1], number, _scaled_text(texts[number], scale, calibration), texts)
    for number in sorted(pending):
        item = pending[number]
        text = texts.get(number)
        entity = by_number.get(number)
        if text is None or entity is None:
            continue
        space = entity.container[1]
        others = [box for owner, box in obstacles.get(space, []) if owner != number]
        lines = segments.get(("SPACE", space), [])
        english = _english_paragraphs(item.english, entity.height)
        if not english:
            continue
        source_scale = source_scales.get(number, 1.0)
        found = None
        if shrink:
            # 定好的比例在前面几段的英文排上去以后可能不够：再往下试，到底仍不行才挪到图框外。
            for scale in [source_scale, *(tier for tier in SOURCE_TIERS if tier < source_scale - 1e-9)]:
                trial = texts[number] if scale == source_scale else _scaled_text(originals[number], scale, calibration)
                found = _fit_english(
                    trial, entity, english, others, lines,
                    _english_heights(entity.height, scale, bilingual_scale, settings, shrink=True), avoid=True,
                )
                if found is not None:
                    if scale != source_scale:
                        texts[number] = trial
                        source_scale = scale
                    break
            if found is None:
                source_scale = 1.0
        else:
            found = _fit_english(
                text, entity, english, others, lines,
                _english_heights(entity.height, 1.0, bilingual_scale, settings, shrink=False),
                avoid=settings is not None,
            )
        if found is None:
            if number in source_scales:
                # 缩中文也放不下：中文不动，整段挪到图框外。
                _swap_boxes(obstacles, space, number, originals[number], texts)
            unfit.append(_Unfit(number, entity, texts[number], item, english))
            continue
        placement, height = found
        text = texts[number]
        if height < entity.height * bilingual_scale - 1e-9:
            fitted += 1
        source_entity = records[entity.start:entity.end]
        tail: list[Any] = []
        if source_scale < 1.0:
            original = _write_mtext_height(records, entity.start, entity.end, entity.height * source_scale)
            if scaled is not None:
                scaled.append({"source": item.source, "scale": source_scale})
            if mark_scaled is not None and original is not None:
                tail = mark_scaled(records[entity.start], json.dumps({"40": original}))
        pieces: list[list[Any]] = []
        for slot, parts in placement:
            piece = plain_mtext(
                source_entity, raw="\\P".join(parts), x=slot.left, y=slot.top,
                width=text.columns.width, height=height, handle=new_handle(), keep_handle=False,
            )
            pieces.append([*piece, *marker(piece[0])])
            used = _stack(
                _lines(mtext_paragraphs("\\P".join(parts), height), height, text.columns.width, entity.font_class, 1.0),
                text.spacing,
            )
            obstacles.setdefault(space, []).append(
                (-1, (slot.left, slot.left + text.columns.width, slot.top - used, slot.top)),
            )
        # 标记接在中文这段的末尾（扩展数据），英文各段跟在后面。
        additions.append((entity.end, [tail, *pieces] if tail else pieces))
        added += len(pieces)
    if unfit:
        added += _place_unfit(
            records, unfit, segments, geometry[1], obstacles, additions,
            scale=bilingual_scale, new_handle=new_handle, marker=marker,
            unresolved=unresolved, outside=outside, labels=labels, encode=encode, sides=sides,
        )
    # 从后往前插：前面实体的位置不受影响。
    for end, pieces in sorted(additions, key=lambda item: item[0], reverse=True):
        records[end:end] = [record for piece in pieces for record in piece]
    return added, fitted


def _place_unfit(
    records: Sequence[Any],
    unfit: Sequence[_Unfit],
    segments: Mapping[tuple[str, str], Sequence[tuple[float, float, float, float]]],
    curves: Mapping[tuple[str, str], Sequence[tuple[float, float, float, float]]],
    obstacles: Mapping[str, Sequence[tuple[int, _Box]]],
    additions: list[tuple[int, list[list[Any]]]],
    *,
    scale: float,
    new_handle: Callable[[], str | None],
    marker: Callable[[Any], list[Any]],
    unresolved: list[dict[str, Any]],
    outside: list[dict[str, Any]] | None,
    labels: OutsideLabels | Callable[[], OutsideLabels] | None,
    encode: Callable[[str], str],
    sides: Sequence[str],
) -> int:
    """原位放不下的几段：按所在图框分组，各组放到自己图框外的空地上。返回新增了几段文字。"""
    points = _entity_points(records) if outside is not None else {}
    groups: dict[tuple[str, _Box | None], list[_Unfit]] = {}
    anchors: dict[tuple[str, _Box | None], _Box] = {}
    for item in unfit:
        space = item.entity.container[1]
        box = _union(item.text.boxes())
        if outside is None:
            frame = None
        else:
            tolerance = 1e-3 * max(box[1] - box[0], box[3] - box[2], 1.0)
            horizontal, vertical = _straight_lines(segments.get(("SPACE", space), []), tolerance)
            frame = _frame_around(box, horizontal, vertical, tolerance)
        key = (space, frame)
        groups.setdefault(key, []).append(item)
        anchors[key] = frame if frame is not None else _union([anchors.get(key, box), box])
    added = 0
    placed_blocks: dict[str, list[_Box]] = {}
    resolved: list[OutsideLabels] = []

    def current_labels() -> OutsideLabels:
        if not resolved:
            resolved.append((labels() if callable(labels) else labels) or OutsideLabels())
        return resolved[0]

    for (space, frame), members in groups.items():
        # 按读的顺序：从左往右一栏栏，同一栏里从上往下。
        members = sorted(members, key=lambda item: (round(item.text.left, 3), -item.text.top))
        result = None
        if outside is not None:
            occupied: list[_Box] = [box for _owner, box in obstacles.get(space, [])]
            for source in (segments, curves):
                occupied.extend(
                    (min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2))
                    for x1, y1, x2, y2 in source.get(("SPACE", space), [])
                )
            occupied.extend((x, x, y, y) for x, y in points.get(space, []))
            occupied.extend(placed_blocks.get(space, []))
            result = _place_outside(
                members, anchors[(space, frame)], occupied, scale=scale, labels=current_labels(),
                encode=encode, sides=outside_order(sides),
            )
        if result is None:
            unresolved.extend(
                {"source": item.item.source, "translation": item.item.translation, "entity": item.number, "omitted": True}
                for item in members
            )
            continue
        side, columns, height, block = result
        placed_blocks.setdefault(space, []).append(block)
        template = records[members[0].entity.start:members[0].entity.end]
        width = members[0].text.columns.width
        pieces: list[list[Any]] = []
        for left, top, parts in columns:
            piece = plain_mtext(
                template, raw="\\P".join(parts), x=left, y=top, width=width, height=height,
                handle=new_handle(), keep_handle=False,
            )
            pieces.append([*piece, *marker(piece[0])])
        additions.append((max(item.entity.end for item in members), pieces))
        added += len(pieces)
        if outside is not None:
            outside.extend(
                {
                    "source": item.item.source, "translation": item.item.translation,
                    "entity": item.number, "side": side, "title": current_labels().title,
                }
                for item in members
            )
    return added


def column_mtext_count(records: Sequence[Any]) -> int:
    """图里有几段分了不止一栏的多行文字（存老版本前要不要拆栏）。"""
    count = 0
    for start, end in entity_ranges(records):
        if records[start].value.strip().upper() != "MTEXT":
            continue
        columns = mtext_columns(records[start + 1:end])
        if columns is not None and columns.count > 1:
            count += 1
    return count


def split_columns(
    records: list[Any],
    parts: Mapping[str, Sequence[tuple[float, float, str]]],
    plain_text: Callable[[str], str],
    *,
    new_handle: Callable[[], str | None],
) -> tuple[int, int]:
    """按原图存着的分栏把分栏多行文字拆成每栏一段：``(拆了几段文字, 新增了几段)``。

    ``parts``：句柄 → 各栏 ``(x, y, 内容)``（从原图的 2007 格式读出来，AutoCAD 当初排好的）。
    只拆内容和原图一字不差的（双语时中文这段不动，正好对得上）；对不上的不拆，存老版本
    丢了字时由写完读回的核对改存 2018。
    """
    split = added = 0
    for start, end in reversed(entity_ranges(records)):
        if records[start].value.strip().upper() != "MTEXT":
            continue
        body = records[start + 1:end]
        columns = mtext_columns(body)
        if columns is None:
            continue
        handle = next((record.value.strip().upper() for record in body if record.code == 5), "")
        pieces = parts.get(handle)
        if not pieces:
            continue
        joined = "".join("".join(plain_text(raw).split()) for _x, _y, raw in pieces)
        if joined != "".join(plain_text(_main_raw(body)).split()):
            continue
        entity = records[start:end]
        new: list[Any] = []
        for number, (x, y, raw) in enumerate(pieces):
            new.extend(plain_mtext(
                entity, raw=raw, x=x, y=y, width=columns.width, height=None,
                handle=None if number == 0 else new_handle(), keep_handle=number == 0,
            ))
        records[start:end] = new
        split += 1
        added += len(pieces) - 1
    return split, added
