"""Records pushed out of the recent list move to the archive and are never dropped."""

from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings
from api.app import create_app
from api.task_manager import TranslationTaskManager
from core import maintenance
from core.review_edit import cleanup, store as review_store
from core.task_history import TASK_HISTORY_CACHE_ENV, TASK_HISTORY_RECOVERY_SCOPE, TaskHistoryError, TaskHistoryStore
from core.task_history_archive import TaskHistoryArchive, archive_files, archive_path
from tests.app_data_isolation import IsolatedAppDataTestCase


def _record(index: int, **extra) -> dict:
    return {"task_id": f"t{index}", "state": "done", "terminal": True, "updated_at": index,
            "logs": [{"event_id": 1, "message": f"第 {index} 条"}], **extra}


class ArchiveTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.app_data_dir / "task_history.json"
        self.archive = archive_path(self.path)

    def store(self, limit: int = 3) -> TaskHistoryStore:
        return TaskHistoryStore(self.path, limit=limit)

    def filled(self, count: int = 8, limit: int = 3) -> TaskHistoryStore:
        store = self.store(limit)
        for index in range(count):
            store.upsert(_record(index))
        return store

    def recent_ids(self) -> list[str]:
        return [item["task_id"] for item in json.loads(self.path.read_text(encoding="utf-8"))]

    def archived_ids(self) -> set[str]:
        return TaskHistoryArchive(self.path, recovery_scope="x").task_ids()

    def test_nothing_is_dropped_and_the_rewritten_file_stays_small(self) -> None:
        for cache in ("1", "0"):
            with self.subTest(cache=cache), patch.dict(os.environ, {TASK_HISTORY_CACHE_ENV: cache}):
                store = self.filled()
                self.assertEqual(self.recent_ids(), ["t7", "t6", "t5"])
                self.assertEqual(store.task_ids(), {f"t{index}" for index in range(8)})
                self.assertEqual(self.store().get("t0"), _record(0))
                self.assertIsNone(store.get("missing"))
                self.assertEqual(store.clear(), 8)

    def test_old_history_file_is_read_as_before_and_needs_no_archive(self) -> None:
        self.path.write_text(json.dumps([_record(2), _record(1)]), encoding="utf-8")
        store = self.store()
        self.assertEqual([item["task_id"] for item in store.records()], ["t2", "t1"])
        self.assertEqual(store.task_ids(), {"t1", "t2"})
        self.assertFalse(self.archive.exists())

    def test_running_tasks_are_never_archived(self) -> None:
        store = self.store()
        for state in ("paused", "pausing"):
            store.upsert({**_record(0), "task_id": state, "state": state, "terminal": False})
        for index in range(1, 9):
            store.upsert(_record(index))
        self.assertEqual(self.recent_ids(), ["t8", "t7", "t6", "pausing", "paused"])
        self.assertEqual(set(self.store().mark_active_interrupted()), {"paused", "pausing"})
        store.upsert(_record(9))
        self.assertEqual(store.get("paused")["state"], "interrupted")

    def test_memory_only_updates_are_archived_when_flushed(self) -> None:
        store = self.store()
        for index in range(6):
            store.upsert(_record(index), write=False)
        self.assertEqual(len(store.records()), 6)
        store.flush()
        self.assertEqual(self.recent_ids(), ["t5", "t4", "t3"])
        self.assertEqual(self.archived_ids(), {"t0", "t1", "t2"})

    def test_exit_between_the_two_writes_loses_nothing(self) -> None:
        store = self.filled(3)
        with patch.object(TaskHistoryStore, "_write_locked", side_effect=OSError("killed")), self.assertRaises(OSError):
            store.upsert(_record(3))
        self.assertEqual(self.archived_ids(), {"t0"})
        self.assertEqual(self.recent_ids(), ["t2", "t1", "t0"])
        self.assertEqual(store.task_ids(), {"t0", "t1", "t2", "t3"})

    def test_records_stay_when_the_archive_cannot_be_written(self) -> None:
        with patch.object(TaskHistoryArchive, "add", side_effect=OSError("disk full")):
            store = self.filled(6)
        self.assertEqual(len(self.recent_ids()), 6)
        store.upsert(_record(6))
        self.assertEqual(len(self.recent_ids()), 3)
        self.assertEqual(len(store.task_ids()), 7)

    def test_a_locked_archive_is_an_error_and_never_replaced(self) -> None:
        store = self.filled()
        real = sqlite3.connect
        blocker = real(self.archive, isolation_level=None)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN EXCLUSIVE")
        with patch("core.task_history_archive.sqlite3.connect", lambda path, timeout: real(path, timeout=0)):
            with self.assertRaises(OSError):
                store.remove("t7")
            self.assertIn("t7", self.recent_ids())
            self.assertEqual(store.health_status()["state"], "unreadable")
        blocker.execute("ROLLBACK")
        self.assertEqual(len(store.task_ids()), 8)
        self.assertEqual(store.health_status()["state"], "current")

    def test_a_damaged_archive_is_backed_up_and_replaced(self) -> None:
        store = self.filled()
        self.archive.write_bytes(b"damaged" * 1000)
        store.upsert(_record(8))
        self.assertEqual(self.archived_ids(), {"t5"})
        backup = Path(settings.read_recovery_record()[TASK_HISTORY_RECOVERY_SCOPE]["backup_path"])
        self.assertEqual(backup.read_bytes(), b"damaged" * 1000)

    def test_an_archived_task_that_changes_becomes_recent_again(self) -> None:
        store = self.filled()
        store.upsert({**store.get("t0"), "state": "completed_with_issues"})
        self.assertEqual(self.recent_ids()[0], "t0")
        self.assertEqual(store.get("t0")["state"], "completed_with_issues")
        self.assertTrue(store.remove("t0"))
        self.assertIsNone(store.get("t0"))

    def test_remove_and_clear_cover_the_archive(self) -> None:
        store = self.filled()
        self.assertTrue(store.remove("t1"))
        self.assertFalse(store.remove("t1"))
        self.assertTrue(store.remove("t7"))
        self.assertNotIn("第 1 条".encode(), self.archive.read_bytes())
        self.assertEqual(store.clear(), 6)
        self.assertEqual(store.task_ids(), set())
        self.assertFalse(any(path.exists() for path in archive_files(self.path)))

    def test_clearing_a_damaged_archive_leaves_no_backup(self) -> None:
        store = self.filled()
        self.archive.write_bytes(b"damaged" * 1000)
        self.assertEqual(store.clear(), 3)
        self.assertFalse(self.archive.exists())
        self.assertFalse((self.app_data_dir / "backups" / TASK_HISTORY_RECOVERY_SCOPE).exists())

    def _damage_id_index(self) -> None:
        """Break only the index that listing the ids reads; the records themselves stay readable."""
        connection = sqlite3.connect(self.archive)
        size = connection.execute("PRAGMA page_size").fetchone()[0]
        page = connection.execute("SELECT rootpage FROM sqlite_master WHERE type = 'index'").fetchone()[0]
        connection.close()
        data = bytearray(self.archive.read_bytes())
        data[(page - 1) * size : page * size] = b"\xff" * size
        self.archive.write_bytes(data)

    def _review_data(self, *task_ids: str) -> list[Path]:
        directories = [review_store.task_dir(name) for name in task_ids]
        for directory in directories:
            directory.mkdir(parents=True)
            (directory / "ledger.json").write_text("页面文字", encoding="utf-8")
        return directories

    def _client(self) -> TestClient:
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        return TestClient(create_app(task_manager=manager))

    def _backups(self) -> Path:
        return self.app_data_dir / "backups" / TASK_HISTORY_RECOVERY_SCOPE

    def test_clearing_from_the_settings_page_leaves_no_backup(self) -> None:
        """The settings page asks for the health check first, which already moves damaged files into the backups."""
        self.filled()
        directories = self._review_data("t0", "t4", "t7")
        self._damage_id_index()
        self.path.write_bytes(self.path.read_bytes()[:-20])
        client = self._client()
        self.assertEqual(client.get("/api/data/health").json()["task_history"]["state"], "recreated")
        self.assertEqual(sorted(path.suffix for path in self._backups().iterdir()), [".db", ".json"])
        journal = next(self._backups().glob("*.db"))
        journal.with_name(journal.name + "-journal").write_bytes(b"left over")
        others = [self._backups() / name for name in ("mine.db", "task_history_archive_unusable_copy.db")]
        for path in others:
            path.write_text("用户自己的文件", encoding="utf-8")

        self.assertEqual(client.post("/api/maintenance/clear", json={"category": "task_history"}).status_code, 200)
        self.assertEqual(sorted(self._backups().iterdir()), sorted(others))
        self.assertFalse(any(path.exists() for path in [*directories, *archive_files(self.path)]))
        self.assertEqual(client.get("/api/data/health").json()["task_history"]["state"], "current")
        self.assertNotIn(TASK_HISTORY_RECOVERY_SCOPE, settings.read_recovery_record())

    def test_a_backup_that_cannot_be_deleted_stops_the_clearing(self) -> None:
        self.filled()
        recent, archived = self._review_data("t7", "t0")
        self._damage_id_index()
        client = self._client()
        client.get("/api/data/health")
        self.store().upsert(_record(8))
        real = Path.unlink

        def unlink(path: Path, missing_ok: bool = False) -> None:
            if "_unusable_" in path.name:
                raise PermissionError("in use")
            real(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", unlink):
            response = client.post("/api/maintenance/clear", json={"category": "task_history"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("备份删不掉", response.text)
        self.assertEqual(self.store().task_ids(), {"t5", "t6", "t7", "t8"})
        self.assertIn(TASK_HISTORY_RECOVERY_SCOPE, settings.read_recovery_record())
        # 重启：还在列表里的任务，复核数据留着；只在坏归档里的，用户已经要求清掉。
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        manager.resume_review_cleanup()
        self.assertTrue((recent / "ledger.json").exists())
        self.assertFalse(archived.exists())
        manager.clear_history()
        self.assertEqual((list(self._backups().iterdir()), recent.exists()), ([], False))

    def test_killed_after_the_backups_are_gone_keeps_listed_review_data(self) -> None:
        self.filled()
        recent, archived = self._review_data("t7", "t0")
        self._damage_id_index()
        self.store().health_status()
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        with patch.object(TaskHistoryArchive, "clear", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            manager.clear_history()
        self.assertEqual((list(self._backups().iterdir()), settings.read_recovery_record()), ([], {}))
        manager.resume_review_cleanup()
        self.assertTrue((recent / "ledger.json").exists())
        self.assertFalse(archived.exists())

    def test_clearing_through_the_manager_leaves_nothing_of_a_damaged_archive(self) -> None:
        self.filled()
        directories = self._review_data("t0", "t4", "t7")
        self._damage_id_index()
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        manager.clear_history()
        self.assertFalse((self.app_data_dir / "backups").exists())
        self.assertFalse(any(path.exists() for path in [*directories, *archive_files(self.path)]))

    def test_clearing_changes_nothing_while_the_archive_is_only_busy(self) -> None:
        self.filled()
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        with patch.object(TaskHistoryArchive, "task_ids", side_effect=OSError("locked")), \
                self.assertRaises(TaskHistoryError):
            manager.clear_history()
        self.assertEqual(len(self.store().task_ids()), 8)

    def test_a_damaged_archive_keeps_delete_marks_at_start(self) -> None:
        self.filled()
        directory = review_store.task_dir("t1")
        directory.mkdir(parents=True)
        (directory / "ledger.json").write_text("页面文字", encoding="utf-8")
        cleanup.mark("t1")
        self.archive.write_bytes(b"damaged" * 1000)
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        manager.resume_review_cleanup()
        self.assertTrue((directory / "ledger.json").exists())
        self.assertTrue((directory / cleanup.MARKER).exists())

    def test_tasks_finishing_together_are_all_kept(self) -> None:
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda index: self.store().upsert(_record(index)), range(60)))
        self.assertEqual(self.store().task_ids(), {f"t{index}" for index in range(60)})
        self.assertEqual(len(self.recent_ids()), 3)

    def test_maintenance_counts_and_resets_the_archive(self) -> None:
        self.filled()
        category = next(item for item in maintenance.data_overview()["categories"] if item["id"] == "task_history")
        self.assertEqual(category["size_bytes"], self.path.stat().st_size + self.archive.stat().st_size)
        self.assertIn(self.archive, maintenance._reset_paths())

    def test_manager_opens_deletes_and_clears_archived_tasks(self) -> None:
        self.filled()
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        self.assertEqual(manager.task_status("t0")["logs"], _record(0)["logs"])
        self.assertEqual(manager.delete_task_record("t0")["removed_count"], 1)
        with patch.object(TaskHistoryArchive, "get", side_effect=OSError("locked")), self.assertRaises(TaskHistoryError):
            manager.task_status("t1")
        self.assertEqual(manager.clear_history(), 7)

    def test_older_tasks_are_listed_page_by_page_without_repeating_recent_ones(self) -> None:
        store = self.filled()
        store.upsert({**store.get("t2"), "state": "stopped"})
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        listed, before, pages = [], None, 0
        while pages == 0 or before is not None:
            page = manager.archived_tasks(before=before, limit=2)
            listed += page["tasks"]
            before, pages = page["next_before"], pages + 1
        self.assertEqual({item["task_id"] for item in listed}, {"t0", "t1", "t3", "t4", "t5"})
        self.assertEqual(len(listed), 5)
        self.assertNotIn("logs", listed[0])
        with TestClient(create_app(task_manager=manager)) as client:
            response = client.get("/api/tasks/archived")
        self.assertEqual(len(response.json()["tasks"]), 5)

    def test_a_damaged_record_is_skipped_and_paging_goes_on(self) -> None:
        self.filled()
        with sqlite3.connect(self.archive) as connection:
            connection.execute("UPDATE records SET summary = CAST(X'7BFF22' AS TEXT) WHERE task_id = 't3'")
            connection.execute("UPDATE records SET summary = '[]' WHERE task_id = 't2'")
            connection.execute("UPDATE records SET summary = '{}' WHERE task_id = 't0'")
        connection.close()
        archive = TaskHistoryArchive(self.path, recovery_scope="x")
        pages, before = [], None
        while not pages or before is not None:
            records, before = archive.page(before=before, limit=2)
            pages.append([record["task_id"] for record in records])
        self.assertEqual(pages, [["t4"], ["t1"], []])
        # 整页都坏时也给出下一页的位置；归档没有被当成坏文件换掉。
        self.assertEqual(archive.page(before=4, limit=1), ([], 3))
        self.assertEqual(self.archived_ids(), {"t0", "t1", "t2", "t3", "t4"})
        self.assertFalse((self.app_data_dir / "backups").exists())

    def test_records_the_archive_could_not_take_are_still_listed(self) -> None:
        with patch.object(TaskHistoryArchive, "add", side_effect=OSError("disk full")):
            self.filled(205, limit=200)
        manager = TranslationTaskManager(history_store=TaskHistoryStore(self.path))
        self.addCleanup(manager.begin_shutdown)
        listed = manager.list_tasks()["recent"] + manager.archived_tasks()["tasks"]
        self.assertEqual({item["task_id"] for item in listed}, {f"t{index}" for index in range(205)})
        self.assertEqual(len(listed), 205)

    def test_review_data_of_archived_tasks_goes_with_their_records(self) -> None:
        def review_data(index: int) -> Path:
            directory = review_store.task_dir(f"t{index}")
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "ledger.json").write_text("页面文字", encoding="utf-8")
            return directory

        self.filled()
        directories = [review_data(index) for index in range(8)]
        manager = TranslationTaskManager(history_store=self.store())
        self.addCleanup(manager.begin_shutdown)
        manager.delete_task_record("t0")
        self.assertEqual([path.exists() for path in directories], [False] + [True] * 7)
        # 上次没删完留下的标记：记录还在归档里就不能当成已删；归档读不了时也不能猜。
        cleanup.mark("t1")
        with patch.object(TaskHistoryArchive, "task_ids", side_effect=OSError("locked")):
            manager.resume_review_cleanup()
            with self.assertRaises(TaskHistoryError):
                manager.delete_task_record("t2")
        self.assertTrue((directories[1] / cleanup.MARKER).exists())
        manager.resume_review_cleanup()
        self.assertTrue((directories[1] / "ledger.json").exists())
        self.assertFalse((directories[1] / cleanup.MARKER).exists())
        manager.clear_history()
        self.assertFalse(any(path.exists() for path in directories))
