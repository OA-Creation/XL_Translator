"""原位替换：公开的真实 PDF 里查出来的几种版面（样本都是照版面自造的）。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

fitz = pytest.importorskip("fitz")

from core.formats.pdf.pdf_vector import classify, extract, writeback  # noqa: E402

PRICES = ["1,250.00", "48.50", "310.00", "9,800.00"]


def _save(tmp_path, build):
    doc = fitz.open()
    build(doc.new_page(width=595, height=842))
    path = tmp_path / "page.pdf"
    doc.save(path)
    return path


def _rows(tmp_path, build) -> list[dict]:
    return extract.run(_save(tmp_path, build), tmp_path / "work", 200, "eng", (0,), 1, None)["rows"]


def _texts(tmp_path, build) -> list[str]:
    return [row["source_text"] for row in _rows(tmp_path, build)]


def _translate(tmp_path, build):
    """带字母的行都写成「译文」，返回（报告，译文页）。"""
    manifest = extract.run(_save(tmp_path, build), tmp_path / "work", 200, "eng", (0,), 1, None)
    for row in manifest["rows"]:
        words = any(c.isalpha() for c in row["source_text"])
        row.update(decision="write" if words else "keep_source", translation="译文" if words else "")
    (tmp_path / "manifest.json").write_text(json.dumps(manifest, default=list), encoding="utf-8")
    report = writeback.run(tmp_path / "page.pdf", tmp_path / "manifest.json", tmp_path / "out.pdf",
                           tmp_path / "out.png", tmp_path / "report.json")
    return report, fitz.open(tmp_path / "out.pdf")[0]


def _watermark(page, text, at, size, angle=45):
    writer = fitz.TextWriter(page.rect, color=(.8, .8, .8))
    writer.append(at, text, fontsize=size)
    writer.write_text(page, morph=(fitz.Point(at), fitz.Matrix(angle)))


def _price_table(page):
    for index, price in enumerate(PRICES):
        page.insert_text((100, 400 + 22 * index), ("Circulation pump", "Pressure gauge", "Safety valve", "Site testing")[index], fontsize=10)
        page.insert_text((346, 400 + 22 * index), price, fontsize=10)


@pytest.mark.parametrize("rotation, crop", [(0, None), (90, None), (0, (40, 30, 560, 800)), (270, (40, 30, 560, 800))])
def test_a_watermark_across_a_table_leaves_the_prices_alone(tmp_path, rotation, crop):
    def build(page):
        _price_table(page)
        _watermark(page, "DRAFT", (170, 560), 110)
        if crop:
            page.set_cropbox(fitz.Rect(crop))
        page.set_rotation(rotation)

    _report, page = _translate(tmp_path, build)
    text = page.get_text()
    assert [price for price in PRICES if price not in text] == []
    lines = [ln for b in page.get_text("rawdict")["blocks"] for ln in b.get("lines", ()) if abs(ln["dir"][0]) < 0.9 and abs(ln["dir"][1]) < 0.9]
    glyphs = [(c["c"], round(c["origin"][0]), round(c["origin"][1])) for ln in lines for s in ln["spans"] for c in s["chars"]]
    source = fitz.open(tmp_path / "page.pdf")[0]
    wanted = [(c["c"], round(c["origin"][0]), round(c["origin"][1])) for b in source.get_text("rawdict")["blocks"]
              for ln in b["lines"] if abs(ln["dir"][0]) < 0.9 and abs(ln["dir"][1]) < 0.9 for s in ln["spans"] for c in s["chars"]]
    assert sorted(glyphs) == sorted(wanted)


def test_a_small_repeated_watermark_is_kept_and_one_slanted_label_is_not(tmp_path):
    def build(page):
        _price_table(page)
        for index in range(3):
            _watermark(page, "Sample copy only", (90 + 110 * index, 480), 12, 30)
        _watermark(page, "North road", (100, 700), 12, 30)

    texts = _texts(tmp_path, build)
    assert "Sample copy only" not in texts and "North road" in texts


def _table(rows, xs, step=18):
    def build(page):
        for r, row in enumerate(rows):
            for x, text in zip(xs, row):
                page.insert_text((x, 113 + step * r), text, fontsize=11)
    return build


@pytest.mark.parametrize("rows, xs", [
    ([(f"Zone {n}", "approved by the engineer") for n in range(1, 5)], (76, 250)),
    ([("Zone A", "checked by the site team"), ("Zone B", "left open for the winter"), ("Zone C", "closed after the repair")], (76, 250)),
    ([("Colour:", "light blue with a white border"), ("Material:", "painted wood with steel feet")], (76, 200)),
])
def test_rows_labelled_on_their_left_stay_apart(tmp_path, rows, xs):
    texts = _texts(tmp_path, _table(rows, xs, 14))
    assert [text for _label, text in rows] == [t for t in texts if t in {text for _label, text in rows}]


def test_rows_with_a_code_or_label_of_their_own_stay_apart(tmp_path):
    lines = ["K12.1 damage to the main cable and", "K12.2 damage to the earth cable and", "K12.3 damage to the signal cable"]
    assert _texts(tmp_path, _table([(t,) for t in lines], (76,), 14)) == lines


def test_a_wrapped_cell_beside_a_wrapped_label_is_still_one_sentence(tmp_path):
    rows = [("Pump room", "the door must stay closed while"), ("and the", "the pump is running and until the"),
            ("stairs", "pressure has dropped")]
    assert "the door must stay closed while the pump is running and until the pressure has dropped" in _texts(
        tmp_path, _table(rows, (76, 200), 14))


def test_headings_side_by_side_in_one_frame_stay_apart(tmp_path):
    heads = ["Mean value", "Deviation", "Minimum", "Maximum"]

    def build(page):
        page.draw_rect(fitz.Rect(60, 96, 540, 122))
        for index, head in enumerate(heads):
            page.insert_text((76 + 110 * index, 113), head, fontsize=11)

    assert _texts(tmp_path, build) == heads


def test_a_note_far_right_of_a_list_does_not_take_the_next_name(tmp_path):
    def build(page):
        for r, row in enumerate([("Field, Anna", "Chair of the meeting: Peter Stone and"), ("Brook, Tom", "")]):
            page.insert_text((45, 113 + 13 * r), row[0], fontsize=10)
            page.insert_text((330, 113 + 13 * r), row[1], fontsize=10)

    assert "Brook, Tom" in _texts(tmp_path, build)


def test_two_texts_far_apart_on_one_line_stay_apart(tmp_path):
    def build(page):
        page.insert_text((60, 60), "Journal of Made-up Studies" + " " * 80 + "www.example.org", fontsize=8)

    assert _texts(tmp_path, build) == ["Journal of Made-up Studies", "www.example.org"]


def test_a_white_title_in_a_tight_dark_block_is_translated(tmp_path):
    def build(page):
        page.draw_rect(fitz.Rect(60, 90, 400, 124), fill=(.2, .2, .2), color=None)
        page.insert_text((64, 117), "TEACHING PLAN", fontsize=28, fontname="hebo", color=(1, 1, 1))

    report, _page = _translate(tmp_path, build)
    assert report["skipped"] == []


@pytest.mark.parametrize("text, accent, over, joined", [
    ("Moller road", "\u00a8", 1, "Möller road"), ("Jose Maria", "\u00b4", 3, "José Maria"), ("Jose Maria", "", 0, "Jose Maria")])
@pytest.mark.parametrize("accent_first", [False, True])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_an_accent_drawn_over_its_letter_joins_it(tmp_path, text, accent, over, joined, accent_first, rotation):
    """LaTeX 把重音画成单独一个字，叠在字母上；先画重音还是先画字母都有。"""
    def build(page):
        page.set_rotation(rotation)
        width = lambda t: fitz.get_text_length(t, fontsize=12)  # noqa: E731
        put = lambda x, t: page.insert_text(fitz.Point(x, 113) * page.derotation_matrix, t, fontsize=12, rotate=rotation)  # noqa: E731
        cut = over if accent_first else over + 1
        put(76, text[:cut])
        if accent:
            put(76 + width(text[:over]) + (width(text[over]) - width(accent)) / 2, accent)
        put(76 + width(text[:cut]), text[cut:])

    assert _texts(tmp_path, build) == [joined]


@pytest.mark.parametrize("rotation", [0, 90])
def test_a_backtick_in_code_is_not_an_accent(tmp_path, rotation):
    def build(page):
        page.set_rotation(rotation)
        page.insert_text(fitz.Point(76, 113) * page.derotation_matrix, "run `a` here", fontsize=12, rotate=rotation)

    assert _texts(tmp_path, build) == ["run `a` here"]


def test_the_picture_for_text_recognition_has_no_watermark(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(extract, "read_outlines", lambda page, *_a: seen.append(page.get_text()) or [])

    def build(page):
        _price_table(page)
        _watermark(page, "DRAFT", (170, 560), 110)

    extract.run(_save(tmp_path, build), tmp_path / "work", 200, "eng", (0,), 1, None, reader=object())
    assert seen and not seen[0].strip()


def test_garbled_text_under_a_watermark_still_goes_to_text_recognition(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(extract, "read_outlines", lambda page, *_a: seen.append(page.get_text()) or [])
    monkeypatch.setattr(classify, "assess_text_layer_health", lambda _text: SimpleNamespace(is_garbled=True))

    def build(page):
        _price_table(page)
        _watermark(page, "DRAFT", (170, 560), 110)

    extract.run(_save(tmp_path, build), tmp_path / "work", 200, "eng", (0,), 1, None, reader=object())
    assert "Pressure gauge" in seen[0]


def test_word_and_excel_work_without_the_pdf_component():
    """PyMuPDF is an optional download; Word and Excel use ``in_lexicon`` of this package without it."""
    code = ("import sys; sys.modules['pymupdf'] = sys.modules['fitz'] = None\n"
            "from core.formats.pdf.pdf_vector.classify import in_lexicon\n"
            "import core.formats.pdf.pdf_babeldoc_check\n")
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[1], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
