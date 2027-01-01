"""「复核译文」导出的表格：不同文件夹里的同名文件分得清，导回来各改各的。"""

from __future__ import annotations

import base64
import io
from itertools import product
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from openpyxl import Workbook, load_workbook

from api.review_edit_service import ReviewEditService
from api.task_contracts import TaskInputError
from core.formats.pdf.review_edit import pdf_ledger
from core.review_edit import workbook_changes
from tests.test_review_edit import ReviewEditHarness
from tests.test_review_edit_same_names import _make

SUFFIXES = {"excel": ".xlsx", "word": ".docx", "ext:text": ".txt", "cad": ".dxf"}
OWN = {"s1": "第一份文件里的说明", "s2": "第二份文件里的要求"}


class SameNameImportTests(ReviewEditHarness):
    def _import(self, task_id: str, workbook):
        buffer = io.BytesIO()
        workbook.save(buffer)
        return self.client.post(
            f"/api/tasks/{task_id}/review-edit/import", json={"data": base64.b64encode(buffer.getvalue()).decode()}
        )

    def _shown(self, task_id: str) -> list[dict[str, str]]:
        return [{row["source"]: row["current"] for row in file["rows"]} for file in self._page(task_id)["files"]]

    def _start(self, surface: str, spaced: bool = False):
        root = self.root / f"{surface.replace(':', '-')}-{spaced}"
        for folder, text in OWN.items():
            # 第一份的文件夹名以空格开头：导入时会去掉首尾空白，仍要对得上。
            _make(root / folder.replace("s1", " s1") / f"{' ' if spaced and folder == 's1' else ''}a{SUFFIXES[surface]}", text)
        task_id = self._run(surface, root)["task_id"]
        table = self.client.get(f"/api/tasks/{task_id}/review-edit/export").content
        return task_id, load_workbook(io.BytesIO(table))

    def test_each_edit_reaches_its_own_file(self) -> None:
        for surface, spaced in product(SUFFIXES, (False, True)):  # spaced：第一份叫「 a」，第二份叫「a」
            with self.subTest(surface=surface, spaced=spaced):
                task_id, workbook = self._start(surface, spaced)
                railing = f"Railing {spaced}"  # 两轮用不同的字：图纸改过的会记进记忆库，下一轮会用到
                column = 2 if surface == "cad" else 3
                for row in workbook["全部译文"].iter_rows(min_row=2):
                    if row[1].value in OWN.values():
                        row[column].value = f"By hand {row[1].value[1]}"
                    elif row[1].value == "栏杆" and "s1" in row[0].value:
                        row[column].value = railing
                self.assertEqual(self._import(task_id, workbook).status_code, 200)
                first, second = self._shown(task_id)
                self.assertEqual((first[OWN["s1"]], second[OWN["s2"]]), ("By hand 一", "By hand 二"))
                self.assertEqual(first["栏杆"], railing)
                # Word、Excel 的同一句整个任务只有一个译文；文本和图纸各是各的
                self.assertEqual(second["栏杆"] == railing, surface in ("excel", "word"))

    def test_an_older_table_with_bare_names_is_refused(self) -> None:
        for surface, spaced in product(SUFFIXES, (False, True)):  # spaced：第一份叫「 a」，第二份叫「a」
            with self.subTest(surface=surface, spaced=spaced):
                task_id, workbook = self._start(surface, spaced)
                before = self._shown(task_id)
                for sheet in (workbook["需复核"], workbook["全部译文"]):
                    for row in sheet.iter_rows(min_row=2):
                        row[0].value = Path(row[0].value).name.strip()
                        if row[1].value == OWN["s2"]:
                            row[2 if surface == "cad" else 3].value = "By hand"
                answer = self._import(task_id, workbook)
                self.assertEqual(answer.status_code, 422, answer.text)
                self.assertIn(f"分不清「a{SUFFIXES[surface]}」改的是哪一份，没有导入。请重新导出一份表格", answer.text)
                self.assertEqual(self._shown(task_id), before)

    def test_a_drawing_whose_record_is_gone_does_not_hide_its_twin(self) -> None:
        task_id, workbook = self._start("cad")
        Path(self._page(task_id)["files"][1]["key"]).unlink()
        for row in workbook["全部译文"].iter_rows(min_row=2):
            if row[1].value == OWN["s1"]:
                row[2].value = "New table"
        self.assertEqual(self._import(task_id, workbook).status_code, 200)
        self.assertEqual(self._shown(task_id)[0][OWN["s1"]], "New table")


def _pdf_import(rows: list[tuple[str, str, str, str]]) -> dict[tuple[str, str], str]:
    """两份同名 PDF，位置编号相同、原文不同；s1 的 B0001 不能改写。``rows``：文件、位置、原文、改成。"""
    def row(source: str, writable: bool = True) -> dict:
        return {"key": "p1:B0001", "row_id": "B0001", "page": 1, "source": source, "current": "Old", "writable": writable}

    files = [
        {"key": "k1", "name": "a.pdf", "path": "/p/s1/a.pdf", "rows": [row("第一份", False)]},
        {"key": "k2", "name": "a.pdf", "path": "/p/s2/a.pdf", "rows": [row("第二份")]},
    ]
    workbook = Workbook()
    workbook.active.append(["文件", "位置", "原文", "模型译文", "改成"])
    for name, location, source, edited in rows:
        workbook.active.append([name, location, source, "Old", edited])
    buffer = io.BytesIO()
    workbook.save(buffer)
    saved: dict[tuple[str, str], str] = {}
    service = ReviewEditService(MagicMock(), MagicMock())
    with (
        patch.object(service, "_status", return_value={"surface": "pdf"}),
        patch.object(service, "_ledger", return_value={"flow": "pdf_pages", "files": files}),
        patch.object(service, "page", return_value={"kind": "pdf", "files": files}),
        patch.object(service, "save", lambda _task, file, key, value: saved.update({(file, key): value})),
    ):
        result = service.import_workbook("task", buffer.getvalue())
    saved["skipped", ""] = str(result.get("skipped", 0))
    return saved


def test_pdf_rows_reach_the_file_they_name() -> None:
    place = pdf_ledger.format_export_location({"key": "p1:B0001", "row_id": "B0001", "page": 1})
    rows = [("s1/a.pdf", place, "第一份", "Not writable"), ("s2/a.pdf", place, "第二份", "By hand")]
    assert _pdf_import(rows) == {("k2", "p1:B0001"): "By hand", ("skipped", ""): "1"}
    with pytest.raises(TaskInputError):
        _pdf_import([("a.pdf", place, "第二份", "By hand")])


def test_labels_are_plain_names_unless_they_repeat() -> None:
    files = [("1", "a.txt", "/p/x/a.txt"), ("2", "a.txt", "/p/y/a.txt"), ("3", "b.txt", "/p/b.txt"), ("4", "a.txt", "")]
    assert workbook_changes.file_labels(files) == {"1": "x/a.txt", "2": "y/a.txt", "3": "b.txt", "4": "a.txt"}
    spaced = workbook_changes.file_labels([("1", "a.txt", "/p/ x/a.txt"), ("2", "a.txt", "/p/x/a.txt")])
    assert spaced == {"1": "x/a.txt", "2": "x/a.txt (2)"}, "去掉首尾空白后也不能撞名"
    nested = workbook_changes.file_labels([("1", "a.txt", "/p/a.txt"), ("2", "a.txt", "/p/y/a.txt")])
    assert nested == {"1": "p/a.txt", "2": "p/y/a.txt"}, "同名的都不能只写文件名"
