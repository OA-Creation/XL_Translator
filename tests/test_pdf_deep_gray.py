"""16 位灰度图送模型前不能被截成全白。样本都是现画的。"""

from pathlib import Path

import pytest
from PIL import Image

from core.formats.pdf.deep_gray import to_8bit_gray
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner, _to_white_rgb
from core.formats.pdf.pdf_screenshot import looks_like_screenshot, wrap_image_as_pdf


def _stripes(mode: str, values: list) -> Image.Image:
    """每个值一条 10 像素宽的竖条。不用 paste 填色：它对 I;16 只写低 8 位。"""
    image = Image.new(mode, (len(values) * 10, 10))
    image.putdata([value for _row in range(10) for value in values for _x in range(10)])
    return image


def _levels(image: Image.Image, count: int) -> list:
    return [image.getpixel((index * 10 + 5, 5)) for index in range(count)]


@pytest.mark.parametrize(
    ("mode", "values", "expected"),
    [
        ("I;16", [0, 20000, 40000, 65535], [0, 78, 156, 255]),
        ("I;16B", [0, 20000, 40000, 65535], [0, 78, 156, 255]),
        ("I", [-5, 20000, 40000, 65535], [0, 78, 156, 255]),
        ("I", [0, 1 << 20, 1 << 21], [0, 128, 255]),
        ("F", [0.0, 0.25, 1.0], [0, 64, 255]),
        ("F", [0.0, 100.0, 255.0], [0, 100, 255]),
        # 只用到低位：10、12、14 位数据存在 16 位里
        ("I;16", [0, 512, 1023], [0, 128, 255]),
        ("I;16", [0, 2048, 4000], [0, 128, 249]),
        ("I;16", [0, 8192, 16000], [0, 128, 249]),
        # 值本来就在 8 位以内的，照旧
        ("I;16", [0, 100, 255], [0, 100, 255]),
    ],
)
def test_deep_gray_is_scaled_not_clipped(mode, values, expected):
    result = _to_white_rgb(_stripes(mode, values))

    assert result.mode == "RGB"
    assert _levels(result, len(values)) == [(level,) * 3 for level in expected]


@pytest.mark.parametrize("mode", ["1", "L", "P", "LA", "RGB", "RGBA", "CMYK"])
def test_other_modes_are_left_alone(mode):
    image = Image.new(mode, (4, 4))

    assert to_8bit_gray(image) is image


@pytest.mark.parametrize("name", ["gray16.png", "gray16.tif"])
def test_source_page_keeps_gray(tmp_path: Path, name):
    _stripes("I;16", [0, 20000, 40000]).save(tmp_path / name)

    record = PdfImageTranslationRunner._render_source_image(
        None, tmp_path / name, source_pages_dir=tmp_path / "pages"
    )

    with Image.open(record.source_image_path) as page:
        assert _levels(page.convert("L"), 3) == [0, 78, 156]


def test_screenshot_check_sees_gray_noise(tmp_path: Path):
    """满是噪点的 16 位扫描件，不能因为截成全白就被当成截图。"""
    noise = Image.effect_noise((600, 400), 60).convert("I").point(lambda v: v * 200).convert("I;16")
    noise.save(tmp_path / "scan.tif")

    assert not looks_like_screenshot(tmp_path / "scan.tif")


@pytest.mark.parametrize("values", [[0, 2000, 4000], [0, 100, 200]])
def test_wrapping_the_original_for_writeback_keeps_gray(tmp_path: Path, values):
    fitz = pytest.importorskip("pymupdf")
    _stripes("I;16", values).save(tmp_path / "low.png")

    wrap_image_as_pdf(tmp_path / "low.png", tmp_path / "low.pdf")

    with _to_white_rgb(_stripes("I;16", values)) as expected, fitz.open(tmp_path / "low.pdf") as doc:
        pixmap = doc[0].get_pixmap(dpi=200)
        assert [pixmap.pixel(x, 5) for x in (5, 15, 25)] == _levels(expected, 3)
