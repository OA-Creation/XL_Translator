"""单行文字（TEXT）的取字和写回：反斜杠、花括号照字面显示，不是格式代码。零依赖，几何和取字都用。"""

from __future__ import annotations

import re
from collections.abc import Container, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

_LITERAL_PART_RE = re.compile(r"\\U\+[0-9A-Fa-f]{4}|\\M\+[1-5][0-9A-Fa-f]{4}|[\\{}]")
# 旧版本把单行文字里的「\\P」「{}」当格式代码去掉。它翻过的图重新写回时还按旧办法取字和写回，对照表才对得上。
_LITERAL: ContextVar[bool] = ContextVar("cad_single_line_literal", default=True)
# 单行文字「设备{A}」转义后和多行文字「设备\\{A\\}」一模一样：接上这个字（不会出现在图里），写回时两种才分得开。
_SINGLE_LINE_MARK = "\ufdd0"


@contextmanager
def single_line_literal(on: bool) -> Iterator[None]:
    """这一段按不按字面处理单行文字；``False`` 是旧版本的办法。"""
    token = _LITERAL.set(on)
    try:
        yield
    finally:
        _LITERAL.reset(token)


def is_literal(entity_type: str = "TEXT") -> bool:
    """这种实体的字照字面显示，没有格式代码。"""
    return entity_type == "TEXT" and _LITERAL.get()


def escape_single_line(value: str) -> str:
    """单行文字（TEXT）里的反斜杠和花括号照字面显示，不是格式代码：写成多行文字的转义（``\\\\``、``\\{``、``\\}``）。

    只在取字的一瞬间和排版写回这一段用，送翻、记录、对照表都用图上看到的写法（:func:`literal`）。
    按多行文字的规矩走时，「D:\\Pump」不会变成换行，「{A}」不会丢括号；写回单行文字时用
    :func:`unescape_single_line` 还原。字段和 ``\\U+XXXX`` 单行文字也认，原样留着。
    """
    if not _LITERAL.get() or ("\\" not in value and "{" not in value and "}" not in value):
        return value
    out: list[str] = []
    pos = 0
    while pos < len(value):
        end = scan_field_end(value, pos)
        if end is None:
            match = _LITERAL_PART_RE.match(value, pos)
            end = match.end() if match else pos + 1
            out.append("\\" if end == pos + 1 and match else "")
        out.append(value[pos:end])
        pos = end
    return "".join(out)


def unescape_single_line(text: str, source: str) -> str:
    """译文写进单行文字前还原转义，字段里的不动；原文没转义过的，译文照写。"""
    if escape_single_line(source) == source:
        return text
    out: list[str] = []
    pos = 0
    while pos < len(text):
        end = scan_field_end(text, pos)
        if end is None:
            pos += text[pos] == "\\" and text[pos + 1:pos + 2] in {"\\", "{", "}"}
            end = pos + 1
        out.append(text[pos:end])
        pos = end
    return without_mark("".join(out))


def without_mark(text: str) -> str:
    return text.replace(_SINGLE_LINE_MARK, "")


def report_source(entity: Any) -> str:
    """排版报告里的原文：单行文字里有转义的做上记号，免得认成一样写法的多行文字。"""
    return entity.text + _SINGLE_LINE_MARK if is_literal(entity.entity_type) and "\\" in entity.text else entity.text


def literal(text: str) -> str:
    """转义过的写法 → 图上看到的样子。"""
    return unescape_single_line(text, "\\")


def writing_key(text: str, taken: Container[str]) -> str:
    """单行文字写回时的键：转义过的写法；``taken``（多行文字、块属性自己的写法）里已有的，做上记号分开。"""
    key = escape_single_line(text)
    return key + _SINGLE_LINE_MARK if key != text and key in taken else key


def for_writing(unit: Any, taken: Container[str]) -> Any:
    """送翻、记录里用图上看到的写法；排版写回这一段按多行文字的规矩走，单行文字的键换成 :func:`writing_key`。"""
    if unit.entity_type != "TEXT" or (key := writing_key(unit.plain_text, taken)) == unit.plain_text:
        return unit
    return replace(unit, plain_text=key, runs=tuple(replace(run, text=writing_key(run.text, taken)) for run in unit.runs))


def scan_field_end(text: str, start: int) -> int | None:
    """从 ``start``（必须是 ``%<\\``）配对扫描嵌套 CAD 字段 ``%<...>%`` 的结束下标。"""
    if not text.startswith("%<\\", start):
        return None
    depth = 1
    pos = start + 2
    length = len(text)
    while pos < length and depth > 0:
        if text.startswith("%<", pos):
            depth += 1
            pos += 2
        elif text.startswith(">%", pos):
            depth -= 1
            pos += 2
        else:
            pos += 1
    return pos if depth == 0 else None
