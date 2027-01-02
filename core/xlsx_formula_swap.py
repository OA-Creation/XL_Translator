"""公式里写死的文字跟着单元格的译文换：``COUNTIF(B:B,"合格")`` → ``COUNTIF(B:B,"Pass")``。

只有换完以后结果一定不变才换，其余返回「没把握」，由 ``core.xlsx_formula_text`` 列入需复核：

* 文字处在认得的比较位置（``_calls``、``_comparisons``），比较的是普通的格子引用；
* 逐格核对比较范围：原来等于这段文字的格写完都等于新文字，原来不等于的写完也都不等于
  （两个原文译成同一个词时会多数）；
* 比较的范围里没有显示文字（包括空文字）的公式，和空文字、数字比的也一样；
* 公式里别的引用不碰译过的文字（``LEN(A2)``、``LEFT(A2,3)="三年级"`` 的结果也会跟着译文变）；
* 公式读到的格里，没有结果会跟着译文变的公式（直接或间接读了译过的文字，见 ``_settle``）。

换成那一格写完以后的整格文字：双语时是「原文⏎译文」。分词用 openpyxl 的 Tokenizer。
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, insort
from collections import defaultdict
from collections.abc import Callable
from typing import Any, NamedTuple

from openpyxl.formula import Tokenizer
from openpyxl.utils.cell import column_index_from_string, range_boundaries

MAX_ROW, MAX_COL = 1_048_576, 16_384
#: Excel 的上限：公式里一段文字 255 字，一条公式 8192 字。
MAX_LITERAL_LEN, MAX_FORMULA_LEN = 255, 8192
#: 数组公式的区域超过这么多格就不逐格记，整本工作簿都不换。
_MAX_ARRAY_CELLS = 10_000
#: 公式一条引一条，最多顺着找这么多遍，再长的都当会变。
_MAX_ROUNDS = 50

_REF_RE = re.compile(
    r"(?:(?P<sheet>'(?:[^']|'')+'|[^'!:\[\]]+)!)?"
    r"(\$?)([A-Za-z]{1,3})(\$?)(\d+)(?::(\$?)([A-Za-z]{1,3})(\$?)(\d+))?"
)
_COLUMNS_RE = re.compile(r"(?:(?P<sheet>'(?:[^']|'')+'|[^'!:\[\]]+)!)?(\$?)([A-Za-z]{1,3}):(\$?)([A-Za-z]{1,3})")
_ROWS_RE = re.compile(r"(?:(?P<sheet>'(?:[^']|'')+'|[^'!:\[\]]+)!)?(\$?)(\d+):(\$?)(\d+)")
#: 名称指的地方要写死（带 ``$``）才认：不带的从哪一格用就指到哪里。
_FIXED_RE = re.compile(r"(?:'(?:[^']|'')+'|[^'!:\[\],()\s]+)!(?:\$[A-Za-z]{1,3}\$\d+(?::\$[A-Za-z]{1,3}\$\d+)?|\$[A-Za-z]{1,3}:\$[A-Za-z]{1,3}|\$\d+:\$\d+)")
_CRITERION_RE = re.compile(r"(<>|=)?(.*)", re.DOTALL)
#: 条件和查找值里有特殊含义的写法：通配符、开头的比较符号。
_SPECIAL_RE = re.compile(r"[*?~]|^\s*[<>=]")
_NUMBER_CRITERION_RE = re.compile(r"[<>=]*\s*-?[\d.,]+%?")
#: 单元格里 ``_x000a_`` 这样的转义和控制符，公式里的写法不一定一样。
_ESCAPED_RE = re.compile(r"_x[0-9A-Fa-f]{4}_|[\x00-\x09\x0b-\x1f]")
_LOGICAL = frozenset("true false vrai faux wahr falsch verdadero falso vero verdadeiro".split())
#: 带数字时会被 Excel 当成日期、时间的词（各语言月份名的开头）。
_DATE_WORD_RE = re.compile(
    r"(?:jan|feb|fév|fev|mar|mär|apr|avr|abr|may|mai|mag|jun|jui|giu|jul|lug|aug|aoû|aou|ago|sep|set|oct|okt|ott|out|nov|"
    r"dec|déc|dez|dic|ene|gen|янв|фев|мар|апр|мая|май|июн|июл|авг|сен|окт|ноя|дек|am$|pm$|e$|de$|[年月日时時分秒上下午]+$)"
)
#: 精确查找：（一共几个参数, 最后一个参数的写法, 只比范围的哪一边）。LibreOffice 把 FALSE 存成 ``FALSE()``。
_EXACT = {"0", "FALSE", "FALSE("}
#: 只看数字或只看空不空的函数：格里的文字译成什么都不影响结果（格里的公式变了仍会影响）。
_IGNORES_TEXT = frozenset(
    "SUM AVERAGE MIN MAX PRODUCT COUNT COUNTA COUNTBLANK SUBTOTAL ROW ROWS COLUMN COLUMNS".split()
)
#: 条件统计函数里拿来求和、求平均的是第几个参数。
_SUMMED = {"SUMIF": 2, "AVERAGEIF": 2, "SUMIFS": 0, "AVERAGEIFS": 0, "MAXIFS": 0, "MINIFS": 0}
#: 引用写在文字里、或者会落到别的格上的函数：看不出读了哪些格。
_INDIRECT = frozenset("INDIRECT OFFSET FORMULATEXT CELL GETPIVOTDATA EVALUATE".split())
_LOOKUPS = {"MATCH": (3, {"0"}, None), "VLOOKUP": (4, _EXACT, "column"), "HLOOKUP": (4, _EXACT, "row")}


class Area(NamedTuple):
    sheet: str
    first_row: int
    first_col: int
    last_row: int
    last_col: int


class _Use(NamedTuple):
    """一段文字和哪个范围比。``edge``：只比范围的第一列（column）或第一行（row）。"""

    at: int  # 范围是第几个记号
    reference: str
    edge: str | None
    criterion: bool


def tokens_of(formula: str) -> list | None:
    try:
        return Tokenizer("=" + formula).items
    except Exception:  # noqa: BLE001 - 分词器认不出的公式一律当没把握，不能让写入失败
        return None


def is_text(token) -> bool:
    return token.type == "OPERAND" and token.subtype == "TEXT"


def text_of(token) -> str:
    return token.value[1:-1].replace('""', '"')


def _is_range(token) -> bool:
    return token.type == "OPERAND" and token.subtype == "RANGE"


def _exact(text: str) -> str:
    """Excel 判断相等的口径：不分大小写，空格、全角半角都算不同。"""
    return text.lower()


def _loose(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _looks_like_value(text: str) -> bool:
    """会不会被 Excel 当成数字、日期或逻辑值去比。宁可多认。"""
    words = re.findall(r"[^\W\d_]+", text.casefold())
    if not any(char.isdigit() for char in text):
        return text.strip().casefold() in _LOGICAL or text.lstrip().startswith("#")
    return all(_DATE_WORD_RE.match(word) for word in words)


class _Rows:
    """按分表、列记下的行号，查「这个范围里有没有」。"""

    def __init__(self) -> None:
        self._columns: dict[int, list[tuple[int, str]]] = defaultdict(list)
        self._sorted = False

    def add(self, row: int, col: int, text: str = "") -> None:
        rows = self._columns[col]
        if self._sorted and rows and (row, text) < rows[-1]:
            insort(rows, (row, text))
        else:
            rows.append((row, text))

    def sort(self) -> None:
        for rows in self._columns.values():
            rows.sort()
        self._sorted = True

    def first_in(self, area: Area) -> str | None:
        if not self._sorted:
            self.sort()
        for col, rows in self._columns.items():
            if area.first_col <= col <= area.last_col:
                index = bisect_left(rows, (area.first_row, ""))
                if index < len(rows) and rows[index][0] <= area.last_row:
                    return rows[index][1]
        return None


class _Kept(NamedTuple):
    """译完还留着的一条公式。``cells``：用这条公式的全部格。"""

    sheet: str
    row: int
    col: int
    text: str
    filled: Area | None
    cells: list[tuple[int, int]]


class SwapPlanner:
    def __init__(self) -> None:
        #: 软件自己生成的「_原文」分表，内容和原文件一样：和它们比的文字不用换。
        self.untouched: set[str] = set()
        self._sheets: dict[str, str] = {}
        #: （只在哪张分表里有效，整本都有效时是空的；名称）→ 指的地方
        self._names: dict[tuple[str, str], str] = {}
        #: ``core.xlsx_tables.TableSync.area``：``表1[数量]`` 读的是哪些格。
        self.tables: Callable[[str, int, int], tuple[str, int, int, int, int] | None] = lambda *_: None
        #: （分表, 宽松写法）→ 写入前、写入后是这段文字的格：(行, 列, 写入前, 写入后)
        self._before: dict[tuple[str, str], list[tuple[int, int, str, str]]] = defaultdict(list)
        self._after: dict[tuple[str, str], list[tuple[int, int, str, str]]] = defaultdict(list)
        #: 显示文字（包括空文字）或没有存结果的公式格。
        self._live: dict[str, _Rows] = defaultdict(_Rows)
        #: 译文里像数字、日期的格：和数字比的条件会数到它们。
        self._valuelike: dict[str, _Rows] = defaultdict(_Rows)
        self._kept: list[_Kept] = []
        self._shared: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
        self._masters: set[tuple[str, str]] = set()
        #: 重算结果可能跟着译文变的公式格，用到时才算；``_blind``：有看不清范围的公式，一律当会变。
        self._unstable: dict[str, _Rows] | None = None
        self._blind = False
        self._translated: dict[str, _Rows] = defaultdict(_Rows)
        self._hits: dict[tuple[str, str], _Rows] = {}
        self._wrong: dict[tuple[str, str, str], _Rows] = {}

    def sheet(self, name: str, *, untouched: bool = False) -> None:
        self._sheets[name.casefold()] = name
        if untouched:
            self.untouched.add(name)

    def name(self, name: str, reference: str, sheet: str = "") -> None:
        """定义的名称。``sheet``：只在这张分表里有效。认不出指哪里的也记下，不能误用整本有效的同名名称。"""
        self._names[sheet, name.casefold()] = reference if _FIXED_RE.fullmatch(reference) else ""

    def text_cell(self, sheet: str, row: int, col: int, before: str, after: str) -> None:
        cell = (row, col, before, after)
        self._before[sheet, _loose(before)].append(cell)
        self._after[sheet, _loose(after)].append(cell)
        if before != after:
            self._translated[sheet].add(row, col)
            if _looks_like_value(before) or _looks_like_value(after):
                self._valuelike[sheet].add(row, col)

    def kept_formula(self, sheet: str, row: int, col: int, element: Any, filled: Area | None, *, shows_text: bool) -> None:
        """译完还留着的公式格，不管公式里有没有文字。"""
        if shows_text:
            self._live[sheet].add(row, col)
        kind, cells = element.get("t"), [(row, col)]
        if kind == "shared":
            key = (sheet, element.get("si") or "")
            cells = self._shared[key]
            cells.append((row, col))
            if not element.text:
                return
            if filled is None:  # 认不出用在哪些格
                self._blind = True
            self._masters.add(key)
        elif kind not in (None, "normal"):  # 数组公式、模拟运算表：区域里别的格没有公式
            area = area_of(sheet, element.get("ref"))
            if area is None or (area.last_row - area.first_row + 1) * (area.last_col - area.first_col + 1) > _MAX_ARRAY_CELLS:
                self._blind = True
                return
            cells = [(r, c) for r in range(area.first_row, area.last_row + 1) for c in range(area.first_col, area.last_col + 1)]
            for cell in cells:
                self._live[sheet].add(*cell)
        self._kept.append(_Kept(sheet, row, col, element.text or "", filled, cells))

    def replacements(
        self, sheet: str, row: int, col: int, tokens: list, concerns: Callable[[str], bool], filled: Area | None
    ) -> dict[int, tuple[str, str]] | None:
        """要换的文字：记号序号 →（原来的文字, 新文字）；有一处没把握就是 ``None``。

        ``concerns``：这段文字和某个译过的格子有没有关系，没关系的不看。
        ``filled``：成片填充、共用这一条公式的区域。
        """
        if sheet in self.untouched and self._reads_untouched_only(tokens, sheet, row, col, filled):
            return {}
        calls = _calls(tokens)
        if calls is None:
            return None
        lookups, ignored, returned = calls
        uses = {**_comparisons(tokens), **lookups}
        compared = {use.at for use in uses.values()}
        areas = self._areas(tokens, ignored, sheet, row, col, filled)
        if areas is None or any(self._result_may_change(area) for area in areas.values()):
            return None
        for index, area in areas.items():
            if index in compared and self._live[area.sheet].first_in(area) is not None:
                return None
            if index in ignored or (index in compared and index not in returned):
                continue
            if edge := returned.get(index):
                area = self._area(_Use(index, tokens[index].value, edge[0], False), sheet, row, col, filled)
                if area is None:
                    return None
                area = _shifted(area, *edge)
            if any(rows[area.sheet].first_in(area) is not None for rows in (self._translated, self._live)):
                return None
        result: dict[int, tuple[str, str]] = {}
        for index, token in enumerate(tokens):
            if not is_text(token):
                continue
            word = text_of(token)
            use = uses.get(index)
            area = self._area(use, sheet, row, col, filled) if use else None
            if not concerns(word):
                if use is None or self._unaffected(use, area, word):
                    continue
                return None
            if use is None or area is None:
                return None
            operator, bare = "", word
            if use.criterion and (match := _CRITERION_RE.fullmatch(word)):
                operator, bare = match.group(1) or "", match.group(2)
            new = self._new_text(area, bare)
            if new is None:
                return None
            if new == bare:
                continue
            written = (operator + new).replace('"', '""')
            if len(written.encode("utf-16-le")) // 2 > MAX_LITERAL_LEN or _ESCAPED_RE.search(bare + new):
                return None
            if use.criterion and any(_SPECIAL_RE.search(text) or _looks_like_value(text) for text in (bare, new)):
                return None
            result[index] = (word, operator + new)
        return result

    def _areas(
        self, tokens: list, ignored: dict[int, int | None], sheet: str, row: int, col: int, filled: Area | None
    ) -> dict[int, Area] | None:
        """公式里每个引用（记号序号）读的是哪些格；有一个认不出来（别的工作簿、没定义的名称）就是 ``None``。"""
        areas: dict[int, Area] = {}
        for index, token in enumerate(tokens):
            if _is_range(token):
                if (area := self._area(_Use(index, token.value, None, False), sheet, row, col, filled)) is None:
                    return None
                areas[index] = area
        for index, shape in ignored.items():  # SUMIF(A1:A9,"x",C1) 加的是 C1:C9
            if shape in areas and index in areas:
                area, like = areas[index], areas[shape]
                areas[index] = area._replace(
                    last_row=max(area.last_row, area.first_row + like.last_row - like.first_row),
                    last_col=max(area.last_col, area.first_col + like.last_col - like.first_col),
                )
        return areas

    def _result_may_change(self, area: Area) -> bool:
        """范围里有没有重算结果会跟着译文变的公式。"""
        if self._unstable is None:
            self._unstable = defaultdict(_Rows)
            self._settle(self._unstable)
        return self._blind or self._unstable[area.sheet].first_in(area) is not None

    def _settle(self, unstable: dict[str, _Rows]) -> None:
        """找出结果会变的公式：读了译过的文字的、认不出读了哪些格的，以及读了这些公式的。"""

        def changes(formula: _Kept) -> None:
            for cell in formula.cells:
                unstable[formula.sheet].add(*cell)

        for key, cells in self._shared.items():
            if key not in self._masters:  # 找不到共用的那条公式
                self._kept.append(_Kept(key[0], *cells[0], "#REF!(", None, cells))
        waiting: list[tuple[_Kept, list[Area]]] = []
        for formula in self._kept:
            tokens = tokens_of(formula.text)
            calls = _calls(tokens) if tokens else None
            areas = self._areas(tokens, calls[1], formula.sheet, formula.row, formula.col, formula.filled) if tokens and calls else None
            if areas is None or calls is None or any(
                index not in calls[1] and self._translated[area.sheet].first_in(area) is not None for index, area in areas.items()
            ):
                changes(formula)
            elif areas:
                waiting.append((formula, list(areas.values())))
        for _ in range(_MAX_ROUNDS):
            rest = []
            for formula, areas in waiting:
                if any(unstable[area.sheet].first_in(area) is not None for area in areas):
                    changes(formula)
                else:
                    rest.append((formula, areas))
            if len(rest) == len(waiting):
                return
            waiting = rest
        for formula, _areas in waiting:
            changes(formula)

    def _reads_untouched_only(self, tokens: list, sheet: str, row: int, col: int, filled: Area | None) -> bool:
        """「_原文」分表里的公式只读没译的分表，读到的公式也不会变：结果不会变。"""
        for index, token in enumerate(tokens):
            if token.type == "FUNC" and _function(token) in _INDIRECT:
                return False
            if _is_range(token):
                area = self._area(_Use(index, token.value, None, False), sheet, row, col, filled)
                if area is None or area.sheet not in self.untouched or self._result_may_change(area):
                    return False
        return True

    def _unaffected(self, use: _Use, area: Area | None, word: str) -> bool:
        """同一条公式里不用换的条件：范围里的格译了以后，符合它的还是原来那些。"""
        if area is None or self._live[area.sheet].first_in(area) is not None:
            return False
        bare = word.removeprefix("<>") if use.criterion else word
        if not bare.strip():
            return True  # 译文不会是空的
        if use.criterion and _NUMBER_CRITERION_RE.fullmatch(bare):
            return self._valuelike[area.sheet].first_in(area) is None
        if use.criterion and _SPECIAL_RE.search(bare.removeprefix("=")):
            return False
        bare = bare.removeprefix("=") if use.criterion else bare
        return self._wrong_of(area.sheet, bare, bare).first_in(area) is None

    def _new_text(self, area: Area, word: str) -> str | None:
        """范围里原来是 ``word`` 的格现在都是什么；有一格对不上就是 ``None``。"""
        if area.sheet in self.untouched:
            return word
        hits = self._hits_of(area.sheet, word)
        new = hits.first_in(area)
        if new is None:
            # 这一行暂时不是这段文字（整列填充的公式每行比自己那一格）：看同一列。
            area = area._replace(first_row=1, last_row=MAX_ROW)
            new = hits.first_in(area)
        if new is None or self._live[area.sheet].first_in(area) is not None:
            return None
        if self._wrong_of(area.sheet, word, new).first_in(area) is not None:
            return None
        return word if _exact(new) == _exact(word) else new

    def _hits_of(self, sheet: str, word: str) -> _Rows:
        if (rows := self._hits.get((sheet, word))) is None:
            rows = self._hits[sheet, word] = _Rows()
            for row, col, before, after in self._before.get((sheet, _loose(word)), ()):
                if _exact(before) == _exact(word):
                    rows.add(row, col, after)
        return rows

    def _wrong_of(self, sheet: str, word: str, new: str) -> _Rows:
        """写入前是 ``word``、写入后是 ``new``，这两件事没有同时成立的格（只差空格、全角半角的也算）。"""
        if (rows := self._wrong.get((sheet, word, new))) is None:
            rows = self._wrong[sheet, word, new] = _Rows()
            for index, text in ((self._before, word), (self._after, new)):
                for row, col, before, after in index.get((sheet, _loose(text)), ()):
                    if _exact(before) != _exact(word) or _exact(after) != _exact(new):
                        rows.add(row, col)
        return rows

    def _area(self, use: _Use, sheet: str, row: int, col: int, filled: Area | None) -> Area | None:
        key = use.reference.casefold()
        if (reference := self._names.get((sheet, key), self._names.get(("", key)))) is not None:
            use = use._replace(reference=reference)
        elif found := self.tables(use.reference, filled.first_row if filled else row, filled.last_row if filled else row):
            area = Area(*found)
            if use.edge == "column":
                return area._replace(last_col=area.first_col)
            return area._replace(last_row=area.first_row) if use.edge == "row" else area
        if match := _REF_RE.fullmatch(use.reference):
            name, *parts = match.groups()
            corners = [parts[:4], parts[4:] if parts[5] else parts[:4]]
        elif match := _COLUMNS_RE.fullmatch(use.reference):
            name, *parts = match.groups()
            corners = [[parts[0], parts[1], "$", "1"], [parts[2], parts[3], "$", str(MAX_ROW)]]
        elif match := _ROWS_RE.fullmatch(use.reference):
            name, *parts = match.groups()
            corners = [["$", "A", parts[0], parts[1]], ["$", "XFD", parts[2], parts[3]]]
        else:
            return None
        if name:
            name = name[1:-1].replace("''", "'") if name.startswith("'") else name
            if (known := self._sheets.get(name.casefold())) is None:
                return None
            sheet = known
        filled = filled or Area("", row, col, row, col)
        rows: list[int] = []
        cols: list[int] = []
        for fixed_col, letters, fixed_row, digits in corners:
            number, column = int(digits), column_index_from_string(letters)
            rows += [number] if fixed_row else [number + filled.first_row - row, number + filled.last_row - row]
            cols += [column] if fixed_col else [column + filled.first_col - col, column + filled.last_col - col]
        area = Area(sheet, min(rows), min(cols), max(rows), max(cols))
        if area.first_row < 1 or area.first_col < 1 or area.last_row > MAX_ROW or area.last_col > MAX_COL:
            return None
        if use.edge == "column":  # 首列随填充移动时，移到过的列都算
            shift = 0 if corners[0][0] and corners[1][0] else filled.last_col - filled.first_col
            return area._replace(last_col=min(column_index_from_string(c[1]) for c in corners) + shift)
        if use.edge == "row":
            shift = 0 if corners[0][2] and corners[1][2] else filled.last_row - filled.first_row
            return area._replace(last_row=min(int(c[3]) for c in corners) + shift)
        return area


def area_of(sheet: str, ref: str | None) -> Area | None:
    try:
        first_col, first_row, last_col, last_row = range_boundaries(ref or "")
        return Area(sheet, first_row or 1, first_col or 1, last_row or 1, last_col or 1)
    except (ValueError, TypeError):  # 范围写坏了
        return None


def _comparisons(tokens: list) -> dict[int, _Use]:
    """``引用="文字"``、``"文字"<>引用``，两边没有别的运算。"""
    solid = [index for index, token in enumerate(tokens) if token.type != "WHITE-SPACE"]
    uses: dict[int, _Use] = {}
    for at in range(len(solid) - 2):
        left, middle, right = (tokens[index] for index in solid[at : at + 3])
        if middle.type != "OPERATOR-INFIX" or middle.value not in ("=", "<>"):
            continue
        opened = at == 0 or tokens[solid[at - 1]].type == "SEP" or tokens[solid[at - 1]].subtype == "OPEN"
        closed = at + 3 == len(solid) or tokens[solid[at + 3]].type == "SEP" or tokens[solid[at + 3]].subtype == "CLOSE"
        if not (opened and closed):
            continue
        if _is_range(left) and is_text(right):
            uses[solid[at + 2]] = _Use(solid[at], left.value, None, False)
        elif is_text(left) and _is_range(right):
            uses[solid[at]] = _Use(solid[at + 2], right.value, None, False)
    return uses


def _function(token) -> str:
    return token.value.rstrip("()").upper().removeprefix("_XLFN.")


def _shifted(area: Area, edge: str | None, offset: int) -> Area:
    if edge == "column":
        return area._replace(first_col=area.first_col + offset, last_col=area.last_col + offset)
    if edge == "row":
        return area._replace(first_row=area.first_row + offset, last_row=area.last_row + offset)
    return area


def _calls(tokens: list) -> tuple[dict[int, _Use], dict[int, int | None], dict[int, tuple[str, int]]] | None:
    """条件统计函数的条件、精确查找函数的查找值；括号对不上、有看不出读了哪些格的函数时是 ``None``。

    另外两项都按范围的记号序号：格里的文字不影响结果的范围（→ 大小跟着哪个范围）；查找函数返回的是第一列（行）往后第几列（行）。
    """
    uses: dict[int, _Use] = {}
    ignored: dict[int, int | None] = {}
    returned: dict[int, tuple[str, int]] = {}
    stack: list[tuple[str, list[list[int]]]] = [("", [[]])]
    for index, token in enumerate(tokens):
        if token.type == "WHITE-SPACE":
            continue
        if token.subtype == "OPEN":
            name = _function(token) if token.type == "FUNC" else ""
            if name in _INDIRECT or ":" in name:
                return None
            stack[-1][1][-1].append(index)
            stack.append((name, [[]]))
        elif token.subtype == "CLOSE":
            if len(stack) == 1:
                return None
            name, arguments = stack.pop()
            ranges = {at: part[0] for at, part in enumerate(arguments) if len(part) == 1 and _is_range(tokens[part[0]])}
            shape = ranges.get(0) if name in ("SUMIF", "AVERAGEIF") else None
            ignored.update({index: shape for at, index in ranges.items() if name in _IGNORES_TEXT or at == _SUMMED.get(name)})
            for range_at, text_at, edge in _pairs(name, arguments, tokens):
                pair = (arguments[range_at], arguments[text_at])
                if all(len(part) == 1 for part in pair) and _is_range(tokens[pair[0][0]]) and is_text(tokens[pair[1][0]]):
                    uses[pair[1][0]] = _Use(pair[0][0], tokens[pair[0][0]].value, edge, True)
                    column = tokens[arguments[2][0]].value if edge and len(arguments[2]) == 1 else ""
                    if column.isdecimal() and edge:
                        returned[pair[0][0]] = (edge, int(column) - 1)
                    elif edge:
                        return None
        elif token.type == "OPERATOR-INFIX" and token.value == ":":
            return None
        elif token.type == "SEP":
            stack[-1][1].append([])
        else:
            stack[-1][1][-1].append(index)
    return (uses, ignored, returned) if len(stack) == 1 else None


def _pairs(name: str, arguments: list[list[int]], tokens: list) -> list[tuple[int, int, str | None]]:
    """（范围是第几个参数, 文字是第几个参数, 只比哪一边）。"""
    count = len(arguments)
    if name in ("COUNTIF", "SUMIF", "AVERAGEIF"):
        return [(0, 1, None)] if count >= 2 else []
    if name in ("COUNTIFS", "SUMIFS", "AVERAGEIFS", "MAXIFS", "MINIFS"):
        return [(at, at + 1, None) for at in range(0 if name == "COUNTIFS" else 1, count - 1, 2)]
    if name in _LOOKUPS:
        needed, exact, edge = _LOOKUPS[name]
        last = arguments[-1]
        if count == needed and len(last) == 1 and tokens[last[0]].value.upper() in exact:
            return [(1, 0, edge)]
    return []


__all__ = ["MAX_FORMULA_LEN", "Area", "SwapPlanner", "area_of", "is_text", "text_of", "tokens_of"]
