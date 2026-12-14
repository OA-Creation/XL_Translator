"""记忆库体检：按原文分组送模型，结果只是建议；采纳前核对、可整批撤销。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import tm_checkup as checkup
from core import tm_manager

LANG = "zh-fr"


class FakeEngine:
    engine_name = "fake"

    def __init__(self, answers: dict[str, list[dict]] | None = None, raw: str | None = None,
                 error: Exception | None = None):
        self.answers = answers or {}
        self.raw = raw
        self.error = error
        self.calls: list[list[dict]] = []
        self.systems: list[str] = []

    def chat(self, *, system: str, user: str) -> str:
        if self.error is not None:
            raise self.error
        payload = json.loads(user)
        self.calls.append(payload)
        self.systems.append(system)
        if self.raw is not None:
            return self.raw
        out = []
        for group in payload:
            actions = self.answers.get(group["source"])
            if actions:
                out.append({"group": group["group"], "actions": actions})
        return "```json\n" + json.dumps(out, ensure_ascii=False) + "\n```"

    def sent_sources(self) -> list[str]:
        return [group["source"] for call in self.calls for group in call]


class _IsolatedTm(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.backups = root / "backups"
        for patcher in (
            patch.object(tm_manager, "DB_PATH", root / "tm.db"),
            patch.object(tm_manager, "BACKUPS_DIR", self.backups),
            patch.object(tm_manager, "_READY_DB_PATHS", set()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        tm_manager.init_db()

    def add(self, source: str, target: str, *, note: str = "", usage: str = "", scope: str = "",
            word_type: str = "auto", pinned: int = 0) -> int:
        with tm_manager._get_conn() as conn:
            cursor = conn.execute(
                """
                INSERT INTO tm_entries (source_text, source_hash, target_text, lang_pair, word_type,
                                        source_engine, pinned, note, usage, scope)
                VALUES (?, ?, ?, ?, ?, 'm', ?, ?, ?, ?)
                """,
                [source, tm_manager._match_hash(source, LANG), target, LANG, word_type, pinned,
                 note, usage, scope],
            )
            return int(cursor.lastrowid or 0)

    def row(self, entry_id: int) -> dict | None:
        with tm_manager._get_conn() as conn:
            found = tm_manager._fetch_entry(conn, entry_id)
        return dict(found) if found is not None else None

    def rows(self, source: str) -> list[tuple[str, str]]:
        with tm_manager._get_conn() as conn:
            found = conn.execute(
                "SELECT target_text, note FROM tm_entries WHERE source_text = ? ORDER BY id", [source]
            ).fetchall()
        return [(row["target_text"], row["note"]) for row in found]

    def pending(self) -> list[dict]:
        return checkup.list_findings(LANG)["findings"]


class RuleTests(_IsolatedTm):
    def test_rules_find_untranslated_code_and_bilingual_sources_without_the_model(self) -> None:
        untranslated = self.add("配电箱", "配电箱")
        code = self.add("DN50", "DN50")
        bilingual = self.add("风管 Gaine de ventilation", "Gaine de ventilation")
        self.add("风管", "gaine")
        engine = FakeEngine()
        summary = checkup.run_checkup(LANG, engine)
        self.assertEqual(summary["rule_findings"], 3)
        found = {f["entry_id"]: f for f in self.pending()}
        self.assertEqual(set(found), {untranslated, code, bilingual})
        self.assertTrue(all(f["action"] == "delete" and f["confident"] for f in found.values()))
        # 规则判了删除的条目不再送模型，只剩「风管」一组。
        self.assertEqual(engine.sent_sources(), ["风管"])

    def test_applying_a_delete_backs_up_and_undo_restores_the_same_row(self) -> None:
        entry_id = self.add("配电箱", "配电箱", note="图纸", usage="scene")
        checkup.run_checkup(LANG, FakeEngine())
        before = self.row(entry_id)
        finding = self.pending()[0]
        result = checkup.apply_findings([finding["id"]])
        self.assertEqual(result["applied"], 1)
        self.assertTrue(Path(result["backup"]).exists())
        self.assertIsNone(self.row(entry_id))
        self.assertEqual(checkup.undo_apply(result["apply_id"]), {"undone": 1, "skipped": 0})
        self.assertEqual(self.row(entry_id), before)


class ModelActionTests(_IsolatedTm):
    def test_every_action_applies_and_undo_puts_everything_back(self) -> None:
        duct = self.add("风管", "conduit d'air")
        valve = self.add("阀门", "vanne", note="通用")
        long_sentence = self.add("本工程所有风管均采用镀锌钢板制作。", "Tous les conduits sont en tôle galvanisée.", usage="always")
        scoped = self.add("说明", "Notes", scope="A1-给排水平面图.dwg")
        party_a = self.add("甲", "Partie A", note="合同")
        party_a_dup = self.add("甲", "la partie A", note="合同条款")
        axis = self.add("轴", "axe")
        engine = FakeEngine(
            {
                "风管": [{"action": "fix_target", "id": duct, "value": "gaine", "reason": "暖通里叫 gaine", "sure": True}],
                "阀门": [{"action": "fix_note", "id": valve, "value": "", "reason": "备注没区分作用", "sure": True}],
                "本工程所有风管均采用镀锌钢板制作。": [
                    {"action": "fix_usage", "id": long_sentence, "value": "segment", "reason": "整句只该整段复用", "sure": True}
                ],
                "说明": [{"action": "fix_scope", "id": scoped, "value": "", "reason": "只绑了一个文件名", "sure": False}],
                "甲": [{"action": "merge", "id": party_a_dup, "into": party_a, "reason": "两个场景重叠", "sure": True}],
                "轴": [{
                    "action": "split", "id": axis, "note": "机械转轴", "new_target": "file d'axes",
                    "new_note": "图纸轴线", "reason": "图纸轴线另有译法", "sure": False,
                }],
            }
        )
        snapshot = {entry_id: self.row(entry_id) for entry_id in (duct, valve, long_sentence, scoped, party_a, party_a_dup, axis)}
        checkup.run_checkup(LANG, engine)
        findings = self.pending()
        self.assertEqual(
            [f["action"] for f in findings],
            ["merge", "fix_target", "fix_note", "split", "fix_usage", "fix_scope"],
        )
        self.assertFalse(next(f for f in findings if f["action"] == "fix_scope")["confident"])
        result = checkup.apply_findings([f["id"] for f in findings])
        self.assertEqual(result["applied"], 6, result)
        self.assertEqual(self.rows("风管"), [("gaine", "")])
        self.assertEqual(self.rows("阀门"), [("vanne", "")])
        self.assertEqual(self.row(long_sentence)["usage"], "segment")
        self.assertEqual(self.row(scoped)["scope"], "")
        self.assertEqual(self.rows("甲"), [("Partie A", "合同")])
        self.assertEqual(self.rows("轴"), [("axe", "机械转轴"), ("file d'axes", "图纸轴线")])
        # 采纳只改建议的那一项：自动条目仍是自动条目，不会被算成「手动维护」。
        self.assertEqual(self.row(duct)["word_type"], tm_manager.AUTO_WORD_TYPE)
        self.assertEqual(tm_manager.entry_origin(dict(self.row(duct))), tm_manager.ORIGIN_AUTO)
        # 采纳后刷新了体检标记，下次「只查新增」不会再把它送去检查。
        self.assertEqual(checkup.checkup_scope(LANG)["groups_new"], 0)
        self.assertEqual(self.pending(), [])

        undone = checkup.undo_apply(result["apply_id"])
        self.assertEqual(undone, {"undone": 6, "skipped": 0})
        for entry_id, before in snapshot.items():
            self.assertEqual(self.row(entry_id), before, entry_id)
        self.assertEqual(self.rows("轴"), [("axe", "")])

    def test_two_changes_on_one_entry_both_apply_and_both_undo(self) -> None:
        duct = self.add("风管", "conduit", note="通用")
        engine = FakeEngine({"风管": [
            {"action": "fix_target", "id": duct, "value": "gaine", "reason": "术语", "sure": True},
            {"action": "fix_note", "id": duct, "value": "", "reason": "备注无用", "sure": True},
        ]})
        before = self.row(duct)
        checkup.run_checkup(LANG, engine)
        result = checkup.apply_findings([f["id"] for f in self.pending()])
        self.assertEqual(result["applied"], 2)
        self.assertEqual(self.rows("风管"), [("gaine", "")])
        checkup.undo_apply(result["apply_id"])
        self.assertEqual(self.row(duct), before)

    def test_undo_leaves_entries_the_user_changed_afterwards(self) -> None:
        duct = self.add("风管", "conduit")
        checkup.run_checkup(LANG, FakeEngine({"风管": [
            {"action": "fix_target", "id": duct, "value": "gaine", "reason": "术语", "sure": True}
        ]}))
        result = checkup.apply_findings([self.pending()[0]["id"]])
        with tm_manager._get_conn() as conn:
            conn.execute("UPDATE tm_entries SET target_text = 'gaine d''air' WHERE id = ?", [duct])
        self.assertEqual(checkup.undo_apply(result["apply_id"]), {"undone": 0, "skipped": 1})
        self.assertEqual(self.rows("风管"), [("gaine d'air", "")])

    def test_entries_changed_after_the_checkup_are_not_overwritten(self) -> None:
        duct = self.add("风管", "conduit")
        checkup.run_checkup(LANG, FakeEngine({"风管": [
            {"action": "fix_target", "id": duct, "value": "gaine", "reason": "术语", "sure": True}
        ]}))
        finding_id = self.pending()[0]["id"]
        with tm_manager._get_conn() as conn:
            conn.execute("UPDATE tm_entries SET target_text = 'conduite' WHERE id = ?", [duct])
        result = checkup.apply_findings([finding_id])
        self.assertEqual(result["applied"], 0)
        self.assertEqual(result["outcomes"], [{"id": finding_id, "outcome": "stale"}])
        self.assertEqual(self.rows("风管"), [("conduite", "")])


class ScopeTests(_IsolatedTm):
    def test_manual_entries_are_context_by_default_and_pinned_ones_never_change(self) -> None:
        manual = self.add("风管", "gaine", word_type="manual")
        auto = self.add("风管", "conduit", note="电气")
        pinned = self.add("桥架", "chemin de câbles", pinned=1)
        engine = FakeEngine({
            "风管": [
                {"action": "delete", "id": manual, "reason": "试图删手动", "sure": True},
                {"action": "merge", "id": auto, "into": manual, "reason": "重复", "sure": True},
            ],
        })
        checkup.run_checkup(LANG, engine)
        self.assertEqual(engine.sent_sources(), ["风管"])
        sent = {e["id"]: e for e in engine.calls[0][0]["entries"]}
        self.assertTrue(sent[manual]["locked"])
        self.assertFalse(sent[auto]["locked"])
        self.assertEqual([(f["action"], f["entry_id"]) for f in self.pending()], [("merge", auto)])

        engine = FakeEngine({"风管": [{"action": "fix_note", "id": manual, "value": "暖通", "reason": "补场景", "sure": True}]})
        checkup.run_checkup(LANG, engine, include_manual=True, only_new=False)
        manual_finding = next(f for f in self.pending() if f["entry_id"] == manual)
        self.assertTrue(manual_finding["manual"])
        self.assertFalse(manual_finding["confident"])  # 手动维护的建议默认不勾
        self.assertNotIn(pinned, [f["entry_id"] for f in self.pending()])

    def test_only_new_sends_just_groups_that_changed(self) -> None:
        duct = self.add("风管", "gaine")
        self.add("阀门", "vanne")
        first = FakeEngine()
        checkup.run_checkup(LANG, first)
        self.assertEqual(sorted(first.sent_sources()), ["阀门", "风管"])
        again = FakeEngine()
        summary = checkup.run_checkup(LANG, again)
        self.assertEqual(summary["groups"], 0)
        self.assertEqual(again.calls, [])
        with tm_manager._get_conn() as conn:
            conn.execute("UPDATE tm_entries SET target_text = 'conduit' WHERE id = ?", [duct])
        self.add("桥架", "chemin de câbles")
        changed = FakeEngine()
        checkup.run_checkup(LANG, changed)
        self.assertEqual(sorted(changed.sent_sources()), ["桥架", "风管"])
        everything = FakeEngine()
        checkup.run_checkup(LANG, everything, only_new=False)
        self.assertEqual(len(everything.sent_sources()), 3)
        scope = checkup.checkup_scope(LANG)
        self.assertEqual((scope["groups_all"], scope["groups_new"]), (3, 0))

    def test_applied_changes_do_not_count_as_new(self) -> None:
        duct = self.add("风管", "conduit")
        checkup.run_checkup(LANG, FakeEngine({"风管": [
            {"action": "fix_target", "id": duct, "value": "gaine", "reason": "术语", "sure": True}
        ]}))
        checkup.apply_findings([self.pending()[0]["id"]])
        self.assertEqual(checkup.checkup_scope(LANG, include_manual=True)["groups_new"], 0)


class AnswerTests(_IsolatedTm):
    def test_bad_or_overreaching_answers_are_dropped(self) -> None:
        duct = self.add("风管", "Tuyau DN50")
        other = self.add("阀门", "vanne")
        engine = FakeEngine({"风管": [
            {"action": "fix_target", "id": duct, "value": "Gaine DN80", "reason": "规格", "sure": True},
            {"action": "fix_target", "id": other, "value": "robinet", "reason": "别组的 id", "sure": True},
            {"action": "explode", "id": duct, "reason": "不认识的动作", "sure": True},
            {"action": "fix_target", "id": duct, "value": "tuyau DN50", "reason": "只差大小写", "sure": True},
            {"action": "fix_usage", "id": duct, "value": "sometimes", "reason": "无效取值", "sure": True},
        ]})
        checkup.run_checkup(LANG, engine)
        findings = self.pending()
        self.assertEqual(len(findings), 1)
        self.assertFalse(findings[0]["confident"])  # 数字变了：没把握，默认不勾
        self.assertIn("数字", findings[0]["reason"])

    def test_non_json_answer_leaves_the_group_unchecked(self) -> None:
        self.add("风管", "gaine")
        checkup.run_checkup(LANG, FakeEngine(raw="好的，我看过了，没问题。"))
        self.assertEqual(self.pending(), [])

    def test_all_batches_failing_raises_but_keeps_rule_findings_and_marks(self) -> None:
        self.add("配电箱", "配电箱")
        self.add("风管", "gaine")
        with self.assertRaises(checkup.CheckupError):
            checkup.run_checkup(LANG, FakeEngine(error=RuntimeError("连接超时")))
        self.assertEqual(len(self.pending()), 1)
        # 模型没答的组下次「只查新的」还会再送。
        self.assertEqual(checkup.checkup_scope(LANG)["groups_new"], 1)

    def test_prompt_names_the_target_language_and_sends_related_terms(self) -> None:
        self.add("风管", "gaine")
        self.add("送风管", "gaine de soufflage")
        engine = FakeEngine()
        checkup.run_checkup(LANG, engine, extra_prompt="门窗统一用 menuiserie")
        self.assertIn("法文", engine.systems[0])
        self.assertIn("menuiserie", engine.systems[0])
        groups = {group["source"]: group for group in engine.calls[0]}
        self.assertEqual(groups["送风管"]["related"], [{"source": "风管", "target": "gaine"}])
        self.assertEqual(groups["风管"]["related"], [{"source": "送风管", "target": "gaine de soufflage"}])

    def test_dismissed_findings_leave_the_list(self) -> None:
        self.add("配电箱", "配电箱")
        checkup.run_checkup(LANG, FakeEngine())
        finding_id = self.pending()[0]["id"]
        self.assertEqual(checkup.dismiss_findings([finding_id]), 1)
        self.assertEqual(self.pending(), [])


if __name__ == "__main__":
    unittest.main()
