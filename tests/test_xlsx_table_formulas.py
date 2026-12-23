"""Excel「表格」定义里的计算列、汇总行公式，和各格的公式一起换字，或者都不换（用户加行时 Excel 照定义填）。"""

from __future__ import annotations

import zipfile
from pathlib import Path

import openpyxl
import pytest
from openpyxl.worksheet.table import Table, TableFormula

from core.xlsx_formula_text import _same_but_rows, _split_rows
from tests.test_xlsx_formula_swap import _write

CELL = 'IF(A{0}="合格",1,0)'


def _table(path: Path, column: str, cells: list[str | None], states=("合格", "不合格", "合格"), total: str | None = None) -> Path:
    """A 列状态、B 列空、C 列空、D 列计算列；``column`` 是定义里的公式，``cells`` 是各格实际的公式。"""
    book = openpyxl.Workbook()
    sheet = book.active
    for row in (["状态", "甲列", "乙列", "结论"], *([state] for state in states), *([["合计"]] if total else [])):
        sheet.append(row)
    for row, formula in enumerate(cells, 2):
        sheet[f"D{row}"] = formula and "=" + formula
    table = Table(displayName="Items", ref=f"A1:D{len(states) + 1 + bool(total)}", totalsRowCount=1 if total else None)
    table._initialise_columns()
    for item, header in zip(table.tableColumns, ("状态", "甲列", "乙列", "结论"), strict=True):
        item.name = header
    table.tableColumns[3].calculatedColumnFormula = TableFormula(attr_text=column)
    if total:
        sheet[f"D{len(states) + 2}"] = "=" + total
        table.tableColumns[3].totalsRowFunction = "custom"
        table.tableColumns[3].totalsRowFormula = TableFormula(attr_text=total)
    sheet.add_table(table)
    book.save(path)
    return path


def _definition(path: Path) -> tuple[str, str | None]:
    column = openpyxl.load_workbook(path).worksheets[0].tables["Items"].tableColumns[3]
    return column.calculatedColumnFormula.attr_text, column.totalsRowFormula and column.totalsRowFormula.attr_text


@pytest.mark.parametrize("only", [True, False])
@pytest.mark.parametrize("anchor", [2, 3])
def test_column_and_totals_definitions_follow_the_cells(tmp_path: Path, only: bool, anchor: int) -> None:
    path = _table(tmp_path / "a.xlsx", CELL.format(anchor), [CELL.format(row) for row in (2, 3, 4)], total='COUNTIF(A2:A4,"合格")')
    formulas, items = _write(path, output_translation_only=only)
    new = "Pass" if only else "合格\nPass"
    assert [formulas[f"D{row}"] for row in (2, 3, 4)] == [f'=IF(A{row}="{new}",1,0)' for row in (2, 3, 4)]
    assert _definition(path) == (f'IF(A{anchor}="{new}",1,0)', f'COUNTIF(A2:A4,"{new}")')
    assert {item["severity"] for item in items} == {"info"}


@pytest.mark.parametrize(
    ("column", "cells", "states"),
    [
        ('IF(A2="合格",2,0)', [CELL.format(row) for row in (2, 3, 4)], ("合格", "不合格", "合格")),  # 定义和各格不是同一条
        ('IF(B2="合格",1,0)', [CELL.format(row) for row in (2, 3, 4)], ("合格", "不合格", "合格")),  # 比的不是同一列
        (CELL.format(2), [CELL.format(row) for row in (2, 3, 4)], ("合格", "合格 ", "合格")),  # 有一行没把握
    ],
)
def test_whole_column_stays_when_definition_and_cells_cannot_change_together(tmp_path: Path, column: str, cells, states) -> None:
    path = _table(tmp_path / "a.xlsx", column, cells, states)
    formulas, items = _write(path)
    assert [formulas[f"D{row}"] for row in (2, 3, 4)] == ["=" + cell for cell in cells]
    assert _definition(path)[0] == column
    assert [(item["cell"], item["severity"]) for item in items] == [("D2", "needs_review")]
    assert "同样的公式共 3 格" in items[0]["action"]


def test_whole_column_stays_when_the_cells_like_the_definition_are_unsure(tmp_path: Path) -> None:
    cells = [CELL.format(2), 'IF($A3="合格",1,0)', 'IF($A4="合格",1,0)']
    path = _table(tmp_path / "a.xlsx", CELL.format(2), cells, ("合格 ", "合格", "合格"))
    formulas, items = _write(path)
    assert [formulas[f"D{row}"] for row in (2, 3, 4)] == ["=" + cell for cell in cells]
    assert _definition(path)[0] == CELL.format(2)
    assert {item["severity"] for item in items} == {"needs_review"}


@pytest.mark.parametrize("swap", [True, False])
@pytest.mark.parametrize("elsewhere", [None, 'COUNTIF(A2:A4,"合格")'])
@pytest.mark.parametrize("cells", [[], ["A2", "A3", "A4"]])
def test_definition_is_listed_when_no_cell_of_the_column_speaks_for_it(tmp_path: Path, cells, elsewhere: str | None, swap: bool) -> None:
    path = _table(tmp_path / "a.xlsx", CELL.format(2), cells)
    if elsewhere:
        book = openpyxl.load_workbook(path)
        book.active["F1"] = "=" + elsewhere
        book.save(path)
    _formulas, items = _write(path, swap=swap)
    assert _definition(path)[0] == CELL.format(2)
    (item,) = [item for item in items if item["cell"] == "D2"]
    assert item["severity"] == "needs_review" and "表格自动填充的公式" in item["action"]


def test_totals_formula_left_from_a_hidden_totals_row_is_listed(tmp_path: Path) -> None:
    path = _table(tmp_path / "a.xlsx", "A2", ["A2", "A3", "A4"])
    book = openpyxl.load_workbook(path)
    book.active.tables["Items"].tableColumns[3].totalsRowFormula = TableFormula(attr_text='COUNTIF(A2:A4,"合格")')
    book.save(path)
    _formulas, items = _write(path)
    assert [(item["cell"], item["severity"]) for item in items] == [("D5", "needs_review")]


@pytest.mark.parametrize("last_matches", [True, False])
def test_formula_filled_across_two_columns_changes_only_when_both_definitions_can(tmp_path: Path, last_matches: bool) -> None:
    """C、D 两列共用一条公式：D 列的定义对不上时，C 列也不换。"""
    path = _table(tmp_path / "a.xlsx", CELL.format("2") if last_matches else 'IF($A2="合格",2,0)', [])
    book = openpyxl.load_workbook(path)
    columns = book.active.tables["Items"].tableColumns
    shared = 'IF($A2="合格",1,0)'
    columns[2].calculatedColumnFormula = TableFormula(attr_text=shared)
    if last_matches:
        columns[3].calculatedColumnFormula = TableFormula(attr_text=shared)
    for row in (2, 3, 4):
        for column in "CD":
            book.active[f"{column}{row}"] = "=1"
    book.save(path)
    with zipfile.ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    xml = parts["xl/worksheets/sheet1.xml"].decode().replace("<f>1</f>", f'<f t="shared" si="0" ref="C2:D4">{shared}</f>', 1)
    parts["xl/worksheets/sheet1.xml"] = xml.replace("<f>1</f>", '<f t="shared" si="0"/>').encode()
    with zipfile.ZipFile(path, "w") as package:
        for name, data in parts.items():
            package.writestr(name, data)
    formulas, _items = _write(path)
    columns = openpyxl.load_workbook(path).worksheets[0].tables["Items"].tableColumns
    word = "Pass" if last_matches else "合格"
    assert formulas["D4"] == f'=IF($A4="{word}",1,0)'
    assert columns[2].calculatedColumnFormula.attr_text == f'IF($A2="{word}",1,0)'


def test_a_cell_the_user_changed_does_not_hold_back_the_column(tmp_path: Path) -> None:
    other = 'COUNTIF(A2:A4,"不合格")'
    path = _table(tmp_path / "a.xlsx", CELL.format(2), [CELL.format(2), other, CELL.format(4)])
    formulas, _items = _write(path)
    assert [formulas[f"D{row}"] for row in (2, 3, 4)] == ['=IF(A2="Pass",1,0)', '=COUNTIF(A2:A4,"Fail")', '=IF(A4="Pass",1,0)']
    assert _definition(path)[0] == 'IF(A2="Pass",1,0)'


def test_unfinished_output_keeps_the_definition(tmp_path: Path) -> None:
    path = _table(tmp_path / "a.xlsx", CELL.format(2), [CELL.format(row) for row in (2, 3, 4)])
    _write(path, swap=False)
    assert _definition(path)[0] == CELL.format(2)


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("A2+B2", "A9+B9", True),
        ("A2+B2", "A9+B8", False),
        ("A$2+B2", "A$2+B3", True),
        ("A$2", "A$3", False),
        ("A2", "$A2", False),
        ('A2="A2"', 'A3="A3"', False),
        ("LOG10(A2)", "LOG11(A3)", False),
        ("'A2'!A2", "'A3'!A3", False),
        ("SUM(A:A)", "SUM(A:A)", True),
    ],
)
def test_same_formula_on_another_row(one: str, other: str, same: bool) -> None:
    assert _same_but_rows(_split_rows(one), _split_rows(other)) is same
