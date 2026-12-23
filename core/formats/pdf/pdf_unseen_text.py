"""PDF 里看不见的字（渲染模式 3、全透明）：不送翻，不进文档说明，不进给图像模型的文字清单。

自己画不出来的字，不一定是作者藏起来的：扫描图、画成线条的字上常叠一份识别出来的字，写的就是看得见的内容；浏览器
打印带阴影的标题也会另写一份全透明的。所以把这一页画出来看：字的位置上只有一种底色，才算藏起来的；有任何笔迹
（图片、线条、别的字）就照看得见的字处理，正常文件不能因此少译。

整页的字几乎都画不出来的是扫描件，文字层照旧用，不用画。
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from loguru import logger
from PIL import Image

from core.formats.pdf.pdf_component import PdfComponentMissing, require_fitz

# MuPDF 的 FZ_STEXT_FILLED、FZ_STEXT_STROKED
_FILLED, _STROKED = 16, 32
_DPI, _MAX_PIXELS = 150.0, 25_000_000
# 字框比字高出一截，会碰到上下行、下划线：四边各收进短边的这么多
_TRIM = 0.15
# 整页的文字层几乎都看不见：至少这么多个看不见的字，并且是看得见的这么多倍
_LAYER_MIN_CHARS, _LAYER_RATIO = 20, 4


def _counts(page: Any) -> tuple[int, int]:
    """这一页看得见、看不见（渲染模式 3 或全透明）的字数。"""
    visible = hidden = 0
    for span in page.get_texttrace():
        count = len(span.get("chars", ()))
        if span.get("type") == 3 or span.get("opacity", 1) <= 0:
            hidden += count
        else:
            visible += count
    return visible, hidden


def text_layer_is_invisible(page: Any) -> bool:
    """这一页的文字层几乎都看不见：扫描件上叠的文字识别结果。"""
    visible, hidden = _counts(page)
    return hidden >= _LAYER_MIN_CHARS and hidden > visible * _LAYER_RATIO


def _not_painted(span: dict) -> bool:
    """这一段字自己可能画不出来。空格不算（去掉会让前后的词连起来）；填充透明、只有描边的也会进来，由画面定。

    PyMuPDF 1.25 以前没有 char_flags，认不出，照看得见的算。"""
    flags = span.get("char_flags")
    if flags is None or (flags & (_FILLED | _STROKED) and span.get("alpha") != 0):
        return False
    return bool((span.get("text") or "".join(char["c"] for char in span.get("chars", ()))).strip())


class SeenText:
    """从 ``get_text("dict" / "rawdict")`` 的一行里去掉作者藏起来的字。一页最多画一次，没有画不出来的字就不画。"""

    def __init__(self, page: Any) -> None:
        self._page = page
        self._scan: bool | None = None
        self._picture: Image.Image | None = None
        self._to_pixels: Any = None

    def spans(self, line: dict) -> list[dict]:
        """这一行留下的字。识别出来的字位置会偏，所以整行一起看：有一段碰到笔迹，这一行就都留着。"""
        unpainted = [span for span in line["spans"] if _not_painted(span)]
        if not unpainted:
            return line["spans"]
        if self._scan is None:  # 一个看得见的字都没有的页，也是扫描件
            self._scan = not _counts(self._page)[0] or text_layer_is_invisible(self._page)
        if self._scan or any(self._inked(span["bbox"]) for span in unpainted):
            return line["spans"]
        return [span for span in line["spans"] if not any(span is other for other in unpainted)]

    def _inked(self, bbox: Any) -> bool:
        if self._picture is None:
            fitz, page = require_fitz(), self._page
            zoom = min(_DPI / 72.0, math.sqrt(_MAX_PIXELS / max(1.0, abs(page.rect))))
            pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csRGB, alpha=False)
            self._picture = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
            turn = page.rotation_matrix  # 带 UserUnit 的页，它的平移没有跟着放大，按转后的页框自己算
            turn = fitz.Matrix(turn.a, turn.b, turn.c, turn.d, turn.e and page.rect.width, turn.f and page.rect.height)
            self._to_pixels = turn * fitz.Matrix(zoom, zoom)
        x0, y0, x1, y1 = require_fitz().Rect(bbox) * self._to_pixels
        trim = _TRIM * min(x1 - x0, y1 - y0)
        width, height = self._picture.size
        box = (max(0, math.floor(x0 + trim)), max(0, math.floor(y0 + trim)),
               min(width, math.ceil(x1 - trim)), min(height, math.ceil(y1 - trim)))
        if box[0] >= box[2] or box[1] >= box[3]:
            return False  # 整个在页面外面
        # 三个颜色通道各自的最小、最大值都相等，就是只有一种底色
        return any(band.getextrema()[0] != band.getextrema()[1] for band in self._picture.crop(box).split())


def lines_without_unseen(path: Path, max_pages: int) -> dict[int, list[str]]:
    """前 ``max_pages`` 页里有藏起来的字的页（从 0 数）→ 其余的字，按行。别的页不在里面。"""
    try:
        fitz = require_fitz()
    except PdfComponentMissing as exc:
        logger.debug(f"[PDF] 没有 PDF 处理组件，认不出看不见的字：{exc}")
        return {}
    found: dict[int, list[str]] = {}
    with fitz.open(str(path), filetype="pdf") as doc:
        for index in range(min(doc.page_count, max_pages)):
            seen = SeenText(doc[index])
            hit = False
            lines = []
            # 不取图片：无损扫描件一页几十 MB
            flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
            for block in doc[index].get_text("dict", flags=flags).get("blocks", ()):
                for line in block.get("lines", ()):
                    kept = seen.spans(line)
                    hit = hit or len(kept) < len(line["spans"])
                    lines.append("".join(span["text"] for span in kept).strip())
            if hit:
                found[index] = [line for line in lines if line]
    return found
