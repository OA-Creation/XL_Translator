"""CAD 排版体检脚本（agent/testing/cad_layout_bench.py）自己的测试：指标算得对，样图能跑通。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("cad_layout_bench", ROOT / "agent" / "testing" / "cad_layout_bench.py")
assert _SPEC is not None and _SPEC.loader is not None
bench = importlib.util.module_from_spec(_SPEC)
sys.modules["cad_layout_bench"] = bench
_SPEC.loader.exec_module(bench)


def _item(handle: str, text: str, left: float, bottom: float, width: float, height: float = 1.0,
          lines: int = 1) -> bench.TextItem:
    return bench.TextItem(handle=handle, etype="TEXT", layer="0", text=text, height=height, line_count=lines,
                          box=(left, bottom, left + width, bottom + height * lines))


def _cell(x0: float, y0: float, x1: float, y1: float) -> tuple[list, list]:
    return [(y0, x0, x1), (y1, x0, x1)], [(x0, y0, y1), (x1, y0, y1)]


def test_measure_counts_overlap_out_of_cell_wide_lines_and_distance():
    hs, vs = _cell(0, 0, 10, 4)
    source = bench.Drawing(texts=[_item("A", "办公室", 1, 2, 2.4), _item("B", "配电间", 6, 2, 2.4)],
                           horizontals=hs, verticals=vs)
    output = bench.Drawing(texts=[
        *source.texts,
        _item("T1", "Bureau des employés", 1, 0.5, 9.0),  # 在格内，但比原文宽 2 倍多
        _item("T2", "Local électrique", 5.5, 2.2, 6.0),  # 压到配电间、出格
    ], horizontals=hs, verticals=vs)
    metrics = bench.measure("cell", source, output, source_lang="zh", target_lang="fr",
                            translations={"办公室": "Bureau des employés", "配电间": "Local électrique"}).summary()
    assert metrics["translation_entities"] == 2
    assert metrics["overlap_rate"] == 0.5
    assert metrics["in_container"] == 2
    assert metrics["out_of_container_rate"] == 0.5
    assert metrics["wide_single_line_20"] == 1.0
    assert metrics["unplaced"] == 0
    assert metrics["gap_max_h"] == 0.5


def test_measure_counts_duplicates_fragments_and_legacy_gbk():
    garbled = "独立基础设计说明".encode("gbk").decode("cp1252", errors="replace")
    source = bench.Drawing(texts=[
        _item("A", "壁柱", 0, 10, 2.0),
        _item("F", "Poteau mural", 0, 8.4, 4.0, height=0.83),  # 设计院已写好的译文
        _item("B", "染整车间", 0, 4, 3.0),
        _item("C", "(130人)", 3.3, 4, 2.5),  # 同一行紧跟着：一句话
        _item("G", garbled, 0, 0, 6.0),
    ], horizontals=[], verticals=[])
    translations = {"壁柱": "Pilastre", "染整车间": "Atelier de teinture", "(130人)": "(130 personnes)"}
    output = bench.Drawing(texts=[
        *source.texts,
        _item("T1", "Pilastre", 0, 9.2, 2.5),
        _item("T2", "Atelier de teinture", 0, 2.5, 5.0),
        _item("T3", "(130 personnes)", 5.5, 2.5, 4.0),
    ], horizontals=[], verticals=[])
    metrics = bench.measure("dup", source, output, source_lang="zh", target_lang="fr",
                            translations=translations).summary()
    assert metrics["duplicate_existing"] == 1
    assert metrics["fragment_groups"] == 1
    assert metrics["fragment_texts"] == 2
    assert metrics["legacy_gbk_untranslated"] == 1
    assert metrics["examples"]["legacy_gbk"] == ["独立基础设计说明"]


def test_legacy_gbk_and_wordy_leave_normal_text_alone():
    assert bench.legacy_gbk("基础".encode("gbk").decode("cp1252")) == "基础"
    assert bench.legacy_gbk("Détail du nœud poutre-poteau") is None
    assert bench.legacy_gbk("Plan RDC") is None
    assert bench._wordy("Poteau mural", "fr")
    assert not bench._wordy("MF/ABC4", "fr")
    assert not bench._wordy("12.5m²", "fr")
    assert bench._wordy("一、设计依据", "zh")


def test_fake_translation_keeps_codes_and_is_unique():
    used: set[str] = set()
    first = bench.fake_translation("栏杆做法详见22J403-1", "fr", used)
    second = bench.fake_translation("栏杆做法详见22J403-1 ", "fr", used)
    assert "22J403-1" in first
    assert first != second
    assert bench.fake_translation("SG24A65", "fr", used) == "SG24A65"
    assert bench._CJK.search(bench.fake_translation("Bases de conception", "zh", used))


def test_bench_runs_on_a_synthetic_sample(tmp_path):
    results = bench.run_samples(tmp_path, [("tests/fixtures/cad/layout_bench/dense_rooms.dxf", "zh", "fr")])
    assert len(results) == 1
    result = results[0]
    assert result["translation_entities"] >= 12
    assert result["unplaced"] == 0
    assert (tmp_path / "metrics.json").exists()
    assert "dense_rooms" in (tmp_path / "metrics.md").read_text(encoding="utf-8")


def test_run_takes_given_drawings_only(tmp_path, capsys):
    """Mac 复测真图时用：``run --drawing 图``只跑给的图，不跑合成样图；DWG 没给转换工具就停下说明。"""
    drawing = ROOT / "tests" / "fixtures" / "cad" / "layout_bench" / "dense_rooms.dxf"
    assert bench.main(["run", "--drawing", str(drawing), "--out", str(tmp_path / "out")]) == 0
    names = [item["name"] for item in __import__("json").loads((tmp_path / "out" / "metrics.json").read_text("utf-8"))]
    assert names == ["dense_rooms"]
    capsys.readouterr()
    dwg = tmp_path / "a.dwg"
    dwg.write_bytes(b"AC1032")
    try:
        bench.main(["run", "--drawing", str(dwg), "--out", str(tmp_path / "dwg")])
    except SystemExit as exc:
        assert "--converter" in str(exc)
    else:
        raise AssertionError("DWG 没给转换工具应停下")


def test_drawing_can_carry_its_own_direction():
    """真图方向不同（BAT 6 是法文原图）：``图::fr>zh`` 给这张单独指定，不写的用默认方向。"""
    path, src, tgt = bench._parse_drawing("~/a/BAT 6.dwg::fr>zh", "zh", "fr")
    assert path.endswith("BAT 6.dwg") and (src, tgt) == ("fr", "zh")
    path, src, tgt = bench._parse_drawing("/x/4#图.dwg", "zh", "fr")
    assert path.endswith("4#图.dwg") and (src, tgt) == ("zh", "fr")


def test_run_writes_diagnosis_with_breakdowns(tmp_path):
    """查原因用：metrics.json 带压字细分、请复核按原因、已有译文跳过数；另写 diagnose.md。"""
    results = bench.run_samples(tmp_path, [("tests/fixtures/cad/layout_bench/existing_bilingual.dxf", "zh", "fr")])
    result = results[0]
    for key in ("overlap_kinds", "overlap_flagged", "duplicate_matching", "overflow_reasons", "existing_translation"):
        assert key in result
    overlaps = round(result["overlap_rate"] * result["translation_entities"])
    assert sum(result["overlap_kinds"].values()) == overlaps
    assert result["duplicate_matching"] <= result["duplicate_existing"]
    text = (tmp_path / "diagnose.md").read_text(encoding="utf-8")
    assert "existing_bilingual" in text and "重复翻译" in text


def test_overlap_kinds_name_what_was_hit():
    """压字分成压自己的原文、压别的原文、压原图已有的目标语言字、压别的新译文。"""
    def item(handle, text, box, h=1.0):
        return bench.TextItem(handle, "TEXT", "0", text, h, 1, box)

    source = bench.Drawing(texts=[
        item("A", "楼梯间", (0, 0, 3, 1)),
        item("B", "Escalier principal", (10, 0, 20, 1)),
        item("C", "配电间", (30, 0, 33, 1)),
    ], horizontals=[], verticals=[])
    output = bench.Drawing(texts=[
        *source.texts,
        item("N1", "Cage escalier", (0, 0.5, 6, 1.5)),  # 压自己的原文
        item("N2", "Local electrique", (12, 0.2, 22, 1.2)),  # 压原图已有的法文
    ], horizontals=[], verticals=[])
    metrics = bench.measure("t", source, output, source_lang="zh", target_lang="fr",
                            translations={"楼梯间": "Cage escalier", "配电间": "Local electrique"},
                            flagged=["Local electrique"])
    assert metrics.overlap_kinds == {"own_source": 1, "existing_target": 1}
    assert metrics.overlap_flagged == 1
