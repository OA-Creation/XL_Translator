"""PDF「按页自动选择」里转 Word 翻译的部分：哪些页转 Word、连续的页合成一段转 Word 翻译
再转回 PDF、「同时输出 Word」。

PdfImageTranslationRunner 继承 PdfWordSegmentsMixin；这里用到的 self 上的状态
（_word_pages、_word_terms、_office_pdf_engine……）都在 runner 的 __init__ 里建好。
"""
from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path
from typing import Any

from loguru import logger

from core.output_metadata import write_translation_metadata
from core.output_guard import replace_output
from core.staged_output import staged_output
from core.formats.pdf.pdf_layers import restore_file
from core.formats.pdf.pdf_models import PDF_OUTPUT_STATE_FAILED, SOURCE_TYPE_IMAGE, PdfFileRecord, _PreparedPdfFile
from core.formats.pdf.pdf_output_publish import publish_pdf_set
from core.formats.pdf.pdf_routes import (
    KIND_BLANK,
    ROUTE_BABELDOC,
    ROUTE_IMAGE,
    ROUTE_INPLACE,
    ROUTE_WORD,
    fallback_route,
    page_route,
)
from core.formats.pdf.pdf_word_guard import (
    REASON_BROKEN_PAGE,
    REASON_IMAGE_GRID,
    REASON_PAGE_GROWTH,
    REASON_PAGE_SPLIT,
    WORD_CHECK_FAILED,
    note_lost_watermarks,
    page_spans,
    segment_grew_too_much,
)
from core.task_runner import StatusMsg, user_facing_reason


class PdfWordSegmentsMixin:
    # PdfImageTranslationRunner 提供（这里只写给类型检查看）
    _settings: Any
    _word_pages: dict[tuple[str, int], dict[str, Any]]
    _word_candidates: dict[tuple[str, int], dict[str, Any]]
    _pretranslated_pages: int
    _babeldoc_done_entry: Any
    _outputs: Any
    _output_metadata: Any
    # Why the Word delivered earlier could not be updated in the last rebuild. A number redraw is then undone.
    _word_copy_error: str = ""
    _log: Any
    _send_translation_progress: Any
    _resume_writer: Any
    _resume_replay: Any
    _connection_chain: tuple[str, ...]

    def _word_copy_paths(self, record: PdfFileRecord, prepared: _PreparedPdfFile) -> tuple[str, Path] | None:
        """「同时输出 Word」从哪份 Word 放到哪里；这份文件不出 Word 时为 None。
        整份文件（空白页除外）都在同一段里转 Word 翻好时才出：拆成几段的 Word 拼不回一份文件。"""
        if not getattr(self._settings.pdf, "also_save_word", False):
            return None
        done = [item for item in record.word_segments if item.get("status") == "done" and item.get("docx_path")]
        kind = self._document_kinds.get(str(prepared.item.path))
        if len(done) != 1 or kind is None:
            return None
        first, last = int(done[0]["first_page"]), int(done[0]["last_page"])
        if any(not first <= page.page_number <= last for page in kind.pages if page.kind != KIND_BLANK):
            return None
        return done[0]["docx_path"], Path(prepared.translated_pdf_path).with_suffix(".docx")

    def _replaceable_word_copy(self, record: PdfFileRecord, prepared: _PreparedPdfFile) -> Path | None:
        """重新装配会写的那份 Word。同名但不是本任务交付的文件不会被替换，也就不归恢复记录管。"""
        paths = self._word_copy_paths(record, prepared)
        if paths is None or (paths[1].exists() and record.translated_docx_path != str(paths[1])):
            return None
        return paths[1]

    def _save_word_copy(self, record: PdfFileRecord, prepared: _PreparedPdfFile) -> None:
        """「同时输出 Word」：把转 Word 翻好的那份放到译文 PDF 旁边。"""
        self._word_copy_error = ""
        paths = self._word_copy_paths(record, prepared)
        if paths is None:
            return
        source, target = paths
        try:
            with staged_output(target.parent, ".building") as temp_path:
                shutil.copyfile(source, temp_path)
                if record.translated_docx_path == str(target):
                    # 单页重生成可更新本任务已登记的副本。
                    replace_output(self._outputs, temp_path, target, self._output_metadata(record))
                else:
                    write_translation_metadata(temp_path, self._output_metadata(record))
                    if not publish_pdf_set({temp_path: target}, self._outputs.vouch):
                        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))
        except OSError as exc:
            reason = user_facing_reason(exc, fallback="无法写入输出文件夹。")
            if record.translated_docx_path == str(target):
                self._word_copy_error = reason
            self._log("WARN", f"[{record.name}] 另存 Word 失败：{reason}")
            return
        record.translated_docx_path = str(target)

    def _wants_word(self, item: Any, key: str) -> bool:
        """这一页要转 Word：设置成转 Word，或设置成段落重排、但段落重排没用上（没装组件、没通过检查）。"""
        route = page_route(self._settings.pdf, oversized_a3=False, oversized=item.oversized, page_kind=item.kind,
                           layout=getattr(item, "layout", False))
        if route == ROUTE_BABELDOC:
            return self._babeldoc_done_entry(key, item.page_number) is None
        return route == ROUTE_WORD

    def _planned_word_pages(self, prepared: _PreparedPdfFile) -> list[int]:
        """按页自动选择里首选转 Word 的页（可提取文字的页，且设置成转 Word；选了段落重排时是它没译成的页）。"""
        record = prepared.record
        kind = self._document_kinds.get(str(prepared.item.path))
        if kind is None or not self._planned_word_pages_possible(prepared):
            return []
        # 「继续上次翻译」已经复用了译好页图的页不再转 Word：段首会把整段转回的 PDF
        # 拼进来，复用的页再单独装一次，内容就重复了，还白花一次翻译。段在这些页处断开。
        reused = {page.page_number for page in record.pages}
        planned: list[int] = []
        blanks: list[int] = []
        for item in sorted(kind.pages, key=lambda page: page.page_number):
            if item.page_number in reused:
                blanks = []
                planned.append(-1)  # 断开
                continue
            if item.kind == KIND_BLANK and not item.oversized:
                blanks.append(item.page_number)
                continue
            if item.image_grid:
                planned.append(-1)  # 整页大图上叠着表格线：不转 Word（_run_word_segments 记原因）
            elif self._wants_word(item, str(prepared.item.path)):
                # 夹在两页转 Word 的页中间的空白页随段一起转：一份文字文件中间插一页
                # 空白，不该被拆成两段（拆开就出不了「同时输出 Word」）。
                if planned and planned[-1] > 0:
                    planned.extend(blanks)
                planned.append(item.page_number)
            else:
                planned.append(-1)
            blanks = []
        return [number for number in planned if number > 0]

    def _planned_word_pages_possible(self, prepared: _PreparedPdfFile) -> bool:
        record = prepared.record
        return (getattr(self._settings.pdf, "translation_route", "image") == "auto"
                and record.source_type != SOURCE_TYPE_IMAGE
                and record.status != PDF_OUTPUT_STATE_FAILED)

    def _image_grid_pages(self, prepared: _PreparedPdfFile) -> list[int]:
        """首选转 Word、却是「整页大图上叠着表格线」的页（core.pdf_routes 的 image_grid）。"""
        if not self._planned_word_pages_possible(prepared):
            return []
        kind = self._document_kinds.get(str(prepared.item.path))
        reused = {page.page_number for page in prepared.record.pages}
        return [item.page_number for item in (kind.pages if kind else [])
                if item.image_grid and item.page_number not in reused
                and page_route(self._settings.pdf, oversized_a3=False, oversized=item.oversized,
                               page_kind=item.kind, layout=item.layout) in (ROUTE_WORD, ROUTE_BABELDOC)]

    def _collect_word_terms(self, terms: dict[str, Any], where: str) -> None:
        """一段转 Word 翻译的「记忆库」结果：位置前面补上文件名和页码。"""
        if not terms:
            return
        terms = dict(terms)
        not_applied = []
        for item in terms.get("not_applied") or []:
            if not isinstance(item, dict):
                continue
            locations = [str(value) for value in item.get("locations") or [] if value]
            item = {**item, "locations": [f"{where} {value}" for value in locations] or [where]}
            not_applied.append(item)
        terms["not_applied"] = not_applied
        self._word_terms.append(terms)

    def _run_word_segments(self, prepared_files: list[_PreparedPdfFile], *, total_pages: int = 0) -> None:
        """按页自动选择：在页面翻译开始前，把每份文件里连续的正文页合成一段，转 Word
        翻译，再转回 PDF。转好的段在装配时按原页序拼进来；转不成的页随后按保底方式
        处理（见 _decide_page_route）。转出来的 Word 只留在过程文件夹里。

        这一步属于「翻译」阶段：转好的页按页数计入进度，正在翻的一段按 Word 流程真实
        返回的份额计（转不成的页之后还要按保底方式翻，不算）。"""
        from core.formats.pdf.pdf_word_route import OfficePdfError, _pdf_page_count, docx_to_pdf, translate_pdf_via_word

        for prepared in prepared_files:
            self._mark_unsuitable_word_pages(str(prepared.item.path), self._image_grid_pages(prepared),
                                             REASON_IMAGE_GRID)
        plans = [(prepared, self._planned_word_pages(prepared)) for prepared in prepared_files]
        plans = [(prepared, pages) for prepared, pages in plans if pages]
        if not plans:
            return
        unavailable = self._word_segments_possible()
        hooks = self._inplace_hooks
        # 段落重排已经译好的页先算上，转 Word 的进度接着往后走。
        finished_pages = self._pretranslated_pages
        next_index = 0
        for prepared, page_numbers in plans:
            record = prepared.record
            key = str(prepared.item.path)
            pending: list[list[int]] = []
            for number in page_numbers:
                if pending and pending[-1][-1] == number - 1:
                    pending[-1].append(number)
                else:
                    pending.append([number])
            while pending:
                seg = pending.pop(0)
                next_index += 1
                index = next_index
                first, last = seg[0], seg[-1]
                label = f"第 {first} 页" if first == last else f"第 {first}–{last} 页"
                entry: dict[str, Any] = {"segment": index, "first_page": first, "last_page": last,
                                         "docx_path": "", "pdf_path": "", "status": "", "message": "",
                                         "issue_count": 0, "engine": ""}
                record.word_segments.append(entry)

                def mark(status: str, message: str = "", note: str = "", *, entry=entry, seg=seg,
                         index=index) -> None:
                    entry.update(status=status, message=message)
                    for number in seg:
                        self._word_pages[(key, number)] = {"segment": index, "status": status,
                                                           "message": message, "note": note}

                if unavailable:
                    mark("failed", unavailable)
                    continue
                if not self._wait_while_paused():
                    mark("stopped", "任务已停止")
                    continue
                self._queue.put(StatusMsg(f"状态：正在重新排版「{record.name}」{label}…"))
                self._log("INFO", f"[{record.name}] {label}的文字可以提取，经 Word 重新排版。")
                work = Path(prepared.translated_pages_dir) / "word" / f"segment_{index:02d}"
                work.mkdir(parents=True, exist_ok=True)
                stem = Path(record.name).stem
                seg_pdf = work / f"{stem}_p{first}-{last}.pdf"
                base = finished_pages

                def segment_progress(done: int, total: int, *, base: int = base, size: int = len(seg)) -> None:
                    if total_pages:
                        units = base + size * min(1.0, max(0.0, done / max(1, total)))
                        self._send_translation_progress(units, total_pages)

                try:
                    _extract_pdf_pages(Path(record.source_copy_path), seg_pdf, first, last)
                    result = translate_pdf_via_word(
                        seg_pdf, work, work / f"{stem}_p{first}-{last}_translated.docx", self._settings,
                        source_lang=str(getattr(hooks, "source_lang", "") or self._settings.source_lang or "auto"),
                        should_stop=self._stop_event.is_set, log=self._log,
                        file_label=f"{record.name} {label}", key_overrides=self._key_overrides,
                        term_file_paths=[Path(record.source_path)], progress=segment_progress,
                        document_profile=self._shared_document_profile(record.source_path, seg),
                        source_pdf=Path(record.source_copy_path),
                        pages=seg,
                        resume_records=(self._resume_writer, self._resume_replay),
                        connection_chain=self._connection_chain,
                    )
                    if result.broken_pages:
                        # pdf2docx 把其中几页转坏了（大图塞满表格、拆成上千个浮动块）：这几页
                        # 改用保底方式，其余连续的页重新转；还没翻译，不花钱。
                        record.word_segments.remove(entry)
                        broken = [seg[number - 1] for number in result.broken_pages if 0 < number <= len(seg)]
                        self._mark_unsuitable_word_pages(key, broken, REASON_BROKEN_PAGE)
                        self._log("WARN", f"[{record.name}] {label}转成 Word 后，"
                                  f"第 {'、'.join(str(number) for number in broken)} 页版面出错"
                                  f"（同一张图片重复几十次、拆成大量碎块，或有的字没转出来）。{self._word_fallback_phrase()}"
                                  "其余页重新转换。")
                        pending[:0] = _runs_without(seg, set(broken))
                        continue
                    self._collect_word_terms(result.terms, f"{record.name} {label}")
                    self._record_text_batch_counts(result.retry_count, result.rate_limit_reduction_count)
                    if not result.ok:
                        if result.nothing_translated:
                            # 送去翻译的请求全部失败：整份文件一页都没翻成时，文件算失败
                            # （core/pdf_task_report.text_requests_all_failed）。
                            entry["untranslated"] = result.nothing_translated
                            self._text_failure_reason = result.nothing_translated_reason
                        mark("stopped" if result.stopped else "failed",
                             "任务已停止" if result.stopped else "重新排版失败")
                        if result.nothing_translated:
                            # 翻译模型一条译文也没给：原位替换用的是同一个模型，不再去试。
                            for number in seg:
                                self._word_pages[(key, number)]["no_text_answer"] = True
                        if not result.stopped:
                            self._log("WARN", f"[{record.name}] {label}经 Word 重新排版失败：{result.error}")
                        continue
                    entry["answered"] = True  # 拿到了译文（之后转回 PDF 失败也算）
                    translated_pdf = work / f"{stem}_p{first}-{last}_translated.pdf"
                    engine = docx_to_pdf(Path(result.output_path), translated_pdf)
                    output_pages = _pdf_page_count(translated_pdf)
                    # 摆在页面固定位置的图跟着旁边的字挪（core.pdf_word_follow）；之后放不下的页缩字时图再一起挪
                    output_pages = self._follow_word_pictures(seg_pdf, Path(result.output_path),
                                                              translated_pdf, output_pages)
                    starts: list[int] | None = None
                    if output_pages > len(seg):
                        output_pages, starts = self._fit_word_segment(record, seg, Path(result.output_path),
                                                                      translated_pdf, output_pages)
                except OfficePdfError as exc:
                    mark("failed", "译好的正文转回 PDF 失败")
                    self._log("WARN", f"[{record.name}] {label}译好的正文转回 PDF 失败：{str(exc)[:200]}")
                    continue
                except Exception as exc:  # noqa: BLE001 - one segment only costs that segment
                    logger.exception("[PDF] 正文段转 Word 翻译失败")
                    mark("failed", "重新排版出错")
                    self._log("WARN", f"[{record.name}] {label}经 Word 重新排版出错："
                              + user_facing_reason(exc, fallback="处理这几页时出错。"))
                    continue
                if starts is None and output_pages == len(seg):
                    starts = list(range(len(seg)))  # pdf2docx 每页原文另起一页：页数对上就是一页对一页
                problems = _word_page_problems(seg_pdf, translated_pdf, starts, output_pages,
                                               str(self._settings.pdf.target_lang or "zh"),
                                               pictured=getattr(result, "pictured", None)) if starts else {}
                if starts and problems:
                    # 只退没通过的页，其余连续的页各自拼入（不用重新翻译）。
                    record.word_segments.remove(entry)
                    # 待复核的条目按原文落在哪一页分开算：没用上的页的条目不算，找不到页的算在第一块拼入的上面
                    issue_pages = _issue_pages(seg_pdf, _review_issues(result.issues))
                    unplaced = sum(1 for number in issue_pages if number is None)
                    ends = [*starts[1:], output_pages]
                    for low, high, message in _split_by_problems(len(seg), problems):
                        part = seg[low:high]
                        part_label = f"第 {part[0]} 页" if len(part) == 1 else f"第 {part[0]}–{part[-1]} 页"
                        next_index += 1
                        if message:
                            self._word_segment_failed(record, key, part, next_index, part_label, message)
                            for number in range(low + 1, high + 1):
                                logger.info(f"[PDF] [{record.name}] 第 {seg[number - 1]} 页转 Word 没用上："
                                            f"{problems[number][1]}")
                                if REASON_PAGE_SPLIT not in problems[number][2]:
                                    # 没过也另存一份：原位替换也没过时，和它比谁的毛病轻（core/pdf_route_pick.py）
                                    # 找不到页的条目还没算到哪块上（整段都没过）：算在第一份另存的上面
                                    self._keep_word_candidate(key, seg[number - 1], translated_pdf,
                                                              starts[number - 1] + 1, problems[number][2],
                                                              docx_path=str(result.output_path), engine=engine,
                                                              issue_count=issue_pages.count(number) + unplaced)
                                    unplaced = 0
                            continue
                        part_pdf = work / f"{stem}_p{part[0]}-{part[-1]}_translated.pdf"
                        _extract_pdf_pages(translated_pdf, part_pdf, starts[low] + 1, ends[high - 1])
                        own = sum(1 for number in issue_pages if number is not None and low < number <= high)
                        self._word_segment_done(record, key, part, next_index, part_label, result,
                                                str(part_pdf), engine, issues=own + unplaced)
                        unplaced = 0
                        finished_pages += len(part)
                    if total_pages:
                        self._send_translation_progress(finished_pages, total_pages)
                    continue
                if segment_grew_too_much(len(seg), output_pages):
                    # 最后一道：拼进去页码就全部错开了。宁可这几页按保底方式重翻。
                    mark("failed", REASON_PAGE_GROWTH)
                    self._log("WARN", f"[{record.name}] {label}共 {len(seg)} 页，转回 PDF 后变成 "
                              f"{output_pages} 页，版面已经出错。{self._word_fallback_phrase()}")
                    continue
                entry.update(docx_path=result.output_path, pdf_path=str(translated_pdf),
                             issue_count=len(_review_issues(result.issues)), engine=engine, whole=True)
                record.word_issue_count += len(_review_issues(result.issues))
                mark("done", note=f"{label}的文字可以提取，重新排版后拼入")
                finished_pages += len(seg)
                segment_progress(1, 1)
                self._log("OK", f"[{record.name}] {label}已重新排版（经 Word），装配时按原页序拼入。")
                note_lost_watermarks(self._log, record.name, Path(record.source_copy_path), seg)

    def _word_segment_failed(self, record: PdfFileRecord, key: str, pages: list[int], index: int,
                             label: str, message: str) -> None:
        """转回后没通过检查的页（一页变几页、上下标压平、图和框线丢了……）：不拼入，随后按保底方式处理。"""
        record.word_segments.append({"segment": index, "first_page": pages[0], "last_page": pages[-1],
                                     "docx_path": "", "pdf_path": "", "status": "failed",
                                     "message": message, "issue_count": 0, "engine": "",
                                     "answered": True})
        for number in pages:
            self._word_pages[(key, number)] = {"segment": index, "status": "failed",
                                               "message": message, "note": ""}
        self._log("WARN", f"[{record.name}] {label}{message}。{self._word_fallback_phrase()}")

    def _word_segment_done(self, record: PdfFileRecord, key: str, pages: list[int], index: int, label: str,
                           result: Any, pdf_path: str, engine: str, *, issues: int) -> None:
        """一段里页数正常的一块：单独记成一段，装配时拼入这一块转回的 PDF。"""
        record.word_segments.append({"segment": index, "first_page": pages[0], "last_page": pages[-1],
                                     "docx_path": result.output_path, "pdf_path": pdf_path, "status": "done",
                                     "message": "", "issue_count": issues, "engine": engine, "answered": True})
        record.word_issue_count += issues
        note = f"{label}的文字可以提取，重新排版后拼入"
        for number in pages:
            self._word_pages[(key, number)] = {"segment": index, "status": "done", "message": "", "note": note}
        self._log("OK", f"[{record.name}] {label}已重新排版（经 Word），装配时按原页序拼入。")
        note_lost_watermarks(self._log, record.name, Path(record.source_copy_path), pages)

    def _keep_word_candidate(self, key: str, number: int, translated_pdf: Path, output_page: int,
                             reasons: list[str], *, docx_path: str, engine: str, issue_count: int = 0) -> None:
        target = translated_pdf.parent / "candidates" / f"page_{number:04d}.pdf"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _extract_pdf_pages(translated_pdf, target, output_page, output_page)
        except Exception as exc:  # noqa: BLE001 - the page simply has no Word copy to compare
            logger.opt(exception=exc).debug(f"[PDF] 转 Word 没过检查的第 {number} 页另存失败")
            return
        self._word_candidates[(key, number)] = {"pdf_path": str(target), "reasons": list(reasons),
                                                "docx_path": docx_path, "engine": engine,
                                                "issue_count": int(issue_count)}

    def _word_fallback_phrase(self) -> str:
        """转不成 Word 的页随后怎么处理，写进日志：图像翻译，还是保留原文、为什么。"""
        missing = getattr(self, "_image_model_missing", "")
        if not self._route_unusable_reason(ROUTE_INPLACE, "", 0):  # pyright: ignore[reportAttributeAccessIssue]
            return "这几页改用原位替换。"
        if fallback_route(oversized=False, image_available=not missing) == ROUTE_IMAGE:
            return "这几页改用图像翻译。"
        return f"图像翻译也用不了（{missing}），这几页保留原文。"

    def _follow_word_pictures(self, seg_pdf: Path, docx_path: Path, pdf_path: Path, output_pages: int) -> int:
        """图挪过就重新转 PDF；返回转回的页数。挪不成按原样。"""
        from core.formats.pdf.pdf_word_follow import follow_pictures
        from core.formats.pdf.pdf_word_route import _pdf_page_count, docx_to_pdf

        # 挪到一半出错时（Word 转 PDF 失败会先删掉旧 PDF）换回挪之前的两份文件
        backups = [(path, path.with_name(f"{path.stem}.before_follow{path.suffix}")) for path in (docx_path, pdf_path)]
        for path, backup in backups:
            shutil.copy2(path, backup)
        try:
            if follow_pictures(docx_path, seg_pdf, pdf_path):
                docx_to_pdf(docx_path, pdf_path)
                output_pages = _pdf_page_count(pdf_path)
        except Exception as exc:  # noqa: BLE001 - moving pictures is cosmetic; the PDF as rendered still stands
            logger.opt(exception=exc).warning("[PDF] 转 Word 段的图没能跟着字挪")
            for path, backup in backups:
                shutil.copy2(backup, path)
        finally:
            for _path, backup in backups:
                backup.unlink(missing_ok=True)
        return output_pages

    def _fit_word_segment(self, record: PdfFileRecord, seg: list[int], docx_path: Path,
                          pdf_path: Path, output_pages: int) -> tuple[int, list[int] | None]:
        """译文比原文长、一页排不下时，把放不下的那几页缩小字号，一页原文仍是一页译文。

        返回（缩完后的页数, 每页原文在 PDF 里从第几页开始；对不上位置时为 None）。"""
        from core.formats.pdf.pdf_word_fit import fit_pages
        from core.formats.pdf.pdf_word_route import docx_to_pdf

        log = self._log  # pyright: ignore[reportAttributeAccessIssue] - PdfImageTranslationRunner 提供
        # 缩到一半出错时（Word 转 PDF 失败会先删掉旧 PDF）换回缩之前的两份文件
        backups = [(path, path.with_name(f"{path.stem}.before_fit{path.suffix}")) for path in (docx_path, pdf_path)]
        for path, backup in backups:
            shutil.copy2(path, backup)
        try:
            fit = fit_pages(docx_path, pdf_path, len(seg), lambda docx, pdf: docx_to_pdf(docx, pdf))
        except Exception as exc:  # noqa: BLE001 - shrinking is best effort; the unshrunk PDF still stands
            logger.opt(exception=exc).warning("[PDF] 转 Word 段缩小字号失败")
            for path, backup in backups:
                shutil.copy2(backup, path)
            log("WARN", f"[{record.name}] 译文放不下的页没能缩小字号，按原样拼入："
                + user_facing_reason(exc, fallback="处理这几页时出错。"))
            return output_pages, None
        finally:
            for _path, backup in backups:
                backup.unlink(missing_ok=True)
        for index, scale in fit.scaled.items():
            log("INFO", f"[{record.name}] 第 {seg[index - 1]} 页的译文一页放不下，"
                f"字号缩到原来的 {round(scale * 100)}%。")
        if fit.still_over:
            pages = "、".join(str(seg[index - 1]) for index in fit.still_over)
            log("WARN", f"[{record.name}] 第 {pages} 页缩到最小字号仍放不下，译文多占了页，请复核。")
        if not fit.located:
            first, last = seg[0], seg[-1]
            label = f"第 {first} 页" if first == last else f"第 {first}–{last} 页"
            log("WARN", f"[{record.name}] {label}转回的 PDF 里对不上原文的页，没能缩小放不下的页的字号。")
        return fit.pages, fit.starts

    def _mark_unsuitable_word_pages(self, key: str, pages: list[int], reason: str) -> None:
        """首选转 Word、但不能转的页：随后按保底方式处理，页面说明里写出原因。"""
        for number in pages:
            self._word_pages[(key, number)] = {"segment": 0, "status": "failed", "message": reason, "note": ""}

    def _word_segments_possible(self) -> str:
        """可提取文字的页转 Word 要用的条件；全满足返回空串，否则返回原因。只查一次。"""
        if self._office_pdf_engine is None:
            from core.formats.pdf.pdf_word_route import office_pdf_engine, word_route_available

            if not word_route_available():
                self._office_pdf_engine = ""
                self._office_pdf_message = "未安装「PDF 处理组件」"
            else:
                engine, message = office_pdf_engine()
                self._office_pdf_engine = engine
                self._office_pdf_message = "" if engine else "电脑上没有 Microsoft Word 或 LibreOffice，译好的正文转不回 PDF"
        return "" if self._office_pdf_engine else self._office_pdf_message



def _extract_pdf_pages(source: Path, target: Path, first: int, last: int) -> None:
    """把第 first–last 页（从 1 数）另存成一份 PDF，用随安装包分发的 pypdfium2。"""
    from core.formats.pdf.pdf_image_translation import _load_pdfium

    pdfium = _load_pdfium()
    src = pdfium.PdfDocument(str(source))
    part = pdfium.PdfDocument.new()
    try:
        part.import_pages(src, pages=list(range(first - 1, last)))
        part.save(str(target))
    finally:
        part.close()
        src.close()
    restore_file(target)


def _review_issues(issues: list[dict] | None) -> list[dict]:
    """Word 质量报告里真要人复核的条目：「已自动处理」（resolved）和「提示」（info）不算。

    报价单（12-07）第 2 页总额表三个金额格没过自动检查、复查后采用，Word 报告记成「已自动处理 3、需人工复核 0」，
    以前也计进待复核，整份标了需复核。"""
    return [issue for issue in issues or [] if str(issue.get("severity") or "") not in {"resolved", "info"}]


def _issue_pages(seg_pdf: Path, issues: list[dict]) -> list[int | None]:
    """Word 质量报告里每条待复核条目的原文落在这一段的第几页（从 1 数）；认不出的为 None。

    条目只带原文摘录（core.word_quality_report._build_source_excerpt：前 18 个字……后 16 个字），去掉空白后
    在每页原文里找头一截，找不到再找后一截。报价单（12-07）第 1、2 页一起转 Word，第 1 页没过检查没用上，
    它那几条待复核仍整笔算到第 2 页，第 2 页的 Word 版明明过了检查，整份还是标了需复核。"""
    if not issues:
        return []
    from core.formats.pdf.pdf_image_translation import _load_pdfium

    texts: list[str] = []
    try:
        pdfium = _load_pdfium()
        doc = pdfium.PdfDocument(str(seg_pdf))
        try:
            for index in range(len(doc)):
                page = doc[index]
                textpage = page.get_textpage()
                try:
                    texts.append("".join(str(textpage.get_text_range() or "").split()))
                finally:
                    textpage.close()
                    page.close()
        finally:
            doc.close()
    except Exception as exc:  # noqa: BLE001 - unplaced issues stay counted, as before
        logger.opt(exception=exc).debug("[PDF] 读转 Word 段的原文找待复核条目所在页失败")
        return [None] * len(issues)
    found: list[int | None] = []
    for issue in issues:
        snippet = str(issue.get("snippet") or "")
        pieces = ["".join(piece.split()) for piece in snippet.split("……")]
        number = None
        for piece in pieces:
            if len(piece) < 2:
                continue
            hits = [index for index, text in enumerate(texts, start=1) if piece in text]
            if len(hits) == 1:
                number = hits[0]
                break
        found.append(number)
    return found


def _word_page_problems(seg_pdf: Path, translated_pdf: Path, starts: list[int], output_pages: int,
                        target_lang: str, *, pictured: dict[int, list] | None = None,
                        ) -> dict[int, tuple[str, str, list[str]]]:
    """这一段转回 PDF 后没通过检查的页（从 1 数，按段里的页序）：{页: (页面说明里的原因, 日志里的细节, 原因列表)}。

    一页原文占了不止一页（缩到最小字号仍放不下）：拼进去后面的页码全错开。其余的页逐页和原文比
    （core.pdf_babeldoc_check，转 Word 的字会整体挪位，不看按原位置比的几条）：讲义（#28）整本转 Word，
    50 多页上下标排成了正文大小、十几页的框线和例题框丢了，以前都照单拼入。

    ``pictured``：这一段里整行公式换成了原文图的地方（按段里的页序，core.pdf_word_formulas），图里的数字、
    上下标读不出来，不算丢。"""
    from core.formats.pdf.pdf_babeldoc_check import check_pages

    problems: dict[int, tuple[str, str, list[str]]] = {}
    single: dict[int, int] = {}
    for number, (start, span) in enumerate(zip(starts, page_spans(starts, output_pages)), start=1):
        if span == 1:
            single[number] = start + 1
        else:
            problems[number] = (REASON_PAGE_SPLIT, f"one page became {span} pages", [REASON_PAGE_SPLIT])
    if not single:
        return problems
    try:
        verdicts = check_pages(seg_pdf, translated_pdf, sorted(single), target_lang=target_lang,
                               output_pages=single, kept_layout=False, pictured=pictured)
    except Exception:  # noqa: BLE001 - these pages are assembled unchecked, as before the check existed
        logger.exception("[PDF] 转 Word 段的逐页检查出错")
        return problems
    for number, verdict in verdicts.items():
        if not verdict.ok:
            problems[number] = (f"{WORD_CHECK_FAILED}（{'、'.join(verdict.reasons)}）", "; ".join(verdict.details),
                                list(verdict.reasons))
    return problems


def _split_by_problems(count: int, problems: dict[int, tuple[str, str, list[str]]]) -> list[tuple[int, int, str]]:
    """把一段的 ``count`` 页按检查结论切成连续的几块：[(第一页, 末页的下一页, 没通过的原因)]，都从 0 数；
    通过的块原因为空。相邻、原因相同的没通过的页合成一块。"""
    parts: list[tuple[int, int, str]] = []
    for index in range(count):
        message = problems.get(index + 1, ("", "", []))[0]
        if parts and parts[-1][1] == index and parts[-1][2] == message:
            parts[-1] = (parts[-1][0], index + 1, message)
        else:
            parts.append((index, index + 1, message))
    return parts


def _runs_without(pages: list[int], removed: set[int]) -> list[list[int]]:
    """把一段页去掉 ``removed`` 后剩下的连续页，一段一段。"""
    runs: list[list[int]] = []
    for number in pages:
        if number in removed:
            continue
        if runs and runs[-1][-1] == number - 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return runs
