"""横放的扫描页扶正后翻译，输出里转回原来的方向；接着翻沿用这一页时也一样。样例都是编的。"""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pypdfium2 as pdfium
from PIL import Image, ImageDraw

from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner
from tests.test_pdf_review_levels import _Reviews
from tests.test_pdf_version_choice import PASSED, _task


class _TitleOnTop:
    """和原图一样大的译图，顶上四分之一是黑的；``fail`` 里的页画不出来。"""

    def __init__(self, *fail: int) -> None:
        self.fail, self.pages = set(fail), []

    def generate_page(self, **kwargs):
        number = int(Path(kwargs["source_image_path"]).stem.removeprefix("page_"))
        self.pages.append(number)
        if number in self.fail:
            raise RuntimeError("HTTP 500")
        with Image.open(kwargs["source_image_path"]) as source:
            width, height = source.size
        image = Image.new("RGB", (width, height), "white")
        ImageDraw.Draw(image).rectangle((0, 0, width, height // 4), fill="black")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()


def _dark_sides(runner) -> list[str]:
    document = pdfium.PdfDocument(runner._prepared_files[0].record.translated_pdf_path)
    try:
        image = document[0].render(scale=1).to_pil().convert("L")
    finally:
        document.close()
    width, height = image.size
    sides = {"top": (width // 2, height // 10), "left": (width // 10, height // 2), "right": (width * 9 // 10, height // 2)}
    return [name for name, point in sides.items() if image.getpixel(point) < 100]


def test_a_reused_sideways_scan_is_turned_back_too(tmp_path: Path) -> None:
    sideways, upright = (Image.new("RGB", (1200, 1600), shade) for shade in ((200, 200, 200), "white"))
    sideways.save(tmp_path / "source.pdf", format="PDF", resolution=200.0, save_all=True, append_images=[upright])
    turned = lambda _self, image: 90 if image.getpixel((30, 30))[0] < 240 else 0  # noqa: E731
    with patch("core.model_roles.get_key", return_value="secret"), \
            patch.object(PdfImageTranslationRunner, "_detect_scan_page_rotation", turned):
        first = _task(tmp_path, _TitleOnTop(2), _Reviews(PASSED), pages=2)
        first._run()
        assert _dark_sides(first) == ["right"]
        images = _TitleOnTop()
        again = _task(tmp_path, images, _Reviews(PASSED), pages=2, resume_output_dir=Path(first._finished_output_dir))
        again._run()
    assert images.pages == [2]  # page 1 is reused
    assert _dark_sides(again) == ["right"]
