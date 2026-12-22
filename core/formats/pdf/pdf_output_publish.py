"""首次交付时独占创建成品。任一名称被抢占时整组回退，再用同一批临时文件重试。"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path

from loguru import logger

from core.output_guard import Content, content_digest
from core.output_metadata import read_translation_metadata, write_translation_metadata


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
            # 「本软件输出」标记不随内容复制，要另写：趁文件还是空的就写上，用户打开时不会再有人动它。
            metadata = read_translation_metadata(source)
            if metadata is not None and not write_translation_metadata(target, metadata):
                logger.debug(f"[PDF] 输出不支持写入 XL_Translator 文件属性：{target}")
            shutil.copyfileobj(src, dst)
            dst.flush()
            created[target] = os.fstat(dst.fileno())
        # Windows 关闭文件时才定下修改时间：关闭后写成已知的时间再读，登记的才和磁盘上的一致。
        try:
            os.utime(target, ns=(identity.st_atime_ns, identity.st_mtime_ns))
            info = target.stat()
        except OSError as exc:
            logger.debug(f"[PDF] 交付后没能设定修改时间：{exc!r}")
        else:
            if info.st_size == identity.st_size:
                created[target] = info
    else:
        created[target] = identity


def publish_pdf_set(outputs: dict[Path, Path], vouch: Callable[..., None] | None = None) -> bool:
    """返回 False 表示名称冲突。只撤回本次创建且仍指向同一文件的路径。

    ``vouch`` 收到的是写入时的文件状态和创建成品之前算好的内容摘要，不是交付后再去看磁盘：用户可能已经打开改过了。"""
    created: dict[Path, os.stat_result] = {}
    complete = False
    digests = {target: content_digest(source) for source, target in outputs.items()} if vouch else {}
    try:
        for source, target in outputs.items():
            _create_output(source, target, created)
        complete = True
        if vouch:
            vouch(*(Content.at(info, digests[target]) for target, info in created.items()))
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
