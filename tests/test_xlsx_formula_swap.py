"""公式里写死的文字跟着单元格的译文换（core/xlsx_formula_swap.py）。"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import openpyxl
import pytest

from cli.flow import review_count
from core.review_edit.rewrite import drop_confirmed
from core.xlsx_patcher import write_bilingual_workbook
from tests.test_xlsx_formula_text import _review

TRANSLATIONS = {"状态": "State", "合格": "Pass", "不合格": "Fail", "通过": "Pass", "五月五日": "May 5", '甲"乙': 'A"B', "水泵": "Pump"}
STATES = ["状态", "合格", "不合格", "合格", "待定"]


def _book(path: Path, formulas: dict[str, str], states=STATES, other=()) -> Path:
    book = openpyxl.Workbook()
    book.active.title = "数据"
    for row, state in enumerate(states, 1):
        book.active.append([state, row])
    for state in other:
        (book["别的"] if "别的" in book.sheetnames else book.create_sheet("别的")).append([state])
    for cell, value in formulas.items():
        book.active[cell] = value
    book.save(path)
    return path


def _write(path: Path, **kwargs) -> tuple[dict[str, str], list[dict]]:
    """写译文，返回 数据 表 D 列起的公式和复核项。"""
    kwargs = {"output_translation_only": True, "translations": TRANSLATIONS, **kwargs}
    positions: list[dict] = []
    write_bilingual_workbook(path, target_lang="en", review_positions=positions, **kwargs)
    sheet = openpyxl.load_workbook(path).worksheets[0]
    return {c.coordinate: c.value for row in sheet.iter_rows(min_col=4) for c in row if c.value is not None}, positions


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ('COUNTIF(A:A,"合格")', 'COUNTIF(A:A,"@")'),
        ('COUNTIF($A$1:$A$5,"<>合格")+COUNTIF(A1:A5,"=合格")', 'COUNTIF($A$1:$A$5,"<>@")+COUNTIF(A1:A5,"=@")'),
        ('SUMIFS(B:B,A:A,"合格",B:B,">1")', 'SUMIFS(B:B,A:A,"@",B:B,">1")'),
        ('COUNTIFS(A:A,"合格",A:A,"<>待定",B:B,"<>")', 'COUNTIFS(A:A,"@",A:A,"<>待定",B:B,"<>")'),
        ('_xlfn.MAXIFS(B:B,数据!A:A,"合格")', '_xlfn.MAXIFS(B:B,数据!A:A,"@")'),
        ('MATCH("合格",A1:A5,0)', 'MATCH("@",A1:A5,0)'),
        ('VLOOKUP("合格",\'数据\'!A1:B5,2,FALSE)', 'VLOOKUP("@",\'数据\'!A1:B5,2,FALSE)'),
        ('VLOOKUP("合格",A1:B5,2,FALSE())', 'VLOOKUP("@",A1:B5,2,FALSE())'),
        ('IF( A2 = "合格" ,1,0)', 'IF( A2 = "@" ,1,0)'),
        ('SUMPRODUCT(("合格"=A1:A5)*B1:B5)', 'SUMPRODUCT(("@"=A1:A5)*B1:B5)'),
        ('IF(A3="合格",1,0)', 'IF(A3="@",1,0)'),  # 这一行是「不合格」，同一列有「合格」
    ],
)
@pytest.mark.parametrize("only", [True, False])
def test_text_compared_with_translated_cells_becomes_the_whole_cell_text(tmp_path: Path, formula: str, expected: str, only: bool) -> None:
    formulas, items = _write(_book(tmp_path / "a.xlsx", {"D1": f"={formula}"}), output_translation_only=only)
    assert formulas == {"D1": "=" + expected.replace("@", "Pass" if only else "合格\nPass")}
    (item,) = items
    assert (item["category"], item["severity"], item["excerpt"]) == ("formula_text_replaced", "info", f"={formula}")
    assert "已跟着单元格的译文改成「" in item["action"] and ("Pass」" if only else "合格 / Pass」") in item["action"]


@pytest.mark.parametrize(
    "formula",
    [
        'COUNTIF(A:A,"*合格*")', 'COUNTIF(A:A,"合格"&"")', 'IF(A2&""="合格",1,0)', 'IF(LEFT(A2,2)="合格",1,0)', 'IF(B2>3,"合格","不合格")',
        'COUNTIF(INDIRECT("A:A"),"合格")', 'COUNTIF(状态列,"合格")', 'COUNTIF([1]数据!A:A,"合格")', 'IF(数据:别的!A2="合格",1,0)',
        'COUNTIF(没有!A:A,"合格")', 'MATCH("合格",A1:A5,1)', 'MATCH("合格",A1:A5)', 'VLOOKUP("合格",A1:B5,2)', 'VLOOKUP("合格",B1:C5,2,0)',
        'MATCH(A2,{"合格","不合格"},0)', 'IF(A2>"合格",1,0)', 'IF(-A2="合格",1,0)', 'IF(A2="合格"&"",1,0)', 'IF(A1:A5 A2="合格",1,0)',
        'COUNTIF(A:A,"合格")+COUNTIF(A:A,"*合格")', '((IF(A2="合格"', 'COUNTIFS(A:A,"合格",A:A,"<龙")', 'COUNTIFS(A:A,"合格",A:A,"*s")', 'COUNTIF(A:A,"合格")+COUNTIF(A:A,"Fail")',
        'IF(ZT="合格",1,0)', 'COUNTIF(A:A,"五月五日")', 'SEARCH("合格",A2)',
    ],
)  # fmt: skip
def test_formula_stays_and_is_listed_when_unsure(tmp_path: Path, formula: str) -> None:
    path = _book(tmp_path / "a.xlsx", {"D1": f"={formula}"}, [*STATES, "五月五日"], other=["合格"])
    formulas, items = _write(path)
    assert formulas == {"D1": f"={formula}"}
    assert [(item["cell"], item["category"], item["severity"]) for item in items] == [("D1", "formula_text_mismatch", "needs_review")]


@pytest.mark.parametrize("extra", ["通过", "Pass", "pass", "合格 ", "ＰＡＳＳ", '=IF(B1=1,"合格","")'])
def test_range_where_the_new_text_would_count_something_else_is_left_alone(tmp_path: Path, extra: str) -> None:
    """两个原文译成同一个词、本来就有这个词、只差空格或全角、还会重算出文字的公式：换了会多数或少数。"""
    formulas = {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(A1:A5,"合格")'}
    formulas, items = _write(_book(tmp_path / "a.xlsx", formulas, [*STATES, extra]))
    assert formulas == {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(A1:A5,"Pass")'}  # 只有范围里碰上的才不换
    assert {item["cell"]: item["severity"] for item in items if item["cell"] != "A6"} == {"D1": "needs_review", "D2": "info"}


def test_too_long_or_special_new_text_is_not_used(tmp_path: Path) -> None:
    for number, new in enumerate(("P" * 256, "Pass*", "=Pass", ">Pass", "5 mai", "2026-01-02", "TRUE")):
        path = _book(tmp_path / f"{number}.xlsx", {"D1": '=COUNTIF(A:A,"合格")', "D2": '=IF(A2="合格",1,0)'})
        formulas, _ = _write(path, translations={"合格": new})
        assert formulas["D1"] == '=COUNTIF(A:A,"合格")'
        assert (formulas["D2"] == '=IF(A2="合格",1,0)') == (len(new) > 255)  # 等号比较不看通配符和日期


def test_quotes_in_the_text_are_kept_doubled(tmp_path: Path) -> None:
    formulas, _ = _write(_book(tmp_path / "a.xlsx", {"D1": '=COUNTIF(A:A,"甲""乙")'}, ['甲"乙']))
    assert formulas == {"D1": '=COUNTIF(A:A,"A""B")'}


def test_range_without_translated_cells_needs_nothing(tmp_path: Path) -> None:
    path = _book(tmp_path / "a.xlsx", {"D1": '=COUNTIF(A:A,"合格")'}, other=["合格"])
    formulas, items = _write(path, allowed_positions={"别的": {"A1"}})
    assert formulas == {"D1": '=COUNTIF(A:A,"合格")'} and items == []


def _shared(path: Path, ref: str, text: str) -> Path:
    """把 D 列改成共用一条公式。"""
    book = openpyxl.load_workbook(path)
    for row in range(1, 6):
        book.worksheets[0][f"D{row}"] = f"={row}"
    book.save(path)
    with zipfile.ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    xml = parts["xl/worksheets/sheet1.xml"].decode()
    xml = xml.replace("<f>1</f>", f'<f t="shared" si="0" ref="{ref}">{text}</f>')
    parts["xl/worksheets/sheet1.xml"] = re.sub(r"<f>\d</f>", '<f t="shared" si="0"/>', xml).encode()
    with zipfile.ZipFile(path, "w") as package:
        for name, data in parts.items():
            package.writestr(name, data)
    return path


@pytest.mark.parametrize(("last", "swapped"), [("待定", True), ("通过", False)])
def test_shared_formula_is_checked_for_every_cell_it_fills(tmp_path: Path, last: str, swapped: bool) -> None:
    path = _shared(_book(tmp_path / "a.xlsx", {}, [*STATES[:4], last]), "D1:D5", 'IF(A1="合格",1,0)')
    formulas, items = _write(path)
    assert (formulas["D1"], formulas["D5"]) == tuple(f'=IF(A{row}="{"Pass" if swapped else "合格"}",1,0)' for row in (1, 5))
    assert [(item["cell"], item["severity"]) for item in items] == [("D1", "info" if swapped else "needs_review")]
    assert "同样的公式共 5 格" in items[0]["action"]


def test_workbook_recalculates_on_open_only_when_a_formula_changed(tmp_path: Path) -> None:
    for name, formula, expected in (("a", '=COUNTIF(A:A,"合格")', True), ("b", '=COUNTIF(A:A,"*合格")', False)):
        path = _book(tmp_path / f"{name}.xlsx", {"D1": formula})
        with zipfile.ZipFile(path) as package:
            parts = {part: package.read(part) for part in package.namelist()}
        parts["xl/workbook.xml"] = re.sub(rb"<calcPr[^>]*/>", b"", parts["xl/workbook.xml"])
        with zipfile.ZipFile(path, "w") as package:
            for part, data in parts.items():
                package.writestr(part, data)
        _write(path)
        with zipfile.ZipFile(path) as package:
            assert (b'<calcPr fullCalcOnLoad="1"/>' in package.read("xl/workbook.xml")) == expected


def test_kept_original_sheet_follows_only_the_sheets_that_were_translated(tmp_path: Path) -> None:
    path = _book(tmp_path / "a.xlsx", {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(别的!A:A,"合格")'}, other=["合格"])
    _write(path, keep_original_sheets=True)
    sheet = openpyxl.load_workbook(path)["数据_原文"]
    assert (sheet["D1"].value, sheet["D2"].value) == ('=COUNTIF(A:A,"合格")', '=COUNTIF(别的!A:A,"Pass")')


@pytest.mark.parametrize("second", ["待定", "通过"])
def test_resume_starts_again_from_the_original_formula(tmp_path: Path, second: str) -> None:
    """上次换过的公式：仍然成立就保持；补译以后撞车的，换回原文件里的写法并列出来。"""
    source = _book(tmp_path / "a.xlsx", {"D1": '=COUNTIF(A:A,"合格")', "D2": "=B1"}, ["合格", second])
    done = _book(tmp_path / "b.xlsx", {"D1": '=COUNTIF(A:A,"Pass")', "D2": "=B1"}, ["Pass", second])
    formulas, items = _write(done, allowed_positions={"数据": {"A2"}}, original_path=source)
    swapped = second == "待定"
    assert formulas["D1"] == ('=COUNTIF(A:A,"Pass")' if swapped else '=COUNTIF(A:A,"合格")')
    assert [(item["excerpt"], item["severity"]) for item in items] == [('=COUNTIF(A:A,"合格")', "info" if swapped else "needs_review")]


def _resumable(source: Path, output: Path) -> bool:
    from core.resume_detection import baseline_missing_source_texts

    return baseline_missing_source_texts(source, output, surface="excel", target_lang="en", source_lang="zh") == []


@pytest.mark.parametrize(
    ("old", "new", "usable"),
    [
        ('COUNTIF(A:A,"<>合格")', None, True),
        ('COUNTIF(A:A,"合格")', 'COUNTIF(A:A,"不合格")', False),
        ('COUNTIF(A:A,"合格")', 'COUNTIF(A:A,"")', False),
        ('COUNTIF(A:A,"合格")', 'COUNTIF(B:B,"合格")', False),
        ('COUNTIF(A:A,"合格")', 'COUNTIF(A:A,"合格")+1', False),
        ('_xlfn.DISPIMG("ID_AAA",1)', '_xlfn.DISPIMG("ID_BBB",1)', False),
    ],
)
def test_last_output_is_resumed_only_when_nothing_but_our_swaps_differs(
    tmp_path: Path, old: str, new: str | None, usable: bool
) -> None:
    source = _book(tmp_path / "a.xlsx", {"D1": f"={old}"})
    output = _book(tmp_path / "b.xlsx", {"D1": f"={old}"})
    _write(output, output_translation_only=False)
    assert _resumable(source, output)
    if new is not None:
        assert _resumable(_book(tmp_path / "c.xlsx", {"D1": f"={new}"}), output) == usable


@pytest.mark.parametrize("cell", ["D1", "D5"])
def test_changing_one_cell_of_a_filled_formula_is_noticed_on_resume(tmp_path: Path, cell: str) -> None:
    output = _shared(_book(tmp_path / "b.xlsx", {}), "D1:D5", 'IF(A1="合格",1,0)')
    _write(output, output_translation_only=False)
    formulas = {f"D{row}": f'=IF(A{row}="合格",1,0)' for row in range(1, 6)}
    assert _resumable(_book(tmp_path / "a.xlsx", formulas), output)
    formulas[cell] = formulas[cell].replace("合格", "不合格")
    assert not _resumable(_book(tmp_path / "c.xlsx", formulas), output)


def test_kept_original_sheet_from_last_time_follows_on_resume(tmp_path: Path) -> None:
    formulas = {"D1": '=COUNTIF(别的!A:A,"合格")', "D2": '=COUNTIF(A:A,"合格")'}
    source, output = (_book(tmp_path / name, formulas, other=["合格"]) for name in ("a.xlsx", "b.xlsx"))
    _write(output, translations={"待定": "TBD"}, keep_original_sheets=True)
    _, items = _write(output, allowed_positions={"别的": {"A1"}}, original_path=source)
    sheet = openpyxl.load_workbook(output)["数据_原文"]
    assert (sheet["D1"].value, sheet["D2"].value) == ('=COUNTIF(别的!A:A,"Pass")', '=COUNTIF(A:A,"合格")')
    assert [(item["worksheet"], item["cell"]) for item in items if item["worksheet"] == "数据_原文"] == [("数据_原文", "D1")]


@pytest.mark.parametrize(
    "formula",
    [
        'SUMPRODUCT((A2:A5="合格")*(RIGHT(C2:C5,1)="班"))', 'COUNTIFS(A2:A5,"合格",C2:C5,"*"&F1&"*")', 'IF(A2="合格",LEN(C2),0)',
        'IF(AND(A2="合格",ISNUMBER(FIND("甲",C2))),1,0)', 'COUNTIFS(A2:A5,"合格",C2:C5,"甲"&"*")', 'COUNTIFS(A2:A5,"合格",C2:C5,C3)',
        'COUNTIFS(A2:A5,"合格",E2:E5,"甲")', 'LEN(VLOOKUP("合格",A2:C5,3,FALSE))', 'VLOOKUP("合格",A2:C5,B1,FALSE)',
        'COUNTIF(A2:A5,"合格")+LEN(INDIRECT("C2"))', 'COUNTIF(A2:A5,"合格")+LEN(OFFSET(B2,0,1))', 'IF(A2="合格",IF(C2=C3,1,2),0)',
        'IF(A2="合格",LEN(名称),0)',
    ],
)  # fmt: skip
@pytest.mark.parametrize("only", [True, False])
def test_formula_that_also_reads_translated_cells_elsewhere_is_left_alone(tmp_path: Path, formula: str, only: bool) -> None:
    extra = {**{f"C{row}": "甲班" for row in range(2, 6)}, **{f"E{row}": f"=LEFT(C{row},1)" for row in range(2, 6)}}
    path = _book(tmp_path / "a.xlsx", {"D1": f"={formula}", **extra})
    formulas, items = _write(path, translations={**TRANSLATIONS, "甲班": "Class A"}, output_translation_only=only)
    assert formulas["D1"] == f"={formula}"
    assert [(item["cell"], item["severity"]) for item in items] == [("D1", "needs_review")]


@pytest.mark.parametrize(
    "formula",
    ['IF(A2="合格",B2*2,B3)', 'VLOOKUP("合格",A1:C5,2,0)', 'COUNTIF(A:A,"合格")/COUNTA(A:A)', 'SUMIF(A:A,"合格",A:A)+COUNTBLANK(A1:C5)'],
)
def test_reading_numbers_or_only_counting_cells_does_not_stop_the_swap(tmp_path: Path, formula: str) -> None:
    formulas, items = _write(_book(tmp_path / "a.xlsx", {"D1": f"={formula}", "C2": "水泵"}))
    assert formulas == {"D1": f"={formula}".replace("合格", "Pass")} and [item["severity"] for item in items] == ["info"]


def test_kept_original_sheet_lists_nothing_that_only_reads_itself(tmp_path: Path) -> None:
    formulas = {"D1": '=IF(B1>5,1,"合格")', "D2": '=COUNTIF(A:A,"合格"&"")'}
    _, items = _write(_book(tmp_path / "a.xlsx", formulas), keep_original_sheets=True)
    assert [(item["worksheet"], item["cell"]) for item in items] == [("数据", "D1"), ("数据", "D2")]


def test_resume_without_the_original_formula_swaps_nothing(tmp_path: Path) -> None:
    source = _book(tmp_path / "a.xlsx", {}, ["合格", "合格"])
    done = _book(tmp_path / "b.xlsx", {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(A:A,"Pass")'}, ["Pass", "Pass"])
    formulas, items = _write(done, allowed_positions={}, original_path=source)
    assert formulas == {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(A:A,"Pass")'}
    assert [(item["cell"], item["severity"]) for item in items] == [("D1", "needs_review"), ("D2", "needs_review")]


def test_conditional_formats_and_dropdowns_are_listed_only(tmp_path: Path) -> None:
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.worksheet.datavalidation import DataValidation

    book = openpyxl.load_workbook(_book(tmp_path / "a.xlsx", {}))
    book.active.conditional_formatting.add("A2:A5", FormulaRule(formula=['$A2="合格"']))
    choices = DataValidation(type="list", formula1='"合格,不合格"')
    choices.add("A3:A9")
    book.active.add_data_validation(choices)
    book.save(tmp_path / "a.xlsx")
    _, items = _write(tmp_path / "a.xlsx")
    assert {(item["cell"], item["action"][:6], item["severity"]) for item in items} == {
        ("A2", "条件格式里的", "needs_review"), ("A3", "数据有效性里", "needs_review"),
    }  # fmt: skip


def test_swapped_formulas_are_reported_but_not_counted(tmp_path: Path) -> None:
    _, items = _write(_book(tmp_path / "a.xlsx", {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(A:A,"*合格")'}))
    review = _review(items)
    assert review["counts"] == {"key_info": 2, "formula_text_mismatch": 1} and review["total_count"] == 3
    assert len(review["items"]) == 2 and review_count({"review": review}) == 3
    dropped = drop_confirmed({"review": review}, {"甲"})["review"]
    assert dropped["total_count"] == 1 and "info" not in dropped["counts"]
    only_swapped = _review([item for item in items if item["severity"] == "info"])
    assert only_swapped["total_count"] == 2 == review_count({"review": only_swapped})
