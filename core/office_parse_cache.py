"""Office (Word / Excel / PPT) and format-adapter parse cache helpers.

Built on :mod:`core.parse_cache` unified entry points (``get_or_compute``,
``get_or_build_file_copy``, ``register_disk_policy``, ``task_scope``,
``code_fingerprint``, ``parser_version``, ``register_memory_cache_clearer``).

Covers the seven Office and adapter namespaces:

- ``word.doc_convert`` (Tier B ``.docx`` + Tier A metadata): legacy ``.doc -> .docx``
- ``word.prepared`` (Tier B ``.docx`` + Tier A metadata): numbering-normalized +
  wrapped-line-joined ``.docx`` plus ``PrepareStats``
- ``word.parse_facts`` (Tier A JSON+zlib): scan stats, hidden content, front-matter
  boundary, unfiltered segments (body/table/header-footer/content-control/revision/
  stories/charts), and numbering templates
- ``excel.xls_convert`` (Tier B ``.xlsx`` + Tier A metadata): legacy ``.xls -> .xlsx``
  plus ``conversion_mode``
- ``excel.parse_facts`` (Tier A JSON+zlib): sheets, cell display-value counts,
  non-formula unique texts, image/shape/comment counts, rich-text marked sources,
  embedded text units, and chart units
- ``ppt.ppt_convert`` (Tier B ``.pptx`` + Tier A metadata): legacy ``.ppt/.pps -> .pptx``
  plus ``method``/``fidelity``/``fallback_messages``
- ``adapter.parse_facts`` (Tier A JSON+zlib): adapter scan/extract facts and
  (for PPT) ``slide_titles``

Privacy & safety guarantees:
- Content SHA-256 keys only: source paths and filenames are never stored in cache
  keys, ``parser_ver``, options, or L2 payloads.
- Password-protected Office files (and temp files converted from them) are denied
  L2 disk caching via ``register_disk_policy`` and their L1 entries live only inside
  an active ``task_scope()``.
- Tier B blobs are always copied atomically into a fresh caller-owned temp file;
  paths inside ``cache/parse-v1/`` are never returned or retained.
- When ``parse_cache_enabled()`` is False, all entry points invoke the original
  unmodified function directly with zero probes or extra work.
"""

from __future__ import annotations

import array
import importlib.metadata
import os
import platform
import plistlib
import shutil
import struct
import threading
import zipfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

from loguru import logger

from core.adapter_parse_cache import (
    ADAPTER_FACTS_SCHEMA,
    ADAPTER_PARSE_VER,
    ADAPTER_SDK_DIR,
    ADAPTER_WRITE_ONLY_OPTION_KEYS,
    NS_ADAPTER_PARSE_FACTS,
    CachedAdapterHost,
    filter_adapter_extract_options,
    wrap_adapter_host,
)
from core.adapter_parse_cache import (
    adapter_parse_parser_ver as _adapter_parse_parser_ver,
)
from core.adapter_parse_cache import (
    get_or_build_adapter_extract_facts as _get_or_build_adapter_extract_facts,
)
from core.parse_cache import (
    SharedParseCache,
    SingleFlightCancelled,
    code_fingerprint,
    default_parse_cache,
    disk_cache_allowed,
    mark_disk_denied,
    parse_cache_enabled,
    parser_version,
    register_disk_policy,
    register_memory_cache_clearer,
)

_XLRD_UNSET = object()
_xlrd: Any = _XLRD_UNSET


def import_xlrd() -> Any:
    """Import optional third-party ``xlrd`` on demand so startup lazy mode stays clean."""
    import xlrd

    return xlrd


def _load_xlrd() -> Any:
    """Return cached or patched ``xlrd`` module, importing it only on ``.xls`` probes."""
    global _xlrd
    if _xlrd is not _XLRD_UNSET:
        return _xlrd
    try:
        _xlrd = import_xlrd()
    except ImportError as exc:
        logger.debug(f"[解析缓存] 按需加载 xlrd 失败：{exc!r}")
        return None
    return _xlrd

T = TypeVar("T")

# ── Namespaces & parser versions ──────────────────────────────────────────────

NS_WORD_DOC_CONVERT = "word.doc_convert"
NS_WORD_DOC_CONVERT_META = "word.doc_convert.meta"
NS_WORD_PREPARED = "word.prepared"
NS_WORD_PREPARED_META = "word.prepared.meta"
NS_WORD_PARSE_FACTS = "word.parse_facts"

NS_EXCEL_XLS_CONVERT = "excel.xls_convert"
NS_EXCEL_XLS_CONVERT_META = "excel.xls_convert.meta"
NS_EXCEL_PARSE_FACTS = "excel.parse_facts"

NS_PPT_CONVERT = "ppt.ppt_convert"
NS_PPT_CONVERT_META = "ppt.ppt_convert.meta"

WORD_CONV_VER = "word-conv-v1"
WORD_PREP_VER = "word-prep-v1"
WORD_PARSE_VER = "word-parse-v1"
XLS_CONV_VER = "xls-conv-v1"
EXCEL_PARSE_VER = "excel-parse-v1"
PPT_CONV_VER = "ppt-conv-v1"

WORD_FACTS_SCHEMA = 1
EXCEL_FACTS_SCHEMA = 1
PPTX_FACTS_SCHEMA = 1

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"

_OOXML_SUFFIXES = frozenset({".docx", ".xlsx", ".pptx", ".pptm", ".ppsx", ".potx"})
_LEGACY_DOC_SUFFIXES = frozenset({".doc"})
_LEGACY_XLS_SUFFIXES = frozenset({".xls"})
_LEGACY_PPT_SUFFIXES = frozenset({".ppt", ".pps"})
_OFFICE_SUFFIXES = (
    _OOXML_SUFFIXES | _LEGACY_DOC_SUFFIXES | _LEGACY_XLS_SUFFIXES | _LEGACY_PPT_SUFFIXES
)

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Source files whose code decides what each cached result contains. Their content
# hash goes into ``parser_ver`` (with ``APP_VERSION`` via ``parser_version`` as
# the backstop for packaged builds). tests/test_office_parse_cache.py checks
# every listed file exists.
WORD_CONV_CODE = ("core/word_converter.py",)
WORD_PREP_CODE = (
    "core/word_task_runner.py",
    "core/word_document.py",
    "core/word_layout_fixes.py",
    "core/markup_wrappers.py",
    "core/markup_links.py",
    "core/word_numbering.py",
)
WORD_PARSE_CODE = (
    "core/word_document.py",
    "core/word_revisions.py",
    "core/word_embedded_text.py",
    "core/word_charts.py",
    "core/word_numbering.py",
    "core/word_inline_marks.py",
    "core/word_layout_fixes.py",
    "core/markup_wrappers.py",
    "core/markup_links.py",
    "core/word_code.py",
    "core/docx_fast_text.py",
    "core/table_grid.py",
    "core/file_scanner.py",
    "core/office_graphics.py",
    "core/opc_package.py",
)
XLS_CONV_CODE = ("core/xls_converter.py",)
EXCEL_PARSE_CODE = (
    "core/file_scanner.py",
    "core/xls_converter.py",
    "core/xlsx_rich_text.py",
    "core/xlsx_embedded_text.py",
    "core/xlsx_charts.py",
    "core/xlsx_names.py",
    "core/xlsx_patcher.py",
    "core/word_inline_marks.py",
    "core/openpyxl_compat.py",
    "core/office_graphics.py",
    "core/opc_package.py",
)
PPT_CONV_CODE = ("core/ppt_converter.py",)
PPTX_PARSE_CODE = (
    "adapters/pptx/adapter.py",
    "core/pptx_text.py",
    "core/pptx_charts.py",
    "core/pptx_smartart.py",
    "core/drawingml_marks.py",
    "core/opc_package.py",
    "translator_adapter/labels.py",
)

_dist_version_lock = threading.Lock()
_dist_version_cache: dict[str, str] = {}

_soffice_finder_lock = threading.Lock()
_soffice_finder: Callable[[], Path | None] | None = None


# ── Library & external tool fingerprinting (no paths in keys) ─────────────────


def register_soffice_finder(finder: Callable[[], Path | None]) -> None:
    """Register the LibreOffice binary locator (avoids importing ``word_converter`` here)."""
    with _soffice_finder_lock:
        global _soffice_finder
        _soffice_finder = finder


def _dist_version(name: str) -> str:
    with _dist_version_lock:
        cached = _dist_version_cache.get(name)
        if cached is not None:
            return cached
    try:
        version = str(importlib.metadata.version(name))
    except Exception as exc:  # noqa: BLE001 - optional package metadata
        logger.debug(f"[解析缓存] 读取依赖版本 {name} 失败：{exc!r}")
        version = "unknown"
    with _dist_version_lock:
        _dist_version_cache[name] = version
    return version


def _repo_code_part(rel_paths: tuple[str, ...]) -> str:
    return f"code={code_fingerprint(_REPO_ROOT / rel for rel in rel_paths)}"


def _binary_stat_fingerprint(path: Path | None) -> str:
    """Return a path-free ``size:mtime_ns`` fingerprint for an executable."""
    if path is None:
        return "none"
    try:
        st = Path(path).resolve().stat()
    except OSError as exc:
        logger.debug(f"[解析缓存] 读取外部工具状态失败：{exc!r}")
        return "missing"
    return f"{st.st_size}:{st.st_mtime_ns}"


def _macos_bundle_version(app_path: Path) -> str:
    """Read CFBundleShortVersionString + CFBundleVersion from a macOS .app bundle."""
    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return "none"
    try:
        with plist_path.open("rb") as handle:
            info = plistlib.load(handle)
        short = str(info.get("CFBundleShortVersionString") or "").strip()
        build = str(info.get("CFBundleVersion") or "").strip()
        if short or build:
            return f"{short}({build})"
        st = plist_path.stat()
        return f"{st.st_size}:{st.st_mtime_ns}"
    except Exception as exc:  # noqa: BLE001 - best-effort fingerprint
        logger.debug(f"[解析缓存] 读取 macOS 应用包版本失败：{exc!r}")
        return "unknown"


def _find_soffice_fallback() -> Path | None:
    candidates: list[Path] = []
    if platform.system() == "Darwin":
        candidates.append(Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"))
    elif platform.system() == "Windows":
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_name)
            if base:
                candidates.append(Path(base) / "LibreOffice" / "program" / "soffice.exe")
    for candidate in candidates:
        if candidate.exists():
            return candidate
    for executable in ("soffice", "libreoffice"):
        found = shutil.which(executable)
        if found:
            return Path(found)
    return None


def _soffice_fingerprint() -> str:
    with _soffice_finder_lock:
        finder = _soffice_finder
    try:
        soffice = finder() if finder is not None else _find_soffice_fallback()
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[解析缓存] 探测 LibreOffice 失败：{exc!r}")
        return "none"
    if soffice is None:
        return "none"
    soffice_path = Path(soffice)
    if platform.system() == "Darwin":
        for parent in soffice_path.parents:
            if parent.suffix == ".app":
                ver = _macos_bundle_version(parent)
                if ver != "none":
                    return f"lo-mac:{ver}|{_binary_stat_fingerprint(soffice_path)}"
    return f"lo:{_binary_stat_fingerprint(soffice_path)}"


def word_converter_parser_ver() -> str:
    system = platform.system()
    if system == "Darwin":
        word_fp = _macos_bundle_version(Path("/Applications/Microsoft Word.app"))
        tu_path = shutil.which("textutil") or "/usr/bin/textutil"
        tu_fp = _binary_stat_fingerprint(Path(tu_path) if Path(tu_path).exists() else None)
    elif system == "Windows":
        word_fp = f"win-com:{_dist_version('pywin32')}"
        tu_fp = "none"
    else:
        word_fp = "none"
        tu_fp = "none"
    return parser_version(
        WORD_CONV_VER,
        _repo_code_part(WORD_CONV_CODE),
        f"sys={system}",
        f"word={word_fp}",
        f"lo={_soffice_fingerprint()}",
        f"tu={tu_fp}",
    )


def word_prepared_parser_ver() -> str:
    return parser_version(
        WORD_PREP_VER,
        _repo_code_part(WORD_PREP_CODE),
        f"docx={_dist_version('python-docx')}",
    )


def word_parse_parser_ver() -> str:
    return parser_version(
        WORD_PARSE_VER,
        _repo_code_part(WORD_PARSE_CODE),
        f"docx={_dist_version('python-docx')}",
        f"lxml={_dist_version('lxml')}",
    )


def xls_converter_parser_ver() -> str:
    system = platform.system()
    if system == "Darwin":
        excel_fp = _macos_bundle_version(Path("/Applications/Microsoft Excel.app"))
    elif system == "Windows":
        excel_fp = f"win-com:{_dist_version('xlwings')}"
    else:
        excel_fp = "none"
    return parser_version(
        XLS_CONV_VER,
        _repo_code_part(XLS_CONV_CODE),
        f"sys={system}",
        f"excel={excel_fp}",
        f"lo={_soffice_fingerprint()}",
        f"xlrd={_dist_version('xlrd')}",
        f"openpyxl={_dist_version('openpyxl')}",
    )


def excel_parse_parser_ver() -> str:
    return parser_version(
        EXCEL_PARSE_VER,
        _repo_code_part(EXCEL_PARSE_CODE),
        f"openpyxl={_dist_version('openpyxl')}",
        f"xlrd={_dist_version('xlrd')}",
        f"lxml={_dist_version('lxml')}",
    )


def ppt_converter_parser_ver() -> str:
    system = platform.system()
    if system == "Darwin":
        ppt_fp = _macos_bundle_version(Path("/Applications/Microsoft PowerPoint.app"))
    elif system == "Windows":
        ppt_fp = f"win-com:{_dist_version('pywin32')}"
    else:
        ppt_fp = "none"
    return parser_version(
        PPT_CONV_VER,
        _repo_code_part(PPT_CONV_CODE),
        f"sys={system}",
        f"ppt={ppt_fp}",
        f"lo={_soffice_fingerprint()}",
    )


def pptx_parse_parser_ver() -> str:
    return parser_version(
        ADAPTER_PARSE_VER,
        "id=pptx",
        _repo_code_part(PPTX_PARSE_CODE),
        f"lxml={_dist_version('lxml')}",
    )


def adapter_parse_parser_ver(
    manifest_id: str,
    manifest_version: str,
    adapter_dir: Path,
) -> str:
    """Key over every file in the adapter folder plus the shared adapter SDK."""
    return _adapter_parse_parser_ver(
        manifest_id,
        manifest_version,
        adapter_dir,
        sdk_dir=_REPO_ROOT / ADAPTER_SDK_DIR,
    )


# ── Password-protected Office file detection (L2 privacy redline) ─────────────


_ENDOFCHAIN = 0xFFFFFFFE
_FREESECT = 0xFFFFFFFF
_OLE2_MAX_DIFAT_SECTORS = 4096
_OLE2_MAX_FAT_SECTORS = 16384
_OLE2_MAX_DIR_BYTES = 4 * 1024 * 1024
_OLE2_MAX_MINIFAT_BYTES = 4 * 1024 * 1024
_OLE2_MAX_TOTAL_READ_BYTES = 16 * 1024 * 1024
_OLE2_STREAM_HEADER_BYTES: dict[str, int] = {
    "WordDocument": 64,
    "Current User": 64,
    "Workbook": 4096,
    "Book": 4096,
}


def _biff8_has_filepass(data: bytes) -> bool:
    """Scan leading BIFF records of a Workbook/Book stream for FILEPASS (0x002F)."""
    pos = 0
    limit = len(data)
    while pos + 4 <= limit:
        rec_type, rec_len = struct.unpack_from("<HH", data, pos)
        if rec_type == 0x002F:
            return True
        if rec_type == 0x000A:
            return False
        pos += 4 + rec_len
    return False


def _ole2_read_directory_and_streams(
    handle: BinaryIO,
    file_size: int,
) -> tuple[bool, set[str], dict[str, list[bytes]]]:
    """Seek-based stdlib OLE2 (CFB) reader for encryption detection (bounded, fail-closed).

    Returns ``(ok, stream_names, selected_stream_headers)`` where each stream name maps to
    a list of headers in directory order (preserving duplicate stream names across embedded
    ObjectPool sub-storages). ``ok=False`` signals a malformed, truncated, cyclic, oversized,
    or unreadable OLE2 container so callers fail-closed.
    """
    names: set[str] = set()
    headers: dict[str, list[bytes]] = {}
    if file_size < 512:
        return False, names, headers
    try:
        handle.seek(0)
        hdr = handle.read(512)
        if len(hdr) < 512 or hdr[:8] != _OLE2_MAGIC:
            return False, names, headers
        sector_shift = struct.unpack_from("<H", hdr, 0x1E)[0]
        mini_shift = struct.unpack_from("<H", hdr, 0x20)[0]
        if sector_shift not in (9, 12) or mini_shift < 1 or mini_shift > sector_shift:
            return False, names, headers
        sector_size = 1 << sector_shift
        mini_sector_size = 1 << mini_shift
        if file_size < sector_size:
            return False, names, headers
        dir_start = struct.unpack_from("<I", hdr, 0x30)[0]
        mini_cutoff = struct.unpack_from("<I", hdr, 0x38)[0]
        mini_fat_start = struct.unpack_from("<I", hdr, 0x3C)[0]
        difat_start = struct.unpack_from("<I", hdr, 0x44)[0]
        difat_count = struct.unpack_from("<I", hdr, 0x48)[0]

        max_file_sectors = max(0, (file_size - sector_size) // sector_size)
        if max_file_sectors <= 0:
            return False, names, headers
        entries_per_fat = sector_size // 4
        needed_fat_for_file = (max_file_sectors + entries_per_fat - 1) // entries_per_fat + 1
        max_fat_sectors = min(_OLE2_MAX_FAT_SECTORS, max_file_sectors, needed_fat_for_file)
        max_difat_sectors = min(_OLE2_MAX_DIFAT_SECTORS, max_file_sectors)
        if difat_count > max_difat_sectors:
            return False, names, headers

        total_bytes_read = 512

        def _read_sector(sid: int) -> bytes:
            nonlocal total_bytes_read
            if sid < 0 or sid >= max_file_sectors:
                return b""
            if total_bytes_read + sector_size > _OLE2_MAX_TOTAL_READ_BYTES:
                return b""
            off = (sid + 1) * sector_size
            if off < 0 or off + sector_size > file_size:
                return b""
            handle.seek(off)
            sec = handle.read(sector_size)
            if len(sec) != sector_size:
                return b""
            total_bytes_read += sector_size
            return sec

        fat_sids: list[int] = []
        seen_fat_sids: set[int] = set()

        def _append_fat_sid(sid: int) -> bool:
            if sid in (_FREESECT, _ENDOFCHAIN):
                return True
            if sid >= 0xFFFFFFFA or sid >= max_file_sectors:
                return False
            if sid in seen_fat_sids:
                return False
            seen_fat_sids.add(sid)
            fat_sids.append(sid)
            return len(fat_sids) <= max_fat_sectors

        for idx in range(109):
            sid = struct.unpack_from("<I", hdr, 0x4C + idx * 4)[0]
            if not _append_fat_sid(sid):
                return False, names, headers
        curr_difat = difat_start
        seen_difat: set[int] = set()
        for _ in range(difat_count):
            if curr_difat in (_FREESECT, _ENDOFCHAIN):
                break
            if curr_difat >= 0xFFFFFFFA or curr_difat in seen_difat:
                return False, names, headers
            seen_difat.add(curr_difat)
            sec = _read_sector(curr_difat)
            if not sec:
                return False, names, headers
            entries_per_sec = sector_size // 4 - 1
            for idx in range(entries_per_sec):
                sid = struct.unpack_from("<I", sec, idx * 4)[0]
                if not _append_fat_sid(sid):
                    return False, names, headers
            curr_difat = struct.unpack_from("<I", sec, entries_per_sec * 4)[0]

        if not fat_sids:
            return False, names, headers

        fat = array.array("I")
        for sid in fat_sids:
            sec = _read_sector(sid)
            if not sec:
                return False, names, headers
            fat.extend(struct.unpack(f"<{entries_per_fat}I", sec))

        def _read_chain(
            start_sid: int,
            max_bytes: int,
            *,
            allow_truncate: bool = False,
        ) -> tuple[bool, bytes]:
            if start_sid == _ENDOFCHAIN:
                return True, b""
            if start_sid >= 0xFFFFFFFA:
                return False, b""
            out = bytearray()
            sid = start_sid
            seen: set[int] = set()
            while sid < 0xFFFFFFFA and len(out) < max_bytes:
                if sid in seen or sid >= len(fat):
                    return False, b""
                seen.add(sid)
                sec = _read_sector(sid)
                if not sec:
                    return False, b""
                out.extend(sec)
                sid = fat[sid]
            if not allow_truncate and sid != _ENDOFCHAIN:
                return False, b""
            return True, bytes(out[:max_bytes])

        dir_ok, dir_bytes = _read_chain(dir_start, _OLE2_MAX_DIR_BYTES, allow_truncate=False)
        if not dir_ok or len(dir_bytes) < 128:
            return False, names, headers

        root_start = _ENDOFCHAIN
        root_size = 0
        wanted: list[tuple[str, int, int, int]] = []
        for pos in range(0, len(dir_bytes) - 127, 128):
            entry = dir_bytes[pos : pos + 128]
            name_len = struct.unpack_from("<H", entry, 0x40)[0]
            obj_type = entry[0x42]
            if obj_type == 0 or name_len < 2 or name_len > 64:
                continue
            raw_name = entry[: name_len - 2]
            try:
                name = raw_name.decode("utf-16-le", errors="ignore").strip("\x00")
            except UnicodeDecodeError:
                continue
            if not name:
                continue
            names.add(name)
            start_sid = struct.unpack_from("<I", entry, 0x74)[0]
            stream_size = struct.unpack_from("<Q" if sector_shift == 12 else "<I", entry, 0x78)[0]
            if obj_type == 5:
                root_start = start_sid
                root_size = stream_size
            elif obj_type == 2 and name in _OLE2_STREAM_HEADER_BYTES:
                wanted.append((name, start_sid, stream_size, _OLE2_STREAM_HEADER_BYTES[name]))

        if not names:
            return False, names, headers

        if wanted:
            root_chain: list[int] | None = None
            mini_fat: array.array | None = None

            def _ensure_mini_tables() -> bool:
                nonlocal root_chain, mini_fat
                if root_chain is not None and mini_fat is not None:
                    return True
                if root_start >= 0xFFFFFFFA or root_size <= 0 or root_size > file_size:
                    return False
                mf_ok, mf_bytes = _read_chain(
                    mini_fat_start, _OLE2_MAX_MINIFAT_BYTES, allow_truncate=False
                )
                if not mf_ok or len(mf_bytes) < 4:
                    return False
                mini_fat = array.array("I")
                mini_fat.extend(struct.unpack_from(f"<{len(mf_bytes) // 4}I", mf_bytes, 0))
                chain: list[int] = []
                sid = root_start
                seen_root: set[int] = set()
                needed_sectors = (root_size + sector_size - 1) // sector_size
                if needed_sectors > max_file_sectors:
                    return False
                while sid < 0xFFFFFFFA and len(chain) < needed_sectors:
                    if sid in seen_root or sid >= len(fat) or sid >= max_file_sectors:
                        return False
                    seen_root.add(sid)
                    chain.append(sid)
                    sid = fat[sid]
                if len(chain) < needed_sectors:
                    return False
                root_chain = chain
                return True

            def _read_mini_bytes(byte_offset: int, length: int) -> bytes:
                assert root_chain is not None
                if byte_offset < 0 or byte_offset + length > root_size:
                    return b""
                buf = bytearray()
                rem = length
                cur = byte_offset
                while rem > 0:
                    sec_idx = cur // sector_size
                    sec_off = cur % sector_size
                    if sec_idx >= len(root_chain):
                        return b""
                    sec = _read_sector(root_chain[sec_idx])
                    if not sec:
                        return b""
                    take = min(rem, sector_size - sec_off)
                    buf.extend(sec[sec_off : sec_off + take])
                    cur += take
                    rem -= take
                return bytes(buf)

            for name, start_sid, stream_size, want_bytes in wanted:
                read_len = min(want_bytes, stream_size) if stream_size > 0 else 0
                if read_len == 0:
                    headers.setdefault(name, []).append(b"")
                    continue
                if stream_size >= mini_cutoff or mini_cutoff == 0:
                    ok_stream, chunk = _read_chain(start_sid, read_len, allow_truncate=True)
                    if not ok_stream or len(chunk) < read_len:
                        return False, names, headers
                    headers.setdefault(name, []).append(chunk[:read_len])
                else:
                    if not _ensure_mini_tables():
                        return False, names, headers
                    assert mini_fat is not None
                    out = bytearray()
                    sid = start_sid
                    seen_mini: set[int] = set()
                    while sid < 0xFFFFFFFA and len(out) < read_len:
                        if sid in seen_mini or sid >= len(mini_fat):
                            return False, names, headers
                        seen_mini.add(sid)
                        take = min(mini_sector_size, read_len - len(out))
                        chunk = _read_mini_bytes(sid * mini_sector_size, take)
                        if len(chunk) < take:
                            return False, names, headers
                        out.extend(chunk)
                        sid = mini_fat[sid]
                    if len(out) < read_len:
                        return False, names, headers
                    headers.setdefault(name, []).append(bytes(out[:read_len]))
        return True, names, headers
    except Exception as exc:  # noqa: BLE001 - fail-closed on malformed OLE2
        logger.debug(f"[解析缓存] 检查 OLE2 加密标记失败，按禁盘处理：{exc!r}")
        return False, names, headers


def is_password_protected_office_file(path: str | Path) -> bool:
    """Return True if an Office file is password-protected or its encryption state cannot be verified.

    Fail-closed: unreadable, missing, truncated, corrupt, or uncheckable files return ``True``
    so potentially encrypted content is never written to L2 disk cache.
    """
    file_path = Path(path)
    if not file_path.is_file():
        logger.debug(f"[解析缓存] Office 文件不存在或不可读，按禁盘处理：{file_path.name}")
        return True
    suffix = file_path.suffix.lower()
    try:
        file_size = file_path.stat().st_size
        with file_path.open("rb") as handle:
            head = handle.read(8)
    except OSError as exc:
        logger.debug(f"[解析缓存] 读取文件头检测加密状态失败，按禁盘处理：{exc!r}")
        return True

    if len(head) < 4:
        return True

    if suffix in _OOXML_SUFFIXES:
        if head == _OLE2_MAGIC:
            return True
        if head[:4] == _ZIP_MAGIC:
            try:
                with zipfile.ZipFile(file_path) as archive:
                    return any(bool(info.flag_bits & 0x1) for info in archive.infolist())
            except (zipfile.BadZipFile, OSError) as exc:
                logger.debug(f"[解析缓存] 检测 ZIP 加密标志失败，按禁盘处理：{exc!r}")
                return True
        logger.debug(f"[解析缓存] OOXML 文件头既非 ZIP 也非 OLE2，按禁盘处理：{file_path.name}")
        return True

    if head[:4] == _ZIP_MAGIC:
        try:
            with zipfile.ZipFile(file_path) as archive:
                return any(bool(info.flag_bits & 0x1) for info in archive.infolist())
        except (zipfile.BadZipFile, OSError) as exc:
            logger.debug(f"[解析缓存] 检测 ZIP 加密标志失败，按禁盘处理：{exc!r}")
            return True

    if len(head) < 8:
        return True

    if head != _OLE2_MAGIC:
        return False

    try:
        with file_path.open("rb") as handle:
            ole2_ok, names, headers = _ole2_read_directory_and_streams(handle, file_size)
    except OSError as exc:
        logger.debug(f"[解析缓存] 读取 OLE2 文件检测加密失败，按禁盘处理：{exc!r}")
        return True

    if not ole2_ok or not names:
        return True

    if "EncryptedPackage" in names or "EncryptionInfo" in names or "EncryptedSummary" in names:
        return True

    if suffix in _LEGACY_XLS_SUFFIXES:
        for stream_name in ("Workbook", "Book"):
            for stream_data in headers.get(stream_name, ()):
                if stream_data and _biff8_has_filepass(stream_data):
                    return True
        xlrd_mod = _load_xlrd()
        if xlrd_mod is None:
            logger.debug("[解析缓存] 缺少 xlrd 无法确认 .xls 加密状态，按禁盘处理")
            return True
        try:
            with open(os.devnull, "w", encoding="utf-8") as quiet:
                book = xlrd_mod.open_workbook(
                    str(file_path),
                    formatting_info=False,
                    on_demand=True,
                    ignore_workbook_corruption=True,
                    logfile=quiet,
                )
                book.release_resources()
        except Exception as exc:  # noqa: BLE001 - fail-closed on any xlrd failure
            logger.debug(f"[解析缓存] xlrd 检测 .xls 加密状态失败，按禁盘处理：{exc!r}")
            return True

    if suffix in _LEGACY_DOC_SUFFIXES:
        wd_headers = headers.get("WordDocument")
        if not wd_headers:
            return True
        for wd in wd_headers:
            if len(wd) < 12:
                return True
            w_ident = struct.unpack_from("<H", wd, 0)[0]
            flags = struct.unpack_from("<H", wd, 10)[0]
            # Fail-closed: every WordDocument stream must be a known Word 95/97-2003 FIB with fEncrypted=0.
            if w_ident not in (0xA5EC, 0xA5DC) or bool(flags & 0x0100):
                return True

    if suffix in _LEGACY_PPT_SUFFIXES:
        cu_headers = headers.get("Current User")
        if not cu_headers:
            return True
        for cu in cu_headers:
            if len(cu) < 16:
                return True
            header_token = struct.unpack_from("<I", cu, 12)[0]
            # Fail-closed: every Current User stream must carry the unencrypted headerToken (0xE391C05F).
            if header_token != 0xE391C05F:
                return True

    return False


def _deny_encrypted_office(path: Path) -> bool:
    return is_password_protected_office_file(path)


def _clear_office_cache_memos() -> int:
    with _dist_version_lock:
        removed = len(_dist_version_cache)
        _dist_version_cache.clear()
    return removed


register_disk_policy(_OFFICE_SUFFIXES, _deny_encrypted_office)
register_memory_cache_clearer(_clear_office_cache_memos)


# ── Tier B converted files via SharedParseCache.get_or_build_file_copy ────────


def _valid_ooxml_zip(path: str | Path, required_member: str) -> bool:
    """Return True only when ``path`` is a readable OOXML zip with a non-empty, CRC-valid core part."""
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size <= 0:
            return False
        with zipfile.ZipFile(p, "r") as zf:
            return bool(zf.read(required_member))
    except (OSError, zipfile.BadZipFile, KeyError, zlib.error, RuntimeError) as exc:
        logger.debug(f"[解析缓存] 校验 OOXML 缓存文件失败（{required_member}）：{exc!r}")
        return False


def is_valid_zip_file(path: str | Path) -> bool:
    """Return True if ``path`` exists, is non-empty, and opens as a valid ZIP archive."""
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size <= 0:
            return False
        with zipfile.ZipFile(p, "r") as zf:
            return bool(zf.namelist())
    except (OSError, zipfile.BadZipFile, zlib.error) as exc:
        logger.debug(f"[解析缓存] 校验 ZIP 缓存文件失败：{exc!r}")
        return False


def _is_cacheable_conversion_meta(meta: Any) -> bool:
    return (
        isinstance(meta, Mapping)
        and meta.get("schema") == 1
        and isinstance(meta.get("fallback_messages"), list)
        and not meta["fallback_messages"]
    )


def _is_cacheable_word_prepared_meta(meta: Any) -> bool:
    return (
        isinstance(meta, Mapping)
        and meta.get("schema") == 1
        and isinstance(meta.get("has_automatic_numbering"), bool)
        and all(
            isinstance(meta.get(key), int) and not isinstance(meta.get(key), bool)
            for key in ("labels_seen", "labels_prepended", "numbering_kept", "joined_breaks")
        )
    )


def _is_cacheable_xls_meta(meta: Any) -> bool:
    if not isinstance(meta, Mapping) or meta.get("schema") != 1:
        return False
    mode = meta.get("conversion_mode")
    return isinstance(mode, str) and bool(mode.strip()) and mode != "compatibility_fallback"


def get_or_build_converted_file(
    source_path: str | Path,
    *,
    namespace: str,
    meta_namespace: str = "",
    ext: str,
    parser_ver: str | Callable[[], str],
    opts: Mapping[str, Any],
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
    validator: Callable[[Path], bool] | None = None,
    cacheable: Callable[[Mapping[str, Any]], bool] | None = None,
    allow_disk_cache: bool | None = None,
    should_stop: Callable[[], bool] | None = None,
    stop_errors: tuple[type[BaseException], ...] = (),
    cache: SharedParseCache | None = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Lookup or build a Tier B converted Office file + Tier A metadata JSON.

    Delegates single-flight, atomic copy, validation, degraded-result skipping,
    and disk-denied bypass to :meth:`SharedParseCache.get_or_build_file_copy`.
    Returns ``(output_path, meta_dict, from_cache)``.
    """
    del meta_namespace  # unified API keys metadata under f"{namespace}.meta"
    if not parse_cache_enabled():
        built_path, meta = builder()
        return built_path, meta, False

    src = Path(source_path)
    disk_ok = disk_cache_allowed(src) if allow_disk_cache is None else bool(allow_disk_cache)
    ver = parser_ver() if callable(parser_ver) else parser_ver
    target_cache = cache if cache is not None else default_parse_cache()
    dest = dest_factory() if disk_ok else src
    built_holder: list[Path] = []

    def _safe_cacheable(meta_obj: Any) -> bool:
        if cacheable is None:
            return True
        if not isinstance(meta_obj, Mapping):
            return False
        try:
            return bool(cacheable(meta_obj))
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            logger.debug(f"[解析缓存] 校验 {namespace} 元数据失败，按未命中处理：{exc!r}")
            return False

    cacheable_fn = _safe_cacheable if cacheable is not None else None

    def _build(target: Path) -> dict[str, Any]:
        built_path, meta = builder()
        built_holder.append(built_path)
        if not disk_ok:
            mark_disk_denied(built_path)
            return meta
        if cacheable_fn is not None and not cacheable_fn(meta):
            return meta
        if built_path != target:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(built_path, target)
        return meta

    try:
        hit, raw_meta = target_cache.get_or_build_file_copy(
            namespace,
            src,
            ver,
            opts,
            dest,
            _build,
            ext=ext,
            validate=validator,
            cacheable=cacheable_fn,
            allow_disk_cache=disk_ok,
            should_stop=should_stop,
            stop_errors=stop_errors,
        )
    except BaseException:
        if disk_ok and dest != src:
            try:
                dest.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"[解析缓存] 异常时清理转换暂存副本失败：{exc!r}")
        raise
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    if hit:
        return dest, meta, True
    built_path = built_holder[-1]
    if disk_ok and built_path != dest:
        try:
            dest.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug(f"[解析缓存] 清理转换暂存副本失败：{exc!r}")
    return built_path, meta, False


def invalidate_converted_file(
    source_path: str | Path,
    *,
    namespace: str,
    meta_namespace: str = "",
    parser_ver: str | Callable[[], str],
    opts: Mapping[str, Any],
    cache: SharedParseCache | None = None,
) -> None:
    """Remove a Tier B converted blob and its Tier A metadata from cache."""
    if not parse_cache_enabled():
        return
    target_cache = cache if cache is not None else default_parse_cache()
    try:
        digest = target_cache.hash_file(source_path)
    except OSError as exc:
        logger.debug(f"[解析缓存] 失效转换缓存时计算哈希失败：{exc!r}")
        return
    ver = parser_ver() if callable(parser_ver) else parser_ver
    blob_key = target_cache.make_key(namespace, digest, ver, opts)
    meta_ns = meta_namespace or f"{namespace}.meta"
    meta_key = target_cache.make_key(meta_ns, blob_key, ver, opts)
    target_cache.disk.delete(blob_key)
    target_cache.memory.delete(meta_key)
    target_cache.disk.delete(meta_key)


def get_or_build_doc_conversion(
    source_path: str | Path,
    *,
    prefer_native_word: bool,
    allow_compatibility_fallback: bool,
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
    validator: Callable[[Path], bool],
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Cache legacy ``.doc -> .docx`` conversion under ``word.doc_convert``."""
    return get_or_build_converted_file(
        source_path,
        namespace=NS_WORD_DOC_CONVERT,
        ext="docx",
        parser_ver=word_converter_parser_ver,
        opts={
            "allow_fallback": bool(allow_compatibility_fallback),
            "fidelity_pref": "high" if prefer_native_word else "compat",
        },
        dest_factory=dest_factory,
        builder=builder,
        validator=validator,
        cacheable=_is_cacheable_conversion_meta,
        should_stop=should_stop,
        cache=cache,
    )


def get_or_build_word_prepared(
    source_path: str | Path,
    *,
    protect_front_matter: bool,
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Cache preprocessed ``.docx`` under ``word.prepared``."""
    return get_or_build_converted_file(
        source_path,
        namespace=NS_WORD_PREPARED,
        ext="docx",
        parser_ver=word_prepared_parser_ver,
        opts={
            "protect_front_matter": bool(protect_front_matter),
            "keep_numbering": True,
        },
        dest_factory=dest_factory,
        builder=builder,
        validator=lambda p: _valid_ooxml_zip(p, "word/document.xml"),
        cacheable=_is_cacheable_word_prepared_meta,
        should_stop=should_stop,
        cache=cache,
    )


def get_or_build_xls_conversion(
    source_path: str | Path,
    *,
    allow_fallback: bool,
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Cache legacy ``.xls -> .xlsx`` conversion under ``excel.xls_convert``."""
    return get_or_build_converted_file(
        source_path,
        namespace=NS_EXCEL_XLS_CONVERT,
        ext="xlsx",
        parser_ver=xls_converter_parser_ver,
        opts={"allow_fallback": bool(allow_fallback)},
        dest_factory=dest_factory,
        builder=builder,
        validator=lambda p: _valid_ooxml_zip(p, "xl/workbook.xml"),
        cacheable=_is_cacheable_xls_meta,
        should_stop=should_stop,
        cache=cache,
    )


def get_or_build_ppt_conversion(
    source_path: str | Path,
    *,
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
    validator: Callable[[Path], bool],
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Cache legacy ``.ppt/.pps -> .pptx`` conversion under ``ppt.ppt_convert``."""
    return get_or_build_converted_file(
        source_path,
        namespace=NS_PPT_CONVERT,
        ext="pptx",
        parser_ver=ppt_converter_parser_ver,
        opts={},
        dest_factory=dest_factory,
        builder=builder,
        validator=validator,
        cacheable=_is_cacheable_conversion_meta,
        should_stop=should_stop,
        cache=cache,
    )


def invalidate_ppt_conversion(
    source_path: str | Path,
    *,
    cache: SharedParseCache | None = None,
) -> None:
    """Invalidate a cached legacy PPT conversion in L2."""
    invalidate_converted_file(
        source_path,
        namespace=NS_PPT_CONVERT,
        parser_ver=ppt_converter_parser_ver,
        opts={},
        cache=cache,
    )


# ── Tier A parse_facts via SharedParseCache.get_or_compute ────────────────────


def _schema_decoder(
    expected_schema: int,
    *,
    require_list_key: str | None = None,
) -> Callable[[Any], dict[str, Any]]:
    def _decode(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict) or raw.get("schema") != expected_schema:
            raise ValueError(f"unexpected parse_facts schema (expected {expected_schema})")
        if require_list_key is not None and not isinstance(raw.get(require_list_key), list):
            raise ValueError(f"parse_facts missing list field {require_list_key!r}")
        return raw

    return _decode


_WORD_FACTS_DECODE = _schema_decoder(WORD_FACTS_SCHEMA)
_EXCEL_FACTS_DECODE = _schema_decoder(EXCEL_FACTS_SCHEMA)
_PPTX_FACTS_DECODE = _schema_decoder(PPTX_FACTS_SCHEMA)


def _lookup_facts(
    path: str | Path,
    *,
    namespace: str,
    parser_ver_fn: Callable[[], str],
    opts: Mapping[str, Any],
    expected_schema: int,
    allow_disk_cache: bool | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any] | None:
    if not parse_cache_enabled():
        return None
    file_path = Path(path)
    disk_ok = disk_cache_allowed(file_path) if allow_disk_cache is None else bool(allow_disk_cache)
    target_cache = cache if cache is not None else default_parse_cache()
    try:
        key, _sha = target_cache.make_file_key(namespace, file_path, parser_ver_fn(), opts)
    except OSError as exc:
        logger.debug(f"[解析缓存] 查询 {namespace} 计算哈希失败：{exc!r}")
        return None
    cached = target_cache.get_json(key, allow_disk_cache=disk_ok)
    if isinstance(cached, dict) and cached.get("schema") == expected_schema:
        return cached
    return None


def lookup_word_parse_facts(
    path: str | Path,
    *,
    protect_front_matter: bool = False,
    revision_mode: str = "skip",
    allow_disk_cache: bool | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any] | None:
    """Lookup cached ``word.parse_facts`` without building on miss."""
    return _lookup_facts(
        path,
        namespace=NS_WORD_PARSE_FACTS,
        parser_ver_fn=word_parse_parser_ver,
        opts={
            "protect_front_matter": bool(protect_front_matter),
            "revision_mode": str(revision_mode or "skip"),
        },
        expected_schema=WORD_FACTS_SCHEMA,
        allow_disk_cache=allow_disk_cache,
        cache=cache,
    )


def get_or_build_word_parse_facts(
    path: str | Path,
    *,
    protect_front_matter: bool = False,
    revision_mode: str = "skip",
    builder: Callable[[], dict[str, Any]],
    allow_disk_cache: bool | None = None,
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any]:
    """Return cached ``word.parse_facts`` or build them in a single Document open."""
    if not parse_cache_enabled():
        return builder()
    target_cache = cache if cache is not None else default_parse_cache()
    opts = {
        "protect_front_matter": bool(protect_front_matter),
        "revision_mode": str(revision_mode or "skip"),
    }
    return target_cache.get_or_compute(
        NS_WORD_PARSE_FACTS,
        Path(path),
        word_parse_parser_ver(),
        opts,
        builder,
        decode=_WORD_FACTS_DECODE,
        allow_disk_cache=allow_disk_cache,
        should_stop=should_stop,
    )


def with_word_parse_facts(
    path: str | Path,
    *,
    protect_front_matter: bool = False,
    revision_mode: str = "skip",
    build_facts: Callable[[], dict[str, Any]],
    from_facts: Callable[[dict[str, Any]], T],
    uncached: Callable[[], T],
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> T:
    """Read a slice of ``word.parse_facts`` when cache is on, else run ``uncached()``."""
    if not parse_cache_enabled():
        return uncached()
    facts = get_or_build_word_parse_facts(
        path,
        protect_front_matter=protect_front_matter,
        revision_mode=revision_mode,
        builder=build_facts,
        should_stop=should_stop,
        cache=cache,
    )
    return from_facts(facts)


def with_cached_word_parse_facts(
    path: str | Path,
    *,
    variants: Sequence[tuple[bool, str]],
    from_facts: Callable[[dict[str, Any]], T],
    uncached: Callable[[], T],
    cache: SharedParseCache | None = None,
) -> T:
    """Hit-only ``word.parse_facts`` lookup across option variants; falls back to ``uncached()``."""
    if not parse_cache_enabled():
        return uncached()
    for protect_fm, rev_mode in variants:
        cached = lookup_word_parse_facts(
            path,
            protect_front_matter=protect_fm,
            revision_mode=rev_mode,
            cache=cache,
        )
        if cached is not None:
            return from_facts(cached)
    return uncached()


class WordFactsSession:
    """Per-task facade holding cached Word parse facts and shared-doc templates.

    When the parse cache is disabled, every method is a direct pass-through to
    its ``fallback`` callback (exact ``main`` behavior).
    """

    def __init__(
        self,
        *,
        protect_front_matter: bool = False,
        revision_mode: str = "skip",
        should_stop: Callable[[], bool] | None = None,
        cache: SharedParseCache | None = None,
    ) -> None:
        self._protect_front_matter = bool(protect_front_matter)
        self._revision_mode = str(revision_mode or "skip")
        self._should_stop = should_stop
        self._cache = cache
        self._facts_by_path: dict[Path, dict[str, Any]] = {}
        self._templates_by_path: dict[Path, list[str]] = {}

    def prepare_file(
        self,
        path: str | Path,
        *,
        build_facts: Callable[[], dict[str, Any]],
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        if not parse_cache_enabled():
            return None
        file_path = Path(path)
        facts = get_or_build_word_parse_facts(
            file_path,
            protect_front_matter=self._protect_front_matter,
            revision_mode=self._revision_mode,
            builder=build_facts,
            should_stop=should_stop if should_stop is not None else self._should_stop,
            cache=self._cache,
        )
        self._facts_by_path[file_path] = facts
        return facts

    def open_shared_doc(
        self,
        path: str | Path,
        *,
        open_doc: Callable[[], Any],
        read_templates: Callable[[Any], Sequence[str]],
    ) -> Any | None:
        if not parse_cache_enabled():
            return None
        file_path = Path(path)
        try:
            doc = open_doc()
        except Exception as exc:  # noqa: BLE001 - fall back to normal per-step opens
            logger.debug(f"阶段 1 共享只读 Document 打开失败，回退常规读取：{exc!r}")
            return None
        try:
            self._templates_by_path[file_path] = list(read_templates(doc))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"阶段 1 共享 Document 读取编号模板失败：{exc!r}")
        return doc

    def from_facts(
        self,
        path: str | Path,
        extract: Callable[[dict[str, Any]], T],
        *,
        fallback: Callable[[], T],
    ) -> T:
        facts = self._facts_by_path.get(Path(path))
        if facts is None:
            return fallback()
        return extract(facts)

    def numbering_templates(
        self,
        path: str | Path,
        *,
        from_facts: Callable[[dict[str, Any]], list[str]],
        fallback: Callable[[], list[str]],
    ) -> list[str]:
        if not parse_cache_enabled():
            return fallback()
        file_path = Path(path)
        facts = self._facts_by_path.get(file_path)
        if facts is not None:
            return from_facts(facts)
        if file_path in self._templates_by_path:
            return list(self._templates_by_path[file_path])
        cached = lookup_word_parse_facts(
            file_path,
            protect_front_matter=self._protect_front_matter,
            revision_mode=self._revision_mode,
            cache=self._cache,
        )
        if cached is not None:
            return from_facts(cached)
        return fallback()


# ── Excel parse_facts & ExcelFactsView ────────────────────────────────────────


def _is_complete_excel_facts(facts: Any, *, scope: str = "full") -> bool:
    """Reject partial/degraded excel.parse_facts (e.g. failed collector) from being cached."""
    if not isinstance(facts, Mapping) or facts.get("schema") != EXCEL_FACTS_SCHEMA:
        return False
    if facts.get("format") == "xls":
        return isinstance(facts.get("sheets"), list)
    if facts.get("format") != "xlsx" or not isinstance(facts.get("sheets"), list):
        return False
    raw_ws_count = facts.get("worksheet_count")
    if not isinstance(raw_ws_count, int) or isinstance(raw_ws_count, bool):
        return False
    if scope == "scan":
        return all(
            isinstance(facts.get(key), int) and not isinstance(facts.get(key), bool)
            for key in ("text_cell_count", "image_count", "shape_text_count", "comment_count")
        )
    return (
        isinstance(facts.get("marked_sources"), dict)
        and bool(facts.get("embedded_ok"))
        and bool(facts.get("chart_ok"))
    )


def get_or_build_excel_parse_facts(
    path: str | Path,
    *,
    builder: Callable[[], dict[str, Any]],
    scope: str = "full",
    allow_disk_cache: bool | None = None,
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any]:
    """Return cached ``excel.parse_facts`` for ``scope`` (``'scan'`` or ``'full'``) or build once."""
    if not parse_cache_enabled():
        return builder()
    target_cache = cache if cache is not None else default_parse_cache()
    normalized_scope = str(scope or "full")
    return target_cache.get_or_compute(
        NS_EXCEL_PARSE_FACTS,
        Path(path),
        excel_parse_parser_ver(),
        {"scope": normalized_scope},
        builder,
        decode=_EXCEL_FACTS_DECODE,
        cacheable=lambda facts: _is_complete_excel_facts(facts, scope=normalized_scope),
        allow_disk_cache=allow_disk_cache,
        should_stop=should_stop,
    )


def with_excel_parse_facts(
    path: str | Path,
    *,
    build_facts: Callable[[], dict[str, Any]],
    from_facts: Callable[[dict[str, Any]], T],
    uncached: Callable[[], T],
    scope: str = "full",
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> T:
    """Read a slice of ``excel.parse_facts`` when cache is on, else run ``uncached()``."""
    if not parse_cache_enabled():
        return uncached()
    facts = get_or_build_excel_parse_facts(
        path,
        builder=build_facts,
        scope=scope,
        should_stop=should_stop,
        cache=cache,
    )
    return from_facts(facts)


class ExcelFactsView:
    """Lazy per-workbook view over ``excel.parse_facts`` with direct pass-through when off."""

    def __init__(
        self,
        path: str | Path,
        *,
        build_facts: Callable[[], dict[str, Any]],
        should_stop: Callable[[], bool] | None = None,
        cache: SharedParseCache | None = None,
    ) -> None:
        self._path = Path(path)
        self._build_facts = build_facts
        self._should_stop = should_stop
        self._cache = cache
        self._loaded = False
        self._facts: dict[str, Any] | None = None

    def _get_facts(self, *, suppress_errors: bool) -> dict[str, Any] | None:
        if not parse_cache_enabled():
            return None
        if self._loaded:
            return self._facts
        self._loaded = True
        if not self._path.is_file():
            return None
        try:
            self._facts = get_or_build_excel_parse_facts(
                self._path,
                builder=self._build_facts,
                should_stop=self._should_stop,
                cache=self._cache,
            )
        except SingleFlightCancelled:
            self._loaded = False
            raise
        except Exception as exc:  # noqa: BLE001
            if not suppress_errors:
                raise
            logger.debug(f"[解析缓存] 读取 excel.parse_facts 失败，回退直接读取：{exc!r}")
            self._facts = None
        return self._facts

    def marked_sources(
        self,
        wanted: set[str],
        *,
        fallback: Callable[[], dict[str, str]],
    ) -> dict[str, str]:
        facts = self._get_facts(suppress_errors=True)
        if facts is not None:
            raw = facts.get("marked_sources")
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items() if str(k) in wanted}
        return fallback()

    def embedded_units(
        self,
        *,
        include_comments: bool,
        shape_kind: str,
        use_cache: bool = True,
        fallback: Callable[[], list[tuple[str, str]] | None],
    ) -> list[tuple[str, str]] | None:
        if use_cache:
            facts = self._get_facts(suppress_errors=True)
            if (
                facts is not None
                and facts.get("embedded_ok")
                and isinstance(facts.get("embedded_units"), list)
            ):
                return [
                    (str(u.get("kind") or ""), str(u.get("text") or ""))
                    for u in facts["embedded_units"]
                    if isinstance(u, dict)
                    and (str(u.get("kind") or "") == shape_kind or include_comments)
                ]
        return fallback()

    def chart_texts(
        self,
        *,
        use_cache: bool = True,
        fallback: Callable[[], tuple[list[str], int] | None],
    ) -> tuple[list[str], int] | None:
        if use_cache:
            facts = self._get_facts(suppress_errors=True)
            if (
                facts is not None
                and facts.get("chart_ok")
                and isinstance(facts.get("chart_texts"), list)
            ):
                return (
                    [str(item) for item in facts["chart_texts"]],
                    int(facts.get("new_charts", 0) or 0),
                )
        return fallback()

    def display_text_counts(
        self,
        *,
        fallback: Callable[[], dict[str, int] | None],
    ) -> dict[str, int] | None:
        if self._path.suffix.lower() != ".xls":
            facts = self._get_facts(suppress_errors=True)
            if facts is not None:
                raw = facts.get("display_text_counts")
                if isinstance(raw, dict):
                    return {str(k): int(v) for k, v in raw.items()}
        return fallback()

    def sheet_texts(
        self,
        *,
        formula_display_value_backfill: bool,
        predicate: Callable[[str], bool],
        fallback: Callable[[], tuple[list[str], int]],
    ) -> tuple[list[str], int]:
        facts = self._get_facts(suppress_errors=False)
        if facts is None:
            return fallback()
        raw_worksheet_count = facts.get("worksheet_count")
        if isinstance(raw_worksheet_count, int) and not isinstance(raw_worksheet_count, bool):
            sheet_count = raw_worksheet_count
        else:
            raw_sheets = facts.get("sheets")
            sheet_count = len(raw_sheets) if isinstance(raw_sheets, list) else 0
        if formula_display_value_backfill:
            raw_counts = facts.get("display_text_counts")
            candidates = list(raw_counts.keys()) if isinstance(raw_counts, dict) else []
        else:
            raw_non_formula = facts.get("non_formula_texts")
            candidates = list(raw_non_formula) if isinstance(raw_non_formula, list) else []
        return [str(t) for t in candidates if str(t) and predicate(str(t))], sheet_count


def excel_facts_view(
    path: str | Path,
    *,
    build_facts: Callable[[], dict[str, Any]],
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> ExcelFactsView:
    """Create a lazy :class:`ExcelFactsView` for ``path``."""
    return ExcelFactsView(
        path,
        build_facts=build_facts,
        should_stop=should_stop,
        cache=cache,
    )


# ── PPT & Generic Adapter parse_facts (Tier A) ────────────────────────────────


def lookup_pptx_parse_facts(
    path: str | Path,
    *,
    allow_disk_cache: bool | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any] | None:
    """Lookup cached ``adapter.parse_facts`` for a ``.pptx`` without building."""
    return _lookup_facts(
        path,
        namespace=NS_ADAPTER_PARSE_FACTS,
        parser_ver_fn=pptx_parse_parser_ver,
        opts={},
        expected_schema=PPTX_FACTS_SCHEMA,
        allow_disk_cache=allow_disk_cache,
        cache=cache,
    )


def get_or_build_pptx_parse_facts(
    path: str | Path,
    *,
    builder: Callable[[], dict[str, Any]],
    allow_disk_cache: bool | None = None,
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any]:
    """Return cached ``adapter.parse_facts`` for a ``.pptx`` or parse once."""
    if not parse_cache_enabled():
        return builder()
    target_cache = cache if cache is not None else default_parse_cache()
    return target_cache.get_or_compute(
        NS_ADAPTER_PARSE_FACTS,
        Path(path),
        pptx_parse_parser_ver(),
        {},
        builder,
        decode=_PPTX_FACTS_DECODE,
        allow_disk_cache=allow_disk_cache,
        should_stop=should_stop,
    )


def with_pptx_parse_facts(
    path: str | Path,
    *,
    build_facts: Callable[[], dict[str, Any]],
    from_facts: Callable[[dict[str, Any]], T | None],
    uncached: Callable[[], T],
    should_stop: Callable[[], bool] | None = None,
    cache: SharedParseCache | None = None,
) -> T:
    """Read a slice of PPTX ``adapter.parse_facts`` when cache is on, else run ``uncached()``."""
    if not parse_cache_enabled():
        return uncached()
    facts = get_or_build_pptx_parse_facts(
        path,
        builder=build_facts,
        should_stop=should_stop,
        cache=cache,
    )
    projected = from_facts(facts)
    if projected is not None:
        return projected
    return uncached()


def with_cached_pptx_parse_facts(
    path: str | Path,
    *,
    from_facts: Callable[[dict[str, Any]], T | None],
    uncached: Callable[[], T],
    cache: SharedParseCache | None = None,
) -> T:
    """Hit-only PPTX ``adapter.parse_facts`` lookup; falls back to ``uncached()``."""
    cached = lookup_pptx_parse_facts(path, cache=cache)
    if cached is not None:
        projected = from_facts(cached)
        if projected is not None:
            return projected
    return uncached()


def get_or_build_adapter_extract_facts(
    path: str | Path,
    *,
    manifest_id: str,
    manifest_version: str,
    adapter_dir: Path,
    options: Mapping[str, Any] | None,
    builder: Callable[[], list[dict[str, Any]]],
    allow_disk_cache: bool | None = None,
    cache: SharedParseCache | None = None,
) -> list[dict[str, Any]]:
    """Return cached ``adapter.parse_facts`` unit dicts for a non-PPTX adapter."""
    return _get_or_build_adapter_extract_facts(
        path,
        manifest_id=manifest_id,
        manifest_version=manifest_version,
        adapter_dir=adapter_dir,
        options=options,
        builder=builder,
        allow_disk_cache=allow_disk_cache,
        cache=cache,
        sdk_dir=_REPO_ROOT / ADAPTER_SDK_DIR,
    )


__all__ = [
    "ADAPTER_FACTS_SCHEMA",
    "ADAPTER_PARSE_VER",
    "ADAPTER_SDK_DIR",
    "ADAPTER_WRITE_ONLY_OPTION_KEYS",
    "CachedAdapterHost",
    "EXCEL_FACTS_SCHEMA",
    "EXCEL_PARSE_VER",
    "ExcelFactsView",
    "NS_ADAPTER_PARSE_FACTS",
    "NS_EXCEL_PARSE_FACTS",
    "NS_EXCEL_XLS_CONVERT",
    "NS_EXCEL_XLS_CONVERT_META",
    "NS_PPT_CONVERT",
    "NS_PPT_CONVERT_META",
    "NS_WORD_DOC_CONVERT",
    "NS_WORD_DOC_CONVERT_META",
    "NS_WORD_PARSE_FACTS",
    "NS_WORD_PREPARED",
    "NS_WORD_PREPARED_META",
    "PPTX_FACTS_SCHEMA",
    "PPT_CONV_VER",
    "WORD_CONV_VER",
    "WORD_FACTS_SCHEMA",
    "WORD_PARSE_VER",
    "WORD_PREP_VER",
    "WordFactsSession",
    "XLS_CONV_VER",
    "adapter_parse_parser_ver",
    "disk_cache_allowed",
    "excel_facts_view",
    "excel_parse_parser_ver",
    "filter_adapter_extract_options",
    "get_or_build_adapter_extract_facts",
    "get_or_build_converted_file",
    "get_or_build_doc_conversion",
    "get_or_build_excel_parse_facts",
    "get_or_build_ppt_conversion",
    "get_or_build_pptx_parse_facts",
    "get_or_build_word_parse_facts",
    "get_or_build_word_prepared",
    "get_or_build_xls_conversion",
    "import_xlrd",
    "invalidate_converted_file",
    "invalidate_ppt_conversion",
    "is_password_protected_office_file",
    "is_valid_zip_file",
    "lookup_pptx_parse_facts",
    "lookup_word_parse_facts",
    "mark_disk_denied",
    "ppt_converter_parser_ver",
    "pptx_parse_parser_ver",
    "register_soffice_finder",
    "with_cached_pptx_parse_facts",
    "with_cached_word_parse_facts",
    "with_excel_parse_facts",
    "with_pptx_parse_facts",
    "with_word_parse_facts",
    "word_converter_parser_ver",
    "word_parse_parser_ver",
    "word_prepared_parser_ver",
    "wrap_adapter_host",
    "xls_converter_parser_ver",
]
