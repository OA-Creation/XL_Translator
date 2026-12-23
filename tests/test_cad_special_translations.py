"""译文以「((」、「(setq」这类程序代码的写法开头，或只有看不见的格式代码时，照样出图（v11.4.2 的错）。"""

from __future__ import annotations

import json

import pytest

from core.formats.cad import cad_translation
from core.formats.cad.cad_translation import _parse_dxf, extract_cad_text_units
from tests._cad_small_drawing import ENGLISH, drawing, dxf, run_translation, text_entity

MODES = [("translation", False), ("source_first", False), ("source_first", True), ("layered", True)]


@pytest.mark.parametrize(("mode", "v3"), MODES)
@pytest.mark.parametrize("reply", ["((a) + (b)) total", "(setq total", "\\U+0028\\U+0028a", "{((a}", "%%u((a", "a\nb"])
def test_any_translation_still_produces_the_drawing(tmp_path, reply, mode, v3):
    content = drawing(*text_entity("设备基坑"), *text_entity("会议室", "41"))
    result, records, _sent = run_translation(
        tmp_path, content, {"设备基坑": reply, "会议室": "Meeting room"}, display_mode=mode, bilingual_v3=v3,
    )
    assert not result.unresolved
    assert any(reply.replace("\n", " ")[-3:] in r.value.replace("\\P", " ") for r in records if r.code in {1, 3})


@pytest.mark.parametrize(("mode", "v3"), MODES)
@pytest.mark.parametrize("reply", ["{}", "\\P\\P", "\\H2x;"])
def test_invisible_translation_keeps_the_source(tmp_path, reply, mode, v3):
    result, records, _sent = run_translation(tmp_path, drawing(*text_entity("设备基坑")), {"设备基坑": reply}, display_mode=mode, bilingual_v3=v3)
    assert result.unresolved == [{"source": "设备基坑", "reason": "译文为空"}]
    assert any(r.code == 1 and r.value == "设备基坑" for r in records)


def test_program_code_in_the_source_is_not_counted_as_a_translation(tmp_path):
    # 原图本来就有一段程序代码，译文又恰好和它一模一样。
    code = "((a) + (b)) total"
    result, records, sent = run_translation(tmp_path, drawing(*text_entity(code, "41"), *text_entity("设备基坑")), {"设备基坑": code})
    assert sent == ["设备基坑"]
    assert sum(r.value == code for r in records) == 2
    assert not result.unresolved


def test_missing_text_is_still_refused(tmp_path, monkeypatch):
    # 真少了一段字时照样拦下，不能因为放过「((」就什么都放过。
    real = cad_translation._write_dxf_records

    def drop_text(path, records, encoding="utf-8"):
        start = next(i for i, r in enumerate(records) if r.code == 0 and r.value == "TEXT")
        real(path, [*records[:start], *records[start + 8:]], encoding)

    monkeypatch.setattr(cad_translation, "_write_dxf_records", drop_text)
    with pytest.raises(cad_translation.CadPipelineError, match="文字数量与原图不一致"):
        run_translation(tmp_path, drawing(*text_entity("设备基坑"), *text_entity("会议室", "41")), {**ENGLISH, "会议室": "((x"})


def test_dimension_override_starting_with_two_parentheses(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_DIMENSION_TEXT", "1")
    content = drawing(
        (0, "DIMENSION"), (5, "50"), (8, "0"), (2, "*D1"), (10, 0), (20, 0), (1, "设备基坑"),
    ).replace("0\nENDBLK\n5\n21\n", "0\nENDBLK\n5\n21\n" + dxf(
        (0, "BLOCK"), (5, "60"), (2, "*D1"), (0, "MTEXT"), (5, "61"), (8, "0"), (40, 2.5), (1, "设备基坑"), (0, "ENDBLK"),
    ))
    _result, records, _sent = run_translation(tmp_path, content, {"设备基坑": "((a) pit"})
    assert sum(r.value == "((a) pit" for r in records) == 2


def test_chinese_text_starting_with_two_parentheses_is_translated(tmp_path):
    result, _records, sent = run_translation(tmp_path, drawing(*text_entity("((3)+(4))合计")), {"((3)+(4))合计": "((3)+(4)) total"})
    assert sent == ["((3)+(4))合计"]
    assert json.loads(result.report.read_text(encoding="utf-8"))["units"][0]["status"] == "translated"


def test_program_code_is_not_a_text_unit():
    assert extract_cad_text_units(_parse_dxf(drawing(*text_entity('((0 . "LINE"))'), *text_entity("(setq 甲 1)", "41")))) == []
