"""CAD parse-facts (.cadpack) and L1 immutable records cache (PR 2, item 184).

Provides two CAD-specific layers on top of :mod:`core.parse_cache`:

1. ``cad.parse_facts`` (L1 light + L2 Tier A ``.cadpack``):
   Stores option-independent structural facts for a DXF content hash:
   ``encoding``, ``proxy_probe``, ``containers`` (blocks/layers), unfiltered
   ``raw_entities`` (with lock-filtering metadata and ``CadTextRun``s),
   ``unread_text``, ``geometry`` (``solid`` + ``curves`` packed as raw IEEE 754
   float64 ``array('d')`` blocks, zero ``pickle``), ``short_text_rows`` /
   ``short_text_grid``, ``header_codepage``, ``has_columns``, ``entity_count``,
   and ``is_previously_translated``.
   Query-time options (``target_lang``, ``source_lang``, ``display_mode``,
   ``locked_blocks``, ``locked_layers``, ``include_block_text``,
   ``translation_font``, fit settings) are intentionally excluded from the key
   and applied in memory in microseconds.

2. ``cad.records_mem`` (L1 heavy slot only, never written to disk):
   Stores immutable ``(encoding, tuple[DxfRecord, ...], restored_count)`` for
   fast in-session reuse (e.g. prefetch -> translate -> review rewrite),
   bounded by ``min(1.5 GiB, 15% RAM)`` and 10-minute idle TTL.

Kill switch ``TRANSLATOR_PARSE_CACHE=0`` bypasses both layers completely.
"""

from __future__ import annotations

import array
import copy
import fnmatch
import hashlib
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from app_meta import APP_VERSION
from core import parse_cache

if TYPE_CHECKING:
    from core.cad_scan import CadProxyProbeResult
    from core.cad_translation import CadLockReport, CadTextUnit, DxfRecord

CAD_PARSE_FACTS_NAMESPACE = "cad.parse_facts"
CAD_RECORDS_MEM_NAMESPACE = "cad.records_mem"
# Bump CAD_PARSE_VER when the extraction code changes within one app version (dev builds);
# released upgrades are covered by APP_VERSION in ``cad_parse_version``.
CAD_PARSE_VER = "cad-parse-1"
CAD_FACTS_SCHEMA_VERSION = 1

_HASH_CHUNK_BYTES = 1024 * 1024
_BYTES_PER_RECORD_ESTIMATE = 160
_FILE_SIZE_MEMORY_MULTIPLIER = 6

_MERGE_LOCK = threading.RLock()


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
    """Return content SHA-256 of ``path`` using ``ContentHasher`` when cache is enabled."""
    target = Path(path)
    if parse_cache.parse_cache_enabled():
        cache = parse_cache_instance or parse_cache.default_parse_cache()
        return cache.hash_file(target)
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def cad_parse_switches_snapshot() -> dict[str, bool]:
    """Snapshot internal switches that alter CAD extraction / unread classification."""
    from core.internal_switches import (
        CAD_DIMENSION_TEXT,
        CAD_MLEADER_TEXT,
        CAD_OTHER_LAYOUTS,
        is_enabled,
    )

    return {
        "other_layouts": bool(is_enabled(CAD_OTHER_LAYOUTS)),
        "dimension_text": bool(is_enabled(CAD_DIMENSION_TEXT)),
        "mleader_text": bool(is_enabled(CAD_MLEADER_TEXT)),
    }


def cad_parse_version() -> str:
    """Version stamp for ``cad.parse_facts``: parser version, app version and parse-affecting switches.

    The app version keeps entries written by an older release (which may extract differently)
    from being reused after an upgrade.
    """
    snap = cad_parse_switches_snapshot()
    return (
        f"{CAD_PARSE_VER}"
        f":app={APP_VERSION}"
        f":ol={int(snap['other_layouts'])}"
        f":dt={int(snap['dimension_text'])}"
        f":ml={int(snap['mleader_text'])}"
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


# ── Cached data structures ────────────────────────────────────────────────────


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
        rows = list(self.short_text_rows)
        joined = {word for row in rows for word in row.split()}
        return rows + [
            line
            for line in self.short_text_grid
            if line.partition("」")[0].lstrip("「") not in joined
        ]


# ── .cadpack codec (JSON header + float64 array('d') geometry, zero pickle) ──


def _pack_geometry_map(
    mapping: Mapping[tuple[str, str], Any],
) -> tuple[list[list[Any]], array.array]:
    index: list[list[Any]] = []
    flat = array.array("d")
    for (kind, name), segments in mapping.items():
        offset = len(flat)
        values = getattr(segments, "_values", None)
        if isinstance(values, array.array) and values.typecode == "d":
            flat.extend(values)
        else:
            for x1, y1, x2, y2 in segments:
                flat.extend((float(x1), float(y1), float(x2), float(y2)))
        length = len(flat) - offset
        index.append([str(kind), str(name), offset, length])
    return index, flat


def _unpack_geometry_map(index: Any, flat: array.array | None) -> dict[tuple[str, str], Any]:
    from core.cad_layout import _Segments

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
        seg = _Segments()
        seg._values = flat[offset : offset + length]
        result[(kind, name)] = seg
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
    from core.cad_translation import CadTextRun, CadTextUnit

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
    """Serialize :class:`CadParseFacts` to ``(header, arrays)`` for ``SharedParseCache``."""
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
    from core.cad_scan import CadProxyProbeResult

    if header.get("schema_version") != CAD_FACTS_SCHEMA_VERSION:
        raise ValueError(f"Unsupported cad.parse_facts schema_version: {header.get('schema_version')!r}")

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


# ── Core extraction from parsed records (option-independent) ──────────────────
# Changing what this extracts (or the helpers it calls) changes cached facts: bump CAD_PARSE_VER.


def extract_core_facts_from_records(
    records: Sequence[Any],
    *,
    encoding: str,
) -> CadParseFacts:
    """Build option-independent core ``CadParseFacts`` from parsed DXF records."""
    from core import cad_translation as cad
    from core.cad_columns import column_mtext_count
    from core.cad_writeback import APP_NAME
    from core.internal_switches import (
        CAD_DIMENSION_TEXT,
        CAD_MLEADER_TEXT,
        CAD_OTHER_LAYOUTS,
        is_enabled,
    )

    other_layouts = is_enabled(CAD_OTHER_LAYOUTS)
    dimension_text = is_enabled(CAD_DIMENSION_TEXT)
    mleader_text = is_enabled(CAD_MLEADER_TEXT)

    starts = [i for i, record in enumerate(records) if record.code == 0]
    entity_count = len(starts)
    starts.append(len(records))

    section_by_record: list[str] = [""] * len(records)
    section = ""
    pending_section = False
    tables_start = -1
    tables_end = -1
    tables_entity_count = 0
    section_start_candidate = -1
    is_previously_translated = False

    for index, record in enumerate(records):
        code = record.code
        if code == 1001 and not is_previously_translated:
            if record.value.strip().upper() == APP_NAME:
                is_previously_translated = True
        if code == 0:
            val_upper = record.value.strip().upper()
            if val_upper == "SECTION":
                pending_section = True
                section_start_candidate = index
            elif val_upper == "ENDSEC":
                if section == "TABLES" and tables_end < 0:
                    tables_end = index
                section = ""
                pending_section = False
            elif section == "TABLES" and tables_end < 0:
                tables_entity_count += 1
        elif pending_section and code == 2:
            section = record.value.strip().upper()
            if section == "TABLES" and tables_start < 0:
                tables_start = section_start_candidate
                tables_entity_count = 1
            pending_section = False
        section_by_record[index] = section

    # Resolve layer visibility (frozen/off bit 1)
    hidden_layers: set[str] = set()
    table_name: str | None = None
    in_table = False
    for i, record in enumerate(records):
        val = record.value.strip().upper()
        if record.code == 0 and val == "TABLE":
            in_table = True
            table_name = None
        elif in_table and record.code == 2:
            table_name = val
        elif in_table and record.code == 70 and table_name == "LAYER":
            try:
                if int(record.value.strip()) & 1:
                    for prior in reversed(records[:i]):
                        if prior.code == 2:
                            hidden_layers.add(prior.value.strip().upper())
                            break
            except ValueError as exc:
                logger.debug(f"[CAD] 忽略无法解析的图层标志 70：{exc!r}")
        elif record.code == 0 and val == "ENDTAB":
            in_table = False
            table_name = None

    block_ranges: dict[str, tuple[int, int]] = {}
    referenced_blocks: set[str] = set()
    table_blocks: set[str] = set()
    nested_inserts: dict[str, set[str]] = {}
    insert_layers: dict[str, set[str]] = {}
    dimension_owner: dict[str, int] = {}
    current_block: str | None = None
    block_start = 0

    for start, end in zip(starts, starts[1:]):
        if start >= end:
            continue
        typ = records[start].value.strip().upper()
        if dimension_text and typ in cad._DIMENSION_TYPES:
            name = next((r.value.strip().upper() for r in records[start + 1 : end] if r.code == 2), "")
            if name.startswith("*"):
                dimension_owner.setdefault(name, start)
            continue
        if typ == "BLOCK":
            name = next((r.value.strip().upper() for r in records[start + 1 : end] if r.code == 2), "")
            current_block = name
            block_start = start
        elif typ == "ENDBLK" and current_block:
            block_ranges[current_block] = (block_start, end)
            current_block = None
        elif typ in {"INSERT", "MINSERT", "ACAD_TABLE"}:
            name = (
                cad._table_block_name(records, start, end)
                if typ == "ACAD_TABLE"
                else next((r.value.strip().upper() for r in records[start + 1 : end] if r.code == 2), "")
            )
            if name:
                referenced_blocks.add(name)
                if typ == "ACAD_TABLE":
                    table_blocks.add(name)
                if current_block:
                    nested_inserts.setdefault(current_block, set()).add(name)
                layer = next((r.value.strip().upper() for r in records[start + 1 : end] if r.code == 8), "0")
                insert_layers.setdefault(name, set()).add(layer)

    reachable_ranges = [block_ranges[name] for name in referenced_blocks if name in block_ranges]
    table_ranges = [block_ranges[name] for name in table_blocks if name in block_ranges]
    reachable_ranges.extend(
        block_ranges[name] for name in ("*MODEL_SPACE", "*PAPER_SPACE") if name in block_ranges
    )
    layout_ranges = [
        block_ranges[name]
        for name in block_ranges
        if other_layouts and cad._OTHER_LAYOUT_RE.match(name)
    ]
    dimension_ranges = [
        (block_ranges[name], owner)
        for name, owner in dimension_owner.items()
        if name in block_ranges
    ]
    always_ranges = table_ranges + layout_ranges

    owner_insert: dict[int, tuple[str, str]] = {}
    current_insert: tuple[str, str] | None = None
    for start, end in zip(starts, starts[1:]):
        if start >= end:
            continue
        typ = records[start].value.strip().upper()
        if typ in {"INSERT", "MINSERT"}:
            current_insert = (
                next((r.value.strip().upper() for r in records[start + 1 : end] if r.code == 2), ""),
                next((r.value.strip().upper() for r in records[start + 1 : end] if r.code == 8), "0"),
            )
        elif typ == "ATTRIB" and current_insert is not None:
            owner_insert[start] = current_insert
        else:
            current_insert = None

    raw_entities: list[CachedCadEntity] = []
    for entity_no, (start, end) in enumerate(zip(starts, starts[1:])):
        if start >= end:
            continue
        entity_type = records[start].value.strip().upper()
        if (
            entity_type not in cad._TEXT_ENTITY_TYPES
            and entity_type not in cad._MLEADER_TYPES
            and not (dimension_text and entity_type in cad._EXTRA_DIMENSION_TYPES)
        ):
            continue
        dimension_of = 0
        requires_block_text = False
        if section_by_record[start] == "BLOCKS":
            dimension_of = (
                next((owner for (lo, hi), owner in dimension_ranges if lo <= start < hi), 0)
                if entity_type in {"TEXT", "MTEXT"}
                else 0
            )
            if dimension_of:
                pass
            elif any(lo <= start < hi for lo, hi in always_ranges):
                pass
            elif not any(lo <= start < hi for lo, hi in reachable_ranges):
                continue
            else:
                requires_block_text = True

        entity_flags = {
            record.code: record.value
            for record in records[start + 1 : end]
            if record.code in {60, 70}
        }
        if str(entity_flags.get(60, "")).strip() == "1":
            continue
        if entity_type == "ATTDEF":
            try:
                if int(str(entity_flags.get(70, "0")).strip()) & 1:
                    continue
            except ValueError as exc:
                logger.debug(f"[CAD] 忽略无法解析的 ATTDEF 标志 70：{exc!r}")
        layer = next(
            (record.value.strip().upper() for record in records[start + 1 : end] if record.code == 8),
            "",
        )
        if layer in hidden_layers:
            continue

        fields: list[int] = []
        if entity_type in cad._MLEADER_TYPES:
            context_started = False
            for index in range(start + 1, end):
                record = records[index]
                if record.code == 300 and (
                    record.value.strip().upper() == "CONTEXT_DATA"
                    or (mleader_text and record.value.strip().upper() == "CONTEXT_DATA{")
                ):
                    context_started = True
                    continue
                if not context_started:
                    continue
                if record.code in {302, 303}:
                    break
                if record.code == cad._MLEADER_TEXT_CODE:
                    fields.append(index)
                    break
        else:
            allowed_codes = (
                {1} if entity_type in {"ATTRIB", "ATTDEF"} | cad._DIMENSION_TYPES else {1, 3}
            )
            for index in range(start + 1, end):
                if records[index].code in allowed_codes:
                    fields.append(index)
            if entity_type == "ATTDEF" and section_by_record[start] != "BLOCKS" and not any(
                cad._plain_text(records[index].value) for index in fields
            ):
                fields = [index for index in range(start + 1, end) if records[index].code == 2][:1]

        attribute_units = (
            cad._mleader_attribute_units(records, start, end, entity_no)
            if mleader_text and entity_type in cad._MLEADER_TYPES
            else []
        )

        entity_units: list[CadTextUnit] = []
        is_dimension = entity_type in cad._DIMENSION_TYPES
        dimension_template = ""

        if fields:
            assembled = "".join(records[index].value for index in fields)
            plain = cad._plain_text(assembled)
            metadata = cad._looks_like_metadata(
                entity_type, plain, [records[index].code for index in fields]
            )
            visible = bool(plain) and not metadata
            if visible:
                if is_dimension:
                    dimension_template = plain
                entity_units.append(
                    cad.CadTextUnit(
                        unit_id=f"{entity_no}:{entity_type}:{fields[0]}",
                        entity_type=entity_type,
                        record_indices=tuple(fields),
                        original=assembled,
                        plain_text=plain,
                        visible=True,
                        metadata=False,
                        runs=(
                            cad._mtext_runs(assembled)
                            if entity_type in {"MTEXT", "MLEADER", "MULTILEADER"}
                            else (cad.CadTextRun(0, len(assembled), plain),)
                        ),
                        derived_from=str(dimension_of) if dimension_of else "",
                    )
                )
        entity_units.extend(attribute_units)

        raw_entities.append(
            CachedCadEntity(
                start=start,
                entity_no=entity_no,
                entity_type=entity_type,
                layer=layer,
                requires_block_text=requires_block_text,
                dimension_of=dimension_of,
                is_dimension=is_dimension,
                dimension_template=dimension_template,
                owner_insert=owner_insert.get(start) if entity_type == "ATTRIB" else None,
                units=tuple(entity_units),
            )
        )

    all_units_after_tables = tables_end < 0 or all(ent.start > tables_end for ent in raw_entities)

    return CadParseFacts(
        schema_version=CAD_FACTS_SCHEMA_VERSION,
        has_core_facts=True,
        encoding=encoding,
        record_count=len(records),
        entity_count=entity_count,
        tables_start=tables_start,
        tables_end=tables_end,
        tables_entity_count=tables_entity_count,
        all_units_after_tables=all_units_after_tables,
        header_codepage=cad._header_value(records, "$DWGCODEPAGE"),
        has_columns=bool(column_mtext_count(records)),
        is_previously_translated=is_previously_translated,
        containers=cad.list_cad_text_containers(records),
        block_ranges=block_ranges,
        nested_inserts={k: tuple(sorted(v)) for k, v in nested_inserts.items()},
        insert_layers={k: tuple(sorted(v)) for k, v in insert_layers.items()},
        raw_entities=tuple(raw_entities),
        has_dimension_ranges=bool(dimension_ranges),
        unread_text=cad.unread_text_summary(records),
    )


# ── In-memory filtering & table-delta validation ──────────────────────────────


def _matches_any(name: str, patterns: Sequence[str]) -> bool:
    upper = name.strip().upper()
    return any(fnmatch.fnmatchcase(upper, pattern) for pattern in patterns)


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


def filter_cad_text_units(
    facts: CadParseFacts,
    *,
    include_block_text: bool = True,
    locked_blocks: Sequence[str] = (),
    locked_layers: Sequence[str] = (),
    lock_report: CadLockReport | None = None,
    record_delta: int = 0,
    entity_delta: int = 0,
) -> list[CadTextUnit]:
    """Filter cached raw CAD entities identically to ``extract_cad_text_units``."""
    block_patterns = tuple(locked_blocks)
    layer_patterns = tuple(locked_layers)

    locked_block_names: set[str] = set()
    if block_patterns:
        pending: list[str] = []
        for name in facts.block_ranges:
            if name.startswith("*"):
                continue
            hits = [pattern for pattern in block_patterns if fnmatch.fnmatchcase(name, pattern)]
            if hits:
                pending.append(name)
                if lock_report is not None:
                    for pattern in hits:
                        lock_report.block_matches[pattern] = (
                            lock_report.block_matches.get(pattern, 0) + 1
                        )
        while pending:
            name = pending.pop()
            if name in locked_block_names:
                continue
            locked_block_names.add(name)
            pending.extend(facts.nested_inserts.get(name, ()))

    if lock_report is not None:
        for pattern in block_patterns:
            lock_report.block_matches.setdefault(pattern, 0)
        for pattern in layer_patterns:
            lock_report.layer_matches.setdefault(pattern, 0)

    locked_ranges = [
        facts.block_ranges[name] for name in locked_block_names if name in facts.block_ranges
    ]
    layer_locked_ranges = [
        facts.block_ranges[name]
        for name, layers in facts.insert_layers.items()
        if layer_patterns
        and name in facts.block_ranges
        and layers
        and all(_matches_any(layer, layer_patterns) for layer in layers)
    ]

    def lock_reason(
        start: int,
        entity_type: str,
        layer: str,
        owner: tuple[str, str] | None,
    ) -> str | None:
        if any(lo <= start < hi for lo, hi in locked_ranges):
            return "block"
        if entity_type == "ATTRIB" and owner and owner[0] in locked_block_names:
            return "block"
        if layer_patterns:
            for candidate in (layer, owner[1] if (entity_type == "ATTRIB" and owner) else None):
                if candidate is None:
                    continue
                for pattern in layer_patterns:
                    if fnmatch.fnmatchcase(candidate, pattern):
                        return pattern
            if layer in {"", "0"} and any(lo <= start < hi for lo, hi in layer_locked_ranges):
                return next(iter(layer_patterns))
        return None

    units: list[CadTextUnit] = []
    kept_dimensions: set[int] = set()
    dimension_templates: dict[int, str] = {}
    need_shift = record_delta != 0 or entity_delta != 0

    for ent in facts.raw_entities:
        if ent.requires_block_text and not include_block_text:
            continue
        if block_patterns or layer_patterns:
            reason = lock_reason(ent.start, ent.entity_type, ent.layer, ent.owner_insert)
            if reason is not None:
                if lock_report is not None:
                    lock_report.locked_texts += 1
                    if reason != "block":
                        lock_report.layer_matches[reason] = (
                            lock_report.layer_matches.get(reason, 0) + 1
                        )
                continue
        if ent.is_dimension and ent.dimension_template:
            kept_dimensions.add(ent.start)
            dimension_templates[ent.start] = ent.dimension_template
        if not need_shift:
            units.extend(ent.units)
        else:
            shifted_entity_no = ent.entity_no + entity_delta
            for unit in ent.units:
                shifted_indices = tuple(idx + record_delta for idx in unit.record_indices)
                units.append(
                    replace(
                        unit,
                        unit_id=f"{shifted_entity_no}:{unit.entity_type}:{shifted_indices[0]}",
                        record_indices=shifted_indices,
                    )
                )

    if facts.has_dimension_ranges:
        units = [
            unit
            if not unit.derived_from
            else replace(unit, derived_from=dimension_templates[int(unit.derived_from)])
            for unit in units
            if not unit.derived_from or int(unit.derived_from) in kept_dimensions
        ]
    return units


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
    raw = cache.get_cadpack(key)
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
            cache.put_cadpack(key, header, arrays, namespace=CAD_PARSE_FACTS_NAMESPACE)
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


def get_or_build_cad_parse_facts_from_dxf(
    path: str | Path,
    *,
    read_only: bool = True,
    dxf_sha256: str | None = None,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> CadParseFacts:
    """Load core ``CadParseFacts`` for ``path``, parsing the DXF once under SingleFlight on miss."""
    from core import cad_translation as cad

    target = Path(path)
    if not parse_cache.parse_cache_enabled():
        try:
            encoding = cad._detect_dxf_encoding(target)
            records = cad._read_dxf_records(target, encoding, read_only=read_only)
        except UnicodeError as exc:
            raise cad.CadPipelineError(
                "图纸的文字编码无法识别（不是 UTF-8，也不是 GBK 等常见编码）。"
            ) from exc
        return extract_core_facts_from_records(records, encoding=encoding)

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
        try:
            encoding = cad._detect_dxf_encoding(target)
            records = cad._read_dxf_records(target, encoding, read_only=read_only)
        except UnicodeError as exc:
            raise cad.CadPipelineError(
                "图纸的文字编码无法识别（不是 UTF-8，也不是 GBK 等常见编码）。"
            ) from exc
        facts = extract_core_facts_from_records(records, encoding=encoding)
        return store_cad_parse_facts(sha, facts, parse_cache_instance=cache)

    try:
        return cache.singleflight.do(
            f"{CAD_PARSE_FACTS_NAMESPACE}:core:{key}",
            _build,
            should_stop=should_stop,
        )
    except parse_cache.SingleFlightCancelled as exc:
        raise cad.CadStopRequested("任务已停止。") from exc


def get_or_build_cad_proxy_probe(
    dxf_path: str | Path,
    *,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
    max_bytes: int = 32 * 1024 * 1024,
) -> CadProxyProbeResult:
    """Return cached ``CadProxyProbeResult`` for a DXF file, or probe and cache it."""
    from core.cad_scan import CadProxyProbeResult, scan_dxf_proxy_entities

    target = Path(dxf_path)
    if not parse_cache.parse_cache_enabled() or max_bytes != 32 * 1024 * 1024:
        return scan_dxf_proxy_entities(target, max_bytes=max_bytes)

    if not target.is_file():
        return CadProxyProbeResult(has_proxy=False, checked=False)

    cache = parse_cache_instance or parse_cache.default_parse_cache()
    try:
        sha = cache.hash_file(target)
    except OSError as exc:
        logger.debug(f"[CAD 体检] 读取 DXF 哈希失败，直接体检：{exc!r}")
        return scan_dxf_proxy_entities(target, max_bytes=max_bytes)

    existing = load_cad_parse_facts(sha, parse_cache_instance=cache)
    if existing is not None and existing.has_proxy_probe and existing.proxy_probe is not None:
        return existing.proxy_probe

    result = scan_dxf_proxy_entities(target, max_bytes=max_bytes)
    if result.checked:
        store_cad_parse_facts(
            sha,
            CadParseFacts(has_proxy_probe=True, proxy_probe=result),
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
    dxf_sha256: str | None = None,
    known_encoding: str | None = None,
    parse_cache_instance: parse_cache.SharedParseCache | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[str, list[DxfRecord]]:
    """Read writable DXF records via L1 ``cad.records_mem`` (shallow list copy on hit)."""
    from core import cad_translation as cad

    target = Path(path)
    if not parse_cache.parse_cache_enabled():
        encoding = cad._detect_dxf_encoding(target)
        return encoding, cad._read_dxf_records(target, encoding)

    cache = parse_cache_instance or parse_cache.default_parse_cache()
    sha = dxf_sha256 or cache.hash_file(target)
    key = cad_records_mem_key(sha, restored=False, parse_cache_instance=cache)

    def _build() -> tuple[tuple[str, tuple[Any, ...]], int]:
        encoding = known_encoding or ""
        if encoding:
            try:
                records = cad._read_dxf_records(target, encoding)
            except UnicodeError as exc:
                logger.debug(f"[CAD] 缓存编码 {encoding} 读取失败，重新探测编码：{exc!r}")
                encoding = cad._detect_dxf_encoding(target)
                records = cad._read_dxf_records(target, encoding)
        else:
            encoding = cad._detect_dxf_encoding(target)
            records = cad._read_dxf_records(target, encoding)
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
        raise cad.CadStopRequested("任务已停止。") from exc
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


__all__ = [
    "CAD_FACTS_SCHEMA_VERSION",
    "CAD_PARSE_FACTS_NAMESPACE",
    "CAD_PARSE_VER",
    "CAD_RECORDS_MEM_NAMESPACE",
    "CadParseFacts",
    "CachedCadEntity",
    "cad_parse_facts_key",
    "cad_parse_switches_snapshot",
    "cad_parse_version",
    "cad_records_mem_key",
    "cadpack_to_facts",
    "can_apply_table_delta",
    "compute_tables_entity_delta",
    "extract_core_facts_from_records",
    "facts_to_cadpack",
    "filter_cad_text_units",
    "get_or_build_cad_parse_facts_from_dxf",
    "get_or_build_cad_proxy_probe",
    "get_restored_dxf_records_cached",
    "hash_cad_file",
    "load_cad_parse_facts",
    "load_cad_parse_facts_for_dxf",
    "load_dxf_records_cached",
    "put_restored_dxf_records_cached",
    "resolve_parse_cache",
    "store_cad_parse_facts",
]
