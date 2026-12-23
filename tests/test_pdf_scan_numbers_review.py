"""A real comparison page must follow the delivered scan, including failed transactions."""
from pathlib import Path
from unittest.mock import patch

import pytest

from core.formats.pdf.pdf_component import require_fitz
from core.formats.pdf.pdf_image_translation import PdfPageActionError
from core.formats.pdf.pdf_page_text_list import _build_check_context
from core.formats.pdf.pdf_scan_numbers import remember_numbers
from core.review_edit import number_choices as choices
from tests import test_pdf_scan_numbers_redraw as redraw
from tests.test_pdf_scan_numbers_redraw import FILE, PAGE, URL, choose, wait
from tests.test_pdf_scan_numbers_versions import entry, generate, second

completed = redraw.completed


def flag(runner, record, reason):
    key = (str(record.source_path), 2)
    rows = [dict(source_text="Pressure 1.80 1.80 30", origin="model_read",
                 display_box=[10, 10, 90, 20], decision="review",
                 decision_reason=reason, unsure_numeric=reason == "unsure_numeric")]
    remember_numbers(runner, key, rows, (100, 100))
    context = _build_check_context(rows, page_box_size=(100, 100))
    runner._page_text_contexts[key] = context
    return context


def original_review(task, record):
    runner = task.runner
    assert runner._settings.pdf.image_review_pages
    page = second(record)
    context = flag(runner, record, "invented_text")
    runner._record_generation_patch_result(
        page, str(record.source_path), Path(page.translated_image_path), None, 1, check_ctx=context,
    )
    runner._finalize_file_record(runner._prepared_files[0], should_assemble=True)
    check_review(task, record, red=False)
    # A different pre-read warning distinguishes the two versions even at the same path.
    flag(runner, record, "unsure_numeric")


def check_review(task, record, *, red):
    runner = task.runner
    reviews = runner.get_record_page_reviews(record.source_path)
    assert reviews == record.page_reviews == runner._prepared_files[0].page_reviews
    review, = reviews
    assert review["dst_image"] == second(record).translated_image_path
    assert ("识别存疑" if red else "说明句") in review["issues"][0]["src_text"]
    fitz = require_fitz()
    with fitz.open(record.translated_pdf_path) as doc:
        assert len(doc) == 3
        for index in (1, 2):
            page = doc[index]
            right = max(page.get_image_info(), key=lambda info: info["bbox"][0])
            x, y, w, h = right["bbox"]
            pix = page.get_pixmap(clip=fitz.Rect((x+w)/2, (y+h)/2, (x+w)/2+3, (y+h)/2+3))
            assert pix.pixel(1, 1) == ((255, 0, 0) if red else (255, 255, 255))


def test_review_image_and_warning_follow_redraw_and_swaps(completed):
    api, task, images, record = completed
    original_review(task, record)
    generate(completed)
    assert entry()["applied"]
    check_review(task, record, red=True)
    with patch.object(choices, "write_json", side_effect=OSError("disk full")), pytest.raises(PdfPageActionError):
        task.runner.restore_previous_page(relative_path=FILE, page_number=2)
    check_review(task, record, red=True)
    for red in (False, True):
        assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
        check_review(task, record, red=red)
    assert len(images.calls) == 3


def test_failed_review_commit_does_not_block_next_page(completed):
    api, task, images, record = completed
    original_review(task, record)
    choose(api)
    api.post(URL + "/numbers/confirm", json=PAGE)
    assert images.started.wait(5)
    with patch.object(choices, "write_json", side_effect=OSError("disk full")) as save:
        images.finish.set()
        wait(task)
        assert save.called
    assert not entry()["applied"]
    check_review(task, record, red=False)
    choose(api, page=1)
    assert api.post(URL + "/numbers/confirm", json={**PAGE, "page": 1}).json()["redrawing"]
    wait(task)
    assert not task.runner.page_rerun_state()["error"]
    assert len(images.calls) == 4
    check_review(task, record, red=False)


def rerun(completed, *, tracked):
    """One new image of page 2, through the number card or the plain button."""
    api, task, images, _ = completed
    if tracked:
        generate(completed)
        return
    images.finish.set()
    assert api.post(URL + "/rerun", json=PAGE).status_code == 200
    wait(task)


def clean(runner, record):
    """Nothing the next image could be told off for."""
    runner._page_text_contexts.pop((str(record.source_path), 2), None)


def no_review(task, record):
    assert not task.runner.get_record_page_reviews(record.source_path) and not record.page_reviews
    with require_fitz().open(record.translated_pdf_path) as doc:
        assert len(doc) == 2


@pytest.mark.parametrize("tracked", [False, True])
def test_the_old_comparison_page_leaves_and_returns_with_its_image(completed, tracked):
    api, task, images, record = completed
    original_review(task, record)
    clean(task.runner, record)
    rerun(completed, tracked=tracked)
    assert len(images.calls) == 3
    no_review(task, record)
    assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    check_review(task, record, red=False)
    with patch.object(task.runner, "_finalize_file_record", side_effect=OSError("disk full")):
        with pytest.raises(ValueError):
            api.post(URL + "/restore-previous", json=PAGE)
    check_review(task, record, red=False)
    assert api.post(URL + "/restore-previous", json=PAGE).status_code == 200
    no_review(task, record)


@pytest.mark.parametrize("tracked", [False, True])
def test_a_failed_rerun_keeps_the_old_comparison_page(completed, tracked):
    _, task, images, record = completed
    original_review(task, record)
    clean(task.runner, record)
    with patch.object(task.runner, "_finalize_file_record", side_effect=OSError("disk full")):
        rerun(completed, tracked=tracked)
    assert len(images.calls) == 3 and task.runner.page_rerun_state()["error"]
    check_review(task, record, red=False)
