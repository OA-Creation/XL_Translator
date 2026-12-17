"""Tests for ``core.cad_notes_layout`` (DWG 设计说明聚类、四模式试排评分与正交外迁引擎)."""

from __future__ import annotations

import pytest

from core.formats.cad.cad_layout import estimate_text_width
from core.formats.cad.cad_notes_layout import (
    BlockSpaceContext,
    CandidateRect,
    NoteBlock,
    NoteClause,
    NotesLayoutConfig,
    NoteTextItem,
    cad_display_text,
    cluster_note_blocks,
    estimate_cad_text_width,
    normalize_outside_order,
    plan_bilingual_note_blocks,
    wrap_cad_text,
)


def _make_text_item(
    entity_id: int,
    text: str,
    x: float,
    top: float,
    *,
    height: float = 0.40,
    width_factor: float = 0.70,
    font_class: str = "shx",
    rotation: float = 0.0,
    container: tuple[str, str] = ("SPACE", "0"),
    width: float | None = None,
) -> NoteTextItem:
    est_w = width if width is not None else max(estimate_cad_text_width(text, height, width_factor, font_class), height)
    return NoteTextItem(
        entity_id=entity_id,
        text=text,
        left=x,
        right=x + est_w,
        bottom=top - height,
        top=top,
        height=height,
        width_factor=width_factor,
        rotation=rotation,
        container=container,
        font_class=font_class,
    )


def _make_block(
    block_id: str,
    clauses_data: list[tuple[str, str]],
    *,
    title: tuple[str, str] = ("设计说明:", "NOTES DE CONCEPTION :"),
    height: float = 0.40,
    width_factor: float = 0.70,
    font_class: str = "shx",
    bbox: tuple[float, float, float, float] = (0.0, 12.0, 0.0, 10.0),
    block_ref_count: int = 1,
    kv_indices: set[int] | None = None,
) -> NoteBlock:
    kv_set = kv_indices or set()
    clauses: list[NoteClause] = []
    entity_ids: list[int] = [1]
    for idx, (src, tr) in enumerate(clauses_data):
        eid = idx + 2
        entity_ids.append(eid)
        is_kv = idx in kv_set
        clauses.append(
            NoteClause(
                index=idx,
                source_text=src,
                translated_text=tr,
                entity_ids=(eid,),
                bbox=(bbox[0], bbox[1], bbox[3] - (idx + 1) * height * 1.8, bbox[3] - idx * height * 1.8),
                clause_number=idx + 1,
                is_kv_dotted=is_kv,
                kv_key=src.split(":")[0] if is_kv and ":" in src else "",
                kv_value=src.split()[-1] if is_kv else "",
            )
        )
    return NoteBlock(
        block_id=block_id,
        container=("BLOCK", "SHARED_NOTES") if block_ref_count > 1 else ("SPACE", "0"),
        rotation=0.0,
        dominant_height=height,
        dominant_width_factor=width_factor,
        font_class=font_class,
        bbox=bbox,
        title_text=title[0],
        title_translated=title[1],
        title_entity_ids=(1,),
        clauses=tuple(clauses),
        entity_ids=tuple(entity_ids),
        block_ref_count=block_ref_count,
    )


# ── 1. CAD 控制码计宽与原子折行 ───────────────────────────────────


def test_cad_control_codes_width_and_atomic_wrapping() -> None:
    h, wf = 0.40, 0.85
    # %%132 钢筋符号应按 1 个渲染符号计宽（与 %%c 等宽），绝非按 5 个字符计宽
    w_rebar = estimate_cad_text_width("2%%13216", h, wf, "hershey")
    w_diam = estimate_cad_text_width("2%%c16", h, wf, "hershey")
    w_raw_literal = estimate_text_width("2%%13216", h, wf, "hershey")
    assert w_rebar == pytest.approx(w_diam)
    assert w_rebar < w_raw_literal * 0.65

    # %%P0.00 应按 5 个渲染符号计宽（与 ±0.00 相等），而非 7 字符
    w_pm = estimate_cad_text_width("%%P0.00", h, wf, "shx")
    w_pm_direct = estimate_cad_text_width("±0.00", h, wf, "shx")
    assert w_pm == pytest.approx(w_pm_direct)

    # %%U 纯下划线开关应为零宽度
    assert cad_display_text("%%U主筋保护层%%U") == "主筋保护层"
    assert estimate_cad_text_width("%%U主筋保护层%%U", h, wf, "shx") == pytest.approx(
        estimate_cad_text_width("主筋保护层", h, wf, "shx")
    )

    # 折行时严禁将 %%132 或 \U+00B2 控制码从中间切断
    sample = "基础底部受力主筋采用 2%%13216@150 双向拉通配置，标高 %%P0.000 处加设构造钢筋。"
    lines, _widest = wrap_cad_text(sample, max_width=4.0, height=h, width_factor=0.70, font_class="shx")
    assert len(lines) >= 2
    joined = "".join(lines)
    assert "%%132" in joined
    assert "%%P" in joined
    for line in lines:
        assert not line.endswith("%")
        assert not line.endswith("%%1")
        assert not line.endswith("%%13")


# ── 2. 单行 TEXT 聚类、续行合并消断词、连续双栏合并、防误聚 ────────


def test_cluster_note_blocks_merges_zh_and_latin_continuations() -> None:
    h = 0.40
    pitch = 0.78
    y0 = 100.0
    zh_lines = [
        ("独立基础设计说明:", 0.0),
        ("1. 本工程基础混凝土强度等级采用C30，垫层采用C15素混凝土。", 0.0),
        ("2. 基坑开挖前应查明周边既有管线及相邻建筑基础，评估有无不利影", 0.0),
        ("响，非自然放坡区段应按专项支护方案施工。", 0.45),  # 缩进续行，消除「不利影 / 响」词中断裂
        ("3. 基底验收合格后应及时浇筑混凝土垫层，严禁扰动持力层原状土。", 0.0),
    ]
    items = [
        _make_text_item(i + 1, txt, 10.0 + indent, y0 - i * pitch, height=h)
        for i, (txt, indent) in enumerate(zh_lines)
    ]

    # 同图另一处法文说明块（拉丁语续行应补单空格）
    fr_lines = [
        ("GENERAL NOTES:", 0.0),
        ("1. Concrete grade shall be C25/30 for all structural", 0.0),
        ("elements exposed to ground moisture.", 0.35),
        ("2. Minimum reinforcement cover is 50mm against blinding concrete.", 0.0),
        ("3. Verify bearing capacity on site prior to pouring.", 0.0),
    ]
    for j, (txt, indent) in enumerate(fr_lines):
        items.append(
            _make_text_item(
                100 + j,
                txt,
                50.0 + indent,
                y0 - j * pitch,
                height=h,
                width_factor=0.85,
                font_class="hershey",
            )
        )

    blocks = cluster_note_blocks(items)
    assert len(blocks) == 2

    zh_block = next(b for b in blocks if "独立基础" in b.title_text)
    assert zh_block.title_text == "独立基础设计说明:"
    assert len(zh_block.clauses) == 3
    assert "不利影响，非自然放坡" in zh_block.clauses[1].source_text
    assert "不利影 响" not in zh_block.clauses[1].source_text
    assert zh_block.clauses[1].line_count == 2
    assert zh_block.clauses[1].entity_ids == (3, 4)

    fr_block = next(b for b in blocks if "GENERAL NOTES" in b.title_text)
    assert len(fr_block.clauses) == 3
    assert "structural elements exposed" in fr_block.clauses[0].source_text


def test_cluster_merges_adjacent_sequential_two_columns() -> None:
    h = 0.40
    pitch = 0.80
    y0 = 200.0
    items: list[NoteTextItem] = [
        _make_text_item(1, "板设计说明:", 10.0, y0, height=h),
    ]
    # 左栏 1..6
    for n in range(1, 7):
        items.append(
            _make_text_item(
                10 + n,
                f"{n}. 楼板混凝土强度等级及配筋构造按规范要求执行第{n}条。",
                10.0,
                y0 - n * pitch,
                height=h,
                width=11.0,
            )
        )
    # 右栏紧邻，编号连续 7..12
    for idx, n in enumerate(range(7, 13)):
        items.append(
            _make_text_item(
                20 + n,
                f"{n}. 现浇板开洞边长大于300mm时应按图加设加强钢筋第{n}条。",
                24.0,
                y0 - (idx + 1) * pitch,
                height=h,
                width=11.0,
            )
        )

    blocks = cluster_note_blocks(items)
    assert len(blocks) == 1
    blk = blocks[0]
    assert blk.column_count_original == 2
    assert blk.title_text == "板设计说明:"
    assert len(blk.clauses) == 12
    assert [c.clause_number for c in blk.clauses] == list(range(1, 13))


def test_cluster_rejects_table_grid_lines_and_non_note_callouts() -> None:
    h = 0.40
    pitch = 0.80
    y0 = 50.0
    # 1) 表格格线隔断的 5 行文字：绝不聚类为设计说明
    table_items = [
        _make_text_item(i + 1, f"{i + 1}. 构件编号及混凝土强度等级明细行数据内容。", 10.0, y0 - i * pitch, height=h, width=12.0)
        for i in range(5)
    ]
    horizontal_grid_lines = [
        (9.5, y0 - (i + 0.75) * pitch, 23.0, y0 - (i + 0.75) * pitch)
        for i in range(4)
    ]
    assert cluster_note_blocks(table_items, segments=horizontal_grid_lines) == []

    # 2) 外围闭合框线（行间无水平格线）不应阻断正常聚类
    outer_box_lines = [
        (9.0, y0 + 0.5, 24.0, y0 + 0.5),
        (9.0, y0 - 5 * pitch - 0.5, 24.0, y0 - 5 * pitch - 0.5),
        (9.0, y0 - 5 * pitch - 0.5, 9.0, y0 + 0.5),
        (24.0, y0 - 5 * pitch - 0.5, 24.0, y0 + 0.5),
    ]
    assert len(cluster_note_blocks(table_items, segments=outer_box_lines)) == 1

    # 3) 轴号、短构件标号、纯配筋标注绝不误聚为设计说明
    noise_items = [
        _make_text_item(101, "A", 0.0, 20.0, height=h),
        _make_text_item(102, "B", 0.0, 19.2, height=h),
        _make_text_item(103, "C", 0.0, 18.4, height=h),
        _make_text_item(104, "D", 0.0, 17.6, height=h),
        _make_text_item(201, "KL1(2) 300x600", 20.0, 20.0, height=h),
        _make_text_item(202, "KL2(3) 300x700", 20.0, 19.2, height=h),
        _make_text_item(203, "KL3(4) 300x650", 20.0, 18.4, height=h),
        _make_text_item(204, "KL4(2) 300x500", 20.0, 17.6, height=h),
        _make_text_item(301, "2%%13216@150", 40.0, 20.0, height=h),
        _make_text_item(302, "%%c8@100/200(2)", 40.0, 19.2, height=h),
        _make_text_item(303, "G4%%13212", 40.0, 18.4, height=h),
        _make_text_item(304, "%%P0.000", 40.0, 17.6, height=h),
    ]
    assert cluster_note_blocks(noise_items) == []


def test_cluster_detects_inline_and_paired_right_kv_notes() -> None:
    h = 0.25
    pitch = 0.55
    y0 = 40.0
    items = [
        _make_text_item(1, "HYPOTHESES DE CALCUL :", 0.0, y0, height=h, font_class="hershey", width_factor=1.0),
        _make_text_item(2, "- Radiers / Semelles : ............ 5cm", 0.0, y0 - 1 * pitch, height=h, font_class="hershey", width_factor=1.0),
        _make_text_item(3, "- Voiles enterres : ............... 4cm", 0.0, y0 - 2 * pitch, height=h, font_class="hershey", width_factor=1.0),
        _make_text_item(4, "- Charges Surfaciques Terrasse", 0.0, y0 - 3 * pitch, height=h, font_class="hershey", width_factor=1.0, width=7.5),
        _make_text_item(5, "1 KN/m²", 9.0, y0 - 3 * pitch, height=h, font_class="hershey", width_factor=1.0, width=1.8),
        _make_text_item(6, "- Charges Exploitation Local", 0.0, y0 - 4 * pitch, height=h, font_class="hershey", width_factor=1.0, width=7.2),
        _make_text_item(7, "2.5 KN/m²", 9.0, y0 - 4 * pitch, height=h, font_class="hershey", width_factor=1.0, width=2.2),
    ]
    blocks = cluster_note_blocks(items)
    assert len(blocks) == 1
    blk = blocks[0]
    assert blk.kv_dotted_count == 4
    assert blk.clauses[0].kv_value == "5cm"
    assert blk.clauses[2].kv_value == "1 KN/m²"
    assert blk.clauses[2].kv_value_entity_id == 5
    assert 5 in blk.entity_ids and 7 in blk.entity_ids


# ── 3. 7+2 类空间约束下 auto 择优分流 + 36/36 正交零碰撞等大验证 ───


def _build_9_scenario_suite() -> tuple[list[NoteBlock], dict[str, BlockSpaceContext], dict[str, str]]:
    """构造覆盖真实 7 类空间约束 + 2 类极端边界的脱敏 9 样本评测矩阵。"""
    std_zh_fr_6 = [
        (f"{i}. 混凝土强度等级及钢筋保护层厚度按结构通用规范要求严格执行。",
         f"{i}. La classe de béton et l'enrobage des armatures doivent respecter les normes structurelles.")
        for i in range(1, 7)
    ]
    std_zh_fr_12 = [
        (f"{i}. 基础混凝土采用C30，垫层采用C15素混凝土，施工前须完成持力层地基验槽并做好排水防护。",
         f"{i}. Le béton de fondation est de classe C30 sur béton de propreté C15 ; vérifier la portance avant coulage.")
        for i in range(1, 13)
    ]
    long_zh_fr_20 = [
        (f"{i}. 本工程主体结构安全等级为二级，抗震设防类别为标准设防类，钢筋锚固及搭接长度均须满足现行结构设计规范要求，施工中严禁随意代换钢筋规格。",
         f"{i}. La structure principale relève de la classe de sécurité II ; les longueurs d'ancrage et de recouvrement des aciers doivent respecter strictement le règlement en vigueur.")
        for i in range(1, 21)
    ]
    kv_fr_zh_12 = [
        (f"- Hypothèse structurale de calcul n°{i:02d} (Béton armé / Semelles) : .............. {i + 1} KN/m²",
         f"- 结构计算假设第 {i:02d} 项（钢筋混凝土基础荷载）：{i + 1} kN/m²")
        for i in range(1, 13)
    ]

    sheet_outer = (0.0, 80.0, 0.0, 60.0)
    sheet_inner = (1.0, 79.0, 1.0, 59.0)

    blocks = [
        # N1: 开阔右下角空白 → A1
        _make_block("N1", std_zh_fr_12, height=0.40, bbox=(40.0, 53.0, 10.0, 23.5)),
        # N2: 原生双栏高度死锁 → A3
        _make_block("N2", std_zh_fr_12, height=0.40, bbox=(5.0, 33.0, 5.0, 11.0)),
        # N3: 宽屏矮带（6 条短说明） → A1
        _make_block("N3", std_zh_fr_6, height=0.40, bbox=(10.0, 22.0, 2.0, 10.5)),
        # N4a: 四面围死紧凑详图槽 → A3
        _make_block("N4a", std_zh_fr_6, height=0.20, bbox=(10.0, 25.0, 2.0, 4.3)),
        # N4b: 竖向充裕详图槽（宽窄适中、高充裕） → A1
        _make_block("N4b", std_zh_fr_6, height=0.20, bbox=(10.0, 18.0, 2.0, 8.5)),
        # N5: 共享图块被 INSERT 引用 6 次，Inst5 右侧极窄致公共交集不足 → A3
        _make_block("N5", std_zh_fr_6, height=0.40, bbox=(10.0, 23.0, 5.0, 12.0), block_ref_count=6),
        # N6: 图纸空间带引导点线键值窄边栏（双栏腰斩 >25% 点线行，单列穿插 0 折断） → A2
        _make_block(
            "N6",
            kv_fr_zh_12,
            title=("HYPOTHESES DE CALCUL", "结构计算假设"),
            height=0.24,
            width_factor=1.0,
            font_class="hershey",
            bbox=(2.0, 17.0, 5.0, 33.0),
            kv_indices=set(range(12)),
        ),
        # E1: 极端窄缝（仅宽 2.15u，低于 10 汉字 / 18 拉丁底线） → A3
        _make_block("E1", std_zh_fr_6, height=0.40, bbox=(2.0, 4.15, 5.0, 47.0)),
        # E2: 极端高宽大空地（20 条长说明，单列 >45 行） → auto 选 A1；手动 interleaved 自动分 2 列
        _make_block("E2", long_zh_fr_20, height=0.40, bbox=(2.0, 32.0, 2.0, 56.0)),
    ]

    contexts = {
        "N1": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            candidate_rects=(CandidateRect((38.0, 72.0, 3.0, 26.0), label="图框右下开阔区"),),
        ),
        "N2": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            candidate_rects=(CandidateRect((4.0, 38.0, 4.5, 11.5), label="原双栏高度死锁区"),),
        ),
        "N3": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            candidate_rects=(CandidateRect((8.0, 46.0, 1.5, 11.5), label="宽屏矮带"),),
        ),
        "N4a": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            candidate_rects=(CandidateRect((9.5, 29.0, 2.0, 4.2), label="详图围死槽", tight_border=True),),
        ),
        "N4b": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            candidate_rects=(CandidateRect((9.5, 24.0, 1.5, 9.5), label="详图充裕槽"),),
        ),
        "N5": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            # Inst1/2 很宽，但 Inst5 右仅留很小净空，交集仅 13×5.5u 不足以图内扩排
            instance_free_rects=(
                (10.0, 45.0, 2.0, 16.0),
                (10.0, 50.0, 2.0, 18.0),
                (10.0, 38.0, 3.0, 15.0),
                (10.0, 30.0, 4.0, 14.0),
                (10.0, 23.0, 6.0, 11.5),  # 最紧实例 Inst5
                (10.0, 35.0, 3.0, 14.0),
            ),
            candidate_rects=(CandidateRect((10.0, 45.0, 2.0, 16.0), label="单实例视角"),),
        ),
        "N6": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            # 宽 21.5u 足以单列完整放下整条点线键值，但拆双栏每栏仅 ~10u 必腰斩 >25% 点线键值
            candidate_rects=(CandidateRect((1.5, 23.0, 2.0, 35.0), label="图纸空间窄边栏"),),
        ),
        "E1": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            candidate_rects=(CandidateRect((2.0, 4.15, 2.0, 50.0), label="极窄竖狭缝"),),
        ),
        "E2": BlockSpaceContext(
            sheet_inner_rect=sheet_inner,
            sheet_outer_rect=sheet_outer,
            candidate_rects=(CandidateRect((2.0, 38.0, 2.0, 58.0), label="宽且极高空地"),),
        ),
    }

    expected_auto = {
        "N1": "A1",
        "N2": "A3",
        "N3": "A1",
        "N4a": "A3",
        "N4b": "A1",
        "N5": "A3",
        "N6": "A2",
        "E1": "A3",
        "E2": "A1",
    }
    return blocks, contexts, expected_auto


def test_nine_scenarios_auto_routing_and_36_orthogonal_zero_collision() -> None:
    blocks, contexts, expected_auto = _build_9_scenario_suite()

    # 1) auto 模式：精确分流为 4 处 A1 + 1 处 A2 + 4 处 A3（真实 7 处为 3 A1 + 1 A2 + 3 A3）
    auto_res = plan_bilingual_note_blocks(blocks, contexts=contexts, config=NotesLayoutConfig(mode="auto"))
    assert auto_res.summary.total_blocks == 9
    assert auto_res.summary.zero_collision_all is True
    assert auto_res.summary.min_height_ratio == pytest.approx(1.0)
    assert auto_res.summary.needs_print_window_notice is True
    assert "扩大打印窗口" in auto_res.summary.banner_message_zh

    for plan in auto_res.plans:
        assert plan.selected_candidate == expected_auto[plan.block_id], (
            f"{plan.block_id} expected {expected_auto[plan.block_id]}, got {plan.selected_candidate} ({plan.reason})"
        )
        assert plan.collisions == 0
        assert plan.height_ratio == pytest.approx(1.0)

    # N6 专项校验：A1 因点线键值折断率 >25% 被判 infeasible，A2 0 折断胜出
    n6_plan = next(p for p in auto_res.plans if p.block_id == "N6")
    assert n6_plan.trials["A1"].feasible is False
    assert "键值" in n6_plan.trials["A1"].reason
    assert n6_plan.trials["A2"].feasible is True
    assert n6_plan.trials["A2"].kv_broken_count == 0

    # N5 专项校验：共享图块因公共交集不足，图内 A1/A2 均不可行，走 A3
    n5_plan = next(p for p in auto_res.plans if p.block_id == "N5")
    assert n5_plan.trials["A1"].feasible is False
    assert n5_plan.trials["A2"].feasible is False
    assert n5_plan.placement == "outside_sidecar"

    # E1 专项校验：极窄缝触发防细面条硬底线
    e1_plan = next(p for p in auto_res.plans if p.block_id == "E1")
    assert e1_plan.trials["A1"].feasible is False
    assert e1_plan.trials["A2"].feasible is False
    assert "细面条" in e1_plan.trials["A2"].reason

    # 2) 全量 9 × 4 = 36 次正交模式评估：100% 零碰撞、100% 等大、手动模式严格保样式外迁
    for mode in ("auto", "dual_column", "interleaved", "sidecar"):
        res = plan_bilingual_note_blocks(blocks, contexts=contexts, config=NotesLayoutConfig(mode=mode))
        assert res.summary.zero_collision_all is True
        assert res.summary.min_height_ratio == pytest.approx(1.0)
        for plan in res.plans:
            assert plan.collisions == 0
            assert plan.height_ratio == pytest.approx(1.0)
            if mode == "dual_column":
                assert plan.style == "dual_column"
                if plan.block_id in {"N2", "N4a", "N5", "N6", "E1"}:
                    assert plan.placement == "outside_sidecar"
                    assert plan.migrated_outside is True
                    assert plan.index_tag is not None
                    assert plan.backup_meta.in_frame_untouched is True
            elif mode == "interleaved":
                assert plan.style == "interleaved"
                if plan.block_id in {"N2", "N4a", "N5", "E1"}:
                    assert plan.placement == "outside_sidecar"
                    assert plan.migrated_outside is True
                    assert plan.index_tag is not None
                elif plan.block_id == "E2":
                    assert plan.placement == "in_frame"
                    assert plan.anti_waterfall_split is True
                    assert plan.cols >= 2
            elif mode == "sidecar":
                assert plan.placement == "outside_sidecar"
                assert plan.backup_meta.in_frame_untouched is True


# ── 4. 防瀑布流均衡双列、共享图块缺交集保护、多副栏避让与显示顺序 ────


def test_anti_waterfall_splits_over_45_lines_into_balanced_columns() -> None:
    clauses = [
        (
            f"{i}. 现浇混凝土梁板钢筋保护层厚度、锚固长度及施工缝留设位置均须严格按国家现行结构设计规范及本图大样执行。",
            f"{i}. L'enrobage des armatures, les longueurs d'ancrage et les reprises de bétonnage doivent respecter strictement les normes et les détails du plan.",
        )
        for i in range(1, 19)
    ]
    blk = _make_block("WF1", clauses, height=0.40, bbox=(2.0, 20.0, 2.0, 50.0))
    # 高度极大（80u，单列完全放得下但超过 45 行），横向宽裕（30u，支持均衡分 2 列）
    ctx = BlockSpaceContext(
        sheet_inner_rect=(0.0, 40.0, 0.0, 90.0),
        sheet_outer_rect=(0.0, 40.0, 0.0, 90.0),
        candidate_rects=(CandidateRect((2.0, 32.0, 2.0, 88.0), label="超高宽空地"),),
    )
    res = plan_bilingual_note_blocks([blk], contexts={"WF1": ctx}, config=NotesLayoutConfig(mode="interleaved"))
    plan = res.plans[0]
    assert plan.placement == "in_frame"
    assert plan.style == "interleaved"
    assert plan.anti_waterfall_split is True
    assert plan.cols >= 2
    col0_clauses = {it.clause_index for it in plan.placed_items if it.role == "clause_src" and it.column_index == 0}
    col1_clauses = {it.clause_index for it in plan.placed_items if it.role == "clause_src" and it.column_index == 1}
    assert len(col0_clauses) >= 5 and len(col1_clauses) >= 5
    assert abs(len(col0_clauses) - len(col1_clauses)) <= 4


def test_shared_block_without_instance_clearances_forces_sidecar() -> None:
    clauses = [
        (f"{i}. 梁纵筋搭接区域箍筋按规范加密配置。", f"{i}. Resserrer les cadres dans la zone de recouvrement.")
        for i in range(1, 5)
    ]
    blk = _make_block("SB1", clauses, height=0.40, block_ref_count=4)
    # 仅提供 2 个实例净空（少于 ref_count=4），必须拦住图内扩排防止连坐碰撞
    ctx = BlockSpaceContext(
        sheet_inner_rect=(0.0, 60.0, 0.0, 40.0),
        sheet_outer_rect=(0.0, 60.0, 0.0, 40.0),
        instance_free_rects=((0.0, 50.0, 0.0, 30.0), (0.0, 50.0, 0.0, 30.0)),
    )
    res = plan_bilingual_note_blocks([blk], contexts={"SB1": ctx}, config=NotesLayoutConfig(mode="auto"))
    plan = res.plans[0]
    assert plan.placement == "outside_sidecar"
    assert plan.trials["A1"].feasible is False
    assert "共享图块" in plan.trials["A1"].reason


def test_outside_sidecars_avoid_adjacent_sheet_and_each_other() -> None:
    clauses = [
        (f"{i}. 钢筋代换须经设计单位书面确认并复核承载力。", f"{i}. Toute substitution d'acier requiert l'accord écrit du BET.")
        for i in range(1, 5)
    ]
    b1 = _make_block("S1", clauses, height=0.40, bbox=(5.0, 15.0, 5.0, 12.0))
    b2 = _make_block("S2", clauses, height=0.40, bbox=(5.0, 15.0, 15.0, 22.0))
    sheet = (0.0, 40.0, 0.0, 30.0)
    # 右侧紧邻另一张图框，迫使副栏自动转向 below（按 right,below,left,above 顺序）
    adjacent_sheet = (40.5, 85.0, -5.0, 35.0)
    ctx = BlockSpaceContext(
        sheet_inner_rect=sheet,
        sheet_outer_rect=sheet,
        global_occupied_boxes=(adjacent_sheet,),
    )
    res = plan_bilingual_note_blocks(
        [b1, b2],
        contexts={"S1": ctx, "S2": ctx},
        config=NotesLayoutConfig(mode="sidecar", outside_order=normalize_outside_order("right,below,left,above")),
    )
    p1, p2 = res.plans
    assert p1.outside_side == "below"
    assert p1.panel_bbox is not None and p2.panel_bbox is not None
    # 验证两个外置副栏与相邻图框及彼此之间均严格零重叠
    for box in (p1.panel_bbox, p2.panel_bbox):
        assert not (
            box[0] < adjacent_sheet[1]
            and box[1] > adjacent_sheet[0]
            and box[2] < adjacent_sheet[3]
            and box[3] > adjacent_sheet[2]
        )
    b1_box, b2_box = p1.panel_bbox, p2.panel_bbox
    assert not (
        b1_box[0] < b2_box[1] and b1_box[1] > b2_box[0] and b1_box[2] < b2_box[3] and b1_box[3] > b2_box[2]
    )


def test_display_mode_translation_first_and_auto_probe_free_rects() -> None:
    clauses = [
        (f"{i}. 混凝土浇筑后应及时覆盖洒水养护不少于14天。", f"{i}. Assurer la cure humide du béton pendant au moins 14 jours.")
        for i in range(1, 5)
    ]
    blk = _make_block("D1", clauses, height=0.40, bbox=(5.0, 16.0, 10.0, 18.0))
    # 不显式传 candidate_rects，由引擎根据图框内框 + 障碍盒 + 线段自动探测净空
    ctx = BlockSpaceContext(
        sheet_inner_rect=(2.0, 50.0, 2.0, 30.0),
        sheet_outer_rect=(0.0, 52.0, 0.0, 32.0),
        obstacle_boxes=((2.0, 50.0, 22.0, 29.0),),  # 上方有构件图障碍
        obstacle_segments=((2.0, 4.0, 50.0, 4.0),),  # 下方有图签横线
    )
    res_dual = plan_bilingual_note_blocks(
        [blk],
        contexts={"D1": ctx},
        config=NotesLayoutConfig(mode="dual_column", display_mode="translation_first"),
    )
    p_dual = res_dual.plans[0]
    assert p_dual.placement == "in_frame"
    assert p_dual.collisions == 0
    src_item = next(it for it in p_dual.placed_items if it.role == "clause_src" and it.clause_index == 0)
    tr_item = next(it for it in p_dual.placed_items if it.role == "clause_tr" and it.clause_index == 0)
    # translation_first：双栏译文在左、原文在右
    assert tr_item.x < src_item.x

    res_inter = plan_bilingual_note_blocks(
        [blk],
        contexts={"D1": ctx},
        config=NotesLayoutConfig(mode="interleaved", display_mode="translation_first"),
    )
    p_inter = res_inter.plans[0]
    assert p_inter.placement == "in_frame"
    src_i = next(it for it in p_inter.placed_items if it.role == "clause_src" and it.clause_index == 0)
    tr_i = next(it for it in p_inter.placed_items if it.role == "clause_tr" and it.clause_index == 0)
    # translation_first：穿插译文在上、原文在下
    assert tr_i.y > src_i.y


def test_height_ratio_below_hard_floor_rejects_in_frame() -> None:
    clauses = [
        (f"{i}. 混凝土抗渗等级及防裂构造措施按本图总说明执行。", f"{i}. L'étanchéité et les dispositions antifissuration suivent les notes.")
        for i in range(1, 5)
    ]
    blk = _make_block("H1", clauses, height=0.40, bbox=(5.0, 15.0, 5.0, 15.0))
    ctx = BlockSpaceContext(
        sheet_inner_rect=(0.0, 60.0, 0.0, 40.0),
        sheet_outer_rect=(0.0, 60.0, 0.0, 40.0),
        candidate_rects=(CandidateRect((2.0, 55.0, 2.0, 35.0), label="开阔区"),),
    )
    res = plan_bilingual_note_blocks(
        [blk],
        contexts={"H1": ctx},
        config=NotesLayoutConfig(mode="auto", tr_height_ratio=0.80),
    )
    plan = res.plans[0]
    assert plan.trials["A1"].feasible is False
    assert plan.trials["A2"].feasible is False
    assert plan.placement == "outside_sidecar"
    assert plan.height_ratio >= 0.90


def test_cluster_rotated_text_and_empty_inputs() -> None:
    assert cluster_note_blocks([]) == []
    empty_res = plan_bilingual_note_blocks([])
    assert empty_res.plans == ()
    assert empty_res.summary.total_blocks == 0
    assert empty_res.summary.needs_print_window_notice is False

    # 旋转 90° 的单行说明列：在局部坐标系内正常聚类，不与 0° 文字混聚
    h = 0.40
    pitch = 0.80
    rotated_items = [
        NoteTextItem(
            entity_id=i + 1,
            text=txt,
            left=10.0 + i * pitch,
            right=10.0 + i * pitch + h,
            bottom=5.0,
            top=18.0,
            height=h,
            width_factor=0.70,
            rotation=90.0,
        )
        for i, txt in enumerate(
            [
                "竖向排布设计说明:",
                "1. 混凝土保护层厚度按设计规范执行。",
                "2. 钢筋搭接区箍筋加密间距不大于100mm。",
                "3. 施工缝留设须符合结构构造标准要求。",
            ]
        )
    ]
    horizontal_stray = _make_text_item(99, "4. 横向零散文字不应混入旋转说明块。", 10.0, 12.0, height=h, rotation=0.0)
    blocks = cluster_note_blocks([*rotated_items, horizontal_stray])
    assert len(blocks) == 1
    assert blocks[0].rotation == pytest.approx(90.0)
    assert len(blocks[0].clauses) == 3
    assert 99 not in blocks[0].entity_ids

