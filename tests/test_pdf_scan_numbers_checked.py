"""「已核对」: a person settles what the automatic check could not, for exactly the page they saw."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from api.task_contracts import TaskInputError
from core.review_edit import number_choices as choices
from core.review_edit.store import task_dir
from tests import test_pdf_scan_numbers_redraw as redraw, test_pdf_scan_numbers_reopen as reopen
from tests.test_pdf_image_translation import _png_bytes
from tests.test_pdf_scan_numbers_redraw import PAGE, TASK, URL, choose, numbers_page, wait
from tests.test_pdf_scan_numbers_versions import generate, second

completed = redraw.completed
restart = reopen.restart


def check(api, page, checked=True, **changes):
    ids = [i["id"] for i in page["items"] if i.get("unverified") and i["choice"]["kind"] != "unsure"]
    return api.post(URL + "/numbers/check", json={
        **PAGE, "checked": checked, "image": page.get("image"), "item_ids": ids, **changes})


def refused(api, page, **changes):
    with pytest.raises(TaskInputError):
        check(api, page, **changes)
    assert not numbers_page(api)["checked"]


def record_file():
    return task_dir(TASK) / "scan-numbers.json"


def test_checked_survives_a_restart_and_can_be_taken_back(completed, restart):
    _, _, images, record = completed
    api, manager = restart()
    choose(api, values=("1.600", "007", "30"))
    page = reopen.confirm(api, manager, images)
    files = {p: p.read_bytes() for p in (Path(record.translated_pdf_path), Path(second(record).translated_image_path))}
    done = check(api, page).json()
    assert done["checked"] and done["redraw_state"] == "" and not done["needs_review"]
    api, _ = restart()
    page = numbers_page(api)
    assert page["checked"] and page["redraw_state"] == "" and page["unverified"]
    assert check(api, page, checked=False).json()["redraw_state"] == "unverified"
    assert numbers_page(api)["redraw_state"] == "unverified"
    assert "checked" not in json.loads(record_file().read_text(encoding="utf-8"))["pages"][-1]
    assert len(images.calls) == 3 and all(p.read_bytes() == data for p, data in files.items())


def test_only_the_page_that_was_seen_can_be_checked(completed):
    api, task, images, _ = completed
    page = numbers_page(api)
    refused(api, page, item_ids=[])
    generate(completed)
    page = numbers_page(api)
    before = record_file().read_bytes()
    for stale in ({"image": "0" * 64}, {"image": None}, {"item_ids": [1]}):
        refused(api, page, **stale)
    with patch.object(choices, "write_json", side_effect=OSError("disk full")):
        assert check(api, page).status_code == 503
    assert record_file().read_bytes() == before and numbers_page(api)["redraw_state"] == "unverified"
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: check(api, page), range(8)))
    assert all(a.status_code == 200 and a.json()["checked"] for a in answers)


def test_a_new_choice_redraw_or_restored_version_asks_again(completed):
    api, task, images, _ = completed
    task.runner._save_number_pages = partial(choices.save_numbers, TASK)
    generate(completed)
    first = numbers_page(api)
    assert check(api, first).json()["checked"]
    # The same reading again is not a change; another one is, and stays one after going back.
    choose(api, values=("1.600",))
    assert numbers_page(api)["checked"]
    choose(api, values=("1.700",))
    assert not numbers_page(api)["checked"]
    refused(api, numbers_page(api))

    images.started.clear()
    images.finish.clear()
    images.redraw = _png_bytes(1200, 1600, "blue")
    assert api.post(URL + "/numbers/confirm", json=PAGE).json()["redrawing"]
    assert images.started.wait(5)
    refused(api, numbers_page(api))
    images.fail = True
    images.finish.set()
    wait(task)
    failed = numbers_page(api)
    assert failed["redraw_state"] == "failed"
    refused(api, failed)
    images.fail = False
    api.post(URL + "/numbers/confirm", json=PAGE)
    wait(task)
    page = numbers_page(api)
    assert page["redraw_state"] == "unverified" and check(api, page).json()["checked"]

    for _ in range(2):
        assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
        assert not numbers_page(api)["checked"] and numbers_page(api)["redraw_state"] != ""
    assert check(api, numbers_page(api)).json()["checked"]
    images.redraw = _png_bytes(1200, 1600, "green")
    assert api.post(URL + "/rerun", json=PAGE).status_code == 200
    wait(task)
    assert not numbers_page(api)["checked"]
