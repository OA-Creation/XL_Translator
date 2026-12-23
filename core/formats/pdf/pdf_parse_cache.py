"""PDF-specific parse cache helpers built on :mod:`core.parse_cache`.

Covers the four PDF namespaces defined in item 184 (PR 3):
- ``pdf.doc_kinds`` (Tier A): per-page ``PageKind`` + page dimensions shared across
  ``count_page_kinds``, ``pdf_component_need``, and ``classify_document``.
- ``pdf.page_extract`` (Tier A): single-page ``core.pdf_vector.extract.run()``
  structured text-layer + OCR output shared across in-place replacement and
  pre-image text listing / route fallback.
- ``pdf.word_docx`` (Tier B): post-processed ``.docx`` output from
  ``convert_pdf_to_docx()``.
- ``pdf.page_png`` (Tier B): raw rendered source page PNGs (e.g. 300 DPI).

Privacy & safety guarantees:
- Content SHA-256 keys only: source paths and filenames are never stored in cache
  keys, ``parser_ver``, options, or L2 payloads.
- Encrypted PDFs (both password-locked and owner-password / permissions-encrypted
  documents) are denied L2 disk caching via ``register_disk_policy`` (0 bytes to
  L2); any L1 memory entries only live inside :func:`core.parse_cache.task_scope`.
- Tier B blobs are copied atomically into the caller's destination via
  :meth:`SharedParseCache.get_or_build_file_copy`.
- Enabled by default; ``TRANSLATOR_PARSE_CACHE=0`` forces off and bypasses the cache via the unified
  :mod:`core.parse_cache` entry points.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import importlib.metadata
import math
import os
import re
import shutil
import sys
import threading
import zipfile
import zlib
from collections import OrderedDict
from collections.abc import Callable, Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

from loguru import logger
from PIL import Image, UnidentifiedImageError

from core.formats.pdf import ocr_component_install, pdf_component, ppocr_component, ppocr_component_install
from core.internal_switches import (
    PDF_INPLACE_TOC_ENTRIES,
    PDF_SCAN_HIDDEN_TEXT,
    PDF_SCAN_MIXED_PAGE,
    is_enabled,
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
from core.formats.pdf.pdf_routes_types import PageKind
from core.formats.pdf.pdf_word_formulas import read_pictured_regions, write_pictured_regions

pdfium: Any
pdfium_c: Any
try:
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c
except ImportError as exc:
    logger.debug(f"[PDF解析缓存] pypdfium2 不可用：{exc!r}")
    pdfium = None
    pdfium_c = None

# ── Namespaces & parser versions ──────────────────────────────────────────────

NS_PDF_DOC_KINDS = "pdf.doc_kinds"
NS_PDF_PAGE_EXTRACT = "pdf.page_extract"
NS_PDF_WORD_DOCX = "pdf.word_docx"
NS_PDF_PAGE_PNG = "pdf.page_png"

PDF_CLASSIFY_VER = "pdf-classify-v1"
PDF_EXTRACT_VER = "pdf-extract-v1"
PDF_WORD_VER = "pdf-word-v1"
PDF_RENDER_VER = "pdf-render-v1"

_DOC_KINDS_SCHEMA = 1
_PAGE_EXTRACT_SCHEMA = 1

# Code whose output the doc_kinds / page_extract / word_docx entries hold. Its digest
# goes into parser_ver next to APP_VERSION, so neither an upgrade nor a code change
# in a source checkout reuses stale entries.
# Relative to core/formats/pdf/ (this module's directory).
_PDF_CODE_GLOBS = (
    "pdf_*.py",
    "pdf2docx_*.py",
    "pdf_vector/*.py",
    "ppocr_engine.py",
    "ppocr_component.py",
    "ocr_engine.py",
    "wrapped_lines.py",
)
# Shared core/ modules outside core/formats/pdf/ that directly affect PDF parsing results.
_PDF_CORE_CODE_GLOBS = ("math_words.py",)

_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_PDFIUM_HEADER_PEEK_BYTES = 4096
_PDFIUM_TRAILER_PEEK_BYTES = 4096
# pypdfium2 embeds a fresh wall-clock /CreationDate and random trailer /ID every time
# _extract_pdf_pages saves a page-range slice. Normalizing only these PDFium-generated
# metadata fields keeps segment hashes content-addressed and deterministic across runs.
_PDFIUM_CREATION_DATE_RE = re.compile(
    rb"/CreationDate\(D:\d{14}(?:[+-]\d{2}'\d{2}'|Z)?\)"
    rb"(?=/Creator\(PDFium\)/Producer\(PDFium\))"
)
_PDFIUM_TRAILER_ID_RE = re.compile(
    rb"/ID\s*\[\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\]"
)

# ── Process-local encryption memo ─────────────────────────────────────────────

_ENCRYPTED_SHA_MAX = 1024
_TRAINEDDATA_HASH_MAX = 128
_state_lock = threading.Lock()
_encrypted_by_sha: OrderedDict[str, bool] = OrderedDict()
_traineddata_hash_by_stat: OrderedDict[tuple[str, int, int, int], str] = OrderedDict()


def _remember_encrypted_sha(src_sha256: str, encrypted: bool) -> None:
    if not src_sha256:
        return
    with _state_lock:
        _encrypted_by_sha[src_sha256] = bool(encrypted)
        _encrypted_by_sha.move_to_end(src_sha256)
        while len(_encrypted_by_sha) > _ENCRYPTED_SHA_MAX:
            _encrypted_by_sha.popitem(last=False)


def _lookup_encrypted_sha(src_sha256: str) -> bool | None:
    if not src_sha256:
        return None
    with _state_lock:
        val = _encrypted_by_sha.get(src_sha256)
        if val is not None:
            _encrypted_by_sha.move_to_end(src_sha256)
        return val


def _clear_encrypted_memo() -> int:
    with _state_lock:
        removed = len(_encrypted_by_sha)
        _encrypted_by_sha.clear()
        return removed


def _clear_traineddata_memo() -> int:
    with _state_lock:
        removed = len(_traineddata_hash_by_stat)
        _traineddata_hash_by_stat.clear()
        return removed


def clear_pdf_parse_cache_state() -> None:
    """Reset process-local PDF encryption memo, traineddata hash memo, and code-fingerprint cache (for tests)."""
    _clear_encrypted_memo()
    _clear_traineddata_memo()
    pdf_code_fingerprint.cache_clear()


# ── Encryption detection & disk-policy registration ───────────────────────────


def _probe_fitz_doc_encrypted(doc: Any) -> bool | None:
    """Return True/False when PyMuPDF conclusively reports encryption state, else None."""
    if doc is None:
        return None
    try:
        if bool(getattr(doc, "is_encrypted", False)):
            return True
        if bool(getattr(doc, "needs_pass", False)):
            return True
        metadata = getattr(doc, "metadata", None)
        if isinstance(metadata, dict) and bool(metadata.get("encryption")):
            return True
        xref_get_key = getattr(doc, "xref_get_key", None)
        if callable(xref_get_key):
            entry = xref_get_key(-1, "Encrypt")
            if isinstance(entry, tuple) and entry:
                kind = str(entry[0] or "").strip().lower()
                if kind not in {"", "null", "none"}:
                    return True
    except Exception as exc:  # noqa: BLE001 - treat detection errors defensively
        logger.debug(f"[PDF解析缓存] 检测 PyMuPDF 加密标记失败：{exc!r}")
        return None
    return False


def is_fitz_doc_encrypted(doc: Any) -> bool:
    """Return True if a PyMuPDF document is encrypted (including empty user password)."""
    return bool(_probe_fitz_doc_encrypted(doc))


def _probe_pdfium_doc_encrypted(doc: Any) -> bool | None:
    """Return True/False when pdfium conclusively reports encryption state, else None."""
    if doc is None or pdfium_c is None:
        return None
    raw = getattr(doc, "raw", None)
    if raw is None:
        return None
    try:
        rev = int(pdfium_c.FPDF_GetSecurityHandlerRevision(raw))
        return rev >= 0
    except Exception as exc:  # noqa: BLE001 - mock or unsupported pdfium doc
        logger.debug(f"[PDF解析缓存] 检测 pdfium 加密标记失败：{exc!r}")
        return None


def is_pdfium_doc_encrypted(doc: Any) -> bool:
    """Return True if a pypdfium2 PdfDocument carries a PDF security handler."""
    return bool(_probe_pdfium_doc_encrypted(doc))


def _probe_pdf_file_encrypted(path: Path) -> bool | None:
    """Inspect a PDF file on disk for encryption without leaking any content.

    Returns ``True`` when encrypted, ``False`` when conclusively unencrypted, or
    ``None`` when every engine failed or was unavailable (callers must fail-closed).
    """
    if pdfium is not None and pdfium_c is not None:
        try:
            doc = pdfium.PdfDocument(str(path))
            try:
                if getattr(doc, "raw", None) is not None:
                    probed = _probe_pdfium_doc_encrypted(doc)
                    if probed is not None:
                        return probed
                logger.debug("[PDF解析缓存] pdfium 无法确认加密状态，尝试回退")
            finally:
                doc.close()
        except Exception as exc:  # noqa: BLE001 - password error means encrypted
            msg = str(exc).lower()
            if "password" in msg or "encrypt" in msg:
                return True
            logger.debug(f"[PDF解析缓存] 通过 pdfium 检测加密状态失败，尝试回退：{exc!r}")

    try:
        if pdf_component.is_available(refresh=False):
            fitz = pdf_component.require_fitz()
            with fitz.open(path) as fz_doc:
                probed = _probe_fitz_doc_encrypted(fz_doc)
                if probed is not None:
                    return probed
            logger.debug("[PDF解析缓存] PyMuPDF 无法确认加密状态，按禁盘处理")
    except Exception as exc:  # noqa: BLE001 - unreadable file handled by caller
        msg = str(exc).lower()
        if "password" in msg or "encrypt" in msg:
            return True
        logger.debug(f"[PDF解析缓存] 通过 PyMuPDF 检测加密状态失败：{exc!r}")

    logger.debug("[PDF解析缓存] 所有引擎均无法确认 PDF 加密状态，按禁盘处理（fail-closed）")
    return None


def is_pdf_encrypted(
    path: str | Path,
    *,
    src_sha256: str | None = None,
    cache: SharedParseCache | None = None,
) -> bool:
    """Return True if ``path`` is an encrypted PDF (memoized in-process by content hash)."""
    file_path = Path(path)
    if file_path.suffix.lower() != ".pdf" or not file_path.is_file():
        return False
    digest = src_sha256
    if not digest:
        try:
            target = cache if cache is not None else default_parse_cache()
            digest = target.hash_file(file_path)
        except OSError as exc:
            logger.debug(f"[PDF解析缓存] 计算文件哈希用于加密检测失败：{exc!r}")
            digest = ""
    if digest:
        memo = _lookup_encrypted_sha(digest)
        if memo is not None:
            return memo
    probed = _probe_pdf_file_encrypted(file_path)
    if probed is None:
        return True
    if digest:
        _remember_encrypted_sha(digest, probed)
    return probed


def _deny_encrypted_pdf(path: Path) -> bool:
    return is_pdf_encrypted(path)


register_disk_policy((".pdf",), _deny_encrypted_pdf)
register_memory_cache_clearer(_clear_encrypted_memo)
register_memory_cache_clearer(_clear_traineddata_memo)


# ── Version / tool fingerprints (never include paths or filenames) ────────────


@functools.lru_cache(maxsize=1)
def pdf_code_fingerprint() -> str:
    """16-hex content digest of PDF parsing source files on disk."""
    pdf_dir = Path(__file__).resolve().parent
    seen: set[Path] = set()
    files: list[Path] = []
    for pattern in _PDF_CODE_GLOBS:
        for path in sorted(pdf_dir.glob(pattern)):
            if path not in seen:
                seen.add(path)
                files.append(path)
    core_dir = pdf_dir.parents[1] if pdf_dir.name == "pdf" and pdf_dir.parent.name == "formats" else pdf_dir
    for pattern in _PDF_CORE_CODE_GLOBS:
        for path in sorted(core_dir.glob(pattern)):
            if path not in seen:
                seen.add(path)
                files.append(path)
    return code_fingerprint(files)


def pymupdf_version() -> str:
    """Return the active PyMuPDF version string without exposing any path."""
    try:
        ver = str(pdf_component.component_state(refresh=False).version or "").strip()
        if ver:
            return ver
    except Exception as exc:  # noqa: BLE001 - best-effort version lookup
        logger.debug(f"[PDF解析缓存] 读取 PyMuPDF 组件版本失败：{exc!r}")
    try:
        for mod_name in ("pymupdf", "fitz"):
            mod = sys.modules.get(mod_name)
            if mod is not None:
                ver = str(getattr(mod, "VersionBind", "") or getattr(mod, "__version__", "") or "").strip()
                if ver:
                    return ver
    except Exception as exc:  # noqa: BLE001 - best-effort fallback
        logger.debug(f"[PDF解析缓存] 从已加载模块读取 PyMuPDF 版本失败：{exc!r}")
    return "unknown"


def pdfium_version() -> str:
    """Return the bundled pypdfium2 + libpdfium version string."""
    if pdfium is not None:
        try:
            pkg = str(getattr(pdfium, "V_PYPDFIUM2", "") or "").strip()
            lib = str(getattr(pdfium, "V_LIBPDFIUM", "") or "").strip()
            if pkg and lib:
                return f"{pkg}+{lib}"
            if pkg:
                return pkg
        except Exception as exc:  # noqa: BLE001 - fallback to package metadata
            logger.debug(f"[PDF解析缓存] 读取 pypdfium2 属性版本失败：{exc!r}")
    try:
        return importlib.metadata.version("pypdfium2")
    except Exception as exc:  # noqa: BLE001 - fallback
        logger.debug(f"[PDF解析缓存] 读取 pypdfium2 元数据版本失败：{exc!r}")
        return "unknown"


def _dist_version_in_dir(site_dir: Path, prefix: str) -> str:
    try:
        for entry in sorted(site_dir.iterdir()):
            name = entry.name.lower()
            if name.startswith(prefix) and name.endswith(".dist-info") and entry.is_dir():
                return entry.name[len(prefix) : -len(".dist-info")]
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 扫描 dist-info 版本失败：{exc!r}")
    return ""


def _stat_fingerprint(path: Path) -> str:
    try:
        resolved = path.resolve(strict=True)
        st = resolved.stat()
        return f"{st.st_size}:{st.st_mtime_ns}"
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 读取工具文件状态失败：{exc!r}")
        return "nostat"


def pdf2docx_version(active_converter: tuple[str, Path]) -> str:
    """Return a path-free fingerprint for the active pdf2docx converter."""
    source, where = active_converter
    dist_ver = ""
    if source == "managed":
        dist_ver = _dist_version_in_dir(where, "pdf2docx-")
        marker = where / "pdf2docx" / "__init__.py"
        fp = _stat_fingerprint(marker if marker.is_file() else where)
        return f"managed:{dist_ver or 'unknown'}:{fp}"

    # Manual pdf2docx executable: check nearby site-packages without spawning subprocesses.
    try:
        resolved = where.resolve(strict=True) if where.exists() else where
        for site_dir in pdf_component.nearby_site_dirs(resolved):
            dist_ver = _dist_version_in_dir(site_dir, "pdf2docx-")
            if dist_ver:
                break
    except Exception as exc:  # noqa: BLE001 - best-effort nearby version lookup
        logger.debug(f"[PDF解析缓存] 查找手动 pdf2docx 版本失败：{exc!r}")
    fp = _stat_fingerprint(where)
    return f"manual:{dist_ver or 'unknown'}:{fp}"


def _ppocr_component_fingerprint() -> str:
    """Return a path-free fingerprint of the installed PP-OCR component and model files."""
    parts: list[str] = []
    try:
        info = ppocr_component_install.installed_info()
        parts.append(str(info.get("version") or ""))
        parts.append(str(info.get("onnxruntime") or ""))
        parts.append(str(info.get("models") or ""))
    except Exception as exc:  # noqa: BLE001 - best-effort
        logger.debug(f"[PDF解析缓存] 读取 PP-OCR 安装信息失败：{exc!r}")

    try:
        paths = ppocr_component.reader_paths()
        if paths is not None:
            _site_dir, models_dir, _numpy_site = paths
            hasher = hashlib.sha256()
            if models_dir.is_dir():
                for item in sorted(models_dir.iterdir()):
                    if item.is_file():
                        st = item.stat()
                        # Hash only basename + size + mtime_ns; never full path.
                        hasher.update(f"{item.name}:{st.st_size}:{st.st_mtime_ns}\n".encode())
            parts.append(hasher.hexdigest()[:16])
    except Exception as exc:  # noqa: BLE001 - best-effort
        logger.debug(f"[PDF解析缓存] 计算 PP-OCR 模型指纹失败：{exc!r}")

    token = ":".join(p for p in parts if p)
    return token or "unknown"


def _resolve_tesseract_exe(tesseract: str | None) -> Path | None:
    if not tesseract:
        return None
    exe = Path(tesseract)
    if not exe.is_file():
        located = shutil.which(str(tesseract))
        if located:
            exe = Path(located)
    return exe if exe.is_file() else None


def _parse_tesseract_langs(ocr_langs: str) -> tuple[str, ...]:
    raw = str(ocr_langs or "eng")
    langs = sorted(
        {
            part.strip()
            for part in raw.split("+")
            if part.strip()
            and "/" not in part
            and "\\" not in part
            and part.strip() not in {".", ".."}
        }
    )
    return tuple(langs) or ("eng",)


def _hash_traineddata_file(path: Path) -> str:
    """Return content SHA-256 of one traineddata file, cached in-process by stat metadata."""
    before = path.stat()
    resolved = str(path.resolve())
    stat_key = (resolved, before.st_size, before.st_mtime_ns, before.st_ino)
    with _state_lock:
        cached = _traineddata_hash_by_stat.get(stat_key)
        if cached is not None:
            _traineddata_hash_by_stat.move_to_end(stat_key)
            return cached

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    hex_digest = digest.hexdigest()

    try:
        after = path.stat()
        stable = (
            after.st_size == before.st_size
            and after.st_mtime_ns == before.st_mtime_ns
            and after.st_ino == before.st_ino
        )
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 复查 traineddata 文件状态失败，跳过进程内哈希缓存：{exc!r}")
        stable = False

    if stable:
        with _state_lock:
            _traineddata_hash_by_stat[stat_key] = hex_digest
            _traineddata_hash_by_stat.move_to_end(stat_key)
            while len(_traineddata_hash_by_stat) > _TRAINEDDATA_HASH_MAX:
                _traineddata_hash_by_stat.popitem(last=False)
    return hex_digest


def _resolve_tesseract_tessdata_dir(exe: Path, langs: Sequence[str]) -> Path | None:
    """Locate the tessdata directory used by ``exe`` for ``langs`` (best-effort, no subprocess)."""
    try:
        managed = ocr_component_install.tessdata_dir(exe)
        if managed is not None and managed.is_dir():
            return managed
    except Exception as exc:  # noqa: BLE001 - best-effort managed tessdata lookup
        logger.debug(f"[PDF解析缓存] 查找一键安装 tessdata 目录失败：{exc!r}")

    prefix_raw = str(os.environ.get("TESSDATA_PREFIX") or "").strip()
    if prefix_raw:
        prefix = Path(prefix_raw).expanduser()
        if prefix.is_dir():
            if any((prefix / f"{lang}.traineddata").is_file() for lang in langs):
                return prefix
            nested = prefix / "tessdata"
            if nested.is_dir() and any((nested / f"{lang}.traineddata").is_file() for lang in langs):
                return nested
            try:
                if next(prefix.glob("*.traineddata"), None) is not None:
                    return prefix
            except OSError as exc:
                logger.debug(f"[PDF解析缓存] 扫描 TESSDATA_PREFIX 目录失败：{exc!r}")
            if nested.is_dir():
                return nested
            return prefix
        return None

    roots: list[Path] = [exe]
    try:
        resolved = exe.resolve(strict=True)
        if resolved != exe:
            roots.append(resolved)
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 解析 tesseract 路径失败：{exc!r}")

    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        if candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)

    for base in roots:
        _add(base.parent / "tessdata")
        _add(base.parent.parent / "tessdata")
        if len(base.parents) >= 5 and base.parents[3].name == "Cellar":
            _add(base.parents[4] / "share" / "tessdata")
        _add(base.parent.parent / "share" / "tessdata")
        _add(base.parent.parent / "share" / "tesseract-ocr" / "5" / "tessdata")
        _add(base.parent.parent / "share" / "tesseract-ocr" / "4.00" / "tessdata")
        _add(base.parent.parent / "share" / "tesseract-ocr" / "tessdata")

    best_dir: Path | None = None
    best_hits = 0
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        hits = sum(1 for lang in langs if (candidate / f"{lang}.traineddata").is_file())
        if hits > best_hits:
            best_hits = hits
            best_dir = candidate
            if best_hits == len(langs):
                break
    return best_dir


def _tesseract_traineddata_fingerprint(exe: Path, ocr_langs: str) -> str:
    """Return a path-free 16-hex digest of the traineddata files used for ``ocr_langs``."""
    langs = _parse_tesseract_langs(ocr_langs)
    tessdata = _resolve_tesseract_tessdata_dir(exe, langs)
    if tessdata is None:
        return "missing"
    hasher = hashlib.sha256()
    found_any = False
    for lang in langs:
        td_file = tessdata / f"{lang}.traineddata"
        try:
            if td_file.is_file():
                file_sha = _hash_traineddata_file(td_file)
                found_any = True
            else:
                file_sha = "missing"
        except OSError as exc:
            logger.debug(f"[PDF解析缓存] 计算 {lang}.traineddata 摘要失败：{exc!r}")
            file_sha = "error"
        hasher.update(f"{lang}={file_sha}\n".encode())
    return hasher.hexdigest()[:16] if found_any else "missing"


def ocr_backend_fingerprint(
    ocr_reader: Any,
    tesseract: str | None,
) -> tuple[str, str, bool]:
    """Return ``(backend_name, backend_ver, allow_disk_for_backend)`` for ``pdf.page_extract``.

    Real ``core.ppocr_component`` readers and real Tesseract executables get stable,
    path-free fingerprints eligible for L2 disk caching. Ephemeral / ad-hoc callable
    mocks used in unit tests stay L1-only and isolated by callable identity unless they
    explicitly declare a ``cache_version`` attribute.
    """
    if ocr_reader is not None:
        explicit = getattr(ocr_reader, "cache_version", None)
        if explicit:
            return "ppocr", f"ppocr:{explicit}", True
        if getattr(ocr_reader, "__module__", "") == "core.formats.pdf.ppocr_component":
            return "ppocr", f"ppocr:{_ppocr_component_fingerprint()}", True
        return "ppocr", f"ppocr:ephemeral:{id(ocr_reader)}", False

    if tesseract:
        exe = _resolve_tesseract_exe(tesseract)
        if exe is not None:
            return "tesseract", f"tesseract:{_stat_fingerprint(exe)}", True
        return "tesseract", f"tesseract:ephemeral:{tesseract}", False

    return "none", "none", True


def _is_finite_number(value: Any) -> bool:
    """Return True when ``value`` is a non-bool number convertible to a finite float."""
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError) as exc:
        logger.debug(f"[PDF解析缓存] 非有限数值：{exc!r}")
        return False


def _is_finite_json_value(value: Any, _visiting: set[int] | None = None) -> bool:
    """Return True when ``value`` is acyclic and JSON-serializable under ``allow_nan=False``."""
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        obj_id = id(value)
        visiting = _visiting if _visiting is not None else set()
        if obj_id in visiting:
            return False
        visiting.add(obj_id)
        try:
            for key, item in value.items():
                if not (
                    key is None
                    or isinstance(key, (bool, int, str))
                    or (isinstance(key, float) and math.isfinite(key))
                ):
                    return False
                if not _is_finite_json_value(item, visiting):
                    return False
            return True
        finally:
            visiting.discard(obj_id)
    if isinstance(value, (list, tuple)):
        obj_id = id(value)
        visiting = _visiting if _visiting is not None else set()
        if obj_id in visiting:
            return False
        visiting.add(obj_id)
        try:
            return all(_is_finite_json_value(item, visiting) for item in value)
        finally:
            visiting.discard(obj_id)
    return False


def _normalize_dpi(dpi: float) -> int | float:
    val = float(dpi)
    if val.is_integer():
        return int(val)
    return round(val, 3)


def _zero_trailer_id(match: re.Match[bytes]) -> bytes:
    return b"/ID[<" + (b"0" * len(match.group(1))) + b"><" + (b"0" * len(match.group(2))) + b">]"


def _normalize_pdfium_trailer(tail: bytes) -> bytes:
    marker = tail.rfind(b"trailer")
    if marker < 0:
        return tail
    return tail[:marker] + _PDFIUM_TRAILER_ID_RE.sub(_zero_trailer_id, tail[marker:])


def stable_pdf_content_hash(pdf_path: str | Path, *, cache: SharedParseCache | None = None) -> str:
    """Content SHA-256 of ``pdf_path``, normalizing PDFium slice creation timestamps and trailer ``/ID``."""
    path = Path(pdf_path)
    target = cache if cache is not None else default_parse_cache()
    with path.open("rb") as handle:
        head = handle.read(_PDFIUM_HEADER_PEEK_BYTES)
        if b"/Creator(PDFium)/Producer(PDFium)" not in head:
            # Normal PDF: reuse SharedParseCache ContentHasher (stat -> sha256 memo).
            return target.hash_file(path)
        total_size = os.fstat(handle.fileno()).st_size
        digest = hashlib.sha256()
        if total_size <= _PDFIUM_HEADER_PEEK_BYTES + _PDFIUM_TRAILER_PEEK_BYTES:
            data = head + handle.read()
            data = _PDFIUM_CREATION_DATE_RE.sub(b"/CreationDate(D:00000000000000)", data, count=1)
            if len(data) > _PDFIUM_TRAILER_PEEK_BYTES:
                split = len(data) - _PDFIUM_TRAILER_PEEK_BYTES
                data = data[:split] + _normalize_pdfium_trailer(data[split:])
            else:
                data = _normalize_pdfium_trailer(data)
            digest.update(data)
            return digest.hexdigest()

        head_norm = _PDFIUM_CREATION_DATE_RE.sub(b"/CreationDate(D:00000000000000)", head, count=1)
        digest.update(head_norm)
        middle_remaining = total_size - len(head) - _PDFIUM_TRAILER_PEEK_BYTES
        while middle_remaining > 0:
            chunk = handle.read(min(_HASH_CHUNK_BYTES, middle_remaining))
            if not chunk:
                break
            digest.update(chunk)
            middle_remaining -= len(chunk)
        tail = handle.read()
        digest.update(_normalize_pdfium_trailer(tail))
        return digest.hexdigest()


# ── Namespace 1: pdf.doc_kinds ────────────────────────────────────────────────


def _serialize_page_kind(page: PageKind) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for field in dataclasses.fields(PageKind):
        if not field.init:
            continue
        val = getattr(page, field.name)
        declared = field.type
        if declared in (bool, "bool"):
            out[field.name] = bool(val)
        elif declared in (int, "int"):
            if isinstance(val, bool):
                raise ValueError(f"invalid_page_kind_int:{field.name}")
            out[field.name] = int(val)
        elif declared in (float, "float"):
            if isinstance(val, bool):
                raise ValueError(f"invalid_page_kind_float:{field.name}")
            out[field.name] = float(val)
        elif declared in (str, "str"):
            out[field.name] = str(val or "")
        else:
            out[field.name] = val
    return out


def _coerce_page_kind_field(field: dataclasses.Field[Any], raw: Any) -> Any:
    declared = field.type
    if declared in (bool, "bool"):
        if not isinstance(raw, bool):
            raise ValueError(f"invalid_page_kind_bool:{field.name}")
        return raw
    if declared in (int, "int"):
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(f"invalid_page_kind_int:{field.name}")
        return int(raw)
    if declared in (float, "float"):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            raise ValueError(f"invalid_page_kind_float:{field.name}")
        return float(raw)
    if declared in (str, "str"):
        if not isinstance(raw, str):
            raise ValueError(f"invalid_page_kind_str:{field.name}")
        return raw
    return raw


def _deserialize_page_kind(item: Any) -> PageKind:
    if not isinstance(item, dict):
        raise ValueError("invalid_pdf_doc_kinds_page")
    kwargs: dict[str, Any] = {}
    for field in dataclasses.fields(PageKind):
        if not field.init:
            continue
        if field.name not in item:
            raise ValueError(f"missing_page_kind_field:{field.name}")
        kwargs[field.name] = _coerce_page_kind_field(field, item[field.name])
    return PageKind(**kwargs)


def _serialize_doc_kinds(
    value: tuple[Sequence[tuple[float, float]], Sequence[PageKind]],
) -> dict[str, Any]:
    page_sizes, pages = value
    return {
        "schema": _DOC_KINDS_SCHEMA,
        "page_count": len(pages),
        "page_sizes": [[float(w), float(h)] for w, h in page_sizes],
        "pages": [_serialize_page_kind(p) for p in pages],
    }


def _deserialize_doc_kinds(data: Any) -> tuple[list[tuple[float, float]], list[PageKind]]:
    if not isinstance(data, dict) or data.get("schema") != _DOC_KINDS_SCHEMA:
        raise ValueError("invalid_pdf_doc_kinds_schema")
    raw_sizes = data.get("page_sizes")
    raw_pages = data.get("pages")
    if not isinstance(raw_sizes, list) or not isinstance(raw_pages, list) or len(raw_sizes) != len(raw_pages):
        raise ValueError("invalid_pdf_doc_kinds_payload")
    sizes: list[tuple[float, float]] = []
    for pair in raw_sizes:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("invalid_pdf_doc_kinds_size")
        w, h = pair
        if not (_is_finite_number(w) and _is_finite_number(h)):
            raise ValueError("invalid_pdf_doc_kinds_size")
        sizes.append((float(w), float(h)))
    pages = [_deserialize_page_kind(item) for item in raw_pages]
    return sizes, pages


def _doc_kinds_cacheable(
    value: tuple[Sequence[tuple[float, float]], Sequence[PageKind]],
) -> bool:
    try:
        page_sizes, pages = value
        if len(page_sizes) != len(pages):
            return False
        for pair in page_sizes:
            if len(pair) != 2 or not (_is_finite_number(pair[0]) and _is_finite_number(pair[1])):
                return False
        for page in pages:
            if not _is_finite_json_value(_serialize_page_kind(page)):
                return False
    except (TypeError, ValueError, AttributeError) as exc:
        logger.debug(f"[PDF解析缓存] pdf.doc_kinds 结果不可缓存：{exc!r}")
        return False
    return True


def get_or_build_pdf_doc_kinds(
    path: str | Path,
    *,
    engine: str,
    builder: Callable[[], tuple[list[tuple[float, float]], list[PageKind]]],
    cache: SharedParseCache | None = None,
) -> tuple[list[tuple[float, float]], list[PageKind]]:
    """Fetch or build ``(page_sizes, pages)`` for a PDF under namespace ``pdf.doc_kinds``.

    Shared across ``count_page_kinds``, ``pdf_component_need``, and ``classify_document``.
    """
    if not parse_cache_enabled():
        return builder()

    target = cache if cache is not None else default_parse_cache()
    engine_ver = pymupdf_version() if engine == "fitz" else pdfium_version()
    ver = parser_version(PDF_CLASSIFY_VER, f"src={pdf_code_fingerprint()}", f"{engine}={engine_ver}")
    opts = {
        "hidden_scan": bool(is_enabled(PDF_SCAN_HIDDEN_TEXT)),
        "mixed_scan": bool(is_enabled(PDF_SCAN_MIXED_PAGE)),
    }
    sizes, pages = target.get_or_compute(
        NS_PDF_DOC_KINDS,
        path,
        ver,
        opts,
        builder,
        encode=_serialize_doc_kinds,
        decode=_deserialize_doc_kinds,
        cacheable=_doc_kinds_cacheable,
    )
    # Return fresh copies so callers cannot mutate shared objects.
    return list(sizes), [dataclasses.replace(p) for p in pages]


# ── Namespace 2: pdf.page_extract ─────────────────────────────────────────────


def _sanitize_extract_info(info: dict[str, Any]) -> dict[str, Any]:
    """Strip transient/path-bearing fields before persisting ``pdf.page_extract``."""
    sanitized = {
        key: value
        for key, value in info.items()
        if key not in {"source", "source_sha256"}
    }
    sanitized["_schema"] = _PAGE_EXTRACT_SCHEMA
    return sanitized


def _decode_extract_info(
    cached: Any,
    *,
    page_pdf: Path,
    langs: str,
    cache: SharedParseCache,
) -> dict[str, Any]:
    if (
        not isinstance(cached, dict)
        or cached.get("_schema") != _PAGE_EXTRACT_SCHEMA
        or not isinstance(cached.get("rows"), list)
    ):
        raise ValueError("invalid_pdf_page_extract_schema")
    result = {key: value for key, value in cached.items() if key != "_schema"}
    result["source"] = str(page_pdf)
    result["source_sha256"] = cache.hash_file(page_pdf) if page_pdf.is_file() else ""
    result["langs"] = langs
    return result


def _extract_info_cacheable(info: Any) -> bool:
    if not isinstance(info, dict) or not isinstance(info.get("rows"), list):
        return False
    return _is_finite_json_value(_sanitize_extract_info(info))


def get_or_build_pdf_page_extract(
    source_path: str | Path,
    *,
    page_index: int,
    page_pdf: Path,
    dpi: float,
    ocr_reader: Any,
    tesseract: str | None,
    ocr_packs: Sequence[str],
    ocr_own: str,
    ocr_langs: str,
    rotations: Sequence[int],
    scan_page: bool,
    builder: Callable[[], dict[str, Any]],
    form_fields_apart: bool = False,
    cache: SharedParseCache | None = None,
) -> dict[str, Any]:
    """Fetch or build single-page ``extract.run()`` output under ``pdf.page_extract``."""
    if not parse_cache_enabled():
        return builder()
    if not _is_finite_number(dpi):
        logger.debug(f"[PDF解析缓存] pdf.page_extract DPI 非有限数（{dpi!r}），跳过缓存")
        return builder()

    target = cache if cache is not None else default_parse_cache()
    backend_name, backend_ver, backend_disk_ok = ocr_backend_fingerprint(ocr_reader, tesseract)
    toc_entries = bool(is_enabled(PDF_INPLACE_TOC_ENTRIES))
    scan_drop_hidden_only = (
        bool(is_enabled(PDF_SCAN_HIDDEN_TEXT) or is_enabled(PDF_SCAN_MIXED_PAGE))
        if scan_page
        else False
    )
    langs_for_info = str(ocr_langs or "eng")
    ver_parts = [
        PDF_EXTRACT_VER,
        f"src={pdf_code_fingerprint()}",
        f"fitz={pymupdf_version()}",
        backend_ver,
    ]
    if backend_name == "tesseract" and backend_disk_ok:
        tess_exe = _resolve_tesseract_exe(tesseract)
        if tess_exe is not None:
            ver_parts.append(f"tessdata={_tesseract_traineddata_fingerprint(tess_exe, langs_for_info)}")
    ver = parser_version(*ver_parts)
    opts = {
        "page_index": int(page_index),
        "dpi": _normalize_dpi(dpi),
        "ocr_packs": sorted(str(p) for p in ocr_packs) if backend_name == "ppocr" else [],
        "ocr_own": str(ocr_own or "") if backend_name == "ppocr" else "",
        "ocr_langs": langs_for_info if backend_name == "tesseract" else "",
        "rotations": [int(r) for r in rotations] if backend_name == "tesseract" else [],
        "scan_page": bool(scan_page),
        "scan_drop_hidden_only": scan_drop_hidden_only,
        "toc_entries": toc_entries,
        # 原位替换把表单里填的内容分开取，整页图像翻译不分：同一页的两种结果不能混用
        **({"form_fields_apart": True} if form_fields_apart else {}),
    }
    return target.get_or_compute(
        NS_PDF_PAGE_EXTRACT,
        source_path,
        ver,
        opts,
        builder,
        encode=_sanitize_extract_info,
        decode=lambda cached: _decode_extract_info(cached, page_pdf=page_pdf, langs=langs_for_info, cache=target),
        cacheable=_extract_info_cacheable,
        allow_disk_cache=None if backend_disk_ok else False,
    )


# ── Namespace 3: pdf.word_docx ────────────────────────────────────────────────


def _valid_docx_file(path: Path) -> bool:
    """Return True only when ``path`` is a readable .docx zip with a non-empty word/document.xml."""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        with zipfile.ZipFile(path, "r") as zf:
            return bool(zf.read("word/document.xml"))
    except (
        OSError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        KeyError,
        RuntimeError,
        EOFError,
        NotImplementedError,
    ) as exc:
        logger.debug(f"[PDF解析缓存] 校验缓存 .docx 失败：{exc!r}")
        return False


def _valid_pictured_regions(regions: Any) -> bool:
    """Return True when ``regions`` maps int-convertible page keys to lists of 4 finite-number boxes."""
    if not isinstance(regions, dict):
        return False
    for page_key, boxes in regions.items():
        if isinstance(page_key, bool) or not isinstance(page_key, (int, str)):
            return False
        try:
            int(page_key)
        except (ValueError, TypeError) as exc:
            logger.debug(f"[PDF解析缓存] 公式图位置页码键无效：{exc!r}")
            return False
        if not isinstance(boxes, (list, tuple)):
            return False
        for box in boxes:
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                return False
            for coord in box:
                if isinstance(coord, bool) or not isinstance(coord, (int, float)):
                    return False
                if not math.isfinite(coord):
                    return False
    return True


def _valid_word_docx_meta(meta: Any) -> bool:
    return isinstance(meta, dict) and _valid_pictured_regions(meta.get("pictured_regions"))


def get_or_build_pdf_word_docx(
    pdf_path: Path,
    docx_path: Path,
    *,
    active_converter: tuple[str, Path],
    east_asian_locale: str,
    builder: Callable[[], None],
    should_stop: Callable[[], bool] | None = None,
    stop_error: type[BaseException] | None = None,
    source_pdf: Path | None = None,
    pages: Sequence[int] | None = None,
    cache: SharedParseCache | None = None,
) -> bool:
    """Populate ``docx_path`` from ``pdf.word_docx`` cache or run ``builder()``.

    Returns ``True`` on cache hit and ``False`` when ``builder()`` ran.
    Encrypted PDFs (either ``pdf_path`` or its parent ``source_pdf``) bypass L2
    completely (0 bytes written).
    """
    if not parse_cache_enabled():
        builder()
        return False

    target = cache if cache is not None else default_parse_cache()
    if source_pdf is not None and not Path(source_pdf).is_file():
        logger.debug("[PDF解析缓存] pdf.word_docx 源 PDF 不存在，无法确认加密状态，按禁盘处理")
        disk_ok = False
    else:
        disk_ok = disk_cache_allowed(pdf_path) and (source_pdf is None or disk_cache_allowed(source_pdf))
    if not disk_ok:
        mark_disk_denied(docx_path)
        try:
            builder()
        finally:
            mark_disk_denied(docx_path)
        return False

    try:
        if source_pdf is not None and pages is not None:
            src_sha256 = target.hash_file(source_pdf)
            normalized_pages = [int(p) for p in pages]
        else:
            src_sha256 = stable_pdf_content_hash(pdf_path, cache=target)
            normalized_pages = [int(p) for p in pages] if pages is not None else []
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 计算 pdf.word_docx 源文件哈希失败，直通转换：{exc!r}")
        mark_disk_denied(docx_path)
        try:
            builder()
        finally:
            mark_disk_denied(docx_path)
        return False

    ver = parser_version(
        PDF_WORD_VER,
        f"src={pdf_code_fingerprint()}",
        f"pdf2docx={pdf2docx_version(active_converter)}",
        f"fitz={pymupdf_version()}",
    )
    opts = {
        "pages": normalized_pages,
        "east_asian_locale": str(east_asian_locale or ""),
    }

    def _build(_dest: Path) -> dict[str, Any]:
        builder()
        pictured = read_pictured_regions(docx_path)
        pictured_payload = {
            str(page): [[round(float(v), 2) for v in box] for box in boxes]
            for page, boxes in sorted(pictured.items())
        }
        return {
            "east_asian_locale": str(east_asian_locale or ""),
            "pictured_regions": pictured_payload,
        }

    stop_errors = (stop_error,) if stop_error is not None else ()
    try:
        hit, meta = target.get_or_build_file_copy(
            NS_PDF_WORD_DOCX,
            src_sha256,
            ver,
            opts,
            docx_path,
            _build,
            ext="docx",
            validate=_valid_docx_file,
            cacheable=_valid_word_docx_meta,
            allow_disk_cache=True,
            should_stop=should_stop,
            stop_errors=stop_errors,
        )
    except SingleFlightCancelled:
        if stop_error is not None:
            raise stop_error() from None
        raise
    if hit:
        raw_pictured = meta.get("pictured_regions") if isinstance(meta, dict) else None
        try:
            write_pictured_regions(docx_path, raw_pictured if isinstance(raw_pictured, dict) else {})
        except (OSError, ValueError, TypeError) as exc:
            logger.debug(f"[PDF解析缓存] 恢复公式图位置旁路文件失败：{exc!r}")
    return hit


# ── Namespace 4: pdf.page_png ─────────────────────────────────────────────────


def _png_problem(path: Path, expected_size: tuple[int, int] | None) -> str | None:
    """Return why a cached page PNG is unusable, or ``None`` when it decodes at the right size."""
    try:
        with Image.open(path) as image:
            image.load()
            size = image.size
    except (OSError, UnidentifiedImageError, ValueError, SyntaxError) as exc:
        return f"decode:{type(exc).__name__}"
    if expected_size is not None and tuple(size) != tuple(expected_size):
        return f"size:{size[0]}x{size[1]}"
    return None


def render_page_png(
    source_pdf: str | Path | None,
    *,
    page_index: int,
    dpi: float,
    dest_path: Path,
    render_fn: Callable[[], Image.Image],
    expected_size: tuple[int, int] | None = None,
    cache: SharedParseCache | None = None,
    transform_fn: Callable[[Image.Image], Image.Image | None] | None = None,
) -> Image.Image:
    """Return the rendered PIL image for one PDF page and ensure its PNG is at ``dest_path``.

    Caches the raw (pre-straighten) PNG in Tier B ``pdf.page_png``. When
    ``transform_fn`` is provided, it receives the raw PIL image and may return a
    transformed replacement (for example, a straightened scan page) or ``None``
    to keep the raw image; ``dest_path`` is written only once with the final
    image while L2 still caches the raw PNG. Corrupt or wrong-sized blobs are
    automatically invalidated and re-rendered.
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not parse_cache_enabled() or source_pdf is None or not Path(source_pdf).is_file() or not _is_finite_number(dpi):
        image = render_fn()
        transformed = transform_fn(image) if transform_fn is not None else None
        out = transformed if transformed is not None else image
        out.save(dest, format="PNG")
        return out

    target = cache if cache is not None else default_parse_cache()
    ver = parser_version(PDF_RENDER_VER, f"pdfium={pdfium_version()}")
    opts = {
        "page_index": int(page_index),
        "dpi": _normalize_dpi(dpi),
    }

    if transform_fn is None:
        rendered: list[Image.Image] = []

        def _build(target_path: Path) -> dict[str, list[int]]:
            image = render_fn()
            image.save(target_path, format="PNG")
            rendered.append(image)
            return {"size": [int(image.size[0]), int(image.size[1])]}

        hit, _meta = target.get_or_build_file_copy(
            NS_PDF_PAGE_PNG,
            source_pdf,
            ver,
            opts,
            dest,
            _build,
            ext="png",
            validate=lambda path: _png_problem(path, expected_size) is None,
        )
        if not hit and rendered:
            return rendered[-1]
        with Image.open(dest) as cached_image:
            cached_image.load()
            return cached_image.copy()

    def _finish_direct() -> Image.Image:
        image = render_fn()
        transformed = transform_fn(image)
        out = transformed if transformed is not None else image
        out.save(dest, format="PNG")
        return out

    if not disk_cache_allowed(source_pdf):
        return _finish_direct()

    try:
        blob_key, _src_sha = target.make_file_key(NS_PDF_PAGE_PNG, source_pdf, ver, opts)
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 计算 pdf.page_png 源文件哈希失败，直通渲染：{exc!r}")
        return _finish_direct()

    meta_ns = f"{NS_PDF_PAGE_PNG}.meta"
    meta_key = target.make_key(meta_ns, blob_key, ver, opts)

    def _try_load_cached() -> tuple[Image.Image, bytes] | None:
        hit, _meta = target.lookup_json(meta_key)
        blob = target.get_blob_path(blob_key) if hit else None
        if blob is None:
            return None
        try:
            raw_bytes = blob.read_bytes()
        except OSError as exc:
            logger.debug(f"[PDF解析缓存] 读取缓存页图失败，按未命中处理：{exc!r}")
            return None
        try:
            with Image.open(BytesIO(raw_bytes)) as cached_image:
                cached_image.load()
                size = cached_image.size
                raw_image = cached_image.copy()
        except (OSError, UnidentifiedImageError, ValueError, SyntaxError) as exc:
            logger.debug(f"[PDF解析缓存] 缓存页图解码失败，作废并重渲：{exc!r}")
            target.disk.invalidate_corrupt(blob_key, f"{NS_PDF_PAGE_PNG}: decode:{type(exc).__name__}")
            target.memory.delete(meta_key)
            target.disk.delete(meta_key)
            return None
        if expected_size is not None and tuple(size) != tuple(expected_size):
            target.disk.invalidate_corrupt(blob_key, f"{NS_PDF_PAGE_PNG}: size:{size[0]}x{size[1]}")
            target.memory.delete(meta_key)
            target.disk.delete(meta_key)
            return None
        return raw_image, raw_bytes

    def _write_final(raw_image: Image.Image, raw_bytes: bytes | None) -> Image.Image:
        transformed = transform_fn(raw_image)
        if transformed is not None and transformed is not raw_image:
            transformed.save(dest, format="PNG")
            return transformed
        if raw_bytes is not None:
            tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.part")
            try:
                tmp.write_bytes(raw_bytes)
                os.replace(tmp, dest)
            except BaseException:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError as exc:
                    logger.debug(f"[PDF解析缓存] 清理临时页图副本失败：{exc!r}")
                raise
            return raw_image
        raw_image.save(dest, format="PNG")
        return raw_image

    cached = _try_load_cached()
    if cached is not None:
        return _write_final(cached[0], cached[1])

    built_result: list[tuple[Image.Image, bytes]] = []

    def _build_raw() -> None:
        inner = _try_load_cached()
        if inner is not None:
            built_result.append(inner)
            return
        raw_image = render_fn()
        buf = BytesIO()
        raw_image.save(buf, format="PNG")
        raw_bytes = buf.getvalue()
        if expected_size is None or tuple(raw_image.size) == tuple(expected_size):
            try:
                if target.put_blob_bytes(blob_key, raw_bytes, namespace=NS_PDF_PAGE_PNG, ext="png") is not None:
                    target.put_json(
                        meta_key,
                        {"size": [int(raw_image.size[0]), int(raw_image.size[1])]},
                        namespace=meta_ns,
                    )
            except OSError as exc:
                logger.debug(f"[PDF解析缓存] 写入页图缓存失败，照常返回结果：{exc!r}")
        built_result.append((raw_image, raw_bytes))

    target.singleflight.do(f"png:{blob_key}", _build_raw)
    if built_result:
        return _write_final(built_result[0][0], built_result[0][1])
    cached_after = _try_load_cached()
    if cached_after is not None:
        return _write_final(cached_after[0], cached_after[1])
    return _finish_direct()


__all__ = [
    "NS_PDF_DOC_KINDS",
    "NS_PDF_PAGE_EXTRACT",
    "NS_PDF_PAGE_PNG",
    "NS_PDF_WORD_DOCX",
    "PDF_CLASSIFY_VER",
    "PDF_EXTRACT_VER",
    "PDF_RENDER_VER",
    "PDF_WORD_VER",
    "clear_pdf_parse_cache_state",
    "get_or_build_pdf_doc_kinds",
    "get_or_build_pdf_page_extract",
    "get_or_build_pdf_word_docx",
    "is_fitz_doc_encrypted",
    "is_pdf_encrypted",
    "is_pdfium_doc_encrypted",
    "ocr_backend_fingerprint",
    "pdf2docx_version",
    "pdf_code_fingerprint",
    "pdfium_version",
    "pymupdf_version",
    "render_page_png",
    "stable_pdf_content_hash",
]
