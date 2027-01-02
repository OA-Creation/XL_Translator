"""Shared geometry and IO helpers for the vector-preserving PDF shadow pipeline.

Coordinate spaces used throughout the pipeline:

* display px  -- pixels of the page rendered as the viewer sees it (page
  rotation applied) at ``dpi``.  OCR runs here.
* display pt  -- the same space in PDF points (px * 72 / dpi).
* page pt     -- PyMuPDF's unrotated page space; every drawing/redaction/text
  insertion call takes this space.  ``display_pt * page.derotation_matrix``.

Text direction is stored as the *display* rotation, counter-clockwise degrees
in which the text advances on screen: 0 = left->right, 90 = bottom->top,
180 = right->left (upside down), 270 = top->bottom.  ``insert_rotate`` turns
that into the ``rotate=`` argument of ``page.insert_text`` for any page
rotation (verified by tests/test_geometry.py on all 16 combinations).
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path

from core.formats.pdf.pdf_component import lazy_fitz

# PyMuPDF 来自「PDF 处理组件」，第一次用到 fitz.xxx 时才加载（见 core.pdf_component）；
# 没装组件时本包照样能 import，只是原位替换用不了。
fitz = lazy_fitz()

# unit advance vector and glyph-up vector in display space (y grows downward)
_ADV = {0: (1.0, 0.0), 90: (0.0, -1.0), 180: (-1.0, 0.0), 270: (0.0, 1.0)}
_UP = {0: (0.0, -1.0), 90: (-1.0, 0.0), 180: (0.0, 1.0), 270: (1.0, 0.0)}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# 控制字符不是字，什么也不画：有的 PDF 把编号列表「1.」后面的制表位写成 \x07，
# 占一个空格宽。当成字留着，译文里也会带着，写回时字体里找不到它，整段被跳过。
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def is_blank(ch: str) -> bool:
    """空白或控制字符：不算这一行上的字。"""
    return ch.isspace() or _CONTROL.fullmatch(ch) is not None


def clean_text(s: str) -> str:
    """Text as written on the page: control characters and runs of spaces tidied, nothing
    else changed (full-width Chinese punctuation 「，：（）」 stays full width)."""
    s = _CONTROL.sub(" ", str(s or ""))
    return re.sub(r"\s+", " ", s).strip()


# 挨着数字的上标和分数不拆成普通数字：「48¹」会成「481」，「10⁵」成「105」，「1½」成「11⁄2」。
# 别处的照旧拆开（「m²」成「m2」）。
_MARKS = "[\u00b2\u00b3\u00b9\u2070\u2074-\u207b\u00bc-\u00be\u2150-\u215e]+"
_NUMBER_MARKS = re.compile(rf"(?<=\d)[.,]?{_MARKS}(?:[,–-]{_MARKS})*|{_MARKS}(?=\d)")
SUPERSCRIPTS = str.maketrans("0123456789-\u2212", "⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁻")
PLAIN_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")


def norm_text(s: str) -> str:
    parts, last = [], 0
    s = str(s or "")
    for m in _NUMBER_MARKS.finditer(s):
        parts += [unicodedata.normalize("NFKC", s[last:m.start()]), m.group()]
        last = m.end()
    s = "".join([*parts, unicodedata.normalize("NFKC", s[last:])]).replace("’", "'")
    s = _CONTROL.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


#: 排在数字右上角、整段都是这样的小字才算上标：脚注号「12」「1)」「1,2」「3–5」、次方「5」「-3」；公差「+0.2」不算。
_RAISED = re.compile(r"[-\u2212]?\d+(?:[,–-]\d+)*[),]?")


def raise_digits(ln) -> None:
    """紧跟在数后面、排成上标的小号数字换成上标字符（「48」右上角的「1」、「10」的「5」次方）：这一行接成
    文字以后字号和高低都没了，和前面的数会连成另一个数「481」「105」。

    只有这一条按位置认的规则：原位替换读原文、检查译文页（core.pdf_babeldoc_check）比数字都用它。"""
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


def raised_lines(page, wanted):
    """一页上每一行的各截字（rawdict），右上角的数字已换成上标字符；``wanted`` 不要的那几截不算。"""
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
    for block in page.get_text("rawdict", flags=flags).get("blocks", []):
        for line in block.get("lines", []):
            spans = [span for span in line.get("spans", []) if wanted(span)]
            if spans:
                raise_digits(dict(line, spans=spans))
                yield spans


def geo(box, rot):
    """A line's box along its own direction ``rot``: (start, cross_pos, thick, length)."""
    x0, y0, x1, y1 = box
    if rot == 0:
        return x0, y0, y1 - y0, x1 - x0      # start, cross_pos, thick, length
    if rot == 180:
        return -x1, -y1, y1 - y0, x1 - x0
    if rot == 90:
        return -y1, x0, x1 - x0, y1 - y0
    return y0, -x1, x1 - x0, y1 - y0


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def px_to_display_pt(box, dpi: float) -> fitz.Rect:
    k = 72.0 / dpi
    return fitz.Rect(*(float(v) * k for v in box))


def display_pt_to_page(rect: fitz.Rect, page: fitz.Page) -> fitz.Rect:
    return fitz.Rect(rect) * page.derotation_matrix


def display_point_to_page(pt: fitz.Point, page: fitz.Page) -> fitz.Point:
    return fitz.Point(pt) * page.derotation_matrix


def insert_rotate(display_rotation: int, page_rotation: int) -> int:
    return (int(display_rotation) + int(page_rotation)) % 360


def adv_up(display_rotation: int):
    r = int(display_rotation) % 360
    return _ADV[r], _UP[r]


NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")


# 译成西文时日期常写成「24 mars 2026」「24/03/2026」「24.03.2026」。核对数字时把这几种
# 写法拆成日、月、年三个数：紧挨着数字的月份名按月份的数字算（离数字远的同形词 mai、
# may 不算），03 与 3 算同一个数，「2026年3月24日」才对得上。
_MONTH_NAMES = (
    ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
     "novembre", "décembre"),
    ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"),
    ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
     "noviembre", "diciembre"),
    ("januar", "februar", "märz", "april", "mai", "juni", "juli", "august", "september", "oktober",
     "november", "dezember"),
    ("gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre",
     "novembre", "dicembre"),
    ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
     "novembro", "dezembro"),
)
MONTHS = {name: index for names in _MONTH_NAMES for index, name in enumerate(names, 1)}
MONTHS.update({"fevrier": 2, "aout": 8, "decembre": 12, "marz": 3, "marco": 3,
               "jan": 1, "janv": 1, "feb": 2, "fév": 2, "févr": 2, "fev": 2, "mar": 3, "apr": 4, "avr": 4,
               "jun": 6, "jul": 7, "juil": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11,
               "dec": 12, "déc": 12})
_MONTH_RE = re.compile(r"(?<![^\W\d_])(" + "|".join(sorted(map(re.escape, MONTHS), key=len, reverse=True))
                       + r")\.?(?![^\W\d_])", re.IGNORECASE)
_HSPACE = r"[^\S\r\n\f\v]"
_DATE_SEP = rf"(?:{_HSPACE}|[.,/-])*"
# 月份词前后紧挨着的日（1..31）或 4 位年：不跨换行（防「Page 2\nMay…」），不拆小数
_DATE_BEFORE_RE = re.compile(
    rf"(?<!\d)(?<!\d[.,])(0?[1-9]|[12]\d|3[01]|\d{{4}})((?:er|st|nd|rd|th)?{_DATE_SEP})\Z",
    re.IGNORECASE,
)
_DATE_AFTER_RE = re.compile(
    rf"^({_DATE_SEP})(0?[1-9]|[12]\d|3[01]|\d{{4}})(?:er|st|nd|rd|th)?(?!(?:\d|[.,]\d))",
    re.IGNORECASE,
)
_NUMERIC_DATE_RE = re.compile(r"(?<!\d)(?<!\d[.,])(\d{1,4})([./-])(\d{1,2})\2(\d{1,4})(?!(?:\d|[.,]\d))")
_CN_DATE_DIGITS: dict[str, int] = {
    "零": 0, "〇": 0, "○": 0, "0": 0, "O": 0, "o": 0,
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_DATE_CHAR_RE = re.compile(r"[零〇○一二三四五六七八九十廿]")
_CN_DATE_YEAR_PART = r"(?:[零〇○0Oo一二三四五六七八九]{4}|\d{2,4})"
_CN_DATE_MONTH_PART = r"(?:十[一二]|[零〇○]?[一二三四五六七八九]|十|\d{1,2})"
_CN_DATE_DAY_PART = r"(?:二十[一二三四五六七八九]?|三十一?|廿[一二三四五六七八九]?|一?十[一二三四五六七八九]?|[零〇○]?[一二三四五六七八九]|\d{1,2})"
_CN_DATE_RE = re.compile(
    rf"(?:(?<![\d零〇○一二三四五六七八九十廿])({_CN_DATE_YEAR_PART})({_HSPACE}*年{_HSPACE}*))?"
    rf"(?<![\d零〇○一二三四五六七八九十廿])({_CN_DATE_MONTH_PART})({_HSPACE}*月)"
    rf"(?:({_HSPACE}*)({_CN_DATE_DAY_PART})({_HSPACE}*日))?"
)
_CJK_DATE_RE = re.compile(
    rf"(?:(?<!\d)(?<!\d[.,])(\d{{2,4}})({_HSPACE}*[年년]{_HSPACE}*))?"
    rf"(?<!\d)(?<!\d[.,])(\d{{1,2}})({_HSPACE}*[月월])"
    rf"(?:({_HSPACE}*)(\d{{1,2}})({_HSPACE}*[日일]))?"
)


def _strip_date_zero(part: str) -> str:
    return part[1:] if len(part) == 2 and part[0] == "0" and part[1] != "0" else part


def _parse_cn_date_year(token: str) -> str | None:
    if token.isdigit():
        return token
    if len(token) == 4 and all(ch in _CN_DATE_DIGITS for ch in token):
        return "".join(str(_CN_DATE_DIGITS[ch]) for ch in token)
    return None


def _parse_cn_date_int(token: str, *, low: int, high: int) -> str | None:
    if token.isdigit():
        val = int(token)
    elif token in _CN_DATE_DIGITS:
        val = _CN_DATE_DIGITS[token]
    elif len(token) == 2 and token[0] in "零〇○" and token[1] in _CN_DATE_DIGITS:
        val = _CN_DATE_DIGITS[token[1]]
    elif token.startswith("廿"):
        tail = token[1:]
        if not tail:
            val = 20
        elif tail in _CN_DATE_DIGITS:
            val = 20 + _CN_DATE_DIGITS[tail]
        else:
            return None
    elif "十" in token:
        head, tail = token.split("十", 1)
        tens = 1 if not head else _CN_DATE_DIGITS.get(head, -1)
        ones = 0 if not tail else _CN_DATE_DIGITS.get(tail, -1)
        if tens < 1 or ones < 0:
            return None
        val = tens * 10 + ones
    else:
        return None
    return str(val) if low <= val <= high else None


def _replace_cn_date(m: re.Match[str]) -> str:
    year, y_sep, month, m_sep, d_space, day, d_sep = m.groups()
    if year is None and day is None:
        return m.group(0)
    if not _CN_DATE_CHAR_RE.search(m.group(0)):
        return m.group(0)
    y_str = _parse_cn_date_year(year) if year is not None else None
    m_str = _parse_cn_date_int(month, low=1, high=12)
    d_str = _parse_cn_date_int(day, low=1, high=31) if day is not None else None
    if m_str is None or (year is not None and y_str is None) or (day is not None and d_str is None):
        return m.group(0)
    out = f"{y_str}{y_sep}" if y_str is not None else ""
    out += f"{m_str}{m_sep}"
    if d_str is not None:
        out += f"{d_space}{d_str}{d_sep}"
    return out


def _month_numbers(s: str) -> str:
    parts: list[str] = []
    cursor = 0
    for m in _MONTH_RE.finditer(s):
        if m.start() < cursor:
            continue
        prefix = s[cursor:m.start()]
        before = _DATE_BEFORE_RE.search(prefix)
        after = _DATE_AFTER_RE.match(s[m.end():])
        word = m.group(1)
        if not after:
            if not before:
                continue
            # 英文情态动词「may」常紧跟在章节/编号后（如「Section 3 may apply」「1. May be omitted」）：
            # 后面没数字时，只把首字母大写的「May」且前面不带句点序号的当月份。
            if word.lower() == "may" and (word != "May" or before.group(2).lstrip().startswith(".")):
                continue
        if before:
            day = _strip_date_zero(before.group(1))
            parts.append(prefix[:before.start(1)] + day + prefix[before.end(1):])
        else:
            parts.append(prefix)
        parts.append(f" {MONTHS[word.lower()]} ")
        cursor = m.end()
        if after:
            stripped = _strip_date_zero(after.group(2))
            if stripped != after.group(2):
                parts.append(after.group(1) + stripped)
                cursor = m.end() + after.end(2)
    parts.append(s[cursor:])
    return "".join(parts)


def _replace_numeric_date(m: re.Match[str]) -> str:
    return f"{_strip_date_zero(m.group(1))} {_strip_date_zero(m.group(3))} {_strip_date_zero(m.group(4))}"


def _replace_cjk_date(m: re.Match[str]) -> str:
    year, y_sep, month, m_sep, d_space, day, d_sep = m.groups()
    if year is None and day is None:
        return m.group(0)
    out = f"{year}{y_sep}" if year is not None else ""
    out += f"{_strip_date_zero(month)}{m_sep}"
    if day is not None:
        out += f"{d_space}{_strip_date_zero(day)}{d_sep}"
    return out


def normalize_cn_dates(s: str) -> str:
    """将中文汉字日期（如「二〇二四年三月十四日」「二O二四年三月十四日」）规整为阿拉伯数字年月日。"""
    return _CN_DATE_RE.sub(_replace_cn_date, str(s or ""))


def normalize_dates(s: str) -> str:
    """把常见日期写法归一成不含前导零的年/月/日数字（不改非日期里的前导零和小数）。

    「06 décembre 2026」「December 06, 2026」「06/12/2026」「2026 年 12 月 06 日」
    「二〇二四年三月十四日」「2026年12月6日」归一后都含同样的数字，非日期编号（如「SFID 02」）保持原样。"""
    text = _month_numbers(str(s or ""))
    text = _NUMERIC_DATE_RE.sub(_replace_numeric_date, text)
    text = normalize_cn_dates(text)
    return _CJK_DATE_RE.sub(_replace_cjk_date, text)


_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬", "01234567890123456789.,")


def numbers(s: str, *, dates: bool = False) -> list[str]:
    """Numbers in ``s``; a decimal comma counts as a decimal point (French 1,5 = 1.5).

    ``dates``: dates count as day, month and year whatever way they are written,
    so 「2026年3月24日」, 「24 mars 2026」 and 「24/03/2026」 hold the same numbers."""
    # 上标、分数单独算一个数，不和前面的数接在一起
    text = re.sub(_MARKS, lambda m: f" {m.group()} ", str(s or ""))
    text = unicodedata.normalize("NFKC", text).translate(_ARABIC_DIGITS)
    if not dates:
        return [n.replace(",", ".") for n in NUMBER_RE.findall(text)]
    text = normalize_dates(text)
    return [n.replace(",", ".") if any(c in n for c in ".,") else (n.lstrip("0") or "0")
            for n in NUMBER_RE.findall(text)]


def join_words(words: list[dict]) -> str:
    """Words of one line back into text.  Tesseract's words are separated by spaces;
    PP-OCR's carry ``sp`` (Chinese and Japanese characters are words of their own,
    written without spaces)."""
    out = ""
    for w in words:
        if out and w.get("sp", True):
            out += " "
        out += w["text"]
    return out
