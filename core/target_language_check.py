"""译文是不是目标语言（R6.10 用，各格式通用）：中译法却译成英文这类明显的错。"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from itertools import takewhile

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
# 格式标记的编号不是数量，判断前先去掉。
_MARK_NUMBER = re.compile(r"⟦R?\d+⟧|</?g\d+>|<x\d+\s*/>")


def has_quantity(*texts: str) -> bool:
    """任何一段文字里有数字就算（各种数字写法、分数、上标、汉字数字），格式标记的编号不算。

    程序核对不了数字旁边的上下限、单位和数量级，所以带数字的错语句不自动重译（maple 2026-12-22）。
    「一般」「零件」这类词也算：按词放行会漏掉「由一律师」里的数量，多标一条复核更稳妥。
    """
    return any(
        char.isnumeric() or char in "两半俩倆両"
        for text in texts for char in _MARK_NUMBER.sub(" ", str(text or ""))
    )


# 不靠空格分词的文字（泰、老、藏、缅、高棉、中日韩）本来就和名称连写，不算粘连。
_NO_SPACE_SCRIPT = re.compile(
    "[\u0e00-\u0fff\u1000-\u11ff\u1780-\u17ff\u3005-\u3007\u3040-\u30ff\u3130-\u318f"
    "\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003ffff]"
)


def _joins(char: str) -> bool:
    return char == "_" or unicodedata.category(char)[0] in "LMN" and not _NO_SPACE_SCRIPT.match(char)


def _attached(text: str, fragment: str) -> Counter[tuple[str, str]]:
    """片段每一处左右两侧直接连着的字母、数字。阿拉伯文的单字母前缀也算，留给人工复核。"""
    found: Counter[tuple[str, str]] = Counter()
    for match in re.finditer(re.escape(fragment), text):
        for side, edge, rest in (
            ("left", fragment[0], reversed(text[:match.start()])), ("right", fragment[-1], text[match.end():]),
        ):
            run = "".join(takewhile(_joins, rest)) if edge in "⟦⟧" or _joins(edge) else ""
            if run:
                found[side, run] += 1
    return found


_MARK = re.compile(r"⟦[^⟧]*⟧|</?g\d+>|<x\d+\s*/>")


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
    protected: Iterable[str] = (),
) -> str | None:
    """对已判错语的句子只问一次。translate(原文, 追加提示) 由各路负责请求与计数。

    protected 是送出前遮住的片段。带数字的句子、整句都被遮住的句子不发请求。
    只返回有目标语言证据且通过本路 validate 的新译文。返回 None 时调用方保留原译文、
    标复核并排除复用。停止、额度等异常由调用方按本路约定处理。
    """
    if has_quantity(source):
        return None
    fragments = {*protected, *re.findall(r"⟦[^⟧]*⟧", source)}
    prose = source
    for fragment in sorted(fragments, key=len, reverse=True):
        prose = prose.replace(fragment, " ")
    if not any(char.isalpha() for char in _MARK.sub(" ", prose)):
        return None
    language = get_target_lang_display(target_lang)
    hint = f"The previous answer was in the wrong language. Translate only into {language} ({target_lang})."
    value = (translate(source, hint) or "").strip()
    if not value or value.casefold() == source.strip().casefold():
        return None
    # 只放过原文里同一侧原有的连写（ACMEnet）。
    if has_quantity(value) or any(_attached(value, part) - _attached(source, part) for part in fragments if part):
        return None
    if classify_text_language(value, target_lang) != TARGET or not _WORD_RE.search(value):
        return None
    code = base_lang(target_lang)
    if code in LATIN_TARGET_LANGS and not latin_language_scores(value).get(code):
        return None
    return value if validate(value) else None
