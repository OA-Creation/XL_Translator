"""「我的规则」存在哪、怎么读写（细则 10.8 第三条）。

一个文件：数据目录下的 ``user_rules.json``，内容就是 ``.xltrules`` 的格式（``model.document``）。
内容坏了时不卡住：把坏文件备份成 ``user_rules.broken-<时间>.json``，换一份空的接着用，并把备份
位置告诉界面（AGENTS.md 旧数据兼容：「拒绝写入又不给出路」在任何情况下都不允许）。
只是暂时读写不了（Windows 上正被别的程序占用）不算坏：重试后还不行就抛 ``RulesBusyError``，文件原样不动。
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from core.app_paths import get_app_data_dir
from core.busy_files import read_file, replace_file
from core.user_rules.model import (
    MAX_PACKS,
    Pack,
    RuleError,
    document,
    new_id,
    packs_from_document,
    validate_pack,
)

FILE_NAME = "user_rules.json"
DEFAULT_PACK_NAME = "我的规则"

_lock = threading.RLock()


class RulesBusyError(OSError):
    """规则库文件在，但现在读写不了。规则没有丢。"""

    def __init__(self) -> None:
        super().__init__("规则文件正被其他程序占用，暂时读写不了。原有的规则都还在，请稍后再试。")


@dataclass
class Library:
    packs: list[Pack] = field(default_factory=list)
    #: 上次读的时候坏文件备份到了哪里（界面提示一次）。
    recovered_from: str = ""


def path() -> Path:
    return get_app_data_dir() / FILE_NAME


def load() -> Library:
    with _lock:
        file = path()
        try:
            raw = read_file(file, patient=True)
        except FileNotFoundError:
            return Library()
        except OSError as exc:
            logger.warning(f"我的规则：规则库文件暂时读不了，原样不动：{exc!r}")
            raise RulesBusyError() from exc
        try:
            return Library(packs_from_document(json.loads(raw.decode("utf-8"))))
        except (ValueError, RuleError) as exc:
            backup = file.with_name(f"user_rules.broken-{time.strftime('%Y%m%d-%H%M%S')}.json")
            try:
                replace_file(file, backup)
            except OSError as error:
                # 没备份成就不能给空的：接着一存，原文件就没了。
                logger.warning(f"我的规则：坏的规则库文件没能挪开：{error!r}")
                raise RulesBusyError() from error
            logger.warning(f"我的规则：规则库文件读不出（{exc!r}），已备份到 {backup}，换一份空的继续")
            return Library(recovered_from=str(backup))


def save(packs: list[Pack]) -> None:
    if len(packs) > MAX_PACKS:
        raise RuleError(f"最多 {MAX_PACKS} 个规则包。", field="packs")
    for pack in packs:
        validate_pack(pack)
    with _lock:
        file = path()
        file.parent.mkdir(parents=True, exist_ok=True)
        temporary = file.with_name(f".{FILE_NAME}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(document(packs), ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            replace_file(temporary, file)
        except PermissionError as exc:
            temporary.unlink(missing_ok=True)
            raise RulesBusyError() from exc


def ensure_default_pack(packs: list[Pack]) -> Pack:
    """新建规则默认放进「我的规则」这个包（没有就建一个，排第一）。"""
    for pack in packs:
        if not pack.imported and pack.name == DEFAULT_PACK_NAME:
            return pack
    pack = Pack(id=new_id(), name=DEFAULT_PACK_NAME, enabled=True)
    packs.insert(0, pack)
    return pack


# ── 上次任务的命中数（「我的规则」页「上次任务」一列）──────────────────

STATS_FILE_NAME = "user_rules_last_task.json"


def stats_path() -> Path:
    return get_app_data_dir() / STATS_FILE_NAME


def load_last_hits() -> dict[str, dict[str, Any]]:
    """{规则 id: {"hits": 命中数, "flagged": 标需复核数, "at": 时间}}；读不出时为空。"""
    try:
        return _read_hits()
    except OSError as exc:
        logger.debug(f"我的规则：上次任务的命中数暂时读不了：{exc!r}")
        return {}


def _read_hits() -> dict[str, dict[str, Any]]:
    """没有或内容坏了是空的；读不了抛 ``OSError``。"""
    try:
        raw = json.loads(read_file(stats_path()).decode("utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def record_last_hits(rows: list[dict[str, Any]]) -> None:
    """一次任务结束后记下用到的每条规则的命中数（没用到的规则保留之前的记录）。"""
    if not rows:
        return
    with _lock:
        stamp = time.strftime("%Y-%m-%d %H:%M")
        try:
            data = _read_hits()  # 读不了就这次不记，不能只留这次的
            for row in rows:
                rule_id = str(row.get("id") or "")
                if rule_id:
                    data[rule_id] = {"hits": int(row.get("hits") or 0), "flagged": int(row.get("flagged") or 0), "at": stamp}
            file = stats_path()
            file.parent.mkdir(parents=True, exist_ok=True)
            temporary = file.with_name(f".{STATS_FILE_NAME}.{os.getpid()}.tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            replace_file(temporary, file)
        except OSError:
            logger.opt(exception=True).warning("我的规则：上次任务的命中数没能写入")
