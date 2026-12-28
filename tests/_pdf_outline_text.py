"""自造「字画成曲线」的 PDF 页：把字形轮廓当填充路径画上去，页面上没有这些字的文字层。"""
from __future__ import annotations

import functools
import io

import fitz
from fontTools.pens.qu2cuPen import Qu2CuPen
from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.ttLib import TTFont


@functools.lru_cache(maxsize=1)
def _font():
    font = TTFont(io.BytesIO(fitz.Font("cjk").buffer))  # PyMuPDF 自带，各系统一样
    return font.getGlyphSet(), font.getBestCmap(), font["head"].unitsPerEm


@functools.lru_cache(maxsize=512)
def _glyph(char: str):
    glyphs, cmap, _em = _font()
    name = cmap[ord(char)]
    pen = DecomposingRecordingPen(glyphs)
    glyphs[name].draw(Qu2CuPen(pen, max_err=0.5, all_cubic=True))
    return pen.value, glyphs[name].width


def draw_outlined(page, at, text: str, size: float, *, fill=(0, 0, 0), one_path: bool = False,
                  vertical: bool = False) -> fitz.Rect:
    """从基线起点 ``at`` 画一行，返回这一行墨迹的框。``one_path``：整行是一条路径；``vertical``：从下往上读。"""
    k = size / _font()[2]
    x, y = at
    shape = page.new_shape()
    box = fitz.Rect()

    def point(p):
        u, v = pen_x + p[0] * k, p[1] * k
        return fitz.Point(x - v, y - u) if vertical else fitz.Point(x + u, y - v)

    pen_x = 0.0
    for char in text:
        ops, width = _glyph(char)
        start = last = None
        for op, args in ops:
            if op == "moveTo":
                start = last = point(args[0])
            elif op == "lineTo":
                shape.draw_line(last, point(args[0]))
                last = point(args[0])
            elif op == "curveTo":
                a, b, c = map(point, args)
                shape.draw_bezier(last, a, b, c)
                last = c
            elif op == "closePath" and last != start:
                shape.draw_line(last, start)
                last = start
        pen_x += width * k
        if ops and not one_path:
            box |= shape.rect
            shape.finish(fill=fill, color=None, even_odd=False)
    if one_path:
        box |= shape.rect
        shape.finish(fill=fill, color=None, even_odd=False)
    shape.commit()
    return box
