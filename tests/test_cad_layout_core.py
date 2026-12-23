"""CAD 排版第 3、4 步（开关 cad_layout_core）：新排版核心排标签、表格格、引线标注、大段说明。

- 译文默认在原文下方（「译文在上」时上方），字高 0.8 倍，太宽按词换行；
- 只硬性不压字、不出格；放不下按固定顺序换位置、缩字，最后缩到最小字号列复核，不推远；
- 一格一段的原文和译文格内上下排，两边一起缩；
- 引线标注的译文贴着肩线下面；
- 大段说明整块对整块：右侧并排顶端对齐 → 下方 → 附近空处，字高不超过原文，不出图框；
- 线画的表旁边有同样大的空白，就在旁边另画一张同样格子的译文表（原图设计院的做法）。
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

import core.formats.cad.cad_translation as ct

from core.formats.cad.cad_bilingual_v3 import ClosedCellBounds, OrientedBox, estimate_clean_text_width
from core.formats.cad.cad_layout_core import (
    REVIEW_CROWDED,
    REVIEW_NOTE_OUTSIDE,
    TableText,
    LayoutCore,
    LayoutItem,
    LayoutParams,
    find_shoulder,
    plan_side_table,
    wrap_lines,
)

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("cad_layout_bench_core", ROOT / "agent" / "testing" / "cad_layout_bench.py")
assert _SPEC is not None and _SPEC.loader is not None
bench = importlib.util.module_from_spec(_SPEC)
sys.modules["cad_layout_bench_core"] = bench
_SPEC.loader.exec_module(bench)


def _box(left: float, bottom: float, right: float, top: float) -> OrientedBox:
    return OrientedBox((left + right) / 2, (bottom + top) / 2, right - left, top - bottom, 0.0)


def _item(key: str, text: str, box: OrientedBox, h: float = 10.0, **kwargs) -> LayoutItem:
    return LayoutItem(key=key, translation=text, source=box, char_height=h, width_factor=0.9,
                      font_class="hershey", source_width=box.width, **kwargs)


def _bounds(placement):
    return placement.box.local_bounds()


# ── 换行 ─────────────────────────────────────────────────────────────────────


def test_wrap_lines_keeps_words_whole_and_fits_width():
    text = "Robinet d'incendie armé avec enrouleur et tuyau semi-rigide"
    width = estimate_clean_text_width("Robinet d'incendie armé", 8.0, 0.9, "hershey")
    lines, widest = wrap_lines(text, width, 8.0, 0.9, "hershey")
    assert len(lines) >= 3
    assert " ".join(lines) == text
    assert widest <= width + 1e-6


def test_wrap_lines_keeps_given_line_breaks_and_breaks_cjk_by_character():
    lines, _ = wrap_lines("第一行\n第二行很长很长很长", 30.0, 10.0, 1.0, "shx")
    assert lines[0] == "第一行"
    assert "".join(lines[1:]) == "第二行很长很长很长"
    assert len(lines) > 2


# ── 标签 ─────────────────────────────────────────────────────────────────────


def test_label_goes_below_by_default_and_above_when_translation_first():
    source = _box(0, 0, 60, 10)
    below = LayoutCore(0.0, [source], []).place([_item("a", "Salle", source)])[0]
    left, right, bottom, top = _bounds(below)
    assert below.slot == "below" and top == pytest.approx(-7.0)  # 0.7 个字高的空
    assert below.height == pytest.approx(8.0)  # 0.8 倍字高
    assert left == pytest.approx(0.0) and below.attachment == 1

    above = LayoutCore(0.0, [source], [], LayoutParams(side="above")).place([_item("a", "Salle", source)])[0]
    assert above.slot == "above" and _bounds(above)[2] == pytest.approx(13.5)  # 0.35 个字高的空
    assert above.attachment == 7


def test_label_takes_other_side_when_below_is_taken_and_never_overlaps():
    source = _box(0, 0, 60, 10)
    blocker = _box(-20, -30, 80, -2)
    placed = LayoutCore(0.0, [source, blocker], []).place([_item("a", "Salle de bain", source)])[0]
    assert placed.slot == "above" and not placed.review
    assert not placed.box.intersects(blocker) and not placed.box.intersects(source)


def test_labels_in_one_row_take_the_same_side():
    sources = [_box(x, 0, x + 40, 10) for x in (0, 100, 200)]
    blocker = _box(195, -30, 260, -2)  # 只有第三条下面有字
    items = [_item(str(n), "Salle", box) for n, box in enumerate(sources)]
    placed = LayoutCore(0.0, [*sources, blocker], []).place(items)
    assert {p.slot for p in placed} == {"above"}
    assert len({round(_bounds(p)[2], 6) for p in placed}) == 1  # 译文排成一排


def test_row_falls_back_to_each_on_its_own_when_no_common_side():
    sources = [_box(x, 0, x + 40, 10) for x in (0, 100)]
    walls = [_box(-5, -30, 50, -2), _box(95, 12, 150, 40)]  # 第一条下面堵、第二条上面堵
    placed = {p.key: p for p in LayoutCore(0.0, [*sources, *walls], []).place(
        [_item(str(n), "Salle", box) for n, box in enumerate(sources)])}
    assert placed["0"].slot == "above" and placed["1"].slot == "below"


def test_label_wraps_long_translation_to_twice_the_source_width():
    source = _box(0, 0, 40, 10)
    placed = LayoutCore(0.0, [source], []).place(
        [_item("a", "Local technique de ventilation et de désenfumage", source)])[0]
    left, right, _bottom, _top = _bounds(placed)
    assert len(placed.lines) >= 2
    assert right - left <= 80.0 + 1e-6


def test_label_centred_source_keeps_translation_centred():
    source = _box(0, 0, 60, 10)
    placed = LayoutCore(0.0, [source], []).place([_item("a", "Salle", source, halign=1)])[0]
    left, right, _bottom, _top = _bounds(placed)
    assert (left + right) / 2 == pytest.approx(30.0)
    assert placed.attachment == 2


def test_crowded_label_falls_back_to_min_size_and_review_without_overlap_when_possible():
    source = _box(0, 0, 60, 10)
    # 上下左右都堵满，只留远处：不推远，缩到最小字号列复核。
    walls = [_box(-200, -60, 260, -1), _box(-200, 11, 260, 80), _box(-200, -1, -1, 11), _box(61, -1, 260, 11)]
    placed = LayoutCore(0.0, [source, *walls], []).place([_item("a", "Salle", source)])[0]
    assert placed.review == REVIEW_CROWDED
    assert placed.height == pytest.approx(5.0)
    _left, _right, _bottom, top = _bounds(placed)
    assert top > -10.0  # 就在原文旁边，没推远


def test_crowded_label_slides_sideways_before_overlapping():
    """正下方被别的字挡住、旁边有空：先左右滑一点（加起来不超过 2 个字高），不压字、不列复核。

    A1 真图复测压字 11%→24%：原来只试「缩字不挪」和「原字号上下挪」，左右滑一点的位置没试。"""
    source = _box(0, 0, 60, 10)
    blockers = [
        _box(-5, -40, 15, -2),  # 正下方偏左有字
        _box(-100, 11, 200, 80),  # 上面满
        _box(61, -1, 200, 11), _box(-100, -1, -1, 11),  # 同一行左右满
    ]
    placed = LayoutCore(0.0, [source, *blockers], []).place([_item("a", "Salle", source)])[0]
    assert not placed.review
    assert placed.slot == "below"
    assert not any(placed.box.intersects(b) for b in [source, *blockers])
    left, _right, _bottom, top = _bounds(placed)
    assert left > 15.0 and top > -30.0  # 滑开了，没推远


def test_label_stays_inside_its_room():
    room = ClosedCellBounds(-10, 70, -20, 40)
    source = _box(0, 0, 60, 10)
    placed = LayoutCore(0.0, [source], []).place(
        [_item("a", "Salle polyvalente", source, cell=room)])[0]
    left, right, bottom, top = _bounds(placed)
    assert room.x_min <= left and right <= room.x_max and room.y_min <= bottom and top <= room.y_max


# ── 格内上下排 ───────────────────────────────────────────────────────────────


def test_single_text_in_cell_is_stacked_inside_with_source_moved():
    cell = ClosedCellBounds(0, 100, 0, 40)
    source = _box(30, 15, 70, 25)
    item = _item("a", "Section", source, cell=cell, sole=True, movable=True)
    placed = LayoutCore(0.0, [source], []).place([item])[0]
    assert placed.kind == "cell" and placed.source_move is not None
    left, right, bottom, top = _bounds(placed)
    assert 0 <= left and right <= 100 and 0 <= bottom and top <= 40
    move = placed.source_move
    assert move.y - move.height / 2 > top  # 原文在上，译文在下
    assert move.halign == 1 and move.x == pytest.approx(50.0)


def test_cell_too_small_shrinks_both_then_gives_up():
    cell = ClosedCellBounds(0, 100, 0, 18)
    source = _box(30, 4, 70, 14)
    item = _item("a", "Section", source, cell=cell, sole=True, movable=True)
    placed = LayoutCore(0.0, [source], []).place([item])[0]
    assert placed.kind == "cell"
    assert placed.source_move.height < 10.0 and placed.source_move.height >= 7.0 - 1e-9
    tiny = ClosedCellBounds(0, 20, 0, 11)
    gone = LayoutCore(0.0, [source], []).place([_item("b", "Section transversale", _box(2, 0.5, 18, 10.5),
                                                       cell=tiny, sole=True, movable=True)])[0]
    assert gone.kind == "label"


# ── 引线标注 ─────────────────────────────────────────────────────────────────


def test_find_shoulder_under_source():
    assert find_shoulder(0, 60, 0, 10, [(-5, -2, 70, -2), (0, 30, 60, 30)]) == (-5, 70, -2)
    assert find_shoulder(0, 60, 0, 10, [(0, -20, 60, -20)]) is None
    assert find_shoulder(0, 60, 0, 10, [(50, -2, 55, -2)]) is None


def test_leader_translation_sits_under_shoulder_wrapped_to_its_length():
    source = _box(0, 0, 60, 10)
    item = _item("a", "Armature de répartition HA10 tous les vingt centimètres", source, shoulder=(-2, 70, -2))
    placed = LayoutCore(0.0, [source], []).place([item])[0]
    left, right, _bottom, top = _bounds(placed)
    assert placed.kind == "leader"
    assert top == pytest.approx(-4.0)  # 肩线下 0.2 个字高
    assert left == pytest.approx(-2.0) and right <= 72.0 + 1e-6
    assert len(placed.lines) >= 2


# ── 大段说明 ─────────────────────────────────────────────────────────────────

NOTE = "1. Tous les murs sans indication sont en blocs de béton cellulaire de 200 mm.\n2. Les portes coupe-feu ont un ferme-porte."


def _note(box: OrientedBox, frame=None, h: float = 5.0) -> LayoutItem:
    return _item("n", NOTE, box, h=h, note=True, frame=frame)


def test_note_goes_right_side_by_side_top_aligned_keeping_paragraphs():
    source = _box(0, 0, 150, 40)
    placement = LayoutCore(0.0, [source], []).place([_note(source)])[0]
    left, right, bottom, top = _bounds(placement)
    assert placement.kind == "note" and placement.slot == "right"
    assert left == pytest.approx(160.0) and top == pytest.approx(40.0)  # 隔 2 个字高，顶端对齐
    assert placement.attachment == 1
    assert placement.lines[0].startswith("1.") and any(line.startswith("2.") for line in placement.lines)
    assert 4.0 - 1e-6 <= placement.height <= 5.0 + 1e-6  # 字高 0.8–1 倍原文
    assert right - left <= 150.0 + 1e-6  # 和原文块一样宽


def test_note_goes_below_when_right_is_outside_the_frame():
    source = _box(0, 0, 150, 40)
    frame = (-10.0, 170.0, -400.0, 60.0)
    placement = LayoutCore(0.0, [source], []).place([_note(source, frame)])[0]
    left, right, bottom, top = _bounds(placement)
    assert placement.slot == "below" and left == pytest.approx(0.0) and top == pytest.approx(-5.0)
    assert right <= 170.0 and bottom >= -400.0


def test_note_with_no_room_in_frame_goes_outside_for_review():
    source = _box(0, 0, 150, 40)
    frame = (-5.0, 155.0, -5.0, 45.0)
    placement = LayoutCore(0.0, [source], []).place([_note(source, frame)])[0]
    assert placement.review == REVIEW_NOTE_OUTSIDE
    assert _bounds(placement)[0] > 155.0
    assert placement.height == pytest.approx(4.0)  # 已缩到 0.8 倍


def test_note_avoids_other_text():
    source = _box(0, 0, 150, 40)
    other = _box(155, -300, 600, 50)  # 右边整片是别的字
    placement = LayoutCore(0.0, [source, other], []).place([_note(source)])[0]
    assert placement.slot == "below"
    assert not placement.box.intersects(other)


# ── 并排译文表 ───────────────────────────────────────────────────────────────


def _table(rows: int = 4, widths=(1000.0, 3000.0, 1500.0), row_h: float = 600.0, h: float = 250.0):
    xs = [0.0]
    for width in widths:
        xs.append(xs[-1] + width)
    cells = [ClosedCellBounds(xs[c], xs[c + 1], -row_h * (r + 1), -row_h * r) for r in range(rows) for c in range(len(widths))]
    texts = [
        TableText(f"{r}-{c}", r * len(widths) + c, "Poteau de cadre" if c == 1 else f"KZ{r}", h, 0.9, "hershey")
        for r in range(rows) for c in range(len(widths))
    ]
    return cells, texts


def test_side_table_goes_right_with_same_grid_and_full_size_text():
    cells, texts = _table()
    plan = plan_side_table(cells, texts, text_boxes=[], segments=[], frame=None)
    assert plan is not None and plan.side == "right"
    assert plan.dx == pytest.approx(5500.0 + 1.4 * 250.0)  # 隔 1.4 个字高
    assert len(plan.lines) == 5 + 4  # 5 条横线、4 条竖线，相接的并成一条
    assert all(t.height == pytest.approx(250.0) for t in plan.texts)  # 字不缩
    first = plan.texts[1]
    assert first.attachment == 5 and first.anchor == pytest.approx((2500.0 + plan.dx, -300.0))


def test_side_table_takes_left_when_right_is_taken_or_outside_frame():
    cells, texts = _table()
    blocker = _box(5600, -3000, 9000, 100)
    plan = plan_side_table(cells, texts, text_boxes=[blocker], segments=[], frame=None)
    assert plan is not None and plan.side == "left" and plan.dx < 0
    framed = plan_side_table(cells, texts, text_boxes=[], segments=[], frame=(-6500.0, 6000.0, -3000.0, 500.0))
    assert framed is not None and framed.side == "left"
    assert plan_side_table(cells, texts, text_boxes=[], segments=[], frame=(-100.0, 6000.0, -3000.0, 500.0)) is None


def test_side_table_avoids_lines_and_shrinks_a_column_together():
    cells, texts = _table(widths=(1000.0, 1500.0, 1500.0))
    wall = (6000.0, -5000.0, 6000.0, 5000.0)
    plan = plan_side_table(cells, texts, text_boxes=[], segments=[wall], frame=None)
    assert plan is not None and plan.side == "left"
    names = [t for t in plan.texts if t.key.endswith("-1")]
    assert len({t.height for t in names}) == 1  # 同一列一档字号
    assert names[0].height < 250.0 or len(names[0].lines) > 1


def test_side_table_gives_up_when_text_cannot_fit_its_cell():
    cells, texts = _table(widths=(300.0, 300.0, 300.0), row_h=300.0)
    assert plan_side_table(cells, texts, text_boxes=[], segments=[], frame=None) is None


def test_side_table_stacks_two_texts_of_one_cell():
    cells = [ClosedCellBounds(0.0, 3000.0, -1200.0, 0.0)]
    texts = [
        TableText("a", 0, "Poteau", 250.0, 0.9, "hershey", source_y=-300.0),
        TableText("b", 0, "Soudure sur site", 250.0, 0.9, "hershey", source_y=-800.0),
    ]
    plan = plan_side_table(cells, texts, text_boxes=[], segments=[], frame=None)
    assert plan is not None
    first, second = sorted(plan.texts, key=lambda t: -t.anchor[1])
    assert first.key == "a" and second.key == "b"  # 原来在上的还在上
    assert first.anchor[1] - second.anchor[1] >= 250.0  # 上下排开，不叠在格子中线上


def test_clause_number_goes_to_the_front_of_the_translation():
    from core.formats.cad.cad_bilingual_v3 import _number_first

    assert _number_first("2.", 2, "Escalier acier fondation exécution 2.") == "2. Escalier acier fondation exécution"
    assert _number_first("1、", 1, "1. Les tirants") == "1. Les tirants"
    assert _number_first("7.", 7, "La classe 2.") == "7. La classe 2."
    assert _number_first("1.", 1, "1.200 m de haut") == "1. 1.200 m de haut"
    assert _number_first("3.", 3, "端檩条均需") == "3.端檩条均需"


# ── 整条流程 ─────────────────────────────────────────────────────────────────


@pytest.fixture
def layout_on(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "1")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_TARGET_LANGUAGE_CHECK", "1")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "1")


SAMPLES = (
    ("tests/fixtures/cad/layout_bench/dense_rooms.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/legend_table.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/leader_callouts.dxf", "zh", "fr"),
    ("tests/quality_bench/readme_samples/floor_plan.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/notes_mtext.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/legacy_gbk_codepage.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/dense_structure.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/numbered_notes.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/title_block.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/legacy_notes_bilingual.dxf", "zh", "fr"),
    ("tests/fixtures/cad/layout_bench/section_table.dxf", "zh", "fr"),
)


@pytest.mark.parametrize("mode", ["source_first", "translation_first"])
def test_bench_with_layout_core_has_no_overlap_and_less_spill(tmp_path, layout_on, mode):
    results = {item["name"]: item for item in bench.run_samples(tmp_path, SAMPLES, display_mode=mode)}
    for name, result in results.items():
        assert result["overlap_rate"] == 0.0, name
        if name not in ("dense_structure", "title_block"):  # 密集结构图、图签小格要缩字才放得下
            assert result["height_ratio_median"] == pytest.approx(0.8, abs=0.2), name
    assert results["dense_rooms"]["out_of_container_rate"] == 0.0
    assert results["dense_rooms"]["wide_single_line_20"] <= 0.1
    assert results["leader_callouts"]["wide_single_line_20"] == 0.0
    assert results["floor_plan"]["out_of_container_rate"] <= 0.1
    for name in ("floor_plan", "notes_mtext", "legacy_gbk_codepage"):
        assert results[name]["far_count"] == 0, name  # 大段说明不再跑远
        assert results[name]["height_ratio_max"] <= 1.1, name
    dense = results["dense_structure"]  # 密集的结构标注：先缩字、挪一点、侧移，不压字也不误报复核
    assert dense["out_of_container_rate"] == 0.0
    assert dense["height_ratio_median"] >= 0.5
    assert sum(dense["overflow_reasons"].values()) == 0
    # 表格格内优先（maple 2026-12-14）：截面表每格都排得下，译文排在格里，不再另画并排译文表。
    assert results["section_table"]["side_table_texts"] == 0
    assert results["section_table"]["out_of_container_rate"] == 0.0
    notes = results["numbered_notes"]  # 左边一份说明下面已有法文：整段跳过，只翻右边那份
    assert notes["existing_translation"] >= 11
    title = results["title_block"]  # 图签每格已有中英两行、小表一格两段：译文都排进同一格，不出格也不叠
    assert title["side_table_texts"] == 0
    assert title["out_of_container_rate"] == 0.0
    legacy = results["legacy_notes_bilingual"]  # 乱码说明旁边法文只译了前 5 条：跳过前 5 条，只翻 6–12 条
    assert legacy["existing_translation"] >= 7
    assert legacy["legacy_gbk_untranslated"] == 0
    assert legacy["out_of_container_rate"] == 0.0
    for path in tmp_path.glob("*.dxf"):
        records = ct._parse_dxf(path.read_text(encoding="utf-8"))  # 写出来的图读得回来
        assert records[-1].value.strip() == "EOF"


def test_numbered_notes_with_translation_below_are_left_alone(tmp_path, layout_on):
    sample = ("tests/fixtures/cad/layout_bench/numbered_notes.dxf", "zh", "fr")
    bench.run_samples(tmp_path, [sample])
    source = bench.load_drawing(ROOT / sample[0])
    output = bench.load_drawing(tmp_path / "numbered_notes_source_first.dxf")
    old = {item.handle for item in source.texts}
    added = [item for item in output.texts if item.handle not in old]
    assert added and all(item.box[0] > 45000 for item in added)  # 左边那份已有法文，不再加译文
    text = " ".join(item.text for item in added)
    numbers = re.findall(r"(?<![\d.])(\d+)\. [A-ZÀ-Ý]", text)  # 「n. 」后面接译文开头的大写字母
    assert numbers == [str(n) for n in range(1, 8)]  # 编号在译文开头


def test_switch_off_keeps_old_layout(tmp_path, monkeypatch):
    # 默认走新排版核心（与显式 =1 逐字节一致）；显式设 =0 回退旧排版。
    monkeypatch.delenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", raising=False)
    default = bench.run_samples(tmp_path / "default", SAMPLES[:1])
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "1")
    explicit_on = bench.run_samples(tmp_path / "on", SAMPLES[:1])
    assert default == explicit_on
    a = (tmp_path / "default" / "dense_rooms_source_first.dxf").read_bytes()
    b = (tmp_path / "on" / "dense_rooms_source_first.dxf").read_bytes()
    assert a == b
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "0")
    off = bench.run_samples(tmp_path / "off", SAMPLES[:1])
    c = (tmp_path / "off" / "dense_rooms_source_first.dxf").read_bytes()
    assert c != a
    assert off != default


def test_side_table_is_removed_when_translated_again(tmp_path, layout_on, monkeypatch):
    import core.formats.cad.cad_layout_core as layout_core
    from core.formats.cad.cad_writeback import restore_previous_run

    # 格里排不下（这里假装排不下）才另画并排译文表。
    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    bench.run_samples(tmp_path, SAMPLES[-1:])
    source = ct._parse_dxf((ROOT / SAMPLES[-1][0]).read_text(encoding="utf-8"))
    output = ct._parse_dxf((tmp_path / "section_table_source_first.dxf").read_text(encoding="utf-8"))

    def lines(records):
        return sum(1 for r in records if r.code == 0 and r.value.strip() == "LINE")

    assert lines(output) > lines(source)
    restore_previous_run(output)
    assert lines(output) == lines(source)


def test_garbled_notes_with_partial_french_translate_only_the_rest(tmp_path, layout_on):
    """A1：12 条说明存成乱码，旁边法文「Notes de calcul des fondations 1.–5.」只译了前 5 条。"""
    sample = ("tests/fixtures/cad/layout_bench/legacy_notes_bilingual.dxf", "zh", "fr")
    bench.run_samples(tmp_path, [sample])
    out = tmp_path / "legacy_notes_bilingual_source_first.dxf"
    report = json.loads(Path(f"{out}.report.json").read_text(encoding="utf-8"))
    repaired = [entry["restored"] for entry in report["legacy_text_repaired"]]
    assert len(repaired) == 14 and repaired[0].startswith("独立基础设计说明")  # 乱码原文全部改写成中文
    output = bench.load_drawing(out)
    assert not any(bench.legacy_gbk(item.text) for item in output.texts)
    old = {item.handle for item in bench.load_drawing(ROOT / sample[0]).texts}
    added = " ".join(item.text for item in output.texts if item.handle not in old)
    numbers = re.findall(r"(?<![\d.])(\d+)\. [A-ZÀ-Ý][a-zà-ÿ]", added)
    assert numbers == [str(n) for n in range(6, 13)]  # 1–5 条已有法文，不再翻；6–12 条编号在译文开头


def test_cell_stack_shrinks_every_original_in_the_cell_by_the_same_ratio():
    """图签一格「项目负责人 / P. MANAGER」：译文排进同一格，格里两段原文同比缩小，最小 70%。"""
    from core.formats.cad.cad_layout_core import CellText, plan_cell_stack

    cell = ClosedCellBounds(0, 100, 0, 30)
    zh = CellText("zh", OrientedBox(20, 22, 30, 10, 0.0), 10.0, 30.0, "Chef de projet")
    en = CellText("en", OrientedBox(22, 9, 34, 7, 0.0), 7.0, 34.0)
    plan = plan_cell_stack(cell, [zh, en])
    assert plan is not None
    assert 0.7 - 1e-9 <= plan.scale < 1.0
    moves = dict(plan.moves)
    assert moves["zh"].height == pytest.approx(10.0 * plan.scale)
    assert moves["en"].height == pytest.approx(7.0 * plan.scale)
    assert moves["zh"].y > moves["en"].y  # 原来的上下次序不变
    (placed,) = plan.texts
    assert moves["en"].y < placed.anchor[1] < moves["zh"].y  # 译文排在它的原文下面、英文上面
    for box in plan.boxes:
        left, right, bottom, top = box.local_bounds()
        assert left >= 0 and right <= 100 and bottom >= 0 and top <= 30


def test_cell_stack_leaves_side_by_side_cells_and_tight_cells_alone():
    from core.formats.cad.cad_layout_core import CellText, plan_cell_stack

    cell = ClosedCellBounds(0, 100, 0, 14)
    row = [CellText("a", OrientedBox(20, 7, 30, 10, 0.0), 10.0, 30.0, "Conception"),
           CellText("b", OrientedBox(70, 7, 30, 10, 0.0), 10.0, 30.0)]
    assert plan_cell_stack(cell, row) is None  # 同一行左右两段：不上下重排
    tight = [CellText("a", OrientedBox(20, 7, 30, 10, 0.0), 10.0, 30.0, "Conception")]
    assert plan_cell_stack(cell, tight) is None  # 缩到 70% 也放不下：交给并排表或格外


def test_cell_stack_is_listed_and_undone_when_translated_again(tmp_path, layout_on):
    from core.formats.cad.cad_writeback import restore_previous_run

    sample = ("tests/fixtures/cad/layout_bench/title_block.dxf", "zh", "fr")
    bench.run_samples(tmp_path, [sample])
    out = tmp_path / "title_block_source_first.dxf"
    report = json.loads(Path(f"{out}.report.json").read_text(encoding="utf-8"))
    assert report["source_scaled"] and all(0.7 - 1e-9 <= item["scale"] < 1.0 for item in report["source_scaled"])

    def positions(records):
        found, handle, values, kind = {}, None, {}, ""
        for r in records:
            if r.code == 0:
                if handle is not None and kind in {"TEXT", "MTEXT"}:
                    found[handle] = values
                handle, values, kind = None, {}, r.value.strip()
            elif r.code == 5:
                handle = r.value.strip()
            elif r.code in (10, 20, 40):
                values.setdefault(r.code, round(float(r.value), 3))
        return found

    source = positions(ct._parse_dxf((ROOT / sample[0]).read_text(encoding="utf-8")))
    output = ct._parse_dxf(out.read_text(encoding="utf-8"))
    assert any(positions(output).get(h) != v for h, v in source.items())  # 格里原文挪过、缩过
    restore_previous_run(output)
    assert {h: v for h, v in positions(output).items() if h in source} == source


def _write_dxf(path: Path, pairs: list[tuple[int, object]]) -> Path:
    path.write_text("".join(f"{code}\n{value}\n" for code, value in pairs), encoding="utf-8")
    return path


def test_bench_reads_block_and_nested_insert_texts_with_transform(tmp_path):
    """体检脚本能读出模型空间 INSERT（含嵌套、缩放、旋转和块基点）里的 TEXT/MTEXT/ATTRIB，未落位为 0。"""
    def build(with_translations: bool) -> list[tuple[int, object]]:
        pairs: list[tuple[int, object]] = [
            (0, "SECTION"), (2, "BLOCKS"),
            # 嵌套子块 INNER：带非零基点 (10, 20) 和封闭格。
            (0, "BLOCK"), (2, "INNER"), (10, 10.0), (20, 20.0), (30, 0.0),
            (0, "LWPOLYLINE"), (5, "L1"), (8, "0"), (70, 1),
            (10, 10.0), (20, 20.0), (10, 210.0), (20, 20.0),
            (10, 210.0), (20, 80.0), (10, 10.0), (20, 80.0),
            (0, "TEXT"), (5, "B1"), (8, "0"), (10, 20.0), (20, 55.0), (30, 0.0), (40, 10.0), (1, "图号"),
        ]
        if with_translations:
            pairs += [
                (0, "MTEXT"), (5, "B2"), (8, "0"), (10, 20.0), (20, 45.0), (30, 0.0),
                (40, 8.0), (71, 1), (1, "Numéro"),
            ]
        pairs += [
            (0, "ENDBLK"),
            # 外层块 OUTER：含普通 TEXT、块内 ATTRIB，以及缩放 2 倍的嵌套 INSERT INNER。
            (0, "BLOCK"), (2, "OUTER"), (10, 0.0), (20, 0.0), (30, 0.0),
            (0, "INSERT"), (5, "I2"), (8, "0"), (2, "INNER"),
            (10, 100.0), (20, 200.0), (30, 0.0), (41, 2.0), (42, 2.0), (50, 0.0),
            (0, "TEXT"), (5, "O1"), (8, "0"), (10, 0.0), (20, 20.0), (30, 0.0), (40, 10.0), (1, "工程名称"),
            (0, "ATTRIB"), (5, "O3"), (8, "0"), (10, 0.0), (20, 80.0), (30, 0.0), (40, 10.0), (1, "日期"),
        ]
        if with_translations:
            pairs += [
                (0, "MTEXT"), (5, "O2"), (8, "0"), (10, 0.0), (20, 10.0), (30, 0.0),
                (40, 8.0), (71, 1), (1, "Projet"),
                (0, "MTEXT"), (5, "O4"), (8, "0"), (10, 0.0), (20, 70.0), (30, 0.0),
                (40, 8.0), (71, 1), (1, "Date"),
            ]
        pairs += [
            (0, "ENDBLK"),
            # 旋转 90° 的图块。
            (0, "BLOCK"), (2, "ROT"), (10, 0.0), (20, 0.0), (30, 0.0),
            (0, "TEXT"), (5, "R1"), (8, "0"), (10, 10.0), (20, 0.0), (30, 0.0), (40, 10.0), (1, "比例"),
        ]
        if with_translations:
            pairs += [
                (0, "MTEXT"), (5, "R2"), (8, "0"), (10, 10.0), (20, -10.0), (30, 0.0),
                (40, 8.0), (71, 1), (1, "Échelle"),
            ]
        pairs += [
            (0, "ENDBLK"),
            # 未被 INSERT 引用的块：不应被收集。
            (0, "BLOCK"), (2, "UNUSED"), (10, 0.0), (20, 0.0), (30, 0.0),
            (0, "TEXT"), (5, "U1"), (8, "0"), (10, 0.0), (20, 0.0), (30, 0.0), (40, 10.0), (1, "未引用"),
            (0, "ENDBLK"),
            (0, "ENDSEC"),
            (0, "SECTION"), (2, "ENTITIES"),
            (0, "INSERT"), (5, "I1"), (8, "0"), (2, "OUTER"),
            (10, 1000.0), (20, 500.0), (30, 0.0), (41, 1.0), (42, 1.0), (50, 0.0),
            (0, "INSERT"), (5, "I3"), (8, "0"), (2, "ROT"),
            (10, 3000.0), (20, 1000.0), (30, 0.0), (41, 1.0), (42, 1.0), (50, 90.0),
            (0, "ENDSEC"),
            (0, "EOF"),
        ]
        return pairs

    src_path = _write_dxf(tmp_path / "src.dxf", build(False))
    out_path = _write_dxf(tmp_path / "out.dxf", build(True))
    source = bench.load_drawing(src_path)
    output = bench.load_drawing(out_path)
    by_text = {item.text: item for item in source.texts}
    assert set(by_text) == {"图号", "工程名称", "日期", "比例"}
    assert "未引用" not in by_text

    # INNER 基点 (10,20) + 缩放 2 倍 + OUTER 平移 (1000,500) + INNER 插入 (100,200)
    nested = by_text["图号"]
    assert nested.box[0] == pytest.approx(1120.0)
    assert nested.box[1] == pytest.approx(770.0)
    assert nested.box[3] == pytest.approx(790.0)
    assert nested.height == pytest.approx(20.0)
    cell = bench.container(source, nested)
    assert cell is not None and cell == pytest.approx((1100.0, 700.0, 1500.0, 820.0))

    # ROT 绕 (3000,1000) 逆时针转 90°：(10,0)-(10,10) 落到 x∈[2990,3000], y>=1010
    rotated = by_text["比例"]
    assert rotated.box[0] == pytest.approx(2990.0)
    assert rotated.box[1] == pytest.approx(1010.0)
    assert rotated.box[2] == pytest.approx(3000.0)
    assert rotated.height == pytest.approx(10.0)

    metrics = bench.measure(
        "block_sample",
        source,
        output,
        source_lang="zh",
        target_lang="fr",
        translations={"图号": "Numéro", "工程名称": "Projet", "日期": "Date", "比例": "Échelle"},
    ).summary()
    assert metrics["unplaced"] == 0
    assert metrics["translation_entities"] == 4
    assert metrics["overlap_rate"] == 0.0
    assert metrics["in_container"] == 1
    assert metrics["out_of_container_rate"] == 0.0


def test_bench_handles_cyclic_block_inserts_and_floor_plan_unplaced_is_zero(tmp_path, layout_on):
    """相互引用的图块不死循环；floor_plan 图签块里的 8 条译文都能被体检读到，未落位为 0。"""
    cyclic = _write_dxf(tmp_path / "cyclic.dxf", [
        (0, "SECTION"), (2, "BLOCKS"),
        (0, "BLOCK"), (2, "A"), (10, 0.0), (20, 0.0), (30, 0.0),
        (0, "TEXT"), (5, "T1"), (8, "0"), (10, 0.0), (20, 0.0), (30, 0.0), (40, 10.0), (1, "循环块"),
        (0, "INSERT"), (5, "IA"), (8, "0"), (2, "B"), (10, 0.0), (20, 0.0), (30, 0.0),
        (0, "ENDBLK"),
        (0, "BLOCK"), (2, "B"), (10, 0.0), (20, 0.0), (30, 0.0),
        (0, "INSERT"), (5, "IB"), (8, "0"), (2, "A"), (10, 0.0), (20, 0.0), (30, 0.0),
        (0, "ENDBLK"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "INSERT"), (5, "I0"), (8, "0"), (2, "A"), (10, 0.0), (20, 0.0), (30, 0.0),
        (0, "ENDSEC"),
        (0, "EOF"),
    ])
    loaded = bench.load_drawing(cyclic)
    assert [item.text for item in loaded.texts] == ["循环块"]

    (result,) = bench.run_samples(tmp_path / "floor", [("tests/quality_bench/readme_samples/floor_plan.dxf", "zh", "fr")])
    assert result["unplaced"] == 0


# ── 并排译文表避让图块（INSERT）里的线 ────────────────────────────────────────


def _pairs_to_dxf(*pairs: tuple[int, object]) -> str:
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _table_with_blocks_dxf(blocks: tuple[tuple[int, object], ...], inserts: tuple[tuple[int, object], ...]) -> str:
    """带外框、居中 3×3 截面表与自定义图块/INSERT 的最小 R2018 DXF。"""
    entities: list[tuple[int, object]] = []
    handle = 0x100

    def next_handle() -> str:
        nonlocal handle
        handle += 1
        return f"{handle:X}"

    def add_line(x1: float, y1: float, x2: float, y2: float, layer: str = "0") -> None:
        entities.extend([
            (0, "LINE"), (5, next_handle()), (330, "1F"), (100, "AcDbEntity"), (8, layer), (100, "AcDbLine"),
            (10, x1), (20, y1), (30, 0.0), (11, x2), (21, y2), (31, 0.0),
        ])

    # 图框 [0, 42000] x [0, 14000]
    for a, b in (((0, 0), (42000, 0)), ((42000, 0), (42000, 14000)), ((42000, 14000), (0, 14000)), ((0, 14000), (0, 0))):
        add_line(a[0], a[1], b[0], b[1])

    # 原表：x ∈ [15700, 26300]（宽 10600），y ∈ [7000, 10300]（高 3300），左右各有充足空白。
    xs = [15700.0, 18700.0, 23300.0, 26300.0]
    ys = [10300.0, 9200.0, 8100.0, 7000.0]
    for y in ys:
        add_line(xs[0], y, xs[-1], y)
    for x in xs:
        add_line(x, ys[0], x, ys[-1])

    rows = (
        ("编号", "名称", "混凝土"),
        ("KZ1", "框架柱", "C30"),
        ("KL1", "框架梁", "C30"),
    )
    for r, row in enumerate(rows):
        cy = (ys[r] + ys[r + 1]) / 2.0
        for c, value in enumerate(row):
            cx = (xs[c] + xs[c + 1]) / 2.0
            entities.extend([
                (0, "TEXT"), (5, next_handle()), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
                (100, "AcDbText"), (10, cx), (20, cy), (30, 0.0), (40, 350.0), (1, value),
                (7, "Standard"), (72, 1), (11, cx), (21, cy), (31, 0.0), (100, "AcDbText"), (73, 2),
            ])
    entities.extend(inserts)

    return _pairs_to_dxf(
        (0, "SECTION"), (2, "HEADER"),
        (9, "$ACADVER"), (1, "AC1032"),
        (9, "$DWGCODEPAGE"), (3, "ANSI_936"),
        (9, "$HANDSEED"), (5, "500"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "LAYER"), (5, "2"), (330, "0"), (100, "AcDbSymbolTable"), (70, "2"),
        (0, "LAYER"), (5, "10"), (330, "2"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
        (2, "0"), (70, "0"), (62, "7"), (6, "CONTINUOUS"),
        (0, "LAYER"), (5, "13"), (330, "2"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
        (2, "A-DASH"), (70, "0"), (62, "7"), (6, "DASHED"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (330, "0"), (100, "AcDbSymbolTable"), (70, "1"),
        (0, "STYLE"), (5, "11"), (330, "3"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "Standard"), (70, "0"), (40, "0.0"), (41, "1.0"), (50, "0.0"), (71, "0"), (42, "350.0"),
        (3, "txt.shx"), (4, "gbcbig.shx"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (330, "0"), (100, "AcDbSymbolTable"), (70, "1"),
        (0, "APPID"), (5, "12"), (330, "9"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"),
        (2, "ACAD"), (70, "0"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "BLOCKS"), *blocks, (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"),
        (0, "EOF"),
    )


def _entities_section_lines(records) -> dict[str, tuple[float, float, float, float]]:
    from core.formats.cad.cad_geometry import entity_ranges as _entity_ranges

    found: dict[str, tuple[float, float, float, float]] = {}
    in_entities = False
    for start, end in _entity_ranges(records):
        etype = records[start].value.strip().upper()
        if etype == "SECTION":
            in_entities = any(r.code == 2 and r.value.strip().upper() == "ENTITIES" for r in records[start + 1:end])
            continue
        if etype == "ENDSEC":
            in_entities = False
            continue
        if not in_entities or etype != "LINE":
            continue
        fields = {r.code: r.value.strip() for r in records[start + 1:end] if r.code < 1000}
        found[fields.get(5, str(start))] = (
            float(fields.get(10, 0.0)), float(fields.get(20, 0.0)),
            float(fields.get(11, 0.0)), float(fields.get(21, 0.0)),
        )
    return found


def test_collect_insert_segments_transforms_nested_and_special_blocks():
    from core.formats.cad.cad_bilingual_v3 import _collect_insert_segments

    dxf = _pairs_to_dxf(
        (0, "SECTION"), (2, "BLOCKS"),
        # 嵌套内块：非零基点 (10, 20)，虚线 LINE + SOLID
        (0, "BLOCK"), (2, "INNER"), (10, 10.0), (20, 20.0),
        (0, "LINE"), (8, "0"), (6, "DASHED"), (10, 10.0), (20, 20.0), (11, 30.0), (21, 20.0),
        (0, "SOLID"), (8, "0"), (10, 10.0), (20, 20.0), (11, 20.0), (21, 20.0), (12, 10.0), (22, 30.0), (13, 20.0), (23, 30.0),
        (0, "ENDBLK"),
        # 嵌套外块：缩放 2x 插入 INNER
        (0, "BLOCK"), (2, "OUTER"), (10, 0.0), (20, 0.0),
        (0, "INSERT"), (2, "INNER"), (10, 100.0), (20, 0.0), (41, 2.0), (42, 1.0), (50, 0.0),
        (0, "ENDBLK"),
        # 负 230 镜像块
        (0, "BLOCK"), (2, "MIRROR_BLK"), (10, 0.0), (20, 0.0),
        (0, "LINE"), (8, "0"), (10, 0.0), (20, 0.0), (11, 50.0), (21, 0.0),
        (0, "ENDBLK"),
        # MINSERT 阵列块
        (0, "BLOCK"), (2, "CELL_BLK"), (10, 0.0), (20, 0.0),
        (0, "LINE"), (8, "0"), (10, 0.0), (20, 0.0), (11, 10.0), (21, 0.0),
        (0, "ENDBLK"),
        # 互相引用的循环块：必须安全停止
        (0, "BLOCK"), (2, "LOOP_A"), (10, 0.0), (20, 0.0),
        (0, "LINE"), (8, "0"), (10, 0.0), (20, 0.0), (11, 5.0), (21, 0.0),
        (0, "INSERT"), (2, "LOOP_B"), (10, 0.0), (20, 0.0),
        (0, "ENDBLK"),
        (0, "BLOCK"), (2, "LOOP_B"), (10, 0.0), (20, 0.0),
        (0, "INSERT"), (2, "LOOP_A"), (10, 0.0), (20, 0.0),
        (0, "ENDBLK"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "INSERT"), (2, "OUTER"), (10, 1000.0), (20, 500.0), (50, 90.0),
        (0, "INSERT"), (2, "MIRROR_BLK"), (10, -200.0), (20, 100.0), (230, -1.0),
        (0, "MINSERT"), (2, "CELL_BLK"), (10, 5000.0), (20, 0.0), (70, 2), (71, 2), (44, 100.0), (45, 50.0),
        (0, "INSERT"), (2, "LOOP_A"), (10, 9000.0), (20, 0.0),
        (0, "ENDSEC"),
        (0, "EOF"),
    )
    records = ct._parse_dxf(dxf)
    all_segs = _collect_insert_segments(records)

    def has_seg(segs, ex1: float, ey1: float, ex2: float, ey2: float) -> bool:
        return any(
            x1 == pytest.approx(ex1) and y1 == pytest.approx(ey1) and x2 == pytest.approx(ex2) and y2 == pytest.approx(ey2)
            for x1, y1, x2, y2 in segs
        )

    assert has_seg(all_segs, 1000.0, 600.0, 1000.0, 640.0)  # 嵌套 + 基点 + 缩放 + 旋转 90° + 虚线
    assert has_seg(all_segs, 200.0, 100.0, 150.0, 100.0)  # 230=-1 镜像 OCS
    assert has_seg(all_segs, 5100.0, 50.0, 5110.0, 50.0)  # MINSERT 阵列副本 (1, 1)
    assert has_seg(all_segs, 9000.0, 0.0, 9005.0, 0.0)  # 循环块不死循环

    # query_boxes 剪枝：只返回与检查框相交的图块线，不展开远处的块。
    pruned = _collect_insert_segments(records, query_boxes=[(985.0, 595.0, 1005.0, 645.0)])
    assert has_seg(pruned, 1000.0, 600.0, 1000.0, 640.0)
    assert not has_seg(pruned, 5100.0, 50.0, 5110.0, 50.0)
    assert not has_seg(pruned, 9000.0, 0.0, 9005.0, 0.0)


def test_side_table_avoids_nested_insert_block_and_picks_other_side(tmp_path, layout_on, monkeypatch):
    """右侧有一个由嵌套图块（虚线层，_geometry 会跳过）画出的截面表：并排表避开右侧，改落到左侧。"""
    import core.formats.cad.cad_layout_core as layout_core

    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    blocks: tuple[tuple[int, object], ...] = (
        (0, "BLOCK"), (5, "201"), (2, "INNER_SEC"), (10, 0.0), (20, 0.0),
        (0, "LINE"), (5, "202"), (8, "A-DASH"), (6, "BYLAYER"), (10, 0.0), (20, 0.0), (11, 3000.0), (21, 0.0),
        (0, "LINE"), (5, "203"), (8, "A-DASH"), (6, "BYLAYER"), (10, 0.0), (20, 0.0), (11, 0.0), (21, 2000.0),
        (0, "ENDBLK"), (5, "204"),
        (0, "BLOCK"), (5, "205"), (2, "OUTER_SEC"), (10, 0.0), (20, 0.0),
        (0, "INSERT"), (5, "206"), (8, "0"), (2, "INNER_SEC"), (10, 500.0), (20, 500.0),
        (0, "ENDBLK"), (5, "207"),
    )
    inserts: tuple[tuple[int, object], ...] = (
        (0, "INSERT"), (5, "208"), (8, "0"), (2, "OUTER_SEC"), (10, 28000.0), (20, 7500.0),
    )
    src = tmp_path / "right_blocked_by_insert.dxf"
    out = tmp_path / "right_blocked_by_insert_out.dxf"
    src.write_text(_table_with_blocks_dxf(blocks, inserts), encoding="utf-8")

    bench.translate_with_fake_model(src, out, source_lang="zh", target_lang="fr", display_mode="source_first")
    source_lines = _entities_section_lines(ct._parse_dxf(src.read_text(encoding="utf-8")))
    output_lines = _entities_section_lines(ct._parse_dxf(out.read_text(encoding="utf-8")))
    added_lines = [seg for h, seg in output_lines.items() if h not in source_lines]
    assert added_lines
    assert all(max(x1, x2) < 15700.0 for x1, _y1, x2, _y2 in added_lines)


def test_side_table_falls_back_to_cell_when_both_sides_blocked_by_inserts(tmp_path, layout_on, monkeypatch):
    """左右两侧都被图块（嵌套虚线块 + 旋转 90° 的多段线块）占满：不画并排表，退回格内排。"""
    import core.formats.cad.cad_layout_core as layout_core

    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    blocks: tuple[tuple[int, object], ...] = (
        (0, "BLOCK"), (5, "201"), (2, "INNER_SEC"), (10, 0.0), (20, 0.0),
        (0, "LINE"), (5, "202"), (8, "A-DASH"), (6, "BYLAYER"), (10, 0.0), (20, 0.0), (11, 3000.0), (21, 0.0),
        (0, "ENDBLK"), (5, "204"),
        (0, "BLOCK"), (5, "205"), (2, "OUTER_SEC"), (10, 0.0), (20, 0.0),
        (0, "INSERT"), (5, "206"), (8, "0"), (2, "INNER_SEC"), (10, 500.0), (20, 500.0),
        (0, "ENDBLK"), (5, "207"),
        (0, "BLOCK"), (5, "209"), (2, "LEFT_SEC"), (10, 0.0), (20, 0.0),
        (0, "LWPOLYLINE"), (5, "20A"), (8, "A-DASH"), (6, "BYLAYER"), (90, 4), (70, 1),
        (10, 0.0), (20, 0.0), (10, 2000.0), (20, 0.0), (10, 2000.0), (20, 1000.0), (10, 0.0), (20, 1000.0),
        (0, "ENDBLK"), (5, "20B"),
    )
    inserts: tuple[tuple[int, object], ...] = (
        (0, "INSERT"), (5, "208"), (8, "0"), (2, "OUTER_SEC"), (10, 28000.0), (20, 7500.0),
        (0, "INSERT"), (5, "20C"), (8, "0"), (2, "LEFT_SEC"), (10, 10000.0), (20, 7500.0), (50, 90.0),
    )
    src = tmp_path / "both_blocked_by_inserts.dxf"
    out = tmp_path / "both_blocked_by_inserts_out.dxf"
    src.write_text(_table_with_blocks_dxf(blocks, inserts), encoding="utf-8")

    bench.translate_with_fake_model(src, out, source_lang="zh", target_lang="fr", display_mode="source_first")
    source_lines = _entities_section_lines(ct._parse_dxf(src.read_text(encoding="utf-8")))
    output_lines = _entities_section_lines(ct._parse_dxf(out.read_text(encoding="utf-8")))
    added_lines = [seg for h, seg in output_lines.items() if h not in source_lines]
    assert not added_lines

    source_handles = {item.handle for item in bench.load_drawing(src).texts}
    added_texts = [item for item in bench.load_drawing(out).texts if item.handle not in source_handles]
    assert len(added_texts) == 5
    assert all(
        15700.0 - 1.0 <= item.box[0] and item.box[2] <= 26300.0 + 1.0
        and 7000.0 - 1.0 <= item.box[1] and item.box[3] <= 10300.0 + 1.0
        for item in added_texts
    )


def test_fake_translation_fr_to_zh_terminates_for_many_short_texts_and_keeps_numbers():
    """fr>zh：纯数字/符号/控制码原样返回；几千条短代号撞重时逐步加长，几秒内返回且互不相同。"""
    import time

    used: set[str] = set()
    passthrough = ("1200", "±0.000", "%%c20", "%%P0.000", "+3.50", "200×300")
    for raw in passthrough:
        assert bench.fake_translation(raw, "zh", used) == raw
    assert not used

    short_texts = ["B", *[f"A{i}" for i in range(2000)], *[f"HEA{i}" for i in range(1500)]]
    start = time.monotonic()
    results = [bench.fake_translation(raw, "zh", used) for raw in short_texts]
    elapsed = time.monotonic() - start

    assert elapsed < 5.0
    assert len(results) == len(short_texts)
    assert len(set(results)) == len(short_texts)
    assert all(bench._CJK.search(val) for val in results)
    assert max(len(val) for val in results) > 2


def test_fake_translation_zh_to_fr_keeps_existing_behavior():
    """zh>fr 分支保持原有行为：输出不含汉字、首字母大写、长度遵循 3.2 倍规则且保留代号。"""
    used: set[str] = set()
    source = "钢结构设计说明"
    first = bench.fake_translation(source, "fr", used)
    assert not bench._CJK.search(first)
    assert first[0].isupper()
    assert 21 <= len(first) <= 40
    assert bench.fake_translation(source, "fr", set()) == first

    again = bench.fake_translation(source, "fr", used)
    assert again != first
    assert not bench._CJK.search(again)

    with_code = bench.fake_translation("栏杆做法详见22J403-1", "fr", used)
    assert not bench._CJK.search(with_code)
    assert with_code.endswith(" 22J403-1")
    assert bench.fake_translation("SG24A65", "fr", used) == "SG24A65"


# ── 转正前阻塞回归测试（多容器说明块、单栏动态分栏 MTEXT、已双语并排表、控制码、居中/同行） ──


def _minimal_r2018_dxf(
    blocks: Sequence[tuple[int, object]],
    entities: Sequence[tuple[int, object]],
    *,
    extra_styles: Sequence[tuple[int, object]] = (),
    style_count: int = 1,
) -> str:
    return _pairs_to_dxf(
        (0, "SECTION"), (2, "HEADER"),
        (9, "$ACADVER"), (1, "AC1032"),
        (9, "$DWGCODEPAGE"), (3, "ANSI_936"),
        (9, "$HANDSEED"), (5, "900"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "LAYER"), (5, "2"), (330, "0"), (100, "AcDbSymbolTable"), (70, "1"),
        (0, "LAYER"), (5, "10"), (330, "2"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
        (2, "0"), (70, "0"), (62, "7"), (6, "CONTINUOUS"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (330, "0"), (100, "AcDbSymbolTable"), (70, str(style_count)),
        (0, "STYLE"), (5, "11"), (330, "3"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "Standard"), (70, "0"), (40, "0.0"), (41, "1.0"), (50, "0.0"), (71, "0"), (42, "300.0"),
        (3, "txt.shx"), (4, "gbcbig.shx"),
        *extra_styles,
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (330, "0"), (100, "AcDbSymbolTable"), (70, "1"),
        (0, "APPID"), (5, "12"), (330, "9"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"),
        (2, "ACAD"), (70, "0"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "BLOCKS"), *blocks, (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"),
        (0, "EOF"),
    )


def _block_entities_by_name(records) -> dict[str, list[list]]:
    from core.formats.cad.cad_geometry import entity_ranges as _entity_ranges

    out: dict[str, list[list]] = {}
    cur_block = ""
    for start, end in _entity_ranges(records):
        etype = records[start].value.strip().upper()
        if etype == "BLOCK":
            cur_block = next((r.value.strip() for r in records[start + 1:end] if r.code == 2), "")
            out.setdefault(cur_block, [])
        elif etype in {"ENDBLK", "SECTION", "ENDSEC"}:
            cur_block = ""
        elif cur_block:
            out.setdefault(cur_block, []).append(records[start:end])
    return out


def test_multi_container_note_blocks_keep_own_translations_and_frames(tmp_path, layout_on):
    """两个不同坐标系的图块各自含说明块：不能撞重 block_id="N1"，各自译文与坐标互不串写、不飞离。"""
    h = 0x100

    def nh() -> str:
        nonlocal h
        h += 1
        return f"{h:X}"

    def make_note_block(name: str, x0: float, y0: float, height: float, clauses: Sequence[str]) -> list[tuple[int, object]]:
        # 给每个图块画自己的封闭图框（足够右侧并排），以及 4 条说明文字。
        fw, fh = 60.0 * height, 30.0 * height
        bl, br, bb, bt = x0 - 2.0 * height, x0 + fw, y0 - fh, y0 + 4.0 * height
        out: list[tuple[int, object]] = [
            (0, "BLOCK"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
            (100, "AcDbBlockBegin"), (2, name), (70, 0), (10, 0.0), (20, 0.0), (30, 0.0),
        ]
        for (ax, ay), (bx, by) in (
            ((bl, bb), (br, bb)), ((br, bb), (br, bt)), ((br, bt), (bl, bt)), ((bl, bt), (bl, bb)),
        ):
            out.extend([
                (0, "LINE"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbLine"),
                (10, ax), (20, ay), (30, 0.0), (11, bx), (21, by), (31, 0.0),
            ])
        for idx, text in enumerate(clauses):
            out.extend([
                (0, "TEXT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
                (10, x0), (20, y0 - idx * 1.8 * height), (30, 0.0), (40, height), (1, text), (7, "Standard"),
            ])
        out.extend([(0, "ENDBLK"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbBlockEnd")])
        return out

    far_clauses = [
        "1. 消火栓立管采用热镀锌钢管焊接连接。",
        "2. 屋顶水箱间应设置水位远程报警装置。",
        "3. 所有穿剪力墙套管均须做柔性防水封堵。",
        "4. 管道试压合格后方可进行防腐保温施工。",
    ]
    near_clauses = [
        "1. 室外排水检查井采用钢筋混凝土预制件。",
        "2. 雨水立管底部应增设混凝土消能支墩。",
        "3. 化粪池进出水管标高以总图实测为准。",
        "4. 埋地给水管覆土深度不得小于零点八米。",
    ]
    blocks = [
        *make_note_block("BLK_FAR", 17_000_000.0, -2_000_000.0, 500.0, far_clauses),
        *make_note_block("BLK_NEAR", 1_000.0, 10_000.0, 300.0, near_clauses),
    ]
    inserts = [
        (0, "INSERT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbBlockReference"),
        (2, "BLK_FAR"), (10, -17_000_000.0), (20, 2_000_000.0), (30, 0.0),
        (0, "INSERT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbBlockReference"),
        (2, "BLK_NEAR"), (10, 0.0), (20, 50_000.0), (30, 0.0),
    ]
    src = tmp_path / "multi_container_notes.dxf"
    out = tmp_path / "multi_container_notes_out.dxf"
    src.write_text(_minimal_r2018_dxf(blocks, inserts), encoding="utf-8")

    mapping = bench.translate_with_fake_model(src, out, source_lang="zh", target_lang="fr", display_mode="source_first")
    by_block = _block_entities_by_name(ct._parse_dxf(out.read_text(encoding="utf-8")))
    far_mtexts = [ent for ent in by_block["BLK_FAR"] if ent[0].value.strip().upper() == "MTEXT"]
    near_mtexts = [ent for ent in by_block["BLK_NEAR"] if ent[0].value.strip().upper() == "MTEXT"]
    assert len(far_mtexts) == 1 and len(near_mtexts) == 1

    far_x = float(next(r.value for r in far_mtexts[0] if r.code == 10))
    near_x = float(next(r.value for r in near_mtexts[0] if r.code == 10))
    # BLK_FAR 译文必须落在 17,000,000 附近，不能被 BLK_NEAR 图框踢飞到 x≈20,000。
    assert abs(far_x - 17_000_000.0) < 30_000.0
    assert abs(near_x - 1_000.0) < 20_000.0

    far_text = "".join(r.value for r in far_mtexts[0] if r.code in {1, 3})
    near_text = "".join(r.value for r in near_mtexts[0] if r.code in {1, 3})
    assert far_text != near_text
    metrics = bench.measure(
        "multi_container_notes",
        bench.load_drawing(src),
        bench.load_drawing(out),
        source_lang="zh",
        target_lang="fr",
        translations=mapping,
    ).summary()
    assert metrics["unplaced"] == 0
    assert metrics["far_count"] == 0


def test_single_column_dynamic_and_unhandled_column_mtext_not_dropped(tmp_path, layout_on):
    """单栏动态 MTEXT（41=0.0）、块内/旋转/非左上对齐分栏 MTEXT 不得被分栏逻辑拦截后静默丢弃。"""
    h = 0x200

    def nh() -> str:
        nonlocal h
        h += 1
        return f"{h:X}"

    def col_mtext(
        x: float, y: float, text: str, *, att: int = 1, rot: float = 0.0,
        col_kind: int = 2, col_count: int = 1, col_w: float = 4000.0, col_h: float = 0.0,
    ) -> list[tuple[int, object]]:
        return [
            (0, "MTEXT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
            (10, x), (20, y), (30, 0.0), (40, 250.0), (41, col_w), (71, att), (72, 5), (1, text),
            (7, "Standard"), (50, rot),
            (101, "Embedded Object"), (70, 1), (10, 1.0), (20, 0.0), (30, 0.0),
            (11, x), (21, y), (31, 0.0), (40, col_w), (41, col_h), (42, 2000.0), (43, 300.0),
            (71, col_kind), (72, col_count), (44, col_w), (45, 300.0),
        ]

    blocks = [
        (0, "BLOCK"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
        (100, "AcDbBlockBegin"), (2, "NOTE_BLK"), (70, 0), (10, 0.0), (20, 0.0), (30, 0.0),
        *col_mtext(0.0, 0.0, "Poteau métallique principal"),
        (0, "ENDBLK"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbBlockEnd"),
    ]
    entities = [
        # 1) 模型空间单栏动态自动高度（BAT 6 中 93 个静默丢弃实体的精确形态：71=2, 72=1, 41=0.0）
        *col_mtext(0.0, 10000.0, "Semelle isolée en béton armé"),
        # 2) 非左上对齐（71=5）定高分栏 MTEXT
        *col_mtext(0.0, 6000.0, "Poutre de liaison transversale", att=5, col_kind=1, col_count=2, col_h=1200.0),
        # 3) 旋转 90° 定高分栏 MTEXT
        *col_mtext(8000.0, 6000.0, "Contreventement vertical", rot=90.0, col_kind=1, col_count=2, col_h=1200.0),
        # 4) 块内单栏动态 MTEXT
        (0, "INSERT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbBlockReference"),
        (2, "NOTE_BLK"), (10, 0.0), (20, 2000.0), (30, 0.0),
        # 5) 真正可由分栏引擎排布的水平左上定高两栏 MTEXT（仍走分栏引擎且不丢译文）
        *col_mtext(
            18000.0, 10000.0,
            "Note générale de charpente métallique et assemblage boulonné",
            att=1, rot=0.0, col_kind=1, col_count=2, col_w=5000.0, col_h=3000.0,
        ),
    ]
    src = tmp_path / "dynamic_col_mtext.dxf"
    out = tmp_path / "dynamic_col_mtext_out.dxf"
    src.write_text(_minimal_r2018_dxf(blocks, entities), encoding="utf-8")

    mapping = bench.translate_with_fake_model(src, out, source_lang="fr", target_lang="zh", display_mode="source_first")
    assert len(mapping) == 5
    metrics = bench.measure(
        "dynamic_col_mtext",
        bench.load_drawing(src),
        bench.load_drawing(out),
        source_lang="fr",
        target_lang="zh",
        translations=mapping,
    ).summary()
    assert metrics["unplaced"] == 0
    assert metrics["translation_entities"] >= 5


def _grid_table_dxf(
    xs: Sequence[float],
    ys: Sequence[float],
    cell_texts: Sequence[tuple[int, int, str, dict[str, object]]],
    *,
    frame: tuple[float, float, float, float] = (0.0, 42000.0, 0.0, 14000.0),
    extra_styles: Sequence[tuple[int, object]] = (),
    style_count: int = 1,
) -> str:
    h = 0x300

    def nh() -> str:
        nonlocal h
        h += 1
        return f"{h:X}"

    entities: list[tuple[int, object]] = []

    def add_line(x1: float, y1: float, x2: float, y2: float) -> None:
        entities.extend([
            (0, "LINE"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbLine"),
            (10, x1), (20, y1), (30, 0.0), (11, x2), (21, y2), (31, 0.0),
        ])

    fl, fr, fb, ft = frame
    for a, b in (((fl, fb), (fr, fb)), ((fr, fb), (fr, ft)), ((fr, ft), (fl, ft)), ((fl, ft), (fl, fb))):
        add_line(a[0], a[1], b[0], b[1])
    for y in ys:
        add_line(xs[0], y, xs[-1], y)
    for x in xs:
        add_line(x, ys[0], x, ys[-1])

    for r, c, value, opts in cell_texts:
        cx = float(opts.get("x", (xs[c] + xs[c + 1]) / 2.0))
        cy = float(opts.get("y", (ys[r] + ys[r + 1]) / 2.0))
        height = float(opts.get("height", 300.0))
        style = str(opts.get("style", "Standard"))
        halign = int(opts.get("halign", 1))
        valign = int(opts.get("valign", 2))
        ent: list[tuple[int, object]] = [
            (0, "TEXT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
            (100, "AcDbText"), (10, cx), (20, cy), (30, 0.0), (40, height), (1, value), (7, style),
        ]
        if opts.get("kind") == "MTEXT":
            ent = [*ent[:5], (100, "AcDbMText"), *ent[6:10], (71, 5), *ent[10:]]
            ent[0] = (0, "MTEXT")
        elif halign or valign:
            ent.extend([(72, halign), (11, cx), (21, cy), (31, 0.0), (100, "AcDbText"), (73, valign)])
        entities.extend(ent)

    return _minimal_r2018_dxf((), entities, extra_styles=extra_styles, style_count=style_count)


def test_side_table_skips_already_bilingual_fr_to_zh_table(tmp_path, layout_on, monkeypatch):
    """fr→zh 原图已中法双语的表绝不整表复制；纯法文单语表仍正常画并排译文表。"""
    import core.formats.cad.cad_layout_core as layout_core

    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    xs = [15000.0, 18500.0, 22500.0, 26500.0]
    ys = [10500.0, 9300.0, 8100.0, 6900.0]

    # 1) 已中法双语表：表头两格已有中法对照，其余若干格只有法文。
    bilingual_cells = [
        (0, 0, "基础编号", {"y": 10150.0, "height": 260.0}),
        (0, 0, "Numéro de fondation", {"y": 9650.0, "height": 180.0}),
        (0, 1, "基础类型", {"y": 10150.0, "height": 260.0}),
        (0, 1, "Type de fondation", {"y": 9650.0, "height": 180.0}),
        (0, 2, "备注", {"y": 10150.0, "height": 260.0}),
        (0, 2, "Remarque", {"y": 9650.0, "height": 180.0}),
        (1, 0, "J-1", {}),
        (1, 1, "Poteau principal", {}),
        (1, 2, "Béton armé", {}),
        (2, 0, "J-2", {}),
        (2, 1, "Poutre secondaire", {}),
        (2, 2, "Soudure chantier", {}),
    ]
    src_bi = tmp_path / "bilingual_fr_zh.dxf"
    out_bi = tmp_path / "bilingual_fr_zh_out.dxf"
    src_bi.write_text(_grid_table_dxf(xs, ys, bilingual_cells), encoding="utf-8")
    bench.translate_with_fake_model(src_bi, out_bi, source_lang="fr", target_lang="zh", display_mode="source_first")
    assert len(_entities_section_lines(ct._parse_dxf(out_bi.read_text(encoding="utf-8")))) == len(
        _entities_section_lines(ct._parse_dxf(src_bi.read_text(encoding="utf-8")))
    )

    # 2) 纯法文单语表：必须仍可正常画并排译文表。
    mono_cells = [
        (0, 0, "Repère", {}), (0, 1, "Désignation", {}), (0, 2, "Section", {}),
        (1, 0, "P1", {}), (1, 1, "Poteau principal", {}), (1, 2, "HEA200", {}),
        (2, 0, "B1", {}), (2, 1, "Poutre secondaire", {}), (2, 2, "IPE300", {}),
    ]
    src_mono = tmp_path / "monolingual_fr_zh.dxf"
    out_mono = tmp_path / "monolingual_fr_zh_out.dxf"
    src_mono.write_text(_grid_table_dxf(xs, ys, mono_cells), encoding="utf-8")
    bench.translate_with_fake_model(src_mono, out_mono, source_lang="fr", target_lang="zh", display_mode="source_first")
    assert len(_entities_section_lines(ct._parse_dxf(out_mono.read_text(encoding="utf-8")))) > len(
        _entities_section_lines(ct._parse_dxf(src_mono.read_text(encoding="utf-8")))
    )


def test_side_table_preserves_cad_rebar_and_diameter_control_codes(tmp_path, layout_on, monkeypatch):
    """并排译文表原样抄写未翻译格时保留 %%132 / %%c / %%p 控制码及原字体样式，不得篡改为字母 x。"""
    import core.formats.cad.cad_layout_core as layout_core

    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    extra_styles = (
        (0, "STYLE"), (5, "15"), (330, "3"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "TSSD_REBAR"), (70, "0"), (40, "0.0"), (41, "0.75"), (50, "0.0"), (71, "0"), (42, "300.0"),
        (3, "tssdeng.shx"), (4, "hztxt.shx"),
    )
    xs = [15000.0, 18000.0, 22500.0, 26500.0]
    ys = [10500.0, 9300.0, 8100.0, 6900.0]
    cells = [
        (0, 0, "编号", {}), (0, 1, "构件名称", {}), (0, 2, "配筋与标高", {}),
        (1, 0, "J-1", {}), (1, 1, "独立基础", {}), (1, 2, "%%13212@150", {"style": "TSSD_REBAR"}),
        (2, 0, "J-2", {}), (2, 1, "基础梁", {}), (2, 2, "%%c22 / %%p0.000", {"style": "TSSD_REBAR"}),
    ]
    src = tmp_path / "rebar_side_table.dxf"
    out = tmp_path / "rebar_side_table_out.dxf"
    src.write_text(_grid_table_dxf(xs, ys, cells, extra_styles=extra_styles, style_count=2), encoding="utf-8")

    bench.translate_with_fake_model(src, out, source_lang="zh", target_lang="fr", display_mode="source_first")
    out_records = ct._parse_dxf(out.read_text(encoding="utf-8"))
    assert len(_entities_section_lines(out_records)) > len(_entities_section_lines(ct._parse_dxf(src.read_text(encoding="utf-8"))))

    from core.formats.cad.cad_geometry import entity_ranges as _entity_ranges

    added_mtexts: list[tuple[str, str]] = []
    for s, e in _entity_ranges(out_records):
        if out_records[s].value.strip().upper() == "MTEXT":
            body = out_records[s + 1:e]
            raw = "".join(r.value for r in body if r.code in {1, 3})
            style = next((r.value.strip() for r in body if r.code == 7), "")
            added_mtexts.append((raw, style))
    raw_texts = [raw for raw, _style in added_mtexts]
    assert any("%%13212@150" in raw for raw in raw_texts)
    assert any("%%c22" in raw and "%%p0.000" in raw for raw in raw_texts)
    assert not any("x12@150" in raw for raw in raw_texts)
    rebar_styles = [style for raw, style in added_mtexts if "%%13212@150" in raw]
    assert rebar_styles == ["TSSD_REBAR"]


@pytest.mark.parametrize("kind", ["TEXT", "MTEXT"])
def test_side_table_copies_backslashes_and_braces_as_shown(tmp_path, layout_on, monkeypatch, kind):
    """并排译文表照抄未翻译格：单行文字的「{}」「\\P」「\\~」照字面，多行文字里转义过的花括号也不能丢。"""
    import core.formats.cad.cad_layout_core as layout_core
    from core.formats.cad.cad_geometry import entity_ranges as _entity_ranges
    from core.formats.cad.cad_single_line import escape_single_line

    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    shown = ["KZ{1}", "A\\P1", "1\\~2", "\\\\3"]
    copied = [escape_single_line(text) for text in shown]
    names = ["独立基础", "基础梁", "框架柱", "剪力墙"]
    ids = copied if kind == "MTEXT" else shown
    cells = [(row, 0, text, {"kind": kind}) for row, text in enumerate(ids)] + [(row, 1, text, {}) for row, text in enumerate(names)]
    content = _grid_table_dxf([15000.0, 18000.0, 22500.0], [10500.0, 9300.0, 8100.0, 6900.0, 5700.0], cells)
    src, out = tmp_path / "in.dxf", tmp_path / "out.dxf"
    src.write_text(content, encoding="utf-8")
    bench.translate_with_fake_model(src, out, source_lang="zh", target_lang="fr", display_mode="source_first")
    records = ct._parse_dxf(out.read_text(encoding="utf-8"))
    added = [
        "".join(r.value for r in records[s + 1:e] if r.code in {1, 3})
        for s, e in _entity_ranges(records)
        if records[s].value == "MTEXT" and any(
            r.code == 10 and not 15000.0 <= float(r.value) <= 22500.0 for r in records[s + 1:e])
    ]
    assert [text for text in added if text in copied] == copied


def test_side_table_geometric_centering_and_horizontal_same_cell_items(tmp_path, layout_on, monkeypatch):
    """并排表识别手动摆在格中央的 72=0 居中文字，并保持同格同行并排项水平排列（不竖叠）。"""
    import core.formats.cad.cad_layout_core as layout_core

    # 1) 纯几何单测：同格同行两项（source_y 相同、source_x 不同）保持同行左右排列，不竖叠。
    cell = ClosedCellBounds(0.0, 2000.0, -800.0, 0.0)
    plan = plan_side_table(
        [cell],
        [
            TableText("n1", 0, "1", 200.0, 0.9, "shx", halign=1, source_y=-400.0, source_x=650.0),
            TableText("n2", 0, "2", 200.0, 0.9, "shx", halign=1, source_y=-400.0, source_x=1350.0),
        ],
        text_boxes=[], segments=[], frame=None,
    )
    assert plan is not None
    by_key = {t.key: t for t in plan.texts}
    assert by_key["n1"].anchor[1] == pytest.approx(by_key["n2"].anchor[1])
    assert by_key["n1"].anchor[0] == pytest.approx(650.0 + plan.dx)
    assert by_key["n2"].anchor[0] == pytest.approx(1350.0 + plan.dx)

    # 2) 端到端 DXF：72=0 手动居中的数值列在新表保持居中（71=5）；贴左短文字保持左对齐（71=4）；
    #    同格同行两项「(1)」「(2)」在新表保持同一水平高度且左一右二。
    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    xs = [15000.0, 18000.0, 21500.0, 26000.0]
    ys = [10500.0, 9300.0, 8100.0, 6900.0]
    cells = [
        (0, 0, "编号", {}),
        (0, 1, "构件名称", {}),
        # 同格同行两项（同一 y=9900，左右分开 x=22800 / 24700）
        (0, 2, "(1)", {"x": 22800.0, "y": 9900.0, "halign": 1, "valign": 2}),
        (0, 2, "(2)", {"x": 24700.0, "y": 9900.0, "halign": 1, "valign": 2}),
        # 72=0（halign=0, valign=0）手动居中放在格中央（2500 宽约 720，左起 16140 -> 中心约 16500 = 格心）
        (1, 0, "2500", {"x": 16140.0, "y": 8550.0, "halign": 0, "valign": 0}),
        (1, 1, "独立基础", {}),
        # 72=0 明显靠左放置的短字（x=21650，紧贴左格线 21500）
        (1, 2, "C30", {"x": 21650.0, "y": 8550.0, "halign": 0, "valign": 0}),
        (2, 0, "2700", {"x": 16140.0, "y": 7350.0, "halign": 0, "valign": 0}),
        (2, 1, "框架柱", {}),
        (2, 2, "C35", {"x": 21650.0, "y": 7350.0, "halign": 0, "valign": 0}),
    ]
    src = tmp_path / "center_and_horiz_side_table.dxf"
    out = tmp_path / "center_and_horiz_side_table_out.dxf"
    src.write_text(_grid_table_dxf(xs, ys, cells), encoding="utf-8")

    bench.translate_with_fake_model(src, out, source_lang="zh", target_lang="fr", display_mode="source_first")
    out_records = ct._parse_dxf(out.read_text(encoding="utf-8"))
    from core.formats.cad.cad_geometry import entity_ranges as _entity_ranges

    mtext_by_raw: dict[str, tuple[float, float, int]] = {}
    for s, e in _entity_ranges(out_records):
        if out_records[s].value.strip().upper() == "MTEXT":
            body = out_records[s + 1:e]
            raw = "".join(r.value for r in body if r.code in {1, 3}).strip()
            x = float(next(r.value for r in body if r.code == 10))
            y = float(next(r.value for r in body if r.code == 20))
            att = int(next(r.value for r in body if r.code == 71))
            mtext_by_raw[raw] = (x, y, att)

    # 72=0 手动居中的数值列 -> 并排表应居中（att=5）
    assert mtext_by_raw["2500"][2] == 5
    assert mtext_by_raw["2700"][2] == 5
    # 72=0 明显靠左的短字 -> 并排表保持左对齐（att=4）
    assert mtext_by_raw["C30"][2] == 4
    # 同格同行两项 (1) 与 (2) -> 同一水平高度、左一右二
    assert mtext_by_raw["(1)"][1] == pytest.approx(mtext_by_raw["(2)"][1])
    assert mtext_by_raw["(1)"][0] < mtext_by_raw["(2)"][0]


def test_single_column_dynamic_mtext_embedded_wrap_width_and_extents(tmp_path, layout_on):
    """单栏动态 MTEXT 在新排版开启时补读 101/44 折行宽、\\H/^J 与 101/43 实排高度，开关关闭路径不变。"""
    from core.formats.cad.cad_bilingual_v3 import resolve_dxf_text_geometry
    from core.formats.cad.cad_geometry import entity_ranges as _entity_ranges

    # 1) 主体组码 41=0 但 101 Embedded Object 44=3000：关路径维持 ref_width=0（1 行），开路径按 101/44 折行。
    long_note = (
        "Remarque generale sur la mise en oeuvre des fondations en beton arme "
        "et verification des ancrages avant coulage complet du massif."
    )
    recs_zero41 = ct._parse_dxf(
        "\n".join(
            f"{code}\n{val}"
            for code, val in [
                (0, "MTEXT"), (5, "A101"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
                (10, 0.0), (20, 10000.0), (30, 0.0), (40, 200.0), (41, 0.0), (71, 1), (72, 5),
                (1, long_note), (7, "Standard"),
                (101, "Embedded Object"), (70, 1), (10, 1.0), (20, 0.0), (30, 0.0),
                (11, 0.0), (21, 10000.0), (31, 0.0), (40, 3000.0), (41, 0.0), (42, 2900.0), (43, 0.0),
                (71, 2), (72, 1), (44, 3000.0), (45, 12.5),
            ]
        )
        + "\n"
    )
    geom_off = resolve_dxf_text_geometry(recs_zero41, use_column_extents=False)
    geom_on = resolve_dxf_text_geometry(recs_zero41, use_column_extents=True)
    assert geom_off.ref_width == pytest.approx(0.0)
    assert geom_off.line_count == 1
    assert geom_on.ref_width == pytest.approx(3000.0)
    assert geom_on.line_count >= 3
    assert geom_on.obb.width <= 3000.0 + 1e-6
    assert geom_on.obb.height > geom_off.obb.height * 2.5

    # 2) 单栏动态 MTEXT 含 \H1.5x; + ^J 换行 + 101/43 实排高（BAT 6 底部说明形态）：
    #    两行短标签保持 line_count==2（不当说明块）；长说明按 101/43 真实高度排在整段原文下方，不压第 2 行。
    recs_two_line = ct._parse_dxf(
        "\n".join(
            f"{code}\n{val}"
            for code, val in [
                (0, "MTEXT"), (5, "A102"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
                (10, 0.0), (20, 5000.0), (30, 0.0), (40, 150.0), (41, 3500.0), (71, 1), (72, 5),
                (1, r"{\H1.5x;Poteau metallique principal}"), (7, "Standard"),
                (101, "Embedded Object"), (70, 1), (10, 1.0), (20, 0.0), (30, 0.0),
                (11, 0.0), (21, 5000.0), (31, 0.0), (40, 3500.0), (41, 0.0), (42, 3200.0), (43, 620.0),
                (71, 2), (72, 1), (44, 3500.0), (45, 12.5),
            ]
        )
        + "\n"
    )
    geom_two = resolve_dxf_text_geometry(recs_two_line, use_column_extents=True)
    assert geom_two.obb.height == pytest.approx(620.0)
    assert geom_two.line_count == 2

    # 3) 端到端 DXF：左侧为单栏动态多行说明（主体 41=0、101/44=12000、101/43=4600、含 \H1.5x; 与 ^J），
    #    右侧放已有障碍文字挡住右侧并排位，译文必须完整落到整段原文真实底边（y=20000-4600=15400）之下。
    h = 0x500

    def nh() -> str:
        nonlocal h
        h += 1
        return f"{h:X}"

    multi_para_raw = (
        r"{\H1.5x;Notes :^J\P"
        r"1. Verifier les dimensions des massifs et la position des tiges d'ancrage avant coulage.^J"
        r"2. Respecter les enrobages minimaux prescrits par la norme en vigueur pour le beton arme.^J"
        r"3. Controler la verticalite des poteaux principaux et le serrage des boulons haute resistance.}"
    )
    entities: list[tuple[int, object]] = [
        (0, "MTEXT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
        (10, 0.0), (20, 20000.0), (30, 0.0), (40, 300.0), (41, 0.0), (71, 1), (72, 5),
        (1, multi_para_raw), (7, "Standard"),
        (101, "Embedded Object"), (70, 1), (10, 1.0), (20, 0.0), (30, 0.0),
        (11, 0.0), (21, 20000.0), (31, 0.0), (40, 12000.0), (41, 0.0), (42, 11800.0), (43, 4600.0),
        (71, 2), (72, 1), (44, 12000.0), (45, 12.5),
        # 右侧障碍文字（纯数字不触发翻译，挡住右侧并排槽位顶部 y=19400..20000）
        (0, "TEXT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, 12500.0), (20, 19400.0), (30, 0.0), (40, 600.0), (1, "101-202-303-404"), (7, "Standard"),
        (0, "TEXT"), (5, nh()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, 12500.0), (20, 18000.0), (30, 0.0), (40, 600.0), (1, "505-606-707-808"), (7, "Standard"),
    ]
    src = tmp_path / "eee0b_dynamic_wrap.dxf"
    out = tmp_path / "eee0b_dynamic_wrap_out.dxf"
    src.write_text(_minimal_r2018_dxf((), entities), encoding="utf-8")

    mapping = bench.translate_with_fake_model(src, out, source_lang="fr", target_lang="zh", display_mode="source_first")
    assert len(mapping) >= 1
    out_records = ct._parse_dxf(out.read_text(encoding="utf-8"))
    added_mtexts = []
    for s, e in _entity_ranges(out_records):
        if out_records[s].value.strip().upper() == "MTEXT":
            body = out_records[s + 1:e]
            handle = next((r.value.strip() for r in body if r.code == 5), "")
            if handle != "501":
                added_mtexts.append(resolve_dxf_text_geometry(out_records[s:e]))
    assert len(added_mtexts) == 1
    tr_geom = added_mtexts[0]
    # 原文顶边 y=20000、真实高度 4600 -> 真实底边 15400；译文顶边必须位于真实底边下方（不压原文第 2–4 行）
    assert tr_geom.local_top <= 20000.0 - 4600.0 + 1e-6
    assert tr_geom.obb.width <= 12500.0


def test_single_column_mtext_extents_width_and_inline_height_prevent_right_overlap(tmp_path, layout_on):
    """新排版开启时补读单栏 101/42 实排宽与标准 MTEXT 的 \\H 字高倍率，防止右侧译文压到原文末尾。"""
    from core.formats.cad.cad_bilingual_v3 import resolve_dxf_text_geometry
    from core.formats.cad.cad_geometry import entity_ranges as _entity_ranges

    # 1) 单栏动态 MTEXT：TTF 字体估算宽约 72，AutoCAD 在 101/42 记录的真实实排宽为 105。
    #    上下紧邻图例文字挡住上方/下方槽位，迫使译文走右侧同行位，必须落在 x >= 105 + 0.5*3.5 之后。
    entities: list[tuple[int, object]] = [
        # 上下多行相邻图例项（纯数字不翻译，模拟多行图例挡住 above / below 外移槽位）
        (0, "TEXT"), (5, "601"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, 0.0), (20, 27.5), (30, 0.0), (40, 3.5), (1, "100-200-300-400"), (7, "Standard"),
        (0, "TEXT"), (5, "60A"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, 0.0), (20, 32.0), (30, 0.0), (40, 3.5), (1, "100-200-300-400"), (7, "Standard"),
        # 左侧色块文字障碍（挡住 left 槽位）
        (0, "TEXT"), (5, "60B"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, -25.0), (20, 21.0), (30, 0.0), (40, 3.5), (1, "000-000"), (7, "Standard"),
        # 待译单栏动态 MTEXT（101/42 = 105.0）
        (0, "MTEXT"), (5, "602"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
        (10, 0.0), (20, 24.5), (30, 0.0), (40, 3.5), (41, 350.0), (71, 1), (72, 5),
        (1, r"{\fArial|b0|i0|c0|p34;Couche de fondation en deux passes egales}"), (7, "Standard"),
        (101, "Embedded Object"), (70, 1), (10, 1.0), (20, 0.0), (30, 0.0),
        (11, 0.0), (21, 24.5), (31, 0.0), (40, 350.0), (41, 0.0), (42, 105.0), (43, 3.6),
        (71, 2), (72, 1), (44, 350.0), (45, 12.0),
        # 下方多行相邻图例项
        (0, "TEXT"), (5, "603"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, 0.0), (20, 16.5), (30, 0.0), (40, 3.5), (1, "300-400-500-600"), (7, "Standard"),
        (0, "TEXT"), (5, "60C"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, 0.0), (20, 12.0), (30, 0.0), (40, 3.5), (1, "300-400-500-600"), (7, "Standard"),
    ]
    src = tmp_path / "legend_extents_width.dxf"
    out = tmp_path / "legend_extents_width_out.dxf"
    src.write_text(_minimal_r2018_dxf((), entities), encoding="utf-8")

    src_records = ct._parse_dxf(src.read_text(encoding="utf-8"))
    mtext_recs = next(
        src_records[s:e]
        for s, e in _entity_ranges(src_records)
        if src_records[s].value.strip().upper() == "MTEXT"
    )
    geom_off = resolve_dxf_text_geometry(mtext_recs, style_fonts={"STANDARD": "ttf"}, use_column_extents=False)
    geom_on = resolve_dxf_text_geometry(mtext_recs, style_fonts={"STANDARD": "ttf"}, use_column_extents=True)
    assert geom_off.obb.width < 85.0
    assert geom_on.obb.width == pytest.approx(105.0)

    mapping = bench.translate_with_fake_model(src, out, source_lang="fr", target_lang="zh", display_mode="source_first")
    assert len(mapping) >= 1
    out_records = ct._parse_dxf(out.read_text(encoding="utf-8"))
    added_mtexts = []
    for s, e in _entity_ranges(out_records):
        if out_records[s].value.strip().upper() == "MTEXT":
            body = out_records[s + 1:e]
            handle = next((r.value.strip() for r in body if r.code == 5), "")
            if handle != "602":
                added_mtexts.append(resolve_dxf_text_geometry(out_records[s:e]))
    assert len(added_mtexts) == 1
    # 译文必须排在 101/42 真实右边缘 105.0 之外，绝不能压在原文末尾
    assert added_mtexts[0].local_left >= 105.0 + 0.5 * 3.5 - 1e-3

    # 2) 无 101 分栏的标准 MTEXT 带整段 \H1.2x; 内联字高倍率：开路径应同步放大字高与估算宽，关路径不变。
    plain_scaled = ct._parse_dxf(
        "\n".join(
            f"{code}\n{val}"
            for code, val in [
                (0, "MTEXT"), (5, "604"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
                (10, 0.0), (20, 1000.0), (30, 0.0), (40, 300.0), (41, 50000.0), (71, 1), (72, 1),
                (1, r"{\fCalibri|b0|i0|c0|p34;\H1.2x;Notice generale sur le calcul de structure}"), (7, "Standard"),
            ]
        )
        + "\n"
    )
    scaled_off = resolve_dxf_text_geometry(plain_scaled, use_column_extents=False)
    scaled_on = resolve_dxf_text_geometry(plain_scaled, use_column_extents=True)
    assert scaled_off.height == pytest.approx(300.0)
    assert scaled_on.height == pytest.approx(360.0)
    assert scaled_on.obb.width == pytest.approx(scaled_off.obb.width * 1.2)




