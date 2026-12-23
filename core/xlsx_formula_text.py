"""公式里写死的文字，对不上译完的单元格时列出来（只列，不改公式也不改译文）。

``COUNTIF(B:B,"合格")`` 数的是「合格」，单元格译成「合格\\nPass」以后，重新计算就变成 0。
写单元格时记下哪些格子改了、留下了哪些公式，写完以后逐条核对。
为了不误报，只看「拿文字去比」的位置：``=``、``<>`` 的一边，和条件、查找函数的条件参数。
``IF(A1>5,"合格","不合格")`` 里的「合格」是算出来的结果，不受影响，不报。比的是哪些格子能从
公式里看出来时，那里面要真有这样一格才报；看不出来（自定义名称、表格列名、函数算出来的）时，
工作簿里有这样一格就报。公式格没存着算出来的值时不知道它显示什么，和它比的也报。
"""

from __future__ import annotations

import re
import time
from bisect import bisect_left, insort
from collections.abc import Iterator
from functools import lru_cache
from typing import Any, NamedTuple

from loguru import logger
from openpyxl.formula import Tokenizer
from openpyxl.utils.cell import get_column_letter, range_boundaries

REVIEW_CATEGORY_FORMULA_TEXT = "formula_text_mismatch"

_LITERAL_RE = re.compile(r'"((?:[^"]|"")*)"')
_CRITERIA_OPERATOR_RE = re.compile(r"^(?:<>|<=|>=|=|<|>)")
_REFERENCE_RE = re.compile(r"\$?[A-Za-z]{1,3}(?:\$?\d+|:\$?[A-Za-z]{1,3})\b|\$?\d+:\$?\d+")
#: 一张表最多逐条列这么多，其余合成一项。
_MAX_ITEMS_PER_SHEET = 30
_MAX_ROW, _MAX_COL = 1_048_576, 16_384

#: 条件函数：（条件范围, 条件）这样的一对从第几个参数开始；``False`` 表示只有开头一对。
_CRITERIA_PAIRS = {
    "COUNTIF": (0, False), "SUMIF": (0, False), "AVERAGEIF": (0, False),
    "COUNTIFS": (0, True), "SUMIFS": (1, True), "AVERAGEIFS": (1, True),
    "MAXIFS": (1, True), "MINIFS": (1, True),
}  # fmt: skip
#: 查找函数：第一个参数是要找的文字，第二个是在哪里找。值是认不认 ``*``、``?``。
_LOOKUPS = {"VLOOKUP": True, "HLOOKUP": True, "MATCH": True, "LOOKUP": False, "XLOOKUP": True, "XMATCH": True}

#: （分表名, 首列, 首行, 末列, 末行, 填充时列会不会跟着走, 行会不会跟着走）
Region = tuple[str, int, int, int, int, bool, bool]
#: 分表名 →（行, 列）→ 文字
SheetTexts = dict[str, dict[tuple[int, int], str]]
#: （分表名, 行, 列）
_Place = tuple[str, int, int]
#: 分表名（小写）→ 列 → 从上到下的行号
_Index = dict[str, dict[int, list[int]]]


class _Formula(NamedTuple):
    sheet: str
    row: int
    col: int
    text: str
    #: 共用这条公式的格子一共占几行、几列（不是共用公式时 1、1）。
    rows: int
    cols: int


class _Use(NamedTuple):
    """公式里拿来比的一处文字。``regions`` 是和它比的格子，``None`` 表示看不出来。"""

    literal: str
    regions: tuple[Region, ...] | None
    wildcard: bool = False


class FormulaTextCheck:
    def __init__(self, originals: SheetTexts | None, *, seconds: float = 20.0) -> None:
        #: 续译时原文件里各格的文字：写入源是上次的成品，已经译过的格子只有和原文件比才看得出来。
        #: 不是续译时是空的，``None`` 表示该有却读不了。
        self._originals = originals
        self._seconds, self._deadline = seconds, 0.0
        self._formulas: list[_Formula] = []
        self._shared: dict[tuple[str, str], _Formula] = {}
        #: 原来的文字（小写）→ 这样的格子。
        self._cells: dict[str, list[_Place]] = {}
        #: 不知道会不会跟着译文变的公式格：没存着算出来的值，或显示的文字公式里也写了。
        self._doubtful: list[tuple[_Place, _Formula, set[str] | None]] = []
        self._references: dict[str, tuple[Region, ...] | None] = {}
        #: 译过的文字（小写）→ 写成了什么；同一句在不同格子里可以译得不一样。
        self._changed: dict[str, list[str]] = {}
        self._indexes: dict[tuple[str, bool], _Index] = {}

    def cell(
        self, sheet: str, row: int, col: int, element: Any, before: str | None, after: str | None, computed: bool = True
    ) -> None:
        """写完的一格。``element`` 是公式；``before``、``after`` 是写入前后显示的文字；``computed``：存着算出来的值。"""
        old = (self._originals or {}).get(sheet, {}).get((row, col))
        if element is not None and before == after:
            # 续译时原文件里没存着值、上次的成品却算出了文字：原来显示什么也不知道
            computed = computed and not (self._originals and after and not old)
            self._formula((sheet, row, col), element, {text for text in (old, after) if text}, computed)
            return
        old = old or before
        if old and after is not None and old.casefold() != after.casefold():
            self._cells.setdefault(old.casefold(), []).append((sheet, row, col))
            if after not in (news := self._changed.setdefault(old.casefold(), [])):
                news.append(after)

    def _formula(self, place: _Place, element: Any, shown: set[str], computed: bool) -> None:
        """留在成品里的一条公式；``shown`` 是它原来和现在显示的文字（算出来是数字时是空的）。"""
        text = element.text or ""
        sheet, row, col = place
        shared = (sheet, element.get("si") or "") if element.get("t") == "shared" else None
        box = (_boundaries(str(element.get("ref") or "")) if shared else None) or (1, 1, 1, 1)
        formula = _Formula(sheet, row, col, text, box[3] - box[1] + 1, box[2] - box[0] + 1)
        if shared:
            formula = self._shared[shared] = formula if text else self._shared.get(shared, formula)
        if '"' in text:
            self._formulas.append(formula)
        # 直接引用别处文字的公式格（=Sheet1!A1）：那一格译了，它重新计算后也跟着变。
        words = {word.casefold() for word in shown}
        own = {word for word in words if f'"{word}"' in formula.text.casefold()}
        for word in words - own:
            self._cells.setdefault(word, []).append(place)
        if own or not computed:
            self._doubtful.append((place, formula, own if computed else None))

    def findings(self) -> list[dict[str, str]]:
        """每条公式一项，形状和 ``review_positions`` 一样；每张表条数有上限，超过的和没核对完的各合成一项。"""
        blind = self._originals is None
        if not self._changed and not blind:
            return []
        self._deadline = time.monotonic() + self._seconds
        groups: dict[tuple, tuple[_Formula, list[str], int]] = {}
        unsure, unchecked = [], []
        for index, formula in enumerate(self._formulas):
            try:
                self._check_time()
                if not blind and not self._worth_parsing(formula.text):
                    continue
                uses = [use for use in _uses(formula.text) if use.regions != ()]
                hits = list(dict.fromkeys(use.literal for use in uses if self._breaks(use, formula)))
            except TimeoutError:
                unchecked = self._formulas[index:]
                break
            if hits:
                key = (formula.sheet, _REFERENCE_RE.sub("#", formula.text))
                first, words, count = groups.get(key, (formula, [], 0))
                words.extend(word for word in hits if word not in words)
                groups[key] = (first, words, count + formula.rows * formula.cols)
            elif blind and uses:
                unsure.append(formula)
        items: list[dict[str, str]] = []
        for sheet in dict.fromkeys(sheet for sheet, _ in groups):
            found = [group for (name, _), group in groups.items() if name == sheet]
            items.extend(_finding(*group) for group in found[:_MAX_ITEMS_PER_SHEET])
            if (rest := len(found) - _MAX_ITEMS_PER_SHEET) > 0:
                items.append(_item(found[-rest][0], f"这张表还有 {rest} 条公式也是这样，没有逐条列出。公式未改，请核对。"))
        if unsure:
            items.append(_item(unsure[0], f"读不了原文件，有 {len(unsure)} 条公式里的文字无法核对是否受翻译影响，请核对。"))
        if unchecked:
            items.append(_item(unchecked[0], f"公式太多，还有 {len(unchecked)} 条公式里的文字没有核对，请核对。"))
        return items

    def _check_time(self) -> None:
        if time.monotonic() > self._deadline:
            raise TimeoutError

    def _worth_parsing(self, text: str) -> bool:
        words = (_CRITERIA_OPERATOR_RE.sub("", word.replace('""', '"')).casefold() for word in _LITERAL_RE.findall(text))
        return any(word in self._changed or "*" in word or "?" in word for word in words)

    def _breaks(self, use: _Use, formula: _Formula) -> bool:
        index = self._index(use.literal.casefold(), use.wildcard and re.search(r"[*?]", use.literal) is not None)
        return bool(index) and self._touches(index, use.regions, formula)

    @staticmethod
    def _touches(index: _Index, regions: tuple[Region, ...] | None, formula: _Formula) -> bool:
        for sheet, first_col, first_row, last_col, last_row, cols_move, rows_move in regions or ():
            last_col += formula.cols - 1 if cols_move else 0
            last_row += formula.rows - 1 if rows_move else 0
            columns = index.get((sheet or formula.sheet).casefold(), {})
            for col in columns if len(columns) <= last_col - first_col else range(first_col, last_col + 1):
                if first_col <= col <= last_col and (rows := columns.get(col)):
                    at = bisect_left(rows, first_row)
                    if at < len(rows) and rows[at] <= last_row:
                        return True
        return regions is None

    def _index(self, word: str, wildcard: bool) -> _Index:
        """和这个条件比、译完就对不上的格子，连同可能跟着它们变的公式格。同一个条件只整理一遍。"""
        key = (word, wildcard)
        if key not in self._indexes:
            index: _Index = {}
            wanted = self._matching(word) if wildcard else [word] if word in self._changed else []
            for sheet, row, col in sorted(place for old in wanted for place in self._cells[old]):
                index.setdefault(sheet.casefold(), {}).setdefault(col, []).append(row)
            left = [item for item in self._doubtful if wanted and (item[2] is None or not item[2].isdisjoint(wanted))]
            before = -1
            while before != len(left):  # 公式格可以一格引用一格，直到没有新的跟着变
                before, waiting, left = len(left), left, []
                for item in waiting:
                    self._check_time()
                    if self._touches(index, self._reads(item[1].text), item[1]):
                        sheet, row, col = item[0]
                        insort(index.setdefault(sheet.casefold(), {}).setdefault(col, []), row)
                    else:
                        left.append(item)
            self._indexes[key] = index
        return self._indexes[key]

    def _reads(self, text: str) -> tuple[Region, ...] | None:  # 一个引用都没有时是空的
        if text not in self._references:
            tokens = _tokens(text)
            known = not any(token.subtype == "RANGE" or token.value.upper() == "INDIRECT(" for token in tokens)
            self._references[text] = () if known else _regions(tokens)
        return self._references[text]

    def _matching(self, word: str) -> list[str]:
        """译之前合乎通配条件、译完不合的文字。"""
        pattern, found = _wildcard(word), []
        for count, (old, news) in enumerate(self._changed.items()):
            if count % 256 == 0:
                self._check_time()
            if pattern.fullmatch(old) and not all(pattern.fullmatch(new.casefold()) for new in news):
                found.append(old)
        return found


def _finding(formula: _Formula, words: list[str], count: int) -> dict[str, str]:
    quoted = "」「".join([*words[:5], "…"] if len(words) > 5 else words)
    text = f"公式里写死的文字「{quoted}」对应的单元格已翻译，重新计算后结果会变。"
    return _item(formula, text + (f"同样的公式共 {count} 格，公式未改，请核对。" if count > 1 else "公式未改，请核对。"))


def _item(formula: _Formula, action: str) -> dict[str, str]:
    where = {"worksheet": formula.sheet, "cell": f"{get_column_letter(formula.col)}{formula.row}", "excerpt": f"={formula.text}"}
    return {**where, "category": REVIEW_CATEGORY_FORMULA_TEXT, "severity": "needs_review", "action": action}


def _wildcard(pattern: str) -> re.Pattern[str]:
    """``*`` 之间的每一段取最靠前的一处、不回头再试，长文字上也不会越试越慢。"""
    pieces = [""]
    for part in re.findall(r"~[*?~]|[*?]|[^*?~]+|~", pattern):
        if part == "*":
            pieces.append("")
        else:
            pieces[-1] += "." if part == "?" else re.escape(part[1:] if len(part) == 2 and part[0] == "~" else part)
    if len(pieces) > 1:
        pieces[1:] = [*(f"(?>.*?{piece})" for piece in pieces[1:-1] if piece), f".*{pieces[-1]}"]
    return re.compile("".join(pieces), re.DOTALL)


# ── 从公式里找「拿文字去比」的位置 ────────────────────────────────────────────


def _tokens(text: str) -> list:
    try:
        return [token for token in Tokenizer(f"={text}").items if token.type != "WHITE-SPACE"]
    except Exception as exc:  # noqa: BLE001 - 认不出的公式不报，不能连累写入
        logger.debug(f"公式认不出来，不核对里面的文字：{exc!r}")
        return []


def _uses(text: str) -> Iterator[_Use]:
    tokens = _tokens(text)
    closing = _pairs(tokens)
    opening = {end: start for start, end in closing.items()}
    for start, token in enumerate(tokens):
        if token.subtype == "TEXT":
            end = start
        elif token.type == "ARRAY" and token.subtype == "OPEN":
            end = closing.get(start, start)
        else:
            continue
        left, right = _infix(tokens, start - 1) in ("=", "<>"), _infix(tokens, end + 1) in ("=", "<>")
        if left or right:
            regions = _operand(tokens, start - 2, opening, -1) if left else _operand(tokens, end + 2, closing, 1)
            for word in _words(tokens, start, end):
                yield _Use(word, regions)
    for start, token in enumerate(tokens):
        if token.type == "FUNC" and token.subtype == "OPEN":
            yield from _function_uses(tokens, start, closing)


def _function_uses(tokens: list, start: int, closing: dict[int, int]) -> Iterator[_Use]:
    name = tokens[start].value[:-1].upper().removeprefix("_XLFN.")
    args = _arguments(tokens, start, closing)
    last = len(args) - 1
    if name in _CRITERIA_PAIRS:
        first, repeated = _CRITERIA_PAIRS[name]
        pairs = [(index, index + 1) for index in range(first, last if repeated else min(first + 1, last), 2)]
    elif name == "SWITCH":
        pairs = [(0, index) for index in range(1, last, 2)]
    else:
        pairs = [(1, 0)] if name in _LOOKUPS and last else [(0, 1), (1, 0)] if name == "EXACT" and last == 1 else []
    for where, what in pairs:
        regions = _regions(tokens[args[where][0] : args[where][1]])
        for word in _words(tokens, args[what][0], args[what][1] - 1):
            if name in _CRITERIA_PAIRS:
                word = _CRITERIA_OPERATOR_RE.sub("", word)
            yield _Use(word, regions, wildcard=name in _CRITERIA_PAIRS or _LOOKUPS.get(name, False))


def _infix(tokens: list, index: int) -> str:
    return tokens[index].value if 0 <= index < len(tokens) and tokens[index].type == "OPERATOR-INFIX" else ""


def _words(tokens: list, start: int, end: int) -> list[str]:
    """``tokens[start..end]`` 里的文字；拼起来的不算。"""
    if any(token.value == "&" for token in tokens[start : end + 1]):
        return []
    return [token.value[1:-1].replace('""', '"') for token in tokens[start : end + 1] if token.subtype == "TEXT"]


def _pairs(tokens: list) -> dict[int, int]:
    stack, pairs = [], {}
    for index, token in enumerate(tokens):
        if token.subtype == "OPEN":
            stack.append(index)
        elif token.subtype == "CLOSE" and stack:
            pairs[stack.pop()] = index
    return pairs


def _arguments(tokens: list, start: int, closing: dict[int, int]) -> list[tuple[int, int]]:
    """函数各参数的起止位置（不含末尾）。"""
    cuts, index, end = [start], start + 1, closing.get(start, len(tokens))
    while index < end:
        if tokens[index].type == "SEP" and tokens[index].subtype == "ARG":
            cuts.append(index)
        index = closing.get(index, index) + 1
    return [(begin + 1, stop) for begin, stop in zip(cuts, [*cuts[1:], end], strict=True)]


def _operand(tokens: list, index: int, pairs: dict[int, int], step: int) -> tuple[Region, ...] | None:
    """比较符号另一边的那个量指向哪些格子。"""
    if not 0 <= index < len(tokens):
        return None
    other = pairs.get(index, index)
    if _infix(tokens, other + step) == "&":
        return ()  # 拼起来的文字，和单独一格的译文无关
    return _regions(tokens[min(index, other) : max(index, other) + 1])


def _regions(tokens: list) -> tuple[Region, ...] | None:
    regions: list[Region] = []
    for token in tokens:
        if token.value.upper() in ("OFFSET(", "INDIRECT("):
            return None  # 指到哪一格要算了才知道
        if token.type != "OPERAND" or token.subtype != "RANGE":
            continue
        sheet, _, ref = token.value.rpartition("!")
        if sheet.startswith("'") and sheet.endswith("'"):
            sheet = sheet[1:-1].replace("''", "'")
        if "[" in sheet:
            continue  # 别的工作簿，这次没有翻译
        box = _boundaries(ref)
        if box is None or ":" in sheet:
            return None
        corner = ref.rpartition(":")[2]
        regions.append((sheet, *box, not corner.startswith("$"), "$" not in corner[1:]))
    # 一个引用都没有（TODAY() 之类）也看不出比的是哪一格
    return tuple(regions) if regions or any("[" in token.value for token in tokens) else None


@lru_cache(maxsize=4096)
def _boundaries(ref: str) -> tuple[int, int, int, int] | None:
    try:
        first_col, first_row, last_col, last_row = range_boundaries(ref.rstrip("#"))
    except (ValueError, TypeError):
        return None
    return first_col or 1, first_row or 1, last_col or _MAX_COL, last_row or _MAX_ROW

