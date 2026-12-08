"""CAD 译成俄文：译文改用 Arial，不再落到中文大字体里按全角画（反馈 #42，开关 cad_cyrillic_font）。

用户的中英文图纸译成俄文后字距特别大、很多字叠在一起，「原字体」「推荐字体」都一样：推荐字体没有俄文的，
退回原样式；原样式是 SHX 加中文大字体，AutoCAD 把西里尔字母从大字体里按汉字宽度画。
"""
from __future__ import annotations

import pytest

from core.cad_writeback import TRANSLATION_STYLE, compatible_font, inline_font
from tests.test_cad_new_features import _drawing, _entities, _field, _text, _translate

SWITCH = "TRANSLATOR_SWITCH_CAD_CYRILLIC_FONT"
TRANSLATIONS = {"设备基坑": "Приямок оборудования", "说明": "Примечание", "1号泵房": "Насосная 1号"}


def _mtext(handle, text, *, y=20):
    return (
        (0, "MTEXT"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
        (10, "0"), (20, str(y)), (30, "0"), (40, "3"), (1, text), (7, "Standard"),
    )


def _sample():
    return _drawing(
        *_text("20", "设备基坑", x=0),
        *_mtext("22", "{\\Ftssdeng.shx;\\fSimSun|b1;说明}"),
        *_text("23", "1号泵房", x=0, y=80),
    )


@pytest.mark.parametrize("translation_font", ["compatible", "original"])
def test_russian_goes_to_an_arial_style_with_either_font_choice(tmp_path, monkeypatch, translation_font):
    monkeypatch.setenv(SWITCH, "1")
    result, output, _ = _translate(tmp_path, _sample(), TRANSLATIONS, target_lang="ru", translation_font=translation_font)
    style = {_field(body, 2): body for body in _entities(output, "STYLE")}[TRANSLATION_STYLE]
    assert (_field(style, 3), _field(style, 4)) == ("arial.ttf", "")
    # AutoCAD 按扩展数据里的字体族名找 TrueType 字体。
    assert [(r.code, r.value) for r in style if r.code >= 1000] == [(1001, "ACAD"), (1000, "Arial"), (1071, "34")]
    texts = {_field(body, 1): body for body in _entities(output, "TEXT")}
    assert _field(texts["Приямок оборудования"], 7) == TRANSLATION_STYLE
    # 译文里还留着汉字的，Arial 画不出汉字，照旧留在原样式。
    assert _field(texts["Насосная 1号"], 7) == "Standard"
    mtext = _entities(output, "MTEXT")[0]
    assert _field(mtext, 7) == TRANSLATION_STYLE
    assert _field(mtext, 1) == "{\\fSimSun|b1;{\\fArial|b0|i0|c0|p34;Примечание}}"
    assert result.stats.restyled == 2


def test_bilingual_mtext_keeps_the_source_style_and_wraps_only_the_russian(tmp_path, monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    _, output, _ = _translate(
        tmp_path, _drawing(*_mtext("22", "说明")), TRANSLATIONS, target_lang="ru", display_mode="source_first",
    )
    mtext = _entities(output, "MTEXT")[0]
    assert _field(mtext, 7) == "Standard"
    assert _field(mtext, 1) == "说明\\P{\\H0.8x;{\\fArial|b0|i0|c0|p34;Примечание}}"


def test_switch_off_keeps_the_old_output(tmp_path, monkeypatch):
    monkeypatch.setenv(SWITCH, "0")
    assert compatible_font("ru") is None and inline_font("ru") is None
    _, output, _ = _translate(tmp_path, _sample(), TRANSLATIONS, target_lang="ru", translation_font="compatible")
    assert TRANSLATION_STYLE not in output.read_text(encoding="utf-8")
    assert "\\fArial|b0" not in output.read_text(encoding="utf-8")


def test_other_targets_are_unchanged_with_the_switch_on(monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    assert compatible_font("en") == ("simplex.shx", "")
    assert compatible_font("zh") == ("gbenor.shx", "gbcbig.shx")
    assert compatible_font("uk") == compatible_font("el") == ("arial.ttf", "")
    assert inline_font("fr") is None and compatible_font("ar") is None


def test_full_width_brackets_become_half_width_so_the_line_still_gets_arial(tmp_path, monkeypatch):
    # 本机复验：带「（）～」的 11 条俄文因为全角符号留在宋体里，字距照旧大。
    monkeypatch.setenv(SWITCH, "1")
    drawing = _drawing(*_text("20", "水泵（备用）", x=0), *_text("21", "1号泵房", x=0, y=40))
    translations = {"水泵（备用）": "Насос（резервный）～2", "1号泵房": "Насосная 1号"}
    _, output, _ = _translate(tmp_path, drawing, translations, target_lang="ru", translation_font="original")
    texts = {_field(body, 1): body for body in _entities(output, "TEXT")}
    assert _field(texts["Насос(резервный)~2"], 7) == TRANSLATION_STYLE
    assert _field(texts["Насосная 1号"], 7) == "Standard"
