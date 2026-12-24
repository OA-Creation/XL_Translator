"""写完后读一遍成品，查译文有没有真的写进去（工序 R5.15，Excel 和扩展格式）。

Word 早就在成品上体检（``core.word_quality_report._append_post_write_coverage_issues``），
CAD 写完会重新读图核对文字数和乱码。Excel 和扩展格式以前写完就交，写回的那一步出了岔子
（某一格被跳过、某个文本框没写上），用户拿到的文件里那一处还是原文，报告却说全部翻好了。

这里不重新判断「哪些该翻」，只核对一件事：**这次拿到了译文、也没有标需复核的那些原文，
在成品里还能不能原样找到**——找得到就说明译文没写进去。判据只看文字是否一字不差（去掉
空白后），不猜语言，所以不会把本来就不用翻的内容报出来。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from core.excel_coverage import is_copy_in_output

#: 报告里逐条列出的上限，其余合成一行。
ISSUE_LIMIT = 50

PROBLEM_EXCEL = "输出表格里这一格仍是原文"
PROBLEM_UNIT = "输出文件里这一段仍是原文"
STATUS_TEXT = "这一处拿到了译文，但写出的文件里没有找到，请打开文件核对。"


#: 成品体检逐条找译文时，先在上一条之后多远的范围里找（字数）。相邻两条译文在成品里一般只隔
#: 几百个字（双语时中间夹着原文），这个范围只影响快慢，不影响结果。
_NEAR = 1 << 13

#: 分在几处写回的单元，双语成品里一处的原文之后、这一处的译文之前允许夹的格式代码（去空白后的
#: 字数），如字幕的 ``</i><i>``、``{\i0}``。
_CODES = 64

#: 夹在中间的只能是格式代码：``<i>``、``</font>`` 这类标签，ASS 的 ``{\i1}`` 和 ``\N``、``\h``。
#: 以前允许任意 64 个字，极少数漏写时，隔壁一条里相同的文字会被当成这一处的译文（800 条约 1 例）。
_CODE_RUN = re.compile(r"(?:<[^<>]{1,64}>|\{[^{}]{0,64}\}|\\[nh])*")

_PIECE = re.compile(r"<\s*g\s*(\d+)\s*>(.*?)<\s*/\s*g\s*\1\s*>", re.IGNORECASE | re.DOTALL)


_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def _squash(text: str) -> str:
    return "".join(str(text or "").split()).casefold()


def _across_lines(translation: str) -> re.Pattern[str] | None:
    """多行译文：允许成品里在**译文自己的换行处**多出一个段与段之间的分隔（``\\n``），别处不许。

    长段落按行切成几个单元（txt/md 每个单元至多 1500 字），写进去的译文行长与原文不同，重新取出时
    切的位置跟着变，一个单元的译文可能分在相邻两段里；切口一定落在成品的换行处，而单元内部的换行
    正是译文自己的换行。只有一行的译文返回 ``None``（没有可以分开的地方）。
    """
    lines = [line for line in map(_squash, _LINE_BREAK.split(str(translation or ""))) if line]
    if len(lines) < 2:
        return None
    return re.compile("\n?".join(map(re.escape, lines)))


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
    ``original_sheet_names`` 是原文件里照常翻译的分表名，这些表名字像副本也要看。
    """
    from core.openpyxl_compat import load_workbook

    wanted = {source.strip() for source, target in translated.items() if source.strip() and target}
    if not wanted:
        return []
    found: list[ExcelLeftover] = []
    workbook = load_workbook(str(output_path), read_only=True, data_only=False)
    try:
        order = {name: index for index, name in enumerate(workbook.sheetnames)}
        originals = tuple(original_sheet_names)
        for ws in workbook.worksheets:
            if is_copy_in_output(ws.title, order[ws.title], set(order), originals):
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


def source_pieces(marked: str) -> list[str]:
    """单元 ``marked`` 里各对 ``<gN>…</gN>`` 包住的原文，按出现的顺序；不到两段返回空表。

    格式把一个单元拆到几处写回时（字幕：一句话跨几条），每处的原文就是一对标记。
    """
    pieces = [text for _number, text in _PIECE.findall(str(marked or ""))]
    return pieces if len(pieces) > 1 else []


def _common(haystack: str, start: int, needle: str, offset: int) -> int:
    """``haystack[start:]`` 和 ``needle[offset:]`` 开头相同的字数。"""
    limit = min(len(haystack) - start, len(needle) - offset)
    size = 0
    while size < limit and haystack[start + size] == needle[offset + size]:
        size += 1
    return size


def _codes_only(haystack: str, start: int, end: int) -> bool:
    """``haystack[start:end]`` 是否只有格式代码（可以为空），且不超过 ``_CODES`` 个字。"""
    return end - start <= _CODES and _CODE_RUN.fullmatch(haystack, start, end) is not None


def _shares_follow(haystack: str, needle: str, offset: int, after: int, sources: Sequence[str]) -> bool:
    """``needle[offset:]`` 是否从 ``after``（上一处原文之后）起一段一段写着：每段与它前面的原文、
    后面的下一处原文 ``sources[0]`` 之间只隔格式代码（``_codes_only``）。"""
    first = needle[offset]
    for start in range(after, min(after + _CODES, len(haystack) - 1) + 1):
        if haystack[start] != first or not _codes_only(haystack, after, start):
            continue
        size = _common(haystack, start, needle, offset)
        if offset + size == len(needle):
            return True
        if not sources:
            continue
        nxt, stop = sources[0], start + size + _CODES + len(sources[0])
        spot = haystack.find(nxt, start + 1, stop)
        while spot >= 0:
            share = min(size, spot - start)
            if _codes_only(haystack, start + share, spot) and _shares_follow(
                haystack, needle, offset + share, spot + len(nxt), sources[1:]
            ):
                return True
            spot = haystack.find(nxt, spot + 1, stop)
    return False


def _found_in_shares(joined: str, needle: str, sources: Sequence[str]) -> bool:
    """拆到几处写回的单元：译文是否按处写进了成品（``joined`` 是各段去空白后直接相连）。

    仅译文时各处的译文前后相连，只是成品重新取出时可能分在两段里，所以先在不加分隔的全文里找；
    双语时每处都是「这一处的原文、这一处的译文」，整句译文被各处的原文隔开，所以再看是否有
    「原文 1、译文第 1 段、原文 2、译文第 2 段……」依次相连、各段拼起来正好是整句译文。
    只在成品里真有这些译文时才算找到，不会把没写进去的放过。
    """
    if joined.find(needle) >= 0:
        return True
    head = sources[0]
    spot = joined.find(head)
    while spot >= 0:
        if _shares_follow(joined, needle, 0, spot + len(head), sources[1:]):
            return True
        spot = joined.find(head, spot + 1)
    return False


def missing_translations(
    output_texts: Iterable[str],
    written: Iterable[tuple[str, str]],
    *,
    pieces: Mapping[str, Sequence[str]] | None = None,
) -> list[str]:
    """扩展格式：重新取出成品里的文字，返回找不到译文的那些（按 ``written`` 的顺序，以 id 计）。

    ``written`` 是 ``(单元 id, 译文)``。比对时去掉所有空白、不分大小写：字幕会把长译文折成
    两行、PPT 双语把译文放进新段落，这些都不算丢。

    多行的译文整句找不到时，再看成品里是否只在译文自己的换行处被分进了相邻两段（见 ``_across_lines``）：
    txt/md 的长段落按行切成几个单元，仅译文（或双语里译文较长）时重新取出切的位置变了。

    ``pieces`` 是 ``{单元 id: 各处的原文}``（``source_pieces``），给格式拆到几处写回的单元：
    这种单元整句找不到时，再按处核对（见 ``_found_in_shares``）。双语字幕里一句话跨两条，
    成品是「原文 1、译文前半；原文 2、译文后半」，整句译文本来就不连在一起。

    成品里的文字一般和 ``written`` 同序，所以每条先在上一条找到的位置之后的一小段里找，找不到
    再在全文里找：结果和逐条在全文里找完全一样，但同序时不用每条都从文件开头扫起（否则是
    段数×全文长）；顺序对不上时每条只多扫 ``_NEAR`` 个字。
    """
    texts = [_squash(text) for text in output_texts]
    haystack = "\n".join(texts)
    joined: str | None = None
    missing: list[str] = []
    cursor = 0
    for unit_id, translation in written:
        needle = _squash(translation)
        if not needle:
            continue
        found = haystack.find(needle, cursor, cursor + _NEAR + len(needle))
        if found < 0:
            found = haystack.find(needle)
        if found >= 0:
            cursor = found
            continue
        lines = _across_lines(translation)
        if lines is not None:
            hit = lines.search(haystack, cursor, cursor + _NEAR + len(needle)) or lines.search(haystack)
            if hit is not None:
                cursor = hit.start()
                continue
        sources = [piece for piece in map(_squash, (pieces or {}).get(unit_id) or ()) if piece]
        if len(sources) > 1:
            if joined is None:
                joined = "".join(texts)
            if _found_in_shares(joined, needle, sources):
                continue
        missing.append(unit_id)
    return missing


__all__ = [
    "ISSUE_LIMIT",
    "PROBLEM_EXCEL",
    "PROBLEM_UNIT",
    "STATUS_TEXT",
    "ExcelLeftover",
    "excel_cells_still_source",
    "missing_translations",
    "source_pieces",
]
