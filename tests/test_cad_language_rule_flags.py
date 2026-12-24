"""CAD 请模型同时报语种的那条路：「我的规则」的复查结果和普通翻译一样标注（按产品的接线，假模型）。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from api.task_contracts import TaskOptions
from api.task_manager import TranslationTaskManager
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.translation_core import resume_ledger
from core.translation_core.drawing_flow import attach_resume_ledger
from core.user_rules.model import KIND_CHECK, MODE_CONTAINS, Match, Pack, Rule
from core.user_rules.session import RuleSession, activate, deactivate
from engines.base_engine import TranslationEngine, TranslationLanguageResult
from settings import AppSettings
from tests.test_103_w7_preflight_resume import _minimal_dxf

#: 程序判断不了语种，走「请模型同时报语种」那条路。
SOURCE = "Radier 25"
#: 不符合下面那条「核对」规则（译文里要有 ``Raft``）。
BAD = "Slab 25"
#: 同样不符合规则，数字还和原文对不上。
WRONG_NUMBER = "Slab 30"


class Engine(TranslationEngine):
    engine_name = "openai/test"

    def __init__(self, verdict, answer):
        self.verdict = verdict  # 复查意见；None：复查没答上
        self.answer = answer

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: self.answer for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        return [TranslationLanguageResult(text, self.answer, "fr", target_lang) for text in texts]

    def chat(self, system, user):
        if self.verdict is None:
            return "not json"
        return json.dumps({"results": [
            {"id": item["id"], "verdict": self.verdict, "reason": "意见"} for item in json.loads(user)["items"]
        ]})


@pytest.fixture
def translate(tmp_path, monkeypatch, request):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path / "app")
    monkeypatch.setattr("api.surfaces.cad.probe_status", lambda: {"converter": ""})
    monkeypatch.setattr("core.engine_dispatcher.get_system_prompt", lambda *a, **k: "CAD")
    monkeypatch.setattr("core.strong_retry.strong_retry_for", lambda _settings: None)
    rule = Rule(
        name="raft", kind=KIND_CHECK,
        match=Match(MODE_CONTAINS, "Radier"), expect=Match(MODE_CONTAINS, "Raft"),
    )
    token = activate(RuleSession.build([Pack(name="包", rules=[rule])], target_lang="en", surface="cad", preset=""))
    request.addfinalizer(lambda: deactivate(token))

    def run(verdict, answer=BAD):
        engine = Engine(verdict, answer)
        monkeypatch.setattr("core.engine_dispatcher.build_role_engine", lambda *a, **k: engine)
        source = tmp_path / "d.dxf"
        source.write_text(_minimal_dxf(SOURCE), encoding="utf-8")
        settings = AppSettings()
        runner = TranslationTaskManager(settings_loader=lambda: settings)._build_runner(
            surface="cad", files=[SimpleNamespace(path=source, name=source.name, format="dxf")],
            settings=settings, source_root=tmp_path, options=TaskOptions(), source_lang="auto", key_overrides={},
        )
        pipeline = CadTranslationPipeline(
            converter=None, translator=runner._translator, language_translator=runner._language_translator
        )
        # 产品里总带着续译记账：标记要能穿过它那一层。
        attach_resume_ledger(pipeline, writer=resume_ledger.LedgerWriter(tmp_path / "ledger.jsonl"), replay=None)
        result = pipeline.translate_file(
            source, tmp_path / "out.dxf",
            options=CadPipelineOptions(source_lang="auto", target_lang="en", display_mode="translation"),
        )
        unit = json.loads(result.manifest.read_text(encoding="utf-8"))["units"][0]
        return result, unit

    return run


def test_draft_is_written_and_flagged(translate):
    result, unit = translate("not_equivalent")
    assert (unit["translation"], unit["status"]) == (BAD, "review")
    assert [(item["source"], item["translation"]) for item in result.review_drafts] == [(SOURCE, BAD)]


def test_accepted_after_review_is_listed(translate):
    result, unit = translate("equivalent")
    assert (unit["translation"], unit["status"]) == (BAD, "translated")
    assert [item["source"] for item in result.review_accepted] == [SOURCE]
    assert not result.review_drafts


def test_rejected_is_reported_unresolved(translate):
    result, unit = translate(None)
    assert (unit["translation"], unit["status"]) == ("", "unresolved")
    assert [item["source"] for item in result.unresolved] == [SOURCE]


DETAIL = "译文中的数字与原文不一致：原文 25，译文 30"


@pytest.mark.parametrize("verdict", ["not_equivalent", "equivalent"], ids=["draft", "accepted"])
def test_wrong_number_is_written_and_names_both_numbers(translate, verdict):
    """数字对不上的照样写进图纸，标需复核，列出两边的数（maple 2026-12-24）。"""
    result, unit = translate(verdict, WRONG_NUMBER)
    assert (unit["translation"], unit["status"]) == (WRONG_NUMBER, "review")
    assert unit["reason"].endswith(DETAIL)
    assert not result.review_accepted and not result.unresolved
    assert bool(result.review_drafts) == (verdict == "not_equivalent")
    assert WRONG_NUMBER in result.output.read_text(encoding="utf-8")


def test_wrong_number_without_a_review_answer(translate):
    """复查没答上、又不符合「我的规则」：不只是数字的问题，照旧保留原文。"""
    _result, unit = translate(None, WRONG_NUMBER)
    assert (unit["translation"], unit["status"]) == ("", "unresolved")
