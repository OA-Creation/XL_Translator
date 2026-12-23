"""多行块属性（AutoCAD 2018 起）的两份文字都写对译文，只送翻一次（v11.4.2 的错）。"""

from __future__ import annotations

import pytest

from core.formats.cad import cad_review
from core.formats.cad.cad_translation import CadPipelineOptions, _parse_dxf
from core.formats.cad.cad_writeback import restore_previous_run
from tests._cad_small_drawing import ENGLISH, drawing, run_translation, text_entity

FIRST, SECOND = "会议室", "注意事项：防火门常闭"


def _attribute(stored, *shown, kind="ATTRIB", tail=()):
    return [
        (0, kind), (5, "31"), (8, "0"), (100, "AcDbText"), (10, 12), (20, 40), (40, 2.5), (1, stored),
        (100, "AcDbAttribute" if kind == "ATTRIB" else "AcDbAttributeDefinition"),
        *([(3, "提示不翻")] if kind == "ATTDEF" else []), (2, "NOTE"), (70, 0), (71, 2),
        (101, "Embedded Object"), (10, 12), (20, 40), (40, 2.5), (41, 60), (71, 1), *shown, (7, "STANDARD"), *tail,
    ]


def _insert(*attribute):
    return [(0, "INSERT"), (5, "30"), (8, "0"), (66, 1), (2, "TB"), (10, 10), (20, 10), *attribute, (0, "SEQEND"), (5, "32")]


def _attribute_texts(records, kind="ATTRIB"):
    """``(存的那份, 显示的那份)``。"""
    start = next(i for i, r in enumerate(records) if r.code == 0 and r.value == kind)
    end = next(i for i in range(start + 1, len(records)) if records[i].code == 0)
    marker = next(i for i in range(start, end) if records[i].code == 101)
    stored = [r.value for r in records[start:marker] if r.code == 1]
    shown = [r.value for r in records[marker:end] if r.code in {1, 3}]
    return "".join(stored), "".join(shown)


SHOWN = f"{FIRST}\\P{SECOND}"


@pytest.mark.parametrize(("stored", "expected"), [
    (FIRST, "Meeting room"),
    (SHOWN, "Meeting room\\PNote: keep fire door closed"),
    (f"{FIRST} {SECOND}", "Meeting room Note: keep fire door closed"),
    ("旧的内容", "Meeting room Note: keep fire door closed"),
])
def test_both_copies_are_translated_and_sent_once(tmp_path, stored, expected):
    content = drawing(*_insert(*_attribute(stored, (1, SHOWN))))
    result, records, sent = run_translation(tmp_path, content)
    assert sent == [FIRST, SECOND]
    assert _attribute_texts(records) == (expected, "Meeting room\\PNote: keep fire door closed")
    assert not result.unresolved


def test_untranslated_line_keeps_its_source(tmp_path):
    content = drawing(*_insert(*_attribute(FIRST, (1, SHOWN))))
    result, records, _sent = run_translation(tmp_path, content, {FIRST: "Meeting room"})
    assert _attribute_texts(records) == ("Meeting room", f"Meeting room\\P{SECOND}")
    assert [item["source"] for item in result.unresolved] == [SECOND]


def test_long_text_in_several_chunks(tmp_path):
    long_english = "Fire door " * 60
    content = drawing(*_insert(*_attribute(FIRST, (3, f"{FIRST}\\P注意"), (1, "事项：防火门常闭"))), *text_entity("设备基坑"))
    _result, records, sent = run_translation(tmp_path, content, {**ENGLISH, SECOND: long_english})
    assert sent == [FIRST, SECOND, "设备基坑"]
    stored, shown = _attribute_texts(records)
    assert stored == "Meeting room"
    assert shown == f"Meeting room\\P{long_english.strip()}"
    assert any(r.value == "Equipment pit" for r in records)


def test_style_changes_in_both_places(tmp_path):
    content = drawing(*_insert(*_attribute(FIRST, (1, SHOWN))))
    _result, records, _sent = run_translation(tmp_path, content, translation_font="compatible")
    start = next(i for i, r in enumerate(records) if r.code == 0 and r.value == "ATTRIB")
    end = next(i for i in range(start + 1, len(records)) if records[i].code == 0)
    assert [r.value for r in records[start:end] if r.code == 7] == ["XLT_TRANSLATION"] * 2


def test_empty_embedded_text_falls_back_to_the_stored_one(tmp_path):
    content = drawing(*_insert(*_attribute(FIRST, (1, ""))))
    _result, records, sent = run_translation(tmp_path, content)
    assert sent == [FIRST]
    assert _attribute_texts(records)[0] == "Meeting room"


def test_attribute_definition_in_a_block(tmp_path):
    blocks = _attribute(FIRST, (1, SHOWN), kind="ATTDEF")
    content = drawing((0, "INSERT"), (5, "30"), (8, "0"), (2, "TB"), (10, 10), (20, 10), blocks=blocks)
    _result, records, sent = run_translation(tmp_path, content)
    assert sent == [FIRST, SECOND]
    assert _attribute_texts(records, "ATTDEF") == ("Meeting room", "Meeting room\\PNote: keep fire door closed")
    assert any(r.code == 3 and r.value == "提示不翻" for r in records)


@pytest.mark.parametrize("mode", ["source_first", "translation_first", "layered"])
@pytest.mark.parametrize("v3", [False, True])
def test_bilingual_keeps_the_source_and_can_be_undone(tmp_path, mode, v3):
    tail = [(1001, "ACAD"), (1000, "别人的数据")]
    content = drawing(*_insert(*_attribute(FIRST, (1, SHOWN), tail=tail)))
    _result, records, sent = run_translation(tmp_path, content, display_mode=mode, bilingual_v3=v3)
    assert sent == [FIRST, SECOND]
    everything = "\n".join(r.value.replace("\\P", " ") for r in records if r.code in {1, 3})
    assert SHOWN in _attribute_texts(records)[1]
    assert "Meeting room" in everything and "keep fire door closed" in everything
    if mode != "layered":
        restore_previous_run(records)
        assert _attribute_texts(records) == (FIRST, SHOWN)
        assert any(r.value == "别人的数据" for r in records)


def test_review_table_rewrites_both_copies(tmp_path):
    result, _records, _sent = run_translation(tmp_path, drawing(*_insert(*_attribute(FIRST, (1, SHOWN)))))
    outcome = cad_review._rewrite_one(
        result.manifest, tmp_path / "in.dxf", result.output, {FIRST: "Conference room"},
        CadPipelineOptions(source_lang="zh", target_lang="en"),
        converter=None, dxf_cache=None, stop_requested=None,
    )
    assert outcome["applied"] == [FIRST]
    records = _parse_dxf(result.output.read_text(encoding="utf-8"))
    assert _attribute_texts(records) == ("Conference room", "Conference room\\PNote: keep fire door closed")
