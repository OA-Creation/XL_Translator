"""图纸译文只有数字对不上：照样写进图纸、标需复核、列出两边的数（maple 2026-12-24）。按产品的接线，假模型。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from api.task_contracts import TaskOptions
from api.task_manager import TranslationTaskManager
from core.formats.cad.cad_control_codes import cad_number_detail
from core.formats.cad.cad_review import load_review, rewrite_files, save_edits
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.translation_core import resume_ledger
from core.translation_core.drawing_flow import attach_resume_ledger
from engines.base_engine import TranslationEngine
from settings import AppSettings
from tests.test_103_w7_preflight_resume import _minimal_dxf
from tests.test_cad_review import _drawing, _run_task, _text, _texts

THICK, THICK_WRONG = "垫层厚度12.5毫米", "Bedding thickness 125 mm"
WALL, WALL_EN = "外墙做法", "Exterior wall detail"
REASON = "译文中的数字与原文不一致：原文 12.5，译文 125"


@pytest.mark.parametrize(("source", "translation", "detail"), [
    ("厚 12.5", "thickness 125", "原文 12.5，译文 125"),
    ("Dalle 2.5", "板 2,5", ""),
    ("Dalle 20", "板", "原文 20，译文里没有对应的数字"),
    (r"2%%13216@150", r"2%%13216@200", "原文 150，译文 200"),
])
def test_detail(source, translation, detail):
    assert cad_number_detail(source, translation) == detail


class Engine(TranslationEngine):
    engine_name = "openai/test"

    def __init__(self, verdict, thick=THICK_WRONG):
        self.verdict, self.thick, self.asked = verdict, thick, []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.asked += texts
        return {text: WALL_EN if text == WALL else self.thick for text in texts}

    def chat(self, system, user):
        if self.verdict is None:
            return "not json"
        return json.dumps({"results": [
            {"id": item["id"], "verdict": self.verdict, "reason": "意见"} for item in json.loads(user)["items"]
        ]})


@pytest.fixture
def translate(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path / "app")
    monkeypatch.setattr("api.surfaces.cad.probe_status", lambda: {"converter": ""})
    monkeypatch.setattr("core.engine_dispatcher.get_system_prompt", lambda *a, **k: "CAD")
    monkeypatch.setattr("core.strong_retry.strong_retry_for", lambda _settings: None)

    def run(engine, name="run", previous=None, texts=(THICK, WALL)):
        monkeypatch.setattr("core.engine_dispatcher.build_role_engine", lambda *a, **k: engine)
        source = tmp_path / "d.dxf"
        source.write_text(_minimal_dxf(*texts), encoding="utf-8")
        settings = AppSettings()
        runner = TranslationTaskManager(settings_loader=lambda: settings)._build_runner(
            surface="cad", files=[SimpleNamespace(path=source, name=source.name, format="dxf")],
            settings=settings, source_root=tmp_path, options=TaskOptions(), source_lang="zh", key_overrides={},
        )
        pipeline = CadTranslationPipeline(converter=None, translator=runner._translator)
        ledger = tmp_path / f"{name}.jsonl"
        attach_resume_ledger(pipeline, writer=resume_ledger.LedgerWriter(ledger),
                             replay=resume_ledger.load([previous]) if previous else None)
        result = pipeline.translate_file(source, tmp_path / f"{name}.out.dxf", options=CadPipelineOptions(
            source_lang="zh", target_lang="en", display_mode="translation"))
        units = json.loads(result.manifest.read_text(encoding="utf-8"))["units"]
        return result, {unit["source"]: unit for unit in units}, ledger

    return run


def test_reviewer_does_not_answer(translate):
    """复查没答上：以前整句留原文，现在照写并标出来；续译时标记还在。"""
    result, units, ledger = translate(Engine(None))
    assert (units[THICK]["translation"], units[THICK]["status"], units[THICK]["reason"]) == (
        THICK_WRONG, "review", REASON)
    assert units[WALL]["status"] == "translated"
    assert not result.unresolved and result.stats.untranslated == 0
    assert THICK_WRONG in result.output.read_text(encoding="utf-8")
    engine = Engine(None)
    _, again, _ = translate(engine, "again", ledger)
    assert again == units
    assert engine.asked and set(engine.asked) == {THICK}, "没标记的不重新问"


def test_last_draft_names_both_numbers(translate):
    result, units, _ = translate(Engine("not_equivalent"))
    assert units[THICK]["status"] == "review"
    assert units[THICK]["reason"].startswith("复查未通过") and units[THICK]["reason"].endswith(REASON)
    assert len(result.review_drafts) == 1


def test_confirmed_by_the_reviewer_is_not_flagged(translate):
    result, units, _ = translate(Engine("equivalent"))
    assert units[THICK]["status"] == "translated" and not result.quality_review


@pytest.mark.parametrize("answer", ["12.5", "\ufffd 125 mm"], ids=["only_the_number", "garbled"])
def test_other_problems_still_keep_the_source(translate, answer):
    _, units, _ = translate(Engine(None, answer))
    assert (units[THICK]["translation"], units[THICK]["status"]) == ("", "unresolved")


@pytest.mark.parametrize("answer", ["Section 1", "Section 7"], ids=["right_number", "wrong_number"])
def test_lost_control_code_still_keeps_the_source(translate, answer):
    """下划线标记丢了的（还原时会补回去）不只是数字的问题：照旧保留原文。"""
    text = "%%U剖面 1"
    result, units, _ = translate(Engine(None, answer), texts=(text, WALL))
    assert (units[text]["translation"], units[text]["status"]) == ("", "unresolved")
    assert not result.quality_review


def test_control_code_kept_and_wrong_number_is_written(translate):
    text = "%%U剖面 1"
    _, units, _ = translate(Engine(None, "⟦1⟧Section 7"), texts=(text, WALL))
    assert (units[text]["translation"], units[text]["status"]) == ("%%USection 7", "review")
    assert units[text]["reason"].endswith("原文 1，译文 7")


@pytest.mark.parametrize("mode", ["translation", "bilingual", "layered"])
@pytest.mark.parametrize("uncertain", [False, True])
def test_every_output_mode_and_update(tmp_path, monkeypatch, mode, uncertain):
    """仅译文、双语、分图层都写进去；「更新译文」以后标记还在，改过的那句才去掉。"""
    source, wrong, right = "Radier 12.5", "Raft 125", "Raft 12.5"

    def translator(texts, glossary, **_):
        return {} if uncertain else {source: wrong}  # 拿不准语种的只走报语种那一路

    options = CadPipelineOptions(source_lang="auto" if uncertain else "fr", target_lang="en", display_mode=mode)
    if uncertain:
        monkeypatch.setattr("core.formats.cad.cad_task_runner.CadTaskRunner.__init__", _with_language(
            lambda texts, glossary, **_: {source: (wrong, "fr")}))
    batch = _run_task(tmp_path, monkeypatch, drawing=_drawing(*_text("20", source)), translator=translator,
                      options=options)
    [file] = load_review(batch)["files"]
    [row] = file["rows"]
    assert (row["status"], row["translation"], row["reason"]) == ("review", wrong, REASON)
    output = next((tmp_path / "results").rglob(file["output_name"]))
    assert wrong in output.read_text(encoding="utf-8")
    [result] = rewrite_files(batch, [file["key"]], converter=None)
    assert result["ok"] and result["untranslated"] == 0, result
    [row] = load_review(batch)["files"][0]["rows"]
    assert (row["status"], row["translation"], row["reason"]) == ("review", wrong, REASON)
    save_edits(batch, file["key"], {source: right})
    [result] = rewrite_files(batch, [file["key"]], converter=None)
    assert result["ok"], result
    [row] = load_review(batch)["files"][0]["rows"]
    assert (row["status"], row["translation"]) == ("translated", right)
    if mode == "translation":
        assert _texts(output) == [right]


def _with_language(language_translator):
    from core.formats.cad.cad_task_runner import CadTaskRunner

    original = CadTaskRunner.__init__

    def init(self, *args, **kwargs):
        original(self, *args, language_translator=language_translator, **kwargs)

    return init
