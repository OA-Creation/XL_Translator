"""PDF 转 Word：整行都是公式的那几行换成原文的图（反馈 #28 讲义第 87、88、91 页）；TeX 符号字体改回正体（第 80 页）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

try:
    import pymupdf
except ImportError:  # pragma: no cover - PyMuPDF is in requirements-test.txt
    pymupdf = None

from core.math_words import is_word
from core.formats.pdf.pdf_word_formulas import formula_blocks, picture_formulas
from core.formats.pdf.pdf_word_symbols import upright_tex_symbols

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _make_pdf(path: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "Now we square both sides and obtain", fontname="helv", fontsize=11)
    # 单独一行的公式 x² = y + 1：上标小一号、抬高
    page.insert_text((250, 130), "x", fontname="tiit", fontsize=11)
    page.insert_text((256, 125), "2", fontname="helv", fontsize=8)
    page.insert_text((262, 130), "= y + 1", fontname="helv", fontsize=11)
    page.insert_text((72, 160), "which proves the claim for every n.", fontname="helv", fontsize=11)
    # 分数：分子、分数线、分母各一行
    page.insert_text((250, 190), "1", fontname="helv", fontsize=11)
    page.draw_line((244, 194), (266, 194), width=0.4)
    page.insert_text((245, 206), "n + 1", fontname="helv", fontsize=11)
    page.insert_text((290, 800), "12", fontname="helv", fontsize=10)  # 页码：只有数字，不是公式
    doc.save(path)


def _paragraph(text: str) -> str:
    return f'<w:p {nsdecls("w")}><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def _make_docx(path: Path, texts: list[str]) -> None:
    doc = Document()
    final = doc.element.body[-1]
    for text in texts:
        final.addprevious(parse_xml(_paragraph(text)))
    doc.save(str(path))


def _drawings(paragraph) -> int:
    return len(list(paragraph.iter(f"{_W}drawing")))


class WordsTests(unittest.TestCase):
    def test_what_counts_as_a_word(self) -> None:
        self.assertTrue(is_word("Now we"))
        self.assertTrue(is_word("则"))
        self.assertTrue(is_word("mn"))  # 两个字母连写：分不清乘积和词，按词算（照旧翻译）
        self.assertFalse(is_word("log"))
        self.assertFalse(is_word("(ii)"))
        self.assertFalse(is_word("x = y + 1"))


@unittest.skipIf(pymupdf is None, "PyMuPDF not installed")
class PictureFormulasTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pdf = self.root / "in.pdf"
        _make_pdf(self.pdf)

    def test_blocks_are_the_formula_lines_only(self) -> None:
        blocks, _others = formula_blocks(pymupdf.open(str(self.pdf))[0])
        found = sorted("".join(sorted(block.chars.elements())) for block in blocks)
        self.assertEqual(found, sorted(["12xy", "11n"]))

    def test_formula_paragraphs_become_pictures_and_prose_stays(self) -> None:
        docx = self.root / "out.docx"
        _make_docx(docx, ["Now we square both sides and obtain", "x2= y + 1",
                          "which proves the claim for every n.", "1", "n + 1", "12"])
        self.assertEqual(picture_formulas(docx, self.pdf), 2)
        paragraphs = Document(str(docx)).paragraphs
        self.assertEqual([p.text for p in paragraphs],
                         ["Now we square both sides and obtain", "", "which proves the claim for every n.", "", "12"])
        self.assertEqual([_drawings(p._p) for p in paragraphs], [0, 1, 0, 1, 0])
        # 图按原文的位置靠左摆，固定行距去掉（不然图被裁掉）
        p_pr = paragraphs[1]._p.find(qn("w:pPr"))
        self.assertEqual(p_pr.find(qn("w:jc")).get(qn("w:val")), "left")
        self.assertGreater(int(p_pr.find(qn("w:ind")).get(qn("w:left"))), 0)

    def test_picture_stops_short_of_the_next_formula_line(self) -> None:
        pdf = self.root / "rows.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((100, 100), "(iii) a + b = c", fontname="helv", fontsize=11)
        page.insert_text((100, 128), "(iv) a - b = d", fontname="helv", fontsize=11)
        doc.save(pdf)
        docx = self.root / "rows.docx"
        _make_docx(docx, ["(iii) a + b = c", "(iv) a - b = d"])
        self.assertEqual(picture_formulas(docx, pdf), 2)
        heights = [int(extent.get("cy")) / 12700 for extent in Document(str(docx)).element.body.iter(
            "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}extent")]
        self.assertTrue(all(height < 20 for height in heights), heights)  # 一行字高，不带下一行

    def test_formula_glued_to_prose_is_left_alone(self) -> None:
        docx = self.root / "out.docx"
        _make_docx(docx, ["Now we square both sides and obtain x2= y + 1",
                          "which proves the claim for every n.", "1", "n + 1 12"])
        self.assertEqual(picture_formulas(docx, self.pdf), 0)

    def test_formula_rows_of_a_table_become_one_picture(self) -> None:
        docx = self.root / "out.docx"
        _make_docx(docx, ["Now we square both sides and obtain", "x2= y + 1", "which proves the claim for every n."])
        doc = Document(str(docx))
        table = doc.add_table(rows=3, cols=2)
        table.cell(0, 0).text = "Exercise: prove it"
        table.cell(1, 0).text = "1"
        table.cell(2, 1).text = "n + 1"
        doc.save(str(docx))
        self.assertEqual(picture_formulas(docx, self.pdf), 2)
        rows = Document(str(docx)).tables[0]._tbl.findall(qn("w:tr"))
        self.assertEqual(len(rows), 2)
        self.assertEqual("".join(t.text for t in rows[0].iter(qn("w:t"))), "Exercise: prove it")
        cells = rows[1].findall(qn("w:tc"))
        self.assertEqual(len(cells), 1)
        self.assertEqual(cells[0].find(f"{_W}tcPr/{_W}gridSpan").get(qn("w:val")), "2")
        self.assertEqual(_drawings(cells[0]), 1)


class UprightSymbolsTests(unittest.TestCase):
    def test_tex_symbol_font_loses_italic_math_italic_keeps_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.docx"
            doc = Document()
            paragraph = doc.add_paragraph()
            for text, font in (("|", "CMSY10"), ("A", "CMMI10"), ("⌈", "ABCDEF+CMSY10")):
                run = paragraph.add_run(text)
                run.italic = True
                run.font.name = font
            doc.save(str(path))
            self.assertEqual(upright_tex_symbols(path), 2)
            runs = Document(str(path)).paragraphs[0].runs
        self.assertEqual([run.italic for run in runs], [False, True, False])


if __name__ == "__main__":
    unittest.main()
