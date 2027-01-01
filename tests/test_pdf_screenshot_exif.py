"""横着存、靠 EXIF 方向转正的截图：改一条译文再写回，图还是正的，译文还在原处。样例都是编的。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image, ImageChops

from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_vector import InplaceHooks, find_cjk_font
from core.formats.pdf.review_edit import pdf_ledger, pdf_rewrite
from core.model_roles import SOURCE_INDEPENDENT
from core.review_edit import store
from settings import AppSettings, PdfSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_review_edit_pdf_ledger import _fake_ocr_reader, _make_screenshot_image

pytest.importorskip("fitz")
ZH = {"Les semelles sont coulées": "基础底板已浇筑", "Plan de coffrage niveau 2": "2层模板图"}


class ScreenshotExifRewriteTests(IsolatedAppDataTestCase):
    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
    def test_an_edited_line_goes_back_onto_the_upright_picture(self) -> None:
        outputs = [self._edited(sideways) for sideways in (False, True)]
        self.assertEqual(outputs[0].size, outputs[1].size)
        self.assertIsNone(ImageChops.difference(*outputs).getbbox())

    def _edited(self, sideways: bool) -> Image.Image:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        shot = root / "shot.png"
        boxes = _make_screenshot_image(shot)
        if sideways:
            exif = Image.Exif()
            exif[0x0112] = 6
            with Image.open(shot) as upright:
                stored = upright.rotate(90, expand=True)
            stored.save(shot, exif=exif)
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate(
            {"target_lang": "zh", "translation_route": "auto", "review_level": "off"})
        role = settings.image_model_role
        role.source_role, role.cloud_provider = SOURCE_INDEPENDENT, "custom_openai"
        role.cloud_model, role.cloud_base_url = "image-model", "https://images.example/v1"
        hooks = InplaceHooks(
            translate=lambda texts, _prompt, **_kw: {text: ZH.get(text, text) for text in texts}, profile=None, tesseract=None,
            tesseract_languages=None, ocr_reader=_fake_ocr_reader(boxes, 900), source_lang="fr", ocr_wanted=True)
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=shot, name="shot.png", size_kb=1.0, page_count=1, source_type="image")],
            settings, source_root=root, task_logger_enabled=False, inplace_hooks=hooks)
        with patch("core.model_roles.get_key", return_value="secret"):
            runner._run()
        output = Path(runner._prepared_files[0].record.translated_image_path)
        task_id = f"exif-{int(sideways)}"
        pdf_ledger.save(runner, task_id=task_id, state="completed", result={"output_dir": str(output.parent)})
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        entry = ledger["files"][0]
        row = next(item for item in entry["rows"] if item["source"] == "Les semelles sont coulées")
        store.save_edits(task_id, {entry["key"]: {row["key"]: "独立基础浇筑完成"}})
        self.assertEqual(pdf_rewrite.rewrite(task_id).written, [output.name])
        with Image.open(output) as image:
            return image.convert("RGB")
