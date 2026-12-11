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

import hashlib
import logging
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.cad_control_codes import iter_cad_control_spans
from core.cad_layout import (
    _DESCENDER,
    _MTEXT_LINE_SPACING,
    _CellIndex,
    _float,
    _format_number,
    _has_descender,
    _horizontal_span,
    _int,
    _mtext_extent,
    _TextBox,
    _to_local,
    _vertical_span,
    estimate_text_width,
    mtext_narrowing,
)
from core.cad_writeback import (
    APP_NAME,
    MARK_ADDED,
    MARK_COMBINED,
    MARK_SCALED,
    TRANSLATION_STYLE,
    HandleAllocator,
    _copy,
    _ensure_table_record,
    _table_bounds,
    _table_record_names,
    has_cjk,
    marker_records,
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


class _SpatialGridIndex:
    """2D 均匀网格空间哈希，加速 OBB 与线段碰撞查询。"""

    def __init__(
        self,
        cell_size: float,
        hard_segments: Sequence[Segment2D],
        bg_segments: Sequence[Segment2D],
        text_boxes: Sequence[OrientedBox],
    ) -> None:
        self.cell_size = max(cell_size, 1e-3)
        self._hard_segs: list[Segment2D] = list(hard_segments)
        self._bg_segs: list[Segment2D] = list(bg_segments)
        self._texts: list[OrientedBox] = list(text_boxes)
        self._hard_grid: dict[tuple[int, int], list[int]] = {}
        self._bg_grid: dict[tuple[int, int], list[int]] = {}
        self._text_grid: dict[tuple[int, int], list[int]] = {}
        for idx, seg in enumerate(self._hard_segs):
            self._insert_bbox(self._hard_grid, idx, min(seg[0], seg[2]), min(seg[1], seg[3]), max(seg[0], seg[2]), max(seg[1], seg[3]))
        for idx, seg in enumerate(self._bg_segs):
            self._insert_bbox(self._bg_grid, idx, min(seg[0], seg[2]), min(seg[1], seg[3]), max(seg[0], seg[2]), max(seg[1], seg[3]))
        for idx, box in enumerate(self._texts):
            self._insert_bbox(self._text_grid, idx, *box.aabb())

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
        idx: int,
        min_x: float, min_y: float, max_x: float, max_y: float,
    ) -> None:
        ix0, ix1, iy0, iy1 = self._cells(min_x, min_y, max_x, max_y)
        # 避免超长贯穿全图的线段撑爆哈希桶，超过 256 格的放入公共溢出桶 (-10^9, -10^9)。
        if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) > 256:
            grid.setdefault((-10**9, -10**9), []).append(idx)
            return
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                grid.setdefault((ix, iy), []).append(idx)

    def add_text_box(self, box: OrientedBox) -> None:
        idx = len(self._texts)
        self._texts.append(box)
        self._insert_bbox(self._text_grid, idx, *box.aabb())

    def _query_indices(self, grid: dict[tuple[int, int], list[int]], bbox: tuple[float, float, float, float]) -> set[int]:
        ix0, ix1, iy0, iy1 = self._cells(*bbox)
        found: set[int] = set(grid.get((-10**9, -10**9), ()))
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = grid.get((ix, iy))
                if bucket:
                    found.update(bucket)
        return found

    def hits_hard_obstacle(self, candidate: OrientedBox, text_pad: float, extra_boxes: Sequence[OrientedBox] = ()) -> bool:
        """硬红线：命中任意其他文字（含保护垫）、尺寸线或表格格线即返回 True（一票否决）。"""
        padded = candidate.expanded(text_pad, text_pad)
        pbbox = padded.aabb()
        for idx in self._query_indices(self._text_grid, pbbox):
            if padded.intersects(self._texts[idx]):
                return True
        for box in extra_boxes:
            if padded.intersects(box):
                return True
        cbbox = candidate.aabb()
        for idx in self._query_indices(self._hard_grid, cbbox):
            if candidate.intersects_segment(*self._hard_segs[idx], pad=text_pad * 0.5):
                return True
        return False

    def count_background_crossings(self, candidate: OrientedBox) -> int:
        """统计候选框穿过的背景虚线/墙线/细钢筋线数量（不否决，用于平局计分与 90=3 判定）。"""
        cbbox = candidate.aabb()
        count = 0
        for idx in self._query_indices(self._bg_grid, cbbox):
            if candidate.intersects_segment(*self._bg_segs[idx]):
                count += 1
        return count


def _candidate_obb_from_local(
    local_cx: float,
    local_cy: float,
    width: float,
    height: float,
    rotation_deg: float,
) -> OrientedBox:
    wx, wy = _from_local(local_cx, local_cy, rotation_deg)
    return OrientedBox(cx=wx, cy=wy, width=width, height=height, rotation_deg=rotation_deg)


def _find_companion_below(
    src_obb: OrientedBox,
    exempt_boxes: Sequence[OrientedBox],
) -> float | None:
    """查找紧贴原文正下方 ``≤ 1.2H`` 处的免译短副标（如 ``L=2.20m``），返回其局部底边 y。"""
    rot = src_obb.rotation_deg
    s_left, s_right, s_bottom, s_top = src_obb.local_bounds()
    h = max(s_top - s_bottom, 1e-6)
    lowest_companion_bottom: float | None = None
    for box in exempt_boxes:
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


def _tier1_slot_obb(
    slot_name: str,
    src_obb: OrientedBox,
    trn_w: float,
    trn_h: float,
    companion_bottom: float | None,
) -> OrientedBox | None:
    """在原文局部坐标系内构造指定 Tier 1 槽位的候选 OBB。"""
    rot = src_obb.rotation_deg
    s_left, s_right, s_bottom, s_top = src_obb.local_bounds()
    s_cx = (s_left + s_right) * 0.5
    s_cy = (s_bottom + s_top) * 0.5
    h = max(s_top - s_bottom, 1e-6)
    v_gap = C3_TIER1_GAP_RATIO * h
    h_gap = C3_TIER1_INLINE_GAP_RATIO * h

    if slot_name == "above_flush":
        return _candidate_obb_from_local(s_cx, s_top + v_gap + trn_h * 0.5, trn_w, trn_h, rot)
    if slot_name == "below_flush":
        return _candidate_obb_from_local(s_cx, s_bottom - v_gap - trn_h * 0.5, trn_w, trn_h, rot)
    if slot_name == "below_companion":
        if companion_bottom is None:
            return None
        return _candidate_obb_from_local(s_cx, companion_bottom - v_gap - trn_h * 0.5, trn_w, trn_h, rot)
    if slot_name == "right_inline":
        return _candidate_obb_from_local(s_right + h_gap + trn_w * 0.5, s_cy, trn_w, trn_h, rot)
    if slot_name == "left_inline":
        return _candidate_obb_from_local(s_left - h_gap - trn_w * 0.5, s_cy, trn_w, trn_h, rot)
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


def _detect_array_clusters(items: Sequence[CalloutItem]) -> list[list[int]]:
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
            for seed in remaining:
                if seed in visited:
                    continue
                seed_h = max(items[seed].source_obb.height, 1e-6)
                sx, sy = locals_map[seed]
                band = [seed]
                visited.add(seed)
                for other in remaining:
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
) -> CalloutPlacement:
    use_mask = bg_cross > 0
    return CalloutPlacement(
        callout_id=item.callout_id,
        translated_text=item.translated_text,
        tier=tier,
        slot=slot,
        obb=obb,
        height=height,
        width_factor=width_factor,
        displacement_ratio=_displacement_ratio(item.source_obb, obb, item.source_obb.height),
        has_leader=bool(leader_points),
        leader_points=leader_points,
        use_background_mask=use_mask,
        mask_flags=MTEXT_BG_MASK_DRAWING_COLOR if use_mask else 0,
        mask_border_offset=MTEXT_BG_MASK_BORDER_OFFSET if use_mask else 0.0,
        crossed_background_count=bg_cross,
        array_locked=array_locked,
        target_layer=target_layer,
    )


def _solve_single_callout(
    item: CalloutItem,
    index: _SpatialGridIndex,
    exempt_boxes: Sequence[OrientedBox],
    target_layer: str,
) -> CalloutPlacement:
    """按 C3 严格三级铁律（Tier 1 原位 → Tier 2 微滑无引线 → Tier 3 远距细引线）求解单条标注。"""
    src_obb = item.source_obb
    h_src = max(src_obb.height, 1e-6)
    is_cjk = has_cjk(item.translated_text) if item.target_is_cjk is None else item.target_is_cjk
    fclass = _infer_font_class(item.translated_text, item.font_class)
    text_pad = 0.08 * h_src
    companion_bottom = _find_companion_below(src_obb, exempt_boxes)

    # ── Tier 1: 原位紧贴槽位（0 引线，绝对优先） ─────────────────────────────
    best_t1: tuple[float, str, OrientedBox, float, float, int] | None = None
    for tight, tight_penalty in ((False, 0.0), (True, 0.45)):
        trn_h, trn_wf = optical_bilingual_size(h_src, target_is_cjk=is_cjk, tight=tight)
        trn_w = estimate_clean_text_width(item.translated_text, trn_h, trn_wf, fclass)
        for slot_name, base_cost in _TIER1_SLOT_ORDER:
            cand = _tier1_slot_obb(slot_name, src_obb, trn_w, trn_h, companion_bottom)
            if cand is None:
                continue
            if index.hits_hard_obstacle(cand, text_pad):
                continue
            bg_cross = index.count_background_crossings(cand)
            score = base_cost + tight_penalty + C3_BG_LINE_PENALTY * bg_cross
            if best_t1 is None or score < best_t1[0]:
                best_t1 = (score, slot_name, cand, trn_h, trn_wf, bg_cross)
        if best_t1 is not None and not tight:
            break

    if best_t1 is not None:
        _, slot_name, cand, trn_h, trn_wf, bg_cross = best_t1
        return _make_callout_placement(
            item,
            tier=1,
            slot=slot_name,
            obb=cand,
            height=trn_h,
            width_factor=trn_wf,
            bg_cross=bg_cross,
            target_layer=target_layer,
        )

    # ── Tier 2: 近距微滑无引线（位移 ≤ 1.8H，0 引线） ─────────────────────────
    rot = src_obb.rotation_deg
    s_left, s_right, s_bottom, s_top = src_obb.local_bounds()
    s_cx = (s_left + s_right) * 0.5
    s_cy = (s_bottom + s_top) * 0.5
    v_gap = C3_TIER1_GAP_RATIO * h_src
    best_t2: tuple[float, OrientedBox, float, float, int] | None = None

    for tight, tight_penalty in ((False, 0.0), (True, 0.35)):
        trn_h, trn_wf = optical_bilingual_size(h_src, target_is_cjk=is_cjk, tight=tight)
        trn_w = estimate_clean_text_width(item.translated_text, trn_h, trn_wf, fclass)
        # 在上/下/同行带上沿局部 X/Y 做近距微滑，严格控制位移 ≤ 1.8H。
        y_bands = [
            s_top + v_gap + trn_h * 0.5,
            s_bottom - v_gap - trn_h * 0.5,
            s_top + 1.15 * h_src + trn_h * 0.5,
            s_bottom - 1.15 * h_src - trn_h * 0.5,
            s_cy,
        ]
        x_offsets = [0.0, 0.5, -0.5, 1.0, -1.0, 1.5, -1.5, 1.8, -1.8]
        for cy_loc in y_bands:
            for dx_mul in x_offsets:
                cx_loc = s_cx + dx_mul * h_src
                cand = _candidate_obb_from_local(cx_loc, cy_loc, trn_w, trn_h, rot)
                disp = _displacement_ratio(src_obb, cand, h_src)
                if disp > C3_TIER2_MAX_SHIFT_RATIO + 1e-6:
                    continue
                if index.hits_hard_obstacle(cand, text_pad):
                    continue
                bg_cross = index.count_background_crossings(cand)
                score = disp + tight_penalty + C3_BG_LINE_PENALTY * bg_cross
                if best_t2 is None or score < best_t2[0]:
                    best_t2 = (score, cand, trn_h, trn_wf, bg_cross)
        # 额外尝试同行左右方向微滑（在 0.6H..1.8H 内）
        for side in (1.0, -1.0):
            for gap_mul in (0.7, 1.1, 1.5, 1.75):
                cx_loc = (s_right + gap_mul * h_src + trn_w * 0.5) if side > 0 else (s_left - gap_mul * h_src - trn_w * 0.5)
                for dy_mul in (0.0, 0.45, -0.45, 0.9, -0.9):
                    cand = _candidate_obb_from_local(cx_loc, s_cy + dy_mul * h_src, trn_w, trn_h, rot)
                    disp = _displacement_ratio(src_obb, cand, h_src)
                    if disp > C3_TIER2_MAX_SHIFT_RATIO + 1e-6:
                        continue
                    if index.hits_hard_obstacle(cand, text_pad):
                        continue
                    bg_cross = index.count_background_crossings(cand)
                    score = disp + tight_penalty + C3_BG_LINE_PENALTY * bg_cross
                    if best_t2 is None or score < best_t2[0]:
                        best_t2 = (score, cand, trn_h, trn_wf, bg_cross)

    if best_t2 is not None:
        _, cand, trn_h, trn_wf, bg_cross = best_t2
        return _make_callout_placement(
            item,
            tier=2,
            slot="tier2_slide",
            obb=cand,
            height=trn_h,
            width_factor=trn_wf,
            bg_cross=bg_cross,
            target_layer=target_layer,
        )

    # ── Tier 3: 远距净空极细引线兜底（位移 > 3.0H 才允许生成 LEADER） ──────────
    trn_h, trn_wf = optical_bilingual_size(h_src, target_is_cjk=is_cjk, tight=True)
    trn_w = estimate_clean_text_width(item.translated_text, trn_h, trn_wf, fclass)
    best_t3: tuple[float, OrientedBox, int] | None = None
    radii = (3.4, 4.2, 5.2, 6.5, 8.0, 10.0, 13.0, 17.0, 22.0, 26.0)
    angles_deg = (90, 270, 0, 180, 45, 135, 315, 225, 30, 60, 120, 150, 210, 240, 300, 330)
    half_src_w = src_obb.width * 0.5
    half_src_h = src_obb.height * 0.5
    half_trn_w = trn_w * 0.5
    half_trn_h = trn_h * 0.5

    for r_mul in radii:
        for deg in angles_deg:
            rad = math.radians(deg)
            cos_d, sin_d = math.cos(rad), math.sin(rad)
            # 按边缘净距 r_mul * h_src 外推，确保 displacement > 3.0H。
            cx_loc = s_cx + cos_d * (half_src_w + half_trn_w + r_mul * h_src)
            cy_loc = s_cy + sin_d * (half_src_h + half_trn_h + r_mul * h_src)
            cand = _candidate_obb_from_local(cx_loc, cy_loc, trn_w, trn_h, rot)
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
        cand = _candidate_obb_from_local(s_cx, s_top + 3.5 * h_src + half_trn_h, trn_w, trn_h, rot)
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
    )


def plan_local_callout_bilingual(
    callouts: Sequence[CalloutItem],
    obstacles: CalloutObstacles | None = None,
    *,
    existing_layers: Collection[str] = (),
    dxf_version: str = "AC1027",
    layer_mode: str = "mirror",
) -> list[CalloutPlacement]:
    """局部构件/配筋标注 ``C3`` 零多余引线 + 原生 ``90=3`` 断线让字批量排布器。

    - 自动检测同排（``Δy < 0.5H``）与同列（``Δx < 0.5H``）标注阵列并锁定统一的 Tier 1 方向；
    - 严格遵守「硬障碍一票否决 + 背景细线 0.6 分轻权绝不诱发引线 + 跨线自动开启 ``90=3 / 45=1.15``」；
    - 每落位一条译文立即写入动态文字障碍索引，保证译文之间 0 叠压。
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
    )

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
    for cluster in _detect_array_clusters(items):
        best_choice: tuple[int, float, str, list[tuple[int, OrientedBox, float, float, int]]] | None = None
        for slot_name, base_cost in _TIER1_SLOT_ORDER:
            for tight, tight_penalty in ((False, 0.0), (True, 0.45)):
                staged: list[tuple[int, OrientedBox, float, float, int]] = []
                staged_obbs: list[OrientedBox] = []
                total_score = 0.0
                for idx in cluster:
                    item = items[idx]
                    h_src = max(item.source_obb.height, 1e-6)
                    is_cjk = has_cjk(item.translated_text) if item.target_is_cjk is None else item.target_is_cjk
                    fclass = _infer_font_class(item.translated_text, item.font_class)
                    trn_h, trn_wf = optical_bilingual_size(h_src, target_is_cjk=is_cjk, tight=tight)
                    trn_w = estimate_clean_text_width(item.translated_text, trn_h, trn_wf, fclass)
                    comp_bot = _find_companion_below(item.source_obb, obs.exempt_text_obstacles)
                    cand = _tier1_slot_obb(slot_name, item.source_obb, trn_w, trn_h, comp_bot)
                    if cand is None:
                        continue
                    if grid.hits_hard_obstacle(cand, 0.08 * h_src, extra_boxes=staged_obbs):
                        continue
                    bg_cross = grid.count_background_crossings(cand)
                    staged.append((idx, cand, trn_h, trn_wf, bg_cross))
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
        if locked_slot in {"above_flush", "below_flush"} and len(staged) >= 2:
            ref_rot = items[staged[0][0]].source_obb.rotation_deg
            local_ys = [_to_local(cand.cx, cand.cy, ref_rot)[1] for _, cand, _, _, _ in staged]
            unified_y = max(local_ys) if locked_slot == "above_flush" else min(local_ys)
            realigned: list[tuple[int, OrientedBox, float, float, int]] = []
            realigned_obbs: list[OrientedBox] = []
            all_ok = True
            for idx, cand, trn_h, trn_wf, _ in staged:
                lx, _ = _to_local(cand.cx, cand.cy, ref_rot)
                new_cand = _candidate_obb_from_local(lx, unified_y, cand.width, cand.height, cand.rotation_deg)
                h_src = max(items[idx].source_obb.height, 1e-6)
                if grid.hits_hard_obstacle(new_cand, 0.08 * h_src, extra_boxes=realigned_obbs):
                    all_ok = False
                    break
                realigned.append((idx, new_cand, trn_h, trn_wf, grid.count_background_crossings(new_cand)))
                realigned_obbs.append(new_cand)
            if all_ok:
                aligned_staged = realigned

        for idx, cand, trn_h, trn_wf, bg_cross in aligned_staged:
            results[idx] = _make_callout_placement(
                items[idx],
                tier=1,
                slot=locked_slot,
                obb=cand,
                height=trn_h,
                width_factor=trn_wf,
                bg_cross=bg_cross,
                array_locked=True,
                target_layer=target_layers[idx],
            )
            grid.add_text_box(cand)

    # ── 第二阶段：其余单体（及阵列中个别被硬障碍挡住的成员）逐条按 C3 求解 ────
    for idx, item in enumerate(items):
        if idx in results:
            continue
        placed = _solve_single_callout(item, grid, obs.exempt_text_obstacles, target_layers[idx])
        results[idx] = placed
        grid.add_text_box(placed.obb)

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
