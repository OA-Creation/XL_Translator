"""每张图纸去重的走法里，一张图纸在统一核心里的状态（工作包 5.5，CAD）。

格式那边（``core.cad_translation``）先把图纸读出来、取出文字、逐条定下翻不翻（编号轴号、纯数字、
已是目标语言、锁定的图块图层），把要送模型的文字去重成 ``texts``，再交给核心。核心管中间这一段：
文档说明 → 记忆库 → 术语表 → 上下文 → 送模型 → 收下 → 修复 → 定稿检查 → 进记忆库。结果写在这里的
字段上（``translations``、``invalid_reasons``……），格式按它写回图纸、出译文对照表。

送模型、写日志、停止和暂停这些跟着图纸任务走的事，仍由图纸的执行器（``CadTranslationPipeline``，
这里叫 ``shell``）来做；规则只通过这里的字段传递信息（细则 10.2）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class DrawingJob:
    """一张图纸：要送模型的文字、拿回来的译文、各道检查的结果。"""

    #: 图纸的执行器（``core.cad_translation.CadTranslationPipeline``）：送模型、写日志、停止。
    shell: Any
    source: Path
    #: ``CadPipelineOptions``。
    options: Any
    #: 图纸的全部 DXF 记录（只读：通读图纸时取短词连读）。
    records: list
    #: 图纸里的全部文字（``CadTextUnit``），通读图纸用。
    units: list
    #: 要翻的文字（``CadTextUnit``），数每段文字出现几次用。
    candidates: list
    #: 去重后要翻的文字。
    texts: list[str]
    #: 程序拿不准语种、要请模型确认的。
    uncertain_texts: set[str]
    #: 用户的术语表（CAD 才有术语表文件）。
    glossary: dict[str, str]
    #: ``CadTranslationStats``，各道工序在上面计数。
    stats: Any
    timings: dict[str, float]
    started_at: float

    # ── ① 翻不翻：已有译文第 2 层模型核对（R1.16） ──
    #: 规则层拿不准、交由统一核心问模型的原文/候选译文对（``core.translation_core.pair_check.PairCheck``）。
    pair_checks: list[Any] = field(default_factory=list)
    #: 核心核对结果（``PairCheckResult``）；没问模型或没有可用模型时为 ``None``。
    pair_check_result: Any = None

    # ── 记忆库、术语表、续译账本 ──
    memory_hits: dict[str, str] = field(default_factory=dict)
    glossary_hits: dict[str, str] = field(default_factory=dict)
    #: 上次未完成任务留下的定稿译文：原文 → 译文（续译账本 resume_ledger）。
    resumed: dict[str, str] = field(default_factory=dict)
    #: 续译账本用的设置指纹（不含模型名，换模型续译照常命中）。
    resume_fp: str = ""
    #: 走完翻译这一段的检查、不用复核的：原文 →（译文, 固定译法签名）。
    finals: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: 图纸里的原文 → 送去翻的那句（汉字间空格去掉了的，开关 cad_cjk_spaces）；没变的不在里面。
    text_keys: dict[str, str] = field(default_factory=dict)

    # ── 结果 ──
    #: 原文 → 写进图纸的译文。
    translations: dict[str, str] = field(default_factory=dict)
    #: 没拿到可用译文的 → 原因（译文对照表「未译出」那一栏）。
    invalid_reasons: dict[str, str] = field(default_factory=dict)
    #: 模型确认已是目标语言、保留原文的。
    kept_texts: set[str] = field(default_factory=set)
    #: 规则没过、模型复查判意思一致而采用的 → 理由。
    review_accepted: dict[str, str] = field(default_factory=dict)
    #: 复查几轮仍没通过、写入最后一版译文的 → 复查意见。
    review_drafts: dict[str, str] = field(default_factory=dict)
    #: 数字和原文对不上、照样写进图纸的原文（``quality_review`` 里标需复核，列出两边的数）。
    number_review: set[str] = field(default_factory=set)
    #: 补齐的质量工序（残留、关键信息）要标需复核的 → (kind, 原因)。
    quality_review: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: 带「万」「亿」的数，模型核对过是对的（R6.14）：定稿检查不再拿这几个数当条款号。
    amounts_right: set[str] = field(default_factory=set)
    #: 没采用「始终采用」词条设定译法的 → 说明。
    term_review: dict[str, str] = field(default_factory=dict)

    # ── 送模型 ──
    #: 记忆库、术语表之后还没有译文的。
    remaining: list[str] = field(default_factory=list)
    #: 走普通翻译的、请模型确认语种的。
    plain: list[str] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)
    #: 普通翻译交回的原样结果（带复查结果的 ``TranslationResults``）。
    raw_results: Any = None
    #: 译前冻结后的控制码映射：{原文本: FrozenCadText} 与 {脱壳文本: [原文本...]}。
    frozen_plain: dict[str, Any] = field(default_factory=dict)
    masked_to_originals: dict[str, list[str]] = field(default_factory=dict)
    #: 送给模型的条数、模型翻译总用时。
    sent: int = 0
    translate_seconds: float = 0.0

    # ── 修复、定稿检查用的范围（修复前定下，几道工序用同一份） ──
    #: 这次模型译的（不含写最后一版的）：残留补译、排印只动这些。
    model_texts: list[str] = field(default_factory=list)
    #: 关键信息核对查的（不含术语表给的）。
    checked_texts: list[str] = field(default_factory=list)
