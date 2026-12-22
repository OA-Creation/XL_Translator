"""What a number redraw leaves on disk, so a failure or a killed process costs neither the page nor a second bill.

Next to scan-numbers.json, per task:

- ``scan-paid-<page>-<choices>.img``: the image the model returned, saved before anything is checked. The name
  binds it to the page image and the confirmed readings, so another choice never picks up the wrong picture.
- ``scan-redraw.json``: an undo journal in the style of a database rollback journal. It lists the backup of every
  file about to change and the number record of the page before the change. Renaming it to ``scan-redraw.done.json``
  is the commit point. Found as ``scan-redraw.json`` by the next start, everything goes back; found as
  ``scan-redraw.done.json``, only the backups are left to delete. Writing edited text back to a PDF uses it too
  (``pdf_rewrite._commit_staged_outputs``), with no page record.
"""
from __future__ import annotations

import filecmp
import json
import os
import time
from collections.abc import Iterator, Set
from hashlib import sha256
from pathlib import Path

from loguru import logger
import psutil

from core.output_guard import DeliveredOutputs
from core.review_edit.store import root_dir, task_dir, write_json

_JOURNAL = "scan-redraw.json"
_DONE = "scan-redraw.done.json"
_ATTEMPTS = 8


def _digest(value: object) -> str:
    return sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()[:24]


def _paid_path(task_id: str, page: dict) -> Path:
    choices = [[i["id"], i["box"], i["current"], i.get("choice")] for i in page["items"]]
    return task_dir(task_id) / f"scan-paid-{_digest([page['file'], page['page']])}-{_digest([page.get('image'), choices])}.img"


def has_image(task_id: str, page: dict) -> bool:
    try:
        return _paid_path(task_id, page).stat().st_size > 0
    except OSError:
        return False


def load_image(task_id: str, page: dict) -> bytes:
    return _paid_path(task_id, page).read_bytes()


def keep_image(task_id: str, page: dict, image: bytes) -> None:
    """Only the newest image of a page is kept. Losing it costs money, never the redraw in progress."""
    path = _paid_path(task_id, page)
    staged = path.with_suffix(".tmp")
    try:
        staged.write_bytes(image)
        os.replace(staged, path)
    except OSError as exc:
        logger.warning(f"[PDF] 重画的页图没能保存，失败后重试会再次计费：{exc!r}")
        return
    _discard(path, but=path)


def discard_image(task_id: str, page: dict) -> None:
    _discard(_paid_path(task_id, page))


def _discard(path: Path, *, but: Path | None = None) -> None:
    prefix = path.name.rsplit("-", 1)[0]
    for old in path.parent.glob(prefix + "-*"):
        if old == but:
            continue
        try:
            old.unlink()
        except OSError as exc:
            logger.debug(f"[PDF] 旧的重画页图暂时删不掉：{exc!r}")


def _read(path: Path) -> dict | None:
    try:
        state = json.loads(path.read_bytes())
        if not {"owner", "file", "page", "entry", "files"} <= state.keys():
            raise ValueError("缺少字段")
        return state
    except FileNotFoundError:
        return None
    except (ValueError, AttributeError) as exc:
        # Nothing can be undone from it. Set it aside, or it would block this task for good.
        logger.warning(f"[PDF] 数字重画的恢复记录损坏，已改名保留：{exc!r}")
        _replace(path, path.with_suffix(".bad"))
        return None


class Journal:
    def __init__(self, directory: Path) -> None:
        self.path = directory / _JOURNAL
        self.done = directory / _DONE

    @classmethod
    def all(cls) -> Iterator[Journal]:
        directories = {path.parent for path in root_dir().glob("*/scan-redraw*.json")}
        return (cls(directory) for directory in sorted(directories))

    def write(
        self, backups: dict[Path, Path | None], key: tuple[str, int], entry: dict | None, delivered: Set[Path],
    ) -> None:
        me = psutil.Process()
        write_json(self.path, {
            "owner": [me.pid, me.create_time()], "file": key[0], "page": key[1], "entry": entry,
            "files": [[str(path), str(backup) if backup else None, path in delivered] for path, backup in backups.items()],
        })

    def commit(self) -> None:
        _replace(self.path, self.done)

    def read(self) -> dict | None:
        return _read(self.path)

    def clean(self) -> None:
        """Finish a change that was committed: only its backups are left over."""
        state = _read(self.done)
        if state is None:
            return
        try:
            for _, backup, *_rest in state["files"]:
                if backup:
                    Path(backup).unlink(missing_ok=True)
            self.done.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(f"[PDF] 数字重画的旧备份暂时删不掉，下次再删：{exc!r}")


def owner_alive(journal: dict) -> bool:
    """A second engine may start while the first one is still redrawing. The start time rules out a reused pid."""
    pid, started = journal["owner"]
    try:
        return psutil.Process(pid).create_time() == started
    except psutil.Error:
        return False


def _replace(source: Path, target: Path, *, outputs: DeliveredOutputs | None = None) -> None:
    """Windows refuses while someone reads the file. As in store.write_json, wait a moment and try again.

    ``outputs``: the target is a delivered file. The user may save it during any wait, so every try checks it anew."""
    for attempt in range(_ATTEMPTS):
        try:
            if outputs:
                outputs.keep(target)
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == _ATTEMPTS - 1:
                raise
            logger.debug(f"[PDF] {target.name} 正被占用，稍后重试")
            time.sleep(0.05 * (attempt + 1))


def undo_files(files: list[list], outputs: DeliveredOutputs) -> None:
    """Put every file back. Raises when one cannot be restored, and can then simply run again.

    A delivered file may have been edited since the process died, so it is checked like before any other change."""
    failed: OSError | None = None
    for name, backup, *mark in reversed(files):
        path = Path(name)
        delivered = any(mark)
        try:
            if backup is None:
                if delivered:
                    outputs.keep(path)
                path.unlink(missing_ok=True)
            elif not Path(backup).exists():
                if not path.parent.exists():
                    # An unplugged drive or a disconnected share may come back.
                    raise FileNotFoundError(f"找不到 {path.name} 所在的文件夹")
                if not path.exists():
                    logger.warning(f"[PDF] {path.name} 和它的备份都不在了，无法恢复")
            elif path.exists() and filecmp.cmp(backup, path, shallow=False):
                # Never touched, typically because another program has it open.
                Path(backup).unlink()
            else:
                _replace(Path(backup), path, outputs=outputs if delivered else None)
        except OSError as exc:
            failed = exc
    if failed:
        raise failed
