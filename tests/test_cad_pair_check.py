"""CAD 已有译文三层识别的第 2 层（core.cad_pair_check）：规则拿不准的成对问「统一与复核」的模型。

maple 2026-12-14「按三层方案」：规则先判；拿不准的（整段对照、只对上前几条的编号块、紧贴着但数字或长度
对不上的一对）批量问模型「B 里是不是已有 A 的译文」；看图只做兜底。模型答不上的按规则那层办。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.aligned_quality_steps import ServiceQualitySteps
from core.formats.cad.cad_layout_units import ExistingTranslation
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationStats
from core.translation_core.drawing_flow import DrawingCoreFlow
from core.translation_core.drawing_job import DrawingJob
from engines.base_engine import get_target_lang_name
from core.formats.cad.cad_pair_check import (
    MAX_CANDIDATE_CHARS,
    PairCheck,
    PairCheckResult,
    apply_model_check,
    build_request,
    check_pairs,
    parse_answer,
)

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("cad_layout_bench_pairs", ROOT / "agent" / "testing" / "cad_layout_bench.py")
assert _SPEC is not None and _SPEC.loader is not None
bench = importlib.util.module_from_spec(_SPEC)
sys.modules["cad_layout_bench_pairs"] = bench
_SPEC.loader.exec_module(bench)

SAMPLE = "tests/fixtures/cad/layout_bench/existing_pairs_unsure.dxf"


def test_request_lists_each_candidate_once_and_cuts_long_ones():
    block = "Pannes Z\nLisses C\nContreventements"
    long_text = "x" * (MAX_CANDIDATE_CHARS + 50)
    checks = [
        PairCheck("a", "檩条", block, "review"),
        PairCheck("b", "墙梁", block, "review"),
        PairCheck("c", "说明", long_text, "review"),
    ]
    system, user = build_request(checks, source_lang="zh", target_lang="fr")
    assert get_target_lang_name("fr") in system and "JSON" in system
    assert user.count("Pannes Z") == 1  # 一段外文只发一次
    assert '1. A: "檩条" -> C1' in user and '2. A: "墙梁" -> C1' in user and '3. A: "说明" -> C2' in user
    assert long_text not in user and "x" * MAX_CANDIDATE_CHARS + " …" in user


def test_answer_parsing_accepts_fences_and_booleans_and_skips_unknown_items():
    raw = '```json\n{"1": "yes", "2": "No", "3": true, "9": "yes", "x": "no", "4": "maybe"}\n```'
    assert parse_answer(raw, 4) == {0: True, 1: False, 2: True}
    with pytest.raises(ValueError):
        parse_answer("I think they match.", 2)


def test_pairs_go_in_batches_and_a_failed_batch_keeps_the_rule_result():
    checks = [PairCheck(str(i), f"原文{i}", f"Texte {i}", "review") for i in range(5)]
    sent: list[str] = []

    def send(_system: str, user: str) -> str:
        sent.append(user)
        if len(sent) == 2:
            raise TimeoutError("timeout")
        count = user.split("Items:", 1)[1].strip().count("\n") + 1
        return json.dumps({str(n): "yes" if n % 2 else "no" for n in range(1, count + 1)})

    result = check_pairs(checks, send, source_lang="zh", target_lang="fr", batch=2)
    assert result.requests == 3 and result.failed_requests == 1 and result.asked == 5
    assert result.confirmed == {"0", "4"} and result.rejected == {"1"}  # 第二批（2、3）没答上：两边都不在
    assert result.sent_chars == sum(len(u) for u in sent) + 3 * len(build_request(checks[:1], source_lang="zh", target_lang="fr")[0])

    stopped = check_pairs(checks, send, source_lang="zh", target_lang="fr", batch=2, should_stop=lambda: True)
    assert stopped.requests == 0


def test_model_answers_change_only_the_unsure_ones():
    existing = {
        "sure": ExistingTranslation("sure", "壁柱", "Poteau mural", True),
        "block_yes": ExistingTranslation("block_yes", "檩条", "Pannes Z\nLisses C", False),
        "block_no": ExistingTranslation("block_no", "屋面板", "Peinture anticorrosion", False),
        "block_silent": ExistingTranslation("block_silent", "墙面板", "Peinture anticorrosion", False),
    }
    unsure = [
        ExistingTranslation("near_yes", "钢材 Q345B", "Acier S355", False),
        ExistingTranslation("near_no", "详图 1", "Voir note 3", False),
    ]
    asked: list[PairCheck] = []

    def judge(checks, *, source_lang, target_lang, should_stop):
        asked.extend(checks)
        return PairCheckResult(confirmed={"block_yes", "near_yes", "sure"}, rejected={"block_no", "near_no"})

    updated, result = apply_model_check(existing, unsure, judge, source_lang="zh", target_lang="fr")
    assert result is not None
    assert {c.unit_id for c in asked} == {"block_yes", "block_no", "block_silent", "near_yes", "near_no"}
    assert {c.kind for c in asked if c.unit_id.startswith("near")} == {"near"}
    assert set(updated) == {"sure", "block_yes", "block_silent", "near_yes"}  # 「不是」的拿回去翻
    assert updated["block_yes"].confident and updated["near_yes"].confident  # 不再列复核
    assert not updated["block_silent"].confident  # 没答上：照旧跳过、列复核

    assert apply_model_check(existing, unsure, None, source_lang="zh", target_lang="fr") == (existing, None)
    no_model = apply_model_check(existing, unsure, lambda *_a, **_k: None, source_lang="zh", target_lang="fr")
    assert no_model == (existing, None)


class _Engine:
    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str]] = []

    def chat(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        return self.answer


class _Service:
    settings = None

    def __init__(self, engine: object | None) -> None:
        self._engine_obj = engine

    def engine(self) -> object | None:
        return self._engine_obj


def _selection_job(
    steps: object | None,
    checks: list[PairCheck],
    *,
    display_mode: str = "source_first",
    source_lang: str = "zh",
    target_lang: str = "fr",
) -> tuple[DrawingJob, list[tuple]]:
    emitted: list[tuple] = []
    shell = SimpleNamespace(
        quality_steps=steps,
        stop_requested=None,
        profile_requester=None,
        _emit=lambda *args, **kwargs: emitted.append((args, kwargs)),
    )
    job = DrawingJob(
        shell=shell,
        source=Path("sample.dxf"),
        options=CadPipelineOptions(source_lang=source_lang, target_lang=target_lang, display_mode=display_mode),
        records=[],
        units=[],
        candidates=[],
        texts=[],
        uncertain_texts=set(),
        glossary={},
        stats=CadTranslationStats(),
        timings={},
        started_at=0.0,
        pair_checks=checks,
    )
    return job, emitted


def test_service_step_asks_the_translation_model_when_no_review_model_is_set(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "1")
    engine = _Engine('{"1": "yes"}')
    steps = ServiceQualitySteps(_Service(engine))
    assert not hasattr(steps, "judge_translation_pairs")
    job, emitted = _selection_job(steps, [PairCheck("u", "钢材 Q345B", "Acier S355", "near")])
    DrawingCoreFlow().select(job)
    result = job.pair_check_result
    assert result is not None and result.confirmed == {"u"} and result.answered_by == "translation"
    assert len(engine.calls) == 1 and len(emitted) == 1

    no_chat_job, no_chat_emitted = _selection_job(
        ServiceQualitySteps(_Service(object())), [PairCheck("u", "a", "b", "near")],
    )
    DrawingCoreFlow().select(no_chat_job)
    assert no_chat_job.pair_check_result is None and not no_chat_emitted  # 引擎不能对话：按规则那层办


def test_service_step_prefers_the_review_model(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "1")
    review = _Engine('{"1": "no"}')
    fallback = _Engine('{"1": "yes"}')
    monkeypatch.setattr("core.document_terms.cleaner_engine_factory", lambda _settings: (lambda: review))
    service = _Service(fallback)
    service.settings = object()
    job, _ = _selection_job(ServiceQualitySteps(service), [PairCheck("u", "详图 1", "Voir note 3", "near")])
    DrawingCoreFlow().select(job)
    result = job.pair_check_result
    assert result is not None and result.rejected == {"u"} and result.answered_by == "cleaner"
    assert len(review.calls) == 1 and not fallback.calls


def test_core_select_skips_when_switch_off_or_not_bilingual(monkeypatch):
    engine = _Engine('{"1": "yes"}')
    steps = ServiceQualitySteps(_Service(engine))
    checks = [PairCheck("u", "钢材 Q345B", "Acier S355", "near")]

    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "0")
    off_job, _ = _selection_job(steps, checks, display_mode="source_first")
    DrawingCoreFlow().select(off_job)
    assert off_job.pair_check_result is None and not engine.calls

    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "1")
    for mode in ("translation", "layered"):
        non_bilingual_job, _ = _selection_job(steps, checks, display_mode=mode)
        DrawingCoreFlow().select(non_bilingual_job)
        assert non_bilingual_job.pair_check_result is None and not engine.calls


@pytest.fixture
def layout_on(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "1")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_TARGET_LANGUAGE_CHECK", "1")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "1")


def _translated_sources(tmp_path: Path, judge: object | None) -> tuple[list[str], dict]:
    out = tmp_path / ("judge" if judge else "rules") / "out.dxf"
    out.parent.mkdir()
    bench.translate_with_fake_model(ROOT / SAMPLE, out, source_lang="zh", target_lang="fr", judge=judge)
    report = json.loads(Path(f"{out}.report.json").read_text(encoding="utf-8"))
    return [unit["source"] for unit in report["units"]], report


def test_model_check_on_the_sample_drawing(tmp_path, layout_on):
    """规则只看位置和数字：钢号换成欧标写法的真译文又翻一遍，一列中文旁边讲油漆的法文却被当成译文跳过。"""
    rules, _ = _translated_sources(tmp_path, None)
    assert {"钢材 Q345B", "混凝土 C30", "屋面坡度 5%", "详图 1"} <= set(rules)
    assert not any("屋面板" in text for text in rules)

    truth = {item["source"]: item["translation"]
             for item in json.loads((ROOT / SAMPLE).with_suffix(".pairs.json").read_text(encoding="utf-8"))}
    model, report = _translated_sources(tmp_path, bench.FakePairJudge(truth))
    assert not {"钢材 Q345B", "混凝土 C30", "屋面坡度 5%"} & set(model)  # 模型认出是译文：跳过
    assert "详图 1" in model  # 下面是「Voir note 3」，不是译文：照翻
    assert any("屋面板" in text for text in model)  # 旁边那段讲油漆：拿回来翻
    check = report["existing_translation_model_check"]
    assert check["asked"] == 10 and check["requests"] == 1 and check["confirmed"] == 6 and check["rejected"] == 4
    assert report["existing_translation_review"] == []
    assert set(report["existing_translation_skipped"]) == {
        "钢材 Q345B", "混凝土 C30", "屋面坡度 5%", "檩条", "墙梁", "支撑",
    }


def test_switch_off_asks_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "0")
    judge = bench.FakePairJudge({})
    calls: list[object] = []
    original = judge.judge_translation_pairs

    def spy(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    judge.judge_translation_pairs = spy  # type: ignore[method-assign]
    _, report = _translated_sources(tmp_path, judge)
    assert not calls and report["existing_translation_model_check"] is None
