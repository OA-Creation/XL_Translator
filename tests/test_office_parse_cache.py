"""Tests for Office (Word / Excel / PPT) & adapter shared parse cache (PR 4, item 184).

Covers:
- Password-protected Office files (.docx, .xlsx, .pptx, .xls, .doc, .ppt) write
  0 bytes to L2 (``allow_disk_cache=False``).
- No source paths or filenames appear anywhere in ``index.db`` or L2 blob names.
- ``get_blob_path()`` paths are never returned to callers; working copies survive
  subsequent L2 prune / clear.
- Word caching: ``word.doc_convert``, ``word.prepared``, ``word.parse_facts``
  (including single-open Stage 1, scan reuse, numbering template reuse, option
  invalidation, corrupt self-heal, and ``TRANSLATOR_PARSE_CACHE=0`` bypass).
- Excel caching: ``excel.xls_convert`` and ``excel.parse_facts`` (scan + dual
  openpyxl + occurrence count + rich-text + embedded shapes/comments + charts
  shared without re-opening openpyxl, formula backfill toggle hits cache,
  content edit invalidates, ``TRANSLATOR_PARSE_CACHE=0`` bypass).
- PPT & adapter caching: ``PptConversionCache`` L2 persistence across ``release()``
  and restart, ``TRANSLATOR_PARSE_CACHE=0`` exact legacy behaviour, ``pptx_text``
  single-pass ``adapter.parse_facts`` + ``slide_titles``, and generic adapter
  ``extract`` caching in ``AdapterTaskRunner`` (skipping ``_read_back``).
- Fake-model end-to-end byte-for-byte XML equivalence on repo fixtures
  (``paper.docx``, ``boq.xlsx``, ``mixed.pptx``, ``graphics.pptx``) across
  ``TRANSLATOR_PARSE_CACHE=0``, ``=1`` (cold), ``=1`` (warm), plus review-edit
  rewrite replay.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.comments import Comment

from core import pptx_text, word_converter, word_document
from api.surfaces.adapter import AdapterSurface
from api.surfaces.base import RunnerRequest
from api.task_contracts import TaskOptions
from core.adapter_runner import AdapterTaskRunner
from core.api_config_check import ApiConfigCheckResult
from core.file_scanner import FileItem, scan_excel_sources
from core.format_adapter import BUNDLED_ADAPTERS_DIR, InProcessAdapterHost, load_manifest
from core.office_parse_cache import (
    is_password_protected_office_file,
)
from core.parse_cache import (
    clear_all_parse_caches,
    default_parse_cache,
    set_parse_cache_enabled,
)
from core.ppt_converter import (
    PptConversionCache,
    PptConversionResult,
)
from core.task_runner import TaskRunner
from core.task_runner_messages import DoneMsg
from core.word_document import (
    WordFileItem,
    extract_word_segments,
    scan_word_path,
)
from core.word_task_runner import (
    WordTaskRunner,
    _prepare_word_source_for_translation,
)
from core.xls_converter import convert_xls_cached
from settings import AppSettings, EngineSettings, ExtensionSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.rate_pins import pinned_surface_rate
from tests.test_adapter_runner import _drain, _item
from tests.xls_password_fixture import write_password_protected_xls

REPO_ROOT = Path(__file__).resolve().parents[1]
WORD_FIXTURE = REPO_ROOT / "tests" / "quality_bench" / "readme_samples" / "paper.docx"
EXCEL_FIXTURE = REPO_ROOT / "tests" / "quality_bench" / "readme_samples" / "boq.xlsx"
PPT_MIXED_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "pptx" / "mixed.pptx"
PPT_GRAPHICS_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "pptx" / "graphics.pptx"
PPTX_ADAPTER_DIR = BUNDLED_ADAPTERS_DIR / "pptx"
TEXT_ADAPTER_DIR = BUNDLED_ADAPTERS_DIR / "text"

_SECTOR = 512
_FREESECT = 0xFFFFFFFF
_ENDOFCHAIN = 0xFFFFFFFE
_FATSECT = 0xFFFFFFFD
_NOSTREAM = 0xFFFFFFFF
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _ole2_dir_entry(
    name: str,
    kind: int,
    start: int,
    size: int,
    *,
    child: int = _NOSTREAM,
    left: int = _NOSTREAM,
    right: int = _NOSTREAM,
) -> bytes:
    encoded = (name + "\x00").encode("utf-16-le")
    entry = bytearray(128)
    entry[: len(encoded)] = encoded
    struct.pack_into("<H", entry, 0x40, len(encoded))
    entry[0x42] = kind
    entry[0x43] = 1
    struct.pack_into("<I", entry, 0x44, left)
    struct.pack_into("<I", entry, 0x48, right)
    struct.pack_into("<I", entry, 0x4C, child)
    struct.pack_into("<I", entry, 0x74, start)
    struct.pack_into("<I", entry, 0x78, size)
    return bytes(entry)


def _write_minimal_ole2(dest: Path, stream_name: str, payload: bytes) -> Path:
    """Write a minimal valid v3 OLE2 container holding one 4096-byte regular stream."""
    padded = payload + b"\x00" * max(0, 4096 - len(payload))
    if len(padded) % _SECTOR:
        padded += b"\x00" * (_SECTOR - (len(padded) % _SECTOR))
    data_sectors = len(padded) // _SECTOR
    fat_entries = [_FATSECT, _ENDOFCHAIN]
    for idx in range(data_sectors):
        fat_entries.append(2 + idx + 1 if idx + 1 < data_sectors else _ENDOFCHAIN)
    fat = fat_entries + [_FREESECT] * (_SECTOR // 4 - len(fat_entries))
    directory = (
        _ole2_dir_entry("Root Entry", 5, _ENDOFCHAIN, 0, child=1)
        + _ole2_dir_entry(stream_name, 2, 2, len(padded))
        + bytes(128 * 2)
    )
    header = bytearray(_SECTOR)
    header[:8] = _OLE2_MAGIC
    struct.pack_into("<H", header, 0x18, 0x003E)
    struct.pack_into("<H", header, 0x1A, 0x0003)
    struct.pack_into("<H", header, 0x1C, 0xFFFE)
    struct.pack_into("<H", header, 0x1E, 9)
    struct.pack_into("<H", header, 0x20, 6)
    struct.pack_into("<I", header, 0x2C, 1)
    struct.pack_into("<I", header, 0x30, 1)
    struct.pack_into("<I", header, 0x38, 4096)
    struct.pack_into("<I", header, 0x3C, _ENDOFCHAIN)
    struct.pack_into("<I", header, 0x40, 0)
    struct.pack_into("<I", header, 0x44, _ENDOFCHAIN)
    struct.pack_into("<I", header, 0x48, 0)
    for slot in range(109):
        struct.pack_into("<I", header, 0x4C + slot * 4, 0 if slot == 0 else _FREESECT)
    dest.write_bytes(bytes(header) + struct.pack(f"<{len(fat)}I", *fat) + directory + padded)
    return dest


def _write_encrypted_doc(dest: Path, *, encrypted: bool = True) -> Path:
    fib = bytearray(64)
    struct.pack_into("<H", fib, 0, 0xA5EC)  # MS-DOC wIdent
    struct.pack_into("<H", fib, 10, 0x0100 if encrypted else 0x0000)  # fEncrypted
    return _write_minimal_ole2(dest, "WordDocument", bytes(fib))


def _write_encrypted_ppt(dest: Path, *, encrypted: bool = True) -> Path:
    atom = bytearray(32)
    struct.pack_into("<I", atom, 12, 0xF3D1C4DF if encrypted else 0xE391C05F)
    return _write_minimal_ole2(dest, "Current User", bytes(atom))


def _write_encrypted_ooxml(dest: Path) -> Path:
    return _write_minimal_ole2(dest, "EncryptedPackage", b"ciphertext-payload")


def _write_large_ole2(
    dest: Path,
    stream_name: str,
    payload: bytes,
    *,
    pad_bytes: int = 8_600_000,
    use_mini_stream: bool = False,
) -> Path:
    """Write a valid >8 MiB v3 OLE2 container (using DIFAT) with directory & stream past 8 MiB."""
    difsect = 0xFFFFFFFC
    pad_sectors = (pad_bytes + _SECTOR - 1) // _SECTOR
    if use_mini_stream:
        mini_container_sid = pad_sectors
        mini_fat_sid = pad_sectors + 1
        dir_sid = pad_sectors + 2
        num_payload_total = pad_sectors + 3
        stream_start = 0
        stream_size = len(payload)
        root_start = mini_container_sid
        root_size = _SECTOR
    else:
        padded = payload + b"\x00" * max(0, 4096 - len(payload))
        if len(padded) % _SECTOR:
            padded += b"\x00" * (_SECTOR - (len(padded) % _SECTOR))
        target_sectors = len(padded) // _SECTOR
        stream_start = pad_sectors
        stream_size = len(padded)
        dir_sid = pad_sectors + target_sectors
        num_payload_total = dir_sid + 1
        mini_fat_sid = _ENDOFCHAIN
        root_start = _ENDOFCHAIN
        root_size = 0

    n_fat = 1
    n_difat = 0
    while True:
        total = num_payload_total + n_fat + n_difat
        need_fat = (total + 127) // 128
        need_difat = max(0, (need_fat - 109 + 126) // 127)
        if need_fat == n_fat and need_difat == n_difat:
            break
        n_fat, n_difat = need_fat, need_difat

    fat_start = num_payload_total
    difat_start = fat_start + n_fat
    fat = [_FREESECT] * (n_fat * 128)
    for sid in range(pad_sectors):
        fat[sid] = sid + 1 if sid + 1 < pad_sectors else _ENDOFCHAIN
    if use_mini_stream:
        fat[mini_container_sid] = _ENDOFCHAIN
        fat[mini_fat_sid] = _ENDOFCHAIN
    else:
        for idx in range(target_sectors):
            sid = stream_start + idx
            fat[sid] = sid + 1 if idx + 1 < target_sectors else _ENDOFCHAIN
    fat[dir_sid] = _ENDOFCHAIN
    for i in range(n_fat):
        fat[fat_start + i] = _FATSECT
    for i in range(n_difat):
        fat[difat_start + i] = difsect

    directory = (
        _ole2_dir_entry("Root Entry", 5, root_start, root_size, child=1)
        + _ole2_dir_entry("Pictures", 2, 0, pad_sectors * _SECTOR, right=2)
        + _ole2_dir_entry(stream_name, 2, stream_start, stream_size)
        + bytes(128)
    )

    header = bytearray(_SECTOR)
    header[:8] = _OLE2_MAGIC
    struct.pack_into("<H", header, 0x18, 0x003E)
    struct.pack_into("<H", header, 0x1A, 0x0003)
    struct.pack_into("<H", header, 0x1C, 0xFFFE)
    struct.pack_into("<H", header, 0x1E, 9)
    struct.pack_into("<H", header, 0x20, 6)
    struct.pack_into("<I", header, 0x2C, n_fat)
    struct.pack_into("<I", header, 0x30, dir_sid)
    struct.pack_into("<I", header, 0x38, 4096)
    struct.pack_into("<I", header, 0x3C, mini_fat_sid)
    struct.pack_into("<I", header, 0x40, 1 if use_mini_stream else 0)
    struct.pack_into("<I", header, 0x44, difat_start if n_difat else _ENDOFCHAIN)
    struct.pack_into("<I", header, 0x48, n_difat)
    for slot in range(109):
        struct.pack_into("<I", header, 0x4C + slot * 4, fat_start + slot if slot < n_fat else _FREESECT)

    with dest.open("wb") as handle:
        handle.write(header)
        zero_chunk = bytes(65536)
        remaining = pad_sectors * _SECTOR
        while remaining > 0:
            take = min(remaining, len(zero_chunk))
            handle.write(zero_chunk[:take])
            remaining -= take
        if use_mini_stream:
            mini_container = bytearray(_SECTOR)
            mini_container[: len(payload)] = payload
            handle.write(mini_container)
            mini_fat = [_ENDOFCHAIN] + [_FREESECT] * (_SECTOR // 4 - 1)
            handle.write(struct.pack(f"<{_SECTOR // 4}I", *mini_fat))
        else:
            handle.write(padded)
        handle.write(directory)
        handle.write(struct.pack(f"<{len(fat)}I", *fat))
        for d_idx in range(n_difat):
            entries: list[int] = []
            base = 109 + d_idx * 127
            for k in range(127):
                f_idx = base + k
                entries.append(fat_start + f_idx if f_idx < n_fat else _FREESECT)
            next_difat = difat_start + d_idx + 1 if d_idx + 1 < n_difat else _ENDOFCHAIN
            entries.append(next_difat)
            handle.write(struct.pack("<128I", *entries))
    return dest


def _l2_total_bytes(cache_root: Path) -> int:
    if not cache_root.exists():
        return 0
    return sum(p.stat().st_size for p in cache_root.rglob("*") if p.is_file())


_COMMENT_DATE_RE = re.compile(rb'w:date="\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"')


def _ooxml_parts(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        parts: dict[str, bytes] = {}
        for name in sorted(archive.namelist()):
            if name.startswith("docProps/"):
                continue
            data = archive.read(name)
            if name == "word/comments.xml":
                data = _COMMENT_DATE_RE.sub(b'w:date="NORM"', data)
            parts[name] = data
        return parts


def _fake_latin(text: str) -> str:
    clean = re.sub(r"</?g\d+>", "", text)
    tokens = re.findall(r"⟦\d+⟧", clean)
    numbers = re.findall(r"(?<!⟦)\d+(?:[.,]\d+)?%?", clean)
    words = ["mot"] * max(1, min(6, len(clean) // 4))
    return " ".join([f"Trad{zlib.crc32(clean.encode()) % 10000}", *words, *numbers, *tokens])


class _DeterministicFakeEngine:
    engine_name = "office-parse-cache/fake"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: _fake_latin(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        return [
            TranslationLanguageResult(
                text, _fake_latin(text), source_lang="zh", target_lang=target_lang
            )
            for text in texts
        ]

    def chat(self, system: str, user: str) -> str:
        raise NotImplementedError


def _make_sample_docx(path: Path) -> Path:
    doc = Document()
    doc.add_paragraph("项目名称：测试桥梁工程")
    doc.add_heading("第一章 总则", level=1)
    p = doc.add_paragraph("钢筋")
    p.add_run("混凝土").bold = True
    p.add_run("结构设计规范。")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "编号"
    table.cell(0, 1).text = "材料名称"
    table.cell(1, 0).text = "A-01"
    table.cell(1, 1).text = "预应力钢绞线"
    section = doc.sections[0]
    section.header.paragraphs[0].text = "技术规格书页眉"
    doc.save(str(path))
    return path


def _make_sample_xlsx(path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "工程清单"
    ws["A1"] = "项目编码"
    ws["B1"] = "工程内容"
    ws["A2"] = "01-01"
    ws["B2"] = "钢筋混凝土基础施工"
    ws["B3"] = CellRichText(
        "主体",
        TextBlock(InlineFont(b=True), "钢结构"),
        "安装",
    )
    ws["B4"] = "钢筋混凝土基础施工"
    ws["C2"] = "=B2"
    ws["B2"].comment = Comment("需要现场复核尺寸", "审校人")
    wb.save(str(path))
    return path


class _OfficeCacheBase(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        set_parse_cache_enabled(True)
        clear_all_parse_caches()
        self.addCleanup(self._cleanup_cache)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)

    def _cleanup_cache(self) -> None:
        set_parse_cache_enabled(None)
        clear_all_parse_caches()


class PasswordProtectedPrivacyTests(_OfficeCacheBase):
    """Password-protected Office files must write 0 bytes to L2."""

    def test_detection_for_all_office_formats(self) -> None:
        enc_docx = _write_encrypted_ooxml(self.work / "secret.docx")
        enc_xlsx = _write_encrypted_ooxml(self.work / "secret.xlsx")
        enc_pptx = _write_encrypted_ooxml(self.work / "secret.pptx")
        enc_xls = write_password_protected_xls(self.work / "secret.xls", encrypted=True)
        plain_xls = write_password_protected_xls(self.work / "plain.xls", encrypted=False)
        enc_doc = _write_encrypted_doc(self.work / "secret.doc", encrypted=True)
        plain_doc = _write_encrypted_doc(self.work / "plain.doc", encrypted=False)
        enc_ppt = _write_encrypted_ppt(self.work / "secret.ppt", encrypted=True)
        plain_ppt = _write_encrypted_ppt(self.work / "plain.ppt", encrypted=False)
        plain_docx = _make_sample_docx(self.work / "plain.docx")
        plain_xlsx = _make_sample_xlsx(self.work / "plain.xlsx")

        self.assertTrue(is_password_protected_office_file(enc_docx))
        self.assertTrue(is_password_protected_office_file(enc_xlsx))
        self.assertTrue(is_password_protected_office_file(enc_pptx))
        self.assertTrue(is_password_protected_office_file(enc_xls))
        self.assertTrue(is_password_protected_office_file(enc_doc))
        self.assertTrue(is_password_protected_office_file(enc_ppt))

        self.assertFalse(is_password_protected_office_file(plain_xls))
        self.assertFalse(is_password_protected_office_file(plain_doc))
        self.assertFalse(is_password_protected_office_file(plain_ppt))
        self.assertFalse(is_password_protected_office_file(plain_docx))
        self.assertFalse(is_password_protected_office_file(plain_xlsx))

    def test_large_ole2_over_8mib_detects_encrypted_doc_and_ppt_regular_and_mini_stream(self) -> None:
        from core.parse_cache import disk_cache_allowed

        fib_enc = bytearray(64)
        struct.pack_into("<H", fib_enc, 0, 0xA5EC)
        struct.pack_into("<H", fib_enc, 10, 0x0100)
        fib_plain = bytearray(64)
        struct.pack_into("<H", fib_plain, 0, 0xA5EC)

        ppt_enc = bytearray(32)
        struct.pack_into("<I", ppt_enc, 12, 0xF3D1C4DF)
        ppt_plain = bytearray(32)
        struct.pack_into("<I", ppt_plain, 12, 0xE391C05F)

        for use_mini in (False, True):
            tag = "mini" if use_mini else "reg"
            enc_doc = _write_large_ole2(
                self.work / f"large_enc_{tag}.doc", "WordDocument", bytes(fib_enc), use_mini_stream=use_mini
            )
            plain_doc = _write_large_ole2(
                self.work / f"large_plain_{tag}.doc", "WordDocument", bytes(fib_plain), use_mini_stream=use_mini
            )
            enc_ppt = _write_large_ole2(
                self.work / f"large_enc_{tag}.ppt", "Current User", bytes(ppt_enc), use_mini_stream=use_mini
            )
            plain_ppt = _write_large_ole2(
                self.work / f"large_plain_{tag}.ppt", "Current User", bytes(ppt_plain), use_mini_stream=use_mini
            )
            for p in (enc_doc, plain_doc, enc_ppt, plain_ppt):
                self.assertGreater(p.stat().st_size, 8 * 1024 * 1024)

            self.assertTrue(is_password_protected_office_file(enc_doc))
            self.assertFalse(disk_cache_allowed(enc_doc))
            self.assertFalse(is_password_protected_office_file(plain_doc))
            self.assertTrue(disk_cache_allowed(plain_doc))

            self.assertTrue(is_password_protected_office_file(enc_ppt))
            self.assertFalse(disk_cache_allowed(enc_ppt))
            self.assertFalse(is_password_protected_office_file(plain_ppt))
            self.assertTrue(disk_cache_allowed(plain_ppt))

    def test_encryption_detection_fails_closed_on_corrupt_missing_oserror_and_xlrd_failures(self) -> None:
        from core import office_parse_cache as opc
        from core.parse_cache import disk_cache_allowed

        # 1. Corrupt ZIP OOXML & non-ZIP/non-OLE2 OOXML
        for ext in (".docx", ".xlsx", ".pptx"):
            bad_zip = self.work / f"corrupt{ext}"
            bad_zip.write_bytes(b"PK\x03\x04" + b"X" * 256)
            self.assertTrue(is_password_protected_office_file(bad_zip))
            self.assertFalse(disk_cache_allowed(bad_zip))

            bogus = self.work / f"bogus{ext}"
            bogus.write_bytes(b"NOT_A_ZIP_OR_OLE2_HEADER_PAYLOAD")
            self.assertTrue(is_password_protected_office_file(bogus))
            self.assertFalse(disk_cache_allowed(bogus))

        # 2. Corrupt OLE2 (bad header / empty FAT) and missing required stream
        for ext in (".doc", ".ppt", ".xls"):
            bad_ole = self.work / f"corrupt{ext}"
            bad_ole.write_bytes(_OLE2_MAGIC + b"\x00" * 1024)
            self.assertTrue(is_password_protected_office_file(bad_ole))
            self.assertFalse(disk_cache_allowed(bad_ole))

        missing_wd = _write_minimal_ole2(self.work / "no_wd.doc", "OtherStream", b"hello" * 8)
        missing_cu = _write_minimal_ole2(self.work / "no_cu.ppt", "OtherStream", b"hello" * 8)
        self.assertTrue(is_password_protected_office_file(missing_wd))
        self.assertFalse(disk_cache_allowed(missing_wd))
        self.assertTrue(is_password_protected_office_file(missing_cu))
        self.assertFalse(disk_cache_allowed(missing_cu))

        # 3. Missing file & OSError while reading header
        missing = self.work / "does_not_exist.docx"
        self.assertTrue(is_password_protected_office_file(missing))
        self.assertFalse(disk_cache_allowed(missing))

        plain_docx = _make_sample_docx(self.work / "readable.docx")
        with patch.object(Path, "open", side_effect=PermissionError("denied")):
            self.assertTrue(is_password_protected_office_file(plain_docx))
            self.assertFalse(disk_cache_allowed(plain_docx))

        # 4. .xls with _xlrd=None or xlrd.open_workbook raising a non-encryption error
        plain_xls = write_password_protected_xls(self.work / "plain_failclosed.xls", encrypted=False)
        self.assertFalse(is_password_protected_office_file(plain_xls))
        with patch.object(opc, "_xlrd", None):
            self.assertTrue(is_password_protected_office_file(plain_xls))
            self.assertFalse(disk_cache_allowed(plain_xls))

        class _BrokenXlrd:
            @staticmethod
            def open_workbook(*_args, **_kwargs):
                raise RuntimeError("unexpected xlrd failure")

        with patch.object(opc, "_xlrd", _BrokenXlrd):
            self.assertTrue(is_password_protected_office_file(plain_xls))
            self.assertFalse(disk_cache_allowed(plain_xls))

        # 5. BIFF8 FILEPASS (0x002F) detected directly in Workbook stream even if xlrd wouldn't raise
        bof = struct.pack("<HH", 0x0809, 16) + bytes(16)
        filepass = struct.pack("<HH", 0x002F, 6) + bytes(6)
        eof = struct.pack("<HH", 0x000A, 0)
        biff_enc = _write_minimal_ole2(self.work / "biff_filepass.xls", "Workbook", bof + filepass + eof)

        class _PermissiveXlrd:
            @staticmethod
            def open_workbook(*_args, **_kwargs):
                raise AssertionError("FILEPASS should already deny before calling xlrd")

        with patch.object(opc, "_xlrd", _PermissiveXlrd):
            self.assertTrue(is_password_protected_office_file(biff_enc))
            self.assertFalse(disk_cache_allowed(biff_enc))

    def test_encrypted_pdf_via_word_route_writes_zero_bytes_to_l2_with_real_word_runner(self) -> None:
        """Encrypted PDF through translate_pdf_via_word (real scan_word_path + real WordTaskRunner) writes 0 B to L2."""
        import pymupdf as fitz

        from core.formats.pdf import pdf_word_route

        enc_pdf = self.work / "secret_contract.pdf"
        pdf_doc = fitz.open()
        page = pdf_doc.new_page(width=595, height=842)
        page.insert_text((72, 72), "Confidential Bridge Engineering Specification", fontsize=12)
        pdf_doc.save(
            enc_pdf,
            encryption=int(getattr(fitz, "PDF_ENCRYPT_AES_256", 4)),
            owner_pw="owner-secret",
            user_pw="",
        )
        pdf_doc.close()

        fake_exe = self.work / "pdf2docx"
        fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

        def _fake_convert(_where, _pdf_path, docx_path, _timeout):
            _make_sample_docx(Path(docx_path))

        settings = AppSettings(
            target_lang="fr",
            source_lang="zh",
            engine=EngineSettings(provider="openai", model="fake"),
        )
        settings.pdf.target_lang = "fr"
        cache = default_parse_cache()
        final_docx = self.work / "final_encrypted_out.docx"

        with (
            patch.object(pdf_word_route, "_active_converter", return_value=("manual", fake_exe)),
            patch("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", side_effect=_fake_convert),
            patch.object(pdf_word_route, "broken_docx_pages", return_value=[]),
            patch("core.word_task_runner.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True)),
            patch("core.word_task_runner.build_engine", return_value=_DeterministicFakeEngine()),
            patch("core.word_task_runner.resolve_effective_model_config", return_value=object()),
            patch("core.word_task_runner.resolve_surface_rate", side_effect=pinned_surface_rate()),
            patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}),
            patch("core.word_task_runner.tm_manager.insert_batch", return_value=0),
        ):
            result = pdf_word_route.translate_pdf_via_word(
                enc_pdf,
                self.work / "pdf_word_work",
                final_docx,
                settings,
                source_lang="zh",
                should_stop=lambda: False,
                log=lambda _lvl, _msg: None,
            )

        self.assertTrue(result.ok, msg=result.error)
        self.assertTrue(final_docx.is_file())
        self.assertEqual(cache.disk.entry_count(), 0)
        self.assertEqual(_l2_total_bytes(cache.root), 0)
        self.assertEqual(cache.memory.stats()["light_entries"], 0)

    def test_password_protected_files_write_zero_bytes_to_l2(self) -> None:
        cache_root = default_parse_cache().root

        # 1. Password-protected .doc (even if a mocked converter returns a valid .docx)
        enc_doc = _write_encrypted_doc(self.work / "locked_contract.doc", encrypted=True)
        fake_out_docx = _make_sample_docx(self.work / "mock_out.docx")
        with patch.dict(
            word_converter.convert_doc_to_docx.__globals__,
            {"convert_with_native_word": lambda _p: fake_out_docx},
        ):
            res = word_converter.convert_doc_to_docx(enc_doc)
        self.assertEqual(res.path, fake_out_docx)
        self.assertEqual(_l2_total_bytes(cache_root), 0)

        # 2. Password-protected .xls (even if a mocked converter returns a valid .xlsx)
        enc_xls = write_password_protected_xls(self.work / "locked_boq.xls", encrypted=True)
        fake_out_xlsx = _make_sample_xlsx(self.work / "mock_out.xlsx")
        out_xlsx, mode = convert_xls_cached(
            enc_xls,
            allow_fallback=True,
            convert_fn=lambda: (fake_out_xlsx, "compatibility_fallback"),
        )
        self.assertEqual(out_xlsx, fake_out_xlsx)
        self.assertEqual(mode, "compatibility_fallback")
        self.assertEqual(_l2_total_bytes(cache_root), 0)

        # 3. Password-protected .ppt via persistent PptConversionCache
        enc_ppt = _write_encrypted_ppt(self.work / "locked_deck.ppt", encrypted=True)

        def _fake_ppt(src: Path) -> PptConversionResult:
            out = self.work / "mock_ppt_out.pptx"
            shutil.copyfile(PPT_MIXED_FIXTURE, out)
            return PptConversionResult(source=src, path=out, method="PowerPoint")

        ppt_cache = PptConversionCache(_fake_ppt, persistent=True)
        try:
            ppt_cache.convert(enc_ppt)
        finally:
            ppt_cache.cleanup()
        self.assertEqual(_l2_total_bytes(cache_root), 0)

        # 4. Password-protected OOXML (.docx / .xlsx / .pptx) direct parse attempts
        enc_docx = _write_encrypted_ooxml(self.work / "locked.docx")
        enc_xlsx = _write_encrypted_ooxml(self.work / "locked.xlsx")
        enc_pptx = _write_encrypted_ooxml(self.work / "locked.pptx")
        from docx.opc.exceptions import PackageNotFoundError

        with self.assertRaises((PackageNotFoundError, OSError, ValueError, zipfile.BadZipFile)):
            extract_word_segments(enc_docx, target_lang="en")
        scan_excel_sources(enc_xlsx)
        with self.assertRaises(pptx_text.PptxError):
            pptx_text.scan_file(enc_pptx)
        self.assertEqual(_l2_total_bytes(cache_root), 0)

    def test_no_source_paths_or_filenames_in_l2_index_or_blobs(self) -> None:
        secret_name = "绝密客户名称_XYZ98765"
        docx_path = _make_sample_docx(self.work / f"{secret_name}.docx")
        xlsx_path = _make_sample_xlsx(self.work / f"{secret_name}.xlsx")
        pptx_path = self.work / f"{secret_name}.pptx"
        shutil.copyfile(PPT_MIXED_FIXTURE, pptx_path)

        extract_word_segments(docx_path, target_lang="en")
        scan_excel_sources(xlsx_path)
        pptx_text.scan_file(pptx_path)

        cache_root = default_parse_cache().root
        self.assertGreater(_l2_total_bytes(cache_root), 0)
        for blob in cache_root.rglob("*"):
            self.assertNotIn(secret_name, str(blob))
        db_path = cache_root / "index.db"
        self.assertTrue(db_path.is_file())
        with sqlite3.connect(str(db_path)) as conn:
            rows = conn.execute("SELECT cache_key, namespace, tier, rel_path FROM cache_entries").fetchall()
        self.assertGreaterEqual(len(rows), 3)
        for row in rows:
            joined = " ".join(str(cell) for cell in row)
            self.assertNotIn(secret_name, joined)
            self.assertNotIn(str(self.work), joined)


class WordParseCacheTests(_OfficeCacheBase):
    def test_doc_convert_caches_across_calls_and_renames_and_returns_temp_copy(self) -> None:
        doc_path = _write_encrypted_doc(self.work / "contract_a.doc", encrypted=False)
        calls: list[Path] = []

        def _fake_native(src: Path) -> Path:
            calls.append(src)
            out = word_converter._get_temp_docx_path(src)
            _make_sample_docx(out)
            return out

        with patch.dict(
            word_converter.convert_doc_to_docx.__globals__,
            {"convert_with_native_word": _fake_native},
        ):
            first = word_converter.convert_doc_to_docx(doc_path)
            self.addCleanup(lambda: first.path.unlink(missing_ok=True))
            # Rename file (different path, identical bytes) -> still hits L2!
            renamed = self.work / "renamed_contract_b.doc"
            doc_path.rename(renamed)
            second = word_converter.convert_doc_to_docx(renamed)
            self.addCleanup(lambda: second.path.unlink(missing_ok=True))

            self.assertEqual(len(calls), 1)
            self.assertNotEqual(first.path, second.path)
            # Returned path must NEVER be inside cache/parse-v1/
            cache_root = default_parse_cache().root.resolve()
            self.assertNotIn(cache_root, second.path.resolve().parents)
            # Clearing L2 must not delete caller's copied temp file
            clear_all_parse_caches()
            self.assertTrue(second.path.is_file())

            # Different option misses cleanly
            third = word_converter.convert_doc_to_docx(renamed, allow_compatibility_fallback=True)
            self.addCleanup(lambda: third.path.unlink(missing_ok=True))
            self.assertEqual(len(calls), 2)

            # Kill switch = 0 always calls converter
            set_parse_cache_enabled(False)
            fourth = word_converter.convert_doc_to_docx(renamed, allow_compatibility_fallback=True)
            self.addCleanup(lambda: fourth.path.unlink(missing_ok=True))
            self.assertEqual(len(calls), 3)

    def test_word_prepared_caches_and_survives_l2_clear(self) -> None:
        docx_path = _make_sample_docx(self.work / "spec.docx")
        first = _prepare_word_source_for_translation(
            docx_path,
            use_native_preprocessing=False,
            allow_doc_fallback=False,
            protect_front_matter=True,
        )
        for p in first.temp_paths:
            p.unlink(missing_ok=True)

        # Warm call hits L2 without calling python-docx Document during prepare
        with patch.object(word_document, "Document", side_effect=AssertionError("should hit L2")) as mocked_doc:
            second = _prepare_word_source_for_translation(
                docx_path,
                use_native_preprocessing=False,
                allow_doc_fallback=False,
                protect_front_matter=True,
            )
            mocked_doc.assert_not_called()
        cache_root = default_parse_cache().root.resolve()
        self.assertNotIn(cache_root, second.path.resolve().parents)
        clear_all_parse_caches()
        self.assertTrue(second.path.is_file())
        for p in second.temp_paths:
            p.unlink(missing_ok=True)

    def test_word_parse_facts_single_open_and_cross_language_hit(self) -> None:
        docx_path = _make_sample_docx(self.work / "report.docx")
        real_doc = word_document.Document
        open_count = 0

        def _counting_doc(*args, **kwargs):
            nonlocal open_count
            open_count += 1
            return real_doc(*args, **kwargs)

        with patch.object(word_document, "Document", side_effect=_counting_doc):
            # Cold scan populates word.parse_facts in a SINGLE Document open!
            scanned_1 = scan_word_path(docx_path)[0]
            self.assertEqual(open_count, 1)

            # Warm scan + extract in en/fr + with/without headers + hidden content -> 0 extra opens!
            scanned_2 = scan_word_path(docx_path)[0]
            self.assertEqual(scanned_1.translatable_count, scanned_2.translatable_count)
            segs_en = extract_word_segments(docx_path, target_lang="en", source_lang="zh")
            segs_fr = extract_word_segments(
                docx_path, target_lang="fr", source_lang="zh", include_headers_footers=True
            )
            hidden = word_document.detect_hidden_word_content(docx_path)
            self.assertEqual(open_count, 1)
            self.assertGreater(len(segs_fr), len(segs_en))
            self.assertIsNotNone(hidden)

            # Clear L1 memory (simulate restart) -> still hits L2 with 0 opens!
            default_parse_cache().clear_memory()
            segs_en_l2 = extract_word_segments(docx_path, target_lang="en", source_lang="zh")
            self.assertEqual(open_count, 1)
            self.assertEqual(segs_en, segs_en_l2)

        # Edit document -> content hash changes -> cache misses cleanly
        doc = Document(str(docx_path))
        doc.add_paragraph("新增的补充条款内容")
        doc.save(str(docx_path))
        segs_edited = extract_word_segments(docx_path, target_lang="en", source_lang="zh")
        self.assertIn("新增的补充条款内容", {s.source for s in segs_edited})

    def test_word_kill_switch_zero_matches_cached_extraction(self) -> None:
        set_parse_cache_enabled(False)
        uncached = extract_word_segments(
            WORD_FIXTURE,
            target_lang="en",
            source_lang="zh",
            protect_front_matter=True,
            include_headers_footers=True,
            revision_mode="translate",
        )
        uncached_hidden = word_document.detect_hidden_word_content(WORD_FIXTURE)
        uncached_fm = word_document.find_word_front_matter_boundary_for_path(WORD_FIXTURE)

        set_parse_cache_enabled(True)
        cached_cold = extract_word_segments(
            WORD_FIXTURE,
            target_lang="en",
            source_lang="zh",
            protect_front_matter=True,
            include_headers_footers=True,
            revision_mode="translate",
        )
        cached_warm = extract_word_segments(
            WORD_FIXTURE,
            target_lang="en",
            source_lang="zh",
            protect_front_matter=True,
            include_headers_footers=True,
            revision_mode="translate",
        )
        cached_hidden = word_document.detect_hidden_word_content(WORD_FIXTURE)
        cached_fm = word_document.find_word_front_matter_boundary_for_path(WORD_FIXTURE)

        self.assertEqual(uncached, cached_cold)
        self.assertEqual(uncached, cached_warm)
        self.assertEqual(uncached_hidden, cached_hidden)
        self.assertEqual(uncached_fm, cached_fm)


class ExcelParseCacheTests(_OfficeCacheBase):
    def test_xls_convert_cached_across_calls_and_renames(self) -> None:
        xls_path = write_password_protected_xls(self.work / "boq_a.xls", encrypted=False)
        calls = 0

        def _fake_convert() -> tuple[Path, str]:
            nonlocal calls
            calls += 1
            out = self.work / f"converted_{calls}.xlsx"
            _make_sample_xlsx(out)
            return out, "libreoffice_conversion"

        p1, mode1 = convert_xls_cached(xls_path, allow_fallback=True, convert_fn=_fake_convert)
        self.addCleanup(lambda: p1.unlink(missing_ok=True))
        self.assertEqual(mode1, "libreoffice_conversion")
        self.assertEqual(calls, 1)

        renamed = self.work / "boq_b_renamed.xls"
        xls_path.rename(renamed)
        p2, mode2 = convert_xls_cached(renamed, allow_fallback=True, convert_fn=_fake_convert)
        self.addCleanup(lambda: p2.unlink(missing_ok=True))
        self.assertEqual(calls, 1)
        self.assertEqual(mode2, "libreoffice_conversion")
        cache_root = default_parse_cache().root.resolve()
        self.assertNotIn(cache_root, p2.resolve().parents)

        # Different allow_fallback misses cleanly
        p3, _ = convert_xls_cached(renamed, allow_fallback=False, convert_fn=_fake_convert)
        self.addCleanup(lambda: p3.unlink(missing_ok=True))
        self.assertEqual(calls, 2)

        # Kill switch = 0 bypasses cache
        set_parse_cache_enabled(False)
        p4, _ = convert_xls_cached(renamed, allow_fallback=True, convert_fn=_fake_convert)
        self.addCleanup(lambda: p4.unlink(missing_ok=True))
        self.assertEqual(calls, 3)

    def test_excel_parse_facts_shared_across_scan_collect_occurrences_and_backfill_toggle(self) -> None:
        xlsx_path = _make_sample_xlsx(self.work / "boq.xlsx")
        from core import openpyxl_compat

        real_load = openpyxl_compat.load_workbook
        load_calls = 0

        def _counting_load(*args, **kwargs):
            nonlocal load_calls
            load_calls += 1
            return real_load(*args, **kwargs)

        with patch.object(openpyxl_compat, "load_workbook", side_effect=_counting_load):
            # Scan populates lightweight scope="scan" in 1 openpyxl pass (no formula pass, no xlsx_*).
            scan1 = scan_excel_sources(xlsx_path)
            self.assertEqual(len(scan1.items), 1)
            self.assertEqual(load_calls, 1)

            # Warm scan hits scope="scan" with 0 extra opens.
            scan2 = scan_excel_sources(xlsx_path)
            self.assertEqual(scan1.items[0].text_cell_count, scan2.items[0].text_cell_count)
            self.assertEqual(scan1.items[0].comment_count, 1)
            self.assertEqual(load_calls, 1)

            # First TaskRunner call populates scope="full" once (formula workbook -> 2 passes).
            texts_on, sheets_on = TaskRunner._collect_texts(
                xlsx_path,
                "boq",
                target_lang="en",
                source_lang="zh",
                formula_display_value_backfill=True,
            )
            full_loads = load_calls
            self.assertGreater(full_loads, 1)

            # Subsequent backfill=False, _count_cell_occurrences, and L2 reload hit scope="full" with 0 opens!
            texts_off, sheets_off = TaskRunner._collect_texts(
                xlsx_path,
                "boq",
                target_lang="fr",
                source_lang="zh",
                formula_display_value_backfill=False,
            )
            occ = TaskRunner._count_cell_occurrences([xlsx_path], {"钢筋混凝土基础施工"})
            self.assertEqual(load_calls, full_loads)
            self.assertEqual(sheets_on, 1)
            self.assertEqual(sheets_off, 1)
            self.assertEqual(occ.get("钢筋混凝土基础施工"), 2)
            self.assertIn("钢筋混凝土基础施工", texts_on)
            self.assertIn("钢筋混凝土基础施工", texts_off)

            # Clear L1 (simulate restart) -> still hits L2 with 0 opens!
            default_parse_cache().clear_memory()
            texts_l2, _ = TaskRunner._collect_texts(
                xlsx_path,
                "boq",
                target_lang="en",
                source_lang="zh",
                formula_display_value_backfill=True,
            )
            self.assertEqual(load_calls, full_loads)
            self.assertEqual(texts_on, texts_l2)

        # Verify kill switch = 0 produces identical results
        set_parse_cache_enabled(False)
        uncached_on, _ = TaskRunner._collect_texts(
            xlsx_path, "boq", target_lang="en", source_lang="zh", formula_display_value_backfill=True
        )
        uncached_off, _ = TaskRunner._collect_texts(
            xlsx_path, "boq", target_lang="fr", source_lang="zh", formula_display_value_backfill=False
        )
        self.assertEqual(set(texts_on), set(uncached_on))
        self.assertEqual(set(texts_off), set(uncached_off))


class PptAndAdapterParseCacheTests(_OfficeCacheBase):
    def test_ppt_conversion_cache_persists_across_release_and_respects_kill_switch(self) -> None:
        ppt_path = _write_encrypted_ppt(self.work / "deck.ppt", encrypted=False)
        calls = 0

        def _fake_convert(src: Path) -> PptConversionResult:
            nonlocal calls
            calls += 1
            out = self.work / f"deck_out_{calls}.pptx"
            shutil.copyfile(PPT_MIXED_FIXTURE, out)
            return PptConversionResult(source=src, path=out, method="PowerPoint")

        cache = PptConversionCache(_fake_convert, persistent=True)
        try:
            first = cache.convert(ppt_path)
            self.assertEqual(calls, 1)
            # release() deletes working temp copy but keeps L2 persistent blob!
            cache.release(ppt_path)
            self.assertFalse(first.path.exists())

            # Re-converting after release + L1 memory clear hits L2!
            default_parse_cache().clear_memory()
            second = cache.convert(ppt_path)
            self.assertEqual(calls, 1)
            self.assertTrue(second.path.is_file())
            cache_root = default_parse_cache().root.resolve()
            self.assertNotIn(cache_root, second.path.resolve().parents)

            # invalidate_disk=True evicts L2 so next convert runs converter again
            cache.release(ppt_path, invalidate_disk=True)
            third = cache.convert(ppt_path)
            self.assertEqual(calls, 2)
            self.assertTrue(third.path.is_file())
        finally:
            cache.cleanup()

        # Kill switch = 0: behaves identically to legacy in-memory-only PptConversionCache
        set_parse_cache_enabled(False)
        calls_off = 0

        def _fake_convert_off(src: Path) -> PptConversionResult:
            nonlocal calls_off
            calls_off += 1
            out = self.work / f"deck_off_{calls_off}.pptx"
            shutil.copyfile(PPT_MIXED_FIXTURE, out)
            return PptConversionResult(source=src, path=out, method="PowerPoint")

        legacy_cache = PptConversionCache(_fake_convert_off, persistent=True)
        try:
            legacy_cache.convert(ppt_path)
            legacy_cache.release(ppt_path)
            legacy_cache.convert(ppt_path)
            self.assertEqual(calls_off, 2)
        finally:
            legacy_cache.cleanup()

    def test_pptx_single_pass_shares_scan_extract_and_slide_titles(self) -> None:
        real_open = pptx_text._open
        open_calls = 0

        def _counting_open(path: Path):
            nonlocal open_calls
            open_calls += 1
            return real_open(path)

        with patch.object(pptx_text, "_open", side_effect=_counting_open):
            scanned_with_notes = pptx_text.scan_file(PPT_MIXED_FIXTURE, translate_notes=True)
            self.assertEqual(open_calls, 1)

            scanned_no_notes = pptx_text.scan_file(PPT_MIXED_FIXTURE, translate_notes=False)
            units_with_notes = pptx_text.extract_units(PPT_MIXED_FIXTURE, translate_notes=True)
            units_no_notes = pptx_text.extract_units(PPT_MIXED_FIXTURE, translate_notes=False)
            titles = pptx_text.slide_titles(PPT_MIXED_FIXTURE)
            self.assertEqual(open_calls, 1)
            self.assertEqual(scanned_with_notes.unit_count, len(units_with_notes))
            self.assertEqual(scanned_no_notes.unit_count, len(units_no_notes))
            self.assertGreater(len(titles), 0)

            # Clear L1 -> L2 still serves everything with 0 zip opens!
            default_parse_cache().clear_memory()
            titles_l2 = pptx_text.slide_titles(PPT_MIXED_FIXTURE)
            self.assertEqual(open_calls, 1)
            self.assertEqual(titles, titles_l2)

        # Verify exact parity with TRANSLATOR_PARSE_CACHE=0
        set_parse_cache_enabled(False)
        self.assertEqual(
            units_with_notes,
            pptx_text.extract_units(PPT_MIXED_FIXTURE, translate_notes=True),
        )
        self.assertEqual(
            units_no_notes,
            pptx_text.extract_units(PPT_MIXED_FIXTURE, translate_notes=False),
        )
        self.assertEqual(titles, pptx_text.slide_titles(PPT_MIXED_FIXTURE))

    def test_generic_adapter_runner_caches_extract_and_skips_read_back(self) -> None:
        src = self.work / "notes.txt"
        src.write_text("第一行工程说明。\n\n第二行安全注意事项。\n", encoding="utf-8")
        host = InProcessAdapterHost(TEXT_ADAPTER_DIR)
        real_extract = host.extract
        extract_calls: list[tuple[Path, dict | None]] = []

        def _counting_extract(path: Path, options=None):
            extract_calls.append((Path(path), dict(options) if options else None))
            return real_extract(path, options)

        from core.text_translation_service import TextTranslationService

        settings = AppSettings(
            target_lang="fr",
            source_lang="zh",
            engine=EngineSettings(provider="openai", model="fake"),
        )
        service = TextTranslationService(
            settings,
            surface_key="ext:text",
            rate_surface="word",
            target_lang="fr",
            source_lang="zh",
        )

        with (
            patch.object(host, "extract", side_effect=_counting_extract),
            patch("core.engine_dispatcher.build_role_engine", return_value=_DeterministicFakeEngine()),
            patch("core.tm_manager.lookup_batch", return_value={}),
            patch("core.tm_manager.insert_batch", return_value=0),
        ):
            for idx, (target_lang, bilingual) in enumerate((("fr", False), ("fr", True), ("en", False))):
                out_dir = self.work / f"text_out_{idx}"
                runner = AdapterTaskRunner(
                    [_item(src)],
                    host=host,
                    service=service,
                    source_root=self.work,
                    output_dir=out_dir,
                    target_lang=target_lang,
                    source_lang="zh",
                    bilingual=bilingual,
                    label="文本",
                )
                runner.start()
                messages = _drain(runner, timeout=60)
                done = next(m for m in messages if isinstance(m, DoneMsg))
                self.assertTrue(done.file_results[0]["success"])

        # Switching to bilingual (write-only option) hits the cache; a new target language
        # does not, since extract may depend on it (adapter protocol). Post-write readback
        # calls (_read_back=True) ran directly on each output without polluting cache.
        source_extracts = [
            call for call in extract_calls if not (call[1] and call[1].get("_read_back"))
        ]
        self.assertEqual([c[1].get("target_lang") for c in source_extracts if c[1]], ["fr", "en"])


class CacheKeyCoverageTests(_OfficeCacheBase):
    """Cache keys change with the app version, the parsing code and the target language."""

    _CODE_LISTS = (
        "WORD_CONV_CODE",
        "WORD_PREP_CODE",
        "WORD_PARSE_CODE",
        "XLS_CONV_CODE",
        "EXCEL_PARSE_CODE",
        "PPT_CONV_CODE",
        "PPTX_PARSE_CODE",
    )

    def _fake_repo(self) -> Path:
        from core import office_parse_cache as opc

        root = self.work / "repo"
        rels = {rel for name in self._CODE_LISTS for rel in getattr(opc, name)}
        for rel in rels:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / rel, root / rel)
        shutil.copytree(REPO_ROOT / opc.ADAPTER_SDK_DIR, root / opc.ADAPTER_SDK_DIR, dirs_exist_ok=True)
        self.enterContext(patch.object(opc, "_REPO_ROOT", root))
        return root

    def test_listed_code_files_exist(self) -> None:
        from core import office_parse_cache as opc

        for name in self._CODE_LISTS:
            for rel in getattr(opc, name):
                self.assertTrue((REPO_ROOT / rel).is_file(), f"{name}: {rel}")
        self.assertTrue((REPO_ROOT / opc.ADAPTER_SDK_DIR / "text_file.py").is_file())

    def test_every_parser_ver_includes_app_version(self) -> None:
        from core import office_parse_cache as opc

        funcs = [
            opc.word_converter_parser_ver,
            opc.word_prepared_parser_ver,
            opc.word_parse_parser_ver,
            opc.xls_converter_parser_ver,
            opc.excel_parse_parser_ver,
            opc.ppt_converter_parser_ver,
            opc.pptx_parse_parser_ver,
            lambda: opc.adapter_parse_parser_ver("text", "1.0.0", TEXT_ADAPTER_DIR),
        ]
        before = [fn() for fn in funcs]
        with patch("core.parse_cache.APP_VERSION", "999.0.0"):
            after = [fn() for fn in funcs]
        for old, new in zip(before, after, strict=True):
            self.assertNotEqual(old, new)
            self.assertIn("app=999.0.0", new)

    def test_editing_extraction_code_changes_parser_ver(self) -> None:
        from core import office_parse_cache as opc

        root = self._fake_repo()
        cases = [
            (opc.word_parse_parser_ver, "core/word_revisions.py"),
            (opc.word_prepared_parser_ver, "core/word_layout_fixes.py"),
            (opc.excel_parse_parser_ver, "core/xlsx_embedded_text.py"),
            (opc.pptx_parse_parser_ver, "core/pptx_text.py"),
            (opc.pptx_parse_parser_ver, "core/pptx_charts.py"),
            (opc.xls_converter_parser_ver, "core/xls_converter.py"),
        ]
        for fn, rel in cases:
            before = fn()
            with (root / rel).open("a", encoding="utf-8") as handle:
                handle.write("\n# changed extraction rule\n")
            self.assertNotEqual(before, fn(), rel)

    def test_pptx_facts_rebuild_after_pptx_text_changes(self) -> None:
        from core import office_parse_cache as opc

        root = self._fake_repo()
        src = self.work / "deck.pptx"
        shutil.copyfile(PPT_MIXED_FIXTURE, src)
        builds: list[int] = []

        def _builder() -> dict:
            builds.append(1)
            return {"schema": opc.PPTX_FACTS_SCHEMA, "units": []}

        opc.get_or_build_pptx_parse_facts(src, builder=_builder)
        opc.get_or_build_pptx_parse_facts(src, builder=_builder)
        self.assertEqual(len(builds), 1)
        with (root / "core" / "pptx_text.py").open("a", encoding="utf-8") as handle:
            handle.write("\n# changed extraction rule\n")
        opc.get_or_build_pptx_parse_facts(src, builder=_builder)
        self.assertEqual(len(builds), 2)

    def test_adapter_key_covers_whole_folder_and_sdk(self) -> None:
        from core import office_parse_cache as opc

        root = self._fake_repo()
        adapter_dir = self.work / "ext"
        (adapter_dir / "samples").mkdir(parents=True)
        (adapter_dir / "adapter.py").write_text("from .helper import run\n", encoding="utf-8")
        (adapter_dir / "helper.py").write_text("def run():\n    return 1\n", encoding="utf-8")

        def ver() -> str:
            return opc.adapter_parse_parser_ver("ext", "1.0.0", adapter_dir)

        base = ver()
        (adapter_dir / "samples" / "demo.txt").write_text("sample", encoding="utf-8")
        self.assertEqual(base, ver())
        (adapter_dir / "helper.py").write_text("def run():\n    return 2\n", encoding="utf-8")
        after_helper = ver()
        self.assertNotEqual(base, after_helper)
        with (root / opc.ADAPTER_SDK_DIR / "text_file.py").open("a", encoding="utf-8") as handle:
            handle.write("\n# changed encoding detection\n")
        self.assertNotEqual(after_helper, ver())

    def test_adapter_extract_key_keeps_target_lang(self) -> None:
        from core import office_parse_cache as opc

        # Generic layer only strips protocol-level write-only keys (bilingual, _read_back);
        # format-specific keys like layout_mode/spacing are kept unless declared via extra_write_only.
        self.assertEqual(
            opc.filter_adapter_extract_options(
                {"target_lang": "fr", "bilingual": True, "_read_back": True, "layout_mode": "fit", "spacing": 1}
            ),
            {"target_lang": "fr", "layout_mode": "fit", "spacing": 1},
        )
        self.assertEqual(
            opc.filter_adapter_extract_options(
                {"target_lang": "fr", "bilingual": True, "layout_mode": "fit", "spacing": 1},
                extra_write_only=("layout_mode", "spacing"),
            ),
            {"target_lang": "fr"},
        )
        src = self.work / "notes.txt"
        src.write_text("第一行。\n", encoding="utf-8")
        builds: list[str] = []

        def _extract(lang: str, bilingual: bool) -> list:
            return opc.get_or_build_adapter_extract_facts(
                src,
                manifest_id="text",
                manifest_version="1.0.0",
                adapter_dir=TEXT_ADAPTER_DIR,
                options={"target_lang": lang, "bilingual": bilingual},
                builder=lambda: builds.append(lang) or [],
            )

        _extract("fr", False)
        _extract("fr", True)
        _extract("en", False)
        self.assertEqual(builds, ["fr", "en"])


class DegradedConversionNotCachedTests(_OfficeCacheBase):
    """A fallback conversion after a failure is never stored; the next run retries."""

    def test_doc_libreoffice_fallback_is_not_cached(self) -> None:
        doc_path = _write_encrypted_doc(self.work / "contract.doc", encrypted=False)
        native_ok = False
        calls: list[str] = []

        def _fake_native(src: Path) -> Path:
            calls.append("word")
            if not native_ok:
                raise RuntimeError("Word busy")
            return _make_sample_docx(word_converter._get_temp_docx_path(src))

        def _fake_lo(src: Path) -> Path:
            calls.append("lo")
            return _make_sample_docx(word_converter._get_temp_docx_path(src))

        with patch.dict(
            word_converter.convert_doc_to_docx.__globals__,
            {"convert_with_native_word": _fake_native, "convert_with_libreoffice": _fake_lo},
        ):
            for _ in range(2):
                res = word_converter.convert_doc_to_docx(doc_path, allow_compatibility_fallback=True)
                self.addCleanup(res.path.unlink, missing_ok=True)
                self.assertEqual(res.fidelity, "compatibility")
                self.assertTrue(res.fallback_messages)
            self.assertEqual(calls, ["word", "lo", "word", "lo"])
            native_ok = True
            for _ in range(2):
                res = word_converter.convert_doc_to_docx(doc_path, allow_compatibility_fallback=True)
                self.addCleanup(res.path.unlink, missing_ok=True)
                self.assertEqual(res.fidelity, "high_fidelity")
            self.assertEqual(calls, ["word", "lo", "word", "lo", "word"])

    def test_ppt_fallback_is_not_cached(self) -> None:
        ppt_path = _write_encrypted_ppt(self.work / "deck.ppt", encrypted=False)
        calls = 0

        def _fake_convert(src: Path) -> PptConversionResult:
            nonlocal calls
            calls += 1
            out = self.work / f"deck_out_{calls}.pptx"
            shutil.copyfile(PPT_MIXED_FIXTURE, out)
            return PptConversionResult(
                source=src,
                path=out,
                method="LibreOffice",
                fallback_messages=["PowerPoint：暂时无响应"],
                fidelity="compatibility",
            )

        cache = PptConversionCache(_fake_convert, persistent=True)
        try:
            first = cache.convert(ppt_path)
            self.assertEqual(first.fallback_messages, ["PowerPoint：暂时无响应"])
            cache.release(ppt_path)
            default_parse_cache().clear_memory()
            second = cache.convert(ppt_path)
            self.assertEqual(calls, 2)
            self.assertEqual(second.fallback_messages, ["PowerPoint：暂时无响应"])
        finally:
            cache.cleanup()

    def test_xls_values_only_fallback_is_not_cached_and_old_entry_ignored(self) -> None:
        from core import office_parse_cache as opc

        xls_path = write_password_protected_xls(self.work / "boq.xls", encrypted=False)
        calls = 0

        def _fake_convert() -> tuple[Path, str]:
            nonlocal calls
            calls += 1
            out = self.work / f"converted_{calls}.xlsx"
            _make_sample_xlsx(out)
            return out, "compatibility_fallback"

        for _ in range(2):
            out, mode = convert_xls_cached(xls_path, allow_fallback=True, convert_fn=_fake_convert)
            self.assertEqual(mode, "compatibility_fallback")
        self.assertEqual(calls, 2)

        # An entry stored by an older build (before this rule) is not reused.
        opc.get_or_build_converted_file(
            xls_path,
            namespace=opc.NS_EXCEL_XLS_CONVERT,
            meta_namespace=opc.NS_EXCEL_XLS_CONVERT_META,
            ext="xlsx",
            parser_ver=opc.xls_converter_parser_ver(),
            opts={"allow_fallback": True},
            dest_factory=lambda: self.work / "planted_copy.xlsx",
            builder=lambda: (_make_sample_xlsx(self.work / "planted.xlsx"), {"schema": 1, "conversion_mode": "compatibility_fallback"}),
            validator=opc.is_valid_zip_file,
        )
        convert_xls_cached(xls_path, allow_fallback=True, convert_fn=_fake_convert)
        self.assertEqual(calls, 3)

    def test_task_runner_repeats_values_only_warning_with_cache_on(self) -> None:
        from core import xls_converter
        from core.task_runner_messages import LogMsg
        from tests.test_phase4_excel_contracts import (
            ExcelTaskRunnerContractTests,
            _PreflightEngine,
            _done_message,
            _settings,
        )

        legacy = write_password_protected_xls(self.work / "legacy.xls", encrypted=False)
        converted = self.work / "converted.xlsx"

        def _fallback(_src: Path) -> Path:
            _make_sample_xlsx(converted)
            return converted

        for run in range(2):
            with ExitStack() as stack:
                ExcelTaskRunnerContractTests._run_patches(
                    self,  # type: ignore[arg-type]
                    stack,
                    root=self.work,
                    engine=_PreflightEngine(),
                    texts_by_path={converted: ["施工内容"]},
                )
                stack.enter_context(
                    patch(
                        "core.xls_converter.convert_with_libreoffice",
                        side_effect=xls_converter.LibreOfficeConversionError("模拟转换失败"),
                    )
                )
                stack.enter_context(patch("core.xls_converter.convert_with_fallback", side_effect=_fallback))
                runner = TaskRunner(
                    [FileItem(path=legacy, name="legacy", size_kb=1.0)],
                    _settings(),
                    source_root=self.work,
                    allow_xls_fallback=True,
                )
                runner._run()
            warns = [
                m.message
                for m in list(runner._queue.queue)
                if isinstance(m, LogMsg) and m.level == "WARN" and "只保留计算结果" in m.message
            ]
            self.assertEqual(len(warns), 1, f"run {run}")
            self.assertEqual(_done_message(runner).file_results[0]["conversion_mode"], "compatibility_fallback")


class EndToEndByteIdenticalTests(_OfficeCacheBase):
    """Fake-model end-to-end Word / Excel / PPT output equivalence (cache=0 vs cold vs warm)."""

    def _run_word(self, source: Path, out_dir: Path) -> Path:
        settings = AppSettings(
            target_lang="fr",
            source_lang="zh",
            engine=EngineSettings(provider="openai", model="fake"),
        )
        engine = _DeterministicFakeEngine()
        runner = WordTaskRunner(
            [WordFileItem(path=source, name=source.stem, size_kb=source.stat().st_size / 1024)],
            settings,
            source_root=source.parent,
            batch_output_dir=str(out_dir),
            source_lang="zh",
            protect_front_matter=True,
            translate_headers_footers=True,
        )
        with ExitStack() as stack:
            stack.enter_context(
                patch("core.word_task_runner.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
            )
            stack.enter_context(patch("core.word_task_runner.build_engine", return_value=engine))
            stack.enter_context(patch("core.word_task_runner.resolve_effective_model_config", return_value=object()))
            stack.enter_context(patch("core.word_task_runner.resolve_surface_rate", side_effect=pinned_surface_rate()))
            stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}))
            stack.enter_context(patch("core.word_task_runner.tm_manager.insert_batch", return_value=0))
            runner._run()
        messages = []
        while True:
            msg = runner.get_message(timeout=0.05)
            if msg is None:
                break
            messages.append(msg)
        done = next(m for m in messages if isinstance(m, DoneMsg))
        self.assertTrue(done.file_results[0]["success"], done.file_results[0])
        out_val = done.file_results[0].get("output_path") or done.file_results[0]["output"]
        return Path(out_val)

    def _run_excel(self, source: Path, out_dir: Path) -> Path:
        settings = AppSettings(
            target_lang="fr",
            source_lang="zh",
            engine=EngineSettings(provider="openai", model="fake"),
        )
        engine = _DeterministicFakeEngine()
        runner = TaskRunner(
            [FileItem(path=source, name=source.stem, size_kb=source.stat().st_size / 1024)],
            settings,
            source_root=source.parent,
            batch_output_dir=str(out_dir),
            source_lang="zh",
        )
        with ExitStack() as stack:
            stack.enter_context(
                patch("core.task_runner.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
            )
            stack.enter_context(patch("core.task_runner.build_engine", return_value=engine))
            stack.enter_context(patch("core.task_runner.resolve_effective_model_config", return_value=object()))
            stack.enter_context(patch("core.task_runner.resolve_surface_rate", side_effect=pinned_surface_rate()))
            stack.enter_context(patch("core.task_runner.tm_manager.lookup_batch", return_value={}))
            stack.enter_context(patch("core.task_runner.tm_manager.insert_batch", return_value=0))
            runner._run()
        messages = []
        while True:
            msg = runner.get_message(timeout=0.05)
            if msg is None:
                break
            messages.append(msg)
        done = next(m for m in messages if isinstance(m, DoneMsg))
        self.assertTrue(done.file_results[0]["success"], done.file_results[0])
        return Path(done.file_results[0]["output_path"])

    def _run_ppt(self, source: Path, out_dir: Path) -> Path:
        manifest = load_manifest(PPTX_ADAPTER_DIR)
        host = InProcessAdapterHost(PPTX_ADAPTER_DIR, manifest)
        surface = AdapterSurface(manifest, host)
        settings = AppSettings(
            target_lang="fr",
            source_lang="zh",
            engine=EngineSettings(provider="openai", model="fake"),
            extensions={"pptx": ExtensionSettings(bilingual=True, options={"translate_notes": True})},
        )
        req = RunnerRequest(
            files=[_item(source)],
            settings=settings,
            source_root=source.parent,
            options=TaskOptions(batch_output_dir=str(out_dir)),
            source_lang="zh",
            key_overrides={},
        )
        with ExitStack() as stack:
            stack.enter_context(
                patch("core.engine_dispatcher.build_role_engine", return_value=_DeterministicFakeEngine())
            )
            stack.enter_context(patch("core.tm_manager.lookup_batch", return_value={}))
            stack.enter_context(patch("core.tm_manager.insert_batch", return_value=0))
            runner = surface.build_runner(req)
            runner.start()
            messages = _drain(runner, timeout=60)
        done = next(m for m in messages if isinstance(m, DoneMsg))
        self.assertTrue(done.file_results[0]["success"], done.file_results[0])
        return Path(done.file_results[0]["output_path"])

    def test_word_fixture_byte_identical_off_vs_cold_vs_warm(self) -> None:
        set_parse_cache_enabled(False)
        out_off = self._run_word(WORD_FIXTURE, self.work / "word_off")

        set_parse_cache_enabled(True)
        clear_all_parse_caches()
        out_cold = self._run_word(WORD_FIXTURE, self.work / "word_cold")

        # Warm from L1 + L2
        out_warm_l1 = self._run_word(WORD_FIXTURE, self.work / "word_warm_l1")

        # Warm from L2 only (simulate process restart)
        default_parse_cache().clear_memory()
        out_warm_l2 = self._run_word(WORD_FIXTURE, self.work / "word_warm_l2")

        expected = _ooxml_parts(out_off)
        self.assertEqual(expected, _ooxml_parts(out_cold))
        self.assertEqual(expected, _ooxml_parts(out_warm_l1))
        self.assertEqual(expected, _ooxml_parts(out_warm_l2))

    def test_excel_fixture_byte_identical_off_vs_cold_vs_warm(self) -> None:
        set_parse_cache_enabled(False)
        out_off = self._run_excel(EXCEL_FIXTURE, self.work / "excel_off")

        set_parse_cache_enabled(True)
        clear_all_parse_caches()
        out_cold = self._run_excel(EXCEL_FIXTURE, self.work / "excel_cold")
        out_warm_l1 = self._run_excel(EXCEL_FIXTURE, self.work / "excel_warm_l1")
        default_parse_cache().clear_memory()
        out_warm_l2 = self._run_excel(EXCEL_FIXTURE, self.work / "excel_warm_l2")

        expected = _ooxml_parts(out_off)
        self.assertEqual(expected, _ooxml_parts(out_cold))
        self.assertEqual(expected, _ooxml_parts(out_warm_l1))
        self.assertEqual(expected, _ooxml_parts(out_warm_l2))

    def test_ppt_fixtures_byte_identical_off_vs_cold_vs_warm(self) -> None:
        for name, fixture in (("mixed", PPT_MIXED_FIXTURE), ("graphics", PPT_GRAPHICS_FIXTURE)):
            with self.subTest(fixture=name):
                set_parse_cache_enabled(False)
                out_off = self._run_ppt(fixture, self.work / f"ppt_{name}_off")

                set_parse_cache_enabled(True)
                clear_all_parse_caches()
                out_cold = self._run_ppt(fixture, self.work / f"ppt_{name}_cold")
                out_warm_l1 = self._run_ppt(fixture, self.work / f"ppt_{name}_warm_l1")
                default_parse_cache().clear_memory()
                out_warm_l2 = self._run_ppt(fixture, self.work / f"ppt_{name}_warm_l2")

                expected = _ooxml_parts(out_off)
                self.assertEqual(expected, _ooxml_parts(out_cold))
                self.assertEqual(expected, _ooxml_parts(out_warm_l1))
                self.assertEqual(expected, _ooxml_parts(out_warm_l2))

    def test_cache_off_skips_encryption_probe_libreoffice_probe_and_host_wrapper(self) -> None:
        """TRANSLATOR_PARSE_CACHE=0 takes main's path: no extra probes or wrappers (#706 M5)."""
        from core import office_parse_cache as opc
        from core.adapter_runner import AdapterTaskRunner, _RunnerShell

        set_parse_cache_enabled(False)
        probe = patch.object(opc, "is_password_protected_office_file", side_effect=AssertionError("probe"))
        lo_probe = patch.object(opc, "ppt_converter_parser_ver", side_effect=AssertionError("lo probe"))
        wrapper = patch("core.adapter_parse_cache.CachedAdapterHost", side_effect=AssertionError("wrapper"))
        with probe as probe_mock, lo_probe as lo_mock, wrapper as wrapper_mock:
            self.assertTrue(opc.disk_cache_allowed(WORD_FIXTURE))
            self._run_word(WORD_FIXTURE, self.work / "word_off")
            self._run_excel(EXCEL_FIXTURE, self.work / "excel_off")
            self._run_ppt(PPT_MIXED_FIXTURE, self.work / "ppt_off")
            ppt_path = _write_encrypted_ppt(self.work / "deck.ppt", encrypted=False)
            PptConversionCache(lambda _src: None, persistent=True).release(ppt_path, invalidate_disk=True)
        probe_mock.assert_not_called()
        lo_mock.assert_not_called()
        wrapper_mock.assert_not_called()

        host = InProcessAdapterHost(TEXT_ADAPTER_DIR)
        runner = AdapterTaskRunner(
            [], host=host, service=None, source_root=self.work, output_dir=self.work, target_lang="fr"
        )
        self.assertIs(_RunnerShell(runner).host, host)
        set_parse_cache_enabled(True)
        self.assertIsNot(_RunnerShell(runner).host, host)

    def test_cache_on_still_probes_encryption(self) -> None:
        from core import office_parse_cache as opc

        with patch.object(opc, "is_password_protected_office_file", return_value=True) as probe:
            self.assertFalse(opc.disk_cache_allowed(WORD_FIXTURE))
        probe.assert_called_once_with(WORD_FIXTURE)

    def test_review_edit_rewrite_replay_identical_with_parse_cache(self) -> None:
        """Review-edit rewrite replays identically with cache=0 vs cache=1."""
        from dataclasses import asdict

        from core.review_edit import ledger as review_ledger
        from core.review_edit import record as review_record
        from core.review_edit import rewrite as review_rewrite
        from core.review_edit import store as review_store

        source = _make_sample_docx(self.work / "replay_doc.docx")
        engine = _DeterministicFakeEngine()
        settings = AppSettings(
            target_lang="fr",
            source_lang="zh",
            engine=EngineSettings(provider="openai", model="fake"),
        )

        def _run_and_rewrite(tag: str, *, cache_on: bool) -> dict[str, bytes]:
            set_parse_cache_enabled(cache_on)
            if cache_on:
                clear_all_parse_caches()
            out_dir = self.work / f"replay_{tag}"
            out_dir.mkdir()
            task_id = f"task_{tag}"
            file_item = WordFileItem(
                path=source, name=source.stem, size_kb=source.stat().st_size / 1024
            )
            options = TaskOptions(batch_output_dir=str(out_dir))
            recorder = review_record.Recorder(
                task_id=task_id,
                request={
                    "surface": "word",
                    "settings": settings,
                    "source_root": str(source.parent),
                    "options": options,
                    "source_lang": "zh",
                },
            )

            def _build_word_runner(**kw):
                opts = kw["options"]
                return WordTaskRunner(
                    kw["files"],
                    kw["settings"],
                    source_root=kw["source_root"],
                    batch_output_dir=opts.batch_output_dir,
                    source_lang=kw["source_lang"],
                    protect_front_matter=True,
                    translate_headers_footers=True,
                )

            with ExitStack() as stack:
                stack.enter_context(
                    patch("core.word_task_runner.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
                )
                stack.enter_context(patch("core.word_task_runner.build_engine", return_value=engine))
                stack.enter_context(patch("core.word_task_runner.resolve_effective_model_config", return_value=object()))
                stack.enter_context(patch("core.word_task_runner.resolve_surface_rate", side_effect=pinned_surface_rate()))
                stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}))
                stack.enter_context(patch("core.word_task_runner.tm_manager.insert_batch", return_value=0))

                runner = _build_word_runner(
                    files=[file_item],
                    settings=settings,
                    source_root=source.parent,
                    options=options,
                    source_lang="zh",
                )
                runner.review_recorder = recorder
                runner.start()
                msgs = _drain(runner, timeout=60)
                done = next(m for m in msgs if isinstance(m, DoneMsg))
                review_ledger.save(
                    recorder,
                    task_id=task_id,
                    state="completed",
                    result=asdict(done),
                    files=[file_item],
                    request=recorder.request,
                )

                ledger = review_store.load_ledger(task_id)
                self.assertIsNotNone(ledger)
                assert ledger is not None
                first_file = ledger["files"][0]
                first_row = first_file["rows"][0]
                review_store.save_edits(
                    task_id,
                    {str(first_file["key"]): {str(first_row["key"]): "Edition manuelle finale"}},
                )

                outcome = review_rewrite.rewrite(task_id, build_runner=_build_word_runner)
                self.assertEqual(len(outcome.written), 1)
                return _ooxml_parts(Path(first_file["output_path"]))

        parts_off = _run_and_rewrite("off", cache_on=False)
        parts_on = _run_and_rewrite("on", cache_on=True)
        self.assertEqual(parts_off, parts_on)

    def test_encrypted_office_l1_facts_released_after_task_scope(self) -> None:
        """Encrypted / disk-denied Office facts share L1 inside task_scope() and vanish on exit."""
        from core import office_parse_cache as opc
        from core.parse_cache import task_scope

        src = _make_sample_docx(self.work / "confidential.docx")
        cache = default_parse_cache()
        cache.clear_all()
        builds = 0

        def _build() -> dict:
            nonlocal builds
            builds += 1
            return {"schema": opc.WORD_FACTS_SCHEMA, "scan_stats": {"paragraph_count": 1}}

        # Outside task_scope(): disk-denied entry is never retained in L1 or L2.
        opc.get_or_build_word_parse_facts(src, builder=_build, allow_disk_cache=False)
        self.assertEqual(_l2_total_bytes(cache.root), 0)
        self.assertEqual(cache.memory.stats()["light_entries"], 0)

        # Inside task_scope(): reused within the task, then wiped when the task finishes.
        with task_scope():
            opc.get_or_build_word_parse_facts(src, builder=_build, allow_disk_cache=False)
            opc.get_or_build_word_parse_facts(src, builder=_build, allow_disk_cache=False)
            self.assertEqual(builds, 2)
            self.assertEqual(cache.memory.stats()["light_entries"], 1)
            self.assertEqual(_l2_total_bytes(cache.root), 0)

        self.assertEqual(cache.memory.stats()["light_entries"], 0)
        self.assertEqual(_l2_total_bytes(cache.root), 0)
        opc.get_or_build_word_parse_facts(src, builder=_build, allow_disk_cache=False)
        self.assertEqual(builds, 3)

    def test_entrypoints_do_not_call_parse_cache_enabled(self) -> None:
        """Switch checks live in parse_cache / office_parse_cache, never in parser/runner entrypoints."""
        entrypoints = (
            "adapters/pptx/adapter.py",
            "core/adapter_runner.py",
            "core/file_scanner.py",
            "core/ppt_converter.py",
            "core/pptx_text.py",
            "core/task_runner.py",
            "core/word_converter.py",
            "core/word_document.py",
            "core/word_task_runner.py",
            "core/xls_converter.py",
        )
        for rel in entrypoints:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("parse_cache_enabled", text, rel)


class RecheckBatch2RegressionTests(_OfficeCacheBase):
    """Regressions for PR #706 recheck items 3, 4, and 5."""

    def test_word_prepared_and_xls_convert_heal_same_size_corrupt_pk_blobs_and_missing_core_part(self) -> None:
        from openpyxl import load_workbook

        cache = default_parse_cache()
        src_docx = _make_sample_docx(self.work / "heal_prep.docx")

        # 1) word.prepared: populate, corrupt blob with same-size PK\x03\x04 + garbage -> must heal.
        prep1 = _prepare_word_source_for_translation(
            src_docx, use_native_preprocessing=False, protect_front_matter=True
        )
        for t in prep1.temp_paths:
            self.addCleanup(lambda p=t: p.unlink(missing_ok=True))
        blobs = sorted(cache.root.rglob("*.docx"))
        self.assertEqual(len(blobs), 1)
        good_bytes = blobs[0].read_bytes()
        blobs[0].write_bytes(b"PK\x03\x04" + b"X" * (len(good_bytes) - 4))
        cache.clear_memory()

        prep2 = _prepare_word_source_for_translation(
            src_docx, use_native_preprocessing=False, protect_front_matter=True
        )
        for t in prep2.temp_paths:
            self.addCleanup(lambda p=t: p.unlink(missing_ok=True))
        reopened = Document(str(prep2.path))
        self.assertGreater(len(reopened.paragraphs), 0)
        # Valid zip missing word/document.xml must also be rejected and rebuilt.
        blobs = sorted(cache.root.rglob("*.docx"))
        self.assertEqual(len(blobs), 1)
        with zipfile.ZipFile(blobs[0], "w") as zf:
            zf.writestr("not_word.txt", b"wrong member")
        cache.clear_memory()
        prep3 = _prepare_word_source_for_translation(
            src_docx, use_native_preprocessing=False, protect_front_matter=True
        )
        for t in prep3.temp_paths:
            self.addCleanup(lambda p=t: p.unlink(missing_ok=True))
        self.assertGreater(len(Document(str(prep3.path)).paragraphs), 0)

        # 2) excel.xls_convert: same-size PK\x03\x04 + garbage & missing xl/workbook.xml -> must rebuild.
        cache.clear_all()
        xls_path = write_password_protected_xls(self.work / "heal_boq.xls", encrypted=False)
        calls = 0

        def _fake_xls_convert() -> tuple[Path, str]:
            nonlocal calls
            calls += 1
            out = self.work / f"heal_boq_{calls}.xlsx"
            _make_sample_xlsx(out)
            return out, "libreoffice"

        out1, mode1 = convert_xls_cached(xls_path, allow_fallback=True, convert_fn=_fake_xls_convert)
        self.assertEqual(calls, 1)
        self.assertEqual(mode1, "libreoffice")
        self.assertTrue(out1.is_file())

        xlsx_blobs = sorted(cache.root.rglob("*.xlsx"))
        self.assertEqual(len(xlsx_blobs), 1)
        good_xlsx = xlsx_blobs[0].read_bytes()
        xlsx_blobs[0].write_bytes(b"PK\x03\x04" + b"X" * (len(good_xlsx) - 4))
        cache.clear_memory()

        out2, mode2 = convert_xls_cached(xls_path, allow_fallback=True, convert_fn=_fake_xls_convert)
        self.assertEqual(calls, 2)
        self.assertEqual(mode2, "libreoffice")
        wb = load_workbook(str(out2), read_only=True)
        try:
            self.assertIn("工程清单", wb.sheetnames)
        finally:
            wb.close()

        # Valid zip missing xl/workbook.xml must also be rejected and rebuilt.
        xlsx_blobs = sorted(cache.root.rglob("*.xlsx"))
        self.assertEqual(len(xlsx_blobs), 1)
        with zipfile.ZipFile(xlsx_blobs[0], "w") as zf:
            zf.writestr("not_excel.txt", b"wrong member")
        cache.clear_memory()
        out3, _mode3 = convert_xls_cached(xls_path, allow_fallback=True, convert_fn=_fake_xls_convert)
        self.assertEqual(calls, 3)
        wb3 = load_workbook(str(out3), read_only=True)
        try:
            self.assertIn("工程清单", wb3.sheetnames)
        finally:
            wb3.close()

    def test_conversion_caches_treat_non_dict_and_corrupt_meta_as_miss_without_crashing(self) -> None:
        cache = default_parse_cache()

        def _corrupt_meta(meta_ns: str, payload: object) -> None:
            db_path = cache.root / "index.db"
            with sqlite3.connect(str(db_path)) as conn:
                rows = conn.execute(
                    "SELECT cache_key FROM cache_entries WHERE namespace = ?", (meta_ns,)
                ).fetchall()
            self.assertEqual(len(rows), 1, f"expected 1 meta entry for {meta_ns}")
            cache.put_json(rows[0][0], payload, namespace=meta_ns)
            cache.clear_memory()

        # 1) word.doc_convert
        doc_path = _write_encrypted_doc(self.work / "meta_test.doc", encrypted=False)
        doc_calls = 0

        def _fake_doc(src: Path) -> Path:
            nonlocal doc_calls
            doc_calls += 1
            out = word_converter._get_temp_docx_path(src)
            _make_sample_docx(out)
            return out

        with patch.dict(
            word_converter.convert_doc_to_docx.__globals__,
            {"convert_with_native_word": _fake_doc},
        ):
            r1 = word_converter.convert_doc_to_docx(doc_path)
            self.addCleanup(lambda: r1.path.unlink(missing_ok=True))
            self.assertEqual(doc_calls, 1)
            _corrupt_meta("word.doc_convert.meta", ["not", "a", "dict"])
            r2 = word_converter.convert_doc_to_docx(doc_path)
            self.addCleanup(lambda: r2.path.unlink(missing_ok=True))
            self.assertEqual(doc_calls, 2)
            self.assertTrue(r2.path.is_file())

        # 2) word.prepared
        src_docx = _make_sample_docx(self.work / "meta_prep.docx")
        p1 = _prepare_word_source_for_translation(
            src_docx, use_native_preprocessing=False, protect_front_matter=False
        )
        for t in p1.temp_paths:
            self.addCleanup(lambda p=t: p.unlink(missing_ok=True))
        _corrupt_meta("word.prepared.meta", {"schema": 1})  # missing required stats keys
        p2 = _prepare_word_source_for_translation(
            src_docx, use_native_preprocessing=False, protect_front_matter=False
        )
        for t in p2.temp_paths:
            self.addCleanup(lambda p=t: p.unlink(missing_ok=True))
        self.assertGreater(len(Document(str(p2.path)).paragraphs), 0)

        # 3) excel.xls_convert
        xls_path = write_password_protected_xls(self.work / "meta_boq.xls", encrypted=False)
        xls_calls = 0

        def _fake_xls() -> tuple[Path, str]:
            nonlocal xls_calls
            xls_calls += 1
            out = self.work / f"meta_xls_{xls_calls}.xlsx"
            _make_sample_xlsx(out)
            return out, "libreoffice"

        convert_xls_cached(xls_path, allow_fallback=True, convert_fn=_fake_xls)
        self.assertEqual(xls_calls, 1)
        _corrupt_meta("excel.xls_convert.meta", ["bad-list"])
        _out2, mode2 = convert_xls_cached(xls_path, allow_fallback=True, convert_fn=_fake_xls)
        self.assertEqual(xls_calls, 2)
        self.assertEqual(mode2, "libreoffice")

        # 4) ppt.ppt_convert
        ppt_path = _write_encrypted_ppt(self.work / "meta_deck.ppt", encrypted=False)
        ppt_calls = 0

        def _fake_ppt(src: Path) -> PptConversionResult:
            nonlocal ppt_calls
            ppt_calls += 1
            out = self.work / f"meta_ppt_{ppt_calls}.pptx"
            shutil.copyfile(PPT_MIXED_FIXTURE, out)
            return PptConversionResult(source=src, path=out, method="PowerPoint")

        ppt_cache = PptConversionCache(_fake_ppt, persistent=True)
        try:
            ppt_cache.convert(ppt_path)
            self.assertEqual(ppt_calls, 1)
            ppt_cache.release(ppt_path)
            _corrupt_meta("ppt.ppt_convert.meta", "bad-string")
            res_ppt = ppt_cache.convert(ppt_path)
            self.assertEqual(ppt_calls, 2)
            self.assertTrue(res_ppt.path.is_file())
        finally:
            ppt_cache.cleanup()

    def test_adapter_cache_keys_separate_extensions_for_txt_md_and_srt_vtt(self) -> None:
        from core.adapter_parse_cache import CachedAdapterHost

        # 1) Same bytes as .txt and .md must NOT collide, and .md must translate identically to cache=0.
        md_content = (
            "# 第一章 桥梁工程总则\n\n"
            "- 钢筋混凝土基础施工要求\n"
            "- 行内代码 `bridge_calc()` 保持原样\n\n"
            "```python\n"
            "def keep_code():\n"
            "    return 'unchanged'\n"
            "```\n"
        )
        same_txt = self.work / "same.txt"
        same_md = self.work / "same.md"
        same_txt.write_text(md_content, encoding="utf-8")
        same_md.write_text(md_content, encoding="utf-8")

        raw_text_host = InProcessAdapterHost(TEXT_ADAPTER_DIR)
        cached_text_host = CachedAdapterHost(raw_text_host)
        txt_units = cached_text_host.extract(same_txt, {"target_lang": "fr"})
        md_units = cached_text_host.extract(same_md, {"target_lang": "fr"})
        self.assertEqual([u.to_dict() for u in md_units], [u.to_dict() for u in raw_text_host.extract(same_md, {"target_lang": "fr"})])
        self.assertNotEqual([u.kind for u in txt_units], [u.kind for u in md_units])
        self.assertIn("heading", [u.kind for u in md_units])
        self.assertIn("list_item", [u.kind for u in md_units])
        self.assertNotIn("def keep_code():", " ".join(u.text for u in md_units if not u.locked))

        # End-to-end AdapterTaskRunner: translate .txt then .md with cache=1 vs cache=0.
        def _translate_pair(tag: str, *, cache_on: bool) -> bytes:
            set_parse_cache_enabled(cache_on)
            if cache_on:
                clear_all_parse_caches()
            manifest = load_manifest(TEXT_ADAPTER_DIR)
            host = InProcessAdapterHost(TEXT_ADAPTER_DIR, manifest)
            surface = AdapterSurface(manifest, host)
            settings = AppSettings(
                target_lang="fr",
                source_lang="zh",
                engine=EngineSettings(provider="openai", model="fake"),
                extensions={"text": ExtensionSettings(bilingual=False)},
            )
            out_dir = self.work / f"md_pair_{tag}"
            with (
                patch("core.engine_dispatcher.build_role_engine", return_value=_DeterministicFakeEngine()),
                patch("core.tm_manager.lookup_batch", return_value={}),
                patch("core.tm_manager.insert_batch", return_value=0),
            ):
                for src in (same_txt, same_md):
                    req = RunnerRequest(
                        files=[_item(src)],
                        settings=settings,
                        source_root=src.parent,
                        options=TaskOptions(batch_output_dir=str(out_dir)),
                        source_lang="zh",
                        key_overrides={},
                    )
                    runner = surface.build_runner(req)
                    runner.start()
                    msgs = _drain(runner, timeout=60)
                    done = next(m for m in msgs if isinstance(m, DoneMsg))
                    self.assertTrue(done.file_results[0]["success"])
                    if src == same_md:
                        return Path(done.file_results[0]["output_path"]).read_bytes()
            raise AssertionError("same.md was not translated")

        md_off = _translate_pair("off", cache_on=False)
        md_on = _translate_pair("on", cache_on=True)
        self.assertEqual(md_on, md_off)
        md_text = md_on.decode("utf-8")
        self.assertIn("Trad", md_text)
        self.assertIn("def keep_code():", md_text)
        self.assertNotEqual(md_text, md_content)

        # 2) Same bytes as .srt and .vtt must NOT collide.
        set_parse_cache_enabled(True)
        clear_all_parse_caches()
        sub_content = "1\n00:00:01,000 --> 00:00:03,000\n第一句工程字幕\n\n"
        same_srt = self.work / "same.srt"
        same_vtt = self.work / "same.vtt"
        same_srt.write_text(sub_content, encoding="utf-8")
        same_vtt.write_text(sub_content, encoding="utf-8")
        sub_dir = BUNDLED_ADAPTERS_DIR / "subtitle"
        raw_sub_host = InProcessAdapterHost(sub_dir)
        cached_sub_host = CachedAdapterHost(raw_sub_host)
        srt_units = cached_sub_host.extract(same_srt, {"target_lang": "fr"})
        vtt_units = cached_sub_host.extract(same_vtt, {"target_lang": "fr"})
        self.assertEqual(
            [u.to_dict() for u in vtt_units],
            [u.to_dict() for u in raw_sub_host.extract(same_vtt, {"target_lang": "fr"})],
        )
        self.assertGreater(len(srt_units), 0)
        self.assertEqual(default_parse_cache().disk.entry_count(), 2)

    def test_excel_scan_before_task_runner_builds_complete_facts_across_subprocesses(self) -> None:
        """Real desktop order: process 1 scans without importing task_runner; process 2 hits full facts."""
        import json
        import os
        import subprocess
        import sys

        xlsx_path = _make_sample_xlsx(self.work / "desktop_order.xlsx")
        app_data = Path(os.environ["TRANSLATOR_APP_DATA_DIR"])
        env = os.environ.copy()
        env["TRANSLATOR_APP_DATA_DIR"] = str(app_data)
        env["TRANSLATOR_PARSE_CACHE"] = "1"

        # Process 1: ONLY scan_excel_sources; assert BOTH task_runner and xlsx_patcher stay deferred!
        probe_scan = (
            "import json, sys; "
            "from pathlib import Path; "
            "from core.file_scanner import scan_excel_sources; "
            "res = scan_excel_sources(Path(sys.argv[1])); "
            "assert 'core.task_runner' not in sys.modules, 'task_runner must stay deferred during scan'; "
            "assert 'core.xlsx_patcher' not in sys.modules, 'xlsx_patcher must stay deferred during scan'; "
            "print(json.dumps({'count': len(res.items), 'comments': res.items[0].comment_count}))"
        )
        p1 = subprocess.run(
            [sys.executable, "-c", probe_scan, str(xlsx_path)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        scan_info = json.loads(p1.stdout.strip().splitlines()[-1])
        self.assertEqual(scan_info["count"], 1)
        self.assertEqual(scan_info["comments"], 1)

        # Process 2: import TaskRunner and run _collect_texts; builds complete scope="full" without scan pollution!
        probe_build_full = (
            "import json, sys; "
            "from pathlib import Path; "
            "from core.task_runner import TaskRunner; "
            "texts, sheets = TaskRunner._collect_texts(Path(sys.argv[1]), 'desktop_order', target_lang='fr', source_lang='zh'); "
            "print(json.dumps({'sheets': sheets, 'has_rich': '主体钢结构安装' in texts}))"
        )
        p2 = subprocess.run(
            [sys.executable, "-c", probe_build_full, str(xlsx_path)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        build_info = json.loads(p2.stdout.strip().splitlines()[-1])
        self.assertEqual(build_info["sheets"], 1)
        self.assertTrue(build_info["has_rich"])

        # Process 3: fresh process hits L2 scope="full" for ALL 3 sub-collectors with 0 fallbacks and 0 rebuilds!
        probe_hit = (
            "import json, sys; "
            "from pathlib import Path; "
            "from core.office_parse_cache import excel_facts_view; "
            "p = Path(sys.argv[1]); "
            "view = excel_facts_view(p, build_facts=lambda: (_ for _ in ()).throw(AssertionError('cache miss'))); "
            "marked = view.marked_sources({'主体钢结构安装'}, fallback=lambda: (_ for _ in ()).throw(AssertionError('marked fallback'))); "
            "embedded = view.embedded_units(include_comments=True, shape_kind='shape', fallback=lambda: (_ for _ in ()).throw(AssertionError('embedded fallback'))); "
            "charts = view.chart_texts(fallback=lambda: (_ for _ in ()).throw(AssertionError('chart fallback'))); "
            "print(json.dumps({'marked': marked, 'embedded': embedded, 'charts': list(charts)}))"
        )
        p3 = subprocess.run(
            [sys.executable, "-c", probe_hit, str(xlsx_path)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        run_info = json.loads(p3.stdout.strip().splitlines()[-1])
        self.assertIn("主体钢结构安装", run_info["marked"])
        self.assertTrue(any("需要现场复核尺寸" in text for _kind, text in run_info["embedded"]))
        self.assertEqual(run_info["charts"], [[], 0])

    def test_excel_collector_failures_keep_marked_none_and_do_not_write_partial_cache(self) -> None:
        from core import xlsx_charts, xlsx_embedded_text, xlsx_rich_text
        from core.file_scanner import get_excel_parse_facts

        xlsx_path = _make_sample_xlsx(self.work / "partial_err.xlsx")
        cache = default_parse_cache()
        orig_marked = lambda p, wanted=None: xlsx_rich_text.collect_marked_sources(p, wanted)  # noqa: E731
        orig_embedded = lambda p, **kw: xlsx_embedded_text.collect_embedded_units(p, **kw)  # noqa: E731
        orig_chart = lambda p, **kw: xlsx_charts.collect_chart_units(p, **kw)  # noqa: E731

        def _boom(*_args, **_kwargs):
            raise RuntimeError("collector failure")

        # 0) Missing collectors on scope="full" must not write incomplete facts to cache.
        cache.clear_all()
        facts_none = get_excel_parse_facts(xlsx_path, scope="full")
        self.assertIsNone(facts_none["marked_sources"])
        self.assertEqual(cache.disk.entry_count(), 0)
        self.assertEqual(cache.memory.stats()["light_entries"], 0)

        # 1) marked_fn raises -> marked_sources stays None (not {}) and nothing is written to L1/L2.
        facts_m = get_excel_parse_facts(
            xlsx_path, scope="full", marked_fn=_boom, embedded_fn=orig_embedded, chart_fn=orig_chart
        )
        self.assertIsNone(facts_m["marked_sources"])
        self.assertEqual(cache.disk.entry_count(), 0)
        self.assertEqual(cache.memory.stats()["light_entries"], 0)

        # 2) embedded_fn raises -> embedded_ok is False and nothing is cached.
        facts_e = get_excel_parse_facts(
            xlsx_path, scope="full", marked_fn=orig_marked, embedded_fn=_boom, chart_fn=orig_chart
        )
        self.assertFalse(facts_e["embedded_ok"])
        self.assertEqual(cache.disk.entry_count(), 0)

        # 3) chart_fn raises -> chart_ok is False and nothing is cached.
        facts_c = get_excel_parse_facts(
            xlsx_path, scope="full", marked_fn=orig_marked, embedded_fn=orig_embedded, chart_fn=_boom
        )
        self.assertFalse(facts_c["chart_ok"])
        self.assertEqual(cache.disk.entry_count(), 0)

        # 4) Once collectors recover, the complete entry IS cached cleanly.
        facts_ok = get_excel_parse_facts(
            xlsx_path, scope="full", marked_fn=orig_marked, embedded_fn=orig_embedded, chart_fn=orig_chart
        )
        self.assertIsInstance(facts_ok["marked_sources"], dict)
        self.assertIn("主体钢结构安装", facts_ok["marked_sources"])
        self.assertTrue(facts_ok["embedded_ok"])
        self.assertTrue(facts_ok["chart_ok"])
        self.assertEqual(cache.disk.entry_count(), 1)

    def test_office_parse_cache_has_no_dynamic_imports(self) -> None:
        import ast

        for rel in (
            "core/office_parse_cache.py",
            "core/adapter_parse_cache.py",
            "core/file_scanner.py",
        ):
            tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id == "__import__":
                        self.fail(f"{rel} calls __import__")
                    if isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
                        self.fail(f"{rel} calls import_module")

    def test_ole2_hardened_against_dir_truncation_bad_headers_word95_oversized_root_and_fat_amplification(
        self,
    ) -> None:
        import time
        import tracemalloc

        from core.parse_cache import disk_cache_allowed

        sec4k = 4096

        # 1) Word 95 encrypted (0xA5DC, fEncrypted=1), Word 95 plain (0xA5DC, fEncrypted=0),
        #    corrupt WordDocument (0x0000), and corrupt Current User (0x00000000 / 0xDEADBEEF).
        w95_enc_fib = bytearray(64)
        struct.pack_into("<H", w95_enc_fib, 0, 0xA5DC)
        struct.pack_into("<H", w95_enc_fib, 10, 0x0100)
        w95_enc = _write_minimal_ole2(self.work / "w95_enc.doc", "WordDocument", bytes(w95_enc_fib))

        w95_plain_fib = bytearray(64)
        struct.pack_into("<H", w95_plain_fib, 0, 0xA5DC)
        w95_plain = _write_minimal_ole2(self.work / "w95_plain.doc", "WordDocument", bytes(w95_plain_fib))

        zero_doc = _write_minimal_ole2(self.work / "zero_hdr.doc", "WordDocument", bytes(64))
        zero_ppt = _write_minimal_ole2(self.work / "zero_hdr.ppt", "Current User", bytes(32))
        bogus_cu = bytearray(32)
        struct.pack_into("<I", bogus_cu, 12, 0xDEADBEEF)
        bogus_ppt = _write_minimal_ole2(self.work / "bogus_hdr.ppt", "Current User", bytes(bogus_cu))

        self.assertTrue(is_password_protected_office_file(w95_enc))
        self.assertFalse(disk_cache_allowed(w95_enc))
        self.assertFalse(is_password_protected_office_file(w95_plain))
        self.assertTrue(disk_cache_allowed(w95_plain))
        self.assertTrue(is_password_protected_office_file(zero_doc))
        self.assertFalse(disk_cache_allowed(zero_doc))
        self.assertTrue(is_password_protected_office_file(zero_ppt))
        self.assertFalse(disk_cache_allowed(zero_ppt))
        self.assertTrue(is_password_protected_office_file(bogus_ppt))
        self.assertFalse(disk_cache_allowed(bogus_ppt))

        # 2) >4 MiB v4 directory chain (1025 dir sectors = 4 MiB + 4 KiB) with EncryptedPackage in last sector.
        oversized_dir = self.work / "oversized_dir.doc"
        n_dir = 1025  # 1025 * 4096 > 4 MiB limit
        wd_sid = 2 + n_dir
        fat_v4 = [_FREESECT] * (2 * (sec4k // 4))
        fat_v4[0] = _FATSECT
        fat_v4[1] = _FATSECT
        for idx in range(n_dir):
            sid = 2 + idx
            fat_v4[sid] = sid + 1 if idx + 1 < n_dir else _ENDOFCHAIN
        fat_v4[wd_sid] = _ENDOFCHAIN

        hdr_v4 = bytearray(sec4k)
        hdr_v4[:8] = _OLE2_MAGIC
        struct.pack_into("<H", hdr_v4, 0x18, 0x003E)
        struct.pack_into("<H", hdr_v4, 0x1A, 0x0004)
        struct.pack_into("<H", hdr_v4, 0x1C, 0xFFFE)
        struct.pack_into("<H", hdr_v4, 0x1E, 12)
        struct.pack_into("<H", hdr_v4, 0x20, 6)
        struct.pack_into("<I", hdr_v4, 0x2C, 2)
        struct.pack_into("<I", hdr_v4, 0x30, 2)
        struct.pack_into("<I", hdr_v4, 0x38, 4096)
        struct.pack_into("<I", hdr_v4, 0x3C, _ENDOFCHAIN)
        struct.pack_into("<I", hdr_v4, 0x44, _ENDOFCHAIN)
        for slot in range(109):
            struct.pack_into("<I", hdr_v4, 0x4C + slot * 4, slot if slot < 2 else _FREESECT)

        plain_fib_4k = bytearray(sec4k)
        struct.pack_into("<H", plain_fib_4k, 0, 0xA5EC)
        first_dir_sec = (
            _ole2_dir_entry("Root Entry", 5, _ENDOFCHAIN, 0, child=1)
            + _ole2_dir_entry("WordDocument", 2, wd_sid, sec4k)
            + bytes(sec4k - 256)
        )
        last_dir_sec = _ole2_dir_entry("EncryptedPackage", 2, wd_sid, sec4k) + bytes(sec4k - 128)
        empty_sec = bytes(sec4k)
        with oversized_dir.open("wb") as f:
            f.write(hdr_v4)
            f.write(struct.pack(f"<{len(fat_v4)}I", *fat_v4))
            f.write(first_dir_sec)
            for _ in range(n_dir - 2):
                f.write(empty_sec)
            f.write(last_dir_sec)
            f.write(plain_fib_4k)

        self.assertTrue(is_password_protected_office_file(oversized_dir))
        self.assertFalse(disk_cache_allowed(oversized_dir))

        # 3) Oversized root_size = (1 << 63) - 1 on 1-sector mini-stream v4 .doc -> must fail-closed.
        oversized_root = self.work / "oversized_root.doc"
        hdr_root = bytearray(sec4k)
        hdr_root[:8] = _OLE2_MAGIC
        struct.pack_into("<H", hdr_root, 0x18, 0x003E)
        struct.pack_into("<H", hdr_root, 0x1A, 0x0004)
        struct.pack_into("<H", hdr_root, 0x1C, 0xFFFE)
        struct.pack_into("<H", hdr_root, 0x1E, 12)
        struct.pack_into("<H", hdr_root, 0x20, 6)
        struct.pack_into("<I", hdr_root, 0x2C, 1)
        struct.pack_into("<I", hdr_root, 0x30, 1)
        struct.pack_into("<I", hdr_root, 0x38, 4096)
        struct.pack_into("<I", hdr_root, 0x3C, 3)
        struct.pack_into("<I", hdr_root, 0x40, 1)
        struct.pack_into("<I", hdr_root, 0x44, _ENDOFCHAIN)
        for slot in range(109):
            struct.pack_into("<I", hdr_root, 0x4C + slot * 4, 0 if slot == 0 else _FREESECT)

        fat_root = [_FREESECT] * (sec4k // 4)
        fat_root[0] = _FATSECT
        fat_root[1] = _ENDOFCHAIN
        fat_root[2] = _ENDOFCHAIN
        fat_root[3] = _ENDOFCHAIN
        root_entry = bytearray(_ole2_dir_entry("Root Entry", 5, 2, 0, child=1))
        struct.pack_into("<Q", root_entry, 0x78, (1 << 63) - 1)
        dir_root = bytes(root_entry) + _ole2_dir_entry("WordDocument", 2, 0, 64) + bytes(sec4k - 256)
        mini_fat_root = [_ENDOFCHAIN] + [_FREESECT] * (sec4k // 4 - 1)
        oversized_root.write_bytes(
            bytes(hdr_root)
            + struct.pack(f"<{len(fat_root)}I", *fat_root)
            + dir_root
            + bytes(plain_fib_4k)
            + struct.pack(f"<{len(mini_fat_root)}I", *mini_fat_root)
        )
        self.assertTrue(is_password_protected_office_file(oversized_root))
        self.assertFalse(disk_cache_allowed(oversized_root))

        # 4) 72 KiB malformed v4 .doc with duplicate fat_sids across 16 DIFAT sectors (amplification bomb).
        dup_fat_bomb = self.work / "dup_fat_72kb.doc"
        n_difat = 16
        hdr_bomb = bytearray(sec4k)
        hdr_bomb[:8] = _OLE2_MAGIC
        struct.pack_into("<H", hdr_bomb, 0x18, 0x003E)
        struct.pack_into("<H", hdr_bomb, 0x1A, 0x0004)
        struct.pack_into("<H", hdr_bomb, 0x1C, 0xFFFE)
        struct.pack_into("<H", hdr_bomb, 0x1E, 12)
        struct.pack_into("<H", hdr_bomb, 0x20, 6)
        struct.pack_into("<I", hdr_bomb, 0x2C, 16384)
        struct.pack_into("<I", hdr_bomb, 0x30, 0)
        struct.pack_into("<I", hdr_bomb, 0x38, 4096)
        struct.pack_into("<I", hdr_bomb, 0x3C, _ENDOFCHAIN)
        struct.pack_into("<I", hdr_bomb, 0x44, 1)
        struct.pack_into("<I", hdr_bomb, 0x48, n_difat)
        for slot in range(109):
            struct.pack_into("<I", hdr_bomb, 0x4C + slot * 4, 0)
        with dup_fat_bomb.open("wb") as f:
            f.write(hdr_bomb)
            f.write(struct.pack(f"<{sec4k // 4}I", *([_ENDOFCHAIN] * (sec4k // 4))))
            for d_idx in range(n_difat):
                next_sid = 2 + d_idx if d_idx + 1 < n_difat else _ENDOFCHAIN
                f.write(struct.pack(f"<{sec4k // 4}I", *([0] * (sec4k // 4 - 1) + [next_sid])))
        self.assertEqual(dup_fat_bomb.stat().st_size, 18 * sec4k)

        # 5) Malformed v4 .doc with difat_count=4096 exceeding physical file size.
        huge_difat = self.work / "huge_difat.doc"
        hdr_hd = bytearray(hdr_bomb)
        struct.pack_into("<I", hdr_hd, 0x48, 4096)
        huge_difat.write_bytes(bytes(hdr_hd) + empty_sec)

        tracemalloc.start()
        try:
            t0 = time.perf_counter()
            self.assertTrue(is_password_protected_office_file(dup_fat_bomb))
            self.assertFalse(disk_cache_allowed(dup_fat_bomb))
            self.assertTrue(is_password_protected_office_file(huge_difat))
            self.assertFalse(disk_cache_allowed(huge_difat))
            elapsed = time.perf_counter() - t0
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(elapsed, 0.5, f"malformed OLE2 probe took too long: {elapsed:.3f}s")
        self.assertLess(peak, 4 * 1024 * 1024, f"malformed OLE2 probe allocated too much memory: {peak} B")

    def test_ole2_duplicate_named_streams_cannot_mask_encrypted_header(self) -> None:
        """Duplicate stream names (e.g. embedded ObjectPool WordDocument) must not overwrite an encrypted header."""
        from core import office_parse_cache as opc
        from core.parse_cache import disk_cache_allowed

        def _write_two_stream_ole2(dest: Path, stream_name: str, first: bytes, second: bytes) -> Path:
            pad1 = first + b"\x00" * max(0, 4096 - len(first))
            pad2 = second + b"\x00" * max(0, 4096 - len(second))
            if len(pad1) % _SECTOR:
                pad1 += b"\x00" * (_SECTOR - len(pad1) % _SECTOR)
            if len(pad2) % _SECTOR:
                pad2 += b"\x00" * (_SECTOR - len(pad2) % _SECTOR)
            s1_cnt = len(pad1) // _SECTOR
            s2_cnt = len(pad2) // _SECTOR
            s1_start = 2
            s2_start = s1_start + s1_cnt
            fat_entries = [_FATSECT, _ENDOFCHAIN]
            for idx in range(s1_cnt):
                fat_entries.append(s1_start + idx + 1 if idx + 1 < s1_cnt else _ENDOFCHAIN)
            for idx in range(s2_cnt):
                fat_entries.append(s2_start + idx + 1 if idx + 1 < s2_cnt else _ENDOFCHAIN)
            fat = fat_entries + [_FREESECT] * (_SECTOR // 4 - len(fat_entries))
            directory = (
                _ole2_dir_entry("Root Entry", 5, _ENDOFCHAIN, 0, child=1)
                + _ole2_dir_entry(stream_name, 2, s1_start, len(pad1), right=2)
                + _ole2_dir_entry(stream_name, 2, s2_start, len(pad2))
                + bytes(128)
            )
            header = bytearray(_SECTOR)
            header[:8] = _OLE2_MAGIC
            struct.pack_into("<H", header, 0x18, 0x003E)
            struct.pack_into("<H", header, 0x1A, 0x0003)
            struct.pack_into("<H", header, 0x1C, 0xFFFE)
            struct.pack_into("<H", header, 0x1E, 9)
            struct.pack_into("<H", header, 0x20, 6)
            struct.pack_into("<I", header, 0x2C, 1)
            struct.pack_into("<I", header, 0x30, 1)
            struct.pack_into("<I", header, 0x38, 4096)
            struct.pack_into("<I", header, 0x3C, _ENDOFCHAIN)
            struct.pack_into("<I", header, 0x44, _ENDOFCHAIN)
            for slot in range(109):
                struct.pack_into("<I", header, 0x4C + slot * 4, 0 if slot == 0 else _FREESECT)
            dest.write_bytes(bytes(header) + struct.pack(f"<{len(fat)}I", *fat) + directory + pad1 + pad2)
            return dest

        fib_enc = bytearray(64)
        struct.pack_into("<H", fib_enc, 0, 0xA5EC)
        struct.pack_into("<H", fib_enc, 10, 0x0100)
        fib_plain = bytearray(64)
        struct.pack_into("<H", fib_plain, 0, 0xA5EC)

        # Encrypted root WordDocument followed by unencrypted embedded ObjectPool WordDocument -> MUST deny.
        doc_enc_then_plain = _write_two_stream_ole2(
            self.work / "enc_then_plain.doc", "WordDocument", bytes(fib_enc), bytes(fib_plain)
        )
        doc_plain_then_enc = _write_two_stream_ole2(
            self.work / "plain_then_enc.doc", "WordDocument", bytes(fib_plain), bytes(fib_enc)
        )
        doc_plain_twice = _write_two_stream_ole2(
            self.work / "plain_twice.doc", "WordDocument", bytes(fib_plain), bytes(fib_plain)
        )
        self.assertTrue(is_password_protected_office_file(doc_enc_then_plain))
        self.assertFalse(disk_cache_allowed(doc_enc_then_plain))
        self.assertTrue(is_password_protected_office_file(doc_plain_then_enc))
        self.assertFalse(disk_cache_allowed(doc_plain_then_enc))
        self.assertFalse(is_password_protected_office_file(doc_plain_twice))
        self.assertTrue(disk_cache_allowed(doc_plain_twice))

        # Encrypted Current User followed by unencrypted Current User -> MUST deny.
        cu_enc = bytearray(32)
        struct.pack_into("<I", cu_enc, 12, 0xF3D1C4DF)
        cu_plain = bytearray(32)
        struct.pack_into("<I", cu_plain, 12, 0xE391C05F)
        ppt_enc_then_plain = _write_two_stream_ole2(
            self.work / "enc_then_plain.ppt", "Current User", bytes(cu_enc), bytes(cu_plain)
        )
        self.assertTrue(is_password_protected_office_file(ppt_enc_then_plain))
        self.assertFalse(disk_cache_allowed(ppt_enc_then_plain))

        # Encrypted BIFF8 Workbook (FILEPASS 0x002F) followed by plain Workbook -> MUST deny before xlrd.
        bof = struct.pack("<HH", 0x0809, 16) + bytes(16)
        filepass = struct.pack("<HH", 0x002F, 6) + bytes(6)
        eof = struct.pack("<HH", 0x000A, 0)
        xls_enc_then_plain = _write_two_stream_ole2(
            self.work / "enc_then_plain.xls", "Workbook", bof + filepass + eof, bof + eof
        )

        class _FailIfCalledXlrd:
            @staticmethod
            def open_workbook(*_args, **_kwargs):
                raise AssertionError("FILEPASS in first Workbook stream should already deny")

        with patch.object(opc, "_xlrd", _FailIfCalledXlrd):
            self.assertTrue(is_password_protected_office_file(xls_enc_then_plain))
            self.assertFalse(disk_cache_allowed(xls_enc_then_plain))


class OfficeParseCacheCleanupTests(_OfficeCacheBase):
    """Regressions for PR #706 round-2 non-blocking suggestions (B1)."""

    def test_office_parse_cache_loads_xlrd_on_demand_only_for_xls_probe(self) -> None:
        import json
        import os
        import subprocess
        import sys

        from core import office_parse_cache as opc

        plain_docx = _make_sample_docx(self.work / "lazy.docx")
        plain_xlsx = _make_sample_xlsx(self.work / "lazy.xlsx")
        plain_doc = _write_encrypted_doc(self.work / "lazy.doc", encrypted=False)
        plain_ppt = _write_encrypted_ppt(self.work / "lazy.ppt", encrypted=False)
        plain_xls = write_password_protected_xls(self.work / "lazy_plain.xls", encrypted=False)
        bof = struct.pack("<HH", 0x0809, 16) + bytes(16)
        filepass = struct.pack("<HH", 0x002F, 6) + bytes(6)
        eof = struct.pack("<HH", 0x000A, 0)
        biff_enc = _write_minimal_ole2(self.work / "lazy_filepass.xls", "Workbook", bof + filepass + eof)

        probe = (
            "import json, os, pathlib, sys; "
            "d = os.environ.get('TRANSLATOR_APP_DATA_DIR', ''); "
            "assert d and pathlib.Path(d).resolve() != (pathlib.Path.home() / 'Library/Application Support/Translator').resolve(), d; "
            "from core import file_scanner, office_parse_cache as opc; "
            "after_import = 'xlrd' in sys.modules; "
            "non_xls = [opc.is_password_protected_office_file(p) for p in sys.argv[1:5]]; "
            "after_non_xls = 'xlrd' in sys.modules; "
            "filepass_enc = opc.is_password_protected_office_file(sys.argv[5]); "
            "after_filepass = 'xlrd' in sys.modules; "
            "plain_xls_enc = opc.is_password_protected_office_file(sys.argv[6]); "
            "after_plain_xls = 'xlrd' in sys.modules; "
            "print(json.dumps({"
            "'after_import': after_import, "
            "'non_xls': non_xls, "
            "'after_non_xls': after_non_xls, "
            "'filepass_enc': filepass_enc, "
            "'after_filepass': after_filepass, "
            "'plain_xls_enc': plain_xls_enc, "
            "'after_plain_xls': after_plain_xls"
            "}))"
        )
        env = os.environ.copy()
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                probe,
                str(plain_docx),
                str(plain_xlsx),
                str(plain_doc),
                str(plain_ppt),
                str(biff_enc),
                str(plain_xls),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertFalse(info["after_import"])
        self.assertEqual(info["non_xls"], [False, False, False, False])
        self.assertFalse(info["after_non_xls"])
        self.assertTrue(info["filepass_enc"])
        self.assertFalse(info["after_filepass"])
        self.assertFalse(info["plain_xls_enc"])
        self.assertTrue(info["after_plain_xls"])

        # When xlrd is not installed, on-demand loader fails closed without crashing.
        with (
            patch.object(opc, "_xlrd", opc._XLRD_UNSET),
            patch.object(opc, "import_xlrd", side_effect=ImportError("xlrd missing")),
        ):
            self.assertTrue(is_password_protected_office_file(plain_xls))
            self.assertIs(opc._xlrd, opc._XLRD_UNSET)

    def test_excel_chartsheet_sheet_count_matches_main_across_cache_modes(self) -> None:
        from openpyxl.chart import BarChart, Reference

        from core import office_parse_cache as opc
        from core.file_scanner import build_excel_parse_facts, build_excel_scan_facts

        xlsx_path = self.work / "with_chartsheet.xlsx"
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "数据表"
        ws["A1"] = "钢筋混凝土基础"
        ws["B1"] = 100
        ws["A2"] = "=A1"
        cs = wb.create_chartsheet(title="图表页")
        chart = BarChart()
        chart.add_data(Reference(ws, min_col=2, min_row=1, max_row=1))
        cs.add_chart(chart)
        wb.save(str(xlsx_path))

        scan_facts = build_excel_scan_facts(xlsx_path)
        self.assertEqual(scan_facts["sheets"], ["数据表", "图表页"])
        self.assertEqual(scan_facts["worksheet_count"], 1)

        full_facts = build_excel_parse_facts(xlsx_path)
        self.assertEqual(full_facts["sheets"], ["数据表", "图表页"])
        self.assertEqual(full_facts["worksheet_count"], 1)

        # Cache OFF (main) vs cache ON (cold) vs cache ON (warm) must match identically.
        set_parse_cache_enabled(False)
        off_scan = scan_excel_sources(xlsx_path)
        off_true_texts, off_true_sheets = TaskRunner._collect_texts(
            xlsx_path, "with_chartsheet", target_lang="fr", source_lang="zh", formula_display_value_backfill=True
        )
        off_false_texts, off_false_sheets = TaskRunner._collect_texts(
            xlsx_path, "with_chartsheet", target_lang="fr", source_lang="zh", formula_display_value_backfill=False
        )
        self.assertEqual(off_scan.items[0].sheets, ["数据表", "图表页"])
        self.assertEqual(off_scan.summary["sheet_count"], 2)
        self.assertEqual(off_true_sheets, 1)
        self.assertEqual(off_false_sheets, 1)

        set_parse_cache_enabled(True)
        clear_all_parse_caches()
        cold_scan = scan_excel_sources(xlsx_path)
        warm_scan = scan_excel_sources(xlsx_path)
        self.assertEqual(cold_scan.items[0].sheets, off_scan.items[0].sheets)
        self.assertEqual(warm_scan.items[0].sheets, off_scan.items[0].sheets)
        self.assertEqual(cold_scan.summary, off_scan.summary)
        self.assertEqual(warm_scan.summary, off_scan.summary)

        cold_true_texts, cold_true_sheets = TaskRunner._collect_texts(
            xlsx_path, "with_chartsheet", target_lang="fr", source_lang="zh", formula_display_value_backfill=True
        )
        warm_true_texts, warm_true_sheets = TaskRunner._collect_texts(
            xlsx_path, "with_chartsheet", target_lang="fr", source_lang="zh", formula_display_value_backfill=True
        )
        warm_false_texts, warm_false_sheets = TaskRunner._collect_texts(
            xlsx_path, "with_chartsheet", target_lang="fr", source_lang="zh", formula_display_value_backfill=False
        )
        self.assertEqual(cold_true_sheets, 1)
        self.assertEqual(warm_true_sheets, 1)
        self.assertEqual(warm_false_sheets, 1)
        self.assertEqual(set(cold_true_texts), set(off_true_texts))
        self.assertEqual(set(warm_true_texts), set(off_true_texts))
        self.assertEqual(set(warm_false_texts), set(off_false_texts))

        # Legacy dict without worksheet_count still falls back cleanly to len(sheets).
        legacy_facts = {
            "schema": opc.EXCEL_FACTS_SCHEMA,
            "format": "xlsx",
            "sheets": ["Sheet1", "Sheet2"],
            "display_text_counts": {"钢筋混凝土基础": 1},
            "non_formula_texts": ["钢筋混凝土基础"],
        }
        view = opc.excel_facts_view(xlsx_path, build_facts=lambda: legacy_facts)
        with patch.object(view, "_get_facts", return_value=legacy_facts):
            texts, count = view.sheet_texts(
                formula_display_value_backfill=True,
                predicate=lambda _t: True,
                fallback=lambda: ([], 0),
            )
        self.assertEqual(texts, ["钢筋混凝土基础"])
        self.assertEqual(count, 2)

    def test_valid_ooxml_zip_treats_encrypted_zip_member_runtime_error_as_corrupt(self) -> None:
        from core import office_parse_cache as opc

        enc_zip = self.work / "encrypted_member.xlsx"
        with zipfile.ZipFile(enc_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("xl/workbook.xml", b"<workbook/>")

        raw = bytearray(enc_zip.read_bytes())
        lfh = raw.find(b"PK\x03\x04")
        cdh = raw.find(b"PK\x01\x02")
        self.assertGreaterEqual(lfh, 0)
        self.assertGreaterEqual(cdh, 0)
        # Set general-purpose bit 0 (encrypted) in both local and central headers.
        lfh_flags = struct.unpack_from("<H", raw, lfh + 6)[0] | 0x0001
        cdh_flags = struct.unpack_from("<H", raw, cdh + 8)[0] | 0x0001
        struct.pack_into("<H", raw, lfh + 6, lfh_flags)
        struct.pack_into("<H", raw, cdh + 8, cdh_flags)
        enc_zip.write_bytes(bytes(raw))

        with zipfile.ZipFile(enc_zip, "r") as zf, self.assertRaises(RuntimeError):
            zf.read("xl/workbook.xml")

        self.assertFalse(opc._valid_ooxml_zip(enc_zip, "xl/workbook.xml"))

    def test_pptx_corrupt_notes_xml_matches_main_when_translate_notes_false(self) -> None:
        """Corrupt notesSlide XML must not break translate_notes=False under cache, and still fails when True."""
        broken_pptx = self.work / "corrupt_notes.pptx"
        notes_replaced = 0
        with (
            zipfile.ZipFile(PPT_MIXED_FIXTURE, "r") as zin,
            zipfile.ZipFile(broken_pptx, "w", compression=zipfile.ZIP_DEFLATED) as zout,
        ):
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename.startswith("ppt/notesSlides/notesSlide") and info.filename.endswith(".xml"):
                    data = b"<p:notes><broken"
                    notes_replaced += 1
                zout.writestr(info, data)
        self.assertGreater(notes_replaced, 0, "PPT_MIXED_FIXTURE must contain at least one notesSlide XML part")

        # Main baseline (cache OFF): translate_notes=False succeeds; translate_notes=True raises PptxError.
        set_parse_cache_enabled(False)
        off_units = pptx_text.extract_units(broken_pptx, translate_notes=False)
        off_scan = pptx_text.scan_file(broken_pptx, translate_notes=False)
        off_titles = pptx_text.slide_titles(broken_pptx)
        self.assertGreater(len(off_units), 0)
        self.assertEqual(off_scan.unit_count, len(off_units))
        with self.assertRaises(pptx_text.PptxError):
            pptx_text.extract_units(broken_pptx, translate_notes=True)
        with self.assertRaises(pptx_text.PptxError):
            pptx_text.scan_file(broken_pptx, translate_notes=True)

        # Cache ON (cold build + warm hit + read_only + L2 reload): exact parity with main.
        set_parse_cache_enabled(True)
        clear_all_parse_caches()
        real_open = pptx_text._open
        open_calls = 0

        def _counting_open(path: Path):
            nonlocal open_calls
            open_calls += 1
            return real_open(path)

        with patch.object(pptx_text, "_open", side_effect=_counting_open):
            cold_units = pptx_text.extract_units(broken_pptx, translate_notes=False)
            warm_units = pptx_text.extract_units(broken_pptx, translate_notes=False)
            readonly_units = pptx_text.extract_units(broken_pptx, translate_notes=False, read_only=True)
            warm_scan = pptx_text.scan_file(broken_pptx, translate_notes=False)
            warm_titles = pptx_text.slide_titles(broken_pptx)
            self.assertEqual(open_calls, 1)
            self.assertEqual(cold_units, off_units)
            self.assertEqual(warm_units, off_units)
            self.assertEqual(readonly_units, off_units)
            self.assertEqual(warm_scan, off_scan)
            self.assertEqual(warm_titles, off_titles)

            # L2 hit after clearing L1 still serves translate_notes=False with 0 extra opens.
            default_parse_cache().clear_memory()
            l2_units = pptx_text.extract_units(broken_pptx, translate_notes=False)
            self.assertEqual(open_calls, 1)
            self.assertEqual(l2_units, off_units)

        # translate_notes=True must still raise PptxError even when facts are cached.
        with self.assertRaises(pptx_text.PptxError):
            pptx_text.extract_units(broken_pptx, translate_notes=True)
        with self.assertRaises(pptx_text.PptxError):
            pptx_text.extract_units(broken_pptx, translate_notes=True, read_only=True)
        with self.assertRaises(pptx_text.PptxError):
            pptx_text.scan_file(broken_pptx, translate_notes=True)

    def test_build_prepared_and_converted_file_clean_temp_files_on_error(self) -> None:
        """Errors in _build_prepared and get_or_build_converted_file must unlink temp files."""
        import shutil as _shutil

        from core import office_parse_cache as opc
        from core import word_task_runner as wtr

        src = _make_sample_docx(self.work / "prep_err.docx")

        # 1) join_wrapped_line_breaks_in_file failure inside _build_prepared must clean norm.path
        #    for both cache ON and cache OFF.
        for cache_on in (True, False):
            set_parse_cache_enabled(cache_on)
            clear_all_parse_caches()
            created_norms: list[Path] = []
            real_norm = wtr.normalize_docx_automatic_numbering

            def _capture_norm(*args, **kwargs):
                res = real_norm(*args, **kwargs)
                created_norms.append(res.path)
                return res

            with (
                patch.object(wtr, "normalize_docx_automatic_numbering", side_effect=_capture_norm),
                patch.object(wtr, "join_wrapped_line_breaks_in_file", side_effect=RuntimeError("join boom")),
                self.assertRaisesRegex(RuntimeError, "join boom"),
            ):
                _prepare_word_source_for_translation(
                    src,
                    use_native_preprocessing=False,
                    protect_front_matter=True,
                )
            self.assertEqual(len(created_norms), 1)
            self.assertFalse(
                created_norms[0].exists(),
                f"norm.path leaked when cache_on={cache_on}: {created_norms[0]}",
            )

        # 2) Failure in get_or_build_converted_file after writing dest must clean dest (and norm.path).
        set_parse_cache_enabled(True)
        clear_all_parse_caches()
        dest_copy = self.work / "staging_dest.docx"
        real_copyfile = _shutil.copyfile

        def _partial_copy_then_fail(src_p, dst_p, *args, **kwargs):
            if Path(dst_p) in {dest_copy, dest_copy_2}:
                Path(dst_p).write_bytes(b"partial-copy")
                raise OSError("simulated disk full")
            return real_copyfile(src_p, dst_p, *args, **kwargs)

        dest_copy_2 = self.work / "staging_dest_2.docx"

        with (
            patch.object(opc.shutil, "copyfile", side_effect=_partial_copy_then_fail),
            self.assertRaisesRegex(OSError, "simulated disk full"),
        ):
            opc.get_or_build_converted_file(
                src,
                namespace=opc.NS_WORD_PREPARED,
                ext="docx",
                parser_ver=opc.word_prepared_parser_ver(),
                opts={"protect_front_matter": True, "keep_numbering": True},
                dest_factory=lambda: dest_copy,
                builder=lambda: (_make_sample_docx(self.work / "built_src.docx"), {
                    "schema": 1,
                    "has_automatic_numbering": False,
                    "labels_seen": 0,
                    "labels_prepended": 0,
                    "numbering_kept": 0,
                    "joined_breaks": 0,
                }),
                validator=lambda p: opc._valid_ooxml_zip(p, "word/document.xml"),
                cacheable=opc._is_cacheable_word_prepared_meta,
            )
        self.assertFalse(dest_copy.exists(), "get_or_build_converted_file leaked staging dest on error")

        # Also verify _prepare_word_source_for_translation cleans both norm.path and dest if copyfile fails.
        created_norms_2: list[Path] = []
        real_norm = wtr.normalize_docx_automatic_numbering

        def _capture_norm_2(*args, **kwargs):
            res = real_norm(*args, **kwargs)
            created_norms_2.append(res.path)
            return res

        with (
            patch.object(wtr, "normalize_docx_automatic_numbering", side_effect=_capture_norm_2),
            patch.object(wtr.word_document, "temp_docx_path", return_value=dest_copy_2),
            patch.object(opc.shutil, "copyfile", side_effect=_partial_copy_then_fail),
            self.assertRaisesRegex(OSError, "simulated disk full"),
        ):
            _prepare_word_source_for_translation(
                src,
                use_native_preprocessing=False,
                protect_front_matter=True,
            )
        self.assertEqual(len(created_norms_2), 1)
        self.assertFalse(created_norms_2[0].exists(), "norm.path leaked when copyfile failed")
        self.assertFalse(dest_copy_2.exists(), "dest leaked when copyfile failed")
        self.assertIs(opc.shutil.copyfile, real_copyfile)

    def test_office_cache_helpers_and_runners_propagate_should_stop(self) -> None:
        """Waiting on a SingleFlight key exits promptly on should_stop across Office helpers and runners."""
        from core import office_parse_cache as opc
        from core.parse_cache import SingleFlightCancelled

        docx_src = _make_sample_docx(self.work / "stop_wait.docx")
        xlsx_src = _make_sample_xlsx(self.work / "stop_wait.xlsx")

        # 1) Explicit should_stop on get_or_build_word_parse_facts & ExcelFactsView (even suppress_errors=True).
        leader_started = threading.Event()
        release_leader = threading.Event()
        stop_waiter = threading.Event()
        waiter_exc: list[BaseException] = []

        def _slow_word_facts() -> dict[str, Any]:
            leader_started.set()
            release_leader.wait(5)
            return {"schema": opc.WORD_FACTS_SCHEMA}

        leader = threading.Thread(
            target=lambda: opc.get_or_build_word_parse_facts(docx_src, builder=_slow_word_facts)
        )
        leader.start()
        self.assertTrue(leader_started.wait(2))

        def _wait_word() -> None:
            session = opc.WordFactsSession(should_stop=stop_waiter.is_set)
            try:
                session.prepare_file(docx_src, build_facts=lambda: {"schema": opc.WORD_FACTS_SCHEMA})
            except BaseException as exc:  # noqa: BLE001
                waiter_exc.append(exc)

        waiter = threading.Thread(target=_wait_word)
        waiter.start()
        time.sleep(0.05)
        t0 = time.monotonic()
        stop_waiter.set()
        waiter.join(timeout=2)
        elapsed = time.monotonic() - t0
        release_leader.set()
        leader.join(timeout=2)

        self.assertFalse(waiter.is_alive())
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(waiter_exc), 1)
        self.assertIsInstance(waiter_exc[0], SingleFlightCancelled)

        # 2) ExcelFactsView must re-raise SingleFlightCancelled even on suppress_errors=True methods.
        x_started = threading.Event()
        x_release = threading.Event()
        x_stop = threading.Event()
        x_exc: list[BaseException] = []

        def _slow_excel_facts() -> dict[str, Any]:
            x_started.set()
            x_release.wait(5)
            return {
                "schema": opc.EXCEL_FACTS_SCHEMA,
                "format": "xlsx",
                "sheets": ["工程清单"],
                "worksheet_count": 1,
                "marked_sources": {},
                "embedded_ok": True,
                "embedded_units": [],
                "chart_ok": True,
                "chart_texts": [],
                "new_charts": 0,
            }

        x_leader = threading.Thread(
            target=lambda: opc.get_or_build_excel_parse_facts(xlsx_src, builder=_slow_excel_facts)
        )
        x_leader.start()
        self.assertTrue(x_started.wait(2))

        def _wait_excel() -> None:
            view = opc.excel_facts_view(
                xlsx_src,
                build_facts=lambda: {"schema": opc.EXCEL_FACTS_SCHEMA},
                should_stop=x_stop.is_set,
            )
            try:
                view.marked_sources({"工程内容"}, fallback=lambda: {})
            except BaseException as exc:  # noqa: BLE001
                x_exc.append(exc)

        x_waiter = threading.Thread(target=_wait_excel)
        x_waiter.start()
        time.sleep(0.05)
        x_stop.set()
        x_waiter.join(timeout=2)
        x_release.set()
        x_leader.join(timeout=2)

        self.assertFalse(x_waiter.is_alive())
        self.assertEqual(len(x_exc), 1)
        self.assertIsInstance(x_exc[0], SingleFlightCancelled)

        # 3) WordTaskRunner, TaskRunner, AdapterTaskRunner all exit cleanly with StoppedMsg when stopped
        #    while waiting on an in-flight SingleFlight build for the same file.
        self._assert_word_runner_stops_while_waiting_on_singleflight()
        self._assert_excel_runner_stops_while_waiting_on_singleflight()
        self._assert_adapter_runner_stops_while_waiting_on_singleflight()

    def _assert_word_runner_stops_while_waiting_on_singleflight(self) -> None:
        from core import office_parse_cache as opc
        from core.task_runner import ErrorMsg, StoppedMsg

        clear_all_parse_caches()
        src = _make_sample_docx(self.work / "runner_stop.docx")
        leader_started = threading.Event()
        release_leader = threading.Event()

        def _slow_prepared() -> tuple[Path, dict[str, Any]]:
            leader_started.set()
            release_leader.wait(5)
            return _make_sample_docx(self.work / "runner_stop_built.docx"), {
                "schema": 1,
                "has_automatic_numbering": False,
                "labels_seen": 0,
                "labels_prepended": 0,
                "numbering_kept": 0,
                "joined_breaks": 0,
            }

        leader = threading.Thread(
            target=lambda: opc.get_or_build_word_prepared(
                src,
                protect_front_matter=True,
                dest_factory=lambda: self.work / "leader_prepared.docx",
                builder=_slow_prepared,
            )
        )
        leader.start()
        self.assertTrue(leader_started.wait(2))

        settings = AppSettings(
            source_lang="zh",
            target_lang="en",
            engine=EngineSettings(provider="openai", model="fake"),
        )
        runner = WordTaskRunner(
            [WordFileItem(path=src, name=src.stem, size_kb=1.0)],
            settings,
            source_root=self.work,
            batch_output_dir=str(self.work / "word_stop_out"),
            source_lang="zh",
            protect_front_matter=True,
        )
        thread_err: list[BaseException] = []

        def _run_word() -> None:
            try:
                with ExitStack() as stack:
                    stack.enter_context(
                        patch(
                            "core.word_task_runner.check_translation_api_config",
                            return_value=ApiConfigCheckResult(ok=True),
                        )
                    )
                    stack.enter_context(
                        patch("core.word_task_runner.build_engine", return_value=_DeterministicFakeEngine())
                    )
                    stack.enter_context(
                        patch("core.word_task_runner.resolve_effective_model_config", return_value=object())
                    )
                    stack.enter_context(
                        patch("core.word_task_runner.resolve_surface_rate", side_effect=pinned_surface_rate())
                    )
                    runner._run()
            except BaseException as exc:  # noqa: BLE001
                thread_err.append(exc)

        t = threading.Thread(target=_run_word)
        t.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        runner.stop()
        t.join(timeout=3)
        elapsed = time.monotonic() - t0
        release_leader.set()
        leader.join(timeout=2)

        self.assertEqual(thread_err, [])
        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 1.5)
        msgs = list(runner._queue.queue)
        self.assertTrue(any(isinstance(m, StoppedMsg) for m in msgs), f"expected StoppedMsg, got {msgs}")
        self.assertFalse(any(isinstance(m, ErrorMsg) for m in msgs), f"unexpected ErrorMsg in {msgs}")

    def _assert_excel_runner_stops_while_waiting_on_singleflight(self) -> None:
        from core import office_parse_cache as opc
        from core.task_runner import ErrorMsg, StoppedMsg

        clear_all_parse_caches()
        src = _make_sample_xlsx(self.work / "runner_stop.xlsx")
        leader_started = threading.Event()
        release_leader = threading.Event()

        def _slow_excel() -> dict[str, Any]:
            leader_started.set()
            release_leader.wait(5)
            return {
                "schema": opc.EXCEL_FACTS_SCHEMA,
                "format": "xlsx",
                "sheets": ["工程清单"],
                "worksheet_count": 1,
                "display_text_counts": {"项目编码": 1},
                "non_formula_texts": ["项目编码"],
                "marked_sources": {},
                "embedded_ok": True,
                "embedded_units": [],
                "chart_ok": True,
                "chart_texts": [],
                "new_charts": 0,
            }

        leader = threading.Thread(
            target=lambda: opc.get_or_build_excel_parse_facts(src, builder=_slow_excel)
        )
        leader.start()
        self.assertTrue(leader_started.wait(2))

        settings = AppSettings(
            source_lang="zh",
            target_lang="en",
            engine=EngineSettings(provider="openai", model="fake"),
        )
        runner = TaskRunner(
            [FileItem(path=src, name=src.stem, size_kb=1.0, sheets=["工程清单"])],
            settings,
            source_root=self.work,
            batch_output_dir=str(self.work / "excel_stop_out"),
            source_lang="zh",
        )
        thread_err: list[BaseException] = []

        def _run_excel() -> None:
            try:
                with ExitStack() as stack:
                    stack.enter_context(
                        patch(
                            "core.task_runner.check_translation_api_config",
                            return_value=ApiConfigCheckResult(ok=True),
                        )
                    )
                    stack.enter_context(
                        patch("core.task_runner.build_engine", return_value=_DeterministicFakeEngine())
                    )
                    stack.enter_context(
                        patch("core.task_runner.resolve_effective_model_config", return_value=object())
                    )
                    stack.enter_context(
                        patch("core.task_runner.resolve_surface_rate", side_effect=pinned_surface_rate())
                    )
                    runner._run()
            except BaseException as exc:  # noqa: BLE001
                thread_err.append(exc)

        t = threading.Thread(target=_run_excel)
        t.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        runner.stop()
        t.join(timeout=3)
        elapsed = time.monotonic() - t0
        release_leader.set()
        leader.join(timeout=2)

        self.assertEqual(thread_err, [])
        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 1.5)
        msgs = list(runner._queue.queue)
        self.assertTrue(any(isinstance(m, StoppedMsg) for m in msgs), f"expected StoppedMsg, got {msgs}")
        self.assertFalse(any(isinstance(m, ErrorMsg) for m in msgs), f"unexpected ErrorMsg in {msgs}")

    def _assert_adapter_runner_stops_while_waiting_on_singleflight(self) -> None:
        from core import office_parse_cache as opc
        from core.task_runner import ErrorMsg, StoppedMsg
        from core.text_translation_service import TextTranslationService

        clear_all_parse_caches()
        src = self.work / "runner_stop.pptx"
        src.write_bytes(PPT_MIXED_FIXTURE.read_bytes())
        leader_started = threading.Event()
        release_leader = threading.Event()

        def _slow_pptx() -> dict[str, Any]:
            leader_started.set()
            release_leader.wait(5)
            return {
                "schema": opc.PPTX_FACTS_SCHEMA,
                "units": [],
                "warnings": [],
                "slide_titles": {},
                "notes_broken": False,
            }

        leader = threading.Thread(
            target=lambda: opc.get_or_build_pptx_parse_facts(src, builder=_slow_pptx)
        )
        leader.start()
        self.assertTrue(leader_started.wait(2))

        manifest = load_manifest(PPTX_ADAPTER_DIR)
        host = InProcessAdapterHost(PPTX_ADAPTER_DIR, manifest)
        settings = AppSettings(
            source_lang="zh",
            target_lang="en",
            engine=EngineSettings(provider="openai", model="fake"),
        )
        service = TextTranslationService(
            settings,
            surface_key="ext:pptx",
            rate_surface="word",
            target_lang="en",
            source_lang="zh",
        )
        runner = AdapterTaskRunner(
            [_item(src)],
            host=host,
            service=service,
            source_root=self.work,
            output_dir=self.work / "ppt_stop_out",
            target_lang="en",
            source_lang="zh",
            label="PPT",
        )
        thread_err: list[BaseException] = []

        def _run_adapter() -> None:
            try:
                with (
                    patch("core.engine_dispatcher.build_role_engine", return_value=_DeterministicFakeEngine()),
                    patch("core.tm_manager.lookup_batch", return_value={}),
                    patch("core.tm_manager.insert_batch", return_value=0),
                ):
                    runner._run()
            except BaseException as exc:  # noqa: BLE001
                thread_err.append(exc)

        t = threading.Thread(target=_run_adapter)
        t.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        runner.stop()
        t.join(timeout=3)
        elapsed = time.monotonic() - t0
        release_leader.set()
        leader.join(timeout=2)

        self.assertEqual(thread_err, [])
        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 1.5)
        msgs = list(runner._queue.queue)
        self.assertTrue(any(isinstance(m, StoppedMsg) for m in msgs), f"expected StoppedMsg, got {msgs}")
        self.assertFalse(any(isinstance(m, ErrorMsg) for m in msgs), f"unexpected ErrorMsg in {msgs}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
