"""「复核译文」导出的表格：「改成」一列是文本格式，键入 5%、2.50、日期时 Excel 不会改掉；「=」开头的句子不当公式。"""

from __future__ import annotations

import base64
import io

from docx import Document
from openpyxl import load_workbook

from tests.test_review_edit import OVERRIDE, ReviewEditHarness
from tests.test_review_edit_same_names import _make

EQUAL = "=== 施工说明 ==="


class ExportTextTests(ReviewEditHarness):
    def _table(self, task_id: str):
        return load_workbook(io.BytesIO(self.client.get(f"/api/tasks/{task_id}/review-edit/export").content))

    def test_the_column_people_fill_in_is_text(self) -> None:
        for surface, suffix, column in (("excel", ".xlsx", 3), ("cad", ".dxf", 2)):
            with self.subTest(surface=surface):
                source = self.root / surface / f"a{suffix}"
                _make(source, "坡度百分之五")
                workbook = self._table(self._run(surface, source)["task_id"])
                rows = [row for sheet in ("需复核", "全部译文") for row in workbook[sheet].iter_rows(min_row=2)]
                self.assertEqual({row[column].number_format for row in rows}, {"@"})

    def test_a_sentence_starting_with_an_equals_sign_is_not_a_formula(self) -> None:
        OVERRIDE[EQUAL] = "=== Construction notes ==="
        source = self.root / "a.docx"
        document = Document()
        document.add_paragraph(EQUAL)
        document.save(source)
        task_id = self._run("word", source)["task_id"]
        workbook = self._table(task_id)
        [row] = [row for row in workbook["全部译文"].iter_rows(min_row=2) if row[1].value == EQUAL]
        self.assertEqual([cell.data_type for cell in row[1:3]], ["s", "s"])
        row[3].value = "Site notes"
        buffer = io.BytesIO()
        workbook.save(buffer)
        body = {"data": base64.b64encode(buffer.getvalue()).decode()}
        self.client.post(f"/api/tasks/{task_id}/review-edit/import", json=body)
        self.assertEqual(self._row(self._page(task_id), EQUAL)[1]["current"], "Site notes")
