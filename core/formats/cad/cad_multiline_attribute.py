"""多行块属性：AutoCAD 2018 起的 DXF 把同一段字存两份。

ATTRIB / ATTDEF 自己的组码 1 是「存的」那份（单行，常常只有第一行）；``101 Embedded Object`` 后面
嵌着一段多行文字（组码 3…、1），图上显示的是它。翻译以显示的那份为准，存的那份跟着改。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

ATTRIBUTE_TYPES = frozenset({"ATTRIB", "ATTDEF"})
_BILINGUAL_JOINER = " / "


def embedded_range(records: Sequence[Any], start: int, end: int) -> tuple[int, int] | None:
    """实体 ``start:end`` 里嵌着的多行文字的范围（``101`` 之后到扩展数据之前）；没有返回 None。"""
    first = next((i for i in range(start + 1, end) if records[i].code == 101), None)
    if first is None:
        return None
    return first + 1, next((i for i in range(first + 1, end) if records[i].code >= 1000), end)


def shown_fields(
    records: Sequence[Any], start: int, end: int, plain_text: Callable[[str], str],
) -> list[int]:
    """显示的那份文字的记录下标；不是多行属性、嵌着的那段是空的，返回空列表。"""
    span = embedded_range(records, start, end)
    if span is None:
        return []
    fields = [i for i in range(*span) if records[i].code in {1, 3}]
    if not fields or records[fields[-1]].code != 1:
        return []
    return fields if plain_text("".join(records[i].value for i in fields)) else []


def stored_index(records: Sequence[Any], start: int, end: int) -> int | None:
    """存的那份文字（``101`` 之前的组码 1）的下标。"""
    for index in range(start + 1, end):
        if records[index].code == 101:
            return None
        if records[index].code == 1:
            return index
    return None


def stored_value(
    stored: str, shown: str, new_shown: str, plain_text: Callable[[str], str], encode: Callable[[str], str],
) -> str:
    """显示的那份从 ``shown`` 改成 ``new_shown`` 以后，存的那份该写什么：照它原来和显示那份的关系。

    两份一字不差、都带格式代码的写同样的内容；只存第一行的写译文第一行；其余写整段、连成一行。
    """
    plain = plain_text(stored)
    if stored == shown and plain != stored:
        return new_shown
    before = plain_text(shown).split("\n")
    after = [line.strip() for line in plain_text(new_shown).split("\n")]
    if len(before) > 1 and plain == before[0].strip():
        return encode(after[0])
    return encode(" ".join(line for line in after if line))


def bilingual_stored(stored: str, translated: str, *, below: bool) -> str:
    return f"{stored}{_BILINGUAL_JOINER}{translated}" if below else f"{translated}{_BILINGUAL_JOINER}{stored}"


def set_embedded_style(records: list[Any], start: int, end: int, style: str) -> None:
    """嵌着的多行文字自己写了文字样式（组码 7）的，一起换。"""
    span = embedded_range(records, start, end)
    for index in range(*span) if span is not None else ():
        if records[index].code == 7:
            records[index] = replace(records[index], value=style)
            return


def restore_texts(
    body: list[Any], shown: str, stored: str, chunk: Callable[[str], list[str]],
) -> list[Any]:
    """两份都改回原文（``body`` 是 ``0`` 之后的记录）。"""
    marker = next((i for i, record in enumerate(body) if record.code == 101), None)
    if marker is None:
        return body
    out = list(body)
    fields = [i for i in range(marker + 1, len(out)) if out[i].code in {1, 3}]
    if fields:
        template = out[fields[0]]
        chunks = chunk(shown) or [""]
        width = len(template.code_text or "")
        texts = [
            replace(template, code=code, value=value, code_text=str(code).rjust(width))
            for code, value in [*((3, value) for value in chunks[:-1]), (1, chunks[-1])]
        ]
        for index in reversed(fields):
            del out[index]
        out[fields[0]:fields[0]] = texts
    first = next((i for i in range(marker) if out[i].code == 1), None)
    if first is not None:
        out[first] = replace(out[first], value=stored)
    return out
