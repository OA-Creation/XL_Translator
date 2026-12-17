"""扫描件叠着看不见的文字层（可搜索 PDF，开关 pdf_scan_hidden_text，core/formats/pdf/pdf_vector/hidden_text.py）。

页面是 tests/test_pdf_scan_overlay.py 的合成扫描件（PIL 画的 JPEG），文字层是这里用 PyMuPDF 叠的：
渲染模式 3、字画在扫描图下面、透明度 0、扫描图上另加一行看得见的页脚。另有两种不该算扫描页的文字页：
整页底图先画、字在上面；字上面叠一张带透明蒙版的整页水印图。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from core.internal_switches import (
    PDF_SCAN_HIDDEN_TEXT,
    PDF_SCAN_MIXED_PAGE,
    PDF_SCAN_OVERLAY_FALLBACK,
    env_name,
)
from core.formats.pdf.pdf_routes import (
    KIND_SCAN,
    KIND_TEXT,
    ROUTE_INPLACE,
    classify_document,
    classify_page,
    classify_page_pdfium,
    exceeds_word_page,
    fallback_route,
    scan_overlay_page,
)
from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf
from core.formats.pdf.pdf_vector.common import fitz
from core.formats.pdf.pdf_vector.hidden_text import drop_hidden_text, text_visibility
from tests.test_pdf_scan_overlay import PARAGRAPH, TITLE, _reader, _translate_en, draw_scan

LAYER = [TITLE, *PARAGRAPH, "Visa du controle technique", "Photo du chantier", "Reserve levee le jeudi"]
FOOTER = "Scanned with CamScanner app"
BODY = "Lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor"

ON = {env_name(PDF_SCAN_HIDDEN_TEXT): "1"}
OFF = {env_name(PDF_SCAN_HIDDEN_TEXT): "0", env_name(PDF_SCAN_MIXED_PAGE): "0"}


def _layer(page, **kw) -> None:
    """扫描页叠的文字层：各行大致放在图上那行字的位置（像素 → pt）。"""
    for i, text in enumerate(LAYER):
        page.insert_text((40, 40 + i * 20), text, fontsize=11, **kw)


class _Samples:
    def __init__(self, root: Path):
        self.root = root
        self.jpg = root / "scan.jpg"
        self.boxes = draw_scan(self.jpg)
        self.base = root / "base.pdf"
        wrap_image_as_pdf(self.jpg, self.base)

    def make(self, how: str) -> Path:
        out = self.root / f"{how}.pdf"
        if how == "under":  # 字照常画，整页扫描图画在上面（ABBYY「文字在页面图像下面」）
            with fitz.open(self.base) as src:
                rect = src[0].rect
            doc = fitz.open()
            page = doc.new_page(width=rect.width, height=rect.height)
            _layer(page)
            page.insert_image(page.rect, filename=str(self.jpg))
        else:
            doc = fitz.open(self.base)
            page = doc[0]
            if how == "mode3":
                _layer(page, render_mode=3)
            elif how == "opacity0":
                _layer(page, fill_opacity=0)
            elif how == "footer":  # 可搜索扫描件，扫描后另加一行看得见的页脚
                _layer(page, render_mode=3)
                page.insert_text((20, page.rect.height - 8), FOOTER, fontsize=7)
        doc.save(out)
        doc.close()
        return out

    def text_page(self, how: str) -> Path:
        out = self.root / f"text-{how}.pdf"
        doc = fitz.open()
        page = doc.new_page()
        if how == "background":  # 整页底图先画，正文在上面：看得见
            paper = self.root / "paper.png"
            Image.new("RGB", (600, 800), (240, 236, 210)).save(paper)
            page.insert_image(page.rect, filename=str(paper))
        for i in range(10):
            page.insert_text((40, 60 + i * 16), BODY, fontsize=10)
        if how == "watermark":  # 带透明蒙版的整页水印图叠在正文上：字还看得见
            mark = self.root / "mark.png"
            im = Image.new("RGBA", (600, 800), (200, 0, 0, 0))
            im.paste((200, 0, 0, 60), (100, 300, 500, 500))
            im.save(mark)
            page.insert_image(page.rect, filename=str(mark))
        doc.save(out)
        doc.close()
        return out


def _kinds(path: Path) -> tuple[str, str]:
    import pypdfium2 as pdfium

    with fitz.open(path) as doc:
        page = doc[0]
        with_fitz = classify_page(page, 1, oversized=exceeds_word_page(page.rect.width, page.rect.height)).kind
    pdf = pdfium.PdfDocument(str(path))
    try:
        width, height = pdf[0].get_size()
        with_pdfium = classify_page_pdfium(pdf[0], 1, oversized=exceeds_word_page(width, height)).kind
    finally:
        pdf.close()
    return with_fitz, with_pdfium


class HiddenTextClassifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = _Samples(Path(tmp.name))

    def test_searchable_scans_are_scan_pages(self):
        with mock.patch.dict(os.environ, ON):
            for how in ("mode3", "under", "opacity0", "footer"):
                self.assertEqual(_kinds(self.s.make(how)), (KIND_SCAN, KIND_SCAN), how)

    def test_switch_off_keeps_the_old_judgement(self):
        with mock.patch.dict(os.environ, OFF):
            self.assertEqual(_kinds(self.s.make("mode3")), (KIND_SCAN, KIND_SCAN))
            self.assertEqual(_kinds(self.s.make("under")), (KIND_TEXT, KIND_TEXT))
            self.assertEqual(_kinds(self.s.make("footer")), (KIND_TEXT, KIND_TEXT))

    def test_text_over_a_background_or_under_a_watermark_stays_text(self):
        with mock.patch.dict(os.environ, ON):
            for how in ("background", "watermark", "plain"):
                self.assertEqual(_kinds(self.s.text_page(how)), (KIND_TEXT, KIND_TEXT), how)

    def test_searchable_scan_takes_the_overlay_without_an_image_model(self):
        env = {**ON, env_name(PDF_SCAN_OVERLAY_FALLBACK): "1"}
        with mock.patch.dict(os.environ, env):
            kind = classify_document(self.s.make("under"), is_oversized=exceeds_word_page)
            page = kind.pages[0]
            self.assertTrue(scan_overlay_page(page))
            self.assertEqual(fallback_route(oversized=False, image_available=False,
                                            scan_overlay=scan_overlay_page(page)), ROUTE_INPLACE)

    def test_page_text_layer_fallback_agrees(self):
        import pypdfium2 as pdfium

        from core.formats.pdf.pdf_image_translation import _page_has_text_layer

        for how, env, expected in (("under", ON, False), ("under", OFF, True), ("footer", ON, False)):
            path = self.s.make(how)
            pdf = pdfium.PdfDocument(str(path))
            try:
                with mock.patch.dict(os.environ, env):
                    self.assertEqual(_page_has_text_layer(pdf[0], str(path), 0), expected, how)
            finally:
                pdf.close()


class HiddenTextDropTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = _Samples(Path(tmp.name))

    def _after_drop(self, how: str) -> str:
        with fitz.open(self.s.make(how)) as doc:
            drop_hidden_text(doc[0], check_cover=True)
            return doc[0].get_text()

    def test_only_the_hidden_layer_is_dropped(self):
        text = self._after_drop("footer")
        self.assertIn("CamScanner", text)
        self.assertNotIn("chantier", text)
        for how in ("under", "mode3", "opacity0"):
            self.assertEqual(self._after_drop(how).strip(), "", how)

    def test_visibility_counts(self):
        with fitz.open(self.s.make("under")) as doc:
            vis = text_visibility(doc[0], check_cover=True)
            self.assertEqual(vis.visible, 0)
            self.assertEqual(vis.covered, vis.hidden)
            self.assertGreater(vis.hidden, 100)
            old = text_visibility(doc[0], check_cover=False)
            self.assertEqual(old.hidden, 0)


class HiddenTextOverlayTests(unittest.TestCase):
    """整页走一遍盖字：字在扫描图下面的页，盖住、写上译文；文字层不留；页脚照旧在。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.s = _Samples(self.root)

    def _run(self, how: str):
        from core.formats.pdf.pdf_vector import translate_page_inplace

        with mock.patch.dict(os.environ, ON):
            return translate_page_inplace(
                self.s.make(how), 0, self.root / f"work-{how}", translate=_translate_en,
                ocr_reader=_reader(self.s.boxes, 1100), source_lang="fr", target_lang="en", scan_page=True)

    def test_text_under_the_scan_is_overlaid(self):
        result = self._run("under")
        self.assertTrue(result.ok, result.error)
        self.assertGreaterEqual(result.written, 2)
        with fitz.open(result.output_pdf) as doc:
            text = doc[0].get_text()
        self.assertIn("Site report", text)
        self.assertNotIn("Les semelles", text)  # 原来那层字没留着、也没被当成看得见的字重写

    def test_footer_is_kept_and_translated_in_place(self):
        result = self._run("footer")
        self.assertTrue(result.ok, result.error)
        with fitz.open(result.output_pdf) as doc:
            text = doc[0].get_text()
        self.assertIn("Site report", text)
        self.assertIn("CamScanner", text)
        self.assertNotIn("Les semelles", text)


class HiddenTextRunnerRouteTests(unittest.TestCase):
    def test_runner_routes_a_searchable_scan_to_the_overlay(self):
        from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner

        with tempfile.TemporaryDirectory() as tmp:
            path = _Samples(Path(tmp)).make("under")
            env = {**ON, env_name(PDF_SCAN_OVERLAY_FALLBACK): "1"}
            with mock.patch.dict(os.environ, env):
                kinds = classify_document(path, is_oversized=exceeds_word_page)
                runner = PdfImageTranslationRunner.__new__(PdfImageTranslationRunner)
                runner._settings = SimpleNamespace(pdf=SimpleNamespace(translation_route="auto", target_lang="en",
                                                                       skip_oversized_pages=True))
                runner._image_model_missing = "没有设置图像翻译模型"
                runner._image_model_rejected = False
                runner._inplace_hooks = SimpleNamespace(translate=_translate_en, ocr_reader=object(), tesseract=None)
                runner._pdf_component_ok = True
                runner._document_kinds = {str(path): kinds}
                runner._log = lambda *_a, **_k: None
                route, _reason = runner._decide_page_route(None, page_index=0, width_pt=595, height_pt=842,
                                                           source_path=str(path), source_pdf=str(path))
            self.assertEqual(route, ROUTE_INPLACE)


if __name__ == "__main__":
    unittest.main()
