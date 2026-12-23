"""说明块里几行合成的整句：对照表里看得到、改得了，重新写回以后没改过的译文一句不少。"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from core.formats.cad import cad_note_recall
from core.formats.cad.cad_note_recall import JOINED_TO_PREVIOUS, LINE_EDITED_REVIEW, split_note
from core.formats.cad.cad_review import clear_applied_edits, load_review, rewrite_files, save_edits
from core.formats.cad.cad_translation import CadPipelineError, CadPipelineOptions, _plain_text
from tests.test_cad_new_features import _drawing, _entities, _field, _text
from tests.test_cad_review import _run_task

DOOR, CLEAR = "1、水泵房的防火门应当常闭并且", "保持通道畅通不得堆放任何杂物。"
STORE, CHECK = "2、资料放在柜子里面施工前", "应当核对清楚后再进行施工。"
NUMBERED = ["设计说明", DOOR, CLEAR, STORE, CHECK, "3、会议室不得堆放任何杂物。"]
ENGLISH = {
    "设计说明": "Design notes", DOOR: "1. Pump room doors", CLEAR: "Keep clear", STORE: "2. Data in cabinet", CHECK: "Check first",
    DOOR + CLEAR: "1. Keep the pump room fire door closed and the passage free of all sundries",
    STORE + CHECK: "2. Check the data kept in the cabinet carefully before the works start",
    "3、会议室不得堆放任何杂物。": "3. No sundries in the meeting room",
}


def _notes(lines: list[str]) -> str:
    return _drawing(*(pair for no, line in enumerate(lines) for pair in _text(f"{0x40 + no:X}", line, y=-4 * no)))


def _run(tmp_path, monkeypatch, lines=NUMBERED, english=ENGLISH, mode="source_first") -> tuple[Path, str]:
    batch = _run_task(
        tmp_path, monkeypatch, drawing=_notes(lines),
        translator=lambda texts, _glossary, **_: {text: english[text] for text in texts if text in english},
        options=CadPipelineOptions(source_lang="zh", target_lang="en", display_mode=mode, bilingual_v3=True),
    )
    return batch, load_review(batch)["files"][0]["key"]


def _forget_sentences(batch: Path, key: str) -> None:
    """改成旧版本留下的记录：没有合成的整句。"""
    path = Path(key)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    kept = [unit for unit in manifest["units"] if not unit["unit_id"].startswith("note:")]
    assert len(kept) < len(manifest["units"])
    path.write_text(json.dumps({**manifest, "units": kept}, ensure_ascii=False), encoding="utf-8")


def _output(batch: Path) -> Path:
    return Path(json.loads(batch.read_text(encoding="utf-8"))["files"][0]["output_path"])


def _printed(batch: Path) -> str:
    """图上双语加的那一整块译文（折行接起来）。"""
    [note] = [_field(body, 1) for body in _entities(_output(batch), "MTEXT")]
    return " ".join(_plain_text(note).split())


def _rows(batch: Path) -> dict[str, dict]:
    return {row["source"]: row for row in load_review(batch)["files"][0]["rows"]}


def _rewrite(batch: Path, key: str, edits: dict[str, str] | None = None, converter=None) -> dict:
    if edits:
        save_edits(batch, key, edits)
    [result] = rewrite_files(batch, [key], converter=converter)
    assert result["ok"], result
    clear_applied_edits(batch, [result])
    return result


@pytest.mark.parametrize("mode", ["source_first", "translation_first", "layered"])
def test_joined_sentence_is_listed_editable_and_survives_a_rewrite(tmp_path, monkeypatch, mode):
    batch, key = _run(tmp_path, monkeypatch, mode=mode)
    assert _rows(batch)[DOOR + CLEAR]["translation"] == ENGLISH[DOOR + CLEAR]
    before = _printed(batch)
    result = _rewrite(batch, key, {"3、会议室不得堆放任何杂物。": "3. Keep the meeting room tidy"})
    assert result["untranslated"] == 0
    assert _printed(batch) == before.replace("No sundries in the meeting room", "Keep the meeting room tidy") != before

    result = _rewrite(batch, key, {DOOR + CLEAR: "1. Fire door stays shut"})
    assert result["applied"] == [DOOR + CLEAR]
    assert "1. Fire door stays shut 2. Check the data" in _printed(batch)


@pytest.mark.parametrize("mode", ["source_first", "layered"])
def test_old_record_takes_the_sentence_back_from_the_drawing(tmp_path, monkeypatch, mode):
    batch, key = _run(tmp_path, monkeypatch, mode=mode)
    before = _printed(batch)
    _forget_sentences(batch, key)
    result = _rewrite(batch, key, {"设计说明": "General notes"})
    assert result["untranslated"] == 0
    assert _printed(batch) == before.replace("Design notes", "General notes")
    assert _rows(batch)[STORE + CHECK]["translation"] == ENGLISH[STORE + CHECK]
    assert _rows(batch)[STORE + CHECK]["status"] == "translated"


def test_old_record_without_numbers_keeps_every_word(tmp_path, monkeypatch):
    lines = ["设计说明", "水泵房的防火门应当常闭并且", CLEAR, "资料放在柜子里面施工前", CHECK, "会议室不得堆放任何杂物。"]
    first, second = lines[1] + lines[2], lines[3] + lines[4]
    english = {"设计说明": "Design notes", first: "Keep the door closed", second: "Check the data first", lines[5]: "No sundries"}
    batch, key = _run(tmp_path, monkeypatch, lines, english)
    before = _output(batch).read_bytes()
    _forget_sentences(batch, key)
    for _ in range(2):  # 再写回一次也不丢、不重复
        _rewrite(batch, key)
        assert _output(batch).read_bytes() == before
    rows = _rows(batch)
    assert rows[first]["translation"].split() == "Keep the door closed Check the data first".split()
    assert (rows[first]["status"], rows[second]["status"], rows[second]["reason"]) == ("review", "review", JOINED_TO_PREVIOUS)
    _rewrite(batch, key, {first: "Door closed", second: "Data checked"})
    assert _printed(batch) == "Design notes Door closed Data checked No sundries"


def test_old_record_lists_the_sentence_when_the_drawing_is_gone(tmp_path, monkeypatch):
    batch, key = _run(tmp_path, monkeypatch)
    _forget_sentences(batch, key)
    _output(batch).unlink()
    assert _rewrite(batch, key)["untranslated"] == 2
    assert {source for source, row in _rows(batch).items() if row["status"] == "unresolved"} == {DOOR + CLEAR, STORE + CHECK}


def test_editing_one_line_flags_the_whole_sentence(tmp_path, monkeypatch):
    batch, key = _run(tmp_path, monkeypatch, mode="layered")
    _rewrite(batch, key, {CLEAR: "Nothing in the way"})
    row = _rows(batch)[DOOR + CLEAR]
    assert (row["status"], row["reason"]) == ("review", LINE_EDITED_REVIEW)
    assert ENGLISH[DOOR + CLEAR] in _printed(batch)


def test_edit_of_a_dotted_line_reaches_the_drawing(tmp_path, monkeypatch):
    dotted = "2、钢筋保护层 : ........ 5cm"
    english = {**ENGLISH, dotted: "2. Rebar cover: 5 cm", "2、钢筋保护层 :": "2. Rebar cover"}
    batch, key = _run(tmp_path, monkeypatch, ["设计说明", DOOR, CLEAR, dotted, "3、会议室不得堆放任何杂物。"], english)
    assert "2. Rebar cover 3." in _printed(batch)
    _rewrite(batch, key, {dotted: "2. Concrete cover 5 cm"})
    assert "2. Concrete cover 5 cm 3." in _printed(batch)
    _rewrite(batch, key)
    assert "2. Concrete cover 5 cm 3." in _printed(batch)


class _CopyConverter:
    def __init__(self, fails: bool) -> None:
        self.fails = fails

    def dwg_to_dxf(self, source: Path, destination: Path) -> Path:
        if self.fails:
            raise CadPipelineError("转换失败")
        return Path(shutil.copyfile(source, destination))


@pytest.mark.parametrize("fails", [False, True])
def test_translated_dwg_is_converted_to_read_the_sentence(tmp_path, monkeypatch, fails):
    batch, key = _run(tmp_path, monkeypatch)
    recall = cad_note_recall.NoteRecall([], {}, units=[], failed=[], output=_output(batch).rename(tmp_path / "a.dwg"),
                                        converter=_CopyConverter(fails))
    texts = recall._read_output(lambda method: method)
    assert [text.after for text in texts] == ([] if fails else [NUMBERED[-1]])


def test_split_only_when_there_is_one_way():
    one, two = re.compile(r"^1\.", re.MULTILINE), re.compile(r"^2\.", re.MULTILINE)
    parts = [("Notes", None), (None, one), (None, two)]
    assert split_note("Notes\n1. Door\nshut\n2. Data", parts) == ["Notes", "1. Door\nshut", "2. Data"]
    assert split_note("Notes\n1. Door\n2. cm wide\n2. Data", parts) is None  # 折行正好折在「2.」前面
    assert split_note("Notes\n1. Door", parts) is None
    assert split_note("Other\n1. Door\n2. Data", parts) is None
