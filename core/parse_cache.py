"""Shared two-tier parse cache (L1 bounded memory + L2 content-addressed disk).

Eliminates repeated format conversions and document parsing across scan, inspect,
preflight, prefetch, translation, retry, and review-rewrite while keeping output
identical.

Design boundaries (item 184):
- L1 (in-process memory): bounded light slot (JSON/facts, 64 MiB / 256 entries)
  and bounded heavy slot (immutable CAD record tuples, min(1.5 GiB, 15% RAM),
  max 2 entries, 10-minute idle TTL), plus in-memory ``stat -> sha256`` lookup.
- L2 (local disk): ``<APP_DATA_DIR>/cache/parse-v1/`` with SQLite WAL index
  (automatic rollback-journal fallback) and atomic content-addressed blobs split
  into Tier A (structured parse facts, 512 MiB / 30d) and Tier B (converted
  binaries and rendered page PNGs, 2 GiB / 14d; total default cap 2.5 GiB).
- Privacy & safety: zero disk ``pickle``, POSIX ``0700``/``0600`` permissions,
  hashed blob names with no source paths or client filenames in ``index.db``,
  ``allow_disk_cache=False`` bypass for encrypted PDFs, and silent self-heal on
  any corrupt index/blob or filesystem/SQLite error.
- Off by default on main: only ``TRANSLATOR_PARSE_CACHE=1`` turns it on
  (``0`` forces off). Switch style (follows ``word_style_cache.py``;
  does not touch ``core/internal_switches.py``).
"""

from __future__ import annotations

import array
import copy
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import sys
import threading
import time
import uuid
import zlib
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Generic, TypeVar

from loguru import logger

from app_meta import APP_VERSION

# ── Kill switch ───────────────────────────────────────────────────────────────

DEFAULT_ENABLED = False
PARSE_CACHE_ENV = "TRANSLATOR_PARSE_CACHE"

_switch_lock = threading.RLock()
_enabled_override: bool | None = None


def parse_cache_enabled() -> bool:
    """Return whether the shared parse cache is currently active."""
    with _switch_lock:
        if _enabled_override is not None:
            return _enabled_override
    raw = os.environ.get(PARSE_CACHE_ENV, "").strip().lower()
    if raw in {"1", "true", "on", "yes"}:
        return True
    if raw in {"0", "false", "off", "no"}:
        return False
    return DEFAULT_ENABLED


def set_parse_cache_enabled(enabled: bool | None) -> None:
    """Force-enable/disable the cache in tests, or pass ``None`` to restore env/default."""
    global _enabled_override
    with _switch_lock:
        _enabled_override = enabled


# ── Constants & Quotas ────────────────────────────────────────────────────────

CACHE_DIRNAME = "parse-v1"
LEGACY_CAD_CACHE_DIRNAME = "cad-dxf-v1"
CACHE_FORMAT_VERSION = 1
INDEX_SCHEMA_VERSION = 1

TIER_A = "a"
TIER_B = "b"
VALID_TIERS = (TIER_A, TIER_B)

TIER_A_MAX_BYTES = 512 * 1024 * 1024  # 512 MiB
TIER_A_MAX_ENTRY_BYTES = 64 * 1024 * 1024  # 64 MiB
TIER_A_TTL_SECONDS = 30 * 24 * 3600  # 30 days

TIER_B_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
TIER_B_MAX_ENTRY_BYTES = 1 * 1024 * 1024 * 1024  # 1 GiB
TIER_B_TTL_SECONDS = 14 * 24 * 3600  # 14 days

DEFAULT_TOTAL_MAX_BYTES = TIER_A_MAX_BYTES + TIER_B_MAX_BYTES  # 2.5 GiB

LOW_DISK_CHECK_MIN_ENTRY_BYTES = 10 * 1024 * 1024  # 10 MiB
LOW_DISK_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
LOW_DISK_ENTRY_MULTIPLIER = 3

TOUCH_THROTTLE_SECONDS = 60.0
ORPHAN_PART_MAX_AGE_SECONDS = 3600.0
ORPHAN_BLOB_GRACE_SECONDS = 60.0
PRUNE_WRITE_INTERVAL = 64

L1_LIGHT_MAX_BYTES = 64 * 1024 * 1024  # 64 MiB
L1_LIGHT_MAX_ENTRIES = 256
L1_LIGHT_MAX_ENTRY_BYTES = 16 * 1024 * 1024  # 16 MiB

L1_HEAVY_CAP_BYTES = int(1.5 * 1024 * 1024 * 1024)  # 1.5 GiB
L1_HEAVY_RAM_FRACTION = 0.15
L1_HEAVY_MAX_ENTRIES = 2
L1_HEAVY_IDLE_TTL_SECONDS = 10 * 60.0  # 10 minutes

_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_COPY_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_HASHER_MAX_ENTRIES = 4096

_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)
_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_EXT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
_KEY_RE = re.compile(r"^[0-9a-f]{64}$")

CADPACK_MAGIC = b"XLTCPK"
CADPACK_VERSION = 1
_CADPACK_MAX_ARRAYS = 256
_CADPACK_MAX_HEADER_BYTES = 64 * 1024 * 1024

_MISSING = object()
T = TypeVar("T")


# ── Dynamic data-dir resolution ───────────────────────────────────────────────


def default_parse_cache_root() -> Path:
    """Resolve ``<APP_DATA_DIR>/cache/parse-v1`` at call time (tracks monkeypatches)."""
    import settings as settings_module

    return Path(settings_module.APP_DATA_DIR) / "cache" / CACHE_DIRNAME


def legacy_cad_cache_root() -> Path:
    """Resolve legacy ``<APP_DATA_DIR>/cache/cad-dxf-v1`` at call time."""
    import settings as settings_module

    return Path(settings_module.APP_DATA_DIR) / "cache" / LEGACY_CAD_CACHE_DIRNAME


# ── Platform & filesystem helpers ─────────────────────────────────────────────


def _is_windows() -> bool:
    return os.name == "nt"


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _chmod_quiet(path: Path, mode: int) -> None:
    if _is_windows():
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:
        logger.debug(f"[解析缓存] 调整权限失败（{path.name}）：{exc!r}")


def _ensure_private_dir(root: Path, target: Path) -> None:
    """Create ``target`` inside ``root`` without traversing symlinks inside the cache."""
    if root.is_symlink():
        raise OSError(f"Parse cache root cannot be a symlink: {root}")
    root.mkdir(parents=True, exist_ok=True)
    _chmod_quiet(root, 0o700)
    resolved_root = root.resolve()
    rel = target.relative_to(root) if target != root else Path()
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise OSError(f"Parse cache subdirectory cannot be a symlink: {current}")
        if not current.exists():
            current.mkdir(exist_ok=True)
            _chmod_quiet(current, 0o700)
    if current.resolve() != resolved_root and resolved_root not in current.resolve().parents:
        raise OSError(f"Parse cache directory escapes root: {target}")


def _replace_file_with_retry(source: Path, target: Path) -> None:
    """Atomically replace ``target`` with ``source``; retries transient Windows locks."""
    for delay in (*_REPLACE_RETRY_DELAYS, None):
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if delay is None or not _is_windows():
                raise
            logger.debug(f"[解析缓存] {target.name} 正被占用，稍后重试换名：{exc!r}")
            _sleep(delay)


def _total_physical_memory_bytes() -> int | None:
    try:
        import psutil

        total = int(psutil.virtual_memory().total)
        if total > 0:
            return total
    except Exception as exc:  # noqa: BLE001 - fallback to OS sysconf
        logger.debug(f"[解析缓存] 通过 psutil 读取物理内存失败：{exc!r}")
    if hasattr(os, "sysconf"):
        try:
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            phys_pages = int(os.sysconf("SC_PHYS_PAGES"))
            if page_size > 0 and phys_pages > 0:
                return page_size * phys_pages
        except (OSError, ValueError) as exc:
            logger.debug(f"[解析缓存] 通过 sysconf 读取物理内存失败：{exc!r}")
    return None


def default_heavy_l1_max_bytes() -> int:
    """Return ``min(1.5 GiB, 15% physical RAM)`` (falls back to 1.5 GiB if unknown)."""
    total_ram = _total_physical_memory_bytes()
    if total_ram is None:
        return L1_HEAVY_CAP_BYTES
    return max(1, min(L1_HEAVY_CAP_BYTES, int(total_ram * L1_HEAVY_RAM_FRACTION)))


# ── Key normalization & validation ────────────────────────────────────────────


def _validate_namespace(namespace: str) -> str:
    ns = str(namespace or "").strip()
    if not _NAMESPACE_RE.match(ns) or ".." in ns:
        raise ValueError(f"Invalid parse cache namespace: {namespace!r}")
    return ns


def _validate_ext(ext: str) -> str:
    cleaned = str(ext or "").strip().lstrip(".").lower()
    if not _EXT_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid parse cache extension: {ext!r}")
    return cleaned


def _validate_key(cache_key: str) -> str:
    key = str(cache_key or "").strip().lower()
    if not _KEY_RE.match(key):
        raise ValueError(f"Invalid parse cache key: {cache_key!r}")
    return key


def normalize_options(value: Any) -> Any:
    """Normalize parse-affecting options into deterministic JSON-compatible primitives."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float in cache options: {value!r}")
        return value
    if isinstance(value, Mapping):
        return {
            str(key): normalize_options(val)
            for key, val in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [normalize_options(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [normalize_options(item) for item in value]
        return sorted(
            normalized,
            key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
        )
    raise TypeError(f"Unsupported option type for parse cache key: {type(value).__name__}")


def build_cache_key(
    namespace: str,
    src_sha256: str,
    parser_ver: str,
    opts: Mapping[str, Any] | None = None,
    *,
    format_version: int = CACHE_FORMAT_VERSION,
) -> str:
    """Build a deterministic 64-char SHA-256 cache key."""
    ns = _validate_namespace(namespace)
    src = str(src_sha256 or "").strip().lower()
    if not src:
        raise ValueError("src_sha256 must be non-empty")
    ver = str(parser_ver or "").strip()
    if not ver:
        raise ValueError("parser_ver must be non-empty")
    payload = {
        "v": int(format_version),
        "ns": ns,
        "src_sha256": src,
        "parser_ver": ver,
        "opts": normalize_options(dict(opts) if opts is not None else {}),
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ── ContentHasher ─────────────────────────────────────────────────────────────


class ContentHasher:
    """In-memory ``(resolved_path, size, mtime_ns, inode) -> sha256`` lookup table.

    Never persists paths to disk. Streams files in 1 MiB chunks on miss and
    re-checks stat after reading so concurrent file edits cannot poison the table.
    """

    def __init__(self, *, max_entries: int = _HASHER_MAX_ENTRIES) -> None:
        self._max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[tuple[str, int, int, int], str] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def hash_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def hash_file(self, path: str | Path) -> str:
        file_path = Path(path)
        before = file_path.stat()
        resolved = str(file_path.resolve())
        stat_key = (resolved, before.st_size, before.st_mtime_ns, before.st_ino)
        with self._lock:
            cached = self._entries.get(stat_key)
            if cached is not None:
                self._entries.move_to_end(stat_key)
                return cached

        digest = hashlib.sha256()
        with file_path.open("rb") as handle:
            while True:
                chunk = handle.read(_HASH_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
        hex_digest = digest.hexdigest()

        try:
            after = file_path.stat()
            stable = (
                after.st_size == before.st_size
                and after.st_mtime_ns == before.st_mtime_ns
                and after.st_ino == before.st_ino
            )
        except OSError as exc:
            logger.debug(f"[解析缓存] 复查文件状态失败，跳过哈希表缓存：{exc!r}")
            stable = False

        if stable:
            with self._lock:
                self._entries[stat_key] = hex_digest
                self._entries.move_to_end(stat_key)
                while len(self._entries) > self._max_entries:
                    self._entries.popitem(last=False)
        return hex_digest

    def clear(self) -> int:
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            return count

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


# ── SingleFlight ──────────────────────────────────────────────────────────────


class SingleFlightCancelled(RuntimeError):
    """Raised when a caller stops waiting on an in-flight cache build."""


class _Flight(Generic[T]):
    __slots__ = ("event", "result", "error", "cancelled")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = _MISSING
        self.error: BaseException | None = None
        self.cancelled = False


class SingleFlight:
    """In-process deduplication of concurrent builds for the same cache key."""

    def __init__(self, *, poll_interval: float = 0.05) -> None:
        self._poll_interval = max(0.005, float(poll_interval))
        self._lock = threading.Lock()
        self._inflight: dict[str, _Flight[Any]] = {}

    def do(
        self,
        key: str,
        builder: Callable[[], T],
        *,
        should_stop: Callable[[], bool] | None = None,
        poll_interval: float | None = None,
    ) -> T:
        interval = self._poll_interval if poll_interval is None else max(0.005, float(poll_interval))
        while True:
            if should_stop is not None and should_stop():
                raise SingleFlightCancelled("cancelled before starting parse cache build")

            with self._lock:
                existing = self._inflight.get(key)
                if existing is None:
                    flight: _Flight[T] = _Flight()
                    self._inflight[key] = flight
                    is_leader = True
                else:
                    flight = existing
                    is_leader = False

            if is_leader:
                try:
                    value = builder()
                    flight.result = value
                    return value
                except BaseException as exc:
                    flight.error = exc
                    flight.cancelled = isinstance(exc, SingleFlightCancelled)
                    raise
                finally:
                    with self._lock:
                        if self._inflight.get(key) is flight:
                            del self._inflight[key]
                    flight.event.set()

            while not flight.event.wait(timeout=interval):
                if should_stop is not None and should_stop():
                    raise SingleFlightCancelled("cancelled while waiting on in-flight parse cache build")

            if flight.cancelled:
                # Leader was cancelled; let a still-active waiter retry cleanly.
                continue
            if flight.error is not None:
                raise flight.error
            return flight.result


# ── Safe serialization helpers (zero disk pickle) ─────────────────────────────


def encode_json_zlib(data: Any, *, level: int = 1) -> bytes:
    """Encode JSON-serializable data with fast zlib compression."""
    encoded = json.dumps(
        data,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return zlib.compress(encoded, level=level)


def decode_json_zlib(raw: bytes) -> Any:
    """Decode bytes written by :func:`encode_json_zlib`; raises ``ValueError`` if corrupt."""
    try:
        decompressed = zlib.decompress(raw)
        return json.loads(decompressed.decode("utf-8"))
    except (zlib.error, UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Corrupt json.zlib parse cache entry: {exc}") from exc


def encode_cadpack(
    header: Mapping[str, Any],
    arrays: Mapping[str, array.array | Sequence[float]],
    *,
    level: int = 1,
) -> bytes:
    """Encode hybrid ``.cadpack`` container (JSON header + float64 ``array('d')`` blocks + zlib).

    Zero ``pickle`` and zero external dependencies. Arrays are stored little-endian
    IEEE 754 float64 with strict header/count framing validated on decode.
    """
    if not isinstance(header, Mapping):
        raise TypeError("cadpack header must be a mapping")
    if len(arrays) > _CADPACK_MAX_ARRAYS:
        raise ValueError(f"Too many arrays in cadpack: {len(arrays)}")

    header_bytes = json.dumps(
        dict(header),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(header_bytes) > _CADPACK_MAX_HEADER_BYTES:
        raise ValueError("cadpack header exceeds maximum allowed size")

    chunks: list[bytes] = [
        struct.pack("<I", len(header_bytes)),
        header_bytes,
        struct.pack("<I", len(arrays)),
    ]
    for name, values in arrays.items():
        name_bytes = str(name).encode("utf-8")
        if not name_bytes or len(name_bytes) > 65535:
            raise ValueError(f"Invalid cadpack array name: {name!r}")
        arr = array.array("d", values)
        if sys.byteorder != "little":
            arr.byteswap()
        chunks.append(struct.pack("<HQ", len(name_bytes), len(arr)))
        chunks.append(name_bytes)
        chunks.append(arr.tobytes())

    compressed = zlib.compress(b"".join(chunks), level=level)
    return CADPACK_MAGIC + struct.pack("<H", CADPACK_VERSION) + compressed


def decode_cadpack(raw: bytes) -> tuple[dict[str, Any], dict[str, array.array]]:
    """Decode and strictly validate a ``.cadpack`` blob; raises ``ValueError`` if corrupt."""
    prefix_len = len(CADPACK_MAGIC) + 2
    if len(raw) < prefix_len or raw[: len(CADPACK_MAGIC)] != CADPACK_MAGIC:
        raise ValueError("Invalid cadpack magic")
    (version,) = struct.unpack("<H", raw[len(CADPACK_MAGIC) : prefix_len])
    if version != CADPACK_VERSION:
        raise ValueError(f"Unsupported cadpack version: {version}")
    try:
        body = zlib.decompress(raw[prefix_len:])
    except zlib.error as exc:
        raise ValueError(f"Corrupt cadpack zlib stream: {exc}") from exc

    total = len(body)
    pos = 0
    if pos + 4 > total:
        raise ValueError("Truncated cadpack header length")
    (header_len,) = struct.unpack_from("<I", body, pos)
    pos += 4
    if header_len > _CADPACK_MAX_HEADER_BYTES or pos + header_len + 4 > total:
        raise ValueError("Truncated or oversized cadpack header")
    try:
        header = json.loads(body[pos : pos + header_len].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Corrupt cadpack JSON header: {exc}") from exc
    if not isinstance(header, dict):
        raise ValueError("cadpack JSON header must decode to a dict")
    pos += header_len

    (num_arrays,) = struct.unpack_from("<I", body, pos)
    pos += 4
    if num_arrays > _CADPACK_MAX_ARRAYS:
        raise ValueError(f"Too many arrays in cadpack: {num_arrays}")

    arrays: dict[str, array.array] = {}
    for _ in range(num_arrays):
        if pos + 10 > total:
            raise ValueError("Truncated cadpack array header")
        name_len, count = struct.unpack_from("<HQ", body, pos)
        pos += 10
        if name_len == 0 or pos + name_len > total:
            raise ValueError("Invalid cadpack array name length")
        try:
            name = body[pos : pos + name_len].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Corrupt cadpack array name: {exc}") from exc
        pos += name_len
        byte_len = count * 8
        if byte_len > total - pos:
            raise ValueError("Truncated cadpack float64 payload")
        arr = array.array("d")
        arr.frombytes(body[pos : pos + byte_len])
        if sys.byteorder != "little":
            arr.byteswap()
        pos += byte_len
        arrays[name] = arr

    if pos != total:
        raise ValueError("Trailing bytes in cadpack container")
    return header, arrays


# ── L1: ProcessParseMemoryCache ───────────────────────────────────────────────


@dataclass
class _L1Entry:
    value: Any
    size_bytes: int
    last_used_at: float


class ProcessParseMemoryCache:
    """In-process bounded L1 cache with separate light and heavy slots."""

    def __init__(
        self,
        *,
        light_max_bytes: int = L1_LIGHT_MAX_BYTES,
        light_max_entries: int = L1_LIGHT_MAX_ENTRIES,
        light_max_entry_bytes: int = L1_LIGHT_MAX_ENTRY_BYTES,
        heavy_max_bytes: int | None = None,
        heavy_max_entries: int = L1_HEAVY_MAX_ENTRIES,
        heavy_idle_ttl_seconds: float = L1_HEAVY_IDLE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._light_max_bytes = max(1, int(light_max_bytes))
        self._light_max_entries = max(1, int(light_max_entries))
        self._light_max_entry_bytes = max(1, int(light_max_entry_bytes))
        self._heavy_max_bytes = (
            default_heavy_l1_max_bytes()
            if heavy_max_bytes is None
            else max(1, int(heavy_max_bytes))
        )
        self._heavy_max_entries = max(1, int(heavy_max_entries))
        self._heavy_idle_ttl_seconds = max(0.0, float(heavy_idle_ttl_seconds))
        self._clock = clock

        self._lock = threading.Lock()
        self._light: OrderedDict[str, _L1Entry] = OrderedDict()
        self._light_bytes = 0
        self._heavy: OrderedDict[str, _L1Entry] = OrderedDict()
        self._heavy_bytes = 0

    @property
    def heavy_max_bytes(self) -> int:
        return self._heavy_max_bytes

    def lookup_light(self, key: str) -> tuple[bool, Any]:
        with self._lock:
            entry = self._light.get(key)
            if entry is None:
                return False, None
            entry.last_used_at = self._clock()
            self._light.move_to_end(key)
            return True, entry.value

    def get_light(self, key: str) -> Any | None:
        hit, value = self.lookup_light(key)
        return value if hit else None

    def put_light(self, key: str, value: Any, *, size_bytes: int) -> bool:
        size = max(1, int(size_bytes))
        if size > self._light_max_entry_bytes or size > self._light_max_bytes:
            return False
        now = self._clock()
        with self._lock:
            existing = self._light.pop(key, None)
            if existing is not None:
                self._light_bytes -= existing.size_bytes
            while self._light and (
                self._light_bytes + size > self._light_max_bytes
                or len(self._light) >= self._light_max_entries
            ):
                _, victim = self._light.popitem(last=False)
                self._light_bytes -= victim.size_bytes
            self._light[key] = _L1Entry(value=value, size_bytes=size, last_used_at=now)
            self._light_bytes += size
            return True

    def _evict_expired_heavy_locked(self, now: float) -> int:
        expired_keys = [
            key
            for key, entry in self._heavy.items()
            if now - entry.last_used_at > self._heavy_idle_ttl_seconds
        ]
        for key in expired_keys:
            victim = self._heavy.pop(key)
            self._heavy_bytes -= victim.size_bytes
        return len(expired_keys)

    def evict_expired(self) -> int:
        with self._lock:
            return self._evict_expired_heavy_locked(self._clock())

    def lookup_heavy(self, key: str) -> tuple[bool, Any]:
        now = self._clock()
        with self._lock:
            self._evict_expired_heavy_locked(now)
            entry = self._heavy.get(key)
            if entry is None:
                return False, None
            entry.last_used_at = now
            self._heavy.move_to_end(key)
            return True, entry.value

    def get_heavy(self, key: str) -> Any | None:
        hit, value = self.lookup_heavy(key)
        return value if hit else None

    def put_heavy(self, key: str, value: Any, *, size_bytes: int) -> bool:
        size = max(1, int(size_bytes))
        if size > self._heavy_max_bytes:
            logger.debug(
                f"[解析缓存] L1 重对象过大（{size} > {self._heavy_max_bytes} 字节），跳过内存驻留"
            )
            return False
        now = self._clock()
        with self._lock:
            self._evict_expired_heavy_locked(now)
            existing = self._heavy.pop(key, None)
            if existing is not None:
                self._heavy_bytes -= existing.size_bytes
            while self._heavy and (
                self._heavy_bytes + size > self._heavy_max_bytes
                or len(self._heavy) >= self._heavy_max_entries
            ):
                _, victim = self._heavy.popitem(last=False)
                self._heavy_bytes -= victim.size_bytes
            self._heavy[key] = _L1Entry(value=value, size_bytes=size, last_used_at=now)
            self._heavy_bytes += size
            return True

    def delete(self, key: str) -> None:
        with self._lock:
            victim = self._light.pop(key, None)
            if victim is not None:
                self._light_bytes -= victim.size_bytes
            victim = self._heavy.pop(key, None)
            if victim is not None:
                self._heavy_bytes -= victim.size_bytes

    def clear(self) -> int:
        with self._lock:
            count = len(self._light) + len(self._heavy)
            self._light.clear()
            self._light_bytes = 0
            self._heavy.clear()
            self._heavy_bytes = 0
            return count

    def stats(self) -> dict[str, int]:
        now = self._clock()
        with self._lock:
            self._evict_expired_heavy_locked(now)
            return {
                "light_entries": len(self._light),
                "light_bytes": self._light_bytes,
                "heavy_entries": len(self._heavy),
                "heavy_bytes": self._heavy_bytes,
                "heavy_max_bytes": self._heavy_max_bytes,
            }


# ── L2: DiskParseStore ────────────────────────────────────────────────────────


_CREATE_INDEX_SQL = """
CREATE TABLE IF NOT EXISTS cache_meta (
    meta_key   TEXT PRIMARY KEY,
    meta_value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cache_entries (
    cache_key    TEXT PRIMARY KEY,
    namespace    TEXT NOT NULL,
    tier         TEXT NOT NULL,
    rel_path     TEXT NOT NULL,
    size_bytes   INTEGER NOT NULL,
    created_at   REAL NOT NULL,
    last_used_at REAL NOT NULL,
    schema_ver   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cache_tier_lru
    ON cache_entries(tier, last_used_at);
"""

_INDEX_SIDECARS = ("-wal", "-shm", "-journal")
_PRUNE_THREAD_LOCK = threading.RLock()
DEFAULT_BUSY_TIMEOUT_MS = 5000
_CORRUPT_DB_MARKERS = (
    "file is not a database",
    "database disk image is malformed",
)


class _CorruptIndexError(sqlite3.DatabaseError):
    """Raised when ``index.db`` is a symlink or carries an incompatible ``schema_ver``."""


def _is_corrupt_db_error(exc: BaseException) -> bool:
    """Return True only for real index corruption, never for lock/busy/I/O OperationalErrors."""
    if isinstance(exc, _CorruptIndexError):
        return True
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    if not isinstance(exc, sqlite3.OperationalError):
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _CORRUPT_DB_MARKERS)


@dataclass(frozen=True)
class PruneStats:
    expired_removed: int = 0
    lru_removed: int = 0
    orphan_parts_removed: int = 0
    orphan_blobs_removed: int = 0
    skipped_in_use: int = 0

    @property
    def total_removed(self) -> int:
        return (
            self.expired_removed
            + self.lru_removed
            + self.orphan_parts_removed
            + self.orphan_blobs_removed
        )


class DiskParseStore:
    """Content-addressed L2 disk cache backed by SQLite WAL + atomic blobs."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        tier_a_max_bytes: int = TIER_A_MAX_BYTES,
        tier_a_max_entry_bytes: int = TIER_A_MAX_ENTRY_BYTES,
        tier_a_ttl_seconds: float = TIER_A_TTL_SECONDS,
        tier_b_max_bytes: int = TIER_B_MAX_BYTES,
        tier_b_max_entry_bytes: int = TIER_B_MAX_ENTRY_BYTES,
        tier_b_ttl_seconds: float = TIER_B_TTL_SECONDS,
        total_max_bytes: int | None = None,
        low_disk_check_min_entry_bytes: int = LOW_DISK_CHECK_MIN_ENTRY_BYTES,
        low_disk_min_free_bytes: int = LOW_DISK_MIN_FREE_BYTES,
        low_disk_entry_multiplier: int = LOW_DISK_ENTRY_MULTIPLIER,
        touch_throttle_seconds: float = TOUCH_THROTTLE_SECONDS,
        orphan_part_max_age_seconds: float = ORPHAN_PART_MAX_AGE_SECONDS,
        orphan_blob_grace_seconds: float = ORPHAN_BLOB_GRACE_SECONDS,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        clock: Callable[[], float] = time.time,
        disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
    ) -> None:
        self._explicit_root = Path(root) if root is not None else None
        self.tier_a_max_bytes = max(1, int(tier_a_max_bytes))
        self.tier_a_max_entry_bytes = max(1, int(tier_a_max_entry_bytes))
        self.tier_a_ttl_seconds = max(0.0, float(tier_a_ttl_seconds))
        self.tier_b_max_bytes = max(1, int(tier_b_max_bytes))
        self.tier_b_max_entry_bytes = max(1, int(tier_b_max_entry_bytes))
        self.tier_b_ttl_seconds = max(0.0, float(tier_b_ttl_seconds))
        self.total_max_bytes = (
            self.tier_a_max_bytes + self.tier_b_max_bytes
            if total_max_bytes is None
            else max(1, int(total_max_bytes))
        )
        self.low_disk_check_min_entry_bytes = max(0, int(low_disk_check_min_entry_bytes))
        self.low_disk_min_free_bytes = max(0, int(low_disk_min_free_bytes))
        self.low_disk_entry_multiplier = max(1, int(low_disk_entry_multiplier))
        self.touch_throttle_seconds = max(0.0, float(touch_throttle_seconds))
        self.orphan_part_max_age_seconds = max(0.0, float(orphan_part_max_age_seconds))
        self.orphan_blob_grace_seconds = max(0.0, float(orphan_blob_grace_seconds))
        self.busy_timeout_ms = max(1, int(busy_timeout_ms))
        self._clock = clock
        self._disk_usage_fn = disk_usage_fn

        self._wal_fallback_logged = False
        self._write_counter = 0
        self._write_counter_lock = threading.Lock()

    @property
    def root(self) -> Path:
        if self._explicit_root is not None:
            return self._explicit_root
        return default_parse_cache_root()

    def _index_path(self, root: Path) -> Path:
        return root / "index.db"

    def _blobs_dir(self, root: Path) -> Path:
        return root / "blobs"

    def _tier_limits(self, tier: str) -> tuple[int, int, float]:
        if tier == TIER_A:
            return self.tier_a_max_bytes, self.tier_a_max_entry_bytes, self.tier_a_ttl_seconds
        if tier == TIER_B:
            return self.tier_b_max_bytes, self.tier_b_max_entry_bytes, self.tier_b_ttl_seconds
        raise ValueError(f"Unsupported parse cache tier: {tier!r}")

    def _blob_rel_path(self, tier: str, namespace: str, cache_key: str, ext: str) -> str:
        if tier not in VALID_TIERS:
            raise ValueError(f"Unsupported parse cache tier: {tier!r}")
        ns = _validate_namespace(namespace)
        key = _validate_key(cache_key)
        clean_ext = _validate_ext(ext)
        return f"{tier}/{ns}/{key[:2]}/{key}.{clean_ext}"

    def _safe_blob_path(self, root: Path, rel_path: str) -> Path | None:
        if not rel_path or "\\" in rel_path or rel_path.startswith("/"):
            return None
        parts = Path(rel_path).parts
        if any(part in {"", ".", ".."} for part in parts):
            return None
        blobs_root = self._blobs_dir(root)
        candidate = blobs_root.joinpath(*parts)
        try:
            blobs_resolved = blobs_root.resolve()
            if candidate.is_symlink():
                return None
            resolved = candidate.resolve()
            resolved.relative_to(blobs_resolved)
        except (OSError, ValueError) as exc:
            logger.debug(f"[解析缓存] 忽略越界或无效 blob 路径：{exc!r}")
            return None
        return candidate

    @contextmanager
    def _prune_lock(self, root: Path) -> Iterator[None]:
        """Cross-process + in-process exclusive lock for pruning and index rebuilds."""
        with _PRUNE_THREAD_LOCK:
            _ensure_private_dir(root, root)
            lock_path = root / ".prune.lock"
            if lock_path.is_symlink():
                raise OSError("Parse cache prune lock cannot be a symlink")
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            try:
                if sys.platform == "win32":
                    import msvcrt

                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    if sys.platform == "win32":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _configure_wal(self, conn: sqlite3.Connection) -> str:
        try:
            row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                raise
            if not self._wal_fallback_logged:
                self._wal_fallback_logged = True
                logger.warning(f"[解析缓存] SQLite 无法切换到 WAL，将按默认日志模式运行：{exc}")
            return ""
        except sqlite3.Error as exc:
            if not self._wal_fallback_logged:
                self._wal_fallback_logged = True
                logger.warning(f"[解析缓存] SQLite 无法切换到 WAL，将按默认日志模式运行：{exc}")
            return ""
        mode = str(row[0] if row is not None else "").strip().lower()
        if mode != "wal" and not self._wal_fallback_logged:
            self._wal_fallback_logged = True
            logger.warning(
                f"[解析缓存] SQLite 未能切换到 WAL（当前 journal_mode={mode or '未知'}），继续运行。"
            )
        return mode

    def _open_connection(self, root: Path, *, create: bool) -> sqlite3.Connection | None:
        db_path = self._index_path(root)
        if not create and not db_path.is_file():
            return None
        if create:
            _ensure_private_dir(root, root)
        if db_path.is_symlink():
            raise _CorruptIndexError("index.db cannot be a symlink")
        existed = db_path.exists()
        conn = sqlite3.connect(
            str(db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            self._configure_wal(conn)
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(_CREATE_INDEX_SQL)
            row = conn.execute(
                "SELECT meta_value FROM cache_meta WHERE meta_key = 'schema_ver'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT OR REPLACE INTO cache_meta(meta_key, meta_value) VALUES ('schema_ver', ?)",
                    (str(INDEX_SCHEMA_VERSION),),
                )
            elif str(row["meta_value"]) != str(INDEX_SCHEMA_VERSION):
                raise _CorruptIndexError(
                    f"Unsupported parse cache schema_ver={row['meta_value']}"
                )
            if not existed:
                _chmod_quiet(db_path, 0o600)
            return conn
        except BaseException:
            conn.close()
            raise

    @contextmanager
    def _connect(self, root: Path, *, create: bool) -> Iterator[sqlite3.Connection | None]:
        conn = self._open_connection(root, create=create)
        try:
            yield conn
        finally:
            if conn is not None:
                conn.close()

    def _reset_corrupt_index(self, root: Path, reason: str) -> None:
        logger.warning(f"[解析缓存] 索引损坏或版本不兼容，正在静默重建（{reason}）")
        try:
            with self._prune_lock(root):
                db_path = self._index_path(root)
                for candidate in (
                    db_path,
                    *(db_path.with_name(f"{db_path.name}{suffix}") for suffix in _INDEX_SIDECARS),
                ):
                    try:
                        candidate.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.debug(f"[解析缓存] 删除损坏索引文件失败（{candidate.name}）：{exc!r}")
                with self._connect(root, create=True):
                    pass
        except (OSError, sqlite3.Error) as exc:
            logger.warning(f"[解析缓存] 重建损坏索引失败，降级为无缓存：{exc!r}")

    def _has_enough_disk_space(self, root: Path, entry_size: int) -> bool:
        if entry_size <= self.low_disk_check_min_entry_bytes:
            return True
        probe = root if root.exists() else root.parent
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            usage = self._disk_usage_fn(probe)
            free_bytes = int(usage.free)
        except OSError as exc:
            logger.debug(f"[解析缓存] 检查剩余磁盘空间失败：{exc!r}")
            return True
        required = max(self.low_disk_min_free_bytes, self.low_disk_entry_multiplier * entry_size)
        if free_bytes < required:
            logger.info(
                f"[解析缓存] 剩余磁盘空间不足（剩余 {free_bytes} 字节，需要 ≥ {required} 字节），"
                f"跳过写入 {entry_size} 字节缓存条目"
            )
            return False
        return True

    def _remove_entry_and_blob(self, root: Path, cache_key: str, rel_path: str | None) -> None:
        if rel_path:
            blob = self._safe_blob_path(root, rel_path)
            if blob is not None:
                try:
                    blob.unlink(missing_ok=True)
                except OSError as exc:
                    logger.debug(f"[解析缓存] 删除失效 blob 失败：{exc!r}")
        try:
            with self._connect(root, create=False) as conn:
                if conn is not None:
                    conn.execute("DELETE FROM cache_entries WHERE cache_key = ?", (cache_key,))
        except (OSError, sqlite3.Error) as exc:
            logger.debug(f"[解析缓存] 删除失效索引行失败：{exc!r}")

    def _lookup_entry(
        self,
        cache_key: str,
        *,
        expected_tier: str | None = None,
    ) -> tuple[Path, str, int] | None:
        try:
            key = _validate_key(cache_key)
        except ValueError as exc:
            logger.debug(f"[解析缓存] 非法缓存键：{exc}")
            return None
        root = self.root
        now = self._clock()
        try:
            with self._connect(root, create=False) as conn:
                if conn is None:
                    return None
                row = conn.execute(
                    """
                    SELECT tier, rel_path, size_bytes, last_used_at, schema_ver
                    FROM cache_entries
                    WHERE cache_key = ?
                    """,
                    (key,),
                ).fetchone()
                if row is None:
                    return None
                tier = str(row["tier"])
                rel_path = str(row["rel_path"])
                size_bytes = int(row["size_bytes"])
                last_used_at = float(row["last_used_at"])
                schema_ver = int(row["schema_ver"])

                if schema_ver != INDEX_SCHEMA_VERSION or tier not in VALID_TIERS:
                    logger.warning(f"[解析缓存] 条目版本或分层异常，已自动清理（tier={tier}）")
                    self._remove_entry_and_blob(root, key, rel_path)
                    return None
                if expected_tier is not None and tier != expected_tier:
                    return None

                _, _, ttl = self._tier_limits(tier)
                if now - last_used_at > ttl:
                    self._remove_entry_and_blob(root, key, rel_path)
                    return None

                blob = self._safe_blob_path(root, rel_path)
                if blob is None or not blob.is_file():
                    logger.warning("[解析缓存] 缓存文件缺失或非法，已自动清理索引条目")
                    self._remove_entry_and_blob(root, key, rel_path)
                    return None
                try:
                    actual_size = blob.stat().st_size
                except OSError as exc:
                    logger.warning(f"[解析缓存] 读取缓存文件状态失败，按未命中处理：{exc!r}")
                    return None
                if actual_size != size_bytes:
                    logger.warning(
                        f"[解析缓存] 缓存文件大小与索引不符（{actual_size} != {size_bytes}），已自动清理"
                    )
                    self._remove_entry_and_blob(root, key, rel_path)
                    return None

                if now - last_used_at > self.touch_throttle_seconds:
                    try:
                        conn.execute(
                            "UPDATE cache_entries SET last_used_at = ? WHERE cache_key = ?",
                            (now, key),
                        )
                    except sqlite3.Error as exc:
                        logger.debug(f"[解析缓存] 节流更新访问时间失败（忽略）：{exc!r}")
                return blob, rel_path, actual_size
        except sqlite3.DatabaseError as exc:
            if _is_corrupt_db_error(exc):
                self._reset_corrupt_index(root, repr(exc))
            else:
                logger.debug(f"[解析缓存] 查询磁盘缓存索引暂时不可用，降级为未命中：{exc!r}")
            return None
        except OSError as exc:
            logger.debug(f"[解析缓存] 查询磁盘缓存失败，降级为未命中：{exc!r}")
            return None

    def get_blob_path(self, cache_key: str, *, expected_tier: str | None = None) -> Path | None:
        found = self._lookup_entry(cache_key, expected_tier=expected_tier)
        return found[0] if found is not None else None

    def get_bytes(self, cache_key: str, *, expected_tier: str | None = None) -> bytes | None:
        found = self._lookup_entry(cache_key, expected_tier=expected_tier)
        if found is None:
            return None
        blob, rel_path, _ = found
        try:
            return blob.read_bytes()
        except OSError as exc:
            logger.warning(f"[解析缓存] 读取缓存内容失败，自动清理该条目：{exc!r}")
            self._remove_entry_and_blob(self.root, cache_key, rel_path)
            return None

    def invalidate_corrupt(self, cache_key: str, reason: str = "") -> None:
        """Delete a corrupt cache entry and its blob without raising."""
        logger.warning(f"[解析缓存] 检测到损坏条目，已自动清理：{reason or 'decode_error'}")
        try:
            key = _validate_key(cache_key)
        except ValueError as exc:
            logger.debug(f"[解析缓存] 忽略无效键清理请求：{exc}")
            return
        root = self.root
        rel_path: str | None = None
        try:
            with self._connect(root, create=False) as conn:
                if conn is not None:
                    row = conn.execute(
                        "SELECT rel_path FROM cache_entries WHERE cache_key = ?", (key,)
                    ).fetchone()
                    if row is not None:
                        rel_path = str(row["rel_path"])
        except sqlite3.DatabaseError as exc:
            if _is_corrupt_db_error(exc):
                self._reset_corrupt_index(root, repr(exc))
            else:
                logger.debug(f"[解析缓存] 清理损坏条目查表暂时不可用，跳过重置：{exc!r}")
            return
        except OSError as exc:
            logger.debug(f"[解析缓存] 清理损坏条目查表失败：{exc!r}")
        self._remove_entry_and_blob(root, key, rel_path)

    def _write_blob_atomically(
        self,
        root: Path,
        rel_path: str,
        cache_key: str,
        writer: Callable[[int], int],
    ) -> tuple[Path, int] | None:
        blobs_root = self._blobs_dir(root)
        target = blobs_root.joinpath(*Path(rel_path).parts)
        _ensure_private_dir(root, target.parent)
        tmp_name = f".{cache_key}.{os.getpid()}.{uuid.uuid4().hex}.part"
        tmp_path = target.parent / tmp_name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd: int | None = None
        try:
            fd = os.open(tmp_path, flags, 0o600)
            written = writer(fd)
            os.close(fd)
            fd = None
            _chmod_quiet(tmp_path, 0o600)
            _replace_file_with_retry(tmp_path, target)
            return target, written
        except OSError as exc:
            logger.debug(f"[解析缓存] 原子写入 blob 失败，已降级：{exc!r}")
            if fd is not None:
                try:
                    os.close(fd)
                except OSError as close_exc:
                    logger.debug(f"[解析缓存] 关闭临时文件句柄失败：{close_exc!r}")
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as unlink_exc:
                logger.debug(f"[解析缓存] 清理临时 .part 文件失败：{unlink_exc!r}")
            return None

    def _record_put(
        self,
        root: Path,
        *,
        cache_key: str,
        namespace: str,
        tier: str,
        rel_path: str,
        size_bytes: int,
    ) -> bool:
        now = self._clock()
        needs_prune = False
        for attempt in range(2):
            try:
                with self._connect(root, create=True) as conn:
                    assert conn is not None
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO cache_entries(
                            cache_key, namespace, tier, rel_path,
                            size_bytes, created_at, last_used_at, schema_ver
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cache_key,
                            namespace,
                            tier,
                            rel_path,
                            size_bytes,
                            now,
                            now,
                            INDEX_SCHEMA_VERSION,
                        ),
                    )
                    tier_max, _, _ = self._tier_limits(tier)
                    row = conn.execute(
                        "SELECT COALESCE(SUM(size_bytes), 0) AS total FROM cache_entries WHERE tier = ?",
                        (tier,),
                    ).fetchone()
                    total_row = conn.execute(
                        "SELECT COALESCE(SUM(size_bytes), 0) AS total FROM cache_entries"
                    ).fetchone()
                    tier_total = int(row["total"]) if row is not None else 0
                    all_total = int(total_row["total"]) if total_row is not None else 0
                    if tier_total > tier_max or all_total > self.total_max_bytes:
                        needs_prune = True
                break
            except sqlite3.DatabaseError as exc:
                if _is_corrupt_db_error(exc):
                    if attempt == 0:
                        self._reset_corrupt_index(root, repr(exc))
                        continue
                    logger.warning(f"[解析缓存] 写入缓存索引失败，已降级：{exc!r}")
                else:
                    logger.debug(f"[解析缓存] 写入缓存索引暂时不可用，降级跳过：{exc!r}")
                return False
            except OSError as exc:
                logger.debug(f"[解析缓存] 写入缓存索引遇文件系统错误，已降级：{exc!r}")
                return False

        with self._write_counter_lock:
            self._write_counter += 1
            if self._write_counter % PRUNE_WRITE_INTERVAL == 0:
                needs_prune = True

        if needs_prune:
            self.prune()
        return True

    def put_bytes(
        self,
        cache_key: str,
        *,
        namespace: str,
        tier: str,
        ext: str,
        data: bytes,
    ) -> Path | None:
        key = _validate_key(cache_key)
        ns = _validate_namespace(namespace)
        _, max_entry_bytes, _ = self._tier_limits(tier)
        size = len(data)
        if size > max_entry_bytes:
            logger.debug(
                f"[解析缓存] 条目过大（{size} > {max_entry_bytes} 字节），跳过 L2 落盘"
            )
            return None
        root = self.root
        if not self._has_enough_disk_space(root, size):
            return None
        rel_path = self._blob_rel_path(tier, ns, key, ext)

        def _write(fd: int) -> int:
            view = memoryview(data)
            total = 0
            while total < len(view):
                total += os.write(fd, view[total:])
            return total

        written = self._write_blob_atomically(root, rel_path, key, _write)
        if written is None:
            return None
        target, written_bytes = written
        if not self._record_put(
            root,
            cache_key=key,
            namespace=ns,
            tier=tier,
            rel_path=rel_path,
            size_bytes=written_bytes,
        ):
            return None
        return target

    def put_file(
        self,
        cache_key: str,
        *,
        namespace: str,
        tier: str,
        ext: str,
        source_path: str | Path,
    ) -> Path | None:
        key = _validate_key(cache_key)
        ns = _validate_namespace(namespace)
        _, max_entry_bytes, _ = self._tier_limits(tier)
        src = Path(source_path)
        try:
            size = src.stat().st_size
        except OSError as exc:
            logger.debug(f"[解析缓存] 读取待缓存源文件大小失败：{exc!r}")
            return None
        if size > max_entry_bytes:
            logger.debug(
                f"[解析缓存] 转换产物过大（{size} > {max_entry_bytes} 字节），跳过 L2 落盘"
            )
            return None
        root = self.root
        if not self._has_enough_disk_space(root, size):
            return None
        rel_path = self._blob_rel_path(tier, ns, key, ext)

        def _copy(fd: int) -> int:
            total = 0
            with src.open("rb") as handle:
                while True:
                    chunk = handle.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    view = memoryview(chunk)
                    sent = 0
                    while sent < len(view):
                        sent += os.write(fd, view[sent:])
                    total += len(chunk)
            return total

        written = self._write_blob_atomically(root, rel_path, key, _copy)
        if written is None:
            return None
        target, written_bytes = written
        if not self._record_put(
            root,
            cache_key=key,
            namespace=ns,
            tier=tier,
            rel_path=rel_path,
            size_bytes=written_bytes,
        ):
            return None
        return target

    def delete(self, cache_key: str) -> bool:
        try:
            key = _validate_key(cache_key)
        except ValueError as exc:
            logger.debug(f"[解析缓存] 删除时忽略无效键：{exc}")
            return False
        root = self.root
        try:
            with self._connect(root, create=False) as conn:
                if conn is None:
                    return False
                row = conn.execute(
                    "SELECT rel_path FROM cache_entries WHERE cache_key = ?", (key,)
                ).fetchone()
                if row is None:
                    return False
                rel_path = str(row["rel_path"])
                blob = self._safe_blob_path(root, rel_path)
                if blob is not None:
                    try:
                        blob.unlink(missing_ok=True)
                    except PermissionError as exc:
                        logger.debug(f"[解析缓存] 缓存文件正被读取，跳过删除：{exc!r}")
                        return False
                conn.execute("DELETE FROM cache_entries WHERE cache_key = ?", (key,))
                return True
        except sqlite3.DatabaseError as exc:
            if _is_corrupt_db_error(exc):
                self._reset_corrupt_index(root, repr(exc))
            else:
                logger.debug(f"[解析缓存] 删除缓存索引行暂时不可用，跳过重置：{exc!r}")
            return False
        except OSError as exc:
            logger.debug(f"[解析缓存] 删除缓存条目失败：{exc!r}")
            return False

    def _unlink_for_prune(self, path: Path) -> str:
        """Return ``'removed'``, ``'in_use'``, or ``'error'``."""
        try:
            path.unlink(missing_ok=True)
            return "removed"
        except PermissionError as exc:
            logger.debug(f"[解析缓存] 淘汰时文件正被其他进程占用，留待下次清理：{exc!r}")
            return "in_use"
        except OSError as exc:
            logger.debug(f"[解析缓存] 淘汰时删除文件失败：{exc!r}")
            return "error"

    def prune(self) -> PruneStats:
        """Evict expired/LRU entries and sweep orphan temp/blob files under cross-process lock."""
        root = self.root
        if not root.exists():
            return PruneStats()
        now = self._clock()
        expired_removed = 0
        lru_removed = 0
        orphan_parts_removed = 0
        orphan_blobs_removed = 0
        skipped_in_use = 0
        try:
            with self._prune_lock(root):
                indexed_rel_paths: set[str] = set()
                try:
                    with self._connect(root, create=False) as conn:
                        if conn is not None:
                            rows = list(
                                conn.execute(
                                    """
                                    SELECT cache_key, tier, rel_path, size_bytes, created_at, last_used_at
                                    FROM cache_entries
                                    ORDER BY last_used_at ASC, created_at ASC
                                    """
                                ).fetchall()
                            )
                            survivors: list[dict[str, Any]] = []
                            for row in rows:
                                item = {
                                    "cache_key": str(row["cache_key"]),
                                    "tier": str(row["tier"]),
                                    "rel_path": str(row["rel_path"]),
                                    "size_bytes": int(row["size_bytes"]),
                                    "created_at": float(row["created_at"]),
                                    "last_used_at": float(row["last_used_at"]),
                                }
                                tier = item["tier"]
                                if tier not in VALID_TIERS:
                                    blob = self._safe_blob_path(root, item["rel_path"])
                                    if blob is None or self._unlink_for_prune(blob) != "in_use":
                                        conn.execute(
                                            "DELETE FROM cache_entries WHERE cache_key = ?",
                                            (item["cache_key"],),
                                        )
                                        expired_removed += 1
                                    else:
                                        skipped_in_use += 1
                                        indexed_rel_paths.add(item["rel_path"])
                                    continue

                                _, _, ttl = self._tier_limits(tier)
                                blob = self._safe_blob_path(root, item["rel_path"])
                                if blob is None or not blob.is_file():
                                    conn.execute(
                                        "DELETE FROM cache_entries WHERE cache_key = ?",
                                        (item["cache_key"],),
                                    )
                                    expired_removed += 1
                                    continue
                                if now - item["last_used_at"] > ttl:
                                    outcome = self._unlink_for_prune(blob)
                                    if outcome == "in_use":
                                        skipped_in_use += 1
                                        indexed_rel_paths.add(item["rel_path"])
                                    else:
                                        conn.execute(
                                            "DELETE FROM cache_entries WHERE cache_key = ?",
                                            (item["cache_key"],),
                                        )
                                        expired_removed += 1
                                    continue
                                survivors.append(item)

                            # Per-tier LRU cap enforcement
                            tier_totals = {TIER_A: 0, TIER_B: 0}
                            for item in survivors:
                                tier_totals[item["tier"]] += item["size_bytes"]

                            remaining_after_tier: list[dict[str, Any]] = []
                            for item in survivors:
                                tier = item["tier"]
                                tier_max, _, _ = self._tier_limits(tier)
                                if tier_totals[tier] > tier_max:
                                    blob = self._safe_blob_path(root, item["rel_path"])
                                    outcome = (
                                        "removed"
                                        if blob is None
                                        else self._unlink_for_prune(blob)
                                    )
                                    if outcome == "in_use":
                                        skipped_in_use += 1
                                        remaining_after_tier.append(item)
                                    else:
                                        conn.execute(
                                            "DELETE FROM cache_entries WHERE cache_key = ?",
                                            (item["cache_key"],),
                                        )
                                        tier_totals[tier] -= item["size_bytes"]
                                        lru_removed += 1
                                else:
                                    remaining_after_tier.append(item)

                            # Total cap enforcement across tiers (global LRU order)
                            total_bytes = sum(item["size_bytes"] for item in remaining_after_tier)
                            for item in remaining_after_tier:
                                if total_bytes > self.total_max_bytes:
                                    blob = self._safe_blob_path(root, item["rel_path"])
                                    outcome = (
                                        "removed"
                                        if blob is None
                                        else self._unlink_for_prune(blob)
                                    )
                                    if outcome == "in_use":
                                        skipped_in_use += 1
                                        indexed_rel_paths.add(item["rel_path"])
                                    else:
                                        conn.execute(
                                            "DELETE FROM cache_entries WHERE cache_key = ?",
                                            (item["cache_key"],),
                                        )
                                        total_bytes -= item["size_bytes"]
                                        lru_removed += 1
                                else:
                                    indexed_rel_paths.add(item["rel_path"])
                except sqlite3.DatabaseError as exc:
                    if _is_corrupt_db_error(exc):
                        self._reset_corrupt_index(root, repr(exc))
                    else:
                        logger.debug(f"[解析缓存] 淘汰过程索引暂时不可用，跳过本轮淘汰：{exc!r}")
                    return PruneStats()

                # Sweep orphan .part files and unindexed blobs
                blobs_root = self._blobs_dir(root)
                if blobs_root.is_dir() and not blobs_root.is_symlink():
                    for path in blobs_root.rglob("*"):
                        if path.is_symlink() or not path.is_file():
                            continue
                        try:
                            stat = path.stat()
                        except OSError as exc:
                            logger.debug(f"[解析缓存] 扫描孤儿文件 stat 失败：{exc!r}")
                            continue
                        age = now - stat.st_mtime
                        if path.name.endswith(".part"):
                            if age >= self.orphan_part_max_age_seconds:
                                outcome = self._unlink_for_prune(path)
                                if outcome == "removed":
                                    orphan_parts_removed += 1
                                elif outcome == "in_use":
                                    skipped_in_use += 1
                            continue
                        rel = path.relative_to(blobs_root).as_posix()
                        if rel not in indexed_rel_paths and age >= self.orphan_blob_grace_seconds:
                            outcome = self._unlink_for_prune(path)
                            if outcome == "removed":
                                orphan_blobs_removed += 1
                            elif outcome == "in_use":
                                skipped_in_use += 1
        except OSError as exc:
            logger.debug(f"[解析缓存] 淘汰过程遇文件系统错误（已忽略）：{exc!r}")

        return PruneStats(
            expired_removed=expired_removed,
            lru_removed=lru_removed,
            orphan_parts_removed=orphan_parts_removed,
            orphan_blobs_removed=orphan_blobs_removed,
            skipped_in_use=skipped_in_use,
        )

    def entry_count(self) -> int:
        root = self.root
        if not root.exists():
            return 0
        try:
            with self._connect(root, create=False) as conn:
                if conn is None:
                    return 0
                row = conn.execute("SELECT COUNT(*) AS cnt FROM cache_entries").fetchone()
                return int(row["cnt"]) if row is not None else 0
        except (OSError, sqlite3.Error) as exc:
            logger.debug(f"[解析缓存] 统计缓存条目数失败：{exc!r}")
            return 0

    def overview(self) -> dict[str, Any]:
        """Return safe aggregate metrics without exposing any paths or contents."""
        root = self.root
        tier_a_entries = 0
        tier_a_bytes = 0
        tier_b_entries = 0
        tier_b_bytes = 0
        if root.exists():
            try:
                with self._connect(root, create=False) as conn:
                    if conn is not None:
                        for row in conn.execute(
                            """
                            SELECT tier, COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total
                            FROM cache_entries
                            GROUP BY tier
                            """
                        ).fetchall():
                            if row["tier"] == TIER_A:
                                tier_a_entries = int(row["cnt"])
                                tier_a_bytes = int(row["total"])
                            elif row["tier"] == TIER_B:
                                tier_b_entries = int(row["cnt"])
                                tier_b_bytes = int(row["total"])
            except (OSError, sqlite3.Error) as exc:
                logger.debug(f"[解析缓存] 读取缓存概览失败：{exc!r}")
        return {
            "entry_count": tier_a_entries + tier_b_entries,
            "indexed_bytes": tier_a_bytes + tier_b_bytes,
            "tier_a": {
                "entry_count": tier_a_entries,
                "size_bytes": tier_a_bytes,
                "max_bytes": self.tier_a_max_bytes,
                "ttl_days": int(self.tier_a_ttl_seconds // 86400),
            },
            "tier_b": {
                "entry_count": tier_b_entries,
                "size_bytes": tier_b_bytes,
                "max_bytes": self.tier_b_max_bytes,
                "ttl_days": int(self.tier_b_ttl_seconds // 86400),
            },
            "total_max_bytes": self.total_max_bytes,
        }

    def clear(self) -> int:
        """Delete all cached blobs and index files under ``self.root``."""
        root = self.root
        if not root.exists():
            return 0
        removed = self.entry_count()
        try:
            with self._prune_lock(root):
                blobs_root = self._blobs_dir(root)
                if blobs_root.is_dir() and not blobs_root.is_symlink():
                    blob_files = sum(1 for item in blobs_root.rglob("*") if item.is_file())
                    removed = max(removed, blob_files)
                    shutil.rmtree(blobs_root, ignore_errors=False)
                db_path = self._index_path(root)
                for candidate in (
                    db_path,
                    *(db_path.with_name(f"{db_path.name}{suffix}") for suffix in _INDEX_SIDECARS),
                ):
                    try:
                        candidate.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.debug(f"[解析缓存] 清空索引文件失败（{candidate.name}）：{exc!r}")
        except OSError as exc:
            logger.warning(f"[解析缓存] 清空磁盘缓存时遇文件系统错误：{exc!r}")
        try:
            if root.exists() and not root.is_symlink():
                shutil.rmtree(root, ignore_errors=True)
        except OSError as exc:
            logger.debug(f"[解析缓存] 删除缓存根目录失败：{exc!r}")
        return removed


# ── Shared entry points for format modules (disk policy, task scope, versions) ──

_disk_policies: dict[str, Callable[[Path], bool]] = {}
_disk_policy_lock = threading.Lock()


def register_disk_policy(suffixes: Iterable[str], deny_fn: Callable[[Path], bool]) -> None:
    """Register ``deny_fn(path) -> True`` = never write this file's results to disk (e.g. encrypted)."""
    with _disk_policy_lock:
        for suffix in suffixes:
            _disk_policies["." + str(suffix).lower().lstrip(".")] = deny_fn


def disk_cache_allowed(path: str | Path) -> bool:
    """True when results for ``path`` may go to L2; never probes the file while the cache is off."""
    if not parse_cache_enabled():
        return True
    source = Path(path)
    with _disk_policy_lock:
        deny_fn = _disk_policies.get(source.suffix.lower())
    if deny_fn is None:
        return True
    try:
        return not deny_fn(source)
    except Exception as exc:  # noqa: BLE001 - unknown file state: keep it off disk
        logger.debug(f"[解析缓存] 禁盘探测失败，按禁盘处理：{exc!r}")
        return False


_task_scope_lock = threading.Lock()
_open_task_scopes: list[set[tuple[ProcessParseMemoryCache, str]]] = []


@contextmanager
def task_scope() -> Iterator[None]:
    """Wrap one task: L1 entries of disk-denied files are dropped when it ends.

    An entry joins every scope open at that moment and the first to close drops it
    (thread-agnostic; nothing outlives a task). With no scope open they are not kept.
    """
    entries: set[tuple[ProcessParseMemoryCache, str]] = set()
    with _task_scope_lock:
        _open_task_scopes.append(entries)
    try:
        yield
    finally:
        with _task_scope_lock:
            _open_task_scopes.remove(entries)
            for memory, key in entries:
                memory.delete(key)


def _put_task_scoped(memory: ProcessParseMemoryCache, key: str, value: Any, size_bytes: int) -> None:
    with _task_scope_lock:
        if _open_task_scopes and memory.put_light(key, value, size_bytes=size_bytes):
            for entries in _open_task_scopes:
                entries.add((memory, key))


def code_fingerprint(paths_or_modules: Iterable[str | Path | ModuleType]) -> str:
    """16-hex digest of the given source files / folders / modules (content only, no paths)."""
    digest = hashlib.sha256()
    for item in paths_or_modules:
        root = Path(item.__file__ or "") if isinstance(item, ModuleType) else Path(item)
        files = [root]
        if root.is_dir():
            files = sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        for file_path in files:
            label = file_path.relative_to(root).as_posix() if root.is_dir() else root.name
            try:
                file_sha = _DEFAULT_CACHE.hash_file(file_path) if file_path.is_file() else "missing"
            except OSError as exc:
                logger.debug(f"[解析缓存] 计算代码指纹读取失败：{exc!r}")
                file_sha = "error"
            digest.update(f"{label}={file_sha}\n".encode())
    return digest.hexdigest()[:16]


def parser_version(base: str, *parts: object) -> str:
    """``base|app=<APP_VERSION>|part...``: any release or listed part change gives new keys."""
    return "|".join([str(base), f"app={APP_VERSION}", *(str(part) for part in parts)])


def _copy_file_atomic(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex}.part")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug(f"[解析缓存] 清理临时副本失败：{exc!r}")
        raise


class _StoppedInBuild(SingleFlightCancelled):
    """The leader's own stop error; waiters retry, the leader re-raises ``__cause__``."""


# ── Unified Facade: SharedParseCache ──────────────────────────────────────────


class SharedParseCache:
    """Unified L1 + L2 + ContentHasher + SingleFlight facade."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        hasher: ContentHasher | None = None,
        singleflight: SingleFlight | None = None,
        memory: ProcessParseMemoryCache | None = None,
        disk: DiskParseStore | None = None,
    ) -> None:
        self.hasher = hasher if hasher is not None else ContentHasher()
        self.singleflight = singleflight if singleflight is not None else SingleFlight()
        self.memory = memory if memory is not None else ProcessParseMemoryCache()
        self.disk = disk if disk is not None else DiskParseStore(root=root)

    @property
    def root(self) -> Path:
        return self.disk.root

    def hash_file(self, path: str | Path) -> str:
        return self.hasher.hash_file(path)

    def make_key(
        self,
        namespace: str,
        src_sha256: str,
        parser_ver: str,
        opts: Mapping[str, Any] | None = None,
    ) -> str:
        return build_cache_key(namespace, src_sha256, parser_ver, opts)

    def make_file_key(
        self,
        namespace: str,
        path: str | Path,
        parser_ver: str,
        opts: Mapping[str, Any] | None = None,
    ) -> tuple[str, str]:
        src_sha256 = self.hash_file(path)
        return self.make_key(namespace, src_sha256, parser_ver, opts), src_sha256

    # ── Tier A: JSON + zlib ───────────────────────────────────────────────────

    def lookup_json(
        self,
        cache_key: str,
        *,
        allow_disk_cache: bool = True,
    ) -> tuple[bool, Any]:
        if not parse_cache_enabled():
            return False, None
        hit, value = self.memory.lookup_light(cache_key)
        if hit:
            return True, copy.deepcopy(value)
        if not allow_disk_cache:
            return False, None
        raw = self.disk.get_bytes(cache_key, expected_tier=TIER_A)
        if raw is None:
            return False, None
        try:
            decoded = decode_json_zlib(raw)
        except ValueError as exc:
            self.disk.invalidate_corrupt(cache_key, str(exc))
            return False, None
        self.memory.put_light(cache_key, copy.deepcopy(decoded), size_bytes=len(raw))
        return True, decoded

    def get_json(self, cache_key: str, *, allow_disk_cache: bool = True) -> Any | None:
        hit, value = self.lookup_json(cache_key, allow_disk_cache=allow_disk_cache)
        return value if hit else None

    def put_json(
        self,
        cache_key: str,
        value: Any,
        *,
        namespace: str,
        allow_disk_cache: bool = True,
    ) -> bool:
        if not parse_cache_enabled():
            return False
        raw = encode_json_zlib(value)
        stored_mem = self.memory.put_light(cache_key, copy.deepcopy(value), size_bytes=len(raw))
        stored_disk = False
        if allow_disk_cache:
            stored_disk = (
                self.disk.put_bytes(
                    cache_key,
                    namespace=namespace,
                    tier=TIER_A,
                    ext="json.zlib",
                    data=raw,
                )
                is not None
            )
        return stored_mem or stored_disk

    def get_or_build_json(
        self,
        cache_key: str,
        builder: Callable[[], Any],
        *,
        namespace: str,
        allow_disk_cache: bool = True,
        should_stop: Callable[[], bool] | None = None,
    ) -> Any:
        if not parse_cache_enabled():
            return builder()
        hit, value = self.lookup_json(cache_key, allow_disk_cache=allow_disk_cache)
        if hit:
            return value

        def _build() -> Any:
            inner_hit, inner_value = self.lookup_json(
                cache_key, allow_disk_cache=allow_disk_cache
            )
            if inner_hit:
                return inner_value
            built = builder()
            self.put_json(
                cache_key,
                built,
                namespace=namespace,
                allow_disk_cache=allow_disk_cache,
            )
            return built

        result = self.singleflight.do(
            f"json:{cache_key}",
            _build,
            should_stop=should_stop,
        )
        return copy.deepcopy(result)

    # ── Tier A: .cadpack hybrid container ─────────────────────────────────────

    @staticmethod
    def _clone_cadpack(
        header: Mapping[str, Any],
        arrays: Mapping[str, array.array | Sequence[float]],
    ) -> tuple[dict[str, Any], dict[str, array.array]]:
        return (
            copy.deepcopy(dict(header)),
            {str(name): array.array("d", values) for name, values in arrays.items()},
        )

    def get_cadpack(
        self,
        cache_key: str,
        *,
        allow_disk_cache: bool = True,
    ) -> tuple[dict[str, Any], dict[str, array.array]] | None:
        if not parse_cache_enabled():
            return None
        hit, cached = self.memory.lookup_light(cache_key)
        if hit and isinstance(cached, tuple) and len(cached) == 2:
            return self._clone_cadpack(cached[0], cached[1])
        if not allow_disk_cache:
            return None
        raw = self.disk.get_bytes(cache_key, expected_tier=TIER_A)
        if raw is None:
            return None
        try:
            header, arrays = decode_cadpack(raw)
        except ValueError as exc:
            self.disk.invalidate_corrupt(cache_key, str(exc))
            return None
        estimated_size = len(raw) + sum(len(arr) * 8 for arr in arrays.values())
        self.memory.put_light(
            cache_key,
            self._clone_cadpack(header, arrays),
            size_bytes=estimated_size,
        )
        return header, arrays

    def put_cadpack(
        self,
        cache_key: str,
        header: Mapping[str, Any],
        arrays: Mapping[str, array.array | Sequence[float]],
        *,
        namespace: str,
        allow_disk_cache: bool = True,
    ) -> bool:
        if not parse_cache_enabled():
            return False
        raw = encode_cadpack(header, arrays)
        cloned = self._clone_cadpack(header, arrays)
        estimated_size = len(raw) + sum(len(arr) * 8 for arr in cloned[1].values())
        stored_mem = self.memory.put_light(cache_key, cloned, size_bytes=estimated_size)
        stored_disk = False
        if allow_disk_cache:
            stored_disk = (
                self.disk.put_bytes(
                    cache_key,
                    namespace=namespace,
                    tier=TIER_A,
                    ext="cadpack",
                    data=raw,
                )
                is not None
            )
        return stored_mem or stored_disk

    def get_or_build_cadpack(
        self,
        cache_key: str,
        builder: Callable[[], tuple[Mapping[str, Any], Mapping[str, array.array | Sequence[float]]]],
        *,
        namespace: str,
        allow_disk_cache: bool = True,
        should_stop: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any], dict[str, array.array]]:
        if not parse_cache_enabled():
            header, arrays = builder()
            return self._clone_cadpack(header, arrays)
        cached = self.get_cadpack(cache_key, allow_disk_cache=allow_disk_cache)
        if cached is not None:
            return cached

        def _build() -> tuple[dict[str, Any], dict[str, array.array]]:
            inner = self.get_cadpack(cache_key, allow_disk_cache=allow_disk_cache)
            if inner is not None:
                return inner
            header, arrays = builder()
            self.put_cadpack(
                cache_key,
                header,
                arrays,
                namespace=namespace,
                allow_disk_cache=allow_disk_cache,
            )
            return self._clone_cadpack(header, arrays)

        result = self.singleflight.do(
            f"cadpack:{cache_key}",
            _build,
            should_stop=should_stop,
        )
        return self._clone_cadpack(result[0], result[1])

    # ── Tier B: Binary blobs (converted files & rendered page PNGs) ───────────

    def get_blob_path(
        self,
        cache_key: str,
        *,
        allow_disk_cache: bool = True,
    ) -> Path | None:
        if not parse_cache_enabled() or not allow_disk_cache:
            return None
        return self.disk.get_blob_path(cache_key, expected_tier=TIER_B)

    def put_blob_file(
        self,
        cache_key: str,
        source_path: str | Path,
        *,
        namespace: str,
        ext: str,
        allow_disk_cache: bool = True,
    ) -> Path | None:
        if not parse_cache_enabled() or not allow_disk_cache:
            return None
        return self.disk.put_file(
            cache_key,
            namespace=namespace,
            tier=TIER_B,
            ext=ext,
            source_path=source_path,
        )

    def put_blob_bytes(
        self,
        cache_key: str,
        data: bytes,
        *,
        namespace: str,
        ext: str,
        allow_disk_cache: bool = True,
    ) -> Path | None:
        if not parse_cache_enabled() or not allow_disk_cache:
            return None
        return self.disk.put_bytes(
            cache_key,
            namespace=namespace,
            tier=TIER_B,
            ext=ext,
            data=data,
        )

    def get_or_build_blob_file(
        self,
        cache_key: str,
        builder: Callable[[], str | Path],
        *,
        namespace: str,
        ext: str,
        allow_disk_cache: bool = True,
        should_stop: Callable[[], bool] | None = None,
    ) -> Path:
        if not parse_cache_enabled() or not allow_disk_cache:
            return Path(builder())
        existing = self.get_blob_path(cache_key, allow_disk_cache=True)
        if existing is not None:
            return existing

        def _build() -> Path:
            inner = self.get_blob_path(cache_key, allow_disk_cache=True)
            if inner is not None:
                return inner
            built_path = Path(builder())
            stored = self.put_blob_file(
                cache_key,
                built_path,
                namespace=namespace,
                ext=ext,
                allow_disk_cache=True,
            )
            return stored if stored is not None else built_path

        return self.singleflight.do(
            f"blob:{cache_key}",
            _build,
            should_stop=should_stop,
        )

    # ── L1-only heavy objects (e.g. immutable CAD record tuples) ──────────────

    def get_heavy(self, cache_key: str) -> Any | None:
        if not parse_cache_enabled():
            return None
        return self.memory.get_heavy(cache_key)

    def put_heavy(self, cache_key: str, value: Any, *, size_bytes: int) -> bool:
        if not parse_cache_enabled():
            return False
        return self.memory.put_heavy(cache_key, value, size_bytes=size_bytes)

    def get_or_build_heavy(
        self,
        cache_key: str,
        builder: Callable[[], tuple[T, int]],
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> T:
        if not parse_cache_enabled():
            value, _size = builder()
            return value
        hit, cached = self.memory.lookup_heavy(cache_key)
        if hit:
            return cached

        def _build() -> T:
            inner_hit, inner_val = self.memory.lookup_heavy(cache_key)
            if inner_hit:
                return inner_val
            value, size_bytes = builder()
            self.memory.put_heavy(cache_key, value, size_bytes=size_bytes)
            return value

        return self.singleflight.do(
            f"heavy:{cache_key}",
            _build,
            should_stop=should_stop,
        )

    # ── Unified entry points for format modules ───────────────────────────────

    def _source_key(self, namespace: str, path_or_sha: str | Path, parser_ver: str,
                    opts: Mapping[str, Any] | None, allow_disk_cache: bool | None) -> tuple[str, bool]:
        """Return ``(cache_key, disk_ok)``; a bare sha needs an explicit ``allow_disk_cache``."""
        is_sha = isinstance(path_or_sha, str) and _KEY_RE.match(path_or_sha) is not None
        if allow_disk_cache is None:
            if is_sha:
                raise ValueError("allow_disk_cache is required when passing a sha256 instead of a path")
            allow_disk_cache = disk_cache_allowed(path_or_sha)
        sha = str(path_or_sha) if is_sha else self.hash_file(path_or_sha)
        return self.make_key(namespace, sha, parser_ver, opts), bool(allow_disk_cache)

    def _flight(self, key: str, build: Callable[[], T], should_stop: Callable[[], bool] | None,
                stop_errors: tuple[type[BaseException], ...]) -> T:
        def _guarded() -> T:
            try:
                return build()
            except stop_errors as exc:
                raise _StoppedInBuild("parse cache build stopped by its own task") from exc

        try:
            return self.singleflight.do(key, _guarded, should_stop=should_stop)
        except _StoppedInBuild as exc:
            raise (exc.__cause__ or exc) from None

    def get_or_compute(
        self, namespace: str, path_or_sha: str | Path, parser_ver: str, opts: Mapping[str, Any] | None,
        compute: Callable[[], Any], *,
        encode: Callable[[Any], Any] | None = None, decode: Callable[[Any], Any] | None = None,
        allow_disk_cache: bool | None = None, should_stop: Callable[[], bool] | None = None,
        stop_errors: tuple[type[BaseException], ...] = (),
    ) -> Any:
        """Cached ``compute()`` as Tier A JSON (off → ``compute()``).

        ``encode``/``decode`` map the result to/from JSON data; a ``decode`` error
        (ValueError/KeyError/TypeError) drops the entry. Disk-denied → L1 only, in a task_scope.
        """
        if not parse_cache_enabled():
            return compute()
        try:
            key, disk_ok = self._source_key(namespace, path_or_sha, parser_ver, opts, allow_disk_cache)
        except OSError as exc:
            logger.debug(f"[解析缓存] 计算源文件哈希失败，直接解析：{exc!r}")
            return compute()

        def _lookup() -> tuple[bool, Any]:
            hit, raw = self.lookup_json(key, allow_disk_cache=disk_ok)
            if not hit or decode is None:
                return hit, raw
            try:
                return True, decode(raw)
            except (ValueError, KeyError, TypeError) as exc:
                self.memory.delete(key)
                self.disk.invalidate_corrupt(key, f"{namespace}: {exc!r}")
                return False, None

        hit, value = _lookup()
        if hit:
            return value
        built_here = False

        def _build() -> Any:
            nonlocal built_here
            built_here = True
            inner_hit, inner = _lookup()
            if inner_hit:
                return inner
            value = compute()
            data = encode(value) if encode is not None else value
            try:
                if disk_ok:
                    self.put_json(key, data, namespace=namespace)
                else:
                    _put_task_scoped(self.memory, key, copy.deepcopy(data), len(encode_json_zlib(data)))
            except OSError as exc:
                logger.debug(f"[解析缓存] 写入解析缓存失败，照常返回结果：{exc!r}")
            return value

        result = self._flight(f"compute:{key}", _build, should_stop, stop_errors)
        if built_here:
            return result
        hit, value = _lookup()
        return value if hit else compute()

    def get_or_build_file_copy(
        self, namespace: str, path_or_sha: str | Path, parser_ver: str, opts: Mapping[str, Any] | None,
        dest: str | Path, build: Callable[[Path], Any], *, ext: str,
        validate: Callable[[Path], bool] | None = None, cacheable: Callable[[Any], bool] | None = None,
        allow_disk_cache: bool | None = None, should_stop: Callable[[], bool] | None = None,
        stop_errors: tuple[type[BaseException], ...] = (),
    ) -> tuple[bool, Any]:
        """Fill ``dest`` (the caller's own copy) from cache, or run ``build(dest) -> meta``.

        Returns ``(hit, meta)``; off or disk-denied → ``build(dest)``. ``cacheable(meta)``
        false (degraded conversion) is never stored or served; ``validate(dest)`` false
        drops the entry; cache write errors are only logged; if the leader stops with one
        of ``stop_errors``, each waiter builds for itself.
        """
        target = Path(dest)
        if not parse_cache_enabled():
            return False, build(target)
        try:
            blob_key, disk_ok = self._source_key(namespace, path_or_sha, parser_ver, opts, allow_disk_cache)
        except OSError as exc:
            logger.debug(f"[解析缓存] 计算源文件哈希失败，直接转换：{exc!r}")
            return False, build(target)
        if not disk_ok:
            return False, build(target)
        meta_ns = f"{namespace}.meta"
        meta_key = self.make_key(meta_ns, blob_key, parser_ver, opts)

        def _try_hit() -> tuple[bool, Any]:
            hit, meta = self.lookup_json(meta_key)
            blob = self.get_blob_path(blob_key) if hit else None
            if blob is None or (cacheable is not None and not cacheable(meta)):
                return False, None
            try:
                _copy_file_atomic(blob, target)
            except OSError as exc:
                logger.debug(f"[解析缓存] 复制缓存文件失败，按未命中处理：{exc!r}")
                return False, None
            if validate is not None and not validate(target):
                self.disk.invalidate_corrupt(blob_key, f"{namespace}: validation failed")
                self.memory.delete(meta_key)
                self.disk.delete(meta_key)
                return False, None
            return True, meta

        hit, meta = _try_hit()
        if hit:
            return True, meta
        built_here = False

        def _build() -> tuple[bool, Any]:
            nonlocal built_here
            built_here = True
            inner_hit, inner_meta = _try_hit()
            if inner_hit:
                return True, inner_meta
            built_meta = build(target)
            if cacheable is not None and not cacheable(built_meta):
                logger.debug(f"[解析缓存] {namespace} 是降级结果，不写入缓存")
            elif validate is None or validate(target):
                try:
                    if self.put_blob_file(blob_key, target, namespace=namespace, ext=ext) is not None:
                        self.put_json(meta_key, built_meta, namespace=meta_ns)
                except OSError as exc:
                    logger.debug(f"[解析缓存] 写入转换缓存失败，照常返回结果：{exc!r}")
            return False, built_meta

        result = self._flight(f"file:{blob_key}", _build, should_stop, stop_errors)
        if built_here:
            return result
        hit, meta = _try_hit()
        return (True, meta) if hit else (False, build(target))

    # ── Lifecycle & maintenance ───────────────────────────────────────────────

    def prune(self) -> PruneStats:
        self.memory.evict_expired()
        return self.disk.prune()

    def clear_memory(self) -> int:
        return self.memory.clear() + self.hasher.clear()

    def clear_all(self) -> int:
        mem_removed = self.clear_memory()
        disk_removed = self.disk.clear()
        return mem_removed + disk_removed

    def disk_entry_count(self) -> int:
        return self.disk.entry_count()

    def overview(self) -> dict[str, Any]:
        return {
            "enabled": parse_cache_enabled(),
            "memory": self.memory.stats(),
            "disk": self.disk.overview(),
        }


# ── Process singleton & unified cache cleanup ─────────────────────────────────

_DEFAULT_CACHE = SharedParseCache()


def default_parse_cache() -> SharedParseCache:
    """Return the process-wide :class:`SharedParseCache` (tracks ``settings.APP_DATA_DIR``)."""
    return _DEFAULT_CACHE


_memory_cache_clearers: dict[str, Callable[[], int | None]] = {}
_memory_cache_clearers_lock = threading.Lock()


def register_memory_cache_clearer(fn: Callable[[], int | None]) -> None:
    """Let a module's own in-process memo be wiped with the parse cache (``fn`` returns the count or None).

    Registered from the owning module at import time; registering the same function again replaces it.
    """
    with _memory_cache_clearers_lock:
        _memory_cache_clearers[f"{fn.__module__}.{fn.__qualname__}"] = fn


def clear_process_memory_caches() -> int:
    """Clear L1 parse cache, ContentHasher, and every registered module memo."""
    removed = _DEFAULT_CACHE.clear_memory()
    with _memory_cache_clearers_lock:
        clearers = list(_memory_cache_clearers.items())
    for name, fn in clearers:
        try:
            removed += fn() or 0
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            logger.debug(f"[解析缓存] 清空 {name} 失败：{exc!r}")
    return removed


def clear_all_parse_caches() -> int:
    """Clear L2 ``cache/parse-v1``, legacy ``cache/cad-dxf-v1``, and all L1 memory caches."""
    removed = _DEFAULT_CACHE.disk.clear()
    legacy = legacy_cad_cache_root()
    if legacy.exists() and not legacy.is_symlink():
        try:
            legacy_files = sum(1 for item in legacy.rglob("*") if item.is_file())
            shutil.rmtree(legacy)
            removed += legacy_files
        except OSError as exc:
            logger.warning(f"[解析缓存] 清空旧 CAD 缓存目录失败：{exc!r}")
    removed += clear_process_memory_caches()
    return removed


__all__ = [
    "CADPACK_MAGIC",
    "CADPACK_VERSION",
    "CACHE_DIRNAME",
    "CACHE_FORMAT_VERSION",
    "ContentHasher",
    "DEFAULT_ENABLED",
    "DEFAULT_TOTAL_MAX_BYTES",
    "DiskParseStore",
    "INDEX_SCHEMA_VERSION",
    "L1_HEAVY_CAP_BYTES",
    "L1_HEAVY_IDLE_TTL_SECONDS",
    "L1_HEAVY_MAX_ENTRIES",
    "L1_HEAVY_RAM_FRACTION",
    "L1_LIGHT_MAX_BYTES",
    "L1_LIGHT_MAX_ENTRIES",
    "L1_LIGHT_MAX_ENTRY_BYTES",
    "LEGACY_CAD_CACHE_DIRNAME",
    "LOW_DISK_CHECK_MIN_ENTRY_BYTES",
    "LOW_DISK_ENTRY_MULTIPLIER",
    "LOW_DISK_MIN_FREE_BYTES",
    "ORPHAN_BLOB_GRACE_SECONDS",
    "ORPHAN_PART_MAX_AGE_SECONDS",
    "PARSE_CACHE_ENV",
    "ProcessParseMemoryCache",
    "PruneStats",
    "SharedParseCache",
    "SingleFlight",
    "SingleFlightCancelled",
    "TIER_A",
    "TIER_A_MAX_BYTES",
    "TIER_A_MAX_ENTRY_BYTES",
    "TIER_A_TTL_SECONDS",
    "TIER_B",
    "TIER_B_MAX_BYTES",
    "TIER_B_MAX_ENTRY_BYTES",
    "TIER_B_TTL_SECONDS",
    "TOUCH_THROTTLE_SECONDS",
    "build_cache_key",
    "code_fingerprint",
    "clear_all_parse_caches",
    "clear_process_memory_caches",
    "decode_cadpack",
    "decode_json_zlib",
    "default_heavy_l1_max_bytes",
    "default_parse_cache",
    "default_parse_cache_root",
    "disk_cache_allowed",
    "encode_cadpack",
    "encode_json_zlib",
    "legacy_cad_cache_root",
    "normalize_options",
    "parse_cache_enabled",
    "parser_version",
    "register_disk_policy",
    "register_memory_cache_clearer",
    "set_parse_cache_enabled",
    "task_scope",
]
