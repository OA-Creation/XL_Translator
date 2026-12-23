"""「复核译文」：手改过的译文，再点「没问题」并更新译文，改的字还在成品里。逐格式验（图纸不支持「没问题」）。

Word、Excel 同一句在几个文件里都有的，在 test_review_edit_hand_edits.py。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from api.app import create_app
from core.formats.pdf.pdf_vector import find_cjk_font
from core.formats.pdf.pdf_vector.common import fitz
from core.review_edit import store
from tests import test_review_edit_pdf_service as pdf_service
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_review_edit import ReviewEditHarness, _parts
from tests.test_review_edit_same_names import SUFFIXES, _make

SHARED = "栏杆"


class ConfirmKeepsEditTests(ReviewEditHarness):
    def _start(self, surface: str, case: str) -> tuple[str, str, str, Path]:
        """翻译一份文件，返回任务、文件键、「栏杆」的原文键和成品。"""
        path = self.root / case / f"a{SUFFIXES[surface]}"
        _make(path, "说明文字")
        task_id = self._run(surface, path)["task_id"]
        file_key, row = self._row(self._page(task_id), SHARED)
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        return task_id, file_key, row["key"], Path(ledger["files"][0]["output_path"])

    def _update(self, task_id: str, output: Path, expected: str) -> None:
        state = self._rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        self.assertIn(expected, str(_parts(output)))
        self.assertEqual(self._row(self._page(task_id), SHARED)[1]["current"], expected)

    def test_every_format(self) -> None:
        for surface in SUFFIXES:
            if surface == "cad":
                continue
            with self.subTest(surface=surface):
                # 每种格式用不同的字：改过的会进记忆库，后面的任务一开始就会用上
                words = f"By hand {SUFFIXES[surface][1:]}"
                task_id, file_key, key, output = self._start(surface, "keeps")
                self._edit(task_id, file_key, key, confirm=True)  # 先点没问题再改
                self._edit(task_id, file_key, key, value=f"{words} one")
                self._edit(task_id, file_key, key, value=f"{words} two")  # 改了两次
                self._edit(task_id, file_key, key, confirm=True)  # 还没更新就点
                self._update(task_id, output, f"{words} two")

                self._edit(task_id, file_key, key, confirm=True)  # 更新以后再点：没有要写的
                self.assertEqual(self._page(task_id)["totals"]["pending"], 0)

                # v11.4.2 及更早存下的：「没问题」盖在写回过的修改上
                store.save_edits(task_id, {file_key: {key: store.CONFIRMED}})
                self._update(task_id, output, f"{words} two")

    def test_confirm_after_undoing_the_edit(self) -> None:
        for surface in SUFFIXES:
            if surface == "cad":
                continue
            with self.subTest(surface=surface):
                task_id, file_key, key, output = self._start(surface, "undone")
                model = self._row(self._page(task_id), SHARED)[1]["current"]
                self._edit(task_id, file_key, key, value="Dropped")
                self._edit(task_id, file_key, key, undo=True)
                self._edit(task_id, file_key, key, confirm=True)
                self._update(task_id, output, model)
                self.assertTrue(self._row(self._page(task_id), SHARED)[1]["confirmed"])

    def test_drawings_refuse_and_keep_the_edit(self) -> None:
        path = self.root / "a.dxf"
        _make(path, "说明文字")
        task_id = self._run("cad", path)["task_id"]
        file_key, row = self._row(self._page(task_id), SHARED)
        self._edit(task_id, file_key, row["key"], value="By hand")
        body = {"file": file_key, "key": row["key"], "confirm": True}
        self.assertEqual(self.client.put(f"/api/tasks/{task_id}/review-edit/edits", json=body).status_code, 422)
        self.assertEqual(self._row(self._page(task_id), SHARED)[1]["current"], "By hand")


@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class ConfirmKeepsEditPdfTests(IsolatedAppDataTestCase):
    _register_history_task = pdf_service.PdfReviewEditServiceTests._register_history_task
    _run_mixed_pdf = pdf_service.PdfReviewEditServiceTests._run_mixed_pdf
    _wait_rewrite = pdf_service.PdfReviewEditServiceTests._wait_rewrite
    _translate = None

    def setUp(self) -> None:
        super().setUp()
        self.app = create_app()
        client = TestClient(self.app)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _start(self, task_id: str) -> None:
        _runner, prepared, _source, _out = self._run_mixed_pdf(task_id=task_id, translate=self._translate)
        self.task_id, self.output = task_id, Path(prepared.record.translated_pdf_path)
        self.file = self._file()["key"]

    def _file(self) -> dict:
        return self.client.get(f"/api/tasks/{self.task_id}/review-edit").json()["files"][0]

    def _row(self, source: str) -> dict:
        return next(row for row in self._file()["rows"] if row["source"] == source)

    def _edit(self, source: str, **body) -> None:
        body = {"file": self.file, "key": self._row(source)["key"], **body}
        response = self.client.put(f"/api/tasks/{self.task_id}/review-edit/edits", json=body)
        self.assertEqual(response.status_code, 200, response.text)

    def _update(self, *expected: str) -> None:
        response = self.client.post(f"/api/tasks/{self.task_id}/review-edit/rewrite")
        self.assertEqual(response.status_code, 200, response.text)
        state = self._wait_rewrite(self.task_id)
        self.assertTrue(state.get("ok"), state)
        with fitz.open(self.output) as document:
            text = "".join("".join(page.get_text() for page in document).split())
        for words in expected:
            self.assertIn(words, text)

    def test_pdf(self) -> None:
        self._start("confirm-keeps")
        self._edit("Plan de toiture", value="手改屋面图")
        self._edit("Plan de toiture", confirm=True)
        self._update("手改屋面图")
        self._edit("Plan de toiture", confirm=True)
        self.assertEqual(store.load_edits(self.task_id), {})

    def test_pdf_an_edit_the_font_cannot_show_keeps_what_was_there(self) -> None:
        """改成字体里没有的字：成品留着改之前的译文，和复核页一致。改过的、没改过的都一样。"""
        self._start("confirm-font")
        source, missing = "Plan de toiture", "屋面\U000323AF"
        for before in (self._row(source)["model"], "手改屋面图"):
            with self.subTest(before=before):
                self._edit(source, value=before)
                if store.load_edits(self.task_id).get(self.file):
                    self._update(before)
                self._edit(source, value=missing)
                self._update(before)
                row = self._row(source)
                self.assertEqual((row["current"], row["kept"], row["flagged"]), (before, False, True))
                self.assertEqual(row["reason"], "本机字体缺少修改译文中的字，这一条仍是改之前的译文")
        self._edit(source, confirm=True)  # 看过了：能标「没问题」，译文照旧
        self.assertTrue(self._row(source)["confirmed"])
        self._update("手改屋面图")
        row = self._row(source)
        self.assertEqual((row["current"], row["confirmed"], row["pending"]), ("手改屋面图", True, False))
        self._edit(source, value="又改")  # 再改就不算「没问题」了
        self.assertFalse(self._row(source)["confirmed"])

    def test_pdf_a_line_left_in_the_source_language_still_says_so(self) -> None:
        """成品里本来就是原文（没拿到译文，或选了保留原文），改成写不进去的字：照旧说仍保留原文。"""
        self._translate = lambda texts, _p: {text: "" if text == "Plan de toiture" else f"译文{len(text)}" for text in texts}
        for before in ({"confirm": True}, {"keep_source": True}):
            with self.subTest(before=before):
                self._start(f"confirm-source-{len(before)}{next(iter(before))}".replace("_", "-"))
                self._edit("Plan de toiture", **before)
                self._update("Plandetoiture")
                self._edit("Plan de toiture", value="屋面\U000323AF")
                self._update("Plandetoiture")
                row = self._row("Plan de toiture")
                self.assertEqual(row["reason"], "本机字体缺少修改译文中的字，这一条仍保留原文")
                self.assertTrue(row["kept"])

    def test_pdf_confirm_stored_by_an_older_version(self) -> None:
        # v11.4.2 及更早存下的：「没问题」盖在写回过的修改上
        other = "Mur coupe feu 1 heure"
        for same_page_edit in (False, True):  # 同一页还有别的修改时，这一页要重画
            with self.subTest(same_page_edit=same_page_edit):
                self._start(f"confirm-old-{same_page_edit}".lower())
                self._edit("Plan de toiture", value="手改屋面图")
                self._update("手改屋面图")
                edits = {self._row("Plan de toiture")["key"]: store.CONFIRMED}
                if same_page_edit:
                    edits[self._row(other)["key"]] = "手改1小时墙"
                store.save_edits(self.task_id, {self.file: edits})
                self._update("手改屋面图", *(["手改1小时墙"] if same_page_edit else []))
                row = self._row("Plan de toiture")
                self.assertEqual((row["current"], row["review"], row["pending"]), ("手改屋面图", False, False))


if __name__ == "__main__":
    unittest.main()
