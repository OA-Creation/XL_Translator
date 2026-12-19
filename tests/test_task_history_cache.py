"""Work package 1.4 (design doc 3.4): task history kept in memory, writes merged.

Contracts pinned here:

* the task list answers from memory and never re-reads an unchanged file;
* an outside change to the file is picked up while memory has nothing unsaved;
* progress events only touch memory; one shared writer folds every running
  task into a single write per interval; state and phase changes write at once;
* a clear through another store (the maintenance page) is seen everywhere and
  never written back;
* ``TRANSLATOR_TASK_HISTORY_CACHE=0`` restores the old behaviour.
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from api.task_manager import ApiTask, TranslationTaskManager
from core import task_history as task_history_module
from core.task_history import TASK_HISTORY_CACHE_ENV, TaskHistoryStore
from tests.app_data_isolation import IsolatedAppDataTestCase


class _Lease:
    def release(self) -> None:
        return None

    def scheduler_for(self, group):
        return None


class _Runner:
    def __init__(self) -> None:
        self.stopped = threading.Event()

    def start(self) -> None:
        return None

    def stop(self) -> None:
        self.stopped.set()

    def needs_poll(self) -> bool:
        return not self.stopped.is_set()

    def get_message(self, timeout: float = 0.05):
        return None


class _CountingIO:
    """Counts full reads and writes of the history file."""

    def __init__(self) -> None:
        self.reads = 0
        self.writes = 0
        self._real_read = TaskHistoryStore._read_locked
        self._real_write = TaskHistoryStore._write_locked

    def __enter__(self) -> "_CountingIO":
        counter = self

        def read(store, *args, **kwargs):
            counter.reads += 1
            return counter._real_read(store, *args, **kwargs)

        def write(store, *args, **kwargs):
            counter.writes += 1
            return counter._real_write(store, *args, **kwargs)

        self._patches = [
            patch.object(TaskHistoryStore, "_read_locked", read),
            patch.object(TaskHistoryStore, "_write_locked", write),
        ]
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *exc) -> None:
        for item in self._patches:
            item.stop()


class _HistoryCase(IsolatedAppDataTestCase):
    cache_setting = "1"

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {TASK_HISTORY_CACHE_ENV: self.cache_setting})
        env.start()
        self.addCleanup(env.stop)
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.app_data_dir / "task_history.json"

    def file_records(self) -> list[dict]:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text(encoding="utf-8"))


class StoreCacheTests(_HistoryCase):
    def test_unchanged_file_is_read_once(self) -> None:
        store = TaskHistoryStore(self.path)
        store.upsert({"task_id": "a", "state": "done"})
        with _CountingIO() as io:
            for _ in range(50):
                self.assertEqual([r["task_id"] for r in store.records()], ["a"])
        self.assertEqual(io.reads, 0)

    def test_outside_change_is_picked_up_when_memory_is_clean(self) -> None:
        store = TaskHistoryStore(self.path)
        store.upsert({"task_id": "a", "state": "done"})
        store.records()
        self.path.write_text(json.dumps([{"task_id": "outside", "state": "done", "pad": "x" * 10}]), encoding="utf-8")
        self.assertEqual([r["task_id"] for r in store.records()], ["outside"])

    def test_memory_only_update_reaches_the_file_on_flush(self) -> None:
        store = TaskHistoryStore(self.path)
        store.upsert({"task_id": "a", "state": "running", "n": 1})
        store.upsert({"task_id": "a", "state": "running", "n": 2}, write=False)
        self.assertEqual(self.file_records()[0]["n"], 1)
        self.assertEqual(store.records()[0]["n"], 2)
        self.assertTrue(store.has_unwritten_updates())
        self.assertTrue(store.flush())
        self.assertEqual(self.file_records()[0]["n"], 2)
        self.assertFalse(store.has_unwritten_updates())
        self.assertFalse(store.flush())

    def test_unsaved_memory_wins_over_an_outside_edit(self) -> None:
        store = TaskHistoryStore(self.path)
        store.upsert({"task_id": "a", "n": 1})
        store.upsert({"task_id": "a", "n": 2}, write=False)
        self.path.write_text(json.dumps([{"task_id": "outside"}]), encoding="utf-8")
        self.assertEqual([r["task_id"] for r in store.records()], ["a"])
        store.flush()
        self.assertEqual([r["task_id"] for r in self.file_records()], ["a"])

    def test_clear_through_another_store_is_never_written_back(self) -> None:
        manager_store = TaskHistoryStore(self.path)
        manager_store.upsert({"task_id": "a", "n": 1})
        manager_store.upsert({"task_id": "a", "n": 2}, write=False)
        maintenance_store = TaskHistoryStore(self.path)
        self.assertEqual(maintenance_store.clear(), 1)
        self.assertEqual(manager_store.records(), [])
        self.assertFalse(manager_store.flush())
        self.assertFalse(self.path.exists())

    def test_deleted_file_is_seen_as_empty(self) -> None:
        store = TaskHistoryStore(self.path)
        store.upsert({"task_id": "a"})
        self.path.unlink()
        self.assertEqual(store.records(), [])

    def test_unreadable_file_is_not_cached_and_still_blocks_writes(self) -> None:
        store = TaskHistoryStore(self.path)
        store.upsert({"task_id": "a"})
        real = Path.read_bytes

        def failing(path_self):
            if path_self == self.path:
                raise PermissionError("locked")
            return real(path_self)

        self.path.write_text(json.dumps([{"task_id": "b"}]), encoding="utf-8")
        with patch.object(Path, "read_bytes", failing):
            self.assertEqual(store.records(), [])
            with self.assertRaises(task_history_module.TaskHistoryError):
                store.upsert({"task_id": "c"})
        self.assertEqual([r["task_id"] for r in store.records()], ["b"])


class StoreCacheOffTests(_HistoryCase):
    cache_setting = "0"

    def test_switch_off_reads_every_time_and_writes_every_update(self) -> None:
        store = TaskHistoryStore(self.path)
        store.upsert({"task_id": "a", "n": 1})
        store.upsert({"task_id": "a", "n": 2}, write=False)
        self.assertEqual(self.file_records()[0]["n"], 2)
        with _CountingIO() as io:
            store.records()
            store.records()
        self.assertEqual(io.reads, 2)


class ManagerMergedWriteTests(_HistoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.manager = TranslationTaskManager(history_store=TaskHistoryStore(self.path))
        # Keep the background writer out of the way unless a test wants it.
        self.manager._history_flush_interval = 3600
        self.addCleanup(self.manager.begin_shutdown)

    def _register(self, task_id: str) -> ApiTask:
        task = ApiTask(
            task_id=task_id,
            surface="excel",
            source_path="",
            source_label=task_id,
            runner=_Runner(),
            lease=_Lease(),
            created_at=time.time(),
        )
        self.manager._tasks[task_id] = task
        return task

    def _progress(self, task: ApiTask, phase_index: int, percent: float) -> None:
        with task.condition:
            task.progress = {"phase_index": phase_index, "phase_total": 3, "phase_name": "翻译",
                             "overall_percent": percent}
        self.manager._append_event(task, "progress", {"percent": percent})

    def test_progress_and_log_events_write_once_then_stay_in_memory(self) -> None:
        task = self._register("t1")
        with _CountingIO() as io:
            self._progress(task, 1, 0)
            for index in range(300):
                self.manager._append_event(task, "log", {"level": "INFO", "message": f"line {index}"})
                self._progress(task, 1, index / 10)
        # The first event records the phase; everything after is memory-only.
        self.assertEqual(io.writes, 1)
        self.assertTrue(task.history_dirty)

    def test_state_and_phase_changes_are_written_at_once(self) -> None:
        task = self._register("t1")
        self._progress(task, 1, 0)
        self._progress(task, 2, 50)
        self.assertEqual(self.file_records()[0]["progress"]["phase_index"], 2)
        with task.condition:
            task.state = "paused"
        self.manager._append_event(task, "paused", {"state": "paused"})
        self.assertEqual(self.file_records()[0]["state"], "paused")

    def test_one_write_covers_every_running_task(self) -> None:
        first = self._register("t1")
        second = self._register("t2")
        self._progress(first, 1, 0)
        self._progress(second, 1, 0)
        for index in range(20):
            self.manager._append_event(first, "log", {"level": "INFO", "message": f"a{index}"})
            self.manager._append_event(second, "log", {"level": "INFO", "message": f"b{index}"})
        with _CountingIO() as io:
            self.manager.flush_running_history()
        self.assertEqual(io.writes, 1)
        on_disk = {r["task_id"]: r for r in self.file_records()}
        self.assertEqual(len(on_disk["t1"]["logs"]), 20)
        self.assertEqual(len(on_disk["t2"]["logs"]), 20)
        self.assertFalse(first.history_dirty)
        self.assertFalse(second.history_dirty)
        with _CountingIO() as io:
            self.manager.flush_running_history()
        self.assertEqual(io.writes, 0)

    @contextmanager
    def _delayed_batch(self):
        # Pause after the snapshot, before acquiring the real history lock.
        barrier = threading.Barrier(2, timeout=5)
        owner = threading.current_thread()
        lock = self.manager._pending_history_lock

        class DelayedLock:
            def __enter__(self):
                if threading.current_thread() is not owner:
                    barrier.wait()
                    barrier.wait()
                return lock.__enter__()

            def __exit__(self, *exc):
                return lock.__exit__(*exc)

        with patch.object(self.manager, "_pending_history_lock", DelayedLock()), ThreadPoolExecutor(1) as pool:
            writer = pool.submit(self.manager.flush_running_history)
            barrier.wait()
            try:
                yield
            finally:
                barrier.wait()
                writer.result(timeout=5)

    def test_delayed_batch_cannot_replace_finished_result(self) -> None:
        task = self._register("finished")
        self._progress(task, 1, 0)
        self._progress(task, 1, 30)
        with self._delayed_batch():
            with task.condition:
                task.state = "done"
                task.terminal = True
                task.result = {"api_call_count": 7}
                self.manager._append_event(task, "done", task.result)
            self.assertEqual(self.file_records()[0]["state"], "done")
        for record in (self.file_records()[0], self.manager.list_tasks()["recent"][0]):
            self.assertEqual(record["state"], "done")
            self.assertEqual(record["result"]["api_call_count"], 7)
        self.assertFalse(task.history_dirty)

    def test_delayed_batch_cannot_restore_deleted_task(self) -> None:
        task = self._register("deleted")
        self._progress(task, 1, 0)
        self._progress(task, 1, 30)
        with self._delayed_batch():
            with task.condition:
                task.state = "done"
                task.terminal = True
                self.manager._append_event(task, "done", {})
            self.manager.delete_task_record(task.task_id)
        self.assertEqual(self.file_records(), [])
        self.assertEqual(self.manager.list_tasks()["recent"], [])

    def test_late_terminal_write_cannot_undo_removal_or_clear(self) -> None:
        for action in ("remove", "clear"):
            with self.subTest(action=action):
                task = self._register(action)
                task.state = "done"
                task.terminal = True
                self.manager._persist_task(task)
                with task.condition:
                    snapshot = self.manager._history_snapshot(task)
                if action == "remove":
                    self.manager.delete_task_record(task.task_id)
                    # Even a holder of the retired task cannot recreate its record.
                    self.manager._persist_task(task)
                else:
                    self.manager.clear_history()
                self.manager._write_task_history(task, *snapshot)
                self.assertEqual(self.file_records(), [])
                self.assertEqual(self.manager.list_tasks()["recent"], [])

    def test_batch_supersedes_failed_progress_write_before_retry(self) -> None:
        task = self._register("retry")
        self._progress(task, 1, 0)
        self._progress(task, 1, 20)
        with patch.object(self.manager._history, "upsert", side_effect=OSError("disk full")):
            self.manager._persist_task(task)
        self._progress(task, 1, 40)
        self.assertIn(task.task_id, self.manager._pending_history)
        self.manager.flush_running_history()
        self.manager.flush_history()
        self.assertEqual(self.file_records()[0]["progress"]["overall_percent"], 40)

    def test_background_writer_flushes_held_back_updates(self) -> None:
        self.manager._history_flush_interval = 0.05
        task = self._register("t1")
        self._progress(task, 1, 0)
        self.manager._append_event(task, "log", {"level": "INFO", "message": "held back"})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            records = self.file_records()
            if records and records[0].get("logs"):
                break
            time.sleep(0.02)
        self.assertEqual(self.file_records()[0]["logs"][-1]["message"], "held back")

    def test_writer_thread_ends_when_no_task_runs(self) -> None:
        self.manager._history_flush_interval = 0.02
        task = self._register("t1")
        self._progress(task, 1, 0)
        self.manager._append_event(task, "log", {"level": "INFO", "message": "x"})
        writer = self.manager._history_writer
        self.assertIsNotNone(writer)
        with task.condition:
            task.terminal = True
            task.state = "done"
        writer.join(timeout=5)
        self.assertFalse(writer.is_alive())

    def test_task_list_answers_from_memory(self) -> None:
        for index in range(30):
            self.manager._history.upsert({"task_id": f"old{index}", "state": "done", "terminal": True,
                                          "updated_at": index, "logs": [{"message": "m"}] * 50})
        with _CountingIO() as io:
            for _ in range(20):
                listing = self.manager.list_tasks()
        self.assertEqual(io.reads, 0)
        self.assertEqual(len(listing["recent"]), 30)
        self.assertNotIn("logs", listing["recent"][0])

    def test_history_record_is_a_private_copy(self) -> None:
        self.manager._history.upsert({"task_id": "done1", "state": "done", "terminal": True,
                                      "result": {"files": [1]}})
        record = self.manager._history_record("done1")
        record["result"]["files"].append(2)
        self.assertEqual(self.manager._history_record("done1")["result"]["files"], [1])

    def test_shutdown_writes_out_memory_only_progress(self) -> None:
        task = self._register("t1")
        self._progress(task, 1, 0)
        for index in range(10):
            self.manager._append_event(task, "log", {"level": "INFO", "message": f"l{index}"})
        self.manager.shutdown(timeout=0.2)
        record = self.file_records()[0]
        self.assertEqual(record["state"], "interrupted")
        self.assertEqual(len(record["logs"]), 10)
