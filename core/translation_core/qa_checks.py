"""工程单位、成对括号和条款号的纯文本检查。只依赖标准库，供各走法共用。"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

CODE_UNIT_CONVERSION = "unit_conversion_forbidden"
CODE_UNBALANCED_BRACKETS = "unbalanced_brackets"
CODE_CLAUSE_NUMBER = "clause_number_mismatch"

# 去除段内格式标记（<g1>…</g1>、<x1/>）后再做纯文本校验。
_INLINE_MARK_RE = re.compile(r"<\s*/?\s*g\s*\d+\s*>|<\s*x\s*\d+\s*/\s*>", re.IGNORECASE)
# 剥离列表编号（如行首或空白后的 `1)`、`a)`、`ii)`），避免误判为未闭合右括号。
_LIST_PAREN_RE = re.compile(r"(?:^|(?<=[\s\n]))(?:[A-Za-z]|[0-9]{1,3}|[ivxlcIVXLC]{1,4})[)）](?=\s|$)")


@dataclass(frozen=True)
class QaIssue:
    code: str
    message: str
    hint: str


# 仅将全角阿拉伯数字与全角小数点/逗号转为半角；严禁使用 NFKC，避免把上标 `²`/`³` 拆成假数字 `2`/`3`。
_FULLWIDTH_NUM_TRANS = str.maketrans("０１２３４５６７８９．，", "0123456789.,")


def _clean_text(text: object) -> str:
    return _INLINE_MARK_RE.sub("", str(text or "")).translate(_FULLWIDTH_NUM_TRANS)


# ── 2. 工程物理单位禁换算 ──────────────────────────────────────────────────────

# 严格匹配的公制工程物理单位符号 -> 目标语言中合法的等价表示（符号本身始终合法）。
_METRIC_UNITS: dict[str, tuple[str, ...]] = {
    "mm": ("mm", "毫米", "公厘", "millimeter", "millimeters", "millimetre", "millimetres", "millimètre", "millimètres"),
    "cm": ("cm", "厘米", "公分", "centimeter", "centimeters", "centimetre", "centimetres", "centimètre", "centimètres"),
    "km": ("km", "千米", "公里", "kilometer", "kilometers", "kilometre", "kilometres", "kilomètre", "kilomètres"),
    "m": ("m", "米", "公尺", "meter", "meters", "metre", "metres", "mètre", "mètres"),
    "mpa": ("mpa", "兆帕"),
    "kpa": ("kpa", "千帕"),
    "gpa": ("gpa", "吉帕"),
    "kn": ("kn", "千牛"),
    "mn": ("mn", "兆牛"),
    "kg": ("kg", "千克", "公斤", "kilogram", "kilograms", "kilogramme", "kilogrammes"),
    "mg": ("mg", "毫克", "milligram", "milligrams", "milligramme", "milligrammes"),
    "kw": ("kw", "千瓦"),
    "mw": ("mw", "兆瓦"),
    "kva": ("kva", "千伏安"),
    "kv": ("kv", "千伏"),
    "hz": ("hz", "赫兹"),
    "khz": ("khz", "千赫"),
    "mhz": ("mhz", "兆赫"),
    "°c": ("°c", "℃", "celsius", "centigrade", "摄氏度", "度"),
    "℃": ("℃", "°c", "celsius", "centigrade", "摄氏度", "度"),
    "m²": ("m²", "m2", "平方米", "平米", "sq m", "sq. m", "square meter", "square meters", "mètre carré", "mètres carrés", "m. carrés"),
    "m2": ("m2", "m²", "平方米", "平米", "sq m", "sq. m", "square meter", "square meters", "mètre carré", "mètres carrés", "m. carrés"),
    "m³": ("m³", "m3", "立方米", "方", "cubic meter", "cubic meters", "mètre cube", "mètres cubes"),
    "m3": ("m3", "m³", "立方米", "方", "cubic meter", "cubic meters", "mètre cube", "mètres cubes"),
    "n·m": ("n·m", "nm", "n.m", "牛米", "牛·米"),
    "kn·m": ("kn·m", "knm", "kn.m", "千牛米", "千牛·米"),
}

# 严格要求保留的纯 ASCII 工程物理单位符号（排除单字母 m 及非 ASCII 上标/符号如 m²/°C，
# 后者仍受下方的英制换算拦截保护，避免本地化文字表达或非 ASCII 替换产生误报）。
_STRICT_SI_UNITS = frozenset({
    "mm", "cm", "km", "mpa", "kpa", "gpa", "kn", "mn", "kg", "mg",
    "kw", "mw", "kva", "kv", "hz", "khz", "mhz",
})

_METRIC_UNIT_ALT = "|".join(
    sorted((re.escape(k) for k in _METRIC_UNITS), key=len, reverse=True)
)
_METRIC_NUM_UNIT_RE = re.compile(
    rf"(?<![A-Za-z0-9])(\d+(?:[.,]\d+)?)\s*({_METRIC_UNIT_ALT})(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# 禁止静默换算引入的英制单位（数字后面紧跟英制单位，避免普通单词如 "foot of the mountain" / "in" 误报）。
_IMPERIAL_NUM_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9])\d+(?:[.,]\d+)?\s*"
    r"(inches|inch|in\.|feet|foot|ft\.?|yards|yard|yd\.?|miles|mile|psi|ksi|psf|lbf|kips|kip|"
    r"pounds|pound|lbs|lb\.?|ounces|ounce|oz\.?|°f|℉|gallons|gallon|gal\.?|sq\s*ft|ft²|ft2|cu\s*ft|ft³|ft3|"
    r"英寸|英尺|华氏度|加仑|平方英尺|立方英尺)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _metric_unit_present(unit_key: str, text_lower: str) -> bool:
    aliases = _METRIC_UNITS.get(unit_key, (unit_key,))
    for alias in aliases:
        if any("\u4e00" <= ch <= "\u9fff" for ch in alias) or alias in {"°c", "℃", "m²", "m³", "n·m", "kn·m"}:
            if alias in text_lower:
                return True
        else:
            if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", text_lower):
                return True
    return False


# 数字 + 单位 + 后缀（²、³、/m、·m）。数字可以紧贴单位；「㎜」这类一个字符的单位先展开成字母。
_QUANTITY_RE = re.compile(
    rf"(\d+(?:[.,]\d+)*)\s*({_METRIC_UNIT_ALT})(?![A-Za-z0-9])"
    r"((?:[²³]|\^\d|[·⋅•*/][A-Za-z\u3380-\u33df][A-Za-z0-9²³]*)*)",
    re.IGNORECASE,
)
_SQUARED_UNIT_RE = re.compile(r"[\u3380-\u33df]")
# 「300×3 mm」里的 300 共用后面的单位。
_SHARED_UNIT_RE = re.compile(r"(?:\d+(?:[.,]\d+)*\s*[x×*]\s*)+$", re.IGNORECASE)
_THOUSANDS_SEP_RE = re.compile(r"[.,](?=\d{3}(?!\d))")


def _number_key(number: str) -> str:
    return _THOUSANDS_SEP_RE.sub("", number).replace(",", ".")


def _quantity_key(match: re.Match[str]) -> tuple[str, str, str]:
    """千分位和小数逗号写法不同算同一个数；毫（m）和兆（M）只差大小写，不算同一个单位。"""
    number, unit, suffix = match.groups()
    unit_key = unit.casefold()
    if unit_key.startswith("m") and unit_key != "mm":
        unit_key = unit[0] + unit_key[1:]
    return (
        _number_key(number),
        unit_key,
        unicodedata.normalize("NFKC", suffix).replace("^", "").casefold(),
    )


def _check_physical_units(src: str, dst: str) -> list[QaIssue]:
    metric_hits = list(_METRIC_NUM_UNIT_RE.finditer(src))
    if not metric_hits:
        return []
    src_imperial = {m.group(1).casefold() for m in _IMPERIAL_NUM_UNIT_RE.finditer(src)}
    dst_imperial = [m.group(1) for m in _IMPERIAL_NUM_UNIT_RE.finditer(dst) if m.group(1).casefold() not in src_imperial]
    dst_lower = dst.casefold()
    # 单位紧贴数字时逐个数量核对：一处 5mm 不能证明另一处 250 mm 的单位也在。
    src_keys = {match.start(2): _quantity_key(match) for match in _QUANTITY_RE.finditer(src)}
    src_counts = Counter(src_keys.values())
    dst_expanded = _SQUARED_UNIT_RE.sub(lambda match: unicodedata.normalize("NFKC", match[0]), dst)
    dst_counts = Counter(_quantity_key(match) for match in _QUANTITY_RE.finditer(dst_expanded))

    missing_strict: list[str] = []
    for match in metric_hits:
        raw_num, raw_unit = match.group(1), match.group(2)
        unit_key = raw_unit.casefold()
        key = src_keys.get(match.start(2))
        kept = key is not None and dst_counts[key] >= src_counts[key]
        shared = _SHARED_UNIT_RE.search(src[:match.start()]) if kept else None
        if key is not None and shared:
            numbers = {_number_key(number) for number in re.findall(r"\d+(?:[.,]\d+)*", shared[0])}
            kept = not any(number in numbers and rest != list(key[1:]) for number, *rest in dst_counts)
        if unit_key in _STRICT_SI_UNITS and not kept and not _metric_unit_present(unit_key, dst_lower):
            label = f"{raw_num} {raw_unit}"
            if label not in missing_strict:
                missing_strict.append(label)

    if dst_imperial:
        src_sample = "、".join(dict.fromkeys(f"{m.group(1)} {m.group(2)}" for m in metric_hits))[:60]
        imp_sample = "、".join(dict.fromkeys(dst_imperial))[:40]
        return [
            QaIssue(
                code=CODE_UNIT_CONVERSION,
                message=f"工程物理单位被静默换算为英制（原文 {src_sample}，译文出现 {imp_sample}）",
                hint=(
                    f"严禁将公制物理单位换算为英制（禁止出现 {imp_sample}），"
                    f"必须原样保留原文数值与公制物理单位（{src_sample}）。"
                ),
            )
        ]

    if missing_strict:
        joined = "、".join(missing_strict[:4])
        return [
            QaIssue(
                code=CODE_UNIT_CONVERSION,
                message=f"译文缺失工程物理单位：{joined}",
                hint=f"必须原样保留原文中的工程物理单位与数值（{joined}），禁止省略或换算单位。",
            )
        ]
    return []


# ── 3. 成对括号守恒 ───────────────────────────────────────────────────────────

_BRACKET_FAMILIES: tuple[tuple[str, str, str], ...] = (
    ("圆括号 ()", "(（", ")）"),
    ("方括号 []", "[［", "]］"),
    ("花括号 {}", "{", "}"),
    ("书名号 《》", "《", "》"),
    ("引号 「」", "「", "」"),
    ("引号 『』", "『", "』"),
    ("方头括号 【】", "【", "】"),
)


def _without_numbered_lists(text: str) -> str:
    """连续编号即使在外层圆括号里也不参与配对。分开的 ( 1) 和 ( 2) 仍各自配对。"""
    ends: set[int] = set()
    previous = None
    for marker in re.finditer(r"(?<![^\s(（])([0-9]{1,3})[)）](?=\s)", text):
        if previous is not None and int(marker[1]) == int(previous[1]) + 1:
            between = text[previous.end():marker.start()]
            if between.strip() and _brackets_balanced(between, "(（", ")）"):
                ends.update((previous.end() - 1, marker.end() - 1))
        previous = marker
    return "".join(ch for i, ch in enumerate(text) if i not in ends) if ends else text


def _brackets_balanced(text: str, opens: str, closes: str, *, pair_before_list: bool = False) -> bool:
    list_ends = (
        {m.end() - 1 for m in _LIST_PAREN_RE.finditer(text)}
        if pair_before_list and ")" in closes else set()
    )
    depth = 0
    for index, ch in enumerate(text):
        if ch in opens:
            depth += 1
        elif ch in closes:
            # 列表编号只含右圆括号。优先配对时，已有左括号的「16）」是数值的结尾。
            if depth == 0 and index in list_ends:
                continue
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _check_paired_brackets(src: str, dst: str, *, pair_before_list: bool = False) -> list[QaIssue]:
    if pair_before_list:
        src = _without_numbered_lists(src)
        dst = _without_numbered_lists(dst)
    else:
        src = _LIST_PAREN_RE.sub("", src)
        dst = _LIST_PAREN_RE.sub("", dst)
    broken: list[str] = []
    for label, opens, closes in _BRACKET_FAMILIES:
        # 只在原文该类括号本身平衡时校验译文（原文就是残缺半个括号时不强求）。
        if not _brackets_balanced(src, opens, closes, pair_before_list=pair_before_list):
            continue
        if not _brackets_balanced(dst, opens, closes, pair_before_list=pair_before_list):
            broken.append(label)
    if not broken:
        return []
    joined = "、".join(broken)
    return [
        QaIssue(
            code=CODE_UNBALANCED_BRACKETS,
            message=f"译文成对括号未闭合或数量不匹配：{joined}",
            hint=f"请检查并修复译文中未成对闭合的括号（{joined}），确保每个左括号都有对应的右括号。",
        )
    ]


_BRACKET_VARIANTS = str.maketrans("﹙﹚﹛﹜﹝﹞｛｝｢｣", "(){}[]{}「」")
_LEADING_MARKER = re.compile(r"(?:^|[\r\n])[^\S\r\n]*(?:[0-9]{1,3}|[a-zA-Z])[)）.、]")


def _check_bracket_counts(src: str, dst: str) -> list[QaIssue]:
    """图纸只检查原文左右数量相等的括号类，允许译文成对增删括号。"""
    src = _LEADING_MARKER.sub("", src.translate(_BRACKET_VARIANTS))
    dst = _LEADING_MARKER.sub("", dst.translate(_BRACKET_VARIANTS))
    broken: list[str] = []
    for label, opens, closes in _BRACKET_FAMILIES:
        if sum(src.count(ch) for ch in opens) != sum(src.count(ch) for ch in closes):
            continue
        if sum(dst.count(ch) for ch in opens) != sum(dst.count(ch) for ch in closes):
            broken.append(label)
    if not broken:
        return []
    joined = "、".join(broken)
    return [
        QaIssue(
            code=CODE_UNBALANCED_BRACKETS,
            message=f"译文成对括号未闭合或数量不匹配：{joined}",
            hint=f"请检查并修复译文中未成对闭合的括号（{joined}），确保每个左括号都有对应的右括号。",
        )
    ]


# ── 4. 条款序号守恒 ───────────────────────────────────────────────────────────

# 行首多级条款号（如 `3.2.1 `、`1.2.3.4 `、`A.1.2 `），排除日期（2026.05.12）和版本号/小数。
_LEADING_MULTI_CLAUSE_RE = re.compile(
    r"(?:^|\n)\s*([A-Z]?\d{1,2}(?:\.\d{1,3}){1,4})(?=\s|[\u4e00-\u9fffA-Za-z（(：:、—–-])"
)
# 明确的条款引用：Article 12 / Art. 4.2 / Clause 5.1 / Section 3.2.1 / 第 12 条 / 第3.2款
_NAMED_CLAUSE_RE = re.compile(
    r"(?:"
    r"\b(?:Article|Art\.|Clause|Section|Sub-?clause|Paragraph|Para\.|Chapitre|Alinéa)\s+"
    r"(\d{1,3}(?:\.\d{1,3}){0,3})\b"
    r"|"
    r"第\s*(\d{1,3}(?:\.\d{1,3}){0,3})\s*[条款章节项]"
    r")",
    re.IGNORECASE,
)


def _extract_clause_numbers(text: str) -> list[str]:
    found: list[str] = []
    for match in _LEADING_MULTI_CLAUSE_RE.finditer(text):
        num = match.group(1)
        # 排除明显年份开头的日期（如 2026.05.12）
        first = num.split(".", 1)[0]
        if first.isdigit() and len(first) == 4 and 1900 <= int(first) <= 2100:
            continue
        # 若紧跟在后面的是工程单位或百分号，则是测量值不是条款号（如 `3.5 mm`）
        tail = text[match.end():match.end() + 8].lstrip()
        if tail.startswith(("%", "％")) or re.match(rf"^(?:{_METRIC_UNIT_ALT})(?![A-Za-z0-9])", tail, re.IGNORECASE):
            continue
        if num not in found:
            found.append(num)
    for match in _NAMED_CLAUSE_RE.finditer(text):
        num = match.group(1) or match.group(2)
        if num and num not in found:
            found.append(num)
    return found


def _clause_number_in_text(clause_num: str, text: str) -> bool:
    if re.search(rf"(?<![A-Za-z0-9.]){re.escape(clause_num)}(?!\.?[A-Za-z0-9])", text):
        return True
    # 单个整数条款号（如 Article 12 -> 第十二条）：放行对应的中文数字写法。
    if clause_num.isdigit():
        n = int(clause_num)
        cn = _int_to_cn(n)
        if cn and re.search(rf"第\s*{re.escape(cn)}\s*[条款章节项]", text):
            return True
    return False


_CN_DIGITS = "零一二三四五六七八九"


def _int_to_cn(n: int) -> str:
    if not 1 <= n <= 99:
        return ""
    if n < 10:
        return _CN_DIGITS[n]
    tens, ones = divmod(n, 10)
    prefix = "" if tens == 1 else _CN_DIGITS[tens]
    return f"{prefix}十{_CN_DIGITS[ones] if ones else ''}"


def _check_clause_numbers(src: str, dst: str) -> list[QaIssue]:
    clauses = _extract_clause_numbers(src)
    if not clauses:
        return []
    missing = [num for num in clauses if not _clause_number_in_text(num, dst)]
    if not missing:
        return []
    joined = "、".join(missing[:6])
    return [
        QaIssue(
            code=CODE_CLAUSE_NUMBER,
            message=f"条款序号与原文不一致（缺失 {joined}）",
            hint=f"必须原样保留原文中的条款编号（{joined}），不得省略、改号或重排层级。",
        )
    ]


def check_text(
    source: str,
    translation: str,
    *,
    check_numbers: Callable[[str, str], list[QaIssue]] | None = None,
    pair_before_list: bool = False,
    bracket_texts: tuple[str, str] | None = None,
    bracket_count_mode: bool = False,
) -> list[QaIssue]:
    """核对单位、括号和条款号。需要共用数字检查的走法先对同一份净文本查数字。"""
    src = _clean_text(source).strip()
    dst = _clean_text(translation).strip()
    if not src or not dst or src.casefold() == dst.casefold():
        return []
    issues = check_numbers(src, dst) if check_numbers is not None else []
    issues.extend(_check_physical_units(src, dst))
    bracket_src, bracket_dst = (src, dst) if bracket_texts is None else map(_clean_text, bracket_texts)
    if bracket_count_mode:
        issues.extend(_check_bracket_counts(bracket_src, bracket_dst))
    else:
        issues.extend(_check_paired_brackets(bracket_src, bracket_dst, pair_before_list=pair_before_list))
    issues.extend(_check_clause_numbers(src, dst))
    return issues


def qa_problem_summary(issues: Iterable[QaIssue]) -> str:
    return "；".join(issue.message for issue in issues if issue.message)
