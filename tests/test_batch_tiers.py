"""批的大小按模型自适应（工作包 3b，细则第七节）。

- 档位不变时，逐批切出来的批和以前一次切完的一模一样（Excel、Word 两条路）。
- 升档：连续 30 批没有格式失败，之后每十批里拿一批试上一档，试满 10 批都没失败才升。
- 降档：最近 20 批里格式失败超过 1 批，立刻降一档。
- 「格式失败」只看第一次回答：解析不了、缺一半以上、被截断；缺一两条、超时都不算。
- 哪些任务自适应：开关开、测过的模型、用户没填每批条数和字符上限、不是本地模型。
- 模型档案：任务结束记下稳住的档；超过 30 天从低一档起步。
"""

from __future__ import annotations

import json
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from core import batch_tiers
from core.batch_tiers import (
    DOWNGRADE_WINDOW,
    TRIAL_BATCHES,
    TRIAL_EVERY,
    UPGRADE_STREAK,
    AdaptiveSizer,
    FixedSizer,
    ModelCeiling,
    report_answer,
    report_error,
    task_sizer,
    text_feed,
    tier_limits,
    watching_batch,
)
from core.engine_dispatcher import TranslationBatchRunStats, _build_text_batches, translate_texts
from core.model_roles import EffectiveModelConfig
from core.model_throughput import model_throughput_key
from core.numbered_batch import NumberedParseError
from core.surface_rate import resolve_surface_rate
from core.text_transport import TRUNCATED_ANSWER, TextTransportError
from core.unit_order import UnitOrder
from core.word_batching import (
    WordBatchRunStats,
    _build_translation_units,
    _build_word_batches,
    _word_feed,
    translate_word_texts,
)
from engines.base_engine import BatchTranslateMixin, ResponseParseError, TranslationEngine
from settings import AppSettings, ModelThroughputSettings, WordBatchSettings
from tests.app_data_isolation import IsolatedAppDataTestCase

MODEL = EffectiveModelConfig(
    role="translation",
    label="翻译",
    capability="text",
    mode="cloud",
    provider="openai",
    model="gpt-6-luna",
    base_url="https://relay.example/v1",
    api_key="",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(batch_tiers.FIXED_TIER_ENV, raising=False)
    with patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None):
        yield


# ── 档位 ────────────────────────────────────────────────────────────────────


def test_tiers_scale_the_old_fixed_values():
    assert [tier_limits(8, 1000, t)[0] for t in range(1, 6)] == [8, 12, 16, 24, 32]
    assert [tier_limits(20, 1000, t)[0] for t in range(1, 6)] == [20, 30, 40, 60, 80]
    assert [tier_limits(20, 1000, t)[1] for t in range(1, 6)] == [1000, 1500, 2000, 3000, 4000]


def _drive(sizer: AdaptiveSizer, outcomes) -> list[int]:
    """依次发批并立刻报结果；``outcomes(tier) -> failed``。返回每批用的档。"""
    used = []
    for _ in range(400):
        tier = sizer.next_tier()
        used.append(tier)
        sizer.record(tier, outcomes(tier))
    return used


def test_upgrade_needs_a_clean_streak_and_a_clean_trial():
    sizer = AdaptiveSizer(20, 1000, start_tier=1, ceiling=3)
    used = _drive(sizer, lambda tier: False)
    first_trial = used.index(2)
    # 先在第 1 档连续 30 批，再每十批试一批第 2 档。
    assert first_trial == UPGRADE_STREAK + TRIAL_EVERY - 1
    last_trial = first_trial + TRIAL_EVERY * (TRIAL_BATCHES - 1)
    trial_positions = [i for i, t in enumerate(used[: last_trial + 1]) if t == 2]
    assert trial_positions == [first_trial + TRIAL_EVERY * k for k in range(TRIAL_BATCHES)]
    assert used[last_trial + 1] == 2  # 试满 10 批才整体升上去
    assert sizer.tier == 3  # 一直顺利就升到上限
    assert max(used) == 3  # 不超过上限


def test_a_failed_trial_keeps_the_tier_and_restarts_the_streak():
    sizer = AdaptiveSizer(20, 1000, start_tier=1, ceiling=2)
    used = _drive(sizer, lambda tier: tier == 2)
    assert sizer.tier == 1
    # 每轮：30 批连续成功后，第 10 批试一次，失败了从头数。
    trials = [i for i, t in enumerate(used) if t == 2]
    assert trials[0] == UPGRADE_STREAK + TRIAL_EVERY - 1
    assert trials[1] - trials[0] == UPGRADE_STREAK + TRIAL_EVERY


def test_two_failures_in_the_last_twenty_drop_one_tier_at_once():
    sizer = AdaptiveSizer(20, 1000, start_tier=3, ceiling=3)
    for _ in range(5):
        sizer.record(3, False)
    sizer.record(3, True)
    assert sizer.tier == 3  # 一次不算
    for _ in range(DOWNGRADE_WINDOW - 2):
        sizer.record(3, False)
    sizer.record(3, True)
    assert sizer.tier == 2  # 最近 20 批里第二次
    sizer.record(3, True)  # 降档之前发出去的大批回来了：不再算
    sizer.record(2, True)
    assert sizer.tier == 2
    sizer.record(2, True)
    assert sizer.tier == 1


def test_no_verdict_is_not_counted():
    sizer = AdaptiveSizer(20, 1000, start_tier=2, ceiling=2)
    for _ in range(50):
        sizer.record(2, None)
    assert sizer.batches == 0 and sizer.tier == 2


def test_start_tier_never_exceeds_the_ceiling():
    assert AdaptiveSizer(20, 1000, start_tier=5, ceiling=2).tier == 2


# ── 格式失败只看第一次回答 ──────────────────────────────────────────────────


def test_probe_counts_truncation_and_more_than_half_missing_only():
    cases = [((1, 8, False), False), ((4, 8, False), False), ((5, 8, False), True), ((0, 8, True), True)]
    for (missing, total, truncated), failed in cases:
        with watching_batch() as probe:
            report_answer(missing, total, truncated=truncated)
            report_answer(0, total)  # 后面补问的回答不改结论
        assert probe.failed is failed


def test_probe_reads_errors_and_settles_on_the_first_answer():
    with watching_batch() as probe:
        report_error(ResponseParseError("x"))
    assert probe.failed is True
    with watching_batch() as probe:
        report_error(TextTransportError("cut", kind=TRUNCATED_ANSWER))
    assert probe.failed is True
    with watching_batch() as probe:
        report_error(TextTransportError("slow", kind="read_timeout"))
        report_answer(0, 4)  # 超时之后重发的那次也不算
    assert probe.settled and probe.failed is None


# ── 逐批切：档位不变时和一次切完相同 ─────────────────────────────────────────


def _random_order(texts: list[str], seed: int) -> UnitOrder:
    rng = random.Random(seed)
    order = UnitOrder()
    block = 0
    for text in texts:
        if rng.random() < 0.2:
            block += 1
        order.add(text, file=0, block=(block,), parent=(block // 3,), kind="cell")
    return order


@pytest.mark.parametrize("seed", range(20))
def test_fixed_feed_cuts_exactly_like_the_old_plan(seed):
    rng = random.Random(seed)
    texts = [f"{i}-" + "字" * rng.choice([1, 5, 40, 300, 900]) for i in range(rng.randint(1, 120))]
    for order in (None, _random_order(texts, seed)):
        old = _build_text_batches(texts, max_items=20, max_chars=1000, unit_order=order)
        feed = text_feed(texts, sizer=FixedSizer(20, 1000), unit_order=order)
        assert feed.total == len(old)
        assert [batch for _i, batch, _t in feed] == old
        units = _build_translation_units(texts, WordBatchSettings())
        old_word = _build_word_batches(units, WordBatchSettings(), unit_order=order)
        word = _word_feed(units, WordBatchSettings(), unit_order=order)
        assert [batch for _i, batch, _t in word] == old_word


def test_higher_tier_makes_fewer_bigger_batches():
    texts = [f"第{i}格" for i in range(200)]
    assert text_feed(texts, sizer=FixedSizer(20, 1000)).total == 10
    assert text_feed(texts, sizer=FixedSizer(20, 1000, 3)).total == 5


# ── 整条链：格式失败多了真的会降档 ───────────────────────────────────────────


class BigBatchBreaks(BatchTranslateMixin, TranslationEngine):
    """一批超过 ``limit`` 条就答非所问（解析不了）；否则带编号正常回答。"""

    _response_label = "Fake"

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.sizes: list[int] = []

    @property
    def engine_name(self) -> str:
        return "fake/big-batch-breaks"

    def _call_api(self, system: str, user_msg: str) -> str:
        items = json.loads(user_msg)
        self.sizes.append(len(items))
        if len(items) > self.limit:
            return "抱歉，我无法处理。"
        return json.dumps({i["id"]: f"T({i['text']})" for i in items}, ensure_ascii=False)


def test_dispatcher_drops_a_tier_when_big_batches_keep_failing():
    engine = BigBatchBreaks(limit=30)
    texts = [f"第{i}格" for i in range(600)]
    sizer = AdaptiveSizer(20, 1000, start_tier=3, ceiling=3)
    stats = TranslationBatchRunStats()
    result = translate_texts(
        texts, engine, "en", "", 20, 1, stats=stats, max_chars=1000, review=False, sizer=sizer
    )
    assert all(result[t] == f"T({t})" for t in texts)
    assert sizer.tier == 2  # 40 格一批的第 3 档老出格式问题，降到 30 格一批
    assert sizer.failures >= 2
    first_sizes = [n for n in engine.sizes if n > 1]
    assert first_sizes[0] == 40 and 30 in first_sizes
    assert stats.batch_count >= 600 // 40


def test_word_dispatcher_reports_through_the_same_probe():
    engine = BigBatchBreaks(limit=16)
    texts = [f"第{i}段正文。" for i in range(200)]
    sizer = AdaptiveSizer(8, 1000, start_tier=4, ceiling=4)
    result = translate_word_texts(
        texts, engine, "en", "", WordBatchSettings(), 1, stats=WordBatchRunStats(), sizer=sizer
    )
    assert all(result[t] == f"T({t})" for t in texts)
    assert sizer.tier == 3  # 24 段一批失败，16 段一批稳住
    assert 24 in engine.sizes and 16 in engine.sizes


def test_numbered_parse_error_counts_as_a_format_failure():
    with watching_batch() as probe:
        report_error(NumberedParseError("x"))
    assert probe.failed is True


# ── 哪些任务自适应 ──────────────────────────────────────────────────────────


def _settings(**profile) -> AppSettings:
    settings = AppSettings()
    if profile:
        settings.model_throughput_profiles[model_throughput_key(MODEL)] = ModelThroughputSettings(**profile)
    return settings


@pytest.fixture
def luna_tested(monkeypatch):
    monkeypatch.setattr(batch_tiers, "TESTED_MODELS", (ModelCeiling("gpt-6-luna", max_tier=3),))


def test_untested_models_keep_the_old_fixed_batch(monkeypatch):
    settings = _settings()
    rate = resolve_surface_rate(settings, "excel", mode="cloud")
    assert task_sizer(settings, "excel", rate, MODEL).adaptive  # gpt-6-luna 量过
    assert not task_sizer(settings, "excel", rate, replace(MODEL, model="some-new-model")).adaptive  # 没测过的模型
    monkeypatch.setattr(batch_tiers, "TESTED_MODELS", (ModelCeiling("gpt-6-luna", max_tier=1),))
    assert not task_sizer(settings, "excel", rate, MODEL).adaptive  # 上限第 1 档


def test_tested_model_adapts_unless_the_user_filled_the_batch(luna_tested):
    settings = _settings()
    rate = resolve_surface_rate(settings, "word", mode="cloud")
    sizer = task_sizer(settings, "word", rate, MODEL)
    assert sizer.adaptive and sizer.tier == 1 and sizer.ceiling == 3
    assert sizer.limits(3) == (16, 2000)
    settings.rate.word.batch_items = 6
    assert not task_sizer(settings, "word", resolve_surface_rate(settings, "word", mode="cloud"), MODEL).adaptive
    settings = _settings()
    settings.rate.excel.batch_chars = 900
    assert not task_sizer(settings, "excel", resolve_surface_rate(settings, "excel", mode="cloud"), MODEL).adaptive


def test_local_models_and_other_surfaces_stay_on_tier_one(luna_tested):
    settings = _settings()
    local_rate = resolve_surface_rate(settings, "excel", mode="local")
    assert not task_sizer(settings, "excel", local_rate, MODEL).adaptive
    assert not task_sizer(settings, "cad", resolve_surface_rate(settings, "cad", mode="cloud"), MODEL).adaptive


def test_pinned_tier_for_experiments(monkeypatch):
    monkeypatch.setenv(batch_tiers.FIXED_TIER_ENV, "4")
    settings = _settings()
    sizer = task_sizer(settings, "excel", resolve_surface_rate(settings, "excel", mode="cloud"), MODEL)
    assert not sizer.adaptive and sizer.limits(sizer.tier) == (60, 3000)


def test_start_from_the_remembered_tier_and_one_lower_when_stale(luna_tested):
    fresh = datetime.now(UTC).isoformat()
    old = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    settings = _settings(batch_tier=3, batch_streak=12, batch_tier_at=fresh)
    rate = resolve_surface_rate(settings, "excel", mode="cloud")
    sizer = task_sizer(settings, "excel", rate, MODEL)
    assert (sizer.tier, sizer.streak) == (3, 12)
    settings = _settings(batch_tier=3, batch_streak=12, batch_tier_at=old)
    sizer = task_sizer(settings, "excel", rate, MODEL)
    assert (sizer.tier, sizer.streak) == (2, 0)


def test_old_settings_without_the_new_fields_still_load():
    profile = ModelThroughputSettings.model_validate({"batch_size": None, "concurrency": 30})
    assert profile.batch_tier is None and profile.batch_tier_at == ""


class RememberTest(IsolatedAppDataTestCase):
    def test_task_end_writes_only_the_tier_fields(self):
        from settings import load_settings, save_settings

        settings = AppSettings()
        key = model_throughput_key(MODEL)
        settings.model_throughput_profiles[key] = ModelThroughputSettings(concurrency=40)
        save_settings(settings)
        sizer = AdaptiveSizer(20, 1000, start_tier=2, ceiling=3)
        for _ in range(5):
            sizer.record(2, False)
        self.assertTrue(batch_tiers.remember(sizer, MODEL))
        profile = load_settings().model_throughput_profiles[key]
        self.assertEqual((profile.batch_tier, profile.batch_streak, profile.concurrency), (2, 5, 40))
        self.assertTrue(profile.batch_tier_at)
        # 没自适应、或一批都没报结果的任务不写。
        self.assertFalse(batch_tiers.remember(FixedSizer(20, 1000), MODEL))
        self.assertFalse(batch_tiers.remember(AdaptiveSizer(20, 1000, ceiling=3), MODEL))
