"""Unified parse-cache entry points: get_or_compute, get_or_build_file_copy, disk policy, task_scope."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from app_meta import APP_VERSION
from core import parse_cache
from core.parse_cache import SharedParseCache


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path / "app-data"))
    monkeypatch.setattr(parse_cache, "_disk_policies", {})
    parse_cache.set_parse_cache_enabled(True)
    yield
    parse_cache.set_parse_cache_enabled(None)


def _source(tmp_path: Path, name: str = "doc.txt", data: bytes = b"hello") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


class _Counter:
    def __init__(self, value=None):
        self.calls = 0
        self.value = value if value is not None else {"rows": [1, 2, 3]}

    def __call__(self):
        self.calls += 1
        return self.value


def _copy_builder(payload: bytes, meta=None):
    calls: list[Path] = []

    def build(dest: Path):
        calls.append(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return meta if meta is not None else {"fidelity": "high"}

    return build, calls


# ── switch off: nothing but compute/build ─────────────────────────────────────


def test_switch_off_bypasses_everything(tmp_path: Path):
    parse_cache.set_parse_cache_enabled(False)
    probes: list[Path] = []
    parse_cache.register_disk_policy([".txt"], lambda p: probes.append(p) or True)
    cache = SharedParseCache(root=tmp_path / "cache")
    missing = tmp_path / "does-not-exist.txt"  # would raise if hashed

    compute = _Counter()
    assert cache.get_or_compute("t.facts", missing, "v1", {}, compute) == {"rows": [1, 2, 3]}
    assert cache.get_or_compute("t.facts", missing, "v1", {}, compute) == {"rows": [1, 2, 3]}
    assert compute.calls == 2

    build, calls = _copy_builder(b"out")
    dest = tmp_path / "out.bin"
    assert cache.get_or_build_file_copy("t.conv", missing, "v1", {}, dest, build, ext="bin") == (
        False,
        {"fidelity": "high"},
    )
    assert len(calls) == 1 and dest.read_bytes() == b"out"

    assert parse_cache.disk_cache_allowed(missing) is True
    assert probes == []
    assert not (tmp_path / "cache").exists()
    assert len(cache.hasher) == 0


# ── get_or_compute ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("replacement", [b"", b"world"])
def test_changed_source_does_not_poison_other_file(tmp_path: Path, replacement: bytes):
    root = tmp_path / "cache"
    cache = SharedParseCache(root=root)
    source = _source(tmp_path, "a.txt")
    other = _source(tmp_path, "b.txt")

    def parse_during_save():
        before = source.stat()
        source.write_bytes(replacement)
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        return source.read_text().splitlines()

    assert cache.get_or_compute("t.facts", source, "v1", {}, parse_during_save) == replacement.decode().splitlines()
    fresh = SharedParseCache(root=root)
    assert fresh.get_or_compute("t.facts", other, "v1", {}, lambda: other.read_text().splitlines()) == ["hello"]
    assert cache.get_or_compute("t.facts", other, "v1", {}, lambda: other.read_text().splitlines()) == ["hello"]


def test_changed_conversion_source_does_not_poison_other_file(tmp_path: Path):
    root = tmp_path / "cache"
    source = _source(tmp_path, "a.txt")
    other = _source(tmp_path, "b.txt")
    dest = tmp_path / "converted.bin"

    def convert_during_save(target: Path):
        source.write_bytes(b"")
        target.write_bytes(source.read_bytes())
        return {"size": 0}

    SharedParseCache(root=root).get_or_build_file_copy(
        "t.conv", source, "v1", {}, dest, convert_during_save, ext="bin"
    )
    build, _ = _copy_builder(other.read_bytes())
    hit, _ = SharedParseCache(root=root).get_or_build_file_copy("t.conv", other, "v1", {}, dest, build, ext="bin")
    assert not hit
    assert dest.read_bytes() == b"hello"


def test_get_or_compute_hits_memory_then_disk(tmp_path: Path):
    src = _source(tmp_path)
    root = tmp_path / "cache"
    cache = SharedParseCache(root=root)
    compute = _Counter()

    first = cache.get_or_compute("t.facts", src, "v1", {"a": 1}, compute)
    first["rows"].append(99)  # caller mutation must not reach the cache
    assert cache.get_or_compute("t.facts", src, "v1", {"a": 1}, compute) == {"rows": [1, 2, 3]}
    assert compute.calls == 1
    assert cache.disk_entry_count() == 1

    fresh = SharedParseCache(root=root)
    assert fresh.get_or_compute("t.facts", src, "v1", {"a": 1}, compute) == {"rows": [1, 2, 3]}
    assert compute.calls == 1
    cache.get_or_compute("t.facts", src, "v2", {"a": 1}, compute)
    assert compute.calls == 2


def test_get_or_compute_encode_decode_and_bad_entry(tmp_path: Path):
    src = _source(tmp_path)
    cache = SharedParseCache(root=tmp_path / "cache")
    compute = _Counter(value=(1, 2))

    def encode(value):
        return {"items": list(value)}

    def decode(data):
        return tuple(data["items"])

    assert cache.get_or_compute("t.facts", src, "v1", {}, compute, encode=encode, decode=decode) == (1, 2)
    assert cache.get_or_compute("t.facts", src, "v1", {}, compute, encode=encode, decode=decode) == (1, 2)
    assert compute.calls == 1

    def bad_decode(data):
        return data["missing"]

    compute.value = {"missing": "ok"}
    assert cache.get_or_compute("t.facts", src, "v1", {}, compute, decode=bad_decode) == {"missing": "ok"}
    assert compute.calls == 2  # bad entry dropped, recomputed
    assert cache.get_or_compute("t.facts", src, "v1", {}, compute, decode=bad_decode) == "ok"
    assert compute.calls == 2


def test_get_or_compute_cacheable_false_is_not_stored_or_served(tmp_path: Path):
    src = _source(tmp_path)
    cache = SharedParseCache(root=tmp_path / "cache")
    compute = _Counter(value={"complete": False, "rows": []})

    def is_complete(val) -> bool:
        return isinstance(val, dict) and bool(val.get("complete"))

    # Incomplete results are returned to caller but never stored in L1 or L2.
    assert cache.get_or_compute("t.facts", src, "v1", {}, compute, cacheable=is_complete) == {
        "complete": False,
        "rows": [],
    }
    assert cache.get_or_compute("t.facts", src, "v1", {}, compute, cacheable=is_complete) == {
        "complete": False,
        "rows": [],
    }
    assert compute.calls == 2
    assert cache.disk_entry_count() == 0
    assert cache.memory.stats()["light_entries"] == 0

    # An older incomplete entry already on disk is dropped and recomputed.
    cache.get_or_compute("t.facts", src, "v1", {}, _Counter(value={"complete": False}))
    assert cache.disk_entry_count() == 1
    compute.value = {"complete": True, "rows": [42]}
    assert cache.get_or_compute("t.facts", src, "v1", {}, compute, cacheable=is_complete) == {
        "complete": True,
        "rows": [42],
    }
    assert compute.calls == 3
    assert cache.get_or_compute("t.facts", src, "v1", {}, compute, cacheable=is_complete) == {
        "complete": True,
        "rows": [42],
    }
    assert compute.calls == 3


def test_get_or_compute_sha_needs_explicit_disk_flag(tmp_path: Path):
    cache = SharedParseCache(root=tmp_path / "cache")
    sha = "ab" * 32
    with pytest.raises(ValueError):
        cache.get_or_compute("t.facts", sha, "v1", {}, _Counter())
    compute = _Counter()
    cache.get_or_compute("t.facts", sha, "v1", {}, compute, allow_disk_cache=True)
    cache.get_or_compute("t.facts", sha, "v1", {}, compute, allow_disk_cache=True)
    assert compute.calls == 1


# ── disk policy + task_scope ──────────────────────────────────────────────────


def test_disk_policy_registry_and_probe_errors(tmp_path: Path):
    locked = _source(tmp_path, "locked.SEC")
    plain = _source(tmp_path, "plain.txt")
    parse_cache.register_disk_policy(["sec"], lambda p: p.name.startswith("locked"))
    assert parse_cache.disk_cache_allowed(locked) is False
    assert parse_cache.disk_cache_allowed(plain) is True  # no policy for .txt

    def broken(_path: Path) -> bool:
        raise RuntimeError("probe failed")

    parse_cache.register_disk_policy([".txt"], broken)
    assert parse_cache.disk_cache_allowed(plain) is False  # unknown → keep off disk


def test_disk_denied_lives_in_l1_only_inside_task_scope(tmp_path: Path):
    src = _source(tmp_path, "secret.sec")
    parse_cache.register_disk_policy([".sec"], lambda _p: True)
    root = tmp_path / "cache"
    cache = SharedParseCache(root=root)
    compute = _Counter()

    cache.get_or_compute("t.facts", src, "v1", {}, compute)
    cache.get_or_compute("t.facts", src, "v1", {}, compute)
    assert compute.calls == 2  # no scope → not kept at all

    with parse_cache.task_scope():
        cache.get_or_compute("t.facts", src, "v1", {}, compute)
        cache.get_or_compute("t.facts", src, "v1", {}, compute)
        assert compute.calls == 3
        assert cache.memory.stats()["light_entries"] == 1
    assert cache.memory.stats()["light_entries"] == 0
    cache.get_or_compute("t.facts", src, "v1", {}, compute)
    assert compute.calls == 4
    assert cache.disk_entry_count() == 0

    build, calls = _copy_builder(b"docx")
    for _ in range(2):
        hit, _meta = cache.get_or_build_file_copy("t.conv", src, "v1", {}, tmp_path / "o.docx", build, ext="docx")
        assert hit is False
    assert len(calls) == 2
    assert cache.disk_entry_count() == 0


def test_task_scope_releases_entries_of_every_cache_instance(tmp_path: Path):
    src = _source(tmp_path, "secret.sec")
    parse_cache.register_disk_policy([".sec"], lambda _p: True)
    a = SharedParseCache(root=tmp_path / "a")
    b = SharedParseCache(root=tmp_path / "b")
    with parse_cache.task_scope():
        a.get_or_compute("t.facts", src, "v1", {}, _Counter())
        b.get_or_compute("t.facts", src, "v1", {}, _Counter())
        assert a.memory.stats()["light_entries"] == 1 == b.memory.stats()["light_entries"]
    assert a.memory.stats()["light_entries"] == 0 == b.memory.stats()["light_entries"]


# ── get_or_build_file_copy ────────────────────────────────────────────────────


def test_file_copy_miss_then_hit_gives_own_copy(tmp_path: Path):
    src = _source(tmp_path, "a.doc")
    cache = SharedParseCache(root=tmp_path / "cache")
    build, calls = _copy_builder(b"converted", {"fidelity": "high"})

    first = tmp_path / "w1" / "a.docx"
    assert cache.get_or_build_file_copy("t.conv", src, "v1", {}, first, build, ext="docx") == (
        False,
        {"fidelity": "high"},
    )
    second = tmp_path / "w2" / "a.docx"
    assert cache.get_or_build_file_copy("t.conv", src, "v1", {}, second, build, ext="docx") == (
        True,
        {"fidelity": "high"},
    )
    assert len(calls) == 1
    assert second.read_bytes() == b"converted"
    second.write_bytes(b"edited by caller")
    third = tmp_path / "w3" / "a.docx"
    cache.get_or_build_file_copy("t.conv", src, "v1", {}, third, build, ext="docx")
    assert third.read_bytes() == b"converted"


def test_file_copy_cacheable_false_is_never_stored_or_served(tmp_path: Path):
    src = _source(tmp_path, "a.xls")
    cache = SharedParseCache(root=tmp_path / "cache")

    def good(meta) -> bool:
        return meta.get("mode") != "compatibility_fallback"

    build, calls = _copy_builder(b"values only", {"mode": "compatibility_fallback"})
    for _ in range(2):
        hit, meta = cache.get_or_build_file_copy(
            "t.conv", src, "v1", {}, tmp_path / "o.xlsx", build, ext="xlsx", cacheable=good
        )
        assert hit is False and meta == {"mode": "compatibility_fallback"}
    assert len(calls) == 2
    assert cache.disk_entry_count() == 0

    # An older stored entry the predicate now rejects is ignored too.
    store_build, _ = _copy_builder(b"old", {"mode": "compatibility_fallback"})
    cache.get_or_build_file_copy("t.conv", src, "v2", {}, tmp_path / "x.xlsx", store_build, ext="xlsx")
    hit, _meta = cache.get_or_build_file_copy(
        "t.conv", src, "v2", {}, tmp_path / "y.xlsx", build, ext="xlsx", cacheable=good
    )
    assert hit is False


def test_file_copy_validate_failure_drops_entry(tmp_path: Path):
    src = _source(tmp_path, "a.ppt")
    cache = SharedParseCache(root=tmp_path / "cache")
    build, calls = _copy_builder(b"PK-ok")
    cache.get_or_build_file_copy("t.conv", src, "v1", {}, tmp_path / "o.pptx", build, ext="pptx")
    assert cache.disk_entry_count() == 2  # blob + meta

    hit, _meta = cache.get_or_build_file_copy(
        "t.conv", src, "v1", {}, tmp_path / "p.pptx", build, ext="pptx", validate=lambda p: False
    )
    assert hit is False and len(calls) == 2
    assert cache.disk_entry_count() == 0


def test_file_copy_cache_write_error_still_returns_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src = _source(tmp_path, "a.dwg")
    cache = SharedParseCache(root=tmp_path / "cache")

    def broken_put(*_args, **_kwargs):
        raise PermissionError("cache dir is read-only")

    monkeypatch.setattr(cache, "put_blob_file", broken_put)
    build, calls = _copy_builder(b"dxf", {"ok": True})
    dest = tmp_path / "o.dxf"
    assert cache.get_or_build_file_copy("t.conv", src, "v1", {}, dest, build, ext="dxf") == (False, {"ok": True})
    assert dest.read_bytes() == b"dxf" and len(calls) == 1


class _TaskStopped(Exception):
    pass


def test_leader_stop_makes_waiter_build_for_itself(tmp_path: Path):
    src = _source(tmp_path, "a.dwg")
    cache = SharedParseCache(root=tmp_path / "cache")
    leader_started = threading.Event()
    release_leader = threading.Event()
    waiter_builds: list[Path] = []
    results: dict[str, object] = {}

    def leader_build(dest: Path):
        leader_started.set()
        release_leader.wait(5)
        raise _TaskStopped("task A stopped by user")

    def waiter_build(dest: Path):
        waiter_builds.append(dest)
        dest.write_bytes(b"dxf-b")
        return {"by": "b"}

    def run_leader():
        try:
            cache.get_or_build_file_copy(
                "t.conv", src, "v1", {}, tmp_path / "a.dxf", leader_build, ext="dxf", stop_errors=(_TaskStopped,)
            )
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            results["leader"] = exc

    def run_waiter():
        results["waiter"] = cache.get_or_build_file_copy(
            "t.conv", src, "v1", {}, tmp_path / "b.dxf", waiter_build, ext="dxf", stop_errors=(_TaskStopped,)
        )

    leader = threading.Thread(target=run_leader)
    leader.start()
    assert leader_started.wait(5)
    waiter = threading.Thread(target=run_waiter)
    waiter.start()
    time.sleep(0.3)  # waiter is now parked on the leader's flight
    release_leader.set()
    leader.join(5)
    waiter.join(5)

    assert isinstance(results["leader"], _TaskStopped)  # leader sees its own stop error
    assert results["waiter"] == (False, {"by": "b"})  # waiter was not stopped, rebuilt itself
    assert len(waiter_builds) == 1
    assert (tmp_path / "b.dxf").read_bytes() == b"dxf-b"


def test_concurrent_callers_build_once_each_get_a_copy(tmp_path: Path):
    src = _source(tmp_path, "a.doc")
    cache = SharedParseCache(root=tmp_path / "cache")
    gate = threading.Event()
    calls: list[Path] = []

    def slow_build(dest: Path):
        calls.append(dest)
        gate.wait(5)
        dest.write_bytes(b"docx")
        return {"n": 1}

    out: dict[int, tuple[bool, object]] = {}

    def run(i: int):
        out[i] = cache.get_or_build_file_copy("t.conv", src, "v1", {}, tmp_path / f"{i}.docx", slow_build, ext="docx")

    threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(5)
    assert len(calls) == 1
    assert sorted(hit for hit, _ in out.values()) == [False, True, True, True]
    assert all((tmp_path / f"{i}.docx").read_bytes() == b"docx" for i in range(4))


# ── shared version helpers ────────────────────────────────────────────────────


def test_code_fingerprint_and_parser_version(tmp_path: Path):
    mod_dir = tmp_path / "pkg"
    mod_dir.mkdir()
    (mod_dir / "a.py").write_text("x = 1\n")
    single = tmp_path / "b.py"
    single.write_text("y = 2\n")

    before = parse_cache.code_fingerprint([mod_dir, single])
    assert before == parse_cache.code_fingerprint([mod_dir, str(single)])
    assert len(before) == 16
    (mod_dir / "a.py").write_text("x = 3\n")
    assert parse_cache.code_fingerprint([mod_dir, single]) != before
    assert parse_cache.code_fingerprint([parse_cache]) == parse_cache.code_fingerprint([parse_cache.__file__])
    assert parse_cache.code_fingerprint([tmp_path / "gone.py"]) != parse_cache.code_fingerprint([single])

    ver = parse_cache.parser_version("pdf.word_docx-1", "fitz=1.24", before)
    assert ver == f"pdf.word_docx-1|app={APP_VERSION}|fitz=1.24|{before}"


def test_get_or_compute_cache_write_error_still_returns_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src = _source(tmp_path)
    cache = SharedParseCache(root=tmp_path / "cache")

    def broken_put(*_args, **_kwargs):
        raise PermissionError("cache dir is read-only")

    monkeypatch.setattr(cache, "put_json", broken_put)
    assert cache.get_or_compute("t.facts", src, "v1", {}, _Counter()) == {"rows": [1, 2, 3]}


# ── module memos register their own clear function ────────────────────────────


def test_registered_memory_clearers_run_and_failures_do_not_stop_others(monkeypatch: pytest.MonkeyPatch):
    from core.formats.pdf import pdf_routes
    from core import source_stats

    monkeypatch.setattr(parse_cache, "_memory_cache_clearers", dict(parse_cache._memory_cache_clearers))
    registered = set(parse_cache._memory_cache_clearers)
    assert "core.formats.pdf.pdf_routes._clear_page_kind_cache" in registered
    assert "core.source_stats.SourceStatsMemo.clear" in registered

    calls: list[str] = []

    def broken() -> int:
        calls.append("broken")
        raise RuntimeError("boom")

    def three() -> int:
        calls.append("three")
        return 3

    parse_cache.register_memory_cache_clearer(broken)
    parse_cache.register_memory_cache_clearer(three)
    parse_cache.register_memory_cache_clearer(three)  # same function again: replaced, not doubled
    pdf_routes._PAGE_KIND_CACHE[("x.pdf", 1, 1)] = pdf_routes.PageKindCounts(text=1)
    source_stats.SOURCE_STATS_MEMO.put("word", Path(__file__), {"units": 1})

    assert parse_cache.clear_process_memory_caches() >= 4  # 3 + one page-kind entry
    assert sorted(calls) == ["broken", "three"]
    assert pdf_routes._PAGE_KIND_CACHE == {}
    assert source_stats.SOURCE_STATS_MEMO.get("word", Path(__file__)) is None


def test_mark_disk_denied_is_format_neutral_bounded_and_cleared_with_memory_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    probes: list[Path] = []
    parse_cache.register_disk_policy([".txt"], lambda p: probes.append(p) or False)
    derived = _source(tmp_path, "derived.txt")

    assert parse_cache.disk_cache_allowed(derived) is True
    assert len(probes) == 1

    # Marking the path denied short-circuits before suffix policies, including non-normalized aliases.
    parse_cache.mark_disk_denied(derived)
    assert parse_cache.disk_cache_allowed(derived) is False
    assert parse_cache.disk_cache_allowed(tmp_path / "." / "derived.txt") is False
    assert len(probes) == 1

    # Switch off still returns True immediately without touching policies or denied paths.
    parse_cache.set_parse_cache_enabled(False)
    assert parse_cache.disk_cache_allowed(derived) is True
    parse_cache.set_parse_cache_enabled(True)
    assert parse_cache.disk_cache_allowed(derived) is False

    # Bounded LRU eviction keeps the table capped at _DISK_DENIED_PATHS_MAX.
    parse_cache.clear_process_memory_caches()
    monkeypatch.setattr(parse_cache, "_DISK_DENIED_PATHS_MAX", 3)
    p1 = _source(tmp_path, "p1.txt")
    p2 = _source(tmp_path, "p2.txt")
    p3 = _source(tmp_path, "p3.txt")
    p4 = _source(tmp_path, "p4.txt")
    for p in (p1, p2, p3):
        parse_cache.mark_disk_denied(p)
    # Touch p1 so p2 becomes the least recently used entry.
    assert parse_cache.disk_cache_allowed(p1) is False
    parse_cache.mark_disk_denied(p4)
    assert len(parse_cache._disk_denied_paths) == 3
    assert parse_cache.disk_cache_allowed(p1) is False
    assert parse_cache.disk_cache_allowed(p3) is False
    assert parse_cache.disk_cache_allowed(p4) is False
    assert parse_cache.disk_cache_allowed(p2) is True

    # clear_process_memory_caches() empties the denied-path registry as well.
    removed = parse_cache.clear_process_memory_caches()
    assert removed >= 3
    assert len(parse_cache._disk_denied_paths) == 0
    assert parse_cache.disk_cache_allowed(p4) is True


def test_task_scope_propagates_should_stop_to_singleflight_waiters(tmp_path: Path):
    src = _source(tmp_path, "shared.docx")
    cache = SharedParseCache(root=tmp_path / "cache")
    leader_started = threading.Event()
    release_leader = threading.Event()
    waiter_stop = threading.Event()
    waiter_error: list[BaseException] = []

    def slow_compute():
        leader_started.set()
        release_leader.wait(5)
        return {"ok": True}

    leader = threading.Thread(
        target=lambda: cache.get_or_compute("t.facts", src, "v1", {}, slow_compute)
    )
    leader.start()
    assert leader_started.wait(2)

    def run_waiter():
        with parse_cache.task_scope(should_stop=waiter_stop.is_set):
            try:
                cache.get_or_compute("t.facts", src, "v1", {}, lambda: {"ok": False})
            except BaseException as exc:  # noqa: BLE001 - captured for assertion
                waiter_error.append(exc)

    waiter = threading.Thread(target=run_waiter)
    waiter.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    waiter_stop.set()
    waiter.join(timeout=2)
    elapsed = time.monotonic() - t0
    release_leader.set()
    leader.join(timeout=2)

    assert not waiter.is_alive()
    assert elapsed < 1.0
    assert len(waiter_error) == 1
    assert isinstance(waiter_error[0], parse_cache.SingleFlightCancelled)

    # Exiting task_scope restores the default (None), and file copy waits also observe task_scope.
    src2 = _source(tmp_path, "shared2.doc")
    leader2_started = threading.Event()
    release_leader2 = threading.Event()
    waiter2_stop = threading.Event()
    waiter2_error: list[BaseException] = []

    def slow_file_build(dest: Path):
        leader2_started.set()
        release_leader2.wait(5)
        dest.write_bytes(b"converted")
        return {"ok": True}

    leader2 = threading.Thread(
        target=lambda: cache.get_or_build_file_copy(
            "t.conv", src2, "v1", {}, tmp_path / "l2.docx", slow_file_build, ext="docx"
        )
    )
    leader2.start()
    assert leader2_started.wait(2)

    def run_waiter2():
        with parse_cache.task_scope(should_stop=waiter2_stop.is_set):
            try:
                cache.get_or_build_file_copy(
                    "t.conv",
                    src2,
                    "v1",
                    {},
                    tmp_path / "w2.docx",
                    lambda p: {"ok": False},
                    ext="docx",
                )
            except BaseException as exc:  # noqa: BLE001 - captured for assertion
                waiter2_error.append(exc)

    waiter2 = threading.Thread(target=run_waiter2)
    waiter2.start()
    time.sleep(0.05)
    waiter2_stop.set()
    waiter2.join(timeout=2)
    release_leader2.set()
    leader2.join(timeout=2)

    assert not waiter2.is_alive()
    assert len(waiter2_error) == 1
    assert isinstance(waiter2_error[0], parse_cache.SingleFlightCancelled)


def test_waiter_fallback_respects_should_stop_on_uncacheable_leader(tmp_path: Path):
    src = _source(tmp_path, "degraded.xls")
    cache = SharedParseCache(root=tmp_path / "cache")
    leader_started = threading.Event()
    release_leader = threading.Event()
    waiter_stop = threading.Event()
    waiter_computed = False
    waiter_error: list[BaseException] = []

    def leader_compute():
        leader_started.set()
        release_leader.wait(5)
        # Leader sets waiter_stop right as it returns a non-cacheable result so the waiter
        # wakes up from SingleFlight, misses lookup, and must check should_stop before fallback.
        waiter_stop.set()
        return {"cacheable": False}

    def waiter_compute():
        nonlocal waiter_computed
        waiter_computed = True
        return {"cacheable": True}

    leader = threading.Thread(
        target=lambda: cache.get_or_compute(
            "t.facts",
            src,
            "v1",
            {},
            leader_compute,
            cacheable=lambda v: bool(v.get("cacheable")),
        )
    )
    leader.start()
    assert leader_started.wait(2)

    def run_waiter():
        try:
            cache.get_or_compute(
                "t.facts",
                src,
                "v1",
                {},
                waiter_compute,
                cacheable=lambda v: bool(v.get("cacheable")),
                should_stop=waiter_stop.is_set,
            )
        except BaseException as exc:  # noqa: BLE001 - captured for assertion
            waiter_error.append(exc)

    waiter = threading.Thread(target=run_waiter)
    waiter.start()
    time.sleep(0.05)
    release_leader.set()
    leader.join(timeout=2)
    waiter.join(timeout=2)

    assert not waiter_computed
    assert len(waiter_error) == 1
    assert isinstance(waiter_error[0], parse_cache.SingleFlightCancelled)


def test_parse_cache_does_not_import_its_users():
    source = Path(parse_cache.__file__).read_text(encoding="utf-8")
    assert "core.source_stats" not in source and "pdf_routes" not in source
    assert "office_parse_cache" not in source and "pdf_parse_cache" not in source
