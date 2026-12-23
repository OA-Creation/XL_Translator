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

# 多行文字里认得出是格式代码、不会吃掉字的写法。模型和用户加的「\\H1x;」「\\P」照旧能用。
_REAL_CODE_RE = re.compile(
    r"\\[\\{}~]|\\U\+[0-9A-Fa-f]{4}|\\M\+[1-5][0-9A-Fa-f]{4}"
    r"|\\[HhWwTtQq][-+]?[\d.]+x?;|\\[CcAa]\d+;|\\p(?=[^;]*\d|x?q[lrcjd];)[a-z\d.,*+-]*;"
    r"|\\[fF][^;\\]*(?:\|[^;\\]*|\.shx);|\\S[^;\\]*[\^/#][^;]*;"
    # 后面紧跟小写字母或一串大写的更像单词（\\Layout、\\PUMP），不当成下划线、换行。
    r"|\\[LlOoKkPNX](?![a-z]|[A-Z]{2})",
)
_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]:\\[A-Za-z]")
_ANY_CODE_RE = re.compile(r"\\[A-Za-z]")


def _eats_letters(text: str, source: str) -> bool:
    """译文写进多行文字时，有没有字会被 CAD 当成格式代码、不显示。

    「D:\\Files; ok」的 ``\\Files;`` 会当成字体，「\\Layout」的 ``\\L`` 会当成下划线，「\\Hall」没有分号，后面全吞掉。
    字段、原文自带的堆叠不算。
    """
    start = text.find("%<\\")
    while start >= 0:
        end = scan_field_end(text, start)
        if end is None:
            return True
        text = f"{text[:start]} {text[end:]}"
        start = text.find("%<\\", start)
    if _DRIVE_PATH_RE.search(text):
        return True
    for stack in re.findall(r"\\S[^;]*;", source):
        text = text.replace(stack, " ")
    return bool(_ANY_CODE_RE.search(_REAL_CODE_RE.sub(" ", text)))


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

        ``multiline``：写进的是多行文字，译文里会被当成格式代码的字也算丢（见 :func:`_eats_letters`）。
        单行文字照字面显示，不管。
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
        if multiline and not missing:
            missing = [n for n, (source, text) in enumerate(parts) if source is not None and _eats_letters(text, source)]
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
