"""审核一直没过时交哪一版：不是整页的（只画了一角、几乎空白）不能赢过整页译好、只错几处的。样例都是编的。"""

from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from core.formats.pdf import pdf_image_translation as _pit
from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_incomplete_page import INCOMPLETE_PAGE_ERROR, RETRY_KEPT_ERROR, write_untranslated_page
from core.formats.pdf.pdf_network_wait import READY
from core.formats.pdf.pdf_page_check_notes import check_state
from core.formats.pdf.pdf_review import PDF_PAGE_REVIEW_PROMPT, PdfReviewModelUnavailableError, parse_pdf_review_result
from core.formats.pdf.pdf_review_levels import PDF_PAGE_REVIEW_STANDARD_PROMPT, WHOLE_PAGE_KEY
from tests.test_pdf_image_translation import _page_review_settings
from tests.test_pdf_resume import _write_source_pdf
from tests.test_pdf_review_levels import _generate, _Images, _png, _Reviews, _shade

WRONG_NUMBERS = ("12 变成 21", "450 变成 540", "3,20 变成 2,30")
PASSED = '{"pass": true, "issues": [], "whole_page": true}'
LEVELS = pytest.mark.parametrize("level", ["standard", "strict"])


def _failed(level: str, *problems: str, whole: object = True) -> str:
    issues = [{"effect": "meaning", "location": "正文", "problem": problem} for problem in problems]
    listed = {"pass": False, "blocking_issues": issues} if level == "strict" else {"issues": issues}
    return json.dumps({**listed, "summary": "总结", **({} if whole is None else {"whole_page": whole})}, ensure_ascii=False)


def _part(level: str = "standard") -> str:
    return _failed(level, "只有一张照片的放大图", whole=False)


def _full(level: str = "standard") -> str:
    return _failed(level, *WRONG_NUMBERS)


@pytest.mark.parametrize("prompt", [PDF_PAGE_REVIEW_PROMPT, PDF_PAGE_REVIEW_STANDARD_PROMPT])
def test_both_levels_ask_whether_the_page_is_whole(prompt: str) -> None:
    assert WHOLE_PAGE_KEY in prompt


@LEVELS
@pytest.mark.parametrize(("answer", "whole"), [
    (False, False), ("false", False), ("No", False), (True, True), (None, True), ("", True), ("unsure", True),
])
def test_only_a_clear_no_makes_it_a_part(level: str, answer: object, whole: bool) -> None:
    result = parse_pdf_review_result(_failed(level, "漏了一段", whole=answer), level=level)
    assert result.whole_page is whole and not result.passed
    assert result.to_manifest()["whole_page"] is whole


@LEVELS
def test_the_answer_never_changes_pass_or_fail(level: str) -> None:
    text = json.dumps({"pass": True, "issues": [], "whole_page": False})
    assert parse_pdf_review_result(text, level=level).passed


@LEVELS
@pytest.mark.parametrize("part_first", [True, False])
def test_a_part_of_the_page_never_beats_a_whole_one(tmp_path: Path, level: str, part_first: bool) -> None:
    replies = [_part(level), _full(level)] if part_first else [_full(level), _part(level)]
    images = _Images(100, 200)
    _runner, page = _generate(tmp_path, images, _Reviews(*replies), level=level)
    assert _shade(page) == (200 if part_first else 100)
    assert page.review_status == "failed" and [item["problem"] for item in page.review_issues] == list(WRONG_NUMBERS)
    assert len(images.feedback) == 2 and page.review_attempts == 2  # 没多画，也没多审


@LEVELS
def test_parts_only_make_the_page_fail(tmp_path: Path, level: str) -> None:
    images = _Images(100, 200)
    _runner, page = _generate(tmp_path, images, _Reviews(_part(level), _part(level)), level=level)
    assert page.status == "placeholder_pending" and page.placeholder and page.incomplete
    assert page.error == INCOMPLETE_PAGE_ERROR and page.review_status == "failed" and len(images.feedback) == 2
    assert [item["problem"] for item in page.review_issues] == ["只有一张照片的放大图"]
    assert len(list((tmp_path / "candidates").rglob("attempt_*.png"))) == 2  # 付过钱的两张还在磁盘上


def test_an_image_file_still_gets_its_best_drawing(tmp_path: Path) -> None:
    _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_part(), _part()), source_type="image")
    assert _shade(page) == 200 and page.review_status == "failed" and not page.incomplete


def test_replies_without_the_answer_are_compared_as_before(tmp_path: Path) -> None:
    replies = _failed("standard", *WRONG_NUMBERS, whole=None), _failed("standard", "漏了一段", whole=None)
    _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(*replies))
    assert _shade(page) == 200


def _marked(shade: int, *reasons: str, also: int | None = None):
    """本地检查给这个灰度（和 ``also``）的图记上 ``reasons``。"""
    check, images = _pit.check_page_quality, [_png(item) for item in (shade, also) if item is not None]

    def quality(data: bytes, **kwargs):
        found = check(data, **kwargs)
        return dataclasses.replace(found, review_reasons=list(reasons), review_message="有疑点") if data in images else found

    return patch.object(_pit, "check_page_quality", quality)


def test_a_blank_page_never_beats_a_page_with_text(tmp_path: Path) -> None:
    with _marked(200, "blank_page"):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_full(), _failed("standard", "没有内容", whole=None)))
    assert _shade(page) == 100


@pytest.mark.parametrize("reply", [TimeoutError("review timeout"), "???"])
def test_a_page_nobody_could_review_beats_a_part(tmp_path: Path, reply) -> None:
    replies = [_part(), reply] + (["???"] if reply == "???" else [])
    _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(*replies))
    assert _shade(page) == 200
    assert check_state(page) == "not_run" and page.review_status == "skipped" and not page.review_issues


def test_a_blank_page_nobody_could_review_does_not_beat_a_part(tmp_path: Path) -> None:
    with _marked(200, "blank_page"):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_part(), TimeoutError("review timeout")))
    assert page.incomplete and page.review_status == "failed"


def test_a_part_is_not_delivered_when_the_review_is_switched_off_meanwhile(tmp_path: Path) -> None:
    def switch_off(self, *_args):
        self._review_switched_off = "看不了图"

    with patch.object(PdfImageTranslationRunner, "_record_page_retrying", switch_off):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_part()))
    assert _shade(page) == 200 and page.review_status == "skipped" and not page.review_issues
    assert check_state(page) == "no_model"


def test_a_part_is_not_delivered_when_the_review_model_becomes_unavailable(tmp_path: Path) -> None:
    kept: list = []
    with patch.object(PdfImageTranslationRunner, "_record_page_recovered", lambda _self, page: kept.append(page)), \
            pytest.raises(PdfReviewModelUnavailableError):
        _generate(tmp_path, _Images(100, 200), _Reviews(_part(), PdfReviewModelUnavailableError("余额不足")))
    assert _shade(kept[0]) == 200 and kept[0].status == "success"


def test_only_a_part_was_drawn_before_the_image_model_failed(tmp_path: Path) -> None:
    error = _pit.ImageModelUnavailableError
    with pytest.raises(error):
        _generate(tmp_path, _Images(100, error=error("余额不足")), _Reviews(_part()))
    _runner, page = _generate(tmp_path, _Images(100), _Reviews(_part()))  # 只是超时
    assert page.incomplete and page.placeholder


def test_a_page_drawn_small_beats_a_part(tmp_path: Path) -> None:
    with _marked(100, _pit.PDF_QC_CONTENT_SHRUNK):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_part()))
    assert _shade(page) == 100 and page.quality_flags == [_pit.PDF_QC_CONTENT_SHRUNK]
    assert page.review_status == "skipped" and not page.review_issues


def test_the_first_small_page_beats_a_small_part(tmp_path: Path) -> None:
    with _marked(100, _pit.PDF_QC_CONTENT_SHRUNK, also=200):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_part()))
    assert _shade(page) == 100 and page.review_status == "skipped" and not page.review_issues


def test_a_small_page_drawn_after_a_part_beats_it(tmp_path: Path) -> None:
    images = _Images(100, 200)  # 第三张画不出来
    with _marked(200, _pit.PDF_QC_CONTENT_SHRUNK):
        _runner, page = _generate(tmp_path, images, _Reviews(_part()), attempts=3)
    assert _shade(page) == 200 and page.quality_flags == [_pit.PDF_QC_CONTENT_SHRUNK] and not page.review_issues


def test_a_small_and_blank_page_does_not_beat_a_part(tmp_path: Path) -> None:
    with _marked(100, _pit.PDF_QC_CONTENT_SHRUNK, "blank_page"):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_part()))
    assert page.incomplete and page.review_status == "failed"


def test_a_page_drawn_small_is_dropped_for_a_whole_one(tmp_path: Path) -> None:
    with _marked(100, _pit.PDF_QC_CONTENT_SHRUNK):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_full()))
    assert _shade(page) == 200 and page.review_status == "failed" and not page.quality_flags


def _task(tmp_path: Path, images: _Images, reviews: _Reviews, pages: int = 1, **options) -> PdfImageTranslationRunner:
    source = tmp_path / "source.pdf"
    if not source.exists():
        _write_source_pdf(source, pages)
    settings = _page_review_settings(tmp_path)
    settings.pdf.review_level = "standard"
    role = settings.pdf_review_model_role
    role.source_role, role.cloud_provider, role.cloud_model, role.cloud_base_url = (
        "independent", "custom_openai", "review-model", "https://review.example/v1")
    return PdfImageTranslationRunner(
        [PdfFileItem(path=source, name="source", size_kb=1.0, page_count=pages)], settings, source_root=tmp_path,
        image_client=images, review_client=reviews, task_logger_enabled=False, **options)


def _only_page(runner: PdfImageTranslationRunner):
    return runner._prepared_files[0].record.pages[0]


def _rerun(runner: PdfImageTranslationRunner) -> str:
    runner.rerun_page(relative_path="source.pdf", page_number=1)
    deadline = time.monotonic() + 20
    while runner.page_rerun_state()["active"] and time.monotonic() < deadline:
        time.sleep(0.02)
    return runner.page_rerun_state()["error"]


def test_a_failed_page_shows_the_original_and_is_drawn_again_when_the_task_continues(tmp_path: Path) -> None:
    _write_source_pdf(tmp_path / "source.pdf", 2)
    with patch("core.model_roles.get_key", return_value="secret"):
        first = _task(tmp_path, _Images(50, 60, 90), _Reviews(_part(), _part(), PASSED), pages=2)
        first._run()
        failed, good = first._prepared_files[0].record.pages
        assert failed.status == "placeholder" and failed.incomplete and good.status == "success"
        with Image.open(failed.translated_image_path) as image:
            assert image.getpixel((4, 4)) == (178, 34, 34) and image.getpixel((image.width // 2, image.height // 2)) == (255,) * 3
        entry = first.pdf_page_snapshot()["files"][0]["pages"][0]
        assert entry["incomplete"] and entry["placeholder"] and entry["error"] == INCOMPLETE_PAGE_ERROR
        # 接着翻：只重画失败的那一页，两版里交整页的
        images = _Images(110, 210)
        again = _task(tmp_path, images, _Reviews(_full(), _part()), pages=2, resume_output_dir=Path(first._finished_output_dir))
        again._run()
    page = next(item for item in again._prepared_files[0].record.pages if item.page_number == 1)
    assert len(images.feedback) == 2 and _shade(page) == 110 and not page.incomplete


def test_drawing_again_replaces_a_page_only_with_a_whole_one(tmp_path: Path) -> None:
    images = _Images(100, 50, 60, 120, 70)
    reviews = _Reviews(PASSED, _part(), _part(), _full(), _part())
    with patch("core.model_roles.get_key", return_value="secret"):
        runner = _task(tmp_path, images, reviews)
        runner._run()
        assert _shade(_only_page(runner)) == 100
        assert _rerun(runner) == RETRY_KEPT_ERROR
        page = _only_page(runner)
        assert _shade(page) == 100 and page.review_status == "passed" and not page.incomplete
        assert _rerun(runner) == ""
    page = _only_page(runner)
    assert _shade(page) == 120 and page.review_status == "failed" and Path(page.previous_image_path).is_file()


def test_a_retry_while_running_keeps_the_old_page_too(tmp_path: Path) -> None:
    _write_source_pdf(tmp_path / "source.pdf", 2)
    images = _Images(100, 90, 50, 60)
    draw = images.generate_page

    def generate_page(**kwargs):
        if len(images.feedback) == 1:
            runner.request_page_regenerate(relative_path="source.pdf", page_number=1)
        return draw(**kwargs)

    images.generate_page = generate_page  # type: ignore[method-assign]
    with patch("core.model_roles.get_key", return_value="secret"), patch.object(_pit, "PDF_PAGE_RENDER_AHEAD_COUNT", 0):
        runner = _task(tmp_path, images, _Reviews(PASSED, PASSED, _part(), _part()), pages=2)
        runner._run()
    pages = runner._prepared_files[0].record.pages
    assert len(images.feedback) == 4 and [_shade(page) for page in pages] == [100, 90]
    assert not any(page.incomplete or page.placeholder for page in pages) and runner._completed_page_count == 2


def test_a_file_with_only_a_failed_page_still_gives_a_pdf_to_draw_again(tmp_path: Path) -> None:
    with patch("core.model_roles.get_key", return_value="secret"):
        runner = _task(tmp_path, _Images(50, 60, 100), _Reviews(_part(), _part(), PASSED))
        runner._run()
        record = runner._prepared_files[0].record
        assert record.status == "needs_review" and Path(record.translated_pdf_path).is_file()
        assert _only_page(runner).incomplete
        assert _rerun(runner) == ""
    assert _shade(_only_page(runner)) == 100 and not _only_page(runner).incomplete


def test_a_part_is_drawn_again_after_a_network_pause(tmp_path: Path) -> None:
    ready = iter([READY, "paused"])
    with patch.object(PdfImageTranslationRunner, "_wait_for_network", lambda *_args: next(ready)):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_part()))
    assert page.status == _pit.PDF_PAGE_STATUS_STOPPED_UNSTARTED and not page.incomplete


def test_the_note_does_not_cover_the_original(tmp_path: Path) -> None:
    source = tmp_path / "wide.png"
    Image.new("RGB", (300, 2000), (0, 120, 0)).save(source)
    size = write_untranslated_page(source, tmp_path / "out" / "page.png", page_number=43, load_font=_pit._load_placeholder_font)
    with Image.open(tmp_path / "out" / "page.png") as image:
        assert image.size == size == (300, 2000)
        assert image.getpixel((150, 62)) == (0, 120, 0) and image.getpixel((150, 1999)) == (0, 120, 0)
