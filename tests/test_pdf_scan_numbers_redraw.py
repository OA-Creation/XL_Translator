"""Confirm through HTTP, spend one image request, rebuild and restore a real two-page PDF."""
from functools import partial
from pathlib import Path
from threading import Event
import time
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import settings
from api.routes import tasks
from api.task_manager import ApiTask, TaskConflictError, TranslationTaskManager
from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_scan_numbers import remember_numbers, number_page
from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name
from core.review_edit import number_choices as choices
from core.task_history import TaskHistoryStore
from tests.test_pdf_image_translation import (
    _drain_all_messages, _page_review_settings, _png_bytes, _write_multi_page_pdf,
)

TASK = "scan-redraw"
URL = f"/api/tasks/{TASK}/pdf-pages"
FILE = "source.pdf"
PAGE = {"file": FILE, "page": 2}


class Images:
    def __init__(self):
        self.calls = []
        self.started = Event()
        self.finish = Event()
        self.fail = False
        self.initial = _png_bytes(1200, 1600, "white")
        self.redraw = _png_bytes(1200, 1600, "red")

    def generate_page(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) <= 2:
            return self.initial
        self.started.set()
        assert self.finish.wait(10)
        if self.fail:
            raise RuntimeError("image unavailable")
        return self.redraw


def client(manager):
    app = FastAPI()
    app.state.task_manager = manager
    tasks.register(app)
    return TestClient(app)


@pytest.fixture
def completed(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "APP_DATA_DIR", tmp_path)
    monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "1")
    source = tmp_path / FILE
    _write_multi_page_pdf(source, [{"media_box": (0, 0, 450, 600)}] * 2)
    config = _page_review_settings(tmp_path)
    config.pdf.page_retry_attempts = 0
    images = Images()
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=source, name="source", size_kb=1, page_count=2)], config,
        source_root=tmp_path, image_client=images, task_logger_enabled=False,
    )
    with patch("core.model_roles.get_key", return_value="fake"):
        runner._run()
        _drain_all_messages(runner)
        assert len(images.calls) == 2
        record = runner._prepared_files[0].record
        pages = []
        for page in record.pages:
            key = (str(source), page.page_number)
            text = "Pressure 1.80 1.80 30"
            target = "压力 1.80 1.80 30"
            row = dict(source_text=text, translation=target, origin="model_read",
                       display_box=[10, 10, 90, 20], decision="write")
            remember_numbers(runner, key, [row], (100, 100))
            runner._page_text_cache[key] = [(text, target)]
            pages.append(number_page(runner, record, page))
        choices.save_numbers(TASK, pages)
        manager = TranslationTaskManager(history_store=TaskHistoryStore(tmp_path / "history.json"))
        task = ApiTask(task_id=TASK, surface="pdf", source_path=str(source), source_label=FILE,
                       runner=runner, lease=None, created_at=time.time(), state="completed", terminal=True)
        manager._tasks[TASK] = task
        try:
            with client(manager) as api:
                yield api, task, images, record
        finally:
            images.finish.set()
            manager.shutdown()


def choose(api, page=2, values=("1.600", "007", None)):
    for i, value in enumerate(values, 1):
        response = api.post(URL + "/numbers/choose", json={
            "file": FILE, "page": page, "item_id": i, "kind": "typed" if value else "unsure", "value": value or "",
        })
        assert response.status_code == 200


def wait(task):
    with task.condition:
        assert task.condition.wait_for(lambda: not task.rerun_active, timeout=15)


def page_bytes(record):
    return {p.page_number: Path(p.translated_image_path).read_bytes() for p in record.pages}


def test_redraw_once_only_changed_page_and_restore(completed):
    api, task, images, record = completed
    before = page_bytes(record)
    choose(api, 1, ("1.80", "1.80", None))
    unchanged = api.post(URL + "/numbers/confirm", json={**PAGE, "page": 1}).json()
    assert unchanged["needs_review"] and unchanged["pages_to_redraw"] == 0
    assert len(images.calls) == 2
    choose(api)
    assert api.get(URL + "/numbers").json()["pages_to_redraw"] == 1
    assert api.post(URL + "/numbers/confirm", json=PAGE).json()["redrawing"]
    assert images.started.wait(5)
    api.post(URL + "/numbers/confirm", json=PAGE)
    assert choices.changed_pages(TASK) == [(FILE, 2)]
    with pytest.raises(ValueError):
        choices.choose_number(TASK, **PAGE, item_id=1, kind="clear")
    images.finish.set()
    wait(task)
    assert not task.runner.page_rerun_state()["error"]
    after = page_bytes(record)
    assert before[1] == after[1] and before[2] != after[2]
    page = next(p for p in record.pages if p.page_number == 2)
    assert Path(page.previous_image_path).read_bytes() == before[2]
    assert len(images.calls) == 3
    request = images.calls[-1]
    assert request["page_translations"] == [("Pressure 1.600 007 30", "压力 1.600 007 30")]
    assert '"literal": "007"' in request["review_feedback"]
    assert '"literal": "30"' not in request["review_feedback"]
    assert choices.changed_pages(TASK) == []
    done = api.post(URL + "/numbers/confirm", json=PAGE).json()
    assert done["applied"] and done["needs_review"] and done["unsure"] == 1
    assert [i["current"] for i in done["items"]] == ["1.600", "007", "30"]
    assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    assert page_bytes(record) == before and len(images.calls) == 3
    assert choices.changed_pages(TASK) == [(FILE, 2)]


def test_interrupted_confirmation_no_runner_then_retry(completed, tmp_path):
    api, task, images, record = completed
    choose(api)
    other = TranslationTaskManager(history_store=TaskHistoryStore(tmp_path / "other.json"))
    try:
        with client(other) as restarted:
            pending = restarted.post(URL + "/numbers/confirm", json=PAGE).json()
            assert pending["redraw_unavailable"] and not pending["applied"]
            assert choices.changed_pages(TASK) == [(FILE, 2)]
            assert len(images.calls) == 2
    finally:
        other.shutdown()
    images.finish.set()
    api.post(URL + "/numbers/confirm", json=PAGE)
    wait(task)
    assert len(images.calls) == 3 and not choices.changed_pages(TASK)


def test_failed_redraw_retains_pending_and_old_output(completed):
    api, task, images, record = completed
    before = page_bytes(record)
    original = Path(record.translated_pdf_path).read_bytes()
    choose(api)
    images.fail = True
    images.finish.set()
    api.post(URL + "/numbers/confirm", json=PAGE)
    wait(task)
    assert task.runner.page_rerun_state()["error"]
    assert choices.changed_pages(TASK) == [(FILE, 2)]
    assert page_bytes(record) == before and Path(record.translated_pdf_path).read_bytes() == original
    images.fail = False
    api.post(URL + "/numbers/confirm", json=PAGE)
    wait(task)
    assert len(images.calls) == 4 and not choices.changed_pages(TASK)


def test_switch_off_hides_choices_and_performs_no_action(completed, monkeypatch):
    api, task, images, record = completed
    choose(api)
    before = page_bytes(record)
    monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "0")
    assert api.get(URL + "/numbers").json() == {"enabled": False, "pages": []}
    assert not choices.changed_pages(TASK)
    assert len(images.calls) == 2 and page_bytes(record) == before


def test_conflicting_output_ocr_rolls_back(completed):
    api, task, images, record = completed
    before = page_bytes(record)
    choose(api)
    images.finish.set()
    ocr = ([{"source_text": "Pressure 1.80 1.80 30", "display_box": [10, 10, 90, 20]}], (100, 100))
    with patch.object(task.runner, "_read_redrawn_image_ocr", return_value=ocr):
        api.post(URL + "/numbers/confirm", json=PAGE)
        wait(task)
    assert len(images.calls) == 3
    assert choices.changed_pages(TASK) == [(FILE, 2)]
    assert page_bytes(record) == before


def test_switch_off_normal_rerun_keeps_unmodified_request(completed, monkeypatch):
    api, task, images, record = completed
    choose(api)
    choices.confirm_page(TASK, **PAGE)
    monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "0")
    before = page_bytes(record)
    images.redraw = images.initial
    images.finish.set()
    assert api.post(URL + "/rerun", json=PAGE).status_code == 200
    wait(task)
    assert not task.runner.page_rerun_state()["error"]
    assert page_bytes(record) == before
    assert images.calls[-1]["review_feedback"] is None
    assert images.calls[-1]["page_translations"] == [("Pressure 1.80 1.80 30", "压力 1.80 1.80 30")]


def numbers_page(api):
    return next(p for p in api.get(URL + "/numbers").json()["pages"] if p["page"] == 2)


def test_page_reports_redrawing_failed_waiting_and_unverified(completed):
    api, task, images, record = completed
    choose(api)
    assert numbers_page(api)["redraw_state"] == ""
    images.fail = True
    assert api.post(URL + "/numbers/confirm", json=PAGE).json()["redraw_state"] == "redrawing"
    assert images.started.wait(5)
    assert api.post(URL + "/numbers/confirm", json=PAGE).json()["redraw_state"] == "redrawing"
    images.finish.set()
    wait(task)
    failed = numbers_page(api)
    assert failed["redraw_state"] == "failed" and failed["redraw_error"] and not failed["redrawing"]
    assert next(p for p in api.get(URL + "/numbers").json()["pages"] if p["page"] == 1)["redraw_state"] == ""
    # A different choice starts over. The old failure says nothing about it.
    choose(api, values=("1.700", "007", None))
    assert numbers_page(api)["redraw_state"] == "" and numbers_page(api)["redraw_error"] == ""
    images.fail = False
    api.post(URL + "/numbers/confirm", json=PAGE)
    wait(task)
    done = numbers_page(api)
    assert done["redraw_state"] == "unverified" and done["redraw_error"] == ""
    assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    assert numbers_page(api)["redraw_state"] == "not_applied"


def test_only_unsure_numbers_are_not_reported_as_a_failed_check(completed):
    api, task, images, record = completed
    choose(api, values=("1.80", "1.80", None))
    assert api.post(URL + "/numbers/confirm", json=PAGE).json()["redraw_state"] == ""


def fail_once(api, task, images):
    choose(api)
    images.fail = True
    images.finish.set()
    api.post(URL + "/numbers/confirm", json=PAGE)
    wait(task)
    images.fail = False
    return numbers_page(api)


def test_failure_names_the_cause_and_survives_a_rejected_retry(completed):
    api, task, images, record = completed
    failed = fail_once(api, task, images)
    assert "图像翻译模型" in failed["redraw_error"] and "已保留上一版译文" in failed["redraw_error"]
    task.rerun_active = True
    try:
        with pytest.raises(TaskConflictError):
            api.post(URL + "/numbers/confirm", json=PAGE)
    finally:
        task.rerun_active = False
    assert numbers_page(api) == failed
    assert len(images.calls) == 3


def test_ordinary_regeneration_ends_the_failed_state(completed):
    api, task, images, record = completed
    task.runner._save_number_pages = partial(choices.save_numbers, TASK)
    fail_once(api, task, images)
    assert api.post(URL + "/rerun", json=PAGE).status_code == 200
    wait(task)
    assert not task.runner.page_rerun_state()["error"]
    assert not any(p["redraw_state"] == "failed" for p in api.get(URL + "/numbers").json()["pages"])
