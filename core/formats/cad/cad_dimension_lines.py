"""写成几行的尺寸标注替代文字（``<>\\P净距``、``<>\\X净距``）：译文各归各行。

``\\P`` 是换行，``\\X`` 把后面的字放到尺寸线下面。送翻译的那份里两种都是换行符，
写回时一行对一行，原文的分行写法和格式代码都不动。
"""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence

# 转义的反斜杠、动态字段和堆叠整个跳过，里面的 \P、\X 不算分行。
_BREAK_RE = re.compile(r"\\[~\\{}]|%<\\.*?>%|\\[Ss][^;]*;|(\\[PX])", re.DOTALL)

# 一行头上的格式代码和左括号、正文、尾上的右括号。
_EDGES_RE = re.compile(r"((?:\{|\\[fFhHwWcCaAtTqQp][^;]*;|\\[LlOoKk]|\s)*)(.*?)(\}*)", re.DOTALL)


def _split(original: str) -> tuple[list[str], list[str]]:
    """每一行的原文（带格式代码）和行与行之间的分行代码。"""
    lines: list[str] = []
    breaks: list[str] = []
    cursor = 0
    for match in _BREAK_RE.finditer(original):
        if match.group(1) is None:
            continue
        lines.append(original[cursor:match.start()])
        breaks.append(match.group(1))
        cursor = match.end()
    return [*lines, original[cursor:]], breaks


def dimension_plain(original: str, plain_text: Callable[[str], str]) -> str:
    """替代文字的纯文字：``\\X`` 和 ``\\P`` 一样变成换行符。"""
    lines, breaks = _split(original)
    return "\n".join(plain_text(line) for line in lines).strip() if "\\X" in breaks else plain_text(original)


def _pairs(sources: Sequence[str], translated: str) -> list[tuple[str, str]] | None:
    """原文的每一行 → 译文的对应行，空行不比；行数对不上时为 None。"""
    filled = [line for line in sources if line.strip()]
    targets = [line.strip() for line in translated.split("\n") if line.strip()]
    if len(targets) == 1 and len(filled) == 2:
        # 模型把「测量值 / 文字」两行并成了一行：测量值在头或尾的，照原样拆开。
        whole = targets[0]
        if filled[0].strip() == "<>" and whole.startswith("<>"):
            targets = ["<>", whole[2:].strip()]
        elif filled[1].strip() == "<>" and whole.endswith("<>"):
            targets = [whole[:-2].strip(), "<>"]
    if len(filled) != len(targets):
        return None
    queue = iter(targets)
    return [(line, next(queue) if line.strip() else "") for line in sources]


def _balanced(line: str) -> bool:
    bare = re.sub(r"\\[{}\\]", "", line)
    depth = 0
    for char in bare:
        depth += (char == "{") - (char == "}")
        if depth < 0:
            return False
    return depth == 0


def write_lines(
    original: str, translated: str, write_line: Callable[[str, str], str], plain_text: Callable[[str], str],
    *, below: bool | None = None,
) -> tuple[str, list[tuple[bool, str]]] | None:
    """几行的替代文字写好译文以后的值，和里面依次该有的各段字（是不是译文、字）；不是多行时为 None。

    ``below`` 不为 None 时写双语：译文紧跟在自己那行原文的下面（False 时在上面），只有测量值的行不写第二遍。
    """
    lines, breaks = _split(original)
    if not breaks:
        return None
    plain = [plain_text(line) for line in lines]
    pairs = _pairs(plain, translated)
    # 花括号可以跨行（「{\\C1;<>\\X净距}」）：双语时译文写在这一行头尾的格式代码里面，括号才配得上。
    edges = [
        match.groups() if not _balanced(line) and (match := _EDGES_RE.fullmatch(line)) else ("", line, "") for line in lines
    ]
    if pairs is None or (below is not None and not all(_balanced(core) for _head, core, _tail in edges)):
        # 行数对不上：译文整段写，第一处分行照原文的写法，其余的换行。
        lead = next((i for i, text in enumerate(plain) if text.strip()), 0)
        mark = breaks[min(lead, len(breaks) - 1)] if below is None else "\\P"
        whole = write_line("".join(lines), translated).replace("\n", mark, 1).replace("\n", "\\P")
        if below is None:
            return "".join(breaks[:lead]) + whole, [(True, translated)]
        source = (False, "\n".join(plain))
        return (f"{original}\\P{whole}", [source, (True, translated)]) if below else (
            f"{whole}\\P{original}", [(True, translated), source])
    out: list[str] = []
    parts: list[tuple[bool, str]] = []
    for line, (head, core, tail), (source, target) in zip(lines, edges, pairs):
        if not target or target == source:
            out.append(line)
            parts.append((False, source))
            continue
        if below is None:
            out.append(write_line(line, target))
            parts.append((True, target))
            continue
        both = [(core, (False, source)), (write_line(core, target), (True, target))]
        ordered = both if below else both[::-1]
        out.append(head + "\\P".join(value for value, _part in ordered) + tail)
        parts.extend(part for _value, part in ordered)
    return out[0] + "".join(mark + line for mark, line in zip(breaks, out[1:])), parts


def shown_lines(template: str, translated: str, runs: Sequence[str]) -> dict[str, str] | None:
    """图上显示的几段（``<>`` 已经换成测量值）各自的译文；不是多行、有一段认不出时为 None。"""
    sources = [line.strip() for line in template.split("\n")]
    pairs = _pairs(sources, translated) if len(sources) > 1 else None
    if pairs is None:
        return None
    out: dict[str, str] = {}
    for run in runs:
        for source, target in pairs:
            words = [re.escape(" ".join(part.split())) for part in source.split("<>")]
            match = re.fullmatch(r"\s*(.+?)\s*".join(words), " ".join(run.split()))
            if not any(words) or not target or match is None or target.count("<>") != len(words) - 1:
                continue
            for measured in match.groups():
                target = target.replace("<>", measured.strip(), 1)
            out[run] = target
            break
        else:
            return None
    return out
