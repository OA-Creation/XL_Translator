"""只管理本次写入的临时文件，发布方式由调用方决定。"""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from loguru import logger


@contextmanager
def staged_output(directory: Path, suffix: str) -> Iterator[Path]:
    """在目标所在卷独占创建临时文件，退出时清理尚未发布的副本。"""
    path = directory / f".{uuid4().hex}{suffix}"
    path.touch(exist_ok=False)
    try:
        yield path
    finally:
        try:
            try:
                path.unlink(missing_ok=True)
            except PermissionError as exc:
                if os.name != "nt":
                    raise
                # copy2 可能带来 Windows 只读属性，连删除也会被拒绝。
                logger.debug("清除暂存文件只读属性后重试删除：{}：{!r}", path, exc)
                os.chmod(path, stat.S_IWRITE)
                path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("清理暂存文件失败：{}：{!r}", path, exc)
