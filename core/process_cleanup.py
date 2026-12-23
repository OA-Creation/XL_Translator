"""「完整重置」清任务过程文件夹（``<应用数据>/logs/process/``）：图纸译文、断点、在图纸里改过的译文都在里面。

只删软件自己建的（按文件夹名认），里面的符号链接和目录联接不碰。另一个引擎（命令行、MCP 自己启动的）
正在翻译的不删：重置前先用 ``used_by_another_engine`` 挡住，挡完才开始的也跳过、算没删掉。先给每个文件夹放标记再删：
文件正被占用或中途退出时，下次启动凭标记接着删，有标记的不能再拿来续译。
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

import psutil
from loguru import logger

from core import process_artifacts
from core.review_edit import cleanup

_RUN = re.compile(r"\d+-[A-Za-z0-9_-]{1,64}-[0-9a-f]{32}")
#: 系统时间自动校准时的余量。
_CLOCK_SLACK_SECONDS = 60


def remove_all() -> int:
    """删掉每次任务的过程文件夹。返回还剩几处没删掉。读不了文件夹时抛 OSError。"""
    return _remove(lambda _directory: True)


def used_by_another_engine() -> bool:
    """同一个数据目录可以同时有两个引擎（core/engine_file.py），各自只知道自己的任务。读不了文件夹时抛 OSError。"""
    root = process_artifacts._process_root(create=False)
    return root.is_dir() and any(_in_use(path) for path in _run_directories(root))


def _run_directories(root: Path) -> list[Path]:
    return [path for path in root.iterdir() if _RUN.fullmatch(path.name) and cleanup._is_real_directory(path)]


def _in_use(directory: Path) -> bool:
    """还没结束，而且是另一个还开着的进程在做。旧版本没记进程号的不算。"""
    metadata = process_artifacts._read_metadata(directory)
    if metadata is None or metadata.get("status") != "active":
        return False
    pid = metadata.get("pid")
    if not isinstance(pid, int) or pid == os.getpid():
        return False
    try:
        # 进程号会被重复使用，后来的进程一定比文件夹晚启动。不比相等：改了系统时间，报出来的启动时间会跟着变。
        return psutil.Process(pid).create_time() < metadata["created_ns"] / 1e9 + _CLOCK_SLACK_SECONDS
    except (psutil.NoSuchProcess, ValueError, OverflowError):
        return False
    except psutil.Error as exc:  # 进程还在，只是不让看：当作在用
        logger.debug(f"[完整重置] 看不了进程信息，过程文件先留着：{exc!r}")
        return True


def finish() -> None:
    """启动时：上次重置没删完的接着删。"""
    left = _remove(lambda directory: (directory / process_artifacts.DELETE_MARKER).is_file())
    if left:
        logger.warning(f"[完整重置] 任务过程文件还有 {left} 个删不掉，下次启动再删")


def _remove(wanted: Callable[[Path], bool]) -> int:
    root = process_artifacts._process_root(create=False)
    if not root.is_dir():
        return 0
    with process_artifacts._store_lock(root):
        wanted_runs = [path for path in _run_directories(root) if wanted(path)]
        runs = [path for path in wanted_runs if not _in_use(path)]
        for directory in runs:  # 标记先放齐，中途退出才能接着删
            cleanup._put_marker(directory, process_artifacts.DELETE_MARKER)
        return len(wanted_runs) - len(runs) + sum(_remove_run(directory) for directory in runs)


def _remove_run(directory: Path) -> int:
    marker = directory / process_artifacts.DELETE_MARKER
    left = 0
    try:
        for path in list(cleanup._files(directory)):
            # 已有删不掉的，别的不再逐个等。
            if path != marker and not cleanup._unlink(path, attempts=1 if left else cleanup._ATTEMPTS):
                left += 1
    except OSError as exc:
        logger.warning(f"[完整重置] {directory.name} 读不全：{exc!r}")
        left += 1
    if not left:
        cleanup._unlink(marker)
        cleanup._remove_empty(directory)
    return left
