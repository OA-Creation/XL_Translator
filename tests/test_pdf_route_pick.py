"""几种方式都没通过检查的页挑毛病最轻的一份（core/formats/pdf/pdf_route_pick.py）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.formats.pdf.pdf_babeldoc_check import (
    LIST_JOINED_DETAIL,
    REASON_FRAMES,
    REASON_LIST,
    REASON_NUMBERS,
    REASON_ROWS,
    REASON_RULES,
    REASON_SUBSCRIPTS,
    REASON_TINY,
    REASON_UNTRANSLATED,
    PageVerdict,
)
from core.formats.pdf.pdf_babeldoc_pages import PdfBabelDocPagesMixin
from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
from core.formats.pdf.pdf_route_pick import (
    ROUTE_INPLACE,
    ROUTE_REFLOW,
    ROUTE_WORD,
    PdfRoutePickMixin,
    least_bad,
    problem_cost,
)

NOTE = "段落重排没通过检查（字缩得太小）；经 Word 重新排版没通过检查（上下标被排成了正文大小），改用原位替换"


def test_wrong_text_weighs_more_than_lost_layout():
    assert problem_cost([REASON_NUMBERS]) > problem_cost([REASON_TINY]) > problem_cost([REASON_SUBSCRIPTS])
    assert problem_cost([]) == 0
    # 讲义第 28 页：段落重排右栏缩小，转 Word 上下标压平，原位替换两样都有
    assert least_bad({ROUTE_REFLOW: [REASON_TINY], ROUTE_WORD: [REASON_SUBSCRIPTS],
                      ROUTE_INPLACE: [REASON_TINY, REASON_SUBSCRIPTS]}) == ROUTE_WORD
    # 一样轻按原来的先后
    assert least_bad({ROUTE_WORD: [REASON_LIST], ROUTE_INPLACE: [REASON_SUBSCRIPTS]}) == ROUTE_WORD
    assert least_bad({ROUTE_REFLOW: [REASON_TINY], ROUTE_WORD: [REASON_SUBSCRIPTS, REASON_LIST]}) == ROUTE_REFLOW


def test_mac_rerun_of_the_notes():
    # 第 90 页：段落重排把 Algorithm 3 十二行挤成四行，原位替换一行一行都在、只是上下标压平
    assert least_bad({ROUTE_REFLOW: [REASON_ROWS], ROUTE_WORD: [REASON_NUMBERS, REASON_SUBSCRIPTS],
                      ROUTE_INPLACE: [REASON_SUBSCRIPTS]}) == ROUTE_INPLACE
    # 第 47 页：段落重排、原位替换都把 Ā 排成了 A（意思错了），经 Word 的 Ā 还在、只是框没了边线
    assert least_bad({ROUTE_REFLOW: [REASON_RULES], ROUTE_WORD: [REASON_FRAMES],
                      ROUTE_INPLACE: [REASON_RULES]}) == ROUTE_WORD


class _Runner(PdfRoutePickMixin):
    def __init__(self, babeldoc: dict, word: dict) -> None:
        self._settings = SimpleNamespace(pdf=SimpleNamespace(target_lang="zh"))
        self._babeldoc_pages = babeldoc
        self._word_candidates = word
        self.logs: list[tuple[str, str]] = []

    def _log(self, level: str, text: str) -> None:
        self.logs.append((level, text))

    def _page_kind_info(self, _source_path: str, _page_index: int) -> None:
        return None  # 这些页都不是扫描页（开关 pdf_scan_overlay_fallback 查它）


def _file(path: Path) -> str:
    path.write_bytes(b"%PDF-1.4")
    return str(path)


def _setup(tmp_path: Path, inplace_reasons: list[str], *, reflow: list[str] | None, word: list[str] | None,
           reflow_joined: bool = False, inplace_details: list[str] | None = None):
    source = tmp_path / "source.pdf"
    _file(source)
    key = str(source)
    babeldoc = {}
    if reflow is not None:
        babeldoc[(key, 1)] = {"status": "failed", "message": "x", "note": "", "pdf_path": "",
                              "candidate": {"pdf_path": _file(tmp_path / "reflow.pdf"), "reasons": reflow,
                                            "joined_list": reflow_joined}}
    words = {}
    if word is not None:
        words[(key, 1)] = {"pdf_path": _file(tmp_path / "word.pdf"), "reasons": word, "docx_path": "p1.docx",
                           "engine": "word"}
    runner = _Runner(babeldoc, words)
    record = PdfFileRecord(name="notes.pdf", source_path=key, relative_path="notes.pdf", source_copy_path=key)
    page = PdfPageRecord(page_number=1, source_image_path="", skipped_oversize=True, inplace_requested=True,
                         inplace_status="done", inplace_pdf_path=_file(tmp_path / "inplace.pdf"), route_note=NOTE)
    record.pages = [page]
    prepared = SimpleNamespace(record=record, item=SimpleNamespace(path=source))
    checked: list[tuple] = []

    def check(_source, output, pages, *, target_lang, output_pages=None, kept_layout=True):
        checked.append((Path(output).name, list(pages), dict(output_pages or {}), kept_layout))
        verdict = PageVerdict(1)
        for index, reason in enumerate(inplace_reasons):
            verdict.add(reason, (inplace_details or [])[index] if index < len(inplace_details or []) else f"detail {reason}")
        return {1: verdict}

    return runner, prepared, record, page, check, checked


def test_reflow_copy_is_used_when_it_is_the_least_bad(tmp_path):
    runner, prepared, record, page, check, checked = _setup(
        tmp_path, [REASON_TINY, REASON_SUBSCRIPTS], reflow=[REASON_TINY], word=[REASON_SUBSCRIPTS, REASON_LIST])
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
        runner._pick_least_bad_pages([prepared])          # the page loop may run again: checked once only
    assert checked == [("inplace.pdf", [1], {1: 1}, True)]
    assert page.babeldoc_status == "done" and page.babeldoc_pdf_path == str(tmp_path / "reflow.pdf")
    assert not page.inplace_requested and not page.inplace_pdf_path
    assert page.route_note == (NOTE.removesuffix("，改用原位替换")
                               + "；原位替换也没通过检查（字缩得太小、上下标被排成了正文大小），用了问题最少的段落重排结果")
    assert record.word_segments == []
    assert [level for level, _text in runner.logs] == ["WARN"]


def test_word_copy_becomes_a_one_page_segment(tmp_path):
    runner, prepared, record, page, check, _checked = _setup(
        tmp_path, [REASON_UNTRANSLATED], reflow=[REASON_NUMBERS], word=[REASON_SUBSCRIPTS])
    record.word_segments = [{"segment": 4, "first_page": 2, "last_page": 3, "status": "done", "pdf_path": "x"}]
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert page.word_requested and page.word_status == "done" and page.word_segment == 5
    assert record.word_segments[-1] == {"segment": 5, "first_page": 1, "last_page": 1, "docx_path": "p1.docx",
                                        "pdf_path": str(tmp_path / "word.pdf"), "status": "done", "message": "",
                                        "issue_count": 0, "engine": "word", "answered": True}
    assert page.babeldoc_status == ""


def test_in_place_that_passes_or_is_lightest_stays(tmp_path):
    runner, prepared, _record, page, check, _checked = _setup(tmp_path, [], reflow=[REASON_TINY], word=None)
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert page.inplace_requested and page.route_note == NOTE and runner.logs == []

    runner, prepared, _record, page, check, _checked = _setup(
        tmp_path, [REASON_SUBSCRIPTS], reflow=[REASON_TINY], word=[REASON_NUMBERS])
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert page.inplace_requested and page.route_note.endswith("，用了问题最少的原位替换")


def test_stray_rules_are_dropped_from_the_copy_that_is_used(tmp_path):
    runner, prepared, _record, page, check, _checked = _setup(
        tmp_path, [REASON_RULES, REASON_SUBSCRIPTS], reflow=[REASON_RULES], word=[REASON_NUMBERS])
    dropped: list[tuple[int, str]] = []
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check), \
            patch("core.formats.pdf.pdf_route_pick._remove_stray_rules",
                  lambda _source, number, pdf: dropped.append((number, Path(pdf).name)) or 1):
        runner._pick_least_bad_pages([prepared])
    assert dropped == [(1, "reflow.pdf")] and page.babeldoc_status == "done"
    # 用了经 Word 的：字是 Word 重新排的，原来的线不在原处，不动
    runner, prepared, _record, page, check, _checked = _setup(
        tmp_path, [REASON_RULES], reflow=[REASON_RULES], word=[REASON_FRAMES])
    dropped.clear()
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check), \
            patch("core.formats.pdf.pdf_route_pick._remove_stray_rules",
                  lambda _source, number, pdf: dropped.append((number, Path(pdf).name)) or 1):
        runner._pick_least_bad_pages([prepared])
    assert dropped == [] and page.word_status == "done"


def _ruled(path: Path, texts: list[tuple[float, float, str]], rules: list[tuple[float, float, float]]) -> Path:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.draw_rect(pymupdf.Rect(40, 40, 555, 300), color=(0, 0, 0), fill=(0.95, 0.95, 0.95), width=1.0)
    for x, y, text in texts:
        cjk = any("一" <= ch <= "鿿" for ch in text)
        page.insert_text((x, y), text, fontsize=11, fontname="china-s" if cjk else "helv")
    for x0, x1, y in rules:
        page.draw_line((x0, y), (x1, y), width=0.4)
    doc.save(path)
    return path


def test_a_rule_left_behind_is_removed_and_nothing_else(tmp_path):
    # 讲义第 14 页段落重排：½ 挪走了，原来的分数线成了练习框右边一小段孤立的「−」
    import pymupdf

    from core.formats.pdf.pdf_route_pick import _remove_stray_rules

    overline = (100.0, 107.0, 90.0)   # Ā 的上划线
    underline = (60.0, 75.0, 152.0)   # 还贴着字的那条
    source = _ruled(tmp_path / "source.pdf", [(60, 100, "the complement"), (100, 100, "A"), (60, 150, "Bx")],
                    [overline, underline])
    output = _ruled(tmp_path / "output.pdf", [(60, 100, "补集"), (300, 100, "A"), (60, 150, "Bx")],
                    [overline, underline])
    assert _remove_stray_rules(source, 1, output) == 1
    with pymupdf.open(output) as doc:
        page = doc[0]
        lines = [item for drawing in page.get_drawings() for item in drawing["items"] if item[0] == "l"]
        assert [(round(item[1].x), round(item[2].x)) for item in lines] == [(60, 75)]
        assert any(drawing.get("fill") for drawing in page.get_drawings())     # the box is still there
        assert "补集" in page.get_text() and "A" in page.get_text()
    assert _remove_stray_rules(source, 1, output) == 0


def test_a_page_not_rerouted_without_copies_is_not_checked(tmp_path):
    # 不是换过来的原位替换页（没有 route_note、也没有另存的两份）：和以前一样不查
    runner, prepared, _record, page, check, checked = _setup(tmp_path, [REASON_TINY], reflow=None, word=None)
    page.route_note = ""
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert checked == [] and not page.route_review


class _Pages(PdfBabelDocPagesMixin):
    def __init__(self) -> None:
        self._babeldoc_pages = {}
        self.logs: list[tuple[str, str]] = []

    def _log(self, level: str, text: str) -> None:
        self.logs.append((level, text))


def _extract(_source, target, _first, _last):
    Path(target).write_bytes(b"%PDF-1.4")


def _verdict(*reasons: str) -> PageVerdict:
    verdict = PageVerdict(1)
    for reason in reasons:
        verdict.add(reason)
    return verdict


def test_a_failed_reflow_page_is_kept_aside_and_the_lighter_of_two_tries_wins(tmp_path):
    pages = _Pages()
    first_out, second_out = tmp_path / "out" / "mono.pdf", tmp_path / "retry" / "out" / "mono.pdf"
    first = {1: _verdict(REASON_UNTRANSLATED)}
    assert pages._keep_checked_pages("n", "k", [1], first, first_out, tmp_path / "pages", _extract) == []
    candidate = pages._babeldoc_pages[("k", 1)]["candidate"]
    assert candidate == {"pdf_path": str(tmp_path / "out" / "candidates" / "page_0001.pdf"),
                         "reasons": [REASON_UNTRANSLATED], "joined_list": False}
    # 第二次毛病轻：用第二次的
    pages._keep_checked_pages("n", "k", [1], {1: _verdict(REASON_LIST)}, second_out, tmp_path / "pages", _extract,
                              first=first)
    assert pages._babeldoc_pages[("k", 1)]["candidate"]["reasons"] == [REASON_LIST]
    assert pages._babeldoc_pages[("k", 1)]["status"] == "failed"
    # 再来一次更重的：留着轻的那份
    pages._keep_checked_pages("n", "k", [1], {1: _verdict(REASON_NUMBERS)}, second_out, tmp_path / "pages", _extract,
                              first=first)
    assert pages._babeldoc_pages[("k", 1)]["candidate"]["reasons"] == [REASON_LIST]
    assert pages._babeldoc_pages[("k", 1)]["message"] == f"段落重排没通过检查（{REASON_NUMBERS}）"


def test_a_tie_does_not_pick_the_copy_whose_list_items_are_squeezed_together():
    # 12-06 第 3 批批测，macOS 论文样本第 2 页：段落重排把结论三条和参考文献挤成一段，原位替换只是行首编号
    # 少了，两边都是「列表被并成了一段」1 分；以前按先后用了段落重排
    tie = {ROUTE_REFLOW: [REASON_LIST], ROUTE_INPLACE: [REASON_LIST]}
    assert least_bad(tie) == ROUTE_REFLOW
    assert least_bad(tie, {ROUTE_REFLOW}) == ROUTE_INPLACE
    assert least_bad(tie, {ROUTE_REFLOW, ROUTE_INPLACE}) == ROUTE_REFLOW      # 都挤了：照原来的先后
    assert least_bad(tie, {ROUTE_INPLACE}) == ROUTE_REFLOW
    # 只在打平时起作用：分数更低的照样选
    assert least_bad({ROUTE_REFLOW: [REASON_LIST], ROUTE_INPLACE: [REASON_TINY]}, {ROUTE_REFLOW}) == ROUTE_REFLOW


def test_squeezed_reflow_list_loses_the_tie_to_in_place(tmp_path):
    runner, prepared, _record, page, check, _checked = _setup(
        tmp_path, [REASON_LIST], reflow=[REASON_LIST], word=None, reflow_joined=True,
        inplace_details=["list markers 7 -> 3"])
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert page.inplace_requested and page.route_note.endswith("，用了问题最少的原位替换")

    # 原位替换也是真挤到同一行：照原来的先后用段落重排
    runner, prepared, _record, page, check, _checked = _setup(
        tmp_path, [REASON_LIST], reflow=[REASON_LIST], word=None, reflow_joined=True,
        inplace_details=[f"{LIST_JOINED_DETAIL}: ['2.']"])
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert not page.inplace_requested and page.babeldoc_status == "done"


def test_the_kept_reflow_copy_remembers_whether_list_items_were_squeezed(tmp_path):
    pages = _Pages()
    verdict = PageVerdict(1)
    verdict.add(REASON_LIST, f"{LIST_JOINED_DETAIL}: ['2.', '3.']")
    pages._keep_checked_pages("n", "k", [1], {1: verdict}, tmp_path / "out" / "mono.pdf", tmp_path / "pages",
                              _extract)
    assert pages._babeldoc_pages[("k", 1)]["candidate"]["joined_list"] is True


def test_issue_pages_finds_the_page_of_each_word_issue(tmp_path):
    import fitz

    from core.formats.pdf.pdf_word_segments import _issue_pages

    doc = fitz.open()
    for text in ("Fes le, 06 decembre 2026 Monsieur le Directeur", "Prix Unitaire H.T en Dhs total general"):
        doc.new_page().insert_text((60, 100), text, fontsize=10)
    path = tmp_path / "seg.pdf"
    doc.save(path)
    issues = [{"snippet": "Prix Unitaire H.T en Dhs"}, {"snippet": "Fes le, 06 decem……Monsieur le Directeur"},
              {"snippet": "nowhere at all"}, {}]
    assert _issue_pages(path, issues) == [2, 1, None, None]


def test_fallback_in_place_without_other_copies_is_checked_too(tmp_path):
    # maple 12-07：换了方式、新方式过了检查才不算复核。没有另存的段落重排、Word 可比时，改用的原位替换也查
    from core.formats.pdf.pdf_task_report import record_review_reasons

    runner, prepared, record, page, check, checked = _setup(tmp_path, [], reflow=None, word=None)
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert checked == [("inplace.pdf", [1], {1: 1}, True)]
    assert not page.route_review and page.route_note == NOTE and record_review_reasons(record) == []

    runner, prepared, record, page, check, _checked = _setup(tmp_path, [REASON_TINY], reflow=None, word=None)
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert page.route_review and page.inplace_requested
    assert page.route_note.endswith("；改用的原位替换也没通过检查（字缩得太小）"), page.route_note
    assert record_review_reasons(record) == [f"第 1 页：{page.route_note}"]


def test_a_check_that_errors_leaves_the_rerouted_page_for_review(tmp_path):
    runner, prepared, _record, page, _check, _checked = _setup(tmp_path, [], reflow=[REASON_TINY], word=None)

    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", broken):
        runner._pick_least_bad_pages([prepared])
    assert page.route_review and page.inplace_requested and page.route_note == NOTE


def test_stop_ends_the_page_checks_and_unchecked_pages_keep_their_review_mark(tmp_path):
    """几百页要查半分钟以上：按了停止就不再往下查，没查的页照「没查成」处理（换过方式的照旧要复核）。"""
    import threading

    runner, prepared, _record, page, check, checked = _setup(tmp_path, [], reflow=[REASON_TINY], word=None)
    runner._stop_event = threading.Event()
    runner._stop_event.set()
    with patch("core.formats.pdf.pdf_babeldoc_check.check_pages", check):
        runner._pick_least_bad_pages([prepared])
    assert checked == []
    assert page.route_review is True and page.inplace_requested and page.route_note == NOTE
