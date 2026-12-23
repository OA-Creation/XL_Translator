"""删除任务记录时，软件自己为它存的复核数据（识别出的页面文字、译文、页图）一起删；别的一概不动。"""

from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import psutil

from api.task_contracts import TaskConflictError
from api.task_manager import ApiTask, TranslationTaskManager
from core.review_edit import cleanup, store
from core.task_history import TaskHistoryError, TaskHistoryStore
from tests.app_data_isolation import IsolatedAppDataTestCase

FILES = (
    "ledger.json", "replay.pickle", "edits.json", "asks.json", "delivered-outputs.json", "pdf_replay.json",
    "pdf_pages/0a1b/page_0001/manifest.json", "pdf_pages/0a1b/babeldoc_batches/b1.json",
    f"previous/{'a' * 16}.docx", "scan-numbers.json", f"scan-numbers-{'b' * 32}.bak", "scan-runner.pickle",
    f"scan-paid-{'c' * 24}-{'d' * 24}.img", "scan-redraw.bad", ".ledger.json.tmp", f".{'e' * 32}.delivered",
    f".{'f' * 32}.before-rewrite", f".scan-runner.pickle.{'f' * 32}.before-numbers",
    f".pdf_replay.json.{'f' * 32}.before-numbers",
)


class ReviewDataCase(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        self.manager = self._manager()
        self.output = self.app_data_dir.parent / "outputs"
        self.output.mkdir()
        for name in ("原文.pdf", "译文.pdf", "译文_重画前_20261222_100000.pdf", f".{'f' * 32}.before-rewrite"):
            (self.output / name).write_bytes(b"user")

    def _manager(self) -> TranslationTaskManager:
        return TranslationTaskManager(history_store=TaskHistoryStore(self.app_data_dir / "task_history.json"))

    def _task(self, task_id: str, *, history: bool = True, **fields) -> Path:
        directory = store.task_dir(task_id)
        for name in FILES:
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("页面文字", encoding="utf-8")
        digest = sha256((directory / "ledger.json").read_bytes()).hexdigest()
        (directory / "delivered-outputs.json").write_text(json.dumps({"written": [[1, 1, digest]], "kept": []}))
        if history:
            self.manager._history.upsert({"task_id": task_id, "state": "done", "terminal": True, **fields})
        return directory

    def _live(self, task_id: str, **fields) -> ApiTask:
        task = ApiTask(
            task_id=task_id, surface="pdf", source_path="", source_label="", runner=object(), lease=None,
            created_at=0.0, state="done", terminal=True, **fields,
        )
        self.manager._tasks[task_id] = task
        return task

    def _outputs_untouched(self) -> None:
        self.assertEqual({path.read_bytes() for path in self.output.iterdir()}, {b"user"})
        self.assertEqual(len(list(self.output.iterdir())), 4)


class ReviewDataRemovalTests(ReviewDataCase):
    # ── 删掉的和留下的 ──

    def test_deleting_a_record_removes_its_review_data_only(self) -> None:
        mine, other = self._task("mine"), self._task("other")
        orphan = self._task("deleted-long-ago", history=False)
        shared = store.root_dir() / "history.jsonl"
        shared.write_text("{}\n", encoding="utf-8")

        result = self.manager.delete_task_record("mine")

        self.assertFalse(mine.exists())
        self.assertFalse(result["review_data_pending"])
        for kept in (other, orphan):
            self.assertEqual(sum(path.is_file() for path in kept.rglob("*")), len(FILES))
        self.assertTrue(shared.exists())
        self._outputs_untouched()

    def test_clearing_all_history_removes_every_listed_task_but_no_old_leftovers(self) -> None:
        listed = [self._task("one"), self._task("two")]
        orphan = self._task("deleted-long-ago", history=False)

        self.assertEqual(self.manager.clear_history(), 2)

        self.assertEqual([path.exists() for path in listed], [False, False])
        self.assertTrue((orphan / "ledger.json").exists())
        self._outputs_untouched()

    def test_a_missing_directory_is_no_problem(self) -> None:
        self.manager._history.upsert({"task_id": "bare", "state": "done"})
        self.assertFalse(self.manager.delete_task_record("bare")["review_data_pending"])
        self.assertFalse(store.root_dir().exists())

    def test_unknown_files_stay(self) -> None:
        directory = self._task("mine")
        unknown = [
            directory / "我的笔记.txt", directory / "previous" / "note.docx", directory / "sub" / "ledger.json",
            directory / "previous" / f".{'f' * 32}.before-rewrite", directory / f".译文.pdf.{'f' * 32}.before-numbers",
        ]
        for path in unknown:
            path.parent.mkdir(exist_ok=True)
            path.write_text("?", encoding="utf-8")

        self.manager.delete_task_record("mine")

        self.assertEqual({path for path in directory.rglob("*") if path.is_file()}, set(unknown))

    def test_a_previous_version_stays_unless_we_provably_wrote_it(self) -> None:
        edited = self._task("edited") / "previous" / f"{'a' * 16}.docx"
        edited.write_text("用户在 Word 里改过", encoding="utf-8")
        unproven = self._task("unproven") / "previous" / f"{'a' * 16}.docx"
        (store.task_dir("unproven") / "delivered-outputs.json").unlink()

        for path in (edited, unproven):
            task_id = path.parent.parent.name
            self.assertFalse(self.manager.delete_task_record(task_id)["review_data_pending"])
            self.assertEqual([item for item in store.task_dir(task_id).rglob("*") if item.is_file()], [path])

    def test_links_are_neither_followed_nor_removed(self) -> None:
        outside = self.output / "previous"
        outside.mkdir()
        precious = outside / f"{'a' * 16}.docx"
        precious.write_bytes(b"user")
        directory = self._task("mine")
        (directory / "previous" / f"{'a' * 16}.docx").unlink()
        (directory / "previous").rmdir()
        try:
            (directory / "previous").symlink_to(outside, target_is_directory=True)
            (directory / "asks.json").unlink()
            (directory / "asks.json").symlink_to(precious)
            (store.root_dir() / "linked").symlink_to(directory, target_is_directory=True)
        except OSError as exc:  # Windows 上没有权限建链接
            self.skipTest(repr(exc))
        self.manager._history.upsert({"task_id": "linked", "state": "done"})

        self.manager.delete_task_record("linked")
        self.assertTrue((directory / "ledger.json").exists())

        self.manager.delete_task_record("mine")
        self.assertEqual(precious.read_bytes(), b"user")
        self.assertFalse((directory / "ledger.json").exists())

    def test_ids_that_leave_the_folder_or_differ_only_in_case_delete_nothing(self) -> None:
        upper = self._task("ABC")
        for task_id in ("abc", "..", "../outputs"):
            self.manager._history.upsert({"task_id": task_id, "state": "done"})
            self.manager.delete_task_record(task_id)
        self.assertTrue((upper / "ledger.json").exists())
        self._outputs_untouched()

    # ── 没删完的接着删 ──

    def test_a_file_in_use_is_finished_at_the_next_start(self) -> None:
        directory = self._task("mine")
        locked, unlink = directory / "ledger.json", os.unlink

        def in_use(path, *args, **kwargs):
            if Path(path) == locked:
                raise PermissionError(13, "in use")
            unlink(path, *args, **kwargs)

        with patch.object(cleanup.os, "unlink", in_use), patch.object(cleanup.time, "sleep"):
            self.assertTrue(self.manager.delete_task_record("mine")["review_data_pending"])
            self.assertEqual({path.name for path in directory.iterdir()}, {"ledger.json", cleanup.MARKER})

        orphan = self._task("deleted-long-ago", history=False)
        self._manager().resume_review_cleanup()
        self.assertFalse(directory.exists())
        self.assertTrue((orphan / "ledger.json").exists())

    def test_a_crash_before_the_record_went_keeps_the_data(self) -> None:
        directory = self._task("mine")
        cleanup.mark("mine")
        self._manager().resume_review_cleanup()
        self.assertEqual(sum(path.is_file() for path in directory.rglob("*")), len(FILES))

    def test_clearing_that_fails_halfway_keeps_the_marks_of_records_already_gone(self) -> None:
        directory = self._task("mine")
        clear = self.manager._history.clear

        def fails_late():
            clear()
            raise OSError("recovery record")

        with patch.object(self.manager._history, "clear", fails_late):
            self.assertRaises(TaskHistoryError, self.manager.clear_history)
        self.assertTrue((directory / cleanup.MARKER).exists())
        self.manager.clear_history()
        self.assertFalse(directory.exists())

    def test_a_previous_version_that_cannot_be_read_now_is_tried_again(self) -> None:
        directory = self._task("mine")
        with patch.object(store, "sha256_of", side_effect=PermissionError(13, "in use")):
            self.assertTrue(self.manager.delete_task_record("mine")["review_data_pending"])
        self.assertFalse((directory / "ledger.json").exists())
        self._manager().resume_review_cleanup()
        self.assertFalse(directory.exists())

    def test_unreadable_history_deletes_nothing_at_start(self) -> None:
        directory = self._task("mine")
        cleanup.mark("mine")
        manager = self._manager()
        with patch.object(manager._history, "health_status", return_value={"state": "unreadable"}):
            manager.resume_review_cleanup()
        self.assertTrue((directory / cleanup.MARKER).exists())
        self.assertTrue((directory / "ledger.json").exists())

    def test_a_failed_history_write_keeps_record_and_data(self) -> None:
        directory = self._task("mine")
        task = self._live("mine")
        for name, action in (("remove", lambda: self.manager.delete_task_record("mine")), ("clear", self.manager.clear_history)):
            with patch.object(self.manager._history, name, side_effect=OSError("full")):
                self.assertRaises(TaskHistoryError, action)
            self.assertEqual(sum(path.is_file() for path in directory.rglob("*")), len(FILES))
            self.assertFalse(task.history_deleted)

    def test_an_unfinished_redraw_is_undone_before_its_journal_goes(self) -> None:
        directory = self._task("mine")
        output, backup = self.output / "译文.pdf", self.output / "backup.tmp"
        output.write_bytes(b"half")
        backup.write_bytes(b"user")
        (directory / "scan-numbers.json").unlink()
        me = psutil.Process()
        journal = {
            "owner": [me.pid, me.create_time()], "file": "a.pdf", "page": 1, "entry": None,
            "files": [[str(output), str(backup), False]],
        }
        store.write_json(directory / "scan-redraw.json", journal)
        with patch("core.review_edit.number_redraw.undo_files", side_effect=OSError("in use")):
            self.assertRaises(TaskConflictError, self.manager.delete_task_record, "mine")
            self.assertRaises(TaskConflictError, self.manager.clear_history)
            self.assertFalse(cleanup.remove("mine"))
        self.assertEqual(sum(path.is_file() for path in directory.rglob("*")), len(FILES))
        self.assertEqual(len(self.manager._history.records()), 1)

        self.manager.delete_task_record("mine")

        self.assertFalse(directory.exists())
        self._outputs_untouched()
