"""按目标语言的排印规则（细则第十一节 Q7，按第十节写成语言方向的规则包）。

法文问号、冒号、分号、感叹号前的空格和书名号 « » 里的空格；英文、法文里混进来的全角标点；
中文里紧跟汉字的半角标点。这些是确定性的，不调模型。

**规则写得保守，只改有把握的：**

- 网址、邮箱、Windows 路径、反引号里的代码、受保护片段标记 ``⟦n⟧`` 整段不碰；
  行内格式标记 ``<g1>`` ``</g1>`` 原样留着，判断前后文字时跳过它们；
- 一处要改的地方所在的那个词（前后到空白为止）在原文里原样出现过，就不改
  （例如原文里的品牌名「Yahoo!」）；译文和原文完全一样（没翻）时整条不改；
- 全角换半角只换夹在拉丁文字中间的：往两边找最近的字母或数字，哪边是中日韩文字就不换；
- 成对的符号（« »、括号、引号）只在配得上对时才动；
- 文字里本来就有私用区字符时整条不改（判断时要借用这一段码位）。

**规则包的样子**（细则 10.1 的登记项）：每条规则有名字、一句话说明、接入点、来历、默认开关；
规则包按目标语言分，包里的规则顺序是明写的。接进各格式流程的那一步在 ``core.typography_step``：
⑥ 修复的最后一步，所有改写译文的工序之后、关键信息核对之前；内部开关「排印规则」，2026-12-03
尺子量过后默认开（细则 13.1、第十一节 Q7）。

本模块只收文字和语言代码，不出现任何文件格式的名字（细则 14.3 第 9 条）。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html.entities import html5

from core import typography_tables as T

#: 判断时借用的私用区码位：行内格式标记（透明，判断前后文字时跳过）和整段不碰的片段（当成一个拉丁词）。
_MARK_BASE = 0xE000
_OPAQUE_BASE = 0xE400
_PUA_END = 0xE800
_PUA_RE = re.compile("[-]")

#: 行内格式标记。
_MARK_RE = re.compile(r"</?\s*g\s*\d+\s*>", re.IGNORECASE)
#: 代表空格的字符代码。标点前、书名号里已经写了它就不再补空格：连同挨着的标点一起不碰。
_SPACE_CODE = r"&(?:nbsp|thinsp|ensp|emsp|#0*(?:160|8239|8201)|#x0*(?:a0|202f|2009));"
#: 整段不碰的片段。顺序：标记、反引号代码、HTML 字符代码（&nbsp;、&lt;）、表情短名（:tada:）、网址、邮箱、Windows 路径。
_OPAQUE_RE = re.compile(
    r"⟦\s*\d+\s*⟧"
    r"|`[^`\n]+`"
    rf"|«?{_SPACE_CODE}[»;:!?]*"
    r"|&(?:[a-z][a-z0-9]+|#[0-9]+|#x[0-9a-f]+);"
    r"|(?<![\w:]):[a-z][a-z0-9_+-]*:(?![\w:])"
    r"|(?:https?|ftp|file)://[^\s<>\"«»]*[^\s<>\"«».,;:!?'’)\]]"
    r"|www\.[^\s<>\"«»]*[^\s<>\"«».,;:!?'’)\]]"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?<![A-Za-z])[A-Za-z]:\\[^\s<>\"«»]*",
    re.IGNORECASE,
)

_MAX_PASSES = 3

HOOK_REPAIR = "⑥ 修复：定稿前的确定性归一（排在数字检查、关键信息核对之前）"
ORIGIN_Q7 = "细则第十一节 Q7（2026-12-03）：按目标语言的排印规则做程序归一"


# ---------------------------------------------------------------- 字符分类


def _is_cjk_letter(ch: str) -> bool:
    o = ord(ch)
    return (
        0x4E00 <= o <= 0x9FFF
        or 0x3400 <= o <= 0x4DBF
        or 0xF900 <= o <= 0xFAFF
        or 0x20000 <= o <= 0x3134F
        or 0x3040 <= o <= 0x30FF  # 假名
        or 0x31F0 <= o <= 0x31FF
        or 0x3100 <= o <= 0x312F  # 注音
        or 0xAC00 <= o <= 0xD7AF  # 韩文
        or 0x1100 <= o <= 0x11FF
        or 0x3130 <= o <= 0x318F
    )


def _is_mark(ch: str) -> bool:
    return _MARK_BASE <= ord(ch) < _OPAQUE_BASE


def _is_opaque(ch: str) -> bool:
    return _OPAQUE_BASE <= ord(ch) < _PUA_END


def _is_fullwidth_alnum(ch: str) -> bool:
    o = ord(ch)
    return 0xFF10 <= o <= 0xFF19 or 0xFF21 <= o <= 0xFF3A or 0xFF41 <= o <= 0xFF5A


def _is_word(ch: str) -> bool:
    """字母或数字（任何文字），整段不碰的片段也算。"""
    return _is_opaque(ch) or ch.isalnum()


def _is_latin_word(ch: str) -> bool:
    return _is_opaque(ch) or _is_fullwidth_alnum(ch) or (ch.isalnum() and not _is_cjk_letter(ch))


def _nearest_word(s: str, i: int, step: int) -> str | None:
    """从 ``i`` 往一个方向找最近的字母或数字（跳过空白、标点、格式标记）。"""
    j = i + step
    while 0 <= j < len(s):
        ch = s[j]
        if _is_word(ch) or _is_fullwidth_alnum(ch):
            return ch
        j += step
    return None


def _next_visible(s: str, i: int) -> int:
    """``i`` 右边第一个不是格式标记的字符的位置；没有就是 ``len(s)``。"""
    j = i + 1
    while j < len(s) and _is_mark(s[j]):
        j += 1
    return j


# ---------------------------------------------------------------- 遮住、还原


@dataclass
class _Masked:
    text: str
    pieces: list[str] = field(default_factory=list)

    def restore(self, s: str) -> str:
        if not self.pieces:
            return s
        return _PUA_RE.sub(lambda m: self._piece(m.group(0)), s)

    def _piece(self, ch: str) -> str:
        o = ord(ch)
        index = o - _MARK_BASE if o < _OPAQUE_BASE else o - _OPAQUE_BASE
        return self.pieces[index]


def _only_looks_like_a_code(piece: str) -> bool:
    """「P&ID;」是缩写加分号，不是字符代码：名字要真有这个代码才算（分大小写）。"""
    return piece.startswith("&") and piece[1:2] != "#" and piece[1:piece.index(";") + 1] not in html5


def _mask(text: str) -> _Masked | None:
    masked = _Masked(text)
    marks: list[tuple[int, int, bool]] = [(m.start(), m.end(), True) for m in _MARK_RE.finditer(text)]
    opaque = [(m.start(), m.end(), False) for m in _OPAQUE_RE.finditer(text) if not _only_looks_like_a_code(m.group())]
    spans = sorted(marks + opaque)
    if not spans:
        return masked
    if len(spans) > _OPAQUE_BASE - _MARK_BASE:
        return None
    out: list[str] = []
    pos = 0
    for start, end, is_mark in spans:
        if start < pos:  # 和前一段重叠（例如网址里带着标记）：前一段已经盖住了
            continue
        out.append(text[pos:start])
        index = len(masked.pieces)
        masked.pieces.append(text[start:end])
        out.append(chr((_MARK_BASE if is_mark else _OPAQUE_BASE) + index))
        pos = end
    out.append(text[pos:])
    masked.text = "".join(out)
    return masked


# ---------------------------------------------------------------- 规则


@dataclass
class _Context:
    """一条译文在规则之间共用的东西：原文，用来判断「这个词在原文里原样出现过」。"""

    source: str
    masked: _Masked

    def token_in_source(self, s: str, i: int) -> bool:
        if not self.source:
            return False
        start = i
        while start > 0 and not s[start - 1].isspace():
            start -= 1
        end = i + 1
        while end < len(s) and not s[end].isspace():
            end += 1
        token = self.masked.restore(s[start:end])
        return bool(token) and token in self.source


RuleFix = Callable[[str, "_Context", str], "tuple[str, int]"]


@dataclass(frozen=True)
class TypographyRule:
    """规则包里的一条规则（细则 10.1 的登记项）。"""

    name: str
    summary: str
    fix: RuleFix
    hook: str = HOOK_REPAIR
    origin: str = ORIGIN_Q7
    #: 接进流程时的默认值。现在还没接，接的时候统一由内部开关「排印规则」管（细则 13.1）。
    default_on: bool = False


@dataclass(frozen=True)
class TypographyPack:
    """一种目标语言的规则包，规则按顺序跑。"""

    language: str
    rules: tuple[TypographyRule, ...]
    #: 顺序上的依赖，写明原因（细则 10.2）。
    order_note: str = ""


@dataclass(frozen=True)
class TypographyResult:
    text: str
    #: 每条规则改了几处，只列改过的，按规则顺序。
    hits: tuple[tuple[str, int], ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.hits)


# ---- 全角换半角（英文、法文）


def _fix_fullwidth(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    out: list[str] = []
    count = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if _is_fullwidth_alnum(ch):
            ascii_ch = chr(ord(ch) - 0xFEE0)
        else:
            ascii_ch = T.FULLWIDTH_TO_ASCII.get(ch, "")
        if not ascii_ch:
            out.append(ch)
            i += 1
            continue
        left = _nearest_word(s, i, -1)
        right = _nearest_word(s, i, 1)
        if (
            (left is None and right is None)
            or (left is not None and not _is_latin_word(left))
            or (right is not None and not _is_latin_word(right))
            or ctx.token_in_source(s, i)
        ):
            out.append(ch)
            i += 1
            continue
        count += 1
        if ascii_ch in T.ASCII_NO_SPACE_BEFORE:
            k = len(out)
            while k > 0 and out[k - 1] == " ":
                k -= 1
            # 空格前是网址、邮箱时留着空格，免得标点粘到网址上被当成网址的一部分。
            if not (k > 0 and _is_opaque(out[k - 1])):
                del out[k:]
        prev = out[-1] if out else ""
        if ascii_ch in "([" and prev and (_is_word(prev) or prev in ")]"):
            out.append(" ")
        out.append(ascii_ch)
        nxt_i = _next_visible(s, i)
        nxt = s[nxt_i] if nxt_i < n else ""
        if _needs_space_after(ascii_ch, prev, nxt):
            out.append(" ")
        i += 1
    return "".join(out), count


def _needs_space_after(ascii_ch: str, prev: str, nxt: str) -> bool:
    """全角标点换成半角后，后面要不要补一个空格（全角标点自带的那点空白换成真空格）。"""
    if not nxt or nxt.isspace():
        return False
    word_next = _is_word(nxt) or _is_fullwidth_alnum(nxt)
    if ascii_ch in ")]":
        return word_next
    if ascii_ch not in T.ASCII_SPACE_AFTER:
        return False
    if nxt.isdigit() or ("\uff10" <= nxt <= "\uff19"):
        # 1，000 → 1,000；10：30 → 10:30；3。5 不补。字母后面跟数字才补：「items，3」→「items, 3」。
        return ascii_ch != "." and not (prev and prev.isdigit())
    if ascii_ch == ".":
        return word_next and (nxt.isupper() or _is_opaque(nxt) or "\uff21" <= nxt <= "\uff3a")
    return nxt not in T.ASCII_NO_SPACE_AFTER


def _alternating(s: str, opener: str, closer: str) -> bool:
    """开、关符号一开一关地交替出现（没有套着的、没有落单的），才算配得上对。"""
    expect_open = True
    for ch in s:
        if ch == opener or ch == closer:
            if (ch == opener) != expect_open:
                return False
            expect_open = not expect_open
    return expect_open


# ---- 中日文引号、书名号换成目标语言的（英文、法文）


def _fix_cjk_quotes(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    pairs = T.CJK_QUOTE_PAIRS.get(lang, {})
    count = 0
    for opener, (new_open, new_close) in pairs.items():
        closer = T.CJK_QUOTE_CLOSERS[opener]
        if not _alternating(s, opener, closer):
            continue
        pattern = re.compile(re.escape(opener) + "([^" + re.escape(opener + closer) + "\n]*)" + re.escape(closer))

        def repl(m: re.Match[str], new_open: str = new_open, new_close: str = new_close, cur: str = s) -> str:
            nonlocal count
            inner = m.group(1)
            outside = (_nearest_word(cur, m.start(), -1), _nearest_word(cur, m.end() - 1, 1))
            if (
                not inner.strip()
                or any(_is_cjk_letter(c) for c in inner)
                or any(c is not None and not _is_latin_word(c) for c in outside)
                or ctx.token_in_source(cur, m.start())
            ):
                return m.group(0)
            count += 1
            return new_open + inner + new_close

        s = pattern.sub(repl, s)
    return s, count


# ---- 法文标点前的空格


def _fix_french_punct_space(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    out: list[str] = []
    count = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch not in T.FR_SPACED_PUNCT:
            out.append(ch)
            i += 1
            continue
        # 一串连着的标点（「?!」）当一处，只在最前面放空格。
        j = i
        while j < n and s[j] in T.FR_SPACED_PUNCT:
            j += 1
        cluster = s[i:j]
        nxt_i = j
        while nxt_i < n and _is_mark(s[nxt_i]):
            nxt_i += 1
        nxt = s[nxt_i] if nxt_i < n else ""
        # 左边：先跳过空格，再看是什么字。
        k = len(out)
        while k > 0 and (out[k - 1] in T.FR_REPLACEABLE_SPACES or out[k - 1] in T.FR_ACCEPTED_SPACES):
            k -= 1
        gap = "".join(out[k:])
        left_i = k - 1
        while left_i >= 0 and _is_mark(out[left_i]):
            left_i -= 1
        left = out[left_i] if left_i >= 0 else ""
        ok = (
            (nxt == "" or nxt.isspace() or nxt in T.FR_PUNCT_FOLLOWERS)
            and (left != "" and left != "\n")
            and (_is_word(left) or left in T.FR_PUNCT_LEFT_OK)
            and not (":" in cluster and len(cluster) > 1)
            and gap not in T.FR_ACCEPTED_SPACES
            and "\n" not in gap
            # 原文里原样有的「Yahoo!」这类名字不动。只看 ! ?：「Note:」「Date:」这类词英法同形，
            # 原文里有不说明是专名，照样要改。
            and not (("!" in cluster or "?" in cluster) and ctx.token_in_source(s, i))
        )
        if ok:
            del out[k:]
            out.append(T.FR_SPACE)
            count += 1
        out.extend(cluster)
        i = j
    return "".join(out), count


# ---- 法文书名号 « » 里面的空格

_GUILLEMET_RE = re.compile("«([    ]*)([^«»\n]*?)([    ]*)»")


def _fix_french_guillemets(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    if not _alternating(s, "«", "»"):
        return s, 0
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        lead, inner, trail = m.groups()
        if not inner.strip() or ctx.token_in_source(s, m.start()):
            return m.group(0)
        new_lead = lead if lead in T.FR_ACCEPTED_SPACES else T.FR_SPACE
        new_trail = trail if trail in T.FR_ACCEPTED_SPACES else T.FR_SPACE
        if new_lead == lead and new_trail == trail:
            return m.group(0)
        count += 1
        return "«" + new_lead + inner + new_trail + "»"

    return _GUILLEMET_RE.sub(repl, s), count


# ---- 中文：括号、引号、半角标点、多余空格


def _cjk_left(ch: str) -> bool:
    return bool(ch) and (_is_cjk_letter(ch) or ch in T.CJK_CLOSERS)


_PAREN_RE = re.compile(r"\(([^()\n]*)\)")


def _fix_cjk_parens(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    if not _alternating(s, "(", ")"):
        return s, 0
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        inner = m.group(1)
        if not any(_is_cjk_letter(c) for c in inner) or ctx.token_in_source(s, m.start()):
            return m.group(0)
        count += 1
        return "（" + inner.strip(" ") + "）"

    # 括号外和汉字之间的空格由最后一条「去空格」收拾。
    return _PAREN_RE.sub(repl, s), count


_STRAIGHT_QUOTE_RE = re.compile(r'"([^"\n]*)"')


def _fix_cjk_straight_quotes(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    quotes = T.CJK_DOUBLE_QUOTES.get(lang)
    total = s.count('"')
    if not quotes or total < 2 or total % 2:
        return s, 0
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        inner = m.group(1)
        before = s[m.start() - 1] if m.start() > 0 else ""
        after = s[m.end()] if m.end() < len(s) else ""
        if (
            not inner
            or inner[0].isspace()
            or inner[-1].isspace()
            or not any(_is_cjk_letter(c) for c in inner)
            or (before and _is_latin_word(before))  # 3" 这类英寸记号
            or (after and _is_latin_word(after))
            or ctx.token_in_source(s, m.start())
        ):
            return m.group(0)
        count += 1
        return quotes[0] + inner + quotes[1]

    return _STRAIGHT_QUOTE_RE.sub(repl, s), count


def _fix_cjk_halfwidth_punct(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    out: list[str] = []
    count = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        full = T.CJK_HALF_TO_FULL.get(ch)
        if not full:
            out.append(ch)
            i += 1
            continue
        k = len(out)
        while k > 0 and out[k - 1] == " ":
            k -= 1
        left_i = k - 1
        while left_i >= 0 and _is_mark(out[left_i]):
            left_i -= 1
        left = out[left_i] if left_i >= 0 else ""
        nxt = s[i + 1] if i + 1 < n else ""
        nxt2 = s[i + 2] if i + 2 < n else ""
        if (
            not left
            or not (_cjk_left(left) or left in T.CJK_HALF_TO_FULL.values())
            or (ch == ":" and nxt != "" and nxt in "/\\:")
            or (ch in "?!" and nxt != "" and nxt in "=&")
            or (ch == "!" and nxt == "[")  # Markdown 图片「![说明](地址)」的开头，改成全角图片就没了
            or (ch == "," and nxt.isdigit() and nxt2.isdigit() and left.isdigit())
        ):
            out.append(ch)
            i += 1
            continue
        del out[k:]
        out.append(full)
        count += 1
        # 后面的普通空格去掉，除非一直空到行尾（不动行尾空白）。
        j = i + 1
        while j < n and s[j] == " ":
            j += 1
        if j > i + 1 and j < n and s[j] != "\n":
            i = j
        else:
            i += 1
    return "".join(out), count


def _fix_cjk_period(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    out: list[str] = []
    count = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch != ".":
            out.append(ch)
            i += 1
            continue
        left_i = len(out) - 1
        while left_i >= 0 and _is_mark(out[left_i]):
            left_i -= 1
        left = out[left_i] if left_i >= 0 else ""
        nxt_i = _next_visible(s, i)
        nxt = s[nxt_i] if nxt_i < n else ""
        j = i + 1
        while j < n and s[j] == " ":
            j += 1
        after_spaces = s[j] if j < n else ""
        ends_sentence = (
            nxt == ""
            or nxt == "\n"
            or _is_cjk_letter(nxt)
            or nxt in T.CJK_PUNCT_NO_SPACE_AFTER
            or (nxt == " " and (after_spaces == "" or after_spaces == "\n" or _is_cjk_letter(after_spaces)))
        )
        if not _cjk_left(left) or nxt == "." or not ends_sentence:
            out.append(ch)
            i += 1
            continue
        out.append("。")
        count += 1
        if j > i + 1 and j < n and _is_cjk_letter(s[j]):
            i = j
        else:
            i += 1
    return "".join(out), count


_CJK_FULL_PUNCT = T.CJK_PUNCT_NO_SPACE_BEFORE | T.CJK_PUNCT_NO_SPACE_AFTER


def _fix_cjk_punct_spaces(s: str, ctx: _Context, lang: str) -> tuple[str, int]:
    count = 0
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch != " ":
            out.append(ch)
            i += 1
            continue
        j = i
        while j < n and s[j] == " ":
            j += 1
        left = out[-1] if out else ""
        right = s[j] if j < n else ""
        drop = bool(left and right) and (
            (_is_cjk_letter(left) and right in _CJK_FULL_PUNCT)
            or (left in _CJK_FULL_PUNCT and _is_cjk_letter(right))
            or (left in _CJK_FULL_PUNCT and right in _CJK_FULL_PUNCT)
        )
        if drop:
            count += 1
        else:
            out.append(s[i:j])
        i = j
    return "".join(out), count


# ---------------------------------------------------------------- 规则包

_RULE_FULLWIDTH = TypographyRule(
    "fullwidth_to_ascii",
    "夹在拉丁文字中间的全角标点、全角字母数字换成半角，补上该有的空格",
    _fix_fullwidth,
)
_RULE_CJK_QUOTES = TypographyRule(
    "cjk_quotes_to_target",
    "里面没有中日韩文字的《》「」『』换成目标语言的引号",
    _fix_cjk_quotes,
)
_RULE_FR_PUNCT = TypographyRule(
    "fr_space_before_punct",
    "法文 ; : ! ? 前放不换行空格（原来没空格或是普通空格）",
    _fix_french_punct_space,
)
_RULE_FR_GUILLEMETS = TypographyRule(
    "fr_guillemet_spaces",
    "法文 « » 里面两头放不换行空格",
    _fix_french_guillemets,
)
_RULE_ZH_PARENS = TypographyRule(
    "zh_fullwidth_parens",
    "中文里括着中文的半角括号换成全角",
    _fix_cjk_parens,
)
_RULE_ZH_QUOTES = TypographyRule(
    "zh_quotes",
    "中文里引着中文的半角直引号换成中文引号（简体“”，繁体「」）",
    _fix_cjk_straight_quotes,
)
_RULE_ZH_PUNCT = TypographyRule(
    "zh_fullwidth_punct",
    "紧跟汉字的半角 , ; : ? ! 换成全角，去掉前后多余的空格",
    _fix_cjk_halfwidth_punct,
)
_RULE_ZH_PERIOD = TypographyRule(
    "zh_fullwidth_period",
    "汉字后面结束句子的半角句点换成「。」",
    _fix_cjk_period,
)
_RULE_ZH_SPACES = TypographyRule(
    "zh_punct_spaces",
    "全角标点和汉字之间的普通空格去掉",
    _fix_cjk_punct_spaces,
)

_LATIN_ORDER = "先把全角换半角、中日文引号换掉，法文的空格规则才看得到这些标点"
_CJK_ORDER = "括号、引号先换成全角，半角标点规则才认得出它们后面也是中文那一边；去空格放最后，收拾前面留下的"

PACKS: dict[str, TypographyPack] = {
    "en": TypographyPack("en", (_RULE_FULLWIDTH, _RULE_CJK_QUOTES), _LATIN_ORDER),
    "fr": TypographyPack(
        "fr",
        (_RULE_FULLWIDTH, _RULE_CJK_QUOTES, _RULE_FR_PUNCT, _RULE_FR_GUILLEMETS),
        _LATIN_ORDER,
    ),
    "zh": TypographyPack(
        "zh",
        (_RULE_ZH_PARENS, _RULE_ZH_QUOTES, _RULE_ZH_PUNCT, _RULE_ZH_PERIOD, _RULE_ZH_SPACES),
        _CJK_ORDER,
    ),
    "zh_hant": TypographyPack(
        "zh_hant",
        (_RULE_ZH_PARENS, _RULE_ZH_QUOTES, _RULE_ZH_PUNCT, _RULE_ZH_PERIOD, _RULE_ZH_SPACES),
        _CJK_ORDER,
    ),
}


def pack_for(target_lang: str | None) -> TypographyPack | None:
    """目标语言代码对应的规则包；没有就是 None（这种语言不做排印归一）。"""
    code = str(target_lang or "").strip().casefold().replace("-", "_")
    if not code:
        return None
    key = T.LANGUAGE_PACK_ALIASES.get(code)
    if key is None:
        for prefix, pack in T.LANGUAGE_PACK_PREFIXES.items():
            if code.startswith(prefix):
                key = pack
                break
    return PACKS.get(key) if key else None


def normalize_typography(text: str, target_lang: str | None, *, source_text: str = "") -> TypographyResult:
    """按目标语言的规则包归一一条译文的标点和空格。没有规则包、或者拿不准时原样返回。"""
    pack = pack_for(target_lang)
    if pack is None or not text or not text.strip():
        return TypographyResult(text)
    if source_text and text.strip() == source_text.strip():
        return TypographyResult(text)
    if _PUA_RE.search(text):
        return TypographyResult(text)
    masked = _mask(text)
    if masked is None:
        return TypographyResult(text)
    ctx = _Context(source=source_text or "", masked=masked)
    s = masked.text
    counts = dict.fromkeys((rule.name for rule in pack.rules), 0)
    # 一条规则改完，可能让前面的规则在下一遍看得出新的一处（去掉空格后引号才配得上）。
    # 跑到不再变为止，最多三遍，保证再跑一次结果不变。
    for _ in range(_MAX_PASSES):
        before = s
        for rule in pack.rules:
            s, n = rule.fix(s, ctx, pack.language)
            counts[rule.name] += n
        if s == before:
            break
    hits = [(name, n) for name, n in counts.items() if n]
    if not hits:
        return TypographyResult(text)
    result = masked.restore(s)
    if result == text:
        return TypographyResult(text)
    return TypographyResult(result, tuple(hits))
