"""按审核模型说的文字找复核框（样本全是自编的）。"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from core.formats.pdf.pdf_review import parse_pdf_review_result
from core.formats.pdf.pdf_review_levels import LEVEL_STANDARD, LEVEL_STRICT
from core.formats.pdf.pdf_review_locate import Box, PageText


def _row(text: str, x: float, y: float, width: float = 0, **extra: Any) -> dict[str, Any]:
    return {"source_text": text, "display_box": [x, y, x + (width or 10 * len(text)), y + 20], **extra}


def find_box(text: str, rows: list[dict[str, Any]], *, row_label: str = "") -> Box | None:
    return PageText(rows).find_box(text, row_label=row_label)


TABLE = [
    _row("T01-596", 0, 100), _row("1 326,05", 100, 101), _row("500", 200, 102),
    _row("T02-718", 0, 130), _row("227,27", 100, 131), _row("500", 200, 132),
    _row("T03-237", 0, 160), _row("1 584,98", 100, 161), _row("1500", 200, 162),
]


@pytest.mark.parametrize(("text", "label", "box"), [
    ("227,27", "", (100, 131, 160, 151)),
    ("227.27", "", (100, 131, 160, 151)),                       # 标点不同
    ("T02-718 227,27 500", "", (0, 130, 230, 152)),             # 整行抄下来
    ("T02-718 | 227,27 | 500", "", (0, 130, 230, 152)),
    ("500", "T02-718", (200, 132, 230, 152)),                   # 同样的数两处，靠第一格分清
    ("500", "", None),                                          # 分不清就不画
    ("500", "T09-999", None),
    ("50", "", None),                                           # 不是某个数的一截
    ("26,05", "", None),
    ("T01-596 … 500", "T01-596", (0, 100, 230, 122)),           # 模型略掉中间
    ("T01-596 … 999", "", None),
    ("T01-596 … 1 584,98", "", None),                           # 两头不在一处
    ("227,27", "T03-237", None),                                # 只有一处，但不在说的那一行
    ("22727", "", None), ("1326,05", "", (100, 101, 180, 121)),
    ("888", "", None), ("", "", None), ("—", "", None),
])
def test_table_cells(text: str, label: str, box: tuple[float, ...] | None) -> None:
    assert find_box(text, TABLE, row_label=label) == box


def test_sentence_over_two_lines_and_misread_letters() -> None:
    rows = [_row("Les relevés du 11 octobre ont porté", 0, 0), _row("sur 60 regards de vlsite.", 0, 30), _row("Autre texte sans rapport.", 0, 60)]
    assert find_box("Les releves du 11 octobre ont porté sur 60 regards", rows) == (0, 0, 350, 50)
    assert find_box("sur 60 regards de visite.", rows) == (0, 30, 250, 50)
    assert find_box("sur 80 regards de visite.", rows) is None     # 数字不一样，不当成认错字


def test_two_alike_sentences_are_not_guessed() -> None:
    rows = [_row("La pompe principale est arretee", 0, 0), _row("rien", 0, 200), _row("autre", 0, 300), _row("encore", 0, 400),
            _row("La pompe principale est arretée", 0, 500)]
    assert find_box("La pompe principale est arrêtée", rows) is None
    assert find_box("La pompe principale est arrêtee.", rows[1:]) == (0, 500, 310, 520)


def test_neighbouring_twins_are_not_guessed() -> None:
    misread = [_row("Regards prefabrlques", 100, 0), _row("Regards prefabrlques", 100, 30)]
    assert find_box("Regards préfabriqués", misread) is None
    right = [_row("T01", 0, 0), _row("Regards prefabriques", 100, 0), _row("T02", 0, 30), _row("Regards prefabriques", 100, 30)]
    assert find_box("Regards préfabriqués", right, row_label="T09") is None
    assert find_box("Regards préfabriqués", right, row_label="T02") == (100, 30, 300, 50)


def test_row_label_decides_even_when_one_place_is_left() -> None:
    rows = [_row("Regards prefabrlques", 0, 100), _row("l2", 300, 100), _row("Pompes", 0, 130), _row("12", 300, 130)]
    assert find_box("12", rows, row_label="Regards préfabriqués") is None
    assert find_box("12", rows, row_label="Vannes") is None
    assert find_box("12", rows, row_label="Pompes") == (300, 130, 320, 150)
    rows = [_row("5", 0, 100), _row("1 5OO", 100, 100), _row("8", 0, 130), _row("1 500", 100, 130)]
    assert find_box("1 500", rows, row_label="5") is None
    assert find_box("1 500", rows, row_label="8") == (100, 130, 150, 150)


def test_row_label_is_the_whole_first_cell() -> None:
    rows = [_row("S", 0, 0), _row("500", 200, 0), _row("8", 0, 30), _row("5", 100, 30), _row("500", 200, 30)]
    assert find_box("500", rows, row_label="5") is None
    rows = [_row("Pompe", 0, 0), _row("5OO", 200, 0), _row("Pompe de relevage", 0, 30), _row("500", 200, 30)]
    assert find_box("500", rows, row_label="Pompe") is None
    assert find_box("500", rows, row_label="Pompe de relevage") == (200, 30, 230, 50)
    assert find_box("12", [_row("12OO", 0, 0)]) is None
    assert find_box("5", rows=[_row("S", 0, 0), _row("8", 0, 30), _row("5", 100, 30)], row_label="5") is None
    rows = [_row("Pompe", 0, 0), _row("5OO", 200, 0), _row("Pompe 2", 0, 30), _row("500", 200, 30)]
    assert find_box("500", rows, row_label="Pompe") is None


def test_value_that_equals_its_row_number_is_not_guessed() -> None:
    rows = [_row("1", 0, 100), _row("Pompe", 100, 100), _row("1", 300, 100), _row("2", 0, 130), _row("Vanne", 100, 130), _row("3", 300, 130)]
    assert find_box("1", rows, row_label="1") is None
    assert find_box("2 Vanne 3", rows, row_label="2") == (0, 130, 310, 150)
    rows = [_row("Pompe", 0, 0), _row("Pompe de relevage", 200, 0), _row("Pompe de relevage", 0, 30)]
    assert find_box("Pompe de relevage", rows, row_label="Pompe") is None


def test_row_number_glued_to_the_name_does_not_vouch_for_a_value() -> None:
    rows = [_row("1 Pompe", 0, 100), _row("1", 300, 100), _row("2 Vanne", 0, 130), _row("3", 300, 130)]
    assert find_box("1", rows, row_label="1") is None
    assert find_box("2 Vanne", rows, row_label="2") == (0, 130, 70, 150)
    assert find_box("3", rows, row_label="2") is None
    page_number = _row("1", 200, 800)
    assert find_box("1", [*rows, page_number], row_label="1") is None
    # 行号没认出来，别处一句话以 L 开头（l 和 1 算同一个字）
    rows = [_row("Pompe", 0, 100), _row("5", 300, 100), _row("L'offre comprend 5 vannes", 0, 200)]
    assert find_box("5", rows, row_label="1") is None


def test_row_number_behind_a_merged_cell_makes_the_label_unclear() -> None:
    lot_a = [_row("Lot A", 0, 130), _row("2", 100, 130), _row("Vanne", 150, 130), _row("5", 300, 130)]
    lot_b = [_row("2", 100, 220), _row("Clapet", 150, 220), _row("5", 300, 220)]
    assert find_box("5", [*lot_a, *lot_b], row_label="2") is None
    glued = [_row("Lot A", 0, 130), _row("2 Vanne", 100, 130), _row("5", 300, 130)]
    assert find_box("5", [*glued, *lot_b], row_label="2") is None
    same = [_row("2", 100, 220), _row("Vanne", 150, 220), _row("5", 300, 220)]
    assert find_box("2 Vanne 5", [*lot_a, *same], row_label="2") is None
    assert find_box("5", [_row("5", 300, 60), *lot_b], row_label="2") == (300, 220, 310, 240)


def test_roman_numeral_is_not_a_row_number() -> None:
    rows = [_row("Pompe", 100, 100), _row("5", 300, 100), _row("I", 0, 200), _row("Vannes", 50, 200), _row("5", 300, 200)]
    assert find_box("5", rows, row_label="1") is None
    assert find_box("5", rows, row_label="I") == (300, 200, 310, 220)


def test_wrapped_label_covers_all_its_lines() -> None:
    rows = [_row("DN 500", 0, 100), _row("beton", 0, 130), _row("500", 300, 130)]
    assert find_box("500", rows, row_label="DN 500 beton") is None
    rows = [_row("检查井预制", 0, 100), _row("5", 300, 100), _row("盖板", 0, 130), _row("检查井预制盖板", 0, 160), _row("5", 300, 160)]
    assert find_box("5", rows, row_label="检查井预制盖板") is None
    assert find_box("5", rows[3:], row_label="检查井预制盖板") == (300, 160, 310, 180)
    three = [_row("检查井", 0, 100), _row("预制", 0, 130), _row("盖板", 0, 160), _row("5", 300, 160)]
    twin = [_row("检查井", 0, 300), _row("圆形", 150, 300), _row("预制", 0, 330), _row("加厚", 150, 330), _row("盖板", 0, 360), _row("5", 300, 360)]
    assert find_box("5", three, row_label="检查井预制盖板") == (300, 160, 310, 180)
    assert find_box("5", [*three, *twin], row_label="检查井预制盖板") is None


def test_wrapped_cell_with_another_cell_beside_it_counts_too() -> None:
    rows = [_row("T01", 0, 100), _row("检查井预制", 100, 100), _row("5", 300, 100), _row("盖板", 100, 130),
            _row("T02", 0, 160), _row("检查井预制盖板", 100, 160), _row("5", 300, 160)]
    assert find_box("检查井预制盖板", rows) is None
    # 上下两格的 1 和 2 不是 12
    rows = [_row("A", 0, 0), _row("1", 100, 0), _row("B", 0, 30), _row("2", 100, 30), _row("C", 0, 60), _row("12", 100, 60)]
    assert find_box("12", rows) == (100, 60, 120, 80)


def test_text_wrapped_in_its_cell_counts_as_a_second_place() -> None:
    rows = [_row("T01", 0, 100), _row("检查井预制", 100, 100), _row("盖板", 100, 130), _row("T02", 0, 160), _row("检查井预制盖板", 100, 160)]
    assert find_box("检查井预制盖板", rows) is None
    assert find_box("检查井预制盖板", rows[3:]) == (100, 160, 170, 180)


def test_short_text_is_not_glued_from_two_lines() -> None:
    rows = [_row("1", 0, 0), _row("Pompe", 100, 0), _row("2", 0, 30), _row("Vanne", 100, 30)]
    assert find_box("Pompe 2", rows) is None
    assert find_box("Regard de visite 1", [_row("Regard de visite l", 0, 0), _row("Regard de visite 10", 0, 30), _row("1", 300, 30)]) == (0, 0, 180, 20)


def test_another_word_is_not_a_misread_one() -> None:
    assert find_box("Diamètre amont 1200 mm", [_row("Diametre amont 12OO mm", 0, 0), _row("Diametre aval 1200 mm", 0, 30)]) == (0, 0, 220, 20)
    assert find_box("Niveau supérieur 1200 mm", [_row("Niveau superleur 125 mm", 0, 0), _row("Niveau inferieur 1200 mm", 0, 30)]) is None
    assert find_box("DN 1200 zone sud", [_row("DN 125 zone sud", 0, 0), _row("DN 1200 zone nord", 0, 30)]) is None
    assert find_box("Collecteur de la zone est", [_row("Collecteur de la zone ouest", 0, 0)]) is None
    assert find_box("Cote intérieure 1200 mm", [_row("Cote interieure 125 mm", 0, 0), _row("Cote exterieure 1200 mm", 0, 30)]) is None
    assert find_box("Diamètre EU 1200 mm", [_row("Diametre EP 1200 mm", 0, 0)]) is None
    assert find_box("Regards type A", [_row("Regards type B", 0, 0)]) is None
    assert find_box("Mur intérieur de la station", [_row("Mur exterieur de la station", 0, 0)]) is None
    assert find_box("干管上游检查井的井底标高", [_row("干管下游检查井的井底标高", 0, 0)]) is None
    assert find_box("Niveau du terrain naturel côté amont", [_row("Niveau du terrain naturel cote aval", 0, 0)]) is None


def test_misread_twin_counts_as_a_second_place() -> None:
    rows = [_row("La pompe principale est arretee", 0, 0), _row("La pompe princlpale est arretee", 0, 500)]
    assert find_box("La pompe principale est arrêtée", rows) is None


def test_separators_between_digits_must_agree() -> None:
    assert find_box("12 500", [_row("Vanne", 0, 0), _row("12", 100, 0), _row("500", 200, 0)]) is None
    assert find_box("312", [_row("3 12 45", 0, 0)]) is None
    assert find_box("12/05", [_row("1205", 0, 0)]) is None
    assert find_box("25", [_row("2/5", 0, 0)]) is None
    assert find_box("12500", [_row("12 500", 0, 0)]) == (0, 0, 60, 20)
    assert find_box("Vanne 12 500", [_row("Vanne", 0, 0), _row("12", 100, 0), _row("500", 200, 0)]) == (0, 0, 230, 20)


def test_numbers_are_not_glued_from_two_cells_or_two_lines() -> None:
    assert find_box("12", [_row("1", 0, 0), _row("2", 100, 0)]) is None
    assert find_box("12", [_row("total 1", 0, 0), _row("2 pompes", 0, 30)]) is None
    assert find_box("1 2", [_row("1", 0, 0), _row("2", 100, 0)]) == (0, 0, 110, 20)


def test_another_number_is_not_accepted() -> None:
    assert find_box("sur 60 regards de visite.", [_row("sur 160 regards de vlsite.", 0, 0)]) is None
    assert find_box("60 regards de visite.", [_row("sur 160 regards de vlsite.", 0, 0)]) is None
    assert find_box("sur 1,5 mètre de large", [_row("sur 15 metre de iarge", 0, 0)]) is None
    assert find_box("1,5", [_row("15", 0, 0)]) is None
    assert find_box("15", [_row("1,5", 0, 0)]) is None


def test_contents_page_dots_are_not_a_cut() -> None:
    rows = [_row("Generalites", 0, 0), _row("12", 500, 0), _row("Page", 0, 900), _row("14", 500, 900)]
    assert find_box("Généralités ........ 12", rows) == (0, 0, 520, 20)
    assert find_box("Généralités ........ 14", rows) is None


def test_part_of_a_word_is_not_a_match() -> None:
    assert find_box("рост", [_row("прост", 0, 0)]) is None
    assert find_box("水泵", [_row("潜水泵站", 0, 0)]) == (0, 0, 40, 20)


def test_dense_page_is_fast() -> None:
    page = PageText([_row(f"Regard numero {n} du collecteur principal de la zone nord", 0, 30 * n) for n in range(600)])
    begin = time.process_time()
    for n in range(30):
        assert page.find_box(f"La conduite {n + 700} est posee a {n} metres sous la chaussee neuve") is None
        assert page.find_box("La vanne du collecteur est posee sous la chaussee de la zone neuve") is None
    assert time.process_time() - begin < 10


def test_tilted_scan_keeps_cells_on_their_row() -> None:
    rows = [_row(text, 300 * column, 100 + 30 * line + 8 * column, 60) for line, cells in enumerate([["A1", "70", "80"], ["B1", "70", "90"]])
            for column, text in enumerate(cells)]
    assert find_box("70", rows, row_label="B1") == (300, 138, 360, 158)


def test_steeper_scan_is_levelled_by_its_long_lines() -> None:
    line = _row("Le débit", 0, 0, 600, words=[{"text": "Le", "box": [0, 0, 20, 20]}, {"text": "débit", "box": [550, 10, 600, 30]}])
    rows = [line, *(_row(text, 500 * column, 100 + 30 * number + 11 * column, 60)
                    for number, cells in enumerate([["A1", "70", "80"], ["B1", "70", "90"]]) for column, text in enumerate(cells))]
    assert find_box("B1 70 90", rows) == (0, 130, 1060, 172)


def test_misread_unit_does_not_hide_a_sentence_with_the_right_numbers() -> None:
    rows = [_row("Le debit de pointe attelnt 164,83 1/s pour une pente de 0,74 %.", 0, 0), _row("Le debit de pointe atteint 164,88 l/s pour une pente de 0,74 %.", 0, 40)]
    assert find_box("Le débit de pointe atteint 164,83 l/s pour une pente de 0,74 %.", rows) == (0, 0, 630, 20)


def test_word_boxes_narrow_the_box_only_when_they_fit() -> None:
    words = [{"text": "Débit", "box": [0, 0, 50, 20]}, {"text": "7201", "box": [60, 0, 100, 20]}]
    assert find_box("7201", [_row("Débit 7201", 0, 0, words=words)]) == (60, 0, 100, 20)
    assert find_box("7201", [_row("Débit 7201", 500, 500, words=words)]) == (500, 500, 600, 520)     # 分字的框没跟着换算
    assert find_box("Débit 7201", [_row("Débit 7201", 500, 500, words=words)]) == (500, 500, 600, 520)


def test_broken_rows_do_not_raise() -> None:
    rows: list[dict[str, Any]] = [{}, {"source_text": "7201"}, {"source_text": "7201", "display_box": [1, 2]}, {"source_text": "7201", "display_box": [None] * 4}, {"source_text": None, "words": [None, {}]}]
    assert find_box("7201", rows) is None
    assert find_box("7201", []) is None


@pytest.mark.parametrize(("level", "key"), [(LEVEL_STANDARD, "issues"), (LEVEL_STRICT, "blocking_issues")])
def test_copied_text_reaches_the_issue(level: str, key: str) -> None:
    item = {"problem": "数字变了", "source_text": " 227,27 ", "translated_text": 22727, "row_label": None}
    issue = parse_pdf_review_result(json.dumps({"pass": False, key: [item, {"problem": "旧写法"}]}), level=level).blocking_issues
    assert (issue[0].source_text, issue[0].translated_text, issue[0].row_label) == ("227,27", "22727", "")
    assert (issue[1].source_text, issue[1].translated_text) == ("", "")
