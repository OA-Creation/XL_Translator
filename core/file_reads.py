"""从一份文件里读出来的东西，在一次任务里留给下一步接着用。

Excel 写文档说明时先排一遍先后，正式翻译前待译文字可能变了，还要再排一遍；文件没变，格子、表格区、
文本框不用再读。第二遍拿走就放掉；太大的文件不留，第二遍照旧重新读，省得一直占着内存。
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from pathlib import Path
from typing import Any

from loguru import logger

#: 整个任务一共最多留这么多格（10 万格连同切好的表格区约 60 MB）。
MAX_KEPT_CELLS = 200_000


class FileReads:
    """一份文件读过的各步结果。出错的那一步不留，再用时重新读、重新报。"""

    def __init__(self, path: str | Path) -> None:
        self.path = path
        self.key = _file_key(path)
        self.cells = 0  # 占地方的大小
        self._done: dict[Hashable, Any] = {}

    def get(self, step: Hashable, read: Callable[[], Any]) -> Any:
        if step not in self._done:
            self._done[step] = read()
        return self._done[step]


class KeptReads:
    """一次任务里留着的文件：第一遍 ``keep`` 留下，第二遍 ``take`` 拿走。"""

    def __init__(self, max_cells: int = MAX_KEPT_CELLS) -> None:
        self._max = self._left = max_cells
        self._kept: dict[tuple, FileReads] = {}

    def take(self, path: str | Path) -> FileReads:
        """上一遍留下的；没留、或文件后来改过时是一份还没读的。"""
        fresh = FileReads(path)
        return self._kept.pop(fresh.key, fresh) if fresh.key else fresh

    def keep(self, reads: FileReads) -> None:
        if reads.key is None or reads.key != _file_key(reads.path) or reads.cells > self._left:
            return
        self._left -= reads.cells
        self._kept[reads.key] = reads

    def clear(self) -> None:
        self._kept.clear()
        self._left = self._max


def _file_key(path: str | Path) -> tuple | None:
    try:
        stat = Path(path).stat()
    except OSError as exc:
        logger.debug(f"看不了文件信息，读过的内容不留：{exc!r}")
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size)
