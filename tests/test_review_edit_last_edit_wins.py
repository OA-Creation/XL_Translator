"""「复核译文」：Word、Excel 的同一句在几个文件里都有时，译文是共用的，以用户最后改的那次为准。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from core.review_edit import store
from core.review_edit.rewrite import plan_edits
from tests.test_review_edit import IsolatedAppDataTestCase, ReviewEditHarness, _parts
from tests.test_review_edit_same_names import _make

SHARED = "栏杆"
SUFFIXES = {"word": ".docx", "excel": ".xlsx"}


class LastEditWinsTests(ReviewEditHarness):
    def _start(self, surface: str, case: str) -> str:
        """a、z 两个文件都有「栏杆」；记录里 a 在前、z 在后。"""
        root = self.root / f"{case}-{surface}"
        for name in "az":
            _make(root / f"{name}{SUFFIXES[surface]}", f"{name} 文件自己的说明")
        task_id = self._run(surface, root)["task_id"]
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        self.assertEqual([Path(entry["path"]).stem for entry in ledger["files"]], ["a", "z"])
        self.model = next(row["translation"] for row in ledger["files"][0]["rows"] if row["key"] == SHARED)
        return task_id

    def _change(self, task_id: str, name: str, value: str = "", **flags: bool) -> None:
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        file_key = next(entry["key"] for entry in ledger["files"] if Path(entry["path"]).stem == name)
        self._edit(task_id, file_key, SHARED, value=value, **flags)

    def _update(self, task_id: str, expected: str, *others: str) -> None:
        """更新成功，两份成品和两个文件的复核页都是 ``expected``。"""
        state = self._rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        for entry in ledger["files"]:
            text = str(_parts(Path(entry["output_path"])))
            self.assertIn(expected, text)
            for other in others:
                self.assertNotIn(other, text)
        self.assertEqual(self._shown(task_id), [expected, expected])

    def _shown(self, task_id: str) -> list[str]:
        return [row["current"] for file in self._page(task_id)["files"] for row in file["rows"] if row["key"] == SHARED]

    def test_the_last_edit_wins_in_either_order(self) -> None:
        for surface in SUFFIXES:
            for first, last in ("za", "az"):
                with self.subTest(surface=surface, last=last):
                    task_id = self._start(surface, f"order-{last}")
                    self._change(task_id, first, "Older value")
                    self._change(task_id, last, "Newer value")
                    self._update(task_id, "Newer value", "Older value")
                    self.assertEqual(self._page(task_id)["rewrite"]["count"], 1, "没写进成品的那次不能算数")

    def test_editing_again_after_an_update(self) -> None:
        for surface in SUFFIXES:
            with self.subTest(surface=surface):
                task_id = self._start(surface, "again")
                self._change(task_id, "z", "Round one")
                self._update(task_id, "Round one")
                self._change(task_id, "a", "Round two")
                self._update(task_id, "Round two", "Round one")
                self._change(task_id, "z", "Round three")
                self._change(task_id, "a", "Round four")
                self._update(task_id, "Round four", "Round two", "Round three")
                # 在另一个文件里改回模型译文，也是最后一次修改
                self._change(task_id, "z", self.model)
                self._update(task_id, self.model, "Round four")

    def test_typing_the_current_text_again_counts_as_the_last_edit(self) -> None:
        task_id = self._start("word", "back")
        self._change(task_id, "z", "Older value")
        self._change(task_id, "a", self.model)
        self._update(task_id, self.model, "Older value")

    def test_undo_brings_back_the_other_edit(self) -> None:
        task_id = self._start("word", "undo")
        self._change(task_id, "z", "Kept value")
        self._change(task_id, "a", "Undone value")
        self._change(task_id, "a", undo=True)
        self._update(task_id, "Kept value", "Undone value")

    def test_no_problem_does_not_discard_a_real_edit(self) -> None:
        task_id = self._start("word", "confirmed")
        self._change(task_id, "z", "Real edit")
        self._change(task_id, "a", confirm=True)
        self._update(task_id, "Real edit")

    def test_the_order_is_on_disk_and_older_versions_can_read_it(self) -> None:
        # 先后存在 edits.json 里，重开软件后还在；v11.4.2 只读 files，再存一次会去掉 order
        task_id = self._start("word", "disk")
        self._change(task_id, "z", "Older value")
        self._change(task_id, "a", "Newer value")
        path = store.task_dir(task_id) / store.EDITS_NAME
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], 1)
        self.assertEqual([list(item.values()) for item in saved["files"].values()], [["Older value"], ["Newer value"]])
        self.assertEqual(saved["order"], [[key, SHARED] for key in saved["files"]])
        del saved["order"]
        path.write_text(json.dumps(saved), encoding="utf-8")
        self._update(task_id, "Older value", "Newer value")  # 没有先后：和 v11.4.2 一样取排在后面的文件

    def test_old_records_with_two_applied_values(self) -> None:
        # v11.4.2 写回后两个文件记着不同的值，成品里是后面那个文件的
        task_id = self._start("word", "old")
        self._change(task_id, "z", "In the output")
        self._update(task_id, "In the output")
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        for row in ledger["files"][0]["rows"]:
            if row["key"] == SHARED:
                row["applied"] = "Never written"
        store.update_ledger(task_id, ledger)
        self.assertEqual(self._shown(task_id), ["In the output"] * 2)
        self._change(task_id, "a", "Never written")
        self._update(task_id, "Never written", "In the output")


def test_files_with_their_own_translations_are_not_mixed() -> None:
    # PPT、文本、字幕每个文件各翻各的，不共用
    ledger = {"flow": "core", "files": [{"key": k, "path": k, "rows": [{"key": "s", "translation": "T"}]} for k in "az"]}
    planned = plan_edits(ledger, {"a": {"s": "A"}, "z": {"s": "Z"}}, [("z", "s"), ("a", "s")])
    assert planned["files"] == {"a": {"s": "A"}, "z": {"s": "Z"}}


def _child(root: Path, first: bool) -> None:
    """第一个进程翻译、先改 z 再改 a，不收尾直接退出；第二个进程更新，再改一轮。"""
    case = LastEditWinsTests()
    with patch.object(IsolatedAppDataTestCase, "setUp", lambda self: None):  # 数据目录由父进程用环境变量指定
        case.setUp()
    case.root = root
    tasks = root / "tasks.json"
    if first:
        started = {surface: case._start(surface, "reopen") for surface in SUFFIXES}
        for task_id in started.values():
            case._change(task_id, "z", "Before closing, older")
            case._change(task_id, "a", "Before closing, newer")
        tasks.write_text(json.dumps(started), encoding="utf-8")
    else:
        for task_id in json.loads(tasks.read_text(encoding="utf-8")).values():
            case._update(task_id, "Before closing, newer", "Before closing, older")
            case._change(task_id, "z", "After reopening, older")
            case._change(task_id, "a", "After reopening, newer")
            case._update(task_id, "After reopening, newer", "Before closing", "After reopening, older")
    print("CHILD DONE", flush=True)
    os._exit(0)


def test_the_last_edit_still_wins_after_reopening(tmp_path: Path) -> None:
    env = {**os.environ, "TRANSLATOR_APP_DATA_DIR": str(tmp_path / "data"), "PYTHONIOENCODING": "utf-8"}
    for first in (True, False):
        code = f"from pathlib import Path; from {__name__} import _child; _child(Path({str(tmp_path)!r}), {first})"
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
            env={**env, "PYTHONHASHSEED": "1" if first else "2"},
            capture_output=True, text=True, encoding="utf-8", timeout=180,
        )
        assert "CHILD DONE" in result.stdout, result.stderr[-3000:]
