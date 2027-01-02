"""不用人处理的几件事只写一行提示，不算需复核；真正没翻出来的照旧要看。全部是编出来的例子。"""

from __future__ import annotations

import queue
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.process_artifacts as process_artifacts
from api.task_manager import _finished_state
from core.excel_sheet_naming import rename_worksheets
from core.formats.cad.cad_task_runner import CadTaskRunner
from core.formats.cad.cad_translation import CadPipelineOptions
from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
from core.formats.pdf.pdf_page_check_notes import NOT_REVIEWED, unchecked_pages
from core.formats.pdf.pdf_task_report import _summary_issues, record_info_lines, record_review_reasons
from core.task_runner import TaskRunner
from core.translation_core.rules_units import adapter_review
from core.word_task_runner import WordTaskRunner
from translator_adapter import OutputFile, ReviewItem


def _page(number: int, **fields) -> PdfPageRecord:
    return PdfPageRecord(number, "", **{"status": "success", **fields})


def test_pdf_lines_name_their_pages_and_do_not_ask_for_review():
    kept = {"status": "skipped_oversize", "skipped_oversize": True, "kept_by_setting": "为大幅面（420×594 mm）"}
    record = PdfFileRecord("a.pdf", "/a.pdf", "a.pdf", page_count=5, pages=[
        _page(1, emergency_ratio_normalized=True), _page(2, emergency_ratio_normalized=True), _page(3, **kept), _page(4, **kept), _page(5)])
    lines = record_info_lines(record)
    assert [line.split("页")[0] for line in lines] == ["第 1–2 ", "第 3–4 "]
    assert record_review_reasons(record) == []
    assert {item["severity"] for item in _summary_issues([record])} == {"info"}
    record.pages[4].inplace_untranslated = 1  # 没翻出来的照旧要看
    assert len(record_review_reasons(record)) == 1


@pytest.mark.parametrize("severities, marks, state", [
    ([], [], "done"), (["info", "resolved"], ["info"], "done"), (["info", "needs_review"], [], "completed_with_issues"),
    ([None], [], "completed_with_issues"), (["info"], [None], "completed_with_issues")])  # Excel 的标记只在复核清单里
def test_a_task_with_only_information_lines_is_done(severities, marks, state):
    issues, items = ([{"severity": item} if item else {} for item in group] for group in (severities, marks))
    assert _finished_state({"issues": issues, "review": {"items": items, "total_count": len(items)}}) == state
    assert _finished_state({"issues": issues, "review": {"items": items, "total_count": 9}}) == ("completed_with_issues" if issues else "done")


def test_pdf_reshaped_page_that_was_not_reviewed_says_so():
    page = _page(1, emergency_ratio_normalized=True, check_notes=({"kind": NOT_REVIEWED},), translated_image_path="/p.png")
    assert unchecked_pages([page]) == [page]


def test_adapter_notes_are_listed_but_not_counted():
    calls = []
    shell = SimpleNamespace(
        add_review=lambda *a, **k: calls.append(("review", a[3])), add_review_note=lambda *a, **k: calls.append(("note", a[3])))
    output = OutputFile("a", review_count=2, review_items=[ReviewItem("竖排", note=True), ReviewItem("放不下")])
    assert OutputFile.from_dict(output.to_dict()).review_items == output.review_items
    job = SimpleNamespace(shell=shell, output=output, units=[], path=Path("a"), extra_review_count=0)
    adapter_review(job)
    assert calls == [("note", "竖排"), ("review", "放不下")] and job.extra_review_count == 1


def test_cad_content_the_app_cannot_read_is_said_once_with_the_count(tmp_path, monkeypatch):
    monkeypatch.setattr(process_artifacts, "APP_DATA_DIR", tmp_path / "app-data")
    source = tmp_path / "plan.dxf"
    texts = "".join(f"0\nTEXT\n5\n4{n}\n8\n0\n1\n{text}\n" for n, text in enumerate(["平面图", "很长的说明" * 9, "另一段说明" * 9]))
    source.write_text(f"0\nSECTION\n2\nENTITIES\n{texts}0\nENDSEC\n0\nEOF\n", encoding="utf-8")
    runner = CadTaskRunner(
        files=[SimpleNamespace(path=source, name=source.name, format="dxf")], source_root=tmp_path, output_dir=tmp_path / "out",
        translator=lambda asked, _glossary: {text: "Plan" for text in asked},
        options=CadPipelineOptions(target_lang="en", source_lang="zh", display_mode="translation", max_text_length=20, scan_residual=False))
    runner.start()
    done = None
    while runner.needs_poll():
        message = runner.get_message(timeout=1)
        done = message if hasattr(message, "file_results") else done
    assert done.file_results[0]["status"] == "succeeded"
    assert [(item["severity"], item["count"]) for item in done.issues] == [("info", 2)]


@pytest.mark.parametrize("formula, referenced", [("=INDIRECT(\"数据!A1\")", True), (None, False)])
def test_sheet_name_kept_for_a_formula(tmp_path, formula, referenced):
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "数据"
    book.active["A1"] = formula or "文字"
    book.save(tmp_path / "a.xlsx")
    asked = {"数据": "Data"} if referenced else {"没有这张表": "Data"}
    result = rename_worksheets(tmp_path / "a.xlsx", tmp_path / "b.xlsx", asked)
    assert (result.status, result.kept_for_references) == ("preserved", referenced)



def test_word_whole_task_lines_are_notes_and_every_place_keeps_its_own_mark():
    runner = WordTaskRunner.__new__(WordTaskRunner)
    runner._queue = queue.Queue()
    runner._log = lambda *_a: None
    units = [SimpleNamespace(source_text=text, spans=("二、",)) for text in ("二、入库", "三、出库")]
    outcome = SimpleNamespace(
        residual=SimpleNamespace(fixes={}, released_notes=[]), repaired_total=0, still_needs_review=units,
        reject_reasons={}, over_cap_count=1, breaker_tripped=True)
    issues, marks = [], {}
    where = {unit.source_text: [{"file": "a.docx", "kind": "paragraph", "location": f"body.p{i}", "label": f"第 {i} 段"}]
             for i, unit in enumerate(units)}
    runner._report_residuals(outcome, quality_issues=issues, review_marks=marks, segment_locations=where)
    assert set(marks) == {"二、入库", "三、出库"}
    assert [item["severity"] for item in issues] == ["needs_review", "needs_review", "info", "info"]


def test_excel_memory_failure_is_a_note():
    runner = TaskRunner.__new__(TaskRunner)
    runner._log = lambda *_a: None
    runner._task_logger = SimpleNamespace(warning=lambda _m: None)
    runner.store_api_results_in_tm = lambda **_k: (0, "记忆库写入失败。")
    issues: list[dict] = []
    runner._store_final_translations_in_tm(
        normal_api_language_results={}, normal_api_translations={"门": "Door"}, auto_source_lang=False,
        engine=SimpleNamespace(engine_name="x"), global_translations={}, heading_majority=None, lang_pair="zh-en", max_len=25,
        residual_result=SimpleNamespace(convention=None), target_lang="en", text_source_scopes={}, quality_issues=issues)
    assert [item["severity"] for item in issues] == ["info"]
