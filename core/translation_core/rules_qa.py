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
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from loguru import logger

from core.strong_retry import is_final_round
from core.translation_filter import is_kept_as_is, missing_number_tokens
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
from core.user_rules.session import (
    PROTECT_HINT,
    REASON_REORDERED,
    RuleSession,
    keeps_marker_order,
    marker_order,
    markers_moved,
)
from core.user_rules.session import current as current_rules

CODE_NUMERIC_DECIMAL = "numeric_decimal_mismatch"
CODE_PROTECTED_REORDERED = "protected_reordered"

# ── 1. 数字与小数点守恒 ────────────────────────────────────────────────────────

# 匹配带小数点的数值（支持 12.50、0.05、1,500.25、12,50 等），排除多点条款号/日期（1.2.3 / 2026.05.12）。
_DECIMAL_TOKEN_RE = re.compile(
    r"(?<![\d.,A-Za-z])(\d{1,3}(?:[ ,\u00a0]\d{3})+|\d+)([.,])(\d+)(?![\d.,])"
)
# 任何可用于数值比较的数字串（含整数与小数）。
_ANY_NUMBER_RE = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:[ ,.\u00a0]\d{3})*(?:[.,]\d+)?|\d+(?:[.,]\d+)?)(?![\d.,])"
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


# ── 统一入口与自愈 ─────────────────────────────────────────────────────────────


@dataclass
class QaSelfHealResult:
    """确定性 QA 校验与自愈结果。"""

    #: 自愈成功的 {原文: 修正后的译文}
    fixed: dict[str, str] = field(default_factory=dict)
    #: 自愈后仍未通过的 {原文: 具体差异说明}（交由调用方标「需复核」）。
    #: 同时在 ``fixed`` 里的：译文照用，只是受保护片段换了先后，也标「需复核」。
    flagged: dict[str, str] = field(default_factory=dict)
    #: 自愈后仍未通过的原始问题列表 {原文: [QaIssue, ...]}
    flagged_issues: dict[str, list[QaIssue]] = field(default_factory=dict)
    #: 有一轮回答只因为受保护片段换了顺序被拒（别的检查都过）的原文：原译稿保留、标需复核，不退回原文
    order_blocked: set[str] = field(default_factory=set)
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
    return check_text(source, translation, check_numbers=_check_numbers_and_decimals)


def build_qa_correction_prompt(base_prompt: str, previous: str | None, issues: Iterable[QaIssue]) -> str:
    """构造带明确确定性纠错要求的自愈重译提示词。``previous`` 为 None：上一版不能送，按原文重新翻译。"""
    items = list(issues)
    hints = "\n".join(f"- {issue.hint}" for issue in items if issue.hint)
    if previous is None:
        return (
            f"{base_prompt}\n\n"
            "【自动质检纠错要求】上一次的译文未通过确定性质量校验，请按原文重新完整翻译，避免以下具体问题，"
            f"不要输出任何解释：\n{hints}"
        )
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
    user_rules: RuleSession | None = None,
) -> QaSelfHealResult:
    """对一批译文执行确定性 QA：首次不通过自动触发带纠错提示的自愈（含最后一轮换强模型），
    仍不通过才记入 ``flagged`` 标「需复核」。"""
    result = QaSelfHealResult()
    rules = user_rules if user_rules is not None else current_rules()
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
    use_strong = strong_retry is not None

    for source, current_tr, current_issues in failing:
        healed = False
        candidate = current_tr
        remaining = current_issues
        moved = False  # 手上这一稿的受保护片段先后和原文不同，而且是从头重译时换的

        if can_retry and not (should_stop is not None and should_stop()):
            masked_source, source_fragments = source, []
            if rules is not None:
                # 遮参考文字的时间用完时，要翻译的原文仍按翻译请求遮。
                masked_source, source_fragments = rules.mask_aux(source) or rules.mask(source, count_hits=False)
                if source_fragments:
                    rules.remember_source(masked_source, source_fragments)
            rounds = max(1, int(max_attempts))
            for round_no in range(1, rounds + 1):
                if should_stop is not None and should_stop():
                    break
                previous: str | None = candidate
                draft_fragments: list[str] = []
                if rules is not None:
                    previous, draft_fragments = rules.mask_draft(candidate, source_fragments)
                    if previous is None:
                        # 上一稿里有原文对不上的受保护内容：送出去会外露，遮了又换不回，不带上一稿重译。
                        logger.debug("[QA 自愈] 上一稿无法安全遮住受保护内容，不带上一稿重译")
                prompt_issues = remaining
                if rules is not None:
                    safe_hints = {
                        CODE_NUMERIC_DECIMAL: "保持原文中的数字和小数点准确，不要遗漏、改动或换算。",
                        CODE_UNIT_CONVERSION: "保留原文中的工程单位，不要换算成其他单位。",
                        CODE_UNBALANCED_BRACKETS: "保持原文括号成对闭合。",
                        CODE_CLAUSE_NUMBER: "准确保留原文条款编号和引用。",
                    }
                    prompt_issues = []
                    for issue in remaining:
                        if rules.contains_protected_piece(issue.hint, [*source_fragments, *draft_fragments]):
                            hint = safe_hints.get(issue.code, "请修正这一项质量问题并保留所有受保护片段。")
                        else:
                            hint = rules.scrub(issue.hint, source_fragments, draft_fragments)
                        prompt_issues.append(QaIssue(issue.code, issue.message, hint))
                prompt = build_qa_correction_prompt(system_prompt, previous, prompt_issues)
                if rules is not None and source_fragments:
                    prompt += f"\n- {PROTECT_HINT}"
                    # 送出去的是遮过的原文，按原文词语命中的「附加要求」在这里补上。
                    seen = rules.requirements_for([masked_source])
                    missed = [line for line in rules.requirements_for([source]) if line not in seen]
                    if missed:
                        prompt += "".join(f"\n- {rules.requirement_line(line, source_fragments)}" for line in missed)
                reply: str | None = None
                tried_strong = False

                def ask_model(
                    request_engine: Any = None,
                    *,
                    correction_prompt: str = prompt,
                    source_text: str = source,
                    request_source: str = masked_source,
                    source_markers: list[str] = source_fragments,
                    previous_text: str | None = previous,
                ) -> str | None:
                    nonlocal moved
                    if request_engine is not None:
                        out = request_engine.translate_batch(
                            [request_source], target_lang, correction_prompt, source_lang=source_lang
                        )
                    elif translate_fn is not None:
                        out = translate_fn([request_source], correction_prompt)
                    else:
                        return None
                    value = (out or {}).get(request_source) or (out or {}).get(source_text)
                    response = str(value or "").strip()
                    if rules is not None and not source_markers and re.search(r"⟦R\d+⟧", response):
                        return None
                    if rules is not None and source_markers:
                        # 改稿不许换标记顺序；没带上一稿、或上一稿就是原文时可以（译文常要调语序）。
                        revising = previous_text is not None and not is_kept_as_is(request_source, previous_text)
                        if revising and not keeps_marker_order(response, marker_order(previous_text or "")):
                            logger.debug("[QA 自愈] 受保护片段的顺序发生变化，保留原稿并标需复核")
                            reordered = rules.unmask(response, source_markers)
                            if (
                                reordered
                                and reordered.casefold() != source_text.casefold()
                                and not deterministic_qa_issues(source_text, reordered, target_lang=target_lang)
                            ):
                                result.order_blocked.add(source_text)
                            return None
                        restored = rules.unmask(response, source_markers)
                        if restored and not revising:
                            moved = markers_moved(response, source_markers)
                        response = restored or ""
                    return response or None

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
                            reply = ask_model(strong_engine)
                            result.strong_retry_used += 1
                            result.retry_calls += 1
                        except Exception as exc:  # noqa: BLE001 - fall back to primary engine
                            logger.debug(f"[QA 自愈] 强模型重译失败，回退常规模型：{exc!r}")
                            reply = None
                if reply is None:
                    try:
                        if translate_fn is not None:
                            reply = ask_model()
                            result.retry_calls += 1
                        elif engine is not None:
                            reply = ask_model(engine)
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
                    if moved:
                        # 译文照用（多半只是正常调语序），但两个名字写反程序看不出来：同时标需复核。
                        result.flagged[source] = REASON_REORDERED
                        result.flagged_issues[source] = [
                            QaIssue(CODE_PROTECTED_REORDERED, REASON_REORDERED, "")
                        ]
                    break
                candidate = reply
                remaining = new_issues

        if not healed:
            result.flagged[source] = qa_problem_summary(remaining)
            result.flagged_issues[source] = list(remaining)

    if log is not None:
        if result.fixed:
            log("INFO", f"确定性质量校验：自动修正 {len(result.fixed)} 处数字、单位、括号或条款编号异常")
        if failed := len(result.flagged.keys() - result.fixed.keys()):
            log("WARN", f"确定性质量校验：有 {failed} 处数字、单位、括号或条款编号与原文对不上，已标记需复核")
    return result
