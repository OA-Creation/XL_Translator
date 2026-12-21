"""The scan-number review is local and independent of page regeneration."""
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import settings
from api.routes import tasks
from core.formats.pdf import pdf_page_text_list as text_list
from core.formats.pdf.pdf_models import PdfPageRecord, PdfFileRecord, SOURCE_TYPE_PDF
from core.formats.pdf.pdf_scan_numbers import build_numbers, number_page
from core.formats.pdf.review_edit import pdf_ledger
from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name, is_enabled
from core.review_edit import number_choices as choices
from core.review_edit.store import task_dir
from tests.test_pdf_page_text_list import _ocr_row, _runner, _Translator, InplaceHooks

TASK = "scan-test"
PAGE = {"file": "a.pdf", "page": 2}
ROW = _ocr_row("V-028 1.80 30", (10, 10, 90, 20), origin="model_read", ocr_text="V-023 1.60 30")


@pytest.fixture
def enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "APP_DATA_DIR", tmp_path)
    monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "1")


@pytest.fixture
def saved(enabled):
    pages = [{**PAGE, "items": build_numbers([ROW], (100, 100)), "confirmed": False},
             {"file": "b.pdf", "page": 2, "items": build_numbers([ROW], (100, 100)), "confirmed": False}]
    choices.save_numbers(TASK, pages)
    return pages


def test_distinct_boxes_and_only_recognized_alternatives():
    items = build_numbers([ROW, dict(ROW, origin="native"), dict(ROW, display_box=None)], (100, 100))
    assert [i["current"] for i in items] == ["V-028", "1.80", "30"]
    assert [i["alternatives"] for i in items] == [["V-023"], ["1.60"], []]
    assert items[0]["box"][2] < items[1]["box"][0] < items[2]["box"][0]
    for item in items:
        left, top, right, bottom = item["crop"]
        x, y, r, b = item["box"]
        assert 0 <= left <= x < r <= right <= 1
        assert 0 <= top <= y < b <= bottom <= 1
    assert not any(i["alternatives"] for i in build_numbers([dict(ROW, ocr_text="30")], (100, 100)))
    rotated = build_numbers([ROW], (100, 100), 90)
    assert rotated[0]["box"][1] > rotated[2]["box"][1]


def test_existing_output_ocr_takes_precedence_over_source_reading():
    row = _ocr_row("1.60", (5, 5, 20, 20), decision="write", translation="1.65")
    key = ("a.pdf", 2)
    runner = SimpleNamespace(_scan_numbers={key: build_numbers([row], (100, 100))},
                             _redrawn_ocr_cache={key: ([dict(row, source_text="1.80")], (100, 100))})
    result = number_page(runner, PdfFileRecord("a", "a.pdf", "a.pdf"), PdfPageRecord(2, "src", translated_image_path="dst"))
    item, = result["items"]
    assert item["current"] == "1.80"
    assert item["alternatives"] == ["1.65", "1.60"]
    assert item["translated_box"] == item["box"]


def test_default_off_does_not_read_or_save(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "APP_DATA_DIR", tmp_path)
    monkeypatch.delenv(env_name(SCAN_NUMBER_CONFIRM), raising=False)
    assert not is_enabled(SCAN_NUMBER_CONFIRM)
    choices.save_numbers(TASK, [PAGE])
    assert not task_dir(TASK).exists()
    assert choices.list_numbers(TASK) == {"enabled": False, "pages": []}
    with pytest.raises(ValueError):
        choices.confirm_page(TASK, **PAGE)


def choose(item_id, kind, value=""):
    return choices.choose_number(TASK, **PAGE, item_id=item_id, kind=kind, value=value)


def test_confirm_unsure_reload_undo_and_revert(saved):
    choose(1, "pick", "V-028")
    choose(2, "typed", "1.68")
    with pytest.raises(ValueError):
        choices.confirm_page(TASK, **PAGE)
    choose(3, "unsure")
    assert choices.changed_pages(TASK) == []
    confirmed = choices.confirm_page(TASK, **PAGE)
    assert confirmed["confirmed"] and confirmed["needs_review"] and confirmed["unsure"] == 1
    assert choices.changed_pages(TASK) == [("a.pdf", 2)]
    # Re-running ledger collection cannot clobber a user's choices.
    choices.save_numbers(TASK, saved)
    assert choices.list_numbers(TASK)["pages"][0] == confirmed
    assert choices.list_numbers(TASK)["pages"][1]["pending"] == 3
    assert choose(2, "clear")["pending"] == 1
    assert choices.changed_pages(TASK) == []
    choose(2, "pick", "1.80")
    assert not choices.confirm_page(TASK, **PAGE)["changed"]
    assert choices.changed_pages(TASK) == []


def test_reject_unrecognized_pick_and_invalid_text(saved):
    for kind, value in [("pick", "4"), ("typed", " "), ("typed", "text"), ("unsure", "30")]:
        with pytest.raises(ValueError):
            choose(1, kind, value)
    with pytest.raises(ValueError):
        choose(4, "unsure")
    assert choices.list_numbers(TASK)["pages"][0]["pending"] == 3


def client():
    app = FastAPI()
    tasks.register(app)
    return TestClient(app)


def test_restart_with_no_live_runner(saved, monkeypatch):
    url = f"/api/tasks/{TASK}/pdf-pages/numbers"
    with client() as api:
        for item_id, kind, value in [(1, "pick", "V-028"), (2, "pick", "1.60"), (3, "unsure", "")]:
            response = api.post(url + "/choose", json={**PAGE, "item_id": item_id, "kind": kind, "value": value})
            assert response.status_code == 200
    with client() as restarted:
        page = restarted.get(url).json()["pages"][0]
        assert page["pending"] == 0 and page["unsure"] == 1 and page["changed"]
        assert restarted.post(url + "/confirm", json=PAGE).json()["confirmed"]
        monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "0")
        assert restarted.get(url).json() == {"enabled": False, "pages": []}
        assert choices.changed_pages(TASK) == []


def test_scan_only_task_from_existing_rows_to_ledger(enabled, tmp_path):
    source = tmp_path / "a.pdf"
    with pymupdf.open() as doc:
        doc.new_page()
        doc.new_page()
        doc.save(source)
    runner = _runner(tmp_path, source, hooks=InplaceHooks(translate=_Translator(), ocr_reader=None))
    runner._page_text_reader_configs = []
    page = PdfPageRecord(2, "source.png", translated_image_path="target.png")
    with patch.object(text_list, "read_rows", return_value=([dict(ROW)], "en")) as read:
        runner._build_page_text_pairs(page, source, SOURCE_TYPE_PDF, tmp_path / "w")
        assert read.call_count == 1
    record = PdfFileRecord("a", str(source), "a.pdf", pages=[page])
    runner._prepared_files = [SimpleNamespace(record=record)]
    pdf_ledger.save(runner, task_id=TASK, state="completed", result={})
    result, = choices.list_numbers(TASK)["pages"]
    assert result["pending"] == 3 and result["file"] == "a.pdf"


def test_pdfium_hidden_layer_uses_line_boxes_without_page_key_info(enabled, tmp_path):
    source = tmp_path / "hidden.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 55), "1.60 30", render_mode=3)
        page.insert_text((50, 90), "Visible 42")
        doc.save(source)
    rows = text_list.text_layer_rows(source, 0)
    size = rows[0]["scan_size"]
    assert [i["current"] for i in build_numbers(rows, size)] == ["1.60", "30"]
