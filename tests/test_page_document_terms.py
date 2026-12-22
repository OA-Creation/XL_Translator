"""图纸页定词经过真实的查库、页面钩子和词条引擎；两批都由本地假模型翻译。"""

from __future__ import annotations

import json
import re
from unittest.mock import patch

import pytest

from api.surfaces.pdf import _inplace_hooks
from core import tm_manager
from core.formats.pdf.pdf_image_translation import _with_stop
from core.formats.pdf.pdf_vector.classify import classify_and_translate
from core.internal_switches import PAGE_DOCUMENT_TERMS, env_name
from engines.base_engine import TranslationEngine
from settings import AppSettings
from tests.test_document_terms import _document
from tests.test_page_core_pdf import _row


class DrawingEngine(TranslationEngine):
    engine_name = "test/drawing"

    def __init__(self):
        self.requests = []
        self.batches = []

    def chat(self, system, user):
        reply = json.dumps({"基坑开挖": "excavation", "挖掘机": "pelleteuse"}, ensure_ascii=False)
        self.requests.append((system, user, reply))
        return reply

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        answers = {}
        for text in texts:
            words = re.findall(r"\d+", text)
            if "基坑开挖" in text:
                words.append("excavation" if "基坑开挖 → excavation" in system_prompt else "fouille")
            if "挖掘机" in text:
                words.append("pelle" if "挖掘机 → pelle" in system_prompt else "engin")
            answers[text] = "Article " + " ".join(words)
        self.batches.append((list(texts), system_prompt, answers))
        return answers


def drawing_rows(**kwargs):
    return [_row(i, text + "说明" * 40, **kwargs) for i, text in enumerate(_document())]


@pytest.fixture
def drawing(tmp_path, monkeypatch):
    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()
    monkeypatch.setenv(env_name(PAGE_DOCUMENT_TERMS), "1")
    engine = DrawingEngine()

    def build(smart=True):
        settings = AppSettings(target_lang="fr")
        settings.pdf.target_lang = "fr"
        settings.pdf.smart_context = smart
        settings.tm.auto_save_short_scene = False
        with patch("core.formats.pdf.ocr_engine.resolve_tesseract", return_value=None), \
             patch("core.formats.pdf.ppocr_component.make_reader", return_value=None):
            hooks = _inplace_hooks(settings, ())
        service = hooks.text_service

        def send(texts, *, term_session, prompt, **kwargs):
            wrapped = term_session.wrap(engine)
            result = {}
            for batch in (texts[::2], texts[1::2]):
                if batch:
                    result.update(wrapped.translate_batch(batch, "fr", prompt))
            return result

        monkeypatch.setattr(service, "translate", send)
        monkeypatch.setattr(service, "engine", lambda: engine)
        monkeypatch.setattr("core.document_terms.cleaner_engine_factory", lambda settings: lambda: None)

        def run(rows, *, stopped=False, path="a/plan.pdf", location="plan.pdf 第 1 页", **kwargs):
            return classify_and_translate(
                rows, source_lang="zh", target_lang="fr", memory=hooks.memory,
                translate=_with_stop(hooks.translate, lambda: stopped),
                profile=(lambda _: "施工图") if smart else None,
                memory_file=tmp_path / path, memory_location=location, **kwargs,
            )

        return run

    return engine, build


def test_one_choice_in_both_batches_after_memory_lookup(drawing):
    engine, build = drawing
    tm_manager.insert_manual_entry_detailed("挖掘机", "pelle", "zh-fr")
    tm_manager.insert_manual_entry_detailed("施工现场", "chantier", "zh-fr")
    rows = drawing_rows() + [_row(100, "施工现场")]
    rows += [_row(101 + i, f"Drawing 扫描词条仅在扫描图中出现{i}", origin="ocr", ocr_score=0.99) for i in range(6)]
    summary = build()(rows)
    assert summary["memory_hits"] == 1
    assert len(engine.requests) == 1
    assert "扫描词条" not in engine.requests[0][1]
    assert len(engine.batches) == 2
    for texts, prompt, answers in engine.batches:
        assert "施工现场" not in texts
        assert "基坑开挖 → excavation" in prompt
        assert "挖掘机 → pelle" in prompt and "pelleteuse" not in prompt
        assert any("excavation" in answers[text] for text in texts if "基坑开挖" in text)
    assert all("excavation" in row["translation"] for row in rows if "基坑开挖" in row["source_text"])


@pytest.mark.parametrize("mode", ["off", "plain", "stopped", "ocr", "model_read", "hidden", "uncertain", "short", "unique"])
def test_no_request(drawing, monkeypatch, mode):
    engine, build = drawing
    if mode == "off":
        monkeypatch.setenv(env_name(PAGE_DOCUMENT_TERMS), "0")
    rows = drawing_rows(origin=mode if mode in ("ocr", "model_read") else "native",
                        invisible_text=mode == "hidden", model_read_unsure=mode == "uncertain", ocr_score=0.99)
    if mode == "ocr":
        for row in rows:
            row["source_text"] = "Drawing " + row["source_text"]
    if mode == "short":
        rows = rows[:3]
    if mode == "unique":
        rows = [_row(i, chr(0x4e00 + i) * 100) for i in range(40)]
    build(smart=mode != "plain")(rows, stopped=mode == "stopped")
    assert not engine.requests
    assert engine.batches


def test_one_round_across_retries_but_not_same_named_files_or_other_pages(drawing, monkeypatch):
    engine, build = drawing
    monkeypatch.setattr("core.document_terms._round_chars", lambda: 200)
    run = build()
    run(drawing_rows(display_rotation=90))
    run(drawing_rows(), location="第 1 页")
    assert len(engine.requests) == 1
    run(drawing_rows(), path="b/plan.pdf")
    run(drawing_rows(), location="plan.pdf 第 2 页")
    assert len(engine.requests) == 3


def test_resume_skips_paid_answers_before_mining(drawing, tmp_path):
    from core.translation_core.resume_ledger import LedgerWriter, load

    engine, build = drawing
    ledger = tmp_path / "page.jsonl"
    build()(drawing_rows(), resume_writer=LedgerWriter(ledger))
    assert len(engine.requests) == 1
    engine.requests.clear()
    engine.batches.clear()
    build()(drawing_rows(), resume_replay=load([ledger]))
    assert not engine.requests and not engine.batches
