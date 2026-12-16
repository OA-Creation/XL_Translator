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
  documents) force ``allow_disk_cache=False`` and write 0 bytes to L2. Any L1
  memory entries created for encrypted PDFs are tracked and released at task end
  via :func:`release_encrypted_memory_entries`.
- Tier B blobs returned by :meth:`SharedParseCache.get_blob_path` are always
  copied immediately into the caller's destination (never retained for later use).
- ``TRANSLATOR_PARSE_CACHE=0`` completely bypasses the cache.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.metadata
import os
import re
import shutil
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from core.parse_cache import (
    SharedParseCache,
    SingleFlightCancelled,
    default_parse_cache,
    parse_cache_enabled,
)

if TYPE_CHECKING:
    from core.pdf_routes import PageKind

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

# Code whose output the doc_kinds / page_extract / word_docx entries hold. Its hash
# goes into their parser_ver next to APP_VERSION, so neither an upgrade nor a code
# change in a source checkout (batch before/after runs) reuses old results.
_PDF_CODE_GLOBS = ("pdf_*.py", "pdf_vector/*.py")
_PAGE_EXTRACT_SCHEMA = 1

_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_PDFIUM_HEADER_PEEK_BYTES = 4096
# pypdfium2 embeds a fresh wall-clock /CreationDate every time _extract_pdf_pages
# saves a page-range slice. Normalizing only this PDFium-generated timestamp keeps
# segment hashes content-addressed and deterministic across retries/runs.
_PDFIUM_CREATION_DATE_RE = re.compile(
    rb"/CreationDate\(D:\d{14}(?:[+-]\d{2}'\d{2}'|Z)?\)"
    rb"(?=/Creator\(PDFium\)/Producer\(PDFium\))"
)

# ── Process-local encryption & L1 tracking ────────────────────────────────────

_ENCRYPTED_SHA_MAX = 1024
_state_lock = threading.Lock()
_encrypted_by_sha: OrderedDict[str, bool] = OrderedDict()
_encrypted_l1_keys: set[str] = set()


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


def remember_encrypted_l1_key(cache_key: str) -> None:
    """Record an L1 key belonging to an encrypted PDF for task-end release."""
    if not cache_key:
        return
    with _state_lock:
        _encrypted_l1_keys.add(cache_key)


def release_encrypted_memory_entries(cache: SharedParseCache | None = None) -> int:
    """Delete all L1 memory entries recorded for encrypted PDFs."""
    target = cache if cache is not None else default_parse_cache()
    with _state_lock:
        keys = list(_encrypted_l1_keys)
        _encrypted_l1_keys.clear()
    for key in keys:
        target.memory.delete(key)
    return len(keys)


def clear_pdf_parse_cache_state() -> None:
    """Reset process-local PDF encryption memo and encrypted-L1 tracking (for tests)."""
    with _state_lock:
        _encrypted_by_sha.clear()
        _encrypted_l1_keys.clear()


# ── Encryption detection ──────────────────────────────────────────────────────


def is_fitz_doc_encrypted(doc: Any) -> bool:
    """Return True if a PyMuPDF document is encrypted (including empty user password)."""
    if doc is None:
        return False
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
    return False


def is_pdfium_doc_encrypted(doc: Any) -> bool:
    """Return True if a pypdfium2 PdfDocument carries a PDF security handler."""
    if doc is None:
        return False
    raw = getattr(doc, "raw", None)
    if raw is None:
        return False
    try:
        import pypdfium2.raw as pdfium_c

        rev = int(pdfium_c.FPDF_GetSecurityHandlerRevision(raw))
        return rev >= 0
    except Exception as exc:  # noqa: BLE001 - mock or unsupported pdfium doc
        logger.debug(f"[PDF解析缓存] 检测 pdfium 加密标记失败：{exc!r}")
        return False


def _probe_pdf_file_encrypted(path: Path) -> bool:
    """Inspect a PDF file on disk for encryption without leaking any content."""
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(str(path))
        try:
            return is_pdfium_doc_encrypted(doc)
        finally:
            doc.close()
    except Exception as exc:  # noqa: BLE001 - password error means encrypted
        msg = str(exc).lower()
        if "password" in msg or "encrypt" in msg:
            return True
        logger.debug(f"[PDF解析缓存] 通过 pdfium 检测加密状态失败，尝试回退：{exc!r}")

    try:
        from core.pdf_component import is_available, require_fitz

        if is_available(refresh=False):
            fitz = require_fitz()
            with fitz.open(path) as fz_doc:
                return is_fitz_doc_encrypted(fz_doc)
    except Exception as exc:  # noqa: BLE001 - unreadable file handled by caller
        msg = str(exc).lower()
        if "password" in msg or "encrypt" in msg:
            return True
        logger.debug(f"[PDF解析缓存] 通过 PyMuPDF 检测加密状态失败：{exc!r}")
    return False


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
    encrypted = _probe_pdf_file_encrypted(file_path)
    if digest:
        _remember_encrypted_sha(digest, encrypted)
    return encrypted


# ── Version / tool fingerprints (never include paths or filenames) ────────────


@functools.lru_cache(maxsize=1)
def app_code_version() -> str:
    """``APP_VERSION`` plus a hash of the PDF parsing source files that exist on disk."""
    from app_meta import APP_VERSION

    core_dir = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    found = False
    for pattern in _PDF_CODE_GLOBS:
        for path in sorted(core_dir.glob(pattern)):
            try:
                data = path.read_bytes()
            except OSError as exc:
                logger.debug(f"[PDF解析缓存] 读取源码计算版本失败：{path.name} {exc!r}")
                continue
            digest.update(path.relative_to(core_dir).as_posix().encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(data).digest())
            found = True
    if not found:
        return APP_VERSION
    return f"{APP_VERSION}+src.{digest.hexdigest()[:16]}"


def pymupdf_version() -> str:
    """Return the active PyMuPDF version string without exposing any path."""
    try:
        from core.pdf_component import component_state

        ver = str(component_state(refresh=False).version or "").strip()
        if ver:
            return ver
    except Exception as exc:  # noqa: BLE001 - best-effort version lookup
        logger.debug(f"[PDF解析缓存] 读取 PyMuPDF 组件版本失败：{exc!r}")
    try:
        import sys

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
    try:
        import pypdfium2 as pdfium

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
        from core.pdf_component import _nearby_site_dirs

        resolved = where.resolve(strict=True) if where.exists() else where
        for site_dir in _nearby_site_dirs(resolved):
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
        from core.ppocr_component_install import installed_info

        info = installed_info()
        parts.append(str(info.get("version") or ""))
        parts.append(str(info.get("onnxruntime") or ""))
        parts.append(str(info.get("models") or ""))
    except Exception as exc:  # noqa: BLE001 - best-effort
        logger.debug(f"[PDF解析缓存] 读取 PP-OCR 安装信息失败：{exc!r}")

    try:
        from core.ppocr_component import reader_paths

        paths = reader_paths()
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
        if getattr(ocr_reader, "__module__", "") == "core.ppocr_component":
            return "ppocr", f"ppocr:{_ppocr_component_fingerprint()}", True
        return "ppocr", f"ppocr:ephemeral:{id(ocr_reader)}", False

    if tesseract:
        exe = Path(tesseract)
        if not exe.is_file():
            located = shutil.which(str(tesseract))
            if located:
                exe = Path(located)
        if exe.is_file():
            return "tesseract", f"tesseract:{_stat_fingerprint(exe)}", True
        return "tesseract", f"tesseract:ephemeral:{tesseract}", False

    return "none", "none", True


def _normalize_dpi(dpi: float) -> int | float:
    val = float(dpi)
    if val.is_integer():
        return int(val)
    return round(val, 3)


# ── Atomic file copy helper for Tier B blobs ──────────────────────────────────


def _copy_file_atomic(src: Path, dest: Path) -> None:
    """Copy ``src`` to ``dest`` atomically via a sibling temp file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup_exc:
            logger.debug(f"[PDF解析缓存] 清理临时复制文件失败：{cleanup_exc!r}")
        raise


def _try_copy_cached_blob(cache: SharedParseCache, cache_key: str, dest: Path) -> bool:
    """Look up a Tier B blob and immediately copy it to ``dest``.

    Never retains the cache path; if concurrent ``prune()`` deletes the blob
    before copying completes, returns ``False`` so the caller cleanly rebuilds.
    """
    blob = cache.get_blob_path(cache_key, allow_disk_cache=True)
    if blob is None:
        return False
    try:
        _copy_file_atomic(blob, dest)
        return dest.is_file() and dest.stat().st_size > 0
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 立即复制缓存 blob 失败，回退重建：{exc!r}")
        return False


def stable_pdf_content_hash(pdf_path: str | Path, *, cache: SharedParseCache | None = None) -> str:
    """Content SHA-256 of ``pdf_path``, normalizing PDFium slice creation timestamps."""
    path = Path(pdf_path)
    target = cache if cache is not None else default_parse_cache()
    with path.open("rb") as handle:
        head = handle.read(_PDFIUM_HEADER_PEEK_BYTES)
        if b"/Creator(PDFium)/Producer(PDFium)" not in head or not _PDFIUM_CREATION_DATE_RE.search(head):
            # Normal PDF: reuse SharedParseCache ContentHasher (stat -> sha256 memo).
            return target.hash_file(path)
        digest = hashlib.sha256()
        digest.update(_PDFIUM_CREATION_DATE_RE.sub(b"/CreationDate(D:00000000000000)", head, count=1))
        while True:
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()


# ── Namespace 1: pdf.doc_kinds ────────────────────────────────────────────────


def _serialize_doc_kinds(
    page_sizes: Sequence[tuple[float, float]],
    pages: Sequence[PageKind],
) -> dict[str, Any]:
    return {
        "schema": _DOC_KINDS_SCHEMA,
        "page_count": len(pages),
        "page_sizes": [[float(w), float(h)] for w, h in page_sizes],
        "pages": [
            {
                "page_number": int(p.page_number),
                "kind": str(p.kind),
                "oversized": bool(p.oversized),
                "words": int(p.words),
                "vector_items": int(p.vector_items),
                "slanted_items": int(p.slanted_items),
                "image_grid": bool(p.image_grid),
                "prose_share": float(p.prose_share),
                "layout": bool(p.layout),
                "garbled_text_layer": bool(p.garbled_text_layer),
                "garbled_reason": str(p.garbled_reason or ""),
            }
            for p in pages
        ],
    }


def _deserialize_doc_kinds(data: Any) -> tuple[list[tuple[float, float]], list[PageKind]] | None:
    from core.pdf_routes import PageKind

    if not isinstance(data, dict) or data.get("schema") != _DOC_KINDS_SCHEMA:
        return None
    raw_sizes = data.get("page_sizes")
    raw_pages = data.get("pages")
    if not isinstance(raw_sizes, list) or not isinstance(raw_pages, list) or len(raw_sizes) != len(raw_pages):
        return None
    try:
        sizes = [(float(pair[0]), float(pair[1])) for pair in raw_sizes]
        pages = [
            PageKind(
                page_number=int(item["page_number"]),
                kind=str(item["kind"]),
                oversized=bool(item["oversized"]),
                words=int(item.get("words", 0)),
                vector_items=int(item.get("vector_items", 0)),
                slanted_items=int(item.get("slanted_items", 0)),
                image_grid=bool(item.get("image_grid", False)),
                prose_share=float(item.get("prose_share", 0.0)),
                layout=bool(item.get("layout", False)),
                garbled_text_layer=bool(item.get("garbled_text_layer", False)),
                garbled_reason=str(item.get("garbled_reason", "")),
            )
            for item in raw_pages
        ]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.debug(f"[PDF解析缓存] 反序列化 pdf.doc_kinds 失败：{exc!r}")
        return None
    return sizes, pages


def get_or_build_pdf_doc_kinds(
    path: str | Path,
    *,
    engine: str,
    builder: Callable[[], tuple[list[tuple[float, float]], list[PageKind], bool]],
    cache: SharedParseCache | None = None,
) -> tuple[list[tuple[float, float]], list[PageKind]]:
    """Fetch or build ``(page_sizes, pages)`` for a PDF under namespace ``pdf.doc_kinds``.

    ``builder()`` returns ``(page_sizes, pages, doc_encrypted)``.
    Shared across ``count_page_kinds``, ``pdf_component_need``, and ``classify_document``.
    """
    if not parse_cache_enabled():
        sizes, pages, _enc = builder()
        return sizes, pages

    from core.internal_switches import (
        PDF_SCAN_HIDDEN_TEXT,
        PDF_SCAN_MIXED_PAGE,
        is_enabled,
    )

    file_path = Path(path)
    target = cache if cache is not None else default_parse_cache()
    try:
        src_sha256 = target.hash_file(file_path)
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 计算 pdf.doc_kinds 源文件哈希失败，直通构建：{exc!r}")
        sizes, pages, _enc = builder()
        return sizes, pages

    encrypted = is_pdf_encrypted(file_path, src_sha256=src_sha256, cache=target)
    engine_ver = pymupdf_version() if engine == "fitz" else pdfium_version()
    parser_ver = f"{PDF_CLASSIFY_VER}:{app_code_version()}:{engine}:{engine_ver}"
    opts = {
        "hidden_scan": bool(is_enabled(PDF_SCAN_HIDDEN_TEXT)),
        "mixed_scan": bool(is_enabled(PDF_SCAN_MIXED_PAGE)),
    }
    cache_key = target.make_key(NS_PDF_DOC_KINDS, src_sha256, parser_ver, opts)

    hit, raw_payload = target.lookup_json(cache_key, allow_disk_cache=not encrypted)
    if hit:
        parsed = _deserialize_doc_kinds(raw_payload)
        if parsed is not None:
            return parsed
        if not encrypted:
            target.disk.invalidate_corrupt(cache_key, "invalid_pdf_doc_kinds_schema")
        target.memory.delete(cache_key)

    def _build() -> tuple[list[tuple[float, float]], list[PageKind]]:
        inner_hit, inner_payload = target.lookup_json(cache_key, allow_disk_cache=not encrypted)
        if inner_hit:
            parsed_inner = _deserialize_doc_kinds(inner_payload)
            if parsed_inner is not None:
                return parsed_inner
        sizes, pages, doc_encrypted = builder()
        actually_encrypted = encrypted or bool(doc_encrypted)
        if actually_encrypted:
            _remember_encrypted_sha(src_sha256, True)
            remember_encrypted_l1_key(cache_key)
        payload = _serialize_doc_kinds(sizes, pages)
        target.put_json(
            cache_key,
            payload,
            namespace=NS_PDF_DOC_KINDS,
            allow_disk_cache=not actually_encrypted,
        )
        return sizes, pages

    sizes, pages = target.singleflight.do(f"pdf_doc_kinds:{cache_key}", _build)
    # Return fresh copies so callers cannot mutate shared objects.
    from core.pdf_routes import PageKind

    return list(sizes), [PageKind(**vars(p)) for p in pages]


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


def _hydrate_extract_info(
    cached: dict[str, Any],
    *,
    page_pdf: Path,
    langs: str,
) -> dict[str, Any]:
    from core.pdf_vector.common import sha256 as pdf_sha256

    result = {key: value for key, value in cached.items() if key != "_schema"}
    result["source"] = str(page_pdf)
    result["source_sha256"] = pdf_sha256(page_pdf) if page_pdf.is_file() else ""
    result["langs"] = langs
    return result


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
    allow_disk_cache: bool | None = None,
    cache: SharedParseCache | None = None,
) -> dict[str, Any]:
    """Fetch or build single-page ``extract.run()`` output under ``pdf.page_extract``."""
    if not parse_cache_enabled():
        return builder()

    from core.internal_switches import (
        PDF_INPLACE_TOC_ENTRIES,
        PDF_SCAN_HIDDEN_TEXT,
        PDF_SCAN_MIXED_PAGE,
        is_enabled,
    )

    src = Path(source_path)
    target = cache if cache is not None else default_parse_cache()
    try:
        src_sha256 = target.hash_file(src)
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 计算 pdf.page_extract 源文件哈希失败，直通构建：{exc!r}")
        return builder()

    if allow_disk_cache is False:
        encrypted = True
    elif src.suffix.lower() == ".pdf":
        encrypted = is_pdf_encrypted(src, src_sha256=src_sha256, cache=target)
    else:
        encrypted = False

    backend_name, backend_ver, backend_disk_ok = ocr_backend_fingerprint(ocr_reader, tesseract)
    effective_disk = (not encrypted) and backend_disk_ok

    toc_entries = bool(is_enabled(PDF_INPLACE_TOC_ENTRIES))
    scan_drop_hidden_only = (
        bool(is_enabled(PDF_SCAN_HIDDEN_TEXT) or is_enabled(PDF_SCAN_MIXED_PAGE))
        if scan_page
        else False
    )

    parser_ver = f"{PDF_EXTRACT_VER}:{app_code_version()}:fitz:{pymupdf_version()}:{backend_ver}"
    opts = {
        "page_index": int(page_index),
        "dpi": _normalize_dpi(dpi),
        "ocr_packs": sorted(str(p) for p in ocr_packs) if backend_name == "ppocr" else [],
        "ocr_own": str(ocr_own or "") if backend_name == "ppocr" else "",
        "ocr_langs": str(ocr_langs or "eng") if backend_name == "tesseract" else "",
        "rotations": [int(r) for r in rotations] if backend_name == "tesseract" else [],
        "scan_page": bool(scan_page),
        "scan_drop_hidden_only": scan_drop_hidden_only,
        "toc_entries": toc_entries,
    }
    cache_key = target.make_key(NS_PDF_PAGE_EXTRACT, src_sha256, parser_ver, opts)
    langs_for_info = str(ocr_langs or "eng")

    hit, cached = target.lookup_json(cache_key, allow_disk_cache=effective_disk)
    if hit:
        if isinstance(cached, dict) and cached.get("_schema") == _PAGE_EXTRACT_SCHEMA and isinstance(cached.get("rows"), list):
            return _hydrate_extract_info(cached, page_pdf=page_pdf, langs=langs_for_info)
        if effective_disk:
            target.disk.invalidate_corrupt(cache_key, "invalid_pdf_page_extract_schema")
        target.memory.delete(cache_key)

    def _build_sanitized() -> dict[str, Any]:
        raw_info = builder()
        sanitized = _sanitize_extract_info(raw_info)
        if encrypted:
            remember_encrypted_l1_key(cache_key)
        return sanitized

    stored = target.get_or_build_json(
        cache_key,
        _build_sanitized,
        namespace=NS_PDF_PAGE_EXTRACT,
        allow_disk_cache=effective_disk,
    )
    if encrypted:
        remember_encrypted_l1_key(cache_key)
    return _hydrate_extract_info(stored, page_pdf=page_pdf, langs=langs_for_info)


# ── Namespace 3: pdf.word_docx ────────────────────────────────────────────────


def get_or_build_pdf_word_docx(
    pdf_path: Path,
    docx_path: Path,
    *,
    active_converter: tuple[str, Path],
    east_asian_locale: str,
    builder: Callable[[], None],
    should_stop: Callable[[], bool] | None = None,
    allow_disk_cache: bool | None = None,
    source_pdf: Path | None = None,
    pages: Sequence[int] | None = None,
    cache: SharedParseCache | None = None,
) -> bool:
    """Populate ``docx_path`` from ``pdf.word_docx`` cache or run ``builder()``.

    Returns ``True`` on cache hit and ``False`` when ``builder()`` ran.
    Encrypted PDFs bypass L2 completely (0 bytes written).
    """
    if not parse_cache_enabled() or allow_disk_cache is False:
        builder()
        return False

    target = cache if cache is not None else default_parse_cache()
    if allow_disk_cache is None:
        if is_pdf_encrypted(pdf_path, cache=target):
            builder()
            return False
        if source_pdf is not None and is_pdf_encrypted(source_pdf, cache=target):
            builder()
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
        builder()
        return False

    parser_ver = (
        f"{PDF_WORD_VER}:{app_code_version()}:pdf2docx:{pdf2docx_version(active_converter)}"
        f":fitz:{pymupdf_version()}"
    )
    opts = {
        "pages": normalized_pages,
        "east_asian_locale": str(east_asian_locale or ""),
    }
    cache_key = target.make_key(NS_PDF_WORD_DOCX, src_sha256, parser_ver, opts)

    if _try_copy_cached_blob(target, cache_key, docx_path):
        return True

    built_here = False
    hit_here = False

    def _leader_build() -> str:
        nonlocal built_here, hit_here
        if _try_copy_cached_blob(target, cache_key, docx_path):
            hit_here = True
            return "hit"
        builder()
        built_here = True
        if docx_path.is_file() and docx_path.stat().st_size > 0:
            target.put_blob_file(
                cache_key,
                docx_path,
                namespace=NS_PDF_WORD_DOCX,
                ext="docx",
                allow_disk_cache=True,
            )
        return "built"

    try:
        target.singleflight.do(
            f"pdf_word_docx:{cache_key}",
            _leader_build,
            should_stop=should_stop,
        )
    except SingleFlightCancelled:
        from core.pdf_word_route import WordRouteStopped

        raise WordRouteStopped() from None

    if built_here:
        return False
    if hit_here:
        return True
    if _try_copy_cached_blob(target, cache_key, docx_path):
        return True
    # Rare race: blob was pruned between leader completion and waiter copy.
    builder()
    return False


# ── Namespace 4: pdf.page_png ─────────────────────────────────────────────────


def make_pdf_page_png_key(
    source_pdf: str | Path,
    *,
    page_index: int,
    dpi: float,
    doc_encrypted: bool = False,
    cache: SharedParseCache | None = None,
) -> str | None:
    """Return the ``pdf.page_png`` cache key, or ``None`` if caching is disabled/disallowed."""
    if not parse_cache_enabled() or doc_encrypted:
        return None
    path = Path(source_pdf)
    if not path.is_file():
        return None
    target = cache if cache is not None else default_parse_cache()
    try:
        src_sha256 = target.hash_file(path)
    except OSError as exc:
        logger.debug(f"[PDF解析缓存] 计算 pdf.page_png 源文件哈希失败：{exc!r}")
        return None
    if is_pdf_encrypted(path, src_sha256=src_sha256, cache=target):
        return None
    parser_ver = f"{PDF_RENDER_VER}:pdfium:{pdfium_version()}"
    opts = {
        "page_index": int(page_index),
        "dpi": _normalize_dpi(dpi),
    }
    return target.make_key(NS_PDF_PAGE_PNG, src_sha256, parser_ver, opts)


def lookup_pdf_page_png(
    source_pdf: str | Path,
    *,
    page_index: int,
    dpi: float,
    dest_path: Path,
    doc_encrypted: bool = False,
    expected_size: tuple[int, int] | None = None,
    cache: SharedParseCache | None = None,
) -> tuple[bool, str | None]:
    """Copy a cached raw page PNG into ``dest_path`` immediately if present.

    Returns ``(hit, cache_key)``. ``cache_key`` is ``None`` when the cache is
    disabled or the PDF is encrypted (so the caller skips writing to L2).
    A copied PNG that does not decode, or whose pixel size differs from
    ``expected_size``, is dropped from the cache and reported as a miss so the
    caller renders the page again.
    """
    target = cache if cache is not None else default_parse_cache()
    cache_key = make_pdf_page_png_key(
        source_pdf,
        page_index=page_index,
        dpi=dpi,
        doc_encrypted=doc_encrypted,
        cache=target,
    )
    if cache_key is None:
        return False, None
    if _try_copy_cached_blob(target, cache_key, dest_path):
        problem = _png_problem(dest_path, expected_size)
        if problem is None:
            return True, cache_key
        target.disk.invalidate_corrupt(cache_key, f"invalid_pdf_page_png:{problem}")
        target.memory.delete(cache_key)
        try:
            dest_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug(f"[PDF解析缓存] 删除损坏的页面图失败：{exc!r}")
    return False, cache_key


def _png_problem(path: Path, expected_size: tuple[int, int] | None) -> str | None:
    """Return why a cached page PNG is unusable, or ``None`` when it decodes at the right size."""
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(path) as image:
            image.load()
            size = image.size
    except (OSError, UnidentifiedImageError, ValueError, SyntaxError) as exc:
        return f"decode:{type(exc).__name__}"
    if expected_size is not None and tuple(size) != tuple(expected_size):
        return f"size:{size[0]}x{size[1]}"
    return None


def store_pdf_page_png(
    cache_key: str | None,
    png_path: Path,
    *,
    allow_disk_cache: bool = True,
    cache: SharedParseCache | None = None,
) -> bool:
    """Persist a rendered raw page PNG into Tier B ``pdf.page_png``."""
    if not cache_key or not allow_disk_cache or not parse_cache_enabled():
        return False
    if not png_path.is_file():
        return False
    target = cache if cache is not None else default_parse_cache()
    stored = target.put_blob_file(
        cache_key,
        png_path,
        namespace=NS_PDF_PAGE_PNG,
        ext="png",
        allow_disk_cache=True,
    )
    return stored is not None


__all__ = [
    "NS_PDF_DOC_KINDS",
    "NS_PDF_PAGE_EXTRACT",
    "NS_PDF_PAGE_PNG",
    "NS_PDF_WORD_DOCX",
    "PDF_CLASSIFY_VER",
    "PDF_EXTRACT_VER",
    "PDF_RENDER_VER",
    "PDF_WORD_VER",
    "app_code_version",
    "clear_pdf_parse_cache_state",
    "get_or_build_pdf_doc_kinds",
    "get_or_build_pdf_page_extract",
    "get_or_build_pdf_word_docx",
    "is_fitz_doc_encrypted",
    "is_pdf_encrypted",
    "is_pdfium_doc_encrypted",
    "lookup_pdf_page_png",
    "make_pdf_page_png_key",
    "ocr_backend_fingerprint",
    "pdf2docx_version",
    "pdfium_version",
    "pymupdf_version",
    "release_encrypted_memory_entries",
    "remember_encrypted_l1_key",
    "stable_pdf_content_hash",
    "store_pdf_page_png",
]
