"""Excel「表格」（Ctrl+T 建的那种）的列名跟着标题格的译文走。

表格定义（``xl/tables/tableN.xml``）里每列另存一份列名，必须和标题格的文字一样；公式里的
``表1[数量]`` 按这个列名找列。标题格写进译文后，这里同步列名、汇总行的文字（``totalsRowLabel``）
和用到列名的公式。没有表格、或标题格没改的工作簿，任何部件都不动。

Excel 对列名的两条规则：同一张表格里不能重名（不分大小写），重名的在后面加序号，标题格跟着加；
最长 255 字，超过的这一格保持原文（译文不截短）。
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree  # pyright: ignore[reportAttributeAccessIssue]
from openpyxl.utils.cell import range_boundaries
from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

from core.opc_package import OpcPackage, rels_path, resolve_part
from core.xlsx_names import NS_MAIN, REL_TYPE_TABLE

MAX_COLUMN_NAME_LEN = 255

_FORMULA_TAGS = frozenset({"f", "formula", "formula1", "formula2"})
_TABLE_FORMULA_TAGS = frozenset({"calculatedColumnFormula", "totalsRowFormula"})
_CONTROL_RE = re.compile(r"_x(000[aA]|000[dD]|0009)_")
_INDIRECT_RE = re.compile(r"\bINDIRECT\(\s*$", re.IGNORECASE)
_TOKEN_RE = re.compile(
    r'"(?:[^"]|"")*"'  # 文字
    r"|'(?:[^']|'')*'"  # 带引号的分表名
    r"|(?P<table>(?<![\w.\\!])[\w.\\]+)(?=\[)"  # 表格名，后面跟着 [；前面有 ! 的是别的工作簿里的表格
    r"|\["  # 别的工作簿：[1]Sheet1!A1
)


def _parse(data: bytes):
    return etree.fromstring(data, parser=etree.XMLParser(huge_tree=True, resolve_entities=False))


def _serialize(root) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _stored(text: str) -> str:
    """单元格文字 → 部件里存的列名（换行写成 ``_x000a_``，Excel 自己就是这么存的）。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("\n", "_x000a_").replace("\t", "_x0009_")


def _shown(name: str) -> str:
    """部件里存的列名 → 公式里写的列名（换行就是换行）。"""
    decoded = _CONTROL_RE.sub(lambda match: chr(int(match.group(1), 16)), name)
    return decoded.replace("\r\n", "\n").replace("\r", "\n")


def _key(name: str) -> str:
    return _shown(name).casefold()


@dataclass
class _Table:
    part: str
    sheet_part: str
    root: etree._Element
    names: tuple[str, ...]
    header_row: int | None
    first_row: int  # 数据行的第一行和最后一行
    last_row: int
    totals_row: int | None
    first_col: int
    columns: list[etree._Element]
    #: 原列名（``_key``）→ 第几列；列名写进译文以后公式里还是原列名，到 ``finish`` 才一起改。
    places: dict[str, int]
    #: 改了名的列：原列名（``_key``）→ 新列名（公式里的写法）。
    renamed: dict[str, str] = field(default_factory=dict)
    #: 汇总行写了译文的列：列序号 → 新的 ``totalsRowLabel``。标题格没改时不写，部件原样不动。
    totals_labels: dict[int, str] = field(default_factory=dict)
    dirty: bool = False

    def formulas(self) -> Iterator[tuple[tuple[str, int, str], etree._Element, tuple[int, int, int]]]:
        """定义里的计算列、汇总行公式：（部件名, 第几列, 标签名）、元素、用在哪些格（列, 首行, 末行）。"""
        for index, column in enumerate(self.columns):
            for element in column.iterchildren(etree.Element):
                tag = etree.QName(element).localname
                rows = (self.first_row, self.last_row)
                if tag == "totalsRowFormula":  # 汇总行关掉以后公式还留着，不管任何一格
                    rows = (self.last_row + 1, self.totals_row or self.last_row)
                if tag in _TABLE_FORMULA_TAGS and element.text:
                    yield (self.part, index, tag), element, (self.first_col + index, *rows)


@dataclass
class TableSync:
    """一本工作簿里的全部表格。写单元格时逐格 ``claim``，写完以后 ``finish``。"""

    tables: list[_Table] = field(default_factory=list)
    _cells: dict[tuple[str, int, int], tuple[_Table, int]] = field(default_factory=dict)

    @classmethod
    def load(cls, package: OpcPackage, sheet_parts: Iterable[str]) -> TableSync:
        sync = cls()
        for sheet_part in sheet_parts:
            rels = package.read(rels_path(sheet_part))
            if rels is None or b"/table" not in rels:
                continue
            for rel in _parse(rels):
                if rel.get("Type") != REL_TYPE_TABLE or rel.get("TargetMode") == "External":
                    continue
                part = resolve_part(sheet_part, rel.get("Target") or "")
                data = package.read(part)
                table = _read_table(part, data, sheet_part) if data is not None else None
                if table is None:
                    continue
                sync.tables.append(table)
                for index in range(len(table.columns)):
                    for row in (table.header_row, table.totals_row):
                        if row is not None:
                            sync._cells[(sheet_part, row, table.first_col + index)] = (table, index)
        return sync

    def area(self, reference: str, first_row: int, last_row: int) -> tuple[str, int, int, int, int] | None:
        """``表1[数量]`` 读的是哪些格：（分表部件, 首行, 首列, 末行, 末列），认不出时是 ``None``。

        ``first_row``、``last_row``：公式用在哪几行，``[#This Row]`` 读的就是这几行。公式里要还是原列名。
        """
        name, bracket, body = reference.partition("[")
        table = next((table for table in self.tables if name.casefold() in table.names), None)
        if table is None or (bracket and not body.endswith("]")):
            return None
        parts = {"#data": (table.first_row, table.last_row), "#this row": (max(first_row, table.first_row), min(last_row, table.last_row))}
        if table.header_row:
            parts["#headers"] = (table.header_row, table.header_row)
        if table.totals_row:
            parts["#totals"] = (table.totals_row, table.totals_row)
        parts["#all"] = (table.header_row or table.first_row, table.totals_row or table.last_row)
        body = body[:-1]
        if this_row := body.startswith("@"):
            body = body[1:]
        pieces = list(_pieces(body)) if body.lstrip().startswith("[") else [(body, True)] if body else []
        columns, rows = [], [parts["#this row"]] if this_row else []
        for piece, bracketed in pieces:
            if not bracketed:
                if piece.strip() not in ("", ",", ":"):
                    return None
            elif (found := parts.get(piece.strip().casefold())) is not None:
                rows.append(found)
            elif (at := table.places.get(_key(_unescape(piece)))) is not None:
                columns.append(table.first_col + at)
            else:
                return None
        if len(columns) > 2:
            return None
        rows, columns = rows or [parts["#data"]], columns or [table.first_col, table.first_col + len(table.columns) - 1]
        area = (min(first for first, _ in rows), min(columns), max(last for _, last in rows), max(columns))
        return (table.sheet_part, *area) if area[0] <= area[2] else None

    def claim(self, sheet_part: str, row: int, col: int, text: str) -> str | None:
        """这一格要写成 ``text``：是标题格或汇总文字时同步表格定义。

        返回真正该写的文字（重名时带序号）；``None`` 表示列名超长，这一格保持原文。
        """
        found = self._cells.get((sheet_part, row, col))
        if found is None:
            return text
        table, index = found
        column = table.columns[index]
        if row != table.header_row:
            if column.get("totalsRowLabel") is not None:
                table.totals_labels[index] = _stored(text)
            return text
        taken = {_key(str(other.get("name") or "")) for other in table.columns if other is not column}
        unique, number = text, 2
        while _key(_stored(unique)) in taken:
            unique = f"{text}{number}"
            number += 1
        if len(unique) > MAX_COLUMN_NAME_LEN:
            return None
        stored = _stored(unique)
        table.renamed[_key(str(column.get("name") or ""))] = _shown(stored)
        column.set("name", stored)
        table.dirty = True
        return unique

    def finish(self, package: OpcPackage, sheet_parts: Iterable[str], workbook_root) -> bool:
        """改用到列名的公式（各分表、表格自己的计算列、定义的名称），写回表格部件。

        ``sheet_parts`` 要包括新克隆的原文分表：它们的公式指向同一张表格。
        返回 ``workbook_root`` 有没有改动。
        """
        renames = {name: table.renamed for table in self.tables if table.renamed for name in table.names}
        workbook_changed = False
        if renames:
            for part in sheet_parts:
                data = package.read(part)
                if data is None or b"[" not in data:
                    continue
                root = _parse(data)
                if _rewrite_elements(root, _FORMULA_TAGS, renames):
                    package.write(part, _serialize(root))
            for table in self.tables:
                table.dirty |= _rewrite_elements(table.root, _TABLE_FORMULA_TAGS, renames)
            workbook_changed = _rewrite_elements(workbook_root, frozenset({"definedName"}), renames)
        for table in self.tables:
            if table.renamed:
                for index, label in table.totals_labels.items():
                    table.columns[index].set("totalsRowLabel", label)
            if table.dirty:
                package.write(table.part, _serialize(table.root))
        return workbook_changed


def _read_table(part: str, data: bytes, sheet_part: str = "") -> _Table | None:
    root = _parse(data)
    columns_el = root.find(f"{{{NS_MAIN}}}tableColumns")
    if columns_el is None:
        return None
    try:
        first_col, first_row, _last_col, last_row = range_boundaries(str(root.get("ref") or ""))
    except ValueError:
        return None
    if first_col is None or first_row is None or last_row is None:
        return None
    names = {str(root.get(attr) or "").casefold() for attr in ("name", "displayName")} - {""}
    headed, totalled = root.get("headerRowCount") != "0", (root.get("totalsRowCount") or "0") != "0"
    return _Table(
        part=part,
        sheet_part=sheet_part,
        root=root,
        names=tuple(names),
        header_row=first_row if headed else None,
        first_row=first_row + headed,
        last_row=last_row - totalled,
        totals_row=last_row if totalled else None,
        first_col=first_col,
        columns=(columns := columns_el.findall(f"{{{NS_MAIN}}}tableColumn")),
        places={_key(str(column.get("name") or "")): at for at, column in enumerate(columns)},
    )


def column_positions(path: str | Path) -> dict[str, dict[str, str]]:
    """工作簿里各张表格的列名 → 第几列，形状和 ``rewrite_structured_references`` 的 ``renames`` 一样。

    续译核对时把公式里的列名换成列的位置再比：上次的成品里列名跟着标题格译过，原文件里没有。
    """
    positions: dict[str, dict[str, str]] = {}
    with zipfile.ZipFile(path) as archive:
        for part in archive.namelist():
            if "/tables/" not in part or not part.endswith(".xml"):
                continue
            try:
                table = _read_table(part, archive.read(part))
            except etree.XMLSyntaxError:  # 部件写坏了：这张表格的列名照原样比
                continue
            if table is not None:
                columns = {name: f"\0{at}" for name, at in table.places.items()}
                positions.update(dict.fromkeys(table.names, columns))
    return positions


def comparable_formula(value: object, positions: dict[str, dict[str, str]]) -> object:
    """openpyxl 读到的公式 → 续译核对时拿来比的内容；列名换成第几列。

    数组公式、模拟运算表读出来是对象，它们的 ``repr`` 是内存地址，每次都不同，要取里面的内容。
    """
    if isinstance(value, ArrayFormula):
        return ("array", value.ref, rewrite_structured_references(value.text or "", positions))
    if isinstance(value, DataTableFormula):
        return tuple(value)
    return rewrite_structured_references(value, positions) if isinstance(value, str) else value


def _rewrite_elements(root, tags: frozenset[str], renames: dict[str, dict[str, str]]) -> bool:
    changed = False
    for element in root.iter(etree.Element):
        if element.text and "[" in element.text and etree.QName(element).localname in tags:
            new = rewrite_structured_references(element.text, renames)
            if new != element.text:
                element.text = new
                changed = True
    return changed


def rewrite_structured_references(formula: str, renames: dict[str, dict[str, str]]) -> str:
    """把 ``表名[列名]`` 里改了名的列换成新列名，其余一字不动。

    ``renames`` 是 表名（小写）→ {原列名（``_key``）→ 新列名}。文字里的内容不改，
    只有 ``INDIRECT("表1[数量]")`` 例外：那串文字就是引用。
    """
    out: list[str] = []
    position = 0
    while match := _TOKEN_RE.search(formula, position):
        out.append(formula[position : match.start()])
        token = match.group()
        position = match.end()
        if token.startswith('"') and _INDIRECT_RE.search(formula, 0, match.start()):
            inner = rewrite_structured_references(token[1:-1].replace('""', '"'), renames)
            token = '"' + inner.replace('"', '""') + '"'
        elif token == "[" or match.group("table"):
            start = match.start() if token == "[" else position
            end = _closing_bracket(formula, start)
            if end is None:
                position = match.start()
                break
            columns = renames.get(token.casefold())
            body = formula[start + 1 : end]
            if token == "[":
                token = f"[{body}]"
            else:
                token += f"[{_rewrite_specifier(body, columns) if columns else body}]"
            position = end + 1
        out.append(token)
    out.append(formula[position:])
    return "".join(out)


def _closing_bracket(text: str, start: int) -> int | None:
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char == "'":
            index += 1
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _rewrite_specifier(body: str, columns: dict[str, str]) -> str:
    """方括号里的内容：``列``、``@列``、``[#This Row],[列]``、``[列1]:[列2]``。"""
    prefix = "@" if body.startswith("@") and _key(_unescape(body)) not in columns else ""
    rest = body[len(prefix) :]
    if not rest.lstrip().startswith("["):
        return prefix + _renamed(rest, columns)
    out: list[str] = [prefix]
    for piece, bracketed in _pieces(rest):
        out.append(f"[{_renamed(piece, columns)}]" if bracketed else piece)
    return "".join(out)


def _pieces(text: str) -> Iterator[tuple[str, bool]]:
    position = 0
    while (start := text.find("[", position)) >= 0:
        end = _closing_bracket(text, start)
        if end is None:
            break
        yield text[position:start], False
        yield text[start + 1 : end], True
        position = end + 1
    yield text[position:], False


def _renamed(name: str, columns: dict[str, str]) -> str:
    new = columns.get(_key(_unescape(name)))
    return name if new is None else re.sub(r"([\[\]#'])", r"'\1", new)


def _unescape(name: str) -> str:
    return re.sub(r"'(.)", r"\1", name, flags=re.DOTALL)


__all__ = ["MAX_COLUMN_NAME_LEN", "TableSync", "column_positions", "comparable_formula", "rewrite_structured_references"]
