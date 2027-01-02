"""新排版核心看得见插入的图块里的字：标签、表格格、并排译文表都不压上去。"""
from __future__ import annotations

from pathlib import Path

import pytest

import core.formats.cad.cad_layout_core as layout_core
import core.formats.cad.cad_translation as ct
from core.formats.cad.cad_bilingual_v3 import _BlockSegmentIndex
from core.formats.cad.cad_block_texts import BlockTextBoxes
from core.formats.cad.cad_spatial_index import OrientedBox
from tests.test_cad_layout_core import _entities_section_lines, _pairs_to_dxf, _table_with_blocks_dxf, bench, layout_on  # noqa: F401

Pairs = tuple[tuple[int, object], ...]


def _text(handle: str, x: float, y: float, height: float, text: str, *extra: tuple[int, object]) -> Pairs:
    return (
        (0, "TEXT"), (5, handle), (100, "AcDbEntity"), (8, "0"), *extra, (100, "AcDbText"),
        (10, x), (20, y), (30, 0.0), (40, height), (1, text), (7, "Standard"),
    )


def _block(name: str, handle: str, *body: tuple[int, object]) -> Pairs:
    return ((0, "BLOCK"), (5, handle), (2, name), (10, 0.0), (20, 0.0), *body, (0, "ENDBLK"), (5, handle + "F"))


def _insert(name: str, handle: str, x: float, y: float, *extra: tuple[int, object]) -> Pairs:
    return ((0, "INSERT"), (5, handle), (8, "0"), (2, name), (10, x), (20, y), *extra)


def _translate(tmp_path: Path, blocks: Pairs, entities: Pairs):
    src, out = tmp_path / "src.dxf", tmp_path / "out.dxf"
    src.write_text(_table_with_blocks_dxf(blocks, entities), encoding="utf-8")
    bench.translate_with_fake_model(src, out, source_lang="zh", target_lang="fr", display_mode="source_first")
    known = {item.handle for item in bench.load_drawing(src).texts}
    texts = bench.load_drawing(out).texts
    return [t for t in texts if t.handle not in known], [t for t in texts if t.handle in known], src, out


def _pressed(added, others) -> list[tuple[str, str]]:
    return [
        (a.text, o.text) for a in added for o in others
        if a is not o and bench._overlap_area(a.box, o.box) > 0.05 * min(bench._area(a.box), bench._area(o.box))
    ]


def _boxes(blocks: Pairs, entities: Pairs, own: dict) -> list[OrientedBox]:
    records = ct._parse_dxf(_pairs_to_dxf(
        (0, "SECTION"), (2, "BLOCKS"), *blocks, (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"), (0, "EOF"),
    ))
    return BlockTextBoxes(_BlockSegmentIndex(records), own).of(("SPACE", "0"))


def test_boxes_follow_nested_rotated_scaled_mirrored_and_array_inserts():
    own = {("BLOCK", "TAG"): [OrientedBox(5.0, 1.0, 10.0, 2.0, 0.0)]}
    tag = _block("TAG", "201")

    def one(*extra: tuple[int, object]) -> tuple[float, ...]:
        (box,) = _boxes(tag, _insert("TAG", "301", 100.0, 0.0, *extra), own)
        return tuple(round(v, 6) for v in box.aabb())

    assert one() == (100.0, 0.0, 110.0, 2.0)
    assert one((41, 2.0), (42, 3.0)) == (100.0, 0.0, 120.0, 6.0)
    assert one((50, 90.0)) == (98.0, 0.0, 100.0, 10.0)
    assert one((230, -1.0)) == (-110.0, 0.0, -100.0, 2.0)

    outer = tag + _block("OUTER", "211", *_insert("TAG", "212", 10.0, 0.0))
    (nested,) = _boxes(outer, _insert("OUTER", "301", 100.0, 0.0, (41, 2.0)), own)
    assert nested.aabb() == pytest.approx((120.0, 0.0, 140.0, 2.0))

    array = ((0, "MINSERT"), *_insert("TAG", "301", 0.0, 0.0, (70, 2), (71, 3), (44, 50.0), (45, 20.0))[1:])
    corners = {tuple(round(v) for v in box.aabb()[:2]) for box in _boxes(tag, array, own)}
    assert corners == {(x, y) for x in (0, 50) for y in (0, 20, 40)}


def test_blocks_inserting_each_other_stop():
    blocks = _block("A", "201", *_insert("B", "202", 1.0, 0.0)) + _block("B", "203", *_insert("A", "204", 1.0, 0.0))
    own = {("BLOCK", "B"): [OrientedBox(0.0, 0.0, 1.0, 1.0, 0.0)]}
    assert len(_boxes(blocks, _insert("A", "301", 0.0, 0.0) + _insert("B", "302", 9.0, 0.0), own)) == 2


def test_label_avoids_text_inside_an_inserted_block(tmp_path, layout_on):  # noqa: F811
    added, others, *_ = _translate(
        tmp_path,
        _block("TAG", "201", *_text("202", 0.0, 0.0, 300.0, "ABC-123")),
        _text("401", 5000.0, 3000.0, 350.0, "消防水池") + _insert("TAG", "301", 5000.0, 2600.0),
    )
    assert added
    assert _pressed(added, others) == []


def test_label_avoids_the_translation_written_inside_the_block(tmp_path, layout_on):  # noqa: F811
    added, others, *_ = _translate(
        tmp_path,
        _block("ROOM", "201", *_text("202", 0.0, 0.0, 300.0, "配电室")),
        _text("401", 6000.0, 3500.0, 300.0, "消防水池") + _insert("ROOM", "301", 5000.0, 3500.0),
    )
    inside = [t for t in added if t.box[0] == pytest.approx(5000.0)]
    assert inside, "图块里的字也要有译文"
    label = [t for t in added if t.box[0] < 14000.0 and t not in inside]
    assert label
    assert _pressed(label, [*others, *inside]) == []


def _line(handle: str, x1: float, y1: float, x2: float, y2: float) -> Pairs:
    return ((0, "LINE"), (5, handle), (8, "0"), (10, x1), (20, y1), (11, x2), (21, y2))


def test_label_avoids_a_block_text_moved_inside_its_cell(tmp_path, layout_on):  # noqa: F811
    """图块里格内上下排时原文往上挪：外层的译文避开挪过以后的位置。"""
    lines = [_line(f"2{n:02X}", *seg) for n, seg in enumerate([
        (0, 0, 6000, 0), (0, 1500, 6000, 1500), *[(x, 0, x, 1500) for x in (0, 2000, 4000, 6000)],
    ], 0x10)]
    added, others, *_ = _translate(
        tmp_path,
        _block("ROW", "201", *(pair for line in lines for pair in line),
               *_text("202", 2550.0, 600.0, 300.0, "配电室")),
        _insert("ROW", "301", 4000.0, 2000.0) + _text("401", 6400.0, 3640.0, 300.0, "消防水池"),
    )
    moved = [t for t in others if t.handle.endswith("202")]
    assert moved and moved[0].box[1] > 2900.0, "这张图要真的把原文往上挪"
    label = [t for t in added if t.box[0] < 14000.0]
    assert len(label) == 2
    assert _pressed(label, [*others, *label]) == []


@pytest.mark.parametrize("hide", ["text", "insert"])
def test_invisible_block_text_takes_no_room(tmp_path, layout_on, hide):  # noqa: F811
    label = _text("401", 5000.0, 3000.0, 350.0, "消防水池")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    plain, *_ = _translate(tmp_path / "a", (), label)
    hidden, *_ = _translate(
        tmp_path / "b",
        _block("TAG", "201", *_text("202", 0.0, 0.0, 300.0, "ABC-123", *([(60, 1)] if hide == "text" else []))),
        label + _insert("TAG", "301", 5000.0, 2600.0, *([(60, 1)] if hide == "insert" else [])),
    )
    assert [t.box for t in hidden] == [t.box for t in plain]


def test_side_table_goes_left_when_a_block_text_is_on_the_right(tmp_path, layout_on, monkeypatch):  # noqa: F811
    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    _added, _others, src, out = _translate(
        tmp_path,
        _block("TAG", "201", *_text("202", 0.0, 0.0, 400.0, "ABC-123")),
        _insert("TAG", "301", 29000.0, 8000.0),
    )
    before = _entities_section_lines(ct._parse_dxf(src.read_text(encoding="utf-8")))
    after = _entities_section_lines(ct._parse_dxf(out.read_text(encoding="utf-8")))
    drawn = [line for handle, line in after.items() if handle not in before]
    assert drawn
    assert all(max(x1, x2) < 15700.0 for x1, _y1, x2, _y2 in drawn)


def _table_block(name: str, handle: str) -> Pairs:
    """图块里一张 2×3 的表：x 0–9000，y 0–2200。横线一格一段，外圈不会被当成图框。"""
    xs, ys = (0.0, 3000.0, 6000.0, 9000.0), (2200.0, 1100.0, 0.0)
    body: list[tuple[int, object]] = []
    for n, (y, (x0, x1)) in enumerate((y, pair) for y in ys for pair in zip(xs, xs[1:])):
        body += _line(f"{handle}A{n}", x0, y, x1, y)
    for n, x in enumerate(xs):
        body += _line(f"{handle}B{n}", x, ys[0], x, ys[-1])
    for n, word in enumerate(("构件名称", "混凝土", "备注说明", "框架柱", "框架梁", "钢筋表")):
        body += _text(f"{handle}C{n}", xs[n % 3] + 200.0, ys[n // 3] - 800.0, 350.0, word)
    return _block(name, handle, *body)


def _drawn_in_blocks(tmp_path, monkeypatch, blocks: Pairs, entities: Pairs) -> list[tuple[float, float]]:
    """图块里新画的格线的横坐标（图块坐标）：译文表画在哪一边；没画是空的。"""
    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    folder = tmp_path / f"run{len(list(tmp_path.iterdir()))}"
    folder.mkdir()
    _added, _others, src, out = _translate(folder, blocks, entities)

    def lines(path: Path) -> dict[str, tuple[float, float]]:
        records = ct._parse_dxf(path.read_text(encoding="utf-8"))
        first = next(n for n, r in enumerate(records) if r.code == 2 and r.value.strip() == "BLOCKS")
        last = next(n for n, r in enumerate(records) if r.code == 2 and r.value.strip() == "ENTITIES")
        heads = [n for n, r in enumerate(records) if r.code == 0 and first < n < last]
        found = {}
        for a, b in zip(heads, heads[1:]):
            if records[a].value.strip() == "LINE":
                fields = {r.code: r.value.strip() for r in records[a:b]}
                found[fields[5]] = (float(fields[10]), float(fields[11]))
        return found

    before = lines(src)
    return [xs for handle, xs in lines(out).items() if handle not in before]


# 图框 0–42000 × 0–14000，正中已有一张表（15700–26300 × 7000–10300）；图块里的表宽 9000、高 2200。
def test_side_table_in_a_block_is_drawn_beside_it_when_the_sheet_is_empty_there(tmp_path, layout_on, monkeypatch):  # noqa: F811
    drawn = _drawn_in_blocks(tmp_path, monkeypatch, _table_block("TBL", "201"), _insert("TBL", "301", 15000.0, 2000.0))
    assert drawn and all(min(xs) > 9000.0 for xs in drawn)


@pytest.mark.parametrize("neighbour", ["text", "line", "block"])
def test_side_table_in_a_block_keeps_off_what_is_drawn_around_the_block(tmp_path, layout_on, monkeypatch, neighbour):  # noqa: F811
    blocks = _table_block("TBL", "201") + _block("TAG", "401", *_text("402", 0.0, 0.0, 400.0, "ABC-123"))
    beside = {
        "text": _text("302", 28000.0, 3000.0, 400.0, "ABC-123"),
        "line": _line("302", 28000.0, 1500.0, 28000.0, 5000.0),
        "block": _insert("TAG", "302", 28000.0, 3000.0),
    }[neighbour]
    drawn = _drawn_in_blocks(tmp_path, monkeypatch, blocks, _insert("TBL", "301", 15000.0, 2000.0) + beside)
    assert drawn == []


def test_side_table_in_a_block_needs_room_at_every_insert(tmp_path, layout_on, monkeypatch):  # noqa: F811
    """同一个图块插了两处：一处右边有字、另一处左边出图框，两边都不能画，退回原来那种排在格里的办法。"""
    drawn = _drawn_in_blocks(
        tmp_path, monkeypatch, _table_block("TBL", "201"),
        _insert("TBL", "301", 15000.0, 2000.0) + _text("302", 28000.0, 3000.0, 400.0, "ABC-123")
        + _insert("TBL", "303", 1000.0, 11000.0),
    )
    assert drawn == []


def test_side_table_in_a_nested_rotated_block_keeps_off_the_sheet_text(tmp_path, layout_on, monkeypatch):  # noqa: F811
    blocks = _table_block("TBL", "201") + _block("OUTER", "401", *_insert("TBL", "402", 0.0, 0.0))
    turned = _insert("OUTER", "301", 12000.0, 1000.0, (50, 90.0))  # 竖过来：表的右边朝上
    drawn = _drawn_in_blocks(tmp_path, monkeypatch, blocks, turned + _text("302", 10000.0, 11500.0, 400.0, "ABC-123"))
    assert drawn == []  # 上边有字，下边出图框


def test_two_blocks_do_not_share_one_empty_spot(tmp_path, layout_on, monkeypatch):  # noqa: F811
    """两个图块的表中间只有一块空地：只有一张译文表画在那里。"""
    blocks = _table_block("TBL", "201") + _table_block("TBX", "501")
    one = _insert("TBL", "301", 5000.0, 2000.0)
    facing = _insert("TBX", "302", 34500.0, 4200.0, (50, 180.0))  # 转了半圈：译文表朝左画，和前一张抢同一块
    alone = _drawn_in_blocks(tmp_path, monkeypatch, blocks, one + _insert("TBX", "302", 50000.0, 30000.0))
    both = _drawn_in_blocks(tmp_path, monkeypatch, blocks, one + facing)
    assert both and len(both) * 2 == len(alone)


def test_cell_holding_a_block_text_keeps_it_clear(tmp_path, layout_on):  # noqa: F811
    """格里另有图块画的字：原文、译文都不挪到它上面，也不另画一张缺字的表。"""
    added, others, src, out = _translate(
        tmp_path,
        _block("TAG", "201", *_text("202", 0.0, 0.0, 200.0, "N-01")),
        _insert("TAG", "301", 16900.0, 9300.0),
    )
    assert added
    assert _pressed([*added, *others], others) == []
    before = _entities_section_lines(ct._parse_dxf(src.read_text(encoding="utf-8")))
    after = _entities_section_lines(ct._parse_dxf(out.read_text(encoding="utf-8")))
    assert set(before) == set(after)
