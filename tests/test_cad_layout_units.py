"""CAD 排版第 2 步（开关 cad_layout_units、cad_target_language_check）：翻译单元和译文语言。

- 老编码中文（GBK 字节被当西文存的乱码）还原成中文翻，原文不动；
- 原图已有目标语言对照的不再翻（上下一对一的直接跳过，整段对照的跳过并列复核）；
- 同一行左右拆开写的合成一个翻译单元，隔着引线肩线的不合；
- 译文明显不是目标语言的重译一次（R6.10）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

import core.formats.cad.cad_translation as ct
from core.formats.cad.cad_layout_units import find_existing_translations, restore_legacy_text
from core.formats.cad.cad_writeback import restore_previous_run
from core.target_language_check import wrong_target_language
from core.formats.cad.cad_text_merge import find_layout_merges
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "tests" / "fixtures" / "cad" / "layout_bench"
_SPEC = importlib.util.spec_from_file_location("cad_layout_bench_units", ROOT / "agent" / "testing" / "cad_layout_bench.py")
assert _SPEC is not None and _SPEC.loader is not None
bench = importlib.util.module_from_spec(_SPEC)
sys.modules["cad_layout_bench_units"] = bench
_SPEC.loader.exec_module(bench)


def _garble(text: str) -> str:
    out = []
    for byte in text.encode("gbk"):
        try:
            out.append(bytes([byte]).decode("cp1252"))
        except UnicodeDecodeError:
            out.append(chr(byte))
    return "".join(out)


def _write_texts(path: Path, *texts: tuple[str, float, float, float]) -> Path:
    """最小的 DXF：只有几段单行文字（文字、字高、x、y）。"""
    pairs: list[tuple[int, object]] = [(0, "SECTION"), (2, "ENTITIES")]
    for number, (text, height, x, y) in enumerate(texts, 1):
        pairs += [(0, "TEXT"), (5, f"A{number}"), (8, "0"), (10, x), (20, y), (30, 0), (40, height), (1, text)]
    pairs += [(0, "ENDSEC"), (0, "EOF")]
    path.write_text("".join(f"{code}\n{value}\n" for code, value in pairs), encoding="utf-8")
    return path


def _entity_texts(path: Path, kinds: tuple[str, ...]) -> set[str]:
    records = ct._parse_dxf(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    kind = ""
    for record in records:
        if record.code == 0:
            kind = str(record.value).strip().upper()
        elif record.code == 1 and kind in kinds:
            found.add(str(record.value))
    return found


def _units(path: Path):
    records = ct._parse_dxf(path.read_text(encoding="utf-8"))
    units = ct.extract_cad_text_units(records, include_block_text=True, locked_blocks=(), locked_layers=())
    return records, units


@pytest.fixture
def switches_on(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "1")
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_TARGET_LANGUAGE_CHECK", "1")


# ── 老编码中文 ──────────────────────────────────────────────────────────────


def test_restore_legacy_text_recovers_gbk_read_as_cp1252():
    for line in ("独立基础设计说明", "3. 基础钢筋保护层厚度为40。", "2. 基础垫层采用C15素混凝土，厚100。"):
        assert restore_legacy_text(_garble(line)) == line


def test_restore_legacy_text_leaves_normal_text_alone():
    for text in ("Détail du nœud poutre-poteau", "Façade Est", "基础平面图", "Plan RDC ±0.000", "Ø12@200", ""):
        assert restore_legacy_text(text) is None


# ── 译文语言 ────────────────────────────────────────────────────────────────


def test_wrong_target_language():
    assert wrong_target_language("给排水设计说明", "Water supply and drainage design notes", "fr")
    assert not wrong_target_language("给排水设计说明", "Notes de conception d'alimentation en eau", "fr")
    assert not wrong_target_language("配电箱", "AL1", "fr")  # 代号、型号不判
    assert wrong_target_language("Notes de conception", "Design notes for the project", "zh")
    assert not wrong_target_language("Notes de conception", "设计说明", "zh")


# ── 原图已有译文 ────────────────────────────────────────────────────────────


def test_find_existing_translations_on_bench_sample():
    records, units = _units(BENCH / "existing_bilingual.dxf")
    candidates = [unit for unit in units if any("\u4e00" <= ch <= "\u9fff" for ch in unit.plain_text)]
    found = find_existing_translations(
        records, units, candidates, plain_text=ct._plain_text, source_lang="zh", target_lang="fr",
    )
    pairs = {item.source: item.partner for item in found.values()}
    assert pairs == {
        "壁柱": "Poteau mural",
        "C型檩条": "Lisse type C",
        "梁柱节点详图": "Détail du nœud poutre-poteau",
        "构件名称": "Élément",
        "截面": "Section",
    }
    assert all(item.confident for item in found.values())


def test_paragraph_beside_translated_lines_is_review_only():
    records, units = _units(BENCH / "bilingual_notes_fr_source.dxf")
    candidates = [unit for unit in units if not any("一" <= ch <= "鿿" for ch in unit.plain_text)]
    found = find_existing_translations(
        records, units, candidates, plain_text=ct._plain_text, source_lang="fr", target_lang="zh",
    )
    assert len(found) == 1
    (item,) = found.values()
    assert not item.confident
    assert "一、设计依据" in item.partner


def test_lone_label_next_to_unrelated_french_is_not_skipped(tmp_path):
    # 正下方是一段数字对不上的法文（别的标注），不能当成它的译文。
    path = _write_texts(tmp_path / "lone.dxf", ("配电间", 300, 0, 1000), ("Niveau 3.50", 250, 0, 500))
    records, units = _units(path)
    candidates = [unit for unit in units if unit.plain_text == "配电间"]
    assert find_existing_translations(
        records, units, candidates, plain_text=ct._plain_text, source_lang="zh", target_lang="fr",
    ) == {}


def test_indented_bilingual_numbered_notes_reach_pair_check_and_cjk_unit_partner_skips(tmp_path):
    """已有双语图纸里：
    1) 带编号的中文条款下方、略去编号右缩进 1.5H–4.5H 的法文译文进入 unsure 交模型核对，
       不再漏给模型或错配到下一条中文；
    2) 中文对照含小写单位（mm）时仍可作中文对照，避免下方已有法文被重复译一遍。
    """
    from core.formats.cad.cad_pair_check import PairCheckResult, apply_model_check

    path = _write_texts(
        tmp_path / "bilingual_notes_indented.dxf",
        ("1. 本结构上部采用标准框架体系计算分析。", 400, 0, 5000),
        ("La structure superieure adopte un systeme de portique standard.", 300, 600, 4500),
        ("(1) 建筑结构可靠性设计标准(GB50068-2018)", 400, 800, 3700),
        ("Norme de fiabilite des structures de batiment (GB50068-2018)", 300, 2100, 3200),
        ("保护层最小厚度（mm）", 400, 1000, 2000),
        ("Epaisseur minimale d'enrobage du beton arme (mm)", 300, 200, 1500),
    )
    records, units = _units(path)
    opts = CadPipelineOptions(source_lang="fr", target_lang="zh")
    candidates, _ = ct._select_candidates(units, opts, ct.CadTranslationStats())
    unsure = []
    existing = find_existing_translations(
        records, units, candidates, plain_text=ct._plain_text,
        source_lang="fr", target_lang="zh", unsure=unsure,
    )
    # 含 (mm) 的中文表头仍识别为中文对照，直接跳过其下方的法文行
    assert {item.source for item in existing.values()} == {"Epaisseur minimale d'enrobage du beton arme (mm)"}
    # 两条右缩进法文不盲跳，全部进入 unsure 且配到正上方对应的中文条款
    unsure_pairs = {item.source: item.partner for item in unsure}
    assert unsure_pairs == {
        "La structure superieure adopte un systeme de portique standard.": "1. 本结构上部采用标准框架体系计算分析。",
        "Norme de fiabilite des structures de batiment (GB50068-2018)": "(1) 建筑结构可靠性设计标准(GB50068-2018)",
    }

    # 经模型核对确认后全部跳过
    def confirm_all(checks, **_kwargs):
        return PairCheckResult(confirmed={c.unit_id for c in checks}, asked=len(checks), requests=1)

    updated, _ = apply_model_check(existing, unsure, confirm_all, source_lang="fr", target_lang="zh")
    assert len(updated) == 3


# ── 合成翻译单元 ────────────────────────────────────────────────────────────


def test_row_pieces_merge_but_leader_shoulders_keep_callouts_apart():
    records, units = _units(BENCH / "dense_rooms.dxf")
    ids = {unit.unit_id for unit in units if any("一" <= ch <= "鿿" for ch in unit.plain_text)}
    groups = find_layout_merges(
        records, units, ids, ct._plain_text, ct._has_translatable_content,
        joinable=lambda text: not ct._has_real_words(text) and ct._has_translatable_content(text),
    )
    texts = {group.text for group in groups}
    assert any("染整车间" in text and "130" in text for text in texts)

    records, units = _units(BENCH / "leader_callouts.dxf")
    ids = {unit.unit_id for unit in units}
    groups = find_layout_merges(
        records, units, ids, ct._plain_text, ct._has_translatable_content,
        joinable=lambda text: False,
    )
    assert not [group for group in groups if group.kind == "lines"]


# ── 整条流程 ────────────────────────────────────────────────────────────────


def _translate(src: Path, out: Path, translator, *, source_lang="zh", target_lang="fr"):
    pipeline = CadTranslationPipeline(converter=None, translator=translator, progress=lambda _p: None,
                                      trust_translations=True)
    options = CadPipelineOptions(
        source_lang=source_lang, target_lang=target_lang, display_mode="source_first",
        notes_layout_mode="auto", bilingual_v3=True, translation_font="compatible", keep_work_dxf=False,
    )
    pipeline.translate_file(src, out, options=options)
    return json.loads(out.with_name(out.name + ".manifest.json").read_text(encoding="utf-8"))


def test_pipeline_skips_existing_and_restores_legacy(tmp_path, switches_on):
    sent: list[str] = []

    def translator(texts, _glossary, **_kwargs):
        sent.extend(texts)
        return {text: f"Traduction {index}" for index, text in enumerate(texts, 1)}

    manifest = _translate(BENCH / "existing_bilingual.dxf", tmp_path / "a.dxf", translator)
    assert manifest["stats"]["existing_translation"] == 5
    assert "壁柱" not in sent and "截面" not in sent
    assert {"屋面板", "墙面板", "柱间支撑"} <= set(sent)

    sent.clear()
    manifest = _translate(BENCH / "legacy_gbk_codepage.dxf", tmp_path / "b.dxf", translator)
    assert manifest["stats"]["legacy_text_restored"] == 4
    assert "3. 基础钢筋保护层厚度为40。" in sent
    assert not any(restore_legacy_text(text) for text in sent)
    # 原文乱码改写成还原出来的中文，报告里列出；再翻一次时还原成原来的乱码。
    assert manifest["stats"]["legacy_text_repaired"] == 4
    report = json.loads((tmp_path / "b.dxf.report.json").read_text(encoding="utf-8"))
    assert {item["restored"] for item in report["legacy_text_repaired"]} >= {"独立基础设计说明"}
    garbled = {text for text in _entity_texts(BENCH / "legacy_gbk_codepage.dxf", ("TEXT",)) if restore_legacy_text(text)}
    written = _entity_texts(tmp_path / "b.dxf", ("TEXT", "MTEXT"))
    assert not garbled & written
    assert "独立基础设计说明" in written
    records = ct._parse_dxf((tmp_path / "b.dxf").read_text(encoding="utf-8"))
    restore_previous_run(records)
    restored = {r.value for r in records if r.code == 1}
    assert garbled <= restored


def test_pipeline_unchanged_with_switches_off(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_CAD_LAYOUT_UNITS", "0")
    sent: list[str] = []

    def translator(texts, _glossary, **_kwargs):
        sent.extend(texts)
        return {text: "Traduction" for text in texts}

    manifest = _translate(BENCH / "existing_bilingual.dxf", tmp_path / "a.dxf", translator)
    assert manifest["stats"]["existing_translation"] == 0
    assert "壁柱" in sent


def test_wrong_language_is_retranslated_once(tmp_path, switches_on):
    calls: list[tuple[list[str], str]] = []

    def translator(texts, _glossary, context="", **_kwargs):
        calls.append((list(texts), str(context or "")))
        english = len(calls) == 1
        return {
            text: ("Foundation plan drawing" if english and "基础平面图" in text else "Plan des fondations")
            for text in texts
        }

    src = _write_texts(tmp_path / "plan.dxf", ("基础平面图", 300, 0, 0))
    manifest = _translate(src, tmp_path / "out.dxf", translator)
    assert len(calls) == 2
    assert "only" in calls[1][1]
    unit = next(item for item in manifest["units"] if item["source"] == "基础平面图")
    assert unit["translation"] == "Plan des fondations"


def test_wrong_language_left_for_review_when_retry_fails(tmp_path, switches_on):
    def translator(texts, _glossary, **_kwargs):
        return {text: "Foundation plan drawing" for text in texts}

    src = _write_texts(tmp_path / "plan.dxf", ("基础平面图", 300, 0, 0))
    manifest = _translate(src, tmp_path / "out.dxf", translator)
    unit = next(item for item in manifest["units"] if item["source"] == "基础平面图")
    assert unit["reason"]


def test_bench_numbers_improve_with_switches_on(tmp_path, switches_on):
    samples = [
        ("tests/fixtures/cad/layout_bench/existing_bilingual.dxf", "zh", "fr"),
        ("tests/fixtures/cad/layout_bench/legacy_gbk_codepage.dxf", "zh", "fr"),
        ("tests/fixtures/cad/layout_bench/dense_rooms.dxf", "zh", "fr"),
        ("tests/fixtures/cad/layout_bench/leader_callouts.dxf", "zh", "fr"),
    ]
    results = {item["name"]: item for item in bench.run_samples(tmp_path, samples)}
    assert results["existing_bilingual"]["duplicate_existing"] == 0
    assert results["legacy_gbk_codepage"]["legacy_gbk_untranslated"] == 0
    assert results["dense_rooms"]["fragment_texts"] == 0
    assert results["leader_callouts"]["overlap_rate"] == 0
