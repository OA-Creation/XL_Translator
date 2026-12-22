"""整条是尺寸公式的文字原样保留、不送翻译；像公式的词和拿不准的照旧翻译。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import core.formats.cad.cad_translation as ct
import core.process_artifacts as process_artifacts
from core.formats.cad.cad_bilingual_v3 import V3NoteBlockContext
from core.formats.cad.cad_dimension_formula import is_dimension_formula
from tests.test_cad_block_texts import _insert, _text
from core.formats.cad.cad_review import load_review, rewrite_files, save_edits
from tests.test_cad_new_features import _drawing, _text as _new_text
from tests.test_cad_review import _run_task, _texts
from tests.test_cad_layout_core import _table_with_blocks_dxf, bench, layout_on  # noqa: F401

FORMULAS = [
    "260x10=2600", "260×10=2600", "260 X 10 = 2600", "13*300=3900", "300x300", "3100X2100mm", "600×600×15",
    "B/2", "L/3", "2B/3", "H/2", "b×h=200x400", "L=1500", "h=120", "H=2,80 m", "e=15 mm", "L=2x(100+50)",
    "15cm", "2.5 m", "10-20mm", "50+100 mm", "R25", "R=25", "L1=1500", "DN100", "260x10=2600\nB/2", "２６０×１０＝２６００",
]
WORDS = [
    "2号楼/B座", "A/C", "B/C", "R+1", "R+2", "B-1", "N+1", "A-101", "B1", "L1", "R1", "KZ1", "C30", "HA12", "M10x50",
    "1/B", "24h/24", "2h", "7j/7", "W/C", "H/F", "B/2 楼", "300x300 洞口", "ép. 15 mm", "RDC", "AI", "B=H", "xx", "x",
    "Lot 2", "R+1=3.50", "R+1 = 3,20", "R+1/2", "B1/2", "B-1/2", "S=12", "2x HA12", "L=1500 通长", "B/2)", "(B/2", "=2600", "260x", "()", "", "mm", "5 M", "a", "1 à 2",
]


@pytest.mark.parametrize("text", FORMULAS)
def test_formulas_are_kept(text):
    assert is_dimension_formula(text)


@pytest.mark.parametrize("text", WORDS)
def test_words_and_doubtful_texts_are_still_translated(text):
    assert not is_dimension_formula(text)


def _run(tmp_path, monkeypatch, texts, mode="source_first"):
    entities = tuple(
        pair for n, text in enumerate(texts)
        for pair in _text(f"4{n:02X}", 3000.0 + 5000.0 * (n % 2), 1000.0 + 1500.0 * n, 300.0, text)
    ) + _insert("NONE", "4FF", 0.0, 0.0)
    src, out = tmp_path / "src.dxf", tmp_path / "out.dxf"
    src.write_text(_table_with_blocks_dxf((), entities), encoding="utf-8")
    sent: list[str] = []
    real = bench.fake_translation

    def spy(text, *args):
        sent.append(text)
        return real(text, *args)

    monkeypatch.setattr(bench, "fake_translation", spy)
    bench.translate_with_fake_model(src, out, source_lang="fr", target_lang="zh", display_mode=mode)
    return sent, bench.load_drawing(out).texts


def test_formula_is_neither_sent_nor_doubled_and_neighbours_still_are(tmp_path, layout_on, monkeypatch):  # noqa: F811
    sent, after = _run(tmp_path, monkeypatch, ["B/2", "LOCAL TECHNIQUE", "260x10=2600", "A/C"])
    assert not {"260x10=2600", "B/2"} & set(sent)
    assert {"LOCAL TECHNIQUE", "A/C"} <= set(sent)
    assert [t.text for t in after].count("260x10=2600") == 1
    assert [t.text for t in after].count("B/2") == 1


def test_drawing_with_only_formulas_does_not_fail(tmp_path, layout_on, monkeypatch):  # noqa: F811
    sent, after = _run(tmp_path, monkeypatch, ["B/2"])
    assert "B/2" not in sent
    assert [t.text for t in after].count("B/2") == 1


def test_formula_stays_when_a_note_block_or_the_glossary_needs_it():
    records = ct._parse_dxf("0\nTEXT\n1\nB/2\n0\nEOF\n")
    unit = ct.CadTextUnit("t1", "TEXT", (1,), "B/2", "B/2")
    merged = ct.CadTextUnit(f"{ct._MERGED_PREFIX}1", "TEXT", (1,), "B/2", "B/2")
    plain = V3NoteBlockContext()
    note = V3NoteBlockContext(blocks=[SimpleNamespace(entity_ids=[7])], entity_no_to_head_id={7: id(records[0])})
    assert ct._standalone_formulas([unit, merged], records, plain, set()) == {"t1"}
    assert ct._standalone_formulas([unit], records, note, set()) == set()
    assert ct._standalone_formulas([unit], records, plain, {"B/2"}) == set()


@pytest.mark.parametrize("mode", ["translation", "translation_first", "layered"])
def test_every_output_keeps_the_formula_once_and_reports_nothing(tmp_path, layout_on, monkeypatch, mode):  # noqa: F811
    formulas = ["e=15 mm", "50+100 mm", "b×h=200x400"]
    sent, after = _run(tmp_path, monkeypatch, ["LOCAL TECHNIQUE", *formulas], mode=mode)
    assert not set(formulas) & set(sent)
    shown = [t.text.replace("%%215", "×") for t in after]
    assert [shown.count(text) for text in formulas] == [1, 1, 1]
    report = json.loads((tmp_path / "out.dxf.report.json").read_text(encoding="utf-8"))
    assert report["stats"]["residual_foreign_text_count"] == 0
    assert report["stats"]["kept_formulas"] == 3


def test_edit_of_a_formula_listed_in_an_old_task_is_written(tmp_path, monkeypatch):
    """升级前的对照表里有公式那一行：改了照样写进图纸，重新写回别的行也不丢它的译文。"""
    monkeypatch.setattr(ct, "is_dimension_formula", lambda _text: False)
    drawing = _drawing(*_new_text("20", "LOCAL TECHNIQUE"), *_new_text("21", "B/2", y=10))
    batch = _run_task(
        tmp_path, monkeypatch, drawing=drawing,
        options=ct.CadPipelineOptions(target_lang="zh", translation_font="original"),
        translator=lambda texts, _glossary, **_: {t: {"B/2": "B 的 1/2", "LOCAL TECHNIQUE": "机房"}[t] for t in texts},
    )
    monkeypatch.undo()
    monkeypatch.setattr(process_artifacts, "APP_DATA_DIR", tmp_path / "app-data")
    [file] = load_review(batch)["files"]
    output = tmp_path / "results" / file["output_name"]
    for edits, expected in (({"LOCAL TECHNIQUE": "设备机房"}, "B 的 1/2"), ({"B/2": "B 除以 2"}, "B 除以 2")):
        save_edits(batch, file["key"], edits)
        [result] = rewrite_files(batch, [file["key"]], converter=None)
        assert result["ok"], result
        assert expected in _texts(output)
