"""译文以「((」、「(setq」这类程序代码的写法开头，或只有看不见的格式代码时，照样出图（v11.4.2 的错）。"""

from __future__ import annotations

import json

import pytest

from core.formats.cad import cad_translation
from core.formats.cad.cad_control_codes import draws_nothing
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
@pytest.mark.parametrize("reply", ["Room {}", "{} Room", "Room \\H1x;", "%%u Room", "Room \\~", "Room {} {} {}", "\\N Room keep closed", "\\Hall \\H1x; Room"])
def test_two_lines_written_from_one_sentence(tmp_path, reply, trusted):
    # 拆回两行后有一行只剩格式代码：整句写进第一行。对照表重新写回（trusted）走同一条路。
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


def mtext(value):
    return [(0, "MTEXT"), (5, "40"), (8, "0"), (10, 0), (20, -20), (40, 2.5), (41, 60), (71, 1), (1, value), (7, "STANDARD")]


@pytest.mark.parametrize(("mode", "v3"), MODES)
@pytest.mark.parametrize(("source", "lang"), [("设备基坑\\H2x;", "en"), ("设备基坑\\P{\\H2x;会议室}", "en"), ("设备基坑\\P会议室", "ru")])
def test_unfinished_format_code_does_not_swallow_the_rest(tmp_path, source, lang, mode, v3):
    # 「\\Hall」没有分号，会把后面的字一直吞到原文的下一个分号；俄文每段前面都会加上带分号的字体代码。
    room = "Комната" if lang == "ru" else "Meeting room"
    result, records, _sent = run_translation(
        tmp_path, drawing(*mtext(source)), {"设备基坑": "\\Hall", "会议室": room}, target_lang=lang, display_mode=mode, bilingual_v3=v3,
    )
    assert result.unresolved == [{"source": "设备基坑", "reason": cad_translation.REASON_TEXT_LOST}]
    assert any("设备基坑" in r.value for r in records)
    assert "会议室" not in source or any(room in r.value for r in records)


def test_plain_text_keeps_numbers_between_nul_characters():
    assert cad_translation._plain_text("\x005\x00 \\~a") == "\x005\x00 \\~a"


# 俄文写进图里前会把全角标点换成半角：换完才变成格式代码的也要拦住。
@pytest.mark.parametrize("reply", ["｛｝", "＼Ｐ", "％％ｕ"])
def test_full_width_codes_in_a_language_with_its_own_font(tmp_path, reply):
    result, records, _sent = run_translation(tmp_path, drawing(*text_entity("设备基坑")), {"设备基坑": reply}, target_lang="ru")
    assert result.unresolved == [{"source": "设备基坑", "reason": "译文为空"}]
    assert any(r.code == 1 and r.value == "设备基坑" for r in records)


def _notes(lines):
    return [pair if pair[0] != 20 else (20, -5 * n) for n, line in enumerate(lines) for pair in text_entity(line, f"4{n}")]


@pytest.mark.parametrize(("line", "sent"), [
    ("1、设备基坑应当按照图纸施工。", "1、设备基坑应当按照图纸施工。"), ("1、消防水池容积......120m3", "1、消防水池容积"),
])
def test_unfinished_format_code_in_a_note_block(tmp_path, line, sent):
    # 双语 V3 把几条单行说明拼成一段多行文字：前一条没写完的代码会吞到后一条的分号。「键……值」条款送翻的是「键」。
    lines = ["设计说明", line, "2、会议室的防火门应当常闭。", "3、楼梯间不得堆放任何杂物。"]
    replies = {lines[0]: "Design notes", sent: "1. Pit files in D:\\Files", lines[2]: "2. Doors; closed", lines[3]: "3. Clear"}
    result, records, _sent = run_translation(
        tmp_path, drawing(*_notes(lines)), replies, display_mode="source_first", bilingual_v3=True,
    )
    assert {"source": sent, "reason": cad_translation.REASON_TEXT_LOST} in result.unresolved
    assert not {lines[2], lines[3]} & {item["source"] for item in result.unresolved}
    assert any("2. Doors; closed" in r.value and "3. Clear" in r.value for r in records)


ATTRIBUTE = [
    (0, "INSERT"), (5, "50"), (8, "0"), (66, 1), (2, "TB"), (10, 0), (20, 0),
    (0, "ATTRIB"), (5, "51"), (8, "0"), (10, 0), (20, 0), (40, 2.5), (1, "设备{\\H0.7x;基坑}"), (2, "T"), (70, 0),
    (0, "SEQEND"), (5, "52"), (8, "0"),
]
DIMENSION = [(0, "DIMENSION"), (5, "50"), (8, "0"), (2, "*D1"), (10, 0), (20, 0), (1, "设备{\\H0.7x;基坑}")]


@pytest.mark.parametrize("mode", ["translation", "source_first", "translation_first"])
@pytest.mark.parametrize("entity", [text_entity("设备{\\H0.7x;基坑}"), ATTRIBUTE, DIMENSION], ids=["text", "attribute", "dimension"])
def test_unfinished_format_code_meets_the_codes_of_the_source(tmp_path, monkeypatch, entity, mode):
    # 原文自带的「\\H0.7x;」接在译文「\\Hall」后面，译文被吞掉：只有这一句保留原文，别的照译。
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_DIMENSION_TEXT", "1")
    content = drawing(*entity, *[(20, -90) if pair[0] == 20 else pair for pair in text_entity("会议室", "61")])
    result, records, _sent = run_translation(tmp_path, content, {**ENGLISH, "设备基坑": "\\Hall"}, display_mode=mode)
    values = [r.value for r in records if r.code == 1]
    # 双语的属性把两种文字写在同一行，照字面显示，没少字；别的读回来会整段变空。
    assert result.unresolved == ([] if mode != "translation" and entity is ATTRIBUTE else [
        {"source": "设备基坑", "reason": cad_translation.REASON_TEXT_LOST},
    ])
    assert "Meeting room" in values
    assert any("设备{\\H0.7x;基坑}" in value for value in values)


def test_rewriting_starts_again_from_the_untouched_drawing(tmp_path):
    # 退回重写后的图，和那一句一开始就没译出来的图一字不差（排版、句柄、统计都没留下上一遍的痕迹）。
    content = drawing(*mtext("设备基坑\\H2x;"), *[(20, -60) if pair[0] == 20 else pair for pair in text_entity("会议室", "61")])
    for mode, v3 in MODES:
        lost, _records, _ = run_translation(tmp_path, content, {**ENGLISH, "设备基坑": "\\Hall"}, f"lost-{mode}-{v3}", display_mode=mode, bilingual_v3=v3)
        without, _records, _ = run_translation(tmp_path, content, {"会议室": "Meeting room"}, f"without-{mode}-{v3}", display_mode=mode, bilingual_v3=v3)
        assert lost.output.read_bytes() == without.output.read_bytes()
        assert (lost.stats.changed, lost.stats.bilingual_added) == (without.stats.changed, without.stats.bilingual_added)


def test_many_bad_sentences_do_not_rewrite_the_drawing_once_each(tmp_path, monkeypatch):
    passes = []
    real = cad_translation.CadTranslationPipeline._write_translations
    monkeypatch.setattr(
        cad_translation.CadTranslationPipeline, "_write_translations",
        lambda self, *args, **kwargs: (passes.append(1), real(self, *args, **kwargs))[1],
    )
    words = [f"设备{char}" for char in "甲乙丙丁戊己庚辛壬癸"]
    result, _records, _sent = run_translation(
        tmp_path, drawing(*mtext("\\P".join(f"{{{word}\\H2x;}}" for word in words))), {word: "\\Hall" for word in words},
    )
    assert len(result.unresolved) == len(words)
    assert len(passes) <= 4


def test_column_note_paragraph_that_would_be_dropped(tmp_path):
    from tests.test_cad_columns import NOTES, _column_mtext, _frame
    from tests.test_cad_new_features import _drawing

    replies = {**dict.fromkeys(NOTES, "Notes"), NOTES[0]: "\\P\\Pa"}
    result, records, _sent = run_translation(
        tmp_path, _drawing(*_frame(), *_column_mtext("30", NOTES)), replies, target_lang="ru", display_mode="source_first",
    )
    assert result.unresolved == [{"source": NOTES[0], "reason": cad_translation.REASON_TEXT_LOST}]
    assert sum("Notes" in r.value for r in records) == 1


@pytest.mark.parametrize(("mode", "v3"), MODES)
def test_field_with_codes_inside_is_not_unfinished(tmp_path, mode, v3):
    # 字段里带着「\\f」，还套着一个字段：是写完整的，译文照写；排版折行插在字段里也不算少字。
    field = '%<\\AcExpr (%<\\AcObjProp Object(%<\\_ObjId 1>%).Area>% + 1) \\f "%lu2">%'
    result, records, _sent = run_translation(tmp_path, drawing(*mtext(f"设备基坑{field}")), {"设备基坑⟦1⟧": "Pit ⟦1⟧"}, display_mode=mode, bilingual_v3=v3)
    assert not result.unresolved
    shown = ["".join(r.value.replace("\\P", " ").split()) for r in records]
    assert any("".join(f"Pit {field}".split()) in value for value in shown)


CODE_REVIEW = ("format_code", cad_translation._QUALITY_PROBLEMS["format_code"])


@pytest.mark.parametrize(("mode", "v3"), [("translation", False), ("source_first", True)])
@pytest.mark.parametrize(("reply", "outcome"), [
    # 一定会吞字的：保留原文。
    *[(reply, "lost") for reply in ("See D:\\Files; keep closed", "\\Hall", "Room \\Wide; ok", "\\pump; ok")],
    # 说不准的：照写，列需复核。
    *[(reply, "unsure") for reply in ("D:\\Layout", "D:\\Pump", "D:\\PUMP", "\\\\server\\Pump", "and\\or", "\\Site; plan", "\\LNOTES")],
    # 正常的换行和格式代码：照写，不列。
    *[(reply, "") for reply in (
        "ROOM\\PEND", "Hall\\Pde Room", "Room\\P2", "\\LNOTES\\l", "{\\Lnotes}", "\\H1.5x;Room", "\\fArial|b0|i0;Room",
        "\\pxqc;Room", "\\S1^2; Room", "a \\\\ b", "\\C1;Room", "Room\\~1", "Zone A:\\H1x;Room",
    )],
])
def test_codes_in_a_translation(tmp_path, reply, outcome, mode, v3):
    result, records, _sent = run_translation(tmp_path, drawing(*mtext("设备基坑")), {"设备基坑": reply}, display_mode=mode, bilingual_v3=v3)
    assert result.unresolved == ([{"source": "设备基坑", "reason": cad_translation.REASON_TEXT_LOST}] if outcome == "lost" else [])
    assert [(item["kind"], item["problem"]) for item in result.quality_review] == ([CODE_REVIEW] if outcome == "unsure" else [])
    assert any(reply in r.value for r in records) == (outcome != "lost")


def test_single_line_text_is_compared_as_it_is_shown(tmp_path):
    # 单行文字里「\\Files … ;」照字面显示：拆回两行、和原文写在同一行都没少字。
    reply = "See D:\\Files and doors; closed"
    lines = [*text_entity(SENTENCE[:12]), *[(20, -24) if pair[0] == 20 else pair for pair in text_entity(SENTENCE[12:], "41")]]
    result, records, _sent = run_translation(tmp_path, drawing(*lines), {SENTENCE: reply})
    assert not result.unresolved
    assert "".join(" ".join(r.value for r in records if r.code == 1).split()).endswith("".join(reply.split()))
    attribute = [(1, "设备基坑;说明") if pair[0] == 1 else pair for pair in ATTRIBUTE]
    result, records, _sent = run_translation(tmp_path, drawing(*attribute), {"设备基坑;说明": "D:\\Files"}, "attribute", display_mode="translation_first")
    assert not result.unresolved
    assert any("D:\\Files" in r.value and "设备基坑;说明" in r.value for r in records)


def test_a_line_break_inside_a_stack_is_not_lost(tmp_path):
    result, _records, _sent = run_translation(tmp_path, drawing(*mtext("设备\\S上^下;说明")), dict.fromkeys(["设备", "上", "下", "说明"], "ROOM\\PEND"))
    assert not result.unresolved


@pytest.mark.parametrize(("mode", "v3"), MODES)
def test_good_sentences_between_bad_ones_are_written(tmp_path, mode, v3):
    bad, good = ["设备甲", "设备乙", "设备丙", "设备丁"], ["会议室", "配电间", "楼梯间"]
    order = [bad[0], good[0], bad[1], good[1], bad[2], good[2], bad[3]]
    replies = {**dict.fromkeys(bad, "\\Hall"), "会议室": "Meeting", "配电间": "Power", "楼梯间": "Stairs"}
    result, records, _sent = run_translation(
        tmp_path, drawing(*mtext("\\P".join(f"{{\\H2x;{word}}}" for word in order))), replies, display_mode=mode, bilingual_v3=v3,
    )
    assert {item["source"] for item in result.unresolved} == set(bad)
    assert all(any(replies[word] in r.value for r in records) for word in good)


def test_path_in_single_line_text_of_a_table_block(tmp_path):
    # 表格图块里的 TEXT 照字面显示反斜杠：双语排版前的核对不能按多行文字退回它。
    from tests import test_cad_tables_and_version as tables

    title = next(i for i, pair in enumerate(tables._table_block()) if pair[0] == 0 and pair[1] == "MTEXT")
    block = list(tables._table_block())
    block[title:title] = text_entity("设备基坑", "3F")
    result, records, _sent = run_translation(
        tmp_path, tables._drawing(*tables._table(), blocks=block), {"设备基坑": "D:\\Files; ok"}, display_mode="source_first", bilingual_v3=True,
    )
    assert "设备基坑" not in {item["source"] for item in result.unresolved}
    assert any("D:\\Files; ok" in r.value for r in records)


def test_lines_of_a_clause_are_blamed_one_by_one(tmp_path):
    # 分图层时续行也各有译文；整句没译出来就逐行拼：第一行会丢字，退回的是第一行，不是最后一行。
    lines = ["设计说明", "1、设备基坑应当按照图纸施工并且做好防水以及", "排水措施，验收合格。", "2、会议室的防火门应当常闭。", "3、楼梯间不得堆放任何杂物。"]
    replies = {lines[0]: "Design notes", lines[1]: "1. Pit D:\\Files", lines[2]: "drain; accepted", lines[3]: "2. Doors", lines[4]: "3. Clear"}
    result, records, sent = run_translation(tmp_path, drawing(*_notes(lines)), replies, display_mode="layered", bilingual_v3=True)
    assert set(sent) - set(lines)
    reasons = {item["source"]: item["reason"] for item in result.unresolved}
    assert reasons[lines[1]] == cad_translation.REASON_TEXT_LOST
    assert lines[2] not in reasons
    assert any("drain; accepted" in r.value for r in records)
