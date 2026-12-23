"""维护页「清空复核数据」：所有任务的一起清，任务记录和用户的文件不动；没清完的不能显示成已清完。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import psutil
from fastapi.testclient import TestClient

from api.app import create_app
from api.review_edit_service import ReviewEditService
from api.task_contracts import TaskInputError
from core.internal_switches import SCAN_NUMBER_CONFIRM, env_name
from core.review_edit import cleanup, history, number_choices, store
from tests.test_review_data_removal import FILES, ReviewDataCase


class ClearReviewDataTests(ReviewDataCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app(task_manager=self.manager))

    def _row(self) -> dict:
        overview = self.client.get("/api/maintenance/overview").json()
        self.assertIn("review_data", overview["activity_guarded_categories"])
        return next(item for item in overview["categories"] if item["id"] == "review_data")

    def _clear(self, confirmation: bool = True):
        return self.client.post("/api/maintenance/clear", json={"category": "review_data", "confirmation": confirmation})

    def _shared_history(self) -> Path:
        history.append([{"source": "原文", "model": "译文", "edited": "改后"}], surface="pdf", target_lang="fr")
        return history.history_path()

    def test_clears_every_task_and_keeps_records_and_the_users_files(self) -> None:
        self._task("listed")
        live = self._live("listed")
        self._task("deleted-long-ago", history=False)
        shared = self._shared_history()
        row = self._row()
        self.assertEqual((row["count"], row["kept_versions"]), (2, 2))  # 时间对不上登记的先按「会留下」说
        self.assertGreater(row["size_bytes"], shared.stat().st_size)

        self.assertEqual(self._clear(confirmation=False).status_code, 422)
        self.assertEqual(self._row(), row)
        result = self._clear().json()

        self.assertEqual((result["removed_count"], result["review_data_pending"], result["kept_versions"]), (2, False, 0))
        self.assertFalse(store.root_dir().exists())
        self.assertEqual([item["task_id"] for item in self.manager._history.records()], ["listed"])
        self.assertFalse(live.history_deleted)
        self.assertEqual((self._row()["count"], self._row()["size_bytes"]), (0, 0))
        self._outputs_untouched()

    def test_the_size_counts_the_earlier_version_that_will_go(self) -> None:
        directory = self._task("mine")
        previous = directory / "previous" / f"{'a' * 16}.docx"
        info = previous.stat()
        digest = json.loads((directory / "delivered-outputs.json").read_text(encoding="utf-8"))["written"][0][2]
        (directory / "delivered-outputs.json").write_text(
            json.dumps({"written": [[info.st_size, info.st_mtime_ns, digest]], "kept": []}), encoding="utf-8",
        )
        expected = sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())
        self.assertEqual((self._row()["size_bytes"], self._row()["kept_versions"]), (expected, 0))

    def test_says_how_many_versions_the_user_may_have_edited_are_kept(self) -> None:
        edited = self._task("mine") / "previous" / f"{'a' * 16}.docx"
        edited.write_text("用户在 Word 里改过，别处没有", encoding="utf-8")
        result = self._clear().json()
        self.assertEqual((result["kept_versions"], result["review_data_pending"]), (1, False))
        self.assertEqual([path for path in store.root_dir().rglob("*") if path.is_file()], [edited])
        row = self._row()
        self.assertEqual((row["count"], row["size_bytes"], row["kept_versions"]), (0, 0, 1))

    def test_what_is_in_use_is_not_reported_as_cleared_and_goes_at_the_next_start(self) -> None:
        directory = self._task("mine")
        self._live("mine")
        shared = self._shared_history()
        with patch.object(cleanup, "_unlink", return_value=False):
            result = self._clear().json()
        self.assertEqual((result["removed_count"], result["review_data_pending"]), (0, True))
        self.assertEqual(self._row()["count"], 1)
        # 还没删掉的也不能再打开来改：改了会跟着删掉。
        (directory / "ledger.json").write_text("{}", encoding="utf-8")
        service = ReviewEditService(self.manager, None)
        with self.assertRaisesRegex(TaskInputError, "已清空"):
            service._ledger("mine")
        newer = self._task("newer")

        self._manager().resume_review_cleanup()  # 任务记录还在，照样接着删

        self.assertFalse(directory.exists() or shared.exists())
        self.assertEqual(sum(path.is_file() for path in newer.rglob("*")), len(FILES))
        self.assertEqual(len(self.manager._history.records()), 2)

    def test_killed_halfway_is_finished_at_the_next_start(self) -> None:
        directories = [self._task("mine"), self._task("other")]
        shared = self._shared_history()
        with patch.object(cleanup, "remove", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.manager.clear_review_data()
        self._manager().resume_review_cleanup()
        self.assertEqual([path.exists() for path in (*directories, shared)], [False] * 3)

    def test_blocked_while_a_task_works(self) -> None:
        directory = self._task("mine")
        task = self._live("mine")
        for state in ({"terminal": False}, {"terminal": True, "rerun_active": True}):
            for name, value in state.items():
                setattr(task, name, value)
            self.assertEqual(self._clear().status_code, 409)
        task.rerun_active = False
        with patch.object(self.manager, "_active_review_rewrites", return_value={"mine"}):
            self.assertEqual(self._clear().status_code, 409)
        self.assertEqual(sum(path.is_file() for path in directory.rglob("*")), len(FILES))
        self.assertEqual(self._clear().status_code, 200)

    def test_works_when_the_task_history_is_damaged(self) -> None:
        directory = self._task("mine")
        (self.app_data_dir / "task_history.json").write_text("[{", encoding="utf-8")
        with patch.object(self.manager._history, "health_status", return_value={"state": "unreadable"}):
            self.assertFalse(self._clear().json()["review_data_pending"])
        self.assertFalse(directory.exists())

    def test_an_unfinished_redraw_is_undone_first(self) -> None:
        directory = self._task("mine")
        output, backup = self.output / "译文.pdf", self.output / "backup.tmp"
        output.write_bytes(b"half")
        backup.write_bytes(b"user")
        (directory / "scan-numbers.json").unlink()
        me = psutil.Process(os.getpid())
        store.write_json(directory / "scan-redraw.json", {
            "owner": [me.pid, me.create_time()], "file": "a.pdf", "page": 1, "entry": None,
            "files": [[str(output), str(backup), False]],
        })
        with patch("core.review_edit.number_redraw.undo_files", side_effect=OSError("in use")):
            self.assertTrue(self._clear().json()["review_data_pending"])
        self.assertTrue(backup.exists() and (directory / "scan-redraw.json").exists())
        self._manager().resume_review_cleanup()
        self.assertFalse(directory.exists())
        self._outputs_untouched()

    def test_an_unreadable_folder_is_not_reported_as_cleared(self) -> None:
        directory = self._task("mine")
        with patch.object(cleanup, "_list_task_ids", side_effect=OSError("unreadable")):
            self.assertEqual(self._row()["count"], 1)  # 不显示成 0 项，否则清空按钮是灰的
            self.assertEqual(self._clear().status_code, 409)
            self.assertFalse(self.manager.reset_review_data())
        self.assertEqual(sum(path.is_file() for path in directory.rglob("*")), len(FILES))

    def test_numbers_cannot_be_confirmed_while_the_rest_waits_to_be_deleted(self) -> None:
        directory = self._task("mine")
        (directory / "scan-numbers.json").unlink()
        page = {"file": "a.pdf", "page": 1, "image": "i", "items": [
            {"id": 1, "current": "1", "alternatives": ["7"], "box": [0.1, 0.1, 0.2, 0.2], "crop": [0, 0, 1, 1]},
        ]}
        switch = patch.dict(os.environ, {env_name(SCAN_NUMBER_CONFIRM): "1"})
        switch.start()
        self.addCleanup(switch.stop)
        number_choices.save_numbers("mine", [page])
        client = TestClient(create_app(task_manager=self.manager))
        requests = {
            "choose": {"item_id": 1, "kind": "pick", "value": "7"},
            "check": {"checked": True, "image": "i", "item_ids": [1]},
            "confirm": {},
        }

        def post(name: str):
            return client.post(f"/api/tasks/mine/pdf-pages/numbers/{name}", json={"file": "a.pdf", "page": 1, **requests[name]})

        self.assertEqual(post("choose").status_code, 200)
        (directory / cleanup.CLEAR_MARKER).touch()
        before = (directory / "scan-numbers.json").read_bytes()
        for name in requests:
            with self.subTest(name):
                self.assertEqual(post(name).status_code, 422)
                self.assertIn("已清空", post(name).text)
        self.assertEqual((directory / "scan-numbers.json").read_bytes(), before)

    def test_a_request_that_read_the_text_before_the_clearing_writes_nothing_back(self) -> None:
        self._task("mine")
        service = ReviewEditService(self.manager, None)

        def read_then_cleared(*_args):
            self.assertFalse(self._clear().json()["review_data_pending"])
            return {"kind": "pdf", "rewritable": True}, {}, {"source": "原文", "current": "译文"}

        with patch.object(service.asks, "_row", side_effect=read_then_cleared):
            with self.assertRaisesRegex(TaskInputError, "已清空"):
                service.asks.start("mine", "f", "k", "改短")
        self.assertFalse(store.root_dir().exists())
