"""书签标题翻成目标语言：沿用正文译法、整份一批问模型、不可靠的保留原文，双语版、重画、更新译文、续译后都还在。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from docx import Document

import core.process_artifacts as process_artifacts
from core.formats.pdf.pdf_bilingual import bilingual_titles, split_number
from core.formats.pdf.pdf_bookmark_titles import _word_pairs, reuse_headings
from core.formats.pdf.pdf_image_translation import (
    PdfFileItem,
    PdfImageTranslationRunner,
    _file_artifact_snapshot,
    _restore_file_artifacts,
)
from core.formats.pdf.pdf_models import PDF_MANIFEST_FILENAME
from core.formats.pdf.pdf_page_text_list import _build_check_context
from core.formats.pdf.pdf_vector import InplaceHooks, find_cjk_font
from core.translation_core import resume_ledger
from tests.test_pdf_image_translation import _RecordingImageClient
from tests.test_pdf_reflow_core import Engine, _no_backoff, _rules, _service, tm  # noqa: F401
from tests.test_pdf_resume import _pdf_settings

fitz = pytest.importorskip("fitz")
from core.formats.pdf.review_edit import pdf_rewrite  # noqa: E402
from core.review_edit import store  # noqa: E402
from core.user_rules.session import activate, deactivate  # noqa: E402
from tests.test_review_edit_pdf_rewrite import A2, A4, _clean_page_png_bytes, _find_row, _write_pdf  # noqa: E402
from tests.test_review_edit_pdf_rewrite import PdfReviewRewriteTests as Harness  # noqa: E402

ANSWERS = {"Scope": "范围", "General requirements": "一般要求", "Chapter 3 Results": "第3章 结果",
           "Drawing A-101 details": "图纸详图", "Annexes": "附件"}


class Titles(Engine):
    """假模型：按表给译文；``calls`` 是一共请求了几批。"""

    def __init__(self, answers=None) -> None:
        super().__init__()
        self.answers, self.calls = answers or ANSWERS, 0

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="en"):
        self.calls += 1
        self.sent.extend(texts)
        return {text: self.answers.get(text, text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        answers = self.translate_batch(texts, target_lang, system_prompt)
        return [TranslationLanguageResult(text, answers[text], source_lang="en", target_lang=target_lang)
                for text in texts]


def _titles(path: str | Path) -> list[str]:
    with fitz.open(path) as doc:
        return [title for _level, title, _page in doc.get_toc()]


def _source(path: Path, titles: list[str]) -> Path:
    with fitz.open() as doc:
        page = doc.new_page(width=432, height=576)   # 扫描页：整页交给图像模型
        page.insert_image(page.rect, stream=_clean_page_png_bytes(1200, 1600))
        doc.set_toc([[1, title, 1] for title in titles])
        doc.save(path)
    return path


def _run(root: Path, titles: list[str], engine: Engine, *, resume: str | None = None, out: str = "out"):
    source = root / "s.pdf"
    if not source.exists():
        _source(source, titles)
    settings = _pdf_settings("zh")
    settings.pdf_output.use_custom_output_dir = True
    settings.pdf_output.custom_output_dir = str(root / out)
    client = _RecordingImageClient(_clean_page_png_bytes(1200, 1600))
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=source, name="s", size_kb=1.0, page_count=1)], settings, source_root=root,
        image_client=client, task_logger_enabled=False, resume_output_dir=resume,
        page_text_hooks=InplaceHooks(translate=None, ocr_wanted=False, text_service=_service(engine)))
    with patch("core.model_roles.get_key", return_value="secret"), \
            patch.object(process_artifacts, "APP_DATA_DIR", root / "app-data"):
        runner._run()
    return runner, runner._prepared_files[0].record, client


# ── 不用任务的部分 ───────────────────────────────────


@pytest.mark.parametrize(("title", "number"), [
    ("1.2 Scope", "1.2 "), ("1.2. Scope", "1.2. "), ("A.3 Scope", "A.3 "), ("IV. Scope", "IV. "), ("(a) scope", "(a) "),
    ("12) Scope", "12) "), ("Scope 1.2", ""), ("A scope", ""), ("1.2", ""), ("I am here", "")])
def test_number_in_front(title, number):
    assert split_number(title) == (number, title[len(number):])


def test_both_languages_only_when_it_stays_short():
    long = "General requirements for the concrete works"
    assert bilingual_titles({"1.2 Scope": "1.2 范围", "Annexes": "Annexes", long: "混凝土工程一般要求", "3 Results": "结果"}) == {
        "1.2 Scope": "1.2 范围 / Scope", "Annexes": "Annexes", long: "混凝土工程一般要求", "3 Results": "结果 / 3 Results"}


def test_wording_of_the_page_the_bookmark_goes_to_comes_first():
    pages = {1: [("Scope", "范畴"), ("4.1  Tests", "4.1 试验")], 2: [("1.2 Scope", "1.2 范围"), ("DN100", "DN100")]}
    assert reuse_headings({"1.2 Scope": 2, "Scope": 0, "9 Scope": 2, "Tests": 5, "DN100": 2, "Other": 1}, pages) == {
        "1.2 Scope": "1.2 范围", "Scope": "范畴", "9 Scope": "9 范畴", "Tests": "试验"}


def test_quantity_and_lost_numbers_are_not_reused():
    pages = {1: [("3 Pumps", "3 台水泵"), ("Drawing A-101", "图纸"), ("Chapter 3", "第三章"), ("Part 12", "第十三部分"),
                 ("Part 20", "第二十部分")],
             2: [("Pumps", "水泵")]}
    assert reuse_headings({"Pumps": 1, "3 Pumps": 1, "Drawing A-101": 1, "Chapter 3": 1, "Part 12": 1, "Part 20": 0},
                          pages) == {"Pumps": "水泵", "3 Pumps": "3 台水泵", "Chapter 3": "第三章", "Part 20": "第二十部分"}


def test_wording_that_needs_review_is_not_reused(tmp_path):
    for name, text in (("a.docx", "Annexes"), ("a_translated.docx", "附件")):
        doc = Document()
        doc.add_paragraph(text)
        doc.save(str(tmp_path / name))
    segment = {"status": "done", "first_page": 2, "docx_path": str(tmp_path / "a_translated.docx"), "issue_count": 0}
    context = _build_check_context([{"source_text": "Scope", "decision": "write", "decision_reason": "model_review_draft"},
                                    {"source_text": "Tests", "decision": "write", "key_info_review": True},
                                    {"source_text": "Summary", "decision": "write"}])
    runner = PdfImageTranslationRunner([], _pdf_settings("zh"), task_logger_enabled=False)
    runner._page_text_contexts[("s", 1)] = context
    runner._page_text_cache[("s", 1)] = [("Scope", "范围"), ("Tests", "试验"), ("Summary", "摘要")]
    page = SimpleNamespace(page_number=1, inplace_status="", inplace_pdf_path="")
    prepared = SimpleNamespace(item=SimpleNamespace(path="s"), record=SimpleNamespace(pages=[page], word_segments=[segment]))
    assert runner._translated_texts(prepared) == {1: [("Summary", "摘要")]}   # 拆开拼入的 Word 不用
    segment["whole"] = True
    assert ("Annexes", "附件") in runner._translated_texts(prepared)[2]
    segment["issue_count"] = 1
    assert 2 not in runner._translated_texts(prepared)


def test_headings_of_a_word_section(tmp_path):
    for name, texts in (("a_p1-2.docx", ["Scope", "Text"]), ("a_p1-2_translated.docx", ["范围", "正文"])):
        doc = Document()
        for text in texts:
            doc.add_paragraph(text)
        doc.save(str(tmp_path / name))
    translated = tmp_path / "a_p1-2_translated.docx"
    assert _word_pairs(translated)[:2] == [("Scope", "范围"), ("Text", "正文")]
    doc.add_paragraph("多一段")
    doc.save(str(translated))
    assert _word_pairs(translated) == []


# ── 走完整任务 ───────────────────────────────────────


def test_one_request_for_the_whole_file_and_unreliable_ones_stay(tm, tmp_path):  # noqa: F811
    engine = Titles()
    runner, record, client = _run(tmp_path, ["1.2 Scope", "2 General requirements", "Chapter 3 Results",
                                             "Drawing A-101 details", "Scope", "12"],
                                  engine)
    # 「2 General…」可能是数量，整句问；模型原样还回的、丢了图号的保留原文
    assert _titles(record.translated_pdf_path) == ["1.2 范围", "2 General requirements", "第3章 结果",
                                                   "Drawing A-101 details", "范围", "12"]
    assert "12" not in engine.sent and "1.2 Scope" not in engine.sent and engine.sent.count("Scope") == 1
    assert len(client.calls) == 1
    assert runner._api_call_count >= 2


def test_no_bookmarks_no_request(tm, tmp_path):  # noqa: F811
    engine = Titles()
    _runner, record, _client = _run(tmp_path, [], engine)
    assert Path(record.translated_pdf_path).is_file() and engine.calls == 0


def test_a_failed_request_keeps_the_titles_and_the_file(tm, tmp_path):  # noqa: F811
    engine = Titles()
    with patch.object(engine, "translate_batch", side_effect=RuntimeError("HTTP 500")):
        _runner, record, _client = _run(tmp_path, ["Scope", "Annexes"], engine)
    assert _titles(record.translated_pdf_path) == ["Scope", "Annexes"] and record.bookmark_titles == {}


def test_my_rules_hold_for_titles(tm, tmp_path):  # noqa: F811
    engine = Titles()
    token = activate(_rules())
    try:
        _runner, record, _client = _run(tmp_path, ["ACME Corp", "Scope"], engine)
    finally:
        deactivate(token)
    assert _titles(record.translated_pdf_path) == ["ACME Corp", "范围"]
    assert not any("ACME" in text for text in engine.sent)


def test_continuing_a_task_pays_nothing_again(tm, tmp_path):  # noqa: F811
    _runner, record, _client = _run(tmp_path, ["1.2 Scope", "Annexes"], Titles())
    manifest = next((tmp_path / "app-data").rglob(PDF_MANIFEST_FILENAME))
    assert json.loads(manifest.read_text(encoding="utf-8"))["files"][0]["bookmark_titles"] == record.bookmark_titles
    # 页沿用上次的：标题也沿用
    again = Titles()
    _runner, second, client = _run(tmp_path, [], again, resume=str(manifest.parent), out="again")
    assert (again.calls, len(client.calls)) == (0, 0)
    assert _titles(second.translated_pdf_path) == ["1.2 范围", "附件"]
    # 软件中途退出，没有清单，只有续译记录：付过费的回答照样用
    with patch("core.tm_manager.DB_PATH", tmp_path / "empty.db"):
        from core import tm_manager

        tm_manager.init_db()
        runner, prepared, crashed = _unfinished(tmp_path, record)
        ledger = next((tmp_path / "app-data").rglob(resume_ledger.LEDGER_NAME), None)
        assert ledger is not None
        runner._resume_replay = resume_ledger.load([ledger])
        runner._translate_bookmark_titles([prepared])
    assert crashed.calls == 0 and prepared.record.bookmark_titles == {"1.2 Scope": "1.2 范围", "Annexes": "附件"}


def _unfinished(root: Path, record):
    """页都翻完、书签还没翻的任务。"""
    engine = Titles()
    settings = _pdf_settings("zh")
    runner = PdfImageTranslationRunner(
        [], settings, task_logger_enabled=False,
        page_text_hooks=InplaceHooks(translate=None, ocr_wanted=False, text_service=_service(engine)))
    prepared = SimpleNamespace(record=record, item=SimpleNamespace(path=root / "s.pdf"),
                               translated_pages_dir=root / "pages")
    record.bookmark_titles = {}
    return runner, prepared, engine


def test_a_stopped_task_asks_nothing(tm, tmp_path):  # noqa: F811
    _runner, record, _client = _run(tmp_path, ["Scope"], Titles())
    runner, prepared, engine = _unfinished(tmp_path, record)
    runner._stop_event.set()
    runner._translate_bookmark_titles([prepared])
    assert engine.calls == 0 and record.bookmark_titles == {}


def _drawing(path: Path) -> None:
    _write_pdf(path, [A2, A4], with_text=[True, False], scan=(1,))
    with fitz.open(path) as doc:
        doc.set_toc([[1, "1.2 Plan de toiture", 1], [2, "Annexes", 2]])
        doc.saveIncr()


@pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine")
class TitlesStayTests(Harness):
    """原位替换的页给出标题的译法；双语版、重新装配和更新译文以后还在。"""

    def test_reused_heading_survives(self) -> None:
        runner, prepared, _source_pdf, _out = self._run_mixed_pdf_task(
            task_id="titles", compressed=True, bilingual=True, write_source=_drawing)
        record = prepared.record
        files = [Path(record.translated_pdf_path), Path(record.compressed_pdf_path)]

        def check(annex: str, both: str) -> None:
            for path in files:
                self.assertEqual(_titles(path), ["1.2 屋面平面图", annex])
            self.assertEqual(_titles(record.bilingual_pdf_path), ["1.2 屋面平面图 / Plan de toiture", both])

        check("Annexes", "Annexes")
        record.bookmark_titles["Annexes"] = "附件"   # 模型翻的；单页重新生成以后重新装配
        runner._finalize_file_record(prepared, should_assemble=True)
        check("附件", "附件 / Annexes")
        before = _file_artifact_snapshot(record)   # 重新生成没成功：标题跟着成品一起退回
        record.bookmark_titles = {}
        runner._reuse_heading_titles(prepared)
        self.assertNotIn("Annexes", record.bookmark_titles)
        _restore_file_artifacts(record, before)
        self.assertEqual(record.bookmark_titles["Annexes"], "附件")
        from core.formats.pdf.review_edit import pdf_ledger

        pdf_ledger.save(runner, task_id="titles", state="completed", result=runner.result_patch())
        fkey, row = _find_row(store.load_ledger("titles") or {}, "Mur coupe feu 1 heure")
        store.save_edits("titles", {fkey: {row["key"]: "一小时防火墙"}})
        pdf_rewrite.rewrite("titles")
        check("附件", "附件 / Annexes")


for _name in [name for name in dir(Harness) if name.startswith("test_")]:
    setattr(TitlesStayTests, _name, None)   # 只借用搭任务的方法，别的测试不再跑一遍
del Harness
