"""软件另存的「_原文」副本：隐藏的分表副本也隐藏，跨表公式查的是原文副本。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
import pytest
from openpyxl.workbook.defined_name import DefinedName

from core.xls_converter import convert_with_fallback
from core.xlsx_patcher import write_bilingual_workbook


def test_copy_of_a_hidden_sheet_is_hidden_too(tmp_path: Path) -> None:
    path = tmp_path / "a.xlsx"
    book = openpyxl.Workbook()
    book.active.title = "报价"
    book.active["A1"] = "单价"
    for name, state in (("底价", "hidden"), ("利润", "veryHidden")):
        sheet = book.create_sheet(name)
        sheet["A1"], sheet.sheet_state = "金额", state
    book.save(path)

    write_bilingual_workbook(path, translations={"单价": "Price", "金额": "Amount"}, target_lang="en", keep_original_sheets=True)

    assert {sheet.title: sheet.sheet_state for sheet in openpyxl.load_workbook(path)} == {
        "报价": "visible", "底价": "hidden", "利润": "veryHidden",
        "报价_原文": "visible", "底价_原文": "hidden", "利润_原文": "veryHidden",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("levels", "expected"),
    [((0, 1, 2), ["visible", "hidden", "veryHidden"]), ((1, 2), ["hidden", "veryHidden", "visible"])],
)
def test_xls_compatibility_conversion_keeps_hidden_sheets_hidden(tmp_path: Path, levels, expected) -> None:
    """第二组：看得见的只有图表页，读不出来；隐藏的照样不露，另加一张空表才存得下。"""
    sheets = [SimpleNamespace(name=f"表{level}", visibility=level, nrows=0) for level in levels]
    book = SimpleNamespace(nsheets=len(sheets), datemode=0, sheet_by_index=sheets.__getitem__, release_resources=lambda: None)
    with patch("core.xls_converter._open_xls_with_xlrd", return_value=book):
        converted = convert_with_fallback(tmp_path / "a.xls")
    try:
        assert [sheet.sheet_state for sheet in openpyxl.load_workbook(converted)] == expected
    finally:
        converted.unlink()


def _copy_formulas(path: Path, formulas: list[str], names: dict[str, str] | None = None, local: dict[str, str] | None = None):
    book = openpyxl.Workbook()
    data = book.active
    data.title = "数据"
    for row in [("钢筋", 7), ("水泥", 5)]:
        data.append(row)
    book.create_sheet("2号 表")["A1"] = "钢筋"
    total = book.create_sheet("汇总")
    total["A1"] = "钢筋"
    for row, formula in enumerate(formulas, 1):
        total.cell(row, 2).value = f"={formula}"
    for name, text in (names or {}).items():
        book.defined_names[name] = DefinedName(name, attr_text=text)
    for name, text in (local or {}).items():
        total.defined_names[name] = DefinedName(name, attr_text=text)
    book.save(path)
    write_bilingual_workbook(path, translations={"钢筋": "Rebar", "水泥": "Cement"}, target_lang="en", keep_original_sheets=True)
    result = openpyxl.load_workbook(path)
    assert [cell.value for cell in result["汇总"]["B"]] == [f"={formula}" for formula in formulas]  # 译文表照旧查译文表
    assert result["汇总_原文"]["A1"].value == result["数据_原文"]["A1"].value == "钢筋"
    return [cell.value[1:] for cell in result["汇总_原文"]["B"]]


def test_formulas_on_the_copy_read_the_copies(tmp_path: Path) -> None:
    assert _copy_formulas(
        tmp_path / "a.xlsx",
        ["VLOOKUP(A1,数据!A1:B2,2,FALSE)", "SUMIF('数据'!A:A,A1,数据!B:B)", "COUNTIF('2号 表'!A:A,A1)", "A1&\"数据!A1\""],
    ) == ["VLOOKUP(A1,'数据_原文'!A1:B2,2,FALSE)", "SUMIF('数据_原文'!A:A,A1,'数据_原文'!B:B)", "COUNTIF('2号 表_原文'!A:A,A1)", "A1&\"数据!A1\""]


def test_references_that_are_not_certain_stay(tmp_path: Path) -> None:
    formulas = ['INDIRECT("数据!B1")', "SUM(数据:汇总!B1)", "[1]数据!B1", "VLOOKUP(A1,[1]!价格表,2,FALSE)", "'[1]别的 表'!价格表"]
    assert _copy_formulas(tmp_path / "a.xlsx", formulas, {"价格表": "数据!$A$1:$B$2"}) == formulas


def test_names_pointing_at_a_translated_sheet_are_replaced_by_the_range(tmp_path: Path) -> None:
    names = {"价格表": "数据!$A$1:$B$2", "税率": "0.2", "相对": "数据!A1", "同名": "数据!$A$1"}
    formulas = ["VLOOKUP(A1,价格表,2,FALSE)*税率", "相对", 'A1&"价格表"', "同名"]
    assert _copy_formulas(tmp_path / "a.xlsx", formulas, names, {"同名": "汇总!$A$1"}) == [
        "VLOOKUP(A1,'数据_原文'!$A$1:$B$2,2,FALSE)*税率", "相对", 'A1&"价格表"', "'汇总_原文'!$A$1",
    ]  # fmt: skip


def test_names_written_with_their_sheet_are_not_pointed_at_a_copy_that_lacks_them(tmp_path: Path) -> None:
    book = openpyxl.Workbook()
    book.active.title = "数据"
    book.active["A1"] = "钢筋"
    for name, text in {"单价": "数据!$B$1", "税率": "0.2"}.items():
        book.active.defined_names[name] = DefinedName(name, attr_text=text)
    book.defined_names["币种"] = DefinedName("币种", attr_text="0.9")
    for row, formula in enumerate(["数据!单价*数据!B1", "'数据'!税率*数据!B1", "数据!币种"], 1):
        book.active.cell(row, 3).value = f"={formula}"
    book.save(tmp_path / "a.xlsx")
    write_bilingual_workbook(tmp_path / "a.xlsx", translations={"钢筋": "Rebar"}, target_lang="en", keep_original_sheets=True)
    copy = openpyxl.load_workbook(tmp_path / "a.xlsx")["数据_原文"]
    assert [cell.value for cell in copy["C"]] == ["='数据_原文'!$B$1*'数据_原文'!B1", "='数据'!税率*'数据_原文'!B1", "=数据!币种"]
