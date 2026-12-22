"""Explicit, path-private file lifecycle messages shared by all runners."""

from __future__ import annotations

import hashlib
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.source_layout import SourceLayout

FILE_TERMINAL_STATES = frozenset({"generated", "failed", "unstarted", "stopped", "interrupted"})


def _has_case_twin(path: Path) -> bool:
    """路径上是否有哪一级，旁边还放着只差大小写的另一个名字。"""
    for part in (path, *path.parents):
        swapped = part.with_name(part.name.swapcase()) if part.name else part
        if swapped.name == part.name:
            continue
        try:
            # 不分大小写的文件夹：换个写法打开的还是它自己，不用列目录。
            if swapped.exists() and swapped.samefile(part):
                continue
            folded = part.name.lower()
            if any(n != part.name and n.lower() == folded for n in os.listdir(part.parent)):
                return True
        except OSError:
            continue
    return False


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_progress_id(path: str | Path) -> str:
    """Match scanner and runner identities without sending source paths.

    会看磁盘上此刻有没有只差大小写的另一份，所以只在读取清单和任务开始时算；
    任务里用 ``FileProgressReporter.file_id``，不重算。
    """
    resolved = Path(path).expanduser().resolve()
    normalized = os.path.normcase(str(resolved))
    # 区分大小写的文件夹里 Plan.png 和 plan.png 是两个文件，不能同一个编号。
    # 其他文件照旧用不分大小写的写法，旧任务记录里的编号仍然对得上。
    if normalized != str(resolved) and _has_case_twin(resolved):
        normalized = str(resolved)
    return _digest(normalized)


def _file_ids(paths: list[Path]) -> dict[str, str]:
    """每份文件的编号，按路径字符串查：Windows 上 Path 相等不分大小写，不能当键。"""
    ids: dict[str, str] = {}
    owners: dict[str, str] = {}
    for path in paths:
        resolved = str(path.expanduser().resolve())
        file_id = file_progress_id(path)
        if owners.setdefault(file_id, resolved) != resolved:
            # 列不出文件夹时认不出孪生文件；同一批里撞了编号就改用原样写法。
            file_id = _digest(resolved)
            owners[file_id] = resolved
        ids[str(path)] = file_id
    return ids


def file_progress_entry(
    item: Any, source_root: Path | None = None, layout: SourceLayout | None = None, file_id: str = ""
) -> dict[str, Any]:
    path = Path(item.path)
    # 文件清单里显示的位置和译文实际放的位置一致：根外同名的带上来源文件夹名（#288）。
    relative = (layout or SourceLayout([path], source_root)).relative(path)
    return {
        "file_id": file_id or file_progress_id(path),
        "name": path.name,
        "relative_path": str(relative),
        "state": "waiting",
        "phase": "prepare",
        "completed": 0,
        "total": 0,
        "result": {},
        "revision": 0,
    }


@dataclass
class FileProgressMsg:
    file_id: str
    name: str
    relative_path: str
    state: str
    phase: str
    completed: int = 0
    total: int = 0
    result: dict[str, Any] = field(default_factory=dict)


class FileProgressReporter:
    """Serialize lifecycle updates, including overlapping PDF page work."""

    def __init__(self, queue: Any, files: list[Any], source_root: Path | None = None) -> None:
        self._queue = queue
        layout = SourceLayout([item.path for item in files], source_root)
        # 编号在这里定下，任务里都查这张表：运行中增删只差大小写的文件，编号也不变。
        self._ids = _file_ids([Path(item.path) for item in files])
        self._entries = {
            self.file_id(item.path): file_progress_entry(item, source_root, layout, self.file_id(item.path))
            for item in files
        }
        self._lock = threading.RLock()

    def file_id(self, path: str | Path) -> str:
        return self._ids.get(str(Path(path))) or file_progress_id(path)

    def emit(
        self, source_path: str | Path, state: str, phase: str,
        *, completed: int = 0, total: int = 0, result: dict[str, Any] | None = None, force: bool = False,
    ) -> None:
        with self._lock:
            file_id = self.file_id(source_path)
            entry = self._entries.get(file_id)
            if entry is None:
                return
            # A later aggregate phase must not revive a failed/generated file.
            if not force and entry["state"] in FILE_TERMINAL_STATES and state not in FILE_TERMINAL_STATES:
                return
            entry.update(state=state, phase=phase, completed=max(0, completed), total=max(0, total))
            if result is not None:
                entry["result"] = {**result, "file_id": file_id}
            self._queue.put(FileProgressMsg(**{key: value for key, value in entry.items() if key != "revision"}))

    def emit_many(self, state: str, phase: str, paths: list[str | Path] | None = None, *, force: bool = False) -> None:
        with self._lock:
            ids = {self.file_id(path) for path in paths} if paths is not None else set(self._entries)
            for file_id, entry in self._entries.items():
                if file_id not in ids or (not force and entry["state"] in FILE_TERMINAL_STATES):
                    continue
                entry.update(state=state, phase=phase, completed=0, total=0)
                self._queue.put(FileProgressMsg(**{key: value for key, value in entry.items() if key != "revision"}))
