"""原图旁边已有外文的文字，上次翻没翻记在记录里：对照表重新写回时照它来，译文不消失，也不多翻。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from core.formats.cad.cad_layout_units import ExistingTranslation
from core.formats.cad.cad_pair_check import PAIR_UNKNOWN_REVIEW, PairCheckResult, RecordedPairs
from core.formats.cad.cad_review import load_review, rewrite_files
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


@pytest.mark.parametrize("old_record", [False, True])
@pytest.mark.parametrize("verdict", ["rejected", "confirmed"])
def test_rewrite_follows_the_first_decision(tmp_path, monkeypatch, verdict, old_record):
    batch, key, output = _run(tmp_path, monkeypatch, verdict)
    before = output.read_bytes()
    rows = load_review(batch)["files"][0]["rows"]
    assert bool(rows) == (verdict == "rejected")
    if old_record:
        _edit_record(key, lambda manifest: manifest.pop("existing_translation_units"))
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
    assert record.settle({"a": item, "b": twin}, [], {}) == ({}, {"檩条"})
    assert record.settle({"a": item}, [], {}) == ({"a": item}, set())


def test_unclear_source_is_marked_for_review(tmp_path, monkeypatch):
    batch, key, output = _run(tmp_path, monkeypatch, "rejected")
    before = output.read_bytes()
    monkeypatch.setattr(RecordedPairs, "settle", lambda *_args: ({}, {"混凝土 C30"}))
    [result] = rewrite_files(batch, [key], converter=None)
    assert result["ok"] and output.read_bytes() == before
    rows = {row["source"]: row for row in load_review(batch)["files"][0]["rows"]}
    assert (rows["混凝土 C30"]["status"], rows["混凝土 C30"]["reason"]) == ("review", PAIR_UNKNOWN_REVIEW)
    assert rows["屋面坡度 5%"]["status"] == "translated"


def test_record_without_any_decision_uses_the_rules():
    assert RecordedPairs.from_manifest({"units": []}) is None
