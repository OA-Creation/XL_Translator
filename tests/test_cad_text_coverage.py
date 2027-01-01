"""CAD 补漏翻：别的布局、尺寸标注 *D 图块和带 <> 的替代文字、多重引线（开关默认关）。

样子照 AutoCAD 存的 DXF 搭（LibreDWG 测试数据 example_2018.dxf、Leader.dxf 核过结构）：
不是当前布局的布局在 BLOCKS 段里叫 *Paper_Space0；标注图上显示的字在组码 2 指向的 *D 图块里；
多重引线写「300 CONTEXT_DATA{」，内容是图块时属性值在「301 }」后面，带代理图形（160 + 310）。
"""

from __future__ import annotations

import json

import pytest

from core.formats.cad.cad_control_codes import freeze_cad_controls
from core.formats.cad.cad_translation import (
    CadPipelineOptions,
    CadTranslationPipeline,
    _parse_dxf,
    extract_cad_text_units,
)
from core.formats.cad.cad_writeback import restore_previous_run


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


def test_unread_text_summary_counts_unhandled_types_and_embedded_objects(monkeypatch):
    from core.formats.cad.cad_translation import unread_text_summary

    content = _dxf(
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "ARCALIGNEDTEXT"), (8, "0"), (1, "弧形文字"),
        (0, "TOLERANCE"), (8, "0"), (3, "Standard"), (1, "{\\Fgdt;r}%%v基准 A"),
        (0, "OLE2FRAME"), (8, "0"),
        (0, "IMAGE"), (8, "0"),
        (0, "LINE"), (8, "0"),
        (0, "TEXT"), (8, "0"), (1, "普通文字"),
        (0, "ENDSEC"), (0, "EOF"),
    )
    summary = unread_text_summary(_parse_dxf(content))
    assert summary == {
        "types": {"ARCALIGNEDTEXT": 1, "TOLERANCE": 1},
        "cannot_edit": {"OLE 嵌入对象": 1, "光栅图片": 1},
    }
    # 公差框的 GD&T 符号是 gdt 字体里的字母，和正文分不开：开关开着也不翻，照样列出来
    _on(monkeypatch, "cad_dimension_text")
    assert unread_text_summary(_parse_dxf(content))["types"] == {"ARCALIGNEDTEXT": 1, "TOLERANCE": 1}
    assert _texts(content) == ["普通文字"]


def test_report_lists_unread_text(tmp_path):
    content = _dxf(
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "ARCALIGNEDTEXT"), (8, "0"), (1, "弧形文字"),
        (0, "OLE2FRAME"), (8, "0"),
        (0, "TEXT"), (8, "0"), (1, "普通文字"),
        (0, "ENDSEC"), (0, "EOF"),
    )
    _, _, result = _translate(tmp_path, content, {"普通文字": "Plain text"})
    report = json.loads(result.report.read_text(encoding="utf-8"))
    assert report["unread_text"] == {"types": {"ARCALIGNEDTEXT": 1}, "cannot_edit": {"OLE 嵌入对象": 1}}
    summary = (tmp_path / "drawing_en.dxf.summary.md").read_text(encoding="utf-8")
    assert "程序读不到、原样保留的文字（请人工核对）：ARCALIGNEDTEXT 1 处" in summary
    assert "文字在嵌入对象里、程序改不了：OLE 嵌入对象 1 个" in summary


def test_explicit_republish_retries_through_replace_file(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from core.formats.cad import cad_task_runner
    from core import component_download

    calls: list[int] = []

    def flaky_replace(source, target):
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError("in use")
        source.replace(target)

    monkeypatch.setattr(component_download, "os", SimpleNamespace(replace=flaky_replace, name="nt"))
    monkeypatch.setattr(component_download.time, "sleep", lambda _delay: None)
    work = tmp_path / "work" / "plan.dwg"
    work.parent.mkdir()
    work.write_text("drawing", encoding="utf-8")
    result = SimpleNamespace(output=work, manifest=tmp_path / "m.json", report=tmp_path / "r.json")
    output = tmp_path / "out" / "plan.dwg"
    output.parent.mkdir()
    output.write_bytes(b"previous version")
    cad_task_runner.CadTaskRunner._publish_result(
        SimpleNamespace(_run_id="r1"), result, output, previous_output=output,
    )
    assert output.read_text(encoding="utf-8") == "drawing"
    assert len(calls) == 2


def test_old_chinese_codepage_dxf_writes_french_accents_as_unicode_escapes(tmp_path):
    # 2004 格式、GBK 代码页的 DXF 译法文：重音字母写成 \U+XXXX，读回还是原字母。
    content = _dxf(
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1018"), (9, "$DWGCODEPAGE"), (3, "ANSI_936"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "TEXT"), (8, "0"), (1, "外墙设备"),
        (0, "ENDSEC"), (0, "EOF"),
    )
    source = tmp_path / "old.dxf"
    source.write_bytes(content.encode("gbk"))
    output = tmp_path / "old_fr.dxf"
    options = CadPipelineOptions(target_lang="fr", source_lang="zh", fit_layout=False)
    result = CadTranslationPipeline(
        converter=None, translator=lambda texts, glossary: {"外墙设备": "Équipement de façade, œuvre"},
    ).translate_file(source, output, options=options)
    raw = output.read_bytes()
    assert b"\\U+00C9quipement de fa\\U+00E7ade, \\U+0153uvre" in raw
    assert result.stats.content_lost == 0


def test_fallback_reason_names_letters_missing_from_the_codepage():
    from core.formats.cad.cad_translation import fallback_reason

    lost = [{"source": "Équipement de façade, œuvre"}]
    # é è ê à 在 GBK 的拼音区里有，ç œ ô É 没有：逐个按代码页判断，只报真的存不下的
    reason = fallback_reason(lost, "ANSI_936", has_columns=True)
    assert reason.startswith("译文里的 ") and "ç" in reason and "œ" in reason
    assert reason.endswith("在原图的代码页（ANSI_936）里没有")
    assert fallback_reason([{"source": "Wall demol"}], "ANSI_936", has_columns=True) == "分栏的多行文字"
    assert fallback_reason([{"source": "Wall demol"}], "ANSI_1252", has_columns=False) == ""


@pytest.mark.parametrize("mark", ["\\P", "\\X"])
@pytest.mark.parametrize("answer", ["⟦1⟧\nClear width", "⟦1⟧ Clear width"])
def test_two_line_dimension_keeps_its_lines_and_the_drawn_text_follows(tmp_path, monkeypatch, mark, answer):
    """「<>\\X净宽」：「净宽」在尺寸线下面，译文也在下面；模型把两行并成一行时照样拆开。"""
    _on(monkeypatch, "cad_dimension_text")
    text, seen, result = _translate(
        tmp_path, _dimension_drawing(f"<>{mark}净宽", "1504\\P净宽"), {"⟦1⟧\n净宽": answer},
    )
    assert seen == ["⟦1⟧\n净宽"]
    assert f"1\n<>{mark}Clear width\n" in text
    assert "1\n\\A1;1504\\PClear width\n" in text
    assert result.stats.changed == 1


def test_words_on_both_lines_of_a_dimension_each_stay_on_their_line(tmp_path, monkeypatch):
    _on(monkeypatch, "cad_dimension_text")
    text, _, _ = _translate(
        tmp_path, _dimension_drawing("{\\C1;通长 <>}\\X净宽", "通长 1504\\P净宽"),
        {"通长 ⟦1⟧\n净宽": "Total ⟦1⟧\nClear width"},
    )
    assert "1\n{\\C1;Total <>}\\XClear width\n" in text
    assert "1\n\\A1;Total 1504\\PClear width\n" in text


def test_dimension_answer_with_other_line_count_is_written_whole(tmp_path, monkeypatch):
    _on(monkeypatch, "cad_dimension_text")
    text, _, _ = _translate(
        tmp_path, _dimension_drawing("通长 <>\\X净宽", "通长 1504\\P净宽"), {"通长 ⟦1⟧\n净宽": "Total ⟦1⟧\nclear\nwidth"},
    )
    assert "1\nTotal <>\\Xclear\\Pwidth\n" in text
    assert "通长 1504\\P净宽" in text


@pytest.mark.parametrize("mode,expected", [
    ("source_first", "<>\\X净宽\\PClear width"), ("translation_first", "<>\\XClear width\\P净宽"),
])
def test_bilingual_two_line_dimension_repeats_neither_value_nor_line_mark(tmp_path, monkeypatch, mode, expected):
    _on(monkeypatch, "cad_dimension_text")
    text, _, _ = _translate(
        tmp_path, _dimension_drawing("<>\\X净宽", "1504\\P净宽"), {"⟦1⟧\n净宽": "⟦1⟧\nClear width"}, display_mode=mode,
    )
    assert f"1\n{expected}\n" in text.replace("\\U+51C0\\U+5BBD", "净宽")
    assert text.count("Clear width") == 2
    # 图上显示的那份也只有一个测量值。
    assert text.count("1504") == 1


def test_bilingual_dimension_with_format_inside_a_line_repeats_no_value(tmp_path, monkeypatch):
    _on(monkeypatch, "cad_dimension_text")
    text, _, _ = _translate(
        tmp_path, _dimension_drawing("<>\\X{\\C1;净宽}W", "另一段"), {"⟦1⟧\n净宽W": "⟦1⟧\nClear width W"}, display_mode="source_first",
    )
    assert "1\n<>\\X{\\C1;净宽}W\\P{\\C1;Clear width W}\n" in text.replace("\\U+51C0\\U+5BBD", "净宽")


@pytest.mark.parametrize("v3", [False, True])
@pytest.mark.parametrize("shown", ["1504\\P 净宽", "净宽 \\P1504", "1504\\X净宽"])
def test_drawn_two_line_dimension_gets_a_bilingual_line_in_the_usual_form(tmp_path, monkeypatch, shown, v3):
    """图上显示的那份：行首尾有空格也有译文，字高和字体照别的双语多行文字，测量值只有一个。"""
    _on(monkeypatch, "cad_dimension_text")
    source = shown.replace("1504", "⟦1⟧").replace("\\P", "\n").replace("\\X", "\n")
    text, _, _ = _translate(
        tmp_path, _dimension_drawing(shown.replace("1504", "<>"), shown), {source: source.replace("净宽", "Clear width")},
        display_mode="source_first", bilingual_v3=v3,
    )
    assert text.replace("\\P", " ").count("Clear width") == 2
    assert text.count("1504") == 1
    if not v3:
        assert f"1\n\\A1;{shown}\\P{{\\H0.8x;Clear width}}\n" in text.replace("\\U+51C0\\U+5BBD", "净宽")


@pytest.mark.parametrize("override,answer,expected", [
    ("\\P净宽", "Clear width", "\\PClear width"),
    ("\\X净宽", "Clear width", "\\XClear width"),
    ("净宽\\P", "Clear width", "Clear width\\P"),
    ("\\P<>\\P净宽", "⟦1⟧\nClear width", "\\P<>\\PClear width"),
])
def test_empty_lines_of_a_dimension_are_kept(tmp_path, monkeypatch, override, answer, expected):
    _on(monkeypatch, "cad_dimension_text")
    source = "⟦1⟧\n净宽" if "<>" in override else "净宽"
    text, _, _ = _translate(tmp_path, _dimension_drawing(override, "另一段"), {source: answer})
    assert f"1\n{expected}\n" in text


@pytest.mark.parametrize("mode,expected", [
    ("source_first", "{\\C1;<>\\X净宽\\PClear width}"), ("translation_first", "{\\C1;<>\\XClear width\\P净宽}"),
])
def test_bilingual_dimension_keeps_braces_over_two_lines_paired(tmp_path, monkeypatch, mode, expected):
    _on(monkeypatch, "cad_dimension_text")
    text, _, _ = _translate(
        tmp_path, _dimension_drawing("{\\C1;<>\\X净宽}", "1504\\P净宽"), {"⟦1⟧\n净宽": "⟦1⟧\nClear width"}, display_mode=mode,
    )
    assert f"1\n{expected}\n" in text.replace("\\U+51C0\\U+5BBD", "净宽")
