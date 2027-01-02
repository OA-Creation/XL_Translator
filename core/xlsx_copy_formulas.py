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
from core.xlsx_formula_proof import MAX_FORMULA_LEN
from core.xlsx_names import NS_MAIN

_CELL_FORMULA = f"{{{NS_MAIN}}}f"
#: 名称只指着一张表里固定的一片格子：``数据!$A$1:$B$9``、``'数 据'!$A:$B``。带相对位置的不算。
_FIXED_AREA = re.compile(r"(?:'(?:[^']|'')+'|[^'!:\[\]()]+)!(?:\$[A-Z]{1,3}\$\d+(?::\$[A-Z]{1,3}\$\d+)?|\$[A-Z]{1,3}:\$[A-Z]{1,3}|\$\d+:\$\d+)")


class CopyFormulas:
    def __init__(self, workbook_root, titles: dict[str, str]) -> None:
        """``titles``：分表名 → 它的原文副本的名字。"""
        self._titles = titles
        sheets = [str(el.get("name") or "") for el in workbook_root.iterfind(f"{{{NS_MAIN}}}sheets/{{{NS_MAIN}}}sheet")]
        #: 分表名（小写；整本通用的是 ""）→ 名称（小写）→ 指着原文副本的范围；指着别处的是 ""。
        self._names: dict[str, dict[str, str]] = {}
        for el in workbook_root.iterfind(f"{{{NS_MAIN}}}definedNames/{{{NS_MAIN}}}definedName"):
            at = el.get("localSheetId")
            if at is not None and not (at.isdecimal() and int(at) < len(sheets)):
                continue
            text = el.text or ""
            area = (self._rewritten(text) if _FIXED_AREA.fullmatch(text) else None) or text
            scope = "" if at is None else sheets[int(at)].casefold()
            self._names.setdefault(scope, {})[str(el.get("name") or "").casefold()] = "" if area == text else area
        self._all_names = {name for names in self._names.values() for name in names if name}

    def rewrite(self, sheet_xml: bytes, sheet_name: str) -> bytes:
        """``sheet_name`` 的原文副本写成什么；没有要改的时原字节返回。"""
        if b"!" not in sheet_xml and not any(area for names in self._names.values() for area in names.values()):
            return sheet_xml
        root = etree.fromstring(sheet_xml, etree.XMLParser(resolve_entities=False, huge_tree=True))
        changed = False
        for element in root.iter("{*}f", "{*}formula", "{*}formula1", "{*}formula2"):
            text = element.text or ""
            new = self._pointed(text, sheet_name, in_cell=element.tag == _CELL_FORMULA)
            if new != text and len(new) <= MAX_FORMULA_LEN:
                element.text = new
                changed = True
        return etree.tostring(root, encoding="UTF-8", xml_declaration=True, standalone=True) if changed else sheet_xml

    def _pointed(self, text: str, sheet_name: str, *, in_cell: bool) -> str:
        new = self._rewritten(text) if "!" in text else text
        if new is None:
            return text
        folded = text.casefold()
        if not any(name in folded for name in self._all_names):
            return new
        old_tokens, new_tokens = _tokens(text), _tokens(new)
        if old_tokens is None or new_tokens is None or len(old_tokens) != len(new_tokens):
            return text
        out = []
        for (old, is_reference), (value, _) in zip(old_tokens, new_tokens, strict=True):
            area = self._area_of_name(old, sheet_name) if is_reference else None
            # 名称不跟着副本走：``数据!税率`` 不能改成 ``数据_原文!税率``，那张表没有这个名称。
            out.append(value if area is None else (area if in_cell and area else old))
        return "".join(out)

    def _area_of_name(self, reference: str, sheet_name: str) -> str | None:
        """``价格表``、``数据!价格表`` 在原文副本里的范围；名称指着别处的是 ""，不是名称的是 ``None``。"""
        sheet, _, name = reference.rpartition("!")
        if "[" in sheet:
            return None  # 别的工作簿里的名称
        scope = (sheet[1:-1].replace("''", "'") if sheet.startswith("'") else sheet) or sheet_name
        for names in (self._names.get(scope.casefold(), {}), self._names.get("", {})):
            if (area := names.get(name.casefold())) is not None:
                return area
        return None

    def _rewritten(self, text: str) -> str | None:
        """引用的分表换成它的原文副本；认不准时是 ``None``。"""
        folded = text.casefold()
        plan = {old: new for old, new in self._titles.items() if old.replace("'", "''").casefold() in folded}
        try:
            return rewrite_formula(text, plan) if plan else text
        except UnsafeSheetRename:
            return None


def _tokens(text: str) -> list[tuple[str, bool]] | None:
    """（写法, 是不是引用或名称）；分词器认不出的公式是 ``None``。"""
    try:
        return [(str(token.value), token.type == "OPERAND" and token.subtype == "RANGE") for token in Tokenizer("=" + text).items]
    except Exception:  # noqa: BLE001 - 认不出的公式原样留着，不能让写入失败
        return None
