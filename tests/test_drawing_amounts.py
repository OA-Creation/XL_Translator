"""图纸里带「万」「亿」的数请模型核对大小（R6.14）。例子都是自编的。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.aligned_quality_steps import ServiceQualitySteps
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.translation_core import rules_drawing
from core.translation_core.drawing_job import DrawingJob
from tests.test_scaled_amounts import RIGHT, WRONG, Judge, _service


@pytest.mark.parametrize("fixed", [True, False])
def test_drawing_flow(fixed):
    engine = Judge()
    source, hints = r"\H2.5;" + WRONG, []

    def retranslate(_job, texts, *, extra_context, amounts_checked_later):
        hints.append(extra_context)
        return {text: RIGHT[WRONG] if fixed else "RMB 480" for text in texts}

    job = SimpleNamespace(
        shell=SimpleNamespace(
            quality_steps=ServiceQualitySteps(_service(engine)), trust_translations=False, stop_requested=None,
            _check_stop=lambda: None, _emit=lambda *_a, **_k: None, _drawing_retranslate=retranslate,
            _strip_controls=CadTranslationPipeline._strip_controls,
        ),
        options=SimpleNamespace(source_lang="zh", target_lang="en"), source=Path("plan.dxf"),
        model_texts=[source, "12.6 万元"], checked_texts=[source, "12.6 万元"], texts=[], number_review=set(),
        translations={source: "Contract price: RMB 4,800", "12.6 万元": "RMB 126,000"},
        quality_review={}, review_accepted={}, review_drafts={}, invalid_reasons={}, amounts_right=set(),
    )
    rules_drawing.check_amounts(job)
    rules_drawing.deterministic_qa(job)  # 「12.6 万元」开头的 12.6 以前被当成条款号
    assert "应为 48,000" in hints[0]
    if fixed:
        assert job.translations[source] == RIGHT[WRONG] and job.quality_review == {}
    else:
        assert job.translations[source] == "Contract price: RMB 4,800"
        assert set(job.quality_review) == {source} and job.quality_review[source][0] == "number"


@pytest.mark.parametrize("answer, kept", [
    ("Investment: 320 million yuan in 3 phases", True),  # 图纸的数字检查不认 million，交给模型核对
    ("Investment: 320 million yuan in 4 phases", False),  # 别的数字照旧由程序查
])
def test_drawing_retranslation_written_with_million_is_kept(answer, kept):
    source = "投资 3.2 亿元，分 3 期"
    pipeline = CadTranslationPipeline(converter=None, translator=lambda texts, _glossary, **_kwargs: {text: answer for text in texts})
    job = SimpleNamespace(
        translations={source: "Investment: 3.2 million yuan in 3 phases"}, glossary={}, texts=[source], sent=0,
        translate_seconds=0.0, options=CadPipelineOptions(source_lang="zh", target_lang="en"),
    )
    pipeline._freeze_batch = lambda texts, _job: (texts, {}, "", None)
    fixed = pipeline._drawing_retranslate(job, [source], extra_context="", amounts_checked_later=True)
    assert fixed == ({source: answer} if kept else {})
    assert pipeline._drawing_retranslate(job, [source], extra_context="") == {}


@pytest.mark.parametrize("value, asked_right, marked", [
    ("Investment: 320 million yuan in 3 phases", None, True),  # 没问成：照旧标
    ("Investment: 320 million yuan in 3 phases", True, False),  # 换算对：收下译文时标的那一处取消
    ("Investment: 320 million yuan in 4 phases", True, True),  # 期数错了：照旧标
    ("Investment: 32 million yuan in 3 phases", False, True),  # 金额错了，重译也没改对
])
def test_a_drawing_number_mark_is_lifted_when_the_amount_is_right(monkeypatch, value, asked_right, marked):
    source = "投资 3.2 亿元，分 3 期"
    if asked_right:
        monkeypatch.setitem(RIGHT, source, value)
    pipeline = CadTranslationPipeline(converter=None, translator=lambda texts, _glossary, **_kwargs: dict.fromkeys(texts, value))
    pipeline.quality_steps = ServiceQualitySteps(_service(Judge(down=asked_right is None)))
    pipeline._freeze_batch = lambda texts, _job: (texts, {}, "", None)
    options = CadPipelineOptions(source_lang="zh", target_lang="en")
    job = DrawingJob(
        shell=pipeline, source=Path("plan.dxf"), options=options, records=[], units=[], candidates=[], texts=[source],
        uncertain_texts=set(), glossary={}, stats=SimpleNamespace(), timings={}, started_at=0.0)
    job.plain, job.remaining, job.raw_results = [source], [source], {source: value}
    pipeline._drawing_receive(job)
    assert job.number_review == {source}  # 图纸自己的数字检查不认 million
    pipeline._drawing_quality_scope(job)
    rules_drawing.check_amounts(job)
    rules_drawing.deterministic_qa(job)
    assert job.translations[source] == value
    assert (set(job.quality_review), job.number_review) == (({source}, {source}) if marked else (set(), set()))
