"""重画或改译文要替换交付过的文件时，别的程序改过的先在旁边原样留一份。

``known`` 记着可以放心替换的内容（文件大小和修改时间）：要么是本软件自己写的，要么已经留过一份。
对不上或没记过的，一律当成用户改过。
"""
from __future__ import annotations

import shutil
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

INTERRUPTED = ("上次重新生成或换回这份文件的一页时软件中途退出了，不能再单独处理一页，"
               "本次没有调用模型。请重新翻译这份文件。")

Known = dict[str, tuple[int, int]]


def delivered_files(prepared: Any) -> list[Path]:
    record = prepared.record
    paths = (prepared.translated_pdf_path, prepared.compressed_pdf_path, prepared.bilingual_pdf_path,
             prepared.translated_image_path, record.translated_pdf_path, record.compressed_pdf_path,
             record.bilingual_pdf_path, record.translated_image_path)
    return list(dict.fromkeys(Path(path) for path in paths if path))


def _stamp(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_size, info.st_mtime_ns


def remember(known: Known, paths: Iterable[Path]) -> None:
    """Only for files that were just written here."""
    for path in paths:
        if path.is_file():
            known[str(path)] = _stamp(path)
        else:
            known.pop(str(path), None)


def keep_edited(known: Known, paths: Iterable[Path]) -> list[Path]:
    """Copy what is not known. Raises OSError when that fails: the file must then not be replaced."""
    kept = []
    for path in paths:
        if not path.is_file():
            continue
        stamp = _stamp(path)
        if known.get(str(path)) == stamp:
            continue
        base = f"{path.stem}_重画前_{datetime.now():%Y%m%d_%H%M%S}"
        copy, number = path.with_name(base + path.suffix), 2
        while copy.exists():
            copy, number = path.with_name(f"{base}_{number}{path.suffix}"), number + 1
        shutil.copy2(path, copy)
        known[str(path)] = stamp  # taken before copying: an edit made meanwhile still counts as one
        kept.append(copy)
    return kept
