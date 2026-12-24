"""测试共用的设置。

全文审校（工作包 4，``core.full_review_step``）在应用里总是做：任务末尾先给模型做一次小测验，再按窗口
发审校请求。以前写的流程测试用假引擎、按请求次数断言，审校请求会打乱它们的计数，而且和它们要测的
东西无关。所以测试里默认把 ``run_step`` 换成「没做」（返回 None），专测审校的用例标
``@pytest.mark.full_review`` 跑真的。
"""

from __future__ import annotations

from collections.abc import Iterator
import os
import sys

from tests.app_data_isolation import (
    assert_not_using_real_app_data,
    ensure_isolated_app_data_env,
)

# Earliest possible hook in pytest: isolate TRANSLATOR_APP_DATA_DIR before any
# project module (config.py / settings.py) is imported.
ensure_isolated_app_data_env()
# pytest-xdist workers inherit one directory from the controller.  Sharing it lets one worker
# read keys.json or hold .store.lock while another writes, which Windows refuses (WinError 5)
# or times out on.  Done here and not in tests/__init__: engines started by a test import that too.
_WORKER = os.environ.get("PYTEST_XDIST_WORKER")
if _WORKER and "config" not in sys.modules:
    os.environ["TRANSLATOR_APP_DATA_DIR"] = os.path.join(os.environ["TRANSLATOR_APP_DATA_DIR"], _WORKER)
    os.makedirs(os.environ["TRANSLATOR_APP_DATA_DIR"], exist_ok=True)

import pytest  # noqa: E402

# 先把 PyMuPDF 载进来。用例里的 patch.dict(sys.modules, …) 退出时会把期间新载入的模块一起丢掉，
# 下一个用例再载一份；PyMuPDF 载第二份时如果正好在回收旧的那份，整个测试进程会段错误退出。
# 全量跑时有测试文件在开头就载入了它，所以只有单独跑几个文件时才碰得到。应用里不会反复载入。
try:
    import pymupdf  # noqa: E402, F401
except ImportError:
    pass


def pytest_configure(config: pytest.Config) -> None:
    ensure_isolated_app_data_env()
    config.addinivalue_line("markers", "full_review: 真的跑全文审校（不把 core.full_review_step.run_step 换掉）")


@pytest.fixture(scope="session", autouse=True)
def _guard_real_app_data_session() -> Iterator[None]:
    ensure_isolated_app_data_env()
    import config as app_config

    assert_not_using_real_app_data(config_module=app_config)
    yield
    assert_not_using_real_app_data(config_module=app_config)


@pytest.fixture(autouse=True)
def _guard_real_app_data_per_test() -> None:
    assert_not_using_real_app_data()


@pytest.fixture(autouse=True)
def _full_review_only_when_marked(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("full_review") is None:
        monkeypatch.setattr("core.full_review_step.run_step", lambda **_kwargs: None)


@pytest.fixture(autouse=True)
def _tests_run_as_on_a_free_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """跑测试的机器忙不忙，不能改变同时处理几页、用几个线程。"""
    from core import machine_load

    monkeypatch.setattr(machine_load, "_MONITOR", machine_load.LoadMonitor(
        memory_room=lambda: machine_load.ROOM_FULL, cpu_seconds=lambda: None))


# Windows 上开着的文件删不掉：用例结束、TemporaryDirectory 清理时，任务日志（app.log）的
# 写入句柄还挂在 logging 上，没被回收的 sqlite 连接还占着 tm.db，整个用例就报 WinError 32。
# 这是测试自己收尾的问题（应用运行时数据目录不会被删），所以在这里统一处理：清理失败时先关掉
# 指向这个目录的任务日志、回收一遍垃圾，再删一次。Linux / macOS 上第一次就删得掉，不受影响。
if sys.platform == "win32":
    import gc
    import tempfile

    _original_rmtree = tempfile.TemporaryDirectory._rmtree

    def _release_files_under(name: str) -> None:
        from core import task_logger

        installed = getattr(task_logger, "_installed_log_path", None)
        root = os.path.normcase(os.path.abspath(name))
        if installed is not None and os.path.normcase(os.path.abspath(installed)).startswith(root + os.sep):
            task_logger._remove_file_handlers()
        gc.collect()

    def _rmtree_releasing_open_files(cls, name, *args, **kwargs):
        try:
            return _original_rmtree.__func__(cls, name, *args, **kwargs)
        except PermissionError:
            _release_files_under(name)
            return _original_rmtree.__func__(cls, name, *args, **kwargs)

    tempfile.TemporaryDirectory._rmtree = classmethod(_rmtree_releasing_open_files)
