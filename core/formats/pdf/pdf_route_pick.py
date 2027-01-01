"""PDF「按页自动选择」：几种方式都没通过检查的页，挑毛病最轻的那一份。

文字页先用段落重排，没过检查转 Word，再没过用原位替换（见 PdfImageTranslationRunner._decide_page_route）。
原位替换是文字页的最后一道，以前译完就用、不再检查。讲义（#28）整本在 Mac 上跑（装全插件、真模型、
真 Word）：18 页段落重排、转 Word 都没过，改用原位替换后有的比前两份还差。第 28、30、32 页段落重排只是
证明表右栏缩小、转 Word 只是上下标压平，原位替换两样都有（右栏约 6 磅、上下标压平）；第 14 页
「½|V|」的分数被拆成两行。

所以原位替换译完也用同一套检查（core/pdf_babeldoc_check.check_pages）查一遍；没过时，和这一页段落
重排、转 Word 没过的那两份比，用毛病最轻的。毛病按轻重算分：漏翻、数字不对、混进别的文字这类译文本身
错了的最重；图和框线丢了、字缩得太小、公式横线错开这类看不清、意思会变的其次；上下标压平、清单并到
一行、框只剩标题条（字都在）最轻。分数一样按原来的先后（段落重排、转 Word、原位替换）。

另两份在各自检查没过时就另存成单页 PDF（PdfBabelDocPagesMixin._keep_checked_pages、
PdfWordSegmentsMixin._run_word_segments），这里只挑、改页面记录，装配照常按记录拼。

Mac 上整本复查（#375）后又定了几处：
- 算法、伪代码一行一行的挤成一段（第 90 页 Algorithm 3 十二行并成四行）单算一条，按「看不清」算 2 分。
  以前和清单并行一样算 1 分，和原位替换的上下标压平（1 分）打平，按先后用了段落重排，原位替换其实
  一行一行都在。
- 公式横线错开仍比框线没了重：第 47 页段落重排、原位替换都把 Ā（A 的补集）排成了 A，「A 的补集记为
  Ā」成了「记为 A」，经 Word 的只是四个框没了边线、Ā 还在；第 54 页 √x 同样。意思错了比版面难看要紧。
- 用了段落重排、原位替换的那一份、又是因为公式横线没过的：字挪走了、线还留在老地方（第 14 页练习框
  右边、正文下方各一小段孤立的「−」），把这些一个字也不贴的线去掉（只删这条线，字、图、框不动）。
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from core.busy_files import replace_file
from core.formats.pdf.pdf_babeldoc_check import (
    LIST_JOINED_DETAIL,
    REASON_COLUMNS,
    REASON_FIGURES,
    REASON_FRAMES,
    REASON_LIST,
    REASON_MARKUP,
    REASON_MISSING_PAGE,
    REASON_NUMBERS,
    REASON_OVERLAP,
    REASON_ROWS,
    REASON_RULES,
    REASON_SCRIPT,
    REASON_SHORT,
    REASON_SUBSCRIPTS,
    REASON_TINY,
    REASON_UNTRANSLATED,
)
from core.formats.pdf.pdf_models import PdfFileRecord
from core.formats.pdf.pdf_text_operators import keep_text_when_redacting
from core.formats.pdf.pdf_word_guard import REASON_PAGE_SPLIT, note_lost_watermarks

#: 每条毛病的分量：3 译文本身错了 / 读不了，2 看不清、公式意思会变，1 版式走样但意思还在
REASON_COST = {
    REASON_MISSING_PAGE: 3,
    REASON_UNTRANSLATED: 3,
    REASON_SHORT: 3,
    REASON_NUMBERS: 3,
    REASON_SCRIPT: 3,
    REASON_MARKUP: 3,
    REASON_OVERLAP: 3,
    REASON_PAGE_SPLIT: 3,
    REASON_FIGURES: 2,
    REASON_TINY: 2,
    REASON_RULES: 2,
    REASON_COLUMNS: 2,
    REASON_ROWS: 2,
    REASON_SUBSCRIPTS: 1,
    REASON_FRAMES: 1,
    REASON_LIST: 1,
}
#: 不认识的原因按中间算
_UNKNOWN_COST = 2

ROUTE_REFLOW = "reflow"
ROUTE_WORD = "word"
ROUTE_INPLACE = "inplace"
#: 写进页面说明的叫法
ROUTE_NAMES = {ROUTE_REFLOW: "段落重排", ROUTE_WORD: "经 Word 重新排版", ROUTE_INPLACE: "原位替换"}
#: 分数一样时的先后
_ORDER = (ROUTE_REFLOW, ROUTE_WORD, ROUTE_INPLACE)


def problem_cost(reasons: list[str]) -> int:
    return sum(REASON_COST.get(reason, _UNKNOWN_COST) for reason in reasons)


def joined_list(details: list[str]) -> bool:
    """检查细节里有「列表条目挤到了同一行」（core.pdf_babeldoc_check.LIST_JOINED_DETAIL）。"""
    return any(str(detail).startswith(LIST_JOINED_DETAIL) for detail in details)


def least_bad(candidates: dict[str, list[str]], joined: set[str] | frozenset[str] = frozenset(),
              order: tuple[str, ...] = _ORDER) -> str:
    """{方式: 没通过检查的原因} → 毛病最轻的方式；一样轻时，``joined`` 里的方式（列表条目真挤到了同一行）靠后，
    再按段落重排、转 Word、原位替换的先后。

    「列表被并成了一段」只算 1 分，可它有两种：行首编号少了几个，和几条真挤成一段。macOS 论文样本第 2 页
    （12-06 第 3 批批测）段落重排把结论三条、参考文献挤成一段，原位替换只是行首编号少了、每条还各占一段，
    两边都是 1 分，按先后用了段落重排。``order``：分数一样时的先后（版式页原位替换在前，core/pdf_layout_first.py）。"""
    return min(candidates, key=lambda route: (problem_cost(candidates[route]), route in joined,
                                              order.index(route)))


class PdfRoutePickMixin:
    # PdfImageTranslationRunner 提供（这里只写给类型检查看）
    _settings: Any
    _babeldoc_pages: dict[tuple[str, int], dict[str, Any]]
    _word_candidates: dict[tuple[str, int], dict[str, Any]]
    _log: Any
    _page_kind_info: Any

    def _scan_overlay_done(self, record: PdfFileRecord, page: Any) -> bool:
        """扫描页识别后原位覆盖的页（开关 pdf_scan_overlay_fallback 或图像重绘数字不一致回退）不用这里的检查：
        原文那一页没有文字层可比，译文里的数字都会算成「多出来的」；它的数字已在原位替换自己的检查里和识别出的原文对过。"""
        if (str(record.source_path), int(page.page_number)) in getattr(self, "_image_overlay_fallback_pages", ()):
            return True
        from core.internal_switches import PDF_SCAN_OVERLAY_FALLBACK, is_enabled
        from core.formats.pdf.pdf_routes import scan_overlay_page

        if not is_enabled(PDF_SCAN_OVERLAY_FALLBACK):
            return False
        return scan_overlay_page(self._page_kind_info(record.source_path, page.page_number - 1))

    def _curve_lines_read(self, record: PdfFileRecord, page: Any) -> bool:
        """文字页上另有几行画成了曲线，原位替换时用文字识别读了出来：不能拿这里的检查去查。检查比的是原文的
        文字层，识别出的字、数字会算成多出来的，换下的笔画会算成丢了细线；段落重排、转 Word 又看不见那几行。"""
        kind = self._page_kind_info(record.source_path, page.page_number - 1)
        hooks = getattr(self, "_inplace_hooks", None)
        return bool(kind is not None and getattr(kind, "outlined_text", False)
                    and (getattr(hooks, "ocr_reader", None) or getattr(hooks, "tesseract", None)))

    def _pick_least_bad_pages(self, prepared_files: list[Any]) -> None:
        """原位替换译好的、段落重排或转 Word 没通过检查才退过来的页：查原位替换的结果，没过就挑毛病最轻的一份。"""
        for prepared in prepared_files:
            record: PdfFileRecord = prepared.record
            key = str(prepared.item.path)
            # 页面循环可能再走一轮（原位替换失败的页重新排队），查过的页不再查
            picked: set[tuple[str, int]] = self.__dict__.setdefault("_picked_fallback_pages", set())
            # 改用原位替换的页都查（没有另存的那两份可比时也查：查过了才不算需复核，maple 12-07）
            pages = [page for page in record.pages
                     if page.inplace_requested and page.inplace_status == "done" and page.inplace_pdf_path
                     and (key, page.page_number) not in picked
                     and (page.route_note or self._fallback_candidates(key, page.page_number))
                     and not self._scan_overlay_done(record, page)]
            if not pages:
                continue
            picked.update((key, page.page_number) for page in pages)
            unchecked = {page.page_number for page in pages if self._curve_lines_read(record, page)}
            try:
                stop_event = getattr(self, "_stop_event", None)
                verdicts = _check_single_pages(Path(record.source_copy_path),
                                               {page.page_number: Path(page.inplace_pdf_path) for page in pages
                                                if page.page_number not in unchecked},
                                               str(self._settings.pdf.target_lang or "zh"),
                                               should_stop=stop_event.is_set if stop_event is not None else None)
            except Exception:  # noqa: BLE001 - in-place pages stay as they are (logger.exception keeps the traceback)
                logger.exception("[PDF] 原位替换的逐页检查出错")
                verdicts = {}
            for page in pages:
                verdict = verdicts.get(page.page_number)
                if verdict is None:
                    # 没查成：换了方式又不知道新方式行不行，照旧要复核
                    page.route_review = bool(page.route_note)
                    continue
                if verdict.ok:
                    continue
                candidates = self._fallback_candidates(key, page.page_number)
                if not candidates:
                    page.route_review = True
                    page.route_note = (f"{page.route_note.removesuffix('，改用原位替换')}；改用的原位替换也没通过检查"
                                       f"（{'、'.join(verdict.reasons)}）")
                    logger.info(f"[PDF] [{record.name}] 第 {page.page_number} 页改用的原位替换没通过检查："
                                + "; ".join(verdict.details))
                    continue
                options = {route: list(entry["reasons"]) for route, entry in candidates.items()}
                options[ROUTE_INPLACE] = list(verdict.reasons)
                joined = {route for route, entry in candidates.items() if entry.get("joined_list")}
                if joined_list(verdict.details):
                    joined.add(ROUTE_INPLACE)
                choice = least_bad(options, joined)
                logger.info(f"[PDF] [{record.name}] 第 {page.page_number} 页几种方式都没通过检查："
                            + "；".join(f"{ROUTE_NAMES[route]} {problem_cost(reasons)} 分（{'、'.join(reasons)}）"
                                       for route, reasons in options.items())
                            + f"；用{ROUTE_NAMES[choice]}。原位替换：{'; '.join(verdict.details)}")
                page.route_review = True
                note = (f"{page.route_note.removesuffix('，改用原位替换')}；原位替换也没通过检查"
                        f"（{'、'.join(verdict.reasons)}）")
                if REASON_RULES in options[choice] and choice != ROUTE_WORD:
                    chosen = page.inplace_pdf_path if choice == ROUTE_INPLACE else candidates[choice]["pdf_path"]
                    self._drop_stray_rules(record, page.page_number, Path(chosen))
                if choice == ROUTE_INPLACE:
                    page.route_note = f"{note}，用了问题最少的原位替换"
                    continue
                self._use_candidate(record, key, page, choice, candidates[choice])
                page.route_note = f"{note}，用了问题最少的{ROUTE_NAMES[choice]}结果"
                self._log("WARN", f"[{record.name}] 第 {page.page_number} 页几种方式都没通过检查，"
                          f"用问题最少的{ROUTE_NAMES[choice]}结果。")

    def _drop_stray_rules(self, record: PdfFileRecord, page_number: int, pdf_path: Path) -> None:
        """这一页（单页 PDF）上留在老地方、一个字也不贴了的公式横线去掉。出错就不动这一页。"""
        try:
            removed = _remove_stray_rules(Path(record.source_copy_path), page_number, pdf_path)
        except Exception:  # noqa: BLE001 - the page stays as it is (logger.exception keeps the traceback)
            logger.exception(f"[PDF] [{record.name}] 第 {page_number} 页去掉孤立横线时出错")
            return
        stray_pages: set[tuple[str, int]] = self.__dict__.setdefault("_babeldoc_stray_rules_pages", set())
        stray_pages.add((str(record.source_path), int(page_number)))
        if removed:
            logger.info(f"[PDF] [{record.name}] 第 {page_number} 页去掉了 {removed} 条没贴着字的公式横线")

    def _fallback_candidates(self, key: str, page_number: int) -> dict[str, dict[str, Any]]:
        """这一页段落重排、转 Word 没通过检查时另存的那一份（单页 PDF 还在的）：{方式: {pdf_path, reasons, …}}。"""
        found: dict[str, dict[str, Any]] = {}
        reflow = (self._babeldoc_pages.get((key, page_number)) or {}).get("candidate")
        if reflow and Path(str(reflow.get("pdf_path") or "")).is_file():
            found[ROUTE_REFLOW] = reflow
        word = self._word_candidates.get((key, page_number))
        if word and Path(str(word.get("pdf_path") or "")).is_file():
            found[ROUTE_WORD] = word
        return found

    def _use_candidate(self, record: PdfFileRecord, key: str, page: Any, route: str, entry: dict[str, Any]) -> None:
        """这一页改用另存的那一份：改页面记录，装配时照段落重排页、转 Word 段一样拼入。"""
        page.inplace_requested = False
        page.inplace_status = ""
        page.inplace_pdf_path = ""
        if route == ROUTE_REFLOW:
            page.babeldoc_status = "done"
            page.babeldoc_pdf_path = str(entry["pdf_path"])
            return
        index = max((int(item.get("segment", 0)) for item in record.word_segments), default=0) + 1
        record.word_segments.append({"segment": index, "first_page": page.page_number,
                                     "last_page": page.page_number, "docx_path": str(entry.get("docx_path", "")),
                                     "pdf_path": str(entry["pdf_path"]), "status": "done", "message": "",
                                     "issue_count": int(entry.get("issue_count", 0) or 0),
                                     "engine": str(entry.get("engine", "")), "answered": True})
        record.word_issue_count += int(entry.get("issue_count", 0) or 0)
        page.word_requested = True
        page.word_status = "done"
        page.word_segment = index
        note_lost_watermarks(self._log, record.name, Path(record.source_copy_path), [page.page_number])


def _check_single_pages(source: Path, outputs: dict[int, Path], target_lang: str,
                        should_stop: Callable[[], bool] | None = None) -> dict[int, Any]:
    """每页一份单页 PDF 的译文，各自和原文那一页比（按原位排版的方式查，全部几条）。

    每页约 0.15 秒，几百页要半分钟以上：用户按了停止（``should_stop`` 为真）就不再往下查，
    没查的页没有结论，调用方照「没查成」处理（换过方式的照旧要复核）。"""
    from core.formats.pdf.pdf_babeldoc_check import check_pages

    verdicts: dict[int, Any] = {}
    for number, output in outputs.items():
        if should_stop is not None and should_stop():
            break
        verdicts.update(check_pages(source, output, [number], target_lang=target_lang, output_pages={number: 1}))
    return verdicts


def _remove_stray_rules(source: Path, page_number: int, pdf_path: Path) -> int:
    """单页 PDF ``pdf_path``（原文第 ``page_number`` 页的译文）上的孤立横线删掉，返回删了几条。

    用涂黑只删「整条被盖住」的线：框的底色、边线比这一小块大，不会被碰到；字和图不删、不涂色。"""
    from core.formats.pdf.pdf_babeldoc_geometry import stray_rules
    from core.formats.pdf.pdf_component import require_fitz

    fitz = require_fitz()
    with fitz.open(str(source)) as original, fitz.open(str(pdf_path)) as doc:
        rules = stray_rules(original[page_number - 1], doc[0])
        if not rules:
            return 0
        page = doc[0]
        keep_text_when_redacting(page)
        for x0, y0, x1, y1 in rules:
            page.add_redact_annot(fitz.Rect(x0 - 0.5, y0 - 0.5, x1 + 0.5, y1 + 0.5), fill=False)
        try:
            page.apply_redactions(images=getattr(fitz, "PDF_REDACT_IMAGE_NONE", 0),
                                  graphics=getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED", 1),
                                  text=getattr(fitz, "PDF_REDACT_TEXT_NONE", 1))
        except TypeError as exc:  # PyMuPDF 1.24 之前没有 text 参数：涂黑会连字一起删，不动这一页
            logger.debug(f"[PDF] 这一版 PyMuPDF 不能只删线，孤立横线留着：{exc}")
            return 0
        cleaned = pdf_path.with_name(f"{pdf_path.stem}.clean.pdf")
        doc.save(str(cleaned), garbage=1, deflate=True)
    replace_file(cleaned, pdf_path)
    return len(rules)
