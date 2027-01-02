"""统一确定性 QA 校验与最后一轮换强模型（core.strong_retry）自愈（Item 103 · A-05）。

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

首次校验不通过时，自动生成带明确纠错提示的重译指令并触发最后一轮换强模型（``core.strong_retry``）自愈
（优先在最后一轮切换已配置的强模型）；自愈通过则直接采用修正后的译文，仍不通过才标为「需复核」。

原文带「万」「亿」的数由模型核对大小（``amounts``），上面的数字检查只看其余的数；没问成的照旧全由程序检查。
第 2 项说单位丢了的，先请模型看是不是真丢（``kept_units``），单位还在的不重译、不标。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from loguru import logger

from core import prompt_v2
from core.strong_retry import is_final_round
from core.translation_filter import missing_number_tokens
from core.translation_core.amounts import amount_hint, amount_problem, amounts_in, without_amounts
from core.translation_core.kept_units import unit_reported, with_unit_verdict
from core.translation_core.qa_checks import (
    CODE_CLAUSE_NUMBER as CODE_CLAUSE_NUMBER,
    CODE_UNBALANCED_BRACKETS as CODE_UNBALANCED_BRACKETS,
    CODE_UNIT_CONVERSION as CODE_UNIT_CONVERSION,
    QaIssue as QaIssue,
    _check_clause_numbers as _check_clause_numbers,
    _check_paired_brackets as _check_paired_brackets,
    _check_physical_units as _check_physical_units,
    check_text,
    qa_problem_summary as qa_problem_summary,
)

if TYPE_CHECKING:
    from core.translation_review import AmountReview, ReviewVerdict

CODE_NUMERIC_DECIMAL = "numeric_decimal_mismatch"

# 小数用逗号、千分位用点的原文语言：「1.500 kg」是 1500。只收写法没有歧义的，英法西等和没认出来的不算。
_DOT_GROUPING_LANGS = frozenset({"de", "it", "pt", "nl", "da", "tr", "id"})
_DOT_GROUPED_RE = re.compile(r"[1-9]\d{0,2}\.\d{3}")
# 窄不换行空格（法文 1 234,50）、细空格、数字空格、撇号（瑞士 1'234.50）也是千分位：先换成不换行空格再比。
_OTHER_GROUP_SEP_RE = re.compile("(?<=\\d)[\u2007\u2009\u202f'\u2019](?=\\d{3}(?!\\d))")

# ── 1. 数字与小数点守恒 ────────────────────────────────────────────────────────

# 匹配带小数点的数值（支持 12.50、0.05、1,500.25、12,50 等），排除多点条款号/日期（1.2.3 / 2026.05.12）。
_DECIMAL_TOKEN_RE = re.compile(
    r"(?<![\d.,A-Za-z])(\d{1,3}(?:[ ,\u00a0]\d{3})+|\d+)([.,])(\d+)(?![\d.,])"
)
# 任何可用于数值比较的数字串（含整数与小数）。数字后的逗号、句号只有再跟数字才算数字的一部分。
_ANY_NUMBER_RE = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:[ ,.\u00a0]\d{3})*(?:[.,]\d+)?|\d+(?:[.,]\d+)?)(?!\d|[.,]\d)"
)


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
        elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", compact):
            _add_decimal(candidates, compact.replace(".", ""))  # 1.234.567
    elif "," in compact:
        parts = compact.split(",")
        if len(parts) == 2:
            # 1,500 可能是 1500（千分位）也可能是 1.5（小数逗号）
            _add_decimal(candidates, parts[0] + "." + parts[1])
            if len(parts[1]) == 3 and len(parts[0]) <= 3:
                _add_decimal(candidates, parts[0] + parts[1])
        else:
            _add_decimal(candidates, compact.replace(",", ""))
    else:
        _add_decimal(candidates, compact)
    return candidates


def _extract_explicit_decimals(text: str) -> list[tuple[str, Decimal]]:
    """提取原文中明确带小数部分的数值（如 12.50、0.05、3,14），忽略千分位整数如 1,500。

    1,234,567 按整数 1234567 给出：译文写成 1,234.567 才查得出来。
    """
    found: list[tuple[str, Decimal]] = []
    for match in _DECIMAL_TOKEN_RE.finditer(text):
        whole_part, sep, frac_part = match.group(1), match.group(2), match.group(3)
        raw = match.group(0)
        # 英文千分位整数（1,000 / 12,500）不当成小数；但 12.500 或 0,005 仍是小数。
        if sep == "," and len(frac_part) == 3 and whole_part.isdigit() and int(whole_part) >= 1:
            continue
        digits_whole = re.sub(r"[ ,\u00a0]", "", whole_part)
        point = "" if sep == "," and len(frac_part) == 3 and "," in whole_part else "."
        try:
            value = Decimal(f"{digits_whole}{point}{frac_part}")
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


def _check_numbers_and_decimals(src: str, dst: str, source_lang: str = "") -> list[QaIssue]:
    issues: list[QaIssue] = []
    missing_tokens = missing_number_tokens(src, dst)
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

    src, dst = (_OTHER_GROUP_SEP_RE.sub("\u00a0", text) for text in (src, dst))
    decimals = _extract_explicit_decimals(src)
    if decimals:
        dst_values = _all_number_values(dst)
        bad_decimals: list[str] = []
        dot_groups = re.split(r"[-_]", str(source_lang or "").lower())[0] in _DOT_GROUPING_LANGS
        for raw, dec_val in decimals:
            if dot_groups and _DOT_GROUPED_RE.fullmatch(raw) and dec_val * 1000 in dst_values:
                continue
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


# ── 统一入口与自愈 ─────────────────────────────────────────────────────────────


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
    #: 核对「万」「亿」数值和工程单位发了几次请求。
    amount_requests: int = 0


def deterministic_qa_issues(
    source: str,
    translation: str,
    *,
    target_lang: str = "",
    source_lang: str = "",
) -> list[QaIssue]:
    """对单条译文运行四项确定性 QA，通过返回空列表，否则返回具体问题清单。"""
    return check_text(source, translation, check_numbers=lambda src, dst: _check_numbers_and_decimals(src, dst, source_lang))


def _issues_with_verdict(
    source: str, translation: str, verdict: ReviewVerdict | None, *, target_lang: str, source_lang: str
) -> list[QaIssue]:
    """带「万」「亿」的数听模型的（``verdict``），其余照程序检查；模型没看过时全由程序检查。"""
    checked = source if verdict is None else without_amounts(source)
    issues = deterministic_qa_issues(checked, translation, target_lang=target_lang, source_lang=source_lang)
    if verdict is not None and not verdict.equivalent:
        reason = verdict.objection
        issues.insert(0, QaIssue(CODE_NUMERIC_DECIMAL, amount_problem(source, reason), amount_hint(source, reason)))
    return issues


def build_qa_correction_prompt(base_prompt: str, previous: str, issues: Iterable[QaIssue]) -> str:
    """构造带明确确定性纠错要求的自愈重译提示词。"""
    items = list(issues)
    if prompt_v2.on():
        return prompt_v2.with_revision(base_prompt, [issue.hint for issue in items], previous=previous)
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
    review_amounts: AmountReview | None = None,
) -> QaSelfHealResult:
    """对一批译文执行确定性 QA：首次不通过自动触发带纠错提示的自愈（含最后一轮换强模型），
    仍不通过才记入 ``flagged`` 标「需复核」。

    ``review_amounts``：带「万」「亿」的数、程序说丢了的单位请模型核对；不给时照旧全由程序检查。"""
    result = QaSelfHealResult()
    skipped = set(skip)
    with_amounts = {
        source: translation for source, translation in pairs.items() if source not in skipped and amounts_in(source)
    } if review_amounts is not None else {}
    verdicts = review_amounts(with_amounts) if review_amounts is not None and with_amounts else {}
    wrong_amounts = sum(1 for verdict in verdicts.values() if not verdict.equivalent)
    failing: list[tuple[str, str, list[QaIssue]]] = []
    for source, translation in pairs.items():
        if source in skipped:
            continue
        issues = _issues_with_verdict(
            source, translation, verdicts.get(source), target_lang=target_lang, source_lang=source_lang)
        if issues:
            failing.append((source, translation, issues))
    review_units = review_amounts.for_units() if review_amounts is not None and failing else None
    unit_verdicts: dict[str, ReviewVerdict] = {}
    if review_units is not None:
        unit_verdicts = review_units({source: text for source, text, issues in failing if unit_reported(issues)})
        judged = ((source, text, with_unit_verdict(source, issues, unit_verdicts.get(source)))
                  for source, text, issues in failing)
        failing = [item for item in judged if item[2]]
    can_retry = (
        max_attempts > 0
        and (callable(getattr(engine, "translate_batch", None)) or translate_fn is not None)
    )
    use_strong = strong_retry is not None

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
                # 至少 2 轮时的最后一轮换强模型（core.strong_retry）；只有 1 轮时不换模型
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
                verdict = verdicts.get(source)
                if verdict is not None and review_amounts is not None:
                    # 说过不对的，重译后没问成也不能当作改好了；原来对的，没问成就照程序的检查。
                    verdict = review_amounts({source: reply}).get(source, None if verdict.equivalent else verdict)
                new_issues = _issues_with_verdict(
                    source, reply, verdict, target_lang=target_lang, source_lang=source_lang)
                if review_units is not None and (source in unit_verdicts or unit_reported(new_issues)):
                    # 和上面一样：最近一次说单位不对的，重译后没问成也不能当作改好了。
                    earlier = unit_verdicts.get(source)
                    unit_verdicts.update(answer := review_units({source: reply}))
                    new_issues = with_unit_verdict(source, new_issues, answer.get(
                        source, earlier if earlier is not None and not earlier.equivalent else None))
                if not new_issues:
                    result.fixed[source] = reply
                    healed = True
                    break
                candidate = reply
                remaining = new_issues

        if not healed:
            result.flagged[source] = qa_problem_summary(remaining)
            result.flagged_issues[source] = list(remaining)

    _log_amounts(log, review_amounts, with_amounts, verdicts, wrong_amounts)
    result.amount_requests = review_amounts.requests if review_amounts is not None else 0
    if review_units is not None:
        result.amount_requests += review_units.requests
    if log is not None:
        if result.fixed:
            log("INFO", f"确定性质量校验：自动修正 {len(result.fixed)} 处数字、单位、括号或条款编号异常")
        if result.flagged:
            log("WARN", f"确定性质量校验：有 {len(result.flagged)} 处数字、单位、括号或条款编号与原文对不上，已标记需复核")
    return result


def _log_amounts(
    log: Callable[[str, str], None] | None, review: AmountReview | None,
    asked: Mapping[str, str], verdicts: Mapping[str, ReviewVerdict], wrong: int,
) -> None:
    if log is None or review is None or not asked:
        return
    message = f"「万」「亿」数值核对：{len(asked)} 处请模型核对（{review.requests} 次请求），{wrong} 处不对"
    missed = len(asked) - len(verdicts)
    log("INFO", message + (f"，{missed} 处没有得到答复，按原来的检查处理" if missed else ""))
