"""自动改数字时，从原文页裁过来的那一块能不能贴：带着整句原文的不能贴。

识别常把一整句读成一框，照框裁就会把原文盖到译好的译文上。这样的不贴，译文留着，数字标待复核。
不列单位和词，也不看是哪种语言，只数原文有、译图那里没有的词：数字旁边只有一个这样的词，多半是单位、
货币或短标签，照旧贴；再多就是一句话了。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import Any

from core.formats.pdf.pdf_image_number_guard import KG_RE, TON_RE

_HAN = r"\u3400-\u9fff\uf900-\ufaff"
_KANA = r"\u3040-\u30ff"
# 不分词的文字、认丢了空格的句子：这么长的一串不止一个词。比这短的几个词连着写，看不出来，照旧会贴；
# 比这长的单位（「平方キロメートル」）不贴，标待复核
_RUN_ON_RE = re.compile(rf"[{_HAN}\u3040-\u309f]{{5}}|[{_HAN}{_KANA}ー]{{8}}|^.{{13}}")
_GLUED_RE = re.compile(r"(?<=[^\W\d_])[-./]?(?=\d)|(?<=\d)[-./]?(?=[^\W\d_])")
_POWER_RE = re.compile(r"(?<=[^\W\d_])[23²³](?!\w)")
_RTL_RE = re.compile(r"[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufeff]")


def _bare(word: str) -> str:
    letters = "".join(ch for ch in unicodedata.normalize("NFKC", word).casefold() if ch.isalpha() or unicodedata.combining(ch))
    return letters if any(ch.isalpha() for ch in letters) else ""


def _words(text: str) -> list[tuple[str, bool, bool]]:
    """每个词，和它前面、后面是不是紧挨着数字。「m³/j」「N·m」「د.إ」中间没有空格，算一个词。"""
    plain = _POWER_RE.sub("", TON_RE.sub("t", KG_RE.sub("kg", text)))
    pieces = [(_bare(chunk), any(ch.isdecimal() for ch in chunk)) for chunk in _GLUED_RE.sub(" ", plain).split()]
    pieces = [("", False), *(piece for piece in pieces if any(piece)), ("", False)]
    return [(word, pieces[at][1], pieces[at + 2][1]) for at, (word, _digits) in enumerate(pieces[1:-1]) if word]


def _part(text: str, start: float, end: float) -> str:
    first, last = round(start * len(text)), round(end * len(text))
    # 按宽度估的，不准：两头各让出两个字
    return text[first + 2 if first > 1 else 0:last - 2 if last < len(text) - 1 else len(text)]


def _texts_in(items: Sequence[Any], box: Sequence[float]) -> list[str]:
    """框住的那一块里各行的字。只框住一行的一段时，按宽度估出是哪几个字。"""
    texts = []
    for item in items:
        width, height = item.box[2] - item.box[0], item.box[3] - item.box[1]
        left, right = max(box[0], item.box[0]), min(box[2], item.box[2])
        down = min(item.box[3], box[3]) - max(item.box[1], box[1])
        if item.is_watermark or min(width, height) <= 0 or right <= left or down < 0.5 * height:
            continue
        text = item.text
        if right - left < 0.95 * width:
            if item.rotation or width <= height:
                continue
            start, end = (left - item.box[0]) / width, (right - item.box[0]) / width
            text = _part(text, start, end)
            if _RTL_RE.search(item.text):
                # 从右往左写的行，字的先后和左右可能相反。裁的是数字，所以取数字多的那一种
                other = _part(item.text, 1 - end, 1 - start)
                text = max(text, other, key=lambda part: sum(ch.isdecimal() for ch in part))
        texts.append(text)
    return texts


def _same_word(word: str, other: str) -> bool:
    """同一个代号或名称，容许认错个别字母。「totale」和「total」是两种语言的词，不算。"""
    return len(word) == len(other) and sum(a != b for a, b in zip(word, other, strict=True)) <= len(word) // 6


def carries_wording(source_items: Sequence[Any], source_box: Sequence[float],
                    drawn_items: Sequence[Any], drawn_box: Sequence[float]) -> bool:
    drawn = [word for text in _texts_in(drawn_items, drawn_box) for word, _before, _behind in _words(text)]
    words = [word for text in _texts_in(source_items, source_box) for word in _words(text)]
    foreign = [word for word in words if not any(_same_word(word[0], other) for other in drawn)]
    if not foreign:
        return False
    word, after_number, before_number = foreign[0]
    if len(foreign) > 1 or _RUN_ON_RE.search(word) or (after_number and before_number):
        return True   # 夹在两个数中间的是「到」「和」、月份，不是单位
    return len(words) > 1 and not after_number
