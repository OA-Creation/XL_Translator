"""句中公式原样搬过去（PDF 原位替换）。

LaTeX 论文的句子里夹着小公式：「设毕渥数 Bi = h_eq H/k，特征值 λ_n 满足 …」。整句擦掉、用译文字体重写
以后，下标、斜体、字母上的点都没了，写出来是「Bi = heqH/k」「λn」「αd」，读者分不出哪个是下标，和旁边
原样留着的整行公式也对不上（README 样本论文，2026-12-04）。

做法：读原文时记下每一行里用数学字体（CMMI、CMSY、Cambria Math …）排的一小块（「公式块」）和它在页面上的
位置；写译文时在译文里找到照抄的这块字，那里不用译文字体写，而是把原文那一小块按原样（同样的字形、下标、
字号）贴过来，跟着译文的字号缩放。送去翻译的文字不变，所以译文不变；译文里找不到（模型改写了）的公式块
照旧用译文字体写。

只管横排、页面没有旋转的行。
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter

from core.formats.pdf.pdf_layers import copy_page
from core.formats.pdf.pdf_text_operators import keep_text_when_redacting

from .common import fitz
from .fonts import text_runs

# 写译文时每个公式块占一个私用区字符（宽度另算，画的时候换成原文那一块）
SLOT_BASE = 0xE000
SLOT_RE = re.compile("[\\ue000-\\ue0ff]")
# 折行用：公式块的占位字自成一截，前后都能断（「Bi = heqH/k」以前在空格处能断，换成一个字以后不能和
# 旁边的字粘成一截宽过一行）
_CJK = "\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef"
SLOT_TOKEN_RE = re.compile(rf"[{_CJK}\ue000-\ue0ff]|[^\s{_CJK}\ue000-\ue0ff]+|\s+", re.S)
_TEX_ROMAN = re.compile(r"(?:CMR|CMBX|CMTI|LMRoman)\d*(?:-\w+)?")
_SUBSET = re.compile(r"^[A-Z]{6}\+")
_WORDLIKE = re.compile(r"[^\W_]")


def _family(font: str) -> str:
    return _SUBSET.sub("", font or "")


def atoms_of_piece(piece, drawings=()) -> list[dict]:
    """一行（一截）字里的公式块：连着的数学字体的字，加上夹在中间、正文以外字体（TeX 罗马体等）的数字、
    括号、函数名。正文用 TeX 罗马体排的论文，罗马体就是正文，不算进公式块。

    返回 [{"text", "clip", "base", "size"}]：clip 是这一块在页面上的范围（pt，未旋转页面），base 是这一行
    的基线，size 是这一行正文的字号。``drawings``：页面上的线（外框）；公式块里的细横线（「∆T」上的横线、
    小分数线）算进这一块。"""
    from core.math_words import is_math_font

    inked = [(c, b, s) for c, b, s in piece if not c.isspace()]
    if not inked:
        return []
    non_math = Counter(_family(s.get("font")) for _c, _b, s in inked if not is_math_font(s.get("font") or ""))
    if not non_math:
        return []  # 整截都是公式：整行公式原样留着，不用这里
    body_font = non_math.most_common(1)[0][0]
    sizes = Counter(round(s["size"], 1) for c, _b, s in inked if _family(s.get("font")) == body_font)
    body_size = sizes.most_common(1)[0][0]
    body_bases = Counter(round(s["origin"][1], 1) for _c, _b, s in inked
                         if _family(s.get("font")) == body_font and "origin" in s)
    if not body_bases:
        return []
    base = body_bases.most_common(1)[0][0]

    def kind(ch, span) -> str:
        font = span.get("font") or ""
        if is_math_font(font):
            return "M"
        family = _family(font)
        if family != body_font and _TEX_ROMAN.fullmatch(family):
            return "R"
        return "B"

    runs: list[list] = []
    cur: list = []
    pending_space: list = []
    for ch, box, span in piece:
        # 两端对齐撑开的大空当（「R =」在行尾、「8.314」在下一行）：公式块在这里断开，译文里两边多半挨着写
        if cur and not ch.isspace() and box.x0 - cur[-1][1].x1 > 0.6 * body_size:
            runs.append(cur)
            cur, pending_space = [], []
        if ch.isspace():
            if cur:
                pending_space.append((ch, box, span))
            continue
        k = kind(ch, span)
        if k == "B":
            if cur:
                runs.append(cur)
            cur, pending_space = [], []
            continue
        cur.extend(pending_space)
        pending_space = []
        cur.append((ch, box, span, k))
    if cur:
        runs.append(cur)

    out = []
    for run in runs:
        marks = [x for x in run if not x[0].isspace()]
        if not any(x[3] == "M" for x in marks):
            continue
        text = "".join(x[0] for x in run).strip()
        if not text:
            continue
        ink = fitz.Rect()
        for _ch, box, span, _k in marks:
            oy = span.get("origin", (0, box.y1))[1]
            size = span["size"]
            ink |= fitz.Rect(box.x0, oy - 0.8 * size, box.x1, oy + 0.25 * size)
        clip = fitz.Rect(ink)
        # 不碰上一行和下一行
        clip.y0 = max(clip.y0, base - 0.95 * body_size)
        clip.y1 = min(clip.y1, base + 0.4 * body_size)
        ink = fitz.Rect(clip)
        rules = []
        for rule in drawings:
            near = 0.3 * body_size
            if (rule.height < 0.15 * body_size and rule.x0 >= clip.x0 - near and rule.x1 <= clip.x1 + near
                    and rule.y0 >= base - 1.1 * body_size and rule.y1 <= base + 0.4 * body_size):
                # 横线的外框没有高度，并进来要按两个角算（并一个空框不起作用）；再留出线宽
                clip.include_point(fitz.Point(rule.x0, rule.y0 - 0.5))
                clip.include_point(fitz.Point(rule.x1, rule.y1 + 0.5))
                rules.append([round(v, 2) for v in (rule.x0, rule.y0, rule.x1, rule.y1)])
        if clip.is_empty:
            continue
        # clip：贴过去的范围（含横线）；ink：公式的字所在（留哪些字只看它，横线往旁边伸出去的那点不算）；
        # rules：并进来的横线（原处要删掉的只有这些）
        out.append({"text": text, "clip": [round(v, 2) for v in (clip.x0, clip.y0, clip.x1, clip.y1)],
                    "ink": [round(v, 2) for v in (ink.x0, ink.y0, ink.x1, ink.y1)], "rules": rules,
                    "base": round(base, 2), "size": body_size})
    return out


# ------------------------------------------------------------------ finding them in the translation

def _skeleton(text: str) -> list[tuple[str, int]]:
    """(比较用的字, 在原串里的位置)：统一写法（NFKC），去掉空白和附加符号（字母上的点）。"""
    out = []
    for i, ch in enumerate(text):
        for c in unicodedata.normalize("NFKC", ch):
            if c.isspace() or unicodedata.combining(c):
                continue
            out.append((c, i))
    return out


def _is_alnum(ch: str) -> bool:
    return bool(_WORDLIKE.match(ch)) and not ("㐀" <= ch <= "鿿")


def _is_latin(ch: str) -> bool:
    return bool(ch) and ch.isascii() and ch.isalnum()


def locate(translation: str, atoms: list[dict]) -> list[tuple[int, int, int]]:
    """译文里照抄的公式块：[(开始, 结束, 第几块)]，按在译文里的先后，互不重叠。

    译文的语序和原文不一样（「厚度为 H 的板内温度 T(z, t)」），所以每块都从头找，长的先找，同样的块各占
    一处。比较时不看空格和字母上的点（模型常把「̇Q」写成「Q̇」、把「Bi = heqH/k」写成「Bi=heqH/k」）。
    字母数字开头或结尾的块，前后不能紧挨着别的字母数字（「c」不能找到「cm」里去）。找不到的块不管。"""
    sk = _skeleton(translation)
    chars = "".join(c for c, _i in sk)
    taken = [False] * len(chars)
    found: list[tuple[int, int, int]] = []
    needles = [(n, "".join(c for c, _i in _skeleton(atom["text"]))) for n, atom in enumerate(atoms)]
    for n, needle in sorted(needles, key=lambda x: (-len(x[1]), x[0])):
        if not needle:
            continue
        at = 0
        while True:
            hit = chars.find(needle, at)
            if hit < 0:
                break
            end = hit + len(needle)
            at = hit + 1
            if any(taken[hit:end]):
                continue
            before = chars[hit - 1] if hit > 0 else ""
            after = chars[end] if end < len(chars) else ""
            # 只在原串里紧挨着时才算挨着（中间有空格就不算）
            touch_before = before and sk[hit - 1][1] == sk[hit][1] - 1
            touch_after = after and sk[end][1] == sk[end - 1][1] + 1
            if ((touch_before and _is_alnum(before) and _is_alnum(needle[0]))
                    or (touch_after and _is_alnum(after) and _is_alnum(needle[-1]))):
                continue
            if len(needle) == 1 and _is_alnum(needle) and (_is_latin(before) or _is_latin(after)):
                # 单个字母（c、k、H）：两边隔着空格也不能是拉丁字母，不然多半是单位或没译的词
                # （「W/(m K)」里的 K），这样的块不贴，照旧用译文字体写
                continue
            start_i = sk[hit][1]
            end_i = sk[end - 1][1] + 1
            # 带上紧跟（或紧挨在前面）的附加符号
            while end_i < len(translation) and unicodedata.combining(translation[end_i]):
                end_i += 1
            while start_i > 0 and unicodedata.combining(translation[start_i - 1]):
                start_i -= 1
            taken[hit:end] = [True] * (end - hit)
            found.append((start_i, end_i, n))
            break
    return sorted(found)


def with_slots(translation: str, atoms: list[dict]) -> tuple[str, dict[str, dict]]:
    """把找到的公式块换成私用区字符；返回 (新的译文, {字符: 公式块})。"""
    spans = locate(translation, atoms)
    if not spans:
        return translation, {}
    out, slots, last = [], {}, 0
    for k, (s, e, n) in enumerate(spans):
        if k >= 0x100:
            break
        if s < last:  # 两块挨着、附加符号算进了前一块
            continue
        ch = chr(SLOT_BASE + k)
        out.append(translation[last:s])
        out.append(ch)
        slots[ch] = atoms[n]
        last = e
    out.append(translation[last:])
    return "".join(out), slots


# ------------------------------------------------------------------ measuring and drawing

class SlotFont:
    """译文字体，量宽度时公式块按原文宽度（跟着字号缩放）算。``target`` 是这一行 100 % 的字号。"""

    def __init__(self, font, slots: dict[str, dict], target: float, em: float | None = None):
        self.font = font
        self.slots = slots
        self.target = target
        # 译文 100 % 字号 target 对应原文字号 em（全大写标签写小一点时 target < em）
        self.ratio = target / em if em else 1.0

    def scale(self, ch: str, fontsize: float) -> float:
        """公式块跟着译文缩放：译文和公式块按原文里正文和公式的比例来（原文正文字号是这块所在行的）。"""
        return fontsize / (self.slots[ch]["size"] * self.ratio)

    def __getattr__(self, name):
        return getattr(self.font, name)

    def slot_width(self, ch: str, fontsize: float) -> float:
        x0, _y0, x1, _y1 = self.slots[ch]["clip"]
        return (x1 - x0) * self.scale(ch, fontsize)

    def text_length(self, text: str, fontsize: float = 11) -> float:
        plain = SLOT_RE.sub("", text)
        width = self.font.text_length(plain, fontsize=fontsize) if plain else 0.0
        return width + sum(self.slot_width(ch, fontsize) for ch in SLOT_RE.findall(text) if ch in self.slots)


def _keep_only(page, clips: list, inks: list) -> None:
    """页面上只留 ``inks`` 里的字和 ``clips`` 里的线：别的字、线、图片全删掉。"""
    raw = page.get_text("rawdict", flags=fitz.TEXT_PRESERVE_WHITESPACE)
    # 要删的字按行连成一段一段，每段一个很扁的删除框（一个字一个框，一页几千个，要两分钟）
    runs: list[list[float]] = []
    for block in raw["blocks"]:
        for line in block.get("lines", []):
            run = None
            for span in line["spans"]:
                y = round(span["origin"][1] - 0.3 * span["size"], 1)
                for ch in span["chars"]:
                    x = (ch["bbox"][0] + ch["bbox"][2]) / 2
                    if any(c.contains(fitz.Point(x, y)) for c in inks):
                        run = None
                        continue
                    if run is not None and run[2] == y:
                        run[1] = x
                    else:
                        run = [x, x, y]
                        runs.append(run)
    keep_text_when_redacting(page)
    for x0, x1, y in runs:
        page.add_redact_annot(fitz.Rect(x0 - 0.05, y - 0.05, x1 + 0.05, y + 0.05), fill=False)

    def inside(rect) -> bool:  # 横线的外框没有高度，按两个角算
        return any(c.contains(rect.tl) and c.contains(rect.br) for c in clips)

    pictures = [fitz.Rect(info["bbox"]) for info in page.get_image_info()]
    for rect in pictures:
        page.add_redact_annot(rect, fill=False)
    if runs or pictures:
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_REMOVE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                              text=fitz.PDF_REDACT_TEXT_REMOVE)
    others = [fitz.Rect(d["rect"]) for d in page.get_drawings() if not inside(fitz.Rect(d["rect"]))]
    for rect in others:
        page.add_redact_annot(rect + (-0.5, -0.5, 0.5, 0.5), fill=False)
    if others:
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                              graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED, text=fitz.PDF_REDACT_TEXT_NONE)


def formula_source(source, atoms: list[dict]):
    """每个公式块一页：原文页的副本，只留这一块里的字和线，别的全删掉。贴过去的一块里只有它自己，
    译文 PDF 里不会藏着看不见的原文、整页的线和图片。第几页记在公式块的 ``_page`` 上。"""
    clips = [fitz.Rect(a["clip"]) for a in atoms]
    inks = [fitz.Rect(a.get("ink") or a["clip"]) for a in atoms]
    # 先删成只剩所有公式块的一页（原文页字多，这一步删得最多），再每块复制一页删掉别的块
    doc = fitz.open()
    copy_page(source, 0, doc)
    _keep_only(doc[0], clips, inks)
    for n, atom in enumerate(atoms):
        if n:
            doc.fullcopy_page(0)
        atom["_page"] = n
    for n, (clip, ink) in enumerate(zip(clips, inks)):
        _keep_only(doc[n], [clip], [ink])
    return doc


def draw_line(page, font_name: str, font: SlotFont, line: str, fs: float, point, color,
              squeeze: float, formulas) -> None:
    """横排一行：译文字体写字，遇到公式块就把原文那一块贴上（基线对齐）。``point`` 是基线起点（pt）。"""
    x = point.x
    for part in re.split(f"({SLOT_RE.pattern})", line):
        if not part:
            continue
        if SLOT_RE.fullmatch(part) and part in font.slots:
            atom = font.slots[part]
            x0, y0, x1, y1 = atom["clip"]
            base = atom["base"]
            scale = font.scale(part, fs)
            w = (x1 - x0) * scale * squeeze
            rect = fitz.Rect(x, point.y + (y0 - base) * scale, x + w, point.y + (y1 - base) * scale)
            page.show_pdf_page(rect, formulas, atom.get("_page", 0), clip=fitz.Rect(x0, y0, x1, y1), keep_proportion=False,
                               overlay=True)
            x += w
            continue
        for run, size, rise in text_runs(font, part):
            at = fitz.Point(x, point.y - rise * fs)
            morph = (at, fitz.Matrix(squeeze, 1)) if squeeze < 0.999 else None
            page.insert_text(at, run, fontname=font_name, fontsize=fs * size, color=color, overlay=True, morph=morph)
            x += font.font.text_length(run, fontsize=fs * size) * squeeze
