"""
翻译判定过滤器。
完整迁移原 GAS 宏的 shouldTranslate() 逻辑。
"""
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# 「数字 + 中文日期/数量单位」的判定模式只在 core/residual_classifier 维护一份；
# 残留中文的分级（阻断/可修/放行）、目标语豁免表、以及数字 token 的跨语言
# 归一也都由同一分类器给出，Word / Excel 共用。
from core.zh_hant import has_simplified_characters, is_chinese_lang, is_traditional_chinese
from core.residual_classifier import (
    CN_DATE_UNIT_RE,
    NUMBER_TOKEN_PATTERN,
    NUMBER_TOKEN_RE,
    is_residual_exempt_target,
    NumberGroup,
    absorb_chinese_numerals,
    match_number_groups,
    months_written_as_names,
    normalize_dotted_dates,
    number_group_readings,
    scale_number_key,
    summarize_residuals,
    without_kept_dates,
)

_CHINESE_CHAR_RE = re.compile(r"[\u4e00-\u9fa5]")
# 假名（平假名 / 片假名 / 半角片假名）与谚文：出现即证明这段文字不是中文，
# 与源语言选了什么无关。
# \u7247\u5047\u540d\u533a\u91cc\u7684\u4e2d\u70b9 \u30fb(U+30FB)\u3001\u957f\u97f3\u7b26 \u30fc(U+30FC) \u4e0e\u53cc\u8fde\u5b57\u7b26 \u30a0(U+30A0) \u7279\u610f
# \u6392\u9664\u5728\u5916\uff1a\u4e2d\u6587\u6b63\u6587\u4e5f\u7528\u5b83\u4eec\u5206\u9694\u5916\u56fd\u4eba\u540d\uff08\u76ae\u57c3\u5c14\u30fb\u5361\u5c14\u4e39\uff09\uff0c\u628a\u5b83\u4eec\u5f53\u6210\u300c\u8fd9\u6bb5
# \u4e0d\u662f\u4e2d\u6587\u300d\u7684\u8bc1\u636e\uff0c\u4f1a\u8ba9\u5916\u8bd1\u4e2d\u65f6\u5df2\u7ecf\u662f\u4e2d\u6587\u7684\u5355\u5143\u683c\u88ab\u91cd\u590d\u9001\u7ffb\u3002
_KANA_OR_HANGUL_RE = re.compile(
    r"[\u3041-\u309f\u30a1-\u30fa\u30fd-\u30ff"
    r"\uff66-\uff9f\uac00-\ud7a3\u1100-\u11ff]"
)
# 日文汉字、韩文汉字与中文汉字共用 \u4e00-\u9fa5 码区。源语言是日/韩时，
# 「含汉字」不等于「已经是中文」——「工事契約書」这类纯汉字标题是待译原文。
_HAN_SHARING_SOURCE_LANGS = frozenset({"ja", "ko"})
# 原文语言还不知道：选了「自动识别」而预检没认出来（或还没识别）。见 _is_source_script_text。
_UNKNOWN_SOURCE_LANGS = frozenset({"", "auto"})
_SEMANTIC_NUMBER_RE = re.compile(r"[-+]?" + NUMBER_TOKEN_PATTERN + r"(?:\s*[万亿])?")
_MAGNITUDE_AFTER_RE = re.compile(r"\s*([万亿])")
_MAGNITUDES = {"万": Decimal(10000), "亿": Decimal(100000000)}
VALIDATION_STATUS_PASS = "pass"
VALIDATION_STATUS_FAIL = "fail"
VALIDATION_STATUS_SOFT_PASS_REVIEW = "soft_pass_review"

VALIDATION_PROFILE_STRICT = "strict"
VALIDATION_PROFILE_WORD_RECOVERY = "word_recovery"


@dataclass(frozen=True)
class TranslationValidationIssue:
    code: str
    message: str
    fragments: tuple[str, ...] = ()


@dataclass(frozen=True)
class TranslationValidationResult:
    status: str = VALIDATION_STATUS_PASS
    issues: tuple[TranslationValidationIssue, ...] = ()

    @property
    def is_pass(self) -> bool:
        return self.status == VALIDATION_STATUS_PASS

    @property
    def is_fail(self) -> bool:
        return self.status == VALIDATION_STATUS_FAIL

    @property
    def needs_review(self) -> bool:
        return self.status == VALIDATION_STATUS_SOFT_PASS_REVIEW

    @property
    def review_fragments(self) -> tuple[str, ...]:
        fragments: list[str] = []
        seen: set[str] = set()
        for issue in self.issues:
            for fragment in issue.fragments:
                cleaned = str(fragment or "").strip()
                if not cleaned or cleaned in seen:
                    continue
                seen.add(cleaned)
                fragments.append(cleaned)
        return tuple(fragments)


@dataclass(frozen=True)
class _NumberToken:
    token: str
    # 该 token 的读法组：整体读法（1,500 在英/法两种写法下分别是 1500 与 1.5）
    # 加上空白分组的逐段读法（100 200 也可能是两个独立的数）。
    group: NumberGroup
    fragment: str
    weak: bool = False


# ── 辅助函数 ──────────────────────────────────────────────────────────────────

def _find_number_tokens(text: str, *, with_magnitude: bool = False) -> list[_NumberToken]:
    """``with_magnitude``：原文里紧跟「万」「亿」的数，译文写成换算后的整数也算保留
    （12 万 → 120 000）；照抄 12 也仍算，那个没译的「万」由残留体检管。"""
    tokens: list[_NumberToken] = []
    source = str(text or "")
    for match in NUMBER_TOKEN_RE.finditer(source):
        token = match.group(0)
        weak = _is_weak_embedded_noise_number(source, match.start(), match.end())
        group = number_group_readings(token)
        magnitude = _MAGNITUDE_AFTER_RE.match(source, match.end()) if with_magnitude else None
        if magnitude:
            group = _also_scaled(group, _MAGNITUDES[magnitude.group(1)])
        tokens.append(
            _NumberToken(
                token=token,
                group=group,
                fragment=(
                    _weak_number_context_fragment(source, match.start(), match.end())
                    if weak
                    else _number_context_fragment(source, match.start(), match.end())
                ),
                weak=weak,
            )
        )
    return tokens


def missing_number_tokens(
    original: str,
    translated: str,
    *,
    skip_weak_source: bool = False,
) -> list[_NumberToken]:
    original, translated = without_kept_dates(original, translated)
    source_tokens = [
        token
        for token in _find_number_tokens(original, with_magnitude=True)
        if not (skip_weak_source and token.weak)
    ]
    if not source_tokens:
        return []

    translated = normalize_dotted_dates(translated)
    # 比对按「数值」而不是按「写法」：1500 与 1 500 / 1,500 / １５００ / ١٥٠٠
    # 是同一个数，配对成功即消耗（原文两个 3、译文只剩一个照样算丢）。空白分组
    # 的两种读法由 match_number_groups 兜住（1 500 是一个数，100 200 是两个）。
    missing_indexes = match_number_groups(
        [token.group for token in source_tokens],
        [token.group for token in _find_number_tokens(translated)],
    )
    missing = [source_tokens[index] for index in missing_indexes]
    if not missing:
        return missing
    # 月份数字写成了月份名：每个这样的月份抵掉一个同值的缺失数字。
    months_as_names = months_written_as_names(original, translated)
    still_missing: list[_NumberToken] = []
    for token in missing:
        value = token.token.strip()
        if value.isdigit() and int(value) in months_as_names:
            months_as_names.remove(int(value))
            continue
        still_missing.append(token)
    return absorb_chinese_numerals(still_missing, translated, lambda token: token.token)


def _number_context_fragment(text: str, start: int, end: int) -> str:
    source = str(text or "")
    left = start
    while left > 0 and (
        _contains_chinese(source[left - 1]) or source[left - 1].isdigit()
    ):
        left -= 1
    right = end
    while right < len(source) and (
        _contains_chinese(source[right]) or source[right].isdigit()
    ):
        right += 1
    fragment = source[left:right].strip()
    return fragment or source[start:end]


def _weak_number_context_fragment(text: str, start: int, end: int) -> str:
    source = str(text or "")
    left = start
    left_count = 0
    while left > 0 and _contains_chinese(source[left - 1]) and left_count < 2:
        left -= 1
        left_count += 1
    right = end
    right_count = 0
    while right < len(source) and _contains_chinese(source[right]) and right_count < 1:
        right += 1
        right_count += 1
    return source[left:right].strip() or source[start:end]


def _is_weak_embedded_noise_number(text: str, start: int, end: int) -> bool:
    source = str(text or "")
    token = source[start:end]
    if len(token) != 1 or not token.isdigit():
        return False
    previous_char = source[start - 1] if start > 0 else ""
    next_char = source[end] if end < len(source) else ""
    if not (_contains_chinese(previous_char) and _contains_chinese(next_char)):
        return False

    context = source[max(0, start - 2): min(len(source), end + 2)]
    # Keep contract clauses, floors, axes, buildings, dates, units, and amounts strict.
    if re.search(r"[第条章节款号层栋轴线年月日米厘万亿%％]", context):
        return False
    return True


def _semantic_number_entries(
    text: str,
    *,
    skip_weak_source: bool = False,
) -> list[NumberGroup]:
    entries: list[NumberGroup] = []
    source = str(text or "")
    for match in _SEMANTIC_NUMBER_RE.finditer(source):
        raw = match.group(0)
        if skip_weak_source and _is_weak_embedded_noise_number(
            source,
            match.start(),
            _numeric_part_end(source, match.start(), match.end()),
        ):
            continue
        group = _semantic_number_group(raw)
        if group.whole or group.parts:
            entries.append(group)
    return entries


def _numeric_part_end(text: str, start: int, end: int) -> int:
    source = str(text or "")
    cursor = end
    while cursor > start and source[cursor - 1] in {"万", "亿"}:
        cursor -= 1
    while cursor > start and source[cursor - 1].isspace():
        cursor -= 1
    return cursor


def _also_scaled(group: NumberGroup, factor: Decimal) -> NumberGroup:
    """读法组再加上乘以倍率后的读法；倍率只作用于最后一段（见 _semantic_number_group）。"""
    parts = tuple(group.parts)
    if parts:
        parts = parts[:-1] + (parts[-1] | _scaled_number_keys(parts[-1], factor),)
    return NumberGroup(token=group.token, whole=group.whole | _scaled_number_keys(group.whole, factor), parts=parts)


def _scaled_number_keys(keys, factor: Decimal) -> frozenset:
    scaled: set[str] = set()
    for key in keys:
        try:
            scaled.add(scale_number_key(key, factor))
        except InvalidOperation:
            continue
    return frozenset(scaled)


def _semantic_number_group(raw: str) -> NumberGroup:
    """「3万」「-1 500,25」→ 该写法的读法组；解析不了返回空组。

    读法组而不是单一键集：空白分组的歧义（1 500 是一个数、100 200 是两个）
    与 missing_number_tokens 那道闸门必须用同一套判据，否则又会出现「严格
    校验和分类器各有一套规则」——那正是本轮 高-2 的根因形状。
    """
    token = str(raw or "").strip()
    if not token:
        return NumberGroup()

    sign = Decimal(1)
    if token[0] in "+-":
        sign = Decimal(-1) if token[0] == "-" else Decimal(1)
        token = token[1:].strip()

    multiplier = Decimal(1)
    if token.endswith("万"):
        multiplier = Decimal(10000)
        token = token[:-1].strip()
    elif token.endswith("亿"):
        multiplier = Decimal(100000000)
        token = token[:-1].strip()

    group = number_group_readings(token)
    factor = multiplier * sign
    if factor == 1:
        return group
    # 倍率只作用于紧挨着 万/亿 的那一段：「100 200万」读作 100 与 200万，
    # 而不是 100万 与 200万。整体读法（100200万）则整体乘。
    parts = tuple(group.parts)
    if parts:
        parts = parts[:-1] + (_scaled_number_keys(parts[-1], factor),)
    return NumberGroup(
        token=group.token,
        whole=_scaled_number_keys(group.whole, factor),
        parts=parts,
    )


def _check_semantic_numbers_intact(
    original: str,
    translated: str,
    *,
    skip_weak_source: bool = False,
) -> bool:
    original_entries = _semantic_number_entries(
        original, skip_weak_source=skip_weak_source
    )
    if not original_entries:
        return True
    return not match_number_groups(
        original_entries,
        _semantic_number_entries(translated),
    )


def _contains_chinese(text: str) -> bool:
    return bool(_CHINESE_CHAR_RE.search(text))


def _normalize_lang(lang: str) -> str:
    """"ja-JP" / " JA " → "ja"；空值原样返回空串。"""
    cleaned = str(lang or "").strip().lower()
    if not cleaned:
        return ""
    return re.split(r"[-_]", cleaned, maxsplit=1)[0]


def _is_source_script_text(text: str, source_lang: str) -> bool:
    """目标语是中文时：这段文字属于「源语言自己的文字」，而不是已有的中文？

    一-龥 码区同时装着中文汉字、日文汉字和韩文汉字。旧判据「含汉字 → 已经是
    中文 → 跳过」在日译中/韩译中上是灾难：`工事契約書` 这类纯汉字的标题、
    表头、条款名不抽取、不翻译、也不进报告，整份文档只有假名句子被翻。

    判据因此看语言对而不是放宽正则：
      1. 假名 / 谚文是无歧义证据——含它们的文字一定不是中文，源语言选什么都算；
      2. 源语言明确选了日 / 韩时，含汉字的文字按待译原文处理；
      3. 源语言还不知道（「自动识别」还没识别，或识别失败，source_lang 为 auto
         或空）时，整段全是汉字也分不出是中文还是日文，按待译原文处理——宁可
         多送一句由模型认出「已是中文」原样保留，也不替用户假定它是中文跳过
         （#283）。语言预检认出了具体语言后，任务会按那门语言重筛一遍。
    """
    if _KANA_OR_HANGUL_RE.search(text):
        return True
    if not _contains_chinese(text):
        return False
    source = _normalize_lang(source_lang)
    return source in _HAN_SHARING_SOURCE_LANGS or source in _UNKNOWN_SOURCE_LANGS


def _contains_non_chinese_letters(text: str) -> bool:
    return any(char.isalpha() and not _contains_chinese(char) for char in text)


def _count_non_chinese_letters(text: str) -> int:
    return sum(1 for char in text if char.isalpha() and not _contains_chinese(char))


def _count_ascii_letters(text: str) -> int:
    return sum(1 for char in text if char.isascii() and char.isalpha())


# ── 主函数 ────────────────────────────────────────────────────────────────────

# 常见标准化机构代号 + 编号。只认列出的代号，不泛化成「大写词 + 数字」：
# 英文原稿里 ROOM 101、PHASE 2 这类是要翻的。
_STANDARD_CODE_RE = re.compile(
    r"^(?:(?:GB|GBJ|JGJ|JGJT|JG|CJJ|CJ|DB\d{0,2}|DL|HG|SH|JB|YB|HJ|TB|JTG|JTJ|CECS|SL|"
    r"NB|QB|ISO|IEC|EN|DIN|BS|ASTM|ANSI|ASME|NF|JIS|KS|AS|AWS|UL|NFPA|API)"
    r"(?:/[A-Z]{1,2})?\s*)+\d+(?:[.\-–—:/]\d+)*$"
)


# 公式的记号：箭头、数学运算符、数学符号补充、补充运算符、键盘上能打的几个运算符，
# 以及标识符里的下划线（is_empty）。
_FORMULA_SIGN_RE = re.compile(r"[\u2190-\u21FF\u2200-\u22FF\u27C0-\u27FF\u2900-\u2AFF=<>+·×÷±¬|^_]")
_LETTER_RUN_RE = re.compile(r"[A-Za-z]+")
# 两个字母的常用虚词。别的两个字母（pi、xi、Ai、Pn、OK）多半是带下标的变量或缩写。
_TWO_LETTER_WORDS = frozenset({
    "as", "at", "be", "by", "if", "in", "is", "it", "no", "of", "on", "or", "so", "to", "we",
    "et", "ou", "si",
})
# 公式里的标准函数名，原样保留，不算要翻的词。
_MATH_FUNCTIONS = frozenset({
    "sin", "cos", "tan", "cot", "sec", "csc", "sinh", "cosh", "tanh", "arcsin", "arccos", "arctan",
    "log", "ln", "lg", "exp", "lim", "max", "min", "sup", "inf", "mod", "gcd", "lcm", "det", "deg", "arg",
})
# 一个词前后可以挨着的字符（公式里挨着括号、运算符、数字、下划线的是变量或函数名）。
_WORD_BEFORE = "(\"“‘'"
_WORD_AFTER = ",.;:!?)\"”’'"
# 列表编号：(ii)、(iv)、ii.、(a)、b)、(3)、12.。罗马数字按写法认（到 39），「civil.」不算。
_ROMAN = r"(?=[ivxlc])x{0,3}(?:ix|iv|v?i{0,3})"
_LIST_LABEL_RE = re.compile(
    rf"^\((?:{_ROMAN}|[a-z]|\d{{1,3}})\)$|^(?:{_ROMAN}|[a-z]|\d{{1,3}})[.)]$",
    re.IGNORECASE,
)


def _list_label(text: str) -> bool:
    return bool(_LIST_LABEL_RE.match(text))


# 两个以上希腊字母连在一起是希腊文的词（Σύμβαση）；单个的（α β）是变量。
_GREEK_WORD_RE = re.compile(r"[\u0370-\u03FF\u1F00-\u1FFF]{2,}")


def _is_non_latin_letter(char: str) -> bool:
    # 汉字、假名、é、西里尔字母……都是要翻的文字；单个希腊字母（α β）是变量
    return char.isalpha() and not char.isascii() and not ("\u0370" <= char <= "\u03FF" or "\u1F00" <= char <= "\u1FFF")


def has_real_word(text: str) -> bool:
    """这段字里有没有要翻的文字（反馈 #28 讲义：真值表、公式、变量名一律原样保留）。

    - 有汉字、假名、带重音的字母等非 ASCII 文字：有。
    - 公式（带运算符或下划线）里，只有单独成词的才算：前后是空白、句读或引号括号，
      三个字母以上、又不是 sin、log 这种函数名；或两个字母的常用虚词（「x ≥ 0 if x ∈ A」）。
      贴着括号、运算符、数字、下划线的是变量或标识符：pred(b)、is_empty(S)、anbn+、−nbi。
    - 别的文字里：两个字母以上的字母串就算（OK、Ja、Up，以及 pi、xi 这种变量也算）。
      分不清是词还是变量的交给模型：模型原样还回来时，再请模型复查原样保留对不对
      （Word、Excel、PPT、CAD 都一样），程序不在这里替模型拦。
    - 只有单个字母（T T F F、p ∨ q、x y z）：没有。

    送不送去翻（should_translate）、模型原样还回来算不算没翻（validate_translation）、
    交付前查「疑似未翻译」都用这一个判据，三处说法一致。"""
    if any(_is_non_latin_letter(char) for char in text) or _GREEK_WORD_RE.search(text):
        return True
    runs = list(_LETTER_RUN_RE.finditer(text))
    formula = bool(_FORMULA_SIGN_RE.search(text))
    for match in runs:
        word = match.group()
        lower = word.lower()
        if len(word) < 2:
            continue
        if formula:
            if lower in _MATH_FUNCTIONS:
                continue
            before = text[match.start() - 1] if match.start() else " "
            after = text[match.end()] if match.end() < len(text) else " "
            if not ((before.isspace() or before in _WORD_BEFORE) and (after.isspace() or after in _WORD_AFTER)):
                continue
            if len(word) >= 3 or lower in _TWO_LETTER_WORDS:
                return True
            continue
        return True
    return False


_LOWERCASE_WORD_RE = re.compile(r"[a-z]{4,}")
_ADDRESS_OR_FILENAME_RE = re.compile(r"@|://|^www\.|\.[A-Za-z][A-Za-z0-9]{1,4}$")
# 网址 / 邮箱 / 文件路径在哪个目标语言里都该原样保留，所以两个方向共用同一份
# 判据。早先只有中文→外语的规则 3b 认这一条，外译中分支认不出来：不含数字的
# https://example.com/a/b、user@example.com、/usr/local/bin/python 全落进
# letter_count 兜底被送去翻，白花一次调用，模型真按字面翻了还会把链接和邮箱
# 替换成中文短语写进产物（审查 2026-08-31 中-15）。
# 路径另有三类写法要认：POSIX 绝对路径（/usr/local/bin/python）、Windows 盘符
# 或 UNC 路径（C:\Users\Tom\file.docx）、带分隔符且末段是带扩展名文件的相对路径
# （src/main.py）。单位写法 180m3/h、220V/50Hz 不以 / 开头、末段也没有扩展名，
# 不会被误伤成路径。
_PATH_RE = re.compile(
    r"^(?:~?/|\.{1,2}/)[^\s]+$"
    r"|^(?:[A-Za-z]:[\\/]|\\\\)[^\s]+$"
    r"|^[^\s]+[/\\][^\s]*\.[A-Za-z][A-Za-z0-9]{1,4}$"
)


def _is_structured_literal(text: str) -> bool:
    """整段就是网址 / 邮箱 / 文件路径 / 带扩展名的文件名？是就不必送去翻译。

    这些串在任何目标语言里都原样保留：模型按字面翻了，交付件里的链接、联系邮箱
    和文件名就点不开也找不到了。判据只看「整体是不是一个结构化串」，带空格的
    句子（`See https://example.com for details`）照旧按普通文本处理。
    """
    if not text or any(char.isspace() for char in text):
        return False
    return bool(_ADDRESS_OR_FILENAME_RE.search(text) or _PATH_RE.match(text))


# 编号和标题之间没打空格：「1.Introduction」「3.2.Matériaux」「(3)Scope」。编号后面只有文字，
# 不含数字和网址、路径用的符号；小数「1.5kg」、「1.example.com/page」不算。
_NUMBER_THEN_WORDS_RE = re.compile(
    r"(?:\d{1,3}(?:\.\d{1,3})*[.)、）．]|[(（]\d{1,3}[)）])([^\W\d_][^\d_./\\@?=#%\s]*)"
)
_CAPITALIZED_WORD_RE = re.compile(r"[^\W\d_a-zà-öø-ÿ][a-zà-öø-ÿ]{2,}")
_FOUR_LETTERS_RE = re.compile(r"[^\W\d_]{4,}")
# 词后面跟编号：「Article1」「Article3:Garanties」。词要大写开头加小写，型号代码不是这样写的。
_WORD_THEN_NUMBER_RE = re.compile(r"[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{3,}\d{1,3}(?:[:：(（][^\W\d_]+[)）]?)?")
# 假名、谚文，以及词间不空格的泰、老、缅、高棉文：型号代码里不会有，和数字连写也是要翻的字
# （「제1조(목적)」「ステップ3」）。只许文字、数字、括号和顿号一类，网址、文件名不算。
_NEVER_CODE_RE = re.compile(_KANA_OR_HANGUL_RE.pattern[:-1] + r"\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff]")
_PLAIN_TEXT_MARKS_RE = re.compile(r"[^._/\\@?=#&%\s]+")


def _words_after_number(line: str) -> str:
    """「1.Introduction」→「Introduction」；不是这种写法（含「1.dwg」这样的文件名）返回空串。"""
    match = _NUMBER_THEN_WORDS_RE.fullmatch(line)
    if not match:
        return ""
    words = match.group(1)
    if _CAPITALIZED_WORD_RE.match(words) or _NEVER_CODE_RE.search(words):
        return words
    if re.fullmatch(r"[\d.]+\.[a-z]+", line) or _is_structured_literal(line):
        return ""  # 「12.sldprt」「1.dwg」是文件名
    return words if _FOUR_LETTERS_RE.search(words) else ""


def _is_word_with_number(line: str) -> bool:
    """「Article1」「제1조(목적)」：词和编号连着写，不是型号代码。"""
    if _NEVER_CODE_RE.search(line):
        return bool(_PLAIN_TEXT_MARKS_RE.fullmatch(line))
    return bool(_WORD_THEN_NUMBER_RE.fullmatch(line))


def should_translate(
    text: str,
    target_lang: str = "",
    source_lang: str = "zh",
) -> bool:
    """
    判断单元格文本是否需要翻译。

    源语言与目标语言共同决定判据：日译中 / 韩译中时「含汉字」不等于「已经是
    中文」，详见 _is_source_script_text。

    规则优先级（从高到低）：
      1. 空字符串  → 跳过
      2. 含中文字符 → 翻译
      3. 纯数字/符号/空白 → 跳过
      3a. 网址 / 邮箱 / 文件路径 / 带扩展名的文件名 → 跳过（两个方向共用，见
          _is_structured_literal）。放在规则 4 之前，是因为它们常含数字、无空格，
          会被型号代码那条先吃掉——外译中时更会一路落到 letter_count 兜底被送翻。
      3b. 无空格但含连续 4 个以上小写字母（空格丢了的英文词句） → 翻译
      4. 无空格且字母数字混合（型号代码，如 "A3B12"） → 跳过
      5. 含空格（词组或短句） → 翻译
      6. 纯字母的单词 → 翻译（拉丁字母要长度 > 3，非拉丁文字见规则内注释）
      7. 其余 → 跳过
    """
    # 制表符和空格一样是词与词的分隔：Word 手打编号「10.<Tab>Généralités」去掉 Tab
    # 就成了「无空格、字母数字混合」，被下面的型号代码规则当成 A3B12 跳过，整条不译、
    # 也不进复核报告。
    text = text.strip().replace("\t", " ")

    # 规则 1：空字符串
    if not text:
        return False

    # 规则 1b：独立成格的标准号（GB/T 700-2006、JGJ 79-2012、ISO 9001:2015）。
    # 带空格，会被下面的「词组」规则放行送去翻译；模型照原样还回来，写入端
    # 又把「译文 == 原文」判成没翻成功，整格涂上需复核底色——一份施工图材料表
    # 里几百格标准号全黄。标准号在任何目标语言里都原样保留，不必花这笔 API 钱。
    if _STANDARD_CODE_RE.match(text):
        return False

    # 规则 1c：没有要翻的文字（has_real_word）：真值表「T T F F」、公式「(A1 ∧A2) ⇒C」
    # 「pred(b) ←a」、变量「pi」、编号「(ii)」。模型只会照原样还回来，写入端判成没翻成功、
    # 重译三轮、最后涂上需复核底色（反馈 #28：讲义里 92 段公式全标黄）。
    if not has_real_word(text) or _list_label(text):
        return False

    # 规则 1d：编号和标题连着写的，不然会被当成型号代码或文件名跳过，也不进报告。一格里换行写了几个时
    # 逐行看；夹着网址、文件名的，和译成中文时格里已有中文的，整格照旧规则办。
    worded = False
    has_translation = (
        is_chinese_lang(target_lang) and _contains_chinese(text) and not _is_source_script_text(text, source_lang)
    )
    if " " not in text and re.search(r"\d", text) and not has_translation:
        lines = text.split()
        headings = [_words_after_number(line) for line in lines]
        if all(heading or not _is_structured_literal(line) for line, heading in zip(lines, headings)):
            if any(heading and should_translate(heading, target_lang, source_lang) for heading in headings):
                return True
            worded = any(_is_word_with_number(line) for line in lines)

    # 繁体目标、原文是中文：没有简体字的（本来就是繁体，或两岸写法一样）不用再送。
    if (
        is_traditional_chinese(target_lang)
        and _normalize_lang(source_lang) == "zh"
        and _contains_chinese(text)
        and not has_simplified_characters(text)
    ):
        return False

    if is_chinese_lang(target_lang) and not _is_source_script_text(text, source_lang):
        # 中文已经是目标语言，本轮最小范围下直接跳过。繁体目标时，夹着简体字的还要改成繁体。
        if _contains_chinese(text):
            return is_traditional_chinese(target_lang) and has_simplified_characters(text)

        # 保留旧分支对纯数字/符号/空白与型号代码的保护。
        if re.match(r'^[\d\s\W_]+$', text):
            return False
        if not worded and ' ' not in text and _contains_non_chinese_letters(text) and re.search(r'\d', text):
            return False

        # 网址、邮箱、文件路径/文件名原样保留。少了这一条，不含数字的
        # https://example.com/a/b、user@example.com、/usr/local/bin/python 会落到
        # 下面的 letter_count 兜底被送去翻：白花一次调用，模型真按字面翻了还会把
        # 链接和邮箱替换成中文短语写进产物（审查 2026-08-31 中-15）。
        if _is_structured_literal(text):
            return False

        # 任意非中文自然语言到中文：
        # 1) 含空格的词组/短句
        # 2) 不含空格但有足够字母内容的单词（含重音字符、阿拉伯字母等）
        if ' ' in text and _contains_non_chinese_letters(text):
            return True

        letter_count = _count_non_chinese_letters(text)
        if letter_count >= 2:
            return True

        return False

    # 规则 2：含中文字符（日译中/韩译中时，这里的「汉字」是源语言的汉字，
    # 同样要翻——判据见 _is_source_script_text）
    if _contains_chinese(text):
        return True

    # 规则 3：纯数字、符号、空白
    if re.match(r'^[\d\s\W_]+$', text):
        return False

    # 规则 3b：没打空格的英文词句。「Exhaustfan(withbackdraftdamper),Airflow:180m3/h」
    # 这类从别处粘过来、空格丢了的描述带着数字，会被规则 4 当成型号代码跳过，用户
    # 拿到的就是一格没翻的英文（反馈 FB-20261013-UVW95F）。型号、牌号、单位里不会
    # 出现连续 4 个以上的小写字母（FAA1、PVC32、DN100mm、HRB400、kVA、M12x1.5），
    # 有这样一段就当成词句送去翻。邮箱、网址、文件名照旧跳过。
    if (
        ' ' not in text
        and _LOWERCASE_WORD_RE.search(text)
        # 旧判据照旧（多个地址用换行/制表符隔开时也算），再补上路径写法。
        and not (_ADDRESS_OR_FILENAME_RE.search(text) or _is_structured_literal(text))
    ):
        return True

    # 规则 4：无空格且字母数字混合（型号代码）
    if not worded and ' ' not in text and _contains_non_chinese_letters(text) and re.search(r'\d', text):
        return False

    # 规则 5：含空格（词组/短句）
    if ' ' in text:
        return True

    # 规则 6：单个词。
    #
    # 「长度 > 3」这条是当年为中文文档里夹的英文缩写定的——DN、PE、Ltd 这类不该翻。
    # 它只对拉丁字母成立，套到别的文字上会把整份文档判成「没有要翻的内容」：泰语、
    # 高棉语、老挝语、缅甸语词与词之间不打空格，一整句话走到这里就是「一个词」，
    # 正则 ^[A-Za-z]+$ 一律不匹配；希腊语、西里尔字母、假名、谚文的单词同样落空；
    # 连德语的 Straße、法语的 Généralités 都因为一个变音字符被判成不用翻。
    #
    # 判据改成：含非 ASCII 字母时按字母数放行——字母够多（> 3）就是实词；一个
    # ASCII 字母都不含的（谚文、假名、泰文……）短到 2 个字也是实词。仍然含 ASCII
    # 字母的短串（μm、Nº）继续按缩写处理，避免把单位符号送去翻译。
    letter_count = _count_non_chinese_letters(text)
    ascii_letters = _count_ascii_letters(text)
    if (
        letter_count >= 2
        and letter_count > ascii_letters
        and (letter_count > 3 or ascii_letters == 0)
    ):
        return True

    if re.match(r'^[A-Za-z]+$', text) and len(text) > 3:
        return True

    return False


_LONG_LETTER_RUN_RE = re.compile(r"[^\W\d_]{3,}")


def is_standalone_literal(text: str, target_lang: str = "", source_lang: str = "zh") -> bool:
    """整段只是一个型号代码、标准号、网址路径：任何语言里都原样保留，不必送去翻译。

    扩展格式（PPT、文本、字幕）用（工序 R1.1）。比 :func:`should_translate` 收得更紧：
    PPT 里单独一页的「Q&A」「KPI」「Q3 2024」是要译的标题（法文要译成 T3 2024），
    Excel 的跳过规则对它们太宽。所以只有 ``should_translate`` 也说不送、并且是下面三种之一时
    才跳过：

    - 标准号（GB/T 700-2006、ISO 9001:2015）；
    - 网址、邮箱、文件路径、带扩展名的文件名；
    - 不带空格、至少两个数字、没有三个以上连在一起的字母的代码（A3B12、IP67、DN100、v2.1）。
    """
    value = str(text or "").strip().replace("\t", " ")
    if not value:
        return False
    if should_translate(value, target_lang, source_lang):
        return False
    if _STANDARD_CODE_RE.match(value) or _is_structured_literal(value):
        return True
    if any(char.isspace() for char in value):
        return False
    letters = sum(1 for char in value if char.isalpha())
    digits = sum(1 for char in value if char.isdigit())
    return letters >= 1 and digits >= 2 and not _LONG_LETTER_RUN_RE.search(value)


def validate_translation(
    original: str,
    translated: str,
    target_lang: str = "",
    source_lang: str = "zh",
    profile: str = VALIDATION_PROFILE_STRICT,
) -> TranslationValidationResult:
    """
    Validate whether a translation can be accepted.

    `strict` preserves the legacy Excel-compatible quality gate.
    `word_recovery` is intended only for Word single-paragraph retry recovery.
    """
    strict_result = _validate_translation_strict(
        original,
        translated,
        target_lang=target_lang,
        source_lang=source_lang,
    )
    if profile == VALIDATION_PROFILE_WORD_RECOVERY:
        return _validate_translation_word_recovery(
            original,
            translated,
            target_lang=target_lang,
            source_lang=source_lang,
            strict_result=strict_result,
        )
    return strict_result


_LOWER_WORD_RE = re.compile(r"(?<![\w@./\\-])[a-zà-öø-ÿ][a-zà-öø-ÿ'’-]{3,}(?![\w@./\\-])")
_WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ'’-]+")
_URLISH_RE = re.compile(r"\S+@\S+|\b(?:https?://|www\.)\S+")
# 括号、引号里的外文是模型特意留的原文或注释（「施工方案（method statement）」），不算照抄
_ASIDE_RE = re.compile(r"[(（][^()（）]*[)）]|[“\"«「『][^“”\"«»「」『』]*[”\"»」』]")
# 连着写的一串外文（词之间只有空格、连字符、撇号）
_LATIN_RUN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’-]*(?:[ \u00a0]+[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’-]*)*")
_CAPS_RUN_RE = re.compile(r"[A-ZÀ-ÖØ-Þ]{2,}")
#: 带大写词的一串外文（机构名「Régie des eaux」）里，小写词典词至少这么多个才算照抄了一句
_NAMED_RUN_MIN = 4


def _all_caps_sentence(run: str, source_words: set[str]) -> bool:
    """一串全大写的外文像整句照抄：原文里也有的法文、英文词典词至少 ``_NAMED_RUN_MIN`` 个，且至少一个是虚词。"""
    from core.formats.pdf.pdf_leftover_words import FUNCTION_WORDS
    from core.formats.pdf.pdf_vector.classify import in_lexicon

    words = run.split()
    if not words or any(not word.isupper() for word in words):
        return False
    known = [word for word in words if word.casefold() in source_words
             and (in_lexicon(word, "fr") or in_lexicon(word, "en"))]
    return len(known) >= _NAMED_RUN_MIN and any(word.casefold() in FUNCTION_WORDS for word in known)


def _untranslated_source_words(original: str, translated: str) -> list[str]:
    """译成中文的译文里照抄的原文小写词典词（法文、英文）：「菲斯，06 décembre 2026」里的 décembre。

    只看原文没有中文的（原文本来就中英混写时，英文术语照抄是对的）。不算：大写开头的词、贴着数字或在网址邮箱里的、
    括号引号里的（模型特意留的原文注释）；一串外文里有大写词的是名字（「Régie des eaux」），除非里面小写词典词
    有 4 个以上（「Deux cent quatre mille dirham」那样整句没翻）；全大写的一串里原文词典词 4 个以上、带虚词的
    也算（「UNE GRANDE PARTIE DE SE COURS」）。第 4 批批测（12-07）以前把机构名里的 des、eaux
    也判成照抄，逼模型改。"""
    if _contains_chinese(original):
        return []
    tran = _ASIDE_RE.sub(" ", _URLISH_RE.sub(" ", translated))
    if not _LOWER_WORD_RE.search(tran) and not _CAPS_RUN_RE.search(tran):
        return []
    from core.formats.pdf.pdf_vector.classify import in_lexicon

    source_words = {word.casefold() for word in _WORD_RE.findall(_URLISH_RE.sub(" ", original))}
    left: list[str] = []
    for run in _LATIN_RUN_RE.findall(tran):
        words = [word for word in _LOWER_WORD_RE.findall(run)
                 if word.casefold() in source_words and (in_lexicon(word, "fr") or in_lexicon(word, "en"))]
        named = any(word[:1].isupper() for word in run.split())
        if not words and _all_caps_sentence(run, source_words):
            # 全大写的一串（幻灯片大写段落「UNE GRANDE PARTIE DE SE COURS」照抄，rtcm-bee 12-07）：
            # 里面词典词至少 _NAMED_RUN_MIN 个、且原文里也有，才算没翻；ADEME、FFEM 这类缩写不算
            words = [word for word in run.split() if word.casefold() in source_words]
        if not words or (named and len(words) < _NAMED_RUN_MIN):
            continue
        left.extend(word for word in words if word not in left)
    return left


def _validate_translation_strict(
    original: str,
    translated: str,
    target_lang: str = "",
    source_lang: str = "zh",
) -> TranslationValidationResult:
    issues: list[TranslationValidationIssue] = []
    orig = original.strip()
    tran = translated.strip()

    if not tran:
        issues.append(
            TranslationValidationIssue(
                code="empty_translation",
                message="译文为空。",
            )
        )
        return _validation_result_from_issues(issues)

    # 条件1：完全相同（大小写不敏感）。原文里没有一个要翻的词（pi、xi、Pn、OK）时，
    # 原样还回来是模型判断它不用翻，不算失败：否则重译三轮后还要涂需复核底色（反馈 #28：
    # 讲义里 40 段这样的公式变量）。
    if orig.lower() == tran.lower():
        if has_real_word(orig):
            issues.append(
                TranslationValidationIssue(
                    code="same_as_source",
                    message="译文与原文相同。",
                )
            )
        return _validation_result_from_issues(issues)

    if is_chinese_lang(target_lang):
        # 目标语言为中文时，若返回内容完全不含中文且原文本身是非中文文本，
        # 基本可以判定模型没有真正完成翻译。
        if not _contains_chinese(tran) and _contains_non_chinese_letters(orig):
            issues.append(
                TranslationValidationIssue(
                    code="missing_target_chinese",
                    message="目标语言为中文，但译文不含中文。",
                )
            )

        missing_numbers = missing_number_tokens(orig, tran)
        if missing_numbers:
            issues.append(_missing_number_issue(missing_numbers))

        left_words = _untranslated_source_words(orig, tran)
        if left_words:
            issues.append(
                TranslationValidationIssue(
                    code="untranslated_source_words",
                    message="译文里还照抄着原文没翻译的词。",
                    fragments=tuple(left_words),
                )
            )

        repeated = _repeated_chinese_words(orig, tran)
        if repeated:
            issues.append(
                TranslationValidationIssue(
                    code="repeated_word",
                    message="译文里有紧挨着写了两遍的词，原文没有这样的重复，疑似多写了一遍。",
                    fragments=repeated,
                )
            )

        return _validation_result_from_issues(issues)

    # 目标语言既不是中文也不是日文时，译文本身不应残留「数字 + 中文日期/数量
    # 单位」写法（如 "2031年5月6日"、"18周岁"）；只查译文，不查原文。
    # 豁免表与 residual_classifier 共用一份：日文本来就写「2031年5月6日」，
    # 在这里判 fail 会让 engine_dispatcher 把正确的日文译文重置回中文原文。
    if not is_residual_exempt_target(target_lang, tran):
        cn_date_unit_issue = _residual_cn_date_unit_issue(tran)
        if cn_date_unit_issue is not None:
            issues.append(cn_date_unit_issue)

    # 仅对含中文的原文执行进一步检测
    if not _contains_chinese(orig):
        return _validation_result_from_issues(issues)

    # 条件2：语向感知子串检测
    if not _contains_chinese(tran):
        # 剥离原文中的中文字符，得到"原有非中文部分"
        orig_noncn      = re.sub(r'[\u4e00-\u9fa5]', '', orig)
        orig_noncn_norm = re.sub(r'\s+', '', orig_noncn).lower()
        tran_norm       = re.sub(r'\s+', '', tran).lower()

        if orig_noncn_norm and tran_norm and tran_norm in orig_noncn_norm:
            cn_count  = len(re.findall(r'[\u4e00-\u9fa5]', orig))
            cn_ratio  = cn_count / max(len(orig), 1)
            orig_norm = re.sub(r'\s+', '', orig).lower()
            len_ratio = len(tran_norm) / max(len(orig_norm), 1)
            # 附加守卫：中文占比 > 15%（有实质内容未翻译）或 内容损失 > 30%
            if cn_ratio > 0.15 or len_ratio < 0.7:
                issues.append(
                    TranslationValidationIssue(
                        code="source_non_chinese_only",
                        message="译文疑似只保留了原文中的非中文片段。",
                    )
                )

    # 条件3：数字完整性
    missing_numbers = missing_number_tokens(orig, tran)
    if missing_numbers:
        issues.append(_missing_number_issue(missing_numbers))

    return _validation_result_from_issues(issues)


def _validate_translation_word_recovery(
    original: str,
    translated: str,
    *,
    target_lang: str,
    source_lang: str,
    strict_result: TranslationValidationResult,
) -> TranslationValidationResult:
    if is_chinese_lang(target_lang):
        return strict_result

    # Recovery must never rescue empty, unchanged, or obviously non-translated text.
    hard_codes = {
        "empty_translation",
        "same_as_source",
        "missing_target_chinese",
        "source_non_chinese_only",
        "residual_cn_date_unit",
    }
    if any(issue.code in hard_codes for issue in strict_result.issues):
        return strict_result

    issues: list[TranslationValidationIssue] = [
        issue
        for issue in strict_result.issues
        if issue.code != "missing_number"
    ]

    missing_numbers = missing_number_tokens(original, translated)
    weak_missing = [token for token in missing_numbers if token.weak]
    numbers_ok = not missing_numbers or _check_semantic_numbers_intact(
        original,
        translated,
        skip_weak_source=True,
    )
    if not numbers_ok:
        issues.append(_missing_number_issue(missing_numbers))
        return _validation_result_from_issues(issues)

    if weak_missing:
        issues.append(
            TranslationValidationIssue(
                code="weak_ocr_number",
                message="原文中存在疑似 OCR 噪声数字，译文主体已通过恢复校验。",
                fragments=_unique_fragments(token.fragment for token in weak_missing),
            )
        )

    # 残留中文分级交给共享分类器（与 Excel、写盘前残留巡检同一套标准）：
    # 阻断级（日期单位/整句未译）不放行；序号前缀、短语残留、数量单位以
    # 复核提示放行——它们随后由确定性修复与修复阶梯处理，比在这里一票
    # 否决多一条自动修复通道。
    residual = summarize_residuals(translated, target_lang=target_lang)
    if residual.spans:
        fragments = _unique_fragments(span.text for span in residual.spans)
        if residual.blocking:
            issues.append(
                TranslationValidationIssue(
                    code="residual_chinese_blocking",
                    message="译文仍残留未翻译的中文，疑似未完整翻译。",
                    fragments=fragments,
                )
            )
            return _validation_result_from_issues(issues)
        issues.append(
            TranslationValidationIssue(
                code="residual_chinese_light",
                message="译文残留少量中文，已作为 Word 恢复提示处理。",
                fragments=fragments,
            )
        )

    if issues:
        return TranslationValidationResult(
            status=VALIDATION_STATUS_SOFT_PASS_REVIEW,
            issues=tuple(issues),
        )
    return TranslationValidationResult()


# 两个字以上的中文词紧挨着又写一遍（「胡塞马大区大区行政机构」：模型把「…大区」和「大区行政机构」
# 两段提示直接拼在一起，法文合同 2026-12-01）。中间可以夹空白。
_REPEATED_CHINESE_WORD_RE = re.compile(r"([\u4e00-\u9fff]{2,})\s*\1")


def _repeated_chinese_words(original: str, translated: str) -> tuple[str, ...]:
    """译文里紧挨着重复的中文词，原文里没有同样的重复。

    只用来把这条送去模型复查（maple 2026-12-01）：复查认为是正常叠词（「研究研究」）就照常采用。
    一眼就是正常写法的不送：同一个字连写（「哈哈哈哈」）、「一 + 量词」（「一步一步」「一个字一个字」）。
    """
    source = re.sub(r"\s+", "", str(original or ""))
    found: list[str] = []
    for match in _REPEATED_CHINESE_WORD_RE.finditer(str(translated or "")):
        word = match.group(1)
        if len(set(word)) == 1 or "一" in (word[0], word[-1]):
            continue
        doubled = word + word
        if doubled in source or doubled in found:
            continue
        found.append(doubled)
    return tuple(found)


def _validation_result_from_issues(
    issues: list[TranslationValidationIssue],
) -> TranslationValidationResult:
    if issues:
        return TranslationValidationResult(
            status=VALIDATION_STATUS_FAIL,
            issues=tuple(issues),
        )
    return TranslationValidationResult()


def _missing_number_issue(
    missing_numbers: list[_NumberToken],
) -> TranslationValidationIssue:
    return TranslationValidationIssue(
        code="missing_number",
        message="译文缺少原文中的数字或数字出现次数不足。",
        fragments=_unique_fragments(token.fragment for token in missing_numbers),
    )


def _unique_fragments(values) -> tuple[str, ...]:
    fragments: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = str(value or "").strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        fragments.append(cleaned)
    return tuple(fragments)


def _residual_cn_date_unit_issue(
    translated: str,
) -> TranslationValidationIssue | None:
    """
    检测译文中是否残留「数字 + 中文日期/数量单位」组合，例如日译文中夹带的
    "2031年5月6日"、"18周岁"、"20000元"。编号（ABC-PILES-XYZEB-014、1#）与国际
    单位（38℃、m²）本身不含中文字符，不会被 CN_DATE_UNIT_RE 命中。
    """
    matches = _unique_fragments(CN_DATE_UNIT_RE.findall(str(translated or "")))
    if not matches:
        return None
    return TranslationValidationIssue(
        code="residual_cn_date_unit",
        message="译文中残留中文日期/数量单位：" + "、".join(matches),
        fragments=matches,
    )


def is_translation_redundant(
    original: str,
    translated: str,
    target_lang: str = "",
    source_lang: str = "zh",
) -> bool:
    """
    判断译文是否无效（冗余或质量不合格），需拦截。

    This compatibility wrapper preserves the legacy strict behavior used by Excel.
    Use `validate_translation()` when structured issues or Word recovery behavior
    are needed.
    """
    if not str(translated or "").strip():
        return False
    return validate_translation(
        original,
        translated,
        target_lang=target_lang,
        source_lang=source_lang,
        profile=VALIDATION_PROFILE_STRICT,
    ).is_fail


def drop_texts_ruled_out_by_detected_source(
    texts: Iterable[str],
    *,
    source_langs: Iterable[str],
    target_lang: str,
) -> set[str]:
    """语言预检认出原文语言后，去掉只在「原文语言未知」时才收进来的文字。

    选了「自动识别」时，读文件那一步还不知道原文是什么语言，should_translate 按未知
    处理：目标是中文时，只有汉字的格子也先收下（可能是日文原文，见
    _is_source_script_text）。认出这份文件是英文、中文之类以后，这些格子就是已有的
    中文，按认出的语言重新判一遍去掉。认不出语言（source_langs 为空）时一条都不去，
    交给模型判断（#283）。只去掉「未知时收、按认出的语言不收」的文字，别的来路收进来的
    文字原样保留。
    """
    langs = [str(lang or "").strip() for lang in source_langs if str(lang or "").strip()]
    kept = set(texts)
    if not langs:
        return kept
    return {
        text
        for text in kept
        if not should_translate(text, target_lang=target_lang, source_lang="auto")
        or any(should_translate(text, target_lang=target_lang, source_lang=lang) for lang in langs)
    }


def drop_file_texts_ruled_out_after_preflight(
    file_paths: Iterable[object],
    file_texts: list[set[str]],
    global_unique_texts: set[str],
    source_langs_by_path: Mapping[str, Iterable[str]],
    *,
    target_lang: str,
) -> int:
    """Excel、Word 共用：语言预检之后，按每个文件认出的语言去掉多收的文字。

    ``file_texts[i]`` 是第 i 个文件读出来的待译文字，``global_unique_texts`` 是它们的
    并集，两者就地更新。认不出语言的文件一条不去。返回去掉的条数（按文件累计）。
    """
    dropped_total = 0
    for index, path in enumerate(file_paths):
        if index >= len(file_texts):
            break
        langs = tuple(source_langs_by_path.get(str(path), ()) or ())
        if not langs:
            continue
        text_set = file_texts[index]
        kept = drop_texts_ruled_out_by_detected_source(
            text_set,
            source_langs=langs,
            target_lang=target_lang,
        )
        if len(kept) != len(text_set):
            dropped_total += len(text_set) - len(kept)
            file_texts[index] = kept
    if dropped_total:
        global_unique_texts.clear()
        for text_set in file_texts:
            global_unique_texts.update(text_set)
    return dropped_total


def is_same_han_spelling_in_chinese(source: str, translation: str | None, target_lang: str) -> bool:
    """目标是中文、原文只有汉字、模型原样还回来：中日（韩）写法相同的词，算已是中文。

    「品名」「数量」「安全管理」在日文和中文里写法一样，模型原样返回是对的。以前 Word
    把它当成没翻成功，重翻几轮再标需复核，体检还报「仍有未译原文」（#283 本机复测）。
    只认整段都是汉字（可夹空格、数字和标点）：带假名、谚文、字母的照常走校验。
    """
    if not is_chinese_lang(target_lang):
        return False
    text = str(source or "").strip()
    if not text or str(translation or "").strip() != text:
        return False
    if not _contains_chinese(text) or _KANA_OR_HANGUL_RE.search(text):
        return False
    if is_traditional_chinese(target_lang) and has_simplified_characters(text):
        # 译成繁体时原样还回来的简体字是没转成繁体，不是写法相同。
        return False
    return not any(char.isalpha() and not _contains_chinese(char) for char in text)
