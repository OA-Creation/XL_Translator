"""公式里写死的文字：没把握换时列入需复核（core/xlsx_formula_text.py）。换的情况见 test_xlsx_formula_swap.py。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

import core.xls_converter
from cli.flow import review_count
from core.review_edit.rewrite import drop_confirmed
from core.task_runner import TaskRunner
from core.xlsx_formula_text import _MAX_ITEMS_PER_SHEET, _MAX_WILDCARDS, FormulaTextCheck
from core.xlsx_patcher import write_bilingual_workbook

ROWS = [("水泵", "合格", 3), ("风机", "不合格", 4), ("<未填>", "合格", 5)]
TRANSLATIONS = {"水泵": "Pump", "风机": "Fan", "合格": "Pass", "不合格": "Fail", "<未填>": "<Blank>"}


def _book(path: Path, formulas: dict[str, str], rows=ROWS) -> Path:
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    for cell, value in formulas.items():
        book.active[cell] = value
    book.save(path)
    return path


def _write(path: Path, translations=TRANSLATIONS, **kwargs) -> list[dict]:
    before, positions = openpyxl.load_workbook(path).active, []
    write_bilingual_workbook(path, translations=translations, target_lang="en", review_positions=positions, **kwargs)
    after = openpyxl.load_workbook(path).active
    assert all(after[c.coordinate].value == c.value for row in before for c in row if c.data_type == "f")
    return positions


def _formula(text: str, **attributes: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, get=attributes.get)


def _findings(changed: list[str], formulas: list[str], originals=None) -> list[dict]:
    check = FormulaTextCheck({} if originals is None else originals)
    for row, text in enumerate(changed, 1):
        check.cell("S", row, 1, None, text, f"{text}\nX")
    for row, text in enumerate(formulas, 1):
        check.cell("S", row, 2, _formula(text), None, None)
    return check.findings(swap=False)


@pytest.mark.parametrize(
    "formula",
    [
        'COUNTIF(B1:B3,"合格")', 'COUNTIF($B:$B,"<>合格")', 'IF("合格"=Sheet!B3,1,0)',
        'MATCH(B1,{"合格","不合格"},0)', 'VLOOKUP(B1,{"合格",1;"不合格",0},2,FALSE)', 'COUNTIF(ZT,"合格")', 'SWITCH(B1,"合格",1,0)',
        'IF(D3="<未填>",1,0)', 'MATCH("<未填>",A:A,0)', 'COUNTIF(A:A,"*泵*")', 'COUNTIF(A:A,"=水?")', 'SUMPRODUCT((B1:B3="合格 ")*C1:C3)',
        "IF('3\"管'!A1=\"合格\",1,0)", 'IF(C1>3,"合格","不合格")', '这不是公式((("合格"',
    ],
)  # fmt: skip
def test_text_equal_to_a_translated_cell_is_listed_wherever_it_is_used(formula: str) -> None:
    (item,) = _findings(["水泵", "合格", "不合格", "<未填>"], [formula])
    assert (item["worksheet"], item["cell"], item["excerpt"]) == ("S", "B1", f"={formula}")
    assert (item["category"], item["severity"]) == ("formula_text_mismatch", "needs_review")


@pytest.mark.parametrize(
    "formula", ['COUNTIF(B:B,"待定")', 'IF(B1="","",1)', 'COUNTIF(B:B,"*")', 'COUNTIF(B:B,"*泵*机*")', "'合格'!A1", 'B1&"~"']
)
def test_text_unrelated_to_translated_cells_is_not_listed(formula: str) -> None:
    assert _findings(["水泵", "合格"], [formula]) == []


def test_message_names_the_text_and_filled_formulas_are_listed_once() -> None:
    check = FormulaTextCheck({})
    check.cell("S", 1, 1, None, "合格", "Pass")
    check.cell("S", 1, 2, _formula('IF(LEFT(A1,2)="合格",1,0)', t="shared", ref="B1:B3", si="0"), None, None)
    check.cell("S", 2, 2, _formula("", t="shared", si="0"), None, None)
    for row in (4, 5):
        check.cell("S", row, 2, _formula(f'IF(LEFT(A{row},2)="合格",1,0)'), None, None)
    (item,) = check.findings(swap=False)
    assert item["action"] == "公式里的文字「合格」没有翻译，相同内容的单元格已翻译，同样的公式共 5 格，请看看结果。"


def test_too_many_items_end_in_one_summary_item() -> None:
    names = [f"甲{row}号" for row in range(1, 101)]
    items = _findings(names, [f'COUNTIF(A:A,"{name}")' for name in names])
    assert len(items) == _MAX_ITEMS_PER_SHEET + 1 and "还有 70 条公式" in items[-1]["action"]


def test_time_grows_with_the_number_of_formulas_only() -> None:
    names = [f"客户{row}公司" for row in range(50_000)]
    formulas = [f'SUMIFS(C:C,D:D,"*没有{row % (_MAX_WILDCARDS - 1)}*",A:A,"待定{row}")' for row in range(80_000)]
    started = time.process_time()
    assert _findings(names, formulas) == []
    assert time.process_time() - started < 60  # 实际几秒；每条公式都翻一遍 5 万格要几十分钟


def test_written_workbook_lists_formulas_but_skips_the_kept_original_sheet(tmp_path: Path) -> None:
    path = _book(tmp_path / "a.xlsx", {"E1": '=COUNTIF(B:B,"合格"&"")', "F1": "=SUM(C:C)", "G1": '=COUNTIF(B:B,"待定")'})
    assert [(item["worksheet"], item["cell"]) for item in _write(path, keep_original_sheets=True)] == [("Sheet", "E1")]
    assert openpyxl.load_workbook(path).sheetnames == ["Sheet", "Sheet_原文"]


@pytest.mark.parametrize("translation_only", [False, True])
@pytest.mark.parametrize("original", ["a.xlsx", "a.xls", "broken.xls"])
def test_resume_also_checks_cells_translated_last_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original: str, translation_only: bool
) -> None:
    formulas = {"E1": '=COUNTIF(B1:B3,"合格"&"")', "G1": '=COUNTIF(B1:B3,"待定")', "H1": '=COUNTIF(B1:B3,"不合格")'}
    source = _book(tmp_path / "a.xlsx", formulas)
    if original == "a.xls":
        sheet = SimpleNamespace(name="Sheet", nrows=3, row_values=ROWS.__getitem__)
        monkeypatch.setattr(core.xls_converter, "_open_xls_with_xlrd", lambda _: SimpleNamespace(sheets=lambda: [sheet]))
    done = "Pass" if translation_only else "合格\nPass"
    rows = [(name, done if state == "合格" else state, number) for name, state, number in ROWS]
    items = _write(
        _book(tmp_path / "b.xlsx", formulas, rows),
        {"水泵": "Pump"},
        allowed_positions={"Sheet": {"A1"}},
        original_path=source.with_name(original),
        output_translation_only=translation_only,
    )
    assert [item["cell"] for item in items] == ["E1"]
    assert ("读不了原文件，这张表有 3 条公式" in items[0]["action"]) == (original == "broken.xls")


@pytest.mark.parametrize("original", ["a.xlsx", "broken.xlsx"])
def test_resume_skips_kept_original_sheet_whose_parent_was_renamed(tmp_path: Path, original: str) -> None:
    formulas = {"E1": '=COUNTIF(B1:B3,"合格"&"")'}
    book = openpyxl.load_workbook(_book(tmp_path / "a.xlsx", formulas))
    book.active.title = "数据"
    book.save(tmp_path / "a.xlsx")
    book.copy_worksheet(book.active).title = "数据_原文"
    book.active.title = "Data"
    book.active["B1"] = book.active["B3"] = "Pass"
    book.save(tmp_path / "b.xlsx")
    items = _write(tmp_path / "b.xlsx", {}, allowed_positions={}, original_path=tmp_path / original)
    assert [(item["worksheet"], item["cell"]) for item in items] == [("Data", "E1")]


def _review(items: list[dict], **kwargs) -> dict:
    runner = SimpleNamespace(
        _files=[], _source_lang="zh", _connection_switch_summary=lambda: {}, _finish_terms=lambda: {}, _relative_source_path=str
    )
    return TaskRunner._build_result_contract(
        runner, file_results=[{"status": "succeeded", "review_items": items}], output_dir="", tm_hit_count=0, api_text_count=0,
        elapsed_sec=0.0, stopped=False, source_lang="zh", target_lang="en", preflights={}, file_texts=[], actual_results={},
        review_marks={"甲": "key_info", "乙": "key_info"}, **kwargs,
    )["review"]  # fmt: skip


def test_formula_items_do_not_hide_marks_counted_without_positions() -> None:
    """关闭「标记需复核」时单元格标记没有位置，计数另算；多出公式项不能让它们消失。"""
    formula_items = _findings(["合格"], ['COUNTIF(A:A,"合格"&"")'])
    assert _review([])["counts"] == {"key_info": 2}
    review = _review(formula_items)
    assert review["counts"] == {"key_info": 2, "formula_text_mismatch": 1} and review["total_count"] == 3
    assert (review["items"][0]["severity"], review["items"][0]["excerpt"]) == ("needs_review", '=COUNTIF(A:A,"合格"&"")')
    # 任务中心和命令行按清单逐行数，清单里没有的标记由后端单独给个数。
    assert review["unlocated_count"] == 2 and "unlocated_count" not in _review([])
    assert review_count({"review": _review([])}) == 2 and review_count({"review": review}) == 3
    located = {"worksheet": "S", "cell": "A1", "category": "key_info"}
    review = _review([located, *formula_items])
    assert review["counts"] == {"key_info": 1, "formula_text_mismatch": 1} and "unlocated_count" not in review
    # 有 issue 时本来就按 issue 数，不能再加一遍标记。
    issues = [{"file": "a.xlsx", "severity": "needs_review", "message": "x"}]
    assert review_count({"issues": issues, "review": _review(formula_items, issues=issues)}) == 2
    # 只有说明行时，说明不能盖住没有位置的标记。
    issues = [{"file": "a.xlsx", "severity": "info", "message": "x"}]
    assert review_count({"issues": issues, "review": _review([], issues=issues)}) == 2


def test_rewritten_result_does_not_keep_the_old_unlocated_count() -> None:
    review = drop_confirmed({"review": _review(_findings(["合格"], ['COUNTIF(A:A,"合格"&"")']))}, {"甲"})["review"]
    assert review["total_count"] == 1 == review_count({"review": review})
    assert review["counts"] == {"formula_text_mismatch": 1}  # 仍按 category 分桶，界面才不会当成 Word 的结果
