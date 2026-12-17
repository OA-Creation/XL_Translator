"""转 Word 翻译后，一页原文仍排成一页译文：放不下的页缩小字号。

pdf2docx 每页原文开一个「新页」分节（core.pdf_word_guard 同样按此分页）。译文比原文
长时，一页排不下就溢出到下一页：maple 2026-11-02 的签证审核清单原文 3 页，转回 PDF
成了 5 页，第 2、4 页只有几行，页脚的「第 2 页 / 共 3 页」也落在第 4 页，和原件对不上。

做法：转回 PDF 后，按每页原文独有的几句话找出它在译文 PDF 里从第几页开始，占了不止
一页的，把这一页原文里的字号、段前段后、固定行距和表格最小行高一起按比例缩小，再转
一次 PDF，最多缩到 MIN_SCALE。只动放不下的页，放得下的页原样不变。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

from loguru import logger

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_EMU_PER_TWIP = 635

#: 每轮在上一轮基础上再缩这么多；三轮后约为原来的 73%。
SHRINK_STEP = 0.9
#: 最小缩到原来的这么多，再小就不好读了（与 CAD 降字高的下限一致）。
MIN_SCALE = 0.7
#: 找页用的一句话先取前这么多个字（去掉空白后），和别的页重复就逐步加长；太长容易跨页。
_ANCHOR_LENGTHS = (12, 20, 30)
_MIN_ANCHOR_CHARS = 6
#: 只用每页开头这几段找页：页尾的句子（「第 2 页 / 共 3 页」）溢出时会落到下一页。
_TOP_PARAGRAPHS = 6
_SPACE = re.compile(r"\s+")


@dataclass
class FitResult:
    pages: int
    # 缩过的页（从 1 数，按这一段的页序）→ 最终比例
    scaled: dict[int, float] = field(default_factory=dict)
    # 缩到下限仍放不下的页
    still_over: list[int] = field(default_factory=list)
    # 缩完后每页原文在译文 PDF 里从第几页开始（从 0 数）；对不上位置时为 None
    starts: list[int] | None = None
    # False：译文 PDF 里找不到某一页原文的位置，一页也没缩
    located: bool = True


def _starts_page(sect_pr) -> bool:
    kind = sect_pr.find(f"{_W}type")
    value = kind.get(f"{_W}val") if kind is not None else "nextPage"
    return value in ("nextPage", "oddPage", "evenPage")


def page_groups(body) -> list[list]:
    """body 的顶层块按原文页分组：每组是一页原文的全部块（含结束各分节的段落）。"""
    sections: list[tuple[bool, list]] = []
    current: list = []
    for element in body:
        if element.tag == f"{_W}sectPr":
            sections.append((_starts_page(element), current))
            current = []
            continue
        current.append(element)
        sect_pr = element.find(f"{_W}pPr/{_W}sectPr") if element.tag == f"{_W}p" else None
        if sect_pr is not None:
            sections.append((_starts_page(sect_pr), current))
            current = []
    if current:
        sections.append((False, current))
    groups: list[list] = []
    for index, (starts_page, elements) in enumerate(sections):
        if index == 0 or starts_page or not groups:
            groups.append([])
        groups[-1].extend(elements)
    return groups


def _normalize(text: str) -> str:
    return _SPACE.sub("", text)


def _paragraph_texts(group: list) -> list[str]:
    texts = []
    for element in group:
        paragraphs = [element] if element.tag == f"{_W}p" else list(element.iter(f"{_W}p"))
        for paragraph in paragraphs:
            text = _normalize("".join(node.text or "" for node in paragraph.iter(f"{_W}t")))
            if text:
                texts.append(text)
    return texts


def _unique_pieces(groups: list[list], *, tail: bool) -> list[list[str]]:
    texts = [_paragraph_texts(group) for group in groups]
    joined = ["".join(items) for items in texts]
    result = []
    for index, items in enumerate(texts):
        others = [text for other, text in enumerate(joined) if other != index]
        found = []
        for text in (list(reversed(items)) if tail else items)[:_TOP_PARAGRAPHS]:
            for length in (*_ANCHOR_LENGTHS, len(text)):
                piece = text[-length:] if tail else text[:length]
                if len(piece) >= _MIN_ANCHOR_CHARS and not any(piece in other for other in others):
                    found.append(piece)
                    break
            if len(found) == 3:
                break
        result.append(found)
    return result


def _anchors(groups: list[list]) -> list[list[str]]:
    """每页原文开头几段里、在别的页都没出现过的句子开头（页眉框里的护照号这类每页都有，
    不能用）。只看开头几段：页尾的句子溢出时会落到下一页，拿它找页就找错了页。"""
    return _unique_pieces(groups, tail=False)


def _tails(groups: list[list]) -> list[list[str]]:
    """每页原文最后几段里、别的页都没有的句子结尾：开头几段找不到定位句的页（开头是图上的
    x、y、(i) 这类短标签），从上一页的结尾落在哪一页推出它从哪一页开始。"""
    return _unique_pieces(groups, tail=True)


def pdf_page_texts(pdf_path: Path) -> list[str]:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        texts = []
        for index in range(len(doc)):
            page = doc[index]
            textpage = page.get_textpage()
            try:
                texts.append(_normalize(textpage.get_text_bounded()))
            finally:
                textpage.close()
                page.close()
        return texts
    finally:
        doc.close()


def page_starts(anchors: list[list[str]], page_texts: list[str],
                tails: list[list[str]] | None = None) -> list[int] | None:
    """每页原文在译文 PDF 里从第几页开始（从 0 数）；位置对不上就返回 None（不猜）。

    没有定位句的页（空白页，或只有页眉页脚、每页都一样的页）不用找：按占一页算，排在
    下一个找得到的页前面。#30 的 ICAO 9303 一段夹着三页空白，以前一页找不到就整段
    不缩字号，129 页转回成了 220 页。tails（_tails）给了的话，没定位的页先看上一页的结尾
    落在哪一页，从它的下一页开始。"""
    starts: list[int | None] = [None] * len(anchors)
    located = [index for index, group in enumerate(anchors) if group]
    if not located:
        return None
    previous_index, previous_start = -1, -1
    for index in located:
        # 每页原文都另起一页；中间没定位的页各至少占一页
        begin = previous_start + (index - previous_index)
        hits = [next((page for page in range(begin, len(page_texts)) if anchor in page_texts[page]), None)
                for anchor in anchors[index]]
        hits = [page for page in hits if page is not None]
        if not hits:
            return None
        start = min(hits)
        starts[index] = start
        previous_index, previous_start = index, start
    if starts[located[0]] != located[0]:
        return None  # 开头几页（含没定位的页）各占一页，第一个找得到的页应正好排在它们后面
    # 没定位的页：紧挨在下一个找得到的页前面，各占一页，最后几页排在 PDF 末尾。这一页自己有字
    # （不是空白页，空白页不会多出页来）、上一页的结尾也找得到，就从结尾那页的下一页开始：讲义
    # 第 67、68 页开头是图上的短标签，以前一律往后挤，第 68 页多出来的一页算到第 66 页头上，
    # 第 66 页缩到最小字号，还报「放不下」
    latest: list[int] = [0] * len(anchors)  # 没定位的页最晚从哪一页开始（后面的页各占一页）
    following_start, following_index = len(page_texts), len(anchors)
    for index in range(len(anchors) - 1, -1, -1):
        known = starts[index]
        if known is None:
            latest[index] = following_start - (following_index - index)
        else:
            following_start, following_index = known, index
    for index in range(len(anchors)):
        if starts[index] is not None:
            continue
        starts[index] = latest[index]
        begin = starts[index - 1] if index > 0 else None
        if begin is None or not tails or not tails[index] or not tails[index - 1]:
            continue
        ends = [next((page for page in range(begin, len(page_texts)) if piece in page_texts[page]), None)
                for piece in tails[index - 1]]
        found = [page for page in ends if page is not None]
        if found and begin < max(found) + 1 <= latest[index]:
            starts[index] = max(found) + 1
    result = [int(start) for start in starts if start is not None]
    if any(later <= earlier for earlier, later in pairwise(result)) or result[-1] >= len(page_texts):
        return None
    return result


def pages_per_group(anchors: list[list[str]], page_texts: list[str],
                    tails: list[list[str]] | None = None) -> list[int] | None:
    """每页原文在译文 PDF 里占了几页；位置对不上就返回 None（不猜）。"""
    starts = page_starts(anchors, page_texts, tails)
    if starts is None:
        return None
    ends = starts[1:] + [len(page_texts)]
    return [end - start for start, end in zip(starts, ends)]


def _scale_value(element, attribute: str, ratio: float, minimum: int = 0) -> None:
    value = element.get(attribute)
    if value is None:
        return
    try:
        number = float(value)
    except ValueError:
        return
    element.set(attribute, str(max(minimum, int(round(number * ratio)))))


def _ensure_mark_size(paragraph, default_size: int) -> None:
    p_pr = paragraph.find(f"{_W}pPr")
    if p_pr is None:
        p_pr = paragraph.makeelement(f"{_W}pPr", {})
        paragraph.insert(0, p_pr)
    r_pr = p_pr.find(f"{_W}rPr")
    if r_pr is None:
        r_pr = p_pr.makeelement(f"{_W}rPr", {})
        # pPr 里 rPr 排在 sectPr、pPrChange 之前
        anchor = p_pr.find(f"{_W}sectPr")
        if anchor is None:
            anchor = p_pr.find(f"{_W}pPrChange")
        if anchor is not None:
            anchor.addprevious(r_pr)
        else:
            p_pr.append(r_pr)
    if r_pr.find(f"{_W}sz") is None:
        r_pr.append(r_pr.makeelement(f"{_W}sz", {f"{_W}val": str(default_size)}))


def shrink_group(group: list, ratio: float, default_size: int = 22) -> None:
    """一页原文里的字号、段前段后、固定或最小行距、表格行高（有图片的表的固定行高除外）、浮动图片的竖直位置都乘以 ratio。"""
    for element in group:
        for run in element.iter(f"{_W}r"):
            if not "".join(node.text or "" for node in run.iter(f"{_W}t")).strip():
                continue
            r_pr = run.find(f"{_W}rPr")
            if r_pr is None:
                r_pr = run.makeelement(f"{_W}rPr", {})
                run.insert(0, r_pr)
            if r_pr.find(f"{_W}sz") is None:
                # 没写字号的（链接文字等）按默认字号补上，否则缩不到它
                size = r_pr.makeelement(f"{_W}sz", {f"{_W}val": str(default_size)})
                r_pr.append(size)
        paragraphs = [element] if element.tag == f"{_W}p" else list(element.iter(f"{_W}p"))
        for paragraph in paragraphs:
            if "".join(node.text or "" for node in paragraph.iter(f"{_W}t")).strip():
                continue
            # 空段（表格里打勾的空格子、分节段）按默认字号撑着行高：给段落标记也写上字号
            _ensure_mark_size(paragraph, default_size)
        for tag in (f"{_W}sz", f"{_W}szCs"):
            for size in element.iter(tag):
                _scale_value(size, f"{_W}val", ratio, minimum=2)
        for spacing in element.iter(f"{_W}spacing"):
            if spacing.getparent() is None or spacing.getparent().tag != f"{_W}pPr":
                continue
            _scale_value(spacing, f"{_W}before", ratio)
            _scale_value(spacing, f"{_W}after", ratio)
            if spacing.get(f"{_W}lineRule") in ("exact", "atLeast"):
                _scale_value(spacing, f"{_W}line", ratio, minimum=1)
        for height in element.iter(f"{_W}trHeight"):
            row = height.getparent().getparent() if height.getparent() is not None else None
            table = row.getparent() if row is not None else None
            # 固定行高的行里只有字时，字缩了行也跟着缩，不然缩出来的地方还空着占位；
            # 表格里有图片时整张表的固定行高都不缩：图片大小、浮动图片的位置都不跟着缩，
            # 行矮了会把图切掉，或者图和格子里的标签对不上
            if height.get(f"{_W}hRule") == "exact" and (table is None or _has_picture(table)):
                continue
            _scale_value(height, f"{_W}val", ratio)
    _move_floating_pictures(group, ratio)


def _top_margin(group: list) -> int:
    """这一页（分节）的上边距，1/20 磅。最后一页的分节写在正文末尾的 sectPr 里。找不到时按 0。"""
    margins = [margin for element in group for margin in element.iter(f"{_W}pgMar")]
    body = group[0].getparent() if group else None
    if not margins and body is not None:
        final = body.find(f"{_W}sectPr/{_W}pgMar")
        margins = [final] if final is not None else []
    try:
        return int(margins[0].get(f"{_W}top") or 0) if margins else 0
    except ValueError:
        return 0


def _move_floating_pictures(group: list, ratio: float) -> None:
    """浮动图片的竖直位置跟着这一页的字一起往上收。

    pdf2docx 把图摆在「离页顶多少」的固定位置，图又在文字下方（behindDoc）。字缩了、图不动，
    下面带底色的框（例题框）往上挪，正好盖住图：讲义图 28 的箭头、自环在译文里不见了。
    离页顶的位置按上边距以下的部分乘 ratio；离段落、行的位置直接乘 ratio。横向不动。"""
    top = _top_margin(group) * _EMU_PER_TWIP
    for element in group:
        for position in element.iter(f"{_WP}positionV"):
            offset = position.find(f"{_WP}posOffset")
            if offset is None or offset.text is None:
                continue
            try:
                value = int(offset.text)
            except ValueError:
                continue
            if position.get("relativeFrom") == "page":
                value = top + (value - top) * ratio if value > top else value
            else:
                value = value * ratio
            offset.text = str(round(value))
    _shrink_line_art(group, ratio)


def _shrink_line_art(group: list, ratio: float) -> None:
    """证明表左边的竖线（core.pdf_word_line_art 画的图）高度也乘 ratio：竖线一格对一行，行距缩了、
    竖线不缩，往下越拖越长（讲义第 33 页缩到 90% 后，第 10–15 行那条竖线伸到第 16 行、穿过「16.」）。
    别的图（插图）大小不动。"""
    from core.formats.pdf.pdf_word_line_art import LINE_ART_NAME

    for element in group:
        for anchor in element.iter(f"{_WP}anchor"):
            name = anchor.find(f"{_WP}docPr")
            if name is None or not (name.get("name") or "").startswith(f"{LINE_ART_NAME} "):
                continue
            for node in [anchor.find(f"{_WP}extent"), *anchor.iter(f"{_A}ext")]:
                if node is not None and node.get("cy"):
                    _scale_value(node, "cy", ratio, minimum=1)


def _has_picture(table) -> bool:
    return any(next(table.iter(tag), None) is not None
               for tag in (f"{_W}drawing", f"{_W}pict", f"{_W}object"))


def _default_size(doc) -> int:
    size = doc.styles.element.find(f"{_W}docDefaults/{_W}rPrDefault/{_W}rPr/{_W}sz")
    try:
        return int(size.get(f"{_W}val")) if size is not None else 22
    except (TypeError, ValueError):
        return 22


def fit_pages(docx_path: Path, pdf_path: Path, source_pages: int,
              export: Callable[[Path, Path], object]) -> FitResult:
    """pdf_path 是 docx_path 刚转出的 PDF。放不下的页逐轮缩小、重新转 PDF；改写两份文件。"""
    from docx import Document

    page_texts = pdf_page_texts(pdf_path)
    if len(page_texts) <= source_pages:
        return FitResult(pages=len(page_texts))
    doc = Document(str(docx_path))
    groups = page_groups(doc.element.body)
    if len(groups) != source_pages:
        logger.info(f"[PDF] 译文 Word 有 {len(groups)} 个分页节，原文 {source_pages} 页，不逐页缩字")
        return FitResult(pages=len(page_texts), located=False)
    anchors, tails = _anchors(groups), _tails(groups)
    default_size = _default_size(doc)
    scale = [1.0] * source_pages
    over: list[int] = []
    while True:
        used = pages_per_group(anchors, page_texts, tails)
        if used is None:
            logger.info("[PDF] 译文 PDF 里找不到某一页原文的位置，不逐页缩字")
            return FitResult(
                pages=len(page_texts),
                scaled={index + 1: round(value, 2) for index, value in enumerate(scale) if value < 1.0},
                located=False,
            )
        over = [index for index, count in enumerate(used) if count > 1]
        shrinkable = [index for index in over if scale[index] * SHRINK_STEP >= MIN_SCALE - 1e-9]
        if not over or not shrinkable:
            break
        for index in shrinkable:
            shrink_group(groups[index], SHRINK_STEP, default_size)
            scale[index] *= SHRINK_STEP
        doc.save(str(docx_path))
        export(docx_path, pdf_path)
        page_texts = pdf_page_texts(pdf_path)
        if len(page_texts) <= source_pages:
            over = []
            break
    return FitResult(
        pages=len(page_texts),
        scaled={index + 1: round(value, 2) for index, value in enumerate(scale) if value < 1.0},
        still_over=[index + 1 for index in over],
        starts=page_starts(anchors, page_texts, tails),
    )
