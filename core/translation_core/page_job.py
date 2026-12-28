"""每页去重的走法里，一页在统一核心里的状态（工作包 5.4，PDF 原位替换）。

格式那边（``core.pdf_vector``）先把这一页的文字行读出来、逐行定下翻不翻（OCR 认得准不准、编号代码
留不留、固定术语），把写法只差大小写和空格的几行并成一条（``model_input``），再交给核心。核心管
中间这一段：提示词 → 文档说明 → 相邻文字 → 记忆库 → 送模型 → 收下 → 修复 → 进记忆库。结果直接
写在每一行上（``decision``、``translation``……），格式按它写回。

规则之间不直接互相调用，只通过这里的字段传递信息（细则 10.2）。这一页格式专属的判断（提示词、文字怎么
规整、译文算不算原样退回……）由格式放进 ``fmt``（:class:`PageFormat`），核心不 import 格式模块。
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


# 仅在单次补译期间关闭服务层复查与重发，保留原有回调的停止信号和计数。
single_attempt: ContextVar[bool] = ContextVar("single_attempt", default=False)

# 只有真正送出的文字才参与定词。回调在续译过滤之后、翻译分批之前拿到停止信号。
# 旧翻译钩子的参数保持原样；并发页面各自绑定，在翻译返回时还原。
PreparePageTerms = Callable[..., None]
prepare_page_terms: ContextVar[PreparePageTerms | None] = ContextVar("prepare_page_terms", default=None)


@dataclass(frozen=True)
class PageFormat:
    """格式交给核心的这一页专属判断（PDF 原位替换：``core.pdf_vector.classify.page_format``）。"""

    #: 基本提示词，已填好原文、目标语言。
    prompt: str
    #: 原文语言有名字（请求里带上 ``source_lang``）。
    named_source: bool
    #: 比对、检查用的规整写法（全角半角归一）。
    norm_text: Callable[[str], str]
    #: 写到页上的写法（只收拾控制字符和空格）。
    clean_text: Callable[[str], str]
    #: 文字里的数字（``numbers(text, dates=True)``）。
    numbers: Callable[..., list[str]]
    #: 收下时这条译文的问题：``retained_by_model`` / ``residual_source`` / 空串。
    translation_problem: Callable[[str, str], str]
    #: 送模型时这一页在公共规则之外多查的几条（交给模型复查），通过时为空串。
    page_rule_problem: Callable[[str, str], str]
    #: 没拿到、原样还回的要不要再问一次。
    needs_another_try: Callable[[str, str | None], bool]
    #: 短文字在页面上和相邻文字连起来的样子（P3.1）。
    neighbour_block: Callable[[list[dict], list[dict]], str]
    #: 请求失败时写进运行日志的那句话。
    error_reason: Callable[[BaseException], str]
    #: 仅供译文复查的几何邻文，不附到首轮翻译提示词。
    review_contexts: Callable[[list[dict], list[dict]], dict[str, str]] | None = None
    #: 没通过检查时照原文留着、不列复核的文字（只有字母的短代号，以前根本不送模型）。
    keeps_unconfirmed: Callable[[str], bool] = lambda _text: False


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
    #: 数字按字面对不上时再问一次：(原文, 译文) 的数是不是逐个相等、只是写法不同。None 时只按字面。
    same_numbers: Callable[[str, str], bool] | None = None

    # ── 提示词 ──
    prompt: str = ""
    #: 文档说明。
    scene: str = ""

    # ── 记忆库 ──
    session: Any = None
    prepare_terms: PreparePageTerms | None = None
    #: 记忆库整段命中的：去重后的原文 → 译文。
    from_memory: dict[str, str] = field(default_factory=dict)

    # ── 送模型 ──
    #: 去重后的原文 → 译文（模型的，加上记忆库的）。
    res: dict[str, str] = field(default_factory=dict)
    #: 原样还回、再问了一次的条数。
    retried: int = 0
    resent_inputs: set[str] = field(default_factory=set)
    # 同一输入也可能有不可信的识别行。只允许选定行提供定稿，None 表示整组不复用。
    language_finals: dict[str, dict | None] = field(default_factory=dict)
    #: 请求失败等写进运行日志的话。
    errors: list[str] = field(default_factory=list)
    #: 规则没过、模型复查判意思一致的 → 理由。
    review_context_map: dict[str, str] = field(default_factory=dict)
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

    #: 格式交来的这一页专属判断。
    fmt: PageFormat = field(kw_only=True)


def trusted_native(row: dict) -> bool:
    """这一行取自看得见的文字层，读法没有疑问。"""
    return row.get("origin") == "native" and not any(row.get(key) for key in (
        "invisible_text", "model_read_unsure", "unsure_numeric", "ocr_vision_digit_conflict",
        "ocr_text_original",
    ))
