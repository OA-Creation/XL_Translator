"""原图旁边已有外文的文字，上次翻没翻记在记录里：对照表重新写回时照它来，译文不消失，也不多翻。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from core.formats.cad.cad_layout_units import ExistingTranslation
from core.formats.cad.cad_pair_check import PAIR_UNKNOWN_REVIEW, PairCheckResult, RecordedPairs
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
    assert record.settle({"a": item, "b": twin}, [], {}) == ({}, {"a", "b"})
    assert record.settle({"a": item}, [], {}) == ({"a": item}, set())


def test_unclear_source_is_marked_for_review(tmp_path, monkeypatch):
    batch, key, output = _run(tmp_path, monkeypatch, "rejected")
    before = output.read_bytes()
    monkeypatch.setattr(
        RecordedPairs, "settle", lambda _record, _existing, _unsure, texts: ({}, {key for key, text in texts.items() if text == "混凝土 C30"}),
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

    def skip_one(record, existing, unsure, texts):
        kept, unknown = settle(record, existing, unsure, texts)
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


@pytest.mark.parametrize("verdict", ["rejected", "confirmed"])
def test_renumbered_drawing_follows_the_first_decision(tmp_path, monkeypatch, verdict):
    """DWG 重新转换后，图上各处的编号可能和上次不一样。"""
    batch, key, output = _run(tmp_path, monkeypatch, verdict)
    before, rows = output.read_bytes(), load_review(batch)["files"][0]["rows"]
    skipped = len(json.loads(Path(key).read_text(encoding="utf-8"))["existing_translation_units"])

    def renumber(manifest):
        for unit in manifest["units"] + manifest["existing_translation_units"]:
            unit["unit_id"] = "9" + unit["unit_id"]

    _edit_record(key, renumber)
    [result] = rewrite_files(batch, [key], converter=None)
    assert result["ok"] and result["untranslated"] == 0 and output.read_bytes() == before
    assert load_review(batch)["files"][0]["rows"] == rows
    assert len(json.loads(Path(key).read_text(encoding="utf-8"))["existing_translation_units"]) == skipped


def test_renumbered_places_with_the_same_text():
    """同一句两处、上次只跳过一处：旁边的译文认得出是哪处就照旧，认不出两处都照翻并标需复核。"""
    record = RecordedPairs(units=(("檩条", ExistingTranslation("old", "檩条", "Pannes Z", True)),), skipped=("檩条",), sent=frozenset())
    texts = {"a": "檩条", "b": "檩条"}
    same = ExistingTranslation("a", "檩条", "Pannes Z", False)
    other = ExistingTranslation("b", "檩条", "Voir détail", False)
    assert record.settle({}, [same, other], texts) == ({"a": ExistingTranslation("a", "檩条", "Pannes Z", True)}, set())
    twin = ExistingTranslation("b", "檩条", "Pannes Z", False)
    assert record.settle({}, [same, twin], texts) == ({}, {"a", "b"})
