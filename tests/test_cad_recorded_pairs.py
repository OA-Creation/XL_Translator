"""原图旁边已有外文的文字，上次翻没翻记在记录里：对照表重新写回时照它来，译文不消失，也不多翻。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.formats.cad.cad_layout_units import ExistingTranslation
from core.formats.cad.cad_pair_check import PAIR_UNKNOWN_REVIEW, PairCheckResult, RecordedPairs, texts_with, unit_places
from core.formats.cad.cad_review import clear_applied_edits, load_review, rewrite_files, save_edits
from core.formats.cad.cad_translation import CadPipelineOptions
from core.translation_core.drawing_flow import DrawingCoreFlow
from tests.test_cad_review import _run_task

SAMPLES = Path(__file__).parent / "fixtures/cad/layout_bench"


def _run(tmp_path, monkeypatch, verdict: str, sample: str = "existing_pairs_unsure") -> tuple[Path, str, Path]:
    """翻译一次：模型对每一对都答 ``verdict``；重新写回时没有模型可问。"""
    def select(_flow, job):
        job.pair_check_result = PairCheckResult(**{verdict: {item.unit_id for item in job.pair_checks}})

    with monkeypatch.context() as patch:
        patch.setattr(DrawingCoreFlow, "select", select)
        batch = _run_task(
            tmp_path, monkeypatch, drawing=(SAMPLES / f"{sample}.dxf").read_text(encoding="utf-8"),
            translator=lambda texts, _glossary, **_: {text: "Texte " + " ".join(re.findall(r"[A-Z]*\d+[A-Z%]*", text)) for text in texts},
            options=CadPipelineOptions(source_lang="zh", target_lang="fr", display_mode="source_first", bilingual_v3=True),
        )
    [entry] = json.loads(batch.read_text(encoding="utf-8"))["files"]
    return batch, entry["manifest_path"], Path(entry["output_path"])


def _edit_record(key: str, change) -> None:
    manifest = json.loads(Path(key).read_text(encoding="utf-8"))
    change(manifest)
    Path(key).write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


@pytest.mark.parametrize("missing", [(), ("existing_translation_units",)])
@pytest.mark.parametrize("verdict", ["rejected", "confirmed"])
def test_rewrite_follows_the_first_decision(tmp_path, monkeypatch, verdict, missing):
    batch, key, output = _run(tmp_path, monkeypatch, verdict)
    before = output.read_bytes()
    rows = load_review(batch)["files"][0]["rows"]
    assert bool(rows) == (verdict == "rejected")
    for field in missing:
        _edit_record(key, lambda manifest, field=field: manifest.pop(field))
    for _ in range(2):
        [result] = rewrite_files(batch, [key], converter=None)
        assert result["ok"] and result["untranslated"] == 0
        assert output.read_bytes() == before
        assert load_review(batch)["files"][0]["rows"] == rows


def test_skipped_text_stored_as_garbled_chinese_stays_skipped(tmp_path, monkeypatch):
    batch, key, _output = _run(tmp_path, monkeypatch, "confirmed", "legacy_notes_bilingual")
    before = json.loads(Path(key).read_text(encoding="utf-8"))
    assert before["existing_translation_skipped"] and before["legacy_text_repaired"]
    [result] = rewrite_files(batch, [key], converter=None)
    after = json.loads(Path(key).read_text(encoding="utf-8"))
    assert result["ok"] and after["existing_translation_units"] == before["existing_translation_units"]
    assert [unit["source"] for unit in after["units"]] == [unit["source"] for unit in before["units"]]


def test_old_record_with_fewer_skips_than_places_is_unclear():
    item = ExistingTranslation("a", "檩条", "Pannes Z", False)
    twin = ExistingTranslation("b", "檩条", "Pannes Z", False)
    record = RecordedPairs(units=None, skipped=("檩条",), sent=frozenset())
    assert record.settle({"a": item, "b": twin}, [], {}, {}) == ({}, {"a", "b"})
    assert record.settle({"a": item}, [], {}, {}) == ({"a": item}, set())


@pytest.mark.parametrize(("extension", "expected"), [(".dxf", ({"a"}, set())), (".dwg", (set(), {"a", "b"}))])
def test_old_record_trusts_reading_order_only_for_dxf(extension, expected):
    """旧记录只有读到的次序：DWG 重新转换后，跳过的和翻过的两处编号可能正好对调，不能据此跳过。"""
    record = RecordedPairs.from_manifest(
        {"source_extension": extension, "existing_translation_skipped": ["檩条"], "units": [{"unit_id": "b", "source": "檩条"}]}
    )
    both = [ExistingTranslation(name, "檩条", "Pannes Z", False) for name in ("a", "b")]
    kept, unknown = record.settle({}, both, {"a": "檩条", "b": "檩条"}, {})
    assert (set(kept), unknown) == expected


def test_unclear_source_is_marked_for_review(tmp_path, monkeypatch):
    batch, key, output = _run(tmp_path, monkeypatch, "rejected")
    before = output.read_bytes()
    monkeypatch.setattr(
        RecordedPairs, "settle", lambda _record, _existing, _unsure, texts, _places: ({}, {key for key, text in texts.items() if text == "混凝土 C30"}),
    )
    [result] = rewrite_files(batch, [key], converter=None)
    assert result["ok"] and output.read_bytes() == before
    rows = {row["source"]: row for row in load_review(batch)["files"][0]["rows"]}
    assert (rows["混凝土 C30"]["status"], rows["混凝土 C30"]["reason"]) == ("review", PAIR_UNKNOWN_REVIEW)
    assert rows["屋面坡度 5%"]["status"] == "translated"


def test_record_from_before_skipping_existed_keeps_every_translation(tmp_path, monkeypatch):
    """v11.3 及以前不会跳过原图已有译文的文字：记录里没有「跳过」这一项，说明每一处都翻过。"""
    batch, key, output = _run(tmp_path, monkeypatch, "rejected")
    before = output.read_bytes()
    _edit_record(key, lambda manifest: [manifest.pop(name) for name in ("existing_translation_units", "existing_translation_skipped")])
    [result] = rewrite_files(batch, [key], converter=None)
    assert result["ok"] and result["untranslated"] == 0
    assert output.read_bytes() == before


def test_translation_that_cannot_be_placed_stays_listed(tmp_path, monkeypatch):
    batch, key, _output = _run(tmp_path, monkeypatch, "rejected")
    before = {row["source"]: row["translation"] for row in load_review(batch)["files"][0]["rows"]}
    save_edits(batch, key, {"混凝土 C30": "Béton C30"})
    settle = RecordedPairs.settle

    def skip_one(record, existing, unsure, texts, places):
        kept, unknown = settle(record, existing, unsure, texts, places)
        return {**kept, **{item.unit_id: item for item in unsure if item.source == "混凝土 C30"}}, unknown

    previous = []
    with monkeypatch.context() as patch:
        patch.setattr(RecordedPairs, "settle", skip_one)
        for _ in range(2):
            results = rewrite_files(batch, [key], converter=None, keep_previous=lambda *args: previous.append(args))
            assert (results[0]["ok"], results[0]["untranslated"], results[0]["applied"]) == (True, 1, [])
            clear_applied_edits(batch, results)
            rows = {row["source"]: row for row in load_review(batch)["files"][0]["rows"]}
            assert rows.keys() == before.keys()
            assert (rows["混凝土 C30"]["status"], rows["混凝土 C30"]["translation"]) == ("unresolved", "Béton C30")
    assert len(previous) == 1
    _edit_record(key, lambda manifest: manifest.update(existing_translation_units=[]))
    [result] = rewrite_files(batch, [key], converter=None)
    assert result["untranslated"] == 0 and result["applied"] == ["混凝土 C30"]


def _place(place: str, partner: str = "Pannes Z") -> tuple[str, str, ExistingTranslation]:
    return place, "檩条", ExistingTranslation("", "檩条", partner, True)


def test_places_are_found_by_handle_after_renumbering():
    """DWG 重新转换后读到的次序会变，还可能正好和另一处同文的旧编号一样：只认句柄。"""
    record = RecordedPairs(units=(_place("A1#0"),), skipped=("檩条",), sent=frozenset())
    texts = {"5:TEXT:50": "檩条", "6:TEXT:62": "檩条"}
    kept, unknown = record.settle({}, [], texts, {"5:TEXT:50": "B2#0", "6:TEXT:62": "A1#0"})
    assert (list(kept), unknown) == (["6:TEXT:62"], set())
    assert kept["6:TEXT:62"].unit_id == "6:TEXT:62"
    assert record.settle({}, [], texts, {"5:TEXT:50": "B2#0", "6:TEXT:62": "C3#0"}) == ({}, set(texts))


def test_unit_places_use_the_entity_handle():
    rows = [(0, "TEXT"), (5, "a1"), (100, "AcDbEntity"), (1, "檩条"), (0, "TEXT"), (8, "0"), (1, "檩条"), (0, "MTEXT"), (5, "A1"), (1, "檩条")]
    records = [SimpleNamespace(code=code, value=value) for code, value in rows]
    units = [SimpleNamespace(unit_id=name, record_indices=(index,)) for name, index in (("x", 3), ("y", 6), ("z", 9))]
    assert unit_places(records, units) == {"x": "A1#0", "y": "y", "z": "A1#1"}


@pytest.mark.parametrize("verdict", ["rejected", "confirmed"])
def test_reordered_drawing_follows_the_first_decision(tmp_path, monkeypatch, verdict):
    batch, key, _output = _run(tmp_path, monkeypatch, verdict)
    before = json.loads(Path(key).read_text(encoding="utf-8"))
    source = Path(before["source"])
    text = source.read_text(encoding="utf-8")
    head, body = text.split("ENTITIES\n", 1)
    extra = "  0\nTEXT\n  5\nFFF0\n100\nAcDbEntity\n  8\n0\n100\nAcDbText\n 10\n-9000\n 20\n-9000\n 40\n2.5\n  1\n12\n100\nAcDbText\n"
    source.write_text(head + "ENTITIES\n" + extra + body, encoding="utf-8")
    _edit_record(key, lambda manifest: manifest.update(source_sha256=""))
    [result] = rewrite_files(batch, [key], converter=None)
    after = json.loads(Path(key).read_text(encoding="utf-8"))
    assert result["ok"] and result["untranslated"] == 0
    assert after["existing_translation_units"] == before["existing_translation_units"]
    assert [(unit["source"], unit["status"]) for unit in after["units"]] == [(unit["source"], unit["status"]) for unit in before["units"]]


def test_unclear_mark_reaches_the_sentence_it_was_merged_into():
    units = [SimpleNamespace(unit_id=f"{no}:TEXT:{no}", plain_text=text, runs=()) for no, text in ((1, "钢"), (2, "柱"), (3, "梁"), (4, "1. 混凝土"), (5, "等级 C30"))]
    group = SimpleNamespace(unit_ids=("1:TEXT:1", "2:TEXT:2"), text="钢柱")
    clauses = [("1. 混凝土等级 C30", [4, 5])]
    assert texts_with({"2:TEXT:2"}, units, [group], clauses) == {"柱", "钢柱"}
    assert texts_with({"5:TEXT:5"}, units, [group], clauses) == {"等级 C30", "1. 混凝土等级 C30"}
    assert texts_with(set(), units, [group], clauses) == set()
