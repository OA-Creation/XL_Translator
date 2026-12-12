"""CAD 补漏翻：别的布局、尺寸标注 *D 图块和带 <> 的替代文字、多重引线（开关默认关）。

样子照 AutoCAD 存的 DXF 搭（LibreDWG 测试数据 example_2018.dxf、Leader.dxf 核过结构）：
不是当前布局的布局在 BLOCKS 段里叫 *Paper_Space0；标注图上显示的字在组码 2 指向的 *D 图块里；
多重引线写「300 CONTEXT_DATA{」，内容是图块时属性值在「301 }」后面，带代理图形（160 + 310）。
"""

from __future__ import annotations

import pytest

from core.cad_control_codes import freeze_cad_controls
from core.cad_translation import (
    CadPipelineOptions,
    CadTranslationPipeline,
    _parse_dxf,
    extract_cad_text_units,
)
from core.cad_writeback import restore_previous_run


def _dxf(*pairs):
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _on(monkeypatch, *names):
    for name in names:
        monkeypatch.setenv(f"TRANSLATOR_SWITCH_{name.upper()}", "1")


@pytest.fixture(autouse=True)
def _switches_off(monkeypatch):
    # 默认关：不受跑测试的环境变量影响。
    for name in ("cad_other_layouts", "cad_dimension_text", "cad_mleader_text"):
        monkeypatch.setenv(f"TRANSLATOR_SWITCH_{name.upper()}", "0")


def _texts(content, **kwargs):
    return [unit.plain_text for unit in extract_cad_text_units(_parse_dxf(content), **kwargs)]


_LAYOUTS = _dxf(
    (0, "SECTION"), (2, "BLOCKS"),
    (0, "BLOCK"), (2, "*Paper_Space"), (0, "ENDBLK"),
    (0, "BLOCK"), (2, "*Paper_Space0"),
    (0, "TEXT"), (8, "0"), (1, "图签 非当前布局"),
    (0, "ENDBLK"),
    (0, "BLOCK"), (2, "UNUSED"),
    (0, "TEXT"), (8, "0"), (1, "没插的图块"),
    (0, "ENDBLK"),
    (0, "ENDSEC"),
    (0, "SECTION"), (2, "ENTITIES"),
    (0, "TEXT"), (8, "0"), (1, "模型空间文字"),
    (0, "ENDSEC"),
    (0, "EOF"),
)


def test_other_layouts_are_skipped_while_switch_is_off():
    assert _texts(_LAYOUTS) == ["模型空间文字"]


def test_other_layouts_are_read_with_switch_even_without_block_text(monkeypatch):
    _on(monkeypatch, "cad_other_layouts")
    assert _texts(_LAYOUTS) == ["图签 非当前布局", "模型空间文字"]
    assert _texts(_LAYOUTS, include_block_text=False) == ["图签 非当前布局", "模型空间文字"]


def _dimension_drawing(override, shown):
    return _dxf(
        (0, "SECTION"), (2, "BLOCKS"),
        (0, "BLOCK"), (2, "*D1"),
        (0, "LINE"), (8, "0"),
        (0, "MTEXT"), (8, "0"), (1, "\\A1;" + shown),
        (0, "ENDBLK"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "DIMENSION"), (8, "0"), (2, "*D1"), (1, override),
        (0, "ENDSEC"),
        (0, "EOF"),
    )


def test_measurement_placeholder_is_frozen():
    frozen = freeze_cad_controls("<> 通长")
    assert frozen.masked == "⟦1⟧ 通长"
    assert frozen.tokens == ("<>",)


def test_dimension_block_is_not_read_while_switch_is_off():
    assert _texts(_dimension_drawing("见详图", "见详图")) == ["见详图"]


def _translate(tmp_path, content, translations, **option_kwargs):
    source = tmp_path / "drawing.dxf"
    source.write_text(content, encoding="utf-8")
    output = tmp_path / "drawing_en.dxf"
    seen: list[str] = []

    def translate(texts, glossary):
        seen.extend(texts)
        return {text: translations[text] for text in texts if text in translations}

    options = CadPipelineOptions(target_lang="en", source_lang="zh", fit_layout=False, **option_kwargs)
    result = CadTranslationPipeline(converter=None, translator=translate).translate_file(source, output, options=options)
    return output.read_text(encoding="utf-8"), seen, result


def test_dimension_override_with_measurement_is_translated_and_block_follows(tmp_path, monkeypatch):
    _on(monkeypatch, "cad_dimension_text")
    text, seen, result = _translate(
        tmp_path, _dimension_drawing("<> 通长", "1504 通长"), {"⟦1⟧ 通长": "⟦1⟧ full length"},
    )
    # 只送替代文字（<> 冻结），图块里显示的那份不单独送
    assert seen == ["⟦1⟧ 通长"]
    assert "1\n<> full length\n" in text
    assert "1\n\\A1;1504 full length\n" in text
    assert result.stats.changed == 1


def test_dimension_block_without_measurement_shares_translation(tmp_path, monkeypatch):
    _on(monkeypatch, "cad_dimension_text")
    text, seen, _ = _translate(tmp_path, _dimension_drawing("见详图", "见详图"), {"见详图": "See detail"})
    assert seen == ["见详图"]
    assert text.count("See detail") == 2


def test_dimension_override_with_measurement_stays_skipped_while_switch_is_off(tmp_path):
    text, seen, _ = _translate(tmp_path, _dimension_drawing("<> 通长", "1504 通长"), {})
    assert seen == []
    assert "1\n<> 通长\n" in text


def test_dimension_block_left_alone_when_shown_text_does_not_match(tmp_path, monkeypatch):
    _on(monkeypatch, "cad_dimension_text")
    text, _, _ = _translate(
        tmp_path, _dimension_drawing("<> 通长", "1504 另一段"), {"⟦1⟧ 通长": "⟦1⟧ full length"},
    )
    assert "1\n<> full length\n" in text
    assert "1\n\\A1;1504 另一段\n" in text


def test_arc_length_dimension_override_is_read_with_switch(monkeypatch):
    content = _dxf(
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "ARC_DIMENSION"), (8, "0"), (1, "弧长 <>"),
        (0, "ENDSEC"), (0, "EOF"),
    )
    assert _texts(content) == []
    _on(monkeypatch, "cad_dimension_text")
    assert _texts(content) == ["弧长 <>"]


def _leader(context="CONTEXT_DATA{"):
    return _dxf(
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1032"), (9, "$HANDSEED"), (5, "200"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (330, "0"), (100, "AcDbSymbolTable"), (70, "1"),
        (0, "APPID"), (5, "12"), (330, "9"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"),
        (2, "ACAD"), (70, "0"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "MULTILEADER"), (5, "90"), (330, "17"),
        (100, "AcDbEntity"), (8, "0"), (160, "4"), (310, "00010203"),
        (100, "AcDbMLeader"), (270, "2"),
        (300, context), (40, "1.0"), (290, "1"), (304, "消防控制室"),
        (302, "LEADER{"), (304, "LEADER_LINE{"), (305, "}"), (303, "}"),
        (301, "}"),
        (172, "1"), (330, "8E"), (177, "0"), (44, "1.0"), (302, "A1"),
        (330, "8F"), (177, "1"), (44, "1.0"), (302, "配电箱"),
        (294, "0"),
        (0, "ENDSEC"), (0, "EOF"),
    )


def test_autocad_multileader_text_is_missed_while_switch_is_off():
    # AutoCAD 写「CONTEXT_DATA{」：以前的读法只认不带花括号的，引线文字整条漏翻。
    assert _texts(_leader()) == []
    assert _texts(_leader("CONTEXT_DATA")) == ["消防控制室"]


def test_multileader_text_and_block_attributes_are_read_with_switch(monkeypatch):
    _on(monkeypatch, "cad_mleader_text")
    units = extract_cad_text_units(_parse_dxf(_leader()))
    assert [(unit.entity_type, unit.plain_text) for unit in units] == [
        ("MULTILEADER", "消防控制室"), ("MLEADER_ATTR", "A1"), ("MLEADER_ATTR", "配电箱"),
    ]


def test_multileader_translation_drops_stale_proxy_graphics(tmp_path, monkeypatch):
    _on(monkeypatch, "cad_mleader_text")
    text, seen, _ = _translate(
        tmp_path, _leader(), {"消防控制室": "Fire control room", "配电箱": "Distribution box"},
    )
    assert set(seen) == {"消防控制室", "配电箱"}
    assert "304\nFire control room\n" in text
    assert "302\nDistribution box\n" in text
    assert "302\nA1\n" in text
    assert "\n310\n" not in text and "\n160\n" not in text
    # 结构标记没动
    assert "302\nLEADER{\n" in text and "304\nLEADER_LINE{\n" in text


def test_multileader_bilingual_attributes_restore_on_retranslate(tmp_path, monkeypatch):
    _on(monkeypatch, "cad_mleader_text")
    text, _, _ = _translate(
        tmp_path, _leader(), {"消防控制室": "Fire control room", "配电箱": "Distribution box"},
        display_mode="source_first",
    )
    assert "302\n配电箱 / Distribution box\n" in text
    records = _parse_dxf(text)
    assert restore_previous_run(records) >= 1
    restored = [record.value for record in records if record.code in {302, 304}]
    assert "配电箱" in restored and "消防控制室" in restored
    assert not any("Distribution" in value or "Fire" in value for value in restored)
