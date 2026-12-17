"""PDF 转 Word 译成中日韩文时，紧挨着表格的那一段和表格之间照原文留出空当（反馈 #28 讲义第 59 页）。

原 PDF 上，正文最后一行和下面的表格、注记框之间空着 6～7 磅（讲义第 59 页「…in various different
ways.」到表格上边框、定义 6.6 最后一行到注记标题条）。pdf2docx 转出来，表格直接接在段落后面，这段空当
没了：英文字在固定行距里还有一点富余，看着只是挨得近；中文字比英文字高，伸到行外，表的上边框、标题条
就压在字上。

试过的两种都不对：按「中文字约 1.3 个字号高」估差多少补在段后，第 59 页那段行距 13.6 磅，只补了
0.7 磅，照样压字；行距改成最小值让 Word 自己撑高，中文字体自带的行高大，一行撑到 20 磅，下面的字整体
下移，和摆在固定位置的图错开（第 66 页图 28 的 x、y 标签压到箭头上）。

做法：不估字高，照原文。译文是中日韩文时，紧挨着表格（中间只隔空段）的段落，到原 PDF 上找它最后
一行和下面紧挨着的线、色块（表格边框、标题条）之间空多少，减去中间空段已经占着的高度，写成段后距。
行距不动，别处不受影响。下面摆在页面固定位置的图，译完转回 PDF 后由 core.pdf_word_follow 量着挪。
找不到对应的那一行、或者下面没有紧挨着的线和色块时不动。
"""
from __future__ import annotations

import re
from pathlib import Path

from loguru import logger

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_SPACE = re.compile(r"\s+")

#: 最后一行下面多远以内的线、色块算「紧挨着」（字号的倍数）。
_NEAR = 2.0
#: 没写字号时按 11 号算（磅）。
_DEFAULT_SIZE = 11.0
#: 段落最后一行在原文里至少要有这么多个字才去对（太短的行到处都有，对不准）。
_MIN_KEY = 6


def _text(element) -> str:
    return "".join(node.text or "" for node in element.iter(f"{_W}t"))


def _key(element) -> str:
    return _SPACE.sub("", _text(element))


def _spacer(element) -> bool:
    return (element.tag == f"{_W}p" and not _text(element).strip()
            and next(element.iter(f"{_W}drawing", f"{_W}pict", f"{_W}sectPr"), None) is None)


def _size(paragraph) -> float:
    """段落里最大的字号，磅。"""
    sizes = []
    for node in paragraph.iter(f"{_W}sz"):
        try:
            sizes.append(float(node.get(f"{_W}val") or 0) / 2)
        except ValueError:
            continue
    return max([size for size in sizes if size > 0] or [_DEFAULT_SIZE])


def _height(paragraph) -> float:
    """空段占的高度（1/20 磅）：段前 + 行距（固定或最小值时）+ 段后。"""
    spacing = paragraph.find(f"{_W}pPr/{_W}spacing")
    if spacing is None:
        return 0.0
    total = 0.0
    names = ["before", "after"] + (["line"] if spacing.get(f"{_W}lineRule") in ("exact", "atLeast") else [])
    for name in names:
        try:
            total += float(spacing.get(f"{_W}{name}") or 0)
        except ValueError:
            continue
    return total


def _above_tables(group: list):
    """这一页里紧挨着表格（中间只隔空段）的段落：正文里的，和表格格子里的。给出 (段落, 中间的空段)。"""
    containers = [None]
    for element in group:
        if element.tag == f"{_W}tbl":
            containers.extend(element.iter(f"{_W}tc"))
    for container in containers:
        children = list(group) if container is None else list(container)
        for index, element in enumerate(children):
            if element.tag != f"{_W}p" or _spacer(element):
                continue
            after = index + 1
            while after < len(children) and _spacer(children[after]):
                after += 1
            if after < len(children) and children[after].tag == f"{_W}tbl":
                yield element, children[index + 1:after]


def pdf_gap_below(paragraph, lines: list, rules: list) -> float | None:
    """段落最后一行在原 PDF 上的下沿，到它下面紧挨着的线、色块上沿的距离（磅）。
    lines：这一页每一行 (去掉空白的文字, (x0, y0, x1, y1))；rules：这一页的线、色块 (x0, y0, x1, y1)。
    对不上、或者不止一处对得上时返回 None（不猜）。"""
    key = _key(paragraph)
    matches = [(text, box) for text, box in lines if len(text) >= _MIN_KEY and key.endswith(text)]
    if not matches:
        return None
    # 对得上的最长那一行才是最后一行（短的「that f(a) = b.」别处也有）；最长的不止一处时不猜
    longest = max(len(text) for text, _box in matches)
    found = {box for text, box in matches if len(text) == longest}
    if len(found) != 1:
        return None
    x0, _y0, x1, bottom = next(iter(found))
    reach = _NEAR * _size(paragraph)
    # 线、色块得在下面那一行字之前：隔着一行字的不是表格的上边框。讲义第 87 页证明末尾的「∎」小方框
    # 在下一行（pdf2docx 把那两行和方框转成一张没有边框的表）右边，以前当成表格上沿，段后加了 17 磅，
    # 译文里公式那句前面空出一行
    below = [top for _text, (left, top, right, _bottom) in lines
             if top >= bottom - 0.5 and left < x1 and right > x0]
    limit = min([bottom + reach, *below])
    tops = [top for left, top, right, _bottom in rules
            if bottom - 0.5 <= top <= limit and left < x1 and right > x0]
    return min(tops) - bottom if tops else None


def _page_rules(page) -> list:
    rules = []
    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        if rect is not None:
            rules.append((rect.x0, rect.y0, rect.x1, rect.y1))
    return rules


def make_room_above_tables(docx_path: Path, pdf_path: Path) -> int:
    """紧挨着表格的段落，段后距照原 PDF 上最后一行到表格的空当；返回改了几段。"""
    try:
        from core.formats.pdf.pdf_component import require_fitz

        fitz = require_fitz()
    except Exception:  # noqa: BLE001 - no PyMuPDF: leave the spacing as converted
        return 0
    from docx import Document

    from core.formats.pdf.pdf_word_fit import page_groups
    from core.formats.pdf.pdf_word_full_lines import visual_lines

    doc = Document(str(docx_path))
    groups = page_groups(doc.element.body)
    changed = 0
    with fitz.open(pdf_path) as pdf:
        if len(groups) != len(pdf):
            return 0
        for group, page in zip(groups, pdf):
            lines = [line for block in visual_lines(page) for line in block]
            rules = _page_rules(page)
            for paragraph, spacers in _above_tables(group):
                gap = pdf_gap_below(paragraph, lines, rules)
                if gap is None:
                    continue
                # 中间的空段已经占着的高度不再重复留
                gap -= sum(_height(spacer) for spacer in spacers) / 20
                if gap <= 0:
                    continue
                p_pr = paragraph.find(f"{_W}pPr")
                if p_pr is None:
                    p_pr = paragraph.makeelement(f"{_W}pPr", {})
                    paragraph.insert(0, p_pr)
                spacing = p_pr.find(f"{_W}spacing")
                if spacing is None:
                    spacing = p_pr.makeelement(f"{_W}spacing", {})
                    p_pr.append(spacing)
                try:
                    current = float(spacing.get(f"{_W}after") or 0)
                except ValueError:
                    current = 0.0
                wanted = round(gap * 20)
                if wanted > current:
                    spacing.set(f"{_W}after", str(wanted))
                    changed += 1
    if changed:
        doc.save(str(docx_path))
        logger.info(f"[PDF] {changed} 段紧挨着表格的段落，照原文留出到表格的空当，中文字不压表格边框")
    return changed
