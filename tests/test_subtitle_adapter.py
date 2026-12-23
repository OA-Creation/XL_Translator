"""The built-in 「字幕」 type (``adapters/subtitle``): .srt, .vtt, .ass / .ssa.

The samples in ``adapters/subtitle/samples`` must come back byte for byte when
every translation equals its source.  Numbers, timings, cue settings, styles
and formatting codes never change; a sentence cut across subtitles goes out as
one unit with one ``<gN>`` mark per subtitle and is split back by the marks, or
by length (listed for review) when the marks did not come back.
"""

from __future__ import annotations

import codecs
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from api.surfaces.adapter import AdapterSurface
from api.surfaces.base import RunnerRequest
from api.task_contracts import TaskOptions
from config import CORE_TRANSLATION_PROMPT
from core import tm_manager
from core.format_adapter import BUNDLED_ADAPTERS_DIR, InProcessAdapterHost, load_manifest
from core.post_write_check import PROBLEM_UNIT, missing_translations, source_pieces
from core.task_runner_messages import DoneMsg
from settings import AppSettings, ExtensionSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_adapter_runner import FakeEngine, _drain, _item
from translator_adapter import MODE_BILINGUAL, MODE_TRANSLATION_ONLY, READ_BACK_OPTION, TextUnit, TranslatedUnit

SUBTITLE_DIR = BUNDLED_ADAPTERS_DIR / "subtitle"
SAMPLES = sorted((SUBTITLE_DIR / "samples").iterdir())
HOST = InProcessAdapterHost(SUBTITLE_DIR)
ROOT = Path(__file__).resolve().parents[1]
_MARK = re.compile(r"</?g\d+>")


def _units(path: Path) -> list[TextUnit]:
    return HOST.extract(path, {})


def _write(
    path: Path,
    translate: Any,
    mode: str = MODE_TRANSLATION_ONLY,
    *,
    target_lang: str = "fr",
    out: Path | None = None,
) -> tuple[str, list[Any]]:
    """``translate(unit)`` returns the translation, or ``(translation, marked_translation)``."""
    units = []
    for unit in _units(path):
        value = translate(unit)
        translation, marked = value if isinstance(value, tuple) else (value, "")
        units.append(TranslatedUnit(id=unit.id, text=unit.text, translation=translation, marked_translation=marked))
    target = out or path.with_name(f"out_{path.name}")
    result = HOST.write(path, units, mode, target, {"target_lang": target_lang})
    return target.read_bytes().decode("utf-8-sig"), result.review_items


def _file(tmp_path: Path, name: str, body: str, *, encoding: str = "utf-8") -> Path:
    path = tmp_path / name
    path.write_bytes(body.encode(encoding))
    return path


def _keep_marks(unit: TextUnit) -> tuple[str, str]:
    """Each piece becomes ``T<n>``, the marks kept: the expected split is obvious."""
    if not unit.marked:
        return f"T {unit.id}", ""
    marked = re.sub(r"<g(\d+)>.*?</g\1>", lambda m: f"<g{m.group(1)}>T{m.group(1)}</g{m.group(1)}>", unit.marked)
    return _MARK.sub("", marked), marked


SRT = """1
00:00:01,000 --> 00:00:03,000
今天我们主要讲一下

2
00:00:03,000 --> 00:00:06,000
防火分区应该怎么划分。

3
00:00:07,000 --> 00:00:09,000
下一个问题
"""


# ── the type ────────────────────────────────────────────────────────────────


def test_manifest_describes_the_subtitle_page() -> None:
    manifest = load_manifest(SUBTITLE_DIR)
    assert manifest.key == "ext:subtitle"
    assert manifest.label["zh"] == "字幕"
    assert manifest.extensions == ["srt", "vtt", "ass", "ssa"]
    assert manifest.capabilities.bilingual and manifest.capabilities.translation_only
    # Hidden until the user turns it on (or says yes when dropping a subtitle file).
    assert manifest.visible_by_default is False
    assert manifest.prompt.startswith(CORE_TRANSLATION_PROMPT)
    assert "<g1>" in manifest.prompt
    assert manifest.icon == "subtitle"
    icons = (ROOT / "ui" / "src" / "icons.ts").read_text(encoding="utf-8")
    assert '"subtitle",' in icons and "subtitle: {" in icons


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda path: path.name)
@pytest.mark.parametrize("mode", [MODE_TRANSLATION_ONLY, MODE_BILINGUAL])
def test_samples_come_back_byte_for_byte(tmp_path: Path, sample: Path, mode: str) -> None:
    out = tmp_path / sample.name
    units = [TranslatedUnit(id=u.id, text=u.text, translation=u.text) for u in _units(sample)]
    HOST.write(sample, units, mode, out, {"target_lang": "fr"})
    assert out.read_bytes() == sample.read_bytes()


def test_sample_units() -> None:
    by_name = {sample.name: _units(sample) for sample in SAMPLES}
    srt = by_name["培训视频.srt"]
    assert [unit.id for unit in srt] == ["c1", "c2-3", "c4", "c5.1", "c5.2"]  # the ♪ line has no words
    joined = srt[1]
    assert joined.text == "今天我们主要讲一下防火分区应该怎么划分。"
    assert joined.marked == "<g1>今天我们主要讲一下</g1><g2>防火分区应该怎么划分。</g2>"
    assert joined.context == "第 2–3 条 · 00:01:05"
    # <i> closes inside the words, so both tags stay with them (and are protected).
    assert srt[2].text == "<i>注意：</i>每个分区面积不超过 2500 m²。" and srt[2].protected == ["<i>", "</i>"]
    assert [unit.text for unit in srt[3:]] == ["有问题吗？", "没有。"]
    assert srt[3].context == "第 5 条第 1 行 · 00:01:14"

    vtt = by_name["lecture.vtt"]
    # Speaker tags stay out; header, NOTE, STYLE and cue settings are never units.
    assert vtt[0].text == "欢迎来到第二讲我们从疏散通道的宽度说起。"
    assert vtt[1].text == "好的&amp;明白" and vtt[1].protected == ["&amp;"]
    assert "NOTE" not in "".join(unit.text for unit in vtt)

    ass = by_name["特效字幕.ass"]
    # Comment lines and drawings are skipped; another speaker is never joined.
    assert [unit.id for unit in ass] == ["c1", "c2-3"]
    assert ass[0].text == "第一章 设备检查"
    assert ass[1].protected == ["{\\i1}", "{\\i0}"]
    assert ass[1].text == "检查灭火器时，{\\i1}先看压力表{\\i0}再看有效期，最后确认铅封完好。"


def test_scan_counts_units_and_warns_about_files_without_subtitles(tmp_path: Path) -> None:
    assert HOST.scan(SAMPLES[1], {}).unit_count == 5
    empty = HOST.scan(_file(tmp_path, "notes.srt", "只是一些文字\n"), {})
    assert empty.unit_count == 0 and empty.warnings


# ── grouping ────────────────────────────────────────────────────────────────


def test_a_sentence_end_a_long_gap_or_four_subtitles_close_a_group(tmp_path: Path) -> None:
    units = _units(_file(tmp_path, "a.srt", SRT))
    # 2 ends with 。; 3 starts after a gap, and stands alone.
    assert [unit.id for unit in units] == ["c1-2", "c3"]

    cues = "\n".join(
        f"{n}\n00:00:{n:02d},000 --> 00:00:{n:02d},900\nword{n}\n" for n in range(1, 7)
    )
    units = _units(_file(tmp_path, "b.srt", cues))
    assert [unit.id for unit in units] == ["c1-4", "c5-6"]
    assert units[0].text == "word1 word2 word3 word4"
    assert units[0].marked == "<g1>word1</g1> <g2>word2</g2> <g3>word3</g3> <g4>word4</g4>"

    ellipsis = "1\n00:00:01,000 --> 00:00:02,000\nI was going to...\n\n2\n00:00:02,000 --> 00:00:03,000\ntell you.\n\n3\n00:00:03,000 --> 00:00:04,000\nmore\n"
    assert [unit.id for unit in _units(_file(tmp_path, "c.srt", ellipsis))] == ["c1-2", "c3"]


def test_two_lines_of_one_subtitle_are_one_sentence(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:04,000\nThe exits must stay\nclear at all times.\n"
    units = _units(_file(tmp_path, "a.srt", body))
    assert [unit.text for unit in units] == ["The exits must stay clear at all times."]


# ── writing ─────────────────────────────────────────────────────────────────


def test_marks_split_the_translation_over_the_subtitles(tmp_path: Path) -> None:
    text, review = _write(_file(tmp_path, "a.srt", SRT), _keep_marks)
    assert text == (
        "1\n00:00:01,000 --> 00:00:03,000\nT1\n\n"
        "2\n00:00:03,000 --> 00:00:06,000\nT2\n\n"
        "3\n00:00:07,000 --> 00:00:09,000\nT c3\n"
    )
    assert review == []


def test_without_marks_the_translation_is_split_by_length_and_listed(tmp_path: Path) -> None:
    def translate(unit: TextUnit) -> str:
        return "Aujourd'hui, nous allons voir comment découper les compartiments." if unit.marked else "Suivant"

    text, review = _write(_file(tmp_path, "a.srt", SRT), translate)
    assert "\nAujourd'hui, nous allons voir\n\n2\n" in text
    assert "\ncomment découper les compartiments.\n\n3\n" in text
    assert [(item.id, item.context) for item in review] == [("c1-2", "第 1–2 条 · 00:00:01")]
    assert "按长短比例" in review[0].reason


@pytest.mark.parametrize("marked", ["<g1>Un</g1> <g1>deux</g1>", "<g1>Un deux</g1> <g2></g2>", "<g2>Un</g2> <g1>deux"])
def test_broken_marks_fall_back_to_the_length_split(tmp_path: Path, marked: str) -> None:
    def translate(unit: TextUnit) -> Any:
        return ("Un deux", marked) if unit.marked else "Suivant"

    _text, review = _write(_file(tmp_path, "a.srt", SRT), translate)
    assert [item.id for item in review] == ["c1-2"]


def test_reordered_marks_and_words_outside_marks(tmp_path: Path) -> None:
    def translate(unit: TextUnit) -> Any:
        return ("Alors deux, un", "Alors <g2>deux</g2>, <g1>un</g1>") if unit.marked else "Suivant"

    text, review = _write(_file(tmp_path, "a.srt", SRT), translate)
    # Each subtitle keeps the words of its own mark; loose words join the mark they follow.
    assert "00:00:03,000\nun\n" in text
    assert "00:00:06,000\nAlors deux,\n" in text
    assert review == []


def test_long_translations_wrap_on_two_lines_and_fast_ones_are_listed(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:06,000\n每个分区面积不超过两千五百平方米。\n\n2\n00:00:07,000 --> 00:00:08,000\n快\n"
    long = "Chaque compartiment ne doit pas dépasser deux mille cinq cents mètres carrés."

    def translate(unit: TextUnit) -> str:
        return long if unit.id == "c1" else "Une phrase bien trop longue pour une seule seconde"

    text, review = _write(_file(tmp_path, "a.srt", body), translate)
    lines = text.split("\n")
    first = lines[2:4]
    assert " ".join(first) == long and all(len(line) <= 42 for line in first)
    assert lines[4] == ""
    # The timings never change.
    assert "00:00:07,000 --> 00:00:08,000" in text
    assert [(item.id, item.context) for item in review] == [("c2", "第 2 条 · 00:00:07")]
    assert "读不完" in review[0].reason


def test_wrapping_into_chinese(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:09,000\nEvery compartment must stay below two thousand five hundred square metres.\n"
    zh = "每个防火分区的面积，都必须小于两千五百平方米。"
    text, review = _write(_file(tmp_path, "a.srt", body), lambda unit: zh, target_lang="zh")
    lines = text.split("\n")[2:4]
    assert "".join(lines) == zh and all(len(line) <= 18 for line in lines)
    assert lines[0].endswith("，")  # cut after the comma
    assert review == []


def test_never_start_a_line_with_french_punctuation(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:09,000\n你知道防火分区是什么意思吗\n"
    fr = "Est-ce que vous savez ce que veut dire un compartiment ?"
    text, _review = _write(_file(tmp_path, "a.srt", body), lambda unit: fr)
    for line in text.split("\n"):
        assert not line.startswith("?")


def test_dialogue_lines_keep_their_dashes(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:04,000\n- 有问题吗？\n- 没有。\n"
    answers = {"有问题吗？": "Des questions ?", "没有。": "Non."}
    text, _review = _write(_file(tmp_path, "a.srt", body), lambda unit: answers[unit.text])
    assert text == "1\n00:00:01,000 --> 00:00:04,000\n- Des questions ?\n- Non.\n"
    text, _review = _write(
        _file(tmp_path, "a.srt", body), lambda unit: answers[unit.text], MODE_BILINGUAL
    )
    assert text.endswith("- 有问题吗？\n- 没有。\n- Des questions ?\n- Non.\n")


def test_a_tag_closed_inside_the_words_stays_with_them(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:04,000\n<i>注意：</i>保持通道畅通。\n\n2\n00:00:05,000 --> 00:00:08,000\n保持<b>通道</b>\n"
    units = _units(_file(tmp_path, "a.srt", body))
    assert [unit.text for unit in units] == ["<i>注意：</i>保持通道畅通。", "保持<b>通道</b>"]
    text, _review = _write(
        _file(tmp_path, "a.srt", body),
        lambda unit: "<i>Attention :</i> dégagez le passage" if unit.id == "c1" else "Dégagez le <b>passage</b>",
    )
    assert "\n<i>Attention :</i> dégagez le passage\n" in text
    assert "\nDégagez le <b>passage</b>\n" in text


def test_formatting_codes_stay_around_the_translation(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:04,000\n{\\an8}<i>注意安全</i>\n"
    text, _review = _write(_file(tmp_path, "a.srt", body), lambda unit: "Attention")
    assert text.endswith("\n{\\an8}<i>Attention</i>\n")


def test_bilingual_srt_and_vtt_keep_source_lines_above(tmp_path: Path) -> None:
    text, _review = _write(_file(tmp_path, "a.srt", SRT), _keep_marks, MODE_BILINGUAL)
    assert "00:00:03,000\n今天我们主要讲一下\nT1\n\n2\n" in text
    vtt = SAMPLES[0]
    assert vtt.suffix == ".vtt"
    text, _review = _write(vtt, _keep_marks, MODE_BILINGUAL, out=tmp_path / "b.vtt")
    assert "\r\n<v 讲师>欢迎来到第二讲\r\n<v 讲师>T1\r\n\r\n" in text
    # CRLF everywhere, header and cue settings as they were.
    assert text.count("\r\n") == text.count("\n")
    assert text.startswith("WEBVTT\r\nKind: captions\r\n")
    assert "00:01.000 --> 00:03.000 align:start position:10%\r\n" in text


def test_ass_text_field_only(tmp_path: Path) -> None:
    ass = next(sample for sample in SAMPLES if sample.suffix == ".ass")
    long = "Pour un extincteur, {\\i1}regardez le manomètre{\\i0}, puis la date de validité,"

    def translate(unit: TextUnit) -> Any:
        if unit.id == "c1":
            return "Chapitre 1"
        return _MARK.sub("", f"<g1>{long}</g1> <g2>et le plomb.</g2>"), f"<g1>{long}</g1> <g2>et le plomb.</g2>"

    text, _review = _write(ass, translate, out=tmp_path / "a.ass")
    lines = text.split("\n")
    assert "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\an8}Chapitre 1" in lines
    second = next(line for line in lines if line.startswith("Dialogue: 0,0:00:03.50"))
    assert second.startswith("Dialogue: 0,0:00:03.50,0:00:06.00,Default,旁白,0,0,0,,Pour un extincteur,")
    assert second.count("\\N") == 1 and "{\\i1}" in second and "{\\i0}" in second
    assert "Dialogue: 0,0:00:06.00,0:00:08.00,Default,旁白,0,0,0,,et le plomb." in lines
    assert "Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,这一行是注释" in lines
    assert any(line.startswith("Style: Default,Microsoft YaHei,60") for line in lines)

    text, _review = _write(ass, translate, MODE_BILINGUAL, out=tmp_path / "b.ass")
    # The source stays; the position code is not repeated under it.
    assert "Default,,0,0,0,,{\\an8}第一章 设备检查\\NChapitre 1" in text


def test_a_unit_whose_source_changed_keeps_the_file_text(tmp_path: Path) -> None:
    path = _file(tmp_path, "a.srt", SRT)
    units = [TranslatedUnit(id="c3", text="别的文字", translation="Autre")]
    HOST.write(path, units, MODE_TRANSLATION_ONLY, tmp_path / "out.srt", {"target_lang": "fr"})
    assert (tmp_path / "out.srt").read_bytes() == path.read_bytes()


def test_gb18030_files_are_written_as_utf8_with_bom(tmp_path: Path) -> None:
    path = _file(tmp_path, "a.srt", SRT, encoding="gb18030")
    out = tmp_path / "out.srt"
    units = [TranslatedUnit(id=u.id, text=u.text, translation="Été") for u in _units(path)]
    HOST.write(path, units, MODE_TRANSLATION_ONLY, out, {"target_lang": "fr"})
    raw = out.read_bytes()
    assert raw.startswith(codecs.BOM_UTF8) and "Été".encode() in raw


# ── the check after writing (R5.15) ────────────────────────────────────────

SPLIT = """1
00:00:01,000 --> 00:00:03,000
The site manager checks the delivery notes

2
00:00:03,100 --> 00:00:05,000
<i>before the concrete is poured.</i>

3
00:00:06,000 --> 00:00:08,000
Thank you.
"""

SPLIT_ASS = """[Script Info]
ScriptType: v4.00+

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\i1}The site manager checks the delivery notes
Dialogue: 0,0:00:03.10,0:00:05.00,Default,,0,0,0,,before the concrete is poured.{\\i0}
Dialogue: 0,0:00:06.00,0:00:08.00,Default,,0,0,0,,Thank you.
"""

_SPLIT_FR = "Le chef de chantier vérifie les bons de livraison avant le coulage du béton."


def _not_found(source: Path, out: Path, translations: dict[str, str]) -> list[str]:
    """What the check after writing (``core/translation_core/rules_units.post_write_check``) lists."""
    units = _units(source)
    pieces = {unit.id: source_pieces(unit.marked) for unit in units}
    again = HOST.extract(out, {READ_BACK_OPTION: True})
    return missing_translations([unit.text for unit in again], list(translations.items()), pieces=pieces)


@pytest.mark.parametrize("name,body", [("a.srt", SPLIT), ("a.ass", SPLIT_ASS)], ids=["srt", "ass"])
@pytest.mark.parametrize("mode", [MODE_TRANSLATION_ONLY, MODE_BILINGUAL])
@pytest.mark.parametrize("with_marks", [False, True])
def test_a_sentence_split_over_two_subtitles_is_found_after_writing(
    tmp_path: Path, name: str, body: str, mode: str, with_marks: bool
) -> None:
    """Bilingual, each subtitle reads source then its half: the whole translation is never in one piece."""
    source = _file(tmp_path, name, body)
    halves = "<g1>Le chef de chantier vérifie les bons de livraison</g1> <g2>avant le coulage du béton.</g2>"

    def translate(unit: TextUnit) -> Any:
        if unit.marked:
            return (_SPLIT_FR, halves) if with_marks else _SPLIT_FR
        return "Merci."

    out = tmp_path / f"out_{name}"
    _text, review = _write(source, translate, mode, out=out)
    assert any("按长短比例" in item.reason for item in review) is not with_marks
    assert _not_found(source, out, {"c1-2": _SPLIT_FR, "c3": "Merci."}) == []


@pytest.mark.parametrize("mode", [MODE_TRANSLATION_ONLY, MODE_BILINGUAL])
def test_a_split_sentence_not_written_is_still_listed(tmp_path: Path, mode: str) -> None:
    source = _file(tmp_path, "a.srt", SPLIT)
    out = tmp_path / "out.srt"
    # The sentence came back unchanged from the writer (never written): listed.
    _write(source, lambda unit: unit.text if unit.marked else "Merci.", mode, out=out)
    assert _not_found(source, out, {"c1-2": _SPLIT_FR, "c3": "Merci."}) == ["c1-2"]
    # Written, then the second subtitle's half lost from the file: listed too.
    _write(source, lambda unit: _SPLIT_FR if unit.marked else "Merci.", mode, out=out)
    lines = out.read_text(encoding="utf-8").split("\n")
    assert sum("coulage" in line for line in lines) == 1
    out.write_text("\n".join(line for line in lines if "coulage" not in line), encoding="utf-8")
    assert _not_found(source, out, {"c1-2": _SPLIT_FR, "c3": "Merci."}) == ["c1-2"]


#: Split by length over the two subtitles, the second one gets only numbers: not a unit when read back.
_DIGITS_FR = "Le chef vérifie 12 34"


@pytest.mark.parametrize("name,body", [("a.srt", SPLIT), ("a.ass", SPLIT_ASS)], ids=["srt", "ass"])
def test_a_subtitle_left_with_only_numbers_is_read_back_for_the_check(tmp_path: Path, name: str, body: str) -> None:
    """Translation only: the second subtitle reads ``12 34``, which is no unit, yet the sentence is all there."""
    source = _file(tmp_path, name, body)
    out = tmp_path / f"out_{name}"
    _write(source, lambda unit: _DIGITS_FR if unit.marked else "Merci.", out=out)
    assert "12 34" in out.read_text(encoding="utf-8")
    # The text to translate is unchanged: the subtitle with only numbers is no unit.
    plain = _units(out)
    assert [unit.id for unit in plain] == ["c1", "c3"] and not any(unit.locked for unit in plain)
    # Read back for the check, it stands locked in its place, and the sentence is found.
    again = HOST.extract(out, {READ_BACK_OPTION: True})
    assert [(unit.id, unit.text, unit.locked) for unit in again] == [
        ("c1", "Le chef vérifie", False),
        ("k2.1", "12 34", True),
        ("c3", "Merci.", False),
    ]
    assert _not_found(source, out, {"c1-2": _DIGITS_FR, "c3": "Merci."}) == []
    # Without the subtitle that has only numbers the check could not see the sentence whole.
    pieces = {unit.id: source_pieces(unit.marked) for unit in _units(source)}
    assert missing_translations([unit.text for unit in plain], [("c1-2", _DIGITS_FR)], pieces=pieces) == ["c1-2"]


def test_read_back_is_the_units_plus_subtitles_without_letters(tmp_path: Path) -> None:
    for sample in SAMPLES:
        again = HOST.extract(sample, {READ_BACK_OPTION: True})
        assert [unit for unit in again if not unit.locked] == _units(sample)
        assert all(not any(char.isalpha() for char in unit.text) for unit in again if unit.locked)
    source = _file(tmp_path, "a.srt", SPLIT + "\n4\n00:00:09,000 --> 00:00:10,000\n1984\n")
    assert [unit.id for unit in _units(source)] == ["c1-2", "c3"]
    assert [(unit.id, unit.locked) for unit in HOST.extract(source, {READ_BACK_OPTION: True})] == [
        ("c1-2", False),
        ("c3", False),
        ("k4.1", True),
    ]


@pytest.mark.parametrize("name,body", [("a.srt", SPLIT), ("a.ass", SPLIT_ASS)], ids=["srt", "ass"])
@pytest.mark.parametrize("lost", ["numbers", "words"])
def test_a_split_sentence_losing_one_subtitle_is_still_listed(tmp_path: Path, name: str, body: str, lost: str) -> None:
    """Translation only, the second subtitle only numbers: losing either subtitle's share is listed."""
    source = _file(tmp_path, name, body)
    out = tmp_path / f"out_{name}"
    _write(source, lambda unit: _DIGITS_FR if unit.marked else "Merci.", out=out)
    text = out.read_text(encoding="utf-8")
    gone = "12 34" if lost == "numbers" else "Le chef vérifie"
    assert text.count(gone) == 1
    out.write_text(text.replace(gone, ""), encoding="utf-8")
    assert _not_found(source, out, {"c1-2": _DIGITS_FR, "c3": "Merci."}) == ["c1-2"]
    # The share left as the source (not written) is listed too.
    back = "<i>before the concrete is poured.</i>" if name.endswith(".srt") else "before the concrete is poured."
    first = "The site manager checks the delivery notes"
    out.write_text(text.replace(gone, back if lost == "numbers" else first), encoding="utf-8")
    assert _not_found(source, out, {"c1-2": _DIGITS_FR, "c3": "Merci."}) == ["c1-2"]


# ── an empty line inside a subtitle ─────────────────────────────────────────

BLANK_SRT = (
    "1\r\n00:00:01,000 --> 00:00:05,000\r\n第一条上半\r\n \r\n\r\n空行后的下半\r\n还有一行\r\n\r\n"
    "2\r\n00:00:05,000 --> 00:00:09,000\r\n第二条内容。\r\n"
)
ASS_HEAD = "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
ASS_LINE = "Dialogue: 0,0:00:01.00,0:00:09.00,Default,,0,0,0,,"


def test_srt_text_after_an_empty_line_is_translated_in_place(tmp_path: Path) -> None:
    source = _file(tmp_path, "a.srt", BLANK_SRT)
    units = _units(source)
    # The first half is not joined with the next subtitle.
    assert [(unit.id, unit.text, unit.marked) for unit in units] == [
        ("c1.1", "第一条上半", ""),
        ("c1.2", "空行后的下半还有一行", ""),
        ("c2", "第二条内容。", ""),
    ]
    assert [unit.context for unit in units[:2]] == ["第 1 条第 1 行 · 00:00:01", "第 1 条第 4 行 · 00:00:01"]
    text, review = _write(source, _keep_marks)
    assert text == (
        "1\r\n00:00:01,000 --> 00:00:05,000\r\nT c1.1\r\n \r\n\r\nT c1.2\r\n\r\n"
        "2\r\n00:00:05,000 --> 00:00:09,000\r\nT c2\r\n"
    )
    assert review == []
    text, _review = _write(source, _keep_marks, MODE_BILINGUAL)
    assert "\r\n第一条上半\r\nT c1.1\r\n \r\n\r\n空行后的下半\r\n还有一行\r\nT c1.2\r\n\r\n2\r\n" in text


def test_a_piece_without_a_translation_keeps_its_text(tmp_path: Path) -> None:
    source = _file(tmp_path, "a.srt", BLANK_SRT)
    out = tmp_path / "out.srt"
    units = [TranslatedUnit(id="c1.1", text="第一条上半", translation="Un")]
    for mode, first in ((MODE_TRANSLATION_ONLY, "Un"), (MODE_BILINGUAL, "第一条上半\r\nUn")):
        HOST.write(source, units, mode, out, {"target_lang": "fr"})
        assert out.read_bytes().decode() == BLANK_SRT.replace("第一条上半", first)


@pytest.mark.parametrize(
    "between",
    ["\n2\n", "2\n", "\n\n2\n\n", "\n", "\n1984\n\n2\n", "\nscene-b\n"],
    ids=["plain", "no-blank", "blank-after-number", "no-number", "stray-number", "label"],
)
def test_numbers_and_labels_before_a_timing_line_are_not_text(tmp_path: Path, between: str) -> None:
    body = f"1\n00:00:01,000 --> 00:00:02,000\n甲\n{between}00:00:02,000 --> 00:00:03,000\n乙\n\n3\n"
    source = _file(tmp_path, "a.srt", body)
    assert [(unit.id, unit.text) for unit in _units(source)] == [("c1-2", "甲乙")]
    text, _review = _write(source, _keep_marks)
    assert text == body.replace("甲", "T1").replace("乙", "T2")


BAD_TIMINGS = [
    # parts missing or separated differently
    "00:00:05 --> 00:00:09",
    "00:05 --> 00:09",
    "5.000 --> 9.000",
    "00:00:05:000 --> 00:00:09:000",
    "00.00.05,000 --> 00.00.09,000",
    "00;00;05,000 --> 00;00;09,000",
    "00-00-05,000 --> 00-00-09,000",
    "00: 00: 05, 000 --> 00: 00: 09, 000",
    "00 00 05 000 --> 00 00 09 000",
    "00h00m05s --> 00h00m09s",
    "00：00：05,000 --> 00：00：09,000",
    "００：００：０５，０００ －－＞ ００：００：０９，０００",
    "00∶00∶05。000 --> 00∶00∶09。000",
    # other arrows, or none
    "00:00:5,000 -> 00:00:9,000",
    "00:00:05,000 → 00:00:09,000",
    "00:00:05,000 —> 00:00:09,000",
    "00:00:05,000 –> 00:00:09,000",
    "00:00:05,000 -- > 00:00:09,000",
    "00:00:05,000 ==> 00:00:09,000",
    "00:00:05,000 --&gt; 00:00:09,000",
    "00:00:05,000 - 00:00:09,000",
    "00:00:05,000-00:00:09,000",
    "00:00:05,000 ~ 00:00:09,000",
    "00:00:05,000 至 00:00:09,000",
    "00:00:05,000 to 00:00:09,000",
    "00:00:05,000 00:00:09,000",
    "00:00:05,000,00:00:09,000",
    # something in front, letters for digits, one time missing, two lines
    "-00:00:01,000 --> 00:00:09,000",
    "[00:00:05,000] --> [00:00:09,000]",
    "时间 00:00:05,000 --> 00:00:09,000",
    "OO:OO:O5,OOO --> OO:OO:O9,OOO",
    "00:00:05,000 -->",
    "--> 00:00:09,000",
    "-->",
    "00:00:05,000",
    "00:00:05,000\n00:00:09,000",
]


@pytest.mark.parametrize("before", ["\n2\n", "\n7\n", "\n2\n\n", "\n2.\n", "2\n", "\n"])
@pytest.mark.parametrize("timing", BAD_TIMINGS)
def test_a_timing_line_that_cannot_be_read_is_not_text(tmp_path: Path, timing: str, before: str) -> None:
    body = (
        f"1\n00:00:01,000 --> 00:00:04,000\n甲。\n\n甲二。\n{before}{timing}\n乙。\n\n乙二。\n\n"
        "3\n00:00:10,000 --> 00:00:12,000\n丙。\n"
    )
    source = _file(tmp_path, "a.srt", body)
    assert [unit.text for unit in _units(source)] == ["甲。", "甲二。", "丙。"]
    text, _review = _write(source, _keep_marks)
    assert text == body.replace("甲。", "T c1.1").replace("甲二。", "T c1.2").replace("丙。", "T c2")


@pytest.mark.parametrize("first", ["1\n", ""], ids=["numbered", "no-number"])
@pytest.mark.parametrize(
    "block", ["2\n乙。", "7\n乙。", "1\n乙。", "7\n5s - 9s\n乙。", "7\nscene-b\n00:00:05,000 --> 00:00:09,000\n丁。"]
)
def test_a_number_where_a_subtitle_starts_is_not_text(tmp_path: Path, block: str, first: str) -> None:
    body = first + "00:00:01,000 --> 00:00:04,000\n甲。\n\n" + block + "\n\n3\n00:00:10,000 --> 00:00:12,000\n丙。\n"
    source = _file(tmp_path, "a.srt", body)
    assert [unit.text for unit in _units(source) if unit.text != "丁。"] == ["甲。", "丙。"]
    text, _review = _write(source, lambda unit: unit.text.replace("。", "."))
    assert text == body.replace("甲。", "甲.").replace("丙。", "丙.").replace("丁。", "丁.")


@pytest.mark.parametrize("line", ["会议 8:30 开始。", "8:00-12:00 开放。", "宽 3.5 米，高 4.2 米。", "2026.12.23 完成。", "<i>共 5 人</i>"])
def test_text_with_numbers_after_an_empty_line_is_still_translated(tmp_path: Path, line: str) -> None:
    body = f"1\n00:00:01,000 --> 00:00:04,000\n甲。\n\n{line}\n\n2\n00:00:10,000 --> 00:00:12,000\n丙。\n"
    assert len(_units(_file(tmp_path, "a.srt", body))) == 3


def test_a_number_right_after_the_text_and_a_blank_line_before_the_timing(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:04,000\n甲\n\n乙\n2\n\n00:00:05,000 --> 00:00:09,000\n丙\n"
    source = _file(tmp_path, "a.srt", body)
    assert [unit.text for unit in _units(source)] == ["甲", "乙", "丙"]
    text, _review = _write(source, _keep_marks)
    assert text == body.replace("甲", "T c1.1").replace("乙", "T c1.2").replace("丙", "T c2")


def test_a_blank_line_still_ends_a_vtt_subtitle(tmp_path: Path) -> None:
    body = "WEBVTT\n\n00:01.000 --> 00:02.000\n甲。\n\nNOTE 说明\n\n00:03.000 --> 00:04.000\n乙。\n"
    for name in ("a.vtt", "a.srt"):  # a WebVTT file with the wrong extension keeps its notes too
        assert [unit.text for unit in _units(_file(tmp_path, name, body))] == ["甲。", "乙。"]


def test_ass_text_around_empty_lines_is_translated_in_place(tmp_path: Path) -> None:
    source = _file(tmp_path, "a.ass", f"{ASS_HEAD}{ASS_LINE}{{\\an8}}第一行\\N\\n空行后\\N内容\\N\n{ASS_LINE}\\N正常一句。\n")
    assert [(unit.id, unit.text) for unit in _units(source)] == [
        ("c1.1", "第一行"),
        ("c1.2", "空行后内容"),
        ("c2", "正常一句。"),
    ]
    text, review = _write(source, _keep_marks)
    assert text == f"{ASS_HEAD}{ASS_LINE}{{\\an8}}T c1.1\\N\\nT c1.2\\N\n{ASS_LINE}\\NT c2\n"
    assert review == []
    text, _review = _write(source, _keep_marks, MODE_BILINGUAL)
    assert "{\\an8}第一行\\NT c1.1\\N\\n空行后\\N内容\\NT c1.2\\N\n" in text


def test_speaker_lines_with_an_empty_line_between_them(tmp_path: Path) -> None:
    body = "1\n00:00:01,000 --> 00:00:09,000\n- 有问题吗？\n\n- 没有。\n\n♪♪\n"
    source = _file(tmp_path, "a.srt", body)
    assert [(unit.id, unit.text) for unit in _units(source)] == [("c1.1", "有问题吗？"), ("c1.2", "没有。")]
    text, _review = _write(source, _keep_marks)
    assert text == body.replace("有问题吗？", "T c1.1").replace("没有。", "T c1.2")


@pytest.mark.parametrize("mode", [MODE_TRANSLATION_ONLY, MODE_BILINGUAL])
@pytest.mark.parametrize("name,body", [("a.srt", BLANK_SRT), ("a.ass", f"{ASS_HEAD}{ASS_LINE}第一行\\N\\N空行后内容\n")])
def test_the_check_after_writing_finds_each_piece(tmp_path: Path, name: str, body: str, mode: str) -> None:
    source = _file(tmp_path, name, body)
    out = tmp_path / f"out_{name}"
    answers = {unit.id: f"Partie {number}" for number, unit in enumerate(_units(source))}
    _write(source, lambda unit: answers[unit.id], mode, out=out)
    assert _not_found(source, out, answers) == []
    out.write_bytes(out.read_bytes().replace(b"Partie 1", b""))
    assert _not_found(source, out, answers) == ["c1.2"]


@pytest.mark.parametrize(
    "target,answer,expected",
    [
        ("zh", "译文第一行\n\n译文第二行", "译文第一行译文第二行"),
        ("zh", "使用 BIM\r\nmodel 检查", "使用 BIM model 检查"),
        ("ko", "안전\n점검", "안전 점검"),
        ("fr", "Une\nligne", "Une ligne"),
    ],
)
def test_line_breaks_from_the_model_never_cut_a_subtitle(tmp_path: Path, target: str, answer: str, expected: str) -> None:
    ass = _file(tmp_path, "a.ass", f"{ASS_HEAD}{ASS_LINE}Hello there\n")
    text, _review = _write(ass, lambda unit: answer, target_lang=target)
    assert text == f"{ASS_HEAD}{ASS_LINE}{expected}\n"
    speakers = _file(tmp_path, "b.ass", f"{ASS_HEAD}{ASS_LINE}- Hello\\N- there\n")
    text, _review = _write(speakers, lambda unit: answer, target_lang=target)
    assert text == f"{ASS_HEAD}{ASS_LINE}- {expected}\\N- {expected}\n"


def test_line_breaks_inside_marks_never_cut_a_subtitle(tmp_path: Path) -> None:
    source = _file(tmp_path, "a.srt", SRT)
    marked = "<g1>第一\n\n段</g1>\n<g2>第二段</g2>"
    text, _review = _write(
        source, lambda unit: (_MARK.sub("", marked), marked) if unit.marked else "下一个", target_lang="zh"
    )
    assert "\n第一段\n\n2\n" in text and "\n第二段\n\n3\n" in text


# ── a whole task ────────────────────────────────────────────────────────────

_NON_ASCII = re.compile(r"[^\x00-\x7f⟦⟧]")


class _AsciiEngine(FakeEngine):
    """Translates into ASCII and keeps marks and placeholders, so no check fires."""

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls.append(list(texts))
        self.prompts.append(system_prompt)
        return {text: "FR " + _NON_ASCII.sub("x", text) for text in texts}

    def chat(self, system, user):
        # 仅译文模式下「中文 + 外文」的内容（「2500 m²」）走结构化的那一路（core/mixed_language.py）。
        try:
            payload = json.loads(user)
        except ValueError:
            payload = None
        if isinstance(payload, list) and payload and all(isinstance(item, dict) and "text" in item for item in payload):
            self.calls.append([item["text"] for item in payload])
            return json.dumps(
                [
                    {"id": item["id"], "action": "translate", "translation": "FR " + _NON_ASCII.sub("x", item["text"])}
                    for item in payload
                ]
            )
        return json.dumps([])


class SubtitleTypeRunTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        tm_manager.init_db()
        self.source = self.app_data_dir.parent / "videos"
        self.source.mkdir(parents=True)
        for sample in SAMPLES:
            (self.source / sample.name).write_bytes(sample.read_bytes())
        self.surface = AdapterSurface(load_manifest(SUBTITLE_DIR), HOST)

    def _run(
        self, options: dict[str, bool], engine: _AsciiEngine | None = None, files: list[Path] | None = None
    ) -> tuple[DoneMsg, _AsciiEngine]:
        settings = AppSettings(target_lang="fr")
        settings.extensions["subtitle"] = ExtensionSettings(smart_context=False)
        engine = engine or _AsciiEngine()
        with patch("core.engine_dispatcher.build_role_engine", return_value=engine):
            runner = self.surface.build_runner(
                RunnerRequest(
                    files=[_item(path) for path in files or [self.source / sample.name for sample in SAMPLES]],
                    settings=settings,
                    source_root=self.source,
                    options=TaskOptions(options=options),
                    source_lang="zh",
                    key_overrides={},
                )
            )
            runner.start()
            messages = _drain(runner)
        done = messages[-1]
        assert isinstance(done, DoneMsg), done
        return done, engine

    def test_samples_translate_with_timings_in_place(self) -> None:
        done, engine = self._run({})
        assert [result["status"] for result in done.file_results] == ["completed"] * len(SAMPLES)
        sent = "\n".join(engine.sent)
        # Joined sentences go out with one mark per subtitle; codes never reach the model.
        assert "<g1>" in sent and "<g2>" in sent
        for secret in ("{\\i1}", "&amp;", "<v ", "-->", "Dialogue", "align:start"):
            assert secret not in sent
        assert engine.prompts and all("<g1>" in prompt for prompt in engine.prompts)
        outputs = {result["name"]: Path(result["output_path"]) for result in done.file_results}
        srt = outputs["培训视频.srt"].read_text(encoding="utf-8")
        before = (self.source / "培训视频.srt").read_text(encoding="utf-8")
        timings = re.compile(r"^\d\d:\d\d:\d\d,\d{3} --> .*$", re.M)
        assert timings.findall(srt) == timings.findall(before)
        # The marks came back: each half lands in its own subtitle, nothing to review for it.
        assert "00:01:07,800\nFR xxxxxxxxx\n\n3\n00:01:07,800 --> 00:01:10,500\nxxxxxxxxxxx\n" in srt
        assert "c2-3" not in json.dumps(done.review, ensure_ascii=False)
        ass = outputs["特效字幕.ass"].read_text(encoding="utf-8")
        assert "{\\i1}" in ass and "{\\p1}m 0 0 l 100 0 100 100 0 100{\\p0}" in ass

    def test_bilingual_switch(self) -> None:
        done, _engine = self._run({"bilingual": True})
        names = sorted(Path(result["output_path"]).name for result in done.file_results)
        assert all("_双语" in name for name in names)
        srt = Path(next(r["output_path"] for r in done.file_results if r["name"] == "培训视频.srt")).read_text(encoding="utf-8")
        assert "00:01:05,200 --> 00:01:07,800\n今天我们主要讲一下\nFR " in srt
        # The check after writing finds the sentences split over two subtitles (each source then its half).
        assert PROBLEM_UNIT not in json.dumps(done.review, ensure_ascii=False)
        assert [result["status"] for result in done.file_results] == ["completed"] * len(SAMPLES)

    def test_a_subtitle_left_with_only_numbers_is_not_listed_as_source(self) -> None:
        """Translation only, the marks lost: split by length, the second subtitle gets ``12 34`` (no unit)."""
        path = self.source / "chantier.srt"
        path.write_text(SPLIT, encoding="utf-8")

        class _LosesMarks(_AsciiEngine):
            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                done = super().translate_batch(texts, target_lang, system_prompt, source_lang)
                return {text: _DIGITS_FR if "delivery notes" in text else value for text, value in done.items()}

        done, engine = self._run({}, _LosesMarks(), [path])
        sent = "\n".join(engine.sent)
        assert "delivery notes" in sent
        srt = Path(done.file_results[0]["output_path"]).read_text(encoding="utf-8")
        assert "Le chef vérifie\n\n2\n00:00:03,100 --> 00:00:05,000\n<i>12 34</i>\n" in srt
        review = json.dumps(done.review, ensure_ascii=False)
        assert "按长短比例" in review
        assert PROBLEM_UNIT not in review
