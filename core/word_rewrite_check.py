"""「复核译文」写回以前版本的任务时，拿重新生成的 Word 和现有成品核对页眉页脚、编号格式。

以前的记录里没有这两步的结果，只能推出来：页眉不知道当时查到了哪条记忆库，几份文件编号格式相同时
只记着第一份的回答。用改之前的译文重新生成一份，和现有成品一样，才说明推对了
（``core.review_edit.rewrite``）。用户可能在 Word 里改过正文、另存过，所以只比文字，不比字节。
"""

from __future__ import annotations

import re
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from docx.oxml import parse_xml
from docx.oxml.ns import qn
from loguru import logger

_HEADER_PART_RE = re.compile(r"word/(?:header|footer)\d*\.xml")
_PLACEHOLDER_RE = re.compile(r"%\d")
_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
#: Word 每次保存都会自己更新的域：里面的字不比。
_VOLATILE_FIELD_RE = re.compile(r"\s*(?:PAGE|NUMPAGES|SECTIONPAGES|DATE|TIME|SAVEDATE|PRINTDATE|FILENAME)\b", re.IGNORECASE)


def headers_match(produced: Path, current: Path) -> bool:
    """两份成品的页眉页脚文字一样。"""
    return _same(lambda path: {text for text in map(_part_text, _parts(path, _HEADER_PART_RE)) if text}, produced, current)


def numbering_matches(formats: Iterable[str], produced: Path, current: Path) -> bool:
    """现有成品用的编号格式和重新生成的一样；``formats`` 是这份文件用到的译好的格式。

    按列表比（列表标识 + 各级带字的格式）：用户自己加的列表不算，原文件里没用到的同名格式也不会
    被当成译文。第 5 级及以下的译文编号写成了正文里的文字，数一数以它开头的有几段。
    """
    labels = [re.compile(_PLACEHOLDER_RE.sub(lambda _match: r"\S+?", re.escape(item))) for item in sorted(set(formats))]

    def used_labels(path: Path) -> list[int]:
        lines = [line.strip() for part in _parts(path, re.compile(r"word/document\.xml")) for line in _part_text(part).split("\n")]
        return [sum(1 for line in lines if label.match(line)) for label in labels]

    return _same(used_labels, produced, current) and _same(_lists, produced, current, within=True)


def _same(read: Any, produced: Path, current: Path, *, within: bool = False) -> bool:
    try:
        ours, theirs = read(produced), read(current)
    except Exception as exc:  # noqa: BLE001 - 读不出来就是对不上：拒绝写回，成品不动
        logger.info(f"[复核译文] 核对现有成品时读取失败：{exc!r}")
        return False
    return not ours - theirs if within else ours == theirs


def _parts(path: Path, names: re.Pattern[str]) -> list[Any]:
    with zipfile.ZipFile(path) as package:
        return [parse_xml(package.read(name)) for name in package.namelist() if names.fullmatch(name)]


def _elements(root: Any) -> Iterator[Any]:
    """文档顺序的元素；``mc:Fallback`` 是同一个文本框的旧版副本，跳过。"""
    yield root
    for child in root:
        if child.tag != _FALLBACK:
            yield from _elements(child)


def _part_text(root: Any) -> str:
    """一个部件里的文字，每段（和段内换行）一行，空白归一。"""
    out: list[str] = []
    fields: list[list[Any]] = []  # 一层域一项：[域代码, 是否已到结果]
    for element in _elements(root):
        if element.tag in (qn("w:p"), qn("w:br")):
            out.append("\n")
        elif element.tag == qn("w:tab"):
            out.append(" ")
        elif element.tag == qn("w:fldChar"):
            kind = element.get(qn("w:fldCharType"))
            if kind == "begin":
                fields.append(["", False])
            elif fields and kind == "separate":
                fields[-1][1] = True
            elif fields and kind == "end":
                fields.pop()
        elif element.tag == qn("w:instrText") and fields:
            fields[-1][0] += element.text or ""
        elif element.tag == qn("w:t") and not any(shown and _VOLATILE_FIELD_RE.match(code) for code, shown in fields):
            simple = next(element.iterancestors(qn("w:fldSimple")), None)
            if simple is None or not _VOLATILE_FIELD_RE.match(simple.get(qn("w:instr")) or ""):
                out.append(element.text or "")
    lines = (" ".join(line.split()) for line in "".join(out).split("\n"))
    return "\n".join(line for line in lines if line)


def _lists(path: Path) -> Counter[tuple[str, tuple[tuple[str, str], ...]]]:
    found: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter()
    for root in _parts(path, re.compile(r"word/numbering\.xml")):
        for owner in (*root.iter(qn("w:abstractNum")), *root.iter(qn("w:num"))):
            levels = tuple(
                (str(level.get(qn("w:ilvl"))), str(node.get(qn("w:val"))))
                for level in owner.iter(qn("w:lvl"))
                if (node := level.find(qn("w:lvlText"))) is not None
                and any(char.isalpha() for char in _PLACEHOLDER_RE.sub("", node.get(qn("w:val")) or ""))
            )
            mark = owner.find(qn("w:nsid"))
            if levels:
                found[(str(mark.get(qn("w:val"))).upper() if mark is not None else "", levels)] += 1
    return found
