"""「同时输出 Word」: a number redraw leaves the PDF and its Word both new, or both as they were."""
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from api.surfaces.pdf import _inplace_hooks
from core import tm_manager
from core.formats.pdf import pdf_page_actions
from core.formats.pdf.pdf_vector import InplaceHooks
from core.review_edit import number_choices as choices
from core.review_edit import number_redraw
from core.review_edit.store import task_dir
from core.text_translation_service import TextTranslationService
from tests import test_pdf_scan_numbers_redraw as redraw
from tests import test_pdf_scan_numbers_reopen as reopen
from tests.test_pdf_scan_numbers_recovery import backups, confirm, leftovers, locked, with_word
from tests.test_pdf_scan_numbers_redraw import PAGE, TASK, URL, choose, wait

completed = redraw.completed
restart = reopen.restart


def copies(path):
    return [copy.read_bytes() for copy in path.parent.glob(f"{path.stem}_重画前_*{path.suffix}")]


def fail_after_delivery():
    return patch.object(choices, "commit_redraw", side_effect=OSError(28, "disk full"))


@pytest.mark.parametrize("edited", [False, True])
def test_a_failed_redraw_puts_both_back_and_a_retry_renews_both(completed, tmp_path, edited):
    api, task, images, record = completed
    word, pdf = with_word(task, record), Path(record.translated_pdf_path)
    if edited:
        word.write_bytes(b"my wording")
    before = pdf.read_bytes(), word.read_bytes()
    choose(api)
    with fail_after_delivery():
        assert confirm(api, task, images)["redraw_state"] == "failed"
    assert (pdf.read_bytes(), word.read_bytes()) == before and record.translated_docx_path == str(word)
    assert backups(task, tmp_path) == []
    assert confirm(api, task, images)["applied"] and len(images.calls) == 3
    assert pdf.read_bytes() != before[0] and word.read_bytes() == b"new word"
    assert copies(word) == ([b"my wording"] if edited else [])


def test_a_word_that_is_open_elsewhere_stops_the_whole_redraw(completed, tmp_path, monkeypatch):
    api, task, images, record = completed
    word, pdf = with_word(task, record), Path(record.translated_pdf_path)
    before = pdf.read_bytes()
    choose(api)
    with monkeypatch.context() as patched:
        locked(patched, word.name)
        failed = confirm(api, task, images)
    assert failed["redraw_state"] == "failed" and failed["redraw_saved"] and "Word" in failed["redraw_error"]
    assert pdf.read_bytes() == before and word.read_bytes() == b"old word" and backups(task, tmp_path) == []
    assert confirm(api, task, images)["applied"] and len(images.calls) == 3, "the retry is free"
    assert word.read_bytes() == b"new word"


def test_a_failed_restore_puts_both_back(completed, tmp_path):
    api, task, images, record = completed
    word, pdf = with_word(task, record), Path(record.translated_pdf_path)
    choose(api)
    assert confirm(api, task, images)["applied"]
    before = pdf.read_bytes(), word.read_bytes()
    Path(record.word_segments[0]["docx_path"]).write_bytes(b"newer word")
    with patch.object(choices.Changes, "commit", side_effect=OSError(28, "disk full")):
        with pytest.raises(ValueError, match="本次换回未生效"):
            api.post(URL + "/restore-previous", json=PAGE)
    assert (pdf.read_bytes(), word.read_bytes()) == before and backups(task, tmp_path) == []
    assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    assert pdf.read_bytes() != before[0] and word.read_bytes() == b"newer word"


def test_a_word_first_written_by_the_failed_redraw_is_taken_away_again(completed):
    api, task, images, record = completed
    word = with_word(task, record, delivered=False)
    choose(api)
    with fail_after_delivery():
        confirm(api, task, images)
    assert not word.exists() and record.translated_docx_path == ""
    assert confirm(api, task, images)["applied"]
    assert word.read_bytes() == b"new word" and record.translated_docx_path == str(word)


@pytest.mark.parametrize("fails", [False, True])
def test_a_word_of_the_same_name_that_is_not_ours_is_left_alone(completed, fails):
    api, task, images, record = completed
    word = with_word(task, record, delivered=False)
    word.write_bytes(b"somebody else's")
    inode = word.stat().st_ino
    choose(api)
    if fails:
        with fail_after_delivery():
            assert confirm(api, task, images)["redraw_state"] == "failed"
    else:
        assert confirm(api, task, images)["applied"], "a missing extra copy does not stop the redraw"
    assert word.read_bytes() == b"somebody else's" and word.stat().st_ino == inode
    assert record.translated_docx_path == "" and copies(word) == []


def test_without_the_option_no_word_is_touched_or_put_on_record(completed):
    api, task, images, record = completed
    word = with_word(task, record)
    task.runner._settings.pdf.also_save_word = False
    seen = []
    begin = choices.Changes.begin

    def spy(self, file, page, files, delivered=frozenset()):
        seen.extend(files)
        return begin(self, file, page, files, delivered)

    choose(api)
    with patch.object(choices.Changes, "begin", spy):
        assert confirm(api, task, images)["applied"]
    assert seen and word not in seen and word.read_bytes() == b"old word"


@pytest.mark.parametrize("record_age", ["current", "before this change"])
@pytest.mark.parametrize("edited", [False, True])
def test_the_next_start_puts_back_what_a_killed_redraw_left(completed, restart, monkeypatch, tmp_path, edited, record_age):
    _, task, images, record = completed
    word, pdf = with_word(task, record), Path(record.translated_pdf_path)
    before = pdf.read_bytes()
    api, manager = restart()
    choose(api)
    with fail_after_delivery(), patch.object(choices.Changes, "settle", lambda self: None):
        reopen.confirm(api, manager, images, "failed")
    assert pdf.read_bytes() != before and word.read_bytes() == b"new word"
    if edited:
        word.write_bytes(b"my wording")
    old = record_age != "current"
    if old:
        path = task_dir(TASK) / "scan-redraw.json"
        journal = json.loads(path.read_bytes())
        for entry in [entry for entry in journal["files"] if entry[0] == str(word)]:
            journal["files"].remove(entry)
            os.unlink(entry[1])
        path.write_text(json.dumps(journal), encoding="utf-8")
    monkeypatch.setattr(number_redraw, "owner_alive", lambda journal: False)
    choices.recover_interrupted()
    assert pdf.read_bytes() == before
    if old:  # it never said what the Word was like, so the file stays as it is found
        assert word.read_bytes() == (b"my wording" if edited else b"new word") and copies(word) == []
    else:
        assert word.read_bytes() == b"old word" and copies(word) == ([b"my wording"] if edited else [])
    assert [name for name in leftovers(tmp_path) if not name.endswith(".img")] == []


def test_nothing_is_paid_when_the_word_cannot_be_made_again(completed, restart):
    _, task, images, record = completed
    with_word(task, record)
    api, manager = restart()
    choose(api)
    Path(record.word_segments[0]["docx_path"]).unlink()
    images.finish.set()
    with pytest.raises(ValueError, match="没有调用模型"):
        api.post(URL + "/numbers/confirm", json=PAGE)
    assert len(images.calls) == 2


def rerun(api, task, images):
    """The plain button, on a page whose numbers were redrawn before."""
    images.finish.set()
    assert api.post(URL + "/rerun", json=PAGE).status_code == 200
    wait(task)
    return task.runner.page_rerun_state()["error"]


def test_a_plain_rerun_asks_for_the_word_to_be_closed_before_it_pays(completed, monkeypatch):
    api, task, images, record = completed
    word, pdf = with_word(task, record), Path(record.translated_pdf_path)
    choose(api)
    assert confirm(api, task, images)["applied"]
    before, paid = pdf.read_bytes(), len(images.calls)
    monkeypatch.setattr(pdf_page_actions, "is_locked", lambda path: path == word)
    for _ in range(2):
        assert "请先关闭 Word" in rerun(api, task, images)
    assert len(images.calls) == paid and pdf.read_bytes() == before
    monkeypatch.setattr(pdf_page_actions, "is_locked", lambda path: False)
    assert rerun(api, task, images) == "" and len(images.calls) == paid + 1


@pytest.mark.parametrize("reopened", [False, True])
def test_a_word_opened_while_the_image_is_made_costs_a_plain_rerun_one_image(
        completed, restart, tmp_path, monkeypatch, reopened):
    api, task, images, record = completed
    word, pdf = with_word(task, record), Path(record.translated_pdf_path)
    choose(api)
    assert confirm(api, task, images)["applied"]
    before, paid = pdf.read_bytes(), len(images.calls)
    counters = task.runner._page_counters_snapshot()
    images.redraw = images.initial
    with monkeypatch.context() as patched:
        locked(patched, word.name)
        for _ in range(2):
            error = rerun(api, task, images)
            assert "Word" in error and "再试不会重复收取" in error
            assert pdf.read_bytes() == before and len(images.calls) == paid + 1
    assert backups(task, tmp_path) == []
    if reopened:
        # Only a number redraw loads a finished task again; the other page can then be generated as before.
        api, manager = restart()
        choose(api, page=1)
        assert api.post(URL + "/numbers/confirm", json={**PAGE, "page": 1}).json()["redrawing"]
        task = manager._tasks[TASK]
        wait(task)
        assert task.runner.page_rerun_state()["error"] == "" and len(images.calls) == paid + 2
        paid += 1
        counters = task.runner._page_counters_snapshot()
    assert rerun(api, task, images) == ""
    assert task.runner._page_counters_snapshot() == counters
    page = next(p for p in task.runner._prepared_files[0].record.pages if p.page_number == 2)
    assert len(images.calls) == paid + 1 and pdf.read_bytes() != before
    assert Path(page.translated_image_path).read_bytes() != Path(page.previous_image_path).read_bytes()
    # It was used once: asking again means a new image.
    assert rerun(api, task, images) == "" and len(images.calls) == paid + 2


def test_an_unused_page_does_not_stand_in_for_a_different_request(completed, monkeypatch):
    api, task, images, record = completed
    word = with_word(task, record)
    choose(api)
    assert confirm(api, task, images)["applied"]
    paid = len(images.calls)
    with monkeypatch.context() as patched:
        locked(patched, word.name)
        assert rerun(api, task, images)
    task.runner._settings.pdf.target_lang = "en"
    assert rerun(api, task, images) == "" and len(images.calls) == paid + 2


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("changed", ["glossary", "prompt", "nothing"])
def test_new_terms_or_prompts_only_count_when_the_page_is_translated_again(
        completed, tmp_path, monkeypatch, listed, changed):
    """The image model gets a list of translated texts. A page that kept its list asks for the same image as before."""
    api, task, images, record = completed
    word, runner = with_word(task, record), task.runner
    choose(api)
    assert confirm(api, task, images)["applied"]
    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "terms" / "tm.db")
    tm_manager.init_db()
    pair = f"en-{runner._settings.pdf.target_lang}"
    monkeypatch.setattr(type(runner), "_build_page_text_pairs", lambda *args: [])  # nothing readable: never kept
    runner._page_text_hooks = _inplace_hooks(runner._settings, ())
    if not listed:
        runner._page_text_cache.clear()
    paid = len(images.calls)
    with monkeypatch.context() as patched:
        locked(patched, word.name)
        assert "再试不会重复收取" in rerun(api, task, images)
    if changed == "glossary":
        assert tm_manager.insert_manual_entry("Pressure", "压强", pair)
    elif changed == "prompt":  # as after a restart, which builds these anew from the settings in force
        monkeypatch.setattr(TextTranslationService, "system_prompt", lambda self: "formal")
    tm_manager.insert_batch([("Flow rate", "流量")], pair, max_len=50)  # saved by the app itself, not a decision of the user
    again = not listed and changed != "nothing"
    assert rerun(api, task, images) == "" and len(images.calls) == paid + 1 + again


def test_a_page_whose_list_is_first_made_by_the_paid_rerun_is_still_used(completed, monkeypatch):
    api, task, images, record = completed
    word, runner = with_word(task, record), task.runner
    choose(api)
    assert confirm(api, task, images)["applied"]
    runner._page_text_hooks = InplaceHooks(translate=None)
    runner._page_text_cache.clear()
    monkeypatch.setattr(type(runner), "_build_page_text_pairs", lambda *args: [("Pressure", "压力")])
    paid = len(images.calls)
    with monkeypatch.context() as patched:
        locked(patched, word.name)
        assert rerun(api, task, images)
    assert rerun(api, task, images) == "" and len(images.calls) == paid + 1


def test_a_restore_stopped_by_an_open_word_says_the_current_version_stays(completed, monkeypatch):
    api, task, images, record = completed
    word, pdf = with_word(task, record), Path(record.translated_pdf_path)
    choose(api)
    assert confirm(api, task, images)["applied"]
    before = pdf.read_bytes()
    locked(monkeypatch, word.name)
    with pytest.raises(ValueError, match="Word 没能更新.*已保留当前版本，本次换回未生效。"):
        api.post(URL + "/restore-previous", json=PAGE)
    assert pdf.read_bytes() == before
