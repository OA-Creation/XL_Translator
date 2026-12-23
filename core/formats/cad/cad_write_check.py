"""写回时逐句核对：拼好的最终值里，每一句该有的字都还在不在。

译文单看没问题，和前后的格式代码拼到一起却可能丢字：没写完的 ``\\Hall`` 后面跟着原文的
``\\H0.7x;``，会一直吞到分号。逐条写回、V3 双语排版、合并后拆行都用这里的 :class:`WriteCheck` 核对；
查出丢字就抛 :class:`SentencesLost`，调用方去掉那几句（保留原文、列需复核），从原图重写一遍。
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Sequence

from core.formats.cad.cad_control_codes import scan_field_end

# 拼进去的一段字：（原文，应有的字）；不是译文的（双语里的原文）原文记 None。
Part = tuple[str | None, str]

_OPEN_CODE_RE = re.compile(r"(?<!\\)(?:\\\\)*\\[fFhHwWcCaAtTqQpSs][^;]*$")


def _open_ended(value: str) -> bool:
    """多行文字没写完就到头：格式代码少分号、字段少 ``>%``。CAD 把后面的字都当成参数，不显示。"""
    start = value.find("%<\\")
    while start >= 0:
        end = scan_field_end(value, start)
        if end is None:
            return True
        value = value[:start] + value[end:]
        start = value.find("%<\\", start)
    return bool(_OPEN_CODE_RE.search(value))


class SentencesLost(Exception):
    """``texts``：写进图里会丢字的那几句的原文。"""

    def __init__(self, texts: Iterable[str]) -> None:
        super().__init__("译文写进图里会丢字")
        self.texts = list(texts)


class WriteCheck:
    """``plain_text``：和读图时同一个取纯文字的办法；``content_key``：去掉空白、解开转义，只比字。

    一次只怪最前面丢字的那句（它后面的多半是被它吞掉的），去掉它重写再查；``blame_all`` 时一次全去掉。
    """

    def __init__(
        self, plain_text: Callable[[str], str], content_key: Callable[[str], str], *, blame_all: bool = False,
    ) -> None:
        # 同一句会查几遍（排版前后、同样的字出现多次），算过的记着。
        self._shown = functools.cache(lambda text: content_key(plain_text(text)))
        self._blame_all = blame_all
        self._lost: dict[str, None] = {}

    def intact(self, values: Sequence[str], parts: Sequence[Part], *, multiline: bool = False) -> bool:
        """``values``（依次写进各个实体的最终值）里按顺序找得到每一段字；找不到的记下是哪句的错。

        ``multiline``：写进的是多行文字，译文收尾没写完的格式代码后面没有字也不行。单行文字照字面显示，不管。
        """
        shown = "".join(self._shown(value) for value in values)
        position = 0
        missing: list[int] = []
        for number, (_source, text) in enumerate(parts):
            wanted = self._shown(text)
            found = shown.find(wanted, position)
            if found < 0:
                missing.append(number)
            else:
                position = found + len(wanted)
        if multiline and not missing and any(map(_open_ended, values)):
            missing = [n for n, (source, text) in enumerate(parts) if source is not None and _open_ended(text)]
        if not missing:
            return True
        guilty = [source for number in missing if (source := parts[number][0]) is not None]
        if not guilty:
            # 译文都在、丢的是原文：怪它前面最近的那句译文，前面没有就怪后面的。
            before = [source for source, _text in parts[:missing[0]] if source is not None]
            guilty = before[-1:] or [source for source, _text in parts if source is not None][:1]
        self._lost.update(dict.fromkeys(guilty if self._blame_all else guilty[:1]))
        return False

    def settle(self) -> None:
        """到这里为止查出过丢字就停下，不接着排版。"""
        if self._lost:
            raise SentencesLost(self._lost)
