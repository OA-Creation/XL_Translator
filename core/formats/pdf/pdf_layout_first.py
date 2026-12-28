"""PDF 版式页先原位替换（maple 2026-12-07「都按推荐做」）。

按页自动选择、译成中日韩时，成段正文很少的文字页（幻灯片、宣传页、封面，core.pdf_routes._LAYOUT_MAX_PROSE）
先原位替换：原来的字体、位置、对齐都留着，比段落重排更像原文。原位替换译完用同一套检查
（core/pdf_babeldoc_check.check_pages）查一遍：

- 过了：就用它；
- 没过：这几页再交给段落重排（PdfBabelDocPagesMixin._run_babeldoc_pages 只排这几页），段落重排过了就用它；
- 两份都没过：比毛病轻重（core/pdf_route_pick.least_bad），一样轻时用原位替换。

不再转 Word：版式页转 Word 再转回，图文位置最容易乱，63 页样本里也没有一页是它最好。
论文、报告这类成段正文的页照旧先段落重排（12-07 实测原位替换会把两栏段落拆碎）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_babeldoc_check import REASON_RULES
from core.formats.pdf.pdf_models import PdfFileRecord
from core.formats.pdf.pdf_route_pick import (
    ROUTE_INPLACE,
    ROUTE_NAMES,
    ROUTE_REFLOW,
    ROUTE_WORD,
    _check_single_pages,
    joined_list,
    least_bad,
    problem_cost,
)
from core.formats.pdf.pdf_routes import layout_inplace_first

#: 版式页分数一样时的先后
LAYOUT_ORDER = (ROUTE_INPLACE, ROUTE_REFLOW, ROUTE_WORD)


class PdfLayoutFirstMixin:
    # PdfImageTranslationRunner 提供（这里只写给类型检查看）
    _settings: Any
    _document_kinds: dict[str, Any]
    _babeldoc_pages: dict[tuple[str, int], dict[str, Any]]
    _log: Any
    # PdfBabelDocPagesMixin、PdfRoutePickMixin 提供
    _run_babeldoc_pages: Any
    _use_candidate: Any
    _drop_stray_rules: Any
    _curve_lines_read: Any

    def _layout_pages_fallback(self, prepared_files: list[Any]) -> None:
        """原位替换译好的版式页查一遍；没过的交给段落重排，再挑毛病轻的那份。"""
        if not layout_inplace_first(self._settings.pdf):
            return
        checked: set[tuple[str, int]] = self.__dict__.setdefault("_layout_checked_pages", set())
        # 查过的版式页不再让「几种方式都没过」那一步（core/pdf_route_pick.py）按文字页的先后再挑一次
        picked: set[tuple[str, int]] = self.__dict__.setdefault("_picked_fallback_pages", set())
        failing: list[tuple[Any, Any, Any]] = []  # (prepared, page, verdict)
        for prepared in prepared_files:
            record: PdfFileRecord = prepared.record
            key = str(prepared.item.path)
            kind = self._document_kinds.get(key)
            layout = {item.page_number for item in (kind.pages if kind else []) if getattr(item, "layout", False)}
            pages = [page for page in record.pages
                     if page.page_number in layout and page.inplace_requested and page.inplace_status == "done"
                     and page.inplace_pdf_path and not page.route_note and (key, page.page_number) not in checked
                     and not self._curve_lines_read(record, page)]
            if not pages:
                continue
            for page in pages:
                checked.add((key, page.page_number))
                picked.add((key, page.page_number))
            try:
                verdicts = _check_single_pages(Path(record.source_copy_path),
                                               {page.page_number: Path(page.inplace_pdf_path) for page in pages},
                                               str(self._settings.pdf.target_lang or "zh"))
            except Exception:  # noqa: BLE001 - the in-place pages stay as they are (logger.exception keeps the traceback)
                logger.exception("[PDF] 版式页原位替换的逐页检查出错")
                for page in pages:
                    page.route_review = True
                continue
            for page in pages:
                verdict = verdicts.get(page.page_number)
                if verdict is None:
                    page.route_review = True
                elif not verdict.ok:
                    logger.info(f"[PDF] [{record.name}] 第 {page.page_number} 页（版式页）原位替换没通过检查："
                                + "; ".join(verdict.details))
                    failing.append((prepared, page, verdict))
        if not failing:
            return
        retry: dict[str, list[int]] = {}
        for prepared, page, _verdict in failing:
            retry.setdefault(str(prepared.item.path), []).append(page.page_number)
        self._log("INFO", f"{len(failing)} 页版式页原位替换没通过检查，改用段落重排再排一次，用问题少的那份。")
        self.__dict__["_reflow_retry"] = retry
        try:
            self._run_babeldoc_pages([prepared for prepared in prepared_files if str(prepared.item.path) in retry])
        except Exception:  # noqa: BLE001 - those pages keep the in-place copy (logger.exception keeps the traceback)
            logger.exception("[PDF] 版式页改用段落重排出错")
        finally:
            self.__dict__["_reflow_retry"] = None
        for prepared, page, verdict in failing:
            self._settle_layout_page(prepared, page, verdict)

    def _settle_layout_page(self, prepared: Any, page: Any, verdict: Any) -> None:
        record: PdfFileRecord = prepared.record
        key = str(prepared.item.path)
        entry = self._babeldoc_pages.get((key, page.page_number)) or {}
        inplace_note = f"原位替换没通过检查（{'、'.join(verdict.reasons)}）"
        if entry.get("status") == "done" and entry.get("pdf_path"):
            self._use_candidate(record, key, page, ROUTE_REFLOW, entry)
            page.route_note = f"{inplace_note}，改用段落重排"
            return
        page.route_review = True
        candidate = entry.get("candidate")
        if not candidate or not Path(str(candidate.get("pdf_path") or "")).is_file():
            missed = str(entry.get("message") or "")
            page.route_note = inplace_note + (f"；段落重排也没用上（{missed}）" if missed else "")
            return
        options = {ROUTE_INPLACE: list(verdict.reasons), ROUTE_REFLOW: list(candidate["reasons"])}
        joined = {ROUTE_REFLOW} if candidate.get("joined_list") else set()
        if joined_list(verdict.details):
            joined.add(ROUTE_INPLACE)
        choice = least_bad(options, joined, order=LAYOUT_ORDER)
        logger.info(f"[PDF] [{record.name}] 第 {page.page_number} 页（版式页）两种方式都没通过检查："
                    + "；".join(f"{ROUTE_NAMES[route]} {problem_cost(reasons)} 分（{'、'.join(reasons)}）"
                               for route, reasons in options.items())
                    + f"；用{ROUTE_NAMES[choice]}")
        note = f"{inplace_note}；段落重排也没通过检查（{'、'.join(candidate['reasons'])}）"
        if REASON_RULES in options[choice]:
            chosen = page.inplace_pdf_path if choice == ROUTE_INPLACE else candidate["pdf_path"]
            self._drop_stray_rules(record, page.page_number, Path(chosen))
        if choice == ROUTE_INPLACE:
            page.route_note = f"{note}，用了问题最少的原位替换"
            return
        self._use_candidate(record, key, page, ROUTE_REFLOW, candidate)
        page.route_note = f"{note}，用了问题最少的段落重排结果"
