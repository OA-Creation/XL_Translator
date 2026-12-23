"""Older task records, moved here once the recent list in ``task_history.json`` is full.

``core.task_history`` rewrites its whole JSON file on every save, so that file has to stay small.  Records pushed
out of it land in this SQLite file instead of being dropped: adding one costs the same with ten records or ten
thousand.  Only ``TaskHistoryStore`` uses this class, and it holds the per-path lock around every call.

The JSON file keeps its old format and an older version of the app simply ignores this file.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from loguru import logger

import settings as app_settings

_T = TypeVar("_T")
_SIDECARS = ("", "-journal", "-wal", "-shm")
_MAX_ROWID = 2**63 - 1
#: 文件坏了时，Python 有时在解码文字这一步才报错；内存不够报的是 MemoryError。
_DB_ERRORS = (sqlite3.Error, UnicodeDecodeError, MemoryError)
#: 暂时用不了：占用、没权限、磁盘满、读写出错、打不开。什么都不动。
_TRANSIENT_CODES = frozenset({
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_PROTOCOL, sqlite3.SQLITE_PERM, sqlite3.SQLITE_AUTH,
    sqlite3.SQLITE_READONLY, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN,
})
#: 内存不够或代码写错，不是文件坏了：只报错，不能换掉用户的记录。
_NOT_DAMAGE_CODES = frozenset({
    sqlite3.SQLITE_NOMEM, sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_MISUSE, sqlite3.SQLITE_TOOBIG,
    sqlite3.SQLITE_CONSTRAINT, sqlite3.SQLITE_SCHEMA,
})


def archive_path(history_path: Path) -> Path:
    return history_path.with_name(f"{history_path.stem}_archive.db")


def archive_files(history_path: Path) -> list[Path]:
    """The archive and the files SQLite may leave beside it."""
    base = archive_path(history_path)
    return [base.with_name(base.name + suffix) for suffix in _SIDECARS]


def _code(exc: BaseException | None) -> int | None:
    code = getattr(exc, "sqlite_errorcode", None)
    return None if code is None else code & 0xFF


def _is_corrupt(exc: Exception) -> bool:
    """Any other database error: a kind of damage left out here would make deleting and clearing fail for good."""
    if isinstance(exc, (sqlite3.ProgrammingError, sqlite3.InterfaceError)):
        return False
    code = _code(exc)
    if code is None:
        return isinstance(exc, UnicodeDecodeError) or "decode to UTF-8" in str(exc)
    return code not in _TRANSIENT_CODES | _NOT_DAMAGE_CODES


class ArchiveDamagedError(OSError):
    """The file itself is broken, as opposed to busy or out of reach for the moment."""


def readable_ids_in(path: Path) -> set[str]:
    """Every id a damaged archive still gives, stepping over what cannot be read.  ``OSError`` when it cannot be opened."""
    with path.open("rb"):
        pass  # 被占用或没权限在这里就报错；能打开的，后面读不出来的都算坏了
    # immutable：不套用旁边的 -journal，也不改动这份文件。
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error as exc:  # SQLite 不认网络路径转成的地址
        logger.warning(f"损坏的任务记录文件打不开，一个编号也认不出：{exc!r}")
        return set()
    connection.text_factory = lambda raw: raw.decode("utf-8", "replace")
    ids: set[Any] = set()
    try:
        try:  # 编号索引和记录页可能只坏了一边，两边都读
            # 只读连接写不了东西；打开它只是让 SQLite 肯读比文件头写的页数短的文件（没拷完、被截断）。
            connection.execute("PRAGMA writable_schema = ON")
            for row in connection.execute("SELECT task_id FROM records"):
                ids.add(row[0])
        except _DB_ERRORS as exc:
            logger.debug(f"较早的任务记录的编号索引读不全：{exc!r}")
        last = misses = 0
        while misses < 10_000 and last < _MAX_ROWID:
            try:
                row = connection.execute(
                    "SELECT rowid, task_id FROM records WHERE rowid > ? ORDER BY rowid LIMIT 1", (last,),
                ).fetchone()
            except _DB_ERRORS as exc:
                if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR):
                    break  # 整个文件都认不出来，换一行也一样
                last, misses = last + 1, misses + 1
                continue
            if row is None:
                break
            ids.add(row[1])
            if row[0] > last:
                last, misses = row[0], 0
            else:  # 坏文件会给出往回走的行号，跟着走就出不来了
                last, misses = last + 1, misses + 1
    finally:
        connection.close()
    return {task_id for task_id in ids if isinstance(task_id, str)}


class TaskHistoryArchive:
    """Raises ``OSError`` when the archive cannot be used right now; nothing is lost or replaced in that case."""

    def __init__(self, history_path: Path, *, recovery_scope: str) -> None:
        self._history_path = history_path
        self._path = archive_path(history_path)
        self._recovery_scope = recovery_scope

    def add(self, records: list[dict[str, Any]]) -> None:
        """Store the records; they are on disk when this returns."""
        rows = [
            (
                str(record.get("task_id") or ""),
                json.dumps({key: value for key, value in record.items() if key != "logs"}, ensure_ascii=False),
                json.dumps(record["logs"], ensure_ascii=False) if "logs" in record else None,
            )
            for record in records
        ]
        self._run(
            lambda connection: connection.executemany(
                "INSERT OR REPLACE INTO records (task_id, summary, logs) VALUES (?, ?, ?)", rows,
            ),
            create=True,
        )

    def get(self, task_id: str) -> dict[str, Any] | None:
        row = self._run(
            lambda connection: connection.execute(
                # 按字节取：一条记录里的坏字节只影响这一条，不算整个文件坏了。
                "SELECT CAST(summary AS BLOB), CAST(logs AS BLOB) FROM records WHERE task_id = ?", (task_id,),
            ).fetchone()
        )
        if row is None:
            return None
        try:
            record = json.loads(row[0])
            if row[1] is not None:
                record["logs"] = json.loads(row[1])
        except (ValueError, TypeError) as exc:
            logger.warning(f"任务 {task_id} 的旧记录已损坏，打不开：{exc!r}")
            return None
        return record

    def task_ids(self, *, recover: bool = True) -> set[str]:
        rows = self._run(
            lambda connection: connection.execute("SELECT task_id FROM records").fetchall(), recover=recover,
        )
        return {row[0] for row in rows or () if isinstance(row[0], str)}

    def readable_ids(self) -> tuple[set[str], bool]:
        """For clearing: the ids that can be read, and whether that is all of them.  Never makes a backup."""
        try:
            return self.task_ids(recover=False), True
        except OSError as exc:
            # 只有暂时用不了才拦住清空；别的原因再试多少次都一样，能认出多少算多少。
            if exc.__cause__ is None or _code(exc.__cause__) in _TRANSIENT_CODES:
                raise
            logger.warning(f"较早的任务记录文件读不全，清空前只认得出一部分：{exc}")
            return readable_ids_in(self._path), False

    def page(self, *, before: int | None, limit: int) -> tuple[list[dict[str, Any]], int | None]:
        """Records without their logs, last archived first, and where the next page starts (``None``: no more)."""
        rows = self._run(
            lambda connection: connection.execute(
                # 和 get() 一样按字节取：坏了的那条跳过，其余照列，下一页的位置照常往前走。
                "SELECT rowid, CAST(summary AS BLOB) FROM records WHERE rowid < ? ORDER BY rowid DESC LIMIT ?",
                (_MAX_ROWID if before is None else before, limit),
            ).fetchall()
        ) or []
        records = []
        for rowid, summary in rows:
            try:
                record = json.loads(summary)
                if not isinstance(record, dict) or not record.get("task_id"):
                    raise ValueError("not a record")
            except (ValueError, TypeError) as exc:
                logger.warning(f"第 {rowid} 条旧任务记录已损坏，列表里跳过：{exc!r}")
                continue
            records.append(record)
        return records, rows[-1][0] if len(rows) == limit else None

    def remove(self, task_id: str) -> bool:
        removed = self._run(
            lambda connection: connection.execute("DELETE FROM records WHERE task_id = ?", (task_id,)).rowcount
        )
        return bool(removed)

    def clear(self) -> None:
        for path in archive_files(self._history_path):
            path.unlink(missing_ok=True)

    def _run(self, work: Callable[[sqlite3.Connection], _T], *, create: bool = False, recover: bool = True) -> _T | None:
        """Run ``work`` in one transaction.  ``None`` when there is no archive yet.

        A damaged file is backed up and replaced, unless ``recover`` is off.
        """
        for attempt in range(2):
            if not create and not self._path.exists():
                return None
            try:
                with self._connection() as connection:
                    return work(connection)
            except _DB_ERRORS as exc:
                damaged = _is_corrupt(exc) and (_code(exc) != sqlite3.SQLITE_ERROR or self._fails_check())
                if attempt or not recover or not damaged:
                    raise (ArchiveDamagedError if damaged else OSError)(f"较早的任务记录暂时读写不了：{exc}") from exc
                logger.warning(f"较早的任务记录文件已损坏，备份后新建：{exc!r}")
                self._set_aside()
        return None

    def _fails_check(self) -> bool:
        """``SQLITE_ERROR`` may also be a mistake in our own SQL: only a file that fails this check is damaged."""
        try:
            connection = sqlite3.connect(str(self._path), timeout=5)
            try:
                # 表结构或格式号坏了，这一句也会报错；好文件上它一定能跑通。
                connection.execute("SELECT task_id, summary, logs FROM records LIMIT 0")
                return False
            finally:
                connection.close()
        except _DB_ERRORS as exc:
            return _is_corrupt(exc)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._path.exists():
            # 先用仅本人可读的权限建好空文件，再让 SQLite 往里写。
            os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT, 0o600))
        connection = sqlite3.connect(str(self._path), timeout=5)
        try:
            # 删掉的记录里有文件名和日志，真正从文件里抹掉。
            connection.execute("PRAGMA secure_delete = ON")
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS records (task_id TEXT PRIMARY KEY, summary TEXT NOT NULL, logs TEXT)"
                )
                yield connection
        finally:
            connection.close()

    def _set_aside(self) -> None:
        """Move a damaged archive into the backups folder and tell the user where it is."""
        directory = self._path.parent / "backups" / self._recovery_scope
        directory.mkdir(parents=True, exist_ok=True)
        backup = directory / f"{self._path.stem}_unusable_{uuid.uuid4().hex}.db"
        # 没做完的事务记录（-journal）要跟着走，不然会被套到新文件上。
        for source, suffix in reversed(list(zip(archive_files(self._history_path), _SIDECARS, strict=True))):
            if source.exists():
                source.replace(backup.with_name(backup.name + suffix))
        app_settings.record_recovery_event(
            self._recovery_scope, stored_version=None, current_version=1, backup_path=str(backup),
        )
