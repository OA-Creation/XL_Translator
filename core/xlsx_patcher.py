"""补丁式 xlsx 写入器。

设计目标：把 .xlsx 当成 zip 包处理，只重写真正被改动的部件，其余部件**原字节照抄**。
openpyxl 的「load → 改 cell → save」是整本重建，保存时会丢弃它不认识的部件
（WPS 的 ``xl/cellimages.xml``、Excel「置于单元格内」的富数据部件、图表、宏……），
这正是翻译后嵌入式图片丢失的根因。

会被重写的部件：
  - ``xl/worksheets/sheetN.xml``  译文回填、复核标色、自动换行、行高
  - ``xl/drawings/drawingN.xml``  行高变化后把 twoCellAnchor / absoluteAnchor 改写成
                                  定尺寸 oneCellAnchor
  - ``xl/styles.xml``             追加 fill / font / xf 条目
  - ``xl/workbook.xml``、``xl/_rels/workbook.xml.rels``、``[Content_Types].xml``
                                  仅在 keep_original_sheets 克隆原文分表时
  - ``xl/tables/tableN.xml``      标题格写了译文时同步列名（core/xlsx_tables.py）
  - ``xl/calcChain.xml``          只有确实删除过公式时才丢弃，交给 Excel 重建

其余部件（sharedStrings.xml、media、cellimages.xml、richData、metadata、theme、
charts、vbaProject……）一律原字节照抄。

单元格文本回填采用 **inlineStr** 而不是往 sharedStrings.xml 追加条目，原因：
  1. 完全不需要碰 sharedStrings.xml，该部件保持逐字节不变；
  2. 不必维护 count / uniqueCount 与索引，也不必在缺失该部件时新建并注册；
  3. 每个单元格自包含，局部失败不会污染全局字符串表。
"""
from __future__ import annotations

import copy
import os
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from collections.abc import Callable
from typing import Any

from lxml import etree
from loguru import logger
from openpyxl import load_workbook

from config import (
    BILINGUAL_SEPARATOR,
    EXCEL_REVIEW_EXISTING_FILL_POLICY_DEFAULT,
    PRINT_GUARD_FONT_FLOOR,
    PRINT_GUARD_FONT_STEP,
    PRINT_GUARD_LINE_HEIGHT_MULTIPLIER,
    REVIEW_MARK_COLOR_ALIASES,
    REVIEW_MARK_COLOR_DEFAULTS,
    REVIEW_MARK_LOCKED_ROW_OVERFLOW,
)
from core.mixed_language import MIXED_MARK_UNRESOLVED
from core.opc_package import (
    OpcPackage,
    PackageVerificationError,  # noqa: F401  调用方和测试仍从这里取
    clone_zipinfo,
    relative_part,
    rels_path,
    resolve_part,
)
from core.translation_protocol import extract_replace_translation, is_replace_translation
from core.xls_converter import LibreOfficeConversionError, convert_with_libreoffice, libreoffice_xls_conversion_available, read_xls_texts, read_xls_values
from core.excel_sheet_naming import UnsafeSheetRename, rewrite_formula, rewrite_part
from core.xlsx_copy_formulas import CopyFormulas
from core.xlsx_formula_swap import Area, SavedValue
from core.xlsx_formula_text import FormulaSwaps, FormulaTextCheck, SheetTexts, replace_texts
from core.xlsx_tables import MAX_COLUMN_NAME_LEN, TableSync
from core.xlsx_rich_text import plan_rich_runs, restyle_runs, rich_cell, string_item_runs, write_rich_inline

# ── 命名空间 ──────────────────────────────────────────────────────────────────
from core.xlsx_names import (  # noqa: F401  调用方和测试仍从这里取
    NS_MAIN,
    NS_REL,
    NS_PKG_REL,
    NS_CONTENT_TYPES,
    NS_XDR,
    NS_A,
    XML_SPACE,
    ORIGINAL_SHEET_SUFFIX,
    is_generated_original_sheet_title,
    unique_sheet_title,
    REL_TYPE_OFFICE_DOCUMENT,
    REL_TYPE_WORKSHEET,
    REL_TYPE_DRAWING,
    REL_TYPE_VML_DRAWING,
    REL_TYPE_COMMENTS,
    REL_TYPE_TABLE,
    REL_TYPE_CALC_CHAIN,
    REL_TYPE_THREADED_COMMENT,
)

# 与分表一一对应、不能被两个分表共享的内部部件，克隆分表时必须一并复制。
REL_TYPES_SHEET_OWNED = (REL_TYPE_DRAWING, REL_TYPE_VML_DRAWING, REL_TYPE_COMMENTS)

CT_WORKSHEET = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"

# 锚点的直接子元素里，只有这些是形状容器（各自带 xfrm/ext）。
_SHAPE_TAGS = frozenset({"sp", "pic", "grpSp", "graphicFrame", "cxnSp", "contentPart"})

# ── 排版估算常量（与旧 openpyxl 写入路径保持同一套数值）────────────────────────
DEFAULT_COL_WIDTH = 8.43        # Excel 默认列宽（字符数）
DEFAULT_ROW_HEIGHT = 15.0       # Excel 默认行高（磅）
BASE_FONT_SIZE_PT = 11.0        # 行高估算用的基准字号
LINE_HEIGHT_RATIO = 1.4         # 行高估算用的行距系数
CHARS_PER_WIDTH = 1.15          # 每单位列宽约可容纳的西文字符数（Calibri 11 法文实测 1.1～1.2）
CELL_PADDING_WIDTH = 0.6        # 单元格左右留白约 4 像素，折合列宽单位，不能放字
WIDE_CHAR_WEIGHT = 2.4          # 一个汉字 / 全角字符约占几个西文字符的宽度（11pt 汉字约 14.7 像素）
SPILL_MIN_OVERFLOW = 1.5        # 原文比本列宽出这么多倍，才算「靠溢出显示」的标题
SPILL_MAX_GROWTH = 5.0          # 不换行溢出的格，写入后的文字最多是原文的几倍宽（短中文标题双语可到 4 倍）
SPILL_MAX_COLUMNS = 64          # 不换行的格最多往右借几列空格子显示（只是防失控的上限）
MAX_CELL_TEXT_LEN = 32767       # Excel 单元格文本硬上限，超一个字符整份文件就打不开
CELL_TRUNCATION_MARK = "…"      # 截断处留一个可见记号，便于用户在表里定位

EMU_PER_PIXEL = 9525
EMU_PER_POINT = 12700
MAX_DIGIT_WIDTH = 7             # Calibri 11 的最大数字宽度（像素）

# Excel 行列号上限（0-based），absoluteAnchor 坐标外推越过这个界才算坏数据。
EXCEL_MAX_ROW_INDEX = 1_048_575
EXCEL_MAX_COL_INDEX = 16_383

# XML 1.0 不允许出现的码点：C0 控制符（\t \n \r 除外）、代理区、以及非字符码点。
# 译文里混进 \x0b 之类字符时 lxml 会直接抛 ValueError，写入中途失败。
_ILLEGAL_XML_CHAR_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f"  # C0 控制符，但保留 \t \n \r
    "\ud800-\udfff"                 # 落单的代理码点
    "\ufdd0-\ufdef\ufffe\uffff]"     # BMP 内的非字符码点
)

_EXCEL_REVIEW_RISK_FONT_COLOR = "FF0000"
_EXCEL_REVIEW_MARK_COLORS = dict(REVIEW_MARK_COLOR_DEFAULTS)
_COORD_RE = re.compile(r"^([A-Za-z]+)(\d+)$")


def _m(tag: str) -> str:
    return f"{{{NS_MAIN}}}{tag}"


def _r(tag: str) -> str:
    return f"{{{NS_REL}}}{tag}"


def _pr(tag: str) -> str:
    return f"{{{NS_PKG_REL}}}{tag}"


def _ct(tag: str) -> str:
    return f"{{{NS_CONTENT_TYPES}}}{tag}"


def _xdr(tag: str) -> str:
    return f"{{{NS_XDR}}}{tag}"


def _local(el) -> str:
    return etree.QName(el).localname


def _parser() -> etree.XMLParser:
    # huge_tree：真实工作簿的 sheetData 可能远超 lxml 默认的文本节点上限。
    return etree.XMLParser(huge_tree=True)


def _parse(data: bytes):
    return etree.fromstring(data, parser=_parser())


def _serialize(root) -> bytes:
    return etree.tostring(
        root.getroottree(),
        xml_declaration=True,
        encoding="UTF-8",
        standalone=True,
    )


def _column_index(letters: str) -> int:
    """A → 1，AA → 27。"""
    index = 0
    for char in letters.upper():
        index = index * 26 + (ord(char) - 64)
    return index


def _column_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters or "A"


def _split_coordinate(coordinate: str) -> tuple[int, int] | None:
    match = _COORD_RE.match(str(coordinate or ""))
    if match is None:
        return None
    return int(match.group(2)), _column_index(match.group(1))


# ══════════════════════════════════════════════════════════════════════════════
# zip 包：只重写改动过的部件（与 PPT 共用，见 core/opc_package.py）
# ══════════════════════════════════════════════════════════════════════════════
class _Package(OpcPackage):
    """打开 .xlsx 的 zip 包，记录改写/新增/删除，保存时其余条目原字节照抄。"""

    kind = "Excel"


_clone_zipinfo = clone_zipinfo
_resolve_part = resolve_part
_relative_part = relative_part
_rels_path = rels_path


def _next_free_part(package: _Package, part: str) -> str:
    """按 ``dir/stem<N>.ext`` 规则找一个包内尚未占用的部件名。"""
    directory, name = os.path.split(part)
    stem, ext = os.path.splitext(name)
    prefix = stem.rstrip("0123456789") or stem
    index = 1
    while True:
        candidate = f"{directory}/{prefix}{index}{ext}" if directory else f"{prefix}{index}{ext}"
        if not package.has(candidate):
            return candidate
        index += 1


# ══════════════════════════════════════════════════════════════════════════════
# [Content_Types].xml
# ══════════════════════════════════════════════════════════════════════════════
class _ContentTypes:
    def __init__(self, data: bytes):
        self._root = _parse(data)
        self.dirty = False
        self._overrides = {
            el.get("PartName"): el
            for el in self._root
            if _local(el) == "Override"
        }
        self._defaults = {
            str(el.get("Extension") or "").lower()
            for el in self._root
            if _local(el) == "Default"
        }

    def content_type_of(self, part: str) -> str | None:
        el = self._overrides.get("/" + part)
        return el.get("ContentType") if el is not None else None

    def has_default(self, part: str) -> bool:
        return os.path.splitext(part)[1].lstrip(".").lower() in self._defaults

    def add_override(self, part: str, content_type: str) -> None:
        part_name = "/" + part
        if part_name in self._overrides:
            return
        el = etree.SubElement(self._root, _ct("Override"))
        el.set("PartName", part_name)
        el.set("ContentType", content_type)
        self._overrides[part_name] = el
        self.dirty = True

    def drop_override(self, part: str) -> None:
        el = self._overrides.pop("/" + part, None)
        if el is not None:
            self._root.remove(el)
            self.dirty = True

    def serialize(self) -> bytes:
        return _serialize(self._root)


# ══════════════════════════════════════════════════════════════════════════════
# 关系表
# ══════════════════════════════════════════════════════════════════════════════
def _next_rel_id(rels_root) -> str:
    used = set()
    for el in rels_root:
        match = re.fullmatch(r"rId(\d+)", str(el.get("Id") or ""))
        if match:
            used.add(int(match.group(1)))
    index = 1
    while index in used:
        index += 1
    return f"rId{index}"


def _add_relationship(rels_root, rel_id: str, rel_type: str, target: str) -> None:
    el = etree.SubElement(rels_root, _pr("Relationship"))
    el.set("Id", rel_id)
    el.set("Type", rel_type)
    el.set("Target", target)


# ══════════════════════════════════════════════════════════════════════════════
# styles.xml
# ══════════════════════════════════════════════════════════════════════════════
class _Styles:
    """在 styles.xml 上追加 fill / font / xf，并按内容去重。"""

    def __init__(self, data: bytes):
        self._root = _parse(data)
        self.dirty = False
        self._fonts = self._section("fonts")
        self._fills = self._section("fills")
        self._cell_xfs = self._section("cellXfs")
        # 按序号取 xf / font / fill 是每个格子都要做的事；每次 ``list(section)`` 会把整段
        # 子节点重新包一遍，样式多（几千个 xf 很常见）时写回变成「格子数 × 样式数」。
        # 这三段只经 ``_append`` 在末尾追加，所以留一份子节点列表跟着追加就够了。
        self._children = {id(section): list(section) for section in (self._fonts, self._fills, self._cell_xfs)}
        self._font_index = self._build_index(self._fonts)
        self._fill_index = self._build_index(self._fills)
        self._xf_index = self._build_index(self._cell_xfs)
        self._resolve_cache: dict[tuple, int] = {}

    # ── 只读查询 ──────────────────────────────────────────────────────────
    def has_fill(self, xf_index: int) -> bool:
        xf = self._xf(xf_index)
        if xf is None:
            return False
        fill = self._child_at(self._fills, int(xf.get("fillId") or 0))
        if fill is None:
            return False
        pattern = fill.find(_m("patternFill"))
        if pattern is None:
            return fill.find(_m("gradientFill")) is not None
        pattern_type = str(pattern.get("patternType") or "").strip().lower()
        return bool(pattern_type and pattern_type != "none")

    def font_size(self, xf_index: int) -> float:
        xf = self._xf(xf_index)
        if xf is None:
            return BASE_FONT_SIZE_PT
        font = self._child_at(self._fonts, int(xf.get("fontId") or 0))
        if font is None:
            return BASE_FONT_SIZE_PT
        size_el = font.find(_m("sz"))
        if size_el is None or not size_el.get("val"):
            return BASE_FONT_SIZE_PT
        try:
            return float(size_el.get("val"))
        except ValueError:
            return BASE_FONT_SIZE_PT

    def alignment(self, xf_index: int) -> tuple[bool, str]:
        """``(是否自动换行, 水平对齐)``；没写 alignment 时是 ``(False, "")``。"""
        xf = self._xf(xf_index)
        node = xf.find(_m("alignment")) if xf is not None else None
        if node is None:
            return False, ""
        wrap = str(node.get("wrapText") or "").lower() in {"1", "true"}
        return wrap, str(node.get("horizontal") or "").lower()

    # ── 写入 ──────────────────────────────────────────────────────────────
    def resolve(
        self,
        base_index: int,
        *,
        wrap_text: bool = False,
        fill_argb: str | None = None,
        font_color_argb: str | None = None,
        font_size: float | None = None,
    ) -> int:
        if not (wrap_text or fill_argb or font_color_argb or font_size is not None):
            return base_index

        cache_key = (base_index, wrap_text, fill_argb, font_color_argb, font_size)
        cached = self._resolve_cache.get(cache_key)
        if cached is not None:
            return cached

        base_xf = self._xf(base_index)
        if base_xf is None:
            base_index = 0
            base_xf = self._xf(0)
        if base_xf is None:  # 极端残缺的 styles.xml，放弃改样式
            return base_index

        xf = _deepcopy(base_xf)

        if fill_argb:
            xf.set("fillId", str(self._ensure_fill(fill_argb)))
            xf.set("applyFill", "1")

        if font_color_argb or font_size is not None:
            font = self._child_at(self._fonts, int(xf.get("fontId") or 0))
            new_font = _deepcopy(font) if font is not None else etree.Element(_m("font"))
            if font_color_argb:
                _set_font_child(new_font, "color", {"rgb": font_color_argb})
            if font_size is not None:
                _set_font_child(new_font, "sz", {"val": _format_number(font_size)})
            xf.set("fontId", str(self._ensure_font(new_font)))
            xf.set("applyFont", "1")

        if wrap_text:
            _set_wrap_alignment(xf)
            xf.set("applyAlignment", "1")

        index = self._ensure_xf(xf)
        self._resolve_cache[cache_key] = index
        return index

    def serialize(self) -> bytes:
        return _serialize(self._root)

    # ── 内部 ──────────────────────────────────────────────────────────────
    def _section(self, tag: str):
        el = self._root.find(_m(tag))
        if el is None:
            el = etree.SubElement(self._root, _m(tag))
        return el

    @staticmethod
    def _build_index(section) -> dict[bytes, int]:
        index: dict[bytes, int] = {}
        for position, child in enumerate(section):
            key = _canonical(child)
            index.setdefault(key, position)
        return index

    def _child_at(self, section, position: int):
        children = self._children[id(section)]
        if 0 <= position < len(children):
            return children[position]
        return None

    def _xf(self, position: int):
        return self._child_at(self._cell_xfs, position)

    def _append(self, section, index: dict[bytes, int], element) -> int:
        key = _canonical(element)
        existing = index.get(key)
        if existing is not None:
            return existing
        section.append(element)
        self._children[id(section)].append(element)
        position = len(section) - 1
        index[key] = position
        section.set("count", str(len(section)))
        self.dirty = True
        return position

    def _ensure_fill(self, argb: str) -> int:
        fill = etree.Element(_m("fill"))
        pattern = etree.SubElement(fill, _m("patternFill"))
        pattern.set("patternType", "solid")
        etree.SubElement(pattern, _m("fgColor")).set("rgb", argb)
        etree.SubElement(pattern, _m("bgColor")).set("rgb", argb)
        return self._append(self._fills, self._fill_index, fill)

    def _ensure_font(self, font) -> int:
        return self._append(self._fonts, self._font_index, font)

    def _ensure_xf(self, xf) -> int:
        return self._append(self._cell_xfs, self._xf_index, xf)


def _deepcopy(element):
    return copy.deepcopy(element)


def _canonical(element) -> bytes:
    return etree.tostring(element, method="c14n")


def _format_number(value: float) -> str:
    text = f"{float(value):g}"
    return text


def _set_font_child(font, tag: str, attrs: dict[str, str]) -> None:
    """CT_Font 是 xsd:choice，子元素顺序无所谓，就地替换或追加即可。"""
    el = font.find(_m(tag))
    if el is None:
        el = etree.SubElement(font, _m(tag))
    else:
        el.clear()
    for key, value in attrs.items():
        el.set(key, value)


_ALIGNMENT_KEPT_ATTRS = ("horizontal", "vertical", "textRotation", "indent", "shrinkToFit")


def _set_wrap_alignment(xf) -> None:
    """等价于旧路径的 ``Alignment(wrap_text=True, ...)``：只保留 5 个原属性。"""
    existing = xf.find(_m("alignment"))
    kept = {}
    if existing is not None:
        for name in _ALIGNMENT_KEPT_ATTRS:
            value = existing.get(name)
            if value is not None:
                kept[name] = value
        xf.remove(existing)
    alignment = etree.Element(_m("alignment"))
    for name, value in kept.items():
        alignment.set(name, value)
    alignment.set("wrapText", "1")
    xf.insert(0, alignment)  # CT_Xf 里 alignment 必须排在 protection 之前


# ══════════════════════════════════════════════════════════════════════════════
# 复核标记归一化
# ══════════════════════════════════════════════════════════════════════════════
def normalize_review_mark_colors(colors: dict[str, str] | None) -> dict[str, str]:
    raw_colors = dict(colors or {})
    normalized = {
        mark: normalize_excel_rgb(raw_colors.get(mark, ""), fallback=default_color)
        for mark, default_color in _EXCEL_REVIEW_MARK_COLORS.items()
    }
    # 「未采用设定译法」等标记借用已有标记的颜色，复核清单里仍按自己的类别列出。
    for alias, base in REVIEW_MARK_COLOR_ALIASES.items():
        if base in normalized:
            normalized[alias] = normalized[base]
    return normalized


def normalize_review_marks(
    review_marks: dict[str, str] | None,
    review_mark_colors: dict[str, str],
) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for source, mark in (review_marks or {}).items():
        source_key = str(source or "").strip()
        mark_key = str(mark or "").strip()
        if source_key and mark_key in review_mark_colors:
            normalized[source_key] = mark_key
    return normalized


def normalize_existing_fill_policy(policy: str) -> str:
    normalized = str(policy or "").strip()
    if normalized not in {"skip", "overwrite", "red_font"}:
        return EXCEL_REVIEW_EXISTING_FILL_POLICY_DEFAULT
    return normalized


def normalize_excel_rgb(value: str, *, fallback: str) -> str:
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", str(value or "")).upper()
    if len(cleaned) == 8:
        return cleaned[-6:]
    if len(cleaned) == 6:
        return cleaned
    return fallback


def to_excel_argb(value: str) -> str:
    cleaned = normalize_excel_rgb(value, fallback="")
    return f"FF{cleaned}" if cleaned else "FFFF0000"


# ══════════════════════════════════════════════════════════════════════════════
# 排版估算（与旧 openpyxl 路径共用同一套公式）
# ══════════════════════════════════════════════════════════════════════════════
def estimate_chars_per_line(col_width: float, font_size_pt: float) -> float:
    """按列宽+字号估算每行容纳几个西文字符（汉字按 :data:`WIDE_CHAR_WEIGHT` 个算）。"""
    scale = 11.0 / max(font_size_pt, 0.1)
    return max(1.0, (col_width - CELL_PADDING_WIDTH) * CHARS_PER_WIDTH * scale)


def _char_weight(char: str) -> float:
    return WIDE_CHAR_WEIGHT if unicodedata.east_asian_width(char) in {"W", "F"} else 1.0


def estimate_text_units(text: str) -> float:
    """``text`` 排成一行有多宽，单位是「一个西文字符」；汉字按 :data:`WIDE_CHAR_WEIGHT` 个算。"""
    return sum(_char_weight(char) for char in str(text) if char not in "\r\n")


_WRAP_TOKEN_RE = re.compile(r"[^\s\u3000]*[\s\u3000]*")


def _token_widths(token: str) -> tuple[float, float]:
    # 行尾的空白不触发换行，但排下一个词时仍要计入宽度。
    width = estimate_text_units(token)
    stripped = token.rstrip()
    return width, width if stripped == token else estimate_text_units(stripped)


# 只缓存短词，避免长串文本常驻内存。宽度与列宽和字号无关。
_short_token_widths = lru_cache(maxsize=1024)(_token_widths)


def estimate_required_lines(text: str, chars_per_line: float) -> int:
    """按 Excel 自动换行的规则估算行数：西文在词间断行，汉字可以在任意两字之间断开。

    ``chars_per_line`` 是一行能放下几个西文字符（见 :func:`estimate_chars_per_line`）。
    以前按「一个汉字 = 一个字符」算，中文多的格子少估一半多的行数，双语文字被裁掉。
    """
    capacity = max(float(chars_per_line), 1.0)
    total_lines = 0
    for segment in str(text).split("\n"):
        lines, used = 1, 0.0
        for token in _wrap_tokens(segment):
            width, visible = _short_token_widths(token) if len(token) <= 32 else _token_widths(token)
            if used > 0 and used + visible > capacity:
                lines, used = lines + 1, 0.0
            if visible > capacity:
                # 一个词比整行还长：Excel 按字符硬断，余下的部分接着排。
                for char in token:
                    weight = _char_weight(char) if char not in "\r\n" else 0.0
                    if used > 0 and used + weight > capacity and not char.isspace():
                        lines, used = lines + 1, 0.0
                    used += weight
                continue
            used += width
        total_lines += lines
    return max(1, total_lines)


def _wrap_tokens(segment: str):
    """切成能整体换行的最小单位：一个西文词（连同后面的空格），或者单个汉字 / 全角字符。"""
    for match in _WRAP_TOKEN_RE.finditer(segment):
        token = match.group(0)
        if not token:
            continue
        start = 0
        for index, char in enumerate(token):
            if unicodedata.east_asian_width(char) in {"W", "F"} and not char.isspace():
                if index > start:
                    yield token[start:index]
                yield char
                start = index + 1
        if start < len(token):
            yield token[start:]


def estimate_max_visible_lines(row_height: float, font_size_pt: float) -> int:
    line_height = max(1.0, font_size_pt * PRINT_GUARD_LINE_HEIGHT_MULTIPLIER)
    return max(1, int(row_height / line_height))


# ══════════════════════════════════════════════════════════════════════════════
# 分表几何：行高 / 列宽
# ══════════════════════════════════════════════════════════════════════════════
class _SheetGeometry:
    """从 worksheet XML 直接读行高列宽，供行高估算与图片尺寸换算共用。"""

    def __init__(self, root):
        # absoluteAnchor 反查坐标要用到整表范围，但那是少数情况，按需算，见 extent()。
        self._root = root
        self._extent: tuple[int, int] | None = None
        self._extent_ready = False

        fmt = root.find(_m("sheetFormatPr"))
        self.default_row_height = _to_float(
            fmt.get("defaultRowHeight") if fmt is not None else None,
            DEFAULT_ROW_HEIGHT,
        )
        self.default_col_width = _to_float(
            fmt.get("defaultColWidth") if fmt is not None else None,
            DEFAULT_COL_WIDTH,
        )
        self._col_widths: dict[int, float] = {}
        self._hidden_cols: set[int] = set()
        cols = root.find(_m("cols"))
        if cols is not None:
            for col in cols.findall(_m("col")):
                try:
                    first = int(col.get("min") or 1)
                    last = int(col.get("max") or first)
                except ValueError:
                    continue
                width = _to_float(col.get("width"), None)
                hidden = str(col.get("hidden") or "") in {"1", "true"}
                # 跨度过大的 <col>（常见的 min=1 max=16384）只展开到有意义的范围。
                last = min(last, first + 1024)
                for index in range(first, last + 1):
                    if width is not None:
                        self._col_widths[index] = width
                    if hidden:
                        self._hidden_cols.add(index)

        self._row_heights: dict[int, float] = {}
        self._hidden_rows: set[int] = set()
        for row_num, row in _iter_rows(root):
            height = _to_float(row.get("ht"), None)
            if height is not None:
                self._row_heights[row_num] = height
            if str(row.get("hidden") or "") in {"1", "true"}:
                self._hidden_rows.add(row_num)

    def col_width(self, col_index: int) -> float:
        return self._col_widths.get(col_index, self.default_col_width)

    def span_width(self, first_col: int, last_col: int) -> float:
        """``first_col``～``last_col`` 几列合起来的显示宽度（合并单元格用）；隐藏列不计。"""
        return sum(
            self.col_width(index)
            for index in range(first_col, last_col + 1)
            if index not in self._hidden_cols
        )

    def row_height(self, row_num: int) -> float:
        return self._row_heights.get(row_num, self.default_row_height)

    def span_height(self, first_row: int, last_row: int) -> float:
        """``first_row``～``last_row`` 几行合起来的高度（纵向合并的单元格用）；隐藏行不计。"""
        return sum(
            self.row_height(index)
            for index in range(first_row, last_row + 1)
            if index not in self._hidden_rows
        )

    def with_row_heights(self, heights: dict[int, float]) -> _SheetGeometry:
        """同一张表、但 ``heights``（行号 1 起 → 磅）里的行换成给定高度的副本。"""
        clone = copy.copy(self)
        clone._row_heights = {**self._row_heights, **heights}
        return clone

    def last_sized_col(self) -> int:
        """最后一个尺寸被显式定义过的列号（1-based）；一个都没有返回 0。

        绝对坐标反查要靠它划定「必须逐格累加」的范围。不能拿 ``<dimension>``
        代替：``<dimension>`` 只覆盖有内容的单元格，设了列宽并不会把它撑大，
        而「把数据区右边几列拉宽好摆一张图」恰恰是最常见的写法。隐藏列也算
        显式定义——它的 EMU 是 0，同样不能拿默认列宽顶替。
        """
        return max((*self._col_widths, *self._hidden_cols), default=0)

    def last_sized_row(self) -> int:
        """最后一个尺寸被显式定义过的行号（1-based）；一个都没有返回 0。

        理由同 :meth:`last_sized_col`：为了放图片把数据区下面几行拉高，行高
        就落在 ``<dimension>`` 之外了。
        """
        return max((*self._row_heights, *self._hidden_rows), default=0)

    def col_emu(self, col_index: int) -> int:
        if col_index in self._hidden_cols:
            return 0
        width = self.col_width(col_index)
        pixels = int((256 * width + int(128 / MAX_DIGIT_WIDTH)) / 256 * MAX_DIGIT_WIDTH)
        return pixels * EMU_PER_PIXEL

    def row_emu(self, row_num: int) -> int:
        if row_num in self._hidden_rows:
            return 0
        return int(round(self.row_height(row_num) * EMU_PER_POINT))

    def default_col_emu(self) -> int:
        """没有 ``<col>`` 定义的列，Excel 按这个宽度渲染。"""
        width = self.default_col_width
        pixels = int((256 * width + int(128 / MAX_DIGIT_WIDTH)) / 256 * MAX_DIGIT_WIDTH)
        return pixels * EMU_PER_PIXEL

    def default_row_emu(self) -> int:
        """没有 ``<row>`` 定义的行，Excel 按这个高度渲染。"""
        return int(round(self.default_row_height * EMU_PER_POINT))

    def extent(self) -> tuple[int, int] | None:
        """整表的 ``(最大行号, 最大列号)``（都是 1-based）；拿不到返回 ``None``。

        取 ``<dimension ref>`` 和 sheetData 里实际单元格两者的较大值：登记的范围
        可能写小了（有些软件固定写 ``A1``）。只有 absoluteAnchor 换算需要它，所以延迟计算并缓存，
        避免给没有绝对锚点的分表白白加一趟全表遍历。
        """
        if self._extent_ready:
            return self._extent
        self._extent_ready = True
        self._extent = _compute_sheet_extent(self._root)
        return self._extent


def _compute_sheet_extent(root) -> tuple[int, int] | None:
    max_row = 0
    max_col = 0

    node = root.find(_m("dimension"))
    ref = str(node.get("ref") or "") if node is not None else ""
    if ref:
        for corner in ref.split(":"):
            coordinate = _split_coordinate(corner.strip())
            if coordinate is None:
                max_row = max_col = 0
                break
            row_num, col_index = coordinate
            max_row = max(max_row, row_num)
            max_col = max(max_col, col_index)

    for row_num, row in _iter_rows(root):
        for _, col_index, _cell in _iter_cells(row, row_num):
            max_col = max(max_col, col_index)
            max_row = max(max_row, row_num)
    if max_row > 0 and max_col > 0:
        return max_row, max_col
    return None


def _to_float(value, fallback):
    if value is None or value == "":
        return fallback
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _iter_rows(root):
    """产出 ``(行号, <row> 元素)``；缺 r 属性时按 openpyxl 的规则顺延。"""
    sheet_data = root.find(_m("sheetData"))
    if sheet_data is None:
        return
    counter = 0
    for row in sheet_data:
        if _local(row) != "row":
            continue
        raw = row.get("r")
        if raw:
            try:
                counter = int(float(raw))
            except ValueError:
                counter += 1
        else:
            counter += 1
        yield counter, row


def _iter_cells(row, row_num: int):
    """产出 ``(行号, 列号, <c> 元素)``。"""
    col_counter = 0
    for cell in row:
        if _local(cell) != "c":
            continue
        coordinate = _split_coordinate(cell.get("r") or "")
        if coordinate is not None:
            col_counter = coordinate[1]
        else:
            col_counter += 1
        yield row_num, col_counter, cell


# ══════════════════════════════════════════════════════════════════════════════
# 单元格取值
# ══════════════════════════════════════════════════════════════════════════════
def _text_of_string_item(element) -> str:
    """``<si>`` / ``<is>`` 的纯文本（拼接 t 与 r/t，忽略注音 rPh）。"""
    if element is None:
        return ""
    parts: list[str] = []
    for child in element:
        tag = _local(child)
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "r":
            for run_child in child:
                if _local(run_child) == "t":
                    parts.append(run_child.text or "")
    return "".join(parts)


def _load_shared_strings(package: _Package, part: str) -> list[str]:
    return [_text_of_string_item(si) for si in _load_shared_items(package, part)]


def _load_shared_items(package: _Package, part: str) -> list:
    """共享字符串表的 ``<si>`` 元素（只读，富文本单元格写回时照抄其中的片段）。"""
    data = package.read(part)
    if data is None:
        return []
    return [si for si in _parse(data) if _local(si) == "si"]


def _cell_formula(cell):
    return cell.find(_m("f"))


def is_dispimg_formula_text(formula_text: str) -> bool:
    """这串公式源码是不是 WPS 的 DISPIMG 嵌入图片公式。

    两个调用方拿到的形态不同：XML ``<f>`` 的文本没有 ``=`` 前缀，openpyxl 读出的
    公式值带 ``=`` 前缀——这里两种都认。覆盖率层（excel_coverage）用它把 DISPIMG
    格挡在补译候选之外：写入层对这类格无条件跳过，排进计划只会白花一次 API 调用，
    还留下一个永远清不掉的「未翻译」计数。
    """
    cleaned = str(formula_text or "").lstrip().removeprefix("=").lstrip()
    return cleaned.upper().startswith(("DISPIMG(", "_XLFN.DISPIMG("))


def _is_dispimg_formula(formula_el) -> bool:
    if formula_el is None:
        return False
    return is_dispimg_formula_text(formula_el.text or "")


def _cell_v_text(cell) -> str | None:
    v = cell.find(_m("v"))
    if v is None:
        return None
    return v.text or ""


def _cell_display_text(cell, shared_strings: list[str]) -> str | None:
    """公式单元格的缓存显示值（等价于 openpyxl ``data_only=True``）。"""
    raw = _cell_v_text(cell)
    if raw is None:
        return None
    cell_type = cell.get("t", "n")
    if cell_type == "s":
        try:
            return shared_strings[int(raw)]
        except (ValueError, IndexError):
            return None
    if cell_type in {"str", "e"}:
        return raw
    if cell_type == "inlineStr":
        return _text_of_string_item(cell.find(_m("is")))
    return None  # 数字 / 布尔 / 日期在 openpyxl 里不是 str


def _is_error_cell(cell) -> bool:
    """这一格存的是不是错误值（``#N/A`` / ``#REF!`` / ``#DIV/0!`` …）。

    Excel 把错误值存成 ``<c t="e"><v>#N/A</v></c>``——**值**是那串符号本身。整条
    管线只认「读出来是不是字符串」，所以错误格一路畅通：抽取端收下它、送去翻译、
    回填时按同一把键命中这一格，最后整格被换成 ``#N/A\\n不适用`` 的 inlineStr，
    错误格降级成文本格，公式的计算结果被一个译文覆盖掉。

    ``.xls`` 兼容转换按 ctype 还原错误值之后这条路第一次走得通（原来写的是错误码
    数字，抽取端只收 str 所以够不着），原生 .xlsx 里的错误格则一直有这个毛病。
    """
    return cell.get("t") == "e"


def _cell_static_text(cell, shared_strings: list[str]) -> str | None:
    """非公式单元格在 openpyxl 里的字符串值；非字符串返回 None。"""
    cell_type = cell.get("t", "n")
    if cell_type == "inlineStr":
        return _text_of_string_item(cell.find(_m("is")))
    raw = _cell_v_text(cell)
    if raw is None:
        return None
    if cell_type == "s":
        try:
            return shared_strings[int(raw)]
        except (ValueError, IndexError):
            return None
    if cell_type in {"str", "e"}:
        return raw
    return None


# ══════════════════════════════════════════════════════════════════════════════
# 写入单元格文本
# ══════════════════════════════════════════════════════════════════════════════
def sanitize_cell_text(text: str) -> tuple[str, int, int]:
    """把要写进单元格的文本收拾成 Excel 与 XML 都能接受的样子。

    返回 ``(处理后的文本, 被剔除的非法字符数, 被截掉的字符数)``。

    两件事都必须在写入**之前**做完：

    * 非法 XML 字符（``\\x0b`` 之类）会让 lxml 在赋值时抛 ``ValueError``，
      整个打补丁流程中途夭折；
    * 超过 ``MAX_CELL_TEXT_LEN`` 的单元格能写进 XML，但 Excel 打开时会判定
      文件损坏、要求「修复」——比中途失败更难察觉。

    截断不是静默的：调用方拿到返回的字符数后要报出分表名与坐标。
    """
    cleaned, removed = _ILLEGAL_XML_CHAR_RE.subn("", text)
    if len(cleaned) <= MAX_CELL_TEXT_LEN:
        return cleaned, removed, 0
    dropped = len(cleaned) - MAX_CELL_TEXT_LEN
    kept = cleaned[: MAX_CELL_TEXT_LEN - len(CELL_TRUNCATION_MARK)]
    return kept + CELL_TRUNCATION_MARK, removed, dropped


def _clear_cell_value(cell) -> bool:
    """删掉单元格的值、内联字符串和公式。返回是否删掉了公式。"""
    removed_formula = False
    for child in list(cell):
        tag = _local(child)
        if tag in {"v", "is", "f"}:
            if tag == "f":
                removed_formula = True
            cell.remove(child)
    return removed_formula


def _cell_string_item(cell, shared_items: list):
    """非公式文本格的 ``<si>`` / ``<is>``；不是这两种返回 None。"""
    if _cell_formula(cell) is not None:
        return None
    cell_type = cell.get("t", "n")
    if cell_type == "inlineStr":
        return cell.find(_m("is"))
    if cell_type == "s":
        try:
            return shared_items[int(_cell_v_text(cell) or "")]
        except (ValueError, IndexError):
            return None
    return None


def _set_cell_inline_text(cell, text: str) -> bool:
    """把单元格改写成 inlineStr。返回是否删掉了公式。"""
    removed_formula = _clear_cell_value(cell)
    cell.set("t", "inlineStr")
    inline = etree.SubElement(cell, _m("is"))
    text_el = etree.SubElement(inline, _m("t"))
    text_el.set(XML_SPACE, "preserve")
    text_el.text = text
    return removed_formula


_SHARED_FORMULA_ENV = "TRANSLATOR_XLSX_SHARED_FORMULA_FAST"
SHARED_FORMULA_FAST_DEFAULT = True
"""细则 3.3（工作包 1.3）的内部开关，用户看不到。默认值的依据见细则 3.3 的执行记录；
环境变量 ``TRANSLATOR_XLSX_SHARED_FORMULA_FAST=0/1`` 可以临时关掉或打开，出问题时用来回退。"""


def _shared_formula_fast_enabled() -> bool:
    raw = os.environ.get(_SHARED_FORMULA_ENV, "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    return SHARED_FORMULA_FAST_DEFAULT


_FORMULA_TAG = f"{{{NS_MAIN}}}f"


def _shared_member_alive(cell, share_id: str) -> bool:
    formula_el = cell.find(_FORMULA_TAG)
    return formula_el is not None and formula_el.get("si") == share_id


class _SharedGroup:
    """一个共享公式组里「还没处理完」的格子，供让渡时 O(1) 取下一个主控格。

    整列拖出来的公式是一个组，主控格在最上面。表是按文档顺序（先行后列）逐格处理的，
    主控格翻完让给下一格，下一格翻完再让给下下格……旧写法每让一次都把整组从头数一遍
    （求「剩下谁」「最小最大行列」），一列 4,000 格就是 4,000 × 4,000。

    这里按文档顺序存一条队列，另按列各存一条队列。格子是不是还在组里，永远当场看
    XML（``<f>`` 还在、``si`` 还是这一组），从不靠记账推断；已经出组的格子只会从
    队头、队尾摘掉，每个格子一辈子最多被摘一次，所以总花费和格子数成正比。
    """

    __slots__ = (
        "share_id",
        "entries",
        "head",
        "tail",
        "columns",
        "column_heads",
        "translator",
        "handed_to",
    )

    def __init__(self, share_id: str) -> None:
        self.share_id = share_id
        self.entries: list[tuple[int, int, object]] = []
        self.head = 0
        self.tail = 0  # 开区间，_finalize 之后等于 len(entries)
        self.columns: dict[int, list[tuple[int, int, object]]] = {}
        self.column_heads: dict[int, int] = {}
        # 让渡时平移公式要先把公式拆成记号，一列让 4,000 次就拆 4,000 次。这里记住最初
        # 那一份拆好的公式（Translator）和最近一次交出去的 (格子, 公式文本)：下一次让渡的
        # 主控格正是它、公式文本也没被别人动过，就直接从最初那份平移到目标格。相对引用的
        # 平移是可加的（A2→A3→A4 与 A2→A4 一样），逐字节相同由测试保证。
        self.translator: Any = None
        self.handed_to: tuple[object, str | None] | None = None

    def add(self, row_num: int, col_index: int, cell) -> None:
        item = (row_num, col_index, cell)
        self.entries.append(item)
        self.columns.setdefault(col_index, []).append(item)

    def finalize(self) -> None:
        self.tail = len(self.entries)
        self.column_heads = {col: 0 for col in self.columns}

    def _alive(self, item) -> bool:
        return _shared_member_alive(item[2], self.share_id)

    def _trim(self) -> None:
        while self.head < self.tail and not self._alive(self.entries[self.head]):
            self.head += 1
        while self.tail > self.head and not self._alive(self.entries[self.tail - 1]):
            self.tail -= 1

    def _column_alive(self, col: int, skip) -> bool:
        """这一列除 ``skip`` 之外还有没有仍在组里的格子；顺手摘掉列头已出组的格子。"""
        items = self.columns[col]
        index = self.column_heads[col]
        while index < len(items) and not self._alive(items[index]):
            index += 1
        self.column_heads[col] = index
        if index < len(items) and items[index][2] is not skip:
            return True  # 列头就是活着的别的格子
        for position in range(index, len(items)):
            item = items[position]
            if item[2] is skip:
                continue
            if self._alive(item):
                return True
        return False

    def plan(self, master_cell):
        """主控格 ``master_cell`` 让渡时要的全部信息。

        返回 ``None``：组里只剩主控格自己（不用让）。
        返回 ``(新主控格, 最小行, 最大行, 最小列, 最大列)``：剩下的格子在这个矩形里。
        返回 ``False``：快路径给不出和整组重数完全相同的答案（主控格不在队头，说明文件
        里组的范围和实际格子对不上），调用方改走原来的整组重数。
        """
        self._trim()
        if self.head >= self.tail:
            return None
        if self.entries[self.head][2] is not master_cell:
            return False
        new_master = None
        for position in range(self.head + 1, self.tail):
            item = self.entries[position]
            if self._alive(item):
                new_master = item
                break
        if new_master is None:
            return None
        last = self.entries[self.tail - 1]
        if last[2] is master_cell:  # 只可能在 new_master 之前，已被上面排除
            return False
        live_columns = sorted(
            col for col in self.columns if self._column_alive(col, master_cell)
        )
        if not live_columns:
            return False
        return (
            new_master,
            new_master[0],
            last[0],
            live_columns[0],
            live_columns[-1],
        )


class _SharedFormulaIndex:
    """一张分表里所有带 ``si`` 的公式单元格，按共享组分好、整表只扫一遍。

    让渡主控权要找出同组的其它单元格。原来每让渡一次就把整张分表重扫一遍：一列
    长公式上就是 O(n²)，实测每翻一倍行数耗时涨四倍（200 行 0.19s → 1600 行
    11.7s），上万行的表在用户眼里就是任务假死。这里整表扫一次建索引，之后每次
    让渡都是一次字典查询。

    索引建好之后单元格还会继续被改写（``_set_cell_inline_text`` 会把 ``<f>``
    删掉，让渡也会摘掉 ``si``），所以取用时逐条复核「``<f>`` 还在、``si`` 还是
    这一组」，过期条目当场从组里剔除，不让它们在后续让渡里被当成候选。

    同一个组（整列拖出来的公式）里主控格一格接一格往下让时，原来每让一次还要把整组
    从头数一遍，仍是组大小的平方。:meth:`plan` 用 :class:`_SharedGroup` 的有序队列
    把这一步降到均摊 O(1)（细则 3.3）。
    """

    def __init__(self, root) -> None:
        self._root = root
        self._groups: dict[str, list[tuple[int, int, object]]] | None = None
        self._ordered: dict[str, _SharedGroup] | None = None

    def _build(self) -> dict[str, list[tuple[int, int, object]]]:
        groups: dict[str, list[tuple[int, int, object]]] = {}
        for row_num, row in _iter_rows(self._root):
            for _, col_index, cell in _iter_cells(row, row_num):
                formula_el = cell.find(_m("f"))
                if formula_el is None:
                    continue
                share_id = formula_el.get("si")
                if share_id is None:
                    continue
                groups.setdefault(share_id, []).append((row_num, col_index, cell))
        return groups

    def _build_ordered(self) -> dict[str, _SharedGroup]:
        ordered: dict[str, _SharedGroup] = {}
        for share_id, entries in self._build().items():
            group = _SharedGroup(share_id)
            for row_num, col_index, cell in entries:
                group.add(row_num, col_index, cell)
            group.finalize()
            ordered[share_id] = group
        return ordered

    def group(self, share_id: str) -> _SharedGroup:
        assert self._ordered is not None
        return self._ordered[share_id]

    def plan(self, share_id: str, master_cell):
        """快路径，含义见 :meth:`_SharedGroup.plan`；组不存在时返回 ``None``。"""
        if self._ordered is None:
            self._ordered = self._build_ordered()
        group = self._ordered.get(share_id)
        if group is None:
            return None
        return group.plan(master_cell)

    def dependents(self, share_id: str, master_cell) -> list[tuple[int, int, object]]:
        """同组里除 ``master_cell`` 之外仍然有效的单元格（文档顺序）。

        返回 ``(行号, 列号, <f> 元素)``，与整表重扫时的顺序一致。
        """
        if self._groups is None:
            self._groups = self._build()
        entries = self._groups.get(share_id)
        if not entries:
            return []

        live: list[tuple[int, int, object]] = []
        result: list[tuple[int, int, object]] = []
        for row_num, col_index, cell in entries:
            formula_el = cell.find(_m("f"))
            if formula_el is None or formula_el.get("si") != share_id:
                continue  # 已被改写成 inlineStr，或已经在上一次让渡里脱组
            live.append((row_num, col_index, cell))
            if cell is not master_cell:
                result.append((row_num, col_index, formula_el))
        self._groups[share_id] = live
        return result


def _promote_shared_formula(index: _SharedFormulaIndex, formula_el) -> bool:
    """把要被删除的共享公式主单元格的主控权让给组里下一个单元格。

    返回 True 表示已安全处理（无依赖或已成功让渡），False 表示应放弃改写该单元格。
    """
    if str(formula_el.get("t") or "") != "shared":
        return True
    share_id = formula_el.get("si")
    master_ref = formula_el.get("ref")
    if share_id is None or master_ref is None:
        return True  # 本身就是从属单元格，删掉不影响别人

    master_cell = formula_el.getparent()
    master_coord = master_cell.get("r")

    # 快路径：组里剩下的格子仍能排成「新主控格在左上角」的矩形时，只改新主控格这一格，
    # 不必把整组数一遍。别的情况（二维块要整组拆开、文件里组和范围对不上）都交给下面
    # 原来的写法，结果和原来逐字节一致。
    if _shared_formula_fast_enabled():
        plan = index.plan(share_id, master_cell)
        if plan is None:
            return True
        if plan is not False:
            new_master, min_row, max_row, min_col, max_col = plan
            new_master_row, new_master_col, new_master_cell = new_master
            if min_col == new_master_col:
                if not master_coord or not (formula_el.text or "").strip():
                    return False
                try:
                    from openpyxl.formula.translate import Translator
                except ImportError:  # pragma: no cover - openpyxl 是硬依赖
                    return False
                group = index.group(share_id)
                try:
                    handed = group.handed_to
                    translator = group.translator
                    if (
                        translator is None
                        or handed is None
                        or handed[0] is not master_cell
                        or handed[1] != formula_el.text
                    ):
                        translator = Translator(f"={formula_el.text}", origin=master_coord)
                        group.translator = translator
                    text = translator.translate_formula(
                        f"{_column_letter(new_master_col)}{new_master_row}"
                    ).lstrip("=")
                except Exception as error:  # noqa: BLE001 - 公式无法平移时放弃改写更安全
                    group.translator = None
                    group.handed_to = None
                    logger.warning(f"共享公式主控权让渡失败（{master_coord}）：{error}")
                    return False
                master_holder: Any = new_master_cell
                new_master_f = master_holder.find(_m("f"))
                new_master_f.text = text
                new_master_f.set("t", "shared")
                new_master_f.set("si", share_id)
                new_master_f.set(
                    "ref",
                    f"{_column_letter(min_col)}{min_row}:{_column_letter(max_col)}{max_row}",
                )
                group.handed_to = (new_master_cell, text)
                return True

    dependents = index.dependents(share_id, master_cell)
    if not dependents:
        return True

    if not master_coord or not (formula_el.text or "").strip():
        return False

    try:
        from openpyxl.formula.translate import Translator
    except ImportError:  # pragma: no cover - openpyxl 是硬依赖
        return False

    try:
        translator = Translator(f"={formula_el.text}", origin=master_coord)
    except Exception as error:  # noqa: BLE001 - 公式拆不开（openpyxl 不认）时放弃改写，别让整份文件写失败
        logger.warning(f"共享公式主控权让渡失败（{master_coord}）：{error}")
        return False

    def _translate(row_num: int, col_index: int) -> str:
        return translator.translate_formula(
            f"{_column_letter(col_index)}{row_num}"
        ).lstrip("=")

    new_master_row, new_master_col, new_master_f = dependents[0]
    min_row = min(item[0] for item in dependents)
    max_row = max(item[0] for item in dependents)
    min_col = min(item[1] for item in dependents)
    max_col = max(item[1] for item in dependents)
    # 共享公式的 ``ref`` 左上角必须就是主控格本身——从属格靠「相对主控格的偏移」
    # 推出自己的公式，左上角指着一个已经不在组里的格子，Excel 打开时会判文件需要
    # 修复。剩下的从属格排成一列/一行时（绝大多数情况）新主控格天然就是左上角；
    # 排成二维块时（例如主控 B2、从属 C2/B3/C3）左上角是刚被改写掉的 B2，让不出
    # 一个合法的组——那就整组拆开，每格写回自己的完整公式，语义完全一样。
    can_stay_shared = min_row == new_master_row and min_col == new_master_col

    try:
        if can_stay_shared:
            new_master_f.text = _translate(new_master_row, new_master_col)
        else:
            expanded = [
                (dep_f, _translate(row_num, col_index))
                for row_num, col_index, dep_f in dependents
            ]
    except Exception as error:  # noqa: BLE001 - 公式无法平移时放弃改写更安全
        logger.warning(f"共享公式主控权让渡失败（{master_coord}）：{error}")
        return False

    if can_stay_shared:
        new_master_f.set("t", "shared")
        new_master_f.set("si", share_id)
        new_master_f.set(
            "ref",
            f"{_column_letter(min_col)}{min_row}:{_column_letter(max_col)}{max_row}",
        )
        return True

    for dep_f, text in expanded:
        dep_f.text = text
        dep_f.attrib.pop("t", None)
        dep_f.attrib.pop("si", None)
        dep_f.attrib.pop("ref", None)
    return True


# ══════════════════════════════════════════════════════════════════════════════
# drawing：行高变化后固定悬浮图片尺寸
# ══════════════════════════════════════════════════════════════════════════════
def _anchor_position(anchor, tag: str) -> tuple[int, int, int, int] | None:
    node = anchor.find(_xdr(tag))
    if node is None:
        return None
    try:
        col = int(node.findtext(_xdr("col")) or 0)
        col_off = int(node.findtext(_xdr("colOff")) or 0)
        row = int(node.findtext(_xdr("row")) or 0)
        row_off = int(node.findtext(_xdr("rowOff")) or 0)
    except (TypeError, ValueError):
        return None
    return col, col_off, row, row_off


def _anchor_absolute_pos(anchor) -> tuple[int, int] | None:
    """``<xdr:pos x= y=>`` 的绝对 EMU 坐标。"""
    node = anchor.find(_xdr("pos"))
    if node is None:
        return None
    try:
        return int(node.get("x") or 0), int(node.get("y") or 0)
    except (TypeError, ValueError):
        return None


def _locate_emu(
    value: int, span, limit: int, default_size: int, max_index: int
) -> tuple[int, int] | None:
    """把一维绝对 EMU 坐标换算成 ``(0-based 行/列下标, 格内偏移)``。

    ``span(index)`` 取 1-based 下标那一行/列的 EMU 尺寸，``limit`` 是逐格累加的
    上界（1-based，含）。调用方必须把 ``limit`` 取到「``<dimension>`` 边界」和
    「最后一个有显式尺寸定义的行/列」两者的较大值：显式行高/列宽完全可以落在
    ``<dimension>`` 之外——为了摆一张图把数据区下面几行拉高、右边几列拉宽是最
    普通的写法，而 ``<dimension>`` 只覆盖有内容的单元格，不会跟着变大。只累加
    到 ``<dimension>`` 就会把那些真实尺寸当成默认尺寸，图片被算到别的格子里。

    坐标落在 ``limit`` 之外也不能当成没依据——浮在数据区下方/右侧的图片（页脚
    logo、说明图）并不罕见，Excel 自己渲染时这些没有显式定义的行/列一律按
    ``sheetFormatPr`` 的默认尺寸算，我们照做即可：越过 ``limit`` 之后每格尺寸
    都相同（``default_size``），直接整除/取余闭式定位，不再逐格累加——坐标可能
    来自任意远的绝对定位，累加到 Excel 行列号上限（百万级）会是几十万次循环。

    ``default_size`` 为 0 或负数（异常工作簿，量不出默认尺寸）时不能拿它做除
    数，只能放弃外推。定位结果越过 ``max_index``（Excel 本身的行/列号上限，
    0-based）说明坐标本身是坏数据，一并放弃。这两种情况、以及 ``value`` 为负
    时，都返回 ``None``——交还调用方保持原样，好过瞎猜一个位置。
    """
    if value < 0:
        return None
    # <dimension ref> 是外部数据，行号位数不设限（畸形的 "A1:A99999999" 照收），
    # 循环内那条路径会直接把下标交出去，越界检查只拦得住外推那条。先夹住上界，
    # 两条路径就都不可能吐出 Excel 打不开的行列号。
    limit = min(limit, max_index + 1)
    cursor = 0
    for index in range(1, limit + 1):
        size = span(index)
        # 隐藏行/列尺寸为 0，直接跳过，坐标只会落在可见的那一格里。
        if size > 0 and cursor + size > value:
            return index - 1, value - cursor
        cursor += size

    if default_size <= 0:
        return None
    steps, offset = divmod(value - cursor, default_size)
    # limit 之内的下标用的是 index - 1；紧接着 limit 之后第一格的 0-based 下标
    # 正好是 limit 本身，所以外推起点直接从 limit 开始加 steps。
    located_index = limit + steps
    if located_index > max_index:
        return None
    return located_index, offset


def fix_drawing_anchors(
    drawing_root,
    geometry: _SheetGeometry,
    changed_rows: set[int],
    *,
    freeze_all: bool = False,
    new_geometry: _SheetGeometry | None = None,
    shortened: list[str] | None = None,
    text_box_geometry: _SheetGeometry | None = None,
) -> int:
    """把受行高变化影响的悬浮图片锚点改写成定尺寸 / 定位置的 oneCellAnchor。

    文本框另算：仍是两格锚定，右下角按 ``new_geometry``（调整行高之后）挪到原来的高度；
    碰到下面有内容的行只能截短，截短的文本框名字记进 ``shortened``。文本框原来多高按
    ``text_box_geometry`` 量（缺省同 ``geometry``）：写文本框时为放下译文加高过行，
    它的锚点是按加高后的行写的。

    ``geometry`` 必须是**调整行高之前**的几何，这样算出的 ext 才是原渲染尺寸。

    两类锚点各有各的病：

    * ``twoCellAnchor`` 左上右下各钉一格，行一变高就被两个角拽着拉伸变形；
    * ``absoluteAnchor`` 钉的是相对整表原点的绝对坐标，上方行变高后格子整体下移，
      图片却纹丝不动，最后盖到不相干的内容上。

    ``absoluteAnchor`` 改写成 ``oneCellAnchor``（只钉左上角 + 原尺寸），图片跟着
    所在单元格走，不再错位。``twoCellAnchor`` 在给了 ``new_geometry`` 时仍是两格锚定，
    只把右下角挪到新行高下原来的高度：宽度跟着列走（列我们不动），不按 Windows 字宽
    估算写死——Mac 上那样会窄一截。只有 ``freeze_all`` 时才改成定尺寸。

    ``freeze_all=True`` 表示调用方之后还要交给 Excel COM 做整表 autofit——那一刀
    会重排 used range 里的**所有**行高，我们无从预知哪些行会变，只能把整张表的悬浮
    图片全部冻结。代价是没人动过的行上的图片从此也不随行高缩放，这是预期语义。

    返回被冻结/改写的锚点数量。
    """
    if not changed_rows and not freeze_all:
        return 0

    frozen = 0
    for anchor in list(drawing_root):
        tag = _local(anchor)
        if tag == "twoCellAnchor":
            frozen += _freeze_two_cell_anchor(
                anchor,
                geometry,
                changed_rows,
                freeze_all=freeze_all,
                new_geometry=new_geometry,
                shortened=shortened,
                text_box_geometry=text_box_geometry,
            )
        elif tag == "absoluteAnchor":
            frozen += _freeze_absolute_anchor(
                anchor, geometry, changed_rows, freeze_all=freeze_all
            )
    return frozen


def _freeze_two_cell_anchor(
    anchor,
    geometry: _SheetGeometry,
    changed_rows: set[int],
    *,
    freeze_all: bool,
    new_geometry: _SheetGeometry | None = None,
    shortened: list[str] | None = None,
    text_box_geometry: _SheetGeometry | None = None,
) -> int:
    start = _anchor_position(anchor, "from")
    end = _anchor_position(anchor, "to")
    if start is None or end is None:
        return 0
    from_col, from_col_off, from_row, from_row_off = start
    to_col, to_col_off, to_row, to_row_off = end
    # drawing 里的行列是 0-based；图片高度只取决于 [from_row, to_row) 这些行。
    if not freeze_all and not any(
        (row + 1) in changed_rows for row in range(from_row, to_row)
    ):
        return 0

    cx = sum(geometry.col_emu(col + 1) for col in range(from_col, to_col))
    cx += to_col_off - from_col_off
    cy = sum(geometry.row_emu(row + 1) for row in range(from_row, to_row))
    cy += to_row_off - from_row_off
    cx = max(int(cx), 1)
    cy = max(int(cy), 1)

    if _is_text_box_anchor(anchor):
        # 文本框不改成定尺寸：宽度会被写死成按 Windows 字宽算的磅值，Mac 上列比这宽，
        # 框就窄了一截、折行变多（Mac 实测窄约 6%）。仍用两格锚定、宽度跟着列走，
        # 只把右下角挪到新行高下同样的高度，行变矮时框不跟着变矮、把字裁掉。
        if new_geometry is None:
            return 0
        if text_box_geometry is not None:
            cy = sum(text_box_geometry.row_emu(row + 1) for row in range(from_row, to_row))
            cy = max(int(cy + to_row_off - from_row_off), 1)
        last_col = to_col if to_col_off > 0 else to_col - 1
        if _reanchor_bottom(
            anchor,
            new_geometry,
            from_row,
            from_row_off + cy,
            stop=_first_filled_row(new_geometry, to_row + 1, from_col, max(from_col, last_col)),
        ) and shortened is not None:
            shortened.append(_anchor_shape_name(anchor))
        return 1

    if not freeze_all and new_geometry is not None:
        # 图片同理：只是我们改了行高时，仍用两格锚定，右下角挪到新行高下同样的高度。
        # 改成定尺寸会把宽度按 Windows 字宽写死，Mac 上列更宽，图片就窄了一截
        # （Mac 实测 106 磅变 88.5 磅）；列我们不动，宽度跟着列走才对。
        _reanchor_bottom(anchor, new_geometry, from_row, from_row_off + cy)
        return 1

    one_cell = etree.Element(_xdr("oneCellAnchor"))
    from_node = anchor.find(_xdr("from"))
    to_node = anchor.find(_xdr("to"))
    one_cell.append(from_node)
    ext = etree.SubElement(one_cell, _xdr("ext"))
    ext.set("cx", str(cx))
    ext.set("cy", str(cy))
    for child in list(anchor):
        if child is to_node:
            continue
        one_cell.append(child)

    _sync_shape_extent(one_cell, cx, cy)

    parent = anchor.getparent()
    parent.replace(anchor, one_cell)
    return 1


def _reanchor_bottom(
    anchor, geometry: _SheetGeometry, row: int, offset_emu: int, *, stop: int | None = None
) -> bool:
    """把两格锚定的右下角放到第 ``row`` 行（0 起）顶部往下 ``offset_emu`` 处，按 ``geometry`` 的行高走。

    ``stop``：最多到这一行（0 起）的顶部为止——那一行有内容，框不能盖过去。返回是否被它截短。
    """
    capped = False
    for _ in range(1_048_576):
        if stop is not None and row >= stop:
            capped = row > stop or offset_emu > 0
            row, offset_emu = stop, 0
            break
        height = geometry.row_emu(row + 1)
        if height > 0 and offset_emu < height:
            break
        offset_emu -= max(0, height)
        row += 1
    end = anchor.find(_xdr("to"))
    end.find(_xdr("row")).text = str(row)
    end.find(_xdr("rowOff")).text = str(max(0, int(offset_emu)))
    return capped


def _first_filled_row(geometry: _SheetGeometry, first_row: int, first_col: int, last_col: int) -> int | None:
    """从第 ``first_row`` 行（0 起）往下，框所在列（0 起）里第一行有内容的行号；没有返回 None。"""
    best: int | None = None
    for cell in geometry._root.iter(_m("c")):
        match = re.fullmatch(r"\$?([A-Za-z]{1,3})\$?(\d+)", str(cell.get("r") or ""))
        if not match:
            continue
        row, col = int(match.group(2)) - 1, _column_index(match.group(1)) - 1
        if row < first_row or not (first_col <= col <= last_col) or (best is not None and row >= best):
            continue
        value = cell.find(_m("v"))
        inline = cell.find(_m("is"))
        if (
            cell.find(_m("f")) is not None
            or (value is not None and (value.text or "").strip())
            or (inline is not None and any((t.text or "").strip() for t in inline.iter(_m("t"))))
        ):
            best = row
    return best


def _anchor_shape_name(anchor) -> str:
    props = anchor.find(f"{_xdr('sp')}/{_xdr('nvSpPr')}/{_xdr('cNvPr')}")
    return str(props.get("name") or "") if props is not None else ""


def _is_text_box_anchor(anchor) -> bool:
    """锚点下是一个带文字的形状（文本框、带字的图形），不是图片。"""
    sp = anchor.find(_xdr("sp"))
    if sp is None:
        return False
    tx_body = sp.find(_xdr("txBody"))
    if tx_body is None:
        return False
    return any((t.text or "").strip() for t in tx_body.iter(f"{{{NS_A}}}t"))


def _freeze_absolute_anchor(
    anchor,
    geometry: _SheetGeometry,
    changed_rows: set[int],
    *,
    freeze_all: bool,
) -> int:
    """把 absoluteAnchor 按**调整前**的几何反查成 oneCellAnchor，尺寸原样保留。"""
    position = _anchor_absolute_pos(anchor)
    ext_node = anchor.find(_xdr("ext"))
    if position is None or ext_node is None:
        return 0
    extent = geometry.extent()
    if extent is None:
        return 0  # 几何信息不全，不瞎猜
    max_row, max_col = extent

    # 逐格累加的范围要盖住最后一个显式定义过尺寸的行/列，而不是止步于
    # <dimension>——两者谁大用谁，理由见 _SheetGeometry.last_sized_row()。
    row_limit = max(max_row, geometry.last_sized_row())
    col_limit = max(max_col, geometry.last_sized_col())

    x_emu, y_emu = position
    located_col = _locate_emu(
        x_emu,
        geometry.col_emu,
        col_limit,
        geometry.default_col_emu(),
        EXCEL_MAX_COL_INDEX,
    )
    located_row = _locate_emu(
        y_emu,
        geometry.row_emu,
        row_limit,
        geometry.default_row_emu(),
        EXCEL_MAX_ROW_INDEX,
    )
    if located_col is None or located_row is None:
        return 0  # 坐标是负数，或外推后仍越过 Excel 行列号上限，坏数据，保持原样
    col_index, col_off = located_col
    row_index, row_off = located_row

    # 只有当**上方**有行变高时绝对坐标才会漂移；同一行内变高不影响该行的顶边。
    if not freeze_all and not any(row < row_index + 1 for row in changed_rows):
        return 0

    one_cell = etree.Element(_xdr("oneCellAnchor"))
    from_node = etree.SubElement(one_cell, _xdr("from"))
    for tag, value in (
        ("col", col_index),
        ("colOff", col_off),
        ("row", row_index),
        ("rowOff", row_off),
    ):
        etree.SubElement(from_node, _xdr(tag)).text = str(value)
    pos_node = anchor.find(_xdr("pos"))
    for child in list(anchor):
        if child is pos_node:
            continue
        one_cell.append(child)  # ext 原样搬过来，尺寸不动

    parent = anchor.getparent()
    parent.replace(anchor, one_cell)
    return 1


def _sync_shape_extent(anchor, cx: int, cy: int) -> None:
    """oneCellAnchor 下**顶层**形状的 xfrm/ext 跟着改，避免渲染器读到 0 尺寸。

    只认锚点的直接子元素。组合图形（``xdr:grpSp``）内部每个子形状都有自己的
    ``a:xfrm/a:ext``，递归下钻会把它们统统覆盖成整组的尺寸——组里所有子形状
    被撑成一样大、叠在一起，图彻底毁掉。组的 ``a:chExt`` 也不动：改外框 ext
    而保留 chExt，正是 DrawingML 里「整组等比缩放」的写法，子形状的相对位置
    与大小由渲染器按两者的比例算出来。
    """
    for shape in anchor:
        for ext in _top_level_shape_extents(shape):
            ext.set("cx", str(cx))
            ext.set("cy", str(cy))


def _top_level_shape_extents(shape) -> list:
    """取一个顶层形状自己的 ``a:ext``（不含它内部嵌套的任何形状）。"""
    if _local(shape) not in _SHAPE_TAGS:
        return []
    extents = []
    # xdr:graphicFrame 的变换直挂在 xdr:xfrm 上，其余形状挂在 spPr/grpSpPr 里。
    xfrms = [shape.find(_xdr("xfrm"))]
    for props_tag in ("spPr", "grpSpPr"):
        props = shape.find(_xdr(props_tag))
        if props is not None:
            xfrms.append(props.find(f"{{{NS_A}}}xfrm"))
    for xfrm in xfrms:
        if xfrm is None:
            continue
        ext = xfrm.find(f"{{{NS_A}}}ext")
        if ext is not None:
            extents.append(ext)
    return extents


# ══════════════════════════════════════════════════════════════════════════════
# 分表处理
# ══════════════════════════════════════════════════════════════════════════════
@dataclass
class _SheetEntry:
    name: str
    part: str


@dataclass
class _SheetSnapshot:
    name: str
    part: str
    sheet_xml: bytes
    rels_xml: bytes | None
    owned_parts: dict[str, bytes] = field(default_factory=dict)
    owned_rels: dict[str, bytes] = field(default_factory=dict)
    #: 绘图再往下挂的部件（图表、新式图表、SmartArt、图表内嵌的工作簿和样式……）的原始字节和关系：
    #: 原文分表要各拿一份。两张绘图共用同一个图表部件，真 Excel 打开会「修复」、把两张绘图都删掉。
    #: 图片（媒体）可以共用，不在这里。
    nested_parts: dict[str, tuple[bytes, bytes | None]] = field(default_factory=dict)


@dataclass
class _SheetOutcome:
    review_marked: int = 0
    review_skipped: int = 0
    shrunk_cells: int = 0
    mutated_cells: int = 0
    removed_formula: bool = False
    anchor_frozen_count: int = 0
    truncated_positions: list[str] = field(default_factory=list)
    # 有译文在手、但因为是错误值而按原样保留的单元格坐标。
    error_positions: list[str] = field(default_factory=list)
    # 按片段写回的富文本格；其中译文也按标记分了片段的
    rich_cells: int = 0
    marked_cells: int = 0


def _process_sheet(
    package: _Package,
    entry: _SheetEntry,
    *,
    shared_strings: list[str],
    styles: _Styles,
    translations: dict[str, str],
    formula_display_value_backfill: bool,
    lock_row_height: bool,
    review_enabled: bool,
    review_mark_map: dict[str, str],
    review_color_map: dict[str, str],
    fill_policy: str,
    review_positions: list[dict[str, str]] | None,
    log_callback,
    output_translation_only: bool = False,
    allowed_coordinates: set[str] | None = None,
    external_autofit_planned: bool = False,
    min_row_heights: dict[int, float] | None = None,
    shared_items: list | None = None,
    marked_translations: dict[str, tuple[str, str]] | None = None,
    formula_text: FormulaTextCheck | None = None,
    tables: TableSync | None = None,
) -> _SheetOutcome:
    data = package.read(entry.part)
    if data is None:
        return _SheetOutcome()

    root = _parse(data)
    geometry = _SheetGeometry(root)
    shared_formulas = _SharedFormulaIndex(root)
    outcome = _SheetOutcome()
    dirty = False

    # 行高估算需要整表的最终文本，未改动的单元格也要算进去：(列号, 文本, 样式号)。
    row_texts: dict[int, list[tuple[int, str, int]]] = {}
    # 但只有本次真被改写过的行才允许动行高，见 _auto_adjust_row_heights。
    mutated_rows: set[int] = set()
    merges = _merge_ranges(root)
    merge_blocked = _merge_blocked_columns(merges)

    for row_num, row in _iter_rows(root):
        collected: list[tuple[int, str, int]] = []
        # 本行有内容的列（含合并区域占住的列）：不换行的格只能往右借到下一格之前。
        occupied = sorted(
            {col for _, col, c in _iter_cells(row, row_num) if _cell_has_content(c)}
            | merge_blocked.get(row_num, set())
        )
        for _, col_index, cell in _iter_cells(row, row_num):
            formula_el = _cell_formula(cell)

            # WPS 嵌入图片公式：整格不动，也不参与行高估算。
            if _is_dispimg_formula(formula_el):
                continue
            # 富数据（「置于单元格内」的图片等）单元格：整格不动。
            if cell.get("vm") is not None:
                text = (
                    _cell_display_text(cell, shared_strings)
                    if formula_el is not None
                    else _cell_static_text(cell, shared_strings)
                )
                if formula_text is not None:
                    formula_text.cell(entry.name, row_num, col_index, formula_el, text, text, saved=_saved_value(cell, shared_strings))
                if text:
                    collected.append((col_index, text, _cell_style_index(cell)))
                continue

            # 这里取的是「屏幕上显示成什么样」，只服务于行高估算。公式单元格显示的是
            # 计算结果，不是 "=SUMIFS(...)" 那一长串源码——拿源码去算换行会把行撑高。
            if formula_el is not None:
                current_text = _cell_display_text(cell, shared_strings)
            else:
                current_text = _cell_static_text(cell, shared_strings)

            final_text = current_text

            source_text = _resolve_source_text(
                cell,
                formula_el,
                shared_strings,
                formula_display_value_backfill,
            )
            # 手上正好有这格错误值的「译文」，说明它已经被送去翻译过一轮了。写是
            # 不写的（见 _is_error_cell），但得在任务日志里说一声，别让用户对着一格
            # 没跟着译的 #N/A 猜是不是漏了。
            if (
                source_text is None
                and _is_error_cell(cell)
                and current_text
                and current_text.strip() in translations
            ):
                outcome.error_positions.append(
                    f"{entry.name}!{_column_letter(col_index)}{row_num}"
                )
            position_allowed = (
                allowed_coordinates is None
                or f"{_column_letter(col_index)}{row_num}" in allowed_coordinates
            )
            # 公式格的产品约定是「译文以值覆盖公式」（原公式在「_原文」分表和
            # 原始文件里都完好）：「公式显示值回填」开着时全量与补译同一条规则，
            # 按显示值命中译文就整格覆盖成静态双语文本。回填关闭才保护公式，而
            # 这一格根本不该有原文——_resolve_source_text 已经返回 None，抽取端
            # （TaskRunner._collect_texts）和补译计划（excel_coverage 的
            # _classify_excel_cell）也都是「公式源码不送翻」。这里再按坐标兜一层，
            # 防止将来把上面的判定改回去：任何一层算错，都不该把 <f> 删掉换成
            # 静态译文。
            if formula_el is not None and not formula_display_value_backfill:
                position_allowed = False
            mutation = (
                _plan_cell_mutation(
                    source_text,
                    translations=translations,
                    output_translation_only=output_translation_only,
                    review_enabled=review_enabled,
                    review_mark_map=review_mark_map,
                )
                if position_allowed
                else None
            )

            # 共享公式的主控权让不出去 → 整格放弃改写，连底色都不涂。判定必须赶在
            # 涂色之前：涂了色又没有译文，用户看到的是一格无缘无故变了颜色，而放弃
            # 的原因只躺在 loguru 里，任务日志一个字都查不到。
            if mutation is not None and mutation[0] is not None and formula_el is not None:
                if not _promote_shared_formula(shared_formulas, formula_el):
                    if log_callback:
                        log_callback(
                            f"[WARN] {entry.name}!{_column_letter(col_index)}{row_num} 的公式与其他单元格共用，为避免破坏公式，"
                            "该单元格保持原样（未写入译文）"
                        )
                    mutation = None

            # 「表格」的标题格：列名同步进表格定义，重名的加序号，超长的整格保持原文。
            if tables is not None and mutation is not None and mutation[0] is not None:
                planned = sanitize_cell_text(mutation[0])[0]
                claimed = tables.claim(entry.part, row_num, col_index, planned)
                if claimed is None:
                    if log_callback:
                        log_callback(
                            f"[WARN] {entry.name}!{_column_letter(col_index)}{row_num} 是表格的列标题，"
                            f"加上译文超过 Excel 列标题上限 {MAX_COLUMN_NAME_LEN} 字，该单元格保持原文"
                        )
                    mutation = None
                elif claimed != planned:
                    mutation = (claimed, mutation[1])

            if mutation is not None:
                new_text, mark_kind = mutation
                base_index = _cell_style_index(cell)
                fill_argb: str | None = None
                font_color_argb: str | None = None
                font_size: float | None = None

                applied = False
                if mark_kind:
                    applied, fill_argb, font_color_argb = _plan_review_mark(
                        styles,
                        base_index,
                        mark_kind,
                        review_color_map=review_color_map,
                        fill_policy=fill_policy,
                    )
                    _record_review_position(
                        review_positions,
                        entry.name,
                        f"{_column_letter(col_index)}{row_num}",
                        mark_kind,
                        applied,
                        bool(font_color_argb),
                    )
                    if applied:
                        outcome.review_marked += 1
                    else:
                        outcome.review_skipped += 1

                if new_text is not None:
                    coordinate = f"{_column_letter(col_index)}{row_num}"
                    new_text, illegal_removed, truncated = sanitize_cell_text(new_text)
                    if illegal_removed and log_callback:
                        log_callback(
                            f"[WARN] {entry.name}!{coordinate} 译文里有 {illegal_removed} 个无法保存的特殊字符，"
                            "已删除后写入"
                        )
                    if truncated:
                        outcome.truncated_positions.append(
                            f"{entry.name}!{coordinate}"
                        )
                        if log_callback:
                            log_callback(
                                f"[WARN] {entry.name}!{coordinate} 原文加译文超过 Excel 单元格上限 {MAX_CELL_TEXT_LEN} 字，"
                                f"已截去 {truncated} 字（否则 Excel 会将整个文件视为已损坏）"
                            )
                    # 富文本格（一格里有几种格式）：按片段写，原文照抄、译文按标记分片段
                    rich = (
                        rich_cell(string_item_runs(_cell_string_item(cell, shared_items or [])))
                        if not truncated
                        else None
                    )
                    rich_plan = (
                        plan_rich_runs(
                            rich,
                            cell_text=new_text,
                            source_text=source_text,
                            separator=BILINGUAL_SEPARATOR,
                            bilingual=(
                                not output_translation_only
                                and new_text.startswith(source_text + BILINGUAL_SEPARATOR)
                            ),
                            marked_entry=(marked_translations or {}).get(rich.plain_text),
                        )
                        if rich is not None
                        else None
                    )
                    if rich_plan is not None:
                        if _clear_cell_value(cell):
                            outcome.removed_formula = True
                        write_rich_inline(cell, rich_plan[0])
                        outcome.rich_cells += 1
                        outcome.marked_cells += int(rich_plan[1])
                    elif _set_cell_inline_text(cell, new_text):
                        outcome.removed_formula = True
                    final_text = new_text
                    dirty = True
                    outcome.mutated_cells += 1
                    mutated_rows.add(row_num)

                    merge_end = merges.get((row_num, col_index))
                    # 锁定行高时双语那一格要两行才放得下（LibreOffice / WPS 照换行符显示），
                    # 行高又不能加，只能照旧换行缩字号。
                    keep_unwrapped = (
                        merge_end is None
                        and not (lock_row_height and BILINGUAL_SEPARATOR in new_text)
                        and _fits_by_spilling(
                            current_text or "",
                            new_text,
                            col_index,
                            occupied,
                            geometry=geometry,
                            styles=styles,
                            style_index=base_index,
                        )
                    )
                    if lock_row_height and not keep_unwrapped:
                        last_row, last_col = merge_end or (row_num, col_index)
                        size, reached_floor = _shrink_font_for_locked_row(
                            new_text,
                            col_width=geometry.span_width(col_index, last_col)
                            or geometry.col_width(col_index),
                            row_height=geometry.span_height(row_num, last_row)
                            or geometry.row_height(row_num),
                            font_size=styles.font_size(base_index),
                        )
                        if size is not None:
                            font_size = size
                        outcome.shrunk_cells += 1
                        if reached_floor and log_callback:
                            # 原字号本来就小于触底阈值时下界是它自己（只减不增），
                            # 报出来的必须是这一格真实的最小字号，不是全局阈值。
                            floor_size = (
                                size if size is not None else styles.font_size(base_index)
                            )
                            log_callback(
                                f"[WARN] {entry.name}!{_column_letter(col_index)}{row_num} "
                                f"缩至最小字号 {floor_size:.1f}pt 仍可能无法完全显示"
                            )
                        # 缩到底仍放不下：要人去调行高或删减文字，进复核清单并标底色
                        # （复核标记关闭时只留上面的日志，和其他复核类别一致）
                        if reached_floor and review_enabled:
                            coordinate = f"{_column_letter(col_index)}{row_num}"
                            if mark_kind:
                                # 已因别的原因标过：清单里再列一条，不重复涂色
                                _record_review_position(
                                    review_positions,
                                    entry.name,
                                    coordinate,
                                    REVIEW_MARK_LOCKED_ROW_OVERFLOW,
                                    applied,
                                    bool(font_color_argb),
                                )
                            else:
                                applied, fill_argb, font_color_argb = _plan_review_mark(
                                    styles,
                                    base_index,
                                    REVIEW_MARK_LOCKED_ROW_OVERFLOW,
                                    review_color_map=review_color_map,
                                    fill_policy=fill_policy,
                                )
                                _record_review_position(
                                    review_positions,
                                    entry.name,
                                    coordinate,
                                    REVIEW_MARK_LOCKED_ROW_OVERFLOW,
                                    applied,
                                    bool(font_color_argb),
                                )
                                if applied:
                                    outcome.review_marked += 1
                                else:
                                    outcome.review_skipped += 1

                    new_index = styles.resolve(
                        base_index,
                        wrap_text=not keep_unwrapped,
                        fill_argb=fill_argb,
                        font_color_argb=font_color_argb,
                        font_size=font_size,
                    )
                    _set_cell_style_index(cell, new_index)
                    if rich_plan is not None and (font_size is not None or font_color_argb):
                        base_size = styles.font_size(base_index)
                        restyle_runs(
                            cell.find(_m("is")),
                            size_ratio=(font_size / base_size) if font_size is not None and base_size else None,
                            font_color_argb=font_color_argb,
                        )
                elif fill_argb or font_color_argb:
                    new_index = styles.resolve(
                        base_index,
                        fill_argb=fill_argb,
                        font_color_argb=font_color_argb,
                    )
                    _set_cell_style_index(cell, new_index)
                    dirty = True

            if formula_text is not None:
                saved = _saved_value(cell, shared_strings) if formula_el is not None else None
                formula_text.cell(entry.name, row_num, col_index, formula_el, current_text, final_text, saved=saved)

            if final_text:
                collected.append((col_index, final_text, _cell_style_index(cell)))

        if collected:
            row_texts[row_num] = collected

    changed_rows: set[int] = set()
    if not lock_row_height:
        changed_rows, touched_rows = _auto_adjust_row_heights(
            root, geometry, row_texts, mutated_rows, styles, merges
        )
        dirty = dirty or touched_rows
        # 文本框放不下时加高过的行（见 xlsx_embedded_text._grow_shape）：取两者较大的。
        if min_row_heights:
            raised = _raise_row_heights(root, geometry, min_row_heights)
            changed_rows |= raised
            dirty = dirty or bool(raised)

    # 锁定行高时行高压根不变，没有任何锚点需要动。
    # 否则：调用方若还要跑 Excel COM 的整表 autofit，我们预知不了它会改哪些行，
    # 只能整表冻结；不跑 autofit 时仍然只冻结自己改过的那些行。
    freeze_all = external_autofit_planned and not lock_row_height
    if changed_rows or freeze_all:
        shortened: list[str] = []
        outcome.anchor_frozen_count = _patch_sheet_drawing(
            package,
            entry,
            root,
            geometry,
            changed_rows,
            freeze_all=freeze_all,
            shortened=shortened,
            text_box_geometry=geometry.with_row_heights(min_row_heights) if min_row_heights else None,
        )
        # 行变矮后文本框保不住原高度（下面紧挨着内容）：字可能被裁，列入复核。
        if review_positions is not None and shortened:
            from core.xlsx_embedded_text import (
                REVIEW_ACTION_LISTED_ONLY,
                REVIEW_CATEGORY_SHAPE_OVERFLOW,
            )

            for name in shortened:
                item = {
                    "worksheet": entry.name,
                    "cell": name,
                    "category": REVIEW_CATEGORY_SHAPE_OVERFLOW,
                    "action": REVIEW_ACTION_LISTED_ONLY,
                }
                if item not in review_positions:
                    review_positions.append(item)

    if dirty:
        package.write(entry.part, _serialize(root))

    return outcome


def _resolve_source_text(
    cell,
    formula_el,
    shared_strings: list[str],
    formula_display_value_backfill: bool,
) -> str | None:
    if formula_el is None:
        # 错误值不是正文，改写它等于把 Excel 的计算结果换成一段译文。
        if _is_error_cell(cell):
            return None
        return _cell_static_text(cell, shared_strings)
    if not formula_display_value_backfill:
        # 回填关闭 = 用户要保住公式。这一格的「文本」只剩公式源码，不是正文——
        # 抽取端（TaskRunner._collect_texts）和补译计划（excel_coverage 的
        # _classify_excel_cell）都按「公式源码不送翻」跳过它，写入端也不能把它
        # 拼成 "=公式源码" 交给 _plan_cell_mutation：那串一旦命中译文（旧词条、
        # 别处同名的文本），整格会被换成静态文本，<f> 直接丢掉。
        return None
    # 回填模式下取的是公式的显示值——算出来是 #N/A 的公式格同理不能动。
    if _is_error_cell(cell):
        return None
    return _cell_display_text(cell, shared_strings)


def _plan_cell_mutation(
    source_text: str | None,
    *,
    translations: dict[str, str],
    review_enabled: bool,
    review_mark_map: dict[str, str],
    output_translation_only: bool = False,
) -> tuple[str | None, str | None] | None:
    """复刻旧写入路径的判定顺序。返回 ``(新文本或 None, 标记类型或 None)``。"""
    if source_text is None:
        return None

    # 「这一格里的文本值不值得送去翻译」由抽取端的 ``should_translate`` 判定，写入端
    # 不再重判一次：能走到这里，说明上游（词条收集 / 补译计划 / 复核仲裁）已经按这一
    # 格的**完整文字**备好了译文，那就是点了名要改写这一格。
    #
    # 重判会误伤复核改判过的格子：它们里面躺的是「原文＋可疑译文」，建键用的是整串，
    # 目标语是中文时这串必然含中文 → ``should_translate`` 判 False → 直接 return
    # None，译文和复核底色一起丢。复核那次 API 钱付过了，文件却一个字都没改。
    #
    # 重判对正常格子本来就是恒真：译文表的键就是抽取端过完筛子留下的那些文本，同一段
    # 文本再判一次结果必然一样。
    source_key = source_text.strip()
    translated = translations.get(source_key)
    if translated is None:
        return None

    mark_kind = review_mark_map.get(source_key)

    if is_replace_translation(translated):
        final_text = extract_replace_translation(translated).strip()
        if not final_text:
            return (None, mark_kind) if mark_kind else None
        return final_text, mark_kind

    if not translated:
        return (None, mark_kind) if mark_kind else None

    retained_original = source_key.lower() == translated.strip().lower()
    if review_enabled and retained_original and not mark_kind:
        mark_kind = MIXED_MARK_UNRESOLVED
    if retained_original:
        return (None, mark_kind) if mark_kind else None

    if output_translation_only:
        return translated.strip(), mark_kind
    return source_text + BILINGUAL_SEPARATOR + translated, mark_kind


def _plan_review_mark(
    styles: _Styles,
    base_index: int,
    mark_kind: str,
    *,
    review_color_map: dict[str, str],
    fill_policy: str,
) -> tuple[bool, str | None, str | None]:
    """返回 ``(是否算标记成功, 填充色 ARGB, 字色 ARGB)``。"""
    fill_color = review_color_map.get(mark_kind)
    if not fill_color:
        return False, None, None

    has_existing_fill = styles.has_fill(base_index)
    if has_existing_fill and fill_policy == "skip":
        return False, None, None
    if has_existing_fill and fill_policy == "red_font":
        return True, None, to_excel_argb(_EXCEL_REVIEW_RISK_FONT_COLOR)
    return True, to_excel_argb(fill_color), None


def _record_review_position(
    collector: list[dict[str, str]] | None,
    worksheet: str,
    coordinate: str,
    category: str,
    applied: bool,
    red_font: bool,
) -> None:
    if collector is None:
        return
    if not applied:
        action = "preserved_existing_fill"
    elif red_font:
        action = "marked_red_font"
    else:
        action = "marked_fill"
    collector.append(
        {
            "worksheet": worksheet,
            "cell": coordinate,
            "category": category,
            "action": action,
        }
    )


def _cell_style_index(cell) -> int:
    try:
        return int(cell.get("s") or 0)
    except ValueError:
        return 0


def _set_cell_style_index(cell, index: int) -> None:
    if index:
        cell.set("s", str(index))
    else:
        cell.attrib.pop("s", None)


def _shrink_font_for_locked_row(
    text: str,
    *,
    col_width: float,
    row_height: float,
    font_size: float,
) -> tuple[float | None, bool]:
    """锁定行高模式：逐步缩字号。返回 ``(新字号或 None, 是否触底且仍装不下)``。"""
    current_size = float(font_size or BASE_FONT_SIZE_PT)
    step = float(PRINT_GUARD_FONT_STEP)
    original_size = current_size
    # 触底阈值不能高于这一格原本的字号：原字号已经小于 6pt 时（角标、备注行常见），
    # 按 6pt 触底会把 4pt 直接「缩」成 6pt——本该缩小的一格反而被放大，行高又锁死，
    # 结果是原本显示得下的内容被挤没了。原字号更小就以它自己为下界，只减不增。
    min_size = min(float(PRINT_GUARD_FONT_FLOOR), current_size)

    while True:
        chars_per_line = estimate_chars_per_line(col_width, current_size)
        required_lines = estimate_required_lines(text, chars_per_line)
        visible_lines = estimate_max_visible_lines(row_height, current_size)
        if required_lines <= visible_lines:
            break
        if current_size <= min_size:
            current_size = min_size
            break
        current_size = max(min_size, round(current_size - step, 2))

    reached_floor = current_size <= min_size and estimate_required_lines(
        text, estimate_chars_per_line(col_width, current_size)
    ) > estimate_max_visible_lines(row_height, current_size)

    new_size = None if current_size == original_size else current_size
    return new_size, reached_floor


def _merge_ranges(root) -> dict[tuple[int, int], tuple[int, int]]:
    """分表的合并区域，按左上角索引：``(首行, 首列) → (末行, 末列)``。写坏的 ref 跳过。"""
    ranges: dict[tuple[int, int], tuple[int, int]] = {}
    merge_cells = root.find(_m("mergeCells"))
    if merge_cells is None:
        return ranges
    for merge in merge_cells.findall(_m("mergeCell")):
        first, _, last = str(merge.get("ref") or "").partition(":")
        start = _split_coordinate(first.strip())
        end = _split_coordinate((last or first).strip())
        if start is None or end is None:
            continue
        top, bottom = sorted((start[0], end[0]))
        left, right = sorted((start[1], end[1]))
        ranges[(top, left)] = (bottom, right)
    return ranges


def _merge_blocked_columns(
    merges: dict[tuple[int, int], tuple[int, int]],
) -> dict[int, set[int]]:
    """每一行里被合并区域占住的列：不换行的文字溢出时不会越过合并单元格。"""
    blocked: dict[int, set[int]] = {}
    for (top, left), (bottom, right) in merges.items():
        if (bottom - top + 1) * (right - left + 1) > 4096:
            continue  # 整片整片的合并很少见，也不值得展开
        for row_num in range(top, bottom + 1):
            blocked.setdefault(row_num, set()).update(range(left, right + 1))
    return blocked


def _merge_covered_cells(merges: dict[tuple[int, int], tuple[int, int]]) -> set[tuple[int, int]]:
    """合并区域里除左上角之外的格：Excel 不显示它们的内容。"""
    covered: set[tuple[int, int]] = set()
    for (top, left), (bottom, right) in merges.items():
        if (bottom - top + 1) * (right - left + 1) > 4096:
            continue
        for row_num in range(top, bottom + 1):
            for col_index in range(left, right + 1):
                if (row_num, col_index) != (top, left):
                    covered.add((row_num, col_index))
    return covered


def _cell_has_content(cell) -> bool:
    return any(_local(child) in {"v", "is", "f"} for child in cell)


def _fits_by_spilling(
    original_text: str,
    text: str,
    col_index: int,
    occupied: list[int],
    *,
    geometry: _SheetGeometry,
    styles: _Styles,
    style_index: int,
) -> bool:
    """原本就靠往右边空格子溢出才显示得全的格（没合并的标题最常见），译文照样一行溢出放得下吗。

    放得下就保持不换行：强行打开自动换行会让它挤在自己那一列里折成很多行，
    把整行撑得老高。原文在本列里本来就（差不多）放得下的普通格不算——那是正常的数据格，
    照旧打开自动换行，译文在本列里折行。只看左对齐 / 常规对齐，居中、右对齐的
    溢出方向不同，照旧换行。Excel 不换行时不显示换行符，双语的原文和译文接在
    一行里，所以按整串算宽度。
    """
    wrap, horizontal = styles.alignment(style_index)
    if wrap or horizontal not in {"", "general", "left"} or "\n" in original_text:
        return False
    size = styles.font_size(style_index)
    # 只差一点放不下的（估算本身有误差）当普通格处理，明显溢出才算。
    own_room = estimate_chars_per_line(geometry.col_width(col_index), size)
    if estimate_text_units(original_text) <= own_room * SPILL_MIN_OVERFLOW:
        return False
    # 译文比原文长出太多（长段说明、备注）时一行拖出去老远，不如在本列里折行。
    if estimate_text_units(text) > estimate_text_units(original_text) * SPILL_MAX_GROWTH:
        return False
    following = next((col for col in occupied if col > col_index), None)
    last_col = col_index + SPILL_MAX_COLUMNS if following is None else following - 1
    if last_col <= col_index:
        return False
    return estimate_text_units(text) <= estimate_chars_per_line(geometry.span_width(col_index, last_col), size)


def _auto_adjust_row_heights(
    root,
    geometry: _SheetGeometry,
    row_texts: dict[int, list[tuple[int, str, int]]],
    mutated_rows: set[int],
    styles: _Styles,
    merges: dict[tuple[int, int], tuple[int, int]] | None = None,
) -> tuple[set[int], bool]:
    """自动调整行高以适配双语内容。

    只动 ``mutated_rows`` —— 本次真的写过译文的那些行。原文里手工设过行高、
    这次一个字都没翻的行必须原样留着：它现在的高度是用户自己排的版，我们凭
    「估算出会换行」就改写它，等于拿翻译任务去破坏未翻译区域的排版。

    合并单元格（左上角那格）按整个合并区域的宽度估算换行：只拿它自己那一列的宽度
    去算，横跨整表的标题行会被估成十几行、撑到上百磅。跨多行的合并区域比的是
    这几行加起来的高度，不够时只把最后一行补高差额，不去单独撑高首行。

    只加不减：估算值不比现有行高（没写 ``ht`` 的行按分表默认行高算）高时原样不动。
    翻译只会往格里加字，把原本排得更高的行压矮只会把内容挤掉。

    每行能放几个字按这一格的字号算（大字号标题一行放得少），汉字按两个多西文字符宽算。
    合并区域里被盖住的格、没开自动换行的格不会折行，不按列宽去估：后者只按它自带的
    换行符分行（LibreOffice / WPS 会照换行符显示）。

    返回 ``(高度真的变了的行号集合, 是否写过行属性)``。前者用于判断哪些悬浮图片
    需要固定尺寸；后者只是用来决定要不要重写分表 XML。
    """
    if merges is None:
        merges = _merge_ranges(root)
    covered = _merge_covered_cells(merges)
    font_sizes: dict[int, float] = {}
    wraps: dict[int, bool] = {}

    def font_size(style_index: int) -> float:
        if style_index not in font_sizes:
            font_sizes[style_index] = styles.font_size(style_index)
        return font_sizes[style_index]

    def wraps_text(style_index: int) -> bool:
        if style_index not in wraps:
            wraps[style_index] = styles.alignment(style_index)[0]
        return wraps[style_index]

    def line_height(style_index: int) -> float:
        # 大字号（标题常见 14～18pt）一行要更高；小于基准字号的仍按基准算，不往下压。
        return max(font_size(style_index), BASE_FONT_SIZE_PT) * LINE_HEIGHT_RATIO

    changed: set[int] = set()
    touched = False
    # 跨多行的合并格要等各行自己的高度定下来再比：(首行, 末行, 所需总高度)
    spans: list[tuple[int, int, float]] = []
    for row_num, row in _iter_rows(root):
        if row_num not in mutated_rows:
            continue
        new_height = 0.0
        for col_index, text, style_index in row_texts.get(row_num, ()):
            if (row_num, col_index) in covered:
                continue
            last_row, last_col = merges.get((row_num, col_index), (row_num, col_index))
            if last_col > col_index:
                width = geometry.span_width(col_index, last_col)
                if width <= 0:
                    continue  # 合并区域的列全藏起来了，看不见也就不用撑高
            else:
                width = geometry.col_width(col_index)
            if wraps_text(style_index):
                lines = estimate_required_lines(text, estimate_chars_per_line(width, font_size(style_index)))
            else:
                lines = len(str(text).split("\n"))
            if lines <= 1:
                continue  # 一行放得下的格不触发调整，和以前一样
            if last_row > row_num:
                spans.append((row_num, last_row, lines * line_height(style_index)))
            else:
                new_height = max(new_height, lines * line_height(style_index))

        old_height = _to_float(row.get("ht"), geometry.default_row_height)
        if new_height <= old_height + 1e-9:
            continue
        row.set("ht", _format_number(new_height))
        row.set("customHeight", "1")
        touched = True
        changed.add(row_num)

    if spans:
        rows = dict(_iter_rows(root))
        raises: dict[int, float] = {}

        def current_height(row_num: int) -> float:
            if row_num in raises:
                return raises[row_num]
            row = rows.get(row_num)
            if row is None:
                return geometry.default_row_height
            if str(row.get("hidden") or "") in {"1", "true"}:
                return 0.0
            return _to_float(row.get("ht"), geometry.default_row_height)

        for first_row, last_row, need in spans:
            # 隐藏行不占高度；差额补在最后一个看得见的行上。
            visible = [r for r in range(first_row, last_row + 1) if current_height(r) > 0]
            if not visible:
                continue
            deficit = need - sum(current_height(r) for r in visible)
            if deficit > 1e-9:
                raises[visible[-1]] = current_height(visible[-1]) + deficit
        raised = _raise_row_heights(root, geometry, raises)
        changed |= raised
        touched = touched or bool(raised)
    return changed, touched


def _raise_row_heights(root, geometry: _SheetGeometry, min_heights: dict[int, float]) -> set[int]:
    """把 ``min_heights``（行号 1 起 → 磅）里的行至少加高到这么高，缺的 ``<row>`` 补上。返回变高了的行。"""
    sheet_data = root.find(_m("sheetData"))
    if sheet_data is None:
        return set()
    existing = dict(_iter_rows(root))
    raised: set[int] = set()
    for row_num in sorted(min_heights):
        height = min_heights[row_num]
        row = existing.get(row_num)
        if row is None:
            row = etree.Element(_m("row"))
            row.set("r", str(row_num))
            following = next((num for num in sorted(existing) if num > row_num), None)
            if following is None:
                sheet_data.append(row)
            else:
                existing[following].addprevious(row)
            existing[row_num] = row
        current = _to_float(row.get("ht"), None)
        if current is None:
            current = geometry.default_row_height
        if current + 1e-9 >= height:
            continue
        row.set("ht", _format_number(height))
        row.set("customHeight", "1")
        raised.add(row_num)
    return raised


def _patch_sheet_drawing(
    package: _Package,
    entry: _SheetEntry,
    root,
    geometry: _SheetGeometry,
    changed_rows: set[int],
    *,
    freeze_all: bool = False,
    shortened: list[str] | None = None,
    text_box_geometry: _SheetGeometry | None = None,
) -> int:
    """返回本分表被冻结/改写的悬浮图片锚点数量。"""
    drawing_el = root.find(_m("drawing"))
    if drawing_el is None:
        return 0
    rel_id = drawing_el.get(_r("id"))
    if not rel_id:
        return 0

    rels_data = package.read(_rels_path(entry.part))
    if rels_data is None:
        return 0
    rels_root = _parse(rels_data)
    target = None
    for rel in rels_root:
        if rel.get("Id") == rel_id:
            target = rel.get("Target")
            break
    if not target:
        return 0

    drawing_part = _resolve_part(entry.part, target)
    drawing_data = package.read(drawing_part)
    if drawing_data is None:
        return 0

    drawing_root = _parse(drawing_data)
    frozen = fix_drawing_anchors(
        drawing_root,
        geometry,
        changed_rows,
        freeze_all=freeze_all,
        new_geometry=_SheetGeometry(root),
        shortened=shortened,
        text_box_geometry=text_box_geometry,
    )
    if frozen:
        package.write(drawing_part, _serialize(drawing_root))
    return frozen


# ══════════════════════════════════════════════════════════════════════════════
# 克隆原文分表
# ══════════════════════════════════════════════════════════════════════════════
def _snapshot_sheet(package: _Package, entry: _SheetEntry) -> _SheetSnapshot:
    """在任何改写之前留存分表及其独占部件的原始字节。"""
    sheet_xml = package.read(entry.part) or b""
    rels_path = _rels_path(entry.part)
    rels_xml = package.read(rels_path)
    snapshot = _SheetSnapshot(
        name=entry.name,
        part=entry.part,
        sheet_xml=sheet_xml,
        rels_xml=rels_xml,
    )
    if rels_xml is None:
        return snapshot

    rels_root = _parse(rels_xml)
    for rel in rels_root:
        if rel.get("Type") not in REL_TYPES_SHEET_OWNED:
            continue
        if str(rel.get("TargetMode") or "") == "External":
            continue
        part = _resolve_part(entry.part, rel.get("Target") or "")
        data = package.read(part)
        if data is None:
            continue
        snapshot.owned_parts[part] = data
        owned_rels = package.read(_rels_path(part))
        if owned_rels is not None:
            snapshot.owned_rels[part] = owned_rels
            if rel.get("Type") == REL_TYPE_DRAWING:
                _snapshot_nested(package, part, owned_rels, snapshot.nested_parts)
    return snapshot


def _shared_target(rel) -> bool:
    """绘图下面可以几张表共用的：外部链接、图片和其他媒体。"""
    if str(rel.get("TargetMode") or "") == "External":
        return True
    rel_type = str(rel.get("Type") or "")
    return rel_type.endswith(("/image", "/hdphoto", "/media", "/video", "/audio"))


def _snapshot_nested(
    package: _Package, part: str, rels_xml: bytes, nested: dict[str, tuple[bytes, bytes | None]]
) -> None:
    for rel in _parse(rels_xml):
        if _shared_target(rel):
            continue
        target = _resolve_part(part, rel.get("Target") or "")
        if target in nested:
            continue
        data = package.read(target)
        if data is None:
            continue
        target_rels = package.read(_rels_path(target))
        nested[target] = (data, target_rels)
        if target_rels is not None:
            _snapshot_nested(package, target, target_rels, nested)


def _strip_table_parts(sheet_xml: bytes) -> bytes:
    root = _parse(sheet_xml)
    table_parts = root.find(_m("tableParts"))
    if table_parts is None:
        return sheet_xml
    root.remove(table_parts)
    return _serialize(root)


def _clear_tab_selected(sheet_xml: bytes) -> bytes:
    """去掉分表视图上的 ``tabSelected``，没有就原字节返回。

    Excel 保存时会给当前那张表写上 ``tabSelected="1"``。原文副本是整份照抄的，
    不去掉的话一本工作簿里就有两张「选中」的表，Excel 打开时把它们当成一个工作组
    （标题栏显示「[组]」），改一张会同时改掉另一张。
    """
    if b"tabSelected" not in sheet_xml:
        return sheet_xml
    root = _parse(sheet_xml)
    views = root.find(_m("sheetViews"))
    changed = False
    if views is not None:
        for view in views:
            if _local(view) == "sheetView" and view.get("tabSelected") is not None:
                del view.attrib["tabSelected"]
                changed = True
    return _serialize(root) if changed else sheet_xml


def _active_sheet_name(workbook_root) -> str | None:
    """工作簿打开时显示的那张表（``workbookView/@activeTab``，按 sheets 顺序数）。"""
    index = 0
    book_views = workbook_root.find(_m("bookViews"))
    if book_views is not None:
        for view in book_views:
            if _local(view) == "workbookView":
                try:
                    index = int(view.get("activeTab") or 0)
                except ValueError:
                    index = 0
                break
    sheets_el = workbook_root.find(_m("sheets"))
    if sheets_el is None:
        return None
    names = [str(el.get("name") or "") for el in sheets_el if _local(el) == "sheet"]
    return names[index] if 0 <= index < len(names) else None


def _clone_original_sheets(
    package: _Package,
    content_types: _ContentTypes,
    workbook_root,
    workbook_part: str,
    workbook_rels_root,
    snapshots: list[_SheetSnapshot],
    *,
    freeze_all_anchors: bool = False,
) -> int:
    """克隆原文分表；返回克隆件里被冻结的悬浮图片锚点数量。

    ``freeze_all_anchors``：克隆分表的行高虽然是原样照抄的，但之后 Excel COM 的
    autofit 是对**整本工作簿的每张表**跑的，克隆件也会被重排行高、把图片拉变形。
    所以这里也要冻结。克隆件用的是快照自己的几何——它就是「调整前」的几何。
    """
    sheets_el = workbook_root.find(_m("sheets"))
    if sheets_el is None:
        return 0
    frozen_total = 0
    chart_names = _ChartNames(workbook_root)

    used_names = {
        str(el.get("name") or "")
        for el in sheets_el
        if _local(el) == "sheet"
    }
    used_sheet_ids = set()
    for el in sheets_el:
        try:
            used_sheet_ids.add(int(el.get("sheetId") or 0))
        except ValueError:
            continue
    next_sheet_id = (max(used_sheet_ids) + 1) if used_sheet_ids else 1

    titles: dict[str, str] = {}
    for snapshot in snapshots:
        titles[snapshot.name] = unique_sheet_title(f"{snapshot.name}{ORIGINAL_SHEET_SUFFIX}", used_names)
        used_names.add(titles[snapshot.name])
    copy_formulas = CopyFormulas(workbook_root, titles)

    for snapshot in snapshots:
        new_part = _next_free_part(package, "xl/worksheets/sheet1.xml")
        sheet_xml = copy_formulas.rewrite(snapshot.sheet_xml, snapshot.name)
        has_tables = False
        title = titles[snapshot.name]
        # 这张原文表下面已经复制过的图表等部件（几个绘图共用同一个下级部件时只复制一次）。
        cloned_nested: dict[str, str] = {}

        if snapshot.rels_xml is not None:
            rels_root = _parse(snapshot.rels_xml)
            for rel in list(rels_root):
                rel_type = rel.get("Type")
                if rel_type == REL_TYPE_TABLE:
                    # 表格部件带唯一名称与 id，克隆分表不复制表格，同时删掉 tableParts。
                    rels_root.remove(rel)
                    has_tables = True
                    continue
                if rel_type == REL_TYPE_THREADED_COMMENT:
                    # 对话式批注部件不能两张表共用；克隆分表只留传统批注的副本
                    # （快照里是原文），Excel 会把它显示成普通批注。
                    rels_root.remove(rel)
                    continue
                if rel_type not in REL_TYPES_SHEET_OWNED:
                    continue
                if str(rel.get("TargetMode") or "") == "External":
                    continue
                source_part = _resolve_part(snapshot.part, rel.get("Target") or "")
                data = snapshot.owned_parts.get(source_part)
                if data is None:
                    continue
                if freeze_all_anchors and rel_type == REL_TYPE_DRAWING:
                    data, frozen = _freeze_snapshot_drawing(snapshot, data)
                    frozen_total += frozen
                if rel_type == REL_TYPE_COMMENTS:
                    data = _strip_comment_uids(data)
                cloned_part = _clone_owned_part(
                    package,
                    content_types,
                    source_part,
                    data,
                    snapshot.owned_rels.get(source_part),
                    nested=snapshot.nested_parts,
                    cloned=cloned_nested,
                    chart_names=chart_names,
                    clone_title=title,
                    sheet_name=snapshot.name,
                )
                rel.set("Target", _relative_part(new_part, cloned_part))
            package.write(_rels_path(new_part), _serialize(rels_root))

        if has_tables:
            sheet_xml = _strip_table_parts(sheet_xml)
        sheet_xml = _clear_tab_selected(sheet_xml)
        package.write(new_part, sheet_xml)
        content_types.add_override(new_part, CT_WORKSHEET)

        rel_id = _next_rel_id(workbook_rels_root)
        _add_relationship(
            workbook_rels_root,
            rel_id,
            REL_TYPE_WORKSHEET,
            _relative_part(workbook_part, new_part),
        )

        sheet_el = etree.SubElement(sheets_el, _m("sheet"))
        sheet_el.set("name", title)
        sheet_el.set("sheetId", str(next_sheet_id))
        # 隐藏的分表（hidden / veryHidden），副本也照样隐藏，不能把用户藏起来的内容露出来。
        if state := next((el.get("state") for el in sheets_el if el.get("name") == snapshot.name), None):
            sheet_el.set("state", state)
        sheet_el.set(_r("id"), rel_id)
        next_sheet_id += 1

    return frozen_total


_XR_UID = "{http://schemas.microsoft.com/office/spreadsheetml/2014/revision}uid"


def _strip_comment_uids(comments_xml: bytes) -> bytes:
    """去掉克隆件传统批注上的 ``xr:uid``。

    带线程批注的表，传统批注是给旧版 Excel 看的兼容副本，``xr:uid`` 就是对应那条
    线程批注的 id。克隆件不带线程批注（见上面），留着这个 id 等于指向另一张表的
    线程批注，两张表的批注撞同一个 id。去掉后它就是一条普通批注。
    """
    if b"uid=" not in comments_xml:
        return comments_xml
    root = _parse(comments_xml)
    changed = False
    for comment in root.iter(_m("comment")):
        if comment.get(_XR_UID) is not None:
            del comment.attrib[_XR_UID]
            changed = True
    return _serialize(root) if changed else comments_xml


def _freeze_snapshot_drawing(
    snapshot: _SheetSnapshot, drawing_data: bytes
) -> tuple[bytes, int]:
    """按快照自己的几何冻结克隆分表的悬浮图片锚点。"""
    try:
        geometry = _SheetGeometry(_parse(snapshot.sheet_xml))
        drawing_root = _parse(drawing_data)
    except etree.XMLSyntaxError as error:  # pragma: no cover - 坏包才会走到
        logger.warning(f"克隆分表 {snapshot.name} 的 drawing 无法解析，原样照抄：{error}")
        return drawing_data, 0

    frozen = fix_drawing_anchors(drawing_root, geometry, set(), freeze_all=True)
    if not frozen:
        return drawing_data, 0
    return _serialize(drawing_root), frozen


def _clone_owned_part(
    package: _Package,
    content_types: _ContentTypes,
    source_part: str,
    data: bytes,
    rels_data: bytes | None,
    *,
    nested: dict[str, tuple[bytes, bytes | None]] | None = None,
    cloned: dict[str, str] | None = None,
    clone_title: str = "",
    sheet_name: str = "",
    chart_names: _ChartNames | None = None,
) -> str:
    new_part = _next_free_part(package, source_part)
    package.write(new_part, data)
    if rels_data is not None:
        # 图片之类用 ../media/... 相对路径，克隆件同目录，照抄就行；图表这类不能共用的
        # （nested 里有的）各复制一份，关系指向复制件。
        if nested:
            rels_data = _clone_nested_rels(
                package,
                content_types,
                source_part,
                new_part,
                rels_data,
                nested,
                cloned if cloned is not None else {},
                clone_title,
                sheet_name,
                chart_names,
            )
        package.write(_rels_path(new_part), rels_data)
    content_type = content_types.content_type_of(source_part)
    if content_type:
        content_types.add_override(new_part, content_type)
    elif not content_types.has_default(new_part):
        logger.warning(f"克隆部件缺少内容类型声明：{new_part}")
    return new_part


def _clone_nested_rels(
    package: _Package,
    content_types: _ContentTypes,
    source_part: str,
    new_part: str,
    rels_data: bytes,
    nested: dict[str, tuple[bytes, bytes | None]],
    cloned: dict[str, str],
    clone_title: str,
    sheet_name: str,
    chart_names: _ChartNames | None = None,
) -> bytes:
    rels_root = _parse(rels_data)
    for rel in rels_root:
        if _shared_target(rel):
            continue
        target = _resolve_part(source_part, rel.get("Target") or "")
        entry = nested.get(target)
        if entry is None:
            continue
        copy_part = cloned.get(target)
        if copy_part is None:
            target_data, target_rels = entry
            if sheet_name and clone_title and target.startswith("xl/charts/"):
                target_data = _point_chart_at(target, target_data, sheet_name, clone_title)
                if chart_names is not None:
                    target_data = chart_names.point_at(target_data, sheet_name, clone_title)
            copy_part = _clone_owned_part(
                package,
                content_types,
                target,
                target_data,
                target_rels,
                nested=nested,
                cloned=cloned,
                clone_title=clone_title,
                sheet_name=sheet_name,
                chart_names=chart_names,
            )
            cloned[target] = copy_part
        rel.set("Target", _relative_part(new_part, copy_part))
    return _serialize(rels_root)


_CX_F = "{http://schemas.microsoft.com/office/drawing/2014/chartex}f"
_XLCHART_NAME = re.compile(r"_xlchart\.v(\d+)\.(\d+)$")


class _ChartNames:
    """新式图表（瀑布图等）不直接写格子引用，写的是工作簿里的隐藏定义名 ``_xlchart.v1.N``。

    原文分表复制出来的图表要画原文表的数：照原来那个名字再建一个指向原文表的，图表改用新名字。
    """

    def __init__(self, workbook_root) -> None:
        self._root = workbook_root
        self._copies: dict[tuple[str, str], str] = {}

    def _names(self):
        container = self._root.find(_m("definedNames"))
        return container, ({} if container is None else {el.get("name"): el for el in container if el.get("name")})

    def point_at(self, data: bytes, sheet_name: str, clone_title: str) -> bytes:
        if b"_xlchart." not in data:
            return data
        root = _parse(data)
        changed = False
        for node in root.iter(_CX_F):
            name = (node.text or "").strip()
            if _XLCHART_NAME.match(name):
                new_name = self._copy(name, sheet_name, clone_title)
                if new_name:
                    node.text = new_name
                    changed = True
        return _serialize(root) if changed else data

    def _copy(self, name: str, sheet_name: str, clone_title: str) -> str:
        key = (name, clone_title)
        if key in self._copies:
            return self._copies[key]
        container, names = self._names()
        source = names.get(name)
        if container is None or source is None or not source.text:
            return ""
        try:
            formula = rewrite_formula(source.text, {sheet_name: clone_title})
        except UnsafeSheetRename:
            return ""
        if formula == source.text:
            return ""
        version = _XLCHART_NAME.match(name).group(1)  # type: ignore[union-attr]
        used = [int(m.group(2)) for item in names if (m := _XLCHART_NAME.match(item)) and m.group(1) == version]
        new_name = f"_xlchart.v{version}.{max(used, default=-1) + 1}"
        element = etree.SubElement(container, _m("definedName"))
        element.set("name", new_name)
        for attr, value in source.attrib.items():
            if attr != "name":
                element.set(attr, value)
        element.text = formula
        self._copies[key] = new_name
        return new_name


def _point_chart_at(part: str, data: bytes, sheet_name: str, clone_title: str) -> bytes:
    """原文分表里的图表引用原文分表自己的格子（否则改表名后它画的是译文表的数）。"""
    try:
        return rewrite_part(part, data, {sheet_name: clone_title})
    except UnsafeSheetRename as exc:
        logger.info(f"原文分表的图表引用没改（{part}）：{exc}")
        return data


# ══════════════════════════════════════════════════════════════════════════════
# 入口
# ══════════════════════════════════════════════════════════════════════════════
def _load_sheet_entries(
    package: _Package,
    workbook_root,
    workbook_part: str,
    workbook_rels_root,
) -> list[_SheetEntry]:
    targets = {
        rel.get("Id"): _resolve_part(workbook_part, rel.get("Target") or "")
        for rel in workbook_rels_root
        if rel.get("Type") == REL_TYPE_WORKSHEET
    }
    sheets_el = workbook_root.find(_m("sheets"))
    entries: list[_SheetEntry] = []
    if sheets_el is None:
        return entries
    for el in sheets_el:
        if _local(el) != "sheet":
            continue
        rel_id = el.get(_r("id"))
        part = targets.get(rel_id)
        if not part or not package.has(part):
            continue
        entries.append(_SheetEntry(name=str(el.get("name") or ""), part=part))
    return entries


def _iter_sheet_roots(file_path: str | Path):
    """依次给出每张分表的名字和解析好的 worksheet XML；读不出来的分表略过。"""
    with _Package(Path(file_path)) as package:
        root_rels_data = package.read("_rels/.rels")
        if root_rels_data is None:
            return
        workbook_part = ""
        for rel in _parse(root_rels_data):
            if rel.get("Type") == REL_TYPE_OFFICE_DOCUMENT:
                workbook_part = _resolve_part("", rel.get("Target") or "")
                break
        workbook_data = package.read(workbook_part) if workbook_part else None
        rels_data = package.read(_rels_path(workbook_part)) if workbook_part else None
        if workbook_data is None or rels_data is None:
            return
        for entry in _load_sheet_entries(package, _parse(workbook_data), workbook_part, _parse(rels_data)):
            data = package.read(entry.part)
            if data is None:
                continue
            try:
                root = _parse(data)
            except etree.XMLSyntaxError:
                continue
            yield entry.name, root


_FORMULA_RE = re.compile(rb'<(?:\w+:)?f[\s>]|<(?:\w+:)?formula[12]?(?:\s[^>]*)?>[^<]*(?:"|&quot;|&#34;|&#x22;)')


def _formula_text_check(
    package: _Package, entries: list[_SheetEntry], original_path: Path | None, tables: TableSync, *, text_may_change: bool
) -> tuple[FormulaTextCheck | None, set[str]]:
    """核对用的记录，和软件自己生成的「_原文」分表：里面没有译文。"""
    if not any(_FORMULA_RE.search(package.read(entry.part) or b"") for entry in entries) and not any(
        '"' in element.text for table in tables.tables for _, element, _ in table.formulas()
    ):
        return None, set()  # 没有公式，什么都不多做
    names = [entry.name for entry in entries]
    originals: SheetTexts | None = {}
    copies: set[str] = set()  # 只有上次的成品里才有；原文件自带的同名分表照常翻译、照常核对
    if original_path:
        try:
            sheets = _original_texts(original_path)
            # 上次的成品里母表可能已改成译名，「报价单_原文」要拿原文件的分表名才认得出是副本。
            parents = {*names, *sheets}
            copies = {name for name in names if name not in sheets and is_generated_original_sheet_title(name, parents)}
            # 先按名字对应；改过名的按顺序对应（「_原文」分表都加在最后）
            originals = {**dict(zip(names, sheets.values(), strict=False)), **sheets}
        except Exception as exc:  # noqa: BLE001 - 只用来多列几条复核，读不了不能连累写入
            logger.warning(f"续译时读不了原文件，公式里的文字核对不全：{exc!r}")
            originals = None
            copies = {name for name in names if is_generated_original_sheet_title(name, names) or ORIGINAL_SHEET_SUFFIX in name}
    values: dict[str, dict[tuple[int, int], SavedValue]] | None = None
    if original_path and originals is not None:
        try:
            values = _original_values(original_path)
            values = {**dict(zip(names, values.values(), strict=False)), **values}
        except Exception as exc:  # noqa: BLE001 - 读不了就当没存结果，不能连累写入
            logger.warning(f"续译时读不了原文件里的计算结果，公式改不成固定数值：{exc!r}")
            values = {name: {} for name in names}
    check = FormulaTextCheck(originals, values=values, text_may_change=text_may_change)
    for name in names:
        check.sheet(name, untouched=name in copies)
    return check, copies


def _defined_names(workbook_root) -> list[tuple[str, str, str]]:
    """定义的名称：（名称, 指的地方, 只在哪张分表里有效；整本都有效时是空的）。"""
    titles = [str(el.get("name") or "") for el in workbook_root.iterfind(f"{_m('sheets')}/{_m('sheet')}")]
    found = []
    for el in workbook_root.iterfind(f"{_m('definedNames')}/{_m('definedName')}"):
        scope = str(el.get("localSheetId") or "")
        if not scope or (scope.isdecimal() and int(scope) < len(titles)):
            found.append((str(el.get("name") or ""), (el.text or "").strip(), titles[int(scope)] if scope else ""))
    return found


def _saved_value(cell, shared_strings: list[str]) -> SavedValue | None:
    """公式格里存着的计算结果；没有存（有的软件写空的 <v/>）时是 ``None``。"""
    raw, kind = _cell_v_text(cell), cell.get("t", "n")
    if kind in ("n", "b", "e"):
        return SavedValue(kind, raw) if raw else None
    text = _cell_display_text(cell, shared_strings)
    return None if text is None else SavedValue("str", text)


def _formula_findings(
    package: _Package, check: FormulaTextCheck, checked: list[_SheetEntry], clones: list[_SheetEntry], entries: list[_SheetEntry],
    tables: TableSync, workbook_root, shared_strings: list[str],
) -> tuple[list[dict[str, str]], FormulaSwaps | None]:
    """公式里的文字没跟着换的复核项，和有把握换、有把握不用换的公式（没有时是 ``None``）。

    ``clones``：软件生成的「_原文」分表。它们的格子没译，但公式可能数的是译过的别的分表。
    """
    for clone in clones:
        check.sheet(clone.name, untouched=True)
        for row_num, row in _iter_rows(_parse(package.read(clone.part) or b"")):
            for _, col_index, cell in _iter_cells(row, row_num):
                if (formula_el := _cell_formula(cell)) is not None and not _is_dispimg_formula(formula_el):
                    check.formula(clone.name, row_num, col_index, formula_el, saved=_saved_value(cell, shared_strings))
    for entry in checked:
        if b"conditionalFormatting" in (data := package.read(entry.part) or b"") or b"dataValidation" in data:
            _collect_rules(check, entry.name, _parse(data))
    sheets_of = {entry.part: entry.name for entry in entries}

    def table_area(reference: str, first_row: int, last_row: int) -> tuple[str, int, int, int, int] | None:
        found = tables.area(reference, first_row, last_row)
        return (sheets_of[found[0]], *found[1:]) if found else None

    check.references(_defined_names(workbook_root), table_area)
    names = {entry.part: entry.name for entry in checked}
    for table in tables.tables:
        for key, element, (col, first_row, last_row) in table.formulas():
            if (name := names.get(table.sheet_part)) is not None:
                check.table_formula(key, Area(name, first_row, col, last_row, col), element.text)
    listed = check.findings(swap=False)
    if not check.swaps:
        return listed, None
    items = check.findings()
    edits = {at: check.edits[entry.name] for at, entry in enumerate(entries) if entry.name in check.edits}
    fixed = {at: check.fixed[entry.name] for at, entry in enumerate(entries) if entry.name in check.fixed}
    if not (edits or fixed or check.unfixed or check.stale) and items == listed:
        return listed, None
    return listed, FormulaSwaps(edits, fixed, items, check.swapped, check.table_edits, check.summary, check.unfixed, check.stale, check.resumed)


def apply_formula_swaps(file_path: Path, swaps: FormulaSwaps) -> None:
    """就地把写好的成品里的公式换掉文字、改成数。有一条对不上就抛 ``ValueError``，文件不动。"""
    package = _Package(Path(file_path))
    try:
        workbook_part = next(
            _resolve_part("", rel.get("Target") or "")
            for rel in _parse(package.read("_rels/.rels") or b"")
            if rel.get("Type") == REL_TYPE_OFFICE_DOCUMENT
        )
        workbook_root = _parse(package.read(workbook_part) or b"")
        rels_root = _parse(package.read(_rels_path(workbook_part)) or b"")
        entries = _load_sheet_entries(package, workbook_root, workbook_part, rels_root)
        for at in sorted(swaps.edits.keys() | swaps.fixed.keys()):
            root = _parse(package.read(entries[at].part) or b"")
            left, fixed = dict(swaps.edits.get(at, {})), dict(swaps.fixed.get(at, {}))
            for row_num, row in _iter_rows(root):
                for _, col_index, cell in _iter_cells(row, row_num):
                    if (edit := left.pop(f"{_column_letter(col_index)}{row_num}", None)) is None:
                        continue
                    formula_el = _cell_formula(cell)
                    new = replace_texts(formula_el.text or "", edit) if formula_el is not None else None
                    if formula_el is None or new is None:
                        raise ValueError("公式和写入时不一样")
                    formula_el.text = new
            if left:
                raise ValueError("找不到要换的公式")
            shared = _SharedFormulaIndex(root)
            for row_num, row in _iter_rows(root) if fixed else ():
                for _, col_index, cell in _iter_cells(row, row_num):
                    if (saved := fixed.pop(f"{_column_letter(col_index)}{row_num}", None)) is not None:
                        _fix_value(shared, cell, saved)
            if fixed:
                raise ValueError("找不到要改成数的公式")
            package.write(entries[at].part, _serialize(root))
        left_tables = dict(swaps.tables)
        for table in TableSync.load(package, [entry.part for entry in entries]).tables if left_tables else ():
            for key, element, _ in table.formulas():
                if (edit := left_tables.pop(key, None)) is not None:
                    if (new := replace_texts(element.text, edit)) is None:
                        raise ValueError("表格定义里的公式和写入时不一样")
                    element.text = new
                    package.write(table.part, _serialize(table.root))
        if left_tables:
            raise ValueError("找不到要换的表格定义")
        if swaps.fixed:
            content_types = _ContentTypes(package.read("[Content_Types].xml") or b"")
            if _drop_calc_chain(package, content_types, workbook_part, rels_root):
                package.write(_rels_path(workbook_part), _serialize(rels_root))
                package.write("[Content_Types].xml", content_types.serialize())
        if swaps.edits or swaps.tables or swaps.resumed:
            # 存着的结果是换之前算的，或者是没翻完的成品里重新算过的；让 Excel 打开时全部重算一遍，不靠它。
            _recalculate_on_open(workbook_root)
            package.write(workbook_part, _serialize(workbook_root))
        package.save()
    finally:
        package.close()


def _fix_value(shared: _SharedFormulaIndex, cell, saved: SavedValue) -> None:
    """公式改成固定的值。没有公式的是数组公式占的别的格。"""
    formula_el = _cell_formula(cell)
    if formula_el is not None and not _promote_shared_formula(shared, formula_el):
        raise ValueError("公式改不成数")
    for name in ("cm", "vm"):  # 动态数组、富数据的标记，只和公式一起用
        cell.attrib.pop(name, None)
    if saved.kind == "str":
        _set_cell_inline_text(cell, saved.text)
        return
    _clear_cell_value(cell)
    cell.set("t", saved.kind)
    value = etree.Element(_m("v"))
    value.text = saved.text
    cell.insert(0, value)


def _recalculate_on_open(workbook_root) -> None:
    calc = workbook_root.find(_m("calcPr"))
    if calc is None:
        calc = etree.Element(_m("calcPr"))
        before = [
            el for el in workbook_root
            if _local(el) in {"bookViews", "sheets", "functionGroups", "externalReferences", "definedNames"}
        ]  # fmt: skip
        before[-1].addnext(calc)
    calc.set("fullCalcOnLoad", "1")


def _collect_rules(check: FormulaTextCheck, sheet: str, root) -> None:
    """条件格式和数据有效性（含下拉选项）里的公式。扩展写法里公式和范围是 ``xm:f``、``xm:sqref``。"""
    for tag, where in (("conditionalFormatting", "条件格式"), ("dataValidation", "数据有效性")):
        for block in root.iter(f"{{*}}{tag}"):
            sqref = block.get("sqref") or next((el.text or "" for el in block.iter("{*}sqref")), "")
            for el in block.iter("{*}formula", "{*}formula1", "{*}formula2", "{*}f"):
                if el.text and '"' in el.text:
                    check.rule(sheet, re.split(r"[ :]", sqref.strip())[0], el.text, where)


def _computed_values(source: Path, names: list[str], log: Callable[[str], None] | None) -> dict[str, dict[tuple[int, int], SavedValue]]:
    """用本机的 LibreOffice 把原文件算一遍，读出各公式格的结果；没装、算不了都是空的，不连累写入。"""
    if source.suffix.lower() == ".xls" or not libreoffice_xls_conversion_available():
        return {}
    if log:
        log("[INFO] 原文件里有公式没有保存计算结果，正在用本机的 LibreOffice 计算")
    try:
        computed = convert_with_libreoffice(source)
    except (LibreOfficeConversionError, OSError) as exc:
        logger.warning(f"LibreOffice 没能计算原文件里的公式：{exc!r}")
        return {}
    try:
        values = _original_values(computed)
    except Exception as exc:  # noqa: BLE001 - 读不了就当没算，不能连累写入
        logger.warning(f"读不了 LibreOffice 算好的文件：{exc!r}")
        return {}
    finally:
        computed.unlink(missing_ok=True)
    return {**dict(zip(names, values.values(), strict=False)), **values}


def _original_values(original_path: Path) -> dict[str, dict[tuple[int, int], SavedValue]]:
    """原文件里公式格存着的结果，和各格的数、空文字（数组公式占的格里只有结果）。续译时上次的成品可能已被 Excel 重新算过（调整行高），不能用它的。"""
    if original_path.suffix.lower() == ".xls":
        return {name: {cell: SavedValue(*saved) for cell, saved in cells.items()} for name, cells in read_xls_values(original_path).items()}
    package = _Package(original_path)
    try:
        shared_strings = _load_shared_strings(package, "xl/sharedStrings.xml")
    finally:
        package.close()
    return {
        name: {
            (row_num, col): saved
            for row_num, row in _iter_rows(root)
            for _, col, cell in _iter_cells(row, row_num)
            if (saved := _saved_value(cell, shared_strings)) is not None and (saved.kind != "str" or not saved.text or _cell_formula(cell) is not None)
        }
        for name, root in _iter_sheet_roots(original_path)
    }


def _original_texts(original_path: Path) -> SheetTexts:
    """原文件里各格显示的文字，分表按文件里的顺序。"""
    if original_path.suffix.lower() == ".xls":
        # 直接读 .xls：转换件在换成上次成品时已经删了，这里也只要文字。
        return read_xls_texts(original_path)
    sheets: SheetTexts = {}
    with open(original_path, "rb") as handle:
        book = load_workbook(handle, read_only=True, data_only=True)
        for sheet in book.worksheets:
            sheet.reset_dimensions()  # 有的软件写的表格范围不对，按范围读会漏格
            cells = ((r, c, v) for r, row in enumerate(sheet.values, 1) for c, v in enumerate(row, 1))
            sheets[sheet.title] = {(r, c): v for r, c, v in cells if v and isinstance(v, str)}
    return sheets


def merged_rows_by_sheet(file_path: str | Path) -> dict[str, set[int]]:
    """每张分表里被合并单元格占到的行号（1 起），按分表名索引。读不出来的分表略过。

    Excel 的「自动调整行高」不认合并单元格：横跨几列的合并标题会被压回一行高，
    译文被裁掉。调整前先记下这些行，调整完再把它们恢复到不低于原来的高度。
    """
    result: dict[str, set[int]] = {}
    for name, root in _iter_sheet_roots(file_path):
        rows = set(_merge_blocked_columns(_merge_ranges(root)))
        if rows:
            result[name] = rows
    return result


def merged_row_heights_by_sheet(file_path: str | Path) -> dict[str, dict[int, float]]:
    """每张分表里被合并单元格占到的行，和这些行在文件里的行高（磅），按分表名索引。

    给「自动调整行高」做保护用：调整前的高度直接从 xlsx 读，不用让 Excel 逐行报
    （每行两次跨进程调用，Mac 上几百行就要几分钟）。没写 ``ht`` 的行按分表默认行高，
    和 Excel 打开后显示的一样；隐藏的行不列，Excel 里改它的行高会把它显示出来。
    """
    result: dict[str, dict[int, float]] = {}
    for name, root in _iter_sheet_roots(file_path):
        rows = set(_merge_blocked_columns(_merge_ranges(root)))
        if not rows:
            continue
        geometry = _SheetGeometry(root)
        heights = {
            row_num: geometry._row_heights.get(row_num, geometry.default_row_height)
            for row_num in sorted(rows)
            if row_num not in geometry._hidden_rows
        }
        if heights:
            result[name] = heights
    return result


def _resolve_workbook_child_part(
    workbook_part: str,
    workbook_rels_root,
    rel_type_suffix: str,
    fallback: str,
) -> str:
    for rel in workbook_rels_root:
        if rel.get("Type") == f"{NS_REL}/{rel_type_suffix}":
            return _resolve_part(workbook_part, rel.get("Target") or "")
    return fallback


_MINIMAL_STYLES_XML = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<styleSheet xmlns="' + NS_MAIN.encode() + b'">'
    b'<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
    b'<fills count="2"><fill><patternFill patternType="none"/></fill>'
    b'<fill><patternFill patternType="gray125"/></fill></fills>'
    b'<borders count="1"><border/></borders>'
    b'<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    b'<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
    b"</styleSheet>"
)


def _register_new_workbook_part(
    package: _Package,
    content_types: _ContentTypes,
    workbook_part: str,
    workbook_rels_root,
    *,
    part: str,
    rel_type: str,
    content_type: str,
    data: bytes,
) -> None:
    package.write(part, data)
    content_types.add_override(part, content_type)
    _add_relationship(
        workbook_rels_root,
        _next_rel_id(workbook_rels_root),
        rel_type,
        _relative_part(workbook_part, part),
    )


def _drop_calc_chain(
    package: _Package,
    content_types: _ContentTypes,
    workbook_part: str,
    workbook_rels_root,
) -> bool:
    """删除过公式后 calcChain 必然失效，直接丢弃让 Excel 重建。"""
    removed = False
    for rel in list(workbook_rels_root):
        if rel.get("Type") != REL_TYPE_CALC_CHAIN:
            continue
        part = _resolve_part(workbook_part, rel.get("Target") or "")
        package.remove(part)
        content_types.drop_override(part)
        workbook_rels_root.remove(rel)
        removed = True
    return removed


def write_bilingual_workbook(
    file_path: Path,
    *,
    translations: dict[str, str],
    target_lang: str,
    source_lang: str = "zh",
    keep_original_sheets: bool = False,
    formula_display_value_backfill: bool = False,
    output_translation_only: bool = False,
    lock_row_height: bool = False,
    review_marks: dict[str, str] | None = None,
    review_mark_colors: dict[str, str] | None = None,
    mark_review_items: bool = True,
    existing_fill_policy: str = EXCEL_REVIEW_EXISTING_FILL_POLICY_DEFAULT,
    log_callback=None,
    review_positions: list[dict[str, str]] | None = None,
    allowed_positions: dict[str, set[str]] | None = None,
    external_autofit_planned: bool = False,
    stats: dict[str, object] | None = None,
    embedded_text=None,
    marked_translations: dict[str, tuple[str, str]] | None = None,
    original_path: Path | None = None,  # 续译时的原文件，只用来核对公式里写死的文字
) -> None:
    """就地补丁式回填双语内容（``file_path`` 应当已是输出副本）。

    ``target_lang`` / ``source_lang``：保留在签名里的调用契约，本模块自己不再据此
    判定「这一格该不该译」——那是抽取端 ``should_translate`` 的活。写入端只认
    ``translations`` 里备好的键，见 ``_plan_cell_mutation``。

    ``allowed_positions``：``None`` 表示不限制（默认，逐字节等价于旧行为）；
    传入 ``{分表名: {坐标, ...}}`` 时，只有落在该集合内的坐标才会被回填，
    未列出的分表视为坐标集合为空（该分表任何单元格都不会被改写）。
    供 ``core.excel_coverage`` 的按位置补译写入路径使用。

    ``external_autofit_planned``：调用方在本次写入之后还会用 Excel COM 对整表跑
    autofit（``enable_excel_autofit and not lock_row_height``）。为 True 时会把整张表
    的悬浮图片锚点全部冻结——Excel 那一刀重排的是整个 used range 的行高，只冻结我们
    自己改过的行挡不住它。这是**调用方**的决定，本模块不去猜。

    ``stats``：可选的输出统计字典，写入后会写入 ``stats["mutated_cells"]``
    （本次实际回填的单元格数）与 ``stats["anchor_frozen_count"]``
    （被冻结/改写的悬浮图片锚点数），供调用方生成日志与任务结果。
    ``anchor_frozen_count`` 只数译文分表，不含 ``keep_original_sheets`` 克隆出来的
    原文分表——那上面是同一批图片，两边都算会让面向用户的计数翻倍。
    另有 ``stats["truncated_cells"]``（因超 32767 字符被截断的单元格数）与
    ``stats["truncated_positions"]``（``分表名!坐标`` 列表），同样的信息也会
    通过 ``log_callback`` 报出来——截断绝不能是静默的。

    ``embedded_text``：``core.xlsx_embedded_text.EmbeddedTextOptions``，翻译文本框和
    批注；None 表示不动它们（旧行为）。写入数记进 ``stats["shape_paragraphs"]`` /
    ``stats["comments"]`` / ``stats["shrunk_shapes"]`` / ``stats["grown_shapes"]`` / ``stats["row_grown_shapes"]`` / ``stats["overflow_shapes"]``。

    ``marked_translations``：整格纯文本 → (发出的带标记原文, 带标记的译文)，见
    core/xlsx_rich_text.py。富文本格的原文片段在双语模式里总是照抄；译文和这里对得上的
    按标记分片段写，对不上的写成一个片段。按片段写的格数记进 ``stats["rich_cells"]`` /
    ``stats["marked_cells"]``。
    """
    review_enabled = bool(mark_review_items)
    review_color_map = normalize_review_mark_colors(review_mark_colors)
    review_mark_map = (
        normalize_review_marks(review_marks, review_color_map) if review_enabled else {}
    )
    fill_policy = normalize_existing_fill_policy(existing_fill_policy)

    package = _Package(Path(file_path))
    try:
        root_rels_data = package.read("_rels/.rels")
        if root_rels_data is None:
            raise ValueError("该文件不是完整的 Excel 文件，可能已损坏（缺少文件目录）。")
        root_rels = _parse(root_rels_data)
        workbook_part = ""
        for rel in root_rels:
            if rel.get("Type") == REL_TYPE_OFFICE_DOCUMENT:
                workbook_part = _resolve_part("", rel.get("Target") or "")
                break
        if not workbook_part or not package.has(workbook_part):
            raise ValueError("该文件不是完整的 Excel 文件，可能已损坏（找不到工作簿内容）。")

        content_types = _ContentTypes(package.read("[Content_Types].xml") or b"")
        workbook_root = _parse(package.read(workbook_part))
        workbook_rels_path = _rels_path(workbook_part)
        workbook_rels_data = package.read(workbook_rels_path)
        if workbook_rels_data is None:
            raise ValueError("该文件不是完整的 Excel 文件，可能已损坏（缺少工作簿目录）。")
        workbook_rels_root = _parse(workbook_rels_data)

        styles_part = _resolve_workbook_child_part(
            workbook_part, workbook_rels_root, "styles", "xl/styles.xml"
        )
        styles_data = package.read(styles_part)
        if styles_data is None:
            styles_data = _MINIMAL_STYLES_XML
            _register_new_workbook_part(
                package,
                content_types,
                workbook_part,
                workbook_rels_root,
                part=styles_part,
                rel_type=f"{NS_REL}/styles",
                content_type=(
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"
                ),
                data=styles_data,
            )
        styles = _Styles(styles_data)

        shared_items = _load_shared_items(
            package,
            _resolve_workbook_child_part(
                workbook_part,
                workbook_rels_root,
                "sharedStrings",
                "xl/sharedStrings.xml",
            ),
        )
        shared_strings = [_text_of_string_item(si) for si in shared_items]
        entries = _load_sheet_entries(
            package, workbook_root, workbook_part, workbook_rels_root
        )

        # 「保留原文表」只对还没有原文副本的分表克隆。续译时写出的源是上次的
        # 双语产物，里面已经带着上一轮克隆的「X_原文」：(a) 那张原文表自己不能
        # 再被克隆一层（否则出现「X_原文_原文」）；(b) 已有原文副本的分表也不能
        # 再拍快照（快照取的是本轮开跑前的双语内容，克隆出来的「X_原文_2」会
        # 顶着原文的名字装着译文）。不过滤的话分表数每续译一轮翻一倍。
        all_sheet_names = {entry.name for entry in entries}

        def _needs_original_clone(entry: _SheetEntry) -> bool:
            if is_generated_original_sheet_title(entry.name, all_sheet_names):
                return False
            return not any(
                is_generated_original_sheet_title(other, {entry.name})
                for other in all_sheet_names
                if other != entry.name
            )

        # 旧版本写出的原文副本带着原表的 tabSelected，续译时顺手去掉，否则这份
        # 产物打开仍是成组状态。正好是当前显示的那张就不动（那是用户自己点开的）。
        active_name = _active_sheet_name(workbook_root)
        for entry in entries:
            if entry.name == active_name or not is_generated_original_sheet_title(
                entry.name, all_sheet_names
            ):
                continue
            sheet_xml = package.read(entry.part)
            if sheet_xml is None:
                continue
            cleaned = _clear_tab_selected(sheet_xml)
            if cleaned is not sheet_xml:
                package.write(entry.part, cleaned)

        snapshots = (
            [
                _snapshot_sheet(package, entry)
                for entry in entries
                if _needs_original_clone(entry)
            ]
            if keep_original_sheets
            else []
        )

        # 文本框和批注在快照之后、单元格之前写：快照要的是原文；单元格那一轮
        # 冻结图片锚点时读到的绘图部件要已经是写好译文的版本，两处改动才不会互相覆盖。
        embedded_stats = None
        if embedded_text is not None and embedded_text.enabled:
            from core.xlsx_embedded_text import apply_embedded_translations

            embedded_stats = apply_embedded_translations(
                package,
                embedded_text,
                translation_only=output_translation_only,
                review_marks=review_mark_map,
                review_positions=review_positions,
                grow_rows=not lock_row_height,
            )

        tables = TableSync.load(package, [entry.part for entry in entries])
        formula_text, unchecked_sheets = (
            _formula_text_check(package, entries, original_path, tables, text_may_change=not formula_display_value_backfill)
            if review_positions is not None
            else (None, set())
        )
        if formula_text is not None:  # 这份成品到最后才存盘，现在盘上的还是写入前的
            source, names = original_path or file_path, [entry.name for entry in entries]
            formula_text.compute = lambda: _computed_values(Path(source), names, log_callback)
        removed_formula = False
        workbook_dirty = styles_data is _MINIMAL_STYLES_XML
        total_mutated_cells = 0
        total_anchor_frozen = 0
        total_rich_cells = 0
        total_marked_cells = 0
        truncated_positions: list[str] = []
        error_positions: list[str] = []
        for entry in entries:
            sheet_allowed = (
                allowed_positions.get(entry.name, set())
                if allowed_positions is not None
                else None
            )
            outcome = _process_sheet(
                package,
                entry,
                shared_strings=shared_strings,
                styles=styles,
                translations=translations,
                formula_display_value_backfill=formula_display_value_backfill,
                output_translation_only=output_translation_only,
                lock_row_height=lock_row_height,
                review_enabled=review_enabled,
                review_mark_map=review_mark_map,
                review_color_map=review_color_map,
                fill_policy=fill_policy,
                review_positions=review_positions,
                log_callback=log_callback,
                allowed_coordinates=sheet_allowed,
                external_autofit_planned=external_autofit_planned,
                min_row_heights=(
                    embedded_stats.row_heights.get(entry.part) if embedded_stats is not None else None
                ),
                shared_items=shared_items,
                marked_translations=marked_translations,
                formula_text=None if entry.name in unchecked_sheets else formula_text,
                tables=tables,
            )
            removed_formula = removed_formula or outcome.removed_formula
            total_rich_cells += outcome.rich_cells
            total_marked_cells += outcome.marked_cells
            total_mutated_cells += outcome.mutated_cells
            total_anchor_frozen += outcome.anchor_frozen_count
            truncated_positions.extend(outcome.truncated_positions)
            error_positions.extend(outcome.error_positions)

            if log_callback:
                if outcome.anchor_frozen_count:
                    log_callback(
                        f"[INFO] {entry.name}：已固定 {outcome.anchor_frozen_count} 张"
                        "浮动图片的位置和大小"
                    )
                if lock_row_height and outcome.shrunk_cells:
                    log_callback(
                        f"[INFO] {entry.name}：已锁定行高并缩小字号"
                        f"（{outcome.shrunk_cells} 个单元格）"
                    )
                review_summary = ""
                if outcome.review_marked or outcome.review_skipped:
                    review_summary = f"（复核标记 {outcome.review_marked} 处"
                    if outcome.review_skipped:
                        review_summary += f"，保留原底色未改 {outcome.review_skipped} 处"
                    review_summary += "）"
                log_callback(f"[INFO] 工作表已处理：{entry.name}{review_summary}")

        # 图表和 SmartArt 在单元格之后写：链接到格子的系列名、类别名照格子写完的文字写。
        if embedded_text is not None and getattr(embedded_text, "charts", False):
            from core.xlsx_charts import apply_chart_translations

            try:
                apply_chart_translations(
                    package,
                    translations=embedded_text.translations,
                    translation_only=output_translation_only,
                    target_lang=embedded_text.target_lang,
                    shared_strings=shared_strings,
                    coverage=embedded_text.chart_coverage,
                    review_marks=review_mark_map,
                    review_positions=review_positions,
                    log_callback=log_callback,
                )
            except Exception as exc:  # noqa: BLE001 - 图表写不了不该连累单元格的译文
                logger.warning(f"写入图表和 SmartArt 失败：{exc!r}")
                if log_callback:
                    log_callback("[WARN] 图表和 SmartArt 写入失败，保持原文")

        if keep_original_sheets and snapshots:
            cloned_frozen = _clone_original_sheets(
                package,
                content_types,
                workbook_root,
                workbook_part,
                workbook_rels_root,
                snapshots,
                # Excel 的 autofit 是对整本工作簿每张表跑的，克隆出来的原文分表
                # 也逃不掉，它上面的图片同样要先冻结。
                freeze_all_anchors=external_autofit_planned and not lock_row_height,
            )
            # 故意**不**计入 total_anchor_frozen：克隆件上的图片和译文分表上的是同一张，
            # 用户在原文件里只看得见一张。两边都算会让「N 张悬浮图片已固定尺寸」在开了
            # 「保留原文表」时凭空翻倍，那个数字就谁也对不上了。只记日志。
            if cloned_frozen:
                logger.info(
                    f"原文分表克隆件已固定悬浮图片锚点：{cloned_frozen} 处"
                    "（与译文分表是同一批图片，不计入汇总）"
                )
            workbook_dirty = True

        # 在克隆原文分表之后：那些分表里的公式也可能数译过的分表。
        if formula_text is not None and review_positions is not None:
            written = _load_sheet_entries(package, workbook_root, workbook_part, workbook_rels_root)
            clones = written[len(entries) :] + [entry for entry in entries if entry.name in unchecked_sheets]
            checked = [entry for entry in entries if entry.name not in unchecked_sheets]
            found, swaps = _formula_findings(package, formula_text, checked, clones, written, tables, workbook_root, shared_strings)
            review_positions.extend(found)
            if found and swaps is None and log_callback:  # 有能换的，由调用方换完再报
                log_callback(f"[WARN] 公式里的文字没有翻译，结果可能会变，已列入需复核 {len(found)} 项")
            if swaps is not None and stats is not None:
                stats["formula_swaps"] = swaps  # 整个任务都写完、确认翻完了，再由调用方统一换

        # 克隆原文分表之后做：原文分表里的公式指向同一张表格，也要跟着新列名走。
        if tables.tables:
            all_entries = _load_sheet_entries(package, workbook_root, workbook_part, workbook_rels_root)
            if tables.finish(package, [entry.part for entry in all_entries], workbook_root):
                workbook_dirty = True

        if removed_formula and _drop_calc_chain(
            package, content_types, workbook_part, workbook_rels_root
        ):
            workbook_dirty = True

        if styles.dirty:
            package.write(styles_part, styles.serialize())
        if workbook_dirty:
            package.write(workbook_part, _serialize(workbook_root))
            package.write(workbook_rels_path, _serialize(workbook_rels_root))
        if content_types.dirty:
            package.write("[Content_Types].xml", content_types.serialize())

        if stats is not None:
            stats["mutated_cells"] = total_mutated_cells
            stats["anchor_frozen_count"] = total_anchor_frozen
            stats["truncated_cells"] = len(truncated_positions)
            stats["truncated_positions"] = truncated_positions
            stats["rich_cells"] = total_rich_cells
            stats["marked_cells"] = total_marked_cells
            if embedded_stats is not None:
                stats["shape_paragraphs"] = embedded_stats.shape_paragraphs
                stats["comments"] = embedded_stats.comments
                stats["shrunk_shapes"] = embedded_stats.shrunk_shapes
                stats["grown_shapes"] = embedded_stats.grown_shapes
                stats["row_grown_shapes"] = embedded_stats.row_grown_shapes
                stats["overflow_shapes"] = embedded_stats.overflow_shapes

        if error_positions and log_callback:
            # 这些格子存的是 #N/A / #REF! 这类错误值。它们被抽取端当成普通文本
            # 送去翻译过（钱已经花了），但改写它们等于把 Excel 的计算结果换成一段
            # 译文，所以一律按原样保留。默默不写用户会以为是漏译，得说一声。
            shown = "、".join(error_positions[:5])
            more = f" 等 {len(error_positions)} 处" if len(error_positions) > 5 else ""
            log_callback(
                f"[INFO] 共 {len(error_positions)} 个单元格是错误值（#N/A、#REF! 之类），"
                f"已保持原样，未写入译文：{shown}{more}"
            )

        if truncated_positions and log_callback:
            shown = "、".join(truncated_positions[:5])
            more = (
                f" 等 {len(truncated_positions)} 处"
                if len(truncated_positions) > 5
                else ""
            )
            log_callback(
                f"[WARN] 共 {len(truncated_positions)} 个单元格超过 Excel 的 "
                f"{MAX_CELL_TEXT_LEN} 字上限，已被截断：{shown}{more}"
            )

        package.save()
    finally:
        package.close()
