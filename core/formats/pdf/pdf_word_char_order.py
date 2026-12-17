"""PDF 转 Word 后，把在 PDF 里倒着存的一行字按页面上的左右位置摆正（反馈 #38 标书第 83 页）。

从阿拉伯语这类从右往左写的 Word 导出的 PDF，格里的编号「3.4」在文件里是倒着存的：先存「4」（在右），
再存「.」，最后存「3」（在左），页面上看着是 3.4。pdf2docx 照存的先后读，Word 里成了「4.3」，翻译后
编号错了（3.4、3.5、3.6 成了 4.3、5.3、6.3）。

做法：在原 PDF 里找每个字都比前一个字更靠左的一行（整行完全倒着存），这一行里没有从右往左写的字
（阿拉伯文、希伯来文本来就是这样存的，不动）。把这一页 PDF 的字和 Word 的字整页逐个对齐
（core.pdf_word_rules 同样的办法），这一行的字对到 Word 里同一段里连着的几个字，就把这几个字
倒过来。表格里一格只有编号、前后连不成一片对不上时，找整段正好是这几个字的段：这一页 PDF 里存成这几个
字的行和 Word 里这样的段一样多，就按从上到下的先后一一对上。对不上的不动。只有一部分倒着的（比如一个字画了两遍做粗体）不算。

找不到对应的字、PDF 打不开、没有 PyMuPDF 时什么都不改。
"""
from __future__ import annotations

import unicodedata
from pathlib import Path

from loguru import logger

from core.formats.pdf.pdf_word_fit import page_groups
from core.formats.pdf.pdf_word_rules import _alignment, _page_chars, _positions

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _right_to_left(char: str) -> bool:
    return unicodedata.bidirectional(char) in ("R", "AL")


def _lines(page) -> tuple[str, list[tuple[list[int], bool, tuple[float, float]]]]:
    """这一页的字（不含空白，按 PDF 里的先后连成一串）和每一行：(第几个字, 是不是整行倒着存, 左上角)。"""
    chars = _page_chars(page)
    grouped: dict[int, list] = {}
    for char in chars:
        grouped.setdefault(char[2], []).append(char)
    lines = []
    for members in grouped.values():
        backwards = (len(members) >= 2 and not any(_right_to_left(char[0]) for char in members)
                     and all(later[1][0] < earlier[1][0] for earlier, later in zip(members, members[1:])))
        corner = (min(char[1][1] for char in members), min(char[1][0] for char in members))
        lines.append(([char[3] for char in members], backwards, corner))
    return "".join(char[0] for char in chars), lines


def reversed_lines(page) -> tuple[str, list[list[int]]]:
    """这一页的字和整行倒着存的那几行：[[第几个字, …]]。"""
    page_text, lines = _lines(page)
    return page_text, [indices for indices, backwards, _corner in lines if backwards]


def _reverse(where: list, positions: list[int]) -> None:
    """Word 里这几个字（照 PDF 存的先后排着）倒过来，就是页面上从左到右的样子。"""
    letters = [where[position][0].text[where[position][1]] for position in positions]
    for position, letter in zip(positions, reversed(letters)):
        node, offset = where[position]
        node.text = node.text[:offset] + letter + node.text[offset + 1:]


def _fix_page(group: list, page_text: str, lines) -> int:
    paragraphs = [p for element in group
                  for p in ([element] if element.tag == f"{_W}p" else element.iter(f"{_W}p"))]
    texts = [_positions(p) for p in paragraphs]
    where_all = [item for _text, where in texts for item in where]
    paragraph_of = [number for number, (text, _where) in enumerate(texts) for _char in text]
    mapping = _alignment(page_text, "".join(text for text, _where in texts))
    fixed = 0
    left: dict[str, list] = {}
    touched: set[int] = set()
    for indices, backwards, _corner in lines:
        if not backwards:
            continue
        targets = sorted(mapping[index] for index in indices if index in mapping)
        if (len(targets) == len(indices) and targets[-1] - targets[0] + 1 == len(targets)
                and len({paragraph_of[t] for t in targets}) == 1):
            _reverse(where_all, targets)
            touched.add(paragraph_of[targets[0]])
            fixed += 1
        else:
            left.setdefault("".join(page_text[index] for index in indices), [])
    # 对不上的（表格里一格只有编号，前后的字在 Word 里排的先后和 PDF 存的不一样，连不成一片）：
    # 找整段正好是这几个字的段。这一页 PDF 里存成这几个字的行（倒着的、正着的）和 Word 里这样的段一样多时，
    # 按从上到下的先后一一对上，只改倒着存的那几行对上的段
    for stored in left:
        same = sorted((corner, backwards) for indices, backwards, corner in lines
                      if "".join(page_text[index] for index in indices) == stored)
        found = [number for number, (text, _where) in enumerate(texts) if text == stored and number not in touched]
        if len(found) != len(same):
            continue
        for number, (_corner, backwards) in zip(found, same):
            if backwards:
                _reverse(texts[number][1], list(range(len(stored))))
                fixed += 1
    return fixed


def restore_char_order_from_pdf(docx_path: Path, pdf_path: Path) -> int:
    """PDF 里整行倒着存的字，在转出的 Word 里按页面上的左右摆正，返回摆正了几行。"""
    try:
        from core.formats.pdf.pdf_component import require_fitz

        fitz = require_fitz()
    except Exception:  # noqa: BLE001 - no PyMuPDF: leave the text as converted
        return 0
    from docx import Document

    doc = Document(str(docx_path))
    groups = page_groups(doc.element.body)
    fixed = 0
    try:
        pdf = fitz.open(pdf_path)
    except Exception as exc:  # noqa: BLE001 - unreadable PDF: nothing to compare with
        logger.info(f"[PDF] 打不开原 PDF 对照字的先后：{exc!r}")
        return 0
    with pdf:
        if len(groups) != len(pdf):
            return 0
        for page_index, group in enumerate(groups):
            page_text, lines = _lines(pdf[page_index])
            if any(backwards for _indices, backwards, _corner in lines):
                fixed += _fix_page(group, page_text, lines)
    if fixed:
        doc.save(str(docx_path))
        logger.info(f"[PDF] 按原文页面上的左右位置摆正了 {fixed} 行倒着存的字")
    return fixed
