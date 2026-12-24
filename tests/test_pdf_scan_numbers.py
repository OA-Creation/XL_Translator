"""The scan-number review is local and independent of page regeneration."""
import json
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
from core.api_scheduler import WeightedApiScheduler
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_scan_numbers import remember_output
from core.formats.pdf.pdf_vector.extract import native_rows
from tests import test_pdf_image_ocr_patch as patches
from tests import test_pdf_image_translation as pipeline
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


def test_existing_output_ocr_takes_precedence_over_source_reading(enabled, tmp_path):
    row = _ocr_row("1.60", (5, 5, 20, 20), decision="write", translation="1.65")
    key = ("a.pdf", 2)
    image = Image.new("RGB", (100, 100), "white")
    path = tmp_path / "delivered.png"
    image.save(path)
    context = PageTextCheckContext()
    remember_output(context, image, [dict(row, source_text="1.80")])
    runner = SimpleNamespace(_scan_numbers={key: build_numbers([row], (100, 100))},
                             _page_text_contexts={key: context})
    result = number_page(runner, PdfFileRecord("a", "a.pdf", "a.pdf"), PdfPageRecord(2, "src", translated_image_path=str(path)))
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


def test_disabled_routes_match_missing_route_before_validation(monkeypatch):
    monkeypatch.delenv(env_name(SCAN_NUMBER_CONFIRM), raising=False)
    with client() as api:
        url = f"/api/tasks/{TASK}/pdf-pages/numbers"
        assert api.get(url).status_code == 404
        for action in ("choose", "confirm"):
            for payload in ({}, {**PAGE, "kind": "unsure", "item_id": 1}):
                assert api.post(f"{url}/{action}", json=payload).status_code == 404
        assert not any("/pdf-pages/numbers" in url for url in api.get("/openapi.json").json()["paths"])


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_both_extractors_locate_rotated_cropped_hidden_numbers(enabled, tmp_path, rotation):
    pdf = tmp_path / "crop.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=550, height=760)
        page.insert_text((105, 160), "11 99", fontsize=21, render_mode=3)
        page.set_cropbox(pymupdf.Rect(60, 80, 470, 710))
        page.set_rotation(rotation)
        doc.save(pdf)
        boxes = [page.search_for(word)[0] * page.rotation_matrix for word in ("11", "99")]
        size = (page.rect.width, page.rect.height)
        rows = [dict(row, invisible_text=True) for row in native_rows(page, 72)]
    fallback = text_list.text_layer_rows(pdf, 0)
    for items in [build_numbers(rows, size), build_numbers(fallback, fallback[0]["scan_size"])]:
        assert [i["current"] for i in items] == ["11", "99"]
        for item, box in zip(items, boxes):
            x, y, r, b = item["box"]
            assert ((x+r)/2, (y+b)/2) == pytest.approx(
                ((box.x0+box.x1)/2/size[0], (box.y0+box.y1)/2/size[1]), abs=.014)


def test_missing_middle_and_engineering_separators():
    items = build_numbers([dict(ROW, source_text="V-028 30", ocr_text="V-028 1.60 30")], (100, 100))
    assert [i["current"] for i in items] == ["V-028", "1.60", "30"]
    assert items[1]["unresolved"] and not items[1]["choice"]
    assert all(not i["alternatives"] for i in items)
    text = "10x20 mm 10-20 MPa V-028 -1.6 +2"
    assert [i["current"] for i in build_numbers([_ocr_row(text, (0, 0, 100, 10))], (100, 100))] == [
        "10", "20", "10", "20", "V-028", "-1.6", "+2"]


def test_refresh_reorders_and_removes_without_losing_work(saved):
    choose(1, "pick", "V-028")
    choose(2, "typed", "1.60")
    choose(3, "unsure")
    choices.confirm_page(TASK, **PAGE)
    assert choices.changed_pages(TASK)
    old = saved[0]["items"]
    updated = [{**old[2], "id": 1}, {**old[1], "current": "1.60"}, {**old[0], "id": 3}]
    choices.save_numbers(TASK, [{**saved[0], "items": updated}, {**saved[1], "page": 3}])
    result = choices.list_numbers(TASK)
    page, added = result["pages"]
    assert added["page"] == 3 and not page["confirmed"] and not choices.changed_pages(TASK)
    assert [i["choice"] and i["choice"]["kind"] for i in page["items"]] == ["unsure", None, "pick"]
    backup, = task_dir(TASK).glob("*.bak")
    assert str(backup) in result["recovery"][0]
    assert json.loads(backup.read_bytes())["pages"][0]["items"][1]["choice"]["value"] == "1.60"
    choices.save_numbers(TASK, [])
    assert not choices.list_numbers(TASK)["pages"] and not choices.changed_pages(TASK)


@pytest.mark.parametrize("bad", [b'{', b'{"version":1,"pages":[{}]}', b'{"version":12,"pages":[]}'])
def test_damage_backup_rebuild_and_recovery_notice(saved, bad):
    path = task_dir(TASK) / "scan-numbers.json"
    path.write_bytes(bad)
    with client() as api:
        result = api.get(f"/api/tasks/{TASK}/pdf-pages/numbers").json()
    backup, = path.parent.glob("*.bak")
    assert str(backup) in result["recovery"][0] and backup.read_bytes() == bad
    choices.save_numbers(TASK, saved)
    choose(1, "pick", "V-028")
    assert choices.list_numbers(TASK)["pages"][0]["pending"] == 2


def test_old_file_preserves_choices_and_atomic_failure_leaves_bytes(saved):
    choose(1, "typed", "V-123")
    path = task_dir(TASK) / "scan-numbers.json"
    data = json.loads(path.read_bytes())
    data["version"] = 0
    path.write_text(json.dumps(data))
    assert choices.list_numbers(TASK)["pages"][0]["items"][0]["choice"]["value"] == "V-123"
    before = path.read_bytes()
    assert json.loads(before)["version"] == 1
    with patch("os.replace", side_effect=OSError("disk full")), pytest.raises(OSError):
        choose(1, "clear")
    assert path.read_bytes() == before
    with patch.object(Path, "read_bytes", side_effect=PermissionError("temporarily unavailable")):
        with pytest.raises(PermissionError):
            choices.save_numbers(TASK, saved)
        with client() as api:
            assert api.get(f"/api/tasks/{TASK}/pdf-pages/numbers").status_code == 503
    assert path.read_bytes() == before


def test_finished_rerun_and_restore_refresh_snapshot(enabled, tmp_path):
    source = tmp_path / "a.pdf"
    Image.new("RGB", (1224, 1584), "white").save(source, format="PDF", resolution=144)
    image_client = pipeline._FakeImageClient(pipeline._png_bytes(1224, 1584))
    runner = _runner(tmp_path, source, image_client=image_client)
    with patch("core.model_roles.get_key", return_value="secret"):
        runner._run()
        prepared, = runner._prepared_files
        record = prepared.record
        key = (record.source_path, 1)
        runner._scan_numbers = {key: build_numbers([ROW], (100, 100))}
        pdf_ledger.save(runner, task_id=TASK, state="done", result={})
        initial, = choices.list_numbers(TASK)["pages"]
        args = {"file": record.relative_path, "page": 1}
        for i in range(1, 4):
            choices.choose_number(TASK, **args, item_id=i, kind="unsure")
        choices.confirm_page(TASK, **args)
        image_client.image_bytes = pipeline._png_bytes(1224, 1584, "red")
        runner._execute_page_rerun(prepared, 1, None, None)
        redrawn, = choices.list_numbers(TASK)["pages"]
        assert not redrawn["confirmed"] and redrawn["image"] != initial["image"]
        choices.confirm_page(TASK, **args)
        runner.restore_previous_page(relative_path=record.relative_path, page_number=1)
        restored, = choices.list_numbers(TASK)["pages"]
        assert not restored["confirmed"] and restored["image"] == initial["image"]


def test_a_page_drawn_again_is_reviewed_again_after_the_review_was_switched_off(tmp_path):
    from tests.test_pdf_review_levels import _reply, _Reviews

    source = tmp_path / "a.pdf"
    Image.new("RGB", (1224, 1584), "white").save(source, format="PDF", resolution=144)
    runner = _runner(tmp_path, source, image_client=pipeline._FakeImageClient(pipeline._png_bytes(1224, 1584)))
    runner._settings.pdf.review_level = "standard"
    runner._review_client = reviews = _Reviews(_reply())
    model = SimpleNamespace(model="review", provider="custom_openai", base_url="", api_key="k", mode="cloud", label="")

    def blind(self):
        self._review_switched_off = "看不了图"      # as when the model turns out not to take pictures
        return model, 1, None, ""

    with patch("core.model_roles.get_key", return_value="secret"):
        with patch.object(type(runner), "_task_review_model", blind):
            runner._run()
        prepared, = runner._prepared_files
        assert prepared.record.pages[0].check_notes[0]["kind"] == "no_review_model" and not reviews.levels
        with patch.object(type(runner), "_page_review_model", lambda self: (model, 1)):
            runner._execute_page_rerun(prepared, 1, None, WeightedApiScheduler(1))
    assert reviews.levels == ["standard"] and prepared.record.pages[0].check_notes == ()
    assert "看不了图" in runner._review_switched_off    # the task as a whole was not reviewed


def test_recheck_after_patch_is_bound_to_patched_pixels(enabled, tmp_path):
    size = (1200, 1600)
    good, bad = "Weight: 36415 KG", "Weight: 36418 KG"
    paths = [tmp_path / name for name in ("src.png", "redrawn.png", "delivered.png")]
    boxes = []
    for path, text in zip(paths, (good, bad)):
        image, text_boxes = patches._draw_text_page(size, [(text, 80, 300, (25, 25, 25), 30)])
        image.save(path)
        boxes.append(text_boxes[text])
    sequence = iter([(good, boxes[0]), (bad, boxes[1]), (good, boxes[1])])

    def fake_ocr(gray, *args, **kwargs):
        text, box = next(sequence)
        return [_ocr_row(text, tuple(v * gray.size[i % 2] / size[i % 2] for i, v in enumerate(box)))]

    context = PageTextCheckContext(source_texts=[good], approved_targets=[good], has_ocr_source=True)
    remember_output(context, paths[1].read_bytes(), [_ocr_row(bad, boxes[1])])
    result = patches.replace_mismatched_regions_by_ocr(*paths, ocr_reader=fake_ocr, check_ctx=context)
    assert result.replaced_count == 1 and result.recheck_passed
    assert len(context.number_readings) == 2
    key = ("a.pdf", 2)
    runner = SimpleNamespace(_scan_numbers={key: build_numbers([_ocr_row(bad, boxes[1])], size)},
                             _page_text_contexts={key: context})
    page = PdfPageRecord(2, str(paths[0]), translated_image_path=str(paths[2]))
    item, = number_page(runner, PdfFileRecord("a", "a.pdf", "a.pdf"), page)["items"]
    assert item["current"] == "36415"
