"""程序说缺了工程单位的，先请模型看是不是真丢（core.translation_core.kept_units）。例子都是自编的。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.translation_core import rules_drawing
from core.translation_core.qa_checks import CODE_UNIT_CONVERSION
from core.translation_core.rules_qa import self_heal_deterministic_qa
from core.translation_review import AmountReview

SOURCE = "钢板厚度5mm"
GLUED = "Steel plate thickness 5mm"
LOST = "Steel plate thickness 5"


class Judge:
    """假模型：``lost`` 是 {译文: 丢了单位的数}，别的都算单位还在；``answers`` 用完以后请求失败。"""

    engine_name = "fake"

    def __init__(self, lost=None, fixes=(), answers=99, verdict="equivalent"):
        self.lost, self.fixes, self.answers, self.verdict = lost or {}, list(fixes), answers, verdict
        self.chats: list[list[dict]] = []
        self.prompts: list[str] = []

    def chat(self, system, user):
        items = json.loads(user)["items"]
        self.chats.append(items)
        if len(self.chats) > self.answers:
            raise RuntimeError("no network")
        return json.dumps({"results": [
            {"id": item["id"], "verdict": "not_equivalent", "reason": "unit dropped",
             "problems": [{"type": "数字", "source": self.lost[item["translation"]], "suggestion": ""}]}
            if item["translation"] in self.lost else {"id": item["id"], "verdict": self.verdict}
            for item in items
        ]})

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.prompts.append(system_prompt)
        return {text: self.fixes.pop(0) for text in texts}


def _review(engine, **extra):
    return AmountReview(engine, source_lang="zh", target_lang="en", **extra)


def _heal(engine, pairs, **extra):
    return self_heal_deterministic_qa(
        pairs, target_lang="en", source_lang="zh", engine=engine, review_amounts=_review(engine), **extra)


@pytest.mark.parametrize(("source", "translation"), [
    (SOURCE, GLUED),
    ("荷载10kN", "Load 10kN"),
    (SOURCE, "Толщина листа 5 мм"),
])
def test_a_kept_unit_is_not_marked_or_translated_again(source, translation):
    engine = Judge()
    result = _heal(engine, {source: translation})
    assert (result.flagged, result.fixed, engine.prompts) == ({}, {}, [])
    assert result.amount_requests == len(engine.chats) == 1


def test_all_doubtful_texts_go_in_one_request_and_clean_ones_cost_nothing():
    engine = Judge()
    _heal(engine, {SOURCE: GLUED, "荷载10kN": "Load 10kN", "管径 20 mm": "Pipe 20 mm", "共 3 台": "3 units"})
    assert [[item["source"] for item in items] for items in engine.chats] == [[SOURCE, "荷载10kN"]]
    clean = Judge()
    _heal(clean, {"管径 20 mm": "Pipe 20 mm"})
    assert clean.chats == []


def test_a_lost_unit_is_translated_again_and_asked_again():
    engine = Judge({LOST: "5mm"}, fixes=[GLUED])
    result = _heal(engine, {SOURCE: LOST})
    assert result.fixed == {SOURCE: GLUED} and result.flagged == {}
    assert "unit dropped" in engine.prompts[0] and result.amount_requests == 2


def test_a_unit_still_lost_is_marked_as_before():
    engine = Judge({LOST: "5mm"}, fixes=[LOST, LOST])
    result = _heal(engine, {SOURCE: LOST})
    assert result.fixed == {} and result.flagged == {SOURCE: "译文缺失工程物理单位：5mm"}


@pytest.mark.parametrize(("source", "translation", "lost"), [
    ("板厚5mm，面积3 m²", "Plate 5mm, area 3", "3 m²"),
    ("板厚5mm，长3m", "Plate 5mm, length 3", "3m"),
    ("板厚5mm，温度20℃", "Plate 5mm, temperature 20", "20℃"),
])
def test_a_glued_unit_does_not_excuse_another_lost_one(source, translation, lost):
    engine = Judge({translation: lost})
    result = _heal(engine, {source: translation}, max_attempts=0)
    assert lost in engine.chats[0][0]["rule_finding"]
    assert result.flagged == {source: f"译文缺失工程物理单位：{lost}"}


def test_an_answer_the_program_accepts_is_still_asked_after_a_loss():
    source = "板厚5mm，面积3 m²"
    first, second = "Plate 5mm, area 3", "Plate 5 mm, area 3"  # 第二稿程序查不出来
    result = _heal(Judge({first: "3 m²", second: "3 m²"}, fixes=[second, second]), {source: first})
    assert result.fixed == {} and "3 m²" in result.flagged[source]


def test_no_answer_after_a_loss_is_still_marked():
    source = "板厚5mm，面积3 m²"
    engine = Judge({"Plate 5mm, area 3": "3 m²"}, fixes=["Plate 5 mm, area 3"] * 2, answers=1)
    result = _heal(engine, {source: "Plate 5mm, area 3"})
    assert result.fixed == {} and source in result.flagged


@pytest.mark.parametrize("engine", [
    Judge(answers=0), Judge(verdict="uncertain"), SimpleNamespace(translate_batch=lambda *a, **k: {})])
def test_without_an_answer_the_old_check_decides(engine):
    before = self_heal_deterministic_qa({SOURCE: GLUED}, target_lang="en", max_attempts=0)
    after = _heal(engine, {SOURCE: GLUED}, max_attempts=0)
    assert after.flagged == before.flagged == {SOURCE: "译文缺失工程物理单位：5 mm"}


def test_other_faults_and_imperial_units_stay_with_the_program():
    engine = Judge()
    result = _heal(engine, {"钢板（厚5mm": "x", "（钢板）厚5mm": "(Steel plate 5mm", SOURCE: "Plate 0.2 inches"}, max_attempts=0)
    assert "括号" in result.flagged["（钢板）厚5mm"] and "缺失" not in result.flagged["（钢板）厚5mm"]
    assert "英制" in result.flagged[SOURCE]
    assert SOURCE not in [item["source"] for items in engine.chats for item in items]


def test_an_amount_and_a_unit_in_one_text():
    source = "单价 4.8 万元，板厚5mm"
    engine = Judge()
    assert _heal(engine, {source: "Unit price RMB 48,000, plate 5mm"}).flagged == {}
    assert len(engine.chats) == 2 and engine.chats[1][0]["rule_finding"] == "5mm"


@pytest.mark.parametrize(("engine", "marked"), [
    (Judge({"Plate 5": r"5mm"}), {"lost"}),
    (Judge({"Plate 5": r"5mm"}, answers=0), {"lost", "glued"}),
    (None, {"lost", "glued"}),
])
def test_drawing_flow(engine, marked):
    from core.aligned_quality_steps import ServiceQualitySteps
    from core.formats.cad.cad_translation import CadTranslationPipeline

    texts = {"glued": r"\H2.5;" + SOURCE, "lost": "板厚5mm"}
    steps = ServiceQualitySteps(SimpleNamespace(
        amount_review=lambda **options: AmountReview(engine, **options))) if engine else None
    job = SimpleNamespace(
        shell=SimpleNamespace(quality_steps=steps, trust_translations=False, stop_requested=None,
                              _strip_controls=CadTranslationPipeline._strip_controls),
        options=SimpleNamespace(source_lang="zh", target_lang="en"), source=Path("plan.dxf"),
        checked_texts=list(texts.values()), translations={texts["glued"]: GLUED, texts["lost"]: "Plate 5"},
        quality_review={}, review_drafts={}, invalid_reasons={}, amounts_right=set(),
    )
    rules_drawing.deterministic_qa(job)
    assert set(job.quality_review) == {texts[name] for name in marked}
    assert {kind for kind, _detail in job.quality_review.values()} == {"deterministic_qa"}


def test_the_reported_code_is_unchanged():
    result = _heal(Judge({LOST: "5mm"}), {SOURCE: LOST}, max_attempts=0)
    assert [issue.code for issue in result.flagged_issues[SOURCE]] == [CODE_UNIT_CONVERSION]


def test_a_loss_first_seen_while_retrying_is_remembered():
    source, lost = "板厚5mm，面积3 m²", {"Plate 5mm, area 3": "3 m²", "Plate 5 mm, area 3": "3 m²"}
    engine = Judge(lost, fixes=["Plate 5mm, area 3", "Plate 5 mm, area 3"])
    chat = engine.chat

    def first_unsure(system, user):
        engine.lost, engine.verdict = (lost, "equivalent") if engine.chats else ({}, "uncertain")
        return chat(system, user)

    engine.chat = first_unsure
    result = _heal(engine, {source: "Plate 5mm, area 3"})
    assert len(engine.chats) == 3 and result.fixed == {} and "3 m²" in result.flagged[source]


def test_the_latest_answer_counts_when_the_next_one_is_missing():
    source = "（钢板）厚5mm"
    first, second = "(Steel plate) 5", "(Steel plate 5 mm"
    engine = Judge({first: "5mm"}, fixes=[second, "(Steel plate) 5 mm"], answers=2)
    result = _heal(engine, {source: first})
    assert result.fixed == {source: "(Steel plate) 5 mm"} and result.flagged == {}
