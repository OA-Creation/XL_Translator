# -*- coding: utf-8 -*-
"""
残留修复阶梯：外科修补 + 带反馈重译（Word / Excel 共用，设计 §3.3-3.4）。

分工：
- 本模块负责 prompt 构造、回复解析、验收判定与阶梯编排，全部纯函数可测；
- 传输层（engine.chat 的并发、限流、停止信号）由调用方以回调注入；调用方给了任务的
  限流器时，每个修补请求先在限流器里排到位再发（与正文翻译共用同一份并发额度）；
- diff 受限验收器 surgical_repair_ok 在 core/residual_classifier 中（P1 已落地）。

阶梯（按残留类别路由，验收不过绝不覆盖原译文）：
  term_fragment  → 外科修补 → 验收不过 → 带反馈重译 → 再不过 → 保留原译文待复核
  sentence_block → 带反馈重译 → 不过 → 保留原译文待复核
  cn_date_unit   → 阻断重译（现状规则保留），直接待复核，不花 API
  numbering_prefix（上游确定性修复已失败）→ 不猜，直接待复核，不花 API
"""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from loguru import logger

from core.call_ledger import with_purpose
from core.api_scheduler import API_REQUEST_CATEGORY_RECOVERY
from core import prompt_v2
from core.prompt_cache import carry_meter
from core.residual_classifier import (
    CATEGORY_CN_DATE_UNIT,
    CATEGORY_NUMBERING_PREFIX,
    CATEGORY_QUANTITY_UNIT,
    CATEGORY_TERM_FRAGMENT,
    align_enum_prefix_to_convention,
    classify_residual_spans,
    missing_number_tokens,
    surgical_repair_ok,
)
from core.word_batching import estimate_api_request_weight
from engines.base_engine import get_target_lang_name, strip_markdown_json

# 判断拒收理由是不是给人看的中文句子（residual_classifier 的验收器返回英文）。
_CJK_TEXT_RE = re.compile(r"[\u4e00-\u9fff]")

METHOD_SURGICAL = "surgical"
METHOD_FEEDBACK_RETRANSLATION = "feedback_retranslation"

# 日志/报告里的中文名，Word / Excel 主流程共用这一份
REPAIR_METHOD_LABELS = {
    METHOD_SURGICAL: "局部修正",
    METHOD_FEEDBACK_RETRANSLATION: "整句重译",
}


@dataclass(frozen=True)
class RepairOutcome:
    """一次修复阶梯的最终结论。text 为验收通过的译文；未通过时保持原译文。"""

    accepted: bool
    text: str
    method: str = ""
    reject_reasons: tuple[str, ...] = ()


def _with_document_note(system: str, document_note: str) -> str:
    """把「自动识别场景」写的文档说明接在修补请求末尾（固定要求在前，缓存照样命中）。

    补译只给模型一句源文和一个残留片段，离开了上下文：「FM甲1021」里的「甲」
    在说明里写明是防火门等级，修补时看不到这句话，模型就按字面补成「Class」。
    """
    note = str(document_note or "").strip()
    if not note:
        return system
    return (
        f"{system}\n\n本文档说明（翻译前通读全文后概括，据此理解术语、单字和缩写的含义）：\n{note}"
    )


def build_surgical_repair_messages(
    source_text: str,
    target_text: str,
    span_texts,
    target_lang: str,
    *,
    document_note: str = "",
) -> tuple[str, str]:
    """构造外科修补请求。返回 (system, user)，回复协议为 JSON {"repaired": ...}。"""
    lang_name = get_target_lang_name(target_lang)
    system = prompt_v2.surgical_repair(lang_name) if prompt_v2.on() else (
        "你是一名专业技术文档译审。给你一段中文源文、它的当前译文"
        f"（目标语言：{lang_name}），以及译文中残留未翻译的中文片段。\n"
        "任务：只把残留片段替换为正确的目标语言译法，其余内容一个字都不许改。\n"
        "硬性要求：\n"
        "1. 只允许修改残留片段本身及其紧邻的连接词，不得改写句子的其他部分；\n"
        "2. 不得改动任何数字；\n"
        "3. 修补后的译文不得再含有中文（数量单位「万/亿」除外）；\n"
        '4. 只返回 JSON：{"repaired": "<完整的修补后译文>"}，不要任何解释。'
    )
    system = _with_document_note(system, document_note)
    user = json.dumps(
        {
            "source": str(source_text or ""),
            "translation": str(target_text or ""),
            "residual_fragments": [str(t) for t in span_texts],
        },
        ensure_ascii=False,
    )
    return system, user


def build_feedback_note(span_texts) -> str:
    """结构化失败反馈，附在重译请求里（Word 的重试 prompt 与 Excel 共用这句话）。"""
    fragments = "、".join(f"«{str(t)}»" for t in span_texts)
    # 不写死「中文」：源语言是日文等时残留的也是原文片段（「不得出现任何中文字符」在中译日、
    # 外译中时根本做不到）
    return (
        f"上一稿译文残留了未翻译的原文片段：{fragments}。"
        "本稿必须把原文完整翻译成目标语言，不得保留这些未翻译的片段"
        "（数量单位「万/亿」除外），并保持所有数字与原文一致。"
    )


def build_feedback_retry_messages(
    source_text: str,
    span_texts,
    target_lang: str,
    *,
    base_prompt: str = "",
    document_note: str = "",
) -> tuple[str, str]:
    """构造带反馈的整句重译请求（Excel 传输用）。回复协议同外科修补。"""
    lang_name = get_target_lang_name(target_lang)
    feedback = build_feedback_note(span_texts)
    parts = []
    if str(base_prompt or "").strip():
        parts.append(str(base_prompt).strip())
    parts.append(
        f"请把用户给出的原文完整翻译为{lang_name}。\n"
        f"重要反馈：{feedback}\n"
        '只返回 JSON：{"repaired": "<译文>"}，不要任何解释。'
    )
    system = _with_document_note("\n\n".join(parts), document_note)
    return system, str(source_text or "")


def parse_repair_reply(raw: str) -> str | None:
    """解析修补/重译回复。协议外的回复一律返回 None（宁缺毋滥）。"""
    try:
        payload = json.loads(strip_markdown_json(str(raw or "")))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    repaired = payload.get("repaired")
    if not isinstance(repaired, str) or not repaired.strip():
        return None
    return repaired.strip()


def verify_feedback_retranslation(
    source_text: str,
    candidate: str,
    *,
    target_lang: str,
) -> tuple[bool, str]:
    """重译稿验收：非空、不是原文复读、无阻断级残留、源文数字一个不能丢。

    数字规则是包含而非相等：译文允许多出数字（「一、」译成「1.」、日期
    重排都会新增 token），但源文里的每个数字都必须原样出现——养护天数、
    坍落度被改写的重译稿绝不允许覆盖原译文。「原样」按数值算而不是按写法算
    （1500 与法语的 1 500、英语的 1,500 是同一个数），否则符合目标语书写
    习惯的正确重译稿会被这道闸门打回。汉字数字（三十天）不在此列，宁可
    放过也不为它做数值换算猜测。
    """
    candidate = str(candidate or "")
    if not candidate.strip():
        return False, "重译结果为空"
    if candidate.strip().lower() == str(source_text or "").strip().lower():
        return False, "重译结果与原文相同"
    leftover = classify_residual_spans(candidate, target_lang=target_lang)
    bad = [s for s in leftover if s.category != CATEGORY_QUANTITY_UNIT]
    if bad:
        return False, "重译后仍有未翻译的部分：" + "、".join(f"«{s.text}»" for s in bad)
    missing = missing_number_tokens(source_text, candidate)
    if missing:
        lost = "、".join(sorted(missing))
        return False, f"重译结果遗漏或修改了原文中的数字：{lost}"
    return True, ""


def repair_unit(
    source_text: str,
    target_text: str,
    *,
    target_lang: str,
    surgical_send=None,
    retranslate_send=None,
    document_note: str = "",
) -> RepairOutcome:
    """
    对一个残留单元跑完整修复阶梯。

    surgical_send(system, user) -> 原始回复 | None
    retranslate_send(system, user) -> 原始回复 | None
    回调返回 None 表示传输失败（引擎不支持 chat / 请求异常），按拒收处理。
    document_note 是「自动识别场景」写的文档说明，两种请求都带上（没有就不带）。
    """
    target = str(target_text or "")
    spans = classify_residual_spans(target, target_lang=target_lang)
    blocking = [s for s in spans if s.category != CATEGORY_QUANTITY_UNIT]
    if not blocking:
        return RepairOutcome(accepted=True, text=target)

    categories = {span.category for span in blocking}
    # 0 API 类别只在「整单元全是它们」时才短路：路由按片段分流（设计 §3），
    # 序号/日期残留与整句未译共存的单元必须还能走带反馈重译，否则挂着一个
    # 序号前缀就把 12 个字的漏译永远锁死在人工复核里。
    zero_api_categories = {CATEGORY_CN_DATE_UNIT, CATEGORY_NUMBERING_PREFIX}
    if categories <= zero_api_categories:
        reasons = []
        if CATEGORY_CN_DATE_UNIT in categories:
            reasons.append("数字加中文单位（如「2026年」）按规则不自动重译")
        if CATEGORY_NUMBERING_PREFIX in categories:
            reasons.append("无法确定编号的写法，不交由模型推测")
        return RepairOutcome(
            accepted=False, text=target, reject_reasons=tuple(reasons)
        )

    reasons: list[str] = []
    span_texts = [span.text for span in blocking]

    if categories == {CATEGORY_TERM_FRAGMENT} and surgical_send is not None:
        system, user = build_surgical_repair_messages(
            source_text, target, span_texts, target_lang, document_note=document_note
        )
        raw = surgical_send(system, user)
        candidate = parse_repair_reply(raw) if raw is not None else None
        if candidate is None:
            reasons.append("局部修正：模型未按要求的格式回复")
        else:
            ok, why = surgical_repair_ok(
                target,
                candidate,
                [(span.start, len(span.text)) for span in blocking],
                target_lang=target_lang,
            )
            if ok:
                return RepairOutcome(
                    accepted=True,
                    text=candidate,
                    method=METHOD_SURGICAL,
                    reject_reasons=tuple(reasons),
                )
            if not _CJK_TEXT_RE.search(str(why or "")):
                logger.debug(f"外科修补拒收原始理由：{why}")
                why = "修正结果未通过自动检查"
            reasons.append(f"局部修正未通过：{why}")

    if retranslate_send is not None:
        system, user = build_feedback_retry_messages(
            source_text, span_texts, target_lang, document_note=document_note
        )
        raw = retranslate_send(system, user)
        candidate = parse_repair_reply(raw) if raw is not None else None
        if candidate is None:
            reasons.append("整句重译：模型未按要求的格式回复")
        else:
            ok, why = verify_feedback_retranslation(
                source_text, candidate, target_lang=target_lang
            )
            if ok:
                return RepairOutcome(
                    accepted=True,
                    text=candidate,
                    method=METHOD_FEEDBACK_RETRANSLATION,
                    reject_reasons=tuple(reasons),
                )
            reasons.append(f"整句重译未通过：{why}")

    if not reasons:
        reasons.append("当前翻译连接不支持自动补译")
    return RepairOutcome(
        accepted=False, text=target, reject_reasons=tuple(reasons)
    )


# 修复阶梯批量护栏的默认值：单次任务最多修多少个单元（超出的直接待复核，
# 调用方必须把 over_cap_count 说出去，不许静默截断）；传输层连续失败多少
# 次后熔断（引擎已经不通，继续逐条硬撞只会拖长任务）。
DEFAULT_REPAIR_MAX_UNITS = 120
DEFAULT_REPAIR_BREAKER_THRESHOLD = 4

# 单元没有开跑的两种原因（run_repair_ladder 内部记账用）。
_STOPPED = object()
_BREAKER = object()


@dataclass
class RepairLadderResult:
    """一批残留单元跑完修复阶梯的汇总。remaining 保持原有单元对象。"""

    accepted: dict = field(default_factory=dict)  # source_text -> 验收通过的译文
    method_counts: dict = field(default_factory=dict)  # method -> 条数
    remaining: list = field(default_factory=list)  # 仍需人工复核的单元
    reject_reasons: dict = field(default_factory=dict)  # source_text -> tuple[str]
    over_cap_count: int = 0
    breaker_tripped: bool = False
    # remaining 里有几条是「停止时还没开跑」——调用方要把「停止没修」和
    # 「试过没修成」分开归因，光在调用结束后探停止标志会把边界算反：停止落在
    # 最后一个单元的请求进行中时，remaining 全是真拒收，标志却已置位。
    stopped_count: int = 0


@with_purpose("repair")
def run_repair_ladder(
    units,
    *,
    target_lang: str,
    send,
    convention: str = "",
    document_note: str = "",
    max_units: int = DEFAULT_REPAIR_MAX_UNITS,
    breaker_threshold: int = DEFAULT_REPAIR_BREAKER_THRESHOLD,
    should_stop=None,
    on_progress=None,
    max_workers: int = 1,
    api_scheduler=None,
) -> RepairLadderResult:
    """
    对一批残留单元（带 source_text / target_text 属性）跑修复阶梯，
    Word / Excel 主流程共用这一个入口，护栏只维护一处：

    - 上限：超过 max_units 的单元不发请求，直接进 remaining；
    - 熔断：send 连续 breaker_threshold 次拿不到回复（抛异常或返回
      None）就停止后续请求——引擎已经不通，逐条硬撞只会拖长任务；
      协议外回复不算传输失败（那是模型的问题，不是通道的问题）；
    - 停止：should_stop() 为真时还没开跑的单元原样进 remaining；
    - 并发：max_workers 个单元同时修（调用方传翻译的并发设置）；停止和
      熔断在每个单元开跑前检查，已经发出的请求照常收回；
    - 限流：给了 api_scheduler 时每个请求先占一个槽位。同一条连接上还有别的任务
      在翻正文时（「翻译」页一起开始的几类），修补请求不另算并发，总数仍封顶；
    - on_progress(done, total)：每修完一个单元回调一次（只数真正返回的），
      供界面报进度。

    结果里 accepted / remaining 的顺序与输入一致，和并发完成的先后无关。

    convention 为主流程投出的文档级序号惯例：验收通过的重译稿如果把
    「（三）」写成了另一族序号（如「3.」而全篇是「(III)」），在这里按
    惯例做确定性对齐——数值对不上或惯例未知则原样保留，不猜。

    document_note 为「自动识别场景」写的文档说明，每个修补请求都带上。
    """
    result = RepairLadderResult()
    queue = list(units)
    over_cap: list = []
    if max_units and len(queue) > max_units:
        over_cap = queue[max_units:]
        queue = queue[:max_units]
        result.over_cap_count = len(over_cap)

    lock = threading.Lock()
    consecutive_failures = 0
    done = 0
    # 每个单元的结局，按输入下标存：_STOPPED / _BREAKER / RepairOutcome。
    outcomes: list = [None] * len(queue)

    def scheduled_send(system: str, user: str):
        if api_scheduler is None:
            return send(system, user)
        weight = estimate_api_request_weight([user], system)
        with api_scheduler.slot(weight, category=API_REQUEST_CATEGORY_RECOVERY, should_stop=should_stop):
            return send(system, user)

    def guarded_send(system: str, user: str):
        nonlocal consecutive_failures
        try:
            reply = scheduled_send(system, user)
        except Exception as send_exc:
            logger.debug(f"残留修复请求失败：{send_exc!r}")
            with lock:
                consecutive_failures += 1
            return None
        with lock:
            if reply is None:
                consecutive_failures += 1
            else:
                consecutive_failures = 0
        return reply

    def repair_one(index: int, unit) -> None:
        nonlocal done
        if should_stop is not None and should_stop():
            outcomes[index] = _STOPPED
            return
        with lock:
            tripped = consecutive_failures >= breaker_threshold
        if tripped:
            outcomes[index] = _BREAKER
            return
        outcomes[index] = repair_unit(
            unit.source_text,
            unit.target_text,
            target_lang=target_lang,
            surgical_send=guarded_send,
            retranslate_send=guarded_send,
            document_note=document_note,
        )
        with lock:
            done += 1
            if on_progress is not None:
                on_progress(done, len(queue))

    workers = min(max(1, int(max_workers or 1)), len(queue))
    if workers <= 1:
        for index, unit in enumerate(queue):
            repair_one(index, unit)
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="repair") as executor:
            futures = [executor.submit(carry_meter(repair_one), index, unit) for index, unit in enumerate(queue)]
            for future in futures:
                future.result()

    for unit, outcome in zip(queue, outcomes):
        if outcome is _STOPPED:
            result.stopped_count += 1
            result.remaining.append(unit)
            continue
        if outcome is _BREAKER:
            result.breaker_tripped = True
            result.remaining.append(unit)
            continue
        if outcome.accepted and outcome.method:
            accepted_text = outcome.text
            if outcome.method == METHOD_FEEDBACK_RETRANSLATION and convention:
                aligned = align_enum_prefix_to_convention(
                    unit.source_text, accepted_text, convention=convention
                )
                if aligned is not None:
                    accepted_text = aligned
            result.accepted[unit.source_text] = accepted_text
            result.method_counts[outcome.method] = (
                result.method_counts.get(outcome.method, 0) + 1
            )
        else:
            result.remaining.append(unit)
            if outcome.reject_reasons:
                result.reject_reasons[unit.source_text] = outcome.reject_reasons
    result.remaining.extend(over_cap)
    return result
