"""译文是不是目标语言（R6.10 用，各格式通用）：中译法却译成英文这类明显的错。"""
from __future__ import annotations

import re
from collections.abc import Callable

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


def obvious_wrong_sentence(source: str, translation: str, target_lang: str) -> bool:
    """比图纸判定更保守。跳过短码、品牌、混语及缺乏语言证据的片段。"""
    code = base_lang(target_lang)
    script = target_script_pattern(code)
    if script and re.search(script, translation):
        return False
    if not script and code not in LATIN_TARGET_LANGS:
        return False
    if not wrong_target_language(source, translation, target_lang):
        return False
    if _CJK_RE.search(translation):
        return len(_CJK_RE.findall(translation)) >= 8 and not has_latin_words(translation)
    words = _WORD_RE.findall(translation)
    scores = latin_language_scores(translation)
    return (
        len(words) >= 4
        and sum(word.islower() for word in words) >= 2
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
