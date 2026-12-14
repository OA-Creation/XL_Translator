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
from pathlib import Path

import pytest

import core.cad_translation as ct

from core.cad_bilingual_v3 import ClosedCellBounds, OrientedBox, estimate_clean_text_width
from core.cad_layout_core import (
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
    from core.cad_bilingual_v3 import _number_first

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
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "0")
    off = bench.run_samples(tmp_path / "off", SAMPLES[:1])
    monkeypatch.delenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE")
    default = bench.run_samples(tmp_path / "default", SAMPLES[:1])
    assert off == default
    a = (tmp_path / "off" / "dense_rooms_source_first.dxf").read_bytes()
    b = (tmp_path / "default" / "dense_rooms_source_first.dxf").read_bytes()
    assert a == b


def test_side_table_is_removed_when_translated_again(tmp_path, layout_on, monkeypatch):
    import core.cad_layout_core as layout_core
    from core.cad_writeback import restore_previous_run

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
    from core.cad_layout_core import CellText, plan_cell_stack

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
    from core.cad_layout_core import CellText, plan_cell_stack

    cell = ClosedCellBounds(0, 100, 0, 14)
    row = [CellText("a", OrientedBox(20, 7, 30, 10, 0.0), 10.0, 30.0, "Conception"),
           CellText("b", OrientedBox(70, 7, 30, 10, 0.0), 10.0, 30.0)]
    assert plan_cell_stack(cell, row) is None  # 同一行左右两段：不上下重排
    tight = [CellText("a", OrientedBox(20, 7, 30, 10, 0.0), 10.0, 30.0, "Conception")]
    assert plan_cell_stack(cell, tight) is None  # 缩到 70% 也放不下：交给并排表或格外


def test_cell_stack_is_listed_and_undone_when_translated_again(tmp_path, layout_on):
    from core.cad_writeback import restore_previous_run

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
    from core.cad_layout import _entity_ranges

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
    from core.cad_bilingual_v3 import _collect_insert_segments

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
    import core.cad_layout_core as layout_core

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
    import core.cad_layout_core as layout_core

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

