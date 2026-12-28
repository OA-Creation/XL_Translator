"""Read a drawing's outline lettering with the PP-OCR models (core.ppocr_engine).

The page raster is cut into overlapping tiles for detection only (small
lettering needs full resolution); boxes cut by a tile edge are joined across
tiles, and every line is then read once from the whole page.  Upright lines
are read as they are; a tall box is read three ways -- turned either way
(text written bottom-to-top or top-to-bottom) and as a column of upright
characters -- and the best-scored reading wins.

The rows have the same shape as Tesseract's (``extract.ocr_rows``): text,
display box, reading direction, per-word boxes and scores.  Chinese and
Japanese characters are one "word" each, with ``sp`` marking a space before a
word, so lines split at a table rule keep their original spacing.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable

import numpy as np

from core.formats.pdf.ppocr_engine import PPOCR, _cv2, crop_quad, logical_order

from .common import join_words

TILE, STEP = 1024, 832
TALL = 1.5            # height / width from which a box is read as turned or as a column
_CJK = re.compile(r"[぀-ヿ㐀-鿿豈-﫿가-힯]")


def _norm(text: str) -> str:
    # full-width Latin letters, digits and signs as their ASCII forms; CJK punctuation kept
    out = []
    for ch in text:
        if "！" <= ch <= "～" and ch not in "，：；（）！？":
            ch = unicodedata.normalize("NFKC", ch)
        out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


class _Box:
    __slots__ = ("x0", "y0", "x1", "y1", "quad", "score", "clipped", "tall")

    def __init__(self, quad: np.ndarray, score: float, clipped: bool):
        self.quad = quad
        self.x0, self.y0 = float(quad[:, 0].min()), float(quad[:, 1].min())
        self.x1, self.y1 = float(quad[:, 0].max()), float(quad[:, 1].max())
        self.score = score
        self.clipped = clipped
        w = max(np.linalg.norm(quad[0] - quad[1]), 1.0)
        h = max(np.linalg.norm(quad[0] - quad[3]), 1.0)
        self.tall = h / w >= TALL

    @property
    def area(self) -> float:
        return max(1.0, (self.x1 - self.x0) * (self.y1 - self.y0))

    def inter(self, o: _Box) -> float:
        ix = max(0.0, min(self.x1, o.x1) - max(self.x0, o.x0))
        iy = max(0.0, min(self.y1, o.y1) - max(self.y0, o.y0))
        return ix * iy

    def cross_overlap(self, o: _Box) -> float:
        """Overlap across the reading direction, as a share of the thinner box."""
        if self.tall:
            lo, hi = max(self.x0, o.x0), min(self.x1, o.x1)
            thin = min(self.x1 - self.x0, o.x1 - o.x0)
        else:
            lo, hi = max(self.y0, o.y0), min(self.y1, o.y1)
            thin = min(self.y1 - self.y0, o.y1 - o.y0)
        return max(0.0, hi - lo) / max(thin, 1.0)


def _union(a: _Box, b: _Box) -> _Box:
    x0, y0, x1, y1 = min(a.x0, b.x0), min(a.y0, b.y0), max(a.x1, b.x1), max(a.y1, b.y1)
    quad = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], np.float32)
    u = _Box(quad, max(a.score, b.score), a.clipped and b.clipped)
    u.tall = a.tall
    return u


def merge_tiles(boxes: list[_Box]) -> list[_Box]:
    """One box per text line.  Boxes of the same reading direction are joined when
    they are the same line seen by two tiles (they mostly overlap), or pieces of a
    line cut by a tile edge (one of them touches the edge and they share the line's
    height)."""
    parent = list(range(len(boxes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    G = 256
    grid: dict[tuple[int, int], list[int]] = {}
    for i, b in enumerate(boxes):
        for gx in range(int(b.x0) // G, int(b.x1) // G + 1):
            for gy in range(int(b.y0) // G, int(b.y1) // G + 1):
                grid.setdefault((gx, gy), []).append(i)
    seen: set[tuple[int, int]] = set()
    for members in grid.values():
        for n, i in enumerate(members):
            for j in members[n + 1:]:
                if (i, j) in seen:
                    continue
                seen.add((i, j))
                a, b = boxes[i], boxes[j]
                if a.tall != b.tall:
                    continue
                inter = a.inter(b)
                if inter <= 0:
                    continue
                same = inter >= 0.7 * min(a.area, b.area)
                cut = (a.clipped or b.clipped) and a.cross_overlap(b) >= 0.6
                if same or cut:
                    parent[find(i)] = find(j)
    groups: dict[int, list[_Box]] = {}
    for i, b in enumerate(boxes):
        groups.setdefault(find(i), []).append(b)
    out = []
    for members in groups.values():
        box = members[0]
        for other in members[1:]:
            box = _union(box, other)
        out.append(box)
    return out


def _column_strip(crop: np.ndarray) -> np.ndarray:
    """A column of upright characters laid out side by side as one line."""
    h, w = crop.shape
    n = max(1, int(round(h / max(w, 1))))
    step = h / n
    cells = [crop[int(i * step):int((i + 1) * step), :] for i in range(n)]
    side = max(c.shape[0] for c in cells)
    cells = [np.pad(c, ((0, side - c.shape[0]), (0, 0)), constant_values=255) for c in cells]
    return np.concatenate(cells, axis=1)


def _words(read, box: _Box, mode: str, crop_len: float, cuts: tuple[float, ...] = ()) -> list[dict]:
    """Per-word boxes in page px from the character positions of one reading.

    ``cuts`` are positions along the crop where a rule crosses the line: the
    character after one starts a new word marked ``cut`` (two cells read as one
    line, often without a space between them)."""
    words: list[dict] = []
    cur: dict | None = None
    space = False
    prev_mid = None
    for ch, p, a, b in read.chars:
        if ch.isspace():
            space = True
            cur = None
            continue
        mid = (a + b) / 2
        cut = prev_mid is not None and any(prev_mid < c < mid for c in cuts)
        prev_mid = mid
        cjk = bool(_CJK.match(ch))
        if cur is None or cjk or cur["cjk"] or cut:
            cur = {"text": ch, "probs": [p], "a": a, "b": b, "cjk": cjk, "sp": space and bool(words), "cut": cut}
            words.append(cur)
        else:
            cur["text"] += ch
            cur["probs"].append(p)
            cur["b"] = b
        space = False
    # hatching or ticks read onto the end of a word ('Caniveau////') become a word of their own
    split = []
    for w in words:
        m = re.search(r"[/|\\]{2,}$", w["text"]) if not w["cjk"] else None
        if m and m.start() > 0:
            k = m.start()
            span = (w["b"] - w["a"]) / max(1, len(w["text"]))
            head = {**w, "text": w["text"][:k], "probs": w["probs"][:k], "b": w["a"] + span * k}
            tail = {**w, "text": w["text"][k:], "probs": w["probs"][k:], "a": w["a"] + span * k, "sp": False}
            split += [head, tail]
        else:
            split.append(w)
    words = split
    out = []
    for w in words:
        a, b = max(0.0, w["a"]), min(crop_len, w["b"])
        if mode == "h":
            bx = [box.x0 + a, box.y0, box.x0 + b, box.y1]
        elif mode == "up":       # bottom-to-top: reading starts at the bottom
            bx = [box.x0, box.y1 - b, box.x1, box.y1 - a]
        elif mode == "down":     # top-to-bottom, glyphs turned clockwise
            bx = [box.x0, box.y0 + a, box.x1, box.y0 + b]
        else:                    # column of upright characters: the strip is cells side by side
            cell = box.x1 - box.x0
            bx = [box.x0, box.y0 + a / max(cell, 1) * cell, box.x1, box.y0 + b / max(cell, 1) * cell]
        out.append({"text": _norm(w["text"]), "score": min(w["probs"]), "box": [round(v, 1) for v in bx],
                    "sp": w["sp"], **({"cut": True} if w.get("cut") else {})})
    return [w for w in out if w["text"]]


INK = 160             # gray level counted as lettering ink when tightening boxes


LIGHT_CONTRAST = 60    # gray levels light lettering must stand above its ground
WALL_CONTRAST = 35     # gray levels between a wall and the dark ground it stands on
WALL_MAX = 0.3         # on a dark ground a wall is at most this share of the line's thickness wide
LIGHT_MIN_SHARE = 0.02  # ... and the least of the box it covers


class _LightInk:
    """The page as one box of light lettering on a dark ground sees it: the ground (and anything
    darker) comes out white, the letters dark; ``g`` stays the page as it is.
    Indexed like the page itself; only the part asked for is worked out."""

    def __init__(self, g: np.ndarray, ground: float, light: float):
        self.g, self.ground, self.light, self.shape = g, ground, light, g.shape

    def __getitem__(self, key) -> np.ndarray:
        apart = (self.g[key].astype(np.float32) - self.ground) / (self.light - self.ground)
        return 255 - np.clip(apart * 255, 0, 255).astype(np.uint8)


def _inked(g: np.ndarray, box: _Box) -> np.ndarray | _LightInk:
    """The page to measure ``box`` on: ``g``, or for light lettering on a dark ground ``_LightInk``.

    Everything measured after the reading (rules through a line, tight boxes) takes dark pixels
    for ink.  On a title band or a dark photo that is the ground: it looked like one table wall
    after another, and a line read whole was cut into single letters."""
    part = g[int(max(0, box.y0)):int(box.y1 + 1), int(max(0, box.x0)):int(box.x1 + 1)]
    if part.size == 0:
        return g
    ground = float(np.median(part))
    if ground >= INK:
        return g
    # heavy dark lettering can fill more than half of its box: the margin tells the ground from the ink
    m = max(1, min(part.shape) // 14)
    edge = np.ones(part.shape, bool)
    edge[m:-m, m:-m] = False
    if abs(float(np.median(part[edge])) - ground) > LIGHT_CONTRAST:
        return g
    lighter = int(np.count_nonzero(part > ground + LIGHT_CONTRAST))
    # dark letters stand free inside the box; a shadow or a rule runs on past its edge
    _n, patch = _cv2().connectedComponents((part < ground - LIGHT_CONTRAST).astype(np.uint8))
    darker = int(np.count_nonzero(~np.isin(patch, patch[edge]) & (patch > 0)))
    if lighter < LIGHT_MIN_SHARE * part.size or lighter <= darker:
        return g
    return _LightInk(g, ground, float(np.median(part[part > ground + LIGHT_CONTRAST])))


def _ink(g: np.ndarray | _LightInk, box: _Box, thick: float, vertical: bool, level: int = INK) -> np.ndarray:
    """Ink mask of the box region without the lines running through it.

    A detection box is about a third of a character larger than the letters on
    every side; the tight box comes from the ink.  Strokes longer than a
    character -- rules, dimension and leader lines crossing the label -- are
    taken out first so they do not stretch it.
    """
    cv2 = _cv2()
    x0, y0 = int(max(0, box.x0)), int(max(0, box.y0))
    x1, y1 = int(min(g.shape[1], box.x1 + 1)), int(min(g.shape[0], box.y1 + 1))
    mask = (g[y0:y1, x0:x1] < level).astype(np.uint8)
    if mask.size == 0:
        return mask
    em = thick / 1.35                     # detection boxes are ~1.35 character heights thick
    along, across = max(3, int(1.6 * em)), max(3, int(1.15 * em))
    kh, kv = (across, along) if vertical else (along, across)
    long_h = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1, kh), np.uint8))
    long_v = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((kv, 1), np.uint8))
    return mask & ~(long_h | long_v) & 1


def _grow(proj: np.ndarray, lo: int, hi: int, gap_lo: int, gap_hi: int | None = None) -> tuple[int, int]:
    """Widen [lo, hi) over ink that carries on with no blank run longer than ``gap_lo`` / ``gap_hi``."""
    if gap_hi is None:
        gap_hi = gap_lo
    n = len(proj)
    lo, hi = max(0, min(n, lo)), max(0, min(n, hi))
    i, blank = lo - 1, 0
    while i >= 0 and blank <= gap_lo:
        if proj[i]:
            lo, blank = i, 0
        else:
            blank += 1
        i -= 1
    i, blank = hi, 0
    while i < n and blank <= gap_hi:
        if proj[i]:
            hi, blank = i + 1, 0
        else:
            blank += 1
        i += 1
    return lo, hi


def _ink_proj(g: np.ndarray | _LightInk, box: _Box, vertical: bool) -> tuple[np.ndarray, int] | None:
    """1-D ink projection along ``box``'s reading axis and its pixel origin, or ``None`` if blank."""
    thick = (box.x1 - box.x0) if vertical else (box.y1 - box.y0)
    origin = int(max(0, box.y0 if vertical else box.x0))
    for level in _INK_LEVELS:
        mask = _ink(g, box, thick, vertical, level)
        if mask.any():
            proj = np.asarray(mask.any(axis=1) if vertical else mask.any(axis=0))
            return proj, origin
    return None


def _max_blank_run(span: np.ndarray) -> int:
    """Longest contiguous run of blank (False/0) pixels inside a 1-D ink projection slice."""
    if span.size == 0:
        return 0
    ink = np.flatnonzero(span)
    if ink.size == 0:
        return int(span.size)
    edges = np.concatenate(([-1], ink, [span.size]))
    return int(np.diff(edges).max() - 1)


def _ink_runs(span: np.ndarray) -> int:
    """Number of separate contiguous ink runs inside a 1-D ink projection slice."""
    if span.size == 0:
        return 0
    arr = span.astype(np.bool_, copy=False)
    return int(arr[0]) + int(np.count_nonzero(arr[1:] & ~arr[:-1]))


# light grey lettering (annotations drawn in grey, ~160 on white) is ink too when
# black ink alone does not cover the letters that were read
_INK_LEVELS = (INK, 215)
# On RTL lines whose recogniser skips embedded digits/short units (e.g. Arabic "label: 12.3 unit"),
# untrimmed outer sides bridge ordinary word/colon spaces up to this factor of em.
RTL_GROW_GAP = 1.2


def _tighten(g: np.ndarray | _LightInk, box: _Box, words: list[dict], vertical: bool,
             *, grow_lo: float = 0.6, grow_hi: float = 0.6) -> list[float]:
    """Shrink the row box and the word boxes onto the letters; returns the row box.

    Along the line the box runs from the first to the last character read and on
    over ink that continues without a gap longer than ``grow_lo * em`` / ``grow_hi * em``
    (default 0.6 em so a mark set apart from the label and dropped by ``trim_marks``
    stays out of the box, and wider on untrimmed outer sides of RTL lines so unread
    digits/units stay inside).  When the ink found does not span the characters that
    were read (grey lettering, a label on a dark fill), the detection box stays as it is."""
    thick = (box.x1 - box.x0) if vertical else (box.y1 - box.y0)
    full = [round(v, 1) for v in (box.x0, box.y0, box.x1, box.y1)]
    if not words:
        return full
    ox, oy = int(max(0, box.x0)), int(max(0, box.y0))
    em = thick / 1.35
    a, b = (1, 3) if vertical else (0, 2)
    lo = int(min(w["box"][a] for w in words) - (oy if vertical else ox))
    hi = int(max(w["box"][b] for w in words) - (oy if vertical else ox)) + 1
    gap_lo = max(2, int(grow_lo * em))
    gap_hi = max(2, int(grow_hi * em))
    for level in _INK_LEVELS:
        mask = _ink(g, box, thick, vertical, level)
        if not mask.any():
            continue
        proj = mask.any(axis=1) if vertical else mask.any(axis=0)
        start, stop = _grow(proj, lo, hi, gap_lo, gap_hi)
        if vertical:
            mask[:start, :] = 0
            mask[stop:, :] = 0
        else:
            mask[:, :start] = 0
            mask[:, stop:] = 0
        if not mask.any():
            continue
        ys, xs = np.nonzero(mask)
        row = [float(xs.min() + ox), float(ys.min() + oy), float(xs.max() + 1 + ox), float(ys.max() + 1 + oy)]
        span = (row[3] - row[1]) if vertical else (row[2] - row[0])
        across = (row[2] - row[0]) if vertical else (row[3] - row[1])
        if span >= 0.6 * (hi - lo) and across >= 0.45 * em:
            break
    else:
        return full
    for w in words:
        wb = list(w["box"])
        if vertical:
            sub = mask[int(max(0, wb[1] - oy)):int(max(0, wb[3] - oy)), :]
            idx = np.nonzero(sub.any(axis=0))[0]
            wb[0], wb[2] = (float(idx.min() + ox), float(idx.max() + 1 + ox)) if idx.size else (row[0], row[2])
            wb[1], wb[3] = max(wb[1], row[1]), min(wb[3], row[3])
        else:
            sub = mask[:, int(max(0, wb[0] - ox)):int(max(0, wb[2] - ox))]
            idx = np.nonzero(sub.any(axis=1))[0]
            wb[1], wb[3] = (float(idx.min() + oy), float(idx.max() + 1 + oy)) if idx.size else (row[1], row[3])
            wb[0], wb[2] = max(wb[0], row[0]), min(wb[2], row[2])
        if wb[2] <= wb[0] or wb[3] <= wb[1]:
            continue                      # a word outside the ink keeps its reading box
        w["box"] = [round(v, 1) for v in wb]
    return [round(v, 1) for v in row]


# Small drawing marks next to a label that detection takes into the line: a circle
# read as 「。」/ o, a square as 口, a tick as 丨 or /, hatching as a run of slashes.
_MARKS = set("。○◯°·•口囗□△▽丨|/\\-—_~、,.oO")
_CJK_MARKS = set("。口囗丨、")     # real characters too: only dropped when set apart
_HATCH = re.compile(r"[/|\\]{2,}")


def _is_mark(w: dict) -> bool:
    return bool(w["text"]) and all(c in _MARKS for c in w["text"])


def trim_marks(words: list[dict]) -> list[dict]:
    """Drop marks at either end of a line: set apart by a space, hatching read as
    slashes, a Latin mark read with little certainty, or a 「。」 closing a short
    label (a sentence keeps its full stop)."""
    cjk = sum(1 for w in words for c in w["text"] if _CJK.match(c))

    def drop(w: dict, gap: bool) -> bool:
        if not _is_mark(w):
            return False
        if gap or _HATCH.fullmatch(w["text"]):
            return True
        if w["text"] == "。":
            return cjk < 8
        return w["text"] not in _CJK_MARKS and w["score"] < 0.6

    while len(words) > 1 and drop(words[-1], words[-1].get("sp", False)):
        words = words[:-1]
    while len(words) > 1 and drop(words[0], words[1].get("sp", False)):
        words = words[1:]
        words[0] = {**words[0], "sp": False}
    return words


# Two labels side by side (neighbouring table columns, a room name next to a code)
# can come out of detection as one line.  A blank this many characters long between
# two words, standing out from the line's other gaps, separates two labels.
SPLIT_GAP = 2.5          # in character heights
SPLIT_OUTLIER = 3.0      # times the line's typical gap (evenly spaced titles stay whole)


def _gap(a: dict, b: dict, mode: str) -> float:
    if mode == "h":
        return b["box"][0] - a["box"][2]
    if mode == "up":                      # reading from the bottom up
        return a["box"][1] - b["box"][3]
    return b["box"][1] - a["box"][3]


def _gap_bounds(a: dict, b: dict, mode: str) -> tuple[float, float]:
    if mode == "h":
        return a["box"][2], b["box"][0]
    if mode == "up":
        return b["box"][3], a["box"][1]
    return a["box"][3], b["box"][1]


def split_at_gaps(words: list[dict], mode: str, em: float,
                  ink_proj: tuple[np.ndarray, int] | None = None) -> list[list[dict]]:
    """Words of one read line, cut where a wide blank separates two labels.

    When ``ink_proj`` (1-D ink projection and origin along the reading axis) is
    provided, a gap between two recognised words is cut only if it truly holds a
    wide blank (> ``SPLIT_GAP * em``), not unread lettering ink skipped by OCR."""
    if mode == "col" or len(words) < 2:
        return [words]
    gaps = [_gap(a, b, mode) for a, b in zip(words, words[1:])]
    cuts = []
    for i, g in enumerate(gaps):
        if words[i + 1].get("cut"):
            cuts.append(i)
            continue
        others = sorted(x for j, x in enumerate(gaps) if j != i)
        typical = others[len(others) // 2] if others else 0.0
        if g > SPLIT_GAP * em and g > SPLIT_OUTLIER * max(typical, 0.25 * em):
            if ink_proj is not None:
                proj, origin = ink_proj
                s0, s1 = _gap_bounds(words[i], words[i + 1], mode)
                lo = max(0, min(len(proj), int(s0) - origin))
                hi = max(lo, min(len(proj), int(s1) - origin))
                span = proj[lo:hi]
                # Require multiple glyph runs (not a lone bullet/legend swatch) and no wide blank.
                if hi > lo and _ink_runs(span) >= 2 and _max_blank_run(span) <= SPLIT_GAP * em:
                    continue
            cuts.append(i)
    parts, start = [], 0
    for i in cuts:
        parts.append(words[start:i + 1])
        start = i + 1
    parts.append(words[start:])
    return [[{k: v for k, v in {**w, "sp": w["sp"] and n > 0}.items() if k != "cut"} for n, w in enumerate(part)]
            for part in parts]


def _part_box(b: _Box, part: list[dict], mode: str, em: float,
              *, keep_lo: bool = False, keep_hi: bool = False) -> _Box:
    """The detection box narrowed along the line to one part's characters."""
    pad = 0.4 * em
    if mode == "h":
        x0 = b.x0 if keep_lo else max(b.x0, min(w["box"][0] for w in part) - pad)
        x1 = b.x1 if keep_hi else min(b.x1, max(w["box"][2] for w in part) + pad)
        y0, y1 = b.y0, b.y1
    else:
        y0 = b.y0 if keep_lo else max(b.y0, min(w["box"][1] for w in part) - pad)
        y1 = b.y1 if keep_hi else min(b.y1, max(w["box"][3] for w in part) + pad)
        x0, x1 = b.x0, b.x1
    quad = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], np.float32)
    sub = _Box(quad, b.score, b.clipped)
    sub.tall = b.tall
    return sub


def _rules_across(g: np.ndarray | _LightInk, box: _Box, mode: str) -> tuple[float, ...]:
    """Positions along the crop where a straight stroke runs right across the line
    (a table wall between two cells).  Detection boxes leave a margin above and
    below the letters, so no glyph stroke spans one."""
    if mode == "col":
        return ()
    vertical = mode != "h"
    thick = (box.x1 - box.x0) if vertical else (box.y1 - box.y0)
    over = 0.1 * thick                 # table rows are often not much taller than their text
    if vertical:
        x0, x1 = int(max(0, box.x0 - over)), int(min(g.shape[1], box.x1 + over + 1))
        y0, y1 = int(max(0, box.y0)), int(min(g.shape[0], box.y1 + 1))
    else:
        x0, x1 = int(max(0, box.x0)), int(min(g.shape[1], box.x1 + 1))
        y0, y1 = int(max(0, box.y0 - over)), int(min(g.shape[0], box.y1 + over + 1))
    if y1 <= y0 or x1 <= x0:
        return ()
    if isinstance(g, _LightInk):
        part = g.g[y0:y1, x0:x1].astype(np.int16) - int(g.ground)
        level = np.percentile(part, 20, axis=1 if vertical else 0)   # along the line, letters left out
        out = max(2, int(0.1 * thick))
        found = []
        for side in (1, -1):                                    # lighter, then darker than the ground
            for run in _runs((side * part >= WALL_CONTRAST).astype(np.uint8), vertical):
                # a drawn line ends sharply on both sides; the shading of a photo does not
                # (looked for right beside it: the next line of a double border is not far)
                beside = [side * level[max(0, run[0] - out):run[0]], side * level[run[-1] + 1:run[-1] + 1 + out]]
                if len(run) <= WALL_MAX * thick and all(
                        n.size and side * np.median(level[run]) - n.min() >= WALL_CONTRAST for n in beside):
                    found.append(run)
        return _along(found, box, mode, x0, y0)
    mask = (g[y0:y1, x0:x1] < INK).astype(np.uint8)
    return _along(_runs(mask, vertical), box, mode, x0, y0)


def _runs(mask: np.ndarray, vertical: bool) -> list[np.ndarray]:
    """The strokes in ``mask`` that run right across the line: the pixels each takes along it."""
    span = mask.shape[1] if vertical else mask.shape[0]
    kernel = np.ones((1, max(3, int(0.9 * span))) if vertical else (max(3, int(0.9 * span)), 1), np.uint8)
    lines = _cv2().morphologyEx(mask, _cv2().MORPH_OPEN, kernel)
    idx = np.nonzero(lines.any(axis=1) if vertical else lines.any(axis=0))[0]
    return np.split(idx, np.nonzero(np.diff(idx) > 1)[0] + 1) if idx.size else []


def _along(runs: list[np.ndarray], box: _Box, mode: str, x0: int, y0: int) -> tuple[float, ...]:
    """The middle of each run as a position along the crop (the runs start at page ``x0``, ``y0``)."""
    pos = [float(r.mean()) + (x0 if mode == "h" else y0) for r in runs]
    if mode == "h":
        return tuple(x - box.x0 for x in pos)
    if mode == "up":
        return tuple(box.y1 - y for y in pos)
    return tuple(y - box.y0 for y in pos)


def _extended(g: np.ndarray | _LightInk, b: _Box, boxes: list[_Box]) -> _Box | None:
    """A horizontal box that detection ended inside the lettering ('Worksh' of
    'Workshop'): the box grown over the ink that runs on past its ends, up to the
    next detected box.  None when the lettering stops inside the box."""
    if b.tall:
        return None
    thick = b.y1 - b.y0
    em = thick / 1.35
    edge, reach = max(2, int(0.15 * em)), int(8 * em)
    y0, y1 = int(max(0, b.y0 + 0.2 * thick)), int(min(g.shape[0], b.y1 - 0.2 * thick + 1))
    lo, hi = int(max(0, b.x0 - reach)), int(min(g.shape[1], b.x1 + reach + 1))
    if y1 <= y0 or hi <= lo:
        return None
    probe = _Box(np.array([[lo, b.y0], [hi, b.y0], [hi, b.y1], [lo, b.y1]], np.float32), b.score, False)
    mask = _ink(g, probe, thick, False)
    mask = mask[int(y0 - max(0, b.y0)):int(y1 - max(0, b.y0)), :]
    proj = mask.any(axis=0) if mask.size else np.zeros(0, bool)
    if not proj.size:
        return None
    left, right = int(b.x0) - lo, int(b.x1) - lo
    # neighbours on the same line: the box never grows into another detected box
    for o in boxes:
        if o is b or o.tall or min(o.y1, b.y1) - max(o.y0, b.y0) < 0.5 * min(thick, o.y1 - o.y0):
            continue
        if o.x0 >= b.x1 - edge:
            proj[max(0, int(o.x0) - lo):] = False
        elif o.x1 <= b.x0 + edge:
            proj[:max(0, int(o.x1) - lo)] = False
    cut_right = proj[max(0, right - edge):right].any() and proj[right:right + edge].any()
    cut_left = proj[left:left + edge].any() and proj[max(0, left - edge):left].any()
    if not (cut_right or cut_left):
        return None
    start, stop = _grow(proj, left + edge if cut_left else left, right - edge if cut_right else right,
                        max(2, int(0.5 * em)))
    pad = 0.3 * em
    x0 = lo + start - pad if cut_left else b.x0
    x1 = lo + stop + pad if cut_right else b.x1
    if x1 - b.x1 < 0.3 * em and b.x0 - x0 < 0.3 * em:
        return None
    quad = np.array([[x0, b.y0], [x1, b.y0], [x1, b.y1], [x0, b.y1]], np.float32)
    grown = _Box(quad, b.score, b.clipped)
    grown.tall = False
    return grown


# Hatching and fill patterns read as a run of one or two letters ('mmmmmm', 'nnnn'):
# not lettering, so not listed for review either.
def _hatch_read(text: str) -> bool:
    letters = [c.casefold() for c in text if not c.isspace()]
    return (len(letters) >= 4 and all(c.isalpha() and not _CJK.match(c) for c in letters)
            and len(set(letters)) <= 2)


def ppocr_rows(gray, engine: PPOCR, progress: Callable[[int, int], None] | None = None,
               packs: tuple[str, ...] = (), own: str = "") -> list[dict]:
    """Rows of ``gray`` (PIL image, mode L); ``progress(done, total)`` follows the tiles.
    ``packs``: language packs that read every line again, ``own`` the one of the page's
    own language (``PPOCR.recognize``)."""
    g = np.asarray(gray, dtype=np.uint8)
    H, W = g.shape
    xs = list(range(0, max(1, W - (TILE - STEP)), STEP)) or [0]
    ys = list(range(0, max(1, H - (TILE - STEP)), STEP)) or [0]
    tiles = [(x, y) for y in ys for x in xs]
    total = len(tiles) + 1
    if progress:
        progress(0, total)
    boxes: list[_Box] = []
    for n, (x, y) in enumerate(tiles, 1):
        sub = g[y:y + TILE, x:x + TILE]
        th, tw = sub.shape
        for quad, score in engine.detect(sub):
            quad = quad + np.array([x, y], np.float32)
            m = 3
            clipped = ((quad[:, 0].min() <= x + m and x > 0) or (quad[:, 1].min() <= y + m and y > 0)
                       or (quad[:, 0].max() >= x + tw - 1 - m and x + tw < W)
                       or (quad[:, 1].max() >= y + th - 1 - m and y + th < H))
            boxes.append(_Box(quad, score, bool(clipped)))
        if progress:
            progress(n, total)
    boxes = merge_tiles(boxes)
    seen = [_inked(g, b) for b in boxes]
    # detection sometimes ends a box inside the lettering: the box grown over the ink
    # that runs on is read too, and its reading wins when it reads more ('Worksh')
    grown = {i: e for i, b in enumerate(boxes) if (e := _extended(seen[i], b, boxes)) is not None}
    crops, plan = [], []
    for i, b in enumerate(boxes):
        c = crop_quad(g, b.quad)
        if not b.tall:
            plan.append((i, "h", len(crops), c.shape[1]))
            crops.append(c)
            if i in grown:
                c = crop_quad(g, grown[i].quad)
                plan.append((i, "grown", len(crops), c.shape[1]))
                crops.append(c)
            continue
        plan.append((i, "up", len(crops), c.shape[0]))
        crops.append(np.ascontiguousarray(np.rot90(c, k=-1)))
        plan.append((i, "down", len(crops), c.shape[0]))
        crops.append(np.ascontiguousarray(np.rot90(c, k=1)))
        strip = _column_strip(c)
        plan.append((i, "col", len(crops), strip.shape[1]))
        crops.append(strip)
    reads = engine.recognize(crops, packs, own) if packs else engine.recognize(crops)
    best: dict[int, tuple] = {}
    longer: dict[int, tuple] = {}
    for i, mode, k, length in plan:
        r = reads[k]
        if not r.text.strip():
            continue
        if mode == "grown":
            longer[i] = (r, length)
            continue
        # upright columns are a Chinese / Japanese way of writing: Latin letters read
        # one under the other come out as confident junk ('MCF 1H' -> 'HFM')
        if mode == "col" and 2 * sum(1 for c in r.text if _CJK.match(c)) < len(r.text.replace(" ", "")):
            continue
        # a reading must have more than one character to beat another direction on score alone
        key = (r.score * min(1.0, 0.5 + 0.25 * len(r.text.strip())), r.score)
        if i not in best or key > best[i][0]:
            best[i] = (key, mode, r, length)
    for i, (r, length) in longer.items():
        if i in best and best[i][1] == "h":
            short = best[i][2]
            if len(r.text.strip()) > len(short.text.strip()) and r.score >= short.score - 0.05:
                best[i] = (best[i][0], "h", r, length)
                boxes[i] = grown[i]
    rows = []
    for i, (_key, mode, r, length) in best.items():
        b = boxes[i]
        raw_words = _words(r, b, mode, length, _rules_across(seen[i], b, mode))
        words = trim_marks(raw_words)
        if not words:
            continue
        em = ((b.y1 - b.y0) if mode == "h" else (b.x1 - b.x0)) / 1.35
        vertical = mode != "h"
        # Only RTL recognisers (e.g. Arabic) systematically skip embedded digits and short adjacent
        # tokens; keep non-RTL splitting and tightening identical so charts/bullets/vertical math stay exact.
        rtl_horiz = bool(r.rtl and not vertical)
        ink_proj = _ink_proj(seen[i], b, vertical) if rtl_horiz and len(words) >= 2 else None
        parts = split_at_gaps(words, mode, em, ink_proj=ink_proj)
        trimmed_start = rtl_horiz and (words[0]["text"], words[0]["box"]) != (raw_words[0]["text"], raw_words[0]["box"])
        trimmed_end = rtl_horiz and (words[-1]["text"], words[-1]["box"]) != (raw_words[-1]["text"], raw_words[-1]["box"])
        for pi, part in enumerate(parts):
            text = _norm(join_words(part))
            if not text or _hatch_read(text):
                continue
            if r.rtl:
                text = logical_order(text)
            keep_lo = rtl_horiz and pi == 0 and not trimmed_start
            keep_hi = rtl_horiz and pi == len(parts) - 1 and not trimmed_end
            sub = b if len(parts) == 1 else _part_box(b, part, mode, em, keep_lo=keep_lo, keep_hi=keep_hi)
            box = _tighten(
                seen[i], sub, part, vertical=vertical,
                grow_lo=RTL_GROW_GAP if keep_lo else 0.6,
                grow_hi=RTL_GROW_GAP if keep_hi else 0.6,
            )
            # a column of upright characters is written back turned (bottom to top) like
            # other vertical labels; its words are dropped so nothing re-joins them backwards
            rot = {"h": 0, "up": 90, "down": 270, "col": 90}[mode]
            rows.append({
                "origin": "ocr", "source_text": text, "display_box": box, "display_rotation": rot,
                # right-to-left words are in visual order: nothing may re-join them
                "words": None if mode == "col" or r.rtl else part, "ocr_score": float(r.score),
                "source_passes": [f"ppocr_{mode}"], "clipped": False, "engine": "ppocr",
                **({"vertical_column": True} if mode == "col" else {}),
                **({"split_from_gap": True} if len(parts) > 1 else {}),
            })
    if progress:
        progress(total, total)
    return rows
