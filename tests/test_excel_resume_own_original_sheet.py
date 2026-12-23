"""续译：原文件自带的「数据_原文」照常补译，软件自己加的「_原文」副本照旧跳过。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from openpyxl import Workbook, load_workbook

from core.bilingual_writer import write_bilingual_file
from core.excel_coverage import build_excel_coverage_plan, workbook_sheet_titles
from core.excel_sheet_naming import rename_worksheets
from core.file_scanner import FileItem
from core.language_preflight import LanguagePreflightResult
from core.resume_detection import baseline_missing_source_texts, count_untranslated_in_output
from core.task_runner import TaskRunner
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


def _resume(source: Path, previous: Path, **auto) -> tuple[dict, list[str]]:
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
            untranslated_only=True, resume_output_dir=str(previous),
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
