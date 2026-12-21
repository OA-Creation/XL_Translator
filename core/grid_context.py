"""图纸上一格短文字所在的「行」和「列」：同一行左右的文字，同一列往上的文字（多半是表头）。

PDF 图纸和 CAD 图纸没有 Excel 那样的格子，每格只是一段摆在某个位置的文字。以前给短文字找
上下文只看「紧挨着的」文字（PDF 隔不到三个字高，CAD 隔不到一个半字高），可图纸里的表格
（设备表、开关柜状态表、材料表）一格宽几十个字高，一行高三四个字高，于是断路器那一列的
「合」「分」一个邻居也找不到，模型只看到孤零零一个字，在 closed / ensemble / minute 之间
乱跳（2026-12-03 尺子 PDF 样本）。

这里按位置认行和列，不看有没有格线：

- **同一行**：竖直方向上和它对齐（中线相差不到半个字高）的文字里，左边最近的一段和右边最近
  的一段（隔得再远也算，只要中间没有别的字），通常是这一行的名称（「1#进线」）和后一格；
- **同一列往上**：横向和它有重叠、或左端 / 右端 / 中线对齐的文字，从它往上一段一段连着找，
  相邻两段之间空出超过 :data:`COLUMN_GAP` 个字高就停（表格到头了）。最上面那段多半是表头
  （「断路器」），紧挨着的上一格是同一列的别的值（「合」上面没有值，「分」上面是「合」）。

只拼文字给模型看（只供理解、不翻译），不改任何东西，不调模型。坐标统一成阅读方向：
x 向右，y 向下（PDF 页面本来就是；CAD 的 y 向上，调用方取负）。
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass

# 同一行：中线相差不超过这么多个字高（取两段里较高的那个）。
ROW_ALIGN = 0.5
# 同一行左右找邻居最远找多远（字高的倍数）。图纸上的表格一格可以很宽，但再远就是别的东西了。
ROW_REACH = 60.0
# 同一列往上：相邻两段之间空出超过这么多个字高就算表格到头了。
COLUMN_GAP = 6.0
# 同一列往上最多走多少段（很长的表，表头在几十行以上）。
COLUMN_STEPS = 80
# 左端 / 右端 / 中线对齐的容差（字高的倍数）。
EDGE_ALIGN = 0.6
# 引一段文字最多这么多字。
QUOTE_CHARS = 30


@dataclass(frozen=True)
class TextBox:
    """一段文字在阅读方向上的位置：x 向右、y 向下，``top < bottom``。"""

    key: Hashable
    text: str
    left: float
    top: float
    right: float
    bottom: float
    group: Hashable = None  # 只在同一组里找（PDF 的旋转角度，CAD 的图块和旋转角度）

    @property
    def height(self) -> float:
        return max(self.bottom - self.top, 1e-6)

    @property
    def middle(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass
class GridPlace:
    """一段短文字在行、列里的邻居（没有的是 None）。"""

    left: TextBox | None = None
    right: TextBox | None = None
    above: TextBox | None = None  # 同一列紧挨着的上一段
    head: TextBox | None = None  # 同一列连着往上最上面那段（多半是表头）


def _has_letters(text: str) -> bool:
    return any(ch.isalpha() for ch in str(text or ""))


def _same_column(a: TextBox, b: TextBox) -> bool:
    h = max(a.height, b.height) * EDGE_ALIGN
    if min(a.right, b.right) - max(a.left, b.left) > 0:
        return True
    return (abs(a.left - b.left) <= h or abs(a.right - b.right) <= h
            or abs((a.left + a.right) / 2 - (b.left + b.right) / 2) <= h)


class GridIndex:
    """一组文字的行、列索引；:meth:`place` 查一段文字的邻居。"""

    def __init__(self, boxes: Iterable[TextBox]) -> None:
        self._groups: dict[Hashable, tuple[list[float], list[TextBox]]] = {}
        by_group: dict[Hashable, list[TextBox]] = {}
        for box in boxes:
            if str(box.text or "").strip():
                by_group.setdefault(box.group, []).append(box)
        for group, items in by_group.items():
            items.sort(key=lambda b: b.middle)
            self._groups[group] = ([b.middle for b in items], items)

    def place(self, box: TextBox) -> GridPlace:
        found = GridPlace()
        middles, items = self._groups.get(box.group, ([], []))
        if not items:
            return found
        h = box.height
        # 同一行：中线在 ±半个字高（按两段里较高的算，先按本身字高粗筛）。
        lo = bisect.bisect_left(middles, box.middle - 2 * h)
        hi = bisect.bisect_right(middles, box.middle + 2 * h)
        best_left = best_right = None
        for other in items[lo:hi]:
            if other is box or other.key == box.key or not _has_letters(other.text):
                continue  # 一格数字（数量、单价）说明不了意思，跳过去找有字的
            if abs(other.middle - box.middle) > ROW_ALIGN * max(h, other.height):
                continue
            if other.right <= box.left + 0.25 * h:
                gap = box.left - other.right
                if gap <= ROW_REACH * h and (best_left is None or other.right > best_left.right):
                    best_left = other
            elif other.left >= box.right - 0.25 * h:
                gap = other.left - box.right
                if gap <= ROW_REACH * h and (best_right is None or other.left < best_right.left):
                    best_right = other
        found.left, found.right = best_left, best_right
        # 同一列往上：从它开始，每次找上方最近的同列文字，空得太远就停。
        current = box
        upper = bisect.bisect_left(middles, box.middle)
        candidates = [o for o in items[:upper] if o is not box and o.key != box.key and o.bottom <= box.top + 0.25 * h]
        candidates.sort(key=lambda o: -o.bottom)
        steps = 0
        for other in candidates:
            if current.top - other.bottom > COLUMN_GAP * max(current.height, other.height):
                break
            if not _same_column(box, other):
                continue
            if other.bottom > current.top + 0.25 * h:
                continue  # 和上一段在同一行（一行里两段都在这一列的范围里）
            current = other
            if not _has_letters(other.text):
                continue  # 同一列的数字照样连着往上走，只是不写出来
            if found.above is None:
                found.above = other
            found.head = other
            steps += 1
            if steps >= COLUMN_STEPS:
                break
        return found


def aligned_places(boxes: Sequence[TextBox]) -> dict[Hashable, GridPlace]:
    """Index a table of lettered cells in one pass per axis, or defer to GridIndex.

    Require disjoint rows and columns. Then no intervening cell can change
    the column gap test, and the previous cell in each column is unambiguous.
    """
    if not boxes:
        return {}
    h = boxes[0].height
    rows: dict[float, list[TextBox]] = {}
    columns: dict[tuple[float, float], list[TextBox]] = {}
    for box in boxes:
        if (box.group != boxes[0].group or box.height != h or box.bottom - box.top < 1e-6
                or box.right <= box.left + 0.25 * h or not _has_letters(box.text)):
            return {}
        rows.setdefault(box.top, []).append(box)
        columns.setdefault((box.left, box.right), []).append(box)
    ordered_rows = sorted(rows)
    if any(rows[a][0].bottom > b for a, b in zip(ordered_rows, ordered_rows[1:])):
        return {}
    spans = sorted(columns)
    for (left, right), (next_left, next_right) in zip(spans, spans[1:]):
        if right > next_left or min(next_left - left, next_right - right) <= EDGE_ALIGN * h:
            return {}
    places = {box.key: GridPlace() for box in boxes}
    for row in rows.values():
        row.sort(key=lambda b: b.left)
        for a, b in zip(row, row[1:]):
            if a.right > b.left:
                return {}  # duplicate cells
            if b.left - a.right <= ROW_REACH * h:
                places[a.key].right = b
                places[b.key].left = a
    for column in columns.values():
        column.sort(key=lambda b: b.top)
        start = 0
        for i, box in enumerate(column):
            if not i or box.top - column[i - 1].bottom > COLUMN_GAP * h:
                start = i
            else:
                places[box.key].above = column[i - 1]
                places[box.key].head = column[max(start, i - COLUMN_STEPS)]
    return places


def _quote(text: str) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= QUOTE_CHARS else value[:QUOTE_CHARS].rstrip() + "…"


def describe(place: GridPlace, skip: Callable[[str], bool] = lambda _text: False) -> str:
    """把行、列邻居写成一句：「同一行：左 1#进线；这一列往上：断路器 … 合」。``skip(文字)`` 为真的不写。"""
    parts: list[str] = []
    row = []
    if place.left is not None and not skip(place.left.text):
        row.append(f"左边「{_quote(place.left.text)}」")
    if place.right is not None and not skip(place.right.text):
        row.append(f"右边「{_quote(place.right.text)}」")
    if row:
        parts.append("同一行" + "、".join(row))
    column = []
    if place.head is not None and not skip(place.head.text):
        column.append(f"最上面「{_quote(place.head.text)}」")
    if place.above is not None and place.above is not place.head and not skip(place.above.text):
        column.append(f"紧挨着的上一格「{_quote(place.above.text)}」")
    if column:
        parts.append("同一列往上" + "、".join(column))
    return "；".join(parts)


def grid_lines(boxes: Sequence[TextBox], targets: Iterable[TextBox], *, limit: int = 40,
               text_of: Callable[[TextBox], str] | None = None) -> list[str]:
    """每种短文字一行：「合」：同一行左边「1#进线」；同一列往上最上面「断路器」。

    同一文字在几处出现时只取第一处有邻居的；最多 ``limit`` 行，先给字少的（最容易译错）。
    """
    index = GridIndex(boxes)
    text_of = text_of or (lambda box: box.text)
    out: dict[str, str] = {}
    for box in sorted(targets, key=lambda b: len(" ".join(str(text_of(b)).split()))):
        label = " ".join(str(text_of(box)).split())
        if not label or label in out:
            continue
        line = describe(index.place(box))
        if line:
            out[label] = f"「{label}」：{line}"
        if len(out) >= limit:
            break
    return list(out.values())


GRID_HEADING = (
    "图纸里的表格：下面是本图要翻译的短文字（一两个字或缩写）在同一行左右、同一列往上的文字，"
    "同一列最上面那段多半是表头。一格只有一两个字或缩写时，按它所在列的表头和同一行的名称理解意思，"
    "同一列的同一个词译法保持一致。这一段只用来理解，不要翻译："
)


def grid_context_block(lines: Sequence[str]) -> str:
    """:func:`grid_lines` 的结果拼成附在提示词后面的一段（没有就是空串）。"""
    lines = [line for line in lines if line]
    return (GRID_HEADING + "\n" + "\n".join(lines)) if lines else ""
