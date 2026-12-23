"""CAD parse-facts (.cadpack), CadFactsSession, and L1 immutable records cache (item 184).

Provides CAD-specific caching on top of :mod:`core.parse_cache` without duplicating
CAD parsing or text-extraction rules (those remain exclusively in ``core.cad_translation``):

1. ``cad.parse_facts`` (L1 light + L2 Tier A ``.cadpack``):
   Stores option-independent structural facts for a DXF content hash:
   ``encoding``, ``proxy_probe``, ``containers`` (blocks/layers), unfiltered
   ``raw_entities``, ``unread_text``, ``geometry`` (``solid`` + ``curves`` packed
   as IEEE 754 float64 ``array('d')`` blocks, zero ``pickle``), ``short_text_rows`` /
   ``short_text_grid``, ``header_codepage``, ``has_columns``, ``entity_count``,
   and ``is_previously_translated``.

2. ``cad.records_mem`` (L1 heavy slot only, never written to disk):
   Stores immutable ``(encoding, tuple[DxfRecord, ...])`` and restored variants for
   fast in-session reuse (prefetch -> translate -> review rewrite).

3. ``CadFactsSession`` & single-call entry points (``scan_dxf_cached``,
   ``inspect_dxf_cached``, ``try_inspect_cached_dxf``, ``get_or_build_cad_proxy_probe``):
   Encapsulate all ``parse_cache_enabled()`` checks so CAD parsers/runners stay free
   of switch branches and bypass directly to the original code paths when off.
"""

from __future__ import annotations

import array
import copy
import json
import struct
import sys
import threading
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from loguru import logger

from core import parse_cache
from core.formats.cad.cad_layout import Segments
from core.formats.cad.cad_single_line import is_literal
from core.formats.cad.cad_types import CadProxyProbeResult, CadTextRun, CadTextUnit
from core.internal_switches import (
    CAD_DIMENSION_TEXT,
    CAD_MLEADER_TEXT,
    CAD_OTHER_LAYOUTS,
    is_enabled,
)

if TYPE_CHECKING:
    from core.formats.cad.cad_translation import DxfRecord

T = TypeVar("T")

CAD_PARSE_FACTS_NAMESPACE = "cad.parse_facts"
CAD_RECORDS_MEM_NAMESPACE = "cad.records_mem"
CAD_PARSE_VER = "cad-parse-1"
CAD_FACTS_SCHEMA_VERSION = 1

LEGACY_CAD_CACHE_DIRNAME = parse_cache.LEGACY_CACHE_DIRNAMES[0]

CADPACK_MAGIC = b"XLTCPK"
CADPACK_VERSION = 1
_CADPACK_MAX_ARRAYS = 256
_CADPACK_MAX_HEADER_BYTES = 64 * 1024 * 1024

_BYTES_PER_RECORD_ESTIMATE = 160
_FILE_SIZE_MEMORY_MULTIPLIER = 6

_MERGE_LOCK = threading.RLock()
_CODE_FP_LOCK = threading.Lock()
_cached_code_fingerprint: str | None = None


# ── Legacy CAD cache directory registration (B5) ─────────────────────────────


def legacy_cad_cache_root() -> Path:
    """Resolve legacy ``<APP_DATA_DIR>/cache/cad-dxf-v1`` at call time."""
    return parse_cache.default_parse_cache_root().parent / LEGACY_CAD_CACHE_DIRNAME


def ensure_legacy_cache_dir_registered() -> None:
    """Ensure legacy ``cache/cad-dxf-v1`` is registered with ``core.parse_cache``."""
    parse_cache.register_legacy_cache_dir(legacy_cad_cache_root)


ensure_legacy_cache_dir_registered()


# ── Hashing & Key helpers ─────────────────────────────────────────────────────


def resolve_parse_cache(cache: Any = None) -> parse_cache.SharedParseCache:
    """Resolve a ``SharedParseCache`` from a ``CadDxfCache``, ``SharedParseCache``, or default."""
    if isinstance(cache, parse_cache.SharedParseCache):
        return cache
    inner = getattr(cache, "parse_cache", None)
    if isinstance(inner, parse_cache.SharedParseCache):
        return inner
    return parse_cache.default_parse_cache()


def hash_cad_file(
    path: str | Path,
    *,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
) -> str:
    """Return content SHA-256 of ``path`` via ``ContentHasher``."""
    cache = parse_cache_instance or parse_cache.default_parse_cache()
    return cache.hash_file(Path(path))


def optional_hash_cad_file(
    path: str | Path,
    *,
    cache: Any = None,
) -> str:
    """Hash ``path`` only when the shared parse cache is enabled; return ``""`` when off."""
    if not parse_cache.parse_cache_enabled():
        return ""
    pc = resolve_parse_cache(cache) if cache is not None else None
    return hash_cad_file(path, parse_cache_instance=pc)


def cad_parse_switches_snapshot() -> dict[str, bool]:
    """Snapshot internal switches that alter CAD extraction / unread classification."""
    return {
        "other_layouts": bool(is_enabled(CAD_OTHER_LAYOUTS)),
        "dimension_text": bool(is_enabled(CAD_DIMENSION_TEXT)),
        "mleader_text": bool(is_enabled(CAD_MLEADER_TEXT)),
        "single_line": is_literal(),
    }


def _cad_code_fingerprint() -> str:
    global _cached_code_fingerprint
    with _CODE_FP_LOCK:
        if _cached_code_fingerprint is None:
            here = Path(__file__).resolve()
            _cached_code_fingerprint = parse_cache.code_fingerprint(
                (here, *map(here.with_name, ("cad_translation.py", "cad_layout.py", "cad_single_line.py")))
            )
        return _cached_code_fingerprint


def cad_parse_version() -> str:
    """Version stamp for ``cad.parse_facts``: parser, app, code fingerprint, and switches."""
    snap = cad_parse_switches_snapshot()
    return parse_cache.parser_version(
        CAD_PARSE_VER,
        f"code={_cad_code_fingerprint()}",
        f"ol={int(snap['other_layouts'])}",
        f"dt={int(snap['dimension_text'])}",
        f"ml={int(snap['mleader_text'])}",
        f"sl={int(snap['single_line'])}",
    )


def cad_parse_facts_key(
    dxf_sha256: str,
    *,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
) -> str:
    cache = parse_cache_instance or parse_cache.default_parse_cache()
    return cache.make_key(CAD_PARSE_FACTS_NAMESPACE, dxf_sha256, cad_parse_version(), {})


def cad_records_mem_key(
    dxf_sha256: str,
    *,
    restored: bool = False,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
) -> str:
    cache = parse_cache_instance or parse_cache.default_parse_cache()
    return cache.make_key(
        CAD_RECORDS_MEM_NAMESPACE,
        dxf_sha256,
        CAD_PARSE_VER,
        {"restored": bool(restored)},
    )


# ── .cadpack binary container codec (JSON header + float64 array('d') + zlib) ─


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


def _clone_cadpack(
    header: Mapping[str, Any],
    arrays: Mapping[str, array.array | Sequence[float]],
) -> tuple[dict[str, Any], dict[str, array.array]]:
    return (
        copy.deepcopy(dict(header)),
        {str(name): array.array("d", values) for name, values in arrays.items()},
    )


def get_cadpack(
    cache: parse_cache.SharedParseCache,
    cache_key: str,
    *,
    allow_disk_cache: bool = True,
) -> tuple[dict[str, Any], dict[str, array.array]] | None:
    """Lookup a ``.cadpack`` entry from L1 light slot or L2 Tier A disk."""
    if not parse_cache.parse_cache_enabled():
        return None
    hit, cached = cache.memory.lookup_light(cache_key)
    if hit and isinstance(cached, tuple) and len(cached) == 2:
        return _clone_cadpack(cached[0], cached[1])
    if not allow_disk_cache:
        return None
    raw = cache.disk.get_bytes(cache_key, expected_tier=parse_cache.TIER_A)
    if raw is None:
        return None
    try:
        header, arrays = decode_cadpack(raw)
    except ValueError as exc:
        cache.disk.invalidate_corrupt(cache_key, str(exc))
        return None
    estimated_size = len(raw) + sum(len(arr) * 8 for arr in arrays.values())
    cache.memory.put_light(
        cache_key,
        _clone_cadpack(header, arrays),
        size_bytes=estimated_size,
    )
    return header, arrays


def put_cadpack(
    cache: parse_cache.SharedParseCache,
    cache_key: str,
    header: Mapping[str, Any],
    arrays: Mapping[str, array.array | Sequence[float]],
    *,
    namespace: str = CAD_PARSE_FACTS_NAMESPACE,
    allow_disk_cache: bool = True,
) -> bool:
    """Store a ``.cadpack`` entry in L1 light slot and L2 Tier A disk."""
    if not parse_cache.parse_cache_enabled():
        return False
    raw = encode_cadpack(header, arrays)
    cloned = _clone_cadpack(header, arrays)
    estimated_size = len(raw) + sum(len(arr) * 8 for arr in cloned[1].values())
    stored_mem = cache.memory.put_light(cache_key, cloned, size_bytes=estimated_size)
    stored_disk = False
    if allow_disk_cache:
        stored_disk = (
            cache.disk.put_bytes(
                cache_key,
                namespace=namespace,
                tier=parse_cache.TIER_A,
                ext="cadpack",
                data=raw,
            )
            is not None
        )
    return stored_mem or stored_disk


def get_or_build_cadpack(
    cache: parse_cache.SharedParseCache,
    cache_key: str,
    builder: Callable[[], tuple[Mapping[str, Any], Mapping[str, array.array | Sequence[float]]]],
    *,
    namespace: str = CAD_PARSE_FACTS_NAMESPACE,
    allow_disk_cache: bool = True,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[dict[str, Any], dict[str, array.array]]:
    """Lookup or SingleFlight-build a ``.cadpack`` entry."""
    if not parse_cache.parse_cache_enabled():
        header, arrays = builder()
        return _clone_cadpack(header, arrays)
    cached = get_cadpack(cache, cache_key, allow_disk_cache=allow_disk_cache)
    if cached is not None:
        return cached

    def _build() -> tuple[dict[str, Any], dict[str, array.array]]:
        inner = get_cadpack(cache, cache_key, allow_disk_cache=allow_disk_cache)
        if inner is not None:
            return inner
        header, arrays = builder()
        put_cadpack(
            cache,
            cache_key,
            header,
            arrays,
            namespace=namespace,
            allow_disk_cache=allow_disk_cache,
        )
        return _clone_cadpack(header, arrays)

    result = cache.singleflight.do(
        f"cadpack:{cache_key}",
        _build,
        should_stop=should_stop,
    )
    return _clone_cadpack(result[0], result[1])


# ── Cached data structures ────────────────────────────────────────────────────


def combine_profile_rows(
    short_rows: Sequence[str],
    short_grid: Sequence[str],
) -> list[str]:
    """Combine short-text rows and grid lines identically to ``cad_translation._profile_rows``."""
    rows = list(short_rows)
    joined = {word for row in rows for word in row.split()}
    return rows + [
        line
        for line in short_grid
        if line.partition("」")[0].lstrip("「") not in joined
    ]


@dataclass(frozen=True)
class CachedCadEntity:
    """One text-candidate entity captured before lock/block-text filtering."""

    start: int
    entity_no: int
    entity_type: str
    layer: str
    requires_block_text: bool
    dimension_of: int
    is_dimension: bool
    dimension_template: str
    owner_insert: tuple[str, str] | None
    units: tuple[CadTextUnit, ...]


@dataclass
class CadParseFacts:
    """Option-independent structural facts for one DXF file."""

    schema_version: int = CAD_FACTS_SCHEMA_VERSION
    has_core_facts: bool = False
    encoding: str = ""
    record_count: int = 0
    entity_count: int = 0
    tables_start: int = -1
    tables_end: int = -1
    tables_entity_count: int = 0
    all_units_after_tables: bool = True
    header_codepage: str = ""
    has_columns: bool = False
    is_previously_translated: bool = False
    containers: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {"blocks": [], "layers": []}
    )
    block_ranges: dict[str, tuple[int, int]] = field(default_factory=dict)
    nested_inserts: dict[str, tuple[str, ...]] = field(default_factory=dict)
    insert_layers: dict[str, tuple[str, ...]] = field(default_factory=dict)
    raw_entities: tuple[CachedCadEntity, ...] = ()
    has_dimension_ranges: bool = False
    unread_text: dict[str, dict[str, int]] = field(
        default_factory=lambda: {"types": {}, "cannot_edit": {}}
    )
    has_proxy_probe: bool = False
    proxy_probe: CadProxyProbeResult | None = None
    has_profile_rows: bool = False
    short_text_rows: tuple[str, ...] = ()
    short_text_grid: tuple[str, ...] = ()
    has_geometry: bool = False
    geometry: tuple[dict[tuple[str, str], Any], dict[tuple[str, str], Any]] | None = None

    def profile_rows(self) -> list[str]:
        """Reproduce ``cad_translation._profile_rows`` from cached short-text lists."""
        return combine_profile_rows(self.short_text_rows, self.short_text_grid)


# ── CadParseFacts <-> .cadpack serialization ──────────────────────────────────


def _pack_geometry_map(
    mapping: Mapping[tuple[str, str], Any],
) -> tuple[list[list[Any]], array.array]:
    index: list[list[Any]] = []
    flat = array.array("d")
    for (kind, name), segments in mapping.items():
        offset = len(flat)
        values = getattr(segments, "values", None)
        if isinstance(values, array.array) and values.typecode == "d":
            flat.extend(values)
        else:
            for x1, y1, x2, y2 in segments:
                flat.extend((float(x1), float(y1), float(x2), float(y2)))
        length = len(flat) - offset
        index.append([str(kind), str(name), offset, length])
    return index, flat


def _unpack_geometry_map(index: Any, flat: array.array | None) -> dict[tuple[str, str], Any]:
    if not isinstance(index, list) or flat is None:
        raise ValueError("Missing geometry array or index in cadpack")
    total = len(flat)
    result: dict[tuple[str, str], Any] = {}
    for item in index:
        if not isinstance(item, list) or len(item) != 4:
            raise ValueError("Invalid geometry index entry in cadpack")
        kind, name, offset, length = item
        if (
            not isinstance(kind, str)
            or not isinstance(name, str)
            or not isinstance(offset, int)
            or not isinstance(length, int)
            or offset < 0
            or length < 0
            or length % 4 != 0
            or offset + length > total
        ):
            raise ValueError("Out-of-bounds geometry slice in cadpack")
        result[(kind, name)] = Segments.from_values(flat[offset : offset + length])
    return result


def _encode_unit(unit: CadTextUnit) -> list[Any]:
    runs = [
        [run.start, run.end, run.text, [[p0, p1] for p0, p1 in run.parts]]
        if run.parts
        else [run.start, run.end, run.text]
        for run in unit.runs
    ]
    return [
        unit.unit_id,
        unit.entity_type,
        list(unit.record_indices),
        unit.original,
        unit.plain_text,
        unit.visible,
        unit.metadata,
        runs,
        unit.derived_from,
    ]


def _decode_unit(raw: Any) -> CadTextUnit:
    if not isinstance(raw, list) or len(raw) != 9:
        raise ValueError("Invalid encoded CadTextUnit in cadpack")
    (
        unit_id,
        entity_type,
        record_indices,
        original,
        plain_text,
        visible,
        metadata,
        raw_runs,
        derived_from,
    ) = raw
    if not isinstance(record_indices, list) or not isinstance(raw_runs, list):
        raise ValueError("Invalid unit indices or runs in cadpack")
    runs: list[CadTextRun] = []
    for raw_run in raw_runs:
        if not isinstance(raw_run, list) or len(raw_run) not in (3, 4):
            raise ValueError("Invalid encoded CadTextRun in cadpack")
        parts_raw = raw_run[3] if len(raw_run) == 4 else ()
        parts = tuple((int(pair[0]), int(pair[1])) for pair in parts_raw)
        runs.append(CadTextRun(int(raw_run[0]), int(raw_run[1]), str(raw_run[2]), parts))
    return CadTextUnit(
        unit_id=str(unit_id),
        entity_type=str(entity_type),
        record_indices=tuple(int(i) for i in record_indices),
        original=str(original),
        plain_text=str(plain_text),
        visible=bool(visible),
        metadata=bool(metadata),
        runs=tuple(runs),
        derived_from=str(derived_from),
    )


def facts_to_cadpack(facts: CadParseFacts) -> tuple[dict[str, Any], dict[str, array.array]]:
    """Serialize :class:`CadParseFacts` to ``(header, arrays)`` for ``.cadpack`` storage."""
    proxy_encoded: list[Any] | None = None
    if facts.has_proxy_probe and facts.proxy_probe is not None:
        p = facts.proxy_probe
        proxy_encoded = [
            bool(p.has_proxy),
            int(p.proxy_entity_count),
            int(p.tarch_marker_count),
            list(p.markers),
            bool(p.checked),
            str(p.note),
        ]

    header: dict[str, Any] = {
        "schema_version": int(facts.schema_version),
        "has_core_facts": bool(facts.has_core_facts),
        "has_proxy_probe": bool(facts.has_proxy_probe),
        "proxy_probe": proxy_encoded,
        "has_profile_rows": bool(facts.has_profile_rows),
        "has_geometry": bool(facts.has_geometry),
    }

    if facts.has_core_facts:
        header.update(
            {
                "encoding": facts.encoding,
                "record_count": int(facts.record_count),
                "entity_count": int(facts.entity_count),
                "tables_start": int(facts.tables_start),
                "tables_end": int(facts.tables_end),
                "tables_entity_count": int(facts.tables_entity_count),
                "all_units_after_tables": bool(facts.all_units_after_tables),
                "header_codepage": facts.header_codepage,
                "has_columns": bool(facts.has_columns),
                "is_previously_translated": bool(facts.is_previously_translated),
                "containers": facts.containers,
                "block_ranges": [
                    [name, lo, hi] for name, (lo, hi) in facts.block_ranges.items()
                ],
                "nested_inserts": {
                    name: list(children) for name, children in facts.nested_inserts.items()
                },
                "insert_layers": {
                    name: list(layers) for name, layers in facts.insert_layers.items()
                },
                "has_dimension_ranges": bool(facts.has_dimension_ranges),
                "unread_text": facts.unread_text,
                "raw_entities": [
                    [
                        ent.start,
                        ent.entity_no,
                        ent.entity_type,
                        ent.layer,
                        ent.requires_block_text,
                        ent.dimension_of,
                        ent.is_dimension,
                        ent.dimension_template,
                        list(ent.owner_insert) if ent.owner_insert is not None else None,
                        [_encode_unit(unit) for unit in ent.units],
                    ]
                    for ent in facts.raw_entities
                ],
            }
        )

    if facts.has_profile_rows:
        header["short_text_rows"] = list(facts.short_text_rows)
        header["short_text_grid"] = list(facts.short_text_grid)

    arrays: dict[str, array.array] = {}
    if facts.has_geometry and facts.geometry is not None:
        solid_index, solid_arr = _pack_geometry_map(facts.geometry[0])
        curves_index, curves_arr = _pack_geometry_map(facts.geometry[1])
        header["solid_index"] = solid_index
        header["curves_index"] = curves_index
        arrays["solid"] = solid_arr
        arrays["curves"] = curves_arr

    return header, arrays


def cadpack_to_facts(
    header: Mapping[str, Any],
    arrays: Mapping[str, array.array],
) -> CadParseFacts:
    """Deserialize and validate ``(header, arrays)`` into :class:`CadParseFacts`."""
    if header.get("schema_version") != CAD_FACTS_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported cad.parse_facts schema_version: {header.get('schema_version')!r}"
        )

    has_proxy_probe = bool(header.get("has_proxy_probe", False))
    proxy_probe: CadProxyProbeResult | None = None
    if has_proxy_probe:
        raw_proxy = header.get("proxy_probe")
        if not isinstance(raw_proxy, list) or len(raw_proxy) != 6:
            raise ValueError("Invalid proxy_probe payload in cadpack")
        proxy_probe = CadProxyProbeResult(
            has_proxy=bool(raw_proxy[0]),
            proxy_entity_count=int(raw_proxy[1]),
            tarch_marker_count=int(raw_proxy[2]),
            markers=tuple(str(m) for m in raw_proxy[3]),
            checked=bool(raw_proxy[4]),
            note=str(raw_proxy[5]),
        )

    facts = CadParseFacts(
        schema_version=CAD_FACTS_SCHEMA_VERSION,
        has_core_facts=bool(header.get("has_core_facts", False)),
        has_proxy_probe=has_proxy_probe,
        proxy_probe=proxy_probe,
        has_profile_rows=bool(header.get("has_profile_rows", False)),
        has_geometry=bool(header.get("has_geometry", False)),
    )

    if facts.has_core_facts:
        facts.encoding = str(header["encoding"])
        facts.record_count = int(header["record_count"])
        facts.entity_count = int(header["entity_count"])
        facts.tables_start = int(header["tables_start"])
        facts.tables_end = int(header["tables_end"])
        facts.tables_entity_count = int(header["tables_entity_count"])
        facts.all_units_after_tables = bool(header["all_units_after_tables"])
        facts.header_codepage = str(header["header_codepage"])
        facts.has_columns = bool(header["has_columns"])
        facts.is_previously_translated = bool(header["is_previously_translated"])

        raw_containers = header.get("containers")
        if not isinstance(raw_containers, dict):
            raise ValueError("Invalid containers in cadpack")
        facts.containers = {
            "blocks": [dict(item) for item in raw_containers.get("blocks", ())],
            "layers": [dict(item) for item in raw_containers.get("layers", ())],
        }

        raw_block_ranges = header.get("block_ranges")
        if not isinstance(raw_block_ranges, list):
            raise ValueError("Invalid block_ranges in cadpack")
        facts.block_ranges = {
            str(item[0]): (int(item[1]), int(item[2])) for item in raw_block_ranges
        }

        raw_nested = header.get("nested_inserts")
        if not isinstance(raw_nested, dict):
            raise ValueError("Invalid nested_inserts in cadpack")
        facts.nested_inserts = {
            str(k): tuple(str(v) for v in vals) for k, vals in raw_nested.items()
        }

        raw_insert_layers = header.get("insert_layers")
        if not isinstance(raw_insert_layers, dict):
            raise ValueError("Invalid insert_layers in cadpack")
        facts.insert_layers = {
            str(k): tuple(str(v) for v in vals) for k, vals in raw_insert_layers.items()
        }

        facts.has_dimension_ranges = bool(header.get("has_dimension_ranges", False))

        raw_unread = header.get("unread_text")
        if not isinstance(raw_unread, dict):
            raise ValueError("Invalid unread_text in cadpack")
        facts.unread_text = {
            "types": {str(k): int(v) for k, v in (raw_unread.get("types") or {}).items()},
            "cannot_edit": {
                str(k): int(v) for k, v in (raw_unread.get("cannot_edit") or {}).items()
            },
        }

        raw_entities_list = header.get("raw_entities")
        if not isinstance(raw_entities_list, list):
            raise ValueError("Invalid raw_entities in cadpack")
        entities: list[CachedCadEntity] = []
        for raw_ent in raw_entities_list:
            if not isinstance(raw_ent, list) or len(raw_ent) != 10:
                raise ValueError("Invalid encoded CachedCadEntity in cadpack")
            owner_raw = raw_ent[8]
            owner_insert = (
                (str(owner_raw[0]), str(owner_raw[1]))
                if isinstance(owner_raw, list) and len(owner_raw) == 2
                else None
            )
            entities.append(
                CachedCadEntity(
                    start=int(raw_ent[0]),
                    entity_no=int(raw_ent[1]),
                    entity_type=str(raw_ent[2]),
                    layer=str(raw_ent[3]),
                    requires_block_text=bool(raw_ent[4]),
                    dimension_of=int(raw_ent[5]),
                    is_dimension=bool(raw_ent[6]),
                    dimension_template=str(raw_ent[7]),
                    owner_insert=owner_insert,
                    units=tuple(_decode_unit(u) for u in raw_ent[9]),
                )
            )
        facts.raw_entities = tuple(entities)

    if facts.has_profile_rows:
        facts.short_text_rows = tuple(str(item) for item in header.get("short_text_rows", ()))
        facts.short_text_grid = tuple(str(item) for item in header.get("short_text_grid", ()))

    if facts.has_geometry:
        solid = _unpack_geometry_map(header.get("solid_index"), arrays.get("solid"))
        curves = _unpack_geometry_map(header.get("curves_index"), arrays.get("curves"))
        facts.geometry = (solid, curves)

    return facts


# ── Table-delta validation ────────────────────────────────────────────────────


def can_apply_table_delta(
    records: Sequence[Any],
    facts: CadParseFacts,
    record_delta: int,
) -> bool:
    """Return True iff table-only record insertions preserve unit index shift invariants."""
    if not facts.has_core_facts or not facts.all_units_after_tables:
        return False
    if len(records) != facts.record_count + record_delta:
        return False
    if record_delta == 0:
        return True
    if facts.tables_start < 0 or facts.tables_end <= facts.tables_start:
        return False
    shifted_end = facts.tables_end + record_delta
    if shifted_end < 0 or shifted_end >= len(records):
        return False
    end_rec = records[shifted_end]
    if end_rec.code != 0 or end_rec.value.strip().upper() != "ENDSEC":
        return False
    if facts.raw_entities:
        first = facts.raw_entities[0]
        shifted_start = first.start + record_delta
        if shifted_start < 0 or shifted_start >= len(records):
            return False
        first_rec = records[shifted_start]
        if first_rec.code != 0 or first_rec.value.strip().upper() != first.entity_type:
            return False
    return True


def compute_tables_entity_delta(
    records: Sequence[Any],
    facts: CadParseFacts,
    record_delta: int,
) -> int:
    """Count net ``code == 0`` records added inside TABLES (scans only TABLES)."""
    if record_delta == 0:
        return 0
    shifted_end = facts.tables_end + record_delta
    after_count = sum(1 for r in records[facts.tables_start : shifted_end] if r.code == 0)
    return after_count - facts.tables_entity_count


# ── SharedParseCache load / merge / store operations ──────────────────────────


def _merge_facts(base: CadParseFacts | None, incoming: CadParseFacts) -> CadParseFacts:
    """Merge partial sections so lazy enrichments never overwrite earlier sections."""
    if base is None:
        return incoming
    merged = copy.copy(incoming)
    if not merged.has_core_facts and base.has_core_facts:
        merged.has_core_facts = True
        merged.encoding = base.encoding
        merged.record_count = base.record_count
        merged.entity_count = base.entity_count
        merged.tables_start = base.tables_start
        merged.tables_end = base.tables_end
        merged.tables_entity_count = base.tables_entity_count
        merged.all_units_after_tables = base.all_units_after_tables
        merged.header_codepage = base.header_codepage
        merged.has_columns = base.has_columns
        merged.is_previously_translated = base.is_previously_translated
        merged.containers = base.containers
        merged.block_ranges = base.block_ranges
        merged.nested_inserts = base.nested_inserts
        merged.insert_layers = base.insert_layers
        merged.raw_entities = base.raw_entities
        merged.has_dimension_ranges = base.has_dimension_ranges
        merged.unread_text = base.unread_text
    if not merged.has_proxy_probe and base.has_proxy_probe:
        merged.has_proxy_probe = True
        merged.proxy_probe = base.proxy_probe
    if not merged.has_profile_rows and base.has_profile_rows:
        merged.has_profile_rows = True
        merged.short_text_rows = base.short_text_rows
        merged.short_text_grid = base.short_text_grid
    if not merged.has_geometry and base.has_geometry:
        merged.has_geometry = True
        merged.geometry = base.geometry
    return merged


def load_cad_parse_facts(
    dxf_sha256: str,
    *,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
) -> CadParseFacts | None:
    """Load ``CadParseFacts`` from L1/L2 by DXF content hash, or ``None`` on miss."""
    if not parse_cache.parse_cache_enabled():
        return None
    cache = parse_cache_instance or parse_cache.default_parse_cache()
    key = cad_parse_facts_key(dxf_sha256, parse_cache_instance=cache)
    raw = get_cadpack(cache, key)
    if raw is None:
        return None
    header, arrays = raw
    try:
        return cadpack_to_facts(header, arrays)
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning(f"[CAD] 解析缓存条目损坏，已自动清理：{exc}")
        cache.memory.delete(key)
        cache.disk.invalidate_corrupt(key, str(exc))
        return None


def store_cad_parse_facts(
    dxf_sha256: str,
    facts: CadParseFacts,
    *,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
) -> CadParseFacts:
    """Merge ``facts`` with any existing cached sections and store in L1 + L2 ``.cadpack``."""
    if not parse_cache.parse_cache_enabled():
        return facts
    cache = parse_cache_instance or parse_cache.default_parse_cache()
    key = cad_parse_facts_key(dxf_sha256, parse_cache_instance=cache)
    with _MERGE_LOCK:
        existing = load_cad_parse_facts(dxf_sha256, parse_cache_instance=cache)
        merged = _merge_facts(existing, facts)
        try:
            header, arrays = facts_to_cadpack(merged)
            put_cadpack(cache, key, header, arrays, namespace=CAD_PARSE_FACTS_NAMESPACE)
        except (OSError, ValueError, TypeError) as exc:
            logger.debug(f"[CAD] 写入解析事实缓存失败（降级忽略）：{exc!r}")
        return merged


def load_cad_parse_facts_for_dxf(
    path: str | Path,
    *,
    dxf_sha256: str | None = None,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
) -> CadParseFacts | None:
    """Lookup cached ``CadParseFacts`` for a DXF file path without parsing on miss."""
    if not parse_cache.parse_cache_enabled():
        return None
    cache = parse_cache_instance or parse_cache.default_parse_cache()
    try:
        sha = dxf_sha256 or cache.hash_file(Path(path))
    except OSError as exc:
        logger.debug(f"[CAD] 计算 DXF 哈希失败，按缓存未命中处理：{exc!r}")
        return None
    return load_cad_parse_facts(sha, parse_cache_instance=cache)


def get_or_build_cad_parse_facts(
    path: str | Path,
    *,
    build_facts: Callable[[Path], CadParseFacts],
    dxf_sha256: str | None = None,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
    should_stop: Callable[[], bool] | None = None,
    stop_error: type[BaseException] | None = None,
) -> CadParseFacts:
    """Load core ``CadParseFacts`` for ``path``, calling ``build_facts`` under SingleFlight on miss."""
    target = Path(path)
    if not parse_cache.parse_cache_enabled():
        return build_facts(target)

    cache = parse_cache_instance or parse_cache.default_parse_cache()
    sha = dxf_sha256 or cache.hash_file(target)
    existing = load_cad_parse_facts(sha, parse_cache_instance=cache)
    if existing is not None and existing.has_core_facts:
        return existing

    key = cad_parse_facts_key(sha, parse_cache_instance=cache)

    def _build() -> CadParseFacts:
        inner = load_cad_parse_facts(sha, parse_cache_instance=cache)
        if inner is not None and inner.has_core_facts:
            return inner
        facts = build_facts(target)
        return store_cad_parse_facts(sha, facts, parse_cache_instance=cache)

    try:
        return cache.singleflight.do(
            f"{CAD_PARSE_FACTS_NAMESPACE}:core:{key}",
            _build,
            should_stop=should_stop,
        )
    except parse_cache.SingleFlightCancelled as exc:
        if stop_error is not None:
            raise stop_error("任务已停止。") from exc
        raise


def get_or_build_cad_proxy_probe(
    dxf_path: str | Path,
    *,
    probe_fn: Callable[[Path], T],
    unchecked_factory: Callable[[], T],
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
    max_bytes: int = 32 * 1024 * 1024,
) -> T:
    """Return cached ``CadProxyProbeResult`` for a DXF file, or probe and cache it."""
    target = Path(dxf_path)
    if not parse_cache.parse_cache_enabled() or max_bytes != 32 * 1024 * 1024:
        return probe_fn(target)

    if not target.is_file():
        return unchecked_factory()

    cache = parse_cache_instance or parse_cache.default_parse_cache()
    try:
        sha = cache.hash_file(target)
    except OSError as exc:
        logger.debug(f"[CAD 体检] 读取 DXF 哈希失败，直接体检：{exc!r}")
        return probe_fn(target)

    existing = load_cad_parse_facts(sha, parse_cache_instance=cache)
    if existing is not None and existing.has_proxy_probe and existing.proxy_probe is not None:
        return existing.proxy_probe  # type: ignore[return-value]

    result = probe_fn(target)
    if getattr(result, "checked", False):
        store_cad_parse_facts(
            sha,
            CadParseFacts(has_proxy_probe=True, proxy_probe=result),  # type: ignore[arg-type]
            parse_cache_instance=cache,
        )
    return result


# ── L1 heavy slot: immutable tuple[DxfRecord, ...] ────────────────────────────


def _estimate_records_memory_bytes(records: Sequence[Any], file_size: int) -> int:
    return max(
        len(records) * _BYTES_PER_RECORD_ESTIMATE,
        file_size * _FILE_SIZE_MEMORY_MULTIPLIER,
        1024,
    )


def load_dxf_records_cached(
    path: str | Path,
    *,
    detect_encoding: Callable[[Path], str],
    read_records: Callable[[Path, str], list[DxfRecord]],
    dxf_sha256: str | None = None,
    known_encoding: str | None = None,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
    should_stop: Callable[[], bool] | None = None,
    stop_error: type[BaseException] | None = None,
) -> tuple[str, list[DxfRecord]]:
    """Read writable DXF records via L1 ``cad.records_mem`` (shallow list copy on hit)."""
    target = Path(path)
    if not parse_cache.parse_cache_enabled():
        encoding = detect_encoding(target)
        return encoding, read_records(target, encoding)

    cache = parse_cache_instance or parse_cache.default_parse_cache()
    sha = dxf_sha256 or cache.hash_file(target)
    key = cad_records_mem_key(sha, restored=False, parse_cache_instance=cache)

    def _build() -> tuple[tuple[str, tuple[Any, ...]], int]:
        encoding = known_encoding or ""
        if encoding:
            try:
                records = read_records(target, encoding)
            except UnicodeError as exc:
                logger.debug(f"[CAD] 缓存编码 {encoding} 读取失败，重新探测编码：{exc!r}")
                encoding = detect_encoding(target)
                records = read_records(target, encoding)
        else:
            encoding = detect_encoding(target)
            records = read_records(target, encoding)
        try:
            file_size = target.stat().st_size
        except OSError as exc:
            logger.debug(f"[CAD] 读取 DXF 大小失败（估算内存）：{exc!r}")
            file_size = 0
        estimated = _estimate_records_memory_bytes(records, file_size)
        return (encoding, tuple(records)), estimated

    try:
        encoding, records_tuple = cache.get_or_build_heavy(key, _build, should_stop=should_stop)
    except parse_cache.SingleFlightCancelled as exc:
        if stop_error is not None:
            raise stop_error("任务已停止。") from exc
        raise
    return encoding, list(records_tuple)


def get_restored_dxf_records_cached(
    dxf_sha256: str,
    *,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
) -> tuple[str, list[DxfRecord], int] | None:
    """Return cached restored records ``(encoding, list_copy, restored_count)`` from L1."""
    if not parse_cache.parse_cache_enabled():
        return None
    cache = parse_cache_instance or parse_cache.default_parse_cache()
    key = cad_records_mem_key(dxf_sha256, restored=True, parse_cache_instance=cache)
    cached = cache.get_heavy(key)
    if cached is None or not isinstance(cached, tuple) or len(cached) != 3:
        return None
    encoding, records_tuple, restored_count = cached
    return str(encoding), list(records_tuple), int(restored_count)


def put_restored_dxf_records_cached(
    dxf_sha256: str,
    encoding: str,
    records: Sequence[Any],
    restored_count: int,
    *,
    file_size: int = 0,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
) -> bool:
    """Store immutable restored DXF records in L1 heavy slot (never persisted to disk)."""
    if not parse_cache.parse_cache_enabled():
        return False
    cache = parse_cache_instance or parse_cache.default_parse_cache()
    key = cad_records_mem_key(dxf_sha256, restored=True, parse_cache_instance=cache)
    estimated = _estimate_records_memory_bytes(records, file_size)
    return cache.put_heavy(key, (encoding, tuple(records), int(restored_count)), size_bytes=estimated)


# ── Single-call scan / inspect entry points ───────────────────────────────────


def scan_dxf_cached(
    dxf_path: Path,
    *,
    is_small_enough: Callable[[Path], bool],
    build_facts: Callable[[Path], CadParseFacts],
    summarize_facts: Callable[[CadParseFacts], T],
    summarize_direct: Callable[[Path], T],
    swallow_os_error: bool = False,
    cache: Any = None,
) -> tuple[str, T | None]:
    """Scan a DXF via ``cad.parse_facts`` when enabled, or pass straight through when off.

    Returns ``("ok", summary)``, ``("pending", None)``, or ``("cache_error", None)``.
    """
    if not parse_cache.parse_cache_enabled():
        if not is_small_enough(dxf_path):
            return "pending", None
        return "ok", summarize_direct(dxf_path)

    pc = resolve_parse_cache(cache) if cache is not None else None
    try:
        facts = load_cad_parse_facts_for_dxf(dxf_path, parse_cache_instance=pc)
        if facts is not None and facts.has_core_facts:
            return "ok", summarize_facts(facts)
        if not is_small_enough(dxf_path):
            return "pending", None
        facts = get_or_build_cad_parse_facts(
            dxf_path,
            build_facts=build_facts,
            parse_cache_instance=pc,
        )
        return "ok", summarize_facts(facts)
    except OSError as exc:
        if not swallow_os_error:
            raise
        logger.debug(f"[CAD] 读取缓存 DXF 失败，按待统计处理：{exc!r}")
        return "cache_error", None


def inspect_dxf_cached(
    dxf_path: Path,
    *,
    build_facts: Callable[[Path], CadParseFacts],
    inspect_facts: Callable[[CadParseFacts], T],
    inspect_direct: Callable[[Path], T],
    dxf_sha256: str | None = None,
    cache: Any = None,
) -> T:
    """Inspect a DXF via ``cad.parse_facts`` when enabled, or call ``inspect_direct`` when off."""
    if not parse_cache.parse_cache_enabled():
        return inspect_direct(dxf_path)
    pc = resolve_parse_cache(cache) if cache is not None else None
    facts = get_or_build_cad_parse_facts(
        dxf_path,
        build_facts=build_facts,
        dxf_sha256=dxf_sha256 or None,
        parse_cache_instance=pc,
    )
    return inspect_facts(facts)


def try_inspect_cached_dxf(
    dxf_path: Path,
    *,
    build_facts: Callable[[Path], CadParseFacts],
    inspect_facts: Callable[[CadParseFacts], T],
    inspect_direct: Callable[[Path], T],
    cache: Any = None,
) -> T | None:
    """Inspect a pre-converted cached DXF; when cache is on, ``OSError`` falls back to ``None``."""
    if not parse_cache.parse_cache_enabled():
        return inspect_direct(dxf_path)
    try:
        return inspect_dxf_cached(
            dxf_path,
            build_facts=build_facts,
            inspect_facts=inspect_facts,
            inspect_direct=inspect_direct,
            cache=cache,
        )
    except OSError as exc:
        logger.debug(f"[CAD] 缓存 DXF 在读取前失效，改由转换器重新转换：{exc!r}")
        return None


# ── CadFactsSession: per-drawing session object for translate & profile ───────


class CadFactsSession:
    """Holds per-drawing ``CadParseFacts`` state and lazy enrichments for one DXF.

    When ``parse_cache_enabled()`` is False, acts as a zero-overhead pass-through that
    invokes the caller's original builders without touching the cache or hashing files.
    """

    def __init__(
        self,
        dxf_path: Path,
        *,
        active: bool,
        dxf_sha256: str = "",
        parse_cache_instance: parse_cache.SharedParseCache | None = None,
        facts: CadParseFacts | None = None,
    ) -> None:
        self._dxf_path = dxf_path
        self._active = active
        self._dxf_sha256 = dxf_sha256
        self._cache = parse_cache_instance
        self._facts = facts
        self._facts_usable = False

    @classmethod
    def open(
        cls,
        dxf_path: str | Path,
        *,
        dxf_sha256: str = "",
        cache: Any = None,
    ) -> CadFactsSession:
        path = Path(dxf_path)
        if not parse_cache.parse_cache_enabled():
            return cls(path, active=False)
        pc = resolve_parse_cache(cache) if cache is not None else None
        sha = dxf_sha256 or hash_cad_file(path, parse_cache_instance=pc)
        facts = load_cad_parse_facts(sha, parse_cache_instance=pc)
        return cls(path, active=True, dxf_sha256=sha, parse_cache_instance=pc, facts=facts)

    def load_and_restore_records(
        self,
        *,
        detect_encoding: Callable[[Path], str],
        read_records: Callable[[Path, str], list[DxfRecord]],
        build_core_facts: Callable[[Sequence[DxfRecord], str], CadParseFacts],
        restore_fn: Callable[[list[DxfRecord]], int],
        should_stop: Callable[[], bool] | None = None,
        stop_error: type[BaseException] | None = None,
    ) -> tuple[str, list[DxfRecord], int]:
        """Load writable records (reusing L1 ``cad.records_mem``) and restore previous runs."""
        if not self._active:
            encoding = detect_encoding(self._dxf_path)
            records = read_records(self._dxf_path, encoding)
            return encoding, records, restore_fn(records)

        if (
            self._facts is not None
            and self._facts.has_core_facts
            and self._facts.is_previously_translated
        ):
            restored_hit = get_restored_dxf_records_cached(
                self._dxf_sha256,
                parse_cache_instance=self._cache,
            )
            if restored_hit is not None:
                return restored_hit

        encoding, records = load_dxf_records_cached(
            self._dxf_path,
            detect_encoding=detect_encoding,
            read_records=read_records,
            dxf_sha256=self._dxf_sha256,
            known_encoding=(
                self._facts.encoding
                if (self._facts is not None and self._facts.has_core_facts)
                else None
            ),
            parse_cache_instance=self._cache,
            should_stop=should_stop,
            stop_error=stop_error,
        )
        if self._facts is None or not self._facts.has_core_facts:
            self._facts = store_cad_parse_facts(
                self._dxf_sha256,
                build_core_facts(records, encoding),
                parse_cache_instance=self._cache,
            )

        if self._facts is not None and self._facts.has_core_facts and not self._facts.is_previously_translated:
            return encoding, records, 0

        restored = restore_fn(records)
        if restored > 0:
            try:
                dxf_size = self._dxf_path.stat().st_size
            except OSError as exc:
                logger.debug(f"[CAD] 读取 DXF 大小失败（L1 还原记录缓存）：{exc!r}")
                dxf_size = 0
            put_restored_dxf_records_cached(
                self._dxf_sha256,
                encoding,
                records,
                restored,
                file_size=dxf_size,
                parse_cache_instance=self._cache,
            )
        return encoding, records, restored

    def prepare_units(
        self,
        records: Sequence[DxfRecord],
        *,
        restored: int,
        record_delta: int,
        filter_from_facts: Callable[[CadParseFacts, int, int], list[CadTextUnit]],
        extract_direct: Callable[[], list[CadTextUnit]],
        unread_direct: Callable[[], dict[str, dict[str, int]]],
    ) -> tuple[int, list[CadTextUnit], dict[str, dict[str, int]]]:
        """Return ``(scanned_entities, units, unread_summary)`` via cached facts or direct extraction."""
        usable = (
            self._active
            and restored == 0
            and self._facts is not None
            and self._facts.has_core_facts
            and can_apply_table_delta(records, self._facts, record_delta)
        )
        self._facts_usable = usable
        if usable and self._facts is not None:
            entity_delta = compute_tables_entity_delta(records, self._facts, record_delta)
            scanned_entities = self._facts.entity_count + entity_delta
            units = filter_from_facts(self._facts, record_delta, entity_delta)
            return scanned_entities, units, copy.deepcopy(self._facts.unread_text)
        scanned_entities = sum(1 for r in records if r.code == 0)
        return scanned_entities, extract_direct(), unread_direct()

    def cached_geometry(
        self,
    ) -> tuple[dict[tuple[str, str], Any], dict[tuple[str, str], Any]] | None:
        """Return cached ``(solid, curves)`` geometry if usable and already stored, else ``None``."""
        if (
            self._facts_usable
            and self._facts is not None
            and self._facts.has_geometry
            and self._facts.geometry is not None
        ):
            return self._facts.geometry
        return None

    def remember_geometry(
        self,
        geom: tuple[dict[tuple[str, str], Any], dict[tuple[str, str], Any]],
    ) -> None:
        """Store geometry computed by a caller (e.g. V3 note blocks) into ``cad.parse_facts``."""
        if self._facts_usable and self._facts is not None and not self._facts.has_geometry:
            self._facts = store_cad_parse_facts(
                self._dxf_sha256,
                CadParseFacts(has_geometry=True, geometry=geom),
                parse_cache_instance=self._cache,
            )

    def geometry(
        self,
        build_fn: Callable[[], tuple[dict[tuple[str, str], Any], dict[tuple[str, str], Any]]],
    ) -> tuple[dict[tuple[str, str], Any], dict[tuple[str, str], Any]]:
        """Return cached geometry or compute and persist it when the session is cache-usable."""
        cached = self.cached_geometry()
        if cached is not None:
            return cached
        built = build_fn()
        self.remember_geometry(built)
        return built

    def profile_rows(
        self,
        build_fn: Callable[[], tuple[Sequence[str], Sequence[str]]],
    ) -> list[str]:
        """Return cached short-text profile rows or compute and persist them."""
        if self._facts_usable and self._facts is not None and self._facts.has_profile_rows:
            return self._facts.profile_rows()
        s_rows, s_grid = build_fn()
        if self._facts_usable and self._facts is not None and self._dxf_sha256:
            self._facts = store_cad_parse_facts(
                self._dxf_sha256,
                CadParseFacts(
                    has_profile_rows=True,
                    short_text_rows=tuple(s_rows),
                    short_text_grid=tuple(s_grid),
                ),
                parse_cache_instance=self._cache,
            )
            return self._facts.profile_rows()
        return combine_profile_rows(s_rows, s_grid)

    def read_profile_inputs(
        self,
        *,
        detect_encoding: Callable[[Path], str],
        read_records: Callable[[Path, str], list[DxfRecord]],
        build_core_facts: Callable[[Sequence[DxfRecord], str], CadParseFacts],
        build_profile_rows: Callable[[Sequence[DxfRecord]], tuple[Sequence[str], Sequence[str]]],
        filter_units: Callable[[CadParseFacts], list[CadTextUnit]],
        has_candidates: Callable[[Sequence[CadTextUnit]], bool],
        fallback_from_records: Callable[[list[DxfRecord]], tuple[list[str], list[str]] | None],
        fallback_direct: Callable[[Path], tuple[list[str], list[str]] | None],
    ) -> tuple[list[str], list[str]] | None:
        """Read ``(texts, profile_rows)`` for drawing-profile prefetch using cached facts."""
        if not self._active:
            return fallback_direct(self._dxf_path)

        if (
            self._facts is not None
            and self._facts.has_core_facts
            and not self._facts.is_previously_translated
            and self._facts.has_profile_rows
        ):
            units = filter_units(self._facts)
            if not has_candidates(units):
                return None
            return [unit.plain_text for unit in units], self._facts.profile_rows()

        encoding, records = load_dxf_records_cached(
            self._dxf_path,
            detect_encoding=detect_encoding,
            read_records=read_records,
            dxf_sha256=self._dxf_sha256,
            known_encoding=(
                self._facts.encoding
                if (self._facts is not None and self._facts.has_core_facts)
                else None
            ),
            parse_cache_instance=self._cache,
        )
        if self._facts is None or not self._facts.has_core_facts:
            self._facts = store_cad_parse_facts(
                self._dxf_sha256,
                build_core_facts(records, encoding),
                parse_cache_instance=self._cache,
            )
        if not self._facts.is_previously_translated:
            if not self._facts.has_profile_rows:
                s_rows, s_grid = build_profile_rows(records)
                self._facts = store_cad_parse_facts(
                    self._dxf_sha256,
                    CadParseFacts(
                        has_profile_rows=True,
                        short_text_rows=tuple(s_rows),
                        short_text_grid=tuple(s_grid),
                    ),
                    parse_cache_instance=self._cache,
                )
            units = filter_units(self._facts)
            if not has_candidates(units):
                return None
            return [unit.plain_text for unit in units], self._facts.profile_rows()

        return fallback_from_records(records)


__all__ = [
    "CADPACK_MAGIC",
    "CADPACK_VERSION",
    "CAD_FACTS_SCHEMA_VERSION",
    "CAD_PARSE_FACTS_NAMESPACE",
    "CAD_PARSE_VER",
    "CAD_RECORDS_MEM_NAMESPACE",
    "LEGACY_CAD_CACHE_DIRNAME",
    "CadFactsSession",
    "CadParseFacts",
    "CachedCadEntity",
    "cad_parse_facts_key",
    "cad_parse_switches_snapshot",
    "cad_parse_version",
    "cad_records_mem_key",
    "cadpack_to_facts",
    "can_apply_table_delta",
    "combine_profile_rows",
    "compute_tables_entity_delta",
    "decode_cadpack",
    "encode_cadpack",
    "ensure_legacy_cache_dir_registered",
    "facts_to_cadpack",
    "get_cadpack",
    "get_or_build_cad_parse_facts",
    "get_or_build_cad_proxy_probe",
    "get_or_build_cadpack",
    "get_restored_dxf_records_cached",
    "hash_cad_file",
    "inspect_dxf_cached",
    "legacy_cad_cache_root",
    "load_cad_parse_facts",
    "load_cad_parse_facts_for_dxf",
    "load_dxf_records_cached",
    "optional_hash_cad_file",
    "put_cadpack",
    "put_restored_dxf_records_cached",
    "resolve_parse_cache",
    "scan_dxf_cached",
    "store_cad_parse_facts",
    "try_inspect_cached_dxf",
]
