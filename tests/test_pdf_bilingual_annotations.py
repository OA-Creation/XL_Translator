"""双语对照版：填进表单的内容和批注两边都看得见（原先两边一起丢，不提示）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from core.formats.pdf.pdf_bilingual import build_side_by_side_pdf, reflowed_output_pages
from core.formats.pdf.pdf_image_translation import _append_pdf_image_page, _render_form_fields
from core.formats.pdf.pdf_vector import find_cjk_font
from tests import test_pdf_inplace as inplace

fitz = pytest.importorskip("fitz")
pdfium = pytest.importorskip("pypdfium2")

SHOWN = ("FILLEDVALUE", "NOTEVALUE")
UNSHOWN = ("HIDDENFIELD", "NOPRINTFIELD", "NOVIEWFIELD", "HIDDENNOTE", "NOPRINTNOTE")


def _add_form_and_notes(page) -> None:
    doc = page.parent
    for name, value, top, flags in (
        ("filled", "FILLEDVALUE", 60, 4), ("hidden", "HIDDENFIELD", 90, 6),
        ("noprint", "NOPRINTFIELD", 120, 0), ("noview", "NOVIEWFIELD", 150, 36),
    ):
        widget = fitz.Widget()
        widget.field_type, widget.field_name = fitz.PDF_WIDGET_TYPE_TEXT, name
        widget.rect, widget.field_value = fitz.Rect(30, top, 200, top + 22), value
        page.add_widget(widget)
        xref = [item.xref for item in page.widgets() if item.field_name == name][0]
        doc.xref_set_key(xref, "F", str(flags))
    for value, top, flags in (("NOTEVALUE", 190, 4), ("HIDDENNOTE", 220, 6), ("NOPRINTNOTE", 250, 0)):
        annot = page.add_freetext_annot(fitz.Rect(30, top, 200, top + 22), value, fontsize=12)
        annot.set_flags(flags)
        annot.update()


def _source(path: Path, *, rotation: int = 0, size=(300, 400), crop: bool = False,
            strip_appearance: bool = False, **save) -> Path:
    doc = fitz.open()
    page = doc.new_page(width=size[0], height=size[1])
    page.insert_text((30, 40), "BODY", fontsize=14)
    _add_form_and_notes(page)
    if strip_appearance:
        for widget in page.widgets():
            doc.xref_set_key(widget.xref, "AP", "null")
        doc.xref_set_key(doc.pdf_catalog(), "AcroForm/NeedAppearances", "true")
    if crop:
        page.set_cropbox(fitz.Rect(10, 15, size[0] - 10, size[1] - 20))
    page.set_rotation(rotation)
    doc.save(path, **save)
    return path


def _halves(path: Path, index: int = 0) -> tuple[str, str]:
    with fitz.open(path) as doc:
        page = doc[index]
        mid, height = page.rect.width / 2, page.rect.height
        return (page.get_text(clip=fitz.Rect(0, 0, mid, height)),
                page.get_text(clip=fitz.Rect(mid, 0, page.rect.width, height)))


class BilingualAnnotationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "bilingual.pdf"

    def _assert_shown(self, text: str, *, shown=SHOWN):
        for value in shown:
            self.assertEqual(text.count(value), 1, f"{value}: {text!r}")
        for value in UNSHOWN:
            self.assertNotIn(value, text)

    def test_both_halves_show_what_the_source_shows_on_every_rotation(self):
        for rotation in (0, 90, 180, 270):
            for crop in (False, True):
                with self.subTest(rotation=rotation, crop=crop):
                    source = _source(self.root / "s.pdf", rotation=rotation, crop=crop)
                    before = source.read_bytes()
                    build_side_by_side_pdf(source, source, [(0, 0)], self.out)
                    for half in _halves(self.out):
                        self._assert_shown(half)
                    self.assertEqual(source.read_bytes(), before)
                    # 位置也对：两半（同一份文件）画出来一样。
                    with fitz.open(self.out) as doc:
                        pix = doc[0].get_pixmap()
                        width = int((pix.width - 18) / 2)
                        rows = [pix.samples[y * pix.stride: y * pix.stride + pix.width * pix.n]
                                for y in range(pix.height)]
                        left = b"".join(row[: (width - 2) * pix.n] for row in rows)
                        start = (pix.width - width) * pix.n
                        right = b"".join(row[start: start + (width - 2) * pix.n] for row in rows)
                        differing = sum(a != b for a, b in zip(left, right))
                        self.assertLess(differing, len(left) * 0.002)

    def test_fields_without_appearance_and_encrypted_files(self):
        cases = {
            "no appearance": {"strip_appearance": True},
            "encrypted": {"encryption": fitz.PDF_ENCRYPT_AES_256, "owner_pw": "owner", "user_pw": ""},
        }
        for label, options in cases.items():
            with self.subTest(label):
                source = _source(self.root / "s.pdf", **options)
                build_side_by_side_pdf(source, source, [(0, 0)], self.out)
                for half in _halves(self.out):
                    self._assert_shown(half)

    def test_mixed_orientation_pages(self):
        portrait = _source(self.root / "p.pdf")
        landscape = _source(self.root / "l.pdf", size=(400, 300))
        source = self.root / "s.pdf"
        with fitz.open(portrait) as doc, fitz.open(landscape) as other:
            doc.insert_pdf(other)
            doc.save(source)
        build_side_by_side_pdf(source, source, [(0, 0), (1, 1)], self.out)
        for index in (0, 1):
            for half in _halves(self.out, index):
                self.assertIn("FILLEDVALUE", half)

    def test_image_translated_page_is_not_covered_with_the_originals_again(self):
        source = _source(self.root / "s.pdf")
        image = self.root / "page.png"
        doc = pdfium.PdfDocument(str(source))
        doc[0].render(scale=2).to_pil().save(image)
        doc.close()
        translated = self.root / "t.pdf"
        out_doc = pdfium.PdfDocument.new()
        _append_pdf_image_page(pdfium, out_doc, image_path=image, page_width_pt=300, page_height_pt=400)
        out_doc.save(translated)
        out_doc.close()

        build_side_by_side_pdf(source, translated, [(0, 0)], self.out)

        left, right = _halves(self.out)
        self._assert_shown(left)
        self.assertNotIn("FILLEDVALUE", right)   # 右边只有那张翻译好的图
        self.assertNotIn("NOTEVALUE", right)

    def test_reflowed_page_keeps_source_positions_off_the_translation(self):
        source = _source(self.root / "s.pdf")
        translated = self.root / "t.pdf"
        doc = fitz.open()
        doc.new_page(width=300, height=400).insert_text((30, 40), "REFLOWED")
        doc.save(translated)
        unplaced: list[int] = []
        build_side_by_side_pdf(source, translated, [(0, 0)], self.out,
                               reflowed=reflowed_output_pages({1: (0, 1)}), unplaced=unplaced)
        left, right = _halves(self.out)
        self._assert_shown(left)
        self.assertNotIn("FILLEDVALUE", right)
        self.assertEqual(unplaced, [1])

    def test_pages_without_forms_or_notes_get_no_extra_layer(self):
        source = self.root / "s.pdf"
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 100), "PLAIN")
        page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(0, 0, 50, 50), "uri": "https://example.com"})
        doc.save(source)
        build_side_by_side_pdf(source, source, [(0, 0)], self.out)
        with fitz.open(self.out) as result:
            self.assertEqual(len(result[0].get_xobjects()), 2)


class ImagePageFieldTests(unittest.TestCase):
    """送给图像模型的页图带表单里填的内容。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _plain(self, path: Path):
        doc = pdfium.PdfDocument(str(path))
        try:
            return doc[0].render(scale=2, rev_byteorder=True).to_pil().copy()
        finally:
            doc.close()

    def _field_ink(self, image, top: int) -> bool:
        return image.crop((62, top * 2 + 2, 398, top * 2 + 40)).convert("L").getextrema()[0] < 128

    def test_filled_values_are_drawn_and_unshown_fields_are_not(self):
        for label, options in (("plain", {}), ("no appearance", {"strip_appearance": True})):
            with self.subTest(label):
                source = _source(self.root / "s.pdf", **options)
                self.assertFalse(self._field_ink(self._plain(source), 60))   # 原来的渲染：填的内容没有
                image = _render_form_fields(str(source), "", 0, 2)
                self.assertTrue(self._field_ink(image, 60))
                for top in (90, 120, 150):
                    self.assertFalse(self._field_ink(image, top), top)

    def test_pages_without_fields_render_as_before(self):
        source = self.root / "s.pdf"
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 100), "PLAIN")
        page.add_freetext_annot(fitz.Rect(72, 120, 300, 150), "NOTE")
        doc.save(source)
        self.assertIsNone(_render_form_fields(str(source), "", 0, 2))


@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class BilingualTaskAnnotationTests(unittest.TestCase):
    def test_task_output_shows_form_values_and_notes_on_both_sides(self):
        write = inplace._write_pdf

        def write_with_form(path, *args, **kwargs):
            write(path, *args, **kwargs)
            with fitz.open(path) as doc:
                _add_form_and_notes(doc[0])
                doc.saveIncr()

        with patch.object(inplace, "_write_pdf", write_with_form):
            _runner, record, _client = inplace.InplaceTaskTests._run(
                self, route="inplace", sizes=[inplace.A4], text=[True],
                extra={"generate_bilingual_pdf": True},
            )

        self.assertTrue(record.bilingual_pdf_path, "双语对照版没有生成")
        left, right = _halves(Path(record.bilingual_pdf_path))
        for half in (left, right):
            self.assertIn("FILLEDVALUE", half)
            self.assertIn("NOTEVALUE", half)
            for value in UNSHOWN:
                self.assertNotIn(value, half)


if __name__ == "__main__":
    unittest.main()
