"""Shared app-data isolation for tests that start a real task manager.

``TranslationTaskManager`` persists task-center summaries, task logs and TM
rows.  Constructed without isolation it writes them into the developer's own
installation, where they later show up as phantom tasks in the app.  Patching
``settings.APP_DATA_DIR`` is enough: the history store and the task logger both
resolve their file from it when they are created.
"""

from __future__ import annotations

import atexit
from collections.abc import Callable, Mapping, MutableMapping
import os
from pathlib import Path
import shutil
import sys
import tempfile
from tempfile import TemporaryDirectory
import threading
import time
from types import ModuleType
import unittest
from unittest.mock import patch

APP_DATA_DIR_ENV = "TRANSLATOR_APP_DATA_DIR"
REAL_APP_DATA_RELATIVE = Path("Library") / "Application Support" / "Translator"
CONFIG_APP_DATA_ATTRS = (
    "APP_DATA_DIR",
    "DB_PATH",
    "SETTINGS_PATH",
    "KEYS_PATH",
    "LOG_PATH",
    "BACKUPS_DIR",
)
SETTINGS_APP_DATA_ATTRS = (
    "APP_DATA_DIR",
    "SETTINGS_PATH",
    "KEYS_PATH",
    "RECOVERY_PATH",
    "BACKUPS_DIR",
)


def real_app_data_dir(home: Path | None = None) -> Path:
    """Return the macOS real Translator app-data directory under ``home``."""
    base_home = Path.home() if home is None else Path(home)
    return base_home / REAL_APP_DATA_RELATIVE


def _expand_path(candidate: str | os.PathLike[str], home: Path) -> Path:
    text = os.fspath(candidate)
    if text == "~":
        return home
    if text.startswith("~/") or text.startswith("~\\"):
        return home / text[2:]
    return Path(text).expanduser()


def is_inside_real_app_data_dir(
    candidate: str | os.PathLike[str],
    *,
    home: Path | None = None,
) -> bool:
    """Return True when ``candidate`` resolves to or inside the real app-data folder."""
    text = os.fspath(candidate)
    if not text or not text.strip():
        return False
    base_home = Path.home() if home is None else Path(home)
    cand_resolved = _expand_path(text, base_home).resolve(strict=False)
    real_resolved = (base_home / REAL_APP_DATA_RELATIVE).resolve(strict=False)
    if cand_resolved.is_relative_to(real_resolved):
        return True
    if sys.platform in {"darwin", "win32"}:
        return Path(str(cand_resolved).casefold()).is_relative_to(
            Path(str(real_resolved).casefold())
        )
    return False


def ensure_isolated_app_data_env(
    env: MutableMapping[str, str] | None = None,
    *,
    home: Path | None = None,
    temp_dir_factory: Callable[[], str] | None = None,
) -> str:
    """Ensure ``TRANSLATOR_APP_DATA_DIR`` is set and outside the real folder."""
    target_env = os.environ if env is None else env
    current = target_env.get(APP_DATA_DIR_ENV)
    if current and current.strip() and not is_inside_real_app_data_dir(current, home=home):
        return current
    if temp_dir_factory is not None:
        isolated = str(temp_dir_factory())
    else:
        isolated = tempfile.mkdtemp(prefix="translator-pytest-app-data-")
        atexit.register(shutil.rmtree, isolated, ignore_errors=True)
    target_env[APP_DATA_DIR_ENV] = isolated
    return isolated


def find_real_app_data_violations(
    *,
    config_module: ModuleType | None = None,
    settings_module: ModuleType | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[str]:
    """Return descriptions of any app-data paths resolving inside the real folder."""
    violations: list[str] = []

    cfg = sys.modules.get("config") if config_module is None else config_module
    if cfg is not None:
        for attr in CONFIG_APP_DATA_ATTRS:
            value = getattr(cfg, attr, None)
            if isinstance(value, (str, os.PathLike)) and is_inside_real_app_data_dir(value, home=home):
                violations.append(f"config.{attr}={value}")

    stg = sys.modules.get("settings") if settings_module is None else settings_module
    if stg is not None:
        for attr in SETTINGS_APP_DATA_ATTRS:
            value = getattr(stg, attr, None)
            if isinstance(value, (str, os.PathLike)) and is_inside_real_app_data_dir(value, home=home):
                violations.append(f"settings.{attr}={value}")

    target_env = os.environ if env is None else env
    raw_env = target_env.get(APP_DATA_DIR_ENV)
    if raw_env and raw_env.strip() and is_inside_real_app_data_dir(raw_env, home=home):
        violations.append(f"os.environ[{APP_DATA_DIR_ENV!r}]={raw_env!r}")

    return violations


def assert_not_using_real_app_data(
    *,
    config_module: ModuleType | None = None,
    settings_module: ModuleType | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> None:
    """Fail immediately if any app-data path resolves inside the real folder."""
    violations = find_real_app_data_violations(
        config_module=config_module,
        settings_module=settings_module,
        env=env,
        home=home,
    )
    if violations:
        real_dir = real_app_data_dir(home=home)
        details = "; ".join(violations)
        raise AssertionError(
            f"Refusing to run test against real app-data folder ({real_dir}): {details}. "
            f"Set {APP_DATA_DIR_ENV} to a temporary directory before importing config/settings "
            f"(or use IsolatedAppDataTestCase)."
        )


RUNNER_EXIT_TIMEOUT = 30.0


def join_runner_threads(threads: list[threading.Thread], *, timeout: float = RUNNER_EXIT_TIMEOUT) -> None:
    """Wait for runner threads to exit; fail with their names if any is still alive."""
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    alive = [thread.name for thread in threads if thread.is_alive()]
    if alive:
        raise AssertionError(
            f"任务线程 {timeout:g} 秒内没有退出：{', '.join(alive)}。"
            "这时删临时目录，Windows 上会因为文件还开着而失败；用例应让任务结束（停止或放行假模型）。"
        )


class IsolatedAppDataTestCase(unittest.TestCase):
    """Point one test case's app data at a temporary directory."""

    def setUp(self) -> None:
        super().setUp()
        import config as config_module
        from core import diagnostics, process_artifacts, tm_manager
        import settings as settings_module

        assert_not_using_real_app_data(
            config_module=config_module,
            settings_module=settings_module,
        )
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app_data_dir = Path(temporary.name) / "app-data"
        if is_inside_real_app_data_dir(self.app_data_dir):
            raise AssertionError(
                f"Refusing to run test: temporary app_data_dir ({self.app_data_dir}) "
                f"resolves inside the real Translator folder ({real_app_data_dir()})."
            )
        for patcher in (
            patch.object(settings_module, "APP_DATA_DIR", self.app_data_dir),
            patch.object(settings_module, "SETTINGS_PATH", self.app_data_dir / "settings.json"),
            patch.object(settings_module, "KEYS_PATH", self.app_data_dir / "keys.json"),
            patch.object(settings_module, "RECOVERY_PATH", self.app_data_dir / "recovery.json"),
            patch.object(settings_module, "BACKUPS_DIR", self.app_data_dir / "backups"),
            patch.object(tm_manager, "BACKUPS_DIR", self.app_data_dir / "backups"),
            patch.object(tm_manager, "DB_PATH", self.app_data_dir / "tm.db"),
            # 任务结束时会写一份匿名诊断记录（「导出诊断」导出的就是它）。
            patch.object(diagnostics, "DIAGNOSTICS_DIR", self.app_data_dir / "diagnostics"),
            patch.object(diagnostics, "DIAGNOSTIC_RECORDS_DIR", self.app_data_dir / "diagnostics" / "records"),
            # 过程目录（logs/process：续译记账、调用记录等）。process_artifacts 导入时就从 config 定死了
            # APP_DATA_DIR，只 patch settings 管不到它：整轮测试（pytest -n auto 的各个进程也一样）就共用
            # 同一个过程目录，并行的用例互相看见对方的记账、按保留规则删掉对方的目录。
            patch.object(process_artifacts, "APP_DATA_DIR", self.app_data_dir),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # 开发机上若设了 MIMO_API_KEY 之类的环境变量，取密钥会落到它上面，
        # 「没填密钥」的用例就变成拿真密钥去连。这里一律清掉，只认测试自己存的。
        api_key_env = patch.dict(
            os.environ,
            {name: "" for name in os.environ if name.endswith("_API_KEY") or name.endswith("_API_KEY_ID")},
        )
        api_key_env.start()
        self.addCleanup(api_key_env.stop)
        self._wait_for_runner_threads_on_cleanup()

    def _wait_for_runner_threads_on_cleanup(self) -> None:
        """收尾时先等任务线程退出，再撤掉上面的替换、删数据目录。

        任务发出完成消息后线程还要收尾（过程记录占着 ``logs/process/.store.lock``），任务中心
        一收到消息就报完成；不等线程就删目录，Windows 上偶发删不掉。要放在 ``setUp`` 最后登记：
        清理按登记的倒序执行，这样它排在子类的清理之后、本类的清理之前。
        """
        from core.runner_base import BaseTaskRunner

        threads: list[threading.Thread] = []
        original_start = BaseTaskRunner.start

        def start(runner: BaseTaskRunner) -> None:
            original_start(runner)
            threads.append(runner._thread)

        patcher = patch.object(BaseTaskRunner, "start", start)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(join_runner_threads, threads)
