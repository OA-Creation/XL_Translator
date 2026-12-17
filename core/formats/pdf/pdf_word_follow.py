"""PDF 转 Word 译完转回 PDF 后，摆在页面固定位置的图跟着旁边的字挪（反馈 #28 讲义第 28、33、66 页）。

pdf2docx 把图（讲义的箭头图、证明表左边的竖线）按「离页顶多少」摆，图上的标签、证明表的每一行却是
正文，跟着上面的字走。译文比原文短，上面的字少占一行，标签、证明表整体往上移，图不动：图 28 的
(i)、(ii) 压到三角形底边上，第 28 页证明表的竖线从第 2 行才开始，第 33 页的竖线穿过「13.」「16.」。
多占一行就往下错。错多少看每次译文的长短，转换时定不下来。

做法：译文转回 PDF 以后量。图的范围里、原文就有的那几行字（图上的 x、(i)，证明表的「1. P1」），在
转回的 PDF 上找同样的字，看它比原文往下（往上）挪了多少，图跟着挪同样多。量的是字的基线，不受字体
上下留白不同的影响。找不到、或者各行挪得不一样多（相差超过一行）时不动，不猜。
"""
from __future__ import annotations

import re
from pathlib import Path

from loguru import logger

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
_EMU_PER_POINT = 12700
_SPACE = re.compile(r"\s+")

#: 图的左右各放宽多少磅找字（证明表的行在竖线右边一点）。
_SIDE = 60.0
#: 转回的 PDF 上同样的字，横向最多差多少磅还算同一处。
_SAME_X = 15.0
#: 最多认多大的上下挪动（磅）：再远就当是别处的同样的字。
_REACH = 120.0
#: 各行挪的距离相差不超过这么多（磅）才算一起挪。
_AGREE = 6.0
#: 挪不到这么多（磅）就不动。
_MIN_SHIFT = 1.0


def _lines(page) -> list[tuple[str, float, float]]:
    """这一页每一行：(去掉空白的文字, 横向中点, 基线)。"""
    found = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines") or []:
            spans = [span for span in line.get("spans", []) if span.get("text", "").strip()]
            if not spans:
                continue
            text = _SPACE.sub("", "".join(span["text"] for span in spans))
            x0, _y0, x1, _y1 = line["bbox"]
            found.append((text, (x0 + x1) / 2, float(spans[0]["origin"][1])))
    return found


def picture_shift(box: tuple[float, float, float, float], source: list, rendered: list) -> float | None:
    """box 是图在原文页上的位置（x0, y0, x1, y1，磅）。返回图要往下挪多少磅；量不出来时 None。"""
    x0, y0, x1, y1 = box
    shifts = []
    for text, middle, base in source:
        if not (y0 - 2 <= base <= y1 + 2 and x0 - _SIDE <= middle <= x1 + _SIDE):
            continue
        candidates = [(abs(base2 - base), base2 - base) for text2, middle2, base2 in rendered
                      if text2 == text and abs(middle2 - middle) <= _SAME_X and abs(base2 - base) <= _REACH]
        if not candidates:
            continue
        candidates.sort()
        if len(candidates) > 1 and abs(candidates[1][0] - candidates[0][0]) < _AGREE:
            continue  # 两处都差不多近，认不准是哪一处
        shifts.append(candidates[0][1])
    if not shifts:
        return None
    shifts.sort()
    if shifts[-1] - shifts[0] > _AGREE:
        return None
    return shifts[len(shifts) // 2]


def _page_box(anchor) -> tuple[float, float, float, float] | None:
    horizontal, vertical = anchor.find(f"{_WP}positionH"), anchor.find(f"{_WP}positionV")
    extent = anchor.find(f"{_WP}extent")
    if horizontal is None or vertical is None or extent is None:
        return None
    if horizontal.get("relativeFrom") != "page" or vertical.get("relativeFrom") != "page":
        return None
    try:
        left = int(horizontal.findtext(f"{_WP}posOffset") or "") / _EMU_PER_POINT
        top = int(vertical.findtext(f"{_WP}posOffset") or "") / _EMU_PER_POINT
        width, height = int(extent.get("cx") or 0) / _EMU_PER_POINT, int(extent.get("cy") or 0) / _EMU_PER_POINT
    except ValueError:
        return None
    return left, top, left + width, top + height


def follow_pictures(docx_path: Path, source_pdf: Path, rendered_pdf: Path, skip: frozenset[int] = frozenset()) -> int:
    """docx_path 刚转成 rendered_pdf；按上面的办法挪图，返回挪了几张。
    图的位置得还是转换时按原文摆的：skip 里的页（从 0 数）缩过字号、图已经跟着挪过，不再量。"""
    try:
        from core.formats.pdf.pdf_component import require_fitz

        fitz = require_fitz()
    except Exception:  # noqa: BLE001 - no PyMuPDF: leave the pictures where they are
        return 0
    from docx import Document

    from core.formats.pdf.pdf_word_fit import _anchors, _tails, page_groups, page_starts, pdf_page_texts

    doc = Document(str(docx_path))
    groups = page_groups(doc.element.body)
    moved = 0
    with fitz.open(source_pdf) as source, fitz.open(rendered_pdf) as rendered:
        if len(groups) != len(source):
            return 0
        if len(rendered) == len(groups):
            starts: list[int] | None = list(range(len(groups)))
        else:
            # 有的页放不下多出了页：按每页原文的定位句找它从转回的 PDF 第几页开始（core.pdf_word_fit）
            starts = page_starts(_anchors(groups), pdf_page_texts(rendered_pdf), _tails(groups))
        if starts is None:
            return 0
        for number, (group, source_page) in enumerate(zip(groups, source)):
            if number in skip or starts[number] >= len(rendered):
                continue
            rendered_page = rendered[starts[number]]
            anchors = [anchor for element in group for anchor in element.iter(f"{_WP}anchor")]
            boxes = [(anchor, _page_box(anchor)) for anchor in anchors]
            boxes = [(anchor, box) for anchor, box in boxes if box is not None]
            if not boxes:
                continue
            source_lines, rendered_lines = _lines(source_page), _lines(rendered_page)
            for anchor, box in boxes:
                shift = picture_shift(box, source_lines, rendered_lines)
                if shift is None or abs(shift) < _MIN_SHIFT:
                    continue
                offset = anchor.find(f"{_WP}positionV/{_WP}posOffset")
                offset.text = str(round(int(offset.text) + shift * _EMU_PER_POINT))
                moved += 1
    if moved:
        doc.save(str(docx_path))
        logger.info(f"[PDF] {moved} 张图跟着旁边的字挪到原文的相对位置")
    return moved
