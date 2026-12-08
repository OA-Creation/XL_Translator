"""版式页先原位替换（开关 pdf_layout_inplace_first）和段落重排照原文选字体（maple 2026-12-07）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.internal_switches import PDF_LAYOUT_INPLACE_FIRST, env_name, is_enabled
from core.pdf_babeldoc_check import (
    REASON_NUMBERS,
    REASON_TINY,
    REASON_UNTRANSLATED,
    PageVerdict,
)
from core.pdf_font_family import SANS, SERIF, dominant_family, font_class
from core.pdf_layout_first import PdfLayoutFirstMixin
from core.pdf_models import PdfFileRecord, PdfPageRecord
from core.pdf_route_pick import (
    ROUTE_INPLACE,
    ROUTE_REFLOW,
    PdfRoutePickMixin,
    least_bad,
)
from core.pdf_routes import KIND_TEXT, ROUTE_BABELDOC, classify_page, page_route
from core.pdf_routes import ROUTE_INPLACE as PAGE_INPLACE

fitz = pytest.importorskip("fitz")

ON = {env_name(PDF_LAYOUT_INPLACE_FIRST): "1"}


def _auto(target: str = "zh") -> SimpleNamespace:
    return SimpleNamespace(translation_route="auto", target_lang=target)


# ── 字体 ─────────────────────────────────────────────────────────────


def test_font_names_map_to_sans_or_serif():
    assert font_class("ABCDEF+Calibri-Bold") == SANS
    assert font_class("ArialMT") == SANS
    assert font_class("CenturyGothic") == SANS            # 「Century」是衬线，「Century Gothic」不是
    assert font_class("MicrosoftSansSerif") == SANS
    assert font_class("TimesNewRomanPSMT") == SERIF
    assert font_class("CMR10") == SERIF                    # LaTeX 论文
    assert font_class("SimSun") == SERIF and font_class("SourceHanSerifCN-Regular") == SERIF
    assert font_class("F1") == "" and font_class("F1", 4) == SERIF


def _pdf(path: Path, font: str, lines: int = 6) -> Path:
    doc = fitz.open()
    page = doc.new_page()
    for index in range(lines):
        page.insert_text((72, 100 + 20 * index), "Les améliorations réalisées dans les pays", fontname=font)
    doc.save(str(path))
    return path


def test_dominant_family_follows_most_letters(tmp_path):
    assert dominant_family(_pdf(tmp_path / "sans.pdf", "helv"), [1]) == SANS
    assert dominant_family(_pdf(tmp_path / "serif.pdf", "tiro"), [1]) == SERIF
    empty = fitz.open()
    empty.new_page()
    empty.save(str(tmp_path / "empty.pdf"))
    assert dominant_family(tmp_path / "empty.pdf", [1]) == ""   # 认不出交给组件自己选


def test_reflow_job_carries_the_font_family(tmp_path):
    from core import babeldoc_component as component

    seen: dict = {}

    class _Worker:
        def __init__(self, job, _path):
            seen.update(job)
            raise component.BabelDocError("stop here")

    with patch.object(component, "_Worker", _Worker):
        component.translate_pdf(tmp_path / "s.pdf", tmp_path / "w", pages=[1], lang_in="fr", lang_out="zh",
                                translate=lambda kind, text: text, paths=(tmp_path, tmp_path, tmp_path),
                                font_family=SANS)
        assert seen["font_family"] == SANS
        component.translate_pdf(tmp_path / "s.pdf", tmp_path / "w", pages=[1], lang_in="fr", lang_out="zh",
                                translate=lambda kind, text: text, paths=(tmp_path, tmp_path, tmp_path),
                                font_family="bogus")
        assert seen["font_family"] == ""


# ── 版式页 ───────────────────────────────────────────────────────────


def test_switch_is_on_by_default():
    assert is_enabled(PDF_LAYOUT_INPLACE_FIRST)


def test_layout_pages_go_in_place_only_into_cjk_with_the_switch(monkeypatch):
    def route(target: str, layout: bool = True) -> str:
        return page_route(_auto(target), oversized_a3=False, oversized=False, page_kind=KIND_TEXT, layout=layout)

    monkeypatch.setenv(env_name(PDF_LAYOUT_INPLACE_FIRST), "0")
    assert route("zh") == ROUTE_BABELDOC                   # 开关关着：照旧
    for name, value in ON.items():
        monkeypatch.setenv(name, value)
    assert route("zh") == PAGE_INPLACE and route("ja") == PAGE_INPLACE
    assert route("en") == ROUTE_BABELDOC                   # 译成拉丁文字：原位替换只能把字缩一半
    assert route("zh", layout=False) == ROUTE_BABELDOC     # 成段正文的页


def test_slide_is_layout_and_prose_page_is_not(tmp_path, monkeypatch):
    for name, value in ON.items():
        monkeypatch.setenv(name, value)
    doc = fitz.open()
    slide = doc.new_page()
    slide.insert_text((72, 80), "Contexte globale de l'EE", fontsize=18)
    slide.insert_text((72, 120), "Source : AIE, 2008", fontsize=9)
    prose = doc.new_page()
    for index in range(40):
        prose.insert_text((60, 60 + 17 * index), "The encoder is composed of a stack of six identical layers each",
                          fontsize=11)
    doc = fitz.open("pdf", doc.tobytes())
    slide, prose = doc[0], doc[1]
    assert classify_page(slide, 1, oversized=False).layout
    kind = classify_page(prose, 2, oversized=False)
    assert kind.kind == KIND_TEXT and not kind.layout and kind.prose_share >= 0.12
    monkeypatch.setenv(next(iter(ON)), "0")
    assert not classify_page(slide, 1, oversized=False).layout


def test_ties_prefer_in_place_on_layout_pages():
    options = {ROUTE_REFLOW: [REASON_TINY], ROUTE_INPLACE: [REASON_TINY]}
    assert least_bad(options) == ROUTE_REFLOW
    assert least_bad(options, order=(ROUTE_INPLACE, ROUTE_REFLOW)) == ROUTE_INPLACE


class _Runner(PdfLayoutFirstMixin, PdfRoutePickMixin):
    def __init__(self, source: Path, reflow: dict | None) -> None:
        self._settings = SimpleNamespace(pdf=_auto("zh"))
        self._babeldoc_pages: dict = {}
        self._word_candidates: dict = {}
        self._document_kinds = {str(source): SimpleNamespace(pages=[SimpleNamespace(page_number=1, layout=True)])}
        self._reflow = reflow
        self.reflow_runs: list = []
        self.logs: list = []

    def _log(self, level: str, text: str) -> None:
        self.logs.append((level, text))

    def _run_babeldoc_pages(self, prepared_files, *, total_pages: int = 0) -> None:
        retry = self.__dict__["_reflow_retry"]
        self.reflow_runs.append(dict(retry))
        if self._reflow is not None:
            for key, pages in retry.items():
                for number in pages:
                    self._babeldoc_pages[(key, number)] = dict(self._reflow)


def _file(path: Path) -> str:
    path.write_bytes(b"%PDF-1.4")
    return str(path)


def _setup(tmp_path: Path, inplace_reasons: list[str], reflow: dict | None):
    source = tmp_path / "source.pdf"
    _file(source)
    runner = _Runner(source, reflow)
    record = PdfFileRecord(name="slides.pdf", source_path=str(source), relative_path="slides.pdf",
                           source_copy_path=str(source))
    page = PdfPageRecord(page_number=1, source_image_path="", inplace_requested=True, inplace_status="done",
                         inplace_pdf_path=_file(tmp_path / "inplace.pdf"))
    record.pages = [page]
    prepared = SimpleNamespace(record=record, item=SimpleNamespace(path=source))

    def check(_source, _output, pages, *, target_lang, output_pages=None, kept_layout=True):
        verdict = PageVerdict(1)
        for reason in inplace_reasons:
            verdict.add(reason, f"detail {reason}")
        return {1: verdict}

    return runner, prepared, page, check


def _env(monkeypatch):
    for name, value in ON.items():
        monkeypatch.setenv(name, value)


def test_passing_in_place_page_is_kept(tmp_path, monkeypatch):
    _env(monkeypatch)
    runner, prepared, page, check = _setup(tmp_path, [], reflow=None)
    with patch("core.pdf_babeldoc_check.check_pages", check):
        runner._layout_pages_fallback([prepared])
    assert runner.reflow_runs == [] and page.inplace_requested and not page.route_note and not page.route_review


def test_failing_in_place_page_uses_passing_reflow(tmp_path, monkeypatch):
    _env(monkeypatch)
    reflow = {"status": "done", "message": "", "pdf_path": _file(tmp_path / "reflow.pdf")}
    runner, prepared, page, check = _setup(tmp_path, [REASON_NUMBERS], reflow=reflow)
    with patch("core.pdf_babeldoc_check.check_pages", check):
        runner._layout_pages_fallback([prepared])
        runner._layout_pages_fallback([prepared])          # 页面循环再走一轮：不再查、不再排
    assert runner.reflow_runs == [{str(tmp_path / "source.pdf"): [1]}]
    assert page.babeldoc_status == "done" and not page.inplace_requested
    assert page.route_note == "原位替换没通过检查（数字和原文对不上），改用段落重排"
    assert runner.__dict__["_reflow_retry"] is None


def test_both_failing_with_equal_cost_keep_in_place(tmp_path, monkeypatch):
    _env(monkeypatch)
    candidate = {"pdf_path": _file(tmp_path / "reflow.pdf"), "reasons": [REASON_TINY], "joined_list": False}
    runner, prepared, page, check = _setup(tmp_path, [REASON_TINY],
                                           reflow={"status": "failed", "message": "x", "candidate": candidate})
    with patch("core.pdf_babeldoc_check.check_pages", check):
        runner._layout_pages_fallback([prepared])
    assert page.inplace_requested and page.route_review
    assert page.route_note.endswith("用了问题最少的原位替换")


def test_both_failing_reflow_wins_when_lighter(tmp_path, monkeypatch):
    _env(monkeypatch)
    candidate = {"pdf_path": _file(tmp_path / "reflow.pdf"), "reasons": [REASON_TINY], "joined_list": False}
    runner, prepared, page, check = _setup(tmp_path, [REASON_UNTRANSLATED],
                                           reflow={"status": "failed", "message": "x", "candidate": candidate})
    with patch("core.pdf_babeldoc_check.check_pages", check):
        runner._layout_pages_fallback([prepared])
    assert page.babeldoc_status == "done" and page.route_review
    assert page.route_note.endswith("用了问题最少的段落重排结果")


def test_without_reflow_component_in_place_stays_for_review(tmp_path, monkeypatch):
    _env(monkeypatch)
    runner, prepared, page, check = _setup(tmp_path, [REASON_NUMBERS], reflow=None)
    with patch("core.pdf_babeldoc_check.check_pages", check):
        runner._layout_pages_fallback([prepared])
    assert page.inplace_requested and page.route_review
    assert page.route_note == "原位替换没通过检查（数字和原文对不上）"


def test_nothing_happens_with_the_switch_off(tmp_path, monkeypatch):
    monkeypatch.setenv(env_name(PDF_LAYOUT_INPLACE_FIRST), "0")
    runner, prepared, page, check = _setup(tmp_path, [REASON_NUMBERS], reflow=None)
    with patch("core.pdf_babeldoc_check.check_pages", check):
        runner._layout_pages_fallback([prepared])
    assert runner.reflow_runs == [] and not page.route_note
