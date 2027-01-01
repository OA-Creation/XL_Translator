"""Review #831 regressions for verified readings, transactions and page versions."""
from functools import partial
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from core.formats.pdf.pdf_image_translation import PDF_PAGE_IMAGE_PREVIOUS_PREFIX, PdfPageActionError
from core.formats.pdf.pdf_task_report import record_review_reasons
from core.internal_switches import PAGE_KEY_INFO, env_name
from core.review_edit import number_choices as choices
from tests.test_pdf_image_translation import _png_bytes
from tests import test_pdf_scan_numbers_redraw as redraw
from tests.test_pdf_scan_numbers_redraw import (
    FILE, PAGE, TASK, URL, choose, page_bytes, wait,
)

completed = redraw.completed
VALUES = ("1.600", "007", "30")


def entry():
    return next(p for p in choices.list_numbers(TASK)["pages"] if p["page"] == 2)


def second(record):
    return next(page for page in record.pages if page.page_number == 2)


def generate(completed_task):
    api, task, images, _ = completed_task
    choose(api, values=VALUES)
    images.finish.set()
    assert api.post(URL + "/numbers/confirm", json=PAGE).status_code == 200
    wait(task)


@pytest.mark.parametrize("ocr", [
    None,
    ([], (100, 100)),
    ([{"source_text": "1 2", "display_box": [45, 10, 50, 20]}], (100, 100)),
])
def test_unverified_no_unsure_remains_reviewable_without_rebilling(completed, ocr):
    api, task, images, record = completed
    with patch.object(task.runner, "_read_redrawn_image_ocr", return_value=ocr):
        generate(completed)
    page = entry()
    assert page["applied"] and page["needs_review"] and not page["unsure"]
    assert page["unverified"] and page["pages_to_redraw"] == 0
    assert "scan_numbers_unverified" in second(record).quality_flags
    assert "无法核实" in second(record).quality_message and record_review_reasons(record)
    api.post(URL + "/numbers/confirm", json=PAGE)
    assert len(images.calls) == 3


def test_verified_and_independent_review_survive_switching_versions(completed, monkeypatch):
    api, task, images, record = completed
    monkeypatch.setenv(env_name(PAGE_KEY_INFO), "1")
    independent = {"kind": "key_info", "text": "Example Co.", "reason": "名称需核对", "detail": "公司名称"}
    second(record).inplace_review_items = [independent]
    ocr = ([{"source_text": value, "display_box": [v * 100 for v in item["box"]]}
            for value, item in zip(VALUES, entry()["items"], strict=True)], (100, 100))
    with patch.object(task.runner, "_read_redrawn_image_ocr", return_value=ocr):
        generate(completed)
    assert entry()["applied"] and not entry()["needs_review"]
    for _ in range(2):
        assert independent in second(record).inplace_review_items
        assert "第 2 页关键信息需核对" in record_review_reasons(record)
        assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    assert not entry()["needs_review"] and len(images.calls) == 3


@pytest.mark.parametrize("text", [
    "HTTP 429: Too Many Requests",
    "Rate limit reached: 3 per minute. Please try again in 20s. Add a payment method at a.example/billing",
])
def test_429_waits_then_allows_one_successful_image(completed, text):
    _, task, images, _ = completed
    send = images.generate_page
    successful = []

    def limited(**kwargs):
        if not limited.sent:
            limited.sent = True
            error = RuntimeError(text)
            error.status_code = 429
            raise error
        successful.append(kwargs)
        return send(**kwargs)

    limited.sent = False
    task.runner._settings.pdf.page_retry_attempts = 3
    with patch.object(images, "generate_page", side_effect=limited) as calls, \
            patch("core.api_concurrency_control._interruptible_sleep") as delay:
        generate(completed)
    assert delay.called and calls.call_count == 2 and len(successful) == 1
    assert entry()["applied"] and not choices.changed_pages(TASK)


def snapshot(record):
    page = second(record)
    return (
        page_bytes(record), Path(record.translated_pdf_path).read_bytes(),
        Path(page.previous_image_path).read_bytes() if page.previous_image_path else None,
        page.previous_page_state, page.quality_flags, page.inplace_review_items,
    )


@pytest.mark.parametrize("fail_at", ["record", "previous"])
def test_apply_rolls_back_both_versions_and_pdf(completed, fail_at):
    api, task, images, record = completed
    generate(completed)
    before = snapshot(record)
    old_path = Path(second(record).translated_image_path)
    choose(api, values=("10", "20", "30"))
    images.redraw = _png_bytes(1200, 1600, "blue")
    images.started.clear()
    images.finish.clear()
    api.post(URL + "/numbers/confirm", json=PAGE)
    assert images.started.wait(5)
    # A sidecar exit in the middle of the request must leave the old page at its public path.
    assert old_path.read_bytes() == before[0][2]
    assert Path(record.translated_pdf_path).read_bytes() == before[1]
    original_replace = os.replace

    def reject_previous(src, dst):
        if Path(dst).name.startswith(PDF_PAGE_IMAGE_PREVIOUS_PREFIX) and Path(src).parent.name.startswith(".numbers-"):
            raise OSError("cannot promote")
        original_replace(src, dst)

    with (patch.object(choices, "write_json", side_effect=OSError("disk full")) if fail_at == "record"
          else patch("os.replace", side_effect=reject_previous)):
        images.finish.set()
        wait(task)
    assert task.runner.page_rerun_state()["error"]
    assert snapshot(record) == before
    assert choices.changed_pages(TASK) == [(FILE, 2)] and not entry()["applied"]


def test_record_failure_on_restore_leaves_both_versions(completed):
    api, task, images, record = completed
    generate(completed)
    before = snapshot(record)
    data = entry()
    with patch.object(choices, "write_json", side_effect=OSError("disk full")), pytest.raises(PdfPageActionError):
        task.runner.restore_previous_page(relative_path=FILE, page_number=2)
    assert snapshot(record) == before and entry() == data
    assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    assert len(images.calls) == 3


def test_normal_rerun_then_restore_recovers_versioned_readings(completed):
    api, task, images, record = completed
    task.runner._save_number_pages = partial(choices.save_numbers, TASK)
    generate(completed)
    corrected = entry()
    corrected_image = page_bytes(record)[2]
    images.redraw = _png_bytes(1200, 1600, "blue")
    assert api.post(URL + "/rerun", json=PAGE).status_code == 200
    wait(task)
    ordinary = entry()
    assert ordinary["image"] != corrected["image"]
    for expected in (corrected, ordinary, corrected):
        assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
        assert entry() == expected
    assert page_bytes(record)[2] == corrected_image and len(images.calls) == 4
    assert not choices.changed_pages(TASK)
