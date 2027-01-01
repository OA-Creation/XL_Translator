"""Item 103 · Wave 1 · W2 复核译文闭环进化与无头缺陷清零后端单测：

1. BUG-06：failed / cancelled 且 0 产出或 0 可复核条目的任务，summary() 返回 available=False，
   并给出准确的「任务在生成译文前失败/取消，暂无可复核内容。」文案，不误报「旧任务或记录不完整」；
2. B-01：确定性短词 diff（extract_single_term_edit）精准识别长句中单处术语替换，
   排除整句重译、不连续双处改动、中文单字助词（的/了/和）与拉丁虚词误判；
3. B-01：save() 返回 term_hint（含源词定位、语言对、作用域与其余 N 处匹配），
   replace_term_in_task() 走 0 模型确定性批量替换并标记待写回，同时保护不可写行与公式占位符。
"""

from __future__ import annotations

import unittest
from typing import Any

from api.review_edit_service import ReviewEditService
from core.review_edit import store, term_diff
from tests.app_data_isolation import IsolatedAppDataTestCase


class _FakeTaskManager:
    def __init__(self, statuses: dict[str, dict[str, Any]]) -> None:
        self._statuses = statuses

    def task_status(self, task_id: str) -> dict[str, Any]:
        if task_id not in self._statuses:
            raise LookupError(f"unknown task: {task_id}")
        return dict(self._statuses[task_id])


class _FakeCadReview:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self._payload = payload or {"files": [], "target_lang": "zh", "rewrite": {"active": False}}
        self.saved: list[tuple[str, str, dict[str, str]]] = []

    def review(self, _task_id: str) -> dict[str, Any]:
        return self._payload

    def save(self, task_id: str, file_key: str, values: dict[str, str]) -> None:
        self.saved.append((task_id, file_key, dict(values)))
        for file in self._payload.get("files") or []:
            if str(file.get("key")) == file_key:
                for row in file.get("rows") or []:
                    if row["source"] in values:
                        row["translation"] = values[row["source"]]
                        row["edited"] = bool(values[row["source"]])


class TermDiffUnitTests(unittest.TestCase):
    def test_extracts_cjk_single_term_edit_in_long_sentence(self) -> None:
        before = "模块由镀锌钢管横杆、竖向栏杆以及顶部扶手组成，安装时固定在墙上。"
        after = "模块由镀锌钢管横杆、竖向护栏以及顶部扶手组成，安装时固定在墙上。"
        diff = term_diff.extract_single_term_edit(before, after)
        self.assertIsNotNone(diff)
        assert diff is not None
        self.assertEqual(diff.old_frag, "栏杆")
        self.assertEqual(diff.new_frag, "护栏")

    def test_extracts_latin_word_snapped_term_edit(self) -> None:
        before = "Install the galvanized handrail along the concrete parapet."
        after = "Install the galvanized guardrail along the concrete parapet."
        diff = term_diff.extract_single_term_edit(before, after)
        self.assertIsNotNone(diff)
        assert diff is not None
        self.assertEqual(diff.old_frag, "handrail")
        self.assertEqual(diff.new_frag, "guardrail")

    def test_rejects_whole_sentence_rewrite_and_single_char_particle(self) -> None:
        # 整句重译
        self.assertIsNone(
            term_diff.extract_single_term_edit(
                "安装镀锌钢管栏杆在墙面上。",
                "施工现场必须严格执行安全规范。",
            )
        )
        # 中文单字助词误判
        self.assertIsNone(
            term_diff.extract_single_term_edit(
                "模块由镀锌钢管的横杆以及顶部扶手组成。",
                "模块由镀锌钢管之横杆以及顶部扶手组成。",
            )
        )
        # 拉丁虚词误判
        self.assertIsNone(
            term_diff.extract_single_term_edit(
                "Install the galvanized steel frame for the rooftop platform.",
                "Install the galvanized steel frame with the rooftop platform.",
            )
        )
        # 两处不连续改动
        self.assertIsNone(
            term_diff.extract_single_term_edit(
                "模块由镀锌栏杆以及顶部扶手组成，固定在混凝土墙上。",
                "模块由镀锌护栏以及底部扶手组成，固定在混凝土墙上。",
            )
        )

    def test_replace_fragment_preserves_latin_case_and_word_boundary(self) -> None:
        updated, count = term_diff.replace_fragment_in_text(
            "Handrail height and handrail bolts (not handrails).",
            "handrail",
            "guardrail",
        )
        self.assertEqual(count, 2)
        self.assertEqual(updated, "Guardrail height and guardrail bolts (not handrails).")


class ReviewEdit103W2ServiceTests(IsolatedAppDataTestCase):
    def test_bug06_failed_and_cancelled_zero_output_tasks_unavailable_with_accurate_reason(self) -> None:
        tasks = _FakeTaskManager({
            "failed-empty-ledger": {
                "task_id": "failed-empty-ledger",
                "surface": "word",
                "state": "error",
                "terminal": True,
                "result": {"translated_files": 0, "failed_files": 2},
            },
            "failed-no-ledger": {
                "task_id": "failed-no-ledger",
                "surface": "excel",
                "state": "error",
                "terminal": True,
                "result": {"succeeded_files": 0},
            },
            "cancelled-zero-output": {
                "task_id": "cancelled-zero-output",
                "surface": "word",
                "state": "stopped",
                "terminal": True,
                "result": {"succeeded_files": 0},
            },
        })
        # 即使存在 0 条目的空 ledger（如 401 全部失败后残留的骨架），summary 也必须返回 available=False
        store.save_ledger(
            "failed-empty-ledger",
            {
                "task_id": "failed-empty-ledger",
                "surface": "word",
                "flow": "task",
                "target_lang": "zh",
                "rewritable": False,
                "reason": "state:error",
                "files": [{"key": "f1", "name": "a.docx", "output_path": "", "rows": []}],
                "rewrites": [],
            },
            None,
        )
        service = ReviewEditService(tasks, _FakeCadReview())

        for tid, expected_word in (
            ("failed-empty-ledger", "失败"),
            ("failed-no-ledger", "失败"),
            ("cancelled-zero-output", "取消"),
        ):
            summary = service.summary(tid)
            self.assertFalse(summary["available"], f"{tid} should not be available: {summary}")
            self.assertIn(expected_word, summary["reason"])
            self.assertIn("暂无可复核内容", summary["reason"])
            self.assertNotIn("旧版本", summary["reason"])
            self.assertNotIn("不完整", summary["reason"])

    def test_cad_active_rewrite_and_partial_rows_never_rejected(self) -> None:
        # 1) CAD 后台写回进行中即使瞬态读到 0 行也必须返回 rewrite 状态（防止轮询报 KeyError: 'rewrite'）
        cad_tasks = _FakeTaskManager({
            "cad-rewriting": {
                "task_id": "cad-rewriting",
                "surface": "cad",
                "state": "done",
                "terminal": True,
                "result": {},
            },
            "partial-failed": {
                "task_id": "partial-failed",
                "surface": "word",
                "state": "error",
                "terminal": True,
                "result": {},
            },
        })
        cad_service = ReviewEditService(
            cad_tasks,
            _FakeCadReview({"files": [{"key": "f1", "name": "a.dxf", "rows": []}], "target_lang": "fr", "rewrite": {"active": True}}),
        )
        page = cad_service.page("cad-rewriting")
        self.assertTrue(page["rewrite"]["active"])

        # 2) 部分失败但已有真实可复核条目（totals.rows > 0）时保持 available=True（只读可看）
        store.save_ledger(
            "partial-failed",
            {
                "task_id": "partial-failed",
                "surface": "word",
                "flow": "task",
                "target_lang": "zh",
                "rewritable": False,
                "reason": "state:error",
                "files": [
                    {
                        "key": "f1",
                        "name": "part.docx",
                        "output_path": "",
                        "rows": [{"key": "r1", "source": "Guardrail", "translation": "护栏", "review": False, "reason": "", "kept": False}],
                    }
                ],
                "rewrites": [],
            },
            None,
        )
        summary = cad_service.summary("partial-failed")
        self.assertTrue(summary["available"])
        self.assertFalse(summary["rewritable"])
        self.assertEqual(summary["totals"]["rows"], 1)

    def test_b01_save_returns_term_hint_and_zero_model_batch_replaces_remaining_rows(self) -> None:
        task_id = "task-b01-term-loop"
        tasks = _FakeTaskManager({
            task_id: {
                "task_id": task_id,
                "surface": "word",
                "state": "completed_with_issues",
                "terminal": True,
                "result": {"translated_files": 1},
            },
        })
        store.save_ledger(
            task_id,
            {
                "task_id": task_id,
                "surface": "word",
                "flow": "task",
                "target_lang": "zh",
                "rewritable": True,
                "reason": "",
                "files": [
                    {
                        "key": "f1",
                        "name": "spec.docx",
                        "path": "/projects/morocco-substation/spec.docx",
                        "output_path": "/projects/morocco-substation/out/spec.docx",
                        "output_name": "spec.docx",
                        "rows": [
                            {
                                "key": "r1",
                                "source": "Le garde-corps métallique doit être fixé au mur en béton.",
                                "translation": "金属栏杆必须牢固地固定在混凝土墙面上。",
                                "review": True,
                                "reason": "术语待确认",
                                "kept": False,
                            },
                            {
                                "key": "r2",
                                "source": "Vérifier la hauteur minimale du garde-corps sur le balcon.",
                                "translation": "核对阳台位置金属栏杆的最小安装高度。",
                                "review": True,
                                "reason": "术语待确认",
                                "kept": False,
                            },
                            {
                                "key": "r3",
                                "source": "Le garde-corps doit résister aux charges latérales.",
                                "translation": "该栏杆结构必须满足侧向荷载要求。",
                                "review": False,
                                "reason": "",
                                "kept": False,
                            },
                            {
                                "key": "r4",
                                "source": "Le garde-corps (image) est non modifiable.",
                                "translation": "此处栏杆位于不可擦除区域。",
                                "review": False,
                                "reason": "不可写",
                                "kept": False,
                                "writable": False,
                            },
                        ],
                    }
                ],
                "rewrites": [],
            },
            None,
        )
        service = ReviewEditService(tasks, _FakeCadReview())

        saved = service.save(task_id, "f1", "r1", "金属护栏必须牢固地固定在混凝土墙面上。")
        self.assertEqual(saved["pending"], 1)
        hint = saved.get("term_hint")
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertEqual(hint["old_frag"], "栏杆")
        self.assertEqual(hint["new_frag"], "护栏")
        # 跨条目共现自动反推法文源词 garde-corps，且默认作用域落在项目文件夹
        self.assertEqual(hint["source_frag"], "garde-corps")
        self.assertEqual(hint["lang_pair"], "fr-zh")
        self.assertEqual(hint["scope"], "morocco-substation")
        # 其余可写条目共 2 处（r2、r3），自动排除不可写的 r4
        self.assertEqual(hint["other_count"], 2)
        self.assertEqual([m["key"] for m in hint["other_matches"]], ["r2", "r3"])

        # 0 模型确定性批量替换其余 2 处并标记待写回
        batch = service.replace_term_in_task(
            task_id,
            hint["old_frag"],
            hint["new_frag"],
            exclude_file="f1",
            exclude_key="r1",
        )
        self.assertEqual(batch["replaced"], 2)
        self.assertEqual(batch["pending"], 3)

        edits = store.load_edits(task_id)["f1"]
        self.assertEqual(edits["r2"], "核对阳台位置金属护栏的最小安装高度。")
        self.assertEqual(edits["r3"], "该护栏结构必须满足侧向荷载要求。")
        self.assertNotIn("r4", edits)

    def test_short_source_is_not_paired_with_a_fragment_of_its_translation(self) -> None:
        """「钢筋混凝土梁」译文只改了 beam → girder：不能让整句原文配上「girder」。"""
        hint = term_diff.build_term_hint(
            before="Reinforced concrete beam",
            after="Reinforced concrete girder",
            source="钢筋混凝土梁",
            file_path="/projects/demo-site/spec.docx",
            files=[],
            edits={},
            exclude_file="f1",
            exclude_key="r1",
            source_lang="zh",
            target_lang="en",
        )
        assert hint is not None
        self.assertEqual((hint["old_frag"], hint["new_frag"]), ("beam", "girder"))
        self.assertEqual(hint["source_frag"], "")

    def test_b01_locate_source_term_finds_real_tm_entry_end_to_end(self) -> None:
        from core import tm_manager

        tm_manager.init_db()
        inserted = tm_manager.insert_manual_entry_detailed(
            "disjoncteur principal",
            "总开关",
            "fr-zh",
            usage=tm_manager.USAGE_ALWAYS,
        )
        self.assertEqual(inserted.status, "written")

        long_source = "Le disjoncteur principal doit être isolé avant toute intervention de maintenance sur le tableau."
        found = term_diff.locate_source_term(
            long_source,
            "总开关",
            other_sources=[],
            max_len=25,
            lang_pair="fr-zh",
        )
        self.assertEqual(found, "disjoncteur principal")

        # 端到端通过 ReviewEditService.save() 在单行长句无其余匹配时仍能借真实记忆库反推源词
        task_id = "task-b01-tm-reverse-lookup"
        tasks = _FakeTaskManager({
            task_id: {
                "task_id": task_id,
                "surface": "word",
                "state": "completed_with_issues",
                "terminal": True,
                "result": {"translated_files": 1},
            },
        })
        store.save_ledger(
            task_id,
            {
                "task_id": task_id,
                "surface": "word",
                "flow": "task",
                "target_lang": "zh",
                "rewritable": True,
                "reason": "",
                "files": [
                    {
                        "key": "f1",
                        "name": "manual.docx",
                        "path": "/projects/hv-station/manual.docx",
                        "output_path": "/projects/hv-station/out/manual.docx",
                        "output_name": "manual.docx",
                        "rows": [
                            {
                                "key": "r1",
                                "source": long_source,
                                "translation": "在对配电盘进行任何维护操作前必须断开总开关。",
                                "review": True,
                                "reason": "术语待确认",
                                "kept": False,
                            },
                        ],
                    }
                ],
                "rewrites": [],
            },
            None,
        )
        service = ReviewEditService(tasks, _FakeCadReview())
        saved = service.save(task_id, "f1", "r1", "在对配电盘进行任何维护操作前必须断开主断路器。")
        hint = saved.get("term_hint")
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertEqual(hint["old_frag"], "总开关")
        self.assertEqual(hint["new_frag"], "主断路器")
        self.assertEqual(hint["source_frag"], "disjoncteur principal")
        self.assertEqual(hint["lang_pair"], "fr-zh")
        self.assertEqual(hint["other_count"], 0)

    def test_b01_protects_babeldoc_formula_tokens_during_batch_replace(self) -> None:
        matches = term_diff.find_task_matches(
            files=[
                {
                    "key": "f1",
                    "rows": [
                        {
                            "key": "r1",
                            "source": "Formula {v1} value",
                            "translation": "公式 {v1} 参数",
                            "protected_tokens": ["{v1}"],
                            "writable": True,
                        }
                    ],
                }
            ],
            edits={},
            old_frag="{v1}",
            new_frag="X1",
        )
        self.assertEqual(matches, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
