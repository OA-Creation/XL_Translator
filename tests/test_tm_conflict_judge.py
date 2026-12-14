"""一键让模型裁决记忆库冲突：自动条目直接执行并可撤销，手动 / 固定条目只给建议。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import tm_conflict_judge as judge
from core import tm_manager

LANG = "zh-fr"


class FakeEngine:
    engine_name = "fake"

    def __init__(self, answers: dict[str, dict]):
        self.answers = answers
        self.calls: list[list[dict]] = []

    def chat(self, *, system: str, user: str) -> str:
        payload = json.loads(user)
        self.calls.append(payload)
        out = []
        for item in payload:
            answer = self.answers.get(item["source"])
            if answer is not None:
                out.append({"id": item["id"], **answer})
        return "```json\n" + json.dumps(out, ensure_ascii=False) + "\n```"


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

    def conflict(self, source: str, first: str, second: str) -> None:
        tm_manager.insert_batch([(source, first)], LANG, 200, "m")
        tm_manager.insert_batch([(source, second)], LANG, 200, "m")

    def entries(self, source: str) -> list[tuple[str, str]]:
        with tm_manager._get_conn() as conn:
            rows = conn.execute(
                "SELECT target_text, note FROM tm_entries WHERE source_text = ? ORDER BY id",
                [source],
            ).fetchall()
        return [(row["target_text"], row["note"]) for row in rows]


class JudgeTests(_IsolatedTm):
    def test_auto_entries_follow_the_verdict_and_undo_restores_them(self) -> None:
        self.conflict("图纸名称", "Intitulé du plan", "Intitulé des plans")
        self.conflict("给排水", "Plomberie", "Alimentation en eau et évacuation")
        self.conflict("说明", "Notes", "Remarque")
        self.conflict("甲", "Partie A", "A")
        self.conflict("阀门", "vanne", "robinet")
        engine = FakeEngine(
            {
                "图纸名称": {"decision": "keep", "reason": "单张图纸用单数"},
                "给排水": {"decision": "use", "reason": "候选更完整"},
                "说明": {"decision": "rewrite", "reason": "图纸说明习惯用复数", "new_target": "Notes générales"},
                "甲": {
                    "decision": "split",
                    "reason": "合同和图纸用法不同",
                    "current_note": "合同当事方",
                    "candidate_note": "图纸轴线编号",
                },
                "阀门": {"decision": "unsure", "reason": "看不出用在哪"},
            }
        )
        summary = judge.run_conflict_judging(LANG, engine)
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(summary["applied"], 4)
        self.assertEqual(summary["unsure"], 1)
        self.assertEqual(self.entries("图纸名称"), [("Intitulé du plan", "")])
        self.assertEqual(self.entries("给排水"), [("Alimentation en eau et évacuation", "")])
        self.assertEqual(self.entries("说明"), [("Notes générales", "")])
        self.assertEqual(self.entries("甲"), [("Partie A", "合同当事方"), ("A", "图纸轴线编号")])
        pending = tm_manager.list_conflict_candidates(LANG)
        self.assertEqual([item["source_text"] for item in pending], ["阀门"])

        listed = judge.list_verdicts(LANG)
        self.assertEqual(listed["batch_id"], summary["batch_id"])
        self.assertEqual(len(listed["verdicts"]), 5)

        undone = judge.undo_verdicts(batch_id=str(summary["batch_id"]))
        self.assertEqual(undone, {"undone": 4, "skipped": 0})
        self.assertEqual(self.entries("给排水"), [("Plomberie", "")])
        self.assertEqual(self.entries("说明"), [("Notes", "")])
        self.assertEqual(self.entries("甲"), [("Partie A", "")])
        self.assertEqual(len(tm_manager.list_conflict_candidates(LANG)), 5)

    def test_manual_and_pinned_entries_only_get_a_suggestion(self) -> None:
        self.conflict("风管", "gaine", "conduit d'air")
        entry_id = int(tm_manager.find_entry("风管", LANG)["id"])
        tm_manager.pin_entry(entry_id, True)
        engine = FakeEngine({"风管": {"decision": "use", "reason": "候选更常用"}})
        summary = judge.run_conflict_judging(LANG, engine)
        self.assertEqual(summary["applied"], 0)
        self.assertEqual(summary["suggested"], 1)
        self.assertEqual(self.entries("风管"), [("gaine", "")])
        verdict = judge.verdicts_for_candidates(
            [int(item["id"]) for item in tm_manager.list_conflict_candidates(LANG)]
        )
        (suggestion,) = verdict.values()
        self.assertTrue(judge.apply_suggested_verdict(int(suggestion["id"])))
        self.assertEqual(self.entries("风管"), [("conduit d'air", "")])
        self.assertEqual(tm_manager.list_conflict_candidates(LANG), [])

    def test_undo_skips_entries_changed_after_the_verdict(self) -> None:
        self.conflict("给排水", "Plomberie", "Alimentation")
        engine = FakeEngine({"给排水": {"decision": "use", "reason": "x"}})
        summary = judge.run_conflict_judging(LANG, engine)
        entry_id = int(tm_manager.find_entry("给排水", LANG)["id"])
        with tm_manager._get_conn() as conn:
            conn.execute("UPDATE tm_entries SET target_text = 'Mon choix' WHERE id = ?", [entry_id])
        self.assertEqual(
            judge.undo_verdicts(batch_id=str(summary["batch_id"])), {"undone": 0, "skipped": 1}
        )
        self.assertEqual(self.entries("给排水"), [("Mon choix", "")])

    def test_bad_answers_become_unsure_and_missing_ones_stay_pending(self) -> None:
        self.conflict("甲", "Partie A", "A")
        self.conflict("乙", "Partie B", "B")
        self.conflict("丙", "Partie C", "C")
        engine = FakeEngine(
            {
                "甲": {"decision": "split", "reason": "x", "current_note": "同一句", "candidate_note": "同一句"},
                "乙": {"decision": "rewrite", "reason": "y", "new_target": "partie B"},
            }
        )
        summary = judge.run_conflict_judging(LANG, engine)
        self.assertEqual(summary["unsure"], 1)
        self.assertEqual(summary["applied"], 1)  # 乙 的「新译法」只差大小写 → 保留当前
        self.assertEqual(summary["no_answer"], 1)
        self.assertEqual(self.entries("甲"), [("Partie A", "")])
        self.assertEqual(self.entries("乙"), [("Partie B", "")])
        self.assertEqual(
            sorted(item["source_text"] for item in tm_manager.list_conflict_candidates(LANG)),
            ["丙", "甲"],
        )

    def test_conflicts_that_no_longer_need_a_model_are_closed_without_calling_it(self) -> None:
        self.conflict("给排水", "Plomberie", "Alimentation")
        entry_id = int(tm_manager.find_entry("给排水", LANG)["id"])
        with tm_manager._get_conn() as conn:
            conn.execute("UPDATE tm_entries SET target_text = 'Alimentation' WHERE id = ?", [entry_id])
        engine = FakeEngine({})
        summary = judge.run_conflict_judging(LANG, engine)
        self.assertEqual(engine.calls, [])
        self.assertEqual(summary["total"], 0)
        self.assertEqual(tm_manager.list_conflict_candidates(LANG), [])

    def test_failed_model_raises_and_changes_nothing(self) -> None:
        self.conflict("给排水", "Plomberie", "Alimentation")

        class Broken:
            engine_name = "broken"

            def chat(self, *, system: str, user: str) -> str:
                raise RuntimeError("boom")

        with self.assertRaises(judge.ConflictJudgeError):
            judge.run_conflict_judging(LANG, Broken())
        self.assertEqual(self.entries("给排水"), [("Plomberie", "")])
        self.assertEqual(len(tm_manager.list_conflict_candidates(LANG)), 1)

    def test_prompt_lists_all_five_choices_and_target_language(self) -> None:
        prompt = judge.build_judge_system_prompt(LANG)
        for word in ("keep", "use", "split", "rewrite", "unsure"):
            self.assertIn(word, prompt)
        self.assertIn("法文", prompt)


if __name__ == "__main__":
    unittest.main()
