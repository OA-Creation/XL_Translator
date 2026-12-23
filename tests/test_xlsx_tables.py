"""Excel「表格」的列名和用到列名的公式跟着标题格的译文走（core/xlsx_tables.py）。"""

from __future__ import annotations

import re
import shutil
import zipfile
from pathlib import Path

import openpyxl
import pytest
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula
from openpyxl.worksheet.table import Table, TableFormula

from core.excel_coverage import build_excel_coverage_plan
from core.resume_detection import baseline_missing_source_texts
from core.xlsx_patcher import write_bilingual_workbook
from core.xlsx_tables import rewrite_structured_references

RENAMES = {"items": {"名称": "名称\nName", "数量": "Qty [pcs]", "a]b": "C#"}}


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("SUM(Items[数量])", "SUM(Items[Qty '[pcs']])"),
        ("items[[#This Row],[数量]]*2", "items[[#This Row],[Qty '[pcs']]]*2"),
        ("Items[@数量]+Items[@[名称]]", "Items[@Qty '[pcs']]+Items[@[名称\nName]]"),
        ("Items[[名称]:[数量]]", "Items[[名称\nName]:[Qty '[pcs']]]"),
        ("Items[[#Headers], [名称]]", "Items[[#Headers], [名称\nName]]"),
        ("SUM(Items[a']b])", "SUM(Items[C'#])"),
        ('INDIRECT("Items[名称]")', 'INDIRECT("Items[名称\nName]")'),
        # 下面这些一个字都不能动
        ('IF(A1="Items[名称]",1,0)', None),
        ("T2[名称]&Items[别的列]&Items[#All]&Items[]", None),
        ("[1]Sheet1!A1+[1]!Items[名称]+Book.xlsx!Items[名称]", None),
        ("'Items[名称]'!A1", None),
        ("Items[名称", None),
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
    table = Table(displayName="Items", ref="A1:C4", totalsRowCount=1)
    table._initialise_columns()
    for column, header in zip(table.tableColumns, headers, strict=True):
        column.name = header
    table.tableColumns[0].totalsRowLabel = "合计"
    table.tableColumns[2].calculatedColumnFormula = TableFormula(attr_text=f"Items[[#This Row],[{headers[1]}]]*2")
    sheet.add_table(table)
    sheet["C2"] = f"=Items[[#This Row],[{headers[1]}]]*2"
    other = book.create_sheet("汇总")
    other["A1"] = f"=SUM(Items[{headers[1]}])"
    book.defined_names["qty"] = DefinedName("qty", attr_text=f"Items[{headers[1]}]")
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
    return [column.name for column in book["清单"].tables["Items"].tableColumns]


def test_bilingual_header_renames_column_and_formulas(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "a.xlsx")
    book, parts, _logs = _write(
        path, {"名称": "Name", "数量": "Quantity", "合计": "Total"}, keep_original_sheets=True
    )
    assert _columns(book) == ["名称\nName", "数量\nQuantity", "合价"]
    assert [cell.value for cell in book["清单"][1]] == ["名称\nName", "数量\nQuantity", "合价"]
    assert book["清单"]["C2"].value == "=Items[[#This Row],[数量\nQuantity]]*2"
    assert book["汇总"]["A1"].value == "=SUM(Items[数量\nQuantity])"
    # 原文分表的公式指向同一张表格，也要跟着改，否则列名找不到
    assert book["汇总_原文"]["A1"].value == "=SUM(Items[数量\nQuantity])"
    assert book["清单_原文"]["A1"].value == "名称"
    assert book.defined_names["qty"].attr_text == "Items[数量\nQuantity]"
    table = parts["xl/tables/table1.xml"].decode()
    assert 'name="名称_x000a_Name"' in table
    assert "Items[[#This Row],[数量\nQuantity]]*2" in table
    assert 'totalsRowLabel="合计_x000a_Total"' in table


def test_duplicate_translations_get_a_number_in_cell_and_column(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "a.xlsx", ("名称", "品名", "Name2"))
    book, _, _logs = _write(path, {"名称": "Name", "品名": "name"}, output_translation_only=True)
    assert _columns(book) == ["Name", "name3", "Name2"]
    assert [cell.value for cell in book["清单"][1]] == ["Name", "name3", "Name2"]
    assert book["汇总"]["A1"].value == "=SUM(Items[name3])"


def test_header_too_long_for_excel_keeps_source(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "a.xlsx")
    book, _, logs = _write(path, {"名称": "N" * 260, "数量": "Quantity"})
    assert _columns(book)[:2] == ["名称", "数量\nQuantity"]
    assert book["清单"]["A1"].value == "名称"
    assert any("清单!A1 是表格的列标题" in line for line in logs)


@pytest.mark.parametrize("source", ["水泵", "合计"])
def test_untouched_headers_leave_table_and_formula_parts_alone(tmp_path: Path, source: str) -> None:
    path = _workbook(tmp_path / "a.xlsx")
    before = _parts(path)
    _book, after, _logs = _write(path, {source: "Translated"})
    assert sorted(name for name in before if before[name] != after[name]) == ["xl/styles.xml", "xl/worksheets/sheet1.xml"]
    assert re.search(rb"<f>Items\[\[#This Row\],\[.+?\]\]\*2</f>", after["xl/worksheets/sheet1.xml"])


@pytest.mark.parametrize("translation_only", [False, True])
def test_unfinished_output_can_still_be_resumed(tmp_path: Path, translation_only: bool) -> None:
    """列名跟着译过、还有一格没译：公式里的列名不同，不算原文件有变化。"""
    source = _workbook(tmp_path / "源.xlsx")
    output = tmp_path / "成品.xlsx"
    translations = {"名称": "Name", "数量": "Quantity", "合价": "Amount", "水泵": "Pump"}
    shutil.copyfile(source, output)
    write_bilingual_workbook(output, translations=translations, target_lang="en", output_translation_only=translation_only)
    book = openpyxl.load_workbook(output)
    assert "Quantity]" in book["汇总"]["A1"].value

    def plan(path: Path):
        return build_excel_coverage_plan(path, target_lang="en", source_lang="zh")

    assert plan(source).value_digest == plan(output).value_digest
    if not translation_only:
        assert baseline_missing_source_texts(source, output, surface="excel", target_lang="en", source_lang="zh") == []
    # 公式真的改了（换了函数，或换了一列）仍然认得出
    for changed in ("=AVERAGE(Items[数量])", "=SUM(Items[合价])"):
        book = openpyxl.load_workbook(source)
        book["汇总"]["A1"] = changed
        book.save(tmp_path / "改过.xlsx")
        assert plan(tmp_path / "改过.xlsx").value_digest != plan(output).value_digest


def _digest(path: Path) -> bytes | None:
    return build_excel_coverage_plan(path, target_lang="en", source_lang="zh").value_digest


def test_array_formulas_compare_by_content(tmp_path: Path) -> None:
    """数组公式、模拟运算表读出来是对象：按内容比，只有列名变了不算变化。"""

    def save(name: str, array: str, ref: str = "E1:E2", table_ref: str = "F1:F3") -> Path:
        path = _workbook(tmp_path / name)
        book = openpyxl.load_workbook(path)
        book["清单"]["E1"] = ArrayFormula(ref, array)
        book["清单"]["F1"] = DataTableFormula(ref=table_ref, dt2D="1", r1="A1", r2="B1")
        book.save(path)
        return path

    source = save("源.xlsx", "=SUM(Items[数量]*2)")
    output = tmp_path / "成品.xlsx"
    shutil.copyfile(source, output)
    write_bilingual_workbook(output, translations={"数量": "Quantity"}, target_lang="en")
    assert "Quantity]" in openpyxl.load_workbook(output)["清单"]["E1"].value.text
    assert _digest(source) == _digest(output)
    for number, changed in enumerate(
        (("=SUM(Items[合价]*2)",), ("=MAX(Items[数量]*2)",), ("=SUM(Items[数量]*2)", "E1:E3"), ("=SUM(Items[数量]*2)", "E1:E2", "F1:F4"))
    ):
        assert _digest(save(f"{number}.xlsx", *changed)) != _digest(output)


def test_renamed_and_escaped_columns_compare_equal(tmp_path: Path) -> None:
    """重名加序号、列名带方括号、``INDIRECT`` 里的列名，译过以后也算没变。"""
    source = _workbook(tmp_path / "源.xlsx")
    book = openpyxl.load_workbook(source)
    book["汇总"]["A2"] = '=SUM(INDIRECT("Items[数量]"))+SUM(Items[[数量]:[合价]])'
    book.save(source)
    output = tmp_path / "成品.xlsx"
    shutil.copyfile(source, output)
    write_bilingual_workbook(
        output, translations={"数量": "Qty [pcs]#", "合价": "Qty [pcs]#"}, target_lang="en", output_translation_only=True
    )
    assert _columns(openpyxl.load_workbook(output)) == ["名称", "Qty [pcs]#", "Qty [pcs]#2"]
    assert _digest(source) == _digest(output)
