"""规则登记表：统一核心里每一道规则的户口（细则 10.1、10.2、10.6）。

一张从上到下明写的表，顺序一眼看得见，不做运行时找文件、动态加载。每条写明：

- 编号（对应 ``docs/UNIFIED_CORE_STEP_INVENTORY_2026-12-02.md`` 的工序编号）、名字、一句话说明；
- 接在主流程的哪个位置（位置属于哪个接入点见 ``hooks.POSITION_HOOK``），同一位置按表里的先后跑；
- 适用条件：只用文字身上的约束和标签、语言方向、输出方式、场景、内部开关来写，**不写文件类型的名字**。
  确实只对某一种格式成立的，写进 :data:`FORMAT_EXCEPTIONS` 并写明原因（契约测试盯着）；
- 来历、默认开还是关（看内部开关）、覆盖它的测试。

开工时核心看完这个文件的全部翻译单元，把条件满足的规则按登记的顺序列出来，就是「本次工序单」
（:func:`step_sheet`）。条件不满足的规则在这次任务里不存在。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from core.internal_switches import (
    CAD_DETERMINISTIC_QA,
    CAD_LAYOUT_UNITS,
    CAD_TARGET_LANGUAGE_CHECK,
    FILE_CONTEXT_PACK,
    FILE_TARGET_LANGUAGE_CHECK,
    PAGE_DOCUMENT_TERMS,
    PAGE_KEY_INFO,
    PAGE_TARGET_LANGUAGE_CHECK,
    TASK_TARGET_LANGUAGE_CHECK,
    is_enabled,
)
from core.translation_core import rules_drawing as D
from core.translation_core import rules_page as P
from core.translation_core import rules_task as K
from core.translation_core import rules_text as T
from core.translation_core import rules_units as U
from core.translation_core.hooks import (
    POSITION_HOOK,
    SCOPE_POSITION_ORDER,
    DedupScope,
    Hook,
    Position,
)
from core.typography_rules import pack_for
from translator_adapter import MODE_TRANSLATION_ONLY, TextUnit
from translator_adapter.labels import HEADER_FOOTER, TABLE_CELL, normalize_label

#: 约束的名字（细则 10.7：约束由格式声明、由核心执行）。
CONSTRAINT_LOCKED = "locked"
CONSTRAINT_PROTECTED = "protected"
CONSTRAINT_MARKED = "marked"


@dataclass(frozen=True)
class TaskFacts:
    """核心看完一个文件的翻译单元后知道的事：条件只能用这些写。"""

    target_lang: str
    source_lang: str
    mode: str
    smart: bool
    labels: frozenset[str] = frozenset()
    constraints: frozenset[str] = frozenset()
    #: 格式的名字（``"excel"``、``"word"``）。条件里只有登记在 :data:`FORMAT_EXCEPTIONS` 的规则能用它。
    fmt: str = ""

    @classmethod
    def of(cls, units: Iterable[TextUnit], *, target_lang: str, source_lang: str, mode: str, smart: bool) -> TaskFacts:
        labels: set[str] = set()
        constraints: set[str] = set()
        for unit in units:
            labels.add(normalize_label(unit.kind))
            if unit.locked:
                constraints.add(CONSTRAINT_LOCKED)
            if unit.protected:
                constraints.add(CONSTRAINT_PROTECTED)
            if unit.marked:
                constraints.add(CONSTRAINT_MARKED)
        return cls(target_lang, source_lang, mode, smart, frozenset(labels), frozenset(constraints))


@dataclass(frozen=True)
class When:
    """适用条件。空着的项不限制；几项都写了要同时满足。"""

    #: 内部开关开着才用。
    switch: str | None = None
    #: 只在这几种输出方式下用。
    modes: frozenset[str] | None = None
    #: 文件里有带这几种约束之一的单元才用。
    constraints: frozenset[str] = frozenset()
    #: 文件里有这几种标签之一的单元才用。
    labels: frozenset[str] = frozenset()
    #: 语言方向：目标语言满足这一条才用。
    target: Callable[[str], bool] | None = None
    #: 只对这几种格式用。只许登记在 FORMAT_EXCEPTIONS 里的规则写。
    formats: frozenset[str] = frozenset()
    #: 只在「自动识别场景」开着（True）或关着（False）时用；None 不限制。
    smart: bool | None = None

    def holds(self, facts: TaskFacts) -> bool:
        if self.switch and not is_enabled(self.switch):
            return False
        if self.modes is not None and facts.mode not in self.modes:
            return False
        if self.constraints and not (self.constraints & facts.constraints):
            return False
        if self.labels and not (self.labels & facts.labels):
            return False
        if self.target is not None and not self.target(facts.target_lang):
            return False
        if self.formats and facts.fmt not in self.formats:
            return False
        return self.smart is None or facts.smart is self.smart


@dataclass(frozen=True)
class Rule:
    id: str
    name: str
    summary: str
    position: Position
    run: Callable[..., Any]
    when: When = field(default_factory=When)
    origin: str = ""
    tests: tuple[str, ...] = ()
    #: 登记在哪种走法里（``hooks.DedupScope``）。同一道工序两种走法各有一份实现时登记两行，
    #: 编号相同；等两份实现合成一份（5.3 Word 接入后逐条看）就并成一行。
    scope: DedupScope = DedupScope.FILE

    @property
    def hook(self) -> Hook:
        return POSITION_HOOK[self.position]


def _has_typography_pack(target_lang: str) -> bool:
    return pack_for(target_lang) is not None


_ALWAYS = When()

#: 只在例外清单里用（:data:`FORMAT_EXCEPTIONS`）。
_EXCEL = frozenset({"excel"})
_WORD = frozenset({"word"})
#: 图纸双语输出方式（``CadPipelineOptions.display_mode``）。
_CAD_BILINGUAL_MODES = frozenset({"source_first", "translation_first"})

#: 登记表。同一位置内按这里的先后跑；位置之间按主流程（``hooks.POSITION_ORDER``）。
REGISTRY: tuple[Rule, ...] = (
    # ── ① 每条单元：翻不翻 ──
    Rule(
        "R1.14", "locked_or_empty", "格式标为锁定的、没有文字的，原样写回",
        Position.UNIT_SELECT, U.skip_locked_or_empty,
        origin="2026-08-13 扩展格式起就有（代码块、HTML、链接定义、表格分隔行）",
        tests=("test_adapter_runner",),
    ),
    Rule(
        "R1.1", "skip_literals", "单独成段的型号代码、标准号、网址路径原样写回，不送翻译",
        Position.UNIT_SELECT, T.skip_literal,
        origin="反馈 #28、FB-20261013-UVW95F；扩展格式 2026-12-02 拉齐（PR #423）",
        tests=("test_aligned_quality_steps",),
    ),
    Rule(
        "R1.2", "skip_target_language", "已经是目标语言的段落原样写回，不送翻译（拿不准的照常翻）",
        Position.UNIT_SELECT, T.skip_target_language,
        origin="Excel、Word、CAD 早就有各自的一份；按文件的走法 2026-12-05 整体审查第 15 条③",
        tests=("test_skip_target_language",),
    ),
    # ── ② 每条单元：送出前 ──
    Rule(
        "R2.3", "mask_protected", "受保护片段（行内代码、链接地址、字幕标签）换成 ⟦n⟧ 再发出",
        Position.UNIT_MASK, U.mask_unit,
        origin="2026-10-14 #115", tests=("test_adapter_runner",),
    ),
    Rule(
        "R2.1", "inline_marks", "段内格式（加粗、链接等）用 <gN> 标记随原文发出",
        Position.UNIT_MASK, U.mark_unit, When(constraints=frozenset({CONSTRAINT_MARKED})),
        origin="2026-10-13 #70；反馈 #19", tests=("test_adapter_runner_marks",),
    ),
    # ── ① 去重后的原文：走不走专门通道 ──
    Rule(
        "R1.4", "mixed_language", "仅译文时，原文中文里已夹着外文的内容单独翻、不用记忆库（含 R6.6、R6.7）",
        Position.TEXT_ROUTE, T.route_mixed, When(modes=frozenset({MODE_TRANSLATION_ONLY})),
        origin="2026-05-31；FB-20261013-UVW95F", tests=("test_translation_only_mixed", "test_adapter_runner_marks"),
    ),
    # ── ③ 上下文 ──
    Rule(
        "R3.2", "review_neighbours", "复查时带前后各 3 条原文",
        Position.CONTEXT, T.review_neighbours,
        origin="反馈 #28；扩展格式 2026-12-02 拉齐（PR #423）", tests=("test_aligned_quality_steps",),
    ),
    Rule(
        "R3.6", "file_context_pack", "文件流程附同一块的可靠邻文和记忆库命中译法",
        Position.CONTEXT, T.file_context_pack, When(switch=FILE_CONTEXT_PACK),
        origin="流程通用化 11；复用 ContextPack，保持原有组批（2026-12-21）",
        tests=("test_file_context_pack",),
    ),
    # ── ④ 提示词 ──
    Rule(
        "R4.5", "marks_engine", "有段内格式时，换成带标记发出、收回的引擎（标记摆放要求随它附上）",
        Position.PROMPT, U.wrap_marks_engine, When(constraints=frozenset({CONSTRAINT_MARKED})),
        origin="2026-10-13 #70", tests=("test_adapter_runner_marks",),
    ),
    Rule(
        "R4.4", "protect_hint", "受保护标记 ⟦n⟧ 要原样保留的说明",
        Position.PROMPT, U.protect_hint, When(constraints=frozenset({CONSTRAINT_PROTECTED})),
        origin="2026-10-14 #115", tests=("test_adapter_runner",),
    ),
    # ── ⑦ 翻译前看全文 ──
    Rule(
        # 按文件走的主流程不访问「翻译前看全文」这个位置：定统一译法的工具由执行器在开记忆库会话时交给它
        # （adapter_runner._term_picker_option 按这一条的条件决定给不给），每个文件读完就在会话里定词。
        # 登记在这里是为了让设置「翻译流程」表、工序清单看得见它（2026-12-05，第 12 条）。
        "R7.1", "document_terms", "「自动识别场景」时，每个文件里反复出现的词先请模型定统一译法，随批附上",
        Position.PREPARE, T.document_terms_in_memory_session, When(smart=True),
        origin="扩展格式 2026-12-02 拉齐（PR #423）", tests=("test_aligned_quality_steps",),
    ),
    # ── ⑤ 收下模型译文前 ──
    Rule(
        "R5.8", "reject_echoes", "模型原样还回要翻的原文：不算译文、保留原文、需复核",
        Position.RECEIVE, T.reject_echoes,
        origin="2026-10-14 #127", tests=("test_adapter_runner",),
    ),
    # ── ⑥ 修复（改写译文的都在这里） ──
    Rule(
        "R6.2", "residual_repair", "残留体检和修复阶梯：序号前缀直接改，其余带着残留片段请模型补译",
        Position.FIX, T.repair_residuals,
        origin="2026-08-14；扩展格式 2026-12-02 拉齐（PR #423）",
        tests=("test_aligned_quality_steps", "test_residual_repair"),
    ),
    Rule(
        "R6.11", "retry_wrong_language", "模型译错语种的自然句重译一次并标复核，未通过检查则保留原译文",
        Position.FIX, T.retry_wrong_language, When(switch=FILE_TARGET_LANGUAGE_CHECK),
        origin="流程通用化 08", tests=("test_flow_target_language",),
    ),
    Rule(
        "Q7", "typography", "按目标语言把标点和空格归一（法文问号前的空格、中文里的半角标点……），不调模型",
        Position.FIX, T.typography, When(target=_has_typography_pack),
        origin="细则第十一节 Q7（PR #431），2026-12-03 登记成核心里第一条语言方向规则；同日尺子量过，默认开",
        tests=("test_typography_rules", "test_translation_core"),
    ),
    # ── ⑦ 全文级 ──
    Rule(
        "R7.7", "full_review", "全文审校：按窗口（同一张幻灯片、同一节）通读成句的译文，只改窗口里看得出的问题，"
        "改动过了把关才采用（采用的改动再过一遍排印规则）",
        Position.WHOLE, T.full_review,
        origin="工作包 4（PR #441）；按文件的走法 2026-12-05 整体审查第 6 条",
        tests=("test_full_review_by_file",),
    ),
    # ── ⑤ 定稿后的检查（必须在所有改写之后） ──
    Rule(
        "R5.11", "terms_not_applied", "「始终采用」的词条重译后仍没采用：保留译文、需复核",
        Position.FINAL_CHECK, T.terms_not_applied,
        origin="2026-10-13 #67", tests=("test_adapter_runner",),
    ),
    Rule(
        "R5.12", "key_info", "证件号、日期、人名与原文对不上：保留译文、需复核",
        Position.FINAL_CHECK, T.key_info,
        origin="2026-10-18 #172", tests=("test_key_info_check",),
    ),
    # ── ⑨ 进不进记忆库 ──
    Rule(
        "R9.3", "close_memory_session", "收尾记忆库会话：自动存短词（R9.5），复查后采用、写最后一版的不当标准译法",
        Position.MEMORY, T.close_memory_session,
        origin="2026-10-13 #67", tests=("test_adapter_runner",),
    ),
    Rule(
        "R9.1", "store_sentences", "整句最终译文存进记忆库（入库口照样拦带残留的，R9.2）",
        Position.MEMORY, T.store_sentences,
        origin="扩展格式 2026-12-02 拉齐（PR #423）", tests=("test_aligned_quality_steps",),
    ),
    # ── ② 每条单元：换回 ──
    Rule(
        "R2.3/R5.10", "restore_protected", "⟦n⟧ 换回原片段；没原样回来的保留原文、需复核",
        Position.UNIT_RESTORE, U.restore_protected,
        origin="2026-10-14 #115", tests=("test_adapter_runner",),
    ),
    Rule(
        "R2.2", "place_marks", "段内格式标记没跟着回来的，让模型只补标记",
        Position.UNIT_MARKS, U.attach_marks, When(constraints=frozenset({CONSTRAINT_MARKED})),
        origin="2026-10-13 #70", tests=("test_adapter_runner_marks",),
    ),
    # ── ⑤ 写出以后 ──
    Rule(
        "R5.16", "adapter_review", "格式写回时自己报的需复核（放不下等）进需复核清单",
        Position.AFTER_WRITE, U.adapter_review,
        origin="2026-10-18 #158", tests=("test_adapter_runner",),
    ),
    Rule(
        "R5.15", "post_write_check", "写完后重新读成品：拿到了译文却在文件里找不到的计入需复核",
        Position.AFTER_WRITE, U.post_write_check,
        origin="扩展格式 2026-12-02 拉齐（PR #423）", tests=("test_aligned_quality_steps",),
    ),
    # ════ 整个任务去重的走法（task_flow.TaskCoreFlow；5.2 起 Excel） ════
    # 这一段的实现还是 Excel 执行器原来那几步（经 ``TaskScopeShell`` 调到），顺序和旧流程一字不差；
    # 同编号的工序和上面按文件走的那份是两套实现（清单里的 ◐），5.3 Word 接入后逐条看能不能合成一份。
    # ── ① 去重后的原文：走不走专门通道 ──
    Rule(
        "R1.4", "mixed_language", "夹杂多种语言的内容分出来单独翻、不用记忆库（含 R6.6、R6.7）",
        Position.TEXT_ROUTE, K.route_mixed,
        origin="2026-05-31；Excel 双语、仅译文都分流（按文件走的那份只在仅译文时分）",
        tests=("test_translation_only_mixed", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    # ── ③ 上下文 ──
    Rule(
        "R3.5", "context_pack_memory", "前后文和表头里碰到记忆库已有的，附上它的既定译法",
        Position.CONTEXT, K.context_learns_memory,
        origin="工作包 3a（PR #429，细则 6.2）", tests=("test_context_pack", "test_task_core_excel"),
        scope=DedupScope.TASK,
    ),
    # ── ④ 提示词 ──
    Rule(
        "R4.9", "order_note", "按原文先后组批时，提示词说明批里的条目是连着的",
        Position.PROMPT, K.order_note,
        origin="工作包 2a（PR #425）", tests=("test_unit_order", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    Rule(
        "R4.10", "context_note", "带前后文时，提示词说明前后文只供参考、不要翻",
        Position.PROMPT, K.context_note,
        origin="工作包 3a（PR #429）", tests=("test_context_pack", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    # ── ⑦ 翻译前看全文 ──
    Rule(
        "R7.1", "document_terms", "「自动识别场景」时，反复出现的词先请模型定统一译法，随批附上",
        Position.PREPARE, K.document_terms,
        origin="2026-10 文档术语（core/document_terms.py）", tests=("test_document_terms", "test_task_core_excel"),
        scope=DedupScope.TASK,
    ),
    # ── ⑤ 收下模型译文 ──
    Rule(
        "R5.11", "terms_not_applied", "「始终采用」的词条重译后仍没采用：标需复核，不进记忆库",
        Position.RECEIVE, K.terms_not_applied, When(formats=_EXCEL),
        origin="2026-10-13 #67", tests=("test_task_runner_tm_write", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    Rule(
        "R5.8", "echoes", "译文和原文一样（不分大小写）：标需复核",
        Position.RECEIVE, K.mark_echoes, When(formats=_EXCEL),
        origin="2026-10-14 #127", tests=("test_excel_rule_review", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    # ── ⑥ 修复 ──
    Rule(
        "R6.2", "residual_repair", "残留体检：序号前缀直接改（R6.1），其余带着残留片段请模型补译，补不上的标需复核",
        Position.FIX, K.repair_residuals,
        origin="2026-08-14", tests=("test_repair_ladder_guardrails", "test_audit_stop_visibility", "test_task_core_excel"),
        scope=DedupScope.TASK,
    ),
    # ── ⑦ 全文级 ──
    Rule(
        "R7.2", "unify_short_terms", "同一句短文字（标题、表头）在别的段落里译法不一：按同一译法重译那几段",
        Position.WHOLE, K.unify_short_terms, When(formats=_WORD),
        origin="2026-10-27 #237", tests=("test_word_resume", "test_phase5_word_contracts", "test_task_core_word"),
        scope=DedupScope.TASK,
    ),
    Rule(
        "R7.3", "review_title_terms", "标题、页眉页脚里含同一个词的几句：请模型复查译法是否一致，改动过了把关才采用",
        Position.WHOLE, K.review_title_terms, When(formats=_WORD),
        origin="2026-10-27", tests=("test_word_title_terms", "test_phase5_word_contracts", "test_task_core_word"),
        scope=DedupScope.TASK,
    ),
    Rule(
        "R7.7", "full_review", "全文审校：按窗口通读成句的译文，只改窗口里看得出的问题，改动过了把关才采用",
        Position.WHOLE, K.full_review,
        origin="工作包 4（PR #441，2026-12-03）", tests=("test_full_review", "test_task_core_excel"),
        scope=DedupScope.TASK,
    ),
    Rule(
        "R7.4", "unify_page_numbers", "页眉页脚里只差页码的几行：按第一页的写法统一（不调模型）",
        Position.WHOLE, K.unify_page_numbers, When(labels=frozenset({HEADER_FOOTER})),
        origin="2026-10-27 #238", tests=("test_word_numbered_footers", "test_word_resume", "test_task_core_word"),
        scope=DedupScope.TASK,
    ),
    Rule(
        # 清单里算 ⑥ 修复；位置排在全文级这几步之后、标题归一之前，是 Word 旧流程的先后（这几步改完的
        # 译文才看行数），所以登记在 ⑦ 这个位置上。
        "R6.8", "realign_cell_lines", "仅译文时，表格一格的译文行数和原文段数对不上：单独重译、要求逐行对应；"
        "仍对不上的请模型复查，意思一致的整格写译文",
        Position.WHOLE, K.realign_cell_lines,
        When(modes=frozenset({MODE_TRANSLATION_ONLY}), labels=frozenset({TABLE_CELL})),
        origin="2026-10-27 #237", tests=("test_word_cell_line_realign", "test_word_resume", "test_task_core_word"),
        scope=DedupScope.TASK,
    ),
    Rule(
        "R7.5", "heading_style", "章节标题写法全篇按多数派归一（不调模型）",
        Position.WHOLE, K.heading_style,
        origin="2026-08 残留分类器", tests=("test_step_inventory_gaps", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    Rule(
        "Q7", "typography", "按目标语言把标点和空格归一，记忆库命中的不碰（所有改写之后、关键信息核对之前），不调模型",
        Position.WHOLE, K.typography, When(target=_has_typography_pack),
        origin="细则第十一节 Q7（PR #431、#443）", tests=("test_typography_rules", "test_task_core_excel"),
        scope=DedupScope.TASK,
    ),
    # ── ⑤ 定稿后的检查（必须在所有改写之后） ──
    Rule(
        "R6.12", "task_retry_wrong_language", "模型译错语种的自然句重译一次并标复核，未通过检查则保留原译文",
        Position.FINAL_CHECK, K.retry_wrong_language, When(switch=TASK_TARGET_LANGUAGE_CHECK),
        origin="流程通用化 09", tests=("test_flow_target_language",), scope=DedupScope.TASK,
    ),
    Rule(
        "R5.12", "key_info", "证件号、日期、人名与原文对不上：保留译文、需复核",
        Position.FINAL_CHECK, K.key_info,
        origin="2026-10-18 #172", tests=("test_key_info_check", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    # ── ⑨ 进不进记忆库 ──
    Rule(
        "R9.1", "store_sentences", "整句最终译文存进记忆库（所有改写之后；入库口拦带残留的 R9.2，不存的 R9.3、R9.4）",
        Position.MEMORY, K.store_sentences,
        origin="2026-08；存最终译文 2026-08-14", tests=("test_task_runner_tm_write", "test_task_core_excel"),
        scope=DedupScope.TASK,
    ),
    Rule(
        "R9.5", "short_words", "「自动识别场景」下短词的本次译法存成带备注的新词条",
        Position.MEMORY, K.short_words,
        origin="2026-10 记忆库场景词条", tests=("test_tm_terms", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    # ── ② 补段内格式标记 ──
    Rule(
        "R2.2", "place_marks", "段内格式标记没对上的（记忆库套用、另一路翻的、修复改过的），让模型只补标记",
        Position.UNIT_MARKS, K.place_marks, When(formats=_EXCEL),
        origin="2026-10-13 #70", tests=("test_xlsx_rich_text", "test_task_core_excel"), scope=DedupScope.TASK,
    ),
    # ════ 每页去重的走法（page_flow.PageCoreFlow；5.4 起 PDF 原位替换） ════
    # 实现原样从 core/pdf_vector/classify.py 搬过来（rules_page），顺序和旧流程一字不差。取字后逐行的取舍
    # （OCR 分数、编号代码、固定术语）和写回在格式那边（细则 10.7）。同编号的工序和上面两份是各自的写法。
    # ── ④ 附加要求 ──
    Rule(
        "P4.1", "literal_rules", "字面值（人名地名、示例数据、日期、代码）不许改，和段落重排同一条规矩",
        Position.PROMPT, P.literal_rules,
        origin="2026-11 ICAO 样本（core/babeldoc_component.py LITERAL_RULES）", tests=("test_pdf_inplace_graphics_nearby", "test_page_core_pdf"),
        scope=DedupScope.PAGE,
    ),
    # ── ③ 上下文 ──
    Rule(
        "P3.1", "page_neighbours", "短文字附上它在页面上和相邻文字连起来的样子，只供理解",
        Position.CONTEXT, P.neighbours,
        origin="2026-11「Xtra」被译成「额外」（core/pdf_vector/neighbours.py）", tests=("test_pdf_vector", "test_page_core_pdf"),
        scope=DedupScope.PAGE,
    ),
    Rule(
        "R3.2P", "page_review_neighbours", "图纸按几何位置附邻文，仅供复查",
        Position.CONTEXT, P.review_neighbours, When(switch="page_review_context"),
        origin="流程通用化 PR 06", tests=("test_page_core_pdf", "test_pdf_vector"),
        scope=DedupScope.PAGE,
    ),
    Rule(
        "R7.1", "document_terms", "智能模式下，查库后为本页可信文字层的重复词定一次译法",
        Position.CONTEXT, P.document_terms, When(smart=True, switch=PAGE_DOCUMENT_TERMS),
        origin="流程通用化 PR 07", tests=("test_page_document_terms",), scope=DedupScope.PAGE,
    ),
    # ── ⑤ 收下、核对 ──
    Rule(
        "R5.8", "page_receive", "逐行收下：没拿到译文、复查没确认的列复核；模型原样还回的保留原文；复查采用、最后一版写回",
        Position.RECEIVE, P.receive,
        origin="2026-10 原位替换；复查结果 2026-12-01", tests=("test_pdf_inplace_languages", "test_page_core_pdf"),
        scope=DedupScope.PAGE,
    ),
    Rule(
        "R5.9", "page_numbers", "数字、比较符号（< > ≤ ≥ = ±）和原文对不上：保留原文、列复核",
        Position.RECEIVE, P.numbers_and_operators,
        origin="2026-10 原位替换", tests=("test_pdf_inplace", "test_page_core_pdf"), scope=DedupScope.PAGE,
    ),
    Rule(
        "R5.11", "terms_not_applied", "「始终采用」的词条重译后仍没采用：照样写回、列复核",
        Position.RECEIVE, P.terms_not_applied,
        origin="2026-10-13 #67", tests=("test_term_memory_paths", "test_page_core_pdf"), scope=DedupScope.PAGE,
    ),
    # ── ⑥ 修复 ──
    Rule(
        "R6.13", "page_target_language", "可信文字层明显译错语种时重译一次并列复核，失败保留原译文",
        Position.FIX, lambda job: P.retry_wrong_language(job, mask=U.mask_protected, unmask=U.unmask_protected),
        When(switch=PAGE_TARGET_LANGUAGE_CHECK),
        origin="流程通用化 10", tests=("test_page_target_language",), scope=DedupScope.PAGE,
    ),
    Rule(
        "Q7", "typography", "按目标语言把标点和空格归一，只动这次模型译的，不调模型",
        Position.FIX, P.typography, When(target=_has_typography_pack),
        origin="细则第十一节 Q7（PR #443）", tests=("test_typography_step", "test_page_core_pdf"), scope=DedupScope.PAGE,
    ),
    Rule(
        "R5.12", "key_info", "核对证件号、日期和人名，保留译文、标记需复核",
        Position.FIX, P.key_info, When(switch=PAGE_KEY_INFO),
        origin="流程通用化 04", tests=("test_page_key_info",), scope=DedupScope.PAGE,
    ),
    # ── ⑨ 进不进记忆库 ──
    Rule(
        "R9.5", "short_words", "这一页学到的短词存进记忆库（OCR 认出来的、复查采用的、最后一版的不存）",
        Position.MEMORY, P.short_words,
        origin="2026-10 记忆库场景词条", tests=("test_term_memory_paths", "test_page_core_pdf"), scope=DedupScope.PAGE,
    ),
    # ════ 每张图纸去重的走法（drawing_flow.DrawingCoreFlow；5.5 起 CAD） ════
    # 实现是图纸执行器（core/cad_translation.py CadTranslationPipeline）上原来那几段抽成的方法，旧流程调同一个
    # 方法，先后一字不差。取字、逐条定翻不翻（编号轴号、已是目标语言、锁定的图块图层、规则层几何配对）、写回和缩字在格式那边；
    # 拿不准的已有译文第 2 层模型核对登记在接入点①（R1.16），由核心驱动。
    # ── ① 翻不翻：已有译文第 2 层核对 ──
    Rule(
        "R1.16", "existing_translation_check",
        "双语图纸里规则拿不准的已有译文，成对批量请「统一与复核」模型核对（没配用文本翻译模型）",
        Position.TEXT_ROUTE, D.check_existing_translations,
        When(switch=CAD_LAYOUT_UNITS, modes=_CAD_BILINGUAL_MODES),
        origin="CAD 排版方案 2026-12-14 已有译文三层识别第 2 层（#667）",
        tests=("test_cad_pair_check", "test_drawing_core_cad"),
        scope=DedupScope.DRAWING,
    ),
    # ── ③ 上下文 ──
    Rule(
        "R3.2", "review_neighbours", "复查时带前后各 3 条文字（按图纸里文字实体的先后）",
        Position.CONTEXT, D.review_neighbours,
        origin="反馈 #28；CAD 2026-12-02 拉齐（PR #423）", tests=("test_aligned_quality_steps", "test_drawing_core_cad"),
        scope=DedupScope.DRAWING,
    ),
    # ── ⑤ 收下、核对 ──
    Rule(
        "R5.9", "drawing_receive", "逐条收下：有乱码的不用，数字对不上的照写、标需复核；复查没确认的、接口放弃的记原因；复查看过的只查硬伤",
        Position.RECEIVE, D.receive,
        origin="反馈 #23；复查 2026-10-31 #258；「未获得译文」2026-12-03 #440",
        tests=("test_cad_translation", "test_drawing_core_cad"), scope=DedupScope.DRAWING,
    ),
    Rule(
        "R5.6", "confirm_language", "程序拿不准语种的请模型翻并回报语种：已是目标语言的保留原文、不标复核",
        Position.RECEIVE, D.confirm_language,
        origin="2026-10-12 #28", tests=("test_text_language", "test_drawing_core_cad"), scope=DedupScope.DRAWING,
    ),
    # ── ⑥ 修复 ──
    Rule(
        "R6.2", "residual_repair", "译文里还夹着原文的，带着残留片段请模型补译（补译后也要过图纸的数字检查）",
        Position.FIX, D.repair_residuals,
        origin="CAD 2026-12-02 拉齐（PR #423）", tests=("test_aligned_quality_steps", "test_drawing_core_cad"),
        scope=DedupScope.DRAWING,
    ),
    Rule(
        "R6.10", "target_language_check", "译文明显不是目标语言的（中译法译成了英文），带着「必须译成目标语言」重译一次；还不是就列需复核",
        Position.FIX, D.check_target_language, When(switch=CAD_TARGET_LANGUAGE_CHECK),
        origin="CAD 排版方案 2026-12-14 第 8.1 节（图 C 的图签译成英文）",
        tests=("test_cad_layout_units",), scope=DedupScope.DRAWING,
    ),
    Rule(
        "R6.14", "scaled_amounts", "带「万」「亿」的数请模型核对大小；不对的重译一次再核对，仍然不对才标需复核",
        Position.FIX, D.check_amounts,
        origin="2027-01-02（按文件、整个任务、每页的走法并在 R5.17 里）",
        tests=("test_scaled_amounts",), scope=DedupScope.DRAWING,
    ),
    Rule(
        "Q7", "typography", "按目标语言把标点和空格归一，只动这次模型译的；SHX 字体加普通空格，不调模型",
        Position.FIX, D.typography, When(target=_has_typography_pack),
        origin="细则第十一节 Q7（PR #443）", tests=("test_typography_step", "test_drawing_core_cad"),
        scope=DedupScope.DRAWING,
    ),
    # ── ⑤ 定稿后的检查 ──
    Rule(
        "R5.12", "key_info", "证件号、日期、人名与原文对不上：照常写进图纸、标需复核",
        Position.FINAL_CHECK, D.key_info,
        origin="CAD 2026-12-02 拉齐（PR #423）", tests=("test_aligned_quality_steps", "test_drawing_core_cad"),
        scope=DedupScope.DRAWING,
    ),
    Rule(
        "R5.11", "terms_not_applied", "「始终采用」的词条重译后仍没采用：照常写进图纸、标需复核",
        Position.FINAL_CHECK, D.terms_not_applied,
        origin="2026-10-13 #67", tests=("test_cad_translation", "test_drawing_core_cad"), scope=DedupScope.DRAWING,
    ),
    Rule(
        "R5.17", "deterministic_qa", "去掉控制码后核对单位、括号和条款号，保留译文并标需复核",
        Position.FINAL_CHECK, D.deterministic_qa, When(switch=CAD_DETERMINISTIC_QA),
        origin="翻译流程通用化 2026-12-21 PR 05", tests=("test_cad_deterministic_qa",), scope=DedupScope.DRAWING,
    ),
    # ── ⑨ 进不进记忆库 ──
    Rule(
        "R9.3", "close_memory_session", "收尾记忆库会话：自动存短词（R9.5），复查后采用、写最后一版的不当标准译法",
        Position.MEMORY, D.close_memory,
        origin="2026-10-13 #67", tests=("test_cad_translation", "test_drawing_core_cad"), scope=DedupScope.DRAWING,
    ),
    Rule(
        "R9.1", "store_sentences", "整句最终译文存进记忆库（需复核的、复查后才采用的、保留原文的不存）",
        Position.MEMORY, D.store_sentences,
        origin="CAD 2026-12-02 拉齐（PR #423）", tests=("test_aligned_quality_steps", "test_drawing_core_cad"),
        scope=DedupScope.DRAWING,
    ),
)

#: 条件里写了文件类型名字的规则 → 为什么只对那种格式成立。这张表变长就是在走回头路（细则 10.6）。
#: 现在这几条都是「整个任务去重」那一段里 Excel、Word 各有一套写法的工序（清单里的 ◐）：5.3 把两边
#: 原样搬进同一张表，顺序和输出一字不差；拉齐（一种格式的写法用到另一种上）会改那种格式的译文，
#: 要各自开关、尺子量过再开（细则 10.6 质量把关），不在搬家这一步做。
FORMAT_EXCEPTIONS: dict[str, str] = {
    "R5.11": "Excel 在收下译文后统一落账；Word 在送模型那一步（S9）里落账，要跳过恢复池已保留原文的段落",
    "R5.8": "Excel 把原样还回的标需复核；Word 由送模型那一步的恢复池重译、复查，不在这里标",
    "R2.2": "Excel 在这里补段内格式标记；Word 在写回那一步的入口闸之后补（没有可写的内容时不发请求）",
    "R7.2": "短句统一用词只有 Word 有（#237）；拉齐到 Excel 要单独开关、尺子量过",
    "R7.3": "标题用词复查靠 Word 的标题判断（段落样式、句末标点）；Excel 没有标题这一说",
}


@dataclass(frozen=True)
class StepSheet:
    """本次工序单：这个文件条件满足的规则，按登记顺序。"""

    rules: tuple[Rule, ...]

    def at(self, position: Position) -> tuple[Rule, ...]:
        return tuple(rule for rule in self.rules if rule.position == position)

    def ids(self) -> list[str]:
        return [rule.id for rule in self.rules]


def step_sheet(
    facts: TaskFacts, registry: Iterable[Rule] = REGISTRY, *, scope: DedupScope = DedupScope.FILE
) -> StepSheet:
    return StepSheet(tuple(rule for rule in registry if rule.scope is scope and rule.when.holds(facts)))


def registered_rule(rule_id: str, scope: DedupScope) -> Rule:
    """登记表里某种走法的那一条（执行器自己调的工序按它的条件决定做不做）。"""
    for rule in REGISTRY:
        if rule.id == rule_id and rule.scope is scope:
            return rule
    raise KeyError(f"{rule_id}（{scope.value}）没有登记")


def check_registry(registry: Iterable[Rule] = REGISTRY) -> list[str]:
    """登记表自己的规矩，返回违反的地方（契约测试用）。"""
    problems: list[str] = []
    seen: set[tuple[DedupScope, str]] = set()
    last: dict[DedupScope, int] = {}
    for rule in registry:
        if (rule.scope, rule.id) in seen:
            problems.append(f"{rule.id}：编号重复")
        seen.add((rule.scope, rule.id))
        positions = SCOPE_POSITION_ORDER[rule.scope]
        if rule.position not in positions:
            problems.append(f"{rule.id}：这种走法里没有「{rule.position.value}」这个位置")
            continue
        order = positions.index(rule.position)
        if order < last.get(rule.scope, -1):
            problems.append(f"{rule.id}：位置排在了主流程更后面的规则之后，登记表要按主流程的先后写")
        last[rule.scope] = max(last.get(rule.scope, -1), order)
        if rule.when.formats and rule.id not in FORMAT_EXCEPTIONS:
            problems.append(f"{rule.id}：条件写了文件类型，却没在例外清单里写明原因")
        if not rule.summary or not rule.origin:
            problems.append(f"{rule.id}：缺一句话说明或来历")
    return problems
