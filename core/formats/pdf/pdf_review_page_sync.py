"""输出 PDF 里附的复核页跟着「没问题」走：点过的页不再附，撤回后放回来。

点一下只改记录（见 pdf_page_checks.py），重新合成输出文件要几秒，所以等复核窗口关掉时才做一次。
这里不调用模型，译文页原样再装一遍；任何一步没成，输出文件都放回原样。
"""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_image_ocr_patch import ReviewSpot, build_review_issues, build_page_review
from core.formats.pdf.pdf_review_marks import review_page_items
from core.formats.pdf.pdf_models import (
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_FAILED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PdfFileRecord,
    PdfPageActionError,
    PdfPageRecord,
)


def split_reviews(record: PdfFileRecord, reviews: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[int]]:
    """The reviews to attach, and the pages that have one but were checked."""
    checked = _checked(record)
    pages = [int(review.get("source_page") or 0) for review in reviews]
    return ([review for review, page in zip(reviews, pages, strict=True) if page not in checked],
            [page for page in pages if page in checked])


def is_box(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and len(value) == 4 and all(
        type(number) in (int, float) and abs(number) < 1_000_000 for number in value)


def review_of_reused_page(page: PdfPageRecord) -> dict[str, Any] | None:
    """What the review page of a page from an earlier task shows, made again from the doubts saved with the page."""
    if not page.source_image_path:
        return None
    boxes = [[tuple(item[key]) if is_box(item.get(key)) else None for key in ("box_px", "src_box_px")]
             for item in page.ocr_patch_review_items]
    spots = [ReviewSpot(str(item.get("source_value") or ""), str(item.get("printed_value") or ""), str(item.get("reason") or ""),
                        box, str(item.get("kind") or "number"), severity=str(item.get("severity") or "error"),
                        src_box_px=source_box, src_uncertain=bool(item.get("src_uncertain")))
             for item, (box, source_box) in zip(page.ocr_patch_review_items, boxes, strict=True)]
    _spots, issues = build_review_issues(
        spots, source_items=(), redrawn_items=(), ops=(), source_size=(page.source_width_px, page.source_height_px),
        dst_size=(page.output_width_px, page.output_height_px))
    asked = [{**issue, **{key: issue[key] if is_box(issue.get(key)) else None for key in ("source_box", "box")}}
             for issue in page.review_issues if issue.get("type") != "review_request_failed"]
    issues += [{**item, "id": number} for number, item in enumerate(review_page_items(asked), len(issues) + 1)]
    return build_page_review(source_page=page.page_number, label="", src_image=page.source_image_path,
                             dst_image=page.translated_image_path, issues=issues, attempts=1)


def out_of_step(record: PdfFileRecord) -> bool:
    """The output still has the review of a checked page, or lacks that of a page whose mark was taken back."""
    if not record.translated_pdf_path:
        return False
    # A file assembled by an earlier version only has the summary for the report.
    attached = record.reviews_attached or (vars(record).get("image_review") or {}).get("source_pages") or ()
    checked = _checked(record)
    return bool(set(attached) & checked or set(record.reviews_left_out) - checked)


def remember_attached(record: PdfFileRecord) -> None:
    """A file assembled by an earlier version: from the first mark on, its page list knows which reviews are attached,
    also after a restart."""
    if not record.reviews_attached:
        record.reviews_attached = list((vars(record).get("image_review") or {}).get("source_pages") or ())


def sync_review_pages(runner: Any, explain: Callable[..., str], *, relative_path: str) -> dict[str, Any]:
    """Assemble one finished file again if its review pages are out of step with the marks."""
    if runner.is_running():
        raise PdfPageActionError("任务还在运行，请等它结束后再操作。")
    runner._raise_if_rerun_active()
    with runner._page_action_lock:
        prepared = runner._find_prepared_file(relative_path)
    if prepared is None:
        raise PdfPageActionError("该任务没有这个文件的逐页记录。")
    record = prepared.record
    done = {"file": record.relative_path, "changed": False}
    if record.status not in {PDF_OUTPUT_STATE_COMPLETED, PDF_OUTPUT_STATE_NEEDS_REVIEW} or not out_of_step(record):
        return done
    if not Path(record.translated_pdf_path).is_file():
        raise PdfPageActionError(f"{Path(record.translated_pdf_path).name} 已不在原来的位置，文件里附的复核页没有更新。")
    runner._raise_if_interrupted(record.relative_path)
    with runner._rerun_lock:
        runner._raise_if_rerun_active(locked=True)
        runner._restore_page_key = (record.relative_path, 0)
    try:
        _assemble_again(runner, explain, prepared)
    finally:
        runner._end_untracked(record.relative_path)
        with runner._rerun_lock:
            runner._restore_page_key = None
    return {**done, "changed": True}


def _assemble_again(runner: Any, explain: Callable[..., str], prepared: Any) -> None:
    record, started = prepared.record, time.monotonic()
    source = str(record.source_path)
    runner._settle_numbers()
    outputs = [path for path in (record.translated_pdf_path, record.compressed_pdf_path, record.bilingual_pdf_path) if path]
    # Nobody asked for this file to be replaced: with somebody's own notes in it, it stays as it is.
    changed = [Path(path).name for path in outputs if Path(path).is_file() and not runner._outputs.digest(Path(path))]
    if changed:
        raise PdfPageActionError(f"{changed[0]} 在交付后改动过。为了不动你的改动，文件里附的复核页没有更新。")
    # Also where a file may be made that was not there before: it goes again when this fails.
    places = dict.fromkeys(outputs + [
        str(path) for path in (prepared.translated_pdf_path, prepared.compressed_pdf_path, prepared.bilingual_pdf_path) if path])
    runner._refresh_page_copies(record)
    before = dict(vars(record))
    page_map = runner._assembled_page_maps.get(source)
    counters = runner._page_counters_snapshot()
    backups: dict[str, Path | None] = {}
    committed = False
    try:
        for path in places:
            backups[path] = runner._backup_output_file(path)
        runner._begin_untracked(record.relative_path)
        runner._assemble_scan_version(prepared)
        if record.status == PDF_OUTPUT_STATE_FAILED:
            raise PdfPageActionError(_failed(record.error))
        if before["bilingual_pdf_path"] and not record.bilingual_pdf_path:  # it only logs why, and drops the old one
            raise PdfPageActionError(_failed("双语对照 PDF 未能重新生成，可能正被其他程序打开，或磁盘空间不够。"))
        runner._rewrite_finished_report(extra_elapsed_sec=time.monotonic() - started)
        runner._slots_settled(record)
        committed = True
        runner._bilingual_settled(record)
    except PdfPageActionError:
        raise
    except Exception as exc:  # noqa: BLE001 - the window shows one sentence, whatever went wrong.
        logger.exception("[PDF] 更新输出里的复核页失败")
        raise PdfPageActionError(_failed(explain(exc, fallback="未能重新合成输出文件。"))) from exc
    finally:
        if not committed:
            vars(record).update(before)  # never empty: the page list may be read at this moment
            for name in vars(record).keys() - before.keys():
                delattr(record, name)
            runner._assembled_page_maps[source] = page_map
            runner._restore_page_counters(counters)
        for path, backup in backups.items():
            if backup is None:
                if not committed:  # it was not there before
                    _remove(runner, Path(path))
            elif not committed and not _same_file(backup, Path(path)):
                runner._put_back_output_file(path, backup)
            else:
                backup.unlink(missing_ok=True)
        if not committed and backups:
            try:  # it may already describe the new files
                runner._rewrite_finished_report(extra_elapsed_sec=0.0)
            except OSError as exc:
                logger.warning(f"[PDF] 放回输出文件后没能更新报告：{exc!r}")
    runner._log("OK", f"[{record.name}] 输出文件里附的复核页已按「没问题」标记更新。")


def _remove(runner: Any, path: Path) -> None:
    try:
        runner._outputs.remove(path)
    except OSError as exc:
        logger.warning(f"[PDF] 没做成的输出文件没能清掉：{path.name}：{exc!r}")


def _checked(record: PdfFileRecord) -> set[int]:
    return {page.page_number for page in record.pages if page.checked}


def _same_file(backup: Path, target: Path) -> bool:
    try:
        old, new = backup.stat(), target.stat()
    except OSError:
        return False
    return (old.st_size, old.st_mtime_ns) == (new.st_size, new.st_mtime_ns)


def _failed(reason: str) -> str:
    reason = reason.strip() or "未能重新合成输出文件。"
    return f"{reason if reason.endswith(('。', '！', '？')) else reason + '。'}文件里附的复核页没有更新，输出文件保持原样。"
