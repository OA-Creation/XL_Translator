"""双语放不下时缩小中文原文（core.cad_source_shrink，maple 2026-12-04）。"""
from __future__ import annotations

from core.formats.cad.cad_geometry import collect_entities as _collect_entities
from core.formats.cad.cad_layout import FitSettings, _AddedLinePlan
from core.formats.cad.cad_source_shrink import choose_source_scales
from core.formats.cad.cad_translation import _parse_dxf
from core.formats.cad.cad_writeback import MARK_SCALED, read_marker, restore_previous_run
from tests.test_cad_new_features import _drawing, _text
from tests.test_cad_new_features import _translate as _translate_in


def _translate(folder, drawing, translations, **options):
    folder.mkdir(parents=True, exist_ok=True)
    return _translate_in(folder, drawing, translations, **options)

NOTES = {
    "1.本图尺寸以毫米计，标高以米计。": "1. Dimensions are in millimetres; elevations are in metres.",
    "2.墙体均为200厚加气混凝土砌块。": "2. All walls are 200 mm aerated concrete blocks.",
    "3.防火门均设闭门器及顺序器。": "3. Fire doors are fitted with closers and sequencers.",
    "4.卫生间地面比室内低20mm。": "4. Toilet floors are 20 mm lower than the room floor.",
    "5.未注明的门垛均为100mm。": "5. Unmarked door jambs are 100 mm.",
}
TABLE = [("M1021", "木门", "Wooden door"), ("FM1221甲", "甲级防火门", "Class A fire door"),
         ("C1518", "铝合金推拉窗", "Aluminium sliding window"), ("BYC1", "百叶窗", "Louvre")]


def _line(x1, y1, x2, y2):
    return ((0, "LINE"), (5, "AA"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbLine"),
            (10, str(x1)), (20, str(y1)), (30, "0"), (11, str(x2)), (21, str(y2)), (31, "0"))


def _sample(pitch=450, row=480):
    """说明：字高 300、行距 ``pitch``；门窗表：线画格子，行高 ``row``，文字居中。"""
    parts = list(_text("20", "说明：", x=0, y=2400, height=350))
    for n, source in enumerate(NOTES):
        parts += _text(str(30 + n), source, x=0, y=1900 - pitch * n, height=300)
    x0, y0, width = 7000, 2600, 6700
    for r in range(len(TABLE) + 1):
        parts += _line(x0, y0 - r * row, x0 + width, y0 - r * row)
    for c in (0, 1500, 3500, width):
        parts += _line(x0 + c, y0, x0 + c, y0 - len(TABLE) * row)
    translations = {**NOTES, "说明：": "Notes:"}
    for r, (code, name, english) in enumerate(TABLE):
        cy = y0 - r * row - row / 2
        parts += _text(str(60 + r * 2), code, x=x0 + 100, y=cy, height=300,
                       extra=((72, "0"), (73, "2"), (11, str(x0 + 100)), (21, str(cy))))
        parts += _text(str(61 + r * 2), name, x=x0 + 1600, y=cy, height=300,
                       extra=((72, "0"), (73, "2"), (11, str(x0 + 1600)), (21, str(cy))))
        translations[name] = english
    return _drawing(*parts), translations


def _heights(path):
    records = _parse_dxf(path.read_text(encoding="utf-8"))
    return {entity.text: entity.height for entity in _collect_entities(records, lambda text: text)}


def test_crowded_notes_and_table_shrink_the_source_column(tmp_path):
    drawing, translations = _sample()
    before, before_out, _ = _translate(tmp_path / "off", drawing, translations, target_lang="en",
                                       display_mode="source_first", shrink_source=False)
    result, output, messages = _translate(tmp_path / "on", drawing, translations, target_lang="en",
                                          display_mode="source_first")
    assert before.stats.layout_unresolved > 0
    assert result.stats.layout_unresolved == 0
    heights = _heights(output)
    note_heights = {heights[source] for source in NOTES}
    # 整列同一个比例，最低 60%。
    assert len(note_heights) == 1
    note_height = note_heights.pop()
    assert 0.6 * 300 - 1e-6 <= note_height < 300
    # 英文不小于（缩过的）中文 6 成。
    for source, english in NOTES.items():
        assert heights[english] >= 0.6 * heights[source] - 1e-6
    table_heights = {heights[name] for _, name, _ in TABLE}
    assert len(table_heights) == 1 and table_heights.pop() < 300
    # 门窗编号没有译文行，不缩；冒号结尾的标题不缩。
    assert heights["M1021"] == 300
    assert heights["说明："] == 350
    assert result.stats.source_scaled == len(NOTES) + len(TABLE)
    assert any("原文也已缩小" in message for message in messages)
    # 不缩原文时中文原样。
    assert all(_heights(before_out)[source] == 300 for source in NOTES)


def test_source_top_edge_stays_and_rerun_restores(tmp_path):
    drawing, translations = _sample()
    _, output, _ = _translate(tmp_path, drawing, translations, target_lang="en", display_mode="source_first")
    records = _parse_dxf(output.read_text(encoding="utf-8"))
    entities = {entity.text: entity for entity in _collect_entities(records, lambda text: text)}
    first = entities["1.本图尺寸以毫米计，标高以米计。"]
    # 基线对齐的单行文字：顶边 = 插入点 + 字高，缩完仍是 1900 + 300。
    assert abs(first.anchor_y + first.height - 2200) < 1e-6
    marked = [entity for entity in entities.values()
              if (read_marker(records[entity.start + 1:entity.end]) or ("",))[0] == MARK_SCALED]
    assert len(marked) == len(NOTES) + len(TABLE)
    restore_previous_run(records)
    restored = {entity.text: entity for entity in _collect_entities(records, lambda text: text)}
    original = {entity.text: entity for entity in _collect_entities(_parse_dxf(drawing), lambda text: text)}
    assert set(restored) == set(original)
    for text, entity in original.items():
        assert (restored[text].height, restored[text].anchor_x, restored[text].anchor_y) == \
            (entity.height, entity.anchor_x, entity.anchor_y)


def test_loose_spacing_and_translation_only_are_untouched(tmp_path):
    # 行距、行高都宽松：只缩英文就放得下，原文不动，和关掉开关逐字节相同。
    drawing, translations = _sample(pitch=900, row=1200)
    _, on, _ = _translate(tmp_path / "on", drawing, translations, target_lang="en", display_mode="source_first")
    _, off, _ = _translate(tmp_path / "off", drawing, translations, target_lang="en",
                           display_mode="source_first", shrink_source=False)
    assert all(_heights(on)[source] == 300 for source in NOTES)
    assert on.read_bytes() == off.read_bytes()
    # 仅译文：开关不起作用。
    drawing, translations = _sample()
    _, only_on, _ = _translate(tmp_path / "t_on", drawing, translations, target_lang="en")
    _, only_off, _ = _translate(tmp_path / "t_off", drawing, translations, target_lang="en", shrink_source=False)
    assert only_on.read_bytes() == only_off.read_bytes()


def test_nothing_added_means_nothing_scaled():
    drawing, _ = _sample()
    plan = _AddedLinePlan(_parse_dxf(drawing), {}, lambda text: text)
    assert choose_source_scales(plan, FitSettings()) == {}


# ---- 第二期：分栏的设计说明（core.cad_columns） ----

def _column_crowd(y):
    """说明第一栏中文下面 ``y`` 处有一行别的字，后面三栏顶上各有一行字。"""
    from tests.test_cad_columns import GUTTER, LEFT, TOP, WIDTH

    return (
        *_text("B1", "下面的另一段文字", x=LEFT, y=y),
        *(record for index in range(1, 4)
          for record in _text(f"B{index + 2}", "另一段文字", x=LEFT + index * (WIDTH + GUTTER), y=TOP - 2)),
    )


def _mtext_heights(path):
    records = _parse_dxf(path.read_text(encoding="utf-8"))
    return [(entity.text, entity.height, records, entity) for entity in _collect_entities(records, lambda text: text)
            if entity.entity_type == "MTEXT"]


def test_column_notes_shrink_the_chinese_before_going_outside(tmp_path):
    from tests.test_cad_columns import NOTES as COLUMN_NOTES
    from tests.test_cad_columns import _run

    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    off, _, _ = _run(tmp_path / "off", *_column_crowd(168), shrink_source=False)
    on, output, messages = _run(tmp_path / "on", *_column_crowd(168))
    # 只缩英文放不下 → 以前挪到图框外；现在中文缩到 80% 就放得下，留在原位。
    assert len(off.bilingual_outside) == 1
    assert not on.bilingual_outside and not on.bilingual_omitted
    assert on.stats.source_scaled == 1
    assert any("1 处缩到 80%" in message for message in messages)
    mtexts = _mtext_heights(output)
    chinese = next(item for item in mtexts if item[0].startswith(COLUMN_NOTES[0]))
    english = next(item for item in mtexts if item[0].startswith("Design notes"))
    assert chinese[1] == 2.0
    assert english[1] >= 0.6 * chinese[1] - 1e-9
    # 再翻一次：中文恢复原字高，英文删掉。
    records = chinese[2]
    restore_previous_run(records)
    after = [entity for entity in _collect_entities(records, lambda text: text) if entity.entity_type == "MTEXT"]
    assert len(after) == 1 and after[0].height == 2.5


def test_column_notes_go_outside_with_chinese_untouched_when_shrinking_is_not_enough(tmp_path):
    from tests.test_cad_columns import _run

    result, output, _ = _run(tmp_path, *_column_crowd(174))
    assert len(result.bilingual_outside) == 1
    assert result.stats.source_scaled == 0
    assert all(height == 2.5 for text, height, _, _ in _mtext_heights(output) if text.startswith("设计说明"))
