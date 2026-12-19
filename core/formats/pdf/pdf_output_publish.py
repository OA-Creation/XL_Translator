"""首次交付时独占创建成品。任一名称被抢占时整组回退，再用同一批临时文件重试。"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from loguru import logger


def _create_output(source: Path, target: Path, created: dict[Path, os.stat_result]) -> None:
    # 临时目录和成品在同一卷，硬链接能一次发布完整内容，且绝不替换目标。
    identity = source.stat()
    try:
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError as exc:
        # exFAT、部分网络盘不支持硬链接。
        logger.debug(f"[PDF] 无法硬链接，改用独占复制：{exc!r}")
        with source.open("rb") as src, target.open("xb") as dst:
            created[target] = os.fstat(dst.fileno())
            shutil.copyfileobj(src, dst)
    else:
        created[target] = identity


def publish_pdf_set(outputs: dict[Path, Path]) -> bool:
    """返回 False 表示名称冲突。只撤回本次创建且仍指向同一文件的路径。"""
    created: dict[Path, os.stat_result] = {}
    complete = False
    try:
        for source, target in outputs.items():
            _create_output(source, target, created)
        complete = True
        return True
    except FileExistsError as exc:
        logger.debug(f"[PDF] 输出名称已占用，整组重新编号：{exc!r}")
        return False
    finally:
        if not complete:
            for target, identity in created.items():
                try:
                    if os.path.samestat(target.lstat(), identity):
                        target.unlink()
                except FileNotFoundError as exc:
                    logger.debug(f"[PDF] 回退时输出已移走：{exc!r}")
