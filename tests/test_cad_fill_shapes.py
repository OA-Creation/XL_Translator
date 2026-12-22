"""并排译文表不盖住直接画在图上的填充、实心块、椭圆、样条线，也不盖住图块里的填充。"""
from __future__ import annotations

import pytest

import core.formats.cad.cad_layout_core as layout_core
import core.formats.cad.cad_translation as ct
from core.formats.cad.cad_bilingual_v3 import _BlockSegmentIndex
from core.formats.cad.cad_fill_shapes import contains_point, hatch_boundary
from tests.test_cad_layout_core import _entities_section_lines, _pairs_to_dxf, _table_with_blocks_dxf, bench, layout_on  # noqa: F401

Pairs = tuple[tuple[int, object], ...]


def _hatch(*loops: Pairs, extra: Pairs = ()) -> Pairs:
    return (
        (0, "HATCH"), (5, "301"), (8, "0"), *extra, (100, "AcDbHatch"), (10, 0.0), (20, 0.0), (30, 0.0),
        (2, "SOLID"), (70, 1), (71, 0), (91, len(loops)), *(pair for loop in loops for pair in loop),
        (75, 0), (76, 1), (98, 1), (10, 1e6), (20, 1e6),
    )


def _rect_loop(x1: float, y1: float, x2: float, y2: float) -> Pairs:
    corners = ((x1, y1), (x2, y1), (x2, y2), (x1, y2))
    return ((92, 3), (72, 0), (73, 1), (93, 4), *(p for x, y in corners for p in ((10, x), (20, y))), (97, 0))


def _drawn_table(tmp_path, monkeypatch, blocks: Pairs, entities: Pairs):
    monkeypatch.setattr(layout_core, "plan_cell_stack", lambda *_args, **_kwargs: None)
    src, out = tmp_path / "src.dxf", tmp_path / "out.dxf"
    src.write_text(_table_with_blocks_dxf(blocks, entities), encoding="utf-8")
    bench.translate_with_fake_model(src, out, source_lang="zh", target_lang="fr", display_mode="source_first")
    before = _entities_section_lines(ct._parse_dxf(src.read_text(encoding="utf-8")))
    after = _entities_section_lines(ct._parse_dxf(out.read_text(encoding="utf-8")))
    return [line for handle, line in after.items() if handle not in before]


SMALL = _hatch(_rect_loop(28000.0, 8000.0, 31000.0, 9000.0))
SHAPES = {
    "hatch": SMALL,
    "hatch_around_the_whole_spot": _hatch(_rect_loop(26400.0, 1000.0, 41000.0, 13000.0)),
    "solid": ((0, "SOLID"), (5, "301"), (8, "0"), (10, 28000.0), (20, 8000.0), (11, 31000.0), (21, 8000.0),
              (12, 28000.0), (22, 9000.0), (13, 31000.0), (23, 9000.0)),
    "ellipse": ((0, "ELLIPSE"), (5, "301"), (8, "0"), (10, 30000.0), (20, 8500.0), (11, 1500.0), (21, 0.0),
                (40, 0.5), (41, 0.0), (42, 6.283185)),
    "spline": ((0, "SPLINE"), (5, "301"), (8, "0"), (10, 28000.0), (20, 8000.0), (10, 29000.0), (20, 9000.0),
               (10, 31000.0), (20, 8100.0)),
}


@pytest.mark.parametrize("shape", SHAPES)
def test_side_table_goes_left_when_a_shape_is_on_the_right(tmp_path, layout_on, monkeypatch, shape):  # noqa: F811
    drawn = _drawn_table(tmp_path, monkeypatch, (), SHAPES[shape])
    assert drawn
    assert all(max(x1, x2) < 15700.0 for x1, _y1, x2, _y2 in drawn)


def test_side_table_goes_left_when_a_block_has_a_fill_on_the_right(tmp_path, layout_on, monkeypatch):  # noqa: F811
    blocks = ((0, "BLOCK"), (5, "201"), (2, "PAD"), (10, 0.0), (20, 0.0),
              *_hatch(_rect_loop(0.0, 0.0, 3000.0, 1000.0)), (0, "ENDBLK"), (5, "20F"))
    insert = ((0, "INSERT"), (5, "302"), (8, "0"), (2, "PAD"), (10, 28000.0), (20, 8000.0))
    drawn = _drawn_table(tmp_path, monkeypatch, blocks, insert)
    assert drawn
    assert all(max(x1, x2) < 15700.0 for x1, _y1, x2, _y2 in drawn)


@pytest.mark.parametrize("entities", [
    (),
    _hatch(_rect_loop(28000.0, 8000.0, 31000.0, 9000.0), extra=((60, 1),)),  # 隐藏的
    _hatch(_rect_loop(28000.0, 1000.0, 31000.0, 2000.0)),  # 不在表旁边
    _hatch(_rect_loop(26400.0, 1000.0, 41000.0, 13000.0), _rect_loop(26500.0, 1100.0, 40900.0, 12900.0)),  # 挖空的洞里
])
def test_side_table_stays_on_the_right_when_nothing_is_there(tmp_path, layout_on, monkeypatch, entities):  # noqa: F811
    drawn = _drawn_table(tmp_path, monkeypatch, (), entities)
    assert drawn
    assert all(min(x1, x2) > 26300.0 for x1, _y1, x2, _y2 in drawn)


def _boundary(*pairs: tuple[int, object]):
    return hatch_boundary(ct._parse_dxf(_pairs_to_dxf(*pairs))[1:])


def test_hatch_edges_lines_arcs_and_ellipses():
    # 半圆：直边 (0,0)→(10,0)，再沿逆时针弧回到 (0,0)。
    ccw = _boundary(*_hatch((
        (92, 1), (93, 2), (72, 1), (10, 0.0), (20, 0.0), (11, 10.0), (21, 0.0),
        (72, 2), (10, 5.0), (20, 0.0), (40, 5.0), (50, 0.0), (51, 180.0), (73, 1), (97, 0),
    )))
    # 顺时针的弧，角度反着记：180→360 实际是上半圆。
    cw = _boundary(*_hatch((
        (92, 1), (93, 2), (72, 1), (10, 0.0), (20, 0.0), (11, 10.0), (21, 0.0),
        (72, 2), (10, 5.0), (20, 0.0), (40, 5.0), (50, 180.0), (51, 360.0), (73, 0), (97, 0),
    )))
    oval = _boundary(*_hatch((
        (92, 1), (93, 1), (72, 3), (10, 0.0), (20, 0.0), (11, 10.0), (21, 0.0), (40, 0.5),
        (50, 0.0), (51, 360.0), (73, 1), (97, 0),
    )))
    for edges in (ccw, cw):
        assert contains_point(edges, 5.0, 3.0)
        assert not contains_point(edges, 5.0, -3.0)
    assert contains_point(oval, 8.0, 1.0)
    assert not contains_point(oval, 0.0, 6.0)


def test_mirrored_and_broken_hatches():
    mirrored = _boundary(*_hatch(_rect_loop(1.0, 0.0, 3.0, 2.0), extra=((230, -1.0),)))
    assert contains_point(mirrored, -2.0, 1.0)
    assert not contains_point(mirrored, 2.0, 1.0)
    assert _boundary((0, "HATCH"), (8, "0")) == []
    assert _boundary((0, "HATCH"), (91, 1), (92, 3), (93, 0), (75, 0)) == []


CIRCLE = ((0, "CIRCLE"), (8, "0"), (6, "DASHED"), (10, 50.0), (20, 50.0), (40, 5.0))
SOLID = ((0, "SOLID"), (8, "0"), (10, 0.0), (20, 0.0), (11, 100.0), (21, 0.0), (12, 0.0), (22, 100.0), (13, 100.0), (23, 100.0))


def _index(block: Pairs, entities: Pairs = ()) -> _BlockSegmentIndex:
    return _BlockSegmentIndex(ct._parse_dxf(_pairs_to_dxf(
        (0, "SECTION"), (2, "BLOCKS"), (0, "BLOCK"), (2, "X"), (10, 0.0), (20, 0.0), *block, (0, "ENDBLK"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"), (0, "EOF"),
    )))


def test_only_the_new_shapes_drawn_in_the_container_itself_are_added():
    """直线、圆别处已经算过：表画在图块里、画在模型空间里，都不因为它们多出障碍。"""
    line = ((0, "LINE"), (8, "0"), (10, 0.0), (20, 0.0), (11, 5.0), (21, 0.0))
    index = _index(CIRCLE + line, CIRCLE + line)
    assert index.segments_in(("BLOCK", "X")) == []
    assert index.segments_in(("SPACE", "0")) == []


def test_spot_inside_a_solid_counts_only_when_the_solid_is_visible():
    spot = [(40.0, 40.0, 60.0, 60.0)]
    insert = ((0, "INSERT"), (2, "X"), (10, 0.0), (20, 0.0))
    hidden = (*SOLID, (60, 1))
    assert _index((), SOLID).segments_in(("SPACE", "0"), spot)
    assert _index(SOLID).segments_in(("BLOCK", "X"), spot)
    assert _index(SOLID, insert).segments_in(("SPACE", "0"), spot)
    assert not _index((), hidden).segments_in(("SPACE", "0"), spot)
    assert not _index(hidden).segments_in(("BLOCK", "X"), spot)
    assert not _index(hidden, insert).segments_in(("SPACE", "0"), spot)


def test_far_shapes_are_skipped_and_the_scan_can_be_stopped():
    class Stop(Exception):
        pass

    def stop() -> None:
        raise Stop

    index = _index((), SOLID)
    assert index.segments_in(("SPACE", "0"), [(500.0, 500.0, 600.0, 600.0)]) == []
    with pytest.raises(Stop):
        index.segments_in(("SPACE", "0"), [(0.0, 0.0, 1.0, 1.0)], stop)
