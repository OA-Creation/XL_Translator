"""PDF 生图与审图的逐页尝试。
PdfImageTranslationRunner 通过 PdfImageGenerationMixin 用它。

本文件里用到的 core.pdf_image_translation 模块级名字都写成 `_pit.名字`，
运行时到原模块里取，和搬家前是同一个对象，测试对原模块的 patch 也照样生效。
"""

# self 标成 PdfImageTranslationRunner（真正用这些方法的类），类型检查才认得 runner 的属性；
# pyright 不许 self 标成子类，所以本文件关掉这一条。
# pyright: reportGeneralTypeIssues=false

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
import dataclasses
import io
import os
from typing import TYPE_CHECKING, Any

from PIL import Image

from core.network_wait import READY, NetworkWaitLeft
from core.formats.pdf.pdf_network_wait import KeptImage, service_url
from core.formats.pdf.pdf_page_corrections import (
    corrected_context,
    corrected_pairs,
    correction_instructions,
    review_note,
)
from core.formats.pdf.pdf_scan_numbers import remember_output, redraw_instructions
from core.formats.pdf.pdf_number_forms import drawn_rows_with_points
from core.formats.pdf.pdf_review_list import list_note
from core.formats.pdf.pdf_page_check_notes import ReadImages, drawn_checked, model_checked, no_review_model, start_notes
from core.formats.pdf.pdf_image_number_guard import (
    PDF_QC_INVENTED_TEXT,
    PDF_QC_NUMBER_MISMATCH,
    PDF_QC_UNIT_MISMATCH,
    strict_num_key,
)
from core.formats.pdf.pdf_image_ocr_patch import (
    MAX_IMAGE_REDRAW_ATTEMPTS,
    PDF_QC_UNTRANSLATED_PAGE,
    UNTRANSLATED_PAGE_REVIEW_TEXT,
    UNTRANSLATED_PAGE_SPOT_KIND,
    ReviewSpot,
    augment_watermark_ocr_rows,
    build_page_review,
    build_redrawn_verify_lines,
    build_untranslated_patch_result,
    candidate_rank_score,
    detect_untranslated_page,
    has_layout_completeness_issues,
    has_residual_source_blocks,
    replace_mismatched_regions_by_ocr,
    review_issue_score,
)
from core.formats.pdf.pdf_models import SOURCE_TYPE_PDF
from core.formats.pdf.pdf_review_marks import (
    INVALID_REVIEW_REPLY,
    ReviewReplyUnreadableError,
    reply_unreadable,
    review_page_items,
    with_boxes,
)
from core.formats.pdf.pdf_incomplete_page import mark_incomplete
from core.formats.pdf.pdf_review_levels import LEVEL_OFF, PDF_QC_REVIEW_LABEL_UNCLEAR, label_notice
from core.raw_error_digest import with_raw_digest

PDF_QC_EMERGENCY_RATIO_NORMALIZED = "emergency_ratio_normalized"
EMERGENCY_RATIO_REVIEW_TEXT = "模型输出比例异常，已自动修正，请核对整页内容是否完整"
DIAG_FORCE_EMERGENCY_RATIO_ENV = "TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO"

if TYPE_CHECKING:
    from core.formats.pdf.pdf_image_translation import (  # noqa: F401
        PdfImageTranslationRunner,
        Any,
        PageQualityResult,
        Path,
        PdfPageRecord,
        WeightedApiScheduler,
    )


@contextmanager
def _released_after(scheduler: WeightedApiScheduler, lease: Any) -> Iterator[None]:
    try:
        yield
    finally:
        scheduler.release(lease)


@dataclasses.dataclass(frozen=True)
class _ReviewedCandidate:
    """审核没通过的一版译图，和它当时的问题。"""

    score: tuple[int, ...]
    image_bytes: bytes
    quality: PageQualityResult
    patch: Any
    attempt: int
    review_issues: list[dict[str, Any]]
    minor_suggestions: list[str]
    ocr_rows: Any = None
    whole_page: bool = True


def _is_blank(quality: PageQualityResult) -> bool:
    return "blank_page" in quality.review_reasons


def _review_score(result: Any) -> tuple[int, int, int]:
    """越小越好：回复读不懂的排最后（不知道有几处问题），再比要重画的、要复核的各几处。

    先比的是不是整页（``_ReviewedCandidate.whole_page``）：只画了一角的图往往只被记一个问题，
    光数个数会赢过整页译好、错了三个数字的那版。"""
    unreadable = any(issue.type == INVALID_REVIEW_REPLY for issue in result.blocking_issues)
    return (int(unreadable), len(result.blocking_issues), len(result.flagged_issues))


def _with_reading_doubts_only(quality: PageQualityResult, check_ctx: Any) -> PageQualityResult:
    """审核档位「关闭」：不查译图；画之前读原文时就存疑的数字照样标需复核。"""
    doubts = [str(item).strip() for item in getattr(check_ctx, "pre_read_issues", None) or () if str(item).strip()]
    message = "；".join(dict.fromkeys(doubts))
    return dataclasses.replace(
        quality,
        review_reasons=[PDF_QC_NUMBER_MISMATCH] if doubts else [],
        review_message=f"{message}，请核对数字" if doubts and "请核对数字" not in message else message,
    )


class PdfImageGenerationMixin:
    def _generate_page_attempts(
        self: PdfImageTranslationRunner,
        page_record: PdfPageRecord,
        page_count: int,
        translated_pages_dir: Path,
        review_candidates_dir: Path,
        max_attempts: int,
        scheduler: WeightedApiScheduler,
        review_scheduler: WeightedApiScheduler,
        model_config,
        review_model_config,
        *,
        source_type: str = SOURCE_TYPE_PDF,
        document_context: str = "",
        page_source: str = "",
    ) -> PdfPageRecord:
        output_path = translated_pages_dir / _pit.page_image_name(page_record.page_number, page_count)
        preserve_model_format = source_type == _pit.SOURCE_TYPE_IMAGE
        last_error = ""
        last_quality: PageQualityResult | None = None
        last_image_bytes: bytes = b""
        last_review_failed = False
        review_feedback = ""
        # 内容被画小的那张图：重做一次，重做没拿到可用结果时就交这张（不能让一页
        # 能看的译图变成失败占位页）。
        shrunk_fallback: tuple[bytes, PageQualityResult] | None = None
        # 重绘页数字/单位/自造句/版面结构/整页未翻译核对没通过的候选：最多重绘 2 次（共最多 3 次尝试），
        # 每轮按五维分层评分 (整页未翻译, 结构缺陷, 关键缺失权重, 红标, 浅蓝) 择优，0 问题立即早停。
        content_best: tuple[tuple[int, int, int, int, int], bytes, PageQualityResult, Any] | None = None
        # 比例异常候选：先按重绘次数上限重画，全部用尽且没有任何正常比例候选时才走比例修正兜底。
        ratio_fallback: tuple[bytes, PageQualityResult] | None = None
        # 审核没通过的几版里问题最少的一版：重画次数用完后交它，标需复核，不换成失败占位页。
        page_content_score = (0, 0, 0, 0, 0)
        review_best: _ReviewedCandidate | None = None
        small_spare: tuple[bytes, PageQualityResult] | None = None
        failed_image = translated_pages_dir / _pit.page_image_name(page_record.page_number, page_count, failed=True)
        reviewed_late = False
        # 模型不可用、整个任务要停：这一页已有画好的译图时先交付，再把这个错误抛出去。
        fatal_error: Exception | None = None
        initial_quality_flags = list(page_record.quality_flags)
        initial_quality_message = str(page_record.quality_message or "")
        initial_review_items = [
            dict(item) for item in (page_record.ocr_patch_review_items or []) if isinstance(item, dict)
        ]
        content_attempts = 0
        final_patch_res: Any = None
        target_language = _pit.get_target_lang_display(
            self._settings.pdf.target_lang,
            self._settings.custom_target_langs,
            include_optional=True,
        )
        # 先把这一页的字读准、翻好，清单交给图像模型照着画（core/pdf_page_text_list.py，#277）。
        # page_source 是这一页所在的文件；不给（老的调用方）就照旧只给翻译要求。
        instructions = ""
        redraw = getattr(self, "_number_redraw", None)
        if redraw and redraw.snapshot["page"] == page_record.page_number:
            instructions = redraw_instructions(redraw.snapshot)
            page_translations, check_ctx = self._confirmed_page_text((str(page_source), page_record.page_number), redraw.snapshot)
        else:
            found = self._page_text_after_outage(page_record, page_source, source_type, translated_pages_dir)
            if found is None:
                return self._page_not_started(page_record)
            page_translations = found
            check_ctx = self._page_text_check_context(page_record, page_source)
        corrections = self._corrections_in_use.get((str(page_source), page_record.page_number))
        # 按确认过的数字重画：没写对就保留上一版。用户自己写的改正不一样：图画出来就交付，不放心的地方标出来。
        confirmed_only = bool(instructions)
        read_ctx = check_ctx  # 「没核对」的说明只看原文读得怎样，用户写的字不算读到的原文
        if corrections:
            page_record.corrections = _pit.copy.deepcopy(corrections)  # 画好后任务出错中断，也不丢
            # 用户点名改正的几处：交给图像模型，也不让清单和核对跟它打架。只画一张（见 total_call_cap）。
            instructions = "\n".join(filter(None, (instructions, correction_instructions(corrections))))
            page_translations = corrected_pairs(page_translations, corrections)
            check_ctx = corrected_context(check_ctx, corrections, page_translations)
        page_record.page_text_pairs = len(page_translations)
        # 扫描件读出前几页的字后才写好整份说明（core/pdf_scan_scene.py）：提交这一页时还没有，这里再取一次
        if not document_context and page_source:
            document_context = self._document_contexts.get(str(page_source), "")
        # 自定义目标语言的说明（例如「用台湾用字」「用粤语口语」）也要交给图像模型，
        # 否则生图时只看到一个语言名。
        language_note = _pit.get_target_lang_description(
            self._settings.pdf.target_lang,
            self._settings.custom_target_langs,
        ).strip()
        if language_note:
            document_context = (
                f"Notes on the target language ({target_language}), written by the user:\n{language_note}"
                + (f"\n\n{document_context}" if document_context else "")
            )
        # 只在有说明、有清单时才传，老的/第三方的生图客户端不必认识这两个参数。
        optional: dict[str, Any] = {}
        if document_context:
            optional["document_context"] = document_context
        if page_translations:
            optional["page_translations"] = page_translations
        review_enabled = bool(self._settings.pdf.review_enabled and review_model_config is not None)
        page_record.review_enabled = review_enabled
        # 标不标、重不重画都由审核模型决定；本地核对只留给按确认过的数字重画的页（maple 2026-12-24）。
        # 读原文时存疑的数字也是本地的意见，只有这种页和「关闭」档才写出来。
        # 用户自己写的改正也由审核模型看，本地只查改正有没有印上去（_settle_corrections）。
        local_checks = confirmed_only and not corrections
        # 审核档位「关闭」：画完直接用。按确认过的数字重画时照样核对，那是用户点名要写对的数字。
        checks_off = self._settings.pdf.review_level == LEVEL_OFF and not local_checks
        keeps_doubts = local_checks or checks_off
        doubts_ctx = check_ctx if keeps_doubts else None
        page_hooks = self._inplace_hooks or self._page_text_hooks
        has_reader = getattr(page_hooks, "ocr_reader", None) is not None
        start_notes(page_record, read_ctx, has_reader=has_reader, checks_off=checks_off, by_model=not local_checks)
        if review_enabled and self._review_switched_off:
            # 审核模型在这次任务里已经确认用不了：这一页不再送审，按「未审核」交付。
            review_enabled = False
        if not review_enabled:
            no_review_model(page_record)
        # 质检容差必须跟着「这一页会被请求成什么尺寸」走，否则对只支持固定
        # 尺寸的模型（gpt-image-1）来说这道门谁都过不去，每页都跑满重试。
        ratio_tolerance = _pit.pdf_page_ratio_tolerance(
            source_width=page_record.source_width_px,
            source_height=page_record.source_height_px,
            model=str(getattr(model_config, "model", "") or ""),
        )
        if ratio_tolerance > _pit.PDF_ASPECT_RATIO_TOLERANCE + 1e-9:
            self._log(
                "INFO",
                f"{self._page_log_prefix(page_record)}当前模型仅支持固定尺寸输出，比例不符时将补充白边以保持原比例，"
                "不再重试。",
                visible=False,
            )
        # 内容重绘与上游/非内容失败分开计预算，避免单次上游波动吞掉内容重绘配额：
        # - 内容核对尝试（拿到图并完成内容检查）最多 MAX_IMAGE_REDRAW_ATTEMPTS (3) 次，0 问题立即早停；
        # - 上游异常 / 空图 / 质检或审核失败最多容忍 network_failure_limit (= page_retry_attempts + 1) 次；
        # - 单页总调用次数硬上限为 MAX_IMAGE_REDRAW_ATTEMPTS + page_retry_attempts (= 3 + max_attempts - 1)
        #   （默认 page_retry_attempts=1 时最多 4 次；未进入内容重绘时仍最多 max_attempts 次）。
        network_failure_limit = max(1, int(max_attempts))
        network_retry_limit = max(0, network_failure_limit - 1)
        total_call_cap = 1 if instructions else MAX_IMAGE_REDRAW_ATTEMPTS + network_retry_limit
        attempt = 1
        non_content_failures = 0
        put_back = False
        network_failed = False
        # 上次画好、等审核时断网暂停的图：接着审它，次数也接着算，不再画一张。
        page_key = (str(page_source), page_record.page_number)
        kept = None if confirmed_only else self._unreviewed_images.get(page_key)
        if kept is not None:
            attempt, content_attempts, non_content_failures = kept.counts
        # A 429 carries no image. Let the scheduler wait and resend, but never
        # send another paid generation after an image has been returned.
        while attempt <= total_call_cap:
            if self._image_model_rejected and kept is None:
                if any(item is not None for item in (review_best, shrunk_fallback, ratio_fallback)) and not confirmed_only:
                    break  # 前面画好的那版已经付过钱：交它
                return self._page_kept_after_image_model_rejected(page_record, source_type)
            if self._wait_for_network(page_record) != READY:
                put_back = True
                break
            if not page_translations and network_failed:
                # 断网时先翻文字那一步也没成：恢复后补上，不然这一页只能凭图像模型自己翻。
                found = self._page_text_after_outage(page_record, page_source, source_type, translated_pages_dir)
                if found is None:
                    put_back = True
                    break
                page_translations = found
                check_ctx = self._page_text_check_context(page_record, page_source)
                start_notes(page_record, check_ctx, has_reader=has_reader, checks_off=checks_off, by_model=not local_checks)
                if not review_enabled:
                    no_review_model(page_record)
                if corrections:
                    page_translations = corrected_pairs(page_translations, corrections)
                    check_ctx = corrected_context(check_ctx, corrections, page_translations)
                page_record.page_text_pairs = len(page_translations)
                if page_translations:
                    optional["page_translations"] = page_translations
                network_failed = False
            try:
                lease = scheduler.acquire_lease(
                    1,
                    should_stop=lambda: self._stopping_page_attempts() or self._retry_withdrawn(page_record),
                )
            except _pit.ApiSchedulerAcquireCancelled:
                break
            counts = (attempt, content_attempts, non_content_failures)
            # 用 with 而不用 finally：循环里的 finally 会让 pyright 查这个函数要 10 分钟以上，CI 会超时。
            with _released_after(scheduler, lease):
                try:
                    if self._network_down():
                        continue  # 排队等名额的时候断了网：让出名额，回去等
                    if self._stopping_page_attempts() or not self._claim_retry(page_record):
                        break
                    self._note_page_request_started(page_record)
                    # A number redraw brings the image it already paid for.
                    client: Any = redraw if instructions and redraw and redraw.has_image() else self._image_client
                    if kept is not None:
                        client = kept
                    if client is redraw or client is kept:
                        self._log("INFO", f"{self._page_log_prefix(page_record)}使用上次已经生成的页图，不再调用图像模型。")
                    else:
                        self._record_api_call()
                    image_bytes = client.generate_page(
                        source_image_path=_pit.Path(page_record.source_image_path),
                        target_language=target_language,
                        target_lang_code=self._settings.pdf.target_lang,
                        model_config=model_config,
                        review_feedback="\n".join(filter(None, (review_feedback, instructions))) or None,
                        **optional,
                    )
                    reviewed_late = kept is not None
                    if kept is not None:
                        self._unreviewed_images.pop(page_key, None)
                        kept = None
                    if instructions:
                        total_call_cap = 0
                        if redraw and image_bytes and client is not redraw:
                            redraw.keep_image(image_bytes)
                except Exception as exc:  # noqa: BLE001 - page/model classification.
                    if isinstance(exc, _pit.ImageModelUnavailableError) or _pit.is_model_unavailable_error(exc):
                        # 这条消息会直接当成任务的终止提示显示出来，所以在抛出时就
                        # 换成人话；原文留给 debug 日志。
                        _pit.logger.debug(f"[PDF] 图像模型不可用原始错误：{exc!r}")
                        error = _pit.ImageModelUnavailableError(
                            _pit._model_unavailable_reason(
                                exc,
                                fallback=(
                                    "图像翻译模型当前不可用，请在设置中检查此连接的 API 密钥、"
                                    "模型名称和账户额度。"
                                ),
                            )
                        )
                        if any(item is not None for item in (review_best, shrunk_fallback, ratio_fallback)) and not instructions:
                            fatal_error = error
                            break
                        raise error from exc
                    if self._note_network_fault(exc, page_record, paid_before=attempt > 1):
                        network_failed = True
                        continue
                    decision = _pit.handle_api_concurrency_limit(
                        exc,
                        scheduler=scheduler,
                        request_generation=lease.generation,
                        context_label=f"PDF 第 {page_record.page_number} 页",
                        error_callback=lambda message: self._record_rate_limit_reduction(message),
                        # 限流退避里睡的是整整 30 秒。不把停止标志交给它，用户点了停止
                        # 之后每一页都要先把这一觉睡完才肯回来，停止响应被拖成几十秒。
                        should_stop=self._stop_event.is_set,
                    )
                    if decision is not None and decision.should_retry:
                        _pit.time.sleep(0.2)
                        continue
                    non_content_failures += 1
                    # 原始异常文本（含接口地址、JSON 错误体）只进 debug 日志；
                    # 用户看到的每一处都用一句中文说明。
                    _pit.logger.debug(
                        f"[PDF] 第 {page_record.page_number} 页第 {attempt} 次生成失败原始错误：{exc!r}"
                    )
                    last_error = _pit.user_facing_reason(
                        exc,
                        fallback="图像翻译模型本次未返回可用结果，请稍后重试，或在设置中更换连接。",
                    )
                    self._record_page_retrying(page_record)
                    # 括号里是接口的原话（状态码 + 正文开头，已脱敏）：只看人话分不清是中转站没
                    # 渠道、模型选错还是别的（反馈 #39、#40）。
                    retry_note = _network_retry_note(non_content_failures, network_retry_limit)
                    self._log(
                        "WARN",
                        f"{self._page_log_prefix(page_record)}第 {non_content_failures} 次生成失败{retry_note}："
                        f"{with_raw_digest(last_error, exc)}",
                    )
                    if _pit.image_model_refused_page(exc):
                        # 接口通了却给不出图，多半是填了文字模型。以前这句只在连续两页都这样时才说，
                        # 只有一页的文件（反馈 #40）一直说不到；现在这一页的报错和最终的失败原因里
                        # 都带上，运行日志里说一次。
                        last_error = f"{last_error}{_pit.IMAGE_MODEL_ADVICE}"
                        self._note_wrong_image_model_once()
                    page_record.attempts = attempt
                    if self._image_output_guard.failed(exc, key=self._page_status_key(page_record)):
                        # 还没成功过一页，又连续两页都是「这个模型生成不了图」：不再一页页地试。
                        # 整页图像翻译时整个任务停下；其他翻译方式里，剩下要整页图像翻译的页保留原样。
                        try:
                            self._reject_image_model(model_config)
                        except _pit.ImageModelUnavailableError as error:
                            if instructions or not any(item is not None for item in (review_best, shrunk_fallback, ratio_fallback)):
                                raise
                            fatal_error = error
                            break
                    if non_content_failures >= network_failure_limit:
                        break
                    attempt += 1
                    continue
            # 这一页的请求顺利回来了：让限流后降下去的并发有机会升回来。
            if self._network is not None and not isinstance(client, KeptImage):
                self._network.connected()
            record_success = getattr(scheduler, "record_success", None)
            if record_success is not None:
                record_success(lease)

            if source_type != _pit.SOURCE_TYPE_IMAGE:
                image_bytes = _maybe_force_ratio_error_for_diag(
                    image_bytes,
                    page_number=page_record.page_number,
                    warn_log=lambda msg: self._log("WARN", f"{self._page_log_prefix(page_record)}{msg}"),
                )

            quality = _pit.check_page_quality(
                image_bytes,
                source_width=page_record.source_width_px,
                source_height=page_record.source_height_px,
                ratio_tolerance=ratio_tolerance,
                source_image_path=page_record.source_image_path or None,
            )
            if checks_off and quality.ok:
                quality = _with_reading_doubts_only(quality, check_ctx)
            page_record.attempts = attempt
            last_quality = quality
            page_content_score = (0, 0, 0, 0, 0)
            if _pit.PDF_QC_CONTENT_SHRUNK in quality.review_reasons:
                if shrunk_fallback is None and non_content_failures + 1 < network_failure_limit:
                    non_content_failures += 1
                    shrunk_fallback = (image_bytes, quality)
                    review_feedback = _pit.CONTENT_SHRUNK_RETRY_FEEDBACK
                    last_error = quality.review_message
                    self._record_page_retrying(page_record)
                    self._log(
                        "WARN",
                        f"{self._page_log_prefix(page_record)}第 {non_content_failures}/{network_failure_limit} 次自动检查未通过："
                        f"{quality.review_message}，重做一次。",
                    )
                    attempt += 1
                    continue
                quality = _with_final_shrunk_message(quality, retried=shrunk_fallback is not None)
                last_quality = quality
            elif shrunk_fallback is not None and quality.ok:
                # 重做后内容大小正常了：上一张缩小的图作废，只有后来的都不是整页时才用它。
                small_spare, shrunk_fallback = shrunk_fallback, None
            if quality.ok and check_ctx is not None and local_checks:
                if page_source:
                    doc_ctx_map = getattr(self, "_page_doc_contexts", None)
                    if isinstance(doc_ctx_map, dict):
                        with self._page_text_lock:
                            doc_ctx_map[(str(page_source), int(page_record.page_number))] = str(document_context or "")
                cache_key = (str(page_source), int(page_record.page_number)) if page_source else None
                verdict = self._verify_redrawn_page_content(
                    image_bytes,
                    check_ctx,
                    document_context=document_context,
                    cache_key=cache_key,
                )
                evaluated = self._evaluate_content_attempt(
                    image_bytes=image_bytes,
                    quality=quality,
                    verdict=verdict,
                    check_ctx=check_ctx,
                    page_record=page_record,
                    translated_pages_dir=translated_pages_dir,
                    document_context=document_context,
                    cache_key=cache_key,
                    attempt=attempt,
                )
                content_attempts += 1
                if evaluated is None:
                    # 0 条问题：提前停止，不重绘、不产生 PageReview
                    content_best = None
                    final_patch_res = None
                else:
                    score, cand_bytes, cand_quality, cand_patch, cand_feedback = evaluated
                    if score == (0, 0, 0, 0, 0):
                        # 贴回后 0 条问题：采用干净贴回图并立即提前停止
                        image_bytes = cand_bytes
                        quality = cand_quality
                        last_quality = quality
                        final_patch_res = cand_patch
                        content_best = None
                    else:
                        if content_best is None or score < content_best[0]:
                            content_best = (score, cand_bytes, cand_quality, cand_patch)
                        if cand_feedback and content_attempts < MAX_IMAGE_REDRAW_ATTEMPTS:
                            review_feedback = cand_feedback
                            last_error = cand_quality.review_message
                            self._record_page_retrying(page_record)
                            self._log(
                                "WARN",
                                f"{self._page_log_prefix(page_record)}第 {content_attempts}/{MAX_IMAGE_REDRAW_ATTEMPTS} 次译图核对未通过："
                                f"{cand_quality.review_message}，重绘重试。",
                            )
                            attempt += 1
                            continue
                        best_score, image_bytes, quality, final_patch_res = content_best
                        last_quality, content_best = quality, None
                        page_content_score = best_score
                        if best_score[0] > 0:
                            self._log("WARN", f"{self._page_log_prefix(page_record)}连续 {content_attempts} 次重绘均未完成翻译，{UNTRANSLATED_PAGE_REVIEW_TEXT}。")
            if quality.ok:
                self._apply_quality_flags(page_record, quality)
            last_image_bytes = image_bytes
            candidate_artifact: dict[str, Any] | None = None
            candidate_path: Path | None = None
            if review_enabled:
                candidate_dir = (
                    review_candidates_dir
                    / _pit.page_image_name(page_record.page_number, page_count).removesuffix(".png")
                )
                candidate_path = candidate_dir / f"attempt_{attempt:02d}.png"
                _pit._write_image_candidate(image_bytes, candidate_path)
                candidate_artifact = {
                    "attempt": attempt,
                    "candidate_image_path": str(candidate_path),
                    "review_path": "",
                    "quality_status": quality.status,
                    "review_status": "skipped",
                    "summary": "",
                }
                page_record.candidate_artifacts.append(candidate_artifact)
            # 这一版审不了时，交不交前面审过的那一版。那一版不是整页就不交它：没审过的也比它强，除非也是空白。
            keep_reviewed = review_best is not None and not confirmed_only and (
                review_best.whole_page or _is_blank(quality))
            if quality.ok:
                if self._review_switched_off:
                    if keep_reviewed:
                        break  # 新画的这版审不了：交前面审过的那一版
                    # 别的页刚确认审核模型用不了：这一页（包括重试中的）不再送审。
                    review_enabled = False
                    no_review_model(page_record)
                    if review_best is not None and not confirmed_only:
                        # 前一版（没画全，不用它）的审核结论不能跟着这一版交出去。
                        page_record.review_status, page_record.review_issues = "skipped", []
                        page_record.review_minor_suggestions = []
                if review_enabled and review_model_config is not None and candidate_path is not None and candidate_artifact is not None:
                    # 审核轮次必须自己计数，不能拿 attempt：attempt 是生成、质检、审核
                    # 共用的，生成失败或质检不过导致的重跑也会让它 +1，把它当成审核
                    # 轮次，报告里就出现「审核重试 1 次」而审核模型其实只跑了一次。
                    page_record.review_attempts += 1
                    self._begin_page_review(attempt)
                    review_request_error: Exception | None = None
                    try:
                        review_result = self._request_page_review(
                            page_record, candidate_path, target_language, review_scheduler, review_model_config, page_key, corrections,
                            page_translations)
                    except _pit.ApiSchedulerAcquireCancelled:
                        self._finish_page_review()
                        break
                    except NetworkWaitLeft:
                        self._finish_page_review()
                        if review_best is None and not instructions and not self._stopping_page_attempts():
                            self._unreviewed_images[page_key] = KeptImage(image_bytes, counts)
                            return self._page_not_started(page_record)
                        break
                    except Exception as exc:  # noqa: BLE001 - review participates in page recovery.
                        self._finish_page_review()
                        refused_images = _pit.looks_like_no_image_input(exc)
                        if not refused_images and (
                            isinstance(exc, _pit.PdfReviewModelUnavailableError) or _pit.is_model_unavailable_error(exc)
                        ):
                            _pit.logger.debug(f"[PDF] 审核模型不可用原始错误：{exc!r}")
                            error = _pit.PdfReviewModelUnavailableError(
                                _pit._model_unavailable_reason(
                                    exc,
                                    fallback=(
                                        "逐页审核模型当前不可用，请在设置中检查此连接的 API 密钥、"
                                        "模型名称和账户额度。"
                                    ),
                                )
                            )
                            if confirmed_only:
                                raise error from exc
                            # 任务会停下，但付过钱的译图留着：有审过的一版交那一版，没有就交这一版、写明没审核。
                            fatal_error = error
                            if keep_reviewed:
                                break
                        review_request_error = exc
                        _pit.logger.debug(f"[PDF] 审核请求失败原始错误：{exc!r}")
                        review_failure_reason = (
                            _pit.IMAGE_INPUT_NO_MESSAGE
                            if refused_images
                            else str(exc)
                            if isinstance(exc, ReviewReplyUnreadableError)
                            else _pit.user_facing_reason(exc, fallback="审核模型本次未返回可用结果。")
                        )
                        if self._review_input_guard.failed(exc, key=self._page_status_key(page_record)):
                            self._switch_off_review(review_model_config)
                        review_result = _pit.PdfPageReviewResult(
                            passed=False,
                            blocking_issues=[
                                _pit.PdfReviewIssue(
                                    type="review_request_failed",
                                    problem=review_failure_reason,
                                    suggestion="请重试审核或更换逐页审核模型。",
                                )
                            ],
                            summary=f"审核请求失败：{review_failure_reason}",
                        )
                    else:
                        self._finish_page_review()
                        self._review_input_guard.succeeded()
                        # 只有审核真的回了结果才算「调用成功」；请求出错的那条路不算。
                        self._mark_pdf_review_model_success()

                    review_path = candidate_path.with_name(f"attempt_{attempt:02d}_review.json")
                    _pit._write_review_json(review_path, review_result)
                    candidate_artifact["review_path"] = str(review_path)
                    if review_request_error is not None:
                        candidate_artifact["review_status"] = "error"
                        candidate_artifact["summary"] = review_result.summary
                        if keep_reviewed:
                            # 这一版没审成，不知道有没有更大的问题：交前面审过的那一版。
                            break
                        self._keep_for_another_review(page_key, image_bytes, counts)
                        # 这一轮的图就是交付图，上一轮的轻微建议不能跟着它交出去。
                        page_record.review_minor_suggestions = list(review_result.minor_suggestions)
                        if self._review_switched_off:
                            no_review_model(page_record)
                        # 没审成不等于有问题：不标待复核，由「没核对」说明写清楚（pdf_page_check_notes）。
                        page_record.review_status = "skipped"
                        page_record.review_issues = []
                        if confirmed_only:
                            page_record.review_status = "failed"
                            page_record.review_issues = [issue.__dict__ for issue in review_result.blocking_issues]
                            page_record.error = review_result.summary
                            self._record_page_review_failed()
                        # 审核异常保留候选图时也要按真实格式定扩展名：这条分支此前
                        # 一直用循环开头那个写死的 .png，模型返回 JPEG/WebP 时就会
                        # 写出一张「名叫 png 的 jpg」，装订和预览都要另猜格式。
                        output_path = _pit._translated_page_output_path(
                            translated_pages_dir,
                            page_record=page_record,
                            page_count=page_count,
                            image_bytes=image_bytes,
                            preserve_model_format=preserve_model_format,
                        )
                        width, height = self._write_accepted_page_image(
                            image_bytes,
                            output_path,
                            page_record=page_record,
                            quality=quality,
                            preserve_model_format=preserve_model_format,
                        )
                        page_record.status = "success"
                        page_record.translated_image_path = str(output_path)
                        page_record.output_width_px = width
                        page_record.output_height_px = height
                        page_record.final_candidate_attempt = attempt
                        self._record_generation_patch_result(page_record, page_source, output_path, final_patch_res, content_attempts or int(page_record.attempts or 1), check_ctx=doubts_ctx)
                        self._mark_image_model_success()
                        self._record_page_recovered(page_record)
                        self._log(
                            "WARN",
                            f"{self._page_log_prefix(page_record)}没能请模型审核这一页，译图照常采用。{review_result.summary}",
                        )
                        if fatal_error is not None:
                            raise fatal_error
                        return page_record
                    candidate_artifact["review_status"] = (
                        "passed" if review_result.passed else "failed"
                    )
                    candidate_artifact["summary"] = review_result.summary
                    # 轻微建议按轮次整体替换，不能跨轮累加：前几轮的候选图早就被丢掉了，
                    # 它们的建议若留在页记录上，就会被报告当成本次交付译文的建议展示出来，
                    # 「审核轻微建议」的条数也会被放大成重试轮数倍。与同一分支里
                    # review_issues 的赋值语义对齐；被丢弃那几轮的建议随候选图留在
                    # review_candidates/attempt_NN_review.json 里备查。
                    page_record.review_minor_suggestions = list(review_result.minor_suggestions)
                    if review_result.minor_suggestions:
                        self._log(
                            "INFO",
                            f"第 {page_record.page_number} 页审核轻微建议："
                            + "；".join(review_result.minor_suggestions[:3]),
                        )
                    if review_result.passed:
                        output_path = _pit._translated_page_output_path(
                            translated_pages_dir,
                            page_record=page_record,
                            page_count=page_count,
                            image_bytes=image_bytes,
                            preserve_model_format=preserve_model_format,
                        )
                        width, height = self._write_accepted_page_image(
                            image_bytes,
                            output_path,
                            page_record=page_record,
                            quality=quality,
                            preserve_model_format=preserve_model_format,
                        )
                        self._record_page_review_passed()
                        model_checked(page_record)
                        page_record.status = "success"
                        page_record.review_status = "passed"
                        # 上一轮没通过时留下的 blocking issue 必须清掉：面板的
                        # review_summary 优先读它，不清就会出现「通过」和上一轮那句
                        # 「编号标签误译」并排显示，同一行自相矛盾。
                        page_record.review_issues = []
                        if review_result.flagged_issues:
                            self._flag_unclear_labels(page_record, review_result)
                        page_record.translated_image_path = str(output_path)
                        page_record.output_width_px = width
                        page_record.output_height_px = height
                        page_record.final_candidate_attempt = attempt
                        self._record_generation_patch_result(page_record, page_source, output_path, final_patch_res, content_attempts or int(page_record.attempts or 1), check_ctx=doubts_ctx, review_issues=[issue.__dict__ for issue in review_result.flagged_issues])
                        self._mark_image_model_success()
                        log_attempt, log_limit = (
                            (min(content_attempts, MAX_IMAGE_REDRAW_ATTEMPTS), MAX_IMAGE_REDRAW_ATTEMPTS)
                            if content_attempts > 1
                            else (attempt, network_failure_limit)
                        )
                        self._log(
                            "OK",
                            self._page_success_log(
                                page_record,
                                log_attempt,
                                log_limit,
                                review_checked=True,
                            ),
                        )
                        self._record_page_recovered(page_record)
                        return page_record

                    non_content_failures += 1
                    last_review_failed = True
                    page_record.review_status = "retrying"
                    page_record.review_issues = [
                        issue.__dict__ for issue in review_result.blocking_issues
                    ]
                    last_error = _pit._review_failure_summary(review_result)
                    whole_page = review_result.whole_page and not _is_blank(quality)
                    candidate = _ReviewedCandidate(
                        score=(int(not whole_page), *page_content_score, *_review_score(review_result)),
                        whole_page=whole_page,
                        image_bytes=image_bytes, quality=quality, patch=final_patch_res, attempt=attempt,
                        review_issues=[
                            issue.__dict__ for issue in (*review_result.blocking_issues, *review_result.flagged_issues)
                        ],
                        minor_suggestions=list(review_result.minor_suggestions),
                        ocr_rows=getattr(self, "_redrawn_ocr_cache", {}).get((str(page_source), int(page_record.page_number))),
                    )
                    if reviewed_late and not whole_page and source_type != _pit.SOURCE_TYPE_IMAGE:
                        # 断网时先交出去的就是这张图，现在审出没画全：那一页也不能再当有译文。
                        self._old_page_is_incomplete(page_record, failed_image, candidate.review_issues)
                    # 一样多时用后一版：它是照着审核意见改过的。
                    if review_best is None or candidate.score <= review_best.score:
                        review_best = candidate
                    review_feedback = _pit._review_feedback_text(review_result)
                    self._log(
                        "WARN",
                        f"{self._page_log_prefix(page_record)}第 {non_content_failures}/{network_failure_limit} 轮审核未通过：{last_error}",
                    )
                    self._record_page_retrying(page_record)
                    if non_content_failures >= network_failure_limit:
                        break
                    attempt += 1
                    continue

                output_path = _pit._translated_page_output_path(
                    translated_pages_dir,
                    page_record=page_record,
                    page_count=page_count,
                    image_bytes=image_bytes,
                    preserve_model_format=preserve_model_format,
                )
                width, height = self._write_accepted_page_image(
                    image_bytes,
                    output_path,
                    page_record=page_record,
                    quality=quality,
                    preserve_model_format=preserve_model_format,
                )
                self._mark_image_model_success()
                page_record.status = "success"
                page_record.translated_image_path = str(output_path)
                page_record.output_width_px = width
                page_record.output_height_px = height
                self._record_generation_patch_result(page_record, page_source, output_path, final_patch_res, content_attempts or int(page_record.attempts or 1), check_ctx=doubts_ctx)
                log_attempt, log_limit = (
                    (min(content_attempts, MAX_IMAGE_REDRAW_ATTEMPTS), MAX_IMAGE_REDRAW_ATTEMPTS)
                    if content_attempts > 1
                    else (attempt, network_failure_limit)
                )
                self._log(
                    "OK",
                    self._page_success_log(
                        page_record,
                        log_attempt,
                        log_limit,
                        review_checked=False,
                    ),
                )
                self._record_page_recovered(page_record)
                return page_record

            if (
                quality.status == "ratio_error"
                and source_type != _pit.SOURCE_TYPE_IMAGE
                and not _is_siliconflow_ratio_reject(model_config, page_record, quality)
            ):
                ratio_fallback = (image_bytes, quality)
                content_attempts += 1
                last_review_failed = False
                last_error = quality.message
                if content_attempts < MAX_IMAGE_REDRAW_ATTEMPTS:
                    review_feedback = _with_ratio_retry_feedback(review_feedback, page_record)
                    self._record_page_retrying(page_record)
                    self._log(
                        "WARN",
                        f"{self._page_log_prefix(page_record)}第 {content_attempts}/{MAX_IMAGE_REDRAW_ATTEMPTS} 次自动检查未通过："
                        f"{quality.message}，重绘重试。",
                    )
                    attempt += 1
                    continue
                self._log(
                    "WARN",
                    f"{self._page_log_prefix(page_record)}第 {content_attempts}/{MAX_IMAGE_REDRAW_ATTEMPTS} 次自动检查未通过："
                    f"{quality.message}，重绘次数已用尽。",
                )
                break

            non_content_failures += 1
            last_review_failed = False
            last_error = quality.message
            self._record_page_retrying(page_record)
            retry_note = _network_retry_note(non_content_failures, network_retry_limit)
            self._log(
                "WARN",
                f"{self._page_log_prefix(page_record)}第 {non_content_failures} 次自动检查未通过{retry_note}：{quality.message}",
            )
            if non_content_failures >= network_failure_limit:
                break
            attempt += 1

        small_spare = small_spare or shrunk_fallback
        if review_best is not None and not review_best.whole_page and not confirmed_only and (
                small_spare is not None and not _is_blank(small_spare[1])):
            # 审过的都不是整页，而有一张只是画小了：交画小的。它没审过，别的图的结论不算在它头上。
            shrunk_fallback, review_best, last_review_failed = small_spare, None, False
            page_record.review_status, page_record.review_issues = "skipped", []
            page_record.review_minor_suggestions = []

        if (review_best is not None and not review_best.whole_page and not confirmed_only
                and source_type != _pit.SOURCE_TYPE_IMAGE):
            if put_back and fatal_error is None and not self._stopping_page_attempts():
                return self._page_not_started(page_record, last_error)  # 断网暂停，次数还没用完：继续后再画
            mark_incomplete(page_record, failed_image, review_best.review_issues)
            self._record_page_review_failed()
            self._record_page_placeholder(page_record)
            self._log_page_not_generated(page_record)
            if fatal_error is not None:
                raise fatal_error
            return page_record

        # 按确认过的数字重画时不走这里：没过审核就保留上一版译文。
        if review_best is not None and not confirmed_only and page_record.status != "success":
            accepted = self._accept_quality_fallback(
                page_record,
                (review_best.image_bytes, review_best.quality),
                page_count=page_count,
                translated_pages_dir=translated_pages_dir,
                preserve_model_format=preserve_model_format,
                last_review_failed=True,
            )
            # 任务最后还要拿译图里读出的字再查一遍数字：读的必须是交付的这一版，不是后来画的那版。
            with self._page_text_lock:
                ocr_cache = self.__dict__.setdefault("_redrawn_ocr_cache", {})
                ocr_key = (str(page_source), int(page_record.page_number))
                ocr_cache.pop(ocr_key, None)
                if review_best.ocr_rows is not None:
                    ocr_cache[ocr_key] = review_best.ocr_rows
            model_checked(accepted)
            accepted.review_issues = review_best.review_issues
            accepted.review_minor_suggestions = review_best.minor_suggestions
            accepted.final_candidate_attempt = review_best.attempt
            self._record_generation_patch_result(
                accepted, page_source, _pit.Path(accepted.translated_image_path), review_best.patch,
                content_attempts or int(accepted.attempts or 1), check_ctx=doubts_ctx,
                review_issues=review_best.review_issues,
            )
            self._log(
                "WARN",
                f"{self._page_log_prefix(page_record)}审核仍未通过，已采用问题最少的一版（第 {review_best.attempt} 次生成），"
                "并标记为需人工复核。",
            )
            if fatal_error is not None:
                raise fatal_error
            return accepted

        if shrunk_fallback is not None and page_record.status != "success":
            accepted = self._accept_shrunk_fallback(
                page_record,
                shrunk_fallback,
                page_count=page_count,
                translated_pages_dir=translated_pages_dir,
                preserve_model_format=preserve_model_format,
                last_review_failed=last_review_failed,
            )
            self._record_generation_patch_result(
                accepted, page_source, _pit.Path(accepted.translated_image_path), None,
                content_attempts or int(accepted.attempts or 1), check_ctx=doubts_ctx,
            )
            if fatal_error is not None:
                raise fatal_error
            return accepted

        if content_best is not None and page_record.status != "success":
            best_score, best_bytes, best_quality, best_patch = content_best
            if best_score[0] > 0:
                self._log("WARN", f"{self._page_log_prefix(page_record)}连续 {max(1, content_attempts)} 次重绘均未完成翻译，{UNTRANSLATED_PAGE_REVIEW_TEXT}。")
            accepted = self._accept_quality_fallback(
                page_record,
                (best_bytes, best_quality),
                page_count=page_count,
                translated_pages_dir=translated_pages_dir,
                preserve_model_format=preserve_model_format,
                last_review_failed=last_review_failed,
            )
            self._record_generation_patch_result(accepted, page_source, _pit.Path(accepted.translated_image_path), best_patch, content_attempts or int(accepted.attempts or 1), check_ctx=doubts_ctx)
            return accepted

        if (
            source_type != _pit.SOURCE_TYPE_IMAGE
            and not last_review_failed
            and (
                ratio_fallback is not None
                or (
                    not put_back  # 等网络时放回去的页还有次数没用，不能判成失败页
                    and last_quality is not None
                    and last_quality.status == "ratio_error"
                    and bool(last_image_bytes)
                )
            )
        ):
            fallback_bytes, fallback_quality = (
                ratio_fallback if ratio_fallback is not None else (last_image_bytes, last_quality)
            )
            if fallback_quality is not None and _is_siliconflow_ratio_reject(model_config, page_record, fallback_quality):
                # SiliconFlow's free-form image-edit route can return a square or otherwise
                # reshaped page.  Stretching that candidate into A4 creates a misleading
                # "successful" PDF with unreadable content; keep the failure visible and tell
                # the user which class of model to switch to instead.
                if instructions and redraw:
                    redraw.discard_image()
                page_record.status = "placeholder_pending"
                page_record.placeholder = True
                page_record.translated_image_path = str(
                    translated_pages_dir / _pit.page_image_name(page_record.page_number, page_count, failed=True)
                )
                page_record.error = (
                    "图像模型未能保持原页比例，未采用这页译图。"
                    f"{_pit.IMAGE_MODEL_ADVICE}"
                )
                self._record_page_placeholder(page_record)
                self._log(
                    "WARN",
                    f"{self._page_log_prefix(page_record)}图像模型未能保持原页比例，未强行采用；"
                    f"{_pit.IMAGE_MODEL_ADVICE}",
                )
                if fatal_error is not None:
                    raise fatal_error
                return page_record
            accepted = self._finalize_emergency_ratio_fallback(
                page_record,
                fallback_bytes,
                output_path=output_path,
                translated_pages_dir=translated_pages_dir,
                ratio_tolerance=ratio_tolerance,
                check_ctx=doubts_ctx,
                document_context=document_context,
                page_source=page_source,
                last_error=last_error,
                attempts=max(1, int(page_record.attempts or content_attempts or 1)),
                initial_quality_flags=initial_quality_flags,
                initial_quality_message=initial_quality_message,
                initial_review_items=initial_review_items,
                checks_off=checks_off or bool(corrections),
                local_checks=local_checks,
            )
            if fatal_error is not None:
                raise fatal_error
            return accepted

        if fatal_error is not None:
            raise fatal_error
        if put_back or self._stopping_page_attempts() or self._retry_withdrawn(page_record):
            # 中止时这一页没跑出任何可用结果：它可能一次模型调用都没发生（在队列里
            # 等着，闸门直接取消），也可能跑到一半被截断。无论哪种，它都不是「试过
            # 了没成」，不该被烧成失败占位页塞进交付产物、更不该让整份文件被判成
            # 「全部页面已完成」。退回「未开始」，交给主循环撤掉这条页记录：报告如实
            # 报截断，续译时这一页还能重新排队。
            return self._page_not_started(page_record, last_error)

        if instructions and redraw and last_image_bytes:
            # An image came back and was not acceptable. Offering it again would only fail again.
            redraw.discard_image()

        if source_type == _pit.SOURCE_TYPE_IMAGE:
            page_record.status = _pit.PDF_OUTPUT_STATE_FAILED
            page_record.placeholder = False
            if last_review_failed:
                page_record.review_status = "failed"
                self._record_page_review_failed()
            page_record.translated_image_path = ""
            page_record.error = last_error or "此页未能生成译图"
            self._record_page_failed(page_record)
            self._log_page_not_generated(page_record)
            return page_record

        page_record.status = "placeholder_pending"
        page_record.placeholder = True
        if last_review_failed:
            page_record.review_status = "failed"
            self._record_page_review_failed()
        page_record.translated_image_path = str(
            translated_pages_dir / _pit.page_image_name(page_record.page_number, page_count, failed=True)
        )
        page_record.error = last_error or "此页未能生成译图"
        self._record_page_placeholder(page_record)
        self._log_page_not_generated(page_record)
        return page_record

    def _request_page_review(
        self: PdfImageTranslationRunner, page_record: PdfPageRecord, candidate_path: Path,
        target_language: str, review_scheduler: Any, review_model_config: Any, page_key: tuple[str, int],
        corrections: Any = None, page_translations: Sequence[tuple[str, str]] = (),
    ) -> Any:
        note = list_note(page_translations, self._settings.pdf.review_level,
                         corrections=review_note(corrections) if corrections else "")
        if corrections:
            # The picture is paid for and the person waits for it: it is delivered, marked, when nobody can review it.
            try:
                return self._ask_page_review(page_record, candidate_path, target_language, review_scheduler, review_model_config, page_key,
                                             user_note=note)
            except Exception as exc:
                if isinstance(exc, (NetworkWaitLeft, _pit.ApiSchedulerAcquireCancelled, _pit.PdfReviewModelUnavailableError)) or (
                    _pit.is_model_unavailable_error(exc)
                ):
                    raise RuntimeError("corrected page not reviewed") from exc
                raise
        try:
            return self._ask_page_review(page_record, candidate_path, target_language, review_scheduler, review_model_config, page_key,
                                         **({"user_note": note} if note else {}))
        except (NetworkWaitLeft, _pit.ApiSchedulerAcquireCancelled) as exc:
            if self._number_redraw or self._retry_withdrawn(page_record):
                raise
            # The task stops or pauses. The picture is paid for: it is delivered as not reviewed, so it also stays when the
            # paused task is ended. After a pause it goes to the review once more.
            self._note_review_not_resent(page_key)
            raise RuntimeError("no review before the task stopped or paused") from exc

    def _ask_page_review(
        self: PdfImageTranslationRunner, page_record: PdfPageRecord, candidate_path: Path,
        target_language: str, review_scheduler: Any, review_model_config: Any, page_key: tuple[str, int], **note: str,
    ) -> Any:
        """Ask the review model about one page image; waits while the service limits requests or the network is down.

        A review that broke off after it was sent may be paid already: it is sent again once per page and task.
        When a stop or a pause comes before that, the page is delivered as if the review had just failed."""
        url = service_url(review_model_config)
        broke_off: Exception | None = None
        asked_again = False
        while True:
            if self._wait_for_service(page_record, url) != READY:
                if broke_off is not None and not self._retry_withdrawn(page_record):
                    self._note_review_not_resent(page_key)
                    raise broke_off
                if asked_again and self._stop_event.is_set():
                    raise ReviewReplyUnreadableError("审核模型的回复读不懂。")
                raise NetworkWaitLeft("网络断开，任务已暂停或停止，这一页还没审核。")
            generation: int | None = None
            try:
                with review_scheduler.slot(
                    1,
                    category=_pit.API_REQUEST_CATEGORY_RECOVERY,
                    should_stop=self._stop_event.is_set,
                ) as review_lease:
                    generation = review_lease.generation
                    if self._network_down() and self._waits_with_network(url):
                        continue  # 排队时断了网：让出名额，回去等
                    self._record_review_api_call()
                    result = self._review_client.review_page(
                        source_image_path=_pit.Path(page_record.source_image_path),
                        translated_image_path=candidate_path,
                        target_language=target_language,
                        model_config=review_model_config,
                        level=self._settings.pdf.review_level,
                        ui_language=self._settings.appearance.ui_language,
                        **note,
                    )
                self._service_answered(url)
                if not reply_unreadable(result):
                    return result
                if asked_again or self._stopping_page_attempts():
                    raise ReviewReplyUnreadableError("审核模型的回复读不懂。")
                asked_again = True
                self._log("WARN", f"{self._page_log_prefix(page_record)}审核模型的回复读不懂，用同一张译图再问一次。")
            except _pit.ApiSchedulerAcquireCancelled:
                if broke_off is not None:
                    raise broke_off from None
                if asked_again:
                    raise ReviewReplyUnreadableError("审核模型的回复读不懂。") from None
                raise
            except Exception as exc:
                if (
                    isinstance(exc, (_pit.PdfReviewModelUnavailableError, ReviewReplyUnreadableError))
                    or _pit.is_model_unavailable_error(exc)
                    or _pit.looks_like_no_image_input(exc)
                ):
                    raise
                if self._note_service_fault(exc, url):
                    continue
                if self._may_resend_review(exc, url, page_key):
                    self._log("WARN", f"{self._page_log_prefix(page_record)}审核时网络断开，恢复后重发一次审核。")
                    broke_off = exc
                    continue
                decision = _pit.handle_api_concurrency_limit(
                    exc,
                    scheduler=review_scheduler,
                    request_generation=generation,
                    context_label=f"PDF 第 {page_record.page_number} 页审核",
                    error_callback=lambda message: self._record_rate_limit_reduction(message),
                    should_stop=self._stop_event.is_set,
                )
                if decision is None or not decision.should_retry:
                    raise

    def _page_not_started(
        self: PdfImageTranslationRunner, page_record: PdfPageRecord, reason: str = "",
    ) -> PdfPageRecord:
        page_record.status = _pit.PDF_PAGE_STATUS_STOPPED_UNSTARTED
        page_record.placeholder = False
        page_record.translated_image_path = ""
        page_record.error = reason or "任务已停止，此页尚未生成结果。"
        return page_record

    def _finalize_emergency_ratio_fallback(
        self: PdfImageTranslationRunner,
        page_record: PdfPageRecord,
        fallback_bytes: bytes,
        *,
        output_path: Path,
        translated_pages_dir: Path,
        ratio_tolerance: float,
        check_ctx: Any,
        document_context: str,
        page_source: str,
        last_error: str,
        attempts: int,
        initial_quality_flags: list[str],
        initial_quality_message: str,
        initial_review_items: list[dict[str, Any]],
        checks_off: bool = False,
        local_checks: bool = False,
    ) -> PdfPageRecord:
        """重绘次数用尽后走自动修正页面比例兜底：保留已有复核项并强制附复核页；``local_checks`` 时补跑数字校验/贴回/复检。"""
        width, height = _pit.normalize_image_to_source_ratio(
            fallback_bytes,
            source_width=page_record.source_width_px,
            source_height=page_record.source_height_px,
            output_path=output_path,
        )
        dst_content_rect = _normalized_content_rect(fallback_bytes, canvas_width=width, canvas_height=height)
        normalized_bytes = output_path.read_bytes()
        norm_qc = _pit.check_page_quality(
            normalized_bytes,
            source_width=page_record.source_width_px,
            source_height=page_record.source_height_px,
            ratio_tolerance=ratio_tolerance,
            source_image_path=page_record.source_image_path or None,
        )

        cache_key = (str(page_source), int(page_record.page_number)) if page_source else None
        if page_source:
            doc_ctx_map = getattr(self, "_page_doc_contexts", None)
            if isinstance(doc_ctx_map, dict):
                with self._page_text_lock:
                    doc_ctx_map[(str(page_source), int(page_record.page_number))] = str(document_context or "")
        verdict = (
            self._verify_redrawn_page_content(
                normalized_bytes,
                check_ctx,
                document_context=document_context,
                cache_key=cache_key,
            )
            if check_ctx is not None and local_checks
            else None
        )

        hooks = self._inplace_hooks or self._page_text_hooks
        ocr_reader = getattr(hooks, "ocr_reader", None) if hooks is not None and local_checks else None
        src_img_path = _pit.Path(page_record.source_image_path) if page_record.source_image_path else None
        patch_res: Any = None
        if ocr_reader is not None and src_img_path is not None and src_img_path.is_file():
            raw_tmp = translated_pages_dir / f".p{page_record.page_number:04d}_emerg_raw.png"
            clean_tmp = translated_pages_dir / f".p{page_record.page_number:04d}_emerg_clean.png"
            translated_pages_dir.mkdir(parents=True, exist_ok=True)
            try:
                raw_tmp.write_bytes(normalized_bytes)
                patch_res = replace_mismatched_regions_by_ocr(
                    src_img_path,
                    raw_tmp,
                    clean_tmp,
                    ocr_reader=ocr_reader,
                    check_ctx=check_ctx,
                    target_lang=str(self._settings.pdf.target_lang or "zh"),
                    document_context=document_context,
                    page_number=int(page_record.page_number),
                    attempts=attempts,
                    dst_content_rect=dst_content_rect,
                )
                if patch_res is not None and patch_res.applied and clean_tmp.is_file():
                    output_path.write_bytes(clean_tmp.read_bytes())
                    with Image.open(output_path) as patched_im:
                        width, height = patched_im.size
            except Exception as exc:  # noqa: BLE001 - fall back to verdict and emergency review item
                _pit.logger.debug(f"[PDF] 第 {page_record.page_number} 页比例修正兜底贴回核对失败：{exc!r}")
                self._read_images().discard(normalized_bytes)
            finally:
                for tmp in (raw_tmp, clean_tmp):
                    try:
                        if tmp.is_file():
                            tmp.unlink()
                    except OSError as exc:
                        _pit.logger.debug(f"[PDF] 清理比例修正临时文件 {tmp} 失败：{exc!r}")

        pre_issues = list(
            dict.fromkeys(
                str(item).strip()
                for item in (getattr(check_ctx, "pre_read_issues", ()) or ())
                if str(item).strip()
            )
        )
        numbered_spots, numbered_issues = _collect_emergency_review_entries(
            initial_review_items=initial_review_items,
            pre_read_issues=pre_issues,
            patch_res=patch_res,
            verdict=verdict,
        )

        flags: list[str] = list(dict.fromkeys(initial_quality_flags))
        if PDF_QC_EMERGENCY_RATIO_NORMALIZED not in flags:
            flags.append(PDF_QC_EMERGENCY_RATIO_NORMALIZED)
        norm_extra_flags = [] if checks_off else [r for r in norm_qc.review_reasons if r != _pit.PDF_QC_CONTENT_SHRUNK]
        for flag in norm_extra_flags:
            if flag not in flags:
                flags.append(flag)
        if verdict is not None:
            for flag in verdict.flags:
                if flag not in flags:
                    flags.append(flag)
        if pre_issues and PDF_QC_NUMBER_MISMATCH not in flags:
            flags.append(PDF_QC_NUMBER_MISMATCH)
        if patch_res is not None and patch_res.applied and patch_res.review_issues:
            if any(sp.kind == "unit_mismatch" for sp in patch_res.review_spots) and PDF_QC_UNIT_MISMATCH not in flags:
                flags.append(PDF_QC_UNIT_MISMATCH)
            if any(sp.kind == "invented_sentence" for sp in patch_res.review_spots) and PDF_QC_INVENTED_TEXT not in flags:
                flags.append(PDF_QC_INVENTED_TEXT)
            if review_issue_score(patch_res.review_issues)[0] > 0 and PDF_QC_NUMBER_MISMATCH not in flags:
                flags.append(PDF_QC_NUMBER_MISMATCH)

        msg_parts: list[str] = [EMERGENCY_RATIO_REVIEW_TEXT]
        if initial_quality_message and initial_quality_message not in msg_parts:
            msg_parts.append(initial_quality_message)
        for pre_issue in pre_issues:
            if not any(pre_issue in part for part in msg_parts):
                msg_parts.append(pre_issue)
        if patch_res is not None and patch_res.applied and patch_res.review_issues and patch_res.message:
            if not any(patch_res.message in part for part in msg_parts):
                msg_parts.append(patch_res.message)
        elif verdict is not None and verdict.message:
            if not any(verdict.message in part for part in msg_parts):
                msg_parts.append(verdict.message)
        if norm_extra_flags and norm_qc.review_message:
            if not any(norm_qc.review_message in part for part in msg_parts):
                msg_parts.append(norm_qc.review_message)
        merged_message = "；".join(part for part in msg_parts if part)
        merged_error = (
            f"{last_error}；{merged_message}"
            if last_error and last_error not in merged_message
            else merged_message
        )

        if flags == [PDF_QC_EMERGENCY_RATIO_NORMALIZED] and len(msg_parts) == len(numbered_spots) == 1:
            # 除了比例没有别的疑点：只写一行说明（record_info_lines），不标需复核，也不附复核页。
            flags, merged_message, merged_error, numbered_spots, numbered_issues = [], "", "", [], []

        drawn_checked(page_record, normalized_bytes in self._read_images())
        page_record.status = "emergency_normalized"
        page_record.emergency_ratio_normalized = True
        page_record.translated_image_path = str(output_path)
        page_record.output_width_px = width
        page_record.output_height_px = height
        page_record.quality_flags = flags
        page_record.quality_message = merged_message
        page_record.error = merged_error
        page_record.ocr_patch_review_items = [sp.to_dict() for sp in numbered_spots]

        repaired_set: set[tuple[str, int, str]] = self.__dict__.setdefault("_ocr_repaired_images", set())
        reviews_map: dict[tuple[str, int], dict[str, Any]] = self.__dict__.setdefault("_image_page_reviews", {})
        key = (str(page_source), int(page_record.page_number))
        repaired_set.add((key[0], key[1], str(output_path)))
        resolved_label = str(((patch_res.page_review if patch_res is not None else None) or {}).get("label") or "")
        review = build_page_review(
            source_page=int(page_record.page_number),
            label=resolved_label,
            src_image=page_record.source_image_path,
            dst_image=output_path,
            issues=numbered_issues,
            attempts=attempts,
        )
        if review is not None:
            reviews_map[key] = review
        self._record_page_recovered(page_record)
        self._log(
            "WARN",
            f"{self._page_log_prefix(page_record)}{'已自动修正页面比例并完成内容核对' if local_checks else '已自动修正页面比例'}"
            f"（共 {len(numbered_issues)} 项待复核）{self._page_elapsed_text(page_record)}",
        )
        return page_record

    def _accept_shrunk_fallback(
        self: PdfImageTranslationRunner,
        page_record: PdfPageRecord,
        fallback: tuple[bytes, PageQualityResult],
        *,
        page_count: int,
        translated_pages_dir: Path,
        preserve_model_format: bool,
        last_review_failed: bool,
    ) -> PdfPageRecord:
        """重做那一轮没拿到可用的图：交第一次那张内容偏小的图，标需人工复核。"""
        image_bytes, quality = fallback
        quality = _with_final_shrunk_message(quality, retried=True)
        return self._accept_quality_fallback(
            page_record,
            (image_bytes, quality),
            page_count=page_count,
            translated_pages_dir=translated_pages_dir,
            preserve_model_format=preserve_model_format,
            last_review_failed=last_review_failed,
        )

    def _accept_quality_fallback(
        self: PdfImageTranslationRunner,
        page_record: PdfPageRecord,
        fallback: tuple[bytes, PageQualityResult],
        *,
        page_count: int,
        translated_pages_dir: Path,
        preserve_model_format: bool,
        last_review_failed: bool,
    ) -> PdfPageRecord:
        """重做那一轮没拿到可用的图：交上一张已保留的译图，带原质检标记（绝不丢页或留白）。"""
        image_bytes, quality = fallback
        self._apply_quality_flags(page_record, quality)
        output_path = _pit._translated_page_output_path(
            translated_pages_dir,
            page_record=page_record,
            page_count=page_count,
            image_bytes=image_bytes,
            preserve_model_format=preserve_model_format,
        )
        width, height = self._write_accepted_page_image(
            image_bytes,
            output_path,
            page_record=page_record,
            quality=quality,
            preserve_model_format=preserve_model_format,
        )
        if last_review_failed:
            page_record.review_status = "failed"
            self._record_page_review_failed()
        page_record.status = "success"
        page_record.placeholder = False
        page_record.translated_image_path = str(output_path)
        page_record.output_width_px = width
        page_record.output_height_px = height
        page_record.error = ""
        self._mark_image_model_success()
        self._record_page_recovered(page_record)
        return page_record

    def _verify_redrawn_page_content(
        self: PdfImageTranslationRunner,
        image_bytes: bytes,
        check_ctx: Any,
        *,
        document_context: str = "",
        cache_key: tuple[str, int] | None = None,
    ) -> Any:
        """用本地文字识别（若已安装）检查重绘页数字、单位与自造句；零模型调用。"""
        from core.formats.pdf.pdf_image_number_guard import verify_redrawn_page

        ocr_res = self._read_redrawn_image_ocr(image_bytes)
        if ocr_res is None:
            output_texts: list[str] | None = None
        else:
            rows, orig_size = ocr_res
            remember_output(check_ctx, image_bytes, rows)
            rows = drawn_rows_with_points(rows, check_ctx)
            if cache_key is not None:
                cache_map: dict[tuple[str, int], tuple[list[dict[str, Any]], tuple[int, int]]] = (
                    self.__dict__.setdefault("_redrawn_ocr_cache", {})
                )
                with self._page_text_lock:
                    cache_map[cache_key] = (rows, orig_size)
            output_texts = build_redrawn_verify_lines(rows, orig_size)
        verdict = verify_redrawn_page(
            source_texts=check_ctx.source_texts,
            approved_targets=check_ctx.approved_targets,
            output_texts=output_texts,
            document_context=document_context,
            unlisted_prose_count=check_ctx.unlisted_prose_count,
            pre_read_issues=check_ctx.pre_read_issues,
            has_ocr_source=bool(getattr(check_ctx, "has_ocr_source", False)),
            source_boxes=list(getattr(check_ctx, "source_boxes", ()) or ()),
        )
        if output_texts:  # 一个字也没读到，也是没读成
            self._read_images().add(image_bytes)
        return verdict

    def _read_images(self: PdfImageTranslationRunner) -> ReadImages:
        return self.__dict__.setdefault("_drawn_images_read", ReadImages())

    def _evaluate_content_attempt(
        self: PdfImageTranslationRunner,
        *,
        image_bytes: bytes,
        quality: PageQualityResult,
        verdict: Any,
        check_ctx: Any,
        page_record: PdfPageRecord,
        translated_pages_dir: Path,
        document_context: str,
        cache_key: tuple[str, int] | None,
        attempt: int,
    ) -> tuple[tuple[int, int, int, int, int], bytes, PageQualityResult, Any, str] | None:
        """对单轮重绘译图做整页未翻译拦截 + 贴回 + 版面结构/数字核对并分层计分；0 问题返回 None。"""
        from core.formats.pdf.pdf_image_ocr_patch import (
            _box_valid,
            _has_unverified_ocr_numbers,
        )

        ocr_cache = getattr(self, "_redrawn_ocr_cache", None)
        cached = ocr_cache.get(cache_key) if (cache_key is not None and isinstance(ocr_cache, dict)) else None
        has_ocr_boxes = bool(cached and any(_box_valid(r.get("display_box")) for r in cached[0]))
        target_lang = str(self._settings.pdf.target_lang or "zh")
        src_img_path = _pit.Path(page_record.source_image_path) if page_record.source_image_path else None
        cached_texts = (
            [str(r.get("source_text") or "") for r in cached[0] if str(r.get("source_text") or "").strip()]
            if cached is not None
            else None
        )
        untranslated_issue = detect_untranslated_page(
            source_texts=list(getattr(check_ctx, "source_texts", ()) or ()),
            approved_targets=list(getattr(check_ctx, "approved_targets", ()) or ()),
            redrawn_texts=cached_texts,
            target_lang=target_lang,
            source_image=src_img_path if (src_img_path is not None and src_img_path.is_file()) else None,
            redrawn_image=image_bytes,
        )

        unverified_found = bool(
            not verdict.has_issues and has_ocr_boxes and cached is not None
            and _has_unverified_ocr_numbers(cached[0], cached[1], check_ctx, int(page_record.page_number))
        )
        layout_issue_found = bool(
            not verdict.has_issues and has_ocr_boxes and cached is not None
            and has_layout_completeness_issues(cached[0], cached[1], check_ctx, page_record.source_image_path or "")
        )
        residual_source_found = bool(
            not verdict.has_issues and has_ocr_boxes and cached is not None
            and has_residual_source_blocks(
                cached[0], cached[1], check_ctx, target_lang=target_lang, redrawn_image=image_bytes
            )
        )
        if (
            not verdict.has_issues
            and not unverified_found
            and not layout_issue_found
            and not residual_source_found
            and untranslated_issue is None
        ):
            return None

        hooks = self._inplace_hooks or self._page_text_hooks
        ocr_reader = getattr(hooks, "ocr_reader", None) if hooks is not None else None
        if ocr_reader is not None and has_ocr_boxes and src_img_path is not None and src_img_path.is_file():
            raw_tmp = translated_pages_dir / f".p{page_record.page_number:04d}_try{attempt}_raw.png"
            clean_tmp = translated_pages_dir / f".p{page_record.page_number:04d}_try{attempt}_clean.png"
            translated_pages_dir.mkdir(parents=True, exist_ok=True)
            patch_res, clean_bytes = None, image_bytes
            try:
                raw_tmp.write_bytes(image_bytes)
                patch_res = replace_mismatched_regions_by_ocr(
                    src_img_path, raw_tmp, clean_tmp,
                    ocr_reader=ocr_reader, check_ctx=check_ctx,
                    target_lang=target_lang,
                    document_context=document_context, page_number=int(page_record.page_number), attempts=attempt,
                )
                clean_bytes = clean_tmp.read_bytes() if clean_tmp.is_file() else image_bytes
            except Exception as exc:  # noqa: BLE001 - fall back to verdict scoring if patch fails
                _pit.logger.debug(f"[PDF] 第 {page_record.page_number} 页第 {attempt} 轮贴回核对失败：{exc!r}")
                self._read_images().discard(image_bytes)
            finally:
                for tmp in (raw_tmp, clean_tmp):
                    try:
                        if tmp.is_file():
                            tmp.unlink()
                    except OSError as exc:
                        _pit.logger.debug(f"[PDF] 清理重绘临时文件 {tmp} 失败：{exc!r}")

            if image_bytes in self._read_images():
                self._read_images().add(clean_bytes)
            if patch_res is not None and patch_res.applied:
                score = candidate_rank_score(patch_res)
                if score == (0, 0, 0, 0, 0):
                    return (score, clean_bytes, quality, patch_res, "")
                flagged = _with_content_verdict(quality, verdict) if verdict.has_issues else quality
                reasons = list(flagged.review_reasons)
                if score[0] > 0 and PDF_QC_UNTRANSLATED_PAGE not in reasons:
                    reasons.append(PDF_QC_UNTRANSLATED_PAGE)
                if PDF_QC_NUMBER_MISMATCH not in reasons and (score[1] > 0 or score[3] > 0):
                    reasons.append(PDF_QC_NUMBER_MISMATCH)
                flagged = dataclasses.replace(flagged, review_reasons=reasons, review_message=patch_res.message or flagged.review_message)
                only_pre_read = bool(patch_res.review_spots) and all(sp.kind == "pre_read_issue" for sp in patch_res.review_spots)
                fb = "" if only_pre_read else (patch_res.retry_feedback or (verdict.retry_feedback if verdict.retryable else ""))
                if not only_pre_read and not fb and unverified_found:
                    fb = "Remove or correct numbers not found in the source page."
                if not only_pre_read and not fb and layout_issue_found:
                    fb = "Restore all missing table columns and page sections from the source page."
                if not only_pre_read and not fb and residual_source_found:
                    fb = f"Translate remaining untranslated source-language text into {target_lang}."
                return (score, clean_bytes, flagged, patch_res, fb)

        if untranslated_issue is not None:
            untrans_patch = build_untranslated_patch_result(
                untranslated_issue, pre_read_issues=list(getattr(check_ctx, "pre_read_issues", ()) or ()),
                page_number=int(page_record.page_number), source_image_path=page_record.source_image_path or "", attempts=attempt, applied=False,
            )
            reasons = list(quality.review_reasons)
            if PDF_QC_UNTRANSLATED_PAGE not in reasons:
                reasons.append(PDF_QC_UNTRANSLATED_PAGE)
            return (
                candidate_rank_score(untrans_patch), image_bytes,
                dataclasses.replace(quality, review_reasons=reasons, review_message=untrans_patch.message),
                untrans_patch, untranslated_issue.feedback,
            )

        flagged_quality = _with_content_verdict(quality, verdict)
        err_cnt = max(1, len(verdict.missing_numbers) + len(verdict.extra_numbers) + len(verdict.unit_issues) + len(verdict.invented_sentences))
        miss_w = sum(3 if (len("".join(c for c in str(t) if c.isdigit())) >= 5 or "." in strict_num_key(str(t))) else 1 for t in verdict.missing_numbers)
        crit_w = max(1, miss_w + 3 * len(verdict.unit_issues) + 3 * len(verdict.invented_sentences) + len(verdict.extra_numbers))
        return ((0, len(verdict.invented_sentences), crit_w, err_cnt, 0), image_bytes, flagged_quality, None, verdict.retry_feedback if verdict.retryable else "")

    def _record_generation_patch_result(
        self: PdfImageTranslationRunner, page_record: PdfPageRecord, page_source: str,
        output_path: Path, patch_res: Any, attempts: int, *, check_ctx: Any = None,
        review_issues: Sequence[dict[str, Any]] = (),
    ) -> None:
        """登记生成阶段的贴回与 PageReview 结论，并确保 pre_read_issues 不丢失。"""
        pre_issues = list(dict.fromkeys(str(x).strip() for x in (getattr(check_ctx, "pre_read_issues", ()) or ()) if str(x).strip()))
        if review_issues:
            page_record.review_issues = with_boxes(
                review_issues,
                lambda: self._read_page_picture(page_record.source_image_path, "auto"),
                lambda: self._read_page_picture(output_path, self._settings.pdf.target_lang),
            )
        model_items = review_page_items(page_record.review_issues if review_issues else ())
        if patch_res is None and not pre_issues and not model_items:
            return
        repaired_set: set[tuple[str, int, str]] = self.__dict__.setdefault("_ocr_repaired_images", set())
        reviews_map: dict[tuple[str, int], dict[str, Any]] = self.__dict__.setdefault("_image_page_reviews", {})
        key = (str(page_source), int(page_record.page_number))
        if patch_res is not None:
            repaired_set.add((key[0], key[1], str(output_path)))
        spots: list[ReviewSpot] = list(patch_res.review_spots or ()) if patch_res is not None else []
        issues: list[dict[str, Any]] = [dict(it) for it in (patch_res.review_issues or ())] if patch_res is not None else []
        seen = {str(it.get("src_text") or "").strip() for it in issues} | {sp.source_value.strip() for sp in spots if sp.kind == "pre_read_issue"}
        missing_pre = [item for item in pre_issues if item not in seen]
        if missing_pre:
            pre_spots = [ReviewSpot(item, "请对照原文核对", item, None, "pre_read_issue", 0, "error", None, True) for item in missing_pre]
            pre_dicts = [{"id": 0, "severity": "error", "src_bbox": None, "src_uncertain": True, "dst_bbox": None, "src_text": item, "dst_text": "请对照原文核对"} for item in missing_pre]
            top_n = sum(1 for sp in spots if sp.kind == UNTRANSLATED_PAGE_SPOT_KIND)
            spots = [dataclasses.replace(sp, index=idx) for idx, sp in enumerate([*spots[:top_n], *pre_spots, *spots[top_n:]], 1)]
            issues = [{**it, "id": idx} for idx, it in enumerate([*issues[:top_n], *pre_dicts, *issues[top_n:]], 1)]
        page_record.ocr_patch_review_items = [sp.to_dict() for sp in spots] if issues else []
        # 审核留下的问题也写进译文页后面的复核页，拿到 PDF 的人才看得见。
        issues += [{**item, "id": len(issues) + offset} for offset, item in enumerate(model_items, 1)]
        if issues:
            review = build_page_review(
                source_page=int(page_record.page_number), label=str(((patch_res.page_review if patch_res is not None else None) or {}).get("label") or ""),
                src_image=page_record.source_image_path, dst_image=output_path, issues=issues, attempts=attempts,
            )
            if review is not None:
                reviews_map[key] = review
        else:
            reviews_map.pop(key, None)

    def _read_page_picture(self: PdfImageTranslationRunner, path: Path | str, lang: str) -> list[dict[str, Any]]:
        """画复核框时读一张页图；读不成就没有框。"""
        try:
            image_bytes = _pit.Path(path).read_bytes()
        except OSError as exc:
            _pit.logger.debug(f"[PDF] 画复核框时页图读不出来：{exc!r}")
            return []
        read = self._read_redrawn_image_ocr(image_bytes, lang=lang)
        return read[0] if read is not None else []

    def _read_redrawn_image_ocr(
        self: PdfImageTranslationRunner, image_bytes: bytes, *, lang: str = ""
    ) -> tuple[list[dict[str, Any]], tuple[int, int]] | None:
        """用本地 PP-OCR 读出重绘页图里的文字框（坐标已折算回原图尺寸）；未安装识别组件或读取失败时返回 None。"""
        hooks = self._inplace_hooks or self._page_text_hooks
        ocr_reader = getattr(hooks, "ocr_reader", None) if hooks is not None else None
        if ocr_reader is None:
            return None
        from io import BytesIO

        from core.formats.pdf.ppocr_component_install import PACK_FOR_LANG

        try:
            with Image.open(BytesIO(image_bytes)) as img:
                gray = img.convert("L")
            orig_w, orig_h = gray.size
            long_edge = max(orig_w, orig_h)
            if 0 < long_edge < 2000:
                scale = 2200.0 / long_edge
                gray = gray.resize(
                    (max(1, round(orig_w * scale)), max(1, round(orig_h * scale))),
                    Image.Resampling.BICUBIC,
                )
            work_w, work_h = gray.size
            target_code = str(lang or self._settings.pdf.target_lang or "zh").split("-")[0].casefold()
            available = frozenset(getattr(ocr_reader, "packs", None) or ())
            pack = PACK_FOR_LANG.get(target_code)
            packs = (pack,) if pack and pack in available else ()
            if packs:
                rows = ocr_reader(gray, None, packs=packs, own=packs[0])
            else:
                rows = ocr_reader(gray)
            rows = augment_watermark_ocr_rows(gray, list(rows or ()), ocr_reader, packs=packs, own=packs[0] if packs else "")
        except Exception as exc:  # noqa: BLE001 - local OCR check must never fail a translated page
            _pit.logger.debug(f"[PDF] 重绘页本地文字核对失败，跳过本轮内容校验：{exc!r}")
            return None
        sx = orig_w / float(max(1, work_w))
        sy = orig_h / float(max(1, work_h))
        scaled: list[dict[str, Any]] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            item = dict(row)
            box = row.get("display_box")
            if isinstance(box, (list, tuple)) and len(box) == 4:
                item["display_box"] = [
                    float(box[0]) * sx,
                    float(box[1]) * sy,
                    float(box[2]) * sx,
                    float(box[3]) * sy,
                ]
            scaled.append(item)
        return scaled, (orig_w, orig_h)

    def _read_redrawn_image_texts(self: PdfImageTranslationRunner, image_bytes: bytes) -> list[str] | None:
        """用本地 PP-OCR 读出重绘页图里的文字行；未安装识别组件或读取失败时返回 None。"""
        ocr_res = self._read_redrawn_image_ocr(image_bytes)
        if ocr_res is None:
            return None
        from core.formats.pdf.pdf_image_number_guard import merge_ocr_rows_to_lines

        return merge_ocr_rows_to_lines(ocr_res[0])

    def _apply_quality_flags(
        self: PdfImageTranslationRunner,
        page_record: PdfPageRecord,
        quality: PageQualityResult,
    ) -> None:
        """Carry the content-QC verdict of the latest attempt onto the page."""
        page_record.quality_flags = list(quality.review_reasons)
        page_record.quality_message = quality.review_message
        if quality.review_reasons:
            self._log(
                "WARN",
                f"{self._page_log_prefix(page_record)}内容质检提示，已保留本页并标记人工复核："
                f"{quality.review_message}",
            )

    def _flag_unclear_labels(
        self: PdfImageTranslationRunner, page_record: PdfPageRecord, review_result: Any
    ) -> None:
        """「标准」档放行、但有名称或标题认不出的页：不重画，标需复核并写明在哪里。"""
        details = "；".join(
            "：".join(part for part in (issue.location, issue.problem) if part)
            for issue in review_result.flagged_issues[:3]
        )
        message = label_notice(details)
        page_record.quality_flags = [*page_record.quality_flags, PDF_QC_REVIEW_LABEL_UNCLEAR]
        page_record.quality_message = "；".join(filter(None, (page_record.quality_message, message)))
        self._log("WARN", f"{self._page_log_prefix(page_record)}{message}。")

    def _begin_page_review(self: PdfImageTranslationRunner, attempt: int) -> None:
        with self._review_lock:
            self._latest_review_round = max(self._latest_review_round, attempt)
            self._review_processing_count += 1
            self._emit_review_status_locked()

    def _finish_page_review(self: PdfImageTranslationRunner) -> None:
        with self._review_lock:
            self._review_processing_count = max(0, self._review_processing_count - 1)
            self._emit_review_status_locked()

    def _log_page_not_generated(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> None:
        elapsed = self._page_elapsed_text(page_record)
        if elapsed:
            self._log("WARN", f"{self._page_log_prefix(page_record)}未能生成可用译图{elapsed}")

    def _mark_image_model_success(self: PdfImageTranslationRunner) -> None:
        self._image_output_guard.succeeded()
        if self._settings.image_model_role.availability_status == "available":
            return
        _pit._save_image_model_availability(
            self._settings,
            ok=True,
            message="图像翻译模型调用成功。",
            checked_at=_pit.datetime.now().isoformat(timespec="seconds"),
        )

    def _mark_pdf_review_model_success(self: PdfImageTranslationRunner) -> None:
        if self._settings.pdf_review_model_role.availability_status == "available":
            return
        _pit._save_pdf_review_model_availability(
            self._settings,
            ok=True,
            message="逐页审核模型调用成功。",
            checked_at=_pit.datetime.now().isoformat(timespec="seconds"),
        )

    def _note_page_request_started(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> None:
        """The page got its first model slot: start its clock (later attempts keep it)."""
        key = self._page_status_key(page_record)
        with self._page_status_lock:
            if key in self._page_started:
                return
            self._page_request_seq += 1
            index = self._page_request_seq
            self._page_started[key] = (index, _pit.time.monotonic())
        self._page_requests.on_event(_pit.BatchRequestEvent(_pit.BATCH_EVENT_SENT, index=index, items=1))

    def _page_elapsed_text(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> str:
        """「，用时 N 秒」since the page's first request; empty before any request."""
        with self._page_status_lock:
            started = self._page_started.get(self._page_status_key(page_record))
        if started is None:
            return ""
        return f"，用时 {_pit.time.monotonic() - started[1]:.1f} 秒"

    def _page_kept_after_image_model_rejected(self: PdfImageTranslationRunner, page_record: PdfPageRecord, source_type: str) -> PdfPageRecord:
        """图像模型已确认生成不了图时，还排着队的页：PDF 页保留原样，图片文件记为未能生成。"""
        page_record.placeholder = False
        page_record.translated_image_path = ""
        if source_type == _pit.SOURCE_TYPE_IMAGE:
            page_record.status = _pit.PDF_OUTPUT_STATE_FAILED
            page_record.error = _pit._with_sentence_end(self._image_model_rejected)
            self._record_page_failed(page_record)
            self._log_page_not_generated(page_record)
            return page_record
        page_record.status = _pit.PDF_PAGE_STATUS_SKIPPED_OVERSIZE
        page_record.skipped_oversize = True
        page_record.source_image_path = ""
        page_record.kept_reason = _pit._IMAGE_MODEL_REJECTED_KEPT_REASON
        page_record.error = ""
        # 前面失败过的这一页挂在「重试中」里，不撤掉的话进度上会一直显示它在重试。
        self._record_page_failed(page_record)
        self._log("WARN", f"{self._page_log_prefix(page_record)}{_pit._IMAGE_MODEL_REJECTED_KEPT_REASON}。")
        return page_record

    def _page_log_prefix(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> str:
        if page_record.file_name:
            return f"[{page_record.file_name}] 第 {page_record.page_number} 页 "
        return f"第 {page_record.page_number} 页 "

    def _page_success_log(
        self: PdfImageTranslationRunner,
        page_record: PdfPageRecord,
        attempt: int,
        max_attempts: int,
        *,
        review_checked: bool,
    ) -> str:
        suffix = ("生成成功，审核通过" if review_checked else "生成成功") + self._page_elapsed_text(page_record)
        if attempt <= 1:
            return f"{self._page_log_prefix(page_record)}{suffix}"
        return f"{self._page_log_prefix(page_record)}第 {attempt}/{max_attempts} 次{suffix}"

    def _record_api_call(self: PdfImageTranslationRunner) -> None:
        """页面工作线程记一次图像生成调用（并发自增必须上锁）。"""
        with self._counter_lock:
            self._api_call_count += 1

    def _record_page_failed(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> None:
        key = self._page_status_key(page_record)
        with self._page_status_lock:
            self._retrying_pages.discard(key)
            self._emit_page_status_locked()

    def _record_page_recovered(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> None:
        key = self._page_status_key(page_record)
        with self._page_status_lock:
            if key in self._retried_pages:
                self._recovered_pages.add(key)
            self._retrying_pages.discard(key)
            self._emit_page_status_locked()

    def _record_page_retrying(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> None:
        key = self._page_status_key(page_record)
        with self._page_status_lock:
            self._retrying_pages.add(key)
            self._retried_pages.add(key)
            self._emit_page_status_locked()

    def _record_page_review_failed(self: PdfImageTranslationRunner) -> None:
        with self._review_lock:
            self._review_failed_count += 1
            self._emit_review_status_locked()

    def _record_page_review_passed(self: PdfImageTranslationRunner) -> None:
        with self._review_lock:
            self._review_passed_count += 1
            self._emit_review_status_locked()

    def _record_rate_limit_reduction(self: PdfImageTranslationRunner, message: str) -> None:
        with self._counter_lock:
            self._rate_limit_reduction_count += 1
        self._log("WARN", message)

    def _record_review_api_call(self: PdfImageTranslationRunner) -> None:
        """页面工作线程记一次审核调用（并发自增必须上锁）。"""
        with self._counter_lock:
            self._review_api_call_count += 1

    def _note_wrong_image_model_once(self: PdfImageTranslationRunner) -> None:
        """「多半是填了文字模型」在运行日志里只说一次（每页每次重试都说太吵）。"""
        with self._counter_lock:
            if getattr(self, "_wrong_image_model_noted", False):
                return
            self._wrong_image_model_noted = True
        self._log(
            "WARN",
            f"图像翻译模型有回应，但给不出图片，多半是填了文字模型。{_pit.IMAGE_MODEL_ADVICE}",
        )

    def _reject_image_model(self: PdfImageTranslationRunner, model_config) -> None:
        """图像翻译模型连续两页生成不了图：不再往它发页面。

        整页图像翻译时没有别的路可走，整个任务停下（走「图像模型不可用」那条路，
        已生成的页和报告照常保留）。其他翻译方式里，图像模型只是扫描页和保底用的：
        剩下要整页图像翻译的页保留原样，其余照常翻译。
        """
        message = f"图像翻译模型连续两页均未能生成图片，可能不是图像生成模型。{_pit.IMAGE_MODEL_ADVICE}"
        if model_config is not None:
            _pit.save_role_availability(model_config, _pit.ROLE_IMAGE, ok=False, message=f"图像翻译模型连接测试失败：{_pit.IMAGE_MODEL_ADVICE}")
        if getattr(self._settings.pdf, "translation_route", "image") == "image":
            # 主循环收到这个报错才会停下整个任务；在那之前，别的页别再向它发请求。
            self._image_model_fatal = message
            raise _pit.ImageModelUnavailableError(message)
        with self._review_lock:
            if self._image_model_rejected:
                return
            self._image_model_rejected = message
            self._image_model_missing = message
        self._log("WARN", f"{message}其余需要图像翻译的页面将保留原样。")

    def _stopping_page_attempts(self: PdfImageTranslationRunner) -> bool:
        """这一页别再发新的生成请求：用户停止了，或者图像模型已确认生成不了图、整个
        任务正要停下（还在排队的页按「未开始」退回，续译时重新排队）。"""
        return self._stop_event.is_set() or bool(self._image_model_fatal)

    def _switch_off_review(self: PdfImageTranslationRunner, review_model_config) -> None:
        """审核模型在这次任务里确认不收图：后面的页不再送审，结论存回设置。"""
        with self._review_lock:
            if self._review_switched_off:
                return
            self._review_switched_off = _pit.REVIEW_SWITCHED_OFF_MESSAGE
        self._log("WARN", _pit.REVIEW_SWITCHED_OFF_MESSAGE)
        if review_model_config is None:
            return
        _pit.save_image_input_verdict(
            review_model_config,
            _pit.IMAGE_INPUT_NO,
            _pit.IMAGE_INPUT_NO_MESSAGE,
            settings=self._settings,
            role=_pit.ROLE_PDF_REVIEW,
            availability_message=_pit.image_input_availability_message(
                review_model_config.label, _pit.IMAGE_INPUT_NO, _pit.IMAGE_INPUT_NO_MESSAGE
            ),
        )

    def _write_accepted_page_image(
        self: PdfImageTranslationRunner,
        image_bytes: bytes,
        output_path: Path,
        *,
        page_record: PdfPageRecord,
        quality: PageQualityResult,
        preserve_model_format: bool,
    ) -> tuple[int, int]:
        """Write one accepted page, letterboxing it when the model's own size
        policy makes an exact aspect match impossible.

        Assembly scales the page image onto the PDF page rectangle, so an output
        whose shape differs from the source would be stretched.  Up to
        ``PDF_RATIO_LETTERBOX_THRESHOLD`` that stretch is invisible; beyond it
        (the fixed-size models are off by 5%~14%) the page is padded to the
        source shape instead.  This is a known, deterministic cost of that
        model — it does not consume a retry and does not mark the file for review.
        """
        drawn_checked(page_record, image_bytes in self._read_images())
        source_ratio = _pit._safe_ratio(page_record.source_width_px, page_record.source_height_px)
        output_ratio = _pit._safe_ratio(quality.width, quality.height)
        needs_letterbox = (
            not preserve_model_format
            and source_ratio > 0
            and output_ratio > 0
            and abs(source_ratio - output_ratio) / source_ratio > _pit.PDF_RATIO_LETTERBOX_THRESHOLD
        )
        if not needs_letterbox:
            _pit._write_translated_page_image(
                image_bytes,
                output_path,
                preserve_model_format=preserve_model_format,
            )
            return quality.width, quality.height

        width, height = _pit.normalize_image_to_source_ratio(
            image_bytes,
            source_width=page_record.source_width_px,
            source_height=page_record.source_height_px,
            output_path=output_path,
        )
        page_record.ratio_letterboxed = True
        self._log(
            "INFO",
            f"{self._page_log_prefix(page_record)}模型仅支持固定尺寸输出，已为此页补充白边以保持原比例。",
            visible=False,
        )
        return width, height


def _normalized_content_rect(image_bytes: bytes, *, canvas_width: int, canvas_height: int) -> tuple[float, float, float, float] | None:
    """计算 normalize_image_to_source_ratio 贴进画布后的非补白内容矩形 (x0, y0, x1, y1)。"""
    if canvas_width <= 0 or canvas_height <= 0:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as src:
            raw_w, raw_h = src.size
    except Exception as exc:  # noqa: BLE001 - fallback to full canvas if unreadable
        _pit.logger.debug(f"[PDF] 读取比例修正前原图尺寸失败：{exc!r}")
        return None
    if raw_w <= 0 or raw_h <= 0:
        return None
    if raw_w * canvas_height <= raw_h * canvas_width:
        new_w, new_h = max(1, min(canvas_width, round(raw_w * canvas_height / raw_h))), canvas_height
    else:
        new_w, new_h = canvas_width, max(1, min(canvas_height, round(raw_h * canvas_width / raw_w)))
    pad_x, pad_y = (canvas_width - new_w) // 2, (canvas_height - new_h) // 2
    return (float(pad_x), float(pad_y), float(pad_x + new_w), float(pad_y + new_h))


def _maybe_force_ratio_error_for_diag(
    image_bytes: bytes,
    *,
    page_number: int,
    warn_log: Callable[[str], None],
) -> bytes:
    """默认关闭的诊断开关（TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO）：命中页码时转为 1024×1024 比例异常图。"""
    raw = os.environ.get(DIAG_FORCE_EMERGENCY_RATIO_ENV, "").strip()
    if not raw:
        return image_bytes
    spec = raw.lower()
    default_mode = "stretch" if spec.endswith(":stretch") else "crop"
    if default_mode == "stretch":
        spec = spec[: -len(":stretch")].strip()
    matched_mode: str | None = None
    for token in (t.strip() for t in spec.split(",") if t.strip()):
        part, _, suffix = token.partition(":")
        part = part.strip()
        if part in {"*", "all"} or (part.isdigit() and int(part) == int(page_number)):
            s = suffix.strip()
            matched_mode = s if s in {"crop", "stretch"} else default_mode
            break
    if matched_mode is None:
        return image_bytes
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            rgb = im.convert("RGB")
            if matched_mode == "stretch":
                out = rgb.resize((1024, 1024), Image.Resampling.LANCZOS)
            else:
                side = min(rgb.size)
                out = rgb.crop((0, 0, side, side)).resize((1024, 1024), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            out.save(buf, format="PNG")
            forced_bytes = buf.getvalue()
    except Exception as exc:  # noqa: BLE001 - 诊断变换失败时回退原图，不掩盖正常解码错误
        _pit.logger.debug(f"[PDF] 第 {page_number} 页诊断强制比例异常变换失败：{exc!r}")
        return image_bytes
    warn_log(
        f"[诊断] 已按 {DIAG_FORCE_EMERGENCY_RATIO_ENV}={raw} 将本轮译图转为 1024×1024 比例异常图"
        f"（{matched_mode}）以验证比例修正兜底，测试完请记得关闭。"
    )
    return forced_bytes


def _is_siliconflow_ratio_reject(
    model_config: Any,
    page_record: PdfPageRecord,
    quality: PageQualityResult,
) -> bool:
    """硅基流动改图路线严重比例失控时不走比例修正兜底，直接判失败占位并建议换模型。"""
    if (
        _pit.image_generation_method(
            str(getattr(model_config, "provider", "") or ""),
            str(getattr(model_config, "base_url", "") or ""),
        )
        != "siliconflow"
    ):
        return False
    source_ratio = _pit._safe_ratio(page_record.source_width_px, page_record.source_height_px)
    output_ratio = _pit._safe_ratio(quality.width, quality.height)
    ratio_delta = (
        abs(source_ratio - output_ratio) / source_ratio
        if source_ratio > 0 and output_ratio > 0
        else 1.0
    )
    return ratio_delta > _pit.PDF_RATIO_LETTERBOX_THRESHOLD


def _with_ratio_retry_feedback(existing_feedback: str, page_record: PdfPageRecord) -> str:
    """为比例不符的重绘重试补上清晰的比例保持要求，避免重复输出正方形图或裁切丢列。"""
    w = int(page_record.source_width_px or 0)
    h = int(page_record.source_height_px or 0)
    shape_hint = f" ({w}x{h})" if w > 0 and h > 0 else ""
    ratio_fb = (
        f"Match the exact original page aspect ratio{shape_hint} and preserve all columns, rows, totals, and footers; "
        "do not crop or output a square image."
    )
    if existing_feedback and ratio_fb not in existing_feedback:
        return f"{existing_feedback} {ratio_fb}".strip()
    return existing_feedback or ratio_fb


def _spot_and_issue_from_dict(item: dict[str, Any]) -> tuple[ReviewSpot, dict[str, Any]]:
    """把已有的 ocr_patch_review_items 字典还原为 (ReviewSpot, ReviewIssue)，确保兜底时不丢失已有复核项。"""
    src_val = str(item.get("source_value") or "").strip() or "（原文待核对）"
    dst_val = str(item.get("printed_value") or "").strip() or "请对照原文核对"
    reason = str(item.get("reason") or "").strip() or dst_val
    kind = str(item.get("kind") or "number")
    sev_spot = "cosmetic" if str(item.get("severity") or "").strip().lower() == "cosmetic" else "error"
    raw_box = item.get("box_px")
    box_px = (
        (float(raw_box[0]), float(raw_box[1]), float(raw_box[2]), float(raw_box[3]))
        if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4
        else None
    )
    raw_src_box = item.get("src_box_px")
    src_box_px = (
        (float(raw_src_box[0]), float(raw_src_box[1]), float(raw_src_box[2]), float(raw_src_box[3]))
        if isinstance(raw_src_box, (list, tuple)) and len(raw_src_box) == 4
        else None
    )
    src_uncertain = bool(item.get("src_uncertain")) or src_box_px is None
    spot = ReviewSpot(
        source_value=src_val,
        printed_value=dst_val,
        reason=reason,
        box_px=box_px,
        kind=kind,
        severity=sev_spot,
        src_box_px=src_box_px,
        src_uncertain=src_uncertain,
    )
    issue = {
        "id": 0,
        "severity": "check" if sev_spot == "cosmetic" else "error",
        "src_bbox": list(src_box_px) if src_box_px is not None else None,
        "src_uncertain": src_uncertain,
        "dst_bbox": list(box_px) if box_px is not None else None,
        "src_text": src_val,
        "dst_text": dst_val,
    }
    return spot, issue


def _collect_emergency_review_entries(
    *,
    initial_review_items: list[dict[str, Any]],
    pre_read_issues: list[str],
    patch_res: Any,
    verdict: Any,
) -> tuple[list[ReviewSpot], list[dict[str, Any]]]:
    """合并比例修正兜底项、已有复核项、预读存疑项与 OCR 核对发现项，并统一从 1 开始连续编号。"""
    pairs: list[tuple[ReviewSpot, dict[str, Any]]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    def _add(spot: ReviewSpot, issue: dict[str, Any]) -> None:
        sig = (spot.kind, spot.source_value, spot.printed_value)
        if sig in seen_keys:
            return
        seen_keys.add(sig)
        pairs.append((spot, issue))

    def _add_page_note(kind: str, src_val: str, dst_val: str, reason: str) -> None:
        _add(
            ReviewSpot(
                source_value=src_val,
                printed_value=dst_val,
                reason=reason,
                box_px=None,
                kind=kind,
                severity="error",
                src_box_px=None,
                src_uncertain=True,
            ),
            {
                "id": 0,
                "severity": "error",
                "src_bbox": None,
                "src_uncertain": True,
                "dst_bbox": None,
                "src_text": src_val,
                "dst_text": dst_val,
            },
        )

    _add_page_note(
        "emergency_ratio_normalized",
        "整页比例与内容完整性",
        EMERGENCY_RATIO_REVIEW_TEXT,
        EMERGENCY_RATIO_REVIEW_TEXT,
    )
    for item in initial_review_items:
        _add(*_spot_and_issue_from_dict(item))
    for pre_issue in pre_read_issues:
        _add_page_note("pre_read_issue", pre_issue, "请对照原文核对", pre_issue)

    if patch_res is not None and patch_res.applied:
        spots = list(patch_res.review_spots or ())
        issues = list(patch_res.review_issues or ())
        if spots and len(spots) == len(issues):
            for sp, iss in zip(spots, issues, strict=True):
                _add(sp, dict(iss))
        elif spots:
            for sp in spots:
                sev_issue = "check" if sp.severity == "cosmetic" else "error"
                _add(
                    sp,
                    {
                        "id": 0,
                        "severity": sev_issue,
                        "src_bbox": list(sp.src_box_px) if sp.src_box_px is not None else None,
                        "src_uncertain": bool(sp.src_uncertain) or sp.src_box_px is None,
                        "dst_bbox": list(sp.box_px) if sp.box_px is not None else None,
                        "src_text": str(sp.source_value),
                        "dst_text": str(sp.printed_value),
                    },
                )
    elif verdict is not None:
        for tok in verdict.missing_numbers:
            _add_page_note("missing_number", str(tok), "（缺失）", "译图缺失该原文数字")
        for tok in verdict.extra_numbers:
            _add_page_note("extra_number", "（原文无此数字）", str(tok), "译图多出或改动数字")
        for u_issue in verdict.unit_issues:
            _add_page_note("unit_mismatch", str(u_issue), "（单位不一致）", "译图重量单位与原文不一致")
        for sent in verdict.invented_sentences:
            _add_page_note("invented_sentence", "（原文无此句）", str(sent)[:40], "译图多出或重复原文没有的句子")

    numbered_spots = [dataclasses.replace(sp, index=idx) for idx, (sp, _iss) in enumerate(pairs, 1)]
    numbered_issues = [{**iss, "id": idx} for idx, (_sp, iss) in enumerate(pairs, 1)]
    return numbered_spots, numbered_issues


def _network_retry_note(failure_count: int, retry_limit: int) -> str:
    """格式化网络/非内容失败的重试计数说明，与内容重绘的 k/3 计数区分。"""
    if retry_limit <= 0:
        return "（未开启网络重试）"
    if failure_count <= retry_limit:
        return f"（网络重试 {failure_count}/{retry_limit}）"
    return f"（网络重试 {retry_limit}/{retry_limit} 已用尽）"


def _with_final_shrunk_message(quality: PageQualityResult, *, retried: bool) -> PageQualityResult:
    """这张缩小的图要交出去了：把质检提示换成带「建议换模型」的那一句。"""
    neutral = _pit.content_shrunk_message(quality.content_scale)
    final = _pit.content_shrunk_message(quality.content_scale, final=True, retried=retried)
    return dataclasses.replace(quality, review_message=quality.review_message.replace(neutral, final))


def _with_content_verdict(quality: PageQualityResult, verdict: Any) -> PageQualityResult:
    """把重绘页数字/单位/自造句核对疑点并入页面质检结果（保留已有标记与说明）。"""
    reasons = list(quality.review_reasons)
    for flag in verdict.flags:
        if flag not in reasons:
            reasons.append(flag)
    parts = [part for part in (quality.review_message, verdict.message) if part]
    return dataclasses.replace(quality, review_reasons=reasons, review_message="；".join(parts))


# 放在文件末尾：先定义好上面的类，再取原模块，两边谁先被导入都不会循环导入失败。
import core.formats.pdf.pdf_image_translation as _pit  # noqa: E402
