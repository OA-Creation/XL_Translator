"""译文以「((」、「(setq」这类程序代码的写法开头，或只有看不见的格式代码时，照样出图（v11.4.2 的错）。"""

from __future__ import annotations

import json

import pytest

from core.formats.cad import cad_translation
from core.formats.cad.cad_control_codes import draws_nothing
from core.formats.cad.cad_text_merge import _join_blank_pieces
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


@pytest.mark.parametrize("mode", ["translation", "source_first"])
def test_garbled_chinese_starting_with_two_parentheses(tmp_path, mode):
    # 老编码中文存成了西文乱码：写回时会改写成中文，前后都要当成文字。
    garbled = "((3)+(4))合计说明".encode("gbk").decode("latin-1")
    _result, _records, sent = run_translation(
        tmp_path, drawing(*text_entity(garbled), *text_entity("设备基坑", "41")),
        {"((3)+(4))合计说明": "((3)+(4)) total", "设备基坑": "((a) pit"}, display_mode=mode,
    )
    assert sent == ["((3)+(4))合计说明", "设备基坑"]


def _change_on_save(monkeypatch, old, new):
    """存盘时把一段字换掉，当成转换工具丢了字。"""
    real = cad_translation._write_dxf_records

    def write(path, records, encoding="utf-8"):
        real(path, [cad_translation._record_copy(r, value=new) if r.value == old else r for r in records], encoding)

    monkeypatch.setattr(cad_translation, "_write_dxf_records", write)


def test_truncated_translation_is_reported(tmp_path, monkeypatch):
    long = "((a) + (b)) total of the equipment rooms on every floor"
    _change_on_save(monkeypatch, long, "((a) + (b)) total")
    result, _records, _sent = run_translation(tmp_path, drawing(*text_entity("设备基坑")), {"设备基坑": long})
    assert [item["source"] for item in result.content_lost] == [long]


@pytest.mark.parametrize(("old", "new"), [("Meeting room", "{}"), ("((code) 1)", "((code) 2)")])
def test_emptied_text_or_changed_code_does_not_hide_a_loss(tmp_path, monkeypatch, old, new):
    _change_on_save(monkeypatch, old, new)
    content = drawing(*text_entity("((code) 1)", "42"), *text_entity("会议室", "41"))
    if old == "Meeting room":
        with pytest.raises(cad_translation.CadPipelineError, match="文字数量与原图不一致"):
            run_translation(tmp_path, content)
    else:
        assert cad_translation._hidden_still_there([], ["((code) 1)"], ["((code) 2)"]) == 0
        run_translation(tmp_path, content)


# 图上什么也看不见的译文：写进去等于把原文删了，保留原文并列进未译出。
@pytest.mark.parametrize("mode", ["translation", "source_first"])
@pytest.mark.parametrize("reply", [
    "%%u", "%%U %%o", "%%k", "%%032", "\\~", "\\N", "\\S^ ;", "\\U+200B", "\\U+3000", "\u200b", "\ufeff {}", "^J",
])
def test_blank_translation_keeps_the_source(tmp_path, reply, mode):
    result, records, _sent = run_translation(tmp_path, drawing(*text_entity("设备基坑")), {"设备基坑": reply}, display_mode=mode)
    assert result.unresolved == [{"source": "设备基坑", "reason": "译文为空"}]
    assert any(r.code == 1 and r.value == "设备基坑" for r in records)


@pytest.mark.parametrize("reply", ["%%c", "%%130", "\\U+2205", "-", "\\S1^2;", "<>"])
def test_symbols_are_not_blank(reply):
    assert not draws_nothing(cad_translation._plain_text(reply))


@pytest.mark.parametrize("reply", ["\ud800", "a\udfffb"])
def test_half_a_character_does_not_stop_the_drawing(tmp_path, reply):
    result, _records, _sent = run_translation(
        tmp_path, drawing(*text_entity("设备基坑"), *text_entity("会议室", "41")), {**ENGLISH, "设备基坑": reply},
    )
    assert result.unresolved == [{"source": "设备基坑", "reason": "译文中有乱码"}]


TWO_LINES = [
    *text_entity("设备用房和会议室以及配电"),
    *[(20, -24) if pair[0] == 20 else pair for pair in text_entity("间的防火门应当常闭。", "41")],
]
SENTENCE = "设备用房和会议室以及配电间的防火门应当常闭。"


@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize("reply", ["Room {}", "{} Room", "Room \\H1x;", "%%u Room", "Room \\~", "Room {} {} {}", "\\N Room keep closed"])
def test_two_lines_written_from_one_sentence(tmp_path, reply, trusted):
    # 拆回两行后有一行只剩格式代码：并到有字的那一行。对照表重新写回（trusted）走同一条路。
    source = tmp_path / "in.dxf"
    source.write_text(drawing(*TWO_LINES), encoding="utf-8")
    result = cad_translation.CadTranslationPipeline(
        converter=None, translator=lambda texts, _glossary: {SENTENCE: reply}, trust_translations=trusted,
    ).translate_file(source, tmp_path / "out.dxf", options=cad_translation.CadPipelineOptions(source_lang="zh", target_lang="en"))
    records = _parse_dxf(result.output.read_text(encoding="utf-8"))
    values = [unit.original for unit in extract_cad_text_units(records)]
    assert not result.unresolved
    assert " ".join(values).split() == reply.split()
    assert all(cad_translation._plain_text(value) for value in values)


def test_pieces_that_only_show_together_are_written_whole():
    assert _join_blank_pieces(["{", "}"], cad_translation._plain_text) == ["{ }", ""]
    assert _join_blank_pieces(["Room", "", ""], cad_translation._plain_text) == ["Room", "", ""]


def mtext(value):
    return [(0, "MTEXT"), (5, "40"), (8, "0"), (10, 0), (20, -20), (40, 2.5), (41, 60), (71, 1), (1, value), (7, "STANDARD")]


@pytest.mark.parametrize(("mode", "v3"), MODES)
@pytest.mark.parametrize("source", ["设备基坑\\H2x;", "设备基坑\\P{\\H2x;会议室}"])
def test_unfinished_format_code_does_not_swallow_the_rest(tmp_path, source, mode, v3):
    # 「\Hall」没有分号，会把后面的字一直吞到原文的下一个分号。
    result, records, _sent = run_translation(
        tmp_path, drawing(*mtext(source)), {**ENGLISH, "设备基坑": "\\Hall"}, display_mode=mode, bilingual_v3=v3,
    )
    assert result.unresolved == [{"source": "设备基坑", "reason": cad_translation.REASON_OPEN_COMMAND}]
    assert any("设备基坑" in r.value for r in records)


def test_unfinished_format_code_is_fine_when_nothing_follows(tmp_path):
    result, records, _sent = run_translation(tmp_path, drawing(*text_entity("设备基坑")), {"设备基坑": "D:\\Hall"})
    assert not result.unresolved
    assert any(r.value == "D:\\Hall" for r in records)


def test_plain_text_keeps_numbers_between_nul_characters():
    assert cad_translation._plain_text("\x005\x00 \\~a") == "\x005\x00 \\~a"


# 俄文写进图里前会把全角标点换成半角：换完才变成格式代码的也要拦住。
@pytest.mark.parametrize("reply", ["｛｝", "＼Ｐ", "％％ｕ"])
def test_full_width_codes_in_a_language_with_its_own_font(tmp_path, reply):
    result, records, _sent = run_translation(tmp_path, drawing(*text_entity("设备基坑")), {"设备基坑": reply}, target_lang="ru")
    assert result.unresolved == [{"source": "设备基坑", "reason": "译文为空"}]
    assert any(r.code == 1 and r.value == "设备基坑" for r in records)


@pytest.mark.parametrize(("mode", "v3"), MODES)
def test_unfinished_format_code_before_a_font_code(tmp_path, mode, v3):
    # 原文没有分号，但俄文每段前面都会加上带分号的字体代码。
    result, records, _sent = run_translation(
        tmp_path, drawing(*mtext("设备基坑\\P会议室")), {"设备基坑": "\\Hall", "会议室": "Комната"},
        target_lang="ru", display_mode=mode, bilingual_v3=v3,
    )
    assert result.unresolved == [{"source": "设备基坑", "reason": cad_translation.REASON_OPEN_COMMAND}]
    assert any("Комната" in r.value for r in records)


def test_unfinished_format_code_in_a_note_block(tmp_path):
    # 双语 V3 把几条单行说明拼成一段多行文字：前一条没写完的代码会吞到后一条的分号。
    lines = ["设计说明", "1、设备基坑应当按照图纸施工。", "2、会议室的防火门应当常闭。", "3、楼梯间不得堆放任何杂物。"]
    entities = [
        pair if pair[0] != 20 else (20, -5 * number)
        for number, line in enumerate(lines) for pair in text_entity(line, f"4{number}")
    ]
    replies = {lines[0]: "Design notes", lines[1]: "1. Pit files in D:\\Files", lines[2]: "2. Doors; closed", lines[3]: "3. Clear"}
    result, records, _sent = run_translation(
        tmp_path, drawing(*entities), replies, display_mode="source_first", bilingual_v3=True,
    )
    assert result.unresolved == [{"source": lines[1], "reason": cad_translation.REASON_OPEN_COMMAND}]
    assert any("2. Doors; closed" in r.value for r in records)
