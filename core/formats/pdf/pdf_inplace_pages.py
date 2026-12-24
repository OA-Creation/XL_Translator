"""PDF 原位替换模式的逐页流程。
PdfImageTranslationRunner 通过 PdfInplacePagesMixin 用它。

本文件里用到的 core.pdf_image_translation 模块级名字都写成 `_pit.名字`，
运行时到原模块里取，和搬家前是同一个对象，测试对原模块的 patch 也照样生效。
"""

# self 标成 PdfImageTranslationRunner（真正用这些方法的类），类型检查才认得 runner 的属性；
# pyright 不许 self 标成子类，所以本文件关掉这一条。
# pyright: reportGeneralTypeIssues=false

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from core.formats.pdf.pdf_inplace_pool import PageWriters
from core.formats.pdf.pdf_page_check_notes import drawn_checked
from core.formats.pdf.pdf_review_levels import LEVEL_OFF, PDF_QC_REVIEW_LABEL_UNCLEAR, with_label_notice, with_model_items
from core.formats.pdf.pdf_vector.runner import PageWrite, prepare_page_write
from core.raw_error_digest import with_raw_digest

PDF_IMAGE_REVIEW_SETTING_HINT = "翻译参数 → PDF → 图像翻译页附复核页"

if TYPE_CHECKING:
    from core.formats.pdf.pdf_image_translation import (  # noqa: F401
        PdfImageTranslationRunner,
        Iterable,
        PageKind,
        Path,
        PdfFileRecord,
        PdfPageRecord,
        _PreparedPdfFile,
    )


class PdfInplacePagesMixin:
    def _run_inplace_pages(
        self: PdfImageTranslationRunner,
        record: PdfFileRecord,
        prepared: _PreparedPdfFile,
        *,
        total_pages: int = 0,
    ) -> None:
        """「原位替换文字（Beta）」：逐页删字写回；失败或自检不过的页保留原页。

        ``total_pages`` 不为 0 时（任务的「翻译」阶段里），每页的识别、翻译、写回按真实
        完成的份额推进进度条；单页重新生成时为 0，进度另有说法。"""
        # 只处理还没试过的页。单页重新生成、「换回上一版」也会走到这里，它们不该
        # 顺带把别的原位替换页重跑一遍（又花一分钟、又调一次模型）。
        pages = [page for page in record.pages if page.inplace_requested and not page.inplace_status]
        if not pages or self._inplace_hooks is None:
            return
        if not _pit.inplace_target_supported(self._settings.pdf.target_lang):
            for page in pages:
                page.inplace_status = "kept_original"
                page.inplace_message = f"{_pit.INPLACE_TARGET_UNSUPPORTED}，这一页保留原样"
            self._log("WARN", f"[{record.name}] {_pit.INPLACE_TARGET_UNSUPPORTED}，相关页面保留原样。")
            return
        work_root = _pit.Path(prepared.translated_pages_dir) / "inplace"
        writers = PageWriters(len(pages), self._stop_event)
        try:
            for page in sorted(pages, key=lambda item: item.page_number):
                if self._stop_event.is_set():
                    # 未交付的页不写状态，续译时按页接着做。
                    break
                self._log("INFO", f"[{record.name}] 第 {page.page_number} 页：原位替换开始。")
                self._queue.put(_pit.StatusMsg(f"状态：正在原位替换「{record.name}」第 {page.page_number} 页的文字…"))
                self._inplace_active_page = (str(prepared.item.path), page.page_number)
                self._run_one_inplace_page(record, prepared, page, work_root, total_pages=total_pages, writers=writers)
            writers.drain()
        finally:
            writers.close()
            self._inplace_active_page = None
            for page in pages:
                self._inplace_page_fraction.pop((str(prepared.item.path), page.page_number), None)

    def _run_one_inplace_page(
        self: PdfImageTranslationRunner,
        record: PdfFileRecord,
        prepared: _PreparedPdfFile,
        page: PdfPageRecord,
        work_root: Path,
        *,
        total_pages: int,
        scan_page_override: bool | None = None,
        native_only_override: bool | None = None,
        hooks_override: Any = None,
        writers: PageWriters | None = None,
    ) -> None:
        from core.formats.pdf.pdf_vector import translate_page_inplace

        hooks = hooks_override or self._inplace_hooks or self._page_text_hooks
        if hooks is None or hooks.translate is None:
            return
        key = (str(prepared.item.path), page.page_number)
        head = f"[{record.name}] 第 {page.page_number} 页："
        progress = _pit._InplacePageProgress(
            self, key, total_pages=total_pages,
            log=lambda level, message: self._log(level, f"{head}{message}"),
            batch_label=f"{record.name} 第 {page.page_number} 页",
        )
        work = work_root / f"page_{page.page_number:04d}"
        # 字都在文字层里的页不用再跑文字识别；线条密的图纸、读不到文字的页照常识别
        # （core.pdf_routes.needs_ocr）。没判断过类型的页按尺寸：大幅面页照常识别。
        kind_info = self._page_kind_info(record.source_path, page.page_number - 1)
        if native_only_override is not None:
            native_only = bool(native_only_override)
        else:
            native_only = (not _pit.needs_ocr(kind_info) if kind_info is not None
                           else not _pit.is_oversized_page(page.page_width_pt, page.page_height_pt))
        # 扫描页（没有图像模型、或图像重绘后数字核对仍不一致回退到原图覆盖时）：整页是一张图，
        # 识别出的行按底色盖住再写译文，数字与底色不干净/水印压字的行保留原图底像素列入复核；
        # 有能看图的模型时逐框再读一遍（优先复用图像重绘前缓存的看图读字结果，不重复花一次视觉调用）。
        scan_page = bool(scan_page_override) if scan_page_override is not None else (
            kind_info is not None and kind_info.kind == _pit.KIND_SCAN
        )
        pdf_settings = self._settings.pdf
        target_lang = str(pdf_settings.target_lang or "zh")
        try:
            run = prepare_page_write if writers and writers.enabled else translate_page_inplace
            result = run(
                _pit.Path(record.source_copy_path),
                page.page_number - 1,
                work,
                translate=_pit._with_stop(progress.wrap_translate(hooks.translate), self._stop_event.is_set),
                # 原位替换每一页单独写场景说明（一份图纸里常混着不同专业）；只有整份文件就是
                # 这一页时，沿用任务开始时写的那段（讲的是同一个内容）。
                profile=_pit._reuse_profile(self._shared_document_profile(record.source_path, [page.page_number]),
                                       hooks.profile),
                tesseract=hooks.tesseract,
                tesseract_languages=hooks.tesseract_languages,
                ocr_reader=getattr(hooks, "ocr_reader", None),
                source_lang=hooks.source_lang,
                log=self._log,
                native_only=native_only,
                memory=getattr(hooks, "memory", None),
                memory_file=_pit.Path(record.source_path),
                memory_location=f"{record.name} 第 {page.page_number} 页",
                report=progress.report,
                # 译文字体、放不下时缩到多小（「高级 → 原位替换」，与 CAD「译文写回」同一套规则）
                target_lang=target_lang,
                font_style=str(getattr(pdf_settings, "inplace_font", "sans") or "sans"),
                fit=pdf_settings.inplace_fit(target_lang),
                overflow_policy=str(getattr(pdf_settings, "inplace_overflow_policy", "write_translation") or "write_translation"),
                fallback_lang=self._document_source_lang(record, target_lang),
                resume_writer=getattr(self, "_resume_writer", None),
                resume_replay=getattr(self, "_resume_replay", None),
                scan_page=scan_page,
                reread=(
                    lambda rows, page_pdf, work_dir: self._reread_scan_rows(
                        head, rows, page_pdf, work_dir,
                        source_path=record.source_path, page_number=page.page_number,
                    )
                )
                if scan_page else None,
            )
        except Exception as exc:  # noqa: BLE001 - one page only costs that page
            if writers:
                writers.drain()
            self._inplace_error(record, page, head, exc)
            return

        failure_reason = getattr(hooks, "last_failure_reason", None)
        # The next model call can replace this before the writer returns.
        missing = (isinstance(result, PageWrite) and any(
            row.get("decision_reason") == "model_missing" for row in result.info["rows"]
        ))
        reason = failure_reason() if failure_reason and missing else None

        def finish(value, error):
            if error is not None:
                self._inplace_error(record, page, head, error)
                return
            if isinstance(result, PageWrite):
                progress.report("write", 1, 2)
                progress.report("write", 2, 2)
                if value.qa_warning:
                    self._log("WARN", value.qa_warning)
            self._apply_inplace_result(record, page, work, hooks, native_only, scan_page, head, value, reason)

        if writers and isinstance(result, PageWrite):
            writers.submit(result, finish)
        else:
            finish(result, None)

    def _inplace_error(self: PdfImageTranslationRunner, record, page, head, exc) -> None:
        _pit.logger.debug(f"[PDF] 原位替换失败：{exc!r}")
        if self._stop_event.is_set():
            self._log_inplace_page_stopped(head)
            return
        page.inplace_status = "kept_original"
        page.inplace_message = "原位替换出错，这一页保留原样：" + _pit.user_facing_reason(exc, fallback="处理这一页时出错。")
        self._log("WARN", f"[{record.name}] 第 {page.page_number} 页{with_raw_digest(page.inplace_message, exc)}")

    def _apply_inplace_result(self: PdfImageTranslationRunner, record, page, work, hooks, native_only,
                              scan_page, head, result, reason) -> None:
        if self._stop_event.is_set() and int(getattr(result, "untranslated", 0) or 0):
            # 停止打断了这一页的翻译（后面几批没再发，没拿到译文的字保留原文）：这一页没翻完，
            # 不采用，按还没轮到算。
            self._log_inplace_page_stopped(head)
            return
        page.inplace_written = result.written
        page.inplace_kept = result.kept
        page.inplace_review = result.review + result.not_written
        page.inplace_overflow = int(getattr(result, "overflow_written", 0) or 0)
        page.inplace_untranslated = int(getattr(result, "untranslated", 0) or 0)
        page.inplace_answered = int(getattr(result, "answered", 0) or 0)
        failure_reason = getattr(hooks, "last_failure_reason", None)
        if page.inplace_untranslated and failure_reason is not None:
            self._text_failure_reason = (reason if reason is not None else failure_reason()) or self._text_failure_reason
        page.inplace_term_review = int(getattr(result, "term_review", 0) or 0)
        page.inplace_review_items = result.review_items
        if result.ok and result.written > 0:
            page.inplace_status = "done"
            page.inplace_pdf_path = result.output_pdf
            record_meta = getattr(self, "_record_inplace_review_meta", None)
            if callable(record_meta):
                record_meta(
                    record.source_path,
                    page.page_number,
                    route="inplace",
                    manifest_path=str(work / "manifest.json"),
                    writeback_path=str(work / "writeback.json"),
                    paint_raster=scan_page,
                    source_lang=str(getattr(result, "source_lang", "") or ""),
                    inplace_pdf_path=str(result.output_pdf or ""),
                    scene_profile=str(getattr(result, "scene_profile", "") or ""),
                )
            note = "" if result.ocr_used or not hooks.ocr_wanted or native_only else "（没有安装文字识别组件，画成线条的字未识别）"
            if getattr(result, "ocr_skipped_cjk", False):
                note = _pit._inplace_cjk_ocr_note(result)
            elif getattr(result, "ocr_latin_only", False) and any(
                item.get("reason") == _pit._GARBAGE_REASON for item in result.review_items
            ):
                # 西文译好了，旁边画成线条的中文读成了乱码
                note = f"（{_pit._INPLACE_LATIN_OCR_HINT}）"
            busy = int(getattr(result, "busy_background", 0) or 0)
            form = sum(1 for item in result.review_items if item.get("kind") == "form_field")
            page.inplace_message = (
                f"已替换 {result.written} 处，数字和编号等 {result.kept} 处不需要翻译，"
                f"{page.inplace_review - busy - form} 处认不准保留原文{note}"
            )
            if busy:
                page.inplace_message += f"；{busy} 处压在图片、印章、手写或色块边上，没有盖住原文，需复核"
            if form:
                page.inplace_message += f"；{form} 处表单里填的内容没有翻译"
            if page.inplace_overflow:
                page.inplace_message += f"；{page.inplace_overflow} 处空间不足仍写入译文，需复核"
            if page.inplace_untranslated:
                page.inplace_message += f"；{page.inplace_untranslated} 处未获得译文，需复核"
            if page.inplace_term_review:
                page.inplace_message += f"；{page.inplace_term_review} 处未采用记忆库中的设定译法，需复核"
            review_draft = int(getattr(result, "review_draft", 0) or 0)
            if review_draft:
                page.inplace_message += f"；{review_draft} 处复查未通过、已写入最后一版译文，需复核"
            self._log("OK", f"[{record.name}] 第 {page.page_number} 页：{page.inplace_message}")
        else:
            page.inplace_status = "kept_original"
            page.inplace_message = result.error or _pit._inplace_nothing_written_message(
                result, ocr_missing=not (result.ocr_used or not hooks.ocr_wanted or native_only),
                cjk_ocr_skipped=bool(getattr(result, "ocr_skipped_cjk", False)),
                latin_ocr_only=bool(getattr(result, "ocr_latin_only", False)),
            )
            self._log("WARN", f"[{record.name}] 第 {page.page_number} 页：{page.inplace_message}")

    def _log_inplace_page_stopped(self: PdfImageTranslationRunner, head: str) -> None:
        self._log("WARN", f"{head}任务停止时这一页还没翻完，已按未开始处理，继续上次翻译时重新翻译。",
                  visible=False)

    def _reread_scan_rows(
        self: PdfImageTranslationRunner,
        head: str,
        rows: list[dict],
        page_pdf: Path,
        work_dir: Path,
        *,
        source_path: str = "",
        page_number: int = 0,
    ) -> None:
        """扫描页识别出的行请能看图的模型逐框再读（core/pdf_page_text_list.py），优先复用图像重绘前已缓存的
        读字结果（零额外视觉调用）；都不能看图时留本地识别的字，由原位替换按识别把握决定哪些行翻译。"""
        if source_path and page_number and self._apply_cached_reread(source_path, page_number, rows):
            self._log("INFO", f"{head}沿用预读字阶段的看图逐框读字结果（免重复调用看图模型）。")
            return
        if source_path and page_number and self._reread_already_failed(source_path, page_number):
            self._log("INFO", f"{head}预读字阶段的看图逐框读字已失败，本次原图覆盖沿用本地识别并跳过重复看图。")
            return
        label = self._read_scanned_rows(rows, page_pdf, work_dir)
        if label:
            self._log("INFO", f"{head}扫描页的字由{label}逐框读过一遍。")

    def get_record_page_reviews(
        self: PdfImageTranslationRunner,
        source_path: str,
    ) -> list[dict[str, Any]]:
        """返回指定 PDF 文件中仍有问题的图像页 PageReview 列表（按原页码升序，供输出阶段插复核页）。"""
        reviews_map = getattr(self, "_image_page_reviews", None)
        if not isinstance(reviews_map, dict):
            return []
        key_prefix = str(source_path)
        found = [
            dict(review)
            for (src, _pg), review in reviews_map.items()
            if src == key_prefix and isinstance(review, dict) and review.get("issues")
        ]
        found.sort(key=lambda item: int(item.get("source_page") or 0))
        return found

    def _record_page_reviews_for_output(
        self: PdfImageTranslationRunner,
        record: PdfFileRecord,
    ) -> list[dict[str, Any]]:
        """返回输出阶段需要附复核页 / 提示页的 PageReview 列表（按原文页码升序，仅含非空 issues）。"""
        reviews = self.get_record_page_reviews(record.source_path)
        if reviews:
            return reviews
        raw_reviews = getattr(record, "page_reviews", None)
        if not isinstance(raw_reviews, (list, tuple)):
            return []
        found = [
            dict(review)
            for review in raw_reviews
            if isinstance(review, dict) and review.get("issues")
        ]
        found.sort(key=lambda item: int(item.get("source_page") or 0))
        return found

    def _apply_image_review_pages(
        self: PdfImageTranslationRunner,
        pdf_path: Path,
        reviews: list[dict[str, Any]],
        *,
        page_output_indices: dict[int, int],
        segment_output_ranges: dict[int, tuple[int, int]],
        output_page_count: int,
    ) -> tuple[dict[str, Any] | None, int]:
        """在已装配好的译文 PDF 中插入复核页（开关开）或首页说明页（开关关）并同步修正页码映射。"""
        matched: list[tuple[int, int, dict[str, Any]]] = []
        seen_pages: set[int] = set()
        for review in reviews:
            try:
                source_page = int(review.get("source_page") or 0)
            except (TypeError, ValueError):
                continue
            if source_page <= 0 or source_page in seen_pages:
                continue
            out_idx = page_output_indices.get(source_page)
            if out_idx is None:
                _pit.logger.debug(f"[PDF] 第 {source_page} 页未找到对应输出页索引，跳过复核页/提示页挂接。")
                continue
            seen_pages.add(source_page)
            matched.append((source_page, int(out_idx), review))
        if not matched:
            return None, output_page_count
        matched.sort(key=lambda item: item[0])

        from core.formats.pdf.pdf_component import PdfComponentMissing, require_fitz
        from core.formats.pdf.pdf_review_notice import add_page_anchor, build_notice_page
        from core.formats.pdf.pdf_review_page import build_review_page

        try:
            fitz = require_fitz()
        except PdfComponentMissing as exc:
            _pit.logger.warning(f"[PDF] 未安装 PDF 处理组件，跳过图像翻译复核页/提示页写入：{exc}")
            return None, output_page_count

        include_review_pages = bool(getattr(self._settings.pdf, "image_review_pages", True))
        reviewed_tmp = pdf_path.with_name(f"{pdf_path.name}.reviewed")
        doc = fitz.open(str(pdf_path))
        try:
            valid = [(sp, idx, rev) for sp, idx, rev in matched if 0 <= idx < len(doc)]
            if not valid:
                return None, output_page_count
            if include_review_pages:
                # 先按原文页升序为所有标记页写入命名目标和书签（指向页对象 xref，后续插页不失效）。
                for source_page, out_idx, review in valid:
                    label = str(review.get("label") or "").strip()
                    add_page_anchor(doc, doc[out_idx], source_page, label)
                # 再按输出页索引倒序在对应洁净页正后方插入复核页，保证靠前页的索引始终有效。
                for _source_page, out_idx, review in sorted(valid, key=lambda item: item[1], reverse=True):
                    before_len = len(doc)
                    build_review_page(doc, out_idx + 1, review, PDF_IMAGE_REVIEW_SETTING_HINT)
                    inserted = len(doc) - before_len
                    if inserted > 0:
                        for key, idx in list(page_output_indices.items()):
                            if idx > out_idx:
                                page_output_indices[key] = idx + inserted
                        for seg, (start, count) in list(segment_output_ranges.items()):
                            if start > out_idx:
                                segment_output_ranges[seg] = (start + inserted, count)
                        output_page_count += inserted
                mode = "review_pages"
            else:
                entries: list[dict[str, Any]] = []
                for source_page, out_idx, review in valid:
                    label = str(review.get("label") or "").strip()
                    dest_name = add_page_anchor(doc, doc[out_idx], source_page, label)
                    entries.append({
                        "source_page": source_page,
                        "label": label,
                        "dest_name": dest_name,
                    })
                before_len = len(doc)
                build_notice_page(doc, entries)
                inserted = len(doc) - before_len
                if inserted > 0:
                    for key, idx in list(page_output_indices.items()):
                        page_output_indices[key] = idx + inserted
                    for seg, (start, count) in list(segment_output_ranges.items()):
                        segment_output_ranges[seg] = (start + inserted, count)
                    output_page_count += inserted
                mode = "notice_page"
            doc.save(str(reviewed_tmp), deflate=True)
        except BaseException:
            try:
                reviewed_tmp.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                _pit.logger.debug(f"[PDF] 清理复核页临时文件失败：{reviewed_tmp}：{cleanup_exc!r}")
            raise
        finally:
            doc.close()
        os.replace(reviewed_tmp, pdf_path)
        return {"mode": mode, "source_pages": [sp for sp, _idx, _rev in valid]}, output_page_count

    def _repair_image_number_mismatch_pages(
        self: PdfImageTranslationRunner,
        prepared_files: list,
    ) -> None:
        """图像重绘页贴回、数字复检与重绘择优收口，产出干净译图与每文件 PageReview 列表。

        不在译图上画任何标注框；不自动回退整页原图覆盖；0 问题页零介入、不产出 PageReview。"""
        if self._stop_event.is_set():
            return
        for prepared in prepared_files:
            record = prepared.record
            if record.status == _pit.PDF_OUTPUT_STATE_FAILED:
                continue
            self._repair_image_number_mismatch_pages_for_record(record, prepared)

    def _repair_image_number_mismatch_pages_for_record(
        self: PdfImageTranslationRunner,
        record: PdfFileRecord,
        prepared: _PreparedPdfFile,
    ) -> list[dict[str, Any]]:
        """单份文件中，对图像页执行干净贴回、数字复检与重绘择优，并把 PageReview 列表挂在文件结果上。"""
        from core.formats.pdf.pdf_image_number_guard import (
            PDF_QC_INVENTED_TEXT,
            PDF_QC_NUMBER_MISMATCH,
            PDF_QC_UNIT_MISMATCH,
        )
        from core.formats.pdf.pdf_image_ocr_patch import (
            mark_unverified_numbers_on_page,
            process_image_page_with_retries,
        )

        reviews_map: dict[tuple[str, int], dict[str, Any]] = self.__dict__.setdefault("_image_page_reviews", {})

        def _finalize() -> list[dict[str, Any]]:
            record_reviews = self.get_record_page_reviews(record.source_path)
            prepared.__dict__["page_reviews"] = record_reviews
            record.__dict__["page_reviews"] = record_reviews
            return record_reviews

        if self._stop_event.is_set():
            return _finalize()
        hooks = self._inplace_hooks or self._page_text_hooks
        ocr_reader = getattr(hooks, "ocr_reader", None) if hooks is not None else None
        if self._settings.pdf.review_level == LEVEL_OFF:
            # 审核档位「关闭」：不再读译图、不核对数字。
            return _finalize()

        repaired_set: set[tuple[str, int, str]] = self.__dict__.setdefault("_ocr_repaired_images", set())
        out_dir = _pit.Path(prepared.translated_pages_dir)

        # 1) 对未触发数字/单位异常标记但已缓存重绘 OCR 框的图像页，做零额外 OCR 的印出数字反查（保持干净图）
        ocr_cache = getattr(self, "_redrawn_ocr_cache", None)
        if isinstance(ocr_cache, dict) and ocr_cache:
            for page in sorted(record.pages, key=lambda item: item.page_number):
                if self._stop_event.is_set():
                    break
                if (
                    page.status not in {"success", "emergency_normalized"}
                    or page.placeholder
                    or page.checked
                    or page.inplace_requested
                    or not page.translated_image_path
                    or PDF_QC_NUMBER_MISMATCH in page.quality_flags
                    or PDF_QC_UNIT_MISMATCH in page.quality_flags
                ):
                    continue
                cur_img = str(page.translated_image_path or "")
                sig = (str(record.source_path), int(page.page_number), cur_img)
                if sig in repaired_set:
                    continue
                with self._page_text_lock:
                    cached = ocr_cache.get((str(record.source_path), int(page.page_number)))
                if cached is None:
                    continue
                check_ctx = self._page_text_check_context(page, record.source_path)
                if check_ctx is None:
                    continue
                patched_png = out_dir / f"page_{page.page_number:04d}_ocr_patched.png"
                try:
                    mark_res = mark_unverified_numbers_on_page(
                        cur_img,
                        patched_png,
                        ocr_rows=cached[0],
                        ocr_image_size=cached[1],
                        check_ctx=check_ctx,
                        page_number=int(page.page_number),
                        source_image_path=page.source_image_path,
                        attempts=max(1, int(page.attempts or 1)),
                    )
                except Exception as exc:  # noqa: BLE001 - mark-only check must never break a page
                    _pit.logger.debug(f"[PDF] 第 {page.page_number} 页印出数字反查失败：{exc!r}")
                    repaired_set.add(sig)
                    continue
                if mark_res.applied and mark_res.patched_image_path and mark_res.review_spots:
                    if cur_img and cur_img != mark_res.patched_image_path:
                        page.previous_image_path = cur_img
                    page.translated_image_path = mark_res.patched_image_path
                    repaired_set.add((str(record.source_path), int(page.page_number), mark_res.patched_image_path))
                    page.ocr_patch_review_items = [sp.to_dict() for sp in mark_res.review_spots]
                    if mark_res.page_review is not None:
                        mark_key = (str(record.source_path), int(page.page_number))
                        kept_review = with_model_items(reviews_map.get(mark_key), mark_res.page_review)
                        if kept_review is not None:
                            reviews_map[mark_key] = kept_review
                    if PDF_QC_NUMBER_MISMATCH not in page.quality_flags:
                        page.quality_flags.append(PDF_QC_NUMBER_MISMATCH)
                    page.quality_message = with_label_notice(page.quality_message, mark_res.message)
                    self._log(
                        "WARN",
                        f"[{record.name}] 第 {page.page_number} 页：{mark_res.message}",
                    )
                else:
                    repaired_set.add(sig)

        if ocr_reader is None:
            return _finalize()

        candidates = [
            page
            for page in sorted(record.pages, key=lambda item: item.page_number)
            if page.status in {"success", "emergency_normalized"}
            and not page.placeholder
            and not page.inplace_requested
            and bool(page.source_image_path)
            and bool(page.translated_image_path)
            and not page.checked  # 用户看过、点了「没问题」的图不再动（接着翻时沿用的页）
            and (PDF_QC_NUMBER_MISMATCH in page.quality_flags or PDF_QC_UNIT_MISMATCH in page.quality_flags)
            and (str(record.source_path), int(page.page_number), str(page.translated_image_path or "")) not in repaired_set
        ]
        if not candidates:
            return _finalize()

        doc_ctx_map = getattr(self, "_page_doc_contexts", None)
        target_lang = str(self._settings.pdf.target_lang or "zh")
        redraw_hook = getattr(self, "_page_redraw_fn", None)

        for page in candidates:
            if self._stop_event.is_set():
                break
            cur_img = str(page.translated_image_path or "")
            sig = (str(record.source_path), int(page.page_number), cur_img)
            if sig in repaired_set:
                continue
            check_ctx = self._page_text_check_context(page, record.source_path)
            doc_ctx = ""
            if isinstance(doc_ctx_map, dict):
                with self._page_text_lock:
                    doc_ctx = str(doc_ctx_map.get((str(record.source_path), int(page.page_number))) or "")
            patched_png = out_dir / f"page_{page.page_number:04d}_ocr_patched.png"
            page_redraw_cb = None
            if callable(redraw_hook):
                def _redraw_for_page(idx: int, fb: str, _pg: PdfPageRecord = page) -> Any:
                    return redraw_hook(_pg, idx, fb)

                page_redraw_cb = _redraw_for_page
            try:
                clean_res = process_image_page_with_retries(
                    page.source_image_path,
                    cur_img,
                    patched_png,
                    source_page=int(page.page_number),
                    ocr_reader=ocr_reader,
                    check_ctx=check_ctx,
                    redraw_fn=page_redraw_cb,
                    target_lang=target_lang,
                    document_context=doc_ctx,
                    initial_attempts=max(1, int(page.attempts or 1)),
                )
                patch_res = clean_res.patch_result
            except Exception as exc:  # noqa: BLE001 - local patch failure keeps flagged redrawn page
                _pit.logger.debug(f"[PDF] 第 {page.page_number} 页双图 OCR 定位替换失败：{exc!r}")
                repaired_set.add(sig)
                continue

            if patch_res is None or not patch_res.applied or not clean_res.clean_image_path:
                repaired_set.add(sig)
                continue

            if cur_img and cur_img != clean_res.clean_image_path:
                page.previous_image_path = cur_img
            page.translated_image_path = clean_res.clean_image_path
            drawn_checked(page, patch_res.drawing_read)   # 前面没读成的，这次读出来核对过了
            page.attempts = max(int(page.attempts or 0), int(clean_res.attempts or 1))
            repaired_set.add((str(record.source_path), int(page.page_number), clean_res.clean_image_path))

            key = (str(record.source_path), int(page.page_number))
            if clean_res.page_review is None:
                # 0 条问题：清除数字/单位/自造句需复核标记，正常交付干净译图，不产出 PageReview；
                # 但比例修正兜底页必须保留兜底复核项与复核页，不得清除。
                cleared_flags = {PDF_QC_NUMBER_MISMATCH, PDF_QC_UNIT_MISMATCH, PDF_QC_INVENTED_TEXT}
                page.quality_flags = [f for f in page.quality_flags if f not in cleared_flags]
                if set(page.quality_flags) <= {PDF_QC_REVIEW_LABEL_UNCLEAR}:
                    page.quality_message = with_label_notice(page.quality_message, "")
                if not page.emergency_ratio_normalized:
                    page.ocr_patch_review_items = []
                    page.route_review = False
                    model_review = with_model_items(reviews_map.pop(key, None), None)
                    if model_review is not None:
                        reviews_map[key] = {**model_review, "dst_image": page.translated_image_path}
                self._log(
                    "OK",
                    f"[{record.name}] 第 {page.page_number} 页：{patch_res.message}，已清除需复核标记。",
                )
            else:
                # 仍有问题：译图保持干净无标注，记录 PageReview 供输出阶段使用
                reviews_map[key] = with_model_items(reviews_map.get(key), clean_res.page_review) or clean_res.page_review
                page.ocr_patch_review_items = [sp.to_dict() for sp in patch_res.review_spots]
                if PDF_QC_NUMBER_MISMATCH not in page.quality_flags and PDF_QC_UNIT_MISMATCH not in page.quality_flags:
                    page.quality_flags.append(PDF_QC_NUMBER_MISMATCH)
                page.quality_message = with_label_notice(page.quality_message, patch_res.message)
                self._log(
                    "WARN",
                    f"[{record.name}] 第 {page.page_number} 页：{patch_res.message}",
                )
        return _finalize()

    def _fallback_image_number_mismatch_pages(
        self: PdfImageTranslationRunner,
        prepared_files: list,
    ) -> None:
        """整页图像重绘在重试一次后仍有数字/单位不一致的 PDF 页，回退到原图覆盖（保留数字与水印原始像素）。"""
        if self._stop_event.is_set():
            return
        for prepared in prepared_files:
            record = prepared.record
            if record.source_type != _pit.SOURCE_TYPE_PDF or record.status == _pit.PDF_OUTPUT_STATE_FAILED:
                continue
            self._fallback_image_number_mismatch_pages_for_record(record, prepared)

    def _fallback_image_number_mismatch_pages_for_record(
        self: PdfImageTranslationRunner,
        record: PdfFileRecord,
        prepared: _PreparedPdfFile,
    ) -> None:
        """单份 PDF 中，重绘并重试后仍检出数字/单位不一致的图像页改走原图覆盖/原位替换。

        成功时：装配采用原位覆盖单页 PDF（原始数字与水印像素零改动），同时保留「需复核」与「请核对数字」提示。
        不可用或覆盖写回失败时：优雅回滚并保留带「需复核 + 请核对数字」标记的重绘页，绝不丢页或留白。
        """
        from core.formats.pdf.pdf_image_number_guard import PDF_QC_NUMBER_MISMATCH, PDF_QC_UNIT_MISMATCH

        if self._stop_event.is_set() or record.source_type != _pit.SOURCE_TYPE_PDF:
            return
        hooks = self._inplace_hooks or self._page_text_hooks
        if hooks is None or hooks.translate is None:
            return
        if not self._pdf_component_ready() or not _pit.inplace_target_supported(self._settings.pdf.target_lang):
            return
        candidates = [
            page
            for page in sorted(record.pages, key=lambda item: item.page_number)
            if page.status in {"success", "emergency_normalized"}
            and not page.placeholder
            and not page.inplace_requested
            and (PDF_QC_NUMBER_MISMATCH in page.quality_flags or PDF_QC_UNIT_MISMATCH in page.quality_flags)
        ]
        if not candidates:
            return
        source_copy = _pit.Path(record.source_copy_path or record.source_path)
        if not source_copy.is_file():
            return
        work_root = _pit.Path(prepared.translated_pages_dir) / "inplace_number_fallback"
        fallback_set: set[tuple[str, int]] = self.__dict__.setdefault("_image_overlay_fallback_pages", set())

        for page in candidates:
            if self._stop_event.is_set():
                break
            is_scan, native_only = self._classify_page_for_overlay_fallback(record, page, source_copy)
            if is_scan and getattr(hooks, "ocr_reader", None) is None and not getattr(hooks, "tesseract", None):
                continue

            orig_flags = list(page.quality_flags)
            orig_message = str(page.quality_message or "")
            orig_image = str(page.translated_image_path or "")
            self._log(
                "WARN",
                f"[{record.name}] 第 {page.page_number} 页重绘后数字核对仍不一致，改用原图覆盖以保留原始数字与水印像素。",
            )
            page.inplace_requested = True
            page.inplace_status = ""
            page.inplace_pdf_path = ""
            self._run_one_inplace_page(
                record,
                prepared,
                page,
                work_root,
                total_pages=0,
                scan_page_override=is_scan,
                native_only_override=native_only,
                hooks_override=hooks,
            )
            if page.inplace_status == "done" and page.inplace_pdf_path and _pit.Path(page.inplace_pdf_path).is_file():
                fallback_set.add((str(record.source_path), int(page.page_number)))
                preview_png = _pit.Path(prepared.translated_pages_dir) / f"page_{page.page_number:04d}_overlay.png"
                rendered = self._render_inplace_preview_png(_pit.Path(page.inplace_pdf_path), preview_png)
                if rendered is not None:
                    if orig_image and orig_image != str(preview_png):
                        page.previous_image_path = orig_image
                    page.translated_image_path = str(preview_png)
                    page.output_width_px, page.output_height_px = rendered
                page.quality_flags = orig_flags
                prefix = "图像重绘后数字核对仍不一致，已改用原图覆盖保留原始数字像素"
                if orig_message:
                    page.quality_message = f"{prefix}（原重绘检查：{orig_message}）"
                else:
                    page.quality_message = f"{prefix}，请核对数字"
                if "请核对数字" not in page.quality_message:
                    page.quality_message = f"{page.quality_message}，请核对数字"
                page.route_note = prefix
                page.route_review = True
                self._log(
                    "OK",
                    f"[{record.name}] 第 {page.page_number} 页已改用原图覆盖交付（保留原始数字像素），仍标记需复核（请核对数字）。",
                )
            else:
                # 原图覆盖失败或未写出译文时回滚到带复核标记的重绘页，绝不丢页或退回全未译原页
                reason = page.inplace_message or page.inplace_status or "未写出译文"
                page.inplace_requested = False
                page.inplace_status = ""
                page.inplace_pdf_path = ""
                page.inplace_written = 0
                page.inplace_kept = 0
                page.inplace_review = 0
                page.inplace_overflow = 0
                page.inplace_untranslated = 0
                page.inplace_answered = 0
                page.inplace_term_review = 0
                page.inplace_review_items = []
                page.inplace_message = ""
                page.quality_flags = orig_flags
                page.quality_message = orig_message
                self._log(
                    "WARN",
                    f"[{record.name}] 第 {page.page_number} 页原图覆盖回退未生效（{reason}），继续保留已标记需复核的重绘译图。",
                )

    def _classify_page_for_overlay_fallback(
        self: PdfImageTranslationRunner,
        record: PdfFileRecord,
        page: PdfPageRecord,
        source_copy: Path,
    ) -> tuple[bool, bool]:
        """判断回退页应走扫描原图覆盖（scan_page=True）还是矢量原位替换（native_only=True）。"""
        kind_info = self._page_kind_info(record.source_path, page.page_number - 1)
        if kind_info is not None:
            return kind_info.kind == _pit.KIND_SCAN, not _pit.needs_ocr(kind_info)
        check_ctx = self._page_text_check_context(page, record.source_path)
        if check_ctx is not None:
            is_scan = bool(getattr(check_ctx, "has_ocr_source", False))
            return is_scan, not is_scan
        try:
            from core.formats.pdf.pdf_component import require_fitz
            from core.formats.pdf.pdf_routes import classify_page

            fitz = require_fitz()
            with fitz.open(source_copy) as doc:
                pg = doc[page.page_number - 1]
                pk = classify_page(
                    pg,
                    page.page_number,
                    oversized=_pit.is_oversized_page(pg.rect.width, pg.rect.height),
                )
            return pk.kind == _pit.KIND_SCAN, not _pit.needs_ocr(pk)
        except Exception as exc:  # noqa: BLE001 - default to scan overlay when uncertain
            _pit.logger.debug(f"[PDF] 第 {page.page_number} 页判断回退方式失败，按扫描原图覆盖处理：{exc!r}")
            return True, False

    @staticmethod
    def _render_inplace_preview_png(pdf_path: Path, dest_png: Path) -> tuple[int, int] | None:
        """把原图覆盖单页 PDF 渲染成预览 PNG，供报告与界面预览展示实际交付页。"""
        try:
            from PIL import Image

            from core.formats.pdf.pdf_component import require_fitz

            fitz = require_fitz()
            dest_png.parent.mkdir(parents=True, exist_ok=True)
            with fitz.open(pdf_path) as doc:
                pg = doc[0]
                scale = 200.0 / 72.0
                pix = pg.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                Image.frombytes("RGB", (pix.width, pix.height), pix.samples).save(dest_png, format="PNG")
                return int(pix.width), int(pix.height)
        except Exception as exc:  # noqa: BLE001 - preview failure must not break PDF assembly
            _pit.logger.debug(f"[PDF] 渲染原图覆盖预览图失败：{exc!r}")
            return None

    def _requeue_failed_word_inplace_pages(self: PdfImageTranslationRunner, prepared_files: list) -> bool:
        """转不成 Word、改走原位替换也没成功的页：保底方式是整页图像翻译时，撤掉页记录，
        回到页面循环重新判断路线（_decide_page_route 这次跳过原位替换）。返回有没有撤掉的页。

        保底用不了（没有图像模型、大幅面页）时不动：这一页照旧保留原样，
        原位替换的原因已写在页面说明里。"""
        if self._stop_event.is_set() or not self._word_inplace_pages:
            return False
        image_available = not self._image_model_missing
        requeued = False
        for prepared in prepared_files:
            record = prepared.record
            key_path = str(prepared.item.path)
            for page in list(record.pages):
                key = (key_path, page.page_number)
                if (key not in self._word_inplace_pages or not page.inplace_requested
                        or page.inplace_status != "kept_original"):
                    continue
                self._word_inplace_pages[key] = page.inplace_message or "原位替换没有成功"
                oversized = _pit.is_oversized_page(page.page_width_pt, page.page_height_pt)
                if _pit.fallback_route(oversized=oversized,
                                       image_available=image_available) != _pit.ROUTE_IMAGE:
                    continue
                record.pages.remove(page)
                self._forget_page_progress(page)
                requeued = True
        if requeued:
            self._emit_page_status()
        return requeued

    def _page_kind_info(self: PdfImageTranslationRunner, source_path: str, page_index: int) -> PageKind | None:
        kind = self._document_kinds.get(source_path)
        if kind is None or page_index >= len(kind.pages):
            return None
        return kind.pages[page_index]

    def _document_source_lang(self: PdfImageTranslationRunner, record: PdfFileRecord, target_lang: str) -> str:
        """整份文件的原文语言：页面自己读不到文字（全是线条）时按它决定识别哪种文字。

        读文字层的前 30 页，只读一次。整份都读不到文字时按法文（以前的做法），
        译成法文时按英文。"""
        key = str(record.source_path)
        if key not in self._document_langs:
            from core.formats.pdf.pdf_vector.runner import guess_language

            fallback = "en" if target_lang.lower().startswith("fr") else "fr"
            try:
                lines = _pit._pdf_text_lines(_pit.Path(record.source_copy_path or record.source_path))
            except Exception as exc:  # noqa: BLE001 - only a hint for pages without text
                _pit.logger.debug(f"[PDF] 读取文字层判断原文语言失败：{exc!r}")
                lines = []
            self._document_langs[key] = guess_language(lines, fallback=fallback)
        return self._document_langs[key]

    def _shared_document_profile(self: PdfImageTranslationRunner, source_path: str, pages: Iterable[int]) -> str | None:
        """原位替换页、转 Word 段能不能直接用任务开始时为整份 PDF 写的文档说明。

        只有这一部分就是整份文件（除空白页外每一页都在 ``pages`` 里：整份转 Word 的一段，
        或只有一页的图纸）时才沿用；其余转 Word 每段、原位替换每页各写一段，准确度优先
        （maple 2026-10-21）。
        "" 表示这次不用说明（「自动识别场景」关着）；None 表示由那一页、那一段自己写。
        """
        if self._profile_requester is None:
            return ""
        context = self._document_contexts.get(str(source_path), "")
        kind = self._document_kinds.get(str(source_path))
        if not context or kind is None or not kind.pages:
            return None
        covered = set(pages)
        if any(page.page_number not in covered for page in kind.pages if page.kind != _pit.KIND_BLANK):
            return None
        return context


# 放在文件末尾：先定义好上面的类，再取原模块，两边谁先被导入都不会循环导入失败。
import core.formats.pdf.pdf_image_translation as _pit  # noqa: E402
