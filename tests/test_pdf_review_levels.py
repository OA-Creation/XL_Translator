"""「审核档位」三档，和审核一直没过时交问题最少的一版。样例都是编的。"""

from __future__ import annotations

import dataclasses
import io
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

import settings as settings_module
from core.document_config import apply_document_config_import
from core.image_generation import ImageModelUnavailableError
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf import pdf_image_translation as _pit
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner, _resume_page_is_reusable
from core.formats.pdf.pdf_models import PdfFileItem, PdfPageRecord
from core.api_scheduler import ApiSchedulerAcquireCancelled
from core.formats.pdf.pdf_page_check_notes import check_state
from core.network_wait import NetworkWaitLeft
from core.formats.pdf.pdf_page_checks import page_doubts
from core.formats.pdf.pdf_review import (
    PDF_PAGE_REVIEW_PROMPT,
    PdfReviewModelUnavailableError,
    OpenAICompatiblePdfReviewClient,
    parse_pdf_review_result,
)
from core.formats.pdf.pdf_review_levels import (
    LEVEL_STANDARD,
    PDF_PAGE_REVIEW_STANDARD_PROMPT,
    PDF_QC_REVIEW_LABEL_UNCLEAR,
    label_notice,
    with_label_notice,
    with_model_items,
)
from settings import AppSettings, PdfSettings, fill_pdf_review_level


def _reply(*issues: tuple[str, str], summary: str = "总结") -> str:
    return json.dumps({
        "issues": [{"effect": effect, "location": "页眉", "problem": problem} for effect, problem in issues],
        "summary": summary,
    }, ensure_ascii=False)


def _standard(text: str):
    return parse_pdf_review_result(text, level=LEVEL_STANDARD)


def test_standard_level_lets_the_program_decide_by_effect() -> None:
    result = _standard(_reply(("cosmetic", "字略歪"), ("label", "地名认不出")))
    assert result.passed
    assert [issue.problem for issue in result.flagged_issues] == ["地名认不出"]
    assert result.minor_suggestions == ["页眉：字略歪"]

    result = _standard(_reply(("meaning", "6 cm 变成 8 cm"), ("cosmetic", "字略歪")))
    assert not result.passed
    assert [issue.problem for issue in result.blocking_issues] == ["6 cm 变成 8 cm"]


@pytest.mark.parametrize("item", ["漏了一段", {"problem": "漏了一段"}, {"effect": "whatever", "problem": "漏了一段"}, ["漏了一段"]])
def test_standard_level_treats_unlabelled_problems_as_serious(item) -> None:
    assert not _standard(json.dumps({"issues": [item]}, ensure_ascii=False)).passed


def test_standard_level_passes_only_on_a_readable_answer() -> None:
    assert _standard(json.dumps({"issues": [], "summary": "ok"})).passed
    assert not _standard("看起来还行").passed
    assert not _standard(json.dumps({"summary": "ok"})).passed
    for verdict in (False, "N", "no", "false", None):
        assert not _standard(json.dumps({"pass": verdict, "issues": [], "summary": "漏了一段"})).passed
    assert _standard(json.dumps({"pass": True, "issues": [], "blocking_issues": "none"})).passed
    assert not _standard(json.dumps({"issues": [], "blocking_issues": ["漏了一段"]})).passed
    for blocking in ("漏了一段", {"problem": "漏了一段"}):
        result = _standard(json.dumps({"pass": True, "issues": [], "blocking_issues": blocking}))
        assert not result.passed and result.blocking_issues[0].problem == "漏了一段"


def test_strict_level_ignores_effect_labels() -> None:
    payload = {"pass": False, "issues": [{"effect": "cosmetic", "problem": "字略歪"}]}
    result = parse_pdf_review_result(json.dumps(payload, ensure_ascii=False))
    assert not result.passed and result.blocking_issues and not result.flagged_issues


@pytest.mark.parametrize(("level", "prompt"), [("standard", PDF_PAGE_REVIEW_STANDARD_PROMPT), ("strict", PDF_PAGE_REVIEW_PROMPT)])
def test_each_level_sends_its_own_prompt(level: str, prompt: str) -> None:
    client = OpenAICompatiblePdfReviewClient()
    config = type("Config", (), {"model": "m", "base_url": "https://example.test/v1"})()
    with patch.object(client, "read_images", return_value=_reply()) as send:
        client.review_page(source_image_path=Path("a"), translated_image_path=Path("b"),
                           target_language="中文", model_config=config, level=level)
    assert send.call_args.kwargs["instructions"] == prompt


@pytest.mark.parametrize(("ui_language", "name"), [
    ("zh", "Simplified Chinese"), ("zh-Hant", "Traditional Chinese"), ("en", "English"), ("fr", "French"), ("??", "Simplified Chinese"),
])
def test_comments_are_asked_for_in_the_interface_language(ui_language: str, name: str) -> None:
    client = OpenAICompatiblePdfReviewClient()
    config = type("Config", (), {"model": "m", "base_url": "https://example.test/v1"})()
    with patch.object(client, "read_images", return_value=_reply()) as send:
        client.review_page(source_image_path=Path("a"), translated_image_path=Path("b"), target_language="French",
                           model_config=config, user_note="Corrected: 12.", ui_language=ui_language)
    text = send.call_args.kwargs["user_text"]
    assert f"summary in {name}," in text and "Target language: French." in text and text.endswith(" Corrected: 12.")


def test_the_page_review_follows_the_interface_language(tmp_path: Path, monkeypatch) -> None:
    asked: list[str] = []
    reviews = _Reviews(_reply())
    review_page = reviews.review_page
    monkeypatch.setattr(reviews, "review_page", lambda **kwargs: (asked.append(kwargs["ui_language"]), review_page(**kwargs))[1])
    settings = AppSettings()
    settings.appearance.ui_language = "fr"
    monkeypatch.setitem(_generate.__globals__, "AppSettings", lambda: settings)
    _generate(tmp_path, _Images(100), reviews)
    assert asked == ["fr"]


def test_old_settings_never_start_paying_for_a_review() -> None:
    assert PdfSettings().review_level == "standard" and PdfSettings().review_enabled
    assert PdfSettings.model_validate({"review_enabled": True}).review_level == "standard"
    assert PdfSettings.model_validate({"review_enabled": False}).review_level == "off"
    for value in ("", None, "future"):
        assert PdfSettings.model_validate({"review_level": value}).review_level == "off"
        assert PdfSettings.model_validate({"review_level": value, "review_enabled": True}).review_level == "standard"
    for enabled in (False, True):   # 「简略」只在没发布的版本里有过
        assert PdfSettings.model_validate({"review_level": "brief", "review_enabled": enabled}).review_level == "off"


@pytest.mark.parametrize(("stored", "level"), [
    (None, "standard"), ({}, "off"), ({"pdf": {"target_lang": "fr"}}, "off"), ({"pdf": None}, "off"),
    ({"pdf": {"review_enabled": False}}, "off"), ({"pdf": {"review_enabled": True}}, "standard"),
    ({"pdf": {"review_level": "brief", "review_enabled": False}}, "off"),
    ({"pdf": {"review_level": "strict", "review_enabled": True}}, "strict"),
])
@pytest.mark.parametrize("version", [30, settings_module.SETTINGS_SCHEMA_VERSION])
def test_only_a_fresh_install_starts_with_a_review(tmp_path: Path, monkeypatch, stored, level: str, version: int) -> None:
    path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_module, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(settings_module, "SETTINGS_PATH", path)
    if stored is not None:
        path.write_text(json.dumps({"settings_version": version, "ui_language": "fr", **stored}), encoding="utf-8")
    loaded = settings_module.load_settings()
    assert loaded.pdf.review_level == level
    loaded.pdf.target_lang = "en"
    settings_module.save_settings(loaded)
    saved = json.loads(path.read_text(encoding="utf-8"))["pdf"]
    # 旧版软件只认 review_enabled：读回去是同一个开关
    assert (saved["review_level"], saved["review_enabled"]) == (level, level != "off")
    assert settings_module.load_settings().pdf.review_level == level


@pytest.mark.parametrize("text", [
    json.dumps({"settings_version": settings_module.SETTINGS_SCHEMA_VERSION + 1, "pdf": {"review_enabled": False}}),
    json.dumps({"settings_version": settings_module.SETTINGS_SCHEMA_VERSION, "pdf": {"page_retry_attempts": "?"}}), "{",
], ids=["newer version", "damaged value", "damaged file"])
@pytest.mark.parametrize("save", [False, True])
def test_a_settings_file_that_is_replaced_does_not_turn_the_review_on(tmp_path: Path, monkeypatch, text: str, save: bool) -> None:
    path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_module, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(settings_module, "SETTINGS_PATH", path)
    monkeypatch.setattr(settings_module, "BACKUPS_DIR", tmp_path / "backups")
    path.write_text(text, encoding="utf-8")
    loaded = settings_module.load_settings()
    assert loaded.pdf.review_level == "off"
    if save:
        settings_module.save_settings(loaded)
    else:
        settings_module.recover_settings_file_if_needed()
    assert json.loads(path.read_text(encoding="utf-8"))["pdf"]["review_level"] == "off"


@pytest.mark.parametrize("level", ["off", "standard", "strict"])
def test_an_imported_file_without_a_level_leaves_this_machine_as_it_is(level: str) -> None:
    settings = AppSettings()
    settings.pdf.review_level = level  # type: ignore[assignment]
    for imported in ({"target_lang": "fr"}, {"pdf": {"target_lang": "fr"}}):
        assert apply_document_config_import(settings, imported).pdf.review_level == level


@pytest.mark.parametrize(("level", "enabled"), [("off", False), ("standard", True), ("strict", True)])
def test_level_decides_whether_the_model_reviews(level: str, enabled: bool) -> None:
    stale = PdfSettings.model_validate({"review_level": level, "review_enabled": not enabled})
    assert (stale.review_level, stale.review_enabled) == (level, enabled)
    changed = PdfSettings()
    changed.review_level = level  # type: ignore[assignment]
    assert changed.review_enabled is enabled
    changed.review_enabled = enabled
    assert changed.review_level == level  # 没有矛盾就不换档
    changed.review_enabled = not enabled
    assert changed.review_level == ("off" if enabled else "standard")
    assert PdfSettings.model_validate(changed.model_dump()) == changed


@pytest.mark.parametrize(("now", "asked", "expected"), [
    ("off", True, "standard"), ("strict", True, "strict"), ("strict", False, "off"), ("off", False, "off"),
])
def test_old_files_that_only_say_on_or_off_still_work(now: str, asked: bool, expected: str) -> None:
    settings = AppSettings()
    settings.pdf.review_level = now  # type: ignore[assignment]
    merged = apply_document_config_import(settings, {"pdf": {"review_enabled": asked}})
    assert merged.pdf.review_level == expected
    assert fill_pdf_review_level({}, {"pdf": {"review_level": "off", "review_enabled": True}})["pdf"]["review_level"] == "off"


def _png(shade: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (1200, 1600), (shade, shade, shade)).save(buffer, format="PNG")
    return buffer.getvalue()


class _Images:
    """依次给出不同灰度的图；给完就报错。"""

    def __init__(self, *shades: int, error: Exception | None = None) -> None:
        self.shades, self.feedback = list(shades), []
        self.error = error or TimeoutError("image timeout")

    def generate_page(self, **kwargs):
        self.feedback.append(kwargs.get("review_feedback"))
        if not self.shades:
            raise self.error
        return _png(self.shades.pop(0))


class _Reviews:
    def __init__(self, *replies: str | Exception) -> None:
        self.replies, self.levels = list(replies), []

    def review_page(self, **kwargs):
        self.levels.append(kwargs["level"])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return parse_pdf_review_result(reply, level=kwargs["level"])


def _generate(tmp_path: Path, images: _Images, reviews: _Reviews, *, level: str = "standard", source_type: str = "pdf", attempts: int = 2):
    settings = AppSettings()
    settings.pdf.review_level = level
    source = tmp_path / "source.png"
    source.write_bytes(_png(255))
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=tmp_path / "source.pdf", name="source", size_kb=1.0, page_count=1)],
        settings, source_root=tmp_path, image_client=images, review_client=reviews, task_logger_enabled=False,
    )
    from core.api_scheduler import WeightedApiScheduler

    config = type("Config", (), {"model": "image-model", "provider": "custom_openai", "base_url": ""})()
    page = runner._generate_page_attempts(
        PdfPageRecord(page_number=1, source_image_path=str(source), source_width_px=1200, source_height_px=1600,
                      review_status="skipped"),
        1, tmp_path / "pages", tmp_path / "candidates", attempts,
        WeightedApiScheduler(1), WeightedApiScheduler(1), config, config,
        source_type=source_type, page_source=str(tmp_path / "source.pdf"),
    )
    return runner, page


def _check_context() -> PageTextCheckContext:
    return PageTextCheckContext(source_texts=["Total 12"], approved_targets=["合计 12"], pre_read_issues=[])


@pytest.mark.parametrize("level", ["off", "standard", "strict"])
def test_the_local_reader_marks_and_redraws_nothing(tmp_path: Path, level: str) -> None:
    images, reviews = _Images(100, 110), _Reviews('{"pass": true, "issues": []}')
    context = _check_context()
    if level != "off":
        context.pre_read_issues.append("有 1 处识别存疑的数字")
    wrong = ([{"source_text": "合计 99", "display_box": [10, 10, 200, 40]}], (1200, 1600))
    with patch.object(PdfImageTranslationRunner, "_page_text_check_context", return_value=context), \
            patch.object(PdfImageTranslationRunner, "_read_redrawn_image_ocr", return_value=wrong) as read:
        runner, page = _generate(tmp_path, images, reviews, level=level)
    assert len(images.feedback) == 1 and page.status == "success" and _shade(page) == 100
    assert not page.quality_flags and not page.quality_message and not page.ocr_patch_review_items
    assert not read.called and not runner.__dict__.get("_image_page_reviews")
    assert reviews.levels == ([] if level == "off" else [level])


def test_the_box_stands_where_the_model_says(tmp_path: Path) -> None:
    def read(self, image: bytes, *, lang: str = ""):
        text = "Total 12" if lang == "auto" else "合计 21"
        return [{"source_text": text, "display_box": [10, 10, 200, 40]}], (1200, 1600)

    found = {"effect": "meaning", "location": "合计", "problem": "12 变成 21", "source_text": "Total 12", "translated_text": "合计 21"}
    lost = {"effect": "meaning", "location": "页脚", "problem": "漏了一段", "source_text": "Fin de page", "translated_text": ""}
    with patch.object(PdfImageTranslationRunner, "_read_redrawn_image_ocr", read):
        runner, page = _generate(tmp_path, _Images(100), _Reviews(json.dumps({"issues": [found, lost]})))
    first, second = page_doubts(page)
    assert (first["source_box"], first["box"]) == ([10.0, 10.0, 200.0, 40.0], [10.0, 10.0, 200.0, 40.0])
    assert (first["source"], first["printed"]) == ("Total 12", "合计 21")
    # 找不到位置：标记和模型的说明照样在，只是没有框
    assert (second["source_box"], second["box"], second["note"]) == (None, None, "页脚；漏了一段")
    items = runner._image_page_reviews[(str(tmp_path / "source.pdf"), 1)]["issues"]
    assert [(item["src_bbox"], item["src_uncertain"]) for item in items] == [([10.0, 10.0, 200.0, 40.0], False), (None, True)]


@pytest.mark.parametrize("source_type", ["pdf", "image"])
def test_off_still_marks_doubts_found_while_reading_the_source(tmp_path: Path, source_type: str) -> None:
    images = _Images(100, 110)
    context = _check_context()
    context.pre_read_issues.append("有 1 处水印遮挡或识别存疑的数字")
    with patch.object(PdfImageTranslationRunner, "_page_text_check_context", return_value=context):
        _runner, page = _generate(tmp_path, images, _Reviews(), level="off", source_type=source_type)
    assert len(images.feedback) == 1 and page.status == "success"
    assert page.quality_flags and "识别存疑" in page.quality_message
    assert not _resume_page_is_reusable(asdict(page))


def test_off_still_redraws_a_page_with_the_wrong_shape(tmp_path: Path) -> None:
    images = _Images(100, 110)
    draw = images.generate_page

    def generate_page(**kwargs):
        image = draw(**kwargs)
        if len(images.feedback) > 1:
            return image
        buffer = io.BytesIO()
        Image.new("RGB", (1600, 1200), "white").save(buffer, format="PNG")
        return buffer.getvalue()

    images.generate_page = generate_page  # type: ignore[method-assign]
    _runner, page = _generate(tmp_path, images, _Reviews(), level="off")
    assert page.status == "success" and _shade(page) == 110


def _shade(page: PdfPageRecord) -> int:
    with Image.open(page.translated_image_path) as image:
        return image.convert("L").getpixel((600, 800))


SERIOUS = ("meaning", "漏了一段")


@pytest.mark.parametrize("source_type", ["pdf", "image"])
@pytest.mark.parametrize(("first", "second", "expected"), [
    ([SERIOUS], [SERIOUS, SERIOUS], 100),  # 第二版更差：交第一版
    ([SERIOUS, SERIOUS], [SERIOUS], 200),
    ([SERIOUS], [SERIOUS], 200),  # 一样多：交照意见改过的后一版
])
def test_best_reviewed_page_is_delivered(tmp_path: Path, first, second, expected, source_type) -> None:
    runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_reply(*first), _reply(*second)), source_type=source_type)
    assert page.status == "success" and not page.placeholder
    assert page.review_status == "failed" and page.review_attempts == 2
    assert _shade(page) == expected
    assert len(page.review_issues) == min(len(first), len(second))
    review = runner._image_page_reviews[(str(tmp_path / "source.pdf"), 1)]
    assert review["issues"][0]["dst_text"] == "漏了一段"


def test_unreadable_review_never_beats_a_readable_one(tmp_path: Path) -> None:
    _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_reply(SERIOUS, SERIOUS), "???", "???"))
    assert _shade(page) == 100


def test_page_is_kept_when_the_redraw_itself_fails(tmp_path: Path) -> None:
    _runner, page = _generate(tmp_path, _Images(100), _Reviews(_reply(SERIOUS)))
    assert page.status == "success" and _shade(page) == 100
    assert page.review_status == "failed"


def _generate_until_fatal(tmp_path: Path, images: _Images, reviews: _Reviews, error: type[Exception], *,
                          accepts: str = "_accept_quality_fallback") -> PdfPageRecord:
    """任务照样因为模型不可用停下，但这一页已经画好的译图留着。"""
    kept: list[PdfPageRecord] = []
    original = getattr(PdfImageTranslationRunner, accepts)

    def accept(self, page_record, *args, **kwargs):
        kept.append(original(self, page_record, *args, **kwargs))
        return kept[-1]

    with patch.object(PdfImageTranslationRunner, accepts, accept), pytest.raises(error):
        _generate(tmp_path, images, reviews)
    return kept[0]


def test_page_is_kept_when_the_image_model_becomes_unavailable(tmp_path: Path) -> None:
    images = _Images(100, error=ImageModelUnavailableError("余额不足"))
    page = _generate_until_fatal(tmp_path, images, _Reviews(_reply(SERIOUS)), ImageModelUnavailableError)
    assert page.status == "success" and _shade(page) == 100 and page.review_status == "failed"


def test_page_is_kept_when_the_review_model_becomes_unavailable(tmp_path: Path) -> None:
    reviews = _Reviews(_reply(SERIOUS), PdfReviewModelUnavailableError("余额不足"))
    page = _generate_until_fatal(tmp_path, _Images(100, 200), reviews, PdfReviewModelUnavailableError)
    assert page.status == "success" and _shade(page) == 100


@pytest.mark.parametrize("level", ["standard", "strict"])
def test_a_drawing_paid_for_is_kept_when_its_first_review_ends_the_task(tmp_path: Path, level: str) -> None:
    kept: list[PdfPageRecord] = []
    with patch.object(PdfImageTranslationRunner, "_record_page_recovered", lambda _self, page: kept.append(page)), \
            pytest.raises(PdfReviewModelUnavailableError):
        _generate(tmp_path, _Images(100), _Reviews(PdfReviewModelUnavailableError("余额不足")), level=level)
    assert kept[0].status == "success" and _shade(kept[0]) == 100
    assert check_state(kept[0]) == "not_run" and not page_doubts(kept[0])


@pytest.mark.parametrize("second", ["fatal", "damaged", "rejected"])
def test_a_usable_small_drawing_is_kept_when_the_next_one_goes_wrong(tmp_path: Path, second: str) -> None:
    small, good = _png(100), _pit.check_page_quality
    images = _Images(100, error=ImageModelUnavailableError("余额不足"))
    if second == "damaged":
        images = SimpleNamespace(calls=[])
        images.generate_page = lambda **kwargs: (images.calls.append(kwargs), small if len(images.calls) == 1 else b"no image")[1]

    def quality(image, **kwargs):
        found = good(image, **kwargs)
        return dataclasses.replace(found, review_reasons=[_pit.PDF_QC_CONTENT_SHRUNK]) if image == small else found

    kept: list[PdfPageRecord] = []
    accept = PdfImageTranslationRunner._accept_shrunk_fallback
    with patch.object(_pit, "check_page_quality", quality), \
            patch.object(PdfImageTranslationRunner, "_accept_shrunk_fallback",
                         lambda self, *args, **kwargs: (kept.append(accept(self, *args, **kwargs)), kept[-1])[1]):
        if second == "fatal":
            with pytest.raises(ImageModelUnavailableError):
                _generate(tmp_path, images, _Reviews())
        elif second == "damaged":
            _generate(tmp_path, images, _Reviews())
        else:
            with patch.object(PdfImageTranslationRunner, "_record_page_retrying",
                              lambda self, *_args: setattr(self, "_image_model_rejected", "生成不了图")):
                _generate(tmp_path, images, _Reviews())
    assert kept[0].status == "success" and _shade(kept[0]) == 100


def test_a_drawing_of_the_wrong_shape_is_kept_when_the_next_one_ends_the_task(tmp_path: Path) -> None:
    images = _Images(100, error=ImageModelUnavailableError("余额不足"))
    draw = images.generate_page

    def generate_page(**kwargs):
        buffer = io.BytesIO()
        Image.open(io.BytesIO(draw(**kwargs))).resize((1600, 1200)).save(buffer, format="PNG")
        return buffer.getvalue()

    images.generate_page = generate_page
    page = _generate_until_fatal(tmp_path, images, _Reviews(), ImageModelUnavailableError,
                                 accepts="_finalize_emergency_ratio_fallback")
    assert page.status == "emergency_normalized" and page.emergency_ratio_normalized


@pytest.mark.parametrize("left", [ApiSchedulerAcquireCancelled("stopped"), NetworkWaitLeft("stopped")])
def test_a_drawing_waiting_for_its_review_is_kept_when_the_task_stops(tmp_path: Path, left: Exception) -> None:
    """The user stops, or another page finds out that the review model has no credit left."""
    def stop(self, *_args, **_kwargs):
        self._stop_event.set()
        raise left

    with patch.object(PdfImageTranslationRunner, "_ask_page_review", stop):
        _runner, page = _generate(tmp_path, _Images(100), _Reviews())
    assert page.status == "success" and _shade(page) == 100
    assert check_state(page) == "not_run" and not page_doubts(page)


def test_a_reviewed_drawing_is_delivered_when_the_review_is_switched_off_meanwhile(tmp_path: Path) -> None:
    def switch_off(self, *_args):
        self._review_switched_off = "看不了图"

    with patch.object(PdfImageTranslationRunner, "_record_page_retrying", switch_off):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_reply(SERIOUS)))
    assert _shade(page) == 100 and page.review_status == "failed" and check_state(page) == ""


def test_page_is_kept_when_the_image_model_is_rejected_meanwhile(tmp_path: Path) -> None:
    def reject(self, *_args):
        self._image_model_rejected = "图像翻译模型不可用"

    with patch.object(PdfImageTranslationRunner, "_record_page_retrying", reject):
        _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_reply(SERIOUS)))
    assert page.status == "success" and _shade(page) == 100


def test_reviewed_page_is_preferred_when_the_next_review_request_fails(tmp_path: Path) -> None:
    _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_reply(SERIOUS), TimeoutError("review timeout")))
    assert _shade(page) == 100 and page.review_issues[0]["problem"] == "漏了一段"


def test_nothing_drawn_still_gives_a_placeholder(tmp_path: Path) -> None:
    _runner, page = _generate(tmp_path, _Images(), _Reviews())
    assert page.placeholder


def test_unclear_label_is_marked_without_a_redraw(tmp_path: Path) -> None:
    images = _Images(100, 200)
    _runner, page = _generate(tmp_path, images, _Reviews(_reply(("label", "地名认不出"))))
    assert len(images.feedback) == 1 and page.review_status == "passed"
    assert page.quality_flags == [PDF_QC_REVIEW_LABEL_UNCLEAR]
    assert "地名认不出" in page.quality_message
    # 只列一条：有位置的那条，不再加一条说整页的
    assert [doubt["note"] for doubt in page_doubts(page)] == ["页眉；地名认不出"]


def test_later_number_check_keeps_the_review_findings() -> None:
    notice = label_notice("页眉：地名认不出（两处）；封面：标题缺字")
    merged = with_label_notice(f"旧的数字提示；{notice}", "请核对数字 12")
    assert merged == f"请核对数字 12；{notice}"
    assert with_label_notice("旧的数字提示", "新提示") == "新提示"

    number, model = {"id": 1, "dst_text": "数字"}, {"id": 1, "dst_text": "地名", "from_model": True}
    review = with_model_items({"source_page": 1, "issues": [model]}, {"source_page": 1, "issues": [number]})
    assert [(item["id"], item["dst_text"]) for item in review["issues"]] == [(1, "数字"), (2, "地名")]
    assert with_model_items({"source_page": 1, "issues": [number, model]}, None)["issues"][0]["dst_text"] == "地名"
    assert with_model_items({"issues": [number]}, None) is None


def test_delivered_page_keeps_its_own_ocr_rows(tmp_path: Path) -> None:
    key = (str(tmp_path / "source.pdf"), 1)
    images = _Images(100, 200)
    draw = images.generate_page
    seen: dict = {}

    def generate_page(**kwargs):
        image = draw(**kwargs)
        # 冒充本地识别：每画一版就覆盖一次这一页读出的字
        seen["runner"].__dict__.setdefault("_redrawn_ocr_cache", {})[key] = f"第 {len(images.feedback)} 版"
        return image

    images.generate_page = generate_page  # type: ignore[method-assign]
    original = PdfImageTranslationRunner._generate_page_attempts

    def attempts(self, *args, **kwargs):
        seen["runner"] = self
        return original(self, *args, **kwargs)

    with patch.object(PdfImageTranslationRunner, "_generate_page_attempts", attempts):
        runner, page = _generate(tmp_path, images, _Reviews(_reply(SERIOUS), _reply(SERIOUS, SERIOUS)))
    assert _shade(page) == 100 and runner._redrawn_ocr_cache[key] == "第 1 版"


def test_redraw_drops_the_flag_of_the_page_it_replaces(tmp_path: Path) -> None:
    images = _Images(100, 200)
    _runner, page = _generate(tmp_path, images, _Reviews(_reply(SERIOUS, ("label", "地名认不出")), _reply()))
    assert page.review_status == "passed" and not page.quality_flags and not page.review_issues
    assert "漏了一段" in images.feedback[1]


def test_cosmetic_flaw_passes_clean_in_standard_and_strict_keeps_its_own_verdict(tmp_path: Path) -> None:
    reviews = _Reviews(_reply(("cosmetic", "字略歪")))
    _runner, page = _generate(tmp_path, _Images(100), reviews)
    assert page.review_status == "passed" and not page.quality_flags
    assert reviews.levels == ["standard"]

    strict = _Reviews(json.dumps({"pass": False, "summary": "字略歪"}, ensure_ascii=False), json.dumps({"pass": True}))
    images = _Images(100, 200)
    _runner, page = _generate(tmp_path, images, strict, level="strict")
    assert strict.levels == ["strict", "strict"] and _shade(page) == 200


