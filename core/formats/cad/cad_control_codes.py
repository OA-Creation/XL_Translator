"""CAD / DWG 工程图纸控制码冻结保护、纯标注直通与质检对齐剥离。

集中覆盖 6 类 CAD / 工程图纸控制语法（同一份词法扫描器服务于提取、译前冻结、
译后回填校验、免译直通判定与质检剥离，避免各处正则口径漂移）：

1. ``%%`` 标准控制码（``%%c``/``%%d``/``%%p``/``%%u``/``%%o``/``%%k``/``%%%``，
   大小写不敏感）与 SHX 3 位数字控制码（``%%\\d{3}``，如 ``%%130``–``%%133``、
   ``%%142``/``%%143``/``%%147``；严格只消费 3 位数字，不吞掉紧跟的钢筋直径，
   例如 ``2%%13216@150`` 拆成 ``2`` + ``%%132`` + ``16@150``）；
2. MTEXT 行内格式控制码（``\\P``、``\\N``、``\\X``、``\\~``、``\\L``/``\\l``、
   ``\\O``/``\\o``、``\\K``/``\\k``、转义字面量 ``\\\\``/``\\{``/``\\}``、
   分组花括号 ``{`` ``}``，以及带分号参数的 ``\\f...;``/``\\F...;``/``\\H...;``/
   ``\\W...;``/``\\T...;``/``\\Q...;``/``\\C...;``/``\\A...;``/``\\p...;``）；
3. MTEXT 堆叠公差与分数码（``\\S...;``）：纯数值/符号堆叠原子级冻结，含自然语言词的
   堆叠只冻结 ``\\S``、分隔符（``^``/``/``/``#``）与 ``;``，暴露内部词句正常翻译；
4. CAD Unicode 转义（``\\U+[0-9A-Fa-f]{4}``）与直出工程符号（``‰``、``‱``、``⌀``、
   ``Φ``、``±``、角度 ``°``、``▽``、``▼``、``∅``）；法语 ``n°``/``N°`` 除外；
5. CAD 动态字段表达式（``%<\\...>%``，支持嵌套 ``%<...>%`` 的配对括号扫描）；
6. 纯配筋 / 尺寸 / 标高 / 公式标注串免译直通（剥离上述控制码后无自然语言词时原样保留）。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

from core.formats.cad.cad_single_line import scan_field_end as scan_field_end
from core.text_language import NON_LATIN_SCRIPT_RE
from core.translation_review import number_difference, number_problem

#: 送给模型时附在上下文末尾的占位保护说明（只在批内实际含冻结标记时附上）。
CAD_PROTECT_HINT = (
    "形如 ⟦1⟧ 的标记代表 CAD 图纸控制码或工程符号，严禁翻译、删除、改写或拆分，"
    "必须原样保留在译文中对应的位置。"
)
#: 译文丢失、重复或篡改 CAD 控制码标记且无法确定性恢复时的复核原因。
REASON_CAD_CONTROL_BROKEN = "译文未原样保留 CAD 控制码，已保留原文"

_PERCENT_CODE_RE = re.compile(r"%%(?:%|\d{3}|[cCdDpPuUoOkK])")
_UNICODE_ESCAPE_RE = re.compile(r"\\[Uu]\+[0-9A-Fa-f]{4}")
_MTEXT_STACK_RE = re.compile(r"\\[Ss]([^;]*);")
_MTEXT_PARAM_RE = re.compile(r"\\[fFhHwWcCaAtTqQp][^;]*;")
_MTEXT_ESCAPE_RE = re.compile(r"\\[~\\{}]")
_MTEXT_TOGGLE_RE = re.compile(r"\\[PLlOoKkNX]")

#: 直出工程专用符号（° 需避开法语/西语序号 n°/N°，Φ 需避开希腊语连续词）。
_DIRECT_ENG_SYMBOLS = frozenset("‰‱⌀±▽▼∅")
#: 需要保留为 ``\U+XXXX`` 原样冻结（不解成普通字符）的 Unicode 工程符号码位。
_PRESERVED_UNICODE_SYMBOLS = frozenset({
    0x00B0,  # °
    0x00B1,  # ±
    0x00B2,  # ²
    0x00B3,  # ³
    0x00B9,  # ¹
    0x03A6,  # Φ
    0x03C6,  # φ
    0x2030,  # ‰
    0x2031,  # ‱
    0x2205,  # ∅
    0x2300,  # ⌀
    0x25BC,  # ▼
    0x25BD,  # ▽
})

#: 只起样式开关作用、不含位置语义的 ``%%`` 控制码（用于安全兜底恢复首尾丢失的纯样式开关）。
_STYLE_TOGGLE_CODES = frozenset({"%%u", "%%o", "%%k"})
#: 同样的开关在多行文字里的写法：大写打开、小写关上。
_LINE_TOGGLES = {"%%u": "L", "%%o": "O", "%%k": "K"}

#: 占位符主/备用定界符（常规用 ⟦n⟧，原文已含 ⟦/⟧ 时退回 ⟪n⟫）。
_PRIMARY_SENTINELS = ("⟦", "⟧")
_FALLBACK_SENTINELS = ("⟪", "⟫")
_PRIMARY_TOKEN_RE = re.compile(r"⟦\s*(\d+)\s*⟧")
_FALLBACK_TOKEN_RE = re.compile(r"⟪\s*(\d+)\s*⟫")
_ANY_PLACEHOLDER_RE = re.compile(r"[⟦⟪]\s*\d+\s*[⟧⟫]")

#: 纯工程公式 / 标注里不构成待译自然语言词的数学函数名与单位符号（小写）。
_MATH_FUNCTIONS = frozenset({
    "sin", "cos", "tan", "cot", "sec", "csc", "log", "ln", "lg",
    "exp", "lim", "max", "min", "abs", "sqrt", "mod", "avg",
})
_UNIT_TOKENS = frozenset({
    "mm", "cm", "dm", "km", "kg", "kn", "mpa", "kpa", "gpa", "pa",
    "kw", "mw", "kva", "kv", "ma", "hz", "khz", "mhz", "ml", "db", "lx", "lm",
})
#: 2 字母常见自然语言虚词与建筑工程高频词（如法文 ``de``/``en``/``ep``、英文 ``in``/``on``/``to``）。
_TWO_LETTER_NATURAL_WORDS = frozenset({
    "as", "at", "be", "by", "if", "in", "is", "it", "no", "of", "on", "or", "so", "to", "up", "we",
    "au", "ce", "de", "du", "en", "ep", "et", "la", "le", "ou", "sa", "se", "si", "un",
})
_ASCII_WORD_RE = re.compile(r"[A-Za-z]+")
_GREEK_WORD_RE = re.compile(r"[\u0370-\u03FF\u1F00-\u1FFF]{2,}")
_ACCENTED_LATIN_RE = re.compile(r"[À-ÖØ-öø-ÿ]")


@dataclass(frozen=True, slots=True)
class CadControlSpan:
    """原文中一段受保护的 CAD 控制码或工程符号区间。"""

    start: int
    end: int
    kind: str
    text: str


@dataclass(frozen=True)
class FrozenCadText:
    """译前冻结结果：脱壳后送模型的文字与按序保存的原控制码元组。"""

    original: str
    masked: str
    tokens: tuple[str, ...]
    open_delim: str = _PRIMARY_SENTINELS[0]
    close_delim: str = _PRIMARY_SENTINELS[1]

    @property
    def has_tokens(self) -> bool:
        return bool(self.tokens)


def should_decode_dxf_unicode(codepoint: int, text: str, end: int) -> bool:
    """``\\U+XXXX`` 是普通文字（如中文、重音字母）时返回 True；工程符号码位返回 False 原样保留。"""
    if codepoint in _PRESERVED_UNICODE_SYMBOLS:
        return False
    char = chr(codepoint)
    # 直径 Ø（U+00D8）后接数字或非字母时按工程直径符号保留；接小写字母时按北欧语字母解码。
    if codepoint in (0x00D8, 0x00F8):
        return end < len(text) and text[end].isalpha() and text[end].islower()
    return unicodedata.category(char).startswith("L")


def _find_stack_separator(body: str) -> int | None:
    """找 ``\\S...;`` 堆叠体里的主分隔符（``^`` / ``/`` / ``#``），跳过内部嵌套控制码。"""
    pos = 0
    length = len(body)
    while pos < length:
        if body.startswith("%<\\", pos):
            field_end = scan_field_end(body, pos)
            if field_end is not None:
                pos = field_end
                continue
        if body.startswith("%%", pos):
            match = _PERCENT_CODE_RE.match(body, pos)
            if match:
                pos = match.end()
                continue
        if body[pos] == "\\":
            for pattern in (_UNICODE_ESCAPE_RE, _MTEXT_PARAM_RE, _MTEXT_ESCAPE_RE, _MTEXT_TOGGLE_RE):
                match = pattern.match(body, pos)
                if match:
                    pos = match.end()
                    break
            else:
                pos += 1
            continue
        if body[pos] in "^/#":
            return pos
        pos += 1
    return None


def stack_has_translatable_text(body: str) -> bool:
    """判断 MTEXT 堆叠 ``\\S<body>;`` 内是否含待译自然语言词（如 ``\\S梁顶^梁底;``）。"""
    cleaned = re.sub(r"[\^/#]", " ", strip_cad_controls(body))
    return has_natural_language_text(cleaned)


def _is_direct_eng_symbol(text: str, pos: int) -> bool:
    char = text[pos]
    if char in _DIRECT_ENG_SYMBOLS:
        return True
    if char == "°":
        # 避开法文/西文序号「n°」「N°」（如「n° de planche」「passeport n° ...」）。
        return pos == 0 or not (text[pos - 1].isascii() and text[pos - 1].isalpha())
    if char == "Φ":
        before_greek = pos > 0 and ("\u0370" <= text[pos - 1] <= "\u03FF")
        after_greek = pos + 1 < len(text) and ("\u0370" <= text[pos + 1] <= "\u03FF")
        return not (before_greek or after_greek)
    return False


def iter_cad_control_spans(text: str, *, plain: bool = False) -> list[CadControlSpan]:
    """按从左到右不重叠顺序扫描文本中全部 5 类 CAD 控制码与工程符号区间。

    ``plain``：取字以后的原文，格式代码已经去掉，剩下的「\\P」是单行文字照字面写的反斜杠，后面的字母是文字。
    """
    spans: list[CadControlSpan] = []
    pos = 0
    length = len(text)
    while pos < length:
        char = text[pos]
        # 类别 5：CAD 动态字段（支持嵌套 %<...>%）
        if char == "%" and text.startswith("%<\\", pos):
            field_end = scan_field_end(text, pos)
            if field_end is not None:
                spans.append(CadControlSpan(pos, field_end, "field", text[pos:field_end]))
                pos = field_end
                continue
        # 类别 1：%% 标准码与 3 位 SHX 数字码（严格 3 位数字，不吞后续钢筋直径）
        if char == "%" and text.startswith("%%", pos):
            match = _PERCENT_CODE_RE.match(text, pos)
            if match:
                end = match.end()
                spans.append(CadControlSpan(pos, end, "percent", text[pos:end]))
                pos = end
                continue
        if char == "\\":
            # 类别 4a：CAD Unicode 转义 \U+XXXX
            match = _UNICODE_ESCAPE_RE.match(text, pos)
            if match:
                end = match.end()
                spans.append(CadControlSpan(pos, end, "unicode", text[pos:end]))
                pos = end
                continue
            # 类别 3：MTEXT 堆叠公差/分数 \S...;
            match = _MTEXT_STACK_RE.match(text, pos)
            if match:
                end = match.end()
                body = match.group(1)
                if not stack_has_translatable_text(body):
                    spans.append(CadControlSpan(pos, end, "stack", text[pos:end]))
                else:
                    spans.append(CadControlSpan(pos, pos + 2, "stack_open", text[pos:pos + 2]))
                    body_start = pos + 2
                    sep_rel = _find_stack_separator(body)
                    if sep_rel is not None:
                        for inner in iter_cad_control_spans(body[:sep_rel]):
                            spans.append(CadControlSpan(
                                body_start + inner.start, body_start + inner.end, inner.kind, inner.text,
                            ))
                        sep_abs = body_start + sep_rel
                        spans.append(CadControlSpan(sep_abs, sep_abs + 1, "stack_sep", text[sep_abs:sep_abs + 1]))
                        for inner in iter_cad_control_spans(body[sep_rel + 1:]):
                            offset = sep_abs + 1
                            spans.append(CadControlSpan(
                                offset + inner.start, offset + inner.end, inner.kind, inner.text,
                            ))
                    else:
                        for inner in iter_cad_control_spans(body):
                            spans.append(CadControlSpan(
                                body_start + inner.start, body_start + inner.end, inner.kind, inner.text,
                            ))
                    spans.append(CadControlSpan(end - 1, end, "stack_close", ";"))
                pos = end
                continue
            if plain and not _MTEXT_ESCAPE_RE.match(text, pos):
                spans.append(CadControlSpan(pos, pos + 1, "literal", char))
                pos += 1
                continue
            # 类别 2：MTEXT 带分号参数码、转义字面量/不换行空格、单字母开关/换行码
            for kind, pattern in (
                ("mtext_param", _MTEXT_PARAM_RE),
                ("mtext_escape", _MTEXT_ESCAPE_RE),
                ("mtext_toggle", _MTEXT_TOGGLE_RE),
            ):
                match = pattern.match(text, pos)
                if match:
                    end = match.end()
                    spans.append(CadControlSpan(pos, end, kind, text[pos:end]))
                    pos = end
                    break
            else:
                pos += 1
            continue
        # 类别 2c：尺寸标注替代文字里代表测量值的 <>（「<> 通长」）：翻译时原样留着，CAD 显示时换成数值。
        if char == "<" and text.startswith("<>", pos):
            spans.append(CadControlSpan(pos, pos + 2, "measurement", "<>"))
            pos += 2
            continue
        # 类别 2b：未转义的 MTEXT 分组花括号
        if char in "{}":
            spans.append(CadControlSpan(pos, pos + 1, "mtext_brace", char))
            pos += 1
            continue
        # 类别 4b：直出工程专用符号
        if _is_direct_eng_symbol(text, pos):
            spans.append(CadControlSpan(pos, pos + 1, "symbol", char))
            pos += 1
            continue
        pos += 1
    return spans


def close_line_toggles(text: str) -> str:
    """单行文字的上下划线、删除线（``%%u``/``%%o``/``%%k``）到这条文字结尾为止；几条要拼成一段时，
    没关上的先补一个开关关上，不然后面几条也跟着画线。"""
    counts = Counter(match.group().lower() for match in _PERCENT_CODE_RE.finditer(text))
    return text + "".join(code for code in _LINE_TOGGLES if counts[code] % 2)


def line_toggles_for_mtext(text: str) -> str:
    """``%%u``/``%%o``/``%%k`` 只在单行文字里有用，多行文字会照字面显示「%%U」：换成 ``\\L…\\l`` 这类写法。"""
    on: set[str] = set()

    def swap(match: re.Match[str]) -> str:
        code = match.group().lower()
        if code not in _LINE_TOGGLES:
            return match.group()
        on.symmetric_difference_update({code})
        letter = _LINE_TOGGLES[code]
        return f"\\{letter}" if code in on else f"\\{letter.lower()}"

    return _PERCENT_CODE_RE.sub(swap, text)


def has_cad_controls(text: str) -> bool:
    """文本中是否含 5 类受保护的 CAD 控制码或工程符号。"""
    return bool(iter_cad_control_spans(str(text or "")))


def strip_cad_controls(text: str, *, replacement: str = " ", plain: bool = False) -> str:
    """将文本中全部 CAD 控制码、工程符号及冻结占位符替换为 ``replacement``，用于语种识别与质检对齐。"""
    value = str(text or "")
    if not value:
        return ""
    value = _ANY_PLACEHOLDER_RE.sub(replacement, value)
    spans = iter_cad_control_spans(value, plain=plain)
    if not spans:
        return value
    parts: list[str] = []
    cursor = 0
    for span in spans:
        if span.start > cursor:
            parts.append(value[cursor:span.start])
        parts.append(replacement)
        cursor = span.end
    if cursor < len(value):
        parts.append(value[cursor:])
    return "".join(parts)


def has_natural_language_text(stripped: str) -> bool:
    """剥离 CAD 控制码后的文本中，是否仍包含需要翻译的自然语言词。

    用于类别 6（纯配筋/尺寸/标高标注直通）与类别 3（堆叠码含词判定）：
    - 含汉字/假名/谚文/西里尔/阿拉伯等非拉丁文字，或 2+ 连续希腊字母 → True；
    - 含拉丁重音字母（排除单独或紧贴数字/符号的直径 ``Ø``/``ø``） → True；
    - ASCII 词段：单字母、紧贴数字的编号/规格（``N2``、``HA12``、``600x600``、``15mm``）、
      紧贴等号的短变量（``Lc=75``）、后接左括号的数学函数（``max(...)``）以及独立单位词（``mm``、``kPa``）
      均不计为待译词；其余独立 3+ 字母词（如 ``esp.``、``niv.``、``cadres``、``pente``、``DALLAGE``）
      或 2 字母常见自然语言词（如 ``de``、``en``、``ep``） → True。
    """
    if not stripped or not stripped.strip():
        return False
    if NON_LATIN_SCRIPT_RE.search(stripped) or _GREEK_WORD_RE.search(stripped):
        return True
    for match in _ACCENTED_LATIN_RE.finditer(stripped):
        char = match.group(0)
        if char in "Øø":
            start, end = match.start(), match.end()
            before_alpha = start > 0 and stripped[start - 1].isalpha()
            after_lower = end < len(stripped) and stripped[end].isalpha() and stripped[end].islower()
            if not (before_alpha or after_lower):
                continue
        return True
    length = len(stripped)
    for match in _ASCII_WORD_RE.finditer(stripped):
        word = match.group(0)
        if len(word) < 2:
            continue
        start, end = match.start(), match.end()
        before = stripped[start - 1] if start > 0 else ""
        after = stripped[end] if end < length else ""
        # 紧贴数字的是配筋/型号/尺寸/标号（如 HA12、T10、N2、600x600、15cm、2eme）。
        if before.isdigit() or after.isdigit():
            continue
        lower = word.lower()
        if lower in _UNIT_TOKENS:
            continue
        if after == "(" and lower in _MATH_FUNCTIONS:
            continue
        # 紧贴等号的 2 字母变量（如 Lc=75、As=12）视为公式符号，不送译。
        if len(word) == 2:
            if before == "=" or after == "=":
                continue
            if lower in _TWO_LETTER_NATURAL_WORDS:
                return True
            continue
        return True
    return False


# 图上什么也画不出来的写法：上下划线和删除线开关、%%000–%%032（控制字符和空格）、不换行空格 \\~、
# 空的堆叠、写成 \\U+XXXX 的空格，以及 MTEXT 的换行和制表 ^I ^J ^M。
_DRAWS_NOTHING_RE = re.compile(r"%%(?:[uUoOkK]|0(?:[0-2]\d|3[0-2]))|\\~|\\[Ss][\s^/#]*;|\^[IJM]")
_BLANK_CHARS = frozenset("\u034f\u115f\u1160\u2800\u3164\ufe0e\ufe0f\uffa0")


def draws_nothing(plain: str) -> bool:
    """去掉格式代码后的文字（``_plain_text`` 的结果）在图上是不是什么也看不见：写进去等于把原文删了。"""
    rest = _DRAWS_NOTHING_RE.sub("", _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(0)[3:], 16)), plain))
    return all(char in _BLANK_CHARS or unicodedata.category(char) in {"Zs", "Zl", "Zp", "Cc", "Cf"} for char in rest)


_BASIC_LETTER_RE = re.compile(r"[A-Za-zÀ-ÿ\u3400-\u9fff]")


def _has_other_script_letter(text: str) -> bool:
    """有没有西里尔、阿拉伯、希伯来、泰文、谚文、假名这类文字的字母。

    只认字母：阿拉伯文数字、片假名的间隔号和长音符不算；字母样的符号（欧姆号 Ω、ℓ）、
    全角字母（３００ｘ２００）也不算。希腊字母单个的是变量，另按词认（``_GREEK_WORD_RE``）。
    """
    return any(
        char >= "\u0400" and not "\u2000" <= char <= "\u2fff" and not "\uff00" <= char <= "\uff60"
        and not "\U0001d400" <= char <= "\U0001d7ff" and char not in _BLANK_CHARS
        and unicodedata.category(char) in {"Lo", "Lu", "Ll"}
        for char in text
    )


def has_translatable_cad_content(text: str) -> bool:
    """CAD 单元是否包含待翻译文字（类别 6：纯配筋/尺寸/标高标注直通跳过）。

    - 含 CAD 控制码或工程符号时：剥离控制码后必须仍含自然语言词才送译；
      纯控制码/配筋/尺寸/标高/公式（如 ``2%%13216@150``、``%%c8@100/200(2)``、
      ``%%P0.000``、``±0.000``、``i=2‰``、``%%Ua=35%%C``、``%%Ub=max(H0;15%%C)``、
      ``B:X&Y%%13310@150``、``%<\\AcVar Date>%``）直接跳过、原样保留。
    - 不含任何 CAD 控制码与工程符号时：有拉丁字母、汉字（向后兼容短标签如 ``AI``）、
      俄文、阿拉伯文、谚文、假名等文字的字母，或 2+ 连续希腊字母，就送译。
    """
    value = str(text or "")
    if has_cad_controls(value):
        return has_natural_language_text(strip_cad_controls(value))
    return bool(_BASIC_LETTER_RE.search(value) or _GREEK_WORD_RE.search(value)) or _has_other_script_letter(value)


def freeze_cad_controls(text: str) -> FrozenCadText:
    """译前将 5 类 CAD 控制码/工程符号冻结为 ``⟦1⟧``、``⟦2⟧``……占位符。"""
    value = str(text or "")
    spans = iter_cad_control_spans(value, plain=True)
    if not spans:
        return FrozenCadText(original=value, masked=value, tokens=())
    if _PRIMARY_SENTINELS[0] in value or _PRIMARY_SENTINELS[1] in value:
        open_d, close_d = _FALLBACK_SENTINELS
        if open_d in value or close_d in value:
            # 极端情况两套定界符都在原文中出现：不替换，依靠事后控制码完整性校验兜底。
            return FrozenCadText(original=value, masked=value, tokens=())
    else:
        open_d, close_d = _PRIMARY_SENTINELS
    out: list[str] = []
    tokens: list[str] = []
    cursor = 0
    for span in spans:
        if span.start > cursor:
            out.append(value[cursor:span.start])
        tokens.append(span.text)
        out.append(f"{open_d}{len(tokens)}{close_d}")
        cursor = span.end
    if cursor < len(value):
        out.append(value[cursor:])
    return FrozenCadText(
        original=value,
        masked="".join(out),
        tokens=tuple(tokens),
        open_delim=open_d,
        close_delim=close_d,
    )


def _token_re_for(frozen: FrozenCadText) -> re.Pattern[str]:
    return _PRIMARY_TOKEN_RE if frozen.open_delim == _PRIMARY_SENTINELS[0] else _FALLBACK_TOKEN_RE


def _has_stray_delimiters(text: str, frozen: FrozenCadText) -> bool:
    return frozen.open_delim in text or frozen.close_delim in text


def _control_multiset(text: str) -> Counter[str]:
    return Counter(span.text for span in iter_cad_control_spans(text, plain=True))


def restore_cad_controls(frozen: FrozenCadText, translation: str) -> str | None:
    """将模型译文中的占位符回填为原始 CAD 控制码；破坏且无法安全恢复时返回 None。

    恢复优先级：
    1. 全部 ``⟦1⟧..⟦n⟧`` 恰好各出现一次且无残缺定界符 → 精确一一回填；
    2. 模型/测试替身已原样输出全部原始控制码且无占位定界符 → 直接确认通过；
    3. 仅丢失位于译文最前或最后、不含位置语义的纯样式开关（``%%U``/``%%O``/``%%K``），
       其余所有占位符完好且无残缺定界符 → 确定性补回首/尾样式开关；
    4. 其余任何占位符缺失、重复、越界或残缺 → 返回 ``None``（调用方保留原文并标需复核）。
    """
    value = str(translation or "").strip()
    if not value:
        return None
    if not frozen.tokens:
        return value
    token_re = _token_re_for(frozen)
    expected = list(range(1, len(frozen.tokens) + 1))
    seen = [int(match.group(1)) for match in token_re.finditer(value)]
    # 1. 完整无损匹配
    if sorted(seen) == expected:
        restored = token_re.sub(lambda m: frozen.tokens[int(m.group(1)) - 1], value)
        if not _has_stray_delimiters(restored, frozen):
            return restored
        return None
    # 2. 译文中不含占位定界符，且原样保留了全部原始控制码（兼容直出控制码的测试替身/记忆）
    if not seen and not _has_stray_delimiters(value, frozen) and _control_multiset(value) == Counter(frozen.tokens):
        return value
    # 3. 安全确定性兜底：只补回位于首/尾且无位置语义的纯样式开关（%%U/%%O/%%K）
    if len(seen) == len(set(seen)) and all(1 <= idx <= len(frozen.tokens) for idx in seen):
        missing = [idx for idx in expected if idx not in seen]
        prefix_idx = 1 if frozen.masked.startswith(f"{frozen.open_delim}1{frozen.close_delim}") else None
        suffix_idx = (
            len(frozen.tokens)
            if frozen.masked.endswith(f"{frozen.open_delim}{len(frozen.tokens)}{frozen.close_delim}")
            else None
        )
        recoverable = True
        add_prefix = ""
        add_suffix = ""
        for idx in missing:
            tok = frozen.tokens[idx - 1]
            if tok.lower() not in _STYLE_TOGGLE_CODES:
                recoverable = False
                break
            if idx == prefix_idx and not add_prefix:
                add_prefix = tok
            elif idx == suffix_idx and not add_suffix:
                add_suffix = tok
            else:
                recoverable = False
                break
        if recoverable and missing:
            restored = token_re.sub(lambda m: frozen.tokens[int(m.group(1)) - 1], value)
            if not _has_stray_delimiters(restored, frozen):
                candidate = f"{add_prefix}{restored}{add_suffix}"
                if _control_multiset(candidate) == Counter(frozen.tokens):
                    return candidate
    return None


def _placeholder_problem(source: str, translation: str) -> str:
    for open_d, close_d, pattern in (
        (_PRIMARY_SENTINELS[0], _PRIMARY_SENTINELS[1], _PRIMARY_TOKEN_RE),
        (_FALLBACK_SENTINELS[0], _FALLBACK_SENTINELS[1], _FALLBACK_TOKEN_RE),
    ):
        src_ids = [int(m.group(1)) for m in pattern.finditer(source)]
        if not src_ids:
            continue
        tgt_ids = [int(m.group(1)) for m in pattern.finditer(translation)]
        if Counter(src_ids) != Counter(tgt_ids):
            missing = [f"{open_d}{idx}{close_d}" for idx in src_ids if tgt_ids.count(idx) < src_ids.count(idx)]
            detail = "、".join(dict.fromkeys(missing[:6]))
            return f"译文未原样保留受保护的 CAD 控制码标记：{detail}" if detail else "译文中的 CAD 控制码标记数量与原文不一致"
        stripped_tgt = pattern.sub("", translation)
        if open_d in stripped_tgt or close_d in stripped_tgt:
            return "译文中存在残缺的 CAD 控制码标记"
    return ""


def cad_control_problem(source: str, translation: str) -> str:
    """CAD 统一规则校验（同时支持冻结后的 ``⟦n⟧`` 文本与还原后的原始文本）：

    1. 校验冻结占位符（或原始 CAD 控制码）完整无损保留；
    2. 剥离所有 CAD 控制码与占位符后再执行共享数字一致性对账（避免把 ``%%132`` 的 ``132``、
       ``\\U+00B2`` 的 ``00``/``2``、``\\H1.2x;`` 的 ``1.2``、``%<\\Ac...>%`` 里的数字算进对账）。
    """
    src = str(source or "")
    tgt = str(translation or "")
    placeholder_err = _placeholder_problem(src, tgt)
    if placeholder_err:
        return placeholder_err
    if not _ANY_PLACEHOLDER_RE.search(src):
        # 还原后的文本：原文里的 CAD 控制码（%%、MTEXT、\S、\U+、%<...>%、工程符号）必须原样保留。
        src_controls = _control_multiset(src)
        if src_controls:
            tgt_controls = _control_multiset(tgt)
            missing = [tok for tok, count in src_controls.items() if tgt_controls.get(tok, 0) < count]
            if missing:
                return "译文未原样保留 CAD 控制码：" + "、".join(missing[:6])
    return number_problem(*_visible_texts(src, tgt))


def _visible_texts(src: str, tgt: str) -> tuple[str, str]:
    """核对数字用的两边文字：去掉控制码。"""
    # 单行文字照字面写的「\\H0.7x;」是图上看得见的字，里面的数字也要对。
    plain = any(span.kind == "literal" for span in iter_cad_control_spans(src, plain=True))
    return strip_cad_controls(src, plain=plain), strip_cad_controls(tgt, plain=plain)


def cad_number_detail(source: str, translation: str) -> str:
    """数字对不上时给用户看的两边的数：「原文 12.5，译文 125」；对得上时为空串。"""
    in_source, in_translation = number_difference(*_visible_texts(str(source or ""), str(translation or "")))
    if not in_source:
        return ""
    if not in_translation:
        return f"原文 {'、'.join(in_source)}，译文里没有对应的数字"
    return f"原文 {'、'.join(in_source)}，译文 {'、'.join(in_translation)}"
