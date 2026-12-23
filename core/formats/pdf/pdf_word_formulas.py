"""PDF 转 Word 后，整行都是公式、没有要翻译的字的那几行，换成原文那一块的图（反馈 #28 讲义第 87、88、91 页）。

讲义里单独成行的公式（「x^y = x^{y_t 2^t + …} = (x^{y_t 2^t})(…)…」「log_b n = 1/log_a b (log_a n)」）
pdf2docx 转不好：大括号、大圆括号是 TeX 的大号字形，转出来没了；上标的上标压平；两行的公式拆成一张
十几格的表，分数的分子、分母各占一格，Word 里排出来散成几堆（第 91 页上面两行）。这些行没有要翻译的字，
送去翻译只会出错（第 88 页把 log_a 的 log 译成「对数」，第 87 页的公式行被标成「保留原文」）。

做法：在原 PDF 上找出这样的公式块：一行（上下标、大括号连在一起算一行）里没有一个词，只有字母、数字、
运算符号，而且有上下标、数学符号或 TeX 的数学字体（是公式不是页码）；上下挨着的公式行、隔得不远的同一行
算一块。再在转出的 Word 同一页里找文字正好是这一块的那几段（一段、几段相邻的段、整张表、表里整几行），
把它们换成原文这一块的图（按原样从 PDF 上画下来，含大号括号、分数线），图按行内放，跟着上面的字走。
对不上（Word 里这块的字和别的字并在一段，或少了、多了字）的块不动，照旧按文字翻译。

「词」见 core.math_words.is_word：两个以上字母连写（同一截字里），或任何一个汉字、假名、韩文；log、sin、
max、mod 这些数学里的函数名、「(ii)」这样的编号不算词。
"""
from __future__ import annotations

import io
import json
import os
import re
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from core.math_words import _SUBSET_PREFIX, TEX_MATH_FONT, is_word
from core.formats.pdf.pdf_text_operators import keep_text_when_redacting
from core.formats.pdf.pdf_word_fit import page_groups

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_EMU_PER_POINT = 12700

#: 运算、关系、箭头这些符号：一行里有它们才算公式（只有数字的是页码、表里的数）。
_MATH_CHARS = re.compile(r"[=+\-−×÷·<>≤≥≠≈≡∼∝∈∉∋⊂⊃⊆⊇⊊∪∩∧∨¬→←↔⇒⇐⇔↦∑∏∫√∞±∓∂∇∀∃∅|/^′⌈⌉⌊⌋]")
#: 比这一行最大字号小到这个比例以下的字算上下标。
_SCRIPT_RATIO = 0.85
#: 同一行里两截字隔开超过最大字号的这么多倍，算两块（例题框里一行排着几个 log 式子）。
_SEGMENT_GAP = 1.5
#: 上下两行公式隔得不超过字号的这么多倍，又左右有重叠，算一块（两行的等式、分子分母）。
_ROW_GAP = 0.8
#: 找大号括号、分数线这些出界的笔画时，上下最多放出字号的这么多倍。
_REACH = 1.5
#: 块四周这么近（磅）的笔画算块自己的（根号线、上划线）或挨着块的（图上的线）。
_NEAR = 3.0
#: 图四周留白（磅）。
_PAD = 1.0
#: 画图的倍数（72 dpi 的几倍）。
_ZOOM = 4.0
#: 这里放的公式图的名字开头。
FORMULA_PICTURE_NAME = "Formula"


def _tex_math_font(name: str) -> bool:
    return bool(TEX_MATH_FONT.fullmatch(_SUBSET_PREFIX.sub("", name or "")))


def _alnum(text: str) -> Counter:
    return Counter(char for char in text if char.isalnum())


@dataclass
class _Span:
    text: str
    font: str
    size: float
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class Block:
    """原文上的一块公式：范围（磅）和里面的字母数字（TeX 数学字体里的不算，转 Word 后它们换了字）。"""

    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    chars: Counter = field(default_factory=Counter)


def _spans(page) -> list[_Span]:
    found = []
    for block in page.get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                if not span.get("text", "").strip():
                    continue
                x0, y0, x1, y1 = span["bbox"]
                found.append(_Span(span["text"], span.get("font", ""), float(span.get("size") or 0), x0, y0, x1, y1))
    return found


def _rows(spans: list[_Span]) -> list[list[_Span]]:
    """上下有重叠的字连成一行（上下标、大号括号和它旁边的字在一行）。"""
    rows: list[list[_Span]] = []
    for span in sorted(spans, key=lambda item: (item.y0 + item.y1) / 2):
        for row in rows:
            top, bottom = min(item.y0 for item in row), max(item.y1 for item in row)
            overlap = min(bottom, span.y1) - max(top, span.y0)
            if overlap > 0.3 * min(bottom - top, span.y1 - span.y0):
                row.append(span)
                break
        else:
            rows.append([span])
    return rows


def _segments(row: list[_Span]) -> list[list[_Span]]:
    ordered = sorted(row, key=lambda item: item.x0)
    size = max(item.size for item in ordered)
    pieces: list[list[_Span]] = [[ordered[0]]]
    for span in ordered[1:]:
        if span.x0 - max(item.x1 for item in pieces[-1]) > _SEGMENT_GAP * size:
            pieces.append([span])
        else:
            pieces[-1].append(span)
    return pieces


#: 一截字是什么：公式、像公式（没有词，也没有上下标和数学符号：分子「1」、页码「12」）、话。
_FORMULA, _PLAIN, _PROSE = "formula", "plain", "prose"


def _kind(segment: list[_Span]) -> str:
    size = max(item.size for item in segment)
    if any(is_word(item.text) for item in segment):
        return _PROSE
    if not any(char.isalnum() for item in segment for char in item.text):
        return _PROSE
    if any(item.size < size * _SCRIPT_RATIO or _tex_math_font(item.font) or _MATH_CHARS.search(item.text)
           for item in segment):
        return _FORMULA
    return _PLAIN


def _box(spans: list[_Span]) -> tuple[float, float, float, float]:
    return (min(item.x0 for item in spans), min(item.y0 for item in spans),
            max(item.x1 for item in spans), max(item.y1 for item in spans))


def formula_blocks(page) -> tuple[list[Block], list[tuple[float, float, float, float]]]:
    """这一页的公式块，和其余的字（找块的上下界用）各自的范围。"""
    spans = _spans(page)
    if not spans:
        return [], []
    pieces: list[tuple[list[_Span], str]] = []
    for row in _rows(spans):
        pieces.extend((segment, _kind(segment)) for segment in _segments(row))
    # 上下挨着、左右有重叠的公式行并成一块；只有数字字母的一截（分子「1」）挨着公式才算进去
    candidates = [(segment, kind) for segment, kind in pieces if kind != _PROSE]
    parent = list(range(len(candidates)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    boxes = [_box(segment) for segment, _kind_ in candidates]
    sizes = [max(item.size for item in segment) for segment, _kind_ in candidates]
    for first in range(len(candidates)):
        for second in range(first + 1, len(candidates)):
            a, b = boxes[first], boxes[second]
            gap = max(a[1], b[1]) - min(a[3], b[3])
            if gap <= _ROW_GAP * max(sizes[first], sizes[second]) and min(a[2], b[2]) > max(a[0], b[0]):
                parent[find(first)] = find(second)
    merged: dict[int, list[int]] = {}
    for index in range(len(candidates)):
        merged.setdefault(find(index), []).append(index)
    kept = [members for members in merged.values() if any(candidates[index][1] == _FORMULA for index in members)]
    inside = {index for members in kept for index in members}
    others = [_box(segment) for segment, kind in pieces if kind == _PROSE]
    others += [boxes[index] for index in range(len(candidates)) if index not in inside]
    formula = [segment for segment, _kind_ in candidates]
    blocks = []
    for members in kept:
        spans_in = [span for index in members for span in formula[index]]
        x0, y0, x1, y1 = _box(spans_in)
        # 这一块和别的字竖着叠在一起（夹在一段话中间），不当成单独的公式
        if any(min(x1, ox1) > max(x0, ox0) and min(y1, oy1) - max(y0, oy0) > 0.5 for ox0, oy0, ox1, oy1 in others):
            continue
        chars = Counter()
        for span in spans_in:
            if not _tex_math_font(span.font):
                chars.update(_alnum(span.text))
        blocks.append(Block(x0, y0, x1, y1, max(sizes[index] for index in members), chars))
    return blocks, others


def _straight(path) -> bool:
    """只由横线、竖线、细长方块组成（表格线、底色框）。"""
    for item in path.get("items", []):
        kind = item[0]
        if kind == "l":
            start, end = item[1], item[2]
            if abs(start.x - end.x) > 0.5 and abs(start.y - end.y) > 0.5:
                return False
        elif kind != "re":
            return False
    return True


def on_figure(page, block: Block) -> bool:
    """这一块压在图上（图里的标签、Hasse 图上的 {1,2,3}）：块旁边有斜线、曲线伸到块外面去。
    换成图会把图的线截一段进来，和 Word 里原来的图叠成两份，这种不换。表格线、圆角的底色框（把整块围在里面）、
    整个落在块里的笔画（根号、大号括号画成的线）不算。"""
    near = (block.x0 - _NEAR, block.y0 - _NEAR, block.x1 + _NEAR, block.y1 + _NEAR)
    for path in page.get_drawings():
        rect = path["rect"]
        if rect.x1 < near[0] or rect.x0 > near[2] or rect.y1 < near[1] or rect.y0 > near[3]:
            continue
        inside = rect.x0 >= near[0] and rect.x1 <= near[2] and rect.y0 >= near[1] and rect.y1 <= near[3]
        around = rect.x0 <= block.x0 and rect.x1 >= block.x1 and rect.y0 <= block.y0 and rect.y1 >= block.y1
        if not inside and not around and not _straight(path):
            return True
    return False


def _line_art_boxes(group: list) -> list[tuple[float, float, float, float]]:
    """这一页上 core.pdf_word_line_art 按页面定位画的竖线图（证明表）的范围（磅）。"""
    from core.formats.pdf.pdf_word_line_art import LINE_ART_NAME

    wp = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
    found = []
    for element in group:
        for anchor in element.iter(f"{wp}anchor"):
            doc_pr = anchor.find(f"{wp}docPr")
            if doc_pr is None or not (doc_pr.get("name") or "").startswith(f"{LINE_ART_NAME} "):
                continue
            try:
                left = int(anchor.find(f"{wp}positionH/{wp}posOffset").text) / _EMU_PER_POINT
                top = int(anchor.find(f"{wp}positionV/{wp}posOffset").text) / _EMU_PER_POINT
                extent = anchor.find(f"{wp}extent")
                width, height = int(extent.get("cx")) / _EMU_PER_POINT, int(extent.get("cy")) / _EMU_PER_POINT
            except (AttributeError, TypeError, ValueError):
                continue
            found.append((left, top, left + width, top + height))
    return found


def _ink_clip(page, block: Block, others, fitz) -> tuple[float, float, float, float] | None:
    """这一块实际画出来的范围：TeX 的大号括号比字的范围高出一截，所以按画出来的样子量。
    上下最多放出 _REACH 倍字号，不越过别的字一半的空当；量的是这一带里文字画出来的部分
    （去掉文字前后的图相减），加上落在这块左右之内的细线（分数线、根号线），
    不算框线、底色这些比这块还宽的东西。"""
    reach = _REACH * block.size
    top, bottom = block.y0 - reach, block.y1 + reach
    for ox0, oy0, ox1, oy1 in others:
        if min(block.x1, ox1) <= max(block.x0, ox0):
            continue
        if oy1 <= block.y0:
            top = max(top, (oy1 + block.y0) / 2)
        elif oy0 >= block.y1:
            bottom = min(bottom, (block.y1 + oy0) / 2)
    band = fitz.Rect(block.x0 - 2, max(0.0, top), block.x1 + 2, min(page.rect.height, bottom))
    x0, y0, x1, y1 = block.x0, block.y0, block.x1, block.y1
    try:
        import numpy as np

        before = page.get_pixmap(clip=band, matrix=fitz.Matrix(2, 2), alpha=False)
        copy = fitz.open()
        copy.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        blank = copy[0]
        keep_text_when_redacting(blank)
        blank.add_redact_annot(band)
        blank.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                               text=fitz.PDF_REDACT_TEXT_REMOVE)
        after = blank.get_pixmap(clip=band, matrix=fitz.Matrix(2, 2), alpha=False)
        copy.close()
        if (before.w, before.h, before.n) == (after.w, after.h, after.n):
            shape = (before.h, before.w, before.n)
            diff = np.abs(np.frombuffer(before.samples, dtype=np.uint8).reshape(shape).astype(int)
                          - np.frombuffer(after.samples, dtype=np.uint8).reshape(shape).astype(int)).max(axis=2) > 40
            rows = np.where(diff.any(axis=1))[0]
            cols = np.where(diff.any(axis=0))[0]
            if len(rows) and len(cols):
                x0 = min(x0, band.x0 + cols.min() / 2)
                x1 = max(x1, band.x0 + (cols.max() + 1) / 2)
                y0 = min(y0, band.y0 + rows.min() / 2)
                y1 = max(y1, band.y0 + (rows.max() + 1) / 2)
    except Exception as exc:  # noqa: BLE001 - measuring the ink is best effort; the text box still holds
        logger.debug(f"[PDF] 量不出公式画出来的范围，按字的范围：{exc!r}")
    for path in page.get_drawings():
        rect = path["rect"]
        if (rect.x0 >= block.x0 - 2 and rect.x1 <= block.x1 + 2 and rect.y0 >= block.y0 - _NEAR
                and rect.y1 <= block.y1 + _NEAR and min(rect.width, rect.height) <= 2):
            x0, y0, x1, y1 = min(x0, rect.x0), min(y0, rect.y0), max(x1, rect.x1), max(y1, rect.y1)
    x0, y0 = max(band.x0, x0 - _PAD), max(band.y0, y0 - _PAD)
    x1, y1 = min(band.x1, x1 + _PAD), min(band.y1, y1 + _PAD)
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    return x0, y0, x1, y1


def render_block(page, clip: tuple, fitz) -> bytes:
    return page.get_pixmap(clip=fitz.Rect(*clip), matrix=fitz.Matrix(_ZOOM, _ZOOM), alpha=True).tobytes("png")


# ---- Word 这边 ----

def _text_nodes(element) -> list:
    return [node for node in element.iter(f"{_W}t", f"{_M}t")]


def _run_font(node) -> str:
    run = node.getparent()
    fonts = run.find(f"{_W}rPr/{_W}rFonts") if run is not None else None
    return (fonts.get(f"{_W}ascii") or "") if fonts is not None else ""


def _unit_chars(element) -> Counter | None:
    """一段（一张表）的字母数字，有词时返回 None。Cambria Math 里的字（原文 TeX 数学字体的字，
    换过字形）不算，和 formula_blocks 一样；Word 公式（m:t）里的照算。"""
    from core.formats.pdf.pdf_word_symbols import MATH_FONT

    chars: Counter = Counter()
    for node in _text_nodes(element):
        text = node.text or ""
        if is_word(text):
            return None
        if node.tag == f"{_W}t" and _run_font(node) == MATH_FONT:
            continue
        chars.update(_alnum(text))
    return chars


def _has_object(element) -> bool:
    return next(element.iter(f"{_W}drawing", f"{_W}pict", f"{_W}object"), None) is not None


@dataclass
class _Unit:
    """Word 里可以整个换成图的一处：一段（顶层或格子里的），或一整张顶层的表。"""

    element: Any
    chars: Counter


def _units(group: list) -> list[_Unit]:
    units: list[_Unit] = []

    def visit_table(table) -> None:
        for paragraph in table.iter(f"{_W}p"):
            if paragraph.getparent() is not None and paragraph.getparent().tag == f"{_W}tc":
                add_paragraph(paragraph)

    def add_paragraph(paragraph) -> None:
        if _has_object(paragraph) or not "".join(node.text or "" for node in _text_nodes(paragraph)).strip():
            return
        chars = _unit_chars(paragraph)
        if chars:
            units.append(_Unit(paragraph, chars))

    for element in group:
        if element.tag == f"{_W}p":
            add_paragraph(element)
        elif element.tag == f"{_W}tbl":
            if not _has_object(element):
                chars = _unit_chars(element)
                if chars:
                    units.append(_Unit(element, chars))
                    continue
            visit_table(element)
    return units


def _contains(outer: Counter, inner: Counter) -> bool:
    return all(outer[char] >= count for char, count in inner.items())


def match_units(blocks: list[Block], units: list[_Unit]) -> list[tuple[Block, list[_Unit]]]:
    """每块公式对上 Word 里的哪几处：按顺序，每处的字都在这一块里，合起来正好是这一块的字。"""
    left = [Counter(block.chars) for block in blocks]
    taken: list[list[_Unit]] = [[] for _ in blocks]
    for unit in units:
        for index, remaining in enumerate(left):
            if remaining and _contains(remaining, unit.chars):
                remaining.subtract(unit.chars)
                left[index] = +remaining
                taken[index].append(unit)
                break
    return [(block, found) for block, found, remaining in zip(blocks, taken, left) if found and not remaining]


def _section_left(element) -> float:
    """element 所在分节的左页边距（磅）。"""
    node = element
    while node is not None and node.getparent() is not None and node.getparent().tag != f"{_W}body":
        node = node.getparent()
    while node is not None:
        sect = node.find(f"{_W}pPr/{_W}sectPr") if node.tag == f"{_W}p" else (node if node.tag == f"{_W}sectPr" else None)
        if sect is not None:
            margin = sect.find(f"{_W}pgMar")
            try:
                return float(margin.get(f"{_W}left") or 0) / 20 if margin is not None else 0.0
            except ValueError:
                return 0.0
        node = node.getnext()
    return 0.0


def _twips(value: float) -> str:
    return str(max(0, round(value * 20)))


def _picture_run(document, png: bytes, clip: tuple):
    from docx.shared import Pt
    from docx.text.paragraph import Paragraph

    holder = document.element.body.makeelement(f"{_W}p", {})
    paragraph = Paragraph(holder, document._body)
    run = paragraph.add_run()
    run.add_picture(io.BytesIO(png), width=Pt(clip[2] - clip[0]), height=Pt(clip[3] - clip[1]))
    for doc_pr in run._r.iter("{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr"):
        doc_pr.set("name", f"{FORMULA_PICTURE_NAME} {doc_pr.get('id')}")
    return run._r


def _free_line_height(p_pr) -> None:
    """固定行距会把图裁掉：行距改回单倍（段前段后不动）。"""
    spacing = p_pr.find(f"{_W}spacing") if p_pr is not None else None
    if spacing is not None:
        for name in ("line", "lineRule"):
            spacing.attrib.pop(f"{_W}{name}", None)


def _loosen_rows(element) -> None:
    """图放进格子里：所在各行的固定行高改成最小值，图高出来时行跟着长。"""
    node = element.getparent()
    while node is not None:
        if node.tag == f"{_W}tr":
            height = node.find(f"{_W}trPr/{_W}trHeight")
            if height is not None and height.get(f"{_W}hRule") == "exact":
                height.set(f"{_W}hRule", "atLeast")
        node = node.getparent()


def _fill_paragraph(paragraph, run, indent: float | None = None) -> None:
    """段里的字换成图。indent 给出时（顶层的段）图的左边按原文摆：靠左、左缩进到原文的位置。
    格子里的段不知道格子在页上的位置，缩进、对齐照 pdf2docx 排的。"""
    from docx.oxml import parse_xml

    for child in list(paragraph):
        if child.tag != f"{_W}pPr":
            paragraph.remove(child)
    paragraph.append(run)
    p_pr = paragraph.find(f"{_W}pPr")
    if p_pr is None:
        p_pr = paragraph.makeelement(f"{_W}pPr", {})
        paragraph.insert(0, p_pr)
    _free_line_height(p_pr)
    if indent is not None:
        for name in ("ind", "jc", "numPr", "tabs"):
            for node in p_pr.findall(f"{_W}{name}"):
                p_pr.remove(node)
        ind = parse_xml(f'<w:ind xmlns:w="{_W[1:-1]}" w:left="{_twips(indent)}" w:right="0" w:firstLine="0"/>')
        jc = parse_xml(f'<w:jc xmlns:w="{_W[1:-1]}" w:val="left"/>')
        # pPr 里 ind、jc 排在 spacing 之后、rPr 和 sectPr 之前
        follow = next((p_pr.find(f"{_W}{name}") for name in ("textDirection", "textAlignment", "outlineLvl",
                                                             "rPr", "sectPr", "pPrChange")
                       if p_pr.find(f"{_W}{name}") is not None), None)
        for node in (ind, jc):
            if follow is not None:
                follow.addprevious(node)
            else:
                p_pr.append(node)
    _loosen_rows(paragraph)


def _new_paragraph(run, indent: float, before: str | None):
    from docx.oxml import parse_xml

    spacing = f'<w:spacing w:before="{before}" w:after="0"/>' if before else '<w:spacing w:after="0"/>'
    paragraph = parse_xml(
        f'<w:p xmlns:w="{_W[1:-1]}"><w:pPr>{spacing}<w:ind w:left="{_twips(indent)}" w:right="0" '
        f'w:firstLine="0"/><w:jc w:val="left"/></w:pPr></w:p>')
    paragraph.append(run)
    return paragraph


def _first_before(element) -> str | None:
    spacing = next(element.iter(f"{_W}spacing"), None)
    return spacing.get(f"{_W}before") if spacing is not None else None


def _row_of(paragraph):
    node = paragraph.getparent()
    while node is not None and node.tag != f"{_W}tr":
        node = node.getparent()
    return node


def _text_paragraphs(element) -> list:
    return [paragraph for paragraph in element.iter(f"{_W}p")
            if "".join(node.text or "" for node in _text_nodes(paragraph)).strip()]


def _replace(document, block_clip: tuple, units: list[_Unit], group: list, png: bytes) -> bool:
    """把 units 换成一张图。能换返回 True。"""
    elements = [unit.element for unit in units]

    def run():
        return _picture_run(document, png, block_clip)

    top_level = all(any(element is item for item in group) for element in elements)
    if top_level:
        indexes = [next(number for number, item in enumerate(group) if item is element) for element in elements]
        between = [group[number] for number in range(indexes[0], indexes[-1] + 1) if number not in indexes]
        if indexes != sorted(indexes) or any(_text_paragraphs(item) or _has_object(item) for item in between):
            return False
        if any(element.tag == f"{_W}p" and element.find(f"{_W}pPr/{_W}sectPr") is not None for element in elements[1:]):
            return False
        first = elements[0]
        if first.tag == f"{_W}p":
            _fill_paragraph(first, run(), block_clip[0] - _section_left(first))
        else:
            indent = block_clip[0] - _section_left(first)
            first.addprevious(_new_paragraph(run(), indent, _first_before(first)))
            first.getparent().remove(first)
        for element in elements[1:]:
            element.getparent().remove(element)
        return True
    if any(any(element is item for item in group) for element in elements):
        return False
    if len(elements) == 1:
        _fill_paragraph(elements[0], run())
        return True
    # 表里的几格：它们得正好占满同一张表里相邻的几整行（分数的分子、分母各占一格）
    rows = []
    for element in elements:
        row = _row_of(element)
        if row is None:
            return False
        if not any(row is item for item in rows):
            rows.append(row)
    table = rows[0].getparent()
    all_rows = [child for child in table if child.tag == f"{_W}tr"]
    if any(row.getparent() is not table for row in rows):
        return False
    numbers = sorted(next(number for number, item in enumerate(all_rows) if item is row) for row in rows)
    if numbers != list(range(numbers[0], numbers[-1] + 1)):
        return False
    inside = [paragraph for row in rows for paragraph in _text_paragraphs(row)]
    if len(inside) != len(elements) or any(not any(paragraph is element for element in elements) for paragraph in inside):
        return False
    if any(_has_object(row) for row in rows):
        return False
    rows = [all_rows[number] for number in numbers]
    first_row = rows[0]
    cells = [child for child in first_row if child.tag == f"{_W}tc"]
    columns = len(table.findall(f"{_W}tblGrid/{_W}gridCol")) or len(cells)
    keep = cells[0]
    for cell in cells[1:]:
        first_row.remove(cell)
    tc_pr = keep.find(f"{_W}tcPr")
    if tc_pr is None:
        tc_pr = keep.makeelement(f"{_W}tcPr", {})
        keep.insert(0, tc_pr)
    for name in ("gridSpan", "vMerge", "hMerge"):
        for node in tc_pr.findall(f"{_W}{name}"):
            tc_pr.remove(node)
    width = tc_pr.find(f"{_W}tcW")
    widths = [float(column.get(f"{_W}w") or 0) for column in table.findall(f"{_W}tblGrid/{_W}gridCol")]
    if width is not None and widths:
        width.set(f"{_W}w", str(round(sum(widths))))
        width.set(f"{_W}type", "dxa")
    if columns > 1:
        span = tc_pr.makeelement(f"{_W}gridSpan", {f"{_W}val": str(columns)})
        follow = tc_pr.find(f"{_W}tcW")
        if follow is not None:
            follow.addnext(span)
        else:
            tc_pr.insert(0, span)
    for child in list(keep):
        if child.tag != f"{_W}tcPr":
            keep.remove(child)
    indent_node = table.find(f"{_W}tblPr/{_W}tblInd")
    try:
        table_indent = float(indent_node.get(f"{_W}w") or 0) / 20 if indent_node is not None else 0.0
    except ValueError:
        table_indent = 0.0
    indent = block_clip[0] - _section_left(table) - table_indent
    keep.append(_new_paragraph(run(), indent, None))
    height = first_row.find(f"{_W}trPr/{_W}trHeight")
    if height is not None:
        height.set(f"{_W}hRule", "atLeast")
    for row in rows[1:]:
        table.remove(row)
    _loosen_rows(keep)
    return True


def pictured_regions_path(docx_path: Path) -> Path:
    """``picture_formulas`` 记下换成图的地方的文件：和转出的 Word 放在一起。"""
    return Path(docx_path).with_name(f"{Path(docx_path).stem}.formula_pictures.json")


def read_pictured_regions(docx_path: Path) -> dict[int, list[tuple[float, float, float, float]]]:
    """转出的 Word 里换成原文图的地方：{原 PDF 第几页（从 1 数）: [(x0, y0, x1, y1) 磅]}；没换过是空的。"""
    path = pictured_regions_path(docx_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {int(page): [tuple(float(value) for value in box)[:4] for box in boxes]  # type: ignore[misc]
                for page, boxes in dict(data.get("pages") or {}).items()}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 - unreadable record: check the pages as before
        logger.info(f"[PDF] 读不出换成图的公式位置：{exc!r}")
        return {}


def write_pictured_regions(docx_path: Path, regions: Mapping[Any, Sequence[Sequence[Any]]]) -> None:
    """Write (or remove when empty) the ``.formula_pictures.json`` sidecar next to ``docx_path``."""
    path = pictured_regions_path(docx_path)
    if not regions:
        path.unlink(missing_ok=True)
        return
    pages = {
        str(int(page)): [[round(float(value), 2) for value in box[:4]] for box in boxes]
        for page, boxes in sorted(regions.items(), key=lambda item: int(item[0]))
        if boxes
    }
    if not pages:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps({"pages": pages}), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug(f"[PDF] 清理临时公式位置文件失败：{exc!r}")
        raise


def _record_regions(docx_path: Path, regions: dict[int, list[tuple]]) -> None:
    """换成图的原文范围记下来：之后拿译文和原文比数字、上下标时，图里的字看不见，不能算丢了
    （core.pdf_babeldoc_check 的 ``pictured``）。"""
    write_pictured_regions(docx_path, regions)


def picture_formulas(docx_path: Path, pdf_path: Path) -> int:
    """整行都是公式的那几处换成原文的图，返回换了几处；换了哪些地方记在 ``pictured_regions_path``。"""
    _record_regions(docx_path, {})
    try:
        from core.formats.pdf.pdf_component import require_fitz

        fitz = require_fitz()
    except Exception:  # noqa: BLE001 - no PyMuPDF: leave the formulas as converted
        return 0
    from docx import Document

    doc = Document(str(docx_path))
    groups = page_groups(doc.element.body)
    replaced = 0
    regions: dict[int, list[tuple]] = {}
    try:
        pdf = fitz.open(pdf_path)
    except Exception as exc:  # noqa: BLE001 - unreadable PDF: nothing to compare with
        logger.info(f"[PDF] 打不开原 PDF 找公式行：{exc!r}")
        return 0
    with pdf:
        if len(groups) != len(pdf):
            return 0
        for page_index, group in enumerate(groups):
            page = pdf[page_index]
            blocks, others = formula_blocks(page)
            if not blocks:
                continue
            line_art = _line_art_boxes(group)
            for block, units in match_units(blocks, _units(group)):
                # 压在图上的不换；证明表的竖线图跟着表里的字挪（core.pdf_word_follow），字换成图就跟不了
                if on_figure(page, block) or any(
                        min(block.x1, x1) > max(block.x0, x0) and min(block.y1, y1) > max(block.y0, y0)
                        for x0, y0, x1, y1 in line_art):
                    continue
                # 上下界也不越过别的公式块（「(iii)」「(iv)」各一块，挨得近）
                neighbours = others + [(item.x0, item.y0, item.x1, item.y1) for item in blocks if item is not block]
                clip = _ink_clip(page, block, neighbours, fitz)
                if clip is None:
                    continue
                if _replace(doc, clip, units, group, render_block(page, clip, fitz)):
                    replaced += 1
                    regions.setdefault(page_index + 1, []).append(tuple(clip))
                    group[:] = [element for element in group if element.getparent() is not None]
    if replaced:
        doc.save(str(docx_path))
        _record_regions(docx_path, regions)
        logger.info(f"[PDF] {replaced} 处整行公式换成了原文的图")
    return replaced
