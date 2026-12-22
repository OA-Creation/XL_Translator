"""A failed or killed number redraw costs neither the page nor a second bill."""
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.review_edit import number_choices as choices
from core.review_edit import number_redraw, store
from core.review_edit.store import delivered_path, task_dir
from tests import test_pdf_scan_numbers_redraw as redraw
from tests.test_pdf_scan_numbers_redraw import (
    FILE, PAGE, TASK, URL, choose, numbers_page, wait,
)

completed = redraw.completed


def confirm(api, task, images):
    images.finish.set()
    response = api.post(URL + "/numbers/confirm", json=PAGE)
    assert response.status_code == 200
    wait(task)
    return numbers_page(api)


def with_word(task, record, *, delivered=True):
    """The whole file went through Word once; the working copy has changed since the delivery."""
    runner = task.runner
    runner._outputs.bind(delivered_path(TASK))
    runner._settings.pdf.also_save_word = True
    working = runner._process_work_dir / "segment.docx"
    working.write_bytes(b"old word")
    # No page points at this segment, so the PDF is still put together from the page images.
    record.word_segments = [{"segment": 99, "status": "done", "docx_path": str(working), "first_page": 1, "last_page": 2}]
    runner._document_kinds[str(runner._prepared_files[0].item.path)] = SimpleNamespace(pages=[])
    if delivered:
        runner._save_word_copy(record, runner._prepared_files[0])
        assert record.translated_docx_path
    working.write_bytes(b"new word")
    if runner._save_run_state:
        runner._save_run_state()
    return Path(record.translated_pdf_path).with_suffix(".docx")


def leftovers(*roots):
    return sorted(p.name for root in roots for p in root.rglob("*") if p.is_file() and (p.name.endswith((".before-numbers", ".img"))
                  or p.name.startswith("scan-redraw")))


def test_image_is_reused_when_only_the_delivery_failed(completed, tmp_path):
    api, task, images, record = completed
    choose(api)
    with patch.object(task.runner, "_assemble_scan_version", side_effect=OSError(28, "disk full")):
        failed = confirm(api, task, images)
    assert failed["redraw_state"] == "failed" and failed["redraw_saved"] and len(images.calls) == 3
    done = confirm(api, task, images)
    assert done["applied"] and not done["redraw_saved"] and len(images.calls) == 3
    assert leftovers(tmp_path) == []


def test_another_choice_does_not_get_the_saved_image(completed):
    api, task, images, record = completed
    choose(api)
    with patch.object(task.runner, "_assemble_scan_version", side_effect=OSError("disk full")):
        confirm(api, task, images)
    choose(api, values=("1.700", "007", None))
    assert not numbers_page(api)["redraw_saved"]
    choose(api)
    assert numbers_page(api)["redraw_saved"]
    choose(api, values=("1.700", "007", None))
    assert confirm(api, task, images)["applied"] and len(images.calls) == 4
    assert '"literal": "1.700"' in images.calls[-1]["review_feedback"]


def test_rejected_image_is_not_offered_again(completed, tmp_path):
    api, task, images, record = completed
    choose(api)
    wrong = ([{"source_text": "Pressure 1.80 1.80 30", "display_box": [10, 10, 90, 20]}], (100, 100))
    with patch.object(task.runner, "_read_redrawn_image_ocr", return_value=wrong):
        assert not confirm(api, task, images)["redraw_saved"]
    good, images.redraw = images.redraw, b"not an image"
    failed = confirm(api, task, images)
    assert failed["redraw_state"] == "failed" and not failed["redraw_saved"]
    images.redraw = good
    assert confirm(api, task, images)["applied"] and len(images.calls) == 5
    assert leftovers(tmp_path) == []


def test_failure_and_interruption_outlive_the_process(completed, monkeypatch):
    api, task, images, record = completed
    choose(api)
    images.fail = True
    failed = confirm(api, task, images)
    # Nothing but the file survives a restart.
    monkeypatch.setattr(choices, "_active", {})
    assert numbers_page(api) == failed
    entry = choices.list_numbers(TASK)["pages"][1]
    assert choices.claim_redraw(TASK, entry)
    assert numbers_page(api)["redraw_state"] == "redrawing"
    monkeypatch.setattr(choices, "_active", {})
    interrupted = numbers_page(api)
    assert interrupted["redraw_state"] == "failed" and "中途退出" in interrupted["redraw_error"]


@pytest.mark.parametrize("restoring", [False, True])
def test_kill_at_any_file_change_is_all_or_nothing(completed, tmp_path, tmp_path_factory, monkeypatch, restoring):
    api, task, images, record = completed
    word = with_word(task, record)
    choose(api)
    begin = choices.Changes.begin
    armed = [False]
    recording = [False]

    def begin_and_record(*args):
        recording[0] = armed[0]
        return begin(*args)

    monkeypatch.setattr(choices.Changes, "begin", begin_and_record)
    if restoring:
        assert confirm(api, task, images)["applied"]
    armed[0] = True
    # Page images live in the process folder, outside the output folder.
    roots = tmp_path, task.runner._process_work_dir
    store = tmp_path_factory.mktemp("kills")
    kills = []

    def snapshot():
        # The state on disk right now is what a process killed here would leave.
        target = store / str(len(kills))
        for i, root in enumerate(roots):
            shutil.copytree(root, target / str(i))
        kills.append(target)

    replace, unlink = os.replace, Path.unlink

    def noted(call):
        def wrapper(*args, **kwargs):
            result = call(*args, **kwargs)
            if recording[0] and any("history" not in str(a) for a in args[:1]):
                recording[0] = False
                snapshot()
                recording[0] = True
            return result
        return wrapper

    monkeypatch.setattr(os, "replace", noted(replace))
    monkeypatch.setattr(Path, "unlink", noted(unlink))
    entry_before = choices._load(TASK)["pages"][1]
    before_files = {p: p.read_bytes() for root in roots for p in root.rglob("*") if p.is_file()}

    if restoring:
        assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    else:
        assert confirm(api, task, images)["applied"]
    recording[0] = False
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(number_redraw, "owner_alive", lambda journal: False)
    after_files = {p: p.read_bytes() for root in roots for p in root.rglob("*") if p.is_file()}
    entry_after = choices._load(TASK)["pages"][1]
    delivered = [p for p in before_files.keys() | after_files.keys()
                 if p.suffix in {".pdf", ".png", ".docx"} and before_files.get(p) != after_files.get(p)]
    assert len(delivered) >= 3 and len(kills) > 6 and (restoring or word in delivered)

    outcomes = []
    for kill in kills:
        for i, root in enumerate(roots):
            shutil.rmtree(root)
            shutil.copytree(kill / str(i), root)
        choices.recover_interrupted()
        choices.recover_interrupted()
        found = {p: p.read_bytes() if p.is_file() else None for p in delivered}
        entry = choices._load(TASK)["pages"][1]
        undone = found == {p: before_files.get(p) for p in delivered}
        if undone:
            entry.pop("failure", None)
            assert entry == {k: v for k, v in entry_before.items() if k != "failure"} | {"confirmed": True}
            if not restoring:
                assert numbers_page(api)["redraw_saved"], "the paid image survives"
        else:
            assert found == {p: after_files.get(p) for p in delivered}, kill.name
            assert entry == entry_after
        outcomes.append(undone)
        assert not [n for n in leftovers(*roots) if not n.endswith(".img")], kill.name
    # One commit point: undone up to it, kept after it.
    assert outcomes == sorted(outcomes, reverse=True) and {True, False} <= set(outcomes)


def test_choices_on_other_pages_survive_the_undo(completed, tmp_path, monkeypatch):
    api, task, images, record = completed
    choose(api)
    choices.confirm_page(TASK, **PAGE)
    target = tmp_path / "page.png"
    backup = tmp_path / ".page.before-numbers"
    target.write_bytes(b"new")
    backup.write_bytes(b"old")
    choices.Changes(TASK).begin(FILE, 2, {target: backup, tmp_path / "extra": None})
    choose(api, page=1)
    choices.recover_interrupted()
    assert target.read_bytes() == b"new", "the engine that owns the change is still running"
    monkeypatch.setattr(number_redraw, "owner_alive", lambda journal: False)
    choices.recover_interrupted()
    assert target.read_bytes() == b"old" and not backup.exists()
    assert choices._load(TASK)["pages"][0]["items"][0]["choice"]["value"] == "1.600"
    assert not list(task_dir(TASK).glob("scan-redraw*"))


def test_undo_waits_when_a_file_cannot_be_put_back(completed, tmp_path, monkeypatch):
    api, task, images, record = completed
    choose(api)
    drive = tmp_path / "drive"
    backup = drive / ".gone.before-numbers"
    choices.Changes(TASK).begin(FILE, 2, {drive / "gone": backup})
    monkeypatch.setattr(number_redraw, "owner_alive", lambda journal: False)
    choices.recover_interrupted()
    assert (task_dir(TASK) / "scan-redraw.json").exists()
    drive.mkdir()
    backup.write_bytes(b"back on the drive")
    choices.recover_interrupted()
    assert (drive / "gone").read_bytes() == b"back on the drive"
    assert not (task_dir(TASK) / "scan-redraw.json").exists()


def retry_at_once(monkeypatch):
    """Only for the file retries. Patching time.sleep itself makes every background poller in the process spin."""
    for module in (number_redraw, store):
        monkeypatch.setattr(module, "time", SimpleNamespace(sleep=lambda seconds: None))


def locked(monkeypatch, *names):
    """Windows refuses to replace or delete a file another program holds open."""
    real, unlink = os.replace, Path.unlink

    def replace(source, target, **kwargs):
        if Path(target).name in names or Path(source).name in names:
            raise PermissionError(13, "in use", str(target))
        return real(source, target, **kwargs)

    def remove(path, **kwargs):
        if path.name in names:
            raise PermissionError(13, "in use", str(path))
        return unlink(path, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "unlink", remove)
    retry_at_once(monkeypatch)


def delivered(record):
    return {p: Path(p).read_bytes() for p in (record.translated_pdf_path, record.compressed_pdf_path)}


def backups(task, tmp_path):
    return [n for n in leftovers(tmp_path, task.runner._process_work_dir) if not n.endswith(".img")]


def test_open_pdf_leaves_nothing_behind_and_costs_one_image(completed, tmp_path, monkeypatch):
    api, task, images, record = completed
    choose(api)
    before = delivered(record)
    with monkeypatch.context() as patched:
        locked(patched, Path(record.translated_pdf_path).name)
        for _ in range(3):
            assert confirm(api, task, images)["redraw_saved"]
            assert delivered(record) == before and backups(task, tmp_path) == []
    assert len(images.calls) == 3
    assert confirm(api, task, images)["applied"] and len(images.calls) == 3


def test_unfinished_undo_blocks_paid_work_and_keeps_newer_choices(completed, tmp_path, monkeypatch):
    api, task, images, record = completed
    choose(api)
    before = delivered(record)
    pdf = Path(record.translated_pdf_path)
    assemble = task.runner._assemble_scan_version

    def opened_afterwards(prepared):
        assemble(prepared)
        locked(patched, pdf.name)
        raise OSError("failed after the PDF was replaced")

    with monkeypatch.context() as patched:
        patched.setattr(task.runner, "_assemble_scan_version", opened_afterwards)
        assert confirm(api, task, images)["redraw_state"] == "failed"
        assert delivered(record) != before and len(images.calls) == 3
        choose(api, values=("1.700", "007", None))
        # Neither this page nor any other may be regenerated on top of it.
        assert "没有调用模型" in confirm(api, task, images)["redraw_error"]
        assert api.post(URL + "/rerun", json={**PAGE, "page": 1}).status_code == 200
        wait(task)
        assert "没有调用模型" in task.runner.page_rerun_state()["error"]
        assert len(images.calls) == 3
    done = confirm(api, task, images)
    assert done["applied"] and done["items"][0]["current"] == "1.700" and len(images.calls) == 4
    assert backups(task, tmp_path) == []
    after = delivered(record)
    monkeypatch.setattr(number_redraw, "owner_alive", lambda journal: False)
    choices.recover_interrupted()
    assert delivered(record) == after


def test_refused_commit_undoes_everything(completed, tmp_path, monkeypatch):
    api, task, images, record = completed
    choose(api)
    before = delivered(record)
    with monkeypatch.context() as patched:
        real = os.replace

        def replace(source, target, **kwargs):
            if Path(target).name == "scan-redraw.done.json":
                raise PermissionError(13, "in use")
            return real(source, target, **kwargs)

        patched.setattr(os, "replace", replace)
        retry_at_once(patched)
        failed = confirm(api, task, images)
    assert failed["redraw_state"] == "failed" and failed["redraw_saved"]
    assert failed["items"][0]["current"] == "1.80" and delivered(record) == before
    assert backups(task, tmp_path) == []
    assert confirm(api, task, images)["applied"] and len(images.calls) == 3


@pytest.mark.parametrize("broken", ["_write_accepted_page_image", "_apply_quality_flags"])
def test_local_error_does_not_throw_the_paid_image_away(completed, broken):
    api, task, images, record = completed
    choose(api)
    with patch.object(task.runner, broken, side_effect=OSError(28, "disk full")) as failing:
        assert confirm(api, task, images)["redraw_saved"] and failing.called
    with patch.object(number_redraw, "load_image", side_effect=PermissionError(13, "in use")):
        assert confirm(api, task, images)["redraw_saved"]
    assert confirm(api, task, images)["applied"] and len(images.calls) == 3


@pytest.mark.parametrize("name", ["scan-redraw.json", "scan-redraw.done.json"])
def test_unusable_leftovers_never_block_the_task(completed, tmp_path, name):
    api, task, images, record = completed
    choose(api)
    (task_dir(TASK) / name).write_bytes(b"")
    number_redraw.keep_image(TASK, numbers_page(api), b"")
    assert not numbers_page(api)["redraw_saved"]
    choices.recover_interrupted()
    assert (task_dir(TASK) / name).with_suffix(".bad").exists()
    choices.Changes(TASK).begin(FILE, 2, {tmp_path / "gone": tmp_path / "gone too"})
    assert confirm(api, task, images)["applied"] and len(images.calls) == 3


def test_locked_pdf_and_refused_commit_keep_the_next_choice(completed, monkeypatch):
    api, task, images, record = completed
    choose(api)
    pdf = Path(record.translated_pdf_path).name
    commit = choices.Changes.commit
    with monkeypatch.context() as patched:
        def refused(changes):
            locked(patched, pdf, "scan-redraw.done.json")
            commit(changes)

        patched.setattr(choices.Changes, "commit", refused)
        failed = confirm(api, task, images)
        assert failed["redraw_state"] == "failed" and failed["items"][0]["current"] == "1.80"
        choose(api, values=("1.700", "007", None))
    done = confirm(api, task, images)
    assert done["applied"] and done["items"][0]["current"] == "1.700" and len(images.calls) == 4


def test_change_of_another_live_engine_is_left_alone(completed, tmp_path, monkeypatch):
    target, backup = tmp_path / "page.png", tmp_path / ".page.before-numbers"
    target.write_bytes(b"new")
    backup.write_bytes(b"old")
    choices.Changes(TASK).begin(FILE, 2, {target: backup})
    monkeypatch.setattr(choices.os, "getpid", lambda: -1)
    with pytest.raises(OSError):
        choices.settle_changes(TASK)
    assert target.read_bytes() == b"new" and backup.exists()
