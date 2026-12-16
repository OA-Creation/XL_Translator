"""Office (Word / Excel / PPT) and format-adapter parse cache helpers.

Built on :mod:`core.parse_cache` (PR 4 of item 184). Covers the seven Office
and adapter namespaces defined in the shared parse cache design:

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
- Password-protected Office files (encrypted OOXML, BIFF8 ``FILEPASS`` ``.xls``,
  MS-DOC FIB ``fEncrypted`` ``.doc``, MS-PPT encrypted ``.ppt``/``.pps``, or
  ZIP-encrypted packages) force ``allow_disk_cache=False`` and write 0 bytes to L2.
- Tier B blobs returned by :meth:`SharedParseCache.get_blob_path` are always
  copied immediately into a fresh caller-owned temp file; paths inside the cache
  are never returned or retained for later use.
- ``TRANSLATOR_PARSE_CACHE=0`` completely bypasses all caching.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import os
import platform
import plistlib
import shutil
import struct
import threading
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from app_meta import APP_VERSION

from core.parse_cache import (
    SharedParseCache,
    SingleFlightCancelled,
    default_parse_cache,
    parse_cache_enabled,
)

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
# hash goes into ``parser_ver`` (with ``APP_VERSION`` as the backstop for packaged
# builds, where the ``.py`` files may not exist on disk), so changing extraction
# code never reuses facts or prepared files written by older code.
# tests/test_office_parse_cache.py checks every listed file exists.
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
# Adapter SDK shared by bundled adapters and extensions (encoding detection etc.).
ADAPTER_SDK_DIR = "translator_adapter"
_ADAPTER_DIR_SKIP = frozenset({"__pycache__", "samples", ".git"})

_dist_version_lock = threading.Lock()
_dist_version_cache: dict[str, str] = {}


# ── Library & external tool fingerprinting (no paths in keys) ─────────────────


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


def _hash_files(digest: Any, files: list[tuple[str, Path]], cache: SharedParseCache | None) -> None:
    target = cache if cache is not None else default_parse_cache()
    for label, file_path in files:
        try:
            file_sha = target.hash_file(file_path) if file_path.is_file() else "missing"
        except OSError as exc:
            logger.debug(f"[解析缓存] 读取解析代码哈希失败：{exc!r}")
            file_sha = "error"
        digest.update(f"{label}={file_sha}\n".encode())


def _code_fingerprint(rel_paths: tuple[str, ...], cache: SharedParseCache | None = None) -> str:
    """``app=<version>|code=<hash>`` over the given repo-relative source files."""
    digest = hashlib.sha256()
    _hash_files(digest, [(rel, _REPO_ROOT / rel) for rel in rel_paths], cache)
    return f"app={APP_VERSION}|code={digest.hexdigest()[:16]}"


def _dir_files(directory: Path) -> list[tuple[str, Path]]:
    if not directory.is_dir():
        return [(directory.name, directory)]
    files: list[tuple[str, Path]] = []
    for item in sorted(directory.rglob("*")):
        rel = item.relative_to(directory)
        if any(part in _ADAPTER_DIR_SKIP for part in rel.parts) or not item.is_file():
            continue
        files.append((rel.as_posix(), item))
    return files


def _binary_stat_fingerprint(path: Path | None) -> str:
    """Return a path-free ``size:mtime_ns`` fingerprint for an executable."""
    if path is None:
        return "none"
    try:
        resolved = Path(path).resolve()
        st = resolved.stat()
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


def _soffice_fingerprint() -> str:
    try:
        from core.word_converter import _find_soffice

        soffice = _find_soffice()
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
    return (
        f"{WORD_CONV_VER}|{_code_fingerprint(WORD_CONV_CODE)}|sys={system}|word={word_fp}"
        f"|lo={_soffice_fingerprint()}|tu={tu_fp}"
    )


def word_prepared_parser_ver() -> str:
    return f"{WORD_PREP_VER}|{_code_fingerprint(WORD_PREP_CODE)}|docx={_dist_version('python-docx')}"


def word_parse_parser_ver() -> str:
    return (
        f"{WORD_PARSE_VER}|{_code_fingerprint(WORD_PARSE_CODE)}"
        f"|docx={_dist_version('python-docx')}|lxml={_dist_version('lxml')}"
    )


def xls_converter_parser_ver() -> str:
    system = platform.system()
    if system == "Darwin":
        excel_fp = _macos_bundle_version(Path("/Applications/Microsoft Excel.app"))
    elif system == "Windows":
        excel_fp = f"win-com:{_dist_version('xlwings')}"
    else:
        excel_fp = "none"
    return (
        f"{XLS_CONV_VER}|{_code_fingerprint(XLS_CONV_CODE)}|sys={system}|excel={excel_fp}"
        f"|lo={_soffice_fingerprint()}"
        f"|xlrd={_dist_version('xlrd')}|openpyxl={_dist_version('openpyxl')}"
    )


def excel_parse_parser_ver() -> str:
    return (
        f"{EXCEL_PARSE_VER}|{_code_fingerprint(EXCEL_PARSE_CODE)}|openpyxl={_dist_version('openpyxl')}"
        f"|xlrd={_dist_version('xlrd')}|lxml={_dist_version('lxml')}"
    )


def ppt_converter_parser_ver() -> str:
    system = platform.system()
    if system == "Darwin":
        ppt_fp = _macos_bundle_version(Path("/Applications/Microsoft PowerPoint.app"))
    elif system == "Windows":
        ppt_fp = f"win-com:{_dist_version('pywin32')}"
    else:
        ppt_fp = "none"
    return (
        f"{PPT_CONV_VER}|{_code_fingerprint(PPT_CONV_CODE)}|sys={system}|ppt={ppt_fp}"
        f"|lo={_soffice_fingerprint()}"
    )


def pptx_parse_parser_ver(cache: SharedParseCache | None = None) -> str:
    return (
        f"{ADAPTER_PARSE_VER}|id=pptx|{_code_fingerprint(PPTX_PARSE_CODE, cache)}"
        f"|lxml={_dist_version('lxml')}"
    )


def adapter_parse_parser_ver(
    manifest_id: str,
    manifest_version: str,
    adapter_dir: Path,
    cache: SharedParseCache | None = None,
) -> str:
    """Key over every file in the adapter folder plus the shared adapter SDK."""
    digest = hashlib.sha256()
    _hash_files(digest, _dir_files(Path(adapter_dir)), cache)
    sdk_digest = hashlib.sha256()
    _hash_files(sdk_digest, _dir_files(_REPO_ROOT / ADAPTER_SDK_DIR), cache)
    return (
        f"{ADAPTER_PARSE_VER}|id={manifest_id}|ver={manifest_version}|app={APP_VERSION}"
        f"|code={digest.hexdigest()[:16]}|sdk={sdk_digest.hexdigest()[:16]}"
    )


# ── Password-protected Office file detection (L2 privacy redline) ─────────────


_ENDOFCHAIN = 0xFFFFFFFE
_FREESECT = 0xFFFFFFFF
_NOSTREAM = 0xFFFFFFFF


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

        def _sector_offset(sid: int) -> int:
            return (sid + 1) * sector_size

        def _read_sector(sid: int) -> bytes:
            off = _sector_offset(sid)
            if off < 0 or off + sector_size > len(data):
                return b""
            return data[off : off + sector_size]

        # Collect FAT sector IDs from header DIFAT (109 entries) + extra DIFAT chain.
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
    """Return True if an Office file appears to be password-protected / encrypted.

    Covers:
    - Modern OOXML (``.docx``/``.xlsx``/``.pptx``/``.pptm``/``.ppsx``/``.potx``)
      wrapped in an OLE2 ``EncryptedPackage`` container or ZIP-level encryption.
    - Legacy ``.xls`` with BIFF8 ``FILEPASS`` record or OLE2 ``EncryptedPackage``.
    - Legacy ``.doc`` with MS-DOC FIB ``fEncrypted`` bit (0x0100) or ``EncryptedPackage``.
    - Legacy ``.ppt`` / ``.pps`` with encrypted ``Current User`` header token
      (``0xF3D1C4DF``) or ``EncryptedPackage`` / ``EncryptedSummary`` streams.
    """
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
        # Password-protected OOXML is stored in an OLE2 container (EncryptedPackage).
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

    if suffix in _LEGACY_XLS_SUFFIXES:
        try:
            import xlrd

            with open(os.devnull, "w", encoding="utf-8") as quiet:
                book = xlrd.open_workbook(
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

    # Inspect OLE2 container directory and stream headers (cap read at 8 MiB for safety).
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


# ── Safe Tier B blob copy & SingleFlight helpers ──────────────────────────────


def disk_cache_allowed(path: str | Path) -> bool:
    """``allow_disk_cache`` for a source file; skips the encryption probe when the cache is off."""
    if not parse_cache_enabled():
        return True
    return not is_password_protected_office_file(path)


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


def copy_cached_blob(
    cache: SharedParseCache,
    cache_key: str,
    dest_path: Path,
    *,
    allow_disk_cache: bool = True,
) -> Path | None:
    """Immediately copy a Tier B blob to ``dest_path``; never returns the cache path."""
    blob_path = cache.get_blob_path(cache_key, allow_disk_cache=allow_disk_cache)
    if blob_path is None:
        return None
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(blob_path, dest_path)
        return dest_path
    except OSError as exc:
        logger.debug(f"[解析缓存] 复制 Tier B 缓存文件失败，回退为未命中：{exc!r}")
        try:
            dest_path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            logger.debug(f"[解析缓存] 清理半截目标副本失败：{unlink_exc!r}")
        return None


def get_or_build_converted_file(
    source_path: str | Path,
    *,
    namespace: str,
    meta_namespace: str,
    ext: str,
    parser_ver: str,
    opts: Mapping[str, Any],
    dest_factory: Callable[[], Path],
    builder: Callable[[], tuple[Path, dict[str, Any]]],
    validator: Callable[[Path], bool] | None = None,
    cacheable: Callable[[Mapping[str, Any]], bool] | None = None,
    allow_disk_cache: bool | None = None,
    src_sha256: str | None = None,
    cache: SharedParseCache | None = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Lookup or build a Tier B converted Office file + Tier A metadata JSON.

    Returns ``(output_path, meta_dict, from_cache)``.
    - Never returns a path inside ``cache/parse-v1/``.
    - Writes 0 bytes to L2 when ``allow_disk_cache`` is False or the source is
      password-protected.
    - ``cacheable(meta)`` False (a degraded fallback conversion) returns the
      result without storing it, and an old stored entry it rejects is ignored,
      so the next run retries the better path and repeats its warnings.
    - Deduplicates concurrent builds via ``SingleFlight`` while giving every
      caller its own independent working copy.
    """
    if not parse_cache_enabled():
        built_path, meta = builder()
        return built_path, meta, False

    src = Path(source_path)
    disk_ok = (
        (not is_password_protected_office_file(src))
        if allow_disk_cache is None
        else bool(allow_disk_cache)
    )
    if not disk_ok:
        built_path, meta = builder()
        return built_path, meta, False

    target_cache = cache if cache is not None else default_parse_cache()
    try:
        digest = src_sha256 or target_cache.hash_file(src)
    except OSError as exc:
        logger.debug(f"[解析缓存] 计算源文件哈希失败，跳过缓存：{exc!r}")
        built_path, meta = builder()
        return built_path, meta, False

    blob_key = target_cache.make_key(namespace, digest, parser_ver, opts)
    meta_key = target_cache.make_key(meta_namespace, digest, parser_ver, opts)

    def _try_hit() -> tuple[Path, dict[str, Any]] | None:
        meta = target_cache.get_json(meta_key, allow_disk_cache=True)
        if not isinstance(meta, dict):
            return None
        if cacheable is not None and not cacheable(meta):
            return None
        dest = dest_factory()
        copied = copy_cached_blob(target_cache, blob_key, dest, allow_disk_cache=True)
        if copied is None:
            return None
        if validator is not None and not validator(copied):
            try:
                copied.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"[解析缓存] 删除无效缓存副本失败：{exc!r}")
            target_cache.disk.invalidate_corrupt(blob_key, f"{namespace}_validation_failed")
            target_cache.memory.delete(meta_key)
            target_cache.disk.delete(meta_key)
            return None
        return copied, meta

    hit = _try_hit()
    if hit is not None:
        return hit[0], hit[1], True

    def _flight_build() -> tuple[int, Path, dict[str, Any], bool]:
        inner = _try_hit()
        if inner is not None:
            return threading.get_ident(), inner[0], inner[1], True
        built_path, meta = builder()
        if cacheable is not None and not cacheable(meta):
            logger.debug(f"[解析缓存] {namespace} 是降级转换结果，不写入缓存")
        elif validator is None or validator(built_path):
            stored = target_cache.put_blob_file(
                blob_key,
                built_path,
                namespace=namespace,
                ext=ext,
                allow_disk_cache=True,
            )
            if stored is not None:
                target_cache.put_json(
                    meta_key,
                    meta,
                    namespace=meta_namespace,
                    allow_disk_cache=True,
                )
        return threading.get_ident(), built_path, meta, False

    try:
        owner_tid, built_path, meta, inner_hit = target_cache.singleflight.do(
            f"office_blob:{blob_key}",
            _flight_build,
        )
    except SingleFlightCancelled:
        built_path, meta = builder()
        return built_path, meta, False

    if threading.get_ident() == owner_tid:
        return built_path, meta, inner_hit

    # Waiter thread must get its own independent working copy from L2.
    waiter_hit = _try_hit()
    if waiter_hit is not None:
        return waiter_hit[0], waiter_hit[1], True
    built_path, meta = builder()
    return built_path, meta, False


def invalidate_converted_file(
    source_path: str | Path,
    *,
    namespace: str,
    meta_namespace: str,
    parser_ver: str,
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
    blob_key = target_cache.make_key(namespace, digest, parser_ver, opts)
    meta_key = target_cache.make_key(meta_namespace, digest, parser_ver, opts)
    target_cache.disk.delete(blob_key)
    target_cache.memory.delete(meta_key)
    target_cache.disk.delete(meta_key)


# ── Word parse_facts (Tier A) ─────────────────────────────────────────────────


def _word_facts_key(
    path: Path,
    *,
    protect_front_matter: bool,
    revision_mode: str,
    cache: SharedParseCache,
) -> str:
    opts = {
        "protect_front_matter": bool(protect_front_matter),
        "revision_mode": str(revision_mode or "skip"),
    }
    key, _sha = cache.make_file_key(
        NS_WORD_PARSE_FACTS,
        path,
        word_parse_parser_ver(),
        opts,
    )
    return key


def lookup_word_parse_facts(
    path: str | Path,
    *,
    protect_front_matter: bool = False,
    revision_mode: str = "skip",
    allow_disk_cache: bool | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any] | None:
    """Lookup cached ``word.parse_facts`` without building on miss."""
    if not parse_cache_enabled():
        return None
    file_path = Path(path)
    disk_ok = (
        (not is_password_protected_office_file(file_path))
        if allow_disk_cache is None
        else bool(allow_disk_cache)
    )
    target_cache = cache if cache is not None else default_parse_cache()
    try:
        key = _word_facts_key(
            file_path,
            protect_front_matter=protect_front_matter,
            revision_mode=revision_mode,
            cache=target_cache,
        )
    except OSError as exc:
        logger.debug(f"[解析缓存] 查询 word.parse_facts 计算哈希失败：{exc!r}")
        return None
    cached = target_cache.get_json(key, allow_disk_cache=disk_ok)
    if isinstance(cached, dict) and cached.get("schema") == WORD_FACTS_SCHEMA:
        return cached
    return None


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
    file_path = Path(path)
    disk_ok = (
        (not is_password_protected_office_file(file_path))
        if allow_disk_cache is None
        else bool(allow_disk_cache)
    )
    target_cache = cache if cache is not None else default_parse_cache()
    try:
        key = _word_facts_key(
            file_path,
            protect_front_matter=protect_front_matter,
            revision_mode=revision_mode,
            cache=target_cache,
        )
    except OSError as exc:
        logger.debug(f"[解析缓存] 构建 word.parse_facts 计算哈希失败：{exc!r}")
        return builder()
    try:
        result = target_cache.get_or_build_json(
            key,
            builder,
            namespace=NS_WORD_PARSE_FACTS,
            allow_disk_cache=disk_ok,
        )
    except SingleFlightCancelled:
        return builder()
    if isinstance(result, dict) and result.get("schema") == WORD_FACTS_SCHEMA:
        return result
    return builder()


# ── Excel parse_facts (Tier A) ────────────────────────────────────────────────


def _excel_facts_key(path: Path, *, cache: SharedParseCache) -> str:
    key, _sha = cache.make_file_key(
        NS_EXCEL_PARSE_FACTS,
        path,
        excel_parse_parser_ver(),
        {},
    )
    return key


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
    file_path = Path(path)
    disk_ok = (
        (not is_password_protected_office_file(file_path))
        if allow_disk_cache is None
        else bool(allow_disk_cache)
    )
    target_cache = cache if cache is not None else default_parse_cache()
    try:
        key = _excel_facts_key(file_path, cache=target_cache)
    except OSError as exc:
        logger.debug(f"[解析缓存] 构建 excel.parse_facts 计算哈希失败：{exc!r}")
        return builder()
    try:
        result = target_cache.get_or_build_json(
            key,
            builder,
            namespace=NS_EXCEL_PARSE_FACTS,
            allow_disk_cache=disk_ok,
        )
    except SingleFlightCancelled:
        return builder()
    if isinstance(result, dict) and result.get("schema") == EXCEL_FACTS_SCHEMA:
        return result
    return builder()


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
    if not parse_cache_enabled():
        return None
    file_path = Path(path)
    disk_ok = (
        (not is_password_protected_office_file(file_path))
        if allow_disk_cache is None
        else bool(allow_disk_cache)
    )
    target_cache = cache if cache is not None else default_parse_cache()
    try:
        key, _sha = target_cache.make_file_key(
            NS_ADAPTER_PARSE_FACTS,
            file_path,
            pptx_parse_parser_ver(target_cache),
            {},
        )
    except OSError as exc:
        logger.debug(f"[解析缓存] 查询 PPT parse_facts 计算哈希失败：{exc!r}")
        return None
    cached = target_cache.get_json(key, allow_disk_cache=disk_ok)
    if isinstance(cached, dict) and cached.get("schema") == PPTX_FACTS_SCHEMA:
        return cached
    return None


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
    file_path = Path(path)
    disk_ok = (
        (not is_password_protected_office_file(file_path))
        if allow_disk_cache is None
        else bool(allow_disk_cache)
    )
    target_cache = cache if cache is not None else default_parse_cache()
    try:
        key, _sha = target_cache.make_file_key(
            NS_ADAPTER_PARSE_FACTS,
            file_path,
            pptx_parse_parser_ver(target_cache),
            {},
        )
    except OSError as exc:
        logger.debug(f"[解析缓存] 构建 PPT parse_facts 计算哈希失败：{exc!r}")
        return builder()
    try:
        result = target_cache.get_or_build_json(
            key,
            builder,
            namespace=NS_ADAPTER_PARSE_FACTS,
            allow_disk_cache=disk_ok,
        )
    except SingleFlightCancelled:
        return builder()
    if isinstance(result, dict) and result.get("schema") == PPTX_FACTS_SCHEMA:
        return result
    return builder()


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
    file_path = Path(path)
    disk_ok = (
        (not is_password_protected_office_file(file_path))
        if allow_disk_cache is None
        else bool(allow_disk_cache)
    )
    target_cache = cache if cache is not None else default_parse_cache()
    opts = filter_adapter_extract_options(options)
    try:
        parser_ver = adapter_parse_parser_ver(
            manifest_id, manifest_version, adapter_dir, target_cache
        )
        key, _sha = target_cache.make_file_key(
            NS_ADAPTER_PARSE_FACTS,
            file_path,
            parser_ver,
            opts,
        )
    except (OSError, TypeError, ValueError) as exc:
        logger.debug(f"[解析缓存] 构建适配器缓存键失败（{manifest_id}）：{exc!r}")
        return builder()

    def _wrapped() -> dict[str, Any]:
        return {"schema": ADAPTER_FACTS_SCHEMA, "units": builder()}

    try:
        result = target_cache.get_or_build_json(
            key,
            _wrapped,
            namespace=NS_ADAPTER_PARSE_FACTS,
            allow_disk_cache=disk_ok,
        )
    except SingleFlightCancelled:
        return builder()
    if (
        isinstance(result, dict)
        and result.get("schema") == ADAPTER_FACTS_SCHEMA
        and isinstance(result.get("units"), list)
    ):
        return result["units"]
    return builder()


__all__ = [
    "ADAPTER_FACTS_SCHEMA",
    "ADAPTER_PARSE_VER",
    "ADAPTER_WRITE_ONLY_OPTION_KEYS",
    "EXCEL_FACTS_SCHEMA",
    "EXCEL_PARSE_VER",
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
    "XLS_CONV_VER",
    "adapter_parse_parser_ver",
    "copy_cached_blob",
    "excel_parse_parser_ver",
    "filter_adapter_extract_options",
    "get_or_build_adapter_extract_facts",
    "get_or_build_converted_file",
    "get_or_build_excel_parse_facts",
    "get_or_build_pptx_parse_facts",
    "get_or_build_word_parse_facts",
    "invalidate_converted_file",
    "disk_cache_allowed",
    "is_password_protected_office_file",
    "is_valid_zip_file",
    "lookup_pptx_parse_facts",
    "lookup_word_parse_facts",
    "ppt_converter_parser_ver",
    "pptx_parse_parser_ver",
    "word_converter_parser_ver",
    "word_parse_parser_ver",
    "word_prepared_parser_ver",
    "xls_converter_parser_ver",
]
