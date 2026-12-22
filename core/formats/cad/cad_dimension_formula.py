"""整条都是尺寸公式的文字（``260x10=2600``、``B/2``、``R25``）原样保留，不送翻译（maple 2026-12-22）。

只认整条由数字、运算符、长度单位和尺寸代号组成、而且结构像算式的；夹着词的、拿不准的都照旧翻译：
``A/C``（空调）、``R+1``（地上二层）、``B1/2``（地下一、二层）、``24h/24``（全天）、``2号楼/B座``。
"""
from __future__ import annotations

import re

from core.formats.cad.cad_control_codes import strip_cad_controls

_FULLWIDTH = str.maketrans("０１２３４５６７８９×＝＋－−–／（）．", "0123456789x=+---/().")
_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(?P<n>\d+(?:[.,]\d+)*)\s?(?P<u>(?:mm|cm|dm|km|m)[²³23]?(?![A-Za-zÀ-ÿ0-9])|[°%])?"
    r"|(?P<v>[BDHLRWabcdehltr])(?P<sub>['0-9]?)(?![A-WY-Za-wyz])"
    r"|(?P<op>[xX*·=+\-/()])"
    r")",
)
# 一个数或一个代号（可带系数、单位）：n 数字，u 带单位的数字，v 尺寸代号。
_TERM = r"(?:u|n?v|n)"
_SIDE = rf"{_TERM}(?:[x+\-/]{_TERM})*"
_SHAPE_RE = re.compile(rf"{_SIDE}(?:={_SIDE})*")
_RADIUS_RE = re.compile(r"(?:R|DN)\s?\d{2,}(?:[.,]\d+)?(?:\s?(?:mm|cm|m))?")


def is_dimension_formula(text: str) -> bool:
    """整条（多行时每一行）都是尺寸公式。"""
    lines = [line.strip() for line in strip_cad_controls(str(text or "")).splitlines() if line.strip()]
    return bool(lines) and all(_is_formula_line(line.translate(_FULLWIDTH)) for line in lines)


def _is_formula_line(line: str) -> bool:
    if _RADIUS_RE.fullmatch(line):
        return True
    shape: list[str] = []
    depth = 0
    position = 0
    previous = ""
    while position < len(line):
        match = _TOKEN_RE.match(line, position)
        if match is None or match.end() == position:
            return False
        position = match.end()
        token = "u" if match["u"] else "n" if match["n"] else "v" if match["v"] else match["op"]
        if token in {"X", "*", "·"}:
            token = "x"
        if token in "()":
            depth += 1 if token == "(" else -1
            if depth < 0 or (token == ")" and previous in {"", "(", *"x+-/="}):
                return False
            previous = token
            continue
        if token == "v" and previous == "n" and match["v"] == "h":
            return False  # 24h/24、2h：多半是小时
        if token == "v" and match["sub"].isdigit() and line[position:].lstrip()[:1] != "=":
            return False  # B1/2 是楼层；L1=1500 才是尺寸
        if token == "v" and previous == "/":
            return False  # 1/B 是附加轴号
        shape.append(token)
        previous = token
    joined = "".join(shape)
    if depth or not _SHAPE_RE.fullmatch(joined) or not set(joined) & {"n", "u"}:
        return False
    if "v" not in joined:
        return True
    # 代号后面紧跟加减号的像楼层、图号（R+1、B-1/2、R+1=3.50），照旧翻译。
    return bool(set(joined) & {"x", "/", "="}) and "v+" not in joined and "v-" not in joined
