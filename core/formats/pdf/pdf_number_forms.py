"""同一个数值的不同写法：法文小数逗号、空格分节、中文「万 / 亿」。

只供图像页的复核核对使用：写法不同、数值相同的不算错。译文能不能写进清单仍按原来的规则
（``compare_numbers(same_values=False)``），这里的换算不影响译文。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

_SPACES = " \u00a0\u202f"
_GROUPED_DECIMAL_RE = re.compile(rf"(?<!\d)(?<!\d[.,])(\d{{1,3}}(?:[{_SPACES}]\d{{3}})+),(\d+)(?!\d|,\d)")
# 逗号后正好 3 位（129,071）看不出是小数还是千分位，不在这里换；「{1,2}」是集合，也不换
_COMMA_DECIMAL_RE = re.compile(r"(?<![\d{])(?<!\d[.,])(\d+),(\d{1,2}|\d{4,})(?!\d|,\d|})(?!\.\d)")
_COMMA_THREE_RE = re.compile(r"(?<!\d)(?<!\d[.,])(\d{1,3}),(\d{3})(?!\d|[.,]\d)")
_SPACE_GROUP_RE = re.compile(rf"(?<!\d)(?<!\d[.,])\d{{1,3}}(?:[{_SPACES}]\d{{3}})+(?!\d|[.,]\d)")
# 简体、繁体、日文、韩文都认，两边才换算得一样；「12 万向轮」的「万」不是数量级
_MAGNITUDES = {"万": 10_000, "萬": 10_000, "만": 10_000, "亿": 100_000_000, "億": 100_000_000, "억": 100_000_000}
# 单独一个点开头（「.5万」）是丢了 0 的小数，不当成 5万；目录里的一串点、缩写后的点（Dh.5万）不算
_MAGNITUDE_RE = re.compile(rf"(?<!\d)(?<!\d[.,])(?<!(?<![.A-Za-z])\.)(\d[\d,]*(?:\.\d+)?)[ \t]*([{''.join(_MAGNITUDES)}])(?![向能]|用表)")
_COMBINED_MAGNITUDE_RE = re.compile(r"(?<!\d)(?<!\d[.,])(?<!(?<![.A-Za-z])\.)(\d[\d,]*)[ \t]*[亿億억][ \t]*(\d[\d,]*)[ \t]*[万萬만]")
# 能确定是小数的写法：0,5、独占一格的 31,64、后面跟单位的 2,4 m
_SURE_COMMA_DECIMAL_RE = re.compile(
    r"(?<![\d\[({])(?<!\d[.,])(?:0,\d+(?![\d,])|\d+,\d{1,2}\s?(?:[%‰°]|(?:mm|cm|dm|km|m|kg|t|l/s)\b))"
    r"|^\s*\d+,\d{1,2}\s*$", re.MULTILINE)


def _join_grouped_decimal(m: re.Match[str]) -> str:
    return re.sub(rf"[{_SPACES}]", "", m.group(1)) + "." + m.group(2)


def _expand_magnitude(m: re.Match[str]) -> str:
    value = Decimal(m.group(1).replace(",", "")) * _MAGNITUDES[m.group(2)]
    return str(int(value)) if value == value.to_integral_value() else m.group(0)


def same_value_form(text: str) -> str:
    """把写法统一：31,64 → 31.64、1 234,5 → 1234.5、5800万 → 58000000。"""
    text = _GROUPED_DECIMAL_RE.sub(_join_grouped_decimal, text)
    text = _COMMA_DECIMAL_RE.sub(r"\1.\2", text)
    text = _COMBINED_MAGNITUDE_RE.sub(
        lambda m: str(int(m.group(1).replace(",", "")) * 100_000_000 + int(m.group(2).replace(",", "")) * 10_000), text)
    return _MAGNITUDE_RE.sub(_expand_magnitude, text)


def space_groups(text: str) -> list[str]:
    """文字里用空格分节的整数（47 000、58 000 000），各取完整的一个。"""
    return list(dict.fromkeys(m.group(0) for m in _SPACE_GROUP_RE.finditer(text)))


def _whole_values(text: str) -> set[str]:
    joined = _SPACE_GROUP_RE.sub(lambda m: re.sub(r"\D", "", m.group(0)), text)
    return {re.sub(r"\D", "", v) for v in re.findall(r"(?<!\d)(?<!\d[.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?!\d|[.,]\d)", joined)}


def join_space_groups(text: str, other_text: str) -> tuple[str, dict[str, str]]:
    """比对前先把空格分节的数并成一个（47 000 → 47000），免得被拆成 47 和 000 去配别的数。

    「200 300」可能是并排的两个数：后面某节以 0 开头，或另一边确有合起来的数，才并。
    返回并好的文字和 {并好的数: 原来的写法}。"""
    other_values = _whole_values(other_text)
    raw_forms: dict[str, str] = {}

    def join(m: re.Match[str]) -> str:
        raw = m.group(0)
        whole = re.sub(r"\D", "", raw)
        if whole not in other_values and not any(part.startswith("0") for part in raw.split()[1:]):
            return raw
        raw_forms[whole] = raw
        return whole

    return _SPACE_GROUP_RE.sub(join, text), raw_forms


def drop_list_pairs(tokens: Sequence[str], own_raw: str, other_raw: str) -> list[str]:
    """列举的两个数只差逗号后的空格（1,2 与 1, 2）：这一边原字确实写成「1,2」时才算同一处，小数 1.2 不算。"""

    def found(token: str) -> bool:
        pair = re.fullmatch(r"(\d+)\.(\d+)", token)
        if not pair:
            return False
        a, b = pair.groups()
        return (re.search(rf"(?<!\d)(?<!\d[.,]){a},{b}(?!\d)", own_raw) is not None
                and re.search(rf"(?<![\d.]){a}\.{b}(?!\d)", own_raw) is None
                and re.search(rf"(?<!\d)(?<!\d[.,]){a},[^\S\n]+{b}(?!\d)", other_raw) is not None)

    return [token for token in tokens if not found(token)]


def list_of_source(token: str, own_raw: str, source_raw: str) -> bool:
    """译图这一行的「1,2」是原文的列举「1, 2」。原文还有 1,5、3,2 这样的小数时说不准（可能是它写错了），不放过；后面跟单位的也不放过。"""
    if drop_list_pairs([token], own_raw, source_raw):
        return False
    a, b = token.split(".")
    return (re.search(rf"(?<!\d)(?:{a}[.,]\d+|\d+[.,]{b})(?!\d)", source_raw) is None
            and re.search(rf"(?<!\d){a},{b}\s?(?:[%‰°A-Za-z]|[毫厘分千公平立]|[米吨元万亿])", own_raw) is None)


def uses_decimal_comma(texts: Sequence[str]) -> bool:
    """这一页原文的小数用逗号写：至少两处、比「.」小数多，其中有确定是小数的；引用「[1,2]」和列举不算。"""
    joined = "\n".join(str(t) for t in texts if t)
    if re.search(r"(?<!\d)\d{1,3}(?:,\d{3})+\.\d", joined):
        return False  # 12,500.00：逗号是千分位
    commas = len(re.findall(r"(?<![\d\[({])(?<!\d[.,])\d+,\d{1,2}(?![\d,\])}])", joined))
    points = len(re.findall(r"(?<!\d)(?<!\d[.,])\d+\.\d{1,2}(?![\d.])", joined))
    return commas >= 2 and commas > points and _SURE_COMMA_DECIMAL_RE.search(joined) is not None


def comma_decimals_to_points(text: str) -> str:
    """只用于小数用逗号的原文页：129,071 也是小数，换成 129.071。"""
    text = _GROUPED_DECIMAL_RE.sub(_join_grouped_decimal, str(text or ""))
    return _COMMA_THREE_RE.sub(r"\1.\2", text)


def _known_decimals_to_points(text: str, known: str, printed: dict[str, str]) -> str:
    """译图照抄了原文的 129,071：原文确有这个小数时才换，别的千分位（12,500）不动。"""

    def fix(m: re.Match[str]) -> str:
        value = f"{m.group(1)}.{m.group(2)}"
        if not re.search(rf"(?<![\d.]){re.escape(value)}(?!\d)", known):
            return m.group(0)
        printed[value] = m.group(0)
        return value

    return _COMMA_THREE_RE.sub(fix, str(text or ""))


def _convert_rows(rows: Sequence[Any] | None, convert: Callable[[str], str]) -> list[Any]:
    out: list[Any] = []
    for item in rows or ():
        row: Any = item
        if isinstance(item, dict):
            row = {**item, "source_text": convert(str(item.get("source_text") or ""))}
            if row.get("words"):
                row["words"] = [{**w, "text": convert(str(w.get("text") or ""))} for w in row["words"]]
        out.append(row)
    return out


def drawn_rows_with_points(
    rows: Sequence[Any] | None, check_ctx: Any, printed: dict[str, str] | None = None,
) -> list[Any]:
    """译图识别出的行：小数用逗号的页上，照抄原文的小数换成小数点（原字记进 ``printed``）。其余页原样返回。"""
    if check_ctx is None or not getattr(check_ctx, "decimal_comma", False):
        return list(rows or ())
    known = "\n".join(check_ctx.source_texts)
    return _convert_rows(rows, lambda text: _known_decimals_to_points(text, known, {} if printed is None else printed))


def rows_as_printed(rows: Sequence[Any], printed: dict[str, str]) -> list[Any]:
    """把换过的小数还原成图上印的字：确认扫描数字时要和图上的字逐字对。"""

    def restore(text: str) -> str:
        return re.sub(r"(?<!\d)(?<!\d[.,])\d+\.\d+(?!\d|[.,]\d)", lambda m: printed.get(m.group(0), m.group(0)), text)

    return _convert_rows(rows, restore) if printed else list(rows)


def comma_page_readers(reader: Any, check_ctx: Any, printed: dict[str, str]) -> tuple[Any, Any]:
    """(读原文页的识别函数, 读译图的识别函数)；不是小数逗号页时都是原来那个。"""
    if check_ctx is None or not getattr(check_ctx, "decimal_comma", False):
        return reader, reader

    def read_source(*args: Any, **kwargs: Any) -> list[Any]:
        return _convert_rows(reader(*args, **kwargs), comma_decimals_to_points)

    def read_drawn(*args: Any, **kwargs: Any) -> list[Any]:
        return drawn_rows_with_points(reader(*args, **kwargs), check_ctx, printed)

    return read_source, read_drawn
