from __future__ import annotations

import unittest
import threading
import time
import errno

from core.api_scheduler import (
    API_CONCURRENCY_ACTION_REDUCED,
    API_CONCURRENCY_ACTION_RETRY_CURRENT,
    WeightedApiScheduler,
)
from core.word_batching import WordBatchRunStats, translate_word_texts
from core.word_batching import estimate_api_request_weight
from engines.base_engine import TranslationEngine
from settings import WordBatchSettings


class FakeWordEngine(TranslationEngine):
    def __init__(self, *, omit_last_for_multi: bool = False) -> None:
        self.omit_last_for_multi = omit_last_for_multi
        self.calls: list[list[str]] = []

    @property
    def engine_name(self) -> str:
        return "fake/word"

    def translate_batch(
        self,
        texts: list[str],
        target_lang: str,
        system_prompt: str,
        source_lang: str = "zh",
    ) -> dict[str, str]:
        self.calls.append(list(texts))
        if self.omit_last_for_multi and len(texts) > 1:
            texts = texts[:-1]
        return {text: f"译文:{text}" for text in texts}


class WordBatchingTests(unittest.TestCase):
    def test_legacy_limits_cannot_exceed_eight_items_and_budget_splits_long_text(self) -> None:
        settings = WordBatchSettings.model_validate({
            "max_paragraphs_per_batch": 16,
            "max_chars_per_batch": 800,
            "split_paragraph_chars": 3000,
        })
        self.assertEqual(settings.max_paragraphs_per_batch, 8)
        self.assertEqual(settings.split_paragraph_chars, 800)
        engine = FakeWordEngine()
        texts = [f"第{i}段" for i in range(9)] + ["长段。" * 300]
        stats = WordBatchRunStats()

        translate_word_texts(
            texts, engine, "fr", "system", settings,
            concurrency=1, source_lang="zh", stats=stats,
        )

        self.assertEqual(stats.split_source_count, 1)
        self.assertTrue(all(len(call) <= 8 for call in engine.calls))
        self.assertTrue(all(sum(len(text) for text in call) <= 800 for call in engine.calls))

    def test_local_open_file_exhaustion_reduces_pressure_without_splitting(self) -> None:
        class TransientFileLimitEngine(FakeWordEngine):
            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                self.calls.append(list(texts))
                if len(self.calls) == 1:
                    raise OSError(errno.EMFILE, "Too many open files")
                return {text: f"译文:{text}" for text in texts}

        settings = WordBatchSettings()
        settings.max_paragraphs_per_batch = 4
        engine = TransientFileLimitEngine()
        scheduler = WeightedApiScheduler(100)
        stats = WordBatchRunStats()
        notices: list[str] = []

        result = translate_word_texts(
            ["第一段", "第二段", "第三段"], engine, "fr", "system",
            settings, concurrency=1, source_lang="zh", stats=stats,
            api_scheduler=scheduler, error_callback=notices.append,
        )

        self.assertEqual(result["第一段"], "译文:第一段")
        self.assertEqual([len(call) for call in engine.calls], [3, 3])
        self.assertEqual(stats.retry_count, 0)
        self.assertEqual(stats.failed_unit_count, 0)
        self.assertEqual(stats.local_resource_retry_count, 1)
        self.assertLess(scheduler.snapshot().capacity, 100)
        self.assertEqual(len(notices), 1)

    def test_word_batches_respect_character_budget(self) -> None:
        settings = WordBatchSettings()
        settings.max_paragraphs_per_batch = 4
        settings.max_chars_per_batch = 10
        settings.split_paragraph_chars = 1000
        engine = FakeWordEngine()

        result = translate_word_texts(
            ["甲甲甲甲", "乙乙乙乙", "丙丙丙丙", "丁丁丁丁"],
            engine,
            "fr",
            "system",
            settings,
            concurrency=1,
            source_lang="zh",
        )

        self.assertEqual(len(result), 4)
        self.assertEqual([len(call) for call in engine.calls], [2, 2])

    def test_word_batches_retry_missing_multi_item_response_as_smaller_batches(self) -> None:
        settings = WordBatchSettings()
        settings.max_paragraphs_per_batch = 4
        settings.max_chars_per_batch = 1000
        settings.split_paragraph_chars = 2000
        stats = WordBatchRunStats()
        errors: list[str] = []
        engine = FakeWordEngine(omit_last_for_multi=True)

        result = translate_word_texts(
            ["第一段", "第二段", "第三段"],
            engine,
            "fr",
            "system",
            settings,
            concurrency=1,
            error_callback=errors.append,
            source_lang="zh",
            stats=stats,
        )

        self.assertEqual(result["第一段"], "译文:第一段")
        self.assertEqual(result["第二段"], "译文:第二段")
        self.assertEqual(result["第三段"], "译文:第三段")
        self.assertGreaterEqual(stats.retry_count, 2)
        self.assertTrue(any(len(call) == 1 for call in engine.calls))
        self.assertTrue(errors)

    def test_word_batches_split_very_long_paragraphs_before_translation(self) -> None:
        settings = WordBatchSettings()
        settings.max_paragraphs_per_batch = 4
        settings.max_chars_per_batch = 24
        settings.split_paragraph_chars = 30
        stats = WordBatchRunStats()
        engine = FakeWordEngine()
        source = "第一句用于说明施工范围和参数。第二句继续描述材料要求；第三句补充质量验收要求。"

        result = translate_word_texts(
            [source],
            engine,
            "fr",
            "system",
            settings,
            concurrency=1,
            source_lang="zh",
            stats=stats,
        )

        self.assertEqual(stats.split_source_count, 1)
        translated_chunks = [chunk for call in engine.calls for chunk in call]
        self.assertGreater(len(translated_chunks), 1)
        self.assertTrue(all(len(chunk) < len(source) for chunk in translated_chunks))
        self.assertIn("译文:第一句", result[source])
        self.assertGreater(result[source].count("译文:"), 1)

    def test_api_request_weight_scales_with_batch_size(self) -> None:
        small = estimate_api_request_weight(["短句"], "system")
        large = estimate_api_request_weight(["长句" * 3000], "system")

        self.assertEqual(small, 1)
        self.assertGreater(large, small)

    def test_weighted_scheduler_uses_soft_limit_when_recovery_is_waiting(self) -> None:
        scheduler = WeightedApiScheduler(10, normal_soft_ratio=0.8)
        first = scheduler.acquire(8, category="normal")

        self.assertEqual(first, 8)
        snapshot = scheduler.snapshot()
        self.assertEqual(snapshot.active_total_weight, 8)
        self.assertEqual(scheduler.normal_soft_limit, 8)

        scheduler.release(first, category="normal")

    def test_scheduler_reduces_once_per_request_generation(self) -> None:
        scheduler = WeightedApiScheduler(5)
        with scheduler.slot(1) as lease:
            first = scheduler.register_concurrency_limit_hit(lease.generation)
            stale = scheduler.register_concurrency_limit_hit(lease.generation)

        self.assertEqual(first.action, API_CONCURRENCY_ACTION_REDUCED)
        self.assertEqual(first.previous_capacity, 5)
        # 5 × 0.7 → 3 (concurrency recovery steps down by ×0.7).
        self.assertEqual(first.current_capacity, 3)
        self.assertEqual(stale.action, API_CONCURRENCY_ACTION_RETRY_CURRENT)
        self.assertEqual(stale.current_capacity, 3)
        self.assertEqual(scheduler.snapshot().capacity, 3)
        self.assertEqual(scheduler.snapshot().active_total_weight, 0)

    def test_scheduler_wait_can_be_cancelled_before_provider_call(self) -> None:
        scheduler = WeightedApiScheduler(1)
        held_lease = scheduler.acquire_lease(1)
        stopped = threading.Event()
        engine = FakeWordEngine()
        settings = WordBatchSettings()
        result_box: list[dict[str, str]] = []

        thread = threading.Thread(
            target=lambda: result_box.append(
                translate_word_texts(
                    ["待翻译"],
                    engine,
                    "fr",
                    "system",
                    settings,
                    concurrency=1,
                    source_lang="zh",
                    should_stop=stopped.is_set,
                    api_scheduler=scheduler,
                )
            )
        )
        thread.start()
        time.sleep(0.05)
        stopped.set()
        thread.join(1)
        scheduler.release(held_lease)

        self.assertFalse(thread.is_alive())
        self.assertEqual(engine.calls, [])
        self.assertEqual(result_box, [{"待翻译": "待翻译"}])

    def test_a_long_paragraph_cut_by_a_stop_counts_as_untranslated(self) -> None:
        """超长段落切成几块翻，停在半路：整段还是原文，一个字不差。

        以前拼成「译文 + 没翻的原文」，和原文不一样，被当成定稿记下，接着翻时那几句一直留着原文。
        """
        stopped = threading.Event()

        class StopsAfterFirst(FakeWordEngine):
            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                stopped.set()
                return super().translate_batch(texts, target_lang, system_prompt, source_lang)

        long_text = " ".join(f"Clause {index} covers the repainting of the east fence." for index in range(60))
        engine = StopsAfterFirst()
        arguments = ([long_text], engine, "zh", "system", WordBatchSettings())
        result = translate_word_texts(*arguments, concurrency=1, source_lang="en", should_stop=stopped.is_set)
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(result, {long_text: long_text})

        # 一块都没发出去：也是原文
        self.assertEqual(
            translate_word_texts(*arguments, concurrency=1, source_lang="en", should_stop=stopped.is_set),
            {long_text: long_text},
        )


class RateLimitPartialResultTests(unittest.TestCase):
    def test_finished_paragraphs_ride_on_the_rate_limit_error(self) -> None:
        from unittest.mock import patch

        from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError

        calls = {"n": 0}

        def fake_batch(batch, **_kwargs):
            calls["n"] += 1
            if calls["n"] > 1:
                raise ApiKeyTemporarilyUnavailableError("接口持续限流")
            return {(unit.source, unit.part_index): f"T:{unit.text}" for unit in batch}

        settings = WordBatchSettings(max_paragraphs_per_batch=1)
        with patch("core.word_batching._translate_units_with_fallback", side_effect=fake_batch):
            with self.assertRaises(ApiKeyTemporarilyUnavailableError) as ctx:
                translate_word_texts(
                    ["第一段", "第二段", "第三段"],
                    engine=type("E", (), {"engine_name": "mock"})(),
                    target_lang="en",
                    system_prompt="",
                    batch_settings=settings,
                    concurrency=1,
                )
        self.assertEqual(ctx.exception.partial_results, {"第一段": "T:第一段"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
