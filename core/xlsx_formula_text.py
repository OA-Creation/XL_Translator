"""公式里写死的文字没有跟着单元格翻译时列出来（只列，不改公式也不改译文）。

``COUNTIF(B:B,"合格")`` 数的是「合格」，单元格译成「合格\\nPass」以后，重新计算就变成 0。
不分析公式怎么用这段文字：公式里的文字只要和本工作簿里某个译过的格子原来的内容相同就列出来，
宁可多列几条。开头的 ``<``、``>``、``=`` 去掉再比一次；带 ``*``、``?`` 的，各段文字都在译过的内容里
出现就算。用 ``&`` 拼出来的文字不核对。
"""

from __future__ import annotations

import re
from typing import Any

from openpyxl.utils.cell import get_column_letter, range_boundaries

REVIEW_CATEGORY_FORMULA_TEXT = "formula_text_mismatch"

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


class FormulaTextCheck:
    def __init__(self, originals: SheetTexts | None) -> None:
        #: 续译时原文件里各格的文字：写入源是上次的成品，已经译过的格子只有和原文件比才看得出来。
        #: 不是续译时是空的，``None`` 表示该有却读不了。
        self._originals = originals
        #: 译过的格子原来的文字（小写）。
        self._changed: set[str] = set()
        #: 分表名 →（去掉引用的公式, 里面的文字）→ [第一格, 公式, 一共几格]
        self._formulas: dict[str, dict[tuple[str, tuple[str, ...]], list]] = {}

    def cell(self, sheet: str, row: int, col: int, element: Any, before: str | None, after: str | None) -> None:
        """写完的一格。``element`` 是公式；``before``、``after`` 是写入前后显示的文字。"""
        if element is not None and before == after:  # 公式还留着
            text = element.text or ""
            if '"' in text and (words := tuple(dict.fromkeys(w for w in _literals(text) if w.strip()))):
                group = self._formulas.setdefault(sheet, {}).setdefault(
                    (_REFERENCE_RE.sub("#", text), words), [f"{get_column_letter(col)}{row}", text, 0]
                )
                group[2] += _shared_cells(element)
            return
        old = (self._originals or {}).get(sheet, {}).get((row, col)) or before
        if old and after is not None and _key(old) != _key(after):
            self._changed.add(_key(old))

    def findings(self) -> list[dict[str, str]]:
        """每条公式一项，形状和 ``review_positions`` 一样；成片填充的合成一项，每张表条数有上限。"""
        self._changed.discard("")
        self._all_text = "\n".join(self._changed)
        self._wildcards: dict[str, bool] = {}
        items: list[dict[str, str]] = []
        for sheet, groups in self._formulas.items():
            listed = 0
            rest: list[tuple[str, str]] = []
            unsure: list[tuple[str, str]] = []
            for (_, words), (cell, text, count) in groups.items():
                if not (hits := [word for word in words if self._translated(word)]):
                    if self._originals is None:
                        unsure.append((cell, text))
                elif listed < _MAX_ITEMS_PER_SHEET:
                    listed += 1
                    items.append(_item(sheet, cell, text, _action(hits, count)))
                else:
                    rest.append((cell, text))
            if rest:
                items.append(_item(sheet, *rest[0], f"这张表还有 {len(rest)} 条公式也是这样，没有逐条列出，请看看结果。"))
            if unsure:
                action = f"读不了原文件，这张表有 {len(unsure)} 条公式里的文字无法核对是否受翻译影响，请看看结果。"
                items.append(_item(sheet, *unsure[0], action))
        return items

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


def _shared_cells(element: Any) -> int:
    """共用这条公式的一共几格；不是共用公式时是 1。"""
    if element.get("t") != "shared":
        return 1
    try:
        first_col, first_row, last_col, last_row = range_boundaries(element.get("ref") or "A1")
        return ((last_col or 1) - (first_col or 1) + 1) * ((last_row or 1) - (first_row or 1) + 1)
    except (ValueError, TypeError):  # 范围写坏了只影响显示的格数
        return 1


def _action(words: list[str], count: int) -> str:
    quoted = "」「".join([*words[:5], "…"] if len(words) > 5 else words)
    text = f"公式里的文字「{quoted}」没有翻译，相同内容的单元格已翻译，"
    return text + (f"同样的公式共 {count} 格，请看看结果。" if count > 1 else "请看看结果。")


def _item(sheet: str, cell: str, text: str, action: str) -> dict[str, str]:
    where = {"worksheet": sheet, "cell": cell, "excerpt": f"={text}"}
    return {**where, "category": REVIEW_CATEGORY_FORMULA_TEXT, "severity": "needs_review", "action": action}
