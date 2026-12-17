"""CAD 仅译文：四周没有格线的多行文字，译文变长也不压到旁边（内部开关 cad_loose_mtext_fit）。

改前：格子外的多行文字不缩也不报告。图名「说明」译成「General notes」，没设宽度，
一行伸过右边的标高「2830X1700」；设了宽度的说明多折几行，压到下面那条线。
改后：没设宽度的按旁边的文字和线缩（顶对齐的一行缩后插入点下移，基线不动），设了宽度的按下方最近的
线缩，宽度不变；到最小比例还放不下的进报告。
"""
from __future__ import annotations

import pytest

from core.formats.cad.cad_geometry import (
    mtext_extent as _mtext_extent,
    mtext_narrowing,
    mtext_paragraphs as _mtext_paragraphs,
)
from core.internal_switches import CAD_LOOSE_MTEXT_FIT, env_name
from tests.test_cad_cell_mtext_fit import _line, _mtext, _schedule, _translate_schedule
from tests.test_cad_new_features import _drawing, _entities, _field, _text, _translate

HEIGHT = 3.5


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setenv(env_name(CAD_LOOSE_MTEXT_FIT), "1")


@pytest.fixture
def switch_off(monkeypatch):
    monkeypatch.setenv(env_name(CAD_LOOSE_MTEXT_FIT), "0")


def _raw(body):
    return "".join(r.value for r in body if r.code in {1, 3})


def _extent(body):
    raw = _raw(body)
    height = float(_field(body, 40))
    return _mtext_extent(_mtext_paragraphs(raw, height), height, float(_field(body, 41, 0.0)), "shx", mtext_narrowing(raw))


def _run(tmp_path, drawing, translations, **options):
    options = {"target_lang": "en", "fit_default_scale": 1.0, "fit_min_scale": 0.4, **options}
    return _translate(tmp_path, drawing, translations, **options)


def _title_beside_value():
    """顶对齐、没设宽度的图名，右边 18 处是同一行的标高（不翻）。"""
    return _drawing(
        *_mtext("30", "说明", x=0, y=0, attachment=1),
        *_text("31", "2830X1700", x=18, y=-HEIGHT, height=HEIGHT),
    )


TITLE = {"说明": "General notes"}


def test_switch_off_leaves_loose_mtext_as_before(tmp_path, switch_off):
    result, output, _messages = _run(tmp_path, _title_beside_value(), TITLE)
    title = _entities(output, "MTEXT")[0]
    assert float(_field(title, 40)) == pytest.approx(HEIGHT)
    assert mtext_narrowing(_raw(title)) == 1.0
    assert result.stats.layout_fitted == 0


def test_unwrapped_title_shrinks_to_stay_clear_of_the_value_and_keeps_its_baseline(tmp_path, switch_on):
    result, output, _messages = _run(tmp_path, _title_beside_value(), TITLE)
    title = _entities(output, "MTEXT")[0]
    height = float(_field(title, 40))
    width, _total = _extent(title)
    assert result.stats.layout_fitted == 1
    assert height < HEIGHT
    # 停在标高前面（留一点空）。
    assert width < 18
    # 顶对齐：插入点下移了字高差，字底还在原来的位置。
    assert float(_field(title, 20)) - height == pytest.approx(-HEIGHT)
    # 多行文字的组码 11/21 是方向，不动。
    assert _field(title, 11) is None


def test_middle_aligned_title_moves_half_the_height_difference(tmp_path, switch_on):
    drawing = _drawing(
        *_mtext("30", "说明", x=0, y=-HEIGHT / 2, attachment=4),
        *_text("31", "2830X1700", x=18, y=-HEIGHT, height=HEIGHT),
    )
    _result, output, _messages = _run(tmp_path, drawing, TITLE)
    title = _entities(output, "MTEXT")[0]
    height = float(_field(title, 40))
    assert height < HEIGHT
    assert float(_field(title, 20)) - height / 2 == pytest.approx(-HEIGHT)


def test_nothing_in_the_way_means_nothing_changes(tmp_path, switch_on):
    drawing = _drawing(*_mtext("30", "说明", x=0, y=0, attachment=1))
    result, output, _messages = _run(tmp_path, drawing, TITLE)
    title = _entities(output, "MTEXT")[0]
    assert float(_field(title, 40)) == pytest.approx(HEIGHT)
    assert result.stats.layout_fitted == 0


def _note_above_line():
    """设了宽度 30 的说明，下方 12 处有一条横线。"""
    return _drawing(
        *_mtext("30", "设备基础施工前须复核尺寸", x=0, y=0, width=30, attachment=1),
        *_line(-5, -12, 40, -12),
    )


NOTE = {
    "设备基础施工前须复核尺寸":
        "The dimensions of the equipment foundation shall be checked on site before construction starts",
}


def test_wrapped_note_shrinks_above_the_line_below_and_keeps_its_width(tmp_path, switch_on):
    result, output, _messages = _run(tmp_path, _note_above_line(), NOTE)
    note = _entities(output, "MTEXT")[0]
    _width, total = _extent(note)
    assert result.stats.layout_fitted == 1
    assert float(_field(note, 41)) == pytest.approx(30)
    # 顶对齐的往下长：插入点不动，字底在线上方。
    assert float(_field(note, 20)) == pytest.approx(0)
    assert total < 12
    assert result.stats.layout_unresolved == 0


def test_wrapped_note_crosses_the_line_without_the_switch(tmp_path, switch_off):
    _result, output, _messages = _run(tmp_path, _note_above_line(), NOTE)
    note = _entities(output, "MTEXT")[0]
    _width, total = _extent(note)
    assert total > 12


def test_note_that_cannot_fit_at_the_minimum_is_reported(tmp_path, switch_on):
    drawing = _drawing(
        *_mtext("30", "设备基础施工前须复核尺寸", x=0, y=0, width=30, attachment=1),
        *_line(-5, -11, 40, -11),
    )
    result, _output, messages = _run(tmp_path, drawing, NOTE, fit_min_scale=0.6)
    assert result.stats.layout_unresolved == 1
    assert any("已缩到最小字号比例" in message for message in messages)
    report = (tmp_path / "plan_out.dxf.report.json").read_text(encoding="utf-8")
    assert "equipment foundation" in report


def test_mtext_in_a_cell_is_left_to_the_cell_fit(tmp_path, monkeypatch):
    """四面有格线的多行文字照旧归格子那一步管：开关开不开结果一样。"""
    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    monkeypatch.setenv(env_name(CAD_LOOSE_MTEXT_FIT), "0")
    _translate_schedule(tmp_path / "off", _schedule())
    monkeypatch.setenv(env_name(CAD_LOOSE_MTEXT_FIT), "1")
    _translate_schedule(tmp_path / "on", _schedule())
    assert (tmp_path / "off" / "plan_out.dxf").read_bytes() == (tmp_path / "on" / "plan_out.dxf").read_bytes()


def test_bilingual_output_is_untouched(tmp_path, switch_on):
    _result, output, _messages = _run(tmp_path, _title_beside_value(), TITLE, display_mode="source_first")
    for body in _entities(output, "MTEXT"):
        assert float(_field(body, 40)) == pytest.approx(HEIGHT) or "General" not in _raw(body)
