"""截图（文字识别后原位替换译好的）重新生成一次：原来那份要留作「上一版」，能换回来。样例都是编的。"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_vector import InplaceHooks
from core.model_roles import SOURCE_INDEPENDENT
from settings import AppSettings, PdfSettings
from tests.test_pdf_image_translation import _png_bytes, _RecordingImageClient
from tests.test_pdf_screenshot import _reader, _screenshot, _translate


def test_a_redrawn_screenshot_can_go_back_to_the_previous_version(tmp_path: Path) -> None:
    boxes = _screenshot(tmp_path / "chat.png")
    settings = AppSettings(target_lang="zh")
    settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": "auto", "review_level": "off"})
    role = settings.image_model_role
    role.source_role, role.cloud_provider = SOURCE_INDEPENDENT, "custom_openai"
    role.cloud_model, role.cloud_base_url = "image-model", "https://images.example/v1"
    hooks = InplaceHooks(translate=_translate, profile=None, tesseract=None, tesseract_languages=None,
                         ocr_reader=_reader(boxes, 1000), source_lang="fr", ocr_wanted=True)
    client = _RecordingImageClient(_png_bytes(1000, 900))
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=tmp_path / "chat.png", name="chat.png", size_kb=1.0, page_count=1, source_type="image")],
        settings, source_root=tmp_path, image_client=client, task_logger_enabled=False, inplace_hooks=hooks)
    with patch("core.model_roles.get_key", return_value="secret"):
        runner._run()
        record = runner._prepared_files[0].record
        first = Path(record.translated_image_path).read_bytes()
        assert client.calls == []
        runner.rerun_page(relative_path="chat.png", page_number=1)
        deadline = time.monotonic() + 20
        while runner.page_rerun_state()["active"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert runner.page_rerun_state()["error"] == "" and len(client.calls) == 1
        assert Path(record.translated_image_path).read_bytes() != first
        runner.restore_previous_page(relative_path="chat.png", page_number=1)
    assert Path(record.translated_image_path).read_bytes() == first
