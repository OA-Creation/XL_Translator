"""「没问题」 on a finished PDF page: counts, report and task result follow, also after a restart."""
from dataclasses import asdict
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from api.task_contracts import TaskConflictError, TaskInputError, TaskNotFoundError
from api.task_manager import TranslationTaskManager
from core.formats.pdf import pdf_reopen
from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
from core.formats.pdf.pdf_page_checks import can_check, page_doubts, page_version
from core.formats.pdf.pdf_task_report import _inplace_report_lines, _summary_issues, open_record, record_review_reasons
from core.formats.pdf.review_edit.pdf_ledger import save as save_ledger
from core.formats.pdf.review_edit.pdf_rewrite import (
    _apply_page_stats_to_record, _build_detached_result_patch, _sync_detached_manifest,
)
from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name
from core.review_edit.ledger import file_key
from core.task_history import TaskHistoryStore
from tests import test_pdf_scan_numbers_redraw as redraw
from tests.test_pdf_scan_numbers_redraw import FILE, PAGE, TASK, URL, client, wait

completed = redraw.completed
SPOT = {"source_value": "4.75", "printed_value": "4.15", "reason": "数字不一致", "kind": "number", "severity": "error",
        "index": 1, "box_px": [10, 20, 30, 40], "src_box_px": [11, 21, 31, 41]}


@pytest.fixture
def finished(completed, tmp_path, monkeypatch):
    """Both pages have a wrong number. The switch for confirming numbers is off, as people have it."""
    api, task, images, record = completed
    monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "0")
    runner = task.runner
    for page in record.pages:
        page.quality_flags = ["number_mismatch"]
        page.quality_message = "数字不一致"
        page.ocr_patch_review_items = [dict(SPOT)]
    runner._refresh_file_record_counts(record)
    record.status = "needs_review"
    task.state = "completed_with_issues"
    runner._rewrite_finished_report(extra_elapsed_sec=0)
    task.result = runner.result_patch()
    save_ledger(runner, task_id=TASK, state=task.state, result=task.result)
    api.app.state.task_manager._persist_task(task)
    settings, managers = runner._settings, []

    def restart():
        manager = TranslationTaskManager(
            history_store=TaskHistoryStore(tmp_path / "history.json"), settings_loader=lambda: settings.model_copy(deep=True))
        managers.append(manager)
        return client(manager), manager

    with patch("core.formats.pdf.pdf_image_translation.OpenAICompatibleImageGenerationClient", return_value=images):
        yield api, task, images, record, restart
    for manager in managers:
        manager.shutdown()


def pages(api):
    return api.get(URL).json()["files"][0]["pages"]


def refused(error, api, number, **request):
    with pytest.raises(error):  # the test app has no error handlers
        check(api, number, **request)


def check(api, number, checked=True, version=None):
    version = pages(api)[number - 1]["version"] if version is None else version
    return api.post(URL + "/check", json={"file": FILE, "page": number, "checked": checked, "version": version})


def test_counts_report_and_state_follow_and_it_can_be_taken_back(finished):
    api, task, images, record, _ = finished
    row = pages(api)[0]
    assert row["can_check"] and not row["checked"]
    assert row["doubts"] == [{"id": 1, "severity": "error", "kind": "number", "source": "4.75", "printed": "4.15",
                              "note": "数字不一致", "source_box": [11, 21, 31, 41], "box": [10, 20, 30, 40]}]
    output = Path(record.translated_pdf_path).read_bytes()
    assert len(task.result["issues"]) == 2

    assert check(api, 1).status_code == 200
    assert task.state == "completed_with_issues" and len(task.result["issues"]) == 1
    assert task.result["file_results"][0]["suspect_adopted_page_count"] == 1
    report = Path(task.result["report_path"]).read_text(encoding="utf-8")
    assert "确认没问题的页：第 1 页" in report and report.count("原文「4.75」") == 1
    assert pages(api)[0]["checked"] and pages(api)[0]["doubts"]  # still there to look at

    assert check(api, 2).json()["state"] == "done"
    assert task.result["issues"] == [] and record.status == "completed"
    assert check(api, 1, checked=False).json()["state"] == "completed_with_issues"
    assert [page["checked"] for page in pages(api)] == [False, True]
    assert len(images.calls) == 2 and Path(record.translated_pdf_path).read_bytes() == output


def test_a_page_that_changed_or_has_no_translation_is_refused(finished):
    api, task, _, record, _ = finished
    seen = pages(api)[0]["version"]
    record.pages[0].ocr_patch_review_items.append(dict(SPOT, printed_value="4.95"))
    refused(TaskInputError, api, 1, version=seen)
    record.pages[1].placeholder = True
    refused(TaskInputError, api, 2)
    assert not any(page.checked for page in record.pages) and not task.rerun_active
    task.rerun_active = True
    refused(TaskConflictError, api, 1)
    task.rerun_active = False


def test_a_redrawn_page_is_open_again_and_the_old_version_comes_back_checked(finished):
    api, task, images, _, _ = finished
    images.finish.set()
    old = pages(api)[1]["doubts"]
    check(api, 2)
    manager = api.app.state.task_manager
    assert manager.rerun_pdf_page(TASK, relative_path=FILE, page_number=2)
    wait(task)
    assert not pages(api)[1]["checked"] and pages(api)[1]["doubts"] != old
    assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    assert pages(api)[1]["checked"] and pages(api)[1]["doubts"] == old


def test_findings_go_back_with_a_page_redrawn_from_confirmed_numbers(completed):
    """With the switch on, a second place swaps the same two lists: they must not end up exchanged twice."""
    api, task, images, record = completed
    first = {"kind": "language_review", "text": "Valve", "reason": "语言需核对"}
    record.pages[1].ocr_patch_review_items, record.pages[1].inplace_review_items = [dict(SPOT)], [first]
    redraw.choose(api)
    images.finish.set()
    assert api.post(URL + "/numbers/confirm", json=PAGE).json()["redrawing"]
    wait(task)

    def lists():
        page = record.pages[1]
        return page.ocr_patch_review_items, page.inplace_review_items

    second = lists()
    assert (FILE, 2) in task.runner._number_versions and second != ([SPOT], [first])
    for expected in (([SPOT], [first]), second, ([SPOT], [first])):
        assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
        assert lists() == expected


def test_after_a_restart(finished):
    first, _, images, _, restart = finished
    check(first, 1)
    api, manager = restart()
    snapshot = api.get(URL).json()
    assert TASK not in manager._tasks and snapshot["check_actionable"]
    assert [page["checked"] for page in snapshot["files"][0]["pages"]] == [True, False]
    assert check(api, 2).json()["state"] == "done"
    api, manager = restart()
    assert all(page["checked"] for page in pages(api))
    assert manager._history_record(TASK)["result"]["issues"] == []
    assert len(images.calls) == 2
    pdf_reopen.state_path(TASK).unlink()
    api, _ = restart()
    assert not api.get(URL).json()["check_actionable"]
    refused(TaskNotFoundError, api, 1)


def test_nothing_is_kept_when_the_report_cannot_be_written(finished):
    api, task, _, record, _ = finished
    with patch("core.formats.pdf.pdf_image_translation.write_pdf_manifest_and_report", side_effect=OSError("full")):
        refused(TaskInputError, api, 1)
    assert not record.pages[0].checked and record.suspect_adopted_page_count == 2 and not task.rerun_active


def test_records_and_doubts_of_other_kinds_of_pages():
    text = PdfPageRecord(1, "", status="skipped_oversize", inplace_requested=True, inplace_status="done",
                         inplace_untranslated=1, inplace_review_items=[{"kind": "untranslated", "text": "Valve"}])
    kept = PdfPageRecord(2, "", status="skipped_oversize", kept_reason="没有图像模型")
    ratio = PdfPageRecord(3, "", status="emergency_normalized", emergency_ratio_normalized=True)
    assert [can_check(page) for page in (text, kept, ratio)] == [True, False, True]
    assert [d["severity"] for page in (text, ratio) for d in page_doubts(page)] == ["error", "error"]
    record = PdfFileRecord("a.pdf", "/a.pdf", "a.pdf", page_count=3, pages=[text, kept, ratio])
    before = len(record_review_reasons(record)), len(_summary_issues([record]))
    text.checked = True
    assert (len(record_review_reasons(record)), len(_summary_issues([record]))) == (before[0] - 1, before[1] - 1)
    assert text.inplace_untranslated == 1
    assert "需复核" in "".join(_inplace_report_lines(record)) and "需复核" not in "".join(
        _inplace_report_lines(open_record(record)))


def test_every_reason_is_listed_before_it_can_be_cleared():
    page = PdfPageRecord(1, "", status="emergency_normalized", emergency_ratio_normalized=True, route_note="转成 Word 失败，改用图像翻译",
                         quality_flags=["near_blank"], quality_message="译图几乎为空白",
                         ocr_patch_review_items=[dict(SPOT, severity="cosmetic")])
    record = PdfFileRecord("a.pdf", "/a.pdf", "a.pdf", page_count=1, pages=[page])
    assert [d["note"][:4] for d in page_doubts(page)] == ["数字不一", "译图几乎", "转成 W", "已自动修"]
    assert record_review_reasons(record)
    page.checked = True
    assert not record_review_reasons(record) and not _summary_issues([record])


def test_changed_text_has_to_be_looked_at_again(tmp_path):
    single = tmp_path / "page.pdf"
    single.write_bytes(b"one")
    page = PdfPageRecord(1, "", status="skipped_oversize", inplace_requested=True, inplace_status="done",
                         inplace_pdf_path=str(single), checked=True)
    before = page_version(page)
    single.write_bytes(b"other")
    assert page_version(page) != before
    _apply_page_stats_to_record(page, {"inplace_overflow": 1})
    assert not page.checked and page.inplace_overflow == 1


def test_changed_text_after_a_restart_brings_the_reason_back(tmp_path):
    """Nothing is loaded: only the page list and the stored result can say that the page is open again."""
    source = str(tmp_path / "a.pdf")
    page = PdfPageRecord(1, "", status="skipped_oversize", inplace_requested=True, inplace_status="done", checked=True,
                         route_note="几种方式都没通过检查", route_review=True)
    record = PdfFileRecord("a.pdf", source, "a.pdf", page_count=1, pages=[page], status="completed")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"files": [asdict(record)]}), encoding="utf-8")
    key = file_key(source)
    stats = {key: {1: {"route": "inplace", "inplace_overflow": 1}}}
    reopened = _sync_detached_manifest({"manifest_path": str(manifest)}, page_stats_by_file=stats, rendered_by_file={})
    result = {"issues": [], "file_results": [{"name": "a.pdf", "status": "completed"}]}
    patch = _build_detached_result_patch(
        result, {"files": [{"key": key, "path": source, "name": "a.pdf"}]}, page_stats_by_file=stats, reopened=reopened)
    assert "checked" not in json.loads(manifest.read_text(encoding="utf-8"))["files"][0]["pages"][0]
    problems = [item["problem"] for item in patch["issues"]]
    assert "几种方式都没通过检查" in problems and len(problems) == len(set(problems)) == 2
    assert patch["file_results"][0]["status"] == "needs_review"


def test_changed_text_in_an_image_file_is_listed_once(tmp_path):
    """The rewrite calls the place "图片文件", the page list calls it page 1."""
    source = str(tmp_path / "a.png")
    page = PdfPageRecord(1, "", status="success", inplace_requested=True, inplace_status="done", checked=True)
    record = PdfFileRecord("a.png", source, "a.png", page_count=1, pages=[page], status="completed", source_type="image")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"files": [asdict(record)]}), encoding="utf-8")
    key = file_key(source)
    stats = {key: {1: {"route": "screenshot", "is_screenshot": True, "inplace_overflow": 1, "inplace_untranslated": 1}}}
    reopened = _sync_detached_manifest({"manifest_path": str(manifest)}, page_stats_by_file=stats, rendered_by_file={})
    patch = _build_detached_result_patch(
        {"issues": [], "file_results": []}, {"files": [{"key": key, "path": source, "name": "a.png"}]},
        page_stats_by_file=stats, reopened=reopened)
    assert reopened and len(patch["issues"]) == len({item["problem"] for item in patch["issues"]}) == 2
