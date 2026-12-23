"""修改记录：每写回一条修改记一行（原文、模型译文、改后、复核原因、文件类型、时间）。

只存在本机应用数据里（``review-edits/history.jsonl``），不上传。以后用来：给「我的规则」提示规律、
看哪类复核原因用户几乎从不改（调复核的敏感度）、maple 自己的记录加进质量尺子。上报只做用户主动发送。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from core.review_edit import cleanup
from core.review_edit.store import CONFIRMED, KEEP_SOURCE, root_dir

HISTORY_NAME = cleanup.SHARED_HISTORY
#: 最多留这么多行，超了从最早的删。
MAX_LINES = 20000


def history_path() -> Path:
    return root_dir() / HISTORY_NAME


def append(rows: Iterable[Mapping[str, Any]], *, surface: str, target_lang: str) -> int:
    lines = []
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for row in rows:
        edited = str(row.get("edited") or "")
        lines.append(json.dumps({
            "time": now,
            "surface": surface,
            "target_lang": target_lang,
            "source": str(row.get("source") or ""),
            "model": str(row.get("model") or ""),
            "edited": "" if edited in (KEEP_SOURCE, CONFIRMED) else edited,
            "kept_source": edited == KEEP_SOURCE,
            # 用户说「没问题」：这条复核是误报。攒着看哪类复核原因总被判误报，好调敏感度。
            "false_positive": edited == CONFIRMED,
            "reason": str(row.get("reason") or ""),
        }, ensure_ascii=False))
    if not lines:
        return 0
    if not cleanup.finish_shared():
        logger.warning("[复核译文] 完整重置要删的旧修改记录还删不掉，这次的先不记")
        return 0
    path = history_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as stream:
            # 上次写到一半断了：另起一行，坏的那行不连累新的。
            if stream.seek(0, 2):
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
            stream.write(("\n".join(lines) + "\n").encode("utf-8"))
        _trim(path)
    except OSError as exc:
        logger.warning(f"[复核译文] 修改记录没写进去：{exc!r}")
        return 0
    return len(lines)


def _trim(path: Path) -> None:
    with path.open("rb") as stream:  # 按字节读：半个汉字不算错
        lines = stream.readlines()
    if len(lines) <= MAX_LINES:
        return
    staged = path.with_name(f".{path.name}.tmp")
    staged.write_bytes(b"".join(lines[-MAX_LINES:]))
    staged.replace(path)


def read_all() -> list[dict[str, Any]]:
    path = history_path()
    if not path.is_file():
        return []
    out = []
    for line in path.read_bytes().splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            logger.debug("[复核译文] 跳过一行读不出的修改记录")
            continue
        if isinstance(value, dict):
            out.append(value)
    return out
