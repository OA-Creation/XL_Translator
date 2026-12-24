"""「审核档位」四档，和审核一直没过时交问题最少的一版。样例都是编的。"""

from __future__ import annotations

import io
import json
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from core.document_config import apply_document_config_import
from core.image_generation import ImageModelUnavailableError
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner, _resume_page_is_reusable
from core.formats.pdf.pdf_models import PdfFileItem, PdfPageRecord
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


def test_old_settings_keep_what_they_did_before() -> None:
    assert PdfSettings().review_level == "brief" and not PdfSettings().review_enabled
    assert PdfSettings.model_validate({"review_enabled": True}).review_level == "standard"
    assert PdfSettings.model_validate({"review_enabled": False}).review_level == "brief"
    for value in ("", None, "future"):
        assert PdfSettings.model_validate({"review_level": value}).review_level == "brief"
        assert PdfSettings.model_validate({"review_level": value, "review_enabled": True}).review_level == "standard"


@pytest.mark.parametrize(("level", "enabled"), [("off", False), ("brief", False), ("standard", True), ("strict", True)])
def test_level_decides_whether_the_model_reviews(level: str, enabled: bool) -> None:
    stale = PdfSettings.model_validate({"review_level": level, "review_enabled": not enabled})
    assert (stale.review_level, stale.review_enabled) == (level, enabled)
    changed = PdfSettings()
    changed.review_level = level  # type: ignore[assignment]
    assert changed.review_enabled is enabled
    changed.review_enabled = enabled
    assert changed.review_level == level  # 没有矛盾就不换档
    changed.review_enabled = not enabled
    assert changed.review_level == ("brief" if enabled else "standard")
    assert PdfSettings.model_validate(changed.model_dump()) == changed


@pytest.mark.parametrize(("now", "asked", "expected"), [
    ("brief", True, "standard"), ("strict", True, "strict"), ("strict", False, "brief"), ("off", False, "off"),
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


def _generate(tmp_path: Path, images: _Images, reviews: _Reviews, *, level: str = "standard", source_type: str = "pdf"):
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
        1, tmp_path / "pages", tmp_path / "candidates", 2,
        WeightedApiScheduler(1), WeightedApiScheduler(1), config, config,
        source_type=source_type, page_source=str(tmp_path / "source.pdf"),
    )
    return runner, page


def _check_context() -> PageTextCheckContext:
    return PageTextCheckContext(source_texts=["Total 12"], approved_targets=["合计 12"], pre_read_issues=[])


@pytest.mark.parametrize(("level", "draws"), [("off", 1), ("brief", 3)])
def test_off_uses_the_first_drawing_without_any_check(tmp_path: Path, level: str, draws: int) -> None:
    images = _Images(100, 110, 120, 130)
    wrong = ([{"source_text": "合计 99", "display_box": [10, 10, 200, 40]}], (1200, 1600))
    with patch.object(PdfImageTranslationRunner, "_page_text_check_context", return_value=_check_context()), \
            patch.object(PdfImageTranslationRunner, "_read_redrawn_image_ocr", return_value=wrong) as read:
        runner, page = _generate(tmp_path, images, _Reviews(), level=level)
    assert len(images.feedback) == draws
    assert page.status == "success" and page.review_attempts == 0
    assert bool(page.quality_flags) is (level == "brief")
    assert read.called is (level == "brief")
    if level == "off":
        assert _shade(page) == 100 and not runner.__dict__.get("_image_page_reviews")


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
    _runner, page = _generate(tmp_path, _Images(100, 200), _Reviews(_reply(SERIOUS, SERIOUS), "???"))
    assert _shade(page) == 100


def test_page_is_kept_when_the_redraw_itself_fails(tmp_path: Path) -> None:
    _runner, page = _generate(tmp_path, _Images(100), _Reviews(_reply(SERIOUS)))
    assert page.status == "success" and _shade(page) == 100
    assert page.review_status == "failed"


def _generate_until_fatal(tmp_path: Path, images: _Images, reviews: _Reviews, error: type[Exception]) -> PdfPageRecord:
    """任务照样因为模型不可用停下，但这一页已经画好的译图留着。"""
    kept: list[PdfPageRecord] = []
    original = PdfImageTranslationRunner._accept_quality_fallback

    def accept(self, page_record, *args, **kwargs):
        kept.append(original(self, page_record, *args, **kwargs))
        return kept[-1]

    with patch.object(PdfImageTranslationRunner, "_accept_quality_fallback", accept), pytest.raises(error):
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
    # 逐页表先看 review_issues：留空才不会盖住数字核对写在 quality_message 里的提示。
    assert "地名认不出" in page.quality_message and not page.review_issues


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


