"""单行文字（TEXT）里的「\\P」「{}」照字面显示，不是格式代码：取字、写回、双语排版都不能丢。"""

import json
import re
from pathlib import Path

import pytest

import core.process_artifacts as process_artifacts
from core.formats.cad import cad_translation
from core.formats.cad.cad_review import clear_applied_edits, load_edits, load_review, rewrite_files, save_edits
from core.formats.cad.cad_single_line import escape_single_line, single_line_literal, unescape_single_line
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline, _parse_dxf
from tests._cad_small_drawing import drawing, run_translation, text_entity
from tests.test_cad_review import _run_task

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
    assert sent == [line]


@pytest.mark.parametrize("kind", ["MTEXT", "ATTRIB"])
def test_legacy_chinese_outside_single_line_text_keeps_its_codes(tmp_path, kind):
    """只有 TEXT 照字面：乱码的多行文字、块属性里的「\\~」「\\S1/2;」还是一个整的格式代码。"""
    pairs = []
    for number, line in enumerate(("基础\\~说明", "基础\\S1/2;说明")):
        entity = text_entity(line.encode("gbk").decode("cp1252"), f"4{number}")
        if kind == "ATTRIB":
            entity = [(0, "INSERT"), (5, f"5{number}"), (8, "0"), (66, 1), (2, "TB"), (10, 0), (20, 0), (0, kind), *entity[1:], (2, "NAME"), (0, "SEQEND")]
        pairs += [(0, kind) if pair == (0, "TEXT") else pair for pair in entity]
    _result, _records, sent = run_translation(tmp_path, drawing(*pairs), {})
    assert sent == ["基础⟦1⟧说明"]


def test_two_lines_with_a_path_are_merged_and_written_as_shown(tmp_path):
    lines = [pair if pair[0] != 20 else (20, -4 * n) for n, line in enumerate(("本工程水泵的资料放在D:\\泵房", "目录里施工前应当核对清楚。")) for pair in text_entity(line, f"4{n}")]
    result, records, sent = run_translation(tmp_path, drawing(*lines), _Reply())
    assert result.stats.text_merged == 1 and len(sent) == 1
    assert "".join(_shown(records)).replace(" ", "") == "Pumpfiles{A}areinD:\\Pumpcheckfirst"


class _Reply(dict):
    def __contains__(self, _text):
        return True

    def __getitem__(self, text):
        return "Pump files {A} are in D:⟦1⟧Pump check first" if "⟦1⟧" in text else "?"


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


def _at(y, entity):
    return [(20, y) if pair[0] == 20 else pair for pair in entity]


def _mtext(value, handle):
    return [(0, "MTEXT") if pair == (0, "TEXT") else pair for pair in text_entity(value, handle)]


def _translate_and_edit(tmp_path, monkeypatch, content, edits, *, literal=True, **options):
    """翻一遍（``literal=False``：旧版本翻的，清单里没有 single_line_literal）、改几句、重新写回。"""
    def old_way(self, *args, _run=CadTranslationPipeline.translate_file, **kwargs):
        with single_line_literal(literal):
            return _run(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(CadTranslationPipeline, "translate_file", old_way)
        batch = _run_task(tmp_path, patch, drawing=content, translator=lambda texts, glossary, **_: {
            text: "Room " + "".join(re.findall("⟦\\d+⟧|[A-Z]", text)) for text in texts},
            options=CadPipelineOptions(source_lang="zh", target_lang="en", **options))
    monkeypatch.setattr(process_artifacts, "APP_DATA_DIR", tmp_path / "app-data")
    [file] = load_review(batch)["files"]
    manifest = json.loads(Path(file["key"]).read_text(encoding="utf-8"))
    assert manifest["single_line_literal"] is literal
    if not literal:
        del manifest["single_line_literal"]
        Path(file["key"]).write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    first = {row["source"]: row["translation"] for row in file["rows"]}
    save_edits(batch, file["key"], edits)
    [result] = rewrite_files(batch, [file["key"]], converter=None)
    assert result["ok"], result
    clear_applied_edits(batch, [result])
    [file] = load_review(batch)["files"]
    return first, {row["source"]: row["translation"] for row in file["rows"]}, result, batch, file


REWRITE_MODES = [("translation", False), ("source_first", False), ("source_first", True), ("layered", True)]


@pytest.mark.parametrize(("mode", "v3"), REWRITE_MODES)
def test_old_records_are_rewritten_the_old_way(tmp_path, monkeypatch, mode, v3):
    """旧版本去掉了单行文字的「{}」：两行各有各的译文，重新写回不能合成一句新原文，译文和修改都要在。"""
    content = drawing(*text_entity("本工程水泵{A}的安装资料放在泵房", "40"), *_at(-4, text_entity("目录里施工前应当核对清楚。", "41")))
    old = {"本工程水泵A的安装资料放在泵房", "目录里施工前应当核对清楚。"}
    first, after, result, batch, file = _translate_and_edit(
        tmp_path, monkeypatch, content, {"目录里施工前应当核对清楚。": "MY EDIT"}, literal=False, display_mode=mode, bilingual_v3=v3)
    assert set(first) == old and after == {**first, "目录里施工前应当核对清楚。": "MY EDIT"} and not result["untranslated"]
    # 重写以后还是旧记录，再写一遍结果一样。
    [again] = rewrite_files(batch, [file["key"]], converter=None)
    assert again["ok"] and not again["untranslated"]
    assert not json.loads(Path(file["key"]).read_text(encoding="utf-8"))["single_line_literal"]


def test_an_unwritten_edit_of_an_old_record_stays(tmp_path, monkeypatch):
    content = drawing(*text_entity("设备{A}", "40"), *_at(-60, text_entity("设备A", "41")))
    _first, after, result, batch, file = _translate_and_edit(
        tmp_path, monkeypatch, content, {"设备A": "\\Hall"}, literal=False, display_mode="source_first", bilingual_v3=True)
    assert after == {"设备A": "\\Hall"} and result["applied"] == []
    assert load_edits(batch)[file["key"]] == {"设备A": "\\Hall"}


@pytest.mark.parametrize(("mode", "v3"), REWRITE_MODES)
@pytest.mark.parametrize("edited", ["设备{A}", "设备\\{A\\}"])
def test_editing_one_of_two_texts_that_look_the_same(tmp_path, monkeypatch, edited, mode, v3):
    """单行「设备{A}」转义后和多行「设备\\{A\\}」一样：只改一句，另一句不能跟着变。"""
    content = drawing(*text_entity("设备{A}", "40"), *_at(-60, _mtext("设备\\{A\\}", "41")))
    first, after, result, _batch, file = _translate_and_edit(
        tmp_path, monkeypatch, content, {edited: "MY EDIT"}, display_mode=mode, bilingual_v3=v3)
    assert result["applied"] == [edited] and after == {**first, edited: "MY EDIT"}
    shown = "|".join(_shown(_parse_dxf((tmp_path / "results" / file["output_name"]).read_text(encoding="utf-8"))))
    assert "MY EDIT" in shown and "Room{A}" in shown.replace(" ", "")
    assert "\ufdd0" not in Path(file["key"]).read_text(encoding="utf-8") + shown


@pytest.mark.parametrize(("mode", "v3"), REWRITE_MODES)
def test_only_the_sentence_that_would_lose_text_goes_back(tmp_path, monkeypatch, mode, v3):
    content = drawing(*text_entity("设备{A}", "40"), *_at(-60, _mtext("设备\\{A\\}", "41")))
    _first, after, result, _batch, file = _translate_and_edit(
        tmp_path, monkeypatch, content, {"设备\\{A\\}": "\\Hall", "设备{A}": "Room {B}"}, display_mode=mode, bilingual_v3=v3)
    assert result["applied"] == ["设备{A}"] and after == {"设备{A}": "Room {B}", "设备\\{A\\}": "\\Hall"}
    assert file["edited"] == 1
    assert "Room" in "|".join(_shown(_parse_dxf((tmp_path / "results" / file["output_name"]).read_text(encoding="utf-8"))))
