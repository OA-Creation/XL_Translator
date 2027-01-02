"""「复核译文」的数据放在哪里、怎么读写。

每个任务一个文件夹 ``<应用数据>/review-edits/<任务 id>/``：

- ``ledger.json``：给界面看的那份——每个文件、每段原文和模型译文、复核原因、出现几次、能不能写回；
- ``replay.pickle``：写回时重走写文件流程要用的东西（任务设置、核心定稿的状态、核心以外的模型回答）；
- ``edits.json``：用户改过的译文，改一条存一次，关掉软件也不丢；内容损坏时先留一份 ``edits.json.broken-…`` 再重建；
- ``asks.json``：「按要求重译」在等的、回来还没确定的结果；
- ``delivered-outputs.json``：写出过的成品的大小、修改时间和内容摘要，替换前用来认出用户改过的文件；
- ``previous/``：每次写回前的上一版输出文件（只留最近一版），写错了能退回；CAD 图纸只在有句子因此没了译文时才留。

文件不存在或内容损坏时不报错卡住：当作「这次任务没有译文记录」，界面提示重新翻译。
文件在、只是暂时读不了（Windows 上正被替换或被杀毒扫描）是另一回事：先短暂重试，还不行就抛 ``RecordBusyError``。
绝不能当成空的——调用方会在「空」的基础上再存一次，把用户改过的译文全盖掉。
"""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import re
import shutil
import time
from collections.abc import Callable, Mapping
from dataclasses import MISSING, fields, is_dataclass
from pathlib import Path
from typing import Any, TypeVar

from loguru import logger
from pydantic import BaseModel

from core.busy_files import keep_broken

SCHEMA_VERSION = 1
LEDGER_NAME = "ledger.json"
REPLAY_NAME = "replay.pickle"
EDITS_NAME = "edits.json"
#: 「按要求重译」：每条在等的、回来待确定的结果（关掉小窗不丢，下次打开还是「待确定」）。
ASKS_NAME = "asks.json"
PREVIOUS_DIR = "previous"
#: 改成「保留原文」时存的值（写回时这一段写原文）。
KEEP_SOURCE = "\u0000keep-source"
#: 「没问题」：这条复核是误报，译文不改，只是不再算需复核（输出里的复核底色也去掉）。
CONFIRMED = "\u0000confirmed"

_BUSY_ATTEMPTS = 8
_IMPORTS_KEPT = 5
_T = TypeVar("_T")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


#: 修改记录坏了，又没能先留一份：这时不能当成空的。
EDITS_BROKEN = "修改记录已损坏，也没能先留一份备份，所以没有改动它。请检查磁盘空间和文件夹权限后再试。"


class RecordBusyError(OSError):
    """记录文件在，但现在读不了。不等于没有记录。"""


def root_dir() -> Path:
    # 每次现取：测试会把 settings.APP_DATA_DIR 换到临时目录。
    import settings as settings_module

    return Path(settings_module.APP_DATA_DIR) / "review-edits"


def task_dir(task_id: str) -> Path:
    if not _TASK_ID_RE.match(str(task_id or "")):
        raise ValueError("bad task id")
    return root_dir() / str(task_id)


def delivered_path(task_id: str) -> Path:
    """这次任务写出过哪些成品（core/output_guard.py）：以后替换前用来认出用户改过的文件。"""
    return task_dir(task_id) / "delivered-outputs.json"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.tmp")
    staged.write_bytes(data)
    replace_file(staged, path)


def _retry_while_busy(action: Callable[[], _T], name: str) -> _T:
    # Windows 上换名和读会互相挡：正在读时换名被拒，正在换名时读被拒（WinError 5「拒绝访问」），等一下就好；
    # 和 pip 等的做法一样，短暂重试几次。其他系统上两者互不影响，第一次就成。
    for attempt in range(_BUSY_ATTEMPTS - 1):
        try:
            return action()
        except PermissionError:
            logger.debug(f"[复核译文] {name} 正被占用，稍后重试（第 {attempt + 1} 次）")
            time.sleep(0.05 * (attempt + 1))
    return action()


def replace_file(staged: Path, path: Path) -> None:
    _retry_while_busy(lambda: os.replace(staged, path), path.name)


def _read_bytes(path: Path) -> bytes:
    """文件不存在抛 ``FileNotFoundError``；在但读不了，重试后抛 ``RecordBusyError``。"""
    try:
        return _retry_while_busy(path.read_bytes, path.name)
    except FileNotFoundError:
        raise
    except OSError as exc:
        logger.warning(f"[复核译文] {path.name} 一直读不了：{exc!r}")
        raise RecordBusyError("复核记录正被其他程序占用，暂时读不了。已有的修改都还在，请稍后再试。") from exc


def write_json(path: Path, value: Any) -> None:
    _atomic_write_bytes(path, json.dumps(value, ensure_ascii=False, indent=1).encode("utf-8"))


def read_json(path: Path, *, raise_busy: bool = False, expected_sha256: str = "") -> dict[str, Any] | None:
    """不存在或内容损坏返回 ``None``。用户的数据、读完还要写回去的，一律 ``raise_busy=True``：读不了时抛
    ``RecordBusyError``；只供参考、没有也行的（PDF 页报告等）才当作没有。
    给了 ``expected_sha256`` 而内容对不上，也算损坏。"""
    try:
        raw = _read_bytes(path)
        if expected_sha256 and hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValueError("摘要不匹配")
        value = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        return None
    except RecordBusyError:
        if raise_busy:
            raise
        return None
    except ValueError as exc:
        logger.warning(f"[复核译文] 读不出 {path.name}：{exc!r}")
        return None
    return value if isinstance(value, dict) else None


# ── 译文记录 ──────────────────────────────────────────────


def save_ledger(task_id: str, ledger: Mapping[str, Any], replay: Mapping[str, Any] | None) -> Path:
    directory = task_dir(task_id)
    directory.mkdir(parents=True, exist_ok=True)
    if replay is not None:
        try:
            _atomic_write_bytes(directory / REPLAY_NAME, pickle.dumps(dict(replay), protocol=pickle.HIGHEST_PROTOCOL))
        except Exception as exc:  # noqa: BLE001 - 存不下就只能看、不能写回
            logger.warning(f"[复核译文] 写回用的记录存不下，这次任务只能查看：{exc!r}")
            ledger = {**ledger, "rewritable": False, "reason": "replay_unsaved"}
    write_json(directory / LEDGER_NAME, {"schema_version": SCHEMA_VERSION, **ledger})
    return directory


def load_ledger(task_id: str) -> dict[str, Any] | None:
    try:
        return read_json(task_dir(task_id) / LEDGER_NAME, raise_busy=True)
    except ValueError:
        return None


def update_ledger(task_id: str, ledger: Mapping[str, Any]) -> None:
    write_json(task_dir(task_id) / LEDGER_NAME, {"schema_version": SCHEMA_VERSION, **ledger})


def fill_new_fields(value: Any) -> None:
    """Records written before an update lack the fields it added. Without a default the state is unusable."""
    if is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            if item.name in value.__dict__:
                fill_new_fields(value.__dict__[item.name])
            elif item.default_factory is not MISSING:
                value.__dict__[item.name] = item.default_factory()
            elif item.default is not MISSING:
                value.__dict__[item.name] = item.default
            else:
                raise TypeError(f"{type(value).__name__}.{item.name}")
    elif isinstance(value, BaseModel):
        for name, info in type(value).model_fields.items():
            if name in value.__dict__:
                fill_new_fields(value.__dict__[name])
            elif info.is_required():
                raise TypeError(f"{type(value).__name__}.{name}")
            else:
                value.__dict__[name] = info.get_default(call_default_factory=True)
        for name, private in type(value).__private_attributes__.items():
            if not hasattr(value, name):
                setattr(value, name, private.get_default())
    elif isinstance(value, dict):
        for child in value.values():
            fill_new_fields(child)
    elif isinstance(value, (list, tuple, set)):
        for child in value:
            fill_new_fields(child)


def load_replay(task_id: str) -> dict[str, Any] | None:
    path = task_dir(task_id) / REPLAY_NAME
    try:
        # 这份文件是本软件自己在本机应用数据里写的（和 settings.json、tm.db 同一处）。
        value = pickle.loads(_read_bytes(path))
        if isinstance(value, dict) and isinstance(request := value.get("request"), dict):
            # 取出来的对象没有后来新加的字段，一用到就出错。只补缺的；整份重新校验会改掉已有的值
            # （任务译成中文时，设置里的源语言也可能是中文，校验会把目标语言换掉）。
            fill_new_fields([request.get("settings"), request.get("options")])
    except FileNotFoundError:
        return None
    except RecordBusyError:
        raise
    except Exception as exc:  # noqa: BLE001 - 旧版本留下、类已改名等：当作不能写回
        logger.warning(f"[复核译文] 读不出写回记录：{exc!r}")
        return None
    return value if isinstance(value, dict) else None


def save_replay(task_id: str, replay: Mapping[str, Any]) -> None:
    _atomic_write_bytes(task_dir(task_id) / REPLAY_NAME, pickle.dumps(dict(replay), protocol=pickle.HIGHEST_PROTOCOL))


# ── 修改 ──────────────────────────────────────────────────


def load_edits(task_id: str) -> dict[str, dict[str, str]]:
    """``{文件键: {原文键: 改后的译文}}``。内容损坏时先留一份再当成空的：接着存就会盖掉它。"""
    try:
        path = task_dir(task_id) / EDITS_NAME
        raw = _read_bytes(path)
    except (FileNotFoundError, ValueError):
        return {}
    try:
        files = json.loads(raw.decode("utf-8"))["files"]
        if not isinstance(files, dict):
            raise ValueError("files 不是对象")
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning(f"[复核译文] 读不出 {path.name}：{exc!r}")
        try:
            keep_broken(path, raw)
        except OSError as failed:
            raise RecordBusyError(EDITS_BROKEN) from failed
        return {}
    return {
        str(key): {str(source): str(target) for source, target in edits.items()}
        for key, edits in files.items()
        if isinstance(edits, dict)
    }


def load_edit_order(task_id: str) -> list[tuple[str, str]]:
    """待写回的修改按改的先后排（旧的在前）：``[(文件键, 原文键)]``。

    v11.4.2 及更早存的没有先后；它们再存一次也会把这一项去掉。
    """
    value = read_json(task_dir(task_id) / EDITS_NAME, raise_busy=True)
    order = (value or {}).get("order")
    if not isinstance(order, list):
        return []
    return [(str(item[0]), str(item[1])) for item in order if isinstance(item, list) and len(item) == 2]


def load_imported(task_id: str) -> dict[str, dict[str, str]]:
    """导入过的表格里用户改过的格子：``{那次导出的编号: {格子: 改成的值}}``（``workbook_changes.py``）。"""
    value = read_json(task_dir(task_id) / EDITS_NAME, raise_busy=True)
    imported = (value or {}).get("imported")
    if not isinstance(imported, dict):
        return {}
    return {str(key): {str(k): str(v) for k, v in cells.items()} for key, cells in imported.items() if isinstance(cells, dict)}


def save_imported(task_id: str, export_id: str, cells: Mapping[str, str]) -> None:
    """记在 ``edits.json`` 里，待写回的修改清空后仍留着；只留最近几次导出的。"""
    imported = load_imported(task_id)
    imported[export_id] = {**imported.pop(export_id, {}), **cells}
    path = task_dir(task_id) / EDITS_NAME
    value = read_json(path, raise_busy=True) or {"schema_version": SCHEMA_VERSION, "files": {}}
    write_json(path, {**value, "imported": dict(list(imported.items())[-_IMPORTS_KEPT:])})


def save_edits(
    task_id: str, edits: Mapping[str, Mapping[str, str]], *, latest: tuple[str, str] | None = None
) -> None:
    """``latest`` 是刚改的那一条 ``(文件键, 原文键)``：排到先后顺序的最后。"""
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "files": {key: dict(value) for key, value in edits.items() if value},
    }
    if latest is not None:
        order = [item for item in load_edit_order(task_id) if item != latest] + [latest]
        payload["order"] = [[file, key] for file, key in order if key in (edits.get(file) or {})]
    if imported := load_imported(task_id):
        payload["imported"] = imported
    write_json(task_dir(task_id) / EDITS_NAME, payload)


def load_asks(task_id: str) -> dict[str, dict[str, Any]]:
    """``{"文件键\\0原文键": 这一条的重译状态}``（api/review_ask_service.py）。"""
    try:
        value = read_json(task_dir(task_id) / ASKS_NAME, raise_busy=True)
    except ValueError:
        return {}
    items = (value or {}).get("items")
    return {str(key): dict(item) for key, item in items.items() if isinstance(item, dict)} if isinstance(items, dict) else {}


def save_asks(task_id: str, asks: Mapping[str, Mapping[str, Any]]) -> None:
    write_json(task_dir(task_id) / ASKS_NAME, {"schema_version": SCHEMA_VERSION, "items": {k: dict(v) for k, v in asks.items()}})


# ── 上一版备份 ────────────────────────────────────────────


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def back_up_previous(task_id: str, file_key: str, output: Path) -> Path | None:
    """写回前留一份上一版（每个文件只留最近一版）。"""
    if not output.is_file():
        return None
    target = _previous_path(task_id, file_key, output)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(output, target)
    return target


def keep_last_translated(task_id: str, file_key: str, output: Path) -> None:
    """和 ``back_up_previous`` 放在同一处，但已经留过的不换：译文只剩那一份里有，再写回一次不能把它顶掉。"""
    if previous_copy(task_id, file_key, output) or not output.is_file():
        return
    target = _previous_path(task_id, file_key, output)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".partial")
    try:
        shutil.copy2(output, partial)
        os.replace(partial, target)
    except OSError:
        partial.unlink(missing_ok=True)
        raise


def _previous_path(task_id: str, file_key: str, output: Path) -> Path:
    return task_dir(task_id) / PREVIOUS_DIR / (hashlib.sha1(file_key.encode("utf-8")).hexdigest()[:16] + output.suffix)


def previous_copy(task_id: str, file_key: str, output: Path) -> Path | None:
    target = _previous_path(task_id, file_key, output)
    return target if target.is_file() else None


def forget_previous(task_id: str, file_key: str, output: Path) -> None:
    if held := previous_copy(task_id, file_key, output):
        try:
            held.unlink()
        except OSError as exc:
            logger.warning(f"[复核译文] 旧备份没能删除：{held}：{exc!r}")


def rebuilt(task_id: str, output: Path) -> None:
    """双语对照版重新生成好了：不再欠用户这一份（见 ``pdf_rewrite._refresh_bilingual_outputs``）。"""
    forget_previous(task_id, str(output), output)


def remove_task(task_id: str) -> None:
    try:
        directory = task_dir(task_id)
    except ValueError:
        return
    shutil.rmtree(directory, ignore_errors=True)


def prune(keep: set[str]) -> int:
    """任务记录删掉了的，它的译文记录也删掉。"""
    root = root_dir()
    if not root.is_dir():
        return 0
    removed = 0
    for child in root.iterdir():
        if child.is_dir() and child.name not in keep:
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    return removed
