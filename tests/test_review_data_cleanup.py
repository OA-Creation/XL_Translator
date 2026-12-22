"""删除任务记录：正在用的拒绝，删掉以后晚到的保存不再写复核数据。"""

from __future__ import annotations

import threading
from contextlib import suppress
from unittest.mock import patch

from api.cad_review_service import CadReviewService
from api.review_ask_service import RUNNING, ReviewAskService
from api.review_edit_service import ReviewEditService
from api.task_contracts import TaskConflictError, TaskNotFoundError
from api.task_manager import ApiTask, TranslationTaskManager
from core.review_edit import cleanup, store
from core.task_history import TaskHistoryStore
from tests.app_data_isolation import IsolatedAppDataTestCase


class ReviewDataCleanupTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        self.manager = TranslationTaskManager(history_store=TaskHistoryStore(self.app_data_dir / "task_history.json"))

    def _task(self, task_id: str) -> None:
        self.manager._history.upsert({"task_id": task_id, "state": "done", "terminal": True})

    def _live(self, task_id: str, **fields) -> ApiTask:
        task = ApiTask(
            task_id=task_id, surface="pdf", source_path="", source_label="", runner=object(), lease=None,
            created_at=0.0, state="done", terminal=True, **fields,
        )
        self.manager._tasks[task_id] = task
        return task

    # ── 正在用的不删 ──

    def test_busy_tasks_keep_record_and_data(self) -> None:
        self._task("mine")
        task = self._live("mine", rerun_active=True)
        service = ReviewEditService(self.manager, None)

        def refused() -> None:
            with self.assertRaises(TaskConflictError):
                self.manager.delete_task_record("mine")
            self.assertEqual(len(self.manager._history.records()), 1)

        refused()
        task.rerun_active, task.terminal = False, False
        refused()
        del self.manager._tasks["mine"]
        with self.manager.pdf_review_rewrite_lock("mine"):
            refused()
            self.assertRaises(TaskConflictError, self.manager.clear_history)
        service._rewrites["mine"] = {"active": True}
        refused()
        self.assertRaises(TaskConflictError, self.manager.clear_history)
        service._rewrites.clear()
        cad = CadReviewService(self.manager)
        cad._rewrites["mine"] = {"active": True}
        refused()
        self.assertRaises(TaskConflictError, self.manager.clear_history)
        cad._rewrites.clear()
        self.manager.delete_task_record("mine")

    def test_a_page_operation_cannot_start_on_a_deleted_task(self) -> None:
        task = self._live("mine")
        self._task("mine")
        self.manager.delete_task_record("mine")
        with self.assertRaises(TaskNotFoundError):
            self.manager._claim_page_operation(task)

    def test_late_saves_are_refused_after_one_or_all_records_went(self) -> None:
        for name, delete in (("one", lambda: self.manager.delete_task_record("one")), ("all", self.manager.clear_history)):
            with self.subTest(name):
                self._task(name)
                live = self._live(name)
                service = ReviewEditService(self.manager, None)
                store.save_asks(name, {"f\0k": {"file": "f", "key": "k", "state": RUNNING, "token": "t"}})

                def answer_after_deletion(*_args, delete=delete):
                    delete()
                    return {"state": "ready", "translation": "晚到的译文"}

                with patch.object(ReviewAskService, "_ask", side_effect=answer_after_deletion):
                    service.asks._run(name, "f\0k", "t", "zh")
                for late in (
                    lambda: service.save(name, "f", "k", "晚到的修改"),
                    lambda: service.undo_all(name),
                    lambda: service.asks.settle(name, "g", "k", accept=False),
                ):
                    self.assertRaises(TaskNotFoundError, late)
                for late in (service.asks.cancel, service.asks.drop_batch):
                    with suppress(TaskNotFoundError):
                        late(name, "f", "k")
                self.manager._persist_task(live)
                self.assertEqual(self.manager._history.records(), [])
                self.assertNotIn("晚到", repr(store.load_asks(name)))
                self.assertFalse((store.task_dir(name) / store.EDITS_NAME).exists())

    def test_a_save_in_progress_is_waited_for(self) -> None:
        self._task("mine")
        worker = threading.Thread(target=self.manager.delete_task_record, args=("mine",))
        with cleanup.DATA_LOCK:
            worker.start()
            worker.join(0.2)
            self.assertEqual(len(self.manager._history.records()), 1)
        worker.join(10)
        self.assertEqual(self.manager._history.records(), [])

