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


def test_fake_translation_zh_to_fr_terminates_for_many_short_words():
    """zh>fr：100 个互异中文短词超过 _FR_WORDS 词表（49 词）时撞重递增长度，快速返回且互不相同，
    且 attempt < 50 保持原有单次计算结果不变。"""
    import hashlib
    import time

    # 校验 attempt < 50 保持旧口径：挡住 attempt 0..48 后，attempt == 49 仍按原长度取单词；
    # 再挡住 attempt 49 后进入 attempt >= 50，长度递增为多词。
    probe = "柱"
    digest = int(hashlib.sha256(probe.encode("utf-8")).hexdigest(), 16)
    first_49 = {
        bench._FR_WORDS[((digest + attempt * 7919) // 3) % len(bench._FR_WORDS)].capitalize()
        for attempt in range(49)
    }
    expected_49 = bench._FR_WORDS[((digest + 49 * 7919) // 3) % len(bench._FR_WORDS)].capitalize()
    assert expected_49 not in first_49
    assert bench.fake_translation(probe, "fr", set(first_49)) == expected_49
    at_50 = bench.fake_translation(probe, "fr", first_49 | {expected_49})
    assert " " in at_50

    short_words = [chr(0x4E00 + i) for i in range(60)] + [
        f"{chr(0x4E00 + i)}{chr(0x4E01 + i)}" for i in range(40)
    ]
    assert len(short_words) == 100
    assert len(set(short_words)) == 100

    used: set[str] = set()
    start = time.monotonic()
    results = [bench.fake_translation(word, "fr", used) for word in short_words]
    elapsed = time.monotonic() - start

    assert elapsed < 5.0
    assert len(results) == 100
    assert len(set(results)) == 100
    assert all(not bench._CJK.search(val) and val[0].isupper() for val in results)
    assert any(" " in val for val in results)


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


def test_measure_reports_gap_median_in_summary_and_markdown():
    """报告同时给平均距离和中位距离，个别远偏移不会盖住常态距离。"""
    source = bench.Drawing(texts=[
        _item("A", "楼梯间", 0, 0, 3.0),
        _item("B", "配电间", 20, 0, 3.0),
        _item("C", "储藏室", 40, 0, 3.0),
    ], horizontals=[], verticals=[])
    output = bench.Drawing(texts=[
        *source.texts,
        _item("T1", "Escalier", 0, -1.5, 4.0),       # gap = 0.5h
        _item("T2", "Local", 20, -1.5, 3.0),         # gap = 0.5h
        _item("T3", "Reserve", 40, -101.0, 4.0),     # gap = 100.0h（极端值）
    ], horizontals=[], verticals=[])
    summary = bench.measure(
        "med", source, output, source_lang="zh", target_lang="fr",
        translations={"楼梯间": "Escalier", "配电间": "Local", "储藏室": "Reserve"},
    ).summary()
    assert summary["gap_median_h"] == 0.5
    assert summary["gap_mean_h"] == 33.67
    md = bench.render_markdown([summary])
    assert "中位距离(字高)" in md
    assert "| 33.67 | 0.5 |" in md


def test_block_translation_prefers_same_insert_prefix():
    """块内译文优先配同一 INSERT 前缀的原文（含精确、合并子串和无对照表模式）。"""
    # INS1 译文故意放在离 INS2 原文更近的位置，验证仍优先配 INS1 里的原文。
    source = bench.Drawing(texts=[
        _item("INS1/S1", "消防水泵房", 0, 0, 5.0),
        _item("INS2/S1", "消防水泵房", 10, 0, 5.0),
        _item("INS1/P1", "给水", 0, 10, 2.0),
        _item("INS1/P2", "系统", 2.5, 10, 2.0),
        _item("INS2/P1", "给水", 10, 10, 2.0),
        _item("INS2/P2", "系统", 12.5, 10, 2.0),
    ], horizontals=[], verticals=[])
    output = bench.Drawing(texts=[
        *source.texts,
        _item("INS1/T1", "Pompe incendie", 8, 0, 4.0),    # 距 INS1/S1=3h，距 INS2/S1=0
        _item("INS1/T2", "Reseau eau", 8, 10, 4.0),       # 距 INS1/P2=3.5h，距 INS2/P1=0
    ], horizontals=[], verticals=[])
    # 1) 带对照表模式（精确 + 合并子串）
    m_map = bench.measure(
        "blk_map", source, output, source_lang="zh", target_lang="fr",
        translations={"消防水泵房": "Pompe incendie", "给水系统": "Reseau eau"},
    ).summary()
    assert m_map["gap_median_h"] == 3.25
    assert m_map["gap_max_h"] == 3.5
    # 2) 真图 CLI 模式（translations=None）
    m_cli = bench.measure("blk_cli", source, output, source_lang="zh", target_lang="fr").summary()
    assert m_cli["gap_median_h"] == 3.25
    assert m_cli["gap_max_h"] == 3.5


def test_is_translation_rejects_cross_seam_overlap():
    """相邻两段译文已占满整条文字时，跨接缝撞上的短译文不算匹配（BAT 6 最大字高比 112.5 回归）。"""
    source = bench.Drawing(texts=[
        _item("E1", "Structure principale", 1000, 1000, 1500, height=180.0),
        _item("E2", "Detail coupe", 1000, 800, 900, height=180.0),
        _item("P1", "Note cartouche", 0, 0, 15, height=1.6),  # 图纸空间小字，远在别处
    ], horizontals=[], verticals=[])
    # 两条正常译文拼在一起："甲乙丙丁戊己庚辛壬癸" + "子丑寅"；P1 的短译文 "癸子" 刚好跨在 (9, 11) 接缝上。
    output = bench.Drawing(texts=[
        *source.texts,
        _item("T1", "甲乙丙丁戊己庚辛壬癸子丑寅", 1000, 600, 1500, height=180.0),
    ], horizontals=[], verticals=[])
    summary = bench.measure(
        "seam", source, output, source_lang="fr", target_lang="zh",
        translations={
            "Structure principale": "甲乙丙丁戊己庚辛壬癸",
            "Detail coupe": "子丑寅",
            "Note cartouche": "癸子",
        },
    ).summary()
    assert summary["height_ratio_max"] == 1.0
    assert summary["unplaced"] == 1


def test_line_index_and_box_grid_match_naive_behavior():
    """分桶格线索引、容器缓存失效与 2D 网格查询/最近邻结果和朴素扫描一致。"""
    hs = [(0.0, 0.0, 10.0), (4.0, 0.0, 10.0), (4.0, -500.0, 500.0)]  # 含跨多桶长线
    vs = [(0.0, 0.0, 4.0), (5.0, 0.0, 4.0), (10.0, 0.0, 4.0)]
    drawing = bench.Drawing(texts=[], horizontals=list(hs), verticals=list(vs))
    a = _item("A", "甲", 1.0, 1.0, 2.0)
    b = _item("B", "乙", 6.0, 1.0, 2.0)
    assert bench.container(drawing, a) == (0.0, 0.0, 5.0, 4.0)
    assert bench.container(drawing, b) == (5.0, 0.0, 10.0, 4.0)
    assert bench._vertical_line_between(drawing, a, b)
    # 去掉中间竖线后缓存应失效并重算
    drawing.verticals.pop(1)
    assert bench.container(drawing, a) == (0.0, 0.0, 10.0, 4.0)
    assert not bench._vertical_line_between(drawing, a, b)

    items = [
        _item("0", "a", 0.0, 0.0, 2.0),
        _item("1", "b", 100.0, 100.0, 2.0),
        _item("2", "c", 1.0, 0.5, 2.0),
        _item("3", "huge", -1000.0, -1000.0, 2000.0, height=1.0),
    ]
    grid = bench._BoxGrid(items)
    assert grid.query((0.5, 0.0, 1.5, 1.0)) == [0, 2, 3]
    assert grid.nearest((99.0, 100.0, 99.5, 101.0)) == items[1]


def test_fragments_y_sorted_handles_height_tolerance():
    """拆片按 y 排序邻近扫描时，字高相差 19% 且 y 差接近 0.3*max(ha,hb) 仍能检出。"""
    # a 较矮（1.0）、y 更低；b 较高（1.2），y 差 0.35（> 0.3*1.0，但 <= 0.3*1.2 = 0.36）
    source = bench.Drawing(texts=[
        _item("B", "车间", 3.2, 0.35, 2.0, height=1.2),
        _item("A", "染整", 0.0, 0.0, 2.5, height=1.0),
    ], horizontals=[], verticals=[])
    output = bench.Drawing(texts=[
        *source.texts,
        _item("T1", "Atelier", 3.2, -1.5, 3.0, height=1.0),
        _item("T2", "Teinture", 0.0, -1.5, 3.0, height=1.0),
    ], horizontals=[], verticals=[])
    summary = bench.measure(
        "frag", source, output, source_lang="zh", target_lang="fr",
        translations={"车间": "Atelier", "染整": "Teinture"},
    ).summary()
    assert summary["fragment_groups"] == 1
    assert summary["fragment_texts"] == 2


def _dxf(*pairs: tuple[int, object]) -> str:
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def test_load_drawing_tracks_dimension_mleader_paperspace_and_unreferenced_blocks(tmp_path):
    """DIMENSION、MULTILEADER、非活动 *Paper_Space* 与未引用块内已落位译文不误报 unplaced，且不污染模型空间压字。"""
    src_dxf = _dxf(
        (0, "SECTION"), (2, "BLOCKS"),
        (0, "BLOCK"), (2, "*Paper_Space1"), (10, 0), (20, 0),
        (0, "TEXT"), (5, "P1"), (8, "0"), (10, 0), (20, 0), (40, 2.0), (1, "图框标题"),
        (0, "ENDBLK"),
        (0, "BLOCK"), (2, "UNUSED_BLK"), (10, 0), (20, 0),
        (0, "TEXT"), (5, "U1"), (8, "0"), (10, 0), (20, 0), (40, 2.0), (1, "备用设备"),
        (0, "ENDBLK"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "TEXT"), (5, "M1"), (8, "0"), (10, 0), (20, 0), (40, 2.0), (1, "柱"),
        (0, "DIMENSION"), (5, "D1"), (8, "0"), (1, "门洞宽"),
        (0, "MULTILEADER"), (5, "L1"), (8, "0"), (304, "排污明沟"),
        (0, "ENDSEC"), (0, "EOF"),
    )
    out_dxf = _dxf(
        (0, "SECTION"), (2, "BLOCKS"),
        (0, "BLOCK"), (2, "*Paper_Space1"), (10, 0), (20, 0),
        (0, "TEXT"), (5, "P1"), (8, "0"), (10, 0), (20, 0), (40, 2.0), (1, "图框标题"),
        (0, "MTEXT"), (5, "P2"), (8, "0"), (10, 0), (20, 0), (40, 2.0), (1, "Titre cartouche"),
        (0, "ENDBLK"),
        (0, "BLOCK"), (2, "UNUSED_BLK"), (10, 0), (20, 0),
        (0, "TEXT"), (5, "U1"), (8, "0"), (10, 0), (20, 0), (40, 2.0), (1, "备用设备"),
        (0, "MTEXT"), (5, "U2"), (8, "0"), (10, 0), (20, 0), (40, 2.0), (1, "Equipement secours"),
        (0, "ENDBLK"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "TEXT"), (5, "M1"), (8, "0"), (10, 0), (20, 0), (40, 2.0), (1, "柱"),
        (0, "MTEXT"), (5, "M2"), (8, "0"), (10, 0), (20, -4), (40, 1.6), (1, "Poteau"),
        (0, "DIMENSION"), (5, "D1"), (8, "0"), (1, "门洞宽\\PLargeur baie"),
        (0, "MULTILEADER"), (5, "L1"), (8, "0"), (304, "排污明沟\\PCaniveau"),
        (0, "ENDSEC"), (0, "EOF"),
    )
    src_path, out_path = tmp_path / "s.dxf", tmp_path / "o.dxf"
    src_path.write_text(src_dxf, encoding="utf-8")
    out_path.write_text(out_dxf, encoding="utf-8")
    translations = {
        "柱": "Poteau",
        "门洞宽": "Largeur baie",
        "排污明沟": "Caniveau",
        "图框标题": "Titre cartouche",
        "备用设备": "Equipement secours",
        "真正漏掉的词": "Texte manquant",
    }
    summary = bench.measure(
        "extra", bench.load_drawing(src_path), bench.load_drawing(out_path),
        source_lang="zh", target_lang="fr", translations=translations,
    ).summary()
    assert summary["unplaced"] == 1
    assert summary["translation_entities"] == 1
    assert summary["overlap_rate"] == 0.0


def test_merged_source_prefers_height_compatible_fragment_without_hiding_giant_text():
    """合并原文配对时不被更近的小号无关字抢配导致 3.2x 字高比假象，但真正放大字号仍照常检出。"""
    source = bench.Drawing(texts=[
        _item("BIG1", "面积", 0.0, 1000.0, 840.0, height=700.0),
        _item("BIG2", ":100m", 1120.0, 1000.0, 3000.0, height=700.0),
        _item("TINY", "面积", 0.0, 1000.0 - 460.0 - 175.0, 210.0, height=175.0),
    ], horizontals=[], verticals=[])
    output = bench.Drawing(texts=[
        *source.texts,
        # 位于 BIG1 下方 490（0.7h），但离 TINY 仅 460；应配给 BIG1+BIG2（字高比 0.80），而非 TINY（3.20）。
        _item("TR", "Surface 100m", 0.0, 1000.0 - 490.0 - 560.0, 5000.0, height=560.0),
    ], horizontals=[], verticals=[])
    summary = bench.measure(
        "merge_h", source, output, source_lang="zh", target_lang="fr",
        translations={"面积:100m": "Surface 100m"},
    ).summary()
    assert summary["height_ratio_max"] == 0.8

    # 若附近只有小号原文而译文真的放大 3.2 倍，仍应检出。
    only_tiny_src = bench.Drawing(texts=[_item("TINY", "面积", 0.0, 500.0, 210.0, height=175.0)], horizontals=[], verticals=[])
    only_tiny_out = bench.Drawing(texts=[
        *only_tiny_src.texts,
        _item("TR", "Surface 100m", 0.0, -100.0, 5000.0, height=560.0),
    ], horizontals=[], verticals=[])
    giant = bench.measure(
        "giant", only_tiny_src, only_tiny_out, source_lang="zh", target_lang="fr",
        translations={"面积:100m": "Surface 100m"},
    ).summary()
    assert giant["height_ratio_max"] == 3.2


def test_legacy_gbk_matches_control_shell_translation_key():
    """老编码中文含 %%133 等控制码时，clean_text 剥壳后仍能与翻译键对上，不误报老编码漏译。"""
    garbled = "外侧配筋".encode("gbk").decode("cp1252") + "x10@300"
    source = bench.Drawing(texts=[_item("G1", garbled, 0.0, 0.0, 6.0)], horizontals=[], verticals=[])
    output = bench.Drawing(texts=[
        *source.texts,
        _item("T1", "Ferraillage 13310 300", 0.0, -2.0, 10.0),
    ], horizontals=[], verticals=[])
    summary = bench.measure(
        "gbk_ctrl", source, output, source_lang="zh", target_lang="fr",
        translations={"外侧配筋%%13310@300": "Ferraillage 13310 300"},
    ).summary()
    assert summary["legacy_gbk_untranslated"] == 0


def test_load_drawing_reads_inline_mtext_height_with_layout_core_on(tmp_path, monkeypatch):
    """新排版核心开启时，load_drawing 与产品一致按 use_column_extents=True 读取 MTEXT 内联 \\H 字高。"""
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_CORE", "1")
    dxf = _dxf(
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "MTEXT"), (5, "M1"), (8, "0"), (10, 0), (20, 100), (40, 300.0), (41, 20000.0), (71, 1),
        (1, "{\\H0.5x;Note technique}"),
        (0, "ENDSEC"), (0, "EOF"),
    )
    path = tmp_path / "inline_h.dxf"
    path.write_text(dxf, encoding="utf-8")
    drawing = bench.load_drawing(path)
    assert len(drawing.texts) == 1
    assert abs(drawing.texts[0].height - 150.0) < 1e-6
