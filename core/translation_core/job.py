"""一个文件在统一核心里的全部状态，和核心向执行器要的东西。

规则之间不直接互相调用，只通过这里的字段传递信息（细则 10.2）。译文、来源、复核原因都按
「送去翻译的文字」记（去重后的原文那张表）；``units`` 是「每处出现」那张表。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from core.word_inline_marks import InlineMarkEngine
from translator_adapter import TextUnit


class TaskShell(Protocol):
    """核心向执行器要的东西：任务级的设置、日志、进度、计数、需复核清单。

    执行器负责整个任务（文件循环、暂停、结束消息、需复核清单文件），核心只管一个文件。
    """

    service: Any
    host: Any
    term_memory: Any
    target_lang: str
    source_lang: str
    mode: str
    options: dict[str, Any]
    stop_event: threading.Event
    label: str
    #: 文件名 → 预检出的原文语言。
    languages: dict[str, list[str]]

    def log(self, level: str, message: str) -> None: ...

    def progress(self, index: int, fraction: float, stage: str, activity: str) -> None: ...

    def file_progress(self, path: Path, status: str, phase: str, **extra: Any) -> None: ...

    def wait_if_paused(self) -> None: ...

    def add_api_calls(self, count: int) -> None: ...

    def count_request(self, event: Any) -> None: ...

    def add_tm_hits(self, count: int) -> None: ...

    def add_review(self, path: Path, where: str, source: str, reason: str, *, kept_source: bool) -> None: ...

    def add_review_note(self, path: Path, where: str, source: str, reason: str, *, kept_source: bool) -> None: ...

    def add_review_accepted(self, path: Path, where: str, source: str, reason: str) -> None: ...

    def forget_review(self, path: Path) -> None: ...

    def translation_metadata(self, path: Path) -> dict[str, Any]: ...


@dataclass
class FileJob:
    """一个文件：取出的单元、送去翻译的文字、拿回来的译文和复核原因。"""

    shell: TaskShell
    index: int
    item: Any
    path: Path
    units: list[TextUnit]

    # ── 送出前（每处出现） ──
    #: 单元 id → 送去翻译的文字（受保护片段已换成标记）；不在这里的单元原样写回。
    sent: dict[str, str] = field(default_factory=dict)
    #: 单元 id → 第 i 个标记对应的原片段。
    masks: dict[str, list[str]] = field(default_factory=dict)
    #: 单元 id → 带段内格式标记、送去翻译的原文（受保护片段同样换成了 ``⟦i⟧``）。
    marked: dict[str, str] = field(default_factory=dict)
    #: 送去翻译的纯文本 → 带标记的版本；同一句话格式不同时取第一个。
    mark_sources: dict[str, str] = field(default_factory=dict)
    #: 单元 id → 不送翻译的原因（locked / literal / no_text），原样写回。
    skipped: dict[str, str] = field(default_factory=dict)

    # ── 翻译（去重后的原文） ──
    #: 去重后要翻的原文，按文件里的先后。
    texts: list[str] = field(default_factory=list)
    #: 走专门通道的（仅译文时夹杂多种语言的）。
    mixed: list[str] = field(default_factory=list)
    #: 普通批里、记忆库没命中、交给模型的。
    remaining: list[str] = field(default_factory=list)
    lang_pairs: list[str] | None = None
    profile: str = ""
    session: Any = None
    prompt: str = ""
    #: 复查时每条原文带的前后文（R3.2）。
    review_contexts: Any = None
    #: 文件流程的同块上下文包（R3.6），没有可靠块元数据时为空。
    context_pack: Any = None
    #: 模型这一轮交回、还没收下的：原文 → 译文。
    received: dict[str, str] = field(default_factory=dict)
    #: 复查后采用的（收下时不再看是否原样还回）。
    accepted: dict[str, str] = field(default_factory=dict)
    #: 模型原样还回了要翻的原文的。
    echoed: set[str] = field(default_factory=set)

    #: → 译文（定稿，不带格式标记）。
    translations: dict[str, str] = field(default_factory=dict)
    #: → 来源：memory / model / task（前面文件的定稿）/ resume（上次的定稿）。
    origins: dict[str, str] = field(default_factory=dict)
    #: → 复核原因（有译文的保留译文，没有的保留原文）。
    reasons: dict[str, str] = field(default_factory=dict)
    #: 停止时还没翻的。
    unfinished: set[str] = field(default_factory=set)
    #: 规则没过、模型复查判意思一致而采用的 → 模型的理由（不标复核，不存记忆库）。
    review_accepted: dict[str, str] = field(default_factory=dict)
    #: 复查几轮仍没通过、写入最后一版译文的 → 复查意见（标需复核，不存记忆库）。
    review_drafts: dict[str, str] = field(default_factory=dict)
    #: 错语重译没通过的：段内格式只用模型带回的标记，不再请模型补。
    local_marks_only: set[str] = field(default_factory=set)
    #: 译错语言、已重译成功的：定稿检查时标需复核（之前先让全文审校照常看它们）。
    language_retried: set[str] = field(default_factory=set)
    #: 包了段内格式标记的引擎（这个文件有带标记的单元时）。
    mark_engine: InlineMarkEngine | None = None
    #: 残留体检投出的序号写法（存记忆库时按它统一）。
    convention: str = ""
    #: 续译记录用的设置指纹（``resume_ledger.fingerprint``），用到时才算。
    resume_fp: str = ""

    # ── 写回前后（每处出现） ──
    written: list[Any] = field(default_factory=list)
    output: Any = None
    #: 写出后各位置加的需复核条数。
    extra_review_count: int = 0

    @property
    def name(self) -> str:
        return self.path.name

    def add_reason(self, text: str, note: str) -> None:
        """在已有原因后面接一条（「；」分开），没有就新记。"""
        reasons = self.reasons
        reasons[text] = f"{reasons[text]}；{note}" if text in reasons else note
