"""PDF 翻译的结果整理：页数统计、状态文案、清单（manifest）与报告、接口返回的结果结构。

从 pdf_image_translation.py 拆出来。这些都是只读任务记录、不改磁盘状态（写报告
文件的 _write_review_json 除外）的纯函数，单独放一个模块更容易看清「任务结束后
用户看到的数字和文字是怎么来的」。pdf_image_translation 会把这里的名字原样再导出。
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from config import PDF_RENDER_DPI_DEFAULT
from core.file_progress import file_progress_id
from core.formats.pdf.pdf_models import (
    SCREENSHOT_INPLACE_NOTE,
    form_field_count,
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_FAILED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PDF_OUTPUT_STATE_STOPPED,
    PDF_PAGES_ROOT,
    PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
    PdfFileRecord,
    PdfPageRecord,
    PdfTaskSummary,
    REVIEW_CANDIDATES_DIRNAME,
    SOURCE_PAGES_DIRNAME,
    SOURCE_TYPE_IMAGE,
    TRANSLATED_PAGES_DIRNAME,
)
from core.formats.pdf.pdf_page_check_notes import unchecked_pages
from core.formats.pdf.pdf_page_checks import (  # noqa: F401 - names other modules take from here
    ROUTE_USED_LABELS,
    open_page,
    open_record,
    page_route_used,
    route_needs_review,
)
from core.formats.pdf.pdf_review import PdfPageReviewResult
from core.formats.pdf.pdf_review_levels import review_level_label
from core.formats.pdf.pdf_review_positions import page_position
from core.internal_switches import PAGE_KEY_INFO, is_enabled
from core.safe_filename import safe_relative_path
from core.translation_core.wording import PROBLEM_LANGUAGE_RETRIED


def _record_is_fully_skipped_oversize(record: PdfFileRecord) -> bool:
    """A file where every single page was skipped for being oversized.

    The artifact is then byte-for-byte the source content — not one word was
    translated — so it must never be reported as a completed translation.
    """
    return bool(
        record.page_count > 0
        and record.skipped_oversize_page_count >= record.page_count
    )


def fully_skipped_oversize_message(record: PdfFileRecord) -> str:
    # 只有整页图像翻译开着「跳过 A3 及更大的页面」才会整份按设置保留（按页自动选择没有这种设置）。
    return (
        f"本文件全部 {record.page_count} 页均因幅面过大被跳过，未翻译任何内容，"
        "输出 PDF 与源文件一致。如需翻译这些页面，"
        "请关闭「跳过 A3 及更大的页面」，或把「翻译方式」改为「按页自动选择」后重新翻译。"
    )


def _pending_inplace_page_count(record: PdfFileRecord) -> int:
    """还没做原位替换的页（inplace_status 为空）。页记录按大幅面页的快速路径记成了跑完，其实还没翻。"""
    return sum(1 for page in record.pages
               if getattr(page, "inplace_requested", False) and not getattr(page, "inplace_status", ""))


def _stopped_inplace_page_numbers(record: PdfFileRecord) -> set[int]:
    """停止时还没轮到原位替换的页（文件因此按「已停止」收尾、没有生成）：它们是「未开始」，
    不是「已生成」「原样保留」。只认已停止的文件，正常跑完的文件不受影响。"""
    if record.status != PDF_OUTPUT_STATE_STOPPED:
        return set()
    return {int(page.page_number) for page in record.pages
            if getattr(page, "inplace_requested", False) and not getattr(page, "inplace_status", "")}


def _page_copied_from_source(page: Any) -> bool:
    """输出里这一页是源文件原页（按设定保留、没有图像模型、原位替换没换成、画出来的都不完整…）。"""
    return bool(getattr(page, "incomplete", False) or (
        getattr(page, "skipped_oversize", False)
        and getattr(page, "inplace_status", "") != "done"
        and getattr(page, "word_status", "") != "done"
        and getattr(page, "babeldoc_status", "") != "done"
    ))


def _record_translated_nothing(record: PdfFileRecord) -> bool:
    """Every page of the output is the source page, whatever the reason."""
    return bool(
        record.page_count > 0
        # 停止时没生成的文件谈不上「输出里全是原页」（还没轮到原位替换的页也算在原页里）
        and record.status != PDF_OUTPUT_STATE_STOPPED
        and len(record.pages) >= record.page_count
        and all(_page_copied_from_source(page) for page in record.pages)
    )


def text_requests_all_failed(record: PdfFileRecord) -> int:
    """整份文件一页都没翻成，原因是送去翻译的文字请求全部失败：返回没拿到译文的处数，否则 0。

    输出里没有一页译好的（都是原页，或根本没有可用的页）；原位替换的「未获得译文」和转 Word
    时请求全部失败的段落至少有一处；哪里都没拿到过一条译文（原位替换的模型、记忆库、术语表，
    或转 Word 的任何一段）。这时文件算失败，不拼出一份与原文一样的 PDF
    （core/nothing_translated，与 CAD、Excel、Word、PPT 相同）。
    """
    if _record_has_usable_translated_pages(record) and not _record_translated_nothing(record):
        return 0
    segments = list(getattr(record, "word_segments", None) or [])
    if any(segment.get("answered") for segment in segments):
        return 0
    if any(int(getattr(page, "inplace_answered", 0) or 0) for page in record.pages):
        return 0
    return sum(int(getattr(page, "inplace_untranslated", 0) or 0) for page in record.pages
               if getattr(page, "inplace_requested", False)) + sum(
        int(segment.get("untranslated") or 0) for segment in segments
    )


def _page_kept_reason(page: Any) -> str:
    if getattr(page, "inplace_requested", False) and getattr(page, "inplace_status", ""):
        reason = page.inplace_message or ""
    else:
        reason = getattr(page, "kept_reason", "") or ""
    return reason


def translated_nothing_message(record: PdfFileRecord) -> str:
    reasons = [
        (page.page_number, _page_kept_reason(page))
        for page in sorted(record.pages, key=lambda item: item.page_number)
    ]
    reasons = [(number, reason) for number, reason in reasons if reason]
    message = "本文件没有翻译任何内容，输出 PDF 与源文件一致。"
    if len({reason for _number, reason in reasons}) == 1:
        return message + f"原因：{reasons[0][1]}。"
    if reasons:
        return message + "各页原因见任务报告。"
    return message


_SAME_NAME_DIRNAME = "_same_name"


def _page_archive_stem(relative_pdf: Path) -> Path:
    """这份 PDF 的页图文件夹（相对路径）。

    每一段都按 Windows 规则洗过：「PLAN DEMO ATELIER NORD...pdf」去掉扩展名后以点结尾，
    原样当文件夹名在 Windows 上建出来就对不上，往里写页图报「文件不存在」（反馈 #32）。
    """
    return safe_relative_path(relative_pdf.with_suffix(""), fallback="未命名 PDF")


def _legacy_page_archive_stem(relative_pdf: Path) -> Path:
    return relative_pdf.with_suffix("")


def same_stem_files(relative_paths: Iterable[Path]) -> frozenset[str]:
    """同一批里默认页图文件夹会是同一个的文件，得分开放：只差扩展名、只差大小写，或洗过的名字相同（``a:b`` 和 ``a_b``）。

    返回 ``as_posix()`` 字符串：Windows 上 Path 相等不分大小写，装不下只差大小写的两份。
    """
    groups: dict[str, set[str]] = {}
    for relative in relative_paths:
        groups.setdefault(_page_archive_stem(relative).as_posix().casefold(), set()).add(relative.as_posix())
    return frozenset(path for group in groups.values() if len(group) > 1 for path in group)


def same_name_dir(root: Path, relative: Path) -> Path:
    """撞名的一份在 ``root`` 下自己的文件夹。只凭记录里的相对路径就能再算出来，不分大小写的磁盘上也不会重复。"""
    return root / _SAME_NAME_DIRNAME / hashlib.sha256(relative.as_posix().encode("utf-8", "surrogatepass")).hexdigest()[:12]


def page_archive_dir(kind_dir: Path, relative_pdf: Path, *, separate: bool = False) -> Path:
    """``kind_dir``（原页/译页/候选那一层）下这份 PDF 的页图文件夹。

    ``separate``：同批有撞名的文件（``same_stem_files``），这份单独放。读的时候不用说明，有这个文件夹就用它。

    旧版在 macOS 上留下的输出里，文件夹名没洗过（比如以点结尾）。续译、单页重译读旧
    输出时，新名字不存在而旧名字在，就继续用旧的。Windows 上旧名字本来就建不对，
    而且系统会把结尾的点当成不存在，判断「旧的在」会误认，所以只在非 Windows 上回退。
    """
    own = same_name_dir(kind_dir, relative_pdf)
    if separate or own.is_dir():
        return own
    current = kind_dir / _page_archive_stem(relative_pdf)
    if os.name == "nt":
        return current
    legacy = kind_dir / _legacy_page_archive_stem(relative_pdf)
    if legacy != current and not current.exists() and legacy.is_dir():
        return legacy
    return current


def _format_file_size(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "未知"
    size = float(size_bytes)
    for unit in ("B", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} MB"


def _review_failure_summary(result: PdfPageReviewResult) -> str:
    if result.summary:
        return result.summary
    if result.blocking_issues:
        issue = result.blocking_issues[0]
        parts = [issue.location, issue.problem, issue.suggestion]
        return "；".join(part for part in parts if part) or "审核未通过"
    return "审核未通过"


def _review_feedback_text(result: PdfPageReviewResult) -> str:
    lines: list[str] = []
    for index, issue in enumerate(result.blocking_issues, start=1):
        parts = [
            f"type={issue.type}",
            f"location={issue.location}" if issue.location else "",
            f"problem={issue.problem}" if issue.problem else "",
            f"suggestion={issue.suggestion}" if issue.suggestion else "",
        ]
        lines.append(f"{index}. " + "; ".join(part for part in parts if part))
    return "\n".join(lines) or result.summary or "The previous candidate failed review."


def _completed_pdf_file_count(summary: PdfTaskSummary) -> int:
    return sum(
        1
        for record in summary.files
        if record.source_type != SOURCE_TYPE_IMAGE
        and (record.translated_pdf_path or record.translated_docx_path)
    )


def _unfinished_pdf_file_count(summary: PdfTaskSummary) -> int:
    return sum(
        1
        for record in summary.files
        if record.source_type != SOURCE_TYPE_IMAGE
        and not (record.translated_pdf_path or record.translated_docx_path)
    )


def _completed_image_file_count(summary: PdfTaskSummary) -> int:
    return sum(
        1
        for record in summary.files
        if record.source_type == SOURCE_TYPE_IMAGE and record.translated_image_path
    )


def _unfinished_image_file_count(summary: PdfTaskSummary) -> int:
    return sum(
        1
        for record in summary.files
        if record.source_type == SOURCE_TYPE_IMAGE and not record.translated_image_path
    )


def _summary_terminal_reason(summary: PdfTaskSummary) -> str:
    if summary.stopped or summary.status == PDF_OUTPUT_STATE_STOPPED:
        return summary.stop_reason or "user_stopped"
    if summary.status == PDF_OUTPUT_STATE_FAILED:
        return "failed"
    if summary.status == PDF_OUTPUT_STATE_NEEDS_REVIEW:
        return "completed_needs_review"
    return "completed"


def _summary_terminal_reason_label(summary: PdfTaskSummary) -> str:
    reason = _summary_terminal_reason(summary)
    return {
        "end_paused": "用户结束了任务",
        "user_stopped": "用户停止了任务",
        "service_unreachable": "一直连不上模型服务，任务自动停止",
        "failed": "出错失败",
        "completed_needs_review": "已完成，有页面需要复核",
        "completed": "正常完成",
    }.get(reason, reason)


def _pdf_status_label(status: str) -> str:
    return {
        PDF_OUTPUT_STATE_COMPLETED: "已完成",
        PDF_OUTPUT_STATE_NEEDS_REVIEW: "已完成，有页面需要复核",
        PDF_OUTPUT_STATE_STOPPED: "已停止",
        PDF_OUTPUT_STATE_FAILED: "出错失败",
    }.get(status, status or "未知")


# 报告的逐页表格给人看，不写内部状态码。
_PDF_PAGE_STATUS_LABELS = {
    "success": "已生成",
    "emergency_normalized": "已生成（自动修正了比例）",
    "placeholder": "失败占位页",
    "placeholder_pending": "失败，待生成占位页",
    "pending": "未开始",
    "rendered": "未开始",
    "failed": "失败",
    PDF_PAGE_STATUS_SKIPPED_OVERSIZE: "大幅面，未翻译",
    "stopped_unstarted": "未开始",
}

_PDF_REVIEW_STATUS_LABELS = {
    "passed": "通过",
    "failed": "未通过",
    "retrying": "重试中",
    "skipped": "未审核",
}


def _page_status_text(page: Any) -> str:
    """逐页表格的状态：按设置原样保留的页写「按设置原样保留」，不再一律写成大幅面（反馈 #34）。"""
    if getattr(page, "kept_by_setting", "") and page.status == PDF_PAGE_STATUS_SKIPPED_OVERSIZE:
        return "按设置原样保留"
    return _pdf_page_status_label(page.status)


def _pdf_page_status_label(status: str) -> str:
    return _PDF_PAGE_STATUS_LABELS.get(str(status or ""), str(status or "未知"))


def _pdf_review_status_label(status: str) -> str:
    return _PDF_REVIEW_STATUS_LABELS.get(str(status or ""), str(status or "未审核"))


def _pdf_file_status_label(record: PdfFileRecord) -> str:
    if record.source_type == SOURCE_TYPE_IMAGE:
        if record.translated_image_path:
            return "已完成译图"
        if record.status == PDF_OUTPUT_STATE_FAILED:
            return "生成失败"
        if record.status == PDF_OUTPUT_STATE_STOPPED:
            return "未完成图片，已保留页面素材"
        return "未完成图片"
    if record.translated_pdf_path:
        return "已完成 PDF"
    if record.status == PDF_OUTPUT_STATE_FAILED:
        return "生成失败"
    if record.status == PDF_OUTPUT_STATE_STOPPED:
        return "未完成 PDF，已保留页面素材"
    return "未完成 PDF"


def _pdf_artifact_label(path: str, record: PdfFileRecord) -> str:
    if path:
        return path
    if record.source_type == SOURCE_TYPE_IMAGE:
        if record.status == PDF_OUTPUT_STATE_STOPPED:
            return "未生成（未完成，不生成失败译图）"
        return "未生成"
    if record.status == PDF_OUTPUT_STATE_STOPPED:
        return "未生成（未完成，不生成占位版）"
    return "未生成"


def _pdf_file_material_paths(
    summary: PdfTaskSummary,
    record: PdfFileRecord,
    material_root: str | Path | None = None,
) -> dict[str, str]:
    output_dir = Path(material_root) if material_root is not None else Path(summary.output_dir)
    relative_pdf = Path(record.relative_path or record.name or "未命名 PDF")
    pages_root = output_dir / PDF_PAGES_ROOT
    return {
        "source_pages": str(page_archive_dir(pages_root / SOURCE_PAGES_DIRNAME, relative_pdf)),
        "translated_pages": str(
            page_archive_dir(pages_root / TRANSLATED_PAGES_DIRNAME, relative_pdf)
        ),
        "review_candidates": str(
            page_archive_dir(pages_root / REVIEW_CANDIDATES_DIRNAME, relative_pdf)
        ),
    }


def _record_has_usable_translated_pages(record: PdfFileRecord) -> bool:
    return any(
        (
            page.translated_image_path
            and not page.placeholder
            and page.status in {"success", "emergency_normalized"}
        )
        # 跳过大幅面页的页面没有 translated_image_path（矢量直传，不走栅格化），
        # 但它本身就是一份有效产物；一份全是大幅面页的 PDF 不该被判定成「零
        # 可用页面」而整份失败。没有图像模型而保留原样的页不算：一页都没翻。
        or (page.skipped_oversize and not getattr(page, "kept_reason", ""))
        # 画出来的都不完整、放了原页并写明「未翻译」的页：PDF 照样装，之后才能单页重新生成。
        or getattr(page, "incomplete", False)
        for page in record.pages
    )


def _no_usable_translated_pages_error(record: PdfFileRecord) -> str:
    page_errors = [
        str(page.error or "").strip()
        for page in sorted(record.pages, key=lambda item: item.page_number)
        if page.placeholder or page.status in {"placeholder_pending", PDF_OUTPUT_STATE_FAILED}
    ]
    first_error = next((error for error in page_errors if error), "")
    if record.pages and all(getattr(page, "kept_reason", "") for page in record.pages):
        if all(page.kept_reason.startswith("没有设置图像翻译模型") for page in record.pages):
            return "这份文件取不到文字，需要图像翻译，但还没有设置图像翻译模型，没有生成译文。"
        return f"没有一页能按所选方式翻译，没有生成译文。第 1 页：{record.pages[0].kept_reason}。"
    if record.source_type == SOURCE_TYPE_IMAGE:
        message = "图片翻译失败，未生成译图；已保留源图、页面素材和报告。"
    else:
        message = "全部页面生成失败，未生成译文 PDF；已保留源页、失败页素材和报告。"
    if first_error:
        message += f"首个错误：{first_error}"
    return message


_DOCUMENT_KIND_TEXT = {"text": "文字文档", "drawing": "图纸", "scan": "扫描件", "mixed": "图文混合"}


def busy_background_count(page: Any) -> int:
    """扫描页识别后原位覆盖时没盖住的行数（开关 pdf_scan_overlay_fallback）：原文还在，要人看一眼。"""
    return sum(1 for item in page.inplace_review_items if item.get("kind") == "busy_background")


#: 问题清单里原位替换页的几种「N 处……」，按清单里的先后。任务结束时列清单、软件重启后「更新译文」重算这一页
#: 都用这一份：只有这里写着的才会重算，清单里别的条目（比如没按首选方式翻译的说明）原样留着。
_INPLACE_COUNT_PROBLEMS = {
    "untranslated": "处未获得译文，已保留原文，需复核",
    "overflow": "处空间不足，仍写入了译文，需复核",
    "busy_background": "处压在图片、印章、手写或色块边上，保留了原文，需复核",
    "form_field": "处表单里填的内容没有翻译",
}


def inplace_count_problems(untranslated: int, overflow: int, review_items: Iterable[Any]) -> list[str]:
    """一页原位替换的结果该列进问题清单的「N 处……」，一种一条，没有的不列。"""
    kinds = [item.get("kind") for item in review_items]
    counts = {"untranslated": untranslated, "overflow": overflow,
              **{kind: kinds.count(kind) for kind in ("busy_background", "form_field")}}
    return [f"{count} {_INPLACE_COUNT_PROBLEMS[kind]}" for kind, count in counts.items() if count > 0]


def inplace_problem_severity(problem: str) -> str:
    """表单里填的字只是说明，其余几种要复核。"""
    return "info" if problem.endswith(_INPLACE_COUNT_PROBLEMS["form_field"]) else "needs_review"


def is_inplace_count_problem(problem: Any) -> bool:
    count, _, text = str(problem or "").partition(" ")
    return count.isdecimal() and text in _INPLACE_COUNT_PROBLEMS.values()


def record_review_reasons(record: PdfFileRecord) -> list[str]:
    """这份文件为什么要复核，一条一句；空列表就是不用复核。文件、任务的「需复核」状态就看它有没有。"""
    reasons: list[str] = []
    record = open_record(record)

    def pages_line(pages: list[Any], text: str) -> None:
        if pages:
            reasons.append(f"第 {_page_ranges([page.page_number for page in pages])} 页{text}")

    if record.placeholder_page_count:
        reasons.append(f"{record.placeholder_page_count} 页没生成成功，用了失败占位页")
    if record.review_failed_page_count:
        reasons.append(f"{record.review_failed_page_count} 页逐页审核没通过")
    if record.quality_flagged_page_count:
        reasons.append(f"{record.quality_flagged_page_count} 页自动检查发现问题")
    if _record_is_fully_skipped_oversize(record):
        reasons.append(fully_skipped_oversize_message(record))
    elif _record_translated_nothing(record):
        reasons.append(translated_nothing_message(record))
    # 原位替换没成功（出错、自检不过；stopped 只在旧记录里有，现在停止时没轮到的页留空、文件不生成）的页，输出里是原页
    pages_line([page for page in record.pages
                if page.inplace_requested and page.inplace_status in {"kept_original", "stopped"}],
               "原位替换没成功，输出里是原页")
    key_pages = [(page, [item.get("reason") == PROBLEM_LANGUAGE_RETRIED for item in _key_info_items(page)])
                 for page in record.pages]
    pages_line([page for page, retried in key_pages if not all(retried)], "关键信息需核对")
    pages_line([page for page, retried in key_pages if any(retried)], f"有译文{PROBLEM_LANGUAGE_RETRIED}")
    # 接口放弃、没拿到译文的文字（与 CAD「未获得译文」一样要复核）；整份一处都没译成时上面那条已说明
    nothing = _record_translated_nothing(record)
    for page in record.pages:
        if page.inplace_untranslated and not nothing:
            reasons.append(f"第 {page.page_number} 页 {page.inplace_untranslated} 处未获得译文，保留了原文")
        if page.inplace_overflow:
            reasons.append(f"第 {page.page_number} 页 {page.inplace_overflow} 处空间不足，仍写入了译文")
        busy = busy_background_count(page)
        if busy:
            reasons.append(f"第 {page.page_number} 页 {busy} 处压在图片、印章、手写或色块边上，保留了原文")
    for page in record.pages:
        if page.kept_reason:
            reasons.append(f"第 {page.page_number} 页：{page.kept_reason}")
    if record.word_issue_count:
        reasons.append(f"经 Word 重新排版的页有 {record.word_issue_count} 处待复核（保留了原文或疑似漏译）")
    for page in record.pages:
        if route_needs_review(page):
            reasons.append(f"第 {page.page_number} 页：{page.route_note}")
    return reasons


def _kept_by_setting_line(record: PdfFileRecord) -> str:
    """按设置保留的页，写明页码；整份都保留的另有说明（那时一个字都没翻，仍要看）。"""
    pages = [page.page_number for page in record.pages if page.kept_by_setting]
    if not pages or _record_is_fully_skipped_oversize(record):
        return ""
    return f"第 {_page_ranges(pages)} 页按设置原样保留（已开启「跳过 A3 及更大的页面」）"


def comments_lost_line(record: PdfFileRecord) -> str:
    if not record.comments_lost_pages:
        return ""
    return (f"译文 PDF 第 {_page_ranges(record.comments_lost_pages)} 页重新排过版，"
            "原文上的批注（便笺、高亮、图章等）没有带过来，请查看原文件。")


def record_info_lines(record: PdfFileRecord) -> list[str]:
    """写进报告和任务详情的说明：译文能直接用，不算需复核（maple 2027-01-02）。都写明是哪几页。"""
    lines: list[str] = []
    record = open_record(record)
    reshaped = [page.page_number for page in record.pages if page.emergency_ratio_normalized]
    if reshaped:
        lines.append(f"第 {_page_ranges(reshaped)} 页自动修正了页面比例，四周可能多出白边")
    for page in record.pages:
        form = form_field_count(page.inplace_review_items)
        if form and page.inplace_status == "done":
            lines.append(f"第 {page.page_number} 页 {form} 处表单里填的内容没有翻译")
    if kept_line := _kept_by_setting_line(record):
        lines.append(kept_line)
    if comments_line := comments_lost_line(record):
        lines.append(comments_line)
    return lines


def _page_ranges(numbers: list[int]) -> str:
    """[1, 2, 3, 5, 7, 8] → 「1–3、5、7–8」。"""
    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return "、".join(str(low) if low == high else f"{low}–{high}" for low, high in runs)


def _route_summary_lines(record: PdfFileRecord) -> list[str]:
    """按页自动选择：每种方式用在了哪几页。为什么没用首选方式另见下面按原因并起来的几行。"""
    if not record.document_kind or not record.pages:
        return []
    grouped: dict[str, list[int]] = {}
    for page in record.pages:
        grouped.setdefault(page_route_used(page), []).append(page.page_number)
    lines = ["- 每页用的方式："]
    for label in ROUTE_USED_LABELS:
        numbers = grouped.get(label)
        if numbers:
            lines.append(f"  - {label}：{len(numbers)} 页（第 {_page_ranges(numbers)} 页）")
            if label == ROUTE_USED_LABELS[3]:
                listed = [page.page_number for page in record.pages
                          if page.page_number in numbers and getattr(page, "page_text_pairs", 0)]
                if listed:
                    lines.append(f"    - 其中先读字、翻好再画：{len(listed)} 页（第 {_page_ranges(listed)} 页）")
    return lines


def _ocr_patch_review_lines(
    record: PdfFileRecord,
    *,
    image_review_pages: bool | None = None,
) -> list[str]:
    """图像重绘局部定位替换未能自动修好的条目：在页面报告里分开列出真实错误（待复核）与轻度提示（核对提示）。"""
    if image_review_pages is None:
        normalized = _normalize_image_review(getattr(record, "image_review", None))
        show_review_pages = normalized["mode"] == "review_pages" if normalized is not None else True
    else:
        show_review_pages = bool(image_review_pages)
    lines: list[str] = []
    for page in sorted(record.pages, key=lambda item: item.page_number):
        items = getattr(page, "ocr_patch_review_items", None) or []
        if not items:
            continue
        errors = [it for it in items if str(it.get("severity") or "error") != "cosmetic"]
        cosmetics = [it for it in items if str(it.get("severity") or "error") == "cosmetic"]
        if errors:
            error_note = (
                "已在紧随该页的复核页用红框标出「待复核」"
                if show_review_pages
                else "详见输出 PDF 开头的提示页"
            )
            lines.append(f"- 第 {page.page_number} 页待复核数字/单位标记（{len(errors)} 处，{error_note}）：")
            for idx, item in enumerate(errors, 1):
                num_lbl = int(item.get("index") or idx)
                src_val = str(item.get("source_value") or "").strip() or "（未知）"
                printed = str(item.get("printed_value") or "").strip() or "（缺失）"
                reason = str(item.get("reason") or "").strip()
                detail = f"（{reason}）" if reason else ""
                lines.append(f"  - #{num_lbl} 原文「{src_val}」 vs 译图「{printed}」{detail}")
        if cosmetics:
            cosmetic_note = (
                "已在紧随该页的复核页用浅蓝框标出「核对提示」"
                if show_review_pages
                else "详见输出 PDF 开头的提示页"
            )
            lines.append(f"- 第 {page.page_number} 页轻度识别/排版提示（{len(cosmetics)} 处，译文内容正确，{cosmetic_note}）：")
            for idx, item in enumerate(cosmetics, 1):
                num_lbl = int(item.get("index") or idx)
                src_val = str(item.get("source_value") or "").strip() or "（未知）"
                printed = str(item.get("printed_value") or "").strip() or "（缺失）"
                reason = str(item.get("reason") or "").strip()
                detail = f"（{reason}）" if reason else ""
                lines.append(f"  - #{num_lbl} 原文「{src_val}」 vs 译图「{printed}」{detail}")
    return lines


def _checked_page_lines(record: PdfFileRecord) -> list[str]:
    checked = [page.page_number for page in record.pages if page.checked]
    return [f"- 你看过并确认没问题的页：第 {_page_ranges(checked)} 页"] if checked else []


def _route_report_lines(record: PdfFileRecord) -> list[str]:
    """翻译方式（Beta 分支）：文件判断成什么、走了哪条路、没有图像模型而保留的页。"""
    lines: list[str] = []
    if record.document_kind:
        lines.append(f"- 文件类型判断：{_DOCUMENT_KIND_TEXT.get(record.document_kind, record.document_kind)}")
    if record.translated_docx_path:
        lines.append(f"- 另存的 Word：{record.translated_docx_path}")
    lines.extend(_route_summary_lines(record))
    # 没按首选方式翻译的页：同一个原因的页并成一行（「第 1、2 页：……，这一页保留原样」）。经 Word 重新排版
    # 没成功、没通过检查的页也在这里（原因带着），不再另按转 Word 的段一段一段列。
    for field_name in ("route_note", "kept_reason"):
        grouped: dict[str, list[int]] = {}
        for page in sorted(record.pages, key=lambda item: item.page_number):
            reason = str(getattr(page, field_name, "") or "")
            if reason:
                grouped.setdefault(reason, []).append(page.page_number)
        for reason, numbers in grouped.items():
            shown = "、".join(str(number) for number in numbers[:30]) + ("…" if len(numbers) > 30 else "")
            lines.append(f"- 第 {shown} 页：{reason}")
    return lines


def _key_info_items(page: PdfPageRecord) -> list[dict[str, Any]]:
    if page.placeholder or page.kept_reason or page.status == "failed":
        return []
    if page.inplace_status != "done" and (
        page.inplace_status or page.skipped_oversize or page.status not in {"success", "emergency_normalized"}
    ):
        return []
    return [item for item in page.inplace_review_items if item.get("kind") == "key_info"]


def visible_review_items(page: PdfPageRecord) -> list[dict[str, Any]]:
    return _key_info_items(page) + [
        item for item in page.inplace_review_items if item.get("kind") != "key_info"
    ]


def _review_file_key(path: str) -> str:
    """Match the review ledger's path key without importing the higher-level review package."""
    return hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]


def _inplace_report_lines(record: PdfFileRecord) -> list[str]:
    """「原位替换文字（Beta）」的逐页结果：替换了多少处、哪些地方保留了原文。"""
    pages = [page for page in record.pages if getattr(page, "inplace_requested", False)]
    if not pages:
        return []
    done = [page for page in pages if page.inplace_status == "done"]
    untranslated = sum(page.inplace_untranslated for page in pages)
    overflow = sum(getattr(page, "inplace_overflow", 0) for page in pages)
    lines = [
        f"- 原位替换：{len(done)}/{len(pages)} 页已替换，"
        f"共替换 {sum(page.inplace_written for page in done)} 处，"
        f"保留原文 {sum(page.inplace_review for page in done)} 处"
        + (f"，未获得译文 {untranslated} 处（需复核）" if untranslated else "")
        + (f"，空间不足仍写入译文 {overflow} 处（需复核）" if overflow else "")
    ]
    for page in sorted(pages, key=lambda item: item.page_number):
        # 停止时还没轮到的页没有结果
        lines.append(f"  - 第 {page.page_number} 页：{page.inplace_message or page.inplace_status or '未开始'}")
        ordered_items = visible_review_items(page)
        for item in ordered_items[:30]:
            if item.get("kind") == "key_info":
                title = PROBLEM_LANGUAGE_RETRIED if item.get("reason") == PROBLEM_LANGUAGE_RETRIED else "关键信息需核对"
                lines.append(f"    - {title}「{item.get('text', '')}」：{item.get('detail', '')}")
            elif item.get("kind") == "term":
                lines.append(f"    - 需复核「{item.get('text', '')}」：{item.get('detail') or item.get('reason', '')}")
            elif item.get("kind") == "untranslated":
                lines.append(f"    - 未获得译文「{item.get('text', '')}」：保留原文，需复核")
            elif item.get("kind") == "overflow":
                lines.append(f"    - 空间不足仍写入译文「{item.get('text', '')}」：需复核")
            else:
                detail = f"（{item['detail']}）" if item.get("detail") else ""
                lines.append(f"    - 保留原文「{item.get('text', '')}」：{item.get('reason', '')}{detail}")
    return lines


def _finished_page_numbers(record: PdfFileRecord) -> list[int]:
    numbers: list[int] = []
    pending = _stopped_inplace_page_numbers(record)
    for page in record.pages:
        if page.page_number in pending:
            continue
        if (
            page.status in {"success", "emergency_normalized", "placeholder", PDF_PAGE_STATUS_SKIPPED_OVERSIZE}
            # placeholder_pending 的页要排掉：它的 translated_image_path 指着一张
            # 「page_00N_failed.png」，那是占位图**将要**写到的位置，中止时这一步根本没跑，
            # 文件并不存在。不排掉的话报告会把 3 页失败页算成已完成（12/14 而不是 9/14）。
            or (
                page.translated_image_path
                and page.status
                not in {"pending", "failed", "placeholder_pending", PDF_OUTPUT_STATE_FAILED}
            )
        ):
            numbers.append(int(page.page_number))
    return sorted(set(numbers))


def _finished_page_count(record: PdfFileRecord) -> int:
    page_count = max(0, int(record.page_count or 0))
    explicit = max(0, int(record.generated_page_count or 0))
    computed = len(_finished_page_numbers(record))
    if record.translated_pdf_path and page_count and not max(explicit, computed):
        return page_count
    finished = max(explicit, computed)
    return min(page_count, finished) if page_count else finished


def _last_contiguous_finished_page(record: PdfFileRecord) -> int:
    page_count = max(0, int(record.page_count or 0))
    numbers = set(_finished_page_numbers(record))
    if record.translated_pdf_path and page_count and not numbers:
        return page_count
    current = 0
    for page_number in range(1, page_count + 1):
        if page_number not in numbers:
            break
        current = page_number
    return current


def _page_progress_label(record: PdfFileRecord) -> str:
    page_count = max(0, int(record.page_count or 0))
    finished = _finished_page_count(record)
    return f"{finished}/{page_count}" if page_count else str(finished)


def _kept_by_setting_lines(record: PdfFileRecord) -> list[str]:
    """按设置原样保留的页各是什么原因：同一原因的页合成一行。"""
    groups: dict[str, list[int]] = {}
    for page in sorted(record.pages, key=lambda item: item.page_number):
        reason = getattr(page, "kept_by_setting", "")
        if reason and _page_copied_from_source(page):
            groups.setdefault(reason, []).append(page.page_number)
    return [f"  - 第 {'、'.join(str(number) for number in numbers)} 页：{reason}"
            for reason, numbers in groups.items()]


def _real_generated_page_count(record: PdfFileRecord) -> int:
    """真正生成了译图的页数。

    「跑完的页」（_finished_page_count）里混着占位页和整页跳过的 A3+ 页——它们确实各自
    留下了一张图，但都不是译文。界面上「已生成 N / M 页」这句话早就是扣掉占位页之后的数
    （见 workspace.ts 的 pdf 进度徽标），报告和任务中心也得按同一个口径说，否则又会出现
    「已生成页面 14/14」和「失败占位页 2」并排的自相矛盾。
    """
    finished = _finished_page_count(record)
    pending = _stopped_inplace_page_numbers(record)
    # 原页照搬的页（按设定保留、没有图像模型、原位替换没成功）都不是译文；空白页没有要翻的
    # 内容，原样放进去就是做完了（ICAO 132 页里 11 页空白，报告写成「已生成页面 120/132」）
    copied = sum(1 for page in record.pages if page.skipped_oversize and page.inplace_status != "done"
                 and not page.blank_page and page.page_number not in pending
                 and getattr(page, "word_status", "") != "done" and getattr(page, "babeldoc_status", "") != "done")
    not_translated = max(0, int(record.placeholder_page_count or 0)) + max(
        copied, max(0, int(record.skipped_oversize_page_count or 0))
    )
    return max(0, finished - not_translated)


def _generated_progress_label(record: PdfFileRecord) -> str:
    page_count = max(0, int(record.page_count or 0))
    generated = _real_generated_page_count(record)
    return f"{generated}/{page_count}" if page_count else str(generated)


def _unstarted_page_count(record: PdfFileRecord) -> int:
    """从未开始处理的页数：中止时没轮到的那几页，连页记录都还没建。

    以页记录条数为准，但不能只看它：合成成功的文件可以只留下产物路径而不留页记录
    （历史清单、测试替身都是这样），那种情况下已生成页数才是真正处理过的页数。
    """
    page_count = max(0, int(record.page_count or 0))
    if not page_count:
        return 0
    # 停止时还没轮到原位替换的页有页记录，但一页都没翻：也是「未开始」
    touched = max(len(record.pages) - len(_stopped_inplace_page_numbers(record)), _finished_page_count(record))
    return max(0, page_count - touched)


def _last_finished_page_label(record: PdfFileRecord) -> str:
    page_count = max(0, int(record.page_count or 0))
    last_page = _last_contiguous_finished_page(record)
    if not last_page:
        return "尚未处理任何页面"
    if page_count and last_page >= page_count:
        return "全部页面"
    return f"第 {last_page} 页"


def _summary_to_manifest(summary: PdfTaskSummary) -> dict[str, Any]:
    payload = asdict(summary)
    # previous_page_state 是「换回上一版」的进程内快照（页尺寸、结论等运行期字段），
    # 只在换回流程里读写，清单没有它的读者；写出去等于把内部字段升格成对外格式，
    # 以后一改就背兼容包袱。previous_image_path 保留——它回答「这一页有没有上一版
    # 可换」，排查清单时用得上。
    for file_payload in payload.get("files") or []:
        for page_payload in file_payload.get("pages") or []:
            page_payload.pop("previous_page_state", None)
    payload["route"] = "pdf_image_layout_translation"
    payload["render_dpi"] = PDF_RENDER_DPI_DEFAULT
    payload["image_format"] = "png"
    payload["terminal_reason"] = _summary_terminal_reason(summary)
    payload["terminal_reason_label"] = _summary_terminal_reason_label(summary)
    payload["completed_pdf_file_count"] = _completed_pdf_file_count(summary)
    payload["unfinished_pdf_file_count"] = _unfinished_pdf_file_count(summary)
    payload["completed_image_file_count"] = _completed_image_file_count(summary)
    payload["unfinished_image_file_count"] = _unfinished_image_file_count(summary)
    return payload


def _summary_to_report(
    summary: PdfTaskSummary,
    material_root: str | Path | None = None,
    *,
    image_review_pages: bool | None = None,
) -> str:
    """``material_root`` is where ``_pdf_pages`` really lives: the task's process
    folder for app-managed runs, not the delivery folder the user opens."""
    material_dir = Path(material_root) if material_root is not None else Path(summary.output_dir)
    lines = [
        "# PDF 翻译报告",
        "",
        f"- 状态：{_pdf_status_label(summary.status)}",
        f"- 结束原因：{_summary_terminal_reason_label(summary)}",
        f"- 目标语言：{summary.target_lang_label}",
        f"- 输出目录：{summary.output_dir}",
        f"- 文件数：{summary.file_count}",
        f"- 总页数：{summary.total_page_count}",
        f"- 已完成 PDF 文件：{_completed_pdf_file_count(summary)}",
        f"- 未完成 PDF 文件：{_unfinished_pdf_file_count(summary)}",
        f"- 已完成图片文件：{_completed_image_file_count(summary)}",
        f"- 未完成图片文件：{_unfinished_image_file_count(summary)}",
        f"- 已生成高清 PDF：{summary.generated_pdf_count}",
        f"- 已生成压缩 PDF：{summary.compressed_pdf_count}",
        f"- 已生成译图：{summary.generated_image_count}",
        *([f"- 另存了 Word 的文件：{summary.generated_docx_count}"] if summary.generated_docx_count else []),
        f"- 压缩输出：{'开启' if summary.compressed_pdf_enabled else '关闭'}",
        f"- 失败占位页：{summary.placeholder_page_count}",
        f"- 按设置原样保留的页（未翻译）：{summary.skipped_oversize_page_count}",
        f"- 自动修正比例的页：{summary.emergency_ratio_normalized_count}",
        f"- 重试次数：{summary.retry_count}",
        *([f"- 审核档位：{review_level_label(summary.review_level)}"] if summary.review_level else []),
        f"- 逐页审核：{'开启' if summary.review_enabled else '关闭'}",
        *([f"- 审核中途停止：{summary.review_switched_off}"] if summary.review_switched_off else []),
        f"- 审核通过页：{summary.review_passed_page_count}",
        f"- 审核修复页：{summary.review_repaired_page_count}",
        f"- 审核未通过页：{summary.review_failed_page_count}",
        f"- 审核重试次数：{summary.review_retry_count}",
        f"- 审核轻微建议：{summary.review_minor_suggestion_count}",
        f"- 因模型繁忙而降速的次数：{summary.rate_limit_reduction_count}",
        f"- 保留部分素材：{'是' if summary.partial_artifacts_available else '否'}",
        f"- 页面素材目录：{material_dir / PDF_PAGES_ROOT}",
        "",
        "## 文件明细",
        "",
    ]
    for file_record in summary.files:
        material_paths = _pdf_file_material_paths(summary, file_record, material_dir)
        if image_review_pages is not None:
            record_review_pages = bool(image_review_pages)
        else:
            normalized_review = _normalize_image_review(getattr(file_record, "image_review", None))
            if normalized_review is not None:
                record_review_pages = normalized_review["mode"] == "review_pages"
            else:
                record_review_pages = bool(getattr(summary, "image_review_pages", True))
        lines.extend(
            [
                f"### {file_record.name}",
                "",
                f"- 状态：{_pdf_file_status_label(file_record)}",
                *_review_reason_lines(file_record),
                f"- 类型：{'图片' if file_record.source_type == SOURCE_TYPE_IMAGE else 'PDF'}",
                f"- 源{'图片' if file_record.source_type == SOURCE_TYPE_IMAGE else 'PDF'}：{file_record.source_path}",
                f"- 高清 PDF：{_pdf_artifact_label(file_record.translated_pdf_path, file_record)}",
                f"- 压缩 PDF：{_pdf_artifact_label(file_record.compressed_pdf_path, file_record)}",
                f"- 双语对照 PDF：{_pdf_artifact_label(file_record.bilingual_pdf_path, file_record)}",
                *(f"- {note}" for note in file_record.bilingual_notes),
                f"- 译图：{_pdf_artifact_label(file_record.translated_image_path, file_record)}",
                f"- 模型输出格式：{file_record.translated_image_format or '未生成'}",
                f"- 源文件体积：{_format_file_size(file_record.source_pdf_size_bytes)}",
                f"- 高清版体积：{_format_file_size(file_record.high_quality_pdf_size_bytes)}",
                f"- 压缩版体积：{_format_file_size(file_record.compressed_pdf_size_bytes)}",
                f"- 页数：{file_record.page_count}",
                # 「页面完成进度」在中止的报告里被读成了「已提交」（实测写 12/14，界面同时
                # 写着 9/14）。改成三行说清楚：真正生成了译文的页、跑到哪一页、一页都没轮到
                # 的页——它们和「失败占位页」「大幅面页」相加正好是总页数。
                f"- 已生成页面：{_generated_progress_label(file_record)}",
                f"- 已连续处理到页码：{_last_finished_page_label(file_record)}",
                f"- 未开始页面：{_unstarted_page_count(file_record)}",
                f"- 源{'图片' if file_record.source_type == SOURCE_TYPE_IMAGE else '页'}素材：{material_paths['source_pages']}",
                f"- 译后{'图片' if file_record.source_type == SOURCE_TYPE_IMAGE else '页'}素材：{material_paths['translated_pages']}",
                f"- 失败占位页：{file_record.placeholder_page_count}",
                f"- 按设置原样保留：本文件 {file_record.skipped_oversize_page_count} 页未翻译、原样保留；"
                f"{max(0, file_record.page_count - file_record.skipped_oversize_page_count)} 页参与翻译",
                *_kept_by_setting_lines(file_record),
                *_inplace_report_lines(open_record(file_record)),
                *_ocr_patch_review_lines(open_record(file_record), image_review_pages=record_review_pages),
                *_checked_page_lines(file_record),
                *_route_report_lines(file_record),
                f"- 自动修正比例的页：{file_record.emergency_ratio_normalized_count}",
                f"- 自动检查发现问题、待复核的页：{file_record.quality_flagged_page_count}",
                f"- 补白边保持比例的页：{file_record.ratio_letterboxed_page_count}",
                f"- 因页面过大降低清晰度的页：{file_record.render_downscaled_page_count}",
                f"- 逐页审核：{'开启' if file_record.review_enabled else '关闭'}",
                f"- 审核通过页：{file_record.review_passed_page_count}",
                f"- 审核修复页：{file_record.review_repaired_page_count}",
                f"- 审核未通过页：{file_record.review_failed_page_count}",
                f"- 审核轻微建议：{file_record.review_minor_suggestion_count}",
            ]
        )
        if unchecked := unchecked_pages(file_record.pages):
            lines.append(f"- 未审核的页，请自己对照看一眼：{'、'.join(str(page.page_number) for page in unchecked)}")
        if summary.review_enabled or file_record.review_enabled:
            lines.append(f"- 审核候选图：{material_paths['review_candidates']}")
        if file_record.error:
            lines.append(f"- 错误：{file_record.error}")
        if file_record.compression_error:
            lines.append(f"- 压缩提示：{file_record.compression_error}")
        review_pages = [
            page
            for page in open_record(file_record).pages
            if page.placeholder
            or page.emergency_ratio_normalized
            or page.error
            or page.quality_flags
            or page.review_issues
            or page.review_minor_suggestions
        ]
        if review_pages:
            lines.extend(["", "| 页码 | 状态 | 审核 | 失败页编号 | 摘要 | 原始页图像 | 译后页图像 |", "| --- | --- | --- | --- | --- | --- | --- |"])
            for page in review_pages:
                review_note = _pdf_review_status_label(page.review_status)
                if page.review_minor_suggestions:
                    review_note += "；轻微建议：" + "；".join(page.review_minor_suggestions[:2])
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            str(page.page_number),
                            _page_status_text(page),
                            _escape_table(review_note),
                            page.failure_ordinal,
                            _escape_table(
                                page.error
                                or page.quality_message
                                or _page_review_issue_text(page)
                            ),
                            _escape_table(page.source_image_path),
                            _escape_table(page.translated_image_path),
                        ]
                    )
                    + " |"
                )
        lines.append("")
    return "\n".join(lines)


def _escape_table(value: str) -> str:
    return str(value or "").replace("|", "\\|").replace("\n", " ")


def _page_review_issue_text(page: PdfPageRecord) -> str:
    issues = []
    for issue in page.review_issues[:3]:
        if isinstance(issue, dict):
            parts = [
                str(issue.get("location") or "").strip(),
                str(issue.get("problem") or "").strip(),
                str(issue.get("suggestion") or "").strip(),
            ]
            issues.append("；".join(part for part in parts if part))
    return " / ".join(issue for issue in issues if issue)


def _review_reason_lines(record: PdfFileRecord) -> list[str]:
    """文件状态是「需复核」时紧跟着写为什么：以前只写了「待复核的页：0」，看不出哪里要复核。"""
    reasons, notes = record_review_reasons(record), record_info_lines(record)
    return [
        *(["- 需要复核的原因：", *(f"  - {reason}" for reason in reasons)] if reasons else []),
        *(["- 说明（不用复核）：", *(f"  - {note}" for note in notes)] if notes else []),
    ]


def _normalize_image_review(raw: Any) -> dict[str, Any] | None:
    """规范化图像翻译复核页 / 提示页结果字段；无效或无页码时返回 None。"""
    if not isinstance(raw, dict):
        return None
    mode = raw.get("mode")
    if mode not in {"review_pages", "notice_page"}:
        return None
    raw_pages = raw.get("source_pages")
    if not isinstance(raw_pages, (list, tuple)):
        return None
    pages = sorted({
        int(p) for p in raw_pages
        if not isinstance(p, bool) and isinstance(p, int) and p > 0
    })
    if not pages:
        return None
    return {"mode": mode, "source_pages": pages}


def _task_image_review(file_records: list[PdfFileRecord]) -> dict[str, Any]:
    """汇总整次 PDF 任务的 image_review 字段，供任务完成提示与任务中心横幅展示。"""
    mode = ""
    pages: set[int] = set()
    for record in file_records:
        normalized = _normalize_image_review(getattr(record, "image_review", None))
        if normalized is None:
            continue
        if not mode:
            mode = str(normalized["mode"])
        pages.update(normalized["source_pages"])
    if not mode or not pages:
        return {}
    return {"mode": mode, "source_pages": sorted(pages)}


def _file_record_to_result(record: PdfFileRecord) -> dict[str, Any]:
    fully_skipped = _record_is_fully_skipped_oversize(record)
    # 全部页面都被大幅面跳过（或因别的原因全是原页）时产物只是源文件副本：文件
    # 确实生成了，但翻译一个字都没有，所以这里不能算 success。
    untranslated = fully_skipped or _record_translated_nothing(record)
    success = bool(
        record.translated_docx_path or record.translated_pdf_path or record.translated_image_path
    ) and not untranslated
    detail_parts = []
    if record.translated_docx_path:
        detail_parts.append("另存了一份 Word")
    kept_pages = sum(1 for page in record.pages if getattr(page, "kept_reason", ""))
    if kept_pages:
        detail_parts.append(f"{kept_pages} 页没能按所选方式翻译，保留原样，原因见任务报告")
    pending = _stopped_inplace_page_numbers(record)
    rerouted = [page for page in record.pages if getattr(page, "route_note", "")
                and not str(getattr(page, "route_note", "")).startswith(SCREENSHOT_INPLACE_NOTE)
                and page.page_number not in pending]
    to_inplace = sum(1 for page in rerouted if getattr(page, "inplace_requested", False))
    # 段落重排没用上、改转 Word 的页（没装组件、没通过逐页检查）
    to_word = sum(1 for page in rerouted if getattr(page, "word_requested", False)
                  and not getattr(page, "inplace_requested", False))
    if to_word:
        detail_parts.append(f"{to_word} 页改经 Word 重新排版，原因见任务报告")
    if to_inplace:
        detail_parts.append(f"{to_inplace} 页改用原位替换，原因见任务报告")
    # 几种方式都没通过检查、用了问题最少的段落重排结果的页（core/pdf_route_pick.py）
    to_reflow = sum(1 for page in rerouted if getattr(page, "babeldoc_status", "") == "done"
                    and not getattr(page, "word_requested", False) and not getattr(page, "inplace_requested", False))
    if to_reflow:
        detail_parts.append(f"{to_reflow} 页几种方式都没通过检查，用了问题最少的重新排版结果，原因见任务报告")
    if len(rerouted) - to_inplace - to_word - to_reflow:
        detail_parts.append(f"{len(rerouted) - to_inplace - to_word - to_reflow} 页改用图像翻译，原因见任务报告")
    if fully_skipped:
        detail_parts.append("全部页面因幅面过大被跳过，未翻译")
    elif untranslated:
        detail_parts.append("没有翻译任何内容，原因见任务报告")
    if record.quality_flagged_page_count:
        detail_parts.append(f"{record.quality_flagged_page_count} 页自动检查发现问题，待复核")
    detail_parts.extend(record_info_lines(record))
    if record.compression_error:
        detail_parts.append("压缩版生成失败")
    result: dict[str, Any] = {
        "file_id": record.file_id or file_progress_id(record.source_path),
        "name": record.name,
        "source_type": record.source_type,
        "success": success,
        "status": record.status,
        "detail": "，".join(detail_parts),
        "error": (
            record.error
            or (fully_skipped_oversize_message(record) if fully_skipped else "")
            or (translated_nothing_message(record) if untranslated else "")
        ),
        "all_pages_skipped_oversize": fully_skipped,
        "untranslated": untranslated,
        "quality_flagged_page_count": record.quality_flagged_page_count,
        "ratio_letterboxed_page_count": record.ratio_letterboxed_page_count,
        "render_downscaled_page_count": record.render_downscaled_page_count,
        "output": record.translated_pdf_path or record.translated_image_path or record.translated_docx_path,
        "output_format": "image" if record.translated_image_path else "pdf",
        "word_output": record.translated_docx_path,
        "document_kind": record.document_kind,
        "compressed_output": record.compressed_pdf_path,
        "bilingual_output": record.bilingual_pdf_path,
        "translated_image_path": record.translated_image_path,
        "translated_image_format": record.translated_image_format,
        "page_count": record.page_count,
        "placeholder_page_count": record.placeholder_page_count,
        "skipped_oversize_page_count": record.skipped_oversize_page_count,
        "emergency_ratio_normalized_count": record.emergency_ratio_normalized_count,
        "review_enabled": record.review_enabled,
        "not_checked_page_count": len(unchecked_pages(record.pages)),
        "reviewed_page_count": record.reviewed_page_count,
        "review_passed_page_count": record.review_passed_page_count,
        "review_repaired_page_count": record.review_repaired_page_count,
        "review_failed_page_count": record.review_failed_page_count,
        "suspect_adopted_page_count": record.suspect_adopted_page_count,
        "review_retry_count": record.review_retry_count,
        "review_minor_suggestion_count": record.review_minor_suggestion_count,
        "high_quality_pdf_size_bytes": record.high_quality_pdf_size_bytes,
        "compressed_pdf_size_bytes": record.compressed_pdf_size_bytes,
    }
    image_review = _normalize_image_review(getattr(record, "image_review", None))
    if image_review is not None:
        result["image_review"] = image_review
    return result


def _done_kpi(summary: PdfTaskSummary) -> dict[str, Any]:
    """任务中心那排指标格的数据源。

    PDF 以前一个字段都不给，任务中心的 PDF 指标表因此整段是死代码：跑完点进详情，
    页数、失败占位、审核未通过全都不显示。键名对齐 ui/src/views/tasks.ts 的 PDF 回退表。

    没发生的事不占格子：没有疑点页就不报「有疑点仍采用 0」，没出译图就不报「译图 0」——
    一排零会让人以为哪里出了问题。

    跟占位页并列的那格给的是 suspect_adopted_page_count，不是 review_failed_page_count：
    审核没通过的页有一半是直接退回失败占位页的，两个数并列会让同一页在两个格子里各数一次。
    """
    kpi: dict[str, Any] = {
        "file_count": summary.file_count,
        "total_page_count": summary.total_page_count,
        "generated_pdf_count": summary.generated_pdf_count,
        "placeholder_page_count": summary.placeholder_page_count,
    }
    # 中止和失败的任务，「高清 PDF 0 / 失败占位 0」几乎等于什么都没说：工作区那一屏明写着
    # 「已生成 9 / 14 页」，任务中心得给得出同一个数，否则同一份任务两屏两种说法。跑完的
    # 任务不出这两格——那时已生成页数就是总页数，多一格只是占地方。
    if summary.stopped or summary.status == PDF_OUTPUT_STATE_FAILED:
        kpi["generated_page_count"] = summary.generated_page_count
        if summary.unstarted_page_count:
            kpi["unstarted_page_count"] = summary.unstarted_page_count
    if summary.generated_image_count:
        kpi["generated_image_count"] = summary.generated_image_count
    if summary.generated_docx_count:
        kpi["generated_docx_count"] = summary.generated_docx_count
    if summary.suspect_adopted_page_count:
        kpi["suspect_adopted_page_count"] = summary.suspect_adopted_page_count
    if summary.skipped_oversize_page_count:
        kpi["skipped_oversize_page_count"] = summary.skipped_oversize_page_count
    return kpi


def _summary_issues(file_records: list[PdfFileRecord]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for file_record in map(open_record, file_records):
        first_issue = len(issues)
        if file_record.word_issue_count:
            issues.append(
                {
                    "file": file_record.name,
                    "location_label": "整份文件",
                    "severity": "needs_review",
                    "problem": f"重新排版后有 {file_record.word_issue_count} 处需要复核（保留了原文或疑似漏译），详见 Word 的质量报告。",
                    "status": "重新排版",
                    "source_image_path": file_record.source_path,
                    "translated_image_path": "",
                }
            )
        for page in file_record.pages:
            if page.kept_reason:
                issues.append(
                    {
                        "file": file_record.name,
                        "location_label": f"第 {page.page_number} 页",
                        "severity": "needs_review",
                        "problem": page.kept_reason,
                        "status": "保留原样",
                        "source_image_path": file_record.source_path,
                        "translated_image_path": "",
                    }
                )
        if not _record_translated_nothing(file_record):
            # 原位替换的页里接口放弃、没拿到译文的文字（与 CAD「未获得译文」一样计入需复核）。
            # 整份文件一处都没译成时由下面「未翻译任何内容」那条说明，不再逐页重复。
            for page in file_record.pages:
                if page.inplace_untranslated:
                    issues.append(
                        {
                            "file": file_record.name,
                            "location_label": f"第 {page.page_number} 页",
                            "severity": "needs_review",
                            "problem": inplace_count_problems(page.inplace_untranslated, 0, ())[0],
                            "status": "原位替换",
                            "source_image_path": file_record.source_path,
                            "translated_image_path": "",
                        }
                    )
        # 要复核、以前复核表里却没有一行的几种页：几种方式都没过检查用了问题最少的、原位替换没成功、
        # 空间不足仍写入译文。状态写着「需复核」，表里得找得到是哪一页。
        for page in file_record.pages:
            for item in _key_info_items(page):
                issues.append({
                    "file": file_record.name,
                    "file_key": _review_file_key(file_record.source_path),
                    "location_label": (
                        "图片文件" if file_record.source_type == SOURCE_TYPE_IMAGE else f"第 {page.page_number} 页"
                    ),
                    "severity": "needs_review",
                    "problem": item["reason"],
                    "detail": item["detail"],
                    "kind": "key_info",
                    "excerpt": item["text"],
                    "box_px": item.get("box_px"),
                    "page": page.page_number,
                    "row_id": str(item.get("row_id") or ""),
                    "status": page_route_used(page),
                    "source_image_path": page.source_image_path,
                    "translated_image_path": page.translated_image_path,
                })
            rows: list[tuple[str, str]] = []
            if route_needs_review(page):
                rows.append((page.route_note, page_route_used(page)))
            if page.inplace_requested and page.inplace_status in {"kept_original", "stopped"}:
                rows.append((page.inplace_message or "原位替换没成功，输出里是原页", "原位替换没成功"))
            # 未获得译文的上面列过了；这一页没替换成时，表单的字和整页一起保留，不单列
            rows += [(problem, "原位替换") for problem in inplace_count_problems(
                0, page.inplace_overflow,
                [item for item in page.inplace_review_items
                 if page.inplace_status == "done" or item.get("kind") != "form_field"])]
            if page.emergency_ratio_normalized:
                rows.append(("自动修正了页面比例，四周可能多出白边", "已自动修正页面比例"))
            for problem, status in rows:
                issues.append(
                    {
                        "file": file_record.name,
                        "location_label": f"第 {page.page_number} 页",
                        "severity": "info" if status == "已自动修正页面比例" else inplace_problem_severity(problem),
                        "problem": problem,
                        "status": status,
                        "source_image_path": file_record.source_path,
                        "translated_image_path": "",
                    }
                )
        for line in filter(None, (_kept_by_setting_line(file_record), comments_lost_line(file_record))):
            issues.append({
                "file": file_record.name,
                "location_label": "整份文件",
                "severity": "info",
                "problem": line,
                "status": "只是说明，译文可以直接用",
                "source_image_path": file_record.source_path,
                "translated_image_path": "",
            })
        if _record_is_fully_skipped_oversize(file_record):
            issues.append(
                {
                    "file": file_record.name,
                    "location_label": "整份文件",
                    "severity": "needs_review",
                    "problem": fully_skipped_oversize_message(file_record),
                    "status": "全部页面因幅面过大跳过，未翻译",
                    "source_image_path": file_record.source_path,
                    "translated_image_path": "",
                }
            )
        elif _record_translated_nothing(file_record):
            issues.append(
                {
                    "file": file_record.name,
                    "location_label": "整份文件",
                    "severity": "needs_review",
                    "problem": translated_nothing_message(file_record),
                    "status": "未翻译任何内容",
                    "source_image_path": file_record.source_path,
                    "translated_image_path": "",
                }
            )
        for page in file_record.pages:
            visible_quality_flags = [flag for flag in page.quality_flags if flag != "key_info"]
            if not (
                page.placeholder
                or page.error
                or visible_quality_flags
                or page.review_status == "failed"
            ):
                continue
            issues.append(
                {
                    "file": file_record.name,
                    "location_label": (
                        "图片文件"
                        if file_record.source_type == SOURCE_TYPE_IMAGE
                        else f"第 {page.page_number} 页"
                    ),
                    "severity": "needs_review",
                    "problem": (
                        page.error
                        or page.quality_message
                        or _page_review_issue_text(page)
                        or _page_status_text(page)
                    ),
                    "status": (
                        "审核未通过，占位待人工复核"
                        if page.review_status == "failed"
                        else "失败占位页"
                        if page.placeholder
                        else "自动检查发现问题，待复核"
                        if visible_quality_flags
                        else _page_status_text(page)
                    ),
                    "source_image_path": page.source_image_path,
                    "translated_image_path": page.translated_image_path,
                }
            )
        file_issues = issues[first_issue:]
        if file_issues and is_enabled(PAGE_KEY_INFO):
            # Page image paths cannot distinguish source PDFs with the same name.
            key = _review_file_key(file_record.source_path)
            for issue in file_issues:
                issue["file_key"] = key
        _attach_page_positions(file_issues, file_record)
    return issues


summary_issues = _summary_issues  # the same list for the text rewrite of a task that is not loaded

_PAGE_LABEL_RE = re.compile(r"^第 (\d+) 页$")


def _attach_page_positions(issues: list[dict[str, Any]], file_record: PdfFileRecord) -> None:
    """复核表「位置」第二行：这一页在哪一章（PDF 书签，core/pdf_review_positions.py）。只是显示。
    ``issues`` 只给这份文件自己的那几条：两份同名文件（不同文件夹）不会互相借书签。"""
    if file_record.source_type == SOURCE_TYPE_IMAGE:
        return
    for issue in issues:
        if issue.get("position"):
            continue
        match = _PAGE_LABEL_RE.match(str(issue.get("location_label") or ""))
        if match is None:
            continue
        position = page_position(file_record.source_path, int(match.group(1)))
        if position:
            issue["position"] = position
