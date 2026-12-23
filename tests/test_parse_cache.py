"""Comprehensive tests for the shared two-tier parse cache and maintenance integration."""

from __future__ import annotations

import array
import ast
import io
import json
import multiprocessing
import os
import shutil
import sqlite3
import stat
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from core import busy_files
from core.formats.cad import cad_parse_cache
from core import diagnostics, feedback, maintenance, parse_cache, tm_manager
from core.formats.pdf import pdf_routes
from core.document_config import build_document_config_export_payload
from core.model_config import build_model_config_export_payload
from core.source_stats import SOURCE_STATS_MEMO


class _FakeTaskManager:
    def __init__(self, active_count: int = 0) -> None:
        self._active_count = active_count

    def active_task_count(self) -> int:
        return self._active_count

    @contextmanager
    def maintenance_window(self):
        yield self._active_count


def _mp_worker_race(root_str: str, worker_id: int, shared_key: str, rounds: int) -> dict[str, int]:
    """Child process entrypoint for multi-process atomic blob + SQLite WAL + prune race."""
    store = parse_cache.DiskParseStore(
        root=root_str,
        tier_a_max_bytes=64 * 1024,
        tier_b_max_bytes=128 * 1024,
        orphan_part_max_age_seconds=3600.0,
        orphan_blob_grace_seconds=60.0,
    )
    payload_shared = parse_cache.encode_json_zlib({"shared": True, "marker": "ok" * 200})
    reads_ok = 0
    writes_ok = 0
    for idx in range(rounds):
        # Contend on the same key across all processes.
        if store.put_bytes(
            shared_key,
            namespace="cad.parse_facts",
            tier=parse_cache.TIER_A,
            ext="json.zlib",
            data=payload_shared,
        ):
            writes_ok += 1
        raw = store.get_bytes(shared_key, expected_tier=parse_cache.TIER_A)
        if raw is not None:
            decoded = parse_cache.decode_json_zlib(raw)
            assert decoded == {"shared": True, "marker": "ok" * 200}
            reads_ok += 1

        # Also write distinct keys per worker and occasionally prune concurrently.
        own_key = parse_cache.build_cache_key(
            "pdf.page_extract",
            f"{worker_id:04x}{idx:04x}" * 8,
            "v1",
            {"worker": worker_id, "idx": idx},
        )
        own_payload = parse_cache.encode_json_zlib({"w": worker_id, "i": idx, "pad": "x" * 2048})
        if store.put_bytes(
            own_key,
            namespace="pdf.page_extract",
            tier=parse_cache.TIER_A,
            ext="json.zlib",
            data=own_payload,
        ):
            writes_ok += 1
        if idx % 4 == 0:
            store.prune()
    return {"reads_ok": reads_ok, "writes_ok": writes_ok}


@pytest.fixture(autouse=True)
def _reset_parse_cache_override(monkeypatch: pytest.MonkeyPatch):
    # The cache is off by default; these tests exercise it, so turn it on via env.
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
    parse_cache.set_parse_cache_enabled(None)
    yield
    parse_cache.set_parse_cache_enabled(None)


def _isolate_app_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    app_data = tmp_path / "app-data"
    app_data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings_module, "APP_DATA_DIR", app_data)
    monkeypatch.setattr(settings_module, "SETTINGS_PATH", app_data / "settings.json")
    monkeypatch.setattr(settings_module, "KEYS_PATH", app_data / "keys.json")
    monkeypatch.setattr(settings_module, "RECOVERY_PATH", app_data / "recovery.json")
    monkeypatch.setattr(settings_module, "BACKUPS_DIR", app_data / "backups")
    monkeypatch.setattr(maintenance, "APP_DATA_DIR", app_data)
    monkeypatch.setattr(maintenance, "SETTINGS_PATH", app_data / "settings.json")
    monkeypatch.setattr(maintenance, "KEYS_PATH", app_data / "keys.json")
    monkeypatch.setattr(maintenance, "LOG_PATH", app_data / "app.log")
    monkeypatch.setattr(maintenance, "API_HEALTH_STATE_PATH", app_data / "api_health_state.json")
    monkeypatch.setattr(diagnostics, "APP_DATA_DIR", app_data)
    monkeypatch.setattr(diagnostics, "DIAGNOSTICS_DIR", app_data / "diagnostics")
    monkeypatch.setattr(
        diagnostics, "DIAGNOSTIC_RECORDS_DIR", app_data / "diagnostics" / "records"
    )
    monkeypatch.setattr(tm_manager, "DB_PATH", app_data / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", app_data / "backups")
    parse_cache.clear_process_memory_caches()
    return app_data


# ── Static & structural guards ────────────────────────────────────────────────


def test_parse_cache_module_never_uses_pickle():
    source = Path(parse_cache.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "pickle"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "pickle"


def test_default_quotas_match_design():
    assert parse_cache.TIER_A_MAX_BYTES == 512 * 1024 * 1024
    assert parse_cache.TIER_B_MAX_BYTES == 2 * 1024 * 1024 * 1024
    assert parse_cache.DEFAULT_TOTAL_MAX_BYTES == int(2.5 * 1024 * 1024 * 1024)
    assert parse_cache.TIER_A_TTL_SECONDS == 30 * 24 * 3600
    assert parse_cache.TIER_B_TTL_SECONDS == 14 * 24 * 3600


# ── Key normalization & ContentHasher ─────────────────────────────────────────


def test_cache_key_deterministic_and_sensitive_only_to_inputs():
    src = "a" * 64
    k1 = parse_cache.build_cache_key("cad.parse_facts", src, "v1", {"b": [2, 1], "a": {"y": 1, "x": 2}})
    k2 = parse_cache.build_cache_key("cad.parse_facts", src, "v1", {"a": {"x": 2, "y": 1}, "b": (2, 1)})
    assert k1 == k2
    assert len(k1) == 64

    # Parser version or option change invalidates key.
    assert parse_cache.build_cache_key("cad.parse_facts", src, "v2", {"a": {"x": 2, "y": 1}, "b": [2, 1]}) != k1
    assert parse_cache.build_cache_key("cad.parse_facts", src, "v1", {"a": {"x": 3, "y": 1}, "b": [2, 1]}) != k1

    with pytest.raises(ValueError):
        parse_cache.build_cache_key("../escape", src, "v1")
    with pytest.raises(ValueError):
        parse_cache.build_cache_key("cad.parse_facts", src, "v1", {"x": float("nan")})


def test_content_hasher_stat_hit_and_move_invariance(tmp_path: Path):
    hasher = parse_cache.ContentHasher()
    f1 = tmp_path / "dir_a" / "client_secret_drawing.dxf"
    f1.parent.mkdir()
    f1.write_bytes(b"hello world drawing bytes")

    h1 = hasher.hash_file(f1)
    assert len(hasher) == 1

    # Second call hits stat table without changing hash.
    assert hasher.hash_file(f1) == h1

    # Moving / renaming preserves identical content SHA-256 -> cache hit across moves.
    f2 = tmp_path / "dir_b" / "renamed.dxf"
    f2.parent.mkdir()
    shutil.copyfile(f1, f2)
    assert hasher.hash_file(f2) == h1

    # Editing content changes hash.
    # Same length on purpose, so only the timestamp tells them apart.  Windows' clock can hand
    # two writes this close together the same one, so the later edit is dated a second later.
    edited_at = f1.stat().st_mtime_ns + 1_000_000_000
    f1.write_bytes(b"modified drawing bytes!!!")
    os.utime(f1, ns=(edited_at, edited_at))
    assert hasher.hash_file(f1) != h1


# ── Kill switch & encrypted PDF bypass ────────────────────────────────────────


def test_parse_cache_on_by_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(parse_cache.PARSE_CACHE_ENV, raising=False)
    parse_cache.set_parse_cache_enabled(None)
    assert parse_cache.DEFAULT_ENABLED is True
    assert parse_cache.parse_cache_enabled() is True
    for off_val in ("0", "false", "off", "no", "OFF"):
        monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, off_val)
        assert parse_cache.parse_cache_enabled() is False
    for on_val in ("1", "true", "on", "yes", "ON"):
        monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, on_val)
        assert parse_cache.parse_cache_enabled() is True


def test_env_kill_switch_bypasses_l1_and_l2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    cache = parse_cache.SharedParseCache(root=tmp_path / "parse-v1")
    key = cache.make_key("pdf.doc_kinds", "b" * 64, "v1", {})

    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")
    assert parse_cache.parse_cache_enabled() is False

    calls = 0

    def builder():
        nonlocal calls
        calls += 1
        return {"pages": calls}

    assert cache.get_or_build_json(key, builder, namespace="pdf.doc_kinds") == {"pages": 1}
    assert cache.get_or_build_json(key, builder, namespace="pdf.doc_kinds") == {"pages": 2}
    assert not (tmp_path / "parse-v1").exists()

    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
    assert parse_cache.parse_cache_enabled() is True
    assert cache.get_or_build_json(key, builder, namespace="pdf.doc_kinds") == {"pages": 3}
    assert cache.get_or_build_json(key, builder, namespace="pdf.doc_kinds") == {"pages": 3}
    assert (tmp_path / "parse-v1" / "index.db").is_file()


def test_allow_disk_cache_false_never_writes_to_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Encrypted PDFs use allow_disk_cache=False: L1 works, L2 stays completely empty."""
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")  # cache defaults off on main; these exercise it on
    root = tmp_path / "parse-v1"
    cache = parse_cache.SharedParseCache(root=root)
    key = cache.make_key("pdf.page_extract", "c" * 64, "v1", {"page_index": 0})

    built = 0

    def build_json():
        nonlocal built
        built += 1
        return {"rows": ["secret unlocked text"]}

    assert cache.get_or_build_json(key, build_json, namespace="pdf.page_extract", allow_disk_cache=False) == {
        "rows": ["secret unlocked text"]
    }
    assert cache.get_or_build_json(key, build_json, namespace="pdf.page_extract", allow_disk_cache=False) == {
        "rows": ["secret unlocked text"]
    }
    assert built == 1
    assert not root.exists()

    src_blob = tmp_path / "unlocked.docx"
    src_blob.write_bytes(b"unlocked docx content")
    blob_key = cache.make_key("pdf.word_docx", "c" * 64, "v1", {})
    out = cache.get_or_build_blob_file(
        blob_key,
        lambda: src_blob,
        namespace="pdf.word_docx",
        ext="docx",
        allow_disk_cache=False,
    )
    assert out == src_blob
    assert not root.exists()


# ── Serialization (.json.zlib & .cadpack) ─────────────────────────────────────


def test_cadpack_roundtrip_and_l1_mutation_isolation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")  # cache defaults off on main; these exercise it on
    cache = parse_cache.SharedParseCache(root=tmp_path / "parse-v1")
    key = cache.make_key("cad.parse_facts", "d" * 64, "v1", {})
    header = {"encoding": "utf-8", "containers": {"layers": ["0", "TEXT"]}}
    arrays = {
        "solid": array.array("d", [0.0, 1.5, -2.25, 100.125]),
        "curves": array.array("d", [3.141592653589793, 2.718281828459045]),
    }

    assert cad_parse_cache.put_cadpack(cache, key, header, arrays, namespace="cad.parse_facts")

    # Mutate caller's copies after put -> L1 must remain untouched.
    header["containers"]["layers"].append("MUTATED")
    arrays["solid"][0] = 999.0

    got_h, got_a = cad_parse_cache.get_cadpack(cache, key)  # type: ignore[misc]
    assert got_h["containers"]["layers"] == ["0", "TEXT"]
    assert list(got_a["solid"]) == [0.0, 1.5, -2.25, 100.125]
    assert list(got_a["curves"]) == [3.141592653589793, 2.718281828459045]

    # Clear L1 and reload from L2 disk.
    cache.clear_memory()
    got_h2, got_a2 = cad_parse_cache.get_cadpack(cache, key)  # type: ignore[misc]
    assert got_h2 == {"encoding": "utf-8", "containers": {"layers": ["0", "TEXT"]}}
    assert list(got_a2["solid"]) == [0.0, 1.5, -2.25, 100.125]


# ── Multi-thread SingleFlight & concurrency races ─────────────────────────────


def test_multithread_singleflight_deduplicates_and_isolates_results(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")  # cache defaults off on main; these exercise it on
    cache = parse_cache.SharedParseCache(root=tmp_path / "parse-v1")
    key = cache.make_key("word.parse_facts", "e" * 64, "v1", {})
    entered = threading.Event()
    release = threading.Event()
    build_count = 0
    build_lock = threading.Lock()

    def slow_builder():
        nonlocal build_count
        with build_lock:
            build_count += 1
        entered.set()
        release.wait(timeout=5.0)
        return {"segments": ["a", "b"]}

    results: list[dict[str, list[str]]] = []
    errors: list[BaseException] = []
    res_lock = threading.Lock()

    def worker(idx: int):
        try:
            value = cache.get_or_build_json(key, slow_builder, namespace="word.parse_facts")
            value["segments"].append(f"mut-{idx}")
            with res_lock:
                results.append(value)
        except BaseException as exc:  # noqa: BLE001
            with res_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    assert entered.wait(timeout=5.0)
    time.sleep(0.05)
    release.set()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert build_count == 1
    assert len(results) == 12
    # Each caller got an isolated copy; L1 still holds the unmutated original.
    assert cache.get_json(key) == {"segments": ["a", "b"]}


def test_singleflight_should_stop_unblocks_waiter_and_leader_cancel_recovers():
    sf = parse_cache.SingleFlight(poll_interval=0.01)
    leader_started = threading.Event()
    leader_release = threading.Event()
    stop_waiter = threading.Event()

    def leader_fn():
        leader_started.set()
        leader_release.wait(timeout=5.0)
        return "ok"

    leader_out: list[str] = []
    t_leader = threading.Thread(target=lambda: leader_out.append(sf.do("k1", leader_fn)))
    t_leader.start()
    assert leader_started.wait(timeout=2.0)

    waiter_exc: list[BaseException] = []

    def waiter_fn():
        try:
            sf.do("k1", lambda: "never", should_stop=stop_waiter.is_set)
        except BaseException as exc:  # noqa: BLE001
            waiter_exc.append(exc)

    t_waiter = threading.Thread(target=waiter_fn)
    t_waiter.start()
    time.sleep(0.03)
    stop_waiter.set()
    t_waiter.join(timeout=2.0)
    assert len(waiter_exc) == 1
    assert isinstance(waiter_exc[0], parse_cache.SingleFlightCancelled)

    leader_release.set()
    t_leader.join(timeout=2.0)
    assert leader_out == ["ok"]

    # If the leader itself raises SingleFlightCancelled, a non-cancelled waiter retries and succeeds.
    cancel_started = threading.Event()
    cancel_go = threading.Event()

    def cancelling_leader():
        cancel_started.set()
        cancel_go.wait(timeout=5.0)
        raise parse_cache.SingleFlightCancelled("leader stopped")

    leader2_exc: list[BaseException] = []
    t_l2 = threading.Thread(
        target=lambda: _capture_exc(leader2_exc, lambda: sf.do("k2", cancelling_leader))
    )
    t_l2.start()
    assert cancel_started.wait(timeout=2.0)

    waiter2_out: list[str] = []
    t_w2 = threading.Thread(target=lambda: waiter2_out.append(sf.do("k2", lambda: "recovered")))
    t_w2.start()
    time.sleep(0.03)
    cancel_go.set()
    t_l2.join(timeout=2.0)
    t_w2.join(timeout=2.0)
    assert len(leader2_exc) == 1 and isinstance(leader2_exc[0], parse_cache.SingleFlightCancelled)
    assert waiter2_out == ["recovered"]


def _capture_exc(sink: list[BaseException], fn) -> None:
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001
        sink.append(exc)


# ── Multi-process atomic blob + SQLite WAL + prune race ───────────────────────


def test_multiprocess_atomic_blob_and_prune_race(tmp_path: Path):
    root = tmp_path / "parse-v1"
    shared_key = parse_cache.build_cache_key("cad.parse_facts", "f" * 64, "v1", {})
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=4) as pool:
        results = pool.starmap(
            _mp_worker_race,
            [(str(root), wid, shared_key, 12) for wid in range(4)],
        )

    assert all(r["writes_ok"] > 0 and r["reads_ok"] > 0 for r in results)
    # No lingering .part temp files should remain after clean exits.
    part_files = list(root.rglob("*.part"))
    assert part_files == []

    # Shared entry is intact and decodable.
    store = parse_cache.DiskParseStore(root=root)
    raw = store.get_bytes(shared_key, expected_tier=parse_cache.TIER_A)
    assert raw is not None
    assert parse_cache.decode_json_zlib(raw) == {"shared": True, "marker": "ok" * 200}


# ── L1 & L2 LRU / TTL eviction & orphan cleanup ───────────────────────────────


def test_l1_light_and_heavy_eviction_and_idle_ttl():
    now = [1000.0]
    mem = parse_cache.ProcessParseMemoryCache(
        light_max_bytes=100,
        light_max_entries=3,
        light_max_entry_bytes=60,
        heavy_max_bytes=200,
        heavy_max_entries=2,
        heavy_idle_ttl_seconds=600.0,
        clock=lambda: now[0],
    )

    # Light LRU + byte limit + entry limit.
    assert mem.put_light("a", 1, size_bytes=40)
    assert mem.put_light("b", 2, size_bytes=40)
    assert mem.get_light("a") == 1  # 'a' becomes MRU
    assert mem.put_light("c", 3, size_bytes=40)  # evicts 'b'
    assert mem.get_light("b") is None
    assert mem.get_light("a") == 1
    assert mem.get_light("c") == 3
    assert not mem.put_light("too_big", 9, size_bytes=70)

    # Heavy slot: oversized drawing skipped cleanly (no OOM).
    assert not mem.put_heavy("bat6", ("huge",), size_bytes=300)
    assert mem.put_heavy("d1", ("r1",), size_bytes=120)
    assert mem.put_heavy("d2", ("r2",), size_bytes=120)  # evicts d1 to stay <= 200
    assert mem.get_heavy("d1") is None
    assert mem.get_heavy("d2") == ("r2",)

    # 10-minute idle TTL releases heavy drawing automatically.
    now[0] += 601.0
    assert mem.get_heavy("d2") is None
    assert mem.stats()["heavy_entries"] == 0


def test_l2_tiered_lru_ttl_total_cap_and_orphan_sweep(tmp_path: Path):
    now = [10_000.0]
    root = tmp_path / "parse-v1"
    store = parse_cache.DiskParseStore(
        root=root,
        tier_a_max_bytes=250,
        tier_a_max_entry_bytes=200,
        tier_a_ttl_seconds=30 * 86400,
        tier_b_max_bytes=400,
        tier_b_max_entry_bytes=300,
        tier_b_ttl_seconds=14 * 86400,
        total_max_bytes=500,
        low_disk_check_min_entry_bytes=10 * 1024 * 1024,
        touch_throttle_seconds=60.0,
        orphan_part_max_age_seconds=3600.0,
        orphan_blob_grace_seconds=60.0,
        clock=lambda: now[0],
    )

    ka1 = parse_cache.build_cache_key("cad.parse_facts", "1" * 64, "v1")
    ka2 = parse_cache.build_cache_key("cad.parse_facts", "2" * 64, "v1")
    ka3 = parse_cache.build_cache_key("cad.parse_facts", "3" * 64, "v1")
    kb1 = parse_cache.build_cache_key("cad.dxf_convert", "4" * 64, "v1")
    kb2 = parse_cache.build_cache_key("cad.dxf_convert", "5" * 64, "v1")

    assert store.put_bytes(ka1, namespace="cad.parse_facts", tier=parse_cache.TIER_A, ext="json.zlib", data=b"a" * 100)
    now[0] += 10
    assert store.put_bytes(ka2, namespace="cad.parse_facts", tier=parse_cache.TIER_A, ext="json.zlib", data=b"b" * 100)
    # Touch ka1 after >60s throttle so ka1 becomes newer than ka2.
    now[0] += 70
    assert store.get_bytes(ka1) == b"a" * 100

    # Putting ka3 pushes Tier A to 300 > 250 -> evicts ka2 (oldest in Tier A), keeps ka1 and ka3.
    now[0] += 10
    assert store.put_bytes(ka3, namespace="cad.parse_facts", tier=parse_cache.TIER_A, ext="json.zlib", data=b"c" * 100)
    assert store.get_bytes(ka2) is None
    assert store.get_bytes(ka1) == b"a" * 100
    assert store.get_bytes(ka3) == b"c" * 100

    # Tier B writes up to 300 bytes stay within Tier B (400) and total (500 = 200 + 300) without evicting Tier A.
    now[0] += 10
    assert store.put_bytes(kb1, namespace="cad.dxf_convert", tier=parse_cache.TIER_B, ext="dxf", data=b"x" * 180)
    assert store.get_bytes(ka1) == b"a" * 100
    assert store.get_bytes(ka3) == b"c" * 100

    # Pushing total > 500 (200 + 180 + 180 = 560) triggers global LRU cap eviction.
    now[0] += 10
    assert store.put_bytes(kb2, namespace="cad.dxf_convert", tier=parse_cache.TIER_B, ext="dxf", data=b"y" * 180)
    ov = store.overview()
    assert ov["indexed_bytes"] <= 500

    # Orphan .part (>1h old) and orphan unindexed blob (>60s old) are swept; fresh .part is kept.
    old_part = root / "blobs" / "b" / "cad.dxf_convert" / "00" / ".stale.part"
    old_part.parent.mkdir(parents=True, exist_ok=True)
    old_part.write_bytes(b"partial")
    os.utime(old_part, (now[0] - 4000, now[0] - 4000))

    fresh_part = root / "blobs" / "b" / "cad.dxf_convert" / "00" / ".active.part"
    fresh_part.write_bytes(b"in-progress")
    os.utime(fresh_part, (now[0] - 5, now[0] - 5))

    orphan_blob = root / "blobs" / "b" / "cad.dxf_convert" / "00" / ("9" * 64 + ".dxf")
    orphan_blob.write_bytes(b"orphan")
    os.utime(orphan_blob, (now[0] - 120, now[0] - 120))

    stats = store.prune()
    assert stats.orphan_parts_removed == 1
    assert stats.orphan_blobs_removed == 1
    assert not old_part.exists()
    assert not orphan_blob.exists()
    assert fresh_part.exists()

    # Advance 15 days -> Tier B (14d TTL) expires while Tier A (30d TTL) survives.
    now[0] += 15 * 86400
    prune_ttl = store.prune()
    assert prune_ttl.expired_removed >= 1
    assert store.get_bytes(kb2) is None
    # Reading ka3 at day 15 refreshes its last_used_at (past the 60s touch throttle).
    assert store.get_bytes(ka3) == b"c" * 100

    # 20 days after that read (< 30d idle) ka3 is still alive; 31 days idle expires it.
    now[0] += 20 * 86400
    assert store.get_bytes(ka3) == b"c" * 100
    now[0] += 31 * 86400
    assert store.get_bytes(ka3) is None


# ── Corrupt entry & corrupt index self-heal ───────────────────────────────────


def test_corrupt_index_and_corrupt_blobs_self_heal_silently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")  # cache defaults off on main; these exercise it on
    app_data = _isolate_app_data(monkeypatch, tmp_path)
    cache = parse_cache.SharedParseCache(root=app_data / "cache" / "parse-v1")

    # 1. Corrupt json.zlib blob with matching size -> decodes fail -> self-heals to miss.
    k_json = cache.make_key("excel.parse_facts", "1" * 64, "v1")
    assert cache.put_json(k_json, {"sheets": ["Sheet1"]}, namespace="excel.parse_facts")
    blob_json = cache.disk.get_blob_path(k_json)
    assert blob_json is not None
    orig_len = blob_json.stat().st_size
    blob_json.write_bytes(b"!" * orig_len)
    cache.clear_memory()
    assert cache.get_json(k_json) is None
    assert not blob_json.exists()
    assert cache.disk.entry_count() == 0

    # 2. Corrupt cadpack blob -> self-heals cleanly.
    k_cad = cache.make_key("cad.parse_facts", "2" * 64, "v1")
    assert cad_parse_cache.put_cadpack(cache, k_cad, {"enc": "utf-8"}, {"lines": [1.0, 2.0]}, namespace="cad.parse_facts")
    blob_cad = cache.disk.get_blob_path(k_cad)
    assert blob_cad is not None
    blob_cad.write_bytes(b"X" * blob_cad.stat().st_size)
    cache.clear_memory()
    assert cad_parse_cache.get_cadpack(cache, k_cad) is None
    assert not blob_cad.exists()

    # 3. Missing blob file -> self-heals cleanly.
    k_miss = cache.make_key("pdf.doc_kinds", "3" * 64, "v1")
    assert cache.put_json(k_miss, {"pages": 4}, namespace="pdf.doc_kinds")
    blob_miss = cache.disk.get_blob_path(k_miss)
    assert blob_miss is not None
    blob_miss.unlink()
    cache.clear_memory()
    assert cache.get_json(k_miss) is None
    assert cache.disk.entry_count() == 0

    # 4. Corrupt index.db (random bytes) -> rebuilds fresh DB, never raises, never writes recovery.json.
    index_db = cache.root / "index.db"
    index_db.write_bytes(b"not a valid sqlite database file at all")
    assert cache.get_json(k_miss) is None
    assert cache.put_json(k_miss, {"pages": 7}, namespace="pdf.doc_kinds")
    cache.clear_memory()
    assert cache.get_json(k_miss) == {"pages": 7}
    assert not settings_module.RECOVERY_PATH.exists()

    # 5. Incompatible schema_ver -> rebuilds fresh DB silently.
    conn = sqlite3.connect(str(index_db))
    conn.execute("UPDATE cache_meta SET meta_value = '999' WHERE meta_key = 'schema_ver'")
    conn.commit()
    conn.close()
    cache.clear_memory()
    assert cache.get_json(k_miss) is None
    assert cache.put_json(k_miss, {"pages": 9}, namespace="pdf.doc_kinds")


def test_cadpack_decoder_rejects_malformed_inputs():
    good = cad_parse_cache.encode_cadpack({"ok": True}, {"pts": [1.0, 2.0]})
    with pytest.raises(ValueError):
        cad_parse_cache.decode_cadpack(b"BADMAG\x01\x00")
    with pytest.raises(ValueError):
        cad_parse_cache.decode_cadpack(cad_parse_cache.CADPACK_MAGIC + b"\x02\x00" + good[8:])
    with pytest.raises(ValueError):
        cad_parse_cache.decode_cadpack(good[:-2])


# ── Low-disk degrade ──────────────────────────────────────────────────────────


def test_low_disk_protection_skips_large_l2_writes_gracefully(tmp_path: Path):
    free_space = [500 * 1024 * 1024]  # 500 MiB < 2 GiB threshold

    def fake_disk_usage(_path: Path):
        return SimpleNamespace(total=10 * 1024**3, used=9 * 1024**3, free=free_space[0])

    store = parse_cache.DiskParseStore(
        root=tmp_path / "parse-v1",
        low_disk_check_min_entry_bytes=1024,  # trigger check for > 1 KiB
        low_disk_min_free_bytes=2 * 1024**3,
        disk_usage_fn=fake_disk_usage,
    )
    cache = parse_cache.SharedParseCache(disk=store)

    # Small entry (<= threshold) still writes.
    k_small = cache.make_key("pdf.doc_kinds", "a" * 64, "v1")
    assert store.put_bytes(k_small, namespace="pdf.doc_kinds", tier=parse_cache.TIER_A, ext="json.zlib", data=b"x" * 512)

    # Large entry (> threshold) skips L2 gracefully without raising.
    k_large = cache.make_key("cad.dxf_convert", "b" * 64, "v1")
    big_file = tmp_path / "big.dxf"
    big_file.write_bytes(b"0" * 4096)
    assert store.put_file(k_large, namespace="cad.dxf_convert", tier=parse_cache.TIER_B, ext="dxf", source_path=big_file) is None
    assert store.get_blob_path(k_large) is None

    # High-level get_or_build_blob_file still returns the built file path when disk write degrades.
    returned = cache.get_or_build_blob_file(
        k_large,
        lambda: big_file,
        namespace="cad.dxf_convert",
        ext="dxf",
    )
    assert returned == big_file

    # Once free disk space is sufficient (>= max(2 GiB, 3 * size)), write succeeds.
    free_space[0] = 3 * 1024**3
    assert store.put_file(k_large, namespace="cad.dxf_convert", tier=parse_cache.TIER_B, ext="dxf", source_path=big_file) is not None


# ── Windows-style retry & SQLite WAL fallback ─────────────────────────────────


def test_windows_replace_retry_and_in_use_prune_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = tmp_path / "parse-v1"
    store = parse_cache.DiskParseStore(root=root, tier_a_max_bytes=50)

    delays: list[float] = []
    attempts = 0
    real_replace = os.replace

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError(13, "WinError 32: file in use by antivirus/reader")
        return real_replace(src, dst)

    monkeypatch.setattr(parse_cache, "_is_windows", lambda: True)
    monkeypatch.setattr(busy_files, "_is_windows", lambda: True)
    monkeypatch.setattr(busy_files, "_sleep", delays.append)
    monkeypatch.setattr(os, "replace", flaky_replace)

    k1 = parse_cache.build_cache_key("word.parse_facts", "7" * 64, "v1")
    written = store.put_bytes(k1, namespace="word.parse_facts", tier=parse_cache.TIER_A, ext="json.zlib", data=b"z" * 40)
    assert written is not None
    assert attempts == 3
    assert len(delays) == 2
    assert list(root.rglob("*.part")) == []

    # Persistent PermissionError degrades cleanly and cleans up .part file.
    def always_denied(src, dst):
        raise PermissionError(13, "WinError 5: Access is denied")

    monkeypatch.setattr(os, "replace", always_denied)
    k2 = parse_cache.build_cache_key("word.parse_facts", "8" * 64, "v1")
    assert store.put_bytes(k2, namespace="word.parse_facts", tier=parse_cache.TIER_A, ext="json.zlib", data=b"q" * 40) is None
    assert list(root.rglob("*.part")) == []

    # Restore os.replace, simulate locked blob during prune() unlink (Windows reader holding handle).
    monkeypatch.setattr(os, "replace", real_replace)
    # Restore _is_windows=False for fcntl lock on POSIX while simulating PermissionError on unlink.
    monkeypatch.setattr(parse_cache, "_is_windows", lambda: False)
    blob_k1 = store.get_blob_path(k1)
    assert blob_k1 is not None

    real_unlink = Path.unlink
    locked = [True]

    def locked_unlink(self: Path, missing_ok: bool = False):
        if locked[0] and self == blob_k1:
            raise PermissionError(13, "WinError 32: file open in another process")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", locked_unlink)
    # Force expiry by setting TTL to 0.
    store.tier_a_ttl_seconds = 0.0
    stats_locked = store.prune()
    assert stats_locked.skipped_in_use == 1
    assert blob_k1.exists()

    # Once released, next prune deletes both blob and index row.
    locked[0] = False
    stats_released = store.prune()
    assert stats_released.expired_removed >= 1
    assert not blob_k1.exists()
    assert store.entry_count() == 0


def test_atomic_blob_write_passes_o_binary_and_preserves_lf_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Windows os.open() must include O_BINARY so 0x0A bytes are never expanded to CRLF."""
    root = tmp_path / "parse-v1"
    store = parse_cache.DiskParseStore(root=root)

    has_native_o_binary = hasattr(os, "O_BINARY")
    o_binary = getattr(os, "O_BINARY", 0x8000)
    seen_flags: list[int] = []
    real_open = os.open

    def spy_open(path, flags, mode=0o777, *args, **kwargs):
        seen_flags.append(flags)
        actual_flags = flags if has_native_o_binary else (flags & ~o_binary)
        return real_open(path, actual_flags, mode, *args, **kwargs)

    if not has_native_o_binary:
        monkeypatch.setattr(os, "O_BINARY", o_binary, raising=False)
    monkeypatch.setattr(os, "open", spy_open)

    payload = b"\x89PNG\r\n\x1a\nline1\nline2\n\x00\x0a\xff"
    key = parse_cache.build_cache_key("pdf.page_png", "a" * 64, "v1")
    target = store.put_bytes(key, namespace="pdf.page_png", tier=parse_cache.TIER_A, ext="png", data=payload)
    assert target is not None
    assert any(flag & o_binary for flag in seen_flags)
    assert target.read_bytes() == payload
    assert store.get_bytes(key) == payload


def test_sqlite_wal_fallback_works_cleanly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = tmp_path / "parse-v1"
    store = parse_cache.DiskParseStore(root=root)

    class _NoWalConn:
        """Thin proxy that simulates a network filesystem rejecting WAL mode."""

        def __init__(self, inner: sqlite3.Connection) -> None:
            object.__setattr__(self, "_inner", inner)

        def execute(self, sql: str, *args, **kwargs):
            if "journal_mode" in sql.lower():
                raise sqlite3.OperationalError("WAL mode is not supported on this filesystem")
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def __setattr__(self, name: str, value) -> None:
            setattr(self._inner, name, value)

    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: _NoWalConn(real_connect(*a, **kw)))

    key = parse_cache.build_cache_key("pdf.doc_kinds", "9" * 64, "v1")
    assert store.put_bytes(key, namespace="pdf.doc_kinds", tier=parse_cache.TIER_A, ext="json.zlib", data=b"hello")
    assert store.get_bytes(key) == b"hello"
    assert store._wal_fallback_logged is True


def test_is_corrupt_db_error_distinguishes_corruption_from_operational_errors():
    assert parse_cache._is_corrupt_db_error(parse_cache._CorruptIndexError("schema_ver"))
    assert parse_cache._is_corrupt_db_error(sqlite3.DatabaseError("file is not a database"))
    assert parse_cache._is_corrupt_db_error(sqlite3.DatabaseError("database disk image is malformed"))
    assert parse_cache._is_corrupt_db_error(sqlite3.OperationalError("file is not a database"))
    assert parse_cache._is_corrupt_db_error(sqlite3.OperationalError("database disk image is malformed"))

    assert not parse_cache._is_corrupt_db_error(sqlite3.OperationalError("database is locked"))
    assert not parse_cache._is_corrupt_db_error(sqlite3.OperationalError("disk I/O error"))
    assert not parse_cache._is_corrupt_db_error(sqlite3.OperationalError("attempt to write a readonly database"))
    assert not parse_cache._is_corrupt_db_error(sqlite3.OperationalError("database or disk is full"))


def test_locked_index_db_degrades_without_resetting_or_losing_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = tmp_path / "parse-v1"
    store = parse_cache.DiskParseStore(root=root, busy_timeout_ms=50)
    k1 = parse_cache.build_cache_key("cad.parse_facts", "1" * 64, "v1")
    k2 = parse_cache.build_cache_key("cad.parse_facts", "2" * 64, "v1")
    assert store.put_bytes(
        k1,
        namespace="cad.parse_facts",
        tier=parse_cache.TIER_A,
        ext="json.zlib",
        data=b"existing-entry",
    )
    index_db = root / "index.db"
    orig_inode = index_db.stat().st_ino

    reset_calls: list[str] = []
    real_reset = store._reset_corrupt_index

    def spy_reset(r: Path, reason: str) -> None:
        reset_calls.append(reason)
        real_reset(r, reason)

    monkeypatch.setattr(store, "_reset_corrupt_index", spy_reset)

    # Second connection holds an exclusive lock (locking_mode=EXCLUSIVE + BEGIN EXCLUSIVE
    # blocks both reads and writes even in WAL mode).
    blocker = sqlite3.connect(str(index_db), isolation_level=None)
    try:
        blocker.execute("PRAGMA locking_mode = EXCLUSIVE")
        blocker.execute("BEGIN EXCLUSIVE")

        # Lookup and put must degrade cleanly (miss / None) without resetting index.db.
        assert store.get_bytes(k1) is None
        assert (
            store.put_bytes(
                k2,
                namespace="cad.parse_facts",
                tier=parse_cache.TIER_A,
                ext="json.zlib",
                data=b"blocked-entry",
            )
            is None
        )
        assert store.delete(k1) is False
        assert store.prune() == parse_cache.PruneStats()
        assert reset_calls == []
    finally:
        blocker.execute("ROLLBACK")
        blocker.execute("PRAGMA locking_mode = NORMAL")
        blocker.close()

    # index.db was never deleted/rebuilt and still holds all pre-existing rows intact.
    assert index_db.exists()
    assert index_db.stat().st_ino == orig_inode
    assert store.entry_count() == 1
    assert store.get_bytes(k1) == b"existing-entry"


# ── Privacy, POSIX permissions, and diagnostics/feedback isolation ────────────


def test_privacy_permissions_and_bundles_never_include_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")  # cache defaults off on main; these exercise it on
    _isolate_app_data(monkeypatch, tmp_path)
    cache = parse_cache.default_parse_cache()

    sentinel_secret = "CONFIDENTIAL_CLIENT_BRIDGE_PROJECT_998877"
    src_file = tmp_path / "Confidential_Client_Bridge_2026.dxf"
    src_file.write_text(sentinel_secret, encoding="utf-8")

    key, _sha = cache.make_file_key("cad.parse_facts", src_file, "v1", {})
    assert cache.put_json(key, {"text": sentinel_secret}, namespace="cad.parse_facts")

    # Legacy cache directory with sentinel too.
    legacy_dir = cad_parse_cache.legacy_cad_cache_root()
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_file = legacy_dir / "legacy_bridge.dxf"
    legacy_file.write_text(sentinel_secret, encoding="utf-8")

    # 1. index.db and blob filenames never leak client filename, path, or content.
    db_path = cache.root / "index.db"
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute("SELECT * FROM cache_entries").fetchall()
    col_names = [col[0] for col in conn.execute("PRAGMA table_info(cache_entries)").fetchall()]
    conn.close()
    assert len(rows) == 1
    serialized_index = json.dumps({"cols": col_names, "rows": rows}, ensure_ascii=False)
    assert "Confidential_Client_Bridge" not in serialized_index
    assert sentinel_secret not in serialized_index
    assert str(tmp_path) not in serialized_index

    for p in cache.root.rglob("*"):
        assert "Confidential" not in p.name
        assert "Bridge" not in p.name

    # 2. POSIX permissions: dirs 0700, index.db & blobs 0600.
    if os.name != "nt":
        assert stat.S_IMODE(cache.root.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        blob_path = cache.disk.get_blob_path(key)
        assert blob_path is not None
        assert stat.S_IMODE(blob_path.stat().st_mode) == 0o600

    # 3. Diagnostics single-record and history ZIP bundles NEVER include cache/.
    rec_dir = diagnostics.archive_task_diagnostics(
        surface="cad",
        phase="translation",
        task_id="task-privacy-1",
        settings=settings_module.AppSettings(),
        selected_files=[src_file],
        logs=[{"level": "info", "message": "ok"}],
        status="succeeded",
    )
    single_zip, _ = diagnostics.build_diagnostic_zip_bytes(rec_dir)
    hist_zip, _, _ = diagnostics.build_diagnostics_history_zip_bytes()
    for archive_bytes in (single_zip, hist_zip):
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for member in zf.namelist():
                assert "cache/" not in member.replace("\\", "/")
                assert "parse-v1" not in member
                assert "cad-dxf-v1" not in member
                assert sentinel_secret.encode("utf-8") not in zf.read(member)

    # 4. Feedback package NEVER includes cache/.
    draft = feedback.FeedbackDraft(
        category="problem",
        description="Testing feedback isolation from cache",
        include_system=True,
    )
    fb_zip, _meta = feedback.build_package(draft, settings=settings_module.AppSettings())
    with zipfile.ZipFile(io.BytesIO(fb_zip)) as zf:
        for member in zf.namelist():
            assert "cache/" not in member.replace("\\", "/")
            assert "parse-v1" not in member
            assert "cad-dxf-v1" not in member
            assert sentinel_secret.encode("utf-8") not in zf.read(member)

    # 5. Config exports never read or include cache/.
    model_cfg = json.dumps(build_model_config_export_payload(settings_module.AppSettings()), ensure_ascii=False)
    doc_cfg = json.dumps(build_document_config_export_payload(settings_module.AppSettings()), ensure_ascii=False)
    for exported in (model_cfg, doc_cfg):
        assert "parse-v1" not in exported
        assert sentinel_secret not in exported


# ── Maintenance overview, clear("parse_cache"), and reset_all_local_data ──────


def test_maintenance_overview_top_level_parse_cache_and_api_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")  # cache defaults off on main; these exercise it on
    app_data = _isolate_app_data(monkeypatch, tmp_path)
    cache = parse_cache.default_parse_cache()
    src = tmp_path / "sample.docx"
    src.write_bytes(b"docx bytes")
    key, _ = cache.make_file_key("word.parse_facts", src, "v1")
    assert cache.put_json(key, {"paragraphs": 10}, namespace="word.parse_facts")

    # Populate legacy cad-dxf-v1, SOURCE_STATS_MEMO, and _PAGE_KIND_CACHE as well.
    legacy = cad_parse_cache.legacy_cad_cache_root()
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "old.dxf").write_bytes(b"legacy dxf bytes")
    SOURCE_STATS_MEMO.put("word", src, {"units": 10})
    pdf_routes._PAGE_KIND_CACHE[("dummy.pdf", 10, 1)] = pdf_routes.PageKindCounts(text=1)

    overview = maintenance.data_overview()
    # Coordinator decision A: top-level overview["parse_cache"], NOT inside categories.
    category_ids = [item["id"] for item in overview["categories"]]
    assert "parse_cache" not in category_ids
    assert "parse_cache" in overview
    pc = overview["parse_cache"]
    assert pc["id"] == "parse_cache"
    assert pc["clearable"] is True
    assert pc["contains_user_output"] is False
    assert pc["size_bytes"] > 0
    assert pc["entry_count"] >= 2
    assert pc["retention"]["total_max_bytes"] == parse_cache.DEFAULT_TOTAL_MAX_BYTES
    assert "parse_cache" in overview["activity_guarded_categories"]

    # Blocked with 409 when active tasks are running.
    busy_client = TestClient(create_app(task_manager=_FakeTaskManager(active_count=1)))
    blocked = busy_client.post("/api/maintenance/clear", json={"category": "parse_cache"})
    assert blocked.status_code == 409

    # Succeeds when idle and clears L2 parse-v1, legacy cad-dxf-v1, and all L1 memory caches.
    idle_client = TestClient(create_app(task_manager=_FakeTaskManager(active_count=0)))
    cleared = idle_client.post("/api/maintenance/clear", json={"category": "parse_cache"})
    assert cleared.status_code == 200, cleared.text
    body = cleared.json()
    assert body["category"] == "parse_cache"
    assert body["outputs_affected"] is False
    assert body["removed_count"] >= 2

    assert not (app_data / "cache" / "parse-v1").exists()
    assert not legacy.exists()
    assert cache.get_json(key) is None
    assert len(cache.hasher) == 0
    assert SOURCE_STATS_MEMO.get("word", src) is None
    assert pdf_routes._PAGE_KIND_CACHE == {}


def test_reset_all_local_data_removes_parse_v1_and_legacy_cad_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")  # cache defaults off on main; these exercise it on
    app_data = _isolate_app_data(monkeypatch, tmp_path)
    source = tmp_path / "user_source.dwg"
    output = tmp_path / "user_output.dwg"
    source.write_bytes(b"source")
    output.write_bytes(b"output")

    cache = parse_cache.default_parse_cache()
    key = cache.make_key("cad.parse_facts", "a" * 64, "v1")
    assert cache.put_json(key, {"units": 5}, namespace="cad.parse_facts")
    legacy = cad_parse_cache.legacy_cad_cache_root()
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "stale.dxf").write_bytes(b"old dxf")
    SOURCE_STATS_MEMO.put("cad", source, {"units": 5})

    result = maintenance.reset_all_local_data()
    assert result.category == "reset_full"
    assert result.restart_required is True
    assert not (app_data / "cache" / "parse-v1").exists()
    assert not legacy.exists()
    assert cache.get_json(key) is None
    assert SOURCE_STATS_MEMO.get("cad", source) is None
    # User source/output untouched.
    assert source.read_bytes() == b"source"
    assert output.read_bytes() == b"output"


@pytest.mark.parametrize("parse_cache_env", ["0", None, "1"], ids=["disabled", "default_on", "enabled"])
def test_maintenance_finds_and_clears_legacy_cad_cache_without_explicit_cad_import(
    tmp_path: Path,
    parse_cache_env: str | None,
):
    """Fresh subprocess importing only core.maintenance (no CAD modules loaded) must still
    report and clear legacy cache/cad-dxf-v1 under disabled, default-on, and explicit-on modes.
    """
    import subprocess
    import sys

    app_data = tmp_path / "app-data"
    legacy_dir = app_data / "cache" / "cad-dxf-v1"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    payload = b"legacy dxf bytes"
    (legacy_dir / "stale.dxf").write_bytes(payload)

    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["TRANSLATOR_APP_DATA_DIR"] = str(app_data)
    env["PYTHONPATH"] = str(repo_root)
    if parse_cache_env is None:
        env.pop(parse_cache.PARSE_CACHE_ENV, None)
    else:
        env[parse_cache.PARSE_CACHE_ENV] = parse_cache_env

    expected_enabled = parse_cache_env != "0"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from core import maintenance\n"
        "cad_mods = [m for m in sys.modules if m.startswith('core.formats.cad')]\n"
        "assert not cad_mods, f'importing maintenance unexpectedly imported CAD modules: {cad_mods}'\n"
        f"legacy = Path({str(legacy_dir)!r})\n"
        "cleared = maintenance.clear_parse_cache()\n"
        "assert cleared.removed_count >= 1, f'expected removed_count >= 1, got {cleared}'\n"
        "assert not legacy.exists(), 'clear_parse_cache left legacy cad-dxf-v1 behind'\n"
        "legacy.mkdir(parents=True, exist_ok=True)\n"
        "(legacy / 'stale2.dxf').write_bytes(b'legacy dxf 2')\n"
        "maintenance.reset_all_local_data()\n"
        "assert not legacy.exists(), 'reset_all_local_data left legacy cad-dxf-v1 behind'\n"
        "cad_mods_after_clear = [m for m in sys.modules if m.startswith('core.formats.cad')]\n"
        "assert not cad_mods_after_clear, (\n"
        "    f'clear_parse_cache/reset_all_local_data imported CAD modules: {cad_mods_after_clear}'\n"
        ")\n"
        "legacy.mkdir(parents=True, exist_ok=True)\n"
        f"(legacy / 'stale3.dxf').write_bytes({payload!r})\n"
        "overview = maintenance.data_overview()['parse_cache']\n"
        f"assert overview['enabled'] is {expected_enabled!r}, f'unexpected enabled flag: {{overview}}'\n"
        "assert overview['entry_count'] == 1, f'expected 1 legacy entry counted, got {overview}'\n"
        f"assert overview['size_bytes'] == {len(payload)}, f'expected exact legacy size, got {{overview}}'\n"
        "assert 'core.formats.cad.cad_parse_cache' not in sys.modules\n"
        "assert 'core.formats.cad.cad_cache' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


@pytest.mark.parametrize("parse_cache_env", ["0", None, "1"], ids=["disabled", "default_on", "enabled"])
def test_parse_cache_clear_all_clears_legacy_cad_cache_without_cad_import(
    tmp_path: Path,
    parse_cache_env: str | None,
):
    """Fresh subprocess importing only core.parse_cache (no CAD or maintenance imports) must
    still discover and clear legacy cache/cad-dxf-v1 under disabled, default-on, and explicit-on modes.
    """
    import subprocess
    import sys

    app_data = tmp_path / "app-data"
    legacy_dir = app_data / "cache" / "cad-dxf-v1"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "stale.dxf").write_bytes(b"legacy dxf bytes")

    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["TRANSLATOR_APP_DATA_DIR"] = str(app_data)
    env["PYTHONPATH"] = str(repo_root)
    if parse_cache_env is None:
        env.pop(parse_cache.PARSE_CACHE_ENV, None)
    else:
        env[parse_cache.PARSE_CACHE_ENV] = parse_cache_env

    expected_enabled = parse_cache_env != "0"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from core import parse_cache\n"
        "cad_mods = [m for m in sys.modules if m.startswith('core.formats.cad')]\n"
        "assert not cad_mods, f'parse_cache unexpectedly imported CAD modules: {cad_mods}'\n"
        f"assert parse_cache.parse_cache_enabled() is {expected_enabled!r}\n"
        f"legacy = Path({str(legacy_dir)!r})\n"
        "dirs = parse_cache.registered_legacy_cache_dirs()\n"
        "assert legacy in dirs, f'expected {legacy} in {dirs}'\n"
        "removed = parse_cache.clear_all_parse_caches()\n"
        "assert removed >= 1, f'expected removed >= 1, got {removed}'\n"
        "assert not legacy.exists(), 'clear_all_parse_caches left legacy cad-dxf-v1 behind'\n"
        "cad_mods_after = [m for m in sys.modules if m.startswith('core.formats.cad')]\n"
        "assert not cad_mods_after, f'clear_all_parse_caches imported CAD modules: {cad_mods_after}'\n"
    )
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


def test_registered_legacy_cache_dirs_deduplicates_default_and_registered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Default LEGACY_CACHE_DIRNAMES and cad_parse_cache's explicit registration must not double-count."""
    app_data = _isolate_app_data(monkeypatch, tmp_path)
    monkeypatch.setattr(parse_cache, "_legacy_cache_dirs", dict(parse_cache._legacy_cache_dirs))

    assert cad_parse_cache.LEGACY_CAD_CACHE_DIRNAME == "cad-dxf-v1"
    assert cad_parse_cache.LEGACY_CAD_CACHE_DIRNAME in parse_cache.LEGACY_CACHE_DIRNAMES

    cad_parse_cache.ensure_legacy_cache_dir_registered()
    expected_legacy = cad_parse_cache.legacy_cad_cache_root()
    dirs = parse_cache.registered_legacy_cache_dirs()
    assert dirs.count(expected_legacy) == 1

    expected_legacy.mkdir(parents=True, exist_ok=True)
    payload = b"0123456789abcdef"
    (expected_legacy / "only_one.dxf").write_bytes(payload)
    pc = maintenance.data_overview()["parse_cache"]
    assert pc["size_bytes"] == len(payload)
    assert pc["count"] == 1
    assert pc["entry_count"] == 1

    extra_dir = app_data / "cache" / "legacy-extra-v0"
    parse_cache.register_legacy_cache_dir(lambda: extra_dir)
    dirs_with_extra = parse_cache.registered_legacy_cache_dirs()
    assert dirs_with_extra == [expected_legacy, extra_dir]
