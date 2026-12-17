"""PDF 转 Word 后，公式里画出来的上划线、分数线补回来（反馈 #28 数学讲义：A ∪ B 的补集成了 A ∪ B）。

一条线整条盖住它下面的整段字：做成一个带横线的 Word 公式，不是每个字各加一截。
"""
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

from core.formats.pdf.pdf_word_rules import OVERLINE, UNDERLINE, pdf_rules, restore_rules_from_pdf


def _text_box(page, text: str):
    hits = page.search_for(text)
    assert hits, text
    return hits[0]


def _make_pdf(path: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    # 「we have AB = BA」里第一个 AB 上面有上划线
    page.insert_text((70, 100), "we have AB = BA here", fontname="helv", fontsize=11)
    line_top = page.get_text("dict")["blocks"][0]["lines"][0]["bbox"][1]
    ab = _text_box(page, "AB")
    page.draw_line((ab.x0, line_top - 0.3), (ab.x1, line_top - 0.3), width=0.4)
    # 分数 1 / (1 - r)：分子一行、分数线、分母一行
    page.insert_text((200, 160), "1", fontname="helv", fontsize=11)
    page.insert_text((190, 178), "1 - r", fontname="helv", fontsize=11)
    den = _text_box(page, "1 - r")
    num = _text_box(page, "1")
    bar_y = (num.y1 + den.y0) / 2
    page.draw_line((den.x0, bar_y), (den.x1, bar_y), width=0.4)
    # 框线：比字宽得多，不算
    page.insert_text((70, 260), "Boxed text", fontname="helv", fontsize=11)
    boxed = _text_box(page, "Boxed text")
    page.draw_line((60, boxed.y0 - 0.3), (530, boxed.y0 - 0.3), width=0.4)
    doc.save(path)


def _make_docx(path: Path) -> None:
    doc = Document()
    final = doc.element.body[-1]
    for text in ("we have AB = BA here", "1", "1 - r", "Boxed text"):
        final.addprevious(parse_xml(f'<w:p {nsdecls("w")}><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'))
    doc.save(str(path))


def _bars(paragraph) -> list[tuple[str, str]]:
    m = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
    return [(bar.find(f"{m}barPr/{m}pos").get(f"{m}val"), "".join(t.text or "" for t in bar.iter(f"{m}t")))
            for bar in paragraph.iter(f"{m}bar")]


@unittest.skipIf(pymupdf is None, "PyMuPDF not installed")
class RestoreRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pdf = Path(tmp.name) / "in.pdf"
        self.docx = Path(tmp.name) / "out.docx"
        _make_pdf(self.pdf)
        _make_docx(self.docx)

    def test_overline_and_fraction_bar_are_found_but_not_box_borders(self) -> None:
        text, rules = pdf_rules(pymupdf.open(str(self.pdf))[0])
        self.assertEqual(sorted(("".join(text[i] for i in indices), mark) for indices, mark, _fraction in rules),
                         sorted([("AB", OVERLINE), ("1-r", OVERLINE)]))

    def test_covered_text_becomes_one_barred_formula(self) -> None:
        self.assertEqual(restore_rules_from_pdf(self.docx, self.pdf), 2)
        paragraphs = Document(str(self.docx)).paragraphs
        self.assertEqual([p.text for p in paragraphs], ["we have  = BA here", "1", "", "Boxed text"])
        self.assertEqual(_bars(paragraphs[0]._p), [("top", "AB")], "一条横线盖住 AB 整段")
        self.assertEqual(_bars(paragraphs[2]._p), [("top", "1 - r")], "分母上面一条线")
        self.assertEqual(_bars(paragraphs[1]._p) + _bars(paragraphs[3]._p), [], "分子、框线里的字不动")

    def test_superscript_inside_the_bar_becomes_a_formula_superscript(self) -> None:
        doc = Document()
        doc.element.body[-1].addprevious(parse_xml(
            f'<w:p {nsdecls("w")}><w:r><w:t xml:space="preserve">1 - r</w:t></w:r>'
            '<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>n+1</w:t></w:r></w:p>'
        ))
        paragraph = doc.paragraphs[0]._p
        from core.formats.pdf.pdf_word_rules import _apply, _positions

        _text, where = _positions(paragraph)
        self.assertTrue(_apply(paragraph, where, 0, 6, UNDERLINE))
        m = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
        bar = paragraph.find(f"{m}oMath/{m}bar")
        self.assertEqual(bar.find(f"{m}barPr/{m}pos").get(f"{m}val"), "bot")
        body = bar.find(f"{m}e")
        self.assertEqual([child.tag.split("}")[1] for child in body], ["r", "sSup"])
        self.assertEqual(body.find(f"{m}r/{m}t").text, "1 - ")
        self.assertEqual(body.find(f"{m}sSup/{m}e/{m}r/{m}t").text, "r")
        self.assertEqual(body.find(f"{m}sSup/{m}sup/{m}r/{m}t").text, "n+1")
        self.assertIsNone(body.find(f".//{qn('w:vertAlign')}"), "公式里的上标不再带 w:vertAlign")

    def test_wider_numerator_gets_the_line_under_it(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((190, 160), "1 - r + s", fontname="helv", fontsize=11)
        page.insert_text((205, 178), "2", fontname="helv", fontsize=11)
        num, den = _text_box(page, "1 - r + s"), _text_box(page, "2")
        bar_y = (num.y1 + den.y0) / 2
        page.draw_line((num.x0, bar_y), (num.x1, bar_y), width=0.4)
        text, rules = pdf_rules(page)
        self.assertEqual([("".join(text[i] for i in indices), mark) for indices, mark, _f in rules],
                         [("1-r+s", UNDERLINE)])
        self.assertEqual([("".join(text[i] for i in f[0]), "".join(text[i] for i in f[1])) for _i, _m, f in rules],
                         [("1-r+s", "2")])

    def test_fraction_in_one_paragraph_becomes_a_word_fraction(self) -> None:
        # pdf2docx 常把分子、分母放进同一段，靠换行或自动折行排成上下两行，行距只有半行时叠成一团
        doc = Document()
        doc.element.body[-1].addprevious(parse_xml(
            f'<w:p {nsdecls("w")}><w:pPr><w:spacing w:before="338" w:line="150" w:lineRule="exact"/></w:pPr>'
            '<w:r><w:t xml:space="preserve">we have 1</w:t></w:r><w:r><w:tab/></w:r>'
            '<w:r><w:t xml:space="preserve">1 - r here</w:t></w:r></w:p>'
        ))
        doc.save(str(self.docx))
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.insert_text((70, 169), "we have", fontname="helv", fontsize=11)
        page.insert_text((130, 160), "1", fontname="helv", fontsize=11)
        page.insert_text((120, 178), "1 - r", fontname="helv", fontsize=11)
        page.insert_text((160, 169), "here", fontname="helv", fontsize=11)
        num, den = _text_box(page, "1"), _text_box(page, "1 - r")
        bar_y = (num.y1 + den.y0) / 2
        page.draw_line((den.x0, bar_y), (den.x1, bar_y), width=0.4)
        pdf.save(str(self.pdf))
        self.assertEqual(restore_rules_from_pdf(self.docx, self.pdf), 1)
        paragraph = Document(str(self.docx)).paragraphs[0]._p
        m = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
        fraction = paragraph.find(f"{m}oMath/{m}f")
        self.assertIsNotNone(fraction)
        self.assertEqual("".join(t.text for t in fraction.find(f"{m}num").iter(f"{m}t")), "1")
        self.assertEqual("".join(t.text for t in fraction.find(f"{m}den").iter(f"{m}t")), "1 - r")
        self.assertIsNone(paragraph.find(f".//{qn('w:tab')}"), "分子分母中间的制表符去掉")
        spacing = paragraph.find(f"{qn('w:pPr')}/{qn('w:spacing')}")
        # 合成一行：行高按 Word 排出来的分数定（至少原来一行），段前距减掉原文分数比两行高出的一半
        self.assertEqual((spacing.get(qn("w:line")), spacing.get(qn("w:lineRule"))), ("150", "atLeast"))
        self.assertLess(int(spacing.get(qn("w:before"))), 338)
        self.assertIsNone(paragraph.find(f"{m}oMathPara"), "有成词的字（we have、here）：分数留在行内")

    def _fraction_paragraph(self, lead: str):
        doc = Document()
        doc.element.body[-1].addprevious(parse_xml(
            f'<w:p {nsdecls("w")}><w:pPr><w:tabs><w:tab w:val="left" w:pos="240"/></w:tabs>'
            '<w:spacing w:before="42" w:line="298" w:lineRule="exact"/><w:ind w:left="54"/></w:pPr>'
            f'{lead}<w:r><w:t xml:space="preserve">1 </w:t></w:r><w:r><w:br/></w:r>'
            '<w:r><w:t xml:space="preserve">1 - r</w:t></w:r><w:r><w:t>,</w:t></w:r></w:p>'
        ))
        paragraph = doc.paragraphs[0]._p
        from core.formats.pdf.pdf_word_rules import _apply_fraction, _positions

        text, where = _positions(paragraph)
        start = text.index("11-r")
        self.assertTrue(_apply_fraction(paragraph, where, start, 1, 3, 520))
        return paragraph

    def test_fraction_alone_in_its_paragraph_becomes_a_display_equation(self) -> None:
        # math 第 2 页「1/(1 − r),」：整段只有这个分数，做成独立公式，分数不被 Word 缩小
        paragraph = self._fraction_paragraph('<w:r><w:tab/></w:r>')
        m = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
        math = paragraph.find(f"{m}oMathPara/{m}oMath")
        self.assertIsNotNone(math)
        self.assertEqual([child.tag.split("}")[1] for child in math], ["f", "r"])
        self.assertEqual(paragraph.find(f"{m}oMathPara/{m}oMathParaPr/{m}jc").get(f"{m}val"), "left")
        self.assertEqual([child.tag.split("}")[1] for child in paragraph], ["pPr", "oMathPara"])
        self.assertEqual(paragraph.find(f"{qn('w:pPr')}/{qn('w:ind')}").get(qn("w:left")), "294", "段首制表符换成缩进")

    def test_fraction_after_an_equals_sign_stays_inline(self) -> None:
        # 「rᵏ = (1 − rⁿ⁺¹)/(1 − r)」做成独立公式会在等号处折行、分母被格子切掉：留在行内
        paragraph = self._fraction_paragraph(
            '<w:r><w:t>r</w:t></w:r><w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>k</w:t></w:r>'
            '<w:r><w:t xml:space="preserve"> = </w:t></w:r>')
        m = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
        self.assertIsNone(paragraph.find(f"{m}oMathPara"))
        self.assertIsNotNone(paragraph.find(f"{m}oMath/{m}f"))

    def test_flat_piece_of_a_drawn_circle_is_not_an_overline(self) -> None:
        # 讲义第 48 页维恩图：圆是好多段连成的一笔，顶上平的一小段正好压在标签 B 上
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.insert_text((100, 200), "B", fontname="helv", fontsize=11)
        line_top = page.get_text("dict")["blocks"][0]["lines"][0]["bbox"][1]
        b = _text_box(page, "B")
        shape = page.new_shape()
        shape.draw_polyline([(b.x0 - 20, line_top + 20), (b.x0, line_top - 0.3), (b.x1, line_top - 0.3),
                             (b.x1 + 20, line_top + 20)])
        shape.finish(width=0.4, closePath=False)
        shape.commit()
        _text, rules = pdf_rules(page)
        self.assertEqual(rules, [])

    def test_bar_goes_on_the_same_letter_not_on_another_one_with_the_same_neighbours(self) -> None:
        # 讲义第 48 页：「A 和 B 的交集」里的 A 本来没有横线，横线在后面「Ā, the complement of A」那个 A 上
        sentence = "the region of A and B. Shaded: of A, the complement of A."
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.insert_text((40, 100), sentence, fontname="helv", fontsize=11)
        line_top = page.get_text("dict")["blocks"][0]["lines"][0]["bbox"][1]
        a = next(box for box in page.search_for("A") if box.x0 > _text_box(page, "Shaded").x1)
        page.draw_line((a.x0, line_top - 0.3), (a.x1, line_top - 0.3), width=0.4)
        pdf.save(str(self.pdf))
        doc = Document()
        doc.element.body[-1].addprevious(parse_xml(
            f'<w:p {nsdecls("w")}><w:r><w:t xml:space="preserve">{sentence}</w:t></w:r></w:p>'))
        doc.save(str(self.docx))
        self.assertEqual(restore_rules_from_pdf(self.docx, self.pdf), 1)
        paragraph = Document(str(self.docx)).paragraphs[0]
        self.assertEqual(paragraph.text, "the region of A and B. Shaded: of , the complement of A.")


@unittest.skipIf(pymupdf is None, "PyMuPDF not installed")
class TableBorderTests(unittest.TestCase):
    """反馈 #38 标书第 83 页：表格每格的上框线是单独一笔的细长方块，格里第一行两端对齐、紧贴上框线，
    宽度、位置都像上划线（上一格最后一行还像分子），第一行被做成公式、没有翻译。框线两头接着竖框线和
    旁边一格的框线，TeX 的上划线、分数线不接别的线。"""

    def test_cell_top_border_is_not_an_overline_or_fraction_bar(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        left, mid, right, top = 60.0, 110.0, 420.0, 100.0
        text = "One energy analyzer with hand reset facility (class 0.5) with the"
        size = 11 * (right - mid - 1.0) / pymupdf.get_text_length(text, "tiro", 11)
        ascender = pymupdf.Font("tiro").ascender
        page.insert_text((mid + 0.5, top - 4 * size), "last line of the cell above", fontname="tiro", fontsize=size)
        page.insert_text((mid + 0.5, top + 0.3 + size * ascender), text, fontname="tiro", fontsize=size)
        bottom = top + 3 * size
        for x0, x1 in ((left, mid), (mid, right)):
            page.draw_rect(pymupdf.Rect(x0, top - 0.25, x1, top + 0.25), color=None, fill=(0, 0, 0))
        for x in (left, mid, right):
            page.draw_rect(pymupdf.Rect(x - 0.25, top - 6 * size, x + 0.25, bottom), color=None, fill=(0, 0, 0))
        _text, rules = pdf_rules(page)
        self.assertEqual(rules, [])

    def test_lone_overline_of_the_same_width_still_counts(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((110.5, 120), "AB", fontname="helv", fontsize=11)
        box = _text_box(page, "AB")
        line_top = page.get_text("dict")["blocks"][0]["lines"][0]["bbox"][1]
        page.draw_rect(pymupdf.Rect(box.x0, line_top - 0.55, box.x1, line_top - 0.05), color=None, fill=(0, 0, 0))
        text, rules = pdf_rules(page)
        self.assertEqual([("".join(text[i] for i in indices), mark) for indices, mark, _f in rules], [("AB", OVERLINE)])
