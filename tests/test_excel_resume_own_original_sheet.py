"""补译（首次和续译）：原文件自带的「数据_原文」照常翻，软件自己加的「_原文」副本照旧跳过。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from openpyxl import Workbook, load_workbook

from core.bilingual_writer import write_bilingual_file
from core.excel_coverage import build_excel_coverage_plan, own_sheet_titles, workbook_sheet_titles
from core.excel_sheet_naming import rename_worksheets
from core.file_scanner import FileItem
from core.language_preflight import LanguagePreflightResult
from core.post_write_check import excel_cells_still_source
from core.resume_detection import baseline_missing_source_texts, count_untranslated_in_output
from core.task_runner import TaskRunner
from core.xlsx_patcher import write_bilingual_workbook
from tests.test_excel_resume import (
    _fake_translate,
    _fake_translate_with_sources,
    _pipeline_patches,
    _run_and_get_done,
    _settings,
)

LANGS = {"target_lang": "en", "source_lang": "zh"}
DONE = {"合格": "Passed"}
MISSED = "水泵运行正常"


def _book(path: Path, sheets: dict[str, list[str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    book.remove(book.active)
    for title, texts in sheets.items():
        sheet = book.create_sheet(title)
        for row, text in enumerate(texts, 1):
            sheet.cell(row, 1, text)
    book.save(path)
    return path


def _translate(source: Path, out: Path, *, keep: bool = True, only: bool = False, words=DONE) -> Path:
    return write_bilingual_file(
        source_path=source, output_dir=out, translations=words, keep_original_sheets=keep,
        output_translation_only=only, formula_display_value_backfill=True, **LANGS,
    )


def _resume_texts(source: Path, output: Path) -> list[str]:
    """弹窗报的数、底稿核对、真正送翻的清单，三处要一致。"""
    plan = build_excel_coverage_plan(output, original_sheet_names=workbook_sheet_titles(source), **LANGS)
    assert baseline_missing_source_texts(source, output, surface="excel", **LANGS) == []
    assert count_untranslated_in_output("excel", output, source_path=source, **LANGS) == len(plan.source_units)
    return plan.source_texts


def _resume(source: Path, previous: Path | None, **auto) -> tuple[dict, list[str]]:
    calls: list[list[str]] = []
    patches = {"translate_side_effect": _fake_translate(calls)}
    if auto:
        patches |= {
            "preflight_result": {str(source): LanguagePreflightResult(source_langs=("zh",), requested=True)},
            "translate_with_sources_side_effect": _fake_translate_with_sources(calls),
        }
    with _pipeline_patches(**patches):
        runner = TaskRunner(
            [FileItem(path=source, name="a", size_kb=1.0)], _settings(**auto), source_root=source.parent,
            untranslated_only=True, resume_output_dir=str(previous) if previous else None,
        )
        result = _run_and_get_done(runner).file_results[0]
    return result, [text for batch in calls for text in batch]


@pytest.mark.parametrize("keep", [False, True])
def test_resume_fills_the_sheet_the_source_brought_along(tmp_path, keep):
    source = _book(tmp_path / "docs/a.xlsx", {"数据": ["合格"], "数据_原文": ["合格", MISSED]})
    output = _translate(source, tmp_path / "previous", keep=keep)
    assert _resume_texts(source, output) == [MISSED]

    result, sent = _resume(source, output.parent)
    assert result["success"], result
    assert sent == [MISSED]
    sheet = load_workbook(result["output_path"])["数据_原文"]
    assert [cell.value for cell in sheet["A"]] == ["合格\nPassed", f"{MISSED}\nT:{MISSED}"]


def test_translated_sheet_name_that_looks_like_a_copy_is_still_filled(tmp_path):
    source = _book(tmp_path / "a.xlsx", {"数据": ["合格"], "备注": [MISSED]})
    output = _translate(source, tmp_path / "out")
    renamed = rename_worksheets(output, output, {"数据": "Data", "备注": "Data_原文"})
    assert renamed.status == "renamed"
    assert load_workbook(output).sheetnames == ["Data", "Data_原文", "数据_原文", "备注_原文"]
    assert _resume_texts(source, output) == [MISSED]


def test_copies_moved_next_to_their_sheet_are_still_skipped(tmp_path):
    source = _book(tmp_path / "a.xlsx", {"数据": ["合格"], "备注": ["合格"]})
    output = _translate(source, tmp_path / "out")
    book = load_workbook(output)
    book.move_sheet("数据_原文", offset=-1)
    assert book.sheetnames == ["数据", "数据_原文", "备注", "备注_原文"]
    book.save(output)
    assert _resume_texts(source, output) == []


@pytest.mark.parametrize("previous", ["missing", "changed"])
@pytest.mark.parametrize("auto", [{}, {"source_lang": "auto"}])
def test_own_sheet_is_translated_when_the_last_output_cannot_be_used(tmp_path, previous, auto):
    """上次没写出成品，或原文件后来改过：续译改从原文件翻，自带的表也要翻。"""
    source = _book(tmp_path / "docs/a.xlsx", {"数据": ["合格"], "数据_原文": [MISSED]})
    (tmp_path / "previous").mkdir()
    if previous == "changed":
        _translate(source, tmp_path / "previous")
        _book(source, {"数据": ["合格", "新增一行"], "数据_原文": [MISSED]})
    result, sent = _resume(source, tmp_path / "previous", **auto)
    assert result["success"], result
    assert MISSED in sent
    assert load_workbook(result["output_path"])["数据_原文"]["A1"].value == f"{MISSED}\nT:{MISSED}"


def test_xls_with_detected_language_uses_the_converted_sheet_names(tmp_path):
    source = tmp_path / "docs/a.xls"
    converted = _book(tmp_path / "work/a.xlsx", {"数据": ["合格"], "数据_原文": [MISSED]})
    source.parent.mkdir()
    source.write_bytes(b"not readable by xlrd")
    output = _translate(converted, tmp_path / "previous", keep=False)
    with patch("core.xls_converter.convert_xls_cached", lambda *_a, **_k: (converted, "libreoffice_conversion")):
        result, sent = _resume(source, output.parent, source_lang="auto")
    assert result["success"], result
    assert sent == [MISSED]


@pytest.mark.parametrize("auto", [{}, {"source_lang": "auto"}])
def test_first_run_translates_the_sheet_the_source_brought_along(tmp_path, auto):
    source = _book(tmp_path / "docs/a.xlsx", {"数据": ["合格"], "数据_原文": ["合格", MISSED]})
    result, sent = _resume(source, None, **auto)
    assert result["success"], result
    assert sorted(sent) == sorted(["合格", MISSED])
    sheet = load_workbook(result["output_path"])["数据_原文"]
    assert [cell.value for cell in sheet["A"]] == ["合格\nT:合格", f"{MISSED}\nT:{MISSED}"]
    assert "post_write" not in str(result.get("review_items"))


@pytest.mark.parametrize("auto", [{}, {"source_lang": "auto"}])
def test_first_run_skips_copies_in_an_old_output_that_lost_its_marker(tmp_path, auto):
    first = _book(tmp_path / "first/a.xlsx", {"数据": ["合格", MISSED], "备注": ["合格"]})
    old = _translate(first, tmp_path / "old")
    assert load_workbook(old).sheetnames == ["数据", "备注", "数据_原文", "备注_原文"]
    source = tmp_path / "docs/a.xlsx"
    source.parent.mkdir()
    source.write_bytes(old.read_bytes())

    result, sent = _resume(source, None, **auto)
    assert result["success"], result
    assert sent == [MISSED]
    book = load_workbook(result["output_path"])
    assert book.sheetnames == ["数据", "备注", "数据_原文", "备注_原文"]
    assert book["数据"]["A2"].value == f"{MISSED}\nT:{MISSED}"
    assert [cell.value for cell in book["数据_原文"]["A"]] == ["合格", MISSED]
    assert "post_write" not in str(result.get("review_items"))
    # 接着续译时结论一样
    own = own_sheet_titles(source, **LANGS)
    assert own == ["数据", "备注"]
    plan = build_excel_coverage_plan(result["output_path"], original_sheet_names=own, **LANGS)
    assert plan.sheet_names == ("数据", "备注")


@pytest.mark.parametrize(
    ("parent", "own"),
    [
        (["合格\nPassed"], ["合格", MISSED]),  # 多一格
        (["合格\nPassed", "备用"], ["合格", MISSED]),  # 一格不同
        (["合格\nPassed", f"{MISSED}\n每周检查"], ["合格", MISSED]),  # 多出来的不是译文
        (["合格", MISSED], ["合格", MISSED]),  # 没有一格是双语，看不出是副本
    ],
)
def test_sheets_that_do_not_match_cell_by_cell_are_the_users_own(tmp_path, parent, own):
    source = _book(tmp_path / "a.xlsx", {"数据": parent, "数据_原文": own})
    assert own_sheet_titles(source, **LANGS) == ["数据", "数据_原文"]


@pytest.mark.parametrize("backfill", [True, False])
def test_copy_is_recognised_although_its_formulas_read_other_copies(tmp_path, backfill):
    path = _book(tmp_path / "a.xlsx", {"数据": ["合格"], "汇总": ["合格", "=COUNTA(数据!A:A)"]})
    write_bilingual_workbook(path, translations=DONE, target_lang="en", keep_original_sheets=True)
    assert load_workbook(path)["汇总_原文"]["A2"].value == "=COUNTA('数据_原文'!A:A)"
    assert own_sheet_titles(path, **LANGS, formula_display_value_backfill=backfill) == ["数据", "汇总"]


def test_check_after_writing_looks_at_own_sheets_but_not_at_copies(tmp_path):
    output = _book(tmp_path / "a.xlsx", {"数据": ["合格\nPassed"], "数据_原文": ["合格"], "备注": [MISSED], "备注_原文": [MISSED]})
    found = excel_cells_still_source(output, DONE | {MISSED: "x"}, original_sheet_names=["数据", "数据_原文", "备注"])
    assert [(item.sheet, item.cell) for item in found] == [("数据_原文", "A1"), ("备注", "A1")]


@pytest.mark.parametrize("auto", [{}, {"source_lang": "auto"}])
def test_copies_in_an_xls_are_skipped_on_the_first_run_and_on_resume(tmp_path, auto):
    source = tmp_path / "docs/a.xls"
    source.parent.mkdir()
    source.write_bytes(b"not readable by xlrd")
    # 「件⏎pc」：译文只有一两个小写字母的单位格，也对得上
    sheets = {"数据": ["合格\nPassed", "件\npc", MISSED], "数据_原文": ["合格", "件", MISSED]}

    def convert(*_args, **_kwargs):
        return _book(tmp_path / "work/a.xlsx", sheets), "libreoffice_conversion"

    with patch("core.xls_converter.convert_xls_cached", convert):
        first, sent = _resume(source, None, **auto)
        assert first["success"], first
        assert sent == [MISSED]
        assert "post_write" not in str(first.get("review_items"))
        previous = _book(tmp_path / "previous/a_英文_双语.xlsx", sheets)
        result, sent = _resume(source, previous.parent, **auto)
    assert result["success"], result
    assert sent == [MISSED]
    assert [cell.value for cell in load_workbook(result["output_path"])["数据_原文"]["A"]] == ["合格", "件", MISSED]


def test_check_after_a_full_run_of_an_xls_knows_its_own_sheets(tmp_path):
    runner = TaskRunner([], _settings(), source_root=tmp_path)
    with patch("core.task_runner.xls_sheet_names", return_value=["数据", "数据_原文"]):
        assert runner._sheets_to_check(tmp_path / "a.xls") == ["数据", "数据_原文"]
    assert runner._sheets_to_check(tmp_path / "missing.xls") == []
