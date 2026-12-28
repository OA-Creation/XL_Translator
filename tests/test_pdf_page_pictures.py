"""没有页图的页：看的时候现转一张；框画在同一个位置。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from core.formats.pdf import pdf_component, pdf_page_pictures as pictures
from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
from core.formats.pdf.pdf_page_checks import check_entry
from core.formats.pdf.pdf_page_snapshot import restored_page_image_path, restored_pdf_page_review


def _pdf(path: Path, colors: list[tuple[float, float, float]], size: tuple[float, float] = (300, 200)) -> Path:
    fitz = pdf_component.require_fitz()
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as document:
        for color in colors:
            page = document.new_page(width=size[0], height=size[1])
            page.draw_rect(page.rect, color=color, fill=color)
        document.save(str(path))
    return path


def _color(path: Path | None) -> tuple[int, ...]:
    assert path is not None
    with Image.open(path) as image:
        return image.convert("RGB").getpixel((image.width // 2, image.height // 2))


RED, GREEN, BLUE = (1, 0, 0), (0, 1, 0), (0, 0, 1)


@unittest.skipUnless(pdf_component.is_available(), "needs PyMuPDF")
class PagePictureTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pictures._available.cache_clear()
        self.addCleanup(pictures._available.cache_clear)
        self.run = Path(folder.name) / "run"
        self.folder = self.run / "_pdf_pages" / "source_pages" / "report"
        source = _pdf(self.run / "report.pdf", [RED, GREEN, BLUE])
        self.record = PdfFileRecord(name="report.pdf", source_path="", relative_path="report.pdf", source_type="pdf",
                                    source_copy_path=str(source), page_count=3)

    def page(self, number: int = 1, **values) -> PdfPageRecord:
        page = PdfPageRecord(page_number=number, source_image_path="", skipped_oversize=True,
                             page_width_pt=300, page_height_pt=200, **values)
        self.record.pages.append(page)
        return page

    def picture(self, page: PdfPageRecord, *, source: bool = False) -> Path | None:
        return pictures.page_picture(self.record, page, source=source, pictures=self.folder)

    def test_in_place_page_shows_both_sides_and_follows_a_changed_file(self) -> None:
        made = _pdf(self.run / "inplace" / "p2.pdf", [BLUE])
        page = self.page(2, inplace_requested=True, inplace_status="done", inplace_pdf_path=str(made))
        self.assertEqual(_color(self.picture(page, source=True)), (0, 255, 0))
        first = self.picture(page)
        self.assertEqual(_color(first), (0, 0, 255))
        self.assertEqual(self.picture(page), first)
        _pdf(made, [RED])
        os.utime(made, ns=(1, 1))
        self.assertEqual(_color(self.picture(page)), (255, 0, 0))
        self.assertEqual(len(list(first.parent.glob("*_translated_*"))), 1)

    def test_page_still_waiting_has_no_translated_picture(self) -> None:
        page = self.page(inplace_requested=True)
        self.assertEqual(pictures.picture_entry(self.record, page, inside=self.run),
                         {"has_source_image": True, "has_translated_image": False, "nearest_page": False})
        page.inplace_status = "kept_original"
        self.assertEqual(_color(self.picture(page)), (255, 0, 0))

    def test_reflowed_pages_say_when_the_page_count_changed(self) -> None:
        made = _pdf(self.run / "word" / "s.pdf", [BLUE, GREEN])
        self.record.word_segments = [{"segment": 1, "first_page": 1, "last_page": 3, "status": "done", "pdf_path": str(made)}]
        found = []
        for number in (1, 2, 3):
            page = self.page(number, word_requested=True, word_status="done", word_segment=1)
            found.append(pictures.picture_source(self.record, page, source=False, inside=self.run)[1:])
        self.assertEqual(found, [(0, True), (0, True), (1, True)])

    def test_broken_missing_or_outside_file_is_no_picture(self) -> None:
        broken = self.run / "bad.pdf"
        broken.write_bytes(b"not a pdf")
        page = self.page(inplace_status="done", inplace_pdf_path=str(broken))
        self.assertIsNone(self.picture(page))
        page.inplace_pdf_path = str(_pdf(self.run.parent / "outside.pdf", [RED]))
        self.assertIsNone(self.picture(page))
        self.record.word_segments = ["?"]
        self.assertIsNone(self.picture(self.page(word_status="done")))
        pictures._available.cache_clear()
        with mock.patch.object(pdf_component, "is_available", return_value=False):
            self.assertIsNone(self.picture(page, source=True))

    def test_box_lands_on_the_same_place_of_a_page_too_big_for_full_size(self) -> None:
        made = _pdf(self.run / "big.pdf", [RED], size=(1800, 1200))
        page = self.page(inplace_status="done", inplace_pdf_path=str(made),
                         inplace_review_items=[{"text": "A", "reason": "r", "box_px": [100, 100, 200, 200]}])
        entry = check_entry(page)
        self.assertEqual(entry["box_space"], [5000.0, 3333.3])
        self.assertEqual(entry["doubts"][0]["box"], [100, 100, 200, 200])
        self.assertEqual(entry["doubts"][0]["source_box"], [100, 100, 200, 200])
        with Image.open(self.picture(page)) as image:
            self.assertLessEqual(max(image.size), 3401)
            self.assertAlmostEqual(image.width / image.height, 1.5, places=2)

    def test_box_space_counts_the_user_unit_and_survives_a_broken_manifest(self) -> None:
        made = _pdf(self.run / "unit.pdf", [RED])
        fitz = pdf_component.require_fitz()
        with fitz.open(str(made)) as document:
            document.xref_set_key(document.page_xref(0), "UserUnit", "2")
            document.save(str(self.run / "unit2.pdf"))
        page = self.page(inplace_status="done", inplace_pdf_path=str(self.run / "unit2.pdf"),
                         inplace_review_items=[{"text": "A", "reason": "r", "box_px": [900, 500, 1000, 600]}])
        page.page_width_pt = None
        self.assertEqual(check_entry(page)["box_space"], [1666.7, 1111.1])
        with Image.open(self.picture(page)) as image:
            self.assertAlmostEqual(image.width, 1667, delta=2)
        page.inplace_pdf_path = str(self.run / "gone.pdf")
        self.assertIsNone(check_entry(page)["box_space"])
        self.assertIsNone(check_entry(page)["doubts"][0]["box"])

    def test_finished_task_shows_the_pictures_after_a_restart(self) -> None:
        made = _pdf(self.run / "inplace" / "p1.pdf", [BLUE])
        manifest = self.run / "pdf_translation_manifest.json"
        manifest.write_text(json.dumps({"files": [{
            "name": "report.pdf", "relative_path": "report.pdf", "source_type": "pdf", "page_count": 1,
            "source_copy_path": self.record.source_copy_path,
            "pages": [{"page_number": 1, "skipped_oversize": True, "inplace_requested": True, "inplace_status": "done",
                       "inplace_pdf_path": str(made), "page_width_pt": 300, "page_height_pt": 200}]}]}), encoding="utf-8")
        task = {"surface": "pdf", "result": {"manifest_path": str(manifest)}}
        row = restored_pdf_page_review(task)["files"][0]["pages"][0]
        self.assertTrue(row["has_source_image"] and row["has_translated_image"])
        found = restored_page_image_path(task, relative_path="report.pdf", page_number=1, kind="translated")
        self.assertEqual(_color(found), (0, 0, 255))


if __name__ == "__main__":
    unittest.main()
