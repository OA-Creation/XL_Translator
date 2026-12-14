"""记忆库译文的首字母大小写：只差首字母的两种写法不算两种译法；单独成行时首字母按习惯大写。

法文、英文等拉丁文字里，同一个词条放在句中是小写（« le système aéraulique »），单独一格、一个标签时
首字母大写（« Système aéraulique »）。这两种写法是同一个译法，不该在记忆库里报冲突，清洗也不该来回改。

只认「普通词」的首字母：全小写的词，或首字母大写、其余小写的词。缩写（PVC、HVAC）、
单位（mm、kg）、混写（pH、iPhone）、全大写的标题，大小写本身有含义，照旧逐字比较、不改。
"""

from __future__ import annotations

import re

from core.tm_text import normalize_tm_text_for_compare

# 小写才对的单位和量词：单独成行也不改成大写（« mm » 不是 « Mm »）。
_LOWERCASE_UNITS = frozenset(
    {
        "m", "mm", "cm", "dm", "km", "kg", "g", "mg", "t", "h", "min", "s", "ms",
        "ml", "l", "cl", "pcs", "pc", "ens", "u", "kw", "kva", "kwh", "v", "a", "hz",
        "pa", "mpa", "kpa", "bar", "lx", "db",
    }
)
# 开头的非字母部分（括号、引号、编号符号）+ 第一个词（只含字母）+ 其余。
_FIRST_WORD = re.compile(r"^(\W*)([^\W\d_]+)(.*)$", re.S)
# 原文开头是拉丁字母（英译法这类）：原文本身小写开头时，译文也照原文。
_LATIN_START = re.compile(r"^\W*[A-Za-zÀ-ÖØ-öø-ÿ]")


def _split_first_word(text: str) -> tuple[str, str, str] | None:
    match = _FIRST_WORD.match(text)
    if match is None:
        return None
    prefix, word, rest = match.groups()
    return prefix, word, rest


def _is_plain_lower(word: str) -> bool:
    return word.islower() and word.casefold() not in _LOWERCASE_UNITS


def _is_plain_capitalized(word: str) -> bool:
    return len(word) >= 2 and word[0].isupper() and word[1:].islower()


def only_initial_case_differs(left: object, right: object) -> bool:
    """两段译文是否只差第一个普通词的首字母大小写（« système aéraulique » / « Système aéraulique »）。

    空白、换行写法不同也算相同（与 ``normalize_tm_text_for_compare`` 一致）。缩写、单位、全大写、
    混写的词不算普通词：« PVC » 和 « Pvc »、« mm » 和 « Mm »、« pH » 和 « PH » 仍是两种写法。
    """
    a = normalize_tm_text_for_compare(str(left or ""))
    b = normalize_tm_text_for_compare(str(right or ""))
    if not a or not b or a == b:
        return False
    parts_a = _split_first_word(a)
    parts_b = _split_first_word(b)
    if parts_a is None or parts_b is None:
        return False
    prefix_a, word_a, rest_a = parts_a
    prefix_b, word_b, rest_b = parts_b
    if prefix_a != prefix_b or rest_a != rest_b:
        return False
    if word_a[1:] != word_b[1:] or word_a[:1].casefold() != word_b[:1].casefold():
        return False
    return all(_is_plain_lower(word) or _is_plain_capitalized(word) for word in (word_a, word_b))


def same_target_ignoring_initial_case(left: object, right: object) -> bool:
    """逐字相同（忽略空白写法），或只差首字母大小写。"""
    a = normalize_tm_text_for_compare(str(left or ""))
    b = normalize_tm_text_for_compare(str(right or ""))
    return a == b or only_initial_case_differs(a, b)


def fit_standalone_case(target: str, source: str = "") -> str:
    """整段复用（一格、一个标签单独就是这条词条）时，首字母按习惯大写。

    只改第一个普通的小写词（至少两个字母）；含数字的（« env. 3 m »）、单位、缩写、汉字等不改。
    原文本身是小写开头的拉丁文字（英译法的 « concrete »）时照原文，不改。
    """
    text = str(target or "")
    if not text or any(char.isdigit() for char in text):
        return text
    if source and _LATIN_START.match(source):
        source_parts = _split_first_word(source)
        if source_parts is not None and source_parts[1][:1].islower():
            return text
    parts = _split_first_word(text)
    if parts is None:
        return text
    prefix, word, rest = parts
    if len(word) < 2 or not _is_plain_lower(word):
        return text
    return prefix + word[0].upper() + word[1:] + rest
