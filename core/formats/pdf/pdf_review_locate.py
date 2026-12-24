"""审核模型说出有问题的文字，这里用本地认出的字找到它在页面上的位置，好画复核框。

本地识字只管找位置，不判断对错（maple 2026-12-24）。找不到，或同样的字有好几处又分不清是哪一处，
就返回 None：标记照样显示，只是不画框，不猜一个位置。
"""

from __future__ import annotations

import re
import statistics
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

Box = tuple[float, float, float, float]
Span = tuple[int, int]

_LONG_ENOUGH = 8                # 至少这么多字，才不怕碰巧一样
_A_SENTENCE = 16                # 至少这么多字，才可能从一行接到下一行
# 本地识字常认混的几个：找的时候算同一个字，所以认混了的另一处也算一处，不会漏看。
_ALIKE = str.maketrans("oil", "011")
_CUT_SHORT_RE = re.compile(r"…|(?<!\.)\.{3}(?!\.)")
_MARKS = ".,"


@dataclass(frozen=True)
class _Text:
    """只留字母和数字（去掉重音和大小写）；``gaps[i]`` 是第 i 个字前面去掉的东西：没有、空格、数字里的点、别的。"""

    chars: str
    gaps: tuple[str, ...]

    @classmethod
    def of(cls, text: str) -> _Text:
        chars, gaps, between = "", [], ""
        for ch in unicodedata.normalize("NFKD", text).casefold():
            if ch.isalnum():
                gaps.append("" if not between else " " if between.isspace() else "." if between in _MARKS else "|")
                chars += ch
                between = ""
            elif not unicodedata.combining(ch):
                between += ch
        return cls(chars, tuple(gaps))

    def thousands(self, index: int) -> bool:
        """第 index 个字起，是不是 47 000 里空格后面的那三位。"""
        after = self.chars[index:index + 3]
        if self.gaps[index] != " " or len(after) < 3 or not after.isdigit() or any(self.gaps[index + 1:index + 3]):
            return False
        if self.chars[index + 3:index + 4].isdigit() and self.gaps[index + 3] == "":
            return False
        start = index - 1
        while start > 0 and self.chars[start - 1].isdigit() and self.gaps[start] == "":
            start -= 1
        return self.chars[start:index].isdigit() and index - start <= 3 and not (start and self.gaps[start] == "." and self.chars[start - 1].isdigit())

    def between_digits(self, index: int) -> str:
        """第 index 个字和前一个都是数字时，中间是：同一个数、小数点、还是两个数。"""
        gap = self.gaps[index]
        return "number" if gap == "" or self.thousands(index) else "mark" if gap == "." else "apart"

    def is_one_number(self) -> bool:
        return self.chars.isdigit() and len(self.numbers()) == 1

    def starts_with(self, label: _Text) -> bool:
        """这段文字自己就从 ``label`` 那一格抄起。"""
        size = len(label.chars)
        return self.chars.startswith(label.chars) and (
            size == len(self.chars) or not (self.gaps[size] in ("", ".") or (self.chars[size - 1].isdigit() and self.thousands(size))))

    def numbers(self) -> list[str]:
        """里面的数，千位的空格去掉，小数点留着。"""
        out, number = [], ""
        for index, (ch, gap) in enumerate(zip(self.chars, self.gaps, strict=True)):
            joined = bool(number) and self.chars[index - 1].isdigit() and (gap in ("", ".") or self.thousands(index))
            if number and not (ch.isdigit() and joined):
                out.append(number)
                number = ""
            if ch.isdigit():
                number += ("." if number and gap == "." else "") + ch
        return [*out, number] if number else out


@dataclass(frozen=True)
class _Row:
    """本地认出的一块字；``boxes`` 每个字一个框（同一个词的字共用一个）。"""

    text: _Text
    boxes: tuple[Box, ...]
    box: Box


class PageText:
    """一页上本地认出的字，认一次、找多次。"""

    def __init__(self, rows: Sequence[dict[str, Any]]) -> None:
        lines = _lines([row for row in map(_row, rows) if row is not None])
        ordered = [(row, number) for number, line in enumerate(lines) for row in line]
        self._boxes = [box for row, _number in ordered for box in row.boxes]
        self._line_of = [number for row, number in ordered for _box in row.boxes]
        self._new_row = [index == 0 for row, _number in ordered for index in range(len(row.boxes))]
        self._chars = "".join(row.text.chars for row, _number in ordered)
        self._folded = self._chars.translate(_ALIKE)
        self._text = _Text(self._chars, tuple(gap for row, _number in ordered for gap in ("|", *row.text.gaps[1:])))
        starts = [index for index, line in enumerate(self._line_of) if index == 0 or line != self._line_of[index - 1]]
        self._line_starts = [*starts, len(self._chars)]
        firsts = [index for index, new in enumerate(self._new_row) if new]
        self._blocks = [(first, len(row.boxes)) for first, (row, _number) in zip(firsts, ordered, strict=True)]
        self._below = [_next_below(row.box, [other.box for other, _line in ordered]) for row, _number in ordered]

    def find_box(self, text: str, *, row_label: str = "") -> Box | None:
        """``text`` 在页面上的框；``row_label`` 是表格里这一行第一格的字，同样的数出现多次时靠它分清。

        模型用省略号略掉中间时，前后几段都要找到，而且挨得近、次序对。"""
        parts = [part for part in map(_Text.of, _CUT_SHORT_RE.split(text)) if part.chars]
        spans = [span for part in parts if (span := self._find(part, _Text.of(row_label))) is not None]
        if not spans or len(spans) != len(parts):
            return None
        next_line = int(all(len(part.chars) >= _LONG_ENOUGH for part in parts))
        if any(later[0] < sooner[1] or self._line_of[later[0]] - self._line_of[sooner[1] - 1] > next_line for sooner, later in pairwise(spans)):
            return None
        boxes = [box for start, end in spans for box in self._boxes[start:end]]
        return min(box[0] for box in boxes), min(box[1] for box in boxes), max(box[2] for box in boxes), max(box[3] for box in boxes)

    def _find(self, wanted: _Text, label: _Text) -> Span | None:
        places = self._places(wanted)
        places += [span for span in self._wrapped(wanted) if span[0] not in {start for start, _end in places}]
        own = wanted.starts_with(label) if label.chars else False
        if label.chars:
            lines = self._label_lines(label)
            if lines and any(self._line_of[span[0]] not in lines and self._after_label(label, span[0]) for span in places):
                return None     # 合并的大格挡在行首时，那一行的行号不在行首
            if lines:
                places = [span for span in places if self._line_of[span[0]] in lines]
            elif len(wanted.chars) < _LONG_ENOUGH and (not own or len(wanted.chars) == len(label.chars)):
                return None     # 短的数没有那一行作证，只剩一处也可能是别的行
            elif own and any(start not in self._line_starts for start, _end in places):
                return None     # 从第一格抄起的应该在行首
        if len(places) != 1:
            return None
        start, end = places[0]
        if start == end or (self._line_of[start] != self._line_of[end - 1] and end - start < _A_SENTENCE):
            return None         # 可能是一格里折了行，也可能是上一行末和下一行头碰巧连成的
        return places[0] if end - start >= _LONG_ENOUGH or self._chars[start:end] == wanted.chars else None

    def _label_lines(self, label: _Text) -> set[int]:
        """第一格是 ``label`` 的那一行（折了行的一格占好几行）。

        页面上只有一行这样开头，而且单独一格，才算数。「1」和「1 Pompe」、「L'offre」（l 当 1）并存时分不清，不拿它作证。"""
        starts = {start for start, _end in [*self._places(label), *self._wrapped(label)] if start in self._line_starts}
        whole = [(start, end) for start, end in self._places(label) if start in starts and self._ends_cell(end)
                 and self._chars[start:end] == label.chars]      # 罗马数字 I 不是 1
        if len(starts) != 1 or not whole:
            return set()
        start, end = whole[0]
        return set(range(self._line_of[start], self._line_of[end - 1] + 1))

    def _after_label(self, label: _Text, at: int) -> bool:
        """同一行里，从 ``at`` 往左有没有出现 ``label``（单独一格，或和别的字连着）。"""
        return any(start <= at and self._line_of[start] == self._line_of[at] for start, _end in self._places(label))

    def _wrapped(self, wanted: _Text) -> list[Span]:
        """在一格里折了行的：右边还有别的格时，前后两截在整页的字里不相连。只用来数有几处，所以返回空的一段。"""
        out, chars = [], wanted.chars.translate(_ALIKE)
        for number in range(len(self._blocks)):
            first, size = self._blocks[number]
            joined, joints, at = self._folded[first:first + size], [size], self._below[number]
            while at is not None and joints[-1] < size + len(chars):
                below, length = self._blocks[at]
                joined += self._folded[below:below + length]
                joints.append(len(joined))
                at = self._below[at]
            start = joined.find(chars) if chars else -1
            while 0 <= start < size:
                # 一个数不会折成两行：上下两格的 1 和 2 不是 12
                if start + len(chars) > size and not self._cuts(first + start) and not any(
                    wanted.chars[joint - start - 1].isdigit() and wanted.chars[joint - start].isdigit() and wanted.between_digits(joint - start) != "apart"
                    for joint in joints if start < joint < start + len(chars)
                ):
                    out.append((first + start, first + start))
                start = joined.find(chars, start + 1)
        return out

    def _ends_cell(self, at: int) -> bool:
        return at >= len(self._chars) or self._new_row[at]

    def _places(self, wanted: _Text) -> list[Span]:
        out, chars = [], wanted.chars.translate(_ALIKE)
        start = self._folded.find(chars) if chars else -1
        while start >= 0:
            end = start + len(chars)
            if not self._cuts(start) and not self._cuts(end) and all(
                self._same_gap(wanted, index, start + index) for index in range(1, len(chars))
            ):
                out.append((start, end))
            start = self._folded.find(chars, start + 1)
        return out

    def _cuts(self, at: int) -> bool:
        """在 ``at`` 处切开，会不会把一个数或一个词切成两半：找 12 不能停在 1200 或 12,5 里。"""
        if not 0 < at < len(self._chars) or self._new_row[at]:
            return False
        before, after = self._chars[at - 1], self._chars[at]
        if before.isdigit() and after.isdigit():
            return self._text.between_digits(at) != "apart"
        if before.isdigit() and after in "oil":
            return self._text.gaps[at] == ""        # 12OO 是认错的 1200
        return self._text.gaps[at] == "" and _spelled(before) and (_spelled(after) or after.isdigit())

    def _same_gap(self, wanted: _Text, index: int, at: int) -> bool:
        """两个数字之间要一样：同一个数、小数点、还是两个数。一个数不能由两格里的字拼成。"""
        if not (self._chars[at - 1].isdigit() and self._chars[at].isdigit()):
            return True
        there, here = self._text.between_digits(at), wanted.between_digits(index)
        if self._new_row[at]:
            return here == "apart" or (wanted.gaps[index] == " " and not wanted.is_one_number())
        return there == here


def _spelled(ch: str) -> bool:
    """用字母拼写的文字；汉字、假名一个字就是一个词，从哪里断开都行。"""
    return ch.isalpha() and unicodedata.east_asian_width(ch) not in ("W", "F")


def _lines(rows: list[_Row]) -> list[list[_Row]]:
    """按行排好，行内从左到右；扫描歪了就先按整页的斜度扳平，再看高低。"""
    slopes = [(_level(row.boxes[-1]) - _level(row.boxes[0])) / (row.boxes[-1][0] - row.boxes[0][0])
              for row in rows if row.boxes[-1][0] - row.boxes[0][0] > 5 * (row.box[3] - row.box[1])]
    slope = statistics.median(slopes) if slopes else 0.0
    lines: list[list[_Row]] = []
    for row in sorted(rows, key=lambda row: row.box[0]):
        height = row.box[3] - row.box[1]
        near = [(abs(_level(line[-1].box, slope) - _level(row.box, slope)), number) for number, line in enumerate(lines)
                if line[-1].box[2] <= row.box[0] + height]
        if near and min(near)[0] < height * 0.5:
            lines[min(near)[1]].append(row)
        else:
            lines.append([row])
    return sorted(lines, key=lambda line: _level(line[0].box, slope))


def _next_below(box: Box, boxes: list[Box]) -> int | None:
    """紧贴在下面、左右对得上的那一块。"""
    height = box[3] - box[1]
    near = [(other[1], index) for index, other in enumerate(boxes)
            if box[1] + height / 2 < other[1] < box[3] + height
            and min(box[2], other[2]) - max(box[0], other[0]) > min(box[2] - box[0], other[2] - other[0]) / 2]
    return min(near)[1] if near else None


def _level(box: Box, slope: float = 0.0) -> float:
    return (box[1] + box[3]) / 2 - slope * (box[0] + box[2]) / 2


def _row(row: dict[str, Any]) -> _Row | None:
    text, box = _Text.of(str(row.get("source_text") or "")), _box(row.get("display_box"))
    if not text.chars or box is None:
        return None
    words = [(_Text.of(str(word.get("text") or "")).chars, _box(word.get("box"))) for word in row.get("words") or () if isinstance(word, dict)]
    boxes = [place for chars, place in words for _ch in chars]
    slack = (box[3] - box[1]) / 2
    # 分字的框和整行对不上时用整行的框：字不一样，或整行的框换算过大小、分字的没换算
    fits = "".join(chars for chars, _place in words) == text.chars and all(
        place is not None and box[0] - slack <= place[0] and box[1] - slack <= place[1]
        and place[2] <= box[2] + slack and place[3] <= box[3] + slack for place in boxes)
    return _Row(text, tuple(place for place in boxes if place is not None) if fits else (box,) * len(text.chars), box)


def _box(value: Any) -> Box | None:
    try:
        left, top, right, bottom = (float(part) for part in value)
    except (TypeError, ValueError):
        return None
    return (left, top, right, bottom) if right > left and bottom > top else None
