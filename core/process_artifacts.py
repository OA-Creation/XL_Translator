"""Owned, stable task work directories outside user deliverable folders.

The per-run metadata is the index: classification changes never move the work
directory, so checkpoint and diagnostic links remain valid. Unknown directories
and interrupted/resumable runs are deliberately excluded from automatic pruning.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from weakref import WeakKeyDictionary

from core import call_ledger
from config import (
    APP_DATA_DIR,
    PROCESS_RETENTION_FAILED_RUNS_DEFAULT,
    PROCESS_RETENTION_MB_DEFAULT,
    PROCESS_RETENTION_SUCCEEDED_RUNS_DEFAULT,
)

# 两类的默认上限；用户在「设置 → 数据与维护」里改过就以 settings.process_retention 为准
# （见 _retention_rules）。normal = 正常完成，errors = 需复核或出错。
NORMAL_RETENTION = PROCESS_RETENTION_SUCCEEDED_RUNS_DEFAULT
ERROR_RETENTION = PROCESS_RETENTION_FAILED_RUNS_DEFAULT
RETENTION_BYTES = PROCESS_RETENTION_MB_DEFAULT * 1024 * 1024
METADATA_FILENAME = ".process-run.json"
#: 完整重置要删、还没删完的（core/process_cleanup.py）：不能再续译。
DELETE_MARKER = ".delete-requested"
_OWNER = "xl-translator-process-artifacts"
_SCHEMA_VERSION = 1
_THREAD_LOCK = threading.RLock()
_FINISHED_STATUSES = {"succeeded", "failed", "needs_review", "cancelled", "paused", "interrupted"}
_INTERRUPTED_STATUSES = {"cancelled", "paused", "interrupted"}
_LEDGER = "translation_checkpoint.jsonl"
_PDF_MANIFEST = "pdf_translation_manifest.json"
_logger = logging.getLogger(__name__)
# 续译可能写到新目录。按任务账本记住本次选中的来源，任务退出后自动释放。
_RESUME_SOURCES: WeakKeyDictionary[call_ledger.CallLedger, Path] = WeakKeyDictionary()


def _process_root(*, create: bool) -> Path:
    # Resolve the application data base first (macOS temporary directories may
    # have a system symlink ancestor), but never follow links inside our store.
    base = Path(APP_DATA_DIR).expanduser().resolve()
    root = base / "logs" / "process"
    for directory in (base / "logs", root):
        if directory.is_symlink():
            raise OSError(f"Process artifact directory cannot be a symlink: {directory}")
        if create:
            directory.mkdir(parents=True, exist_ok=True)
    return root


@contextmanager
def _store_lock(root: Path) -> Iterator[None]:
    """Serialize writers in threads and processes; OS releases locks on crash."""
    with _THREAD_LOCK:
        lock_path = root / ".store.lock"
        if lock_path.is_symlink():
            raise OSError("Process artifact lock cannot be a symlink")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _output_key(output_dir: Path) -> str:
    return os.path.normcase(str(Path(output_dir).expanduser().resolve()))


def _read_metadata(directory: Path) -> dict | None:
    marker = directory / METADATA_FILENAME
    try:
        if directory.is_symlink() or not directory.is_dir() or marker.is_symlink():
            return None
        if (directory / DELETE_MARKER).exists():
            return None
        data = json.loads(marker.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or data.get("owner") != _OWNER
            or data.get("schema_version") != _SCHEMA_VERSION
            or data.get("directory") != directory.name
            or not isinstance(data.get("output_dir"), str)
            or not isinstance(data.get("kind"), str)
            or not isinstance(data.get("created_ns"), int)
            or data.get("category") not in {"active", "normal", "errors"}
        ):
            return None
        # 旧版把每一份复核账本都标成可续译。读取旧记录时也按实际工作状态判断。
        if data.get("status") == "needs_review" and data.get("resumable") and not data.get("review_checked"):
            data["resumable"] = _has_resume_data(directory, review=True)
        return data
    except (OSError, ValueError, TypeError):
        return None


def _write_metadata(directory: Path, data: dict) -> None:
    temporary = directory / f".process-run-{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / METADATA_FILENAME)
    finally:
        # Use the OS primitive here rather than Path.unlink().  Translation
        # tests and integrations may intentionally inject cleanup failures on
        # user-facing paths; metadata publication must remain atomic and its
        # best-effort temporary cleanup must not turn that into a task failure.
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _indexed_runs(root: Path) -> list[tuple[Path, dict]]:
    result = []
    for directory in root.iterdir():
        metadata = _read_metadata(directory)
        if metadata is not None:
            result.append((directory, metadata))
    return sorted(result, key=lambda item: (item[1]["created_ns"], item[0].name), reverse=True)


def _review_incomplete(manifest: Path) -> bool:
    """复核可能只因质量提示，也可能有文件失败或页面没做完。"""
    if manifest.is_symlink():
        return True
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return True
        if manifest.name == _PDF_MANIFEST:
            return any(data.get(key) for key in (
                "unstarted_page_count", "placeholder_page_count",
                "unfinished_pdf_file_count", "unfinished_image_file_count",
            ))
        return any(
            not isinstance(item, dict) or item.get("status") not in {"succeeded", "needs_review"}
            for item in data.get("files", [])
        )
    except (OSError, ValueError, TypeError) as exc:
        _logger.debug("保留无法核实的复核记录 %s: %s", manifest, exc)
        return True


def _has_resume_data(directory: Path, *, review: bool = False) -> bool:
    """Conservatively preserve checkpoints, including formats added later."""
    for parent, directories, files in os.walk(directory, followlinks=False):
        directories[:] = [name for name in directories if not (Path(parent) / name).is_symlink()]
        for name in files:
            lower = name.lower()
            if review:
                # 账本也记录正常回答，记忆库命中不写入，不能用行数推断还差几句。
                if lower == _LEDGER:
                    continue
                if lower == _PDF_MANIFEST:
                    if _review_incomplete(Path(parent) / name):
                        return True
                    continue
                if lower == ".cad-checkpoint.json":
                    manifest = Path(parent) / "manifest.json"
                    if manifest.exists() and _review_incomplete(manifest):
                        return True
                    continue
            if "checkpoint" in lower or lower in {_PDF_MANIFEST, ".resumable"}:
                return True
    return False


def _safe_to_prune(directory: Path, metadata: dict, root: Path) -> bool:
    if directory.parent != root or directory.is_symlink() or _read_metadata(directory) != metadata:
        return False
    if metadata.get("status") not in _FINISHED_STATUSES or metadata.get("category") == "active":
        return False
    if metadata["category"] == "errors" and not metadata.get("superseded_by"):
        if is_resumable(metadata) or metadata.get("status") in _INTERRUPTED_STATUSES:
            return False
        if metadata.get("status") == "failed" and _has_resume_data(directory):
            return False
    # Do not recurse into or unlink user-inserted links, even within owned runs.
    for parent, directories, files in os.walk(directory, followlinks=False):
        if metadata.get("status") == "needs_review" and not metadata.get("superseded_by") and ".resumable" in files:
            return False
        if any((Path(parent) / name).is_symlink() for name in directories + files):
            return False
    return True


def _retention_limit(value: int | None, default: int) -> int | None:
    if value is None:
        return None
    try:
        return max(1, min(1000, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _retention_bytes(value: int | None, default: int) -> int | None:
    if value is None:
        return None
    try:
        return max(1, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _configured_retention() -> dict[str, tuple[int | None, int | None]]:
    """用户在设置里定的上限；读不到设置时返回空表，调用方退回模块默认值。"""
    try:
        # 延迟导入：settings 依赖链很长，这个模块被各个 runner 在导入期引用。
        from settings import load_settings

        settings = load_settings()
        if settings._settings_unread:
            # 不知道用户定的上限，这次就不清理：按默认上限删掉的找不回来。
            return {"normal": (None, None), "errors": (None, None)}
        retention = settings.process_retention
    except Exception:  # noqa: BLE001 - fall back to defaults, never block a task
        return {}
    return {
        category: (rule.max_runs, None if rule.max_mb is None else rule.max_mb * 1024 * 1024)
        for category, rule in (("normal", retention.succeeded), ("errors", retention.failed))
    }


def _retention_rules() -> dict[str, tuple[int | None, int | None]]:
    """每类的 (最多几次, 最多多少字节)；None 表示这一项不设上限。"""
    configured = _configured_retention()
    rules = {}
    for category, default_runs in (("normal", NORMAL_RETENTION), ("errors", ERROR_RETENTION)):
        runs, size = configured.get(category, (default_runs, RETENTION_BYTES))
        rules[category] = (
            _retention_limit(runs, 5 if category == "normal" else 30),
            _retention_bytes(size, PROCESS_RETENTION_MB_DEFAULT * 1024 * 1024),
        )
    return rules


def _directory_size(directory: Path) -> int:
    total = 0
    for parent, directories, files in os.walk(directory, followlinks=False):
        directories[:] = [name for name in directories if not (Path(parent) / name).is_symlink()]
        for name in files:
            try:
                total += (Path(parent) / name).lstat().st_size
            except OSError:
                continue
    return total


def _task_identity(directory: Path) -> tuple | None:
    """同一源目录可以先后翻不同文件。只读账本首行，避免扫描整本。"""
    ledger = directory / _LEDGER
    manifest = directory / _PDF_MANIFEST
    try:
        if ledger.is_symlink() or manifest.is_symlink():
            return None
        if ledger.is_file() and ledger.stat().st_size:
            with ledger.open(encoding="utf-8") as stream:
                task = json.loads(stream.readline())
            if isinstance(task, dict) and task.get("k") == "task":
                return task["surface"], task["target"], sorted(task["files"])
            return None
        if manifest.is_file():
            data = json.loads(manifest.read_text(encoding="utf-8"))
            return "pdf", data["target_lang"], sorted(item["source_path"] for item in data["files"])
        return ()
    except (OSError, KeyError, TypeError, ValueError) as exc:
        _logger.debug("无法核对旧任务，保留断点 %s: %s", directory, exc)
        return None


def _release_superseded(index: list[tuple[Path, dict]], takeover: tuple[Path, Path] | None) -> None:
    """持锁按创建时间倒序处理。成功记录自身被清理后也不能让旧断点重新生效。"""
    successes: dict[tuple[str, str], tuple[Path, dict]] = {}
    selected = None
    for directory, metadata in index:
        key = metadata["output_dir"], metadata["kind"]
        if metadata.get("status") == "succeeded" and metadata["category"] == "normal":
            successes[key] = directory, metadata
            if takeover and directory == takeover[1]:
                selected = directory, metadata
            continue
        if metadata["category"] != "errors" or not is_resumable(metadata):
            continue
        match = selected if takeover and directory == takeover[0] else successes.get(key)
        if match is None:
            continue
        successor, success = match
        if success["kind"] != metadata["kind"]:
            continue
        finished = metadata.get("finished_ns")
        if not isinstance(finished, int) or finished > success["created_ns"]:
            continue  # 两次任务并行，后者没有接续前者。
        identity = _task_identity(directory)
        if identity is None or identity != _task_identity(successor):
            continue
        try:
            if _read_metadata(directory) == metadata:
                updated = dict(metadata, resumable=False, superseded_by=successor.name)
                _write_metadata(directory, updated)
                metadata.update(updated)
        except OSError as exc:
            _logger.debug("保留未能解除保护的断点 %s: %s", directory, exc)


def _prunable_runs(root: Path, category: str, index_runs: list[tuple[Path, dict]]) -> list[tuple[Path, dict, int]]:
    """可自动清理的已结束任务，最近结束的在前，附带各自的体积。

    暂停、停止、可续译和含断点的出错任务不在其中：它们既不清理，也不占这里的上限，
    否则几份留着续译的大 PDF 就能把其余记录全部挤掉。
    """
    completed = [
        (directory, metadata, _directory_size(directory))
        for directory, metadata in index_runs
        if metadata["category"] == category and _safe_to_prune(directory, metadata, root)
    ]
    completed.sort(key=lambda item: (item[1].get("finished_ns", 0), item[0].name), reverse=True)
    return completed


def _prune(root: Path, takeover: tuple[Path, Path] | None = None) -> int:
    """按条数和体积两道上限清理；最近一次始终保留。返回删掉的目录数。"""
    removed = 0
    index_runs = _indexed_runs(root)
    _release_superseded(index_runs, takeover)
    for category, (max_runs, max_bytes) in _retention_rules().items():
        kept_bytes = 0
        over = False
        for index, (directory, metadata, size) in enumerate(_prunable_runs(root, category, index_runs)):
            # 一旦某一次超出上限，比它更早的全部清掉：「从最早的开始清理」，
            # 不会跳过一份大的、反而留下更早的几份小的。
            within = (max_runs is None or index < max_runs) and (
                max_bytes is None or kept_bytes + size <= max_bytes
            )
            if not over and (index == 0 or within):
                kept_bytes += size
                continue
            over = True
            # Recheck ownership/status immediately before deletion. Failed
            # cleanup leaves data in place and never fails a translation.
            try:
                if _safe_to_prune(directory, metadata, root):
                    shutil.rmtree(directory)
                    removed += 1
            except OSError:
                continue
    return removed


def prune_now() -> int:
    """保留上限改小后立即按新上限清理一次（设置保存时调用）。"""
    try:
        root = _process_root(create=False)
        if not root.is_dir():
            return 0
        with _store_lock(root):
            return _prune(root)
    except OSError:
        return 0


def retention_overview() -> dict[str, dict[str, int | None]]:
    """维护页「自动保留上限」用：每类当前可清理的次数、体积和生效中的上限（None = 不限）。"""
    rules = _retention_rules()
    usage = {category: {"count": 0, "size_bytes": 0} for category in rules}
    try:
        root = _process_root(create=False)
        if root.is_dir():
            index_runs = _indexed_runs(root)
            for category in rules:
                runs = _prunable_runs(root, category, index_runs)
                usage[category] = {"count": len(runs), "size_bytes": sum(size for *_, size in runs)}
    except OSError:
        pass
    return {
        category: {**usage[category], "max_runs": rules[category][0], "max_bytes": rules[category][1]}
        for category in rules
    }


@dataclass(frozen=True)
class ProcessArtifacts:
    work_dir: Path
    _root: Path

    @classmethod
    def create(cls, kind: str, output_dir: Path, run_id: str | None = None) -> ProcessArtifacts:
        """Create a new active run without creating/changing the output folder."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", kind):
            raise ValueError("Process artifact kind must be a short path-safe identifier")
        root = _process_root(create=True)
        with _store_lock(root):
            created_ns = time.time_ns()
            directory = root / f"{created_ns}-{kind}-{uuid.uuid4().hex}"
            directory.mkdir(mode=0o700)
            _write_metadata(directory, {
                "owner": _OWNER,
                "schema_version": _SCHEMA_VERSION,
                "directory": directory.name,
                "run_id": str(run_id) if run_id is not None else uuid.uuid4().hex,
                "kind": kind,
                "output_dir": _output_key(output_dir),
                "created_ns": created_ns,
                "status": "active",
                "category": "active",
                "resumable": False,
                "pid": os.getpid(),
            })
        # 这个任务的账本（core.call_ledger）写进这个目录的 ledger.jsonl。
        call_ledger.attach_current(directory)
        return cls(directory, root)

    def finish(self, status: str) -> None:
        """Classify a completed run in place, then prune safe old completed runs.

        Paused/cancelled/interrupted runs and failed runs holding checkpoints
        remain available indefinitely until a successful task supersedes them.
        """
        if status not in _FINISHED_STATUSES:
            raise ValueError(f"Unsupported process artifact status: {status}")
        if _process_root(create=False) != self._root:
            raise OSError("Application data directory changed while a task was running")
        with _store_lock(self._root):
            metadata = _read_metadata(self.work_dir)
            if metadata is None:
                raise OSError("Process artifact ownership metadata is missing or invalid")
            if metadata["category"] != "active":
                if metadata["status"] == status:
                    return
                raise ValueError("Process artifact run has already finished")
            metadata.update(
                status=status,
                category="normal" if status == "succeeded" else "errors",
                finished_ns=time.time_ns(),
                resumable=status in _INTERRUPTED_STATUSES or (
                    status != "succeeded" and _has_resume_data(self.work_dir, review=status == "needs_review")
                ),
            )
            if status == "needs_review":
                metadata["review_checked"] = True
            _write_metadata(self.work_dir, metadata)
            ledger = call_ledger.current_ledger()
            source = _RESUME_SOURCES.pop(ledger, None) if ledger is not None else None
            _prune(self._root, (source, self.work_dir) if source and status == "succeeded" else None)


def find_process_dirs(output_dir: Path, kind: str | None = None) -> list[Path]:
    """Find owned runs for this exact output folder, newest first (read only)."""
    try:
        root = _process_root(create=False)
        if not root.is_dir():
            return []
        key = _output_key(output_dir)
        # Atomic metadata replaces make reads consistent without writing a lock
        # file during a read-only scan. Concurrent deletion is an ordinary miss.
        return [
            directory for directory, metadata in _indexed_runs(root)
            if metadata["output_dir"] == key and (kind is None or metadata["kind"] == kind)
        ]
    except OSError:
        return []


def runs(kind: str) -> list[tuple[Path, dict]]:
    """``kind`` 这种任务的全部过程目录和记录，最新的在前（read only）。"""
    try:
        root = _process_root(create=False)
        if not root.is_dir():
            return []
        return [(directory, metadata) for directory, metadata in _indexed_runs(root) if metadata["kind"] == kind]
    except OSError:
        return []


def is_resumable(metadata: dict) -> bool:
    """没正常做完：停止、暂停、出错还留着记录，或软件中途退出（状态还是 active）。"""
    return bool(metadata.get("resumable")) or metadata.get("status") == "active"


def latest_resumable(
    output_dir: Path, kind: str, *, having: str = "", files: Iterable[Any] = (), target_lang: str = ""
) -> Path | None:
    """这个输出文件夹里最近一次没正常做完、这次能接着用的 ``kind`` 任务的过程目录（read only）。

    被停止、暂停、出错还留着记录的（``resumable``），或软件中途退出、状态还是 active 的，都算没做完。
    ``files``：这次要翻的文件。几份文件的译文常放在同一个文件夹，要按文件找：没碰到它们的任务跳过；
    碰到某个文件的最近一次做完了，这个文件更早的记录就不用。哪次都没有这些路径的（改过名、挪过位置），
    再按内容相同找。译成别的语言（``target_lang``）的不算。读不出是哪些文件的旧任务，最后才用。
    分几次停下的几个文件一起接着翻时，只接最近那次。
    不给 ``files`` 时只看这个文件夹最近一次，它做完了就返回 None。
    ``having``：要用的记录文件名。没成功、又还没建出这个文件的那次（刚开始就断了）跳过，看更早一次。
    """
    sources = {file_key(path): path for path in map(_file_path, files)}
    try:
        root = _process_root(create=False)
        if not root.is_dir():
            return None
        key = _output_key(output_dir)
        # 输出到源目录时，本次任务可能已建好过程目录。按调用账本排除自己，保留崩溃后仍为 active 的旧任务。
        ledger = call_ledger.current_ledger()
        current_dir = ledger.path.parent if ledger is not None and ledger.path is not None else None
        candidates = [
            (directory, metadata) for directory, metadata in _indexed_runs(root)
            if directory != current_dir and metadata["output_dir"] == key and metadata["kind"] == kind
            and (not having or metadata.get("status") == "succeeded" or (directory / having).is_file())
        ]
        if sources:
            directory = _latest_for_files(candidates, sources, target_lang)
        else:
            directory = next((path for path, metadata in candidates[:1] if is_resumable(metadata)), None)
        if directory is not None and ledger is not None:
            with _THREAD_LOCK:
                _RESUME_SOURCES[ledger] = directory
        return directory
    except OSError:
        return None


def _latest_for_files(
    candidates: list[tuple[Path, dict]], sources: dict[str, str], target_lang: str
) -> Path | None:
    remaining = set(sources)
    known: list[tuple[Path, dict]] = []
    unknown: Path | None = None
    for directory, metadata in candidates:
        identity = _task_identity(directory)
        if not identity:
            if unknown is None and is_resumable(metadata):
                unknown = directory
            continue
        if target_lang and identity[1] != target_lang:
            continue
        known.append((directory, metadata))
        touched = remaining & {file_key(name) for name in identity[2]}
        if touched and is_resumable(metadata):
            return directory
        remaining -= touched
        if not remaining:
            return None
    found = _latest_same_content(known, {key: sources[key] for key in remaining})
    return found or (unknown if len(remaining) == len(sources) else None)


def _file_path(item: Any) -> str:
    return str(Path(getattr(item, "path", item)))


def file_key(path: Any) -> str:
    """比对是不是同一个文件用的写法。"""
    try:
        return _output_key(Path(str(path)))
    except (OSError, RuntimeError, ValueError) as exc:
        _logger.debug("认不出路径 %r: %r", path, exc)
        return str(path)


def content_stamps(files: Iterable[str]) -> list[list[Any]]:
    """每个文件的 [大小, sha256]，记进任务那一行；读不了的不记。"""
    stamps: list[list[Any]] = []
    for path in files:
        try:
            stamps.append([Path(path).stat().st_size, _content_digest(path)])
        except OSError as exc:
            _logger.debug("算不出内容摘要 %s: %r", path, exc)
    return stamps


def _content_digest(path: str) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _latest_same_content(known: list[tuple[Path, dict]], left: dict[str, str]) -> Path | None:
    """路径都没见过的文件，找内容一样的最近一次；大小一样才算摘要。"""
    digests: dict[str, str] = {}
    for directory, metadata in known:
        stamps = _read_stamps(directory)
        sizes = {size for size, _ in stamps}
        for key, path in list(left.items()):
            try:
                size = Path(path).stat().st_size
                if size not in sizes:
                    continue
                if key not in digests:
                    digests[key] = _content_digest(path)
            except OSError as exc:
                _logger.debug("算不出内容摘要 %s: %r", path, exc)
                continue
            if (size, digests[key]) in stamps:
                if is_resumable(metadata):
                    return directory
                del left[key]
    return None


def _read_stamps(directory: Path) -> set[tuple[Any, Any]]:
    try:
        with (directory / _LEDGER).open(encoding="utf-8") as stream:
            return {(size, digest) for size, digest in json.loads(stream.readline()).get("stamps") or ()}
    except (OSError, TypeError, ValueError, AttributeError) as exc:
        _logger.debug("读不出旧任务的内容摘要 %s: %r", directory, exc)
        return set()
