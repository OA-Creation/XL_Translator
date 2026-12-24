"""The review pages attached to the output follow 「没问题」, through HTTP and a real two-page PDF. No model is called."""
import json
from pathlib import Path
import shutil
from unittest.mock import patch

import fitz
import pytest

from api.task_contracts import TaskInputError
from core.formats.pdf import pdf_image_translation
from tests import test_pdf_page_checks as checks
from tests.test_pdf_page_checks import check
from tests.test_pdf_scan_numbers_redraw import FILE, TASK, URL

completed, finished = checks.completed, checks.finished


@pytest.fixture
def reviewed(finished):
    """Both pages have a review page in the output, as after a run that found wrong numbers."""
    api, task, images, record, restart = finished
    runner = task.runner
    runner._image_page_reviews = {
        (str(record.source_path), page.page_number): {
            "source_page": page.page_number, "label": "", "src_image": page.source_image_path,
            "dst_image": page.translated_image_path, "attempts": 1,
            "issues": [{"id": 1, "severity": "error", "src_bbox": [60, 120, 180, 160], "src_uncertain": False,
                        "dst_bbox": [60, 120, 180, 160], "src_text": "4.75", "dst_text": "4.15"}],
        } for page in record.pages}
    runner._settings.pdf.generate_bilingual_pdf = True
    runner._assemble_scan_version(runner._prepared_files[0])
    runner._rewrite_finished_report(extra_elapsed_sec=0)
    task.result = runner.result_patch()
    runner._save_run_state()
    api.app.state.task_manager._persist_task(task)
    assert page_count(record) == 4
    return api, task, images, record, restart


def page_count(record):
    with fitz.open(record.translated_pdf_path) as document:
        return len(document)


def sync(api):
    return api.post(URL + "/review-pages", json={"file": FILE})


def behind(api):
    return api.get(URL).json()["files"][0]["review_pages_out_of_step"]


def outputs(record):
    return [Path(path).read_bytes() for path in (record.translated_pdf_path, record.bilingual_pdf_path)]


def test_a_checked_page_loses_its_review_page_and_gets_it_back(reviewed):
    api, task, images, record, _ = reviewed
    assert not behind(api)
    before = outputs(record)
    assert sync(api).json()["changed"] is False and outputs(record) == before

    check(api, 1)
    assert behind(api) and outputs(record) == before  # a mark alone does not touch the file
    assert sync(api).json()["changed"] is True
    assert page_count(record) == 3 and not behind(api)
    assert task.runner._assembled_page_maps[str(record.source_path)]["page_output_indices"] == {1: 0, 2: 1}
    assert task.result["image_review"]["source_pages"] == [2]

    check(api, 2)
    sync(api)
    assert page_count(record) == 2 and not task.result.get("image_review") and task.state == "done"

    check(api, 1, checked=False)
    assert behind(api)
    sync(api)
    assert page_count(record) == 3 and task.result["image_review"]["source_pages"] == [1]
    assert len(images.calls) == 2 and not task.rerun_active
    assert not list(Path(record.translated_pdf_path).parent.glob(".*before-restore"))


def test_after_a_restart(reviewed):
    api, _, images, record, restart = reviewed
    check(api, 1)
    sync(api)
    api, manager = restart()
    check(api, 2)
    assert behind(api) and sync(api).json()["changed"]
    assert page_count(record) == 2
    api, manager = restart()
    check(api, 1, checked=False)
    sync(api)
    assert page_count(record) == 3 and len(images.calls) == 2
    assert manager._history_record(TASK)["result"]["image_review"]["source_pages"] == [1]


@pytest.mark.parametrize("earlier_version", [False, True])
def test_an_update_that_was_missed_is_still_due_after_a_restart(reviewed, earlier_version):
    api, _, _, record, restart = reviewed
    if earlier_version:  # its state only has the summary for the report
        del vars(record)["reviews_attached"], vars(record)["reviews_left_out"]
        api.app.state.task_manager._tasks[TASK].runner._save_run_state()
        api, _ = restart()
    check(api, 1)
    api, manager = restart()
    assert behind(api) and TASK not in manager._tasks
    assert sync(api).json()["changed"] and page_count(record) == 3 and not behind(api)
    api, manager = restart()
    assert not behind(api) and TASK not in manager._tasks


@pytest.mark.parametrize("step", [
    "shutil.copy2",
    "core.formats.pdf.pdf_image_translation.build_side_by_side_pdf",
    "core.formats.pdf.pdf_image_translation.write_pdf_manifest_and_report",
])
def test_everything_stays_when_it_fails_half_way(reviewed, step):
    api, task, _, record, _ = reviewed
    check(api, 1)
    before, kept, page_map = outputs(record), dict(vars(record)), task.runner._assembled_page_maps[str(record.source_path)]
    real, calls = getattr(pdf_image_translation, step.rpartition(".")[2], shutil.copy2), []

    def full(*args, **kwargs):
        calls.append(args)
        if len(calls) > 1:  # only once: the report is written again after the files went back
            return real(*args, **kwargs)
        if step == "shutil.copy2":
            Path(args[1]).write_bytes(b"half")
        raise OSError("full")

    with patch(step, side_effect=full), pytest.raises(TaskInputError, match="保持原样"):
        sync(api)
    assert outputs(record) == before and vars(record) == kept
    assert task.runner._assembled_page_maps[str(record.source_path)] == page_map
    assert not list(Path(record.translated_pdf_path).parent.glob(".*before-restore"))
    assert not task.rerun_active and not task.runner._busy_files and behind(api)
    assert task.result["image_review"]["source_pages"] == [1, 2]
    assert json.loads(Path(task.result["manifest_path"]).read_text(encoding="utf-8"))["files"][0]["reviews_attached"] == [1, 2]
    assert sync(api).json()["changed"] and page_count(record) == 3


def test_a_failed_compressed_file_puts_everything_back(reviewed):
    api, _, _, record, _ = reviewed
    check(api, 1)
    compressed = Path(record.compressed_pdf_path)
    before = [*outputs(record), compressed.read_bytes()]
    real = pdf_image_translation.replace_output

    def full(delivered, staged, target, *args, **kwargs):
        if target == compressed:
            raise OSError("full")
        return real(delivered, staged, target, *args, **kwargs)

    with patch.object(pdf_image_translation, "replace_output", full), pytest.raises(TaskInputError, match="保持原样"):
        sync(api)
    assert [*outputs(record), compressed.read_bytes()] == before and Path(record.compressed_pdf_path) == compressed
    assert behind(api) and sync(api).json()["changed"]
    with fitz.open(compressed) as document:
        assert len(document) == 3


def test_files_that_were_not_there_before_do_not_stay_after_a_failure(reviewed):
    api, task, _, record, _ = reviewed
    check(api, 1)
    record.compressed_pdf_path = ""  # none was delivered, as after a failed compression
    task.runner._prepared_files[0].compressed_pdf_path.unlink()
    assert task.runner._settings.pdf.generate_compressed_pdf
    folder = Path(record.translated_pdf_path).parent
    files = sorted(folder.iterdir())
    built = []

    def full(*_args, **_kwargs):
        built.append(task.runner._prepared_files[0].compressed_pdf_path.is_file())
        raise OSError("full")

    with patch.object(pdf_image_translation, "build_side_by_side_pdf", full), pytest.raises(TaskInputError):
        sync(api)
    assert built == [True] and sorted(folder.iterdir()) == files and not record.compressed_pdf_path


def test_a_moved_file_is_not_made_again(reviewed):
    api, _, _, record, _ = reviewed
    check(api, 1)
    path = Path(record.translated_pdf_path)
    path.rename(path.with_name("moved.pdf"))
    with pytest.raises(TaskInputError, match="不在原来的位置"):
        sync(api)
    assert not path.exists()


def test_a_file_with_own_notes_is_left_alone(reviewed):
    api, _, _, record, _ = reviewed
    check(api, 1)
    path = Path(record.translated_pdf_path)
    path.write_bytes(path.read_bytes() + b"\n% my note\n")
    before, files = outputs(record), sorted(path.parent.iterdir())
    with pytest.raises(TaskInputError, match="改动过"):
        sync(api)
    assert outputs(record) == before and sorted(path.parent.iterdir()) == files
    assert record.pages[0].checked  # the mark itself stays
