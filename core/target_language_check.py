"""译文是不是目标语言（R6.10 用，各格式通用）：中译法却译成英文这类明显的错。"""
from __future__ import annotations

import re

from core.text_language import FOREIGN, classify_text_language, has_latin_words, latin_language_scores

_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_WORD_RE = re.compile(r"[^\W\d_]{2,}")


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
