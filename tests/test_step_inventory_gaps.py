"""工序清单（工作包 5.0）里没有测试走到的几道工序，先补上测试再搬家。

统一翻译核心（docs/UNIFIED_CORE_STEP_INVENTORY_2026-12-02.md）要把四套流程的工序一道一道
搬进同一个主流程。搬之前，每道工序都要有测试钉住它现在的行为，否则搬漏了没人知道。
跑全量测试的覆盖记录里，下面这几道的关键分支一次都没被执行过：

- R1.13 CAD：标注里的测量值「<>」、超长文字不送翻译；
- R5.11 Word：「始终采用」的词条没被采用时，标需复核、进复核清单、不进记忆库；
- R6.5 繁体目标：带原文语言回报的翻译接口，返回的简体字也改成繁体；
- R7.5 Word、Excel：章节标题写法按全篇多数派统一；
- R9.1 / R9.6 Word：自动识别原文语言时，整句译文按模型回报的语言存进对应的语言对，
  夹杂多种语言的、复查后才采用的不存。
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.formats.cad.cad_translation import (
    CadPipelineOptions,
    CadTextUnit,
    CadTranslationStats,
    _select_candidates,
)
from core.language_preflight import TranslationLanguageResult
from core.task_runner import TaskRunner
from core.word_task_runner import WordTaskRunner
from engines.base_engine import TranslationEngine


def _runner(cls):
    runner = object.__new__(cls)
    runner.logs = []
    runner._log = lambda level, message: runner.logs.append((level, message))
    return runner


class CadSkipRulesTest(unittest.TestCase):
    """R1.13：CAD 取文字后不送翻译的两类。"""

    def _unit(self, unit_id: str, text: str, entity_type: str = "TEXT") -> CadTextUnit:
        return CadTextUnit(unit_id, entity_type, (0,), text, text)

    @patch.dict("os.environ", {"TRANSLATOR_SWITCH_CAD_DIMENSION_TEXT": "0"})  # 开着时「<> 钢梁间距」冻结 <> 后翻
    def test_dimension_measurement_and_overlong_text_are_not_sent(self):
        options = CadPipelineOptions(source_lang="zh", target_lang="en", max_text_length=20)
        stats = CadTranslationStats()
        units = [
            self._unit("a", "<> 钢梁间距", entity_type="DIMENSION"),
            self._unit("b", "设备基坑" * 10),
            self._unit("c", "设备基坑"),
        ]
        candidates, _uncertain = _select_candidates(units, options, stats)
        self.assertEqual([unit.unit_id for unit in candidates], ["c"])
        self.assertEqual(stats.skipped_non_text, 1)
        self.assertEqual(stats.unsupported_entities, 1)

    def test_dimension_with_its_own_text_is_still_translated(self):
        options = CadPipelineOptions(source_lang="zh", target_lang="en")
        stats = CadTranslationStats()
        candidates, _ = _select_candidates([self._unit("d", "钢梁间距", entity_type="DIMENSION")], options, stats)
        self.assertEqual([unit.unit_id for unit in candidates], ["d"])


class _TermSession:
    def __init__(self, not_applied):
        self._not_applied = dict(not_applied)
        self.logged = False

    def not_applied_texts(self):
        return set(self._not_applied)

    def not_applied_detail(self, text):
        return self._not_applied[text]

    def log_not_applied(self):
        self.logged = True


class WordTermNotAppliedTest(unittest.TestCase):
    """R5.11：Word 主流程里「未采用设定译法」的落账。"""

    def test_marks_reports_and_keeps_out_of_memory(self):
        runner = _runner(WordTaskRunner)
        session = _TermSession({"钢筋笼": "「钢筋笼」应译为「reinforcement cage」"})
        long_source = "钢筋笼吊装前检查焊点。"
        kept_source = "钢筋笼验收。"
        review_marks: dict[str, str] = {}
        quality_issues: list[dict] = []
        no_tm: set[str] = set()
        locations = {
            long_source: [{"file": "a.docx", "location": "p1", "location_label": "第 1 段"}],
            kept_source: [{"file": "a.docx", "location": "p2", "location_label": "第 2 段"}],
        }
        runner._mark_terms_not_applied(
            session,
            misses=[long_source, kept_source],
            translations={long_source: "Check the welds before lifting the cage.", kept_source: kept_source},
            skip_sources=set(),
            review_marks=review_marks,
            quality_issues=quality_issues,
            segment_locations=locations,
            no_tm_sources=no_tm,
        )
        # 词条按片段记账，找回它所在的整段；已保留原文的那段不再另记一条
        self.assertEqual(no_tm, {long_source})
        self.assertIn(long_source, review_marks)
        self.assertNotIn(kept_source, review_marks)
        self.assertEqual([issue["problem"] for issue in quality_issues], ["未采用设定译法"])
        self.assertEqual(quality_issues[0]["severity"], "needs_review")
        self.assertIn("reinforcement cage", quality_issues[0]["status"])
        self.assertTrue(session.logged)


class _ZhEngine(TranslationEngine):
    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: "设备基础" for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        return [
            TranslationLanguageResult(text, "设备基础与钢筋", source_lang="en", target_lang=target_lang, tm_eligible=True)
            for text in texts
        ]


class TraditionalFixWithSourcesTest(unittest.TestCase):
    """R6.5：目标繁体时，两种翻译接口的返回都改成繁体。"""

    def test_both_protocols_come_back_traditional(self):
        engine = _ZhEngine()
        self.assertEqual(engine.translate_batch(["Foundation"], "zh-TW", "")["Foundation"], "設備基礎")
        results = engine.translate_batch_with_sources(["Foundation"], "zh-TW", "")
        self.assertEqual(results[0].translation, "設備基礎與鋼筋")
        self.assertEqual(results[0].source_lang, "en")
        # 简体目标不动
        self.assertEqual(engine.translate_batch_with_sources(["Foundation"], "zh", "")[0].translation, "设备基础与钢筋")


HEADINGS = {
    "第1节 总则": "Section 1 Dispositions générales",
    "第2节 材料": "Section 2 Matériaux",
    "第3节 施工": "Troisième section — Exécution",
    "说明": "Note",
}


class HeadingStyleTest(unittest.TestCase):
    """R7.5：章节标题写法按全篇多数派统一（Word、Excel 各包一层，判断是同一个）。"""

    def test_word_rewrites_the_outlier_and_reports_it(self):
        runner = _runner(WordTaskRunner)
        translations = dict(HEADINGS)
        issues: list[dict] = []
        majority = runner._normalize_heading_style(
            global_translations=translations,
            quality_issues=issues,
            segment_locations={"第3节 施工": [{"file": "a.docx", "location": "p3", "location_label": "第 3 段"}]},
            target_lang="fr",
        )
        self.assertEqual(majority, "section_n")
        self.assertEqual(translations["第3节 施工"], "Section 3 Exécution")
        self.assertEqual(translations["说明"], "Note")
        self.assertEqual([issue["severity"] for issue in issues], ["resolved"])

    def test_excel_rewrites_the_outlier_and_reports_it(self):
        runner = _runner(TaskRunner)
        translations = dict(HEADINGS)
        issues: list[dict] = []
        majority = runner._normalize_heading_style(
            global_translations=translations, target_lang="fr", quality_issues=issues
        )
        self.assertEqual(majority, "section_n")
        self.assertEqual(translations["第3节 施工"], "Section 3 Exécution")
        self.assertEqual(issues[0]["type"], "heading_style_normalized")
        self.assertEqual(issues[0]["count"], 1)


class WordMemoryAutoSourceTest(unittest.TestCase):
    """R9.1 / R9.6：自动识别原文语言时，Word 整句译文按模型回报的语言存库。"""

    def test_stores_by_reported_language_and_skips_mixed_and_reviewed(self):
        runner = _runner(WordTaskRunner)
        runner._retire_stale_terms = lambda: None
        runner._smart_mode = False
        fr = "Les armatures doivent être contrôlées."
        en = "All welds shall be inspected."
        mixed = "钢筋 armatures 检查"
        reviewed = "Le béton est coulé."
        api = {fr: "钢筋必须检查。", en: "所有焊缝都应检查。", mixed: "检查钢筋。", reviewed: "浇筑混凝土。"}

        def result(lang):
            return [TranslationLanguageResult("", "", source_lang=lang, target_lang="zh", tm_eligible=True)]

        inserted: dict[str, list] = {}

        def insert_batch(entries, pair, *_args, **_kwargs):
            inserted.setdefault(pair, []).extend(entries)
            return len(entries)

        with patch("core.word_task_runner.tm_manager.insert_batch", side_effect=insert_batch):
            runner._store_final_translations_in_tm(
                api_translations=api,
                auto_source_lang=True,
                engine=SimpleNamespace(engine_name="fake"),
                global_translations={**api, en: "所有焊缝均应检查。"},
                heading_majority=None,
                lang_pair=None,
                max_len=500,
                mixed_texts=[mixed],
                model_source_results={fr: result("fr"), en: result("en"), mixed: result("zh"), reviewed: result("fr")},
                quality_issues=[],
                recovery_review_sources={reviewed},
                residual_result=SimpleNamespace(convention=""),
                target_lang="zh",
                text_source_candidates={fr: {"fr"}, en: {"en"}, mixed: {"zh"}, reviewed: {"fr"}},
                unresolved_review_sources=set(),
            )
        # 存的是改写后的最终译文；夹杂多种语言的、复查后才采用的不存
        self.assertEqual(inserted, {"fr-zh": [(fr, "钢筋必须检查。")], "en-zh": [(en, "所有焊缝均应检查。")]})
        self.assertIn(("INFO", "已存入记忆库 2 条"), runner.logs)


if __name__ == "__main__":
    unittest.main()
