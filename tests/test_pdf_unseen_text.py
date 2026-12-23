"""PDF 里看不见的字（渲染模式 3、全透明）不送翻；正常文件和扫描件的文字层不受影响（core/formats/pdf/pdf_unseen_text.py）。"""
from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner, _pdf_text_lines
from core.formats.pdf.pdf_page_text_list import read_rows
from core.formats.pdf.pdf_vector import find_cjk_font
from settings import AppSettings, PdfSettings
from tests.test_pdf_layers import A2, A4, SECRET, _all_text, _ink, _page, _translate

fitz = pytest.importorskip("fitz")
needs_font = pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine")
UNSEEN = [{"render_mode": 3}, {"fill_opacity": 0, "stroke_opacity": 0}]
TABLE = ["Porte coupe feu du rez de chaussee 125", "Garde corps provisoire manquant 48", "Signature du controleur 2026"]


def _saved(doc, path: Path) -> Path:
    doc.save(path)
    return path


def _scan(page, box, *, strips: int = 1, mask: bool = False) -> None:
    """贴一张扫描图（可以切成几条、可以是黑白蒙版），上面叠看不见的文字层。"""
    box = fitz.Rect(box)
    step = box.height / strips
    image = Image.new("1" if mask else "RGB", (990, 600), 1 if mask else (225, 225, 220))
    for index, text in enumerate(TABLE):
        ImageDraw.Draw(image).text((20, 42 + 50 * index), text, fill=0, font_size=24)
    for index in range(strips):
        picture = io.BytesIO()
        image.crop((0, 600 * index // strips, 990, 600 * (index + 1) // strips)).save(picture, "PNG")
        page.insert_image(fitz.Rect(box.x0, box.y0 + index * step, box.x1, box.y0 + (index + 1) * step),
                          stream=picture.getvalue(), keep_proportion=False)
    for index, text in enumerate(TABLE):
        page.insert_text((box.x0 + 10, box.y0 + 30 + 25 * index), text, fontsize=12, render_mode=3)


def _texts(path: Path, work: Path) -> list[str]:
    return [row["source_text"] for row in read_rows(path, work)[0]]


@needs_font
@pytest.mark.parametrize("unseen", UNSEEN)
def test_drawing_keeps_unseen_text_unsent_and_unseen(tmp_path, unseen):
    doc = fitz.open()
    _page(doc, A2).insert_text((60, 500), SECRET, fontsize=14, **unseen)
    record, sent, _logs = _translate(_saved(doc, tmp_path / "plan.pdf"))
    output = Path(record.translated_pdf_path)
    assert any("Plan de toiture" in text for text in sent) and not any("confidentiel" in text for text in sent)
    assert _ink(output) == 0 and SECRET in _all_text(output)


@pytest.mark.parametrize("unseen", UNSEEN)
def test_text_list_for_the_image_model_leaves_unseen_text_out(tmp_path, unseen):
    doc = fitz.open()
    _page(doc).insert_text((60, 500), SECRET, **unseen)
    texts = _texts(_saved(doc, tmp_path / "plan.pdf"), tmp_path / "work")
    assert any("Plan de toiture" in text for text in texts) and not any("confidentiel" in text for text in texts)


@pytest.mark.parametrize(("strips", "mask"), [(1, False), (6, False), (1, True)])
def test_text_layer_over_a_scan_on_a_mixed_page_is_still_used(tmp_path, strips, mask):
    # 正文多、扫描表小：整页算不上扫描件，扫描图上叠的字照旧要译、照旧进清单
    doc = fitz.open()
    page = _page(doc)
    _scan(page, (50, 400, 545, 700), strips=strips, mask=mask)
    page.insert_text((60, 780), SECRET, render_mode=3)
    path = _saved(doc, tmp_path / "mixed.pdf")
    for texts in (_texts(path, tmp_path / "work"), _pdf_text_lines(path)):
        assert all(any(line in text for text in texts) for line in TABLE)
        assert any("Plan de toiture" in text for text in texts) and not any("confidentiel" in text for text in texts)


@needs_font
def test_scan_on_a_drawing_is_still_listed_for_review(tmp_path):
    doc = fitz.open()
    _scan(_page(doc, A2), (50, 400, 545, 700))
    record, _sent, _logs = _translate(_saved(doc, tmp_path / "plan.pdf"))
    reviewed = str(record.pages[0].inplace_review_items)
    assert all(line in reviewed for line in TABLE)


def _strokes(page, x: float, y: float, text: str) -> None:
    """画成线条的字：每个字母几笔，不是文字也不是图片。"""
    shape = page.new_shape()
    for index, char in enumerate(text):
        if char != " ":
            left = x + 6 * index
            shape.draw_polyline([(left, y), (left, y - 9), (left + 4, y - 9), (left + 4, y), (left, y - 4)])
    shape.finish(color=(0, 0, 0), width=0.4)
    shape.commit()


def _outlined(size, unseen: dict) -> fitz.Document:
    """标注画成线条，上面叠识别软件写的看不见的字；另有正常文字和一句真正藏起来的。"""
    doc = fitz.open()
    page = _page(doc, size)
    for index, text in enumerate(TABLE):
        _strokes(page, 60, 420 + 30 * index, text)
        page.insert_text((60, 420 + 30 * index), text, fontsize=12, **unseen)
    page.insert_text((60, 600), SECRET, **unseen)
    return doc


@pytest.mark.parametrize("unseen", UNSEEN)
def test_text_layer_over_letters_drawn_as_lines_is_still_used(tmp_path, unseen):
    path = _saved(_outlined(A4, unseen), tmp_path / "plan.pdf")
    for texts in (_texts(path, tmp_path / "work"), _pdf_text_lines(path)):
        assert all(any(line in text for text in texts) for line in TABLE)
        assert not any("confidentiel" in text for text in texts)


@needs_font
def test_letters_drawn_as_lines_are_still_listed_for_review(tmp_path):
    record, sent, _logs = _translate(_saved(_outlined(A2, {"render_mode": 3}), tmp_path / "plan.pdf"))
    reviewed = str(record.pages[0].inplace_review_items)
    assert all(line in reviewed for line in TABLE)
    assert not any("confidentiel" in text for text in [*sent, reviewed])


@pytest.mark.parametrize("mode", [0, 1, 2])
@pytest.mark.parametrize(("fill", "stroke"), [(0, 1), (1, 0), (1, 1), (0, 0)])
def test_hollow_letters_are_seen(tmp_path, mode, fill, stroke):
    doc = fitz.open()
    _page(doc).insert_text((60, 500), "Danger zone interdite", fontsize=30, render_mode=mode, color=(1, 0, 0),
                           fill=(1, 0, 0), fill_opacity=fill, stroke_opacity=stroke)
    path = _saved(doc, tmp_path / "hollow.pdf")
    seen = _ink(path, box=(50, 470, 400, 510)) > 0
    assert seen == bool((mode != 1 and fill) or (mode != 0 and stroke))
    assert ("Danger zone interdite" in _texts(path, tmp_path / "work")) == seen
    assert ("Danger zone interdite" in _pdf_text_lines(path)) == seen


@pytest.mark.parametrize("unit", ["1", "2"])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_turned_and_cropped_page_with_a_scan_on_it(tmp_path, rotation, unit):
    doc = fitz.open()
    page = _page(doc)
    _scan(page, (50, 400, 545, 700))
    page.insert_text((60, 780), SECRET, render_mode=3)
    page.set_cropbox(fitz.Rect(20, 30, 590, 830))
    page.set_rotation(rotation)
    doc.xref_set_key(page.xref, "UserUnit", unit)
    path = _saved(doc, tmp_path / "turned.pdf")
    for texts in (_texts(path, tmp_path / "work"), _pdf_text_lines(path)):
        assert all(any(line in text for text in texts) for line in TABLE)
        assert not any("confidentiel" in text for text in texts)


def test_unseen_text_between_lines_and_on_a_tint_is_left_out(tmp_path):
    # 上下行、底色都不是这段字自己的笔迹
    doc = fitz.open()
    page = doc.new_page()
    page.draw_rect(fitz.Rect(40, 380, 500, 460), fill=(0.8, 0.9, 1), color=None)
    page.insert_text((60, 420), "Marge interne", fontsize=12, render_mode=3)
    for index in range(9):
        page.insert_text((60, 100 + 14 * index), SECRET if index == 4 else f"Jambage plafond gypse {index}",
                         fontsize=12, render_mode=3 if index == 4 else 0)
    path = _saved(doc, tmp_path / "lines.pdf")
    for texts in (_texts(path, tmp_path / "work"), _pdf_text_lines(path)):
        joined = " ".join(texts)
        assert "confidentiel" not in joined and "Marge" not in joined
        assert all(f"Jambage plafond gypse {index}" in joined for index in range(9) if index != 4)


def test_page_is_drawn_once_and_only_for_unseen_text(tmp_path, monkeypatch):
    drawn = []
    draw = fitz.Page.get_pixmap
    monkeypatch.setattr(fitz.Page, "get_pixmap", lambda page, **kw: drawn.append(page.number) or draw(page, **kw))
    doc = fitz.open()
    _page(doc)
    _scan(doc.new_page(), (0, 0, *A4))
    page = _page(doc)
    for y in (500, 550, 600):
        page.insert_text((60, y), SECRET, render_mode=3)
    _pdf_text_lines(_saved(doc, tmp_path / "mixed.pdf"))
    assert drawn == [2]


def test_searchable_scan_is_read_as_before(tmp_path):
    doc = fitz.open()
    _scan(doc.new_page(), (0, 0, *A4))
    path = _saved(doc, tmp_path / "scan.pdf")
    rows = read_rows(path, tmp_path / "work")[0]
    assert len(rows) == 3 and all(row["invisible_text"] for row in rows)
    assert _pdf_text_lines(path) == TABLE


def _browser_title(page, *, shadow: bool) -> None:
    """Chrome 打印带阴影、渐变色标题的网页：同一处写两份字，一份全透明；阴影下面还垫一张模糊的图。"""
    if shadow:
        picture = io.BytesIO()
        Image.new("RGB", (60, 10), (200, 200, 200)).save(picture, "PNG")
        page.insert_image(fitz.Rect(57, 40, 300, 72), stream=picture.getvalue(), keep_proportion=False)
    page.insert_text((60, 62), "Rapport annuel de travaux", fontsize=20, fill_opacity=0)
    page.insert_text((60, 62), "Rapport annuel de travaux", fontsize=20)


@pytest.mark.parametrize("shadow", [True, False])
def test_title_printed_twice_by_a_browser_is_still_translated(tmp_path, shadow):
    doc = fitz.open()
    _browser_title(_page(doc), shadow=shadow)
    path = _saved(doc, tmp_path / "web.pdf")
    assert any("Rapport annuel de travaux" in text for text in _texts(path, tmp_path / "work"))
    assert "Rapport annuel de travaux" in _pdf_text_lines(path)


def _prose(target: str) -> fitz.Document:
    doc = fitz.open()
    for _ in range(2):
        page = doc.new_page()
        if target == "en":
            text = "施工单位应当按照设计图纸和现行规范组织施工，做好材料进场检验和成品保护。" * 14
            page.insert_textbox(fitz.Rect(60, 60, 535, 700), text, fontsize=11, fontname="china-s")
        else:
            text = "Le present rapport decrit les travaux de toiture et la coupe feu du batiment principal. " * 24
            page.insert_textbox(fitz.Rect(60, 60, 535, 700), text, fontsize=11)
            _browser_title(page, shadow=True)
        page.insert_text((60, 800), "doc-id", fontsize=6, render_mode=3)
    return doc


@pytest.mark.parametrize("target", ["ar", "en", "zh"])
def test_unseen_text_does_not_change_how_a_text_page_is_translated(tmp_path, target):
    # 改走原位替换时：阿拉伯文整份没有译文，中文正文被拆成一行一行送翻
    path = _saved(_prose(target), tmp_path / "prose.pdf")
    settings = AppSettings(target_lang=target)
    settings.pdf = PdfSettings.model_validate({"target_lang": target, "translation_route": "auto"})
    runner = PdfImageTranslationRunner([PdfFileItem(path=path, name="prose", size_kb=1.0, page_count=2)], settings,
                                       source_root=tmp_path, image_client=object(), task_logger_enabled=False)
    runner._prepare_pdf_files(output_dir=tmp_path / "out", app_managed=True)
    assert [page.kind for page in runner._document_kinds[str(path)].pages] == ["text", "text"]


@pytest.mark.parametrize("route", ["auto", "image"])
def test_document_description_leaves_unseen_text_out(tmp_path, route):
    doc = fitz.open()
    _page(doc).insert_text((60, 500), SECRET, render_mode=3)
    path = _saved(doc, tmp_path / "plan.pdf")
    settings = AppSettings(target_lang="zh")
    settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": route})
    runner = PdfImageTranslationRunner([PdfFileItem(path=path, name="plan", size_kb=1.0, page_count=1)], settings,
                                       source_root=tmp_path, image_client=object(), task_logger_enabled=False)
    read: list[str] = []
    runner._profile_requester = lambda lines, _log: read.extend(lines) or "说明"
    with ThreadPoolExecutor(1) as executor:
        future = runner._submit_document_context(executor, path)
        assert future is not None and future.result() == "说明"
    assert "Plan de toiture et mur coupe feu 0" in read and SECRET not in read
