"""「_原文」副本里的公式引用别的分表时，也指向那张表的原文副本。

副本里的格子没译，拿它去译过的表里找（VLOOKUP、SUMIF……）会找不到。通过定义的名称引用的
（``VLOOKUP(A1,价格表,2,0)``），名称指着译过的表，在副本里直接写成原文副本的范围。
认不准的（INDIRECT、三维引用、外部工作簿）原样留着。
"""

from __future__ import annotations

import re

from lxml import etree  # pyright: ignore[reportAttributeAccessIssue]
from openpyxl.formula import Tokenizer

from core.excel_sheet_naming import UnsafeSheetRename, rewrite_formula
from core.xlsx_formula_swap import MAX_FORMULA_LEN
from core.xlsx_names import NS_MAIN

_CELL_FORMULA = f"{{{NS_MAIN}}}f"
#: 名称只指着一张表里固定的一片格子：``数据!$A$1:$B$9``、``'数 据'!$A:$B``。带相对位置的不算。
_FIXED_AREA = re.compile(r"(?:'(?:[^']|'')+'|[^'!:\[\]()]+)!(?:\$[A-Z]{1,3}\$\d+(?::\$[A-Z]{1,3}\$\d+)?|\$[A-Z]{1,3}:\$[A-Z]{1,3}|\$\d+:\$\d+)")


class CopyFormulas:
    def __init__(self, workbook_root, titles: dict[str, str]) -> None:
        """``titles``：分表名 → 它的原文副本的名字。"""
        self._titles = titles
        sheets = [str(el.get("name") or "") for el in workbook_root.iterfind(f"{{{NS_MAIN}}}sheets/{{{NS_MAIN}}}sheet")]
        #: 分表名（整本通用的是 ""）→ 名称（小写）→ 指着原文副本的范围；指着别处的是 ""。
        self._names: dict[str, dict[str, str]] = {}
        for el in workbook_root.iterfind(f"{{{NS_MAIN}}}definedNames/{{{NS_MAIN}}}definedName"):
            at = el.get("localSheetId")
            if at is not None and not (at.isdecimal() and int(at) < len(sheets)):
                continue
            text = el.text or ""
            area = self._rewritten(text) if _FIXED_AREA.fullmatch(text) else text
            scope = "" if at is None else sheets[int(at)]
            self._names.setdefault(scope, {})[str(el.get("name") or "").casefold()] = "" if area == text else area

    def rewrite(self, sheet_xml: bytes, sheet_name: str) -> bytes:
        """``sheet_name`` 的原文副本写成什么；没有要改的时原字节返回。"""
        names = {**self._names.get("", {}), **self._names.get(sheet_name, {})}
        names = {name: area for name, area in names.items() if area}
        if b"!" not in sheet_xml and not names:
            return sheet_xml
        root = etree.fromstring(sheet_xml, etree.XMLParser(resolve_entities=False, huge_tree=True))
        changed = False
        for element in root.iter("{*}f", "{*}formula", "{*}formula1", "{*}formula2"):
            text = element.text or ""
            new = self._rewritten(text) if "!" in text else text
            if names and element.tag == _CELL_FORMULA:
                new = _without_names(new, names)
            if new != text and len(new) <= MAX_FORMULA_LEN:
                element.text = new
                changed = True
        return etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True) if changed else sheet_xml

    def _rewritten(self, text: str) -> str:
        folded = text.casefold()
        plan = {old: new for old, new in self._titles.items() if old.replace("'", "''").casefold() in folded}
        if not plan:
            return text
        try:
            return rewrite_formula(text, plan)
        except UnsafeSheetRename:
            return text


def _without_names(text: str, names: dict[str, str]) -> str:
    folded = text.casefold()
    if not any(name in folded for name in names):
        return text
    try:
        tokens = [(str(token.value), token.type == "OPERAND" and token.subtype == "RANGE") for token in Tokenizer("=" + text).items]
    except Exception:  # noqa: BLE001 - 分词器认不出的公式原样留着，不能让写入失败
        return text
    return "".join(names.get(value.casefold(), value) if reference else value for value, reference in tokens)
