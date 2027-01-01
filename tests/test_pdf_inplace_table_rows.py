"""原位替换：表格里一行一条的短句，不能接成一段（译文挤到前几行，后面的数值旁边空着）。"""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("fitz")

from core.formats.pdf.pdf_vector import extract  # noqa: E402

FRENCH = [("béton de propreté", "120,00"), ("béton armé pour semelles", "80,50"), ("coffrage des poteaux", "45,20"),
          ("acier haute adhérence", "33,10")]
ENGLISH = [("Backfilling with selected material", "21.40"), ("Waterproofing of basement walls", "64.90"),
           ("Transport of surplus to landfill", "18.30"), ("Cleaning of the site after works", "9.75")]

SAME_LENGTH = [("béton armé pour semelles", "120.00 EUR"), ("béton armé pour poteaux", "80.50 EUR"),
               ("béton armé pour poutres", "45.20 EUR")]
LONG = [("fourniture et pose de carrelage en grès cérame", "210,00"), ("fourniture et pose de faïence murale pour cuisine", "95,00"),
        ("fourniture et pose de plinthes en grès cérame", "40,00")]


def _texts(tmp_path, build) -> list[str]:
    doc = fitz.open()
    build(doc.new_page())
    path = tmp_path / "page.pdf"
    doc.save(path)
    return [row["source_text"] for row in extract.run(path, tmp_path / "work", 200, "eng", (0,), 1, None)["rows"]]


@pytest.mark.parametrize("border", [False, True])
@pytest.mark.parametrize("table", [FRENCH, ENGLISH, SAME_LENGTH, LONG])
def test_rows_with_a_value_beside_them_stay_apart(tmp_path, table, border):
    def build(page):
        for index, (label, value) in enumerate(table):
            page.insert_text((76, 113 + 18 * index), label, fontsize=11)
            page.insert_text((350, 113 + 18 * index), value, fontsize=11)
            if border:
                page.draw_rect(fitz.Rect(72, 100 + 18 * index, 340, 118 + 18 * index))

    texts = _texts(tmp_path, build)
    assert [text for text in texts if not text[0].isdigit()] == [label for label, _value in table]


def test_text_cells_of_a_ruled_table_stay_apart(tmp_path):
    def build(page):
        for index, (label, _value) in enumerate(FRENCH):
            page.insert_text((76, 113 + 18 * index), label, fontsize=11)
            page.draw_rect(fitz.Rect(72, 100 + 18 * index, 215, 118 + 18 * index))

    assert _texts(tmp_path, build) == [label for label, _value in FRENCH]


def test_a_wrapped_description_is_still_one_sentence(tmp_path):
    def build(page):
        page.insert_text((76, 113), "supply and installation of the main", fontsize=11)
        page.insert_text((76, 127), "distribution board of the building", fontsize=11)
        page.insert_text((330, 113), "120.00", fontsize=11)

    assert "supply and installation of the main distribution board of the building" in _texts(tmp_path, build)


def test_descriptions_on_several_lines_in_a_ruled_table_stay_apart(tmp_path):
    rows = [["supply and installation of the main", "distribution board of the building", "including cables and earthing"],
            ["supply and installation of the", "emergency lighting in all corridors", "and staircases"], ["testing and commissioning"]]

    def build(page):
        y = 100
        for lines in rows:
            for index, line in enumerate(lines):
                page.insert_text((76, y + 11 + 14 * index), line, fontsize=11)
            page.draw_rect(fitz.Rect(72, y, 300, y + 14 * len(lines) + 2))
            y += 14 * len(lines) + 2

    assert _texts(tmp_path, build) == [" ".join(lines) for lines in rows]


@pytest.mark.parametrize("bullet", ["·", "o"])
def test_list_items_with_a_bullet_of_their_own_stay_apart(tmp_path, bullet):
    items = [["keep the access road clear"], ["store cement bags on pallets away from", "the walls and cover them"], ["wear safety shoes"]]

    def build(page):
        y = 113
        for lines in items:
            page.insert_text((58, y), bullet, fontsize=11)
            for line in lines:
                page.insert_text((76, y), line, fontsize=11)
                y += 14

    assert [text for text in _texts(tmp_path, build) if len(text) > 1] == [" ".join(lines) for lines in items]


def test_a_two_line_label_beside_two_far_dimensions_is_still_one_label(tmp_path):
    """图纸上两行的标签：同一高度的右边别处也有上下对齐的两行尺寸。"""
    def build(page):
        for index, (label, value) in enumerate([("Salle de", "12.50"), ("repos", "3.20")]):
            page.insert_text((76, 113 + 14 * index), label, fontsize=11)
            page.insert_text((400, 113 + 14 * index), value, fontsize=11)

    assert "Salle de repos" in _texts(tmp_path, build)


def test_a_paragraph_beside_a_column_of_figures_is_still_one_paragraph(tmp_path):
    lines = ["the contractor shall keep the access road clear at all", "times and shall store cement bags on pallets away from",
             "the walls and cover them with a waterproof sheet until", "they are used in the works described in the drawings"]

    def build(page):
        for index, line in enumerate(lines):
            page.insert_text((76, 100 + 14 * index), line, fontsize=11)
            page.insert_text((450, 100 + 14 * index), f"{index + 10}.50", fontsize=11)

    assert " ".join(lines) in _texts(tmp_path, build)
