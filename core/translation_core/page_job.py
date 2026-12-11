"""每页去重的走法里，一页在统一核心里的状态（工作包 5.4，PDF 原位替换）。

格式那边（``core.pdf_vector``）先把这一页的文字行读出来、逐行定下翻不翻（OCR 认得准不准、编号代码
留不留、固定术语），把写法只差大小写和空格的几行并成一条（``model_input``），再交给核心。核心管
中间这一段：提示词 → 文档说明 → 相邻文字 → 记忆库 → 送模型 → 收下 → 修复 → 进记忆库。结果直接
写在每一行上（``decision``、``translation``……），格式按它写回。

规则之间不直接互相调用，只通过这里的字段传递信息（细则 10.2）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class PageJob:
    """一页：要送模型的行、送模型的钩子、拿回来的译文和复查结果。"""

    #: 这一页的全部文字行（格式读出来的，带位置、OCR 分数等）。
    rows: list[dict]
    #: 其中要送模型的行（``decision == "translate"``，已带 ``model_input``）。
    to_model: list[dict]
    #: 应用的文字翻译钩子（``api.surfaces.pdf._inplace_hooks``）；没有时不送模型。
    translate: Callable[..., Any] | None
    #: 「自动识别场景」时写文档说明的钩子。
    profile_fn: Callable[[list[str]], str] | None
    source_lang: str
    target_lang: str
    #: 记忆库（``core.term_session.DocumentTermMemory``），没有时为 None。
    memory: Any = None
    memory_file: Any = None
    memory_location: str = ""
    log: Callable[[str, str], None] | None = None

    # ── 提示词 ──
    prompt: str = ""
    #: 文档说明。
    scene: str = ""

    # ── 记忆库 ──
    session: Any = None
    #: 记忆库整段命中的：去重后的原文 → 译文。
    from_memory: dict[str, str] = field(default_factory=dict)

    # ── 送模型 ──
    #: 去重后的原文 → 译文（模型的，加上记忆库的）。
    res: dict[str, str] = field(default_factory=dict)
    #: 原样还回、再问了一次的条数。
    retried: int = 0
    #: 请求失败等写进运行日志的话。
    errors: list[str] = field(default_factory=list)
    #: 规则没过、模型复查判意思一致的 → 理由。
    review_accepted: dict[str, str] = field(default_factory=dict)
    #: 规则没过、复查也没确认的 → 原因。
    review_rejected: dict[str, str] = field(default_factory=dict)
    #: 复查几轮仍没通过、写入最后一版译文的 → 复查意见。
    review_drafts: dict[str, str] = field(default_factory=dict)

    # ── 续译记账（core.translation_core.resume_ledger） ──
    #: 这次任务写入的断点账本（LedgerWriter）；None 时不记。
    resume_writer: Any = None
    #: 上一次中断任务读回的断点账本（Replay）；None 时不读。
    resume_replay: Any = None
    #: 记入账本的文件标识（默认取 memory_file）。
    resume_file: str = ""
    #: 本次由断点定稿直接复用的原文集合（不发请求、不重跑排印）。
    from_resume: set[str] = field(default_factory=set)
    #: 本页对应的设置指纹（不含模型名，支持换模型续译）。
    resume_fp: str = ""
    #: 可选强模型最后一轮重译器（core.strong_retry.StrongRetry）。
    strong_retry: Any = None
