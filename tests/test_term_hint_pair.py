"""改了句子里一个词以后的「记入记忆库」：认不出对应哪个原文词时留空让用户填，不能把整句原文配上那一个词。"""

from __future__ import annotations

import time

from openpyxl import Workbook, load_workbook

from tests.test_review_edit import OVERRIDE, ReviewEditHarness

SOURCE = "地下室模板安装工程"


class TermHintPairTests(ReviewEditHarness):
    def _book(self, name: str):
        path = self.root / "project" / name
        path.parent.mkdir(exist_ok=True)
        workbook = Workbook()
        workbook.active.append([SOURCE])
        workbook.save(path)
        return path

    def _run(self, surface: str, path) -> dict:
        body = {"surface": surface, "source_path": str(path), "source_lang": "zh", "target_lang": "en"}
        task_id = self.client.post("/api/tasks", json=body).json()["task_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = self.client.get(f"/api/tasks/{task_id}").json()
            if status.get("terminal"):
                return status
            time.sleep(0.05)
        self.fail("task did not finish")

    def test_a_whole_sentence_is_never_paired_with_one_word(self) -> None:
        OVERRIDE[SOURCE] = "Basement template installation works"
        task_id = self._run("excel", self._book("a.xlsx"))["task_id"]
        file_key, row = self._row(self._page(task_id), SOURCE)
        body = {"file": file_key, "key": row["key"], "value": "Basement formwork installation works"}
        hint = self.client.put(f"/api/tasks/{task_id}/review-edit/edits", json=body).json()["term_hint"]
        self.assertEqual((hint["old_frag"], hint["new_frag"]), ("template", "formwork"))
        if hint["source_frag"]:  # 界面上点「记入记忆库」就按这一对存
            self.client.post("/api/tm/entries", json={
                "source_text": hint["source_frag"], "target_text": hint["new_frag"], "lang_pair": hint["lang_pair"],
                "sync_reverse": False, "note": "", "usage": "always", "scope": hint["scope"],
            })
        status = self._run("excel", self._book("b.xlsx"))
        output = status["result"]["files"][0]["output_path"]
        self.assertIn("installation works", str(load_workbook(output).worksheets[0]["A1"].value), (hint["source_frag"], status["state"]))
        self.assertEqual(hint["source_frag"], "")
