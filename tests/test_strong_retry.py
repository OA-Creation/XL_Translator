"""最后一轮重译换更强的模型（细则第十一节 Q4，core.strong_retry）。"""

from __future__ import annotations

import threading

import pytest

from core.context_pack import ContextEngine
from core.engine_dispatcher import TranslationBatchRunStats, translate_texts
from core.strong_retry import StrongRetry, is_final_round, rewrap, strong_retry_for
from core.term_engine import TermAwareEngine, TermIndex
from core.translation_review import OUTCOME_FIXED, OUTCOME_REJECTED, RuleFailure, review_and_repair
from core.word_inline_marks import InlineMarkEngine
from tests.test_translation_review import ReviewEngine

class StrongEngine:
    """假的「清洗模型」：翻译时按 ``answer`` 回答，记下收到的提示词。"""

    engine_name = "openai/fake-strong"

    def __init__(self, answer="Three floors in total", *, error=None):
        self.answer = answer
        self.error = error
        self.prompts: list[str] = []
        self.lock = threading.Lock()

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        with self.lock:
            self.prompts.append(system_prompt)
        if self.error is not None:
            raise self.error
        return {text: self.answer for text in texts} if self.answer else {}

    def chat(self, system, user):  # pragma: no cover - 最后一轮只翻译，不复查
        raise AssertionError("强模型不该被拿去复查")


def _strong(engine) -> StrongRetry:
    return StrongRetry(lambda: engine, model="fake-strong")


# ── 哪一轮换 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("round_no", "max_rounds", "expected"),
    [(1, 1, False), (1, 3, False), (2, 3, False), (3, 3, True), (2, 2, True), (1, 0, False)],
)
def test_only_the_last_of_at_least_two_rounds_switches(round_no, max_rounds, expected):
    assert is_final_round(round_no, max_rounds) is expected


# ── 包装原样套到新模型外面 ───────────────────────────────────────────────────


def test_rewrap_keeps_every_wrapper_and_shares_its_state():
    base = ReviewEngine()
    marks = InlineMarkEngine(base, {"门": "⟦1⟧门⟦/1⟧"})
    terms = TermAwareEngine(marks, TermIndex(()), target_lang="en")
    outer = ContextEngine(terms, pack=object())  # type: ignore[arg-type]
    strong = StrongEngine()

    clone = rewrap(outer, strong)

    assert isinstance(clone, ContextEngine) and clone is not outer
    assert clone.pack is outer.pack
    assert isinstance(clone.inner, TermAwareEngine) and clone.inner is not terms
    assert clone.inner.stats is terms.stats
    assert isinstance(clone.inner.inner, InlineMarkEngine)
    assert clone.inner.inner.marked_translations is marks.marked_translations
    assert clone.inner.inner.inner is strong
    # 原来那条链一点没动
    assert outer.inner is terms and terms.inner is marks and marks.inner is base


def test_rewrap_of_a_plain_engine_is_the_new_engine():
    strong = StrongEngine()
    assert rewrap(ReviewEngine(), strong) is strong


def test_rewrap_gives_up_on_an_unknown_wrapper():
    class Odd:
        _delegates_capabilities = True

        def __init__(self, wrapped):
            self.wrapped = wrapped

    assert rewrap(Odd(ReviewEngine()), StrongEngine()) is None


def test_a_model_that_cannot_be_built_is_not_used():
    def boom():
        raise RuntimeError("no key")

    retry = StrongRetry(boom, model="x")
    assert retry.engine_for(ReviewEngine()) is None
    assert retry.engine_for(ReviewEngine()) is None  # 只试一次


def test_first_use_is_written_to_the_run_log_once():
    lines: list[tuple[str, str]] = []
    retry = StrongRetry(lambda: StrongEngine(), model="gpt-strong", log=lambda level, msg: lines.append((level, msg)))
    retry.engine_for(ReviewEngine())
    retry.engine_for(ReviewEngine())
    assert len(lines) == 1 and "gpt-strong" in lines[0][1]


# ── review_and_repair：最后一轮先交给强模型 ─────────────────────────────────


def _repair(final, *, max_rounds=3, translations=("still wrong",)):
    calls: list[str] = []
    answers = list(translations)

    def retranslate(source, previous, reasons):
        calls.append("normal")
        return answers.pop(0) if len(answers) > 1 else answers[0]

    def final_retranslate(source, previous, reasons):
        calls.append("strong")
        return final(source, previous, reasons)

    engine = ReviewEngine(verdicts={"共3层": ("not_equivalent", "漏了 3")})
    outcomes = review_and_repair(
        [RuleFailure("共3层", "Floors", "原文中的数字在译文里没找到：3")],
        engine=engine,
        rule_problem=lambda s, t: "" if "3" in t or "Three" in t else "原文中的数字在译文里没找到：3",
        retranslate=retranslate,
        max_rounds=max_rounds,
        source_lang="zh",
        target_lang="en",
        final_retranslate=final_retranslate,
    )
    return outcomes, calls


def test_the_last_round_goes_to_the_strong_model_and_its_fix_is_used():
    outcomes, calls = _repair(lambda s, p, r: "Three floors")
    assert calls == ["normal", "normal", "strong"]
    assert outcomes["共3层"].status == OUTCOME_FIXED and outcomes["共3层"].translation == "Three floors"


def test_no_answer_from_the_strong_model_falls_back_to_the_translation_model():
    outcomes, calls = _repair(lambda s, p, r: None)
    assert calls == ["normal", "normal", "strong", "normal"]
    assert outcomes["共3层"].status == OUTCOME_REJECTED


def test_a_single_retry_round_never_switches():
    outcomes, calls = _repair(lambda s, p, r: "Three floors", max_rounds=1)
    assert calls == ["normal"]
    assert outcomes["共3层"].status == OUTCOME_REJECTED


def test_items_fixed_before_the_last_round_never_reach_the_strong_model():
    outcomes, calls = _repair(lambda s, p, r: "Three floors", translations=("Floors", "3 floors"))
    assert calls == ["normal", "normal"]
    assert outcomes["共3层"].translation == "3 floors"


# ── 接进 translate_texts（Excel、CAD、PDF 原位、扩展格式都经过这里）─────────────


def _translate(engine, strong, retries=3):
    stats = TranslationBatchRunStats()
    results = translate_texts(
        ["共3层", "门"], engine, "en", "SYSTEM", 10, 2, source_lang="zh", stats=stats,
        item_retries=retries, strong_retry=strong,
    )
    return results, stats


def test_translate_texts_uses_the_strong_model_only_for_the_last_round():
    engine = ReviewEngine({"共3层": "Floors"}, {"共3层": ("not_equivalent", "漏了 3")})
    strong = StrongEngine("3 floors in total")
    results, stats = _translate(engine, _strong(strong))
    assert results["共3层"] == "3 floors in total"
    assert stats.review_fixed_sources == {"共3层"}
    # 强模型只答了一次，带着历轮的复查意见和同一份系统提示词
    assert len(strong.prompts) == 1
    assert strong.prompts[0].startswith("SYSTEM") and "漏了 3" in strong.prompts[0]
    # 翻译模型：首译一批 + 前两轮重译
    assert len(engine.prompts) == 3


def test_translate_texts_without_a_strong_model_is_unchanged():
    engine = ReviewEngine({"共3层": "Floors"}, {"共3层": ("not_equivalent", "漏了 3")})
    _translate(engine, None)
    assert len(engine.prompts) == 4  # 首译 + 三轮重译，都是翻译模型


def test_a_failing_strong_model_does_not_stop_the_task():
    from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError

    engine = ReviewEngine({"共3层": "Floors"}, {"共3层": ("not_equivalent", "漏了 3")})
    strong = StrongEngine(error=ApiKeyTemporarilyUnavailableError("key 用完了"))
    results, stats = _translate(engine, _strong(strong))
    assert len(strong.prompts) == 1
    assert len(engine.prompts) == 4  # 最后一轮改回翻译模型
    assert "门" in results


# ── 什么时候换：配了另一个清洗模型才换 ───────────────────────────────────────


def _settings(*, cleaner_model: str, translation_model: str = "gpt-6-luna", cleaner_mode: str = "cloud"):
    from core.model_roles import EffectiveModelConfig

    def config(role, mode, model):
        return EffectiveModelConfig(
            role=role, label=role, capability="text", mode=mode, provider="custom", model=model,
            base_url="https://relay.example/v1", api_key="k",
        )

    return {
        "translation": config("translation", "cloud", translation_model),
        "cleaner": config("cleaner", cleaner_mode, cleaner_model),
    }


@pytest.mark.parametrize(
    ("cleaner_model", "cleaner_mode", "expected"),
    [
        ("gpt-6.2-sol", "cloud", True),
        ("", "cloud", False),  # 没配清洗模型
        ("GPT-6-Luna", "cloud", False),  # 和翻译模型是同一个
        ("qwen3", "local", False),  # 本地模型不当「更强的」
    ],
)
def test_strong_model_is_the_cleaner_when_it_is_a_different_cloud_model(
    monkeypatch, cleaner_model, cleaner_mode, expected
):
    configs = _settings(cleaner_model=cleaner_model, cleaner_mode=cleaner_mode)
    monkeypatch.setattr(
        "core.model_roles.resolve_effective_model_config", lambda settings, role, **_: configs[role]
    )
    monkeypatch.setattr("core.document_terms.cleaner_engine_factory", lambda settings: lambda: StrongEngine())
    retry = strong_retry_for(object())
    assert (retry is not None) is expected
    if expected:
        assert retry is not None and retry.model == "gpt-6.2-sol"


# ── Word 的逐段重译（core.word_recovery_pool）─────────────────────────────────


def _word_run(strong_answer, *, attempts=3):
    """「Pump」翻译模型每轮都没交回译文。返回 (outcome, 每次重译用的引擎, 日志)。"""
    from unittest.mock import patch

    from core.word_recovery_pool import _SemanticArbitrationResult, _WordRecoveryPool
    from tests.test_audit_word_hang_fix import _ChatStubEngine, _retry_settings, _run_pool_with_timeout

    used: list[str] = []
    logs: list[str] = []
    lock = threading.Lock()
    translator = _ChatStubEngine()
    strong = StrongEngine(strong_answer)

    def _retry(texts, engine, target_lang, prompt, *args, **kwargs):
        with lock:
            used.append("strong" if engine is strong else "normal")
        if engine is strong:
            return {text: strong_answer for text in texts} if strong_answer else {}
        return {}

    def _review(*args, **kwargs):
        return _SemanticArbitrationResult("not_equivalent", "Pump 是英文单词，没有翻译")

    pool = _WordRecoveryPool(
        engine=translator, target_lang="zh", retry_prompt="retry",
        retry_batch_settings=_retry_settings(), retry_attempts=attempts, source_lang="en",
        api_scheduler=None, concurrency=2, should_stop=lambda: False, enable_semantic=True,
        log_callback=lambda level, message: logs.append(message),
        strong_retry=_strong(strong),
    )
    with patch("core.word_recovery_pool.translate_word_texts", _retry), patch(
        "core.word_recovery_pool._run_semantic_arbitration", _review
    ):
        pool.add_candidate("Pump", "Pump")
        pool.start()
        finished, outcome, error = _run_pool_with_timeout(pool)
    assert finished and error is None
    return outcome, used, logs


def test_word_last_round_goes_to_the_strong_model():
    outcome, used, logs = _word_run("泵")
    assert outcome.accepted_translations["Pump"] == "泵"
    assert used[-1] == "strong" and used.count("strong") == 1
    assert used.count("normal") == 2  # 前两轮是翻译模型
    assert any("最后一轮改用 fake-strong 重译" in line for line in logs), logs


def test_word_falls_back_to_the_translation_model_when_the_strong_one_gives_nothing():
    outcome, used, _logs = _word_run("")
    assert "strong" in used
    assert used[used.index("strong") + 1] == "normal"  # 同一轮改回翻译模型


def test_word_single_round_never_switches():
    _outcome, used, _logs = _word_run("泵", attempts=1)
    assert "strong" not in used
