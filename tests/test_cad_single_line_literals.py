"""单行文字（TEXT）里的「\\P」「{}」照字面显示，不是格式代码：取字、写回、双语排版都不能丢。"""

import re

import pytest

from core.formats.cad import cad_translation
from core.formats.cad.cad_single_line import escape_single_line, unescape_single_line
from tests._cad_small_drawing import drawing, run_translation, text_entity

SINGLE = [("translation", False), ("source_first", False), ("translation_first", False)]
MODES = [*SINGLE, ("source_first", True), ("translation_first", True), ("layered", True)]


def _shown(records):
    """图上看得见的字：单行文字照字面，多行文字解开转义。"""
    out, kind = [], ""
    for record in records:
        if record.code == 0:
            kind = record.value
        elif record.code == 1 and kind in {"TEXT", "MTEXT"}:
            text = record.value
            if kind == "MTEXT":
                text = re.sub(r"\\([\\{}])|\\[P~]", lambda match: match.group(1) or " ", text)
            out.append(text)
    return out


@pytest.mark.parametrize(("mode", "v3"), MODES)
@pytest.mark.parametrize(("source", "target"), [
    ("设备见D:\\Pump目录", "Equipment, see D:\\Pump folder"),
    ("设备{A}基坑", "Equipment {A} pit"),
    ("设备D:\\Files;基坑", "Equipment D:\\Files; pit"),
    ("设备\\~基坑", "Equipment \\~ pit"),
])
def test_backslashes_and_braces_of_single_line_text_are_kept(tmp_path, source, target, mode, v3):
    _result, _records, sent = run_translation(tmp_path, drawing(*text_entity(source)), {}, "sent", display_mode=mode, bilingual_v3=v3)
    replies = {}
    for text in sent:  # 占位符照抄，其余译成英文
        reply = text
        for old, new in (("设备见", "Equipment, see "), ("目录", " folder"), ("设备", "Equipment "), ("基坑", " pit")):
            reply = reply.replace(old, new)
        replies[text] = reply
    result, records, _sent = run_translation(tmp_path, drawing(*text_entity(source)), replies, display_mode=mode, bilingual_v3=v3)
    assert not result.unresolved
    assert not result.content_lost
    shown = _shown(records)
    assert any("".join(target.split()) in "".join(text.split()) for text in shown)
    if mode != "translation":
        assert any(source in text for text in shown)


@pytest.mark.parametrize("line", ["誠信基础说明", "調试基础说明"])
def test_legacy_chinese_with_a_backslash_or_brace_byte_is_restored(tmp_path, line):
    """老编码乱码里，汉字的第二个字节可能正好是反斜杠或花括号，那不是图上的字。"""
    garbled = line.encode("gbk").decode("cp1252")
    _result, records, sent = run_translation(tmp_path, drawing(*text_entity(garbled)), {}, display_mode="source_first")
    assert [unescape_single_line(text, "\\") for text in sent] == [line]


def test_path_is_sent_whole_to_the_model(tmp_path):
    _result, _records, sent = run_translation(tmp_path, drawing(*text_entity("水泵见D:\\Pump目录")), {})
    assert any("Pump" in text for text in sent)


@pytest.mark.parametrize("mode", ["translation", "source_first", "translation_first"])
def test_unfinished_code_in_a_translation_is_shown_as_it_is(tmp_path, mode):
    result, records, _sent = run_translation(tmp_path, drawing(*text_entity("设备基坑")), {"设备基坑": "\\Hall"}, display_mode=mode)
    assert not result.unresolved
    assert "\\Hall" in _shown(records)


@pytest.mark.parametrize("value", ["设备", "D:\\Pump", "{\\H1x;a}", "\\\\server\\a", "a\\", "\\U+2205 5\\", "%<\\AcVar {x}>% \\P{", 'a\\~{b} %<\\AcVar Date \\f "yyyy\\\\MM\\{">%'])
def test_escaping_round_trip(value):
    escaped = escape_single_line(value)
    assert unescape_single_line(escaped, value) == value
    # 转义过的字，取纯文字时一个也不少。
    assert unescape_single_line(cad_translation._plain_text(escaped), value) == value


def test_single_backslash_reply_to_a_plain_source_is_not_changed():
    assert unescape_single_line("\\\\server", "设备") == "\\\\server"


def test_start_point_of_right_aligned_text_uses_the_text_as_shown(tmp_path):
    """右对齐的「D:\\Pump」按图上的字估宽挪起点，和一样长的普通字差不多，不是只算最长一行。"""
    starts = []
    for number, target in enumerate(("D:\\Pump folder", "D:/Pump folder")):
        entity = [*text_entity("设备基坑"), (72, 2), (11, 0), (21, -20)]
        _result, records, _sent = run_translation(tmp_path, drawing(*entity), {"设备基坑": target}, name=f"out{number}")
        at = next(i for i, record in enumerate(records) if record.value == target)
        starts.append(float(next(record.value for record in reversed(records[:at]) if record.code == 10)))
    assert starts[0] == pytest.approx(starts[1], abs=1.0)
