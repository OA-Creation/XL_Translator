"""A page whose check did not run, or not for every line, says so. All texts are made up."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.formats.pdf import pdf_page_check_notes as notes
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner, _apply_page_version_state, _page_version_state
from core.formats.pdf.pdf_models import PdfPageRecord
from core.formats.pdf.pdf_page_checks import check_entry
from core.formats.pdf.pdf_page_text_list import _build_check_context
from tests.test_pdf_review_levels import SERIOUS, _generate, _Images, _reply, _Reviews, _shade


def page(**fields):
    return PdfPageRecord(page_number=1, source_image_path="", status="success",
                         **{"translated_image_path": "page.png", **fields})


def ctx(**fields):
    return PageTextCheckContext(source_texts=["Couche A 20 cm"], **fields)


def started(check_ctx, *, has_reader=True, checks_off=False):
    record = page()
    notes.start_notes(record, check_ctx, has_reader=has_reader, checks_off=checks_off)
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
    assert notes.note_texts(record) == ["译文图里的字没读出来，这页没有核对。请自己对照看一眼。"]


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
    assert notes.note_texts(record) == ["看图模型没读成，这页的原文是电脑本地识别的，可能漏字。"]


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
        "看图模型没读成，这页的原文是电脑本地识别的，可能漏字。",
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


CLEAN = ([{"source_text": "合计 12", "display_box": [10, 10, 200, 40]}], (1200, 1600))
MATCHING = PageTextCheckContext(source_texts=["Total 12"], approved_targets=["合计 12"])
NOT_READ = "译文图里的字没读出来，这页没有核对。请自己对照看一眼。"


def drawn(tmp_path, images, answers, reads, contexts=None, **fields):
    """Draw one page. ``reads`` is what the local reader gives for each drawing, ``contexts`` for each reading of the source."""
    contexts = contexts or [MATCHING]

    def read_source(self, *_args):
        self._page_text_hooks = SimpleNamespace(ocr_reader=lambda *_args, **_kwargs: [], translate=None)
        return []

    with patch.object(PdfImageTranslationRunner, "_page_text_after_outage", read_source), \
            patch.object(PdfImageTranslationRunner, "_page_text_check_context",
                         side_effect=lambda *_args: contexts.pop(0) if len(contexts) > 1 else contexts[0]), \
            patch.object(PdfImageTranslationRunner, "_read_redrawn_image_ocr", side_effect=list(reads)):
        return _generate(tmp_path, images, _Reviews(*answers), **fields)[1]


@pytest.mark.parametrize(("read", "state"), [(CLEAN, ""), (None, "not_run"), (([], (1200, 1600)), "not_run")])
def test_a_drawn_page_that_could_not_be_read_says_so(tmp_path, read, state):
    record = drawn(tmp_path, _Images(100), [], [read], level="brief")
    assert record.status == "success" and notes.check_state(record) == state
    assert notes.note_texts(record) == ([NOT_READ] if state else [])


@pytest.mark.parametrize(("reads", "state"), [((None, CLEAN), "not_run"), ((CLEAN, None), "")])
def test_the_note_belongs_to_the_drawing_that_is_delivered(tmp_path, reads, state):
    # the second drawing has more problems, so the first one is delivered
    record = drawn(tmp_path, _Images(100, 200), [_reply(SERIOUS), _reply(SERIOUS, SERIOUS)], reads)
    assert _shade(record) == 100 and notes.check_state(record) == state


def test_a_shrunk_drawing_that_is_delivered_after_all_was_not_checked(tmp_path):
    from core.formats.pdf import pdf_image_translation as pit

    qualities, check_quality = iter([False, True]), pit.check_page_quality

    def quality(*args, **kwargs):
        result = check_quality(*args, **kwargs)
        return replace(result, review_reasons=[pit.PDF_QC_CONTENT_SHRUNK]) if next(qualities) else result

    wrong = ([{"source_text": "合计 99", "display_box": [10, 10, 200, 40]}], (1200, 1600))
    with patch.object(pit, "check_page_quality", quality):
        record = drawn(tmp_path, _Images(100, 200), [], [wrong], level="brief")
    assert _shade(record) == 200 and notes.check_state(record) == "not_run"


def test_a_page_without_a_drawing_has_no_note(tmp_path):
    record = drawn(tmp_path, _Images(), [], [])
    assert record.placeholder
    assert (notes.check_state(record), notes.note_texts(record)) == ("", [])


def test_a_source_read_after_an_outage_counts(tmp_path):

    images, draw = _Images(100), _Images.generate_page

    def generate_page(**kwargs):
        if not images.feedback:
            images.feedback.append(None)
            raise TimeoutError("offline")
        return draw(images, **kwargs)

    images.generate_page = generate_page
    with patch.object(PdfImageTranslationRunner, "_note_network_fault", side_effect=[True]):
        record = drawn(tmp_path, images, [], [CLEAN], [None, MATCHING], level="brief")
    assert record.status == "success" and (notes.check_state(record), notes.note_texts(record)) == ("", [])
