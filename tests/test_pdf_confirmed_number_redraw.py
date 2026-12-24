"""按用户确认过的数字重画的页：数字仍在本机核对和贴回，不受审核档位影响。文字全是编的，不调用模型。"""
from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from core.api_scheduler import WeightedApiScheduler
from core.formats.pdf.pdf_image_number_guard import PDF_QC_NUMBER_MISMATCH, PageTextCheckContext
from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner, PdfPageRecord
from core.formats.pdf.pdf_vector import InplaceHooks
from settings import AppSettings
from tests.test_pdf_review_levels import _Reviews

SIZE = (1000, 1400)
RIGHT, WRONG = "8100012", "810001"


def _picture(size: tuple[int, int], shade: int, number_box: tuple[int, int, int, int] | None = None) -> bytes:
    image = Image.new("RGB", size, (shade, shade, shade))
    draw = ImageDraw.Draw(image)
    for y in range(int(size[1] * 0.55), int(size[1] * 0.9), 40):
        draw.rectangle([60, y, size[0] - 60, y + 8], fill=(40, 40, 40))
    if number_box:
        draw.rectangle(number_box, fill=(20, 20, 20))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


class _Images:
    def __init__(self, image: bytes) -> None:
        self.image, self.feedback = image, []

    def generate_page(self, **kwargs):
        self.feedback.append(kwargs.get("review_feedback"))
        return self.image


def _redraw(tmp_path: Path, *, level: str = "off", drawn: bytes, top: float = 240.0, pasted_reads: str = RIGHT,
            reviews: _Reviews | None = None):
    """``top``：译图上那一行的位置；贴上原图的数字以后（出现深色墨迹）本机读出 ``pasted_reads``。"""
    source = tmp_path / "source.png"
    source.write_bytes(_picture(SIZE, 250, (280, 244, 476, 271)))
    source_rows = [{"source_text": f"Order No: {RIGHT}", "display_box": [100.0, 240.0, 480.0, 275.0]}]

    def ocr(gray, _progress=None, **_kwargs):
        sx, sy = gray.size[0] / SIZE[0], gray.size[1] / SIZE[1]
        rows = source_rows
        if gray.getpixel((int(20 * sx), int(700 * sy))) < 245:
            ink = gray.crop((int(260 * sx), int((top + 2) * sy), int(460 * sx), int((top + 33) * sy))).getextrema()[0]
            rows = [{"source_text": f"订单编号：{pasted_reads if ink < 140 else WRONG}",
                     "display_box": [100.0, top, 460.0, top + 35]}]
        return [{**row, "display_box": [v * (sx, sy)[i % 2] for i, v in enumerate(row["display_box"])]} for row in rows]

    settings = AppSettings(target_lang="zh")
    settings.pdf.target_lang = "zh"
    settings.pdf.review_level = level  # type: ignore[assignment]
    images, reviews = _Images(drawn), reviews or _Reviews()
    pdf = str(tmp_path / "source.pdf")
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=Path(pdf), name="source", size_kb=1.0, page_count=1)], settings, source_root=tmp_path,
        image_client=images, review_client=reviews, task_logger_enabled=False,
        page_text_hooks=InplaceHooks(translate=lambda _texts, _prompt, **_: {}, ocr_reader=ocr),
    )
    runner._page_text_cache[(pdf, 1)] = [(f"Order No: {RIGHT}", f"订单编号：{RIGHT}")]
    runner._page_text_contexts[(pdf, 1)] = PageTextCheckContext(
        source_texts=[f"Order No: {RIGHT}"], approved_targets=[f"订单编号：{RIGHT}"], source_boxes=source_rows,
        source_box_page_size=SIZE, has_ocr_source=True,
    )
    kept: list[object] = []
    runner._number_redraw = SimpleNamespace(  # type: ignore[assignment]
        snapshot={"page": 1, "items": [{"box": [0.28, 0.17, 0.48, 0.2], "choice": {"kind": "value", "value": RIGHT}}]},
        has_image=lambda: False, keep_image=kept.append, discard_image=lambda: kept.append("discarded"),
    )
    config = SimpleNamespace(model="image-model", provider="custom_openai", base_url="")
    with patch("core.model_roles.get_key", return_value="secret"):
        page = runner._generate_page_attempts(
            PdfPageRecord(page_number=1, source_image_path=str(source), source_width_px=SIZE[0], source_height_px=SIZE[1],
                          page_width_pt=595.0, page_height_pt=842.0),
            1, tmp_path / "pages", tmp_path / "candidates", 3, WeightedApiScheduler(1), WeightedApiScheduler(1),
            config, config, page_source=pdf,
        )
    return page, images, reviews, kept


@pytest.mark.parametrize("level", ["off", "standard", "strict"])
def test_a_wrong_number_is_pasted_from_the_source_and_one_picture_is_paid(tmp_path: Path, level: str) -> None:
    page, images, reviews, kept = _redraw(tmp_path, level=level, drawn=_picture(SIZE, 236), reviews=_Reviews('{"pass": true, "issues": []}'))
    assert reviews.levels == ([] if level == "off" else [level])
    assert len(images.feedback) == 1 and RIGHT in images.feedback[0]
    assert page.status == "success" and not page.quality_flags and not page.ocr_patch_review_items
    with Image.open(page.translated_image_path) as image:
        assert image.convert("L").crop((260, 242, 460, 273)).getextrema()[0] < 140
    assert kept == [images.image]


def test_a_number_that_stays_wrong_is_marked(tmp_path: Path) -> None:
    page, _images, _reviews, kept = _redraw(tmp_path, drawn=_picture(SIZE, 236), pasted_reads=WRONG)
    assert page.status == "success" and PDF_QC_NUMBER_MISMATCH in page.quality_flags
    assert page.ocr_patch_review_items and "discarded" not in kept


def test_a_square_picture_gets_its_shape_back_and_the_number_pasted(tmp_path: Path) -> None:
    page, images, _reviews, _kept = _redraw(tmp_path, drawn=_picture((800, 800), 236), top=340.0)
    assert len(images.feedback) == 1 and page.status == "emergency_normalized"
    with Image.open(page.translated_image_path) as image:
        assert image.size == SIZE and image.convert("L").crop((260, 342, 460, 373)).getextrema()[0] < 140
