"""复核窗口里的一页：有哪些疑点，以及用户看过后点的「没问题」。

「没问题」记在页记录上（``PdfPageRecord.checked``）。页的检查结论原样留着，只是计数、复核原因、
复核清单和报告都按 ``open_record`` 看：点过的页在那里没有疑点。重新生成的页是新记录，自然又要看。
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_image_number_guard import PDF_QC_NUMBER_MISMATCH, PDF_QC_UNIT_MISMATCH
from core.formats.pdf.pdf_page_check_notes import check_state, note_texts
from core.formats.pdf.pdf_models import (
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    SCREENSHOT_INPLACE_NOTE,
    PdfFileRecord,
    PdfPageActionError,
    PdfPageRecord,
)
from core.formats.pdf.pdf_page_pictures import box_space
from core.formats.pdf.pdf_review_levels import PDF_QC_REVIEW_LABEL_UNCLEAR
from core.formats.pdf.pdf_review_page_sync import is_box, remember_attached


_CLEARED: dict[str, Any] = {
    "quality_flags": [], "quality_message": "", "error": "", "emergency_ratio_normalized": False, "review_issues": [],
    "ocr_patch_review_items": [], "inplace_review_items": [], "inplace_overflow": 0, "inplace_untranslated": 0,
    "route_note": "", "route_review": False,
}


def open_page(page: PdfPageRecord) -> PdfPageRecord:
    """The page with only what still has to be looked at."""
    if not page.checked:
        return page
    seen = copy.copy(page)
    for name, value in _CLEARED.items():
        setattr(seen, name, copy.copy(value))
    if seen.review_status == "failed":
        seen.review_status = "passed"
    return seen


def open_record(record: PdfFileRecord) -> PdfFileRecord:
    if not any(page.checked for page in record.pages):
        return record
    seen = copy.copy(record)
    seen.pages = [open_page(page) for page in record.pages]
    return seen


# 「每页用的方式」里各方式的叫法和先后。段落重排组件和经 Word 对用户都是「重新排版」，括号里写走的是哪一条，
# 方便对照日志查问题。
ROUTE_USED_LABELS = (
    "重新排版（段落重排组件）",
    "重新排版（经 Word）",
    "原位替换",
    "图像翻译",
    "图像翻译没有成功（失败占位页）",
    "原样保留",
    "没有处理完",
)


def page_route_used(page: PdfPageRecord) -> str:
    """按页自动选择时，这一页最后是用哪种方式放进输出的（ROUTE_USED_LABELS 之一）。"""
    reflow, word, inplace, image, placeholder, kept, unfinished = ROUTE_USED_LABELS
    if getattr(page, "babeldoc_status", "") == "done":
        return reflow
    if getattr(page, "word_requested", False):
        return word
    if getattr(page, "inplace_requested", False):
        status = getattr(page, "inplace_status", "")
        return inplace if status == "done" else kept if status == "kept_original" else unfinished
    if page.skipped_oversize:
        return kept
    if page.placeholder:
        return placeholder
    if page.status in {"success", "emergency_normalized"}:
        return image
    return unfinished


def route_needs_review(page: PdfPageRecord) -> bool:
    """这一页没按首选方式翻译、又因此要复核吗。

    换了方式、新方式通过了逐页检查（段落重排没过改经 Word、Word 没过改原位替换……）不算：软件自己挑了
    更好的那份，复核反而让人以为哪里出了错（maple 12-07）。要复核的只有两种：改用的方式没通过检查（几种都没过、
    用了问题最少的那一份）或没查成（route_review，core/pdf_route_pick.py），和文字页最后落到了整页图像翻译
    （字是画出来的）。
    截图先试的原位替换成功了、没成功交给图像模型，都和图片本来的走法一样，也不算。"""
    note = str(getattr(page, "route_note", "") or "")
    if not note:
        return False
    if getattr(page, "route_review", False):
        return True
    if note.startswith(SCREENSHOT_INPLACE_NOTE) or note.endswith("，改用图像翻译模型"):
        return False
    return page_route_used(page) == ROUTE_USED_LABELS[3]


def can_check(page: PdfPageRecord) -> bool:
    """「没问题」只能说有译文的页；占位页、没翻成的页看过了也还是没有译文。"""
    if page.placeholder or page.kept_reason:
        return False
    if "done" in (page.inplace_status, page.babeldoc_status, page.word_status):
        return True
    return page.status in {"success", "emergency_normalized"} and not page.skipped_oversize


def _box(value: Any) -> list[float] | None:
    return [float(part) for part in value] if is_box(value) else None


def page_doubts(page: PdfPageRecord) -> list[dict[str, Any]]:
    """Every doubt on this page, also when it has been checked. Boxes are in pixels of the page images."""
    found: list[dict[str, Any]] = []

    def add(severity: str, kind: str, source: Any = "", printed: Any = "", note: Any = "",
            source_box: Any = None, box: Any = None) -> None:
        found.append({"id": len(found) + 1, "severity": severity, "kind": kind, "source": str(source or ""),
                      "printed": str(printed or ""), "note": str(note or ""),
                      "source_box": _box(source_box), "box": _box(box)})

    for item in page.ocr_patch_review_items:
        add("check" if item.get("severity") == "cosmetic" else "error", str(item.get("kind") or "number"),
            item.get("source_value"), item.get("printed_value"), item.get("reason"),
            item.get("src_box_px"), item.get("box_px"))
    space = box_space(page)
    for item in page.inplace_review_items:
        # Their boxes are in pixels of the page as it was read (``box_space``), the same place on both pictures.
        severity = "error" if item.get("kind") in {"untranslated", "overflow", "key_info"} else "check"
        add(severity, str(item.get("kind") or "text"), item.get("text"), "",
            item.get("detail") or item.get("reason"), *((item.get("box_px"),) * 2 if space else ()))
    for issue in page.review_issues:
        if isinstance(issue, dict):
            parts = [str(issue.get(name) or "").strip() for name in ("location", "problem", "suggestion")]
            copied = str(issue.get("source_text") or issue.get("translated_text") or "").strip()
            if any(parts) or copied:
                add("error" if page.review_status == "failed" else "check", "review", issue.get("source_text"),
                    issue.get("translated_text"), "；".join(filter(None, parts)), issue.get("source_box"), issue.get("box"))
    # What is said about the page as a whole. A wrong number listed above is not repeated.
    listed = {PDF_QC_NUMBER_MISMATCH, PDF_QC_UNIT_MISMATCH} if page.ocr_patch_review_items else set()
    if any(item["kind"] == "review" for item in found):
        listed.add(PDF_QC_REVIEW_LABEL_UNCLEAR)
    if any(item.get("kind") == "key_info" for item in page.inplace_review_items):
        listed.add("key_info")
    if set(page.quality_flags) - listed or (page.quality_message and not found):
        add("error", "page", note=page.quality_message or "自动检查发现问题，请对照原页看一遍。")
    if page.review_status == "failed" and not any(item["kind"] == "review" for item in found):
        add("error", "review", note="逐页审核没通过。")
    if page.error:
        add("error", "page", note=page.error)
    if route_needs_review(page):
        add("error", "page", note=page.route_note)
    if page.emergency_ratio_normalized:
        add("error", "page", note="已自动修正页面比例，请对照原页看有没有缺内容。")
    return found


def page_version(page: PdfPageRecord) -> str:
    """Changes whenever the picture or its doubts do: what the person said about another version does not count."""
    files = []
    for path in (page.translated_image_path, page.inplace_pdf_path, page.babeldoc_pdf_path):
        try:
            stat = Path(path).stat() if path else None
        except OSError:
            stat = None
        files.append(stat and (stat.st_mtime_ns, stat.st_size))
    parts = [page.status, page.attempts, page.inplace_written, files, page_doubts(page)]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def check_entry(page: PdfPageRecord | None) -> dict[str, Any]:
    """What the review window needs, as part of the page's row in the snapshot."""
    if page is None:
        return {"checked": False, "can_check": False, "version": "", "doubts": [], "box_space": None,
                "check_state": "", "check_notes": []}
    return {"checked": page.checked, "can_check": can_check(page), "version": page_version(page), "doubts": page_doubts(page),
            "box_space": box_space(page), "check_state": check_state(page), "check_notes": note_texts(page)}


def check_page(
    runner: Any, needs_review: Callable[[PdfFileRecord], bool], *,
    relative_path: str, page_number: int, checked: bool, version: str,
) -> dict[str, Any]:
    """Store 「没问题」, or take it back, and bring counts, report and task result up to date. No model is called."""
    if runner.is_running():
        raise PdfPageActionError("任务还在运行，请等它结束后再标记。")
    runner._raise_if_rerun_active()
    with runner._page_action_lock:
        prepared = runner._find_prepared_file(relative_path)
    record = prepared.record if prepared is not None else None
    page = next((item for item in record.pages if item.page_number == page_number), None) if record is not None else None
    if record is None or page is None:
        raise PdfPageActionError("该任务没有这一页的记录。")
    if page_version(page) != version:
        raise PdfPageActionError("这一页刚刚变过，请看过新的一版再标记。")
    if checked and not can_check(page):
        raise PdfPageActionError("这一页没有译文，不能标记为没问题；请重新生成此页。")
    if page.checked != checked:
        remember_attached(record)
        before = record.status
        try:
            _apply(runner, needs_review, record, page, checked)
            runner._rewrite_finished_report(extra_elapsed_sec=0.0)
        except OSError as exc:
            _apply(runner, needs_review, record, page, not checked)
            record.status = before
            try:  # the page list next to the report may already have the mark
                runner._rewrite_finished_report(extra_elapsed_sec=0.0)
            except OSError as again:
                logger.warning(f"[PDF] 撤回标记后仍没能更新进度记录：{again!r}")
            raise PdfPageActionError("没能更新翻译报告，标记没有存下。请检查磁盘空间和文件夹权限后再试。") from exc
    return {"file": record.relative_path, "page": page_number, "checked": checked}


def _apply(
    runner: Any, needs_review: Callable[[PdfFileRecord], bool], record: PdfFileRecord, page: PdfPageRecord, checked: bool,
) -> None:
    page.checked = checked
    runner._refresh_file_record_counts(record)
    if record.status in {PDF_OUTPUT_STATE_COMPLETED, PDF_OUTPUT_STATE_NEEDS_REVIEW}:
        record.status = PDF_OUTPUT_STATE_NEEDS_REVIEW if needs_review(record) else PDF_OUTPUT_STATE_COMPLETED
