"""Excel「表格」的列名和用到列名的公式跟着标题格的译文走（core/xlsx_tables.py）。"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import openpyxl
import pytest
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.table import Table, TableFormula

from core.xlsx_patcher import write_bilingual_workbook
from core.xlsx_tables import rewrite_structured_references

RENAMES = {"t1": {"名称": "名称\nName", "数量": "Qty [pcs]", "a]b": "C#"}}


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("SUM(T1[数量])", "SUM(T1[Qty '[pcs']])"),
        ("t1[[#This Row],[数量]]*2", "t1[[#This Row],[Qty '[pcs']]]*2"),
        ("T1[@数量]+T1[@[名称]]", "T1[@Qty '[pcs']]+T1[@[名称\nName]]"),
        ("T1[[名称]:[数量]]", "T1[[名称\nName]:[Qty '[pcs']]]"),
        ("T1[[#Headers], [名称]]", "T1[[#Headers], [名称\nName]]"),
        ("SUM(T1[a']b])", "SUM(T1[C'#])"),
        ('INDIRECT("T1[名称]")', 'INDIRECT("T1[名称\nName]")'),
        # 下面这些一个字都不能动
        ('IF(A1="T1[名称]",1,0)', None),
        ("T2[名称]&T1[别的列]&T1[#All]&T1[]", None),
        ("[1]Sheet1!A1+[1]!T1[名称]+Book.xlsx!T1[名称]", None),
        ("'T1[名称]'!A1", None),
        ("T1[名称", None),
    ],
)
def test_rewrite_structured_references(formula: str, expected: str | None) -> None:
    assert rewrite_structured_references(formula, RENAMES) == (formula if expected is None else expected)


def _workbook(path: Path, headers: tuple[str, ...] = ("名称", "数量", "合价")) -> Path:
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "清单"
    for row in (headers, ("水泵", 3, None), ("风机", 4, None), ("合计", None, None)):
        sheet.append(row)
    table = Table(displayName="T1", ref="A1:C4", totalsRowCount=1)
    table._initialise_columns()
    for column, header in zip(table.tableColumns, headers, strict=True):
        column.name = header
    table.tableColumns[0].totalsRowLabel = "合计"
    table.tableColumns[2].calculatedColumnFormula = TableFormula(attr_text=f"T1[[#This Row],[{headers[1]}]]*2")
    sheet.add_table(table)
    sheet["C2"] = f"=T1[[#This Row],[{headers[1]}]]*2"
    other = book.create_sheet("汇总")
    other["A1"] = f"=SUM(T1[{headers[1]}])"
    book.defined_names["qty"] = DefinedName("qty", attr_text=f"T1[{headers[1]}]")
    book.save(path)
    return path


def _parts(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _write(path: Path, translations: dict[str, str], **kwargs) -> tuple[openpyxl.Workbook, dict[str, bytes], list[str]]:
    logs: list[str] = []
    write_bilingual_workbook(path, translations=translations, target_lang="en", log_callback=logs.append, **kwargs)
    return openpyxl.load_workbook(path), _parts(path), logs


def _columns(book: openpyxl.Workbook) -> list[str]:
    return [column.name for column in book["清单"].tables["T1"].tableColumns]


def test_bilingual_header_renames_column_and_formulas(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "a.xlsx")
    book, parts, _logs = _write(
        path, {"名称": "Name", "数量": "Quantity", "合计": "Total"}, keep_original_sheets=True
    )
    assert _columns(book) == ["名称\nName", "数量\nQuantity", "合价"]
    assert [cell.value for cell in book["清单"][1]] == ["名称\nName", "数量\nQuantity", "合价"]
    assert book["清单"]["C2"].value == "=T1[[#This Row],[数量\nQuantity]]*2"
    assert book["汇总"]["A1"].value == "=SUM(T1[数量\nQuantity])"
    # 原文分表的公式指向同一张表格，也要跟着改，否则列名找不到
    assert book["汇总_原文"]["A1"].value == "=SUM(T1[数量\nQuantity])"
    assert book["清单_原文"]["A1"].value == "名称"
    assert book.defined_names["qty"].attr_text == "T1[数量\nQuantity]"
    table = parts["xl/tables/table1.xml"].decode()
    assert 'name="名称_x000a_Name"' in table
    assert "T1[[#This Row],[数量\nQuantity]]*2" in table
    assert 'totalsRowLabel="合计_x000a_Total"' in table


def test_duplicate_translations_get_a_number_in_cell_and_column(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "a.xlsx", ("名称", "品名", "Name2"))
    book, _parts_, _logs = _write(path, {"名称": "Name", "品名": "name"}, output_translation_only=True)
    assert _columns(book) == ["Name", "name3", "Name2"]
    assert [cell.value for cell in book["清单"][1]] == ["Name", "name3", "Name2"]
    assert book["汇总"]["A1"].value == "=SUM(T1[name3])"


def test_header_too_long_for_excel_keeps_source(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "a.xlsx")
    book, _parts_, logs = _write(path, {"名称": "N" * 260, "数量": "Quantity"})
    assert _columns(book)[:2] == ["名称", "数量\nQuantity"]
    assert book["清单"]["A1"].value == "名称"
    assert any("清单!A1 是表格的列标题" in line for line in logs)


def test_untouched_headers_leave_table_and_formula_parts_alone(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "a.xlsx")
    before = _parts(path)
    _book, after, _logs = _write(path, {"水泵": "Pump"})
    assert sorted(name for name in before if before[name] != after[name]) == ["xl/styles.xml", "xl/worksheets/sheet1.xml"]
    assert re.search(rb"<f>T1\[\[#This Row\],\[.+?\]\]\*2</f>", after["xl/worksheets/sheet1.xml"])
