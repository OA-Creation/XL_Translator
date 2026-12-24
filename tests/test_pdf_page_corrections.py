"""Corrections from the review window: one page is redrawn with one image request, and they are kept for the next redraw."""
import json
import pickle
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api.task_contracts import TaskInputError
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_models import PdfPageActionError
from core.formats.pdf.pdf_page_checks import page_version
from core.formats.pdf.pdf_page_corrections import resolve_corrections
from core.formats.pdf.pdf_reopen import state_path
from core.formats.pdf.pdf_review import PdfPageReviewResult, PdfReviewIssue, PdfReviewModelUnavailableError
from core.network_wait import NetworkWaitLeft
from core.model_roles import SOURCE_INDEPENDENT
from tests import test_pdf_page_checks as checks
from tests.test_pdf_page_checks import SPOT, TASK, check, pages
from tests.test_pdf_scan_numbers_redraw import FILE, URL, page_bytes, wait

completed, finished = checks.completed, checks.finished


def correct(api, *corrections, number=2, version=None):
    version = pages(api)[number - 1]["version"] if version is None else version
    return api.post(URL + "/rerun", json={"file": FILE, "page": number, "corrections": list(corrections), "version": version})


def asked(call):
    return json.loads(call["review_feedback"].splitlines()[-1])


def test_one_image_is_drawn_and_earlier_corrections_are_kept(finished):
    api, task, images, record, _ = finished
    images.finish.set()
    before = page_bytes(record)
    version = pages(api)[1]["version"]
    assert correct(api, {"doubt": 1, "value": "4.75 kPa"}, {"find": "阀门", "value": "闸阀"}).status_code == 200
    wait(task)
    assert not task.runner.page_rerun_state()["error"] and len(images.calls) == 3
    first, other = asked(images.calls[-1])
    assert first["write"] == "4.75 kPa" and first["instead_of"] == "4.15" and first["source_text"] == "4.75"
    assert all(0 < part < 1 for part in first["source_box"] + first["translated_box"])
    assert other == {"write": "闸阀", "instead_of": "阀门"}
    after = page_bytes(record)
    assert after[1] == before[1] and after[2] != before[2]
    row = pages(api)[1]
    assert row["has_previous_image"] and row["version"] != version and not row["checked"]

    # A second correction of the same place replaces the first. The other one is asked for again.
    assert correct(api, {"find": "4.75 kPa", "value": "4.75 MPa"}).status_code == 200
    wait(task)
    again = asked(images.calls[-1])
    assert [item["write"] for item in again] == ["4.75 MPa", "闸阀"] and len(images.calls) == 4
    assert again[0]["instead_of"] == "4.15" and again[0]["source_text"] == "4.75"  # the place is still known
    # Also when the page is simply regenerated, and going back takes the corrections of that version.
    api.post(URL + "/rerun", json={"file": FILE, "page": 2})
    wait(task)
    assert len(asked(images.calls[-1])) == 2 and len(images.calls) == 5
    api.post(URL + "/rerun", json={"file": FILE, "page": 1})
    wait(task)
    assert "corrections" not in (images.calls[-1].get("review_feedback") or "")


def test_going_back_takes_the_corrections_back(finished):
    api, task, images, record, _ = finished
    images.finish.set()
    correct(api, {"doubt": 1, "value": "4.75"})
    wait(task)
    assert len(record.pages[1].corrections) == 1
    assert api.post(URL + "/restore-previous", json={"file": FILE, "page": 2}).status_code == 200
    assert record.pages[1].corrections == [] and pages(api)[1]["doubts"][0]["printed"] == "4.15"


def test_refused_before_any_request(finished):
    api, task, images, record, _ = finished
    record.pages[1].error = "自动检查发现问题"  # a doubt about the whole page: it names no place
    for wrong, reason in (({"doubt": 9, "find": "阀门", "value": "4.75"}, "已经不在"), ({"find": "", "value": "4.75"}, "不完整"),
                          ({"doubt": 1, "value": "  "}, "不完整"), ({"doubt": 2, "value": "闸阀"}, "不完整"),
                          ({"find": "阀门", "value": "阀门"}, "一样")):
        with pytest.raises(TaskInputError, match=reason):
            correct(api, wrong)
    with pytest.raises(TaskInputError, match="刚刚变过"):
        correct(api, {"doubt": 1, "value": "4.75"}, version="old")
    assert len(images.calls) == 2 and not task.rerun_active and not task.runner._corrections_in_use


def test_a_failed_redraw_keeps_the_page_and_its_version(finished):
    api, task, images, record, _ = finished
    images.finish.set()
    images.fail = True
    before, version = page_bytes(record), pages(api)[1]["version"]
    correct(api, {"doubt": 1, "value": "4.75"})
    wait(task)
    row = pages(api)[1]
    assert "已保留上一版" in api.get(URL).json()["rerun"]["error"] and len(images.calls) == 3
    assert page_bytes(record) == before and row["version"] == version and record.pages[1].corrections == []


def test_a_correction_that_is_not_on_the_new_picture_is_reported(finished):
    api, task, images, record, _ = finished
    images.finish.set()
    rows = [{"source_text": "4.15"}, {"source_text": "闸阀门"}], (1200, 1600)
    with patch.object(task.runner, "_read_redrawn_image_ocr", return_value=rows):
        correct(api, {"doubt": 1, "value": "4.75"}, {"find": "阀门", "value": "闸阀"})
        wait(task)
    doubt, = [item for item in pages(api)[1]["doubts"] if item["kind"] == "correction"]
    assert doubt["source"] == "4.75" and doubt["box"] and record.status == "needs_review"
    # Asked again in other words: the image model gets one wish for this place, not two that contradict each other.
    correct(api, {"doubt": doubt["id"], "value": "4.7"}, {"find": "阀门", "value": "闸门"})
    wait(task)
    assert [item["write"] for item in asked(images.calls[-1])] == ["4.7", "闸门"]
    assert check(api, 2).status_code == 200


class Reviewer:
    def __init__(self, answer):
        self.answer, self.notes = answer, []

    def review_page(self, **request):
        self.notes.append(request["user_note"])
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize("answer", [
    PdfPageReviewResult(passed=False, blocking_issues=[PdfReviewIssue(type="number", problem="数字被改动", suggestion="")], summary="没过"),
    PdfReviewModelUnavailableError("额度用完"), NetworkWaitLeft("网络断开"),
], ids=["not passed", "review model gone", "network gone"])
def test_the_paid_page_is_delivered_and_marked_when_the_review_does_not_pass(finished, answer):
    api, task, images, record, _ = finished
    images.finish.set()
    runner, before = task.runner, page_bytes(record)
    runner._settings.pdf.review_level = "standard"
    role = runner._settings.pdf_review_model_role
    role.source_role, role.cloud_provider, role.cloud_model = SOURCE_INDEPENDENT, "custom_openai", "review-model"
    role.cloud_base_url = "https://images.example/v1"
    runner._review_client = Reviewer(answer)
    correct(api, {"doubt": 1, "value": "4.7"})
    wait(task)
    assert not runner.page_rerun_state()["error"] and len(images.calls) == 3
    assert runner._review_client.notes and '"4.7"' in runner._review_client.notes[0]
    assert page_bytes(record)[2] != before[2] and record.pages[1].corrections and record.pages[1].review_status == "failed"
    assert pages(api)[1]["quality_flagged"] or record.status == "needs_review"


@pytest.mark.parametrize("wish", [{"doubt": 1, "value": "36.9"}, {"find": "36.4", "value": "36.9"}], ids=["doubt", "find"])
def test_a_corrected_number_is_neither_reported_nor_put_back(finished, wish):
    api, task, images, record, _ = finished
    images.finish.set()
    runner = task.runner
    record.pages[1].ocr_patch_review_items = [{**SPOT, "source_value": "36.4", "printed_value": "36.1"}]
    context = PageTextCheckContext(source_texts=["Depth 36.4 m", "Total 36.4 m", "Load 58.2 kN"])
    rows = [{"source_text": text, "display_box": [0, 40 * line, 200, 40 * line + 20]}
            for line, text in enumerate(["深度 36.9 m", "合计 36.9 m", "荷载 58.7 kN"])], (1200, 1600)
    with patch.object(runner, "_page_text_check_context", return_value=context), \
            patch.object(runner, "_read_redrawn_image_ocr", return_value=rows), \
            patch.object(runner, "_evaluate_content_attempt", side_effect=AssertionError("copies numbers from the source image")):
        correct(api, wish)
        wait(task)
    assert not runner.page_rerun_state()["error"]
    page = record.pages[1]
    assert "36" not in page.quality_message and "58.2" in page.quality_message and "58.7" in page.quality_message
    assert page.quality_flags == ["number_mismatch"] and record.status == "needs_review"


def test_a_page_that_came_back_untranslated_is_marked(finished):
    api, task, images, record, _ = finished
    images.finish.set()
    runner = task.runner
    texts = ["Les essais sont faits en trois points et les valeurs sont bonnes.", "Le sol est compact et sec, sans eau visible.",
             "Les couches du terrain sont dans le tableau qui suit."] * 3
    rows = [{"source_text": text, "display_box": [0, 40 * line, 900, 40 * line + 20]} for line, text in enumerate([*texts, "4.75"])]
    with patch.object(runner, "_page_text_check_context", return_value=PageTextCheckContext(source_texts=[*texts, "4.75"])), \
            patch.object(runner, "_read_redrawn_image_ocr", return_value=(rows, (1200, 1600))):
        correct(api, {"doubt": 1, "value": "4.75"})
        wait(task)
    assert not runner.page_rerun_state()["error"] and len(images.calls) == 3
    assert "untranslated_page" in record.pages[1].quality_flags and record.status == "needs_review"


def test_a_check_that_breaks_does_not_lose_the_page(finished):
    api, task, images, record, _ = finished
    images.finish.set()
    context = PageTextCheckContext(source_texts=["4.75"])
    with patch.object(task.runner, "_page_text_check_context", return_value=context), \
            patch.object(task.runner, "_verify_redrawn_page_content", side_effect=ValueError("broken")):
        correct(api, {"doubt": 1, "value": "4.75"})
        wait(task)
    assert not task.runner.page_rerun_state()["error"] and len(images.calls) == 3
    assert "没做成" in record.pages[1].quality_message and record.status == "needs_review"


@pytest.mark.parametrize("source, breaks, state", [([], False, "not_run"), (["4.75"], True, "not_run"), (["4.75"], False, "")],
                         ids=["source not read", "check breaks after reading", "checked"])
def test_a_corrected_page_only_looks_checked_when_it_was(finished, source, breaks, state):
    """What the person wrote is no reading of the source page, and a check that broke off is none."""
    api, task, images, record, _ = finished
    images.finish.set()
    runner = task.runner
    rows = [{"source_text": "4.75", "display_box": [0, 0, 200, 20]}], (1200, 1600)
    with patch.object(runner, "_page_text_check_context", return_value=PageTextCheckContext(source_texts=source)), \
            patch.object(runner, "_inplace_hooks", SimpleNamespace(ocr_reader=lambda *_args, **_kwargs: [])), \
            patch.object(runner, "_read_redrawn_image_ocr", return_value=rows), \
            patch.object(runner, "_unfinished_page_doubts", side_effect=ValueError("broken") if breaks else None, return_value=[]):
        correct(api, {"doubt": 1, "value": "4.75"})
        wait(task)
    assert not runner.page_rerun_state()["error"] and len(images.calls) == 3
    assert pages(api)[1]["check_state"] == state


def test_words_that_stand_in_several_places(finished):
    api, task, images, record, _ = finished
    page = record.pages[1]
    page.ocr_patch_review_items = []
    first = {"source": "4.75", "printed": "4.15", "value": "4.75", "source_box": None, "box": [0.1, 0.1, 0.2, 0.12]}
    page.corrections = [dict(first)]

    def ask(find, value, *lines):
        rows = [{"source_text": text, "display_box": [100, top, 300, top + 20]} for text, top in lines]
        with patch.object(task.runner, "_read_redrawn_image_ocr", return_value=(rows, (1000, 1000))):
            return resolve_corrections(page, page_version(page), [{"find": find, "value": value}], lambda: task.runner._shown_lines(record, page))

    here, there = ("承载 4.75", 100), ("深度 4.75", 125)  # the next line of a table
    with patch.object(task.runner, "_read_redrawn_image_ocr", return_value=([{"source_text": "4.75"}, {"source_text": "深度 4.75"}], (9, 9))), \
            pytest.raises(TaskInputError, match="不止一处"):
        correct(api, {"find": "4.75", "value": "5.75"})
    assert len(images.calls) == 2 and page.corrections == [first]
    kept, other = ask("深度 4.75", "深度 5.75", here, there)
    assert kept == first and other["value"] == "深度 5.75" and other["box"]
    only, = ask("承载 4.75", "承载 5.75", here, there)
    assert only["value"] == "承载 5.75" and only["printed"] == "承载 4.15"
    only, = ask("4.75", "5.75", here)
    assert only["value"] == "5.75" and only["printed"] == "4.15" and only["box"] == first["box"]
    kept, other = ask("4.75", "5.75", there)  # the first one cannot be read there: this is another place
    assert kept == first and other["value"] == "5.75"
    # Without text recognition the list the page was drawn from is asked.
    task.runner._page_text_cache[(str(record.source_path), 2)] = [("Portance 4.75", "承载 4.15"), ("Profondeur 4.75", "深度 4.75")]
    with patch.object(task.runner, "_read_redrawn_image_ocr", side_effect=OSError), pytest.raises(PdfPageActionError, match="不止一处"):
        resolve_corrections(page, page_version(page), [{"find": "4.75", "value": "5.75"}], lambda: task.runner._shown_lines(record, page))


def test_the_page_is_delivered_when_it_cannot_be_read_afterwards(finished):
    api, task, images, record, _ = finished
    images.finish.set()
    before = page_bytes(record)
    with patch.object(task.runner, "_read_redrawn_image_ocr", side_effect=ValueError("broken")):
        correct(api, {"doubt": 1, "value": "4.75"})
        wait(task)
    assert not task.runner.page_rerun_state()["error"] and len(images.calls) == 3 and page_bytes(record)[2] != before[2]
    assert "没做成" in record.pages[1].quality_message and record.pages[1].corrections and record.status == "needs_review"


def test_a_task_saved_before_corrections_existed(finished):
    _, task, images, _, restart = finished
    images.finish.set()
    state = pickle.loads(state_path(TASK).read_bytes())
    for prepared in state["runner"]["_prepared_files"]:
        for page in prepared.record.pages:
            del page.__dict__["corrections"]
    state_path(TASK).write_bytes(pickle.dumps(state))
    api, manager = restart()
    api.post(URL + "/rerun", json={"file": FILE, "page": 2})
    wait(next(iter(manager._tasks.values())))
    assert len(images.calls) == 3
    api, manager = restart()
    assert api.post(URL + "/restore-previous", json={"file": FILE, "page": 2}).status_code == 200
    assert correct(api, {"doubt": 1, "value": "4.75"}).status_code == 200
    task, = manager._tasks.values()
    wait(task)
    assert not task.runner.page_rerun_state()["error"] and len(images.calls) == 4 and asked(images.calls[-1])[0]["write"] == "4.75"


def test_going_back_after_a_restart(finished):
    api, task, images, record, restart = finished
    images.finish.set()
    before = page_bytes(record)
    correct(api, {"doubt": 1, "value": "4.75"})
    wait(task)
    api, _ = restart()
    assert api.post(URL + "/restore-previous", json={"file": FILE, "page": 2}).status_code == 200
    assert page_bytes(record) == before


def test_after_a_restart(finished):
    _, _, images, record, restart = finished
    images.finish.set()
    api, manager = restart()
    assert api.get(URL).json()["rerun_actionable"]
    assert correct(api, {"doubt": 1, "value": "4.75"}).status_code == 200
    task, = manager._tasks.values()
    wait(task)
    assert len(images.calls) == 3 and not task.runner.page_rerun_state()["error"]
    api, _ = restart()
    row = pages(api)[1]
    assert row["version"] and Path(record.translated_pdf_path).is_file()
    correct(api, {"find": "阀门", "value": "闸阀"})
    task, = api.app.state.task_manager._tasks.values()
    wait(task)
    assert len(asked(images.calls[-1])) == 2
