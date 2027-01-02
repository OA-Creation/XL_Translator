"""单元格译过以后，一条公式重新计算的结果会不会变。

不计算公式，只证明「不变」：证不出来的由 ``core.xlsx_formula_text`` 改成原文件里存着的数。宁可多改几条，
不能漏掉会算错的。公式里每一段的值归成三种（``_State``），从里往外推：

* ``SAME``：译前译后一样；
* ``TEXT``：一样，或者两次都是文字、只是译前是原文译后是译文。都不是空的，也都不会被当成数字。拿去加减乘除两次都是
  ``#VALUE!``；求和两次都不算它；``IF`` 选中它就会显示文字，而这条公式原来显示的是数，所以没选中；
* ``LENGTH``：``TEXT`` 的字数，只知道都不是 0。

比较、按条件统计、查找单独看：比较的那些格里，原来符合的译完还得都符合，不符合的还得都不符合。写死的文字能跟着译文换的，
记进 ``edits``（``COUNTIF(B:B,"合格")`` → ``COUNTIF(B:B,"Pass")``）。别的写法一律算证不出来（``Unproven``）。
"""

from __future__ import annotations

import re
from enum import IntEnum
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from core.xlsx_formula_swap import Area, SwapPlanner

#: Excel 的上限：公式里一段文字 255 字，一条公式 8192 字。
MAX_LITERAL_LEN, MAX_FORMULA_LEN = 255, 8192

_COMPARE = frozenset(["=", "<>", "<", ">", "<=", ">="])
_EXTERNAL_RE = re.compile(r"'?(?:[^'\[\]]*)\[[^\[\]]+\][^\[\]]*!")
_CRITERION_RE = re.compile(r"(<>|=)?(.*)", re.DOTALL)
_OPERATOR_RE = re.compile(r"<>|[<>]=?|=")
#: 单元格里 ``_x000a_`` 这样的转义和控制符，公式里的写法不一定一样。
_ESCAPED_RE = re.compile(r"_x[0-9A-Fa-f]{4}_|[\x00-\x09\x0b-\x1f]")

#: 只看数字、只看空不空或是不是文字的函数：格里的文字译成什么都不影响结果。
_IGNORES_TEXT = frozenset(
    "SUM AVERAGE MIN MAX PRODUCT SUMPRODUCT SUMSQ MEDIAN LARGE SMALL RANK RANK.EQ RANK.AVG MODE MODE.SNGL STDEV STDEV.S STDEV.P STDEVP "
    "VAR VAR.S VAR.P VARP GEOMEAN PERCENTILE PERCENTILE.INC QUARTILE QUARTILE.INC COUNT COUNTA COUNTBLANK SUBTOTAL AGGREGATE "
    "ROW ROWS COLUMN COLUMNS ISBLANK ISTEXT ISNONTEXT ISNUMBER ISLOGICAL ISERROR ISERR ISNA N".split()
)
#: 参数是文字时结果一定是错误值、结果又一定是数字的函数。
_NUMERIC = frozenset(
    "ROUND ROUNDUP ROUNDDOWN INT TRUNC ABS MOD POWER SQRT EXP LN LOG LOG10 SIGN CEILING CEILING.MATH FLOOR FLOOR.MATH MROUND QUOTIENT "
    "SIN COS TAN ASIN ACOS ATAN ATAN2 RADIANS DEGREES PI RAND RANDBETWEEN DATE YEAR MONTH DAY HOUR MINUTE SECOND TIME TODAY NOW "
    "EDATE EOMONTH WEEKDAY WEEKNUM ISOWEEKNUM DATEDIF DAYS DAYS360 YEARFRAC NETWORKDAYS WORKDAY PMT PV FV NPER RATE IPMT PPMT".split()
)
#: 文字进去、文字出来：不会变空，也不会变成数字。
_KEEPS_TEXT = frozenset("T TEXT TRIM CLEAN UPPER LOWER PROPER ASC DBCS CONCATENATE CONCAT TEXTJOIN".split())
#: 引用写在文字里，或者结果和分表名、透视表有关：看不出读了什么。
_UNKNOWABLE = frozenset("INDIRECT FORMULATEXT CELL GETPIVOTDATA EVALUATE".split())
_CRITERIA = {"COUNTIF": 0, "SUMIF": 0, "AVERAGEIF": 0, "COUNTIFS": 0, "SUMIFS": 1, "AVERAGEIFS": 1, "MAXIFS": 1, "MINIFS": 1}
#: 条件统计函数里拿来求和、求平均的是第几个参数。
_SUMMED = {"SUMIF": 2, "AVERAGEIF": 2, "SUMIFS": 0, "AVERAGEIFS": 0, "MAXIFS": 0, "MINIFS": 0}
#: 查找函数 →（写明怎么匹配的是第几个参数, 不写时是不是精确, 只比范围的哪一边）
_LOOKUPS: dict[str, tuple[int, bool, str | None]] = {
    "MATCH": (2, False, None), "XMATCH": (2, True, None), "XLOOKUP": (4, True, None), "LOOKUP": (9, False, None),
    "VLOOKUP": (3, False, "column"), "HLOOKUP": (3, False, "row"),
}  # fmt: skip


class Unproven(Exception):
    """证不出结果不变。"""


class _State(IntEnum):
    SAME = 0
    TEXT = 1
    LENGTH = 2


SAME, TEXT, LENGTH = _State


class _Call(NamedTuple):
    name: str  # 括号是空的，写死的数组是 ``{``
    args: list[list[Any]]


class Proof(NamedTuple):
    edits: dict[int, tuple[str, str]]  # 第几个记号 →（原来的文字, 新文字）
    reads: list[Area]
    anywhere: bool  # 有 OFFSET：可能读到任何一格
    shows_text: bool  # 结果可能是译过的文字
    joins_text: bool  # 结果可能是用译过的文字拼出来、改出来的，不是照搬哪一格


def prove(
    planner: SwapPlanner, tokens: list, sheet: str, row: int, col: int, filled: Area | None, given: dict[int, tuple[str, str]] | None = None
) -> Proof:
    """``filled``：成片填充、共用这一条公式的区域；``given``：已经定好这样换。证不出来就抛 ``Unproven``。"""
    prover = _Prover(planner, tokens, sheet, row, col, filled, given or {})
    state = prover.value(_parse(tokens))
    if state == LENGTH:
        raise Unproven
    grown = sum(len(new.replace('"', '""')) - len(old.replace('"', '""')) for old, new in prover.edits.values())
    if sum(len(token.value) for token in tokens) + grown > MAX_FORMULA_LEN:
        raise Unproven
    return Proof(prover.edits, prover.reads, prover.anywhere, state == TEXT, prover.joins_text)


def _parse(tokens: list) -> list[Any]:
    """记号 → 一层一层的参数：运算符、数、引用是记号，函数和括号是 ``_Call``。"""
    stack: list[_Call] = [_Call("", [[]])]
    for token in tokens:
        if token.type == "WHITE-SPACE" or (token.type == "OPERATOR-PREFIX" and token.value == "+"):
            continue  # ``+A2`` 就是 ``A2``，是文字也照样是文字
        if token.subtype == "OPEN":
            name = str({"PAREN": "", "ARRAY": "{", "ARRAYROW": "{"}.get(token.type, token.value[:-1].upper()))
            stack.append(_Call(name.replace("_XLFN.", "").replace("_XLWS.", ""), [[]]))
        elif token.subtype == "CLOSE":
            call = stack.pop()
            if not stack:
                raise Unproven
            stack[-1].args[-1].append(call._replace(args=[]) if call.args == [[]] else call)
        elif token.type == "SEP":
            stack[-1].args.append([])
        else:
            stack[-1].args[-1].append(token)
    if len(stack) != 1 or len(stack[0].args) != 1:
        raise Unproven
    return stack[0].args[0]


def _is_operator(item: Any) -> bool:
    return not isinstance(item, _Call) and item.type.startswith("OPERATOR")


def _single(part: list[Any], subtype: str) -> Any:
    """这一段只有一个引用（RANGE）、文字（TEXT）或数（NUMBER）时是它，否则是 ``None``。"""
    if len(part) == 1 and not isinstance(part[0], _Call) and part[0].type == "OPERAND" and part[0].subtype == subtype:
        return part[0]
    return None


def _literal_of(token: Any) -> str:
    return token.value[1:-1].replace('""', '"')


def _is_zero(part: list[Any]) -> bool:
    """``0``、``FALSE``、``FALSE()``（LibreOffice 的写法）、留空。"""
    if not part:
        return True
    item = part[0]
    return len(part) == 1 and (item.name == "FALSE" if isinstance(item, _Call) else item.value.upper() in ("0", "FALSE"))


class _Prover:
    def __init__(self, planner: SwapPlanner, tokens: list, sheet: str, row: int, col: int, filled: Area | None, given: dict[int, tuple[str, str]]) -> None:
        self._planner = planner
        self._given = given
        self._places = {id(token): at for at, token in enumerate(tokens)}
        self._at = (sheet, row, col, filled)
        self.edits: dict[int, tuple[str, str]] = {}
        self.reads: list[Area] = []
        self.anywhere = False
        self.joins_text = False

    # ── 值 ────────────────────────────────────────────────────────────────
    def value(self, part: list[Any]) -> _State:
        """一个参数、一对括号里的内容。"""
        at = [index for index, item in enumerate(part) if _is_operator(item) and item.value in _COMPARE]
        if not at:
            return self._joined(part)
        if len(at) == 1:
            self._compare(part[: at[0]], part[at[0]].value, part[at[0] + 1 :])
            return SAME
        pieces = [part[start + 1 : end] for start, end in zip([-1, *at], [*at, len(part)], strict=True)]
        if any([self._joined(piece) for piece in pieces]):
            raise Unproven
        return SAME

    def _not_length(self, part: list[Any]) -> _State:
        if (state := self.value(part)) == LENGTH:
            raise Unproven
        return state

    def _joined(self, part: list[Any]) -> _State:
        """没有比较符号的一段。"""
        operators = [item.value for item in part if _is_operator(item)]
        if any(not _is_operator(one) and not _is_operator(other) for one, other in zip(part, part[1:], strict=False)):
            raise Unproven  # 两个范围的交集：A1:A5 A3:C3
        if any(operator in (",", ":", " ") for operator in operators):
            raise Unproven
        states = [self._one(item) for item in part if not _is_operator(item)]
        if not operators:
            return states[0] if states else SAME
        if LENGTH in states:
            raise Unproven
        if "&" not in operators or not any(states):
            return SAME
        self.joins_text = True
        return TEXT

    def _one(self, item: Any) -> _State:
        if isinstance(item, _Call):
            return self._call(item.name, item.args)
        return self._content(self._area(item)) if item.subtype == "RANGE" else SAME

    def _area(self, token: Any, edge: str | None = None) -> Area | None:
        """引用读的是哪些格；别的工作簿里的是 ``None``，翻译碰不到。"""
        if _EXTERNAL_RE.match(token.value):
            return None
        sheet, row, col, filled = self._at
        if (area := self._planner.area(token.value, sheet, row, col, filled, edge)) is None:
            raise Unproven
        self.reads.append(area)
        return area

    def _content(self, area: Area | None) -> _State:
        if area is None or not self._planner.translated_in(area):
            return SAME
        if self._planner.valuelike_in(area):
            raise Unproven
        return TEXT

    def _is_number(self, part: list[Any]) -> bool:
        """这一段的值一定是数字、空的或错误值，不会是文字。"""
        operators = [item.value for item in part if _is_operator(item)]
        if operators:
            return "&" not in operators and not _COMPARE.intersection(operators)
        if _single(part, "NUMBER") is not None:
            return True
        if (token := _single(part, "RANGE")) is not None:
            area = self._area(token)
            return area is not None and not self._planner.may_hold_text(area)
        if len(part) == 1 and isinstance(part[0], _Call):
            name, args = part[0]
            return name in _NUMERIC or name in _IGNORES_TEXT or name in _CRITERIA or (name == "" and len(args) == 1 and self._is_number(args[0]))
        return False

    # ── 比较 ──────────────────────────────────────────────────────────────
    def _compare(self, left: list[Any], operator: str, right: list[Any]) -> None:
        sides = ((left, right), (right, left))
        for one, other in sides:
            if operator in ("=", "<>") and (text := _single(one, "TEXT")) is not None:
                if (token := _single(other, "RANGE")) is not None:
                    return self._literal(text, token, None, criterion=False)
                if not _literal_of(text):  # 和空文字比
                    self._not_length(other)
                    return None
        for one, other in sides:
            if self._is_number(one):  # 文字总是大于、不等于数字
                self._joined(one)
                if self._joined(other) == LENGTH and ((number := _single(one, "NUMBER")) is None or number.value != "0"):
                    raise Unproven
                return None
        tokens = _single(left, "RANGE"), _single(right, "RANGE")
        if operator in ("=", "<>") and None not in tokens:
            one, other = (self._area(token) for token in tokens)
            if one and other and _cells(one) > 1:
                one, other = other, one
            if one and other and _cells(one) == 1:
                return self._same_cells(other, one, criterion=False)
        if self._joined(left) or self._joined(right):
            raise Unproven
        return None

    def _literal(self, text: Any, token: Any, edge: str | None, *, criterion: bool) -> None:
        """写死的文字和一片格子比：照样符合原来那些格，或者换成译文以后符合原来那些格。"""
        word = _literal_of(text)
        if (area := self._area(token, edge)) is None:
            return
        operator, bare = "", word
        if criterion and (match := _CRITERION_RE.fullmatch(word)):
            operator, bare = match.group(1) or "", match.group(2)
        at = self._places[id(text)]
        if (given := self._given.get(at)) is not None:
            if not self._planner.becomes(area, bare, given[1][len(operator) :]):
                raise Unproven
            self.edits[at] = given
            return
        if not (criterion and self._planner.is_special(bare)) and (new := self._planner.new_text(area, bare)) is not None:
            if new == bare:
                return
            written = (operator + new).replace('"', '""')
            if (
                len(written.encode("utf-16-le")) // 2 <= MAX_LITERAL_LEN
                and not _ESCAPED_RE.search(bare + new)
                and not (criterion and self._planner.is_special(new))
            ):
                self.edits[at] = (word, operator + new)
                return
        if not self._planner.unaffected(area, word, criterion=criterion):
            raise Unproven

    def _same_cells(self, area: Area | None, key: Area | None, *, criterion: bool, wildcards: bool = False) -> None:
        """按 ``key`` 那几格的内容去 ``area`` 里找，找到的还是不是原来那些格。"""
        if not (self._planner.translated_in(area) or self._planner.translated_in(key)):
            return
        if area is None or key is None or not self._planner.same_matches(area, key, criterion, wildcards):
            raise Unproven

    # ── 函数 ──────────────────────────────────────────────────────────────
    def _call(self, name: str, args: list[list[Any]]) -> _State:
        if name == "{":
            return SAME
        if name == "":
            if len(args) != 1:
                raise Unproven
            return self.value(args[0])
        if name in _UNKNOWABLE or ":" in name:
            raise Unproven
        if name in _CRITERIA:
            return self._criteria(name, args)
        if name in _LOOKUPS:
            return self._lookup(name, args)
        if name in _IGNORES_TEXT:
            for part in args:
                if (token := _single(part, "RANGE")) is not None:
                    self._area(token)
                else:
                    self._not_length(part)
            return SAME
        if name == "OFFSET":
            return self._offset(args)
        if name in ("AND", "OR", "NOT", "XOR"):
            for part in args:
                self.value(part)
            return SAME
        if name in ("IF", "IFS"):  # 条件是字数时，只看是不是 0
            conditions = [at for at in range(len(args)) if (at == 0 if name == "IF" else at % 2 == 0)]
            for at in conditions:
                self.value(args[at])
            return max([SAME, *(self._not_length(part) for at, part in enumerate(args) if at not in conditions)])
        if name in ("IFERROR", "IFNA") or name in _KEEPS_TEXT:
            state = max([SAME, *(self._not_length(part) for part in args)])
            self.joins_text |= state == TEXT and name in _KEEPS_TEXT and name != "T"
            return state
        if name in ("INDEX", "CHOOSE"):
            states = [self._not_length(part) for part in args]
            return states[0] if name == "INDEX" else max([SAME, *states[1:]])
        if name == "LEN" and len(args) == 1:
            return LENGTH if self._not_length(args[0]) else SAME
        states = [self._not_length(part) for part in args]
        if name not in _NUMERIC and any(states):
            raise Unproven
        return SAME

    def _offset(self, args: list[list[Any]]) -> _State:
        if not args or (token := _single(args[0], "RANGE")) is None or any([self.value(part) for part in args[1:]]):
            raise Unproven
        if self._area(token) is None or self._planner.valuelike_in(None):
            raise Unproven
        self.anywhere = True
        return TEXT

    def _criteria(self, name: str, args: list[list[Any]]) -> _State:
        summed = _SUMMED.get(name)
        first = _CRITERIA[name]
        pairs = [(at, at + 1) for at in range(first, 2 if name in ("COUNTIF", "SUMIF", "AVERAGEIF") else len(args), 2)]
        if not pairs or pairs[-1][1] >= len(args):
            raise Unproven
        if summed is not None and summed < len(args):
            if (token := _single(args[summed], "RANGE")) is None:
                self._not_length(args[summed])
            elif (area := self._area(token)) is not None and (like := _single(args[0], "RANGE")) is not None and summed == 2:
                if (shape := self._area(like)) is not None:  # SUMIF(A1:A9,"x",C1) 加的是 C1:C9
                    last_row = max(area.last_row, area.first_row + shape.last_row - shape.first_row)
                    last_col = max(area.last_col, area.first_col + shape.last_col - shape.first_col)
                    self.reads.append(area._replace(last_row=last_row, last_col=last_col))
        for at, criterion_at in pairs:
            self._condition(args[at], args[criterion_at])
        return SAME

    def _condition(self, where: list[Any], criterion: list[Any]) -> None:
        if (token := _single(where, "RANGE")) is None:
            if self.value(where) or self.value(criterion):
                raise Unproven
            return
        if (text := _single(criterion, "TEXT")) is not None:
            return self._literal(text, token, None, criterion=True)
        area = self._area(token)
        if (key := _single(criterion, "RANGE")) is not None:
            return self._same_cells(area, self._area(key), criterion=True, wildcards=True)
        if len(criterion) > 2 and (text := _single(criterion[:1], "TEXT")) is not None and _is_operator(criterion[1]) and criterion[1].value == "&":
            operator, rest = _literal_of(text), criterion[2:]  # ">="&$F$1、"<>"&A3
            if operator in ("=", "<>") and (key := _single(rest, "RANGE")) is not None:
                return self._same_cells(area, self._area(key), criterion=True, wildcards=True)
            if _OPERATOR_RE.fullmatch(operator) and not any(_is_operator(item) and item.value == "&" for item in rest):
                criterion = rest
        number = self._is_number(criterion)
        state = self._not_length(criterion)
        if number and not (area and self._planner.valuelike_in(area)):
            return None
        if state or self._planner.translated_in(area):
            raise Unproven
        return None

    def _lookup(self, name: str, args: list[list[Any]]) -> _State:
        mode, exact, edge = _LOOKUPS[name]
        if len(args) < 2:
            raise Unproven
        if mode < len(args):
            exact = _is_zero(args[mode])
        key, token = args[0], _single(args[1], "RANGE")
        others = [self._not_length(part) for part in args[2:]]
        if token is None:
            found = self._not_length(args[1])
            if (edge and found) or (not self._is_number(key) and (found or self.value(key))):
                raise Unproven
            self._not_length(key)
        elif exact and (text := _single(key, "TEXT")) is not None:
            self._literal(text, token, edge, criterion=True)
        elif self._is_number(key):  # 找数字时不看文字格
            self._not_length(key)
            self._area(token, edge)
        else:
            area, asked = self._area(token, edge), _single(key, "RANGE")
            if exact and asked is not None:
                self._same_cells(area, self._area(asked), criterion=False, wildcards=True)
            elif self._planner.translated_in(area) or self.value(key):
                raise Unproven
        if name in ("MATCH", "XMATCH"):
            return SAME
        if name == "XLOOKUP":
            return max([SAME, *others[:2]])
        if name == "LOOKUP" and len(args) > 2:
            return others[0]
        if token is None:
            return SAME if edge else self._not_length(args[1])
        number = _single(args[2], "NUMBER") if edge and len(args) > 2 else None
        if number is None or not number.value.isdecimal():
            return self._content(self._area(token))
        if (area := self._area(token, edge)) is None:
            return SAME
        offset = int(number.value) - 1
        area = (
            area._replace(first_col=area.first_col + offset, last_col=area.last_col + offset)
            if edge == "column"
            else area._replace(first_row=area.first_row + offset, last_row=area.last_row + offset)
        )
        self.reads.append(area)
        return self._content(area)


def _cells(area: Area) -> int:
    return (area.last_row - area.first_row + 1) * (area.last_col - area.first_col + 1)


__all__ = ["MAX_FORMULA_LEN", "MAX_LITERAL_LEN", "Proof", "Unproven", "prove"]
