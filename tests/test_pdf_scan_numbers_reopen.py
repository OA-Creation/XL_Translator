"""After a restart: the panel lists what was chosen, and confirming still redraws, delivers and restores."""
from contextlib import nullcontext
from pathlib import Path
import shutil
from unittest.mock import patch

import pytest

import settings as app_settings
from api.task_manager import ApiTask, TaskConflictError, TranslationTaskManager
from core.formats.pdf import pdf_reopen
from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_scan_numbers import remember_numbers
from core.formats.pdf.review_edit.pdf_ledger import save as save_ledger
from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name
from core.review_edit import number_choices as choices, number_redraw
from core.review_edit.store import task_dir
from core.task_history import TaskHistoryStore
from tests import test_pdf_scan_numbers_redraw as redraw
from tests.test_pdf_image_translation import _drain_all_messages, _page_review_settings, _write_multi_page_pdf
from tests.test_pdf_scan_numbers_recovery import leftovers
from tests.test_pdf_scan_numbers_redraw import FILE, PAGE, TASK, URL, choose, client, numbers_page, page_bytes, wait

completed = redraw.completed


@pytest.fixture
def restart(completed, tmp_path):
    """Finish the task as the app does, then hand out fresh managers that share nothing but the disk."""
    api, task, images, record = completed
    save_ledger(task.runner, task_id=TASK, state="done", result={})
    task.state = "done"
    task.runner._rewrite_finished_report(extra_elapsed_sec=0)
    task.result = task.runner.result_patch()
    api.app.state.task_manager._persist_task(task)
    settings = task.runner._settings
    managers = []

    def start():
        manager = TranslationTaskManager(
            history_store=TaskHistoryStore(tmp_path / "history.json"), settings_loader=lambda: settings.model_copy(deep=True))
        managers.append(manager)
        return client(manager), manager

    with patch("core.formats.pdf.pdf_image_translation.OpenAICompatibleImageGenerationClient", return_value=images):
        yield start
    images.finish.set()
    for manager in managers:
        manager.shutdown()


def confirm(api, manager, images, state="unverified"):
    images.finish.set()
    response = api.post(URL + "/numbers/confirm", json=PAGE)
    assert response.status_code == 200 and response.json()["redrawing"], response.text
    wait(manager._tasks[TASK])
    page = numbers_page(api)
    assert page["redraw_state"] == state, page
    return page


def test_choices_survive_and_the_page_is_redrawn_delivered_and_restored(completed, restart):
    first, _, images, record = completed
    choose(first, values=("1.600", "007"))
    before, pdf = page_bytes(record), Path(record.translated_pdf_path).read_bytes()
    history = dict(first.app.state.task_manager._history_record(TASK))
    api, manager = restart()
    files = api.get(URL).json()["files"]
    assert [p["page_number"] for p in files[0]["pages"]] == [1, 2]
    assert [i["choice"]["value"] for i in numbers_page(api)["items"][:2]] == ["1.600", "007"]
    assert TASK not in manager._tasks
    choose(api)
    confirm(api, manager, images)
    assert len(images.calls) == 3 and '"literal": "1.600"' in images.calls[-1]["review_feedback"]
    task = manager._tasks[TASK]
    after = task.runner._prepared_files[0].record
    assert page_bytes(after)[1] == before[1] and page_bytes(after)[2] != before[2]
    assert Path(after.translated_pdf_path) == Path(record.translated_pdf_path)
    assert Path(after.translated_pdf_path).read_bytes() != pdf
    saved = manager._history_record(TASK)
    for name in ("created_at", "source_label", "task_snapshot", "model_snapshot"):
        assert saved[name] == history[name]
    assert set(saved["result"]) >= set(history["result"])

    # And once more: the state now describes the redrawn page and its previous version.
    api, manager = restart()
    choose(api, values=("1.700", "007", None))
    confirm(api, manager, images)
    assert len(images.calls) == 4
    assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    assert numbers_page(api)["items"][0]["current"] == "1.600"
    api, manager = restart()
    choose(api, values=("1.900", "007", None))
    confirm(api, manager, images)
    assert leftovers(task_dir(TASK).parent.parent) == []


def test_failed_redraw_and_its_paid_image_survive(completed, restart):
    _, _, images, record = completed
    api, manager = restart()
    choose(api)
    with patch("core.formats.pdf.pdf_page_actions.PdfPageActionsMixin._assemble_scan_version", side_effect=OSError("full")):
        page = confirm(api, manager, images, "failed")
    assert page["redraw_saved"] and len(images.calls) == 3
    before = pdf_reopen.load(TASK)["runner"]["_prepared_files"][0].record
    assert before.pages[1].translated_image_path == record.pages[1].translated_image_path
    api, manager = restart()
    page = numbers_page(api)
    assert page["redraw_state"] == "failed" and page["redraw_saved"] and page["redraw_error"]
    confirm(api, manager, images)
    assert len(images.calls) == 3
    api, manager = restart()
    assert numbers_page(api)["redraw_state"] == "unverified"


def test_state_and_numbers_are_undone_together(completed, restart):
    _, _, images, _ = completed
    before = pdf_reopen.state_path(TASK).read_bytes()
    api, manager = restart()
    choose(api)
    with patch.object(choices, "commit_redraw", side_effect=OSError("full")):
        confirm(api, manager, images, "failed")
    assert pdf_reopen.state_path(TASK).read_bytes() == before


@pytest.mark.parametrize("gone", ["images", "output", "state", "damaged"])
def test_nothing_is_paid_when_the_page_cannot_be_rebuilt(completed, restart, gone):
    _, task, images, record = completed
    if gone == "images":
        Path(record.pages[0].translated_image_path).unlink()
    elif gone == "output":
        folder = Path(task.runner._prepared_files[0].final_output_dir)
        shutil.move(folder, folder.with_name("moved"))
    elif gone == "state":
        pdf_reopen.state_path(TASK).unlink()
    else:
        pdf_reopen.state_path(TASK).write_bytes(b"\x80not a state")
    api, manager = restart()
    choose(api)
    if gone in ("state", "damaged"):
        assert api.post(URL + "/numbers/confirm", json=PAGE).json()["redraw_unavailable"]
    else:
        with pytest.raises(ValueError, match="没有调用模型"):
            api.post(URL + "/numbers/confirm", json=PAGE)
    page = numbers_page(api)
    assert page["redraw_state"] == "not_applied" and page["items"][0]["choice"]["value"] == "1.600"
    assert len(images.calls) == 2 and TASK not in manager._tasks


def test_state_holds_no_key_and_accepts_records_from_before_an_update(completed, restart):
    api, task, _, _ = completed
    task.runner._key_overrides = {"image": "sk-secret-value"}
    record = task.runner._prepared_files[0].record
    for page in record.pages:
        del page.__dict__["previous_page_state"]
    del record.__dict__["source_pdf_sha256"]
    pdf_reopen.save(task.runner, TASK)
    raw = pdf_reopen.state_path(TASK).read_bytes()
    assert b"sk-secret-value" not in raw and b"images.example" not in raw
    loaded = pdf_reopen.load(TASK)["runner"]["_prepared_files"][0].record
    assert loaded.source_pdf_sha256 == "" and loaded.pages[0].previous_page_state == {}
    del record.pages[0].__dict__["source_image_path"]  # has no default, so nothing can stand in for it
    pdf_reopen.save(task.runner, TASK)
    assert pdf_reopen.load(TASK) is None


def test_unsaved_state_is_not_left_stale(completed, restart):
    _, task, _, _ = completed
    with patch.object(pdf_reopen, "_atomic_write_bytes", side_effect=OSError("full")):
        pdf_reopen.save(task.runner, TASK)
    assert not pdf_reopen.state_path(TASK).exists()


def test_a_text_rewrite_and_a_reopened_redraw_exclude_each_other(completed, restart):
    _, _, images, _ = completed
    api, manager = restart()
    choose(api)
    with manager.pdf_review_rewrite_lock(TASK) as runner:
        assert runner is None
        with pytest.raises(TaskConflictError), manager.pdf_review_rewrite_lock(TASK):
            pass
        with pytest.raises(TaskConflictError):
            api.post(URL + "/numbers/confirm", json=PAGE)
        pdf_reopen.update(TASK, pdf_reopen.load(TASK), lambda held: setattr(held._prepared_files[0].record.pages[0], "inplace_written", 7))
    confirm(api, manager, images)
    assert manager._tasks[TASK].runner._prepared_files[0].record.pages[0].inplace_written == 7
    assert FILE in [f["relative_path"] for f in api.get(URL).json()["files"]]


def test_numbers_that_appear_when_a_failed_page_is_generated_again(completed, restart, tmp_path):
    first, task, images, record = completed
    runner = task.runner
    held, runner._scan_numbers = runner._scan_numbers, {}
    pdf_reopen.forget(TASK)
    save_ledger(runner, task_id=TASK, state="done", result={})
    assert choices.list_numbers(TASK)["pages"] == []
    runner._scan_numbers = held
    images.finish.set()
    busy = []
    process = runner._process_prepared_pages

    def spy(*args, **kwargs):
        busy.append(pdf_reopen.load(TASK)["runner"]["_busy_files"])
        return process(*args, **kwargs)

    with patch.object(runner, "_process_prepared_pages", spy):
        assert first.post(URL + "/rerun", json=PAGE).status_code == 200
        wait(task)
    assert busy == [{FILE}] and not pdf_reopen.load(TASK)["runner"]["_busy_files"]
    assert choices.list_numbers(TASK)["pages"]
    api, manager = restart()
    choose(api)
    confirm(api, manager, images)


def test_output_edited_since_delivery_is_copied_before_it_is_replaced(completed, restart):
    _, _, images, record = completed
    output = Path(record.translated_pdf_path)
    output.write_bytes(output.read_bytes() + b"\n% my notes\n")
    edited = output.read_bytes()
    api, manager = restart()
    choose(api)
    confirm(api, manager, images)
    copies = list(output.parent.glob("*重画前*"))
    assert [copy.read_bytes() for copy in copies] == [edited] and output.read_bytes() != edited
    task = manager._tasks[TASK]
    assert any(copies[0].name in log["message"] for log in task.logs)
    api, manager = restart()
    choose(api, values=("1.700", "007", None))
    confirm(api, manager, images)
    assert len(list(output.parent.glob("*重画前*"))) == 1


def test_half_done_redraw_is_undone_before_the_state_is_read(completed, restart):
    _, _, images, record = completed
    api, manager = restart()
    choose(api)
    seen = record.pages[1].translated_image_path
    with patch.object(choices, "commit_redraw", side_effect=OSError("full")), \
            patch.object(choices.Changes, "settle", lambda self: None):
        confirm(api, manager, images, "failed")
    assert pdf_reopen.load(TASK)["runner"]["_prepared_files"][0].record.pages[1].previous_image_path
    journal = task_dir(TASK) / "scan-redraw.json"
    assert journal.exists()
    api, manager = restart()
    confirm(api, manager, images)
    page = manager._tasks[TASK].runner._prepared_files[0].record.pages[1]
    assert "scan_numbers_unverified" not in page.previous_page_state["quality_flags"]
    assert Path(page.translated_image_path).name == Path(seen).name and not journal.exists()


def test_events_continue_after_the_ones_already_shown(completed, restart, tmp_path):
    first, task, images, _ = completed
    task.next_event_id = 300
    first.app.state.task_manager._append_event(task, "log", {"level": "INFO", "message": "x"})
    first.app.state.task_manager._persist_task(task)
    api, manager = restart()
    choose(api)
    confirm(api, manager, images)
    assert all(log["event_id"] > 300 for log in manager._tasks[TASK].logs[-3:])


def annotate(path):
    path = Path(path)
    path.write_bytes(path.read_bytes() + b"\n% my notes\n")
    return path.read_bytes()


def copies(path):
    return [p.read_bytes() for p in Path(path).parent.glob(f"{Path(path).stem}_重画前_*")]


def annotate_when_ready(edited):
    """Someone opens a.pdf as soon as it appears, while the task is still busy with b.pdf."""
    finalize = PdfImageTranslationRunner._finalize_file_record

    def finalize_and_annotate(self, prepared, **kwargs):
        finalize(self, prepared, **kwargs)
        if prepared.record.name.startswith("a") and prepared.record.translated_pdf_path:
            edited.append(annotate(prepared.record.translated_pdf_path))

    return patch.object(PdfImageTranslationRunner, "_finalize_file_record", finalize_and_annotate)


@pytest.fixture
def two_files(tmp_path, monkeypatch, request):
    """One task, two delivered PDFs, each with a number to confirm. A list as parameter: a.pdf is annotated early."""
    monkeypatch.setattr(app_settings, "APP_DATA_DIR", tmp_path)
    monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "1")
    names, images = ("a.pdf", "b.pdf"), redraw.Images()
    images.finish.set()
    for name in names:
        _write_multi_page_pdf(tmp_path / name, [{"media_box": (0, 0, 450, 600)}])
    config = _page_review_settings(tmp_path)
    config.pdf.page_retry_attempts = 0
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=tmp_path / name, name=name[0], size_kb=1, page_count=1) for name in names], config,
        source_root=tmp_path, image_client=images, task_logger_enabled=False)
    with patch("core.model_roles.get_key", return_value="fake"), patch(
            "core.formats.pdf.pdf_image_translation.OpenAICompatibleImageGenerationClient", return_value=images):
        early = getattr(request, "param", None)
        if early is not None:
            early.clear()
        with annotate_when_ready(early) if early is not None else nullcontext():
            runner._run()
        _drain_all_messages(runner)
        for name in names:
            key = (str(tmp_path / name), 1)
            row = dict(source_text="Pressure 1.80", translation="压力 1.80", origin="model_read",
                       display_box=[10, 10, 90, 20], decision="write")
            remember_numbers(runner, key, [row], (100, 100))
            runner._page_text_cache[key] = [("Pressure 1.80", "压力 1.80")]
        save_ledger(runner, task_id=TASK, state="done", result={})
        runner._rewrite_finished_report(extra_elapsed_sec=0)
        store = TaskHistoryStore(tmp_path / "history.json")
        manager = TranslationTaskManager(history_store=store, settings_loader=lambda: config.model_copy(deep=True))
        task = ApiTask(task_id=TASK, surface="pdf", source_path=str(tmp_path), source_label="2", runner=runner,
                       lease=None, created_at=1, state="done", terminal=True, result=runner.result_patch())
        manager._tasks[TASK] = task
        manager._persist_task(task)
        managers = [manager]

        def start():
            managers.append(TranslationTaskManager(
                history_store=TaskHistoryStore(tmp_path / "history.json"),
                settings_loader=lambda: config.model_copy(deep=True)))
            return client(managers[-1]), managers[-1]

        yield (client(manager), manager), start, [p.record.translated_pdf_path for p in runner._prepared_files]
        for item in managers:
            item.shutdown()


def confirm_file(api, manager, name):
    page = {"file": name, "page": 1}
    api.post(URL + "/numbers/choose", json={**page, "item_id": 1, "kind": "typed", "value": "1.600"})
    assert api.post(URL + "/numbers/confirm", json=page).json()["redrawing"]
    wait(manager._tasks[TASK])
    entry = next(p for p in api.get(URL + "/numbers").json()["pages"] if p["file"] == name)
    assert entry["redraw_state"] == "unverified", entry


@pytest.mark.parametrize("reopen", ["never", "once", "between"])
def test_annotations_in_every_file_of_a_task_are_kept(two_files, reopen):
    (api, manager), start, outputs = two_files
    edited = [annotate(path) for path in outputs]
    if reopen != "never":
        api, manager = start()
    confirm_file(api, manager, "a.pdf")
    if reopen == "between":
        api, manager = start()
    confirm_file(api, manager, "b.pdf")
    assert [copies(path) for path in outputs] == [[content] for content in edited]


def test_annotations_made_between_two_redraws_are_kept(completed, restart):
    _, _, images, record = completed
    api, manager = restart()
    choose(api)
    confirm(api, manager, images)
    edited = annotate(record.translated_pdf_path)
    choose(api, values=("1.700", "007", None))
    confirm(api, manager, images)
    assert copies(record.translated_pdf_path) == [edited]


def test_annotations_survive_a_confirm_only_text_rewrite(completed, restart):
    _, _, images, record = completed
    edited = annotate(record.translated_pdf_path)
    pdf_reopen.update(TASK, pdf_reopen.load(TASK), lambda held: None)
    api, manager = restart()
    choose(api)
    confirm(api, manager, images)
    assert copies(record.translated_pdf_path) == [edited]


def test_interrupted_plain_rerun_only_blocks_its_own_file(two_files):
    (api, manager), start, outputs = two_files
    runner = manager._tasks[TASK].runner
    held = {}

    def killed(*args, **kwargs):
        held["state"] = pdf_reopen.state_path(TASK).read_bytes()
        raise RuntimeError("stop")

    with patch.object(runner, "_process_prepared_pages", killed):
        assert api.post(URL + "/rerun", json={"file": "a.pdf", "page": 1}).status_code == 200
        wait(manager._tasks[TASK])
    pdf_reopen.state_path(TASK).write_bytes(held["state"])
    api, manager = start()
    api.post(URL + "/numbers/choose", json={"file": "a.pdf", "page": 1, "item_id": 1, "kind": "typed", "value": "1.6"})
    with pytest.raises(ValueError, match="没有调用模型"):
        api.post(URL + "/numbers/confirm", json={"file": "a.pdf", "page": 1})
    confirm_file(api, manager, "b.pdf")
    api, manager = start()
    with pytest.raises(ValueError, match="没有调用模型"):
        api.post(URL + "/numbers/confirm", json={"file": "a.pdf", "page": 1})


def test_output_edited_while_the_image_is_generated_is_kept(completed, restart):
    _, _, images, record = completed
    api, manager = restart()
    choose(api)
    assert api.post(URL + "/numbers/confirm", json=PAGE).json()["redrawing"]
    assert images.started.wait(5)
    edited = annotate(record.translated_pdf_path)
    images.finish.set()
    with patch.object(choices, "commit_redraw", side_effect=OSError("full")):
        wait(manager._tasks[TASK])
    assert numbers_page(api)["redraw_state"] == "failed"
    assert Path(record.translated_pdf_path).read_bytes() == edited == copies(record.translated_pdf_path)[0]
    saved = pdf_reopen.load(TASK)["runner"]["_prepared_files"][0].record.pages[1]
    assert Path(saved.translated_image_path).is_file()
    confirm(api, manager, images)
    assert copies(record.translated_pdf_path) == [edited]


EARLY: list = []


@pytest.mark.parametrize("two_files", [EARLY], indirect=True)
@pytest.mark.parametrize("action", ["redraw", "redraw after restart", "rerun", "restore"])
def test_annotations_made_before_the_whole_task_ends_are_kept(two_files, action):
    (api, manager), start, outputs = two_files
    assert len(EARLY) == 1 and Path(outputs[0]).read_bytes() == EARLY[0]
    if action == "redraw after restart":
        api, manager = start()
    if action.startswith("redraw"):
        confirm_file(api, manager, "a.pdf")
        confirm_file(api, manager, "b.pdf")
    else:
        page = {"file": "a.pdf", "page": 1}
        assert api.post(URL + "/rerun", json=page).status_code == 200
        wait(manager._tasks[TASK])
        if action == "restore":
            EARLY.append(annotate(outputs[0]))
            assert api.post(URL + "/restore-previous", json=page).status_code == 200
    assert sorted(copies(outputs[0])) == sorted(EARLY) and copies(outputs[1]) == []


@pytest.mark.parametrize("two_files", [EARLY], indirect=True)
def test_annotations_are_kept_with_the_switch_off(two_files, monkeypatch):
    (api, manager), _, outputs = two_files
    monkeypatch.setenv(env_name(SCAN_NUMBER_CONFIRM), "0")
    assert api.post(URL + "/rerun", json={"file": "a.pdf", "page": 1}).status_code == 200
    wait(manager._tasks[TASK])
    assert not manager._tasks[TASK].runner.page_rerun_state()["error"]
    assert copies(outputs[0]) == EARLY


def test_annotation_made_while_the_pdf_is_rebuilt_is_kept(completed, restart):
    _, _, images, record = completed
    api, manager = restart()
    choose(api)
    edited = []
    build = PdfImageTranslationRunner._build_pdf_set

    def annotate_first(self, *args):
        edited.append(annotate(record.translated_pdf_path))
        return build(self, *args)

    with patch.object(PdfImageTranslationRunner, "_build_pdf_set", annotate_first):
        confirm(api, manager, images)
    assert copies(record.translated_pdf_path) == edited


def test_retry_makes_a_new_copy_when_the_first_one_was_deleted(completed, restart):
    """A failed redraw leaves the annotated file in place, so its copy looks superfluous to the user."""
    _, _, images, record = completed
    output = Path(record.translated_pdf_path)
    edited = annotate(output)
    api, manager = restart()
    choose(api)
    with patch("core.formats.pdf.pdf_page_actions.PdfPageActionsMixin._assemble_scan_version", side_effect=OSError("full")):
        confirm(api, manager, images, "failed")
    assert output.read_bytes() == edited and copies(output) == [edited]
    for copy in output.parent.glob("*_重画前_*"):
        copy.unlink()
    confirm(api, manager, images)
    assert copies(output) == [edited]


@pytest.mark.parametrize("edit", [True, False])
def test_undo_after_a_kill_keeps_what_was_edited_since(completed, restart, monkeypatch, edit):
    _, _, images, record = completed
    output = Path(record.translated_pdf_path)
    delivered = output.read_bytes()
    api, manager = restart()
    choose(api)
    # Killed after the new PDF is in place, before the change is committed.
    with patch.object(choices, "commit_redraw", side_effect=OSError("full")), \
            patch.object(choices.Changes, "settle", lambda self: None):
        confirm(api, manager, images, "failed")
    assert output.read_bytes() != delivered
    edited = [annotate(output)] if edit else []
    monkeypatch.setattr(number_redraw, "owner_alive", lambda journal: False)
    choices.recover_interrupted()
    assert output.read_bytes() == delivered
    assert copies(output) == edited
    assert not list(output.parent.glob(".*before-numbers"))
