"""公式里写死的文字对不上译文时列入需复核（core/xlsx_formula_text.py）。"""

from __future__ import annotations

import re
import time
import zipfile
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

import core.xls_converter
from core.xlsx_formula_text import _MAX_ITEMS_PER_SHEET, FormulaTextCheck, _wildcard
from core.xlsx_patcher import write_bilingual_workbook

_element = partial(SimpleNamespace, get=lambda _: None)
ROWS = [("水泵", "合格", 3), ("风机", "不合格", 4), ("阀门", "合格", 5)]
TRANSLATIONS = {"水泵": "Pump", "风机": "Fan", "合格": "Pass", "不合格": "Fail"}


def _book(path: Path, formulas: dict[str, str], cached: dict[str, str] | None = None, rows=ROWS) -> Path:
    """``rows`` 写在 A1 起；``cached`` 把单元格的 XML 换成 Excel 算过以后的样子。"""
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    for cell, value in formulas.items():
        book.active[cell] = value
    book.save(path)
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name).decode() for name in archive.namelist()}
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in parts.items():
            for cell, xml in (cached or {}).items() if name.endswith("sheet1.xml") else ():
                text = re.sub(rf'<c r="{cell}".*?</c>', lambda _, new=xml: new, text)
            archive.writestr(name, text)
    return path


def _write(path: Path, translations=TRANSLATIONS, **kwargs) -> list[dict]:
    before, positions = openpyxl.load_workbook(path).active, []
    write_bilingual_workbook(path, translations=translations, target_lang="en", review_positions=positions, **kwargs)
    after = openpyxl.load_workbook(path).active
    assert all(after[c.coordinate].value == c.value for row in before for c in row if c.data_type == "f")
    return positions


AFFECTED = """
=COUNTIF(B1:B3,"合格") | =COUNTIF($B:$B,"<>合格") | =SUMIFS(C1:C3,A1:A3,"水泵",C1:C3,">1") | =IF("合格"=Sheet!B3,1,0)
=SUMPRODUCT((B1:B3="合格")*C1:C3) | =VLOOKUP("风机",A1:C3,3,FALSE) | =INDEX(C1:C3,MATCH("风机",A1:A3,0))
=IF(VLOOKUP(E9,A1:C3,2,FALSE)="合格",1,0) | =SUM(COUNTIF(B1:B3,{"合格","待定"})) | =SWITCH(B1,"合格",1,0)
=COUNTIF(状态,"合格") | =IF(EXACT(B1,"合格"),1,0) | =IF(OFFSET(A1,0,1)="合格",1,0)
=COUNTIF(B1:B3,IF(C1>1,"合格","待定"))
"""


@pytest.mark.parametrize("formula", re.split(r" \| |\n", AFFECTED.strip()))
def test_text_compared_with_a_translated_cell_is_listed(tmp_path: Path, formula: str) -> None:
    (item,) = _write(_book(tmp_path / "a.xlsx", {"E1": formula}))
    assert (item["worksheet"], item["cell"], item["category"]) == ("Sheet", "E1", "formula_text_mismatch")
    assert item["excerpt"] == formula
    assert ("「风机」" if "风机" in formula else "「水泵」" if "水泵" in formula else "「合格」") in item["action"]


# 依次是：算出来的结果；比的格子里没有译过的；拼起来的；别的工作簿；双语里仍然数得到；拼起来再比
UNAFFECTED = """
=IF(C1>3,"合格","不合格") | =COUNTIF(C1:C3,"合格") | =B1&"合格" | =COUNTIF([1]外部!B1:B3,"合格")
=COUNTIF(B1:B3,"*合格*") | =IF(B1&C1="合格",1,0)
"""


@pytest.mark.parametrize("formula", re.split(r" \| |\n", UNAFFECTED.strip()))
def test_unaffected_formula_is_not_listed(tmp_path: Path, formula: str) -> None:
    assert _write(_book(tmp_path / "a.xlsx", {"E1": formula})) == []


def test_shared_formula_and_cells_that_follow_a_translated_cell(tmp_path: Path) -> None:
    formulas = {"D1": "=B1", "G1": "=X3", "E1": '=IF(D1="合格",1,0)', "F1": '=IF(G1="合格",1,0)', "L1": "=B1", "M1": '=IF(L1="合格",1,0)'}
    cached = {
        "D1": '<c r="D1" t="str"><f>B1</f><v>合格</v></c>',
        "G1": '<c r="G1" t="str"><f>IF(C1&gt;0,"合格","不合格")</f><v>合格</v></c>',
        "L1": '<c r="L1" t="str"><f>IF(C1&gt;0,B1,"合格")</f><v>合格</v></c>',
        "H1": '<c r="H1"><f t="shared" ref="H1:H3" si="0">IF(B2="合格",1,0)</f><v>0</v></c>',
        "H2": '<c r="H2"><f t="shared" si="0"/><v>1</v></c>',
        "I1": '<c r="I1"><f t="shared" ref="I1:I3" si="1">IF($B$2="合格",1,0)</f><v>0</v></c>',
    }
    items = _write(_book(tmp_path / "a.xlsx", {**formulas, "H1": "=X1", "H2": "=X2", "I1": "=X1"}, cached))
    # G1 的「合格」是自己算的；H1 比的是「不合格」，共用它的 H2 比的是「合格」；I 列比的一直是 B2。
    assert [item["cell"] for item in items] == ["E1"] and "共 5 格" in items[0]["action"]


@pytest.mark.parametrize("follow", ["=B1", '=IFERROR(B1,"")'])
def test_formula_cell_without_a_stored_value_is_treated_as_affected(tmp_path: Path, follow: str) -> None:
    path = _book(tmp_path / "a.xlsx", {"D1": "=X1", "X1": follow, "D2": "=C1", "F1": '=IF(D2="合格",2,0)', "E1": '=IF(D1="合格",1,0)'})
    book = openpyxl.load_workbook(path)
    book.copy_worksheet(book.active).title = "Sheet_原文"  # 上次留下的副本，里面的公式不列
    book.save(path)
    items = _write(path, allowed_positions={"Sheet": {"B1"}})
    assert [(item["worksheet"], item["cell"]) for item in items] == [("Sheet", "E1")]


@pytest.mark.parametrize("translation_only", [False, True])
@pytest.mark.parametrize("original", ["a.xlsx", "a.xls", "broken.xls", "uncomputed.xlsx"])
def test_resume_also_checks_cells_translated_last_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original: str, translation_only: bool
) -> None:
    # 上次已经译好的「合格」这次没改，跟着它变的 D1 也重新算过了
    formulas = {"D1": "=B1", "E1": '=COUNTIF(B1:B3,"合格")', "F1": '=IF(D1="合格",1,0)', "G1": '=COUNTIF(C1:C3,"合格")'}
    follow = '<c r="D1" t="str"><f>B1</f><v>{}</v></c>'
    source = _book(tmp_path / "a.xlsx", formulas, {"D1": follow.format("合格")})
    _book(tmp_path / "uncomputed.xlsx", formulas)
    if original == "a.xls":
        cells = [[*row, "合格" if index == 0 else 0.0] for index, row in enumerate(ROWS)]
        sheet = SimpleNamespace(name="Sheet", nrows=3, row_values=cells.__getitem__)
        monkeypatch.setattr(core.xls_converter, "_open_xls_with_xlrd", lambda _: SimpleNamespace(sheets=lambda: [sheet]))
    done = "Pass" if translation_only else "合格\nPass"
    rows = [(name, done if state == "合格" else state, number) for name, state, number in ROWS]
    output = _book(tmp_path / "b.xlsx", formulas, {"D1": follow.format(done)}, rows)
    items = _write(
        output,
        {"水泵": "Pump"},
        allowed_positions={"Sheet": {"A1"}},
        original_path=source.with_name(original),
        output_translation_only=translation_only,
        formula_display_value_backfill=False,
    )
    if original == "broken.xls":
        assert [item["cell"] for item in items] == ["E1"] and "读不了原文件，有 3 条公式" in items[0]["action"]
    else:
        assert [item["cell"] for item in items] == ["E1", "F1"]


def test_wildcard(tmp_path: Path) -> None:
    items = _write(_book(tmp_path / "a.xlsx", {"E1": '=COUNTIF(B1:B3,"*合格")'}), output_translation_only=True)
    assert [item["cell"] for item in items] == ["E1"]
    assert all(_wildcard(p).fullmatch(t) for p, t in (("*a?c*e", "xxabc-abce"), ("~*a*", "*abc"), ("**", "")))
    assert not any(_wildcard(p).fullmatch(t) for p, t in (("a*b*b", "ab"), ("?", "ab"), ("~*a*", "abc")))


def test_formula_filled_across_whole_columns_is_listed_once(tmp_path: Path) -> None:
    formulas = {"E1": '=COUNTIF(A:A,"合格")', "F1": '=COUNTIF(B:B,"合格")'}
    (item,) = _write(_book(tmp_path / "a.xlsx", formulas, None, [("合格", "合格")]))
    assert item["cell"] == "E1" and "共 2 格" in item["action"]


def test_large_table_whose_wildcard_never_hits_the_compared_column_is_quick() -> None:
    check = FormulaTextCheck({}, seconds=600)
    for row in range(1, 50_001):
        check.cell("S", row, 1, None, f"客户{row}公司", f"Client {row}")
    for row in range(1, 80_001):
        check.cell("S", row, 5, _element(text=f'SUMIFS(C:C,D:D,"*公司",A:A,A{row})'), None, None)
    started = time.process_time()
    assert check.findings() == [] and time.process_time() - started < 60  # 逐条全扫要几十分钟


def test_too_many_items_and_running_out_of_time_end_in_one_summary_item() -> None:
    def findings(seconds: float) -> list[dict[str, str]]:
        check = FormulaTextCheck({}, seconds=seconds)
        for row in range(1, 101):
            check.cell("S", row, 1, None, f"甲{row}", f"A {row}")
            check.cell("S", row, 2, _element(text=f'COUNTIF(A:A,"甲{row}")'), None, None)
        return check.findings()

    items, (item,) = findings(60), findings(-1)
    assert len(items) == _MAX_ITEMS_PER_SHEET + 1 and "还有 70 条公式" in items[-1]["action"]
    assert item["cell"] == "B1" and "还有 100 条公式" in item["action"]
