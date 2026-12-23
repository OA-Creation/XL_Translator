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
from core.formats.cad.cad_single_line import without_mark

# 拼进去的一段字：（原文，应有的字）；不是译文的（双语里的原文）原文记 None。
Part = tuple[str | None, str]

# 多行文字里写完整的格式代码，不会吃掉字：换行、数字参数、段落、字体、堆叠。模型和用户加的照旧能用。
_ESCAPED_RE = re.compile(r"\\[\\{}~]|\\U\+[0-9A-Fa-f]{4}|\\M\+[1-5][0-9A-Fa-f]{4}")
_FINE_CODE_RE = re.compile(
    r"\\[PNX]|\\[HhWwTtQqCcAa][-+\d.,\s]*x?;|\\p(?=[^;]*\d|x?q[lrcjd];)[a-z\d.,*+-]*;"
    r"|\\[fF][^;\\]*(?:\|[^;\\]*|\.shx);|\\S[^;\\]*[\^/#][^;]*;",
)
# 下划线、上划线、删除线：到配对的小写代码或花括号为止。
_LINE_CODE_RES = [re.compile(rf"\\{c}([^}}]*?)(?:\\{c.lower()}|(?=\}}))") for c in "LOK"]
# 参数不对或没写完，一直吞到下一个分号；盘符后面的「\\Files;」是路径，不是字体。
_SWALLOWS_RE = re.compile(r"\\[HhWwTtQqCcAap]|\\[fF](?![^;]*;)|(?<![A-Za-z])[A-Za-z]:\\[fF]")
_PATH_RE = re.compile(r"(?:(?<![A-Za-z])[A-Za-z]:|\\\\\w+)\\[PNXLOKlok]")
_SHOWN_RE = re.compile(r"(\\\\)|\\[SP]")
_STACK_RE = re.compile(r"\\S([^;]*);")
_ANY_CODE_RE = re.compile(r"\\[A-Za-z]")


def _code_trouble(text: str, source: str) -> str:
    """译文写进多行文字时，反斜杠会不会被 CAD 当成格式代码：``lost`` 一定吞掉后面的字，``unsure`` 说不准，没事为空。

    「\\Hall」会一直吞到下一个分号；「D:\\Layout」的「\\L」可能是路径，也可能是有意加的下划线。
    「ROOM\\PEND」这种单独的换行不算。字段、原文自带的堆叠不算。
    """
    if "\\" not in text:
        return ""
    start = text.find("%<\\")
    while start >= 0 and (end := scan_field_end(text, start)) is not None:
        text = f"{text[:start]} {text[end:]}"
        start = text.find("%<\\", start)
    for stack in _STACK_RE.finditer(source):
        text = text.replace(stack.group(0), " ")
    rest = _FINE_CODE_RE.sub(" ", _ESCAPED_RE.sub(" ", text))
    for pattern in _LINE_CODE_RES:
        rest = pattern.sub(r" \1 ", rest)
    if _SWALLOWS_RE.search(rest):
        return "lost"
    return "unsure" if _PATH_RE.search(text) or _ANY_CODE_RE.search(rest) else ""


class SentencesLost(Exception):
    """``texts``：写进图里会丢字的那几句的原文。"""

    def __init__(self, texts: Iterable[str]) -> None:
        super().__init__("译文写进图里会丢字")
        self.texts = list(texts)


class WriteCheck:
    """``plain_text``：和读图时同一个取纯文字的办法；``content_key``：去掉空白、解开转义，只比字。

    译文自己的格式代码就会吞字的，一次全退回；认不出是谁吞的，只怪最前面丢字的那句（它后面的多半是被它吞掉的），
    去掉它重写再查；``blame_all`` 时一次全去掉。说不准的照写，原文记在 ``unsure`` 里，列需复核。
    """

    def __init__(
        self, plain_text: Callable[[str], str], content_key: Callable[[str], str], *, blame_all: bool = False,
    ) -> None:
        # 同一句会查几遍（排版前后、同样的字出现多次），算过的记着。
        # 先去掉「\\S」「\\P」：堆叠里的字照样显示，排版折行可能把换行插在字段中间，都不算少字。
        self._shown = functools.cache(lambda text: content_key(plain_text(_SHOWN_RE.sub(r"\1 ", without_mark(text)))))
        self._blame_all = blame_all
        self._lost: dict[str, None] = {}
        self.unsure: dict[str, None] = {}

    def intact(self, values: Sequence[str], parts: Sequence[Part], *, multiline: bool = False) -> bool:
        """``values``（依次写进各个实体的最终值）里按顺序找得到每一段字；找不到的记下是哪句的错。

        ``multiline``：写进的是多行文字，译文里会吞字的格式代码也算丢（见 :func:`_code_trouble`）。
        单行文字照字面显示，不会少字；只有读回来整个变空、文字条数会对不上的才退回。
        """
        if not multiline and all(self._shown(value) for value in values if value.strip()):
            return True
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
        swallowing: list[str] = []
        for source, text in parts:
            if source is None or not (trouble := _code_trouble(text, source)):
                continue
            if trouble == "lost":
                swallowing.append(source)
            elif multiline:
                self.unsure[source] = None
        if swallowing:
            self._lost.update(dict.fromkeys(swallowing))
            return False
        if multiline and not missing:
            return True
        # 译文都在、丢的是原文：怪它前面最近的那句译文，前面没有就怪后面的。
        first = missing[0] if missing else 0
        guilty = (
            [source for number in missing if (source := parts[number][0]) is not None]
            or [source for source, _text in parts[:first] if source is not None][-1:]
            or [source for source, _text in parts if source is not None][:1]
        )
        self._lost.update(dict.fromkeys(guilty if self._blame_all else guilty[:1]))
        return False

    def settle(self) -> None:
        """到这里为止查出过丢字就停下，不接着排版。"""
        if self._lost:
            raise SentencesLost(self._lost)
