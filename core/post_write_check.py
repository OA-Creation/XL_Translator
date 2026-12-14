"""写完后读一遍成品，查译文有没有真的写进去（工序 R5.15，Excel 和扩展格式）。

Word 早就在成品上体检（``core.word_quality_report._append_post_write_coverage_issues``），
CAD 写完会重新读图核对文字数和乱码。Excel 和扩展格式以前写完就交，写回的那一步出了岔子
（某一格被跳过、某个文本框没写上），用户拿到的文件里那一处还是原文，报告却说全部翻好了。

这里不重新判断「哪些该翻」，只核对一件事：**这次拿到了译文、也没有标需复核的那些原文，
在成品里还能不能原样找到**——找得到就说明译文没写进去。判据只看文字是否一字不差（去掉
空白后），不猜语言，所以不会把本来就不用翻的内容报出来。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from core.excel_coverage import _is_generated_original_sheet

#: 报告里逐条列出的上限，其余合成一行。
ISSUE_LIMIT = 50

PROBLEM_EXCEL = "输出表格里这一格仍是原文"
PROBLEM_UNIT = "输出文件里这一段仍是原文"
STATUS_TEXT = "这一处拿到了译文，但写出的文件里没有找到，请打开文件核对。"


#: 成品体检逐条找译文时，先在上一条之后多远的范围里找（字数）。相邻两条译文在成品里一般只隔
#: 几百个字（双语时中间夹着原文），这个范围只影响快慢，不影响结果。
_NEAR = 1 << 13


def _squash(text: str) -> str:
    return "".join(str(text or "").split()).casefold()


@dataclass(frozen=True)
class ExcelLeftover:
    sheet: str
    cell: str
    text: str


def excel_cells_still_source(
    output_path: str | Path,
    translated: Mapping[str, str],
    *,
    original_sheet_names: Iterable[str] = (),
) -> list[ExcelLeftover]:
    """成品工作簿里文字与某条「已译原文」一字不差的格子。

    ``translated`` 是 ``{原文: 译文}``，调用方先去掉需复核的、译文与原文相同的。原文副本分表
    （「_原文」）和公式格不看：前者本来就是原文，后者没回填显示值时公式的缓存值也还是原文。
    """
    from core.openpyxl_compat import load_workbook

    wanted = {source.strip() for source, target in translated.items() if source.strip() and target}
    if not wanted:
        return []
    found: list[ExcelLeftover] = []
    workbook = load_workbook(str(output_path), read_only=True, data_only=False)
    try:
        parents = set(workbook.sheetnames) | set(original_sheet_names)
        for ws in workbook.worksheets:
            if _is_generated_original_sheet(ws.title, parents):
                continue
            for row in ws.iter_rows():
                for cell in row:
                    value = cell.value
                    if not isinstance(value, str) or getattr(cell, "data_type", None) == "f":
                        continue
                    text = value.strip()
                    if text in wanted:
                        found.append(ExcelLeftover(ws.title, str(cell.coordinate), text))
    finally:
        workbook.close()
    return found


def missing_translations(output_texts: Iterable[str], written: Iterable[tuple[str, str]]) -> list[str]:
    """扩展格式：重新取出成品里的文字，返回找不到译文的那些（按 ``written`` 的顺序，以 id 计）。

    ``written`` 是 ``(单元 id, 译文)``。比对时去掉所有空白、不分大小写：字幕会把长译文折成
    两行、PPT 双语把译文放进新段落，这些都不算丢。

    成品里的文字一般和 ``written`` 同序，所以每条先在上一条找到的位置之后的一小段里找，找不到
    再在全文里找：结果和逐条在全文里找完全一样，但同序时不用每条都从文件开头扫起（否则是
    段数×全文长）；顺序对不上时每条只多扫 ``_NEAR`` 个字。
    """
    haystack = "\n".join(_squash(text) for text in output_texts)
    missing: list[str] = []
    cursor = 0
    for unit_id, translation in written:
        needle = _squash(translation)
        if not needle:
            continue
        found = haystack.find(needle, cursor, cursor + _NEAR + len(needle))
        if found < 0:
            found = haystack.find(needle)
        if found < 0:
            missing.append(unit_id)
        else:
            cursor = found
    return missing


__all__ = [
    "ISSUE_LIMIT",
    "PROBLEM_EXCEL",
    "PROBLEM_UNIT",
    "STATUS_TEXT",
    "ExcelLeftover",
    "excel_cells_still_source",
    "missing_translations",
]
