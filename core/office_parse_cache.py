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

import importlib.metadata
import os
import platform
import plistlib
import shutil
import struct
import threading
import zipfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

from loguru import logger

from core.parse_cache import (
    SharedParseCache,
    code_fingerprint,
    default_parse_cache,
    disk_cache_allowed,
    parse_cache_enabled,
    parser_version,
    register_disk_policy,
    register_memory_cache_clearer,
)
from translator_adapter import TextUnit

try:
    import xlrd as _xlrd
except ImportError:
    _xlrd = None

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

NS_ADAPTER_PARSE_FACTS = "adapter.parse_facts"

WORD_CONV_VER = "word-conv-v1"
WORD_PREP_VER = "word-prep-v1"
WORD_PARSE_VER = "word-parse-v1"
XLS_CONV_VER = "xls-conv-v1"
EXCEL_PARSE_VER = "excel-parse-v1"
PPT_CONV_VER = "ppt-conv-v1"
ADAPTER_PARSE_VER = "adapter-parse-v1"

WORD_FACTS_SCHEMA = 1
EXCEL_FACTS_SCHEMA = 1
PPTX_FACTS_SCHEMA = 1
ADAPTER_FACTS_SCHEMA = 1

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"

_OOXML_SUFFIXES = frozenset({".docx", ".xlsx", ".pptx", ".pptm", ".ppsx", ".potx"})
_LEGACY_DOC_SUFFIXES = frozenset({".doc"})
_LEGACY_XLS_SUFFIXES = frozenset({".xls"})
_LEGACY_PPT_SUFFIXES = frozenset({".ppt", ".pps"})
_OFFICE_SUFFIXES = (
    _OOXML_SUFFIXES | _LEGACY_DOC_SUFFIXES | _LEGACY_XLS_SUFFIXES | _LEGACY_PPT_SUFFIXES
)

# Adapter options that only affect write-back (never extract output).
# ``target_lang`` is NOT here: the adapter protocol lets ``extract`` see the target
# language (core/format_adapter.py), so an extension may skip units by it.
ADAPTER_WRITE_ONLY_OPTION_KEYS = frozenset(
    {
        "bilingual",
        "layout_mode",
        "spacing",
        "_read_back",
    }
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
    "core/word_code.py",
    "core/docx_fast_text.py",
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
ADAPTER_SDK_DIR = "translator_adapter"
_ADAPTER_DIR_SKIP = frozenset({"__pycache__", "samples", ".git"})

_dist_version_lock = threading.Lock()
_dist_version_cache: dict[str, str] = {}

_soffice_finder_lock = threading.Lock()
_soffice_finder: Callable[[], Path | None] | None = None

_disk_denied_lock = threading.Lock()
_disk_denied_paths: set[str] = set()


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


def _filtered_dir_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return [directory]
    return [
        item
        for item in sorted(directory.rglob("*"))
        if item.is_file()
        and not any(part in _ADAPTER_DIR_SKIP for part in item.relative_to(directory).parts)
    ]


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
    code_fp = code_fingerprint(_filtered_dir_files(Path(adapter_dir)))
    sdk_fp = code_fingerprint(_filtered_dir_files(_REPO_ROOT / ADAPTER_SDK_DIR))
    return parser_version(
        ADAPTER_PARSE_VER,
        f"id={manifest_id}",
        f"ver={manifest_version}",
        f"code={code_fp}",
        f"sdk={sdk_fp}",
    )


# ── Password-protected Office file detection (L2 privacy redline) ─────────────


_ENDOFCHAIN = 0xFFFFFFFE


def _ole2_read_directory_and_streams(data: bytes) -> tuple[set[str], dict[str, bytes]]:
    """Minimal stdlib OLE2 (CFB) reader for encryption detection only.

    Returns ``(stream_names, selected_stream_headers)`` where ``selected_stream_headers``
    contains up to the first 64 bytes of ``WordDocument`` / ``Current User`` streams
    when present. Never raises on malformed data.
    """
    names: set[str] = set()
    headers: dict[str, bytes] = {}
    if len(data) < 512 or data[:8] != _OLE2_MAGIC:
        return names, headers
    try:
        sector_shift = struct.unpack_from("<H", data, 0x1E)[0]
        mini_shift = struct.unpack_from("<H", data, 0x20)[0]
        if sector_shift not in (9, 12) or mini_shift > sector_shift:
            return names, headers
        sector_size = 1 << sector_shift
        mini_sector_size = 1 << mini_shift
        dir_start = struct.unpack_from("<I", data, 0x30)[0]
        mini_cutoff = struct.unpack_from("<I", data, 0x38)[0]
        mini_fat_start = struct.unpack_from("<I", data, 0x3C)[0]
        difat_start = struct.unpack_from("<I", data, 0x44)[0]
        difat_count = struct.unpack_from("<I", data, 0x48)[0]

        def _read_sector(sid: int) -> bytes:
            off = (sid + 1) * sector_size
            if off < 0 or off + sector_size > len(data):
                return b""
            return data[off : off + sector_size]

        fat_sids: list[int] = []
        for idx in range(109):
            sid = struct.unpack_from("<I", data, 0x4C + idx * 4)[0]
            if sid < 0xFFFFFFFA:
                fat_sids.append(sid)
        curr_difat = difat_start
        seen_difat: set[int] = set()
        for _ in range(min(difat_count, 1024)):
            if curr_difat >= 0xFFFFFFFA or curr_difat in seen_difat:
                break
            seen_difat.add(curr_difat)
            sec = _read_sector(curr_difat)
            if not sec:
                break
            entries_per_sec = sector_size // 4 - 1
            for idx in range(entries_per_sec):
                sid = struct.unpack_from("<I", sec, idx * 4)[0]
                if sid < 0xFFFFFFFA:
                    fat_sids.append(sid)
            curr_difat = struct.unpack_from("<I", sec, entries_per_sec * 4)[0]

        fat: list[int] = []
        for sid in fat_sids[:4096]:
            sec = _read_sector(sid)
            if not sec:
                break
            fat.extend(struct.unpack(f"<{sector_size // 4}I", sec))

        def _read_chain(start_sid: int, max_bytes: int) -> bytes:
            if start_sid >= 0xFFFFFFFA:
                return b""
            out = bytearray()
            sid = start_sid
            seen: set[int] = set()
            while sid < 0xFFFFFFFA and sid not in seen and len(out) < max_bytes:
                seen.add(sid)
                sec = _read_sector(sid)
                if not sec:
                    break
                out.extend(sec)
                if sid >= len(fat):
                    break
                sid = fat[sid]
            return bytes(out[:max_bytes])

        dir_bytes = _read_chain(dir_start, 256 * 1024)
        root_start = _ENDOFCHAIN
        root_size = 0
        wanted: list[tuple[str, int, int]] = []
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
            stream_size = struct.unpack_from("<I", entry, 0x78)[0]
            if obj_type == 5:
                root_start = start_sid
                root_size = stream_size
            elif obj_type == 2 and name in {"WordDocument", "Current User"}:
                wanted.append((name, start_sid, stream_size))

        if wanted:
            mini_stream = b""
            mini_fat: list[int] = []
            for name, start_sid, stream_size in wanted:
                if stream_size >= mini_cutoff or mini_cutoff == 0:
                    headers[name] = _read_chain(start_sid, 64)
                else:
                    if not mini_stream and root_start < 0xFFFFFFFA and root_size > 0:
                        mini_stream = _read_chain(root_start, min(root_size, 2 * 1024 * 1024))
                        mf_bytes = _read_chain(mini_fat_start, 256 * 1024)
                        if len(mf_bytes) >= 4:
                            count = len(mf_bytes) // 4
                            mini_fat = list(struct.unpack_from(f"<{count}I", mf_bytes, 0))
                    if mini_stream:
                        out = bytearray()
                        sid = start_sid
                        seen_mini: set[int] = set()
                        while sid < 0xFFFFFFFA and sid not in seen_mini and len(out) < 64:
                            seen_mini.add(sid)
                            off = sid * mini_sector_size
                            if off + mini_sector_size > len(mini_stream):
                                break
                            out.extend(mini_stream[off : off + mini_sector_size])
                            if sid >= len(mini_fat):
                                break
                            sid = mini_fat[sid]
                        headers[name] = bytes(out[:64])
    except Exception as exc:  # noqa: BLE001 - conservative fallback on corrupt OLE2
        logger.debug(f"[解析缓存] 检查 OLE2 加密标记失败：{exc!r}")
    return names, headers


def is_password_protected_office_file(path: str | Path) -> bool:
    """Return True if an Office file appears to be password-protected / encrypted."""
    file_path = Path(path)
    if not file_path.is_file():
        return False
    suffix = file_path.suffix.lower()
    try:
        with file_path.open("rb") as handle:
            head = handle.read(8)
    except OSError as exc:
        logger.debug(f"[解析缓存] 读取文件头检测加密状态失败：{exc!r}")
        return False

    if suffix in _OOXML_SUFFIXES:
        if head == _OLE2_MAGIC:
            return True
        if head[:4] == _ZIP_MAGIC:
            try:
                with zipfile.ZipFile(file_path) as archive:
                    return any(bool(info.flag_bits & 0x1) for info in archive.infolist())
            except (zipfile.BadZipFile, OSError) as exc:
                logger.debug(f"[解析缓存] 检测 ZIP 加密标志失败：{exc!r}")
                return False
        return False

    if head != _OLE2_MAGIC:
        return False

    if suffix in _LEGACY_XLS_SUFFIXES and _xlrd is not None:
        try:
            with open(os.devnull, "w", encoding="utf-8") as quiet:
                book = _xlrd.open_workbook(
                    str(file_path),
                    formatting_info=False,
                    on_demand=True,
                    ignore_workbook_corruption=True,
                    logfile=quiet,
                )
                book.release_resources()
        except Exception as exc:  # noqa: BLE001
            if "encrypted" in str(exc).lower():
                return True
            logger.debug(f"[解析缓存] xlrd 检测 .xls 加密状态返回异常（非加密）：{exc!r}")

    try:
        file_size = file_path.stat().st_size
        read_limit = min(file_size, 8 * 1024 * 1024)
        with file_path.open("rb") as handle:
            raw = handle.read(read_limit)
    except OSError as exc:
        logger.debug(f"[解析缓存] 读取 OLE2 文件检测加密失败：{exc!r}")
        return False

    names, headers = _ole2_read_directory_and_streams(raw)
    if "EncryptedPackage" in names or "EncryptionInfo" in names or "EncryptedSummary" in names:
        return True

    if suffix in _LEGACY_DOC_SUFFIXES:
        wd = headers.get("WordDocument", b"")
        if len(wd) >= 12:
            w_ident = struct.unpack_from("<H", wd, 0)[0]
            flags = struct.unpack_from("<H", wd, 10)[0]
            if w_ident == 0xA5EC and bool(flags & 0x0100):
                return True

    if suffix in _LEGACY_PPT_SUFFIXES:
        cu = headers.get("Current User", b"")
        if len(cu) >= 16:
            header_token = struct.unpack_from("<I", cu, 12)[0]
            if header_token == 0xF3D1C4DF:
                return True

    return False


def mark_disk_denied(path: str | Path) -> None:
    """Propagate disk-cache denial onto a temp file converted/prepared from an encrypted source."""
    try:
        resolved = str(Path(path).resolve())
    except OSError as exc:
        logger.debug(f"[解析缓存] 规范化禁盘路径失败：{exc!r}")
        resolved = str(Path(path))
    with _disk_denied_lock:
        _disk_denied_paths.add(resolved)


def _is_office_disk_denied(path: Path) -> bool:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    with _disk_denied_lock:
        if resolved in _disk_denied_paths:
            return True
    return is_password_protected_office_file(path)


def _clear_office_cache_memos() -> int:
    with _disk_denied_lock:
        removed = len(_disk_denied_paths)
        _disk_denied_paths.clear()
    with _dist_version_lock:
        _dist_version_cache.clear()
    return removed


register_disk_policy(_OFFICE_SUFFIXES, _is_office_disk_denied)
register_memory_cache_clearer(_clear_office_cache_memos)


# ── Tier B converted files via SharedParseCache.get_or_build_file_copy ────────


def is_valid_zip_file(path: str | Path) -> bool:
    """Return True if ``path`` exists, is non-empty, and starts with a ZIP header."""
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size <= 0:
            return False
        with p.open("rb") as handle:
            return handle.read(4) == _ZIP_MAGIC
    except OSError as exc:
        logger.debug(f"[解析缓存] 校验 ZIP 文件头失败：{exc!r}")
        return False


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

    def _build(target: Path) -> dict[str, Any]:
        built_path, meta = builder()
        built_holder.append(built_path)
        if not disk_ok:
            mark_disk_denied(built_path)
            return meta
        if cacheable is not None and not cacheable(meta):
            return meta
        if built_path != target:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(built_path, target)
        return meta

    hit, raw_meta = target_cache.get_or_build_file_copy(
        namespace,
        src,
        ver,
        opts,
        dest,
        _build,
        ext=ext,
        validate=validator,
        cacheable=cacheable,
        allow_disk_cache=disk_ok,
    )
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
        cacheable=lambda m: not m.get("fallback_messages"),
        cache=cache,
    )


def get_or_build_word_prepared(
    source_path: str | Path,
    *,
    protect_front_matter: bool,
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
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
        validator=is_valid_zip_file,
        cache=cache,
    )


def get_or_build_xls_conversion(
    source_path: str | Path,
    *,
    allow_fallback: bool,
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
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
        validator=is_valid_zip_file,
        cacheable=lambda m: m.get("conversion_mode") != "compatibility_fallback",
        cache=cache,
    )


def get_or_build_ppt_conversion(
    source_path: str | Path,
    *,
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
    validator: Callable[[Path], bool],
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
        cacheable=lambda m: not m.get("fallback_messages"),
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
_ADAPTER_FACTS_DECODE = _schema_decoder(ADAPTER_FACTS_SCHEMA, require_list_key="units")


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
    )


def with_word_parse_facts(
    path: str | Path,
    *,
    protect_front_matter: bool = False,
    revision_mode: str = "skip",
    build_facts: Callable[[], dict[str, Any]],
    from_facts: Callable[[dict[str, Any]], T],
    uncached: Callable[[], T],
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
        cache: SharedParseCache | None = None,
    ) -> None:
        self._protect_front_matter = bool(protect_front_matter)
        self._revision_mode = str(revision_mode or "skip")
        self._cache = cache
        self._facts_by_path: dict[Path, dict[str, Any]] = {}
        self._templates_by_path: dict[Path, list[str]] = {}

    def prepare_file(
        self,
        path: str | Path,
        *,
        build_facts: Callable[[], dict[str, Any]],
    ) -> dict[str, Any] | None:
        if not parse_cache_enabled():
            return None
        file_path = Path(path)
        facts = get_or_build_word_parse_facts(
            file_path,
            protect_front_matter=self._protect_front_matter,
            revision_mode=self._revision_mode,
            builder=build_facts,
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


def get_or_build_excel_parse_facts(
    path: str | Path,
    *,
    builder: Callable[[], dict[str, Any]],
    allow_disk_cache: bool | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any]:
    """Return cached ``excel.parse_facts`` or build them once."""
    if not parse_cache_enabled():
        return builder()
    target_cache = cache if cache is not None else default_parse_cache()
    return target_cache.get_or_compute(
        NS_EXCEL_PARSE_FACTS,
        Path(path),
        excel_parse_parser_ver(),
        {},
        builder,
        decode=_EXCEL_FACTS_DECODE,
        allow_disk_cache=allow_disk_cache,
    )


def with_excel_parse_facts(
    path: str | Path,
    *,
    build_facts: Callable[[], dict[str, Any]],
    from_facts: Callable[[dict[str, Any]], T],
    uncached: Callable[[], T],
    cache: SharedParseCache | None = None,
) -> T:
    """Read a slice of ``excel.parse_facts`` when cache is on, else run ``uncached()``."""
    if not parse_cache_enabled():
        return uncached()
    facts = get_or_build_excel_parse_facts(path, builder=build_facts, cache=cache)
    return from_facts(facts)


class ExcelFactsView:
    """Lazy per-workbook view over ``excel.parse_facts`` with direct pass-through when off."""

    def __init__(
        self,
        path: str | Path,
        *,
        build_facts: Callable[[], dict[str, Any]],
        cache: SharedParseCache | None = None,
    ) -> None:
        self._path = Path(path)
        self._build_facts = build_facts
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
                self._path, builder=self._build_facts, cache=self._cache
            )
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
    cache: SharedParseCache | None = None,
) -> ExcelFactsView:
    """Create a lazy :class:`ExcelFactsView` for ``path``."""
    return ExcelFactsView(path, build_facts=build_facts, cache=cache)


# ── PPT & Generic Adapter parse_facts (Tier A) ────────────────────────────────


def filter_adapter_extract_options(options: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep only parse/extract-relevant adapter options (strip write-only keys)."""
    if not options:
        return {}
    return {
        str(k): v
        for k, v in options.items()
        if str(k) not in ADAPTER_WRITE_ONLY_OPTION_KEYS
    }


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
    )


def with_pptx_parse_facts(
    path: str | Path,
    *,
    build_facts: Callable[[], dict[str, Any]],
    from_facts: Callable[[dict[str, Any]], T],
    uncached: Callable[[], T],
    cache: SharedParseCache | None = None,
) -> T:
    """Read a slice of PPTX ``adapter.parse_facts`` when cache is on, else run ``uncached()``."""
    if not parse_cache_enabled():
        return uncached()
    facts = get_or_build_pptx_parse_facts(path, builder=build_facts, cache=cache)
    return from_facts(facts)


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
    if not parse_cache_enabled():
        return builder()
    target_cache = cache if cache is not None else default_parse_cache()
    opts = filter_adapter_extract_options(options)
    try:
        ver = adapter_parse_parser_ver(manifest_id, manifest_version, adapter_dir)
    except (OSError, TypeError, ValueError) as exc:
        logger.debug(f"[解析缓存] 构建适配器版本键失败（{manifest_id}）：{exc!r}")
        return builder()
    result = target_cache.get_or_compute(
        NS_ADAPTER_PARSE_FACTS,
        Path(path),
        ver,
        opts,
        lambda: {"schema": ADAPTER_FACTS_SCHEMA, "units": builder()},
        decode=_ADAPTER_FACTS_DECODE,
        allow_disk_cache=allow_disk_cache,
    )
    return list(result["units"])


class _CachedAdapterHost:
    """Thin AdapterHost proxy caching ``extract()`` under ``adapter.parse_facts`` (Tier A).

    - Skips ``pptx`` (already cached in ``core/pptx_text.py`` with ``slide_titles``).
    - Skips post-write readback calls (``_read_back=True``).
    - Skips synthetic/in-memory test hosts without an ``adapter.py`` file on disk.
    - Respects ``TRANSLATOR_PARSE_CACHE=0`` and password-protected files.
    """

    def __init__(self, host: Any) -> None:
        self._host = host
        self.manifest = host.manifest

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)

    def scan(self, path: Path, options: Mapping[str, Any] | None = None) -> Any:
        return self._host.scan(path, options)

    def extract(self, path: Path, options: Mapping[str, Any] | None = None) -> list[TextUnit]:
        if options and options.get("_read_back"):
            return self._host.extract(path, options)
        manifest = self._host.manifest
        if getattr(manifest, "id", "") == "pptx":
            return self._host.extract(path, options)
        if not getattr(manifest, "cacheable", True):
            return self._host.extract(path, options)
        directory = getattr(self._host, "directory", None)
        adapter_py = Path(directory) / "adapter.py" if directory is not None else None
        if adapter_py is None or not adapter_py.is_file():
            return self._host.extract(path, options)
        if not Path(path).is_file():
            return self._host.extract(path, options)
        raw_units = get_or_build_adapter_extract_facts(
            path,
            manifest_id=str(manifest.id),
            manifest_version=str(manifest.version),
            adapter_dir=adapter_py.parent,
            options=options,
            builder=lambda: [unit.to_dict() for unit in self._host.extract(path, options)],
        )
        return [TextUnit.from_dict(item) for item in raw_units]

    def write(
        self,
        path: Path,
        units: Any,
        mode: str,
        out_path: Path,
        options: Mapping[str, Any],
    ) -> Any:
        return self._host.write(path, units, mode, out_path, options)


def wrap_adapter_host(host: Any) -> Any:
    """Wrap ``host`` with ``adapter.parse_facts`` caching when enabled; return ``host`` when off."""
    return _CachedAdapterHost(host) if parse_cache_enabled() else host


__all__ = [
    "ADAPTER_FACTS_SCHEMA",
    "ADAPTER_PARSE_VER",
    "ADAPTER_WRITE_ONLY_OPTION_KEYS",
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
