"""在一段文字里认出受保护的名称：换了写法的、只写了一部分的都算。只找位置，不改文字。

规则（遮上一稿、意见、前后文等都用这一条，不再逐种补写法）：

- 先统一全角半角、大小写和重音（ø、ł、æ、ß 也算重音），去掉空格和标点，再找和名称相同的一段，映射回原文位置。
- 整个名称一律算，不看单词边界和大小写。
- 只写了一部分的：汉字（含假名）2 个起，字母 4 个起，数字 4 位起。字母数字混写的合起来满 4 个就算；
  和汉字混写时，一个汉字抵两个字母。
- 不超过两个字母的整名（GE、IT）：连着写的，全小写不算；中间隔着空格或标点的，全大写才算
  （「coolin-g E-quipment」是碰巧）。名称本身就写成那样的（ab、a.s.）照算。
- 去掉标点后最多剩一个字的名称（C++、5%、→）：保留标点再比，否则每个 c、每个 5 都会算。
- 文字里的 ⟦Rn⟧ 不参与，也不跨过它拼名称；格式自己的标记（⟦1⟧、⟦Q1⟧、<g1>、<x1/>）当作不存在，
  所以找到的一段里可能夹着它们，但不会从标记中间开始或结束。

大小写、是否隔开、标记和重音都在统一写法那一步（``_Folded``）记好，后面只看这份记录，不再回头看原文。
宁可多认，不漏认：Pump 是名称的一部分时，普通的 pump 也算。简体和繁体不互认。
"""

from __future__ import annotations

import heapq
import re
import unicodedata
from bisect import bisect_left
from collections.abc import Iterable, Sequence
from functools import lru_cache
from typing import NamedTuple

#: 只写了一部分时要满这么多：汉字算 2，其余字母、数字算 1。
MIN_WEIGHT = 4

_BARRIER = "\0"
# 编号最多认三位：一段里的标记远不到一千个，四位以上的当正文，免得漏掉写成 ⟦2041⟧ 的名称。
_MARK_RE = re.compile(r"(⟦R\d+⟧)|⟦Q?\d{1,3}⟧|</?g\d{1,3}>|<x\d{1,3}\s*/>")
_HAN_RE = re.compile(r"[\u3005\u3007\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]")
_UNACCENT = str.maketrans({
    "ø": "o", "ł": "l", "đ": "d", "ð": "d", "ħ": "h", "ŧ": "t", "ı": "i", "æ": "ae", "œ": "oe", "þ": "th",
    # 商标符号会展开成字母；延长线和空白填充符算作字母，但没有内容；单独的浊点当重音。
    "™": "", "℠": "", "\u0640": "", "\u115f": "", "\u1160": "", "゛": "", "゜": "",
})


class Found(NamedTuple):
    start: int
    end: int
    #: 整个名称：在传入的名称里排第几（从 0 起）；只写了一部分的为 None。
    name: int | None


@lru_cache(maxsize=65536)
def _fold_char(char: str) -> tuple[tuple[str, str], ...]:
    """一个字统一后的样子：每项是（小写, 保留大小写）。空格是一项 " "；重音、看不见的字符没有内容。"""
    out: list[tuple[str, str]] = []
    for part in unicodedata.normalize("NFKD", char.translate(_UNACCENT)):
        if part.isspace():
            out.append((" ", " "))
            continue
        upper = part != part.lower()
        for c in unicodedata.normalize("NFKD", part.casefold().translate(_UNACCENT)):
            if unicodedata.category(c)[0] == "M" or unicodedata.category(c) in ("Cf", "Cc"):
                continue
            c = str(unicodedata.decimal(c)) if c.isdecimal() else c
            out.append((c, c.upper() if upper else c))
    return tuple(out)


class _Folded:
    """统一写法后的文字。每个字记着：保留大小写的写法、前面有没有隔着空格、来自原文哪一段。"""

    def __init__(self, text: str) -> None:
        chars: list[str] = []
        self.cased: list[str] = []
        self.spaced: list[bool] = []
        self.starts: list[int] = []
        self.ends: list[int] = []
        #: 字母、数字、汉字（和 ⟦Rn⟧ 的占位）在 ``text`` 里的位置；其余是标点。
        self.words: list[int] = []

        def add(char: str, cased: str, spaced: bool, start: int) -> None:
            word = char.isalnum() or char == _BARRIER
            # 只有空格隔着才记；隔着标点的，标点自己就在里面。
            self.spaced.append(spaced and word and bool(self.words) and self.words[-1] == len(chars) - 1)
            if word:
                self.words.append(len(chars))
            chars.append(char)
            self.cased.append(cased)
            self.starts.append(start)
            self.ends.append(start + 1)

        space, cursor = False, 0
        for mark in [*_MARK_RE.finditer(text), None]:
            for index in range(cursor, mark.start() if mark else len(text)):
                pieces = _fold_char(text[index])
                if not pieces and (unicodedata.category(text[index])[0] == "M" or text[index] in "ﾞﾟ゛゜"):
                    # 分开写的重音跟着前面的字；前面的字可能展开成了几个（æ → ae）。
                    last = len(chars) - 1
                    while last >= 0 and self.ends[last] == index:
                        self.ends[last] = index + 1
                        last -= 1
                for char, cased in pieces:
                    if char != " ":
                        add(char, cased, space, index)
                    space = char == " "
            if mark and mark.group(1):
                add(_BARRIER, _BARRIER, False, mark.start())
            cursor = mark.end() if mark else 0
        self.text = "".join(chars)
        self.word_text = "".join([chars[index] for index in self.words])

    def written(self, start: int, end: int) -> str:
        """这一段统一了全角和重音、保留大小写和间隔的写法。"""
        return "".join((" " if self.spaced[i] and i > start else "") + self.cased[i] for i in range(start, end))


def _pieces(folded: str) -> Iterable[str]:
    """名称里满 ``MIN_WEIGHT`` 的每一小段。最长取到 ``MIN_WEIGHT`` 个字就够：更长的都能由这些拼满。"""
    for size in range(1, MIN_WEIGHT + 1):
        for index in range(len(folded) - size + 1):
            piece = folded[index:index + size]
            if size + len(_HAN_RE.findall(piece)) >= MIN_WEIGHT:
                yield piece


class _Names:
    """按统一后的写法查整个名称。名称再多，每个位置也只查几次字典。"""

    def __init__(self, names: Iterable[tuple[int, str, str]]) -> None:
        #: 统一后的写法 → (第几个, 保留大小写和间隔的写法)。
        self.numbers: dict[str, list[tuple[int, str]]] = {}
        for number, folded, written in names:
            self.numbers.setdefault(folded, []).append((number, written))
        #: 前几个字 → 以它开头的名称有哪几种长度，长的在前。
        self.sizes: dict[str, list[int]] = {}
        for head, size in sorted({(name[:MIN_WEIGHT], len(name)) for name in self.numbers}, key=lambda item: -item[1]):
            self.sizes.setdefault(head, []).append(size)
        self.heads = sorted({len(head) for head in self.sizes}, reverse=True)


class _View(NamedTuple):
    """拿哪些字去比：只看字母数字的，或者连标点一起的。``at`` 是每个字在 ``_Folded`` 里的位置。"""

    names: _Names
    text: str
    at: Sequence[int]

    def longest(self, folded: _Folded, index: int, limit: int) -> tuple[int, int] | None:
        """从这里开始、不超过 ``limit`` 个字的最长名称：(几个字, 第几个)。"""
        limit = min(limit, len(self.text) - index)
        for head in self.names.heads:
            for size in self.names.sizes.get(self.text[index:index + head], ()):
                if size <= limit and (numbers := self.names.numbers.get(self.text[index:index + size])):
                    written = folded.written(self.at[index], self.at[index + size - 1] + 1)
                    same = next((number for number, name in numbers if name == written), None)
                    if same is not None:
                        return size, same
                    if not _is_common_word(self.text[index:index + size], written):
                        return size, numbers[0][0]
        return None


def _is_common_word(folded: str, written: str) -> bool:
    """不超过两个字母、写法又和名称不同的，分不分得清是不是普通词。"""
    if len(folded) > 2 or not folded.isalpha() or _HAN_RE.search(folded):
        return False
    has_lower = written != written.upper()
    return has_lower and (len(written) > len(folded) or written == written.lower())


class NameFinder:
    """一组名称编好一次，可以在很多段文字里找。不改自身，可以几个线程一起用。"""

    def __init__(self, names: Sequence[str]) -> None:
        whole, marked = [], []  # marked：要连标点一起比的
        for number, name in enumerate(names):
            folded = _Folded(re.sub(r"⟦R\d+⟧", "", name))
            if len(folded.words) > 1:
                whole.append((number, folded.word_text, folded.written(folded.words[0], folded.words[-1] + 1)))
            elif folded.text:
                marked.append((number, folded.text, folded.written(0, len(folded.text))))
        self._whole, self._marked = _Names(whole), _Names(marked)
        self._pieces = {piece for _number, name, _written in whole for piece in _pieces(name)}
        self._piece_sizes = {len(piece) for piece in self._pieces}

    def find(self, text: str) -> list[Found]:
        """名称出现的地方，按先后排、互不重叠；重叠时整个名称优先，长的优先。"""
        folded = _Folded(text)
        views = [_View(self._whole, folded.word_text, folded.words)]
        if self._marked.heads:
            views.append(_View(self._marked, folded.text, range(len(folded.text))))
        covered = bytearray(len(folded.text))
        for size in self._piece_sizes:
            for index in range(len(folded.word_text) - size + 1):
                if folded.word_text[index:index + size] in self._pieces:
                    self._cover(covered, folded.words[index], folded.words[index + size - 1] + 1)
        #: (字数的相反数, 位置, 哪一种比法, 比法里的位置, 第几个名称)
        queue: list[tuple[int, int, int, int, int]] = []
        for kind, view in enumerate(views):
            reach = 0
            for index in range(len(view.text)):
                if best := view.longest(folded, index, len(view.text)):
                    queue.append((-best[0], view.at[index], kind, index, best[1]))
                    end = view.at[index + best[0] - 1] + 1
                    self._cover(covered, max(view.at[index], reach - 1), end)
                    reach = max(reach, end)
        taken = bytearray(len(folded.text))
        found: list[Found] = []
        heapq.heapify(queue)
        while queue:
            size, first, kind, index, number = heapq.heappop(queue)
            view, last = views[kind], views[kind].at[index - size - 1]
            start, end = self._whole_chars(folded, first, last + 1)
            clash = taken.find(1, start, end)
            if clash < 0:
                taken[start:end] = b"\x01" * (end - start)
                found.append(Found(folded.starts[first], folded.ends[last], number))
            elif clash > first:
                # 长的放不下，同一位置较短的整名还可能放得下。
                room = min(bisect_left(view.at, clash) - index, -size - 1)
                if best := view.longest(folded, index, room):
                    heapq.heappush(queue, (-best[0], first, kind, index, best[1]))
        return sorted(found + self._leftovers(folded, covered, taken))

    @staticmethod
    def _cover(covered: bytearray, start: int, end: int) -> None:
        """1 是一段的开头，2 是和前一个字同在一段里。"""
        if start < end:
            covered[start] = covered[start] or 1
            covered[start + 1:end] = b"\x02" * (end - start - 1)

    @staticmethod
    def _whole_chars(folded: _Folded, start: int, end: int) -> tuple[int, int]:
        """原文一个字展开成几个的（æ → ae），不能一半归这个名称、一半归那个。"""
        while start and folded.starts[start - 1] == folded.starts[start]:
            start -= 1
        while end < len(folded.starts) and folded.starts[end] == folded.starts[end - 1]:
            end += 1
        return start, end

    @staticmethod
    def _leftovers(folded: _Folded, covered: bytearray, taken: bytearray) -> list[Found]:
        """盖住了、又不属于选中的整个名称的，就是只写了一部分的。两头的标点不算在内。"""
        found, previous = [], 0
        for index in folded.words:
            if not covered[index] or taken[index]:
                continue
            joined = covered.count(2, previous + 1, index + 1) == index - previous and taken.find(1, previous, index) < 0
            if found and (joined or found[-1].end > folded.starts[index]):
                found[-1] = found[-1]._replace(end=folded.ends[index])
            else:
                found.append(Found(folded.starts[index], folded.ends[index], None))
            previous = index
        return found
