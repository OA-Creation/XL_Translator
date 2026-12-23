"""说明块里几行合成的整句：对照表里看得到、改得了，重新写回以后没改过的译文一句不少。"""
from __future__ import annotations

import json
from functools import partial
from pathlib import Path

import pytest

from api.cad_review_service import CadReviewService
from core.formats.cad.cad_note_edits import LINE_EDITED_REVIEW
from core.formats.cad.cad_review import clear_applied_edits, load_review, rewrite_files, save_edits
from core.formats.cad.cad_translation import CadPipelineOptions, _plain_text
from core.review_edit import cleanup, store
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
    monkeypatch.setattr(store, "root_dir", lambda: tmp_path / "review-edits")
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


def _rewrite(batch: Path, key: str, edits: dict[str, str] | None = None) -> dict:
    if edits:
        save_edits(batch, key, edits)
    [result] = rewrite_files(batch, [key], converter=None)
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


def _unresolved(batch: Path) -> set[str]:
    return {source for source, row in _rows(batch).items() if row["status"] == "unresolved"}


def test_old_record_lists_the_sentences_and_keeps_the_last_translated_drawing(tmp_path, monkeypatch):
    batch, key = _run(tmp_path, monkeypatch)
    _forget_sentences(batch, key)
    before = _output(batch).read_bytes()
    service = CadReviewService(None)
    for _ in range(2):  # 再写回一次，留的仍是有译文的那一份
        service._run_rewrite("t1", batch, [key], None)
        [result] = service._rewrites["t1"]["results"]
        assert result["ok"] and result["untranslated"] == 2
        assert _unresolved(batch) == {DOOR + CLEAR, STORE + CHECK}
        assert _output(batch).read_bytes() != before
        assert store.previous_copy("t1", key, _output(batch)).read_bytes() == before
    assert cleanup.usage().kept_versions == 1  # 和 Word、Excel 的上一版同一套清理规则

    _rewrite(batch, key, {DOOR + CLEAR: "1. Door shut", STORE + CHECK: "2. Data checked"})
    assert _printed(batch) == "Design notes 1. Door shut 2. Data checked 3. No sundries in the meeting room"


def test_nothing_is_written_when_the_last_drawing_cannot_be_kept(tmp_path, monkeypatch):
    batch, key = _run(tmp_path, monkeypatch)
    _forget_sentences(batch, key)
    before, record = _output(batch).read_bytes(), Path(key).read_bytes()

    copy2 = store.shutil.copy2

    def full(source, target):
        if Path(target).suffix == ".partial":
            raise OSError(28, "No space left on device")
        return copy2(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(store.shutil, "copy2", full)
        [result] = rewrite_files(batch, [key], converter=None, keep_previous=partial(store.keep_last_translated, "t1"))
    assert not result["ok"] and result["message"].startswith("没能先留一份")
    assert (_output(batch).read_bytes(), Path(key).read_bytes()) == (before, record)
    assert store.previous_copy("t1", key, _output(batch)) is None


def test_no_copy_when_no_translation_goes(tmp_path, monkeypatch):
    batch, key = _run(tmp_path, monkeypatch)
    service = CadReviewService(None)
    service._run_rewrite("t1", batch, [key], None)
    assert service._rewrites["t1"]["results"][0]["untranslated"] == 0
    assert store.previous_copy("t1", key, _output(batch)) is None


def test_old_layered_record_already_rewritten_keeps_the_line_translations(tmp_path, monkeypatch):
    """旧版写回过的分图层图纸：图上是各行译文拼起来的，不能当成整句的译文，说成已翻译。"""
    batch, key = _run(tmp_path, monkeypatch, mode="layered")
    for _ in range(2):
        _forget_sentences(batch, key)
        assert _rewrite(batch, key)["untranslated"] == 2
    assert _unresolved(batch) == {DOOR + CLEAR, STORE + CHECK}
    assert "1. Pump room doors Keep clear 2. Data in cabinet Check first" in _printed(batch)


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
