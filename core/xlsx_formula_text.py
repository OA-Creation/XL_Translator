"""公式里写死的文字跟着单元格翻译：有把握的换成译文，没把握的列入需复核、公式不动。

``COUNTIF(B:B,"合格")`` 数的是「合格」，单元格译成「合格\\nPass」以后，重新计算就变成 0。
能不能换由 ``core.xlsx_formula_swap`` 判断。换不了的不分析原因：公式里的文字只要和本工作簿里某个
译过的格子原来的内容相同就列出来，宁可多列几条。开头的 ``<``、``>``、``=`` 去掉再比一次；带 ``*``、``?``
的，各段文字都在译过的内容里出现就算。用 ``&`` 拼出来的文字不核对。一条公式里有一处没把握，整条不动。

续译时公式一律从原文件里的写法重新判断，不在上次换过的文字上再换。
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from openpyxl.utils.cell import get_column_letter, range_boundaries

from core.xlsx_formula_swap import MAX_FORMULA_LEN, Area, SwapPlanner, is_text, text_of, tokens_of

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

#: 分表名 →（行, 列）→ 文字
SheetTexts = dict[str, dict[tuple[int, int], str]]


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

    @property
    def cells(self) -> int:
        area = self.filled
        return 1 if area is None else (area.last_row - area.first_row + 1) * (area.last_col - area.first_col + 1)


class FormulaTextCheck:
    def __init__(self, originals: SheetTexts | None, formulas: SheetTexts | None = None) -> None:
        #: 续译时原文件里各格的文字：写入源是上次的成品，已经译过的格子只有和原文件比才看得出来。
        #: 不是续译时是空的，``None`` 表示该有却读不了。
        self._originals = originals
        #: 续译时原文件里各格的公式；读不到公式的（.xls）是空的，不是续译时是 ``None``。
        self._original_formulas = formulas
        #: 译过的格子原来的文字（小写），和译成的文字（只在续译时记）。
        self._changed: set[str] = set()
        self._written: set[str] = set()
        #: 分表名 →（去掉引用的公式, 里面的文字）→ 公式
        self._formulas: dict[str, dict[tuple[str, tuple[str, ...]], list[_Formula]]] = {}
        #: 分表名 → [(第一格, 写法, 里面的文字, 在哪里)]：条件格式、数据有效性，只列不换
        self._rules: dict[str, list[tuple[str, str, tuple[str, ...], str]]] = {}
        self._planner = SwapPlanner()
        #: 分表名 → 单元格 → 新公式，``findings`` 之后才有
        self.edits: dict[str, dict[str, str]] = {}
        #: 换过的公式，给日志用：（分表名, 单元格, 一共几格, 原公式, 新公式）
        self.swapped: list[tuple[str, str, int, str, str]] = []

    def sheet(self, name: str, *, untouched: bool = False) -> None:
        self._planner.sheet(name, untouched=untouched)

    def cell(
        self, sheet: str, row: int, col: int, element: Any, before: str | None, after: str | None, *, stored: bool = True
    ) -> None:
        """写完的一格。``element`` 是公式；``before``、``after`` 是写入前后显示的文字；``stored``：存着计算结果。"""
        if element is not None and before == after:  # 公式还留着
            if before or not stored:
                self._planner.live_cell(sheet, row, col)
            self.formula(sheet, row, col, element)
            return
        old = (self._originals or {}).get(sheet, {}).get((row, col)) or before
        if old and after:
            self._planner.text_cell(sheet, row, col, old, after)
        if old and after is not None and _key(old) != _key(after):
            self._changed.add(_key(old))
            if self._original_formulas is not None:
                self._written.add(_key(after))

    def formula(self, sheet: str, row: int, col: int, element: Any) -> None:
        text = element.text or ""
        if '"' in text and (words := tuple(dict.fromkeys(w for w in _literals(text) if w.strip()))):
            found = _Formula(row, col, text, _filled(sheet, element), element.get("t") in (None, "normal", "shared"))
            self._formulas.setdefault(sheet, {}).setdefault((_REFERENCE_RE.sub("#", text), words), []).append(found)

    def rule(self, sheet: str, cell: str, text: str, where: str) -> None:
        """条件格式、数据有效性里的一条公式或下拉选项。"""
        words = [word for literal in _literals(text) for word in (literal, *literal.split(",")) if word.strip()]
        if words:
            self._rules.setdefault(sheet, []).append((cell, text, tuple(dict.fromkeys(words)), where))

    def findings(self) -> list[dict[str, str]]:
        """每条公式一项，形状和 ``review_positions`` 一样；成片填充的合成一项，每张表条数有上限。"""
        self._changed.discard("")
        self._all_text = "\n".join(self._changed)
        self._wildcards: dict[str, bool] = {}
        items: list[dict[str, str]] = []
        for sheet, groups in self._formulas.items():
            doubtful: list[tuple[str, str, str]] = []
            swapped: list[tuple[str, str, str]] = []
            unsure: list[tuple[str, str]] = []
            for (_, words), formulas in groups.items():
                if self._originals is None:
                    if hits := [word for word in words if self._translated(word)]:
                        doubtful.append((formulas[0].cell, formulas[0].text, _action(hits, _total(formulas))))
                    else:
                        unsure.append((formulas[0].cell, formulas[0].text))
                    continue
                kept: list[tuple[_Formula, str, list[str]]] = []
                done: dict[tuple[tuple[str, str], ...], list[tuple[_Formula, str, str]]] = {}
                for formula in formulas:
                    source, new, pairs, hits = self._decide(sheet, formula, words)
                    if new != formula.text:
                        self.edits.setdefault(sheet, {})[formula.cell] = new
                    if hits:
                        kept.append((formula, source, hits))
                    elif pairs:
                        done.setdefault(tuple(pairs), []).append((formula, source, new))
                if kept:
                    formula, source, hits = kept[0]
                    doubtful.append((formula.cell, source, _action(hits, _total([entry[0] for entry in kept]))))
                for pairs, entries in done.items():
                    formula, source, new = entries[0]
                    count = _total([entry[0] for entry in entries])
                    self.swapped.append((sheet, formula.cell, count, source, new))
                    swapped.append((formula.cell, source, _swapped_action(pairs, count)))
            doubtful += self._rule_findings(sheet)
            _list(items, sheet, doubtful, REVIEW_CATEGORY_FORMULA_TEXT, "这张表还有 {0} 条公式也是这样，没有逐条列出，请看看结果。")
            _list(items, sheet, swapped, REVIEW_CATEGORY_FORMULA_SWAPPED, "这张表还有 {0} 条公式也换了文字，完整清单在运行日志里。")
            if unsure:
                action = f"读不了原文件，这张表有 {len(unsure)} 条公式里的文字无法核对是否受翻译影响，请看看结果。"
                items.append(_item(sheet, *unsure[0], action))
        for sheet in self._rules.keys() - self._formulas.keys():
            _list(items, sheet, self._rule_findings(sheet), REVIEW_CATEGORY_FORMULA_TEXT, "这张表还有 {0} 条公式也是这样，没有逐条列出，请看看结果。")
        return items

    def _rule_findings(self, sheet: str) -> list[tuple[str, str, str]]:
        found: list[tuple[str, str, str]] = []
        for cell, text, words, where in self._rules.get(sheet, []):
            if hits := [word for word in words if self._translated(word)]:
                found.append((cell, text, f"{where}里的文字「{_quoted(hits)}」没有翻译，相同内容的单元格已翻译，请看看结果。"))
        return found

    def _decide(
        self, sheet: str, formula: _Formula, words: tuple[str, ...]
    ) -> tuple[str, str, list[tuple[str, str]], list[str]]:
        """返回（原公式, 该写的公式, 换了哪些文字, 没把握的文字）。没把握时该写的就是原公式。"""
        tokens = None
        source = formula.text
        if self._original_formulas is not None:
            original = self._original_formulas.get(sheet, {}).get((formula.row, formula.col))
            tokens = _restored(source, original)
            if tokens is None:  # 找不到原公式：不换；上次换过的看不出对不对，也列出来
                return source, source, [], [w for w in words if self._translated(w) or _key(w) in self._written]
            source = "".join(token.value for token in tokens)
            words = tuple(dict.fromkeys(text_of(token) for token in tokens if is_text(token)))
        hits = [word for word in words if self._translated(word)]
        if not hits:
            return source, source, [], []
        tokens = tokens or tokens_of(source)
        if tokens is None or not formula.plain:
            return source, source, [], hits
        plan = self._planner.replacements(sheet, formula.row, formula.col, tokens, self._translated, formula.filled)
        if plan is None:
            return source, source, [], hits
        new = "".join(
            '"' + plan[index][1].replace('"', '""') + '"' if index in plan else token.value
            for index, token in enumerate(tokens)
        )
        if len(new) > MAX_FORMULA_LEN:
            return source, source, [], hits
        return source, new, list(dict.fromkeys(plan.values())), []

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
    if element.get("t") != "shared":
        return None
    try:
        first_col, first_row, last_col, last_row = range_boundaries(element.get("ref") or "")
        return Area(sheet, first_row or 1, first_col or 1, last_row or 1, last_col or 1)
    except (ValueError, TypeError):  # 范围写坏了：当成只有这一格
        return None


def formula_unchanged(source: str, output: str, cells: dict[str, set[str]]) -> bool:
    """续译核对：上次成品里的公式是不是原文件里这一条，最多只是文字换成了译文。

    ``cells``：原文件里一格的文字（小写）→ 成品里这些格的文字（小写）。
    """
    if source == output:
        return True
    before, after = tokens_of(source[1:]), tokens_of(output[1:])
    if before is None or after is None or len(before) != len(after):
        return False
    for old, new in zip(before, after, strict=True):
        if old.value == new.value:
            continue
        if not (is_text(old) and is_text(new)):
            return False
        word, written = (_OPERATOR_RE.sub("", text_of(token)).strip().lower() for token in (old, new))
        if written not in cells.get(word, ()):
            return False
    return True


def _restored(text: str, original: str | None) -> list | None:
    """上次成品里的公式，文字换回原文件里的写法。引用照成品的（分表可能改过名）；对不上时是 ``None``。"""
    if original is None or not original.startswith("="):
        return None
    tokens, sources = tokens_of(text), tokens_of(original[1:])
    if tokens is None or sources is None or len(tokens) != len(sources):
        return None
    for token, source in zip(tokens, sources, strict=True):
        if (token.type, token.subtype) != (source.type, source.subtype):
            return None
        if is_text(token):
            token.value = source.value
        elif token.value != source.value and token.subtype != "RANGE":
            return None
    return tokens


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
