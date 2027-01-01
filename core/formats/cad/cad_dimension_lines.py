"""写成几行的尺寸标注替代文字（``<>\\P净距``、``<>\\X净距``）：译文各归各行。

``\\P`` 是换行，``\\X`` 把后面的字放到尺寸线下面。送翻译的那份里两种都是换行符，
写回时一行对一行，原文的分行写法和格式代码都不动。
"""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence

# 转义的反斜杠、动态字段和堆叠整个跳过，里面的 \P、\X 不算分行。
_BREAK_RE = re.compile(r"\\[~\\{}]|%<\\.*?>%|\\[Ss][^;]*;|(\\[PX])", re.DOTALL)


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
    """原文的每一行 → 译文的对应行；行数对不上时为 None。"""
    targets = [line.strip() for line in translated.split("\n")]
    if len(targets) == 1 and len(sources) == 2:
        # 模型把「测量值 / 文字」两行并成了一行：测量值在头或尾的，照原样拆开。
        if sources[0].strip() == "<>" and translated.startswith("<>"):
            targets = ["<>", translated[2:].strip()]
        elif sources[1].strip() == "<>" and translated.endswith("<>"):
            targets = [translated[:-2].strip(), "<>"]
    return list(zip(sources, targets)) if len(sources) == len(targets) else None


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
    if pairs is None:
        # 行数对不上：译文整段写，第一处分行照原文的写法，其余的换行。
        whole = write_line("".join(lines), translated).replace("\n", breaks[0], 1).replace("\n", "\\P")
        if below is None:
            return whole, [(True, translated)]
        whole = whole.replace("\\X", "\\P")
        source = (False, "\n".join(plain))
        return (f"{original}\\P{whole}", [source, (True, translated)]) if below else (
            f"{whole}\\P{original}", [(True, translated), source])
    out: list[str] = []
    parts: list[tuple[bool, str]] = []
    for line, (source, target) in zip(lines, pairs):
        if not target or target == source:
            out.append(line)
            parts.append((False, source))
            continue
        written = write_line(line, target)
        both = [(False, source), (True, target)]
        if below is None:
            both = both[1:]
        elif below:
            written = f"{line}\\P{written}"
        else:
            written, both = f"{written}\\P{line}", both[::-1]
        out.append(written)
        parts.extend(both)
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
