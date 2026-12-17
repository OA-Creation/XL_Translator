"""统一翻译核心的九个接入点（细则 10.1），定死，不做「任意位置插任意东西」（10.2）。

主流程从上到下走一遍，在下面这些「位置」把登记在那里的规则按登记表的顺序跑一遍。一个接入点
可以在主流程里出现在不止一个位置，因为同一类事情有的按「每处出现」做（一条翻译单元一次），
有的按「去重后的原文」做（同一句话只翻一次，一次就够）——细则 10.6 最后一条：核心同时留着
这两张表。位置也是定死的，每个位置只属于一个接入点。
"""

from __future__ import annotations

from enum import Enum


class Hook(str, Enum):
    SELECT = "① 取文字后：翻不翻"
    MASK = "② 送模型前后：遮和还"
    CONTEXT = "③ 上下文从哪来"
    PROMPT = "④ 附加要求"
    CHECK = "⑤ 逐条检查"
    FIX = "⑥ 修复"
    WHOLE = "⑦ 全文级的处理"
    BEFORE_WRITE = "⑧ 写回前核对"
    MEMORY = "⑨ 进不进记忆库"


class DedupScope(str, Enum):
    """「同一句话只翻一次」的范围，也是主流程的两种走法（细则 10.6 最后一条、清单差异 1）。"""

    #: 每个文件里去重：一个文件走完全程再下一个（扩展格式、PPT、文本、字幕）。
    FILE = "file"
    #: 整个任务去重：先取全部文件的文字，统一翻一遍，再逐个写回（Excel，5.2 起；Word 在 5.3）。
    TASK = "task"
    #: 每页去重：一页取字、翻译、写回走完再下一页（PDF 原位替换，5.4 起）。取字、写回和逐行的取舍
    #: （OCR 认得准不准、编号代码留不留）在格式那边，核心只管这一页去重后要送模型的那些文字。
    PAGE = "page"
    #: 每张图纸去重：一张图纸取字、翻译、写回走完再下一张（CAD，5.5 起）。去重范围和按文件走一样是一个
    #: 文件，但走法是图纸自己的：取字、逐条定翻不翻、写回和缩字在格式那边，记忆库和术语表先套、
    #: 程序拿不准语种的另走一路请模型确认。核心只管这张图纸去重后要送模型的那些文字。
    DRAWING = "drawing"


class Position(str, Enum):
    """主流程里访问接入点的位置，按主流程的先后排。"""

    #: 每条翻译单元：要不要送翻译（不送的原样写回）。
    UNIT_SELECT = "unit_select"
    #: 每条要送的翻译单元：送出前遮住不许动的片段、带上段内格式标记。
    UNIT_MASK = "unit_mask"
    #: 去重后的原文：哪些走专门通道（不进记忆库、不进普通批）。
    TEXT_ROUTE = "text_route"
    #: 这个文件的批附上什么前后文。
    CONTEXT = "context"
    #: 这个文件的提示词多说哪几句。
    PROMPT = "prompt"
    #: 翻译前看一遍全部要送模型的文字（反复出现的词先定统一译法）。整个任务去重的走法用。
    PREPARE = "prepare"
    #: 模型交回的译文，收下之前逐条看一遍。
    RECEIVE = "receive"
    #: 定稿前的修复（改写译文的都在这里，检查都排在它后面）。
    FIX = "fix"
    #: 全文级的处理（现在扩展格式还没有，位置先留着）。
    WHOLE = "whole"
    #: 定稿后的逐条检查（关键信息核对必须在所有改写之后）。
    FINAL_CHECK = "final_check"
    #: 进不进记忆库。
    MEMORY = "memory"
    #: 每条翻译单元：把遮住的片段换回来，核对它们原样回来了。
    UNIT_RESTORE = "unit_restore"
    #: 每条翻译单元：段内格式标记补齐。
    UNIT_MARKS = "unit_marks"
    #: 写回前核对（现在扩展格式还没有，位置先留着）。
    BEFORE_WRITE = "before_write"
    #: 写出以后：格式自己报的需复核、成品体检。
    AFTER_WRITE = "after_write"


#: 每个位置属于哪个接入点。
POSITION_HOOK: dict[Position, Hook] = {
    Position.UNIT_SELECT: Hook.SELECT,
    Position.UNIT_MASK: Hook.MASK,
    Position.TEXT_ROUTE: Hook.SELECT,
    Position.CONTEXT: Hook.CONTEXT,
    Position.PROMPT: Hook.PROMPT,
    Position.PREPARE: Hook.WHOLE,
    Position.RECEIVE: Hook.CHECK,
    Position.FIX: Hook.FIX,
    Position.WHOLE: Hook.WHOLE,
    Position.FINAL_CHECK: Hook.CHECK,
    Position.MEMORY: Hook.MEMORY,
    Position.UNIT_RESTORE: Hook.MASK,
    Position.UNIT_MARKS: Hook.MASK,
    Position.BEFORE_WRITE: Hook.BEFORE_WRITE,
    Position.AFTER_WRITE: Hook.CHECK,
}

#: 主流程访问位置的先后（按文件走）。
POSITION_ORDER: tuple[Position, ...] = tuple(Position)

#: 整个任务去重的走法访问位置的先后（``task_flow.TaskCoreFlow``）。和按文件走只差一处：先分专门
#: 通道、查记忆库，再取上下文和定提示词——上下文要附上记忆库已有的译法（细则 6.2）。每条单元的
#: 取舍、遮挡和写回在格式那边（Excel 的取文字、写回），这里没有这几个位置。
TASK_POSITION_ORDER: tuple[Position, ...] = (
    Position.TEXT_ROUTE,
    Position.CONTEXT,
    Position.PROMPT,
    Position.PREPARE,
    Position.RECEIVE,
    Position.FIX,
    Position.WHOLE,
    Position.FINAL_CHECK,
    Position.MEMORY,
    Position.UNIT_MARKS,
)

#: 每页去重的走法访问位置的先后（``page_flow.PageCoreFlow``，PDF 原位替换）。先定提示词（附加要求）、
#: 再请模型写文档说明、再附相邻文字，和旧流程拼提示词的先后一致；取字后逐行的取舍、写回在格式那边。
PAGE_POSITION_ORDER: tuple[Position, ...] = (
    Position.PROMPT,
    Position.CONTEXT,
    Position.RECEIVE,
    Position.FIX,
    Position.MEMORY,
)

#: 每张图纸去重的走法访问位置的先后（``drawing_flow.DrawingCoreFlow``，CAD）。取文字并完成规则层几何配对后，
#: 先跑接入点①（``TEXT_ROUTE``，如 R1.16 已有译文第 2 层模型核对）；去重进翻译后，文档说明、记忆库、术语表是骨架，
#: 先走；然后附前后文、送模型、收下（含请模型确认语种的那一路）、修复、定稿检查、进记忆库。
DRAWING_POSITION_ORDER: tuple[Position, ...] = (
    Position.TEXT_ROUTE,
    Position.CONTEXT,
    Position.RECEIVE,
    Position.FIX,
    Position.FINAL_CHECK,
    Position.MEMORY,
)

#: 几种另起的走法各自的位置先后；按文件走的用 ``POSITION_ORDER``。
SCOPE_POSITION_ORDER: dict[DedupScope, tuple[Position, ...]] = {
    DedupScope.FILE: POSITION_ORDER,
    DedupScope.TASK: TASK_POSITION_ORDER,
    DedupScope.PAGE: PAGE_POSITION_ORDER,
    DedupScope.DRAWING: DRAWING_POSITION_ORDER,
}

#: 按「每处出现」跑的位置（一条翻译单元一次）；其余按去重后的原文或整个文件跑。
UNIT_POSITIONS = frozenset({Position.UNIT_SELECT, Position.UNIT_MASK, Position.UNIT_RESTORE})
