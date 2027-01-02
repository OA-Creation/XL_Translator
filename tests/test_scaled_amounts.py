"""带「万」「亿」的数请模型核对大小（core.translation_core.amounts，R5.17 / R6.14）。例子都是自编的。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.aligned_quality_steps import ServiceQualitySteps
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.translation_core import rules_drawing, rules_page, rules_task, rules_text
from core.translation_core.amounts import amounts_in, without_amounts
from core.translation_core.rules_qa import self_heal_deterministic_qa
from core.translation_review import AmountReview

RIGHT = {
    "合同价 4.8 万元": "Contract price: RMB 48,000",
    "12.6 万元": "RMB 126,000",
    "Cost 3.5 万元": "RMB 35,000",
}


class Judge:
    """假模型：``RIGHT`` 里的译文算对，其余算不对；``down`` 时请求失败。"""

    engine_name = "fake"

    def __init__(self, *, down: bool = False, fixes: dict[str, str] | None = None) -> None:
        self.down = down
        self.fixes = fixes or {}
        self.chats: list[list[dict]] = []
        self.prompts: list[str] = []

    def chat(self, system: str, user: str) -> str:
        items = json.loads(user)["items"]
        self.chats.append(items)
        if self.down:
            raise RuntimeError("no network")
        return json.dumps({"results": [
            {"id": item["id"], "verdict": "equivalent"} if RIGHT.get(item["source"]) == item["translation"]
            else {"id": item["id"], "verdict": "not_equivalent", "reason": "应为 48,000"}
            for item in items
        ]})

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.prompts.append(system_prompt)
        return {text: self.fixes.get(text, text) for text in texts}


def _heal(engine, pairs, **extra):
    return self_heal_deterministic_qa(
        pairs, target_lang="en", source_lang="zh", engine=engine,
        review_amounts=AmountReview(engine, source_lang="zh", target_lang="en"), **extra,
    )


@pytest.mark.parametrize(("text", "found"), [
    ("合同价 4.8 万元", ["4.8 万"]),
    ("预算 3~5 万元，上限 1亿2000万元", ["3~5 万", "1亿2000万"]),
    ("三万五千元、贰拾万元、几十万元", ["三万五千", "贰拾万", "几十万"]),
    ("1,200 萬元 / 2 億", ["1,200 萬", "2 億"]),
    ("１２.６万元", ["12.6万"]),
    ("千万不要踩踏，以防万一", []),
    ("钢板 25 mm，共 300 元", []),
])
def test_amounts_are_found(text, found):
    assert amounts_in(text) == found


def test_other_numbers_stay_with_the_program():
    assert without_amounts("3 台共 12.6 万元") == "3 台共 …元"


def test_a_right_conversion_is_not_marked_or_translated_again():
    engine = Judge()
    result = _heal(engine, {"12.6 万元": "RMB 126,000", "合同价 4.8 万元": "Contract price: RMB 48,000"})
    assert result.flagged == {} and result.fixed == {} and engine.prompts == []
    assert result.amount_requests == len(engine.chats) == 1  # 两条一起问


def test_a_wrong_conversion_is_translated_again():
    source = "合同价 4.8 万元"
    engine = Judge(fixes=RIGHT)
    result = _heal(engine, {source: "Contract price: RMB 4,800"})
    assert result.fixed == {source: RIGHT[source]} and result.flagged == {}
    assert "应为 48,000" in engine.prompts[0]
    assert result.amount_requests == 2


def test_still_wrong_is_marked():
    source = "合同价 4.8 万元"
    result = _heal(Judge(fixes={source: "Contract price: RMB 480,000"}), {source: "Contract price: RMB 4,800"})
    assert result.fixed == {}
    assert "4.8 万" in result.flagged[source] and "应为 48,000" in result.flagged[source]


def test_no_answer_after_a_wrong_one_is_still_marked():
    source = "合同价 4.8 万元"
    engine = Judge(fixes={source: "Contract price: RMB 4,801"})
    chat = engine.chat

    def once(system, user):
        engine.down = len(engine.chats) >= 1
        return chat(system, user)

    review = AmountReview(engine, source_lang="zh", target_lang="en")
    engine.chat = once
    result = self_heal_deterministic_qa(
        {source: "Contract price: RMB 4,800"}, target_lang="en", engine=engine, review_amounts=review)
    assert result.fixed == {} and source in result.flagged


@pytest.mark.parametrize("engine", [Judge(down=True), SimpleNamespace(translate_batch=lambda *a, **k: {})])
def test_without_an_answer_the_old_check_decides(engine):
    pairs = {"12.6 万元": "RMB 126,000", "合同价 4.8 万元": "Contract price: RMB 4,800"}
    before = self_heal_deterministic_qa(pairs, target_lang="en", max_attempts=0)
    after = _heal(engine, pairs, max_attempts=0)
    assert after.flagged == before.flagged and set(before.flagged) == {"12.6 万元"}


def test_a_right_amount_does_not_excuse_another_number():
    source = "共 3 台，12.6 万元"
    RIGHT[source] = "Total: RMB 126,000"
    try:
        result = _heal(Judge(), {source: RIGHT[source]}, max_attempts=0)
    finally:
        del RIGHT[source]
    assert "3" in result.flagged[source] and "12.6" not in result.flagged[source]


def test_texts_without_an_amount_cost_nothing():
    engine = Judge()
    assert _heal(engine, {"共 300 元": "RMB 300"}).flagged == {} and engine.chats == []


def test_stopped_task_asks_nothing():
    engine = Judge()
    review = AmountReview(engine, source_lang="zh", target_lang="en", should_stop=lambda: True)
    assert review({"12.6 万元": "RMB 126,000"}) == {} and review.requests == 0


# ── 四种走法都接上 ──

WRONG = "合同价 4.8 万元"


def _service(engine):
    return SimpleNamespace(
        engine=lambda: engine, strong_retry=lambda: None,
        amount_review=lambda **options: AmountReview(engine, concurrency=2, **options),
    )


def test_excel_and_word_flow():
    engine = Judge(fixes=RIGHT)
    recorded = {}
    job = SimpleNamespace(
        shell=SimpleNamespace(
            engine=engine, target_lang="en", source_lang="zh",
            amount_review=lambda: AmountReview(engine, source_lang="zh", target_lang="en"),
            stop_event=threading.Event(), log=lambda *_: None, runner=None, kept_out_of_memory=frozenset,
            record_key_info=lambda _job, found: recorded.update(found),
        ),
        translations={WRONG: "Contract price: RMB 4,800", "12.6 万元": "RMB 126,000"},
        hits={}, marks={}, rate_limited=[], prompt="", term_session=SimpleNamespace(key_info_review={}),
    )
    rules_task.deterministic_qa(job)
    assert job.translations == {WRONG: RIGHT[WRONG], "12.6 万元": "RMB 126,000"} and recorded == {}


def test_rate_limited_task_sends_no_check():
    engine = Judge()
    job = SimpleNamespace(
        shell=SimpleNamespace(
            engine=engine, target_lang="en", source_lang="zh",
            amount_review=lambda: AmountReview(engine, source_lang="zh", target_lang="en"),
            stop_event=threading.Event(), log=lambda *_: None, runner=None, kept_out_of_memory=frozenset,
            record_key_info=lambda *_: None,
        ),
        translations={WRONG: "Contract price: RMB 4,800"},
        hits={}, marks={}, rate_limited=[RuntimeError("429")], prompt="",
        term_session=SimpleNamespace(key_info_review={}),
    )
    rules_task.deterministic_qa(job)
    assert engine.chats == []


def test_file_flow():
    engine, calls, reasons = Judge(fixes=RIGHT), [], {}
    job = SimpleNamespace(
        shell=SimpleNamespace(
            service=_service(engine), target_lang="en", source_lang="zh", stop_event=threading.Event(),
            log=lambda *_: None, add_api_calls=calls.append,
        ),
        name="a.pptx", texts=[WRONG, "12.6 万元"], prompt="", reasons={}, review_accepted={}, review_drafts={},
        translations={WRONG: "Contract price: RMB 4,800", "12.6 万元": "RMB 126,000"},
        origins={WRONG: "model", "12.6 万元": "model"}, add_reason=reasons.__setitem__,
    )
    rules_text.deterministic_qa(job)
    assert job.translations[WRONG] == RIGHT[WRONG] and reasons == {}
    assert calls == [3]  # 一次核对、一次重译、一次再核对


def test_page_flow_through_the_real_hooks(monkeypatch):
    from api.surfaces import pdf as surface
    from core.formats.pdf.pdf_image_translation import _with_stop
    from core.text_translation_service import TextTranslationService
    from settings import AppSettings

    engine = Judge()
    monkeypatch.setattr(TextTranslationService, "engine", lambda _self: engine)
    hooks = surface._inplace_hooks(AppSettings(), ())
    rows = [{"decision": "write", "decision_reason": "model_translation", "model_input": source,
             "source_text": source, "translation": value}
            for source, value in {"12.6 万元": "RMB 126,000", WRONG: "Contract price: RMB 4,800"}.items()]
    send = _with_stop(hooks.translate, lambda: False)

    def translate(texts, prompt, **_extra):
        return {text: RIGHT[text] for text in texts}

    translate.amount_review = send.amount_review
    job = SimpleNamespace(
        to_model=rows, same_numbers=None, translate=translate, target_lang="en", source_lang="zh",
        strong_retry=None, prompt="", log=None, fmt=SimpleNamespace(clean_text=str, norm_text=str),
    )
    rules_page.deterministic_qa(job)
    assert [row["translation"] for row in rows] == ["RMB 126,000", RIGHT[WRONG]]
    assert {row["decision"] for row in rows} == {"write"}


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
        model_texts=[source, "12.6 万元"], checked_texts=[source, "12.6 万元"],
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
