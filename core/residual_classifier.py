# -*- coding: utf-8 -*-
"""
残留中文分类与确定性修复（Word / Excel 两条流水线共用）。

设计背景见 docs/archive/redesign/2026-08-14_residual_repair_pipeline.md。
核心立场：残留中文是「类的问题」而不是「量的问题」——1~3 字的序号残留
和 4 字以上的成句未译需要完全不同的处置，量阈值无法区分它们。

本模块只依赖标准库，不 import 任何流水线模块（translation_filter、
task_runner、word_task_runner 反向依赖本模块），保证两条流水线共享
同一份判定逻辑。
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext

# 与 translation_filter 既有检测保持同一 CJK 范围（一-龥）。
CJK_SPAN_RE = re.compile(r"[一-龥]+")

# 「数字 + 中文日期/数量单位」的权威定义。translation_filter 的
# _residual_cn_date_unit_issue 使用同一模式（单一来源，勿另抄一份）。
CN_DATE_UNIT_RE = re.compile(r"\d+\s*(?:周岁|[万萬]元|岁|元|年|月|日|时|分)")

# 残留类别（详见设计文档 §3.1）
CATEGORY_NUMBERING_PREFIX = "numbering_prefix"  # 段首结构序号：（四）、3、第1节 → 确定性修复
CATEGORY_CN_DATE_UNIT = "cn_date_unit"          # 数字+中文单位：2026年 → 阻断重译
CATEGORY_QUANTITY_UNIT = "quantity_unit"        # 万/亿 → 放行 + 记录
CATEGORY_TERM_FRAGMENT = "term_fragment"        # ≤3 字、嵌在目标语成句中 → 外科修补
CATEGORY_SENTENCE_BLOCK = "sentence_block"      # 成句未译 → 带反馈重译

# 目标语为中文/日文时不存在「残留中文」问题（与 _light_residual_chinese_issue 一致）
RESIDUAL_EXEMPT_TARGET_LANGS = frozenset({"zh", "ja"})

# 与 core.language_registry.CUSTOM_TARGET_LANG_PREFIX 相同（本模块只依赖标准库，
# 测试里核对两者一致）。
_CUSTOM_TARGET_LANG_PREFIX = "x-custom-"
_CJK_SCRIPT_RE = re.compile(r"[一-龥぀-ヿ가-힯]")
# 连着两个以上的汉字/假名/谚文才算「这门语言真在用它写字」：汉字书写的译文里总有
# 「本工程」「工期為」这样的双字词。拉丁文里夹带的「2031年5月6日」只剩单字，
# 「1,2 万 EUR」也只有孤零零一个「万」。
_CJK_SCRIPT_WORD_RE = re.compile(r"[一-龥぀-ヿ가-힯]{2,}")
# 一个汉字抵三个字母：同一句话用汉字写出来只有字母文字三分之一上下的长度
# （「工期為18個月」对「durée 18 mois」），按 1:1 比字数会把正常译文判成拉丁文，
# 这正是高-10 的成因。
_CJK_CHAR_WEIGHT = 3
# 连着四个以上的拉丁词（中间只隔空格）就是一句拉丁文本身，不是引用的条款名：
# 「The Contractor shall submit 施工方案」里的汉字是漏翻，不能按 1:3 放过。
# 引用的条款名、标准号一般只有两三个词（Practical Completion、Notice to Proceed）。
_LATIN_SENTENCE_RE = re.compile(r"(?:[A-Za-zÀ-ɏ]+\s+){3,}[A-Za-zÀ-ɏ]+")


def _non_cjk_letter_count(text: str) -> int:
    """CJK 以外的字母数：拉丁、西里尔、希腊、阿拉伯等一律算，数字与符号不算。"""
    return sum(1 for char in text if char.isalpha() and not _CJK_SCRIPT_RE.match(char))


def is_residual_exempt_target(target_lang: str, target_text: str | None = None) -> bool:
    """Whether Han characters in a translation into ``target_lang`` are normal.

    Built-in Chinese and Japanese (any region suffix) are always exempt.
    User-defined target languages carry no script information, and users of
    this app name them in Chinese whatever they are (「繁體中文」「粵語」but also
    「法语（瑞士）」), so a custom language is judged by the translation itself:
    the translation is written in CJK when it contains CJK words (本工程、工期為)
    and its CJK characters, counted at their own density — one CJK character
    per three letters — are not outnumbered by the rest of the text. Contract
    terms and standard numbers (Practical Completion、ISO 9001) do not tip that
    balance, while a Latin-script translation carrying a leftover
    「2031年5月6日」does: there the CJK side is a pair of one-character
    fragments, and 3 × 3 characters do not outweigh a whole French sentence.

    Comparing raw character counts on a 1:1 basis (the earlier rule) is what
    let a Traditional Chinese translation that quotes English contract terms
    fall below the threshold and be reset to the source text — the bug this
    fixes (audit 高-10).
    """
    lang = str(target_lang or "").strip().lower()
    if re.split(r"[-_]", lang, maxsplit=1)[0] in RESIDUAL_EXEMPT_TARGET_LANGS:
        return True
    if not lang.startswith(_CUSTOM_TARGET_LANG_PREFIX) or target_text is None:
        return False
    if not _CJK_SCRIPT_WORD_RE.search(target_text):
        return False
    cjk = len(_CJK_SCRIPT_RE.findall(target_text))
    weight = 1 if _LATIN_SENTENCE_RE.search(target_text) else _CJK_CHAR_WEIGHT
    return cjk * weight >= _non_cjk_letter_count(target_text)


# 汉字和假名（不含「・」「ー」这类各种文字都可能照用的符号）。
_HAN = "々〆〇㐀-鿿\uf900-\ufaff\U00020000-\U0003ffff"
_KANA = "ぁ-ゖゝゞァ-ヺヽヾㇰ-ㇿ"
_KANA_RE = re.compile(f"[{_KANA}]")
_HAN_KANA_RE = re.compile(f"[{_HAN}{_KANA}]")
_WIDTH_FORMS_RE = re.compile(r"[\uff01-\uffee]+")
_BRACKET_CATEGORIES = frozenset({"Ps", "Pe", "Pi", "Pf"})


def _without_brackets_and_width(text: str) -> str:
    """去掉括号、空格和全半角差别。"""
    folded = _WIDTH_FORMS_RE.sub(lambda match: unicodedata.normalize("NFKC", match.group()), text)
    return "".join(
        char for char in folded if not char.isspace() and unicodedata.category(char) not in _BRACKET_CATEGORIES
    )


def short_word_left_untranslated(source_text: str, target_text: str, target_lang: str) -> bool:
    """短词译文是不是没译干净、不能自动存成场景词条。

    只管「要不要存」，不是质检：拿不准就不存，少存一条下次重译，存错会一直用错。所以比残留分类严，
    也不看 :func:`is_residual_exempt_target`（它见到两个连着的汉字或假名就整条放行）。
    """
    if _without_brackets_and_width(source_text) == _without_brackets_and_width(target_text):
        return True
    lang = str(target_lang or "").strip().lower()
    base = re.split(r"[-_]", lang, maxsplit=1)[0]
    if base == "ja":
        return False
    # NFKC 把半角假名和「㈱」「㋐」这类合成字符还原成普通的汉字、假名再比。
    source = unicodedata.normalize("NFKC", source_text)
    target = unicodedata.normalize("NFKC", target_text)
    if base == "zh":
        return bool(set(_KANA_RE.findall(target)) & set(source))
    found = set(_HAN_KANA_RE.findall(target))
    if lang.startswith(_CUSTOM_TARGET_LANG_PREFIX):
        # 不知道自定义语言用什么字书写（「粵語」把「图」译成「圖」是对的），只认原文里也有的字。
        found &= set(source)
    return bool(found)


_CN_NUM_CHARS = "零一二三四五六七八九十"
_CN_DIGIT_VALUE = {c: i for i, c in enumerate("零一二三四五六七八九")}

# 段首结构序号：（四）/ (四) / 四、 / 四. / 第X节（X 可为汉字或数字，节可省略）。
# 「第X」两支的 (?![一-龥]) 是硬约束：前缀边界后紧跟汉字时（第三|方、第五节|点、
# 第二部|分）它不是序号而是词语的前半截——按序号切割会把正文砍掉半截。
NUMBERING_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"[（(]\s*[%(cn)s]{1,3}\s*[）)]"
    r"|[%(cn)s]{1,3}\s*[、\.．]"
    r"|第\s*[%(cn)s0-9０-９]{1,3}\s*(?:[节章条款项]|部分)(?![一-龥])"
    r"|第\s*[%(cn)s0-9０-９]{1,3}(?![一-龥])"
    r")" % {"cn": _CN_NUM_CHARS}
)

_PAREN_CN_PREFIX_RE = re.compile(r"^(\s*)[（(]\s*([%s]{1,3})\s*[）)]" % _CN_NUM_CHARS)
_SECTION_CN_PREFIX_RE = re.compile(
    r"^(\s*)第\s*([%s0-9０-９]{1,3})\s*([节章条款项])(?![一-龥])" % _CN_NUM_CHARS
)

# 源锚定替换后残留的枚举分隔符（「第一、」只匹配到「第一」时留下的顿号）。
# ASCII 句点后跟数字时是小数/多级编号的一部分，不能吃。
_DANGLING_ENUM_SEPARATOR_RE = re.compile(r"^\s*(?:[、，]|[\.．](?!\d))\s*")

# 目标语单词（用于判断残留是否「嵌在成句译文中」）：拉丁（含扩展）/西里尔/希腊
_TARGET_WORD_RE = re.compile(r"[A-Za-zÀ-ɏͰ-ϿЀ-ӿ]{2,}")

_ROMAN_NUMERALS = [
    "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X",
    "XI", "XII", "XIII", "XIV", "XV", "XVI", "XVII", "XVIII", "XIX", "XX",
]

# 同级序号惯例族：探测既有译文使用哪一族，供确定性修复对齐
CONVENTION_PAREN_ROMAN = "paren_roman"
CONVENTION_PAREN_ARABIC = "paren_arabic"
CONVENTION_ARABIC_DOT = "arabic_dot"
_CONVENTION_PATTERNS = (
    (CONVENTION_PAREN_ROMAN, re.compile(r"^\s*\(\s*([IVX]{1,5})\s*\)")),
    (CONVENTION_PAREN_ARABIC, re.compile(r"^\s*\(\s*(\d{1,2})\s*\)")),
    (CONVENTION_ARABIC_DOT, re.compile(r"^\s*(\d{1,2})[\.．]\s")),
)

# 源段以阿拉伯数字编号开头（5.5.3 / 3.1施工 / 7、）：残留序号可直接从源段还原。
# 实测依据：交付文档里出现过源段「5.5.3 …」被译成「三、…」——模型把编号本身
# 改掉了，此时按同级惯例翻译「三」反而是错的，唯一正确的修复是抄回源编号。
_SOURCE_ARABIC_PREFIX_RE = re.compile(r"^\s*(\d+(?:[\.．]\d+)*)([、\.．])?")
# 数字后随这些字符时它是年份/数量而不是编号（2026年、3.5米），不作源锚点
_NON_NUMBERING_UNIT_CHARS = frozenset("年月日时分秒岁元米厘毫吨千克kmKM%万亿萬億")
_FW_DIGIT_DOT_TRANS = str.maketrans("０１２３４５６７８９．", "0123456789.")


def _source_arabic_prefix_label(source_text: str) -> str | None:
    """源段的阿拉伯编号前缀 → 还原用标签；证据不足返回 None。

    单级数字必须带显式分隔符（7、/ 3.）才算编号；多级（5.5.3 / 3.1）
    后随空白或非单位汉字即可。这样年份（2026年）、数量（3.5米、7 台）
    都不会被误当成编号锚点。
    """
    text = str(source_text or "")
    match = _SOURCE_ARABIC_PREFIX_RE.match(text)
    if not match or not match.group(1):
        return None
    token = match.group(1).translate(_FW_DIGIT_DOT_TRANS)
    if match.group(2):
        return f"{token}."
    follower = text[match.end(): match.end() + 1]
    if follower and not follower.isspace():
        if not CJK_SPAN_RE.match(follower) or follower in _NON_NUMBERING_UNIT_CHARS:
            return None
    if "." not in token:
        return None
    return token

# 「第X节/章」的目标语写法（仅收录可确定性替换的语言；未收录语言只报告不代改）
_SECTION_WORD_BY_LANG = {
    "fr": {"节": "Section", "章": "Chapitre", "条": "Article"},
    "en": {"节": "Section", "章": "Chapter", "条": "Article"},
}

# 节标题写法族（文档级一致性巡检用）
HEADING_FORM_SECTION_N = "section_n"        # Section 2 / Chapitre 2
HEADING_FORM_ORDINAL_WORD = "ordinal_word"  # Deuxième section
_HEADING_SECTION_N_RE = re.compile(
    r"^\s*(Section|Chapitre|Chapter|Article)\s+(\d{1,3})\b", re.IGNORECASE
)
_HEADING_ORDINAL_RE = re.compile(
    r"^\s*([A-Za-zÀ-ɏ]+)\s+(section|chapitre|chapter)\b[\s—–\-]*",
    re.IGNORECASE,
)
_FR_ORDINAL_VALUE = {
    "première": 1, "premier": 1, "deuxième": 2, "seconde": 2, "second": 2,
    "troisième": 3, "quatrième": 4, "cinquième": 5, "sixième": 6,
    "septième": 7, "huitième": 8, "neuvième": 9, "dixième": 10,
    "onzième": 11, "douzième": 12, "treizième": 13, "quatorzième": 14,
    "quinzième": 15, "seizième": 16, "dix-septième": 17, "dix-huitième": 18,
    "dix-neuvième": 19, "vingtième": 20,
    # "second" 与法语拼写相同，法语块里已收录
    "first": 1, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}


@dataclass(frozen=True)
class ResidualSpan:
    """译文中一个残留中文片段的分类结果。"""

    text: str      # 残留文本（numbering_prefix 为整个序号前缀，其余为 CJK 连续片段）
    start: int     # 在译文中的字符偏移
    category: str  # CATEGORY_* 之一


@dataclass(frozen=True)
class ResidualSummary:
    """一段译文的残留总评，供验收层直接使用。"""

    spans: tuple[ResidualSpan, ...] = ()
    # 必须阻断（cn_date_unit / sentence_block）：不允许带着这些残留放行
    blocking: bool = False
    # 存在可自动修复或需外科修补的残留（numbering_prefix / term_fragment）
    repairable: bool = False
    # 仅剩可放行残留（quantity_unit），或完全干净
    releasable: bool = True
    categories: tuple[str, ...] = ()


def parse_cn_numeral(text: str) -> int | None:
    """汉字数字 → 整数（支持 一~九十九；也接受阿拉伯/全角数字）。"""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    normalized = cleaned.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if normalized.isdigit():
        value = int(normalized)
        return value if value > 0 else None
    if not set(cleaned) <= set(_CN_NUM_CHARS):
        return None
    if "十" not in cleaned:
        if len(cleaned) == 1:
            value = _CN_DIGIT_VALUE.get(cleaned)
            return value if value else None
        return None
    tens_part, _, units_part = cleaned.partition("十")
    tens = _CN_DIGIT_VALUE.get(tens_part, None) if tens_part else 1
    units = _CN_DIGIT_VALUE.get(units_part, None) if units_part else 0
    if tens is None or units is None or tens == 0:
        return None
    return tens * 10 + units


def classify_residual_spans(
    target_text: str,
    *,
    target_lang: str = "",
) -> list[ResidualSpan]:
    """
    对译文中的每个残留中文片段按「它是什么」分类。

    干净译文返回空列表。同一序号前缀内的多个 CJK 片段合并为一条
    numbering_prefix（如 `第1节` 的「第」「节」两个片段）。
    """
    text = str(target_text or "")
    if not text or is_residual_exempt_target(target_lang, text):
        return []
    cjk_matches = list(CJK_SPAN_RE.finditer(text))
    if not cjk_matches:
        return []

    prefix_match = NUMBERING_PREFIX_RE.match(text)
    date_unit_ranges = [m.span() for m in CN_DATE_UNIT_RE.finditer(text)]
    target_word_count = len(_TARGET_WORD_RE.findall(text))

    spans: list[ResidualSpan] = []
    prefix_reported = False
    for match in cjk_matches:
        fragment, start = match.group(), match.start()
        if prefix_match and start < prefix_match.end():
            if prefix_reported:
                continue
            prefix_reported = True
            spans.append(
                ResidualSpan(
                    text=text[prefix_match.start():prefix_match.end()].strip(),
                    start=prefix_match.start(),
                    category=CATEGORY_NUMBERING_PREFIX,
                )
            )
            continue
        if any(s <= start and match.end() <= e for s, e in date_unit_ranges):
            # 仅当整个片段都落在「数字+单位」匹配内（2026年 的「年」）才算
            # 日期单位；片段只是与之沾边的长串（30日历天内完成全部工作）
            # 按长度正常分类，否则整句未译会被日期标签劫持而失去修复通道。
            category = CATEGORY_CN_DATE_UNIT
        elif set(fragment) <= {"万", "亿", "萬", "億"}:
            category = CATEGORY_QUANTITY_UNIT
        elif len(fragment) <= 3 and target_word_count >= 3:
            category = CATEGORY_TERM_FRAGMENT
        else:
            category = CATEGORY_SENTENCE_BLOCK
        spans.append(ResidualSpan(text=fragment, start=start, category=category))
    return spans


def summarize_residuals(
    target_text: str,
    *,
    target_lang: str = "",
) -> ResidualSummary:
    """分类 + 汇总成验收层可直接消费的总评。"""
    spans = tuple(classify_residual_spans(target_text, target_lang=target_lang))
    categories = tuple(sorted({span.category for span in spans}))
    blocking = any(
        span.category in (CATEGORY_CN_DATE_UNIT, CATEGORY_SENTENCE_BLOCK)
        for span in spans
    )
    repairable = any(
        span.category in (CATEGORY_NUMBERING_PREFIX, CATEGORY_TERM_FRAGMENT)
        for span in spans
    )
    releasable = not blocking and not repairable
    return ResidualSummary(
        spans=spans,
        blocking=blocking,
        repairable=repairable,
        releasable=releasable,
        categories=categories,
    )


# ---------------------------------------------------------------------------
# 同级序号惯例探测 + 确定性修复
# ---------------------------------------------------------------------------

def detect_sibling_convention(
    pairs,
    *,
    default: str = CONVENTION_PAREN_ARABIC,
) -> str:
    """
    从「源段以（X）系序号开头」的同族段落译文里投票，得出本文档的序号惯例。

    只统计同族源段，避免被正文步骤编号（1. 2. 3.）污染——这是 PoC 阶段
    实测踩过的坑。pairs 为 (source_text, target_text) 可迭代对象。
    """
    votes: dict[str, int] = {}
    for source_text, target_text in pairs:
        if not _PAREN_CN_PREFIX_RE.match(str(source_text or "")):
            continue
        for family, pattern in _CONVENTION_PATTERNS:
            if pattern.match(str(target_text or "")):
                votes[family] = votes.get(family, 0) + 1
                break
    if not votes:
        return default
    return max(votes, key=lambda family: votes[family])


_ROMAN_TO_VALUE = {
    numeral: index for index, numeral in enumerate(_ROMAN_NUMERALS, start=1)
}


def align_enum_prefix_to_convention(
    source_text: str,
    target_text: str,
    *,
    convention: str,
) -> str | None:
    """
    重译稿的序号前缀按文档惯例对齐（0 API）。

    带反馈重译的验收只看「无残留、数字不丢」，不管前缀写法——源段
    「（三）…」的重译稿开头写成「3.」也会通过，而全篇惯例可能是「(III)」。
    这里做确定性收口：源段以（X）系中文序号开头、重译稿以另一族目标语
    序号开头、且数值与源序号一致时，把前缀改写成惯例族写法。
    数值对不上（模型改了编号）、惯例未知、或重译稿本来就是惯例写法，
    一律返回 None——绝不猜，绝不多改。
    """
    source_match = _PAREN_CN_PREFIX_RE.match(str(source_text or ""))
    if not source_match:
        return None
    value = parse_cn_numeral(source_match.group(2))
    if value is None:
        return None
    label = format_enum_label(value, convention)
    if label is None:
        return None
    text = str(target_text or "")
    for family, pattern in _CONVENTION_PATTERNS:
        match = pattern.match(text)
        if match is None:
            continue
        if family == convention:
            return None
        token = match.group(1)
        if family == CONVENTION_PAREN_ROMAN:
            candidate_value = _ROMAN_TO_VALUE.get(token)
        else:
            candidate_value = int(token)
        if candidate_value != value:
            return None
        leading = text[: len(text) - len(text.lstrip())]
        rest = text[match.end():]
        separator = "" if (not rest or rest.startswith((" ", "\t"))) else " "
        return leading + label + separator + rest
    return None


def format_enum_label(value: int, convention: str) -> str | None:
    """按惯例族渲染序号：4 + paren_roman → \"(IV)\"。"""
    if value < 1:
        return None
    if convention == CONVENTION_PAREN_ROMAN:
        if value > len(_ROMAN_NUMERALS):
            return None
        return "(%s)" % _ROMAN_NUMERALS[value - 1]
    if convention == CONVENTION_PAREN_ARABIC:
        return "(%d)" % value
    if convention == CONVENTION_ARABIC_DOT:
        return "%d." % value
    return None


def deterministic_numbering_fix(
    target_text: str,
    *,
    convention: str,
    target_lang: str = "",
    source_text: str = "",
) -> str | None:
    """
    对 numbering_prefix 残留做零 API 的确定性替换。

    只改前缀，正文零接触。修复来源按可信度排序：
      1. 源段锚定：源段本身以阿拉伯数字编号开头（5.5.3 / 3.1）→ 抄回源编号。
         优先级最高——它不依赖任何推断，且覆盖「模型把编号改掉」的失败形态。
      2. 同级惯例：（X）族按 convention 投票结果替换。
      3. 第X节/章：按目标语词表替换（仅收录语言）。
    改不了（未知惯例、数字解析失败、未收录语言的第X节、裸「X、」无源锚点）
    就返回 None，让上层走外科修补或人工复核，绝不猜。
    """
    text = str(target_text or "")
    prefix = NUMBERING_PREFIX_RE.match(text)
    if prefix:
        label = _source_arabic_prefix_label(source_text)
        if label is not None:
            # 「第一、」只匹配到「第一」时会留下悬空顿号，一并吃掉
            rest = _DANGLING_ENUM_SEPARATOR_RE.sub("", text[prefix.end():], count=1)
            separator = "" if (not rest or rest.startswith((" ", "\t"))) else " "
            return (text[: prefix.start()] + label + separator + rest).rstrip()

    paren = _PAREN_CN_PREFIX_RE.match(text)
    if paren:
        value = parse_cn_numeral(paren.group(2))
        if value is None:
            return None
        label = format_enum_label(value, convention)
        if label is None:
            return None
        rest = text[paren.end():]
        # 全角括号在中文排版里不带后随空格，替换成拉丁序号后需要补一个
        separator = "" if (not rest or rest.startswith((" ", "\t"))) else " "
        return text[: paren.start()] + paren.group(1) + label + separator + rest

    section = _SECTION_CN_PREFIX_RE.match(text)
    if section:
        words = _SECTION_WORD_BY_LANG.get((target_lang or "").lower())
        if not words:
            return None
        word = words.get(section.group(3))
        if word is None:
            return None
        value = parse_cn_numeral(section.group(2))
        if value is None:
            return None
        rest = text[section.end():]
        separator = "" if rest.startswith((" ", "\t")) else " "
        return text[: section.start()] + section.group(1) + f"{word} {value}{separator}" + rest
    return None


# ---------------------------------------------------------------------------
# 数字 token 的跨语言归一（translation_filter / residual_repair 共用这一份）
# ---------------------------------------------------------------------------

# 千分位写法随语言而变：法语用（窄）空格 1 500、英语用逗号 1,500、德语用点
# 1.500、瑞士用撇号 1'500；数字体系也不止 ASCII（全角 １５００、阿拉伯-印度
# 数字 ١٥٠٠）。旧的 `\d+(?:[.,]\d+)?` + 「逗号换点」两条规则只认 ASCII 与小数
# 点，「1500天 → 1 500 jours」这种完全正确的译文会被判成「丢了数字 1500」，
# 译文随即被打回改写回原文。
_NUMBER_WS_SEP_CLASS = "[ \u00a0\u2007\u2009\u202f]"
_NUMBER_GROUP_SEP_CLASS = "[ \u00a0\u2007\u2009\u202f'\u2019]"
# 千分位组必须正好 3 位且后面不再接数字，"1 5000" 才不会被并成一个 token。
NUMBER_TOKEN_PATTERN = (
    r"\d+(?:(?:%s|[.,])\d{3}(?!\d))*(?:[.,]\d+)?" % _NUMBER_GROUP_SEP_CLASS
)
NUMBER_TOKEN_RE = re.compile(NUMBER_TOKEN_PATTERN)
_NUMBER_GROUP_SEP_RE = re.compile(_NUMBER_GROUP_SEP_CLASS)
# 空白类分隔符单独留一份。撇号只可能是千分位（1'500），空白却身兼两职：既是
# 法语的千分位，也是「尺寸 100 200」里把两个独立的数隔开的普通空格。二者无法
# 从字形上分辨，所以带空白的 token 一律保留两种读法，见 number_group_readings。
_NUMBER_WS_SEP_RE = re.compile(_NUMBER_WS_SEP_CLASS)


def fold_unicode_digits(text: str) -> str:
    """把任意数字体系的数位折成 ASCII（１→1、١→1），其余字符原样保留。"""
    source = str(text or "")
    if source.isascii():
        return source
    folded: list[str] = []
    for char in source:
        if char.isascii() or not char.isdigit():
            folded.append(char)
            continue
        try:
            folded.append(str(unicodedata.digit(char)))
        except (TypeError, ValueError):
            folded.append(char)
    return "".join(folded)


def _decimal_digit_count(value: Decimal) -> int:
    try:
        return len(value.as_tuple().digits)
    except (AttributeError, TypeError, ValueError):
        return 0


def decimal_number_key(value: Decimal) -> str:
    """Decimal → 规范化字符串键（1500.00 与 1500 是同一个键）。

    decimal 默认上下文只有 28 位有效数字，normalize / quantize 一旦超出就抛
    InvalidOperation。30 位的银行账号、流水号是真实存在的文本，键取不出来会被
    配对器当成「译文丢了这个数」，一字未改的译文照样被打回原文——所以这里按
    实际位数临时抬高精度。键的用途是「同值判等」，任何舍入都会制造假失败。
    """
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, _decimal_digit_count(value) + 2)
        normalized = value.normalize()
        if normalized == normalized.to_integral_value():
            return str(normalized.quantize(Decimal(1)))
        return format(normalized, "f")


def scale_number_key(key: str, factor: Decimal) -> str:
    """已规范化的数值键 × 倍率（万 / 亿）→ 新的数值键。

    与 decimal_number_key 同理，倍率运算也要避开默认上下文的 28 位精度上限，
    否则长数字乘出来的是被静默舍入的错值。
    """
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, len(str(key)) + 20)
        return decimal_number_key(Decimal(key) * factor)


def _numeric_key(raw: str) -> str:
    """数字串 → 数值键；解析不出来时退回字面量，绝不返回空串。

    空键在 match_number_groups 里等价于「永远配不上」，会把原样保留的数字判成
    丢失。宁可退化成字符串比对（同写法仍判等），也不能给出空键。
    """
    try:
        return decimal_number_key(Decimal(raw))
    except (InvalidOperation, ValueError):
        return str(raw or "")


def _number_key_candidates(token: str) -> list[str]:
    """token 的数值解读列表，千分位读法在前（歧义时的首选）。"""
    cleaned = _NUMBER_GROUP_SEP_RE.sub("", fold_unicode_digits(token))
    if not cleaned:
        return []
    parts = re.split(r"[.,]", cleaned)
    if not parts or any(not piece.isdigit() for piece in parts):
        return []
    if len(parts) == 1:
        key = _numeric_key(parts[0])
        return [key] if key else []

    head, rest = parts[0], parts[1:]
    candidates: list[str] = []
    # 读法 A：所有分隔符都是千分位（1,500 / 1.500 / 1 500 → 1500）
    if 1 <= len(head) <= 3 and all(len(piece) == 3 for piece in rest):
        candidates.append(_numeric_key("".join(parts)))
    # 读法 B：最后一个分隔符是小数点，其余是千分位（1 500,25 → 1500.25）
    if all(len(piece) == 3 for piece in rest[:-1]) and rest[-1]:
        candidates.append(_numeric_key("".join(parts[:-1]) + "." + rest[-1]))
    return [key for key in dict.fromkeys(candidates) if key]


def canonical_number_keys(token: str) -> frozenset[str]:
    """一个数字 token 的全部合理数值解读。

    「1,500」在英文里是 1500、在法文里是 1.5——单凭 token 无法消歧，所以两种
    读法都返回，比对时任取其一命中即算数字未丢。判定的目的是抓「数字消失」，
    在写法歧义上宁可放过也不能把正确译文打回。
    """
    return frozenset(_number_key_candidates(token))


def primary_number_key(token: str) -> str:
    """token 的首选数值键；无法解析时退回原样 token（永远不返回空串）。"""
    candidates = _number_key_candidates(token)
    return candidates[0] if candidates else str(token or "")


def split_number_token_segments(token: str) -> list[str]:
    """按空白类分隔符把 token 拆成「各自成数」的读法；无空白时返回单元素。"""
    return [seg for seg in _NUMBER_WS_SEP_RE.split(str(token or "")) if seg]


@dataclass(frozen=True)
class NumberGroup:
    """一个数字 token 的两种读法。

    whole 是「整体当一个数」的解读（1 500 → 1500）；parts 是「空白只是分隔符、
    各段各自成数」的解读（100 200 → 100 与 200）。token 里没有空白时 parts 为
    空元组——此时读法唯一，不存在歧义。
    """

    token: str = ""
    whole: frozenset[str] = frozenset()
    parts: tuple[frozenset[str], ...] = ()


def number_group_readings(token: str) -> NumberGroup:
    """token → 它的整体读法与逐段读法。

    空格在千分位上是法语标准写法（1 500），在正文里又是最普通的分隔符
    （「尺寸 100 200」是两个数）。只保留其中一种读法都会造假失败：只当千分位
    会把「100 200 → 100/200」判成丢数字，只当分隔符会把「1500 → 1 500」判成
    丢数字。所以两种读法都留着，配对时任一成立即算数字没丢。
    """
    text = str(token or "")
    segments = split_number_token_segments(text)
    parts = (
        tuple(canonical_number_keys(segment) for segment in segments)
        if len(segments) > 1
        else ()
    )
    return NumberGroup(token=text, whole=canonical_number_keys(text), parts=parts)


def number_groups(text: str) -> list[NumberGroup]:
    """按出现顺序给出文本中每个数字 token 的读法组。"""
    return [
        number_group_readings(match.group(0))
        for match in NUMBER_TOKEN_RE.finditer(str(text or ""))
    ]


class _TargetNumberPool:
    """译文侧可被消耗的数值单元。

    每个 token 要么被整体消耗（1 500 当作 1500），要么被逐段消耗（100 200 里
    的 100 与 200 分别配给不同的源数字）——两条路互斥：一旦拆开用过一段，
    整体读法就不再成立。
    """

    __slots__ = ("_wholes", "_atoms")

    def __init__(self, groups) -> None:
        # _wholes[i] 非空 == 第 i 个 token 尚未被消耗过任何一段，整体读法仍可用。
        self._wholes: list[set[str]] = []
        self._atoms: list[list[set[str]]] = []
        for group in groups:
            self._wholes.append(set(group.whole))
            atoms = group.parts if group.parts else (group.whole,)
            self._atoms.append([set(atom) for atom in atoms])

    def snapshot(self):
        return (
            [set(keys) for keys in self._wholes],
            [[set(atom) for atom in atoms] for atoms in self._atoms],
        )

    def restore(self, saved) -> None:
        self._wholes, self._atoms = saved

    def take(self, wanted: set[str]) -> bool:
        """消耗一个与 wanted 同值的单元；成功返回 True。"""
        if not wanted:
            return False
        # 先试整体：整体读法命中就把这个 token 连同各段一起消耗掉。
        for index, whole in enumerate(self._wholes):
            if whole & wanted:
                self._wholes[index] = set()
                self._atoms[index] = []
                return True
        # 再试逐段：拆用任意一段后，该 token 的整体读法随即作废。
        for index, atoms in enumerate(self._atoms):
            for position, atom in enumerate(atoms):
                if atom & wanted:
                    atoms.pop(position)
                    self._wholes[index] = set()
                    return True
        return False


def match_number_groups(source_groups, target_groups) -> list[int]:
    """贪心一对一配对，返回源侧没有对应数值的读法组下标。

    每个源 token 先按整体读法找对应；找不到且它自身含空白时，退化成「逐段都
    要找到」——两个数挨着写（尺寸 100 200）而译文换了分隔符（100/200）时靠
    这一步救回。逐段配对是事务性的：有一段落空就整体回滚并判为丢失，不留下
    被半途消耗掉的译文数字去连累后面的 token。
    """
    pool = _TargetNumberPool(target_groups)
    missing: list[int] = []
    for index, group in enumerate(source_groups):
        if pool.take(set(group.whole)):
            continue
        if group.parts:
            saved = pool.snapshot()
            if all(pool.take(set(part)) for part in group.parts):
                continue
            pool.restore(saved)
        missing.append(index)
    return missing


# 「2026年10月12日」按内置规则要换成目标语言的写法，月份数字因此常常变成月份名
# （12 octobre 2026、October 12, 2026）。数字完整性校验只认数字，若不放行月份名，
# 这类完全正确的译文会被判「缺数字」、整格退回原文。原文里「数字+月」的那个数字
# 在译文里换成了该月的月份名，就视为保留；表里没有的语言维持原判（退回 + 复核）。
# 写法按小写比较；带 * 的是要变格的词干（октября、жовтня），其余只认整词。
_MONTH_NAME_STEMS: dict[int, tuple[str, ...]] = {
    1: ("january", "jan", "janvier", "janv", "enero", "janeiro", "gennaio", "januar", "jänner", "januari", "ianuarie", "ocak", "stycznia", "styczeń", "январ*", "січ*", "ιανουαρ*", "يناير"),
    2: ("february", "feb", "février", "fevrier", "févr", "fevr", "febrero", "fevereiro", "febbraio", "februar", "februari", "februarie", "şubat", "subat", "lutego", "luty", "феврал*", "лют*", "φεβρουαρ*", "فبراير"),
    3: ("march", "mar", "mars", "marzo", "março", "marco", "märz", "maart", "maret", "martie", "mart", "marca", "marzec", "март*", "берез*", "μαρτ*", "مارس"),
    4: ("april", "apr", "avril", "abril", "aprile", "aprilie", "nisan", "kwietnia", "kwiecień", "апрел*", "квіт*", "απριλ*", "أبريل", "ابريل"),
    5: ("may", "mai", "mayo", "maio", "maggio", "mei", "mayıs", "mayis", "maja", "maj", "май", "мая", "трав*", "μαΐ*", "μαι*", "مايو"),
    6: ("june", "jun", "juin", "junio", "junho", "giugno", "juni", "iunie", "haziran", "czerwca", "czerwiec", "июн*", "черв*", "ιουν*", "يونيو"),
    7: ("july", "jul", "juillet", "juil", "julio", "julho", "luglio", "juli", "iulie", "temmuz", "lipca", "lipiec", "июл*", "лип*", "ιουλ*", "يوليو"),
    8: ("august", "aug", "août", "aout", "agosto", "augustus", "agustus", "ogos", "ağustos", "agustos", "sierpnia", "sierpień", "август*", "серп*", "αυγουστ*", "أغسطس", "اغسطس"),
    9: ("september", "sep", "sept", "septembre", "septiembre", "setembro", "settembre", "septembrie", "eylül", "eylul", "września", "wrzesień", "сентябр*", "верес*", "σεπτεμβρ*", "سبتمبر"),
    10: ("october", "oct", "octobre", "octubre", "outubro", "ottobre", "oktober", "okt", "octombrie", "ekim", "października", "październik", "октябр*", "жовт*", "οκτωβρ*", "أكتوبر", "اكتوبر"),
    11: ("november", "nov", "novembre", "noviembre", "novembro", "nopember", "noiembrie", "kasım", "kasim", "listopada", "listopad", "ноябр*", "листопад*", "νοεμβρ*", "نوفمبر"),
    12: ("december", "dec", "décembre", "decembre", "diciembre", "dezembro", "dicembre", "dezember", "desember", "disember", "decembrie", "aralık", "aralik", "grudnia", "grudzień", "декабр*", "груд*", "δεκεμβρ*", "ديسمبر"),
}
# 「3个月」的「个」挡在数字和「月」之间，不会被当成月份。
_CN_MONTH_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月")
# 「12.10.2026」这类点号日期：NUMBER_TOKEN_RE 会把「12.10」读成小数，统一成斜杠写法再比。
_DOTTED_DATE_RE = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})\.(\d{2,4})(?![\d.])")


def _has_month_name(text: str, month: int) -> bool:
    lowered = text.lower()
    for stem in _MONTH_NAME_STEMS.get(month, ()):
        # 带 * 的是词干（俄语、乌克兰语、希腊语要变格），按词首匹配；其余只认整词，
        # 免得 major、junior 被当成月份名。
        if stem.endswith("*"):
            pattern = rf"(?<![^\W\d_]){re.escape(stem[:-1])}"
        else:
            pattern = rf"(?<![^\W\d_]){re.escape(stem)}(?![^\W\d_])"
        if re.search(pattern, lowered):
            return True
    return False


def months_written_as_names(original: str, translated: str) -> list[int]:
    """原文里哪些「数字+月」的月份数字在译文里写成了该月的月份名，返回这些月份值。"""
    kept: list[int] = []
    translated = str(translated or "")
    for match in _CN_MONTH_RE.finditer(str(original or "")):
        month = int(match.group(1))
        if not 1 <= month <= 12:
            continue
        if _has_month_name(translated, month):
            kept.append(month)
    return kept


# 译文写成汉字的数（外译中：«4 côtés» → 「四边」、«1er choix» → 「一等品」、«12» → 「第十二条」、
# «50 %» → 「百分之五十」）。只认以数字字开头的一串（「千克」「百分之」里单独的单位字不算），
# 并先去掉「一些」「统一」「万一」这类不是数的常用词和「千克」「百分之」这类单位词。
_CN_NUMERAL_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
                      "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_NUMERAL_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUMERAL_BIG_UNITS = {"万": 10_000, "亿": 100_000_000}
#: 繁体的「萬」「億」先换成简体再读，词表和倍率不用各写一份。
SIMPLIFIED_MAGNITUDES = str.maketrans("萬億", "万亿")
_CN_NUMERAL_RUN_RE = re.compile(r"[零〇一二两三四五六七八九十][零〇一二两三四五六七八九十百千万亿]*")
_CN_NUMERAL_NON_NUMBER_WORDS = (
    "一些", "一般", "一致", "一起", "一旦", "一定", "一切", "统一", "唯一", "一直", "一同",
    "一律", "一并", "进一步", "一边", "一面", "一下", "一样", "一体", "万一", "千万", "一再",
    "一向", "一时", "一番", "一贯", "一概", "专一", "划一", "不一", "一经", "一方面", "之一般",
    # 带「千」「百」的单位词：「两千克」是 2 kg，不是 2000
    "千克", "千米", "千瓦", "千伏", "千帕", "千牛", "千焦", "千卡", "千赫", "百分之", "百分比", "百分点",
)


def _parse_cn_numeral_run(run: str) -> int | None:
    """「三千五百」→ 3500、「十二」→ 12、「二〇二六」→ 2026；写法不成立返回 None。"""
    if not run:
        return None
    if all(ch in _CN_NUMERAL_DIGITS for ch in run):
        if len(run) == 1:
            return _CN_NUMERAL_DIGITS[run]
        if "两" in run:
            return None
        return int("".join(str(_CN_NUMERAL_DIGITS[ch]) for ch in run))
    total = section = 0
    digit: int | None = None
    for ch in run:
        if ch in _CN_NUMERAL_DIGITS:
            if digit is not None and digit != 0:
                return None
            digit = _CN_NUMERAL_DIGITS[ch]
        elif ch in _CN_NUMERAL_UNITS:
            section += (1 if digit is None else digit) * _CN_NUMERAL_UNITS[ch]
            digit = None
        else:
            section += digit or 0
            total = (total + section) * _CN_NUMERAL_BIG_UNITS[ch]
            section, digit = 0, None
    return total + section + (digit or 0)


def chinese_numeral_values(text: str) -> list[int]:
    """译文里用汉字写的整数，按出现顺序。"""
    cleaned = str(text or "").translate(SIMPLIFIED_MAGNITUDES)
    for word in _CN_NUMERAL_NON_NUMBER_WORDS:
        cleaned = cleaned.replace(word, " ")
    values: list[int] = []
    for match in _CN_NUMERAL_RUN_RE.finditer(cleaned):
        value = _parse_cn_numeral_run(match.group(0))
        if value is not None:
            values.append(value)
    return values


def absorb_chinese_numerals(missing: list, translated: str, token_text) -> list:
    """原文的整数在译文里写成了汉字（「4」→「四」）：每个这样的汉字数抵掉一个同值的缺失数字。"""
    if not missing:
        return missing
    values = chinese_numeral_values(translated)
    if not values:
        return missing
    still_missing = []
    for item in missing:
        value = str(token_text(item) or "").strip()
        if value.isdigit() and int(value) in values:
            values.remove(int(value))
            continue
        still_missing.append(item)
    return still_missing


def normalize_dotted_dates(text: str) -> str:
    """「12.10.2026」→「12/10/2026」，免得「12.10」被读成一个小数。"""
    return _DOTTED_DATE_RE.sub(r"\1/\2/\3", str(text or ""))


# 译文里同一个日期的写法：2031年3月17日、2031-03-17、17.03.2031、17/03/2031、17 mars 2031、March 17, 2031。
_DATE_YMD_RE = re.compile(r"(?<![\d.])(\d{4}|\d{2}(?=\s*年))\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})(?![\d.]*\d)")
_DATE_DMY_RE = re.compile(r"(?<![\d.])(\d{1,2})([./-])(\d{1,2})\2(\d{4}|\d{2})(?![\d.]*\d)")
_DATE_D_NAME_Y_RE = re.compile(r"(?<![\d.])(\d{1,2})(?:er|st|nd|rd|th|\.)?\s+(?:de\s+|of\s+)?([^\W\d_]{2,20})\.?,?\s+(?:de\s+)?(\d{4})(?!\d)")
_DATE_NAME_D_Y_RE = re.compile(r"([^\W\d_]{2,20})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})(?!\d)")
_SOURCE_DOTTED_DATE_RE = re.compile(
    r"(?<![\d.])(?:(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})|(\d{4})\.(\d{1,2})\.(\d{1,2}))(?![\d.]*\d)"
)


def _written_dates(text: str) -> list[tuple[int, int, str, str | None, tuple[int, int]]]:
    """译文里写全了年月日的日期：（日，月，年，月份名，位置）；月份写成名字时月是 0。"""
    dates: list[tuple[int, int, str, str | None, tuple[int, int]]] = []
    for m in _DATE_YMD_RE.finditer(text):
        dates.append((int(m[3]), int(m[2]), m[1], None, m.span()))
    for m in _DATE_DMY_RE.finditer(text):
        dates.append((int(m[1]), int(m[3]), m[4], None, m.span()))
    for m in _DATE_D_NAME_Y_RE.finditer(text):
        dates.append((int(m[1]), 0, m[3], m[2], m.span()))
    for m in _DATE_NAME_D_Y_RE.finditer(text):
        dates.append((int(m[2]), 0, m[3], m[1], m.span()))
    return dates


def without_kept_dates(source: str, target: str) -> tuple[str, str]:
    """去掉两边都有的同一个日期，剩下的再比数字。

    「17.03.2031」按数字读是小数 17.03 和 2031，写对了的「2031年3月17日」也会被当成丢了数字。
    只认年、月、日三样都对得上的：点号日期按「日.月.年」读（月大于 12 时按「月.日.年」），两位的年份和
    四位的末两位相同就算同一年。对不上的（日、年改了，日月对调）原样留着，照旧报出来。
    """
    source, target = str(source or ""), str(target or "")
    for match in reversed(list(_SOURCE_DOTTED_DATE_RE.finditer(source))):
        if match[3]:
            day, month, year = int(match[1]), int(match[2]), match[3]
            if month > 12:
                day, month = month, day
        else:
            day, month, year = int(match[6]), int(match[5]), match[4]
        if not (1 <= day <= 31 and 1 <= month <= 12):
            continue
        for other_day, other_month, other_year, name, (start, end) in _written_dates(target):
            same = target[start:end] == match[0] or (
                other_day == day and (_has_month_name(name, month) if name else other_month == month)
                and year[-min(len(year), len(other_year)):] == other_year[-min(len(year), len(other_year)):]
            )
            if same:
                # 换成不是数字也不是分隔符的字符，两边的数字不会连到一起。
                source = f"{source[:match.start()]}|{source[match.end():]}"
                target = f"{target[:start]}|{target[end:]}"
                break
    return source, target


def missing_number_tokens(source_text: str, target_text: str) -> list[str]:
    """源文里出现、译文里找不到的数字 token（原样返回源文写法，供报错文案用）。

    月份数字写成了月份名（2026年10月12日 → 12 octobre 2026）不算丢，见
    ``months_written_as_names``。
    """
    source_text, target_text = without_kept_dates(source_text, target_text)
    target_text = normalize_dotted_dates(target_text)
    source_groups = number_groups(source_text)
    missing_indexes = match_number_groups(source_groups, number_groups(target_text))
    missing = [source_groups[index].token for index in missing_indexes]
    if not missing:
        return missing
    months_as_names = months_written_as_names(source_text, target_text)
    still_missing: list[str] = []
    for token in missing:
        value = str(token or "").strip()
        if value.isdigit() and int(value) in months_as_names:
            months_as_names.remove(int(value))
            continue
        still_missing.append(token)
    return absorb_chinese_numerals(still_missing, target_text, lambda token: token)


def extract_number_tokens(text: str) -> list[str]:
    """按出现顺序提取数字 token 的规范化数值键。

    同一个数值不论写成 1500 / 1,500 / １５００ / ١٥٠٠ 都归到同一个键，序列本身
    仍按出现顺序返回（顺序比较的调用方靠它抓「3 与 5 互换」）。

    空白分组在这里一律按「各段各自成数」展开：本函数服务的是顺序全等比对，
    「100 200」与「100/200」必须给出同一条序列。空白确实是千分位时（1 500）
    两侧写法一致也照样相等，写法不一致则比对从严——拒收只是少做一次外科
    修补，不会把译文打回原文。
    """
    keys: list[str] = []
    for match in NUMBER_TOKEN_RE.finditer(str(text or "")):
        keys.extend(
            primary_number_key(segment)
            for segment in split_number_token_segments(match.group(0))
        )
    return keys


# ---------------------------------------------------------------------------
# 外科修补验收器（diff 受限）
# ---------------------------------------------------------------------------

# 修补稿相对原译文的净增长上限：残留片段每字符 6 字符 + 12。中文术语译成
# 法/英文的展开率通常在 6 倍以内；超过即视为模型在窗口内塞入自造内容。
_SURGICAL_GROWTH_PER_SPAN_CHAR = 6
_SURGICAL_GROWTH_BASE = 12


def surgical_repair_ok(
    original: str,
    repaired: str,
    spans,
    *,
    window: int = 12,
    target_lang: str = "",
) -> tuple[bool, str]:
    """
    机器验收外科修补稿：修补只允许发生在残留片段 ±window 字符内。

    spans: [(start, length), ...] —— 原译文中被允许修补的残留片段位置。
    四条硬规则（设计文档 §3.3）：
      1. 阻断级/可修复级残留必须已消除（复跑分类器，仅容忍 quantity_unit）；
      2. 所有编辑操作都落在允许窗口内（SequenceMatcher opcodes 逐一检查），
         且每处编辑与全文的净增长都有上限——窗口只约束原文侧偏移，不设
         增长上限的话一次窗口内 replace 就能塞进任意长度的自造内容；
      3. 数字序列完全不变（含顺序：窗口内的数字互换也必须拒收）。
    不满足任何一条即拒收，理由随返回值给出。
    """
    original = str(original or "")
    repaired = str(repaired or "")
    if not repaired.strip():
        return False, "repaired text is empty"

    leftover = classify_residual_spans(repaired, target_lang=target_lang)
    bad = [s for s in leftover if s.category != CATEGORY_QUANTITY_UNIT]
    if bad:
        return False, "repaired text still has blocking CJK: " + "、".join(
            s.text for s in bad
        )

    windows = [
        (max(0, int(start) - window), int(start) + int(length) + window)
        for start, length in spans
    ]
    if not windows:
        return False, "no repair spans given"
    span_char_total = sum(max(1, int(length)) for _start, length in spans)
    max_growth = (
        _SURGICAL_GROWTH_PER_SPAN_CHAR * span_char_total + _SURGICAL_GROWTH_BASE
    )
    if len(repaired) - len(original) > max_growth:
        return False, (
            f"repaired text grew too much: +{len(repaired) - len(original)} chars "
            f"(limit {max_growth})"
        )
    matcher = difflib.SequenceMatcher(None, original, repaired, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if not any(lo <= i1 and i2 <= hi for lo, hi in windows):
            return False, (
                f"edit outside allowed window: {tag} original[{i1}:{i2}]="
                f"{original[i1:i2]!r}"
            )
        if (j2 - j1) - (i2 - i1) > max_growth:
            return False, (
                f"edit inserts too much text: {tag} +{(j2 - j1) - (i2 - i1)} chars "
                f"(limit {max_growth})"
            )

    numbers_original = extract_number_tokens(original)
    numbers_repaired = extract_number_tokens(repaired)
    if numbers_original != numbers_repaired:
        return False, f"numbers changed: {numbers_original} -> {numbers_repaired}"
    return True, "ok"


# ---------------------------------------------------------------------------
# 文档级标题一致性
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class HeadingObservation:
    """一条节标题的译文写法观测。"""

    source_text: str
    target_text: str
    unit_key: str            # 由调用方决定（段索引 / 单元格地址 / unit_id）
    form: str | None = None  # HEADING_FORM_* 或 None（无法识别）
    value: int | None = None # 序号数值


@dataclass(frozen=True)
class HeadingConsistencyResult:
    majority_form: str | None = None
    observations: tuple[HeadingObservation, ...] = ()
    outliers: tuple[HeadingObservation, ...] = ()
    fixes: dict = field(default_factory=dict)  # unit_key -> 修复后的完整译文


_SOURCE_HEADING_RE = re.compile(
    r"^\s*第\s*[%s0-9０-９]{1,3}\s*[节章]" % _CN_NUM_CHARS
)


def is_section_heading_source(source_text: str) -> bool:
    return bool(_SOURCE_HEADING_RE.match(str(source_text or "")))


def _observe_heading(source_text: str, target_text: str, unit_key: str) -> HeadingObservation:
    text = str(target_text or "")
    match = _HEADING_SECTION_N_RE.match(text)
    if match:
        return HeadingObservation(
            source_text=source_text, target_text=text, unit_key=unit_key,
            form=HEADING_FORM_SECTION_N, value=int(match.group(2)),
        )
    match = _HEADING_ORDINAL_RE.match(text)
    if match:
        value = _FR_ORDINAL_VALUE.get(match.group(1).lower())
        if value is not None:
            return HeadingObservation(
                source_text=source_text, target_text=text, unit_key=unit_key,
                form=HEADING_FORM_ORDINAL_WORD, value=value,
            )
    return HeadingObservation(
        source_text=source_text, target_text=text, unit_key=unit_key,
    )


def check_heading_consistency(
    observations, *, target_lang: str = "", majority_form: str | None = None
) -> HeadingConsistencyResult:
    """
    对全篇「第X节/章」译文做写法聚类：多数派为准，离群者生成仅前缀重写稿。

    observations: (source_text, target_text, unit_key) 可迭代对象，调用方
    只送入 is_section_heading_source 为真的单元。逐段看每条都可能是正确
    译文，只有全文档聚在一起才看得出两套写法——所以这是独立的落盘后阶段。

    majority_form：调用方已在更大范围（全篇）投出的多数派。子集（如 TM
    入库配对）自行投票可能与全篇结论相反，把库改成与交付文件相左的写法；
    传入后跳过本地投票，直接以它为准。
    """
    observed = [
        _observe_heading(source_text, target_text, unit_key)
        for source_text, target_text, unit_key in observations
    ]
    votes: dict[str, int] = {}
    for item in observed:
        if item.form:
            votes[item.form] = votes.get(item.form, 0) + 1
    majority = majority_form or (max(votes, key=lambda form: votes[form]) if votes else None)
    if not majority:
        return HeadingConsistencyResult(observations=tuple(observed))
    outliers = tuple(
        item for item in observed if item.form and item.form != majority
    )
    fixes: dict = {}
    for item in outliers:
        fixed = _rewrite_heading_prefix(item, majority, target_lang=target_lang)
        if fixed is not None:
            fixes[item.unit_key] = fixed
    return HeadingConsistencyResult(
        majority_form=majority,
        observations=tuple(observed),
        outliers=outliers,
        fixes=fixes,
    )


def _rewrite_heading_prefix(
    observation: HeadingObservation,
    majority_form: str,
    *,
    target_lang: str = "",
) -> str | None:
    """离群标题 → 多数派写法，只动前缀。当前仅支持归一到 Section N 系。"""
    if majority_form != HEADING_FORM_SECTION_N or observation.value is None:
        # 归一到序数词写法需要词形变化知识，不做确定性改写，只报告。
        return None
    text = observation.target_text
    match = _HEADING_ORDINAL_RE.match(text)
    if not match:
        return None
    section_word = match.group(2)
    section_word = section_word[:1].upper() + section_word[1:].lower()
    rest = text[match.end():].lstrip(" —–-")
    return f"{section_word} {observation.value} {rest}".rstrip()
