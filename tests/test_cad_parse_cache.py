"""Tests for PR 2: CAD conversion and parse-facts shared cache (item 184)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import core.formats.cad.cad_translation as cad
from core.formats.cad import cad_layout, cad_parse_cache, cad_review, cad_scan
from core import parse_cache
from core.formats.cad.cad_cache import CadDxfCache, default_cad_cache
from core.formats.cad.cad_translation import (
    CadLockReport,
    CadPipelineOptions,
    CadStopRequested,
    CadTranslationPipeline,
    SubprocessCadConverter,
    extract_cad_text_units,
    inspect_cad_file,
    read_profile_inputs,
    scan_cad_file,
)
from core.internal_switches import CAD_DIMENSION_TEXT, CAD_MLEADER_TEXT, CAD_OTHER_LAYOUTS

REPO_ROOT = Path(__file__).resolve().parent.parent
FLOOR_PLAN_FIXTURE = REPO_ROOT / "tests" / "quality_bench" / "readme_samples" / "floor_plan.dxf"
LAYOUT_BENCH_DIR = REPO_ROOT / "tests" / "fixtures" / "cad" / "layout_bench"
LAYERED_SAMPLE_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "cad" / "layered_sample.dxf"


def _dxf(*pairs: tuple[int, str]) -> str:
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _sample_dxf(title: str = "一层平面图", *, extra_entities: tuple[tuple[int, str], ...] = ()) -> str:
    blocks = (
        (0, "BLOCK"), (5, "30"), (8, "0"), (2, "TK-A1"), (70, "2"),
        (0, "TEXT"), (5, "31"), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
        (100, "AcDbText"), (10, "0"), (20, "0"), (30, "0"), (40, "2.5"), (1, "设计单位"), (7, "Standard"),
        (0, "INSERT"), (5, "32"), (8, "0"), (2, "LOGO"),
        (0, "ENDBLK"), (5, "34"),
        (0, "BLOCK"), (5, "35"), (8, "0"), (2, "LOGO"), (70, "0"),
        (0, "TEXT"), (5, "36"), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
        (100, "AcDbText"), (10, "0"), (20, "0"), (30, "0"), (40, "2.5"), (1, "公司标志"), (7, "Standard"),
        (0, "ENDBLK"), (5, "37"),
    )
    entities = (
        (0, "LINE"), (5, "3E"), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
        (100, "AcDbLine"), (10, "0.0"), (20, "0.0"), (11, "100.0"), (21, "0.0"),
        (0, "CIRCLE"), (5, "3F"), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
        (100, "AcDbCircle"), (10, "50.0"), (20, "50.0"), (40, "10.0"),
        (0, "INSERT"), (5, "40"), (8, "图框"), (2, "TK-A1"), (66, "1"),
        (0, "ATTRIB"), (5, "41"), (8, "图框"), (1, title), (2, "TITLE"), (70, "0"),
        (0, "SEQEND"), (5, "42"),
        (0, "TEXT"), (5, "44"), (330, "1F"), (100, "AcDbEntity"), (8, "说明"),
        (100, "AcDbText"), (10, "10"), (20, "10"), (30, "0"), (40, "2.5"), (1, "设备基础"), (7, "Standard"),
        (0, "TEXT"), (5, "45"), (330, "1F"), (100, "AcDbEntity"), (8, "签字"),
        (100, "AcDbText"), (10, "10"), (20, "20"), (30, "0"), (40, "2.5"), (1, "会签栏"), (7, "Standard"),
        *extra_entities,
    )
    return _dxf(
        (0, "SECTION"), (2, "HEADER"),
        (9, "$ACADVER"), (1, "AC1032"),
        (9, "$DWGCODEPAGE"), (3, "ANSI_936"),
        (9, "$HANDSEED"), (5, "200"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (330, "0"), (100, "AcDbSymbolTable"), (70, "1"),
        (0, "STYLE"), (5, "11"), (330, "3"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "Standard"), (70, "0"), (40, "0.0"), (41, "1.0"), (50, "0.0"), (71, "0"), (42, "2.5"),
        (3, "tssdeng.shx"), (4, "hztxt.shx"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (330, "0"), (100, "AcDbSymbolTable"), (70, "1"),
        (0, "APPID"), (5, "12"), (330, "9"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"),
        (2, "ACAD"), (70, "0"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "BLOCKS"), *blocks, (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"),
        (0, "EOF"),
    )


def _fake_translator(texts: list[str], glossary: Any, **_kwargs: Any) -> dict[str, str]:
    return {text: f"[T]{text}" for text in texts}


class _VersionedConverter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def dwg_to_dxf(self, source: Path, destination: Path, version: str = "ACAD2018") -> Path:
        self.calls.append((Path(source).name, version))
        destination.write_text(Path(source).read_text(encoding="utf-8"), encoding="utf-8")
        return destination

    def dxf_to_dwg(self, source: Path, destination: Path, version: str = "ACAD2018") -> Path:
        destination.write_text(Path(source).read_text(encoding="utf-8"), encoding="utf-8")
        return destination


@pytest.fixture(autouse=True)
def _isolated_parse_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import settings as app_settings
    from core.source_stats import SOURCE_STATS_MEMO

    monkeypatch.setattr(app_settings, "APP_DATA_DIR", tmp_path / "app-data")
    parse_cache.set_parse_cache_enabled(None)
    monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "1")
    parse_cache.default_parse_cache().clear_memory()
    SOURCE_STATS_MEMO.clear()
    yield
    parse_cache.set_parse_cache_enabled(None)
    parse_cache.default_parse_cache().clear_memory()
    SOURCE_STATS_MEMO.clear()


# ── 1. CadDxfCache (L2 Tier B cad.dxf_convert) ───────────────────────────────


def test_two_files_with_identical_bytes_share_one_dxf_cache_entry_without_leaking_paths(tmp_path: Path) -> None:
    content = _sample_dxf()
    dir_a = tmp_path / "secret-client-folder-A"
    dir_b = tmp_path / "renamed-copy-folder-B"
    dir_a.mkdir()
    dir_b.mkdir()
    file_a = dir_a / "Confidential_Hospital_A1.dwg"
    file_b = dir_b / "OtherName_Copy.dwg"
    file_a.write_text(content, encoding="utf-8")
    file_b.write_text(content, encoding="utf-8")

    cache = default_cad_cache()
    converter = _VersionedConverter()
    first = inspect_cad_file(file_a, converter=converter, cache=cache, options=CadPipelineOptions(target_lang="en"))
    assert first.converted is True
    assert len(converter.calls) == 1

    # Moving / renaming / copying identical bytes hits the exact same cache entry.
    second = inspect_cad_file(file_b, converter=converter, cache=cache, options=CadPipelineOptions(target_lang="en"))
    assert second.converted is False
    assert len(converter.calls) == 1
    assert len(list(cache.root.rglob("*.dxf"))) == 1

    # Privacy red line: neither index.db nor blob paths contain source paths or filenames.
    db_path = cache.root / "index.db"
    assert db_path.is_file()
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute("SELECT cache_key, namespace, tier, rel_path FROM cache_entries").fetchall()
    serialized = json.dumps(rows)
    for forbidden in ("Confidential_Hospital_A1", "OtherName_Copy", "secret-client-folder-A", "renamed-copy-folder-B"):
        assert forbidden not in serialized
    for blob in cache.root.rglob("*"):
        assert "Confidential_Hospital" not in blob.name
        assert "OtherName_Copy" not in blob.name


def test_dxf_convert_separates_acad2018_and_acad2007_and_tracks_oda_fingerprint(tmp_path: Path) -> None:
    dwg = tmp_path / "plan.dwg"
    dwg.write_text(_sample_dxf(), encoding="utf-8")
    dxf_2018 = tmp_path / "out_2018.dxf"
    dxf_2007 = tmp_path / "out_2007.dxf"
    dxf_2018.write_text("DXF-2018", encoding="utf-8")
    dxf_2007.write_text("DXF-2007", encoding="utf-8")

    fake_oda = tmp_path / "ODAFileConverter"
    fake_oda.write_bytes(b"oda-binary-v1")
    converter = SubprocessCadConverter(fake_oda)
    cache = CadDxfCache(tmp_path / "cache")

    cache.store(dwg, dxf_2018, dxf_version="ACAD2018", converter=converter)
    cache.store(dwg, dxf_2007, dxf_version="ACAD2007", converter=converter)

    dst_2018 = tmp_path / "read_2018.dxf"
    dst_2007 = tmp_path / "read_2007.dxf"
    assert cache.copy_to(dwg, dst_2018, dxf_version="ACAD2018", converter=converter)
    assert cache.copy_to(dwg, dst_2007, dxf_version="ACAD2007", converter=converter)
    assert dst_2018.read_text(encoding="utf-8") == "DXF-2018"
    assert dst_2007.read_text(encoding="utf-8") == "DXF-2007"

    # Upgrading ODA binary (size / mtime change) invalidates cached conversions.
    fake_oda.write_bytes(b"oda-binary-v2-upgraded")
    assert cache.lookup(dwg, dxf_version="ACAD2018", converter=converter) is None
    assert cache.lookup(dwg, dxf_version="ACAD2007", converter=converter) is None


def test_dxf_convert_singleflight_deduplicates_concurrent_conversions(tmp_path: Path) -> None:
    dwg = tmp_path / "shared.dwg"
    dwg.write_text(_sample_dxf(), encoding="utf-8")
    cache = CadDxfCache(tmp_path / "cache")

    started = threading.Event()
    release = threading.Event()
    convert_calls = 0
    calls_lock = threading.Lock()

    def slow_convert(src: Path, dst: Path) -> Path:
        nonlocal convert_calls
        with calls_lock:
            convert_calls += 1
        started.set()
        release.wait(timeout=5.0)
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        return dst

    outcomes: list[tuple[bool, str]] = []
    errors: list[BaseException] = []

    def worker(out_name: str) -> None:
        try:
            res = cache.get_or_convert(dwg, tmp_path / out_name, slow_convert)
            outcomes.append(res)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("out1.dxf",))
    t2 = threading.Thread(target=worker, args=("out2.dxf",))
    t1.start()
    assert started.wait(timeout=5.0)
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not errors
    assert convert_calls == 1
    assert len(outcomes) == 2
    assert sorted(flag for flag, _ in outcomes) == [False, True]
    assert (tmp_path / "out1.dxf").read_bytes() == (tmp_path / "out2.dxf").read_bytes()


def test_dxf_convert_stop_of_leader_does_not_stop_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping task A (the converting leader) must not stop task B waiting on the same DWG."""
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
    dwg = tmp_path / "shared.dwg"
    dwg.write_text(_sample_dxf(), encoding="utf-8")
    cache = CadDxfCache(tmp_path / "cache")

    leader_started = threading.Event()
    stop_leader = threading.Event()

    def leader_convert(src: Path, dst: Path) -> Path:
        leader_started.set()
        stop_leader.wait(timeout=5.0)
        raise CadStopRequested("A stopped")

    def waiter_convert(src: Path, dst: Path) -> Path:
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        return dst

    results: dict[str, Any] = {}

    def run(name: str, convert: Any) -> None:
        try:
            results[name] = cache.get_or_convert(
                dwg, tmp_path / f"{name}.dxf", convert, stop_errors=(CadStopRequested,)
            )
        except BaseException as exc:  # noqa: BLE001
            results[name] = exc

    a = threading.Thread(target=run, args=("a", leader_convert))
    b = threading.Thread(target=run, args=("b", waiter_convert))
    a.start()
    assert leader_started.wait(timeout=5.0)
    b.start()
    time.sleep(0.1)
    stop_leader.set()
    a.join(timeout=5.0)
    b.join(timeout=5.0)

    assert isinstance(results["a"], CadStopRequested)
    assert results["b"][0] is True
    assert (tmp_path / "b.dxf").read_text(encoding="utf-8") == _sample_dxf()


def test_dxf_convert_cache_write_error_keeps_converted_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
    dwg = tmp_path / "plan.dwg"
    dwg.write_text(_sample_dxf(), encoding="utf-8")
    cache = CadDxfCache(tmp_path / "cache")

    def broken_put(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("cache dir not writable")

    monkeypatch.setattr(cache._parse_cache, "put_blob_file", broken_put)

    def convert(src: Path, dst: Path) -> Path:
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        return dst

    dest = tmp_path / "out.dxf"
    converted, sha = cache.get_or_convert(dwg, dest, convert)
    assert converted is True
    assert dest.read_text(encoding="utf-8") == _sample_dxf()
    assert sha == cache.parse_cache.hash_file(dest)


def test_copy_to_recovers_if_blob_deleted_between_lookup_and_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dwg = tmp_path / "plan.dwg"
    dwg.write_text(_sample_dxf(), encoding="utf-8")
    dxf = tmp_path / "plan.dxf"
    dxf.write_text(_sample_dxf(), encoding="utf-8")
    cache = CadDxfCache(tmp_path / "cache")
    stored = cache.store(dwg, dxf)
    assert stored is not None

    original_lookup = cache.lookup

    def lookup_then_unlink(*args: Any, **kwargs: Any) -> Path | None:
        path = original_lookup(*args, **kwargs)
        if path is not None:
            path.unlink(missing_ok=True)
        return path

    monkeypatch.setattr(cache, "lookup", lookup_then_unlink)
    dest = tmp_path / "dest.dxf"
    assert cache.copy_to(dwg, dest) is False
    assert not dest.exists()


def test_split_columns_uses_acad2007_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dwg = tmp_path / "columns.dwg"
    dwg.write_text(_sample_dxf(), encoding="utf-8")
    cache = CadDxfCache(tmp_path / "cache")
    converter = _VersionedConverter()
    pipeline = CadTranslationPipeline(converter=converter, dxf_cache=cache)
    records = cad._parse_dxf(_sample_dxf())
    handles = cad.HandleAllocator(records)
    stats = cad.CadTranslationStats()

    monkeypatch.setattr(cad, "read_column_parts", lambda path: {})
    monkeypatch.setattr(cad, "split_columns", lambda *args, **kwargs: (0, 0))

    pipeline._split_columns(dwg, records, handles, stats, "ACAD2007", tmp_path)
    assert converter.calls == [("columns.dwg", "ACAD2007")]

    # Second call hits ACAD2007 cache without invoking converter again.
    pipeline._split_columns(dwg, records, handles, stats, "ACAD2007", tmp_path)
    assert converter.calls == [("columns.dwg", "ACAD2007")]


# ── 2. .cadpack & cad.parse_facts ────────────────────────────────────────────


def test_cadpack_roundtrip_with_many_geometry_containers_and_corrupt_self_heal(tmp_path: Path) -> None:
    dxf_path = tmp_path / "sample.dxf"
    dxf_path.write_text(_sample_dxf(), encoding="utf-8")
    records = cad._read_dxf_records(dxf_path)
    facts = cad.extract_cad_core_facts(records, encoding="utf-8")

    # > 256 containers (exceeds _CADPACK_MAX_ARRAYS if stored one-per-array)
    solid = {("BLOCK", f"B{i}"): cad_layout.Segments([(float(i), 1.5, float(i) + 2.25, 3.75)]) for i in range(300)}
    curves = {("SPACE", "0"): cad_layout.Segments([(0.0, 0.0, 10.5, 20.5), (10.5, 20.5, 30.25, 40.75)])}
    facts.has_geometry = True
    facts.geometry = (solid, curves)
    facts.has_profile_rows = True
    facts.short_text_rows = ("FM 甲 1021",)
    facts.short_text_grid = ("「合」：行=断路器",)
    facts.has_proxy_probe = True
    facts.proxy_probe = cad_scan.CadProxyProbeResult(
        has_proxy=True, proxy_entity_count=2, tarch_marker_count=1, markers=("TCH_WALL",), checked=True, note="warn"
    )

    sha = cad_parse_cache.hash_cad_file(dxf_path)
    cad_parse_cache.store_cad_parse_facts(sha, facts)
    # Force reload from L2 disk (bypass L1 memory).
    parse_cache.default_parse_cache().memory.clear()
    loaded = cad_parse_cache.load_cad_parse_facts(sha)
    assert loaded is not None
    assert loaded.has_core_facts and loaded.has_geometry and loaded.has_profile_rows and loaded.has_proxy_probe
    assert loaded.encoding == "utf-8"
    assert loaded.header_codepage == "ANSI_936"
    assert loaded.proxy_probe == facts.proxy_probe
    assert loaded.short_text_rows == ("FM 甲 1021",)
    assert loaded.short_text_grid == ("「合」：行=断路器",)
    assert loaded.geometry is not None
    assert len(loaded.geometry[0]) == 300
    assert list(loaded.geometry[0][("BLOCK", "B299")]) == [(299.0, 1.5, 301.25, 3.75)]
    assert list(loaded.geometry[1][("SPACE", "0")]) == [(0.0, 0.0, 10.5, 20.5), (10.5, 20.5, 30.25, 40.75)]

    # Corrupt the .cadpack blob on disk: must self-heal silently and rebuild cleanly.
    cadpacks = list(parse_cache.default_parse_cache().root.rglob("*.cadpack"))
    assert len(cadpacks) == 1
    cadpacks[0].write_bytes(b"corrupted-cadpack-bytes")
    parse_cache.default_parse_cache().memory.clear()
    assert cad_parse_cache.load_cad_parse_facts(sha) is None
    rebuilt = cad_parse_cache.get_or_build_cad_parse_facts(
        dxf_path,
        build_facts=lambda p: cad.build_cad_parse_facts_from_dxf(p, read_only=True),
    )
    assert rebuilt.has_core_facts and len(rebuilt.raw_entities) == len(facts.raw_entities)


def test_filter_cad_text_units_matches_extract_across_lock_and_block_options(tmp_path: Path) -> None:
    dxf_path = tmp_path / "framed.dxf"
    dxf_path.write_text(_sample_dxf(), encoding="utf-8")
    records = cad._read_dxf_records(dxf_path)
    facts = cad.extract_cad_core_facts(records, encoding="utf-8")

    combos = [
        (True, (), ()),
        (False, (), ()),
        (True, ("TK*",), ()),
        (True, (), ("说明",)),
        (True, ("TK*",), ("签字", "图框")),
        (False, ("TK*",), ("说明",)),
    ]
    for include_block, locked_blocks, locked_layers in combos:
        expected_report = CadLockReport()
        expected_units = extract_cad_text_units(
            records,
            include_block_text=include_block,
            locked_blocks=locked_blocks,
            locked_layers=locked_layers,
            lock_report=expected_report,
        )
        cached_report = CadLockReport()
        cached_units = cad.filter_cad_text_units(
            facts,
            include_block_text=include_block,
            locked_blocks=locked_blocks,
            locked_layers=locked_layers,
            lock_report=cached_report,
        )
        assert cached_units == expected_units
        assert cached_report == expected_report


def test_switch_changes_invalidate_cad_parse_facts_key(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "a" * 64
    base_key = cad_parse_cache.cad_parse_facts_key(sha)
    for switch_name in (CAD_OTHER_LAYOUTS, CAD_DIMENSION_TEXT, CAD_MLEADER_TEXT):
        with monkeypatch.context() as patch:
            current = cad_parse_cache.cad_parse_switches_snapshot()
            target_val = "0" if current[switch_name.removeprefix("cad_")] else "1"
            patch.setenv(f"TRANSLATOR_SWITCH_{switch_name.upper()}", target_val)
            assert cad_parse_cache.cad_parse_facts_key(sha) != base_key


def test_proxy_probe_caches_and_merges_with_core_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dxf = tmp_path / "proxy.dxf"
    dxf.write_text(_sample_dxf(extra_entities=((0, "ACAD_PROXY_ENTITY"), (5, "99"), (100, "TCH_WALL"))), encoding="utf-8")

    probe_calls = 0
    orig_scan_proxy = cad_scan.scan_dxf_proxy_entities

    def counting_proxy(*args: Any, **kwargs: Any) -> cad_scan.CadProxyProbeResult:
        nonlocal probe_calls
        probe_calls += 1
        return orig_scan_proxy(*args, **kwargs)

    monkeypatch.setattr(cad_scan, "scan_dxf_proxy_entities", counting_proxy)

    first = cad_scan.probe_cad_proxy(dxf)
    assert first.has_proxy and first.checked and probe_calls == 1
    second = cad_scan.probe_cad_proxy(dxf)
    assert second == first and probe_calls == 1

    # Building core facts preserves the already-cached proxy probe.
    inspect_cad_file(dxf, converter=None, options=CadPipelineOptions(target_lang="en"))
    parse_cache.default_parse_cache().memory.clear()
    third = cad_scan.probe_cad_proxy(dxf)
    assert third == first and probe_calls == 1


def test_read_profile_inputs_caches_profile_rows_and_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dxf = tmp_path / "profile.dxf"
    dxf.write_text(_sample_dxf(), encoding="utf-8")
    opts = CadPipelineOptions(target_lang="en")

    first = read_profile_inputs(dxf, opts)
    assert first is not None

    # Second call (even with different locked_blocks) hits cad.parse_facts without re-parsing DXF.
    def forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("should have hit cad.parse_facts")

    monkeypatch.setattr(cad, "_read_dxf_records", forbid)
    monkeypatch.setattr(cad, "_detect_dxf_encoding", forbid)
    second = read_profile_inputs(dxf, CadPipelineOptions(target_lang="fr", locked_blocks=("TK*",)))
    assert second is not None
    assert "设计单位" not in second[0]


# ── 3. L1 cad.records_mem & cad_review._rewrite_one ──────────────────────────


def test_review_rewrite_reuses_l1_records_and_l2_facts_without_reparsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "floor.dxf"
    source.write_text(FLOOR_PLAN_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    out_dir = tmp_path / "out"
    out_path = out_dir / "floor_en.dxf"
    opts = CadPipelineOptions(target_lang="en", display_mode="source_first", bilingual_v3=True)

    result = CadTranslationPipeline(
        converter=None,
        translator=_fake_translator,
    ).translate_file(source, out_path, options=opts)

    batch_manifest = tmp_path / "batch_manifest.json"
    batch_manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "pipeline_options": cad_review.pipeline_options_snapshot(opts),
                "files": [
                    {
                        "source_path": str(source),
                        "output_path": str(result.output),
                        "manifest_path": str(result.manifest),
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    review = cad_review.load_review(batch_manifest)
    first_source_text = review["files"][0]["rows"][0]["source"]
    cad_review.save_edits(batch_manifest, str(result.manifest), {first_source_text: "Edited Translation"})

    # Forbid re-parsing and re-extracting source DXF during rewrite; note verify_roundtrip
    # still reads the written verification DXF with read_only=True.
    orig_read_records = cad._read_dxf_records
    orig_extract = cad.extract_cad_text_units

    def guard_read_records(path: Path, encoding: str | None = None, *, read_only: bool = False) -> Any:
        if not read_only:
            raise AssertionError(f"Expected L1 cad.records_mem hit, not writable parse of {path}")
        return orig_read_records(path, encoding, read_only=read_only)

    def forbid_detect(path: Path) -> str:
        if path.name.startswith("floor") and "verify" not in path.name and "translated" not in path.name:
            raise AssertionError(f"Expected cached encoding, not _detect_dxf_encoding({path})")
        return "utf-8"

    def forbid_geometry(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Expected cached geometry from cad.parse_facts")

    def forbid_unread(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Expected cached unread_text from cad.parse_facts")

    monkeypatch.setattr(cad, "_read_dxf_records", guard_read_records)
    monkeypatch.setattr(cad, "_detect_dxf_encoding", forbid_detect)
    monkeypatch.setattr(cad_layout, "geometry", forbid_geometry)
    monkeypatch.setattr(cad, "unread_text_summary", forbid_unread)

    # Track calls to extract_cad_text_units: only written_texts + verification readback should call it.
    extract_calls = 0

    def counting_extract(*args: Any, **kwargs: Any) -> Any:
        nonlocal extract_calls
        extract_calls += 1
        return orig_extract(*args, **kwargs)

    monkeypatch.setattr(cad, "extract_cad_text_units", counting_extract)

    rewritten = cad_review.rewrite_files(batch_manifest, [str(result.manifest)], converter=None)
    assert rewritten and rewritten[0]["ok"] is True
    assert first_source_text in rewritten[0]["applied"]
    # Exactly 2 calls: written_texts (pre-write verify) + _read_output_units (verify readback);
    # ZERO calls for initial source extraction AND ZERO duplicate post-verify extraction!
    assert extract_calls == 2
    assert "Edited Translation" in out_path.read_text(encoding="utf-8")


def test_l1_heavy_records_skips_entries_over_memory_cap(tmp_path: Path) -> None:
    dxf = tmp_path / "big.dxf"
    dxf.write_text(_sample_dxf(), encoding="utf-8")
    tiny_mem = parse_cache.ProcessParseMemoryCache(heavy_max_bytes=128)
    pc = parse_cache.SharedParseCache(root=tmp_path / "cache", memory=tiny_mem)
    enc, recs = cad_parse_cache.load_dxf_records_cached(
        dxf,
        detect_encoding=cad._detect_dxf_encoding,
        read_records=lambda p, e: cad._read_dxf_records(p, e),
        parse_cache_instance=pc,
    )
    assert enc == "utf-8" and len(recs) > 0
    assert pc.memory.stats()["heavy_entries"] == 0


# ── 4. Byte-identical output across repo fixtures (cache=0 vs cold vs warm) ──


def _fixture_list() -> list[Path]:
    fixtures = [FLOOR_PLAN_FIXTURE, LAYERED_SAMPLE_FIXTURE]
    fixtures.extend(sorted(LAYOUT_BENCH_DIR.glob("*.dxf")))
    return [path for path in fixtures if path.is_file()]


@pytest.mark.parametrize("display_mode", ["replace", "source_first", "layered"])
def test_floor_plan_output_byte_identical_off_cold_warm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    display_mode: str,
) -> None:
    opts = CadPipelineOptions(
        target_lang="en",
        display_mode=display_mode,
        bilingual_v3=True,
    )

    monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "0")
    out_off = tmp_path / f"off_{display_mode}.dxf"
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        FLOOR_PLAN_FIXTURE, out_off, options=opts
    )
    bytes_off = out_off.read_bytes()

    monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "1")
    parse_cache.default_parse_cache().clear_all()
    out_cold = tmp_path / f"cold_{display_mode}.dxf"
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        FLOOR_PLAN_FIXTURE, out_cold, options=opts
    )
    bytes_cold = out_cold.read_bytes()

    out_warm = tmp_path / f"warm_{display_mode}.dxf"
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        FLOOR_PLAN_FIXTURE, out_warm, options=opts
    )
    bytes_warm = out_warm.read_bytes()

    assert bytes_cold == bytes_off
    assert bytes_warm == bytes_off


def test_all_repo_cad_fixtures_byte_identical_off_cold_warm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixtures = _fixture_list()
    assert len(fixtures) >= 10
    opts = CadPipelineOptions(target_lang="en", display_mode="source_first", bilingual_v3=True)

    for fixture in fixtures:
        stem = fixture.stem
        monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "0")
        out_off = tmp_path / f"{stem}_off.dxf"
        CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
            fixture, out_off, options=opts
        )
        bytes_off = out_off.read_bytes()

        monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "1")
        parse_cache.default_parse_cache().clear_all()
        out_cold = tmp_path / f"{stem}_cold.dxf"
        CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
            fixture, out_cold, options=opts
        )
        out_warm = tmp_path / f"{stem}_warm.dxf"
        CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
            fixture, out_warm, options=opts
        )

        assert out_cold.read_bytes() == bytes_off, f"cold mismatch on {fixture.name}"
        assert out_warm.read_bytes() == bytes_off, f"warm mismatch on {fixture.name}"


def test_kill_switch_zero_writes_nothing_to_parse_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "0")
    dxf = tmp_path / "clean.dxf"
    dxf.write_text(_sample_dxf(), encoding="utf-8")

    scan_cad_file(dxf, options=CadPipelineOptions(target_lang="en"))
    inspect_cad_file(dxf, converter=None, options=CadPipelineOptions(target_lang="en"))
    cad_scan.probe_cad_proxy(dxf)
    read_profile_inputs(dxf, CadPipelineOptions(target_lang="en"))
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        dxf, tmp_path / "out.dxf", options=CadPipelineOptions(target_lang="en", display_mode="source_first", bilingual_v3=True)
    )

    root = parse_cache.default_parse_cache().root
    assert not root.exists() or list(root.rglob("*")) == []
    assert parse_cache.default_parse_cache().memory.stats()["light_entries"] == 0
    assert parse_cache.default_parse_cache().memory.stats()["heavy_entries"] == 0


def test_kill_switch_zero_keeps_legacy_cad_dxf_v1_conversion_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With TRANSLATOR_PARSE_CACHE=0, DWG->DXF still uses legacy cad-dxf-v1 (flat root,
    path+size+mtime_ns key, prune keeps dir), while parse-v1 and L1 remain unused.
    """
    monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "0")
    cache = default_cad_cache()
    assert cache.root == cad_parse_cache.legacy_cad_cache_root()

    dwg_a = tmp_path / "plan_a.dwg"
    dwg_b = tmp_path / "plan_b.dwg"
    content = _sample_dxf()
    dwg_a.write_text(content, encoding="utf-8")
    dwg_b.write_text(content, encoding="utf-8")

    converter = _VersionedConverter()
    first = inspect_cad_file(dwg_a, converter=converter, cache=cache, options=CadPipelineOptions(target_lang="en"))
    assert first.converted is True
    assert len(converter.calls) == 1
    # Flat *.dxf directly under legacy cad-dxf-v1 root.
    assert len(list(cache.root.glob("*.dxf"))) == 1

    # Second inspect and translate reuse the legacy conversion without reconverting.
    again = inspect_cad_file(dwg_a, converter=converter, cache=cache, options=CadPipelineOptions(target_lang="en"))
    assert again.converted is False
    assert len(converter.calls) == 1

    # Legacy key includes path, so a distinct path with identical bytes misses under switch=0.
    assert cache.lookup(dwg_b) is None

    # Translate reuses cached DXF from cad-dxf-v1 (only readback verify calls dwg_to_dxf).
    messages: list[str] = []
    CadTranslationPipeline(
        converter=converter,
        translator=_fake_translator,
        progress=lambda event: messages.append(event.message),
        dxf_cache=cache,
    ).translate_file(dwg_a, tmp_path / "out" / "plan_a_en.dwg", options=CadPipelineOptions(target_lang="en"))
    assert len(converter.calls) == 2
    assert "已使用添加文件时转换好的图纸，无需再次转换格式" in messages

    # prune() under switch=0 must not delete the legacy directory, and parse-v1 stays untouched.
    cache.prune()
    assert cache.root.is_dir()
    assert len(list(cache.root.glob("*.dxf"))) == 1
    parse_root = parse_cache.default_parse_cache().root
    assert not parse_root.exists() or list(parse_root.rglob("*")) == []
    assert parse_cache.default_parse_cache().memory.stats()["light_entries"] == 0
    assert parse_cache.default_parse_cache().memory.stats()["heavy_entries"] == 0


def test_previously_translated_dxf_retranslate_byte_identical_off_cold_warm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-translating a previously translated DXF (restored > 0) stays byte-identical across cache modes."""
    opts = CadPipelineOptions(target_lang="en", display_mode="source_first", bilingual_v3=True)
    monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "0")
    first_pass = tmp_path / "first_pass.dxf"
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        FLOOR_PLAN_FIXTURE, first_pass, options=opts
    )

    out_off = tmp_path / "re_off.dxf"
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        first_pass, out_off, options=opts
    )
    bytes_off = out_off.read_bytes()

    monkeypatch.setenv("TRANSLATOR_PARSE_CACHE", "1")
    parse_cache.default_parse_cache().clear_all()
    out_cold = tmp_path / "re_cold.dxf"
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        first_pass, out_cold, options=opts
    )
    out_warm = tmp_path / "re_warm.dxf"
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        first_pass, out_warm, options=opts
    )

    assert out_cold.read_bytes() == bytes_off
    assert out_warm.read_bytes() == bytes_off



# ── Review fixes: key carries the app version; switch off matches main ────────


def test_cad_parse_facts_key_changes_with_app_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store = parse_cache.SharedParseCache(tmp_path / "pc")
    monkeypatch.setattr(parse_cache, "APP_VERSION", "1.0.0")
    old_key = cad_parse_cache.cad_parse_facts_key("a" * 64, parse_cache_instance=store)
    assert "|app=1.0.0|" in cad_parse_cache.cad_parse_version()
    monkeypatch.setattr(parse_cache, "APP_VERSION", "1.0.1")
    assert cad_parse_cache.cad_parse_facts_key("a" * 64, parse_cache_instance=store) != old_key


def test_switch_off_manifest_hashes_source_at_write_time_like_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")

    def no_upfront_hash(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("switch off must not hash up front")

    monkeypatch.setattr(cad_parse_cache, "hash_cad_file", no_upfront_hash)
    source = tmp_path / "edited.dxf"
    source.write_text(_sample_dxf(), encoding="utf-8")

    def translate_and_edit(texts: list[str], glossary: Any, **_kwargs: Any) -> dict[str, str]:
        source.write_text(_sample_dxf("二层平面图"), encoding="utf-8")
        return {text: f"EN:{text}" for text in texts}

    output = tmp_path / "edited_en.dxf"
    CadTranslationPipeline(converter=None, translator=translate_and_edit).translate_file(
        source, output, options=CadPipelineOptions(source_lang="zh", target_lang="en")
    )
    manifest = json.loads(output.with_suffix(output.suffix + ".manifest.json").read_text(encoding="utf-8"))
    assert manifest["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()


def test_switch_off_legacy_convert_does_not_rehash_dxf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")
    dwg = tmp_path / "plan.dwg"
    dwg.write_text(_sample_dxf(), encoding="utf-8")
    cache = CadDxfCache(tmp_path / "cache")

    def no_rehash(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("switch off must not re-read the converted DXF for a hash")

    monkeypatch.setattr(cache.parse_cache, "hash_file", no_rehash)

    def convert(src: Path, dst: Path) -> Path:
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        return dst

    dest = tmp_path / "out.dxf"
    assert cache.get_or_convert(dwg, dest, convert) == (True, "")
    assert dest.read_text(encoding="utf-8") == _sample_dxf()


def test_switch_off_scan_and_inspect_raise_cached_dxf_read_errors_like_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")
    cache = CadDxfCache(tmp_path / "cache")
    for name in ("scan_err.dwg", "inspect_err.dwg"):
        dwg = tmp_path / name
        dwg.write_text(_sample_dxf(), encoding="utf-8")
        dxf = tmp_path / f"{name}.dxf"
        dxf.write_text(_sample_dxf(), encoding="utf-8")
        assert cache.store(dwg, dxf) is not None

    def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("cached DXF unreadable")

    monkeypatch.setattr(cad, "_read_dxf_records", unreadable)
    with pytest.raises(OSError):
        scan_cad_file(tmp_path / "scan_err.dwg", cache=cache)
    with pytest.raises(OSError):
        inspect_cad_file(tmp_path / "inspect_err.dwg", converter=None, cache=cache)


def test_modular_boundaries_parse_cache_and_cad_translation() -> None:
    """B5 & B3 guardrails: parse_cache has no CAD specifics; cad_translation has 0 switch checks."""
    for removed_attr in (
        "encode_cadpack",
        "decode_cadpack",
        "legacy_cad_cache_root",
        "LEGACY_CAD_CACHE_DIRNAME",
    ):
        assert not hasattr(parse_cache, removed_attr)
    for removed_method in ("get_cadpack", "put_cadpack", "get_or_build_cadpack"):
        assert not hasattr(parse_cache.SharedParseCache, removed_method)
    assert cad_parse_cache.legacy_cad_cache_root() in parse_cache.registered_legacy_cache_dirs()

    cad_source = Path(cad.__file__).read_text(encoding="utf-8")
    assert "parse_cache_enabled" not in cad_source


def test_default_unset_env_enables_parse_cache_and_zero_uses_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With TRANSLATOR_PARSE_CACHE=0, CAD stays off parse-v1 and uses legacy cad-dxf-v1;
    with TRANSLATOR_PARSE_CACHE unset (default), CAD enables parse-v1.
    """
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")
    parse_cache.set_parse_cache_enabled(None)
    assert parse_cache.parse_cache_enabled() is False
    cache = default_cad_cache()
    assert cache.root == cad_parse_cache.legacy_cad_cache_root()
    dxf = tmp_path / "default_off.dxf"
    dxf.write_text(_sample_dxf(), encoding="utf-8")
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        dxf, tmp_path / "out_off.dxf", options=CadPipelineOptions(target_lang="en")
    )
    parse_root = parse_cache.default_parse_cache().root
    assert not parse_root.exists() or list(parse_root.rglob("*")) == []
    assert parse_cache.default_parse_cache().memory.stats()["light_entries"] == 0
    assert parse_cache.default_parse_cache().memory.stats()["heavy_entries"] == 0

    monkeypatch.delenv(parse_cache.PARSE_CACHE_ENV, raising=False)
    parse_cache.set_parse_cache_enabled(None)
    assert parse_cache.parse_cache_enabled() is True
    assert default_cad_cache().root == parse_root
    CadTranslationPipeline(converter=None, translator=_fake_translator).translate_file(
        dxf, tmp_path / "out_on.dxf", options=CadPipelineOptions(target_lang="en")
    )
    assert list(parse_root.rglob("*.cadpack")) != []


def test_partial_import_cadpack_roundtrip_without_corrupt_invalidation(tmp_path: Path) -> None:
    """Repro #1: fresh subprocesses importing only cad_translation or only cad_scan must hit
    a combined .cadpack (core_facts + proxy_probe) without triggering invalidate_corrupt.
    """
    import os
    import subprocess
    import sys

    app_data = tmp_path / "app-data"
    dxf = tmp_path / "combined.dxf"
    dxf.write_text(
        _sample_dxf(extra_entities=((0, "ACAD_PROXY_ENTITY"), (5, "99"), (100, "TCH_WALL"))),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["TRANSLATOR_APP_DATA_DIR"] = str(app_data)
    env["TRANSLATOR_PARSE_CACHE"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT)

    # Writer process populates BOTH core_facts and proxy_probe into one .cadpack blob.
    writer_code = (
        "from pathlib import Path\n"
        "from core import parse_cache\n"
        "from core.formats.cad import cad_scan\n"
        "from core.formats.cad.cad_translation import CadPipelineOptions, inspect_cad_file\n"
        f"dxf = Path({str(dxf)!r})\n"
        "inspect_cad_file(dxf, converter=None, options=CadPipelineOptions(target_lang='en'))\n"
        "probe = cad_scan.probe_cad_proxy(dxf)\n"
        "assert probe.has_proxy and probe.checked\n"
        "blobs = list(parse_cache.default_parse_cache().root.rglob('*.cadpack'))\n"
        "assert len(blobs) == 1, f'expected 1 cadpack, got {len(blobs)}'\n"
    )
    subprocess.run([sys.executable, "-c", writer_code], env=env, check=True)

    # Subprocess A: imports ONLY cad_translation (not cad_scan) and reads cached facts.
    reader_translation_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from core import parse_cache\n"
        "from core.formats.cad import cad_parse_cache\n"
        "from core.formats.cad.cad_translation import CadPipelineOptions, inspect_cad_file\n"
        "assert 'core.formats.cad.cad_scan' not in sys.modules\n"
        f"dxf = Path({str(dxf)!r})\n"
        "sha = cad_parse_cache.hash_cad_file(dxf)\n"
        "facts = cad_parse_cache.load_cad_parse_facts(sha)\n"
        "assert facts is not None and facts.has_core_facts and facts.has_proxy_probe\n"
        "assert facts.proxy_probe is not None and facts.proxy_probe.has_proxy\n"
        "blobs = list(parse_cache.default_parse_cache().root.rglob('*.cadpack'))\n"
        "assert len(blobs) == 1, f'cadpack deleted on partial import: {len(blobs)}'\n"
        "res = inspect_cad_file(dxf, converter=None, options=CadPipelineOptions(target_lang='en'))\n"
        "assert res.summary.text_entity_count is not None and res.summary.text_entity_count > 0\n"
    )
    subprocess.run([sys.executable, "-c", reader_translation_code], env=env, check=True)

    # Subprocess B: imports ONLY cad_scan (not cad_translation) and reads cached proxy_probe.
    reader_scan_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from core import parse_cache\n"
        "from core.formats.cad import cad_parse_cache, cad_scan\n"
        "assert 'core.formats.cad.cad_translation' not in sys.modules\n"
        f"dxf = Path({str(dxf)!r})\n"
        "def forbid(*_a, **_kw):\n"
        "    raise AssertionError('should hit cached proxy_probe without re-scanning')\n"
        "cad_scan.scan_dxf_proxy_entities = forbid\n"
        "probe = cad_scan.probe_cad_proxy(dxf)\n"
        "assert probe.has_proxy and probe.checked and 'TCH_WALL' in probe.markers\n"
        "blobs = list(parse_cache.default_parse_cache().root.rglob('*.cadpack'))\n"
        "assert len(blobs) == 1, f'cadpack deleted on partial scan import: {len(blobs)}'\n"
        "facts = cad_parse_cache.load_cad_parse_facts(cad_parse_cache.hash_cad_file(dxf))\n"
        "assert facts is not None and facts.has_core_facts and len(facts.raw_entities) > 0\n"
    )
    subprocess.run([sys.executable, "-c", reader_scan_code], env=env, check=True)
