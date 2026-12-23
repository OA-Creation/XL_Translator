"""单行文字（TEXT）的取字和写回：反斜杠、花括号照字面显示，不是格式代码。零依赖，几何和取字都用。"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

_LITERAL_PART_RE = re.compile(r"\\U\+[0-9A-Fa-f]{4}|\\M\+[1-5][0-9A-Fa-f]{4}|[\\{}]")


def escape_single_line(value: str) -> str:
    """单行文字（TEXT）里的反斜杠和花括号照字面显示，不是格式代码：写成多行文字的转义（``\\\\``、``\\{``、``\\}``）。

    只在取字的一瞬间和排版写回这一段用，送翻、记录、对照表都用图上看到的写法（:func:`literal`）。
    按多行文字的规矩走时，「D:\\Pump」不会变成换行，「{A}」不会丢括号；写回单行文字时用
    :func:`unescape_single_line` 还原。字段和 ``\\U+XXXX`` 单行文字也认，原样留着。
    """
    if "\\" not in value and "{" not in value and "}" not in value:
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
    return "".join(out)


def literal(text: str) -> str:
    """转义过的写法 → 图上看到的样子。"""
    return unescape_single_line(text, "\\")


def for_writing(unit: Any) -> Any:
    """送翻、记录里用图上看到的写法；排版写回这一段按多行文字的规矩走，单行文字的键换成转义过的。"""
    if unit.entity_type != "TEXT" or escape_single_line(unit.plain_text) == unit.plain_text:
        return unit
    runs = tuple(replace(run, text=escape_single_line(run.text)) for run in unit.runs)
    return replace(unit, plain_text=escape_single_line(unit.plain_text), runs=runs)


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
