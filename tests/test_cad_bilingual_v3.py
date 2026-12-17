"""Tests for core.cad_bilingual_v3 (MTEXT 11/21 geometry, B3 closed cells, C3 zero-excess-leader callouts, companion layers)."""

from __future__ import annotations

import math

import pytest

from core.formats.cad.cad_bilingual_v3 import (
    DEFAULT_LAYER_LINEWEIGHT,
    DEFAULT_LAYER_TRUE_COLOR,
    MTEXT_BG_MASK_BORDER_OFFSET,
    MTEXT_BG_MASK_DRAWING_COLOR,
    UNIFIED_TRANSLATION_LAYER,
    CalloutItem,
    CalloutObstacles,
    ClosedCellBounds,
    ClosedCellGridIndex,
    OrientedBox,
    build_bilingual_leader_records,
    build_bilingual_mtext_records,
    ensure_appid_registered,
    ensure_companion_layer,
    estimate_clean_text_width,
    optical_bilingual_size,
    plan_closed_cell_bilingual,
    plan_local_callout_bilingual,
    resolve_dxf_text_geometry,
    sanitize_companion_layer_name,
    strip_dxf_control_shells,
)
from core.formats.cad.cad_translation import DxfRecord
from core.formats.cad.cad_writeback import (
    APP_NAME,
    MARK_ADDED,
    MARK_COMBINED,
    MARK_SCALED,
    HandleAllocator,
    read_marker,
    restore_previous_run,
)


def _recs(*pairs: tuple[int, str]) -> list[DxfRecord]:
    return [DxfRecord(code=code, value=str(val), code_text=str(code)) for code, val in pairs]


def _minimal_dxf_tables(*, include_appid_template: bool = True) -> list[DxfRecord]:
    records = _recs(
        (0, "SECTION"),
        (2, "HEADER"),
        (9, "$HANDSEED"),
        (5, "100"),
        (0, "ENDSEC"),
        (0, "SECTION"),
        (2, "TABLES"),
        (0, "TABLE"),
        (2, "LAYER"),
        (5, "10"),
        (70, "1"),
        (0, "LAYER"),
        (5, "11"),
        (100, "AcDbSymbolTableRecord"),
        (100, "AcDbLayerTableRecord"),
        (2, "0"),
        (70, "0"),
        (62, "7"),
        (6, "CONTINUOUS"),
        (0, "ENDTAB"),
        (0, "TABLE"),
        (2, "APPID"),
        (5, "20"),
        (100, "AcDbSymbolTable"),
        (70, "1" if include_appid_template else "0"),
    )
    if include_appid_template:
        records.extend(_recs(
            (0, "APPID"),
            (5, "21"),
            (100, "AcDbSymbolTableRecord"),
            (100, "AcDbRegAppTableRecord"),
            (2, "ACAD"),
            (70, "0"),
        ))
    records.extend(_recs(
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"),
        (2, "ENTITIES"),
        (0, "ENDSEC"),
        (0, "EOF"),
    ))
    return records


# ── 1. MTEXT 11/21 旋转、71 九宫对齐、TEXT 对齐与控制码剥离计宽 ──────────────────


def test_resolve_mtext_prefers_direction_vector_11_21_over_code_50():
    # 实图根因：组码 50 为 0.0，真实 90° 竖排旋转存在组码 11=0, 21=1；且 71=3（右上对齐）。
    mtext = _recs(
        (0, "MTEXT"),
        (8, "WALL_TXT"),
        (10, "100.0"),
        (20, "200.0"),
        (40, "2.5"),
        (71, "3"),
        (1, "V1 ep20"),
        (11, "0.0"),
        (21, "1.0"),
        (50, "0.0"),
    )
    geom = resolve_dxf_text_geometry(mtext, font_class="hershey")
    assert math.isclose(geom.rotation_deg, 90.0, abs_tol=1e-6)
    assert geom.attachment_point == 3
    assert geom.halign == 2 and geom.valign == 3
    # 90° 旋转时文字沿 +Y 向上延展，71=3（右上）意味着文字顶端到 y=200、左顶边（即 +v=-X 侧）在 x=100。
    assert math.isclose(geom.obb.cy, 200.0 - geom.obb.width / 2.0, abs_tol=1e-6)
    assert math.isclose(geom.obb.cx, 100.0 + geom.obb.height / 2.0, abs_tol=1e-6)
    min_x, min_y, max_x, max_y = geom.obb.aabb()
    assert math.isclose(min_x, 100.0, abs_tol=1e-6)
    assert math.isclose(max_x, 102.5, abs_tol=1e-6)
    assert math.isclose(max_y, 200.0, abs_tol=1e-6)
    assert min_y < 200.0


def test_resolve_mtext_falls_back_to_code_50_when_vector_zero_or_missing():
    zero_vec = _recs(
        (0, "MTEXT"), (10, "0"), (20, "0"), (40, "3.0"), (71, "5"), (1, "NOTE"),
        (11, "0.0"), (21, "0.0"), (50, "45.0"),
    )
    missing_vec = _recs(
        (0, "MTEXT"), (10, "0"), (20, "0"), (40, "3.0"), (71, "5"), (1, "NOTE"),
        (50, "270.0"),
    )
    assert math.isclose(resolve_dxf_text_geometry(zero_vec).rotation_deg, 45.0, abs_tol=1e-6)
    assert math.isclose(resolve_dxf_text_geometry(missing_vec).rotation_deg, 270.0, abs_tol=1e-6)


@pytest.mark.parametrize(
    ("attach", "exp_dx_sign", "exp_dy_sign"),
    [
        (1, +1, -1),  # Top-Left: center is right & below anchor
        (2, 0, -1),   # Top-Center
        (3, -1, -1),  # Top-Right
        (4, +1, 0),   # Middle-Left
        (5, 0, 0),    # Middle-Center
        (6, -1, 0),   # Middle-Right
        (7, +1, +1),  # Bottom-Left
        (8, 0, +1),   # Bottom-Center
        (9, -1, +1),  # Bottom-Right
    ],
)
def test_resolve_mtext_all_nine_attachment_points(attach: int, exp_dx_sign: int, exp_dy_sign: int):
    mtext = _recs(
        (0, "MTEXT"), (10, "50"), (20, "50"), (40, "4.0"), (71, str(attach)), (1, "BEAM"),
    )
    geom = resolve_dxf_text_geometry(mtext, font_class="shx")
    dx = geom.obb.cx - 50.0
    dy = geom.obb.cy - 50.0
    if exp_dx_sign == 0:
        assert abs(dx) < 1e-6
    else:
        assert dx * exp_dx_sign > 0
    if exp_dy_sign == 0:
        assert abs(dy) < 1e-6
    else:
        assert dy * exp_dy_sign > 0


def test_resolve_text_alignment_and_control_code_width_stripping():
    # %%132 仅计 1 个符号宽，不按 5 个字符计宽；MTEXT 格式外壳计 0 宽。
    assert strip_dxf_control_shells("2%%13216@150") == "2x16@150"
    w_ctrl = estimate_clean_text_width("2%%13216@150", 3.0, 1.0, "shx")
    w_sym = estimate_clean_text_width("2x16@150", 3.0, 1.0, "shx")
    assert math.isclose(w_ctrl, w_sym, abs_tol=1e-9)

    w_plain = estimate_clean_text_width("框架柱", 3.0, 1.0, "shx")
    w_wrapped = estimate_clean_text_width(r"{\fSimSun;\H1.0x;\C4;框架柱}", 3.0, 1.0, "shx")
    assert math.isclose(w_plain, w_wrapped, abs_tol=1e-9)

    # TEXT 72=1, 73=2（居中对齐）必须使用 11/21 对齐点而非 10/20。
    centered = _recs(
        (0, "TEXT"), (10, "0"), (20, "0"), (11, "40"), (21, "20"),
        (40, "3.0"), (41, "0.8"), (72, "1"), (73, "2"), (1, "TITLE"),
    )
    geom = resolve_dxf_text_geometry(centered, font_class="shx")
    assert math.isclose(geom.obb.cx, 40.0, abs_tol=1e-6)
    assert math.isclose(geom.obb.cy, 20.0, abs_tol=1e-6)


# ── 2. 封闭单元格 B3 宽高混合自适应 ─────────────────────────────────────────────


def test_closed_cell_grid_index_locates_cell_without_mutating_segments():
    segments = [
        (0.0, 0.0, 60.0, 0.0),
        (0.0, 10.0, 60.0, 10.0),
        (0.0, 0.0, 0.0, 10.0),
        (20.0, 0.0, 20.0, 10.0),
        (60.0, 0.0, 60.0, 10.0),
    ]
    snapshot = list(segments)
    index = ClosedCellGridIndex(segments, rotation_deg=0.0)
    # 模拟 A1 图签格中偏左 ha=0 原文
    txt = _recs((0, "TEXT"), (10, "5.0"), (20, "3.5"), (40, "3.0"), (1, "审定"))
    geom = resolve_dxf_text_geometry(txt, font_class="shx")
    cell = index.find_cell(geom)
    assert cell is not None
    assert (cell.x_min, cell.x_max, cell.y_min, cell.y_max) == (0.0, 20.0, 0.0, 10.0)
    assert segments == snapshot


def test_b3_wide_short_cell_uses_b1_inline_full_height_without_049_distortion():
    # 宽矮柱配筋表数据格 67×8mm，原 width_factor=0.70，严禁二次连乘压成 0.49！
    cell = ClosedCellBounds(0.0, 67.0, 0.0, 8.0)
    plan = plan_closed_cell_bilingual(
        "7.000~屋面",
        "7.000~TOITURE",
        cell,
        orig_height=3.0,
        orig_width_factor=0.70,
        entity_type="ATTRIB",
    )
    assert plan.strategy == "b1_inline"
    assert math.isclose(plan.source_height, 3.0, abs_tol=1e-6)
    assert math.isclose(plan.translation_height, 3.0, abs_tol=1e-6)
    assert len(plan.slots) == 1
    slot = plan.slots[0]
    assert 0.72 <= slot.width_factor <= 0.85
    assert slot.width_factor > 0.65  # 绝不被压成 0.49 畸变细条
    assert slot.xdata_marker == MARK_COMBINED
    assert slot.estimated_width <= cell.width


def test_b3_square_narrow_cell_reanchors_to_center_equal_height_zero_overflow():
    # 典型图签方窄格 20×10mm，中心重锚定对称等大双行，0 破框。
    cell = ClosedCellBounds(100.0, 120.0, 50.0, 60.0)
    plan = plan_closed_cell_bilingual(
        "专业",
        "SPÉCIALITÉ",
        cell,
        orig_height=3.0,
        orig_width_factor=0.70,
        entity_type="TEXT",
    )
    assert plan.strategy == "b2_symmetric_2line"
    assert plan.reanchored_to_center is True
    assert plan.fits_cell is True
    assert plan.micro_cell_warning is None
    assert math.isclose(plan.source_height, plan.translation_height, abs_tol=1e-6)
    assert len(plan.slots) == 2
    for slot in plan.slots:
        assert math.isclose(slot.local_x, cell.x_mid, abs_tol=1e-6)
        assert slot.halign == 1 and slot.valign == 2
        assert slot.width_factor >= 0.68
        left, right, bottom, top = slot.obb.local_bounds()
        assert left >= cell.x_min - 1e-6
        assert right <= cell.x_max + 1e-6
        assert bottom >= cell.y_min - 1e-6
        assert top <= cell.y_max + 1e-6


def test_b3_balanced_3line_and_attrib_companion_plan():
    # 中等格内长多词法文译文：2 行受宽限制偏小，平衡拆 3 行显著放大等大字高。
    cell = ClosedCellBounds(0.0, 26.0, 0.0, 14.0)
    plan = plan_closed_cell_bilingual(
        "项目负责人",
        "CHEF DE PROJET PRINCIPAL",
        cell,
        orig_height=3.5,
        entity_type="ATTRIB",
    )
    assert plan.strategy == "b2w_balanced_3line"
    assert len(plan.slots) == 3
    assert plan.source_height >= 1.85
    assert math.isclose(plan.source_height, plan.translation_height, abs_tol=1e-6)
    assert plan.attrib_keep_original_for_source is True
    assert plan.slots[0].entity_action == "update_attrib"
    assert plan.slots[0].xdata_marker == MARK_SCALED
    assert all(s.entity_action == "add_companion_text" and s.xdata_marker == MARK_ADDED for s in plan.slots[1:])
    for slot in plan.slots:
        left, right, bottom, top = slot.obb.local_bounds()
        assert left >= cell.x_min - 1e-6 and right <= cell.x_max + 1e-6
        assert bottom >= cell.y_min - 1e-6 and top <= cell.y_max + 1e-6


def test_b3_micro_cell_locks_180mm_floor_with_warning():
    # 极值微格（高 4.6mm，长译文无法走 B1 同行），锁定 1.80mm 可读底线并告警。
    cell = ClosedCellBounds(0.0, 24.0, 0.0, 4.6)
    plan = plan_closed_cell_bilingual(
        "混凝土等级",
        "CLASSE DE BÉTON STRUCTUREL",
        cell,
        orig_height=3.5,
    )
    assert plan.strategy == "b3_micro_floor"
    assert math.isclose(plan.source_height, 1.80, abs_tol=1e-6)
    assert math.isclose(plan.translation_height, 1.80, abs_tol=1e-6)
    assert plan.micro_cell_warning is not None and "1.80" in plan.micro_cell_warning
    assert plan.fits_cell is False


def test_b3_display_mode_translation_first():
    wide_cell = ClosedCellBounds(0.0, 80.0, 0.0, 8.0)
    inline_plan = plan_closed_cell_bilingual(
        "屋面", "TOITURE", wide_cell, orig_height=3.0, display_mode="translation_first",
    )
    assert inline_plan.strategy == "b1_inline"
    assert inline_plan.slots[0].text == "TOITURE / 屋面"

    narrow_cell = ClosedCellBounds(0.0, 20.0, 0.0, 10.0)
    stacked_plan = plan_closed_cell_bilingual(
        "专业", "SPÉCIALITÉ", narrow_cell, orig_height=3.0, display_mode="translation_first",
    )
    assert stacked_plan.slots[0].role == "translation"
    assert stacked_plan.slots[1].role == "source"
    assert stacked_plan.slots[0].local_y > stacked_plan.slots[1].local_y


# ── 3. 局部标注 C3 零多余引线 + 阵列锁定 + 90=3 断线让字 ─────────────────────────


def test_optical_bilingual_size_presets():
    assert optical_bilingual_size(2.5, target_is_cjk=True) == pytest.approx((2.375, 0.85))
    assert optical_bilingual_size(2.5, target_is_cjk=True, tight=True) == pytest.approx((2.375, 0.78))
    assert optical_bilingual_size(2.5, target_is_cjk=False) == pytest.approx((2.375, 0.90))


def test_c3_seven_span_horizontal_array_above_flush_zero_leaders_with_bg_mask():
    # 复现三轮核心场景：7 跨水平阵列 Chap T8e=15 Sup，正下方紧贴免译 L=2.20m，上方有背景配筋虚线。
    h = 0.22
    callouts: list[CalloutItem] = []
    exempt_labels: list[OrientedBox] = []
    for i in range(7):
        x = i * 2.75
        src_obb = OrientedBox(cx=x, cy=10.0, width=1.80, height=h, rotation_deg=0.0)
        callouts.append(CalloutItem(
            callout_id=f"span_{i}",
            source_text="Chap T8e=15 Sup",
            translated_text="支座负筋 T8@150 上",
            source_obb=src_obb,
            source_layer="ferraillage",
        ))
        # 紧贴正下方（基线距 0.99H，零竖向空隙）的免译短副标 L=2.20m
        exempt_labels.append(OrientedBox(cx=x, cy=10.0 - 0.99 * h, width=1.00, height=0.20, rotation_deg=0.0))

    # 穿过上方区域的水平/竖向背景虚线（配筋线）——绝不能诱发跳出画引线！
    bg_segments = [
        (-2.0, 10.28, 20.0, 10.28),
        (-2.0, 10.32, 20.0, 10.32),
        *((i * 2.75 + 0.15, 8.0, i * 2.75 + 0.15, 12.0) for i in range(7)),
    ]
    obstacles = CalloutObstacles(
        exempt_text_obstacles=exempt_labels,
        background_segments=bg_segments,
    )

    placements = plan_local_callout_bilingual(callouts, obstacles)
    assert len(placements) == 7

    ys = [p.obb.cy for p in placements]
    for p in placements:
        assert p.tier == 1
        assert p.slot == "above_flush"
        assert p.array_locked is True
        assert p.has_leader is False
        assert p.leader_points == ()
        assert p.use_background_mask is True
        assert p.mask_flags == MTEXT_BG_MASK_DRAWING_COLOR == 3
        assert math.isclose(p.mask_border_offset, MTEXT_BG_MASK_BORDER_OFFSET, abs_tol=1e-6)
        assert p.crossed_background_count >= 1
        assert p.target_layer == "ferraillage_TRANS"
    # 7 跨水平完全齐平
    assert max(ys) - min(ys) < 1e-6

    # 校验全部文字（原文 + 免译 + 译文）两两零重叠
    all_boxes = [c.source_obb for c in callouts] + exempt_labels + [p.obb for p in placements]
    for i in range(len(all_boxes)):
        for j in range(i + 1, len(all_boxes)):
            assert not all_boxes[i].intersects(all_boxes[j]), f"意外叠字: {i} vs {j}"


def test_c3_below_companion_skips_adjacent_exempt_label_zero_leader():
    h = 0.25
    src_obb = OrientedBox(cx=5.0, cy=5.0, width=2.0, height=h, rotation_deg=0.0)
    companion = OrientedBox(cx=5.0, cy=5.0 - 1.0 * h, width=1.1, height=0.22, rotation_deg=0.0)
    # 封堵上方、右侧、左侧，仅保留 companion 正下方净空。
    blockers = [
        OrientedBox(cx=5.0, cy=5.0 + 1.15 * h, width=2.4, height=h),
        OrientedBox(cx=5.0 + 1.0 + 0.35 * h + 0.8, cy=5.0, width=1.6, height=h),
        OrientedBox(cx=5.0 - 1.0 - 0.35 * h - 0.8, cy=5.0, width=1.6, height=h),
    ]
    obstacles = CalloutObstacles(
        text_obstacles=blockers,
        exempt_text_obstacles=[companion],
    )
    placements = plan_local_callout_bilingual(
        [CalloutItem("c1", "Chap T8e=15 Sup", "支座负筋", src_obb)],
        obstacles,
    )
    p = placements[0]
    assert p.tier == 1
    assert p.slot == "below_companion"
    assert p.has_leader is False
    assert p.use_background_mask is False
    assert p.mask_flags == 0
    assert not p.obb.intersects(companion)
    assert p.obb.cy < companion.cy


def test_c3_dimension_and_table_lines_hard_veto():
    h = 1.0
    src_obb = OrientedBox(cx=0.0, cy=0.0, width=4.0, height=h, rotation_deg=0.0)
    # 尺寸线横穿 above_flush，表格格线横穿 below_flush，右侧完全畅通。
    obstacles = CalloutObstacles(
        dimension_segments=[(-5.0, 1.2, 5.0, 1.2)],
        table_segments=[(-5.0, -1.2, 5.0, -1.2)],
    )
    placements = plan_local_callout_bilingual(
        [CalloutItem("c_dim", "POTEAU", "框架柱", src_obb)],
        obstacles,
    )
    p = placements[0]
    assert p.tier == 1
    assert p.slot == "right_inline"
    assert p.has_leader is False
    assert not p.obb.intersects_segment(-5.0, 1.2, 5.0, 1.2)
    assert not p.obb.intersects_segment(-5.0, -1.2, 5.0, -1.2)


def test_c3_tier2_near_slide_without_leader():
    h = 1.0
    src_obb = OrientedBox(cx=0.0, cy=0.0, width=3.0, height=h, rotation_deg=0.0)
    # 仅精准挡住 Tier 1 四个紧贴正槽位，但在正上方偏右 +1.4H 处留有开阔净空。
    blockers = [
        OrientedBox(cx=-0.3, cy=1.25, width=1.6, height=0.8),  # 挡 above_flush 中心
        OrientedBox(cx=0.0, cy=-1.25, width=5.0, height=0.8),  # 挡 below_flush
        OrientedBox(cx=3.0, cy=0.0, width=2.2, height=1.2),    # 挡 right_inline
        OrientedBox(cx=-3.0, cy=0.0, width=2.2, height=1.2),   # 挡 left_inline
    ]
    placements = plan_local_callout_bilingual(
        [CalloutItem("c_t2", "VOILE", "剪力墙", src_obb)],
        CalloutObstacles(text_obstacles=blockers),
    )
    p = placements[0]
    assert p.tier == 2
    assert p.has_leader is False
    assert p.displacement_ratio <= 1.80 + 1e-6
    for blk in blockers:
        assert not p.obb.intersects(blk)


def test_c3_tier3_subtle_leader_only_when_completely_surrounded():
    h = 1.0
    src_obb = OrientedBox(cx=0.0, cy=0.0, width=3.0, height=h, rotation_deg=0.0)
    # 在四周 2.6H 范围内铺满文字墙彻底堵死 Tier 1 和 Tier 2，仅外围 >3.0H 有净空。
    blockers = [
        OrientedBox(cx=0.0, cy=1.7, width=10.0, height=2.2),
        OrientedBox(cx=0.0, cy=-1.7, width=10.0, height=2.2),
        OrientedBox(cx=3.5, cy=0.0, width=3.6, height=5.0),
        OrientedBox(cx=-3.5, cy=0.0, width=3.6, height=5.0),
    ]
    placements = plan_local_callout_bilingual(
        [CalloutItem("c_t3", "LONGRINE", "基础拉梁", src_obb)],
        CalloutObstacles(text_obstacles=blockers),
    )
    p = placements[0]
    assert p.tier == 3
    assert p.slot == "tier3_leader"
    assert p.has_leader is True
    assert p.displacement_ratio > 3.0
    assert len(p.leader_points) >= 2
    assert not p.obb.intersects(src_obb)
    for blk in blockers:
        assert not p.obb.intersects(blk)


def test_c3_vertical_90deg_callout_respects_rotation():
    h = 0.20
    src_obb = OrientedBox(cx=10.0, cy=20.0, width=1.4, height=h, rotation_deg=90.0)
    placements = plan_local_callout_bilingual(
        [CalloutItem("c_v", "V1 ep20", "剪力墙 V1 厚20", src_obb)],
        CalloutObstacles(),
    )
    p = placements[0]
    assert p.tier == 1
    assert p.has_leader is False
    assert math.isclose(p.obb.rotation_deg, 90.0, abs_tol=1e-6)
    assert not p.obb.intersects(src_obb)


# ── 4. 伴生图层清洗、APPID 注册幂等性与 MTEXT / LEADER DXF 构建 ─────────────────


def test_sanitize_companion_layer_name_rules():
    assert sanitize_companion_layer_name("ferraillage") == "ferraillage_TRANS"
    # 非法 DXF 字符清洗为 _
    cleaned = sanitize_companion_layer_name('DM<Txt>:wall/a\\b"c;d?e*f=g`h')
    assert cleaned.endswith("_TRANS")
    assert all(ch not in cleaned for ch in '<>/\\":;?*|= `')
    # XREF 图层含 | 直接回落统一图层
    assert sanitize_companion_layer_name("XREF_PLAN|TXT_WALL") == UNIFIED_TRANSLATION_LAYER
    # 统一模式
    assert sanitize_companion_layer_name("WALL", mode="unified") == UNIFIED_TRANSLATION_LAYER
    # R12 (AC1009) 超 31 字符安全截断 + 4 位哈希 + _TRANS
    long_r12 = sanitize_companion_layer_name(
        "SUPER_LONG_STRUCTURAL_REBAR_LAYER_NAME_2026",
        dxf_version="AC1009",
    )
    assert len(long_r12) <= 31
    assert long_r12.endswith("_TRANS")
    # 同一输入确定性一致；不同长前缀靠 4 位哈希防撞名
    long_r12_other = sanitize_companion_layer_name(
        "SUPER_LONG_STRUCTURAL_REBAR_LAYER_NAME_2027",
        dxf_version="AC1009",
    )
    assert len(long_r12_other) <= 31
    assert long_r12 != long_r12_other
    # R2000+ (AC1027) 允许 255 字符，50 字符不截断，300 字符安全截断 <= 255
    medium_r2000 = sanitize_companion_layer_name("A" * 50, dxf_version="AC1027")
    assert medium_r2000 == "A" * 50 + "_TRANS"
    huge_r2000 = sanitize_companion_layer_name("B" * 300, dxf_version="AC1027")
    assert len(huge_r2000) <= 255 and huge_r2000.endswith("_TRANS")
    # 已有同名 *_TRANS 时追加 _XLT 避让
    avoided = sanitize_companion_layer_name("WALL", existing_layers={"wall_trans"})
    assert avoided == "WALL_TRANS_XLT"


def test_ensure_appid_registered_is_idempotent_and_handles_empty_table():
    records = _minimal_dxf_tables(include_appid_template=True)
    handles = HandleAllocator(records)
    assert ensure_appid_registered(records, handles) is True
    handles.finish()

    def count_appids(recs: list[DxfRecord]) -> int:
        return sum(1 for r in recs if r.code == 2 and r.value.strip().upper() == APP_NAME)

    assert count_appids(records) == 1
    snapshot = list(records)
    # 二次调用严格幂等：不新增记录、不推进句柄。
    assert ensure_appid_registered(records) is True
    assert records == snapshot
    assert count_appids(records) == 1

    # 空 APPID 表也能安全注册
    empty_appid_records = _minimal_dxf_tables(include_appid_template=False)
    assert ensure_appid_registered(empty_appid_records) is True
    assert count_appids(empty_appid_records) == 1


def test_ensure_companion_layer_and_build_bilingual_mtext_and_leader():
    records = _minimal_dxf_tables()
    handles = HandleAllocator(records)
    assert ensure_appid_registered(records, handles) is True
    assert ensure_companion_layer(
        records,
        handles,
        "ferraillage_TRANS",
        true_color=DEFAULT_LAYER_TRUE_COLOR,
        lineweight=DEFAULT_LAYER_LINEWEIGHT,
    ) is True
    # 幂等二次调用不重复建层
    assert ensure_companion_layer(records, handles, "ferraillage_TRANS") is True

    layer_names = [r.value for r in records if r.code == 2 and r.value == "ferraillage_TRANS"]
    assert len(layer_names) == 1
    assert any(r.code == 420 and r.value == str(DEFAULT_LAYER_TRUE_COLOR) for r in records)
    assert any(r.code == 370 and r.value == str(DEFAULT_LAYER_LINEWEIGHT) for r in records)

    mtext = build_bilingual_mtext_records(
        "剪力墙 V1 厚20",
        x=10.0,
        y=20.0,
        height=0.22,
        layer="ferraillage_TRANS",
        handle=handles.next(),
        rotation_deg=90.0,
        attachment_point=5,
        width_factor=0.85,
        use_background_mask=True,
        true_color=DEFAULT_LAYER_TRUE_COLOR,
        lineweight=DEFAULT_LAYER_LINEWEIGHT,
    )
    by_code = {r.code: r.value for r in mtext}
    assert by_code[0] == "MTEXT"
    assert by_code[8] == "ferraillage_TRANS"
    assert by_code[1].startswith("\\W0.85;")
    assert by_code[90] == "3"
    assert by_code[45] == "1.15"
    assert by_code[420] == str(DEFAULT_LAYER_TRUE_COLOR)
    assert by_code[370] == str(DEFAULT_LAYER_LINEWEIGHT)
    assert read_marker(mtext[1:]) == (MARK_ADDED, "")

    # 构建出的 MTEXT 经 resolve_dxf_text_geometry 往返解析角度与宽比完全一致
    geom = resolve_dxf_text_geometry(mtext)
    assert math.isclose(geom.rotation_deg, 90.0, abs_tol=1e-6)
    assert math.isclose(geom.width_factor, 0.85, abs_tol=1e-6)

    # 关闭遮罩时不写 90/45 组码
    plain_mtext = build_bilingual_mtext_records(
        "框架柱", x=0.0, y=0.0, height=2.5, layer="WALL_TRANS", use_background_mask=False,
    )
    assert all(r.code not in {90, 45} for r in plain_mtext)

    # Tier 3 极细引线实体
    leader = build_bilingual_leader_records(
        [(0.0, 0.0), (1.0, 2.0), (2.0, 2.0)],
        layer="ferraillage_TRANS",
        handle=handles.next(),
        true_color=DEFAULT_LAYER_TRUE_COLOR,
        lineweight=DEFAULT_LAYER_LINEWEIGHT,
    )
    assert leader[0].value == "LEADER"
    assert any(r.code == 71 and r.value == "0" for r in leader)
    assert any(r.code == 370 and r.value == "18" for r in leader)
    assert read_marker(leader[1:]) == (MARK_ADDED, "")

    # 写进 ENTITIES 后，restore_previous_run 能 100% 干净删除新增的 MTEXT 与 LEADER
    ent_end = next(i for i, r in enumerate(records) if r.code == 0 and r.value == "ENDSEC" and i > 20)
    records[ent_end:ent_end] = [*mtext, *leader]
    handles.finish()
    removed = restore_previous_run(records)
    assert removed == 2
    assert not any(r.code == 0 and r.value in {"MTEXT", "LEADER"} for r in records)


def test_c3_multiline_mtext_uses_glyph_height_wraps_to_ref_width_and_keeps_para_breaks(tmp_path, monkeypatch):
    """默认开关下（cad_layout_core=0），多行 MTEXT 走 C3 时保持原单行字高、按 41 折行并保留 \\P 换行。"""
    from core.formats.cad.cad_translation import (
        CadPipelineOptions,
        CadTextRun,
        CadTextUnit,
        CadTranslationPipeline,
        _parse_dxf,
        _translated_plain,
    )

    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "0")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "0")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_TARGET_LANGUAGE_CHECK", "0")

    # 1) _translated_plain 保留 \P 段落换行，但非 \P 分隔（如 \S 堆叠）仍以空格拼接。
    para_raw = "1. First clause text\\P2. Second clause text\\P3. Third clause text"
    p1 = para_raw.index("\\P")
    p2 = para_raw.index("\\P", p1 + 2)
    para_unit = CadTextUnit(
        unit_id="u1",
        entity_type="MTEXT",
        record_indices=(0,),
        original=para_raw,
        plain_text="1. First clause text 2. Second clause text 3. Third clause text",
        runs=(
            CadTextRun(0, p1, "1. First clause text"),
            CadTextRun(p1 + 2, p2, "2. Second clause text"),
            CadTextRun(p2 + 2, len(para_raw), "3. Third clause text"),
        ),
    )
    joined_para = _translated_plain(
        para_unit,
        {
            "1. First clause text": "1. 第一条说明内容",
            "2. Second clause text": "2. 第二条说明内容",
            "3. Third clause text": "3. 第三条说明内容",
        },
    )
    assert joined_para == "1. 第一条说明内容\n2. 第二条说明内容\n3. 第三条说明内容"

    stack_raw = "\\SUpper^Lower;"
    stack_unit = CadTextUnit(
        unit_id="u2",
        entity_type="MTEXT",
        record_indices=(0,),
        original=stack_raw,
        plain_text="Upper Lower",
        runs=(
            CadTextRun(2, 7, "Upper"),
            CadTextRun(8, 13, "Lower"),
        ),
    )
    assert _translated_plain(stack_unit, {"Upper": "上", "Lower": "下"}) == "上 下"

    # 2) 端到端 DXF：10 段多行 MTEXT（40=280, 41=12000）+ 1 条普通单行 TEXT（40=280）。
    src_note = (
        "1. Verify anchor bolt alignment before pouring concrete foundation.\\P"
        "2. All steel members shall conform to structural grade S355.\\P"
        "3. Apply two coats of anti-corrosion primer on site welds.\\P"
        "4. Check column verticality within tolerance after tightening.\\P"
        "5. Inspect base plate grout thickness prior to load transfer."
    )
    dxf_lines = [
        "0", "SECTION", "2", "HEADER", "9", "$ACADVER", "1", "AC1027", "0", "ENDSEC",
        "0", "SECTION", "2", "TABLES",
        "0", "TABLE", "2", "STYLE", "70", "1",
        "0", "STYLE", "2", "STANDARD", "70", "0", "40", "0.0", "41", "1.0", "50", "0.0", "71", "0", "42", "2.5", "3", "txt.shx", "4", "",
        "0", "ENDTAB",
        "0", "TABLE", "2", "LAYER", "70", "1",
        "0", "LAYER", "2", "0", "70", "0", "62", "7", "6", "CONTINUOUS",
        "0", "ENDTAB",
        "0", "TABLE", "2", "APPID", "70", "1",
        "0", "APPID", "2", "ACAD", "70", "0",
        "0", "ENDTAB",
        "0", "ENDSEC",
        "0", "SECTION", "2", "ENTITIES",
        # 多行说明 MTEXT（40=280, 41=12000）
        "0", "MTEXT", "5", "101", "100", "AcDbEntity", "8", "0", "100", "AcDbMText",
        "10", "0.0", "20", "30000.0", "30", "0.0", "40", "280.0", "41", "12000.0",
        "71", "1", "72", "5", "1", src_note, "7", "STANDARD",
        # 远处独立单行标签 TEXT（40=280）
        "0", "TEXT", "5", "102", "100", "AcDbEntity", "8", "0", "100", "AcDbText",
        "10", "80000.0", "20", "30000.0", "30", "0.0", "40", "280.0",
        "1", "STEEL COLUMN", "7", "STANDARD", "100", "AcDbText",
        "0", "ENDSEC", "0", "EOF",
    ]
    src_path = tmp_path / "multiline_c3.dxf"
    out_path = tmp_path / "multiline_c3_out.dxf"
    src_path.write_text("\n".join(dxf_lines) + "\n", encoding="utf-8")

    zh_map = {
        "1. Verify anchor bolt alignment before pouring concrete foundation.": "1. 浇筑混凝土基础前应复核地脚螺栓轴线位置与标高偏差是否满足施工图纸要求。",
        "2. All steel members shall conform to structural grade S355.": "2. 全部主次钢结构构件材质均应符合设计规定的结构钢牌号及相关力学性能标准。",
        "3. Apply two coats of anti-corrosion primer on site welds.": "3. 现场焊缝验收合格并清理焊渣后应及时涂刷两道防锈底漆确保防腐层连续完整。",
        "4. Check column verticality within tolerance after tightening.": "4. 高强螺栓终拧完成后应复测钢柱垂直度并确认偏差控制在允许范围以内。",
        "5. Inspect base plate grout thickness prior to load transfer.": "5. 柱脚底板二次灌浆层厚度及密实度验收合格后方可进行后续荷载传递施工。",
        "STEEL COLUMN": "钢柱",
    }

    def fake_translator(texts, _glossary, **_kwargs):
        return {t: zh_map.get(t, t) for t in texts}

    pipeline = CadTranslationPipeline(converter=None, translator=fake_translator, trust_translations=True)
    pipeline.translate_file(
        src_path,
        out_path,
        options=CadPipelineOptions(
            source_lang="en",
            target_lang="zh",
            display_mode="source_first",
            bilingual_v3=True,
            notes_layout_mode="auto",
            keep_work_dxf=False,
        ),
    )

    out_records = _parse_dxf(out_path.read_text(encoding="utf-8"))
    added_entities: list[tuple[dict[int, str], str]] = []
    idx = 0
    while idx < len(out_records):
        if out_records[idx].code == 0 and out_records[idx].value.strip().upper() == "MTEXT":
            end = idx + 1
            while end < len(out_records) and out_records[end].code != 0:
                end += 1
            body = out_records[idx + 1:end]
            handle = next((r.value.strip().upper() for r in body if r.code == 5), "")
            if handle != "101":
                fields: dict[int, str] = {}
                raw_parts: list[str] = []
                for r in body:
                    if r.code == 101 or r.code >= 1000:
                        break
                    if r.code in (1, 3):
                        raw_parts.append(r.value)
                    else:
                        fields.setdefault(r.code, r.value)
                added_entities.append((fields, "".join(raw_parts)))
            idx = end
        else:
            idx += 1

    assert len(added_entities) == 2
    # 按字符长度区分多行说明译文与单行标签译文
    added_entities.sort(key=lambda pair: len(pair[1]))
    label_fields, label_raw = added_entities[0]
    note_fields, note_raw = added_entities[1]

    # 单行标签：完全维持原有 C3 行为（40=0.95*280=266、41=0.0、71=5）
    assert math.isclose(float(label_fields[40]), 280.0 * 0.95, rel_tol=1e-4)
    assert math.isclose(float(label_fields[41]), 0.0, abs_tol=1e-6)
    assert int(label_fields[71]) == 5
    assert "\\P" not in label_raw

    # 多行说明：字高保持接近原单行字高（266，而非 ~2500+ 盒高），写回原 41=12000，保留 \P 换行
    assert math.isclose(float(note_fields[40]), 280.0 * 0.95, rel_tol=1e-4)
    assert math.isclose(float(note_fields[41]), 12000.0, rel_tol=1e-4)
    assert int(note_fields[71]) == 1
    assert note_raw.count("\\P") >= 4


def test_c3_single_line_callout_placement_unchanged_with_char_height():
    """传入与 source_obb.height 一致的 char_height 时，单行标注排布与旧调用逐字段一致。"""
    h = 2.5
    src_obb = OrientedBox(cx=10.0, cy=20.0, width=14.0, height=h, rotation_deg=0.0)
    obs = CalloutObstacles(background_segments=[(0.0, 22.0, 30.0, 22.0)])
    p_old = plan_local_callout_bilingual(
        [CalloutItem("c1", "POTEAU", "框架柱", src_obb, source_layer="TXT")],
        obs,
    )[0]
    p_new = plan_local_callout_bilingual(
        [CalloutItem("c1", "POTEAU", "框架柱", src_obb, source_layer="TXT", char_height=h, wrap_width=0.0)],
        obs,
    )[0]
    assert p_new == p_old
    assert p_new.ref_width == 0.0
    assert p_new.attachment_point == 5
