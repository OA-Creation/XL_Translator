"""写完以后的工作簿里，每条公式怎么处理：不动、写死的文字跟着译文换、改成原文件里存着的数。

这里记下每格写入前后的文字、每条公式和它存着的结果；一条公式的结果会不会变由 ``core.xlsx_formula_proof`` 证明。
证不出来的改成存着的数，读它的公式就照旧。没有存结果、改不了的（``loose``），读它的公式也一律当会变。

``COUNTIF(B:B,"合格")`` → ``COUNTIF(B:B,"Pass")`` 换成那一格写完以后的整格文字：双语时是「原文⏎译文」。
比较范围里逐格核对：原来等于这段文字的格写完都等于新文字，原来不等于的写完也都不等于（两个原文译成同一个词时会多数）。
分词用 openpyxl 的 Tokenizer。
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, insort
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from typing import Any, NamedTuple

from openpyxl.formula import Tokenizer
from openpyxl.utils.cell import column_index_from_string, get_column_letter, range_boundaries

from core.xlsx_formula_proof import MAX_LITERAL_LEN, Proof, Unproven, prove

MAX_ROW, MAX_COL = 1_048_576, 16_384
#: 查的那一格里有 ``*``、``?`` 时，逐格核对译过的文字，最多核对这么多格。
_MAX_WILDCARD_CELLS = 200
#: 公式一条引一条，最多顺着找这么多遍，再长的都当会变。
_MAX_ROUNDS = 50
#: 写入后显示什么不知道的格，``after`` 用它开头：和什么都不相等。
_UNKNOWN = "\ue000未知"

_REF_RE = re.compile(
    r"(?:(?P<sheet>'(?:[^']|'')+'|[^'!:\[\]]+)!)?"
    r"(\$?)([A-Za-z]{1,3})(\$?)(\d+)(?::(\$?)([A-Za-z]{1,3})(\$?)(\d+))?"
)
_COLUMNS_RE = re.compile(r"(?:(?P<sheet>'(?:[^']|'')+'|[^'!:\[\]]+)!)?(\$?)([A-Za-z]{1,3}):(\$?)([A-Za-z]{1,3})")
_ROWS_RE = re.compile(r"(?:(?P<sheet>'(?:[^']|'')+'|[^'!:\[\]]+)!)?(\$?)(\d+):(\$?)(\d+)")
#: 名称指的地方要写死（带 ``$``）才认：不带的从哪一格用就指到哪里。
_FIXED_RE = re.compile(r"(?:'(?:[^']|'')+'|[^'!:\[\],()\s]+)!(?:\$[A-Za-z]{1,3}\$\d+(?::\$[A-Za-z]{1,3}\$\d+)?|\$[A-Za-z]{1,3}:\$[A-Za-z]{1,3}|\$\d+:\$\d+)")
#: 条件和查找值里有特殊含义的写法：通配符、开头的比较符号。
_SPECIAL_RE = re.compile(r"[*?~]|^\s*[<>=]")
#: 有字就算：``*``、``?*``。
_ANY_TEXT_RE = re.compile(r"(?:<>|=)?(?:\*+|\?\*|\*\?)")
_NUMBER_CRITERION_RE = re.compile(r"[<>=]*\s*-?[\d.,]+%?")
_LOGICAL = frozenset("true false vrai faux wahr falsch verdadero falso vero verdadeiro".split())
#: 带数字时会被 Excel 当成日期、时间的词（各语言月份名的开头）。
_DATE_WORD_RE = re.compile(
    r"(?:jan|feb|fév|fev|mar|mär|apr|avr|abr|may|mai|mag|jun|jui|giu|jul|lug|aug|aoû|aou|ago|sep|set|oct|okt|ott|out|nov|"
    r"dec|déc|dez|dic|ene|gen|янв|фев|мар|апр|мая|май|июн|июл|авг|сен|окт|ноя|дек|am$|pm$|e$|de$|[年月日时時分秒上下午]+$)"
)
class Area(NamedTuple):
    sheet: str
    first_row: int
    first_col: int
    last_row: int
    last_col: int


def tokens_of(formula: str) -> list | None:
    try:
        return Tokenizer("=" + formula).items
    except Exception:  # noqa: BLE001 - 分词器认不出的公式一律当没把握，不能让写入失败
        return None


def is_text(token) -> bool:
    return token.type == "OPERAND" and token.subtype == "TEXT"


def text_of(token) -> str:
    return token.value[1:-1].replace('""', '"')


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


class SavedValue(NamedTuple):
    """公式格里存着的结果：``kind`` 是 ``n``（数）、``b``（真假）、``e``（错误值）、``str``（文字）。"""

    kind: str
    text: str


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

    def cells_in(self, area: Area) -> Iterator[tuple[int, int]]:
        if not self._sorted:
            self.sort()
        for col, rows in self._columns.items():
            if area.first_col <= col <= area.last_col:
                for index in range(bisect_left(rows, (area.first_row, "")), len(rows)):
                    if rows[index][0] > area.last_row:
                        break
                    yield rows[index][0], col

    def __bool__(self) -> bool:
        return bool(self._columns)


class _Kept(NamedTuple):
    """译完还留着的一条公式。``cells``：用这条公式的全部格。"""

    sheet: str
    row: int
    col: int
    text: str
    filled: Area | None
    cells: list[tuple[int, int]]
    single: bool  # 各格各算各的；不是数组公式、模拟运算表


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
        #: 没有存结果的公式格：不知道显示什么。
        self._live: dict[str, _Rows] = defaultdict(_Rows)
        #: 译文里像数字、日期的格：和数字比的条件会数到它们。
        self._valuelike: dict[str, _Rows] = defaultdict(_Rows)
        self._kept: list[_Kept] = []
        self._shared: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
        self._masters: set[tuple[str, str]] = set()
        #: 分表名 →（行, 列）→ 公式格存着的结果；``None``：没有存。
        self._saved: dict[str, dict[tuple[int, int], SavedValue | None]] = defaultdict(dict)
        self._translated: dict[str, _Rows] = defaultdict(_Rows)
        self._hits: dict[tuple[str, str], _Rows] = {}
        self._wrong: dict[tuple[str, str, str], _Rows] = {}
        #: 分表名 →（行, 列）→ 写入前后的文字；没译的文字、公式显示的文字也在里面
        self._texts: dict[str, dict[tuple[int, int], tuple[str, str]]] = defaultdict(dict)
        self._text_rows: dict[str, _Rows] = defaultdict(_Rows)
        self._matches: dict[tuple[Area, Area, bool, bool], bool] = {}
        #: 另外算出来显示文字的公式格：不像存着文字的那样会换成译文，显示的字会跟着引用的格变
        self._untouched_text: set[tuple[str, int, int]] = set()
        self._unknown = 0
        #: 数组公式写在哪一格 → 结果占哪些格
        self._spills: dict[tuple[str, int, int], Area] = {}
        #: ``settle`` 的结果：（分表名, 公式写在哪一格）→ 要换的文字；分表名 →（行, 列）→ 改成的数，``None`` 是没有存
        self.edits: dict[tuple[str, int, int], dict[int, tuple[str, str]]] = {}
        self.failed: dict[str, dict[tuple[int, int], SavedValue | None]] = defaultdict(dict)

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
        self._texts[sheet][row, col] = (before, after)
        self._text_rows[sheet].add(row, col)
        if before != after:
            self._translated[sheet].add(row, col)
            if _looks_like_value(before) or _looks_like_value(after):
                self._valuelike[sheet].add(row, col)

    def kept_formula(self, sheet: str, row: int, col: int, element: Any, filled: Area | None, saved: SavedValue | None) -> None:
        """译完还留着的公式格，不管公式里有没有文字。"""
        self._saved[sheet][row, col] = saved
        if saved is None:
            self._live[sheet].add(row, col)
        elif saved.kind == "str":
            self.text_cell(sheet, row, col, saved.text, saved.text)
        kind, cells = element.get("t"), [(row, col)]
        if kind == "shared":
            key = (sheet, element.get("si") or "")
            cells = self._shared[key]
            cells.append((row, col))
            if not element.text:
                return
            self._masters.add(key)
        elif kind not in (None, "normal") and (spill := area_of(sheet, element.get("ref"))):
            self._spills[sheet, row, col] = spill
        text = "" if kind == "dataTable" else element.text or ""
        self._kept.append(_Kept(sheet, row, col, text, filled, cells, kind in (None, "normal", "shared")))

    def formula_at(self, sheet: str, cell: str) -> str:
        """这一格自己写着的公式；和别的格共用的没有，返回空的。"""
        return next((kept.text for kept in self._kept if kept.sheet == sheet and f"{get_column_letter(kept.col)}{kept.row}" == cell), "")

    def computed(self, values: dict[str, dict[tuple[int, int], SavedValue]]) -> None:
        """原文件里没存结果的公式，用另外算出来的；之后再 ``settle`` 一遍。算出错误值的不用：可能只是那个软件不认得这个函数。

        占好几格的数组公式也不用：别的格在文件里可能根本没有写。
        """
        for sheet, cells in self._saved.items():
            self._live[sheet] = _Rows()
            for (row, col), saved in cells.items():
                spill = self._spills.get((sheet, row, col))
                new = values.get(sheet, {}).get((row, col)) if saved is None and (spill is None or spill[1:3] == spill[3:]) else None
                if new is not None and new.kind != "e":
                    cells[row, col] = saved = new
                    if new.kind == "str":
                        self._untouched_text.add((sheet, row, col))
                        self.text_cell(sheet, row, col, new.text, new.text)
                if saved is None:
                    self._live[sheet].add(row, col)
        for known in (self._hits, self._wrong, self._matches, self.edits, self.failed):
            known.clear()

    def spilled(self, sheet: str, fixed: Iterable[tuple[int, int]], values: dict[tuple[int, int], SavedValue]) -> dict[tuple[int, int], SavedValue]:
        """改成数的数组公式占的别的格，原来各是什么数：没翻完的成品可能被 Excel 重新算过。文字照写好的留着。"""
        spills = [area for cell in fixed if (area := self._spills.get((sheet, *cell))) and area[1:3] != area[3:]]
        return {
            (row, col): saved for (row, col), saved in values.items() if (saved.kind != "str" or not saved.text)
            and any(area.first_row <= row <= area.last_row and area.first_col <= col <= area.last_col for area in spills)
        }  # fmt: skip

    def settle(self, *, text_may_change: bool) -> None:
        """每条公式怎么处理，记进 ``edits``、``failed``。``text_may_change``：显示文字的公式留着不译，显示的字本来就会变。"""
        for key, cells in self._shared.items():
            if key not in self._masters:  # 找不到共用的那条公式
                self._kept.append(_Kept(key[0], *cells[0], "", None, cells, True))
                self._masters.add(key)
        loose: dict[str, _Rows] = defaultdict(_Rows)
        #: 这一轮、上一轮新发现的「显示的文字会跟着译文变」的公式格（``=A2&"-"&B2``）
        fresh: dict[str, _Rows] = defaultdict(_Rows)

        def joins(sheet: str, cells: list[tuple[int, int]]) -> None:
            """公式留着，读它的那些公式照「译成了别的字」再证一遍：照样显示它的留着，按它查找、比较的改成存着的结果。"""
            for cell in cells:
                if not (saved := self._saved[sheet].get(cell)) or saved.kind != "str" or not saved.text:
                    continue
                if (spill := self._spills.get((sheet, *cell))) and spill[1:3] != spill[3:]:  # 别的格显示什么没有记
                    for row in range(spill.first_row, spill.last_row + 1):
                        for col in range(spill.first_col, spill.last_col + 1):
                            loose[sheet].add(row, col)
                elif self._rewords(sheet, *cell, saved.text):
                    fresh[sheet].add(*cell)

        def fails(sheet: str, cells: list[tuple[int, int]]) -> None:
            for cell in cells:
                saved = self._saved[sheet].get(cell)
                text = saved is not None and saved.kind == "str" and (text_may_change or (sheet, *cell) in self._untouched_text)
                if not text:  # 显示文字的照留着
                    self.failed[sheet][cell] = saved
                if saved is None or text:
                    spill = self._spills.get((sheet, *cell)) or Area(sheet, *cell, *cell)
                    for row in range(spill.first_row, spill.last_row + 1):
                        for col in range(spill.first_col, spill.last_col + 1):
                            loose[sheet].add(row, col)

        proven: list[tuple[_Kept, list[tuple[int, int]], Proof]] = []
        for formula in self._kept:
            units: list[tuple[list[tuple[int, int]], Proof | None]] = [(formula.cells, self._proof(formula, formula.filled, formula.cells, text_may_change))]
            if ((first := units[0][1]) is None or first.joins_text) and formula.single and len(formula.cells) > 1:  # 成片填充的逐格再看
                units = [([cell], self._proof(formula, Area(formula.sheet, *cell, *cell), [cell], text_may_change)) for cell in formula.cells]
            votes = Counter(tuple(sorted(proof.edits.items())) for _, proof in units if proof is not None and proof.edits)
            chosen = dict(votes.most_common(1)[0][0]) if votes else {}  # 各格共用一条，只能是一种换法
            for cells, proof in units:
                if proof is not None and proof.edits != chosen:
                    proof = self._proof(formula, Area(formula.sheet, *cells[0], *cells[0]), cells, text_may_change, chosen)
                if proof is None or proof.edits != chosen:
                    fails(formula.sheet, cells)
                else:
                    proven.append((formula, cells, proof))
                    if proof.joins_text:
                        joins(formula.sheet, cells)
        for _ in range(_MAX_ROUNDS):
            if not any(loose.values()) and not any(fresh.values()):
                break
            recent, fresh = fresh, defaultdict(_Rows)
            rest = []
            for formula, cells, proof in proven:
                if proof.anywhere or any(loose[area.sheet].first_in(area) is not None for area in proof.reads):
                    fails(formula.sheet, cells)
                elif any(rows[area.sheet].first_in(area) is not None for area in proof.reads for rows in (recent, fresh)):
                    for some in [[cell] for cell in cells] if formula.single else [cells]:
                        filled = Area(formula.sheet, *some[0], *some[0]) if formula.single else formula.filled
                        again = self._proof(formula, filled, some, text_may_change, proof.edits)
                        if again is None or again.edits != proof.edits:
                            fails(formula.sheet, some)
                            continue
                        rest.append((formula, some, again))
                        if again.shows_text:
                            joins(formula.sheet, some)
                else:
                    rest.append((formula, cells, proof))
            stable = sum(len(cells) for _, cells, _ in rest) == sum(len(cells) for _, cells, _ in proven) and not any(fresh.values())
            proven = rest
            if stable:
                break
        else:
            for formula, cells, _proof in proven:
                fails(formula.sheet, cells)
            proven = []
        for formula, _cells, proof in proven:
            if proof.edits:
                self.edits[formula.sheet, formula.row, formula.col] = proof.edits

    def _rewords(self, sheet: str, row: int, col: int, text: str) -> bool:
        """这一格重新计算后会显示别的字，是什么不知道。已经记过的返回 ``False``。"""
        if self._texts[sheet][row, col][1].startswith(_UNKNOWN):
            return False
        self._unknown += 1
        for index in (self._before, self._after):
            index[sheet, _loose(text)].remove((row, col, text, text))
        self.text_cell(sheet, row, col, text, f"{_UNKNOWN}{self._unknown}")
        for known in (self._hits, self._wrong, self._matches):
            known.clear()
        return True

    def _proof(self, formula: _Kept, filled: Area | None, cells: list[tuple[int, int]], text_may_change: bool, given: dict[int, tuple[str, str]] | None = None) -> Proof | None:
        if not (tokens := tokens_of(formula.text)):
            return None
        try:
            proof = prove(self, tokens, formula.sheet, formula.row, formula.col, filled, given)
        except Unproven:
            return None
        if proof.shows_text:
            # 存着数（或错误值）、空文字：没显示译过的那些格。存着文字：同样的字没译，它取的那一格也没译；几格拼起来的会变（``joins``）。
            shown = [self._saved[formula.sheet].get(cell) for cell in cells]
            if None in shown or (text_may_change and any(saved and saved.kind == "str" and saved.text for saved in shown)) or any((formula.sheet, *cell) in self._untouched_text for cell in cells):
                return None
        return proof

    def translated_in(self, area: Area | None) -> bool:
        return area is not None and self._translated[area.sheet].first_in(area) is not None

    def valuelike_in(self, area: Area | None) -> bool:
        """有没有译前或译后会被当成数字、日期的格；``None``：整本里有没有。"""
        return any(self._valuelike.values()) if area is None else self._valuelike[area.sheet].first_in(area) is not None

    def may_hold_text(self, area: Area) -> bool:
        """「_原文」分表的文字没记，一律当可能有。"""
        return area.sheet in self.untouched or any(rows[area.sheet].first_in(area) is not None for rows in (self._text_rows, self._live))

    def is_special(self, text: str) -> bool:
        """当条件用时会不会不按原样比：通配符、比较符号，或者会被当成数字。"""
        return bool(_SPECIAL_RE.search(text)) or _looks_like_value(text)

    def same_matches(self, area: Area, key: Area, criterion: bool, wildcards: bool) -> bool:
        """按 ``key`` 各格的内容去 ``area`` 里找，译前译后找到的是不是同样那些格。``criterion``：条件统计，文字会当成数字比。"""
        if {key.sheet, area.sheet} & self.untouched or self._live[area.sheet].first_in(area) is not None or self._live[key.sheet].first_in(key) is not None:
            return False
        if criterion and self.valuelike_in(area):
            return False
        if (known := self._matches.get((area, key, criterion, wildcards))) is None:
            pairs = {self._texts[key.sheet][cell] for cell in self._text_rows[key.sheet].cells_in(key)}
            known = self._matches[area, key, criterion, wildcards] = all(self._same_match(area, *pair, criterion, wildcards) for pair in pairs)
        return known

    def _same_match(self, area: Area, before: str, after: str, criterion: bool, wildcards: bool) -> bool:
        if wildcards and (_SPECIAL_RE.search(before) or _SPECIAL_RE.search(after)):
            if before != after or not re.search(r"[*?~]", before) or (criterion and before.lstrip()[:1] in "<>="):
                return False
            pattern = re.compile("".join({"*": ".*", "?": "."}.get(part) or re.escape(part[-1:]) for part in re.findall(r"~[*?~]|.", _exact(before), re.S)), re.S)
            for count, cell in enumerate(self._translated[area.sheet].cells_in(area)):
                old, new = self._texts[area.sheet][cell]
                if count >= _MAX_WILDCARD_CELLS or bool(pattern.fullmatch(_exact(old))) != bool(pattern.fullmatch(_exact(new))):
                    return False
            return True
        if wildcards and before != after and max(len(text.encode("utf-16-le")) // 2 for text in (before, after)) > MAX_LITERAL_LEN:
            return False  # 条件和查找值超过 255 字，Excel 给 #VALUE!
        if criterion and before != after and (_looks_like_value(before) or _looks_like_value(after)):
            return False
        return self._wrong_of(area.sheet, before, after).first_in(area) is None

    def unaffected(self, area: Area, word: str, *, criterion: bool) -> bool:
        """不换这段文字：范围里的格译了以后，符合它的还是原来那些。"""
        bare = word.removeprefix("<>") if criterion else word
        if not bare.strip() or (criterion and _ANY_TEXT_RE.fullmatch(word)):
            return True  # 译文不会是空的
        if criterion and _NUMBER_CRITERION_RE.fullmatch(bare):
            return not self.valuelike_in(area)
        if criterion and _SPECIAL_RE.search(bare.removeprefix("=")):
            return not self.translated_in(area)
        bare = bare.removeprefix("=") if criterion else bare
        return self._wrong_of(area.sheet, bare, bare).first_in(area) is None

    def new_text(self, area: Area, word: str) -> str | None:
        """范围里原来是 ``word`` 的格现在都是什么；有一格对不上就是 ``None``。"""
        if area.sheet in self.untouched:
            return word
        hits = self._hits_of(area.sheet, word)
        new = hits.first_in(area)
        if new is None:
            # 这一行暂时不是这段文字（整列填充的公式每行比自己那一格）：看同一列。
            area = area._replace(first_row=1, last_row=MAX_ROW)
            new = hits.first_in(area)
        if new is None or new.startswith(_UNKNOWN) or self._live[area.sheet].first_in(area) is not None:
            return None
        if self._wrong_of(area.sheet, word, new).first_in(area) is not None:
            return None
        return word if _exact(new) == _exact(word) else new

    def becomes(self, area: Area, word: str, new: str) -> bool:
        """范围里原来等于 ``word`` 的格，是不是正好就是写完等于 ``new`` 的那些。"""
        return self._live[area.sheet].first_in(area) is None and self._wrong_of(area.sheet, word, new).first_in(area) is None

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

    def area(self, reference: str, sheet: str, row: int, col: int, filled: Area | None, edge: str | None = None) -> Area | None:
        """写在（``row``, ``col``）的公式里这个引用，填到 ``filled`` 时读的是哪些格。``edge``：只要第一列（column）或第一行（row）。"""
        key = reference.casefold()
        if (named := self._names.get((sheet, key), self._names.get(("", key)))) is not None:
            reference = named
        elif found := self.tables(reference, filled.first_row if filled else row, filled.last_row if filled else row):
            area = Area(*found)
            if edge == "column":
                return area._replace(last_col=area.first_col)
            return area._replace(last_row=area.first_row) if edge == "row" else area
        if match := _REF_RE.fullmatch(reference):
            name, *parts = match.groups()
            corners = [parts[:4], parts[4:] if parts[5] else parts[:4]]
        elif match := _COLUMNS_RE.fullmatch(reference):
            name, *parts = match.groups()
            corners = [[parts[0], parts[1], "$", "1"], [parts[2], parts[3], "$", str(MAX_ROW)]]
        elif match := _ROWS_RE.fullmatch(reference):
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
        if edge == "column":  # 首列随填充移动时，移到过的列都算
            shift = 0 if corners[0][0] and corners[1][0] else filled.last_col - filled.first_col
            return area._replace(last_col=min(column_index_from_string(c[1]) for c in corners) + shift)
        if edge == "row":
            shift = 0 if corners[0][2] and corners[1][2] else filled.last_row - filled.first_row
            return area._replace(last_row=min(int(c[3]) for c in corners) + shift)
        return area


def area_of(sheet: str, ref: str | None) -> Area | None:
    try:
        first_col, first_row, last_col, last_row = range_boundaries(ref or "")
        return Area(sheet, first_row or 1, first_col or 1, last_row or 1, last_col or 1)
    except (ValueError, TypeError):  # 范围写坏了
        return None


__all__ = ["Area", "SavedValue", "SwapPlanner", "area_of", "is_text", "text_of", "tokens_of"]
