"""几个任务共用一条事件流：每个订阅收到的和单独订阅完全一样，一个任务没了或结束不影响别的。"""

from __future__ import annotations

import threading
import time

from api.task_event_stream import KEEPALIVE_SECONDS, EventSignal, iter_shared_sse
from api.task_manager import SSE_FLUSH_PADDING, ApiTask, TranslationTaskManager
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_api_task_manager_lifecycle import _Lease, _Runner


def _events(chunks: list[str], sub: int) -> list[str]:
    """某条订阅收到的任务事件，写法和单独订阅时一样。"""
    head = f"sub: {sub}\n"
    return [chunk.removeprefix(head) for chunk in chunks if chunk.startswith(f"{head}id: ")]


def _marks(chunks: list[str]) -> list[str]:
    return [chunk.split("\ndata")[0] for chunk in chunks if "event: sub_" in chunk]


class SharedTaskEventsTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.manager = TranslationTaskManager()
        self.addCleanup(self.manager.begin_shutdown)

    def _register(self, task_id: str) -> ApiTask:
        task = ApiTask(
            task_id=task_id, surface="excel", source_path="", source_label=task_id,
            runner=_Runner(), lease=_Lease(), created_at=time.time(),
        )
        self.manager._tasks[task_id] = task
        return task

    def test_each_subscription_gets_the_same_events_as_its_own_stream(self) -> None:
        tasks = [self._register(name) for name in "ab"]
        subscriptions = [("a", 0), ("b", 0), ("a", 2), ("gone", 0)]
        chunks: list[str] = []
        reader = threading.Thread(target=lambda: chunks.extend(self.manager.iter_shared_sse(subscriptions)), daemon=True)
        reader.start()
        for index in range(20):
            for task in tasks:
                self.manager._append_event(task, "log", {"level": "INFO", "message": f"第 {index} 步"})
        for task in tasks:
            task.terminal = True
            self.manager._append_event(task, "done", {"files": 1})
        reader.join(10)
        self.assertFalse(reader.is_alive(), "任务全结束后流要关闭")
        for sub, (task_id, cursor) in enumerate(subscriptions[:3]):
            alone = [chunk for chunk in self.manager.iter_sse(task_id, after_event_id=cursor) if chunk != SSE_FLUSH_PADDING]
            self.assertEqual(_events(chunks, sub), alone)
        marks = _marks(chunks)
        self.assertEqual(marks[:4], [
            "sub: 0\nevent: sub_open", "sub: 1\nevent: sub_open", "sub: 2\nevent: sub_open", "sub: 3\nevent: sub_missing",
        ])
        self.assertEqual(sorted(marks[4:]), [f"sub: {sub}\nevent: sub_end" for sub in range(3)])
        self.assertEqual(chunks[-1], SSE_FLUSH_PADDING)

    def test_an_event_is_delivered_at_once_and_shutdown_closes_the_stream(self) -> None:
        self._register("quiet")
        task = self._register("busy")
        arrived: list[float] = []
        closed = threading.Event()

        def read() -> None:
            for chunk in self.manager.iter_shared_sse([("quiet", 0), ("busy", 0)]):
                if "hello" in chunk:
                    arrived.append(time.monotonic())
            closed.set()

        threading.Thread(target=read, daemon=True).start()
        time.sleep(0.2)
        sent = time.monotonic()
        self.manager._append_event(task, "log", {"level": "INFO", "message": "hello"})
        self.manager.begin_shutdown()
        self.assertTrue(closed.wait(5), "退出时不能等到 15 秒的保活")
        self.assertLess(arrived[0] - sent, 2)

    def test_a_notice_between_reading_and_waiting_is_not_missed(self) -> None:
        signal = EventSignal()
        seen = signal.seen()
        signal.notify()
        started = time.monotonic()
        self.assertTrue(signal.wait(seen, KEEPALIVE_SECONDS))
        self.assertLess(time.monotonic() - started, 1)

    def test_without_subscriptions_the_stream_just_ends(self) -> None:
        chunks = list(iter_shared_sse([], signal=EventSignal(), shutting_down=lambda: False))
        self.assertEqual(chunks, [SSE_FLUSH_PADDING])

    def test_the_address_reads_task_ids_and_event_numbers(self) -> None:
        from fastapi.testclient import TestClient

        from api.app import create_app

        task = self._register("t1")
        for message in ("一", "二"):
            self.manager._append_event(task, "log", {"level": "INFO", "message": message})
        task.terminal = True
        app = create_app()
        app.state.task_manager = self.manager
        with TestClient(app) as client:
            text = client.get("/api/task-events", params={"sub": ["t1:1", "t1:x", "gone:3"]}).text
        self.assertEqual([line for line in text.splitlines() if line.startswith("id:")], ["id: 2", "id: 1", "id: 2"])
        self.assertIn("sub: 2\nevent: sub_missing\n", text)

