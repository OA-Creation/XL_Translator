"""Windows 上文件被别的程序短暂占用时，等一下再试。

杀毒软件、备份软件或本软件自己正开着一份文件时，Windows 会拒绝替换和删除它（WinError 5 / 32），
通常几十毫秒后就放开。真的没有权限时报的也是同一个错误，分不出来，所以只等有限的时间
（总共约 1.5 秒），之后照样抛出原来的错误。其他系统上读写不挡替换，失败就是真失败，不重试。
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from loguru import logger

_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)
# 一次请求会把同一份文件读几十遍。等满一次仍读不了，之后这几秒里的读取只试一次、不再重等。
_READ_GAVE_UP_SECONDS = 5.0
_read_gave_up: dict[str, float] = {}
T = TypeVar("T")


def _is_windows() -> bool:
    return os.name == "nt"


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def retry_while_busy(action: Callable[[], T], name: str) -> T:
    """执行 ``action``；Windows 上被占用时有限次重试，最后一次的错误原样抛出。"""
    for delay in _RETRY_DELAYS if _is_windows() else ():
        try:
            return action()
        except PermissionError as exc:
            logger.debug(f"[文件占用] {name} 正被占用，稍后重试：{type(exc).__name__}")
            _sleep(delay)
    return action()


def read_file(path: Path, *, patient: bool = False) -> bytes:
    """读文件，被占用时重试；读不了时照样抛错，绝不当成空文件。

    刚等满过一次还读不了的文件，几秒内只试一次。每次都真的去读，所以一放开就能读到。
    ``patient``：保存前的读取，总是等满，免得因为别处刚读失败就拒绝保存。
    """
    key = str(path)
    gave_up = _read_gave_up.get(key)
    try:
        if not patient and gave_up is not None and time.monotonic() - gave_up < _READ_GAVE_UP_SECONDS:
            content = path.read_bytes()
        else:
            content = retry_while_busy(path.read_bytes, path.name)
    except PermissionError:
        if patient or gave_up is None or time.monotonic() - gave_up >= _READ_GAVE_UP_SECONDS:
            _read_gave_up[key] = time.monotonic()
        raise
    _read_gave_up.pop(key, None)
    return content


def replace_file(source: Path, target: Path) -> None:
    """``os.replace``，被占用时重试。失败时 ``source`` 和 ``target`` 都保持原样。"""
    retry_while_busy(lambda: os.replace(source, target), target.name)


def keep_broken(path: Path, content: bytes) -> None:
    """内容损坏、接着会被重写的文件，先在旁边原样留一份；留不成就抛错，调用方不能接着重写。

    只复制不挪走：别的线程可能正好存进了好的那一份。名字按内容取，同一份坏内容只留一次。
    """
    if not content.strip(b"\0 \r\n\t"):
        return  # 空文件、断电后全是零的文件，没有可留的
    copy = path.with_name(f"{path.name}.broken-{hashlib.sha256(content).hexdigest()[:12]}")
    if copy.exists():
        return
    staged = path.with_name(f".{copy.name}.{uuid.uuid4().hex}.tmp")  # 几个线程可能同时来留
    try:
        staged.write_bytes(content)
        replace_file(staged, copy)
    except OSError:
        if not copy.exists():  # 别的线程刚留好，内容一样，就算成了
            raise
    finally:
        staged.unlink(missing_ok=True)
    logger.warning(f"[文件损坏] {path.name} 读不出来，已原样留了一份：{copy.name}")


def unlink_file(path: Path) -> None:
    """删除文件（不存在也算成功），被占用时重试。"""
    retry_while_busy(lambda: path.unlink(missing_ok=True), path.name)
