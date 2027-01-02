"""PDF image-layout translation pipeline and output package helpers."""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import math
import os
import queue
import re
import shutil
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator  # noqa: F401
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import Any

from loguru import logger
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat

from config import (
    DEFAULT_OUTPUT_MODE,
    PDF_A4_LONG_EDGE_PT,
    PDF_A4_SHORT_EDGE_PT,
    PDF_ASPECT_RATIO_TOLERANCE,
    PDF_COMPRESSED_JPEG_QUALITY_DEFAULT,
    PDF_COMPRESSED_MAX_LONG_EDGE_PX,
    PDF_OVERSIZED_PAGE_EDGE_FACTOR,
    PDF_PAGE_CONCURRENCY_DEFAULT,
    PDF_PAGE_CONCURRENCY_SAFETY_CAP,
    PDF_PAGE_RENDER_AHEAD_COUNT,
    PDF_PAGE_RETRY_ATTEMPTS_DEFAULT,
    PDF_RENDER_DPI_DEFAULT,
    SUPPORTED_SOURCE_LANGS,
    normalize_cloud_base_url,
)
from core.prompt_cache import carry_meter
from core import bilingual_writer
from core.safe_filename import clean_filename_fragment
from core.staged_output import staged_output
from core.output_dir_names import is_generated_output_dir_name, is_under_generated_output_dir
from core.formats.pdf.pdf_page_content_scale import content_scale, is_content_shrunk
from core.formats.pdf.deep_gray import to_8bit_gray
from core.source_layout import SourceLayout
from core.local_endpoint import runtime_mode, switchable_connections as switchable_connections
from core.output_metadata import (
    build_translation_metadata,
    is_translation_output,
    metadata_parameters,
    write_translation_metadata,
)
from core.runner_base import BaseTaskRunner
from core.output_name_translation import translate_output_stem
from core.file_progress import FileProgressReporter
from core.phase_progress import PhaseProgress
from core.request_log import PDF_PAGE_WAIT_TEMPLATE, WAIT_LOG_SECONDS, BatchRequestLog, RequestWaitNotice
from core.request_progress import (
    BATCH_EVENT_DONE,
    BATCH_EVENT_PLAN,
    BATCH_EVENT_SENT,  # noqa: F401
    BatchRequestEvent,
    InFlightRequestTracker,
)
from core.api_concurrency_control import handle_api_concurrency_limit  # noqa: F401
from core.concurrent_calls import wait_result
from core.api_scheduler import (
    API_REQUEST_CATEGORY_RECOVERY,  # noqa: F401
    ApiSchedulerAcquireCancelled,  # noqa: F401
    WeightedApiScheduler,
)
from core.image_generation import (
    IMAGE_MODEL_ADVICE,  # noqa: F401
    ImageGenerationClient,
    ImageModelUnavailableError,
    OpenAICompatibleImageGenerationClient,
    image_generation_method,  # noqa: F401
    is_model_unavailable_error,  # noqa: F401
    pdf_page_ratio_tolerance,  # noqa: F401
)
from core.image_input_check import (
    IMAGE_INPUT_NO,  # noqa: F401
    IMAGE_INPUT_NO_MESSAGE,  # noqa: F401
    ImageInputGuard,
    image_model_refused_page,
    looks_like_no_image_input,  # noqa: F401
    save_image_input_verdict,  # noqa: F401
    save_role_availability,  # noqa: F401
)
from core.language_registry import get_supported_languages, get_target_lang_description, get_target_lang_display  # noqa: F401
from core.machine_load import parallel_pages
from core.model_roles import (
    ROLE_IMAGE,
    ROLE_PDF_REVIEW,
    image_model_signature,
    pdf_review_model_signature,
    provider_supports_capability,
    unsupported_capability_message,
    record_model_role_availability,
    resolve_effective_model_config,
    save_model_role_availability,
)
from core.surface_rate import (
    resolve_pdf_page_concurrency,
    resolve_pdf_page_concurrency_start,
    resolve_pdf_page_workers,
    resolve_pdf_review_concurrency,
    resolve_pdf_review_concurrency_start,
)
from core.image_generation import exception_text
from core.user_facing_errors import QUOTA_EXHAUSTED_SENTENCE, is_quota_problem
from core.formats.pdf.pdf_review_levels import LEVEL_OFF
from core.formats.pdf.pdf_review import (
    OpenAICompatiblePdfReviewClient,
    PdfPageReviewClient,
    PdfReviewIssue,  # noqa: F401
    PdfPageReviewResult,
    PdfReviewModelUnavailableError,
    image_input_availability_message,  # noqa: F401
)
from core.task_logger import TaskLogger, redact_absolute_paths
from core.task_runner import (
    DoneMsg,
    ErrorMsg,
    LogMsg,
    PdfPageRecoveryStatusMsg,
    PdfReviewStatusMsg,
    ProgressMsg,
    StatusMsg,
    StoppedMsg,
    user_facing_reason,
)
from core.process_artifacts import ProcessArtifacts, find_process_dirs
from settings import AppSettings, provider_key_overrides  # noqa: F401
from core.parse_cache import task_scope
from core.formats.pdf.pdf_output_publish import publish_pdf_set
from core.output_guard import DeliveredOutputs, replace_output
from core.formats.pdf import pdf_component
from core.formats.pdf.pdf_incomplete_page import write_untranslated_page
from core.formats.pdf.pdf_annot_overlay import NAVIGATION_FAILED_NOTE, AnnotationGaps, drawn_pages, pages_with_comments
from core.formats.pdf.pdf_bilingual import BILINGUAL_VARIANT_LABEL, bilingual_page_pairs, build_side_by_side_pdf
from core.formats.pdf.pdf_navigation import Placement, carry, segment_placements
from core.formats.pdf.pdf_bookmark_titles import PdfBookmarkTitlesMixin
from core.formats.pdf.pdf_layers import (
    OLD_LAYERS_WARNING,
    has_layers,
    is_marked,
    layer_states,
    marked_source,
    prepare_source,
    restore_file,
    restore_then,
    same_name_warning,
    visible_text_lines,
)
from core.formats.pdf.pdf_parse_cache import render_page_png
from core.formats.pdf.pdf_shared_objects import merge_identical_objects
from core.formats.pdf.pdf_unseen_text import lines_without_unseen

# 数据模型与结果整理已拆到独立模块，这里原样再导出，保持旧的导入路径可用。
from core.formats.pdf.pdf_routes import (
    KIND_BLANK,
    KIND_DRAWING,
    KIND_MIXED,
    KIND_SCAN,
    KIND_TEXT,
    INPLACE_TARGET_UNSUPPORTED,
    ROUTE_BABELDOC,
    ROUTE_IMAGE,
    ROUTE_INPLACE,
    ROUTE_SKIP,
    ROUTE_WORD,
    classify_document,
    PageKind,  # noqa: F401
    exceeds_word_page,
    fallback_route,
    inplace_target_supported,
    kept_by_setting_reason,
    needs_ocr,  # noqa: F401
    page_route,
    scan_overlay_page,
)
from core.formats.pdf.pdf_image_number_guard import (  # noqa: F401
    PDF_QC_INVENTED_TEXT,
    PDF_QC_NUMBER_MISMATCH,
    PDF_QC_UNIT_MISMATCH,
)
from core.formats.pdf.pdf_models import (  # noqa: F401
    SCREENSHOT_INPLACE_NOTE,
    PdfPageActionError,
    SOURCE_TYPE_PDF,
    SOURCE_TYPE_IMAGE,
    SUPPORTED_PDF_SUFFIXES,
    SUPPORTED_IMAGE_SUFFIXES,
    UNSUPPORTED_IMAGE_SUFFIXES,
    SKIP_KIND_IMAGES_DISABLED,
    STOP_WAIT_STATUS_REFRESH_SECONDS,
    IMAGES_DISABLED_SKIP_REASON,
    PDF_PAGES_ROOT,
    SOURCE_PAGES_DIRNAME,
    TRANSLATED_PAGES_DIRNAME,
    REVIEW_CANDIDATES_DIRNAME,
    PDF_REPORT_FILENAME,
    PDF_MANIFEST_FILENAME,
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PDF_OUTPUT_STATE_STOPPED,
    PDF_OUTPUT_STATE_FAILED,
    PDF_PAGE_ACTION_REGENERATE,
    PDF_PAGE_ACTION_SKIP,
    PDF_PAGE_IMAGE_STASH_PREFIX,
    PDF_PAGE_IMAGE_PREVIOUS_PREFIX,
    PDF_PAGE_IMAGE_SWAP_PREFIX,
    PDF_PAGE_IMAGE_KIND_SOURCE,
    PDF_PAGE_IMAGE_KIND_TRANSLATED,
    PDF_PAGE_IMAGE_KIND_PREVIOUS,
    PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
    PDF_PAGE_STATUS_STOPPED_UNSTARTED,
    _PDF_PAGE_REGENERABLE_STATUSES,
    _PDF_PAGE_SKIPPABLE_STATUSES,
    PdfFileItem,
    PdfScanSkippedItem,
    PdfScanResult,
    PageQualityResult,
    PdfPageRecord,
    PdfFileRecord,
    PdfTaskSummary,
    _PreparedPdfFile,
)
from core.formats.pdf.pdf_word_segments import PdfWordSegmentsMixin, _extract_pdf_pages  # noqa: F401
# 下面三个 mixin 里的方法用 `_pit.名字` 回到本模块取模块级名字；
# 本文件里只为它们留着的导入标了 noqa: F401，不要当没用的删掉。
from core.nothing_translated import nothing_translated_message
from core.formats.pdf.pdf_image_generation import PdfImageGenerationMixin
from core.formats.pdf.pdf_inplace_pages import PdfInplacePagesMixin
from core.formats.pdf.pdf_babeldoc_pages import PdfBabelDocPagesMixin
from core.formats.pdf.pdf_layout_first import PdfLayoutFirstMixin
from core.formats.pdf.pdf_route_pick import PdfRoutePickMixin
from core.formats.pdf.pdf_screenshot import PdfScreenshotPagesMixin
from core.formats.pdf.pdf_page_text_list import PdfPageTextListMixin
from core.formats.pdf.pdf_scan_scene import SCENE_PAGES, PdfScanSceneMixin
from core.network_wait import NetworkGate
from core.formats.pdf.pdf_network_wait import KeptImage, PageRequests, PdfNetworkWaitMixin
from core.formats.pdf.pdf_page_check_notes import reused_notes
from core.formats.pdf.pdf_page_checks import check_entry
from core.formats.pdf.pdf_page_files import PageFiles
from core.formats.pdf.pdf_page_pictures import page_picture, picture_entry, run_dir
from core.formats.pdf.pdf_page_corrections import saved_corrections
from core.formats.pdf.pdf_reader_rest import ReaderRest
from core.formats.pdf.pdf_review_page_sync import out_of_step, review_of_reused_page, split_reviews
from core.formats.pdf.pdf_page_actions import (
    RETRY_STARTED,
    RETRY_WAITING,
    RETRY_WITHDRAWN,
    PageBeforeRetry,
    PdfPageActionsMixin,
)
from core.formats.pdf.pdf_task_report import (  # noqa: F401
    comments_lost_line,
    record_review_reasons,
    visible_review_items,
    _record_is_fully_skipped_oversize,
    _record_translated_nothing,
    fully_skipped_oversize_message,
    text_requests_all_failed,
    translated_nothing_message,
    _page_archive_stem,
    page_archive_dir,
    same_name_dir,
    same_stem_files,
    _format_file_size,
    _review_failure_summary,
    _review_feedback_text,
    _completed_pdf_file_count,
    _unfinished_pdf_file_count,
    _completed_image_file_count,
    _unfinished_image_file_count,
    _summary_terminal_reason,
    _summary_terminal_reason_label,
    _pdf_status_label,
    _pdf_file_status_label,
    _pdf_artifact_label,
    _pdf_file_material_paths,
    _record_has_usable_translated_pages,
    _no_usable_translated_pages_error,
    _finished_page_numbers,
    _finished_page_count,
    _last_contiguous_finished_page,
    _page_progress_label,
    _real_generated_page_count,
    _generated_progress_label,
    _unstarted_page_count,
    _pending_inplace_page_count,
    _last_finished_page_label,
    _summary_to_manifest,
    _summary_to_report,
    _escape_table,
    _page_review_issue_text,
    _file_record_to_result,
    _done_kpi,
    _summary_issues,
    open_page,
    open_record,
    _task_image_review,
)


# --- 页面内容质检的阈值 ------------------------------------------------------
# 这些判据只用来「标记待复核」，永远不会丢页、也不会触发重试，所以全部按
# 「宁可漏判也不误杀」定：命中的必须是任何人一眼都会说「这页坏了」的输出。
#
# 分辨率下限刻意压在 1000×700 而不是 config 里那对 1600×1200 的目标值——
# gpt-image-1 的固定尺寸就是 1024×1536，用目标值当下限会把它每一页都标红。
PDF_QC_LOW_RESOLUTION_LONG_EDGE_PX = 1000
PDF_QC_LOW_RESOLUTION_SHORT_EDGE_PX = 700
# 非背景像素占比：正文页通常 3%~8%，只有插图或标题的稀疏页也有 0.2%~0.5%，
# 0.1% 已经是「整页几乎什么都没有」。再叠加一条亮度标准差 < 3（近乎纯色）
# 才判定，两个条件都满足的正常页实际上不存在。
PDF_QC_BLANK_INK_RATIO = 0.001
PDF_QC_BLANK_STDDEV = 3.0
# 只有源页本身有内容（≥0.5% 非背景像素）时，空白输出才算异常。
PDF_QC_SOURCE_INK_RATIO_FLOOR = 0.005
PDF_QC_INK_LUMA_DELTA = 24
PDF_QC_SAMPLE_LONG_EDGE_PX = 512
# 输出比例与源页差到这个程度就补白边而不是直接拉伸铺满页面。低于它的偏差
# （典型是 gpt-image-2 的 16px 量化，最多约 1.3%）拉伸后肉眼不可见，补边
# 反而多一次重采样。
PDF_RATIO_LETTERBOX_THRESHOLD = 0.02
# 译图把整页内容画小了（见 core/pdf_page_content_scale.py）。和上面几条不同，这条会让
# 这一页自动重做一次；重做后还是小，页面照样交付，只标「需人工复核」。
PDF_QC_CONTENT_SHRUNK = "content_shrunk"
CONTENT_SHRUNK_RETRY_FEEDBACK = (
    "1. type=content_shrunk; problem=The previous output drew the whole page much smaller than the "
    "source and surrounded it with blank margins; suggestion=Keep the page content at its original "
    "scale and position, filling the canvas exactly like the source page. Do not shrink the page or "
    "add extra margins."
)


def content_shrunk_message(scale: float | None, *, final: bool = False, retried: bool = False) -> str:
    """``final``：这一页就交这张图了，要带上换模型的建议。"""
    text = f"图像模型把这页内容画小了（只有原页的约 {round((scale or 0) * 100)}%）"
    if final:
        text += "，重做一次后仍然偏小" if retried else ""
        text += "。建议在设置中换一个图像模型"
    return text

# 单页渲染的总像素封顶。A4@300dpi 是 8.7MP、A3@300dpi 是 17.4MP，都不受影响；
# A0 图纸@300dpi 是 139MP（pdfium 位图约 558MB + PIL 副本约 418MB），会被自动
# 降到约 160dpi。降级只发生在超限页上，并且会记进日志和页记录。
PDF_PAGE_MAX_RENDER_PIXELS = 40_000_000
PDF_PAGE_MIN_RENDER_DPI = 72.0



def _model_unavailable_reason(exc: BaseException, *, fallback: str) -> str:
    """模型级失败换成人话；额度、余额不足一律说成额度那句。

    429 + insufficient_quota 会被通用规则说成「请求过于频繁」，403 +「余额不足」说成
    「没有访问权限」，存不存成「不可用」又要靠这句话认出额度问题，所以先看原始报文
    （连同引发它的那一串异常，以及 HTTP 响应体：额度字样常常只在响应体里）。
    """
    current: BaseException | None = exc
    while current is not None:
        if is_quota_problem(exception_text(current)):
            return QUOTA_EXHAUSTED_SENTENCE
        current = current.__cause__ or current.__context__
    return user_facing_reason(exc, fallback=fallback)


def _save_image_model_availability(settings: AppSettings, **verdict: Any) -> None:
    """任务里得出的图像模型结论：记在任务副本上，同时存进设置（重启后还在）。"""
    _save_role_availability(settings, ROLE_IMAGE, **verdict)


def _save_pdf_review_model_availability(settings: AppSettings, **verdict: Any) -> None:
    """同上，统一与复核模型。"""
    _save_role_availability(settings, ROLE_PDF_REVIEW, **verdict)


def _save_role_availability(settings: AppSettings, role: str, **verdict: Any) -> None:
    # 额度、余额不足只记在这次任务里，不存进设置：充值后配置没变，存下的「不可用」
    # 会一直挂着，按页自动选择模式又因此不再调用这个模型，结论永远等不到被成功冲掉。
    if not verdict.get("ok") and is_quota_problem(verdict.get("message")):
        record_model_role_availability(settings, role, **verdict)
        return
    save_model_role_availability(settings, role, **verdict)


class _CompressedRebuildFailed(RuntimeError):
    """换回上一版时压缩版没能重建：整次换回要回滚，不能只丢掉压缩版。"""


# 任务中途发现模型不收图 / 生成不了图时说的话（core/image_input_check.py 的保底）。
REVIEW_SWITCHED_OFF_MESSAGE = (
    "逐页审核模型不能识别图片，之后的页面不再审核，已生成的译图照常保留。"
    "请在「设置 → 模型服务 → 统一与复核」里更换能识别图片的模型。"
)
_IMAGE_MODEL_REJECTED_KEPT_REASON = "图像翻译模型无法生成图片，这一页需要图像翻译，已保留原样"

def _with_sentence_end(text: str) -> str:
    """给要往后拼安抚句的上游消息补齐句末标点。

    humanize_error 没有模式命中时会原样透传服务商消息（内置成句都带「。」，
    透传的不一定带），直接拼会粘成「余额不足已保留上一版…」这种粘连句。
    """
    if text and text[-1] not in "。！？.!?；;":
        return text + "。"
    return text


@dataclass(frozen=True)
class _PdfPageAction:
    kind: str
    relative_path: str
    page_number: int


def _api_group_signature_from_config(config: Any) -> tuple[str, str, str] | None:
    mode = str(getattr(config, "mode", "") or "").strip()
    if mode != "cloud":
        return None
    provider = str(getattr(config, "provider", "") or "").strip()
    # 同一地址 + 同一密钥就是同一个池（地址写法按 upstream_url_key 统一）。
    from core.model_api_identity import upstream_url_key

    base_url = upstream_url_key(
        normalize_cloud_base_url(provider, str(getattr(config, "base_url", "") or ""))
    ) or f"provider:{provider}"
    api_key = str(getattr(config, "api_key", "") or "").strip()
    return ("cloud", base_url, api_key)


def is_supported_pdf_file(path: str | Path) -> bool:
    path = Path(path)
    return (
        path.is_file()
        and path.suffix.lower() in SUPPORTED_PDF_SUFFIXES
        and not path.name.startswith(("~", "."))
    )


def is_supported_image_file(path: str | Path) -> bool:
    path = Path(path)
    return (
        path.is_file()
        and path.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES
        and not path.name.startswith(("~", "."))
    )


def scan_pdf_path(path: str | Path, *, include_images: bool = False) -> list[PdfFileItem]:
    """Compatibility entry point returning only selectable PDF/image inputs."""
    return scan_pdf_sources(path, include_images=include_images).items


def scan_pdf_selected(
    root: str | Path, selected_paths: Iterable[str | Path], *, include_images: bool = False
) -> list[PdfFileItem]:
    """Read only the files the user ticked, for starting a task.

    点开始时只核对勾选的文件。以前把来源文件夹整个重读一遍（还读两遍：开始前检查一遍、
    真正开始一遍），来源是「下载」这种上千个 PDF 的文件夹时，界面停在「正在启动」两三分钟。
    """
    base = Path(root).expanduser()
    if not base.is_dir():
        base = base.parent
    result = PdfScanResult(root=base, include_images=bool(include_images))
    for raw in sorted({str(Path(p).expanduser()) for p in selected_paths}):
        candidate = Path(raw)
        if not candidate.is_file():
            continue
        relative = _relative_scan_path(candidate, base)
        if _should_skip_scanned_input(Path(relative)) or is_translation_output(candidate):
            continue
        suffix = candidate.suffix.lower()
        if suffix in SUPPORTED_PDF_SUFFIXES or (include_images and suffix in SUPPORTED_IMAGE_SUFFIXES):
            _scan_one_pdf_source(candidate, base, result)
    result.items.sort(key=lambda item: str(item.path))
    return result.items


def scan_pdf_sources(path: str | Path, *, include_images: bool = False) -> PdfScanResult:
    """Scan PDF and optional standalone images without hiding bad inputs.

    Generated output and operating-system temporary files are deliberately
    excluded before the source contract.  Files that look selectable but are
    malformed, animated, empty or unsupported remain in ``skipped`` with a
    reason so a valid neighbour never gets blocked by them.
    """
    source = Path(path).expanduser()
    root = source if source.is_dir() else source.parent
    result = PdfScanResult(root=root, include_images=bool(include_images))
    if not source.exists():
        reason = f"路径不存在：{source}"
        logger.warning(reason)
        result.skipped.append(PdfScanSkippedItem(source, source.name, reason))
        return result

    if source.is_file():
        if not _should_skip_scanned_input(Path(source.name)) and not is_translation_output(source):
            _scan_one_pdf_source(source, source.parent, result)
    elif source.is_dir():
        for candidate in sorted(source.rglob("*")):
            if not candidate.is_file():
                continue
            relative = _relative_scan_path(candidate, source)
            if _should_skip_scanned_input(Path(relative)):
                continue
            if is_translation_output(candidate):
                continue
            suffix = candidate.suffix.lower()
            if suffix in SUPPORTED_PDF_SUFFIXES:
                _scan_one_pdf_source(candidate, source, result)
                continue
            if suffix in SUPPORTED_IMAGE_SUFFIXES or suffix in UNSUPPORTED_IMAGE_SUFFIXES:
                if not include_images:
                    result.skipped.append(
                        PdfScanSkippedItem(
                            candidate,
                            relative,
                            IMAGES_DISABLED_SKIP_REASON,
                            suffix.lstrip("."),
                            SOURCE_TYPE_IMAGE,
                            SKIP_KIND_IMAGES_DISABLED,
                        )
                    )
                    continue
                if suffix in SUPPORTED_IMAGE_SUFFIXES:
                    _scan_one_pdf_source(candidate, source, result)
                    continue
                result.skipped.append(
                    PdfScanSkippedItem(
                        candidate,
                        relative,
                        "不支持的图片格式；可选择 PNG、JPG/JPEG、WebP、BMP、TIF/TIFF。",
                        suffix.lstrip("."),
                        SOURCE_TYPE_IMAGE,
                    )
                )
                continue
    else:
        result.skipped.append(
            PdfScanSkippedItem(source, source.name, f"路径既不是文件也不是目录：{source}")
        )

    result.items.sort(key=lambda item: str(item.path))
    result.skipped.sort(key=lambda item: str(item.path))
    logger.info(
        "PDF/图片扫描完成：{}，可选 {}，跳过 {}，图片输入 {}".format(
            source,
            len(result.items),
            len(result.skipped),
            "开启" if include_images else "关闭",
        )
    )
    return result


def _scan_one_pdf_source(path: Path, root: Path, result: PdfScanResult) -> None:
    relative = _relative_scan_path(path, root)
    suffix = path.suffix.lower()
    source_type = SOURCE_TYPE_PDF if suffix in SUPPORTED_PDF_SUFFIXES else SOURCE_TYPE_IMAGE
    supported = is_supported_pdf_file(path) or (
        result.include_images and is_supported_image_file(path)
    )
    if (
        not supported
        and source_type == SOURCE_TYPE_IMAGE
        and not result.include_images
        and (suffix in SUPPORTED_IMAGE_SUFFIXES or suffix in UNSUPPORTED_IMAGE_SUFFIXES)
    ):
        # 直接选中一个图片文件、而开关关着：原因是开关，不是「文件不受支持」。
        result.skipped.append(
            PdfScanSkippedItem(
                path,
                relative,
                IMAGES_DISABLED_SKIP_REASON,
                suffix.lstrip("."),
                source_type,
                SKIP_KIND_IMAGES_DISABLED,
            )
        )
        return
    if not supported:
        result.skipped.append(
            PdfScanSkippedItem(
                path,
                relative,
                "不是受支持的 PDF 或图片文件，或为系统临时文件。",
                suffix.lstrip("."),
                source_type,
            )
        )
        return
    try:
        item = (
            _build_pdf_file_item(path, root=root)
            if source_type == SOURCE_TYPE_PDF
            else _build_image_file_item(path, root=root)
        )
        result.items.append(item)
    except Exception as exc:  # noqa: BLE001 - one broken input must not block its peers.
        reason = f"读取失败：{user_facing_reason(exc, fallback='无法打开此文件。')}"
        logger.warning(f"扫描 PDF/图片失败 {path.name}：{exc}")
        result.skipped.append(
            PdfScanSkippedItem(path, relative, reason, suffix.lstrip("."), source_type)
        )


def _relative_scan_path(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def page_image_name(page_number: int, total_pages: int, *, failed: bool = False) -> str:
    width = max(3, len(str(max(1, int(total_pages or 1)))))
    suffix = "_failed" if failed else ""
    return f"page_{int(page_number):0{width}d}{suffix}.png"


def is_oversized_page(page_width_pt: float, page_height_pt: float) -> bool:
    """判断一页是否是「跳过大幅面页」要抓的超大页（A3 及以上）。

    这是纯尺寸判定，跟页面内容是不是图纸无关——只是工程 PDF 里超出 A4 的页
    绝大多数确实是 CAD 图纸，这也是设这道尺寸门槛的原始动机。

    比较规则是长边比长边、短边比短边，绝不能直接比宽比高——横版 A4
    （842×595pt）宽度比竖版 A4 的高度还大，直接比宽会把横版 A4 正文页
    误判成超大页。

    传入的 page_width_pt / page_height_pt 应该来自 pypdfium2 的
    page.get_size()：实测过它已经把 /Rotate 和 CropBox 都换算进去了
    （旋转 90°的 A3 会直接返回宽高互换后的尺寸），这里不需要再单独查
    /Rotate 归一化一次。
    """
    long_edge_pt = max(page_width_pt, page_height_pt)
    short_edge_pt = min(page_width_pt, page_height_pt)
    return (
        long_edge_pt > PDF_A4_LONG_EDGE_PT * PDF_OVERSIZED_PAGE_EDGE_FACTOR
        and short_edge_pt > PDF_A4_SHORT_EDGE_PT * PDF_OVERSIZED_PAGE_EDGE_FACTOR
    )


def _page_has_text_layer(page, source_pdf: str = "", page_index: int = -1) -> bool:
    """A page whose words can be read directly (at least a few visible letters).

    A scanner's "searchable PDF" carries an invisible text layer over the scan
    image; those words cannot be replaced in place (the visible ones are
    pixels), so invisible text (render mode 3) does not count.
    """
    try:
        textpage = page.get_textpage()
        try:
            text = textpage.get_text_range() or ""
        finally:
            textpage.close()
    except Exception:  # noqa: BLE001 - unreadable text layer counts as none
        return False
    if sum(1 for ch in text if ch.isalpha()) < 20:
        return False
    from core.formats.pdf.pdf_vector.classify import is_garbled_text_layer

    if is_garbled_text_layer(text):
        return False
    if not source_pdf or page_index < 0:
        return True
    try:
        from core.formats.pdf.pdf_component import require_fitz

        fitz = require_fitz()

        with fitz.open(source_pdf) as doc:
            from core.internal_switches import PDF_SCAN_HIDDEN_TEXT, PDF_SCAN_MIXED_PAGE, is_enabled
            from core.formats.pdf.pdf_vector.hidden_text import largest_image_area, searchable_scan, text_visibility

            fz_page = doc[page_index]
            hidden_scan = is_enabled(PDF_SCAN_HIDDEN_TEXT)
            vis = text_visibility(fz_page, check_cover=hidden_scan)
            if hidden_scan and searchable_scan(vis, abs(fz_page.rect), largest_image_area(fz_page)):
                return False  # 可搜索的扫描页：看得见的字是像素（core/pdf_vector/hidden_text.py）
            if is_enabled(PDF_SCAN_MIXED_PAGE) and vis.visible >= 20:
                from core.formats.pdf.pdf_routes import _text_lines, is_mixed_scan_page_fitz, prose_share_of

                prose = prose_share_of(_text_lines(fz_page), abs(fz_page.rect))
                if is_mixed_scan_page_fitz(fz_page, visible=vis.visible, prose_share=prose, vis=vis):
                    return False  # 混合扫描页：底图嵌入大块扫描文档，顶层仅少量可见文字
            visible = vis.visible
    except Exception:  # noqa: BLE001 - cannot tell: let the in-place QA decide
        return True
    return visible >= 20


def _pt_to_mm(value_pt: float) -> float:
    return value_pt / 72.0 * 25.4


def check_page_quality(
    image_bytes: bytes,
    *,
    source_width: int,
    source_height: int,
    ratio_tolerance: float = PDF_ASPECT_RATIO_TOLERANCE,
    source_image_path: Path | str | None = None,
) -> PageQualityResult:
    """Gate one model-returned page image.

    Two very different kinds of verdict come out of here:

    * ``ok=False`` — the image is structurally unusable (undecodable, or a
      shape the model was never asked for).  The caller retries.
    * ``ok=True`` with ``review_reasons`` — the image is usable but suspicious
      on content (near-blank, or far below any readable resolution).  These are
      heuristics, so they must never trigger a retry or drop the page: the page
      ships and the file is marked needs-review.

    ``ratio_tolerance`` must come from
    :func:`core.image_generation.pdf_page_ratio_tolerance` for the model in
    play — a fixed tolerance and a fixed request size are how you build a gate
    that nothing can pass.
    """
    try:
        with Image.open(BytesIO(image_bytes)) as image:
            image.load()
            width, height = image.size
            ink_ratio, luma_stddev = _measure_page_ink(image)
    except Exception as exc:  # noqa: BLE001 - user-facing QC result.
        logger.debug(f"[PDF] 译图解码失败原始错误：{exc!r}")
        return PageQualityResult(
            False,
            "decode_error",
            "服务返回的页面不是有效图片，无法解码。",
        )

    source_ratio = _safe_ratio(source_width, source_height)
    output_ratio = _safe_ratio(width, height)
    if source_ratio <= 0 or output_ratio <= 0:
        return PageQualityResult(False, "ratio_error", "无法计算译图的长宽比", width, height)
    if abs(source_ratio - output_ratio) / source_ratio > ratio_tolerance:
        return PageQualityResult(
            False,
            "ratio_error",
            f"译图与原页的长宽比相差过大（超过 {ratio_tolerance:.1%}）",
            width,
            height,
        )

    reasons: list[str] = []
    messages: list[str] = []
    if (
        min(width, height) < PDF_QC_LOW_RESOLUTION_SHORT_EDGE_PX
        or max(width, height) < PDF_QC_LOW_RESOLUTION_LONG_EDGE_PX
    ):
        reasons.append("low_resolution")
        messages.append(
            f"译图尺寸过小（{width}×{height} 像素），文字可能无法辨认"
        )

    if ink_ratio < PDF_QC_BLANK_INK_RATIO and luma_stddev < PDF_QC_BLANK_STDDEV:
        source_ink = _measure_source_ink_ratio(source_image_path)
        # 源页本身就是空白页时，输出空白是正确结果，绝不能报警。只有在源页
        # 确实有内容、输出却几乎全空时才判「疑似空白」。源页不可读（取不到
        # 比例）时按「不确定」处理，同样不报警。
        if source_ink is not None and source_ink >= PDF_QC_SOURCE_INK_RATIO_FLOOR:
            reasons.append("blank_page")
            messages.append(
                "译图几乎为空白，而原页有内容，可能存在内容丢失"
            )

    scale = content_scale(image_bytes, source_image_path)
    if is_content_shrunk(scale):
        reasons.append(PDF_QC_CONTENT_SHRUNK)
        messages.append(content_shrunk_message(scale))

    return PageQualityResult(
        True,
        "ok",
        "",
        width,
        height,
        review_reasons=reasons,
        review_message="；".join(messages),
        content_scale=scale,
    )


def _measure_page_ink(image: Image.Image) -> tuple[float, float]:
    """Return (non-background pixel ratio, luminance stddev) of one page image.

    Downsampled first: this runs on every returned page and the answer only
    needs to separate "a page with text on it" from "a blank sheet".
    """
    try:
        gray = image.convert("L")
        gray.thumbnail(
            (PDF_QC_SAMPLE_LONG_EDGE_PX, PDF_QC_SAMPLE_LONG_EDGE_PX),
            Image.Resampling.BILINEAR,
        )
        histogram = gray.histogram()[:256]
        total = sum(histogram)
        if total <= 0:
            return 1.0, 255.0
        background_level = histogram.index(max(histogram))
        ink = sum(
            count
            for level, count in enumerate(histogram)
            if abs(level - background_level) > PDF_QC_INK_LUMA_DELTA
        )
        stddev = ImageStat.Stat(gray).stddev[0]
        return ink / total, float(stddev)
    except Exception:  # noqa: BLE001 - QC must never fail the page on its own.
        # 量不出来就当作「有内容」，宁可漏判也不误杀。
        return 1.0, 255.0


def _measure_source_ink_ratio(source_image_path: Path | str | None) -> float | None:
    if not source_image_path:
        return None
    try:
        with Image.open(Path(source_image_path)) as image:
            image.load()
            ink_ratio, _ = _measure_page_ink(image)
        return ink_ratio
    except Exception:  # noqa: BLE001 - missing source page just means "unknown".
        return None


def normalize_image_to_source_ratio(
    image_bytes: bytes,
    *,
    source_width: int,
    source_height: int,
    output_path: Path,
) -> tuple[int, int]:
    target_w = max(1, int(source_width))
    target_h = max(1, int(source_height))
    with Image.open(BytesIO(image_bytes)) as source:
        image = source.convert("RGB")
    img_w, img_h = image.size
    if img_w > 0 and img_h > 0:
        # 按原页尺寸等比缩放（允许放大）到贴满一边，只在比例不足的短边补白，避免小图居中四周留白。
        if img_w * target_h <= img_h * target_w:
            new_h = target_h
            new_w = max(1, min(target_w, round(img_w * target_h / img_h)))
        else:
            new_w = target_w
            new_h = max(1, min(target_h, round(img_h * target_w / img_w)))
        if (new_w, new_h) != (img_w, img_h):
            image = image.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), "white")
    x = (canvas.width - image.width) // 2
    y = (canvas.height - image.height) // 2
    canvas.paste(image, (x, y))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, format="PNG")
    return canvas.size


def create_failure_placeholder_page(
    *,
    page_number: int,
    failure_ordinal: str,
    error_summary: str,
    source_image_path: Path | str,
    placeholder_path: Path | str,
    width: int,
    height: int,
) -> Path:
    placeholder = Path(placeholder_path)
    placeholder.parent.mkdir(parents=True, exist_ok=True)
    canvas = Image.new("RGB", (max(800, int(width)), max(1000, int(height))), "white")
    draw = ImageDraw.Draw(canvas)
    red = (178, 34, 34)
    dark = (15, 23, 42)
    muted = (71, 85, 105)
    scale = max(1.0, min(canvas.width / 1200, canvas.height / 1600))
    title_font = _load_placeholder_font(int(max(42, min(72, 42 * scale))), bold=True)
    subtitle_font = _load_placeholder_font(int(max(26, min(40, 26 * scale))))
    label_font = _load_placeholder_font(int(max(28, min(46, 28 * scale))), bold=True)
    body_font = _load_placeholder_font(int(max(26, min(44, 26 * scale))))
    path_font = _load_placeholder_font(int(max(22, min(36, 22 * scale))))
    margin = int(max(72, min(150, canvas.width * 0.055)))
    border = int(max(6, min(12, canvas.width * 0.004)))
    bar_height = int(max(128, min(220, canvas.height * 0.055)))
    draw.rectangle((0, 0, canvas.width, bar_height), fill=red)
    draw.rectangle(
        (margin // 2, margin // 2, canvas.width - margin // 2, canvas.height - margin // 2),
        outline=red,
        width=border,
    )
    title_block_height = _font_line_height(title_font) + _font_line_height(subtitle_font) + 8
    title_y = max(26, (bar_height - title_block_height) // 2)
    draw.text((margin, title_y), "PDF 页面翻译需复核", fill="white", font=title_font)
    draw.text(
        (margin, title_y + _font_line_height(title_font) + 8),
        "本页未能生成可用译图，系统已放置失败占位页。",
        fill=(255, 241, 242),
        font=subtitle_font,
    )

    x = margin
    y = bar_height + int(36 * scale)
    max_text_width = canvas.width - margin * 2
    fields = [
        ("页码", f"第 {page_number} 页", body_font),
        ("失败页编号", failure_ordinal, body_font),
        ("问题描述", _localized_pdf_placeholder_problem(error_summary), body_font),
        (
            "处理建议",
            "请稍后重试这一页，或检查图像翻译模型的 API 密钥、接口地址和服务商状态。",
            body_font,
        ),
        ("源页图像", str(source_image_path), path_font),
        ("占位页图像", str(placeholder), path_font),
    ]
    for label, value, value_font in fields:
        draw.text((x, y), f"{label}：", fill=red, font=label_font)
        y += _font_line_height(label_font) + int(8 * scale)
        for wrapped in _wrap_text_to_width(str(value), max_width=max_text_width, font=value_font, draw=draw):
            draw.text((x, y), wrapped, fill=dark if value_font is body_font else muted, font=value_font)
            y += _font_line_height(value_font) + int(4 * scale)
        y += int(18 * scale)
    canvas.save(placeholder, format="PNG")
    return placeholder


def is_app_managed_pdf_output_dir(output_dir: str | Path) -> bool:
    path = Path(output_dir)
    return (
        (path / PDF_MANIFEST_FILENAME).exists()
        or is_generated_output_dir_name(path.name)
        or (path / PDF_PAGES_ROOT).exists()
    )


def translated_pdf_base_name(
    source_pdf_name: str,
    target_lang: str,
    settings: AppSettings,
    *,
    variant_label: str | None = None,
) -> str:
    label = _sanitize_filename_fragment(
        get_target_lang_display(
            target_lang,
            settings.custom_target_langs,
            include_optional=True,
        )
    )
    source_path = Path(source_pdf_name)
    source_stem = _sanitize_filename_fragment(source_path.stem)
    suffix = f"_{_sanitize_filename_fragment(variant_label)}" if variant_label else ""
    # 命名从前缀式「译文(语言)_原文名」改成后缀式「原文名_语言」：前缀式会让
    # 所有译文在 Finder / 资源管理器按名排序时统统排到最后，跟各自的原文完全
    # 脱节；语言标签挪到原文名主干后面，译文才能紧挨着原文排在一起，方便配对。
    return f"{source_stem}_{label}{suffix}{source_path.suffix}"


def resolve_translated_pdf_variant_paths(
    target_dir: Path,
    source_pdf_name: str,
    target_lang: str,
    settings: AppSettings,
    *,
    app_managed: bool,
) -> tuple[Path, Path]:
    """Resolve matched high-quality and compressed PDF output paths."""
    high, compressed, _bilingual = resolve_translated_pdf_output_paths(
        target_dir,
        source_pdf_name,
        target_lang,
        settings,
        app_managed=app_managed,
    )
    return high, compressed


def resolve_translated_pdf_output_paths(
    target_dir: Path,
    source_pdf_name: str,
    target_lang: str,
    settings: AppSettings,
    *,
    app_managed: bool,
    assigned: set[Path] | None = None,
) -> tuple[Path, Path, Path]:
    """高清、压缩、双语对照三份 PDF 的路径，三份共用一个修订号（``_R2``）。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    # 高清/主产物使用无变体后缀的稳定名称；旧版本的 `_高清` 文件仍由
    # 续译检测兼容识别，但新生成结果不再额外增加“高清”后缀。
    high_base = target_dir / translated_pdf_base_name(
        source_pdf_name,
        target_lang,
        settings,
        variant_label=None,
    )
    compressed_base = target_dir / translated_pdf_base_name(
        source_pdf_name,
        target_lang,
        settings,
        variant_label="压缩",
    )
    bilingual_base = target_dir / translated_pdf_base_name(
        source_pdf_name,
        target_lang,
        settings,
        variant_label=BILINGUAL_VARIANT_LABEL,
    )
    bases: tuple[Path, ...] = (high_base, compressed_base, bilingual_base)
    if getattr(settings.pdf, "also_save_word", False):
        bases += (high_base.with_suffix(".docx"),)

    if app_managed:
        # 仅迁移旧版「高清」名称。现有成品保留原名，新文件整组加修订号。
        legacy_high = target_dir / translated_pdf_base_name(
            source_pdf_name, target_lang, settings, variant_label="高清"
        )
        if legacy_high.is_file() and not legacy_high.is_symlink() and not high_base.exists():
            legacy_r1 = legacy_high.with_name(f"{legacy_high.stem}_R1{legacy_high.suffix}")
            if publish_pdf_set({legacy_high: legacy_r1}):
                legacy_high.unlink()

    def occupied(path: Path) -> bool:
        return (assigned is not None and path in assigned) or os.path.lexists(path)

    revision = 0
    if any(map(occupied, bases)) or any(
        _has_revision_files(target_dir, base.stem, base.suffix) for base in bases
    ):
        revision = max(_next_revision_number(target_dir, base.stem, base.suffix) for base in bases)
    while True:
        paths = tuple(
            base.with_name(f"{base.stem}_R{revision}{base.suffix}") if revision else base
            for base in bases
        )
        if not any(map(occupied, paths)):
            if assigned is not None:
                assigned.update(paths)
            return paths[0], paths[1], paths[2]
        revision += 1


def translated_image_base_name(
    source_image_name: str,
    target_lang: str,
    settings: AppSettings,
    *,
    output_suffix: str,
) -> str:
    label = _sanitize_filename_fragment(
        get_target_lang_display(
            target_lang,
            settings.custom_target_langs,
            include_optional=True,
        )
    )
    source_path = Path(source_image_name)
    source_stem = _sanitize_filename_fragment(source_path.stem)
    suffix = output_suffix if output_suffix.startswith(".") else f".{output_suffix}"
    # 同 translated_pdf_base_name：改成后缀式，让译文在文件管理器里紧挨着原文排序。
    return f"{source_stem}_{label}{suffix}"


def resolve_translated_image_path(
    target_dir: Path,
    source_image_name: str,
    target_lang: str,
    settings: AppSettings,
    *,
    output_suffix: str,
) -> Path:
    """一个没被占用的译图路径。已有文件一律不改名：它可能是同批另一份的成品，记录还指着它。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    base_name = translated_image_base_name(
        source_image_name,
        target_lang,
        settings,
        output_suffix=output_suffix,
    )
    base_path = target_dir / base_name
    stem = base_path.stem
    suffix = base_path.suffix
    if not os.path.lexists(base_path) and not _has_revision_files(target_dir, stem, suffix):
        return base_path
    revision = _next_revision_number(target_dir, stem, suffix)
    # 不分大小写的磁盘上，只差大小写的名字上面数不到，但同样占着位置。
    while os.path.lexists(path := target_dir / f"{stem}_R{revision}{suffix}"):
        revision += 1
    return path


def determine_pdf_task_status(
    *,
    stopped: bool,
    file_records: list[PdfFileRecord],
    fatal_error: str = "",
) -> str:
    if stopped:
        return PDF_OUTPUT_STATE_STOPPED
    if fatal_error and not any(record.translated_pdf_path for record in file_records):
        return PDF_OUTPUT_STATE_FAILED
    if not file_records or any(record.status == PDF_OUTPUT_STATE_FAILED for record in file_records):
        return PDF_OUTPUT_STATE_FAILED
    if any(_record_needs_review(record) for record in file_records):
        return PDF_OUTPUT_STATE_NEEDS_REVIEW
    return PDF_OUTPUT_STATE_COMPLETED


# 原文是中日韩文字的页不跑识别（识别数据只有西文的）：画成线条的字保留原样。
# 画成线条的中文、日文要「文字识别组件」的识别模型来读（以前一键安装的 Tesseract 只认西文）；
# 识别模型不认韩文。
_INPLACE_CJK_OCR_NOTE = "（画成线条的中文、日文未识别，保留原样；在「扩展 → 组件」安装或更新「文字识别组件」后可识别）"
_INPLACE_SCRIPT_OCR_NOTE = "（画成线条的{name}暂不能识别，保留原样）"
_INPLACE_PACK_OCR_NOTE = "（画成线条的{name}未识别，保留原样；在「扩展 → 组件」安装或更新「文字识别组件」后可识别）"
# 从旧版升级上来、还没在组件页点「更新」的：原文语言「自动识别」时线条中文按西文读成乱码
_INPLACE_LATIN_OCR_HINT = (
    "当前的文字识别组件只能识别英文、法文等西方文字，画成线条的中文、日文需在"
    "「扩展 → 组件」中更新「文字识别组件」后才能识别"
)
_GARBAGE_REASON = "识别结果像乱码"


def _inplace_cjk_ocr_note(result: Any) -> str:
    """原文的文字没有去识别时的说明：中文、日文和有语言包的文字装上（或更新）组件就能读，
    别的文字暂不能。"""
    from core.formats.pdf.ppocr_component_install import PACK_FOR_LANG

    lang = getattr(result, "source_lang", "")
    if lang in ("zh", "ja"):
        return _INPLACE_CJK_OCR_NOTE
    name = next((name for name, code in SUPPORTED_SOURCE_LANGS.items() if code == lang), "这种文字")
    if lang in PACK_FOR_LANG:
        return _INPLACE_PACK_OCR_NOTE.format(name=name)
    return _INPLACE_SCRIPT_OCR_NOTE.format(name=name)


def _inplace_nothing_written_message(
    result: Any, *, ocr_missing: bool = False, cjk_ocr_skipped: bool = False, latin_ocr_only: bool = False,
) -> str:
    """原位替换一处都没写：照实说认出了什么、为什么没换，不能笼统说「没有找到文字」。

    ``latin_ocr_only``：画成线条的字只用旧的西文识别读过，补一句去更新组件。"""
    tail = f"；{_INPLACE_LATIN_OCR_HINT}，这一页保留原样" if latin_ocr_only else "，这一页保留原样"
    items = [item for item in (getattr(result, "review_items", None) or []) if item.get("kind") != "term"]
    kept = int(getattr(result, "kept", 0) or 0)
    if items:
        counts = Counter(str(item.get("reason") or "未能确认") for item in items)
        if len(counts) == 1:
            reasons = next(iter(counts))
        else:
            reasons = "、".join(reason for reason, _count in counts.most_common())
        message = f"识别到 {len(items)} 处文字，均未替换（{reasons}）"
        if kept:
            message += f"；另有 {kept} 处数字和编号等不需要翻译"
        return message + tail
    if kept:
        return f"识别到的 {kept} 处都是数字和编号等不需要翻译的内容{tail}"
    if cjk_ocr_skipped:
        return f"没有找到可以替换的文字{_inplace_cjk_ocr_note(result)}，这一页保留原样"
    if ocr_missing:
        return "没有找到可以替换的文字（没有安装文字识别组件，画成线条的字未识别），这一页保留原样"
    return f"没有找到可以替换的文字{tail}"


def _record_needs_review(record: PdfFileRecord) -> bool:
    return bool(record_review_reasons(record))


def _with_stop(translate, should_stop):
    """Hand the task's stop signal to the text engine when the hook accepts it."""
    if translate is None:
        return None

    def wrapped(texts, prompt, **extra):
        try:
            return translate(texts, prompt, should_stop=should_stop, **extra)
        except TypeError:
            return translate(texts, prompt, **extra)

    wrapped.resends_unchanged = _supports_resend_unchanged(translate)
    wrapped.takes_source_lang = _takes_source_lang(translate)
    wrapped.takes_extra_check = _takes_extra_check(translate)
    setattr(wrapped, "takes_review_contexts", _takes_review_contexts(translate))
    setattr(wrapped, "takes_wrap_engine", _takes_wrap_engine(translate))
    # 续译记账看它：停止后交回的译文可能还没复查过（core.translation_core.page_flow）。
    setattr(wrapped, "should_stop", should_stop)
    setattr(wrapped, "amount_review", getattr(translate, "amount_review", None))
    return wrapped


def _takes_review_contexts(translate) -> bool:
    from core.translation_core.page_send import takes_review_contexts

    return takes_review_contexts(translate)


def _takes_wrap_engine(translate) -> bool:
    from core.translation_core.page_send import takes_wrap_engine

    return takes_wrap_engine(translate)


def _takes_extra_check(translate) -> bool:
    from core.translation_core.page_send import takes_extra_check

    return takes_extra_check(translate)


def _supports_resend_unchanged(translate) -> bool:
    from core.translation_core.page_send import supports_resend_unchanged

    return supports_resend_unchanged(translate)


def _takes_source_lang(translate) -> bool:
    from core.translation_core.page_send import takes_source_lang

    return takes_source_lang(translate)


def _reuse_profile(shared: str | None, profile):
    """原位替换页的「自动识别场景」：任务开始时已为整份文件写好说明就直接用，不再请一次。"""
    if shared is None:
        return profile
    if not shared:
        return None
    return lambda _texts: shared


def _accepts_keywords(fn, *names: str) -> bool:
    """True when ``fn`` takes every keyword in ``names`` (or ``**kwargs``)."""
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return True
    return all(name in parameters for name in names)


class _InplacePageProgress:
    """One「原位替换」page's share of the 翻译 phase, and its run-log lines.

    The page used to be booked as finished the moment it was queued, then did all
    of its work (reading the text, waiting minutes on the translation, writing
    back) inside「生成文件」, with the bar parked at 90% and nothing in the log.
    Now the share follows what is really done: OCR tiles read, translations
    returned (per returned batch, never requests still out: maple 2026-10-12),
    written back and checked.  The shares are fixed; a step that does not run
    is passed over (core.phase_progress).
    """

    STEPS = (("read", 20.0), ("translate", 70.0), ("write", 10.0))

    def __init__(
        self,
        runner: PdfImageTranslationRunner,
        key: tuple[str, int],
        *,
        total_pages: int,
        log: Callable[[str, str], None],
        batch_label: str,
    ) -> None:
        self._runner = runner
        self._key = key
        self._total_pages = total_pages
        self._log = log
        self._batch_label = batch_label
        self._phase = PhaseProgress(
            self._on_progress, phase_index=2, phase_total=4, phase_name="翻译", steps=self.STEPS
        )
        self._ocr_logged_at = 0.0
        self._translate_calls = 0

    def _on_progress(self, message: ProgressMsg) -> None:
        if not self._total_pages:
            return
        self._runner._inplace_page_fraction[self._key] = message.step_done / max(1, message.step_total)
        self._runner._send_translation_progress(
            self._runner._translation_progress_units(), self._total_pages
        )

    def report(self, step: str, done: int = 0, total: int = 0, **info: Any) -> None:
        """``report`` of core.pdf_vector.translate_page_inplace."""
        now = time.monotonic()
        if step == "ocr":
            if done == 0:
                self._ocr_logged_at = now
                self._log("INFO", f"正在识别画成线条的文字，共 {total} 块。")
            elif done < total and now - self._ocr_logged_at >= WAIT_LOG_SECONDS:
                # 慢的电脑上这一步能有好几分钟：隔一阵说一声做到哪了。
                self._ocr_logged_at = now
                self._log("INFO", f"正在识别画成线条的文字，已完成 {done}/{total} 块。")
            self._phase.report("read", done, total)
        elif step == "read":
            self._log("INFO", f"读出 {int(info.get('rows') or 0)} 处文字，用时 {float(info.get('seconds') or 0):.0f} 秒。")
            self._phase.report("read", 1, 1)
        elif step == "write":
            if done == 0:
                self._log("INFO", "译文已返回，正在写回原位置并自检。")
            self._phase.report("write", done, total)

    def wrap_translate(self, translate):
        """Hand the page's translate hook a per-batch log and progress (when it takes them)."""
        if translate is None or not _accepts_keywords(translate, "request_callback", "error_callback"):
            return translate

        def wrapped(texts, prompt, **extra):
            self._translate_calls += 1
            # 第一次是这一页全部要翻的文字；第二次只补原样返回、没拿到译文的几条
            # （core/translation_core/page_send.py translate_with_retry），不再推进度。
            counts = self._translate_calls == 1
            total = len(texts)
            log = lambda level, message: self._runner._log(level, f"[{self._batch_label}] {message}")  # noqa: E731
            request_log = BatchRequestLog(
                log, unit="处", subject="内容", thread_name="pdf-inplace-wait-log"
            )

            def on_event(event) -> None:
                request_log.on_event(event)
                if counts:
                    tracker = request_log.tracker
                    self._phase.report("translate", tracker.done_items(), tracker.planned_items or total)

            # 批次重试、降速次数记进报告（翻译接口收 stats 时；收不到的报告照旧不含）。
            stats = None
            if _accepts_keywords(translate, "stats"):
                from core.engine_dispatcher import TranslationBatchRunStats

                stats = TranslationBatchRunStats()
            if stats is not None:
                extra["stats"] = stats
            try:
                with request_log:
                    return translate(
                        texts, prompt, request_callback=on_event,
                        error_callback=lambda message: log("WARN", message), **extra,
                    )
            finally:
                if stats is not None:
                    self._runner._record_text_batch_counts(
                        stats.retry_count + stats.transient_retry_count,
                        stats.adaptive_concurrency_reductions,
                    )

        wrapped.resends_unchanged = _supports_resend_unchanged(translate)
        wrapped.takes_source_lang = _takes_source_lang(translate)
        wrapped.takes_extra_check = _takes_extra_check(translate)
        setattr(wrapped, "takes_review_contexts", _takes_review_contexts(translate))
        setattr(wrapped, "takes_wrap_engine", _takes_wrap_engine(translate))
        setattr(wrapped, "amount_review", getattr(translate, "amount_review", None))
        return wrapped


_DOCUMENT_KIND_LABELS = {
    KIND_TEXT: "文字文档",
    KIND_DRAWING: "图纸",
    KIND_SCAN: "扫描件",
    KIND_MIXED: "图文混合文件",
}


def max_page_generation_attempts(retry_count: int | None) -> int:
    """Convert the user-facing retry count into total attempts for one page."""
    try:
        retries = int(retry_count or 0)
    except (TypeError, ValueError):
        retries = PDF_PAGE_RETRY_ATTEMPTS_DEFAULT
    return max(1, retries + 1)


def build_pdf_output_dir(
    source_root: str | Path,
    custom_output_dir: str | Path | None = None,
) -> Path:
    return bilingual_writer.build_output_dir(source_root, custom_output_dir)


def resolve_pdf_page_archive_dirs(
    output_dir: Path, relative_pdf: Path, *, separate: bool = False
) -> tuple[Path, Path]:
    pages_root = output_dir / PDF_PAGES_ROOT
    return (
        page_archive_dir(pages_root / SOURCE_PAGES_DIRNAME, relative_pdf, separate=separate),
        page_archive_dir(pages_root / TRANSLATED_PAGES_DIRNAME, relative_pdf, separate=separate),
    )


def resolve_pdf_review_candidates_dir(output_dir: Path, relative_pdf: Path, *, separate: bool = False) -> Path:
    return page_archive_dir(output_dir / PDF_PAGES_ROOT / REVIEW_CANDIDATES_DIRNAME, relative_pdf, separate=separate)


def write_pdf_manifest_and_report(
    summary: PdfTaskSummary,
    *,
    artifact_dir: str | Path | None = None,
) -> tuple[Path, Path]:
    """Write run metadata outside the user's delivery directory when requested."""
    output_dir = Path(artifact_dir) if artifact_dir is not None else Path(summary.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / PDF_MANIFEST_FILENAME
    report_path = output_dir / PDF_REPORT_FILENAME
    manifest_path.write_text(
        json.dumps(_summary_to_manifest(summary), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    # 页面素材和报告写在同一个文件夹里（应用管理的任务是处理记录目录，不是输出目录）。
    report_path.write_text(_summary_to_report(summary, output_dir), encoding="utf-8")
    return manifest_path, report_path


# --- 接着上次继续：读上一次输出目录的页存档 -------------------------------------------
# 只认「明确成功」这一个状态。中止时已入队未开跑的页会被烧成「图像生成失败」占位页
# （零模型调用就进了上一份产物），复用它们等于把空白页永久固化成译文；同理，本地质检
# 有标记、审核判失败、走了应急比例归一化的页虽然进得了上一份交付，也一律重新生成——
# 它们值不值得原样搬进这一份是另一回事，宁可多花一次调用。
PDF_RESUME_REUSABLE_PAGE_STATUSES = frozenset({"success"})


@dataclass(frozen=True)
class ResumePageSource:
    """One page of a previous run that may be adopted without re-translating."""

    page_number: int
    translated_image_path: Path
    source_image_path: Path | None
    page_width_pt: float
    page_height_pt: float
    source_width_px: int
    source_height_px: int
    output_width_px: int
    output_height_px: int
    render_dpi: float
    ratio_letterboxed: bool
    review_items: tuple[dict[str, Any], ...] = ()
    # 上次审核过没有、核对做成了没有（pdf_page_check_notes.reused_notes）
    reviewed: dict[str, Any] = field(default_factory=dict)
    # 复核过的结果原样带过去：字段名 → 上次记下的值。
    state: dict[str, Any] = field(default_factory=dict)


#: 沿用的页带过去的状态：还没复核的疑点、数量和说明，换了任务照样要列出来。
_RESUME_PAGE_STATE: dict[str, type] = {
    "checked": bool, "ocr_patch_review_items": list, "route_note": str, "route_review": bool, "page_text_pairs": int,
    "inplace_written": int, "inplace_kept": int, "inplace_review": int, "inplace_overflow": int,
    "inplace_untranslated": int, "inplace_answered": int, "inplace_term_review": int, "scan_rotation": int,
}
#: 点过「没问题」或改正过的页才可能还带着的：别的页有这些就重画。
_RESUME_CHECKED_PAGE_STATE: dict[str, type] = {
    "status": str, "error": str, "emergency_ratio_normalized": bool, "quality_flags": list, "quality_message": str,
    "review_status": str, "review_issues": list,
}


def _resume_page_state(page: dict[str, Any]) -> dict[str, Any]:
    fields = {**_RESUME_PAGE_STATE, **(_RESUME_CHECKED_PAGE_STATE if _resume_settled_by_user(page) else {})}
    state = {name: page[name] for name, kind in fields.items() if isinstance(page.get(name), kind)}
    for name in state.keys() & {"ocr_patch_review_items", "review_issues", "quality_flags"}:
        kind = str if name == "quality_flags" else dict
        state[name] = [item for item in state[name] if isinstance(item, kind)]  # 清单可能被改坏
    return {**state, "corrections": saved_corrections(page.get("corrections"))}


def _resume_settled_by_user(page: dict[str, Any]) -> bool:
    """点过「没问题」，或者改正过：图和改正都留着，还有的疑点照样标着，不再花钱重画。"""
    return page.get("checked") is True or bool(saved_corrections(page.get("corrections")))


def _resume_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _resume_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _source_sha256(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, ValueError) as exc:
        logger.debug(f"[PDF] 无法读取源文件摘要：{exc!r}")
        return ""


def pdf_resume_source_matches(
    entry: dict[str, Any],
    archive_dir: Path,
    source_path: Path,
    *,
    current_digest: str | None = None,
    current_size: int | None = None,
) -> bool:
    """扫描和实际续译共用同一判定。旧清单只信过程目录内的源文件副本。

    ``source_path`` 的图层加过记号（pdf_layers）时，用 ``current_*`` 传加记号之前的大小和摘要。"""
    previous_size = _resume_int(entry.get("source_pdf_size_bytes"))
    if current_size is None:
        current_size = _safe_file_size(source_path)
    if previous_size and current_size and previous_size != current_size:
        return False
    previous = entry.get("source_pdf_sha256")
    if not previous:
        relative = str(entry.get("relative_path") or "").replace("\\", "/")
        archived = archive_dir / relative
        if entry.get("source_type") == SOURCE_TYPE_IMAGE and not archived.is_file():
            archived = same_name_dir(archive_dir, Path(relative)) / Path(relative).name
            if not archived.is_file():
                return True  # 旧清单的图片没记摘要，也没留副本：只能比大小
        try:
            if not _path_is_within(archived, archive_dir) or not archived.is_file():
                return False
            if archived.samefile(source_path):
                return False
            previous = _source_sha256(archived)
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug(f"[PDF] 无法核对存档源文件：{exc!r}")
            return False
    if current_digest is None:
        current_digest = _source_sha256(source_path)
    return bool(current_digest) and current_digest == previous


def read_pdf_resume_manifest(resume_dir: str | Path) -> dict[str, Any] | None:
    """The newest usable manifest of a previous output folder, or ``None``.

    Every caller degrades to a normal full translation on ``None``: a resume
    directory that was moved, emptied or half-written is a reason to translate
    everything again, never a reason to fail the task.
    """
    return next(pdf_resume_manifests(resume_dir), None)


def pdf_resume_manifests(resume_dir: str | Path, *, current: Path | None = None) -> Iterator[dict[str, Any]]:
    """All readable manifests of an output folder, newest first.

    Output normally goes beside the source, so one folder holds the results of
    many tasks; ``current`` is the process folder of the running task, never a
    previous one.
    """
    try:
        path = Path(resume_dir)
    except TypeError:
        return
    if not path.is_dir():
        return
    # New runs keep metadata and page archives in the process log directory;
    # retain the legacy direct-child lookup for older packages.
    candidates = [path]
    try:
        candidates += find_process_dirs(path, kind="pdf")
    except Exception as exc:  # noqa: BLE001 - discovery is best effort
        logger.debug(f"[PDF] 查找上次的过程目录失败：{path}：{exc!r}")
    for directory in candidates:
        manifest_path = directory / PDF_MANIFEST_FILENAME
        if directory == current or not manifest_path.is_file():
            continue
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - an unreadable manifest is just "no resume".
            logger.debug(f"[PDF] 读取上次输出清单失败原始错误：{directory}：{exc!r}")
            continue
        if isinstance(payload, dict) and isinstance(payload.get("files"), list):
            payload["_resume_process_dir"] = str(directory)
            yield payload


def pdf_manifests_apart(manifests: Iterable[dict[str, Any]], output_dir: Path) -> list[dict[str, Any]]:
    """去掉旧版把页图存在 ``output_dir`` 里的那份：这次也输出到这里时，两次的页图会混在一起。"""
    return [item for item in manifests if Path(item["_resume_process_dir"]) != output_dir]


def find_pdf_resume_file(
    manifests: Iterable[dict[str, Any]],
    relative_path: str,
    source_path: Path,
    target_lang: str,
    *,
    current_digest: str | None = None,
    current_size: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any], bool] | None:
    """这份文件上次的（清单, 文件记录, 源文件是否一致）：取最近一次内容一致、有画好的页的。

    最近那次一页都没画成（比如模型停用）的，接着看更早的；哪次都没有画好的页，或内容都不一致时，取最近一次。
    扫描和实际续译共用。别的文件、别的目标语言的任务不影响它。
    """
    key = Path(relative_path.replace("\\", "/")).as_posix()
    empty: tuple[dict[str, Any], dict[str, Any], bool] | None = None
    changed: tuple[dict[str, Any], dict[str, Any], bool] | None = None
    for manifest in manifests:
        previous_lang = str(manifest.get("target_lang") or "")
        if previous_lang and target_lang and previous_lang != target_lang:
            continue
        entry = _resume_manifest_files(manifest).get(key)
        if entry is None:
            continue
        if current_digest is None:
            current_digest = _source_sha256(source_path)
        if pdf_resume_source_matches(
            entry, Path(manifest["_resume_process_dir"]), source_path,
            current_digest=current_digest, current_size=current_size,
        ):
            if any(_resume_page_is_reusable(page) for page in _resume_entry_pages(entry)):
                return manifest, entry, True
            empty = empty or (manifest, entry, True)
        else:
            changed = changed or (manifest, entry, False)
    return empty or changed


def _resume_manifest_files(manifest: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Index a manifest's file records by POSIX relative path."""
    files: dict[str, dict[str, Any]] = {}
    repeated: set[str] = set()
    if not isinstance(manifest, dict):
        return files
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        relative = str(entry.get("relative_path") or "").strip()
        if not relative:
            continue
        key = Path(relative).as_posix()
        if key in files:
            repeated.add(key)
        files[key] = entry
    # 旧版在 Windows 上把只差大小写的两份记成同一个路径，页图也混在一处：认不出是谁的，都重新翻译。
    for key in repeated:
        del files[key]
    return files


def _resume_pages_were_shared(files: dict[str, dict[str, Any]], relative: str, archive: Path) -> bool:
    """旧版任务里，这份有译好的页，但页图和撞名的另一份混在同一个文件夹。"""
    path = Path(relative)
    return (
        path.as_posix() in same_stem_files(map(Path, files))
        and not resolve_pdf_page_archive_dirs(archive, path, separate=True)[1].is_dir()
        and any(_resume_page_is_reusable(page) for page in _resume_entry_pages(files[relative]))
    )


def _resume_entry_pages(entry: dict[str, Any]) -> list[Any]:
    pages = entry.get("pages")
    return pages if isinstance(pages, list) else []


def _resume_page_is_reusable(page: Any) -> bool:
    """清单可能被改坏：类型不对的一律当作没画好，不能让整个任务失败。"""
    return bool(
        isinstance(page, dict)
        and isinstance(page.get("status"), str)
        and isinstance(page.get("quality_flags") or [], list)
        and (page.get("status") in PDF_RESUME_REUSABLE_PAGE_STATUSES or (
            _resume_settled_by_user(page) and page.get("status") == "emergency_normalized"
        ))
        and not page.get("placeholder")
        and not page.get("skipped_oversize")
        # 用户看过、点了「没问题」的页，疑点不再算数；改正过的页，疑点留着给他看。
        and (_resume_settled_by_user(page) or (
            page.get("review_status") != "failed"
            and not [flag for flag in (page.get("quality_flags") or ()) if flag != "key_info"]
        ))
    )


def _resume_page_image_candidates(
    archive_dir: Path,
    recorded_path: str,
    page_number: int,
    page_count: int,
) -> Iterator[Path]:
    """Page images to try, all constrained to the previous archive folder.

    The manifest's own path is tried first but only counts while it still points
    inside that folder — a manifest is user-writable data, and a moved package
    leaves stale absolute paths behind either way. Lazy: the first one is nearly
    always right, and a scan may go through thousands of pages.
    """
    base_name = page_image_name(page_number, page_count)

    def names() -> Iterator[Path]:
        recorded = str(recorded_path or "").strip()
        if recorded:
            yield Path(recorded)
            yield archive_dir / Path(recorded.replace("\\", "/")).name  # 整个文件夹挪过位置
        yield archive_dir / base_name
        if archive_dir.is_dir():
            yield from sorted(archive_dir.glob(f"{base_name.removesuffix('.png')}.*"))

    seen: set[Path] = set()
    for candidate in names():
        if candidate in seen or "_failed" in candidate.name:
            continue
        seen.add(candidate)
        if _path_is_within(candidate, archive_dir):
            yield candidate


def _resume_pick_page_image(
    candidates: Iterable[Path],
    *,
    verify: bool,
) -> tuple[Path, int, int] | None:
    """Return the first candidate that really is a readable image, with its size."""
    for candidate in candidates:
        try:
            if not candidate.is_file() or candidate.stat().st_size <= 0:
                continue
            with Image.open(candidate) as image:
                width, height = image.size
                if verify:
                    # 截断/损坏的 PNG 在 open() 时不会报错，只有真正读完才会。
                    image.verify()
            return candidate, int(width), int(height)
        except Exception as exc:  # noqa: BLE001 - a broken page image is just not reusable.
            logger.debug(f"[PDF] 上次输出的页图不可用：{candidate}：{exc!r}")
    return None


def reusable_pdf_pages(
    manifest: dict[str, Any] | None,
    resume_dir: str | Path,
    *,
    verify_images: bool = True,
) -> dict[str, list[ResumePageSource]]:
    """Per-file pages of a previous run that may be adopted as-is.

    Keys are POSIX relative paths as recorded in the manifest.  Anything that
    cannot be verified — a page image that is missing, unreadable or outside the
    archive folder, missing page geometry — drops that one page, never the file.
    ``verify_images=False`` skips the full-decode check for callers that only
    need a count (scan-time detection) rather than pages they are about to bind.
    """
    resume_path = (
        Path(str(manifest.get("_resume_process_dir") or resume_dir))
        if isinstance(manifest, dict)
        else Path(resume_dir)
    )
    reusable: dict[str, list[ResumePageSource]] = {}
    files = _resume_manifest_files(manifest)
    same_stem = same_stem_files(Path(relative) for relative in files)
    for relative, entry in files.items():
        page_count = _resume_int(entry.get("page_count"))
        if page_count <= 0:
            continue
        is_image = str(entry.get("source_type") or SOURCE_TYPE_PDF) == SOURCE_TYPE_IMAGE
        source_dir, translated_dir = resolve_pdf_page_archive_dirs(
            # 旧版让撞名的几份共用一个文件夹，页图互相覆盖，认不出是谁的：不去那里找，重新翻译。
            resume_path, Path(relative), separate=Path(relative).as_posix() in same_stem,
        )
        pages: list[ResumePageSource] = []
        seen_numbers: set[int] = set()
        for page in _resume_entry_pages(entry):
            if not _resume_page_is_reusable(page):
                continue
            page_number = _resume_int(page.get("page_number"))
            if page_number < 1 or page_number > page_count or page_number in seen_numbers:
                continue
            width_pt = _resume_float(page.get("page_width_pt"))
            height_pt = _resume_float(page.get("page_height_pt"))
            if not is_image and (width_pt <= 0 or height_pt <= 0):
                # 装订按 pt 尺寸建页，没有尺寸的页复用出来就是一张 0×0 的废页。
                continue
            picked = _resume_pick_page_image(
                _resume_page_image_candidates(
                    translated_dir,
                    str(page.get("translated_image_path") or ""),
                    page_number,
                    page_count,
                ),
                verify=verify_images,
            )
            if picked is None:
                continue
            image_path, image_width, image_height = picked
            recorded = str(page.get("translated_image_path") or "").replace("\\", "/")
            if _resume_settled_by_user(page) and recorded and Path(recorded).name != image_path.name:
                continue  # 用户看过或改正过的那张图不在了，不能拿别的一版顶上
            source_image = next(
                (
                    candidate
                    for candidate in _resume_page_image_candidates(
                        source_dir,
                        str(page.get("source_image_path") or ""),
                        page_number,
                        page_count,
                    )
                    if candidate.is_file()
                ),
                None,
            )
            pages.append(
                ResumePageSource(
                    page_number=page_number,
                    translated_image_path=image_path,
                    source_image_path=source_image,
                    page_width_pt=width_pt,
                    page_height_pt=height_pt,
                    source_width_px=_resume_int(page.get("source_width_px")),
                    source_height_px=_resume_int(page.get("source_height_px")),
                    output_width_px=_resume_int(page.get("output_width_px")) or image_width,
                    output_height_px=_resume_int(page.get("output_height_px")) or image_height,
                    render_dpi=_resume_float(page.get("render_dpi")),
                    ratio_letterboxed=bool(page.get("ratio_letterboxed")),
                    review_items=tuple(
                        dict(item) for item in (page.get("inplace_review_items") or ())
                        if isinstance(item, dict)
                    ),
                    reviewed={name: page.get(name) for name in ("check_notes", "review_status", "reviewed", "inplace_written")},
                    state=_resume_page_state(page),
                )
            )
            seen_numbers.add(page_number)
        if pages:
            reusable[relative] = sorted(pages, key=lambda item: item.page_number)
    return reusable


def pdf_page_snapshot_entry(
    page_number: int,
    page: PdfPageRecord | None,
    *,
    pending_action: str = "",
    user_skipped: bool = False,
    retry_active: bool = False,
    inplace_active: bool = False,
    has_source_image: bool = False,
    has_translated_image: bool = False,
    has_previous_image: bool = False,
    nearest_page: bool = False,
) -> dict[str, Any]:
    """逐页表里的一行。运行中的 runner 和重启后从清单恢复的那条路共用这一份投影，
    两边给出的字段不会各说各话。"""
    return {
        "page_number": page_number,
        "status": page.status if page is not None else "pending",
        "review_status": page.review_status if page is not None else "skipped",
        "attempts": int(page.attempts) if page is not None else 0,
        "placeholder": bool(page.placeholder) if page is not None else False,
        "incomplete": bool(page.incomplete) if page is not None else False,
        # 「跳过大幅面页」命中的页面：前端要能区分「未翻译，原样保留」和普通
        # 失败/占位页，不能只靠 status 字符串。
        "skipped_oversize": bool(page.skipped_oversize) if page is not None else False,
        "inplace_requested": bool(page.inplace_requested) if page is not None else False,
        "inplace_status": page.inplace_status if page is not None else "",
        "inplace_active": inplace_active,
        "inplace_written": int(page.inplace_written) if page is not None else 0,
        "inplace_kept": int(page.inplace_kept) if page is not None else 0,
        "inplace_review": int(page.inplace_review) if page is not None else 0,
        "inplace_overflow": int(page.inplace_overflow) if page is not None else 0,
        "inplace_untranslated": int(page.inplace_untranslated) if page is not None else 0,
        "inplace_term_review": int(page.inplace_term_review) if page is not None else 0,
        "inplace_review_items": visible_review_items(page)[:50] if page is not None else [],
        "inplace_message": page.inplace_message if page is not None else "",
        "kept_reason": page.kept_reason if page is not None else "",
        "kept_by_setting": page.kept_by_setting if page is not None else "",
        "blank_page": bool(page.blank_page) if page is not None else False,
        "word_requested": bool(page.word_requested) if page is not None else False,
        "word_status": page.word_status if page is not None else "",
        "word_message": page.word_message if page is not None else "",
        "babeldoc_status": page.babeldoc_status if page is not None else "",
        "babeldoc_message": page.babeldoc_message if page is not None else "",
        "route_note": page.route_note if page is not None else "",
        "error": _short_review_text(page.error if page is not None else ""),
        # 本地质检的标记要单独给前端。它跟审核结论是两件事：质检在送审之前就跑
        # （_apply_quality_flags），审核通过并不会清掉它。不把它送出去的话，一页被
        # 小结算进「有疑点仍采用」的页，在逐页表格里却显示成绿色的「通过 · 版式一致，
        # 文本完整」——同一屏两句话互相打脸，而用户根本找不到是哪一页。
        "quality_flagged": bool(page.quality_flags) if page is not None else False,
        "quality_message": _short_review_text(page.quality_message if page is not None else ""),
        "emergency_ratio_normalized": (
            bool(page.emergency_ratio_normalized) if page is not None else False
        ),
        "review_summary": _page_review_summary(page),
        "pending_action": pending_action,
        "user_skipped": user_skipped,
        # 从队列里取出、正在重新生成的页。这时页记录可能已撤掉（status 是 pending），界面先看这一项。
        "retry_active": retry_active,
        "has_source_image": has_source_image,
        "has_translated_image": has_translated_image,
        # 这一页留着上一版译文（上一次重生成把旧译图顶下来时留的）。对比弹窗
        # 靠它决定要不要出「当前版／上一版」切换和「换回这一版」。
        "has_previous_image": has_previous_image,
        # 几页一起重新排版后页数变了：给的译文图是位置最近的一页。
        "nearest_page": nearest_page,
        **check_entry(page),
    }


def pdf_file_snapshot_entry(
    record: PdfFileRecord,
    pages: list[dict[str, Any]],
) -> dict[str, Any]:
    """逐页表里的一个文件分组；形状见 ``PdfPageFile``。"""
    return {
        "name": record.name,
        "relative_path": record.relative_path,
        "source_type": record.source_type,
        "status": record.status,
        "error": _short_review_text(record.error),
        "page_count": int(record.page_count),
        "document_kind": record.document_kind,
        "translated_docx_path": record.translated_docx_path,
        "review_pages_out_of_step": out_of_step(record),
        "pages": pages,
    }


class PdfImageTranslationRunner(
    PdfInplacePagesMixin,
    PdfImageGenerationMixin,
    PdfPageActionsMixin,
    PdfWordSegmentsMixin,
    PdfBabelDocPagesMixin,
    PdfRoutePickMixin,
    PdfLayoutFirstMixin,
    PdfScreenshotPagesMixin,
    PdfPageTextListMixin,
    PdfScanSceneMixin,
    PdfNetworkWaitMixin,
    PdfBookmarkTitlesMixin,
    BaseTaskRunner,
):
    """Background runner for PDF image-layout translation."""

    def __init__(
        self,
        file_items: list[PdfFileItem],
        settings: AppSettings,
        *,
        source_root: Path | str | None = None,
        image_client: ImageGenerationClient | None = None,
        review_client: PdfPageReviewClient | None = None,
        task_logger_enabled: bool = True,
        key_overrides: dict[str, str] | None = None,
        api_scheduler: WeightedApiScheduler | None = None,
        review_api_scheduler: WeightedApiScheduler | None = None,
        resume_output_dir: str | None = None,
        batch_output_dir: str | None = None,
        profile_requester: Callable[[list[str], Callable[[str, str], None]], str] | None = None,
        profile_concurrency: int = 1,
        inplace_hooks: Any = None,
        page_text_hooks: Any = None,
        connection_chain: tuple[str, ...] = (),
    ) -> None:
        self._files = file_items
        #: 文本翻译的连接和备用，转 Word 翻译的页用（原位替换的在 inplace_hooks 里）。
        self._connection_chain = tuple(connection_chain or ())
        self._settings = settings
        # 「原位替换文字（Beta）」用到的翻译回调、Tesseract 路径；不开这个功能时为 None。
        self._inplace_hooks = inplace_hooks
        # 整页图像翻译前先读字、翻好（core/pdf_page_text_list.py）：「全部用图像翻译」时没有原位替换的
        # 回调，用这一份（同样的文本翻译模型和文字识别组件）；两个都没有时照旧只给图像模型翻译要求。
        self._page_text_hooks = page_text_hooks
        self._page_text_lock = threading.Lock()
        self._page_text_cache: dict[tuple[str, int], list[tuple[str, str]]] = {}
        self._page_text_review_cache: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._page_text_contexts: dict[tuple[str, int], Any] = {}
        self._page_reread_cache: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._page_reread_failed: set[tuple[str, int]] = set()
        self._page_doc_contexts: dict[tuple[str, int], str] = {}
        self._ocr_repaired_images: set[tuple[str, int, str]] = set()
        self._image_overlay_fallback_pages: set[tuple[str, int]] = set()
        # 扫描件没有文字层，开始时写不出整份说明：读出前几页的字后再写一份，整份共用（core/pdf_scan_scene.py）
        self._scan_scene_gates: dict[str, Any] = {}
        self._page_text_reader_configs: list[tuple[str, Any]] | None = None
        self._page_text_readers_off: set[str] = set()
        self._page_text_component_ok: bool | None = None
        # 没装「PDF 处理组件」时任务线程预先用 pdfium 读好的文字层（pdfium 不能多线程同时用）
        self._page_text_layer_rows: dict[tuple[str, int], list[dict]] = {}
        # 已经试过截图原位替换的图片（core/pdf_screenshot.py）：一次任务只试一次。
        self._screenshot_tried: set[str] = set()
        # 最近一次文字翻译请求失败的原因（原位替换页、转 Word 的段）：全部失败时写进文件的失败提示。
        self._text_failure_reason = ""
        self._pdf_component_ok: bool | None = None
        # 转 Word 翻译的各段正文的「记忆库」结果；收尾时和原位替换页的合并（_terms_result）。
        self._word_terms: list[dict[str, Any]] = []
        # 「自动识别场景」：读 PDF 文字层、请模型写一段文档说明的回调（见 core.document_profile）。
        # 不给就不做；每个文件的说明按源路径存在 _document_contexts 里，逐页带进翻译要求。
        self._profile_requester = profile_requester
        # 各文件的文档说明互不依赖，按文本翻译模型的并发设置同时请求。
        self._profile_concurrency = max(1, int(profile_concurrency or 1))
        self._document_contexts: dict[str, str] = {}
        self._source_root = Path(source_root) if source_root else None
        self._output_resolution = None
        # 「接着上次继续」选中的历史输出目录。只读：本次任务写的永远是自己的新目录。
        self._resume_output_dir = str(resume_output_dir).strip() if resume_output_dir else ""
        # 同一批任务共用的输出文件夹；设了就不再新建自己的。
        self._batch_output_dir = Path(batch_output_dir) if batch_output_dir else None
        self._image_client = image_client or OpenAICompatibleImageGenerationClient()
        self._review_client = review_client or OpenAICompatiblePdfReviewClient()
        self._key_overrides = dict(key_overrides or {})
        self._api_scheduler_override = api_scheduler
        self._review_api_scheduler_override = review_api_scheduler
        self._queue: queue.Queue = queue.Queue()
        self._file_progress = FileProgressReporter(
            self._queue,
            self._files,
            self._source_root,
        )
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_reason = ""  # why the task paused itself, "" when the user did
        self._network: NetworkGate | None = None
        self._pages_put_back = False
        self._reader_rest = ReaderRest()
        self._pages_left = False  # 页面循环里还有没提交的页
        self._retries_for_reader: set[tuple[str, int]] = set()
        self._page_text_requests: dict[tuple[str, int], PageRequests] = {}
        # 画好了、等着审核时断网暂停的页：图已付费，留着，继续翻译时接着审。
        self._unreviewed_images: dict[tuple[str, int], KeptImage] = {}
        # 审核发出后断网、已经自动重发过一次的页：整个任务里每页只重发一次（可能多收一次审核的钱）。
        self._reviews_resent: set[tuple[str, int]] = set()
        self._reviews_put_off: set[tuple[str, int]] = set()  # 还没重发就暂停了：继续翻译时再发
        self._stop_reason = ""
        self._task_logger = TaskLogger(enabled=task_logger_enabled)
        # 这三个计数器由每个页面工作线程自增，`+=` 不是原子操作（读—加—写三步），
        # 并发跑页时丢计数是必然的，报告里的「接口调用次数」会比实际少。
        self._counter_lock = threading.Lock()
        self._rate_limit_reduction_count = 0
        # 原位替换、转 Word 两条文字路线的批次重试（缩小重试 + 接口临时故障重发），
        # 和整页图像翻译的「第几次生成」一起记进报告的「重试次数」。
        self._text_retry_count = 0
        self._api_call_count = 0
        self._review_api_call_count = 0
        self._fatal_model_error = ""
        self._fatal_review_model_error = ""
        # 任务中的保底（core/image_input_check.py）：审核模型、图像模型在本次任务里还没成功过，
        # 又连续两页报「不收图 / 生成不了图」，就不再往它发图。
        self._review_input_guard = ImageInputGuard()
        self._image_output_guard = ImageInputGuard(image_model_refused_page)
        self._review_switched_off = ""
        self._image_model_rejected = ""
        self._image_model_fatal = ""
        self._review_lock = threading.Lock()
        self._review_processing_count = 0
        self._review_passed_count = 0
        self._review_failed_count = 0
        self._latest_review_round = 0
        self._review_total = 0
        self._page_status_lock = threading.Lock()
        # 每页从第一次真正发出请求算起的用时（写进这一页的结果日志），以及久等提示用的
        # 在途记账。和 Excel、Word、CAD 的逐批日志同一套（core.request_log）。
        self._page_requests = InFlightRequestTracker()
        self._page_started: dict[str, tuple[int, float]] = {}
        self._page_request_seq = 0
        self._total_page_count = 0
        self._completed_page_count = 0
        self._submitted_page_count = 0
        # 「翻译」阶段的进度不只是返回的页数：原位替换的页要识别文字、翻译、写回，转 Word
        # 的正文段要整段翻译，都比一页图像翻译久得多。这些页按真实完成的份额计（识别了几块、
        # 返回了几条），见 _translation_progress_units；进度只进不退。
        self._inplace_page_fraction: dict[tuple[str, int], float] = {}
        self._inplace_active_page: tuple[str, int] | None = None
        # 每份文件的原文语言（原位替换的页自己读不到文字时用，见 _document_source_lang）
        self._document_langs: dict[str, str] = {}
        self._translate_progress_reached = -1
        self._retrying_pages: set[str] = set()
        self._retried_pages: set[str] = set()
        self._recovered_pages: set[str] = set()
        self._placeholder_pages: set[str] = set()
        # 「安全停止」之后的等待计时。在飞的那几页要等上游返回或读超时，实测能到四分钟；
        # 状态行必须自己往前走，否则一句不动的话看起来像卡死。
        self._stop_wait_started_at: float | None = None
        self._stop_wait_last_emit: float = 0.0
        # Per-page review panel state.  The prepared files are published here
        # so a reader thread can build a snapshot without touching ``_run``
        # locals. Page actions are queued here; only the task thread applies them
        # (between pages while running, at the pause boundary while paused), because
        # it alone knows which pages a worker still owns. Re-entrant: taking an
        # action off the queue and dropping its page record is one step for readers.
        self._page_action_lock = threading.RLock()
        self._prepared_files: list[_PreparedPdfFile] = []
        self._page_files = PageFiles()
        self._pending_page_actions: list[_PdfPageAction] = []
        # False once the output files are being written: nothing would apply an action any more.
        self._page_actions_open = True
        # Pages taken off the queue to run again, with the old result to go back to if the
        # task stops before a new one exists; see ``_claim_retry`` and ``_restore_retry``.
        self._requeued_pages: dict[tuple[str, int], PageBeforeRetry] = {}
        # The good result before a page that was delivered without its review (outage); kept until that review.
        self._before_late_review: dict[tuple[str, int], PageBeforeRetry] = {}
        self._user_skipped_pages: set[tuple[str, int]] = set()
        # Single-page rerun of a task that already ended (see ``rerun_page``).
        # ``_run`` is over by then, so the rerun needs its own thread and its
        # own copy of everything that used to be a ``_run`` local.
        self._rerun_lock = threading.Lock()
        self._rerun_thread: threading.Thread | None = None
        self._rerun_page_key: tuple[str, int] | None = None
        self._rerun_error = ""
        # 「换回上一版」占的是同一把忙锁（同一份输出文件不能被两件事同时重装），
        # 但单独记一个键：它不调用模型、也没有重生成的进度可报，混进
        # ``page_rerun_state`` 会让界面写出「第 N 页正在重新生成」。
        self._restore_page_key: tuple[str, int] | None = None
        self._finished_output_dir: Path | None = None
        self._outputs = DeliveredOutputs(on_kept=self._log_kept_output)
        self._finished_manifest_path: str = ""
        self._finished_started_at: datetime | None = None
        self._finished_elapsed_sec = 0.0
        self._finished_stopped = False
        self._finished_stop_reason = ""
        self._finished_fatal_error = ""
        # 「复核译文」旁路元数据：仅在内存记录可编辑原位页/截图页的 manifest 路径、语种与
        # 装订后的输出页码映射，供任务收尾时 core/review_edit/pdf_ledger.py 持久化。
        self._review_inplace_pages: dict[tuple[str, int], dict[str, Any]] = {}
        self._assembled_page_maps: dict[str, dict[str, Any]] = {}
        self._process_artifacts: ProcessArtifacts | None = None
        self._process_work_dir: Path | None = None
        # 句级/页级断点续译账本（core.translation_core.resume_ledger，A-01）
        self._resume_writer: Any = None
        self._resume_replay: Any = None
        # 旋转扫描页扶正记录：(source_path_key, page_number) -> 顺时针旋转角（90/180/270）
        self._scan_page_rotations: dict[tuple[str, int], int] = {}
        self._result_patch: dict[str, Any] = {}
        self._output_name_engine = None
        self._output_name_engine_failed = False
        self._assigned_pdf_outputs: set[Path] = set()
        self._same_stem_files: frozenset[str] = frozenset()
        self._translated_pdf_names: dict[str, str] = {}
        # 翻译方式（Beta 分支，见 core.pdf_routes）：每份 PDF 读文件时的判断，以及
        # 「没有设置图像翻译模型」——翻译方式不是整页图像翻译时任务照样能跑，只是
        # 需要整页图像翻译的页保留原样。
        self._document_kinds: dict[str, Any] = {}
        self._image_model_missing = ""
        # 本机把 Word 转回 PDF 用的程序（"word" / "libreoffice" / ""）；None 表示还没查。
        self._office_pdf_engine: str | None = None
        self._office_pdf_message = ""
        # 按页自动选择里转 Word 的正文页：(源文件路径, 页码) → {segment, status, message}。
        # 在页面翻译开始前就转好（见 _run_word_segments），失败的页随后按保底方式处理。
        self._word_pages: dict[tuple[str, int], dict[str, Any]] = {}
        # 转不成 Word、改走原位替换的页：(源文件路径, 页码) → 原位替换失败的原因（还没失败为 ""）。
        # 原位替换也失败的页重新排队，按保底方式处理（见 _requeue_failed_word_inplace_pages）。
        self._word_inplace_pages: dict[tuple[str, int], str] = {}
        # 转 Word 没通过检查的页另存的那一份：(源文件路径, 页码) → {pdf_path, reasons, docx_path, engine}。
        # 原位替换也没过时和它比谁的毛病轻（core/pdf_route_pick.py）。
        self._word_candidates: dict[tuple[str, int], dict[str, Any]] = {}
        # 按页自动选择里段落重排的文字页：(源文件路径, 页码) → {status, message, note, pdf_path}。
        # 在转 Word 之前做（见 _run_babeldoc_pages），没 done 的页随后转 Word。
        self._babeldoc_pages: dict[tuple[str, int], dict[str, Any]] = {}
        # 段落重排用不了的原因；None 表示还没查。
        self._babeldoc_reason: str | None = None
        # 页面翻译开始前已经译好的页数（段落重排通过检查的），转 Word 的进度接着它算。
        self._pretranslated_pages = 0
        # 段落重排接统一核心（core/pdf_reflow_core.py）：记忆库会话和每页需复核段数。
        self._reflow_memory = None
        self._reflow_review: dict[tuple[str, int], int] = {}
        # 「复核译文」BabelDOC 旁路批次元数据（仅 pdf_reflow_core 开启时记录，供 pdf_ledger.save 持久化）。
        self._babeldoc_batches: dict[str, dict[str, dict[str, Any]]] = {}
        self._babeldoc_page_batch: dict[tuple[str, int], str] = {}
        self._babeldoc_verdict_reasons: dict[tuple[str, int], list[str]] = {}
        self._babeldoc_stray_rules_pages: set[tuple[str, int]] = set()

    @property
    def task_id(self) -> str:
        return self._task_logger.task_id

    def _before_start(self) -> None:
        self._pause_event.clear()
        self._stop_reason = ""

    def stop(self) -> None:
        """Request a normal terminal stop after currently submitted pages settle."""
        if not self._stop_reason:
            self._stop_reason = "user_stopped"
        self._stop_event.set()

    def _stop_for_outage(self) -> None:
        if not self._stop_reason:
            self._stop_reason = "service_unreachable"
        self.stop()

    def end_paused(self) -> None:
        """End a paused task while preserving its partial output package."""
        if not self._pause_event.is_set() or self._stop_event.is_set():
            return
        self._stop_reason = "end_paused"
        self._pause_event.clear()
        self._stop_event.set()

    def pause(self) -> None:
        """Stop adding new pages while completed submissions settle safely."""
        if self._stop_event.is_set():
            return
        self._pause_event.set()
        self._log("INFO", "正在暂停：不再开始新的页面，正在等待处理中的页面完成。")

    def _wait_while_paused(self) -> bool:
        """Return false when pause turned into a terminal stop request."""
        if not self._pause_event.is_set() or self._stop_event.is_set():
            return not self._stop_event.is_set()
        self._queue.put(StatusMsg(f"状态：{self._pause_reason or '已暂停，可以继续翻译或结束任务。'}"))
        while self._pause_event.is_set() and not self._stop_event.is_set():
            time.sleep(0.05)
        return not self._stop_event.is_set()

    def resume(self) -> None:
        self._pause_reason = ""
        if self._network is not None:
            self._network.reset()
        self._reader_rest.resume()
        if self._stop_event.is_set() and self._stop_reason != "end_paused":
            # Preserve the runner-level soft-stop/resume behavior used by
            # headless callers. API end-paused is terminal and cannot take
            # this branch.
            self._stop_event.clear()
            self._pause_event.clear()
            self._stop_reason = ""
            self._log("INFO", "已继续翻译剩余页面。")
        elif self._pause_event.is_set() and not self._stop_event.is_set():
            self._pause_event.clear()
            self._log("INFO", "已继续翻译剩余页面。")

    # ---- per-page review panel -------------------------------------------------
    #
    # The panel needs a page-level view that would bloat the SSE event log if it
    # were pushed, so it is pulled instead.  Reads are lock-guarded snapshots and
    # never hand out filesystem paths; page actions are queued and applied by the
    # task thread, never to a page that a page future still owns.

    def pdf_page_snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe per-file, per-page snapshot for the review panel."""
        with self._page_action_lock:
            # The page lists belong to the same moment as the queue below: a page that is just being taken off
            # the queue must not look as if it had never been started.
            prepared_files = [(prepared, list(prepared.record.pages)) for prepared in self._prepared_files]
            pending = {
                (action.relative_path, action.page_number): action.kind
                for action in self._pending_page_actions
            }
            skipped = set(self._user_skipped_pages)
            # A retry no worker has claimed yet still reads as the old result, queued.
            unclaimed: dict[tuple[str, int], PdfPageRecord] = {}
            for key, before in self._requeued_pages.items():
                if before.state == RETRY_STARTED:
                    continue
                unclaimed[key] = before.page
                if before.state == RETRY_WAITING:
                    pending.setdefault(key, PDF_PAGE_ACTION_REGENERATE)
                if before.skipped:
                    skipped.add(key)
            accepts_actions = self._page_actions_open
        files: list[dict[str, Any]] = []
        for prepared, record_pages in prepared_files:
            record = prepared.record
            by_number = {page.page_number: page for page in record_pages}
            pages: list[dict[str, Any]] = []
            for page_number in range(1, max(0, int(record.page_count)) + 1):
                key = (record.relative_path, page_number)
                page = unclaimed.get(key) or by_number.get(page_number)
                pages.append(
                    self._page_snapshot_entry(
                        prepared,
                        page_number=page_number,
                        page=page,
                        pending_action=pending.get(key, ""),
                        user_skipped=key in skipped,
                        retry_active=self._retry_active(record, page_number, page),
                    )
                )
            files.append(pdf_file_snapshot_entry(record, pages))
        # 审核开关要跟着快照一起交出去：关着的时候，逐页审核卡片那句「审核模型逐页检查版式
        # 与译文完整性」跟同一张表里 14 行「未审核」是自相矛盾的，界面得知道该改口。
        return {
            "files": files,
            "accepts_page_actions": accepts_actions,
            "review_enabled": self._settings.pdf.review_enabled,
            # 终态任务的单页重生成没有 SSE 可用（事件流在终态就结束了），这份快照
            # 就是界面唯一的进度来源：哪一页在重跑、上一次为什么失败都从这里读。
            "rerun": self.page_rerun_state(),
            "can_rerun": self.can_rerun_pages(),
        }

    def resolve_page_image_path(
        self,
        *,
        relative_path: str,
        page_number: int,
        kind: str,
    ) -> Path | None:
        """Resolve one page image strictly inside this task's archive folders."""
        normalized_kind = str(kind or "").strip().lower()
        if normalized_kind not in {
            PDF_PAGE_IMAGE_KIND_SOURCE,
            PDF_PAGE_IMAGE_KIND_TRANSLATED,
            PDF_PAGE_IMAGE_KIND_PREVIOUS,
        }:
            raise PdfPageActionError("页图类型只能是 source、translated 或 previous。")
        with self._page_action_lock:
            prepared = self._find_prepared_file(relative_path)
        if prepared is None:
            return None
        record = prepared.record
        try:
            page_number = int(page_number)
        except (TypeError, ValueError):
            return None
        if page_number < 1 or (record.page_count and page_number > record.page_count):
            return None
        page = next(
            (item for item in list(record.pages) if item.page_number == page_number),
            None,
        )
        found = self._page_image_file(prepared, page_number, page, normalized_kind)
        if found is not None or normalized_kind == PDF_PAGE_IMAGE_KIND_PREVIOUS:
            return found
        return page_picture(record, page, source=normalized_kind == PDF_PAGE_IMAGE_KIND_SOURCE, pictures=prepared.source_pages_dir)

    def request_page_regenerate(self, *, relative_path: str, page_number: int) -> dict[str, Any]:
        """Queue one finished page for a full re-run: at the next free slot, or on resume while paused."""
        return self._queue_page_action(
            PDF_PAGE_ACTION_REGENERATE,
            relative_path=relative_path,
            page_number=page_number,
        )

    def request_page_skip(self, *, relative_path: str, page_number: int) -> dict[str, Any]:
        """Queue one failed page to be accepted as a placeholder page."""
        return self._queue_page_action(
            PDF_PAGE_ACTION_SKIP,
            relative_path=relative_path,
            page_number=page_number,
        )

    # ---- single-page rerun after the task ended --------------------------------
    #
    # The paused-task actions above only queue: ``_run`` is still parked inside
    # its pause loop and applies them when it wakes up.  Once the task is over
    # that thread is gone, so a rerun has to redo, on a thread of its own, the
    # exact tail of ``_run`` this page touches: regenerate the page, re-assemble
    # the file it belongs to, and rewrite the manifest and the report.

    def page_rerun_state(self) -> dict[str, Any]:
        """Report which page, if any, is being re-run after the task ended."""
        with self._rerun_lock:
            key = self._rerun_page_key
            error = self._rerun_error
        return {
            "active": key is not None,
            "relative_path": key[0] if key is not None else "",
            "page_number": key[1] if key is not None else 0,
            "error": _short_review_text(error),
        }

    def can_rerun_pages(self) -> bool:
        """True when a single-page rerun could be started right now."""
        if self._finished_output_dir is None or self.is_running():
            return False
        with self._rerun_lock:
            return self._rerun_page_key is None and self._restore_page_key is None

    def result_patch(self) -> dict[str, Any]:
        """Return refreshed task-result fields produced by the last rerun."""
        return dict(self._result_patch)

    # ---- swapping one page back to its previous version -------------------------
    #
    # 换回不调用模型、不计费：这一页的上一版页图还在页面存档里（重生成成功时留的），
    # 输出文件本来就是从全部页图整份重装的，所以「换回」＝把两版页图对调一次，再走
    # 和重生成成功后完全相同的重装配路径。同步做完，没有后台线程。

    def _record_inplace_review_meta(
        self,
        source_path: str,
        page_number: int,
        *,
        route: str,
        manifest_path: str,
        writeback_path: str = "",
        paint_raster: bool = False,
        source_lang: str = "",
        inplace_pdf_path: str = "",
        scene_profile: str = "",
    ) -> None:
        """记录单个原位替换/截图原位页的台账元数据（线程安全、纯旁路）。"""
        with self._page_status_lock:
            self._review_inplace_pages[(str(source_path), int(page_number))] = {
                "route": str(route),
                "manifest_path": str(manifest_path),
                "writeback_path": str(writeback_path),
                "paint_raster": bool(paint_raster),
                "source_lang": str(source_lang),
                "inplace_pdf_path": str(inplace_pdf_path),
                "scene_profile": str(scene_profile),
            }

    def _remember_finished_run(
        self,
        *,
        output_dir: Path,
        started: datetime,
        summary: PdfTaskSummary,
        stopped: bool,
        fatal_error: str,
    ) -> None:
        """Keep what ``_run`` knew, so a later single-page rerun can redo its tail."""
        self._finished_output_dir = output_dir
        self._finished_started_at = started
        self._finished_elapsed_sec = float(summary.elapsed_sec)
        self._finished_stopped = bool(stopped)
        self._finished_stop_reason = summary.stop_reason
        self._finished_fatal_error = fatal_error

    def _queue_page_action(
        self,
        kind: str,
        *,
        relative_path: str,
        page_number: int,
    ) -> dict[str, Any]:
        try:
            page_number = int(page_number)
        except (TypeError, ValueError) as exc:
            raise PdfPageActionError("页码必须是整数。") from exc
        with self._page_action_lock:
            prepared = self._find_prepared_file(relative_path)
            if prepared is None:
                raise PdfPageActionError("该任务没有这个文件的逐页记录。")
            record = prepared.record
            if page_number < 1 or page_number > max(0, int(record.page_count)):
                raise PdfPageActionError(
                    f"页码超出范围：{record.name} 共 {record.page_count} 页。"
                )
            if record.status == PDF_OUTPUT_STATE_FAILED:
                raise PdfPageActionError(
                    f"{record.name} 整体处理失败，无法进行单页操作；请新建任务。"
                )
            page = next(
                (item for item in list(record.pages) if item.page_number == page_number),
                None,
            )
            if not self._page_actions_open:
                raise PdfPageActionError("正在生成输出文件，暂时无法操作单页；任务结束后可以重新生成。")
            if kind == PDF_PAGE_ACTION_REGENERATE and self._retry_active(record, page_number, page):
                # A second press that crossed the first one: the page already runs, do not pay twice.
                return {
                    "action": kind,
                    "relative_path": relative_path,
                    "name": record.name,
                    "page_number": page_number,
                    "applies_on": "running",
                }
            before = self._requeued_pages.get((record.relative_path, page_number))
            if before is not None and before.state != RETRY_STARTED:
                page = before.page
            if page is None or page.status not in _PDF_PAGE_REGENERABLE_STATUSES:
                raise PdfPageActionError(
                    f"{record.name} 第 {page_number} 页尚未处理完成，暂时无法操作。"
                )
            if kind == PDF_PAGE_ACTION_SKIP:
                if record.source_type == SOURCE_TYPE_IMAGE:
                    raise PdfPageActionError("图片任务不生成占位页，无法跳过。")
                if page.status not in _PDF_PAGE_SKIPPABLE_STATUSES:
                    raise PdfPageActionError(
                        f"{record.name} 第 {page_number} 页未失败，无法跳过；如需修改，请选择「重新生成」。"
                    )
            already_waiting = False
            if before is not None and before.state == RETRY_WAITING:
                already_waiting = kind == PDF_PAGE_ACTION_REGENERATE
                if not already_waiting:
                    before.state = RETRY_WITHDRAWN  # the skip follows once the worker has let go of the page
            self._pending_page_actions = [
                action
                for action in self._pending_page_actions
                if not (
                    action.relative_path == record.relative_path
                    and action.page_number == page_number
                )
            ]
            if not already_waiting:
                self._pending_page_actions.append(
                    _PdfPageAction(
                        kind=kind,
                        relative_path=record.relative_path,
                        page_number=page_number,
                    )
                )
            file_name = record.name
        return {
            "action": kind,
            "relative_path": relative_path,
            "name": file_name,
            "page_number": page_number,
            "applies_on": "resume" if self._pause_event.is_set() else "now",
        }

    def _find_prepared_file(self, relative_path: str) -> _PreparedPdfFile | None:
        """Match a caller-supplied key against known records; never join paths."""
        wanted = str(relative_path or "").strip()
        if not wanted:
            return None
        normalized = wanted.replace("\\", "/")
        for prepared in self._prepared_files:
            known = str(prepared.record.relative_path)
            if known == wanted or known.replace("\\", "/") == normalized:
                return prepared
        return None

    def _page_snapshot_entry(
        self,
        prepared: _PreparedPdfFile,
        *,
        page_number: int,
        page: PdfPageRecord | None,
        pending_action: str,
        user_skipped: bool,
        retry_active: bool,
    ) -> dict[str, Any]:
        made = picture_entry(prepared.record, page, inside=run_dir(prepared.source_pages_dir))
        return pdf_page_snapshot_entry(
            page_number,
            page,
            nearest_page=made["nearest_page"],
            pending_action=pending_action,
            user_skipped=user_skipped,
            retry_active=retry_active,
            # 原位替换正在做这一页（识别、翻译或写回）。还没轮到的页 inplace_status 也是空的，
            # 界面靠它分开「原位替换中」和「等待原位替换」。
            inplace_active=self._inplace_active_page == (str(prepared.item.path), page_number),
            has_source_image=made["has_source_image"] or bool(
                self._page_image_file(
                    prepared,
                    page_number,
                    page,
                    PDF_PAGE_IMAGE_KIND_SOURCE,
                )
            ),
            has_translated_image=made["has_translated_image"] or bool(
                self._page_image_file(
                    prepared,
                    page_number,
                    page,
                    PDF_PAGE_IMAGE_KIND_TRANSLATED,
                )
            ),
            has_previous_image=bool(
                self._page_image_file(
                    prepared,
                    page_number,
                    page,
                    PDF_PAGE_IMAGE_KIND_PREVIOUS,
                )
            ),
        )

    def _page_image_file(
        self,
        prepared: _PreparedPdfFile,
        page_number: int,
        page: PdfPageRecord | None,
        kind: str,
    ) -> Path | None:
        """Return an existing page image contained by this task's archive dir."""
        source_kind = kind == PDF_PAGE_IMAGE_KIND_SOURCE
        base_dir = prepared.source_pages_dir if source_kind else prepared.translated_pages_dir
        if kind == PDF_PAGE_IMAGE_KIND_PREVIOUS:
            # 上一版只认记录里指名的那一份，没有任何按名字猜的兜底：猜出来的文件
            # 一旦不是这一页真正的上一版，换回就会把别的东西写进交付文件。
            recorded = str(page.previous_image_path) if page is not None else ""
            if not recorded:
                return None
            candidate = Path(recorded)
            # 名字必须带上一版前缀：_swap_page_versions 是拿 removeprefix 反推
            # 「当前版该叫什么」的，指到一个没前缀的文件会把当前版页图改名吞掉。
            # 今天没有写入路径能造出这种记录，这里是纯护栏。
            if not candidate.name.startswith(PDF_PAGE_IMAGE_PREVIOUS_PREFIX):
                return None
            if _path_is_within(candidate, base_dir) and candidate.is_file():
                return candidate
            return None
        page_count = max(1, int(prepared.record.page_count or 1))
        candidates: list[Path] = []
        if page is not None:
            recorded = page.source_image_path if source_kind else page.translated_image_path
            if recorded:
                candidates.append(Path(recorded))
        candidates.append(base_dir / page_image_name(page_number, page_count))
        if not source_kind:
            candidates.append(base_dir / page_image_name(page_number, page_count, failed=True))
            stem = page_image_name(page_number, page_count).removesuffix(".png")
            candidates.extend(sorted(base_dir.glob(f"{stem}.*")) if base_dir.is_dir() else [])
        for candidate in candidates:
            if not _path_is_within(candidate, base_dir):
                continue
            if candidate.is_file():
                return candidate
        return None

    def _apply_page_regenerate(self, prepared: _PreparedPdfFile, page: PdfPageRecord) -> list[tuple[Path, Path]]:
        """让一页重新排队生成。

        旧的译文页图只是改名挪开，没做出新的就原样搬回；已经交付的高清/压缩 PDF 这里不动。

        返回值是「已挪开的译文页图」清单，交给调用方提交或回滚。
        """
        record = prepared.record
        # Dropping the record is what makes ``_iter_rendered_pages`` yield this
        # page again on re-entry, and it is also what keeps the re-yielded page
        # from becoming a duplicate entry at ``record.pages.append``.
        record.pages.remove(page)
        with self._page_action_lock:
            self._user_skipped_pages.discard((record.relative_path, page.page_number))
        self._forget_page_progress(page)
        stashed = self._remove_translated_page_images(prepared, page)
        self._log(
            "INFO",
            f"[{record.name}] 第 {page.page_number} 页已按用户要求重新排队生成。",
        )
        return stashed

    def _apply_page_skip(self, prepared: _PreparedPdfFile, page: PdfPageRecord) -> None:
        record = prepared.record
        if record.source_type == SOURCE_TYPE_IMAGE:
            return
        if page.status not in _PDF_PAGE_SKIPPABLE_STATUSES:
            self._log(
                "WARN",
                f"[{record.name}] 第 {page.page_number} 页已不是失败页，已取消跳过。",
            )
            return
        page.status = "placeholder_pending"
        page.placeholder = True
        page.error = page.error or "用户已选择跳过该页。"
        with self._page_action_lock:
            self._user_skipped_pages.add((record.relative_path, page.page_number))
        self._record_page_placeholder(page)
        self._log(
            "WARN",
            f"[{record.name}] 第 {page.page_number} 页已按用户选择跳过，将生成失败占位页。",
        )

    def _discard_stopped_page(
        self,
        prepared: _PreparedPdfFile,
        page_record: PdfPageRecord,
    ) -> None:
        """把中止时没跑出结果的页整条撤回「未开始」。

        页记录是在提交之前就 append 进去的，所以中止时它已经在 ``record.pages``
        里了。留着它（哪怕状态写成失败）会让 ``_record_has_all_pages_finished``
        认为整份文件已经跑完，于是占位页被烧进交付 PDF、任务还报「已完成、未截
        断」。撤掉之后这一页在快照里回到 pending，续译能重新排队。
        """
        record = prepared.record
        try:
            record.pages.remove(page_record)
        except ValueError:  # 页记录已被别处摘掉（单页重生成），不重复处理。
            pass
        key = self._page_status_key(page_record)
        with self._page_status_lock:
            # 提交时 +1 过，这一页没有产出，账要平回去。
            self._submitted_page_count = max(0, self._submitted_page_count - 1)
            self._retrying_pages.discard(key)
            self._retried_pages.discard(key)
            self._recovered_pages.discard(key)
            self._placeholder_pages.discard(key)
            self._emit_page_status_locked()
        self._log(
            "WARN",
            f"[{record.name}] 第 {page_record.page_number} 页在任务停止时尚未生成结果，已按未开始处理："
            "不生成占位页，继续上次翻译时将重新排队。",
            visible=False,
        )

    def _discard_stopped_pages(self, prepared_files: list[_PreparedPdfFile]) -> None:
        """兜底：把所有还挂着 ``stopped_unstarted`` 的页统一撤回「未开始」。

        正常收敛 future 的那条路上，每收回一页就地撤一页。但致命错误（翻译模型
        或审核模型不可用）是先置停止标志再 ``raise`` 出去的，收敛循环再也回不
        来——还在飞的页由执行器 ``__exit__`` 等回来，工作线程就地把它们标成
        ``stopped_unstarted`` 就没人管了。这个状态只是「撤回这条页记录」的内部
        信号，一旦跟着异常留在 ``record.pages`` 里，就会被写进清单、送进逐页面
        板：前端不认识这个字符串，会把一张连译文图都没有的页显示成「已跑完 ·
        未审核」，报告的「未开始页面」也漏计。

        调用点在 ``_process_prepared_pages`` 的 ``finally`` 里，且在
        ``with ThreadPoolExecutor`` 之外——执行器 ``__exit__`` 已经 join 完所有
        工作线程，这里遍历页记录不会和它们抢。
        """
        for prepared in prepared_files:
            for page_record in list(prepared.record.pages):
                if page_record.status != PDF_PAGE_STATUS_STOPPED_UNSTARTED:
                    continue
                self._discard_stopped_page(prepared, page_record)

    def _forget_page_progress(self, page_record: PdfPageRecord) -> None:
        """Undo the aggregate counters of a page that is about to run again."""
        key = self._page_status_key(page_record)
        with self._page_status_lock:
            self._completed_page_count = max(0, self._completed_page_count - 1)
            self._submitted_page_count = max(0, self._submitted_page_count - 1)
            self._retrying_pages.discard(key)
            self._retried_pages.discard(key)
            self._recovered_pages.discard(key)
            self._placeholder_pages.discard(key)
            self._emit_page_status_locked()

    def _remove_translated_page_images(
        self,
        prepared: _PreparedPdfFile,
        page: PdfPageRecord,
    ) -> list[tuple[Path, Path]]:
        """Move stale translated page images away so the panel cannot show them.

        不删除，只改名挪到同目录的隐藏名下，返回
        ``[(挪走后的路径, 原路径), ...]``：重生成成功就丢掉，失败就搬回来，
        这一页于是要么整个换新、要么原样不动。
        """
        base_dir = prepared.translated_pages_dir
        stashed: list[tuple[Path, Path]] = []
        if not base_dir.is_dir():
            return stashed
        page_count = max(1, int(prepared.record.page_count or 1))
        stem = page_image_name(page.page_number, page_count).removesuffix(".png")
        # 截图原位替换的译图不按页码起名（screenshot_inplace.png），按记录找
        recorded = {Path(page.translated_image_path)} if page.translated_image_path else set()
        for candidate in sorted({*base_dir.glob(f"{stem}*"), *recorded}):
            if not _path_is_within(candidate, base_dir) or not candidate.is_file():
                continue
            if candidate.name.startswith(PDF_PAGE_IMAGE_STASH_PREFIX):
                continue
            try:
                target = base_dir / f"{PDF_PAGE_IMAGE_STASH_PREFIX}{candidate.name}"
                target.unlink(missing_ok=True)
                candidate.rename(target)
                stashed.append((target, candidate))
            except Exception as exc:  # noqa: BLE001 - cleanup must not block resume.
                self._log(
                    "WARN",
                    f"[{prepared.record.name}] 清除旧译图失败：{candidate.name}："
                    f"{user_facing_reason(exc, fallback='无法删除文件。')}",
                )
        return stashed

    def _log(self, level: str, message: str, *, visible: bool = True) -> None:
        self._queue.put(LogMsg(level=level, message=message, visible=visible))
        task_logger_method = {
            "ERROR": self._task_logger.error,
            "WARN": self._task_logger.warning,
        }.get(level, self._task_logger.info)
        task_logger_method(message)
        logger.info(f"[PDF][{level}] {message}")

    def _log_kept_output(self, copy: Path) -> None:
        self._log("WARN", f"输出文件可能在交付后改动过，已原样留了一份：{copy.name}")

    def _run(self) -> None:
        with task_scope():
            try:
                self._run_pdf_task()
            finally:
                self._network = None  # a page regenerated after the task ended does not wait
                self._page_text_requests.clear()
                self._unreviewed_images.clear()
                self._reviews_resent.clear()
                self._reviews_put_off.clear()

    def _run_pdf_task(self) -> None:
        started = datetime.now()
        output_dir: Path | None = None
        file_records: list[PdfFileRecord] = []
        fatal_error = ""
        stopped = False
        self._fatal_model_error = ""
        self._fatal_review_model_error = ""
        self._review_input_guard = ImageInputGuard()
        self._image_output_guard = ImageInputGuard(image_model_refused_page)
        self._review_switched_off = ""
        self._image_model_rejected = ""
        self._image_model_fatal = ""
        self._total_page_count = 0
        self._completed_page_count = 0
        self._submitted_page_count = 0
        self._inplace_page_fraction = {}
        self._inplace_active_page = None
        self._translate_progress_reached = -1
        self._stop_wait_started_at = None
        self._stop_wait_last_emit = 0.0
        self._retrying_pages.clear()
        self._retried_pages.clear()
        self._recovered_pages.clear()
        self._placeholder_pages.clear()
        with self._page_action_lock:
            self._prepared_files = []
            self._pending_page_actions = []
            self._page_actions_open = True
            self._requeued_pages = {}
            self._user_skipped_pages = set()
        model_signature = _safe_image_model_signature(self._settings)
        review_model_config = None
        review_concurrency = 1
        review_start: int | None = None
        review_model_signature = _safe_pdf_review_model_signature(self._settings)
        review_enabled = self._settings.pdf.review_enabled

        self._image_model_missing = ""
        self._document_kinds = {}
        image_optional = getattr(self._settings.pdf, "translation_route", "image") != "image"
        model_config = None
        image_concurrency = 1
        image_start: int | None = None
        try:
            model_config = resolve_effective_model_config(self._settings, ROLE_IMAGE)
            image_concurrency = resolve_pdf_page_concurrency(
                self._settings, mode=runtime_mode(model_config)
            )
            image_start = resolve_pdf_page_concurrency_start(
                self._settings, mode=runtime_mode(model_config)
            )
            model_signature = image_model_signature(self._settings)
            if not provider_supports_capability(model_config.provider, "image"):
                raise ImageModelUnavailableError(
                    unsupported_capability_message(
                        "图像翻译模型", model_config.provider, "image"
                    )
                )
            if not model_config.model:
                raise ImageModelUnavailableError("图像翻译模型的名称不能为空")
            if image_optional and model_config.mode == "cloud" and not model_config.api_key:
                raise ImageModelUnavailableError("图像翻译模型还没有填写 API 密钥")
            # 按页自动选择时图像模型只是扫描页和保底用的：这套配置测过、没通过，就当没有，
            # 那些页保留原样，不让每一页都去试一遍再报错（也省掉白花的请求费）。
            if image_optional and model_config.availability_status == "unavailable":
                raise ImageModelUnavailableError("图像翻译模型的连接测试未通过")
        except ImageModelUnavailableError as exc:
            message = str(exc)
            if image_optional:
                # 原位替换、转 Word 不用图像模型；要整页图像翻译的页到时保留原样。
                self._image_model_missing = message
                model_config = None
            else:
                _save_image_model_availability(
                    self._settings,
                    ok=False,
                    message=message,
                    signature=model_signature,
                    checked_at=datetime.now().isoformat(timespec="seconds"),
                )
                self._queue.put(ErrorMsg(message=f"图像翻译模型的设置不可用：{message}"))
                return
        except Exception as exc:  # noqa: BLE001 - init converted to UI error.
            logger.debug(f"[PDF] 解析翻译模型配置失败原始错误：{exc!r}")
            if image_optional:
                self._image_model_missing = user_facing_reason(exc, fallback="图像翻译模型不可用。")
                model_config = None
            else:
                self._queue.put(
                    ErrorMsg(
                        message="图像翻译模型的设置不可用："
                        + user_facing_reason(
                            exc,
                            fallback="请在设置中检查图像翻译模型的连接。",
                        )
                    )
                )
                return

        if review_enabled and model_config is not None:
            chosen = self._task_review_model()
            if chosen is None:
                return
            review_model_config, review_concurrency, review_start, review_model_signature = chosen

        root_for_output = self._source_root if self._source_root else self._files[0].path.parent
        pdf_output = self._settings.pdf_output
        custom_output_dir = (
            pdf_output.custom_output_dir
            if pdf_output.use_custom_output_dir
            else None
        )

        try:
            output_resolution = bilingual_writer.resolve_output_directory(
                root_for_output,
                custom_output_dir=custom_output_dir,
                output_mode=pdf_output.output_mode,
                batch_output_dir=self._batch_output_dir,
                primary_output_dir=(
                    build_pdf_output_dir(root_for_output, custom_output_dir)
                    if pdf_output.output_mode == "task_folder" and not self._batch_output_dir
                    else None
                ),
            )
            output_dir = output_resolution.output_dir
            self._output_resolution = output_resolution
            app_managed = is_app_managed_pdf_output_dir(output_dir)
            self._process_artifacts = ProcessArtifacts.create(
                "pdf", output_dir, run_id=self.task_id
            )
            self._process_work_dir = Path(self._process_artifacts.work_dir)
            self._process_work_dir.mkdir(parents=True, exist_ok=True)
            from core.translation_core import resume_ledger

            self._resume_writer, self._resume_replay = resume_ledger.open_for_task(
                self._process_work_dir,
                kind="pdf",
                surface="pdf",
                target_lang=str(self._settings.pdf.target_lang or "zh"),
                files=self._files,
                resume_output_dir=self._resume_output_dir or None,
                log=self._log,
            )
            max_attempts = max_page_generation_attempts(
                self._settings.pdf.page_retry_attempts
            )
            concurrency = self._resolve_pdf_concurrency(image_concurrency)
            # 页线程：生图「自动」档时生成和审核能同时进行（core.surface_rate.resolve_pdf_page_workers）。
            page_workers = resolve_pdf_page_workers(
                self._settings,
                concurrency,
                review_concurrency=review_concurrency if review_model_config is not None else None,
            )
            self._review_total = max_attempts
            self._open_network_gate(model_config)
            scheduler = self._api_scheduler_override or WeightedApiScheduler(
                concurrency, start=image_start
            )
            same_review_group = (
                review_model_config is not None
                and _api_group_signature_from_config(model_config)
                == _api_group_signature_from_config(review_model_config)
            )
            review_scheduler = self._review_api_scheduler_override or (
                scheduler
                if same_review_group
                else WeightedApiScheduler(review_concurrency, start=review_start)
            )
            self._queue.put(ProgressMsg(1, 4, "读取文件", 0, max(1, len(self._files))))
            self._queue.put(StatusMsg("状态：正在读取文件，准备输出文件夹…"))
            if output_resolution.fallback_used:
                self._log(
                    "WARN",
                    "首选输出位置无法写入，已改存到桌面（位置见结果提示）。",
                )
            image_file_count = sum(1 for item in self._files if item.source_type == SOURCE_TYPE_IMAGE)
            pdf_file_count = len(self._files) - image_file_count
            self._log("INFO", f"扫描到 {pdf_file_count} 个 PDF 文件、{image_file_count} 个图片文件")
            # 只写目录名：整条路径会被日志脱敏换成「[path]」，那一行等于什么都没说，
            # 而完整路径本来就在结果横幅和「打开输出目录」按钮上。
            self._log("INFO", f"输出目录：{Path(output_dir).name}")
            logger.info(
                f"[PDF] 页面以 {PDF_RENDER_DPI_DEFAULT} DPI 渲染为 PNG，图片按模型返回格式输出"
            )
            if self._image_model_missing:
                from core.internal_switches import PDF_SCAN_OVERLAY_FALLBACK, is_enabled

                kept = ("扫描页改为识别文字后原位覆盖，其余需要图像翻译的页将保留原样"
                        if is_enabled(PDF_SCAN_OVERLAY_FALLBACK) else "需要图像翻译的页将保留原样")
                self._log("WARN", f"没有可用的图像翻译模型（{self._image_model_missing}）：{kept}。")
            elif self._settings.pdf.page_generation_concurrency is None and image_start is not None:
                self._log(
                    "INFO",
                    f"同时生成 {min(image_start, concurrency)} 页起，请求顺利时自动加到最多 {concurrency} 页"
                    f"（自动），被限速时自动减少",
                )
            elif self._settings.pdf.page_generation_concurrency is None:
                self._log("INFO", f"同时处理 {concurrency} 页（按所选模型自动设定）")
            else:
                self._log("INFO", f"同时处理 {concurrency} 页（按设置里指定的数量）")
            if self._settings.pdf.generate_compressed_pdf:
                self._log(
                    "INFO",
                    "将生成高清 PDF；有图片页时另生成压缩 PDF",
                )
            else:
                self._log("INFO", "将只生成高清 PDF")
            if getattr(self._settings.pdf, "generate_bilingual_pdf", False):
                self._log("INFO", "另生成一份原文和译文并排的双语对照 PDF")
            if review_enabled:
                self._log("INFO", "已开启逐页审核：每页译图先经逐页审核模型检查，通过后再采用。")
                self._emit_review_status()
            elif self._settings.pdf.review_level == LEVEL_OFF:
                self._log("INFO", "审核档位为「关闭」：图像翻译的页画完直接用，不核对数字和漏译。")

            prepared_files = self._prepare_pdf_files(
                output_dir=output_dir,
                app_managed=app_managed,
            )
            file_records = [prepared.record for prepared in prepared_files]
            with self._page_action_lock:
                self._prepared_files = list(prepared_files)
            # 复用上次的成品页必须发生在这里：页记录一旦建好，_iter_rendered_pages
            # 就会自然跳过这些页，装订、逐页面板、停止/暂停语义全都不用另开分支。
            self._prefill_resume_pages(prepared_files, output_dir=output_dir)
            total_pages = sum(record.page_count for record in file_records)
            self._total_page_count = total_pages
            self._queue.put(
                ProgressMsg(1, 4, "读取文件", len(prepared_files), max(1, len(self._files)))
            )
            self._queue.put(StatusMsg(f"状态：已准备 {len(prepared_files)} 个文件，共 {total_pages} 页。"))
            # 按页自动选择：混合文件里的正文段先用段落重排（选了它时）、再转 Word 翻好，都没成的页
            # 随后按保底方式翻译。它已经是在翻译了，进度记在「翻译」阶段（上面先把「读取文件」报完）。
            self._run_babeldoc_pages(prepared_files, total_pages=total_pages)
            self._run_word_segments(prepared_files, total_pages=total_pages)
            self._emit_page_status()
            for prepared in prepared_files:
                if self._all_file_pages_settled_for_progress(prepared.record):
                    completed = self._settled_file_page_count(prepared.record)
                    self._file_progress.emit(
                        prepared.item.path,
                        "waiting",
                        "generate",
                        completed=completed,
                        total=prepared.record.page_count,
                    )

            while True:
                paused = False
                self._page_actions_open = True
                if total_pages > 0 and self._has_page_work(file_records):
                    paused = self._process_prepared_pages(
                        prepared_files,
                        max_attempts=max_attempts,
                        scheduler=scheduler,
                        review_scheduler=review_scheduler,
                        model_config=model_config,
                        review_model_config=review_model_config,
                        concurrency=page_workers,
                        total_pages=total_pages,
                    )

                # 页面循环是因为暂停才退出的，就一定回到暂停这一步，不能再看一遍暂停标志：
                # 用户在这两步之间点了「继续」，标志已经清掉，会被当成「页都跑完了」直接
                # 去生成文件，没翻的页就再也不翻了。
                if (paused or self._pause_event.is_set()) and self._wait_while_paused():
                    continue  # the page loop takes what was queued meanwhile

                if self._fatal_model_error:
                    fatal_error = self._fatal_model_error
                    if self._fatal_review_model_error:
                        _save_pdf_review_model_availability(
                            self._settings,
                            ok=False,
                            message=self._fatal_review_model_error,
                            signature=review_model_signature,
                            checked_at=datetime.now().isoformat(timespec="seconds"),
                        )

                if not fatal_error:
                    # 图像重绘在重试一次后仍有数字/单位不一致的页，执行双图 OCR 定位替换与原位「待复核」标注
                    self._repair_image_number_mismatch_pages(prepared_files)
                    # 原位替换的页在整份文件的其余页翻完后处理，仍算「翻译」阶段：它的识别、
                    # 翻译和写回占了这类图纸的大部分时间，放到「生成文件」里进度会停在 90%。
                    self._run_inplace_pages_for_translation(prepared_files, total_pages)
                    # 停在原位替换半路：文件不生成（下面按「已停止」收尾），不用再查、再改排已译好的页。
                    if not (self._stop_event.is_set() and self._has_pending_inplace_pages(file_records)):
                        # 段落重排、转 Word 没过才退过来的原位替换页也查一遍，都没过就用毛病最轻的那份
                        self._pick_least_bad_pages(prepared_files)
                        # 版式页原位替换没过检查的，改用段落重排、挑问题少的
                        self._layout_pages_fallback(prepared_files)
                    if self._requeue_failed_word_inplace_pages(prepared_files):
                        continue  # 原位替换也没成功的页回到页面循环，按保底方式翻译
                    self._translate_bookmark_titles(prepared_files)
                # 最后几页跑完、原位替换那段时间里点的单页操作：先做完，再生成文件。
                if self._settle_page_actions(prepared_files, ending=bool(fatal_error)):
                    continue
                has_unfinished_pages = self._has_unfinished_work(file_records)
                # Ending a paused task is terminal even if its last submitted
                # page settled while the user made that choice.
                stopped = (
                    self._stop_event.is_set()
                    and (has_unfinished_pages or self._stop_reason == "end_paused")
                    and not fatal_error
                )
                if not fatal_error:
                    resume_requested = False
                    self._queue.put(ProgressMsg(3, 4, "生成文件", 0, max(1, len(file_records))))
                    # 进度卡标题否则还停在上一句「正在翻译 PDF 页面，已完成 N / N 页」。
                    if not self._stop_event.is_set():
                        self._queue.put(StatusMsg("状态：正在生成输出文件…"))
                    for index, prepared in enumerate(prepared_files, start=1):
                        if stopped and not self._stop_event.is_set() and has_unfinished_pages:
                            resume_requested = True
                            break
                        should_assemble = not stopped or self._record_complete(prepared.record)
                        self._file_progress.emit(
                            prepared.item.path,
                            "active",
                            "generate",
                            completed=self._settled_file_page_count(prepared.record),
                            total=prepared.record.page_count,
                        )
                        self._finalize_file_record(
                            prepared,
                            should_assemble=should_assemble,
                        )
                        completed = self._settled_file_page_count(prepared.record)
                        result = _file_record_to_result(prepared.record)
                        output = str(result.get("output") or "")
                        if prepared.record.status == PDF_OUTPUT_STATE_FAILED:
                            self._file_progress.emit(
                                prepared.item.path,
                                "failed",
                                "generate",
                                completed=completed,
                                total=prepared.record.page_count,
                                result=result,
                            )
                        elif prepared.record.status == PDF_OUTPUT_STATE_STOPPED:
                            self._file_progress.emit(
                                prepared.item.path,
                                "stopped",
                                "generate",
                                completed=completed,
                                total=prepared.record.page_count,
                                result=result,
                            )
                        elif output and Path(output).is_file():
                            self._file_progress.emit(
                                prepared.item.path,
                                "generated",
                                "generate",
                                completed=completed,
                                total=prepared.record.page_count,
                                result=result,
                            )
                        self._queue.put(
                            ProgressMsg(3, 4, "生成文件", index, max(1, len(file_records)))
                        )
                        has_unfinished_pages = self._has_unfinished_work(file_records)
                        if stopped and not self._stop_event.is_set() and has_unfinished_pages:
                            resume_requested = True
                            break
                    if resume_requested:
                        resettable_records = [
                            prepared
                            for prepared in prepared_files
                            if prepared.record.status
                            in {
                                PDF_OUTPUT_STATE_COMPLETED,
                                PDF_OUTPUT_STATE_NEEDS_REVIEW,
                                PDF_OUTPUT_STATE_STOPPED,
                            }
                        ]
                        self._clear_generated_pdf_outputs(prepared_files)
                        for prepared in resettable_records:
                            if prepared.record.status == PDF_OUTPUT_STATE_FAILED:
                                continue
                            finished = self._all_file_pages_settled_for_progress(prepared.record)
                            self._file_progress.emit(
                                prepared.item.path,
                                "waiting",
                                "generate" if finished else "translate",
                                completed=self._settled_file_page_count(prepared.record),
                                total=prepared.record.page_count,
                                result={},
                                force=True,
                            )
                        self._log("INFO", "已中断 PDF 生成并清除旧的输出文件，将继续翻译剩余页面。")
                        continue
                break

            # 转 Word 的文件不逐页翻译，上面「还有没翻完的页」判断不到它们：在收尾时
            # 被停下来的，任务同样算停止，不能报成已完成。
            if (
                not stopped
                and not fatal_error
                and self._stop_event.is_set()
                and any(
                    any(item.get("status") == "stopped" for item in record.word_segments)
                    for record in file_records
                )
            ):
                stopped = True

            if stopped and not fatal_error:
                self._log("WARN", "已停止：已全部翻译的文件均已生成，未翻译完成的文件保留已完成的页面和报告。")
        except ImageModelUnavailableError as exc:
            fatal_error = str(exc)
            _save_image_model_availability(
                self._settings,
                ok=False,
                message=fatal_error,
                signature=model_signature,
                checked_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._log("ERROR", fatal_error)
        except PdfReviewModelUnavailableError as exc:
            fatal_error = str(exc)
            _save_pdf_review_model_availability(
                self._settings,
                ok=False,
                message=fatal_error,
                signature=review_model_signature,
                checked_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._log("ERROR", fatal_error)
        except Exception as exc:  # noqa: BLE001 - task-level failure.
            logger.exception("PDF 翻译任务失败")
            fatal_error = "PDF 翻译任务失败：" + user_facing_reason(
                exc,
                fallback="出现了未预期的问题，已保留已生成的页面素材和报告。",
            )
            self._log("ERROR", fatal_error)

        # An error skips the step above; an ended task must not show pages as still queued.
        self._close_page_actions()
        if (
            not stopped
            and not fatal_error
            and file_records
            and all(text_requests_all_failed(record) for record in file_records)
        ):
            # 每个文件送去翻译的请求都全部失败、一个文件都没生成：任务算失败（与 Excel 相同），
            # 不报「完成」。各文件的原因已逐个写进日志。
            fatal_error = file_records[0].error
        if output_dir is not None:
            summary = self._build_summary(
                output_dir=output_dir,
                started=started,
                file_records=file_records,
                stopped=stopped,
                fatal_error=fatal_error,
            )
            self._queue.put(ProgressMsg(4, 4, "生成文件", 0, 1))
            manifest_path, report_path = write_pdf_manifest_and_report(
                summary, artifact_dir=self._process_work_dir
            )
            self._finished_manifest_path = str(manifest_path)
            logger.info(f"[PDF] 已写入进度记录：{manifest_path.name}")
            self._log("INFO", f"已写入翻译报告：{report_path.name}")
            self._queue.put(ProgressMsg(4, 4, "生成文件", 1, 1))
            # From here on the run thread is finished but the page records, the
            # archive folders and the output directory all stay reachable, which
            # is what lets a finished task still regenerate a single page.
            self._remember_finished_run(
                output_dir=output_dir,
                started=started,
                summary=summary,
                stopped=stopped,
                fatal_error=fatal_error,
            )
            if self._process_artifacts is not None:
                try:
                    process_status = {
                        PDF_OUTPUT_STATE_COMPLETED: "succeeded",
                        PDF_OUTPUT_STATE_NEEDS_REVIEW: "needs_review",
                        PDF_OUTPUT_STATE_STOPPED: "paused",
                        PDF_OUTPUT_STATE_FAILED: "failed",
                    }.get(summary.status, summary.status)
                    self._process_artifacts.finish(process_status)
                except Exception:  # pragma: no cover - retention must not fail delivery
                    logger.debug("[PDF] process artifact finish failed", exc_info=True)

            # 中止和失败也要把逐文件结果和指标交出去（Excel / Word 那两路一直是这么做的）：
            # 停在半路的任务恰恰是最需要看「哪几个文件已经写出来了、有多少页是占位」的时候，
            # 而这里此前只给一句话，任务中心的文件表和指标格全是空的。
            file_results = [_file_record_to_result(record) for record in file_records]
            kpi = _done_kpi(summary)
            image_review = _task_image_review(file_records)
            if stopped:
                self._queue.put(
                    StoppedMsg(
                        message=(
                            # 完整路径会被日志脱敏成字面的「[path]」显示给用户，只报文件夹名。
                            f"PDF 翻译已结束，已生成的页面和报告保存在输出文件夹「{Path(output_dir).name}」。"
                            if self._stop_reason == "end_paused"
                            else f"PDF 翻译已停止，已生成的页面和报告保存在输出文件夹「{Path(output_dir).name}」。"
                        ),
                        output_dir=str(output_dir),
                        report_path=str(report_path),
                        manifest_path=str(manifest_path),
                        files=file_results,
                        kpi=kpi,
                        terms=self._terms_result(),
                        image_review=image_review,
                    )
                )
                return
            if fatal_error and summary.status == PDF_OUTPUT_STATE_FAILED:
                self._queue.put(
                    ErrorMsg(
                        message=fatal_error,
                        output_dir=str(output_dir),
                        report_path=str(report_path),
                        manifest_path=str(manifest_path),
                        files=file_results,
                        kpi=kpi,
                        terms=self._terms_result(),
                        image_review=image_review,
                    )
                )
                return
            self._queue.put(
                DoneMsg(
                    output_dir=str(output_dir),
                    file_results=file_results,
                    elapsed_sec=summary.elapsed_sec,
                    tm_hit_count=0,
                    api_call_count=self._api_call_count,
                    issues=self._task_issues(file_records),
                    report_path=str(report_path),
                    manifest_path=str(manifest_path),
                    kpi=_done_kpi(summary),
                    terms=self._terms_result(),
                    image_review=image_review,
                    # 按了停止、但在飞的页刚好全部跑完：任务是正常完成的，可小结里得留下
                    # 这一下的痕迹，否则用户只看到「已完成 · 全部通过」，不知道自己按的那
                    # 一下有没有截断内容。
                    stop=(
                        {"requested": True, "truncated": False}
                        if self._stop_event.is_set()
                        else {}
                    ),
                )
            )
            return

        if fatal_error:
            self._queue.put(ErrorMsg(message=fatal_error))

    def _prepare_pdf_files(
        self,
        *,
        output_dir: Path,
        app_managed: bool,
    ) -> list[_PreparedPdfFile]:
        prepared_files: list[_PreparedPdfFile] = []
        # 「自动识别场景」：每份 PDF 的文档说明在读文件时就发出去，各文件同时请求，
        # 不等上一份写完；全部读完后再收齐，翻译开始前每份的说明都已就绪。
        profile_executor = (
            ThreadPoolExecutor(max_workers=self._profile_concurrency, thread_name_prefix="pdf-profile")
            if self._profile_requester is not None
            else None
        )
        profile_futures: dict[str, Future[str]] = {}
        try:
            self._prepare_pdf_file_records(
                prepared_files,
                output_dir=output_dir,
                app_managed=app_managed,
                profile_executor=profile_executor,
                profile_futures=profile_futures,
            )
            for source_path, future in profile_futures.items():
                context = wait_result(future, should_stop=self._stop_event.is_set, default="")
                if context:
                    self._document_contexts[source_path] = context
        finally:
            if profile_executor is not None:
                stopped = self._stop_event.is_set()
                profile_executor.shutdown(wait=not stopped, cancel_futures=stopped)
        return prepared_files

    def _prepare_pdf_file_records(
        self,
        prepared_files: list[_PreparedPdfFile],
        *,
        output_dir: Path,
        app_managed: bool,
        profile_executor: ThreadPoolExecutor | None,
        profile_futures: dict[str, Future[str]],
    ) -> None:
        source_layout = SourceLayout([item.path for item in self._files], self._source_root)
        self._same_stem_files = same_stem_files(source_layout.relative(item.path) for item in self._files)
        for index, item in enumerate(self._files, start=1):
            if self._stop_event.is_set():
                remaining = [candidate.path for candidate in self._files[index - 1 :]]
                self._file_progress.emit_many("unstarted", "prepare", remaining)
                break
            self._file_progress.emit(item.path, "active", "prepare")
            # 根外同名的 PDF 各放进来源文件夹名的子文件夹，不互相覆盖（#288）。
            relative_pdf = source_layout.relative(item.path)
            source_copy_path = self._source_copy_path(relative_pdf, output_dir)
            source_copy_path.parent.mkdir(parents=True, exist_ok=True)
            record = PdfFileRecord(
                name=item.path.name,
                source_path=str(item.path),
                relative_path=str(relative_pdf),
                source_type=item.source_type,
                source_copy_path=str(source_copy_path),
                file_id=self._file_progress.file_id(item.path),
            )
            try:
                shutil.copy2(item.path, source_copy_path)
                record.source_pdf_size_bytes = _safe_file_size(source_copy_path)
                record.source_pdf_sha256 = _source_sha256(source_copy_path)
                logger.debug(f"[PDF] [{item.path.name}] 已复制源文件到过程目录")
            except Exception as exc:  # noqa: BLE001 - file-level failure.
                record.status = PDF_OUTPUT_STATE_FAILED
                logger.debug(f"[PDF] 复制源文件失败原始错误：{exc!r}")
                record.error = f"复制源文件失败：{user_facing_reason(exc, fallback='无法将源文件复制到工作文件夹。')}"
                prepared_files.append(
                    self._prepared_file_shell(
                        item,
                        relative_pdf=relative_pdf,
                        record=record,
                        output_dir=output_dir,
                        app_managed=app_managed,
                    )
                )
                self._file_progress.emit(
                    item.path,
                    "failed",
                    "prepare",
                    result=_file_record_to_result(record),
                )
                continue

            if item.source_type == SOURCE_TYPE_IMAGE:
                try:
                    _validate_source_image(item.path)
                    record.page_count = 1
                except Exception as exc:  # noqa: BLE001 - file-level validation failure.
                    record.status = PDF_OUTPUT_STATE_FAILED
                    logger.debug(f"[PDF] 图片读取失败原始错误：{exc!r}")
                    record.error = f"图片读取失败：{user_facing_reason(exc, fallback='无法打开此图片，文件可能已损坏或格式不受支持。')}"
                if record.status != PDF_OUTPUT_STATE_FAILED and self._image_model_missing:
                    record.status = PDF_OUTPUT_STATE_FAILED
                    record.error = _with_sentence_end(
                        "图片只能用图像翻译模型翻译，还没有设置它：" + self._image_model_missing
                    )
                prepared_files.append(
                    self._prepared_file_shell(
                        item,
                        relative_pdf=relative_pdf,
                        record=record,
                        output_dir=output_dir,
                        app_managed=app_managed,
                    )
                )
                if record.status == PDF_OUTPUT_STATE_FAILED:
                    self._file_progress.emit(
                        item.path,
                        "failed",
                        "prepare",
                        result=_file_record_to_result(record),
                    )
                else:
                    self._file_progress.emit(item.path, "waiting", "translate", total=record.page_count)
                self._queue.put(ProgressMsg(1, 4, "读取文件", index, max(1, len(self._files))))
                continue

            closed: set[int] = set()
            try:
                doc = _open_pdf_document(source_copy_path)
                try:
                    record.page_count = len(doc)
                finally:
                    doc.close()
            except Exception as exc:  # noqa: BLE001 - dependency/file-level failure.
                record.status = PDF_OUTPUT_STATE_FAILED
                record.error = _pdf_read_error_message(exc)
            if record.status != PDF_OUTPUT_STATE_FAILED:
                closed = self._prepare_layers(record)
            if record.status != PDF_OUTPUT_STATE_FAILED:
                self._classify_for_route(item, record, closed)
            if (
                record.status != PDF_OUTPUT_STATE_FAILED
                and profile_executor is not None
            ):
                future = self._submit_document_context(
                    profile_executor, source_copy_path if closed else item.path)
                if future is not None:
                    profile_futures[str(item.path)] = future

            prepared_files.append(
                self._prepared_file_shell(
                    item,
                    relative_pdf=relative_pdf,
                    record=record,
                    output_dir=output_dir,
                    app_managed=app_managed,
                )
            )
            if record.status == PDF_OUTPUT_STATE_FAILED:
                self._file_progress.emit(
                    item.path,
                    "failed",
                    "prepare",
                    result=_file_record_to_result(record),
                )
            else:
                self._file_progress.emit(item.path, "waiting", "translate", total=record.page_count)
            self._queue.put(ProgressMsg(1, 4, "读取文件", index, max(1, len(self._files))))

    def _prepare_layers(self, record: PdfFileRecord) -> set[int]:
        """原文副本里默认关着的图层记下开关（core/pdf_layers.py）；返回有这种图层的页。"""
        # 没装组件时下面会重做副本，之后再装上也看不出哪些批注该隐藏
        record.annotations_readable = pdf_component.is_available()
        try:
            closed = prepare_source(Path(record.source_copy_path), _append_page_picture)
        except Exception as exc:  # noqa: BLE001 - 没有图层的文件照常翻译，其余这一份记失败
            logger.opt(exception=exc).warning("[PDF] 检查图层出错")
            if has_layers(Path(record.source_copy_path)):
                record.status = PDF_OUTPUT_STATE_FAILED
                record.error = ("没能检查这份 PDF 的图层。原文里可能有关着的图层，继续翻译会把藏着的内容显示出来，"
                                "所以没有翻译。请用 PDF 阅读器打开原文，另存一份再翻译。")
            return set()
        if closed:
            self._log("INFO", f"[{record.name}] 第 {'、'.join(map(str, sorted(closed)))} 页有默认关着的图层："
                              "里面的内容不翻译，译文里也不显示。")
        return closed

    def _classify_for_route(self, item: PdfFileItem, record: PdfFileRecord, closed: set[int]) -> None:
        """翻译方式不是整页图像翻译时，读文件判断类型，决定整份转 Word 还是逐页处理。"""
        pdf_settings = self._settings.pdf
        if getattr(pdf_settings, "translation_route", "image") == "image":
            return
        kind = classify_document(item.path, is_oversized=exceeds_word_page)
        # 转 Word、段落重排都会重排整页，留不住关着的图层：这些文字页和图纸一样用原位替换
        kind.pages = [replace(page, kind=KIND_DRAWING, layout=False) if page.kind == KIND_TEXT and page.page_number in closed
                      else page for page in kind.pages]
        self._document_kinds[str(item.path)] = kind
        record.document_kind = kind.kind
        label = _DOCUMENT_KIND_LABELS.get(kind.kind, "")
        if label:
            self._log("INFO", f"[{record.name}] 判断为{label}，按页处理。")

    def _page_kind(self, source_path: str, page_index: int) -> str:
        kind = self._document_kinds.get(source_path)
        if kind is None or page_index >= len(kind.pages):
            return ""
        return kind.pages[page_index].kind

    def _source_copy_path(self, relative_pdf: Path, output_dir: Path) -> Path:
        root = self._process_work_dir or output_dir
        if relative_pdf.as_posix() in self._same_stem_files:
            # 只差大小写的两份源文件，在不分大小写的磁盘上会是同一个副本。
            return same_name_dir(root, relative_pdf) / relative_pdf.name
        return root / relative_pdf

    def _prepared_file_shell(
        self,
        item: PdfFileItem,
        *,
        relative_pdf: Path,
        record: PdfFileRecord,
        output_dir: Path,
        app_managed: bool,
    ) -> _PreparedPdfFile:
        # Source copies, page PNGs and review candidates are process artifacts;
        # only assembled PDFs and translated standalone images belong in the
        # user's delivery directory.
        work_output_dir = self._process_work_dir or output_dir
        record.source_copy_path = str(self._source_copy_path(relative_pdf, output_dir))
        separate = relative_pdf.as_posix() in self._same_stem_files
        source_pages_dir, translated_pages_dir = resolve_pdf_page_archive_dirs(
            work_output_dir,
            relative_pdf,
            separate=separate,
        )
        review_candidates_dir = resolve_pdf_review_candidates_dir(work_output_dir, relative_pdf, separate=separate)
        source_pages_dir.mkdir(parents=True, exist_ok=True)
        translated_pages_dir.mkdir(parents=True, exist_ok=True)
        if self._settings.pdf.review_enabled:
            review_candidates_dir.mkdir(parents=True, exist_ok=True)
        output_source_name = item.path.name
        if (
            item.source_type != SOURCE_TYPE_IMAGE
            and self._settings.pdf_output.translate_output_filename
        ):
            original_stem = item.path.stem
            if original_stem not in self._translated_pdf_names:
                if not self._output_name_engine_failed and self._output_name_engine is None:
                    try:
                        from core.engine_dispatcher import build_role_engine

                        self._output_name_engine = build_role_engine(self._settings, "translation")
                    except Exception as exc:
                        self._output_name_engine_failed = True
                        logger.debug(f"[PDF] 文件名翻译模型不可用：{exc!r}")
                translated_stem = (
                    translate_output_stem(
                        self._output_name_engine,
                        original_stem,
                        self._settings.pdf.target_lang,
                        "auto",
                    )
                    if self._output_name_engine is not None
                    else original_stem
                )
                self._translated_pdf_names[original_stem] = translated_stem
                if translated_stem == original_stem:
                    self._log("WARN", f"[{item.path.name}] 输出文件名未获得可用译名，沿用原名。")
            output_source_name = self._translated_pdf_names[original_stem] + item.path.suffix
        translated_pdf_path, compressed_pdf_path, bilingual_pdf_path = resolve_translated_pdf_output_paths(
            output_dir / relative_pdf.parent,
            output_source_name,
            self._settings.pdf.target_lang,
            self._settings,
            app_managed=app_managed,
            assigned=self._assigned_pdf_outputs if item.source_type != SOURCE_TYPE_IMAGE else None,
        )
        return _PreparedPdfFile(
            output_source_name=output_source_name,
            item=item,
            relative_pdf=relative_pdf,
            record=record,
            source_pages_dir=source_pages_dir,
            translated_pages_dir=translated_pages_dir,
            review_candidates_dir=review_candidates_dir,
            translated_pdf_path=translated_pdf_path,
            compressed_pdf_path=compressed_pdf_path,
            app_managed=app_managed,
            final_output_dir=output_dir,
            bilingual_pdf_path=bilingual_pdf_path,
        )

    def _prefill_resume_pages(
        self,
        prepared_files: list[_PreparedPdfFile],
        *,
        output_dir: Path,
    ) -> None:
        """Adopt the finished pages of the previous output package.

        The resume directory is only ever read: every adopted page is copied into
        this task's own archive first, so the historical package stays untouched
        and every path the page panel and the assembler see still resolves inside
        this task's own folders.  Any doubt about that package — missing manifest,
        different target language, a source file that changed since — degrades to
        a normal full translation with a log line, never to a task error.
        """
        if not self._resume_output_dir:
            return
        resume_path = Path(self._resume_output_dir)
        manifests = list(pdf_resume_manifests(resume_path, current=self._process_work_dir))
        if _path_is_within(resume_path, Path(output_dir)) or _path_is_within(
            Path(output_dir), resume_path
        ):
            # 译文放回源文件夹时，上次和这次本来就是同一个文件夹；页图在各自的过程目录里，互不相干。
            # 只有旧版把页图存在输出文件夹里的，才会和这次的输出混在一起。
            apart = pdf_manifests_apart(manifests, resume_path)
            if manifests and not apart:
                self._log("WARN", "继续上次翻译：上次的输出文件夹与本次重叠，本次将全部重新翻译。")
                return
            manifests = apart
        if not manifests:
            self._log(
                "WARN",
                "继续上次翻译：无法读取上次输出文件夹中的进度记录（可能已被移动、删除或损坏），本次将全部重新翻译。",
            )
            return
        current_lang = str(self._settings.pdf.target_lang or "")
        languages = [str(item.get("target_lang") or "") for item in manifests]
        if current_lang and all(language and language != current_lang for language in languages):
            self._log(
                "WARN",
                f"继续上次翻译：上次的目标语言（{languages[0]}）与本次（{current_lang}）不一致，本次将全部重新翻译。",
            )
            return
        # 过程目录 → 那次能沿用的页：几份文件可能分别接着不同的任务。
        reusable_by_run: dict[str, dict[str, list[ResumePageSource]]] = {}

        total_pages = 0
        total_reused = 0
        for prepared in prepared_files:
            record = prepared.record
            total_pages += max(0, int(record.page_count or 0))
            if record.status == PDF_OUTPUT_STATE_FAILED or record.page_count <= 0:
                continue
            key = Path(record.relative_path).as_posix()
            found = find_pdf_resume_file(
                manifests, key, Path(record.source_copy_path), current_lang,
                current_digest=record.source_pdf_sha256 or None, current_size=record.source_pdf_size_bytes,
            )
            if found is None:
                continue
            manifest, entry, unchanged = found
            process_dir = str(manifest["_resume_process_dir"])
            resume_archive_path = Path(process_dir)
            manifest_files = _resume_manifest_files(manifest)
            if process_dir not in reusable_by_run:
                try:
                    reusable_by_run[process_dir] = reusable_pdf_pages(manifest, resume_archive_path)
                except Exception as exc:  # noqa: BLE001 - resume is best-effort by design.
                    logger.debug(f"[PDF] 读取上次输出页存档失败原始错误：{exc!r}")
                    self._log("WARN", "继续上次翻译：无法读取上次输出的页面存档，本次将全部重新翻译。")
                    reusable_by_run[process_dir] = {}
            if unchanged and _resume_int(entry.get("page_count")) == record.page_count:
                self._remember_corrections(record, entry)
            pages = reusable_by_run[process_dir].get(key) or []
            if not pages:
                if _resume_pages_were_shared(manifest_files, key, resume_archive_path):
                    self._log(
                        "WARN",
                        f"[{record.name}] 继续上次翻译：上次有同名文件（只差扩展名、大小写或特殊符号），页图存在同一处，"
                        "无法确认属于哪一份，此文件将重新翻译。",
                    )
                continue
            previous_page_count = _resume_int(entry.get("page_count"))
            if previous_page_count != record.page_count:
                self._log(
                    "WARN",
                    f"[{record.name}] 继续上次翻译：源文件现有 {record.page_count} 页，上次记录为 {previous_page_count} 页，"
                    "此文件将全部重新翻译。",
                )
                continue
            if not unchanged:
                self._log(
                    "WARN",
                    f"[{record.name}] 继续上次翻译：无法确认源文件与上次一致，此文件将全部重新翻译。",
                )
                continue
            reused = self._adopt_resume_pages(prepared, pages)
            if reused:
                record.bookmark_titles = dict(titles) if isinstance(titles := entry.get("bookmark_titles"), dict) else {}
                total_reused += reused
                self._log(
                    "INFO",
                    f"[{record.name}] 继续上次翻译：复用上次已完成的 {reused} 页，"
                    f"本次仅需生成 {max(0, record.page_count - reused)} 页。",
                )

        if not total_reused:
            self._log("INFO", "继续上次翻译：上次输出中没有可复用的已完成页面，本次将全部重新翻译。")
            return
        with self._page_status_lock:
            # 复用页按「已提交且已完成」记账，和大幅面跳过页同一条口径，否则「N/M 已完成」
            # 会永远差这几页。它们没有调用过模型，_api_call_count 不动。
            self._submitted_page_count += total_reused
            self._completed_page_count += total_reused
            self._emit_page_status_locked()
        self._log(
            "INFO",
            f"继续上次翻译：复用上次已完成的 {total_reused} 页，"
            f"本次仅需生成 {max(0, total_pages - total_reused)} 页（复用的页面不调用模型）。",
        )

    def _adopt_resume_pages(
        self,
        prepared: _PreparedPdfFile,
        pages: list[ResumePageSource],
    ) -> int:
        record = prepared.record
        existing = {page.page_number for page in record.pages}
        adopted = 0
        for source in pages:
            if source.page_number in existing:
                continue
            target = prepared.translated_pages_dir / source.translated_image_path.name
            try:
                prepared.translated_pages_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source.translated_image_path, target)
            except Exception as exc:  # noqa: BLE001 - the page is simply re-translated.
                logger.debug(f"[PDF] 复用上次译图失败原始错误：{exc!r}")
                self._log(
                    "WARN",
                    f"[{record.name}] 继续上次翻译：第 {source.page_number} 页的旧译图复制失败，此页将重新生成。",
                )
                continue
            source_copy = ""
            if source.source_image_path is not None:
                # 源页图只影响逐页面板的原文/译文对照，缺了不影响装订，所以失败不退页。
                try:
                    prepared.source_pages_dir.mkdir(parents=True, exist_ok=True)
                    source_target = prepared.source_pages_dir / source.source_image_path.name
                    shutil.copy2(source.source_image_path, source_target)
                    source_copy = str(source_target)
                except Exception as exc:  # noqa: BLE001 - cosmetic copy only.
                    logger.debug(f"[PDF] 复用上次源页图失败原始错误：{exc!r}")
            notes, reviewed = reused_notes(source.reviewed, review_enabled=self._settings.pdf.review_enabled)
            record.pages.append(
                PdfPageRecord(
                    page_number=source.page_number,
                    source_image_path=source_copy,
                    file_name=record.name,
                    translated_image_path=str(target),
                    # 复用页这一次没有调用过模型：attempts 记 1、审核记「未审核」，
                    # 否则上一轮的重试数和审核数会被算进这一轮的指标里。
                    attempts=1,
                    ratio_letterboxed=source.ratio_letterboxed,
                    render_dpi=source.render_dpi,
                    source_width_px=source.source_width_px,
                    source_height_px=source.source_height_px,
                    output_width_px=source.output_width_px,
                    output_height_px=source.output_height_px,
                    page_width_pt=source.page_width_pt,
                    page_height_pt=source.page_height_pt,
                    inplace_review_items=list(source.review_items),
                    check_notes=notes,
                    reviewed=reviewed,
                    **{"status": "success", **copy.deepcopy(source.state)},
                )
            )
            page, key = record.pages[-1], (str(record.source_path), source.page_number)
            if page.scan_rotation:  # 沿用的译图是扶正过的，装配时照样要转回去
                self._scan_page_rotations[key] = page.scan_rotation
            if page.corrections:
                record.corrections_waiting.pop(str(source.page_number), None)
                # 自动修补只认得原来读到的数字，会把改正过的改回去
                self._ocr_repaired_images.add((*key, str(target)))
            review = review_of_reused_page(page)
            if review is not None:  # 复核页是照着它附的，上一次任务的没有留下来
                self.__dict__.setdefault("_image_page_reviews", {})[key] = review
            existing.add(source.page_number)
            adopted += 1
        if adopted:
            record.pages.sort(key=lambda item: item.page_number)
        return adopted

    def _process_prepared_pages(
        self,
        prepared_files: list[_PreparedPdfFile],
        *,
        max_attempts: int,
        scheduler: WeightedApiScheduler,
        review_scheduler: WeightedApiScheduler,
        model_config,
        review_model_config,
        concurrency: int,
        total_pages: int,
    ) -> bool:
        """Translate the pages not yet done; return True when it left because of a pause."""
        futures: dict[Any, tuple[_PreparedPdfFile, PdfPageRecord]] = {}
        max_pending = max(1, concurrency + PDF_PAGE_RENDER_AHEAD_COUNT)
        # 内存再紧也不少于这几页：扫描件的整份说明要等前几页都读完字才写，少了会互相等。
        fewest_pages = max(1, min(SCENE_PAGES, concurrency))
        producer_done = False
        stop_logged = False
        self._pages_put_back = False
        self._pages_left = True
        page_iter = self._iter_rendered_pages(prepared_files)
        # 起点不是 0：续译复用的页在进这里之前就已经记完成了，写 0 会让进度条先跳回去。
        self._push_translation_progress(total_pages)
        # 有页在生成、却很久没有一页返回时，运行日志说一声在等几页（与逐批日志同一套）。
        wait_notice = RequestWaitNotice(
            self._log,
            self._page_requests,
            template=PDF_PAGE_WAIT_TEMPLATE,
            thread_name="pdf-page-wait-log",
        )
        # 计划事件把「上次返回」的起点拨到现在：前面渲染、续译核对花的时间不算等待。
        self._page_requests.on_event(
            BatchRequestEvent(BATCH_EVENT_PLAN, batch_total=total_pages, items=total_pages, concurrency=concurrency)
        )
        wait_notice.start()

        try:
            with ThreadPoolExecutor(max_workers=concurrency) as executor:
                while not producer_done or futures:
                    if not self._stop_event.is_set() and not self._pause_event.is_set():
                        self._apply_waiting_skips(prepared_files, futures.values())
                    while (
                        not self._stop_event.is_set()
                        and not self._pause_event.is_set()
                        # 内存紧时少开新页；已经在做的页照常做完。
                        and len(futures) < max(
                            fewest_pages, parallel_pages(self._page_slots(concurrency, max_pending)))
                    ):
                        # 用户点了「立即重试」的页先跑，再接着往后翻。
                        requeued = self._next_requeued_page(prepared_files, futures.values(), concurrency)
                        if requeued is None and producer_done:
                            break
                        try:
                            prepared, page_record = requeued or next(page_iter)
                        except StopIteration:
                            producer_done = True
                            self._pages_left = False
                            self._scan_scene_close()
                            if self._retries_for_reader:
                                continue  # 让到最后的重试现在轮到了
                            break
                        # 扫描件的整份说明：前面文件的页都提交完了，不足几页的按实际页数写（core/pdf_scan_scene.py）
                        # 重试的页不算：它可能属于前面的文件，不能替正在提交的文件收口。
                        if requeued is None:
                            self._scan_scene_close(keep=str(prepared.record.source_path))
                        if prepared.record.status == PDF_OUTPUT_STATE_FAILED:
                            continue
                        self._file_progress.emit(
                            prepared.item.path,
                            "active",
                            "translate",
                            completed=self._settled_file_page_count(prepared.record),
                            total=prepared.record.page_count,
                        )
                        prepared.record.pages.append(page_record)
                        # 转 Word 的页带说明只有一种情况：段落重排没用上。那一步已按原因把这些页合成一行记过，
                        # 这里不再逐页重复（没装组件时整份文件每页一行）。
                        if page_record.route_note and not page_record.word_requested:
                            self._log(
                                "WARN",
                                f"[{prepared.record.name}] 第 {page_record.page_number} 页：{page_record.route_note}。",
                            )
                        if page_record.skipped_oversize:
                            # 大幅面页：不进 executor.submit，直接按「已提交且已
                            # 完成」记账，否则「N/M 已完成」的进度会永远差这几页。
                            long_mm = _pt_to_mm(
                                max(page_record.page_width_pt, page_record.page_height_pt)
                            )
                            short_mm = _pt_to_mm(
                                min(page_record.page_width_pt, page_record.page_height_pt)
                            )
                            if page_record.kept_reason:
                                self._log(
                                    "WARN",
                                    f"[{prepared.record.name}] 第 {page_record.page_number} 页：{page_record.kept_reason}。",
                                )
                            elif page_record.word_requested or page_record.babeldoc_status == "done":
                                pass  # 转 Word、段落重排都已译好，开工前那一行日志说过了
                            elif page_record.inplace_requested:
                                self._log(
                                    "INFO",
                                    f"[{prepared.record.name}] 第 {page_record.page_number} 页（{short_mm:.0f}×{long_mm:.0f} mm）"
                                    "将原位替换，在整份文件翻译完后处理。",
                                )
                            elif page_record.blank_page:
                                self._log(
                                    "INFO",
                                    f"[{prepared.record.name}] 第 {page_record.page_number} 页是空白页，"
                                    "原页将直接放入输出 PDF。",
                                )
                            else:
                                # 按设置原样保留：写真实原因（图纸、扫描页、大幅面），不再一律说成大幅面（反馈 #34）。
                                reason = (page_record.kept_by_setting
                                          or f"为大幅面（{short_mm:.0f}×{long_mm:.0f} mm），不予翻译")
                                self._log(
                                    "INFO",
                                    f"[{prepared.record.name}] 第 {page_record.page_number} 页{reason}，"
                                    "原页将直接放入输出 PDF。",
                                )
                            self._record_page_submitted()
                            self._record_page_completed(page_record)
                            self._retry_answered(prepared, page_record)
                            self._emit_file_page_progress(
                                prepared,
                                outstanding=self._file_outstanding_future_count(prepared, futures),
                            )
                            self._push_translation_progress(total_pages)
                            continue
                        if page_record.status == "placeholder_pending":
                            # 渲染阶段就坏掉的页：没有源页图可以交给模型，直接按
                            # 「已提交且已失败」记账，走占位页流程，不占用重试和配额。
                            self._record_page_submitted()
                            self._record_page_placeholder(page_record)
                            self._record_page_completed(page_record)
                            self._retry_answered(prepared, page_record)
                            self._emit_file_page_progress(
                                prepared,
                                outstanding=self._file_outstanding_future_count(prepared, futures),
                            )
                            self._push_translation_progress(total_pages)
                            continue
                        self._log(
                            "INFO",
                            f"[{prepared.record.name}] 第 {page_record.page_number} 页已渲染",
                            visible=False,
                        )
                        # 「先读字、翻好再画」：没装「PDF 处理组件」时文字层在这个线程里先读好（pdfium）
                        self._prefetch_page_text_layer(
                            page_record, prepared.record.source_path, prepared.record.source_type
                        )
                        generate: Any = self._generate_page_with_retries
                        extra: dict[str, Any] = {}
                        if self._screenshot_inplace_wanted(prepared, page_record):
                            # 截图：先试文字识别 + 原位替换，不成再交图像模型（core/pdf_screenshot.py）
                            generate = self._screenshot_or_generate
                            extra["screenshot_name"] = prepared.record.name
                            extra["screenshot_source_path"] = prepared.record.source_path
                        elif requeued is None:
                            self._scan_scene_gate_for_submit(
                                prepared.record.source_path, concurrency, page_record.page_number)
                        future = executor.submit(
                            carry_meter(generate),
                            page_record,
                            prepared.record.page_count,
                            prepared.translated_pages_dir,
                            prepared.review_candidates_dir,
                            max_attempts,
                            scheduler,
                            review_scheduler,
                            model_config,
                            review_model_config,
                            source_type=prepared.record.source_type,
                            document_context=self._document_contexts.get(prepared.record.source_path, ""),
                            page_source=prepared.record.source_path,
                            **extra,
                        )
                        futures[future] = (prepared, page_record)
                        self._file_progress.emit(
                            prepared.item.path,
                            "active",
                            "translate",
                            completed=self._settled_file_page_count(prepared.record),
                            total=prepared.record.page_count,
                        )
                        self._record_page_submitted()
                        self._log(
                            "INFO",
                            f"[{prepared.record.name}] 第 {page_record.page_number} 页已提交图像生成",
                            visible=False,
                        )

                    if self._stop_event.is_set() and not stop_logged:
                        stop_logged = True
                        self._stop_wait_started_at = time.monotonic()
                        self._log("WARN", "正在停止：不再开始新的页面，正在等待处理中的页面结束。")
                        self._emit_stop_wait_status(force=True)
                    elif self._stop_event.is_set() and stop_logged:
                        # 等待期间没有任何页跑完也要让状态行往前走（见 _stop_wait_status）。
                        self._emit_stop_wait_status()
                    elif not self._stop_event.is_set() and stop_logged:
                        stop_logged = False
                        self._stop_wait_started_at = None

                    if self._pause_event.is_set() and not futures:
                        for prepared in prepared_files:
                            if not self._record_has_all_pages_finished(prepared.record):
                                self._file_progress.emit(
                                    prepared.item.path,
                                    "paused",
                                    "translate",
                                    completed=self._settled_file_page_count(prepared.record),
                                    total=prepared.record.page_count,
                                )
                        return True

                    if not futures:
                        if producer_done or self._stop_event.is_set():
                            break
                        # 上面因为暂停没有再提交新页，可还没走到暂停检查用户就点了「继续」：
                        # 回到循环开头接着提交，不能当成全部页面都处理完了退出。
                        continue

                    done, _ = wait(
                        list(futures.keys()),
                        timeout=0.2,
                        return_when=FIRST_COMPLETED,
                    )
                    for future in done:
                        prepared, page_record = futures.pop(future)
                        try:
                            updated = future.result()
                            _copy_page_record(updated, page_record)
                        except ImageModelUnavailableError as exc:
                            if page_record.status not in {"success", "emergency_normalized"}:  # 已交付画好的一版时留着它
                                page_record.status = PDF_OUTPUT_STATE_FAILED
                                page_record.error = str(exc)
                            page_record.attempts = max(1, page_record.attempts)
                            self._stop_event.set()
                            self._fatal_model_error = str(exc)
                            raise
                        except PdfReviewModelUnavailableError as exc:
                            if page_record.status not in {"success", "emergency_normalized"}:  # 已交付画好的一版时留着它
                                page_record.status = PDF_OUTPUT_STATE_FAILED
                                page_record.error = str(exc)
                            page_record.attempts = max(1, page_record.attempts)
                            self._stop_event.set()
                            self._fatal_model_error = str(exc)
                            self._fatal_review_model_error = str(exc)
                            raise
                        except Exception as exc:  # noqa: BLE001 - page-level unknown failure.
                            logger.debug(
                                f"[PDF] 第 {page_record.page_number} 页失败原始错误：{exc!r}"
                            )
                            page_record.status = "placeholder_pending"
                            page_record.placeholder = True
                            page_record.error = user_facing_reason(
                                exc,
                                fallback="这一页处理失败，已改为失败占位页。",
                            )
                            page_record.attempts = max_attempts
                            self._record_page_placeholder(page_record)
                        if self._retry_worse(page_record):
                            self._restore_retry(prepared, page_record.page_number)
                            self._page_finished(str(prepared.record.source_path), page_record)
                            self._push_translation_progress(total_pages)
                            continue
                        if (
                            page_record.status == PDF_PAGE_STATUS_STOPPED_UNSTARTED
                            or self._retry_withdrawn(page_record)
                        ):
                            # 中止时没跑出结果的页：撤掉页记录，让它回到「还没开始」。
                            # 这是「文件是否全部页面已完成」唯一的判据，也是报告里
                            # 「未开始页数」的来源。
                            # 重试的页例外：放回原来的结果。断网等待中暂停时也走这里。
                            self._take_back_page(prepared, page_record)
                            self._push_translation_progress(total_pages)
                            continue
                        self._record_page_completed(page_record)
                        self._retry_answered(prepared, page_record)
                        self._page_delivered(prepared, page_record)
                        self._emit_file_page_progress(
                            prepared,
                            outstanding=self._file_outstanding_future_count(prepared, futures),
                        )
                        self._push_translation_progress(total_pages)

            for prepared in prepared_files:
                if prepared.record.status == PDF_OUTPUT_STATE_FAILED:
                    self._file_progress.emit(
                        prepared.item.path,
                        "failed",
                        "extract",
                        completed=self._settled_file_page_count(prepared.record),
                        total=prepared.record.page_count,
                        result=_file_record_to_result(prepared.record),
                    )

        finally:
            try:
                # 挂起在 yield 上的生成器里还开着源 PDF 的 pdfium 句柄；致命异常路径
                # 下异常回溯与 done/future 会形成引用循环，不在这里显式关闭的话，
                # source.pdf 在 Windows 上会一直占着句柄直到下一次循环 GC。
                page_iter.close()
            finally:
                # 致命错误（模型/审核模型不可用）是直接 raise 出去的，收敛循环再也回不来；
                # 还在飞的页由执行器 __exit__ 等回来，工作线程就地把它们标成
                # stopped_unstarted。这个状态只是「撤回这条页记录」的内部信号，一旦跟着
                # 异常留在 record.pages 里，就会被写进清单、送进逐页面板——前端不认识它，
                # 会把一张连译文图都没有的页显示成「已跑完·未审核」，报告的「未开始页面」
                # 也漏计。所以不论从哪条路离开，都在这里统一撤干净。
                self._settle_retries(prepared_files, futures)
                self._discard_stopped_pages(prepared_files)
                self._pages_left = False
                wait_notice.stop()
        # 断网等待中暂停、又马上继续：放回去的页要再走一遍，不能当成全部跑完。
        return self._pages_put_back

    @staticmethod
    def _page_render_phase(record: PdfFileRecord) -> str:
        """File-progress phase while one of this file's pages is being rendered.

        Only the first page reads as「渲染页面」. Pages are rendered one at a time
        between translations, so reporting every render would flip the file's
        chip between「渲染页面」and「翻译内容」for each page of a long PDF.
        """
        return "translate" if record.pages else "render"

    def _pending_inplace_pages(self) -> list[tuple[str, PdfPageRecord]]:
        """原位替换的页：已经按「已完成」记了账（见大幅面页那条快速路径），其实还没处理。"""
        return [
            (str(prepared.item.path), page)
            for prepared in list(self._prepared_files)
            if prepared.record.status != PDF_OUTPUT_STATE_FAILED
            for page in list(prepared.record.pages)
            if page.inplace_requested and not page.inplace_status
        ]

    def _translation_progress_units(self) -> float:
        """「翻译」阶段完成了多少页：返回的页数，原位替换的页按真正做完的份额算。"""
        units = float(self._completed_page_count)
        for key, page in self._pending_inplace_pages():
            units -= 1.0 - self._inplace_page_fraction.get((key, page.page_number), 0.0)
        return max(0.0, units)

    def _send_translation_progress(self, units: float, total_pages: int) -> None:
        """「翻译」阶段的进度，按千分之一报；只进不退（并发的回调可能乱序到达）。"""
        value = int(round(1000 * min(1.0, max(0.0, units / max(1, total_pages)))))
        with self._page_status_lock:
            if value <= self._translate_progress_reached:
                return
            self._translate_progress_reached = value
        self._queue.put(ProgressMsg(2, 4, "翻译", value, 1000))

    def _push_translation_progress(self, total_pages: int) -> None:
        """Emit the "N / total 已完成" progress pair used by both the normal
        future-completion path and the skipped-oversize-page fast path."""
        units = self._translation_progress_units()
        self._send_translation_progress(units, total_pages)
        if self._stop_event.is_set():
            self._emit_stop_wait_status(force=True)
            return
        # 原位替换还没做完的页不算「已完成」。
        done = self._completed_page_count - len(self._pending_inplace_pages())
        self._queue.put(
            StatusMsg(
                f"状态：正在翻译 PDF 页面，已完成 {max(0, done)} / {total_pages} 页。"
            )
        )

    def _iter_rendered_pages(self, prepared_files: list[_PreparedPdfFile], *, only_page: int | None = None):
        needs_pdf_rendering = any(
            prepared.record.source_type != SOURCE_TYPE_IMAGE
            and prepared.record.status != PDF_OUTPUT_STATE_FAILED
            and prepared.record.page_count > 0
            for prepared in prepared_files
        )
        if needs_pdf_rendering:
            try:
                _load_pdfium()
            except Exception as exc:  # noqa: BLE001 - dependency failure.
                for prepared in prepared_files:
                    if prepared.record.source_type != SOURCE_TYPE_IMAGE and prepared.record.page_count:
                        prepared.record.status = PDF_OUTPUT_STATE_FAILED
                        logger.debug(f"[PDF] PDF 渲染组件不可用原始错误：{exc!r}")
                        prepared.record.error = (
                            "PDF 页面渲染组件加载失败，无法处理 PDF；请重新安装程序后重试。"
                        )
                return

        for prepared in prepared_files:
            record = prepared.record
            if record.status == PDF_OUTPUT_STATE_FAILED or record.page_count <= 0:
                continue
            self._file_progress.emit(
                prepared.item.path,
                "active",
                self._page_render_phase(record),
                completed=self._settled_file_page_count(record),
                total=record.page_count,
            )
            if record.source_type == SOURCE_TYPE_IMAGE:
                existing_pages = {page.page_number for page in record.pages}
                if 1 in existing_pages:
                    continue
                try:
                    yield (
                        prepared,
                        self._render_source_image(
                            prepared.item.path,
                            source_pages_dir=prepared.source_pages_dir,
                            file_name=record.name,
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - file-level render failure.
                    record.status = PDF_OUTPUT_STATE_FAILED
                    logger.debug(f"[PDF] 图片读取失败原始错误：{exc!r}")
                    record.error = f"图片读取失败：{user_facing_reason(exc, fallback='无法打开此图片，文件可能已损坏或格式不受支持。')}"
                    self._log("ERROR", f"[{record.name}] {record.error}")
                continue
            try:
                doc = _open_pdf_document(Path(record.source_copy_path))
                try:
                    existing_pages = {page.page_number for page in record.pages}
                    if existing_pages and only_page is None:
                        remaining_count = max(0, record.page_count - len(existing_pages))
                        self._log(
                            "INFO",
                            f"[{record.name}] 已跳过已完成页面 {len(existing_pages)} 页，继续处理剩余 {remaining_count} 页。",
                        )
                    for page_index in range(record.page_count):
                        page_number = page_index + 1
                        if page_number in existing_pages or only_page not in (None, page_number):
                            continue
                        self._file_progress.emit(
                            prepared.item.path,
                            "active",
                            self._page_render_phase(record),
                            completed=self._settled_file_page_count(record),
                            total=record.page_count,
                        )
                        try:
                            page_record = self._render_source_page(
                                doc,
                                page_index=page_index,
                                page_count=record.page_count,
                                source_pages_dir=prepared.source_pages_dir,
                                file_name=record.name,
                                source_pdf=record.source_copy_path,
                                source_path_key=str(prepared.item.path),
                            )
                        except Exception as exc:  # noqa: BLE001 - one broken page only costs that page.
                            # 一页对象损坏绝不能拖垮整份文件：第 180 页读不出来，
                            # 前 179 页已经翻译好的结果照样要装配成 PDF。坏页走
                            # 占位页流程，文件整体标 needs_review。
                            page_record = self._broken_page_record(
                                doc,
                                page_index=page_index,
                                file_name=record.name,
                                error=exc,
                            )
                            self._log(
                                "ERROR",
                                f"[{record.name}] 无法读取第 {page_number} 页，已改为失败占位页，其余页面继续处理："
                                f"{user_facing_reason(exc, fallback='无法从源文件读取此页。')}",
                            )
                        yield (prepared, page_record)
                finally:
                    doc.close()
            except Exception as exc:  # noqa: BLE001 - file-level render failure.
                record.status = PDF_OUTPUT_STATE_FAILED
                logger.debug(f"[PDF] PDF 渲染失败原始错误：{exc!r}")
                record.error = f"PDF 页面读取失败：{user_facing_reason(exc, fallback='无法读取此 PDF 的页面。')}"
                self._log("ERROR", f"[{record.name}] {record.error}")

    def _broken_page_record(
        self,
        doc,
        *,
        page_index: int,
        file_name: str,
        error: BaseException,
    ) -> PdfPageRecord:
        """Build the placeholder-bound record for a page that would not render.

        The page geometry still has to be plausible, or assembly would emit a
        0×0 page: try the page's own size first, fall back to A4 portrait.
        """
        width_pt, height_pt = PDF_A4_SHORT_EDGE_PT, PDF_A4_LONG_EDGE_PT
        try:
            page = doc.get_page(page_index)
            try:
                size = page.get_size()
            finally:
                page.close()
            if size and float(size[0]) > 0 and float(size[1]) > 0:
                width_pt, height_pt = float(size[0]), float(size[1])
        except Exception:  # noqa: BLE001 - the page is broken; defaults are the point.
            pass
        scale = _pdf_render_scale()
        return PdfPageRecord(
            page_number=page_index + 1,
            source_image_path="",
            file_name=file_name,
            status="placeholder_pending",
            placeholder=True,
            error=f"页面读取/渲染失败：{user_facing_reason(error, fallback='无法从源文件读取此页。')}",
            source_width_px=int(max(1, round(width_pt * scale))),
            source_height_px=int(max(1, round(height_pt * scale))),
            page_width_pt=float(width_pt),
            page_height_pt=float(height_pt),
        )

    def _failed_because_text_requests_all_failed(self, record: PdfFileRecord) -> bool:
        """送去翻译的每一处都因为请求失败没拿到译文、一页都没翻成：这个文件算失败，
        不拼出一份原样的 PDF（core/pdf_task_report.text_requests_all_failed）。"""
        failed_requests = text_requests_all_failed(record)
        if not failed_requests:
            return False
        record.status = PDF_OUTPUT_STATE_FAILED
        record.error = nothing_translated_message(failed_requests, self._text_failure_reason)
        self._log("ERROR", f"[{record.name}] {record.error}")
        return True

    def _finalize_file_record(
        self,
        prepared: _PreparedPdfFile,
        *,
        should_assemble: bool,
        keep_compressed_output: bool = False,
    ) -> None:
        """``keep_compressed_output``：换回上一版用。这次装配必须重建压缩版
        （只要任务原本有压缩版，压缩开关事后关掉也照建），没建成时不清旧的那份，
        由调用方把整次换回判失败、原样回滚。"""
        record = prepared.record
        # 中止和失败这两条路以前直接 return，逐页计数一次都没刷新过：清单里 generated_page_count
        # 永远是 0，报告写「页面完成进度 12/14」（那其实是已提交数），而界面同一时刻写着
        # 「已生成 9 / 14 页」——三个口径三个数。计数只有一处实现，这两条路也得走一遍。
        if record.status == PDF_OUTPUT_STATE_FAILED:
            self._refresh_file_record_counts(record)
            return
        if not should_assemble:
            record.status = PDF_OUTPUT_STATE_STOPPED
            self._refresh_file_record_counts(record)
            self._log(
                "WARN",
                f"[{record.name}] 尚有页面未翻译完成，本次未生成此文件。",
            )
            return

        if record.source_type != SOURCE_TYPE_IMAGE:
            self._finalize_placeholders(record, prepared.translated_pages_dir)
        self._refresh_file_record_counts(record)
        if self._failed_because_text_requests_all_failed(record):
            return
        if not _record_has_usable_translated_pages(record):
            record.status = PDF_OUTPUT_STATE_FAILED
            record.error = _no_usable_translated_pages_error(record)
            self._log("ERROR", f"[{record.name}] {record.error}")
            return
        if record.source_type == SOURCE_TYPE_IMAGE:
            self._finalize_image_record(record, prepared)
            return

        self._repair_image_number_mismatch_pages_for_record(record, prepared)
        self._run_inplace_pages(record, prepared)
        self._refresh_file_record_counts(record)
        if self._failed_because_text_requests_all_failed(record):
            return
        self._reuse_heading_titles(prepared)
        try:
            had_compressed = bool(record.compressed_pdf_path)
            existing_set = bool(record.translated_pdf_path or had_compressed or record.bilingual_pdf_path)
            bilingual_pages = 0
            if existing_set:
                # 单页重生成和换回沿用已登记的成品及原有回滚流程。
                compressed_built, compression_pointless = self._build_pdf_set(prepared, keep_compressed_output)
            else:
                compressed_built, compression_pointless, bilingual_pages = self._deliver_new_pdf_set(prepared)
            record.comments_lost_pages = pages_with_comments(
                Path(record.source_copy_path or record.source_path),
                sorted(page.page_number for page in record.pages if page.word_status == "done"))
            if comments_line := comments_lost_line(record):
                self._log("INFO", f"[{record.name}] {comments_line}")
            if _record_is_fully_skipped_oversize(record):
                # 产物只是源文件的原样副本，一个字都没翻。这种情况下报
                # 「翻译完成」是在骗用户，必须直说。
                record.error = fully_skipped_oversize_message(record)
                self._log("WARN", f"[{record.name}] {record.error}")
            elif _record_translated_nothing(record):
                # 同样一个字没翻，但原因不是幅面（例如原位替换认出的字都没能确认）。
                record.error = translated_nothing_message(record)
                self._log("WARN", f"[{record.name}] {record.error}")
            record.status = (
                PDF_OUTPUT_STATE_NEEDS_REVIEW
                if _record_needs_review(record)
                else PDF_OUTPUT_STATE_COMPLETED
            )
            if (
                keep_compressed_output
                and had_compressed
                and not compressed_built
                and not compression_pointless
            ):
                # 换回上一版承诺「失败整体回滚」：旧压缩版留在原处，交给调用方回滚。
                if not record.compression_error:
                    record.compression_error = "压缩版 PDF 未能重新生成。"
                raise _CompressedRebuildFailed(record.compression_error)
            # 双语版不在换回的备份中，确定无需回滚后才能覆盖或清除旧版。
            if existing_set:
                bilingual_pages = self._write_bilingual_pdf(record, prepared)
            if not compressed_built:
                # 清理放在状态落定之后：这样单页重生成失败要回滚时，磁盘上什么
                # 都还没被删过（那正是 高-5 的病根，不能为清残留把它请回来）。
                self._discard_superseded_compressed_pdf(record)
            if record.translated_docx_path:
                self._log("OK", f"[{record.name}] 另存了一份 Word：{Path(record.translated_docx_path).name}")
            if compressed_built:
                self._log("OK", f"[{record.name}] 已生成压缩 PDF：{prepared.compressed_pdf_path.name}")
            if record.bilingual_pdf_path:
                self._log("OK", f"[{record.name}] 已生成双语对照 PDF（{bilingual_pages} 页）：{Path(record.bilingual_pdf_path).name}")
            self._log("OK", f"[{record.name}] 已生成高清 PDF：{prepared.translated_pdf_path.name}")
        except _CompressedRebuildFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - file-level failure.
            record.status = PDF_OUTPUT_STATE_FAILED
            logger.debug(f"[PDF] PDF 合成失败原始错误：{exc!r}")
            record.error = f"生成 PDF 失败：{user_facing_reason(exc, fallback='已翻译的页面未能合成 PDF。')}"
            self._log("ERROR", f"[{record.name}] {record.error}")

    def _deliver_new_pdf_set(self, prepared: _PreparedPdfFile) -> tuple[bool, bool, int]:
        # 先在私有目录完成装配和元数据写入，避免任何步骤替换用户目录里的同名文件。
        record = prepared.record
        parent = prepared.translated_pdf_path.parent
        with tempfile.TemporaryDirectory(dir=parent, prefix=".pdf-") as directory:
            stage = Path(directory)
            staged = copy.copy(prepared)
            staged.record = copy.copy(record)
            staged.record.translated_docx_path = ""
            staged.translated_pdf_path = stage / prepared.translated_pdf_path.name
            staged.compressed_pdf_path = stage / prepared.compressed_pdf_path.name
            if prepared.bilingual_pdf_path:
                staged.bilingual_pdf_path = stage / prepared.bilingual_pdf_path.name
            compressed_built, compression_pointless = self._build_pdf_set(staged, False)
            bilingual_pages = self._write_bilingual_pdf(staged.record, staged)
            while True:
                targets = {
                    "translated_pdf_path": prepared.translated_pdf_path,
                    "compressed_pdf_path": prepared.compressed_pdf_path,
                    "bilingual_pdf_path": prepared.bilingual_pdf_path,
                    "translated_docx_path": prepared.translated_pdf_path.with_suffix(".docx"),
                }
                outputs = {
                    Path(getattr(staged.record, key)): target
                    for key, target in targets.items() if target and getattr(staged.record, key)
                }
                if publish_pdf_set(outputs, self._outputs.vouch):
                    for key, target in targets.items():
                        setattr(record, key, str(target) if getattr(staged.record, key) else "")
                    record.high_quality_pdf_size_bytes = staged.record.high_quality_pdf_size_bytes
                    record.compressed_pdf_size_bytes = staged.record.compressed_pdf_size_bytes
                    record.compression_error = staged.record.compression_error
                    record.bilingual_notes = staged.record.bilingual_notes
                    record.reviews_attached = staged.record.reviews_attached
                    record.reviews_left_out = staged.record.reviews_left_out
                    if "image_review" in vars(staged.record):
                        vars(record)["image_review"] = vars(staged.record)["image_review"]
                    else:
                        vars(record).pop("image_review", None)
                    return compressed_built, compression_pointless, bilingual_pages
                prepared.translated_pdf_path, prepared.compressed_pdf_path, prepared.bilingual_pdf_path = (
                    resolve_translated_pdf_output_paths(
                        parent, prepared.output_source_name or prepared.item.path.name,
                        self._settings.pdf.target_lang, self._settings,
                        app_managed=False, assigned=self._assigned_pdf_outputs,
                    )
                )

    def _output_metadata(self, record: PdfFileRecord) -> dict[str, Any]:
        return build_translation_metadata(
            surface="pdf",
            source_path=record.source_path,
            target_lang=self._settings.pdf.target_lang,
            source_lang=getattr(self._settings, "source_lang", "auto"),
            parameters=metadata_parameters(self._settings, "pdf"),
            output_mode=getattr(self._settings.pdf_output, "output_mode", DEFAULT_OUTPUT_MODE),
            fallback_used=getattr(getattr(self, "_output_resolution", None), "fallback_used", ""),
        )

    def _build_pdf_set(self, prepared: _PreparedPdfFile, keep_compressed_output: bool) -> tuple[bool, bool]:
        record = prepared.record
        self._assemble_translated_pdf(record, prepared.translated_pdf_path)
        record.translated_pdf_path = str(prepared.translated_pdf_path)
        self._save_word_copy(record, prepared)
        record.high_quality_pdf_size_bytes = _safe_file_size(prepared.translated_pdf_path)
        # 这一轮重新装配，上一轮的压缩结论（成功路径与失败原因）全部作废：
        # 单页重生成不再预删旧产物，不在这里显式收口的话，旧压缩版会连同旧的
        # compression_error 一起被当成本轮的结果继续挂在记录上。
        compressed_built = False
        had_compressed = bool(record.compressed_pdf_path)
        record.compression_error = ""
        want_compressed = self._settings.pdf.generate_compressed_pdf or (
            keep_compressed_output and had_compressed
        )
        # 压缩版只对栅格页图做有损压缩；原位替换、段落重排、转 Word 等矢量导入的页
        # 原样搬过去。整份没有一张栅格页图时，压缩版和高清版一样大，生成了只是多一份
        # 重复文件——直接不做（旧的压缩版随后照常清掉）。
        compression_pointless = want_compressed and not _record_has_raster_pages(record)
        if compression_pointless:
            self._log(
                "INFO",
                f"[{record.name}] 全部页面都是矢量页，压缩不会变小，不另生成压缩 PDF",
            )
        elif want_compressed:
            try:
                self._assemble_translated_pdf(
                    record,
                    prepared.compressed_pdf_path,
                    compressed=True,
                )
                record.compressed_pdf_path = str(prepared.compressed_pdf_path)
                record.compressed_pdf_size_bytes = _safe_file_size(
                    prepared.compressed_pdf_path
                )
                compressed_built = True
            except Exception as exc:  # noqa: BLE001 - compressed output is optional.
                logger.debug(f"[PDF] 压缩 PDF 生成失败原始错误：{exc!r}")
                record.compression_error = user_facing_reason(
                    exc,
                    fallback="压缩版 PDF 未能生成，高清版不受影响。",
                )
                self._log(
                    "WARN",
                    f"[{record.name}] 压缩 PDF 生成失败，已保留高清版："
                    f"{record.compression_error}",
                )
        return compressed_built, compression_pointless

    def _terms_result(self) -> dict[str, Any]:
        """任务详情里的「记忆库」一节：转 Word 的各段正文 + 原位替换的各页 + 段落重排接统一核心的页，合成一份。"""
        from core.term_session import merge_term_results

        parts: list[dict[str, Any]] = list(self._word_terms)
        for memory in (getattr(self._inplace_hooks, "memory", None), self._reflow_memory):
            if memory is None:
                continue
            try:
                parts.append(memory.finish())
            except Exception as exc:  # noqa: BLE001 - statistics never fail a finished task
                logger.warning(f"[PDF] 汇总记忆库结果失败：{exc!r}")
        return merge_term_results(parts)

    def _run_inplace_pages_for_translation(
        self, prepared_files: list[_PreparedPdfFile], total_pages: int
    ) -> None:
        """「翻译」阶段的最后一步：其余页都翻完的文件，接着做它的原位替换页。

        停止了就不做：这些页留着没做（inplace_status 为空，算未开始），文件按「已停止」收尾、不装配。
        """
        if self._stop_event.is_set():
            return
        for prepared in prepared_files:
            record = prepared.record
            if (
                record.source_type == SOURCE_TYPE_IMAGE
                or record.status == PDF_OUTPUT_STATE_FAILED
                or not self._record_has_all_pages_finished(record)
                or not any(page.inplace_requested and not page.inplace_status for page in record.pages)
            ):
                continue
            self._file_progress.emit(
                prepared.item.path,
                "active",
                "translate",
                completed=self._settled_file_page_count(record),
                total=record.page_count,
            )
            self._run_inplace_pages(record, prepared, total_pages=total_pages)
            self._emit_page_status()
            self._push_translation_progress(total_pages)

    def _finalize_image_record(
        self,
        record: PdfFileRecord,
        prepared: _PreparedPdfFile,
    ) -> None:
        source_page = next(
            (
                page
                for page in sorted(record.pages, key=lambda item: item.page_number)
                if page.translated_image_path and page.status == "success"
            ),
            None,
        )
        if source_page is None:
            record.status = PDF_OUTPUT_STATE_FAILED
            record.error = _no_usable_translated_pages_error(record)
            self._log("ERROR", f"[{record.name}] {record.error}")
            return
        source_path = Path(source_page.translated_image_path)
        previous_output = record.translated_image_path
        output_path = self._resolve_image_output_path(
            prepared,
            output_suffix=source_path.suffix or ".png",
        )
        try:
            # 和 PDF 装配同一条纪律：先写同目录的临时文件，写成功再发布。
            # 重新生成失败时，上一版译图必须原样留在磁盘上。
            with staged_output(output_path.parent, ".building") as temp_path:
                shutil.copy2(source_path, temp_path)
                metadata = self._output_metadata(record)
                if previous_output and Path(previous_output) == output_path:
                    replace_output(self._outputs, temp_path, output_path, metadata)
                else:
                    # 第一次用这个名字：独占创建，名字刚被占用就换一个，绝不覆盖别的文件。
                    if not write_translation_metadata(temp_path, metadata):
                        logger.debug(f"[PDF] 输出不支持写入 XL_Translator 文件属性：{output_path}")
                    while not publish_pdf_set({temp_path: output_path}, self._outputs.vouch):
                        output_path = self._resolve_image_output_path(
                            prepared, output_suffix=source_path.suffix or ".png",
                        )
            with self._page_status_lock:
                self._assembled_page_maps[str(record.source_path)] = {
                    "output_page_count": 1,
                    "page_output_indices": {1: 0},
                }
            record.translated_image_path = str(output_path)
            record.translated_image_format = _image_format_from_path(output_path)
            record.high_quality_pdf_size_bytes = _safe_file_size(output_path)
            record.status = (
                PDF_OUTPUT_STATE_NEEDS_REVIEW
                if (record.review_failed_page_count or record.quality_flagged_page_count
                    or any(i.get("kind") == "key_info" for i in visible_review_items(open_page(source_page))))
                else PDF_OUTPUT_STATE_COMPLETED
            )
            # 模型换了输出格式时新译图落在另一个后缀下（xxx_en.png → xxx_en.jpg），
            # 上一版不清就会以孤儿的身份留在用户的输出目录里，看上去像第二份译图。
            # 同样放在状态落定之后：重生成失败要回滚时磁盘上一个字节都没动过。
            self._discard_superseded_translated_image(record, previous_output, output_path)
            self._log("OK", f"[{record.name}] 已生成译图：{output_path.name}")
        except Exception as exc:  # noqa: BLE001 - file-level failure.
            record.status = PDF_OUTPUT_STATE_FAILED
            logger.debug(f"[PDF] 译图写入失败原始错误：{exc!r}")
            record.error = f"译图写入失败：{user_facing_reason(exc, fallback='译图无法写入输出目录。')}"
            self._log("ERROR", f"[{record.name}] {record.error}")

    def _resolve_image_output_path(
        self,
        prepared: _PreparedPdfFile,
        *,
        output_suffix: str,
    ) -> Path:
        """这份图片自己的成品路径：已交付过就沿用，否则给一个没人占用的名字。

        只有记录里登记的那份才算自己的。模型换了输出格式时名字主干不变，但换后缀后的
        名字可能是同批另一份的成品（``plan.png`` 和 ``plan.jpg``），被占用就另起一个。
        """
        own = prepared.record.translated_image_path
        if own and Path(own).suffix.lower() == output_suffix.lower():
            prepared.translated_image_path = Path(own)
            return Path(own)
        cached = Path(own) if own else prepared.translated_image_path
        if cached is not None:
            if cached.suffix.lower() != output_suffix.lower():
                cached = cached.with_name(f"{cached.stem}{output_suffix}")
            if not os.path.lexists(cached):
                prepared.translated_image_path = cached
                return cached
        resolved = resolve_translated_image_path(
            prepared.final_output_dir / Path(prepared.relative_pdf).parent,
            prepared.record.name,
            self._settings.pdf.target_lang,
            self._settings,
            output_suffix=output_suffix,
        )
        prepared.translated_image_path = resolved
        return resolved

    def _refresh_file_record_counts(self, record: PdfFileRecord) -> None:
        record.generated_page_count = sum(
            1
            for page in record.pages
            if page.status in {"success", "emergency_normalized", "placeholder"}
        )
        record.placeholder_page_count = sum(1 for page in record.pages if page.placeholder)
        # 用户点过「没问题」的页在这几个「要复核」的数里不再算。
        unseen = open_record(record).pages
        record.emergency_ratio_normalized_count = sum(
            1 for page in unseen if page.emergency_ratio_normalized
        )
        record.ratio_letterboxed_page_count = sum(
            1 for page in record.pages if page.ratio_letterboxed
        )
        record.quality_flagged_page_count = sum(
            1 for page in unseen if page.quality_flags
        )
        record.render_downscaled_page_count = sum(
            1
            for page in record.pages
            if page.render_dpi and page.render_dpi < PDF_RENDER_DPI_DEFAULT
        )
        # 按设定原样保留的页（大幅面，或按页自动选择里选了原样保留的图纸页）。没有图像
        # 模型而保留的页、原位替换试过但没换成的页（大幅面页也一样）另有说法，不算
        # 在这里——那一页是试过了没换成，说成「因幅面过大被跳过」会让用户去关一个
        # 跟它无关的开关。空白页也不算：它本来就没有要翻的内容。
        record.skipped_oversize_page_count = sum(
            1 for page in record.pages
            if page.skipped_oversize and page.inplace_status != "done" and not page.kept_reason
            and not page.word_requested and not page.blank_page and page.babeldoc_status != "done"
            and (not page.inplace_requested
                 or (not page.inplace_status and record.status != PDF_OUTPUT_STATE_STOPPED
                     and is_oversized_page(page.page_width_pt, page.page_height_pt)))
        )
        record.retry_count = sum(max(0, page.attempts - 1) for page in record.pages)
        record.review_enabled = self._settings.pdf.review_enabled
        record.reviewed_page_count = sum(
            1 for page in record.pages if page.review_status in {"passed", "failed"}
        )
        record.review_passed_page_count = sum(
            1 for page in record.pages if page.review_status == "passed"
        )
        # 「审核修复页」要的是「审核模型至少拒过一次稿、最终通过了」。不能用
        # final_candidate_attempt > 1 判断：那个数还是共用的生成轮次，生成失败或
        # 质检不过导致的重跑会被当成审核的功劳。候选记录里 review_status 为
        # "failed" 才是审核真的判过不通过（请求出错那条路写的是 "error"）。
        record.review_repaired_page_count = sum(
            1
            for page in record.pages
            if page.review_status == "passed"
            and any(
                isinstance(artifact, dict) and artifact.get("review_status") == "failed"
                for artifact in page.candidate_artifacts
            )
        )
        record.review_failed_page_count = sum(
            1 for page in unseen if page.review_status == "failed"
        )
        # 「仍然采用」要认真正采用了的状态，不能只写 `not page.placeholder`：独立图片
        # 走的失败分支把 status 置成 failed 却把 placeholder 置成 False（没有占位图这回事），
        # 于是一张被丢掉、连输出都没有的图会被算进「有疑点仍采用」——任务中心的逐文件表
        # 写着「未生成」，同一屏的指标格却橙着一句「有疑点仍采用 1」。
        record.suspect_adopted_page_count = sum(
            1
            for page in unseen
            if page.status in {"success", "emergency_normalized"}
            and (
                page.review_status == "failed"
                or page.quality_flags
            )
        )
        # 审核重试次数只认真正送审的轮次（review_attempts 每送审一次 +1）。以前这里
        # 和 report.retry_count 共用 attempts：一页因为生成失败或质检不过重跑一次，
        # 审核模型明明只跑了 1 次、一次就通过，报告却写「审核重试 1 次」。
        record.review_retry_count = sum(max(0, page.review_attempts - 1) for page in record.pages)
        record.review_minor_suggestion_count = sum(
            len(page.review_minor_suggestions) for page in record.pages
        )

    def _record_has_all_pages_finished(self, record: PdfFileRecord) -> bool:
        if record.status == PDF_OUTPUT_STATE_FAILED or record.page_count <= 0:
            return False
        finished_statuses = {
            "success",
            "emergency_normalized",
            "placeholder",
            "placeholder_pending",
            PDF_OUTPUT_STATE_FAILED,
            PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
        }
        return (
            len(record.pages) == record.page_count
            and all(page.status in finished_statuses for page in record.pages)
        )

    @staticmethod
    def _settled_file_page_count(record: PdfFileRecord) -> int:
        finished_statuses = {
            "success",
            "emergency_normalized",
            "placeholder",
            PDF_OUTPUT_STATE_FAILED,
            PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
        }
        settled = sum(page.status in finished_statuses for page in record.pages)
        if record.status == PDF_OUTPUT_STATE_STOPPED:
            # 停止时还没轮到原位替换的页：页记录按大幅面页的快速路径记成了跑完，其实一页没翻
            settled -= _pending_inplace_page_count(record)
        return settled

    @classmethod
    def _all_file_pages_settled_for_progress(cls, record: PdfFileRecord) -> bool:
        return (
            record.page_count > 0
            and len(record.pages) == record.page_count
            and cls._settled_file_page_count(record) == record.page_count
        )

    @staticmethod
    def _file_outstanding_future_count(
        prepared: _PreparedPdfFile,
        futures: dict[Any, tuple[_PreparedPdfFile, PdfPageRecord]],
    ) -> int:
        return sum(owner is prepared for owner, _page in futures.values())

    def _emit_file_page_progress(
        self,
        prepared: _PreparedPdfFile,
        *,
        outstanding: int = 0,
    ) -> None:
        record = prepared.record
        completed = self._settled_file_page_count(record)
        finished = self._all_file_pages_settled_for_progress(record)
        self._file_progress.emit(
            prepared.item.path,
            "waiting" if finished or outstanding == 0 else "active",
            "generate" if finished else "translate",
            completed=completed,
            total=record.page_count,
        )

    def _has_page_work(self, records: list[PdfFileRecord]) -> bool:
        """The page loop has something to do: pages not finished yet, or queued page actions."""
        return not self._stop_event.is_set() and (
            bool(self._pending_page_actions) or self._has_unfinished_pages(records))

    def _has_unfinished_pages(self, records: list[PdfFileRecord]) -> bool:
        return any(
            record.status != PDF_OUTPUT_STATE_FAILED
            and record.page_count > 0
            and not self._record_has_all_pages_finished(record)
            for record in records
        )

    @staticmethod
    def _has_pending_inplace_pages(records: list[PdfFileRecord]) -> bool:
        """有还没做原位替换的页（停止时没轮到）。

        原位替换的页在页面循环里按大幅面页的快速路径记成「跑完」，``_record_has_all_pages_finished``
        看不出它们其实还没翻；停止时得另外数，否则一份只翻了 29/200 页的文件照样装配、报「完成」。"""
        return any(
            record.status != PDF_OUTPUT_STATE_FAILED and _pending_inplace_page_count(record)
            for record in records
        )

    def _has_unfinished_work(self, records: list[PdfFileRecord]) -> bool:
        """停止时还有没做完的：没跑完的页，或还没做原位替换的页。"""
        return self._has_unfinished_pages(records) or self._has_pending_inplace_pages(records)

    def _record_complete(self, record: PdfFileRecord) -> bool:
        """停止时这份文件能不能装配：每页都跑完了，原位替换的页也都做过了。"""
        return self._record_has_all_pages_finished(record) and not _pending_inplace_page_count(record)

    def _worth_translating_titles(self, record: PdfFileRecord) -> bool:
        """整份保留原样的文件不翻书签标题：正文是原文，目录也留原文。"""
        return (self._record_complete(record) and _record_has_usable_translated_pages(record)
                and not _record_translated_nothing(record))

    def _write_bilingual_pdf(self, record: PdfFileRecord, prepared: _PreparedPdfFile) -> int:
        """双语对照：高清版装配好之后，原文页和译文页并排拼成一页另存一份。

        只读两份成品（输出目录里的源 PDF 副本、刚写好的高清版），和每页走哪种翻译方式无关。
        失败只影响这一份，高清版照常交付。没开、或这次没做成时，上一轮留下的双语版清掉，
        免得一份停在旧译文上的文件还挂在任务结果里。"""
        target = prepared.bilingual_pdf_path
        enabled = bool(getattr(self._settings.pdf, "generate_bilingual_pdf", False))
        record.bilingual_notes = []
        if enabled and target is not None:
            try:
                page_map = self._assembled_page_maps.get(str(record.source_path)) or {}
                pairs = bilingual_page_pairs(
                    record.pages,
                    page_map.get("page_output_indices") or {},
                    page_map.get("segment_output_ranges") or {},
                )
                source_pdf = Path(record.source_copy_path or record.source_path)
                gaps = AnnotationGaps()
                with marked_source(source_pdf, _append_page_picture) as (marked, _closed):
                    page_count = build_side_by_side_pdf(
                        marked, prepared.translated_pdf_path, pairs, target,
                        replace=restore_then(
                            partial(replace_output, self._outputs, metadata=self._output_metadata(record))),
                        gaps=gaps, drawn_pages=drawn_pages(record), titles=record.bookmark_titles,
                    )
                record.bilingual_notes = gaps.notes()
                for note in record.bilingual_notes:
                    self._log("WARN", f"[{record.name}] {note}")
                record.bilingual_pdf_path = str(target)
                return page_count
            except Exception as exc:  # noqa: BLE001 - bilingual output is optional.
                logger.debug(f"[PDF] 双语对照 PDF 生成失败原始错误：{exc!r}")
                self._log(
                    "WARN",
                    f"[{record.name}] 双语对照 PDF 未能生成，译文 PDF 不受影响："
                    + user_facing_reason(exc, fallback="拼接原文和译文页面时出错。"),
                )
        if not record.bilingual_pdf_path:
            return 0
        path = Path(record.bilingual_pdf_path)
        record.bilingual_pdf_path = ""
        try:
            if path.is_file():
                self._outputs.remove(path)
        except Exception as exc:  # noqa: BLE001 - 清理失败不该影响已交付的高清版。
            logger.debug(f"[PDF] 清除被取代的双语对照 PDF 失败：{path}：{exc!r}")
        return 0

    def _discard_superseded_compressed_pdf(self, record: PdfFileRecord) -> None:
        """本轮没有产出压缩版时，把上一轮留下的那份清掉。

        终态任务的单页重生成是事务化的：旧产物不再被预先删除，而是等新产物写成
        功后原子替换。代价是「本轮没被重写的旧产物」会原地留下——压缩版关掉、或
        者压缩装配失败时，磁盘上那份旧压缩 PDF 内容还停在重生成之前，却仍然挂在
        ``record.compressed_pdf_path`` 上被当成本任务的当前产物给用户下载。
        """
        record.compressed_pdf_size_bytes = 0
        if not record.compressed_pdf_path:
            return
        path = Path(record.compressed_pdf_path)
        record.compressed_pdf_path = ""
        try:
            if path.is_file():
                self._outputs.remove(path)
        except Exception as exc:  # noqa: BLE001 - 清理失败不该影响已交付的高清版。
            logger.debug(f"[PDF] 清除被取代的压缩 PDF 失败：{path}：{exc!r}")
            self._log(
                "WARN",
                f"[{record.name}] 清除上一版压缩 PDF 失败：{path.name}："
                + user_facing_reason(exc, fallback="文件可能正被其他程序打开。"),
            )

    def _discard_superseded_translated_image(
        self,
        record: PdfFileRecord,
        previous_output: str,
        output_path: Path,
    ) -> None:
        """图片源换了输出格式时，把上一版另一个后缀的译图清掉。"""
        if not previous_output:
            return
        previous_path = Path(previous_output)
        try:
            if previous_path == output_path or not previous_path.is_file():
                return
            if previous_path.samefile(output_path):
                return
            self._outputs.remove(previous_path)
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001 - 清理失败不该影响已写好的新译图。
            logger.debug(f"[PDF] 清除被取代的译图失败：{previous_path}：{exc!r}")
            self._log(
                "WARN",
                f"[{record.name}] 清除上一版译图失败：{previous_path.name}："
                + user_facing_reason(exc, fallback="文件可能正被其他程序打开。"),
            )

    def _clear_generated_pdf_outputs(self, prepared_files: list[_PreparedPdfFile]) -> None:
        for prepared in prepared_files:
            record = prepared.record
            # 预定路径可能已被其他文件占用，只清理任务实际写出并登记的产物。
            for output in (
                record.translated_pdf_path,
                record.compressed_pdf_path,
                record.bilingual_pdf_path,
                record.translated_image_path,
            ):
                if not output:
                    continue
                path = Path(output)
                try:
                    if path.exists():
                        self._outputs.remove(path)
                except Exception as exc:  # noqa: BLE001 - cleanup should not block resume.
                    logger.debug(f"[PDF] 清除旧 PDF 产物失败原始错误：{path}：{exc!r}")
                    self._log(
                        "WARN",
                        f"[{record.name}] 清除旧的输出文件失败：{path.name}："
                        + user_facing_reason(
                            exc,
                            fallback="文件可能正被其他程序打开，重新生成的文件会另存一份。",
                        ),
                    )
            record.translated_pdf_path = ""
            record.compressed_pdf_path = ""
            record.bilingual_pdf_path = ""
            record.bilingual_notes = []
            record.translated_image_path = ""
            record.translated_image_format = ""
            record.high_quality_pdf_size_bytes = 0
            record.compressed_pdf_size_bytes = 0
            record.compression_error = ""
            if record.status in {
                PDF_OUTPUT_STATE_COMPLETED,
                PDF_OUTPUT_STATE_NEEDS_REVIEW,
                PDF_OUTPUT_STATE_STOPPED,
            }:
                record.status = "pending"

    def _render_source_page(
        self,
        doc,
        *,
        page_index: int,
        page_count: int,
        source_pages_dir: Path,
        file_name: str = "",
        source_pdf: str = "",
        source_path_key: str = "",
    ) -> PdfPageRecord:
        page = doc.get_page(page_index)
        try:
            page_width_pt, page_height_pt = page.get_size()
            route, fallback_reason = self._decide_page_route(
                page,
                page_index=page_index,
                width_pt=page_width_pt,
                height_pt=page_height_pt,
                source_path=source_path_key,
                source_pdf=source_pdf,
            )
            kept_reason = ""
            route_note = ""
            if fallback_reason:
                if route == ROUTE_SKIP:
                    kept_reason = f"{fallback_reason}，这一页保留原样"
                elif route == ROUTE_INPLACE:
                    route_note = f"{fallback_reason}，改用原位替换"
                elif route == ROUTE_WORD:
                    route_note = f"{fallback_reason}，改经 Word 重新排版"
                else:
                    route_note = f"{fallback_reason}，改用图像翻译"
            if route == ROUTE_IMAGE and self._image_model_missing:
                route = ROUTE_SKIP
                kept_reason = (
                    _IMAGE_MODEL_REJECTED_KEPT_REASON
                    if self._image_model_rejected
                    else "没有设置图像翻译模型，这一页需要图像翻译，已保留原样"
                )
            word_entry = self._word_pages.get((source_path_key, page_index + 1), {}) if route == ROUTE_WORD else {}
            babeldoc_entry = ((self._babeldoc_done_entry(source_path_key, page_index + 1) or {})
                              if route == ROUTE_BABELDOC else {})
            blank_page = (route == ROUTE_SKIP and not kept_reason
                          and self._page_kind(source_path_key, page_index) == KIND_BLANK)
            kept_by_setting = ""
            if route == ROUTE_SKIP and not kept_reason and not blank_page:
                kept_by_setting = kept_by_setting_reason(
                    short_mm=_pt_to_mm(min(page_width_pt, page_height_pt)),
                    long_mm=_pt_to_mm(max(page_width_pt, page_height_pt)),
                )
            if route in {ROUTE_SKIP, ROUTE_INPLACE, ROUTE_WORD, ROUTE_BABELDOC}:
                # 不送图像模型的页（原样保留、原位替换）不渲染栅格化预览（A3 在
                # 300dpi 下是十来兆的位图，渲染纯属浪费），装配阶段会直接
                # 从源 PDF 把这一页矢量导入，栅格化只会拖慢流程、拉低质量。
                return PdfPageRecord(
                    page_number=page_index + 1,
                    source_image_path="",
                    file_name=file_name,
                    status=PDF_PAGE_STATUS_SKIPPED_OVERSIZE,
                    skipped_oversize=True,
                    inplace_requested=route == ROUTE_INPLACE,
                    word_requested=route == ROUTE_WORD,
                    word_segment=int(word_entry.get("segment", 0)),
                    word_status="done" if route == ROUTE_WORD else "",
                    word_message=str(word_entry.get("note", "")),
                    babeldoc_status="done" if babeldoc_entry else "",
                    babeldoc_pdf_path=str(babeldoc_entry.get("pdf_path", "")),
                    babeldoc_message=str(babeldoc_entry.get("note", "")),
                    kept_reason=kept_reason,
                    kept_by_setting=kept_by_setting,
                    route_note=route_note,
                    blank_page=blank_page,
                    page_width_pt=float(page_width_pt),
                    page_height_pt=float(page_height_pt),
                )
            scale, render_dpi = _pdf_render_scale_for_page(page_width_pt, page_height_pt)
            if render_dpi < PDF_RENDER_DPI_DEFAULT:
                self._log(
                    "WARN",
                    f"[{file_name}] 第 {page_index + 1} 页幅面过大（"
                    f"{_pt_to_mm(min(page_width_pt, page_height_pt)):.0f}×"
                    f"{_pt_to_mm(max(page_width_pt, page_height_pt)):.0f} mm），"
                    "已降低清晰度处理，以免内存不足。",
                )
                logger.info(
                    f"[PDF] [{file_name}] 第 {page_index + 1} 页渲染 DPI 从 {PDF_RENDER_DPI_DEFAULT} "
                    f"降到 {render_dpi:.0f}（单页像素上限 {PDF_PAGE_MAX_RENDER_PIXELS // 1_000_000} MP）"
                )
            source_path = source_pages_dir / page_image_name(page_index + 1, page_count)
            source_path.parent.mkdir(parents=True, exist_ok=True)
            cache_pdf = next(
                (Path(c) for c in (source_pdf, source_path_key) if c and Path(c).is_file()),
                None,
            )

            def _render_raw_pil() -> Image.Image:
                bitmap = page.render(scale=scale, rev_byteorder=True)
                try:
                    return bitmap.to_pil()
                finally:
                    bitmap.close()

            def _straighten_if_rotated(raw_image: Image.Image) -> Image.Image | None:
                scan_rotation = self._detect_scan_page_rotation(raw_image)
                if scan_rotation not in {90, 180, 270}:
                    return None
                from core.formats.pdf.pdf_vector.classify import straighten_scan_image

                straightened = straighten_scan_image(raw_image, scan_rotation)
                self._scan_page_rotations[(source_path_key, page_index + 1)] = scan_rotation
                self._log(
                    "INFO",
                    f"[{file_name}] 第 {page_index + 1} 页检出扫描方向旋转 {scan_rotation}°，"
                    "已自动扶正识别并在装配时还原方向。",
                )
                return straightened

            image = render_page_png(
                cache_pdf,
                page_index=page_index,
                dpi=render_dpi,
                dest_path=source_path,
                render_fn=_render_raw_pil,
                # Same size pdfium renders at (PdfPage.render: ceil(size * scale)).
                expected_size=(
                    math.ceil(page_width_pt * scale),
                    math.ceil(page_height_pt * scale),
                ),
                transform_fn=_straighten_if_rotated,
            )
            source_width_px, source_height_px = image.size
        finally:
            page.close()

        return PdfPageRecord(
            page_number=page_index + 1,
            source_image_path=str(source_path),
            file_name=file_name,
            status="rendered",
            source_width_px=int(source_width_px),
            source_height_px=int(source_height_px),
            page_width_pt=float(page_width_pt),
            page_height_pt=float(page_height_pt),
            render_dpi=float(render_dpi),
            route_note=route_note,
            scan_rotation=self._scan_page_rotations.get((source_path_key, page_index + 1), 0),
        )

    def _decide_page_route(
        self,
        page,
        *,
        page_index: int,
        width_pt: float,
        height_pt: float,
        source_path: str,
        source_pdf: str,
    ) -> tuple[str, str]:
        """(route, reason)：reason 非空表示首选用不了、改走了保底方式。"""
        pdf_settings = self._settings.pdf
        oversized_a3 = is_oversized_page(width_pt, height_pt)
        auto = getattr(pdf_settings, "translation_route", "image") == "auto"
        page_kind = self._page_kind(source_path, page_index)
        if not page_kind and auto:
            page_kind = KIND_TEXT if _page_has_text_layer(page, source_pdf, page_index) else KIND_SCAN
        kind_info = self._page_kind_info(source_path, page_index)
        route = page_route(
            pdf_settings,
            oversized_a3=oversized_a3,
            oversized=exceeds_word_page(width_pt, height_pt),
            page_kind=page_kind,
            layout=bool(kind_info and kind_info.layout),
        )
        if not auto:
            return route, ""
        babeldoc_reason = ""
        if route == ROUTE_BABELDOC:
            if self._babeldoc_done_entry(source_path, page_index + 1) is not None:
                return ROUTE_BABELDOC, ""
            # 没装组件、没通过逐页检查……：这一页照旧转 Word，页面说明里先写段落重排为什么没用上。
            babeldoc_reason = self._babeldoc_miss_reason(source_path, page_index + 1)
            route = ROUTE_WORD
        if page_kind == KIND_BLANK:
            entry = self._word_pages.get((source_path, page_index + 1))
            # 夹在转 Word 段里的空白页随段拼入；段没转成就照旧原样保留，不送图像模型。
            return (ROUTE_WORD if entry is not None and entry.get("status") == "done" else route), ""
        reason = self._route_unusable_reason(route, source_path, page_index + 1)
        if not reason:
            return route, babeldoc_reason
        if babeldoc_reason:
            reason = f"{babeldoc_reason}；{reason}"
        key = (source_path, page_index + 1)
        if (route == ROUTE_WORD and page_kind == KIND_TEXT and not (kind_info and kind_info.image_grid)
                # 用户的改正只有图像模型会照着写：这一页能交给它时不试
                and not (key in self._corrections_in_use and fallback_route(
                    oversized=oversized_a3, image_available=not self._image_model_missing) == ROUTE_IMAGE)
                and not self._word_pages.get(key, {}).get("no_text_answer")):
            # 转不成 Word 的文字页先试原位替换：数字、编号照原样留着，图像翻译会画错（maple 2026-11-26）。
            # 不试的：整页大图上叠表格线的页（字在图片里，原位替换换不到），以及翻译模型
            # 一条译文也没给的段（原位替换用同一个模型）。这些照旧按保底方式。
            inplace_failed = self._word_inplace_pages.get(key)
            if inplace_failed is None and not self._route_unusable_reason(ROUTE_INPLACE, source_path, page_index + 1):
                self._word_inplace_pages[key] = ""
                return ROUTE_INPLACE, reason
            if inplace_failed:
                reason = f"{reason}；原位替换也没成功"
        fallback = fallback_route(oversized=oversized_a3, image_available=not self._image_model_missing,
                                  scan_overlay=scan_overlay_page(kind_info))
        if fallback == ROUTE_INPLACE:
            # 扫描页没有图像模型：识别后原位覆盖（开关 pdf_scan_overlay_fallback，core/pdf_inplace_pages.py）
            overlay_missing = (self._route_unusable_reason(ROUTE_INPLACE, source_path, page_index + 1)
                               or self._scan_overlay_missing_reason())
            if not overlay_missing:
                return ROUTE_INPLACE, reason
            reason = f"{reason}；识别文字后原位覆盖也用不了（{overlay_missing}）"
            fallback = ROUTE_SKIP
        if (fallback != ROUTE_IMAGE and route != ROUTE_IMAGE and self._image_model_missing
                and fallback_route(oversized=oversized_a3, image_available=True) == ROUTE_IMAGE):
            # 本该改用整页图像翻译、图像模型却用不了：两个原因都写上，不然用户只看到
            # 「转回的 PDF 页数比原文多出太多」，不知道为什么没有改用图像翻译（#30）。
            reason = f"{reason}；图像翻译也用不了（{self._image_model_missing}）"
        return fallback, reason

    def _route_unusable_reason(self, route: str, source_path: str, page_number: int) -> str:
        if route == ROUTE_IMAGE and self._image_model_missing:
            return "图像翻译模型无法生成图片" if self._image_model_rejected else "没有设置图像翻译模型"
        if route == ROUTE_INPLACE:
            if self._inplace_hooks is None:
                return "原位替换不可用"
            if not self._pdf_component_ready():
                return "未安装「PDF 处理组件」"
            if not inplace_target_supported(self._settings.pdf.target_lang):
                return INPLACE_TARGET_UNSUPPORTED
        if route == ROUTE_WORD:
            entry = self._word_pages.get((source_path, page_number))
            if entry is None or entry.get("status") != "done":
                return (entry or {}).get("message") or "转成 Word 不可用"
        return ""

    def _scan_overlay_missing_reason(self) -> str:
        """扫描页识别后原位覆盖还缺什么（原位替换本身能用之外）：文本翻译和文字识别组件。"""
        hooks = self._inplace_hooks
        if hooks is None or hooks.translate is None:
            return "没有文本翻译模型"
        if getattr(hooks, "ocr_reader", None) is None and not getattr(hooks, "tesseract", None):
            return "未安装「文字识别组件」"
        return ""

    def _pdf_component_ready(self) -> bool:
        """原位替换要用的 PyMuPDF（「PDF 处理组件」）能不能用。只查一次。"""
        if self._pdf_component_ok is None:
            from core.formats.pdf.pdf_component import is_available

            self._pdf_component_ok = is_available(refresh=True)
            if not self._pdf_component_ok:
                self._log("WARN", "未安装「PDF 处理组件」：原位替换的页改用保底方式。可在插件页安装。")
        return self._pdf_component_ok

    def _detect_scan_page_rotation(self, image) -> int:
        """检测扫描页图像的顺时针旋转角度（0/90/180/270），供渲染期自动扶正（Item 103 A-04）。"""
        from core.formats.pdf.pdf_vector.classify import detect_scan_image_rotation

        hooks = self._inplace_hooks or self._page_text_hooks
        ocr_reader = getattr(hooks, "ocr_reader", None) if hooks is not None else None
        tesseract = getattr(hooks, "tesseract", None) if hooks is not None else None
        if ocr_reader is None and not tesseract:
            return 0
        return detect_scan_image_rotation(image, ocr_reader=ocr_reader, tesseract=tesseract)

    def _render_source_image(
        self,
        source_image: Path,
        *,
        source_pages_dir: Path,
        file_name: str = "",
    ) -> PdfPageRecord:
        source_path = source_pages_dir / page_image_name(1, 1)
        source_path.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(source_image) as image:
            normalized = _to_white_rgb(ImageOps.exif_transpose(image))
            normalized.save(source_path, format="PNG")
            width, height = normalized.size
        return PdfPageRecord(
            page_number=1,
            source_image_path=str(source_path),
            file_name=file_name,
            status="rendered",
            source_width_px=int(width),
            source_height_px=int(height),
            page_width_pt=float(width),
            page_height_pt=float(height),
        )

    def _submit_document_context(self, executor: ThreadPoolExecutor, path: Path) -> Future[str] | None:
        """「自动识别场景」：读这份 PDF 的文字层，交给后台请文本翻译模型概括成一段文档说明。

        文字层在当前线程读（PDF 库不宜多线程同时用），只有模型请求放到后台。
        没有文字层就不请求，返回 None。
        """
        try:
            lines = _pdf_text_lines(path)
        except Exception as exc:  # noqa: BLE001 - the description is optional.
            logger.debug(f"[PDF] 读取文字层失败原始错误：{exc!r}")
            lines = []
        if not lines:
            hooks = self._inplace_hooks or self._page_text_hooks
            if getattr(hooks, "profile", None) is not None:
                # 扫描件现在每页先读字（core/pdf_page_text_list.py、原位替换的文字识别），读出字后按那一页写说明
                message = "这份 PDF 没有文字层（扫描件或文字已转成线条），读出前几页的字后再写文档说明"
            else:
                message = "这份 PDF 没有可读的文字层（扫描件或文字已转成线条），不生成文档说明"
            self._log("INFO", f"[{path.name}] 自动识别场景：{message}")
            return None
        requester = self._profile_requester

        def request() -> str:
            if requester is None or self._stop_event.is_set():
                return ""
            try:
                return str(requester(lines, self._log) or "")
            except Exception as exc:  # noqa: BLE001 - the description is optional.
                logger.debug(f"[PDF] 文档说明请求失败原始错误：{exc!r}")
                return ""

        return executor.submit(carry_meter(request))

    def _generate_page_with_retries(self, page_record: PdfPageRecord, *args: Any, **kwargs: Any) -> PdfPageRecord:
        """Generate one page (``_generate_page_attempts``) and close its request bookkeeping."""
        try:
            return self._generate_page_attempts(page_record, *args, **kwargs)
        finally:
            with self._page_status_lock:
                started = self._page_started.pop(self._page_status_key(page_record), None)
            if started is not None:
                self._page_requests.on_event(
                    BatchRequestEvent(BATCH_EVENT_DONE, index=started[0], items=1, elapsed=time.monotonic() - started[1])
                )

    def _page_status_key(self, page_record: PdfPageRecord) -> str:
        return str(page_record.source_image_path or f"{page_record.file_name}:{page_record.page_number}")

    def _record_page_placeholder(self, page_record: PdfPageRecord) -> None:
        key = self._page_status_key(page_record)
        with self._page_status_lock:
            self._retrying_pages.discard(key)
            self._placeholder_pages.add(key)
            self._emit_page_status_locked()

    def _record_page_completed(self, page_record: PdfPageRecord) -> None:
        with self._page_status_lock:
            self._completed_page_count += 1
            self._emit_page_status_locked()

    def _record_page_submitted(self) -> None:
        with self._page_status_lock:
            self._submitted_page_count += 1
            self._emit_page_status_locked()

    def _emit_page_status(self) -> None:
        with self._page_status_lock:
            self._emit_page_status_locked()

    def _emit_page_status_locked(self) -> None:
        pending_submitted = max(0, self._submitted_page_count - self._completed_page_count)
        # 原位替换还没做完的页：记账时按「已完成」算了（与大幅面页同一条快速路径），界面上
        # 却既不是「已生成」也不是「原样保留」——它正等着、或正在原位替换。
        pending_inplace = len(self._pending_inplace_pages())
        self._queue.put(
            PdfPageRecoveryStatusMsg(
                total_pages=self._total_page_count,
                completed_pages=max(0, self._completed_page_count - pending_inplace),
                submitted_page_count=self._submitted_page_count,
                pending_submitted_page_count=pending_submitted,
                retrying_page_count=len(self._retrying_pages),
                retried_page_count=len(self._retried_pages),
                recovered_page_count=len(self._recovered_pages),
                placeholder_page_count=len(self._placeholder_pages),
                skipped_oversize_page_count=sum(
                    1
                    for prepared in self._prepared_files
                    for page in prepared.record.pages
                    if page.skipped_oversize and not page.blank_page
                    and not (page.inplace_requested and page.inplace_status in {"", "done"})
                    and not (page.word_requested and page.word_status == "done")
                    and page.babeldoc_status != "done"
                ),
            )
        )

    def _stop_wait_status(self) -> str:
        """中止后的等待状态行。

        这句话此前只在「检测到中止」和「又有页跑完了」两个时刻发出，而中止之后往往
        恰恰没有页再跑完——最后那几页正卡在上游的读超时里（实测 4 分 10 秒）。屏幕上
        于是四分钟一个字不动，看着像死掉了。现在它每隔几秒重发一次，并且明说在等什么。
        """
        pending_submitted = max(0, self._submitted_page_count - self._completed_page_count)
        if not pending_submitted:
            return "状态：正在停止任务：已提交的页面均已结束，正在完成最后处理。"
        waited = self._stop_wait_elapsed_label()
        return (
            f"状态：正在停止任务：已提交 {self._submitted_page_count} 页，正在等待 {pending_submitted} 页完成{waited}。"
            "这些页面需等待模型服务响应或超时，可能需要几分钟；"
            "已生成的页面和素材将予以保留。"
        )

    def _stop_wait_elapsed_label(self) -> str:
        if self._stop_wait_started_at is None:
            return ""
        seconds = int(max(0.0, time.monotonic() - self._stop_wait_started_at))
        if seconds < 60:
            return f"（已等待 {seconds} 秒）"
        return f"（已等待 {seconds // 60} 分 {seconds % 60} 秒）"

    def _emit_stop_wait_status(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if self._stop_wait_started_at is None:
            self._stop_wait_started_at = now
        if not force and now - self._stop_wait_last_emit < STOP_WAIT_STATUS_REFRESH_SECONDS:
            return
        self._stop_wait_last_emit = now
        self._queue.put(StatusMsg(self._stop_wait_status()))

    def _task_review_model(self) -> tuple[Any, int, int | None, str] | None:
        """这次任务的审核模型、并发、起步并发和签名；用不了时报错，返回 None，任务不开始。"""
        try:
            config = resolve_effective_model_config(self._settings, ROLE_PDF_REVIEW)
            mode = runtime_mode(config)
            chosen = (
                config,
                resolve_pdf_review_concurrency(self._settings, mode=mode),
                resolve_pdf_review_concurrency_start(self._settings, mode=mode),
                pdf_review_model_signature(self._settings),
            )
            if not provider_supports_capability(config.provider, "vision_text"):
                raise PdfReviewModelUnavailableError(
                    unsupported_capability_message("逐页审核模型", config.provider, "vision_text")
                )
            if not config.model:
                raise PdfReviewModelUnavailableError("逐页审核模型的名称不能为空")
            return chosen
        except PdfReviewModelUnavailableError as exc:
            reason = str(exc)
            _save_pdf_review_model_availability(
                self._settings,
                ok=False,
                message=reason,
                signature=_safe_pdf_review_model_signature(self._settings),
                checked_at=datetime.now().isoformat(timespec="seconds"),
            )
        except Exception as exc:  # noqa: BLE001 - init converted to UI error.
            logger.debug(f"[PDF] 解析审核模型配置失败原始错误：{exc!r}")
            reason = user_facing_reason(exc, fallback="请在设置中检查逐页审核模型的连接。")
        self._queue.put(ErrorMsg(message=f"逐页审核模型的设置不可用：{reason}"))
        return None

    def _task_issues(self, file_records: list[PdfFileRecord]) -> list[dict[str, Any]]:
        """结果里的待复核清单：逐页的那些，加上「审核中途关掉了」这一条。"""
        issues = _summary_issues(file_records)
        if self._review_switched_off:
            issues.append(
                {
                    # 不用 "type"：任务中心的复核表会把 type 当「问题」列显示出来。
                    "kind": "review_no_image_input",
                    "file": "",
                    "location_label": "整个任务",
                    "severity": "needs_review",
                    "problem": self._review_switched_off,
                    "status": "逐页审核",
                    "source_image_path": "",
                    "translated_image_path": "",
                }
            )
        return issues

    def _emit_review_status(self) -> None:
        with self._review_lock:
            self._emit_review_status_locked()

    def _emit_review_status_locked(self) -> None:
        self._queue.put(
            PdfReviewStatusMsg(
                enabled=self._settings.pdf.review_enabled,
                review_round=self._latest_review_round,
                review_total=self._review_total,
                review_processing_count=self._review_processing_count,
                review_passed_count=self._review_passed_count,
                review_failed_count=self._review_failed_count,
            )
        )

    def _record_text_batch_counts(self, retries: int, reductions: int) -> None:
        """原位替换、转 Word 的一页（一段）翻完后，把它的批次重试和降速次数记进报告。"""
        with self._counter_lock:
            self._text_retry_count += max(0, int(retries or 0))
            self._rate_limit_reduction_count += max(0, int(reductions or 0))

    def _finalize_placeholders(
        self,
        record: PdfFileRecord,
        translated_pages_dir: Path,
    ) -> None:
        failed_pages = [
            page
            for page in sorted(record.pages, key=lambda item: item.page_number)
            if page.status == "placeholder_pending"
        ]
        total_failed = len(failed_pages)
        for index, page in enumerate(failed_pages, start=1):
            failure_ordinal = f"{index}/{total_failed}"
            placeholder_path = translated_pages_dir / page_image_name(
                page.page_number,
                record.page_count,
                failed=True,
            )
            if page.incomplete and Path(page.source_image_path or "").is_file():
                write_untranslated_page(
                    page.source_image_path, placeholder_path, page_number=page.page_number, load_font=_load_placeholder_font)
            else:
                create_failure_placeholder_page(
                    page_number=page.page_number,
                    failure_ordinal=failure_ordinal,
                    error_summary=page.error,
                    source_image_path=page.source_image_path or "（无法读取此页，无原页图像）",
                    placeholder_path=placeholder_path,
                    width=page.source_width_px,
                    height=page.source_height_px,
                )
            page.status = "placeholder"
            page.placeholder = True
            page.failure_ordinal = failure_ordinal
            page.translated_image_path = str(placeholder_path)
            page.output_width_px = page.source_width_px
            page.output_height_px = page.source_height_px
            self._log("WARN", f"[{record.name}] 第 {page.page_number} 页已生成失败占位页 {failure_ordinal}")

    def _page_picture_file(
        self, record: PdfFileRecord, page: PdfPageRecord, temp_dir: Path, *, compressed: bool, keep: bool
    ) -> Path:
        """这一页的译后图存成的一页小 PDF（core/formats/pdf/pdf_page_files.py）。"""
        number = int(page.page_number)
        rotation = int(self._scan_page_rotations.get((str(record.source_path), number), 0) or 0)
        size = (page.page_width_pt, page.page_height_pt)

        def build(target: Path) -> bool:
            image_path = Path(page.translated_image_path)
            as_wanted = True
            if rotation in {90, 180, 270}:
                from core.formats.pdf.pdf_vector.classify import restore_scan_image

                restored_path = temp_dir / f"page_{number:04d}_restored.png"
                with Image.open(image_path) as translated_img:
                    restore_scan_image(translated_img, rotation).save(restored_path, format="PNG")
                image_path = restored_path
            if compressed:
                try:
                    image_path = _write_compressed_page_jpeg(image_path, temp_dir / f"page_{number:04d}.jpg")
                except Exception as exc:  # noqa: BLE001 - fall back per page.
                    as_wanted = False
                    self._log(
                        "WARN",
                        f"第 {number} 页压缩失败，这一页改用高清版："
                        f"{user_facing_reason(exc, fallback='这一页压缩时出错。')}",
                    )
            pdfium = _load_pdfium()
            document = pdfium.PdfDocument.new()
            try:
                _append_pdf_image_page(pdfium, document, image_path=image_path,
                                       page_width_pt=size[0], page_height_pt=size[1])
                document.save(target)
            finally:
                document.close()
            return as_wanted

        return self._page_files.page((str(record.source_path), compressed), number, Path(page.translated_image_path),
                                     (rotation, *size), build, keep=keep, scratch=temp_dir)

    def _assemble_translated_pdf(
        self,
        record: PdfFileRecord,
        output_pdf: Path,
        *,
        compressed: bool = False,
    ) -> None:
        pdfium = _load_pdfium()
        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        keep_pages = self._page_files.start((str(getattr(record, "source_path", "")), compressed))
        # 先写同目录的临时文件，整份写成功了再原子替换旧产物。装配中途失败（页图
        # 缺失、磁盘写满、模型不可用导致的重生成半途而废）时，上一次已经交付的
        # 高清/压缩 PDF 必须原样留在磁盘上：单页重新生成不该有机会把整份 PDF 弄丢，
        # 也不该在原地留下一个写了一半的坏文件。
        source_copy = Path(getattr(record, "source_copy_path", "") or "")
        with (staged_output(output_pdf.parent, ".building") as temp_pdf,
              marked_source(source_copy, _append_page_picture) as (marked, closed)):
            out_doc = pdfium.PdfDocument.new()
            # 大幅面页矢量直传要从「复制到输出目录的源 PDF」按需打开一次，而不是
            # 每页都开一次；大多数文件根本没有大幅面页，绝大多数情况下这个文档
            # 永远不会被打开。
            source_doc = None
            # 有页是整页导入的（矢量页）：pdfium 每导入一页都把它用到的字体复制一份，存完要合并。
            vector_imported = False
            # 追踪装订后每一页在输出 PDF 中的 0 起页码索引（兼容 ROUTE_WORD 变页数段导致的偏移）。
            page_output_indices: dict[int, int] = {}
            # 转 Word 段在输出里占的「起始页（0 起）、页数」：双语对照按段配对原文页和译文页。
            segment_output_ranges: dict[int, tuple[int, int]] = {}
            output_page_count = 0
            try:
                with tempfile.TemporaryDirectory(prefix="xl-translator-pdf-") as tmp_dir:
                    temp_dir = Path(tmp_dir)
                    done_segments = {int(item["segment"]): item for item in record.word_segments
                                     if item.get("status") == "done" and item.get("pdf_path")
                                     and Path(item["pdf_path"]).exists()}
                    imported_segments: set[int] = set()
                    for page in sorted(record.pages, key=lambda item: item.page_number):
                        if page.word_status == "done" and page.word_segment in done_segments:
                            # 转 Word 翻译的正文段：整段转回的 PDF 在段首一次拼进来，页数可能和
                            # 原文不同（中文通常更短）；段内其余页不再单独处理。
                            if page.word_segment not in imported_segments:
                                imported_segments.add(page.word_segment)
                                seg_info = done_segments[page.word_segment]
                                seg_doc = _open_pdf_document(Path(seg_info["pdf_path"]))
                                try:
                                    out_doc.import_pages(seg_doc)
                                    try:
                                        seg_page_count = int(len(seg_doc))
                                    except TypeError:
                                        seg_page_count = max(
                                            1,
                                            int(seg_info.get("last_page", page.page_number))
                                            - int(seg_info.get("first_page", page.page_number))
                                            + 1,
                                        )
                                finally:
                                    seg_doc.close()
                                segment_output_ranges[int(page.word_segment)] = (output_page_count, seg_page_count)
                                output_page_count += seg_page_count
                                vector_imported = True
                            continue
                        if page.babeldoc_status == "done" and page.babeldoc_pdf_path and Path(page.babeldoc_pdf_path).exists():
                            # 段落重排译好、通过检查的单页：和原位替换一样矢量导入，压缩版也不做有损处理。
                            babeldoc_doc = _open_pdf_document(Path(page.babeldoc_pdf_path))
                            try:
                                out_doc.import_pages(babeldoc_doc, pages=[0])
                            finally:
                                babeldoc_doc.close()
                            page_output_indices[int(page.page_number)] = output_page_count
                            output_page_count += 1
                            vector_imported = True
                            continue
                        if page.inplace_status == "done" and page.inplace_pdf_path and Path(page.inplace_pdf_path).exists():
                            # 原位替换或图像重绘数字不一致回退原图覆盖后的单页：矢量、原图数字与水印都在，压缩版不做有损处理。
                            inplace_doc = _open_pdf_document(Path(page.inplace_pdf_path))
                            try:
                                out_doc.import_pages(inplace_doc, pages=[0])
                            finally:
                                inplace_doc.close()
                            page_output_indices[int(page.page_number)] = output_page_count
                            output_page_count += 1
                            vector_imported = True
                            continue
                        if page.skipped_oversize:
                            # 装订顺序靠的是这个循环本身按页码顺序、逐页 append——
                            # 无论这一页是矢量导入还是栅格化图片页，只要在这里按
                            # 顺序处理，输出页序就和原文档一致，不需要额外记录
                            # 插入位置。压缩版也走这条分支：大幅面页不能被有损压缩。
                            if source_doc is None:
                                source_doc = _open_pdf_document(marked)
                            out_doc.import_pages(source_doc, pages=[page.page_number - 1])
                            page_output_indices[int(page.page_number)] = output_page_count
                            output_page_count += 1
                            vector_imported = True
                            continue
                        if not page.translated_image_path:
                            raise RuntimeError(f"第 {page.page_number} 页缺少译后页图像")
                        page_doc = _open_pdf_document(
                            self._page_picture_file(record, page, temp_dir, compressed=compressed, keep=keep_pages)
                        )
                        try:
                            out_doc.import_pages(page_doc)
                        finally:
                            page_doc.close()
                        page_output_indices[int(page.page_number)] = output_page_count
                        output_page_count += 1
                    out_doc.save(temp_pdf)
                out_doc.close()
                out_doc = None
                if vector_imported:
                    merge_identical_objects(temp_pdf)
                    _count, unsure = restore_file(temp_pdf, layer_states(marked) if closed else None)
                    if closed and not compressed and not is_marked(source_copy):
                        self._log("WARN", f"[{record.name}] {OLD_LAYERS_WARNING}")
                    if unsure and not compressed:
                        self._log("WARN", f"[{record.name}] {same_name_warning(unsure)}")
                placements = [Placement(number - 1, slot) for number, slot in page_output_indices.items()]
                for segment, (start, count) in segment_output_ranges.items():
                    info = done_segments[segment]
                    placements += segment_placements(int(info["first_page"]), int(info["last_page"]), start, count)
                if not carry(temp_pdf, [(marked, placements)], getattr(record, "bookmark_titles", None)) and not compressed:
                    self._log("WARN", f"[{record.name}] {NAVIGATION_FAILED_NOTE}")
                image_review_info: dict[str, Any] | None = None
                page_reviews, reviews_left_out = split_reviews(record, self._record_page_reviews_for_output(record))
                if page_reviews:
                    image_review_info, output_page_count = self._apply_image_review_pages(
                        temp_pdf,
                        page_reviews,
                        page_output_indices=page_output_indices,
                        segment_output_ranges=segment_output_ranges,
                        output_page_count=output_page_count,
                    )
            finally:
                if source_doc is not None:
                    source_doc.close()
                if out_doc is not None:
                    out_doc.close()
            replace_output(self._outputs, temp_pdf, output_pdf, self._output_metadata(record))
        if not compressed:
            if image_review_info is not None:
                record.__dict__["image_review"] = image_review_info
            else:
                record.__dict__.pop("image_review", None)
            record.reviews_attached = list((image_review_info or {}).get("source_pages") or ())
            record.reviews_left_out = reviews_left_out
            with self._page_status_lock:
                self._assembled_page_maps[str(record.source_path)] = {
                    "output_page_count": output_page_count,
                    "page_output_indices": page_output_indices,
                    "segment_output_ranges": segment_output_ranges,
                }

    def _resolve_pdf_concurrency(self, auto_concurrency: int | None = None) -> int:
        """Runtime page concurrency: the explicit setting wins, blank means default.

        「同时生成页数」and `--pdf-page-concurrency` both write
        `pdf.page_generation_concurrency`.  When it is set, it is the user
        saying a number out loud and it has to be the number we run; a blank
        value takes the default from core.surface_rate (cloud 10, local 3).
        """
        raw = self._settings.pdf.page_generation_concurrency
        if raw is None:
            fallback = (
                auto_concurrency
                if auto_concurrency is not None
                else PDF_PAGE_CONCURRENCY_DEFAULT
            )
            try:
                value = int(fallback)
            except (TypeError, ValueError):
                value = PDF_PAGE_CONCURRENCY_DEFAULT
            maximum = (
                2**31 - 1
                if self._settings.engine.concurrency_unlocked
                else PDF_PAGE_CONCURRENCY_SAFETY_CAP
            )
            return max(1, min(maximum, value))
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = PDF_PAGE_CONCURRENCY_DEFAULT
        maximum = (
            2**31 - 1
            if self._settings.engine.concurrency_unlocked
            else PDF_PAGE_CONCURRENCY_SAFETY_CAP
        )
        return max(1, min(maximum, value))

    def _build_summary(
        self,
        *,
        output_dir: Path,
        started: datetime,
        file_records: list[PdfFileRecord],
        stopped: bool,
        fatal_error: str,
        elapsed_sec: float | None = None,
        stop_reason: str | None = None,
    ) -> PdfTaskSummary:
        # ``elapsed_sec`` / ``stop_reason`` are overridden only when a finished
        # task regenerates one page: the gap between the run ending and that
        # click is idle time, and the original stop reason still describes how
        # the run itself ended.
        completed = datetime.now()
        status = determine_pdf_task_status(
            stopped=stopped,
            file_records=file_records,
            fatal_error=fatal_error,
        )
        total_pages = sum(record.page_count for record in file_records)
        generated_pdfs = sum(1 for record in file_records if record.translated_pdf_path)
        generated_images = sum(1 for record in file_records if record.translated_image_path)
        generated_docx = sum(1 for record in file_records if record.translated_docx_path)
        compressed_pdfs = sum(1 for record in file_records if record.compressed_pdf_path)
        placeholder_count = sum(record.placeholder_page_count for record in file_records)
        emergency_count = sum(record.emergency_ratio_normalized_count for record in file_records)
        retry_count = sum(record.retry_count for record in file_records) + self._text_retry_count
        skipped_oversize_count = sum(
            record.skipped_oversize_page_count for record in file_records
        )
        generated_page_count = sum(_real_generated_page_count(record) for record in file_records)
        unstarted_page_count = sum(_unstarted_page_count(record) for record in file_records)
        review_enabled = self._settings.pdf.review_enabled
        reviewed_page_count = sum(record.reviewed_page_count for record in file_records)
        review_passed_page_count = sum(record.review_passed_page_count for record in file_records)
        review_repaired_page_count = sum(record.review_repaired_page_count for record in file_records)
        review_failed_page_count = sum(record.review_failed_page_count for record in file_records)
        suspect_adopted_page_count = sum(
            record.suspect_adopted_page_count for record in file_records
        )
        review_retry_count = sum(record.review_retry_count for record in file_records)
        review_minor_suggestion_count = sum(
            record.review_minor_suggestion_count for record in file_records
        )
        partial_artifacts = any(record.pages or record.source_copy_path for record in file_records)
        return PdfTaskSummary(
            status=status,
            output_dir=str(output_dir),
            target_lang=self._settings.pdf.target_lang,
            target_lang_label=get_target_lang_display(
                self._settings.pdf.target_lang,
                self._settings.custom_target_langs,
                include_optional=True,
            ),
            started_at=started.isoformat(timespec="seconds"),
            completed_at=completed.isoformat(timespec="seconds"),
            elapsed_sec=(
                (completed - started).total_seconds()
                if elapsed_sec is None
                else float(elapsed_sec)
            ),
            file_count=len(file_records),
            total_page_count=total_pages,
            generated_pdf_count=generated_pdfs,
            generated_image_count=generated_images,
            generated_docx_count=generated_docx,
            placeholder_page_count=placeholder_count,
            emergency_ratio_normalized_count=emergency_count,
            retry_count=retry_count,
            skipped_oversize_page_count=skipped_oversize_count,
            generated_page_count=generated_page_count,
            unstarted_page_count=unstarted_page_count,
            compressed_pdf_enabled=bool(self._settings.pdf.generate_compressed_pdf),
            compressed_pdf_count=compressed_pdfs,
            compression_quality=PDF_COMPRESSED_JPEG_QUALITY_DEFAULT,
            compression_max_long_edge_px=PDF_COMPRESSED_MAX_LONG_EDGE_PX,
            review_enabled=review_enabled,
            image_review_pages=bool(getattr(self._settings.pdf, "image_review_pages", True)),
            review_switched_off=self._review_switched_off if review_enabled else "",
            review_level=self._settings.pdf.review_level,
            reviewed_page_count=reviewed_page_count,
            review_passed_page_count=review_passed_page_count,
            review_repaired_page_count=review_repaired_page_count,
            review_failed_page_count=review_failed_page_count,
            suspect_adopted_page_count=suspect_adopted_page_count,
            review_retry_count=review_retry_count,
            review_minor_suggestion_count=review_minor_suggestion_count,
            rate_limit_reduction_count=self._rate_limit_reduction_count,
            partial_artifacts_available=partial_artifacts,
            image_model_signature=_safe_image_model_signature(self._settings),
            pdf_review_model_signature=(
                _safe_pdf_review_model_signature(self._settings)
                if review_enabled
                else ""
            ),
            stopped=stopped,
            stop_reason=(
                (self._stop_reason if stopped else "")
                if stop_reason is None
                else str(stop_reason)
            ),
            files=file_records,
        )


def _build_pdf_file_item(path: Path, *, root: Path | None = None) -> PdfFileItem:
    page_count = _read_pdf_page_count(path)
    if page_count <= 0:
        raise ValueError("PDF 无可读页面或文件已损坏。")
    return PdfFileItem(
        path=path,
        name=path.stem,
        size_kb=round(path.stat().st_size / 1024, 1),
        page_count=page_count,
        source_type=SOURCE_TYPE_PDF,
        relative_path=_relative_scan_path(path, root or path.parent),
        format="pdf",
        oversized_page_count=_read_pdf_oversized_page_count(path),
    )


def _build_image_file_item(path: Path, *, root: Path | None = None) -> PdfFileItem:
    width, height = _validate_source_image(path)
    return PdfFileItem(
        path=path,
        name=path.stem,
        size_kb=round(path.stat().st_size / 1024, 1),
        page_count=1,
        source_type=SOURCE_TYPE_IMAGE,
        relative_path=_relative_scan_path(path, root or path.parent),
        format=path.suffix.lower().lstrip("."),
        width_px=width,
        height_px=height,
    )


def _read_pdf_page_count(path: Path) -> int:
    try:
        doc = _open_pdf_document(path)
    except Exception:
        return 0
    try:
        return len(doc)
    finally:
        doc.close()


def _read_pdf_oversized_page_count(path: Path) -> int | None:
    """扫描阶段统计一份 PDF 里有多少页会被「跳过大幅面页」命中。

    只读每页的 /MediaBox 尺寸（page.get_size()），不渲染、不解码内容流，
    量级和 _read_pdf_page_count 一样便宜，可以在扫描时对每个文件都跑一遍。

    任何异常（文件整体打不开、某一页读不出尺寸）都直接返回 None，绝不能把
    「读了一半」的部分计数当成确定值返回——调用方要靠 None 和
    PdfFileItem.oversized_page_count 一起维持「未知 vs 零」的三态语义，
    半成品计数一旦被当成 0，就会在界面上显示成「确认没有大幅面页」。
    """
    try:
        doc = _open_pdf_document(path)
    except Exception:
        return None
    try:
        count = 0
        for index in range(len(doc)):
            page = doc.get_page(index)
            try:
                width_pt, height_pt = page.get_size()
            finally:
                page.close()
            if is_oversized_page(width_pt, height_pt):
                count += 1
        return count
    except Exception:
        return None
    finally:
        doc.close()


def _validate_source_image(path: Path) -> tuple[int, int]:
    with Image.open(path) as image:
        if bool(getattr(image, "is_animated", False)) or int(getattr(image, "n_frames", 1) or 1) > 1:
            raise ValueError("暂不支持动图或多页图片。")
        normalized = ImageOps.exif_transpose(image)
        normalized.load()
        width, height = normalized.size
    if width <= 0 or height <= 0:
        raise ValueError("图片尺寸无效。")
    return int(width), int(height)


# 内置目标语言的显示名白名单，只用来识别「后缀式」译文命名（见
# _is_new_style_translated_name）。include_optional=True 保留了未来
# 启用可选语言的扩展口子；不传 custom_target_langs 是因为扫描目录时
# 走不到 AppSettings——用户自定义语言名不在这个白名单里，是已知的
# 口子，见 _is_new_style_translated_name 的说明。
# 「中文」是改名「简体中文」之前的显示名：以前产出的「xxx_中文_高清.pdf」也要认得。
_BUILTIN_TARGET_LANG_LABELS = frozenset(get_supported_languages(None, include_optional=True)) | {"中文"}

# 后缀式译文名末尾可能叠着修订号 `_R2` 和高清/压缩变体 `_高清`/`_压缩`，
# 识别时要先把这两层剥掉，才能拿到真正的语言标签去对白名单。
_REVISION_SUFFIX_RE = re.compile(r"_R\d+$")
_VARIANT_SUFFIX_RE = re.compile(r"_(?:高清|压缩)$")


def _is_new_style_translated_name(name: str) -> bool:
    """识别「原文名_语言标签[_高清/_压缩][_R修订号].ext」这种后缀式译文命名。

    V9.3.0 之前产出的译文用前缀式「译文(语言)_原文名」，`_should_skip_scanned_input`
    靠 startswith("译文(") 就能认出来；换成后缀式之后没有这么显眼的标记了，只能靠
    「最后一段是不是我们认识的语言名」来判断。这里刻意要求最后一段必须命中内置语言
    白名单，而不是「文件名里有下划线就算」——否则任何 `随便一个词_另一个词.pdf`
    都会被当成自己的产物跳过扫描，把用户真正想翻译的原文件挡在外面。
    即便加了白名单限制，风险也没有完全消除：如果用户自己的原文件恰好叫
    `xxx_中文.pdf`（没有 `_高清`/`_压缩` 兜底,比如图片译文或未分变体的 PDF 命名），
    会被误判成我们的产物而跳过翻译。带 `_高清`/`_压缩` 后缀的 PDF 命名风险很低
    （PDF 正式产线只会走这条路），裸后缀（图片、以及不区分变体时的 PDF 命名）风险
    略高，这里的取舍是接受这个小概率误伤，换来不用把 AppSettings 一路传进扫描函数。
    """
    stem = _REVISION_SUFFIX_RE.sub("", Path(name).stem)
    stem = _VARIANT_SUFFIX_RE.sub("", stem)
    if "_" not in stem:
        return False
    _, _, label = stem.rpartition("_")
    return label in _BUILTIN_TARGET_LANG_LABELS


def _should_skip_scanned_input(relative_path: Path) -> bool:
    parts = relative_path.parts
    if any(part.startswith(".") for part in parts):
        return True
    if PDF_PAGES_ROOT in parts:
        return True
    if is_under_generated_output_dir(parts):
        return True
    name = relative_path.name
    if name in {PDF_REPORT_FILENAME, PDF_MANIFEST_FILENAME}:
        return True
    if name.startswith("译文("):
        # 旧命名（前缀式）。磁盘上已经堆了大量这种命名的历史译文，改了命名规则
        # 也必须继续认得，不然用户一重新扫描旧输出目录，这些译文就被当成待翻的
        # 原文又翻一遍，白花 API 的钱。
        return True
    return _is_new_style_translated_name(name)


def _load_pdfium():
    try:
        import pypdfium2 as pdfium  # type: ignore
    except Exception as exc:  # noqa: BLE001 - installed dependency may be unusable.
        logger.debug(f"[PDF] pypdfium2 未安装或不可用：{exc!r}")
        raise RuntimeError("读取 PDF 的组件不可用，请重新安装本程序。") from exc
    return pdfium


def _open_pdf_document(path: Path):
    return _load_pdfium().PdfDocument(str(path))


# 「自动识别场景」概括文档时最多读这么多页的文字层；够判断文档类型，又不至于把
# 几百页的册子整本读一遍。
_PROFILE_TEXT_MAX_PAGES = 30




def _pdf_text_lines(path: Path, *, max_pages: int = _PROFILE_TEXT_MAX_PAGES) -> list[str]:
    """PDF 文字层里的文字，按行拆开；扫描件或文字已转成线条时返回空。"""
    seen = visible_text_lines(path, max_pages)
    if seen is not None:
        return seen
    try:
        kept = lines_without_unseen(path, max_pages)
    except Exception as exc:  # noqa: BLE001 - PyMuPDF 打不开的文件，照原来的办法读
        logger.warning(f"[PDF] 没能去掉看不见的字：{exc!r}")
        kept = {}
    doc = _open_pdf_document(path)
    lines: list[str] = []
    try:
        for index in range(min(len(doc), max_pages)):
            if index in kept:
                lines.extend(kept[index])
                continue
            page = doc[index]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_bounded()
                finally:
                    textpage.close()
            finally:
                page.close()
            lines.extend(line.strip() for line in str(text or "").splitlines() if line.strip())
    finally:
        doc.close()
    return lines


def _pdf_render_scale() -> float:
    return PDF_RENDER_DPI_DEFAULT / 72.0


def _pdf_render_scale_for_page(
    page_width_pt: float,
    page_height_pt: float,
    *,
    max_pixels: int | None = None,
) -> tuple[float, float]:
    """Return (pdfium scale, effective DPI) for one page, capped by total pixels.

    A fixed 300 DPI with no ceiling is fine right up until someone feeds in an
    A0 drawing with "skip oversized pages" off (it is off by default): that page
    alone is ~139 megapixels, i.e. a ~558MB pdfium bitmap plus a ~418MB PIL copy.
    Refusing the page would be worse than a soft answer, so the DPI drops for
    that page only, and the caller records the downgrade.
    """
    # 上限在调用时才解析，测试要能把它临时压小来验证降级路径。
    ceiling = PDF_PAGE_MAX_RENDER_PIXELS if max_pixels is None else int(max_pixels)
    scale = _pdf_render_scale()
    try:
        width_pt = float(page_width_pt)
        height_pt = float(page_height_pt)
    except (TypeError, ValueError):
        return scale, float(PDF_RENDER_DPI_DEFAULT)
    if width_pt <= 0 or height_pt <= 0:
        return scale, float(PDF_RENDER_DPI_DEFAULT)

    pixels = (width_pt * scale) * (height_pt * scale)
    if pixels <= ceiling:
        return scale, float(PDF_RENDER_DPI_DEFAULT)

    capped_scale = scale * (ceiling / pixels) ** 0.5
    dpi = max(PDF_PAGE_MIN_RENDER_DPI, capped_scale * 72.0)
    return dpi / 72.0, dpi


def _pdf_read_error_message(exc: Exception) -> str:
    if "password" in str(exc).lower():
        return "此 PDF 受密码或权限保护，暂时无法翻译。"
    logger.debug(f"[PDF] 打开 PDF 失败原始错误：{exc!r}")
    return f"PDF 读取失败：{user_facing_reason(exc, fallback='无法打开此 PDF，文件可能已损坏或扩展名与实际格式不符。')}"


def _append_pdf_image_page(
    pdfium,
    document,
    *,
    image_path: Path,
    page_width_pt: float,
    page_height_pt: float,
) -> None:
    image_object = pdfium.PdfImage.new(document)
    bitmap = None
    page = None
    try:
        if image_path.suffix.lower() in {".jpg", ".jpeg"}:
            image_object.load_jpeg(image_path, inline=True)
        else:
            with Image.open(image_path) as source:
                normalized = _to_white_rgb(ImageOps.exif_transpose(source))
                bitmap = pdfium.PdfBitmap.from_pil(normalized)
            image_object.set_bitmap(bitmap)
        image_object.set_matrix(pdfium.PdfMatrix().scale(page_width_pt, page_height_pt))
        page = document.new_page(page_width_pt, page_height_pt)
        page.insert_obj(image_object)
        page.gen_content()
    finally:
        if bitmap is not None:
            bitmap.close()
        if page is not None:
            page.close()


def _append_page_picture(page, document) -> None:
    """把 pdfium 的一页按整页图像翻译的清晰度画成图，加到 ``document`` 末尾。"""
    width, height = page.get_size()
    with tempfile.TemporaryDirectory(prefix="xl-translator-pdf-") as folder:
        picture = Path(folder) / "page.png"
        page.render(scale=_pdf_render_scale_for_page(width, height)[0]).to_pil().save(picture)
        _append_pdf_image_page(_load_pdfium(), document, image_path=picture, page_width_pt=width,
                               page_height_pt=height)


def _safe_ratio(width: int, height: int) -> float:
    try:
        width_value = float(width)
        height_value = float(height)
    except (TypeError, ValueError):
        return 0.0
    if width_value <= 0 or height_value <= 0:
        return 0.0
    return width_value / height_value


def _sanitize_filename_fragment(value: str) -> str:
    return clean_filename_fragment(value, "目标语言")


def _next_revision_number(target_dir: Path, stem: str, suffix: str) -> int:
    revision = 1
    pattern = re.compile(rf"^{re.escape(stem)}_R(\d+){re.escape(suffix)}$")
    for path in target_dir.iterdir() if target_dir.exists() else ():
        match = pattern.match(path.name)
        if match:
            revision = max(revision, int(match.group(1)) + 1)
    return revision


def _has_revision_files(target_dir: Path, stem: str, suffix: str) -> bool:
    pattern = re.compile(rf"^{re.escape(stem)}_R(\d+){re.escape(suffix)}$")
    return any(
        pattern.match(path.name)
        for path in target_dir.iterdir()
    ) if target_dir.exists() else False


def _safe_file_size(path: str | Path) -> int:
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def _record_has_raster_pages(record: PdfFileRecord) -> bool:
    """装配时是否至少有一页走栅格页图（压缩版唯一会变小的地方）。

    判断顺序和 ``_assemble_translated_pdf`` 的分支一致：转 Word 段、段落重排页、
    大幅面页（原位替换结果或原文矢量页）都是矢量导入，压缩版不碰它们。
    """
    done_segments = {
        int(item["segment"])
        for item in record.word_segments
        if item.get("status") == "done" and item.get("pdf_path") and Path(item["pdf_path"]).exists()
    }
    for page in record.pages:
        if page.word_status == "done" and page.word_segment in done_segments:
            continue
        if page.babeldoc_status == "done" and page.babeldoc_pdf_path and Path(page.babeldoc_pdf_path).exists():
            continue
        if (
            getattr(page, "inplace_status", "") == "done"
            and getattr(page, "inplace_pdf_path", "")
            and Path(page.inplace_pdf_path).exists()
        ):
            continue
        if page.skipped_oversize:
            continue
        return True
    return False


def _write_compressed_page_jpeg(source_path: Path, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source_path) as source:
        image = _to_white_rgb(source)
        long_edge = max(image.size)
        if long_edge > PDF_COMPRESSED_MAX_LONG_EDGE_PX:
            scale = PDF_COMPRESSED_MAX_LONG_EDGE_PX / float(long_edge)
            target_size = (
                max(1, int(round(image.width * scale))),
                max(1, int(round(image.height * scale))),
            )
            image = image.resize(target_size, Image.Resampling.LANCZOS)
        image.save(
            output_path,
            format="JPEG",
            quality=PDF_COMPRESSED_JPEG_QUALITY_DEFAULT,
            optimize=True,
            subsampling=0,
        )
    return output_path


def _to_white_rgb(image: Image.Image) -> Image.Image:
    if image.mode in {"RGBA", "LA"} or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, "white")
        canvas.alpha_composite(rgba)
        return canvas.convert("RGB")
    return to_8bit_gray(image).convert("RGB")


def _load_placeholder_font(size: int, *, bold: bool = False):
    # 占位页整页都是中文说明。Windows 上没有 CJK 字体候选时会掉到
    # ImageFont.load_default()，整段说明渲染成方框——用户根本读不到失败原因，
    # 所以 Windows 的常见 CJK 字体必须排在候选列表里。
    windows_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates = [
        # Windows：微软雅黑（Vista 起随系统安装）→ 黑体 → 宋体 → 等线。
        str(windows_fonts / ("msyhbd.ttc" if bold else "msyh.ttc")),
        str(windows_fonts / ("msyhbd.ttf" if bold else "msyh.ttf")),
        str(windows_fonts / "msyh.ttc"),
        str(windows_fonts / "simhei.ttf"),
        str(windows_fonts / "simsun.ttc"),
        str(windows_fonts / ("Deng b.ttf" if bold else "Deng.ttf")),
        str(windows_fonts / ("arialbd.ttf" if bold else "arial.ttf")),
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for candidate in candidates:
        path = Path(candidate)
        if not path.exists():
            continue
        try:
            return ImageFont.truetype(str(path), size=size)
        except Exception:
            continue
    return ImageFont.load_default(size=size)


def _font_line_height(font) -> int:
    try:
        bbox = font.getbbox("中文Ag")
        return max(1, int(bbox[3] - bbox[1]))
    except Exception:
        return 28


def _wrap_text_to_width(
    text: str,
    *,
    max_width: int,
    font,
    draw: ImageDraw.ImageDraw,
) -> list[str]:
    wrapped: list[str] = []
    for paragraph in str(text or "").splitlines() or [""]:
        current = ""
        for char in paragraph:
            candidate = current + char
            if current and _text_width(draw, candidate, font) > max_width:
                wrapped.append(current.rstrip())
                current = char.lstrip()
            else:
                current = candidate
        wrapped.append(current.rstrip())
    return wrapped or [""]


def _text_width(draw: ImageDraw.ImageDraw, text: str, font) -> int:
    try:
        bbox = draw.textbbox((0, 0), text, font=font)
        return int(bbox[2] - bbox[0])
    except Exception:
        return len(text) * 14


def _localized_pdf_placeholder_problem(error_summary: str) -> str:
    """Return the失败占位页's "问题描述" line — always a plain Chinese sentence."""
    raw = str(error_summary or "").strip()
    if not raw:
        return "未知错误。"
    # 质检类判定不走 humanize_error（它只认库/接口的错误串），这几个是我们
    # 自己产生的短代号，逐字翻过来就够。
    quality_labels = {
        "temporary image failure": "图像生成临时失败。",
        "low resolution": "生成图像分辨率过低。",
        "image generation failed": "图像生成失败。",
        "decode error": "生成图像无法解码。",
        "ratio error": "页面比例不匹配。",
    }
    for marker, sentence in quality_labels.items():
        if marker in raw.lower():
            return sentence
    return user_facing_reason(
        raw,
        fallback="图像翻译模型本次未返回可用结果。",
    )


# 一份文件「已经交出了什么产物」的全部字段。终态任务的单页重生成把它拍下来，
# 重生成没成功时原样还原：磁盘上的旧产物没被动过，记录也不该被动过。
_FILE_ARTIFACT_FIELDS = (
    "status",
    "error",
    "translated_pdf_path",
    "compressed_pdf_path",
    "bilingual_pdf_path",
    "bilingual_notes",
    "comments_lost_pages",
    "bookmark_titles",
    "translated_image_path",
    "translated_image_format",
    "compression_error",
    "high_quality_pdf_size_bytes",
    "compressed_pdf_size_bytes",
    "reviews_attached",
    "reviews_left_out",
)


def _file_artifact_snapshot(record: PdfFileRecord) -> dict[str, Any]:
    return {name: getattr(record, name) for name in _FILE_ARTIFACT_FIELDS}


def _restore_file_artifacts(record: PdfFileRecord, snapshot: dict[str, Any]) -> None:
    for name, value in snapshot.items():
        setattr(record, name, value)


# 一页「这一版跑出了什么结论」的全部字段：换回上一版时，这些要跟页图一起对调。
# 刻意不含源页相关字段（source_image_path / source_*_px / page_*_pt / render_dpi）——
# 那些描述的是原文页本身，两版之间不会变，对调它们只会给还原留下犯错的机会。
_PAGE_VERSION_FIELDS = (
    "translated_image_path",
    "status",
    "attempts",
    "error",
    "emergency_ratio_normalized",
    "ratio_letterboxed",
    "quality_flags",
    "quality_message",
    "placeholder",
    "incomplete",
    "failure_ordinal",
    "output_width_px",
    "output_height_px",
    "review_enabled",
    "reviewed",
    "review_status",
    "review_attempts",
    "review_issues",
    "review_minor_suggestions",
    "candidate_artifacts",
    "final_candidate_attempt",
    "page_text_pairs",
    "ocr_patch_review_items",
    "inplace_review_items",
    "checked",
    "check_notes",
    "corrections",
)


def _page_version_state(page: PdfPageRecord) -> dict[str, Any]:
    """把一页当前这一版的结论拍成可直接写进 task_history 的纯 JSON 结构。"""
    return copy.deepcopy({name: getattr(page, name) for name in _PAGE_VERSION_FIELDS})


def _apply_page_version_state(page: PdfPageRecord, state: dict[str, Any]) -> None:
    """把一份版本结论写回页记录；不认识的键一律忽略（旧数据可能少字段）。"""
    page.checked = False  # 旧数据没记，那一版就是没看过
    page.check_notes = ()
    page.corrections = []
    for name in _PAGE_VERSION_FIELDS:
        if name in state:
            setattr(page, name, copy.deepcopy(state[name]))


def _copy_page_record(source: PdfPageRecord, target: PdfPageRecord) -> None:
    for key, value in asdict(source).items():
        setattr(target, key, value)


def _write_image_candidate(image_bytes: bytes, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with Image.open(BytesIO(image_bytes)) as image:
            image.save(output_path, format="PNG")
    except Exception:
        output_path.write_bytes(image_bytes)


def _path_is_within(candidate: Path, base_dir: Path) -> bool:
    """Return whether a resolved path really lives under a resolved base dir."""
    try:
        resolved = candidate.resolve(strict=False)
        base = base_dir.resolve(strict=False)
    except OSError:
        return False
    return resolved == base or base in resolved.parents


def _short_review_text(value: str, *, limit: int = 200) -> str:
    """Return panel-safe text: no absolute paths, no unbounded model prose."""
    text = redact_absolute_paths(str(value or "")).strip()
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _page_review_summary(page: PdfPageRecord | None) -> str:
    if page is None:
        return ""
    problems = [
        str(issue.get("problem") or "").strip()
        for issue in page.review_issues
        if isinstance(issue, dict) and str(issue.get("problem") or "").strip()
    ]
    if problems:
        return _short_review_text("；".join(problems[:3]))
    return _short_review_text(page.error)


def _translated_page_output_path(
    translated_pages_dir: Path,
    *,
    page_record: PdfPageRecord,
    page_count: int,
    image_bytes: bytes,
    preserve_model_format: bool,
) -> Path:
    output_path = translated_pages_dir / page_image_name(page_record.page_number, page_count)
    if not preserve_model_format:
        return output_path
    return output_path.with_suffix(_image_extension_from_bytes(image_bytes))


def _write_translated_page_image(
    image_bytes: bytes,
    output_path: Path,
    *,
    preserve_model_format: bool,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if preserve_model_format:
        output_path.write_bytes(image_bytes)
        return
    with Image.open(BytesIO(image_bytes)) as image:
        image.save(output_path, format="PNG")


def _image_format_from_bytes(image_bytes: bytes) -> str:
    try:
        with Image.open(BytesIO(image_bytes)) as image:
            return str(image.format or "").upper()
    except Exception:
        return ""


def _image_extension_from_bytes(image_bytes: bytes) -> str:
    image_format = _image_format_from_bytes(image_bytes)
    return {
        "JPEG": ".jpg",
        "JPG": ".jpg",
        "PNG": ".png",
        "WEBP": ".webp",
        "BMP": ".bmp",
        "TIFF": ".tiff",
    }.get(image_format, f".{image_format.lower()}" if image_format else ".png")


def _image_format_from_path(path: str | Path) -> str:
    try:
        with Image.open(path) as image:
            return str(image.format or Path(path).suffix.lstrip(".")).upper()
    except Exception:
        return Path(path).suffix.lstrip(".").upper()


def _write_review_json(output_path: Path, result: PdfPageReviewResult) -> None:
    # Keep only structured review conclusions. Raw provider responses must not
    # be persisted into local result evidence.
    payload = {
        "pass": bool(result.passed),
        "blocking_issues": [
            {
                "type": issue.type,
                "location": issue.location,
                "problem": issue.problem,
                "suggestion": issue.suggestion,
            }
            for issue in result.blocking_issues
        ],
        "minor_suggestions": list(result.minor_suggestions),
        "summary": result.summary,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _safe_image_model_signature(settings: AppSettings) -> str:
    try:
        return image_model_signature(settings)
    except Exception:
        return ""


def _safe_pdf_review_model_signature(settings: AppSettings) -> str:
    try:
        return pdf_review_model_signature(settings)
    except Exception:
        return ""


