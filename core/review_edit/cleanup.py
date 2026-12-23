"""删除任务记录时，清掉软件自己为它存的复核数据（``<应用数据>/review-edits/<任务 id>/``）。

只删认得出名字的文件；不认识的、符号链接、目录以外的一概不动，拿不准就留下。删之前先在目录里放一个标记，
历史记录删掉以后才动文件：中途退出或文件正被占用时，下次启动凭标记接着删。没有标记的目录（以前删历史留下的）不碰。
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from core.review_edit import number_choices, store

MARKER = ".delete-requested"
#: 维护页「清空复核数据」放的标记：任务记录还在，数据也照样要删，所以和上面那个分开。
CLEAR_MARKER = ".clear-requested"
#: 跨任务的修改记录（core/review_edit/history.py），只有完整重置才删。
SHARED_HISTORY = "history.jsonl"
#: 已结束任务的复核数据：保存（先确认任务还在，再写）和删除都拿着它，晚到的保存不会把目录又建回来。
DATA_LOCK = threading.RLock()

_JOURNALS = ("scan-redraw.json", "scan-redraw.done.json")
_PREVIOUS = re.compile(r"previous/[0-9a-f]{16}(\.[^/]*)?")
_NAMES = (
    r"ledger\.json|replay\.pickle|edits\.json|asks\.json|delivered-outputs\.json|pdf_replay\.json"
    r"|scan-numbers\.json|scan-redraw(\.done)?\.json|scan-runner\.pickle"
)
_OWNED = re.compile(
    rf"{_NAMES}|\.({_NAMES})\.tmp|\.[0-9a-f]{{32}}\.(delivered|before-rewrite)"
    r"|\.(scan-runner\.pickle|pdf_replay\.json)\.[0-9a-f]{32}\.before-numbers"
    r"|edits\.json\.broken-[0-9a-f]{12}|\.edits\.json\.broken-[0-9a-f]{12}\.[0-9a-f]{32}\.tmp"
    r"|scan-redraw(\.done)?\.bad|scan-numbers-[0-9a-f]{32}\.bak|scan-paid-[0-9a-f]{24}-[0-9a-f]{24}\.(img|tmp)"
    r"|pdf_pages/[^/]+/(page_\d+/(manifest\.json|\.manifest\.json\.tmp)|babeldoc_batches/[^/]+\.json(\.tmp)?)"
)
_ATTEMPTS = 5


def _is_real_directory(path: Path) -> bool:
    """不是符号链接，也不是 Windows 的目录联接。"""
    try:
        info = path.lstat()
    except OSError:
        return False
    return _is_directory(info)


def _is_directory(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and getattr(info, "st_reparse_tag", 0) != getattr(
        stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)


def _directory(task_id: str) -> Path | None:
    try:
        path = store.task_dir(task_id)
    except ValueError:
        return None
    return path if _is_real_directory(path.parent) and _is_real_directory(path) else None


def settle(task_id: str) -> None:
    """上次数字重画没收尾的，先把输出文件恢复好。恢复不了就抛 OSError：恢复要用的记录不能删。"""
    directory = _directory(task_id)
    if directory is None or not any((directory / name).exists() for name in _JOURNALS):
        return
    try:
        number_choices.settle_changes(task_id)
    except (ValueError, KeyError, TypeError) as exc:
        raise OSError(f"数字重画的恢复记录用不了：{exc!r}") from exc
    if any((directory / name).exists() for name in _JOURNALS):
        raise OSError("数字重画的旧备份还删不掉")


def mark(task_id: str, others: Iterable[str] = ()) -> bool:
    """记下「要删」。``others`` 是还留着的任务：只差大小写的 id 在 Windows、macOS 上是同一个目录，这时不删。"""
    directory = _directory(task_id)
    if directory is None or task_id.casefold() in {other.casefold() for other in others}:
        return False
    _put_marker(directory)
    return True


def _put_marker(directory: Path, name: str = MARKER) -> None:
    """写不进去也照样往下删；只是中途退出的话，下次启动不会接着删。"""
    marker = directory / name
    try:
        if not marker.is_symlink():  # 别人放的链接：不去碰它指向的文件
            marker.touch()
    except OSError as exc:
        logger.warning(f"[复核译文] {directory.name} 的删除标记写不进去：{exc!r}")


def _has_marker(directory: Path, name: str = MARKER) -> bool:
    marker = directory / name
    return marker.is_file() and not marker.is_symlink()


def remove_all(marker: str = MARKER) -> bool:
    """每个任务的复核数据，不管历史里有没有它，和跨任务的修改记录。返回 False 表示下次启动还要接着删；
    目录读不出来就抛 OSError：不知道有哪些任务，不能说成已清完。"""
    root = store.root_dir()
    if not _is_real_directory(root):
        return True
    _put_marker(root)
    task_ids = _list_task_ids()
    for task_id in task_ids:  # 标记先放齐，中途退出才能接着删
        _put_marker(store.task_dir(task_id), marker)
    done = all([remove(task_id) for task_id in task_ids])
    done = _remove_shared(root) and done
    _remove_empty(root)
    return done


def resume_clear() -> None:
    """上次「清空复核数据」没删完的，启动时接着删，不管任务记录还在不在。"""
    for task_id in _task_ids():
        if is_clearing(task_id):
            remove(task_id)


def is_clearing(task_id: str) -> bool:
    """用户已经清空、只是文件还没删掉：不能再打开来改，改了也会跟着删掉。"""
    directory = _directory(task_id)
    return directory is not None and _has_marker(directory, CLEAR_MARKER)


@dataclass(frozen=True)
class Usage:
    tasks: int  # 有东西可清的任务
    size_bytes: int
    kept_versions: int  # 证明不了是软件写的上一版：清空后还会留着几份


def usage() -> Usage:
    """维护页显示用。上一版只对大小和修改时间，不算摘要；真正删的时候才核对内容。"""
    root = store.root_dir()
    if not _is_real_directory(root):
        return Usage(0, 0, 0)
    tasks = size = kept = 0
    try:
        task_ids = _list_task_ids()
    except OSError as exc:
        logger.warning(f"[复核译文] 复核目录读不了，占用算不出来：{exc!r}")
        return Usage(1, 0, 0)  # 不显示成「没有数据」，否则清空按钮点不了
    for task_id in task_ids:
        directory = store.task_dir(task_id)
        try:
            files = dict(_infos(directory))
            written = {(size_, mtime) for size_, mtime, _digest in _written(directory)}
        except OSError as exc:
            logger.debug(f"[复核译文] 任务 {task_id} 的大小读不全：{exc!r}")
            tasks += 1
            continue
        previous = {name: info for name, info in files.items() if _PREVIOUS.fullmatch(name)}
        ours = [info for info in previous.values() if (info.st_size, info.st_mtime_ns) in written]
        owned = [info for name, info in files.items() if _OWNED.fullmatch(name)]
        kept += len(previous) - len(ours)
        tasks += bool(ours or owned)
        size += sum(info.st_size for info in (*ours, *owned))
    try:
        size += (root / SHARED_HISTORY).lstat().st_size
    except OSError as exc:
        logger.debug(f"[复核译文] 没有修改记录，或读不到大小：{exc!r}")
    return Usage(tasks, size, kept)


def finish_shared() -> bool:
    """``review-edits/`` 自己有标记，说明完整重置要删的修改记录还没删掉，里面全是旧的。返回 False 表示仍删不掉。"""
    with DATA_LOCK:
        root = store.root_dir()
        return not (_is_real_directory(root) and _has_marker(root)) or _remove_shared(root)


def _remove_shared(root: Path) -> bool:
    done = all([_unlink(root / name) for name in (SHARED_HISTORY, f".{SHARED_HISTORY}.tmp")])
    if not done:
        logger.warning("[复核译文] 跨任务的修改记录暂时删不掉，下次再删")
    return done and (not _has_marker(root) or _unlink(root / MARKER))


def unmark(task_id: str) -> None:
    directory = _directory(task_id)
    if directory is not None:
        _unlink(directory / MARKER)


def marked() -> list[str]:
    return [task_id for task_id in _task_ids() if _has_marker(store.task_dir(task_id))]


def _list_task_ids() -> list[str]:
    return [path.name for path in store.root_dir().iterdir() if _directory(path.name)]


def _task_ids() -> list[str]:
    if not _is_real_directory(store.root_dir()):
        return []
    try:
        return _list_task_ids()
    except OSError as exc:
        logger.warning(f"[复核译文] 复核目录读不了，没删完的下次启动再看：{exc!r}")
        return []


def remove(task_id: str) -> bool:
    """删掉这个任务的复核数据。返回 False 表示有文件暂时删不掉，标记还在，下次启动再删。"""
    directory = _directory(task_id)
    if directory is None:
        return True
    try:
        settle(task_id)  # 标记之后又重画过的也要先恢复好
        with number_choices._lock:  # 数字确认的保存拿的是这把锁
            done = _remove_files(directory)
    except OSError as exc:
        logger.warning(f"[复核译文] 任务 {task_id} 的复核数据现在删不了：{exc!r}")
        done = False
    if not done:
        logger.warning(f"[复核译文] 任务 {task_id} 的复核数据没有删完，下次启动再删")
    elif directory.exists():
        logger.info(f"[复核译文] 任务 {task_id} 的复核目录里还有不能确认归属的文件，已留下")
    return done


def _remove_files(directory: Path) -> bool:
    files = {path.relative_to(directory).as_posix(): path for path in _files(directory)}
    previous = [path for name, path in files.items() if _PREVIOUS.fullmatch(name)]
    try:
        written = _written_digests(directory) if previous else set()
        ours = [path for path in previous if store.sha256_of(path) in written]
    except OSError as exc:
        # 只是暂时读不了，不等于用户改过：登记和标记都留着，下次再认。
        logger.debug(f"[复核译文] 暂时认不出上一版是不是软件写的：{exc!r}")
        ours, readable = [], False
    else:
        readable = True
    if readable and len(ours) < len(previous):
        kept = "、".join(str(path) for path in previous if path not in ours)
        logger.warning(f"[复核译文] 更新译文前留的上一版可能有用户自己改过的内容，没有删：{kept}")
    # 上一版先删：认它要靠登记文件，它没删完登记就得留着。
    proven = done = all([_unlink(path) for path in ours]) and readable
    for name, path in files.items():
        if _OWNED.fullmatch(name) and (proven or name != "delivered-outputs.json"):
            done = _unlink(path, attempts=_ATTEMPTS if done else 1) and done  # 已有删不掉的，别的不再逐个等
    if done:
        done = all([_unlink(directory / name) for name in (MARKER, CLEAR_MARKER)])
    _remove_empty(directory)
    return done


def _files(directory: Path) -> Iterator[Path]:
    for path in directory.iterdir():
        if _is_real_directory(path):
            yield from _files(path)
        elif not path.is_symlink() and path.is_file():
            yield path


def _infos(directory: Path, prefix: str = "") -> Iterator[tuple[str, os.stat_result]]:
    """和 ``_files`` 找的是同一批文件，连大小一起读：维护页每次打开都要算，逐个再查一遍太慢。"""
    with os.scandir(directory) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if _is_directory(info):
                yield from _infos(directory / entry.name, f"{prefix}{entry.name}/")
            elif stat.S_ISREG(info.st_mode):
                yield prefix + entry.name, info


def _written_digests(directory: Path) -> set[str]:
    return {digest for _size, _mtime, digest in _written(directory)}


def _written(directory: Path) -> list[tuple[int, int, str]]:
    """软件自己写出过的成品（core/output_guard.py 的登记）。没有或坏了就一份都证明不了；读不了抛 OSError。"""
    try:
        saved = json.loads((directory / "delivered-outputs.json").read_bytes())
        return [(size, mtime, str(digest)) for size, mtime, digest in saved["written"] if digest]
    except (FileNotFoundError, ValueError, KeyError, TypeError) as exc:
        logger.debug(f"[复核译文] 没有可用的成品登记：{exc!r}")
        return []


def _unlink(path: Path, *, attempts: int = _ATTEMPTS) -> bool:
    for attempt in range(attempts):
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return True
        except PermissionError as exc:
            logger.debug(f"[复核译文] {path.name} 暂时删不掉（第 {attempt + 1} 次）：{exc!r}")
            if os.name == "nt" and attempt == 0:
                _clear_read_only(path)  # 复制来的上一版可能带着只读属性
            time.sleep(0.05 * (attempt + 1))
        except OSError as exc:
            logger.debug(f"[复核译文] {path.name} 删不掉：{exc!r}")
            return False
    return False


def _clear_read_only(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError as exc:
        logger.debug(f"[复核译文] 清不掉只读属性：{exc!r}")


def _remove_empty(directory: Path) -> None:
    try:
        for path in directory.iterdir():
            if _is_real_directory(path):
                _remove_empty(path)
        if not any(directory.iterdir()):
            directory.rmdir()
    except OSError as exc:
        logger.debug(f"[复核译文] 空目录没删掉：{directory.name}：{exc!r}")
