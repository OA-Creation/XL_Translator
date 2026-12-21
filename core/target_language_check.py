"""译文是不是目标语言（R6.10 用，各格式通用）：中译法却译成英文这类明显的错。"""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from collections.abc import Callable

from core.residual_classifier import NUMBER_TOKEN_PATTERN, NumberGroup, match_number_groups, number_group_readings
from core.language_registry import get_target_lang_display
from core.text_language import (
    FOREIGN,
    LATIN_TARGET_LANGS,
    TARGET,
    base_lang,
    classify_text_language,
    has_latin_words,
    latin_language_scores,
    target_script_pattern,
)

_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_WORD_RE = re.compile(r"[^\W\d_]{2,}")



_RETRY_NUMBER_RE = re.compile(
    rf"(?<![\d.,])(?:\d+(?:[.,]\d+)?[eE][+-]?\d+|{NUMBER_TOKEN_PATTERN})"
)
_RETRY_MARK_RE = re.compile(r"⟦[^⟧]*⟧|</?g\d+>|<x\d+\s*/>")


def retry_quantities_match(source: str, translation: str) -> bool:
    """Compare signed, scaled and percentage quantities in either translation flow.

    Locale separators, leading fractions, scientific notation and punctuation around
    prose numbers are handled together. Chinese numeral characters are not treated as
    digits, while digits adjacent to Chinese words remain visible.
    """

    def groups(text: str) -> dict[tuple[str, str, int, str], list[NumberGroup]]:
        normalized = unicodedata.normalize(
            "NFKC", _RETRY_MARK_RE.sub(" ", str(text or ""))
        )
        normalized = normalized.translate(str.maketrans("−－＋٪٫٬", "--+%.,"))
        normalized = "".join(
            str(unicodedata.digit(char))
            if char.isdecimal() and not char.isascii()
            else char
            for char in normalized
        )
        normalized = re.sub(r"(?<!\d)(?=[.,]\d)", "0", normalized)
        # A zero integer part is never a thousands group (0.500 ≠ 500).
        normalized = re.sub(r"(?<![\d.,])0[.,]\d{3}(?!\d|[.,]\d)", lambda m: m[0] + "0", normalized)
        result: dict[tuple[str, str, int, str], list[NumberGroup]] = {}
        matches = list(_RETRY_NUMBER_RE.finditer(normalized))
        # Keep each operator with its two ordered operands. Standalone quantities
        # can still move with their clauses during translation.
        links = [""]
        for left, right in zip(matches, matches[1:]):
            gap = normalized[left.end():right.start()]
            operator = gap.strip()
            if operator in {"x", "X"}:
                operator = "×"
            links.append("".join(re.findall(r"[×÷*/⁄∕^+±=-]", operator)))
        links.append("")
        operand = 0
        for i, match in enumerate(matches):
            start, end = match.span()
            left = normalized[:start]
            right = normalized[end:]
            left_trimmed = left.rstrip()
            right_trimmed = right.lstrip()
            sign = (
                left_trimmed[-1:] if left_trimmed and left_trimmed[-1] in "+-±" else ""
            )
            if sign:
                left_trimmed = left_trimmed[:-1].rstrip()
            prefix = (
                left_trimmed[-1:] if left_trimmed and left_trimmed[-1] in "%‰‱" else ""
            )
            suffix = (
                right_trimmed[:1] if right_trimmed and right_trimmed[0] in "%‰‱" else ""
            )
            token = match.group()
            scientific = re.fullmatch(r"(.+?)[eE]([+-]?\d+)", token)
            if scientific:
                mantissa, exponent = scientific.groups()
                mantissa = mantissa.replace(",", ".")
                try:
                    scaled = format(
                        Decimal(mantissa) * (Decimal(10) ** int(exponent)), "f"
                    )
                    number = number_group_readings(scaled)
                except (InvalidOperation, ValueError, OverflowError):
                    number = number_group_readings(token)
            else:
                number = number_group_readings(token)
            position = 0
            if links[i] or links[i + 1]:
                operand += 1
                position = operand
            result.setdefault((sign, prefix or suffix, position, links[i]), []).append(number)
        return result

    before, after = groups(source), groups(translation)
    return before.keys() == after.keys() and all(
        not match_number_groups(before[key], after[key])
        and not match_number_groups(after[key], before[key])
        for key in before
    )


def is_cjk_lang(lang: str) -> bool:
    return str(lang or "").lower().startswith(("zh", "ja", "ko"))


def wrong_target_language(source: str, translation: str, target_lang: str) -> bool:
    """译文明显不是目标语言：中译法译成了英文、中译英还夹着整句中文、译成中文却是一句西文。

    只认有把握的：和原文一样（编号、型号原样保留）的、只有数字和代号的、程序拿不准语种的都不算。
    """
    value = str(translation or "").strip()
    if not value or value == str(source or "").strip():
        return False
    if is_cjk_lang(target_lang):
        # 译成中文：译文里一个汉字都没有，却有成词的西文。
        return not _CJK_RE.search(value) and has_latin_words(value) and len(_WORD_RE.findall(value)) >= 2
    if _CJK_RE.search(value):
        # 译成西文：译文里还有汉字，而且汉字比西文词还多（整句没翻）。
        return len(_CJK_RE.findall(value)) >= 2 * max(1, len(_WORD_RE.findall(value)))
    if classify_text_language(value, target_lang) != FOREIGN or not has_latin_words(value):
        return False
    scores = latin_language_scores(value)
    code = str(target_lang or "").lower().split("-")[0].split("_")[0]
    target_score = scores.get(code, 0)
    other_best = max((score for lang, score in scores.items() if lang != code), default=0)
    return other_best >= 2 and other_best > target_score


# 只向有判定依据的目标语发请求。未收录的拉丁语种无法核实第二版的语言。
_SCORED_LANGUAGES = frozenset(latin_language_scores(""))


def obvious_wrong_sentence(source: str, translation: str, target_lang: str) -> bool:
    """比图纸判定更保守。跳过短码、品牌、混语及缺乏语言证据的片段。"""
    code = base_lang(target_lang)
    script = target_script_pattern(code)
    if script and re.search(script, translation):
        return False
    if not script and code not in _SCORED_LANGUAGES:
        return False
    if not wrong_target_language(source, translation, target_lang):
        return False
    if _CJK_RE.search(translation):
        # 汉字也可能是机构名。只认带句末标点和常见谓语的完整句。
        return (
            len(_CJK_RE.findall(translation)) >= 8
            and not has_latin_words(translation)
            and bool(re.search(r"(?:需要|必须|应当|不得|禁止|可以|请|已经|正在|将会).+[。！？!?]$", translation.strip()))
        )
    # 不把网址、路径或标识符拆成单词。名称里的 of the 等连接词不算句子证据。
    if re.search(r"[_/@\\]|[^\W\d_]\.[^\W\d_]", translation):
        return False
    # 只按空白分词，避免把 water-supply-and-drainage 等型号当成四个词。
    words = [word.strip(".,!?;:()") for word in translation.split()]
    words = [word for word in words if word.isalpha()]
    scores = latin_language_scores(translation)
    return (
        len(words) >= 4
        and sum(word.islower() and len(word) >= 4 for word in words) >= 2
        and not scores.get(code)
        and max(scores.values(), default=0) >= 4
    )


def retry_target_language(
    source: str,
    target_lang: str,
    *,
    translate: Callable[[str, str], str | None],
    validate: Callable[[str], bool],
) -> str | None:
    """对已判错语的句子只问一次。translate(原文, 追加提示) 由各路负责请求与计数。

    只返回有目标语言证据且通过本路 validate 的新译文。返回 None 时调用方保留原译文、
    标复核并排除复用。停止、额度等异常由调用方按本路约定处理。
    """
    language = get_target_lang_display(target_lang)
    hint = f"The previous answer was in the wrong language. Translate only into {language} ({target_lang})."
    value = (translate(source, hint) or "").strip()
    if not value or value.casefold() == source.strip().casefold():
        return None
    if classify_text_language(value, target_lang) != TARGET or not _WORD_RE.search(value):
        return None
    code = base_lang(target_lang)
    if code in LATIN_TARGET_LANGS and not latin_language_scores(value).get(code):
        return None
    return value if validate(value) else None
