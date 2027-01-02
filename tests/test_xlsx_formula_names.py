"""公式用名称、``表1[列名]``、整行指的是哪些格（core/xlsx_formula_swap.py、core/xlsx_tables.py 的 area）。"""

from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.table import Table

from tests.test_xlsx_formula_swap import _save_results, _write


def _book(path: Path, formula: str, states=("合格", "不合格", "合格"), names: dict[str, str] | None = None, local: dict[str, str] | None = None) -> Path:
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "数据"
    for row in (["状态", "数 量"], *([state, at] for at, state in enumerate(states, 1)), ["合计", 9]):
        sheet.append(row)
    table = Table(displayName="表1", ref=f"A1:B{len(states) + 2}", totalsRowCount=1)
    table._initialise_columns()
    for item, header in zip(table.tableColumns, ("状态", "数 量"), strict=True):
        item.name = header
    sheet.add_table(table)
    for name, reference in (names or {}).items():
        book.defined_names[name] = DefinedName(name, attr_text=reference)
    for name, reference in (local or {}).items():
        sheet.defined_names[name] = DefinedName(name, attr_text=reference)
    sheet["D2"] = f"={formula}"
    book.save(path)
    return path


@pytest.mark.parametrize(
    "formula",
    [
        'COUNTIF(表1[状态],"合格")', 'SUMIF(表1[状态],"合格",表1[数 量])', 'IF(表1[[#This Row],[状态]]="合格",1,0)', 'COUNTIF(表1[],"合格")',
        'COUNTIF(表1[[#All],[状态]],"合格")', 'COUNTIF(表1,"合格")+SUM(表1[[#Totals],[数 量]])', 'COUNTIF(表1[[状态]:[数 量]],"合格")',
        'VLOOKUP("合格",表1,2,0)', 'COUNTIF(状态列,"合格")', 'COUNTIF(整列,"合格")', 'COUNTIF($3:$5,"合格")', "COUNTIF(数据!3:5,\"合格\")",
    ],
)  # fmt: skip
def test_text_compared_through_names_and_table_columns_follows_the_translation(tmp_path: Path, formula: str) -> None:
    path = _book(tmp_path / "a.xlsx", formula, names={"状态列": "数据!$A$2:$A$4", "整列": "'数据'!$A:$A"})
    formulas, items = _write(path, translations={"合格": "Pass", "不合格": "Fail"})
    assert formulas["D2"] == f"={formula}".replace('"合格"', '"Pass"')
    assert [item["severity"] for item in items if item["cell"] == "D2"] == ["info"]


def test_table_column_keeps_working_when_its_title_is_translated(tmp_path: Path) -> None:
    path = _book(tmp_path / "a.xlsx", 'SUMIF(表1[状态],"合格",表1[数 量])')
    formulas, _ = _write(path, translations={"合格": "Pass", "状态": "State", "数 量": "Qty"})
    assert formulas["D2"] == '=SUMIF(表1[State],"Pass",表1[Qty])'


@pytest.mark.parametrize(
    "formula",
    [
        'COUNTIF(表1[没有],"合格")', 'COUNTIF(表2[状态],"合格")', 'COUNTIF(表1[[#没有],[状态]],"合格")', 'COUNTIF(相对,"合格")', 'COUNTIF(算的,"合格")',
        'COUNTIF(表1[状态],"合格")+LEN(表1[[#Headers],[状态]])', 'COUNTIF(这张里会动,"合格")',
    ],
)  # fmt: skip
def test_reference_that_cannot_be_followed_leaves_the_saved_number(tmp_path: Path, formula: str) -> None:
    names = {"相对": "数据!A2:A4", "算的": "OFFSET(数据!$A$1,1,0,3,1)", "只在这张": "数据!$A$2:$A$4", "这张里会动": "数据!$A$2:$A$4"}
    path = _book(tmp_path / "a.xlsx", formula, names=names, local={"只在这张": "数据!$Z$2:$Z$4", "这张里会动": "OFFSET(数据!$Z$1,1,0,3,1)"})  # 本张分表的名称优先
    formulas, items = _write(_save_results(path), translations={"合格": "Pass", "状态": "State"})
    assert formulas["D2"] == 7
    assert [item["category"] for item in items if item["cell"] == "D2"] == ["formula_value_fixed"]
