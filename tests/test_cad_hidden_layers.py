"""原图上看不见、不打印的文字，双语和分图层里译文也不能露出来；看得见的照常显示。"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from core.formats.cad.cad_geometry import entity_ranges
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline, _parse_dxf
from tests.test_cad_text_coverage import _dxf

# 图层名 → (颜色 62，关着为负；标志 70；打不打印 290；句柄)
LAYERS = {
    "0": (7, 0, 1, "10"), "PLAN": (3, 0, 1, "11"), "CEILING": (3, 0, 1, "12"), "FROZEN": (3, 1, 1, "13"),
    "OFF": (-3, 0, 1, "14"), "DRAFT": (3, 0, 0, "15"), "TAGS": (3, 0, 1, "16"),
}
WORDS = {
    "平面文字": "Plan words", "天花文字": "Ceiling words", "冻结备注": "Frozen words", "关闭备注": "Closed words",
    "草稿备注": "Draft words", "块内文字": "Block words", "可见属性": "Shown tag", "隐藏属性": "Secret tag", "冻结属性": "Cold tag",
}
MODES = [("source_first", "bilingual"), ("translation_first", "bilingual"), ("layered", "bilingual"), ("layered", "translation")]


def _text(handle, layer, y, text, kind="TEXT", flags=None):
    return (
        (0, kind), (5, handle), (100, "AcDbEntity"), (8, layer), (100, "AcDbText"),
        (10, "0"), (20, str(y)), (30, "0"), (40, "3"), (1, text),
        *(((100, "AcDbAttribute"), (2, "T"), (70, flags)) if flags is not None else ()),
    )


def _insert(handle, layer, block, y, *attributes):
    head = ((0, "INSERT"), (5, handle), (100, "AcDbEntity"), (8, layer), (100, "AcDbBlockReference"),
            *(((66, "1"),) if attributes else ()), (2, block), (10, "0"), (20, str(y)), (30, "0"))
    tail = ((0, "SEQEND"), (5, handle + "F"), (8, layer)) if attributes else ()
    return (*head, *(pair for attribute in attributes for pair in attribute), *tail)


def _viewport(handle, number, frozen=None):
    return (
        (0, "VIEWPORT"), (5, handle), (67, "1"), (8, "0"), (10, "0"), (20, "0"), (40, "100"), (41, "100"), (68, "1"), (69, number),
        (72, "1"), *(((331, frozen),) if frozen else ()),
    )


def _drawing() -> str:
    layers = [
        pair for name, (color, flags, plot, handle) in LAYERS.items() for pair in (
            (0, "LAYER"), (5, handle), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
            (2, name), (70, flags), (62, color), (6, "Continuous"), (290, plot),
        )
    ]
    blocks = [
        pair for name, handle, body in (
            ("ROOM", "30", _text("31", "0", 0, "块内文字")), ("TAG", "35", ((0, "POINT"), (5, "36"), (8, "0"), (10, "0"), (20, "0"))),
        ) for pair in ((0, "BLOCK"), (5, handle), (8, "0"), (2, name), (70, "0"), *body, (0, "ENDBLK"), (5, handle + "E"), (8, "0"))
    ]
    return _dxf(
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1027"), (9, "$HANDSEED"), (5, "900"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "LAYER"), (5, "2"), (70, len(LAYERS)), *layers, (0, "ENDTAB"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (70, "1"), (0, "STYLE"), (5, "20"), (100, "AcDbSymbolTableRecord"),
        (100, "AcDbTextStyleTableRecord"), (2, "Standard"), (70, "0"), (40, "0"), (41, "1"), (3, "txt.shx"), (4, "gbcbig.shx"), (0, "ENDTAB"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (70, "1"), (0, "APPID"), (5, "21"), (100, "AcDbSymbolTableRecord"),
        (100, "AcDbRegAppTableRecord"), (2, "ACAD"), (70, "0"), (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "BLOCKS"), *blocks, (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        *_text("41", "PLAN", 0, "平面文字"), *_text("42", "CEILING", 50, "天花文字"), *_text("43", "FROZEN", 100, "冻结备注"),
        *_text("44", "OFF", 150, "关闭备注"), *_text("45", "DRAFT", 200, "草稿备注"),
        *_insert("46", "OFF", "ROOM", 250),
        *_insert("47", "TAGS", "TAG", 300, _text("48", "TAGS", 300, "可见属性", "ATTRIB", 0), _text("49", "TAGS", 350, "隐藏属性", "ATTRIB", 1)),
        *_insert("4A", "FROZEN", "TAG", 400, _text("4B", "TAGS", 400, "冻结属性", "ATTRIB", 0)),
        *_viewport("51", 1), *_viewport("52", 2, "12"), *_viewport("53", 3),
        (0, "ENDSEC"), (0, "SECTION"), (2, "OBJECTS"), (0, "DICTIONARY"), (5, "C"), (330, "0"), (0, "ENDSEC"), (0, "EOF"),
    )


def _run(tmp_path: Path, mode: str, default: str):
    source, output = tmp_path / "plan.dxf", tmp_path / "plan_en.dxf"
    source.write_text(_drawing(), encoding="utf-8")
    CadTranslationPipeline(converter=None, translator=lambda texts, glossary: {text: WORDS[text] for text in texts}).translate_file(
        source, output, options=CadPipelineOptions(target_lang="en", display_mode=mode, layered_default=default, bilingual_v3=True),
    )
    records = _parse_dxf(output.read_text(encoding="utf-8"))
    layers: dict[str, dict[int, str]] = {}
    texts: list[tuple[str, str, str, bool]] = []  # 类型、图层、字、图上看得见并且会打印
    viewports: list[set[str]] = []
    block = insert = ""
    for start, end in entity_ranges(records):
        kind, body = records[start].value.strip(), records[start + 1:end]
        fields: dict[int, str] = {}
        for record in body:
            fields.setdefault(record.code, record.value.strip())
        if kind == "LAYER":
            layers[fields[2]] = fields
        elif kind in {"BLOCK", "ENDBLK"}:
            block = fields.get(2, "") if kind == "BLOCK" else ""
        elif kind in {"INSERT", "MINSERT"}:
            insert = fields[8]
        elif kind == "VIEWPORT":
            viewports.append({record.value.strip() for record in body if record.code == 331})
        elif kind in {"TEXT", "MTEXT", "ATTRIB"}:
            def shown(name: str) -> bool:
                return int(layers[name][62]) > 0 and not int(layers[name][70]) & 1 and layers[name].get(290, "1") != "0"

            visible = shown(fields[8])
            if block == "ROOM":  # 块参照在关着的图层上：块里 0 层的文字跟着不显示
                visible = visible and fields[8] != "0"
            if kind == "ATTRIB":
                visible = visible and not int(fields[70]) & 1 and not int(layers[insert][70]) & 1
            text = "".join(record.value for record in body if record.code in {1, 3}).replace("\\P", " ")
            texts.append((kind, fields[8], text, visible))
    return layers, texts, viewports


@pytest.mark.parametrize("mode,default", MODES)
def test_hidden_text_stays_hidden_and_shown_text_is_translated(tmp_path, mode, default):
    _layers, texts, _viewports = _run(tmp_path, mode, default)
    shown = " | ".join(text for _kind, _layer, text, visible in texts if visible)
    for word in ("Plan words", "Ceiling words", "Shown tag"):
        assert word in shown
    everything = " | ".join(text for _kind, _layer, text, _visible in texts)
    for word in ("Frozen words", "Closed words", "Draft words", "Block words", "Secret tag", "Cold tag"):
        assert word not in shown
        assert word in everything  # 照样翻了，打开图层就看得到


@pytest.mark.parametrize("mode", ["source_first", "translation_first"])
def test_translation_layer_is_frozen_in_the_same_viewport(tmp_path, mode):
    layers, _texts, viewports = _run(tmp_path, mode, "bilingual")
    assert viewports == [set(), {"12", layers["CEILING_TRANS"][5]}, set()]


def test_layered_default_translation_keeps_hidden_text_on_its_own_layer_once(tmp_path):
    _layers, texts, _viewports = _run(tmp_path, "layered", "translation")
    where = Counter((layer, text) for _kind, layer, text, _visible in texts if "Frozen words" in text or "Closed words" in text)
    assert where == {("FROZEN", "Frozen words"): 1, ("OFF", "Closed words"): 1}
