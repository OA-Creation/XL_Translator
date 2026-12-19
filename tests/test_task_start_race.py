"""启动与停止、退出交错时，不能漏掉已经接受的停止请求。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest

from api.task_manager import TaskConflictError
from core.runner_base import BaseTaskRunner
from core.task_runner_messages import StoppedMsg
from tests.test_phase7_scheduler_contracts import _context_side_effect, _phase7_manager


class ProbeRunner(BaseTaskRunner):
    def __init__(self):
        self._init_runner_shell()
        self.started = False
        self.initialized = False

    def _before_start(self):
        self.initialized = True

    def start(self):
        self.started = True
        super().start()

    def _run(self):
        self._queue.put(StoppedMsg(message="测试结束"))


@pytest.mark.parametrize("action", ["stop", "shutdown", "shutdown_before_registration"])
def test_cancel_during_start(tmp_path, monkeypatch, action):
    manager = _phase7_manager(tmp_path, runners=[])
    runner = ProbeRunner()
    barrier = Barrier(2, timeout=5)
    append = manager._append_event
    before_registration = action == "shutdown_before_registration"

    def build(**kwargs):
        if before_registration:
            barrier.wait()
            barrier.wait()
        return runner

    def append_event(task, event_type, data):
        append(task, event_type, data)
        if event_type == "start" and not before_registration:
            barrier.wait()
            barrier.wait()

    monkeypatch.setattr(manager, "_build_runner", build)
    monkeypatch.setattr(manager, "_append_event", append_event)
    with (
        patch("api.task_manager.task_api_context_for_page", side_effect=_context_side_effect),
        patch("api.task_manager.tm_manager.init_db"),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        future = pool.submit(manager.start_task, surface="word", source_path=str(tmp_path))
        barrier.wait()
        initialized_at_barrier = runner.initialized
        try:
            if action == "stop":
                task_id = manager.list_tasks()["active"][0]["task_id"]
                assert manager.stop_task(task_id)["state"] == "stopping"
            else:
                manager.begin_shutdown()
        finally:
            barrier.wait()
        if before_registration:
            with pytest.raises(TaskConflictError) as error:
                future.result(timeout=5)
            assert error.value.reason == "shutting_down"
        else:
            result = future.result(timeout=5)
            assert result["state"] == "stopped"
            assert runner.stop_requested()
            assert initialized_at_barrier
            assert manager.list_tasks()["recent"][0]["state"] == "stopped"
        assert not runner.started
        assert manager.active_task_count() == 0
        assert not manager._registry.scheduling_risk(task_type="word", group_capacities={})["surface_busy"]


def test_shutdown_rejects_new_starts_before_preflight(tmp_path):
    manager = _phase7_manager(tmp_path, runners=[])
    manager.begin_shutdown()
    with pytest.raises(TaskConflictError) as single:
        manager.start_task(surface="word")
    with pytest.raises(TaskConflictError) as batch:
        manager.start_batch([])
    assert single.value.reason == batch.value.reason == "shutting_down"
