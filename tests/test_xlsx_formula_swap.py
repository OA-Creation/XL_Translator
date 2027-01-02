"""公式里写死的文字跟着单元格的译文换（core/xlsx_formula_swap.py）。"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import openpyxl
import pytest

from cli.flow import review_count
from core.resume_detection import baseline_missing_source_texts
from core.review_edit.rewrite import drop_confirmed
from core.xlsx_patcher import apply_formula_swaps, write_bilingual_workbook
from tests.test_xlsx_formula_text import _review

TRANSLATIONS = {"状态": "State", "合格": "Pass", "不合格": "Fail", "通过": "Pass", "五月五日": "May 5", '甲"乙': 'A"B', "水泵": "Pump"}
STATES = ["状态", "合格", "不合格", "合格", "待定"]


@pytest.fixture(autouse=True)
def _without_libreoffice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.xlsx_patcher.libreoffice_xls_conversion_available", lambda: False)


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


def _save_results(path: Path, **results: str) -> Path:
    """给每条公式存上计算结果：没写明的是 7；``D1="合格"`` 是文字，``D1=""`` 是空文字。"""
    with zipfile.ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    for name in [name for name in parts if name.startswith("xl/worksheets/sheet")]:

        def store(match: re.Match[str]) -> str:
            saved = results.get(match[1], "7")
            kind = "" if re.fullmatch(r"\d+", saved) else ' t="e"' if saved.startswith("#") else ' t="str"'
            return f'<c r="{match[1]}"{kind}>{match[2]}<v>{saved}</v></c>'

        xml = re.sub(r'<c r="(\w+)"[^>]*>(<f(?:/>| [^>]*/>|[ >].*?</f>))<v\s*(?:/>|></v>)</c>', store, parts[name].decode(), flags=re.S)
        parts[name] = xml.encode()
    with zipfile.ZipFile(path, "w") as package:
        for name, data in parts.items():
            package.writestr(name, data)
    return path


def _write(path: Path, *, swap: bool = True, **kwargs) -> tuple[dict[str, str], list[dict]]:
    """写译文，返回 数据 表 D 列起的公式和复核项。``swap``：整份翻完，把能换的公式换掉。"""
    kwargs = {"output_translation_only": True, "translations": TRANSLATIONS, **kwargs}
    positions: list[dict] = []
    stats: dict = {}
    write_bilingual_workbook(path, target_lang="en", review_positions=positions, stats=stats, **kwargs)
    if swap and (swaps := stats.get("formula_swaps")):
        if swaps.edits or swaps.fixed:
            apply_formula_swaps(path, swaps)
        positions = [item for item in positions if not item["category"].startswith("formula")] + swaps.items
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
        ('IF(+A2="合格",1,0)', 'IF(+A2="@",1,0)'),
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
        'COUNTIF(A:A,"*合格*")', 'COUNTIF(A:A,"合格"&"")', 'IF(A2&""="合格",1,0)', 'IF(LEFT(A2,2)="合格",1,0)',
        'COUNTIF(INDIRECT("A:A"),"合格")', 'IF(LEN( +A2)*2=4,"合格",1)', 'IF((+A2)="合格",1,0)', 'IF("合格"=++LEFT(A2,2),1,0)', 'COUNTIF(状态列,"合格")', 'IF(数据:别的!A2="合格",1,0)',
        'COUNTIF(没有!A:A,"合格")', 'MATCH("合格",A1:A5,1)', 'MATCH("合格",A1:A5)', 'VLOOKUP("合格",A1:B5,2)',
        'MATCH(A2,{"合格","不合格"},0)', 'IF(A2>"合格",1,0)', 'IF(A2="合格"&"",1,0)', 'IF(A1:A5 A2="合格",1,0)',
        'COUNTIF(A:A,"合格")+COUNTIF(A:A,"*合格")', '((IF(A2="合格"', 'COUNTIFS(A:A,"合格",A:A,"<龙")', 'COUNTIFS(A:A,"合格",A:A,"*s")', 'COUNTIF(A:A,"合格")+COUNTIF(A:A,"Fail")',
        'IF(ZT="合格",1,0)', 'COUNTIF(A:A,"五月五日")', 'SEARCH("合格",A2)',
    ],
)  # fmt: skip
def test_formula_becomes_its_saved_number_when_unsure(tmp_path: Path, formula: str) -> None:
    path = _save_results(_book(tmp_path / "a.xlsx", {"D1": f"={formula}"}, [*STATES, "五月五日"], other=["合格"]))
    formulas, items = _write(path)
    assert formulas == {"D1": 7}
    assert [(item["cell"], item["category"], item["severity"]) for item in items] == [("D1", "formula_value_fixed", "info")]
    assert items[0]["action"] == "1 条公式已改为固定数值，以后不再自动计算：D1" and items[0]["excerpt"] == f"={formula}"


@pytest.mark.parametrize("formula", ['COUNTIF(A:A,"合格"&"")', 'IF(LEFT(A2,2)="合格",1,0)'])
def test_formula_without_a_saved_result_stays_and_is_only_reported(tmp_path: Path, formula: str) -> None:
    path, positions, stats = _book(tmp_path / "a.xlsx", {"D1": f"={formula}", "E1": "=D1*2"}), [], {}
    write_bilingual_workbook(path, target_lang="en", translations=TRANSLATIONS, review_positions=positions, stats=stats)
    swaps = stats["formula_swaps"]
    assert (swaps.items, swaps.edits, swaps.fixed, swaps.unfixed) == ([], {}, {}, [("数据", 2, "D1、E1")])


@pytest.mark.parametrize("fails", [False, True])
def test_missing_results_are_computed_from_the_source_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    """没存结果的用 LibreOffice 算原文件；算出错误值的、占好几格的数组公式不用；算不了就照旧留着。"""
    from openpyxl.worksheet.formula import ArrayFormula

    from core.xls_converter import LibreOfficeConversionError

    formulas = {"D1": "=LEN(A2)", "D2": '=新函数(A2)', "D3": '=COUNTIF(A:A,"合格")', "D4": "=D1*2", "E1": ArrayFormula("E1:E2", "=LEN(A2:A3)")}
    path = _book(tmp_path / "a.xlsx", formulas)
    computed = _save_results(_book(tmp_path / "算好.xlsx", formulas), D1="2", D2="#NAME?", E1="2")

    def convert(source: Path) -> Path:
        assert source == path and openpyxl.load_workbook(source).active["A2"].value == "合格"  # 还没写进译文
        if fails:
            raise LibreOfficeConversionError("算不了")
        return computed

    monkeypatch.setattr("core.xlsx_patcher.libreoffice_xls_conversion_available", lambda: True)
    monkeypatch.setattr("core.xlsx_patcher.convert_with_libreoffice", convert)
    written, items = _write(path)
    assert (written["D1"], written["D2"], written["D3"], written["D4"]) == ("=LEN(A2)" if fails else 2, "=新函数(A2)", '=COUNTIF(A:A,"Pass")', "=D1*2")
    assert isinstance(written["E1"], ArrayFormula) and computed.exists() == fails
    assert [item["cell"] for item in items if item["category"] == "formula_value_fixed"] == ([] if fails else ["D1"])


def test_computed_text_follows_the_translation_so_its_readers_become_numbers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    formulas = {"D1": "=A2", "D2": '=IF(D1="合格",1,0)', "D3": '=IF(B2>1,"甲","乙")', "D4": '=IF(D3="甲",1,0)'}
    computed = _save_results(_book(tmp_path / "算好.xlsx", formulas), D1="合格", D2="1", D3="甲", D4="1")
    monkeypatch.setattr("core.xlsx_patcher.libreoffice_xls_conversion_available", lambda: True)
    monkeypatch.setattr("core.xlsx_patcher.convert_with_libreoffice", lambda source: computed)
    written, _ = _write(_book(tmp_path / "a.xlsx", formulas), formula_display_value_backfill=True)
    assert written == {**formulas, "D2": 1}


@pytest.mark.parametrize(("length", "alive"), [(255, True), (256, False)])
def test_lookup_key_longer_than_excel_accepts_is_not_proven(tmp_path: Path, length: int, alive: bool) -> None:
    for number, formula in enumerate(("=VLOOKUP(A2,A:B,2,0)", "=SUMIF(A:A,A2,B:B)", '=COUNTIF(A:A,"="&A2)')):
        path = _save_results(_book(tmp_path / f"{number}.xlsx", {"D1": formula}))
        assert _write(path, translations={"合格": "P" * length})[0] == {"D1": formula if alive else 7}


@pytest.mark.parametrize(("key", "area"), [("数据", "数据_原文"), ("数据_原文", "数据")])
def test_translated_text_looked_up_in_a_kept_original_sheet_is_not_proven(key: str, area: str) -> None:
    from core.xlsx_formula_proof import Unproven, prove
    from core.xlsx_formula_swap import SwapPlanner, tokens_of

    planner = SwapPlanner()
    planner.sheet("数据")
    planner.sheet("数据_原文", untouched=True)
    planner.text_cell("数据", 1, 1, "合格", "Pass")
    with pytest.raises(Unproven):
        prove(planner, tokens_of(f"MATCH({key}!A1,{area}!A:A,0)"), "数据", 1, 4, None)


@pytest.mark.parametrize("extra", ["通过", "Pass", "pass", "合格 ", "ＰＡＳＳ", '=IF(B1=1,"合格","")'])
def test_range_where_the_new_text_would_count_something_else_is_left_alone(tmp_path: Path, extra: str) -> None:
    """两个原文译成同一个词、本来就有这个词、只差空格或全角、还会重算出文字的公式：换了会多数或少数。"""
    formulas = {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(A1:A5,"合格")'}
    formulas, items = _write(_save_results(_book(tmp_path / "a.xlsx", formulas, [*STATES, extra]), A6="合格"), formula_display_value_backfill=False)
    assert formulas == {"D1": 7, "D2": '=COUNTIF(A1:A5,"Pass")'}  # 只有范围里碰上的改成数
    assert {item["cell"]: item["severity"] for item in items if item["cell"] != "A6"} == {"D1": "info", "D2": "info"}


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
    path = _save_results(_shared(_book(tmp_path / "a.xlsx", {}, [*STATES[:4], last]), "D1:D5", 'IF(A1="合格",1,0)'))
    formulas, items = _write(path)
    assert (formulas["D1"], formulas["D5"]) == ('=IF(A1="Pass",1,0)', '=IF(A5="Pass",1,0)' if swapped else 7)
    assert [(item["cell"], item["category"]) for item in items] == [("D1", "formula_text_replaced")] + [("D5", "formula_value_fixed")] * (not swapped)
    assert "同样的公式共 5 格" in items[0]["action"]


@pytest.mark.parametrize(
    "formula",
    [
        'VLOOKUP("合格",B1:B5,1,0)', 'IF(-A2="合格",1,0)', 'IF(A2="",0,B2)', 'IF(LEN(A2)>0,B2,0)', 'COUNTIF([1]数据!A:A,"合格")', 'IF(B2>3,"合格","不合格")',
        'COUNTIF(A:A,"*")', 'IFERROR(A2*B2,0)', 'LOOKUP(9^9,A:B)', 'IF(A2<>B2,1,0)', 'IF(ISBLANK(A2),0,ROUND(B2,1))', 'COUNTIF(A:A,5)',
        'COUNTIFS(C2:C5,C3)', 'VLOOKUP(A2,A:B,2,0)', 'SUMIF(A:A,A5,B:B)', 'SUMPRODUCT((A1:A5=A5)*B1:B5)', 'INDEX(A:B,MATCH(A3,A:A,0),2)',
        'SUMIFS(B:B,A:A,"<>"&A5,B:B,">="&B3)', 'SUM(OFFSET(A1,1,1,2,1))', 'XLOOKUP(A3,A:A,B:B)', 'MATCH(1,(A1:A5=A5)*1,0)',
    ],
)  # fmt: skip
def test_formula_whose_result_cannot_change_stays_alive(tmp_path: Path, formula: str) -> None:
    extra = {f"C{row}": "甲班" for row in range(2, 6)}
    path = _save_results(_book(tmp_path / "a.xlsx", {"D1": f"={formula}", **extra}))
    formulas, items = _write(path, translations={**TRANSLATIONS, "甲班": "Class A", "待定": "Pending"})
    assert formulas == {"D1": f"={formula}"} and items == []


@pytest.mark.parametrize(
    "formula",
    [
        "SUMIF(A:A,A2,B:B)", "IF(A2=A6,1,0)", "COUNTIF(A:A,A:A)", 'VLOOKUP(A6,A:B,2,0)', 'VALUE(SUBSTITUTE(C2,"元",""))*B2', "LEN(A2)*2", 'COUNTIF(A:A,">"&A3)',
        "LOOKUP(A2,A:A,B:B)", "MATCH(A2,A:A)", 'IF(LEN(A2)>2,1,0)', 'SUMPRODUCT((A2:A6=A3:A7)*1)', 'INDIRECT(A2&"!B1")', "SUM(A2:A6 A3:A4)", 'IF(EXACT(A2,A6),1,0)',
        'IF(SUBSTITUTE(A2,"a","")=A2,1,0)', "IF(A2>A3,1,0)", "MATCH(A2&\"\",A:A,0)", 'SWITCH(A2,A6,1,0)',
    ],
)  # fmt: skip
def test_formula_that_follows_the_wording_becomes_its_saved_number(tmp_path: Path, formula: str) -> None:
    """「合格」「通过」译成同一个词；拆开文字、按字母顺序、拿文字当引用。"""
    path = _save_results(_book(tmp_path / "a.xlsx", {"D1": f"={formula}", "E1": "=D1*2", "C2": "5元"}, [*STATES, "通过"]))
    formulas, items = _write(path, translations={**TRANSLATIONS, "5元": "5 yuan"})
    assert formulas == {"D1": 7, "E1": "=D1*2"}
    assert [(item["cell"], item["severity"]) for item in items] == [("D1", "info")]


def test_saved_text_errors_and_array_formulas_are_kept_as_they_were(tmp_path: Path) -> None:
    from openpyxl.worksheet.formula import ArrayFormula

    path = _book(tmp_path / "a.xlsx", {"D1": '=IF(LEFT(A2,1)="合","OK","")', "D2": "=FIND(A2,A3)", "D3": '=IF(LEFT(A3,1)="合","OK","")'})
    book = openpyxl.load_workbook(path)
    book.active["E1"] = ArrayFormula("E1:E2", "=LEN(A2:A3)")
    book.active["E2"] = 3
    book.save(path)
    _save_results(path, D1="OK", D2="#VALUE!", D3="", E1="2")
    formulas, items = _write(path, formula_display_value_backfill=True)
    assert formulas == {"D1": "OK", "D2": "#VALUE!", "D3": "", "E1": 2, "E2": 3}
    assert items[0]["action"].startswith("4 条公式") and items[0]["action"].endswith("D1:D3、E1")


@pytest.mark.parametrize("joined", ['A2&"-"&B2', 'UPPER(A2)', 'IF(A2="","",CONCATENATE(A2,B2))'])
def test_code_joined_from_translated_cells_still_finds_its_row(tmp_path: Path, joined: str) -> None:
    """拼出来的编码自己没译，拼它的格译了：留着公式会拼出别的字，按它查找就查不到了，查找的那格改成数。"""
    formulas = {
        "D1": f"={joined}", "D2": '=IF(A9="","",A9&"-"&B2)', "E1": "=MATCH(D1,F1:F5,0)", "E2": '=IF(D1="合格-2",1,0)', "E3": "=LEN(D4)",
        "D3": "=D1", "D4": '=D3&"号"', "E4": "=MATCH(D2,F1:F5,0)", "F2": "合格-2",
    }  # fmt: skip
    path = _save_results(_book(tmp_path / "a.xlsx", formulas), D1="合格-2", D2="", D3="合格-2", D4="合格-2号", E1="2", E2="1", E3="5", E4="#N/A")
    written, _ = _write(path, formula_display_value_backfill=True)
    assert written == {**formulas, "E1": 2, "E2": 1, "E3": 5}


@pytest.mark.parametrize("reader", ['IF(D1="合格-2","OK","NG")', "VLOOKUP(D1,F1:G5,2,0)", "VLOOKUP(D3,F1:G5,2,0)", "LEFT(D3,2)", 'INDEX(G1:G5,MATCH("合格-2",D1:D5,0))'])
def test_text_found_by_a_joined_code_becomes_its_saved_text(tmp_path: Path, reader: str) -> None:
    formulas = {"D1": '=A2&"-"&B2', "D3": "=D1", "E1": f"={reader}", "F2": "合格-2", "G2": "OK"}
    path = _save_results(_book(tmp_path / "a.xlsx", formulas), D1="合格-2", D3="合格-2", E1="OK")
    written, _ = _write(path, formula_display_value_backfill=True)
    assert written == {**formulas, "E1": "OK"}


@pytest.mark.parametrize("sheet", ["数据", "2026", "1月"])
def test_text_joined_only_to_be_shown_stays_live(tmp_path: Path, sheet: str) -> None:
    """标题、说明这样拼出来的文字留着公式，显示的是译文；同一列里别的行不受连累。"""
    formulas = {"D1": '=A1&"-"&B1', "D2": "=CONCATENATE(A2,B2)", "D3": '=IF(A2="合格",A2&B2,"")', "D4": "=UPPER(D1)"}
    path = _save_results(_book(tmp_path / "a.xlsx", formulas), D1="状态-1", D2="合格2", D3="合格2", D4="状态-1")
    with zipfile.ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    assert '"数据"'.encode() in parts["xl/workbook.xml"]
    with zipfile.ZipFile(path, "w") as package:
        for name, data in parts.items():
            package.writestr(name, data.replace('"数据"'.encode(), f'"{sheet}"'.encode()) if name == "xl/workbook.xml" else data)
    written, items = _write(path, formula_display_value_backfill=True)
    assert written == {**formulas, "D3": '=IF(A2="Pass",A2&B2,"")'}
    assert [item["category"] for item in items] == ["formula_text_replaced"]


def test_only_the_rows_that_read_a_joined_code_are_fixed(tmp_path: Path) -> None:
    book = _shared(_book(tmp_path / "a.xlsx", {"F1": "=A2&B2", "F2": "x"}), "D1:D3", "COUNTIF(F1,\"x\")+LEN(F1)")
    written, _ = _write(_save_results(book, F1="合格2"), formula_display_value_backfill=True)
    assert (written["D1"], written["D3"]) == (7, '=COUNTIF(F3,"x")+LEN(F3)')


def test_fixing_the_first_cell_of_a_shared_formula_hands_it_on(tmp_path: Path) -> None:
    path = _save_results(_shared(_book(tmp_path / "a.xlsx", {}, ["通过", "合格", "不合格", "待定", "合格"]), "D1:D5", 'IF(A1="合格",1,0)'))
    formulas, _ = _write(path)
    assert formulas == {"D1": 7, **{f"D{row}": f'=IF(A{row}="Pass",1,0)' for row in range(2, 6)}}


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


def test_kept_original_sheet_counts_the_kept_original_sheets(tmp_path: Path) -> None:
    path = _book(tmp_path / "a.xlsx", {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(别的!A:A,"合格")'}, other=["合格"])
    _write(path, keep_original_sheets=True)
    sheet = openpyxl.load_workbook(path)["数据_原文"]
    assert (sheet["D1"].value, sheet["D2"].value) == ('=COUNTIF(A:A,"合格")', '=COUNTIF(\'别的_原文\'!A:A,"合格")')


def _two_sheets(path: Path, second: str = "数据_原文") -> Path:
    """原文件自带「数据」和 ``second`` 两张表，D1 数的词不一样。"""
    book = openpyxl.Workbook()
    book.active.title = "数据"
    book.create_sheet(second)
    for sheet, word in zip(book, ("合格", "不合格"), strict=True):
        for state in ("合格", "不合格", "合格"):
            sheet.append([state])
        sheet["D1"] = f'=COUNTIF(A:A,"{word}")'
    book.save(path)
    return path


def _resumable(source: Path, output: Path) -> bool:
    return baseline_missing_source_texts(source, output, surface="excel", target_lang="en", source_lang="zh") == []


def test_unfinished_output_only_lists_and_can_be_resumed(tmp_path: Path) -> None:
    """没翻完时公式不动，才能在这份成品上接着译；续译翻完再换。原文件改了公式要认得出来。"""
    formulas = {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(别的!A:A,"合格")'}
    source, output = (_book(tmp_path / name, formulas, other=["合格"]) for name in ("a.xlsx", "b.xlsx"))
    kwargs = {"keep_original_sheets": True, "output_translation_only": False}
    kept, items = _write(output, translations={"合格": "Pass"}, swap=False, **kwargs)
    assert kept == formulas and [(item["worksheet"], item["cell"], item["severity"]) for item in items] == [
        ("数据", "D1", "needs_review"), ("数据", "D2", "needs_review"),
    ]  # fmt: skip
    assert _resumable(source, output)
    for changed in ('=COUNTIF(A:A,"<>合格")', '=COUNTIF(A:A,"不合格")'):
        assert not _resumable(_book(tmp_path / "c.xlsx", {**formulas, "D1": changed}, other=["合格"]), output)

    done, items = _write(output, allowed_positions={"数据": {"A1", "A3"}}, original_path=source, output_translation_only=False)
    assert done == {"D1": '=COUNTIF(A:A,"合格\nPass")', "D2": '=COUNTIF(别的!A:A,"合格\nPass")'}
    copy = openpyxl.load_workbook(output)["数据_原文"]
    assert (copy["D1"].value, copy["D2"].value) == ('=COUNTIF(A:A,"合格")', '=COUNTIF(\'别的_原文\'!A:A,"合格")')
    assert {item["severity"] for item in items} == {"info"}
    assert not _resumable(source, output)  # 换过的不能再接着续译，会整份重翻


def test_resume_leaves_a_formula_alone_when_the_new_translation_clashes(tmp_path: Path) -> None:
    source, output = (
        _book(tmp_path / "a.xlsx", {"D1": '=COUNTIF(A:A,"合格")'}, ["合格", "通过"]),
        _book(tmp_path / "b.xlsx", {"D1": '=COUNTIF(A:A,"合格")'}, ["Pass", "通过"]),
    )
    _save_results(source)
    _save_results(output, D1="9")  # 上次的成品被 Excel 重新算过，结果已经错了
    formulas, items = _write(output, allowed_positions={"数据": {"A2"}}, original_path=source)
    assert formulas == {"D1": 7} and [item["category"] for item in items] == ["formula_value_fixed"]


def test_resume_restores_numbers_that_excel_recalculated_in_the_unfinished_output(tmp_path: Path) -> None:
    from openpyxl.worksheet.formula import ArrayFormula

    paths = []
    for name, states, numbers in (("a.xlsx", ["合格", "不合格"], (2, 3)), ("b.xlsx", ["Pass", "不合格"], (4, 7))):
        path = _book(tmp_path / name, {"D2": "=D1*3"}, states)
        book = openpyxl.load_workbook(path)
        book.active["D1"], book.active["E1"], book.active["E2"] = "=LEN(A1)", ArrayFormula("E1:E3", "=LEN(A1:A3)"), numbers[1]
        book.active["E3"] = "空" if name == "a.xlsx" else 4
        book.calculation.fullCalcOnLoad = False
        book.save(path)
        paths.append(_save_results(path, D1=str(numbers[0]), D2=str(numbers[0] * 3), E1=str(numbers[0])))
    with zipfile.ZipFile(paths[0]) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    with zipfile.ZipFile(paths[0], "w") as package:  # 原来显示空文字
        for name, data in parts.items():
            package.writestr(name, re.sub(rb'<c r="E3"[^>]*>.*?</c>', b'<c r="E3" t="str"><v></v></c>', data))
    formulas, _ = _write(paths[1], allowed_positions={"数据": {"A2"}}, original_path=paths[0])
    assert formulas == {"D1": 2, "D2": "=D1*3", "E1": 2, "E2": 3, "E3": ""}
    assert openpyxl.load_workbook(paths[1]).calculation.fullCalcOnLoad  # D2 存着的还是 12


@pytest.mark.parametrize("resumed", [False, True])
def test_sheet_named_like_a_kept_original_is_an_ordinary_sheet_when_the_file_has_it(tmp_path: Path, resumed: bool) -> None:
    source, output = (_two_sheets(tmp_path / name) for name in ("a.xlsx", "b.xlsx"))
    _, items = _write(output, keep_original_sheets=True, original_path=source if resumed else None)
    book = openpyxl.load_workbook(output)
    assert book.sheetnames == ["数据", "数据_原文"]
    assert [sheet["D1"].value for sheet in book] == ['=COUNTIF(A:A,"Pass")', '=COUNTIF(A:A,"Fail")']
    assert [(item["worksheet"], item["cell"], item["severity"]) for item in items] == [
        ("数据", "D1", "info"), ("数据_原文", "D1", "info"),
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("formula", "helper"),
    [
        ('IF(AND(A2="合格",E2<>""),1,0)', 'IF(LEFT(A2,1)="合","x","")'),
        ('COUNTIFS(A:A,"合格",E:E,"")', 'IF(LEFT(A2,1)="合","x","")'),
        ('COUNTIFS(A:A,"合格",E:E,"<>")', 'IF(B2>9,"x","")'),  # 显示空文字的公式也算
        ('COUNTIFS(A:A,"合格",E:E,">0")', 'IF(LEFT(A2,1)="合",1,"")'),
        ('COUNTIFS(A:A,"合格",E:E,3)', "LEN(A2)"),
        ('COUNTIF(A:A,"合格")+COUNTBLANK(E1:E5)', 'IF(LEFT(A2,1)="合","x","")'),
        ('SUMIF(A:A,"合格",E:E)', "LEN(A2)"),
        ('SUMIF(A1:A5,"合格",E1)', "LEN(A2)"),  # 实际加的是 E1:E5
        ('IF(A2="合格",F2,0)', "LEN(A2)"),
        ('IF(A2="合格",E2,0)', 'LEN(INDIRECT("A2"))'),
        ('COUNTIFS(A:A,"合格",名称,"")', "B2"),
        ('COUNTIF(A:A,"合格")+MATCH(2,E1:E5,0)', "LEN(A2)"),
        ('COUNTIF(A:A,"合格")+LOOKUP(B2,E1:E5,B1:B5)', "LEN(A2)"),
        ('COUNTIF(A:A,"合格")+_xlfn.XLOOKUP(2,E1:E5,B1:B5)', "LEN(A2)"),
    ],
)  # fmt: skip
def test_formula_reading_formulas_that_may_change(tmp_path: Path, formula: str, helper: str) -> None:
    """帮忙的公式改成固定值以后，读它的照样能换字；没有存结果、改不了时，读它的也不动。"""
    formulas = {"D1": f"={formula}", "E2": f"={helper}", "F2": "=E2*2"}
    kept, _ = _write(_book(tmp_path / "a.xlsx", formulas))
    proven = helper in ("B2", 'IF(B2>9,"x","")')
    assert (kept["D1"] == f"={formula}") == (not proven or "名称" in formula)
    fixed, _ = _write(_save_results(_book(tmp_path / "b.xlsx", formulas), E2="" if '"")' in helper else "7"), formula_display_value_backfill=True)
    assert fixed["D1"] == (7 if "名称" in formula else f"={formula}".replace('"合格"', '"Pass"'))
    assert str(fixed.get("E2", "")).startswith("=") == proven


def test_translation_that_becomes_a_number_is_counted_by_number_conditions(tmp_path: Path) -> None:
    path = _book(tmp_path / "a.xlsx", {"D1": '=COUNTIFS(A:A,"合格",C:C,5)', "D2": '=COUNTIFS(A:A,"合格",B:B,5)', "C2": "五"})
    formulas, _ = _write(path, translations={**TRANSLATIONS, "五": "5"})
    assert (formulas["D1"], formulas["D2"]) == ('=COUNTIFS(A:A,"合格",C:C,5)', '=COUNTIFS(A:A,"Pass",B:B,5)')


@pytest.mark.parametrize(
    "formula",
    [
        'SUMPRODUCT((A2:A5="合格")*(RIGHT(C2:C5,1)="班"))', 'COUNTIFS(A2:A5,"合格",C2:C5,"*"&F1&"*")', 'IF(A2="合格",LEN(C2),0)',
        'IF(AND(A2="合格",ISNUMBER(FIND("甲",C2))),1,0)', 'COUNTIFS(A2:A5,"合格",C2:C5,"甲"&"*")',
        'COUNTIFS(A2:A5,"合格",E2:E5,"甲")', 'LEN(VLOOKUP("合格",A2:C5,3,FALSE))',
        'COUNTIF(A2:A5,"合格")+LEN(INDIRECT("C2"))', 'COUNTIF(A2:A5,"合格")+LEN(OFFSET(B2,0,1))',         'IF(A2="合格",LEN(名称),0)',
    ],
)  # fmt: skip
@pytest.mark.parametrize("only", [True, False])
def test_formula_that_also_reads_translated_cells_elsewhere_becomes_its_saved_number(tmp_path: Path, formula: str, only: bool) -> None:
    extra = {**{f"C{row}": "甲班" for row in range(2, 6)}, **{f"E{row}": f"=LEFT(C{row},1)" for row in range(2, 6)}}
    path = _save_results(_book(tmp_path / "a.xlsx", {"D1": f"={formula}", **extra}), **{f"E{row}": "甲" for row in range(2, 6)})
    formulas, items = _write(path, translations={**TRANSLATIONS, "甲班": "Class A"}, output_translation_only=only)
    assert formulas["D1"] == 7
    assert [(item["cell"], item["category"]) for item in items] == [("D1", "formula_value_fixed")]


@pytest.mark.parametrize(
    "formula",
    ['IF(A2="合格",B2*2,B3)', 'VLOOKUP("合格",A1:C5,2,0)', 'COUNTIF(A:A,"合格")/COUNTA(A:A)', 'SUMIF(A:A,"合格",A:A)+COUNTBLANK(A1:C5)'],
)
def test_reading_numbers_or_only_counting_cells_does_not_stop_the_swap(tmp_path: Path, formula: str) -> None:
    formulas, items = _write(_book(tmp_path / "a.xlsx", {"D1": f"={formula}", "C2": "水泵"}))
    assert formulas == {"D1": f"={formula}".replace("合格", "Pass")} and [item["severity"] for item in items] == ["info"]


def test_kept_original_sheet_lists_nothing_that_only_reads_itself(tmp_path: Path) -> None:
    formulas = {"D1": '=IF(B1>5,1,"合格")', "D2": '=COUNTIF(A:A,"合格"&"")'}
    path = _save_results(_book(tmp_path / "a.xlsx", formulas))
    _, items = _write(path, keep_original_sheets=True)
    assert [(item["worksheet"], item["cell"]) for item in items] == [("数据", "D2")]
    assert openpyxl.load_workbook(path)["数据_原文"]["D2"].value == formulas["D2"]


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
    _, items = _write(_book(tmp_path / "a.xlsx", {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(A:A,"*合格")'}), swap=False)
    _, done = _write(_save_results(_book(tmp_path / "b.xlsx", {"D1": '=COUNTIF(A:A,"合格")', "D2": '=COUNTIF(A:A,"*合格")'})))
    assert [item["category"] for item in done] == ["formula_text_replaced", "formula_value_fixed"]
    review = _review([items[1], *done])
    assert review["counts"] == {"key_info": 2, "formula_text_mismatch": 1} and review["total_count"] == 3
    assert len(review["items"]) == 3 and review_count({"review": review}) == 3
    dropped = drop_confirmed({"review": review}, {"甲"})["review"]
    assert dropped["total_count"] == 1 and "info" not in dropped["counts"]
    only_swapped = _review(done)
    assert only_swapped["total_count"] == 2 == review_count({"review": only_swapped})
