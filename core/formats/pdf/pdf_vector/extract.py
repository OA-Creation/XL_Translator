"""Extract text rows from a single-page drawing PDF.

* Native text layer -> rows with exact font size / colour / direction.
* Everything else (vector outline text) -> Tesseract on the display raster
  with the native text removed first, in three reading directions
  (0 / 90 / 270), tiled so large sheets keep detail.
* OCR rows are deduplicated across tiles, passes and directions, split at
  vector rules that cross them (table dividers), then consecutive lines of
  one paragraph are grouped so the model translates whole sentences.

No drawing-specific coordinates, IDs or vocabularies are used.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import itertools
import math
import os
import re
import statistics
import subprocess
import threading
import unicodedata
from collections import Counter
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path

from PIL import Image

from core.formats.pdf.ocr_engine import png_bytes, tesseract_options
from core.formats.pdf.pdf_text_operators import keep_text_when_redacting
from core.formats.pdf.pdf_unseen_text import SeenText
from core.formats.pdf.wrapped_lines import MAX_HANG, first_word, full, hanging, starts_item, wrapped_text

from .common import SUPERSCRIPTS, fitz, geo, is_blank, join_words, norm_text, sha256, write_json
from .form_fields import only_form_fields, without_form_fields
from .watermark import watermark_lines

Image.MAX_IMAGE_PIXELS = None
TILE, STEP = 1800, 1560


# ------------------------------------------------------------- native text

def clean_leaders(text: str) -> str:
    """Dotted leader lines OCR as '....cccceeee' runs; normalise them to dots."""
    import re
    return re.sub(r"[.\u2026·]{3,}\S*", lambda m: "......" if len(m.group(0)) >= 6 else m.group(0), text)


_FONT_STYLE = re.compile(r"(Bold|Italic|Oblique|Light|Medium|Regular|Semibold|Black|Book|Roman)+$", re.I)


def font_family(name: str) -> str:
    """「ABCDEF+Arial-BoldMT」→「arial」：同一段正文的粗体、斜体字算同一种字体。"""
    base = re.sub(r"^[A-Z]{6}\+", "", name or "").split(",")[0]
    base = base.split("-")[0]
    base = re.sub(r"(PSMT|MT|PS)$", "", base)
    return _FONT_STYLE.sub("", base).casefold()


def _graphic_between(a, b, drawings, band) -> bool:
    """A drawing (an arrow, an icon) sits wholly in the gap between two characters of a line."""
    lo, hi = a.x1 - 0.5, b.x0 + 0.5
    return any(lo <= r.x0 and r.x1 <= hi and r.y1 > band.y0 and r.y0 < band.y1 for r in drawings)


def _lum(rgb) -> float:
    r, g, b = rgb
    return 0.299 * r + 0.587 * g + 0.114 * b


def _span_lum(span) -> float:
    c = int(span.get("color") or 0)
    return _lum((((c >> 16) & 255) / 255, ((c >> 8) & 255) / 255, (c & 255) / 255))


def _badge(box, span, fills):
    """The filled shape a light character is printed on (a black disc under a white 「3」),
    or None: a light glyph on a dark shape is part of a mark, not of the words around it.
    The shape painted last under the character is the one it shows on (讲义的提示框是深色
    外框上再铺一层浅色底，框里的蓝字在浅色底上)."""
    cx, cy = (box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2
    for n in range(len(fills) - 1, -1, -1):
        r, fill_lum = fills[n]
        if r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1:
            return n if _span_lum(span) - fill_lum >= 0.4 else None
    return None


#: 一行里用一长串空格隔开、离得有这么多个字远的两截是两处文字（页眉左边的刊名、右边的网址）
WIDE_GAP = 10.0


def _line_pieces(ln, drawings, fills=()) -> list[list[tuple]]:
    """The line's characters, cut where a drawing sits between two words: 「Press → (right)」
    on a device screen is two labels with an arrow between them, not one phrase.

    Also cut around a light character printed on a dark shape that its neighbours are
    not on: 说明书第 7 页「step ❸ commissioning」的 ❸ 是黑圆上一个白色「3」，整行擦掉重写
    时译文统一用黑字，「3」写在黑圆上看不见，后面的字也压到黑圆上；拆开后黑圆和「3」
    原样留着，两边各自翻译。  And cut at a very wide gap (WIDE_GAP)."""
    chars = [(" " if is_blank(c["c"]) else c["c"], fitz.Rect(c["bbox"]), s) for s in ln["spans"] for c in s["chars"]]
    horizontal = abs(ln["dir"][1]) < 0.01 and ln["dir"][0] > 0
    pieces: list[list] = [[]]
    last = None
    last_badge = None
    band = fitz.Rect(ln["bbox"])
    for ch in chars:
        if not ch[0].isspace():
            badge = _badge(ch[1], ch[2], fills) if fills else None
            if last is not None and (badge != last_badge or (
                    horizontal and ch[1].x0 - last[1].x1 > WIDE_GAP * ch[2]["size"])):
                pieces.append([])
            elif (horizontal and last is not None and drawings
                    and ch[1].x0 - last[1].x1 > 0.3 * ch[2]["size"]
                    and _graphic_between(last[1], ch[1], drawings, band)):
                pieces.append([])
            last, last_badge = ch, badge
        pieces[-1].append(ch)
    return [p for p in pieces if any(not c.isspace() for c, _b, _s in p)]


_TEX_ROMAN = re.compile(r"(?:CMR|CMBX|LMRoman)\d*(?:-\w+)?")
_SUBSET = re.compile(r"^[A-Z]{6}\+")


def _formula_only(inked) -> bool:
    """这一截字是不是只有公式：有 TeX 数学字体（CMMI、CMSY…）或 Cambria Math 的字，去掉这些字后剩下的
    没有要翻译的词（cos、exp、log 这类函数名不算词）。

    LaTeX 论文的整行公式在 PDF 里是普通文字，以前原位替换整行送去翻译，「cos」成了「余弦」、「exp」成了
    「指数函数」、「T_ad(t) = T_∞」成了「绝热温升Tad(t)=环境温度T∞」（README 样本论文第 1 页，2026-12-03）。
    认法和转 Word 找整行公式（core.pdf_word_formulas）一样，用 core.math_words。"""
    from core.math_words import OPERATOR_NAMES, is_math_font, is_word

    if not any(is_math_font(s.get("font") or "") for _c, _b, s in inked):
        # 公式里单独一截的「exp」「min」：TeX 用正文罗马体（CMR）排，这一截只有函数名
        text = "".join(c for c, _b, _s in inked)
        return (bool(inked) and all(_TEX_ROMAN.fullmatch(_SUBSET.sub("", s.get("font") or "")) for _c, _b, s in inked)
                and bool(re.search(r"[^\W\d_]", text))
                and all(word in OPERATOR_NAMES for word in re.findall(r"[^\W\d_]+", text)))
    return not is_word("".join(c if not is_math_font(s.get("font") or "") else " " for c, _b, s in inked))


def _body_size(inked) -> float:
    """The size most of the line's characters are set in (a large 「*」 in the line does not count)."""
    sizes = Counter(round(s["size"], 1) for _c, _b, s in inked)
    return sizes.most_common(1)[0][0]


#: 排在数字右上角、整段都是这样的小字才算上标：脚注号「12」「1)」「1,2」「3–5」、次方「5」「-3」；公差「+0.2」不算。
_RAISED = re.compile(r"[-\u2212]?\d+(?:[,–-]\d+)*[),]?")


def _raise_digits(ln) -> None:
    """紧跟在数后面、排成上标的小号数字换成上标字符（「48」右上角的「1」、「10」的「5」次方）：这一行接成
    文字以后字号和高低都没了，和前面的数会连成另一个数「481」「105」。"""
    chars = [(c, s) for s in ln["spans"] for c in s["chars"]]
    dx, dy = ln["dir"]

    def above(c, base, size) -> bool:
        (x, y), (bx, by) = c["origin"], base["origin"]
        return (x - bx) * dy - (y - by) * dx > 0.15 * size

    n = 1
    while n < len(chars):
        base, span = chars[n - 1]
        # 「48.¹」「2023,¹」：数后面先有一个标点
        digit = base["c"].isdigit() or (base["c"] in ".," and n > 1 and chars[n - 2][0]["c"].isdigit())
        end = n
        while end < len(chars) and not is_blank(chars[end][0]["c"]) and (
                chars[end][1]["size"] <= 0.85 * span["size"] and above(chars[end][0], base, span["size"])):
            end += 1
        if digit and end > n and _RAISED.fullmatch("".join(c["c"] for c, _s in chars[n:end])):
            for k, (c, _s) in enumerate(chars[n:end]):
                if c["c"].isdigit() or k == 0:
                    c["c"] = c["c"].translate(SUPERSCRIPTS)
        n = max(end, n + 1)


def _union(boxes):
    r = fitz.Rect(boxes[0])
    for box in boxes[1:]:
        r |= box
    return r


def _join_spread_lines(pieces, drawings):
    """Put back together a justified line that the PDF stores word by word.  LaTeX stretches the
    gaps of a line that has a formula in it, and PyMuPDF then hands out each word as a line of its
    own: README 样本论文第 2 页「where E_a is the apparent activation energy, R =」拆成九截，
    「is」原样留着、「the apparent activation energy」一个词一个词分开翻，下面那行图注也因为找不到
    这一栏的右边而接不上。

    Only a run that fills the column exactly is joined: its ends match the ends of at least two
    other lines, its words sit on one baseline, each gap is under 1.5 em, and the gaps are of a
    size (a table row's cells are not)."""
    def ext(piece):
        inked = [(c, b, s) for c, b, s in piece if not c.isspace()]
        box = _union([b for _c, b, _s in inked])
        return box, _body_size(inked), inked[0][2].get("color")

    info = {i: ext(p) for i, (p, rot, _vx, _vy) in enumerate(pieces) if rot == 0}
    exact = [(e[0].x0, e[0].x1) for e in info.values()]

    def column(x0, x1, size) -> bool:
        # 比实际位置，不先取整：两端对齐的幻灯片段落（rtcm-bee 第 2 页）右边 459.9 和 460.6、459.8 只差
        # 不到 1 磅，取整成 460、461 后差了 1.1，以前这一行被判成没排满、一个词一个词分开翻
        tol = max(1.0, 0.1 * size)
        return sum(1 for a, b in exact if abs(a - x0) <= tol and abs(b - x1) <= tol) >= 2

    order = sorted(info, key=lambda i: info[i][0].x0)
    chains: list[list[int]] = []
    for i in order:
        box, size, colour = info[i]
        for chain in chains:
            pbox, psize, pcolour = info[chain[-1]]
            gap = box.x0 - pbox.x1
            if (abs(size - psize) <= 0.2 and colour == pcolour and 0 < gap <= 1.5 * size
                    and abs((box.y0 + box.y1) / 2 - (pbox.y0 + pbox.y1) / 2) <= 0.35 * size
                    and not _graphic_between(pbox, box, drawings, pbox | box)):
                chain.append(i)
                break
        else:
            chains.append([i])
    joined: dict[int, list] = {}
    dropped: set[int] = set()
    for chain in chains:
        if len(chain) < 3:
            continue
        boxes = [info[i][0] for i in chain]
        gaps = [b.x0 - a.x1 for a, b in zip(boxes, boxes[1:])]
        text = " ".join("".join(c for c, _b, _s in pieces[i][0]).strip() for i in chain)
        if max(gaps) > 2.0 * min(gaps) or not is_prose(text):
            continue
        x0, x1 = boxes[0].x0, boxes[-1].x1
        if not column(x0, x1, info[chain[0]][1]):
            continue
        merged: list = []
        for i in chain:
            if merged:
                merged.append((" ", fitz.Rect(merged[-1][1]), merged[-1][2]))
            merged.extend(pieces[i][0])
        joined[chain[0]] = merged
        dropped.update(chain[1:])
    _join_loose_words(pieces, info, chains, joined, dropped, drawings)
    out = []
    for i, (piece, rot, vx, vy) in enumerate(pieces):
        if i not in dropped:
            out.append((joined.get(i, piece), rot, vx, vy))
    return out


#: 窄栏两端对齐时词距能拉到几个字宽（rtcm-bee 第 4 页「dans    de    nouvelles」词距 3.5 个字高）
_LOOSE_GAP_EM = 4.0


def _join_loose_words(pieces, info, chains, joined, dropped, drawings) -> None:
    """上面那一遍没接上的、一个词一截的字再接一遍。

    窄栏里两端对齐，词距拉到一个字高的三四倍（rtcm-bee 第 4 页「dans de nouvelles」），或者一行只有两个词
    （「Opportunités d’investissement」）；这一栏别的行也是一个词一截，以前找不到两头对齐的整行，一栏全拆开翻。
    只接单个词（中间没空格的截）：排好的整行不会被拉去接隔壁栏的词。一行的词距要一样（最大不超过最小的两倍），
    两头和这一栏另外至少两行（整行或这样接起来的行）对齐。两个词的行词距不超过 1.5 个字高、两截都是字母词，
    表格里「名称 数值」那样的两格不接。"""
    def word(i) -> bool:
        return i not in dropped and i not in joined and " " not in "".join(c for c, _b, _s in pieces[i][0]).strip()

    order = sorted((i for i in info if word(i)), key=lambda i: info[i][0].x0)
    loose: list[list[int]] = []
    for i in order:
        box, size, colour = info[i]
        for chain in loose:
            pbox, psize, pcolour = info[chain[-1]]
            gap = box.x0 - pbox.x1
            first = info[chain[1]][0].x0 - info[chain[0]][0].x1 if len(chain) > 1 else gap
            if (abs(size - psize) <= 0.2 and colour == pcolour and 0 < gap <= _LOOSE_GAP_EM * size
                    and 0.5 * first <= gap <= 2.0 * first
                    and abs((box.y0 + box.y1) / 2 - (pbox.y0 + pbox.y1) / 2) <= 0.35 * size
                    and not _graphic_between(pbox, box, drawings, pbox | box)):
                chain.append(i)
                break
        else:
            loose.append([i])

    def text_of(i) -> str:
        return "".join(c for c, _b, _s in pieces[i][0]).strip()

    def fits(chain) -> bool:
        boxes = [info[i][0] for i in chain]
        gaps = [b.x0 - a.x1 for a, b in itertools.pairwise(boxes)]
        if max(gaps) > 2.0 * min(gaps) or not is_prose(" ".join(text_of(i) for i in chain)):
            return False
        if len(chain) == 2:
            size = info[chain[0]][1]
            return max(gaps) <= 1.5 * size and all(is_prose(text_of(i)) and not text_of(i)[-1:].isdigit()
                                                    for i in chain)
        return True

    candidates = [chain for chain in loose if len(chain) >= 2 and fits(chain)]
    # 一栏的两头：单独一截的整行、上一遍接好的行、这一遍能接的行
    spans = [(info[i][0].x0, info[i][0].x1) for i in info if i not in dropped and i not in joined]
    spans += [(info[c[0]][0].x0, info[c[-1]][0].x1) for c in chains if c[0] in joined]
    spans += [(info[c[0]][0].x0, info[c[-1]][0].x1) for c in candidates]
    for chain in candidates:
        x0, x1 = info[chain[0]][0].x0, info[chain[-1]][0].x1
        tol = max(1.0, 0.1 * info[chain[0]][1])
        if sum(1 for a, b in spans if abs(a - x0) <= tol and abs(b - x1) <= tol) < 3:  # 自己也在 spans 里
            continue
        merged: list = []
        for i in chain:
            if merged:
                merged.append((" ", fitz.Rect(merged[-1][1]), merged[-1][2]))
            merged.extend(pieces[i][0])
        joined[chain[0]] = merged
        dropped.update(chain[1:])


#: LaTeX 排的 PDF 里单独一个字的重音 → 合到字母上的重音
_ACCENTS = dict(zip("\u00a8\u00b4`\u02c6\u02dc\u00b8\u02c7\u02d8\u02da\u00af\u02dd",
                    "\u0308\u0301\u0300\u0302\u0303\u0327\u030c\u0306\u030a\u0304\u030b"))


def _join_accents(piece: list[tuple], matrix) -> list[tuple]:
    """重音是单独一个字、画在字母的上面（「Ko¨nig」「na¨ıve」）：按位置和前面或后面那个字母合成一个字
    （「König」「naïve」）。没有压在字母上的（代码里的「`」）不动。
    ``matrix``：页面坐标换成显示坐标（转过的页面，横着显示的字在页面里是竖着排的）。"""
    out: list[tuple | None] = list(piece)
    shown = [box * matrix for _c, box, _s in piece]
    for n, (accent, box, _span) in enumerate(piece):
        if accent not in _ACCENTS:
            continue
        middle = (shown[n].x0 + shown[n].x1) / 2
        near = [(abs((shown[k].x0 + shown[k].x1) / 2 - middle), k, under) for k in (n - 1, n + 1) if 0 <= k < len(piece)
                and (under := out[k]) is not None and under[0].isalpha() and shown[k].x0 < middle < shown[k].x1]
        if not near:
            continue
        _off, k, (char, char_box, span) = min(near, key=lambda item: item[:2])
        letter = unicodedata.normalize("NFC", char.replace("\u0131", "i") + _ACCENTS[accent])
        if len(letter) == 1:
            out[k] = (letter, char_box | box, span)
            out[n] = None
    return [item for item in out if item is not None]


def native_rows(page: fitz.Page, dpi: float) -> list[dict]:
    """One row per text line (or per label, where a drawing separates the words).

    The row's box covers its characters, not the leading and trailing spaces: a legend
    line 「     Black    zone +」 begins with spaces over the colour dot, and a box from
    the line's start would put the translation on the dot.

    Text the author hid (render mode 3 or fully transparent, nothing drawn there)
    is left out: its translation would be painted, and show it.  A watermark across the
    text is left out too: it stays as it is (watermark.py)."""
    k = dpi / 72.0
    rm = page.rotation_matrix
    out = []
    d = page.get_text("rawdict")
    drawings = None
    fills: list = []
    pieces: list[tuple] = []
    seen = SeenText(page)
    watermarks = {id(ln) for ln in watermark_lines(d)}
    for b in d["blocks"]:
        if b.get("type") != 0:
            continue
        for ln in b["lines"]:
            if id(ln) in watermarks:
                continue
            kept = seen.spans(ln)
            if len(kept) < len(ln["spans"]):
                ln = dict(ln, spans=kept)
            if all(is_blank(c["c"]) for s in ln["spans"] for c in s["chars"]):
                continue
            _raise_digits(ln)
            if drawings is None:
                paths = page.get_drawings()
                drawings = [fitz.Rect(dr["rect"]) for dr in paths]
                fills = [(fitz.Rect(dr["rect"]), _lum(dr["fill"])) for dr in paths
                         if dr.get("fill") is not None and (dr.get("fill_opacity") is None or dr["fill_opacity"] >= 0.5)]
            dx, dy = ln["dir"]
            vx, vy = dx * rm.a + dy * rm.c, dx * rm.b + dy * rm.d
            rot = 0 if vx > 0.7 else 180 if vx < -0.7 else 90 if vy < -0.7 else 270 if vy > 0.7 else None
            if rot is None:
                rot = 0  # oblique native text: written horizontal, flagged
            for piece in _line_pieces(ln, drawings, fills):
                pieces.append((_join_accents(piece, rm) if rot == 0 else piece, rot, vx, vy))
    if drawings is not None and not page.rotation:
        pieces = _join_spread_lines(pieces, drawings)
    from .inline_math import atoms_of_piece

    with_atoms = not page.rotation
    for piece, rot, vx, vy in pieces:
        inked = [(c, box, s) for c, box, s in piece if not c.isspace()]
        spans = list({id(s): s for _c, _b, s in inked}.values())
        text = norm_text("".join(c for c, _b, _s in piece))
        r = _union([box for _c, box, _s in inked]) * rm
        body = _body_size(inked)
        rb = _union([box for _c, box, sp in inked if round(sp["size"], 1) == body]) * rm
        col = spans[0]["color"]
        out.append({
            "formula": _formula_only(inked),
            "origin": "native", "source_text": text,
            "display_box": [round(v * k, 1) for v in (r.x0, r.y0, r.x1, r.y1)],
            "display_rotation": rot, "oblique": not any(abs(v) > 0.99 for v in (vx, vy)),
            "font_size_pt": max(s["size"] for s in spans),
            "body_box": [round(v * k, 1) for v in (rb.x0, rb.y0, rb.x1, rb.y1)],
            "font": spans[0]["font"],
            "font_families": sorted({font_family(s["font"]) for s in spans} - {""}),
            "font_flags": int(spans[0].get("flags") or 0),
            "color": [((col >> 16) & 255) / 255, ((col >> 8) & 255) / 255, (col & 255) / 255],
            "ocr_score": None, "source_passes": ["native"],
        })
        if with_atoms and rot == 0 and not out[-1]["formula"]:
            atoms = atoms_of_piece(piece, drawings or ())
            if atoms:
                out[-1]["math_atoms"] = atoms
    return out


# ------------------------------------------------------------- OCR

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _tess(img: Image.Image, langs: str, exe: str = "tesseract") -> list[dict]:
    # 图片从 stdin 给：Windows 上 tesseract 按系统代码页读路径，临时目录在中文用户名下时会找不到。
    res = subprocess.run([exe, "stdin", "stdout", "--psm", "11", "-l", langs, "tsv"], creationflags=_NO_WINDOW,
                         input=png_bytes(img), capture_output=True, **tesseract_options(exe))
    words = []
    for line in res.stdout.decode("utf-8", "replace").splitlines()[1:]:
        a = line.split("\t")
        if len(a) < 12 or not a[11].strip() or float(a[10]) < 0:
            continue
        x, y, w, h = map(int, a[6:10])
        words.append({"key": tuple(a[1:5]), "text": a[11], "score": float(a[10]) / 100, "box": [x, y, x + w, y + h]})
    return words


def _styled(t: str) -> bool:
    return sum(c.isalnum() for c in t) >= 3 and not any(c in "()[]{}" for c in t)


def _word_em(w) -> float:
    """Type size implied by one word box, independent of its letter shapes."""
    t = w["text"]
    h = w["box"][3] - w["box"][1]
    letters = [c for c in t if c.isalpha()]
    if not letters:
        return h / 0.72
    asc = any(c in "bdfhklt" or c.isupper() or c.isdigit() for c in t)
    desc = any(c in "gjpqy" for c in t)
    if asc and desc:
        return h / 0.95
    if desc:
        return h / 0.75
    if asc:
        return h / 0.74
    return h / 0.52


def _lines_from_words(words: list[dict]) -> list[dict]:
    groups: dict = {}
    # a vertical rule next to text is read as '|'; it is drawing, not text
    words = [w for w in words if not re.fullmatch(r"[|¦]+", w["text"])]
    for w in words:
        groups.setdefault(w["key"], []).append(w)
    out = []
    for ws in groups.values():
        ws.sort(key=lambda z: z["box"][0])
        med = statistics.median(w["box"][3] - w["box"][1] for w in ws)
        chunks = [[]]
        for w in ws:
            if chunks[-1]:
                prev = chunks[-1]
                styled = [z for z in prev if _styled(z["text"])]
                other_style = False
                if styled and _styled(w["text"]):
                    pem = statistics.median(_word_em(z) for z in styled)
                    wem = _word_em(w)
                    # a different type size is a different label ('zone' vs 'critique'
                    # differ in raw height only because of ascenders/descenders)
                    ratio = max(wem / pem, pem / wem)
                    pb = statistics.median(z["box"][3] for z in styled)
                    ph = statistics.median(z["box"][3] - z["box"][1] for z in styled)
                    shifted = abs(w["box"][3] - pb) > 0.4 * ph and not any(c in "gjpqy" for c in w["text"])
                    other_style = ratio > 1.3 or (ratio > 1.15 and shifted)
                if w["box"][0] - prev[-1]["box"][2] > 3.0 * med or other_style:
                    chunks.append([])
            chunks[-1].append(w)
        for ch in chunks:
            out.append({"words": ch})
    return out


def _map_box(box, rot, W, H, ox, oy):
    """Box in the rotated-tile image -> display px of the unrotated page."""
    x0, y0, x1, y1 = box
    x0, x1, y0, y1 = x0 + ox, x1 + ox, y0 + oy, y1 + oy
    if rot == 0:
        return [x0, y0, x1, y1]
    if rot == 90:   # image was rotated clockwise by 90 (size H x W)
        return [y0, H - x1, y1, H - x0]
    if rot == 270:  # image was rotated counter-clockwise by 90
        return [W - y1, x0, W - y0, x1]
    raise ValueError(rot)


def ocr_rows(gray: Image.Image, langs: str, rotations=(0, 90, 270), workers: int = 6,
             exe: str = "tesseract", progress: Callable[[int, int], None] | None = None) -> list[dict]:
    """Read the raster in tiles; ``progress(done, total)`` follows the finished tiles."""
    W, H = gray.size
    jobs = []
    # faint grey outline lettering needs a hard threshold to be read at all
    thr = gray.point(lambda v: 0 if v < 235 else 255)
    for variant, base in (("n", gray), ("t235", thr)):
        for rot in rotations:
            img = base if rot == 0 else base.rotate(-90 if rot == 90 else 90, expand=True)
            IW, IH = img.size
            jobs.append((rot, img, 0, 0, f"{variant}_r{rot}_full"))
            for y in range(0, IH, STEP):
                for x in range(0, IW, STEP):
                    jobs.append((rot, img.crop((x, y, min(IW, x + TILE), min(IH, y + TILE))), x, y,
                                 f"{variant}_r{rot}_t{x}_{y}"))

    def work(j):
        rot, img, ox, oy, name = j
        lines = _lines_from_words(_tess(img, langs, exe))
        res = []
        full_w, full_h = (W, H) if rot == 0 else (H, W)
        tw, th = img.size
        for ln in lines:
            ws = ln["words"]
            bx0 = min(w["box"][0] for w in ws)
            by0 = min(w["box"][1] for w in ws)
            bx1 = max(w["box"][2] for w in ws)
            by1 = max(w["box"][3] for w in ws)
            # a line touching an inner tile border was probably cut in half
            m = max(3, 0.6 * (by1 - by0))
            clipped = ((bx0 <= m and ox > 0) or (by0 <= 3 and oy > 0)
                       or (bx1 >= tw - m and ox + tw < full_w) or (by1 >= th - 3 and oy + th < full_h))
            for w in ws:
                w["box"] = _map_box(w["box"], rot, W, H, ox, oy)
                w.pop("key", None)
            box = [min(w["box"][0] for w in ws), min(w["box"][1] for w in ws),
                   max(w["box"][2] for w in ws), max(w["box"][3] for w in ws)]
            res.append({"origin": "ocr", "source_text": clean_leaders(norm_text(" ".join(w["text"] for w in ws))),
                        "display_box": box, "display_rotation": rot, "words": ws,
                        "ocr_score": sum(w["score"] for w in ws) / len(ws), "source_passes": [name],
                        "clipped": clipped})
        return res

    finished = [0]
    lock = threading.Lock()

    def work_and_count(j):
        res = work(j)
        if progress is not None:
            # counted as each tile finishes: the whole-page reads are far slower
            # than the tiles, and counting in cut order would sit on them for minutes
            with lock:
                finished[0] += 1
                progress(finished[0], len(jobs))
        return res

    raw = []
    if progress is not None:
        progress(0, len(jobs))
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        # results in the order the tiles were cut, so the rows come out the same every time
        for res in pool.map(work_and_count, jobs):
            raw.extend(res)
    return raw


def _overlap(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    aa = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    bb = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return ix * iy / min(aa, bb)


def _similar(a, b):
    a, b = a.casefold(), b.casefold()
    return a in b or b in a or SequenceMatcher(None, a, b).ratio() > 0.6


def _quality(r):
    letters = sum(c.isalnum() for c in r["source_text"])
    return r["ocr_score"] ** 2 * (1 + math.log1p(letters)) * (0.5 if r.get("clipped") else 1.0)


def _area(b):
    return max(1, (b[2] - b[0]) * (b[3] - b[1]))


def _letters(r):
    return sum(c.isalnum() for c in r["source_text"])


def _same_start(a, b) -> bool:
    """Two reads of one line: same starting edge and same first characters."""
    rot = a["display_rotation"]
    ba, bb = a["display_box"], b["display_box"]
    thick = (ba[3] - ba[1]) if rot % 180 == 0 else (ba[2] - ba[0])
    idx = {0: 0, 180: 2, 90: 3, 270: 1}[rot]
    if abs(ba[idx] - bb[idx]) > 0.6 * thick:
        return False
    ka = "".join(c for c in a["source_text"].casefold() if c.isalnum())[:4]
    kb = "".join(c for c in b["source_text"].casefold() if c.isalnum())[:4]
    return len(ka) >= 2 and ka == kb


def _thick_ratio(a, b) -> bool:
    """Same text height (a fragment of a line, not a label inside a box)."""
    rot = a["display_rotation"]
    ta = (a["display_box"][3] - a["display_box"][1]) if rot % 180 == 0 else (a["display_box"][2] - a["display_box"][0])
    tb = (b["display_box"][3] - b["display_box"][1]) if rot % 180 == 0 else (b["display_box"][2] - b["display_box"][0])
    return 0.7 <= ta / max(tb, 1) <= 1.4


def dedup(rows: list[dict]) -> tuple[list[dict], int]:
    """Merge the same label seen by several tiles/passes/directions.

    Best reads go first.  A later read that conflicts with a kept one is
    dropped, except when it is a clearly longer read of the same place (a
    whole line versus a fragment of it): then it replaces the fragment.
    """
    rows = sorted((r for r in rows if r["source_text"].strip()), key=_quality, reverse=True)
    kept: dict[int, dict] = {}
    grid: dict = {}
    G = 400
    dropped = 0
    nid = 0

    def cells(b):
        for gx in range(int(b[0]) // G, int(b[2]) // G + 1):
            for gy in range(int(b[1]) // G, int(b[3]) // G + 1):
                yield gx, gy

    def conflict(r, k):
        ov = _overlap(r["display_box"], k["display_box"])
        same_dir = k["display_rotation"] == r["display_rotation"]
        size_ok = min(_area(r["display_box"]), _area(k["display_box"])) / max(_area(r["display_box"]), _area(k["display_box"])) >= 0.5
        ra, ka = r["source_text"].casefold(), k["source_text"].casefold()
        return ((same_dir and ov > 0.6 and _similar(r["source_text"], k["source_text"]))
                or (same_dir and ov > 0.4 and len(min(ra, ka, key=len)) >= 4 and (ra in ka or ka in ra))
                or (ov > 0.75 and size_ok) or (not same_dir and ov > 0.35)
                or (same_dir and ov > 0.4 and _same_start(r, k))
                or (same_dir and ov > 0.85 and _thick_ratio(r, k) and _area(r["display_box"]) < _area(k["display_box"]))
                or (same_dir and ov > 0.5 and _thick_ratio(r, k) and (r.get("clipped") or k.get("clipped"))))

    for r in rows:
        cand = {}
        for c in cells(r["display_box"]):
            for kid in grid.get(c, []):
                if kid in kept:
                    cand[kid] = kept[kid]
        hits = [kid for kid, k in cand.items() if conflict(r, k)]
        if not hits:
            kept[nid] = r
            for c in cells(r["display_box"]):
                grid.setdefault(c, []).append(nid)
            nid += 1
            continue
        same_dir_hits = [kid for kid in hits if kept[kid]["display_rotation"] == r["display_rotation"]]
        longer = (same_dir_hits and len(same_dir_hits) == len(hits) and r["ocr_score"] >= 0.5
                  and all((_area(r["display_box"]) >= 1.8 * _area(kept[kid]["display_box"])
                           and _letters(r) >= 1.5 * _letters(kept[kid]))
                          or (kept[kid].get("clipped") and not r.get("clipped")
                              and _area(r["display_box"]) > _area(kept[kid]["display_box"]))
                          for kid in hits))
        if longer:
            passes = set(r["source_passes"])
            for kid in hits:
                passes |= set(kept.pop(kid)["source_passes"])
                dropped += 1
            r["source_passes"] = sorted(passes)
            kept[nid] = r
            for c in cells(r["display_box"]):
                grid.setdefault(c, []).append(nid)
            nid += 1
        else:
            k = kept[hits[0]]
            k["source_passes"] = sorted(set(k["source_passes"]) | set(r["source_passes"]))
            dropped += 1
    return list(kept.values()), dropped


# ------------------------------------------------------------- vector rules

def rules(page: fitz.Page, dpi: float, min_len_px: float = 12) -> tuple[list, list]:
    """Axis-aligned vector segments in display px: (verticals, horizontals)."""
    k = dpi / 72.0
    rm = page.rotation_matrix
    V, Hs = [], []

    def add(p, q):
        p, q = p * rm, q * rm
        x0, y0, x1, y1 = p.x * k, p.y * k, q.x * k, q.y * k
        if abs(x0 - x1) < 1.5 and abs(y1 - y0) >= min_len_px:
            V.append(((x0 + x1) / 2, min(y0, y1), max(y0, y1)))
        elif abs(y0 - y1) < 1.5 and abs(x1 - x0) >= min_len_px:
            Hs.append(((y0 + y1) / 2, min(x0, x1), max(x0, x1)))

    for d in page.get_drawings():
        for it in d["items"]:
            if it[0] == "l":
                add(it[1], it[2])
            elif it[0] == "re":
                r = it[1]
                for a, b in ((r.tl, r.tr), (r.bl, r.br), (r.tl, r.bl), (r.tr, r.br)):
                    add(a, b)
            elif it[0] == "qu":
                q = it[1]
                for a, b in ((q.ul, q.ur), (q.ll, q.lr), (q.ul, q.ll), (q.ur, q.lr)):
                    add(a, b)
    return V, Hs


def split_at_rules(rows, V, Hs):
    """Split OCR lines whose words sit on both sides of a crossing rule."""
    out, n_split = [], 0
    vb: dict = {}
    hb: dict = {}
    for s in V:
        vb.setdefault(int(s[0]) // 50, []).append(s)
    for s in Hs:
        hb.setdefault(int(s[0]) // 50, []).append(s)
    for r in rows:
        ws = r.get("words")
        if r["origin"] != "ocr" or not ws or len(ws) < 2:
            out.append(r)
            continue
        rot = r["display_rotation"]
        x0, y0, x1, y1 = r["display_box"]
        ext = 0.35 * ((y1 - y0) if rot % 180 == 0 else (x1 - x0))
        if rot == 0:
            ws = sorted(ws, key=lambda w: w["box"][0])
            cuts = set()
            for i in range(len(ws) - 1):
                a, b = ws[i]["box"][2], ws[i + 1]["box"][0]
                for bk in range(int(a) // 50 - 1, int(b) // 50 + 2):
                    for (x, s0, s1) in vb.get(bk, []):
                        if a - 1 <= x <= b + 1 and s0 <= y0 - ext and s1 >= y1 + ext:
                            cuts.add(i)
        else:
            ws = sorted(ws, key=lambda w: w["box"][1] if rot == 270 else -w["box"][3])
            cuts = set()
            for i in range(len(ws) - 1):
                if rot == 270:
                    a, b = ws[i]["box"][3], ws[i + 1]["box"][1]
                else:
                    a, b = ws[i + 1]["box"][3], ws[i]["box"][1]
                for bk in range(int(a) // 50 - 1, int(b) // 50 + 2):
                    for (y, s0, s1) in hb.get(bk, []):
                        if a - 1 <= y <= b + 1 and s0 <= x0 - ext and s1 >= x1 + ext:
                            cuts.add(i)
        if not cuts:
            out.append(r)
            continue
        n_split += 1
        part = []
        for i, w in enumerate(ws):
            part.append(w)
            if i in cuts or i == len(ws) - 1:
                box = [min(z["box"][0] for z in part), min(z["box"][1] for z in part),
                       max(z["box"][2] for z in part), max(z["box"][3] for z in part)]
                out.append({**r, "source_text": norm_text(join_words(part)), "display_box": box,
                            "words": part, "ocr_score": sum(z["score"] for z in part) / len(part),
                            "split_from_rule": True})
                part = []
    return out, n_split


# ------------------------------------------------- letter-spaced Chinese labels

_CJK_ONLY = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]+")
SPACED_GAP_H = 3.5      # along a line: up to this many character heights apart
SPACED_GAP_V = 2.0      # stacked one under the other


def _spaced_candidate(r) -> bool:
    return (r.get("origin") == "ocr" and r.get("engine") == "ppocr" and not r.get("vertical_column")
            and int(r.get("display_rotation", 0)) == 0
            and bool(_CJK_ONLY.fullmatch(r["source_text"].replace(" ", ""))))


def join_spaced_cjk(rows, others, V, Hs):
    """Letter-spaced Chinese / Japanese labels (「姓　名」「给 排 水」 in a title block)
    come out of detection one character per box, and a character translated on its
    own means something else.  Characters of one size on one line (or stacked in a
    narrow column), a few character heights apart, with no rule and no other text
    between them, are joined into one label."""
    cand = [i for i, r in enumerate(rows) if _spaced_candidate(r)]
    if len(cand) < 2:
        return rows
    boxes = [r["display_box"] for r in rows] + [o["display_box"] for o in others]

    def clear(x0, y0, x1, y1, skip) -> bool:
        if x1 <= x0 or y1 <= y0:
            return True
        return not any(k not in skip and b[0] < x1 and b[2] > x0 and b[1] < y1 and b[3] > y0
                       for k, b in enumerate(boxes))

    def pair(i, j, across: bool):
        a, b = rows[i]["display_box"], rows[j]["display_box"]
        ha, hb = a[3] - a[1], b[3] - b[1]
        wa, wb = a[2] - a[0], b[2] - b[0]
        if not across:      # side by side on one line
            size = max(ha, hb)
            if max(ha, hb) > 1.35 * min(ha, hb) or min(a[3], b[3]) - max(a[1], b[1]) < 0.6 * min(ha, hb):
                return None
            gap = b[0] - a[2]
            if not -0.2 * size <= gap <= SPACED_GAP_H * size:
                return None
            y0, y1 = max(a[1], b[1]), min(a[3], b[3])
            if any(a[2] - 1 <= x <= b[0] + 1 and s0 <= y0 + 0.2 * size and s1 >= y1 - 0.2 * size for x, s0, s1 in V):
                return None
            return gap if clear(a[2] + 1, y0, b[0] - 1, y1, {i, j}) else None
        size = max(wa, wb)   # one under the other
        if max(wa, wb) > 1.35 * min(wa, wb) or min(a[2], b[2]) - max(a[0], b[0]) < 0.6 * min(wa, wb):
            return None
        if len(rows[i]["source_text"].strip()) != 1 or len(rows[j]["source_text"].strip()) != 1:
            return None
        gap = b[1] - a[3]
        if not -0.2 * size <= gap <= SPACED_GAP_V * size:
            return None
        x0, x1 = max(a[0], b[0]), min(a[2], b[2])
        if any(a[3] - 1 <= y <= b[1] + 1 and s0 <= x0 + 0.2 * size and s1 >= x1 - 0.2 * size for y, s0, s1 in Hs):
            return None
        return gap if clear(x0, a[3] + 1, x1, b[1] - 1, {i, j}) else None

    used: set[int] = set()
    out_groups: list[tuple[list[int], bool]] = []
    for across in (False, True):
        order = sorted((i for i in cand if i not in used),
                       key=lambda i: (rows[i]["display_box"][0], rows[i]["display_box"][1]) if across
                       else (rows[i]["display_box"][1], rows[i]["display_box"][0]))
        nxt: dict[int, int] = {}
        for i in order:
            best = None
            for j in order:
                if j == i:
                    continue
                a, b = rows[i]["display_box"], rows[j]["display_box"]
                if (b[1] if across else b[0]) <= (a[1] if across else a[0]):
                    continue
                gap = pair(i, j, across)
                if gap is not None and (best is None or gap < best[0]):
                    best = (gap, j)
            if best is not None:
                nxt[i] = best[1]
        # the nearest neighbour of each, kept only when it is mutual (no forks)
        prev = {}
        for i, j in nxt.items():
            if j in prev:
                prev[j] = None
            else:
                prev[j] = i
        heads = [i for i in order if i in nxt and prev.get(i) is None and i not in prev]
        for h in heads:
            chain = [h]
            while chain[-1] in nxt and prev.get(nxt[chain[-1]]) == chain[-1]:
                chain.append(nxt[chain[-1]])
            texts = [rows[k]["source_text"].replace(" ", "") for k in chain]
            # a pair of two-character words is two labels; one of them must be a lone character
            if len(chain) < 2 or not any(len(t) == 1 for t in texts):
                continue
            used.update(chain)
            out_groups.append((chain, across))
    if not out_groups:
        return rows
    out = [r for i, r in enumerate(rows) if i not in used]
    for chain, across in out_groups:
        mem = [rows[k] for k in chain]
        bx = [m["display_box"] for m in mem]
        scores = [m["ocr_score"] for m in mem if m.get("ocr_score") is not None]
        words = None
        if not across:
            words = [{**w, "sp": False} for m in mem for w in (m.get("words") or [])] or None
        out.append({**mem[0],
                    "source_text": "".join(m["source_text"].replace(" ", "") for m in mem),
                    "display_box": [min(b[0] for b in bx), min(b[1] for b in bx),
                                    max(b[2] for b in bx), max(b[3] for b in bx)],
                    "display_rotation": 90 if across else 0, "words": words,
                    "ocr_score": min(scores) if scores else None,
                    "source_passes": sorted({p for m in mem for p in m["source_passes"]} | {"ppocr_spaced"}),
                    "joined_spaced": True, **({"vertical_column": True} if across else {})})
    return out


# ------------------------------------------------------------- paragraphs

def _rule_between(a, b, rot, V, Hs, need_cell=False):
    """True if a rule separating two stacked lines spans both of them.

    Table row borders run across the whole cell, past both lines.  A shorter
    stroke between the lines (furniture outline, leader end) does not separate
    a two-line label.  With ``need_cell`` the border must also meet cell walls
    on both sides close to the text (a table), not just a long plan line.
    """
    if rot % 180 != 0:  # work in the reading frame: swap axes
        a, b = (a[1], a[0], a[3], a[2]), (b[1], b[0], b[3], b[2])
        V, Hs = Hs, V
    top, bot = (a, b) if a[1] < b[1] else (b, a)
    lo, hi = top[3], bot[1]
    t = min(a[3] - a[1], b[3] - b[1])
    x0, x1 = min(a[0], b[0]), max(a[2], b[2])
    for y, s0, s1 in Hs:
        if not (lo - 1 <= y <= hi + 1 and s0 <= x0 + 0.3 * t and s1 >= x1 - 0.3 * t):
            continue
        if not need_cell:
            return True
        left = any(x0 - 4 * t <= x <= x0 + 0.3 * t and v0 <= top[1] and v1 >= bot[3] for x, v0, v1 in V)
        right = any(x1 - 0.3 * t <= x <= x1 + 4 * t and v0 <= top[1] and v1 >= bot[3] for x, v0, v1 in V)
        if left and right:
            return True
    return False


def _stack_align(geos) -> str:
    starts = [g[0] for g in geos]
    centres = [g[0] + g[3] / 2 for g in geos]
    return "centre" if (max(centres) - min(centres)) < (max(starts) - min(starts)) else "start"


def is_prose(text: str) -> bool:
    words = [w for w in text.replace("'", " ").split() if sum(c.isalpha() for c in w) >= 3]
    return len(words) >= 1


FUNCTION_TAIL = {"de", "du", "des", "la", "le", "les", "et", "à", "a", "en", "au", "aux", "par", "pour",
                 "sur", "dans", "avec", "of", "the", "and", "to", "in", "for", "with", "on", "by"}


def _question_heading(prev: str, nxt: str) -> bool:
    """两行大写标题，下一行以问号结尾：一个问句折成了两行（「QUI FAIT / QUOI ?」「COMMENT S'APPLIQUE /
    LE RTCM ?」，RTCM 宣传页 12-07）。上一行不以标点结尾、两行都没有小写字母。"""
    if not nxt.rstrip().endswith(("?", "？")) or prev.endswith(("?", "？", "!", "！", ",")):
        return False
    letters = [c for c in prev + nxt if c.isalpha()]
    return len(letters) >= 4 and not any(c.islower() for c in letters)


def continues(prev: str, nxt: str) -> bool:
    """Next line continues the sentence of the previous one."""
    p, n = prev.rstrip(), nxt.lstrip(" .")
    if not p or not n or n[0] in "-–•*" or p.endswith((":", ".", ";")):
        return False
    if n[0].islower():
        return True
    if _question_heading(p, n):
        return True
    last = p.split()[-1].casefold()
    # 断词的连字符紧贴在字母后面（「exam-」）；「zone -」前面有空格，是独立的减号
    hyphen = p.endswith("-") and len(p) > 1 and p[-2].isalpha()
    return p.endswith(",") or hyphen or last in FUNCTION_TAIL


#: 目录、条文里一条的条目号：多级编号「6.5」「6. 5」「10.2」「9-2」，或「Appendix B」「Annexe 3」「Chapitre 2」
_ENTRY_HEAD = re.compile(r"^\s*(?:\d{1,3}(?:\s?[.\-]\s?\d{1,3})+\.?\s|(?:appendix|annex|annexe|chapter|chapitre"
                         r"|section|article)\s+[A-Z0-9]{1,3}\b|附录\s*[A-Z0-9])", re.I)
#: 一条的开头可以只是一级编号（「4 Form work」「4. General」）
_ENTRY_PREV = re.compile(r"^\s*\d{1,3}\.?\s+\S")
#: 目录一条的结尾：引导点（或大段空白）加页码
_TOC_TAIL = re.compile(r"(?:[.\u2026·•]{3,}|\s{2,})\s*\d{1,4}\s*$")
#: 以虚词结尾的行折下来时，下一行最多缩进几个行高（目录里「Appendix B Inspection of」下一行对齐在标题文字下面）
DANGLING_HANG = 10.0


def entry_starts(prev: str, nxt: str) -> bool:
    """下一行是目录、条文里的另一条：它以条目号开头，上一行也是一条（以条目号开头，或以引导点加页码结尾）。
    GB50204 英文版目录（事项 178）：标题和引导点被识别成两截，「6.4 Post-tensioning and Pre-tensioning」像排满了
    一行，和下一行「6.5 Grouting…」并成一条。开关 ``pdf_inplace_toc_entries``。"""
    if not _ENTRY_HEAD.match(nxt):
        return False
    return bool(_ENTRY_HEAD.match(prev) or _ENTRY_PREV.match(prev) or _TOC_TAIL.search(prev))


def _dangling(prev: str) -> bool:
    """上一行以虚词结尾（「…Structural Performance of」）：这句话一定没说完。"""
    words = prev.split()
    return bool(words) and words[-1].casefold() in FUNCTION_TAIL


def _overlaps(s1, l1, s2, l2) -> bool:
    """Two lines share some stretch along the reading direction."""
    return s1 < s2 + l2 and s2 < s1 + l1


def _text_box(row):
    """The box of the row's body-size characters (native text), else its whole box: a large
    「*」 in a line does not make the line overlap the next one."""
    return row.get("body_box") or row["display_box"]


def _same_colour(a, b) -> bool:
    ca, cb = a.get("color"), b.get("color")
    return bool(ca) and bool(cb) and max(abs(x - y) for x, y in zip(ca, cb)) <= 0.08


def _runs_in(rows, i, j, peers, rot, tol) -> int | None:
    """Row ``i`` begins partway along a line whose start is where row ``j`` begins: a
    sentence that starts mid-line and wraps back to the left edge.  说明书第 7 页第 1 段：
    灰字「non-reflective black cloth or similar.」和图片后面，红字「You cannot commission the
    beam if the reflector can be」从行中间开始，折回行首的是「seen」。

    Returns the row that heads the line (left of ``i``), or None."""
    if not _same_colour(rows[i], rows[j]):
        return None
    si, ci, ti, _li = geo(rows[i]["display_box"], rot)
    sj = geo(rows[j]["display_box"], rot)[0]
    for k in peers:
        if k in (i, j):
            continue
        sk, ck, tk, lk = geo(rows[k]["display_box"], rot)
        if (abs((ck + tk / 2) - (ci + ti / 2)) <= 0.3 * ti and si - 6 * ti <= sk + lk <= si + 0.1 * ti
                and abs(sk - sj) <= tol):  # 隔得远的是表格的另一列（名单右边的「Chair: …」）
            # the line's own head may go on into j: then j is its next line, not ours
            if _same_colour(rows[k], rows[j]) and continues(rows[k]["source_text"], rows[j]["source_text"]):
                return None
            return k
    return None


def _column_end(rows, i, idx, rot) -> float | None:
    """Where the text column holding row ``i`` ends: the furthest end of the rows around it
    that share its stretch.  A column is at least three rows, two of them reaching its end; a
    stack of labels (「Plan de toiture」「Mur coupe feu 1 heure」「Détection automatique
    d'incendie」) has only its longest label there, and is not one."""
    si, ci, ti, li = geo(rows[i]["display_box"], rot)
    ends = [sk + lk for k in idx for sk, ck, _tk, lk in [geo(rows[k]["display_box"], rot)]
            if abs(ck - ci) <= 8 * ti and _overlaps(sk, lk, si, li)]
    if len(ends) < 3 or sum(end >= max(ends) - ti for end in ends) < 2:
        return None
    return max(ends)


def _wraps(rows, i, j, idx, rot, hang: bool = False) -> bool:
    """Row ``j`` is row ``i`` wrapped: ``i`` is a line of running text that filled the column
    (the first word of ``j`` would not fit after it) and did not end its sentence, and ``j`` is
    not a new item.  反馈 #34 参考文献：「…Whitaker (1978), Patterns of」下一行「Metropolitan
    Policing…」，以前不并，书名劈成两半各译一次（core.wrapped_lines）。"""
    prev, nxt = rows[i]["source_text"], rows[j]["source_text"].strip()
    if len(prev.split()) < 4 or not wrapped_text(prev, nxt, hanging_head=hang):
        return False
    end = _column_end(rows, i, idx, rot)
    if end is None:
        return False
    si, _ci, ti, li = geo(rows[i]["display_box"], rot)
    lj = geo(rows[j]["display_box"], rot)[3]
    return full(si + li, lj * len(first_word(nxt)) / len(nxt), end, ti)


#: 单独排成一截的项目符号（Word、幻灯片的符号字体常是私用区字符「\uf0b7」）
_LONE_BULLET = re.compile(r"[•·▪■□●○◦◆◇❖►▶➢➤✓✔*–—\-\ue000-\uf8ffo]")
#: 正文的一行至少这么多个字：表格里的短句长短差不多时，不能当成排满了折下来的正文
_PROSE_LINE_CHARS = 40


def _is_value(text: str) -> bool:
    """数值、单位这样的短字：不成词，或者带数字、最多一个词（「120.00 EUR」「15 days」）。"""
    return not is_prose(text) or (any(c.isdigit() for c in text) and sum(is_prose(word) for word in text.split()) <= 1)


#: 表格左边一列的短标签最多这么多个字
_LABEL_CHARS = 20


def _labelled_rows(rows, i, j, idx, peers, rot) -> bool:
    """同一列里挨着的至少三行，每行左边隔开一段都有自己的短标签（「Zone 1」「Zone 2」「Zone 3」），标签对齐成一列：
    是表格的几行，右边没有数值列也一样。标签自己是折下来的一句（小写开头，或上一行没说完）的不算。"""
    si, ci, ti, _li = geo(rows[i]["display_box"], rot)

    def label(k):
        sk, ck, tk, _lk = geo(rows[k]["display_box"], rot)
        left = [(sm + lm, sm, rows[m]["source_text"].strip()) for m in peers
                for sm, cm, tm, lm in [geo(rows[m]["display_box"], rot)]
                if abs((cm + tm / 2) - (ck + tk / 2)) <= 0.15 * tk and sm + lm <= sk]
        if not left or len(rows[k]["source_text"]) >= _PROSE_LINE_CHARS:
            return None
        end, start, text = max(left)
        return (start, text, sk - end) if len(text) <= _LABEL_CHARS and not text[:1].islower() else None

    def unfinished(text):  # 「Zone A」的「A」是编号，不是虚词
        last = text.split()[-1]
        return text.endswith((",", "-")) or (last.islower() and last in FUNCTION_TAIL)

    column = []
    for k in sorted((k for k in idx if abs(geo(rows[k]["display_box"], rot)[0] - si) <= 0.6 * ti
                     and abs(geo(rows[k]["display_box"], rot)[1] - ci) <= 8 * ti),
                    key=lambda k: geo(rows[k]["display_box"], rot)[1]):
        found = label(k)
        if found is None or (column and (abs(found[0] - column[-1][1][0]) > 0.6 * ti
                                         or unfinished(column[-1][1][1]))):
            if {i, j} <= {m for m, _f in column}:
                break
            column = []
        if found is not None:
            column.append((k, found))
    colons = all(text.endswith((":", "：")) for m, (_s, text, _g) in column if m in (i, j))  # 表单「Appearance: | …」，两行就够
    return (len(column) >= (2 if colons else 3) and {i, j} <= {m for m, _f in column}
            and max(gap for _m, (_s, _t, gap) in column) >= 2 * ti)


#: 一行开头的编码「K12.1」「M7」「FR-12」，或者「issued:」这样的标签
_OWN_HEAD = re.compile(r"([A-Z]{1,3}-?\d+(?:[.\-]\d+)*)\s+\S|([^\W\d_]{3,}):\s+\S")


def _own_heads(prev: str, nxt: str) -> bool:
    """两行各以自己的编码、或各以自己的标签开头：是清单里的两条。"""
    a, b = _OWN_HEAD.match(prev.strip()), _OWN_HEAD.match(nxt.strip())
    if a is None or b is None or a.lastindex != b.lastindex:
        return False
    return (a[1] or a[2]) != (b[1] or b[2])


def _separate_items(rows, i, j, idx, peers, rot) -> bool:
    """两行各是表格的一行、清单的一条，不是一段话折成的两行（并起来译文会挤到前几行，后面的数值旁边就空了）：
    下一行左边紧挨着自己的项目符号、编号；或者从同一处开始的三行，每行右边都有一个数值、单位（不成词的短字），
    上下对齐成一列。只有两行这样的不算：图纸上两行的标签「Salle de」「repos」右边碰巧也有两行尺寸。"""
    def beside(k):
        sk, ck, tk, lk = geo(rows[k]["display_box"], rot)
        for m in peers:
            sm, cm, tm, lm = geo(rows[m]["display_box"], rot)
            if m != k and abs((cm + tm / 2) - (ck + tk / 2)) <= 0.15 * tk and _is_value(rows[m]["source_text"]):
                yield sm, lm, rows[m]["source_text"].strip()

    text_i, text_j = rows[i]["source_text"].strip(), rows[j]["source_text"].strip()
    if text_i == text_j or _own_heads(text_i, text_j) or _labelled_rows(rows, i, j, idx, peers, rot):
        return True
    sj, _cj, tj, lj = geo(rows[j]["display_box"], rot)
    if any(s + length <= sj <= s + MAX_HANG * tj and (_LONE_BULLET.fullmatch(text) or starts_item(text + " "))
           for s, length, text in beside(j)):
        return True
    si, ci, ti, _li = geo(rows[i]["display_box"], rot)
    if (len(rows[i]["source_text"]) >= _PROSE_LINE_CHARS and rows[j]["source_text"].lstrip()[:1].islower()
            and geo(rows[j]["display_box"], rot)[1] - ci <= 1.1 * ti and _wraps(rows, i, j, idx, rot)):
        return False  # 行距紧、排满了折下来的正文，右边的数值是旁边另一张表的
    same = lambda a, b: abs(a[0] - b[0]) <= 0.6 * ti or abs(a[1] - b[1]) <= 0.6 * ti  # noqa: E731 - 左边或右边对齐

    def values(k):
        sk, _ck, _tk, lk = geo(rows[k]["display_box"], rot)
        return [(s, s + length, s - sk - lk) for s, length, _text in beside(k) if s >= sk + lk]

    # 两端对齐的一行被拆成几截时，右边那截离得近：至少有一行隔开两个行高才算另一列
    column = [(a, max(a[2], b[2])) for a in values(i) for b in values(j) if same(a, b)]
    return bool(column) and any(
        same(a, c) and max(gap, c[2]) >= 2 * ti
        for k in idx if k not in (i, j)
        for sk, ck, _tk, _lk in [geo(rows[k]["display_box"], rot)] if abs(sk - si) <= 0.6 * ti and abs(ck - ci) <= 8 * ti
        for c in values(k) for a, gap in column)


#: 一格里并成一条的几行短字：每行最多这么多个词，并起来最多这么多个字
CELL_STACK_WORDS = 3
CELL_STACK_CHARS = 60


def _cell_of(box, V, Hs):
    """横排文字所在的表格格子（左右竖线、上下横线都围着它）：(左, 上, 右, 下)，不在格子里为 None。"""
    x0, y0, x1, y1 = box
    t = y1 - y0
    lefts = [x for x, v0, v1 in V if x <= x0 + 0.3 * t and v0 <= y0 + 0.2 * t and v1 >= y1 - 0.2 * t]
    rights = [x for x, v0, v1 in V if x >= x1 - 0.3 * t and v0 <= y0 + 0.2 * t and v1 >= y1 - 0.2 * t]
    tops = [y for y, s0, s1 in Hs if y <= y0 + 0.3 * t and s0 <= x0 + 0.3 * t and s1 >= x1 - 0.3 * t]
    bottoms = [y for y, s0, s1 in Hs if y >= y1 - 0.3 * t and s0 <= x0 + 0.3 * t and s1 >= x1 - 0.3 * t]
    if not (lefts and rights and tops and bottoms):
        return None
    return round(max(lefts)), round(max(tops)), round(min(rights)), round(min(bottoms))


def _own_cells(rows, i, j, peers, V, Hs) -> bool:
    """上下两行各在表格同一列的一格里（格子最多比里面的字高出两行）：小写开头也不是上一格的下文。"""
    ci, cj = (_cell_of(rows[k]["display_box"], V, Hs) for k in (i, j))
    if ci is None or cj is None or ci == cj or (ci[0], ci[2]) != (cj[0], cj[2]):
        return False

    def snug(cell, k):
        height = rows[k]["display_box"][3] - rows[k]["display_box"][1]
        lines = sum(cell[0] < (b[0] + b[2]) / 2 < cell[2] and cell[1] < (b[1] + b[3]) / 2 < cell[3]
                    for b in (rows[m]["display_box"] for m in peers))
        return cell[3] - cell[1] <= (lines + 2) * height

    return snug(ci, i) and snug(cj, j)


def _cell_stacks(rows, V, Hs, find) -> list[list[int]]:
    """表格一格之内上下紧挨着摞起来的几行短字（表头「Prix / Unitaire / H.T en / Dhs」）：要并成一条的行号，每格一组。

    原位替换以前一行一条送去翻：「H.T en」没有三个字母以上的词，当成代号原样留着，「Prix」「Dhs」各翻各的，
    整格读不通（报价单 12-07；同一格经 Word 整格送，译成「未税单价（迪拉姆）」）。只并：同一格里的行全都并、
    都是横排的原生文字或同一种识别结果、不是公式、每行最多 3 个词、并起来不超过 60 个字、行与行贴着、
    没有以冒号分号结尾的行（那是「标签：值」）。"""
    if not V or not Hs:
        return []
    cells: dict = {}
    for i, row in enumerate(rows):
        if row.get("display_rotation", 0) != 0:
            continue
        cell = _cell_of(row["display_box"], V, Hs)
        if cell is not None:
            cells.setdefault(cell, []).append(i)
    stacks = []
    for members in cells.values():
        if len({find(i) for i in members}) < 2:
            continue
        members.sort(key=lambda i: rows[i]["display_box"][1])
        texts = [str(rows[i]["source_text"]).strip() for i in members]
        if (len({rows[i].get("origin") for i in members}) != 1 or any(rows[i].get("formula") for i in members)
                or any(len(text.split()) > CELL_STACK_WORDS or text.endswith((":", ";", "：", "；"))
                       or not any(c.isalpha() for c in text) for text in texts)
                or sum(len(text) for text in texts) > CELL_STACK_CHARS):
            continue
        boxes = [rows[i]["display_box"] for i in members]
        # 并排的几截（竖线没画全的表，一排表头落在同一个大格里）不是摞着的几行
        if any(not -0.5 <= (b[1] - a[3]) / min(a[3] - a[1], b[3] - b[1]) <= 0.8 for a, b in zip(boxes, boxes[1:])):
            continue
        stacks.append(members)
    return stacks


def group_paragraphs(rows, V, Hs):
    """Join consecutive prose lines of one paragraph (same start, tight gap; a hanging
    indent below a paragraph's first line)."""
    by_rot: dict = {}
    for i, r in enumerate(rows):
        by_rot.setdefault(r["display_rotation"], []).append(i)
    parent = list(range(len(rows)))
    run_in_heads: dict = {}  # first row of a sentence begun mid-line -> the row before it on that line
    joined_below: set = set()  # rows joined to a row above them: not a paragraph's first line
    hang_heads: set = set()  # first lines of a hanging indent: they say nothing about the alignment

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    from core.internal_switches import PDF_INPLACE_TOC_ENTRIES, is_enabled

    toc_entries = is_enabled(PDF_INPLACE_TOC_ENTRIES)
    for rot, idx in by_rot.items():
        idx = [i for i in idx if is_prose(rows[i]["source_text"])]
        idx.sort(key=lambda i: geo(rows[i]["display_box"], rot)[1])
        for n, i in enumerate(idx):
            si, ci, ti, li = geo(rows[i]["display_box"], rot)
            _bs, bci, bti, _bl = geo(_text_box(rows[i]), rot)
            passed: list[tuple] = []
            run_in = None
            joined = False
            for j in idx[n + 1:]:
                sj, cj, tj, lj = geo(rows[j]["display_box"], rot)
                gap = cj - (ci + ti)
                if gap > 1.0 * max(ti, tj):
                    break
                # 不隔着另一行往下接：第 7 页「7. The next screen is」和「you are receiving…」
                # 中间夹着一行红字「Pre-alignment sets up…」，后两行才是一段
                between = any(ck > ci + 0.5 * ti and _overlaps(sk, lk, si, li) and _overlaps(sk, lk, sj, lj)
                              for sk, ck, _tk, lk in passed)
                passed.append((sj, cj, tj, lj))
                if between:
                    continue
                nxt = rows[j]["source_text"]
                if toc_entries and entry_starts(rows[i]["source_text"], nxt):
                    continue
                lower_next = nxt.lstrip(" .")[:1].islower() and any(
                    len(w) >= 3 and _known(w) for w in re.findall(r"[^\W\d_]+", nxt))
                lo_r, hi_r = (0.6, 1.7) if lower_next else (0.75, 1.33)  # glyph boxes include descenders
                # 整行的框或只算正文字号那些字的框，有一种合得上就行：第 7 页第 6 段那行里一个
                # 20 pt 的「*」把行框往下撑了 11 pt，和下一行「the enter key to continue.」
                # 重叠太多，原来接不上
                _bs, bcj, btj, _bl = geo(_text_box(rows[j]), rot)
                if not any(g >= -0.3 * t and lo_r <= tn / t <= hi_r
                           for g, t, tn in ((gap, ti, tj), (bcj - (bci + bti), bti, btj))):
                    continue
                # left-aligned or centred stacks ('Salle de' / 'repos')
                # a line that plainly continues the sentence may sit a little off
                tol = max((1.0 if lower_next else 0.6) * ti, 6)
                same_start = abs(si - sj) <= tol
                same_centre = abs((si + li / 2) - (sj + lj / 2)) <= tol
                if rows[i]["origin"] != rows[j]["origin"]:
                    continue
                # 单独排的公式（比旁边那行话窄得多）和下面「where α_T is …」那段话不是一段（公式照原样留着，
                # 话要翻）；排满一行的行内公式还是这段话的一行
                if bool(rows[i].get("formula")) != bool(rows[j].get("formula")):
                    formula_len, text_len = (li, lj) if rows[i].get("formula") else (lj, li)
                    if formula_len < 0.9 * text_len:
                        continue
                aligned = same_start or same_centre
                # 悬挂缩进：段的第一行顶格，折下来的几行缩进（参考文献、编号列表）
                # 以虚词结尾的一行，下一行缩进得再远些也是折下来的（目录「Appendix B Inspection of」下一行在标题下面）
                dangling = toc_entries and _dangling(rows[i]["source_text"])
                hang_like = not same_start and i not in joined_below and (
                    hanging(si, sj, ti) or (dangling and 0.5 * ti <= sj - si <= DANGLING_HANG * ti))
                hang = hang_like and not aligned
                head = None
                if not aligned and not hang:
                    head = None if run_in is not None else _runs_in(rows, i, j, by_rot[rot], rot, tol)
                    if head is None:
                        continue
                # 一段正文的各行用同一种字体：设备手册屏幕框里的按键名「Press」（打字机体）
                # 不是下面那段正文（窄体）的第一行
                fi, fj = set(rows[i].get("font_families") or ()), set(rows[j].get("font_families") or ())
                if fi and fj and not fi & fj:
                    continue
                # a full-width rule (table border) separates the lines -- except
                # when the next line plainly runs on in lower case: on plans,
                # walls and slab edges often pass between the two lines of a label
                if not lower_next and _rule_between(rows[i]["display_box"], rows[j]["display_box"], rot, V, Hs):
                    continue
                # 缩进的下一行只在上一行排满了时才是折下来的；对齐的下一行接着上一句，或上一行排满了没在句末结束
                if not ((_wraps(rows, i, j, idx, rot, hang=True) or dangling) if hang
                        else continues(rows[i]["source_text"], rows[j]["source_text"])
                        or _wraps(rows, i, j, idx, rot)):
                    continue
                if _separate_items(rows, i, j, idx, by_rot[rot], rot) or (rot == 0 and _own_cells(rows, i, j, idx, V, Hs)):
                    continue
                if not aligned and not hang:
                    run_in = (j, head)  # taken only if nothing lines up below the row itself
                    continue
                # only chain the line directly below (first match)
                if find(j) == j and sum(find(k) == find(i) for k in idx) >= 1:
                    parent[j] = find(i)
                    joined_below.add(j)
                    # 两行都排满了的一条（「124. …」「out a Sword…」）中线也对得上，照样是悬挂缩进
                    if hang or (hang_like and _wraps(rows, i, j, idx, rot, hang=True)):
                        hang_heads.add(i)
                    joined = True
                    break
            # …and only if nothing on the next line sits under the row itself (a second
            # column going on below it)
            if run_in is not None and not joined and find(run_in[0]) == run_in[0] and not any(
                    _overlaps(sm, lm, si, li) and abs(cm - rj[1]) <= 0.5 * rj[2]
                    for rj in [geo(rows[run_in[0]]["display_box"], rot)]
                    for m in by_rot[rot] if m not in (i, run_in[0])
                    for sm, cm, _tm, lm in [geo(rows[m]["display_box"], rot)]):
                parent[run_in[0]] = find(i)
                joined_below.add(run_in[0])
                run_in_heads[i] = run_in[1]
    for members in _cell_stacks(rows, V, Hs, find):
        for j in members[1:]:
            parent[find(j)] = find(members[0])
            joined_below.add(j)
    groups: dict = {}
    for i in range(len(rows)):
        groups.setdefault(find(i), []).append(i)
    out = []
    for g in groups.values():
        if len(g) == 1:
            out.append(rows[g[0]])
            continue
        rot = rows[g[0]]["display_rotation"]
        g.sort(key=lambda i: geo(rows[i]["display_box"], rot)[1])
        mem = [rows[i] for i in g]
        boxes = [m["display_box"] for m in mem]
        scores = [m["ocr_score"] for m in mem if m.get("ocr_score") is not None]
        out.append({**mem[0],
                    "source_text": " ".join(m["source_text"] for m in mem),
                    "display_box": [min(b[0] for b in boxes), min(b[1] for b in boxes),
                                    max(b[2] for b in boxes), max(b[3] for b in boxes)],
                    "line_boxes": boxes, "line_texts": [m["source_text"] for m in mem],
                    # a sentence that began mid-line: its first line says nothing about the alignment
                    "line_align": _stack_align([geo(b, rot) for b in boxes][
                        1 if g[0] in run_in_heads or g[0] in hang_heads else 0:]),
                    # the row it follows on its first line: once that row is translated (「Implication.」
                    # → 「蕴含。」), this one may start right after it instead of leaving the gap
                    **({"run_in_after": rows[run_in_heads[g[0]]]["display_box"]} if g[0] in run_in_heads else {}),
                    "formula": all(m.get("formula") for m in mem),
                    **({"math_atoms": atoms} if (atoms := [a for m in mem for a in (m.get("math_atoms") or [])])
                       else {}),
                    "ocr_score": (sum(scores) / len(scores)) if scores else None,
                    "words": [w for m in mem for w in (m.get("words") or [])] or None, "source_passes": sorted({p for m in mem for p in m["source_passes"]})})
    for r in out:
        r.pop("body_box", None)  # only for joining lines; the row's box is display_box
    return out


# ------------------------------------------------------------- missed lines

def _small_paths(page: fitz.Page, dpi: float):
    """Every drawing path with its display-px box (for glyph-level re-reading)."""
    k = dpi / 72.0
    rm = page.rotation_matrix
    out = []
    for d in page.get_drawings():
        r = d["rect"] * rm
        out.append((fitz.Rect(r.x0 * k, r.y0 * k, r.x1 * k, r.y1 * k), d))
    return out


def _render_paths(page: fitz.Page, drawings, clip_page: fitz.Rect, zoom: float) -> Image.Image:
    """Render only the given paths, in black, on an empty page of the same size."""
    doc = fitz.open()
    tp = doc.new_page(width=page.rect.width, height=page.rect.height)
    if page.rotation:
        tp.set_rotation(page.rotation)
    for d in drawings:
        sh = tp.new_shape()
        for it in d["items"]:
            if it[0] == "l":
                sh.draw_line(it[1], it[2])
            elif it[0] == "c":
                sh.draw_bezier(it[1], it[2], it[3], it[4])
            elif it[0] == "re":
                sh.draw_rect(it[1])
            elif it[0] == "qu":
                sh.draw_quad(it[1])
        filled = d.get("fill") is not None
        sh.finish(color=(0, 0, 0) if d.get("color") is not None else None, fill=(0, 0, 0) if filled else None,
                  width=max(0.3, float(d.get("width") or 0.3)), closePath=bool(d.get("closePath")),
                  even_odd=bool(d.get("even_odd")))
        sh.commit()
    pix = tp.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=clip_page, alpha=False)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")
    doc.close()
    return img


def _solid_block(path, t) -> bool:
    """Filled squares (column marks, hatching blocks) are not letters."""
    r, d = path
    return (d.get("fill") is not None and len(d["items"]) <= 2 and all(it[0] in ("re", "qu") for it in d["items"])
            and min(r.width, r.height) > 0.35 * t)


def _main_run(glyphs, lo, hi, t):
    """Keep the run of strokes that sits under/over the label, not distant marks."""
    if not glyphs:
        return glyphs
    glyphs = sorted(glyphs, key=lambda g: g[0].x0)
    runs, cur, right = [], [glyphs[0]], glyphs[0][0].x1
    for g in glyphs[1:]:
        if g[0].x0 - right > 1.2 * t:
            runs.append(cur)
            cur = []
        cur.append(g)
        right = max(right, g[0].x1)
    runs.append(cur)
    keep = [g for run in runs
            if min(hi, max(x[0].x1 for x in run)) - max(lo, min(x[0].x0 for x in run)) > 0 for g in run]
    return keep


_LEX = None


def _lexicon():
    global _LEX
    if _LEX is None:
        from .classify import lexicon
        _LEX = lexicon("fr") | lexicon("en")  # plausibility only, never used to rewrite words
    return _LEX


def _good_read(r) -> bool:
    """A read with at least one real source-language word of 4+ letters."""
    if r.get("origin") == "native":
        return True
    if (r.get("ocr_score") or 0) < 0.6:
        return False
    from .classify import lexicon, strip_accents
    fr = lexicon("fr")
    return any(len(w) >= 4 and strip_accents(w.casefold()) in fr for w in re.findall(r"[^\W\d_]+", r["source_text"]))


def _known(w: str) -> bool:
    from .classify import strip_accents
    return strip_accents(re.sub(r"[^\w]", "", w).casefold()) in _lexicon()


def reocr_neighbours(page: fitz.Page, rows: list[dict], dpi: float, langs: str,
                     exe: str = "tesseract") -> list[dict]:
    """Second look at the line just below/above each recognised label.

    A label's second line is often missed because a wall or dimension line
    runs through it.  If glyph-sized strokes sit there and no row covers them,
    those strokes alone (long lines left out) are rendered at double
    resolution and read as one line.  Only readable words are kept.
    """
    paths = _small_paths(page, dpi)
    grid: dict = {}
    G = 200
    for i, (r, _d) in enumerate(paths):
        for gx in range(int(r.x0) // G, int(r.x1) // G + 1):
            for gy in range(int(r.y0) // G, int(r.y1) // G + 1):
                grid.setdefault((gx, gy), []).append(i)
    def solid(r):  # reads that count as text; weak junk reads must not hide a line
        return r.get("origin") == "native" or ((r.get("ocr_score") or 0) >= 0.6 and any(
            sum(c.isalnum() for c in w) >= 3 for w in r["source_text"].split()))
    boxes = [fitz.Rect(r["display_box"]) for r in rows if solid(r)]
    found: list[dict] = []
    seen_bands: list[fitz.Rect] = []
    for r in rows:
        if r.get("origin") != "ocr" or r["display_rotation"] != 0 or (r.get("ocr_score") or 0) < 0.6:
            continue
        if not any(sum(c.isalpha() for c in w) >= 3 for w in r["source_text"].split()):
            continue
        x0, y0, x1, y1 = r["display_box"]
        t = y1 - y0
        ln = x1 - x0
        for sign in (1, -1):
            if sign > 0:   # the line below, room for descenders
                band = fitz.Rect(x0 - 0.2 * ln, y1 + 0.05 * t, x1 + 0.2 * ln, y1 + 1.7 * t)
            else:
                band = fitz.Rect(x0 - 0.2 * ln, y0 - 1.7 * t, x1 + 0.2 * ln, y0 - 0.05 * t)
            if any(band.intersects(sb) and (band & sb).get_area() > 0.5 * band.get_area() for sb in seen_bands):
                continue
            cand = set()
            for gx in range(int(band.x0) // G, int(band.x1) // G + 1):
                for gy in range(int(band.y0) // G, int(band.y1) // G + 1):
                    cand.update(grid.get((gx, gy), []))
            glyphs = [paths[i] for i in cand if band.contains(paths[i][0]) and max(paths[i][0].width, paths[i][0].height) <= 1.6 * t
                      and not _solid_block(paths[i], t)]
            glyphs = _main_run(glyphs, x0, x1, t)
            if len(glyphs) < 4:
                continue
            gb = fitz.Rect(glyphs[0][0])
            for g, _ in glyphs[1:]:
                gb |= g
            # a real reading already sits on these strokes: leave it alone
            if any(gb.intersects(fitz.Rect(o["display_box"])) and (gb & fitz.Rect(o["display_box"])).height >= 0.5 * gb.height
                   and _good_read(o) for o in rows):
                continue
            seen_bands.append(band)
            clip = fitz.Rect([v * 72 / dpi for v in (gb.x0 - 4, gb.y0 - 4, gb.x1 + 4, gb.y1 + 4)]) * page.derotation_matrix
            img = _render_paths(page, [d for _, d in glyphs], clip, 2 * dpi / 72)
            res = subprocess.run([exe, "stdin", "stdout", "--psm", "7", "-l", langs, "tsv"], creationflags=_NO_WINDOW,
                                 input=png_bytes(img), capture_output=True, **tesseract_options(exe))
            words = []
            for line in res.stdout.decode("utf-8", "replace").splitlines()[1:]:
                a = line.split("\t")
                if len(a) >= 12 and a[11].strip() and float(a[10]) >= 0:
                    words.append((a[11], float(a[10]) / 100))
            # stray marks around the line ('M', '=') are not part of it
            words = [(w, sc) for w, sc in words if sum(c.isalnum() for c in w) >= 2 or sc >= 0.5]
            while words and sum(c.isalnum() for c in words[0][0]) <= 1:
                words = words[1:]   # single marks at either end belong to the drawing
            while words and sum(c.isalnum() for c in words[-1][0]) <= 2 and not words[-1][0].isdigit():
                words = words[:-1]
            longw = [(w, sc) for w, sc in words if sum(c.isalpha() for c in w) >= 4]
            if not longw:
                continue
            known = sum(_known(w) for w, _ in longw)
            score = sum(sc for _, sc in longw) / len(longw)
            junk = sum(1 for w, _ in words if not _known(w) and sum(c.isalpha() for c in w) >= 3)
            if known * 2 < len(longw) or score < 0.45 or junk > known:
                continue
            text = norm_text(" ".join(w for w, _ in words))
            nb = [round(v, 1) for v in (gb.x0, gb.y0, gb.x1, gb.y1)]
            found.append({"origin": "ocr", "source_text": clean_leaders(text), "display_box": nb, "display_rotation": 0,
                          "words": None, "ocr_score": score, "source_passes": ["neighbour_reocr"],
                          "reocr_of": r["source_text"]})
            boxes.append(fitz.Rect(nb))
    return found


# ------------------------------------------------------------- main

# Outline lettering is read from a sharper raster than the rest of the page uses: on
# real drawings 300 dpi found faint grey and small labels that 200 dpi missed (Chinese
# lines read right 87.7% -> 90.6%).  A sheet larger than A0 is read a little coarser so
# the raster stays under OCR_MAX_PIXELS (the reader peaked at about 0.8 GB there).
OCR_DPI = 300.0
OCR_MAX_PIXELS = 150e6


def ocr_resolution(page, dpi: float, ocr_dpi: float = OCR_DPI) -> float:
    """The resolution the reader sees ``page`` at: ``ocr_dpi``, capped by size, never below ``dpi``."""
    inches = max(1e-6, page.rect.width / 72 * page.rect.height / 72)
    return max(dpi, min(ocr_dpi, math.sqrt(OCR_MAX_PIXELS / inches)))


def scale_rows(rows: list[dict], k: float) -> list[dict]:
    """Reader rows from a raster ``k`` times this one's resolution, in this one's pixels."""
    if abs(k - 1.0) < 1e-9:
        return rows
    for r in rows:
        r["display_box"] = [v * k for v in r["display_box"]]
        for w in r.get("words") or []:
            w["box"] = [round(v * k, 1) for v in w["box"]]
    return rows


def read_outlines(page, dpi: float, reader: Callable[..., list[dict]],
                  progress: Callable[[int, int], None] | None = None, ocr_dpi: float = OCR_DPI) -> list[dict]:
    """``reader`` rows of ``page`` read at ``ocr_resolution`` and returned in ``dpi`` pixels."""
    res = ocr_resolution(page, dpi, ocr_dpi)
    pix = page.get_pixmap(matrix=fitz.Matrix(res / 72, res / 72), colorspace=fitz.csGRAY, alpha=False)
    gray = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    del pix
    return scale_rows(reader(gray, progress), dpi / res)


def run(source: Path, out_dir: Path, dpi: float, langs: str, rotations, workers: int,
        tesseract: str | None = "tesseract", progress: Callable[[int, int], None] | None = None,
        reader: Callable[..., list[dict]] | None = None, ocr_dpi: float = OCR_DPI,
        form_fields_apart: bool = False) -> dict:
    """Rows for page 1 of ``source``.  Outline lettering is read by ``reader``
    (``reader(gray, progress) -> rows``: the PP-OCR models of the text recognition
    component, Chinese, Japanese and Latin script; see core.pdf_vector.cjk_ocr) when given,
    else by ``tesseract``; with neither only the native text layer is read (outline
    lettering is then counted, not translated).  ``progress(done, total)``
    follows the OCR tiles.  ``form_fields_apart``: the page is read as if it had no form,
    and what is filled in the form follows as rows marked ``form_field``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(source)
    if len(doc) != 1:
        raise ValueError(f"single-page drawings only (got {len(doc)} pages)")
    page = doc[0]
    form_rows: list[dict] = []
    if form_fields_apart:
        form = only_form_fields(source)
        form_rows = native_rows(form[0], dpi)
        doc = without_form_fields(source)
        page = doc[0]
    nat = native_rows(page, dpi)
    garbled_native = False
    if nat and (reader is not None or tesseract):
        from .classify import assess_text_layer_health

        health = assess_text_layer_health(" ".join(str(r.get("source_text") or "") for r in nat))
        if health.is_garbled:
            # 伪乱码文本层不送模型，也不从光栅图上抹掉，交由 OCR 识别可见字形。
            nat = []
            garbled_native = True
    # OCR raster without the native text layer, so nothing is read twice
    tmp = without_form_fields(source) if form_fields_apart else fitz.open(source)
    tp = tmp[0]
    marks = [fitz.Rect(ln["bbox"]) for ln in watermark_lines(tp.get_text("rawdict"))] if nat else []
    if nat:
        keep_text_when_redacting(tp)
    for mark in marks:  # 文字层的字本来就都要去掉（文字层乱码、正文留给识别的页 nat 是空的，不去）
        tp.add_redact_annot(mark, fill=False)
    for r in nat:
        rr = fitz.Rect([v * 72 / dpi for v in r["display_box"]]) * tp.derotation_matrix
        tp.add_redact_annot(rr, fill=False)
    if nat:
        tp.apply_redactions(images=0, graphics=0, text=0)
    ir = (tp.rect * fitz.Matrix(dpi / 72, dpi / 72)).irect
    size = [ir.width, ir.height]
    if reader is not None:
        raw = read_outlines(tp, dpi, reader, progress, ocr_dpi)
    elif tesseract:
        pix = tp.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), alpha=False)
        gray = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")
        raw = ocr_rows(gray, langs, rotations, workers, tesseract, progress)
    else:
        raw = []
    tmp.close()
    ocr, dropped = dedup(raw)
    V, Hs = rules(page, dpi)
    if reader is not None:
        ocr = join_spaced_cjk(ocr, nat, V, Hs)
    ocr, n_split = split_at_rules(ocr, V, Hs)
    # the second look at missed lines is Tesseract's (Latin script, French / English word lists)
    extra = reocr_neighbours(page, nat + ocr, dpi, langs, tesseract) if tesseract and reader is None else []
    if extra:
        # weak reads of the same strokes give way to the clean second look
        eb = [fitz.Rect(e["display_box"]) for e in extra]
        def covered(r):
            b = fitz.Rect(r["display_box"])
            return any(b.intersects(x) and (b & x).get_area() >= 0.5 * max(b.get_area(), 1) for x in eb)
        def partial(r):  # a junk fragment of the line that the second look read whole
            b = fitz.Rect(r["display_box"])
            return not _good_read(r) and any(b.intersects(x) and (b & x).get_area() >= 0.7 * max(b.get_area(), 1)
                                             and len(r["source_text"]) < len(e["source_text"]) for x, e in zip(eb, extra))
        ocr = [r for r in ocr if not ((((r.get("ocr_score") or 0) < 0.6 or not any(
            sum(c.isalpha() for c in w) >= 3 for w in r["source_text"].split())) and covered(r)) or partial(r))]
    ocr += extra
    rows = group_paragraphs(nat + ocr, V, Hs)
    rows += [dict(r, form_field=True) for r in group_paragraphs(form_rows, V, Hs)]
    rows.sort(key=lambda r: (r["display_box"][1], r["display_box"][0]))
    for i, r in enumerate(rows, 1):
        r["id"] = f"R{i:04d}"
    info = {
        "source": str(source), "source_sha256": sha256(source), "dpi": dpi, "langs": langs,
        "ocr": bool(tesseract or reader is not None),
        "ocr_engine": "ppocr" if reader is not None else "tesseract" if tesseract else "",
        "garbled_text_layer": garbled_native,
        "page_rect": list(page.rect), "page_rotation": page.rotation,
        "display_size_px": size,
        "counts": {"native_lines": len(nat), "ocr_raw": len(raw), "ocr_dedup_dropped": dropped,
                   "ocr_after_dedup": len(ocr), "split_at_rules": n_split, "neighbour_reocr_added": len(extra), "rows": len(rows),
                   "paragraphs": sum(1 for r in rows if r.get("line_boxes")),
                   "by_rotation": {str(k): sum(r["display_rotation"] == k for r in rows) for k in (0, 90, 180, 270)},
                   "vertical_rules": len(V), "horizontal_rules": len(Hs)},
        "rows": rows,
    }
    write_json(out_dir / "rows.json", info)
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--dpi", type=float, default=200)
    ap.add_argument("--langs", default="fra+eng")
    ap.add_argument("--rotations", default="0,90,270")
    ap.add_argument("--workers", type=int, default=max(2, (os.cpu_count() or 4) - 2))
    a = ap.parse_args()
    info = run(a.source, a.out_dir, a.dpi, a.langs, tuple(int(x) for x in a.rotations.split(",")), a.workers)
    print(info["counts"])


if __name__ == "__main__":
    main()
