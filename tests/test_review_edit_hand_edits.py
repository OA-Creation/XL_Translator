"""「复核译文」：用户亲手改的译文，只能被他后来亲手改的换掉。能改动待写回修改的入口，一个入口至少一条：

改一条、改回模型译文、撤销一条（test_review_edit_last_edit_wins.py）；没问题、保留原文、撤销全部、导入表格、
替换其余几处、按要求重译的「一起改」（这里）。按要求重译「确定」走的就是改一条。
"""

from __future__ import annotations

import base64
import io
from pathlib import Path

from openpyxl import load_workbook

from core.review_edit import store, workbook_changes
from tests import test_review_edit_last_edit_wins as shared

SHARED = shared.SHARED


class HandEditTests(shared.ReviewEditHarness):
    _start = shared.LastEditWinsTests._start
    _change = shared.LastEditWinsTests._change
    _update = shared.LastEditWinsTests._update
    _shown = shared.LastEditWinsTests._shown

    # ── 没问题、保留原文、撤销全部 ──

    def test_no_problem_never_changes_the_text(self) -> None:
        for surface in shared.SUFFIXES:
            for edited, confirmed in ("za", "az", "aa"):
                with self.subTest(surface=surface, edited=edited, confirmed=confirmed):
                    task_id = self._start(surface, f"fine-{edited}{confirmed}")
                    self._change(task_id, edited, "By hand")
                    self._change(task_id, confirmed, confirm=True)  # 还没写回
                    self._update(task_id, "By hand")
                    self._change(task_id, confirmed, confirm=True)  # 已经写回
                    self.assertEqual(self._shown(task_id), ["By hand"] * 2)
                    self._change(task_id, "a", "Another by hand")
                    self._update(task_id, "Another by hand")

    def test_no_problem_stored_by_an_older_version(self) -> None:
        # v11.4.2 会把「没问题」存在已写回过的句子上
        task_id = self._start("word", "fine-old")
        self._change(task_id, "z", "By hand")
        self._update(task_id, "By hand")
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        store.save_edits(task_id, {entry["key"]: {SHARED: store.CONFIRMED} for entry in ledger["files"]})
        self.assertEqual(self._shown(task_id), ["By hand"] * 2)
        self._update(task_id, "By hand")

    def test_no_problem_after_going_back_to_the_model_text(self) -> None:
        task_id = self._start("word", "fine-model")
        self._change(task_id, "z", "By hand")
        self._update(task_id, "By hand")
        self._change(task_id, "a", self.model)
        self._change(task_id, "z", confirm=True)
        self._update(task_id, self.model, "By hand")
        self.assertTrue(all(row["confirmed"] for row in self._rows(task_id)))

    def test_keep_source_and_a_later_edit(self) -> None:
        task_id = self._start("word", "keep")
        self._change(task_id, "z", "By hand")
        self._change(task_id, "a", keep_source=True)
        self.assertTrue(all(row["kept"] for row in self._rows(task_id)))
        self._change(task_id, "z", "Later by hand")
        self._update(task_id, "Later by hand", "By hand")

    def test_undo_all_goes_back_to_what_is_in_the_output(self) -> None:
        task_id = self._start("word", "undo-all")
        self._change(task_id, "z", "In the output")
        self._update(task_id, "In the output")
        self._change(task_id, "a", "Dropped")
        self.assertEqual(self._shown(task_id), ["Dropped"] * 2)
        self.client.delete(f"/api/tasks/{task_id}/review-edit/edits")
        self.assertEqual(self._shown(task_id), ["In the output"] * 2)

    def test_saving_answers_with_the_text_now_stored(self) -> None:
        task_id = self._start("word", "answer")
        self._change(task_id, "z", "In the output")
        self._update(task_id, "In the output")
        url, body = f"/api/tasks/{task_id}/review-edit/edits", {"file": self._page(task_id)["files"][0]["key"], "key": SHARED}
        for change, current, kept in (
            ({"value": " Typed "}, "Typed", False), ({"undo": True}, "In the output", False), ({"keep_source": True}, SHARED, True),
        ):
            answer = self.client.put(url, json={**body, **change}).json()
            self.assertEqual((answer["current"], answer["kept"]), (current, kept))
            row = next(row for row in self._rows(task_id) if row["key"] == SHARED)
            self.assertEqual((row["current"], row["kept"]), (current, kept))

    # ── 导入表格 ──

    def _export(self, task_id: str) -> bytes:
        return self.client.get(f"/api/tasks/{task_id}/review-edit/export").content

    def _fill(self, table: bytes, cells: dict[str, str], *, source: str = SHARED, sheet: int = 1) -> bytes:
        """在表里改「改成」：``{文件名: 译文}``。"""
        workbook = load_workbook(io.BytesIO(table))
        for row in workbook.worksheets[sheet].iter_rows(min_row=2):
            if row[1].value == source and Path(row[0].value).stem in cells:
                row[3].value = cells[Path(row[0].value).stem]
        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def _import(self, task_id: str, table: bytes) -> int:
        body = {"data": base64.b64encode(table).decode()}
        response = self.client.post(f"/api/tasks/{task_id}/review-edit/import", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["rows"]

    def _filled(self, table: bytes) -> list[str | None]:
        return [row[3] for row in load_workbook(io.BytesIO(table)).worksheets[1].iter_rows(values_only=True) if row[1] == SHARED]

    def test_only_the_edited_row_is_filled_in_the_export(self) -> None:
        task_id = self._start("word", "export")
        self._change(task_id, "z", "By hand")
        self.assertEqual(self._filled(self._export(task_id)), [None, "By hand"])
        self._update(task_id, "By hand")
        self.assertEqual(self._filled(self._export(task_id)), [None, "By hand"])
        self.assertEqual(self._import(task_id, self._export(task_id)), 0)

    def test_importing_the_same_table_twice(self) -> None:
        for surface in shared.SUFFIXES:
            for both in (False, True):
                with self.subTest(surface=surface, both=both):
                    task_id = self._start(surface, f"twice-{both}")
                    self._change(task_id, "z", "First")
                    if both:  # 两行都亲手改过：导出时两行都填着旧译文
                        self._change(task_id, "a", "First")
                    self._update(task_id, "First")
                    table = self._fill(self._export(task_id), {"z": "Second"})
                    self.assertEqual(self._import(task_id, table), 1)
                    self._update(task_id, "Second", "First")
                    table = self._fill(table, {"a": "Own words"}, source="a 文件自己的说明")
                    self.assertEqual(self._import(task_id, table), 1)
                    self._update(task_id, "Second", "First")

    def test_an_edit_made_after_the_import_stays(self) -> None:
        task_id = self._start("word", "after-import")
        table = self._fill(self._export(task_id), {"z": "From the table"})
        self.assertEqual(self._import(task_id, table), 1)
        self._update(task_id, "From the table")
        self._change(task_id, "a", "Later by hand")
        self.assertEqual(self._import(task_id, table), 0)
        self._update(task_id, "Later by hand", "From the table")
        self.assertEqual(self._import(task_id, table), 0)
        # 在同一张表里又改了一次，是新的修改
        self.assertEqual(self._import(task_id, self._fill(table, {"z": "Changed again"})), 1)
        self._update(task_id, "Changed again")

    def test_changing_a_cell_back_to_what_was_exported(self) -> None:
        for surface in shared.SUFFIXES:
            for updated in (False, True):
                with self.subTest(surface=surface, updated=updated):
                    task_id = self._start(surface, f"cell-back-{updated}")
                    self._change(task_id, "z", "Value one")
                    self._update(task_id, "Value one")
                    table = self._export(task_id)
                    self.assertEqual(self._import(task_id, self._fill(table, {"z": "Value two"})), 1)
                    if updated:
                        self._update(task_id, "Value two", "Value one")
                    self.assertEqual(self._import(task_id, table), 1)
                    self.assertEqual(self._shown(task_id), ["Value one"] * 2)
                    if updated:  # 没更新过的，成品里本来就是它，没有要写的
                        self._update(task_id, "Value one", "Value two")
                    # 同一张表再导入一次不算修改，之后在软件里改的也不盖回去
                    self.assertEqual(self._import(task_id, table), 0)
                    self._change(task_id, "a", "Later by hand")
                    self.assertEqual(self._import(task_id, table), 0)
                    self._update(task_id, "Later by hand", "Value one")

    def test_importing_again_after_undoing(self) -> None:
        task_id = self._start("word", "import-undo")
        table = self._fill(self._export(task_id), {"z": "From the table"})
        self.assertEqual(self._import(task_id, table), 1)
        self.client.delete(f"/api/tasks/{task_id}/review-edit/edits")
        self.assertEqual(self._import(task_id, table), 1)
        self._update(task_id, "From the table")

    def test_a_table_without_the_record_still_imports(self) -> None:
        # 以前版本导出的，或复制到新表里的
        task_id = self._start("word", "old-table")
        workbook = load_workbook(io.BytesIO(self._fill(self._export(task_id), {"z": "From the table"})))
        del workbook[workbook_changes.SHEET]
        buffer = io.BytesIO()
        workbook.save(buffer)
        self.assertEqual(self._import(task_id, buffer.getvalue()), 1)
        self._update(task_id, "From the table")

    # ── 成批改 ──

    def _rows(self, task_id: str) -> list[dict]:
        return [row for file in self._page(task_id)["files"] for row in file["rows"] if row["key"] == SHARED]

    def test_replacing_a_term_starts_from_the_words_by_hand(self) -> None:
        for name in "az":
            with self.subTest(edited=name):
                task_id = self._start("word", f"term-{name}")
                self._change(task_id, name, "My own steel handrail")
                service = self.client.app.state.review_edit
                service.replace_term_in_task(task_id, "handrail", "guardrail")
                self._update(task_id, "My own steel guardrail", self.model)

    def test_the_term_hint_starts_from_the_words_by_hand(self) -> None:
        # 界面点「替换其余几处」存的就是提示里算好的 after
        task_id = self._start("word", "hint")
        self._change(task_id, "a", "My own steel handrail")
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        other, own = ledger["files"][0]["key"], "a 文件自己的说明"
        self._edit(task_id, other, own, value="Notes about the handrail")
        body = {"file": other, "key": own, "value": "Notes about the guardrail"}
        hint = self.client.put(f"/api/tasks/{task_id}/review-edit/edits", json=body).json()["term_hint"]
        self.assertEqual([match["after"] for match in hint["other_matches"]], ["My own steel guardrail"] * 2)

    def test_changing_similar_rows_leaves_the_words_by_hand(self) -> None:
        for name, other in ("az", "za"):
            with self.subTest(edited=name):
                task_id = self._start("word", f"adopt-{name}")
                ledger = store.load_ledger(task_id)
                assert ledger is not None
                keys = {Path(entry["path"]).stem: entry["key"] for entry in ledger["files"]}
                own = "a 文件自己的说明"
                # 模型已经答好：两行都给了新译文；这之后用户才亲手改
                items = [
                    {"file": key, "key": SHARED, "current": self.model, "translation": "From the model"} for key in keys.values()
                ]
                ask = {"file": keys["a"], "key": own, "state": "ready", "request": "x", "batch": {"state": "ready", "items": items}}
                store.save_asks(task_id, {f"{keys['a']}\0{own}": ask})
                self._change(task_id, name, "By hand")
                asks = self.client.app.state.review_edit.asks
                request = "栏杆译成 guardrail"
                self.assertEqual(asks._similar(task_id, self._page(task_id), request, skip=""), [], "改过的不再列")
                adopted = asks.adopt_batch(task_id, keys["a"], own, [{"file": keys[other], "key": SHARED}])
                self.assertEqual(adopted, {"adopted": 0})
                self._update(task_id, "By hand", "From the model")
                self.assertEqual(asks._similar(task_id, self._page(task_id), request, skip=""), [])

    def test_similar_rows_nobody_changed_are_still_offered(self) -> None:
        task_id = self._start("word", "offer")
        page = self._page(task_id)
        asks = self.client.app.state.review_edit.asks
        self.assertEqual(len(asks._similar(task_id, page, "栏杆译成 guardrail", skip="")), 2)
