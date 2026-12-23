"""双语对照版：填进表单的内容和批注两边都看得见（原先两边一起丢，不提示）。"""
from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from core.formats.pdf import pdf_annot_overlay, pdf_layers
from core.formats.pdf.pdf_annot_overlay import AnnotationGaps, AnnotationOverlays
from core.formats.pdf.pdf_bilingual import build_side_by_side_pdf
from core.formats.pdf.pdf_component import PdfComponentMissing
from core.formats.pdf.pdf_image_translation import _append_page_picture

fitz = pytest.importorskip("fitz")
pdfium = pytest.importorskip("pypdfium2")

# 不打印的在屏幕上看得见，照样要画；隐藏的、屏幕上不显示的不画。
SHOWN = ("FILLEDVALUE", "NOTEVALUE", "NOPRINTFIELD", "NOPRINTNOTE")
UNSHOWN = ("HIDDENFIELD", "NOVIEWFIELD", "HIDDENNOTE")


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
        doc.xref_set_key([item.xref for item in page.widgets() if item.field_name == name][0], "F", str(flags))
    for value, top, flags in (("NOTEVALUE", 190, 4), ("HIDDENNOTE", 220, 6), ("NOPRINTNOTE", 250, 0)):
        annot = page.add_freetext_annot(fitz.Rect(30, top, 200, top + 22), value, fontsize=12)
        annot.set_flags(flags)
        annot.update()


def _source(path: Path, *, rotation: int = 0, size=(300, 400), crop: bool = False,
            strip_appearance: bool = False, shared_appearance: bool = False, **save) -> Path:
    doc = fitz.open()
    page = doc.new_page(width=size[0], height=size[1])
    page.insert_text((30, 40), "BODY", fontsize=14)
    _add_form_and_notes(page)
    if strip_appearance:
        for widget in page.widgets():
            doc.xref_set_key(widget.xref, "AP", "null")
        doc.xref_set_key(doc.pdf_catalog(), "AcroForm/NeedAppearances", "true")
    if shared_appearance:   # /AP 写成引用另一个对象
        for xref, *_rest in page.annot_xrefs():
            shared = doc.get_new_xref()
            doc.update_object(shared, doc.xref_get_key(xref, "AP")[1])
            doc.xref_set_key(xref, "AP", f"{shared} 0 R")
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
        self.gaps = AnnotationGaps()

    def _build(self, source: Path, translated: Path, pairs=((0, 0),)) -> tuple[list[int], list[int]]:
        self.gaps = AnnotationGaps()
        build_side_by_side_pdf(source, translated, list(pairs), self.out, gaps=self.gaps)
        return self.gaps.left_only, self.gaps.missing

    def _inked(self, area, index: int = 0) -> list[bool]:
        with fitz.open(self.out) as doc:
            return [min(doc[index].get_pixmap(clip=area + (x, 0, x, 0), colorspace=fitz.csGRAY).samples) < 250
                    for x in (0, 318)]   # 页宽 300，中间隔 18

    def _image_translation(self, source: Path) -> Path:
        with closing(pdfium.PdfDocument(str(source))) as doc, closing(pdfium.PdfDocument.new()) as result:
            _append_page_picture(doc[0], result)
            result.save(self.root / "t.pdf")
        return self.root / "t.pdf"

    def _assert_shown(self, text: str, *, shown=SHOWN):
        for value in shown:
            self.assertEqual(text.count(value), 1, f"{value}: {text!r}")
        self.assertFalse([value for value in UNSHOWN if value in text])

    def _assert_both_sides(self, source: Path) -> None:
        self.assertEqual(self._build(source, source), ([], []))
        for half in _halves(self.out):
            self._assert_shown(half)

    def test_both_halves_show_what_the_source_shows_on_every_rotation(self):
        for rotation in (0, 90, 180, 270):
            for crop in (False, True):
                with self.subTest(rotation=rotation, crop=crop):
                    source = _source(self.root / "s.pdf", rotation=rotation, crop=crop)
                    before = source.read_bytes()
                    self._assert_both_sides(source)
                    self.assertEqual(source.read_bytes(), before)
                    # 位置也对：两半（同一份文件）画出来一样。
                    with fitz.open(self.out) as doc:
                        width, height = (doc[0].rect.width - 18) / 2 - 2, doc[0].rect.height
                        left, right = (doc[0].get_pixmap(clip=fitz.Rect(x, 0, x + width, height)).samples
                                       for x in (0, width + 20))
                    differing = sum(a != b for a, b in zip(left, right, strict=True))
                    self.assertLess(differing, len(left) * 0.002)

    def test_fields_without_appearance_and_encrypted_files(self):
        encrypted = {"encryption": fitz.PDF_ENCRYPT_AES_256, "owner_pw": "owner", "user_pw": ""}
        for options in ({"strip_appearance": True}, {"shared_appearance": True}, encrypted):
            with self.subTest(options):
                self._assert_both_sides(_source(self.root / "s.pdf", **options))

    def test_image_translated_page_is_not_covered_and_missing_fields_are_reported(self):
        source = _source(self.root / "s.pdf")
        self.assertEqual(self._build(source, self._image_translation(source)), ([1], []))
        left, right = _halves(self.out)
        self._assert_shown(left)
        self.assertFalse([value for value in SHOWN if value in right])   # 右边只有那张翻译好的图
        with fitz.open() as doc:   # 只有批注：图里已经有了，不用提示
            doc.new_page(width=300, height=400).add_freetext_annot(fitz.Rect(30, 60, 200, 82), "NOTEVALUE")
            doc.save(source)
        self.assertEqual(self._build(source, self._image_translation(source)), ([], []))

    def test_pages_laid_out_again_get_nothing_at_a_guessed_place_and_are_reported(self):
        source, translated = _source(self.root / "s.pdf"), self.root / "t.pdf"
        with fitz.open(source) as doc, fitz.open(source) as again:
            doc.insert_pdf(again)
            doc.saveIncr()
        with fitz.open() as doc:
            page = doc.new_page(width=300, height=400)
            page.insert_text((30, 40), "REFLOWED")
            page.add_freetext_annot(fitz.Rect(90, 300, 200, 320), "USERNOTE")   # 用户后来自己加的
            doc.save(translated)
        self.assertEqual(self._build(source, translated, [(0, 0), (1, None)]), ([1, 2], []))   # 第 2 页没有译文页
        for index in (0, 1):
            left, right = _halves(self.out, index)
            self._assert_shown(left)
            self.assertFalse([value for value in SHOWN if value in right])
        self.assertIn("第 1、2 页", self.gaps.notes()[0])

    def test_marks_without_a_stored_appearance(self):
        source, area = self.root / "s.pdf", fitz.Rect(30, 100, 150, 140)
        for kind, arguments, drawable in (
            ("highlight", [area], True), ("underline", [area], True), ("rect", [area], True),
            ("ink", [[[(30, 100), (60, 130), (90, 100)]]], True), ("text", [(30, 100), "x"], True),
            ("freetext", [area, "x"], False), ("stamp", [area], False),
        ):
            with self.subTest(kind), fitz.open() as doc:
                annot = getattr(doc.new_page(width=300, height=400), f"add_{kind}_annot")(*arguments)
                doc.xref_set_key(annot.xref, "AP", "null")
                doc.save(source)
                self.assertEqual(self._build(source, source), ([], [] if drawable else [1]))
                self.assertEqual(self._inked(fitz.Rect(20, 80, 160, 150)), [drawable] * 2)

    def _layered(self, place: str, *, on: bool = False) -> Path:
        """第 1 页正文、第 2 页批注（``place``：批注上、它的样子上、样子里的一段上）挂在同一个图层上。"""
        source = self.root / "s.pdf"
        with fitz.open() as doc:
            layer = doc.add_ocg("layer", on=on)
            doc.new_page(width=300, height=400).insert_text((30, 60), "CLOSED", oc=layer)
            annot = doc.new_page(width=300, height=400).add_freetext_annot(fitz.Rect(30, 60, 200, 82), "SECRET")
            drawing = int(doc.xref_get_key(annot.xref, "AP/N")[1].split()[0])
            if place == "part":
                doc.xref_set_key(drawing, "Resources/Properties", f"<</L {layer} 0 R>>")
                doc.update_stream(drawing, b"/OC /L BDC " + doc.xref_stream(drawing) + b" EMC")
            else:
                doc.xref_set_key(annot.xref if place == "annotation" else drawing, "OC", f"{layer} 0 R")
            doc.save(source)
        return source

    def _build_as_a_task_does(self, source: Path) -> None:
        self.gaps = AnnotationGaps()
        with pdf_layers.marked_source(source, _append_page_picture) as (marked, _closed):
            build_side_by_side_pdf(marked, source, [(0, 0), (1, 1)], self.out, gaps=self.gaps, original=source,
                                   replace=pdf_layers.restore_then(os.replace))

    def test_marks_on_a_layer_follow_the_layer(self):
        for place in ("annotation", "appearance", "part"):
            for on in (False, True):
                with self.subTest(place, on=on):
                    self._build_as_a_task_does(self._layered(place, on=on))
                    drawn = on and place != "annotation"   # 批注自己挂在图层上的：开着也不画，要说
                    self.assertEqual(self._inked(fitz.Rect(20, 50, 210, 90), 1), [drawn] * 2)
                    self.assertEqual(self.gaps, AnnotationGaps(missing=[2] if place == "annotation" else []))

    def test_without_the_component_a_file_with_layers_gets_no_marks_and_one_note(self):
        missing = PdfComponentMissing("not installed")
        with (patch.object(pdf_layers, "require_fitz", side_effect=missing),
              patch.object(pdf_annot_overlay, "require_fitz", side_effect=missing)):
            for place in ("annotation", "appearance", "part"):
                with self.subTest(place):
                    self._build_as_a_task_does(self._layered(place))
                    self.assertEqual(self._inked(fitz.Rect(20, 50, 210, 90), 1), [False] * 2)
                    self.assertEqual(self.gaps, AnnotationGaps(withheld=True))
                    self.assertEqual(len(self.gaps.notes()), 1)
            source = self._layered("part")
            with fitz.open(source) as doc:   # 有图层，没有表单和批注：没什么可说的
                doc[1].delete_annot(next(doc[1].annots()))
                doc.saveIncr()
            self._build_as_a_task_does(source)
            self.assertEqual(self.gaps, AnnotationGaps())
            self._assert_both_sides(_source(self.root / "plain.pdf"))   # 没有图层：照样画

    def test_a_page_whose_marks_cannot_be_drawn_is_still_there_and_reported(self):
        source = _source(self.root / "s.pdf")
        with patch.object(AnnotationOverlays, "layer", side_effect=RuntimeError("broken")):
            self.assertEqual(self._build(source, source), ([], [1]))
        self.assertIn("BODY", _halves(self.out)[1])
        self.assertIn("没能画出来", self.gaps.notes()[0])
        with fitz.open(source) as doc:   # 批注列表里有坏引用：pdfium 拷页会整个丢掉
            annots = doc.xref_get_key(doc[0].xref, "Annots")[1]
            doc.xref_set_key(doc[0].xref, "Annots", annots[:-1] + " 999 0 R]")
            doc.saveIncr()
        self.assertEqual(self._build(source, source), ([], [1]))

    def test_pages_without_forms_or_notes_get_no_extra_layer(self):
        source = self.root / "s.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(0, 0, 50, 50), "uri": "https://a.com"})
            doc.save(source)
        self._build(source, source)
        with fitz.open(self.out) as result:
            self.assertEqual(len(result[0].get_xobjects()), 2)

    def test_a_lone_field_is_on_both_halves_or_reported(self):
        """只有一个表单框：值画得出就两边都有，画不出就要说；空框、没勾的、看不见的签名不报。"""
        source = self.root / "s.pdf"
        text, check, sign = (fitz.PDF_WIDGET_TYPE_TEXT, fitz.PDF_WIDGET_TYPE_CHECKBOX, fitz.PDF_WIDGET_TYPE_SIGNATURE)
        for label, kind, value, keys, inked, missing in (
            ("no appearance", text, "VAL", {"AP": "null"}, True, []),
            ("empty appearance", text, "VAL", {"AP": "<<>>"}, False, [1]),
            ("appearance without the value", text, "", {"V": "(VAL)"}, False, [1]),
            ("flagged unseen", text, "VAL", {"F": "5"}, True, []),   # 这个标志只管不认识的种类
            ("empty box", text, "", {"AP": "null"}, False, []),
            ("ticked", check, True, {"AP": "null"}, True, []),
            ("ticked, state unknown", check, True, {"AS": "null"}, False, [1]),
            ("not ticked", check, False, {"AP": "null", "V": "/Off"}, False, []),
            ("unseen signature", sign, None, {"AP": "null", "V": "<</Type/Sig>>"}, False, []),
        ):
            with self.subTest(label), fitz.open() as doc:
                page, widget = doc.new_page(width=300, height=400), fitz.Widget()
                widget.field_type, widget.field_name, widget.field_value = kind, "a", value
                widget.rect = fitz.Rect(30, 60, 200, 82)
                page.add_widget(widget)
                for key, new in keys.items():
                    doc.xref_set_key(next(page.widgets()).xref, key, new)
                doc.save(source)
                self.assertEqual(self._build(source, source), ([], missing))
                self.assertEqual(self._inked(fitz.Rect(30, 58, 200, 84)), [inked] * 2)

    def test_a_page_turned_or_cropped_since_gets_nothing_at_the_old_place(self):
        source, translated = _source(self.root / "s.pdf"), self.root / "t.pdf"
        for change in (lambda page: page.set_rotation(90), lambda page: page.set_cropbox(fitz.Rect(0, 50, 300, 400))):
            with fitz.open(source) as doc:
                change(doc[0])
                doc.save(translated)
            self.assertEqual(self._build(source, translated), ([1], []))
