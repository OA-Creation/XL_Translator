"""A page whose check did not run, or not for every line, says so. All texts are made up."""
from dataclasses import replace
from unittest.mock import patch

import pytest

from core.formats.pdf import pdf_page_check_notes as notes
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_image_translation import _apply_page_version_state, _page_version_state
from core.formats.pdf.pdf_models import PdfPageRecord
from core.formats.pdf.pdf_page_checks import check_entry
from core.formats.pdf.pdf_page_text_list import _build_check_context
from tests.test_pdf_review_levels import SERIOUS, _generate, _Images, _reply, _Reviews, _shade


def page(**fields):
    return PdfPageRecord(source_image_path="", status="success",
                         **{"page_number": 1, "translated_image_path": "page.png", **fields})


def ctx(**fields):
    return PageTextCheckContext(source_texts=["Couche A 20 cm"], **fields)


def started(check_ctx, *, has_reader=True, checks_off=False, by_model=False):
    record = page()
    notes.start_notes(record, check_ctx, has_reader=has_reader, checks_off=checks_off, by_model=by_model)
    return record


def ocr(text, score, decision="write", reason="", **fields):
    return {"origin": "ocr", "source_text": text, "ocr_score": score, "decision": decision,
            "decision_reason": reason, "translation": "译文", **fields}


def test_a_page_counts_as_checked_only_after_the_drawn_page_was_read():
    record = started(ctx())
    assert notes.check_state(record) == "not_run"
    notes.drawn_checked(record, True)
    assert (notes.check_state(record), notes.note_texts(record)) == ("", [])
    record = started(ctx())
    notes.drawn_checked(record, False)
    assert notes.note_texts(record) == ["译文图没有核对成。请自己对照看一眼。"]


@pytest.mark.parametrize(("check_ctx", "has_reader", "start"), [
    (None, True, "原文里的字没读出来"),
    (PageTextCheckContext(), True, "原文里的字没读出来"),
    (ctx(), False, "没有安装本地文字识别"),
])
def test_why_no_check_was_possible_is_not_replaced(check_ctx, has_reader, start):
    record = started(check_ctx, has_reader=has_reader)
    notes.drawn_checked(record, False)
    assert len(notes.note_texts(record)) == 1
    assert notes.note_texts(record)[0].startswith(start)
    assert notes.check_state(record) == "not_run"


def test_with_checks_off_only_the_local_reading_is_mentioned():
    record = started(ctx(rows_left_out=2, read_locally=True), checks_off=True)
    assert notes.check_state(record) == ""
    assert notes.note_texts(record) == ["看图模型没读成，这页的原文用的是文字识别的结果，可能有错漏。"]


def test_lines_left_out_are_counted_when_they_have_numbers():
    context = _build_check_context([
        ocr("Couche A 20 cm", 0.95),
        ocr("Couche B 15 cm", 0.60),                                  # read badly
        ocr("Couche C 30 cm", 0.95, "review", "rejected"),            # not translated, not reported either
        ocr("Couche D", 0.60),                                        # no number
        ocr("Couche D en m²", 0.60),
        ocr("Couche D en m3", 0.60),
        ocr("i7", 0.30, "review", "ocr_garbage"),                     # a speck
        ocr("l8 4O5", 0.30, "review", "ocr_garbage"),                 # a line read as rubbish
        ocr("Couche E 40 cm", 0.95, "review", "unit_mismatch"),       # reported as a doubt already
        ocr("Couche F 12 cm", 0.95, "review", unsure_numeric=True),   # reported as a doubt already
    ], read_locally=True)
    assert context.source_texts == ["Couche A 20 cm"]
    record = started(context)
    notes.drawn_checked(record, True)
    assert notes.check_state(record) == "partial"
    assert notes.note_texts(record) == [
        "原文有 3 行带数字的字没看清，这 3 行没有核对。",
        "看图模型没读成，这页的原文用的是文字识别的结果，可能有错漏。",
    ]


def test_notes_are_no_doubts_and_reach_the_review_window():
    record = started(ctx())
    entry = check_entry(record)
    assert entry["doubts"] == []
    assert entry["check_state"] == "not_run"
    assert entry["check_notes"] == notes.note_texts(record)


def test_notes_follow_the_version_of_the_page():
    record = started(ctx())
    old = _page_version_state(record)
    notes.drawn_checked(record, True)
    _apply_page_version_state(record, old)
    assert notes.check_state(record) == "not_run"
    del old["check_notes"]   # stored before notes existed
    _apply_page_version_state(record, old)
    assert notes.check_state(record) == ""


def test_a_record_saved_before_notes_existed():
    record = page()
    record.__dict__.pop("check_notes")
    assert check_entry(record)["check_notes"] == []


NOT_REVIEWED = "没能请模型审核这一页。请自己对照看一眼。"


def test_a_page_the_model_looks_at_says_nothing_about_the_local_reader():
    record = started(None, has_reader=False, by_model=True)
    assert (notes.check_state(record), notes.note_texts(record)) == ("not_run", [NOT_REVIEWED])
    notes.model_checked(record)
    assert (notes.check_state(record), notes.note_texts(record)) == ("", [])


@pytest.mark.parametrize("level", ["standard", "strict"])
@pytest.mark.parametrize(("answers", "state", "asked"), [
    ([_reply()], "", 1),
    ([TimeoutError("offline")], "not_run", 1),
    (["???", _reply()], "", 2),             # an answer nobody can read is asked for once more, with the same drawing
    (["???", "???"], "not_run", 2),
])
def test_a_page_says_when_the_model_did_not_look_at_it(tmp_path, level, answers, state, asked):
    if level == "strict":
        answers = ['{"pass": true}' if answer == _reply() else answer for answer in answers]
    images, reviews = _Images(100, 200), _Reviews(*answers)
    record = _generate(tmp_path, images, reviews, level=level)[1]
    assert record.status == "success" and _shade(record) == 100 and len(images.feedback) == 1
    assert len(reviews.levels) == asked and notes.check_state(record) == state
    assert notes.note_texts(record) == ([NOT_REVIEWED] if state else [])
    # not looked at is not the same as wrong: no doubt, no 待复核
    assert check_entry(record)["doubts"] == [] and not record.error and not record.quality_flags


def test_the_best_of_the_reviewed_drawings_was_looked_at(tmp_path):
    record = _generate(tmp_path, _Images(100, 200), _Reviews(_reply(SERIOUS), _reply(SERIOUS, SERIOUS)))[1]
    assert _shade(record) == 100 and notes.check_state(record) == ""


def test_a_shrunk_drawing_that_is_delivered_without_a_review_was_not_checked(tmp_path):
    from core.formats.pdf import pdf_image_translation as pit

    check_quality = pit.check_page_quality

    def quality(*args, **kwargs):
        return replace(check_quality(*args, **kwargs), review_reasons=[pit.PDF_QC_CONTENT_SHRUNK])

    with patch.object(pit, "check_page_quality", quality):
        record = _generate(tmp_path, _Images(100), _Reviews())[1]    # no second drawing arrives
    assert _shade(record) == 100 and notes.check_state(record) == "not_run"


def test_a_page_without_a_drawing_has_no_note(tmp_path):
    record = _generate(tmp_path, _Images(), _Reviews())[1]
    assert record.placeholder
    assert (notes.check_state(record), notes.note_texts(record)) == ("", [])


@pytest.mark.parametrize("level", ["standard", "strict"])
@pytest.mark.parametrize("answer", ['{"summary": "No problems found."}', '{"issues": null, "summary": "ok"}'])
def test_an_answer_without_a_verdict_is_asked_for_again(tmp_path, answer, level):
    images, reviews = _Images(100, 200), _Reviews(answer, '{"pass": true, "issues": []}')
    record = _generate(tmp_path, images, reviews, level=level)[1]
    assert len(reviews.levels) == 2 and len(images.feedback) == 1 and record.review_status == "passed"


@pytest.mark.parametrize(("answer", "status"), [
    ('{"issues": {"problem": "漏了一段"}}', "failed"), ('{"issues": "漏了一段"}', "failed"), ('{"issues": "none"}', "passed"),
    ('{"pass": "Y", "issues": "没有问题"}', "passed"),
])
def test_one_problem_not_written_as_a_list_is_still_a_problem(tmp_path, answer, status):
    record = _generate(tmp_path, _Images(100), _Reviews(answer))[1]
    assert record.review_status == status


def test_a_stop_while_waiting_to_ask_again_keeps_the_drawing(tmp_path):
    from core.api_scheduler import ApiSchedulerAcquireCancelled

    record = _generate(tmp_path, _Images(100), _Reviews("???", ApiSchedulerAcquireCancelled("stopped")))[1]
    assert record.status == "success" and _shade(record) == 100 and notes.note_texts(record) == [NOT_REVIEWED]


def test_the_count_names_every_unreviewed_page_once():
    left = {"check_notes": ({"kind": notes.NOT_REVIEWED},), "review_status": "skipped"}
    blind = {**left, "check_notes": ({"kind": notes.NO_REVIEW_MODEL},)}
    pages = [page(page_number=1, **left), page(page_number=2, **blind), page(page_number=3),
             page(page_number=4, **left, checked=True), page(page_number=5, **left, emergency_ratio_normalized=True),
             page(page_number=6, **left, quality_flags=["number_mismatch"]), page(page_number=7, **{**left, "review_status": "passed"})]
    assert [item.page_number for item in notes.unchecked_pages(pages)] == [1, 2, 5]
    assert notes.model_notes_dropped([*left["check_notes"], {"kind": notes.READ_LOCALLY}]) == ({"kind": notes.READ_LOCALLY},)
