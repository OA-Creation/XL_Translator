"""复核记录在一件事的不同步骤被占用：要么什么都没写就报占用，要么该记的都记上（api/review_edit_service、review_ask_service）。"""

from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core import tm_manager
from core.formats.pdf.review_edit import pdf_babeldoc_rewrite, pdf_ledger
from core.review_edit import history, store
from core.user_rules import store as rules_store
from tests import test_review_ask as ask_base
from tests import test_review_edit as base

RECORDS = (store.LEDGER_NAME, store.REPLAY_NAME, store.EDITS_NAME, store.ASKS_NAME)


def busy(name: str, when=lambda: True) -> ExitStack:
    """``when()`` 为真时读 ``name`` 一直被拒；不真的等。"""
    real = Path.read_bytes

    def read_bytes(self):
        if self.name == name and when():
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    stack = ExitStack()
    stack.enter_context(patch.object(Path, "read_bytes", read_bytes))
    stack.enter_context(patch.object(store, "time", SimpleNamespace(sleep=lambda _s: None)))
    return stack


class RewriteTests(base.ReviewEditHarness):
    def _edited(self) -> tuple[str, Path]:
        source = self.root / "a.docx"
        base._make_docx(source)
        task_id = self._run("word", source)["task_id"]
        file_key, row = self._row(self._page(task_id), "栏杆")
        self._clear_memory()
        self._edit(task_id, file_key, row["key"], value="Guardrail")
        return task_id, Path(store.load_ledger(task_id)["files"][0]["output_path"])

    def _assert_recorded(self, task_id: str) -> None:
        self.assertEqual(tm_manager.find_entry("栏杆", "zh-fr")["target"], "Guardrail")
        self.assertEqual([row["edited"] for row in history.read_all()], ["Guardrail"])
        self.assertEqual(self.client.get(f"/api/tasks/{task_id}").json()["result"]["kpi"]["manual_edit_count"], 1)

    def test_everything_is_recorded_when_records_are_busy_after_the_file_is_replaced(self) -> None:
        task_id, _output = self._edited()
        real, cleared = store.save_edits, []

        def save_edits(*args):
            real(*args)
            cleared.append(True)

        with ExitStack() as stack:
            stack.enter_context(patch.object(store, "save_edits", save_edits))
            for name in RECORDS:  # 成品换好、待写回清空之后，哪份都读不了
                stack.enter_context(busy(name, lambda: bool(cleared)))
            service = self.client.app.state.review_edit
            service._run_rewrite(task_id)
        self.assertTrue(service._rewrites[task_id]["ok"], service._rewrites[task_id])
        self._assert_recorded(task_id)

    def test_nothing_is_written_when_records_are_busy_from_the_start(self) -> None:
        task_id, output = self._edited()
        before = output.read_bytes()
        service = self.client.app.state.review_edit
        for name in (store.LEDGER_NAME, store.REPLAY_NAME, store.EDITS_NAME):
            with self.subTest(name=name):
                with busy(name):
                    service._run_rewrite(task_id)
                self.assertIn("占用", service._rewrites[task_id]["message"])
                self.assertEqual(output.read_bytes(), before)
        self.assertEqual(self._page(task_id)["totals"]["pending"], 1)
        self.assertTrue(self._rewrite(task_id).get("ok"))
        self._assert_recorded(task_id)

    def test_term_replacement_reports_what_it_saved(self) -> None:
        task_id, _output = self._edited()
        service = self.client.app.state.review_edit
        real, saved = service.save, []

        def save(*args):
            saved.append(real(*args))
            return saved[-1]

        with patch.object(service, "save", save), busy(store.EDITS_NAME, lambda: bool(saved)):
            result = service.replace_term_in_task(task_id, "Guardrail", "Handrail")
        self.assertEqual(result, {"replaced": 1, "pending": 1})


class SettleTests(ask_base.ReviewAskEndToEndTests):
    # 只借用准备步骤，不重跑父类的用例。
    test_full_flow = test_cancel_and_revert = test_model_failure_is_retryable = None

    def test_ticked_terms_and_rules_survive_a_busy_record(self) -> None:
        task_id = self._task()
        file_key, row = self._row(self._page(task_id), ask_base.SOURCE)
        body = {"file": file_key, "key": row["key"], "request": "栏杆都译成 guardrail，CIVISAFE 别翻"}
        self.client.post(f"/api/tasks/{task_id}/review-edit/ask", json=body)
        row = self._wait(task_id, ask_base.SOURCE, lambda item: (item.get("ask") or {}).get("state") == "ready")
        ids = {item["kind"]: item["id"] for item in row["ask"]["suggestions"]}
        url = f"/api/tasks/{task_id}/review-edit/ask/settle"
        body = {
            "file": file_key, "key": row["key"], "accept": True,
            "picks": [{"id": ids[kind], "scope": "项目"} for kind in ("memory", "keep")],
        }
        for name in RECORDS:
            with self.subTest(name=name):
                with busy(name):
                    response = self.client.post(url, json=body)
                self.assertEqual((response.status_code, response.json()["reason"]), (409, "review_record_busy"))
                self.assertEqual(len(store.load_asks(task_id)), 1)
                self.assertEqual(rules_store.load().packs, [])
        self.assertEqual(self.client.post(url, json=body).json(), {"saved": {"memory": 1, "rules": 1}})
        self.assertEqual(store.load_asks(task_id), {})
        self.assertEqual(sum(len(pack.rules) for pack in rules_store.load().packs), 1)


@pytest.mark.parametrize("load", [pdf_ledger.load_page_manifest, pdf_babeldoc_rewrite.load_babeldoc_batch])
def test_a_busy_pdf_page_record_is_not_called_damaged(load, tmp_path, monkeypatch):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path)
    path = store.task_dir("t") / "page.json"
    store.write_json(path, {"items": []})
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert load("t", "page.json", expected_sha256=digest) == json.loads(path.read_bytes())
    assert load("t", "page.json", expected_sha256="0" * 64) is None
    assert load("t", "missing.json", expected_sha256=digest) is None
    with busy("page.json"), pytest.raises(store.RecordBusyError):
        load("t", "page.json", expected_sha256=digest)
