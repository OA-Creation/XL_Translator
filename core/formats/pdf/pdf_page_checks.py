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

from core.formats.pdf.pdf_models import (
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
    PdfFileRecord,
    PdfPageActionError,
    PdfPageRecord,
)

_CLEARED: dict[str, Any] = {
    "quality_flags": [], "quality_message": "", "error": "", "emergency_ratio_normalized": False, "review_issues": [],
    "ocr_patch_review_items": [], "inplace_review_items": [], "inplace_overflow": 0, "inplace_untranslated": 0,
    "route_review": False,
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


def can_check(page: PdfPageRecord) -> bool:
    """「没问题」只能说有译文的页；占位页、没翻成的页看过了也还是没有译文。"""
    if page.placeholder or page.kept_reason:
        return False
    if page.inplace_requested:
        return page.inplace_status == "done"
    return page.status in {"success", "emergency_normalized", PDF_PAGE_STATUS_SKIPPED_OVERSIZE}


def _box(value: Any) -> list[float] | None:
    return [float(part) for part in value] if isinstance(value, (list, tuple)) and len(value) == 4 else None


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
    for item in page.inplace_review_items:
        # Same rule as the report: these two kept or lost text, the rest is written and needs a look.
        severity = "error" if item.get("kind") in {"untranslated", "overflow", "key_info"} else "check"
        add(severity, str(item.get("kind") or "text"), item.get("text"), "",
            item.get("detail") or item.get("reason"), None, item.get("box_px"))
    for issue in page.review_issues:
        if isinstance(issue, dict):
            parts = [str(issue.get(name) or "").strip() for name in ("location", "problem", "suggestion")]
            if any(parts):
                add("error" if page.review_status == "failed" else "check", "review", note="；".join(filter(None, parts)))
    if not found:
        note = page.quality_message or page.error or (page.route_note if page.route_review else "")
        if note:
            add("error", "page", note=note)
        elif page.emergency_ratio_normalized:
            add("check", "page", note="已自动修正页面比例，请对照原页看有没有缺内容。")
    return found


def page_version(page: PdfPageRecord) -> str:
    """Changes whenever the picture or its doubts do: what the person said about another version does not count."""
    try:
        stat = Path(page.translated_image_path).stat() if page.translated_image_path else None
    except OSError:
        stat = None
    parts = [page.status, page.attempts, page.inplace_written, stat and (stat.st_mtime_ns, stat.st_size), page_doubts(page)]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def check_entry(page: PdfPageRecord | None) -> dict[str, Any]:
    """What the review window needs, as part of the page's row in the snapshot."""
    if page is None:
        return {"checked": False, "can_check": False, "version": "", "doubts": []}
    return {"checked": page.checked, "can_check": can_check(page), "version": page_version(page), "doubts": page_doubts(page)}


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
        before = record.status
        try:
            _apply(runner, needs_review, record, page, checked)
            runner._rewrite_finished_report(extra_elapsed_sec=0.0)
        except OSError as exc:
            _apply(runner, needs_review, record, page, not checked)
            record.status = before
            raise PdfPageActionError("没能更新翻译报告，标记没有存下。请检查磁盘空间和文件夹权限后再试。") from exc
    return {"file": record.relative_path, "page": page_number, "checked": checked}


def _apply(
    runner: Any, needs_review: Callable[[PdfFileRecord], bool], record: PdfFileRecord, page: PdfPageRecord, checked: bool,
) -> None:
    page.checked = checked
    runner._refresh_file_record_counts(record)
    if record.status in {PDF_OUTPUT_STATE_COMPLETED, PDF_OUTPUT_STATE_NEEDS_REVIEW}:
        record.status = PDF_OUTPUT_STATE_NEEDS_REVIEW if needs_review(record) else PDF_OUTPUT_STATE_COMPLETED
