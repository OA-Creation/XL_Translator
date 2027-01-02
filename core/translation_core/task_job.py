"""整个任务去重的走法里，一个任务在统一核心里的状态，和核心向执行器要的东西（工作包 5.2）。

按文件走的那份是 ``job.FileJob``：一个文件取文字、翻译、写回走完再下一个。Excel（5.3 起 Word）
先取全部文件的文字，相同内容整个任务只翻一次，再逐个写回。核心管中间这一段：分专门通道 →
记忆库 → 上下文 → 提示词 → 翻译前看全文 → 送模型 → 收下 → 修复 → 全文级 → 定稿检查 →
进记忆库 → 补段内格式标记。取文字和写回留在格式那边（细则 10.7）。

规则之间不直接互相调用，只通过这里的字段传递信息（细则 10.2）。
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from core.key_info_check import KeyInfoIssue
    from core.translation_review import AmountReview


class TaskScopeShell(Protocol):
    """核心向执行器要的东西。

    分三类：任务级的设置和日志；格式才知道的事（原文的先后和分块、每段原文属于哪个文件、
    格子出现几次）；还没搬进核心的几步（送模型、存记忆库、补标记，见 ``rules_task``）。
    """

    stop_event: threading.Event
    target_lang: str
    #: 设置里选的原文语言（自动识别时是识别后的结果）。
    source_lang: str
    #: 原文语言是「自动识别」。
    auto_source: bool
    #: 设置里的原文语言对；自动识别时是 None，按文件的预检结果查。
    lang_pair: str | None
    smart_mode: bool
    engine: Any
    settings: Any
    #: 界面上的标签（日志里写「Excel」）。
    label: str
    #: 格式的名字（``"excel"``、``"word"``）。只有登记在例外清单里的规则能按它挑（细则 10.6）。
    fmt: str

    def log(self, level: str, message: str) -> None: ...

    def status(self, text: str) -> None:
        """进度卡上方的一行状态（不带「状态：[阶段 2/N]」前缀，执行器自己加）。"""

    def mark(self, source: str, kind: str) -> None:
        """一条原文要在输出文件里标需复核（同一条多种原因时取最要紧的）。"""

    # ── 格式才知道的事 ──
    def labels(self, job: TaskJob) -> frozenset[str]:
        """这个任务的文字身上有哪些类型标签（``translator_adapter.labels``），本次工序单按它挑规则。"""
        ...

    def build_order(self, job: TaskJob) -> None:
        """S2 之后：原文的先后和分块（有序组批的先后表、上下文包的位置和表头）写到 ``job`` 上。"""

    def memory_pairs(self, job: TaskJob) -> dict[str, set[str]]:
        """S7：每段原文按哪些语言对查记忆库（自动识别时按各文件的预检结果）。"""
        ...

    def open_term_session(self, job: TaskJob) -> Any:
        """S7：建这个任务的记忆库会话（``core.term_session.TaskTermSession``）。"""

    def report_memory(self, job: TaskJob) -> None:
        """S7 之后：记忆库命中多少、要送模型多少，写日志、进度。"""

    # ── 还没搬进核心的几步 ──
    def translate(self, job: TaskJob) -> None:
        """S9：送模型。结果写进 ``job.api_translations``、``job.normal_api_translations``、``job.language_results``。"""

    def progress(self, stage: str, done: int, total: int) -> None:
        """这一段的进度（R6.2 补译是 ``"repair"``）。"""

    def repair_concurrency(self) -> int:
        """补译同时发几条（本地引擎交给引擎自己，给 1）。"""
        ...

    @property
    def scheduler(self) -> Any:
        """全局请求调度（补译和别的任务共用并发额度）。"""

    def amount_review(self) -> AmountReview:
        """核对带「万」「亿」的数用的模型（``core.translation_core.amounts``）。"""
        ...

    def report_residuals(self, job: TaskJob, outcome: Any) -> None:
        """R6.2 跑完的结果（``rules_task.ResidualRepairOutcome``）怎么写进需复核清单。"""

    def full_review(self, job: TaskJob) -> None:
        """R7.7：全文审校（工作包 4），采用的改动写回 ``job.translations``。"""

    def heading_style(self, job: TaskJob) -> str | None:
        """R7.5：标题写法归一，返回多数派写法。"""

    def typography(self, job: TaskJob) -> None:
        """Q7：排印规则（core.typography_step）。"""

    def record_key_info(self, job: TaskJob, found: Mapping[str, Sequence[KeyInfoIssue]]) -> None:
        """R5.12：核对出来对不上的（判断在核心）怎么写进需复核清单。"""

    def store_sentences(self, job: TaskJob) -> None:
        """R9.1：整句最终译文存进记忆库。"""

    def kept_out_of_memory(self) -> frozenset[str]:
        """已另有复核记录、不进记忆库的原文（R9.5 不交）。"""
        ...

    def term_pair_for_text(self, text: str) -> str | None:
        """这段原文存进记忆库时用哪个语言对（R9.6）。"""

    def occurrence_counts(self, job: TaskJob) -> dict[str, int]:
        """R9.5：每段要存的文字在文件里出现几次。"""
        ...

    def place_marks(self, job: TaskJob) -> None:
        """R2.2：段内格式标记没对上的，让模型只补标记。"""

    # ── Word 先有的几步（5.3 搬进来，实现还在执行器里；别的格式拉齐时要单独开关、尺子量过）──
    def unify_short_terms(self, job: TaskJob) -> None:
        """R7.2：同一句短文字在别的段落里译法不一的，按同一译法重译那几段。"""

    def review_title_terms(self, job: TaskJob) -> None:
        """R7.3：标题、页眉页脚里含同一个词的几句，请模型复查译法是否一致。"""

    def unify_page_numbers(self, job: TaskJob) -> None:
        """R7.4：页眉页脚里只差页码的几行，按第一页的写法统一。"""

    def realign_cell_lines(self, job: TaskJob) -> None:
        """R6.8：仅译文时，表格一格的译文行数和原文段数对不上的，单独重译、要求逐行对应。"""


@dataclass
class TaskJob:
    """一个任务：全部文件去重后的原文、拿回来的译文、需复核的标记。"""

    shell: TaskScopeShell
    #: 全部文件去重后的原文（格式取文字时收齐）。
    texts: set[str]
    #: 系统提示词（已带文档说明）；④ 位置的规则往后面接说明。
    prompt: str
    #: 文档说明（「自动识别场景」时通读写的）。
    profile: str = ""
    #: 原文 → 需复核的原因类型（写回时涂底色、进报告）。和执行器共用同一个字典。
    marks: dict[str, str] = field(default_factory=dict)
    #: 质量报告的条目。和执行器共用同一个列表。
    issues: list[dict] = field(default_factory=list)
    #: 译错语言、已重译成功的：R5.12 核对时写进需复核清单。
    language_retried: set[str] = field(default_factory=set)
    #: 接口持续限流时记下的那次错误（有就不再为修复、补标记发请求）。和执行器共用。
    rate_limited: list = field(default_factory=list)

    # ── 格式给的先后和分块 ──
    unit_order: Any = None
    context_pack: Any = None

    # ── 分流和记忆库 ──
    #: 按原文先后排好的全部原文。
    ordered: list[str] = field(default_factory=list)
    #: 普通批里的（不夹杂多种语言的）。
    normal: list[str] = field(default_factory=list)
    #: 走专门通道的（夹杂多种语言的）。
    mixed: list[str] = field(default_factory=list)
    #: 每段原文查记忆库用的语言对。
    memory_pairs: dict[str, set[str]] = field(default_factory=dict)
    term_session: Any = None
    #: 记忆库整段命中的：原文 → 译文。
    hits: dict[str, str] = field(default_factory=dict)
    #: 普通批里记忆库没命中、交给模型的。
    misses: list[str] = field(default_factory=list)
    tm_hit_count: int = 0
    api_call_count: int = 0

    #: 上次没做完、这次接着翻时直接用的定稿：原文 → 译文（续译，内部开关 resume_ledger）。
    resumed: dict[str, str] = field(default_factory=dict)
    #: 送模型前给引擎包的一层（续译时记下回答、交回上次的回答）；不续译时原样交回。
    wrap_engine: Any = None

    # ── 模型 ──
    #: 模型给的全部译文（含夹杂多种语言的那一路）。
    api_translations: dict[str, str] = field(default_factory=dict)
    #: 普通批的模型译文（存记忆库按这一份挑）。
    normal_api_translations: dict[str, str] = field(default_factory=dict)
    #: 模型报的每段原文语言（存记忆库按它选语言对，R9.6）。
    language_results: dict = field(default_factory=dict)

    # ── 定稿 ──
    #: 原文 → 最终译文（记忆库命中优先）。写回用的就是这一份。
    translations: dict[str, str] = field(default_factory=dict)
    #: 残留体检的结果（存记忆库时按它统一序号写法）。
    residual: Any = None
    #: 章节标题的多数派写法（存记忆库时按它统一）。
    heading_majority: str | None = None

    def engine_for_model(self, engine: Any) -> Any:
        """执行器送模型前调一下：续译时包上记录那一层，平时原样交回。"""
        return self.wrap_engine(engine) if self.wrap_engine is not None else engine

    def term_pair_for_text(self, text: str) -> str | None:
        """这段原文存进记忆库时用哪个语言对（R9.6）：只有一个候选就用它，否则按模型报的原文语言。"""
        pairs = self.memory_pairs.get(text) or set()
        if len(pairs) == 1:
            return next(iter(pairs))
        item = self.language_results.get(text)
        reported = str(getattr(item, "source_lang", "") or "")
        if item is not None and getattr(item, "tm_eligible", False) and reported:
            return f"{reported}-{self.shell.target_lang}"
        return self.shell.lang_pair or None
