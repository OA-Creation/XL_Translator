"""CAD 共用几何、字体宽度估算、DXF 实体与 MTEXT 原语。

从 ``core/cad_layout.py`` 与 ``core/cad_bilingual_v3.py`` 抽出的零依赖纯几何底座，
供各 CAD 排版与写回模块统一 import 公开名使用，不包含排版策略与设置。
"""
from __future__ import annotations

import bisect
import math
import re
import unicodedata
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.formats.cad.cad_single_line import escape_single_line
from core.drawing.fit import (
    pick_scale as pick_scale,
    scale_parts as scale_parts,
    scale_splits as scale_splits,
)

# 单个字符的前进宽度，单位是「字高 × 宽度比例」。
# SHX：GBCBIG 等大字体的汉字约 0.73，SIMPLEX/gbenor 等西文平均约 0.59（用
#「设备基坑：」「坑底标高」两处量得），这里各取略宽的值。
# TrueType：宋体/黑体汉字按满宽 1.0；西文逐字查下面的 Arial 宽度表。
_SHX_METRICS = {"wide": 0.75, "narrow": 0.6, "space": 0.5}
_TTF_METRICS = {"wide": 1.0}
_TTF_SUFFIXES = (".ttf", ".ttc", ".otf")
# simplex.shx / romans.shx（译文样式 XLT_TRANSLATION 用的就是 simplex）是 Hershey 单线字体，
# 逐字宽度可查：下面是 Hershey「futural」（即 simplex）每个 ASCII 字符的前进宽度，单位是
# 大写字母高 21 的字体单位，AutoCAD 的字高就是这个 21。法文等西文平均每字约 0.8 字高，
# 比上面 SHX 通用系数的 0.6 宽三成：2026-10-14 在 AutoCAD 2026 里量「Salle de réception」
# 「Local de distribution électrique」，实际宽与本表相差不到 6%。
_HERSHEY_FONTS = frozenset({"simplex", "romans"})
# 字宽和 simplex 差不多的常见 SHX 字体（AutoCAD 存下的实际宽度是本表的 0.85–1.05 倍，是通用系数 0.6 的
# 1.2–1.5 倍）：txt、各种 GOST 字体、roman 系列。
_HERSHEY_LIKE_RE = re.compile(r"(?:mono)?txt|(?:cs_)?gost.*|rom(?:and|anc|ant|rust|us).*")
_HERSHEY_UNITS = 21.0
_HERSHEY_WIDTHS = dict(zip(
    " !\"#$%&'()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]^_`abcdefghijklmnopqrstuvwxyz{|}~",
    (
        16, 10, 16, 21, 20, 24, 26, 10, 14, 14, 16, 26, 8, 26, 8, 22, 20, 20, 20, 20, 20, 20, 20, 20, 20, 20,
        8, 8, 24, 26, 24, 18, 27, 18, 21, 21, 21, 19, 18, 21, 22, 8, 16, 21, 17, 24, 22, 22, 21, 22, 21, 20, 16,
        22, 18, 24, 20, 18, 20, 14, 14, 14, 16, 18, 8, 19, 19, 18, 19, 18, 12, 19, 19, 8, 10, 17, 8, 30, 19, 19,
        19, 19, 13, 17, 12, 19, 16, 22, 17, 16, 17, 14, 8, 14, 24,
    ),
    strict=True,
))
# 表里没有的字符：弯引号、长破折号按对应的直写法，其余（œ、°、€ 等）按小写 o 的宽度。
_HERSHEY_ALIASES = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u00a0": " "}
_HERSHEY_DEFAULT = 19

# Arial 每个 ASCII 字符的前进宽度（千分之一 em）。AutoCAD 的字高是大写字母高，Arial 大写高 716：
# 以前按平均 0.56 个字高算，图纸里 AutoCAD 存下的实际宽度（MTEXT 组码 42）是它的 1.2–1.6 倍，译文
# 因此压到原文上。Calibri、GOST 一类比 Arial 窄 5%–20%，乘 0.95 取中。
_ARIAL_CAP = 716.0 / 0.95
_ARIAL_WIDTHS = dict(zip(
    map(chr, range(32, 127)),
    (
        278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556, 556,
        556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722,
        278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278,
        469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333,
        500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
    ),
    strict=True,
))


# 收缩后与相邻文字之间留的空隙（按原字高 × 原宽度比例计）。
PAD_EM = 0.3

SINGLE_LINE_TYPES = frozenset({"TEXT", "ATTRIB"})
_NEIGHBOR_TYPES = frozenset({"TEXT", "ATTRIB", "MTEXT"})
# 一个容器里最多认这么多条线（成千上万次插入同一个图块时不至于拖慢）。
_MAX_SEGMENTS = 200000
# POLYLINE 的 70 组码：1 闭合；8/16/64 是三维多段线、网格，不是平面上的框。
POLYLINE_NOT_FLAT = 8 | 16 | 64
# AutoCAD 的 %%c（直径）%%d（度）%%p（正负）各显示成一个字符，%%u/%%o 只是下划线/上划线开关。
_PERCENT_SYMBOL_RE = re.compile(r"%%[cdpCDP]")
_PERCENT_TOGGLE_RE = re.compile(r"%%[uoUO]")
MTEXT_LINE_SPACING = 1.67
# 引线肩线离块属性最多这么远（按字高计）才算这段文字的肩线。
_SHOULDER_GAP = 1.0
# 西文下伸笔画（p、g、q）在基线以下的深度，按字高计：simplex 是 7/21。
DESCENDER = 0.33
_DESCENDER_CHARS = frozenset("gjpqyçÇ,;()[]{}|_")
# 自动换行按估算宽度算，单词不能从中间断开，宁可多算一点。
WRAP_SLACK = 1.08
MTEXT_TOKEN_RE = re.compile(
    r"(?P<para>\\P)"
    r"|\\H(?P<height>[0-9.]+)(?P<rel>[xX]?);"
    r"|\\[fFwWcCaAtTqQsSp][^;]*;"
    r"|\\[LlOoKk]"
    r"|\\(?P<escaped>.)"
    r"|(?P<open>\{)|(?P<close>\})"
    r"|(?P<text>[^\\{}]+)",
    re.S,
)
# 多行文字的内容超过 250 个字符时分成几条组码 3，最后一条是组码 1。
_MTEXT_CHUNK = 250
MTEXT_CHUNK_TOKEN_RE = re.compile(r"\\U\+[0-9A-Fa-f]{4}|\\M\+[1-5][0-9A-Fa-f]{4}|.", re.DOTALL)
# 内容里已经有压窄/放宽的格式码时不再整段压窄（会被里面的码盖掉，估算也对不上）。
MTEXT_WIDTH_CODE_RE = re.compile(r"\\[wW]")

Segment = tuple[float, float, float, float]


@dataclass(frozen=True)
class TextBox:
    entity_no: int
    left: float
    right: float
    bottom: float
    top: float


@dataclass
class TextEntity:
    entity_no: int
    start: int
    end: int
    entity_type: str
    container: tuple[str, str]
    rotation: float
    anchor_x: float
    anchor_y: float
    height: float
    width_factor: float
    halign: int
    valign: int
    font_class: str
    text: str
    ref_width: float = 0.0


def parse_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _display_text(text: str) -> str:
    text = _PERCENT_TOGGLE_RE.sub("", text)
    text = _PERCENT_SYMBOL_RE.sub("x", text)
    return text.replace("%%%", "%")


def _hershey_ems(char: str) -> float:
    char = _HERSHEY_ALIASES.get(char, char)
    width = _HERSHEY_WIDTHS.get(char)
    if width is None:
        # 带重音的字母（é、à、ç）和不带的同宽。
        base = unicodedata.normalize("NFD", char)[:1]
        width = _HERSHEY_WIDTHS.get(base, _HERSHEY_DEFAULT)
    return width / _HERSHEY_UNITS


def _arial_ems(char: str) -> float:
    char = _HERSHEY_ALIASES.get(char, char)
    width = _ARIAL_WIDTHS.get(char) or _ARIAL_WIDTHS.get(unicodedata.normalize("NFD", char)[:1])
    if width is None:
        # 俄文、希腊文等：大写、小写各取 Arial 俄文字母的平均宽；阿拉伯字母连写，窄一些。
        width = 430 if unicodedata.bidirectional(char) == "AL" else 730 if char.isupper() else 580
    return width / _ARIAL_CAP


def estimate_text_width(text: str, height: float, width_factor: float, font_class: str = "shx") -> float:
    """Rough rendered width of one line of CAD text in drawing units."""
    metrics = _TTF_METRICS if font_class == "ttf" else _SHX_METRICS
    ems = 0.0
    for char in _display_text(text):
        if font_class == "hershey" and unicodedata.east_asian_width(char) not in {"W", "F"}:
            if not unicodedata.combining(char):
                ems += _hershey_ems(char)
            continue
        if font_class == "ttf" and unicodedata.east_asian_width(char) not in {"W", "F"}:
            if not unicodedata.combining(char):
                ems += _arial_ems(char)
            continue
        if char == " ":
            ems += metrics["space"]
        elif unicodedata.east_asian_width(char) in {"W", "F"}:
            ems += metrics["wide"]
        elif not unicodedata.combining(char):
            ems += metrics["narrow"]
    return ems * abs(height) * abs(width_factor)


def read_style_fonts(records: Sequence[Any]) -> dict[str, str]:
    """``STYLE`` 表：样式名（大写）→ 字体类型 ``shx`` / ``ttf``。"""
    fonts: dict[str, str] = {}
    in_style_table = False
    current: dict[int, str] | None = None

    def flush() -> None:
        if current is not None and 2 in current:
            font = current.get(3, "").strip().lower()
            if font.endswith(_TTF_SUFFIXES):
                fonts[current[2].strip().upper()] = "ttf"
            elif (stem := font.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].removesuffix(".shx")) in _HERSHEY_FONTS or (
                _HERSHEY_LIKE_RE.fullmatch(stem)
            ):
                fonts[current[2].strip().upper()] = "hershey"
            else:
                fonts[current[2].strip().upper()] = "shx"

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
            continue
        if current is not None and record.code in {2, 3} and record.code not in current:
            current[record.code] = record.value
    flush()
    return fonts


def entity_ranges(records: Sequence[Any]) -> list[tuple[int, int]]:
    starts = [index for index, record in enumerate(records) if record.code == 0]
    starts.append(len(records))
    return list(zip(starts, starts[1:]))


def collect_entities(
    records: Sequence[Any], plain_text: Callable[[str], str],
) -> list[TextEntity]:
    fonts = read_style_fonts(records)
    entities: list[TextEntity] = []
    block = ""
    for entity_no, (start, end) in enumerate(entity_ranges(records)):
        if start >= end:
            continue
        entity_type = records[start].value.strip().upper()
        if entity_type == "BLOCK":
            block = next((r.value.strip().upper() for r in records[start + 1:end] if r.code == 2), "")
            continue
        if entity_type == "ENDBLK":
            block = ""
            continue
        if entity_type not in _NEIGHBOR_TYPES:
            continue
        fields: dict[int, str] = {}
        text_parts: list[str] = []
        for record in records[start + 1:end]:
            if record.code == 101:
                # ATTRIB 里内嵌的多行文字对象自带一套坐标与字高，到这里为止。
                break
            if record.code in {1, 3}:
                if entity_type == "MTEXT" or record.code == 1:
                    text_parts.append(record.value)
                continue
            fields.setdefault(record.code, record.value)
        raw = "".join(text_parts)
        text = plain_text(escape_single_line(raw) if entity_type == "TEXT" else raw)
        if not text:
            continue
        height = parse_float(fields.get(40), 0.0)
        if height <= 0:
            continue
        if block:
            container = ("BLOCK", block)
        else:
            container = ("SPACE", "1" if str(fields.get(67, "0")).strip() == "1" else "0")
        if entity_type == "MTEXT":
            if 11 in fields or 21 in fields:
                rotation = math.degrees(math.atan2(parse_float(fields.get(21)), parse_float(fields.get(11), 1.0)))
            else:
                rotation = parse_float(fields.get(50))
            anchor_x, anchor_y = parse_float(fields.get(10)), parse_float(fields.get(20))
            attachment = parse_int(fields.get(71), 1)
            halign = {1: 0, 2: 1, 3: 2, 4: 0, 5: 1, 6: 2, 7: 0, 8: 1, 9: 2}.get(attachment, 0)
            valign = {1: 3, 2: 3, 3: 3, 4: 2, 5: 2, 6: 2, 7: 1, 8: 1, 9: 1}.get(attachment, 3)
            width_factor = 1.0
            ref_width = parse_float(fields.get(41))
        else:
            rotation = parse_float(fields.get(50))
            halign = parse_int(fields.get(72))
            valign = parse_int(fields.get(74 if entity_type == "ATTRIB" else 73))
            if (halign or valign) and (11 in fields or 21 in fields):
                anchor_x, anchor_y = parse_float(fields.get(11)), parse_float(fields.get(21))
            else:
                anchor_x, anchor_y = parse_float(fields.get(10)), parse_float(fields.get(20))
            width_factor = parse_float(fields.get(41), 1.0) or 1.0
            ref_width = 0.0
        entities.append(
            TextEntity(
                entity_no=entity_no,
                start=start,
                end=end,
                entity_type=entity_type,
                container=container,
                rotation=rotation % 360.0,
                anchor_x=anchor_x,
                anchor_y=anchor_y,
                height=height,
                width_factor=width_factor,
                halign=halign,
                valign=valign,
                font_class=fonts.get(str(fields.get(7, "STANDARD")).strip().upper(), "shx"),
                text=text,
                ref_width=ref_width,
            )
        )
    return entities


def to_local(x: float, y: float, rotation: float) -> tuple[float, float]:
    """A point in a frame rotated by ``rotation`` degrees (that text's baseline runs along +x)."""
    angle = math.radians(rotation)
    cos, sin = math.cos(angle), math.sin(angle)
    return x * cos + y * sin, -x * sin + y * cos


def from_local(lx: float, ly: float, rotation_deg: float) -> tuple[float, float]:
    """将文字局部坐标系 ``(lx, ly)`` 逆旋转回世界坐标 ``(x, y)``。"""
    angle = math.radians(rotation_deg)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    return lx * cos_a - ly * sin_a, lx * sin_a + ly * cos_a


def local_anchor(entity: TextEntity) -> tuple[float, float]:
    """Anchor in a frame rotated so the entity's baseline runs along +x."""
    return to_local(entity.anchor_x, entity.anchor_y, entity.rotation)


def linetypes(records: Sequence[Any]) -> dict[str, str]:
    """``LAYER`` 表：图层名（大写）→ 线型名（大写）。"""
    layers: dict[str, str] = {}
    in_layer_table = False
    current: dict[int, str] | None = None

    def flush() -> None:
        if current is not None and 2 in current:
            layers[current[2].strip().upper()] = current.get(6, "CONTINUOUS").strip().upper()

    for index, record in enumerate(records):
        if record.code == 0:
            value = record.value.strip().upper()
            flush()
            current = None
            if value == "TABLE":
                following = records[index + 1] if index + 1 < len(records) else None
                in_layer_table = bool(following and following.code == 2 and following.value.strip().upper() == "LAYER")
            elif value == "ENDTAB":
                in_layer_table = False
            elif value == "LAYER" and in_layer_table:
                current = {}
            continue
        if current is not None and record.code in {2, 6} and record.code not in current:
            current[record.code] = record.value
    flush()
    return layers


def is_solid_linetype(fields: Mapping[int, str], layers: Mapping[str, str]) -> bool:
    """实线才算格线；点划线（轴线）、虚线这类穿过文字的辅助线不算。"""
    linetype = str(fields.get(6, "BYLAYER")).strip().upper()
    if linetype == "BYLAYER":
        linetype = layers.get(str(fields.get(8, "0")).strip().upper(), "CONTINUOUS")
    return linetype in {"CONTINUOUS", "BYBLOCK", ""}


def arc_chords(cx: float, cy: float, radius: float, start: float, sweep: float) -> list[Segment]:
    """圆弧按每段不超过 22.5° 折成弦（``start``、``sweep`` 为弧度，逆时针为正）。"""
    if radius <= 0 or not sweep:
        return []
    steps = max(2, math.ceil(abs(sweep) / (math.pi / 8)))
    points = [(cx + radius * math.cos(start + sweep * step / steps), cy + radius * math.sin(start + sweep * step / steps))
              for step in range(steps + 1)]
    return [(x1, y1, x2, y2) for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False)]


def bulge_chords(x1: float, y1: float, x2: float, y2: float, bulge: float) -> list[Segment]:
    """多段线上凸度为 ``bulge`` 的一段圆弧折成弦。"""
    chord = math.hypot(x2 - x1, y2 - y1)
    if chord <= 0:
        return []
    # 圆心在弦的左侧（凸度为正时）偏 chord·(1-b²)/(4b) 处；圆心角 4·atan(b)。
    offset = chord * (1 - bulge * bulge) / (4 * bulge)
    cx = (x1 + x2) / 2 - (y2 - y1) / chord * offset
    cy = (y1 + y2) / 2 + (x2 - x1) / chord * offset
    return arc_chords(cx, cy, math.hypot(x1 - cx, y1 - cy), math.atan2(y1 - cy, x1 - cx), 4 * math.atan(bulge))


class Segments:
    """一个容器里的线段 ``(x1, y1, x2, y2)``，紧凑地存成一串双精度数。

    图块一层层展开后，一张大图纸有几百万段；每段存成一个四元组要一百六十多字节，
    这里每段 32 字节。读出来还是同样的四元组、同样的浮点数，用法和列表一样（遍历、
    取长度、切片、追加）。
    """

    __slots__ = ("_values",)

    def __init__(self, segments: Any = ()) -> None:
        self._values = array("d")
        self.extend(segments)

    @property
    def values(self) -> array:
        return self._values

    @classmethod
    def from_values(cls, values: array) -> Segments:
        result = cls()
        result._values = array("d", values)
        return result

    def append(self, segment: Segment) -> None:
        self._values.extend(segment)

    def extend(self, segments: Any) -> None:
        if isinstance(segments, Segments):
            self._values.extend(segments._values)
            return
        for segment in segments:
            self._values.extend(segment)

    def __len__(self) -> int:
        return len(self._values) // 4

    def __iter__(self) -> Any:
        values = iter(self._values)
        return zip(values, values, values, values)

    def __getitem__(self, index: slice) -> Segments:
        if not isinstance(index, slice) or index.step not in (None, 1):
            raise TypeError("Segments only supports contiguous slices")
        start, stop, _step = index.indices(len(self))
        result = Segments()
        result._values = self._values[4 * start:4 * max(start, stop)]
        return result


def line_segments(records: Sequence[Any]) -> dict[tuple[str, str], list[Segment]]:
    """每个容器（模型空间、图纸空间、各个图块）里的直线段，换算到该容器的坐标。"""
    return extract_geometry(records)[0]


def extract_geometry(
    records: Sequence[Any],
) -> tuple[dict[tuple[str, str], list[Segment]], dict[tuple[str, str], list[Segment]]]:
    """每个容器（模型空间、图纸空间、各个图块）里的 ``(直线段, 圆弧折成的弦)``，换算到该容器的坐标。

    LINE、多段线（LWPOLYLINE、旧式 POLYLINE）的直边都算；插入的图块（图框、图签通常是
    一个图块）里的线按插入点、比例、旋转换算出来，算进插入它的容器，图块里再插图块的
    一层层往下找。格子、图框、房间的墙都是这样画出来的。ARC、CIRCLE 和多段线的圆弧段
    （门的开启线、轴号圈）折成弦单独放：它们不当格线，只用来挡住伸过去的译文。

    图纸空间（布局）里的视口显示着模型空间的墙和轴线：这些线按视口比例换算到图纸上、
    裁到视口框以内，也算进视口所在的容器（见 :func:`viewport_segments`）。写在布局里的
    引线标注以前看不到墙，译文一路压过去。
    """
    layers = linetypes(records)
    own: dict[tuple[str, str], list[Segment]] = {}
    own_curves: dict[tuple[str, str], list[Segment]] = {}
    inserts: dict[tuple[str, str], list[tuple[str, float, float, float, float, float]]] = {}
    bases: dict[str, tuple[float, float]] = {}
    viewports: list[tuple[tuple[str, str], Viewport]] = []
    block = ""

    def add_polyline(container: tuple[str, str], points: list[tuple[float, float, float]], closed: bool) -> None:
        # 每个点带着从它出发那条边的凸度：不为 0 是圆弧。
        edges = list(zip(points, points[1:] + (points[:1] if closed else []), strict=False))
        for (x1, y1, bulge), (x2, y2, _next) in edges:
            if (x1, y1) == (x2, y2):
                continue
            if abs(bulge) <= 1e-9:
                own.setdefault(container, []).append((x1, y1, x2, y2))
            else:
                own_curves.setdefault(container, []).extend(bulge_chords(x1, y1, x2, y2, bulge))

    # 旧式 POLYLINE 的顶点是后面一串 VERTEX，到 SEQEND 为止。
    polyline: tuple[tuple[str, str], bool, list[tuple[float, float, float]]] | None = None
    for start, end in entity_ranges(records):
        if start >= end:
            continue
        entity_type = records[start].value.strip().upper()
        body = records[start + 1:end]
        if polyline is not None and entity_type == "VERTEX":
            fields = {record.code: record.value for record in reversed(body)}
            polyline[2].append((parse_float(fields.get(10)), parse_float(fields.get(20)), parse_float(fields.get(42))))
            continue
        if polyline is not None:
            add_polyline(*polyline[:1], polyline[2], polyline[1])
            polyline = None
        if entity_type == "BLOCK":
            fields = {record.code: record.value for record in reversed(body)}
            block = str(fields.get(2, "")).strip().upper()
            bases[block] = (parse_float(fields.get(10)), parse_float(fields.get(20)))
            continue
        if entity_type == "ENDBLK":
            block = ""
            continue
        if entity_type not in {"LINE", "LWPOLYLINE", "POLYLINE", "INSERT", "ARC", "CIRCLE", "VIEWPORT"}:
            continue
        fields: dict[int, str] = {}
        points: list[tuple[float, float, float]] = []
        for record in body:
            if entity_type == "LWPOLYLINE" and record.code == 10:
                points.append((parse_float(record.value), 0.0, 0.0))
            elif entity_type == "LWPOLYLINE" and record.code == 20 and points:
                points[-1] = (points[-1][0], parse_float(record.value), 0.0)
            elif entity_type == "LWPOLYLINE" and record.code == 42 and points:
                points[-1] = (points[-1][0], points[-1][1], parse_float(record.value))
            else:
                fields.setdefault(record.code, record.value)
        if block:
            container = ("BLOCK", block)
        else:
            container = ("SPACE", "1" if str(fields.get(67, "0")).strip() == "1" else "0")
        if entity_type == "VIEWPORT":
            viewport = Viewport.parse(fields)
            if viewport is not None:
                viewports.append((container, viewport))
            continue
        if entity_type == "INSERT":
            name = str(fields.get(2, "")).strip().upper()
            if name:
                inserts.setdefault(container, []).append((
                    name,
                    parse_float(fields.get(10)), parse_float(fields.get(20)),
                    parse_float(fields.get(41), 1.0) or 1.0, parse_float(fields.get(42), 1.0) or 1.0,
                    parse_float(fields.get(50)),
                ))
            continue
        if not is_solid_linetype(fields, layers):
            continue
        flags = parse_int(fields.get(70))
        if entity_type == "LINE":
            x1, y1, x2, y2 = (parse_float(fields.get(code)) for code in (10, 20, 11, 21))
            if (x1, y1) != (x2, y2):
                own.setdefault(container, []).append((x1, y1, x2, y2))
        elif entity_type in {"ARC", "CIRCLE"}:
            cx, cy, radius = parse_float(fields.get(10)), parse_float(fields.get(20)), parse_float(fields.get(40))
            if entity_type == "ARC":
                start = math.radians(parse_float(fields.get(50)))
                sweep = (math.radians(parse_float(fields.get(51))) - start) % (2 * math.pi) or 2 * math.pi
            else:
                start, sweep = 0.0, 2 * math.pi
            chords = arc_chords(cx, cy, radius, start, sweep)
            if parse_float(fields.get(230), 1.0) < 0:
                # 拉伸方向朝 -Z（镜像过的图块里常见）：物体坐标系的 x 轴反向。
                chords = [(-x1, y1, -x2, y2) for x1, y1, x2, y2 in chords]
            own_curves.setdefault(container, []).extend(chords)
        elif entity_type == "LWPOLYLINE":
            add_polyline(container, points, bool(flags & 1))
        elif not flags & POLYLINE_NOT_FLAT:
            polyline = (container, bool(flags & 1), [])

    def resolver(source: dict[tuple[str, str], list[Segment]]) -> dict[tuple[str, str], Segments]:
        resolved: dict[tuple[str, str], Segments] = {}
        in_progress: set[tuple[str, str]] = set()

        def resolve(container: tuple[str, str]) -> Segments:
            if container in resolved:
                return resolved[container]
            if container in in_progress:
                # 图块互相插入：不再往下找。
                return Segments()
            in_progress.add(container)
            result = Segments(source.get(container, []))
            for name, x, y, scale_x, scale_y, rotation in inserts.get(container, []):
                if len(result) >= _MAX_SEGMENTS:
                    break
                base_x, base_y = bases.get(name, (0.0, 0.0))
                angle = math.radians(rotation)
                cos, sin = math.cos(angle), math.sin(angle)

                def place(px: float, py: float) -> tuple[float, float]:
                    sx, sy = (px - base_x) * scale_x, (py - base_y) * scale_y
                    return x + sx * cos - sy * sin, y + sx * sin + sy * cos

                for x1, y1, x2, y2 in resolve(("BLOCK", name))[:_MAX_SEGMENTS - len(result)]:
                    result.append((*place(x1, y1), *place(x2, y2)))
            in_progress.discard(container)
            resolved[container] = result
            return result

        return {container: segments for container in set(source) | set(inserts) if (segments := resolve(container))}

    segments, curves = resolver(own), resolver(own_curves)
    model = ("SPACE", "0")
    for container, viewport in viewports:
        for resolved in (segments, curves):
            shown = viewport_segments(viewport, resolved.get(model, ()))
            if shown:
                merged = Segments(resolved.get(container, ()))
                merged.extend(shown)
                resolved[container] = merged[:_MAX_SEGMENTS]
    # 里面装的是 Segments：用法和 list[Segment] 一样（遍历、长度、切片、追加），只是存得紧凑。
    return segments, curves  # pyright: ignore[reportReturnType]


geometry = extract_geometry


@dataclass(frozen=True)
class Viewport:
    """图纸空间里的一个视口：纸面上的框，和它显示的那块模型空间（只认俯视的）。"""

    center_x: float
    center_y: float
    half_width: float
    half_height: float
    model_x: float
    model_y: float
    scale: float
    twist: float

    @classmethod
    def parse(cls, fields: Mapping[int, str]) -> Viewport | None:
        width, height, view_height = parse_float(fields.get(40)), parse_float(fields.get(41)), parse_float(fields.get(45))
        # 69=1 是布局本身的整页视图，不显示模型；68=0 是关掉的视口。
        if parse_int(fields.get(69), 0) == 1 or parse_int(fields.get(68), 1) == 0:
            return None
        if width <= 0 or height <= 0 or view_height <= 0:
            return None
        # 斜着看（三维视图）的视口，模型线投到纸上不是这样换算，不认。
        direction = (parse_float(fields.get(16)), parse_float(fields.get(26)), parse_float(fields.get(36), 1.0))
        if abs(direction[0]) > 1e-9 or abs(direction[1]) > 1e-9 or direction[2] <= 0:
            return None
        return cls(
            parse_float(fields.get(10)), parse_float(fields.get(20)), width / 2, height / 2,
            parse_float(fields.get(17)) + parse_float(fields.get(12)), parse_float(fields.get(27)) + parse_float(fields.get(22)),
            height / view_height, math.radians(parse_float(fields.get(51))),
        )

    def place(self, x: float, y: float) -> tuple[float, float]:
        dx, dy = (x - self.model_x) * self.scale, (y - self.model_y) * self.scale
        # 视图扭转角是把模型绕视图中心转了这么多再显示。
        cos, sin = math.cos(self.twist), math.sin(self.twist)
        return self.center_x + dx * cos - dy * sin, self.center_y + dx * sin + dy * cos


def clip_segment(segment: Segment, left: float, bottom: float, right: float, top: float) -> Segment | None:
    """线段裁到矩形以内（Liang–Barsky）；完全在外面时返回 None。"""
    x1, y1, x2, y2 = segment
    dx, dy = x2 - x1, y2 - y1
    low, high = 0.0, 1.0
    for p, q in ((-dx, x1 - left), (dx, right - x1), (-dy, y1 - bottom), (dy, top - y1)):
        if abs(p) < 1e-12:
            if q < 0:
                return None
            continue
        t = q / p
        if p < 0:
            low = max(low, t)
        else:
            high = min(high, t)
        if low > high:
            return None
    return x1 + low * dx, y1 + low * dy, x1 + high * dx, y1 + high * dy


def viewport_segments(viewport: Viewport, model: Iterable[Segment]) -> list[Segment]:
    """模型空间的线经过这个视口显示在纸面上的那几段（纸面坐标）。"""
    left, right = viewport.center_x - viewport.half_width, viewport.center_x + viewport.half_width
    bottom, top = viewport.center_y - viewport.half_height, viewport.center_y + viewport.half_height
    out: list[Segment] = []
    for x1, y1, x2, y2 in model:
        clipped = clip_segment((*viewport.place(x1, y1), *viewport.place(x2, y2)), left, bottom, right, top)
        if clipped is not None and (clipped[0], clipped[1]) != (clipped[2], clipped[3]):
            out.append(clipped)
    return out


class ObstacleIndex:
    """一个容器、一个文字方向上的全部实线和弧（斜线、箭头、门的开启弧都在内），按纵向分条。

    译文比原文伸出去的那一段要是会横穿原文没碰到的线，就停在线前面。
    """

    _BUCKETS = 512

    def __init__(self, segments: Sequence[Segment], rotation: float, bottom: float, top: float) -> None:
        self.low = bottom
        self.size = max((top - bottom) / self._BUCKETS, 1e-9)
        # 每条存成一串双精度数（每段 4 个），见 :meth:`segments`；大图纸一组几十万段，存成元组要多占好几倍内存。
        self.buckets: dict[int, array] = {}
        for x1, y1, x2, y2 in segments:
            a, b = to_local(x1, y1, rotation), to_local(x2, y2, rotation)
            first = max(math.floor((min(a[1], b[1]) - self.low) / self.size), 0)
            last = min(math.floor((max(a[1], b[1]) - self.low) / self.size), self._BUCKETS)
            for bucket in range(first, last + 1):
                values = self.buckets.get(bucket)
                if values is None:
                    values = self.buckets[bucket] = array("d")
                values.extend((*a, *b))

    def segments(self, bucket: int) -> Any:
        """这一条里的线段 ``(x1, y1, x2, y2)``，按加入的先后。"""
        values = iter(self.buckets.get(bucket, ()))
        return zip(values, values, values, values)

    def limits(self, band: tuple[float, float], old: tuple[float, float],
               new: tuple[float, float]) -> tuple[float, float]:
        """``(右边界, 左边界)``：在字身 ``band`` 这个高度范围里，原文（``old``）两侧、
        译文（``new``）伸过去会碰到的最近的线。原文本来就碰着的线不算。"""
        right, left = math.inf, -math.inf
        first = max(math.floor((band[0] - self.low) / self.size), 0)
        last = min(math.floor((band[1] - self.low) / self.size), self._BUCKETS)
        seen: set[tuple[float, float, float, float]] = set()
        for bucket in range(first, last + 1):
            for segment in self.segments(bucket):
                if segment in seen:
                    continue
                seen.add(segment)
                ax, ay, bx, by = segment
                if max(ay, by) < band[0] or min(ay, by) > band[1]:
                    continue
                # 线落在这一高度范围里的那一截的横向范围。
                xs = []
                for y in (max(min(ay, by), band[0]), min(max(ay, by), band[1])):
                    xs.append(ax if ay == by else ax + (bx - ax) * (y - ay) / (by - ay))
                if ay == by:
                    xs = [ax, bx]
                low, high = min(xs), max(xs)
                if high >= old[0] and low <= old[1]:
                    continue
                if low >= old[1] and low < new[1]:
                    right = min(right, low)
                elif high <= old[0] and high > new[0]:
                    left = max(left, high)
        return right, left


def _shoulder(
    index: ObstacleIndex, entity: TextEntity, x: float, bottom: float, top: float, old: tuple[float, float],
) -> tuple[float, float, float] | None:
    """块属性下方（底对齐、上标）或上方（顶对齐、下标）紧挨着的引线肩线 ``(左端, 右端, 高度位置)``。

    肩线是一条横线，盖住原文，左对齐的文字插入点在它左端、右对齐的在右端。找不到返回 None。
    """
    height = entity.height
    if entity.halign not in {0, 2}:
        return None
    reach = _SHOULDER_GAP * height
    band = (bottom - reach, bottom + 0.05 * height) if entity.valign in {0, 1} else (top - 0.05 * height, top + reach)
    best: tuple[float, float, float, float] | None = None
    first = max(math.floor((band[0] - index.low) / index.size), 0)
    last = min(math.floor((band[1] - index.low) / index.size), index._BUCKETS)
    for bucket in range(first, last + 1):
        for ax, ay, bx, by in index.segments(bucket):
            if abs(ay - by) > 1e-6 * max(1.0, abs(ax - bx)) or not band[0] <= ay <= band[1]:
                continue
            low, high = min(ax, bx), max(ax, bx)
            if low > old[0] + 0.2 * height or high < old[1] - 0.2 * height:
                continue
            end = high if entity.halign == 2 else low
            if abs(x - end) > 2 * height:
                continue
            distance = abs(ay - (bottom if entity.valign in {0, 1} else top))
            if best is None or distance < best[0]:
                best = (distance, low, high, ay)
    return None if best is None else best[1:]


class CellIndex:
    """一个容器、一个文字方向上的格线（在文字自己的坐标系里只留横平竖直的）。

    竖线按纵向分条、横线按横向分条，条内按位置排好；找一段文字四周最近的格线时只看
    它所在的那一条。
    """

    _BUCKETS = 512

    def __init__(self, segments: Sequence[Segment], rotation: float, extent: tuple[float, float, float, float]) -> None:
        verticals: list[tuple[float, float, float]] = []
        horizontals: list[tuple[float, float, float]] = []
        for x1, y1, x2, y2 in segments:
            (ax, ay), (bx, by) = to_local(x1, y1, rotation), to_local(x2, y2, rotation)
            length = math.hypot(bx - ax, by - ay)
            if abs(ax - bx) <= 1e-6 * length:
                verticals.append(((ax + bx) / 2, min(ay, by), max(ay, by)))
            elif abs(ay - by) <= 1e-6 * length:
                horizontals.append(((ay + by) / 2, min(ax, bx), max(ax, bx)))
        left, right, bottom, top = extent
        self.vertical = self._buckets(verticals, bottom, top)
        self.horizontal = self._buckets(horizontals, left, right)

    def _buckets(self, lines: list[tuple[float, float, float]], low: float, high: float):
        size = max((high - low) / self._BUCKETS, 1e-9)
        buckets: dict[int, list[tuple[float, float, float]]] = {}
        for line in lines:
            _position, start, end = line
            first = max(math.floor((start - low) / size), 0)
            last = min(math.floor((end - low) / size), self._BUCKETS)
            for bucket in range(first, last + 1):
                buckets.setdefault(bucket, []).append(line)
        for lines_in_bucket in buckets.values():
            lines_in_bucket.sort()
        return low, size, buckets, {key: [line[0] for line in value] for key, value in buckets.items()}

    @staticmethod
    def _nearest(index, along: float, span: tuple[float, float], position: float, upward: bool) -> float | None:
        """离 ``position`` 最近、在它 ``upward`` 一侧、并且盖住 ``span`` 的线的位置。"""
        low, size, buckets, positions = index
        bucket = math.floor((along - low) / size)
        lines, keys = buckets.get(bucket, []), positions.get(bucket, [])
        if upward:
            order = range(bisect.bisect_left(keys, position), len(lines))
        else:
            order = range(bisect.bisect_right(keys, position) - 1, -1, -1)
        for number in order:
            line_position, start, end = lines[number]
            if start <= span[0] and end >= span[1]:
                return line_position
        return None

    def cell(self, box: TextBox) -> TextBox | None:
        """原文四周都有格线围着时（表格格子、图签、图框、房间），这个格子的四条边。

        竖线要盖住整行字高，横线要盖住原文中点；穿过原文的线不算（估算宽度留两成余量）。
        """
        height = box.top - box.bottom
        middle_x, middle_y = (box.left + box.right) / 2, (box.bottom + box.top) / 2
        half = (box.right - box.left) / 2 * 0.8
        band = (box.bottom + 0.1 * height, box.top - 0.1 * height)
        right = self._nearest(self.vertical, middle_y, band, middle_x + half, upward=True)
        left = self._nearest(self.vertical, middle_y, band, middle_x - half, upward=False)
        top = self._nearest(self.horizontal, middle_x, (middle_x, middle_x), box.top - 0.1 * height, upward=True)
        bottom = self._nearest(self.horizontal, middle_x, (middle_x, middle_x), box.bottom + 0.1 * height, upward=False)
        if left is None or right is None or bottom is None or top is None:
            return None
        return TextBox(-1, left, right, bottom, top)


def horizontal_span(halign: int, x: float, width: float) -> tuple[float, float]:
    if halign in {1, 4}:
        return x - width / 2, x + width / 2
    if halign == 2:
        return x - width, x
    return x, x + width


def vertical_span(valign: int, y: float, height: float) -> tuple[float, float]:
    if valign == 3:
        return y - height, y
    if valign == 2:
        return y - height / 2, y + height / 2
    return y, y + height


def text_box(entity: TextEntity) -> TextBox:
    x, y = local_anchor(entity)
    if entity.entity_type == "MTEXT":
        # 按宽度（组码 41）在词间换行：比宽度还长的单词 CAD 不断开，照样伸出去。
        paragraphs = [(1.0, line) for line in entity.text.split("\n")] or [(1.0, "")]
        width, total_height = mtext_extent(paragraphs, entity.height, entity.ref_width, entity.font_class)
    else:
        width = estimate_text_width(entity.text, entity.height, entity.width_factor, entity.font_class)
        total_height = entity.height
    left, right = horizontal_span(entity.halign, x, width)
    bottom, top = vertical_span(entity.valign, y, total_height)
    return TextBox(entity.entity_no, left, right, bottom, top)


def format_number(value: float) -> str:
    return format(value, ".12g")


@dataclass
class Limits:
    """译文往两边伸时最先碰到的东西：``right`` / ``left`` 是两侧边界（没有就是正负无穷），
    ``cell`` 是原文四周的格子，``nearby`` 是同一行上下够得着的文字框（折行时用）。"""

    right: float
    left: float
    cell: TextBox | None
    nearby: list[TextBox]
    group: tuple[tuple[str, str], float]


class RoomFinder:
    """一张图里各段文字旁边挡着译文的东西：同一行的别的文字、四周的格线、斜线和弧、引线肩线。

    按（容器、方向）分组建索引；``entities`` 按图里的先后逐个处理时，一组最后一段处理完就把这一组
    的格线、障碍线索引放掉（:meth:`release`）。大图纸几十组、每组几十万条线，全留到最后要多占一两 GB
    内存。放掉的组后面不会再用到，结果不变。
    """

    def __init__(
        self, records: Sequence[Any], entities: Sequence[TextEntity], originals: Mapping[int, str],
        plain_text: Callable[[str], str],
    ) -> None:
        self.entities = entities
        self.originals = originals
        self.plain_text = plain_text
        groups: dict[tuple[tuple[str, str], float], list[TextBox]] = {}
        for entity in entities:
            groups.setdefault((entity.container, round(entity.rotation, 1)), []).append(text_box(entity))
        self.indexes: dict[tuple[tuple[str, str], float], tuple[list[float], list[TextBox], float]] = {}
        for key, boxes in groups.items():
            boxes.sort(key=lambda box: box.bottom)
            tallest = max(box.top - box.bottom for box in boxes)
            self.indexes[key] = ([box.bottom for box in boxes], boxes, tallest)
        self.segments, self.curves = extract_geometry(records)
        self.cell_indexes: dict[tuple[tuple[str, str], float], CellIndex] = {}
        self.obstacle_indexes: dict[tuple[tuple[str, str], float], ObstacleIndex] = {}
        self.by_no = {entity.entity_no: entity for entity in entities}
        self.last_use = {(entity.container, round(entity.rotation, 1)): number for number, entity in enumerate(entities)}

    def release(self, number: int) -> None:
        """开始处理第 ``number`` 段之前：上一段是它那一组的最后一段时，放掉那一组的线索引。"""
        if number:
            previous = self.entities[number - 1]
            done = (previous.container, round(previous.rotation, 1))
            if self.last_use[done] == number - 1:
                self.cell_indexes.pop(done, None)
                self.obstacle_indexes.pop(done, None)

    def original_span(self, neighbor_no: int, box: TextBox) -> tuple[float, float]:
        """邻居也是译文时，它的原文占的横向范围（判断谁本来在哪一边）。"""
        neighbor = self.by_no.get(neighbor_no)
        source = self.originals.get(neighbor_no)
        if neighbor is None or source is None or neighbor.entity_type not in SINGLE_LINE_TYPES:
            return box.left, box.right
        width = estimate_text_width(self.plain_text(source), neighbor.height, neighbor.width_factor, neighbor.font_class)
        return horizontal_span(neighbor.halign, local_anchor(neighbor)[0], width)

    def obstacles(self, entity: TextEntity) -> ObstacleIndex:
        group = (entity.container, round(entity.rotation, 1))
        if group not in self.obstacle_indexes:
            bottoms, boxes, tallest = self.indexes[group]
            self.obstacle_indexes[group] = ObstacleIndex(
                [*self.segments.get(entity.container, ()), *self.curves.get(entity.container, ())], entity.rotation,
                # 上下各多留一个字高：最低、最高那行文字的引线肩线也要找得到（见 _shoulder）。
                bottoms[0] - tallest, max(box.top for box in boxes) + tallest,
            )
        return self.obstacle_indexes[group]

    def cells(self, entity: TextEntity) -> CellIndex:
        group = (entity.container, round(entity.rotation, 1))
        if group not in self.cell_indexes:
            bottoms, boxes, _tallest = self.indexes[group]
            self.cell_indexes[group] = CellIndex(
                self.segments.get(entity.container, ()), entity.rotation,
                (min(box.left for box in boxes), max(box.right for box in boxes), bottoms[0], max(box.top for box in boxes)),
            )
        return self.cell_indexes[group]

    def limits(
        self, entity: TextEntity, x: float, bottom: float, top: float,
        old: tuple[float, float], new: tuple[float, float], *, shoulder: bool,
    ) -> Limits:
        """原文占 ``old``、译文占 ``new``（横向，在文字自己的坐标系里）、字身在 ``bottom``–``top`` 时，
        译文两侧最先碰到的边界。``shoulder`` 为真时也看引线肩线（单行文字）。"""
        old_left, old_right = old
        new_left, new_right = new
        height = entity.height
        old_center = (old_left + old_right) / 2
        group = (entity.container, round(entity.rotation, 1))
        bottoms, boxes, tallest = self.indexes[group]
        lo = bisect.bisect_left(bottoms, bottom - tallest)
        hi = bisect.bisect_right(bottoms, top)
        right_limit = math.inf
        left_limit = -math.inf
        for box in boxes[lo:hi]:
            if box.entity_no == entity.entity_no:
                continue
            overlap = min(top, box.top) - max(bottom, box.bottom)
            if overlap < 0.3 * min(top - bottom, box.top - box.bottom):
                continue
            # 原文本来就压着的（或估算误差内的）不算：只看原文旁边、译文伸过去才碰到的。邻居也是
            # 变长的译文时按它的原文判断左右，两段之间原有的空隙两边各让一半（对方用不完的归这边），
            # 不然两段长译文都把对方当成「本来就压着」，谁也不缩。
            source_left, source_right = self.original_span(box.entity_no, box)
            if source_left >= old_center and source_left > x and box.left < new_right:
                gap = max(source_left - old_right, 0.0)
                share = max(gap / 2, gap - max(source_left - box.left, 0.0))
                right_limit = min(right_limit, old_right + share)
            elif source_right <= old_center and source_right < x and box.right > new_left:
                gap = max(old_left - source_right, 0.0)
                share = max(gap / 2, gap - max(box.right - source_right, 0.0))
                left_limit = max(left_limit, old_left - share)
        # 原文四周有格线围着（表格格子、图签、图框内框、房间的墙），译文也不越过这些线。
        cell = self.cells(entity).cell(TextBox(entity.entity_no, old_left, old_right, bottom, top))
        if cell is not None:
            if new_right > cell.right:
                right_limit = min(right_limit, cell.right)
            if new_left < cell.left:
                left_limit = max(left_limit, cell.left)
        # 格子以外的线也挡着：入口箭头、门的开启弧、斜线，原文没碰到，译文伸过去就会横穿。
        obstacles = self.obstacles(entity)
        line_right, line_left = obstacles.limits(
            (bottom + 0.15 * height, top - 0.15 * height), (old_left, old_right), (new_left, new_right),
        )
        right_limit, left_limit = min(right_limit, line_right), max(left_limit, line_left)
        if shoulder:
            # 写在一条横线上方或下方、一端对齐横线端点的文字：引线标注（块属性写在引线肩线上）、
            # 带下划线的视图标题（反馈 #23）。译文不越过横线两端。
            line = _shoulder(obstacles, entity, x, bottom, top, (old_left, old_right))
            if line is not None:
                if new_left < line[0]:
                    left_limit = max(left_limit, line[0])
                if new_right > line[1]:
                    right_limit = min(right_limit, line[1])
        return Limits(right_limit, left_limit, cell, boxes[lo:hi], group)


def allowed_width(halign: int, x: float, limits: Limits) -> float:
    """按对齐方式，插入点 ``x`` 两侧的边界给这段文字留出的宽度（不受限时是无穷大）。"""
    if halign in {1, 4}:
        return 2 * min(limits.right - x, x - limits.left)
    if halign == 2:
        return x - limits.left
    return limits.right - x


def write_size(records: list[Any], start: int, end: int, height: float, width_factor: float) -> None:
    height_index: int | None = None
    width_index: int | None = None
    for index in range(start + 1, end):
        code = records[index].code
        if code == 101:
            break
        if code == 40 and height_index is None:
            height_index = index
        elif code == 41 and width_index is None:
            width_index = index
    if height_index is None:
        return
    records[height_index] = replace(records[height_index], value=format_number(height))
    if width_index is not None:
        records[width_index] = replace(records[width_index], value=format_number(width_factor))
        return
    template = records[height_index]
    code_text = "41".rjust(len(template.code_text)) if template.code_text else "41"
    records.insert(
        height_index + 1,
        replace(template, code=41, value=format_number(width_factor), code_text=code_text),
    )


def has_descender(text: str) -> bool:
    return any(char in _DESCENDER_CHARS for char in text)


def table_block_names(records: Sequence[Any]) -> set[str]:
    """ACAD_TABLE 显示用的匿名图块名（大写）。AcDbTable 部分里的组码 2 是长文字分段，不算。"""
    names: set[str] = set()
    for start, end in entity_ranges(records):
        if records[start].value.strip().upper() != "ACAD_TABLE":
            continue
        for record in records[start + 1:end]:
            if record.code == 100 and record.value.strip() == "AcDbTable":
                break
            if record.code == 2:
                names.add(record.value.strip().upper())
                break
    return names


def mtext_paragraphs(raw: str, height: float) -> list[tuple[float, str]]:
    """多行文字按 ``\\P`` 分段：``[(这一段的字高倍数, 段落文字)]``。

    字高倍数取这一段里文字用到的最大字高（``\\H0.8x;`` 相对、``\\H120;`` 绝对），
    大括号里设的字高出了括号就恢复。
    """
    paragraphs: list[tuple[float, str]] = []
    stack: list[float] = []
    factor = 1.0
    line_factor = 0.0
    parts: list[str] = []
    for match in MTEXT_TOKEN_RE.finditer(raw):
        if match.group("para") is not None:
            paragraphs.append((line_factor or factor, "".join(parts)))
            parts, line_factor = [], 0.0
        elif match.group("height") is not None:
            value = parse_float(match.group("height"), 1.0)
            if value > 0:
                factor = factor * value if match.group("rel") else (value / height if height > 0 else 1.0)
        elif match.group("open") is not None:
            stack.append(factor)
        elif match.group("close") is not None:
            factor = stack.pop() if stack else factor
        else:
            text = match.group("text") if match.group("text") is not None else match.group("escaped")
            if text is not None:
                parts.append(text)
                if text.strip():
                    line_factor = max(line_factor, factor)
    paragraphs.append((line_factor or factor, "".join(parts)))
    return paragraphs


def _wrap_tokens(text: str) -> list[tuple[str, bool]]:
    """``[(词, 前面是不是空格)]``：西文按空格分词，汉字一个字一个词（CAD 在汉字之间也能换行）。"""
    tokens: list[tuple[str, bool]] = []
    word: list[str] = []
    space = False

    def flush() -> None:
        nonlocal space
        if word:
            tokens.append(("".join(word), space))
            word.clear()
            space = False

    for char in text:
        if char.isspace():
            flush()
            space = bool(tokens)
        elif unicodedata.east_asian_width(char) in {"W", "F"}:
            flush()
            tokens.append((char, space))
            space = False
        else:
            word.append(char)
    flush()
    return tokens


def wrap_lines(text: str, height: float, wrap: float, font_class: str) -> tuple[int, float]:
    """按宽度 ``wrap`` 自动换行后 ``(行数, 最宽一行的宽度)``；``wrap`` 不大于 0 时不换行。

    一个词比 ``wrap`` 还宽时 CAD 不会从中间断开，那一行就是这个词的宽度。
    """
    if wrap <= 0:
        return 1, estimate_text_width(text, height, 1.0, font_class)
    space = estimate_text_width(" ", height, 1.0, font_class)
    # 估算宁可偏宽：换行宽度按略窄算，多算出来的行只会让字多缩一点。
    limit = wrap / WRAP_SLACK
    count, line, widest = 1, 0.0, 0.0
    for token, after_space in _wrap_tokens(text):
        width = estimate_text_width(token, height, 1.0, font_class)
        extra = width + (space if line and after_space else 0.0)
        if line and line + extra > limit:
            widest = max(widest, line)
            count, line = count + 1, width
        else:
            line += extra
    return count, max(widest, line)


def mtext_extent(
    paragraphs: Sequence[tuple[float, str]], height: float, wrap: float, font_class: str, width_factor: float = 1.0,
) -> tuple[float, float]:
    """一段多行文字按宽度 ``wrap`` 排好后大约 ``(多宽, 多高)``；``width_factor`` 是整段压窄的比例。"""
    lines: list[float] = []
    widest = 0.0
    for factor, text in paragraphs:
        line_height = height * factor
        # 压窄 w 倍的字在宽度 wrap 里排，和原宽的字在 wrap / w 里排一样。
        count, width = wrap_lines(text, line_height, wrap / width_factor if wrap > 0 else 0.0, font_class)
        widest = max(widest, width * width_factor)
        lines.extend([line_height] * count)
    if not lines:
        return 0.0, 0.0
    return widest, lines[0] + MTEXT_LINE_SPACING * sum(lines[1:])


def mtext_raw(records: Sequence[Any], start: int, end: int) -> str:
    parts: list[str] = []
    for record in records[start + 1:end]:
        if record.code == 101:
            break
        if record.code in {1, 3}:
            parts.append(record.value)
    return "".join(parts)


def mtext_narrowing(raw: str) -> float:
    """缩字时写在多行文字内容最前面的整段压窄比例（``\\W0.7;``），没有就是 1。"""
    match = re.match(r"\\W([0-9.]+);", raw)
    return parse_float(match.group(1), 1.0) if match else 1.0


def write_mtext_content(records: list[Any], start: int, end: int, raw: str) -> None:
    """把多行文字的内容（组码 3…、1）换成 ``raw``，按 250 个字符分段，转义不拆开。"""
    indices: list[int] = []
    for index in range(start + 1, end):
        if records[index].code == 101:
            break
        if records[index].code in {1, 3}:
            indices.append(index)
    if not indices:
        return
    chunks: list[str] = []
    current = ""
    for token in MTEXT_CHUNK_TOKEN_RE.findall(raw):
        if current and len(current) + len(token) > _MTEXT_CHUNK:
            chunks.append(current)
            current = ""
        current += token
    chunks.append(current)
    template = records[indices[0]]
    code_text = template.code_text or ""
    texts = [replace(template, code=3, value=chunk, code_text="3".rjust(len(code_text)) if code_text else "3")
             for chunk in chunks[:-1]]
    texts.append(replace(template, code=1, value=chunks[-1], code_text="1".rjust(len(code_text)) if code_text else "1"))
    for index in reversed(indices):
        del records[index]
    records[indices[0]:indices[0]] = texts


def write_mtext_size(
    records: list[Any], start: int, end: int, height: float, wrap: float | None, width_factor: float = 1.0,
) -> None:
    """改多行文字的字高（组码 40），``wrap`` 不为 ``None`` 时连同换行宽度（组码 41）；
    ``width_factor`` 小于 1 时在内容前加压窄的格式码 ``\\W``。"""
    if wrap is None:
        for index in range(start + 1, end):
            if records[index].code == 101:
                break
            if records[index].code == 40:
                records[index] = replace(records[index], value=format_number(height))
                break
    else:
        write_size(records, start, end, height, wrap)
    if width_factor < 1.0 - 1e-9:
        end = next((index for index in range(start + 1, len(records)) if records[index].code == 0), len(records))
        write_mtext_content(records, start, end, f"\\W{format_number(width_factor)};" + mtext_raw(records, start, end))
