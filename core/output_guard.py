"""替换或删除已交付的成品，只走这里：不是本软件写出的内容，先在旁边原样留一份再动手。

「是不是自己写的」在写之前就记下：认的是临时文件改名前的大小、修改时间和内容摘要，不在写完以后回头看磁盘。
只看大小和时间不够：时间刻度粗的系统和磁盘上，两次写入可能完全一样。两样都对上时才去算摘要。
所以无论用户什么时候改过（整批还没结束、重画途中、软件中途退出之后），内容都对不上，会先留一份。
留过的备份按文件路径分别记：两份成品内容和时间都相同时，各自旁边都要有一份。
没有记录的一律当成用户改过。Word、Excel、CAD、扩展格式翻译时先记在内存里（``wrote``），任务结束时存进记录（``register``）。任务有了复核目录后，记录存在那里（``review_edit.store.delivered_path``），重开软件后仍认得。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections import OrderedDict
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any, NamedTuple

from loguru import logger

from core.busy_files import read_file, replace_file
from core.output_metadata import read_translation_metadata, write_translation_metadata
from core.staged_output import staged_output

_COPY_ATTEMPTS = 3
_NAME_BYTES = 255  # the usual limit for one file name
_REDRAWN = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}  # pages are drawn again, not updated


def content_digest(path: Path) -> str:
    """Empty when it cannot be read: such content is never recognised."""
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        logger.debug(f"[PDF] 算不出内容摘要，按用户改过处理：{path.name}：{exc!r}")
        return ""


def is_locked(path: Path) -> bool:
    """Windows 上 Word / Excel 打开的文件写不进去：试着以读写方式打开一下。"""
    if not path.exists():
        return False
    try:
        with path.open("r+b"):
            return False
    except PermissionError:
        return True
    except OSError as exc:
        logger.debug(f"打不开输出文件，当作被占用：{exc!r}")
        return True


class Content(NamedTuple):
    size: int
    mtime_ns: int
    digest: str

    @classmethod
    def at(cls, info: os.stat_result, digest: str) -> Content:
        return cls(info.st_size, info.st_mtime_ns, digest)

    @classmethod
    def of(cls, path: Path) -> Content:
        before = path.stat()
        digest = content_digest(path)
        after = cls.at(path.stat(), digest)
        return after if after == cls.at(before, digest) else after._replace(digest="")


def _place(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


# What this program last wrote under each name, until the task ends and ``register`` stores it. Losing an entry is safe:
# the file then counts as changed by the user.
_recent: OrderedDict[str, Content] = OrderedDict()
_recent_lock = RLock()
_RECENT_LIMIT = 20_000


def wrote(target: Path, staged: Path | None = None, *, over_own: bool = False) -> None:
    """Call just before the finished temporary file ``staged`` is moved to ``target``, or right after a writer that only
    writes in place. ``over_own``: ``staged`` was made from ``target``; if that is no longer what was written here, the new
    file may hold the user's edits, so it is not recorded. Never raises."""
    try:
        place = _place(target)
        with _recent_lock:
            known = _recent.get(place)
        content = None
        if not over_own or (known is not None and known.digest == content_digest(target)):
            content = Content.of(staged or target)
    except OSError as exc:
        logger.debug(f"成品的内容没记上，以后按用户改过处理：{target.name}：{exc!r}")
        return
    with _recent_lock:
        _recent.pop(place, None)
        if content is not None and content.digest:
            _recent[place] = content
        while len(_recent) > _RECENT_LIMIT:
            _recent.popitem(last=False)


def register(record: Path, outputs: Iterable[str | Path]) -> None:
    """At the end of a task: store what was written for these files, so that a later update knows them after a restart."""
    with _recent_lock:
        contents = [content for output in outputs if (content := _recent.pop(_place(Path(output)), None))]
    if contents:
        DeliveredOutputs(record).vouch(*contents)


class DeliveredOutputs:
    """What may be replaced without a copy. Entries only ever get added, so undoing a change needs no undo here."""

    def __init__(self, record: Path | None = None, *, on_kept: Callable[[Path], None] | None = None) -> None:
        self._lock = RLock()
        self._written: set[Content] = set()
        # By file and content: the copy that holds it, and the digest of that copy.
        self._kept: dict[tuple[str, Content], tuple[str, str]] = {}
        self._path = record
        self._unread = False  # the record is there but could not be read: saving now would drop what it holds
        self._on_kept = on_kept

    def bind(self, record: Path) -> None:
        """Store the record with the task, so that it survives a restart."""
        with self._lock:
            self._path = record
            self._load()
            self._save()

    def _load(self) -> None:
        # Read every time: a text rewrite or an undo may have added to it through another instance.
        self._unread = False
        if self._path is None:
            return
        try:
            saved = json.loads(read_file(self._path))
            for size, mtime, digest in saved["written"]:
                self._written.add(Content(size, mtime, digest))
            for place, size, mtime, digest, copy, copy_digest in saved["kept"]:
                self._kept[place, Content(size, mtime, digest)] = copy, copy_digest
        except FileNotFoundError:
            return
        except OSError as exc:
            self._unread = True
            logger.warning(f"[PDF] 成品的写入记录暂时读不了，这次先不改它：{exc!r}")
        except (TypeError, ValueError, KeyError) as exc:
            logger.warning(f"[PDF] 成品的写入记录读不出来，按用户改过处理：{exc!r}")

    def _save(self) -> None:
        if self._path is None or self._unread:
            return  # kept in memory; the next save after a successful read writes both
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with staged_output(self._path.parent, ".delivered") as staged:
                staged.write_text(json.dumps({
                    "written": sorted(self._written),
                    "kept": [[place, *content, *copy] for (place, content), copy in sorted(self._kept.items())],
                }, ensure_ascii=False), encoding="utf-8")
                replace_file(staged, self._path)
        except OSError as exc:
            logger.warning(f"[PDF] 成品的写入记录没存下，以后替换前会多留一份：{exc!r}")

    def vouch(self, *written: Content) -> None:
        """This content was written here. Pass that of the finished temporary file, never of a delivered one."""
        with self._lock:
            self._load()
            self._written.update(content for content in written if content.digest)
            self._save()

    def digest(self, path: Path) -> str:
        """Of the file as it is now, if this content was written here. Empty for anything else."""
        with self._lock:
            self._load()
            try:
                content = Content.of(path)
            except OSError as exc:
                logger.debug(f"[PDF] 读不出成品，按用户改过处理：{path.name}：{exc!r}")
                return ""
            return content.digest if content in self._written else ""

    def recognise(self, path: Path) -> None:
        """Same bytes as something written here, only the time differs: the file was copied or moved, or its attributes
        were set after writing (on Windows that counts as a write). Nothing in it can be lost."""
        with self._lock:
            self._load()
            try:
                content = Content.of(path)
            except OSError as exc:
                logger.debug(f"读不出成品，按用户改过处理：{path.name}：{exc!r}")
                return
            if content.digest and content.digest in {known.digest for known in self._written}:
                self._written.add(content)
                self._save()

    def carry_over(self, staged: Content, base: Content, target: Path) -> None:
        """``staged`` was made from ``base``, read from the delivered file ``target``, and still holds what the user added
        there. It is only as safe as the copy of ``base``; without one it stays unknown."""
        with self._lock:
            if not staged.digest or not base.digest:
                return
            self._load()
            if base in self._written:
                self._written.add(staged)
            elif copy := self._kept.get((_place(target), base)):
                self._kept[_place(target), staged] = copy
            self._save()

    def _is_safe(self, path: Path, info: os.stat_result) -> bool:
        stamp = info.st_size, info.st_mtime_ns
        safe = {content for content in self._written if content[:2] == stamp}
        for (place, content), (copy, digest) in self._kept.items():
            # The user may have deleted or changed the copy since.
            if place == _place(path) and content[:2] == stamp and Path(copy).is_file() and content_digest(Path(copy)) == digest:
                safe.add(content)
        # The file itself comes last: whatever is saved while the copies are read must still be noticed.
        return bool(safe) and Content.of(path) in safe

    def keep(self, path: Path, *, marker: dict[str, Any] | None = None) -> Path | None:
        """Copy ``path`` next to itself unless it is safe. Raises OSError when that fails: it must then stay.
        ``marker`` is the file attribute for the copy when ``path`` lost its own (Office writes a new file on saving)."""
        with self._lock:
            self._load()
            moved = False
            for _ in range(_COPY_ATTEMPTS):
                if not path.is_file():
                    if moved:  # it was here a moment ago: the other program's new version may still arrive
                        continue
                    return None
                try:
                    info = path.stat()
                    if self._is_safe(path, info):
                        return None
                except FileNotFoundError as exc:  # another program is just putting a new version in place
                    logger.debug(f"[PDF] 核对时成品被移走，重新核对：{path.name}：{exc!r}")
                    moved = True
                    continue
                copy = _free_name(path)
                try:
                    shutil.copy2(path, copy)
                    held = Content.at(info, content_digest(copy))
                    complete = bool(held.digest) and Content.of(path) == held
                except FileNotFoundError as exc:
                    logger.debug(f"[PDF] 留备份时成品被移走，重新核对：{path.name}：{exc!r}")
                    copy.unlink(missing_ok=True)
                    moved = True
                    continue
                except OSError:
                    copy.unlink(missing_ok=True)
                    raise
                if not complete:  # still being saved by the other program
                    copy.unlink(missing_ok=True)
                    continue
                self._kept[_place(path), held] = str(copy), held.digest
                self._save()
                # copy2 只在 Linux 上带文件标记；没有它，下次扫描会把这份备份当成原文。
                if attributes := read_translation_metadata(path) or marker:
                    write_translation_metadata(copy, attributes)
                logger.info(f"输出文件可能在交付后改动过，已原样留了一份：{copy.name}")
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
    *, base: Content | None = None,
) -> None:
    """Publish a finished temporary file over ``target``; ``base`` says it was made from that content of a delivered file.
    The file attributes go on first: on Windows they count as a write, and nothing may touch the file once the user can open it."""
    if metadata is not None and not write_translation_metadata(staged, metadata):
        logger.debug(f"[PDF] 输出不支持写入 XL_Translator 文件属性：{target}")
    content = Content.of(staged)
    if base is None:
        outputs.vouch(content)
    else:
        outputs.carry_over(content, base, target)
    outputs.keep(target)
    os.replace(staged, target)


def _free_name(path: Path) -> Path:
    # Older versions wrote 「_重画前_」 for every format. Nothing looks for copies by name, so those stay known.
    word = "重画前" if path.suffix.lower() in _REDRAWN else "更新前"
    stem, mark, number = path.stem, f"_{word}_{datetime.now():%Y%m%d_%H%M%S}", 1
    while len(f"{stem}{mark}_99{path.suffix}".encode()) > _NAME_BYTES:
        stem = stem[:-1]
    copy = path.with_name(f"{stem}{mark}{path.suffix}")
    while os.path.lexists(copy):
        number += 1
        copy = path.with_name(f"{stem}{mark}_{number}{path.suffix}")
    return copy
