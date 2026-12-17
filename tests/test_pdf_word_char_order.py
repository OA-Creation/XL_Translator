"""PDF 转 Word 后，PDF 里整行倒着存的字按页面上的左右摆正（反馈 #38 标书第 83 页编号 3.4 成了 4.3）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

try:
    import pymupdf
except ImportError:  # pragma: no cover - PyMuPDF is in requirements-test.txt
    pymupdf = None

from core.formats.pdf import pdf_word_char_order
from core.formats.pdf.pdf_word_char_order import restore_char_order_from_pdf, reversed_lines

ROWS = [("3.4", True), ("3.5", True), ("4.3", False)]


def _make_pdf(path: Path) -> None:
    """编号格：3.4、3.5 倒着存（先存右边的字），4.3 正着存；后面跟一句正常的话。"""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 100.0
    for text, backwards in ROWS:
        x = 70.0
        placed = []
        for char in text:
            placed.append((char, x))
            x += pymupdf.get_text_length(char, "tiro", 11)
        for char, at in (reversed(placed) if backwards else placed):
            page.insert_text((at, y), char, fontname="tiro", fontsize=11)
        page.insert_text((120, y), f"Description of item {text} here", fontname="tiro", fontsize=11)
        y += 30
    doc.save(path)


def _make_docx(path: Path) -> None:
    """pdf2docx 照 PDF 存的先后读出来的样子。"""
    doc = Document()
    final = doc.element.body[-1]
    for text, backwards in ROWS:
        stored = text[::-1] if backwards else text
        final.addprevious(parse_xml(
            f'<w:p {nsdecls("w")}><w:r><w:t xml:space="preserve">{stored} </w:t></w:r>'
            f'<w:r><w:t>Description of item {text} here</w:t></w:r></w:p>'))
    doc.save(str(path))


@unittest.skipIf(pymupdf is None, "PyMuPDF not installed")
class CharOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pdf = Path(tmp.name) / "in.pdf"
        self.docx = Path(tmp.name) / "out.docx"
        _make_pdf(self.pdf)
        _make_docx(self.docx)

    def test_only_fully_backwards_lines_are_found(self) -> None:
        text, lines = reversed_lines(pymupdf.open(str(self.pdf))[0])
        self.assertEqual(["".join(text[i] for i in indices) for indices in lines], ["4.3", "5.3"])

    def test_backwards_numbers_are_put_in_page_order_and_the_real_4_3_stays(self) -> None:
        self.assertEqual(restore_char_order_from_pdf(self.docx, self.pdf), 2)
        texts = [p.text for p in Document(str(self.docx)).paragraphs if p.text]
        self.assertEqual(texts, ["3.4 Description of item 3.4 here", "3.5 Description of item 3.5 here",
                                 "4.3 Description of item 4.3 here"])

    def test_right_to_left_lines_are_left_alone(self) -> None:
        # 阿拉伯文本来就从右往左存（先存的在右边）
        chars = [("ب", (90, 0, 95, 10), 0, 0), ("ا", (80, 0, 85, 10), 0, 1), ("3", (70, 0, 75, 10), 0, 2)]
        with patch.object(pdf_word_char_order, "_page_chars", return_value=chars):
            self.assertEqual(reversed_lines(None)[1], [])


@unittest.skipIf(pymupdf is None, "PyMuPDF not installed")
class NumberCellTests(unittest.TestCase):
    """表格里一格只有编号：Word 里各格的先后和 PDF 存的不一样，整页对齐对不上，按整段的字一一对上。"""

    def test_cells_holding_only_the_number_are_put_in_page_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            pdf, docx = Path(temporary) / "in.pdf", Path(temporary) / "out.docx"
            _make_pdf(pdf)
            doc = Document()
            final = doc.element.body[-1]
            # 先是三句话，再是三个编号格（和 PDF 里存的先后不一样）
            for text, _backwards in ROWS:
                final.addprevious(parse_xml(f'<w:p {nsdecls("w")}><w:r><w:t>Description of item {text} here</w:t></w:r></w:p>'))
            for text, backwards in ROWS:
                stored = text[::-1] if backwards else text
                final.addprevious(parse_xml(f'<w:p {nsdecls("w")}><w:r><w:t>{stored}</w:t></w:r></w:p>'))
            doc.save(str(docx))
            self.assertEqual(restore_char_order_from_pdf(docx, pdf), 2)
            texts = [p.text for p in Document(str(docx)).paragraphs if p.text]
        self.assertEqual(texts[3:], ["3.4", "3.5", "4.3"])
