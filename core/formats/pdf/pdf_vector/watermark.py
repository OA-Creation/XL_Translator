"""斜着压在正文上的水印（「DRAFT」「CONFIDENTIAL」，或满页重复的公司名）：留着原文不动。

水印一行的外框盖住大半页。以前把它当成一行普通文字：擦原文时整块外框里的字都被擦掉，没有译文可写回的格子
（单价、数量）就空了；水印的译文又横着写在表格上。现在水印不送去翻译，也不擦；压在它上面的行擦原文时
带走的几个水印字母，再照原来的位置、角度、字号补上。
"""
from __future__ import annotations

from collections import Counter

from loguru import logger

from core.formats.pdf.pdf_unseen_text import SeenText

from .common import fitz

#: 方向离横竖都超过约 11 度才算斜着
_OBLIQUE = 0.2
#: 水印的字至少是压着的正文的几倍大
_BIGGER = 2.0
#: 小字的水印：同样的字在页面上斜着重复几次
_REPEATED = 3


def _text(line: dict) -> str:
    return "".join(c["c"] for s in line["spans"] for c in s["chars"]).strip()


def _size(line: dict) -> float:
    return max((s["size"] for s in line["spans"]), default=0.0)


def _oblique(line: dict) -> bool:
    return min(abs(v) for v in line["dir"]) > _OBLIQUE


def watermark_lines(rawdict: dict) -> list[dict]:
    """``page.get_text("rawdict")`` 里是水印的那些行：斜着，外框压住两行以上别的文字，而且字大得多或者到处重复。"""
    lines = [ln for b in rawdict["blocks"] if b.get("type") == 0 for ln in b["lines"] if _text(ln)]
    oblique = [ln for ln in lines if _oblique(ln)]
    if not oblique:
        return []
    repeats = Counter(_text(ln) for ln in oblique)
    found, touching = [], set()
    for ln in oblique:
        box = fitz.Rect(ln["bbox"])
        under = [_size(other) for other in lines if not _oblique(other)
                 and fitz.Point((other["bbox"][0] + other["bbox"][2]) / 2, (other["bbox"][1] + other["bbox"][3]) / 2) in box]
        if repeats[_text(ln)] >= _REPEATED and under:
            touching.add(_text(ln))
        elif len(under) >= 2 and _size(ln) >= _BIGGER * max(under):
            found.append(ln)
    return [ln for ln in oblique if _text(ln) in touching or any(ln is big for big in found)]


def _glyphs(line: dict):
    for span in line["spans"]:
        for char in span["chars"]:
            if not char["c"].isspace():
                yield (char["c"], *(round(v) for v in char["origin"])), char, span


def _font(page, span: dict, chars: set[str]):
    """原来的字体有这些字就用它，否则用自带的字体。"""
    for xref, _ext, _kind, base, *_rest in page.get_fonts(full=True):
        if base.split("+")[-1] != span["font"].split("+")[-1]:
            continue
        try:
            font = fitz.Font(fontbuffer=page.parent.extract_font(xref)[3])
        except Exception as exc:  # noqa: BLE001 - 没嵌入或读不了的字体，用自带的
            logger.debug(f"[原位替换] 水印的字体读不了，用自带的：{exc!r}")
            continue
        if all(font.has_glyph(ord(c)) for c in chars):
            return font
    plain = fitz.Font("hebo" if int(span.get("flags") or 0) & 16 else "helv")
    return plain if all(plain.has_glyph(ord(c)) for c in chars) else fitz.Font("cjk")


def _see_through(color: int, alpha: float) -> tuple[tuple, float]:
    """浅色的字换成看得透的深色：白底上看起来一样，压在别的字上不会盖住它。"""
    rgb = [(color >> shift & 255) / 255 for shift in (16, 8, 0)]
    ink = 1 - min(rgb)
    if ink <= 0:
        return tuple(rgb), alpha
    return tuple((v - (1 - ink)) / ink for v in rgb), ink * alpha


def restore_watermarks(page, source_page) -> int:
    """原页水印里在 ``page`` 上已经没有了的字，照原样补上。返回补了几个。"""
    lines = watermark_lines(source_page.get_text("rawdict"))
    if not lines:
        return 0
    left = {key for ln in watermark_glyph_lines(page) for key, _char, _span in _glyphs(ln)}
    seen = SeenText(source_page)
    count = 0
    # TextWriter 按没转过、没裁过的页面算坐标
    rotation, crop, offset = page.rotation, fitz.Rect(page.cropbox), fitz.Point(page.cropbox_position)
    cropped = crop != page.mediabox
    page.set_rotation(0)
    if cropped:
        page.set_cropbox(page.mediabox)
    for ln in lines:
        ln = dict(ln, spans=seen.spans(ln))
        fonts: dict = {}
        dx, dy = ln["dir"]
        for key, char, span in _glyphs(ln):
            if key in left:
                continue
            font = fonts.get(id(span))
            if font is None:
                font = fonts[id(span)] = _font(source_page, span, {c["c"] for c in span["chars"] if not c["c"].isspace()})
            color, opacity = _see_through(span["color"], span.get("alpha", 255) / 255)
            origin = fitz.Point(char["origin"]) + offset
            writer = fitz.TextWriter(page.rect, opacity=opacity, color=color)  # pyright: ignore[reportArgumentType]
            writer.append(origin, char["c"], font=font, fontsize=span["size"])
            writer.write_text(page, morph=(origin, fitz.Matrix(dx, -dy, dy, dx, 0, 0)))  # pyright: ignore[reportOperatorIssue]
            count += 1
    if cropped:
        page.set_cropbox(crop)
    page.set_rotation(rotation)
    return count


def watermark_glyph_lines(page) -> list[dict]:
    """擦过以后，页面上还斜着的行（水印可能已经断成几截，不再看它压着什么）。"""
    return [ln for b in page.get_text("rawdict")["blocks"] if b.get("type") == 0 for ln in b["lines"] if _oblique(ln)]
