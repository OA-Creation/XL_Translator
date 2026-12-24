"""PDF「按页自动选择」里段落重排（BabelDOC）的部分：哪些页交给它、译完逐页检查、不过的页改走转 Word。

装了「段落重排组件」时，可提取文字的页在转 Word 之前先把这些页一次交给 BabelDOC（子进程，见
core/babeldoc_component.py），它在原 PDF 上按段落排入译文。每一页再拿原文页比一遍
（core/pdf_babeldoc_check.py：数字、缩字、残留标记、列表、重叠、漏翻……），通过的页另存成单页
PDF，装订时导入；没通过的页，以及模型不支持、整份出错时的全部页（没装组件时不交给它），照旧转 Word
（转不成再原位替换、保底，见 _decide_page_route）。

翻译走用户设置的文本翻译模型：BabelDOC 拼好的提示词原样作为用户消息，系统消息是内置规则 +
补充要求 + 目标语言说明；数字、日期、代码原样照抄的要求另外写进 BabelDOC 的提示词；记忆库里
「始终采用」的词条作为 BabelDOC 的术语表。

PdfImageTranslationRunner 继承 PdfBabelDocPagesMixin；这里用到的 self 上的状态（_babeldoc_pages、
_babeldoc_reason、_pretranslated_pages）都在 runner 的 __init__ 里建好。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf import pdf_reflow_core
from core.formats.pdf.pdf_models import PDF_OUTPUT_STATE_FAILED, SOURCE_TYPE_IMAGE, _PreparedPdfFile
from core.formats.pdf.pdf_route_pick import joined_list, problem_cost
from core.formats.pdf.pdf_routes import KIND_TEXT, ROUTE_BABELDOC, inplace_target_supported, page_route
from core.task_runner import StatusMsg, user_facing_reason
from core.user_rules.active import ACTIVE_RULES

#: 没通过检查的页写在页面说明里的开头
BABELDOC_CHECK_FAILED = "段落重排没通过检查"
BABELDOC_DONE_NOTE = "这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留"
#: 接统一核心时，一份文件段落重排的进度里核心翻译占的份额（取段很快，余下是排版）。
_CORE_SHARE = 0.6
_TITLE_RULES = "这些是 PDF 的书签标题。只译成简短的标题，不加标点和说明；编号、页码、代号和数字照抄，仍用阿拉伯数字。"
# 原文语言认不出时告诉 BabelDOC 的（只影响它提示词里的「从……译成」）
_FALLBACK_SOURCE = "en"


class PdfBabelDocPagesMixin:
    # PdfImageTranslationRunner 提供（这里只写给类型检查看）
    _settings: Any
    _babeldoc_pages: dict[tuple[str, int], dict[str, Any]]
    _babeldoc_reason: str | None
    _pretranslated_pages: int
    _document_kinds: dict[str, Any]
    _inplace_hooks: Any
    _page_text_hooks: Any
    _document_contexts: dict[str, str]
    _stop_event: Any
    _queue: Any
    _log: Any
    _send_translation_progress: Any
    _wait_while_paused: Any
    _record_api_call: Any
    _shared_document_profile: Any
    #: 段落重排接统一核心时这次任务的记忆库会话（_reflow_term_memory）；收尾时并进「记忆库」一节。
    _reflow_memory: Any = None
    #: (源文件路径, 页码) → 这一页接统一核心翻出的需复核段数。
    _reflow_review: dict[tuple[str, int], int]

    # ── 哪些页 ───────────────────────────────────────────────────────────

    def _babeldoc_route_chosen(self) -> bool:
        """按页自动选择、且装了「段落重排组件」：文字页先交给它。没装时文字页直接转 Word，
        页面说明里不写「段落重排没用上」——不是用户选的，装不装由用户在扩展页决定。"""
        from core.formats.pdf.babeldoc_component import component_paths

        return (getattr(self._settings.pdf, "translation_route", "image") == "auto"
                and component_paths() is not None)

    def _planned_babeldoc_pages(self, prepared: _PreparedPdfFile) -> list[int]:
        """首选段落重排的页：可提取文字、放得进 Word 的页（大页面按图纸处理），不含「整页大图上
        叠着表格线」的页（字在图片里）和「继续上次翻译」已经复用的页。"""
        record = prepared.record
        if (not self._babeldoc_route_chosen() or record.source_type == SOURCE_TYPE_IMAGE
                or record.status == PDF_OUTPUT_STATE_FAILED):
            return []
        retry = self.__dict__.get("_reflow_retry")
        if retry is not None:
            # 版式页原位替换没过检查，再拿段落重排排这几页（core/pdf_layout_first.py）
            return list(retry.get(str(prepared.item.path), []))
        kind = self._document_kinds.get(str(prepared.item.path))
        if kind is None:
            return []
        reused = {page.page_number for page in record.pages}
        return [item.page_number for item in sorted(kind.pages, key=lambda page: page.page_number)
                if item.kind == KIND_TEXT and not item.image_grid and item.page_number not in reused
                and page_route(self._settings.pdf, oversized_a3=False, oversized=item.oversized,
                               page_kind=item.kind, layout=item.layout) == ROUTE_BABELDOC]

    def _babeldoc_unavailable(self) -> str:
        """段落重排用不了的原因（这台电脑、这次任务的设置）；能用返回空串。只查一次。"""
        if self._babeldoc_reason is None:
            self._babeldoc_reason = self._find_babeldoc_reason()
        return self._babeldoc_reason

    def _find_babeldoc_reason(self) -> str:
        hooks = self._inplace_hooks
        if hooks is None or getattr(hooks, "chat", None) is None:
            return "所选的文本翻译模型不支持段落重排"
        supported = getattr(hooks, "chat_supported", None)
        try:
            if supported is not None and not supported():
                return "所选的文本翻译模型不支持段落重排"
        except Exception as exc:  # noqa: BLE001 - no engine: Word reports the real error for these pages
            logger.debug(f"[PDF] 段落重排：文本翻译引擎建不起来：{exc!r}")
            return "文本翻译模型不可用"
        if not inplace_target_supported(self._settings.pdf.target_lang):
            # 与原位替换同一条：要连写排版的文字（阿拉伯文、泰文……）BabelDOC 也排不好。
            return "段落重排暂不支持该目标语言（文字需连写排版）"
        return ""

    # ── 翻译 ─────────────────────────────────────────────────────────────

    def _babeldoc_translate_fn(self):
        """BabelDOC 每次要译文时调它：(kind, text) -> 译文。"""
        from core.formats.pdf.babeldoc_component import reflow_rules
        from core.formats.pdf.pdf_vector.classify import target_language_name
        from core.translation_core import resume_ledger

        hooks = self._inplace_hooks
        chat = hooks.chat
        system = str(getattr(hooks, "chat_system_prompt", "") or "")
        retries = max(0, int(getattr(hooks, "chat_retries", 2) or 0))
        language = target_language_name(self._settings.pdf.target_lang)
        rules = reflow_rules()
        stop = self._stop_event
        writer = getattr(self, "_resume_writer", None)
        replay = getattr(self, "_resume_replay", None)
        fp = (
            resume_ledger.fingerprint(
                target_lang=str(self._settings.pdf.target_lang or ""),
                source_lang=str(getattr(self._settings, "source_lang", "") or "auto"),
                prompt=f"{system}\n{rules}",
                rules=ACTIVE_RULES.get(),
            )
            if (writer is not None or replay is not None)
            else ""
        )

        def translate(kind: str, text: str) -> str:
            if replay is not None and fp and text:
                final = replay.final(fp, text)
                if final is not None and str(final[0] or "").strip():
                    return str(final[0])
                cached = replay.take(fp, text)
                if cached is not None and str(cached[0] or "").strip():
                    return str(cached[0])
            if kind == "plain":
                # BabelDOC 整批的回答解析不了时，改成一段一段问。
                user = (f"Translate the following text into {language}. Keep every placeholder such as "
                        "{v1}, <style id='1'> and </style> unchanged and in place. "
                        f"{rules} Output only the translation, without any explanation.\n\n{text}")
            else:
                user = text
            for attempt in range(retries + 1):
                if stop.is_set():
                    raise RuntimeError("任务已停止")
                try:
                    reply = chat(system, user)
                except Exception as exc:
                    if attempt >= retries:
                        raise
                    logger.debug(f"[PDF] 段落重排的一次请求失败，稍后重试：{exc!r}")
                    time.sleep(min(8.0, 2.0 * (attempt + 1)))
                    continue
                if str(reply or "").strip():
                    out = str(reply)
                    if writer is not None and fp and text and out != text:
                        writer.answer(fp, text, out)
                    return out
                if attempt >= retries:
                    raise RuntimeError("模型返回了空内容")
            raise RuntimeError("模型没有返回译文")

        return translate

    def _babeldoc_source_lang(self, source: Path, pages: list[int]) -> str:
        """原文语言：设置里选了就用它，否则从前几页的文字认。"""
        chosen = str(getattr(self._settings, "source_lang", "") or "").strip()
        if chosen and chosen != "auto":
            return chosen
        try:
            from core.formats.pdf.pdf_component import require_fitz
            from core.formats.pdf.pdf_vector.runner import guess_language

            fitz = require_fitz()
            with fitz.open(str(source)) as doc:
                texts = [doc[number - 1].get_text() for number in pages[:5] if 0 < number <= doc.page_count]
            return guess_language(texts, fallback=_FALLBACK_SOURCE)
        except Exception as exc:  # noqa: BLE001 - only the wording of BabelDOC's prompt depends on it
            logger.debug(f"[PDF] 段落重排认原文语言失败，按英文：{exc!r}")
            return _FALLBACK_SOURCE

    def _reflow_fallback_text(self) -> str:
        """段落重排没用上的页接下来怎么办（写进日志）。"""
        if self.__dict__.get("_reflow_retry") is not None:
            return "和原位替换比，用问题少的那份"
        return "改经 Word 重新排版"

    def _run_babeldoc_pages(self, prepared_files: list[_PreparedPdfFile], *, total_pages: int = 0) -> None:
        """按页自动选择、装了段落重排组件时：在转 Word 之前，每份文件的文字页一次交给 BabelDOC，逐页检查。

        结果记在 ``_babeldoc_pages``：(源文件路径, 页码) → {status: done|failed|stopped, message,
        pdf_path}。转 Word 只转没 done 的页（PdfWordSegmentsMixin._planned_word_pages）。"""
        from core.formats.pdf.babeldoc_component import reflow_rules, translate_pdf
        from core.formats.pdf.pdf_babeldoc_check import check_pages
        from core.formats.pdf.pdf_reflow_core import RuledFallback
        from core.formats.pdf.pdf_word_segments import _extract_pdf_pages

        plans = [(prepared, self._planned_babeldoc_pages(prepared)) for prepared in prepared_files]
        plans = [(prepared, pages) for prepared, pages in plans if pages]
        if not plans:
            return
        reason = self._babeldoc_unavailable()
        if reason:
            for prepared, pages in plans:
                self._mark_babeldoc_pages(str(prepared.item.path), pages, "failed", reason)
            count = sum(len(pages) for _prepared, pages in plans)
            self._log("WARN", f"{reason}：{count} 页可提取文字的页{self._reflow_fallback_text()}。")
            return
        hooks = self._inplace_hooks
        translate = self._babeldoc_translate_fn()
        workers = max(1, int(getattr(hooks, "chat_concurrency", 1) or 1))
        target = str(self._settings.pdf.target_lang or "zh")
        finished = 0
        for prepared, pages in plans:
            record = prepared.record
            key = str(prepared.item.path)
            if not self._wait_while_paused():
                self._mark_babeldoc_pages(key, pages, "stopped", "任务已停止")
                continue
            label = f"{len(pages)} 页"
            self._queue.put(StatusMsg(f"状态：正在重新排版「{record.name}」的 {label}…"))
            self._log("INFO", f"[{record.name}] {label}可提取文字，用段落重排组件在原 PDF 上重新排版。")
            source = Path(record.source_copy_path)
            work = Path(prepared.translated_pages_dir) / (
                "babeldoc" if self.__dict__.get("_reflow_retry") is None else "babeldoc-layout")
            base = finished

            core_share = _CORE_SHARE if self._reflow_core_wanted() else 0.0

            def progress(percent: float, *, base: int = base, size: int = len(pages), start: float = core_share) -> None:
                if total_pages:
                    # 检查通过前不算完成：译完的份额只记九成，余下的等检查过了再算。接统一核心时前一截是核心翻译。
                    done = start + (0.9 - start) * min(1.0, max(0.0, percent / 100.0))
                    self._send_translation_progress(base + size * done, total_pages)

            core = self._reflow_core_wanted()
            file_translate = translate
            glossary: list = []
            if core:
                # 段落交给统一核心（core/pdf_reflow_core.py）：先取段、核心翻，再拿定稿排版。
                try:
                    lookup = self._reflow_core_answers(prepared, pages, source, work, translate, base, total_pages)
                except Exception as exc:  # noqa: BLE001 - one file only costs its pages a fallback
                    logger.exception("[PDF] 段落重排接统一核心出错")
                    self._mark_babeldoc_pages(key, pages, "failed", "段落重排出错")
                    self._log("WARN", f"[{record.name}] 段落重排出错，这些页{self._reflow_fallback_text()}："
                              + user_facing_reason(exc, fallback="处理这份文件时出错。"))
                    continue
                if lookup is None:
                    continue
                file_translate = lookup
            else:
                terms_fn = getattr(hooks, "fixed_terms", None)
                try:
                    glossary = terms_fn(record.source_path) if terms_fn is not None else []
                except Exception as exc:  # noqa: BLE001 - translate without the glossary rather than not at all
                    logger.opt(exception=exc).warning("[PDF] 读取记忆库「始终采用」的词条失败")
                    glossary = []
            # 没有文本翻译服务（_reflow_core_wanted 为假）时 BabelDOC 自己整批问模型，不传 plain_only。
            plain: dict[str, Any] = {"plain_only": True} if core else {}
            lang_in = self._babeldoc_source_lang(source, pages)
            font_family = self._reflow_font_family(source, pages)
            try:
                result = translate_pdf(
                    source, work, pages=pages, lang_in=lang_in,
                    lang_out=target, translate=file_translate, workers=workers, custom_prompt=reflow_rules(),
                    glossary=glossary, progress=progress, should_stop=self._stop_event.is_set,
                    font_family=font_family, **plain,
                )
            except Exception as exc:  # noqa: BLE001 - one file only costs its pages a fallback
                logger.exception("[PDF] 段落重排出错")
                self._mark_babeldoc_pages(key, pages, "failed", "段落重排出错")
                self._log("WARN", f"[{record.name}] 段落重排组件出错，这些页{self._reflow_fallback_text()}："
                          + user_facing_reason(exc, fallback="处理这份文件时出错。"))
                continue
            if core:
                missed = getattr(file_translate, "missed", 0)
                if missed:
                    self._log("INFO", f"[{record.name}] 排版时有 {missed} 段和取段时对不上，这几段直接请模型翻译。")
            elif result.requests:
                logger.info(f"[PDF] [{record.name}] 段落重排共请求模型 {result.requests} 次，"
                            f"失败 {result.failed_requests} 次（BabelDOC {result.version}）")
            ruled = getattr(file_translate, "fallback", None)
            if isinstance(ruled, RuledFallback):
                ruled.list_reviews(record.name, key, source, pages)
            if not result.ok:
                status = "stopped" if result.stopped else "failed"
                self._mark_babeldoc_pages(key, pages, status, result.error or "段落重排没有完成")
                if not result.stopped:
                    self._log("WARN", f"[{record.name}] {result.error or '段落重排没有完成'}，这些页{self._reflow_fallback_text()}。")
                continue
            try:
                verdicts = check_pages(source, Path(result.output_pdf), pages, target_lang=target)
            except Exception:  # noqa: BLE001 - an unchecked page is never used (logger.exception keeps the traceback)
                logger.exception("[PDF] 段落重排的逐页检查出错")
                self._mark_babeldoc_pages(key, pages, "failed", f"{BABELDOC_CHECK_FAILED}（检查出错）")
                self._log("WARN", f"[{record.name}] 段落重排组件的结果没能检查，这些页{self._reflow_fallback_text()}。")
                continue
            base_batch_id = "main" if self.__dict__.get("_reflow_retry") is None else "layout"
            if core:
                self._record_babeldoc_batch(
                    key,
                    base_batch_id,
                    batch_pages=list(pages),
                    lang_in=lang_in,
                    lang_out=target,
                    font_family=font_family,
                    babeldoc_version=str(result.version or getattr(file_translate, "_babeldoc_version", "") or ""),
                    lookup=file_translate,
                    verdicts=verdicts,
                )
            passed = self._keep_checked_pages(record.name, key, pages, verdicts, Path(result.output_pdf),
                                              work / "pages", _extract_pdf_pages)
            retried = [number for number in pages if not verdicts[number].ok]
            # 接统一核心时译文是定稿，再排一次排出来一样：没过的页直接往下退。只有排版时有段直接问了模型
            # （和取段时对不上）才再排一次，那几段的译文会变。
            missed = bool(getattr(file_translate, "missed", 0))
            if retried and (not core or missed) and self._wait_while_paused():
                # 模型每次译得不一样，排出来的段落长短、换行也跟着变：没过检查的页只拿这几页再排一次、
                # 再查一次，过了就用，还不过才往下退（多花的只是这几页的模型请求）。
                again = self._babeldoc_second_try(record.name, source, work / "retry", retried, file_translate,
                                                  workers, target, glossary, plain=plain)
                if isinstance(ruled, RuledFallback):
                    ruled.list_reviews(record.name, key, source, retried)
                if again is not None:
                    output, second = again
                    retry_passed = self._keep_checked_pages(record.name, key, retried, second, output,
                                                            work / "pages", _extract_pdf_pages, first=verdicts)
                    passed += retry_passed
                    if core:
                        retry_batch_id = f"{base_batch_id}_retry"
                        retry_pages_for_batch = [
                            number for number in retried
                            if number in retry_passed
                            or (not second[number].ok and problem_cost(second[number].reasons) <= problem_cost(verdicts[number].reasons))
                        ]
                        self._record_babeldoc_batch(
                            key,
                            retry_batch_id,
                            batch_pages=list(retried),
                            lang_in=self._babeldoc_source_lang(source, retried),
                            lang_out=target,
                            font_family=self._reflow_font_family(source, retried),
                            babeldoc_version=str(result.version or getattr(file_translate, "_babeldoc_version", "") or ""),
                            lookup=file_translate,
                            verdicts=second,
                            bind_pages=retry_pages_for_batch,
                        )
            finished += len(passed)
            if total_pages:
                self._send_translation_progress(finished, total_pages)
            if passed:
                self._log("OK", f"[{record.name}] {len(passed)} 页已在原 PDF 上重新排版，装配时按原页序放入。")
            failed: dict[str, list[int]] = {}
            for number in pages:
                entry = self._babeldoc_pages.get((key, number)) or {}
                if entry.get("status") == "failed":
                    failed.setdefault(str(entry.get("message") or ""), []).append(number)
            for message, numbers in failed.items():
                self._log("WARN", f"[{record.name}] 第 {_page_list(numbers)} 页{message}，{self._reflow_fallback_text()}。")
        if self.__dict__.get("_reflow_retry") is None:
            self._pretranslated_pages = finished

    # ── 接统一核心（core/pdf_reflow_core.py） ─────────────

    def _reflow_core_wanted(self) -> bool:
        return getattr(self._inplace_hooks, "text_service", None) is not None

    def _reflow_term_memory(self) -> Any:
        """这次任务段落重排用的记忆库会话（一次任务一份；「自动识别场景」时带统一用词，与 PPT、文本相同）。"""
        if self._reflow_memory is None:
            from core.document_terms import make_term_picker
            from engines.base_engine import engine_supports_chat

            service = self._inplace_hooks.text_service
            option: dict[str, Any] = {}
            settings = getattr(service, "settings", None)
            if getattr(service, "smart_mode", False) and settings is not None:
                engine = service.engine()
                if engine_supports_chat(engine):
                    option["term_picker"] = make_term_picker(settings, engine, target_lang=service.target_lang,
                                                             log=self._log)
            self._reflow_memory = service.term_memory(log=self._log, **option)
        return self._reflow_memory

    def _reflow_core_answers(self, prepared: _PreparedPdfFile, pages: list[int], source: Path, work: Path,
                             fallback, base: int, total_pages: int):
        """取段 → 统一核心翻 → 返回第二遍排版时查译文的回调（core.pdf_reflow_core.AnswerLookup）。

        取不到段、整份翻译失败时把这些页记成 failed（改走转 Word）并返回 None；停止时记成 stopped。"""
        from core.formats.pdf.babeldoc_component import translate_pdf
        from core.formats.pdf.pdf_reflow_core import (
            AnswerLookup,
            CollectedParagraph,
            ParagraphCollector,
            RuledFallback,
            load_collected_paragraphs,
            locate_pages,
        )
        from core.translation_core.pipeline import Failure, translate_late_unit

        record = prepared.record
        key = str(prepared.item.path)
        target = str(self._settings.pdf.target_lang or "zh")
        collector = ParagraphCollector()
        collected = translate_pdf(
            source, work / "collect", pages=pages, lang_in=self._babeldoc_source_lang(source, pages),
            lang_out=target, translate=collector, workers=1, collect_only=True,
            should_stop=self._stop_event.is_set,
        )
        if not collected.ok:
            status = "stopped" if collected.stopped else "failed"
            self._mark_babeldoc_pages(key, pages, status, collected.error or "段落重排没有取到段落")
            if not collected.stopped:
                self._log("WARN", f"[{record.name}] {collected.error or '段落重排没有取到段落'}，这些页{self._reflow_fallback_text()}。")
            return None
        exact_items = load_collected_paragraphs(getattr(collected, "collected_path", ""))
        paragraphs = list(dict.fromkeys(collector.paragraphs))
        if not paragraphs and exact_items:
            paragraphs = list(dict.fromkeys(item.text for item in exact_items))
        self._log("INFO", f"[{record.name}] 段落重排取出 {len(paragraphs)} 段，按统一翻译流程翻译。")
        service = self._inplace_hooks.text_service
        size = len(pages)

        def core_progress(fraction: float) -> None:
            if total_pages:
                self._send_translation_progress(base + size * _CORE_SHARE * fraction, total_pages)

        def add_calls(count: int) -> None:
            for _ in range(max(0, int(count))):
                self._record_api_call()

        from core.formats.pdf.babeldoc_component import reflow_rules

        located_pages = locate_pages(source, pages, paragraphs)
        try:
            outcome = pdf_reflow_core.translate_paragraphs(
                paragraphs, name=record.name, source_path=Path(record.source_path), work_dir=work / "core",
                service=service, term_memory=self._reflow_term_memory(), target_lang=target,
                source_lang=str(getattr(self._settings, "source_lang", "") or "auto"), extra_rules=reflow_rules(),
                stop_event=self._stop_event, log=self._log, progress=core_progress,
                wait_if_paused=self._wait_while_paused, add_api_calls=add_calls,
                page_numbers=located_pages,
                document_profile=self._shared_document_profile(record.source_path, pages),
                resume_writer=getattr(self, "_resume_writer", None),
                resume_replay=getattr(self, "_resume_replay", None),
            )
        except Failure as exc:
            self._mark_babeldoc_pages(key, pages, "failed", "段落重排的译文没有拿到")
            self._log("WARN", f"[{record.name}] 段落重排的段落没能翻译（{exc.fallback}），这些页{self._reflow_fallback_text()}。")
            return None
        if outcome.stopped:
            self._mark_babeldoc_pages(key, pages, "stopped", "任务已停止")
            return None
        for page, where, text, reason in outcome.review:
            self._log("WARN", f"[{record.name}] {where}需复核：「{text[:60]}」{reason}")
            if page:
                self._reflow_review[(key, page)] = self._reflow_review.get((key, page), 0) + 1
        if not exact_items:
            # 兜底（旧版子进程或假测试未写出 collected_paragraphs.json）：按 locate_pages 组装近似实例表。
            per_page_idx: dict[int, int] = {}
            page_by_text = dict(zip(paragraphs, located_pages, strict=False))
            synthetic: list[CollectedParagraph] = []
            for seq, raw_text in enumerate(collector.paragraphs):
                pnum = int(page_by_text.get(raw_text, 0) or 0)
                if pnum <= 0:
                    continue
                pidx = per_page_idx.get(pnum, 0)
                per_page_idx[pnum] = pidx + 1
                synthetic.append(CollectedParagraph(seq=seq, page=pnum, pages=[pnum], para_index=pidx, text=raw_text))
            exact_items = synthetic
        rules = ACTIVE_RULES.get()
        # 有「我的规则」时查不到定稿的段也要遮盖、带附加要求、译后核对；没有时照旧直接问模型，请求一字不变。
        ruled = RuledFallback(self, translate_late_unit, service=service, rules=rules, extra_rules=reflow_rules()) if rules else None
        lookup = AnswerLookup(outcome.answers, ruled or fallback)
        # 在 lookup 上附带只读批次元数据，供 _run_babeldoc_pages 登记到 _babeldoc_batches（不改变返回类型）。
        lookup._collected_items = exact_items  # type: ignore[attr-defined]
        lookup._outcome_answers = dict(outcome.answers)  # type: ignore[attr-defined]
        lookup._review_by_source = {k: list(v) for k, v in outcome.review_by_source.items()}  # type: ignore[attr-defined]
        lookup._untranslated_sources = set(outcome.untranslated_sources)  # type: ignore[attr-defined]
        lookup._babeldoc_version = str(getattr(collected, "version", "") or "")  # type: ignore[attr-defined]
        if ruled is not None:
            ruled.listed = lookup._review_by_source  # type: ignore[attr-defined]
        return lookup

    def _translate_titles(self, prepared: _PreparedPdfFile, titles: list[str]) -> Any:
        """书签标题（pdf_bookmark_titles）整份一批走统一核心；停止了、没有文本翻译服务时是 None。"""
        record = prepared.record
        hooks = self._inplace_hooks or self._page_text_hooks
        service = getattr(hooks, "text_service", None)
        if service is None:
            return None
        self._log("INFO", f"[{record.name}] 正在翻译 {len(titles)} 个书签标题。")

        def add_calls(count: int) -> None:
            for _ in range(max(0, int(count))):
                self._record_api_call()

        outcome = pdf_reflow_core.translate_paragraphs(
            titles, name=record.name, source_path=Path(record.source_path),
            work_dir=Path(prepared.translated_pages_dir) / "bookmarks", service=service,
            term_memory=getattr(hooks, "memory", None), target_lang=str(self._settings.pdf.target_lang or "zh"),
            source_lang=str(getattr(self._settings, "source_lang", "") or "auto"), extra_rules=_TITLE_RULES,
            stop_event=self._stop_event, log=lambda level, message: self._log(level, f"书签标题：{message}"),
            progress=lambda _share: None, wait_if_paused=self._wait_while_paused, add_api_calls=add_calls,
            document_profile=self._document_contexts.get(str(record.source_path), ""),
            resume_writer=getattr(self, "_resume_writer", None), resume_replay=getattr(self, "_resume_replay", None),
        )
        return None if outcome.stopped else outcome

    def _record_babeldoc_batch(
        self,
        key: str,
        batch_id: str,
        *,
        batch_pages: list[int],
        lang_in: str,
        lang_out: str,
        font_family: str,
        babeldoc_version: str,
        lookup: Any,
        verdicts: dict[int, Any],
        bind_pages: list[int] | None = None,
    ) -> None:
        """在内存记录本次 BabelDOC 批次的段落实例、译文定稿与初检原因，供任务收尾写台账。"""
        all_items = list(getattr(lookup, "_collected_items", None) or ())
        allowed_pages = set(batch_pages)
        scoped_items = [
            item for item in all_items
            if int(getattr(item, "page", 0) or 0) in allowed_pages
        ]
        batches_by_file: dict[str, dict[str, dict[str, Any]]] = self.__dict__.setdefault("_babeldoc_batches", {})
        file_batches = batches_by_file.setdefault(key, {})
        file_batches[batch_id] = {
            "batch_id": batch_id,
            "batch_pages": sorted({int(p) for p in batch_pages}),
            "lang_in": str(lang_in or ""),
            "lang_out": str(lang_out or ""),
            "font_family": str(font_family or ""),
            "babeldoc_version": str(babeldoc_version or ""),
            "url_gaps_enabled": True,
            "collected_items": scoped_items,
            "answers": dict(getattr(lookup, "_outcome_answers", None) or {}),
            "review_by_source": {
                k: list(v) for k, v in (getattr(lookup, "_review_by_source", None) or {}).items()
            },
            "untranslated_sources": set(getattr(lookup, "_untranslated_sources", None) or ()),
            "fallback_answers": dict(getattr(lookup, "resolved", None) or {}),
        }
        page_batches: dict[tuple[str, int], str] = self.__dict__.setdefault("_babeldoc_page_batch", {})
        verdict_reasons: dict[tuple[str, int], list[str]] = self.__dict__.setdefault("_babeldoc_verdict_reasons", {})
        targets = bind_pages if bind_pages is not None else batch_pages
        for number in targets:
            page_batches[(key, int(number))] = batch_id
            verdict = verdicts.get(number)
            if verdict is not None:
                verdict_reasons[(key, int(number))] = list(getattr(verdict, "reasons", None) or ())

    def _keep_checked_pages(self, name: str, key: str, pages: list[int], verdicts: dict, output_pdf: Path,
                            pages_dir: Path, extract, *, first: dict | None = None) -> list[int]:
        """过了检查的页另存成单页 PDF、记成 done，返回这些页；没过的记成 failed（原因写进页面说明）。

        ``first``：第二次排时给出第一次的检查结果，日志里两次的原因都写。"""
        passed: list[int] = []
        for number in pages:
            verdict = verdicts[number]
            earlier = first[number] if first else None
            if not verdict.ok:
                message = f"{BABELDOC_CHECK_FAILED}（{'、'.join(verdict.reasons)}）"
                kept = (self._babeldoc_pages.get((key, number)) or {}).get("candidate")
                self._mark_babeldoc_pages(key, [number], "failed", message)
                # 没过也另存一份：转 Word、原位替换都没过时，和它们比谁的毛病轻（core/pdf_route_pick.py）。
                # 再排一次也没过时留两次里毛病轻的那份。
                if kept and problem_cost(kept["reasons"]) < problem_cost(verdict.reasons):
                    candidate = kept
                else:
                    candidate = self._babeldoc_candidate(output_pdf, number, verdict, extract) or kept
                if candidate:
                    self._babeldoc_pages[(key, number)]["candidate"] = candidate
                if earlier is None:
                    logger.info(f"[PDF] [{name}] 第 {number} 页段落重排没通过检查：{'; '.join(verdict.details)}")
                else:
                    logger.info(f"[PDF] [{name}] 第 {number} 页段落重排两次都没通过检查：第一次 "
                                f"{'; '.join(earlier.details)}；第二次 {'; '.join(verdict.details)}")
                continue
            page_pdf = pages_dir / f"page_{number:04d}.pdf"
            try:
                page_pdf.parent.mkdir(parents=True, exist_ok=True)
                extract(output_pdf, page_pdf, number, number)
            except Exception as exc:  # noqa: BLE001 - that page falls back
                logger.opt(exception=exc).warning(f"[PDF] 段落重排第 {number} 页另存失败")
                self._mark_babeldoc_pages(key, [number], "failed", "段落重排的结果没能保存")
                continue
            review = self._reflow_review.get((key, number), 0)
            note = f"{BABELDOC_DONE_NOTE}；{review} 段需复核（见运行日志）" if review else BABELDOC_DONE_NOTE
            self._babeldoc_pages[(key, number)] = {"status": "done", "message": "",
                                                   "note": note, "pdf_path": str(page_pdf)}
            if earlier is not None:
                self._log("INFO", f"[{name}] 第 {number} 页段落重排第一次没通过检查（{'、'.join(earlier.reasons)}），"
                          "再排一次通过了。")
            passed.append(number)
        return passed

    @staticmethod
    def _babeldoc_candidate(output_pdf: Path, number: int, verdict: Any, extract) -> dict[str, Any] | None:
        """没通过检查的这一页另存成单页 PDF（放在这一次的译文旁边）：{pdf_path, reasons, joined_list}；存不成
        返回 None，这一页就不参与比较。joined_list：列表条目真挤到了同一行（打平时靠后，core/pdf_route_pick.py）。"""
        target = output_pdf.parent / "candidates" / f"page_{number:04d}.pdf"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            extract(output_pdf, target, number, number)
        except Exception as exc:  # noqa: BLE001 - the page simply has no reflow copy to compare
            logger.opt(exception=exc).debug(f"[PDF] 段落重排没过检查的第 {number} 页另存失败")
            return None
        return {"pdf_path": str(target), "reasons": list(verdict.reasons), "joined_list": joined_list(verdict.details)}

    def _babeldoc_second_try(self, name: str, source: Path, work: Path, pages: list[int], translate, workers: int,
                             target: str, glossary: list, *, plain: dict[str, Any] | None = None
                             ) -> tuple[Path, dict] | None:
        """没过检查的页只拿这几页再排一次、再查一次：返回（译文 PDF, 逐页检查结果）；排不成返回 None。"""
        from core.formats.pdf.babeldoc_component import reflow_rules, translate_pdf
        from core.formats.pdf.pdf_babeldoc_check import check_pages

        self._log("INFO", f"[{name}] 第 {_page_list(pages)} 页段落重排没通过检查，只拿这几页再排一次。")
        try:
            result = translate_pdf(
                source, work, pages=pages, lang_in=self._babeldoc_source_lang(source, pages), lang_out=target,
                translate=translate, workers=workers, custom_prompt=reflow_rules(), glossary=glossary,
                should_stop=self._stop_event.is_set, font_family=self._reflow_font_family(source, pages),
                **(plain or {}),
            )
            if result.requests:
                logger.info(f"[PDF] [{name}] 段落重排第二次请求模型 {result.requests} 次，"
                            f"失败 {result.failed_requests} 次")
            if not result.ok:
                logger.info(f"[PDF] [{name}] 段落重排第二次没排成：{result.error}")
                return None
            return Path(result.output_pdf), check_pages(source, Path(result.output_pdf), pages, target_lang=target)
        except Exception:  # noqa: BLE001 - the first attempt's verdict stands (logger.exception keeps the traceback)
            logger.exception("[PDF] 段落重排第二次出错")
            return None

    @staticmethod
    def _reflow_font_family(source: Path, pages: list[int]) -> str:
        """译文用黑体还是宋体：照原文这几页大多数字的字体（maple 2026-12-07，core/pdf_font_family.py）。"""
        from core.formats.pdf.pdf_font_family import dominant_family

        try:
            family = dominant_family(source, pages)
        except Exception as exc:  # noqa: BLE001 - the component then picks by the font flags as before
            logger.debug(f"[PDF] 段落重排：认不出原文字体：{exc!r}")
            return ""
        if family:
            logger.info(f"[PDF] 段落重排译文用{'黑体' if family == 'sans-serif' else '宋体'}一类字体（照原文）")
        return family

    def _mark_babeldoc_pages(self, key: str, pages: list[int], status: str, message: str) -> None:
        for number in pages:
            self._babeldoc_pages[(key, number)] = {"status": status, "message": message, "note": "", "pdf_path": ""}

    def _babeldoc_done_entry(self, key: str, page_number: int) -> dict[str, Any] | None:
        """这一页段落重排译好、通过了检查、单页 PDF 还在：返回记录，否则 None。"""
        entry = self._babeldoc_pages.get((key, page_number))
        if entry and entry.get("status") == "done" and Path(str(entry.get("pdf_path") or "")).is_file():
            return entry
        return None

    def _babeldoc_miss_reason(self, key: str, page_number: int) -> str:
        """首选段落重排、却没用上的原因（写进页面说明）；这一页没交给它（字在图片里的页）时为空。"""
        return str((self._babeldoc_pages.get((key, page_number)) or {}).get("message") or "")


def _page_list(numbers: list[int]) -> str:
    return "、".join(str(number) for number in numbers)


def fixed_glossary(target_lang: str, lang_pairs: list[str], file_path: str) -> list[tuple[str, str]]:
    """记忆库里对这份文件「始终采用」的词条 (原文, 译文)，交给 BabelDOC 当术语表。

    与 Excel / Word 句中采用设定译法同一条线（core.tm_terms）：同一原文的词条全是「始终采用」、
    译法只有一种才算；生效范围不含这份文件的不算。BabelDOC 只把段落里真出现的词条放进提示词。"""
    from collections import defaultdict

    from core.tm_terms import USAGE_ALWAYS, TermIndex, whole_key

    index = TermIndex.load(target_lang, lang_pairs=lang_pairs, file_paths=[file_path])
    groups: dict[str, list[Any]] = defaultdict(list)
    for entry in index.entries:
        groups[whole_key(entry.source)].append(entry)
    pairs: list[tuple[str, str]] = []
    for rows in groups.values():
        targets = {row.target.strip() for row in rows}
        if all(row.usage == USAGE_ALWAYS for row in rows) and len(targets) == 1:
            pairs.append((rows[0].source.strip(), targets.pop()))
    return pairs
