"""完整重置：软件存的复核数据全部清掉，包括以前删历史留下的和跨任务的修改记录；用户的文件不动。"""

from __future__ import annotations

import os
from contextlib import suppress
from unittest.mock import patch

import psutil
from fastapi.testclient import TestClient

from api.app import create_app
from core import maintenance
from core.review_edit import cleanup, history, store
from core.task_history import TaskHistoryStore
from tests.test_review_data_removal import FILES, ReviewDataCase


class FullResetTests(ReviewDataCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(maintenance, "_reset_paths", return_value=[])  # 别的数据由维护页自己的测试管
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(create_app(task_manager=self.manager))

    def _reset(self):
        return self.client.post("/api/maintenance/reset-full", json={"confirmation": True, "phrase": "RESET"})

    def _shared_history(self):
        history.append([{"source": "原文", "model": "译文", "edited": "改后"}], surface="pdf", target_lang="fr")
        return history.history_path()

    def test_everything_we_stored_goes_and_the_users_files_stay(self) -> None:
        self._task("listed")
        self._live("listed")
        self._task("deleted-long-ago", history=False)
        self._shared_history()

        response = self._reset()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["review_data_pending"])
        self.assertFalse(store.root_dir().exists())
        self.assertEqual(self.manager._tasks, {})
        self.assertEqual(self.manager._history.records(), [])
        self._outputs_untouched()

    def test_unknown_files_unproven_versions_and_links_stay(self) -> None:
        directory = self._task("mine")
        note, edited = directory / "我的笔记.txt", directory / "previous" / f"{'a' * 16}.docx"
        note.write_text("?", encoding="utf-8")
        edited.write_text("用户在 Word 里改过，别处没有", encoding="utf-8")
        target = self.output / "target.txt"
        target.write_bytes(b"user")
        outside = self.output / "folder"
        outside.mkdir()
        (outside / "ledger.json").write_bytes(b"user")
        try:
            os.symlink(outside, store.root_dir() / "linked", target_is_directory=True)
            os.symlink(target, store.root_dir() / cleanup.MARKER)
        except OSError:
            self.skipTest("symlinks need a privilege here")

        shared = self._shared_history()
        self.assertTrue(shared.exists())  # 链接不算标记，不会因此删掉修改记录

        self._reset()

        self.assertEqual({path for path in directory.rglob("*") if path.is_file()}, {note, edited})
        self.assertEqual(target.read_bytes(), b"user")
        self.assertTrue((outside / "ledger.json").exists())

    def test_files_in_use_go_at_the_next_start_but_not_what_came_after_the_reset(self) -> None:
        directory = self._task("mine")
        shared = self._shared_history()
        with patch.object(cleanup, "_unlink", return_value=False):
            self.assertTrue(self._reset().json()["review_data_pending"])
            # 没重新打开，接着用。旧记录还删不掉时不记新的，它里面就始终全是旧的。
            before = shared.read_bytes()
            self._shared_history()
            self.assertEqual(shared.read_bytes(), before)
        newer = self._task("newer")

        self._manager().resume_review_cleanup()

        self.assertFalse(directory.exists() or shared.exists() or (store.root_dir() / cleanup.MARKER).exists())
        self.assertEqual(sum(path.is_file() for path in newer.rglob("*")), len(FILES))

    def test_new_edits_are_kept_once_the_old_ones_are_gone(self) -> None:
        self._shared_history()
        with patch.object(cleanup, "_unlink", return_value=False):
            self._reset()
        self._shared_history()  # 这时删得掉了：旧的先删，再记新的
        self._manager().resume_review_cleanup()
        self.assertEqual(len(history.read_all()), 1)

    def test_a_reset_killed_halfway_is_finished_at_the_next_start(self) -> None:
        directories = [self._task("mine"), self._task("other")]
        shared = self._shared_history()
        with patch.object(cleanup, "remove", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.manager.reset_review_data()
        self.assertTrue(shared.exists())

        self._manager().resume_review_cleanup()

        self.assertEqual([path.exists() for path in (*directories, shared)], [False] * 3)

    def test_a_record_that_could_not_be_saved_before_the_reset_does_not_come_back(self) -> None:
        self._task("saved")
        with patch.object(TaskHistoryStore, "_write_locked", side_effect=OSError("disk full")), suppress(OSError):
            self.manager._history.upsert({"task_id": "unsaved", "state": "done", "terminal": True})
        self.assertTrue(self.manager._history.has_unwritten_updates())

        self._reset()

        self.manager._history.flush()
        self.assertEqual(self.manager._history.task_ids(), set())
        self.assertEqual(TaskHistoryStore(self.app_data_dir / "task_history.json").records(), [])

    def test_the_edit_history_goes_whatever_it_holds(self) -> None:
        shared = self._shared_history()
        shared.write_bytes('{"time": "2999-01-01T00:00:00"}\n原文'.encode()[:-1])
        self.assertFalse(self._reset().json()["review_data_pending"])
        self.assertFalse(shared.exists())

    def test_an_unfinished_redraw_keeps_its_journal_but_does_not_block_the_reset(self) -> None:
        mine, other = self._task("mine"), self._task("other")
        output, backup = self.output / "译文.pdf", self.output / "backup.tmp"
        output.write_bytes(b"half")
        backup.write_bytes(b"user")
        (mine / "scan-numbers.json").unlink()
        me = psutil.Process()
        store.write_json(mine / "scan-redraw.json", {
            "owner": [me.pid, me.create_time()], "file": "a.pdf", "page": 1, "entry": None,
            "files": [[str(output), str(backup), False]],
        })
        with patch("core.review_edit.number_redraw.undo_files", side_effect=OSError("in use")):
            self.assertTrue(self._reset().json()["review_data_pending"])
        self.assertTrue((mine / "scan-redraw.json").exists())
        self.assertTrue(backup.exists())
        self.assertFalse(other.exists())

        self._manager().resume_review_cleanup()

        self.assertFalse(mine.exists())
        self._outputs_untouched()

    def test_nothing_goes_while_a_translation_is_being_updated(self) -> None:
        directory = self._task("mine")
        shared = self._shared_history()
        with patch.object(self.manager, "_active_review_rewrites", return_value={"mine"}):
            self.assertEqual(self._reset().status_code, 409)
        self.assertEqual(sum(path.is_file() for path in directory.rglob("*")), len(FILES))
        self.assertTrue(shared.exists())

    def test_a_history_that_cannot_be_cleared_deletes_nothing(self) -> None:
        directories = [self._task("mine"), self._task("deleted-long-ago", history=False)]
        shared = self._shared_history()
        with patch.object(self.manager._history, "clear", side_effect=OSError("full")):
            self.assertGreaterEqual(self._reset().status_code, 400)

        self._manager().resume_review_cleanup()

        for directory in directories:
            self.assertEqual(sum(path.is_file() for path in directory.rglob("*")), len(FILES))
        self.assertTrue(shared.exists())
