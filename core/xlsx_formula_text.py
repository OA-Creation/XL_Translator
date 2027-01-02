"""公式里写死的文字跟着单元格翻译：有把握的换成译文，没把握的列入需复核、公式不动。

``COUNTIF(B:B,"合格")`` 数的是「合格」，单元格译成「合格\\nPass」以后，重新计算就变成 0。
能不能换由 ``core.xlsx_formula_swap`` 判断。换不了的不分析原因：公式里的文字只要和本工作簿里某个
译过的格子原来的内容相同就列出来，宁可多列几条。开头的 ``<``、``>``、``=`` 去掉再比一次；带 ``*``、``?``
的，各段文字都在译过的内容里出现就算。用 ``&`` 拼出来的文字不核对。一条公式里有一处没把握，整条不动。

写文件时公式先不动，只把要换的记在 ``FormulaSwaps`` 里：整份任务都写完、确认没有一格还要续译，才统一换。
没翻完的成品里公式和原文件一样，才能在上面接着续译。

「表格」的计算列、汇总行在表格定义里另存一份公式，用户加行时 Excel 照那一份填。它和这一列各格一起换；
对不上、或各格换法不一样，整列都不换；这一列没有别的格会列出来时，单独列一项。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, NamedTuple

from openpyxl.utils.cell import get_column_letter

from core.xlsx_formula_proof import MAX_FORMULA_LEN
from core.xlsx_formula_swap import Area, SwapPlanner, area_of, is_text, text_of, tokens_of

REVIEW_CATEGORY_FORMULA_TEXT = "formula_text_mismatch"
#: 已经换好的公式：列出来给人核对，``severity`` 是 ``info``，不算需复核。
REVIEW_CATEGORY_FORMULA_SWAPPED = "formula_text_replaced"

#: 前一半只用来跳过带引号的分表名（``'3"管'!A1``），后一半是文字。
_LITERAL_RE = re.compile(r"""'(?:[^']|'')*'!|"((?:[^"]|"")*)\"""")
_OPERATOR_RE = re.compile(r"^(?:<>|<=|>=|=|<|>)")
_REFERENCE_RE = re.compile(r"\$?\b[A-Za-z]{1,3}(?:\$?\d+|:\$?[A-Za-z]{1,3})\b|\$?\b\d+:\$?\d+\b")
#: 通配条件的切分处：``*``、``?``；``~*`` 这样的转义也在这里断开，前后两段照样比。
_WILDCARD_RE = re.compile(r"~?[*?]|~~")
#: 一张表最多逐条列这么多，其余合成一项。
_MAX_ITEMS_PER_SHEET = 30
#: 不同的通配条件最多查这么多个（每个都要翻一遍全部译过的文字），再多的直接算受影响。
_MAX_WILDCARDS = 2000

#: 拆出行号：带引号的内容原样留着，``LOG10(`` 这样的函数名不算。
_ROW_RE = re.compile(r"""("(?:[^"]|"")*"|'(?:[^']|'')*')|(?<![\w.])(\$?[A-Za-z]{1,3})(\$?)(\d+)(?![\w.(])""")

#: 分表名 →（行, 列）→ 文字
SheetTexts = dict[str, dict[tuple[int, int], str]]


#: 单元格 → 要换的文字：公式里第几个记号 →（原来的文字, 新文字）
SheetEdits = dict[str, dict[int, tuple[str, str]]]


#: 表格定义里的一条公式：（部件名, 第几列, 标签名）
TableKey = tuple[str, int, str]


class FormulaSwaps(NamedTuple):
    """一份成品里有把握换的公式。``edits`` 按分表的先后记：写完以后分表可能改名。"""

    edits: dict[int, SheetEdits]
    items: list[dict[str, str]]  # 换了以后的复核项，替下只列不换的那些
    log: list[tuple[str, str, int, str, str]]
    tables: dict[TableKey, dict[int, tuple[str, str]]]  # 表格定义里跟着换的公式


def replace_texts(formula: str, edit: dict[int, tuple[str, str]]) -> str | None:
    """把公式里的几段文字换掉；公式和记下的对不上时是 ``None``。"""
    tokens = tokens_of(formula)
    if tokens is None or any(at >= len(tokens) or not is_text(tokens[at]) or text_of(tokens[at]) != old for at, (old, _) in edit.items()):
        return None
    return "".join('"' + edit[at][1].replace('"', '""') + '"' if at in edit else token.value for at, token in enumerate(tokens))


def _split_rows(formula: str) -> tuple[str, list[int]]:
    """（去掉行号的公式, 不带 ``$`` 的行号）。"""
    rows: list[int] = []

    def shape(match: re.Match[str]) -> str:
        quoted, column, fixed, row = match.groups()
        if quoted is not None or fixed:
            return match.group()
        rows.append(int(row))
        return f"{column}#"

    return _ROW_RE.sub(shape, formula), rows


def _same_but_rows(one: tuple[str, list[int]], other: tuple[str, list[int]]) -> bool:
    """两条公式（``_split_rows``）是不是同一条填到了不同的行：行号全差一样多，别的一字不差。"""
    return one[0] == other[0] and len({a - b for a, b in zip(one[1], other[1], strict=True)}) <= 1


class _Formula(NamedTuple):
    row: int
    col: int
    text: str
    #: 成片填充、共用这条公式的区域；不是共用公式时是 ``None``。
    filled: Area | None
    plain: bool  # 不是数组公式、模拟运算表

    @property
    def cell(self) -> str:
        return f"{get_column_letter(self.col)}{self.row}"

    def area(self, sheet: str) -> Area:
        return self.filled or Area(sheet, self.row, self.col, self.row, self.col)

    @property
    def cells(self) -> int:
        area = self.filled
        return 1 if area is None else (area.last_row - area.first_row + 1) * (area.last_col - area.first_col + 1)


class FormulaTextCheck:
    def __init__(self, originals: SheetTexts | None) -> None:
        #: 续译时原文件里各格的文字：写入源是上次的成品，已经译过的格子只有和原文件比才看得出来。
        #: 不是续译时是空的，``None`` 表示该有却读不了。
        self._originals = originals
        #: 原文件读不了就一条都不换。
        self.swaps = originals is not None
        #: 译过的格子原来的文字（小写）。
        self._changed: set[str] = set()
        #: 分表名 →（去掉引用的公式, 里面的文字）→ 公式
        self._formulas: dict[str, dict[tuple[str, tuple[str, ...]], list[_Formula]]] = {}
        #: 分表名 → [(第一格, 写法, 里面的文字, 在哪里)]：条件格式、数据有效性，只列不换
        self._rules: dict[str, list[tuple[str, str, tuple[str, ...], str]]] = {}
        #: 分表名 → [(哪一条, 用在哪些格, 公式)]：表格定义里的计算列、汇总行公式
        self._tables: dict[str, list[tuple[TableKey, Area, str]]] = {}
        self._planner = SwapPlanner()
        #: 分表名 → 要换的公式，``findings`` 之后才有
        self.edits: dict[str, SheetEdits] = {}
        self.table_edits: dict[TableKey, dict[int, tuple[str, str]]] = {}
        self._plans: dict[tuple[str, str], tuple[dict[int, tuple[str, str]] | None, str]] = {}
        #: 换过的公式，给日志用：（分表名, 单元格, 一共几格, 原公式, 新公式）
        self.swapped: list[tuple[str, str, int, str, str]] = []

    def sheet(self, name: str, *, untouched: bool = False) -> None:
        self._planner.sheet(name, untouched=untouched)

    def references(self, names: list[tuple[str, str, str]], tables: Callable[[str, int, int], tuple[str, int, int, int, int] | None]) -> None:
        """公式里能写的名称（名称, 指的地方, 只在哪张分表里有效）和表格列名（见 ``SwapPlanner.tables``）。"""
        for name, reference, sheet in names:
            self._planner.name(name, reference, sheet)
        self._planner.tables = tables

    def cell(
        self, sheet: str, row: int, col: int, element: Any, before: str | None, after: str | None, *, shows_text: bool = False
    ) -> None:
        """写完的一格。``element`` 是公式；``before``、``after`` 是写入前后显示的文字。

        ``shows_text``：公式显示的是文字（包括空文字），或者没有存计算结果。
        """
        if element is not None and before == after:  # 公式还留着
            self.formula(sheet, row, col, element, shows_text=shows_text)
            return
        old = (self._originals or {}).get(sheet, {}).get((row, col)) or before
        if old and after:
            self._planner.text_cell(sheet, row, col, old, after)
        if old and after is not None and _key(old) != _key(after):
            self._changed.add(_key(old))

    def formula(self, sheet: str, row: int, col: int, element: Any, *, shows_text: bool = False) -> None:
        filled = _filled(sheet, element)
        self._planner.kept_formula(sheet, row, col, element, filled, shows_text=shows_text)
        text = element.text or ""
        if '"' in text and (words := tuple(dict.fromkeys(w for w in _literals(text) if w.strip()))):
            kind = element.get("t")  # 共用公式认不出用在哪些格时，也当没把握
            found = _Formula(row, col, text, filled, kind in (None, "normal") or (kind == "shared" and filled is not None))
            self._formulas.setdefault(sheet, {}).setdefault((_REFERENCE_RE.sub("#", text), words), []).append(found)

    def rule(self, sheet: str, cell: str, text: str, where: str) -> None:
        """条件格式、数据有效性里的一条公式或下拉选项。"""
        words = [word for literal in _literals(text) for word in (literal, *literal.split(",")) if word.strip()]
        if words:
            self._rules.setdefault(sheet, []).append((cell, text, tuple(dict.fromkeys(words)), where))

    def table_formula(self, key: TableKey, area: Area, text: str) -> None:
        """表格定义里的一条公式；``area``：它管的那些格。"""
        if '"' in text:
            self._tables.setdefault(area.sheet, []).append((key, area, text))

    def findings(self, *, swap: bool = True) -> list[dict[str, str]]:
        """每条公式一项，形状和 ``review_positions`` 一样；成片填充的合成一项，每张表条数有上限。

        ``swap``：能换的算换好了，记进 ``edits``；不换时全部照没换列，不看「_原文」分表。
        """
        self._changed.discard("")
        self._all_text = "\n".join(self._changed)
        self._wildcards: dict[str, bool] = {}
        items: list[dict[str, str]] = []
        for sheet, groups in self._formulas.items():
            if not swap and sheet in self._planner.untouched:
                continue
            doubtful: list[tuple[str, str, str]] = []
            swapped: list[tuple[str, str, str]] = []
            unsure: list[tuple[str, str]] = []
            blocked = self._match_tables(sheet) if swap else set()
            for (_, words), formulas in groups.items():
                if self._originals is None:
                    if hits := [word for word in words if self._translated(word)]:
                        doubtful.append((formulas[0].cell, formulas[0].text, _action(hits, _total(formulas))))
                    else:
                        unsure.append((formulas[0].cell, formulas[0].text))
                    continue
                kept: list[tuple[_Formula, list[str]]] = []
                done: dict[tuple[tuple[str, str], ...], list[tuple[_Formula, str]]] = {}
                for formula in formulas:
                    hits = [word for word in words if self._translated(word)]
                    plan, new = self._plan(sheet, formula) if hits and swap and formula.cell not in blocked else (None, "")
                    if plan is not None:
                        hits = []
                        if plan:
                            self.edits.setdefault(sheet, {})[formula.cell] = plan
                            done.setdefault(tuple(dict.fromkeys(plan.values())), []).append((formula, new))
                    if hits:
                        kept.append((formula, hits))
                if kept:
                    formula, hits = kept[0]
                    doubtful.append((formula.cell, formula.text, _action(hits, _total([entry[0] for entry in kept]))))
                for pairs, entries in done.items():
                    formula, new = entries[0]
                    count = _total([entry[0] for entry in entries])
                    self.swapped.append((sheet, formula.cell, count, formula.text, new))
                    swapped.append((formula.cell, formula.text, _swapped_action(pairs, count)))
            doubtful += self._rule_findings(sheet)
            _list(items, sheet, doubtful, REVIEW_CATEGORY_FORMULA_TEXT, "这张表还有 {0} 条公式也是这样，没有逐条列出，请看看结果。")
            _list(items, sheet, swapped, REVIEW_CATEGORY_FORMULA_SWAPPED, "这张表还有 {0} 条公式也换了文字，完整清单在运行日志里。")
            if unsure:
                action = f"读不了原文件，这张表有 {len(unsure)} 条公式里的文字无法核对是否受翻译影响，请看看结果。"
                items.append(_item(sheet, *unsure[0], action))
        for sheet in (self._rules.keys() | self._tables.keys()) - self._formulas.keys():
            _list(items, sheet, self._rule_findings(sheet), REVIEW_CATEGORY_FORMULA_TEXT, "这张表还有 {0} 条公式也是这样，没有逐条列出，请看看结果。")
        return items

    def _rule_findings(self, sheet: str) -> list[tuple[str, str, str]]:
        found: list[tuple[str, str, str]] = []
        for cell, text, words, where in self._rules.get(sheet, []):
            if hits := [word for word in words if self._translated(word)]:
                found.append((cell, text, f"{where}里的文字「{_quoted(hits)}」没有翻译，相同内容的单元格已翻译，请看看结果。"))
        for _, area, text, column in self._table_columns(sheet):
            if not any(self._translated(word) for formula in column for word in _literals(formula.text)):  # 有的话由那些格列出来
                hits = [word for word in dict.fromkeys(_literals(text)) if self._translated(word)]
                cell = f"{get_column_letter(area.first_col)}{area.first_row}"
                found.append((cell, text, f"表格自动填充的公式里的文字「{_quoted(hits)}」没有翻译，相同内容的单元格已翻译，请看看结果。"))
        return found

    def _table_columns(self, sheet: str) -> list[tuple[TableKey, Area, str, list[_Formula]]]:
        """表格定义里有译过的文字的公式，和它那一列里带文字的公式格。"""
        waiting = [entry for entry in self._tables.get(sheet, []) if any(self._translated(word) for word in _literals(entry[2]))]
        if not waiting:
            return []
        columns: dict[int, list[_Formula]] = {area.first_col: [] for _, area, _ in waiting}
        for formulas in self._formulas.get(sheet, {}).values():
            for formula in formulas:
                area = formula.area(sheet)
                for col in columns if area.last_col > area.first_col else (area.first_col,):
                    if col in columns and area.first_col <= col <= area.last_col:
                        columns[col].append(formula)
        return [
            (key, area, text, [f for f in columns[area.first_col] if (at := f.area(sheet)).first_row <= area.last_row and area.first_row <= at.last_row])
            for key, area, text in waiting
        ]

    def _match_tables(self, sheet: str) -> set[str]:
        """表格定义里的公式和它那一列各格一起换，记进 ``table_edits``；返回因为拿不准而不能换的格。"""
        waiting: list[tuple[TableKey, list[_Formula], list[_Formula]]] = []
        for key, _, text, column in self._table_columns(sheet):
            split = _split_rows(text)
            waiting.append((key, column, [formula for formula in column if _same_but_rows(split, _split_rows(formula.text))]))
        blocked: set[str] = set()
        while True:  # 不换的格可能是成片填充到别的列的，要再看一遍
            before = len(blocked)
            for key, column, same in waiting:
                self.table_edits.pop(key, None)
                plans = [None if formula.cell in blocked else self._plan(sheet, formula)[0] for formula in same]
                if not plans or plans[0] is None or any(plan != plans[0] for plan in plans):
                    blocked.update(formula.cell for formula in column)
                elif plans[0]:
                    self.table_edits[key] = plans[0]
            if len(blocked) == before:
                return blocked

    def _plan(self, sheet: str, formula: _Formula) -> tuple[dict[int, tuple[str, str]] | None, str]:
        """（要换哪些文字, 换好的公式）；没把握或换完太长时第一项是 ``None``。"""
        if (known := self._plans.get((sheet, formula.cell))) is None:
            plan = self._decide(sheet, formula)
            new = replace_texts(formula.text, plan) if plan is not None else None
            known = (plan, new) if new is not None and len(new) <= MAX_FORMULA_LEN else (None, "")
            self._plans[sheet, formula.cell] = known
        return known

    def _decide(self, sheet: str, formula: _Formula) -> dict[int, tuple[str, str]] | None:
        """这条公式要换哪些文字；有一处没把握就是 ``None``，整条不动。"""
        tokens = tokens_of(formula.text)
        if tokens is None or not formula.plain:
            return None
        return self._planner.replacements(sheet, formula.row, formula.col, tokens, formula.filled)

    def _translated(self, literal: str) -> bool:
        word = _key(literal)
        bare = _key(_OPERATOR_RE.sub("", word))
        return word in self._changed or bare in self._changed or self._wildcard_translated(bare)

    def _wildcard_translated(self, word: str) -> bool:
        if not self._changed or not ("*" in word or "?" in word):
            return False
        if word not in self._wildcards:
            pieces = [piece.strip() for piece in _WILDCARD_RE.split(word)]
            self._wildcards[word] = any(pieces) and (
                len(self._wildcards) >= _MAX_WILDCARDS or all(piece in self._all_text for piece in pieces)
            )
        return self._wildcards[word]


def _key(text: str) -> str:
    return text.strip().casefold()


def _literals(text: str) -> list[str]:
    return [word.replace('""', '"') for word in _LITERAL_RE.findall(text)]


def _filled(sheet: str, element: Any) -> Area | None:
    """共用公式的区域；范围写坏了当成只有这一格。"""
    return area_of(sheet, element.get("ref")) if element.get("t") == "shared" else None


def _total(formulas: list[_Formula]) -> int:
    return sum(formula.cells for formula in formulas)


def _quoted(words: list[str]) -> str:
    return "」「".join([*words[:5], "…"] if len(words) > 5 else words)


def _action(words: list[str], count: int) -> str:
    text = f"公式里的文字「{_quoted(words)}」没有翻译，相同内容的单元格已翻译，"
    return text + (f"同样的公式共 {count} 格，请看看结果。" if count > 1 else "请看看结果。")


def _swapped_action(pairs: tuple[tuple[str, str], ...], count: int) -> str:
    olds, news = ("」「".join(" / ".join(pair[at].split("\n")) for pair in pairs) for at in (0, 1))
    text = f"公式里的文字「{olds}」已跟着单元格的译文改成「{news}」，"
    return text + (f"同样的公式共 {count} 格，摘录的是原公式。" if count > 1 else "摘录的是原公式。")


def _list(items: list[dict[str, str]], sheet: str, found: list[tuple[str, str, str]], category: str, rest: str) -> None:
    for cell, text, action in found[:_MAX_ITEMS_PER_SHEET]:
        items.append(_item(sheet, cell, text, action, category))
    if more := found[_MAX_ITEMS_PER_SHEET :]:
        items.append(_item(sheet, *more[0][:2], rest.format(len(more)), category))


def _item(sheet: str, cell: str, text: str, action: str, category: str = REVIEW_CATEGORY_FORMULA_TEXT) -> dict[str, str]:
    where = {"worksheet": sheet, "cell": cell, "excerpt": f"={text}"}
    severity = "info" if category == REVIEW_CATEGORY_FORMULA_SWAPPED else "needs_review"
    return {**where, "category": category, "severity": severity, "action": action}
