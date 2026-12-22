"""``IsolatedAppDataTestCase`` 收尾时等任务线程退出（``tests.app_data_isolation``）。"""

from __future__ import annotations

import threading

import pytest

from core.runner_base import BaseTaskRunner
from tests.app_data_isolation import IsolatedAppDataTestCase, join_runner_threads


class _HeldRunner(BaseTaskRunner):
    def __init__(self) -> None:
        self._init_runner_shell()
        self.release = threading.Event()

    def _run(self) -> None:
        self.release.wait(30)


class RunnerThreadWaitTests(IsolatedAppDataTestCase):
    def test_timeout_names_the_thread_that_is_still_running(self) -> None:
        runner = _HeldRunner()
        runner._thread_name = "held-runner"
        runner.start()
        self.addCleanup(runner.release.set)
        with pytest.raises(AssertionError, match="held-runner"):
            join_runner_threads([runner._thread], timeout=0.01)

    def test_cleanup_waits_for_runners_started_by_the_case(self) -> None:
        runner = _HeldRunner()

        # 用一个内层用例跑完整的清理流程：它返回时线程必须已经退出。
        class Inner(IsolatedAppDataTestCase):
            def runTest(self) -> None:
                runner.start()
                self.addCleanup(runner.release.set)

        result = Inner().run()
        self.assertTrue(result.wasSuccessful(), result.errors)
        self.assertFalse(runner.is_running())
