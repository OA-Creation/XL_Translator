"""CAD / DWG V3 等大双语排版引擎（独立无副作用子模块）。

集中承载四套经实图与 ODA 往返验证的底层几何与 DXF 写回能力，供主管道统一接入：

1. **精确 DXF 文字几何解析（:func:`resolve_dxf_text_geometry`）**：
   - 修复 ``MTEXT`` 旋转角根因：优先解析组码 ``11/21``（``text_direction`` 方向向量
     ``atan2(y, x)``），仅在向量为零或缺失时回退组码 ``50``；
   - 严格按 ``MTEXT`` 组码 ``71``（1–9 九宫对齐）与 ``TEXT/ATTRIB`` 组码 ``72/73(74) + 10/20/11/21``
     计算精确旋转有向包围盒（:class:`OrientedBox`），并在计宽时剥离
     :mod:`core.cad_control_codes` 控制码外壳（如 ``%%132`` 按 1 符号宽计）。

2. **封闭单元格 ``B3`` 混合自适应排布器（:func:`plan_closed_cell_bilingual`）**：
   - 绝对不移动任何格线顶点（防止破坏 ``INSERT`` / ``HATCH`` / ``DIMENSION``）；
   - 复用 :class:`core.cad_layout._CellIndex` 网格桶索引定位四边封闭格；
   - 宽矮格优先走 ``B1`` 同行 100% 满字高 + 工程长仿宋安全宽比 ``[0.68..0.85]``
     （严禁在原 ``width_factor=0.70`` 上二次连乘压成 ``0.49`` 畸变细条）；
   - 方窄格走 ``B2`` 单元格中心 ``(x_mid, y_mid)`` 重锚定对称等大双行（锁定 ``h_src == h_trn``），
     必要时启用 ``B2w`` 平衡三行与 ``ATTRIB`` 可逆伴生实体规划；
   - 低于 ISO 3098 / GB/T 14691 ``1.80 mm`` 可读底线时锁定底线并返回告警。

3. **局部标注 ``C3`` 零多余引线 + ``90=3`` 断线让字引擎（:func:`plan_local_callout_bilingual`）**：
   - 跨语种光学等大黄金配比：``0.95H × WF 0.85``（紧区 ``0.78``；中→外拉丁 ``0.90``）；
   - 严格执行三级铁律：Tier 1 原位紧贴（含 ``below_companion`` 跳过紧贴免译副标与同排/同列
     阵列方向一致性锁定）→ Tier 2 近距微滑（位移 ``≤ 1.8H``，0 引线）→ Tier 3 远距净空
     细引线兜底（位移 ``> 3.0H`` 才允许生成 ``LEADER``）；
   - 硬红线一票否决「其他文字 / 尺寸线 / 表格格线」碰撞；背景虚线/钢筋线仅作 ``0.6 分/线``
     平局微调，跨背景线时自动启用 DXF 原生 ``MTEXT Background Mask``（``90=3, 45=1.15``）。

4. **伴生双语图层清洗与 DXF 构建器**：
   - :func:`sanitize_companion_layer_name`：按需生成 ``<原图层>_TRANS``，清洗 DXF 非法字符、
     XREF 含 ``|`` 回落 ``XL_BILINGUAL_TRANS``、适配 R12（31 字符）与 R2000+（255 字符）长度限制；
   - :func:`ensure_companion_layer`、:func:`ensure_appid_registered`、
     :func:`build_bilingual_mtext_records` 与 :func:`build_bilingual_leader_records`。
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
import logging
import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace as _dc_replace
from typing import Any

from core.cad_columns import is_placeable_column_mtext, mtext_columns
from core.cad_control_codes import iter_cad_control_spans, should_decode_dxf_unicode
from core.text_language import (
    FOREIGN,
    LATIN_TARGET_LANGS,
    NON_LATIN_SCRIPT_RE,
    TARGET,
    base_lang,
    classify_text_language,
    has_latin_words,
)
from core.cad_layout import (
    _DESCENDER,
    _MTEXT_LINE_SPACING,
    _POLYLINE_NOT_FLAT,
    _arc_chords,
    _bulge_chords,
    _CellIndex,
    _collect_entities,
    _entity_ranges,
    _float,
    _format_number,
    _geometry,
    _has_descender,
    _horizontal_span,
    _int,
    _linetypes,
    _mtext_extent,
    _mtext_paragraphs,
    _solid,
    _style_fonts,
    _table_block_names,
    _TextBox,
    _to_local,
    _vertical_span,
    _Viewport,
    _viewport_segments,
    estimate_text_width,
    mtext_narrowing,
)
from core.cad_record_index import TrackedRecords, entity_spans
from core.cad_segment_directions import SegmentDirections
from core.internal_switches import CAD_LAYOUT_CORE, is_enabled
from core.cad_writeback import (
    APP_NAME,
    MARK_ADDED,
    MARK_COMBINED,
    MARK_REPLACED,
    MARK_RESTORE,
    MARK_SCALED,
    TRANSLATION_STYLE,
    HandleAllocator,
    _copy,
    _ensure_table_record,
    _table_bounds,
    _table_record_names,
    append_marker,
    build_replaced_payload,
    build_restore_payload,
    has_cjk,
    marker_records,
    needs_big_font,
    set_style,
)

logger = logging.getLogger(__name__)

# ── 公共常量 ──────────────────────────────────────────────────────────────────

UNIFIED_TRANSLATION_LAYER = "XL_BILINGUAL_TRANS"
COMPANION_LAYER_SUFFIX = "_TRANS"

#: 光学等大默认配比（实图标定：0.95H × WF 0.85，紧区 0.78，中→外拉丁 0.90）。
OPTICAL_HEIGHT_RATIO = 0.95
OPTICAL_WF_CJK = 0.85
OPTICAL_WF_LATIN = 0.90
OPTICAL_WF_TIGHT = 0.78

#: B3 封闭单元格工程参数（ISO 3098 / GB/T 14691）。
MIN_READABLE_HEIGHT_MM = 1.80
B1_WF_CEIL = 0.85
B1_WF_FLOOR_NORMAL = 0.72
B1_WF_FLOOR_SHORT = 0.68
B2_WF_FLOOR = 0.68
B3_INLINE_ASPECT_THRESHOLD = 2.2
B3_INLINE_HRATIO_THRESHOLD = 2.25
B3_TRIPLE_LINE_TRIGGER_RATIO = 0.85
B3_TRIPLE_LINE_MIN_GAIN = 0.15
B3_TRIPLE_LINE_MIN_HEIGHT = 1.85

#: C3 局部标注三级排布参数。
C3_BG_LINE_PENALTY = 0.6
C3_TIER1_GAP_RATIO = 0.28
C3_TIER1_INLINE_GAP_RATIO = 0.35
C3_COMPANION_MAX_GAP_RATIO = 1.20
C3_TIER2_MAX_SHIFT_RATIO = 1.80
C3_TIER3_MIN_SHIFT_RATIO = 3.00
C3_ARRAY_ALIGN_TOLERANCE_RATIO = 0.50
C3_ARRAY_MAX_SPACING_RATIO = 25.0

#: MTEXT 原生背景遮罩组码（ODA ACAD2013 实测往返 100% 保真，白底打印自动纯白）。
MTEXT_BG_MASK_DRAWING_COLOR = 3
MTEXT_BG_MASK_BORDER_OFFSET = 1.15

#: 伴生图层默认视觉参数（深色空间青蓝 TrueColor + 0.18 mm 细线宽）。
DEFAULT_LAYER_ACI_COLOR = 4
DEFAULT_LAYER_TRUE_COLOR = 3718648  # RGB(56, 189, 248)
PRINT_SLATE_TRUE_COLOR = 4674921    # RGB(71, 85, 105)
DEFAULT_LAYER_LINEWEIGHT = 18       # 0.18 mm

_MTEXT_ATTACH_TO_ALIGN: dict[int, tuple[int, int]] = {
    1: (0, 3), 2: (1, 3), 3: (2, 3),
    4: (0, 2), 5: (1, 2), 6: (2, 2),
    7: (0, 1), 8: (1, 1), 9: (2, 1),
}
_PERCENT_TOGGLE_CODES = frozenset({"%%u", "%%o", "%%k"})
_ILLEGAL_LAYER_CHAR_RE = re.compile(r'[<>\/\\\":;\?\*\|=`\x00-\x1f]')
_MTEXT_CHUNK_LIMIT = 250
_MTEXT_CHUNK_TOKEN_RE = re.compile(r"\\U\+[0-9A-Fa-f]{4}|\\M\+[1-5][0-9A-Fa-f]{4}|.", re.DOTALL)

Segment2D = tuple[float, float, float, float]

# 双语写回各级的步骤名（进度回调的第一个参数，界面运行日志里也用这几个词）。
V3_STEP_NOTES = "设计说明"
V3_STEP_CELLS = "表格格子"
V3_STEP_CALLOUTS = "图上标注"
V3_STEP_CALLOUT_WRITES = "写入图上标注"


# ── 基础几何工具与有向包围盒（OBB） ────────────────────────────────────────────


def _from_local(lx: float, ly: float, rotation_deg: float) -> tuple[float, float]:
    """将文字局部坐标系 ``(lx, ly)`` 逆旋转回世界坐标 ``(x, y)``。"""
    angle = math.radians(rotation_deg)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    return lx * cos_a - ly * sin_a, lx * sin_a + ly * cos_a


def _segment_intersects_aabb(
    x1: float, y1: float, x2: float, y2: float,
    left: float, bottom: float, right: float, top: float,
) -> bool:
    """Liang-Barsky 精确判定 2D 线段与轴对齐矩形是否相交。"""
    dx = x2 - x1
    dy = y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x1 - left), (dx, right - x1), (-dy, y1 - bottom), (dy, top - y1)):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
            continue
        t = q / p
        if p < 0.0:
            if t > t1:
                return False
            t0 = max(t0, t)
        else:
            if t < t0:
                return False
            t1 = min(t1, t)
    return t0 <= t1


@dataclass(frozen=True, slots=True)
class OrientedBox:
    """任意旋转角的 2D 有向包围盒（OBB）。"""

    cx: float
    cy: float
    width: float
    height: float
    rotation_deg: float = 0.0

    def axes(self) -> tuple[tuple[float, float], tuple[float, float]]:
        angle = math.radians(self.rotation_deg)
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        return (cos_a, sin_a), (-sin_a, cos_a)

    def corners(self) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
        (ux, uy), (vx, vy) = self.axes()
        hw, hh = self.width * 0.5, self.height * 0.5
        return (
            (self.cx - ux * hw - vx * hh, self.cy - uy * hw - vy * hh),
            (self.cx + ux * hw - vx * hh, self.cy + uy * hw - vy * hh),
            (self.cx + ux * hw + vx * hh, self.cy + uy * hw + vy * hh),
            (self.cx - ux * hw + vx * hh, self.cy - uy * hw + vy * hh),
        )

    def aabb(self) -> tuple[float, float, float, float]:
        (ux, uy), (vx, vy) = self.axes()
        hw, hh = self.width * 0.5, self.height * 0.5
        ex = abs(ux) * hw + abs(vx) * hh
        ey = abs(uy) * hw + abs(vy) * hh
        return self.cx - ex, self.cy - ey, self.cx + ex, self.cy + ey

    def local_bounds(self) -> tuple[float, float, float, float]:
        """在自身旋转坐标系中的 ``(left, right, bottom, top)``。"""
        lx, ly = _to_local(self.cx, self.cy, self.rotation_deg)
        hw, hh = self.width * 0.5, self.height * 0.5
        return lx - hw, lx + hw, ly - hh, ly + hh

    def expanded(self, pad_x: float, pad_y: float | None = None) -> OrientedBox:
        py = pad_x if pad_y is None else pad_y
        return OrientedBox(
            cx=self.cx,
            cy=self.cy,
            width=max(0.0, self.width + 2.0 * pad_x),
            height=max(0.0, self.height + 2.0 * py),
            rotation_deg=self.rotation_deg,
        )

    def intersects(self, other: OrientedBox, eps: float = 1e-6) -> bool:
        """2D 分离轴定理（SAT）精确判定两个任意角度 OBB 是否重叠。"""
        ax1, ay1, ax2, ay2 = self.aabb()
        bx1, by1, bx2, by2 = other.aabb()
        if ax2 <= bx1 + eps or bx2 <= ax1 + eps or ay2 <= by1 + eps or by2 <= ay1 + eps:
            return False
        dx = other.cx - self.cx
        dy = other.cy - self.cy
        u1, v1 = self.axes()
        u2, v2 = other.axes()
        hw1, hh1 = self.width * 0.5, self.height * 0.5
        hw2, hh2 = other.width * 0.5, other.height * 0.5
        for ax, ay in (u1, v1, u2, v2):
            dist = abs(dx * ax + dy * ay)
            r1 = hw1 * abs(u1[0] * ax + u1[1] * ay) + hh1 * abs(v1[0] * ax + v1[1] * ay)
            r2 = hw2 * abs(u2[0] * ax + u2[1] * ay) + hh2 * abs(v2[0] * ax + v2[1] * ay)
            if dist >= r1 + r2 - eps:
                return False
        return True

    def intersects_segment(self, x1: float, y1: float, x2: float, y2: float, pad: float = 0.0) -> bool:
        """将线段变换到 OBB 局部系后做精确相交判定。"""
        (ux, uy), (vx, vy) = self.axes()
        d1x, d1y = x1 - self.cx, y1 - self.cy
        d2x, d2y = x2 - self.cx, y2 - self.cy
        lx1, ly1 = d1x * ux + d1y * uy, d1x * vx + d1y * vy
        lx2, ly2 = d2x * ux + d2y * uy, d2x * vx + d2y * vy
        hw = self.width * 0.5 + pad
        hh = self.height * 0.5 + pad
        return _segment_intersects_aabb(lx1, ly1, lx2, ly2, -hw, -hh, hw, hh)

    def edge_point_toward(self, tx: float, ty: float) -> tuple[float, float]:
        """从 OBB 中心射向目标点 ``(tx, ty)`` 与 OBB 外边界的交点（确保引线不压字）。"""
        (ux, uy), (vx, vy) = self.axes()
        dx, dy = tx - self.cx, ty - self.cy
        lx = dx * ux + dy * uy
        ly = dx * vx + dy * vy
        if abs(lx) < 1e-12 and abs(ly) < 1e-12:
            return self.cx, self.cy
        hw = max(self.width * 0.5, 1e-9)
        hh = max(self.height * 0.5, 1e-9)
        scale_x = hw / abs(lx) if abs(lx) > 1e-12 else math.inf
        scale_y = hh / abs(ly) if abs(ly) > 1e-12 else math.inf
        t = min(scale_x, scale_y)
        ex, ey = lx * t, ly * t
        return self.cx + ex * ux + ey * vx, self.cy + ex * uy + ey * vy


# ── 模块 1：控制码剥离计宽与精确 DXF 文字几何解析 ────────────────────────────────


def strip_dxf_control_shells(text: str) -> str:
    """将 CAD 控制码归一化为等价显示串，使计宽与实际渲染宽度一致。

    - ``%%132`` / ``%%c`` / ``%%d`` / ``%%p`` / ``%%%`` 等单字符控制码按 1 符号宽计；
    - ``%%u`` / ``%%o`` / ``%%k``、MTEXT 格式参数（``\\W0.85;`` / ``\\H...;`` / ``\\f...;``）、
      分组花括号 ``{}`` 与开关（``\\L``/``\\O``/``\\K``）计 0 宽；
    - ``\\P`` / ``\\N`` 转为换行符 ``\\n``；``\\~`` 转为空格；``\\\\``/``\\{``/``\\}`` 保留字面 1 字符；
    - ``\\U+XXXX`` 还原为 1 字符；``\\S上^下;`` 取分子分母较宽的一侧计宽；
    - ``%<\\...>%`` 动态字段外壳剥离。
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
            if tok.lower() in _PERCENT_TOGGLE_CODES:
                pass
            elif tok == "%%%":
                parts.append("%")
            else:
                # %%c / %%d / %%p / %%132 等在 CAD 中均只渲染为 1 个工程符号。
                parts.append("x")
        elif kind == "unicode":
            try:
                cp = int(tok[3:], 16)
                parts.append(chr(cp))
            except ValueError as exc:
                logger.debug("无效的 DXF Unicode 转义 %r，按单字符计宽：%s", tok, exc)
                parts.append("x")
        elif kind == "stack":
            body = tok[2:-1]
            sep_pos = next((i for i, ch in enumerate(body) if ch in "^/#"), -1)
            if sep_pos >= 0:
                left_s = strip_dxf_control_shells(body[:sep_pos])
                right_s = strip_dxf_control_shells(body[sep_pos + 1:])
                parts.append(left_s if len(left_s) >= len(right_s) else right_s)
            else:
                parts.append(strip_dxf_control_shells(body))
        elif kind == "mtext_escape":
            if tok == "\\~":
                parts.append(" ")
            elif len(tok) == 2:
                parts.append(tok[1])
        elif kind == "mtext_toggle":
            if tok in {"\\P", "\\N"}:
                parts.append("\n")
        elif kind == "symbol":
            parts.append(tok)
        elif kind in {"mtext_param", "mtext_brace", "field", "stack_open", "stack_close"}:
            pass
        elif kind == "stack_sep":
            parts.append("/")
        cursor = span.end
    if cursor < len(value):
        parts.append(value[cursor:])
    return "".join(parts)


def estimate_clean_text_width(
    text: str,
    height: float,
    width_factor: float = 1.0,
    font_class: str = "shx",
) -> float:
    """剥离 CAD 控制码外壳后，估算单行（或多行中最宽行）文字的渲染宽度。"""
    cleaned = strip_dxf_control_shells(text)
    if not cleaned:
        return 0.0
    lines = cleaned.split("\n")
    return max(estimate_text_width(line, height, width_factor, font_class) for line in lines)


@dataclass(frozen=True, slots=True)
class DxfTextGeometry:
    """解析后的 DXF 文字实体精确几何信息。"""

    entity_type: str
    text: str
    clean_text: str
    anchor_x: float
    anchor_y: float
    rotation_deg: float
    height: float
    width_factor: float
    halign: int
    valign: int
    attachment_point: int
    ref_width: float
    layer: str
    style: str
    font_class: str
    obb: OrientedBox
    local_left: float
    local_right: float
    local_bottom: float
    local_top: float
    line_count: int = 1


def _extract_entity_fields(
    entity_records: Sequence[Any],
    entity_type: str | None = None,
) -> tuple[str, dict[int, str], str]:
    """从单个实体记录序列提取 ``(entity_type, fields, raw_text)``。"""
    records = list(entity_records)
    resolved_type = (entity_type or "").strip().upper()
    start_idx = 0
    if records and records[0].code == 0:
        resolved_type = resolved_type or str(records[0].value).strip().upper()
        start_idx = 1
    if not resolved_type:
        resolved_type = "TEXT"
    fields: dict[int, str] = {}
    text_parts: list[str] = []
    for record in records[start_idx:]:
        if record.code == 101:
            break
        if record.code in {1, 3}:
            if resolved_type == "MTEXT" or record.code == 1:
                text_parts.append(str(record.value))
            continue
        fields.setdefault(record.code, str(record.value))
    return resolved_type, fields, "".join(text_parts)


def resolve_dxf_text_geometry(
    entity_records: Sequence[Any],
    *,
    entity_type: str | None = None,
    font_class: str | None = None,
    style_fonts: Mapping[str, str] | None = None,
    text_override: str | None = None,
    use_column_extents: bool = False,
) -> DxfTextGeometry:
    """精确解析 ``TEXT`` / ``ATTRIB`` / ``ATTDEF`` / ``MTEXT`` 的方向角、对齐基点与旋转 OBB。

    - 对 ``MTEXT`` 优先使用组码 ``11/21``（``text_direction`` 方向向量 ``atan2(y, x)``），
      仅当向量为零或缺失时回退组码 ``50``，并严格按组码 ``71``（1–9 九宫对齐）计算 OBB；
    - 对 ``TEXT`` / ``ATTRIB`` / ``ATTDEF`` 按组码 ``72`` + ``73``（属性用 ``74``）与
      ``10/20`` / ``11/21`` 计算精确对齐位置与 OBB；
    - 计宽时剥离 :mod:`core.cad_control_codes` 控制码外壳（如 ``%%132`` 计 1 符号宽）。
    """
    etype, fields, raw_text = _extract_entity_fields(entity_records, entity_type)
    raw = raw_text if text_override is None else text_override
    clean = strip_dxf_control_shells(raw)
    layer = str(fields.get(8, "0")).strip() or "0"
    style = str(fields.get(7, "STANDARD")).strip() or "STANDARD"
    if font_class is not None:
        resolved_font = font_class
    elif style_fonts is not None:
        resolved_font = style_fonts.get(style.upper(), "shx")
    else:
        resolved_font = "shx" if has_cjk(clean) else "hershey"

    height = max(_float(fields.get(40), 0.0), 0.0)
    ref_width = 0.0
    attachment_point = 0
    line_count = 1

    if etype == "MTEXT":
        # MTEXT 旋转根因修复：优先解析 11/21 方向向量，仅零向量或缺失时回退组码 50。
        has_dir_vec = 11 in fields or 21 in fields
        dx = _float(fields.get(11), 0.0)
        dy = _float(fields.get(21), 0.0)
        if has_dir_vec and math.hypot(dx, dy) > 1e-9:
            rotation_deg = math.degrees(math.atan2(dy, dx)) % 360.0
        else:
            rotation_deg = _float(fields.get(50), 0.0) % 360.0

        anchor_x = _float(fields.get(10), 0.0)
        anchor_y = _float(fields.get(20), 0.0)
        attachment_point = _int(fields.get(71), 1)
        if attachment_point not in _MTEXT_ATTACH_TO_ALIGN:
            attachment_point = 1
        halign, valign = _MTEXT_ATTACH_TO_ALIGN[attachment_point]
        width_factor = mtext_narrowing(raw)
        if width_factor <= 0.0:
            width_factor = 1.0
        ref_width = max(_float(fields.get(41), 0.0), 0.0)
        cols = (
            mtext_columns(entity_records[1:] if entity_records and entity_records[0].code == 0 else entity_records)
            if use_column_extents
            else None
        )
        if use_column_extents:
            if cols is not None and cols.count == 1 and cols.width > 0.0 and math.isfinite(cols.width):
                ref_width = cols.width
            raw_paragraphs = _mtext_paragraphs(raw.replace("^J", "\\P"), height)
            paragraphs = [(factor, strip_dxf_control_shells(text)) for factor, text in raw_paragraphs] or [(1.0, "")]
            nonempty_factors = [factor for factor, text in paragraphs if text.strip()]
            eff_height = max((height * factor for factor in nonempty_factors), default=height)
            box_w, box_h = _mtext_extent(paragraphs, height, ref_width, resolved_font, width_factor)
            recorded_w = (
                cols.extents_width
                if cols is not None and cols.count == 1
                else _float(fields.get(42), 0.0)
            )
            if (
                text_override is None
                and recorded_w > box_w
                and math.isfinite(recorded_w)
                and (box_w <= 0.0 or recorded_w <= max(box_w * 4.0, eff_height * 100.0))
                and (ref_width <= 0.0 or recorded_w <= ref_width * 1.05)
            ):
                box_w = recorded_w
            recorded_h = (
                cols.extents_height
                if cols is not None and cols.count == 1
                else _float(fields.get(43), 0.0)
            )
            if (
                text_override is None
                and recorded_h > box_h
                and math.isfinite(recorded_h)
                and (box_h <= 0.0 or recorded_h <= max(box_h * 4.0, eff_height * 100.0))
            ):
                box_h = recorded_h
            if eff_height > 0.0 and box_h > eff_height:
                line_count = max(1, round(1.0 + (box_h - eff_height) / (_MTEXT_LINE_SPACING * eff_height)))
            if nonempty_factors and max(nonempty_factors) - min(nonempty_factors) <= 1e-3:
                cand_h = height * nonempty_factors[0]
                if height > 0.0 and 0.25 * height <= cand_h <= 4.0 * height:
                    height = cand_h
        else:
            paragraphs = [(1.0, line) for line in clean.split("\n")] or [(1.0, "")]
            box_w, box_h = _mtext_extent(paragraphs, height, ref_width, resolved_font, width_factor)
            if height > 0.0 and box_h > height:
                line_count = max(1, round(1.0 + (box_h - height) / (_MTEXT_LINE_SPACING * height)))
        if box_h <= 0.0:
            box_h = height
        lx, ly = _to_local(anchor_x, anchor_y, rotation_deg)
        local_left, local_right = _horizontal_span(halign, lx, box_w)
        local_bottom, local_top = _vertical_span(valign, ly, box_h)
    else:
        rotation_deg = _float(fields.get(50), 0.0) % 360.0
        halign = _int(fields.get(72), 0)
        valign = _int(fields.get(74 if etype in {"ATTRIB", "ATTDEF"} else 73), 0)
        width_factor = _float(fields.get(41), 1.0)
        if width_factor <= 0.0:
            width_factor = 1.0
        x10, y20 = _float(fields.get(10), 0.0), _float(fields.get(20), 0.0)
        has_second = 11 in fields or 21 in fields
        x11, y21 = _float(fields.get(11), x10), _float(fields.get(21), y20)

        if halign in {3, 5} and has_second:
            # 72=3（Aligned）/ 72=5（Fit）：两端点 (10,20) 到 (11,21) 精确决定宽度与方向。
            span_dx, span_dy = x11 - x10, y21 - y20
            span_len = math.hypot(span_dx, span_dy)
            if span_len > 1e-9:
                rotation_deg = math.degrees(math.atan2(span_dy, span_dx)) % 360.0
            anchor_x, anchor_y = (x10 + x11) * 0.5, (y20 + y21) * 0.5
            box_w = span_len if span_len > 1e-9 else estimate_clean_text_width(raw, height, width_factor, resolved_font)
            lx, ly = _to_local(anchor_x, anchor_y, rotation_deg)
            local_left, local_right = lx - box_w * 0.5, lx + box_w * 0.5
            local_bottom, local_top = ly, ly + height
        else:
            if (halign or valign) and has_second:
                anchor_x, anchor_y = x11, y21
            else:
                anchor_x, anchor_y = x10, y20
            box_w = estimate_clean_text_width(raw, height, width_factor, resolved_font)
            lx, ly = _to_local(anchor_x, anchor_y, rotation_deg)
            local_left, local_right = _horizontal_span(halign, lx, box_w)
            local_bottom, local_top = _vertical_span(valign, ly, height)

    local_cx = (local_left + local_right) * 0.5
    local_cy = (local_bottom + local_top) * 0.5
    world_cx, world_cy = _from_local(local_cx, local_cy, rotation_deg)
    obb = OrientedBox(
        cx=world_cx,
        cy=world_cy,
        width=max(0.0, local_right - local_left),
        height=max(0.0, local_top - local_bottom),
        rotation_deg=rotation_deg,
    )
    return DxfTextGeometry(
        entity_type=etype,
        text=raw,
        clean_text=clean,
        anchor_x=anchor_x,
        anchor_y=anchor_y,
        rotation_deg=rotation_deg,
        height=height,
        width_factor=width_factor,
        halign=halign,
        valign=valign,
        attachment_point=attachment_point,
        ref_width=ref_width,
        layer=layer,
        style=style,
        font_class=resolved_font,
        obb=obb,
        local_left=local_left,
        local_right=local_right,
        local_bottom=local_bottom,
        local_top=local_top,
        line_count=line_count,
    )


# ── 模块 2：封闭单元格 B3 宽高混合自适应排布器 ─────────────────────────────────


@dataclass(frozen=True, slots=True)
class ClosedCellBounds:
    """文字局部坐标系中的封闭单元格四边范围 ``(x_min, x_max, y_min, y_max)``。"""

    x_min: float
    x_max: float
    y_min: float
    y_max: float
    rotation_deg: float = 0.0

    @property
    def width(self) -> float:
        return max(0.0, self.x_max - self.x_min)

    @property
    def height(self) -> float:
        return max(0.0, self.y_max - self.y_min)

    @property
    def x_mid(self) -> float:
        return (self.x_min + self.x_max) * 0.5

    @property
    def y_mid(self) -> float:
        return (self.y_min + self.y_max) * 0.5

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height > 1e-9 else math.inf


class ClosedCellGridIndex:
    """基于 :class:`core.cad_layout._CellIndex` 网格桶的封闭单元格 O(log(S/B)) 查询索引。"""

    def __init__(self, segments: Sequence[Segment2D], rotation_deg: float = 0.0) -> None:
        self.rotation_deg = rotation_deg % 360.0
        self._index: _CellIndex | None = None
        if not segments:
            return
        xs: list[float] = []
        ys: list[float] = []
        for x1, y1, x2, y2 in segments:
            lx1, ly1 = _to_local(x1, y1, self.rotation_deg)
            lx2, ly2 = _to_local(x2, y2, self.rotation_deg)
            xs.extend((lx1, lx2))
            ys.extend((ly1, ly2))
        extent = (min(xs), max(xs), min(ys), max(ys))
        self._index = _CellIndex(segments, self.rotation_deg, extent)

    def find_cell(self, geometry: DxfTextGeometry | OrientedBox) -> ClosedCellBounds | None:
        """定位包裹目标文字的最小封闭单元格；未处于四边封闭格内时返回 ``None``。"""
        if self._index is None:
            return None
        if isinstance(geometry, DxfTextGeometry):
            left, right = geometry.local_left, geometry.local_right
            bottom, top = geometry.local_bottom, geometry.local_top
            if abs((geometry.rotation_deg - self.rotation_deg) % 360.0) > 1e-3:
                corners = [_to_local(cx, cy, self.rotation_deg) for cx, cy in geometry.obb.corners()]
                left = min(pt[0] for pt in corners)
                right = max(pt[0] for pt in corners)
                bottom = min(pt[1] for pt in corners)
                top = max(pt[1] for pt in corners)
        else:
            corners = [_to_local(cx, cy, self.rotation_deg) for cx, cy in geometry.corners()]
            left = min(pt[0] for pt in corners)
            right = max(pt[0] for pt in corners)
            bottom = min(pt[1] for pt in corners)
            top = max(pt[1] for pt in corners)
        found = self._index.cell(_TextBox(-1, left, right, bottom, top))
        if found is None or found.right <= found.left or found.top <= found.bottom:
            return None
        return ClosedCellBounds(
            x_min=found.left,
            x_max=found.right,
            y_min=found.bottom,
            y_max=found.top,
            rotation_deg=self.rotation_deg,
        )


@dataclass(frozen=True, slots=True)
class CellTextSlot:
    """封闭格内单行文字的精确落位方案。"""

    role: str           # "combined" | "source" | "translation"
    text: str
    local_x: float
    local_y: float
    world_x: float
    world_y: float
    height: float
    width_factor: float
    estimated_width: float
    halign: int = 1     # 1 = 水平居中
    valign: int = 2     # 2 = 竖向居中
    entity_action: str = "update_text"  # "update_text" | "add_text" | "update_attrib" | "add_companion_text"
    xdata_marker: str = MARK_SCALED
    obb: OrientedBox = OrientedBox(0.0, 0.0, 0.0, 0.0, 0.0)


@dataclass(frozen=True, slots=True)
class ClosedCellBilingualPlan:
    """封闭单元格 ``B3`` 混合自适应完整排版结果（绝对不移动任何格线）。"""

    strategy: str  # "b1_inline" | "b2_symmetric_2line" | "b2w_balanced_3line" | "b3_micro_floor"
    cell: ClosedCellBounds
    source_height: float
    translation_height: float
    slots: tuple[CellTextSlot, ...]
    reanchored_to_center: bool = True
    attrib_keep_original_for_source: bool = False
    micro_cell_warning: str | None = None
    fits_cell: bool = True


def _infer_font_class(text: str, explicit: str | None) -> str:
    if explicit is not None:
        return explicit
    return "shx" if has_cjk(text) else "hershey"


def _balanced_word_splits(text: str) -> list[tuple[str, str]]:
    """枚举按词边界将长句拆成两行的全部候选切分。"""
    words = text.strip().split()
    if len(words) < 2:
        return []
    return [
        (" ".join(words[:idx]), " ".join(words[idx:]))
        for idx in range(1, len(words))
    ]


def _make_cell_slot(
    *,
    role: str,
    text: str,
    local_x: float,
    local_y: float,
    height: float,
    width_factor: float,
    font_class: str,
    rotation_deg: float,
    entity_action: str,
    xdata_marker: str,
) -> CellTextSlot:
    est_w = estimate_clean_text_width(text, height, width_factor, font_class)
    wx, wy = _from_local(local_x, local_y, rotation_deg)
    obb = OrientedBox(cx=wx, cy=wy, width=est_w, height=height, rotation_deg=rotation_deg)
    return CellTextSlot(
        role=role,
        text=text,
        local_x=local_x,
        local_y=local_y,
        world_x=wx,
        world_y=wy,
        height=height,
        width_factor=width_factor,
        estimated_width=est_w,
        halign=1,
        valign=2,
        entity_action=entity_action,
        xdata_marker=xdata_marker,
        obb=obb,
    )


def _safe_line_wf(
    unit_width: float,
    height: float,
    avail_w: float,
    wf_floor: float,
    wf_preferred: float,
) -> float:
    """计算绝对字宽比（严禁在原 width_factor 上二次连乘压成 < wf_floor 畸变细条）。"""
    if unit_width <= 1e-9 or height <= 1e-9:
        return max(wf_floor, min(1.0, wf_preferred))
    wf_cap = max(wf_floor, min(1.0, wf_preferred))
    if unit_width * height * wf_cap <= avail_w + 1e-9:
        return wf_cap
    needed = avail_w / (unit_width * height)
    return max(wf_floor, min(wf_cap, needed))


def _layout_stacked_slots(
    *,
    line_specs: Sequence[tuple[str, str, str, float]],  # (role, text, font_class, unit_width)
    height: float,
    gap_ratio: float,
    cell: ClosedCellBounds,
    avail_w: float,
    wf_floor: float,
    wf_preferred: float,
    entity_type: str,
) -> tuple[CellTextSlot, ...]:
    """按 ``y_mid`` 对称重锚定排布 N 行完全等大文字，保证上下留白严格对称（含下伸笔画）。"""
    n_lines = len(line_specs)
    bottom_text = line_specs[-1][1]
    desc = (_DESCENDER * height) if _has_descender(bottom_text) else 0.0
    gap = gap_ratio * height
    block_top = cell.y_mid + (n_lines * height + (n_lines - 1) * gap - desc) * 0.5
    is_attrib = entity_type.upper() == "ATTRIB"
    slots: list[CellTextSlot] = []
    source_used = False
    for idx, (role, text, fclass, unit_w) in enumerate(line_specs):
        line_top = block_top - idx * (height + gap)
        line_cy = line_top - height * 0.5
        wf = _safe_line_wf(unit_w, height, avail_w, wf_floor, wf_preferred)
        if role == "source" and not source_used:
            source_used = True
            action = "update_attrib" if is_attrib else "update_text"
            marker = MARK_SCALED
        else:
            action = "add_companion_text" if is_attrib else "add_text"
            marker = MARK_ADDED
        slots.append(_make_cell_slot(
            role=role,
            text=text,
            local_x=cell.x_mid,
            local_y=line_cy,
            height=height,
            width_factor=wf,
            font_class=fclass,
            rotation_deg=cell.rotation_deg,
            entity_action=action,
            xdata_marker=marker,
        ))
    return tuple(slots)


def plan_closed_cell_bilingual(
    source_text: str,
    translated_text: str,
    cell: ClosedCellBounds | tuple[float, float, float, float],
    orig_height: float,
    *,
    orig_width_factor: float = 1.0,
    entity_type: str = "TEXT",
    font_class_src: str | None = None,
    font_class_trn: str | None = None,
    display_mode: str = "source_first",
    separator: str = " / ",
    min_readable_height: float = MIN_READABLE_HEIGHT_MM,
    pad_h: float | None = None,
    pad_v: float | None = None,
) -> ClosedCellBilingualPlan:
    """封闭单元格 ``B3`` 宽高混合自适应双语排布器（绝不改格线，锁定等大字高）。

    决策顺序：
    1. **B1 同行 100% 满字高**：``aspect >= 2.2`` 或 ``H_cell / h_orig < 2.25``，且同行
       ``原文 / 译文`` 在安全窄字宽比 ``[0.68..0.85]`` 内可完整放入时同行居中排布；
       绝不在原 ``width_factor=0.70`` 上二次连乘压成 ``0.49``；
    2. **B2 中心重锚定对称等大双行**：收回 ``ha=0`` 左侧偏心与顶部死区，将原文与译文以
       完全等大字高 ``h_src == h_trn`` 对称排布在 ``(x_mid, y_mid)``；
    3. **B2w 平衡三行**：当 ``h_2line < 0.85 * h_orig`` 且译文可按词拆分为两行、使三行
       等大字高提升 ``> 0.15`` 且 ``≥ 1.85`` 时自动切换三行对称排布；
    4. **微格 ``1.80 mm`` 可读底线告警**：当求解字高低于可读底线时锁定底线并写入
       ``micro_cell_warning``。
    """
    bounds = (
        cell
        if isinstance(cell, ClosedCellBounds)
        else ClosedCellBounds(cell[0], cell[1], cell[2], cell[3])
    )
    h_orig = max(float(orig_height), 1e-6)
    src = str(source_text or "").strip()
    trn = str(translated_text or "").strip()
    f_src = _infer_font_class(src, font_class_src)
    f_trn = _infer_font_class(trn, font_class_trn)
    f_sep = "hershey"

    eff_pad_h = pad_h if pad_h is not None else min(0.25 * h_orig, 0.08 * bounds.width)
    eff_pad_v = pad_v if pad_v is not None else min(0.12 * h_orig, 0.08 * bounds.height)
    avail_w = max(bounds.width - 2.0 * eff_pad_h, 0.0)
    avail_h = max(bounds.height - 2.0 * eff_pad_v, 0.0)

    u_src = estimate_clean_text_width(src, 1.0, 1.0, f_src)
    u_trn = estimate_clean_text_width(trn, 1.0, 1.0, f_trn)
    u_sep = estimate_clean_text_width(separator, 1.0, 1.0, f_sep)
    u_inline = u_src + u_sep + u_trn

    h_ratio = bounds.height / h_orig
    aspect = bounds.aspect
    is_attrib = entity_type.upper() == "ATTRIB"
    trn_first = display_mode == "translation_first"

    # ── Step 1: 宽矮格或极矮格优先走 B1 同行 100% 满字高 + 工程长仿宋安全宽比 ──
    wf_floor_b1 = B1_WF_FLOOR_NORMAL if h_ratio >= 2.2 else B1_WF_FLOOR_SHORT
    inline_text = f"{trn}{separator}{src}" if trn_first else f"{src}{separator}{trn}"
    desc_inline = (_DESCENDER * h_orig) if _has_descender(inline_text) else 0.0
    inline_v_fits = (h_orig + desc_inline) <= bounds.height + 1e-9
    if (
        (aspect >= B3_INLINE_ASPECT_THRESHOLD or h_ratio < B3_INLINE_HRATIO_THRESHOLD)
        and inline_v_fits
        and u_inline * h_orig * wf_floor_b1 <= avail_w + 1e-9
    ):
        # 直接在绝对工程安全区间 [wf_floor_b1, B1_WF_CEIL] 内求解，严禁二次连乘原 width_factor。
        if u_inline > 1e-9:
            wf_b1 = min(B1_WF_CEIL, avail_w / (u_inline * h_orig))
            wf_b1 = max(wf_floor_b1, wf_b1)
        else:
            wf_b1 = B1_WF_CEIL
        est_w = u_inline * h_orig * wf_b1
        y_center = bounds.y_mid + desc_inline * 0.5
        wx, wy = _from_local(bounds.x_mid, y_center, bounds.rotation_deg)
        slot = CellTextSlot(
            role="combined",
            text=inline_text,
            local_x=bounds.x_mid,
            local_y=y_center,
            world_x=wx,
            world_y=wy,
            height=h_orig,
            width_factor=wf_b1,
            estimated_width=est_w,
            halign=1,
            valign=2,
            entity_action="update_attrib" if is_attrib else "update_text",
            xdata_marker=MARK_COMBINED,
            obb=OrientedBox(wx, wy, est_w, h_orig, bounds.rotation_deg),
        )
        return ClosedCellBilingualPlan(
            strategy="b1_inline",
            cell=bounds,
            source_height=h_orig,
            translation_height=h_orig,
            slots=(slot,),
            reanchored_to_center=True,
            attrib_keep_original_for_source=False,
            micro_cell_warning=None,
            fits_cell=True,
        )

    # ── Step 2: 单元格中心重锚定对称等大双行（锁定 h_src == h_trn） ────────────
    bottom_text_2 = src if trn_first else trn
    desc_2 = _DESCENDER if _has_descender(bottom_text_2) else 0.0
    v_div2 = 2.0 + 0.20 + desc_2
    max_u_floor = max(u_src, u_trn) * B2_WF_FLOOR
    h_w2 = avail_w / max_u_floor if max_u_floor > 1e-9 else h_orig
    h_v2 = avail_h / v_div2 if v_div2 > 1e-9 else h_orig
    h_2line = min(h_orig, h_v2, h_w2)

    wf_pref = max(B2_WF_FLOOR, min(1.0, orig_width_factor if orig_width_factor > 0 else 1.0))

    # ── Step 2b: 评估 B2w 平衡三行等大折行（长译文可拆为两行且字高明显提升） ────
    min_triple_h = min(B3_TRIPLE_LINE_MIN_HEIGHT, min_readable_height * (1.85 / 1.80))
    if h_2line < B3_TRIPLE_LINE_TRIGGER_RATIO * h_orig:
        splits = _balanced_word_splits(trn)
        best_triple: tuple[float, float, str, str] | None = None
        for part1, part2 in splits:
            u_p1 = estimate_clean_text_width(part1, 1.0, 1.0, f_trn)
            u_p2 = estimate_clean_text_width(part2, 1.0, 1.0, f_trn)
            last_line = src if trn_first else part2
            desc_3 = _DESCENDER if _has_descender(last_line) else 0.0
            v_div3 = 3.0 + 2.0 * 0.18 + desc_3
            u_max3 = max(u_src, u_p1, u_p2) * B2_WF_FLOOR
            h_w3 = avail_w / u_max3 if u_max3 > 1e-9 else h_orig
            h_v3 = avail_h / v_div3
            h_3 = min(h_orig, h_v3, h_w3)
            balance_diff = abs(u_p1 - u_p2)
            if best_triple is None or (h_3 > best_triple[0] + 1e-6) or (
                abs(h_3 - best_triple[0]) <= 1e-6 and balance_diff < best_triple[1]
            ):
                best_triple = (h_3, balance_diff, part1, part2)

        if best_triple is not None:
            h_3line, _diff, p1, p2 = best_triple
            if h_3line > h_2line + B3_TRIPLE_LINE_MIN_GAIN and h_3line >= min_triple_h:
                u_p1 = estimate_clean_text_width(p1, 1.0, 1.0, f_trn)
                u_p2 = estimate_clean_text_width(p2, 1.0, 1.0, f_trn)
                if trn_first:
                    line_specs_3 = [
                        ("translation", p1, f_trn, u_p1),
                        ("translation", p2, f_trn, u_p2),
                        ("source", src, f_src, u_src),
                    ]
                else:
                    line_specs_3 = [
                        ("source", src, f_src, u_src),
                        ("translation", p1, f_trn, u_p1),
                        ("translation", p2, f_trn, u_p2),
                    ]
                slots_3 = _layout_stacked_slots(
                    line_specs=line_specs_3,
                    height=h_3line,
                    gap_ratio=0.18,
                    cell=bounds,
                    avail_w=avail_w,
                    wf_floor=B2_WF_FLOOR,
                    wf_preferred=wf_pref,
                    entity_type=entity_type,
                )
                return ClosedCellBilingualPlan(
                    strategy="b2w_balanced_3line",
                    cell=bounds,
                    source_height=h_3line,
                    translation_height=h_3line,
                    slots=slots_3,
                    reanchored_to_center=True,
                    attrib_keep_original_for_source=is_attrib,
                    micro_cell_warning=None,
                    fits_cell=True,
                )

    # ── Step 3: 极限微格 1.80 mm 可读底线保底告警 或 标准 B2 对称双行 ───────────
    line_specs_2 = (
        [("translation", trn, f_trn, u_trn), ("source", src, f_src, u_src)]
        if trn_first
        else [("source", src, f_src, u_src), ("translation", trn, f_trn, u_trn)]
    )
    eff_floor = min(h_orig, min_readable_height)
    if h_2line < eff_floor - 1e-9:
        slots_micro = _layout_stacked_slots(
            line_specs=line_specs_2,
            height=eff_floor,
            gap_ratio=0.15,
            cell=bounds,
            avail_w=avail_w,
            wf_floor=B2_WF_FLOOR,
            wf_preferred=wf_pref,
            entity_type=entity_type,
        )
        warning = (
            f"单元格空间不足（计算等大字高 {h_2line:.2f} mm < {eff_floor:.2f} mm），"
            f"已锁定 {eff_floor:.2f} mm 工程可读底线，建议人工复核或使用缩写译文"
        )
        return ClosedCellBilingualPlan(
            strategy="b3_micro_floor",
            cell=bounds,
            source_height=eff_floor,
            translation_height=eff_floor,
            slots=slots_micro,
            reanchored_to_center=True,
            attrib_keep_original_for_source=is_attrib,
            micro_cell_warning=warning,
            fits_cell=False,
        )

    slots_2 = _layout_stacked_slots(
        line_specs=line_specs_2,
        height=h_2line,
        gap_ratio=0.20,
        cell=bounds,
        avail_w=avail_w,
        wf_floor=B2_WF_FLOOR,
        wf_preferred=wf_pref,
        entity_type=entity_type,
    )
    return ClosedCellBilingualPlan(
        strategy="b2_symmetric_2line",
        cell=bounds,
        source_height=h_2line,
        translation_height=h_2line,
        slots=slots_2,
        reanchored_to_center=True,
        attrib_keep_original_for_source=is_attrib,
        micro_cell_warning=None,
        fits_cell=True,
    )


# ── 模块 3：局部标注 C3 零多余引线 + 90=3 断线让字引擎 ───────────────────────────


def optical_bilingual_size(
    source_height: float,
    *,
    target_is_cjk: bool = True,
    tight: bool = False,
) -> tuple[float, float]:
    """返回跨语种光学等大黄金配比 ``(translation_height, width_factor)``。

    - 外→中（``target_is_cjk=True``）：``0.95H × WF 0.85``（紧区兜底 ``0.78``）；
    - 中→外（``target_is_cjk=False``）：``0.95H × WF 0.90``（紧区兜底 ``0.78``）。
    """
    h = max(float(source_height), 1e-6) * OPTICAL_HEIGHT_RATIO
    if tight:
        return h, OPTICAL_WF_TIGHT
    return h, (OPTICAL_WF_CJK if target_is_cjk else OPTICAL_WF_LATIN)


@dataclass(frozen=True, slots=True)
class CalloutItem:
    """待排布的单条局部构件/配筋标注输入。"""

    callout_id: str
    source_text: str
    translated_text: str
    source_obb: OrientedBox
    source_layer: str = "0"
    font_class: str | None = None
    target_is_cjk: bool | None = None
    char_height: float | None = None
    wrap_width: float = 0.0


@dataclass(frozen=True, slots=True)
class CalloutObstacles:
    """局部标注避让的障碍集合（硬障碍一票否决，背景细线仅轻权计分并触发 90=3 遮罩）。"""

    text_obstacles: Sequence[OrientedBox] = ()
    exempt_text_obstacles: Sequence[OrientedBox] = ()
    dimension_segments: Sequence[Segment2D] = ()
    table_segments: Sequence[Segment2D] = ()
    background_segments: Sequence[Segment2D] = ()


@dataclass(frozen=True, slots=True)
class CalloutPlacement:
    """``C3`` 单条局部标注的最终排布决策。"""

    callout_id: str
    translated_text: str
    tier: int                  # 1 = 原位紧贴 | 2 = 近距微滑 | 3 = 远距极细引线
    slot: str                  # above_flush | below_flush | below_companion | right_inline | left_inline | tier2_slide | tier3_leader
    obb: OrientedBox
    height: float
    width_factor: float
    displacement_ratio: float  # 相对原文字高的位移倍数
    has_leader: bool = False
    leader_points: tuple[tuple[float, float], ...] = ()
    use_background_mask: bool = False
    mask_flags: int = 0
    mask_border_offset: float = 0.0
    crossed_background_count: int = 0
    array_locked: bool = False
    target_layer: str = ""
    ref_width: float = 0.0
    attachment_point: int = 5


def _safe_cell_size(cell_size: float) -> float:
    return cell_size if math.isfinite(cell_size) and cell_size > 1e-3 else 1e-3


def _is_finite_obb(box: OrientedBox) -> bool:
    return (
        math.isfinite(box.cx)
        and math.isfinite(box.cy)
        and math.isfinite(box.width)
        and math.isfinite(box.height)
        and math.isfinite(box.rotation_deg)
    )


def _grid_cell_range(
    min_x: float,
    min_y: float,
    max_x: float,
    max_y: float,
    inv_cell: float,
    max_cells: int,
) -> tuple[int, int, int, int] | None:
    """计算轴对齐框覆盖的网格下标范围 ``(ix0, ix1, iy0, iy1)``。

    - 坐标含 ``NaN`` 或包围盒倒置（``min > max``）时返回 ``(1, 0, 1, 0)``（空范围，0 次迭代）；
    - 坐标含 ``±inf``、乘以 ``inv_cell`` 溢出、或覆盖格数超过 ``max_cells`` 时返回 ``None``，
      由调用方退回线性扫描（不建百万次循环，也不抛 ``OverflowError`` / ``ValueError``）。
    """
    if math.isnan(min_x) or math.isnan(min_y) or math.isnan(max_x) or math.isnan(max_y):
        return (1, 0, 1, 0)
    if min_x > max_x or min_y > max_y:
        return (1, 0, 1, 0)
    sx0, sx1 = min_x * inv_cell, max_x * inv_cell
    sy0, sy1 = min_y * inv_cell, max_y * inv_cell
    if not (math.isfinite(sx0) and math.isfinite(sx1) and math.isfinite(sy0) and math.isfinite(sy1)):
        return None
    ix0, ix1 = math.floor(sx0), math.floor(sx1)
    iy0, iy1 = math.floor(sy0), math.floor(sy1)
    if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) > max_cells:
        return None
    return ix0, ix1, iy0, iy1


class _CoarseBoxIndex:
    """跨很多格子的大物件（贯穿全图的长线、超大文字框）用的多层粗网格。

    以前这类物件全塞进一个「每次都查」的公共桶，市政总图里长管线、道路、等高线成千上万，
    每个候选框都要把它们挨个算一遍，几千条标注就排上半小时。这里按包围盒大小放进每格
    边长 ``base × 8^k`` 的那一层（盒子在该层不超过 ``_COARSE_MAX_CELLS`` 格），只回包围盒
    和查询框所在格子相交的那些；真正相不相交仍由调用方逐个精确判定，所以结果与逐个比对相同。
    """

    __slots__ = ("_base", "_levels", "_level_items", "_everywhere")

    def __init__(self, base_cell: float) -> None:
        self._base = _safe_cell_size(base_cell)
        self._levels: dict[int, dict[tuple[int, int], list[int]]] = {}
        self._level_items: dict[int, list[int]] = {}
        self._everywhere: list[int] = []

    def insert(self, idx: int, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
        if math.isnan(min_x) or math.isnan(min_y) or math.isnan(max_x) or math.isnan(max_y):
            return
        if min_x > max_x or min_y > max_y:
            return
        if not (math.isfinite(min_x) and math.isfinite(min_y) and math.isfinite(max_x) and math.isfinite(max_y)):
            self._everywhere.append(idx)
            return
        for level in range(1, _COARSE_LEVELS + 1):
            size = self._base * (8.0 ** level)
            if not math.isfinite(size) or size <= 0.0:
                break
            cells = _grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / size, _COARSE_MAX_CELLS)
            if cells is not None:
                ix0, ix1, iy0, iy1 = cells
                grid = self._levels.setdefault(level, {})
                self._level_items.setdefault(level, []).append(idx)
                for ix in range(ix0, ix1 + 1):
                    for iy in range(iy0, iy1 + 1):
                        grid.setdefault((ix, iy), []).append(idx)
                return
        self._everywhere.append(idx)

    def query(self, min_x: float, min_y: float, max_x: float, max_y: float) -> set[int]:
        if math.isnan(min_x) or math.isnan(min_y) or math.isnan(max_x) or math.isnan(max_y):
            return set()
        if min_x > max_x or min_y > max_y:
            return set()
        found: set[int] = set(self._everywhere)
        for level, grid in self._levels.items():
            size = self._base * (8.0 ** level)
            if not math.isfinite(size) or size <= 0.0:
                found.update(self._level_items[level])
                continue
            cells = _grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / size, _QUERY_MAX_CELLS)
            if cells is None:
                found.update(self._level_items[level])
                continue
            ix0, ix1, iy0, iy1 = cells
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    bucket = grid.get((ix, iy))
                    if bucket:
                        found.update(bucket)
        return found


_COARSE_LEVELS = 12
# 排图上标注时每处理这么多个物件看一次停止。
_STOP_CHECK_EVERY = 2000
_COARSE_MAX_CELLS = 64
# 单次网格查询最多扫描的格数；超大或退化包围盒超过上限时退回线性扫描，防止百万次循环卡死。
_QUERY_MAX_CELLS = 4096
# 查大物件时把查询框再放宽一点，抵消浮点舍入，保证不漏（多查出来的会被精确判定滤掉）。
_COARSE_QUERY_SLACK = 1e-6


def _slack(bbox: tuple[float, float, float, float], pad: float = 0.0) -> tuple[float, float, float, float]:
    min_x, min_y, max_x, max_y = bbox
    if math.isnan(pad) or math.isnan(min_x) or math.isnan(min_y) or math.isnan(max_x) or math.isnan(max_y):
        return (math.nan, math.nan, math.nan, math.nan)
    if min_x > max_x or min_y > max_y:
        return bbox
    if not (math.isfinite(min_x) and math.isfinite(min_y) and math.isfinite(max_x) and math.isfinite(max_y)):
        return bbox
    margin = pad + _COARSE_QUERY_SLACK * (1.0 + abs(min_x) + abs(min_y) + abs(max_x) + abs(max_y))
    if not math.isfinite(margin):
        return (-math.inf, -math.inf, math.inf, math.inf) if margin > 0 else bbox
    return min_x - margin, min_y - margin, max_x + margin, max_y + margin


class _SpatialGridIndex:
    """2D 均匀网格空间哈希，加速 OBB 与线段碰撞查询。"""

    def __init__(
        self,
        cell_size: float,
        hard_segments: Sequence[Segment2D],
        bg_segments: Sequence[Segment2D],
        text_boxes: Sequence[OrientedBox],
        check_stop: Callable[[], None] | None = None,
    ) -> None:
        self.cell_size = _safe_cell_size(cell_size)
        self._hard_segs: list[Segment2D] = []
        self._bg_segs: list[Segment2D] = []
        self._texts: list[OrientedBox] = []
        self._hard_grid: dict[tuple[int, int], list[int]] = {}
        self._bg_grid: dict[tuple[int, int], list[int]] = {}
        self._text_grid: dict[tuple[int, int], list[int]] = {}
        self._hard_big = _CoarseBoxIndex(self.cell_size)
        self._bg_big = _CoarseBoxIndex(self.cell_size)
        self._text_big = _CoarseBoxIndex(self.cell_size)
        for step, seg in enumerate(hard_segments):
            if check_stop is not None and step % _STOP_CHECK_EVERY == 0:
                check_stop()
            if not (math.isfinite(seg[0]) and math.isfinite(seg[1]) and math.isfinite(seg[2]) and math.isfinite(seg[3])):
                continue
            idx = len(self._hard_segs)
            self._hard_segs.append(seg)
            self._insert_bbox(
                self._hard_grid, self._hard_big, idx,
                min(seg[0], seg[2]), min(seg[1], seg[3]), max(seg[0], seg[2]), max(seg[1], seg[3]),
            )
        for step, seg in enumerate(bg_segments):
            if check_stop is not None and step % _STOP_CHECK_EVERY == 0:
                check_stop()
            if not (math.isfinite(seg[0]) and math.isfinite(seg[1]) and math.isfinite(seg[2]) and math.isfinite(seg[3])):
                continue
            idx = len(self._bg_segs)
            self._bg_segs.append(seg)
            self._insert_bbox(
                self._bg_grid, self._bg_big, idx,
                min(seg[0], seg[2]), min(seg[1], seg[3]), max(seg[0], seg[2]), max(seg[1], seg[3]),
            )
        for step, box in enumerate(text_boxes):
            if check_stop is not None and step % _STOP_CHECK_EVERY == 0:
                check_stop()
            self.add_text_box(box)

    def _cells(self, min_x: float, min_y: float, max_x: float, max_y: float) -> tuple[int, int, int, int]:
        inv = 1.0 / self.cell_size
        return (
            math.floor(min_x * inv),
            math.floor(max_x * inv),
            math.floor(min_y * inv),
            math.floor(max_y * inv),
        )

    def _insert_bbox(
        self,
        grid: dict[tuple[int, int], list[int]],
        big: _CoarseBoxIndex,
        idx: int,
        min_x: float, min_y: float, max_x: float, max_y: float,
    ) -> None:
        if not (math.isfinite(min_x) and math.isfinite(min_y) and math.isfinite(max_x) and math.isfinite(max_y)):
            return
        if min_x > max_x or min_y > max_y:
            return
        cells = _grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / self.cell_size, 256)
        # 超过 256 格的大物件（贯穿全图的线段等）不铺满细网格，放进多层粗网格。
        if cells is None:
            big.insert(idx, min_x, min_y, max_x, max_y)
            return
        ix0, ix1, iy0, iy1 = cells
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                grid.setdefault((ix, iy), []).append(idx)

    def add_text_box(self, box: OrientedBox) -> None:
        if not _is_finite_obb(box):
            return
        aabb = box.aabb()
        if not (math.isfinite(aabb[0]) and math.isfinite(aabb[1]) and math.isfinite(aabb[2]) and math.isfinite(aabb[3])):
            return
        idx = len(self._texts)
        self._texts.append(box)
        self._insert_bbox(self._text_grid, self._text_big, idx, *aabb)

    @staticmethod
    def _query_cells(
        grid: dict[tuple[int, int], list[int]],
        cells: tuple[int, int, int, int],
    ) -> set[int]:
        ix0, ix1, iy0, iy1 = cells
        found: set[int] = set()
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = grid.get((ix, iy))
                if bucket:
                    found.update(bucket)
        return found

    def _query_indices(self, grid: dict[tuple[int, int], list[int]], bbox: tuple[float, float, float, float]) -> set[int]:
        cells = _grid_cell_range(*bbox, 1.0 / self.cell_size, _QUERY_MAX_CELLS)
        if cells is None:
            found: set[int] = set()
            for bucket in grid.values():
                found.update(bucket)
            return found
        return self._query_cells(grid, cells)

    def hits_hard_obstacle(self, candidate: OrientedBox, text_pad: float, extra_boxes: Sequence[OrientedBox] = ()) -> bool:
        """硬红线：命中任意其他文字（含保护垫）、尺寸线或表格格线即返回 True（一票否决）。"""
        if not _is_finite_obb(candidate) or not math.isfinite(text_pad):
            return False
        padded = candidate.expanded(text_pad, text_pad)
        if not _is_finite_obb(padded):
            return False
        if self._texts:
            pbbox = padded.aabb()
            p_cells = _grid_cell_range(*pbbox, 1.0 / self.cell_size, _QUERY_MAX_CELLS)
            if p_cells is None:
                for box in self._texts:
                    if padded.intersects(box):
                        return True
            else:
                for idx in self._query_cells(self._text_grid, p_cells):
                    if padded.intersects(self._texts[idx]):
                        return True
                for idx in self._text_big.query(*_slack(pbbox)):
                    if padded.intersects(self._texts[idx]):
                        return True
        for box in extra_boxes:
            if _is_finite_obb(box) and padded.intersects(box):
                return True
        if self._hard_segs:
            cbbox = candidate.aabb()
            c_cells = _grid_cell_range(*cbbox, 1.0 / self.cell_size, _QUERY_MAX_CELLS)
            if c_cells is None:
                for seg in self._hard_segs:
                    if candidate.intersects_segment(*seg, pad=text_pad * 0.5):
                        return True
            else:
                for idx in self._query_cells(self._hard_grid, c_cells):
                    if candidate.intersects_segment(*self._hard_segs[idx], pad=text_pad * 0.5):
                        return True
                # 线段判定带 0.5×保护垫，候选框转任意角后包围盒最多外扩 √2 倍垫宽。
                for idx in self._hard_big.query(*_slack(cbbox, abs(text_pad) * 0.75)):
                    if candidate.intersects_segment(*self._hard_segs[idx], pad=text_pad * 0.5):
                        return True
        return False

    def text_overlap(self, candidate: OrientedBox) -> tuple[float, float]:
        """候选框和已有文字的重叠（按外接矩形近似）：``(最大重叠比例, 重叠面积合计)``。

        比例 = 重叠面积 ÷ 两框中较小的那个的面积。排版核心兜底时用：挑压得最少的位置，只差保护垫、
        几乎碰不到字的不算压字。"""
        if not self._texts or not _is_finite_obb(candidate):
            return 0.0, 0.0
        min_x, min_y, max_x, max_y = candidate.aabb()
        if not (math.isfinite(min_x) and math.isfinite(min_y) and math.isfinite(max_x) and math.isfinite(max_y)):
            return 0.0, 0.0
        area = max(0.0, max_x - min_x) * max(0.0, max_y - min_y)
        cells = _grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / self.cell_size, _QUERY_MAX_CELLS)
        if cells is None:
            candidates: Iterable[int] = range(len(self._texts))
        else:
            fine = self._query_cells(self._text_grid, cells)
            big = self._text_big.query(*_slack((min_x, min_y, max_x, max_y)))
            candidates = [*fine, *(idx for idx in big if idx not in fine)]
        worst = 0.0
        total = 0.0
        for idx in candidates:
            o_min_x, o_min_y, o_max_x, o_max_y = self._texts[idx].aabb()
            w = min(max_x, o_max_x) - max(min_x, o_min_x)
            h = min(max_y, o_max_y) - max(min_y, o_min_y)
            if w <= 0 or h <= 0:
                continue
            other = (o_max_x - o_min_x) * (o_max_y - o_min_y)
            total += w * h
            worst = max(worst, w * h / max(1e-12, min(area, other)))
        return worst, total

    def count_background_crossings(self, candidate: OrientedBox) -> int:
        """统计候选框穿过的背景虚线/墙线/细钢筋线数量（不否决，用于平局计分与 90=3 判定）。"""
        if not self._bg_segs or not _is_finite_obb(candidate):
            return 0
        cbbox = candidate.aabb()
        cells = _grid_cell_range(*cbbox, 1.0 / self.cell_size, _QUERY_MAX_CELLS)
        if cells is None:
            return sum(1 for seg in self._bg_segs if candidate.intersects_segment(*seg))
        count = 0
        for idx in self._query_cells(self._bg_grid, cells):
            if candidate.intersects_segment(*self._bg_segs[idx]):
                count += 1
        for idx in self._bg_big.query(*_slack(cbbox)):
            if candidate.intersects_segment(*self._bg_segs[idx]):
                count += 1
        return count


def _local_rect_world_aabb(
    left: float, right: float, bottom: float, top: float, rotation_deg: float,
) -> tuple[float, float, float, float]:
    """文字局部坐标系矩形 ``[left, right] × [bottom, top]`` 在世界坐标系里的外接轴对齐框。"""
    if abs(rotation_deg % 360.0) < 1e-9:
        return left, bottom, right, top
    angle = math.radians(rotation_deg)
    cos, sin = math.cos(angle), math.sin(angle)
    xs = (
        left * cos - bottom * sin,
        right * cos - bottom * sin,
        left * cos - top * sin,
        right * cos - top * sin,
    )
    ys = (
        left * sin + bottom * cos,
        right * sin + bottom * cos,
        left * sin + top * cos,
        right * sin + top * cos,
    )
    return min(xs), min(ys), max(xs), max(ys)


class _SegmentBoxIndex:
    """世界坐标系线段的 2D 网格 + 多层粗网格索引，按原顺序返回包围盒相交的候选线段。"""

    __slots__ = ("_segs", "_cell", "_grid", "_big")

    def __init__(
        self,
        segments: Sequence[Segment2D],
        cell_size: float,
        check_stop: Callable[[], None] | None = None,
    ) -> None:
        self._segs = list(segments)
        self._cell = _safe_cell_size(cell_size)
        self._grid: dict[tuple[int, int], list[int]] = {}
        self._big = _CoarseBoxIndex(self._cell)
        inv = 1.0 / self._cell
        for idx, (x1, y1, x2, y2) in enumerate(self._segs):
            if check_stop is not None and idx % _STOP_CHECK_EVERY == 0:
                check_stop()
            if not (math.isfinite(x1) and math.isfinite(y1) and math.isfinite(x2) and math.isfinite(y2)):
                continue
            min_x, max_x = (x1, x2) if x1 <= x2 else (x2, x1)
            min_y, max_y = (y1, y2) if y1 <= y2 else (y2, y1)
            cells = _grid_cell_range(min_x, min_y, max_x, max_y, inv, 256)
            if cells is None:
                self._big.insert(idx, min_x, min_y, max_x, max_y)
                continue
            ix0, ix1, iy0, iy1 = cells
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    self._grid.setdefault((ix, iy), []).append(idx)

    def query(self, min_x: float, min_y: float, max_x: float, max_y: float) -> list[Segment2D]:
        if not self._segs:
            return []
        s_min_x, s_min_y, s_max_x, s_max_y = _slack((min_x, min_y, max_x, max_y))
        cells = _grid_cell_range(s_min_x, s_min_y, s_max_x, s_max_y, 1.0 / self._cell, _QUERY_MAX_CELLS)
        if cells is None:
            return list(self._segs)
        ix0, ix1, iy0, iy1 = cells
        if ix0 > ix1 or iy0 > iy1:
            return []
        found: set[int] = set(self._big.query(s_min_x, s_min_y, s_max_x, s_max_y))
        grid = self._grid
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = grid.get((ix, iy))
                if bucket:
                    found.update(bucket)
        segs = self._segs
        return [segs[idx] for idx in sorted(found)]


class _TextCenterIndex:
    """按文字中心 ``(obb.cx, obb.cy)`` 建的 2D 网格，加速「某个矩形格里有哪些文字」查询。"""

    __slots__ = ("_items", "_cell", "_grid", "_overflow")

    def __init__(self, items: Sequence[tuple[int, DxfTextGeometry]], cell_size: float) -> None:
        self._items = list(items)
        self._cell = _safe_cell_size(cell_size)
        self._grid: dict[tuple[int, int], list[int]] = {}
        self._overflow: list[int] = []
        inv = 1.0 / self._cell
        for idx, (_hid, geom) in enumerate(self._items):
            cx, cy = geom.obb.cx, geom.obb.cy
            if not (math.isfinite(cx) and math.isfinite(cy)):
                continue
            gx, gy = cx * inv, cy * inv
            if not (math.isfinite(gx) and math.isfinite(gy)):
                self._overflow.append(idx)
                continue
            key = (math.floor(gx), math.floor(gy))
            self._grid.setdefault(key, []).append(idx)

    def query_world_aabb(
        self, min_x: float, min_y: float, max_x: float, max_y: float,
    ) -> list[tuple[int, DxfTextGeometry]]:
        if not self._items:
            return []
        s_min_x, s_min_y, s_max_x, s_max_y = _slack((min_x, min_y, max_x, max_y))
        cells = _grid_cell_range(s_min_x, s_min_y, s_max_x, s_max_y, 1.0 / self._cell, _QUERY_MAX_CELLS)
        if cells is None:
            return list(self._items)
        ix0, ix1, iy0, iy1 = cells
        if ix0 > ix1 or iy0 > iy1:
            return []
        found: list[int] = list(self._overflow)
        grid = self._grid
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = grid.get((ix, iy))
                if bucket:
                    found.extend(bucket)
        found.sort()
        items = self._items
        return [items[idx] for idx in found]


class _SheetFrameCache:
    """同一容器多次调用 ``_detect_sheet_frame`` 时复用已提取的横竖线和全部文字外接范围。"""

    __slots__ = ("_horizontals", "_verticals", "_boxes_union")

    def __init__(
        self,
        segments: Sequence[Segment2D],
        obbs: Sequence[tuple[int, DxfTextGeometry]],
    ) -> None:
        horizontals: list[tuple[float, float, float]] = []
        verticals: list[tuple[float, float, float]] = []
        for x1, y1, x2, y2 in segments:
            length = math.hypot(x2 - x1, y2 - y1)
            if length <= 1e-6:
                continue
            if abs(y1 - y2) <= 1e-4 * length:
                horizontals.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
            elif abs(x1 - x2) <= 1e-4 * length:
                verticals.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))
        self._horizontals = horizontals
        self._verticals = verticals
        if obbs:
            ul = ub = math.inf
            ur = ut = -math.inf
            for _hid, geom in obbs:
                b0, b1, b2, b3 = geom.obb.aabb()
                if b0 < ul:
                    ul = b0
                if b2 > ur:
                    ur = b2
                if b1 < ub:
                    ub = b1
                if b3 > ut:
                    ut = b3
            self._boxes_union: tuple[float, float, float, float] | None = (ul, ur, ub, ut)
        else:
            self._boxes_union = None

    def detect(
        self, block_bbox: tuple[float, float, float, float], height: float,
    ) -> tuple[tuple[float, float, float, float] | None, tuple[float, float, float, float] | None]:
        bl, br, bb, bt = block_bbox
        left_candidates = [x for x, y0, y1 in self._verticals if x <= bl + 1e-3 and y0 <= bb + 1e-3 and y1 >= bt - 1e-3]
        right_candidates = [x for x, y0, y1 in self._verticals if x >= br - 1e-3 and y0 <= bb + 1e-3 and y1 >= bt - 1e-3]
        bottom_candidates = [y for y, x0, x1 in self._horizontals if y <= bb + 1e-3 and x0 <= bl + 1e-3 and x1 >= br - 1e-3]
        top_candidates = [y for y, x0, x1 in self._horizontals if y >= bt - 1e-3 and x0 <= bl + 1e-3 and x1 >= br - 1e-3]
        if left_candidates and right_candidates and bottom_candidates and top_candidates:
            outer = (min(left_candidates), max(right_candidates), min(bottom_candidates), max(top_candidates))
            if outer[1] > outer[0] + 1e-3 and outer[3] > outer[2] + 1e-3:
                return outer, outer
        if self._boxes_union is not None:
            ul, ur, ub, ut = self._boxes_union
        else:
            ul, ur, ub, ut = bl, br, bb, bt
        bw = max(br - bl, 10.0 * height)
        bh = max(bt - bb, 6.0 * height)
        virtual_inner = (
            min(ul, bl - 2.0 * height),
            max(ur, br + max(bw * 1.6, 30.0 * height)),
            min(ub, bb - max(bh * 0.6, 10.0 * height)),
            max(ut, bt + 2.0 * height),
        )
        return virtual_inner, (ul, ur, ub, ut)
def _candidate_obb_from_local(
    local_cx: float,
    local_cy: float,
    width: float,
    height: float,
    rotation_deg: float,
) -> OrientedBox:
    wx, wy = _from_local(local_cx, local_cy, rotation_deg)
    return OrientedBox(cx=wx, cy=wy, width=width, height=height, rotation_deg=rotation_deg)


def _lowest_companion_bottom(src_obb: OrientedBox, boxes: Iterable[OrientedBox]) -> float | None:
    """查找紧贴原文正下方 ``≤ 1.2H`` 处的免译短副标（如 ``L=2.20m``），返回其局部底边 y。"""
    if not _is_finite_obb(src_obb):
        return None
    rot = src_obb.rotation_deg
    s_left, s_right, s_bottom, s_top = src_obb.local_bounds()
    h = max(s_top - s_bottom, 1e-6)
    lowest_companion_bottom: float | None = None
    for box in boxes:
        if not _is_finite_obb(box):
            continue
        angle_diff = abs((box.rotation_deg - rot + 90.0) % 180.0 - 90.0)
        if angle_diff > 10.0:
            continue
        corners = [_to_local(x, y, rot) for x, y in box.corners()]
        b_left = min(pt[0] for pt in corners)
        b_right = max(pt[0] for pt in corners)
        b_bottom = min(pt[1] for pt in corners)
        b_top = max(pt[1] for pt in corners)
        # 水平重叠且上沿紧贴原文底边下方 ≤ 1.2H
        if min(s_right, b_right) - max(s_left, b_left) <= 0.0:
            continue
        vertical_gap = s_bottom - b_top
        if (
            -0.25 * h <= vertical_gap <= C3_COMPANION_MAX_GAP_RATIO * h
            and (lowest_companion_bottom is None or b_bottom < lowest_companion_bottom)
        ):
            lowest_companion_bottom = b_bottom
    return lowest_companion_bottom


class _CompanionIndex:
    """免译短副标按位置建的索引：每条标注只看原文正下方附近的那几个，不再把全图挨个比一遍。

    以前每条标注、每个候选槽位都把全图所有免译文字（标高、管径、编号……）转一遍坐标，
    市政总图里几千条标注 × 几万个免译文字，光这一步就要几十分钟。

    能被认作副标的字框，原文局部系里的包围盒必和「原文正下方那条带」相交；这个包围盒离字框
    中心不超过 √2 × 半对角线，所以把每个字框按中心 ± √2 × 半对角线放进网格，用那条带的世界
    包围盒去查就不会漏，再用原来的逐个判定算最终结果，结果与逐个比对相同。
    """

    __slots__ = ("_boxes", "_cell", "_grid", "_big")

    def __init__(self, boxes: Sequence[OrientedBox], cell_size: float) -> None:
        self._boxes = [box for box in boxes if _is_finite_obb(box)]
        self._cell = _safe_cell_size(cell_size)
        self._grid: dict[tuple[int, int], list[int]] = {}
        self._big = _CoarseBoxIndex(self._cell)
        inv = 1.0 / self._cell
        for idx, box in enumerate(self._boxes):
            reach = math.hypot(box.width, box.height) * 0.5 * math.sqrt(2.0)
            min_x, min_y, max_x, max_y = _slack((box.cx - reach, box.cy - reach, box.cx + reach, box.cy + reach))
            cells = _grid_cell_range(min_x, min_y, max_x, max_y, inv, 256)
            if cells is None:
                self._big.insert(idx, min_x, min_y, max_x, max_y)
                continue
            ix0, ix1, iy0, iy1 = cells
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    self._grid.setdefault((ix, iy), []).append(idx)

    def find_below(self, src_obb: OrientedBox) -> float | None:
        if not self._boxes or not _is_finite_obb(src_obb):
            return None
        rot = src_obb.rotation_deg
        s_left, s_right, s_bottom, s_top = src_obb.local_bounds()
        h = max(s_top - s_bottom, 1e-6)
        band_low = s_bottom - C3_COMPANION_MAX_GAP_RATIO * h
        band_high = s_bottom + 0.25 * h
        corners = [_from_local(x, y, rot) for x in (s_left, s_right) for y in (band_low, band_high)]
        min_x, min_y, max_x, max_y = _slack((
            min(pt[0] for pt in corners),
            min(pt[1] for pt in corners),
            max(pt[0] for pt in corners),
            max(pt[1] for pt in corners),
        ))
        cells = _grid_cell_range(min_x, min_y, max_x, max_y, 1.0 / self._cell, _QUERY_MAX_CELLS)
        if cells is None:
            return _lowest_companion_bottom(src_obb, self._boxes)
        ix0, ix1, iy0, iy1 = cells
        if ix0 > ix1 or iy0 > iy1:
            return None
        found = self._big.query(min_x, min_y, max_x, max_y)
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = self._grid.get((ix, iy))
                if bucket:
                    found.update(bucket)
        return _lowest_companion_bottom(src_obb, (self._boxes[idx] for idx in sorted(found)))


def _callout_char_height(item: CalloutItem) -> float:
    """返回标注的单行字高（多行 MTEXT 取组码 40，避免用整段多行盒高放大字号）。"""
    if item.char_height is not None and item.char_height > 1e-6:
        return item.char_height
    return max(item.source_obb.height, 1e-6)


def _measure_callout_text(
    item: CalloutItem,
    trn_h: float,
    trn_wf: float,
    fclass: str,
    h_char: float,
) -> tuple[str, float, float, float, int]:
    """测算译文实际盒宽/盒高；单行标签原样返回，多行或超原 41 宽的 MTEXT 复用 ``wrap_lines`` 折行。"""
    raw_text = item.translated_text
    raw_w = estimate_clean_text_width(raw_text, trn_h, trn_wf, fclass)
    is_multiline_src = item.source_obb.height > h_char * 1.15
    has_breaks = ("\n" in raw_text) or ("^J" in raw_text)
    wrap_w = item.wrap_width if item.wrap_width > 1e-6 else 0.0
    if not (is_multiline_src or has_breaks or (wrap_w > 0.0 and raw_w > wrap_w)):
        return raw_text, raw_w, trn_h, 0.0, 5

    from core.cad_layout_core import wrap_lines

    target_wrap = wrap_w if wrap_w > 0.0 else max(item.source_obb.width, 15.0 * trn_h)
    normalized = raw_text.replace("^J", "\n")
    lines, max_line_w = wrap_lines(normalized, target_wrap, trn_h, trn_wf, fclass)
    box_w = max(max_line_w, 1e-6)
    box_h = trn_h + max(0, len(lines) - 1) * _MTEXT_LINE_SPACING * trn_h
    return "\n".join(lines), box_w, box_h, target_wrap, 1


def _tier1_slot_obb(
    slot_name: str,
    src_obb: OrientedBox,
    trn_w: float,
    trn_h: float,
    companion_bottom: float | None,
    *,
    gap_h: float | None = None,
    align_left_top: bool = False,
) -> OrientedBox | None:
    """在原文局部坐标系内构造指定 Tier 1 槽位的候选 OBB。"""
    rot = src_obb.rotation_deg
    s_left, s_right, s_bottom, s_top = src_obb.local_bounds()
    s_cx = (s_left + s_right) * 0.5
    s_cy = (s_bottom + s_top) * 0.5
    h = max(gap_h if gap_h is not None else (s_top - s_bottom), 1e-6)
    v_gap = C3_TIER1_GAP_RATIO * h
    h_gap = C3_TIER1_INLINE_GAP_RATIO * h
    x_stack = (s_left + trn_w * 0.5) if align_left_top else s_cx
    y_inline = (s_top - trn_h * 0.5) if align_left_top else s_cy

    if slot_name == "above_flush":
        return _candidate_obb_from_local(x_stack, s_top + v_gap + trn_h * 0.5, trn_w, trn_h, rot)
    if slot_name == "below_flush":
        return _candidate_obb_from_local(x_stack, s_bottom - v_gap - trn_h * 0.5, trn_w, trn_h, rot)
    if slot_name == "below_companion":
        if companion_bottom is None:
            return None
        return _candidate_obb_from_local(x_stack, companion_bottom - v_gap - trn_h * 0.5, trn_w, trn_h, rot)
    if slot_name == "right_inline":
        return _candidate_obb_from_local(s_right + h_gap + trn_w * 0.5, y_inline, trn_w, trn_h, rot)
    if slot_name == "left_inline":
        return _candidate_obb_from_local(s_left - h_gap - trn_w * 0.5, y_inline, trn_w, trn_h, rot)
    return None


_TIER1_SLOT_ORDER: tuple[tuple[str, float], ...] = (
    ("above_flush", 0.0),
    ("below_flush", 0.15),
    ("right_inline", 0.35),
    ("left_inline", 0.55),
    ("below_companion", 1.80),
)


def _displacement_ratio(src_obb: OrientedBox, cand_obb: OrientedBox, h: float) -> float:
    """计算译文框与原文框之间的边缘净距位移（按原文字高倍数计）。"""
    p_src = src_obb.edge_point_toward(cand_obb.cx, cand_obb.cy)
    p_cand = cand_obb.edge_point_toward(src_obb.cx, src_obb.cy)
    dist = math.hypot(p_cand[0] - p_src[0], p_cand[1] - p_src[1])
    return dist / max(h, 1e-6)


def _build_leader_polyline(src_obb: OrientedBox, trn_obb: OrientedBox, h: float) -> tuple[tuple[float, float], ...]:
    """构造低调细折引线（起止点严格落在字框外沿，绝不压字）。"""
    p_start = src_obb.edge_point_toward(trn_obb.cx, trn_obb.cy)
    p_end = trn_obb.edge_point_toward(src_obb.cx, src_obb.cy)
    (ux, uy), (vx, vy) = trn_obb.axes()
    dx = p_end[0] - p_start[0]
    dy = p_end[1] - p_start[1]
    along_u = dx * ux + dy * uy
    along_v = dx * vx + dy * vy
    # 若存在明显斜向偏移，在译文端侧留 0.5H 水平肩线折点，呈现标准工程引线形态。
    if abs(along_u) > 0.6 * h and abs(along_v) > 0.4 * h:
        sign_u = 1.0 if along_u > 0 else -1.0
        knee_x = p_end[0] - sign_u * min(0.5 * h, abs(along_u) * 0.35) * ux
        knee_y = p_end[1] - sign_u * min(0.5 * h, abs(along_u) * 0.35) * uy
        return (p_start, (knee_x, knee_y), p_end)
    return (p_start, p_end)


def _detect_array_clusters(
    items: Sequence[CalloutItem],
    check_stop: Callable[[], None] | None = None,
) -> list[list[int]]:
    """识别同排（``Δy < 0.5H``）或同列（``Δx < 0.5H``）重复/同类标注阵列，返回下标簇。"""
    n = len(items)
    if n < 2:
        return []
    # 按旋转角归组（0° 与 180° 同轴，90° 与 270° 同轴）。
    by_angle: dict[float, list[int]] = {}
    for idx, item in enumerate(items):
        angle_key = round(item.source_obb.rotation_deg % 180.0, 1)
        by_angle.setdefault(angle_key, []).append(idx)

    assigned: set[int] = set()
    clusters: list[list[int]] = []

    for angle_key, indices in by_angle.items():
        if len(indices) < 2:
            continue
        locals_map = {
            idx: _to_local(items[idx].source_obb.cx, items[idx].source_obb.cy, angle_key)
            for idx in indices
        }
        # 先检测同水平排（Δy < 0.5H），再检测同垂直列（Δx < 0.5H）。
        for axis in ("row", "col"):
            remaining = [idx for idx in indices if idx not in assigned]
            if len(remaining) < 2:
                continue
            if axis == "row":
                remaining.sort(key=lambda i: (locals_map[i][1], locals_map[i][0]))
            else:
                remaining.sort(key=lambda i: (locals_map[i][0], locals_map[i][1]))
            visited: set[int] = set()
            # remaining 按垂直于主轴的坐标排好序，同一排/列的成员只可能在种子附近那一段，
            # 用二分取出这一段再逐个判定（以前每个种子把全部标注扫一遍，几千条就是几千万次）。
            perp_keys = [locals_map[i][1] if axis == "row" else locals_map[i][0] for i in remaining]
            windowed = all(math.isfinite(key) for key in perp_keys)
            for seed_no, seed in enumerate(remaining):
                if check_stop is not None and seed_no % _STOP_CHECK_EVERY == 0:
                    check_stop()
                if seed in visited:
                    continue
                seed_h = max(items[seed].source_obb.height, 1e-6)
                sx, sy = locals_map[seed]
                band = [seed]
                visited.add(seed)
                scan = remaining
                if windowed:
                    seed_perp = sy if axis == "row" else sx
                    reach = C3_ARRAY_ALIGN_TOLERANCE_RATIO * seed_h
                    reach += _COARSE_QUERY_SLACK * (1.0 + abs(seed_perp) + reach)
                    lo = bisect.bisect_left(perp_keys, seed_perp - reach)
                    hi = bisect.bisect_right(perp_keys, seed_perp + reach)
                    scan = remaining[lo:hi]
                for other in scan:
                    if other in visited:
                        continue
                    oh = max(items[other].source_obb.height, 1e-6)
                    if abs(oh - seed_h) > 0.20 * max(oh, seed_h):
                        continue
                    ox, oy = locals_map[other]
                    perp = abs(oy - sy) if axis == "row" else abs(ox - sx)
                    if perp < C3_ARRAY_ALIGN_TOLERANCE_RATIO * min(seed_h, oh):
                        band.append(other)
                if len(band) < 2:
                    continue
                # 按主轴排序并按间距上限切分连续阵列。
                band.sort(key=lambda i: locals_map[i][0] if axis == "row" else locals_map[i][1])
                run = [band[0]]
                for nxt in band[1:]:
                    prev = run[-1]
                    step = abs(
                        (locals_map[nxt][0] - locals_map[prev][0])
                        if axis == "row"
                        else (locals_map[nxt][1] - locals_map[prev][1])
                    )
                    ref_h = max(items[prev].source_obb.height, 1e-6)
                    if step <= C3_ARRAY_MAX_SPACING_RATIO * ref_h:
                        run.append(nxt)
                    else:
                        if len(run) >= 2:
                            clusters.append(run)
                            assigned.update(run)
                            visited.update(run)
                        run = [nxt]
                if len(run) >= 2:
                    clusters.append(run)
                    assigned.update(run)
                    visited.update(run)
    return clusters


def _make_callout_placement(
    item: CalloutItem,
    *,
    tier: int,
    slot: str,
    obb: OrientedBox,
    height: float,
    width_factor: float,
    bg_cross: int,
    leader_points: tuple[tuple[float, float], ...] = (),
    array_locked: bool = False,
    target_layer: str = "",
    translated_text: str | None = None,
    ref_width: float = 0.0,
    attachment_point: int = 5,
) -> CalloutPlacement:
    use_mask = bg_cross > 0
    return CalloutPlacement(
        callout_id=item.callout_id,
        translated_text=item.translated_text if translated_text is None else translated_text,
        tier=tier,
        slot=slot,
        obb=obb,
        height=height,
        width_factor=width_factor,
        displacement_ratio=_displacement_ratio(item.source_obb, obb, _callout_char_height(item)),
        has_leader=bool(leader_points),
        leader_points=leader_points,
        use_background_mask=use_mask,
        mask_flags=MTEXT_BG_MASK_DRAWING_COLOR if use_mask else 0,
        mask_border_offset=MTEXT_BG_MASK_BORDER_OFFSET if use_mask else 0.0,
        crossed_background_count=bg_cross,
        array_locked=array_locked,
        target_layer=target_layer,
        ref_width=ref_width,
        attachment_point=attachment_point,
    )


def _solve_single_callout(
    item: CalloutItem,
    index: _SpatialGridIndex,
    companion_bottom: float | None,
    target_layer: str,
) -> CalloutPlacement:
    """按 C3 严格三级铁律（Tier 1 原位 → Tier 2 微滑无引线 → Tier 3 远距细引线）求解单条标注。"""
    src_obb = item.source_obb
    h_src = _callout_char_height(item)
    is_cjk = has_cjk(item.translated_text) if item.target_is_cjk is None else item.target_is_cjk
    fclass = _infer_font_class(item.translated_text, item.font_class)
    text_pad = 0.08 * h_src

    # ── Tier 1: 原位紧贴槽位（0 引线，绝对优先） ─────────────────────────────
    best_t1: tuple[float, str, OrientedBox, float, float, int, str, float, int] | None = None
    for tight, tight_penalty in ((False, 0.0), (True, 0.45)):
        trn_h, trn_wf = optical_bilingual_size(h_src, target_is_cjk=is_cjk, tight=tight)
        emit_text, trn_w, trn_box_h, out_ref_w, out_att = _measure_callout_text(item, trn_h, trn_wf, fclass, h_src)
        for slot_name, base_cost in _TIER1_SLOT_ORDER:
            cand = _tier1_slot_obb(
                slot_name,
                src_obb,
                trn_w,
                trn_box_h,
                companion_bottom,
                gap_h=h_src,
                align_left_top=(out_att == 1),
            )
            if cand is None:
                continue
            if index.hits_hard_obstacle(cand, text_pad):
                continue
            bg_cross = index.count_background_crossings(cand)
            score = base_cost + tight_penalty + C3_BG_LINE_PENALTY * bg_cross
            if best_t1 is None or score < best_t1[0]:
                best_t1 = (score, slot_name, cand, trn_h, trn_wf, bg_cross, emit_text, out_ref_w, out_att)
        if best_t1 is not None and not tight:
            break

    if best_t1 is not None:
        _, slot_name, cand, trn_h, trn_wf, bg_cross, emit_text, out_ref_w, out_att = best_t1
        return _make_callout_placement(
            item,
            tier=1,
            slot=slot_name,
            obb=cand,
            height=trn_h,
            width_factor=trn_wf,
            bg_cross=bg_cross,
            target_layer=target_layer,
            translated_text=emit_text,
            ref_width=out_ref_w,
            attachment_point=out_att,
        )

    # ── Tier 2: 近距微滑无引线（位移 ≤ 1.8H，0 引线） ─────────────────────────
    rot = src_obb.rotation_deg
    s_left, s_right, s_bottom, s_top = src_obb.local_bounds()
    s_cx = (s_left + s_right) * 0.5
    s_cy = (s_bottom + s_top) * 0.5
    v_gap = C3_TIER1_GAP_RATIO * h_src
    best_t2: tuple[float, OrientedBox, float, float, int, str, float, int] | None = None

    for tight, tight_penalty in ((False, 0.0), (True, 0.35)):
        trn_h, trn_wf = optical_bilingual_size(h_src, target_is_cjk=is_cjk, tight=tight)
        emit_text, trn_w, trn_box_h, out_ref_w, out_att = _measure_callout_text(item, trn_h, trn_wf, fclass, h_src)
        x_base = (s_left + trn_w * 0.5) if out_att == 1 else s_cx
        y_inline = (s_top - trn_box_h * 0.5) if out_att == 1 else s_cy
        # 在上/下/同行带上沿局部 X/Y 做近距微滑，严格控制位移 ≤ 1.8H。
        y_bands = [
            s_top + v_gap + trn_box_h * 0.5,
            s_bottom - v_gap - trn_box_h * 0.5,
            s_top + 1.15 * h_src + trn_box_h * 0.5,
            s_bottom - 1.15 * h_src - trn_box_h * 0.5,
            y_inline,
        ]
        x_offsets = [0.0, 0.5, -0.5, 1.0, -1.0, 1.5, -1.5, 1.8, -1.8]
        for cy_loc in y_bands:
            for dx_mul in x_offsets:
                cx_loc = x_base + dx_mul * h_src
                cand = _candidate_obb_from_local(cx_loc, cy_loc, trn_w, trn_box_h, rot)
                disp = _displacement_ratio(src_obb, cand, h_src)
                if disp > C3_TIER2_MAX_SHIFT_RATIO + 1e-6:
                    continue
                if index.hits_hard_obstacle(cand, text_pad):
                    continue
                bg_cross = index.count_background_crossings(cand)
                score = disp + tight_penalty + C3_BG_LINE_PENALTY * bg_cross
                if best_t2 is None or score < best_t2[0]:
                    best_t2 = (score, cand, trn_h, trn_wf, bg_cross, emit_text, out_ref_w, out_att)
        # 额外尝试同行左右方向微滑（在 0.6H..1.8H 内）
        for side in (1.0, -1.0):
            for gap_mul in (0.7, 1.1, 1.5, 1.75):
                cx_loc = (s_right + gap_mul * h_src + trn_w * 0.5) if side > 0 else (s_left - gap_mul * h_src - trn_w * 0.5)
                for dy_mul in (0.0, 0.45, -0.45, 0.9, -0.9):
                    cand = _candidate_obb_from_local(cx_loc, y_inline + dy_mul * h_src, trn_w, trn_box_h, rot)
                    disp = _displacement_ratio(src_obb, cand, h_src)
                    if disp > C3_TIER2_MAX_SHIFT_RATIO + 1e-6:
                        continue
                    if index.hits_hard_obstacle(cand, text_pad):
                        continue
                    bg_cross = index.count_background_crossings(cand)
                    score = disp + tight_penalty + C3_BG_LINE_PENALTY * bg_cross
                    if best_t2 is None or score < best_t2[0]:
                        best_t2 = (score, cand, trn_h, trn_wf, bg_cross, emit_text, out_ref_w, out_att)

    if best_t2 is not None:
        _, cand, trn_h, trn_wf, bg_cross, emit_text, out_ref_w, out_att = best_t2
        return _make_callout_placement(
            item,
            tier=2,
            slot="tier2_slide",
            obb=cand,
            height=trn_h,
            width_factor=trn_wf,
            bg_cross=bg_cross,
            target_layer=target_layer,
            translated_text=emit_text,
            ref_width=out_ref_w,
            attachment_point=out_att,
        )

    # ── Tier 3: 远距净空极细引线兜底（位移 > 3.0H 才允许生成 LEADER） ──────────
    trn_h, trn_wf = optical_bilingual_size(h_src, target_is_cjk=is_cjk, tight=True)
    emit_text, trn_w, trn_box_h, out_ref_w, out_att = _measure_callout_text(item, trn_h, trn_wf, fclass, h_src)
    best_t3: tuple[float, OrientedBox, int] | None = None
    radii = (3.4, 4.2, 5.2, 6.5, 8.0, 10.0, 13.0, 17.0, 22.0, 26.0)
    angles_deg = (90, 270, 0, 180, 45, 135, 315, 225, 30, 60, 120, 150, 210, 240, 300, 330)
    half_src_w = src_obb.width * 0.5
    half_src_h = src_obb.height * 0.5
    half_trn_w = trn_w * 0.5
    half_trn_h = trn_box_h * 0.5

    for r_mul in radii:
        for deg in angles_deg:
            rad = math.radians(deg)
            cos_d, sin_d = math.cos(rad), math.sin(rad)
            # 按边缘净距 r_mul * h_src 外推，确保 displacement > 3.0H。
            cx_loc = s_cx + cos_d * (half_src_w + half_trn_w + r_mul * h_src)
            cy_loc = s_cy + sin_d * (half_src_h + half_trn_h + r_mul * h_src)
            cand = _candidate_obb_from_local(cx_loc, cy_loc, trn_w, trn_box_h, rot)
            disp = _displacement_ratio(src_obb, cand, h_src)
            if disp <= C3_TIER3_MIN_SHIFT_RATIO + 1e-6:
                continue
            if index.hits_hard_obstacle(cand, text_pad):
                continue
            bg_cross = index.count_background_crossings(cand)
            score = disp + C3_BG_LINE_PENALTY * bg_cross
            if best_t3 is None or score < best_t3[0]:
                best_t3 = (score, cand, bg_cross)
        if best_t3 is not None:
            break

    if best_t3 is not None:
        _, cand, bg_cross = best_t3
    else:
        # 极端兜底：外推至正上方 3.5H 净空并附细引线。
        cand = _candidate_obb_from_local(s_cx, s_top + 3.5 * h_src + half_trn_h, trn_w, trn_box_h, rot)
        bg_cross = index.count_background_crossings(cand)

    leader_pts = _build_leader_polyline(src_obb, cand, h_src)
    return _make_callout_placement(
        item,
        tier=3,
        slot="tier3_leader",
        obb=cand,
        height=trn_h,
        width_factor=trn_wf,
        bg_cross=bg_cross,
        leader_points=leader_pts,
        target_layer=target_layer,
        translated_text=emit_text,
        ref_width=out_ref_w,
        attachment_point=out_att,
    )


def plan_local_callout_bilingual(
    callouts: Sequence[CalloutItem],
    obstacles: CalloutObstacles | None = None,
    *,
    existing_layers: Collection[str] = (),
    dxf_version: str = "AC1027",
    layer_mode: str = "mirror",
    check_stop: Callable[[], None] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> list[CalloutPlacement]:
    """局部构件/配筋标注 ``C3`` 零多余引线 + 原生 ``90=3`` 断线让字批量排布器。

    - 自动检测同排（``Δy < 0.5H``）与同列（``Δx < 0.5H``）标注阵列并锁定统一的 Tier 1 方向；
    - 严格遵守「硬障碍一票否决 + 背景细线 0.6 分轻权绝不诱发引线 + 跨线自动开启 ``90=3 / 45=1.15``」；
    - 每落位一条译文立即写入动态文字障碍索引，保证译文之间 0 叠压。

    ``check_stop`` 在建索引、找阵列和每排一条之前调用（抛异常即中止）；``progress(已排条数, 总条数)``
    每排定一条报一次，调用方据此推进度、写心跳日志。
    """
    items = list(callouts)
    if not items:
        return []
    obs = obstacles or CalloutObstacles()

    all_text_boxes: list[OrientedBox] = [
        *obs.text_obstacles,
        *obs.exempt_text_obstacles,
        *(item.source_obb for item in items),
    ]
    hard_segments: list[Segment2D] = [*obs.dimension_segments, *obs.table_segments]
    heights = sorted(max(item.source_obb.height, 1e-3) for item in items)
    median_h = heights[len(heights) // 2]
    grid = _SpatialGridIndex(
        cell_size=max(median_h * 8.0, 0.5),
        hard_segments=hard_segments,
        bg_segments=obs.background_segments,
        text_boxes=all_text_boxes,
        check_stop=check_stop,
    )
    companions = _CompanionIndex(obs.exempt_text_obstacles, max(median_h * 8.0, 0.5))
    companion_cache: dict[int, float | None] = {}

    def companion_below(idx: int) -> float | None:
        if idx not in companion_cache:
            companion_cache[idx] = companions.find_below(items[idx].source_obb)
        return companion_cache[idx]

    def placed(idx: int, placement: CalloutPlacement) -> None:
        results[idx] = placement
        if progress is not None:
            progress(len(results), len(items))

    target_layers = {
        idx: sanitize_companion_layer_name(
            item.source_layer,
            existing_layers=existing_layers,
            dxf_version=dxf_version,
            mode=layer_mode,
        )
        for idx, item in enumerate(items)
    }

    results: dict[int, CalloutPlacement] = {}

    # ── 第一阶段：同排 / 同列阵列方向一致性锁定 ──────────────────────────────
    for cluster in _detect_array_clusters(items, check_stop):
        if check_stop is not None:
            check_stop()
        best_choice: tuple[int, float, str, list[tuple[int, OrientedBox, float, float, int, str, float, int]]] | None = None
        for slot_name, base_cost in _TIER1_SLOT_ORDER:
            for tight, tight_penalty in ((False, 0.0), (True, 0.45)):
                staged: list[tuple[int, OrientedBox, float, float, int, str, float, int]] = []
                staged_obbs: list[OrientedBox] = []
                total_score = 0.0
                for idx in cluster:
                    item = items[idx]
                    h_src = _callout_char_height(item)
                    is_cjk = has_cjk(item.translated_text) if item.target_is_cjk is None else item.target_is_cjk
                    fclass = _infer_font_class(item.translated_text, item.font_class)
                    trn_h, trn_wf = optical_bilingual_size(h_src, target_is_cjk=is_cjk, tight=tight)
                    emit_text, trn_w, trn_box_h, out_ref_w, out_att = _measure_callout_text(
                        item, trn_h, trn_wf, fclass, h_src,
                    )
                    comp_bot = companion_below(idx)
                    cand = _tier1_slot_obb(
                        slot_name,
                        item.source_obb,
                        trn_w,
                        trn_box_h,
                        comp_bot,
                        gap_h=h_src,
                        align_left_top=(out_att == 1),
                    )
                    if cand is None:
                        continue
                    if grid.hits_hard_obstacle(cand, 0.08 * h_src, extra_boxes=staged_obbs):
                        continue
                    bg_cross = grid.count_background_crossings(cand)
                    staged.append((idx, cand, trn_h, trn_wf, bg_cross, emit_text, out_ref_w, out_att))
                    staged_obbs.append(cand)
                    total_score += base_cost + tight_penalty + C3_BG_LINE_PENALTY * bg_cross

                fit_count = len(staged)
                if fit_count < max(2, math.ceil(0.7 * len(cluster))):
                    continue
                if best_choice is None or fit_count > best_choice[0] or (
                    fit_count == best_choice[0] and total_score < best_choice[1]
                ):
                    best_choice = (fit_count, total_score, slot_name, staged)
                if fit_count == len(cluster) and not tight:
                    break

        if best_choice is None:
            continue
        _, _, locked_slot, staged = best_choice
        # 水平排 above/below 槽位统一拉平局部 Y 基线，杜绝同一排微差抖动。
        aligned_staged = staged
        if locked_slot in {"above_flush", "below_flush"} and len(staged) >= 2 and all(row[7] == 5 for row in staged):
            ref_rot = items[staged[0][0]].source_obb.rotation_deg
            local_ys = [_to_local(cand.cx, cand.cy, ref_rot)[1] for _, cand, _, _, _, _, _, _ in staged]
            unified_y = max(local_ys) if locked_slot == "above_flush" else min(local_ys)
            realigned: list[tuple[int, OrientedBox, float, float, int, str, float, int]] = []
            realigned_obbs: list[OrientedBox] = []
            all_ok = True
            for idx, cand, trn_h, trn_wf, _, emit_text, out_ref_w, out_att in staged:
                lx, _ = _to_local(cand.cx, cand.cy, ref_rot)
                new_cand = _candidate_obb_from_local(lx, unified_y, cand.width, cand.height, cand.rotation_deg)
                h_src = _callout_char_height(items[idx])
                if grid.hits_hard_obstacle(new_cand, 0.08 * h_src, extra_boxes=realigned_obbs):
                    all_ok = False
                    break
                realigned.append(
                    (idx, new_cand, trn_h, trn_wf, grid.count_background_crossings(new_cand), emit_text, out_ref_w, out_att)
                )
                realigned_obbs.append(new_cand)
            if all_ok:
                aligned_staged = realigned

        for idx, cand, trn_h, trn_wf, bg_cross, emit_text, out_ref_w, out_att in aligned_staged:
            placed(idx, _make_callout_placement(
                items[idx],
                tier=1,
                slot=locked_slot,
                obb=cand,
                height=trn_h,
                width_factor=trn_wf,
                bg_cross=bg_cross,
                array_locked=True,
                target_layer=target_layers[idx],
                translated_text=emit_text,
                ref_width=out_ref_w,
                attachment_point=out_att,
            ))
            grid.add_text_box(cand)

    # ── 第二阶段：其余单体（及阵列中个别被硬障碍挡住的成员）逐条按 C3 求解 ────
    for idx, item in enumerate(items):
        if idx in results:
            continue
        if check_stop is not None:
            check_stop()
        single = _solve_single_callout(item, grid, companion_below(idx), target_layers[idx])
        placed(idx, single)
        grid.add_text_box(single.obb)

    return [results[idx] for idx in range(len(items))]


# ── 模块 4：伴生双语图层清洗与 DXF 表 / MTEXT / LEADER 构建器 ──────────────────


def _max_layer_name_length(dxf_version: str) -> int:
    ver = str(dxf_version or "").strip().upper()
    if ver in {"AC1009", "AC1006", "AC1004", "R12", "R11", "R10"}:
        return 31
    return 255


def _truncate_with_hash(prefix: str, suffix: str, max_len: int, raw_seed: str) -> str:
    candidate = f"{prefix}{suffix}"
    if len(candidate) <= max_len:
        return candidate
    short_hash = hashlib.sha256(raw_seed.encode("utf-8")).hexdigest()[:4].upper()
    # 保留 <prefix>_<4位哈希><suffix> 结构，确保严格 <= max_len 且确定性无碰撞。
    keep = max(1, max_len - len(suffix) - 5)
    trimmed = prefix[:keep].rstrip("_") or "L"
    return f"{trimmed}_{short_hash}{suffix}"


def sanitize_companion_layer_name(
    source_layer: str,
    *,
    existing_layers: Collection[str] = (),
    dxf_version: str = "AC1027",
    unified_layer: str = UNIFIED_TRANSLATION_LAYER,
    mode: str = "mirror",
) -> str:
    """按 DXF 符号表规范懒生成伴生双语图层名 ``<清洗后原图层>_TRANS``。

    规则：
    - ``mode="unified"`` 或空原图层名 → 直接返回 ``XL_BILINGUAL_TRANS``；
    - 外部参照（XREF）含 ``|`` 的图层 → 直接回落 ``XL_BILINGUAL_TRANS``；
    - 清洗 DXF 非法字符 ``<> / \\ " : ; ? * | = ` `` 为 ``_``；
    - ``AC1009``（R12）超 31 字符或 R2000+ 超 255 字符时安全截断并附 4 位短哈希 + ``_TRANS``；
    - 与 ``existing_layers`` 重名冲突时自动追加 ``_XLT`` 避让（仍遵守长度上限）。
    """
    if mode == "unified":
        return unified_layer
    raw = str(source_layer or "").strip()
    if not raw or "|" in raw:
        return unified_layer

    cleaned = _ILLEGAL_LAYER_CHAR_RE.sub("_", raw).strip()
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        return unified_layer

    max_len = _max_layer_name_length(dxf_version)
    candidate = _truncate_with_hash(cleaned, COMPANION_LAYER_SUFFIX, max_len, raw)

    existing_upper = {str(name).strip().upper() for name in existing_layers}
    if candidate.upper() not in existing_upper:
        return candidate

    # 若原图恰好已有同名 *_TRANS 图层，追加 _XLT（必要时带序号）避让。
    for attempt in range(1, 100):
        extra_suffix = "_XLT" if attempt == 1 else f"_XLT{attempt}"
        alt = _truncate_with_hash(cleaned, f"{COMPANION_LAYER_SUFFIX}{extra_suffix}", max_len, f"{raw}#{attempt}")
        if alt.upper() not in existing_upper:
            return alt
    return unified_layer


def _make_record(template: Any, code: int, value: str) -> Any:
    if template is not None:
        return _copy(template, code=code, value=value)
    from core.cad_translation import DxfRecord

    return DxfRecord(code=code, value=value, code_text=str(code))


def ensure_appid_registered(
    records: list[Any],
    handles: HandleAllocator | None = None,
    app_name: str = APP_NAME,
) -> bool:
    """确保 ``APPID`` 表中已注册 ``app_name``（默认 ``XL_TRANSLATOR``），幂等防 ODA ``Invalid RegApp``。"""
    bounds = _table_bounds(records, "APPID")
    if bounds is None:
        return False
    start, end = bounds
    existing = _table_record_names(records, start, end, "APPID")
    if app_name.upper() in existing:
        return True

    own_allocator = handles is None
    allocator = handles if handles is not None else HandleAllocator(records)

    def edit(body: list[Any]) -> list[Any]:
        return [_copy(r, value="0") if r.code == 70 else r for r in body if r.code < 1000]

    if existing:
        ok = _ensure_table_record(records, allocator, "APPID", app_name, edit)
        if own_allocator:
            allocator.finish()
        return ok

    # 极简 DXF 里的空 APPID 表：无模板可克隆时直接合成一条标准 APPID 记录。
    template = records[start]
    handle = allocator.next()
    entry: list[Any] = [_make_record(template, 0, "APPID")]
    if handle is not None:
        entry.append(_make_record(template, 5, handle))
    has_subclass = any(r.code == 100 for r in records[start:end])
    if has_subclass:
        entry.append(_make_record(template, 100, "AcDbSymbolTableRecord"))
        entry.append(_make_record(template, 100, "AcDbRegAppTableRecord"))
    entry.append(_make_record(template, 2, app_name))
    entry.append(_make_record(template, 70, "0"))
    records[end:end] = entry
    for index in range(start + 1, end):
        if records[index].code == 0:
            break
        if records[index].code == 70:
            try:
                count_str = str(int(records[index].value.strip()) + 1).rjust(len(records[index].value))
                records[index] = _copy(records[index], value=count_str)
            except ValueError as exc:
                logger.debug("更新 APPID 表计数 70 失败，保留原值：%s", exc)
            break
    if own_allocator:
        allocator.finish()
    return True


def ensure_companion_layer(
    records: list[Any],
    handles: HandleAllocator,
    layer_name: str,
    *,
    aci_color: int = DEFAULT_LAYER_ACI_COLOR,
    true_color: int | None = DEFAULT_LAYER_TRUE_COLOR,
    lineweight: int = DEFAULT_LAYER_LINEWEIGHT,
    plottable: bool = True,
) -> bool:
    """按需懒创建（或刷新）伴生双语图层，写入 TrueColor ``420`` 与细线宽 ``370=18``。"""
    bounds = _table_bounds(records, "LAYER")
    if bounds is None:
        return False

    def edit(body: list[Any]) -> list[Any]:
        out: list[Any] = []
        seen: set[int] = set()
        for record in body:
            code = record.code
            if code >= 1000:
                continue
            if code == 70:
                record = _copy(record, value="0")
            elif code == 62:
                record = _copy(record, value=str(aci_color))
            elif code == 420:
                if true_color is None:
                    continue
                record = _copy(record, value=str(true_color))
            elif code == 370:
                record = _copy(record, value=str(lineweight))
            elif code == 290:
                record = _copy(record, value="1" if plottable else "0")
            seen.add(code)
            out.append(record)
        anchor = next((i for i, r in enumerate(out) if r.code == 62), None)
        if anchor is None:
            anchor = next((i for i, r in enumerate(out) if r.code == 2), len(out) - 1)
        tmpl = out[anchor]
        inserts: list[Any] = []
        if 62 not in seen:
            inserts.append(_make_record(tmpl, 62, str(aci_color)))
        if true_color is not None and 420 not in seen:
            inserts.append(_make_record(tmpl, 420, str(true_color)))
        if 6 not in seen:
            inserts.append(_make_record(tmpl, 6, "CONTINUOUS"))
        if 290 not in seen:
            inserts.append(_make_record(tmpl, 290, "1" if plottable else "0"))
        if 370 not in seen:
            inserts.append(_make_record(tmpl, 370, str(lineweight)))
        if inserts:
            out[anchor + 1:anchor + 1] = inserts
        return out

    return _ensure_table_record(records, handles, "LAYER", layer_name, edit)


def _chunk_mtext_payload(raw: str) -> list[str]:
    chunks: list[str] = []
    current = ""
    for token in _MTEXT_CHUNK_TOKEN_RE.findall(raw):
        if current and len(current) + len(token) > _MTEXT_CHUNK_LIMIT:
            chunks.append(current)
            current = ""
        current += token
    chunks.append(current)
    return chunks


def build_bilingual_mtext_records(
    text: str,
    x: float,
    y: float,
    height: float,
    layer: str,
    *,
    handle: str | None = None,
    owner_handle: str | None = None,
    style: str = TRANSLATION_STYLE,
    rotation_deg: float = 0.0,
    attachment_point: int = 5,
    ref_width: float = 0.0,
    width_factor: float = 1.0,
    use_background_mask: bool = False,
    mask_flags: int = MTEXT_BG_MASK_DRAWING_COLOR,
    mask_border_offset: float = MTEXT_BG_MASK_BORDER_OFFSET,
    aci_color: int | None = None,
    true_color: int | None = None,
    lineweight: int | None = None,
    paperspace: bool = False,
    xdata_kind: str | None = MARK_ADDED,
    xdata_payload: str = "",
    template: Any = None,
) -> list[Any]:
    """构造完整 DXF ``MTEXT`` 译文实体记录（含 ``11/21`` 方向向量、``90=3/45=1.15`` 断线遮罩与 XDATA）。"""
    attach = attachment_point if attachment_point in _MTEXT_ATTACH_TO_ALIGN else 5
    rad = math.radians(rotation_deg % 360.0)
    dir_x = round(math.cos(rad), 12)
    dir_y = round(math.sin(rad), 12)

    payload = str(text or "").replace("\r\n", "\n").replace("\n", "\\P")
    if 0.0 < width_factor < 1.0 - 1e-6 and not payload.startswith(("\\W", "\\w")):
        payload = f"\\W{_format_number(round(width_factor, 4))};{payload}"
    chunks = _chunk_mtext_payload(payload)

    out: list[Any] = [_make_record(template, 0, "MTEXT")]
    if handle:
        out.append(_make_record(template, 5, handle))
    if owner_handle:
        out.append(_make_record(template, 330, owner_handle))
    out.append(_make_record(template, 100, "AcDbEntity"))
    if paperspace:
        out.append(_make_record(template, 67, "1"))
    out.append(_make_record(template, 8, layer))
    if aci_color is not None:
        out.append(_make_record(template, 62, str(aci_color)))
    if true_color is not None:
        out.append(_make_record(template, 420, str(true_color)))
    if lineweight is not None:
        out.append(_make_record(template, 370, str(lineweight)))

    out.append(_make_record(template, 100, "AcDbMText"))
    out.append(_make_record(template, 10, _format_number(x)))
    out.append(_make_record(template, 20, _format_number(y)))
    out.append(_make_record(template, 30, "0.0"))
    out.append(_make_record(template, 40, _format_number(max(height, 1e-6))))
    out.append(_make_record(template, 41, _format_number(max(ref_width, 0.0))))
    out.append(_make_record(template, 71, str(attach)))
    out.append(_make_record(template, 72, "5"))
    for chunk in chunks[:-1]:
        out.append(_make_record(template, 3, chunk))
    out.append(_make_record(template, 1, chunks[-1]))
    if style:
        out.append(_make_record(template, 7, style))
    out.append(_make_record(template, 11, _format_number(dir_x)))
    out.append(_make_record(template, 21, _format_number(dir_y)))
    out.append(_make_record(template, 31, "0.0"))
    out.append(_make_record(template, 50, _format_number(rotation_deg % 360.0)))

    if use_background_mask:
        clamped_offset = min(max(float(mask_border_offset), 1.0), 5.0)
        out.append(_make_record(template, 90, str(int(mask_flags))))
        out.append(_make_record(template, 45, _format_number(clamped_offset)))
        out.append(_make_record(template, 441, "0"))

    if xdata_kind is not None:
        out.extend(marker_records(out[0], xdata_kind, xdata_payload))
    return out


def build_bilingual_leader_records(
    points: Sequence[tuple[float, float]],
    layer: str,
    *,
    handle: str | None = None,
    owner_handle: str | None = None,
    true_color: int | None = None,
    lineweight: int | None = DEFAULT_LAYER_LINEWEIGHT,
    paperspace: bool = False,
    xdata_kind: str | None = MARK_ADDED,
    template: Any = None,
) -> list[Any]:
    """构造 Tier 3 低调极细 ``LEADER`` 实体记录（无刺眼圆点，与译文同层、支持重翻自动清理）。"""
    pts = list(points)
    if len(pts) < 2:
        return []
    out: list[Any] = [_make_record(template, 0, "LEADER")]
    if handle:
        out.append(_make_record(template, 5, handle))
    if owner_handle:
        out.append(_make_record(template, 330, owner_handle))
    out.append(_make_record(template, 100, "AcDbEntity"))
    if paperspace:
        out.append(_make_record(template, 67, "1"))
    out.append(_make_record(template, 8, layer))
    if true_color is not None:
        out.append(_make_record(template, 420, str(true_color)))
    if lineweight is not None:
        out.append(_make_record(template, 370, str(lineweight)))

    out.append(_make_record(template, 100, "AcDbLeader"))
    out.append(_make_record(template, 71, "0"))  # 无刺眼箭头/大圆点
    out.append(_make_record(template, 72, "0"))  # 直线段折线
    out.append(_make_record(template, 73, "3"))  # 独立引线（不绑定外挂标注）
    out.append(_make_record(template, 76, str(len(pts))))
    for px, py in pts:
        out.append(_make_record(template, 10, _format_number(px)))
        out.append(_make_record(template, 20, _format_number(py)))
        out.append(_make_record(template, 30, "0.0"))
    if xdata_kind is not None:
        out.extend(marker_records(out[0], xdata_kind, ""))
    return out


def build_line_records(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    layer: str,
    *,
    handle: str | None = None,
    owner_handle: str | None = None,
    paperspace: bool = False,
    xdata_kind: str | None = MARK_ADDED,
    template: Any = None,
) -> list[Any]:
    """构造一条 ``LINE``（并排译文表的格线），挂上新增标记，再翻一次时整个删掉。"""
    out: list[Any] = [_make_record(template, 0, "LINE")]
    if handle:
        out.append(_make_record(template, 5, handle))
    if owner_handle:
        out.append(_make_record(template, 330, owner_handle))
    out.append(_make_record(template, 100, "AcDbEntity"))
    if paperspace:
        out.append(_make_record(template, 67, "1"))
    out.append(_make_record(template, 8, layer))
    out.append(_make_record(template, 100, "AcDbLine"))
    for code, value in ((10, x1), (20, y1), (30, 0.0), (11, x2), (21, y2), (31, 0.0)):
        out.append(_make_record(template, code, _format_number(value)))
    if xdata_kind is not None:
        out.extend(marker_records(out[0], xdata_kind, ""))
    return out


# ── 模块 5：V3 双语主管道三级路由与写回编排 ────────────────────────────────────

CAD_NOTES_LAYOUT_MODES_TUPLE: tuple[str, ...] = ("auto", "dual_column", "interleaved", "sidecar")
_DIM_LAYER_KEYWORDS = ("DIM", "COTE", "COTATION", "标注", "尺寸")


def normalize_notes_layout_mode(value: Any) -> str:
    """规范化设计说明排版模式，非法值安全回落 ``"auto"``。"""
    if not isinstance(value, str):
        return "auto"
    cleaned = value.strip().lower()
    return cleaned if cleaned in CAD_NOTES_LAYOUT_MODES_TUPLE else "auto"


@dataclass
class V3NoteBlockContext:
    """译前单行 TEXT 设计说明聚类上下文，供翻译选词与译后排版复用。"""

    blocks: list[Any] = field(default_factory=list)
    entity_no_to_head_id: dict[int, int] = field(default_factory=dict)
    extra_texts: list[str] = field(default_factory=list)
    merged_fragment_texts: set[str] = field(default_factory=set)
    solid_segments: dict[tuple[str, str], list[Segment2D]] = field(default_factory=dict)
    curve_segments: dict[tuple[str, str], list[Segment2D]] = field(default_factory=dict)


@dataclass
class V3WritebackStats:
    """V3 主管道写回统计，用于同步主管道计数、实体守恒核对与日志提示。"""

    handled_head_ids: set[int] = field(default_factory=set)
    bilingual_added: int = 0
    replaced_source_units: int = 0
    notes_blocks_placed: int = 0
    notes_banner_zh: str = ""
    closed_cells_placed: int = 0
    callouts_placed: int = 0
    callouts_leaders: int = 0
    layout_unresolved: list[dict[str, str]] = field(default_factory=list)
    #: 表格格内优先时原文同比缩小的格：格里原文（从上到下，`` / `` 隔开）、缩到的比例。
    cells_shrunk: list[dict[str, Any]] = field(default_factory=list)
    companion_layers_created: list[str] = field(default_factory=list)


def _read_dxf_version(records: Sequence[Any]) -> str:
    for idx, rec in enumerate(records[:-1]):
        if rec.code == 9 and rec.value.strip().upper() == "$ACADVER":
            nxt = records[idx + 1]
            if nxt.code == 1 and nxt.value.strip():
                return nxt.value.strip().upper()
    return "AC1027"


def _existing_layer_names(records: Sequence[Any]) -> set[str]:
    bounds = _table_bounds(records, "LAYER")
    if bounds is None:
        return set()
    return set(_table_record_names(records, bounds[0], bounds[1], "LAYER").keys())


def _block_insert_counts(records: Sequence[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for start, end in _entity_ranges(records):
        if records[start].value.strip().upper() != "INSERT":
            continue
        for rec in records[start + 1:end]:
            if rec.code == 2:
                name = rec.value.strip().upper()
                if name:
                    counts[name] = counts.get(name, 0) + 1
                break
    return counts


def _entity_head_to_range(records: Sequence[Any]) -> Any:
    """实体开头记录的 id → 现在的 ``(start, end)``。

    写回期间记录表是 :class:`core.cad_record_index.TrackedRecords`，按记下的改动推算位置，
    不再每次整张图重扫（见 core.cad_record_index）。
    """
    return entity_spans(records)


def _entity_owner_and_space(body: Sequence[Any]) -> tuple[str | None, bool]:
    owner: str | None = None
    paperspace = False
    for rec in body:
        if rec.code == 101 or rec.code >= 1000:
            break
        if rec.code == 330 and owner is None:
            owner = rec.value.strip() or None
        elif rec.code == 67:
            paperspace = rec.value.strip() == "1"
    return owner, paperspace


def _entity_insert_after(records: Sequence[Any], start: int, end: int) -> int:
    """计算伴生实体的安全插入位置：普通实体插在自身之后，``ATTRIB`` 必须插在 ``SEQEND`` 之后。"""
    if records[start].value.strip().upper() != "ATTRIB":
        return end
    # 从本实体之后往下找，不必扫整张图。
    size = len(records)
    next_start = end
    while next_start < size:
        next_end = next_start + 1
        while next_end < size and records[next_end].code != 0:
            next_end += 1
        etype = records[next_start].value.strip().upper()
        if etype == "SEQEND":
            return next_end
        if etype != "ATTRIB":
            return next_start
        next_start = next_end
    return end


def _collect_non_solid_and_dim_segments(
    records: Sequence[Any],
) -> tuple[dict[tuple[str, str], list[Segment2D]], dict[tuple[str, str], list[Segment2D]]]:
    """收集 ``DIMENSION``/标注层线段（硬障碍）与非实线（虚线/轴网/配筋线，背景轻权障碍）。"""
    layers = _linetypes(records)
    dim_segs: dict[tuple[str, str], list[Segment2D]] = {}
    dashed_segs: dict[tuple[str, str], list[Segment2D]] = {}
    block = ""

    for start, end in _entity_ranges(records):
        if start >= end:
            continue
        etype = records[start].value.strip().upper()
        body = records[start + 1:end]
        if etype == "BLOCK":
            for rec in body:
                if rec.code == 2:
                    block = rec.value.strip().upper()
                    break
            continue
        if etype == "ENDBLK":
            block = ""
            continue
        if etype not in {"DIMENSION", "LINE", "LWPOLYLINE"}:
            continue

        fields: dict[int, str] = {}
        lw_pts: list[tuple[float, float]] = []
        for rec in body:
            if rec.code == 101 or rec.code >= 1000:
                break
            if etype == "LWPOLYLINE" and rec.code == 10:
                lw_pts.append((_float(rec.value), 0.0))
            elif etype == "LWPOLYLINE" and rec.code == 20 and lw_pts:
                lw_pts[-1] = (lw_pts[-1][0], _float(rec.value))
            else:
                fields.setdefault(rec.code, rec.value)
        container = ("BLOCK", block) if block else ("SPACE", "1" if str(fields.get(67, "0")).strip() == "1" else "0")
        layer_upper = str(fields.get(8, "0")).strip().upper()
        is_dim_layer = any(key in layer_upper for key in _DIM_LAYER_KEYWORDS)

        if etype == "DIMENSION":
            pts: list[tuple[float, float]] = []
            for x_code, y_code in ((10, 20), (13, 23), (14, 24)):
                if x_code in fields and y_code in fields:
                    pts.append((_float(fields[x_code]), _float(fields[y_code])))
            if len(pts) >= 2:
                for p1, p2 in itertools.pairwise(pts):
                    if p1 != p2:
                        dim_segs.setdefault(container, []).append((p1[0], p1[1], p2[0], p2[1]))
            continue

        segs_local: list[Segment2D] = []
        if etype == "LINE":
            x1, y1, x2, y2 = (_float(fields.get(c)) for c in (10, 20, 11, 21))
            if (x1, y1) != (x2, y2):
                segs_local.append((x1, y1, x2, y2))
        elif etype == "LWPOLYLINE" and len(lw_pts) >= 2:
            closed = bool(_int(fields.get(70)) & 1)
            pairs = list(zip(lw_pts, lw_pts[1:] + (lw_pts[:1] if closed else []), strict=False))
            for (x1, y1), (x2, y2) in pairs:
                if (x1, y1) != (x2, y2):
                    segs_local.append((x1, y1, x2, y2))

        if not segs_local:
            continue
        if is_dim_layer:
            dim_segs.setdefault(container, []).extend(segs_local)
        elif not _solid(fields, layers):
            dashed_segs.setdefault(container, []).extend(segs_local)

    return dim_segs, dashed_segs


_Affine2D = tuple[float, float, float, float, float, float]
_BBox2D = tuple[float, float, float, float]
_IDENTITY_AFFINE: _Affine2D = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_MAX_BLOCK_ARRAY_DIM = 2000
_MAX_BLOCK_ARRAY_COPIES = 2000
_MAX_BLOCK_ARRAY_CHECKS = 20000
_BLOCK_GEOM_TYPES = frozenset({
    "LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE",
    "SOLID", "TRACE", "3DFACE", "LEADER", "SPLINE", "DIMENSION",
})
_BLOCK_REF_TYPES = frozenset({"INSERT", "MINSERT", "ACAD_TABLE"})


@dataclass(frozen=True, slots=True)
class _BlockRef:
    """一次图块引用（INSERT / MINSERT / ACAD_TABLE / DIMENSION 匿名块）。"""

    name: str
    x: float
    y: float
    scale_x: float
    scale_y: float
    rotation_deg: float
    mirror_ocs: bool = False
    cols: int = 1
    rows: int = 1
    col_spacing: float = 0.0
    row_spacing: float = 0.0


def _compose_affine(m1: _Affine2D, m2: _Affine2D) -> _Affine2D:
    a1, b1, c1, d1, tx1, ty1 = m1
    a2, b2, c2, d2, tx2, ty2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        a1 * tx2 + b1 * ty2 + tx1,
        c1 * tx2 + d1 * ty2 + ty1,
    )


def _block_ref_affine(ref: _BlockRef, base: tuple[float, float], col: int = 0, row: int = 0) -> _Affine2D:
    bx, by = base
    rad = math.radians(ref.rotation_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    ox = -bx * ref.scale_x + col * ref.col_spacing
    oy = -by * ref.scale_y + row * ref.row_spacing
    a = ref.scale_x * cos_a
    b = -ref.scale_y * sin_a
    c = ref.scale_x * sin_a
    d = ref.scale_y * cos_a
    tx = ref.x + ox * cos_a - oy * sin_a
    ty = ref.y + ox * sin_a + oy * cos_a
    if ref.mirror_ocs:
        return (-a, -b, c, d, -tx, ty)
    return (a, b, c, d, tx, ty)


def _transform_bbox(bbox: _BBox2D, m: _Affine2D) -> _BBox2D:
    x0, y0, x1, y1 = bbox
    a, b, c, d, tx, ty = m
    xs = (a * x0 + b * y0 + tx, a * x1 + b * y0 + tx, a * x0 + b * y1 + tx, a * x1 + b * y1 + tx)
    ys = (c * x0 + d * y0 + ty, c * x1 + d * y0 + ty, c * x0 + d * y1 + ty, c * x1 + d * y1 + ty)
    return (min(xs), min(ys), max(xs), max(ys))


def _block_ref_bbox(
    ref: _BlockRef, base: tuple[float, float], child_bbox: _BBox2D, parent_m: _Affine2D,
) -> _BBox2D:
    corners = {(0, 0), (ref.cols - 1, 0), (0, ref.rows - 1), (ref.cols - 1, ref.rows - 1)}
    x0 = y0 = math.inf
    x1 = y1 = -math.inf
    for col, row in corners:
        bx0, by0, bx1, by1 = _transform_bbox(
            child_bbox, _compose_affine(parent_m, _block_ref_affine(ref, base, col, row)),
        )
        x0, y0 = min(x0, bx0), min(y0, by0)
        x1, y1 = max(x1, bx1), max(y1, by1)
    return (x0, y0, x1, y1)


def _bboxes_overlap(a: _BBox2D, b: _BBox2D) -> bool:
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def _ellipse_chords(
    cx: float, cy: float, mx: float, my: float, ratio: float, start: float, end: float, mirror_ocs: bool,
) -> list[Segment2D]:
    if math.hypot(mx, my) <= 1e-9 or ratio <= 0.0:
        return []
    sign = -1.0 if mirror_ocs else 1.0
    nx, ny = -my * ratio * sign, mx * ratio * sign
    sweep = (end - start) % (2.0 * math.pi)
    if sweep <= 1e-9:
        sweep = 2.0 * math.pi
    steps = max(4, math.ceil(abs(sweep) / (math.pi / 8.0)))
    pts = [
        (
            cx + mx * math.cos(start + sweep * i / steps) + nx * math.sin(start + sweep * i / steps),
            cy + my * math.cos(start + sweep * i / steps) + ny * math.sin(start + sweep * i / steps),
        )
        for i in range(steps + 1)
    ]
    return [(x1, y1, x2, y2) for (x1, y1), (x2, y2) in itertools.pairwise(pts) if (x1, y1) != (x2, y2)]


def _viewport_to_model_bbox(viewport: _Viewport, box: _BBox2D) -> _BBox2D:
    x0, y0, x1, y1 = box
    cos_t, sin_t = math.cos(viewport.twist), math.sin(viewport.twist)
    inv_scale = 1.0 / viewport.scale
    mx: list[float] = []
    my: list[float] = []
    for px, py in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
        qx = (px - viewport.center_x) * inv_scale
        qy = (py - viewport.center_y) * inv_scale
        mx.append(viewport.model_x + qx * cos_t + qy * sin_t)
        my.append(viewport.model_y - qx * sin_t + qy * cos_t)
    return (min(mx), min(my), max(mx), max(my))


class _BlockSegmentIndex:
    """按需展开图块（INSERT / MINSERT / ACAD_TABLE / 嵌套图块）内的线段，供并排译文表落位避线。

    和 :func:`core.cad_layout._geometry` 相比：不筛线型（虚线、中心线、标注层线都算）、包含
    ``SOLID``/``TRACE``/``3DFACE``/``ELLIPSE``/``LEADER``/``SPLINE``/``DIMENSION``/``MINSERT``/``ACAD_TABLE``
    以及负 ``230`` 镜像图块，并按候选落位框的外接矩形剪枝，避免大图触及 ``_MAX_SEGMENTS`` 截断后漏掉图块。
    """

    def __init__(self, records: Sequence[Any]) -> None:
        self._own: dict[str, list[Segment2D]] = {}
        self._refs: dict[tuple[str, str], list[_BlockRef]] = {}
        self._bases: dict[str, tuple[float, float]] = {}
        self._viewports: dict[tuple[str, str], list[_Viewport]] = {}
        self._bbox_cache: dict[str, _BBox2D | None] = {}
        dim_fallbacks: list[tuple[str, str, list[Segment2D]]] = []

        def add_polyline(block_name: str, points: list[tuple[float, float, float]], closed: bool, mirror: bool) -> None:
            if len(points) < 2:
                return
            edges = list(zip(points, points[1:] + (points[:1] if closed else []), strict=False))
            segs: list[Segment2D] = []
            for (x1, y1, bulge), (x2, y2, _next) in edges:
                if (x1, y1) == (x2, y2):
                    continue
                if abs(bulge) <= 1e-9:
                    segs.append((x1, y1, x2, y2))
                else:
                    segs.extend(_bulge_chords(x1, y1, x2, y2, bulge))
            if mirror:
                segs = [(-x1, y1, -x2, y2) for x1, y1, x2, y2 in segs]
            if segs:
                self._own.setdefault(block_name, []).extend(segs)

        block = ""
        polyline: tuple[str, bool, bool, list[tuple[float, float, float]]] | None = None
        for start, end in _entity_ranges(records):
            if start >= end:
                continue
            etype = records[start].value.strip().upper()
            body = records[start + 1:end]
            if polyline is not None and etype == "VERTEX":
                vfields: dict[int, str] = {}
                for rec in body:
                    if rec.code == 101 or rec.code >= 1000:
                        break
                    vfields.setdefault(rec.code, rec.value)
                if not (_int(vfields.get(70)) & 128):
                    polyline[3].append((_float(vfields.get(10)), _float(vfields.get(20)), _float(vfields.get(42))))
                continue
            if polyline is not None:
                add_polyline(polyline[0], polyline[3], polyline[1], polyline[2])
                polyline = None
            if etype == "BLOCK":
                bfields: dict[int, str] = {}
                for rec in body:
                    if rec.code == 101 or rec.code >= 1000:
                        break
                    bfields.setdefault(rec.code, rec.value)
                block = str(bfields.get(2, "")).strip().upper()
                if block:
                    self._bases[block] = (_float(bfields.get(10)), _float(bfields.get(20)))
                continue
            if etype in {"ENDBLK", "SECTION", "ENDSEC"}:
                block = ""
                continue
            if etype not in _BLOCK_REF_TYPES and etype != "VIEWPORT" and etype != "DIMENSION":
                if not block or etype not in _BLOCK_GEOM_TYPES:
                    continue

            fields: dict[int, str] = {}
            lw_pts: list[tuple[float, float, float]] = []
            pts_10: list[tuple[float, float]] = []
            pts_11: list[tuple[float, float]] = []
            for rec in body:
                if rec.code == 101 or rec.code >= 1000:
                    break
                if etype == "ACAD_TABLE" and rec.code == 100 and rec.value.strip() == "AcDbTable":
                    break
                if etype == "LWPOLYLINE" and rec.code == 10:
                    lw_pts.append((_float(rec.value), 0.0, 0.0))
                elif etype == "LWPOLYLINE" and rec.code == 20 and lw_pts:
                    lw_pts[-1] = (lw_pts[-1][0], _float(rec.value), lw_pts[-1][2])
                elif etype == "LWPOLYLINE" and rec.code == 42 and lw_pts:
                    lw_pts[-1] = (lw_pts[-1][0], lw_pts[-1][1], _float(rec.value))
                elif etype in {"LEADER", "SPLINE"} and rec.code == 10:
                    pts_10.append((_float(rec.value), 0.0))
                elif etype in {"LEADER", "SPLINE"} and rec.code == 20 and pts_10:
                    pts_10[-1] = (pts_10[-1][0], _float(rec.value))
                elif etype == "SPLINE" and rec.code == 11:
                    pts_11.append((_float(rec.value), 0.0))
                elif etype == "SPLINE" and rec.code == 21 and pts_11:
                    pts_11[-1] = (pts_11[-1][0], _float(rec.value))
                else:
                    fields.setdefault(rec.code, rec.value)

            container = ("BLOCK", block) if block else ("SPACE", "1" if str(fields.get(67, "0")).strip() == "1" else "0")

            if etype == "VIEWPORT":
                viewport = _Viewport.parse(fields)
                if viewport is not None:
                    self._viewports.setdefault(container, []).append(viewport)
                continue

            if etype in _BLOCK_REF_TYPES:
                name = str(fields.get(2, "")).strip().upper()
                if not name:
                    continue
                if etype in {"INSERT", "MINSERT"}:
                    col_sp = _float(fields.get(44))
                    row_sp = _float(fields.get(45))
                    cols = min(max(_int(fields.get(70), 1), 1), _MAX_BLOCK_ARRAY_DIM) if abs(col_sp) > 1e-9 else 1
                    rows = min(max(_int(fields.get(71), 1), 1), _MAX_BLOCK_ARRAY_DIM) if abs(row_sp) > 1e-9 else 1
                else:
                    cols, rows, col_sp, row_sp = 1, 1, 0.0, 0.0
                self._refs.setdefault(container, []).append(_BlockRef(
                    name=name,
                    x=_float(fields.get(10)),
                    y=_float(fields.get(20)),
                    scale_x=_float(fields.get(41), 1.0) or 1.0,
                    scale_y=_float(fields.get(42), 1.0) or 1.0,
                    rotation_deg=_float(fields.get(50)),
                    mirror_ocs=_float(fields.get(230), 1.0) < 0.0,
                    cols=cols,
                    rows=rows,
                    col_spacing=col_sp,
                    row_spacing=row_sp,
                ))
                continue

            if etype == "DIMENSION":
                dim_block = str(fields.get(2, "")).strip().upper()
                if dim_block:
                    # DXF DIMENSION 匿名块 *D... 已在所属空间定位好，仅 12/22 为块偏移。
                    self._refs.setdefault(container, []).append(_BlockRef(
                        name=dim_block,
                        x=_float(fields.get(12)),
                        y=_float(fields.get(22)),
                        scale_x=1.0,
                        scale_y=1.0,
                        rotation_deg=0.0,
                    ))
                if block:
                    pts: list[tuple[float, float]] = []
                    for x_code, y_code in ((10, 20), (13, 23), (14, 24)):
                        if x_code in fields and y_code in fields:
                            pts.append((_float(fields[x_code]), _float(fields[y_code])))
                    if len(pts) >= 2:
                        fb = [(p1[0], p1[1], p2[0], p2[1]) for p1, p2 in itertools.pairwise(pts) if p1 != p2]
                        if fb:
                            if dim_block:
                                dim_fallbacks.append((block, dim_block, fb))
                            else:
                                self._own.setdefault(block, []).extend(fb)
                continue

            if not block:
                continue

            if etype == "LINE":
                x1, y1, x2, y2 = (_float(fields.get(c)) for c in (10, 20, 11, 21))
                if (x1, y1) != (x2, y2):
                    self._own.setdefault(block, []).append((x1, y1, x2, y2))
            elif etype == "LWPOLYLINE":
                add_polyline(block, lw_pts, bool(_int(fields.get(70)) & 1), _float(fields.get(230), 1.0) < 0.0)
            elif etype == "POLYLINE":
                flags = _int(fields.get(70))
                if not (flags & _POLYLINE_NOT_FLAT):
                    polyline = (block, bool(flags & 1), _float(fields.get(230), 1.0) < 0.0, [])
            elif etype in {"ARC", "CIRCLE"}:
                cx, cy, radius = _float(fields.get(10)), _float(fields.get(20)), _float(fields.get(40))
                if etype == "ARC":
                    start_a = math.radians(_float(fields.get(50)))
                    sweep = (math.radians(_float(fields.get(51))) - start_a) % (2.0 * math.pi) or (2.0 * math.pi)
                else:
                    start_a, sweep = 0.0, 2.0 * math.pi
                chords = _arc_chords(cx, cy, radius, start_a, sweep)
                if _float(fields.get(230), 1.0) < 0.0:
                    chords = [(-x1, y1, -x2, y2) for x1, y1, x2, y2 in chords]
                if chords:
                    self._own.setdefault(block, []).extend(chords)
            elif etype == "ELLIPSE":
                chords = _ellipse_chords(
                    _float(fields.get(10)), _float(fields.get(20)),
                    _float(fields.get(11)), _float(fields.get(21)),
                    _float(fields.get(40), 1.0),
                    _float(fields.get(41), 0.0), _float(fields.get(42), 2.0 * math.pi),
                    _float(fields.get(230), 1.0) < 0.0,
                )
                if chords:
                    self._own.setdefault(block, []).extend(chords)
            elif etype in {"SOLID", "TRACE", "3DFACE"}:
                if all(c in fields for c in (10, 20, 11, 21, 12, 22)):
                    p0 = (_float(fields[10]), _float(fields[20]))
                    p1 = (_float(fields[11]), _float(fields[21]))
                    p2 = (_float(fields[12]), _float(fields[22]))
                    p3 = (_float(fields[13]), _float(fields[23])) if (13 in fields and 23 in fields) else p2
                    if etype == "3DFACE":
                        verts = [p0, p1, p2] if p3 == p2 else [p0, p1, p2, p3]
                        mirror = False
                    else:
                        verts = [p0, p1, p2] if p3 == p2 else [p0, p1, p3, p2]
                        mirror = _float(fields.get(230), 1.0) < 0.0
                    edges = list(zip(verts, verts[1:] + verts[:1], strict=False))
                    segs = [(x1, y1, x2, y2) for (x1, y1), (x2, y2) in edges if (x1, y1) != (x2, y2)]
                    if mirror:
                        segs = [(-x1, y1, -x2, y2) for x1, y1, x2, y2 in segs]
                    if segs:
                        self._own.setdefault(block, []).extend(segs)
            elif etype == "LEADER":
                segs = [(x1, y1, x2, y2) for (x1, y1), (x2, y2) in itertools.pairwise(pts_10) if (x1, y1) != (x2, y2)]
                if segs:
                    self._own.setdefault(block, []).extend(segs)
            elif etype == "SPLINE":
                pts_use = pts_11 if len(pts_11) >= 2 else pts_10
                segs = [(x1, y1, x2, y2) for (x1, y1), (x2, y2) in itertools.pairwise(pts_use) if (x1, y1) != (x2, y2)]
                if segs:
                    self._own.setdefault(block, []).extend(segs)

        if polyline is not None:
            add_polyline(polyline[0], polyline[3], polyline[1], polyline[2])
        for owner_block, dim_block, fb in dim_fallbacks:
            if not self._own.get(dim_block) and not self._refs.get(("BLOCK", dim_block)):
                self._own.setdefault(owner_block, []).extend(fb)

    def _block_bbox(self, name: str, visiting: frozenset[str] = frozenset()) -> _BBox2D | None:
        if name in self._bbox_cache:
            return self._bbox_cache[name]
        if name in visiting:
            return None
        next_visiting = visiting | {name}
        x0 = y0 = math.inf
        x1 = y1 = -math.inf
        for sx1, sy1, sx2, sy2 in self._own.get(name, ()):
            x0 = min(x0, sx1, sx2)
            y0 = min(y0, sy1, sy2)
            x1 = max(x1, sx1, sx2)
            y1 = max(y1, sy1, sy2)
        hit_cycle = False
        for ref in self._refs.get(("BLOCK", name), ()):
            if ref.name in next_visiting:
                hit_cycle = True
                continue
            child = self._block_bbox(ref.name, next_visiting)
            if child is None:
                continue
            cx0, cy0, cx1, cy1 = _block_ref_bbox(ref, self._bases.get(ref.name, (0.0, 0.0)), child, _IDENTITY_AFFINE)
            x0, y0 = min(x0, cx0), min(y0, cy0)
            x1, y1 = max(x1, cx1), max(y1, cy1)
        bbox = None if x0 > x1 else (x0, y0, x1, y1)
        if not hit_cycle:
            self._bbox_cache[name] = bbox
        return bbox

    def segments_in(
        self,
        container: tuple[str, str],
        query_boxes: Sequence[_BBox2D] | None = None,
    ) -> list[Segment2D]:
        """返回 ``container`` 里图块引用（含嵌套）变换到该容器坐标后的线段。"""
        out: list[Segment2D] = []

        def matches(bbox: _BBox2D) -> bool:
            return query_boxes is None or any(_bboxes_overlap(bbox, qb) for qb in query_boxes)

        def expand_ref(ref: _BlockRef, parent_m: _Affine2D, visiting: frozenset[str]) -> None:
            if ref.name in visiting:
                return
            child_bbox = self._block_bbox(ref.name)
            if child_bbox is None:
                return
            base = self._bases.get(ref.name, (0.0, 0.0))
            if query_boxes is not None and not matches(_block_ref_bbox(ref, base, child_bbox, parent_m)):
                return
            next_visiting = visiting | {ref.name}
            own = self._own.get(ref.name, ())
            nested = self._refs.get(("BLOCK", ref.name), ())
            emitted_copies = 0
            checked = 0
            for col in range(ref.cols):
                for row in range(ref.rows):
                    checked += 1
                    if checked > _MAX_BLOCK_ARRAY_CHECKS:
                        return
                    m = _compose_affine(parent_m, _block_ref_affine(ref, base, col, row))
                    if query_boxes is not None and (ref.cols > 1 or ref.rows > 1):
                        if not matches(_transform_bbox(child_bbox, m)):
                            continue
                    emitted_copies += 1
                    if emitted_copies > _MAX_BLOCK_ARRAY_COPIES:
                        return
                    a, b, c, d, tx, ty = m
                    for x1, y1, x2, y2 in own:
                        wx1 = a * x1 + b * y1 + tx
                        wy1 = c * x1 + d * y1 + ty
                        wx2 = a * x2 + b * y2 + tx
                        wy2 = c * x2 + d * y2 + ty
                        if query_boxes is None or matches((min(wx1, wx2), min(wy1, wy2), max(wx1, wx2), max(wy1, wy2))):
                            out.append((wx1, wy1, wx2, wy2))
                    for child_ref in nested:
                        expand_ref(child_ref, m, next_visiting)

        initial = frozenset({container[1]}) if container[0] == "BLOCK" else frozenset()
        for ref in self._refs.get(container, ()):
            expand_ref(ref, _IDENTITY_AFFINE, initial)

        viewports = self._viewports.get(container)
        if viewports and container != ("SPACE", "0"):
            for viewport in viewports:
                vp_box: _BBox2D = (
                    viewport.center_x - viewport.half_width,
                    viewport.center_y - viewport.half_height,
                    viewport.center_x + viewport.half_width,
                    viewport.center_y + viewport.half_height,
                )
                if query_boxes is None:
                    clipped_boxes = [vp_box]
                else:
                    clipped_boxes = [
                        (max(qb[0], vp_box[0]), max(qb[1], vp_box[1]), min(qb[2], vp_box[2]), min(qb[3], vp_box[3]))
                        for qb in query_boxes
                        if _bboxes_overlap(qb, vp_box)
                    ]
                if not clipped_boxes:
                    continue
                model_boxes = [_viewport_to_model_bbox(viewport, cb) for cb in clipped_boxes]
                model_segs = self.segments_in(("SPACE", "0"), model_boxes)
                if model_segs:
                    out.extend(_viewport_segments(viewport, model_segs))

        return out


def _collect_insert_segments(
    records: Sequence[Any],
    container: tuple[str, str] = ("SPACE", "0"),
    query_boxes: Sequence[_BBox2D] | None = None,
) -> list[Segment2D]:
    """收集 ``container`` 里图块（含嵌套）变换到图纸坐标后的线段。"""
    return _BlockSegmentIndex(records).segments_in(container, query_boxes)


def detect_v3_note_blocks(
    records: Sequence[Any],
    units: Sequence[Any],
    candidates: Sequence[Any],
    plain_text_fn: Callable[[str], str],
    *,
    check_stop: Callable[[], None] | None = None,
    exclude_units: Collection[str] = (),
    geometry: tuple[dict[tuple[str, str], list[Segment2D]], dict[tuple[str, str], list[Segment2D]]] | None = None,
) -> V3NoteBlockContext:
    """译前阶段识别单行 ``TEXT`` 设计说明块与续行，合并自然断行供模型整句翻译。

    ``check_stop`` 在聚类各组之间定期调用（抛异常即中止），大图上这一步可能要几十秒。``exclude_units`` 是原图
    已有译文、不再翻的那些：不进说明块（A1：前 5 条旁边已有法文，以前还是整块 12 条一起重翻）。
    """
    from core.cad_notes_layout import cluster_note_blocks, note_items_from_text_entities

    solid_segments, curve_segments = geometry if geometry is not None else _geometry(records)
    entities = _collect_entities(records, plain_text_fn)
    if not entities:
        return V3NoteBlockContext(solid_segments=solid_segments, curve_segments=curve_segments)

    table_blocks = _table_block_names(records)
    entity_no_to_head_id = {ent.entity_no: id(records[ent.start]) for ent in entities}
    entity_no_by_head_id = {id(records[ent.start]): ent.entity_no for ent in entities}

    # 仅允许非锁定层/块（出现在 units 中）且非表格图块内的 TEXT 进入设计说明聚类。
    unlocked_head_ids: set[int] = set()
    excluded_head_ids: set[int] = set()
    for unit in units:
        if not unit.record_indices:
            continue
        idx = unit.record_indices[0]
        while idx > 0 and records[idx].code != 0:
            idx -= 1
        unlocked_head_ids.add(id(records[idx]))
        if unit.unit_id in exclude_units:
            excluded_head_ids.add(id(records[idx]))

    candidate_head_ids: set[int] = set()
    candidate_text_by_head_id: dict[int, str] = {}
    for unit in candidates:
        if not unit.record_indices:
            continue
        idx = unit.record_indices[0]
        while idx > 0 and records[idx].code != 0:
            idx -= 1
        hid = id(records[idx])
        candidate_head_ids.add(hid)
        candidate_text_by_head_id[hid] = unit.plain_text

    # 按容器过滤可参与聚类的 TEXT 实体，并补充实体真实图层与样式。
    note_items_by_container: dict[tuple[str, str], list[Any]] = {}
    layer_by_eno: dict[int, str] = {}
    style_by_eno: dict[int, str] = {}
    for ent in entities:
        if ent.entity_type != "TEXT":
            continue
        if ent.container[0] == "BLOCK" and ent.container[1] in table_blocks:
            continue
        hid = id(records[ent.start])
        if unlocked_head_ids and hid not in unlocked_head_ids or hid in excluded_head_ids:
            continue
        layer = "0"
        style = "STANDARD"
        for rec in records[ent.start + 1:ent.end]:
            if rec.code == 101 or rec.code >= 1000:
                break
            if rec.code == 8:
                layer = rec.value.strip() or "0"
            elif rec.code == 7:
                style = rec.value.strip() or "STANDARD"
        layer_by_eno[ent.entity_no] = layer
        style_by_eno[ent.entity_no] = style
        note_items_by_container.setdefault(ent.container, []).append(ent)

    block_refs = _block_insert_counts(records)
    detected_blocks: list[Any] = []
    for container, ents in note_items_by_container.items():
        if len(ents) < 4:
            continue
        raw_items = note_items_from_text_entities(ents)
        # 回填真实图层与样式，便于写回阶段生成 <原图层>_TRANS 伴生图层。
        enriched = [
            _dc_replace(
                item,
                layer=layer_by_eno.get(item.entity_id, item.layer),
                style=style_by_eno.get(item.entity_id, item.style),
            )
            for item in raw_items
        ]
        blocks = cluster_note_blocks(
            enriched,
            segments=solid_segments.get(container, ()),
            block_ref_counts=block_refs,
            check_stop=check_stop,
        )
        for blk in blocks:
            # 确认块内至少有 2 条可译候选实体，避免把已全为目标语言的说明块强行拆排。
            translatable_hits = sum(
                1
                for eid in blk.entity_ids
                if entity_no_to_head_id.get(eid) in candidate_head_ids
            )
            if translatable_hits >= 2:
                if is_enabled(CAD_LAYOUT_CORE):
                    # 多容器（模型空间 + 多个图块）逐容器聚类时 block_seq 各自从 1 起步，
                    # 统一重编全局唯一 block_id，避免写回阶段后一容器覆盖前一容器的译文与图框。
                    blk = _dc_replace(blk, block_id=f"N{len(detected_blocks) + 1}")
                detected_blocks.append(blk)

    extra_texts: list[str] = []
    seen_extra: set[str] = set()
    merged_fragment_enos: set[int] = set()
    for blk in detected_blocks:
        if blk.title_text and blk.title_text not in seen_extra:
            extra_texts.append(blk.title_text)
            seen_extra.add(blk.title_text)
        for clause in blk.clauses:
            src_key = clause.kv_key if clause.is_kv_dotted and clause.kv_key else clause.source_text
            if src_key and src_key not in seen_extra:
                extra_texts.append(src_key)
                seen_extra.add(src_key)
            if len(clause.entity_ids) > 1:
                merged_fragment_enos.update(clause.entity_ids)

    # 只出现在续行合并条款内部、且未在图上其他处独立出现的碎片行，可免去碎片化单独送翻。
    outside_texts: set[str] = set()
    for hid, txt in candidate_text_by_head_id.items():
        eno = entity_no_by_head_id.get(hid)
        if eno not in merged_fragment_enos:
            outside_texts.add(txt)
    merged_fragments: set[str] = set()
    for eno in merged_fragment_enos:
        hid = entity_no_to_head_id.get(eno)
        if hid is not None and hid in candidate_text_by_head_id:
            txt = candidate_text_by_head_id[hid]
            if txt not in outside_texts and txt not in seen_extra:
                merged_fragments.add(txt)

    return V3NoteBlockContext(
        blocks=detected_blocks,
        entity_no_to_head_id=entity_no_to_head_id,
        extra_texts=extra_texts,
        merged_fragment_texts=merged_fragments,
        solid_segments=solid_segments,
        curve_segments=curve_segments,
    )


def _number_first(marker: str, number: int | None, translation: str) -> str:
    """说明条款的编号由程序放回译文开头，不交给模型：模型常把「2.」挪到句尾或丢掉，对照不起来。

    译文开头已经是同一个编号就去掉重写；句尾孤零零一个同号的「 2.」也去掉。译成西文时「1、」「（1）」写成
    「1.」「(1)」。"""
    text = translation.strip()
    if number is None or not marker or not text:
        return translation
    n = str(number)
    text = re.sub(rf"^\s*[(（]?\s*{n}\s*[)）]?\s*[.．、:：)）]?\s*(?=\S)", "", text, count=1) \
        if re.match(rf"^\s*[(（]?\s*{n}(?!\d)(?![.．]\d)", text) else text
    text = re.sub(rf"\s+{n}\s*[.．、]?\s*$", "", text)
    cjk = bool(re.search(r"[\u3400-\u9fff]", text))
    label = marker.strip()
    if not cjk:
        label = label.replace("（", "(").replace("）", ")").replace("、", ".").replace("．", ".").replace("：", ":")
    return f"{label}{text}" if cjk else f"{label} {text}"


def _detect_sheet_frame(
    block_bbox: tuple[float, float, float, float],
    segments: Sequence[Segment2D],
    all_boxes: Sequence[tuple[float, float, float, float]],
    height: float,
) -> tuple[tuple[float, float, float, float] | None, tuple[float, float, float, float] | None]:
    """定位包裹说明块的图框内框与外框；无显式图框时返回合理的虚拟绘图区域。"""
    bl, br, bb, bt = block_bbox
    horizontals: list[tuple[float, float, float]] = []
    verticals: list[tuple[float, float, float]] = []
    for x1, y1, x2, y2 in segments:
        length = math.hypot(x2 - x1, y2 - y1)
        if length <= 1e-6:
            continue
        if abs(y1 - y2) <= 1e-4 * length:
            horizontals.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
        elif abs(x1 - x2) <= 1e-4 * length:
            verticals.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))

    left_candidates = [x for x, y0, y1 in verticals if x <= bl + 1e-3 and y0 <= bb + 1e-3 and y1 >= bt - 1e-3]
    right_candidates = [x for x, y0, y1 in verticals if x >= br - 1e-3 and y0 <= bb + 1e-3 and y1 >= bt - 1e-3]
    bottom_candidates = [y for y, x0, x1 in horizontals if y <= bb + 1e-3 and x0 <= bl + 1e-3 and x1 >= br - 1e-3]
    top_candidates = [y for y, x0, x1 in horizontals if y >= bt - 1e-3 and x0 <= bl + 1e-3 and x1 >= br - 1e-3]

    if left_candidates and right_candidates and bottom_candidates and top_candidates:
        outer = (min(left_candidates), max(right_candidates), min(bottom_candidates), max(top_candidates))
        # 若最外框内侧存在明显稍小的内图框（常见双线图框），以最外框为 outer、次外框（或最外框）为 inner。
        inner = outer
        if outer[1] > outer[0] + 1e-3 and outer[3] > outer[2] + 1e-3:
            return inner, outer

    # 无显式图框线时，基于本空间全部实体范围构造宽松虚拟内区，确保图内双栏/穿插试排正常收敛。
    if all_boxes:
        ul = min(b[0] for b in all_boxes)
        ur = max(b[1] for b in all_boxes)
        ub = min(b[2] for b in all_boxes)
        ut = max(b[3] for b in all_boxes)
    else:
        ul, ur, ub, ut = bl, br, bb, bt
    bw = max(br - bl, 10.0 * height)
    bh = max(bt - bb, 6.0 * height)
    virtual_inner = (
        min(ul, bl - 2.0 * height),
        max(ur, br + max(bw * 1.6, 30.0 * height)),
        min(ub, bb - max(bh * 0.6, 10.0 * height)),
        max(ut, bt + 2.0 * height),
    )
    virtual_outer = (ul, ur, ub, ut)
    return virtual_inner, virtual_outer


def _is_border_segment(seg: Segment2D, rect: tuple[float, float, float, float], tol: float = 1e-3) -> bool:
    sl, sr, sb, st = rect
    x1, y1, x2, y2 = seg
    if abs(y1 - y2) <= tol and (abs(y1 - sb) <= tol or abs(y1 - st) <= tol):
        return True
    return abs(x1 - x2) <= tol and (abs(x1 - sl) <= tol or abs(x1 - sr) <= tol)


def _update_entity_in_place_v3(
    records: list[Any],
    start: int,
    end: int,
    *,
    world_x: float,
    world_y: float,
    height: float,
    width_factor: float,
    halign: int,
    valign: int,
    new_text: str | None,
    style: str | None,
    can_mark: bool,
) -> None:
    """按 B3 封闭格方案原地更新 ``TEXT`` / ``ATTRIB`` 几何与文本，并写入 ``MARK_RESTORE`` 可逆标记。"""
    head = records[start]
    etype = head.value.strip().upper()
    body = list(records[start + 1:end])
    valign_code = 74 if etype in {"ATTRIB", "ATTDEF"} else 73
    tracked_codes = (10, 20, 11, 21, 40, 41, 72, valign_code, 7)

    orig_raw_text: str | None = None
    if new_text is not None:
        orig_raw_text = next((r.value for r in body if r.code == 1), "")

    restore_payload = (
        build_restore_payload(body, original_text=orig_raw_text, tracked_codes=tracked_codes)
        if can_mark
        else ""
    )

    # 先清理已有我方标记，准备在末尾重新挂载 MARK_RESTORE。
    out = [r for r in body]
    if can_mark:
        from core.cad_writeback import strip_marker

        out = strip_marker(out)

    updates: dict[int, str] = {
        10: _format_number(world_x),
        20: _format_number(world_y),
        11: _format_number(world_x),
        21: _format_number(world_y),
        40: _format_number(max(height, 1e-6)),
        41: _format_number(round(max(width_factor, 0.1), 4)),
        72: str(int(halign)),
        valign_code: str(int(valign)),
    }
    if new_text is not None:
        updates[1] = new_text

    seen: set[int] = set()
    for idx, rec in enumerate(out):
        if rec.code == 101 or rec.code >= 1000:
            break
        if rec.code in updates and rec.code not in seen:
            out[idx] = _copy(rec, value=updates[rec.code])
            seen.add(rec.code)

    # 按 DXF 子类顺序补齐缺失的组码（41/72/11/21 落 AcDbText，73/74 落对应子类末尾）。
    def _find_anchor(preferred: Sequence[int]) -> int:
        tail_limit = next((i for i, r in enumerate(out) if r.code == 101 or r.code >= 1000), len(out))
        for code in preferred:
            pos = next((i for i in range(tail_limit) if out[i].code == code), None)
            if pos is not None:
                return pos
        return max(0, tail_limit - 1)

    if 41 not in seen and out:
        pos = _find_anchor((40, 1))
        out.insert(pos + 1, _make_record(out[pos], 41, updates[41]))
    if 72 not in seen and out:
        pos = _find_anchor((7, 50, 41, 40, 1))
        out.insert(pos + 1, _make_record(out[pos], 72, updates[72]))
    if 11 not in seen and out:
        pos = _find_anchor((72, 20, 10))
        out.insert(pos + 1, _make_record(out[pos], 11, updates[11]))
        if 21 not in seen:
            out.insert(pos + 2, _make_record(out[pos], 21, updates[21]))
            seen.add(21)
    elif 21 not in seen and out:
        pos = _find_anchor((11,))
        out.insert(pos + 1, _make_record(out[pos], 21, updates[21]))
    if valign_code not in seen and out:
        if etype in {"ATTRIB", "ATTDEF"}:
            # 74 落在 AcDbAttribute 子类内（组码 70 / 2 之后）
            pos = _find_anchor((70, 2, 72))
        else:
            # TEXT 的 73 落在实体尾部（XDATA 之前）
            pos = next((i for i, r in enumerate(out) if r.code == 101 or r.code >= 1000), len(out)) - 1
            pos = max(0, pos)
        out.insert(pos + 1, _make_record(out[pos], valign_code, updates[valign_code]))

    if style:
        out = set_style(out, style)
    if can_mark:
        out = append_marker(out, marker_records(head, MARK_RESTORE, restore_payload))
    records[start + 1:end] = out


def _pick_v3_text_style(
    text: str,
    orig_style: str,
    *,
    style_name: str | None,
    font: tuple[str, str] | None,
    cjk_fonts: Collection[tuple[str, str] | None],
) -> str:
    if style_name and (font in cjk_fonts or not needs_big_font(text)):
        return style_name
    return orig_style or "STANDARD"


def _encode_mtext_content(
    text: str,
    *,
    encode_text: Callable[[str, bool], str],
    run_font: str | None,
) -> str:
    encoded = encode_text(text, True)
    if run_font:
        return f"{{{run_font}{encoded}}}"
    return encoded


def _layout_group_obbs(
    groups: Sequence[Any],
    entity_info_by_head: Mapping[int, tuple[Any, DxfTextGeometry]],
    display_mode: str,
) -> dict[int, OrientedBox]:
    """合成一个翻译单元的几段文字（``core.cad_text_merge.MergeGroup``）的外框，按第一段的 0 记录认。

    同一行的、逐字的：整组外框。上下拆行的：左右按整组，上下只算最下一行（原文在上）或最上一行
    （译文在上），译文排在整组下面或上面，字高还是一行的字高。几段方向不一样的不合框，照旧按第一段排。
    """
    found: dict[int, OrientedBox] = {}
    for group in groups:
        member_ids = [id(head) for head in group.heads]
        if not member_ids or any(member not in entity_info_by_head for member in member_ids):
            continue
        geoms = [entity_info_by_head[member][1] for member in member_ids]
        rotation = geoms[0].rotation_deg
        if any(abs((geom.rotation_deg - rotation + 180.0) % 360.0 - 180.0) > 1e-3 for geom in geoms):
            continue
        bounds = [geom.obb.local_bounds() for geom in geoms]
        left, right = min(b[0] for b in bounds), max(b[1] for b in bounds)
        if group.kind == "lines":
            line = bounds[0] if display_mode == "translation_first" else bounds[-1]
            bottom, top = line[2], line[3]
        else:
            bottom, top = min(b[2] for b in bounds), max(b[3] for b in bounds)
        cx, cy = _from_local((left + right) / 2, (bottom + top) / 2, rotation)
        found[member_ids[0]] = OrientedBox(cx, cy, right - left, top - bottom, rotation)
    return found


def apply_v3_bilingual_writeback(
    records: list[Any],
    *,
    check_stop: Callable[[], None] | None = None,
    progress: Callable[[str, int, int], None] | None = None,
    **kwargs: Any,
) -> V3WritebackStats:
    """执行 V3 等大双语三级互斥写回（Tier 1 设计说明 → Tier 2 封闭格 B3 → Tier 3 局部标注 C3）。

    写回期间把记录表换成会记改动的 :class:`TrackedRecords`，查实体位置按改动推算，写完再
    整体放回 ``records``（原地）。``check_stop`` 每排一条调用一次，点了停止就从里面抛出；
    ``progress(步骤, 已排, 共几条)`` 报每一级排到哪儿了。
    """
    tracked = TrackedRecords(records)
    try:
        return _apply_v3_bilingual_writeback(tracked, check_stop=check_stop, progress=progress, **kwargs)
    finally:
        records[:] = tracked


@dataclass(frozen=True)
class _CoreNoteBlock:
    """交给新排版核心的一个说明块（几段单行文字）：原文不动，整块译文写成一段多行文字。"""

    hids: tuple[int, ...]
    source: str
    translation: str
    box: OrientedBox
    height: float
    frame: tuple[float, float, float, float] | None
    layer: str
    style: str
    container: tuple[str, str]


@dataclass(frozen=True)
class _CoreJob:
    """新排版核心的一条活：排版条目、落位实体（译文插在它后面）、盖住的实体、原文译文、原图层样式。"""

    item: Any
    anchor: int
    hids: tuple[int, ...]
    source: str
    translation: str
    layer: str
    style: str
    source_width_factor: float


@dataclass(frozen=True)
class _SideTableJob:
    """一张可以在旁边另画译文表的表：格子、格里的字（译文或照抄的原文）、要标成已排的原文实体。"""

    container: tuple[str, str]
    cells: tuple[ClosedCellBounds, ...]
    texts: tuple[Any, ...]
    styles: tuple[str, ...]
    hids: tuple[int, ...]
    anchor: int
    layer: str
    box: OrientedBox
    height: float
    copied_keys: frozenset[str] = frozenset()


def _preserve_cad_codes_text(value: str) -> str:
    """剥离 MTEXT 字体/字高外壳、保留 ``%%132`` / ``%%c`` / ``\\S...;`` 等工程符号控制码（用于并排表原样抄写）。"""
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
        if kind in {"percent", "stack", "symbol", "field"}:
            parts.append(tok)
        elif kind == "unicode":
            try:
                cp = int(tok[3:], 16)
                parts.append(chr(cp) if should_decode_dxf_unicode(cp, value, span.end) else tok)
            except ValueError as exc:
                logger.debug("无效的 DXF Unicode 转义 %r，原样保留：%s", tok, exc)
                parts.append(tok)
        elif kind == "mtext_toggle":
            if tok in {"\\P", "\\N"}:
                parts.append("\n")
        elif kind == "mtext_escape":
            if tok == "\\~":
                parts.append(" ")
            elif len(tok) == 2:
                parts.append(tok[1])
        cursor = span.end
    if cursor < len(value):
        parts.append(value[cursor:])
    return "".join(parts)


_STANDALONE_LATIN_WORD_RE = re.compile(r"(?<![A-Za-zÀ-ÿ0-9])[A-Za-zÀ-ÿ]{3,}(?![A-Za-zÀ-ÿ0-9])")


def _has_natural_latin(text: str) -> bool:
    """含真实拉丁字母自然语言词（排除 HEA200 / HRB400 / KZ1 / C30 / PVC 这类编号或短缩写）。"""
    if has_latin_words(text):
        return True
    words = _STANDALONE_LATIN_WORD_RE.findall(text)
    return len(words) >= 2 or any(len(w) >= 4 for w in words)


def _is_already_target_text(text: str, target_lang: str, *, table_has_non_latin: bool = False) -> bool:
    """未翻译格内文字是否已属目标语（用于识别原图本身已双语的表格）。"""
    stripped = text.strip()
    if not stripped:
        return False
    if not target_lang:
        return not has_cjk(stripped) and _has_natural_latin(stripped)
    code = base_lang(target_lang)
    if code in LATIN_TARGET_LANGS:
        if classify_text_language(stripped, target_lang) == TARGET:
            return True
        # 中文等非拉丁图纸（如 zh→fr）里，图签常见自带英文/法文对照（如 P. MANAGER / ITEM NAME / Section）。
        if table_has_non_latin and not has_cjk(stripped) and not NON_LATIN_SCRIPT_RE.search(stripped):
            return _has_natural_latin(stripped)
        return False
    return classify_text_language(stripped, target_lang) == TARGET


def _is_other_natural_language(text: str, target_lang: str) -> bool:
    """未翻译格内文字是否属非目标自然语言（如 fr→zh 表里已被「已有译文」跳过未重翻的法文原文）。"""
    stripped = text.strip()
    if not stripped:
        return False
    code = base_lang(target_lang)
    if not target_lang or code in LATIN_TARGET_LANGS:
        if has_cjk(stripped) or NON_LATIN_SCRIPT_RE.search(stripped):
            return True
        if target_lang and _has_natural_latin(stripped):
            return classify_text_language(stripped, target_lang) == FOREIGN
        return False
    if _is_already_target_text(stripped, target_lang):
        return False
    return _has_natural_latin(stripped) or bool(NON_LATIN_SCRIPT_RE.search(stripped))


def _find_side_tables(
    changed: Mapping[int, tuple[Any, str]],
    *,
    stats: Any,
    skip: Collection[int],
    group_tails: Collection[int],
    head_ranges: Mapping[int, tuple[int, int]],
    entity_info_by_head: Mapping[int, tuple[Any, DxfTextGeometry]],
    obbs_by_container: Mapping[tuple[str, str], Sequence[tuple[int, DxfTextGeometry]]],
    find_cell: Callable[[tuple[str, str], Any], ClosedCellBounds | None],
    container_extents: Mapping[tuple[str, str], float],
    table_blocks: Collection[str],
    text_style: Callable[[str, str], tuple[str, float, str]],
    target_lang: str = "",
    max_cells: int = 400,
    text_index: Callable[[tuple[str, str]], _TextCenterIndex] | None = None,
    check_stop: Callable[[], None] | None = None,
) -> list[_SideTableJob]:
    """找出由线画成格子的表（至少两行两列、两段要翻的字），每张表连同空格、不用翻的格一起收齐。

    从有译文的格出发，往四边探相邻的格（共一条边）；表里每段字都要落在某一格里、不斜、不属于大段说明，
    否则这张表不并排画。合成一组的几段字只留第一段（整组译文）。
    """
    from core.cad_layout_core import TableText

    def key(cell: ClosedCellBounds) -> tuple[float, float, float, float]:
        return (round(cell.x_min, 6), round(cell.x_max, 6), round(cell.y_min, 6), round(cell.y_max, 6))

    seeds: dict[tuple[str, str], dict[tuple[float, ...], tuple[ClosedCellBounds, float]]] = {}
    for idx_seed, (hid, (unit, translation)) in enumerate(changed.items()):
        if check_stop is not None and idx_seed % 256 == 0:
            check_stop()
        if hid in stats.handled_head_ids or hid in skip or hid not in head_ranges or hid not in entity_info_by_head:
            continue
        if unit.entity_type not in {"TEXT", "MTEXT"} or not str(translation).strip():
            continue
        ent, geom = entity_info_by_head[hid]
        if ent.container[0] == "BLOCK" and ent.container[1] in table_blocks:
            continue
        if abs((geom.rotation_deg + 180.0) % 360.0 - 180.0) > 1e-3 or geom.height <= 1e-6:
            continue
        cell = find_cell(ent.container, geom)
        if cell is None or not _cell_like(cell, ent.container, geom.height, container_extents):
            continue
        seeds.setdefault(ent.container, {})[key(cell)] = (cell, geom.height)

    jobs: list[_SideTableJob] = []
    for container, found in seeds.items():
        unvisited = dict(found)
        while unvisited:
            if check_stop is not None:
                check_stop()
            first_key, (first, h) = next(iter(unvisited.items()))
            component = {first_key: first}
            queue = [first]
            while queue and len(component) <= max_cells:
                cell = queue.pop()
                e = 0.1 * h
                for x, y, edge in (
                    (cell.x_max + e, cell.y_mid, "right"), (cell.x_min - e, cell.y_mid, "left"),
                    (cell.x_mid, cell.y_max + e, "top"), (cell.x_mid, cell.y_min - e, "bottom"),
                ):
                    near = find_cell(container, OrientedBox(x, y, 0.01 * h, 0.01 * h, 0.0))
                    if near is None or key(near) in component or not _cell_like(near, container, h, container_extents):
                        continue
                    if edge in {"right", "left"}:
                        shared = min(near.y_max, cell.y_max) - max(near.y_min, cell.y_min)
                        touch = abs((near.x_min - cell.x_max) if edge == "right" else (cell.x_min - near.x_max))
                        ok = shared > 0.3 * min(near.height, cell.height)
                    else:
                        shared = min(near.x_max, cell.x_max) - max(near.x_min, cell.x_min)
                        touch = abs((near.y_min - cell.y_max) if edge == "top" else (cell.y_min - near.y_max))
                        ok = shared > 0.3 * min(near.width, cell.width)
                    if ok and touch <= 0.2 * h:
                        component[key(near)] = near
                        queue.append(near)
            for k in component:
                unvisited.pop(k, None)
            if len(component) > max_cells:
                continue
            comp_cells = list(component.values())
            if text_index is not None:
                c_left = min(c.x_min for c in comp_cells)
                c_right = max(c.x_max for c in comp_cells)
                c_bottom = min(c.y_min for c in comp_cells)
                c_top = max(c.y_max for c in comp_cells)
                nearby_obbs: Sequence[tuple[int, DxfTextGeometry]] = text_index(container).query_world_aabb(
                    c_left, c_bottom, c_right, c_top,
                )
            else:
                nearby_obbs = obbs_by_container.get(container, ())
            job = _side_table_job(
                container, comp_cells, changed=changed, stats=stats, skip=skip, group_tails=group_tails,
                head_ranges=head_ranges, obbs=nearby_obbs, text_style=text_style,
                table_text=TableText, target_lang=target_lang,
            )
            if job is not None:
                jobs.append(job)
    return jobs


def _side_table_job(
    container: tuple[str, str],
    cells: list[ClosedCellBounds],
    *,
    changed: Mapping[int, tuple[Any, str]],
    stats: Any,
    skip: Collection[int],
    group_tails: Collection[int],
    head_ranges: Mapping[int, tuple[int, int]],
    obbs: Sequence[tuple[int, DxfTextGeometry]],
    text_style: Callable[[str, str], tuple[str, float, str]],
    table_text: Any,
    target_lang: str = "",
) -> _SideTableJob | None:
    rows = {round(c.y_mid, 6) for c in cells}
    cols = {round(c.x_mid, 6) for c in cells}
    if len(rows) < 2 or len(cols) < 2:
        return None
    left, right = min(c.x_min for c in cells), max(c.x_max for c in cells)
    bottom, top = min(c.y_min for c in cells), max(c.y_max for c in cells)
    texts: list[Any] = []
    styles: list[str] = []
    hids: list[int] = []
    copied_keys: set[str] = set()
    orig_clean_by_key: dict[str, str] = {}
    layer = ""
    for hid, geom in obbs:
        cx, cy = geom.obb.cx, geom.obb.cy
        if not (left < cx < right and bottom < cy < top):
            continue
        if hid in group_tails:
            continue
        if hid in skip or hid in stats.handled_head_ids:
            return None
        if abs((geom.rotation_deg + 180.0) % 360.0 - 180.0) > 1e-3:
            return None
        inside = [i for i, c in enumerate(cells) if c.x_min < cx < c.x_max and c.y_min < cy < c.y_max]
        if not inside:
            return None
        translation = str(changed[hid][1]).strip() if hid in changed else ""
        if translation:
            if hid not in head_ranges:
                return None
            text = translation
            hids.append(hid)
            layer = layer or geom.layer
            style, wf, font_class = text_style(text, geom.style)
        else:
            # 未翻译格（编号、钢筋符号 %%13212@150、直径 %%c22 等）：保留 CAD 控制码与原字体样式，
            # 避免 geom.clean_text 把 %%132 替换成字母 x 或换用不含 SHX 符号的译文字体。
            text = _preserve_cad_codes_text(geom.text).strip() or geom.clean_text.strip()
            if not text:
                continue
            style, wf, font_class = geom.style, geom.width_factor, geom.font_class
            copied_keys.add(str(hid))
        orig_clean_by_key[str(hid)] = geom.clean_text.strip()
        halign = (
            {1: 1, 4: 1, 2: 2}.get(geom.halign, 0) if geom.entity_type != "MTEXT"
            else {2: 1, 5: 1, 8: 1, 3: 2, 6: 2, 9: 2}.get(geom.attachment_point, 0)
        )
        if halign == 0 and geom.line_count <= 1:
            # 施工图常见 72=0（左对齐）但人工摆在格中央的标题/行号/数值列：按几何居中识别，避免并排表全部贴左。
            cell = cells[inside[0]]
            left_gap = geom.local_left - cell.x_min
            right_gap = cell.x_max - geom.local_right
            if (
                abs(cx - cell.x_mid) <= 0.15 * cell.width
                and left_gap >= 0.35 * max(right_gap, 0.0)
                and (left_gap > 0.3 * geom.height or geom.obb.width >= 0.6 * cell.width)
            ):
                halign = 1
        texts.append(table_text(str(hid), inside[0], text, geom.height, wf, font_class, halign, cy, cx))
        styles.append(style)
    if len(hids) < 2:
        return None
    # 原图本身已经是双语的表（zh→fr 图签「项目负责人 / P. MANAGER」、fr→zh 表头「基础编号 / Numéro」）：
    # 旁边再画一张只会把整张已双语表重复抄一遍并把已有译文和新译文挤在一格。不画并排表，退回格内/局部排。
    translated_keys = {str(hid) for hid in hids}
    translated_cells = {t.cell for t in texts if t.key in translated_keys}
    table_has_non_latin = any(
        has_cjk(raw_clean) or bool(NON_LATIN_SCRIPT_RE.search(raw_clean))
        for raw_clean in orig_clean_by_key.values()
    )
    for t in texts:
        t_clean = orig_clean_by_key.get(t.key)
        if t_clean is None:
            t_clean = str(t.text)
        if (
            t.cell in translated_cells
            and t.key not in translated_keys
            and _is_already_target_text(t_clean, target_lang, table_has_non_latin=table_has_non_latin)
        ):
            return None
    by_cell_texts: dict[int, list[Any]] = {}
    for t in texts:
        by_cell_texts.setdefault(t.cell, []).append(t)
    bilingual_cells = 0
    for members in by_cell_texts.values():
        has_target = False
        has_other = False
        for m in members:
            clean = orig_clean_by_key.get(m.key)
            if clean is None:
                clean = str(m.text)
            if m.key in translated_keys:
                has_other = True
            else:
                if _is_already_target_text(clean, target_lang, table_has_non_latin=table_has_non_latin):
                    has_target = True
                elif _is_other_natural_language(clean, target_lang):
                    has_other = True
                elif "\n" in clean:
                    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
                    if any(_is_already_target_text(ln, target_lang, table_has_non_latin=table_has_non_latin) for ln in lines):
                        has_target = True
                    if any(_is_other_natural_language(ln, target_lang) for ln in lines):
                        has_other = True
        if has_target and has_other:
            bilingual_cells += 1
            if bilingual_cells >= 2:
                return None
    heights = sorted(t.char_height for t in texts)
    return _SideTableJob(
        container=container,
        cells=tuple(cells),
        texts=tuple(texts),
        styles=tuple(styles),
        hids=tuple(hids),
        anchor=max(hids, key=lambda hid: head_ranges[hid][0]),
        layer=layer,
        box=OrientedBox((left + right) / 2, (bottom + top) / 2, right - left, top - bottom, 0.0),
        height=heights[len(heights) // 2],
        copied_keys=frozenset(copied_keys),
    )


@dataclass(frozen=True)
class _CellStackJob:
    """一格的格内排法（原文同比缩小、译文排进同一格）：格里的原文实体、要标成已排的译文实体。"""

    container: tuple[str, str]
    cell: ClosedCellBounds
    plan: Any
    members: tuple[int, ...]
    hids: tuple[int, ...]
    layer: str
    styles: Mapping[str, str]
    width_factors: Mapping[str, float]
    translation_wfs: Mapping[str, float]
    sources: tuple[str, ...]


def _find_cell_stacks(
    changed: Mapping[int, tuple[Any, str]],
    *,
    stats: Any,
    skip: Collection[int],
    group_tails: Collection[int],
    group_obbs: Mapping[int, OrientedBox],
    head_ranges: Mapping[int, tuple[int, int]],
    entity_info_by_head: Mapping[int, tuple[Any, DxfTextGeometry]],
    obbs_by_container: Mapping[tuple[str, str], Sequence[tuple[int, DxfTextGeometry]]],
    find_cell: Callable[[tuple[str, str], Any], ClosedCellBounds | None],
    container_extents: Mapping[tuple[str, str], float],
    table_blocks: Collection[str],
    text_style: Callable[[str, str], tuple[str, float, str]],
    params: Any,
    text_index: Callable[[tuple[str, str]], _TextCenterIndex] | None = None,
    check_stop: Callable[[], None] | None = None,
) -> list[_CellStackJob]:
    """表格格内优先（maple 2026-12-14）：有译文的每一格，试着把译文排进同一格，格里原文一起同比缩小让位。

    格里每段字都要是不斜的单行 TEXT / 属性、不属于大段说明或合成的一组；排不下的格不列。
    """
    from core.cad_layout_core import CellText, plan_cell_stack

    def key(cell: ClosedCellBounds) -> tuple[float, float, float, float]:
        return (round(cell.x_min, 6), round(cell.x_max, 6), round(cell.y_min, 6), round(cell.y_max, 6))

    def straight(geom: DxfTextGeometry) -> bool:
        return abs((geom.rotation_deg + 180.0) % 360.0 - 180.0) <= 1e-3

    seen: set[tuple[tuple[str, str], tuple[float, ...]]] = set()
    jobs: list[_CellStackJob] = []
    for idx_stack, (hid, (unit, translation)) in enumerate(changed.items()):
        if check_stop is not None and idx_stack % 256 == 0:
            check_stop()
        if hid in stats.handled_head_ids or hid in skip or hid not in head_ranges or hid not in entity_info_by_head:
            continue
        if unit.entity_type not in {"TEXT", "ATTRIB"} or not str(translation).strip():
            continue
        ent, geom = entity_info_by_head[hid]
        if ent.container[0] == "BLOCK" and ent.container[1] in table_blocks:
            continue
        if not straight(geom) or geom.height <= 1e-6:
            continue
        cell = find_cell(ent.container, geom)
        if cell is None or not _cell_like(cell, ent.container, geom.height, container_extents):
            continue
        cell_key = (ent.container, key(cell))
        if cell_key in seen:
            continue
        seen.add(cell_key)
        tol = 0.05 * geom.height
        pool = (
            text_index(ent.container).query_world_aabb(cell.x_min, cell.y_min, cell.x_max, cell.y_max)
            if text_index is not None
            else obbs_by_container.get(ent.container, ())
        )
        members: list[tuple[int, DxfTextGeometry]] = [
            (other, g) for other, g in pool
            if cell.x_min + tol < g.obb.cx < cell.x_max - tol and cell.y_min + tol < g.obb.cy < cell.y_max - tol
        ]
        ok = bool(members)
        texts = []
        styles: dict[str, str] = {}
        width_factors: dict[str, float] = {}
        translation_wfs: dict[str, float] = {}
        hids: list[int] = []
        layer = ""
        for other, g in members:
            if (other in skip or other in stats.handled_head_ids or other in group_tails or other in group_obbs
                    or other not in head_ranges or g.entity_type not in {"TEXT", "ATTRIB"} or g.line_count > 1
                    or not straight(g) or g.height <= 1e-6 or not g.clean_text.strip()):
                ok = False
                break
            text = ""
            if other in changed:
                if changed[other][0].entity_type not in {"TEXT", "ATTRIB"}:
                    ok = False
                    break
                text = str(changed[other][1]).strip()
            style, wf, font_class = text_style(text, g.style) if text else (g.style, g.width_factor, "shx")
            if text:
                hids.append(other)
                layer = layer or g.layer
                styles[str(other)] = style
                translation_wfs[str(other)] = wf
            width_factors[str(other)] = g.width_factor
            texts.append(CellText(str(other), g.obb, g.height, g.obb.width, text, wf, font_class))
        if not ok or not hids:
            continue
        plan = plan_cell_stack(cell, texts, params=params)
        if plan is None:
            continue
        order = sorted(members, key=lambda row: -row[1].obb.cy)
        jobs.append(_CellStackJob(
            container=ent.container, cell=cell, plan=plan, members=tuple(other for other, _g in members),
            hids=tuple(hids), layer=layer, styles=styles, width_factors=width_factors, translation_wfs=translation_wfs,
            sources=tuple(g.clean_text.strip() for _other, g in order),
        ))
    return jobs


def _cell_like(cell: Any, container: tuple[str, str], height: float, extents: Mapping[tuple[str, str], float]) -> bool:
    """表格格子、小房间这类封闭格（不是整张图框、大片区域）：译文不许出这个格。"""
    if cell.height > 20.0 * height or cell.width > 60.0 * height:
        return False
    area = extents.get(container, 0.0)
    return not (area > 0.0 and cell.width * cell.height > 0.5 * area)


def _apply_layout_core(
    records: list[Any],
    *,
    changed: Mapping[int, tuple[Any, str]],
    stats: V3WritebackStats,
    entity_info_by_head: Mapping[int, tuple[Any, DxfTextGeometry]],
    obbs_by_container: Mapping[tuple[str, str], Sequence[tuple[int, DxfTextGeometry]]],
    group_obbs: Mapping[int, OrientedBox],
    placed_obbs: dict[tuple[str, str], list[OrientedBox]],
    line_segments: Mapping[tuple[str, str], Sequence[Segment2D]],
    solid_segments: Mapping[tuple[str, str], Sequence[Segment2D]],
    table_blocks: Collection[str],
    find_cell: Callable[[tuple[str, str], DxfTextGeometry], ClosedCellBounds | None],
    sole_occupant: Callable[[ClosedCellBounds, tuple[str, str], int, DxfTextGeometry], bool],
    container_extents: Mapping[tuple[str, str], float],
    display_mode: str,
    mtext_columns_fn: Callable[[Sequence[Any]], Any],
    ensure_layer: Callable[[str], str],
    handles: HandleAllocator,
    can_mark: bool,
    encode_text: Callable[[str, bool], str],
    run_font: str | None,
    style_name: str | None,
    font: tuple[str, str] | None,
    cjk_fonts: Collection[tuple[str, str] | None],
    style_fonts: Mapping[str, str],
    note_blocks: Sequence[_CoreNoteBlock],
    group_tails: Collection[int],
    tick: Callable[[str, int, int], None],
    check_stop: Callable[[], None] | None,
    text_index: Callable[[tuple[str, str]], _TextCenterIndex] | None = None,
    target_lang: str = "",
) -> None:
    """CAD 排版第 3、4 步：标签、表格格、引线标注、大段说明交给 :mod:`core.cad_layout_core` 排，再写回。"""
    from core.cad_layout_core import (
        LayoutCore,
        LayoutItem,
        LayoutParams,
        find_shoulder,
        plan_side_table,
        side_table_candidate_boxes,
    )
    from core.cad_text_merge import _leader_segments

    if check_stop is not None:
        check_stop()
    params = LayoutParams(side="above" if display_mode == "translation_first" else "below")
    head_ranges = _entity_head_to_range(records)
    leaders = _leader_segments(records)
    # 每条要排的：(容器, 方向) → [(排版条目, 落位的实体, 这条盖住的实体, 原文, 译文, 原图层, 原样式, 原宽度系数)]
    groups: dict[tuple[tuple[str, str], float], list[_CoreJob]] = {}
    frame_caches: dict[tuple[str, str], _SheetFrameCache] = {}
    shoulder_indices: dict[tuple[str, str], _SegmentBoxIndex] = {}
    side_seg_indices: dict[tuple[str, str], _SegmentBoxIndex] = {}
    container_core_indices: dict[tuple[str, str], _SpatialGridIndex] = {}

    def container_cell_size(container: tuple[str, str]) -> float:
        geoms = [g for _hid, g in obbs_by_container.get(container, ())]
        heights = sorted(
            min(g.obb.width, g.obb.height)
            for g in geoms
            if math.isfinite(g.obb.width) and math.isfinite(g.obb.height) and g.obb.width > 0 and g.obb.height > 0
        ) or sorted(
            g.obb.height for g in geoms if math.isfinite(g.obb.height) and g.obb.height > 0
        ) or [1.0]
        return _safe_cell_size(heights[len(heights) // 2] * 4.0)

    def get_shoulder_index(container: tuple[str, str]) -> _SegmentBoxIndex:
        idx = shoulder_indices.get(container)
        if idx is None:
            segs = [*solid_segments.get(container, ()), *leaders.get(container, ())]
            idx = _SegmentBoxIndex(segs, container_cell_size(container), check_stop=check_stop)
            shoulder_indices[container] = idx
        return idx

    def get_side_seg_index(container: tuple[str, str]) -> _SegmentBoxIndex:
        idx = side_seg_indices.get(container)
        if idx is None:
            segs = [*line_segments.get(container, ()), *leaders.get(container, ())]
            idx = _SegmentBoxIndex(segs, container_cell_size(container), check_stop=check_stop)
            side_seg_indices[container] = idx
        return idx

    def get_container_core_index(container: tuple[str, str]) -> _SpatialGridIndex:
        idx = container_core_indices.get(container)
        if idx is None:
            texts = [geom.obb for _hid, geom in obbs_by_container.get(container, ())]
            all_texts = [*texts, *placed_obbs.get(container, ())]
            heights = sorted(
                min(box.width, box.height)
                for box in all_texts
                if math.isfinite(box.width) and math.isfinite(box.height) and box.width > 0 and box.height > 0
            ) or sorted(
                box.height for box in all_texts if math.isfinite(box.height) and box.height > 0
            ) or [1.0]
            idx = _SpatialGridIndex(
                _safe_cell_size(heights[len(heights) // 2] * 4.0),
                (),
                line_segments.get(container, ()),
                all_texts,
                check_stop=check_stop,
            )
            container_core_indices[container] = idx
        return idx

    def frame_of(container: tuple[str, str], box: OrientedBox, height: float):
        if abs((box.rotation_deg + 180.0) % 360.0 - 180.0) > 1e-3:
            return None
        cache = frame_caches.get(container)
        if cache is None:
            cache = _SheetFrameCache(solid_segments.get(container, ()), obbs_by_container.get(container, ()))
            frame_caches[container] = cache
        left, right, bottom, top = box.local_bounds()
        return cache.detect((left, right, bottom, top), height)[0]

    def text_style(translation: str, source_style: str) -> tuple[str, float, str]:
        target_cjk = sum(1 for char in translation if "\u3400" <= char <= "\u9fff") >= max(1, len(translation) // 4)
        _size, wf = optical_bilingual_size(1.0, target_is_cjk=target_cjk)
        # 按写回时真正用的样式估字宽（译文样式多半是 romans 这类细体，比原文的字宽）。
        style = _pick_v3_text_style(translation, source_style, style_name=style_name, font=font, cjk_fonts=cjk_fonts)
        return style, wf, _infer_font_class(translation, style_fonts.get(style.upper()))

    in_note_blocks = {hid for blk in note_blocks for hid in blk.hids}

    # 表格格内优先（maple 2026-12-14「这种有原始表格的，优先走放在表格里面的，可以缩小原表格的字」）：
    # 能排进同一格的（格里原文最多缩到 70%）就排在格里。格里有几段字的（图签「项目负责人 / P. MANAGER」）
    # 直接定下；只有一段字的格要整张表每格都排得下，才不画并排译文表。
    stacks = _find_cell_stacks(
        changed, stats=stats, skip=in_note_blocks, group_tails=group_tails, group_obbs=group_obbs,
        head_ranges=head_ranges, entity_info_by_head=entity_info_by_head, obbs_by_container=obbs_by_container,
        find_cell=find_cell, container_extents=container_extents, table_blocks=table_blocks, text_style=text_style,
        params=params, text_index=text_index, check_stop=check_stop,
    )
    stack_of = {hid: job for job in stacks for hid in job.hids}
    cell_stacks: list[_CellStackJob] = [job for job in stacks if len(job.members) > 1]
    in_cell_stacks = {hid for job in cell_stacks for hid in job.members}

    # 并排译文表（方案第 8 项）：旁边有同样大的空白，整张表在旁边另画一张译文表，格里不再上下排。
    side_tables: list[tuple[_SideTableJob, Any]] = []
    in_side_tables: set[int] = set()
    block_segments: _BlockSegmentIndex | None = None
    for job in _find_side_tables(
        changed, stats=stats, skip=in_note_blocks | in_cell_stacks, group_tails=group_tails, head_ranges=head_ranges,
        entity_info_by_head=entity_info_by_head, obbs_by_container=obbs_by_container, find_cell=find_cell,
        container_extents=container_extents, table_blocks=table_blocks, text_style=text_style,
        target_lang=target_lang, text_index=text_index, check_stop=check_stop,
    ):
        if check_stop is not None:
            check_stop()
        if all(hid in stack_of for hid in job.hids):
            for hid in job.hids:
                if stack_of[hid] not in cell_stacks:
                    cell_stacks.append(stack_of[hid])
                    in_cell_stacks.update(stack_of[hid].members)
            continue
        container = job.container
        sides = ("left", "right") if display_mode == "translation_first" else ("right", "left")
        if block_segments is None:
            block_segments = _BlockSegmentIndex(records)
        extra_segments = block_segments.segments_in(
            container,
            side_table_candidate_boxes(job.cells, job.height, sides=sides, params=params),
        )
        side_seg_idx = get_side_seg_index(container)
        plan = plan_side_table(
            job.cells, job.texts,
            text_boxes=(),
            segments=(),
            frame=frame_of(container, job.box, job.height),
            sides=sides,
            params=params,
            text_index=get_container_core_index(container),
            segment_query=lambda box, s_idx=side_seg_idx, extra=extra_segments: [*s_idx.query(*box), *extra],
        )
        if plan is None:
            continue
        side_tables.append((job, plan))
        in_side_tables.update(job.hids)
        placed_obbs.setdefault(container, []).append(plan.box)
        if container in container_core_indices:
            container_core_indices[container].add_text_box(plan.box)
    in_note_blocks |= in_side_tables | in_cell_stacks
    for job in cell_stacks:
        placed_obbs.setdefault(job.container, []).extend(job.plan.boxes)
        if job.container in container_core_indices:
            for box in job.plan.boxes:
                container_core_indices[job.container].add_text_box(box)
    rot_trig_cache: dict[float, tuple[float, float]] = {}
    for item_no, (hid, (unit, translation)) in enumerate(changed.items()):
        if check_stop is not None and item_no % 128 == 0:
            check_stop()
        if hid in stats.handled_head_ids or hid in in_note_blocks:
            continue
        if hid not in head_ranges or hid not in entity_info_by_head:
            continue
        if unit.entity_type not in {"TEXT", "MTEXT", "ATTRIB"} or not str(translation).strip():
            continue
        start, end = head_ranges[hid]
        ent, geom = entity_info_by_head[hid]
        if (
            unit.entity_type == "MTEXT"
            and display_mode == "source_first"
            and is_placeable_column_mtext(
                mtext_columns_fn(records[start + 1:end]),
                container_kind=ent.container[0],
                rotation_deg=geom.rotation_deg,
                attachment_point=geom.attachment_point,
            )
        ):
            continue
        if ent.container[0] == "BLOCK" and ent.container[1] in table_blocks:
            continue
        h = geom.height
        if h <= 1e-6:
            continue
        rotation = round(geom.rotation_deg % 360.0, 3)
        source = group_obbs.get(hid, geom.obb)
        left, right, bottom, _top = OrientedBox(source.cx, source.cy, source.width, source.height, rotation).local_bounds()
        # 三行以上的多行文字是大段说明：整块对整块排（第 4 步）。
        note = geom.entity_type == "MTEXT" and geom.line_count >= 3
        cell = None if note else find_cell(ent.container, geom)
        sole = False
        if cell is not None:
            sole = hid not in group_obbs and sole_occupant(cell, ent.container, hid, geom)
            if not sole and not _cell_like(cell, ent.container, h, container_extents):
                cell = None
        shoulder = None
        if cell is None and not note:
            # 肩线必落入原文正下方 [left, right] × [bottom - 0.65h, bottom + 0.20h]，用世界空间索引只查附近线段。
            band_aabb = _local_rect_world_aabb(left, right, bottom - 0.65 * h, bottom + 0.20 * h, rotation)
            nearby = get_shoulder_index(ent.container).query(*band_aabb)
            if nearby:
                if abs(rotation % 360.0) < 1e-9:
                    local = nearby
                else:
                    trig = rot_trig_cache.get(rotation)
                    if trig is None:
                        rad = math.radians(rotation)
                        trig = (math.cos(rad), math.sin(rad))
                        rot_trig_cache[rotation] = trig
                    cos_r, sin_r = trig
                    local = [
                        (x1 * cos_r + y1 * sin_r, -x1 * sin_r + y1 * cos_r,
                         x2 * cos_r + y2 * sin_r, -x2 * sin_r + y2 * cos_r)
                        for x1, y1, x2, y2 in nearby
                    ]
                shoulder = find_shoulder(left, right, bottom, h, local)
        style, wf, font_class = text_style(str(translation), geom.style)
        item = LayoutItem(
            key=str(hid),
            translation=str(translation).strip(),
            source=source,
            char_height=h,
            width_factor=wf,
            font_class=font_class,
            halign={1: 1, 4: 1, 2: 2}.get(geom.halign, 0) if geom.entity_type != "MTEXT"
            else {2: 1, 5: 1, 8: 1, 3: 2, 6: 2, 9: 2}.get(geom.attachment_point, 0),
            cell=cell,
            sole=sole,
            movable=unit.entity_type in {"TEXT", "ATTRIB"} and hid not in group_obbs,
            shoulder=shoulder,
            source_width=right - left,
            note=note,
            frame=frame_of(ent.container, source, h) if note else None,
        )
        groups.setdefault((ent.container, rotation), []).append(
            _CoreJob(item, hid, (hid,), unit.plain_text, str(translation), geom.layer, geom.style, geom.width_factor),
        )

    for blk in note_blocks:
        if check_stop is not None:
            check_stop()
        if not blk.translation.strip() or not any(hid in head_ranges for hid in blk.hids):
            continue
        anchor = max((hid for hid in blk.hids if hid in head_ranges), key=lambda hid: head_ranges[hid][0])
        style, wf, font_class = text_style(blk.translation, blk.style)
        item = LayoutItem(
            key=f"note:{anchor}", translation=blk.translation.strip(), source=blk.box, char_height=blk.height,
            width_factor=wf, font_class=font_class, source_width=blk.box.width, note=True, frame=blk.frame,
        )
        groups.setdefault((blk.container, 0.0), []).append(
            _CoreJob(item, anchor, blk.hids, blk.source, blk.translation, blk.layer, blk.style, 1.0),
        )

    total = sum(len(items) for items in groups.values())
    done = 0
    if total:
        tick(V3_STEP_CALLOUTS, 0, total)
    plans: list[tuple[_CoreJob, Any]] = []
    for (container, rotation), jobs in groups.items():
        if check_stop is not None:
            check_stop()
        shared_index = get_container_core_index(container)
        core = LayoutCore(
            rotation, (), (), params, check_stop=check_stop, index=shared_index,
        )
        by_key = {job.item.key: job for job in jobs}
        done_before = done
        placements = core.place(
            [job.item for job in jobs],
            progress=lambda group_done, _group_total, before=done_before: tick(
                V3_STEP_CALLOUTS, before + group_done, total,
            ),
        )
        done = done_before + len(jobs)
        for placement in placements:
            plans.append((by_key[placement.key], placement))
            placed_obbs.setdefault(container, []).append(placement.box)

    for job, plan in side_tables:
        if check_stop is not None:
            check_stop()
        layer = ensure_layer(job.layer)  # 可能往图层表里加一条，先加再找位置
        span = _entity_head_to_range(records).get(job.anchor)
        if span is None:
            continue
        start, end = span
        owner_handle, paperspace = _entity_owner_and_space(records[start + 1:end])
        emitted: list[Any] = []
        for x1, y1, x2, y2 in plan.lines:
            emitted += build_line_records(
                x1, y1, x2, y2, layer, handle=handles.next(), owner_handle=owner_handle, paperspace=paperspace,
                xdata_kind=MARK_ADDED if can_mark else None, template=records[start],
            )
        styles = {text.key: style for text, style in zip(job.texts, job.styles)}
        width_factors = {t.key: t.width_factor for t in job.texts}
        for placed in plan.texts:
            text = "\n".join(placed.lines)
            is_copied = placed.key in job.copied_keys
            emitted += build_bilingual_mtext_records(
                _encode_mtext_content(text, encode_text=encode_text, run_font=None if is_copied else run_font),
                x=placed.anchor[0], y=placed.anchor[1], height=placed.height, layer=layer,
                handle=handles.next(), owner_handle=owner_handle,
                style=styles[placed.key], attachment_point=placed.attachment, ref_width=0.0,
                width_factor=width_factors[placed.key], paperspace=paperspace,
                xdata_kind=MARK_ADDED if can_mark else None, template=records[start],
            )
        insert_at = _entity_insert_after(records, start, end)
        records[insert_at:insert_at] = emitted
        stats.handled_head_ids.update(job.hids)
        stats.bilingual_added += len(plan.texts)  # 照抄的编号、型号也是新加的字
        stats.closed_cells_placed += len(job.hids)

    for job in cell_stacks:
        if check_stop is not None:
            check_stop()
        for key, move in job.plan.moves:
            span = _entity_head_to_range(records).get(int(key))
            if span is None:
                continue
            _update_entity_in_place_v3(
                records, span[0], span[1],
                world_x=move.x, world_y=move.y, height=move.height, width_factor=job.width_factors[key],
                halign=move.halign, valign=move.valign, new_text=None, style=None, can_mark=can_mark,
            )
        layer = ensure_layer(job.layer)
        for placed in job.plan.texts:
            span = _entity_head_to_range(records).get(int(placed.key))
            if span is None:
                continue
            start, end = span
            owner_handle, paperspace = _entity_owner_and_space(records[start + 1:end])
            text = "\n".join(placed.lines)
            emitted = build_bilingual_mtext_records(
                _encode_mtext_content(text, encode_text=encode_text, run_font=run_font),
                x=placed.anchor[0], y=placed.anchor[1], height=placed.height, layer=layer,
                handle=handles.next(), owner_handle=owner_handle, style=job.styles[placed.key],
                attachment_point=placed.attachment, ref_width=0.0,
                width_factor=job.translation_wfs[placed.key],
                paperspace=paperspace, xdata_kind=MARK_ADDED if can_mark else None, template=records[start],
            )
            insert_at = _entity_insert_after(records, start, end)
            records[insert_at:insert_at] = emitted
            stats.bilingual_added += 1
        stats.handled_head_ids.update(job.hids)
        stats.closed_cells_placed += len(job.hids)
        if job.plan.scale < 1.0 - 1e-9:
            stats.cells_shrunk.append({"source": " / ".join(job.sources), "scale": job.plan.scale})

    # 倒着按记录位置写，前面的下标不受影响。
    order = _entity_head_to_range(records)
    plans.sort(key=lambda row: order.get(row[0].anchor, (0, 0))[0], reverse=True)
    for written_no, (job, placement) in enumerate(plans, 1):
        tick(V3_STEP_CALLOUT_WRITES, written_no, len(plans))
        hid = job.anchor
        span = _entity_head_to_range(records).get(hid)
        if span is None:
            continue
        start, end = span
        move = placement.source_move
        if move is not None:
            _update_entity_in_place_v3(
                records, start, end,
                world_x=move.x, world_y=move.y, height=move.height, width_factor=job.source_width_factor,
                halign=move.halign, valign=move.valign, new_text=None, style=None, can_mark=can_mark,
            )
        layer = ensure_layer(job.layer)
        span = _entity_head_to_range(records).get(hid)
        if span is None:
            continue
        start, end = span
        owner_handle, paperspace = _entity_owner_and_space(records[start + 1:end])
        text = "\n".join(placement.lines)
        emitted = build_bilingual_mtext_records(
            _encode_mtext_content(text, encode_text=encode_text, run_font=run_font),
            x=placement.anchor[0],
            y=placement.anchor[1],
            height=placement.height,
            layer=layer,
            handle=handles.next(),
            owner_handle=owner_handle,
            style=_pick_v3_text_style(text, job.style, style_name=style_name, font=font, cjk_fonts=cjk_fonts),
            rotation_deg=placement.box.rotation_deg,
            attachment_point=placement.attachment,
            ref_width=0.0,
            width_factor=placement.width_factor,
            paperspace=paperspace,
            xdata_kind=MARK_ADDED if can_mark else None,
            template=records[start],
        )
        insert_at = _entity_insert_after(records, start, end)
        records[insert_at:insert_at] = emitted
        stats.handled_head_ids.update(job.hids)
        stats.bilingual_added += 1
        if placement.kind == "cell":
            stats.closed_cells_placed += 1
        elif placement.kind == "note":
            stats.notes_blocks_placed += 1
        else:
            stats.callouts_placed += 1
        if placement.review:
            stats.layout_unresolved.append({
                "source": job.source, "translation": job.translation, "reason": placement.review,
            })


def _apply_v3_bilingual_writeback(
    records: list[Any],
    *,
    check_stop: Callable[[], None] | None,
    progress: Callable[[str, int, int], None] | None,
    units: Sequence[Any],
    candidates: Sequence[Any],
    written: Mapping[str, str],
    unchanged: Collection[str],
    kept_texts: Collection[str],
    handles: HandleAllocator,
    options: Any,
    note_ctx: V3NoteBlockContext,
    style_name: str | None,
    font: tuple[str, str] | None,
    run_font: str | None,
    can_mark: bool,
    encode_text: Callable[[str, bool], str],
    plain_text_fn: Callable[[str], str],
    translated_plain_fn: Callable[[Any, Mapping[str, str]], str],
    cjk_fonts: Collection[tuple[str, str] | None],
    mtext_columns_fn: Callable[[Sequence[Any]], Any],
    layout_groups: Sequence[Any] = (),
) -> V3WritebackStats:
    from core.cad_notes_layout import (
        BlockSpaceContext,
        NotesLayoutConfig,
        normalize_outside_order,
        plan_bilingual_note_blocks,
    )

    def tick(step: str, done: int, total: int) -> None:
        if check_stop is not None:
            check_stop()
        if progress is not None:
            progress(step, done, total)

    stats = V3WritebackStats()
    dxf_version = _read_dxf_version(records)
    existing_layers = _existing_layer_names(records)
    ensured_layers: set[str] = set()
    style_fonts = _style_fonts(records)
    table_blocks = _table_block_names(records)
    dim_segments_map, dashed_segments_map = _collect_non_solid_and_dim_segments(records)
    solid_segments = note_ctx.solid_segments
    curve_segments = note_ctx.curve_segments

    def ensure_layer_lazy(source_layer: str, *, mode: str = "mirror") -> str:
        target = sanitize_companion_layer_name(
            source_layer,
            existing_layers=existing_layers,
            dxf_version=dxf_version,
            mode=mode,
        )
        key = target.upper()
        if key not in ensured_layers:
            if ensure_companion_layer(records, handles, target):
                stats.companion_layers_created.append(target)
            ensured_layers.add(key)
        return target

    # 建立实体头部 id → unit 映射，便于按对象认实体（对表格插入/删除行安全）。
    unit_head_ids: set[int] = set()
    for unit in units:
        if not unit.record_indices:
            continue
        idx = unit.record_indices[0]
        while idx > 0 and records[idx].code != 0:
            idx -= 1
        unit_head_ids.add(id(records[idx]))

    candidate_by_head: dict[int, Any] = {}
    changed_candidates: dict[int, tuple[Any, str]] = {}
    for unit in candidates:
        if not unit.record_indices:
            continue
        idx = unit.record_indices[0]
        while idx > 0 and records[idx].code != 0:
            idx -= 1
        hid = id(records[idx])
        candidate_by_head[hid] = unit
        has_change = any(run.text in written for run in unit.runs) or (not unit.runs and unit.plain_text in written)
        if has_change:
            changed_candidates[hid] = (unit, translated_plain_fn(unit, written))

    # 预先采集所有文字实体的精确几何（OBB + 容器），供三层共享。
    layout_core_on = is_enabled(CAD_LAYOUT_CORE)
    all_entities = _collect_entities(records, plain_text_fn)
    entity_info_by_head: dict[int, tuple[Any, DxfTextGeometry]] = {}
    obbs_by_container: dict[tuple[str, str], list[tuple[int, DxfTextGeometry]]] = {}
    for ent in all_entities:
        hid = id(records[ent.start])
        geom = resolve_dxf_text_geometry(
            records[ent.start:ent.end],
            style_fonts=style_fonts,
            use_column_extents=layout_core_on,
        )
        entity_info_by_head[hid] = (ent, geom)
        obbs_by_container.setdefault(ent.container, []).append((hid, geom))

    group_obbs = _layout_group_obbs(layout_groups, entity_info_by_head, options.display_mode)

    tier12_placed_obbs: dict[tuple[str, str], list[OrientedBox]] = {}
    tier2_cell_segments: dict[tuple[str, str], list[Segment2D]] = {}

    # ── Tier 1：大段设计说明块（core/cad_notes_layout.py） ────────────────────
    active_blocks: list[Any] = []
    block_clause_tr: dict[str, dict[int, str]] = {}
    block_title_tr: dict[str, str] = {}
    block_contexts: dict[str, BlockSpaceContext] = {}

    seen_block_ids: set[str] = set()
    for blk in note_ctx.blocks:
        if layout_core_on:
            if blk.block_id in seen_block_ids:
                seq = len(seen_block_ids) + 1
                while f"N{seq}" in seen_block_ids:
                    seq += 1
                blk = _dc_replace(blk, block_id=f"N{seq}")
            seen_block_ids.add(blk.block_id)
        clause_map: dict[int, str] = {}
        for clause in blk.clauses:
            src_key = clause.kv_key if clause.is_kv_dotted and clause.kv_key else clause.source_text
            tr_val = written.get(src_key, "")
            if not tr_val and clause.entity_ids:
                # 兜底：若测试桩或逐行译文仅按原始单行提供，按续行顺序拼接。
                line_trs: list[str] = []
                for eid in clause.entity_ids:
                    hid = note_ctx.entity_no_to_head_id.get(eid)
                    if hid is not None and hid in changed_candidates:
                        line_trs.append(changed_candidates[hid][1])
                if line_trs:
                    tr_val = " ".join(line_trs)
            if tr_val:
                clause_map[clause.index] = _number_first(clause.marker, clause.clause_number, tr_val)
        title_tr = written.get(blk.title_text, "") if blk.title_text else ""
        if not clause_map and not title_tr:
            continue

        active_blocks.append(blk)
        block_clause_tr[blk.block_id] = clause_map
        if title_tr:
            block_title_tr[blk.block_id] = title_tr

        blk_head_ids = {
            note_ctx.entity_no_to_head_id[eid]
            for eid in blk.entity_ids
            if eid in note_ctx.entity_no_to_head_id
        }
        container = blk.container
        c_obbs = obbs_by_container.get(container, [])
        all_boxes = [
            (g.obb.aabb()[0], g.obb.aabb()[2], g.obb.aabb()[1], g.obb.aabb()[3])
            for _hid, g in c_obbs
        ]
        obs_boxes = tuple(
            (g.obb.aabb()[0], g.obb.aabb()[2], g.obb.aabb()[1], g.obb.aabb()[3])
            for hid, g in c_obbs
            if hid not in blk_head_ids
        )
        c_segs = solid_segments.get(container, ())
        sheet_inner, sheet_outer = _detect_sheet_frame(blk.bbox, c_segs, all_boxes, blk.dominant_height)
        obs_segs = tuple(
            seg
            for seg in c_segs
            if sheet_inner is None or not _is_border_segment(seg, sheet_inner)
        )
        block_contexts[blk.block_id] = BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            obstacle_boxes=obs_boxes,
            obstacle_segments=obs_segs,
            global_occupied_boxes=tuple(all_boxes),
        )

    core_note_blocks: list[_CoreNoteBlock] = []
    if active_blocks and is_enabled(CAD_LAYOUT_CORE):
        # CAD 排版第 4 步：不斜的说明块交给新排版核心，原文一字不动，译文整块放右侧并排或下方。
        kept_blocks = []
        for blk in active_blocks:
            if abs((blk.rotation + 180.0) % 360.0 - 180.0) > 1e-3:
                kept_blocks.append(blk)
                continue
            hids = tuple(dict.fromkeys(
                note_ctx.entity_no_to_head_id[eid] for eid in blk.entity_ids if eid in note_ctx.entity_no_to_head_id
            ))
            if not hids:
                kept_blocks.append(blk)
                continue
            clauses = block_clause_tr.get(blk.block_id, {})
            parts = [block_title_tr[blk.block_id]] if blk.block_id in block_title_tr else []
            parts += [clauses[index] for index in sorted(clauses)]
            source_parts = [blk.title_text] if blk.title_text else []
            source_parts += [clause.source_text for clause in blk.clauses]
            bl, br, bb, bt = blk.bbox
            core_note_blocks.append(_CoreNoteBlock(
                hids=hids,
                source="\n".join(source_parts),
                translation="\n".join(parts),
                box=OrientedBox((bl + br) / 2, (bb + bt) / 2, br - bl, bt - bb, 0.0),
                height=blk.dominant_height,
                frame=block_contexts[blk.block_id].sheet_inner_rect,
                layer=blk.layer,
                style=blk.style,
                container=blk.container,
            ))
        active_blocks = kept_blocks

    if active_blocks:
        notes_mode = normalize_notes_layout_mode(getattr(options, "notes_layout_mode", "auto"))
        display_mode_notes = "translation_first" if options.display_mode == "translation_first" else "source_first"
        notes_cfg = NotesLayoutConfig(
            mode=notes_mode,  # type: ignore[arg-type]
            display_mode=display_mode_notes,  # type: ignore[arg-type]
            outside_order=normalize_outside_order(getattr(options, "outside_order", None)),
        )
        notes_result = plan_bilingual_note_blocks(
            active_blocks,
            contexts=block_contexts,
            translations=block_clause_tr,
            title_translations=block_title_tr,
            config=notes_cfg,
        )
        stats.notes_blocks_placed = notes_result.summary.total_blocks
        stats.notes_banner_zh = notes_result.summary.banner_message_zh

        block_by_id = {blk.block_id: blk for blk in active_blocks}
        for plan_no, plan in enumerate(notes_result.plans):
            tick(V3_STEP_NOTES, plan_no, len(notes_result.plans))
            blk = block_by_id[plan.block_id]
            blk_head_ids = [
                note_ctx.entity_no_to_head_id[eid]
                for eid in blk.entity_ids
                if eid in note_ctx.entity_no_to_head_id
            ]
            stats.handled_head_ids.update(blk_head_ids)
            trans_layer = ensure_layer_lazy(blk.layer)
            head_ranges = _entity_head_to_range(records)
            first_span = next((head_ranges[hid] for hid in blk_head_ids if hid in head_ranges), None)
            if first_span is None:
                continue
            template_rec = records[first_span[0]]
            owner_handle, paperspace = _entity_owner_and_space(records[first_span[0] + 1:first_span[1]])

            items_to_emit = list(plan.placed_items)
            if plan.index_tag is not None:
                items_to_emit.append(plan.index_tag)

            if plan.placement == "in_frame" and items_to_emit:
                # 备份被替换的原 TEXT 实体（按当前位置逆序取出，恢复时 100% 原样还回）。
                spans_to_remove = sorted(
                    ((head_ranges[hid], hid) for hid in dict.fromkeys(blk_head_ids) if hid in head_ranges),
                    key=lambda item: item[0][0],
                )
                original_entities = [list(records[s:e]) for (s, e), _hid in spans_to_remove]
                insert_pos = spans_to_remove[0][0][0]
                for (s, e), hid in reversed(spans_to_remove):
                    if hid in unit_head_ids:
                        stats.replaced_source_units += 1
                    del records[s:e]

                # 将被替换的原 TEXT 均匀分摊到新生成的 MTEXT 载荷中（每条 ≤ 2 个原实体，远低于 16KB 限制）。
                buckets: list[list[list[Any]]] = [[] for _ in items_to_emit]
                for idx_orig, orig_ent in enumerate(original_entities):
                    buckets[idx_orig % len(buckets)].append(orig_ent)

                emitted_records: list[Any] = []
                for idx_item, item in enumerate(items_to_emit):
                    is_source_item = item.role in {"title_src", "clause_src"}
                    item_layer = blk.layer if is_source_item else trans_layer
                    item_text = "\n".join(item.lines) if item.lines else item.text
                    encoded = _encode_mtext_content(
                        item_text,
                        encode_text=encode_text,
                        run_font=None if is_source_item else run_font,
                    )
                    item_style = (
                        blk.style
                        if is_source_item
                        else _pick_v3_text_style(
                            item_text, blk.style, style_name=style_name, font=font, cjk_fonts=cjk_fonts
                        )
                    )
                    backup_ents = buckets[idx_item]
                    if can_mark and backup_ents:
                        xdata_kind: str | None = MARK_REPLACED
                        xdata_payload = build_replaced_payload(backup_ents)
                    elif can_mark:
                        xdata_kind = MARK_ADDED
                        xdata_payload = ""
                    else:
                        xdata_kind = None
                        xdata_payload = ""
                    emitted_records.extend(
                        build_bilingual_mtext_records(
                            encoded,
                            x=item.x,
                            y=item.y,
                            height=item.height,
                            layer=item_layer,
                            handle=handles.next(),
                            owner_handle=owner_handle,
                            style=item_style,
                            rotation_deg=item.rotation,
                            attachment_point=1,
                            ref_width=0.0,
                            width_factor=item.width_factor,
                            paperspace=paperspace,
                            xdata_kind=xdata_kind,
                            xdata_payload=xdata_payload,
                            template=template_rec,
                        )
                    )
                    stats.bilingual_added += 1
                    bx0, bx1, by0, by1 = item.bbox
                    tier12_placed_obbs.setdefault(blk.container, []).append(
                        OrientedBox((bx0 + bx1) * 0.5, (by0 + by1) * 0.5, max(0.0, bx1 - bx0), max(0.0, by1 - by0), item.rotation)
                    )
                records[insert_pos:insert_pos] = emitted_records
            else:
                # 图框外副栏（sidecar）：图框内原文 100% 不动，外侧副栏与轻量编号标记均挂 MARK_ADDED。
                last_span = max(
                    (head_ranges[hid] for hid in blk_head_ids if hid in head_ranges),
                    key=lambda span: span[1],
                )
                insert_pos = last_span[1]
                emitted_records = []
                for item in items_to_emit:
                    is_source_item = item.role in {"title_src", "clause_src"}
                    item_layer = trans_layer
                    item_text = "\n".join(item.lines) if item.lines else item.text
                    encoded = _encode_mtext_content(
                        item_text,
                        encode_text=encode_text,
                        run_font=None if is_source_item else run_font,
                    )
                    item_style = (
                        blk.style
                        if is_source_item
                        else _pick_v3_text_style(
                            item_text, blk.style, style_name=style_name, font=font, cjk_fonts=cjk_fonts
                        )
                    )
                    emitted_records.extend(
                        build_bilingual_mtext_records(
                            encoded,
                            x=item.x,
                            y=item.y,
                            height=item.height,
                            layer=item_layer,
                            handle=handles.next(),
                            owner_handle=owner_handle,
                            style=item_style,
                            rotation_deg=item.rotation,
                            attachment_point=1,
                            ref_width=0.0,
                            width_factor=item.width_factor,
                            paperspace=paperspace,
                            xdata_kind=MARK_ADDED if can_mark else None,
                            template=template_rec,
                        )
                    )
                    stats.bilingual_added += 1
                    bx0, bx1, by0, by1 = item.bbox
                    tier12_placed_obbs.setdefault(blk.container, []).append(
                        OrientedBox((bx0 + bx1) * 0.5, (by0 + by1) * 0.5, max(0.0, bx1 - bx0), max(0.0, by1 - by0), item.rotation)
                    )
                records[insert_pos:insert_pos] = emitted_records

    # ── Tier 2：封闭单元格 B3 混合自适应（图签 / 材料表 / 配筋表，绝不改格线） ──
    cell_indices: dict[tuple[tuple[str, str], int], ClosedCellGridIndex] = {}
    segment_directions: dict[tuple[str, str], SegmentDirections] = {}
    container_extents: dict[tuple[str, str], float] = {}
    for container, segs in solid_segments.items():
        if segs:
            xs = [x for s in segs for x in (s[0], s[2])]
            ys = [y for s in segs for y in (s[1], s[3])]
            container_extents[container] = max(0.0, (max(xs) - min(xs)) * (max(ys) - min(ys)))

    def get_cell_index(container: tuple[str, str], rot_deg: float) -> ClosedCellGridIndex | None:
        segs = solid_segments.get(container)
        if not segs:
            return None
        rot_key = round(rot_deg % 360.0) % 360
        key = (container, rot_key)
        if key not in cell_indices:
            # 格子只由该方向上横平竖直的线围成（判横竖容差 1e-6 × 线长），其余线不影响结果。
            if container not in segment_directions:
                segment_directions[container] = SegmentDirections(segs, slope_tolerance=1e-6)
            cell_indices[key] = ClosedCellGridIndex(
                segment_directions[container].axis_aligned(float(rot_key)), float(rot_key),
            )
        return cell_indices[key]

    text_center_indices: dict[tuple[str, str], _TextCenterIndex] = {}

    def get_text_center_index(container: tuple[str, str]) -> _TextCenterIndex:
        idx = text_center_indices.get(container)
        if idx is None:
            items = obbs_by_container.get(container, ())
            heights = sorted(g.height for _hid, g in items if g.height > 0) or [1.0]
            idx = _TextCenterIndex(items, max(heights[len(heights) // 2] * 4.0, 1e-3))
            text_center_indices[container] = idx
        return idx

    def is_single_occupant_closed_cell(
        cell: ClosedCellBounds,
        container: tuple[str, str],
        own_hid: int,
        geom: DxfTextGeometry,
    ) -> bool:
        h = max(geom.height, 1e-6)
        if cell.height > 9.0 * h or cell.width > 120.0 * h:
            return False
        ext_area = container_extents.get(container, 0.0)
        if ext_area > 0.0 and (cell.width * cell.height) > 0.50 * ext_area:
            return False
        # 单占用判定：格内若有其他文字中心，不强行重锚定至格心防重叠。
        tol = 0.05 * h
        cell_aabb = _local_rect_world_aabb(cell.x_min, cell.x_max, cell.y_min, cell.y_max, cell.rotation_deg)
        for other_hid, other_geom in get_text_center_index(container).query_world_aabb(*cell_aabb):
            if other_hid == own_hid:
                continue
            olx, oly = _to_local(other_geom.obb.cx, other_geom.obb.cy, cell.rotation_deg)
            if (cell.x_min + tol) < olx < (cell.x_max - tol) and (cell.y_min + tol) < oly < (cell.y_max - tol):
                return False
        return True

    if is_enabled(CAD_LAYOUT_CORE):
        # CAD 排版第 3 步：标签、表格格、引线标注改由新排版核心排（core/cad_layout_core.py），
        # 排过的记进 handled_head_ids，下面旧的 B3 / C3 两级自然跳过。
        _apply_layout_core(
            records,
            changed=changed_candidates,
            stats=stats,
            entity_info_by_head=entity_info_by_head,
            obbs_by_container=obbs_by_container,
            group_obbs=group_obbs,
            placed_obbs=tier12_placed_obbs,
            line_segments={
                key: [
                    *solid_segments.get(key, ()),
                    *curve_segments.get(key, ()),
                    *dashed_segments_map.get(key, ()),
                    *dim_segments_map.get(key, ()),
                ]
                for key in {*solid_segments, *curve_segments, *dashed_segments_map, *dim_segments_map}
            },
            solid_segments=solid_segments,
            table_blocks=table_blocks,
            find_cell=lambda container, geom: (
                cidx.find_cell(geom) if (cidx := get_cell_index(container, geom.rotation_deg)) else None
            ),
            sole_occupant=is_single_occupant_closed_cell,
            container_extents=container_extents,
            display_mode=options.display_mode,
            mtext_columns_fn=mtext_columns_fn,
            ensure_layer=ensure_layer_lazy,
            handles=handles,
            can_mark=can_mark,
            encode_text=encode_text,
            run_font=run_font,
            style_name=style_name,
            font=font,
            cjk_fonts=cjk_fonts,
            style_fonts=style_fonts,
            note_blocks=core_note_blocks,
            group_tails={id(head) for group in layout_groups for head in group.heads[1:]},
            tick=tick,
            check_stop=check_stop,
            text_index=get_text_center_index,
            target_lang=str(getattr(options, "target_lang", "") or ""),
        )

    # 按当前 records 逆序处理 Tier 2，避免增删实体影响前置下标。
    head_ranges = _entity_head_to_range(records)
    tier2_candidates: list[tuple[int, int, Any, str, Any, DxfTextGeometry]] = []
    for hid, (unit, tr_plain) in changed_candidates.items():
        if hid in stats.handled_head_ids or hid not in head_ranges or hid not in entity_info_by_head:
            continue
        if unit.entity_type not in {"TEXT", "ATTRIB"} or hid in group_obbs:
            # 合成一组的几段（CAD 排版第 2 步）不进单元格那一级：那一级会把原文改写成「原文 / 译文」，
            # 只改得了第一段。按整组的外框走局部标注那一级。
            continue
        ent, geom = entity_info_by_head[hid]
        if ent.container[0] == "BLOCK" and ent.container[1] in table_blocks:
            continue
        if geom.height <= 1e-6:
            continue
        tier2_candidates.append((head_ranges[hid][0], hid, unit, tr_plain, ent, geom))

    tier2_candidates.sort(key=lambda item: item[0], reverse=True)
    for cell_no, (_orig_start, hid, unit, tr_plain, ent, geom) in enumerate(tier2_candidates):
        tick(V3_STEP_CELLS, cell_no, len(tier2_candidates))
        cidx = get_cell_index(ent.container, geom.rotation_deg)
        if cidx is None:
            continue
        cell = cidx.find_cell(geom)
        if cell is None or not is_single_occupant_closed_cell(cell, ent.container, hid, geom):
            continue

        plan = plan_closed_cell_bilingual(
            unit.plain_text,
            tr_plain,
            cell,
            geom.height,
            orig_width_factor=geom.width_factor,
            entity_type=geom.entity_type,
            font_class_src=geom.font_class,
            display_mode=options.display_mode,
        )
        stats.handled_head_ids.add(hid)
        stats.closed_cells_placed += 1

        # 将本封闭格 4 条边界登记为 Tier 3 的硬障碍表格线。
        c00 = _from_local(cell.x_min, cell.y_min, cell.rotation_deg)
        c10 = _from_local(cell.x_max, cell.y_min, cell.rotation_deg)
        c11 = _from_local(cell.x_max, cell.y_max, cell.rotation_deg)
        c01 = _from_local(cell.x_min, cell.y_max, cell.rotation_deg)
        tier2_cell_segments.setdefault(ent.container, []).extend([
            (c00[0], c00[1], c10[0], c10[1]),
            (c10[0], c10[1], c11[0], c11[1]),
            (c11[0], c11[1], c01[0], c01[1]),
            (c01[0], c01[1], c00[0], c00[1]),
        ])

        trans_layer = ensure_layer_lazy(geom.layer)
        cur_ranges = _entity_head_to_range(records)
        if hid not in cur_ranges:
            continue
        start, end = cur_ranges[hid]
        template_rec = records[start]
        owner_handle, paperspace = _entity_owner_and_space(records[start + 1:end])

        add_records: list[Any] = []
        for slot in plan.slots:
            tier12_placed_obbs.setdefault(ent.container, []).append(slot.obb)
            if slot.entity_action in {"update_text", "update_attrib"}:
                if slot.role == "combined":
                    combined_enc = encode_text(slot.text, False)
                    slot_style = _pick_v3_text_style(
                        slot.text, geom.style, style_name=style_name, font=font, cjk_fonts=cjk_fonts
                    )
                else:
                    combined_enc = None
                    slot_style = None
                _update_entity_in_place_v3(
                    records,
                    start,
                    end,
                    world_x=slot.world_x,
                    world_y=slot.world_y,
                    height=slot.height,
                    width_factor=slot.width_factor,
                    halign=slot.halign,
                    valign=slot.valign,
                    new_text=combined_enc,
                    style=slot_style,
                    can_mark=can_mark,
                )
                # 原地修改可能改变了实体长度，刷新 end 以便伴生实体插在正确位置。
                refreshed = _entity_head_to_range(records).get(hid)
                if refreshed is not None:
                    start, end = refreshed
            else:
                encoded = _encode_mtext_content(slot.text, encode_text=encode_text, run_font=run_font)
                slot_style = _pick_v3_text_style(
                    slot.text, geom.style, style_name=style_name, font=font, cjk_fonts=cjk_fonts
                )
                add_records.extend(
                    build_bilingual_mtext_records(
                        encoded,
                        x=slot.world_x,
                        y=slot.world_y,
                        height=slot.height,
                        layer=trans_layer,
                        handle=handles.next(),
                        owner_handle=owner_handle,
                        style=slot_style,
                        rotation_deg=cell.rotation_deg,
                        attachment_point=5,
                        ref_width=0.0,
                        width_factor=slot.width_factor,
                        paperspace=paperspace,
                        xdata_kind=MARK_ADDED if can_mark else None,
                        template=template_rec,
                    )
                )
                stats.bilingual_added += 1

        if add_records:
            insert_pos = _entity_insert_after(records, start, end)
            records[insert_pos:insert_pos] = add_records

        if plan.micro_cell_warning:
            stats.layout_unresolved.append({
                "source": unit.plain_text,
                "translation": tr_plain,
                "reason": plan.micro_cell_warning,
            })

    # ── Tier 3：散落局部标注 C3 零多余引线 + 阵列锁向 + 90=3 原生断线遮罩 ────
    head_ranges = _entity_head_to_range(records)
    callouts_by_container: dict[tuple[str, str], list[tuple[int, Any, str, DxfTextGeometry]]] = {}
    for hid, (unit, tr_plain) in changed_candidates.items():
        if hid in stats.handled_head_ids or hid not in head_ranges or hid not in entity_info_by_head:
            continue
        if unit.entity_type not in {"TEXT", "MTEXT", "ATTRIB"}:
            continue
        start, end = head_ranges[hid]
        if unit.entity_type == "MTEXT" and mtext_columns_fn(records[start + 1:end]) is not None:
            continue
        ent, geom = entity_info_by_head[hid]
        if ent.container[0] == "BLOCK" and ent.container[1] in table_blocks:
            continue
        if geom.height <= 1e-6:
            continue
        callouts_by_container.setdefault(ent.container, []).append((hid, unit, tr_plain, geom))

    callouts_total = sum(len(items) for items in callouts_by_container.values())
    callouts_planned = 0
    callouts_done = 0
    if callouts_total:
        tick(V3_STEP_CALLOUTS, 0, callouts_total)
    for container, container_items in callouts_by_container.items():
        callout_head_set = {hid for hid, _, _, _ in container_items}
        c_items: list[CalloutItem] = []
        meta_by_id: dict[str, tuple[int, Any, DxfTextGeometry]] = {}
        for idx_c, (hid, unit, tr_plain, geom) in enumerate(container_items):
            cid = f"{container[0]}:{container[1]}:{idx_c}"
            c_items.append(
                CalloutItem(
                    callout_id=cid,
                    source_text=unit.plain_text,
                    translated_text=tr_plain,
                    source_obb=group_obbs.get(hid, geom.obb),
                    source_layer=geom.layer,
                    char_height=geom.height,
                    wrap_width=geom.ref_width if geom.entity_type == "MTEXT" else 0.0,
                )
            )
            meta_by_id[cid] = (hid, unit, geom)

        text_obs: list[OrientedBox] = list(tier12_placed_obbs.get(container, ()))
        exempt_obs: list[OrientedBox] = []
        for other_hid, other_geom in obbs_by_container.get(container, ()):
            if other_hid in callout_head_set or other_hid in stats.handled_head_ids:
                continue
            if other_hid not in candidate_by_head:
                exempt_obs.append(other_geom.obb)
            else:
                text_obs.append(other_geom.obb)

        c_table_segs = tier2_cell_segments.get(container, [])
        c_dim_segs = dim_segments_map.get(container, [])
        c_bg_segs = [
            *solid_segments.get(container, ()),
            *curve_segments.get(container, ()),
            *dashed_segments_map.get(container, ()),
        ]
        obstacles = CalloutObstacles(
            text_obstacles=text_obs,
            exempt_text_obstacles=exempt_obs,
            dimension_segments=c_dim_segs,
            table_segments=c_table_segs,
            background_segments=c_bg_segs,
        )
        planned_before = callouts_planned
        placements = plan_local_callout_bilingual(
            c_items,
            obstacles,
            existing_layers=existing_layers,
            dxf_version=dxf_version,
            layer_mode="mirror",
            check_stop=check_stop,
            progress=lambda done, _total, before=planned_before: tick(
                V3_STEP_CALLOUTS, before + done, callouts_total,
            ),
        )
        callouts_planned += len(c_items)

        # 按当前记录顺序逆序插入，确保同一容器内多次插入互不串位。
        cur_ranges = _entity_head_to_range(records)
        scheduled: list[tuple[int, CalloutPlacement, int, DxfTextGeometry]] = []
        for placed in placements:
            hid, _unit, geom = meta_by_id[placed.callout_id]
            if hid not in cur_ranges:
                continue
            start, end = cur_ranges[hid]
            insert_pos = _entity_insert_after(records, start, end)
            scheduled.append((insert_pos, placed, hid, geom))

        scheduled.sort(key=lambda row: row[0], reverse=True)
        for insert_pos, placed, hid, geom in scheduled:
            callouts_done += 1
            tick(V3_STEP_CALLOUT_WRITES, callouts_done, callouts_total)
            cur_span = _entity_head_to_range(records).get(hid)
            if cur_span is None:
                continue
            s_cur, e_cur = cur_span
            template_rec = records[s_cur]
            owner_handle, paperspace = _entity_owner_and_space(records[s_cur + 1:e_cur])
            target_layer = placed.target_layer or ensure_layer_lazy(geom.layer)
            key = target_layer.upper()
            if key not in ensured_layers:
                if ensure_companion_layer(records, handles, target_layer):
                    stats.companion_layers_created.append(target_layer)
                ensured_layers.add(key)

            encoded = _encode_mtext_content(placed.translated_text, encode_text=encode_text, run_font=run_font)
            mtext_style = _pick_v3_text_style(
                placed.translated_text, geom.style, style_name=style_name, font=font, cjk_fonts=cjk_fonts
            )
            if placed.attachment_point == 1:
                p_left, _p_right, _p_bottom, p_top = placed.obb.local_bounds()
                wx, wy = _from_local(p_left, p_top, placed.obb.rotation_deg)
            else:
                wx, wy = placed.obb.cx, placed.obb.cy
            emitted = build_bilingual_mtext_records(
                encoded,
                x=wx,
                y=wy,
                height=placed.height,
                layer=target_layer,
                handle=handles.next(),
                owner_handle=owner_handle,
                style=mtext_style,
                rotation_deg=placed.obb.rotation_deg,
                attachment_point=placed.attachment_point,
                ref_width=placed.ref_width,
                width_factor=placed.width_factor,
                use_background_mask=placed.use_background_mask,
                mask_flags=placed.mask_flags or MTEXT_BG_MASK_DRAWING_COLOR,
                mask_border_offset=placed.mask_border_offset or MTEXT_BG_MASK_BORDER_OFFSET,
                paperspace=paperspace,
                xdata_kind=MARK_ADDED if can_mark else None,
                template=template_rec,
            )
            stats.bilingual_added += 1
            stats.callouts_placed += 1
            if placed.has_leader and len(placed.leader_points) >= 2:
                emitted.extend(
                    build_bilingual_leader_records(
                        placed.leader_points,
                        layer=target_layer,
                        handle=handles.next(),
                        owner_handle=owner_handle,
                        paperspace=paperspace,
                        xdata_kind=MARK_ADDED if can_mark else None,
                        template=template_rec,
                    )
                )
                stats.callouts_leaders += 1

            # 重新计算真实插入点（前一次 ensure_companion_layer 可能在 TABLES 段插入了新图层记录）。
            actual_span = _entity_head_to_range(records).get(hid)
            if actual_span is not None:
                actual_pos = _entity_insert_after(records, actual_span[0], actual_span[1])
                records[actual_pos:actual_pos] = emitted
                stats.handled_head_ids.add(hid)

    return stats
