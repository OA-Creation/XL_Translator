"""PDF 翻译方式（Beta 分支）：设置、文件分类、每页走哪条路线。"""
from __future__ import annotations

import tempfile
import unittest

import pytest
from pathlib import Path


from core.formats.pdf.pdf_routes import (
    KIND_BLANK,
    KIND_DRAWING,
    KIND_MIXED,
    KIND_SCAN,
    KIND_TEXT,
    classify_document,
    exceeds_word_page,
    page_route,
)
from core.formats.pdf.pdf_word_route import normalize_fonts_xml
from settings import AppSettings, PdfSettings

# PyMuPDF 属于「PDF 处理组件」，不随安装包分发；没装它的环境跳过这些测试。
fitz = pytest.importorskip("fitz")

A4 = (595.276, 841.89)
A3 = (841.89, 1190.551)
A1 = (1683.78, 2383.94)
SENTENCE = "The applicant must present a valid passport and proof of travel insurance before departure."


def _route(pdf: PdfSettings, *, a3=False, big=False, kind=KIND_TEXT) -> str:
    return page_route(pdf, oversized_a3=a3, oversized=big, page_kind=kind)


class SettingsTests(unittest.TestCase):
    """只剩两种方式（2026-11-28）：按页自动选择（新建设置的默认）和整页图像翻译，没有子选项。"""

    def test_new_settings_default_to_smart_mix(self) -> None:
        pdf = PdfSettings()
        self.assertEqual(pdf.translation_route, "auto")
        self.assertTrue(pdf.skip_oversized_pages)
        for gone in ("auto_scan_route", "auto_text_route", "auto_drawing_route", "auto_fallback"):
            self.assertNotIn(gone, PdfSettings.model_fields)

    def test_old_settings_file_still_loads(self) -> None:
        # 分支早期版本存过的旧字段要被忽略
        pdf = PdfSettings.model_validate({"skip_oversized_pages": False, "oversized_page_mode": "inplace",
                                          "auto_text_route": "inplace", "auto_fallback": "skip"})
        self.assertEqual(pdf.translation_route, "auto")
        self.assertFalse(pdf.skip_oversized_pages)

    def test_saved_through_the_settings_api(self) -> None:
        from api.routes.settings import _deep_merge

        base = AppSettings().model_dump(mode="json")
        for route in ("image", "auto"):
            merged = _deep_merge(base, {"pdf": {"translation_route": route}})
            self.assertEqual(AppSettings.model_validate(merged).pdf.translation_route, route)


class PageRouteTests(unittest.TestCase):
    def test_image_route_honours_the_skip_switch(self) -> None:
        self.assertEqual(_route(PdfSettings(translation_route="image"), a3=True, big=True, kind=KIND_DRAWING), "skip")
        pdf = PdfSettings(translation_route="image", skip_oversized_pages=False)
        self.assertEqual(_route(pdf, a3=True, big=True, kind=KIND_DRAWING), "image")
        self.assertEqual(_route(pdf, kind=KIND_TEXT), "image")

    def test_smart_mix_picks_one_method_per_page_type(self) -> None:
        pdf = PdfSettings(translation_route="auto")
        self.assertEqual(_route(pdf, kind=KIND_SCAN), "image")
        self.assertEqual(_route(pdf, kind=KIND_TEXT), "babeldoc")  # 没装组件时 runner 改走转 Word
        self.assertEqual(_route(pdf, kind=KIND_DRAWING), "inplace")
        self.assertEqual(_route(pdf, big=True, kind=KIND_DRAWING), "inplace")
        self.assertEqual(_route(pdf, kind=KIND_BLANK), "skip")
        # 先看内容再看尺寸：扫描页不论多大都按扫描页，文字页放不进 Word 才按图纸
        self.assertEqual(_route(pdf, a3=True, big=True, kind=KIND_SCAN), "image")
        self.assertEqual(_route(pdf, a3=True, kind=KIND_TEXT), "babeldoc")
        self.assertEqual(_route(pdf, a3=True, big=True, kind=KIND_TEXT), "inplace")

    def test_safety_net_is_chosen_by_the_program(self) -> None:
        from core.formats.pdf.pdf_routes import fallback_route

        self.assertEqual(fallback_route(oversized=False, image_available=True), "image")
        self.assertEqual(fallback_route(oversized=True, image_available=True), "skip")   # no blurry drawings
        self.assertEqual(fallback_route(oversized=False, image_available=False), "skip")

    def test_earlier_single_routes_become_smart_mix(self) -> None:
        for old in ("inplace", "word", "auto"):
            self.assertEqual(PdfSettings(translation_route=old).translation_route, "auto")
        self.assertEqual(PdfSettings(translation_route="image").translation_route, "image")

    def test_unknown_route_values_fall_back_to_defaults(self) -> None:
        # a newer build may write options this one does not know: never refuse the file
        pdf = PdfSettings.model_validate({"translation_route": "ocr", "oversized_page_threshold": "A5"})
        self.assertEqual((pdf.translation_route, pdf.oversized_page_threshold), ("auto", "A3"))


def _text_page(doc, size=A4) -> None:
    page = doc.new_page(width=size[0], height=size[1])
    y = 80
    for _ in range(12):
        page.insert_text((50, y), SENTENCE[:90], fontsize=9)
        y += 16


def _drawing_page(doc, size=A4) -> None:
    page = doc.new_page(width=size[0], height=size[1])
    shape = page.new_shape()
    for i in range(700):
        shape.draw_line((20 + i % 50 * 10, 100 + i // 50 * 20), (30 + i % 50 * 10, 110 + i // 50 * 20))
        shape.draw_circle((40 + i % 40 * 12, 500 + i // 40 * 12), 4)
    shape.finish(color=(0, 0, 0), width=0.3)
    shape.commit()
    for i, label in enumerate(("Mur coupe feu", "Plan de toiture", "Détail A")):
        page.insert_text((60, 60 + i * 14), label, fontsize=8)


def _scan_page(doc, size=A4) -> None:
    page = doc.new_page(width=size[0], height=size[1])
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), 0)
    pix.clear_with(200)
    page.insert_image(page.rect, pixmap=pix)


class ClassifyTests(unittest.TestCase):
    def _classify(self, builders) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "doc.pdf"
        doc = fitz.open()
        for build in builders:
            build(doc)
        doc.save(path)
        return classify_document(path, is_oversized=exceeds_word_page)

    def test_kinds(self) -> None:
        self.assertEqual(self._classify([_text_page, _text_page]).kind, KIND_TEXT)
        self.assertEqual(self._classify([_drawing_page]).kind, KIND_DRAWING)
        self.assertEqual(self._classify([lambda d: _drawing_page(d, A1)]).kind, KIND_DRAWING)
        self.assertEqual(self._classify([_scan_page]).kind, KIND_SCAN)
        self.assertEqual(self._classify([_text_page, _scan_page]).kind, KIND_MIXED)
        blank = self._classify([_text_page, lambda d: d.new_page()])
        self.assertEqual(blank.kind, KIND_TEXT)
        self.assertEqual(blank.pages[1].kind, KIND_BLANK)

    def test_content_first_then_size(self) -> None:
        self.assertEqual(self._classify([lambda d: _text_page(d, A3)]).kind, KIND_TEXT)     # fits in Word
        self.assertEqual(self._classify([lambda d: _text_page(d, A1)]).kind, KIND_DRAWING)  # too large for Word
        self.assertEqual(self._classify([lambda d: _scan_page(d, A1)]).kind, KIND_SCAN)     # a scan stays a scan
        self.assertEqual(self._classify([lambda d: d.new_page(width=A1[0], height=A1[1])]).kind, KIND_SCAN)

    def test_ocr_only_where_it_can_find_something(self) -> None:
        from core.formats.pdf.pdf_routes import needs_ocr

        big_text = self._classify([lambda d: _text_page(d, A1)]).pages[0]
        self.assertEqual(big_text.kind, KIND_DRAWING)
        self.assertFalse(needs_ocr(big_text))                     # too big for Word, text all readable
        self.assertFalse(needs_ocr(self._classify([_text_page]).pages[0]))
        self.assertTrue(needs_ocr(self._classify([_drawing_page]).pages[0]))   # dense lines
        self.assertTrue(needs_ocr(self._classify([lambda d: _scan_page(d, A1)]).pages[0]))

    def test_lines_without_text_are_a_drawing(self) -> None:
        def outlined(doc) -> None:   # CAD export with the text drawn as lines
            page = doc.new_page(width=A3[0], height=A3[1])
            shape = page.new_shape()
            for i in range(1100):
                shape.draw_line((20 + i % 50 * 10, 100 + i // 50 * 20), (28 + i % 50 * 10, 112 + i // 50 * 20))
            shape.finish(color=(0, 0, 0), width=0.3)
            shape.commit()

        self.assertEqual(self._classify([outlined]).kind, KIND_DRAWING)



class PageKindCountTests(unittest.TestCase):
    """「翻译方式」下面那行「所选文件逐页这样处理」按它写：与 page_route 同一口径。"""

    def test_counts_follow_the_page_route_rules(self) -> None:
        from api.routes.pdf_routes import page_kinds
        from core.formats.pdf.pdf_routes import count_page_kinds

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "mixed.pdf"
        doc = fitz.open()
        for build in (_text_page, _text_page, _drawing_page, _scan_page,
                      lambda d: _text_page(d, A1), lambda d: d.new_page()):
            build(doc)
        doc.save(path)

        counts = count_page_kinds(path)
        # 放不进 Word 的大文字页按图纸算（原位替换），空白页不算
        self.assertEqual((counts.text, counts.drawing, counts.scan), (2, 2, 1))
        missing = str(Path(tmp.name) / "gone.pdf")
        result = page_kinds([str(path), missing])["counts"]
        self.assertEqual(result[str(path)], {"text": 2, "drawing": 2, "scan": 1})
        self.assertIsNone(result[missing])

class FontNormalizationTests(unittest.TestCase):
    def test_subset_and_cid_fonts_get_real_names_and_an_east_asian_font(self) -> None:
        xml = ('<w:rPr><w:rFonts w:ascii="ABCDEF+Arial-BoldMT" w:hAnsi="CIDFont+F3" w:eastAsia="Arial"/>'
               '<w:lang w:val="en-US" w:eastAsia="zh-CN"/></w:rPr>')
        out = normalize_fonts_xml(xml)
        self.assertIn('w:ascii="Arial-BoldMT"', out)
        self.assertIn('w:hAnsi="Arial"', out)
        self.assertIn('<w:rFonts w:eastAsia="Microsoft YaHei"', out)
        self.assertIn('<w:lang w:val="en-US" w:eastAsia="zh-CN"/>', out)  # untouched

    def test_tex_math_fonts_become_cambria_math(self) -> None:
        # LaTeX 讲义的 ∨ ⊆ ∅ 用 CMSY10：用户电脑上没有这个字体，Mac 的 Word 显示成方框（反馈 #28）
        xml = ('<w:rFonts w:ascii="QWERTY+CMSY10" w:hAnsi="CMSY10"/><w:rFonts w:ascii="MSBM10" w:hAnsi="CMMI7"/>'
               '<w:rFonts w:ascii="CMR10" w:hAnsi="Chivo-Light"/>')
        out = normalize_fonts_xml(xml)
        self.assertEqual(out.count('"Cambria Math"'), 4)
        self.assertIn('w:ascii="CMR10" w:hAnsi="Chivo-Light"', out)  # 正文字体不动

    def test_latin_modern_math_fonts_become_cambria_math(self) -> None:
        # 很多 LaTeX 文档用 Latin Modern（lmodern）：数学符号在 LMMathSymbols10 里，同样换成 Cambria Math
        xml = ('<w:rFonts w:ascii="QDTWCG+LMMathSymbols10" w:hAnsi="LMMathItalic10-Regular"/>'
               '<w:rFonts w:ascii="LMMathExtension10" w:hAnsi="LMRoman10"/>')
        out = normalize_fonts_xml(xml)
        self.assertEqual(out.count('"Cambria Math"'), 3)
        self.assertIn('w:hAnsi="LMRoman10"', out)  # 正文字体不动


if __name__ == "__main__":
    unittest.main()


class WritebackGeometryTests(unittest.TestCase):
    def test_white_text_on_a_dark_band_counts_as_ink(self) -> None:
        from PIL import Image, ImageDraw

        from core.formats.pdf.pdf_vector.writeback import ink_count

        im = Image.new("L", (100, 20), 30)            # dark title bar
        ImageDraw.Draw(im).rectangle((10, 5, 40, 14), fill=255)  # white "text"
        self.assertGreater(ink_count(im, (0, 0, 100, 20), light=True)[0], 200)
        self.assertEqual(ink_count(Image.new("L", (100, 20), 30), (0, 0, 100, 20), light=True)[0], 0)

    def test_content_box_is_the_outermost_ink(self) -> None:
        from PIL import Image, ImageDraw

        from core.formats.pdf.pdf_vector.writeback import Layout, content_box

        im = Image.new("L", (600, 800), 255)
        ImageDraw.Draw(im).rectangle((80, 100, 520, 700), outline=0)
        box = content_box(im)
        self.assertEqual(box, (80, 100, 521, 701))
        layout = Layout(Image.new("L", (600, 800), 255), 72, bounds=box)
        self.assertTrue(layout.blank((100, 200, 300, 220)))
        self.assertFalse(layout.blank((500, 200, 560, 220)))  # would run into the margin


class TextInkGroundTests(unittest.TestCase):
    """删没删干净按原文所在的底色数墨迹：只数字，不数色带。"""

    def _count(self, im, color, lines=()):
        from core.formats.pdf.pdf_vector.writeback import ink_count_beside_lines, text_ink_levels

        box = (0, 0, im.width, im.height)
        lo, hi, ground = text_ink_levels(im, box, color)
        return ink_count_beside_lines(im, box, (lo, hi), list(lines), ground)

    def _band(self, ground, text):
        from PIL import Image, ImageDraw

        im = Image.new("L", (100, 20), ground)
        ImageDraw.Draw(im).rectangle((10, 5, 40, 14), fill=text)  # 31×10 = 310 px of "text"
        return im

    def test_dark_text_on_white_paper(self) -> None:
        self.assertEqual(self._count(self._band(255, 0), (0, 0, 0)), 310)

    def test_white_text_on_a_dark_band(self) -> None:
        self.assertEqual(self._count(self._band(30, 255), (1, 1, 1)), 310)

    def test_white_text_on_a_mid_tone_band_counts_only_the_letters(self) -> None:
        # ICAO 封面：橙色色条（灰度约 150）上的白字；以前整条色带都算成「删不掉的字」
        self.assertEqual(self._count(self._band(150, 255), (1, 1, 1)), 310)
        from PIL import Image

        self.assertEqual(self._count(Image.new("L", (100, 20), 150), (1, 1, 1)), 0)  # 字删掉后只剩色带

    def test_bold_letters_filling_a_tight_box_still_count(self) -> None:
        from PIL import Image, ImageDraw

        from core.formats.pdf.pdf_vector.writeback import ink_count_beside_lines, text_ink_levels

        im = Image.new("L", (120, 40), 255)
        ImageDraw.Draw(im).rectangle((10, 10, 109, 29), fill=0)  # the letters cover the whole box
        box = (10, 10, 110, 30)
        lo, hi, ground = text_ink_levels(im, box, (0, 0, 0))
        self.assertEqual(ground, 255)
        self.assertEqual(ink_count_beside_lines(im, box, (lo, hi), [], ground), 2000)

    def test_yellow_text_on_white_paper_is_not_ink(self) -> None:
        self.assertEqual(self._count(self._band(255, 225), (1, 1, 0)), 0)

    def test_a_frame_edge_running_past_the_box_is_painted_with_the_ground(self) -> None:
        from PIL import ImageDraw

        im = self._band(150, 255)
        ImageDraw.Draw(im).line((0, 2, 99, 2), fill=255)
        self.assertEqual(self._count(im, (1, 1, 1), lines=[(-5, 1, 120, 3)]), 310)


class WordConversionCleanupTests(unittest.TestCase):
    def _doc(self, lines):
        from docx import Document
        from docx.shared import Pt

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "conv.docx"
        doc = Document()
        for text, size, bold in lines:
            run = doc.add_paragraph().add_run(text)
            run.font.size = Pt(size)
            run.bold = bold
        doc.save(path)
        return path

    def test_wrapped_title_lines_become_one_paragraph(self) -> None:
        from docx import Document

        from core.formats.pdf.pdf_word_route import merge_wrapped_lines

        path = self._doc([
            ("Early-Age Strength of Mortars Prepared with ", 16, True),
            ("Washed River Sand", 16, True),
            ("1. Introduction", 11, True),               # different size: a new block
            ("Mortars use cement.", 10, False),
            ("- first item", 10, False),                 # list item: kept apart
        ])
        self.assertEqual(merge_wrapped_lines(path), 1)
        texts = [p.text for p in Document(str(path)).paragraphs]
        self.assertEqual(texts[0], "Early-Age Strength of Mortars Prepared with Washed River Sand")
        self.assertEqual(texts[1:], ["1. Introduction", "Mortars use cement.", "- first item"])

    def test_merged_paragraph_keeps_the_last_lines_space_after(self) -> None:
        # 讲义第 48 页：正文四行一行一段，最后一行的段后距（19.5 磅）是到图 12 方框（表格）的空当。
        # 并成一段后以前只留第一行的段后距 0，方框和下面的字整体上移，按页面摆的图不动：A、B 跑到灰框上沿
        from docx import Document
        from docx.shared import Pt

        from core.formats.pdf.pdf_word_route import merge_wrapped_lines

        path = self._doc([
            ("When we are trying to visualise set operations it is", 10, False),
            ("often helpful to draw a Venn diagram", 10, False),
        ])
        doc = Document(str(path))
        doc.paragraphs[0].paragraph_format.space_after = Pt(0)
        doc.paragraphs[1].paragraph_format.space_after = Pt(19.5)
        doc.add_table(rows=1, cols=1)
        doc.save(str(path))
        self.assertEqual(merge_wrapped_lines(path), 1)
        merged = Document(str(path)).paragraphs[0]
        self.assertEqual(merged.text, "When we are trying to visualise set operations it is often helpful to draw a Venn diagram")
        self.assertEqual(merged.paragraph_format.space_after, Pt(19.5))

    def test_word_broken_by_a_hyphen_joins_even_with_math_letters(self) -> None:
        # 讲义第 48 页：「…set operations. For ex-」「ample, A ∩ B, the complement …」，后一行有公式的
        # 斜体字母，字体不全一样，以前不并，两半各译一次，译文出现两个「例如」
        from docx import Document
        from docx.shared import Pt

        from core.formats.pdf.pdf_word_route import merge_wrapped_lines

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "hyphen.docx"
        doc = Document()
        doc.add_paragraph().add_run("We can discover facts about set operations. For ex-").font.size = Pt(11)
        second = doc.add_paragraph()
        for text, italic in (("ample, ", False), ("A", True), (" is shown in Figure 14.", False)):
            run = second.add_run(text)
            run.font.size, run.italic = Pt(11), italic
        heading = doc.add_paragraph().add_run("Transitive relations")
        heading.font.size, heading.bold = Pt(11), True
        italic_start = doc.add_paragraph()
        for text, italic in (("A", True), (" starts this one.", False)):
            run = italic_start.add_run(text)
            run.font.size, run.italic = Pt(11), italic
        doc.save(path)
        self.assertEqual(merge_wrapped_lines(path), 1)
        texts = [p.text for p in Document(str(path)).paragraphs]
        self.assertEqual(texts[0], "We can discover facts about set operations. For ex-ample, A is shown in Figure 14.")
        # 整行粗体的小标题没有句号，下一行是正文：不并
        self.assertEqual(texts[1:], ["Transitive relations", "A starts this one."])

    def test_lines_with_math_letters_and_terms_join_into_one_justified_paragraph(self) -> None:
        # 讲义第 59 页定义 6.6：粗体的「Definition 6.6.」开头，行里夹着斜体的术语和公式字母，
        # 以前字体不全一样就不并，五行五段、一行一行地译；排满的行 pdf2docx 标成居中，译文每行居中
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.shared import Pt

        from core.formats.pdf.pdf_word_route import merge_wrapped_lines

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "definition.docx"
        doc = Document()
        lines = [
            [("Definition 6.6.", True, False), (" A function ", False, False), ("f", False, True),
             (" is a ", False, False), ("bijective function", False, True), (", if it is both injective and", False, False)],
            [("surjective. A function is injective if for every ", False, False), ("b", False, True),
             (" in the codomain there", False, False)],
            [("is at most one element ", False, False), ("a", False, True), (".", False, False)],
        ]
        for number, parts in enumerate(lines):
            paragraph = doc.add_paragraph()
            # 前两行原文排满（core.pdf_word_full_lines 已改成两端对齐），最后一行靠左
            paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY if number < 2 else WD_ALIGN_PARAGRAPH.LEFT
            for text, bold, italic in parts:
                run = paragraph.add_run(text)
                run.font.size, run.bold, run.italic = Pt(11), bold, italic
        doc.save(path)
        self.assertEqual(merge_wrapped_lines(path), 2)
        paragraphs = Document(str(path)).paragraphs
        self.assertEqual([p.text for p in paragraphs], [(
            "Definition 6.6. A function f is a bijective function, if it is both injective and surjective. "
            "A function is injective if for every b in the codomain there is at most one element a.")])
        # 粗体开头不算标题：不改成居中，仍两端对齐
        self.assertEqual(paragraphs[0].alignment, WD_ALIGN_PARAGRAPH.JUSTIFY)

    def test_joined_lines_keep_the_line_pitch_of_the_pdf(self) -> None:
        # pdf2docx 每行一段：行距是固定的字高 10.9 磅，行与行的空当 2.6 磅记在下一段的段前距里。
        # 并成一段后行距改成 13.5 磅（原文的行距），第一行多出的高度从段前距里扣掉
        from docx import Document
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls, qn

        from core.formats.pdf.pdf_word_route import merge_wrapped_lines

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "pitch.docx"
        doc = Document()
        body = doc.element.body
        for before, text in ((180, "A function is injective if for every element in the codomain there"),
                             (52, "is at most one element in the domain that is mapped to it.")):
            body[-1].addprevious(parse_xml(
                f'<w:p {nsdecls("w")}><w:pPr><w:spacing w:before="{before}" w:after="0" w:line="218" '
                f'w:lineRule="exact"/><w:jc w:val="both"/></w:pPr><w:r><w:rPr><w:sz w:val="22"/></w:rPr>'
                f'<w:t>{text}</w:t></w:r></w:p>'))
        doc.save(path)
        self.assertEqual(merge_wrapped_lines(path), 1)
        spacing = Document(str(path)).paragraphs[0]._p.find(f"{qn('w:pPr')}/{qn('w:spacing')}")
        self.assertEqual((spacing.get(qn("w:line")), spacing.get(qn("w:before"))), ("270", "128"))

    def test_short_lines_with_math_letters_stay_apart(self) -> None:
        # 讲义第 33 页规则表一格里「j. A」「k. B」两行：没排满（不是两端对齐），字体不全一样，不并
        from docx import Document
        from docx.shared import Pt

        from core.formats.pdf.pdf_word_route import merge_wrapped_lines

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "rules.docx"
        doc = Document()
        for parts in ((("j", True), (". ", False), ("A", True)), (("k", True), (". ", False), ("B", True))):
            paragraph = doc.add_paragraph()
            for text, italic in parts:
                run = paragraph.add_run(text)
                run.font.size, run.italic = Pt(11), italic
        doc.save(path)
        self.assertEqual(merge_wrapped_lines(path), 0)

    def test_dropped_word_spaces_are_restored(self) -> None:
        from docx import Document
        from docx.enum.text import WD_BREAK

        from core.formats.pdf.pdf_word_route import restore_word_spaces

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "spaces.docx"
        doc = Document()
        p = doc.add_paragraph()
        for text in ("Aspects of the shell’s", "syntax and command language.", "A", "number of builtins such as"):
            p.add_run(text)
        p.add_run("cd").bold = True
        p.add_run("and ")
        p.add_run("exec").bold = True
        p.add_run("(see")
        p.add_run("1").font.superscript = True
        p.add_run(")")
        line = doc.add_paragraph()
        line.add_run("first line")
        line.runs[0].add_break(WD_BREAK.LINE)
        line.add_run("second")
        doc.add_paragraph().add_run("中文")
        doc.paragraphs[-1].add_run("内容")
        split = doc.add_paragraph()
        split.add_run("the ev")
        split.add_run("al builtin")     # one word split across two runs: no space
        doc.save(path)

        self.assertEqual(restore_word_spaces(path, {"the", "eval", "builtin"}), 6)
        texts = [p.text for p in Document(str(path)).paragraphs]
        self.assertEqual(texts[0], "Aspects of the shell’s syntax and command language. A number of builtins such as cd and exec (see1)")
        self.assertEqual(texts[1], "first line\nsecond")
        self.assertEqual(texts[2], "中文内容")
        self.assertEqual(texts[3], "the eval builtin")

    def test_restored_space_stays_outside_a_formatted_run(self) -> None:
        from docx import Document

        from core.formats.pdf.pdf_word_route import restore_word_spaces

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "marks.docx"
        doc = Document()
        p = doc.add_paragraph()
        p.add_run("Press the")
        p.add_run("STOP").bold = True
        p.add_run("button.")
        doc.save(path)
        restore_word_spaces(path, set())
        runs = [run.text for run in Document(str(path)).paragraphs[0].runs]
        self.assertEqual(runs, ["Press the ", "STOP", " button."])

    def test_soft_break_after_a_trailing_space_adds_no_second_space(self) -> None:
        from docx import Document
        from docx.enum.text import WD_BREAK

        from core.formats.pdf.pdf_word_route import merge_wrapped_lines

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "br.docx"
        doc = Document()
        p = doc.add_paragraph()
        p.add_run("may open the cabinet and replace the ")
        p.add_run().add_break(WD_BREAK.LINE)
        p.add_run("fuses after isolation.")
        doc.save(path)
        merge_wrapped_lines(path)
        self.assertEqual(Document(str(path)).paragraphs[0].text,
                         "may open the cabinet and replace the fuses after isolation.")

    def test_row_heights_are_loosened(self) -> None:
        from core.formats.pdf.pdf_word_route import loosen_row_heights_xml

        self.assertIn('w:hRule="atLeast"', loosen_row_heights_xml('<w:trHeight w:hRule="exact" w:val="306"/>'))

    def test_body_rows_keep_their_exact_height_until_translated(self) -> None:
        # 正文的行由 Word 流程写译文时逐行放开；转换后一律放开会把没翻译的真值表撑高（反馈 #28 多了 14 页）
        import zipfile

        from docx import Document
        from docx.oxml.ns import qn

        from core.formats.pdf.pdf_word_route import normalize_docx_fonts

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "rows.docx"
            doc = Document()
            table = doc.add_table(rows=1, cols=1)
            table.cell(0, 0).text = "T"
            height = table.rows[0]._tr.get_or_add_trPr()
            height.append(height.makeelement(qn("w:trHeight"), {qn("w:val"): "240", qn("w:hRule"): "exact"}))
            footer_table = doc.sections[0].footer.add_table(rows=1, cols=1, width=doc.sections[0].page_width)
            footer_pr = footer_table.rows[0]._tr.get_or_add_trPr()
            footer_pr.append(footer_pr.makeelement(qn("w:trHeight"), {qn("w:val"): "240", qn("w:hRule"): "exact"}))
            doc.save(str(path))
            normalize_docx_fonts(path, "zh-CN")
            with zipfile.ZipFile(path) as package:
                body = package.read("word/document.xml").decode("utf-8")
                footer = "".join(package.read(name).decode("utf-8") for name in package.namelist()
                                 if name.startswith("word/footer"))
            self.assertIn('w:hRule="exact"', body)
            self.assertIn('w:hRule="atLeast"', footer)


class DominantRunShapeTests(unittest.TestCase):
    def test_a_short_bold_label_does_not_make_the_translation_bold(self) -> None:
        from docx import Document

        from core.word_document import _replace_paragraph_text

        doc = Document()
        p = doc.add_paragraph()
        p.add_run("Abstract — ").bold = True
        p.add_run("This study investigates the compressive strength of masonry mortars.")
        _replace_paragraph_text(p, "摘要——本研究考察了砌筑砂浆的抗压强度。", target_lang="zh")
        self.assertEqual(p.text, "摘要——本研究考察了砌筑砂浆的抗压强度。")
        self.assertFalse(any(run.bold for run in p.runs if run.text))

    def test_a_mostly_bold_paragraph_stays_bold(self) -> None:
        from docx import Document

        from core.word_document import _replace_paragraph_text

        doc = Document()
        p = doc.add_paragraph()
        p.add_run("General ICAO passport photo requirements").bold = True
        p.add_run(" (2024)")
        _replace_paragraph_text(p, "ICAO 护照照片一般要求（2024）", target_lang="zh")
        self.assertTrue(next(run for run in p.runs if run.text).bold)


    def test_bold_first_line_of_a_converted_paragraph_does_not_win(self) -> None:
        # pdf2docx: one run per line; the bold first line is the longest single run,
        # but most of the paragraph is regular text.
        from docx import Document

        from core.word_document import _replace_paragraph_text

        doc = Document()
        p = doc.add_paragraph()
        p.add_run("Warning: the cabinet must only be opened by qualified staff members").bold = True
        p.add_run("after the supply has been isolated and locked out at the ")
        p.add_run("main switch, and the residual voltage has been verified as safe.")
        _replace_paragraph_text(p, "警告：……", target_lang="zh")
        self.assertFalse(next(run for run in p.runs if run.text).bold)

    def test_a_leading_link_does_not_style_the_whole_translation(self) -> None:
        from docx import Document
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        from core.word_document import _replace_paragraph_text

        doc = Document()
        p = doc.add_paragraph()
        link = OxmlElement("w:hyperlink")
        run = OxmlElement("w:r")
        rpr = OxmlElement("w:rPr")
        style = OxmlElement("w:rStyle")
        style.set(qn("w:val"), "Hyperlink")
        rpr.append(style)
        run.append(rpr)
        text = OxmlElement("w:t")
        text.text = "Installation and maintenance manual for the pump"
        run.append(text)
        link.append(run)
        p._p.append(link)
        p.add_run(" p. 12")
        _replace_paragraph_text(p, "泵的安装和维护手册 第 12 页", target_lang="zh")
        self.assertNotIn("Hyperlink", p._p.xml.split("泵的安装")[0].rsplit("<w:r>", 1)[-1])


class EastAsianLangTests(unittest.TestCase):
    def test_default_east_asian_language_follows_the_target(self) -> None:
        from core.formats.pdf.pdf_word_route import east_asian_locale, set_default_east_asian_lang_xml

        xml = ('<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/>'
               '<w:lang w:val="en-US" w:eastAsia="en-US" w:bidi="ar-SA"/></w:rPr></w:rPrDefault></w:docDefaults>')
        out = set_default_east_asian_lang_xml(xml, east_asian_locale("zh"))
        self.assertIn('w:eastAsia="zh-CN"', out)
        self.assertIn('w:val="en-US"', out)
        bare = '<w:rPrDefault><w:rPr><w:sz w:val="22"/></w:rPr></w:rPrDefault>'
        self.assertIn('<w:lang w:eastAsia="ja-JP"/>', set_default_east_asian_lang_xml(bare, east_asian_locale("ja")))
        self.assertEqual(set_default_east_asian_lang_xml(xml, east_asian_locale("fr")), xml)


class NumberedLineMergeTests(unittest.TestCase):
    def test_numbered_question_and_soft_break(self) -> None:
        from docx import Document
        from docx.enum.text import WD_BREAK
        from docx.shared import Pt

        from core.formats.pdf.pdf_word_route import merge_wrapped_lines

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "q.docx"
        doc = Document()
        p = doc.add_paragraph()
        p.paragraph_format.tab_stops.add_tab_stop(Pt(30))
        p.add_run("4 ").bold = True
        p.add_run().add_tab()
        r = p.add_run("I am a family member. Are the standard requirements ")
        r.bold = True
        r.font.size = Pt(12)
        p.runs[0].font.size = Pt(12)
        q = doc.add_paragraph().add_run("applicable to me?")
        q.bold = True
        q.font.size = Pt(12)
        caption = doc.add_paragraph()
        c1 = caption.add_run("Other people are visible in the")
        c1.add_break(WD_BREAK.LINE)
        caption.add_run("image")
        dashes = doc.add_paragraph()
        d1 = dashes.add_run("-")
        d1.add_break(WD_BREAK.LINE)
        dashes.add_run("-")
        doc.save(path)
        merge_wrapped_lines(path)
        texts = [p.text for p in Document(str(path)).paragraphs]
        self.assertEqual(texts[0], "4 \tI am a family member. Are the standard requirements applicable to me?")
        self.assertEqual(texts[1], "Other people are visible in the image")
        self.assertEqual(texts[2], "-\n-")


class OfficePdfTests(unittest.TestCase):
    def _pdf(self, render_mode: int, color=(0, 0, 0), ground=None, fontsize: float = 14) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / f"cjk_{render_mode}.pdf"
        doc = fitz.open()
        page = doc.new_page(width=A4[0], height=A4[1])
        if ground is not None:
            page.draw_rect(page.rect, fill=ground, color=None)
        for i in range(6):
            page.insert_text((60, 100 + i * 30), "砌筑砂浆在中小型施工现场的水泥消耗中占很大比例", fontsize=fontsize,
                             fontname="china-s", render_mode=render_mode, color=color)
        doc.save(path)
        return path

    def test_chinese_that_renders_blank_is_caught(self) -> None:
        from core.formats.pdf.pdf_word_route import cjk_text_visible

        self.assertTrue(cjk_text_visible(self._pdf(0)))
        self.assertFalse(cjk_text_visible(self._pdf(3)))   # text layer present, nothing drawn

    def test_light_grey_and_white_on_dark_chinese_counts_as_visible(self) -> None:
        """设备手册的浅灰正文译成中文、转回 PDF 后照样看得见，不能当成「中文显示不出来」。"""
        from core.formats.pdf.pdf_word_route import cjk_text_visible

        for grey in (0.55, 0.7, 0.8):
            self.assertTrue(cjk_text_visible(self._pdf(0, color=(grey, grey, grey), fontsize=9)), grey)
        self.assertTrue(cjk_text_visible(self._pdf(0, color=(1, 1, 1), ground=(0.2, 0.3, 0.5))))
        self.assertFalse(cjk_text_visible(self._pdf(3, color=(0.6, 0.6, 0.6), fontsize=9)))
        self.assertFalse(cjk_text_visible(self._pdf(3, ground=(0.2, 0.3, 0.5))))

    def test_route_capabilities_shape(self) -> None:
        from unittest.mock import patch

        from api.routes.pdf_routes import route_capabilities

        with patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("", "none")):
            caps = route_capabilities()
        self.assertEqual(set(caps), {"image_model_ready", "image_model_message", "word_component",
                                     "inplace_component", "inplace_component_message",
                                     "office_engine", "office_message", "inplace_target_ok",
                                     "inplace_unsupported_targets", "babeldoc_component"})
        self.assertEqual(caps["office_engine"], "")
        self.assertIn("ar", caps["inplace_unsupported_targets"])
        self.assertNotIn("fr", caps["inplace_unsupported_targets"])
