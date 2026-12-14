"""记忆库只差首字母大小写：不报冲突、清洗不改；整段复用时首字母按习惯大写（开关 tm_standalone_case）。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import internal_switches, tm_manager
from core.tm_case import fit_standalone_case, only_initial_case_differs
from core.tm_cleaner import _build_clean_suggestion
from core.term_session import TaskTermSession
from core.tm_terms import TermIndex, build_prompt_block

SWITCH = internal_switches.env_name(internal_switches.TM_STANDALONE_CASE)

TM_SETTINGS = SimpleNamespace(
    apply_in_sentences=True,
    term_retry_attempts=2,
    term_batch_budget=20,
    auto_save_short_scene=False,
    local_scene_candidates=False,
)


class OnlyInitialCaseTests(unittest.TestCase):
    def test_plain_words_differing_in_first_letter(self) -> None:
        for left, right in [
            ("système aéraulique", "Système aéraulique"),
            ("bouche de soufflage", "Bouche de soufflage"),
            ("(voir note)", "(Voir note)"),
            ("Plan HVAC", "plan HVAC"),
            ("Maroc", "maroc"),
            ("système\naéraulique", "Système aéraulique"),
        ]:
            with self.subTest(left=left, right=right):
                self.assertTrue(only_initial_case_differs(left, right))

    def test_real_differences_and_meaningful_case_stay_different(self) -> None:
        for left, right in [
            ("Intitulé du plan", "Intitulé des plans"),
            ("PVC", "Pvc"),
            ("pvc", "PVC"),
            ("pH du sol", "PH du sol"),
            ("mm", "Mm"),
            ("SYSTÈME AÉRAULIQUE", "Système aéraulique"),
            ("vers le Maroc", "vers le maroc"),
            ("système aéraulique", "système aéraulique"),
            ("风系统", "风系统"),
        ]:
            with self.subTest(left=left, right=right):
                self.assertFalse(only_initial_case_differs(left, right))

    def test_standalone_capitalizes_only_plain_lowercase_words(self) -> None:
        cases = [
            ("système aéraulique", "风系统", "Système aéraulique"),
            ("bouche de soufflage", "送风口", "Bouche de soufflage"),
            ("PVC", "PVC管", "PVC"),
            ("mm", "毫米", "mm"),
            ("pH", "pH值", "pH"),
            ("iPhone", "手机", "iPhone"),
            ("Maroc", "摩洛哥", "Maroc"),
            ("env. 3 m", "约3米", "env. 3 m"),
            ("HVAC", "暖通", "HVAC"),
            ("风系统", "système aéraulique", "风系统"),
            ("béton", "concrete", "béton"),
            ("béton", "Concrete", "Béton"),
            ("à vérifier", "待核", "à vérifier"),
        ]
        for target, source, expected in cases:
            with self.subTest(target=target, source=source):
                self.assertEqual(fit_standalone_case(target, source), expected)


class _IsolatedTm(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for patcher in (
            patch.object(tm_manager, "DB_PATH", root / "tm.db"),
            patch.object(tm_manager, "BACKUPS_DIR", root / "backups"),
            patch.object(tm_manager, "_READY_DB_PATHS", set()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        tm_manager.init_db()


class ConflictTests(_IsolatedTm):
    def test_case_only_variant_is_not_a_conflict_but_real_ones_are(self) -> None:
        tm_manager.insert_batch(
            [("风系统", "système aéraulique"), ("图纸名称", "Intitulé du plan"), ("给排水", "PVC")],
            "zh-fr",
            200,
            "m",
        )
        tm_manager.insert_batch(
            [("风系统", "Système aéraulique"), ("图纸名称", "Intitulé des plans"), ("给排水", "Pvc")],
            "zh-fr",
            200,
            "m",
        )
        pending = {c["source_text"] for c in tm_manager.list_conflict_candidates("zh-fr")}
        self.assertEqual(pending, {"图纸名称", "给排水"})
        self.assertEqual(tm_manager.find_entry("风系统", "zh-fr")["target"], "système aéraulique")

    def test_old_case_only_candidates_are_closed_on_open(self) -> None:
        tm_manager.insert_batch([("风系统", "système aéraulique")], "zh-fr", 200, "m")
        entry_id = tm_manager.find_entry("风系统", "zh-fr")["id"]
        with closing(sqlite3.connect(str(tm_manager.DB_PATH))) as conn:
            conn.execute(
                """
                INSERT INTO tm_conflict_candidates
                    (entry_id, source_text, existing_target, candidate_target, lang_pair, status)
                VALUES (?, '风系统', 'système aéraulique', 'Système aéraulique', 'zh-fr', 'pending'),
                       (?, '风系统', 'système aéraulique', 'réseau de ventilation', 'zh-fr', 'pending')
                """,
                [entry_id, entry_id],
            )
            conn.commit()
        tm_manager.init_db()
        pending = [c["candidate_target"] for c in tm_manager.list_conflict_candidates("zh-fr")]
        self.assertEqual(pending, ["réseau de ventilation"])
        closed = tm_manager.list_conflict_candidates("zh-fr", status="keep_existing")
        self.assertEqual([c["candidate_target"] for c in closed], ["Système aéraulique"])

    def test_cleaner_drops_case_only_suggestions(self) -> None:
        entry = {"source_text": "风系统", "target_text": "système aéraulique", "lang_pair": "zh-fr", "version": "v"}
        self.assertIsNone(_build_clean_suggestion({"id": 1, "suggested": "Système aéraulique"}, {1: entry}))
        suggestion = _build_clean_suggestion({"id": 1, "suggested": "réseau aéraulique"}, {1: entry})
        self.assertIsNotNone(suggestion)


class StandaloneReuseTests(_IsolatedTm):
    def _resolve(self) -> dict[str, str]:
        session = TaskTermSession(TM_SETTINGS, target_lang="fr", smart_mode=False)
        return session.resolve({"风系统": {"zh-fr"}, "给排水": {"zh-fr"}, "送风口": {"zh-fr"}})

    def setUp(self) -> None:
        super().setUp()
        tm_manager.insert_batch([("风系统", "système aéraulique"), ("给排水", "PVC")], "zh-fr", 200, "m")
        tm_manager.insert_manual_entry("送风口", "bouche de soufflage", "zh-fr")

    def test_switch_off_pastes_the_stored_text(self) -> None:
        with patch.dict("os.environ", {SWITCH: "0"}):
            hits = self._resolve()
        self.assertEqual(hits["风系统"], "système aéraulique")
        self.assertEqual(hits["送风口"], "bouche de soufflage")

    def test_switch_on_capitalizes_standalone_reuse(self) -> None:
        with patch.dict("os.environ", {SWITCH: "1"}):
            hits = self._resolve()
        self.assertEqual(hits["风系统"], "Système aéraulique")
        self.assertEqual(hits["送风口"], "Bouche de soufflage")
        self.assertEqual(hits["给排水"], "PVC")

    def test_prompt_line_mentions_capitalization_only_when_on(self) -> None:
        rows = list(tm_manager.list_entries_for_target("fr", ["zh-fr"]))
        index = TermIndex(rows, lang_pairs=["zh-fr"])
        hits = index.scan("送风口应设置在吊顶内")
        with patch.dict("os.environ", {SWITCH: "0"}):
            self.assertNotIn("首字母", build_prompt_block([hits], "法文"))
        with patch.dict("os.environ", {SWITCH: "1"}):
            self.assertIn("句首或单独成行时首字母按习惯大写", build_prompt_block([hits], "法文"))


if __name__ == "__main__":
    unittest.main()
