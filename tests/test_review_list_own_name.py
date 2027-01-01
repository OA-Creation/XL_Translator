"""「需复核清单.txt」直接写在源文件夹里时：不盖掉用户的同名文件和别的任务的清单，也不会被「文本」当成原文。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from core.adapter_runner import REVIEW_LIST_NAME
from tests.test_review_edit import OVERRIDE, ReviewEditHarness

FIRST, SECOND = "第一份文件里没有翻出来的句子。", "第二份文件里没有翻出来的句子。"


class ReviewListNameTests(ReviewEditHarness):
    def _list(self, status: dict) -> Path:
        return Path(status["result"]["review"]["report_path"])

    def test_every_task_keeps_its_own_list(self) -> None:
        OVERRIDE.update({FIRST: FIRST, SECOND: SECOND})  # 模型原样退回：需复核
        folder = self.root / "project"
        folder.mkdir()
        mine = folder / REVIEW_LIST_NAME
        mine.write_text("我自己的备注", encoding="utf-8")
        (folder / "one.srt").write_text(f"1\n00:00:01,000 --> 00:00:02,000\n{FIRST}\n", encoding="utf-8")
        (folder / "two.txt").write_text(f"栏杆\n\n{SECOND}\n", encoding="utf-8")
        first = self._run("ext:subtitle", folder / "one.srt")
        second = self._run("ext:text", folder / "two.txt")
        self.assertEqual(mine.read_text(encoding="utf-8"), "我自己的备注")
        self.assertIn(FIRST, self._list(first).read_text(encoding="utf-8-sig"))
        self.assertIn(SECOND, self._list(second).read_text(encoding="utf-8-sig"))

        scan = self.client.post("/api/sources/scan", json={"surface": "ext:text", "path": str(folder)}).json()
        # 用户自己的那份照常列出；软件写的两份清单不列
        self.assertEqual([Path(item["path"]).name for item in scan["items"]], ["two.txt", REVIEW_LIST_NAME])

        # 改了译文再更新：任务详情仍指向它自己那份清单，改到一处需复核都没有、再改回去也一样
        for value in ("Site notes", SECOND):
            file_key, row = self._row(self._page(second["task_id"]), SECOND)
            self._edit(second["task_id"], file_key, row["key"], value=value)
            self.assertTrue(self._rewrite(second["task_id"])["ok"])
            after = self.client.get(f"/api/tasks/{second['task_id']}").json()
            self.assertEqual(self._list(after), self._list(second))

    def test_a_list_that_cannot_be_finished_leaves_nothing_behind(self) -> None:
        OVERRIDE[FIRST] = FIRST
        source = self.root / "project" / "one.srt"
        source.parent.mkdir()
        source.write_text(f"1\n00:00:01,000 --> 00:00:02,000\n{FIRST}\n", encoding="utf-8")
        real = Path.open

        def full(path: Path, *args, **kwargs):
            handle = real(path, *args, **kwargs)
            if path.name != REVIEW_LIST_NAME:
                return handle
            broken = MagicMock(wraps=handle)
            broken.__enter__.return_value = broken
            broken.__exit__.side_effect = lambda *_: handle.close()
            broken.write.side_effect = OSError(28, "no space")
            return broken

        with patch.object(Path, "open", full):
            self._run("ext:subtitle", source)
        self.assertFalse((source.parent / REVIEW_LIST_NAME).exists())
