"""拆开写的文字先合成整句再翻（开关 cad_text_merge，默认关；只在仅译文时用）。

竖向拆行的短标签（「设备 / 基坑」）合成一句翻、译文按各行宽度拆回；一个字一个实体的标签
（同一基线，或竖着一列）合成一句翻、译文写进一个字、其余几个字的实体删掉。
"""

from __future__ import annotations

import pytest

from core.formats.cad.cad_text_merge import join_lines, split_translation
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline, _parse_dxf


def _dxf(*pairs):
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _text(handle, text, x, y, *, height=2.5, layer="标注", halign=0, extra=()):
    pairs = [(0, "TEXT"), (5, handle), (8, layer), (10, x), (20, y), (30, 0), (40, height), (1, text)]
    if halign:
        pairs += [(72, halign), (11, x), (21, y), (31, 0)]
    return [*pairs, *extra]


def _drawing(*entities, objects=""):
    return _dxf(
        (0, "SECTION"), (2, "ENTITIES"),
        *[pair for entity in entities for pair in entity],
        (0, "ENDSEC"),
    ) + objects + _dxf((0, "EOF"))


@pytest.fixture(autouse=True)
def _switch(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_TEXT_MERGE", "1")


def _translate(tmp_path, content, translations, **option_kwargs):
    source = tmp_path / "drawing.dxf"
    source.write_text(content, encoding="utf-8")
    output = tmp_path / "drawing_en.dxf"
    seen: list[str] = []

    def translate(texts, glossary):
        seen.extend(texts)
        return {text: translations[text] for text in texts if text in translations}

    options = CadPipelineOptions(**{"target_lang": "en", "source_lang": "zh", "fit_layout": False, **option_kwargs})
    result = CadTranslationPipeline(converter=None, translator=translate).translate_file(source, output, options=options)
    return output.read_text(encoding="utf-8"), seen, result


def _entities(text):
    """输出图纸里每个 TEXT：组码 → 值。"""
    records = _parse_dxf(text)
    found: list[dict[int, str]] = []
    current: dict[int, str] | None = None
    for record in records:
        if record.code == 0:
            current = {} if record.value == "TEXT" else None
            if current is not None:
                found.append(current)
        elif current is not None:
            current.setdefault(record.code, record.value)
    return found


_SPLIT_LABEL = _drawing(_text("A1", "设备", 0, 100), _text("A2", "基坑", 0, 96))


def test_split_label_is_translated_as_one_sentence_and_split_back(tmp_path):
    text, seen, result = _translate(tmp_path, _SPLIT_LABEL, {"设备基坑": "Equipment pit"})
    assert seen == ["设备基坑"]
    lines = [entity[1] for entity in _entities(text)]
    assert lines == ["Equipment", "pit"]
    # 「已翻译」按原来的两条算，和扫描页的「待翻译」对得上
    assert result.stats.changed == 2
    assert result.stats.text_merged == 1
    assert result.stats.content_lost == 0


def test_split_label_stays_two_texts_while_switch_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_TEXT_MERGE", "0")
    _, seen, _ = _translate(tmp_path, _SPLIT_LABEL, {})
    assert seen == ["设备", "基坑"]


def test_split_label_is_left_alone_in_bilingual_mode(tmp_path):
    _, seen, _ = _translate(tmp_path, _SPLIT_LABEL, {}, display_mode="source_first")
    assert seen == ["设备", "基坑"]


@pytest.mark.parametrize("first, second", [
    ("说明：", "钢筋保护层"),      # 以冒号结尾：标题，不是续行
    ("混凝土", "1、钢筋保护层"),   # 下一行是编号条目
    ("泵", "消防水泵房设备"),       # 上一行没写满栏宽
])
def test_lines_that_do_not_continue_are_not_merged(tmp_path, first, second):
    _, seen, _ = _translate(tmp_path, _drawing(_text("A1", first, 0, 100), _text("A2", second, 0, 96)), {})
    assert seen == [first, second]


def test_lines_too_far_apart_or_on_other_layers_are_not_merged(tmp_path):
    far = _drawing(_text("A1", "设备", 0, 100), _text("A2", "基坑", 0, 80))
    _, seen, _ = _translate(tmp_path, far, {})
    assert seen == ["设备", "基坑"]
    other_layer = _drawing(_text("A1", "设备", 0, 100), _text("A2", "基坑", 0, 96, layer="文字"))
    (tmp_path / "b").mkdir()
    _, seen, _ = _translate(tmp_path / "b", other_layer, {})
    assert seen == ["设备", "基坑"]


_SPACED_TITLE = _drawing(*[_text(f"C{index}", char, index * 3.0, 50) for index, char in enumerate("设计说明")])


def test_spaced_characters_become_one_text_and_the_rest_are_removed(tmp_path):
    text, seen, result = _translate(tmp_path, _SPACED_TITLE, {"设计说明": "Design notes"})
    assert seen == ["设计说明"]
    entities = _entities(text)
    # 写进第一个字，其余三个字的实体删掉，不留空文字
    assert [entity[1] for entity in entities] == ["Design notes"]
    assert entities[0][5] == "C0"
    assert result.stats.merged_removed == 3
    assert result.stats.changed == 4
    assert result.stats.content_lost == 0


def test_centered_characters_move_alignment_to_the_middle_of_the_run(tmp_path):
    content = _drawing(*[_text(f"C{index}", char, index * 3.0, 50, halign=1) for index, char in enumerate("配电")])
    text, _, _ = _translate(tmp_path, content, {"配电": "Power distribution"})
    entities = _entities(text)
    assert [entity[1] for entity in entities] == ["Power distribution"]
    # 两个字的中心在 0 和 3：整串居中在 1.5
    assert float(entities[0][11]) == pytest.approx(1.5)


def test_vertical_column_of_characters_is_written_along_the_column(tmp_path):
    content = _drawing(*[_text(f"V{index}", char, 0, 20 - index * 3.0) for index, char in enumerate("配电间")])
    text, seen, result = _translate(tmp_path, content, {"配电间": "Switch room"})
    assert seen == ["配电间"]
    entities = _entities(text)
    assert [entity[1] for entity in entities] == ["Switch room"]
    # 写进最下面那个字，转 90 度从下往上写
    assert entities[0][5] == "V2"
    assert float(entities[0][50]) == pytest.approx(90.0)
    assert float(entities[0][20]) == pytest.approx(14.0)
    assert result.stats.merged_removed == 2


def test_characters_referenced_by_a_group_are_not_merged(tmp_path):
    group = _dxf(
        (0, "SECTION"), (2, "OBJECTS"),
        (0, "GROUP"), (5, "G1"), (340, "C1"),
        (0, "ENDSEC"),
    )
    content = _drawing(*[_text(f"C{index}", char, index * 3.0, 50) for index, char in enumerate("设计说明")], objects=group)
    _, seen, _ = _translate(tmp_path, content, {})
    assert "设计说明" not in seen


def test_merged_label_without_translation_keeps_every_original(tmp_path):
    text, _, result = _translate(tmp_path, _SPACED_TITLE, {})
    assert [entity[1] for entity in _entities(text)] == list("设计说明")
    assert result.stats.merged_removed == 0


def test_join_lines_keeps_chinese_together_and_spaces_latin():
    assert join_lines(["设备", "基坑"]) == "设备基坑"
    assert join_lines(["Fire", "pump room"]) == "Fire pump room"
    assert join_lines(["DN100", "给水管"]) == "DN100 给水管"


def test_split_translation_follows_line_widths():
    def measure(token):
        return float(len(token))

    assert split_translation("Equipment pit", [2.0, 2.0], measure) == ["Equipment", "pit"]
    pieces = split_translation("Fire pump room equipment", [1.0, 3.0], measure)
    assert " ".join(pieces) == "Fire pump room equipment"
    assert len(pieces[0]) < len(pieces[1])
    # 词比行少：后面的行空着（写回时删掉）
    assert split_translation("Pit", [1.0, 1.0, 1.0], measure) == ["Pit", "", ""]
    # 译成中文：一个字一个字地拆
    assert split_translation("设备基坑", [1.0, 1.0], measure) == ["设备", "基坑"]


def _line(x1, y1, x2, y2):
    return [(0, "LINE"), (8, "表格"), (10, x1), (20, y1), (30, 0), (11, x2), (21, y2), (31, 0)]


def test_table_cells_stacked_above_each_other_are_not_merged(tmp_path):
    # 「工程名称 / 图名」在两格里：中间隔着格线
    content = _drawing(
        _text("A1", "工程名称", 0, 100), _line(-1, 98.8, 12, 98.8), _text("A2", "图　　名", 0, 96),
    )
    _, seen, _ = _translate(tmp_path, content, {})
    # 两格各翻各的（开关 cad_cjk_spaces 开着时「图　　名」送去的是「图名」）
    assert seen in (["工程名称", "图　　名"], ["工程名称", "图名"])


def test_characters_in_separate_cells_are_not_merged(tmp_path):
    content = _drawing(_text("C1", "甲", 0, 50), _line(2.7, 49, 2.7, 53), _text("C2", "乙", 3, 50))
    _, seen, _ = _translate(tmp_path, content, {})
    assert "甲乙" not in seen


def test_door_numbers_stacked_close_together_are_not_merged(tmp_path):
    content = _drawing(_text("D1", "FM甲1021", 0, 100), _text("D2", "FM乙1021", 0, 96))
    _, seen, _ = _translate(tmp_path, content, {})
    assert "FM甲1021 FM乙1021" not in seen


def test_merged_texts_go_through_overflow_fitting(tmp_path):
    # 整串跨度里放得下：删掉的几个字不再挡着，译文按整串的位置防溢出
    content = _drawing(
        *[_text(f"C{index}", char, index * 3.0, 50) for index, char in enumerate("设计说明")],
        _text("N1", "图例", 13.0, 50),
    )
    text, _, result = _translate(tmp_path, content, {"设计说明": "Design notes", "图例": "Legend"}, fit_layout=True)
    entities = _entities(text)
    assert [entity[1] for entity in entities] == ["Design notes", "Legend"]
    # 伸到「图例」前面了：按能用的宽度缩了字
    assert result.stats.layout_fitted == 1
    assert float(entities[0][41]) < 1.0
    assert result.stats.content_lost == 0
