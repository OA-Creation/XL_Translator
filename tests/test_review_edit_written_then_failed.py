"""Word、Excel 更新译文时出错，提示要和成品的真实状态一致（api/review_edit_service、core/review_edit/rewrite）。

- 成品已换成新的，之后写台账 / 清空待写回才出错：说已写回到哪些文件；再更新一次能补上记录；
- 多份文件换到一半出错：说清哪几份更新了、哪几份没有；再更新一次全部补齐；
- 一份都没换：仍说「输出文件没有改动」。
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from unittest.mock import patch

from core.review_edit import rewrite as rewrite_module
from core.review_edit import store
from tests import test_review_edit as base

UNCHANGED = "写回时出错，输出文件没有改动。请导出诊断信息反馈。"
FORMATS = (("word", ".docx", base._make_docx), ("excel", ".xlsx", base._make_xlsx))


def _disk_full(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


class WrittenThenFailedTests(base.ReviewEditHarness):
    def _translated(self, surface: str, folder: str, names: list[str], make) -> tuple[str, list[Path]]:
        """翻译一个文件夹，再把每份里的「栏杆」改掉（还没写回）。"""
        root = self.root / folder
        root.mkdir()
        for name in names:
            make(root / name)
        task_id = self._run(surface, root if len(names) > 1 else root / names[0])["task_id"]
        for file in self._page(task_id)["files"]:
            row = next(row for row in file["rows"] if row["source"] == "栏杆")
            self._edit(task_id, file["key"], row["key"], value="Guardrail")
        outputs = [Path(entry["output_path"]) for entry in store.load_ledger(task_id)["files"]]
        self.assertEqual(len(outputs), len(names))
        return task_id, outputs

    def _assert_retry_catches_up(self, task_id: str, outputs: list[Path]) -> None:
        state = self._rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        page = self._page(task_id)
        self.assertEqual(page["totals"]["pending"], 0)
        for file in page["files"]:
            row = next(row for row in file["rows"] if row["source"] == "栏杆")
            self.assertEqual((row["current"], row["applied"]), ("Guardrail", True))
        for output in outputs:
            self.assertIn(b"Guardrail", b"".join(base._parts(output).values()))
        status = self.client.get(f"/api/tasks/{task_id}").json()
        self.assertEqual(status["result"]["kpi"]["manual_edit_count"], len(outputs))

    def test_record_failure_after_the_file_is_replaced(self) -> None:
        for surface, suffix, make in FORMATS:
            for step in ("update_ledger", "save_edits"):
                with self.subTest(surface=surface, step=step):
                    task_id, [output] = self._translated(surface, f"{surface}-{step}", [f"a{suffix}"], make)
                    before = base._parts(output)
                    with patch.object(store, step, _disk_full):
                        state = self._rewrite(task_id)
                    self.assertFalse(state.get("ok"))
                    self.assertNotEqual(base._parts(output), before)
                    self.assertEqual(
                        state["message"],
                        f"译文已写回到：{output.name}，但修改记录没能更新。请确认磁盘空间足够，然后再更新一次。",
                    )
                    self._assert_retry_catches_up(task_id, [output])

    def test_failure_after_the_edits_are_cleared_does_not_suggest_a_retry(self) -> None:
        for surface, suffix, make in FORMATS:
            with self.subTest(surface=surface):
                task_id, [output] = self._translated(surface, surface, [f"a{suffix}"], make)
                with patch("api.review_edit_service.review_memory.remember", _disk_full):
                    state = self._rewrite(task_id)
                self.assertFalse(state.get("ok"))
                self.assertIn(f"译文已写回到：{output.name}，修改也已记下", state["message"])
                self.assertNotIn("再更新一次", state["message"])
                self.assertEqual(self._page(task_id)["totals"]["pending"], 0)

    def test_failure_halfway_names_updated_and_untouched_files(self) -> None:
        for surface, suffix, make in FORMATS:
            with self.subTest(surface=surface):
                names = [f"{letter}{suffix}" for letter in "abc"]
                task_id, outputs = self._translated(surface, surface, names, make)
                before = [base._parts(output) for output in outputs]
                state = self._fail_on_replace(task_id, outputs[1])
                self.assertFalse(state.get("ok"))
                self.assertEqual([base._parts(o) == b for o, b in zip(outputs, before, strict=True)], [False, True, True])
                self.assertIn(
                    f"已更新：{outputs[0].name}；没有更新：{outputs[1].name}、{outputs[2].name}。", state["message"]
                )
                self.assertNotIn("没有改动", state["message"])
                self._assert_retry_catches_up(task_id, outputs)

    def test_failure_before_any_file_is_replaced_keeps_the_old_message(self) -> None:
        for surface, suffix, make in FORMATS:
            with self.subTest(surface=surface):
                task_id, outputs = self._translated(surface, surface, [f"a{suffix}", f"b{suffix}"], make)
                before = [base._parts(output) for output in outputs]
                state = self._fail_on_replace(task_id, outputs[0])
                self.assertEqual(state["message"], UNCHANGED)
                self.assertEqual([base._parts(output) for output in outputs], before)
                self.assertEqual(self._page(task_id)["totals"]["pending"], 2)

    def _fail_on_replace(self, task_id: str, target: Path) -> dict:
        real = os.replace

        def replace(source, destination):
            if Path(destination) == target:
                _disk_full()
            real(source, destination)

        with patch.object(rewrite_module.os, "replace", replace):
            return self._rewrite(task_id)
