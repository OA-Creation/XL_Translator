"""DWG 设计说明块单行 TEXT 聚类续行合并 + A1/A2/A3 四模式试排评分与正交外迁引擎。

将真实施工图中占主体地位的单行 ``TEXT`` 堆叠设计说明（含手工硬断续行、原生相邻双栏、
引导点线键值表）聚类为逻辑 ``NoteBlock``，再对每个说明块同步试排三种 1:1 等大双语版式：

- **A1（``dual_column``）**：左右双栏逐条顶对齐；
- **A2（``interleaved``）**：逐条上下等大穿插（触底自动换列，单列超 45 行自动均衡分列防瀑布流）；
- **A3（``sidecar``）**：图框内原文零位移保留，图框外侧生成 1:1 等大双语副栏。

采用「Layer 1 五条几何硬门槛 + Layer 2 四维确定性评分 + ``Style × Placement`` 正交解耦」：
图内放得下时优先高分原位/图内扩排；用户手动指定样式但局部图内触犯硬红线时，自动迁至图框
外侧紧邻净空并**严格保持所选等大版式**，彻底杜绝缩成蚂蚁字、细面条折行与撞图压线。
"""

from __future__ import annotations

import bisect
import heapq
import itertools
import logging
import math
import re
import statistics
import unicodedata
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from core.formats.cad.cad_control_codes import (
    has_translatable_cad_content,
    iter_cad_control_spans,
    strip_cad_controls,
)
from core.formats.cad.cad_segment_directions import SegmentDirections
from core.formats.cad.cad_geometry import (
    TextEntity,
    clip_segment,
    estimate_text_width,
    text_box,
    to_local,
)

logger = logging.getLogger(__name__)

NotesLayoutMode = Literal["auto", "dual_column", "interleaved", "sidecar"]
DisplayMode = Literal["source_first", "translation_first"]
PlacementKind = Literal["in_frame", "outside_sidecar"]
StyleKind = Literal["dual_column", "interleaved"]
CandidateKey = Literal["A1", "A2", "A3"]
Box = tuple[float, float, float, float]  # (left, right, bottom, top)
Segment = tuple[float, float, float, float]  # (x1, y1, x2, y2)

#: 图框外侧副栏默认探测顺序（优先右侧紧邻，再依次下方、左侧、上方）。
DEFAULT_OUTSIDE_ORDER: tuple[str, ...] = ("right", "below", "left", "above")
_VALID_OUTSIDE_SIDES: frozenset[str] = frozenset(DEFAULT_OUTSIDE_ORDER)

#: 拉丁字母下伸深度（g/p/q/y/ç）与中文字符下安全余量，用于零碰撞检测。
_LATIN_DESCENDER = 0.33
_CJK_DESCENDER = 0.12

#: 平分打破顺序（A1 > A2 > A3）。
_TIE_BREAK_PRIORITY: dict[CandidateKey, int] = {"A1": 0, "A2": 1, "A3": 2}

#: 纯样式开关控制码（零显示宽度）。
_ZERO_WIDTH_PERCENT_CODES = frozenset({"%%u", "%%o", "%%k"})
_ZERO_WIDTH_MTEXT_TOGGLES = frozenset({"\\L", "\\l", "\\O", "\\o", "\\K", "\\k", "\\P", "\\N", "\\X"})

#: 条款起始序号正则：支持 1. / 1、 / (1) / （1） / 1.2 / 一、 / - / • / a) 等。
_NUMBERED_CLAUSE_RE = re.compile(
    r"^\s*(?:"
    r"(?:[(（]\s*(?P<paren_num>\d{1,3})\s*[)）])"
    r"|(?:(?P<num>\d{1,3})(?:\.\d{1,2})?(?=[、.．)）:：]))[、.．)）:：]"
    r")"
)
_OTHER_CLAUSE_START_RE = re.compile(
    r"^\s*(?:"
    r"[一二三四五六七八九十百]{1,3}[、.．]"
    r"|[(（][一二三四五六七八九十]{1,2}[)）]"
    r"|[-–—•▪●·\*]\s*(?=[A-Za-zÀ-ÖØ-öø-ÿ\u3400-\u9fff])"
    r"|[A-Za-z][)）]\s+"
    r")"
)

#: 标题关键词与后缀特征（如「独立基础设计说明:」「板说明」「GENERAL NOTES」「HYPOTHESES DE CALCUL」）。
_HEADING_KEYWORDS_RE = re.compile(
    r"(?:设计说明|总说明|结构说明|施工说明|技术要求|说明|附注|备注|注\s*[:：]|"
    r"GENERAL\s+NOTES?|DESIGN\s+NOTES?|NOTES?\b|HYPOTH[EÈ]SES|REMARQUES|SPECIFICATIONS?)",
    re.IGNORECASE,
)

#: 行内引导点线键值格式（如 `- Radiers / Semelles : ....... 5cm` 或 `垫层 ...... C15`）。
_INLINE_DOTTED_KV_RE = re.compile(
    r"^(?P<key>.+?)\s*(?:[.·…_]{3,}|(?:\.\s*){3,})\s*(?P<val>\S.*)$"
)

#: 独立右列短数值/规格项特征（如 `1 KN/m²`、`5cm`、`C25/30`、`25 MPa`、`0.20`、`B500B`）。
_SHORT_KV_VALUE_RE = re.compile(
    r"^\s*(?:[<>≤≥±~≈]?\s*\d+(?:[.,/×xX-]\d+)*\s*(?:%|‰|mm|cm|dm|m|km|kg|t|kn|n|mpa|kpa|pa|daN|m²|m2|m3|m³|kn/m²|kn/m2|kn/m3|kn/m³|t/m2|t/m²|kg/m3|°|deg|ans|h)?"
    r"|[A-Z]{1,3}\d{2,4}(?:/\d{2,4})?[A-Z]?)\s*$",
    re.IGNORECASE,
)

#: 中文/日文/韩文及全角标点判定（用于续行无空格拼接与禁行首标点处理）。
_CJK_NO_SPACE_RE = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")
_LEADING_FORBIDDEN_PUNCT = frozenset("，。、；：！？）］】》”’.,;:!?)]}")
_SENTENCE_END_PUNCT = frozenset("。！？；.!?;")


def normalize_outside_order(value: object = None) -> tuple[str, ...]:
    """规范化图框外侧探测顺序，默认优先 ``right,below,left,above``。"""
    if value is None:
        return DEFAULT_OUTSIDE_ORDER
    raw_parts = (
        value.split(",")
        if isinstance(value, str)
        else list(value)
        if isinstance(value, (list, tuple))
        else []
    )
    order: list[str] = []
    for part in raw_parts:
        side = str(part).strip().lower()
        if side in _VALID_OUTSIDE_SIDES and side not in order:
            order.append(side)
    return (*order, *(side for side in DEFAULT_OUTSIDE_ORDER if side not in order))


def cad_display_text(text: str) -> str:
    """将 CAD 控制码归一化为渲染等价字符，保证字宽估算按实际字形计宽。

    - ``%%132`` / ``%%133`` / ``%%P`` / ``%%C`` / ``%%D`` 等按 1 个渲染符号计宽（非 5 字符）；
    - ``%%U`` / ``%%O`` / ``%%K`` 与 MTEXT 格式参数码按 0 宽度处理；
    - ``\\S<a>^<b>;`` 堆叠公差按上下两段中较宽的一段计宽；
    - ``%%%`` 按 1 个 ``%`` 计宽，``\\~`` 按空格计宽，直出工程符号保持 1 字符。
    """
    value = str(text or "")
    if not value:
        return ""
    spans = iter_cad_control_spans(value)
    if not spans:
        return value
    parts: list[str] = []
    cursor = 0
    for span in spans:
        if span.start > cursor:
            parts.append(value[cursor:span.start])
        kind = span.kind
        tok = span.text
        if kind == "percent":
            low = tok.lower()
            if low in _ZERO_WIDTH_PERCENT_CODES:
                pass
            elif tok == "%%%":
                parts.append("%")
            else:
                # %%c / %%d / %%p / %%\d{3}（如 %%132 钢筋符号）各占 1 个渲染符号宽度。
                parts.append("x")
        elif kind == "unicode":
            parts.append("x")
        elif kind == "mtext_escape":
            parts.append(" " if tok == "\\~" else tok[1:])
        elif kind == "mtext_toggle":
            if tok not in _ZERO_WIDTH_MTEXT_TOGGLES:
                parts.append("x")
        elif kind in {"mtext_param", "mtext_brace", "stack_open", "stack_sep", "stack_close"}:
            pass
        elif kind == "stack":
            body = tok[2:-1] if len(tok) >= 3 else ""
            halves = re.split(r"[\^/#]", body, maxsplit=1)
            wider = max((cad_display_text(h) for h in halves), key=len, default="x")
            parts.append(wider or "x")
        elif kind == "field":
            parts.append("0000")
        elif kind == "symbol":
            parts.append(tok)
        else:
            parts.append("x")
        cursor = span.end
    if cursor < len(value):
        parts.append(value[cursor:])
    return "".join(parts)


def estimate_cad_text_width(
    text: str,
    height: float,
    width_factor: float = 1.0,
    font_class: str = "shx",
) -> float:
    """复用 ``core.cad_layout.estimate_text_width``，按 CAD 控制码实际渲染字形估算单行宽度。"""
    display = cad_display_text(text)
    if not display or height <= 0 or width_factor <= 0:
        return 0.0
    return estimate_text_width(display, height, width_factor, font_class)


def _detect_script(text: str) -> Literal["cjk", "latin"]:
    """判断文本以汉字（全角）为主还是拉丁字符为主。"""
    display = cad_display_text(text)
    cjk = 0
    total = 0
    for ch in display:
        if ch.isspace():
            continue
        total += 1
        if unicodedata.east_asian_width(ch) in {"W", "F"}:
            cjk += 1
    if total == 0:
        return "latin"
    return "cjk" if cjk / total >= 0.30 else "latin"


def _effective_cpl(
    col_width: float,
    height: float,
    width_factor: float,
    font_class: str,
    script: Literal["cjk", "latin"],
) -> float:
    """估算指定栏宽下的有效每行字数（汉字数或拉丁字符数）。"""
    if col_width <= 0 or height <= 0 or width_factor <= 0:
        return 0.0
    if script == "cjk":
        unit_w = estimate_text_width("汉", height, width_factor, font_class)
    else:
        sample = "abcdefghilmnoprstu "
        unit_w = estimate_text_width(sample, height, width_factor, font_class) / len(sample)
    if unit_w <= 1e-9:
        return 0.0
    return col_width / unit_w


def _tokenize_cad_for_wrap(text: str) -> list[tuple[str, bool]]:
    """按原子控制码、中文单字与西文词切分文本，保证绝不把 ``%%132`` 等控制码从中间切开。"""
    value = str(text or "")
    if not value:
        return []
    spans = iter_cad_control_spans(value)
    span_by_start = {s.start: s for s in spans}
    tokens: list[tuple[str, bool]] = []
    word: list[str] = []
    after_space = False

    def flush() -> None:
        nonlocal after_space
        if word:
            tokens.append(("".join(word), after_space))
            word.clear()
            after_space = False

    pos = 0
    length = len(value)
    while pos < length:
        span = span_by_start.get(pos)
        if span is not None:
            word.append(span.text)
            pos = span.end
            continue
        ch = value[pos]
        if ch.isspace():
            flush()
            after_space = bool(tokens)
            pos += 1
            continue
        if unicodedata.east_asian_width(ch) in {"W", "F"}:
            flush()
            tokens.append((ch, after_space))
            after_space = False
            pos += 1
            continue
        word.append(ch)
        pos += 1
    flush()
    return tokens


def wrap_cad_text(
    text: str,
    max_width: float,
    height: float,
    width_factor: float = 1.0,
    font_class: str = "shx",
) -> tuple[tuple[str, ...], float]:
    """按栏宽 ``max_width`` 折行，返回 ``(折行后行元组, 最宽行渲染宽度)``。"""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ("",), 0.0
    if max_width <= 0:
        return (cleaned,), estimate_cad_text_width(cleaned, height, width_factor, font_class)

    space_w = estimate_text_width(" ", height, width_factor, font_class)
    lines: list[str] = []
    widest = 0.0

    for raw_para in cleaned.splitlines():
        para = raw_para.strip()
        if not para:
            lines.append("")
            continue
        tokens = _tokenize_cad_for_wrap(para)
        if not tokens:
            lines.append("")
            continue
        cur_parts: list[str] = []
        cur_w = 0.0
        for tok, had_space in tokens:
            tok_w = estimate_cad_text_width(tok, height, width_factor, font_class)
            sep = " " if cur_parts and had_space else ""
            extra_w = tok_w + (space_w if sep else 0.0)
            if cur_parts and cur_w + extra_w > max_width + 1e-9:
                # 避免把全角/半角闭合标点单独挤到下一行首（除非超出容差过多）
                if len(tok) == 1 and tok in _LEADING_FORBIDDEN_PUNCT and cur_w + extra_w <= max_width * 1.08:
                    cur_parts.append(sep + tok)
                    cur_w += extra_w
                    continue
                lines.append("".join(cur_parts))
                widest = max(widest, cur_w)
                cur_parts = [tok]
                cur_w = tok_w
            else:
                cur_parts.append(sep + tok)
                cur_w += extra_w
        if cur_parts:
            lines.append("".join(cur_parts))
            widest = max(widest, cur_w)

    return (tuple(lines) if lines else ("",)), widest


# ── 数据结构 ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class NoteTextItem:
    """单条待聚类的 CAD 文字实体快照（与 DXF 底层解耦，便于测试与集成）。"""

    entity_id: int
    text: str
    left: float
    right: float
    bottom: float
    top: float
    height: float
    width_factor: float = 1.0
    rotation: float = 0.0
    container: tuple[str, str] = ("SPACE", "0")
    entity_type: str = "TEXT"
    font_class: str = "shx"
    layer: str = "0"
    style: str = "STANDARD"
    halign: int = 0
    valign: int = 0
    anchor_x: float | None = None
    anchor_y: float | None = None
    raw_text: str = ""

    @property
    def bbox(self) -> Box:
        return (self.left, self.right, self.bottom, self.top)


def note_items_from_text_entities(entities: Sequence[TextEntity]) -> list[NoteTextItem]:
    """将 ``core.cad_layout._TextEntity`` 序列转为 ``NoteTextItem`` 列表。"""
    out: list[NoteTextItem] = []
    for ent in entities:
        box = text_box(ent)
        out.append(
            NoteTextItem(
                entity_id=ent.entity_no,
                text=ent.text,
                left=box.left,
                right=box.right,
                bottom=box.bottom,
                top=box.top,
                height=ent.height,
                width_factor=ent.width_factor,
                rotation=ent.rotation,
                container=ent.container,
                entity_type=ent.entity_type,
                font_class=ent.font_class,
                halign=ent.halign,
                valign=ent.valign,
                anchor_x=ent.anchor_x,
                anchor_y=ent.anchor_y,
                raw_text=ent.text,
            )
        )
    return out


@dataclass(frozen=True)
class NoteClause:
    """聚类合并后的单条逻辑设计说明条款。"""

    index: int
    source_text: str
    entity_ids: tuple[int, ...]
    bbox: Box
    marker: str = ""
    clause_number: int | None = None
    is_kv_dotted: bool = False
    kv_key: str = ""
    kv_value: str = ""
    kv_value_entity_id: int | None = None
    kv_value_bbox: Box | None = None
    translated_text: str = ""
    translated_kv_key: str = ""
    line_count: int = 1


@dataclass(frozen=True)
class NoteBlock:
    """聚类后的逻辑设计说明块（含标题、条款列表、空间属性与共享图块引用信息）。"""

    block_id: str
    container: tuple[str, str]
    rotation: float
    dominant_height: float
    dominant_width_factor: float
    font_class: str
    bbox: Box
    title_text: str = ""
    title_translated: str = ""
    title_entity_ids: tuple[int, ...] = ()
    clauses: tuple[NoteClause, ...] = ()
    entity_ids: tuple[int, ...] = ()
    column_count_original: int = 1
    block_ref_count: int = 1
    line_pitch: float = 0.0
    layer: str = "0"
    style: str = "STANDARD"

    @property
    def kv_dotted_count(self) -> int:
        return sum(1 for clause in self.clauses if clause.is_kv_dotted)


@dataclass(frozen=True)
class CandidateRect:
    """图内可供说明块扩排的候选自由矩形。"""

    bbox: Box
    label: str = "in_frame"
    tight_border: bool = False


@dataclass(frozen=True)
class BlockSpaceContext:
    """单个说明块在图纸中的空间边界、障碍物与多实例公共净空上下文。"""

    sheet_inner_rect: Box | None = None
    sheet_outer_rect: Box | None = None
    obstacle_boxes: tuple[Box, ...] = ()
    obstacle_segments: tuple[Segment, ...] = ()
    candidate_rects: tuple[CandidateRect, ...] = ()
    instance_free_rects: tuple[Box, ...] = ()
    global_occupied_boxes: tuple[Box, ...] = ()


@dataclass(frozen=True)
class NotesLayoutConfig:
    """四模式试排评分与正交排布参数配置。"""

    mode: NotesLayoutMode = "auto"
    display_mode: DisplayMode = "source_first"
    tr_height_ratio: float = 1.00
    tr_width_factor: float = 0.85
    outside_order: tuple[str, ...] = DEFAULT_OUTSIDE_ORDER
    line_pitch_factor: float = 1.38
    intra_clause_gap: float = 0.22
    clause_gap_dual: float = 0.40
    clause_gap_interleaved: float = 0.60
    clause_gap_sidecar: float = 0.46
    column_gutter_factor: float = 1.60
    safety_margin_factor: float = 0.40
    outside_gap_factor: float = 2.00
    anti_waterfall_max_lines: int = 45
    min_height_ratio: float = 0.90
    min_cjk_chars_per_line: float = 10.0
    min_latin_chars_per_line: float = 18.0
    max_kv_broken_ratio: float = 0.25
    tie_break_band: float = 0.30
    layer_translation: str = "XLT_NOTES_BILINGUAL"
    layer_sidecar: str = "XLT_NOTES_SIDECAR"
    layer_index_tag: str = "XLT_NOTES_REF"


@dataclass(frozen=True)
class PlacedTextItem:
    """排布器生成的单条待写回文字项（顶左对齐，可直接落盘为 MTEXT/TEXT）。"""

    role: Literal["title_src", "title_tr", "clause_src", "clause_tr", "index_tag", "sidecar_heading"]
    clause_index: int | None
    text: str
    lines: tuple[str, ...]
    x: float
    y: float
    width: float
    height: float
    width_factor: float
    bbox: Box
    halign: int = 0
    valign: int = 3
    rotation: float = 0.0
    layer: str = ""
    font_class: str = "shx"
    column_index: int = 0


@dataclass(frozen=True)
class TrialScoreBreakdown:
    """Layer 2 四维透明评分明细（总分范围 ``[0, 100]``）。"""

    s_height: float
    s_scan: float
    s_geom: float
    s_native: float
    total: float


@dataclass(frozen=True)
class TrialEvaluation:
    """单个候选方案（A1 / A2 / A3）的硬门槛校验与打分结果。"""

    candidate_key: CandidateKey
    style: StyleKind
    placement: PlacementKind
    feasible: bool
    reason: str
    score: TrialScoreBreakdown | None = None
    cols: int = 1
    used_bbox: Box | None = None
    cpl_src: float = 0.0
    cpl_tr: float = 0.0
    lines_src: int = 0
    lines_tr: int = 0
    lines_total: int = 0
    height_ratio: float = 1.0
    collisions: int = 0
    kv_broken_count: int = 0
    kv_total_count: int = 0
    anti_waterfall_split: bool = False
    outside_side: str = ""
    items: tuple[PlacedTextItem, ...] = ()


@dataclass(frozen=True)
class ReversibleBackupMeta:
    """可逆恢复元数据（供写回阶段写入 ``XL_TRANSLATOR`` XDATA）。"""

    marker_kind: Literal["cluster_replaced", "cluster_sidecar_ref"]
    block_id: str
    source_entity_ids: tuple[int, ...]
    original_bbox: Box
    original_texts: tuple[tuple[int, str], ...]
    in_frame_untouched: bool


@dataclass(frozen=True)
class NoteBlockLayoutPlan:
    """单个说明块的最终排布决策与生成坐标。"""

    block_id: str
    mode_requested: NotesLayoutMode
    selected_candidate: CandidateKey
    style: StyleKind
    placement: PlacementKind
    migrated_outside: bool
    outside_side: str
    display_mode: DisplayMode
    height_ratio: float
    collisions: int
    cols: int
    anti_waterfall_split: bool
    reason: str
    score: TrialScoreBreakdown | None
    placed_items: tuple[PlacedTextItem, ...]
    index_tag: PlacedTextItem | None
    panel_bbox: Box | None
    recommended_layer: str
    backup_meta: ReversibleBackupMeta
    trials: dict[str, TrialEvaluation]


@dataclass(frozen=True)
class NotesLayoutSummary:
    """全图设计说明排版统计摘要（供前端完成横幅与报告展示）。"""

    total_blocks: int
    in_frame_dual_column: int
    in_frame_interleaved: int
    outside_sidecar: int
    migrated_from_manual: int
    zero_collision_all: bool
    min_height_ratio: float
    outside_sides_used: tuple[str, ...]
    needs_print_window_notice: bool
    banner_message_zh: str


@dataclass(frozen=True)
class NotesLayoutResult:
    """``plan_bilingual_note_blocks`` 顶层返回值。"""

    plans: tuple[NoteBlockLayoutPlan, ...]
    summary: NotesLayoutSummary


# ── Stage 1：单行 TEXT 空间聚类与续行合并 ─────────────────────────


def _union_boxes(boxes: Sequence[Box]) -> Box:
    return (
        min(b[0] for b in boxes),
        max(b[1] for b in boxes),
        min(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _local_box(box: Box, rotation: float) -> Box:
    if abs(rotation % 360.0) < 1e-6:
        return box
    x0, x1, y0, y1 = box
    pts = [
        to_local(x0, y0, rotation),
        to_local(x1, y0, rotation),
        to_local(x0, y1, rotation),
        to_local(x1, y1, rotation),
    ]
    return (
        min(p[0] for p in pts),
        max(p[0] for p in pts),
        min(p[1] for p in pts),
        max(p[1] for p in pts),
    )


def _local_segments(segments: Sequence[Segment], rotation: float) -> list[Segment]:
    if not segments:
        return []
    if abs(rotation % 360.0) < 1e-6:
        return list(segments)
    angle = math.radians(rotation)
    cos_r, sin_r = math.cos(angle), math.sin(angle)
    return [
        (
            x1 * cos_r + y1 * sin_r,
            -x1 * sin_r + y1 * cos_r,
            x2 * cos_r + y2 * sin_r,
            -x2 * sin_r + y2 * cos_r,
        )
        for x1, y1, x2, y2 in segments
    ]


class _HorizontalLines:
    """一组线段里的水平线，按高度排好：查「两行文字之间有没有横线」时只看夹在中间的那几条。

    以前每对相邻的两行都把全图所有线段过一遍，线多的图（市政、钢结构）光这一步就要几十秒。
    挑水平线的条件、判断相交的算法和以前逐条比较的写法完全一样，只是先按 y 二分缩小范围。
    """

    __slots__ = ("lines", "ys")

    def __init__(self, local_segs: Sequence[Segment]) -> None:
        lines: list[tuple[float, float, float]] = []
        for x1, y1, x2, y2 in local_segs:
            seg_len = abs(x2 - x1)
            if seg_len <= 1e-6 or abs(y1 - y2) > 1e-5 * max(seg_len, 1.0):
                continue
            if math.isnan(y1):  # NaN 的高度落不进任何范围，以前也从不算数
                continue
            sx0, sx1 = (x1, x2) if x1 <= x2 else (x2, x1)
            lines.append((y1, sx0, sx1))
        lines.sort(key=lambda line: line[0])
        self.lines = lines
        self.ys = [line[0] for line in lines]

    def crosses(self, low_y: float, high_y: float, check_left: float, check_right: float) -> bool:
        lines = self.lines
        for index in range(bisect.bisect_left(self.ys, low_y), bisect.bisect_right(self.ys, high_y)):
            _y, sx0, sx1 = lines[index]
            if sx0 <= check_right and sx1 >= check_left:
                return True
        return False


def _crossed_by_horizontal_line(
    local_segs: Sequence[Segment] | _HorizontalLines,
    upper: Box,
    lower: Box,
    ref_h: float,
) -> bool:
    """判断上下两行文字之间是否被水平表格格线隔断。

    ``local_segs`` 可以先包成 :class:`_HorizontalLines`（同一组反复查时快得多），结果一样。
    """
    low_y = lower[3] - 0.08 * ref_h
    high_y = upper[2] + 0.08 * ref_h
    if low_y >= high_y:
        low_y, high_y = min(lower[3], upper[2]), max(lower[3], upper[2])
    span_left = min(upper[0], lower[0])
    span_right = max(upper[1], lower[1])
    overlap_left = max(upper[0], lower[0])
    overlap_right = min(upper[1], lower[1])
    check_left = overlap_left if overlap_left < overlap_right else span_left
    check_right = overlap_right if overlap_left < overlap_right else span_right
    lines = local_segs if isinstance(local_segs, _HorizontalLines) else _HorizontalLines(local_segs)
    return lines.crosses(low_y, high_y, check_left, check_right)


def _crossed_by_vertical_line(
    local_segs: Sequence[Segment],
    left_box: Box,
    right_box: Box,
    ref_h: float,
) -> bool:
    """判断同行左右两段文字之间是否被竖向表格格线隔断。"""
    low_x = left_box[1] - 0.05 * ref_h
    high_x = right_box[0] + 0.05 * ref_h
    band_bot = max(left_box[2], right_box[2])
    band_top = min(left_box[3], right_box[3])
    if band_bot > band_top:
        band_bot = min(left_box[2], right_box[2])
        band_top = max(left_box[3], right_box[3])
    for x1, y1, x2, y2 in local_segs:
        seg_len = abs(y2 - y1)
        if seg_len <= 1e-6 or abs(x1 - x2) > 1e-5 * max(seg_len, 1.0):
            continue
        if low_x <= x1 <= high_x:
            sy0, sy1 = (y1, y2) if y1 <= y2 else (y2, y1)
            if sy0 <= band_top and sy1 >= band_bot:
                return True
    return False


def _parse_clause_start(text: str) -> tuple[str, int | None]:
    """解析条款起始前缀标记与数字序号，非条款起始行返回 ``("", None)``。"""
    stripped = text.strip()
    if not stripped:
        return "", None
    num_match = _NUMBERED_CLAUSE_RE.match(stripped)
    if num_match:
        marker = num_match.group(0).strip()
        # 排除紧跟小数位的纯数字（如 `0.45mm` 已被正则过滤，这里再校验序号合理范围）
        raw_num = num_match.group("paren_num") or num_match.group("num")
        num_val = int(raw_num) if raw_num and raw_num.isdigit() else None
        if num_val is not None and 1 <= num_val <= 200:
            return marker, num_val
    other_match = _OTHER_CLAUSE_START_RE.match(stripped)
    if other_match:
        return other_match.group(0).strip(), None
    return "", None


def _is_note_heading(text: str) -> bool:
    """判断是否为说明块标题行（无数字条款前缀，带说明/NOTES 关键词或冒号结尾）。"""
    stripped = text.strip()
    if not stripped or len(stripped) > 64:
        return False
    marker, num = _parse_clause_start(stripped)
    if marker or num is not None:
        return False
    if _INLINE_DOTTED_KV_RE.match(stripped):
        return False
    if _HEADING_KEYWORDS_RE.search(stripped):
        return True
    return stripped.endswith((":", "：")) and len(stripped) <= 28


def _join_continuation(prev_text: str, cont_text: str) -> str:
    """智能拼接续行：中文无空格无缝拼接（消「不利影/响」断词），拉丁语自动补单空格。"""
    left = prev_text.rstrip()
    right = cont_text.lstrip()
    if not left:
        return right
    if not right:
        return left
    left_disp = cad_display_text(left).rstrip()
    right_disp = cad_display_text(right).lstrip()
    last_ch = left_disp[-1] if left_disp else left[-1]
    first_ch = right_disp[0] if right_disp else right[0]
    if _CJK_NO_SPACE_RE.match(last_ch) or _CJK_NO_SPACE_RE.match(first_ch):
        return f"{left}{right}"
    return f"{left} {right}"


def _parse_inline_kv(text: str) -> tuple[bool, str, str]:
    """识别行内引导点线键值格式（如 ``- Radiers : ....... 5cm``）。"""
    match = _INLINE_DOTTED_KV_RE.match(text.strip())
    if not match:
        return False, "", ""
    key = match.group("key").strip()
    val = match.group("val").strip()
    if not key or not val:
        return False, "", ""
    return True, key, val


def _is_short_kv_value(text: str) -> bool:
    """判断独立右列文字是否为同行紧邻短数值/规格项（如 ``1 KN/m²``、``5cm``、``C25/30``）。"""
    stripped = text.strip()
    if not stripped or len(stripped) > 24:
        return False
    return bool(_SHORT_KV_VALUE_RE.match(stripped))


def _pair_right_kv_values(
    items: Sequence[NoteTextItem],
    local_boxes: Mapping[int, Box],
    local_segs: Sequence[Segment],
    height_tolerance: float,
) -> tuple[dict[int, NoteTextItem], set[int]]:
    """识别同行右侧紧邻短数值项，将其与左侧说明描述锚定配对。"""
    paired: dict[int, NoteTextItem] = {}
    consumed_right_ids: set[int] = set()

    ordered = sorted(items, key=lambda it: (-local_boxes[it.entity_id][3], local_boxes[it.entity_id][0]))
    # 右侧短数值只可能是 _is_short_kv_value 为真的那些，且必须和左侧那行上下有重叠：
    # 先挑出来按顶边排好，每行只看顶边落在 [本行底边, 本行顶边 + 最高字框] 里的那一段。
    # 以前每行都把整组文字挨个比一遍，标高、编号成千上万的总图要几十秒。
    short_flags = {it.entity_id: _is_short_kv_value(it.text) for it in ordered}
    shorts = [it for it in ordered if short_flags[it.entity_id]]
    short_neg_tops = [-local_boxes[it.entity_id][3] for it in shorts]
    short_spans = [local_boxes[it.entity_id][3] - local_boxes[it.entity_id][2] for it in shorts]
    windowed = all(math.isfinite(v) for v in (*short_neg_tops, *short_spans))
    tallest = max(short_spans, default=0.0)
    for left_it in ordered:
        if left_it.entity_id in consumed_right_ids:
            continue
        left_text = left_it.text.strip()
        if not left_text or short_flags[left_it.entity_id]:
            continue
        lb = local_boxes[left_it.entity_id]
        lh = left_it.height
        left_w = max(lb[1] - lb[0], lh)
        best_right: NoteTextItem | None = None
        best_dx = math.inf
        scan = shorts
        if windowed and math.isfinite(lb[2]) and math.isfinite(lb[3]):
            slack = 1e-9 * (1.0 + abs(lb[2]) + abs(lb[3]) + tallest)
            lo = bisect.bisect_left(short_neg_tops, -(lb[3] + tallest) - slack)
            hi = bisect.bisect_right(short_neg_tops, -lb[2] + slack)
            scan = shorts[lo:hi]
        for cand in scan:
            if cand.entity_id == left_it.entity_id or cand.entity_id in consumed_right_ids:
                continue
            if abs(cand.height - lh) / max(lh, 1e-9) > height_tolerance:
                continue
            rb = local_boxes[cand.entity_id]
            dx = rb[0] - lb[1]
            if dx <= -0.1 * lh or dx > max(25.0 * lh, 2.0 * left_w):
                continue
            v_overlap = min(lb[3], rb[3]) - max(lb[2], rb[2])
            if v_overlap < 0.45 * min(lb[3] - lb[2], rb[3] - rb[2]):
                continue
            if _crossed_by_vertical_line(local_segs, lb, rb, lh):
                continue
            # 确认左侧行具备说明键值特征（以 - / • / : 开头结尾，或较长描述文本）
            is_kv_desc = (
                left_text.startswith(("-", "–", "•", "·"))
                or left_text.endswith((":", "：", "."))
                or len(cad_display_text(left_text).replace(" ", "")) >= 8
            )
            if not is_kv_desc:
                continue
            if dx < best_dx:
                best_dx = dx
                best_right = cand
        if best_right is not None:
            paired[left_it.entity_id] = best_right
            consumed_right_ids.add(best_right.entity_id)
    return paired, consumed_right_ids


def _pair_row_tails(
    items: Sequence[NoteTextItem],
    local_boxes: Mapping[int, Box],
    height_tolerance: float,
    skip: Collection[int],
) -> tuple[dict[int, NoteTextItem], set[int]]:
    """编号条款同一行右边被图例小方框隔开的后半句（「7.图中 ▨ 表示门、窗…」）：接回这一条。

    只接左边以数字序号开头、右边不带序号的；两段隔不到 6 个字高、上下重叠。以前后半句不在说明块里，
    单独翻一条挤在方框上面，前半句整条译文也缺了这半句。"""
    tails: dict[int, NoteTextItem] = {}
    consumed: set[int] = set()
    pool = [it for it in items if it.entity_id not in skip and str(it.text or "").strip()]
    # 按中线排好，每条只看上下一个字高以内的（总图里「1.200」这类标高成千上万，不能两两比）。
    pool.sort(key=lambda it: (local_boxes[it.entity_id][2] + local_boxes[it.entity_id][3]) / 2)
    mids = [(local_boxes[it.entity_id][2] + local_boxes[it.entity_id][3]) / 2 for it in pool]
    if not all(math.isfinite(v) for v in mids):
        return tails, consumed
    for left_it in pool:
        if _parse_clause_start(left_it.text)[1] is None:
            continue
        lb = local_boxes[left_it.entity_id]
        lh = left_it.height
        middle = (lb[2] + lb[3]) / 2
        lo = bisect.bisect_left(mids, middle - 1.2 * lh)
        hi = bisect.bisect_right(mids, middle + 1.2 * lh)
        best: NoteTextItem | None = None
        best_dx = math.inf
        for cand in pool[lo:hi]:
            if cand.entity_id == left_it.entity_id or cand.entity_id in consumed:
                continue
            if abs(cand.height - lh) / max(lh, 1e-9) > height_tolerance or _parse_clause_start(cand.text)[0]:
                continue
            rb = local_boxes[cand.entity_id]
            dx = rb[0] - lb[1]
            if dx < -0.1 * lh or dx > 6.0 * lh:
                continue
            if min(lb[3], rb[3]) - max(lb[2], rb[2]) < 0.45 * min(lb[3] - lb[2], rb[3] - rb[2]):
                continue
            if dx < best_dx:
                best, best_dx = cand, dx
        if best is not None:
            tails[left_it.entity_id] = best
            consumed.add(best.entity_id)
    return tails, consumed


def _row_heading(
    first: NoteTextItem, pool: Sequence[NoteTextItem], local_boxes: Mapping[int, Box],
) -> NoteTextItem | None:
    """说明块第一条左边同一行的标题（「说明:  1.图中…」）：算这块的标题，不单独翻。"""
    fb = local_boxes[first.entity_id]
    h = first.height
    best: NoteTextItem | None = None
    for cand in pool:
        if cand.entity_id == first.entity_id or not _is_note_heading(cand.text):
            continue
        cb = local_boxes[cand.entity_id]
        gap = fb[0] - cb[1]
        if gap < -0.1 * h or gap > 8.0 * h or not 0.6 <= cand.height / max(h, 1e-9) <= 1.6:
            continue
        if min(fb[3], cb[3]) - max(fb[2], cb[2]) < 0.45 * min(fb[3] - fb[2], cb[3] - cb[2]):
            continue
        if best is None or cb[1] > local_boxes[best.entity_id][1]:
            best = cand
    return best


class _LeftAlignedCandidates:
    """逐列聚类时按顺序取「可能左对齐」的候选，跳过注定被左对齐检查刷掉的文字。

    以前每个种子都把同组文字从头扫到尾，标高、编号成千上万的总图要几十秒到几分钟。
    原循环里左边界差超过容差、或顶边比种子底边高出 0.05h 以上的文字只会被 ``continue``，
    不改变任何状态；这里只按原来的先后顺序交出其余的文字，再由原来的判定逐个检查，结果一样。
    列往左扩时（``widen_to``）把新落进左边界范围、排在后面的文字补进来。
    """

    __slots__ = ("_items", "_neg_tops", "_lefts", "_by_left", "_usable")

    def __init__(self, items: Sequence[NoteTextItem], local_boxes: Mapping[int, Box]) -> None:
        self._items = list(items)
        self._neg_tops = [-local_boxes[it.entity_id][3] for it in self._items]
        lefts = [local_boxes[it.entity_id][0] for it in self._items]
        self._usable = all(math.isfinite(v) for v in (*self._neg_tops, *lefts))
        order = sorted(range(len(self._items)), key=lambda pos: lefts[pos])
        self._lefts = [lefts[pos] for pos in order]
        self._by_left = order

    def stream(self, seed_box: Box, ref_h: float, tolerance: float) -> _AlignedStream:
        return _AlignedStream(self, seed_box, ref_h, tolerance)


class _AlignedStream:
    __slots__ = ("_owner", "_heap", "_tolerance", "_covered_low", "_last", "_plain", "_first")

    def __init__(self, owner: _LeftAlignedCandidates, seed_box: Box, ref_h: float, tolerance: float) -> None:
        self._owner = owner
        self._tolerance = tolerance
        self._last = -1
        self._first = 0
        self._heap: list[int] = []
        self._covered_low = math.inf
        self._plain = not (
            owner._usable and all(math.isfinite(v) for v in (seed_box[0], seed_box[2], ref_h, tolerance))
        )
        if self._plain:
            return
        limit = seed_box[2] + 0.05 * ref_h
        limit += 1e-9 * (1.0 + abs(seed_box[2]) + abs(ref_h))
        self._first = bisect.bisect_left(owner._neg_tops, -limit)
        slack = 1e-9 * (1.0 + abs(seed_box[0]) + abs(tolerance))
        low = seed_box[0] - tolerance - slack
        high = seed_box[0] + tolerance + slack
        lo = bisect.bisect_left(owner._lefts, low)
        hi = bisect.bisect_right(owner._lefts, high)
        self._heap = [pos for pos in owner._by_left[lo:hi] if pos >= self._first]
        heapq.heapify(self._heap)
        self._covered_low = low

    def widen_to(self, base_left: float) -> None:
        if self._plain:
            return
        slack = 1e-9 * (1.0 + abs(base_left) + abs(self._tolerance))
        low = base_left - self._tolerance - slack
        if low >= self._covered_low:
            return
        owner = self._owner
        lo = bisect.bisect_left(owner._lefts, low)
        hi = bisect.bisect_left(owner._lefts, self._covered_low)
        for pos in owner._by_left[lo:hi]:
            if pos > self._last:
                heapq.heappush(self._heap, pos)
        self._covered_low = low

    def __iter__(self) -> Iterator[NoteTextItem]:
        items = self._owner._items
        if self._plain:
            for pos, item in enumerate(items):
                self._last = pos
                yield item
            return
        while self._heap:
            pos = heapq.heappop(self._heap)
            self._last = pos
            yield items[pos]


@dataclass
class _RawColumn:
    items: list[NoteTextItem]
    local_boxes: list[Box]
    dominant_height: float
    dominant_width_factor: float
    font_class: str
    title_text: str
    title_entity_ids: tuple[int, ...]
    clauses: list[NoteClause]
    line_pitch: float
    local_bbox: Box
    world_bbox: Box

    @property
    def first_clause_number(self) -> int | None:
        for c in self.clauses:
            if c.clause_number is not None:
                return c.clause_number
        return None

    @property
    def last_clause_number(self) -> int | None:
        for c in reversed(self.clauses):
            if c.clause_number is not None:
                return c.clause_number
        return None


def _build_raw_column(
    col_items: list[NoteTextItem],
    local_box_map: Mapping[int, Box],
    kv_pairs: Mapping[int, NoteTextItem],
    row_tails: Mapping[int, NoteTextItem] | None = None,
) -> _RawColumn:
    """将一列有序单行 TEXT 解析为标题 + 续行合并后的条款列表。"""
    heights = [it.height for it in col_items]
    wfs = [it.width_factor for it in col_items]
    dom_h = float(statistics.median(heights))
    dom_wf = float(statistics.median(wfs))
    font_class = col_items[0].font_class

    pitches: list[float] = []
    for upper, lower in itertools.pairwise(col_items):
        ub = local_box_map[upper.entity_id]
        lb = local_box_map[lower.entity_id]
        pitch = ub[3] - lb[3]
        if pitch > 0:
            pitches.append(pitch)
    line_pitch = float(statistics.median(pitches)) if pitches else dom_h * 1.8

    col_left = min(local_box_map[it.entity_id][0] for it in col_items)
    # 判断整列是否普遍带条款序号/项目符号（影响无序号行的续行归属策略）
    marker_hits = sum(1 for it in col_items if _parse_clause_start(it.text)[0])
    has_structured_markers = marker_hits >= 2

    title_text = ""
    title_ids: list[int] = []
    clause_builders: list[dict[str, object]] = []

    row_tails = row_tails or {}
    for idx, it in enumerate(col_items):
        text = it.text.strip()
        if not text:
            continue
        tail = row_tails.get(it.entity_id)
        if tail is not None:
            text = _join_continuation(text, tail.text)
        right_kv = kv_pairs.get(it.entity_id)
        inline_kv, inline_key, inline_val = _parse_inline_kv(text)
        is_kv = bool(right_kv is not None or inline_kv)
        marker, clause_num = _parse_clause_start(text)
        it_box = it.bbox
        it_lbox = local_box_map[it.entity_id]

        # 标题行识别（仅在首个条款出现前）
        if idx == 0 and not clause_builders and _is_note_heading(text) and not is_kv:
            title_text = text
            title_ids.append(it.entity_id)
            continue

        # 决定开新条款还是续行合并到上一条款
        starts_new = False
        if not clause_builders or marker or is_kv:
            starts_new = True
        elif not has_structured_markers:
            # 无序号说明块：若上一行以句末标点结束且本行未缩进，则另起一条；否则视为续行
            prev_text = str(clause_builders[-1]["source_text"]).rstrip()
            prev_disp = cad_display_text(prev_text).rstrip()
            indented = (it_lbox[0] - col_left) > 0.25 * dom_h
            if prev_disp and prev_disp[-1] in _SENTENCE_END_PUNCT and not indented:
                starts_new = True

        if starts_new:
            entity_ids_list = [it.entity_id]
            boxes_list = [it_box]
            if tail is not None:
                entity_ids_list.append(tail.entity_id)
                boxes_list.append(tail.bbox)
            kv_key = ""
            kv_val = ""
            kv_val_id: int | None = None
            kv_val_box: Box | None = None
            full_text = text
            if right_kv is not None:
                kv_key = text
                kv_val = right_kv.text.strip()
                kv_val_id = right_kv.entity_id
                kv_val_box = right_kv.bbox
                entity_ids_list.append(right_kv.entity_id)
                boxes_list.append(right_kv.bbox)
                full_text = f"{kv_key} : {kv_val}" if not kv_key.endswith((":", "：")) else f"{kv_key} {kv_val}"
            elif inline_kv:
                kv_key = inline_key
                kv_val = inline_val
            clause_builders.append(
                {
                    "source_text": full_text,
                    "entity_ids": entity_ids_list,
                    "boxes": boxes_list,
                    "marker": marker,
                    "clause_number": clause_num,
                    "is_kv_dotted": is_kv,
                    "kv_key": kv_key,
                    "kv_value": kv_val,
                    "kv_value_entity_id": kv_val_id,
                    "kv_value_bbox": kv_val_box,
                    "line_count": 1,
                }
            )
        else:
            prev = clause_builders[-1]
            prev["source_text"] = _join_continuation(str(prev["source_text"]), text)
            prev_ids = prev["entity_ids"]
            assert isinstance(prev_ids, list)
            prev_ids.append(it.entity_id)
            prev_boxes = prev["boxes"]
            assert isinstance(prev_boxes, list)
            prev_boxes.append(it_box)
            if tail is not None:
                prev_ids.append(tail.entity_id)
                prev_boxes.append(tail.bbox)
            prev["line_count"] = int(str(prev["line_count"])) + 1

    clauses: list[NoteClause] = []
    for c_idx, builder in enumerate(clause_builders):
        c_boxes = builder["boxes"]
        c_ids = builder["entity_ids"]
        assert isinstance(c_boxes, list) and isinstance(c_ids, list)
        clauses.append(
            NoteClause(
                index=c_idx,
                source_text=str(builder["source_text"]),
                entity_ids=tuple(c_ids),
                bbox=_union_boxes(c_boxes),
                marker=str(builder["marker"]),
                clause_number=builder["clause_number"] if isinstance(builder["clause_number"], int) else None,
                is_kv_dotted=bool(builder["is_kv_dotted"]),
                kv_key=str(builder["kv_key"]),
                kv_value=str(builder["kv_value"]),
                kv_value_entity_id=(
                    builder["kv_value_entity_id"] if isinstance(builder["kv_value_entity_id"], int) else None
                ),
                kv_value_bbox=builder["kv_value_bbox"] if isinstance(builder["kv_value_bbox"], tuple) else None,
                line_count=int(str(builder["line_count"])),
            )
        )

    all_local_boxes = [local_box_map[it.entity_id] for it in col_items]
    all_world_boxes = [it.bbox for it in col_items]
    for it in col_items:
        for extra in (kv_pairs.get(it.entity_id), row_tails.get(it.entity_id)):
            if extra is not None:
                all_local_boxes.append(local_box_map[extra.entity_id])
                all_world_boxes.append(extra.bbox)

    return _RawColumn(
        items=col_items,
        local_boxes=all_local_boxes,
        dominant_height=dom_h,
        dominant_width_factor=dom_wf,
        font_class=font_class,
        title_text=title_text,
        title_entity_ids=tuple(title_ids),
        clauses=clauses,
        line_pitch=line_pitch,
        local_bbox=_union_boxes(all_local_boxes),
        world_bbox=_union_boxes(all_world_boxes),
    )


def _passes_note_block_threshold(
    entity_count: int,
    clauses: Sequence[NoteClause],
    *,
    min_entities: int,
    min_clauses: int,
    min_avg_chars: float,
) -> bool:
    """校验说明块成块门槛，严防把轴号、短构件标号、配筋标注误聚为设计说明。"""
    if entity_count < min_entities or len(clauses) < min_clauses:
        return False
    char_counts: list[int] = []
    natural_clauses = 0
    for clause in clauses:
        display = cad_display_text(clause.source_text)
        compact = "".join(ch for ch in display if not ch.isspace())
        char_counts.append(len(compact))
        # 剥离 CAD 控制码后检查是否含自然语言词，排除纯配筋/轴号/标高串
        stripped = strip_cad_controls(clause.source_text)
        if has_translatable_cad_content(clause.source_text) and len(stripped.strip()) >= 4:
            natural_clauses += 1
    avg_chars = sum(char_counts) / max(len(char_counts), 1)
    if avg_chars < min_avg_chars:
        return False
    return natural_clauses >= max(2, math.ceil(len(clauses) * 0.6))


def cluster_note_blocks(
    items: Sequence[NoteTextItem],
    segments: Sequence[Segment] = (),
    *,
    block_ref_counts: Mapping[str, int] | None = None,
    height_tolerance: float = 0.15,
    left_tolerance_factor: float = 1.5,
    max_gap_factor: float = 2.5,
    min_entities: int = 4,
    min_clauses: int = 3,
    min_avg_chars: float = 8.0,
    check_stop: Callable[[], None] | None = None,
) -> list[NoteBlock]:
    """将单行 ``TEXT`` 按空间位置聚类为逻辑设计说明块，自动合并续行与连续相邻多栏。

    ``check_stop`` 每组文字开始时和逐列聚类中定期调用（抛异常即中止）。
    """
    text_items = [
        it
        for it in items
        if it.entity_type.upper() == "TEXT" and it.height > 0 and str(it.text or "").strip()
    ]
    if not text_items:
        return []

    # 1. 按容器 + 旋转角分组（容差 ±1°）
    groups: dict[tuple[tuple[str, str], int], list[NoteTextItem]] = {}
    for it in text_items:
        rot_bucket = round(it.rotation % 360.0) % 360
        groups.setdefault((it.container, rot_bucket), []).append(it)

    all_blocks: list[NoteBlock] = []
    block_seq = 0
    # 每个文字方向只取在该方向上可能横平竖直的线（判横竖的容差是 1e-5），结果与全取一样。
    directions = SegmentDirections(segments, slope_tolerance=1e-5)

    for (container, rot_bucket), group_items in sorted(groups.items()):
        if check_stop is not None:
            check_stop()
        if len(group_items) < min_entities:
            continue
        rotation = float(rot_bucket)
        local_segs = _local_segments(directions.axis_aligned(rotation), rotation)
        horizontal_lines = _HorizontalLines(local_segs)
        local_box_map = {it.entity_id: _local_box(it.bbox, rotation) for it in group_items}

        # 2. 预配对同行右侧短数值键值项（防丢失或拆散键值说明）
        kv_pairs, consumed_right_ids = _pair_right_kv_values(
            group_items, local_box_map, local_segs, height_tolerance
        )
        row_tails, consumed_tail_ids = _pair_row_tails(
            group_items, local_box_map, height_tolerance, consumed_right_ids
        )
        consumed_right_ids = consumed_right_ids | consumed_tail_ids
        col_candidates = [it for it in group_items if it.entity_id not in consumed_right_ids]
        col_candidates.sort(key=lambda it: (-local_box_map[it.entity_id][3], local_box_map[it.entity_id][0]))

        # 3. 逐列垂直聚类
        used: set[int] = set()
        columned: set[int] = set()
        raw_columns: list[_RawColumn] = []
        aligned = _LeftAlignedCandidates(col_candidates, local_box_map)
        for seed_no, seed in enumerate(col_candidates):
            if check_stop is not None and seed_no % 2000 == 0:
                check_stop()
            if seed.entity_id in used:
                continue
            seed_box = local_box_map[seed.entity_id]
            ref_h = seed.height
            base_left = seed_box[0]
            col = [seed]
            used.add(seed.entity_id)

            stream = aligned.stream(seed_box, ref_h, left_tolerance_factor * ref_h)
            for cand in stream:
                if cand.entity_id in used:
                    continue
                if abs(cand.height - ref_h) / max(ref_h, 1e-9) > height_tolerance:
                    continue
                cand_box = local_box_map[cand.entity_id]
                # 左对齐容差 <= 1.5h（吸收续行微缩进）
                if abs(cand_box[0] - base_left) > left_tolerance_factor * ref_h:
                    continue
                prev_box = local_box_map[col[-1].entity_id]
                gap = prev_box[2] - cand_box[3]
                # 跳过与当前末行同一水平线的文字（可能是另一栏）
                if gap < -0.05 * ref_h:
                    continue
                if gap > max_gap_factor * ref_h:
                    # 候选已按 top 降序排列，后续只会更低，直接结束本列搜索
                    break
                if _crossed_by_horizontal_line(horizontal_lines, prev_box, cand_box, ref_h):
                    break
                col.append(cand)
                used.add(cand.entity_id)
                base_left = min(base_left, cand_box[0])
                stream.widen_to(base_left)

            if len(col) >= 2:
                if not _is_note_heading(col[0].text):
                    heading = _row_heading(
                        col[0], [it for it in col_candidates if it.entity_id not in columned], local_box_map,
                    )
                    if heading is not None:
                        col.insert(0, heading)
                        used.add(heading.entity_id)
                columned.update(it.entity_id for it in col)
                raw_columns.append(_build_raw_column(col, local_box_map, kv_pairs, row_tails))

        # 4. 原生相邻多栏连续编号合并（如左栏止于 6.、右栏起于 7.）
        raw_columns.sort(key=lambda c: (c.local_bbox[0], -c.local_bbox[3]))
        merged_groups: list[list[_RawColumn]] = []
        col_used: set[int] = set()
        for i, left_col in enumerate(raw_columns):
            if i in col_used:
                continue
            chain = [left_col]
            col_used.add(i)
            while True:
                tail = chain[-1]
                last_num = tail.last_clause_number
                if last_num is None:
                    break
                tail_h = tail.dominant_height
                tail_w = max(tail.local_bbox[1] - tail.local_bbox[0], tail_h)
                best_j: int | None = None
                best_dx = math.inf
                for j, right_col in enumerate(raw_columns):
                    if j in col_used:
                        continue
                    if right_col.first_clause_number != last_num + 1:
                        continue
                    if abs(right_col.dominant_height - tail_h) / max(tail_h, 1e-9) > height_tolerance:
                        continue
                    dx = right_col.local_bbox[0] - tail.local_bbox[1]
                    if dx <= -0.2 * tail_h or dx > max(20.0 * tail_h, 1.5 * tail_w):
                        continue
                    top_diff = abs(right_col.local_bbox[3] - tail.local_bbox[3])
                    v_overlap = min(tail.local_bbox[3], right_col.local_bbox[3]) - max(
                        tail.local_bbox[2], right_col.local_bbox[2]
                    )
                    min_h_span = min(
                        tail.local_bbox[3] - tail.local_bbox[2],
                        right_col.local_bbox[3] - right_col.local_bbox[2],
                    )
                    if top_diff > 4.0 * tail_h and v_overlap < 0.4 * max(min_h_span, tail_h):
                        continue
                    if dx < best_dx:
                        best_dx = dx
                        best_j = j
                if best_j is None:
                    break
                chain.append(raw_columns[best_j])
                col_used.add(best_j)
            merged_groups.append(chain)

        # 5. 校验成块门槛并生成 NoteBlock
        ref_count = 1
        if container[0] == "BLOCK" and block_ref_counts is not None:
            ref_count = max(1, int(block_ref_counts.get(container[1], 1)))

        for chain in merged_groups:
            total_lines = sum(len(c.items) for c in chain)
            merged_clauses: list[NoteClause] = []
            for col in chain:
                for clause in col.clauses:
                    merged_clauses.append(
                        NoteClause(
                            index=len(merged_clauses),
                            source_text=clause.source_text,
                            entity_ids=clause.entity_ids,
                            bbox=clause.bbox,
                            marker=clause.marker,
                            clause_number=clause.clause_number,
                            is_kv_dotted=clause.is_kv_dotted,
                            kv_key=clause.kv_key,
                            kv_value=clause.kv_value,
                            kv_value_entity_id=clause.kv_value_entity_id,
                            kv_value_bbox=clause.kv_value_bbox,
                            translated_text=clause.translated_text,
                            translated_kv_key=clause.translated_kv_key,
                            line_count=clause.line_count,
                        )
                    )
            if not _passes_note_block_threshold(
                total_lines,
                merged_clauses,
                min_entities=min_entities,
                min_clauses=min_clauses,
                min_avg_chars=min_avg_chars,
            ):
                continue

            block_seq += 1
            title_text = next((c.title_text for c in chain if c.title_text), "")
            title_ids = tuple(eid for c in chain for eid in c.title_entity_ids)
            all_entity_ids: list[int] = list(title_ids)
            for clause in merged_clauses:
                all_entity_ids.extend(clause.entity_ids)
            dom_h = float(statistics.median([it.height for c in chain for it in c.items]))
            dom_wf = float(statistics.median([it.width_factor for c in chain for it in c.items]))
            pitches = [c.line_pitch for c in chain if c.line_pitch > 0]
            all_blocks.append(
                NoteBlock(
                    block_id=f"N{block_seq}",
                    container=container,
                    rotation=rotation,
                    dominant_height=dom_h,
                    dominant_width_factor=dom_wf,
                    font_class=chain[0].font_class,
                    bbox=_union_boxes([c.world_bbox for c in chain]),
                    title_text=title_text,
                    title_entity_ids=title_ids,
                    clauses=tuple(merged_clauses),
                    entity_ids=tuple(dict.fromkeys(all_entity_ids)),
                    column_count_original=len(chain),
                    block_ref_count=ref_count,
                    line_pitch=float(statistics.median(pitches)) if pitches else dom_h * 1.8,
                    layer=chain[0].items[0].layer,
                    style=chain[0].items[0].style,
                )
            )

    return all_blocks


# ── Stage 2：空间探测、碰撞检测与四模式试排评分器 ──────────────────


def _boxes_overlap(a: Box, b: Box, tol: float = 1e-6) -> bool:
    return a[0] < b[1] - tol and a[1] > b[0] + tol and a[2] < b[3] - tol and a[3] > b[2] + tol


def _box_inside(inner: Box, outer: Box, tol: float = 1e-6) -> bool:
    return (
        inner[0] >= outer[0] - tol
        and inner[1] <= outer[1] + tol
        and inner[2] >= outer[2] - tol
        and inner[3] <= outer[3] + tol
    )


def _intersect_boxes(boxes: Sequence[Box]) -> Box | None:
    if not boxes:
        return None
    left = max(b[0] for b in boxes)
    right = min(b[1] for b in boxes)
    bottom = max(b[2] for b in boxes)
    top = min(b[3] for b in boxes)
    if left >= right - 1e-6 or bottom >= top - 1e-6:
        return None
    return (left, right, bottom, top)


def _count_collisions(
    placed_boxes: Sequence[Box],
    obstacle_boxes: Sequence[Box],
    obstacle_segments: Sequence[Segment],
    boundary: Box | None = None,
) -> int:
    """精确统计与外部障碍物包围盒、几何线段及边界框的碰撞次数。"""
    collisions = 0
    for box in placed_boxes:
        if boundary is not None and not _box_inside(box, boundary):
            collisions += 1
        for obs in obstacle_boxes:
            if _boxes_overlap(box, obs):
                collisions += 1
        for seg in obstacle_segments:
            if clip_segment(seg, box[0], box[2], box[1], box[3]) is not None:
                collisions += 1
    return collisions


def _probe_free_rects(block: NoteBlock, ctx: BlockSpaceContext) -> list[CandidateRect]:
    """当调用方未直接提供 ``candidate_rects`` 时，在 ``sheet_inner_rect`` 内自动探测可用自由矩形。"""
    if ctx.candidate_rects:
        return list(ctx.candidate_rects)
    inner = ctx.sheet_inner_rect
    if inner is None:
        return [CandidateRect(bbox=block.bbox, label="original_bbox")]

    bl, br, bb, bt = block.bbox
    sl, sr, sb, st = inner
    obs_boxes = list(ctx.obstacle_boxes)
    # 将线段转为薄包围盒辅助边界收敛（严格碰撞复核仍用精确 _clip）
    for x1, y1, x2, y2 in ctx.obstacle_segments:
        obs_boxes.append((min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)))

    def expand_hv(seed: Box) -> Box:
        l0, r0, b0, t0 = seed
        # 先水平扩宽
        right = sr
        left = sl
        for ob in obs_boxes:
            if ob[2] < t0 - 1e-6 and ob[3] > b0 + 1e-6:
                if ob[0] >= r0 - 1e-6:
                    right = min(right, ob[0])
                elif ob[1] <= l0 + 1e-6:
                    left = max(left, ob[1])
        # 再在扩宽后的水平带内上下扩展
        top = st
        bottom = sb
        for ob in obs_boxes:
            if ob[0] < right - 1e-6 and ob[1] > left + 1e-6:
                if ob[2] >= t0 - 1e-6:
                    top = min(top, ob[2])
                elif ob[3] <= b0 + 1e-6:
                    bottom = max(bottom, ob[3])
        return (max(sl, left), min(sr, right), max(sb, bottom), min(st, top))

    def expand_vh(seed: Box) -> Box:
        l0, r0, b0, t0 = seed
        top = st
        bottom = sb
        for ob in obs_boxes:
            if ob[0] < r0 - 1e-6 and ob[1] > l0 + 1e-6:
                if ob[2] >= t0 - 1e-6:
                    top = min(top, ob[2])
                elif ob[3] <= b0 + 1e-6:
                    bottom = max(bottom, ob[3])
        right = sr
        left = sl
        for ob in obs_boxes:
            if ob[2] < top - 1e-6 and ob[3] > bottom + 1e-6:
                if ob[0] >= r0 - 1e-6:
                    right = min(right, ob[0])
                elif ob[1] <= l0 + 1e-6:
                    left = max(left, ob[1])
        return (max(sl, left), min(sr, right), max(sb, bottom), min(st, top))

    candidates: list[CandidateRect] = []
    seen: set[tuple[float, float, float, float]] = set()
    for label, rect in (
        ("horizontal_first", expand_hv(block.bbox)),
        ("vertical_first", expand_vh(block.bbox)),
        ("right_expand", expand_hv((bl, br, max(sb, bb), min(st, bt)))),
    ):
        if rect[1] <= rect[0] + 1e-6 or rect[3] <= rect[2] + 1e-6:
            continue
        key = (round(rect[0], 3), round(rect[1], 3), round(rect[2], 3), round(rect[3], 3))
        if key not in seen:
            seen.add(key)
            candidates.append(CandidateRect(bbox=rect, label=label))
    return candidates


def _resolve_in_frame_rects(
    block: NoteBlock,
    ctx: BlockSpaceContext,
) -> tuple[list[CandidateRect], str]:
    """结合多实例共享图块硬红线，解析最终允许图内试排的自由矩形列表。"""
    raw_rects = _probe_free_rects(block, ctx)
    if block.block_ref_count <= 1:
        return raw_rects, ""

    # 硬红线 4：共享图块（ref_count > 1）必须满足全部活跃实例最小公共空白交集
    if len(ctx.instance_free_rects) < block.block_ref_count:
        return (
            [],
            f"共享图块（引用 {block.block_ref_count} 次）缺少全部活跃实例公共净空校验，禁止直改块定义以防连坐碰撞",
        )
    common = _intersect_boxes(ctx.instance_free_rects)
    if common is None:
        return (
            [],
            f"共享图块（引用 {block.block_ref_count} 次）全部活跃实例最小公共空白交集为空，禁止图内扩排",
        )
    if not raw_rects:
        return [CandidateRect(bbox=common, label=f"{block.block_ref_count}实例最小公共空白交集")], ""

    clipped: list[CandidateRect] = []
    for cand in raw_rects:
        inter = _intersect_boxes((cand.bbox, common))
        if inter is not None:
            clipped.append(
                CandidateRect(
                    bbox=inter,
                    label=f"{cand.label}∩{block.block_ref_count}实例公共交集",
                    tight_border=cand.tight_border,
                )
            )
    if not clipped:
        clipped.append(CandidateRect(bbox=common, label=f"{block.block_ref_count}实例最小公共空白交集"))
    return clipped, ""


def _clause_texts(
    block: NoteBlock,
    translations: Mapping[int, str] | None,
    title_translation: str | None,
) -> tuple[str, str, list[tuple[NoteClause, str, str]]]:
    """提取标题及各条款的 ``(source_text, translated_text)`` 对。"""
    src_title = block.title_text.strip()
    tr_title = (
        title_translation.strip()
        if title_translation is not None
        else (block.title_translated.strip() or src_title)
    )
    pairs: list[tuple[NoteClause, str, str]] = []
    for clause in block.clauses:
        src = clause.source_text.strip()
        tr = ""
        if translations is not None and clause.index in translations:
            tr = str(translations[clause.index] or "").strip()
        if not tr:
            tr = clause.translated_text.strip() or src
        pairs.append((clause, src, tr))
    return src_title, tr_title, pairs


def _kv_single_line_width(
    clause: NoteClause,
    text: str,
    height: float,
    width_factor: float,
    font_class: str,
) -> float:
    """计算引导点线/键值说明行保持单行不折断所需的最小宽度。"""
    text_w = estimate_cad_text_width(text, height, width_factor, font_class)
    if clause.kv_value_bbox is not None:
        # 独立右列数值项：尽量保留原左右列总宽（至少容纳 key + 2h 引导间隙 + value）
        key_w = estimate_cad_text_width(clause.kv_key, height, width_factor, font_class)
        val_w = estimate_cad_text_width(clause.kv_value, height, width_factor, font_class)
        orig_span = clause.kv_value_bbox[1] - clause.bbox[0]
        return max(text_w, key_w + 2.0 * height + val_w, min(orig_span, key_w + 6.0 * height + val_w))
    return text_w


def _score_height(h_ratio: float) -> float:
    if h_ratio >= 1.0 - 1e-9:
        return 100.0
    if h_ratio >= 0.95:
        return 85.0 + (h_ratio - 0.95) / 0.05 * 15.0
    return max(0.0, 70.0 + (h_ratio - 0.90) / 0.05 * 15.0)


def _comfort_score(cpl: float, script: Literal["cjk", "latin"], min_cpl: float) -> float:
    low, high = (18.0, 38.0) if script == "cjk" else (32.0, 74.0)
    if low <= cpl <= high:
        return 50.0
    if cpl < low:
        ratio = max(0.0, (cpl - min_cpl) / max(low - min_cpl, 1e-6))
        return 20.0 + 30.0 * ratio
    over = (cpl - high) / max(high, 1e-6)
    return max(30.0, 50.0 - min(20.0, over * 20.0))


def _compute_score(
    *,
    style: StyleKind,
    placement: PlacementKind,
    h_ratio: float,
    cols: int,
    cpl_src: float,
    cpl_tr: float,
    script_src: Literal["cjk", "latin"],
    script_tr: Literal["cjk", "latin"],
    lines_src: int,
    lines_tr: int,
    lines_total: int,
    fill_h: float,
    frag_ratio: float,
    shift_ratio: float,
    is_kv_block: bool,
    config: NotesLayoutConfig,
) -> TrialScoreBreakdown:
    """实现 Layer 2 四维透明客观加权评分公式（0.30 / 0.25 / 0.20 / 0.25）。"""
    s_height = round(_score_height(h_ratio), 1)

    if placement == "outside_sidecar":
        s_scan = 62.0 if style == "dual_column" else 58.0
        s_geom = 96.0
        s_native = 45.0
    else:
        if style == "dual_column":
            imbalance = abs(lines_src - lines_tr) / max(lines_src, lines_tr, 1)
            penalty = min(14.0, max(0.0, imbalance - 0.15) * 28.0)
            s_scan = round(max(60.0, 96.0 - penalty), 1)
        else:
            base_scan = 90.0 if cols == 1 else 86.0
            wf_penalty = (
                20.0
                if cols == 1 and lines_total > config.anti_waterfall_max_lines and not is_kv_block
                else 0.0
            )
            s_scan = round(max(50.0, base_scan - wf_penalty), 1)

        min_src = config.min_cjk_chars_per_line if script_src == "cjk" else config.min_latin_chars_per_line
        min_tr = config.min_cjk_chars_per_line if script_tr == "cjk" else config.min_latin_chars_per_line
        c_score = 0.5 * (_comfort_score(cpl_src, script_src, min_src) + _comfort_score(cpl_tr, script_tr, min_tr))
        b_score = 50.0 if fill_h <= 0.88 else max(30.0, 50.0 - (fill_h - 0.88) / 0.12 * 20.0)
        frag_pen = min(15.0, max(0.0, frag_ratio - 1.15) * 20.0)
        s_geom = round(max(0.0, min(100.0, c_score + b_score - frag_pen)), 1)

        s_native = round(max(90.0, 100.0 - min(10.0, shift_ratio * 10.0)), 1)

    total = round(0.30 * s_height + 0.25 * s_scan + 0.20 * s_geom + 0.25 * s_native, 1)
    return TrialScoreBreakdown(
        s_height=s_height,
        s_scan=s_scan,
        s_geom=s_geom,
        s_native=s_native,
        total=total,
    )


def _solve_dual_column_widths(
    pairs: Sequence[tuple[NoteClause, str, str]],
    net_width: float,
    h_src: float,
    h_tr: float,
    wf_src: float,
    wf_tr: float,
    font_src: str,
    font_tr: str,
) -> list[tuple[float, float]]:
    """按原文与译文总渲染宽度比求解候选左右栏宽配比（返回多个候选以供择优）。"""
    total_w_src = sum(estimate_cad_text_width(src, h_src, wf_src, font_src) for _, src, _ in pairs)
    total_w_tr = sum(estimate_cad_text_width(tr, h_tr, wf_tr, font_tr) for _, _, tr in pairs)
    denom = max(total_w_src + total_w_tr, 1e-6)
    base_ratio = min(0.70, max(0.30, total_w_src / denom))

    candidates: list[tuple[float, float]] = []
    for delta in (0.0, -0.06, 0.06, -0.12, 0.12):
        ratio = min(0.72, max(0.28, base_ratio + delta))
        w_src = net_width * ratio
        w_tr = net_width - w_src
        candidates.append((w_src, w_tr))
    return candidates


def _build_dual_column_items(
    *,
    block: NoteBlock,
    src_title: str,
    tr_title: str,
    pairs: Sequence[tuple[NoteClause, str, str]],
    origin_x: float,
    origin_y: float,
    w_src: float,
    w_tr: float,
    gutter: float,
    h_src: float,
    h_tr: float,
    wf_src: float,
    wf_tr: float,
    font_src: str,
    font_tr: str,
    script_src: Literal["cjk", "latin"],
    script_tr: Literal["cjk", "latin"],
    clause_gap: float,
    layer_name: str,
    config: NotesLayoutConfig,
    sidecar_heading: str = "",
) -> tuple[list[PlacedTextItem], int, int, int, int, float]:
    """构造左右双栏（A1 或外置双栏副栏）的全部排布文字项与统计量。"""
    items: list[PlacedTextItem] = []
    pitch_src = config.line_pitch_factor * h_src
    pitch_tr = config.line_pitch_factor * h_tr
    desc_src = _CJK_DESCENDER * h_src if script_src == "cjk" else _LATIN_DESCENDER * h_src
    desc_tr = _CJK_DESCENDER * h_tr if script_tr == "cjk" else _LATIN_DESCENDER * h_tr

    if config.display_mode == "source_first":
        x_src = origin_x
        x_tr = origin_x + w_src + gutter
    else:
        x_tr = origin_x
        x_src = origin_x + w_tr + gutter

    y = origin_y
    if sidecar_heading:
        h_head = h_src * 1.15
        total_w = w_src + gutter + w_tr
        head_lines, head_widest = wrap_cad_text(sidecar_heading, total_w, h_head, wf_src, font_src)
        head_h = h_head + (len(head_lines) - 1) * (config.line_pitch_factor * h_head)
        items.append(
            PlacedTextItem(
                role="sidecar_heading",
                clause_index=None,
                text=sidecar_heading,
                lines=head_lines,
                x=origin_x,
                y=y,
                width=total_w,
                height=h_head,
                width_factor=wf_src,
                bbox=(origin_x, origin_x + max(head_widest, 1e-6), y - head_h - desc_src, y),
                rotation=block.rotation,
                layer=layer_name,
                font_class=font_src,
                column_index=0,
            )
        )
        y -= head_h + clause_gap * 1.2

    if src_title:
        s_lines, s_wid = wrap_cad_text(src_title, w_src, h_src, wf_src, font_src)
        t_lines, t_wid = wrap_cad_text(tr_title, w_tr, h_tr, wf_tr, font_tr)
        sh = h_src + (len(s_lines) - 1) * pitch_src
        th = h_tr + (len(t_lines) - 1) * pitch_tr
        items.append(
            PlacedTextItem(
                role="title_src",
                clause_index=None,
                text=src_title,
                lines=s_lines,
                x=x_src,
                y=y,
                width=w_src,
                height=h_src,
                width_factor=wf_src,
                bbox=(x_src, x_src + max(s_wid, 1e-6), y - sh - desc_src, y),
                rotation=block.rotation,
                layer=layer_name,
                font_class=font_src,
                column_index=0 if config.display_mode == "source_first" else 1,
            )
        )
        items.append(
            PlacedTextItem(
                role="title_tr",
                clause_index=None,
                text=tr_title,
                lines=t_lines,
                x=x_tr,
                y=y,
                width=w_tr,
                height=h_tr,
                width_factor=wf_tr,
                bbox=(x_tr, x_tr + max(t_wid, 1e-6), y - th - desc_tr, y),
                rotation=block.rotation,
                layer=layer_name,
                font_class=font_tr,
                column_index=1 if config.display_mode == "source_first" else 0,
            )
        )
        y -= max(sh, th) + clause_gap

    lines_src_total = 0
    lines_tr_total = 0
    kv_broken = 0
    kv_total = 0
    orig_lines_sum = 0

    for clause, src, tr in pairs:
        s_lines, s_wid = wrap_cad_text(src, w_src, h_src, wf_src, font_src)
        t_lines, t_wid = wrap_cad_text(tr, w_tr, h_tr, wf_tr, font_tr)
        sh = h_src + (len(s_lines) - 1) * pitch_src
        th = h_tr + (len(t_lines) - 1) * pitch_tr
        lines_src_total += len(s_lines)
        lines_tr_total += len(t_lines)
        orig_lines_sum += max(clause.line_count, 1)

        if clause.is_kv_dotted:
            kv_total += 1
            need_kv_w = _kv_single_line_width(clause, src, h_src, wf_src, font_src)
            if len(s_lines) > 1 or w_src < need_kv_w - 1e-6:
                kv_broken += 1

        items.append(
            PlacedTextItem(
                role="clause_src",
                clause_index=clause.index,
                text=src,
                lines=s_lines,
                x=x_src,
                y=y,
                width=w_src,
                height=h_src,
                width_factor=wf_src,
                bbox=(x_src, x_src + max(s_wid, 1e-6), y - sh - desc_src, y),
                rotation=block.rotation,
                layer=layer_name,
                font_class=font_src,
                column_index=0 if config.display_mode == "source_first" else 1,
            )
        )
        items.append(
            PlacedTextItem(
                role="clause_tr",
                clause_index=clause.index,
                text=tr,
                lines=t_lines,
                x=x_tr,
                y=y,
                width=w_tr,
                height=h_tr,
                width_factor=wf_tr,
                bbox=(x_tr, x_tr + max(t_wid, 1e-6), y - th - desc_tr, y),
                rotation=block.rotation,
                layer=layer_name,
                font_class=font_tr,
                column_index=1 if config.display_mode == "source_first" else 0,
            )
        )
        y -= max(sh, th) + clause_gap

    frag_ratio = lines_src_total / max(orig_lines_sum, 1)
    return items, lines_src_total, lines_tr_total, kv_broken, kv_total, frag_ratio


def _try_dual_column_in_frame(
    block: NoteBlock,
    ctx: BlockSpaceContext,
    free_rects: Sequence[CandidateRect],
    src_title: str,
    tr_title: str,
    pairs: Sequence[tuple[NoteClause, str, str]],
    script_src: Literal["cjk", "latin"],
    script_tr: Literal["cjk", "latin"],
    font_tr: str,
    wf_tr: float,
    config: NotesLayoutConfig,
) -> TrialEvaluation:
    """试排 A1（图内左右双栏），执行全部 5 条硬门槛并在可行候选中取最高分。"""
    h_orig = block.dominant_height
    h_src = h_orig
    h_tr = h_orig * config.tr_height_ratio
    h_ratio = min(h_src / h_orig, h_tr / h_orig)
    wf_src = block.dominant_width_factor
    font_src = block.font_class

    if h_ratio < config.min_height_ratio - 1e-9:
        return TrialEvaluation(
            candidate_key="A1",
            style="dual_column",
            placement="in_frame",
            feasible=False,
            reason=f"字高保留比 {h_ratio:.2f} 低于视觉等大底线 {config.min_height_ratio:.2f}",
            height_ratio=h_ratio,
        )

    if not free_rects:
        return TrialEvaluation(
            candidate_key="A1",
            style="dual_column",
            placement="in_frame",
            feasible=False,
            reason="图内无可用净空矩形",
            height_ratio=h_ratio,
        )

    min_src = config.min_cjk_chars_per_line if script_src == "cjk" else config.min_latin_chars_per_line
    min_tr = config.min_cjk_chars_per_line if script_tr == "cjk" else config.min_latin_chars_per_line
    gutter = config.column_gutter_factor * h_orig
    clause_gap = config.clause_gap_dual * h_orig

    best_eval: TrialEvaluation | None = None
    last_failure_reason = "图内空间不足以放下左右双栏"

    for cand in free_rects:
        margin_x = config.safety_margin_factor * h_orig
        margin_y = config.safety_margin_factor * h_orig * (2.0 if cand.tight_border else 1.0)
        ux0 = cand.bbox[0] + margin_x
        ux1 = cand.bbox[1] - margin_x
        uy0 = cand.bbox[2] + margin_y
        uy1 = cand.bbox[3] - margin_y
        avail_w = ux1 - ux0
        avail_h = uy1 - uy0
        net_w = avail_w - gutter
        if net_w <= 0 or avail_h <= h_orig:
            last_failure_reason = f"候选区 {cand.label} 净空过窄或过矮（{avail_w:.2f}×{avail_h:.2f}）"
            continue

        width_splits = _solve_dual_column_widths(pairs, net_w, h_src, h_tr, wf_src, wf_tr, font_src, font_tr)
        for w_src, w_tr in width_splits:
            cpl_src = _effective_cpl(w_src, h_src, wf_src, font_src, script_src)
            cpl_tr = _effective_cpl(w_tr, h_tr, wf_tr, font_tr, script_tr)
            if cpl_src < min_src - 1e-6 or cpl_tr < min_tr - 1e-6:
                last_failure_reason = (
                    f"双栏单栏有效行宽过窄（原 {cpl_src:.1f} / 译 {cpl_tr:.1f} 字/行，低于防细面条底线）"
                )
                continue

            items, lines_src, lines_tr, kv_broken, kv_total, frag_ratio = _build_dual_column_items(
                block=block,
                src_title=src_title,
                tr_title=tr_title,
                pairs=pairs,
                origin_x=ux0,
                origin_y=uy1,
                w_src=w_src,
                w_tr=w_tr,
                gutter=gutter,
                h_src=h_src,
                h_tr=h_tr,
                wf_src=wf_src,
                wf_tr=wf_tr,
                font_src=font_src,
                font_tr=font_tr,
                script_src=script_src,
                script_tr=script_tr,
                clause_gap=clause_gap,
                layer_name=config.layer_translation,
                config=config,
            )

            # 硬红线 5：引导点线键值折断率 <= 25%
            if kv_total >= 2 and (kv_broken / kv_total) > config.max_kv_broken_ratio + 1e-9:
                last_failure_reason = (
                    f"引导点线键值表拆双栏导致 {kv_broken}/{kv_total} 条键值折断，超过 25% 上限并破坏数值右对齐"
                )
                continue

            used_bbox = _union_boxes([it.bbox for it in items])
            used_h = used_bbox[3] - used_bbox[2]
            if used_h > avail_h + 1e-6 or used_bbox[1] > ux1 + 1e-6:
                last_failure_reason = (
                    f"双栏折行总高 {used_h:.2f} 超出候选区净高 {avail_h:.2f}，将碰撞边界"
                )
                continue

            # 硬红线 1：零碰撞检测（含障碍盒、线段与图框内框）
            boundary = (ux0, ux1, uy0, uy1)
            collisions = _count_collisions(
                [it.bbox for it in items],
                ctx.obstacle_boxes,
                ctx.obstacle_segments,
                boundary=boundary,
            )
            if ctx.sheet_inner_rect is not None and not _box_inside(used_bbox, ctx.sheet_inner_rect):
                collisions += 1
            if collisions > 0:
                last_failure_reason = f"双栏在 {cand.label} 产生 {collisions} 处障碍物或边界碰撞"
                continue

            shift = math.hypot(used_bbox[0] - block.bbox[0], used_bbox[3] - block.bbox[3])
            block_scale = max(block.bbox[1] - block.bbox[0], block.bbox[3] - block.bbox[2], h_orig)
            score = _compute_score(
                style="dual_column",
                placement="in_frame",
                h_ratio=h_ratio,
                cols=2,
                cpl_src=cpl_src,
                cpl_tr=cpl_tr,
                script_src=script_src,
                script_tr=script_tr,
                lines_src=lines_src,
                lines_tr=lines_tr,
                lines_total=lines_src + lines_tr,
                fill_h=used_h / max(avail_h, 1e-6),
                frag_ratio=frag_ratio,
                shift_ratio=shift / block_scale,
                is_kv_block=kv_total >= 2,
                config=config,
            )
            candidate_eval = TrialEvaluation(
                candidate_key="A1",
                style="dual_column",
                placement="in_frame",
                feasible=True,
                reason=(
                    f"图内 {cand.label} 排 1:1 左右双栏（{used_bbox[1] - used_bbox[0]:.1f}×{used_h:.1f}，"
                    f"原 {cpl_src:.0f} / 译 {cpl_tr:.0f} 字/行，0 碰撞）"
                ),
                score=score,
                cols=2,
                used_bbox=used_bbox,
                cpl_src=round(cpl_src, 1),
                cpl_tr=round(cpl_tr, 1),
                lines_src=lines_src,
                lines_tr=lines_tr,
                lines_total=lines_src + lines_tr,
                height_ratio=h_ratio,
                collisions=0,
                kv_broken_count=kv_broken,
                kv_total_count=kv_total,
                items=tuple(items),
            )
            if best_eval is None or (
                best_eval.score is not None and score.total > best_eval.score.total + 1e-9
            ):
                best_eval = candidate_eval

    if best_eval is not None:
        return best_eval
    return TrialEvaluation(
        candidate_key="A1",
        style="dual_column",
        placement="in_frame",
        feasible=False,
        reason=last_failure_reason,
        height_ratio=h_ratio,
    )


def _partition_balanced(heights: Sequence[float], k: int, gap: float) -> list[tuple[int, int]]:
    """将有序条款均衡切分为 ``k`` 列，最小化最高列高度（防首列拉满、末列孤行）。"""
    n = len(heights)
    if k <= 1 or n <= 1:
        return [(0, n)]
    k = min(k, n)

    # DP：dp[c][i] = 前 i 条分成 c 列时的最小最大列高
    prefix = [0.0] * (n + 1)
    for idx, h in enumerate(heights):
        prefix[idx + 1] = prefix[idx] + h

    def span_height(a: int, b: int) -> float:
        if b <= a:
            return 0.0
        return (prefix[b] - prefix[a]) + gap * (b - a - 1)

    dp: list[list[float]] = [[math.inf] * (n + 1) for _ in range(k + 1)]
    parent: list[list[int]] = [[0] * (n + 1) for _ in range(k + 1)]
    dp[0][0] = 0.0
    for c in range(1, k + 1):
        for i in range(c, n + 1):
            best_val = math.inf
            best_j = c - 1
            for j in range(c - 1, i):
                val = max(dp[c - 1][j], span_height(j, i))
                if val < best_val:
                    best_val = val
                    best_j = j
            dp[c][i] = best_val
            parent[c][i] = best_j

    ranges: list[tuple[int, int]] = []
    cur = n
    for c in range(k, 0, -1):
        prev = parent[c][cur]
        ranges.append((prev, cur))
        cur = prev
    ranges.reverse()
    return ranges


def _build_interleaved_items(
    *,
    block: NoteBlock,
    src_title: str,
    tr_title: str,
    pairs: Sequence[tuple[NoteClause, str, str]],
    origin_x: float,
    origin_y: float,
    col_w: float,
    gutter: float,
    cols: int,
    h_src: float,
    h_tr: float,
    wf_src: float,
    wf_tr: float,
    font_src: str,
    font_tr: str,
    script_src: Literal["cjk", "latin"],
    script_tr: Literal["cjk", "latin"],
    intra_gap: float,
    clause_gap: float,
    layer_name: str,
    config: NotesLayoutConfig,
    sidecar_heading: str = "",
) -> tuple[list[PlacedTextItem], int, int, int, int, float]:
    """构造上下穿插（A2 或外置穿插副栏，支持 1..N 列均衡排布）的全部排布文字项。"""
    pitch_src = config.line_pitch_factor * h_src
    pitch_tr = config.line_pitch_factor * h_tr
    desc_src = _CJK_DESCENDER * h_src if script_src == "cjk" else _LATIN_DESCENDER * h_src
    desc_tr = _CJK_DESCENDER * h_tr if script_tr == "cjk" else _LATIN_DESCENDER * h_tr

    # 预计算每条条款在 col_w 下的折行与总高度
    wrapped_clauses: list[
        tuple[NoteClause, str, str, tuple[str, ...], float, float, tuple[str, ...], float, float, float]
    ] = []
    lines_src_total = 0
    lines_tr_total = 0
    kv_broken = 0
    kv_total = 0
    orig_lines_sum = 0

    for clause, src, tr in pairs:
        s_lines, s_wid = wrap_cad_text(src, col_w, h_src, wf_src, font_src)
        t_lines, t_wid = wrap_cad_text(tr, col_w, h_tr, wf_tr, font_tr)
        sh = h_src + (len(s_lines) - 1) * pitch_src
        th = h_tr + (len(t_lines) - 1) * pitch_tr
        total_ch = sh + intra_gap + th
        wrapped_clauses.append((clause, src, tr, s_lines, s_wid, sh, t_lines, t_wid, th, total_ch))
        lines_src_total += len(s_lines)
        lines_tr_total += len(t_lines)
        orig_lines_sum += max(clause.line_count, 1)
        if clause.is_kv_dotted:
            kv_total += 1
            need_kv_w = _kv_single_line_width(clause, src, h_src, wf_src, font_src)
            if len(s_lines) > 1 or col_w < need_kv_w - 1e-6:
                kv_broken += 1

    items: list[PlacedTextItem] = []
    y_start = origin_y
    total_panel_w = cols * col_w + (cols - 1) * gutter

    if sidecar_heading:
        h_head = h_src * 1.15
        head_lines, head_wid = wrap_cad_text(sidecar_heading, total_panel_w, h_head, wf_src, font_src)
        head_h = h_head + (len(head_lines) - 1) * (config.line_pitch_factor * h_head)
        items.append(
            PlacedTextItem(
                role="sidecar_heading",
                clause_index=None,
                text=sidecar_heading,
                lines=head_lines,
                x=origin_x,
                y=y_start,
                width=total_panel_w,
                height=h_head,
                width_factor=wf_src,
                bbox=(origin_x, origin_x + max(head_wid, 1e-6), y_start - head_h - desc_src, y_start),
                rotation=block.rotation,
                layer=layer_name,
                font_class=font_src,
                column_index=0,
            )
        )
        y_start -= head_h + clause_gap

    # 若有标题，置于顶部（单列与多列均统一顶行展示）
    if src_title:
        s_lines, s_wid = wrap_cad_text(src_title, total_panel_w, h_src, wf_src, font_src)
        t_lines, t_wid = wrap_cad_text(tr_title, total_panel_w, h_tr, wf_tr, font_tr)
        sh = h_src + (len(s_lines) - 1) * pitch_src
        th = h_tr + (len(t_lines) - 1) * pitch_tr
        if config.display_mode == "source_first":
            first_y = y_start
            second_y = y_start - sh - intra_gap
            items.append(
                PlacedTextItem(
                    role="title_src",
                    clause_index=None,
                    text=src_title,
                    lines=s_lines,
                    x=origin_x,
                    y=first_y,
                    width=total_panel_w,
                    height=h_src,
                    width_factor=wf_src,
                    bbox=(origin_x, origin_x + max(s_wid, 1e-6), first_y - sh - desc_src, first_y),
                    rotation=block.rotation,
                    layer=layer_name,
                    font_class=font_src,
                    column_index=0,
                )
            )
            items.append(
                PlacedTextItem(
                    role="title_tr",
                    clause_index=None,
                    text=tr_title,
                    lines=t_lines,
                    x=origin_x,
                    y=second_y,
                    width=total_panel_w,
                    height=h_tr,
                    width_factor=wf_tr,
                    bbox=(origin_x, origin_x + max(t_wid, 1e-6), second_y - th - desc_tr, second_y),
                    rotation=block.rotation,
                    layer=layer_name,
                    font_class=font_tr,
                    column_index=0,
                )
            )
        else:
            first_y = y_start
            second_y = y_start - th - intra_gap
            items.append(
                PlacedTextItem(
                    role="title_tr",
                    clause_index=None,
                    text=tr_title,
                    lines=t_lines,
                    x=origin_x,
                    y=first_y,
                    width=total_panel_w,
                    height=h_tr,
                    width_factor=wf_tr,
                    bbox=(origin_x, origin_x + max(t_wid, 1e-6), first_y - th - desc_tr, first_y),
                    rotation=block.rotation,
                    layer=layer_name,
                    font_class=font_tr,
                    column_index=0,
                )
            )
            items.append(
                PlacedTextItem(
                    role="title_src",
                    clause_index=None,
                    text=src_title,
                    lines=s_lines,
                    x=origin_x,
                    y=second_y,
                    width=total_panel_w,
                    height=h_src,
                    width_factor=wf_src,
                    bbox=(origin_x, origin_x + max(s_wid, 1e-6), second_y - sh - desc_src, second_y),
                    rotation=block.rotation,
                    layer=layer_name,
                    font_class=font_src,
                    column_index=0,
                )
            )
        y_start -= sh + intra_gap + th + clause_gap

    clause_heights = [entry[9] for entry in wrapped_clauses]
    col_ranges = _partition_balanced(clause_heights, cols, clause_gap)

    for col_idx, (start_i, end_i) in enumerate(col_ranges):
        col_x = origin_x + col_idx * (col_w + gutter)
        y = y_start
        for clause, src, tr, s_lines, s_wid, sh, t_lines, t_wid, th, _total_ch in wrapped_clauses[start_i:end_i]:
            if config.display_mode == "source_first":
                y_src = y
                y_tr = y - sh - intra_gap
                items.append(
                    PlacedTextItem(
                        role="clause_src",
                        clause_index=clause.index,
                        text=src,
                        lines=s_lines,
                        x=col_x,
                        y=y_src,
                        width=col_w,
                        height=h_src,
                        width_factor=wf_src,
                        bbox=(col_x, col_x + max(s_wid, 1e-6), y_src - sh - desc_src, y_src),
                        rotation=block.rotation,
                        layer=layer_name,
                        font_class=font_src,
                        column_index=col_idx,
                    )
                )
                items.append(
                    PlacedTextItem(
                        role="clause_tr",
                        clause_index=clause.index,
                        text=tr,
                        lines=t_lines,
                        x=col_x,
                        y=y_tr,
                        width=col_w,
                        height=h_tr,
                        width_factor=wf_tr,
                        bbox=(col_x, col_x + max(t_wid, 1e-6), y_tr - th - desc_tr, y_tr),
                        rotation=block.rotation,
                        layer=layer_name,
                        font_class=font_tr,
                        column_index=col_idx,
                    )
                )
            else:
                y_tr = y
                y_src = y - th - intra_gap
                items.append(
                    PlacedTextItem(
                        role="clause_tr",
                        clause_index=clause.index,
                        text=tr,
                        lines=t_lines,
                        x=col_x,
                        y=y_tr,
                        width=col_w,
                        height=h_tr,
                        width_factor=wf_tr,
                        bbox=(col_x, col_x + max(t_wid, 1e-6), y_tr - th - desc_tr, y_tr),
                        rotation=block.rotation,
                        layer=layer_name,
                        font_class=font_tr,
                        column_index=col_idx,
                    )
                )
                items.append(
                    PlacedTextItem(
                        role="clause_src",
                        clause_index=clause.index,
                        text=src,
                        lines=s_lines,
                        x=col_x,
                        y=y_src,
                        width=col_w,
                        height=h_src,
                        width_factor=wf_src,
                        bbox=(col_x, col_x + max(s_wid, 1e-6), y_src - sh - desc_src, y_src),
                        rotation=block.rotation,
                        layer=layer_name,
                        font_class=font_src,
                        column_index=col_idx,
                    )
                )
            y -= sh + intra_gap + th + clause_gap

    frag_ratio = lines_src_total / max(orig_lines_sum, 1)
    return items, lines_src_total, lines_tr_total, kv_broken, kv_total, frag_ratio


def _try_interleaved_in_frame(
    block: NoteBlock,
    ctx: BlockSpaceContext,
    free_rects: Sequence[CandidateRect],
    src_title: str,
    tr_title: str,
    pairs: Sequence[tuple[NoteClause, str, str]],
    script_src: Literal["cjk", "latin"],
    script_tr: Literal["cjk", "latin"],
    font_tr: str,
    wf_tr: float,
    config: NotesLayoutConfig,
) -> TrialEvaluation:
    """试排 A2（图内逐条上下穿插），支持触底自动续列与单列 >45 行防瀑布流均衡分列。"""
    h_orig = block.dominant_height
    h_src = h_orig
    h_tr = h_orig * config.tr_height_ratio
    h_ratio = min(h_src / h_orig, h_tr / h_orig)
    wf_src = block.dominant_width_factor
    font_src = block.font_class

    if h_ratio < config.min_height_ratio - 1e-9:
        return TrialEvaluation(
            candidate_key="A2",
            style="interleaved",
            placement="in_frame",
            feasible=False,
            reason=f"字高保留比 {h_ratio:.2f} 低于视觉等大底线 {config.min_height_ratio:.2f}",
            height_ratio=h_ratio,
        )

    if not free_rects:
        return TrialEvaluation(
            candidate_key="A2",
            style="interleaved",
            placement="in_frame",
            feasible=False,
            reason="图内无可用净空矩形",
            height_ratio=h_ratio,
        )

    min_src = config.min_cjk_chars_per_line if script_src == "cjk" else config.min_latin_chars_per_line
    min_tr = config.min_cjk_chars_per_line if script_tr == "cjk" else config.min_latin_chars_per_line
    gutter = config.column_gutter_factor * h_orig
    intra_gap = config.intra_clause_gap * h_orig
    clause_gap = config.clause_gap_interleaved * h_orig

    best_eval: TrialEvaluation | None = None
    last_failure_reason = "图内空间不足以放下上下穿插排布"

    for cand in free_rects:
        margin_x = config.safety_margin_factor * h_orig
        margin_y = config.safety_margin_factor * h_orig * (2.0 if cand.tight_border else 1.0)
        ux0 = cand.bbox[0] + margin_x
        ux1 = cand.bbox[1] - margin_x
        uy0 = cand.bbox[2] + margin_y
        uy1 = cand.bbox[3] - margin_y
        avail_w = ux1 - ux0
        avail_h = uy1 - uy0
        if avail_w <= 0 or avail_h <= h_orig:
            last_failure_reason = f"候选区 {cand.label} 净空不足（{avail_w:.2f}×{avail_h:.2f}）"
            continue

        # 先评估单列总行数，用于判断是否触发 >45 行防瀑布流分列
        single_col_lines = 0
        single_cpl_src = _effective_cpl(avail_w, h_src, wf_src, font_src, script_src)
        single_cpl_tr = _effective_cpl(avail_w, h_tr, wf_tr, font_tr, script_tr)
        if single_cpl_src < min_src - 1e-6 or single_cpl_tr < min_tr - 1e-6:
            last_failure_reason = (
                f"单列有效行宽仅原 {single_cpl_src:.1f} / 译 {single_cpl_tr:.1f} 字/行，低于防细面条硬底线"
            )
            continue

        for _clause, src, tr in pairs:
            s_lines, _ = wrap_cad_text(src, avail_w, h_src, wf_src, font_src)
            t_lines, _ = wrap_cad_text(tr, avail_w, h_tr, wf_tr, font_tr)
            single_col_lines += len(s_lines) + len(t_lines)

        rect_feasible: list[TrialEvaluation] = []
        max_cols = min(4, max(1, len(pairs)))
        for cols in range(1, max_cols + 1):
            col_w = (avail_w - (cols - 1) * gutter) / cols
            if col_w <= 0:
                break
            cpl_src = _effective_cpl(col_w, h_src, wf_src, font_src, script_src)
            cpl_tr = _effective_cpl(col_w, h_tr, wf_tr, font_tr, script_tr)
            if cpl_src < min_src - 1e-6 or cpl_tr < min_tr - 1e-6:
                break

            items, lines_src, lines_tr, kv_broken, kv_total, frag_ratio = _build_interleaved_items(
                block=block,
                src_title=src_title,
                tr_title=tr_title,
                pairs=pairs,
                origin_x=ux0,
                origin_y=uy1,
                col_w=col_w,
                gutter=gutter,
                cols=cols,
                h_src=h_src,
                h_tr=h_tr,
                wf_src=wf_src,
                wf_tr=wf_tr,
                font_src=font_src,
                font_tr=font_tr,
                script_src=script_src,
                script_tr=script_tr,
                intra_gap=intra_gap,
                clause_gap=clause_gap,
                layer_name=config.layer_translation,
                config=config,
            )

            if kv_total >= 2 and (kv_broken / kv_total) > config.max_kv_broken_ratio + 1e-9:
                last_failure_reason = (
                    f"穿插分 {cols} 列导致 {kv_broken}/{kv_total} 条点线键值折断，超过 25% 上限"
                )
                continue

            used_bbox = _union_boxes([it.bbox for it in items])
            used_h = used_bbox[3] - used_bbox[2]
            if used_h > avail_h + 1e-6 or used_bbox[1] > ux1 + 1e-6:
                last_failure_reason = (
                    f"上下穿插（{cols} 列）总高 {used_h:.2f} 超出候选区净高 {avail_h:.2f}"
                )
                continue

            boundary = (ux0, ux1, uy0, uy1)
            collisions = _count_collisions(
                [it.bbox for it in items],
                ctx.obstacle_boxes,
                ctx.obstacle_segments,
                boundary=boundary,
            )
            if ctx.sheet_inner_rect is not None and not _box_inside(used_bbox, ctx.sheet_inner_rect):
                collisions += 1
            if collisions > 0:
                last_failure_reason = f"上下穿插在 {cand.label} 产生 {collisions} 处障碍物或边界碰撞"
                continue

            lines_total = lines_src + lines_tr
            anti_wf = cols >= 2 and single_col_lines > config.anti_waterfall_max_lines
            shift = math.hypot(used_bbox[0] - block.bbox[0], used_bbox[3] - block.bbox[3])
            block_scale = max(block.bbox[1] - block.bbox[0], block.bbox[3] - block.bbox[2], h_orig)
            score = _compute_score(
                style="interleaved",
                placement="in_frame",
                h_ratio=h_ratio,
                cols=cols,
                cpl_src=cpl_src,
                cpl_tr=cpl_tr,
                script_src=script_src,
                script_tr=script_tr,
                lines_src=lines_src,
                lines_tr=lines_tr,
                lines_total=lines_total,
                fill_h=used_h / max(avail_h, 1e-6),
                frag_ratio=frag_ratio,
                shift_ratio=shift / block_scale,
                is_kv_block=kv_total >= 2,
                config=config,
            )
            wf_note = (
                f"（单列 {single_col_lines} 行 > {config.anti_waterfall_max_lines} 行自动均衡分 {cols} 列防瀑布流）"
                if anti_wf
                else ""
            )
            kv_note = f"，引导点线键值折断 {kv_broken}/{kv_total}" if kv_total >= 2 else ""
            rect_feasible.append(
                TrialEvaluation(
                    candidate_key="A2",
                    style="interleaved",
                    placement="in_frame",
                    feasible=True,
                    reason=(
                        f"图内 {cand.label} 排 1:1 上下穿插（{cols} 列，"
                        f"{used_bbox[1] - used_bbox[0]:.1f}×{used_h:.1f}，0 碰撞{kv_note}）{wf_note}"
                    ),
                    score=score,
                    cols=cols,
                    used_bbox=used_bbox,
                    cpl_src=round(cpl_src, 1),
                    cpl_tr=round(cpl_tr, 1),
                    lines_src=lines_src,
                    lines_tr=lines_tr,
                    lines_total=lines_total,
                    height_ratio=h_ratio,
                    collisions=0,
                    kv_broken_count=kv_broken,
                    kv_total_count=kv_total,
                    anti_waterfall_split=anti_wf,
                    items=tuple(items),
                )
            )

        if not rect_feasible:
            continue

        # 单列超 45 行且存在可行多列方案时（非 KV 强制单列场景），优先防瀑布流多列方案
        multi_col_opts = [ev for ev in rect_feasible if ev.anti_waterfall_split]
        pool = multi_col_opts if multi_col_opts else rect_feasible
        rect_best = max(
            pool,
            key=lambda ev: (ev.score.total if ev.score is not None else -1.0, -ev.cols),
        )
        if best_eval is None or (
            rect_best.score is not None
            and (best_eval.score is None or rect_best.score.total > best_eval.score.total + 1e-9)
        ):
            best_eval = rect_best

    if best_eval is not None:
        return best_eval
    return TrialEvaluation(
        candidate_key="A2",
        style="interleaved",
        placement="in_frame",
        feasible=False,
        reason=last_failure_reason,
        height_ratio=h_ratio,
    )


def _find_outside_slot(
    panel_w: float,
    panel_h: float,
    anchor: Box,
    occupied: Sequence[Box],
    gap: float,
    order: Sequence[str],
) -> tuple[str, float, float]:
    """按 ``outside_order`` 在图框四边外侧寻找无碰撞副栏落位 ``(side, left, top)``。"""
    al, ar, ab, at = anchor
    margin = gap * 0.5

    def candidate_origin(side: str, step: float = 0.0) -> tuple[float, float]:
        if side == "right":
            return ar + gap + step, at
        if side == "below":
            return al, ab - gap - step
        if side == "left":
            return al - gap - panel_w - step, at
        return al, at + gap + panel_h + step

    def is_clear(left: float, top: float) -> bool:
        region = (left - margin, left + panel_w + margin, top - panel_h - margin, top + margin)
        return not any(_boxes_overlap(region, obs) for obs in occupied)

    # 第一轮：优先尝试四边紧邻外框的标准空位
    for side in order:
        left, top = candidate_origin(side, 0.0)
        if is_clear(left, top):
            return side, left, top

    # 第二轮：按首选边沿外侧顺延避让相邻图框或已有副栏（最多步进 32 次，确保零碰撞）
    primary_side = order[0] if order else "right"
    for side in order:
        left, top = candidate_origin(side, 0.0)
        for _ in range(32):
            region = (left - margin, left + panel_w + margin, top - panel_h - margin, top + margin)
            blocker = next((obs for obs in occupied if _boxes_overlap(region, obs)), None)
            if blocker is None:
                return side, left, top
            if side == "right":
                left = blocker[1] + gap
            elif side == "below":
                top = blocker[2] - gap
            elif side == "left":
                left = blocker[0] - gap - panel_w
            else:
                top = blocker[3] + gap + panel_h
    left, top = candidate_origin(primary_side, gap * 4.0)
    return primary_side, left, top


def _build_sidecar_evaluation(
    *,
    block: NoteBlock,
    ctx: BlockSpaceContext,
    occupied_outside: Sequence[Box],
    style: StyleKind,
    src_title: str,
    tr_title: str,
    pairs: Sequence[tuple[NoteClause, str, str]],
    script_src: Literal["cjk", "latin"],
    script_tr: Literal["cjk", "latin"],
    font_tr: str,
    wf_tr: float,
    config: NotesLayoutConfig,
) -> TrialEvaluation:
    """构造 1:1 等大、零碰撞的图框外侧副栏（支持 ``dual_column`` 与 ``interleaved`` 保样式外迁）。"""
    h_orig = block.dominant_height
    h_src = h_orig
    h_tr = h_orig * max(config.min_height_ratio, min(1.0, config.tr_height_ratio))
    h_ratio = min(h_src / h_orig, h_tr / h_orig)
    wf_src = block.dominant_width_factor
    font_src = block.font_class
    gutter = config.column_gutter_factor * h_orig
    clause_gap = config.clause_gap_sidecar * h_orig
    intra_gap = config.intra_clause_gap * h_orig

    heading = f"[{block.block_id}] {src_title or '设计说明'} / {tr_title or 'Design Notes'}"
    anchor = ctx.sheet_outer_rect or ctx.sheet_inner_rect or block.bbox
    gap = max(config.outside_gap_factor * h_orig, 1.5 * h_orig)

    # 先按理想舒适行宽在临时原点 (0, 0) 试排测算面板精确尺寸
    if style == "dual_column":
        unit_src = (
            estimate_text_width("汉", h_src, wf_src, font_src)
            if script_src == "cjk"
            else estimate_text_width("abcdefghilmnoprstu ", h_src, wf_src, font_src) / 19.0
        )
        unit_tr = (
            estimate_text_width("汉", h_tr, wf_tr, font_tr)
            if script_tr == "cjk"
            else estimate_text_width("abcdefghilmnoprstu ", h_tr, wf_tr, font_tr) / 19.0
        )
        ideal_cpl_src = 26.0 if script_src == "cjk" else 52.0
        ideal_cpl_tr = 28.0 if script_tr == "cjk" else 48.0
        w_src = ideal_cpl_src * unit_src
        w_tr = ideal_cpl_tr * unit_tr
        # 点线键值块外置时拉宽原文栏以保数值右对齐零折断
        kv_widths = [
            _kv_single_line_width(clause, src, h_src, wf_src, font_src)
            for clause, src, _ in pairs
            if clause.is_kv_dotted
        ]
        if kv_widths:
            w_src = max(w_src, max(kv_widths) + 0.5 * h_src)

        probe_items, lines_src, lines_tr, kv_broken, kv_total, _frag = _build_dual_column_items(
            block=block,
            src_title=src_title,
            tr_title=tr_title,
            pairs=pairs,
            origin_x=0.0,
            origin_y=0.0,
            w_src=w_src,
            w_tr=w_tr,
            gutter=gutter,
            h_src=h_src,
            h_tr=h_tr,
            wf_src=wf_src,
            wf_tr=wf_tr,
            font_src=font_src,
            font_tr=font_tr,
            script_src=script_src,
            script_tr=script_tr,
            clause_gap=clause_gap,
            layer_name=config.layer_sidecar,
            config=config,
            sidecar_heading=heading,
        )
        probe_box = _union_boxes([it.bbox for it in probe_items])
        panel_w = max(w_src + gutter + w_tr, probe_box[1] - probe_box[0])
        panel_h = probe_box[3] - probe_box[2]
        side, ox, oy = _find_outside_slot(
            panel_w, panel_h, anchor, occupied_outside, gap, config.outside_order
        )
        items, lines_src, lines_tr, kv_broken, kv_total, frag_ratio = _build_dual_column_items(
            block=block,
            src_title=src_title,
            tr_title=tr_title,
            pairs=pairs,
            origin_x=ox,
            origin_y=oy,
            w_src=w_src,
            w_tr=w_tr,
            gutter=gutter,
            h_src=h_src,
            h_tr=h_tr,
            wf_src=wf_src,
            wf_tr=wf_tr,
            font_src=font_src,
            font_tr=font_tr,
            script_src=script_src,
            script_tr=script_tr,
            clause_gap=clause_gap,
            layer_name=config.layer_sidecar,
            config=config,
            sidecar_heading=heading,
        )
        cols = 2
        anti_wf = False
        cpl_src = _effective_cpl(w_src, h_src, wf_src, font_src, script_src)
        cpl_tr = _effective_cpl(w_tr, h_tr, wf_tr, font_tr, script_tr)
    else:
        # 外置保样式：上下穿插（单列超 45 行自动均衡分 2 列）
        unit_src = (
            estimate_text_width("汉", h_src, wf_src, font_src)
            if script_src == "cjk"
            else estimate_text_width("abcdefghilmnoprstu ", h_src, wf_src, font_src) / 19.0
        )
        col_w = (30.0 if script_src == "cjk" else 56.0) * unit_src
        kv_widths = [
            _kv_single_line_width(clause, src, h_src, wf_src, font_src)
            for clause, src, _ in pairs
            if clause.is_kv_dotted
        ]
        if kv_widths:
            col_w = max(col_w, max(kv_widths) + 0.5 * h_src)

        single_lines = 0
        for _clause, src, tr in pairs:
            s_l, _ = wrap_cad_text(src, col_w, h_src, wf_src, font_src)
            t_l, _ = wrap_cad_text(tr, col_w, h_tr, wf_tr, font_tr)
            single_lines += len(s_l) + len(t_l)
        cols = 2 if single_lines > config.anti_waterfall_max_lines and len(pairs) >= 4 else 1
        anti_wf = cols >= 2

        probe_items, lines_src, lines_tr, kv_broken, kv_total, _frag = _build_interleaved_items(
            block=block,
            src_title=src_title,
            tr_title=tr_title,
            pairs=pairs,
            origin_x=0.0,
            origin_y=0.0,
            col_w=col_w,
            gutter=gutter,
            cols=cols,
            h_src=h_src,
            h_tr=h_tr,
            wf_src=wf_src,
            wf_tr=wf_tr,
            font_src=font_src,
            font_tr=font_tr,
            script_src=script_src,
            script_tr=script_tr,
            intra_gap=intra_gap,
            clause_gap=clause_gap,
            layer_name=config.layer_sidecar,
            config=config,
            sidecar_heading=heading,
        )
        probe_box = _union_boxes([it.bbox for it in probe_items])
        panel_w = max(cols * col_w + (cols - 1) * gutter, probe_box[1] - probe_box[0])
        panel_h = probe_box[3] - probe_box[2]
        side, ox, oy = _find_outside_slot(
            panel_w, panel_h, anchor, occupied_outside, gap, config.outside_order
        )
        items, lines_src, lines_tr, kv_broken, kv_total, frag_ratio = _build_interleaved_items(
            block=block,
            src_title=src_title,
            tr_title=tr_title,
            pairs=pairs,
            origin_x=ox,
            origin_y=oy,
            col_w=col_w,
            gutter=gutter,
            cols=cols,
            h_src=h_src,
            h_tr=h_tr,
            wf_src=wf_src,
            wf_tr=wf_tr,
            font_src=font_src,
            font_tr=font_tr,
            script_src=script_src,
            script_tr=script_tr,
            intra_gap=intra_gap,
            clause_gap=clause_gap,
            layer_name=config.layer_sidecar,
            config=config,
            sidecar_heading=heading,
        )
        cpl_src = _effective_cpl(col_w, h_src, wf_src, font_src, script_src)
        cpl_tr = _effective_cpl(col_w, h_tr, wf_tr, font_tr, script_tr)

    used_bbox = _union_boxes([it.bbox for it in items])
    score = _compute_score(
        style=style,
        placement="outside_sidecar",
        h_ratio=h_ratio,
        cols=cols,
        cpl_src=cpl_src,
        cpl_tr=cpl_tr,
        script_src=script_src,
        script_tr=script_tr,
        lines_src=lines_src,
        lines_tr=lines_tr,
        lines_total=lines_src + lines_tr,
        fill_h=0.80,
        frag_ratio=frag_ratio,
        shift_ratio=1.0,
        is_kv_block=kv_total >= 2,
        config=config,
    )
    style_zh = "左右双栏" if style == "dual_column" else "上下穿插"
    return TrialEvaluation(
        candidate_key="A3",
        style=style,
        placement="outside_sidecar",
        feasible=True,
        reason=(
            f"图框外侧（{side}）副栏（{style_zh} 1:1 等大），原图 0 侵入、0 碰撞，"
            f"原位留轻量索引 [详见图侧双语说明 {block.block_id}]"
        ),
        score=score,
        cols=cols,
        used_bbox=used_bbox,
        cpl_src=round(cpl_src, 1),
        cpl_tr=round(cpl_tr, 1),
        lines_src=lines_src,
        lines_tr=lines_tr,
        lines_total=lines_src + lines_tr,
        height_ratio=h_ratio,
        collisions=0,
        kv_broken_count=kv_broken,
        kv_total_count=kv_total,
        anti_waterfall_split=anti_wf,
        outside_side=side,
        items=tuple(items),
    )


def _build_index_tag(block: NoteBlock, side: str, config: NotesLayoutConfig) -> PlacedTextItem:
    """为迁至图框外侧副栏的说明块在原位生成轻量索引标记。"""
    side_zh = {"right": "右侧", "below": "下方", "left": "左侧", "above": "上方"}.get(side, "外侧")
    tag_text = f"[详见图框{side_zh}双语说明 {block.block_id}]"
    h_tag = block.dominant_height * 0.85
    wf = block.dominant_width_factor
    w_tag = estimate_cad_text_width(tag_text, h_tag, wf, block.font_class)
    x = block.bbox[0]
    y = block.bbox[3] + h_tag * 1.35
    return PlacedTextItem(
        role="index_tag",
        clause_index=None,
        text=tag_text,
        lines=(tag_text,),
        x=x,
        y=y,
        width=w_tag,
        height=h_tag,
        width_factor=wf,
        bbox=(x, x + w_tag, y - h_tag, y),
        rotation=block.rotation,
        layer=config.layer_index_tag,
        font_class=block.font_class,
        column_index=0,
    )


def _select_auto_winner(
    eval_a1: TrialEvaluation,
    eval_a2: TrialEvaluation,
    eval_a3: TrialEvaluation,
    tie_break_band: float,
) -> TrialEvaluation:
    """按 Layer 2 分数择优，分差在 ``tie_break_band`` 内按 ``A1 > A2 > A3`` 确定性打破平分。"""
    feasible = [ev for ev in (eval_a1, eval_a2, eval_a3) if ev.feasible and ev.score is not None]
    assert feasible, "A3 sidecar 必然可行"
    max_score = max(ev.score.total for ev in feasible if ev.score is not None)
    tied = [
        ev
        for ev in feasible
        if ev.score is not None and (max_score - ev.score.total) <= tie_break_band + 1e-9
    ]
    tied.sort(key=lambda ev: (_TIE_BREAK_PRIORITY[ev.candidate_key], -(ev.score.total if ev.score else 0.0)))
    return tied[0]


def _build_summary_banner(
    total: int,
    dual_in: int,
    inter_in: int,
    sidecar: int,
    min_h_ratio: float,
) -> str:
    if total == 0:
        return "本次未检测到需要重排的大段设计说明块。"
    ratio_str = "1:1 等大" if min_h_ratio >= 0.995 else f"{min_h_ratio:.0%} 等大"
    parts: list[str] = []
    if dual_in:
        parts.append(f"{dual_in} 处图内左右双栏")
    if inter_in:
        parts.append(f"{inter_in} 处图内上下穿插")
    if sidecar:
        parts.append(f"{sidecar} 处已迁至图框外侧副栏")
    detail = "、".join(parts)
    tail = "，打印时请注意扩大打印窗口。" if sidecar > 0 else "，全部落在原图框内。"
    return f"{total} 处设计说明均为 {ratio_str}：{detail}{tail}"


def plan_bilingual_note_blocks(
    blocks: Sequence[NoteBlock],
    *,
    contexts: Mapping[str, BlockSpaceContext] | None = None,
    translations: Mapping[str, Mapping[int, str]] | None = None,
    title_translations: Mapping[str, str] | None = None,
    config: NotesLayoutConfig | None = None,
) -> NotesLayoutResult:
    """对聚类后的设计说明块执行四模式试排评分与正交解耦排布。"""
    cfg = config or NotesLayoutConfig()
    norm_order = normalize_outside_order(cfg.outside_order)
    if norm_order != cfg.outside_order:
        cfg = NotesLayoutConfig(
            mode=cfg.mode,
            display_mode=cfg.display_mode,
            tr_height_ratio=cfg.tr_height_ratio,
            tr_width_factor=cfg.tr_width_factor,
            outside_order=norm_order,
            line_pitch_factor=cfg.line_pitch_factor,
            intra_clause_gap=cfg.intra_clause_gap,
            clause_gap_dual=cfg.clause_gap_dual,
            clause_gap_interleaved=cfg.clause_gap_interleaved,
            clause_gap_sidecar=cfg.clause_gap_sidecar,
            column_gutter_factor=cfg.column_gutter_factor,
            safety_margin_factor=cfg.safety_margin_factor,
            outside_gap_factor=cfg.outside_gap_factor,
            anti_waterfall_max_lines=cfg.anti_waterfall_max_lines,
            min_height_ratio=cfg.min_height_ratio,
            min_cjk_chars_per_line=cfg.min_cjk_chars_per_line,
            min_latin_chars_per_line=cfg.min_latin_chars_per_line,
            max_kv_broken_ratio=cfg.max_kv_broken_ratio,
            tie_break_band=cfg.tie_break_band,
            layer_translation=cfg.layer_translation,
            layer_sidecar=cfg.layer_sidecar,
            layer_index_tag=cfg.layer_index_tag,
        )

    plans: list[NoteBlockLayoutPlan] = []
    placed_sidecar_boxes: list[Box] = []

    for block in blocks:
        ctx = (contexts or {}).get(block.block_id) or BlockSpaceContext()
        block_tr_map = (translations or {}).get(block.block_id)
        block_title_tr = (title_translations or {}).get(block.block_id)
        src_title, tr_title, pairs = _clause_texts(block, block_tr_map, block_title_tr)

        sample_src = " ".join(src for _, src, _ in pairs)
        sample_tr = " ".join(tr for _, _, tr in pairs)
        script_src = _detect_script(sample_src)
        script_tr = _detect_script(sample_tr)
        font_tr = "hershey" if script_tr == "latin" else block.font_class
        wf_tr = cfg.tr_width_factor if script_tr == "latin" else block.dominant_width_factor

        # 解析图内可用矩形（含共享图块 ref_count > 1 公共交集硬门槛）
        free_rects, shared_block_err = _resolve_in_frame_rects(block, ctx)
        if shared_block_err:
            eval_a1 = TrialEvaluation(
                candidate_key="A1",
                style="dual_column",
                placement="in_frame",
                feasible=False,
                reason=shared_block_err,
                height_ratio=min(1.0, cfg.tr_height_ratio),
            )
            eval_a2 = TrialEvaluation(
                candidate_key="A2",
                style="interleaved",
                placement="in_frame",
                feasible=False,
                reason=shared_block_err,
                height_ratio=min(1.0, cfg.tr_height_ratio),
            )
        else:
            eval_a1 = _try_dual_column_in_frame(
                block, ctx, free_rects, src_title, tr_title, pairs, script_src, script_tr, font_tr, wf_tr, cfg
            )
            eval_a2 = _try_interleaved_in_frame(
                block, ctx, free_rects, src_title, tr_title, pairs, script_src, script_tr, font_tr, wf_tr, cfg
            )

        occupied_outside: list[Box] = [
            *ctx.global_occupied_boxes,
            *ctx.obstacle_boxes,
            *placed_sidecar_boxes,
        ]
        if ctx.sheet_outer_rect is not None:
            occupied_outside.append(ctx.sheet_outer_rect)
        elif ctx.sheet_inner_rect is not None:
            occupied_outside.append(ctx.sheet_inner_rect)

        # 默认 A3 外置副栏（左右双栏样式）
        eval_a3 = _build_sidecar_evaluation(
            block=block,
            ctx=ctx,
            occupied_outside=occupied_outside,
            style="dual_column",
            src_title=src_title,
            tr_title=tr_title,
            pairs=pairs,
            script_src=script_src,
            script_tr=script_tr,
            font_tr=font_tr,
            wf_tr=wf_tr,
            config=cfg,
        )

        # Style × Placement 正交解耦路由
        migrated_outside = False
        if cfg.mode == "auto":
            chosen = _select_auto_winner(eval_a1, eval_a2, eval_a3, cfg.tie_break_band)
            migrated_outside = chosen.placement == "outside_sidecar"
        elif cfg.mode == "dual_column":
            if eval_a1.feasible:
                chosen = eval_a1
            else:
                chosen = eval_a3
                migrated_outside = True
        elif cfg.mode == "interleaved":
            if eval_a2.feasible:
                chosen = eval_a2
            else:
                # 严格保持用户指定的「上下穿插」等大样式迁出图框外！
                chosen = _build_sidecar_evaluation(
                    block=block,
                    ctx=ctx,
                    occupied_outside=occupied_outside,
                    style="interleaved",
                    src_title=src_title,
                    tr_title=tr_title,
                    pairs=pairs,
                    script_src=script_src,
                    script_tr=script_tr,
                    font_tr=font_tr,
                    wf_tr=wf_tr,
                    config=cfg,
                )
                migrated_outside = True
        else:  # cfg.mode == "sidecar"
            chosen = eval_a3
            migrated_outside = True

        if chosen.placement == "outside_sidecar" and chosen.used_bbox is not None:
            placed_sidecar_boxes.append(chosen.used_bbox)

        index_tag = (
            _build_index_tag(block, chosen.outside_side, cfg)
            if chosen.placement == "outside_sidecar"
            else None
        )
        original_texts = tuple(
            (clause.entity_ids[0], clause.source_text)
            for clause in block.clauses
            if clause.entity_ids
        )
        backup_meta = ReversibleBackupMeta(
            marker_kind="cluster_sidecar_ref" if chosen.placement == "outside_sidecar" else "cluster_replaced",
            block_id=block.block_id,
            source_entity_ids=block.entity_ids,
            original_bbox=block.bbox,
            original_texts=original_texts,
            in_frame_untouched=(chosen.placement == "outside_sidecar"),
        )
        plans.append(
            NoteBlockLayoutPlan(
                block_id=block.block_id,
                mode_requested=cfg.mode,
                selected_candidate=chosen.candidate_key,
                style=chosen.style,
                placement=chosen.placement,
                migrated_outside=migrated_outside,
                outside_side=chosen.outside_side,
                display_mode=cfg.display_mode,
                height_ratio=chosen.height_ratio,
                collisions=chosen.collisions,
                cols=chosen.cols,
                anti_waterfall_split=chosen.anti_waterfall_split,
                reason=chosen.reason,
                score=chosen.score,
                placed_items=chosen.items,
                index_tag=index_tag,
                panel_bbox=chosen.used_bbox,
                recommended_layer=(
                    cfg.layer_sidecar if chosen.placement == "outside_sidecar" else cfg.layer_translation
                ),
                backup_meta=backup_meta,
                trials={"A1": eval_a1, "A2": eval_a2, "A3": eval_a3},
            )
        )

    dual_in = sum(1 for p in plans if p.placement == "in_frame" and p.style == "dual_column")
    inter_in = sum(1 for p in plans if p.placement == "in_frame" and p.style == "interleaved")
    sidecar = sum(1 for p in plans if p.placement == "outside_sidecar")
    migrated_manual = sum(
        1 for p in plans if p.migrated_outside and p.mode_requested in {"dual_column", "interleaved"}
    )
    min_hr = min((p.height_ratio for p in plans), default=1.0)
    sides_used = tuple(dict.fromkeys(p.outside_side for p in plans if p.outside_side))
    summary = NotesLayoutSummary(
        total_blocks=len(plans),
        in_frame_dual_column=dual_in,
        in_frame_interleaved=inter_in,
        outside_sidecar=sidecar,
        migrated_from_manual=migrated_manual,
        zero_collision_all=all(p.collisions == 0 for p in plans),
        min_height_ratio=min_hr,
        outside_sides_used=sides_used,
        needs_print_window_notice=sidecar > 0,
        banner_message_zh=_build_summary_banner(len(plans), dual_in, inter_in, sidecar, min_hr),
    )
    return NotesLayoutResult(plans=tuple(plans), summary=summary)
