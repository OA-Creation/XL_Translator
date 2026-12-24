"""同一个数值的不同写法：法文小数逗号、空格分节、中文「万 / 亿」。

图像页的复核核对：写法不同、数值相同的不算错。图像页的翻译清单：``same_number_check`` 判定一行的数字
逐个相等时才放行，比复核核对严。原位替换仍按字面核对。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

from core.formats.pdf.pdf_vector.common import normalize_dates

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


_LENGTH_UNITS = {"毫米": "mm", "厘米": "cm", "分米": "dm", "千米": "km", "公里": "km", "米": "m"}
_COMMA_NUMBER_RE = re.compile(r"(?<!\d)(?<!\d[.,])\d+(?:,\d+)+(?!\d)")
_SURE_DECIMAL_RE = re.compile(
    r"0,\d+|\d+,\d+(?=\s?(?:[%‰°€$]|(?:mm|cm|dm|km|m[23]?|kg|t|l|ha|h|kW|kN|MPa|bars?|DH|MAD|EUR|USD)(?![A-Za-zÀ-ÿ\d'’])))")
_VALUE_RE = re.compile(r"\d+(?:[._]\d+)?")
# 长度、面积、体积单位；2、3 是上标，不是数值
_LENGTH_RE = re.compile(
    rf"(?P<num>\d+(?:[._]\d+)?)?[ \t]?(?:(?<![A-Za-z])(?P<sym>mm|cm|dm|km|m)(?P<pow>[23])?(?![A-Za-z\d])"
    rf"|(?P<cn_pow>平方|立方)?(?P<cn>{'|'.join(_LENGTH_UNITS)}))")


# 倍数写成了字（2,5 millions、1500千）：换算不了，一律算说不准
_FACTOR_WORD_RE = re.compile(
    r"(?<![A-Za-z])(?i:mill|milli(?:on|ard|er)|billion|thousand|hundred)[A-Za-z]*(?![A-Za-z])|(?<![A-Za-z])M(?:ds?|rd|io|ia)(?![a-z])|(?<=\d)\s?(?:[kKM](?=[^A-Za-z\d]|$|[A-Z€$]{2}|[A-Z][A-Za-z](?![A-Za-z])|[€$])|[十百千](?!米|克|瓦|伏|帕|卡|焦|牛)|[万亿])")
# normalize_dates 之后的样子：2004年3月3日、03/03/2004、「3 3 2004」（月份名和斜线换成了空格）
_DATE_RE = re.compile(
    r"(?<!\d)(?:(?P<y>\d{4})(?:年|-)(?P<m>\d{1,2})(?:月|-)(?P<d>\d{1,2})(?:日|(?!\d))"
    r"|(?P<d2>\d{1,2})(?P<sep>/|\.|-| +)(?P<m2>\d{1,2})(?P=sep)(?P<y2>\d{4})(?!\d))")
_MINUS_RE = re.compile(r"(?<![A-Za-z\d)\]])[-−–]\s?(?=\d)|(?<=\d)−(?=\d)")   # 10⁻³ 有时规整成「10−3」
_CODE_RE = re.compile(r"(?<![A-Za-z\d])(?:[A-Z]{1,5}[-/.]?\d[A-Za-z\d]*(?:[-/][A-Za-z\d]+)*|\d+[A-Z](?![A-Za-z]))")
_TIMES = {"h": "h", "小时": "h", "时": "h", "s": "s", "秒": "s", "min": "min", "分钟": "min", "分": "min",
          "j": "d", "d": "d", "jour": "d", "日": "d", "天": "d", "an": "a", "a": "a", "年": "a",
          "heure": "h", "hour": "h", "minute": "min", "seconde": "s", "day": "d"}
_RATE_RE = re.compile(rf"/\s?({'|'.join(sorted(_TIMES, key=len, reverse=True))})(?![A-Za-z])")
_NUMBER_RATE_RE = re.compile(r"(\d+(?:[._]\d+)?)[^\d/]{0,8}[23]?/(h|s|min|d|a)(?![A-Za-z])")
_UNSURE_RE = re.compile(r"[万萬만亿億억]\s*\d+(?![\d,.]*\s*[万萬만])|\d\.\d+,\d")
_PER_RE = re.compile(r"(?:par |per |每)(heure|jour|seconde|minute|an|hour|day|小时|分钟|秒|日|天|年)")


def _compared(text: str, other_text: str) -> tuple[Any, ...]:
    """要逐项相等的东西：日期和年份（中文里常挪到句首，不看次序）、别的数（按出现次序）、长度类单位、每小时每天、正负号、%‰°、带字母的编号。"""
    raw = f"{text} {other_text}"
    codes = _CODE_RE.findall(text)
    dates = [tuple(int(m[a] or m[b]) for a, b in (("y", "y2"), ("m", "m2"), ("d", "d2"))) for m in _DATE_RE.finditer(text)]
    text, _forms = join_space_groups(_DATE_RE.sub(" ", text), other_text)
    text = re.sub(r"(?<!\d)(?<!\d[.,])\d{1,3}(?:,\d{3})+(?![\d,])", lambda m: m.group(0).replace(",", ""), text)
    units: Counter[tuple[str, ...]] = Counter()

    def take_unit(m: re.Match[str]) -> str:
        power = m.group("pow") or {"平方": "2", "立方": "3"}.get(m.group("cn_pow") or "", "")
        units[(_value_key(m.group("num") or ""), m.group("sym") or _LENGTH_UNITS[m.group("cn")], power)] += 1
        return f"{m.group('num') or ''} "

    rates: Counter[Any] = Counter(
        (_value_key(m.group(1)), m.group(2)) for m in _NUMBER_RATE_RE.finditer(_RATE_RE.sub(lambda m: "/" + _TIMES[m.group(1)], text)))
    rates.update(_TIMES[name] for name in _PER_RE.findall(text))
    text = _LENGTH_RE.sub(take_unit, text)
    values = [("-" if _MINUS_RE.search(text, max(0, m.start() - 2), m.end()) else "") + _value_key(m.group(0))
              for m in _VALUE_RE.finditer(text)]
    marks = re.findall(r"(\d+(?:[._]\d+)?)[ \t]?([%‰°])", text)
    # 译文写明是年份的（2006年）才不看次序；2000米、2000迪拉姆照样要排在原处
    years = [value for value in values if re.fullmatch(r"(?:19|20)\d\d", value) and re.search(rf"(?<!\d){value}年", raw)]
    if len(years) == 1 and values.count(years[0]) == 1:
        values.remove(years[0])
        dates.append((int(years[0]),))
    return dates, values, units, rates, Counter(marks), codes


def _value_key(value: str) -> str:
    """去掉前导零；小数末尾的 0 留着（1.200 可能是一千二，不当成 1.2）。"""
    return re.sub(r"^0+(?=\d)", "", value)


def _is_decimal(m: re.Match[str]) -> bool:
    """原文里的「31,64」能不能当小数：后面跟着单位、0 开头，或整行只有这个数。"""
    rest = m.string[:m.start()] + m.string[m.end():]
    return m.group(0).count(",") == 1 and bool(_SURE_DECIMAL_RE.match(m.string, m.start()) or not re.search(r"[^\d\s]", rest))


def same_number_check(page_texts: Sequence[str]) -> Callable[[str, str], bool]:
    """给一页原文，返回「这一行译文的数字和原文逐个相等、只是写法不同」的判定。

    一个数也不许多、不许少，次序、正负、长度类单位、%‰、编号也要一样；拿不准的算不同，照旧不进清单。
    货币和没列出的单位译错了这里看不出，和数字照抄时一样。
    原文的「12,500」在小数用逗号的页上是小数；别的页上说不准，译文要照抄才算同一个数。"""
    comma_page = uses_decimal_comma(page_texts)

    def plain(text: str) -> str:
        text = re.sub(r"(?<=\d)(?=[⁻⁰¹²³⁴⁵⁶⁷⁸⁹])", "^", str(text or ""))  # 10⁶ 不是 106
        text = text.replace("，", ", ")   # 全角逗号是标点，不能和后面的数连成「119,7201」
        text = unicodedata.normalize("NFKC", text).replace("٫", ".").replace("٬", ",")
        text = re.sub(r"\d", lambda m: str(unicodedata.decimal(m.group(0))), text)
        return text

    def same(source: str, target: str) -> bool:
        src, dst = plain(source), plain(target)
        # 「2万5000」展开后会和后面的数连成一个，「1.234,567」分不清哪个是小数点
        if any(_UNSURE_RE.search(text) for text in (src, dst)):
            return False
        # 「lots 3,4 et 5」「plans 101,102,103」是列举：不是独占一格、后面又没跟单位的逗号数说不准，译文要照抄
        listed = {m.group(0) for m in _COMMA_NUMBER_RE.finditer(src) if not _is_decimal(m)}
        src, dst = (_COMMA_NUMBER_RE.sub(lambda m: m.group(0).replace(",", "_") if m.group(0) in listed else m.group(0), text)
                    for text in (src, dst))
        # 0,125 和 1234,567 m 只能是小数
        src, dst = (re.sub(r"(?<!\d)(?<!\d[.,])(0|\d{4,}),(\d{3})(?!\d|[.,]\d)", r"\1.\2", text) for text in (src, dst))
        unclear = {m.group(0) for m in _COMMA_THREE_RE.finditer(src)}

        def settle(m: re.Match[str]) -> str:
            return m.group(0).replace(",", "." if comma_page else "_") if m.group(0) in unclear else m.group(0)

        if comma_page:
            src = comma_decimals_to_points(src)
        src, dst = _COMMA_THREE_RE.sub(settle, src), _COMMA_THREE_RE.sub(settle, dst)
        src, dst = normalize_dates(same_value_form(src)), normalize_dates(same_value_form(dst))
        if _FACTOR_WORD_RE.search(src) or _FACTOR_WORD_RE.search(dst):
            return False
        return _compared(src, dst) == _compared(dst, src)

    return same
