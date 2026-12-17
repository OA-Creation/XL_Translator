"""PDF 转 Word 后，一行一行摆的字按原文一行一段排回来（反馈 #28 讲义第 33 页证明表、代码框）。

讲义的证明表（Fitch 证明）左边是 17 步推理，缩进分三层（1. P₁ ∨ P₂ 顶格，3. P₁ 缩一层，
4. ¬P₁ 缩两层），右边是每一步的依据（Premise、Assumption、∧Intro 3,4……），一行对一行。
pdf2docx 把同一缩进的几行拼成一段，靠很大的固定行距和自动折行把它们摆到各自的高度：
「11. ¬P₁ 12. P₂ ∧ (¬P₂) 1. P₁ ∨ P₂ …」是一段，行距 51.6 磅。一段只能排在上一段下面，
不同缩进的段交错不了，于是排出来比格子高得多：只转换时左边的步骤被格子切掉，几乎全丢；
翻译后行高放开，步骤按段的顺序散到整页、顺序全乱，右边的依据（中文短，几个挤一行）也对不上。

代码框、方框里单独一行的公式也一样：pdf2docx 把一行一行摆的字拼成一段，行间放换行符、下一行
开头放制表符缩进、再用右缩进逼它折行；后面「合并折行」又把换行符换成空格，翻译后整段重排，
代码挤成一团。

做法：把这一页 PDF 的字和 Word 的字整页逐个对齐（core.pdf_word_rules 同样的办法），看出每一段
里的字原来各在 PDF 的哪一行。一格里的段和 PDF 的行上下顺序对不上（后一段的行在前一段的行
上面），或者有一处换行不是排满了自动折行（下一行的第一个词放得进上一行，或者下一行不在紧挨着
的下面、左边没对齐），这一格就是一行一行摆的，这张表就要重排：一行一行摆的格子除了排满了的
正文折行，每一行都切开；别的格子只在硬换行处切开；和别的格子里另起一段的行一样高的行也切开。
切开的每一块按原文从上到下排，缩进、段前距、行高按原文这几行的位置定，同一行的几格从同一个
上沿量起。字的格式（上下标、字体）不动。

正文里的算法框（反馈 #28 讲义第 42、91 页）转出来不是表格，是正文段，毛病一样：几行拼成一段，
循环体在行号后面空开的一截缩进只剩一个空格。一段里有一处换行，下一行的第一个词放得进这几行最宽的
那一行（或者紧接在这样的段后面时，放得进那一串段最宽的那一行），这一段就是一行一行摆的：除了排满了
这一栏的折行，每一行一段，缩进、段前距按原文；行里空开一整行高以上、Word 里只隔着空格的地方，换成
制表符，制表位放在原文的位置。居中、靠右的段不动。

拆不开（一行的分界落在超链接、公式这类不是普通字的地方）、同一格里有两行一样高（并排的字）、
找不到对应的字、PDF 打不开、没有 PyMuPDF 时，这张表不动。
"""
from __future__ import annotations

import copy
from itertools import pairwise
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_word_fit import page_groups
from core.formats.pdf.pdf_word_line_art import bare_tables, replace_bars
from core.formats.pdf.pdf_word_rules import (
    _MIN_MATCH,
    _alignment,
    _page_chars,
    _plain_run,
    _positions,
    _split,
)
from core.formats.pdf.wrapped_lines import NUMBERED_START, new_item, wrapped_text

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

#: 两行的上沿差不到这么多磅，算同一高度（并排的字），这一格不重排。
_SAME_ROW = 2.0

#: 一个空格大约多宽（占行高的几成）。判断是不是硬换行时宁可算宽一点：算宽了只会少认硬换行。
_SPACE = 0.4

#: 两个字隔开超过行高的这么几成，算词与词之间（空格约占三成，字母之间几乎不留空）。
_WORD_GAP = 0.15

#: 字高不到旁边的字的这么几成，算上标、下标（小一号的字）。
_SCRIPT = 0.85

#: 两格里的两行上沿差不到行高的这么几成，算同一行（字体不同，字框的上沿差一两磅）。
_ROW_MATCH = 0.3

#: 一格的字到右边那一栏之间至少留这么几个行高（格子的内边距、栏间空白）：下一行的第一个词放进去还留得下
#: 这么宽，就不是排满了折下来的（_full）。
_EDGE_GAP = 2.0


class _Line:
    """PDF 上的一行（上沿、下沿、左边、右边，磅），和这一行第一个词的宽度。"""

    def __init__(self, box: tuple) -> None:
        self.top, self.bottom, self.left, self.right = box[1], box[3], box[0], box[2]
        self.word = box[2] - box[0]
        self._in_word = True

    def holds(self, box: tuple) -> bool:
        middle = (box[1] + box[3]) / 2
        if self.top <= middle <= self.bottom:
            return True
        # 公式里的上标、下标（x 的 2ᵗ 次方、上标里再套上标）字小一号，比本行高出或低下去一截，中线可能
        # 落在本行外面：字比本行小（或本行是上标起头、这个字大），紧接着往右写、上下离本行不到半行，
        # 还是这一行。同样大的字另起一行，哪怕缩进比上一行的末尾还靠右，也是新的一行
        height = max(self.bottom - self.top, box[3] - box[1])
        if min(self.bottom - self.top, box[3] - box[1]) > _SCRIPT * height:
            return False
        return (self.right - _SAME_ROW <= box[0] <= self.right + height
                and box[1] <= self.bottom + height / 2 and box[3] >= self.top - height / 2)

    def add(self, box: tuple) -> None:
        # 和前一个字隔开了（字母之间几乎不留空，词与词之间隔一个空格），第一个词就到头了
        if self._in_word and box[0] - self.right > _WORD_GAP * (self.bottom - self.top):
            self._in_word = False
        # 行的上下沿按本行正文的字（最高的那个字）定，不按上标、下标
        if box[3] - box[1] > self.bottom - self.top:
            self.top, self.bottom = box[1], box[3]
        self.left, self.right = min(self.left, box[0]), max(self.right, box[2])
        if self._in_word:
            self.word = self.right - self.left


def _spaced(paragraph, where) -> list[bool]:
    """每个字（不算空白）前面紧挨着有没有空白（空格、换行符、制表符），包括隔着别的 run 的。"""
    flat: list[str] = []
    position: dict[tuple[int, int], int] = {}
    nodes = []
    for node in paragraph.iter(f"{_W}t", f"{_W}br", f"{_W}tab", f"{_W}cr"):
        if node.tag == f"{_W}t":
            nodes.append(node)  # 留着引用，下面按元素认
            for index, char in enumerate(node.text or ""):
                position[(len(nodes) - 1, index)] = len(flat)
                flat.append(char)
        else:
            flat.append(" ")
    found = []
    previous = None
    for node, index in where:
        number = next((n for n, item in enumerate(nodes) if item is node), None)
        here = position.get((number, index)) if number is not None else None
        if here is None:
            found.append(False)
            continue
        start = 0 if previous is None else previous + 1
        found.append(any(char.isspace() for char in flat[start:here]))
        previous = here
    return found


def _lines_of(paragraph, where, offset: int, reverse: dict[int, int], chars) -> list[tuple[int, _Line]]:
    """这一段里每换一行 PDF 的位置：[(第几个字（不算空白）起, 那一行)]。上下标落在本行的上下沿之内。
    两行之间没和 PDF 对上的几个字（「13.」的「1」对错了地方、去掉了）归哪一行，看空白：从紧跟着
    空白的那个字起算下一行；中间没有空白就从对上的那个字起。"""
    found: list[tuple[int, _Line]] = []
    spaced: list[bool] | None = None
    last = None
    for number in range(len(where)):
        pdf_index = reverse.get(offset + number)
        if pdf_index is None:
            continue
        box = chars[pdf_index][1]
        if found and found[-1][1].holds(box):
            found[-1][1].add(box)
            last = number
            continue
        start = number
        if last is not None and number - last > 1:
            spaced = spaced if spaced is not None else _spaced(paragraph, where)
            start = next((gap for gap in range(last + 1, number + 1) if spaced[gap]), number)
        found.append((start, _Line(box)))
        last = number
    return found


def _line_texts(paragraph, where, lines: list[tuple[int, _Line]]) -> list[str]:
    """每一行的字（字和字之间原来有空白的地方放一个空格）。"""
    spaced = _spaced(paragraph, where)
    chars = [(node.text or "")[index] for node, index in where]
    bounds = [start for start, _line in lines] + [len(where)]
    return ["".join((" " if spaced[n] and n > begin else "") + chars[n] for n in range(begin, end))
            for begin, end in pairwise(bounds)]


def _widest(located) -> float | None:
    return max((line.right for *_rest, lines in located for _start, line in lines), default=None)


def _below(above: _Line, below: _Line, first: bool) -> bool:
    """下一行能是上一行折下来的：紧挨在下面；上一行不是这段的第一行时，两行左边对齐
    （第一行可以有首行缩进、悬挂缩进，折下来的各行都从同一个左边起）。"""
    return (below.top > above.top + _SAME_ROW and below.top - above.bottom < above.bottom - above.top
            and (first or abs(below.left - above.left) <= _SAME_ROW))


def _wrapped(above: _Line, below: _Line, widest: float, first: bool) -> bool:
    """上一行到下一行是排满了自动折行：下一行是折下来的样子，上一行后面也放不下下一行的第一个词
    （这一格的版心至少有最宽的那一行那么宽）。不是自动折行的，就是一行一行摆的（硬换行）。"""
    height = above.bottom - above.top
    return _below(above, below, first) and above.right + _SPACE * height + below.word > widest - _SAME_ROW


def _hard_break(located) -> bool:
    """这一格有一段在 PDF 上是一行一行摆的：有一处换行不是排满了自动折行（pdf2docx 拼成一段、
    行间放换行符、靠右缩进逼它折行）。"""
    widest = _widest(located)
    return widest is not None and any(
        not _wrapped(lines[number - 1][1], lines[number][1], widest, number == 1)
        for *_rest, lines in located for number in range(1, len(lines)))


def _full(above: _Line, below: _Line, widest: float, first: bool, edge: float | None = None) -> bool:
    """上一行排满了（右边到了这一格最宽的那一行），下一行是折下来的样子：两端对齐的正文折行。

    ``edge``：右边紧挨着的那一栏从哪儿起。这一格最宽的那一行离它还远、下一行的第一个词放得进去的，
    不是排满了：讲义第 31 页第一个证明「2. P₁ ⇒ P₂」「6. P₁ ⇒ P₃」正好是最长的步骤，右边的依据一栏在
    一百多磅外，以前当成折行没切开，「2. … 3. …」「6. … 7. …」各并成一行，右边「Premise Premise」也挤在一起。"""
    if edge is not None:
        height = above.bottom - above.top
        if above.right + _SPACE * height + below.word < edge - _EDGE_GAP * height:
            return False
    return _below(above, below, first) and above.right >= widest - _SAME_ROW


def _right_edge(index: int, cells: list) -> float | None:
    """第 index 格右边、和它上下有重叠的别的格子里，最靠左的行从哪儿起（磅）；没有是 None。"""
    mine = [line for *_rest, lines in cells[index] for _start, line in lines]
    if not mine:
        return None
    top, bottom, right = min(line.top for line in mine), max(line.bottom for line in mine), max(line.right for line in mine)
    lefts = [line.left for other, located in enumerate(cells) if other != index
             for *_rest, lines in located for _start, line in lines
             if line.left > right and line.top < bottom and line.bottom > top]
    return min(lefts, default=None)


def _cuts(cells: list) -> list[list[set[int]]]:
    """每格每段在第几行前面切开。
    一行一行摆的格子（有硬换行，或者段和行的上下顺序交错）：除了排满了的折行，每一行都切开。
    光看一处换行常常分不出来（证明里最长的那一步后面紧跟着一步，看着像折行），既然这一格是一行
    一行摆的，就都当一行一段。别的格子只在硬换行处切。最后，和别的格子里另起一段的行一样高的行
    也切开（证明右边那一列依据「Premise」「Premise」，每一行都对着左边的一步）。"""
    first: list[list[set[int]]] = []
    starts: list[list[float]] = []
    laid = [bool(located) and (_interleaved(located) or _hard_break(located)) for located in cells]
    every = [[line.top for *_rest, lines in located for _start, line in lines] for located in cells]
    for index, (located, by_lines) in enumerate(zip(cells, laid, strict=True)):
        widest = _widest(located)
        edge = _right_edge(index, cells) if by_lines else None
        cell_cuts, tops = [], []
        for *_rest, lines in located:
            cut = set()
            for number in range(1, len(lines)):
                above, below = lines[number - 1][1], lines[number][1]
                if widest is None or not (_full(above, below, widest, number == 1, edge) if by_lines
                                          else _wrapped(above, below, widest, number == 1)):
                    cut.add(number)
            cell_cuts.append(cut)
            tops += [line.top for number, (_start, line) in enumerate(lines) if number == 0 or number in cut]
        first.append(cell_cuts)
        starts.append(tops)
    # 一格切开的行又可能对着别的格子里的行：反复对照，直到不再多切
    changed = True
    while changed:
        changed = False
        for index, located in enumerate(cells):
            others = [top for other, tops in enumerate(starts) if other != index for top in tops]
            if laid[index]:
                # 两格都是一行一行摆的（证明的步骤和依据）：对着另一格任何一行的，都是另起的一行。
                # 两边最长的那一行（「13. …」和「⇒Intro 11-12」）各自看都像排满了的折行，要靠这个分开
                others += [top for other, tops in enumerate(every) if other != index and laid[other] for top in tops]
            for (*_rest, lines), cut in zip(located, first[index], strict=True):
                for number in range(1, len(lines)):
                    line = lines[number][1]
                    if number not in cut and any(
                            abs(line.top - top) <= _ROW_MATCH * (line.bottom - line.top) for top in others):
                        cut.add(number)
                        starts[index].append(line.top)
                        changed = True
    return first


def _cut_paragraph(paragraph, where, starts: list[int]) -> list[list] | None:
    """在这几个字（不算空白）前面把段切开，返回每一块的子节点。切点落在不是普通字的 run 里时返回 None。"""
    # 记着元素本身，不记 id()：lxml 的元素对象没人引用就会回收，id 会被别的元素重用
    heads: list = []
    for start in sorted(starts, reverse=True):
        node, index = where[start]
        run = node.getparent()
        if not _plain_run(run, paragraph):
            return None
        heads.append(_split(run, index) if index else run)
    blocks: list[list] = [[]]
    for child in paragraph:
        if child.tag == f"{_W}pPr":
            continue
        if any(child is head for head in heads) and blocks[-1]:
            blocks.append([])
        blocks[-1].append(child)
    return blocks


def _blank_run(node) -> bool:
    """只装着换行符（w:br，不是分页、分栏）、制表符或空白的 run：原来靠它们换到下一行、缩进到位。"""
    children = [child for child in node if child.tag != f"{_W}rPr"]
    if node.tag != f"{_W}r" or not children:
        return False
    for child in children:
        if child.tag == f"{_W}br":
            if child.get(f"{_W}type") not in (None, "textWrapping") or child.get(f"{_W}clear") not in (None, "none"):
                return False
        elif child.tag == f"{_W}t":
            if (child.text or "").strip():
                return False
        elif child.tag not in (f"{_W}tab", f"{_W}cr"):
            return False
    return True


def _twips(points: float) -> str:
    return str(max(0, round(points * 20)))


def _set_layout(paragraph, left: float, first: float, before: float, height: float) -> None:
    """缩进、首行缩进、段前距、行高按原文这几行定；右缩进去掉，靠左。"""
    p_pr = paragraph.find(f"{_W}pPr")
    if p_pr is None:
        p_pr = paragraph.makeelement(f"{_W}pPr", {})
        paragraph.insert(0, p_pr)
    for name in ("spacing", "ind", "jc"):
        for node in p_pr.findall(f"{_W}{name}"):
            p_pr.remove(node)
    spacing = p_pr.makeelement(f"{_W}spacing", {f"{_W}before": _twips(before), f"{_W}after": "0",
                                                f"{_W}line": _twips(height), f"{_W}lineRule": "exact"})
    indent = {f"{_W}left": _twips(left), f"{_W}right": "0"}
    indent[f"{_W}hanging" if first < 0 else f"{_W}firstLine"] = _twips(abs(first))
    ind = p_pr.makeelement(f"{_W}ind", indent)
    jc = p_pr.makeelement(f"{_W}jc", {f"{_W}val": "left"})
    # pPr 里的先后：… spacing、ind … jc … rPr、sectPr
    anchor = next((node for node in p_pr if node.tag in (f"{_W}rPr", f"{_W}sectPr", f"{_W}pPrChange")), None)
    for node in (spacing, ind, jc):
        if anchor is not None:
            anchor.addprevious(node)
        else:
            p_pr.append(node)


def _number(value) -> float:
    try:
        return float(value or 0) / 20
    except ValueError:
        return 0.0


def _origin_top(located) -> float | None:
    """格子的上沿（PDF 坐标）：第一段第一行的上沿减去它的段前距。"""
    for paragraph, _where, _offset, lines in located:
        if not lines:
            return None
        spacing = paragraph.find(f"{_W}pPr/{_W}spacing")
        return lines[0][1].top - _number(spacing.get(f"{_W}before") if spacing is not None else 0)
    return None


def _reorder_cell(tc, located: list[tuple[Any, Any, int, list[tuple[int, _Line]]]], cuts: list[set[int]],
                  origin_top: float, origin_left: float | None = None) -> float | None:
    """一格里的段在该切的行前面切开，按 PDF 上的位置从上到下重排。自动折行的几行留在一段里。
    origin_top 是这一行格子的上沿：同一行的几个格子用同一个，左右两列才对得齐。
    重排了返回格子文字左边在 PDF 上的位置，没重排返回 None。"""
    pieces: list[tuple[list[_Line], Any, list]] = []
    for (paragraph, where, _offset, lines), cut in zip(located, cuts, strict=True):
        if not lines:
            return None
        p_pr = paragraph.find(f"{_W}pPr")
        ind = p_pr.find(f"{_W}ind") if p_pr is not None else None
        jc = p_pr.find(f"{_W}jc") if p_pr is not None else None
        if origin_left is None and (jc is None or jc.get(f"{_W}val") in ("left", "both", "start")):
            origin_left = lines[0][1].left - _number(ind.get(f"{_W}left") if ind is not None else 0)
        heads = [0, *sorted(cut)]
        blocks = _cut_paragraph(paragraph, where, [lines[number][0] for number in heads[1:]])
        if blocks is None or len(blocks) != len(heads):
            return None
        for begin, end, nodes in zip(heads, [*heads[1:], len(lines)], blocks, strict=True):
            pieces.append(([line for _start, line in lines[begin:end]], paragraph, nodes))
    if origin_left is None:
        return None
    pieces.sort(key=lambda piece: (piece[0][0].top, piece[0][0].left))
    if any(b[0][0].top - a[0][0].top < _SAME_ROW for a, b in pairwise(pieces)):
        return None
    paragraphs = [paragraph for paragraph, *_rest in located]
    anchor = paragraphs[0]
    bottom = origin_top
    for lines, origin, nodes in pieces:
        paragraph = origin.makeelement(f"{_W}p", {})
        p_pr = origin.find(f"{_W}pPr")
        if p_pr is not None:
            copy_pr = copy.deepcopy(p_pr)
            for node in copy_pr.findall(f"{_W}sectPr"):
                copy_pr.remove(node)
            paragraph.append(copy_pr)
        # 原来行与行之间的换行符（w:br）、下一行开头缩进用的制表符留在了切开的地方：
        # 一行一段、缩进按原文定以后不要了
        while nodes and _blank_run(nodes[-1]):
            nodes.pop()
        while nodes and _blank_run(nodes[0]):
            nodes.pop(0)
        for node in nodes:
            paragraph.append(node)
        top, height = lines[0].top, lines[0].bottom - lines[0].top
        # 自动折行的几行：行高取原文的行距；固定行高时多出来的空在字的上面，段前距相应减掉
        pitch = (lines[-1].top - top) / (len(lines) - 1) if len(lines) > 1 else height
        # 编号、项目符号开头的一条（参考文献、编号列表）：折下来的几行从哪儿起就是段的左缩进，第一行悬挂回去；
        # 别的段左缩进到最靠左的一行，第一行多出来的是首行缩进
        hang = len(lines) > 1 and NUMBERED_START.match(_piece_text(nodes)) is not None
        left = min(line.left for line in lines[1:]) if hang else min(line.left for line in lines)
        _set_layout(paragraph, left - origin_left, lines[0].left - left,
                    top - bottom - max(0.0, pitch - height), pitch)
        anchor.addprevious(paragraph)
        bottom = lines[-1].bottom
    for paragraph in paragraphs:
        # 原来的段只剩段落属性（分节信息留在最后一段上）
        if paragraph.find(f"{_W}pPr/{_W}sectPr") is None:
            tc.remove(paragraph)
        else:
            for child in list(paragraph):
                if child.tag != f"{_W}pPr":
                    paragraph.remove(child)
    return origin_left


def _piece_text(nodes) -> str:
    return "".join(node.text or "" for element in nodes for node in element.iter(f"{_W}t"))


def _interleaved(located) -> bool:
    """这一格的段和 PDF 的行上下顺序对不上：后面的段里有一行在前面某一行的上面。"""
    highest = None
    for _paragraph, _where, _offset, lines in located:
        for _start, line in lines:
            if highest is not None and line.top < highest - _SAME_ROW:
                return True
            highest = line.top if highest is None else max(highest, line.top)
    return False


def _prune(mapping: dict[int, int], starts: list[int], length: int) -> dict[int, int]:
    """对上的一截跨过了 Word 的段界，界那一边只有几个字（「…15. P₁」接着下一段「11.」的头一个「1」，
    PDF 上「15. P₁」后面恰好也是个「1」）：那几个字是凑巧对上的，去掉，让后面再找。整段就这么几个字的不算。"""
    bounds = sorted({0, *starts, length})
    reverse = {value: key for key, value in mapping.items()}
    pruned = dict(mapping)
    numbers = sorted(reverse)
    run: list[int] = []
    for number in [*numbers, None]:
        if run and number is not None and number == run[-1] + 1 and reverse[number] == reverse[run[-1]] + 1:
            run.append(number)
            continue
        if run:
            cuts = [bound for bound in bounds if run[0] < bound <= run[-1]]
            if cuts:
                edges = [run[0], *cuts, run[-1] + 1]
                for begin, end in pairwise(edges):
                    whole = begin in bounds and end in bounds
                    if end - begin < _MIN_MATCH and not whole:
                        for item in range(begin, end):
                            pruned.pop(reverse[item], None)
        run = [number] if number is not None else []
    return pruned


def _twips_of(node, name: str) -> float | None:
    try:
        return float(node.get(f"{_W}{name}")) / 20 if node is not None and node.get(f"{_W}{name}") else None
    except ValueError:
        return None


def _fits(tc, located) -> bool:
    """对出来的行放得进这一格：左右不比格子宽，上下不比这一行高（多留一行的余量）。
    真值表这类一格里只有 T、F 的表，同样的几个字整页到处都是，对齐时会对到别的列、别的表上，
    对出来的行散在格子外面：这种格子不当一行一行摆的看，也不重排（讲义第 26 页曾被打乱）。"""
    lines = [line for *_rest, found in located for _start, line in found]
    if not lines:
        return False
    tc_pr = tc.find(f"{_W}tcPr")
    width_node = tc_pr.find(f"{_W}tcW") if tc_pr is not None else None
    width = (_twips_of(width_node, "w")
             if width_node is not None and width_node.get(f"{_W}type") in (None, "dxa") else None)
    tallest = max(line.bottom - line.top for line in lines)
    if width is not None and max(line.right for line in lines) - min(line.left for line in lines) > width + tallest:
        return False
    merged = tc_pr is not None and tc_pr.find(f"{_W}vMerge") is not None
    height = _twips_of(tc.getparent().find(f"{_W}trPr/{_W}trHeight"), "val") if tc.getparent() is not None else None
    return merged or height is None or (
        max(line.bottom for line in lines) - min(line.top for line in lines) <= height + tallest)


def _full_alignment(page_text: str, word_text: str, starts: list[int] | None = None) -> dict[int, int]:
    """先按先后顺序对齐；顺序对不上的（交错拼成一段的行）再一块一块到 PDF 剩下的字里找。
    starts 是 Word 里各段从第几个字起，用来去掉跨段凑巧对上的几个字。"""
    bounds = starts or []
    mapping = _prune(_alignment(page_text, word_text), bounds, len(word_text))
    taken = set(mapping)
    mapped = set(mapping.values())
    free = "".join("\0" if index in taken else char for index, char in enumerate(page_text))
    number = 0
    while number < len(word_text):
        if number in mapped:
            number += 1
            continue
        end = number
        while end < len(word_text) and end not in mapped:
            end += 1
        # number..end 是 Word 里一整段没对上的字：从头起找 PDF 剩下的字里最长的同样一截
        while end - number >= _MIN_MATCH:
            length, at = 0, -1
            low, high = _MIN_MATCH, end - number
            while low <= high:
                middle = (low + high) // 2
                found = free.find(word_text[number:number + middle])
                if found != -1:
                    length, at = middle, found
                    low = middle + 1
                else:
                    high = middle - 1
            if at == -1:
                number += 1
                continue
            for offset in range(length):
                mapping[at + offset] = number + offset
            free = free[:at] + "\0" * length + free[at + length:]
            number += length
        number = max(number, end)
    mapping = _prune(mapping, bounds, len(word_text))
    taken = set(mapping)
    free = "".join("\0" if index in taken else char for index, char in enumerate(page_text))
    # 还剩下的短截（「¬¬ 7」这种不到 _MIN_MATCH 个字的一行）：PDF 剩下的字里只出现一次，就是它
    mapped = set(mapping.values())
    number = 0
    while number < len(word_text):
        if number in mapped:
            number += 1
            continue
        end = number
        while end < len(word_text) and end not in mapped:
            end += 1
        piece = word_text[number:end]
        if len(piece) >= 2 and free.count(piece) == 1:
            at = free.find(piece)
            for offset in range(len(piece)):
                mapping[at + offset] = number + offset
            free = free[:at] + "\0" * len(piece) + free[at + len(piece):]
        number = end
    return mapping


def _restore_page(group: list, page, document=None, fitz=None) -> int:
    chars = _page_chars(page)
    page_text = "".join(char[0] for char in chars)
    paragraphs = [p for element in group
                  for p in ([element] if element.tag == f"{_W}p" else element.iter(f"{_W}p"))]
    texts = [_positions(p) for p in paragraphs]
    offsets, offset = {}, 0
    for paragraph, (text, where) in zip(paragraphs, texts, strict=True):
        offsets[paragraph] = (offset, where)
        offset += len(text)
    starts = sorted(start for start, _where in offsets.values())
    mapping = _full_alignment(page_text, "".join(text for text, _where in texts), starts)
    reverse = {value: key for key, value in mapping.items()}
    changed = 0
    tables = [table for element in group
              for table in ([element] if element.tag == f"{_W}tbl" else element.iter(f"{_W}tbl"))]
    for table in tables:
        cells = []
        for tc in table.iter(f"{_W}tc"):
            located = []
            for paragraph in tc.findall(f"{_W}p"):
                start, where = offsets.get(paragraph, (0, []))
                if where:
                    located.append((paragraph, where, start, _lines_of(paragraph, where, start, reverse, chars)))
            # 对出来的行放不进这一格的（对错了地方），这一格当没对上，不参与判断，也不重排
            cells.append((tc, located if located and _fits(tc, located) else []))
        if not any(_interleaved(located) or _hard_break(located) for _tc, located in cells):
            continue
        cuts = _cuts([located for _tc, located in cells])
        # 同一行的格子取最靠上的那个上沿（pdf2docx 给各格第一段估的段前距不一样，左右两列会错开几磅）
        rows: dict[Any, float] = {}
        for tc, located in cells:
            top = _origin_top(located)
            if top is not None:
                row = tc.getparent()
                rows[row] = min(rows.get(row, top), top)
        for (tc, located), cell_cuts in zip(cells, cuts, strict=True):
            if not (located and (any(cell_cuts) or _interleaved(located)) and tc.getparent() in rows):
                continue
            # 格子里画线用的小表格（证明表的竖线、短横线）：只有边框的，重排后换成原文那几条线的图；
            # 有字或图的，这一格不重排
            bars = bare_tables(tc)
            if bars is None:
                continue
            origin_left = _reorder_cell(tc, located, cell_cuts, rows[tc.getparent()])
            if origin_left is None:
                continue
            changed += 1
            if bars and document is not None and fitz is not None:
                top = min(lines[0][1].top for _p, _w, _o, lines in located)
                bottom = max(lines[-1][1].bottom for _p, _w, _o, lines in located)
                drawn = replace_bars(document, group, page, tc, bars, origin_left, top, bottom, fitz)
                logger.info(f"[PDF] 重排的格子里 {len(bars)} 张画线的小表格去掉，"
                            f"{'换成原文那几条线的图' if drawn else '原文的线没画出来'}")
    # 正文里一行一行摆的段（算法框、代码）：同样按原文一行一段。算法框里最宽的那一行后面紧跟着一行，
    # 单看这一段像折行：紧接在一行一行摆的段后面的段（中间只隔着单独一行的段），看下一行的第一个词
    # 放不放得进这一串段里最宽的那一行（「Input: …」那一行）
    blocks = [tuple(block["bbox"]) for block in page.get_text("dict").get("blocks", []) if block.get("lines")]
    region: float | None = None
    for element in group:
        if element.tag != f"{_W}p":
            region = None
            continue
        done, state, right = _restore_body_paragraph(element, group, offsets, reverse, chars, blocks, region)
        changed += done
        if state is False:
            region = None
        elif state or region is not None:
            region = max(region or 0.0, right)
    return changed


def _gaps_to_tabs(paragraph, where: list, offset: int, reverse: dict[int, int], chars,
                  lines: list[tuple[int, _Line]], column_left: float) -> None:
    """一行里两个字在 PDF 上隔开一整行高以上（算法框行号后面的缩进「4:      if」），Word 里却只隔着
    空格：在后一个字前面放一个制表符，按 PDF 上的位置加一个左对齐制表位。已经隔着制表符的不动。
    切 run 以后 where 里落在后半截的字改指新的 run。"""
    # 记着元素本身，不记 id()：lxml 的元素对象没人引用就会回收，id 会被别的元素重用
    nodes = list(paragraph.iter(f"{_W}t", f"{_W}br", f"{_W}tab", f"{_W}cr"))
    kinds = [node.tag for node in nodes]
    starts = {start for start, _line in lines}
    heights = {}
    for (start, line), end in zip(lines, [start for start, _line in lines[1:]] + [len(where)], strict=True):
        for number in range(start, end):
            heights[number] = line.bottom - line.top
    stops: list[float] = []
    for number in range(len(where) - 1, 0, -1):
        before, after = reverse.get(offset + number - 1), reverse.get(offset + number)
        if number in starts or before is None or after is None:
            continue
        left = chars[after][1][0]
        if left - chars[before][1][2] <= heights.get(number, 0.0):
            continue
        (node_a, _index_a), (node_b, index_b) = where[number - 1], where[number]
        first = next((index for index, node in enumerate(nodes) if node is node_a), None)
        last = next((index for index, node in enumerate(nodes) if node is node_b), None)
        run = node_b.getparent()
        if (first is None or last is None or f"{_W}tab" in kinds[first:last]
                or not _plain_run(run, paragraph)):
            continue
        if index_b:
            run = _split(run, index_b)
            text = run.find(f"{_W}t")
            for position, (node, index) in enumerate(where):
                if node is node_b and index >= index_b:
                    where[position] = (text, index - index_b)
        tab = run.makeelement(f"{_W}r", {})
        r_pr = run.find(f"{_W}rPr")
        if r_pr is not None:
            tab.append(copy.deepcopy(r_pr))
        tab.append(tab.makeelement(f"{_W}tab", {}))
        run.addprevious(tab)
        stops.append(left - column_left)
    if not stops:
        return
    p_pr = paragraph.find(f"{_W}pPr")
    if p_pr is None:
        p_pr = paragraph.makeelement(f"{_W}pPr", {})
        paragraph.insert(0, p_pr)
    tabs = p_pr.find(f"{_W}tabs")
    if tabs is None:
        tabs = p_pr.makeelement(f"{_W}tabs", {})
        anchor = next((node for node in p_pr if node.tag not in (f"{_W}pStyle", f"{_W}keepNext", f"{_W}keepLines",
                                                                f"{_W}pageBreakBefore", f"{_W}framePr",
                                                                f"{_W}widowControl", f"{_W}numPr",
                                                                f"{_W}suppressLineNumbers", f"{_W}pBdr",
                                                                f"{_W}shd")), None)
        if anchor is not None:
            anchor.addprevious(tabs)
        else:
            p_pr.append(tabs)
    have = [_number(tab.get(f"{_W}pos")) for tab in tabs.findall(f"{_W}tab")]
    for stop in stops:
        if all(abs(stop - position) > 1.0 for position in have):
            tabs.append(tabs.makeelement(f"{_W}tab", {f"{_W}val": "left", f"{_W}pos": _twips(stop)}))
            have.append(stop)
    for node in sorted(tabs, key=lambda item: _number(item.get(f"{_W}pos"))):
        tabs.append(node)


def _section_of(paragraph, group: list):
    """这一段所在分节的属性（w:sectPr）：后面第一个带分节的段，或者文档末尾的。"""
    after = False
    for element in group:
        if element is paragraph:
            after = True
        if not after:
            continue
        if element.tag == f"{_W}sectPr":
            return element
        found = element.find(f"{_W}pPr/{_W}sectPr") if element.tag == f"{_W}p" else None
        if found is not None:
            return found
    body = paragraph.getparent()
    return body.find(f"{_W}sectPr") if body is not None else None


def _column(section, left: float) -> tuple[float, float] | None:
    """分节里装着这一行（左边在 left 磅）的那一栏的左右边（磅）。"""
    if section is None:
        return None
    size = section.find(f"{_W}pgSz")
    margin = section.find(f"{_W}pgMar")
    page_width = _twips_of(size, "w")
    margin_left, margin_right = _twips_of(margin, "left"), _twips_of(margin, "right")
    if page_width is None or margin_left is None or margin_right is None:
        return None
    cols = section.find(f"{_W}cols")
    width = page_width - margin_left - margin_right
    edges: list[tuple[float, float]] = []
    if cols is not None and cols.findall(f"{_W}col"):
        x = margin_left
        for col in cols.findall(f"{_W}col"):
            col_width = _twips_of(col, "w") or 0.0
            edges.append((x, x + col_width))
            x += col_width + (_twips_of(col, "space") or 0.0)
    else:
        count = int(cols.get(f"{_W}num", "1")) if cols is not None and (cols.get(f"{_W}num") or "1").isdigit() else 1
        space = (_twips_of(cols, "space") or 0.0) if count > 1 else 0.0
        col_width = (width - space * (count - 1)) / max(count, 1)
        edges = [(margin_left + index * (col_width + space), margin_left + index * (col_width + space) + col_width)
                 for index in range(max(count, 1))]
    for col_left, col_right in edges:
        if col_left - _SAME_ROW <= left <= col_right:
            return col_left, col_right
    return None


def _block_right(blocks, line: _Line) -> float:
    """PDF 上装着这一行的那一块字（PyMuPDF 的 block）的右边：这几行实际排到多宽。"""
    middle = (line.top + line.bottom) / 2
    return max((box[2] for box in blocks if box[1] <= middle <= box[3] and box[0] - _SAME_ROW <= line.left <= box[2]),
               default=line.right)


def _restore_body_paragraph(paragraph, group: list, offsets: dict, reverse: dict[int, int], chars, blocks,
                            region: float | None) -> tuple[bool, bool | None, float]:
    """正文里的一段（不在表格里）在 PDF 上是一行一行摆的：有一处换行，下一行的第一个词放得进原文
    这几行最宽的那一行（算法框、代码）；紧接在一行一行摆的段后面时，放得进那一串段最宽的那一行
    （region，磅）。这样的段除了排满了这一栏的折行，每一行一段，缩进、段前距按原文。居中、靠右的段
    不动（多行的标题本来就短，看着都像硬换行）。
    返回（重排了没有，这一段是不是一行一行摆的（只有一行、对不上时 None），最宽那一行的右边）。"""
    start, where = offsets.get(paragraph, (0, []))
    if not where:
        return False, None, 0.0
    lines = _lines_of(paragraph, where, start, reverse, chars)
    located = [(paragraph, where, start, lines)]
    widest = _widest(located) or 0.0
    if len(lines) < 2:
        # 夹在一行一行摆的段中间的单独一行（「6: end if」）：不用切，行里的缩进照样补上
        column = _column(_section_of(paragraph, group), lines[0][1].left) if lines and region is not None else None
        if column is not None:
            _gaps_to_tabs(paragraph, where, start, reverse, chars, lines, column[0])
        return False, None, widest
    if _interleaved(located):
        return False, False, widest
    laid = not all(
        _wrapped(lines[number - 1][1], lines[number][1],
                 max(widest, region or 0.0, _block_right(blocks, lines[number - 1][1])), number == 1)
        for number in range(1, len(lines)))
    jc = paragraph.find(f"{_W}pPr/{_W}jc")
    if not laid or (jc is not None and jc.get(f"{_W}val") in ("center", "right", "end")):
        return False, False, widest
    column = _column(_section_of(paragraph, group), lines[0][1].left)
    if column is None or any(line.right > column[1] + _SAME_ROW for _start, line in lines):
        return False, False, widest
    # 排满了没有，按原文这一栏的字实际排到哪儿量：Word 分节的版心常比原文宽（反馈 #34 第 35 页版心右边到
    # 395.7 磅，字只排到 382 磅），按版心量，排满了的「…Whom Can」后面也像放得下下一行的「We」，又被切开
    right = min(column[1], max((box[2] for box in blocks
                                if box[0] >= column[0] - _SAME_ROW and box[2] <= column[1] + _SAME_ROW),
                               default=column[1]))
    # 切开以后的下一行是新一段的第一行：第一行可以比折下来的几行靠左（悬挂缩进的参考文献、编号列表）。
    # 反馈 #34 第 35 页：pdf2docx 把上一条文献的末行和「121. Ostrom … Patterns of」「Metropolitan Policing…」
    # 拼成一段，以前只认整段的第一行，第 121 条的第二行缩进了就当成另起一行，书名劈成两半各译一次
    # 上一行在句末结束、下一行以编号开头的，是另一条（第 33 页「155. … Harvard University Press.」排满了，
    # 下面紧跟着「156. Shivakoti …」）
    # 缩进下去的下一行，上一行说完了一句（又不是一条的编号行）的，是首行缩进的下一段（讲义第 24 页
    # 「(Recall … when A is true.)」下面缩进的「Imagine that…」）
    texts = _line_texts(paragraph, where, lines)
    cut: set[int] = set()
    for number in range(1, len(lines)):
        above, below = lines[number - 1][1], lines[number][1]
        indented = below.left > above.left + _SAME_ROW
        if (new_item(texts[number - 1], texts[number])
                or (indented and not wrapped_text(texts[number - 1], texts[number], hanging_head=True))
                or not _wrapped(above, below, right, number == 1 or number - 1 in cut)):
            cut.add(number)
    origin_top = _origin_top(located)
    if not cut or origin_top is None or paragraph.getparent() is None:
        return False, True, widest
    _gaps_to_tabs(paragraph, where, start, reverse, chars, lines, column[0])
    # 原来固定行高比字高的部分在字上面：行高改成字高以后，第一行往下挪回原来的位置
    spacing = paragraph.find(f"{_W}pPr/{_W}spacing")
    if spacing is not None and spacing.get(f"{_W}lineRule") == "exact":
        first = lines[0][1]
        origin_top -= max(0.0, _number(spacing.get(f"{_W}line")) - (first.bottom - first.top))
    return _reorder_cell(paragraph.getparent(), located, [cut], origin_top, column[0]) is not None, True, widest


def restore_line_order(docx_path: Path, pdf_path: Path) -> int:
    """交错摆放的表格（证明表）、一行一行摆的正文段（算法框）按原文一行一段重排，返回重排了几处。"""
    try:
        from core.formats.pdf.pdf_component import require_fitz

        fitz = require_fitz()
    except Exception:  # noqa: BLE001 - no PyMuPDF: leave the tables as converted
        return 0
    from docx import Document

    doc = Document(str(docx_path))
    groups = page_groups(doc.element.body)
    try:
        pdf = fitz.open(pdf_path)
    except Exception as exc:  # noqa: BLE001 - unreadable PDF: nothing to compare with
        logger.info(f"[PDF] 打不开原 PDF 对照表格里的行：{exc!r}")
        return 0
    changed = 0
    pages = []
    with pdf:
        if len(groups) != len(pdf):
            return 0
        for page_index, group in enumerate(groups):
            count = _restore_page(group, pdf[page_index], doc, fitz)
            if count:
                pages.append(str(page_index + 1))
                changed += count
    if changed:
        doc.save(str(docx_path))
        logger.info(f"[PDF] 第 {'、'.join(pages)} 页共 {changed} 处一行一行摆的字按原文一行一段重排")
    return changed
