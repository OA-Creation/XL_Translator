"""替换或删除已交付的成品，只走这里：不是本软件写出的内容，先在旁边原样留一份再动手。

「是不是自己写的」在写之前就记下：认的是临时文件改名前的大小和修改时间，不在写完以后回头看磁盘。
所以无论用户什么时候改过（整批还没结束、重画途中、软件中途退出之后），内容都对不上，会先留一份。
没有记录的一律当成用户改过。任务有了复核目录后，记录存在那里（``review_edit.store.delivered_path``），重开软件后仍认得。
"""
from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any

from loguru import logger

from core.output_metadata import write_translation_metadata
from core.staged_output import staged_output

_COPY_ATTEMPTS = 3
_NAME_BYTES = 255  # the usual limit for one file name

Stamp = tuple[int, int]


def _stamp(info: os.stat_result) -> Stamp:
    return info.st_size, info.st_mtime_ns


class DeliveredOutputs:
    """What may be replaced without a copy. Entries only ever get added, so undoing a change needs no undo here."""

    def __init__(self, record: Path | None = None, *, on_kept: Callable[[Path], None] | None = None) -> None:
        self._lock = RLock()
        self._written: set[Stamp] = set()
        self._kept: dict[Stamp, tuple[str, int]] = {}  # the copy that holds it, and the size of that copy
        self._path = record
        self._on_kept = on_kept

    def bind(self, record: Path) -> None:
        """Store the record with the task, so that it survives a restart."""
        with self._lock:
            self._path = record
            self._load()
            self._save()

    def _load(self) -> None:
        # Read every time: a text rewrite or an undo may have added to it through another instance.
        if self._path is None or not self._path.exists():
            return
        try:
            saved = json.loads(self._path.read_bytes())
            for size, mtime in saved["written"]:
                self._written.add((size, mtime))
            for size, mtime, copy, copy_size in saved["kept"]:
                self._kept[size, mtime] = copy, copy_size
        except (OSError, TypeError, ValueError, KeyError) as exc:
            logger.warning(f"[PDF] 成品的写入记录读不出来，按用户改过处理：{exc!r}")

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with staged_output(self._path.parent, ".delivered") as staged:
                staged.write_text(json.dumps({
                    "written": sorted(self._written),
                    "kept": [[*stamp, *copy] for stamp, copy in sorted(self._kept.items())],
                }, ensure_ascii=False), encoding="utf-8")
                os.replace(staged, self._path)
        except OSError as exc:
            logger.warning(f"[PDF] 成品的写入记录没存下，以后替换前会多留一份：{exc!r}")

    def vouch(self, *written: os.stat_result) -> None:
        """This content was written here. Pass the state of the finished temporary file, never of a delivered one."""
        with self._lock:
            self._load()
            self._written.update(map(_stamp, written))
            self._save()

    def carry_over(self, staged: os.stat_result, base: os.stat_result) -> None:
        """``staged`` was made from the delivered file ``base`` and still holds what the user added there. It is only as
        safe as the copy of ``base``; without one it stays unknown."""
        with self._lock:
            self._load()
            if _stamp(base) in self._written:
                self._written.add(_stamp(staged))
            elif copy := self._kept.get(_stamp(base)):
                self._kept[_stamp(staged)] = copy
            self._save()

    def _is_safe(self, stamp: Stamp) -> bool:
        if stamp in self._written:
            return True
        # The user may have deleted the copy since.
        copy, size = self._kept.get(stamp, ("", 0))
        return Path(copy).is_file() and Path(copy).stat().st_size == size

    def keep(self, path: Path) -> Path | None:
        """Copy ``path`` next to itself unless it is safe. Raises OSError when that fails: it must then stay."""
        with self._lock:
            self._load()
            for _ in range(_COPY_ATTEMPTS):
                if not path.is_file():
                    return None
                stamp = _stamp(path.stat())
                if self._is_safe(stamp):
                    return None
                copy = _free_name(path)
                try:
                    shutil.copy2(path, copy)
                    complete = _stamp(path.stat()) == stamp
                except OSError:
                    copy.unlink(missing_ok=True)
                    raise
                if not complete:  # still being saved by the other program
                    copy.unlink(missing_ok=True)
                    continue
                self._kept[stamp] = str(copy), stamp[0]
                self._save()
                logger.info(f"[PDF] 输出文件可能在交付后改动过，已原样留了一份：{copy.name}")
                if self._on_kept:
                    self._on_kept(copy)
                return copy
        raise OSError(f"{path.name} 正在被其他程序写入")

    def remove(self, path: Path) -> None:
        self.keep(path)
        path.unlink(missing_ok=True)

    def put_back(self, backup: Path, target: Path) -> None:
        """Undo a change. The backup may hold somebody's edits, so nothing is vouched for."""
        self.keep(target)
        os.replace(backup, target)


def replace_output(
    outputs: DeliveredOutputs, staged: Path, target: Path, metadata: dict[str, Any] | None = None,
    *, base: os.stat_result | None = None,
) -> None:
    """Publish a finished temporary file over ``target``; ``base`` says it was made from that delivered file. The file attributes go on first: on Windows they count as a
    write, and nothing may touch the file once the user can open it."""
    if metadata is not None and not write_translation_metadata(staged, metadata):
        logger.debug(f"[PDF] 输出不支持写入 XL_Translator 文件属性：{target}")
    if base is None:
        outputs.vouch(staged.stat())
    else:
        outputs.carry_over(staged.stat(), base)
    outputs.keep(target)
    os.replace(staged, target)


def _free_name(path: Path) -> Path:
    stem, mark, number = path.stem, f"_重画前_{datetime.now():%Y%m%d_%H%M%S}", 1
    while len(f"{stem}{mark}_99{path.suffix}".encode()) > _NAME_BYTES:
        stem = stem[:-1]
    copy = path.with_name(f"{stem}{mark}{path.suffix}")
    while os.path.lexists(copy):
        number += 1
        copy = path.with_name(f"{stem}{mark}_{number}{path.suffix}")
    return copy
