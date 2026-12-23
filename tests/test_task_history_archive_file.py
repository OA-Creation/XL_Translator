"""The archive file on its own: what it stores, and what it does when the file is damaged or out of reach."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from pathlib import Path
from unittest.mock import patch

import settings
from core.task_history_archive import ArchiveDamagedError, TaskHistoryArchive, archive_files, archive_path, readable_ids_in
from tests.app_data_isolation import IsolatedAppDataTestCase

IDS = {f"t{index}" for index in range(5)}


def _record(task_id: str) -> dict:
    return {"task_id": task_id, "state": "done", "logs": [{"message": f"{task_id} 的日志"}]}


def _error(code: int) -> sqlite3.Error:
    error = sqlite3.DatabaseError("x")
    error.sqlite_errorcode = code
    return error


class ArchiveFileTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        history = self.app_data_dir / "task_history.json"
        self.path = archive_path(history)
        self.files = archive_files(history)
        self.archive = TaskHistoryArchive(history, recovery_scope="task_history")
        self.archive.add([_record(task_id) for task_id in sorted(IDS)])
        self.good = self.path.read_bytes()

    def _backups(self) -> list[Path]:
        return list((self.app_data_dir / "backups").rglob("*.db"))

    def test_add_get_remove_and_clear(self) -> None:
        self.assertEqual(self.archive.get("t1"), _record("t1"))
        self.assertIsNone(self.archive.get("missing"))
        self.assertEqual((self.archive.remove("t1"), self.archive.remove("t1")), (True, False))
        self.assertNotIn("t1 的日志".encode(), self.path.read_bytes())
        self.assertEqual(self.archive.readable_ids(), (IDS - {"t1"}, True))
        self.archive.clear()
        self.assertFalse(any(path.exists() for path in self.files))
        self.assertEqual(self.archive.task_ids(), set())
        self.assertFalse(self.path.exists())

    def test_every_kind_of_damage_is_backed_up_and_replaced(self) -> None:
        for name, damaged in {
            "not a database": b"damaged" * 1000,
            "id is no longer text": self.good.replace(b"t1", b"\xff1"),
            "unsupported file format": self.good[:47] + b"\x09" + self.good[48:],
        }.items():
            with self.subTest(name):
                self.path.write_bytes(damaged)
                before = set(self._backups())
                with self.assertRaises(ArchiveDamagedError):
                    self.archive.task_ids(recover=False)
                self.assertFalse(self.archive.readable_ids()[1])
                self.assertEqual(set(self._backups()), before)
                self.assertEqual(self.archive.task_ids(), set())
                self.archive.add([_record("new")])
                self.assertEqual(self.archive.task_ids(), {"new"})
                backup = (set(self._backups()) - before).pop()
                self.assertEqual(backup.read_bytes(), damaged)
                self.assertEqual(settings.read_recovery_record()["task_history"]["backup_path"], str(backup))
        with patch.object(TaskHistoryArchive, "_connection", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "")), \
                self.assertRaises(ArchiveDamagedError):
            self.archive.task_ids(recover=False)

    def _assert_kept(self, error: Exception) -> None:
        with patch.object(TaskHistoryArchive, "_connection", side_effect=error), self.assertRaises(OSError) as raised:
            self.archive.task_ids()
        self.assertNotIsInstance(raised.exception, ArchiveDamagedError)
        self.assertEqual((self._backups(), self.path.read_bytes()), ([], self.good))

    def test_an_archive_out_of_reach_is_not_damaged(self) -> None:
        for code in (sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY,
                     sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR_READ, sqlite3.SQLITE_CANTOPEN):
            with self.subTest(code=code):
                self._assert_kept(_error(code))
                with patch.object(TaskHistoryArchive, "_connection", side_effect=_error(code)), \
                        self.assertRaises(OSError):
                    self.archive.readable_ids()

    def test_a_fault_of_the_program_is_not_damage_and_the_ids_are_still_found_for_clearing(self) -> None:
        for error in (
            MemoryError(), sqlite3.ProgrammingError("x"), sqlite3.InterfaceError("x"),
            sqlite3.DataError("string or blob too big"),
            *(_error(code) for code in (
                sqlite3.SQLITE_NOMEM, sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_MISUSE, sqlite3.SQLITE_TOOBIG,
                sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_SCHEMA,
            )),
        ):
            with self.subTest(error=error, code=getattr(error, "sqlite_errorcode", None)):
                self._assert_kept(error)
                with patch.object(TaskHistoryArchive, "_connection", side_effect=error):
                    self.assertEqual(self.archive.readable_ids(), (IDS, False))

    def test_a_mistake_in_our_sql_never_moves_a_good_archive(self) -> None:
        for sql in ("SELECT not_there FROM records", "SELEC task_id FROM records"):
            with self.subTest(sql=sql):
                with self.assertRaises(OSError) as raised:
                    self.archive._run(lambda connection, sql=sql: connection.execute(sql).fetchall())
                self.assertNotIsInstance(raised.exception, ArchiveDamagedError)
                self.assertEqual((self._backups(), self.archive.task_ids()), ([], IDS))
        # 同一种报错，但表结构真的坏了：照样备份换新。
        self.path.write_bytes(self.good.replace(b"summary TEXT", b"sumnary TEXT"))
        self.archive.add([_record("new")])
        self.assertEqual((len(self._backups()), self.archive.task_ids()), (1, {"new"}))

    def test_a_damaged_file_on_a_path_sqlite_cannot_open_gives_no_ids(self) -> None:
        with patch.object(type(self.path), "as_uri", return_value="file://server/share/x.db"):
            self.assertEqual(readable_ids_in(self.path), set())

    def test_half_zeroed_files_never_loop(self) -> None:
        """Such files give rows whose rowid runs backwards."""
        ids = [uuid.UUID(int=index * 2**100 + 7).hex for index in range(300)]
        self.archive.add([_record(task_id) for task_id in ids])
        good = self.path.read_bytes()
        found: list[set[str]] = []

        def read_all() -> None:
            for start in range(512, len(good), 512):
                self.path.write_bytes(good[:start].ljust(len(good), b"\0"))
                found.append(readable_ids_in(self.path))
            self.path.write_bytes(good[: len(good) // 2])  # 没拷完的文件也认得出一部分
            found.append(readable_ids_in(self.path))

        worker = threading.Thread(target=read_all, daemon=True)
        worker.start()
        worker.join(60)
        self.assertFalse(worker.is_alive(), "reading a damaged archive never ended")
        self.assertEqual(len(found), len(range(512, len(good), 512)) + 1)
        self.assertGreater(len(found[-1].intersection(ids)), 100)

    def test_one_damaged_record_does_not_open_and_leaves_the_others(self) -> None:
        connection = sqlite3.connect(self.path)
        with connection:
            connection.execute("UPDATE records SET summary = '{broken' WHERE task_id = 't0'")
            connection.execute("UPDATE records SET summary = CAST(X'7BFF' AS TEXT) WHERE task_id = 't1'")
        connection.close()
        self.assertIsNone(self.archive.get("t0"))
        self.assertIsNone(self.archive.get("t1"))
        self.assertEqual(self.archive.get("t2"), _record("t2"))
        self.assertEqual(self._backups(), [])
