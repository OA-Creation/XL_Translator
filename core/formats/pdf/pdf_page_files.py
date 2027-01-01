"""装配译文 PDF 时，图像页先各自存成一页的小 PDF，再拼进去。

直接把图放进整份文件，pdfium 会一直留着每一页没压缩的像素，存盘才压缩：一百页要多占六百多 MB。先存成小 PDF，
留在内存里的就只有压缩好的数据，画面一个像素都不变。

重新生成一页也要装配整份。同一份文件第二次装配起，小 PDF 留着，之后没换过图的页直接拿来用，不再重新压缩。
没重新生成过的任务不多占磁盘。
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from pathlib import Path


class PageFiles:
    def __init__(self) -> None:
        self._folder: tempfile.TemporaryDirectory[str] | None = None  # 跟着任务对象一起删
        self._seen: set[tuple] = set()
        self._made = 0
        self._kept: dict[tuple, tuple[tuple, Path]] = {}

    def start(self, output: tuple) -> bool:
        """装配 ``output`` 之前调用；返回这一次的小 PDF 要不要留着。"""
        again = output in self._seen
        self._seen.add(output)
        return again

    def page(self, output: tuple, number: int, image: Path, look: tuple, build: Callable[[Path], bool],
             *, keep: bool, scratch: Path) -> Path:
        """第 ``number`` 页的小 PDF。``look``：除了图本身，还有什么会改变这一页的样子（方向、页面大小）。
        ``build(path)`` 写出它，返回这个结果能不能留着下次用。"""
        stat = image.stat()
        made_from = (str(image), stat.st_size, stat.st_mtime_ns, *look)
        known = self._kept.get((output, number))
        if known is not None and known[0] == made_from and known[1].is_file():
            return known[1]
        fresh = scratch / f"page_{number:04d}.pdf"
        if not build(fresh) or not keep:
            return fresh
        if self._folder is None:
            self._folder = tempfile.TemporaryDirectory(prefix="xl-translator-pdf-", ignore_cleanup_errors=True)
        if known is not None:
            place = known[1]
            del self._kept[(output, number)]
        else:
            self._made += 1  # 名字只用一次，不会盖掉别的页
            place = Path(self._folder.name) / f"{self._made:06d}.pdf"
        try:
            os.replace(fresh, place)
        except OSError:  # 放不进去就只用这一次
            return fresh
        self._kept[(output, number)] = (made_from, place)
        return place
