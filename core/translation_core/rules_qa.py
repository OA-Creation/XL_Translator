"""统一确定性 QA 校验与 STRONG_LAST_RETRY 自愈（Item 103 · A-05）。

覆盖文本流（``DedupScope.FILE``）、任务流（``DedupScope.TASK``）与页面流（``DedupScope.PAGE``），
在写回前执行四项纯本地、确定性、零误报的工程与法务质检：

1. **数字与小数点守恒**（``numeric_decimal_mismatch``）：原文数字及带小数点数值在译文中完整守恒，
   拦截小数点移位（如 ``12.50`` → ``125.0`` / ``1250``）或数字遗漏；兼容英法小数点/千分位写法；
2. **工程物理单位禁换算**（``unit_conversion_forbidden``）：原文含公制工程物理单位
   （``mm/cm/m/km/MPa/kPa/kN/kg/kW/kVA/Hz/°C`` 等）时，禁止静默换算为英制单位
   （``inch/ft/psi/lbf/lb/°F/gal`` 等）或无故丢弃物理单位；
3. **成对括号守恒**（``unbalanced_brackets``）：原文括号成对闭合时，译文中的圆括号、方括号、
   花括号、书名号及中文括号必须成对闭合（自动放行列表编号如 ``1)``、``a)``）；
4. **条款序号守恒**（``clause_number_mismatch``）：原文中的多级条款号（如 ``3.2.1``）与明确条款引用
   （``Article 12`` / ``Clause 4.2`` / ``第 12 条``）在译文中不得丢失或篡改。

首次校验不通过时，自动生成带明确纠错提示的重译指令并触发 ``STRONG_LAST_RETRY`` 自愈
（优先在最后一轮切换已配置的强模型）；自愈通过则直接采用修正后的译文，仍不通过才标为「需复核」。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from loguru import logger

from core.strong_retry import enabled as strong_retry_enabled
from core.strong_retry import is_final_round
from core.translation_filter import _missing_number_tokens

CODE_NUMERIC_DECIMAL = "numeric_decimal_mismatch"
CODE_UNIT_CONVERSION = "unit_conversion_forbidden"
CODE_UNBALANCED_BRACKETS = "unbalanced_brackets"
CODE_CLAUSE_NUMBER = "clause_number_mismatch"

# 去除段内格式标记（<g1>…</g1>、<x1/>）后再做纯文本校验。
_INLINE_MARK_RE = re.compile(r"<\s*/?\s*g\s*\d+\s*>|<\s*x\s*\d+\s*/\s*>", re.IGNORECASE)
# 剥离列表编号（如行首或空白后的 `1)`、`a)`、`ii)`），避免误判为未闭合右括号。
_LIST_PAREN_RE = re.compile(r"(?:^|(?<=[\s\n]))(?:[A-Za-z]|[0-9]{1,3}|[ivxlcIVXLC]{1,4})[)）](?=\s|$)")

# ── 1. 数字与小数点守恒 ────────────────────────────────────────────────────────

# 匹配带小数点的数值（支持 12.50、0.05、1,500.25、12,50 等），排除多点条款号/日期（1.2.3 / 2026.05.12）。
_DECIMAL_TOKEN_RE = re.compile(
    r"(?<![\d.,A-Za-z])(\d{1,3}(?:[ ,\u00a0]\d{3})+|\d+)([.,])(\d+)(?![\d.,])"
)
# 任何可用于数值比较的数字串（含整数与小数）。
_ANY_NUMBER_RE = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:[ ,.\u00a0]\d{3})*(?:[.,]\d+)?|\d+(?:[.,]\d+)?)(?![\d.,])"
)


# 仅将全角阿拉伯数字与全角小数点/逗号转为半角；严禁使用 NFKC，避免把上标 `²`/`³` 拆成假数字 `2`/`3`。
_FULLWIDTH_NUM_TRANS = str.maketrans("０１２３４５６７８９．，", "0123456789.,")


def _clean_text(text: object) -> str:
    return _INLINE_MARK_RE.sub("", str(text or "")).translate(_FULLWIDTH_NUM_TRANS)


def _add_decimal(candidates: set[Decimal], raw: str) -> None:
    try:
        candidates.add(Decimal(raw))
    except InvalidOperation:
        logger.debug(f"[QA] 忽略无法解析的数字片段：{raw!r}")


def _parse_decimal_candidates(raw: str) -> set[Decimal]:
    """解析数字串可能的数值（兼容法/德文小数逗号与英文千分位逗号）。"""
    token = str(raw or "").strip().replace("\u00a0", " ")
    if not token:
        return set()
    candidates: set[Decimal] = set()
    compact = token.replace(" ", "")
    # 情况 A：点作小数点（去掉逗号千分位）
    if "." in compact and "," in compact:
        if compact.rfind(".") > compact.rfind(","):
            _add_decimal(candidates, compact.replace(",", ""))
        else:
            _add_decimal(candidates, compact.replace(".", "").replace(",", "."))
    elif "." in compact:
        if compact.count(".") == 1:
            _add_decimal(candidates, compact)
    elif "," in compact:
        parts = compact.split(",")
        if len(parts) == 2:
            # 1,500 可能是 1500（千分位）也可能是 1.5（小数逗号）
            _add_decimal(candidates, parts[0] + "." + parts[1])
            if len(parts[1]) == 3:
                _add_decimal(candidates, parts[0] + parts[1])
        else:
            _add_decimal(candidates, compact.replace(",", ""))
    else:
        _add_decimal(candidates, compact)
    return candidates


def _extract_explicit_decimals(text: str) -> list[tuple[str, Decimal]]:
    """提取原文中明确带小数部分的数值（如 12.50、0.05、3,14），忽略千分位整数如 1,500。"""
    found: list[tuple[str, Decimal]] = []
    for match in _DECIMAL_TOKEN_RE.finditer(text):
        whole_part, sep, frac_part = match.group(1), match.group(2), match.group(3)
        raw = match.group(0)
        # 英文千分位整数（1,000 / 12,500）不当成小数；但 12.500 或 0,005 仍是小数。
        if sep == "," and len(frac_part) == 3 and whole_part.isdigit() and int(whole_part) >= 1:
            continue
        digits_whole = re.sub(r"[ ,\u00a0]", "", whole_part)
        try:
            value = Decimal(f"{digits_whole}.{frac_part}")
        except InvalidOperation:
            continue
        # 仅关注确实带小数位的数（或明确写了小数零的工程精度如 12.50 / 0.05）
        found.append((raw, value))
    return found


def _all_number_values(text: str) -> set[Decimal]:
    values: set[Decimal] = set()
    for match in _ANY_NUMBER_RE.finditer(text):
        values.update(_parse_decimal_candidates(match.group(1)))
    return values


def _check_numbers_and_decimals(src: str, dst: str) -> list[QaIssue]:
    issues: list[QaIssue] = []
    missing_tokens = _missing_number_tokens(src, dst)
    if missing_tokens:
        shown = list(dict.fromkeys(tok.token.strip() for tok in missing_tokens if tok.token.strip()))[:6]
        if shown:
            issues.append(
                QaIssue(
                    code=CODE_NUMERIC_DECIMAL,
                    message=f"译文缺少或改动了原文数字：{'、'.join(shown)}",
                    hint=f"必须完整保留原文中的全部数字与小数点（{'、'.join(shown)}），不得遗漏、改动或换算。",
                )
            )
            return issues

    decimals = _extract_explicit_decimals(src)
    if decimals:
        dst_values = _all_number_values(dst)
        bad_decimals: list[str] = []
        for raw, dec_val in decimals:
            if dec_val not in dst_values and raw not in bad_decimals:
                bad_decimals.append(raw)
        if bad_decimals:
            issues.append(
                QaIssue(
                    code=CODE_NUMERIC_DECIMAL,
                    message=f"译文小数点或精度与原文不一致：{'、'.join(bad_decimals[:6])}",
                    hint=f"必须保持小数数值完全一致（{'、'.join(bad_decimals[:6])}），严禁移动小数点或改变数值大小。",
                )
            )
    return issues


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


def _check_physical_units(src: str, dst: str) -> list[QaIssue]:
    metric_hits = list(_METRIC_NUM_UNIT_RE.finditer(src))
    if not metric_hits:
        return []
    src_imperial = {m.group(1).casefold() for m in _IMPERIAL_NUM_UNIT_RE.finditer(src)}
    dst_imperial = [m.group(1) for m in _IMPERIAL_NUM_UNIT_RE.finditer(dst) if m.group(1).casefold() not in src_imperial]
    dst_lower = dst.casefold()

    missing_strict: list[str] = []
    for match in metric_hits:
        raw_num, raw_unit = match.group(1), match.group(2)
        unit_key = raw_unit.casefold()
        if unit_key in _STRICT_SI_UNITS and not _metric_unit_present(unit_key, dst_lower):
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


def _brackets_balanced(text: str, opens: str, closes: str) -> bool:
    depth = 0
    for ch in text:
        if ch in opens:
            depth += 1
        elif ch in closes:
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _check_paired_brackets(src: str, dst: str) -> list[QaIssue]:
    src_no_list = _LIST_PAREN_RE.sub("", src)
    dst_no_list = _LIST_PAREN_RE.sub("", dst)
    broken: list[str] = []
    for label, opens, closes in _BRACKET_FAMILIES:
        # 只在原文该类括号本身平衡时校验译文（原文就是残缺半个括号时不强求）。
        if not _brackets_balanced(src_no_list, opens, closes):
            continue
        if not _brackets_balanced(dst_no_list, opens, closes):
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
    if re.search(rf"(?<![A-Za-z0-9.]){re.escape(clause_num)}(?![A-Za-z0-9.])", text):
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


# ── 统一入口与自愈 ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class QaIssue:
    code: str
    message: str
    hint: str


@dataclass
class QaSelfHealResult:
    """确定性 QA 校验与自愈结果。"""

    #: 自愈成功的 {原文: 修正后的译文}
    fixed: dict[str, str] = field(default_factory=dict)
    #: 自愈后仍未通过的 {原文: 具体差异说明}（交由调用方标「需复核」）
    flagged: dict[str, str] = field(default_factory=dict)
    #: 自愈后仍未通过的原始问题列表 {原文: [QaIssue, ...]}
    flagged_issues: dict[str, list[QaIssue]] = field(default_factory=dict)
    #: 触发过强模型最后一轮自愈的条数
    strong_retry_used: int = 0
    #: 总重试调用次数
    retry_calls: int = 0


def deterministic_qa_issues(
    source: str,
    translation: str,
    *,
    target_lang: str = "",
) -> list[QaIssue]:
    """对单条译文运行四项确定性 QA，通过返回空列表，否则返回具体问题清单。"""
    src = _clean_text(source).strip()
    dst = _clean_text(translation).strip()
    if not src or not dst or src.casefold() == dst.casefold():
        return []
    issues: list[QaIssue] = []
    issues.extend(_check_numbers_and_decimals(src, dst))
    issues.extend(_check_physical_units(src, dst))
    issues.extend(_check_paired_brackets(src, dst))
    issues.extend(_check_clause_numbers(src, dst))
    return issues


def qa_problem_summary(issues: Iterable[QaIssue]) -> str:
    return "；".join(issue.message for issue in issues if issue.message)


def build_qa_correction_prompt(base_prompt: str, previous: str, issues: Iterable[QaIssue]) -> str:
    """构造带明确确定性纠错要求的自愈重译提示词。"""
    items = list(issues)
    hints = "\n".join(f"- {issue.hint}" for issue in items if issue.hint)
    return (
        f"{base_prompt}\n\n"
        "【自动质检纠错要求】上一版译文未通过确定性质量校验，请以上一版译文为基础，仅修正以下具体问题并输出完整译文，"
        "不要输出任何解释：\n"
        f"上一版译文：{previous}\n"
        f"{hints}"
    )


def self_heal_deterministic_qa(
    pairs: Mapping[str, str],
    *,
    target_lang: str,
    source_lang: str = "auto",
    engine: Any = None,
    translate_fn: Callable[[list[str], str], Mapping[str, str]] | None = None,
    strong_retry: Any = None,
    system_prompt: str = "",
    should_stop: Callable[[], bool] | None = None,
    log: Callable[[str, str], None] | None = None,
    max_attempts: int = 2,
    skip: Iterable[str] = (),
) -> QaSelfHealResult:
    """对一批译文执行确定性 QA：首次不通过自动触发带纠错提示的自愈（含 ``STRONG_LAST_RETRY``），
    仍不通过才记入 ``flagged`` 标「需复核」。"""
    result = QaSelfHealResult()
    skipped = set(skip)
    failing: list[tuple[str, str, list[QaIssue]]] = []
    for source, translation in pairs.items():
        if source in skipped:
            continue
        issues = deterministic_qa_issues(source, translation, target_lang=target_lang)
        if issues:
            failing.append((source, translation, issues))
    if not failing:
        return result

    can_retry = (
        max_attempts > 0
        and (callable(getattr(engine, "translate_batch", None)) or translate_fn is not None)
    )
    use_strong = strong_retry is not None and strong_retry_enabled()

    for source, current_tr, current_issues in failing:
        healed = False
        candidate = current_tr
        remaining = current_issues

        if can_retry and not (should_stop is not None and should_stop()):
            rounds = max(1, int(max_attempts))
            for round_no in range(1, rounds + 1):
                if should_stop is not None and should_stop():
                    break
                prompt = build_qa_correction_prompt(system_prompt, candidate, remaining)
                reply: str | None = None
                tried_strong = False
                # 至少 2 轮时的最后一轮走 STRONG_LAST_RETRY；只有 1 轮时不换模型
                # （翻译模型至少要带着意见改过一次，见 core.strong_retry 模块说明）
                if (
                    use_strong
                    and strong_retry is not None
                    and engine is not None
                    and is_final_round(round_no, rounds)
                ):
                    strong_engine = strong_retry.engine_for(engine)
                    if strong_engine is not None:
                        tried_strong = True
                        try:
                            out = strong_engine.translate_batch(
                                [source], target_lang, prompt, source_lang=source_lang
                            )
                            reply = str((out or {}).get(source) or "").strip() or None
                            result.strong_retry_used += 1
                            result.retry_calls += 1
                        except Exception as exc:  # noqa: BLE001 - fall back to primary engine
                            logger.debug(f"[QA 自愈] 强模型重译失败，回退常规模型：{exc!r}")
                            reply = None
                if reply is None:
                    try:
                        if translate_fn is not None:
                            out = translate_fn([source], prompt)
                            reply = str((out or {}).get(source) or "").strip() or None
                            result.retry_calls += 1
                        elif engine is not None:
                            out = engine.translate_batch([source], target_lang, prompt, source_lang=source_lang)
                            reply = str((out or {}).get(source) or "").strip() or None
                            result.retry_calls += 1
                    except Exception as exc:  # noqa: BLE001 - keep existing translation and flag
                        logger.debug(f"[QA 自愈] 第 {round_no} 轮自愈重译失败：{exc!r}")
                        reply = None
                if not reply or reply.casefold() == source.casefold():
                    if tried_strong:
                        break
                    continue
                new_issues = deterministic_qa_issues(source, reply, target_lang=target_lang)
                if not new_issues:
                    result.fixed[source] = reply
                    healed = True
                    break
                candidate = reply
                remaining = new_issues

        if not healed:
            result.flagged[source] = qa_problem_summary(remaining)
            result.flagged_issues[source] = list(remaining)

    if log is not None:
        if result.fixed:
            log("INFO", f"确定性质量校验：自动修正 {len(result.fixed)} 处数字、单位、括号或条款编号异常")
        if result.flagged:
            log("WARN", f"确定性质量校验：有 {len(result.flagged)} 处数字、单位、括号或条款编号与原文对不上，已标记需复核")
    return result
