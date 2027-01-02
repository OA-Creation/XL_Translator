"""「更新译文」以后，任务详情里逐文件的那一行也要跟着换：都复核完了不能还写「已生成 · 需复核」。"""

from __future__ import annotations

from pathlib import Path

from docx import Document
from openpyxl import Workbook

from tests.test_review_edit import OVERRIDE, ReviewEditHarness

SOURCE = "本工程钢筋保护层厚度为 25 mm"


def _make(path: Path) -> None:
    if path.suffix == ".docx":
        document = Document()
        document.add_paragraph(SOURCE)
        document.save(path)
        return
    workbook = Workbook()
    workbook.active["A1"] = SOURCE
    workbook.save(path)


class FileStatusAfterRewriteTests(ReviewEditHarness):
    def _task(self, task_id: str) -> dict:
        return self.client.get(f"/api/tasks/{task_id}").json()

    def _marks(self, task_id: str) -> tuple[int, int]:
        """（界面读的逐文件结果里还剩几处待复核，结果清单里同一份文件的）"""
        task = self._task(task_id)
        file = task["file_progress"]["files"][0]
        entry = next(item for item in task["result"]["file_results"] if item.get("file_id") == file["file_id"])
        self.assertEqual(file["state"], "generated")
        return tuple(
            len([x for x in value.get("issues") or [] if x.get("severity") == "needs_review"]) + int(value.get("review_count") or 0)
            for value in (file["result"], entry)
        )

    def _check(self, surface: str, name: str, *, restart: bool, edit: dict | None = None) -> None:
        path = self.root / name
        _make(path)
        OVERRIDE[SOURCE] = "Enrobage des aciers : 52 mm"
        task_id = self._run(surface, path)["task_id"]
        self.assertEqual(self._marks(task_id), (1, 1))
        file_key, row = self._row(self._page(task_id), SOURCE)
        self._edit(task_id, file_key, row["key"], **(edit or {"value": "Enrobage des aciers : 25 mm"}))
        if restart:
            manager = self.client.app.state.task_manager
            with manager._lock:
                manager._tasks.pop(task_id)
        before = self._task(task_id)["file_progress"]["revision"]
        self.assertTrue(self._rewrite(task_id).get("ok"))
        self.assertEqual(self._marks(task_id), (0, 0))
        self.assertGreater(self._task(task_id)["file_progress"]["revision"], before)

    def test_word(self) -> None:
        self._check("word", "a.docx", restart=False)

    def test_word_after_a_restart(self) -> None:
        self._check("word", "a.docx", restart=True)

    def test_excel_after_a_restart(self) -> None:
        self._check("excel", "a.xlsx", restart=True)

    def test_word_kept_in_the_source_language(self) -> None:
        """成品体检会再报一次「仍存在未译源文」，那是用户自己定的，文件行也不算。"""
        self._check("word", "a.docx", restart=False, edit={"keep_source": True})

    def test_same_names_in_two_folders_keep_what_is_left(self) -> None:
        other = "本工程模板支撑间距为 90 cm"
        for restart in (False, True):
            with self.subTest(restart=restart):
                root = self.root / f"batch{restart}"
                for folder in ("A", "B"):
                    (root / folder).mkdir(parents=True)
                    document = Document()
                    document.add_paragraph(SOURCE)
                    if folder == "B":
                        document.add_paragraph(other)
                    document.save(root / folder / "a.docx")
                OVERRIDE.update({SOURCE: "Enrobage des aciers : 52 mm", other: "Espacement des étais : 70 cm"})
                task_id = self._run("word", root)["task_id"]
                page = self._page(task_id)
                for file in page["files"]:
                    row = next(row for row in file["rows"] if row["source"] == SOURCE)
                    self._edit(task_id, file["key"], row["key"], value="Enrobage des aciers : 25 mm")
                if restart:
                    manager = self.client.app.state.task_manager
                    with manager._lock:
                        manager._tasks.pop(task_id)
                self.assertTrue(self._rewrite(task_id).get("ok"))
                left = {
                    Path(file["relative_path"]).parts[0]: len(file["result"].get("issues") or [])
                    for file in self._task(task_id)["file_progress"]["files"]
                }
                self.assertEqual(left, {"A": 0, "B": 1})
