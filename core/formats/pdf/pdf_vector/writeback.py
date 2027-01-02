"""Vector-preserving writeback of translated rows into a single-page PDF.

Old text is removed, never painted over:

* native text rows -> text redaction (``text=REMOVE``, graphics/images kept);
* OCR rows (vector outline text) -> ``graphics=REMOVE_IF_COVERED``: only
  paths that lie *completely* inside the row's rectangle are deleted.  Glyph
  outlines qualify; leader lines, table rules, frames and underlines extend
  past the rectangle and survive untouched, so nothing has to be redrawn.

A trial redaction is rendered first.  Rows whose ink does not disappear
(text inside a raster image, glyphs merged with a long path) keep their
original text and are reported as ``source_not_removable``.

The translation size is derived from the source glyph height, not squeezed
into the tight OCR rectangle.  Lines may extend into verified blank space; when
that space runs out they shrink by the same tiers as CAD (core.drawing.fit:
first narrower, from 70 % also smaller, down to the user's minimum), and only
then wrap into verified blank lines below.  Lines of a paragraph always flow
through its own source line slots.  Colour is sampled from the source ink.

Each line is written in a system font that has every one of its glyphs
(core/pdf_vector/fonts.py); a line no font can show is left as the source.
"""
from __future__ import annotations

import argparse
import math
import re
import statistics
from pathlib import Path

from PIL import Image

from core.drawing import DEFAULT_FIT_SETTINGS_ZH, FitSettings, scale_parts
from core.formats.pdf.pdf_layers import restore_layers
from core.formats.pdf.pdf_text_operators import keep_text_when_redacting

from .common import (
    fitz,
    adv_up, display_point_to_page, display_pt_to_page, insert_rotate,
    px_to_display_pt, read_json, sha256, write_json,
)
from .fonts import FontSet, has_cjk, looks_bold, looks_serif, needs_shaping, text_runs
from .watermark import restore_watermarks

Image.MAX_IMAGE_PIXELS = None
FONT_NAME = "CNF"
INK_GRAY = 200            # gray level counted as ink
RESIDUAL_LIMIT = 0.35     # share of source ink allowed to survive redaction
MIN_FONT_PT = 1.6
# up to this many verified blank lines below a paragraph take the wrapped rest; a
# one-line label gets at most LABEL_EXTRA_LINES (Chinese labels often come back
# six or eight times as long in French, so three lines alone would force 50 %)
MAX_EXTRA_LINES = 8
LABEL_EXTRA_LINES = 3


# ----------------------------------------------------------------- raster

def render(page: fitz.Page, dpi: float) -> Image.Image:
    pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def clamp_box(box, im):
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    return max(0, x0), max(0, y0), min(im.width, x1), min(im.height, y1)


def ink_count(gray: Image.Image, box, light: bool = False) -> tuple[int, int]:
    """Ink pixels in the box. light=True counts bright pixels instead: white text
    on a dark band (table headers, title bars) is bright ink on dark ground."""
    b = clamp_box(box, gray)
    if b[2] <= b[0] or b[3] <= b[1]:
        return 0, 0
    hist = gray.crop(b).histogram()
    ink = sum(hist[256 - (256 - INK_GRAY) // 2:]) if light else sum(hist[:INK_GRAY])
    return ink, (b[2] - b[0]) * (b[3] - b[1])


def through_lines(page, dpi: float) -> list[tuple[float, float, float, float]]:
    """Straight horizontal / vertical strokes of the page in display px, padded by half their width:
    frame edges, table borders, underlines (thin filled bars count too)."""
    k = dpi / 72.0
    rm = page.rotation_matrix
    out = []

    def add(p, q, half):
        p, q = p * rm * k, q * rm * k
        if abs(p.x - q.x) < 1.5 or abs(p.y - q.y) < 1.5:
            out.append((min(p.x, q.x) - half, min(p.y, q.y) - half, max(p.x, q.x) + half, max(p.y, q.y) + half))

    for d in page.get_drawings():
        stroke = d.get("color") is not None and "s" in (d.get("type") or "")
        half = max(float(d.get("width") or 0) * k / 2, 0.5) + 1
        for it in d["items"]:
            if it[0] == "l" and stroke:
                add(it[1], it[2], half)
            elif it[0] == "re":
                r = it[1]
                if stroke:
                    for a, b in ((r.tl, r.tr), (r.bl, r.br), (r.tl, r.bl), (r.tr, r.br)):
                        add(a, b, half)
                elif min(r.width, r.height) <= 2:  # a rule drawn as a thin filled bar
                    add(r.tl, r.br, 1)
    return out


def text_ink_levels(gray: Image.Image, box, color, ground: int | None = None) -> tuple[int, int, int]:
    """Gray levels counted as a row's ink when checking that its source text is gone:
    at least ``255 - INK_GRAY`` levels away from the ground it sits on (the most common
    level in a thin ring around the box: inside a tight box bold letters may outnumber the
    ground), on the side of the text colour.  On white paper this is the usual
    ``< INK_GRAY``; white text on an orange or mid-gray band counts only the bright
    letters, not the band (ICAO cover: both title lines were taken for "can't be removed").
    ``ground`` given (a screenshot line, line_backdrop) replaces the ring's level.
    Returns (lowest, highest, ground)."""
    b = clamp_box(box, gray)
    if b[2] <= b[0] or b[3] <= b[1]:
        return 0, -1, 255
    r, g, bl = (list(color or (0, 0, 0)) + [0, 0, 0])[:3]
    text = 255 * (0.299 * r + 0.587 * g + 0.114 * bl)
    margin = 255 - INK_GRAY
    if ground is None:
        pad = max(2, round(0.25 * (b[3] - b[1])))
        outer = clamp_box((b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad), gray)
        ring = [around - inside for around, inside in zip(gray.crop(outer).histogram(), gray.crop(b).histogram())]
        if not any(ring):
            ring = gray.crop(b).histogram()  # the box fills the whole page
        ground = max(range(256), key=lambda level: ring[level])
        if abs(text - ground) <= margin:
            # 深色标题块只比字大一点，外面那一圈已经是白纸：白字的底色看框里面
            inside = [n if abs(level - text) > margin else 0 for level, n in enumerate(gray.crop(b).histogram())]
            if sum(inside) >= 0.3 * (b[2] - b[0]) * (b[3] - b[1]):
                ground = max(range(256), key=lambda level: inside[level])
    if text > ground:
        return ground + margin + 1, 255, ground
    return 0, ground - margin - 1, ground


def ink_count_beside_lines(gray: Image.Image, box, levels: tuple[int, int], lines, ground: int = 255) -> int:
    """Ink (gray levels within ``levels``) in the box, leaving out straight strokes that
    run on past the box: a frame edge crossing a line of text is not that text's ink, and
    it stays when the text goes (the device-manual screen boxes: their top edge runs
    through the label's box).  Masked strokes are painted with ``ground``."""
    b = clamp_box(box, gray)
    if b[2] <= b[0] or b[3] <= b[1]:
        return 0
    crop = gray.crop(b)
    draw = None
    for x0, y0, x1, y1 in lines:
        if x1 <= b[0] or x0 >= b[2] or y1 <= b[1] or y0 >= b[3]:
            continue
        horizontal = (x1 - x0) >= (y1 - y0)
        runs_on = (x0 < b[0] - 1 or x1 > b[2] + 1) if horizontal else (y0 < b[1] - 1 or y1 > b[3] + 1)
        if not runs_on:
            continue  # a stroke inside the box may be the text itself (an outlined 'I', an underline)
        if draw is None:
            from PIL import ImageDraw
            draw = ImageDraw.Draw(crop)
        draw.rectangle([x0 - b[0], y0 - b[1], x1 - b[0], y1 - b[1]], fill=ground)
    lo, hi = levels
    hist = crop.histogram()
    return sum(hist[max(0, lo):min(255, hi) + 1]) if lo <= hi else 0


def sample_color(rgb: Image.Image, box, ground: tuple[int, int, int] | None = None) -> tuple[float, float, float]:
    """Dominant ink colour inside the box (mode of quantised ink pixels).

    ``ground`` is the colour the text sits on, when known (screenshots: a gray chat
    bubble, a dark-mode screen).  Ink is then whatever stands well apart from it, so
    a light-gray band is not taken for gray text and white letters on a dark screen
    are not written back in black."""
    b = clamp_box(box, rgb)
    if b[2] <= b[0] or b[3] <= b[1]:
        return (0.0, 0.0, 0.0)
    crop = rgb.crop(b)
    px = list(crop.get_flattened_data() if hasattr(crop, "get_flattened_data") else crop.getdata())
    if ground is not None:
        ink = [p for p in px if sum(abs(c - g) for c, g in zip(p, ground)) > 150]
    else:
        ink = [p for p in px if _counts_as_ink(p)]
    if not ink:
        return (0.0, 0.0, 0.0)
    buckets: dict = {}
    for p in ink:
        buckets.setdefault((p[0] // 48, p[1] // 48, p[2] // 48), []).append(p)
    # strongest bucket; ties go to the more saturated/darker (anti-aliased edges are pale)
    top = max(buckets.values(), key=lambda v: (len(v), -sum(v[0])))
    c = tuple(sorted(q[i] for q in top)[len(top) // 4] / 255.0 for i in range(3))
    if max(c) - min(c) < 0.1 and max(c) < 0.5:
        return (0.0, 0.0, 0.0)
    return c


def line_colour(rgb: Image.Image, row: dict) -> tuple[float, float, float]:
    """The letters' colour of a line read from strokes.

    On white or nearly white ground this is ``sample_color``.  A caption box, a title band or a
    dark photo counts as ink there, and is commoner than the letters: the translation came out
    in the box's own colour, invisible.  Such a line is measured against the ground it sits on,
    and black or white takes over where the colour found would not show."""
    boxes = row.get("line_boxes") or [row["display_box"]]
    x0, y0, x1, y1 = boxes[0]
    pad = 0.15 * min(x1 - x0, y1 - y0)  # a rim of ground: heavy letters may fill half the tight box
    around = clamp_box((x0 - pad, y0 - pad, x1 + pad, y1 + pad), rgb)
    if around[2] <= around[0] or around[3] <= around[1]:
        return (0.0, 0.0, 0.0)
    levels = rgb.crop(around).convert("L").histogram()
    white = sum(levels[245:]) * 2 > sum(levels)  # the usual paper: no need to go through the pixels
    found = None if white else line_backdrop(rgb, around)
    if found is None or not _counts_as_ink(found[0]):
        return sample_color(rgb, row["display_box"])
    return text_colour(rgb, boxes, found[0], min_contrast=LINE_MIN_CONTRAST)


def _counts_as_ink(p) -> bool:
    return (765 - sum(p)) > 150 or (max(p) - min(p)) > 90


# ----------------------------------------------------------------- text

# Han, kana and CJK punctuation break between any two characters; every other run
# (Latin, Cyrillic, Greek or Hangul words, numbers, codes) stays whole.
_CJK_CHARS = "\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef"
TOKEN_RE = re.compile(rf"[{_CJK_CHARS}]|[^\s{_CJK_CHARS}]+|\s+", re.S)


# 不放在行首的标点（中日文禁则）：句号、逗号、顿号、右括号、右引号……
NO_LINE_START = set("。，、；：！？）」』】》〕〉…—’”・,.;:!?)]}%")


def wrap(text: str, font: fitz.Font, fs: float, widths: list[float], squeeze: float = 1.0,
         token_re: re.Pattern = TOKEN_RE) -> list[str] | None:
    """Greedy wrap into len(widths) lines; words, numbers and codes never split.
    ``squeeze`` narrows the glyphs (width factor), as written by place_line.

    A closing mark never starts a line (讲义第 18 页页尾的「。」单独掉到下一行): when it does not
    fit, the character before it goes down with it (and any marks in between, 「真。）」).
    Nothing hangs past the end of the line: 「示例」框里挂在行尾的「。）」压到了框线上."""
    toks = token_re.findall(text)

    def width(s: str) -> float:
        return font.text_length(s.rstrip(), fontsize=fs) * squeeze

    lines, cur, i = [], [], 0
    for t in toks:
        w_lim = widths[min(i, len(widths) - 1)]
        cand = "".join(cur) + t
        if width(cand) <= w_lim or not "".join(cur).strip():
            if width(cand) > w_lim and not "".join(cur).strip():
                return None  # single token wider than the line
            cur.append(t)
            continue
        carry: list[str] = []
        if t.strip() and t.strip()[0] in NO_LINE_START:
            ink = [n for n, x in enumerate(cur) if x.strip()]
            # back over the marks already at the end of the line to the character they follow
            k = len(ink) - 1
            while k >= 0 and cur[ink[k]].strip()[0] in NO_LINE_START:
                k -= 1
            if k > 0:
                carry = cur[ink[k]:]
                cur = cur[:ink[k]]
        lines.append("".join(cur).rstrip())
        i += 1
        if i >= len(widths):
            return None
        cur = [x for x in carry] + [t]
        if not carry:
            cur = [t.lstrip()]
    if "".join(cur).strip():
        lines.append("".join(cur).rstrip())
    return lines if len(lines) <= len(widths) else None


def em_from_box(src: str, thick_pt: float) -> float:
    """Estimate the source font em size from an OCR line thickness."""
    letters = [c for c in src if c.isalpha()]
    if not letters:
        return thick_pt / 0.72
    if has_cjk(src):
        # Chinese and Japanese characters fill about nine tenths of the em, taller
        # than Latin capitals; they set the height of a mixed line
        return thick_pt / 0.9
    has_desc = any(c in "gjpqyQ,;()[]" for c in src)
    has_lower_asc = any(c in "bdfhklt" for c in src) or any(c.isupper() for c in src)
    all_caps = all(not c.islower() for c in letters)
    if has_desc and not all_caps:
        return thick_pt / 0.95
    if all_caps or has_lower_asc:
        return thick_pt / 0.74
    return thick_pt / 0.55  # x-height only


# ----------------------------------------------------------------- layout

def content_box(gray: Image.Image, pad_px: float = 0.0, rows=()) -> tuple[float, float, float, float] | None:
    """Outermost ink of the source page (px), and of the source line boxes ``rows``
    (a text line's box reaches above its ink: the font's ascender). Translations
    never grow past it: a paragraph on a text page would otherwise run into the
    page margin."""
    mask = gray.point(lambda v: 255 if v < 200 else 0)
    box = mask.getbbox()
    if box is None:
        return None
    x0, y0, x1, y1 = box
    for b in rows:
        x0, y0, x1, y1 = min(x0, b[0]), min(y0, b[1]), max(x1, b[2]), max(y1, b[3])
    return (x0 - pad_px, y0 - pad_px, x1 + pad_px, y1 + pad_px)


class Layout:
    def __init__(self, gray_after: Image.Image, dpi: float, bounds=None):
        self.gray = gray_after
        self.dpi = dpi
        self.k = dpi / 72.0
        self.occupied: list[tuple[float, float, float, float]] = []
        self.bounds = bounds
        self.min_font = MIN_FONT_PT  # 最小字号，按页面单位（单位放大的页要除以倍数）
        # 擦掉了原文的各行，原来那块地方留给它自己的译文：别的行只能长进页面上本来就空着的
        # 地方（手册第 8 页三行红字写成一长行，占了右边「Sufficient power for distance」的位置）
        self.reserved: list[tuple[str, tuple[float, float, float, float]]] = []
        self.owner = ""
        # each written row's source line boxes -> the rects its translation took
        self.written_at: dict[tuple, list] = {}

    def blank(self, box) -> bool:
        if self.bounds is not None:
            bx0, by0, bx1, by1 = self.bounds
            if box[0] < bx0 or box[1] < by0 or box[2] > bx1 or box[3] > by1:
                return False
        ink, area = ink_count(self.gray, box)
        if area == 0:
            return False
        if ink > max(2, area * 0.0015):
            return False
        x0, y0, x1, y1 = box
        if any(rid != self.owner and not (x1 <= a or x0 >= c or y1 <= b or y0 >= d)
               for rid, (a, b, c, d) in self.reserved):
            return False
        return not any(not (x1 <= a or x0 >= c or y1 <= b or y0 >= d) for a, b, c, d in self.occupied)

    def extend(self, box, rot: int, forward: bool, limit_px: float) -> float:
        """How far (px) the line band can grow past ``box`` in one direction."""
        (ax, ay), _ = adv_up(rot)
        sgn = 1 if forward else -1
        x0, y0, x1, y1 = box
        thick = (y1 - y0) if rot % 180 == 0 else (x1 - x0)
        step = max(2.0, thick * 0.25)
        grown = 0.0
        while grown + step <= limit_px:
            d0, d1 = grown, grown + step
            if rot % 180 == 0:
                dirx = ax * sgn
                sx0, sx1 = (x1 + d0, x1 + d1) if dirx > 0 else (x0 - d1, x0 - d0)
                probe = (sx0, y0, sx1, y1)
            else:
                diry = ay * sgn
                sy0, sy1 = (y1 + d0, y1 + d1) if diry > 0 else (y0 - d1, y0 - d0)
                probe = (x0, sy0, x1, sy1)
            if not self.blank(probe):
                break
            grown = d1
        return grown


def _overlap(a, b) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def close_run_in_gap(row, lines, layout):
    """A sentence that began mid-line after another row (讲义「Implication.  Our next
    operation…」) starts right after that row's translation, once it is written, instead
    of where the longer source began: 「蕴含。」和正文之间不再空一大截。Only over blank
    page, and never into a third row's area."""
    head = layout.written_at.get(tuple(row["run_in_after"]))
    if not head:
        return lines
    x0, y0, x1, y1 = lines[0]
    thick = y1 - y0
    ends = [r[2] for r in head
            if min(r[3], y1) - max(r[1], y0) > 0.5 * min(r[3] - r[1], thick) and r[2] <= x0 + 1]
    if not ends:
        return lines
    start = max(ends) + 0.3 * thick
    if start >= x0 - 1:
        return lines
    probe = (start, y0, x0, y1)
    ink, area = ink_count(layout.gray, probe)
    if area == 0 or ink > max(2, area * 0.0015):
        return lines
    mine = {tuple(b) for b in (row.get("line_boxes") or [row["display_box"]])} | {tuple(row["run_in_after"])}
    if any(tuple(b) not in mine and _overlap(probe, b) for _rid, b in layout.reserved):
        return lines
    if any(_overlap(probe, o) for o in layout.occupied):
        return lines
    return [(start, y0, x1, y1), *lines[1:]]


def after_heads(order: list) -> list:
    """``order`` with each sentence begun mid-line moved just after the row it follows
    on that line, so close_run_in_gap knows where that row's translation ends."""
    out = [r for r in order if not r.get("run_in_after")]
    for r in (r for r in order if r.get("run_in_after")):
        head = tuple(r["run_in_after"])
        at = next((n for n, q in enumerate(out)
                   if head in {tuple(b) for b in (q.get("line_boxes") or [q["display_box"]])}), None)
        if at is None:
            out.insert(min(order.index(r), len(out)), r)
        else:
            out.insert(at + 1, r)
    return out


def slot_geometry(box_px, rot):
    """Return (start_px_along, length_px, center_cross_px, thick_px) of a line."""
    x0, y0, x1, y1 = box_px
    if rot == 0:
        return x0, x1 - x0, (y0 + y1) / 2, y1 - y0
    if rot == 180:
        return x1, x1 - x0, (y0 + y1) / 2, y1 - y0
    if rot == 90:
        return y1, y1 - y0, (x0 + x1) / 2, x1 - x0
    return y0, y1 - y0, (x0 + x1) / 2, x1 - x0


def _metrics(text: str) -> tuple[float, float, float]:
    """(baseline below the line centre, ink above the centre, ink below), in em."""
    if has_cjk(text):
        # CJK ink spans roughly baseline-0.88em .. baseline+0.12em; centre it.
        return 0.38, 0.5, 0.5
    # Latin, Cyrillic, Greek: capitals and ascenders reach baseline-0.75em,
    # descenders baseline+0.22em
    return 0.33, 0.45, 0.55


def _baseline(text, fs, rot, start_along_px, center_cross_px, dpi):
    k = 72.0 / dpi
    _, (ux, uy) = adv_up(rot)
    shift = _metrics(text)[0] * fs
    if rot % 180 == 0:
        sx, sy = start_along_px * k, center_cross_px * k
    else:
        sx, sy = center_cross_px * k, start_along_px * k
    return sx, sy, sx - ux * shift, sy - uy * shift


def line_rect(font, text, fs, rot, start_along_px, center_cross_px, dpi, squeeze=1.0):
    """Display px rectangle a line will occupy (no drawing)."""
    k = 72.0 / dpi
    (ax, ay), (ux, uy) = adv_up(rot)
    sx, sy, bx, by = _baseline(text, fs, rot, start_along_px, center_cross_px, dpi)
    width_pt = font.text_length(text, fontsize=fs) * squeeze
    ex, ey = bx + ax * width_pt, by + ay * width_pt
    tx0, tx1 = sorted([bx, ex])
    ty0, ty1 = sorted([by, ey])
    _, above, below = _metrics(text)
    if rot % 180 == 0:
        lo, hi = (sy - above * fs, sy + below * fs) if uy < 0 else (sy - below * fs, sy + above * fs)
        return (tx0 / k, lo / k, tx1 / k, hi / k)
    lo, hi = (sx - above * fs, sx + below * fs) if ux < 0 else (sx - below * fs, sx + above * fs)
    return (lo / k, ty0 / k, hi / k, ty1 / k)


def place_line(page, font, text, fs, rot, start_along_px, center_cross_px, dpi, color, *,
               fontname=FONT_NAME, squeeze=1.0):
    """Insert one line; return its display px rectangle.  ``squeeze`` < 1 narrows
    the glyphs along the reading direction (CAD's width factor), height unchanged."""
    _, _, bx, by = _baseline(text, fs, rot, start_along_px, center_cross_px, dpi)
    (ax, ay), (ux, uy) = adv_up(rot)
    rotate = insert_rotate(rot, page.rotation)
    for part, size, rise in text_runs(font, text):
        point = display_point_to_page(fitz.Point(bx + ux * rise * fs, by + uy * rise * fs), page)
        morph = None
        if squeeze < 0.999:
            morph = (point, fitz.Matrix(squeeze, 1) if rotate % 180 == 0 else fitz.Matrix(1, squeeze))
        page.insert_text(point, part, fontname=fontname, fontsize=fs * size, rotate=rotate, color=color, overlay=True,
                         morph=morph)
        width = font.text_length(part, fontsize=fs * size) * squeeze
        bx, by = bx + ax * width, by + ay * width
    return line_rect(font, text, fs, rot, start_along_px, center_cross_px, dpi, squeeze)


def set_to_unicode(doc, page, written) -> None:
    """Give each inserted font a text layer that reads back what was written.

    MuPDF maps every glyph back to the last code point that uses it, and some
    system fonts draw the space and the no-break space (U+00A0), or the hyphen and
    the soft hyphen (U+00AD), with one glyph (Arial on macOS), so the page's text
    read 「Roof\\xa0plan」 and 「1\\xadhour」, which breaks copying and searching the
    translated drawing.  The map is rebuilt from the characters actually written
    (glyph ids are character ids under Identity-H); a glyph two of them share reads
    as the lower code point.  It also drops the map's entries for the thousands of
    glyphs never used.  ``written``: resource name -> (fitz.Font, chars)."""
    for f in page.get_fonts(full=True):
        xref, name = f[0], f[4]
        if name not in written:
            continue
        font, chars = written[name]
        table: dict[int, str] = {}
        for ch in sorted(chars):
            gid = font.has_glyph(ord(ch))
            if gid:
                table.setdefault(gid, ch)
        pairs = [f"<{gid:04x}> <{table[gid].encode('utf-16-be').hex()}>" for gid in sorted(table)]
        blocks = "".join(f"{len(chunk)} beginbfchar\n" + "\n".join(chunk) + "\nendbfchar\n"
                         for chunk in (pairs[i:i + 100] for i in range(0, len(pairs), 100)))
        cmap = ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
                "/CIDSystemInfo <</Registry(Adobe)/Ordering(UCS)/Supplement 0>> def\n"
                "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
                "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
                f"{blocks}endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n")
        kind, value = doc.xref_get_key(xref, "ToUnicode")
        if kind == "xref":
            target = int(value.split()[0])
        else:
            target = doc.get_new_xref()
            doc.update_object(target, "<<>>")
            doc.xref_set_key(xref, "ToUnicode", f"{target} 0 R")
        doc.update_stream(target, cmap.encode("ascii"))


# ----------------------------------------------------------------- main flow

def redaction_rect(row, page, dpi):
    box = row["display_box"]
    x0, y0, x1, y1 = map(float, box)
    rot = int(row.get("display_rotation", 0))
    thick = (y1 - y0) if rot % 180 == 0 else (x1 - x0)
    if row.get("origin") == "native":
        pa, pc = 0.5, 0.5
    else:
        # outline glyphs: descenders/accents may stick out of a tight OCR box
        pa, pc = max(2.0, thick * 0.12), max(2.0, thick * 0.28)
    if rot % 180 == 0:
        disp = (x0 - pa, y0 - pc, x1 + pa, y1 + pc)
    else:
        disp = (x0 - pc, y0 - pa, x1 + pc, y1 + pa)
    return disp, display_pt_to_page(px_to_display_pt(disp, dpi), page)


# Text inside a raster image (a screenshot wrapped into a page, core/pdf_screenshot.py)
# cannot be redacted away.  ``paint_raster`` mends the picture instead and lays the mended
# piece over the page as a small image (raster_patches).  Per line:
#
# * the ground is the commonest colour *inside* the tight line box (between the letters):
#   a ring around it, or the padded removal area, reaches past a gray highlight band into
#   the white around it;
# * in the cleaning area (paint_area: the removal rectangle, reaching further below the
#   line, where a spell checker draws its red wavy underline) every pixel that differs from
#   the ground is taken for ink (letters, their pale anti-aliased rims, underlines), except
#   where it lies on a long straight run of one colour across or along the line: that is
#   the white beyond a bubble's edge or the edge itself, which must keep its place;
# * ink is set to the ground colour, two pixels wider (not into the kept runs).
#
# A line not set on one plain colour (a caption over a photo) gets a soft blur of the
# picture with its letters taken out (smudge_line).
PAINT_MIN_SHARE = 0.4      # share of the line box that must be its ground colour
PAINT_SAME = 60            # sum of the three channel differences still counted as the same colour
PAINT_INK = 30             # sum of channel differences from the ground that counts as ink
PAINT_STRONG = 90          # ... and as the letters' own colour (not a pale rim) when sampling it
LINE_MIN_CONTRAST = 2.0    # line_colour: white on an orange band (2.3:1) stays white, as the source has it
PAINT_GROW = 2             # ink widened by this many pixels
PAINT_BELOW = 0.45         # the cleaning area reaches this many line heights below the line
RUN_SAME = 12              # channel-sum difference within one straight run
# 扫描页的行（行上标着 scan_line，core/pdf_vector/runner.py 的 scan_page）：纸面有噪点，一条直线上的颜色前后差得多，
# 按 RUN_SAME 认不出字下面的横线、表格线，会被当成字涂掉；清理范围也不往下多伸（扫描件上没有拼写检查的波浪线，
# 往下伸只会擦掉紧贴着的下划线、表格线）。字色取字的笔画中心：扫描时边缘模糊，最常见的颜色比原来的字浅一截。
RUN_SAME_SCAN = 45


def _pixels(image: Image.Image) -> list:
    return list(image.get_flattened_data() if hasattr(image, "get_flattened_data")  # pyright: ignore[reportArgumentType]
                else image.getdata())


def _diff(p, q) -> int:
    return abs(p[0] - q[0]) + abs(p[1] - q[1]) + abs(p[2] - q[2])


def line_ground(rgb: Image.Image, box) -> tuple[tuple[int, int, int], float] | None:
    """(colour, share): the commonest colour inside one line's tight box (display px), and
    the share of the box within PAINT_SAME of it."""
    b = clamp_box(box, rgb)
    if b[2] <= b[0] or b[3] <= b[1]:
        return None
    px = _pixels(rgb.crop(b))
    buckets: dict = {}
    for p in px:
        buckets.setdefault((p[0] // 8, p[1] // 8, p[2] // 8), []).append(p)
    top = max(buckets.values(), key=len)
    colour = tuple(sorted(q[i] for q in top)[len(top) // 2] for i in range(3))
    same = sum(1 for p in px if _diff(p, colour) <= PAINT_SAME)
    return colour, same / len(px)


def line_backdrop(rgb: Image.Image, box) -> tuple[tuple[int, int, int], bool] | None:
    """(ground, plain): the colour a line sits on, and whether that is one plain colour
    (line_ground).  On a busy backdrop (a caption over a photo) the ground is the median
    colour of the line box, which is what its letters stand out from."""
    found = line_ground(rgb, box)
    if found is None:
        return None
    if found[1] >= PAINT_MIN_SHARE:
        return found[0], True
    b = clamp_box(box, rgb)
    px = _pixels(rgb.crop(b))
    return tuple(sorted(p[i] for p in px)[len(px) // 2] for i in range(3)), False


# 扫描页（core/pdf_vector/runner.py 的 scan_page）上压在照片、印章、手写上的行不盖底色，保留原文列入复核：盖了
# 会把印章、照片涂掉一块。看的是要涂的那块（redaction_rect：行框沿行外扩 0.12、横向外扩 0.28 个行高）：取底色
# （行框里最多的颜色）和字色，每个像素看它离「底色到字色」这条线多远（字边缘的过渡色都在线上）。
# * 离得远的是第三种颜色（红章、蓝色手写、彩色照片），占到 BUSY_FOREIGN_SHARE，或者长行上只压了一角、但块头够
#   BUSY_FOREIGN_SPOT 个「行高见方」，就算不干净。色带、色框的边进了要涂的范围也算：扫描件上的边是斜的、有噪点，
#   涂的时候留不住（mend_line 认不出它是一条直线），会涂出一块缺口；
# * 落在线中段的过渡色（灰度照片、浓淡不一的手写）占到 BUSY_MID_SHARE 也算：印刷字只有字边一圈是过渡色；
# * 行框里底色占不到 PAINT_MIN_SHARE 的（line_backdrop 不平的）当然也算。
# 实测（自造扫描页：黄灰纸面、噪点、轻微模糊和倾斜、JPEG；另一页是仓库公开样张转成的扫描页）：纸面上、浅色框里
# 的正文行第三种颜色 0%、过渡色 8–16%；紧贴色带边的标题约 10%；压着红章的行 6% 以上，印章只压住长行一角时
# 约 0.24 个行高见方；照片上的说明 20%，蓝笔划过的行 35%。
BUSY_FOREIGN_DIST = 45.0    # RGB distance from the ground-to-ink line counted as a third colour
BUSY_FOREIGN_SHARE = 0.03
BUSY_MID_SHARE = 0.3
BUSY_FOREIGN_SPOT = 0.15    # ... or this many line-height squares of it on a long line
BUSY_SAMPLE = 40000         # pixels looked at per line at most (sampled evenly beyond that)


def busy_ground(rgb: Image.Image, box, rot: int = 0) -> bool:
    """A scan line (display px, ``rot`` its display rotation) not set on clean paper: see BUSY_FOREIGN_DIST."""
    foreign, mid = busy_shares(rgb, box, rot)
    return foreign >= BUSY_FOREIGN_SHARE or mid >= BUSY_MID_SHARE


def busy_shares(rgb: Image.Image, box, rot: int = 0) -> tuple[float, float]:
    """(third-colour share, mid-tone share) of the area painted for a scan line; (1, 1) off plain ground."""
    found = line_backdrop(rgb, box)
    if found is None:
        return 0.0, 0.0
    ground, plain = found
    if not plain:
        return 1.0, 1.0
    x0, y0, x1, y1 = map(float, box)
    thick = (y1 - y0) if rot % 180 == 0 else (x1 - x0)
    pa, pc = max(2.0, thick * 0.12), max(2.0, thick * 0.28)     # 与 redaction_rect 的 OCR 行一样
    pad = (pa, pc) if rot % 180 == 0 else (pc, pa)
    area = clamp_box((x0 - pad[0], y0 - pad[1], x1 + pad[0], y1 + pad[1]), rgb)
    if area[2] <= area[0] or area[3] <= area[1]:
        return 0.0, 0.0
    crop = rgb.crop(area)
    k = 1.0
    if crop.width * crop.height > BUSY_SAMPLE:
        k = (BUSY_SAMPLE / (crop.width * crop.height)) ** 0.5
        crop = crop.resize((max(1, round(crop.width * k)), max(1, round(crop.height * k))), Image.Resampling.NEAREST)
    ink = tuple(255.0 * v for v in text_colour(rgb, [box], ground, scan=True))
    d = [ink[i] - ground[i] for i in range(3)]
    span = sum(v * v for v in d) or 1.0
    px = _pixels(crop)
    tone = []           # 0 底色或字色（及字边过渡色），1 过渡色中段，2 第三种颜色
    for p in px:
        v = (p[0] - ground[0], p[1] - ground[1], p[2] - ground[2])
        # 比取到的字色更深的笔画中心也在这条线上（往外延长），不算第三种颜色
        t = max(0.0, (v[0] * d[0] + v[1] * d[1] + v[2] * d[2]) / span)
        off = ((v[0] - t * d[0]) ** 2 + (v[1] - t * d[1]) ** 2 + (v[2] - t * d[2]) ** 2) ** 0.5
        tone.append(2 if off > BUSY_FOREIGN_DIST else (1 if 0.25 < t < 0.75 else 0))
    foreign, mid = tone.count(2), tone.count(1)
    # 长行上压着一小块印章：按整行算占比很小，按块头算（行高见方的 BUSY_FOREIGN_SPOT）也算不干净
    if foreign >= BUSY_FOREIGN_SPOT * (thick * k) ** 2:
        return 1.0, mid / len(px)
    return foreign / len(px), mid / len(px)


def _long_runs(px: list, w: int, h: int, across: int, along: int, same: int = RUN_SAME) -> list[bool]:
    """Pixels on a straight run of one colour (within ``same``) at least ``along`` long in a row or
    ``across`` long in a column."""
    keep = [False] * (w * h)

    def mark(indices: list[int], need: int) -> None:
        start = 0
        n = len(indices)
        for i in range(1, n + 1):
            if i == n or _diff(px[indices[i]], px[indices[start]]) > same:
                if i - start >= need:
                    for k in indices[start:i]:
                        keep[k] = True
                start = i

    for y in range(h):
        mark(list(range(y * w, y * w + w)), along)
    for x in range(w):
        mark(list(range(x, w * h, w)), across)
    return keep


def split_ink(crop: Image.Image, ground, thick: float, same: int = RUN_SAME) -> tuple[list[bool], list[bool]]:
    """(ink, kept) for the pixels of ``crop``: ink differs from ``ground``; kept lies on a
    long straight run of another colour (the white beyond a band, the band's edge)."""
    w, h = crop.size
    px = _pixels(crop)
    runs = _long_runs(px, w, h, across=max(4, round(1.2 * thick)), along=max(6, round(1.6 * thick)), same=same)
    kept = [runs[i] and _diff(p, ground) > PAINT_INK for i, p in enumerate(px)]
    ink = [not kept[i] and _diff(p, ground) > PAINT_INK for i, p in enumerate(px)]
    return ink, kept


def text_colour(rgb: Image.Image, boxes, ground, scan: bool = False, min_contrast: float = 3.0) -> tuple[float, float, float]:
    """The letters' colour over the line ``boxes`` (display px) on ``ground``: the commonest
    colour well apart from the ground, leaving out long runs (the white beyond a band that
    a box reaches into).  Lower than ``min_contrast`` against the ground: black or white.  ``scan``: the
    letters' cores (the quarter of the ink furthest from the ground; a scan blurs their edges)."""
    picked: list = []
    for box in boxes:
        b = clamp_box(box, rgb)
        if b[2] <= b[0] or b[3] <= b[1]:
            continue
        crop = rgb.crop(b)
        thick = b[3] - b[1]
        ink, _kept = split_ink(crop, ground, thick, RUN_SAME_SCAN if scan else RUN_SAME)
        px = _pixels(crop)
        picked += [p for i, p in enumerate(px) if ink[i] and _diff(p, ground) > PAINT_STRONG]
    colour = (0.0, 0.0, 0.0)
    if picked and scan:
        core = sorted(picked, key=lambda p: _diff(p, ground))[-max(1, len(picked) // 4):]
        colour = tuple(sorted(q[i] for q in core)[len(core) // 2] / 255.0 for i in range(3))
    elif picked:
        buckets: dict = {}
        for p in picked:
            buckets.setdefault((p[0] // 32, p[1] // 32, p[2] // 32), []).append(p)
        # strongest bucket; ties go to the colour furthest from the ground
        top = max(buckets.values(), key=lambda v: (len(v), _diff(v[0], ground)))
        colour = tuple(sorted(q[i] for q in top)[len(top) // 2] / 255.0 for i in range(3))
    if _contrast(colour, tuple(v / 255.0 for v in ground)) < min_contrast:
        light = _luminance(tuple(v / 255.0 for v in ground)) > 0.4
        colour = (0.0, 0.0, 0.0) if light else (1.0, 1.0, 1.0)
    return colour


def _luminance(c) -> float:
    def lin(v):
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2])


def _contrast(a, b) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def paint_area(row, box, page, dpi):
    """(display px) where a screenshot line is cleaned: the removal rectangle, reaching
    PAINT_BELOW line heights below the line (a spell checker's wavy underline)."""
    disp = list(redaction_rect(dict(row, display_box=box), page, dpi)[0])
    rot = int(row.get("display_rotation", 0)) % 360
    x0, y0, x1, y1 = map(float, box)
    if rot == 0 and not row.get("scan_line"):
        disp[3] = max(disp[3], y1 + PAINT_BELOW * (y1 - y0))
    return tuple(disp)


def mend_line(rgb: Image.Image, area, ground, thick: float, same: int = RUN_SAME) -> Image.Image | None:
    """The ``area`` (display px) of ``rgb`` with its ink set to ``ground`` (split_ink);
    None when nothing there is ink."""
    from PIL import ImageChops, ImageFilter

    crop = rgb.crop(area)
    ink, kept = split_ink(crop, ground, thick, same)
    if not any(ink):
        return None
    mask = Image.new("L", crop.size)
    mask.putdata([255 if v else 0 for v in ink])
    mask = mask.filter(ImageFilter.MaxFilter(2 * PAINT_GROW + 1))
    keep = Image.new("L", crop.size)
    keep.putdata([255 if v else 0 for v in kept])
    mask = ImageChops.subtract(mask, keep)
    crop.paste(tuple(int(v) for v in ground), mask=mask)
    return crop


def smudge_line(rgb: Image.Image, area, ground, thick: float) -> Image.Image | None:
    """A caption over a photo: the letters can't be put back to a plain colour, so the
    ``area`` gets a soft blur of the picture with the letters taken out (set to the
    median ``ground`` first).  The photo keeps its tones; the source text goes."""
    from PIL import ImageFilter

    letters = mend_line(rgb, area, ground, thick)
    if letters is None:
        return None
    radius = max(2.0, 0.35 * min(letters.size))
    return letters.filter(ImageFilter.GaussianBlur(radius))


def raster_patches(rgb: Image.Image, rows, page, dpi) -> list[tuple[object, bytes]]:
    """(page rect, PNG) for every line of the OCR ``rows``: the picture there with the
    letters taken out (mend_line on one plain colour, smudge_line over a photo)."""
    import io

    out = []
    for r in rows:
        if r.get("origin") == "native":
            continue
        for lb in r.get("line_boxes") or [r["display_box"]]:
            found = line_backdrop(rgb, lb)
            if found is None:
                continue
            ground, plain = found
            rot = int(r.get("display_rotation", 0))
            thick = (lb[3] - lb[1]) if rot % 180 == 0 else (lb[2] - lb[0])
            disp = clamp_box(paint_area(r, lb, page, dpi), rgb)
            if disp[2] <= disp[0] or disp[3] <= disp[1]:
                continue
            mended = (mend_line(rgb, disp, ground, thick, RUN_SAME_SCAN if r.get("scan_line") else RUN_SAME)
                      if plain else smudge_line(rgb, disp, ground, thick))
            if mended is None:
                continue
            buf = io.BytesIO()
            mended.save(buf, format="PNG")
            out.append((display_pt_to_page(px_to_display_pt(disp, dpi), page), buf.getvalue()))
    return out


def _passes(rects):
    """Split rectangles into groups whose members do not overlap.

    MuPDF judges "covered" against the first redaction that touches a path,
    so a glyph straddling a neighbour's rectangle survives when overlapping
    redactions are applied together.  Non-overlapping passes avoid that.
    """
    groups: list[list] = []
    for r in rects:
        for g in groups:
            if not any(r.intersects(o) for o in g):
                g.append(r)
                break
        else:
            groups.append([r])
    return groups


# MuPDF drops a glyph once a text redaction covers more than a tenth of the glyph's
# box (the font's ascender to descender, the same box as the text layer's line box);
# measured on PyMuPDF 1.28: 1.4 pt of a 13.7 pt box goes, 1.35 pt stays.
_GLYPH_TOUCH = 0.1


def _clear_of_kept_text(disp, lb, rot, kept, dpi):
    """``disp`` (display px) pulled back off kept text lines it reaches into.

    MuPDF drops every glyph a text redaction touches, so on tightly stacked lines
    (or a label set right against a type code) the full line box of a replaced
    row also took letters of the line above or beside it: 「500门」 under
    「5*TN3000」 left only 「5」「0」 of the code.

    Across the line the rectangle stops at the kept line's box.  Fonts with tall
    boxes (Arial Unicode on macOS) make neighbouring boxes overlap far into each
    other; then it may reach just under a tenth into the kept box (_GLYPH_TOUCH),
    which MuPDF lets stand.  Either way a quarter of the row's own box stays
    covered, which still takes every glyph of its own; only when the lines overlap
    even more does it fall back to the middle of its own line."""
    x0, y0, x1, y1 = disp
    eps = 0.3 * dpi / 72.0
    horizontal = rot % 180 == 0
    # cross axis: across the line; along axis: the reading direction
    c0, c1 = (lb[1], lb[3]) if horizontal else (lb[0], lb[2])
    a0, a1 = (lb[0], lb[2]) if horizontal else (lb[1], lb[3])
    core0, core1 = c0 + 0.3 * (c1 - c0), c1 - 0.3 * (c1 - c0)
    ends0, ends1 = a0 + 0.15 * (c1 - c0), a1 - 0.15 * (c1 - c0)
    lo_c, hi_c = (y0, y1) if horizontal else (x0, x1)
    lo_a, hi_a = (x0, x1) if horizontal else (y0, y1)
    clear = [lo_c, hi_c]      # off the kept boxes altogether
    near = [lo_c, hi_c]       # just under a tenth into them
    for k in kept:
        if k[0] >= x1 or k[2] <= x0 or k[1] >= y1 or k[3] <= y0:
            continue
        k_c0, k_c1 = (k[1], k[3]) if horizontal else (k[0], k[2])
        k_a0, k_a1 = (k[0], k[2]) if horizontal else (k[1], k[3])
        mid = (k_c0 + k_c1) / 2
        reach = 0.8 * _GLYPH_TOUCH * (k_c1 - k_c0)
        if mid < core0:          # a line on one side across the reading direction
            clear[0], near[0] = max(clear[0], k_c1 + eps), max(near[0], k_c1 - reach)
        elif mid > core1:
            clear[1], near[1] = min(clear[1], k_c0 - eps), min(near[1], k_c0 + reach)
        elif (k_a0 + k_a1) / 2 < (a0 + a1) / 2:   # on the same line, before or after it
            lo_a = max(lo_a, min(k_a1 + eps, ends0))
        else:
            hi_a = min(hi_a, max(k_a0 - eps, ends1))
    for lo, hi in (clear, near):
        if min(hi, c1) - max(lo, c0) >= 0.25 * (c1 - c0):
            lo_c, hi_c = lo, hi
            break
    else:
        lo_c, hi_c = max(lo_c, min(near[0], core0)), min(hi_c, max(near[1], core1))
    return (lo_a, lo_c, hi_a, hi_c) if horizontal else (lo_c, lo_a, hi_c, hi_a)


def _kept_native(rows, removed_ids) -> list:
    """Display boxes of the text-layer lines that stay on the page."""
    return [b for r in rows if r.get("origin") == "native" and r["id"] not in removed_ids
            for b in (r.get("line_boxes") or [r["display_box"]])]


def apply_removal(page, rows, dpi, protect=None, kept_text=None, paint_raster=False):
    """Remove the rows' source text.  ``kept_text`` are the display boxes of text
    lines that stay; native redactions are kept off them (_clear_of_kept_text).
    ``paint_raster``: also take the OCR rows' letters out of the picture (text inside a
    raster image, see raster_patches), after every redaction pass, which would otherwise
    take the mended pieces away again."""
    patches = raster_patches(render(page, dpi), rows, page, dpi) if paint_raster else []
    native, outline = [], []
    for r in rows:
        rot = int(r.get("display_rotation", 0))
        for lb in r.get("line_boxes") or [r["display_box"]]:
            disp, rect = redaction_rect(dict(r, display_box=lb), page, dpi)
            if r.get("origin") == "native":
                if kept_text:
                    disp = _clear_of_kept_text(disp, lb, rot, kept_text, dpi)
                    rect = display_pt_to_page(px_to_display_pt(disp, dpi), page)
                native.append(rect)
            else:
                outline.append(rect)
    if native or outline:
        keep_text_when_redacting(page)
    for g in _passes(native):
        for rect in g:
            page.add_redact_annot(rect, fill=False)
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                              text=fitz.PDF_REDACT_TEXT_REMOVE)
    for g in _passes(outline):
        for rect in g:
            page.add_redact_annot(rect, fill=False)
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                              graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                              text=fitz.PDF_REDACT_TEXT_NONE)
    if outline:
        extra = straddlers(page, rows, dpi, protect or [])
        for g in _passes(extra):
            for rect in g:
                page.add_redact_annot(rect, fill=False)
            page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                                  graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                                  text=fitz.PDF_REDACT_TEXT_NONE)
    for rect, png in patches:
        page.insert_image(rect, stream=png, overlay=True)


def straddlers(page, rows, dpi, protect):
    """Glyph pieces sticking out of a removed line (OCR box cut a letter).

    A remaining path qualifies when it is glyph-sized, at least half of it lies
    inside a removed row's rectangle, and it touches no kept text row.
    """
    k = 72.0 / dpi
    zones, prot = [], []
    for r in rows:
        if r.get("origin") == "native":
            continue
        rot = int(r.get("display_rotation", 0))
        for lb in r.get("line_boxes") or [r["display_box"]]:
            thick = (lb[3] - lb[1]) if rot % 180 == 0 else (lb[2] - lb[0])
            zones.append((redaction_rect(dict(r, display_box=lb), page, dpi)[1], thick * k))
    for b in protect:
        prot.append(display_pt_to_page(px_to_display_pt(b, dpi), page))
    out = []
    for d in page.get_drawings():
        pr = d["rect"]
        if pr.width < 0.2 or pr.height < 0.2:
            continue  # hairlines: never guess, they may be drawing lines
        for z, th in zones:
            if not pr.intersects(z) or z.contains(pr):
                continue
            if max(pr.width, pr.height) > 1.6 * th:
                continue
            inter = (pr & z)
            area = max(pr.width * pr.height, 1e-6)
            if inter.width * inter.height / area < 0.5:
                continue
            if any(pr.intersects(q) for q in prot):
                continue
            out.append(fitz.Rect(pr.x0 - 0.3, pr.y0 - 0.3, pr.x1 + 0.3, pr.y1 + 0.3))
            break
    return out


def path_sigs(page, keep=None):
    from collections import Counter
    sigs, rects = Counter(), {}
    for d in page.get_drawings():
        r = d["rect"]
        key = (d.get("type"), tuple(round(v, 1) for v in (r.x0, r.y0, r.x1, r.y1)),
               tuple(round(c, 2) for c in (d.get("color") or ())), tuple(round(c, 2) for c in (d.get("fill") or ())),
               round(float(d.get("width") or 0), 2), len(d["items"]))
        sigs[key] += 1
        rects[key] = r
        if keep is not None:
            keep.setdefault(key, d)
    return sigs, rects


def _draw_items(page, d, items) -> None:
    sh = page.new_shape()
    for it in items:
        if it[0] == "l":
            sh.draw_line(it[1], it[2])
        elif it[0] == "c":
            sh.draw_bezier(it[1], it[2], it[3], it[4])
        elif it[0] == "re":
            sh.draw_rect(it[1])
        elif it[0] == "qu":
            sh.draw_quad(it[1])
    cap = d.get("lineCap")
    if isinstance(cap, (tuple, list)):
        cap = max(cap) if cap else 0
    sh.finish(color=d.get("color"), fill=d.get("fill"), width=float(d.get("width") or 0),
              dashes=d.get("dashes") or None, even_odd=bool(d.get("even_odd")),
              closePath=bool(d.get("closePath")), lineCap=int(cap or 0), lineJoin=int(d.get("lineJoin") or 0),
              fill_opacity=d.get("fill_opacity") if d.get("fill_opacity") is not None else 1,
              stroke_opacity=d.get("stroke_opacity") if d.get("stroke_opacity") is not None else 1)
    sh.commit(overlay=True)


def _item_geom(it):
    if it[0] == "re":
        r = it[1]
        pts = [r.tl, r.br]
    elif it[0] == "qu":
        q = it[1]
        pts = [q.ul, q.ur, q.ll, q.lr]
    else:
        pts = [p for p in it[1:] if isinstance(p, fitz.Point)]
    xs, ys = [p.x for p in pts], [p.y for p in pts]
    mid = fitz.Point((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
    return mid, math.hypot(max(xs) - min(xs), max(ys) - min(ys))


def removal_zones(rows, page, dpi):
    """Removal rectangles (page pt, small tolerance) with their text height."""
    out = []
    k = 72.0 / dpi
    for r in rows:
        rot = int(r.get("display_rotation", 0))
        for lb in r.get("line_boxes") or [r["display_box"]]:
            a = redaction_rect(dict(r, display_box=lb), page, dpi)[1]
            thick = ((lb[3] - lb[1]) if rot % 180 == 0 else (lb[2] - lb[0])) * k
            out.append((r["id"], fitz.Rect(a.x0 - 0.5, a.y0 - 0.5, a.x1 + 0.5, a.y1 + 0.5), thick))
    return out


def replay_non_glyph(page, src_sigs, src_draw, rows, dpi) -> list:
    """Put back long strokes that sat inside a removed text line.

    MuPDF removes every sub-path lying inside a redaction rectangle, so an
    underline, a short frame edge or the end of a leader drawn in the same
    path as the label disappears with the letters.  Pieces outside the
    rectangles are never touched.  For every source path that is gone or
    changed, the pieces inside a removed line that are longer than a letter
    stroke (> 1.6 x text height) are redrawn with the original geometry and
    style; letter strokes stay deleted.
    """
    zones = removal_zones(rows, page, dpi)
    removed = src_sigs[0] - path_sigs(page)[0]
    done = []
    for key in removed:
        d = src_draw[key]
        keep = []
        for it in d["items"]:
            mid, length = _item_geom(it)
            if any(z.contains(mid) and length > 1.6 * th for _, z, th in zones):
                keep.append(it)
        if keep:
            _draw_items(page, d, keep)
            done.append({"rect": [round(v, 1) for v in d["rect"]], "items_kept": len(keep),
                         "items_total": len(d["items"])})
    return done


def is_column_aligned(row, rows):
    """Left-anchored when another line starts at the same position (lists, notes)."""
    rot = int(row.get("display_rotation", 0))
    s, _, c, t = slot_geometry(row["display_box"], rot)
    for o in rows:
        if o is row or int(o.get("display_rotation", 0)) != rot:
            continue
        s2, _, c2, t2 = slot_geometry(o["display_box"], rot)
        if abs(s - s2) <= max(3, 0.3 * t) and 0 < abs(c - c2) <= 6 * max(t, t2):
            return True
    return False


def row_em(row, dpi) -> float:
    if row.get("font_size_pt"):
        return float(row["font_size_pt"])
    rot = int(row.get("display_rotation", 0))
    k = dpi / 72.0
    ws = row.get("words") or []
    # per-word estimates: brackets and stray symbols make line boxes too tall
    ems = [em_from_box(w["text"], ((w["box"][3] - w["box"][1]) if rot % 180 == 0 else (w["box"][2] - w["box"][0])) / k)
           for w in ws if sum(c.isalnum() for c in w["text"]) >= 3 and not any(c in "()[]{}|/" for c in w["text"])]
    if ems:
        return statistics.median(ems)
    thick = statistics.median(slot_geometry(b, rot)[3] for b in (row.get("line_boxes") or [row["display_box"]]))
    return em_from_box(row.get("source_text", ""), thick / k)


def smooth_em(rows, dpi):
    """Lines of one text block share a size: snap outliers to their siblings."""
    for r in rows:
        r["_em0"] = row_em(r, dpi)
    for r in rows:
        rot = int(r.get("display_rotation", 0))
        s, _, c, t = slot_geometry(r["display_box"], rot)
        sib = [r["_em0"]]
        for o in rows:
            if o is r or int(o.get("display_rotation", 0)) != rot or o.get("origin") != r.get("origin"):
                continue
            s2, _, c2, t2 = slot_geometry(o["display_box"], rot)
            if abs(s - s2) <= max(4, 0.5 * t) and abs(c - c2) <= 5 * max(t, t2) and 0.6 <= o["_em0"] / r["_em0"] <= 1.6:
                sib.append(o["_em0"])
        med = statistics.median(sib)
        # a size read from the text layer is exact: a 12 pt heading above 9.5 pt body
        # text stays 12 pt (反馈 #36, RFQ 「1. Rated data」 came out body-sized)
        exact = bool(r.get("font_size_pt"))
        r["_em"] = med if not exact and len(sib) >= 3 and abs(r["_em0"] - med) > 0.1 * med else r["_em0"]


def _fit_ladder(fit: FitSettings) -> tuple[list[float], list[float]]:
    """Overall scales tried in the row's own line(s), then when wrapping into blank
    lines below -- CAD's rule (core.cad_layout.fit_translated_texts): full size if
    it fits, else the default scale, then 0.1 a step down to the minimum; only a
    row that does not fit even at the minimum wraps, at the largest scale it can."""
    tiers = fit.tiers()
    return [1.0] + [t for t in tiers if t < 1.0 - 1e-9], tiers


def _band_below(box, union, rot, off, thick_scale=1.0):
    """A line slot ``off`` px below ``box`` (against the up vector), as long as the
    whole block ``union`` along the reading direction, ``thick_scale`` times as thick."""
    (ux, uy) = adv_up(rot)[1]
    x0, y0, x1, y1 = box
    if rot % 180 == 0:
        x0, x1 = union[0], union[2]
        mid, half = (y0 + y1) / 2, (y1 - y0) * thick_scale / 2
        y0, y1 = mid - half, mid + half
    else:
        y0, y1 = union[1], union[3]
        mid, half = (x0 + x1) / 2, (x1 - x0) * thick_scale / 2
        x0, x1 = mid - half, mid + half
    return (x0 - ux * off, y0 - uy * off, x1 - ux * off, y1 - uy * off)


def _column_end_along(geo, rot, lines, all_rows, row) -> float | None:
    """How far a paragraph's lines may run (px): to half a line height short of the next column on the right, when
    at least two of its lines end at the same place (a filled column) and the source page has another column
    to its right, or else to the paragraph's own right edge on a single-column page; None for ragged lines.
    Horizontal text only."""
    ends = [s + ln for s, ln, _c, _t in geo]
    end = max(ends)
    thick = statistics.median(t for _s, _l, _c, t in geo)
    if sum(1 for e in ends if e >= end - 0.6 * thick) < 2:
        return None
    # another column: at least three lines further right start at the same place (anywhere on the page,
    # so the last paragraph of the left column stops at the gutter too when the right column ended higher)
    starts = sorted(box[0] for other in all_rows
                    if other is not row and int(other.get("display_rotation", 0)) == 0
                    for box in (other.get("line_boxes") or [other["display_box"]]) if box[0] >= end + 0.5 * thick)
    columns = [start for start in starts if sum(1 for x in starts if abs(x - start) <= 0.5 * thick) >= 3]
    # up to half a line height short of the next column (a table's ruled cells stop the growth sooner anyway)
    if columns:
        return max(end, min(columns) - 0.5 * thick)
    # 单栏页也停在这一栏的右边：幻灯片上一段排满的字，右边空白一直到右上角的日期，整页墨迹框管不住，
    # 译文一行写到页边（rtcm-bee 第 2 页，12-07）；多出来的字往下换行
    return end


def layout_row(
    row,
    layout,
    page,
    dpi,
    all_rows,
    fit: FitSettings | None = None,
    *,
    overflow_policy: str = "write_translation",
    page_rows=None,
    cap: float | None = None,
):
    """``cap``: largest scale this row may take (同一列统一字号, core.pdf_vector.column_uniform)."""
    fit = (fit or DEFAULT_FIT_SETTINGS_ZH).normalized()
    layout.owner = row["id"]
    font = row["_font"].font
    rot = int(row.get("display_rotation", 0))
    text = row["translation"].strip()
    if row.get("_slots"):
        # 句中公式：译文里照抄的公式块换成一个占位字，宽度按原文那一块算（core.pdf_vector.inline_math）
        from .inline_math import SlotFont

        text = row["_slotted"]
        font = SlotFont(font, row["_slots"], row["_base"], row.get("_em"))
    lines = row.get("line_boxes") or [row["display_box"]]
    if rot == 0 and row.get("run_in_after") and len(lines) > 1:
        lines = close_run_in_gap(row, lines, layout)
    geo = [slot_geometry(b, rot) for b in lines]
    thick_px = statistics.median(g[3] for g in geo)
    k = dpi / 72.0
    target = row["_base"]
    slot_tokens = {}
    if row.get("_slots"):
        from .inline_math import SLOT_TOKEN_RE

        slot_tokens = {"token_re": SLOT_TOKEN_RE}
    multi = len(lines) > 1
    if multi:
        anchor_left = row.get("line_align") != "centre"
    elif is_column_aligned(row, all_rows):
        anchor_left = True
    else:
        # centred only when the text sits midway between two bounding inks
        # (table cell, framed title); free-standing labels keep their start.
        s0, ln0, _, t0 = geo[0]
        lim = max(ln0 * 3, t0 * 40)
        f = layout.extend(lines[0], rot, True, limit_px=lim)
        b = layout.extend(lines[0], rot, False, limit_px=lim)
        bounded = f < lim - 1 and b < lim - 1
        anchor_left = not (bounded and abs(f - b) <= 0.25 * max(f, b) + t0)
    column_end = _column_end_along(geo, rot, lines, page_rows or all_rows, row) if multi and rot == 0 else None

    def room(fwd, s, ln, t):
        """A paragraph set in a column (several lines end at the same place) grows only to that end:
        past it lie the gutter and the next column, blank once their text is erased.  README 样本论文
        第 1 页（2026-12-03）摘要一行译文一直写进右栏。"""
        if column_end is None:
            return fwd
        return max(0.0, min(fwd, column_end - (s + ln) + 0.3 * t))

    # available length per slot (px), extended into verified blank space
    slots = []
    for b, (s, ln, c, t) in zip(lines, geo):
        fwd = room(layout.extend(b, rot, True, limit_px=max(ln * 2.5, t * 30)), s, ln, t)
        back = 0.0 if anchor_left else layout.extend(b, rot, False, limit_px=max(ln * 1.0, t * 10))
        slots.append({"box": b, "start": s, "len": ln, "center": c, "fwd": fwd, "back": back})
    # verified blank lines below the last line take the wrapped rest (one-line labels
    # and paragraphs alike), at the source line pitch, closer when the text is smaller
    union = (min(b[0] for b in lines), min(b[1] for b in lines), max(b[2] for b in lines), max(b[3] for b in lines))
    centres = [g[2] for g in geo]
    pitch = abs(centres[-1] - centres[0]) / (len(centres) - 1) if multi else thick_px * 1.25
    pitch = max(pitch, thick_px * 1.1)
    extra_cache: dict[float, list] = {}

    def extra_lines(height_scale):
        if height_scale not in extra_cache:
            extra = []
            # a paragraph may grow by as many lines as it has (at least two)
            limit = min(MAX_EXTRA_LINES, max(2, len(lines))) if multi else LABEL_EXTRA_LINES
            for n in range(1, limit + 1):
                nb = _band_below(lines[-1], union, rot, pitch * height_scale * n, height_scale)
                if not layout.blank(nb):
                    break
                s0, ln, c0, t0 = slot_geometry(nb, rot)
                # each new line may grow only into blank space of its own
                fwd = room(layout.extend(nb, rot, True, limit_px=max(ln * 2.5, t0 * 30)), s0, ln, t0)
                back = 0.0 if anchor_left else layout.extend(nb, rot, False, limit_px=max(ln * 1.0, t0 * 10))
                extra.append({"box": nb, "start": s0, "len": ln, "center": c0, "fwd": fwd, "back": back})
            extra_cache[height_scale] = extra
        return extra_cache[height_scale]

    def try_fit(fs, squeeze, use_extra, height_scale=1.0):
        used = slots + extra_lines(height_scale) if use_extra else list(slots)
        widths = [(s["len"] + s["fwd"] + s["back"]) / k for s in used]
        out = wrap(text, font, fs, widths, squeeze, **slot_tokens)
        return (out, used) if out else (None, None)

    sign = 1 if rot in (0, 270) else -1

    def inside(start, s, width_px):
        """``start`` moved just enough to keep the line inside its verified blank band."""
        lo = s["start"] - sign * s["back"]
        hi = s["start"] + sign * (s["len"] + s["fwd"])
        if sign > 0:
            return max(min(start, hi - width_px), lo)
        return min(max(start, hi + width_px), lo)

    def place(fs, squeeze, res, used):
        widths = [font.text_length(line, fontsize=fs) * squeeze * k for line in res]
        shift = 0.0
        if not anchor_left:
            # a centred stack moves as one block: the line that must move furthest to
            # stay in its band takes the others along, so wrapped lines share one axis
            for line_w, s in zip(widths, used):
                start = s["start"] + sign * s["len"] / 2 - sign * line_w / 2
                d = inside(start, s, line_w) - start
                if abs(d) > abs(shift):
                    shift = d
        out = []
        for i, line in enumerate(res):
            s = used[i]
            width_px = widths[i]
            if anchor_left:
                start = s["start"]
            else:
                centre = s["start"] + sign * s["len"] / 2
                start = inside(centre - sign * width_px / 2 + shift, s, width_px)
            centre_x = s["center"]
            if multi and not anchor_left and len(res) < len(slots):
                # centred stack that now needs fewer lines: keep it centred on the block
                cs = [q["center"] for q in slots]
                step = (cs[-1] - cs[0]) / (len(cs) - 1)
                centre_x = (cs[0] + cs[-1]) / 2 + (i - (len(res) - 1) / 2) * step
            out.append((line, start, centre_x))
        return out

    def collides(fs, squeeze, placements):
        for line, start, centre in placements:
            r = line_rect(font, line, fs, rot, start, centre, dpi, squeeze)
            if any(not (r[2] <= a or r[0] >= c or r[3] <= b or r[1] >= d) for a, b, c, d in layout.occupied):
                return True
        return False

    one_line, wrapped = _fit_ladder(fit)
    if cap is not None:
        from .column_uniform import capped_ladder

        one_line, wrapped = capped_ladder((one_line, wrapped), cap)
    stages = [(False, one_line, None)]
    if extra_lines(1.0) or extra_lines(scale_parts(wrapped[-1])[0]):
        stages.append((True, wrapped, "wrapped_into_blank"))
    chosen = None
    for use_extra, scales, label in stages:
        for scale in scales:
            height_scale, squeeze = scale_parts(scale)
            fs = target * height_scale
            if fs < layout.min_font:
                break
            res, used = try_fit(fs, squeeze, use_extra, height_scale)
            if res:
                pl = place(fs, squeeze, res, used)
                if not collides(fs, squeeze, pl):
                    chosen = (scale, fs, squeeze, pl, label or ("fit" if scale >= 1.0 else "shrunk"))
                    break
        if chosen:
            break
    if chosen is None and overflow_policy == "write_translation":
        # The user chose translation-first.  At this point every verified blank
        # slot has been exhausted, so forcing the text into the original first
        # slot is deliberate: the translation must remain searchable and visible
        # even when it overlaps nearby drawing content.  The result is marked
        # ``overflow`` and the review UI calls out the location.
        height_scale, squeeze = scale_parts(fit.min_scale)
        fs = max(layout.min_font, target * height_scale)
        slot = slots[0]
        chosen = (
            fit.min_scale,
            fs,
            squeeze,
            [(text, slot["start"], slot["center"])],
            "overflow",
        )
    if chosen is None:
        return None, "no_fit"
    scale, fs, squeeze, placements, how = chosen
    return {"fontsize": fs, "scale": scale, "squeeze": squeeze, "lines": placements, "how": how,
            "target": target, "anchor_left": anchor_left}, None


def row_base_size(row) -> float:
    """The 100 % size of a row's translation (pt): the source size.  Chinese, Japanese
    or Korean written over an ALL-CAPS Latin label (drawings) is a little smaller, so
    the glyphs stand as tall as the source capitals.  Over ordinary mixed-case text
    it keeps the source size, as Chinese documents set it next to Latin text: at
    0.82 the translated lines of a table came out clearly smaller than the numbers
    and codes kept in the source font next to them (反馈 #36, RFQ「一行大一行小」)."""
    em = row["_em"]
    if not has_cjk(row.get("translation", "")) or has_cjk(row.get("source_text", "")):
        return em
    letters = [c for c in row.get("source_text", "") if c.isalpha()]
    caps = bool(letters) and all(not c.islower() for c in letters)
    return 0.86 * em if caps else em


def pick_fonts(rows, fonts: FontSet) -> dict[str, str]:
    """Choose each row's font; rows nothing can show are returned as skipped."""
    skipped = {}
    for r in rows:
        text = r["translation"].strip()
        if r.get("_slots"):
            from .inline_math import SLOT_RE

            text = SLOT_RE.sub("", r["_slotted"]).strip() or text
        if needs_shaping(text):
            skipped[r["id"]] = "unsupported_script"
            continue
        native = r.get("origin") == "native"
        choice = fonts.pick(text, bold=native and looks_bold(r.get("font", ""), r.get("font_flags", 0)),
                            serif=native and looks_serif(r.get("font", ""), r.get("font_flags", 0)))
        if choice is None:
            skipped[r["id"]] = "font_missing_glyph"
            continue
        r["_font"] = choice
    return skipped


def run(source: Path, manifest: Path, output: Path, preview: Path, report: Path, font_path: Path | None = None,
        trial_preview: Path | None = None, *, fonts: FontSet | None = None, fit: FitSettings | None = None,
        overflow_policy: str = "write_translation", paint_raster: bool = False, keep_busy: bool = False) -> dict:
    """Write the manifest's translations into ``output``.  ``fonts`` picks the font of
    each line (``font_path`` forces one font for all); ``fit`` is the shrink ladder
    (default: the Chinese one, full size first).  ``paint_raster``: the page is a picture
    (a screenshot); the source lines are covered with their ground colour (apply_removal).  ``keep_busy``
    (a scan page): picture lines on a busy ground (busy_ground) keep their source, reported as
    ``busy_background``, instead of being smudged."""
    fonts = fonts or FontSet(forced=font_path)
    fit = (fit or DEFAULT_FIT_SETTINGS_ZH).normalized()
    data = read_json(manifest)
    dpi = float(data.get("dpi", 200))
    rows = data["rows"]
    cand = [r for r in rows if r.get("decision") == "write" and str(r.get("translation", "")).strip()
            and r.get("translation", "").strip() != r.get("source_text", "").strip()]
    cand_ids = {r["id"] for r in cand}
    skipped = {}
    for r in rows:
        if r["id"] not in cand_ids:
            skipped[r["id"]] = r.get("decision_reason") or r.get("decision") or "not_write"
    # 句中公式照原文贴过去的，不用译文字体写，也就不要求译文字体有「◦」「∈」这些字
    _inline_slots(source, cand)
    # a line no installed font can show (or that needs shaping) keeps its source
    no_font = pick_fonts(cand, fonts)
    skipped.update(no_font)
    cand = [r for r in cand if r["id"] not in no_font]
    cand_ids = {r["id"] for r in cand}

    src_doc = fitz.open(source)
    src_page = src_doc[0]
    src_rgb = render(src_page, dpi)
    src_gray = src_rgb.convert("L")
    if keep_busy:
        # 用户在「复核译文」里自己填了译文的行照写
        busy = {r["id"] for r in cand if r.get("origin") != "native" and r.get("translation_source") != "manual"
                and any(busy_ground(src_rgb, b, int(r.get("display_rotation", 0)))
                        for b in (r.get("line_boxes") or [r["display_box"]]))}
        skipped.update({rid: "busy_background" for rid in busy})
        cand = [r for r in cand if r["id"] not in busy]
        cand_ids = {r["id"] for r in cand}
    for r in cand:
        if paint_raster and r.get("origin") != "native":
            boxes = r.get("line_boxes") or [r["display_box"]]
            found = line_backdrop(src_rgb, boxes[0])
            if found is not None:
                r["_color"] = r.get("color") or text_colour(src_rgb, boxes, found[0], scan=bool(r.get("scan_line")))
                continue
        r["_color"] = r.get("color") or line_colour(src_rgb, r)

    # 1) trial removal on a copy; repeat while a row would alter real graphics
    protect = [r["display_box"] for r in rows if r["id"] not in cand_ids and r.get("origin") == "ocr"]
    src_draw: dict = {}
    src_sigs = path_sigs(src_page, src_draw)
    active = list(cand)
    trial = fitz.open(source)
    tp = trial[0]
    active_ids = {r["id"] for r in active}
    apply_removal(tp, active, dpi, protect, kept_text=_kept_native(rows, active_ids), paint_raster=paint_raster)
    replay_non_glyph(tp, src_sigs, src_draw, active, dpi)
    trial_gray = render(tp, dpi).convert("L")
    if trial_preview:
        trial_gray.save(trial_preview)
    ok = []
    kept_lines = through_lines(src_page, dpi)
    for r in active:
        # 亮色字只在深色底上按亮墨迹算（深色标题栏里的白字）；白底上的黄字、青字
        # （CAD 常见）照常按深色墨迹算，否则整片白底都会被当成残留。
        # 墨迹按这一行原文所在的底色算：白纸上的黑字、深色标题栏里的白字、橙色色条上的白字
        # 都只数字本身，不把整条色带当成删不掉的字。
        boxes = r.get("line_boxes") or [r["display_box"]]
        si = ti = 0
        for b in boxes:
            own = line_backdrop(src_rgb, b) if paint_raster and r.get("origin") != "native" else None
            level = round(0.299 * own[0][0] + 0.587 * own[0][1] + 0.114 * own[0][2]) if own else None
            lo, hi, ground = text_ink_levels(src_gray, b, r["_color"], level)
            levels = (lo, hi)
            si += ink_count_beside_lines(src_gray, b, levels, kept_lines, ground)
            ti += ink_count_beside_lines(trial_gray, b, levels, kept_lines, ground)
        r["_residual"] = (ti / si) if si else 0.0
        if si and ti / si > RESIDUAL_LIMIT:
            skipped[r["id"]] = "source_not_removable"
        else:
            ok.append(r)
    trial.close()

    # 2) real removal for removable rows only, then render for blank-space checks
    doc = fitz.open(source)
    page = doc[0]
    n_draw_src = len(src_page.get_drawings())
    n_img_src = len(src_page.get_images(full=True))
    ok_ids = {r["id"] for r in ok}
    apply_removal(page, ok, dpi, protect + [r["display_box"] for r in cand if r["id"] not in ok_ids],
                  kept_text=_kept_native(rows, ok_ids), paint_raster=paint_raster)
    replayed = replay_non_glyph(page, src_sigs, src_draw, ok, dpi)
    _clear_formula_rules(page, ok)
    n_restored = len(replayed)
    after_gray = render(page, dpi).convert("L")
    restore_watermarks(page, src_page)  # 量完空白处再补：译文照样写在水印上
    bounds = content_box(src_gray, pad_px=2 * dpi / 72.0,
                         rows=[b for r in rows for b in (r.get("line_boxes") or [r["display_box"]])])

    def new_layout() -> Layout:
        lay = Layout(after_gray, dpi, bounds=bounds)
        lay.min_font = MIN_FONT_PT / float(data.get("user_unit", 1.0))
        lay.reserved = [(r["id"], tuple(b)) for r in ok for b in (r.get("line_boxes") or [r["display_box"]])]
        return lay

    layout = new_layout()
    smooth_em(ok, dpi)
    for r in ok:
        r["_base"] = row_base_size(r)
    # big text first so titles keep their size when space is contested
    order = after_heads(sorted(ok, key=lambda r: -max(slot_geometry(b, int(r.get("display_rotation", 0)))[3]
                                                      for b in (r.get("line_boxes") or [r["display_box"]]))))
    caps: dict[str, float] = {}
    uniform_columns: list[dict] = []
    from . import column_uniform

    if column_uniform.groups(ok):
        # 同一列统一字号：先照常排一遍（不写），同一列的行统一用列里最小的比例再排
        caps, uniform_columns = column_uniform.caps(
            ok, _dry_plans(order, new_layout(), page, dpi, cand, fit, overflow_policy, rows))
    formulas = _inline_formulas(src_doc, ok)
    from . import underline
    from .extract import rules as _extract_rules

    # 原文带下划线的行，译文挪到线上方
    underline_rules = _extract_rules(src_page, dpi)[1]
    inserted: set[str] = set()
    placed, failed = [], []
    for r in order:
        plan, why = layout_row(r, layout, page, dpi, cand, fit, overflow_policy=overflow_policy, page_rows=rows,
                               cap=caps.get(r["id"]))
        if plan is None:
            failed.append(r)
            skipped[r["id"]] = why
            continue
        choice = r["_font"]
        if choice.name not in inserted:
            page.insert_font(fontname=choice.name, fontfile=str(choice.path))
            inserted.add(choice.name)
        rot = int(r.get("display_rotation", 0))
        rects = []
        if underline_rules:
            plan["lines"] = underline.lift(r, plan["lines"], plan["fontsize"], underline_rules, dpi)
        for line, start, centre in plan["lines"]:
            if r.get("_slots") and formulas is not None:
                rects.append(_place_slotted_line(page, r, choice, line, plan, rot, start, centre, dpi, formulas))
                continue
            rects.append(place_line(page, choice.font, line, plan["fontsize"], rot, start, centre, dpi, r["_color"],
                                    fontname=choice.name, squeeze=plan["squeeze"]))
        layout.occupied.extend(rects)
        for b in (r.get("line_boxes") or [r["display_box"]]):
            layout.written_at[tuple(b)] = rects
        r["_plan"] = plan
        r["_rects"] = rects
        placed.append(r)

    # removed rows that could not be laid out would lose their text: restore by
    # rebuilding without them (never leave a hole)
    if failed:
        doc.close()
        if formulas is not None:
            formulas.close()
        keep_ids = {r["id"] for r in placed}
        return run_restricted(source, manifest, output, preview, report, keep_ids, skipped, data, fonts, fit,
                              overflow_policy, paint_raster, keep_busy)

    written: dict[str, tuple[object, set[str]]] = {}
    for r in placed:
        if r.get("_slots"):
            written.setdefault(r["_font"].name, (r["_font"].font, set()))[1].update(
                _drawn(r, "".join(_unslot(r, ln[0], keep_slots=False) for ln in r["_plan"]["lines"])))
            r["_plan"]["lines"] = [(_unslot(r, ln[0]), *ln[1:]) for ln in r["_plan"]["lines"]]
            continue
        written.setdefault(r["_font"].name, (r["_font"].font, set()))[1].update(
            _drawn(r, "".join(ln[0] for ln in r["_plan"]["lines"])))
    set_to_unicode(doc, page, written)
    doc.subset_fonts()
    output.parent.mkdir(parents=True, exist_ok=True)
    if doc.xref_get_key(doc.pdf_catalog(), "OCProperties")[0] != "null":
        restore_layers(doc)  # 贴公式时又拷进来的图层
    doc.save(output, garbage=3, deflate=True)
    if formulas is not None:
        formulas.close()
    n_draw_out = len(page.get_drawings())
    doc.close()
    chk = fitz.open(output)
    render(chk[0], dpi).save(preview)
    out_info = {"rect": list(chk[0].rect), "rotation": chk[0].rotation, "images": len(chk[0].get_images(full=True))}
    chk.close()
    rep = {
        "source": str(source), "source_sha256": sha256(source), "manifest": str(manifest), "output": str(output),
        "output_sha256": sha256(output), "dpi": dpi,
        "metrics": {
            "rows_total": len(rows), "candidates": len(cand), "written": len(placed),
            "skipped": len(skipped), "drawings_source": n_draw_src, "drawings_output": n_draw_out,
            "images_source": n_img_src, "images_output": out_info["images"], "paths_restored": n_restored,
            "fit_modes": _count(p["_plan"]["how"] for p in placed),
            "overflow_written": sum(1 for p in placed if p["_plan"]["how"] == "overflow"),
            "font_ratio_median": statistics.median(p["_plan"]["fontsize"] / p["_plan"]["target"] for p in placed) if placed else None,
            "scale_median": statistics.median(p["_plan"]["scale"] for p in placed) if placed else None,
            "fonts": sorted({p["_font"].path.name for p in placed}),
        },
        "page": out_info,
        "written": [{"id": r["id"], "source_text": r["source_text"], "translation": r["translation"],
                     "translation_source": r.get("translation_source"), "decision_reason": r.get("decision_reason"),
                     "fontsize": round(r["_plan"]["fontsize"], 2),
                     "target_fontsize": round(r["_plan"]["target"], 2), "fit": r["_plan"]["how"],
                     "scale": r["_plan"]["scale"], "width_factor": round(r["_plan"]["squeeze"], 3),
                     "font": r["_font"].path.name,
                     "anchor_left": r["_plan"]["anchor_left"], "lines": [ln[0] for ln in r["_plan"]["lines"]],
                     "residual_ink": round(r["_residual"], 3), "color": [round(c, 3) for c in r["_color"]],
                     "display_box": r["display_box"], "line_boxes": r.get("line_boxes"),
                     "written_rects_px": [[round(v, 1) for v in x] for x in r["_rects"]],
                     "display_rotation": r.get("display_rotation", 0), "origin": r.get("origin")} for r in placed],
        "skipped": [{"id": k, "reason": v} for k, v in skipped.items()],
        "replayed_paths": replayed,
        "paint_raster": bool(paint_raster),
    }
    # 统一了几列、各缩到多少（scale 和 written[].scale 同一种比例）
    rep["metrics"]["column_uniform"] = {"columns": len(uniform_columns),
                                        "rows_lowered": sum(c["lowered"] for c in uniform_columns),
                                        "scales": [c["scale"] for c in uniform_columns]}
    write_json(report, rep)
    return rep


def _dry_plans(order, layout, page, dpi, cand, fit, overflow_policy, rows) -> dict:
    """Lay every row out without writing anything (run's loop, rectangles from line_rect): row id -> plan."""
    plans = {}
    for r in order:
        plan, _why = layout_row(r, layout, page, dpi, cand, fit, overflow_policy=overflow_policy, page_rows=rows)
        if plan is None:
            continue
        rot = int(r.get("display_rotation", 0))
        font = r["_font"].font
        if r.get("_slots"):
            from .inline_math import SlotFont

            font = SlotFont(font, r["_slots"], r["_base"], r.get("_em"))
        rects = [line_rect(font, line, plan["fontsize"], rot, start, centre, dpi, plan["squeeze"])
                 for line, start, centre in plan["lines"]]
        layout.occupied.extend(rects)
        for b in (r.get("line_boxes") or [r["display_box"]]):
            layout.written_at[tuple(b)] = rects
        plans[r["id"]] = plan
    return plans


def _inline_slots(source, rows) -> None:
    """句中公式（core.pdf_vector.inline_math）：找出每行译文里照抄的公式块，记在行上（_slotted、_slots）。
    页面转过的不做。"""
    from .inline_math import with_slots

    if not any(r.get("math_atoms") for r in rows):
        return
    with fitz.open(source) as doc:
        if doc[0].rotation:
            return
    for r in rows:
        atoms = r.get("math_atoms")
        if not atoms or int(r.get("display_rotation", 0)) != 0:
            continue
        slotted, slots = with_slots(r["translation"].strip(), atoms)
        if slots:
            r["_slotted"], r["_slots"] = slotted, slots


def _inline_formulas(src_doc, rows):
    """只留这些行的公式块的原文页副本（贴公式用）；没有就是 None。"""
    from .inline_math import formula_source

    used = [atom for r in rows for atom in (r.get("_slots") or {}).values()]
    return formula_source(src_doc, used) if used else None


def _clear_formula_rules(page, rows) -> None:
    """贴过去的公式块里的横线（「∆T」上的横线、小分数线）跟着公式块走：原处的删掉，不然留在译文上面。"""
    rules = [fitz.Rect(rule) for r in rows for atom in (r.get("_slots") or {}).values() for rule in atom.get("rules", ())]
    if not rules:
        return
    keep_text_when_redacting(page)
    for rule in rules:
        page.add_redact_annot(rule + (-0.5, -0.8, 0.5, 0.8), fill=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                          text=fitz.PDF_REDACT_TEXT_NONE)


def _place_slotted_line(page, r, choice, line, plan, rot, start, centre, dpi, formulas):
    """横排一行，公式块贴原文那一块（inline_math.draw_line）；返回这一行的范围（显示像素）。"""
    from .inline_math import SlotFont, draw_line

    fs, squeeze = plan["fontsize"], plan["squeeze"]
    font = SlotFont(choice.font, r["_slots"], r["_base"], r.get("_em"))
    _, _, bx, by = _baseline(line, fs, rot, start, centre, dpi)
    point = display_point_to_page(fitz.Point(bx, by), page)
    draw_line(page, choice.name, font, line, fs, point, r["_color"], squeeze, formulas)
    return line_rect(font, line, fs, rot, start, centre, dpi, squeeze)


def _drawn(r, text: str) -> str:
    """真正写进页面的字：字体里没有的上标是用普通数字写的（fonts.text_runs）。"""
    return "".join(part for part, _size, _rise in text_runs(r["_font"].font, text))


def _unslot(r, line: str, keep_slots: bool = True) -> str:
    """占位字换回公式块的原文（报告里看的）；``keep_slots=False`` 时直接去掉（不是用译文字体写的）。"""
    for ch, atom in r["_slots"].items():
        line = line.replace(ch, atom["text"] if keep_slots else "")
    return line


def run_restricted(source, manifest, output, preview, report, keep_ids, skipped, data, fonts, fit,
                   overflow_policy="write_translation", paint_raster=False, keep_busy=False):
    rows = data["rows"]
    for r in rows:
        if r.get("decision") == "write" and r["id"] not in keep_ids:
            r["decision"] = "keep_source"
            r["decision_reason"] = skipped.get(r["id"], "layout_failed")
        # working values of the first attempt (fonts, plans) are not part of the manifest
        for key in [key for key in r if key.startswith("_")]:
            del r[key]
    tmp = Path(report).with_name(Path(report).stem + "_restricted_manifest.json")
    write_json(tmp, data)
    rep = run(source, tmp, output, preview, report, fonts=fonts, fit=fit, overflow_policy=overflow_policy,
              paint_raster=paint_raster, keep_busy=keep_busy)
    return rep


def _count(it):
    out = {}
    for x in it:
        out[x] = out.get(x, 0) + 1
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--preview", type=Path, required=True)
    ap.add_argument("--report", type=Path, required=True)
    ap.add_argument("--font", type=Path, required=True)
    ap.add_argument("--trial-preview", type=Path)
    a = ap.parse_args()
    for p in (a.source, a.manifest, a.font):
        if not p.exists():
            raise SystemExit(f"missing: {p}")
    if a.output.resolve() == a.source.resolve():
        raise SystemExit("refusing to overwrite the source PDF")
    rep = run(a.source, a.manifest, a.output, a.preview, a.report, a.font, a.trial_preview)
    print({k: rep["metrics"][k] for k in rep["metrics"]})


if __name__ == "__main__":
    main()
