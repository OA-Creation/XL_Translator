"""画成曲线的字译出来后用什么颜色写：按它所在的底色取字色，译文不能和底色一样。"""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("fitz")
pytest.importorskip("fontTools")

from core.formats.pdf.pdf_vector import translate_page_inplace  # noqa: E402
from core.formats.pdf.pdf_vector.writeback import (  # noqa: E402
    _contrast,
    line_colour,
    render,
    sample_color,
)
from tests._pdf_outline_text import draw_outlined  # noqa: E402

DPI = 200
TEXT = "Salle de lecture"


def _line(ground, ink, pad=5.0):
    """一页上一行画成曲线的字，下面垫一个 ``ground`` 色的框；返回 (页图, 行框像素)。"""
    doc = fitz.open()
    page = doc.new_page(width=300, height=120)
    box = draw_outlined(page, (60, 60), TEXT, 11, fill=ink)
    page.draw_rect(box + (-pad, -pad, pad, pad), fill=ground, color=None)
    draw_outlined(page, (60, 60), TEXT, 11, fill=ink)
    k = DPI / 72
    return render(page, DPI), [box.x0 * k, box.y0 * k, box.x1 * k, box.y1 * k]


@pytest.mark.parametrize("pad", [1.0, 5.0])
@pytest.mark.parametrize(("ground", "ink"), [
    ((1, 0.92, 0.62), (0, 0, 0)),        # 浅黄说明框
    ((0.8, 0.8, 0.8), (0, 0, 0)),        # 浅灰框
    ((0.6, 0.9, 0.7), (0.1, 0.1, 0.35)),
    ((0.95, 0.55, 0.1), (1, 1, 1)),      # 橙色条上的白字照旧是白的
    ((0.12, 0.2, 0.4), (1, 1, 1)),
])
def test_letters_on_a_coloured_box_keep_their_own_colour(ground, ink, pad):
    image, box = _line(ground, ink, pad)
    colour = line_colour(image, {"display_box": box})
    assert max(abs(a - b) for a, b in zip(colour, ink)) < 0.12
    assert _contrast(colour, ground) >= 2.0


@pytest.mark.parametrize("ink", [(0, 0, 0), (0.8, 0.1, 0.1), (0.9, 0.8, 0.0), (0.0, 0.6, 0.7)])
@pytest.mark.parametrize("ground", [(1, 1, 1), (0.97, 0.95, 0.9)])
def test_on_paper_the_colour_is_what_it_was(ground, ink):
    image, box = _line(ground, ink)
    assert line_colour(image, {"display_box": box}) == sample_color(image, box)


def test_letters_that_match_their_ground_are_written_in_black_or_white():
    image, box = _line((0.8, 0.8, 0.8), (0.72, 0.72, 0.72))
    assert line_colour(image, {"display_box": box}) == (0.0, 0.0, 0.0)
    image, box = _line((0.1, 0.1, 0.1), (0.2, 0.2, 0.2))
    assert line_colour(image, {"display_box": box}) == (1.0, 1.0, 1.0)


def test_translation_in_a_pale_caption_box_can_be_read(tmp_path):
    ground = (1, 0.92, 0.62)
    doc = fitz.open()
    page = doc.new_page(width=300, height=120)
    page.draw_rect(fitz.Rect(40, 40, 260, 75), fill=ground, color=None)
    box = draw_outlined(page, (60, 60), TEXT, 11)
    source = tmp_path / "caption.pdf"
    doc.save(source)

    def reader(gray, progress=None, **_kw):
        k = gray.width / 300
        return [{"origin": "ocr", "engine": "ppocr", "source_text": TEXT, "ocr_score": 0.98, "display_rotation": 0,
                 "display_box": [v * k for v in box], "source_passes": ["ppocr"], "words": []}]

    result = translate_page_inplace(source, 0, tmp_path / "work", ocr_reader=reader, source_lang="fr", target_lang="en",
                                    translate=lambda texts, _p: {t: "Reading room" for t in texts})
    assert result.written == 1
    with fitz.open(result.output_pdf) as out:
        spans = [s for b in out[0].get_text("dict")["blocks"] for ln in b.get("lines", ()) for s in ln["spans"]]
    assert [s["text"].strip() for s in spans] == ["Reading room"]
    colour = fitz.sRGB_to_pdf(spans[0]["color"])
    assert _contrast(colour, ground) > 7
