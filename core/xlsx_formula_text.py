"""单元格译过以后，公式怎么跟着改，以及怎么告诉用户。

``COUNTIF(B:B,"合格")`` 数的是「合格」，单元格译成「合格\\nPass」以后，重新计算就变成 0。按顺序试（``core.xlsx_formula_swap``）：
写死的文字有把握跟着换的就换；证明得出结果不变的不动；其余的改成原文件里存着的数，以后不再自动计算
（maple，2027-01-02）。改成数的每张表列一条说明，不算需复核；原文件没存结果的改不了，只写运行日志。

写文件时公式先不动，只把要改的记在 ``FormulaSwaps`` 里：整份任务都写完、确认没有一格还要续译，才统一改。
没翻完的成品里公式和原文件一样，才能在上面接着续译；这时（或续译时原文件读不了）公式里的文字只要和某个译过的格子
原来的内容相同，就照旧列入需复核。

「表格」的计算列、汇总行在表格定义里另存一份公式，用户加行时 Excel 照那一份填：这一列里同样的公式换了文字，它也跟着换。
条件格式、数据有效性只列不换。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, NamedTuple

from openpyxl.utils.cell import get_column_letter

from core.xlsx_formula_swap import Area, SavedValue, SwapPlanner, area_of, is_text, text_of, tokens_of

REVIEW_CATEGORY_FORMULA_TEXT = "formula_text_mismatch"
#: 已经换好的公式：列出来给人核对，``severity`` 是 ``info``，不算需复核。
REVIEW_CATEGORY_FORMULA_SWAPPED = "formula_text_replaced"
#: 改成固定数值的公式，每张表一条，也是 ``info``。
REVIEW_CATEGORY_FORMULA_FIXED = "formula_value_fixed"
FORMULA_INFO_CATEGORIES = frozenset({REVIEW_CATEGORY_FORMULA_SWAPPED, REVIEW_CATEGORY_FORMULA_FIXED})

#: 前一半只用来跳过带引号的分表名（``'3"管'!A1``），后一半是文字。
_LITERAL_RE = re.compile(r"""'(?:[^']|'')*'!|"((?:[^"]|"")*)\"""")
_OPERATOR_RE = re.compile(r"^(?:<>|<=|>=|=|<|>)")
_REFERENCE_RE = re.compile(r"\$?\b[A-Za-z]{1,3}(?:\$?\d+|:\$?[A-Za-z]{1,3})\b|\$?\b\d+:\$?\d+\b")
#: 通配条件的切分处：``*``、``?``；``~*`` 这样的转义也在这里断开，前后两段照样比。
_WILDCARD_RE = re.compile(r"~?[*?]|~~")
#: 一张表最多逐条列这么多，其余合成一项。
_MAX_ITEMS_PER_SHEET = 30
#: 一条说明里最多写几处单元格（连着的一片算一处）。
_MAX_PLACES = 20
#: 不同的通配条件最多查这么多个（每个都要翻一遍全部译过的文字），再多的直接算受影响。
_MAX_WILDCARDS = 2000
_MORE = "这张表还有 {0} 条公式也是这样，没有逐条列出，请看看结果。"

#: 拆出行号：带引号的内容原样留着，``LOG10(`` 这样的函数名不算。
_ROW_RE = re.compile(r"""("(?:[^"]|"")*"|'(?:[^']|'')*')|(?<![\w.])(\$?[A-Za-z]{1,3})(\$?)(\d+)(?![\w.(])""")

#: 分表名 →（行, 列）→ 文字
SheetTexts = dict[str, dict[tuple[int, int], str]]


#: 单元格 → 要换的文字：公式里第几个记号 →（原来的文字, 新文字）
SheetEdits = dict[str, dict[int, tuple[str, str]]]


#: 表格定义里的一条公式：（部件名, 第几列, 标签名）
TableKey = tuple[str, int, str]


class FormulaSwaps(NamedTuple):
    """一份成品里要改的公式。按分表的先后记：写完以后分表可能改名。"""

    edits: dict[int, SheetEdits]
    fixed: dict[int, dict[str, SavedValue]]  # 单元格 → 改成的数
    items: list[dict[str, str]]  # 改了以后的复核项，替下只列不改的那些
    log: list[tuple[str, str, int, str, str]]
    tables: dict[TableKey, dict[int, tuple[str, str]]]  # 表格定义里跟着换的公式
    summary: list[tuple[str, int, str]]  # 改成数的：（分表名, 几条, 哪些格）
    unfixed: list[tuple[str, int, str]]  # 会变、又没有存结果的
    stale: list[tuple[str, str]]  # 没能跟着换的表格定义里的公式：（分表名, 管哪些格）
    resumed: bool  # 在上次没翻完的成品上接着写的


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
    def __init__(self, originals: SheetTexts | None, *, values: dict[str, dict[tuple[int, int], SavedValue]] | None = None, text_may_change: bool = False) -> None:
        #: 续译时原文件里各公式格存着的结果；不是续译时是 ``None``，用正在写的这份里的。
        self._values = values
        self.resumed = values is not None
        #: 有公式要改成数、原文件又没存结果时，把原文件算一遍；算不了返回空的。
        self.compute: Callable[[], dict[str, dict[tuple[int, int], SavedValue]]] | None = None
        #: 显示文字的公式留着不译（没开「翻译公式单元格」）：显示的字本来就会跟着变。
        self._text_may_change = text_may_change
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
        self.fixed: dict[str, dict[str, SavedValue]] = {}
        #: 改成数的、改不了的：（分表名, 几条, 哪些格）
        self.summary: list[tuple[str, int, str]] = []
        self.unfixed: list[tuple[str, int, str]] = []
        self.stale: list[tuple[str, str]] = []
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
        self, sheet: str, row: int, col: int, element: Any, before: str | None, after: str | None, *, saved: SavedValue | None = None
    ) -> None:
        """写完的一格。``element`` 是公式，``saved`` 是它存着的结果；``before``、``after`` 是写入前后显示的文字。"""
        if element is not None and before == after:  # 公式还留着
            self.formula(sheet, row, col, element, saved=saved)
            return
        old = (self._originals or {}).get(sheet, {}).get((row, col)) or before
        if old and after:
            self._planner.text_cell(sheet, row, col, old, after)
        if old and after is not None and _key(old) != _key(after):
            self._changed.add(_key(old))

    def formula(self, sheet: str, row: int, col: int, element: Any, *, saved: SavedValue | None = None) -> None:
        if self._values is not None and sheet in self._values:  # 「_原文」分表在原文件里没有
            saved = self._values.get(sheet, {}).get((row, col))
        filled = _filled(sheet, element)
        self._planner.kept_formula(sheet, row, col, element, filled, saved)
        text = element.text or ""
        if '"' in text and (words := tuple(dict.fromkeys(w for w in _literals(text) if w.strip()))):
            self._formulas.setdefault(sheet, {}).setdefault((_REFERENCE_RE.sub("#", text), words), []).append(_Formula(row, col, text, filled))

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

        ``swap``：算改好了的，要改的记进 ``edits``、``fixed``；否则照没改列，不看「_原文」分表。
        """
        self._changed.discard("")
        self._all_text = "\n".join(self._changed)
        self._wildcards: dict[str, bool] = {}
        items: list[dict[str, str]] = []
        if swap:
            self._settle()
        for sheet, groups in self._formulas.items():
            if not swap and sheet in self._planner.untouched:
                continue
            found = self._swapped_findings(sheet, groups) if swap else self._listed_findings(items, sheet, groups)
            category = REVIEW_CATEGORY_FORMULA_SWAPPED if swap else REVIEW_CATEGORY_FORMULA_TEXT
            rest = "这张表还有 {0} 条公式也换了文字，完整清单在运行日志里。" if swap else _MORE
            _list(items, sheet, found, category, rest)
        for sheet in self._rules.keys() | self._tables.keys():
            _list(items, sheet, self._rule_findings(sheet), REVIEW_CATEGORY_FORMULA_TEXT, _MORE)
        if swap:
            for sheet, count, where in self.summary:
                cell = re.split("[:、]", where)[0]
                action = f"{count} 条公式已改为固定数值，以后不再自动计算：{where}"
                items.append(_item(sheet, cell, self._planner.formula_at(sheet, cell), action, REVIEW_CATEGORY_FORMULA_FIXED))
        return items

    def _listed_findings(self, items: list[dict[str, str]], sheet: str, groups: dict[Any, list[_Formula]]) -> list[tuple[str, str, str]]:
        """公式没动：里面的文字和译过的格子原来相同的。"""
        found: list[tuple[str, str, str]] = []
        unsure: list[tuple[str, str]] = []
        for (_, words), formulas in groups.items():
            if hits := [word for word in words if self._translated(word)]:
                found.append((formulas[0].cell, formulas[0].text, _action(hits, _total(formulas))))
            elif self._originals is None:
                unsure.append((formulas[0].cell, formulas[0].text))
        if unsure:
            action = f"读不了原文件，这张表有 {len(unsure)} 条公式里的文字无法核对是否受翻译影响，请看看结果。"
            items.append(_item(sheet, *unsure[0], action))
        return found

    def _swapped_findings(self, sheet: str, groups: dict[Any, list[_Formula]]) -> list[tuple[str, str, str]]:
        found: list[tuple[str, str, str]] = []
        for formulas in groups.values():
            done: dict[tuple[tuple[str, str], ...], list[_Formula]] = {}
            for formula in formulas:
                if edit := self._planner.edits.get((sheet, formula.row, formula.col)):
                    self.edits.setdefault(sheet, {})[formula.cell] = edit
                    done.setdefault(tuple(dict.fromkeys(edit.values())), []).append(formula)
            for pairs, entries in done.items():
                first, count = entries[0], _total(entries)
                self.swapped.append((sheet, first.cell, count, first.text, replace_texts(first.text, self.edits[sheet][first.cell]) or ""))
                found.append((first.cell, first.text, _swapped_action(pairs, count)))
        return found

    def _settle(self) -> None:
        self._planner.settle(text_may_change=self._text_may_change)
        if self.compute and any(saved is None for cells in self._planner.failed.values() for saved in cells.values()) and (values := self.compute()):
            self._planner.computed(values)
            self._planner.settle(text_may_change=self._text_may_change)
        for sheet, cells in self._planner.failed.items():
            fixed = {cell: saved for cell, saved in cells.items() if saved is not None}
            if fixed:
                spilled = {} if self._values is None else self._planner.spilled(sheet, fixed, self._values.get(sheet, {}))
                self.fixed[sheet] = {f"{get_column_letter(col)}{row}": saved for (row, col), saved in {**spilled, **fixed}.items()}
            for target, places in ((self.summary, [*fixed]), (self.unfixed, [cell for cell in cells if cell not in fixed])):
                if places:
                    target.append((sheet, len(places), _places(places)))
        for sheet in self._tables:
            for key, area, text, column in self._table_columns(sheet):
                split = _split_rows(text)
                same = [formula for formula in column if _same_but_rows(split, _split_rows(formula.text))]
                edits = [edit for formula in same if (edit := self._planner.edits.get((sheet, formula.row, formula.col)))]
                if edits and all(edit == edits[0] for edit in edits):
                    self.table_edits[key] = edits[0]
                elif column and (not same or edits or any((f.row, f.col) in self._planner.failed.get(sheet, {}) for f in same)):  # 这一列没有带文字的格时列入需复核（_rule_findings）
                    self.stale.append((sheet, _places([(row, area.first_col) for row in range(area.first_row, area.last_row + 1)])))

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


def _places(cells: list[tuple[int, int]]) -> str:
    """``D2:D40、F3``：同一列连着的合在一起，太多时后面省略。"""
    runs: list[list[int]] = []
    for col, row in sorted((col, row) for row, col in cells):
        if runs and runs[-1][0] == col and runs[-1][2] == row - 1:
            runs[-1][2] = row
        else:
            runs.append([col, row, row])
    texts = [f"{get_column_letter(col)}{first}" + (f":{get_column_letter(col)}{last}" if last > first else "") for col, first, last in runs[:_MAX_PLACES]]
    return "、".join([*texts, "…"] if len(runs) > _MAX_PLACES else texts)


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
    where = {"worksheet": sheet, "cell": cell, "excerpt": f"={text}" if text else ""}
    severity = "info" if category in FORMULA_INFO_CATEGORIES else "needs_review"
    return {**where, "category": category, "severity": severity, "action": action}
