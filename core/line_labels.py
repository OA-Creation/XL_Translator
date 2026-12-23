"""译文前面写成文字的编号：写入和认已有译文用同一份（不依赖任何模块，免得绕成循环引用）。"""

from __future__ import annotations

from collections.abc import Sequence


def with_line_labels(text: str, labels: Sequence[str]) -> str:
    """译文写成文字的编号：只有一段时写在最前面，几段时各行写各行的；行数对不上就都不写。"""
    lines = [text or ""] if len(labels) == 1 else (text or "").split("\n")
    if len(lines) != len(labels):
        return text
    return "\n".join(f"{label}{line.lstrip()}" if label and line.strip() else line for label, line in zip(labels, lines))
