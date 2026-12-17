"""CAD「分图层（可切换）」：原文、仅译文、双语各一个图层（core.cad_layers，maple 2026-12-12）。

样图 tests/fixtures/cad/layered_sample.dxf 由同目录的 make_layered_sample.py 生成：模型空间的单行、多行文字，
块里 0 层的文字，带属性的块参照，改写了文字的标注，一个带图签和视口的布局。
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from core.formats.cad.cad_layers import (
    MARK_LAYER_SOURCE,
    guess_source_code,
    layer_names,
    restore_layered,
)
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline, _parse_dxf
from core.formats.cad.cad_writeback import MARK_ADDED, _entity_ranges, read_marker, restore_previous_run
from tests.test_cad_new_features import _drawing, _text

SAMPLE = Path(__file__).parent / "fixtures" / "cad" / "layered_sample.dxf"
FR = {
    "客厅": "Séjour",
    "厨房": "Cuisine",
    "1.本图尺寸以毫米计。": "1. Les cotes sont en millimètres.",
    "门": "Porte",
    "卧室": "Chambre",
    "见详图": "Voir détail",
    "建筑平面图": "Plan d'architecture",
}


def _run(tmp_path: Path, source: Path = SAMPLE, translations: dict[str, str] = FR, **options):
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "plan.dxf"
    shutil.copy(source, work)
    messages: list[str] = []
    # 这些用例按「仅译文」那一版写断言；默认是双语，见 test_layered_default_is_bilingual。
    options.setdefault("layered_default", "translation")
    result = CadTranslationPipeline(
        converter=None,
        translator=lambda texts, glossary: {text: translations[text] for text in texts if text in translations},
        progress=lambda event: messages.append(event.message),
    ).translate_file(
        work,
        tmp_path / "plan_out.dxf",
        options=CadPipelineOptions(
            target_lang="fr", source_lang="zh", display_mode="layered", bilingual_v3=True, **options,
        ),
    )
    return result, _parse_dxf((tmp_path / "plan_out.dxf").read_text(encoding="utf-8")), messages


def _entities(records):
    return [(records[start].value.strip(), list(records[start + 1:end])) for start, end in _entity_ranges(records)]


def _get(body, code, default=None):
    return next((record.value.strip() for record in body if record.code == code), default)


def _all(body, code):
    return [record.value.strip() for record in body if record.code == code]


def _texts_by_layer(records):
    """可见文字 → 它所在的图层（单行、多行文字和标注的改写文字）。"""
    out: dict[str, set[str]] = {}
    for kind, body in _entities(records):
        if kind in {"TEXT", "MTEXT", "ATTRIB", "DIMENSION"}:
            text = ("" if kind == "DIMENSION" else "".join(_all(body, 3))) + (_get(body, 1) or "")
            out.setdefault(text, set()).add(_get(body, 8, "0"))
    return out


def _layers(records):
    out = {}
    for kind, body in _entities(records):
        if kind == "LAYER":
            out[_get(body, 2)] = {"color": int(_get(body, 62, "7")), "flags": int(_get(body, 70, "0")), "handle": _get(body, 5)}
    return out


def test_each_version_gets_its_own_layer_and_only_the_chosen_one_is_on(tmp_path, monkeypatch):
    # 标注的替代文字另由 cad_dimension_text 翻（*D 图块在标注图层上）；这里只看各版图层
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_DIMENSION_TEXT", "0")
    result, records, messages = _run(tmp_path)
    layers = _layers(records)
    assert {"XLT_ZH", "XLT_FR", "XLT_ZH-FR"} <= set(layers)
    # 默认只开「仅译文」：另外两层关掉（颜色为负），不冻结。
    assert layers["XLT_FR"]["color"] > 0
    assert layers["XLT_ZH"]["color"] < 0 and layers["XLT_ZH-FR"]["color"] < 0
    assert all(layers[name]["flags"] == 0 for name in ("XLT_ZH", "XLT_FR", "XLT_ZH-FR"))
    texts = _texts_by_layer(records)
    # 原文原样挪到原文图层；仅译文图层是仅译文排版；双语图层里原文和译文都在。
    assert texts["客厅"] == {"XLT_ZH", "XLT_ZH-FR"}
    assert texts["Séjour"] == {"XLT_FR"}
    # 双语那一版的译文行是新加的多行文字（带字体格式码），只看是否在双语图层里。
    assert any("Séjour" in text and "XLT_ZH-FR" in layers_of for text, layers_of in texts.items() if text != "Séjour")
    assert texts["Voir détail"] == {"XLT_FR"}
    assert texts["Plan d'architecture"] == {"A-TITLE"}  # 图签：写在复制的布局里，原图层
    # 不用翻的（编号）不动。
    assert texts["A-01"] == {"A-TEXT"}
    assert any("分图层写入" in message for message in messages)
    assert result.stats.changed > 0


def test_moved_text_keeps_the_colour_of_its_original_layer_and_remembers_it(tmp_path):
    _result, records, _messages = _run(tmp_path)
    found = {}
    for kind, body in _entities(records):
        if kind == "TEXT" and _get(body, 1) in {"客厅", "Séjour", "厨房", "门", "Porte"}:
            found[(_get(body, 1), _get(body, 8))] = (_get(body, 62), read_marker(body))
    # 「客厅」原来随层（A-TEXT 是 3 号绿色）：挪到原文图层后写成固定的 3 号色；原图层记在扩展数据里。
    color, marker = found[("客厅", "XLT_ZH")]
    assert color == "3"
    assert marker is not None and marker[0] == MARK_LAYER_SOURCE
    assert json.loads(marker[1]) == {"8": "A-TEXT", "62": None, "420": None}
    # 「厨房」原来自带 5 号色：颜色照旧。
    assert found[("厨房", "XLT_ZH")][0] == "5"
    # 两版译文是新加的（再翻一次时删掉），也记着原图层。
    color, marker = found[("Séjour", "XLT_FR")]
    assert color == "3" and marker == (MARK_ADDED, "A-TEXT")
    # 块里 0 层的文字：随块参照的颜色，写成「随块」，图层开关照样管用。
    assert found[("门", "XLT_ZH")][0] == "0"
    assert found[("Porte", "XLT_FR")][0] == "0"


def test_attributes_become_text_on_the_translated_layers(tmp_path):
    _result, records, _messages = _run(tmp_path)
    attribs = [(kind, _get(body, 1), _get(body, 8)) for kind, body in _entities(records) if kind == "ATTRIB"]
    # 块参照上的属性还是原文，挪到原文图层；两版译文改成单行文字放到各自图层。
    assert attribs == [("ATTRIB", "卧室", "XLT_ZH")]
    texts = _texts_by_layer(records)
    assert texts["Chambre"] == {"XLT_FR"}
    assert "XLT_ZH-FR" in texts["卧室"]


def test_dimensions_are_copied_whole_with_their_own_block(tmp_path):
    _result, records, _messages = _run(tmp_path)
    dimensions = [(_get(body, 1), _get(body, 8), _get(body, 2)) for kind, body in _entities(records) if kind == "DIMENSION"]
    assert len(dimensions) == 3
    blocks = {block for _text, _layer, block in dimensions}
    assert len(blocks) == 3  # 每份标注一个标注图块
    block_names = {_get(body, 2) for kind, body in _entities(records) if kind == "BLOCK"}
    assert blocks <= block_names
    layers = {layer for _text, layer, _block in dimensions}
    assert layers == {"XLT_ZH", "XLT_FR", "XLT_ZH-FR"}


def test_three_named_layer_states_are_saved(tmp_path):
    _result, records, _messages = _run(tmp_path)
    layers = _layers(records)
    states = {}
    for kind, body in _entities(records):
        if kind == "XRECORD" and any(r.code == 301 and r.value.startswith("XL Translator") for r in body):
            handles = _all(body, 330)[2:]
            flags = [int(value) for value in _all(body, 90)]
            states[_get(body, 301)] = dict(zip(handles, flags, strict=True))
            assert _get(body, 91) == "519"
    assert set(states) == {
        "XL Translator: Source ZH", "XL Translator: Translation FR", "XL Translator: Bilingual ZH-FR",
        "XL Translator: Both layouts ZH FR",
    }
    # 每个状态只开自己那一层（图层状态里每层的标志：1 = 关，8 = 可打印）。
    on = {name: [h for h, flag in state.items() if not flag & 1] for name, state in states.items()}
    assert on["XL Translator: Source ZH"] == [layers["XLT_ZH"]["handle"]]
    assert on["XL Translator: Translation FR"] == [layers["XLT_FR"]["handle"]]
    assert on["XL Translator: Bilingual ZH-FR"] == [layers["XLT_ZH-FR"]["handle"]]
    # 复制了布局：第四个状态原文和所选那层同开，原布局、复制的布局一起能看能打印（maple 2026-12-12 选的）。
    assert sorted(on["XL Translator: Both layouts ZH FR"]) == sorted([layers["XLT_ZH"]["handle"], layers["XLT_FR"]["handle"]])
    # 图层表的扩展字典里挂着 ACAD_LAYERSTATES。
    dictionaries = [body for kind, body in _entities(records) if kind == "DICTIONARY"]
    assert any(_get(body, 3) == "ACAD_LAYERSTATES" for body in dictionaries)


def test_layouts_are_copied_once_in_the_chosen_version(tmp_path):
    _result, records, _messages = _run(tmp_path)
    layouts = {}
    for kind, body in _entities(records):
        if kind == "LAYOUT":
            name = next(r.value for i, r in enumerate(body) if r.code == 1 and any(b.code == 100 and b.value == "AcDbLayout" for b in body[:i]))
            layouts[name] = body
    assert "Layout1 FR" in layouts and "Layout1" in layouts
    layers = _layers(records)
    copy_block = _get([r for r in layouts["Layout1 FR"] if r.code == 330][-1:], 330)
    viewports = [body for kind, body in _entities(records) if kind == "VIEWPORT"]
    by_owner: dict[str, list[list]] = {}
    for body in viewports:
        by_owner.setdefault(_get(body, 330), []).append(body)
    copied = by_owner[copy_block]
    original = next(owner_viewports for owner, owner_viewports in by_owner.items() if owner != copy_block)
    inner = lambda group: [body for body in group if _get(body, 69) != "1"]  # noqa: E731
    # 复制的布局：视口冻结原文图层和没选的那层；原布局：冻结两个译文图层；整张图纸的总视口不动。
    assert set(_all(inner(copied)[0], 331)) == {layers["XLT_ZH"]["handle"], layers["XLT_ZH-FR"]["handle"]}
    assert set(_all(inner(original)[0], 331)) == {layers["XLT_FR"]["handle"], layers["XLT_ZH-FR"]["handle"]}
    assert all(not _all(body, 331) for group in (copied, original) for body in group if _get(body, 69) == "1")
    # 原布局图签留原文，复制的布局写所选那一版；都在原图层，不随图层开关变。
    titles = {
        (_get(body, 1), _get(body, 8))
        for kind, body in _entities(records)
        if kind == "TEXT" and _get(body, 67) == "1"
    }
    assert titles == {("建筑平面图", "A-TITLE"), ("Plan d'architecture", "A-TITLE")}


def test_bilingual_default_and_lock_before_sending(tmp_path):
    _result, records, _messages = _run(tmp_path, layered_default="bilingual", layered_lock_others=True)
    layers = _layers(records)
    assert layers["XLT_ZH-FR"]["color"] > 0 and layers["XLT_ZH-FR"]["flags"] == 0
    # 另外两层冻结（1）并锁住（4）。
    assert layers["XLT_ZH"]["flags"] == 5 and layers["XLT_FR"]["flags"] == 5
    layout_names = {r.value for kind, body in _entities(records) if kind == "LAYOUT" for r in body if r.code == 1}
    assert "Layout1 ZH-FR" in layout_names
    states = {_get(body, 301) for kind, body in _entities(records) if kind == "XRECORD" and _get(body, 301)}
    assert "XL Translator: Both layouts ZH ZH-FR" in states


class _EveryText(dict):
    def __contains__(self, text):
        return True

    def __missing__(self, text):
        return f"FR {text}"


def test_layered_default_is_bilingual():
    assert CadPipelineOptions(target_lang="fr").layered_default == "bilingual"


def test_model_space_only_drawing_gets_three_states_and_no_layout(tmp_path):
    plan = Path(__file__).parent / "quality_bench" / "readme_samples" / "floor_plan.dxf"
    _result, records, messages = _run(tmp_path, source=plan, translations=_EveryText())
    states = {_get(body, 301) for kind, body in _entities(records) if kind == "XRECORD" and _get(body, 301)}
    assert states == {
        "XL Translator: Source ZH", "XL Translator: Translation FR", "XL Translator: Bilingual ZH-FR",
    }
    layout_names = [r.value for kind, body in _entities(records) if kind == "LAYOUT" for r in body if r.code == 1]
    assert not any(name.endswith(" FR") for name in layout_names)
    assert not any("Both layouts" in message for message in messages)


def test_translating_the_output_again_starts_from_the_original(tmp_path):
    _first, records, _messages = _run(tmp_path / "first")
    again = tmp_path / "again.dxf"
    shutil.copy(tmp_path / "first" / "plan_out.dxf", again)
    # 还原：原文回到原图层、颜色复原，两版译文、复制的布局和标注图块都删掉。
    restored = _parse_dxf(again.read_text(encoding="utf-8"))
    restore_layered(restored)
    restore_previous_run(restored)
    original = _parse_dxf(SAMPLE.read_text(encoding="utf-8"))
    kinds = ("TEXT", "MTEXT", "ATTRIB", "DIMENSION", "INSERT", "LAYOUT", "BLOCK")
    before = sorted((kind, tuple((r.code, r.value.strip()) for r in body)) for kind, body in _entities(original) if kind in kinds)
    after = sorted((kind, tuple((r.code, r.value.strip()) for r in body)) for kind, body in _entities(restored) if kind in kinds)
    assert after == before
    # 再翻一次：不会多出第二份布局、第二套图层状态。
    _second, records, messages = _run(tmp_path / "second", source=again)
    layout_names = [r.value for kind, body in _entities(records) if kind == "LAYOUT" for r in body if r.code == 1]
    assert layout_names.count("Layout1 FR") == 1
    state_records = [body for kind, body in _entities(records) if kind == "XRECORD" and any(r.code == 301 for r in body)]
    assert len(state_records) == 4
    assert any("已先恢复为原文" in message for message in messages)
    assert sorted(_texts_by_layer(records)["客厅"]) == ["XLT_ZH", "XLT_ZH-FR"]


def test_layer_names_follow_the_language_pair():
    assert layer_names("zh", "fr").all() == ("XLT_ZH", "XLT_FR", "XLT_ZH-FR")
    assert layer_names("zh-CN", "en-US").all() == ("XLT_ZH", "XLT_EN", "XLT_ZH-EN")
    # 原文「自动识别」：按文字猜。
    assert layer_names("auto", "fr", ["客厅", "厨房", "A-01"]).source == "XLT_ZH"
    assert guess_source_code(["Living room"]) == "SRC"
    # 简体译繁体：基本代码一样，带上地区免得撞名。
    names = layer_names("zh-CN", "zh-TW")
    assert len(set(names.all())) == 3


def test_drawing_without_layer_table_still_writes_the_chosen_version(tmp_path):
    # 没有图层表的精简 DXF：建不了图层，退回所选那一版原地写，不报错。
    source = tmp_path / "bare.dxf"
    source.write_text(_drawing(*_text("20", "客厅", x=0, y=0, height=300)), encoding="utf-8")
    result, records, _messages = _run(tmp_path / "out", source=source)
    texts = _texts_by_layer(records)
    assert "Séjour" in texts
    assert result.stats.changed == 1
