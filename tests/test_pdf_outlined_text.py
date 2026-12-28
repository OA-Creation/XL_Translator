"""字多半画成了曲线、文字层只有一小条的页：要识别文字，整页都译出来；普通文字页照旧。"""
from __future__ import annotations

import random

import pytest

fitz = pytest.importorskip("fitz")
pytest.importorskip("fontTools")

from core.formats.pdf.pdf_routes import (  # noqa: E402
    KIND_DRAWING,
    KIND_TEXT,
    ROUTE_INPLACE,
    classify_page,
    needs_ocr,
    page_route,
)
from core.formats.pdf.pdf_vector import translate_page_inplace  # noqa: E402
from settings import PdfSettings  # noqa: E402
from tests._pdf_outline_text import draw_outlined  # noqa: E402

LINES = ["Salle de lecture", "Escalier principal", "Hauteur sous plafond", "MUR COUPE FEU", "Niveau fini du sol",
         "Porte vers la cour"]
STRIP = "Carnet de croquis - planche des espaces communs"
SENTENCE = "The reading room stays open until the last visitor has left the building."


def _board(lines=LINES, **style):
    """一张展板：大部分字画成曲线，页边一条竖排的真文字。返回 (文档, 各行的框)。"""
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((570, 500), STRIP, fontsize=7, rotate=90)
    vertical = style.get("vertical", False)
    boxes = [draw_outlined(page, (80 + 40 * i, 600) if vertical else (60, 80 + 40 * i), text, 12, **style)
             for i, text in enumerate(lines)]
    return doc, boxes


def _kind(doc):
    return classify_page(doc[0], 1, oversized=False)


@pytest.mark.parametrize("style", [{}, {"one_path": True}, {"vertical": True}, {"fill": (1, 1, 1)}])
def test_page_lettered_in_curves_is_read(style):
    kind = _kind(_board(**style)[0])
    assert kind.slanted_items < 1000  # 线条不算密，原来只译文字层那一条
    assert kind.kind == KIND_DRAWING and kind.outlined_text and not kind.layout
    assert needs_ocr(kind)
    for target in ("zh", "en"):
        settings = PdfSettings(translation_route="auto", target_lang=target)
        assert page_route(settings, oversized_a3=False, oversized=False, page_kind=kind.kind) == ROUTE_INPLACE


def test_page_too_big_for_word_is_read_too():
    doc, _boxes = _board()
    kind = classify_page(doc[0], 1, oversized=True)
    assert kind.kind == KIND_DRAWING and needs_ocr(kind)


def _prose(page, lines):
    for i in range(lines):
        page.insert_text((60, 60 + 15 * i), SENTENCE, fontsize=9)


def _logo_on_prose(page):
    _prose(page, 30)
    draw_outlined(page, (60, 700), "Atelier Exemple Paris Nord et Sud", 14)


def _bars(page):
    _prose(page, 1)
    for i in range(60):
        page.draw_rect((50 + i * 8, 500 - i * 37 % 90, 55 + i * 8, 500), fill=(0, 0, 1), color=None)


def _dotted_lines(page):
    _prose(page, 1)
    for i in range(160):
        page.draw_circle((50 + i % 80 * 6, 300 + i // 80 * 50), 2, fill=(0, 0, 1), color=None)


def _scatter(page):
    _prose(page, 1)
    rng = random.Random(1)
    for _ in range(200):
        page.draw_circle((rng.uniform(50, 500), rng.uniform(100, 700)), rng.uniform(2, 6), fill=(0, 0, 1), color=None)


def _bubbles(page):
    """点挤在一小块绘图区里、大小不一：随机挨着的点看着像一行字。"""
    _prose(page, 1)
    rng = random.Random(3)
    for _ in range(230):
        page.draw_circle((rng.uniform(100, 300), rng.uniform(200, 300)), rng.uniform(2, 6), fill=(0, 0, 1), color=None)


def _splinters(page):
    """地图上挤在一起、形状各异的小色块。"""
    _prose(page, 1)
    rng = random.Random(4)
    for _ in range(230):
        x, y = rng.uniform(100, 400), rng.uniform(200, 400)
        page.draw_polyline([(x, y), (x + rng.uniform(4, 14), y + rng.uniform(-6, 6)),
                            (x + rng.uniform(2, 10), y + rng.uniform(4, 14)), (x, y)], fill=(0, 0.6, 0), color=None)


def _short_logo(page):
    _prose(page, 1)
    draw_outlined(page, (60, 700), "Atelier Exemple", 14)


@pytest.mark.parametrize("build", [_logo_on_prose, _bars, _dotted_lines, _scatter, _bubbles, _splinters, _short_logo])
def test_ordinary_pages_are_not_read(build):
    doc = fitz.open()
    build(doc.new_page())
    kind = _kind(doc)
    assert kind.kind == KIND_TEXT and not kind.outlined_text and not needs_ocr(kind)


NOTES = ["Ouvert tous les jours", "Fermeture annuelle", "Acces par le jardin", "Vestiaire gratuit", "Boutique au rez de chaussee",
         "Visite sans rendez-vous", "Groupes sur demande", "Ateliers pour enfants"]


def _leaflet(lines=LINES[:3]):
    """版式页：多数是真文字的短行，另有几行画成了曲线。返回 (文档, 曲线行的框)。"""
    doc = fitz.open()
    page = doc.new_page()
    for i, text in enumerate(NOTES):
        page.insert_text((60, 80 + 24 * i), text, fontsize=11)
    return doc, [draw_outlined(page, (60, 500 + 40 * i), text, 12) for i, text in enumerate(lines)]


def test_layout_page_with_a_few_lines_in_curves_stays_one_and_is_read():
    kind = _kind(_leaflet()[0])
    assert kind.kind == KIND_TEXT and kind.layout and kind.outlined_text and needs_ocr(kind)
    for lines in ([], ["Atelier Exemple"]):  # 没有曲线字、只有一个徽标
        kind = _kind(_leaflet(lines)[0])
        assert kind.layout and not kind.outlined_text and not needs_ocr(kind)


def test_curves_already_in_the_text_layer_are_not_read_again():
    """曲线字下面叠着同样的文字层（字读得到）：不用再识别。"""
    doc, _boxes = _board()
    page = doc[0]
    for i, text in enumerate(LINES):
        page.insert_text((60, 80 + 40 * i), text, fontsize=12.5)
    assert not _kind(doc).outlined_text


@pytest.mark.parametrize("build, lines, native, native_area", [
    (_board, LINES, [STRIP], (555, 250, 580, 510)),
    (_leaflet, LINES[:3], NOTES, (50, 60, 400, 260)),
])
def test_every_line_is_translated_once(tmp_path, build, lines, native, native_area):
    doc, boxes = build()
    source = tmp_path / "board.pdf"
    doc.save(source)
    asked: list[str] = []

    def translate(texts, _profile):
        asked.extend(texts)
        return {t: f"Text {len(t)}" for t in texts}

    def reader(gray, progress=None, **_kw):
        k = gray.width / 595
        strip = gray.crop(tuple(round(v * k) for v in native_area))
        assert strip.getextrema()[0] > 200  # 文字层的字已经擦掉，不会再读一遍
        return [{"origin": "ocr", "engine": "ppocr", "source_text": text, "ocr_score": 0.98, "display_rotation": 0,
                 "display_box": [v * k for v in box], "source_passes": ["ppocr"], "words": []}
                for text, box in zip(lines, boxes)]

    result = translate_page_inplace(source, 0, tmp_path / "work", translate=translate, ocr_reader=reader,
                                    native_only=not needs_ocr(_kind(doc)), source_lang="fr", target_lang="en")
    assert sorted(asked) == sorted([*lines, *native])
    assert result.written == len(lines) + len(native)
