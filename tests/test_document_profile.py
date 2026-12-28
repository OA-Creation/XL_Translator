"""「自动识别场景」领域模式：翻译前的文档说明、短词的记忆库规则、旧设置升级。

各页面的整条流程另在 Excel / Word / PDF 的契约测试里；这里钉住共用的部分。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import settings as settings_module
from core import tm_manager
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.prompt_cache import plain_system
from core.document_profile import (
    append_profile,
    is_context_sensitive,
    request_document_profile,
    select_profile_sample,
)
from core.engine_dispatcher import get_system_prompt
from core.image_generation import build_pdf_image_translation_prompt
from settings import AppSettings
from tests.app_data_isolation import IsolatedAppDataTestCase


class ContextSensitiveTextTests(unittest.TestCase):
    def test_short_words_and_abbreviations_depend_on_context(self) -> None:
        for text in ("甲", "乙", "详图", "FM", "B", "Rev.", " 甲 "):
            self.assertTrue(is_context_sensitive(text), text)

    def test_longer_text_numbers_and_codes_do_not(self) -> None:
        for text in ("设备基坑", "Door", "M1523", "1:100", "甲1", "", "—", "Fire door"):
            self.assertFalse(is_context_sensitive(text), text)


class ProfileSampleTests(unittest.TestCase):
    def test_frequent_labels_first_then_longest_notes_without_pure_numbers(self) -> None:
        note = "所有防火门均应满足耐火完整性和隔热性要求，" * 3
        texts = ["甲"] * 5 + ["乙"] * 3 + ["1:100", "2830", note, "门窗表"]
        sample = select_profile_sample(texts)
        self.assertEqual(sample[:2], ["甲", "乙"])
        self.assertIn(note.strip(), sample)
        self.assertNotIn("1:100", sample)
        self.assertNotIn("2830", sample)

    def test_codes_are_capped_and_budget_is_respected(self) -> None:
        codes = [f"FM{i}" for i in range(100)]
        notes = [f"第{i}条说明文字" + "很长" * 70 for i in range(200)]
        sample = select_profile_sample(codes + notes)
        self.assertLessEqual(sum(1 for item in sample if item.startswith("FM")), 30)
        self.assertLessEqual(sum(len(item) + 1 for item in sample), 6000)
        self.assertTrue(all(len(item) <= 160 for item in sample))


class RequestProfileTests(unittest.TestCase):
    def test_profile_is_cleaned_and_logged(self) -> None:
        logs: list[tuple[str, str]] = []
        calls: list[tuple[str, str]] = []

        def chat(system: str, user: str) -> str:
            calls.append((system, user))
            return "```\n好的。\n文档：建筑施工图。\n短词：甲 → Class A（甲级防火门）\n```"

        profile = request_document_profile(
            chat, ["甲", "防火门"], target_language="英文", log=lambda *args: logs.append(args)
        )
        self.assertEqual(profile, "文档：建筑施工图。\n短词：甲 → Class A（甲级防火门）")
        self.assertIn("英文", calls[0][0])
        self.assertEqual(calls[0][1], "甲\n防火门")
        self.assertEqual(logs[0][0], "INFO")
        self.assertIn("甲级防火门", logs[0][1])

    def test_neighbor_rows_follow_the_sample_under_their_own_heading(self) -> None:
        calls: list[str] = []

        def chat(_system: str, user: str) -> str:
            calls.append(user)
            return "门窗图。"

        request_document_profile(chat, ["甲", "FM"], target_language="英文", neighbor_rows=["FM 甲 1021"])
        self.assertTrue(calls[0].startswith("甲\nFM\n\n"))
        self.assertTrue(calls[0].endswith("（按出现次数）：\nFM 甲 1021"))

    def test_failure_returns_empty_and_translation_goes_on(self) -> None:
        logs: list[tuple[str, str]] = []

        def chat(_system: str, _user: str) -> str:
            raise TimeoutError("slow")

        self.assertEqual(
            request_document_profile(chat, ["甲"], target_language="英文", log=lambda *args: logs.append(args)),
            "",
        )
        # 原因写给人看：不带程序内部的类名（以前这里是「（TimeoutError）」）。
        self.assertEqual(logs, [("WARN", "自动识别场景：文档说明没有生成（模型服务返回了错误），按普通方式继续翻译")])

    def test_nothing_to_read_makes_no_request(self) -> None:
        def chat(_system: str, _user: str) -> str:
            raise AssertionError("不该请求")

        self.assertEqual(request_document_profile(chat, ["1:100", "  "], target_language="英文"), "")

    def test_append_profile(self) -> None:
        self.assertEqual(append_profile("system", ""), "system")
        # 文档说明带分段记号接在后面，发出前由 core.prompt_cache 排到返回格式要求之后。
        combined = plain_system(append_profile("system", "建筑施工图。"))
        self.assertTrue(combined.startswith("system\n\n本文档说明"))
        self.assertTrue(combined.endswith("建筑施工图。"))


class SmartPresetTests(unittest.TestCase):
    def test_smart_context_is_on_by_default_everywhere(self) -> None:
        settings = AppSettings()
        for key in ("domain_smart_context", "excel_smart_context", "word_smart_context", "cad_smart_context"):
            self.assertTrue(getattr(settings, key), key)
        for key in ("domain_preset", "excel_domain_preset", "word_domain_preset", "cad_domain_preset"):
            self.assertEqual(getattr(settings, key), "无", key)
        self.assertTrue(settings.pdf.smart_context)
        prompt = get_system_prompt(settings, target_lang="en", source_lang="zh", page_key="cad")
        self.assertIn("结合文档说明", prompt)


class LockedTmLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.db_path = root / "tm.db"
        for patcher in (
            patch.dict(os.environ, {"TRANSLATOR_APP_DATA_DIR": str(root)}),
            patch.object(tm_manager, "DB_PATH", self.db_path),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        tm_manager.init_db()

    def _seed(self, source: str, target: str, word_type: str, pinned: int = 0) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO tm_entries (source_text, source_hash, target_text, lang_pair, "
                "word_type, source_engine, pinned) VALUES (?, ?, ?, 'zh-en', ?, 'test', ?)",
                [source, tm_manager._make_hash(source, "zh-en"), target, word_type, pinned],
            )
            conn.commit()
        finally:
            conn.close()

    def test_locked_only_returns_manual_pinned_and_cleaning_locked_entries(self) -> None:
        self._seed("甲", "Party A", "auto")
        self._seed("乙", "Class B", tm_manager.MANUAL_WORD_TYPE)
        self._seed("丙", "Class C", "auto", pinned=1)
        self._seed("丁", "Class D", tm_manager.CLEANING_LOCKED_WORD_TYPE)
        texts = ["甲", "乙", "丙", "丁"]
        self.assertEqual(
            tm_manager.lookup_batch(texts, "zh-en"),
            {"甲": "Party A", "乙": "Class B", "丙": "Class C", "丁": "Class D"},
        )
        locked = tm_manager.lookup_batch(texts, "zh-en", locked_only=True)
        self.assertEqual({k: v for k, v in locked.items() if v}, {"乙": "Class B", "丙": "Class C", "丁": "Class D"})


class SmartDomainMigrationTests(IsolatedAppDataTestCase):
    def _write(self, payload: dict) -> None:
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        (self.app_data_dir / "settings.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_old_defaults_and_retired_scenes_turn_auto_detect_on(self) -> None:
        self._write(
            {
                "settings_version": 32,
                "excel_domain_preset": "无",
                "word_domain_preset": "资料管理场景",
                "cad_domain_preset": "同步工程场景",
            }
        )
        loaded = settings_module.load_settings()
        # v33 把旧默认迁到「自动识别场景」；v35 再把它和停用的场景都变成开关打开、补充要求「无」。
        for page in ("excel", "word", "cad"):
            self.assertTrue(getattr(loaded, f"{page}_smart_context"), page)
            self.assertEqual(getattr(loaded, f"{page}_domain_preset"), "无", page)
        self.assertTrue(loaded.domain_smart_context)

    def test_trial_name_is_renamed(self) -> None:
        # 开发版试用时这个领域叫「智能」，已存进 v33 设置文件的跟着改名。
        self._write({"settings_version": 33, "word_domain_preset": "智能", "excel_domain_preset": "无"})
        loaded = settings_module.load_settings()
        self.assertTrue(loaded.word_smart_context)
        self.assertFalse(loaded.excel_smart_context)
        self.assertEqual(loaded.excel_domain_preset, "无")

    def test_current_version_is_not_migrated_again(self) -> None:
        # v35 的「无」只是没选补充要求，不能再按旧含义把自动识别关掉。
        self._write({"settings_version": settings_module.SETTINGS_SCHEMA_VERSION, "cad_domain_preset": "无"})
        loaded = settings_module.load_settings()
        self.assertTrue(loaded.cad_smart_context)
        self.assertEqual(loaded.cad_domain_preset, "无")


def _dxf(*texts: str) -> str:
    return "".join(f"0\nTEXT\n1\n{text}\n" for text in texts)


def _placed(*items: tuple[str, float, float]) -> str:
    """Single-line TEXT entities at (x, y), height 1, the way 天正 stores a door tag."""
    return "".join(f"0\nTEXT\n10\n{x}\n20\n{y}\n40\n1\n1\n{text}\n" for text, x, y in items)


class CadSmartModeTests(unittest.TestCase):
    def test_drawing_profile_is_requested_once_and_reaches_every_batch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "doors.dxf"
            # 门号「FM甲1021」拆成三段紧挨着的文字；「防火门」在远处单独一行。
            source.write_text(
                _placed(
                    ("FM", 0, 0), ("甲", 1.6, 0), ("1021", 2.6, 0),
                    ("FM", 0, 20), ("甲", 1.6, 20), ("1021", 2.6, 20),
                    ("防火门", 0, 50), ("甲", 40, 80),
                ),
                encoding="utf-8",
            )
            requested: list[list[str]] = []
            rows: list[str] = []
            contexts: list[str] = []

            def profile(texts: list[str], log, *, neighbor_rows=()) -> str:
                requested.append(list(texts))
                rows.extend(neighbor_rows)
                log("INFO", "自动识别场景：已读过 2 条文字，文档说明：门窗图")
                return "门窗图。「甲」指甲级防火门。"

            def translate(texts, glossary, context=""):
                contexts.append(context)
                return {"甲": "Class A", "防火门": "Fire door"}

            result = CadTranslationPipeline(
                converter=None, translator=translate, profile_requester=profile
            ).translate_file(source, root / "doors_en.dxf", options=CadPipelineOptions(target_lang="en"))

            self.assertEqual(len(requested), 1)
            self.assertIn("甲", requested[0])
            # 两处门号连读成同一行；远处孤立的「甲」没有邻居，不算。
            self.assertEqual(rows, ["FM 甲 1021"])
            self.assertEqual(contexts, ["门窗图。「甲」指甲级防火门。"])
            self.assertIn("Class A", (root / "doors_en.dxf").read_text(encoding="utf-8"))
            self.assertEqual(result.stats.ai_translated, 2)

    def test_translator_without_context_parameter_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "doors.dxf"
            source.write_text(_dxf("甲"), encoding="utf-8")
            result = CadTranslationPipeline(
                converter=None,
                translator=lambda texts, glossary: {"甲": "Class A"},
                profile_requester=lambda texts, log, neighbor_rows=(): "门窗图。",
            ).translate_file(source, root / "doors_en.dxf", options=CadPipelineOptions(target_lang="en"))
            self.assertEqual(result.stats.ai_translated, 1)


class PdfPromptContextTests(unittest.TestCase):
    def test_document_context_goes_before_review_feedback(self) -> None:
        prompt = build_pdf_image_translation_prompt(
            "English",
            target_lang_code="en",
            document_context="门窗图。「甲」指甲级防火门。",
            review_feedback="第 1 行仍有漏译。",
        )
        self.assertIn("Document context", prompt)
        self.assertLess(prompt.index("甲级防火门"), prompt.index("第 1 行仍有漏译"))
        self.assertNotIn("Document context", build_pdf_image_translation_prompt("English", target_lang_code="en"))


class PdfProfileRequesterTests(unittest.TestCase):
    def test_missing_document_model_warns_once_and_pdf_goes_on(self) -> None:
        from api.surfaces.pdf import _document_profile_requester

        logs: list[tuple[str, str]] = []
        with patch("core.engine_dispatcher.build_role_engine", side_effect=RuntimeError("no key")) as build:
            requester = _document_profile_requester(AppSettings(), ())
            self.assertEqual(requester(["甲"], lambda *args: logs.append(args)), "")
            self.assertEqual(requester(["乙"], lambda *args: logs.append(args)), "")
        self.assertEqual(build.call_count, 1)
        self.assertEqual([level for level, _message in logs], ["WARN"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
