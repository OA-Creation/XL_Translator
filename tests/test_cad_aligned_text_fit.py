"""CAD 仅译文：「对齐」「布满」的单行文字不再整条跳过防溢出（内部开关 cad_aligned_text_fit）。

改前：72=3/5 的文字由 CAD 撑满原来两点之间，「标题栏」译成「Bloc titre du projet」，两点只隔 6，
「对齐」的字高被压到原来的两成，防溢出那一步还整条跳过，不缩也不报告。
改后：压缩比比默认比例（0.7）还小的改普通左对齐、字高不变，按旁边的文字照常缩，放不下进报告；
「对齐」明显变短的改居中，字高不变，不让 CAD 放大。
"""
from __future__ import annotations

import pytest

from core.formats.cad.cad_layout import estimate_text_width
from core.internal_switches import CAD_ALIGNED_TEXT_FIT, env_name
from tests.test_cad_new_features import _drawing, _entities, _field, _text, _translate

HEIGHT = 2.5


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setenv(env_name(CAD_ALIGNED_TEXT_FIT), "1")


@pytest.fixture
def switch_off(monkeypatch):
    monkeypatch.setenv(env_name(CAD_ALIGNED_TEXT_FIT), "0")


def _aligned(handle, text, *, x1, x2, mode=3, y=0.0):
    return _text(handle, text, x=x1, y=y, height=HEIGHT,
                 extra=((41, "1.0"), (72, str(mode)), (11, str(x2)), (21, str(y)), (31, "0")))


def _label(output, source_handle="30"):
    return next(body for body in _entities(output, "TEXT") if _field(body, 5) == source_handle)


def _run(tmp_path, drawing, translations, **options):
    return _translate(tmp_path, drawing, translations, target_lang="fr", **options)


TITLE = {"标题栏": "Bloc titre du projet"}


def _title(neighbour_x=15.0, x2=6.0):
    return _drawing(
        *_aligned("30", "标题栏", x1=0, x2=x2),
        *_text("31", "2830X1700", x=neighbour_x, y=0, height=HEIGHT),
    )


def test_switch_off_leaves_aligned_text_to_cad(tmp_path, switch_off):
    result, output, _messages = _run(tmp_path, _title(), TITLE)
    label = _label(output)
    assert _field(label, 72) == "3"
    assert float(_field(label, 40)) == pytest.approx(HEIGHT)
    assert float(_field(label, 11)) == pytest.approx(6.0)
    assert result.stats.layout_fitted == 0


def test_long_aligned_translation_becomes_left_aligned_and_fits_beside_its_neighbour(tmp_path, switch_on):
    result, output, messages = _run(tmp_path, _title(), TITLE)
    label = _label(output)
    assert _field(label, 72) == "0"
    assert float(_field(label, 10)) == pytest.approx(0.0)
    assert float(_field(label, 11)) == pytest.approx(0.0)
    height, factor = float(_field(label, 40)), float(_field(label, 41))
    # 按旁边的标高缩，不是 CAD 那样压成两成。
    assert height * factor < HEIGHT
    assert height * factor > HEIGHT * 0.4 - 1e-9
    assert estimate_text_width("Bloc titre du projet", height, factor, "shx") < 15.0
    assert result.stats.layout_fitted == 1 and result.stats.layout_unresolved == 0
    assert any("已改成普通对齐" in message for message in messages)


def test_long_translation_that_still_does_not_fit_is_reported(tmp_path, switch_on):
    result, _output, _messages = _run(tmp_path, _title(neighbour_x=7.0), TITLE)
    assert result.stats.layout_unresolved == 1
    report = (tmp_path / "plan_out.dxf.report.json").read_text(encoding="utf-8")
    assert "Bloc titre du projet" in report


def test_slightly_longer_translation_stays_aligned(tmp_path, switch_on):
    _result, output, _messages = _run(tmp_path, _title(x2=12.0), {"标题栏": "Cartouche"})
    label = _label(output)
    assert _field(label, 72) == "3"
    assert float(_field(label, 11)) == pytest.approx(12.0)


def test_much_shorter_aligned_translation_is_centred_at_its_original_height(tmp_path, switch_on):
    drawing = _drawing(*_aligned("30", "设备基础平面布置", x1=0, x2=15))
    _result, output, _messages = _run(tmp_path, drawing, {"设备基础平面布置": "Plan"})
    label = _label(output)
    assert _field(label, 72) == "1"
    assert float(_field(label, 40)) == pytest.approx(HEIGHT)
    assert float(_field(label, 11)) == pytest.approx(7.5)
    # 起点按译文宽度重算，看图软件也居中。
    assert float(_field(label, 10)) == pytest.approx(7.5 - estimate_text_width("Plan", HEIGHT, 1.0, "shx") / 2)


def test_shorter_fit_translation_is_left_to_cad(tmp_path, switch_on):
    drawing = _drawing(*_aligned("30", "设备基础平面布置", x1=0, x2=15, mode=5))
    _result, output, _messages = _run(tmp_path, drawing, {"设备基础平面布置": "Plan"})
    label = _label(output)
    assert _field(label, 72) == "5"
    assert float(_field(label, 11)) == pytest.approx(15.0)


def test_long_fit_translation_gets_the_style_width_back(tmp_path, switch_on):
    drawing = _drawing(
        *_text("30", "标题栏", x=0, y=0, height=HEIGHT,
               extra=((41, "0.3"), (72, "5"), (11, "6"), (21, "0"), (31, "0"))),
    )
    _result, output, _messages = _run(tmp_path, drawing, TITLE)
    label = _label(output)
    assert _field(label, 72) == "0"
    # 原来存的 0.3 是 CAD 为原文压出来的；换回样式的 1.0，没有东西挡着就不缩。
    assert float(_field(label, 41)) == pytest.approx(1.0)


def test_bilingual_output_is_untouched(tmp_path, switch_on):
    _result, output, _messages = _run(tmp_path, _title(), TITLE, display_mode="source_first")
    assert _field(_label(output), 72) == "3"
