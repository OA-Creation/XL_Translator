"""Tests for PDF shared parse cache (PR 3, item 184):
- pdf.doc_kinds shared across count_page_kinds, pdf_component_need, classify_document
- pdf.page_extract shared across translate_page_inplace and pdf_page_text_list.read_rows
- pdf.word_docx caching for convert_pdf_to_docx and translate_pdf_via_word
- pdf.page_png caching for PdfImageTranslationRunner._render_source_page
- Encrypted PDF hard rule (0 bytes written to L2, L1 released at task end)
- Content-hash privacy (no source paths/filenames in keys, index.db, or blobs)
- Kill switch TRANSLATOR_PARSE_CACHE=0
- Fake-model end-to-end equivalence on tests/quality_bench/readme_samples/paper.pdf
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf as fitz
import pytest
from PIL import Image

import settings as settings_module
from core import parse_cache
from core.formats.pdf import (
    pdf_component,
    pdf_page_text_list,
    pdf_parse_cache,
    pdf_routes,
    pdf_word_route,
)
from core.internal_switches import (
    PDF_INPLACE_TOC_ENTRIES,
    PDF_SCAN_HIDDEN_TEXT,
    PDF_SCAN_MIXED_PAGE,
    env_name,
    is_enabled,
)
from core.formats.pdf.pdf_component_needs import pdf_component_need
from core.formats.pdf.pdf_image_translation import (
    SOURCE_TYPE_PDF,
    PdfFileItem,
    PdfImageTranslationRunner,
    _open_pdf_document,
)
from core.formats.pdf.pdf_routes import (
    KIND_DRAWING,
    KIND_SCAN,
    KIND_TEXT,
    classify_document,
    count_page_kinds,
    exceeds_word_page,
)
from core.formats.pdf.pdf_vector import extract as pdf_extract
from core.formats.pdf.pdf_vector.runner import translate_page_inplace
from core.formats.pdf.pdf_word_segments import _extract_pdf_pages

ROOT = Path(__file__).resolve().parents[1]
PAPER_PDF = ROOT / "tests" / "quality_bench" / "readme_samples" / "paper.pdf"


@pytest.fixture(autouse=True)
def isolated_parse_cache(tmp_path, monkeypatch):
    app_data = tmp_path / "app_data"
    app_data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(app_data))
    monkeypatch.setattr(settings_module, "APP_DATA_DIR", app_data)
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
    parse_cache.set_parse_cache_enabled(None)
    parse_cache.clear_process_memory_caches()
    pdf_parse_cache.clear_pdf_parse_cache_state()
    yield app_data
    parse_cache.set_parse_cache_enabled(None)
    parse_cache.clear_process_memory_caches()
    pdf_parse_cache.clear_pdf_parse_cache_state()


def _make_sample_pdf(path: Path, *, text_lines: list[str] | None = None, encrypt_owner: str = "", encrypt_user: str = "") -> Path:
    lines = text_lines or [
        "Introduction to Structural Concrete Engineering Standards",
        "This document describes inspection requirements for concrete structures.",
        "All measurements are given in millimeters unless stated otherwise.",
    ]
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 22
    # Page 2: simple scan image page
    buf = BytesIO()
    Image.new("RGB", (300, 400), (240, 240, 240)).save(buf, format="PNG")
    page2 = doc.new_page(width=595, height=842)
    page2.insert_image(page2.rect, stream=buf.getvalue())
    if encrypt_owner or encrypt_user:
        doc.save(
            path,
            encryption=int(getattr(fitz, "PDF_ENCRYPT_AES_256", 4)),
            owner_pw=encrypt_owner or "owner-secret",
            user_pw=encrypt_user,
        )
    else:
        doc.save(path)
    doc.close()
    return path


def _l2_file_bytes_total(root: Path) -> int:
    if not root.exists():
        return 0
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def _fake_translate(texts: list[str], *_args, **_kwargs) -> dict[str, str]:
    return {t: f"Traduction: {t}" for t in texts}


def _render_pdf_pages_rgb(pdf_path: Path, dpi: int = 96) -> list[tuple[int, int, bytes]]:
    pages: list[tuple[int, int, bytes]] = []
    with fitz.open(pdf_path) as doc:
        for page in doc:
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            pages.append((pix.width, pix.height, bytes(pix.samples)))
    return pages


# ── 1. pdf.doc_kinds sharing & invalidation ───────────────────────────────────


def test_doc_kinds_shared_across_count_preflight_and_classify(tmp_path, monkeypatch):
    pdf = _make_sample_pdf(tmp_path / "sample.pdf")
    pdfium_calls = 0
    orig_pdfium = pdf_routes.classify_page_pdfium

    def counting_pdfium(*args, **kwargs):
        nonlocal pdfium_calls
        pdfium_calls += 1
        return orig_pdfium(*args, **kwargs)

    monkeypatch.setattr(pdf_routes, "classify_page_pdfium", counting_pdfium)

    # 1) Cold count_page_kinds populates pdf.doc_kinds (2 pages)
    counts = count_page_kinds(pdf)
    assert counts.text == 1
    assert counts.scan == 1
    assert pdfium_calls == 2
    assert parse_cache.default_parse_cache().disk.entry_count() == 1

    # 2) pdf_component_need reuses the exact same pdf.doc_kinds cache entry (0 extra calls)
    item = SimpleNamespace(path=pdf, name=pdf.name, relative_path=pdf.name, source_type="pdf")
    pdf_settings = SimpleNamespace(translation_route="auto", target_lang="zh")
    need = pdf_component_need([item], pdf_settings, image_available=True)
    assert need.pages == 1
    assert pdfium_calls == 2

    # 3) classify_document without PyMuPDF reuses the exact same entry (even after clearing L1!)
    parse_cache.default_parse_cache().clear_memory()
    monkeypatch.setattr(pdf_component, "is_available", lambda refresh=False: False)
    doc_kind = classify_document(pdf, is_oversized=exceeds_word_page)
    assert [p.kind for p in doc_kind.pages] == [KIND_TEXT, KIND_SCAN]
    assert pdfium_calls == 2

    # 4) Copied/renamed file with identical bytes still hits cache
    copied = tmp_path / "other_folder" / "renamed_copy.pdf"
    copied.parent.mkdir()
    shutil.copy2(pdf, copied)
    counts_copy = count_page_kinds(copied)
    assert counts_copy == counts
    assert pdfium_calls == 2

    # 5) Editing content invalidates automatically
    _make_sample_pdf(
        copied,
        text_lines=[
            "Completely revised content with more words so content hash changes.",
            "Second paragraph of revised document for verification.",
        ],
    )
    count_page_kinds(copied)
    assert pdfium_calls == 4


def test_doc_kinds_fitz_cache_and_switch_invalidation(tmp_path, monkeypatch):
    pdf = _make_sample_pdf(tmp_path / "fitz_doc.pdf")
    fitz_calls = 0
    orig_fitz = pdf_routes.classify_page

    def counting_fitz(*args, **kwargs):
        nonlocal fitz_calls
        fitz_calls += 1
        return orig_fitz(*args, **kwargs)

    monkeypatch.setattr(pdf_routes, "classify_page", counting_fitz)

    # Cold classify_document (PyMuPDF available)
    d1 = classify_document(pdf, is_oversized=exceeds_word_page)
    assert fitz_calls == 2

    # Warm hit from L2 after clearing L1 memory
    parse_cache.default_parse_cache().clear_memory()
    d2 = classify_document(pdf, is_oversized=exceeds_word_page)
    assert fitz_calls == 2
    assert d2.to_dict() == d1.to_dict()

    # Toggling PDF_SCAN_HIDDEN_TEXT invalidates key and rebuilds
    toggled_hidden = "0" if is_enabled(PDF_SCAN_HIDDEN_TEXT) else "1"
    monkeypatch.setenv(env_name(PDF_SCAN_HIDDEN_TEXT), toggled_hidden)
    d3 = classify_document(pdf, is_oversized=exceeds_word_page)
    assert fitz_calls == 4
    assert len(d3.pages) == 2
    monkeypatch.delenv(env_name(PDF_SCAN_HIDDEN_TEXT), raising=False)

    # Toggling PDF_SCAN_MIXED_PAGE invalidates key and rebuilds
    toggled_mixed = "0" if is_enabled(PDF_SCAN_MIXED_PAGE) else "1"
    monkeypatch.setenv(env_name(PDF_SCAN_MIXED_PAGE), toggled_mixed)
    d4 = classify_document(pdf, is_oversized=exceeds_word_page)
    assert fitz_calls == 6
    assert len(d4.pages) == 2
    monkeypatch.delenv(env_name(PDF_SCAN_MIXED_PAGE), raising=False)

    # Custom is_oversized predicate bypasses cache without poisoning it
    def always_oversized(_w: float, _h: float) -> bool:
        return True

    d_custom = classify_document(pdf, is_oversized=always_oversized)
    assert fitz_calls == 8
    assert d_custom.pages[0].kind == KIND_DRAWING
    # Normal call still hits original cached text result
    d5 = classify_document(pdf, is_oversized=exceeds_word_page)
    assert fitz_calls == 8
    assert d5.pages[0].kind == KIND_TEXT


# ── 2. pdf.page_extract caching & cross-route sharing ─────────────────────────


def test_page_extract_cached_across_inplace_retry_route_fallback_and_switch(tmp_path, monkeypatch):
    pdf = _make_sample_pdf(tmp_path / "extract_doc.pdf")
    extract_calls = 0
    orig_run = pdf_extract.run

    def counting_run(*args, **kwargs):
        nonlocal extract_calls
        extract_calls += 1
        return orig_run(*args, **kwargs)

    monkeypatch.setattr(pdf_extract, "run", counting_run)

    # Cold in-place run on page 0 (Latin target language so Linux CI without CJK fonts writes back)
    res1 = translate_page_inplace(
        pdf,
        0,
        tmp_path / "work1",
        translate=_fake_translate,
        source_lang="en",
        target_lang="fr",
        native_only=True,
    )
    assert res1.ok
    assert res1.written > 0
    assert extract_calls == 1

    # Warm in-place run with a DIFFERENT target language (after clearing L1 -> reads L2)
    parse_cache.default_parse_cache().clear_memory()
    res2 = translate_page_inplace(
        pdf,
        0,
        tmp_path / "work2",
        translate=_fake_translate,
        source_lang="en",
        target_lang="de",
        native_only=True,
    )
    assert res2.ok
    assert extract_calls == 1

    # Route fallback: pdf_page_text_list.read_rows on same source_pdf + page_index hits same entry!
    page_pdf = pdf_page_text_list.make_page_pdf(
        tmp_path / "work3" / "page.pdf",
        source_pdf=pdf,
        page_index=0,
    )
    rows, lang = pdf_page_text_list.read_rows(
        page_pdf,
        tmp_path / "work3",
        source_pdf=pdf,
        page_index=0,
    )
    assert rows
    assert lang == "en"
    assert extract_calls == 1

    # Switch PDF_INPLACE_TOC_ENTRIES toggles key -> cache miss
    toggled_toc = "0" if is_enabled(PDF_INPLACE_TOC_ENTRIES) else "1"
    monkeypatch.setenv(env_name(PDF_INPLACE_TOC_ENTRIES), toggled_toc)
    pdf_page_text_list.read_rows(
        page_pdf,
        tmp_path / "work4",
        source_pdf=pdf,
        page_index=0,
    )
    assert extract_calls == 2
    monkeypatch.delenv(env_name(PDF_INPLACE_TOC_ENTRIES), raising=False)


def test_page_extract_ocr_reader_versioning_and_ephemeral_isolation(tmp_path):
    pdf = _make_sample_pdf(tmp_path / "ocr_doc.pdf")
    ocr_calls = 0

    def versioned_reader(_gray, _progress=None, packs=(), own=""):
        nonlocal ocr_calls
        ocr_calls += 1
        return []

    versioned_reader.packs = frozenset()  # type: ignore[attr-defined]
    versioned_reader.cache_version = "fake-ppocr-v1"  # type: ignore[attr-defined]

    translate_page_inplace(
        pdf,
        0,
        tmp_path / "w1",
        translate=_fake_translate,
        source_lang="en",
        target_lang="fr",
        ocr_reader=versioned_reader,
    )
    assert ocr_calls == 1

    # Clear L1 -> warm L2 hit skips OCR completely
    parse_cache.default_parse_cache().clear_memory()
    translate_page_inplace(
        pdf,
        0,
        tmp_path / "w2",
        translate=_fake_translate,
        source_lang="en",
        target_lang="fr",
        ocr_reader=versioned_reader,
    )
    assert ocr_calls == 1

    # Bumping cache_version invalidates L2 entry
    versioned_reader.cache_version = "fake-ppocr-v2"  # type: ignore[attr-defined]
    translate_page_inplace(
        pdf,
        0,
        tmp_path / "w3",
        translate=_fake_translate,
        source_lang="en",
        target_lang="fr",
        ocr_reader=versioned_reader,
    )
    assert ocr_calls == 2

    # Ephemeral mock reader without cache_version must NOT write to L2
    entries_before = parse_cache.default_parse_cache().disk.entry_count()

    def ephemeral_reader(_gray, _progress=None, packs=(), own=""):
        return []

    ephemeral_reader.packs = frozenset()  # type: ignore[attr-defined]
    translate_page_inplace(
        pdf,
        0,
        tmp_path / "w4",
        translate=_fake_translate,
        source_lang="en",
        target_lang="fr",
        ocr_reader=ephemeral_reader,
    )
    assert parse_cache.default_parse_cache().disk.entry_count() == entries_before


# ── 3. pdf.word_docx caching, locale scoping, prune resilience, SingleFlight ──


def test_word_docx_cache_hits_locale_scoping_and_segment_stability(tmp_path, monkeypatch):
    from docx import Document

    pdf = _make_sample_pdf(tmp_path / "word_src.pdf")
    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    convert_calls = 0

    def fake_convert_plugin(_where, _pdf_path, docx_path, _timeout):
        nonlocal convert_calls
        convert_calls += 1
        doc = Document()
        doc.add_paragraph(f"Converted body call {convert_calls}")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert_plugin)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    out1 = tmp_path / "out1.docx"
    out2 = tmp_path / "out2.docx"
    out_en = tmp_path / "out_en.docx"
    out_fr = tmp_path / "out_fr.docx"
    out_tw = tmp_path / "out_tw.docx"

    # Cold zh -> converts once
    pdf_word_route.convert_pdf_to_docx(pdf, out1, target_lang="zh")
    assert convert_calls == 1

    # Warm zh-cn (same east_asian_locale "zh-CN") -> byte-identical cache hit
    pdf_word_route.convert_pdf_to_docx(pdf, out2, target_lang="zh-cn")
    assert convert_calls == 1
    assert out1.read_bytes() == out2.read_bytes()

    # Non-East-Asian target languages ("en" and "fr") share east_asian_locale ""
    pdf_word_route.convert_pdf_to_docx(pdf, out_en, target_lang="en")
    assert convert_calls == 2
    pdf_word_route.convert_pdf_to_docx(pdf, out_fr, target_lang="fr")
    assert convert_calls == 2
    assert out_en.read_bytes() == out_fr.read_bytes()

    # Traditional Chinese ("zh-TW") gets its own font/locale entry
    pdf_word_route.convert_pdf_to_docx(pdf, out_tw, target_lang="zh-TW")
    assert convert_calls == 3

    # Segment PDFs extracted at different seconds still hit cache via stable_pdf_content_hash
    seg1 = tmp_path / "seg1.pdf"
    seg2 = tmp_path / "seg2.pdf"
    _extract_pdf_pages(pdf, seg1, 1, 1)
    time.sleep(1.1)
    _extract_pdf_pages(pdf, seg2, 1, 1)
    assert seg1.read_bytes() != seg2.read_bytes()
    seg_out1 = tmp_path / "seg_out1.docx"
    seg_out2 = tmp_path / "seg_out2.docx"
    pdf_word_route.convert_pdf_to_docx(seg1, seg_out1, target_lang="zh")
    assert convert_calls == 4
    pdf_word_route.convert_pdf_to_docx(seg2, seg_out2, target_lang="zh")
    assert convert_calls == 4
    assert seg_out1.read_bytes() == seg_out2.read_bytes()


def test_word_docx_handles_concurrent_prune_and_singleflight(tmp_path, monkeypatch):
    from docx import Document

    pdf = _make_sample_pdf(tmp_path / "sf.pdf")
    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    started = threading.Event()
    release = threading.Event()
    convert_calls = 0
    lock = threading.Lock()

    def slow_convert(_where, _pdf_path, docx_path, _timeout):
        nonlocal convert_calls
        with lock:
            convert_calls += 1
        started.set()
        release.wait(timeout=5.0)
        doc = Document()
        doc.add_paragraph("Shared conversion output")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", slow_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    out_a = tmp_path / "a.docx"
    out_b = tmp_path / "b.docx"
    errors: list[BaseException] = []

    def run_one(dest: Path) -> None:
        try:
            pdf_word_route.convert_pdf_to_docx(pdf, dest, target_lang="zh")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=run_one, args=(out_a,))
    t2 = threading.Thread(target=run_one, args=(out_b,))
    t1.start()
    assert started.wait(timeout=5.0)
    t2.start()
    time.sleep(0.1)
    release.set()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert not errors
    assert convert_calls == 1
    assert out_a.is_file() and out_b.is_file()
    assert out_a.read_bytes() == out_b.read_bytes()

    # Simulate concurrent prune deleting blob right after get_blob_path returns it
    orig_get_blob = parse_cache.SharedParseCache.get_blob_path

    def vanished_blob(self, cache_key: str, *, allow_disk_cache: bool = True):
        blob = orig_get_blob(self, cache_key, allow_disk_cache=allow_disk_cache)
        if blob is not None and blob.exists():
            blob.unlink()
        return blob

    monkeypatch.setattr(parse_cache.SharedParseCache, "get_blob_path", vanished_blob)
    out_c = tmp_path / "c.docx"
    pdf_word_route.convert_pdf_to_docx(pdf, out_c, target_lang="zh")
    assert convert_calls == 2
    assert out_c.is_file() and out_c.stat().st_size > 0


# ── 4. pdf.page_png caching ───────────────────────────────────────────────────


def test_page_png_cache_hits_and_preserves_scan_rotation(tmp_path):
    from settings import AppSettings

    pdf = _make_sample_pdf(tmp_path / "render_src.pdf")
    item = PdfFileItem(
        path=pdf,
        name=pdf.stem,
        size_kb=1.0,
        page_count=2,
        source_type=SOURCE_TYPE_PDF,
        relative_path=pdf.name,
        format="pdf",
    )
    settings = AppSettings()
    settings.pdf.translation_route = "image"
    runner = PdfImageTranslationRunner([item], settings)

    render_calls = 0
    doc = _open_pdf_document(pdf)
    try:
        orig_get_page = doc.get_page

        def counting_get_page(index: int):
            page = orig_get_page(index)
            orig_render = page.render

            def wrapped_render(*args, **kwargs):
                nonlocal render_calls
                render_calls += 1
                return orig_render(*args, **kwargs)

            setattr(page, "render", wrapped_render)
            return page

        setattr(doc, "get_page", counting_get_page)

        dir1 = tmp_path / "run1_pages"
        rec1 = runner._render_source_page(
            doc,
            page_index=0,
            page_count=2,
            source_pages_dir=dir1,
            file_name=pdf.name,
            source_pdf=str(pdf),
            source_path_key=str(pdf),
        )
        assert render_calls == 1
        png1 = Path(rec1.source_image_path)
        assert png1.is_file()

        # Warm render in a fresh output directory: 0 pdfium page.render calls, byte-identical PNG
        dir2 = tmp_path / "run2_pages"
        rec2 = runner._render_source_page(
            doc,
            page_index=0,
            page_count=2,
            source_pages_dir=dir2,
            file_name=pdf.name,
            source_pdf=str(pdf),
            source_path_key=str(pdf),
        )
        assert render_calls == 1
        png2 = Path(rec2.source_image_path)
        assert png2.read_bytes() == png1.read_bytes()
        assert (rec2.source_width_px, rec2.source_height_px) == (rec1.source_width_px, rec1.source_height_px)

        # Warm render with scan rotation detected still straightens and records rotation
        dir3 = tmp_path / "run3_pages"
        with patch.object(runner, "_detect_scan_page_rotation", return_value=90):
            rec3 = runner._render_source_page(
                doc,
                page_index=0,
                page_count=2,
                source_pages_dir=dir3,
                file_name=pdf.name,
                source_pdf=str(pdf),
                source_path_key=str(pdf),
            )
        assert render_calls == 1
        assert runner._scan_page_rotations[(str(pdf), 1)] == 90
        assert (rec3.source_width_px, rec3.source_height_px) == (rec1.source_height_px, rec1.source_width_px)
    finally:
        doc.close()


# ── 5. Encrypted PDF hard rule (0 bytes to L2) ───────────────────────────────


def test_encrypted_pdf_writes_zero_bytes_to_l2_across_all_caches(tmp_path, monkeypatch):
    from docx import Document

    from settings import AppSettings

    enc_owner = _make_sample_pdf(tmp_path / "encrypted_owner.pdf", encrypt_owner="owner-pw", encrypt_user="")
    enc_user = _make_sample_pdf(tmp_path / "encrypted_user.pdf", encrypt_owner="owner-pw", encrypt_user="user-pw")

    assert pdf_parse_cache.is_pdf_encrypted(enc_owner) is True
    assert pdf_parse_cache.is_pdf_encrypted(enc_user) is True

    cache = parse_cache.default_parse_cache()
    l2_root = cache.root

    # 1) pdf.doc_kinds (pdfium + fitz)
    counts = count_page_kinds(enc_owner)
    assert counts.text == 1
    assert counts.scan == 1
    item_ns = SimpleNamespace(path=enc_owner, name=enc_owner.name, relative_path=enc_owner.name, source_type="pdf")
    need = pdf_component_need([item_ns], SimpleNamespace(translation_route="auto", target_lang="zh"), image_available=True)
    assert need.pages == 1
    doc_kind = classify_document(enc_owner, is_oversized=exceeds_word_page)
    assert [p.kind for p in doc_kind.pages] == [KIND_TEXT, KIND_SCAN]
    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(l2_root) == 0

    # 2) pdf.page_extract (in-place + page_text_list)
    res = translate_page_inplace(
        enc_owner,
        0,
        tmp_path / "enc_inplace",
        translate=_fake_translate,
        source_lang="en",
        target_lang="fr",
        native_only=True,
    )
    assert res.ok
    page_pdf = pdf_page_text_list.make_page_pdf(tmp_path / "enc_ptl" / "page.pdf", source_pdf=enc_owner, page_index=0)
    rows, _lang = pdf_page_text_list.read_rows(page_pdf, tmp_path / "enc_ptl", source_pdf=enc_owner, page_index=0)
    assert rows
    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(l2_root) == 0

    # 3) pdf.word_docx (direct AND via segment extracted from encrypted PDF)
    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    def fake_convert_plugin(_where, _pdf_path, docx_path, _timeout):
        doc = Document()
        doc.add_paragraph("Encrypted docx content")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert_plugin)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    pdf_word_route.convert_pdf_to_docx(enc_owner, tmp_path / "enc_direct.docx", target_lang="zh")
    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(l2_root) == 0

    # Segment extracted by _extract_pdf_pages strips encryption, but translate_pdf_via_word
    # inspects term_file_paths=[enc_owner] and still forces allow_disk_cache=False!
    seg_pdf = tmp_path / "enc_seg.pdf"
    _extract_pdf_pages(enc_owner, seg_pdf, 1, 1)
    assert pdf_parse_cache.is_pdf_encrypted(seg_pdf) is False
    monkeypatch.setattr(pdf_word_route, "convert_pdf_to_docx", pdf_word_route.convert_pdf_to_docx)
    settings = AppSettings()
    with patch("core.word_task_runner.WordTaskRunner") as mock_runner_cls:
        mock_runner = mock_runner_cls.return_value
        mock_runner.needs_poll.return_value = False
        mock_runner.batch_stats = None
        pdf_word_route.translate_pdf_via_word(
            seg_pdf,
            tmp_path / "enc_word_work",
            tmp_path / "enc_word_final.docx",
            settings,
            source_lang="en",
            should_stop=lambda: False,
            log=lambda _lvl, _msg: None,
            term_file_paths=[enc_owner],
        )
    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(l2_root) == 0

    # 4) pdf.page_png
    item = PdfFileItem(
        path=enc_owner,
        name=enc_owner.stem,
        size_kb=1.0,
        page_count=2,
        source_type=SOURCE_TYPE_PDF,
        relative_path=enc_owner.name,
        format="pdf",
    )
    settings.pdf.translation_route = "image"
    runner = PdfImageTranslationRunner([item], settings)
    doc = _open_pdf_document(enc_owner)
    try:
        rec = runner._render_source_page(
            doc,
            page_index=0,
            page_count=2,
            source_pages_dir=tmp_path / "enc_pngs",
            file_name=enc_owner.name,
            source_pdf=str(enc_owner),
            source_path_key=str(enc_owner),
        )
        assert Path(rec.source_image_path).is_file()
    finally:
        doc.close()

    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(l2_root) == 0

    # Outside task_scope(), encrypted PDF entries are not retained in L1 at all.
    assert cache.memory.stats()["light_entries"] == 0

    # Inside task_scope(), encrypted PDF L1 entries are reused during the task and
    # released automatically when task_scope() exits.
    with parse_cache.task_scope():
        classify_document(enc_owner, is_oversized=exceeds_word_page)
        assert cache.memory.stats()["light_entries"] > 0
        assert cache.disk.entry_count() == 0
    assert cache.memory.stats()["light_entries"] == 0
    assert _l2_file_bytes_total(l2_root) == 0


# ── 6. Privacy: no source paths or filenames in L2 index or blobs ─────────────


def test_l2_contains_no_source_paths_or_filenames(tmp_path):
    canary_dir = tmp_path / "CANARY_CLIENT_DIR_4242"
    canary_dir.mkdir()
    pdf = _make_sample_pdf(canary_dir / "SECRET_DRAWING_XYZ987.pdf")

    count_page_kinds(pdf)
    classify_document(pdf, is_oversized=exceeds_word_page)
    translate_page_inplace(
        pdf,
        0,
        tmp_path / "work_priv",
        translate=_fake_translate,
        source_lang="en",
        target_lang="fr",
        native_only=True,
    )

    cache = parse_cache.default_parse_cache()
    root = cache.root
    assert cache.disk.entry_count() >= 3

    # Inspect SQLite index.db rows
    with sqlite3.connect(str(root / "index.db")) as conn:
        rows = conn.execute("SELECT * FROM cache_entries").fetchall()
    serialized_rows = repr(rows)
    assert "SECRET_DRAWING_XYZ987" not in serialized_rows
    assert "CANARY_CLIENT_DIR_4242" not in serialized_rows

    # Inspect every file on disk (raw bytes + decompressed Tier A blobs)
    for file_path in root.rglob("*"):
        if not file_path.is_file():
            continue
        assert "SECRET_DRAWING_XYZ987" not in file_path.name
        assert "CANARY_CLIENT_DIR_4242" not in str(file_path)
        raw = file_path.read_bytes()
        assert b"SECRET_DRAWING_XYZ987" not in raw
        assert b"CANARY_CLIENT_DIR_4242" not in raw
        if file_path.name.endswith(".json.zlib"):
            decoded_text = repr(parse_cache.decode_json_zlib(raw))
            assert "SECRET_DRAWING_XYZ987" not in decoded_text
            assert "CANARY_CLIENT_DIR_4242" not in decoded_text


# ── 7. Kill switch TRANSLATOR_PARSE_CACHE=0 ───────────────────────────────────


def test_kill_switch_disables_all_pdf_caches(tmp_path, monkeypatch):
    from docx import Document

    pdf = _make_sample_pdf(tmp_path / "kill.pdf")
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")
    assert parse_cache.parse_cache_enabled() is False

    extract_calls = 0
    orig_run = pdf_extract.run

    def counting_run(*args, **kwargs):
        nonlocal extract_calls
        extract_calls += 1
        return orig_run(*args, **kwargs)

    monkeypatch.setattr(pdf_extract, "run", counting_run)

    count_page_kinds(pdf)
    classify_document(pdf, is_oversized=exceeds_word_page)
    translate_page_inplace(
        pdf, 0, tmp_path / "k1", translate=_fake_translate, source_lang="en", target_lang="fr", native_only=True
    )
    translate_page_inplace(
        pdf, 0, tmp_path / "k2", translate=_fake_translate, source_lang="en", target_lang="fr", native_only=True
    )
    assert extract_calls == 2

    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    conv_calls = 0

    def fake_convert(_where, _pdf_path, docx_path, _timeout):
        nonlocal conv_calls
        conv_calls += 1
        doc = Document()
        doc.add_paragraph("Kill switch doc")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    pdf_word_route.convert_pdf_to_docx(pdf, tmp_path / "k1.docx", target_lang="zh")
    pdf_word_route.convert_pdf_to_docx(pdf, tmp_path / "k2.docx", target_lang="zh")
    assert conv_calls == 2

    cache = parse_cache.default_parse_cache()
    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(cache.root) == 0


# ── 8. Fake-model output equivalence on repo fixture paper.pdf ────────────────


@pytest.mark.skipif(not PAPER_PDF.is_file(), reason="paper.pdf fixture not present")
def test_paper_pdf_fake_model_output_identical_off_cold_warm(tmp_path, monkeypatch):
    # 1) Classify + in-place translate both pages of paper.pdf: cache=0 vs cache=1 (cold) vs cache=1 (warm L2)
    def run_inplace_pass(tag: str) -> tuple[dict, list[dict], list[str], list[tuple[int, int, bytes]]]:
        doc_kind = classify_document(PAPER_PDF, is_oversized=exceeds_word_page)
        results = []
        texts = []
        images = []
        for idx in range(doc_kind.page_count):
            res = translate_page_inplace(
                PAPER_PDF,
                idx,
                tmp_path / f"inplace_{tag}_p{idx}",
                translate=_fake_translate,
                source_lang="en",
                target_lang="fr",
                native_only=True,
            )
            assert res.ok
            assert res.written > 0
            results.append(
                {
                    "ok": res.ok,
                    "written": res.written,
                    "kept": res.kept,
                    "review": res.review,
                    "not_written": res.not_written,
                    "overflow_written": res.overflow_written,
                    "source_lang": res.source_lang,
                }
            )
            out_pdf = Path(res.output_pdf)
            with fitz.open(out_pdf) as out_doc:
                texts.append(out_doc[0].get_text("text"))
            images.extend(_render_pdf_pages_rgb(out_pdf, dpi=96))
        return doc_kind.to_dict(), results, texts, images

    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")
    off_kind, off_res, off_texts, off_imgs = run_inplace_pass("off")

    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
    cold_kind, cold_res, cold_texts, cold_imgs = run_inplace_pass("cold")

    # Clear L1 to prove warm pass exercises L2 disk deserialization
    parse_cache.default_parse_cache().clear_memory()
    warm_kind, warm_res, warm_texts, warm_imgs = run_inplace_pass("warm")

    assert off_kind == cold_kind == warm_kind
    assert off_res == cold_res == warm_res
    assert off_texts == cold_texts == warm_texts
    assert off_imgs == cold_imgs == warm_imgs

    # 2) Render source page PNGs (pdf.page_png): cache=0 vs cache=1 (cold) vs cache=1 (warm)
    from settings import AppSettings

    item = PdfFileItem(
        path=PAPER_PDF,
        name=PAPER_PDF.stem,
        size_kb=260.0,
        page_count=2,
        source_type=SOURCE_TYPE_PDF,
        relative_path=PAPER_PDF.name,
        format="pdf",
    )
    settings = AppSettings()
    settings.pdf.translation_route = "image"
    runner = PdfImageTranslationRunner([item], settings)

    def render_all(tag: str) -> list[bytes]:
        doc = _open_pdf_document(PAPER_PDF)
        try:
            out: list[bytes] = []
            for idx in range(len(doc)):
                rec = runner._render_source_page(
                    doc,
                    page_index=idx,
                    page_count=len(doc),
                    source_pages_dir=tmp_path / f"png_{tag}",
                    file_name=PAPER_PDF.name,
                    source_pdf=str(PAPER_PDF),
                    source_path_key=str(PAPER_PDF),
                )
                out.append(Path(rec.source_image_path).read_bytes())
            return out
        finally:
            doc.close()

    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")
    png_off = render_all("off")
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
    png_cold = render_all("cold")
    png_warm = render_all("warm")
    assert png_off == png_cold == png_warm

    # 3) Real pdf2docx conversion on paper.pdf (pdf.word_docx): cache=0 vs cache=1 (cold) vs cache=1 (warm)
    from docx import Document

    pdf2docx_bin = shutil.which("pdf2docx") or str(Path(fitz.__file__).resolve().parents[2] / "bin" / "pdf2docx")
    if not Path(pdf2docx_bin).is_file():
        import sys

        candidate = Path(sys.executable).parent / "pdf2docx"
        if candidate.is_file():
            pdf2docx_bin = str(candidate)
    if Path(pdf2docx_bin).is_file():
        monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", Path(pdf2docx_bin)))

        def docx_text_snapshot(path: Path) -> tuple[list[str], list[list[str]]]:
            doc = Document(str(path))
            paras = [p.text for p in doc.paragraphs]
            tables = [[cell.text for row in tbl.rows for cell in row.cells] for tbl in doc.tables]
            return paras, tables

        from core.formats.pdf.pdf_word_formulas import read_pictured_regions

        out_off = tmp_path / "paper_off.docx"
        out_cold = tmp_path / "paper_cold.docx"
        out_warm = tmp_path / "paper_warm.docx"

        monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "0")
        pdf_word_route.convert_pdf_to_docx(PAPER_PDF, out_off, target_lang="zh")
        monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
        pdf_word_route.convert_pdf_to_docx(PAPER_PDF, out_cold, target_lang="zh")
        parse_cache.default_parse_cache().clear_memory()
        pdf_word_route.convert_pdf_to_docx(PAPER_PDF, out_warm, target_lang="zh")

        assert docx_text_snapshot(out_off) == docx_text_snapshot(out_cold) == docx_text_snapshot(out_warm)
        assert out_cold.read_bytes() == out_warm.read_bytes()
        assert read_pictured_regions(out_off) == read_pictured_regions(out_cold) == read_pictured_regions(out_warm)
        assert read_pictured_regions(out_warm)  # paper.pdf has formula picture regions


# ── 9. PR #704 review fixes ───────────────────────────────────────────────────


def test_parser_ver_tracks_app_version_and_pdf_source(tmp_path, monkeypatch):
    """Upgrading the app (or changing PDF parsing code) must not reuse old cache entries."""
    parse_cache.set_parse_cache_enabled(True)
    pdf = _make_sample_pdf(tmp_path / "ver.pdf")

    calls = 0

    def builder():
        nonlocal calls
        calls += 1
        return [(595.0, 842.0)], [pdf_routes.PageKind(page_number=1, kind=KIND_TEXT, oversized=False)]

    pdf_parse_cache.pdf_code_fingerprint.cache_clear()
    try:
        pdf_parse_cache.get_or_build_pdf_doc_kinds(pdf, engine="fitz", builder=builder)
        parse_cache.clear_process_memory_caches()
        pdf_parse_cache.get_or_build_pdf_doc_kinds(pdf, engine="fitz", builder=builder)
        assert calls == 1  # same version: L2 hit

        monkeypatch.setattr(parse_cache, "APP_VERSION", "999.0.0")
        parse_cache.clear_process_memory_caches()
        pdf_parse_cache.get_or_build_pdf_doc_kinds(pdf, engine="fitz", builder=builder)
        assert calls == 2  # new version: rebuilt, old entry not reused

        # A change to the PDF parsing source also changes the code fingerprint.
        fake_core = tmp_path / "fake_core"
        (fake_core / "pdf_vector").mkdir(parents=True)
        (fake_core / "pdf_routes.py").write_text("A = 1\n", encoding="utf-8")
        (fake_core / "pdf_vector" / "extract.py").write_text("B = 1\n", encoding="utf-8")
        monkeypatch.setattr(pdf_parse_cache, "__file__", str(fake_core / "pdf_parse_cache.py"))
        pdf_parse_cache.pdf_code_fingerprint.cache_clear()
        parse_cache.clear_process_memory_caches()
        before = pdf_parse_cache.pdf_code_fingerprint()
        (fake_core / "pdf_vector" / "extract.py").write_text("B = 22\n", encoding="utf-8")
        pdf_parse_cache.pdf_code_fingerprint.cache_clear()
        parse_cache.clear_process_memory_caches()
        assert pdf_parse_cache.pdf_code_fingerprint() != before
    finally:
        pdf_parse_cache.pdf_code_fingerprint.cache_clear()


def test_word_route_skips_encryption_probe_when_cache_off(tmp_path, monkeypatch):
    """With the cache off, translate_pdf_via_word must not hash/open the PDF for an encryption check."""
    from settings import AppSettings

    parse_cache.set_parse_cache_enabled(False)
    pdf = _make_sample_pdf(tmp_path / "off.pdf")
    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    probes: list[Path] = []

    def fail_probe(path, **_kwargs):
        probes.append(Path(path))
        return False

    def stop_convert(_where, _pdf_path, _docx_path, _timeout):
        raise pdf_word_route.WordRouteStopped()

    monkeypatch.setattr(pdf_parse_cache, "is_pdf_encrypted", fail_probe)
    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", stop_convert)

    result = pdf_word_route.translate_pdf_via_word(
        pdf, tmp_path / "work", tmp_path / "out.docx", AppSettings(),
        source_lang="en", should_stop=lambda: False, log=lambda *_a: None,
        term_file_paths=[pdf],
    )
    assert result.stopped
    assert probes == []

    # With the cache on, disk_cache_allowed probes encryption inside pdf_parse_cache.
    parse_cache.set_parse_cache_enabled(True)
    pdf_word_route.translate_pdf_via_word(
        pdf, tmp_path / "work2", tmp_path / "out2.docx", AppSettings(),
        source_lang="en", should_stop=lambda: False, log=lambda *_a: None,
        term_file_paths=[pdf],
    )
    assert pdf in probes


@pytest.mark.timeout(60, method="thread")
def test_corrupt_cached_page_png_is_dropped_and_rerendered(tmp_path):
    from settings import AppSettings

    parse_cache.set_parse_cache_enabled(True)
    pdf = _make_sample_pdf(tmp_path / "corrupt_src.pdf")
    item = PdfFileItem(
        path=pdf, name=pdf.stem, size_kb=1.0, page_count=2, source_type=SOURCE_TYPE_PDF,
        relative_path=pdf.name, format="pdf",
    )
    settings = AppSettings()
    settings.pdf.translation_route = "image"
    runner = PdfImageTranslationRunner([item], settings)

    def render(doc, out_dir):
        return runner._render_source_page(
            doc, page_index=0, page_count=2, source_pages_dir=out_dir, file_name=pdf.name,
            source_pdf=str(pdf), source_path_key=str(pdf),
        )

    def _find_png_blobs(root: Path) -> list[Path]:
        return sorted(root.rglob("*.png"))

    doc = _open_pdf_document(pdf)
    try:
        rec1 = render(doc, tmp_path / "r1")
        good = Path(rec1.source_image_path).read_bytes()
        cache = parse_cache.default_parse_cache()
        blobs = _find_png_blobs(cache.root)
        assert len(blobs) == 1
        blob = blobs[0]

        # Same size on disk, garbage content: the size-only disk check still passes.
        blob.write_bytes(b"\x00" * len(good))
        rec2 = render(doc, tmp_path / "r2")
        assert rec2.status == "rendered"
        assert Path(rec2.source_image_path).read_bytes() == good
        assert (rec2.source_width_px, rec2.source_height_px) == (rec1.source_width_px, rec1.source_height_px)

        # The re-render stored a good copy again, which the next run uses.
        blobs = _find_png_blobs(cache.root)
        assert len(blobs) == 1
        actual_blob = blobs[0].read_bytes()
        assert len(actual_blob) == len(good)
        assert actual_blob == good

        # A valid PNG with the wrong pixel size is rejected and re-rendered as well.
        buf = BytesIO()
        Image.new("RGB", (10, 10), (0, 0, 0)).save(buf, format="PNG")
        blobs[0].write_bytes(buf.getvalue())
        render_calls = 0

        def fresh_render() -> Image.Image:
            nonlocal render_calls
            render_calls += 1
            return Image.new("RGB", (rec1.source_width_px, rec1.source_height_px), (200, 200, 200))

        img = pdf_parse_cache.render_page_png(
            pdf,
            page_index=0,
            dpi=rec1.render_dpi,
            dest_path=tmp_path / "probe.png",
            render_fn=fresh_render,
            expected_size=(rec1.source_width_px, rec1.source_height_px),
        )
        assert render_calls == 1
        assert img.size == (rec1.source_width_px, rec1.source_height_px)
    finally:
        doc.close()


def test_word_docx_leader_stop_and_cache_write_error(tmp_path, monkeypatch):
    """Leader cancellation does not fail waiters; cache write errors still return the docx."""
    from docx import Document

    pdf = _make_sample_pdf(tmp_path / "stop_err.pdf")
    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    started = threading.Event()
    release = threading.Event()
    calls = 0
    lock = threading.Lock()

    def flaky_convert(_where, _pdf_path, docx_path, _timeout):
        nonlocal calls
        with lock:
            calls += 1
            call_num = calls
        if call_num == 1:
            started.set()
            release.wait(timeout=5.0)
            raise pdf_word_route.WordRouteStopped()
        doc = Document()
        doc.add_paragraph("Waiter rebuilt ok")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", flaky_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    results: dict[str, object] = {}

    def run_leader() -> None:
        try:
            pdf_word_route.convert_pdf_to_docx(pdf, tmp_path / "leader.docx", target_lang="zh")
            results["leader"] = "ok"
        except BaseException as exc:  # noqa: BLE001 - asserted below
            results["leader"] = exc

    def run_waiter() -> None:
        try:
            pdf_word_route.convert_pdf_to_docx(pdf, tmp_path / "waiter.docx", target_lang="zh")
            results["waiter"] = "ok"
        except BaseException as exc:  # noqa: BLE001 - asserted below
            results["waiter"] = exc

    t1 = threading.Thread(target=run_leader)
    t1.start()
    assert started.wait(timeout=5.0)
    t2 = threading.Thread(target=run_waiter)
    t2.start()
    time.sleep(0.2)
    release.set()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert isinstance(results["leader"], pdf_word_route.WordRouteStopped)
    assert results["waiter"] == "ok"
    assert (tmp_path / "waiter.docx").is_file()

    # Cache write failure must not fail conversion.
    cache = parse_cache.default_parse_cache()
    cache.clear_all()
    monkeypatch.setattr(cache, "put_blob_file", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("ro")))
    out_ro = tmp_path / "readonly_cache.docx"
    pdf_word_route.convert_pdf_to_docx(pdf, out_ro, target_lang="zh")
    assert out_ro.is_file() and out_ro.stat().st_size > 0


def test_switch_off_short_circuits_all_pdf_cache_helpers(tmp_path, monkeypatch):
    """When the parse cache is off (default or explicit), all 4 PDF entry points bypass cache prep."""
    from docx import Document

    from settings import AppSettings

    monkeypatch.delenv(parse_cache.PARSE_CACHE_ENV, raising=False)
    parse_cache.set_parse_cache_enabled(None)
    assert parse_cache.parse_cache_enabled() is False

    pdf = _make_sample_pdf(tmp_path / "bypass.pdf")
    counts = {
        "pdf_code_fingerprint": 0,
        "ocr_backend_fingerprint": 0,
        "hash_file": 0,
        "is_pdf_encrypted": 0,
        "pymupdf_version": 0,
        "pdfium_version": 0,
    }

    def _spy(name: str):
        def _wrapped(*_args, **_kwargs):
            counts[name] += 1
            raise AssertionError(f"{name} must not run while parse cache is off")

        return _wrapped

    fp_spy = _spy("pdf_code_fingerprint")
    fp_spy.cache_clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(pdf_parse_cache, "pdf_code_fingerprint", fp_spy)
    monkeypatch.setattr(pdf_parse_cache, "ocr_backend_fingerprint", _spy("ocr_backend_fingerprint"))
    monkeypatch.setattr(parse_cache.ContentHasher, "hash_file", _spy("hash_file"))
    monkeypatch.setattr(pdf_parse_cache, "is_pdf_encrypted", _spy("is_pdf_encrypted"))
    monkeypatch.setattr(pdf_parse_cache, "pymupdf_version", _spy("pymupdf_version"))
    monkeypatch.setattr(pdf_parse_cache, "pdfium_version", _spy("pdfium_version"))

    # 1) pdf.doc_kinds (pdfium + fitz)
    assert count_page_kinds(pdf).text == 1
    assert classify_document(pdf, is_oversized=exceeds_word_page).pages[0].kind == KIND_TEXT

    # 2) pdf.page_extract (in-place + page_text_list)
    res = translate_page_inplace(
        pdf, 0, tmp_path / "off_inplace", translate=_fake_translate, source_lang="en", target_lang="fr", native_only=True
    )
    assert res.ok and res.written > 0
    page_pdf = pdf_page_text_list.make_page_pdf(tmp_path / "off_ptl" / "page.pdf", source_pdf=pdf, page_index=0)
    rows, _lang = pdf_page_text_list.read_rows(page_pdf, tmp_path / "off_ptl", source_pdf=pdf, page_index=0)
    assert rows

    # 3) pdf.word_docx
    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    def fake_convert(_where, _pdf_path, docx_path, _timeout):
        doc = Document()
        doc.add_paragraph("Bypass docx")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])
    pdf_word_route.convert_pdf_to_docx(pdf, tmp_path / "off.docx", target_lang="zh")
    assert (tmp_path / "off.docx").is_file()

    # 4) pdf.page_png
    item = PdfFileItem(
        path=pdf, name=pdf.stem, size_kb=1.0, page_count=2, source_type=SOURCE_TYPE_PDF,
        relative_path=pdf.name, format="pdf",
    )
    settings = AppSettings()
    settings.pdf.translation_route = "image"
    runner = PdfImageTranslationRunner([item], settings)
    doc = _open_pdf_document(pdf)
    try:
        rec = runner._render_source_page(
            doc, page_index=0, page_count=2, source_pages_dir=tmp_path / "off_png",
            file_name=pdf.name, source_pdf=str(pdf), source_path_key=str(pdf),
        )
        assert Path(rec.source_image_path).is_file()
    finally:
        doc.close()

    assert counts == {key: 0 for key in counts}
    assert parse_cache.default_parse_cache().disk.entry_count() == 0


def test_corrupt_cached_word_docx_is_dropped_and_rebuilt(tmp_path, monkeypatch):
    """Same-size corrupt .docx blobs (non-zip or missing word/document.xml) must self-heal."""
    import zipfile

    from docx import Document

    pdf = _make_sample_pdf(tmp_path / "corrupt_word.pdf")
    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    convert_calls = 0

    def fake_convert(_where, _pdf_path, docx_path, _timeout):
        nonlocal convert_calls
        convert_calls += 1
        doc = Document()
        doc.add_paragraph(f"Valid converted body {convert_calls}")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    out1 = tmp_path / "out1.docx"
    pdf_word_route.convert_pdf_to_docx(pdf, out1, target_lang="zh")
    assert convert_calls == 1
    good = out1.read_bytes()

    cache = parse_cache.default_parse_cache()
    blobs = sorted(cache.root.rglob("*.docx"))
    assert len(blobs) == 1
    blob = blobs[0]

    # 1) Same-size garbage bytes (passes DiskParseStore size check) -> invalidated & rebuilt.
    blob.write_bytes(b"X" * len(good))
    out2 = tmp_path / "out2.docx"
    pdf_word_route.convert_pdf_to_docx(pdf, out2, target_lang="zh")
    assert convert_calls == 2
    assert zipfile.is_zipfile(out2)
    with zipfile.ZipFile(out2, "r") as zf:
        assert "word/document.xml" in zf.namelist()

    # 2) Valid zip of the exact same size, but missing word/document.xml -> invalidated & rebuilt.
    blobs = sorted(cache.root.rglob("*.docx"))
    assert len(blobs) == 1
    bad_zip_buf = BytesIO()
    with zipfile.ZipFile(bad_zip_buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("dummy.txt", b"not a docx")
    raw_bad_zip = bad_zip_buf.getvalue()
    # Pad zip comment so total byte length matches the cached blob size exactly.
    target_len = blobs[0].stat().st_size
    if len(raw_bad_zip) < target_len:
        pad = target_len - len(raw_bad_zip)
        bad_zip_buf2 = BytesIO()
        with zipfile.ZipFile(bad_zip_buf2, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("dummy.txt", b"not a docx")
            zf.comment = b"0" * pad
        raw_bad_zip = bad_zip_buf2.getvalue()
    assert len(raw_bad_zip) == target_len
    blobs[0].write_bytes(raw_bad_zip)

    out3 = tmp_path / "out3.docx"
    pdf_word_route.convert_pdf_to_docx(pdf, out3, target_lang="zh")
    assert convert_calls == 3
    with zipfile.ZipFile(out3, "r") as zf:
        assert zf.getinfo("word/document.xml").file_size > 0

    # 3) Next call hits the healed L2 blob cleanly.
    out4 = tmp_path / "out4.docx"
    pdf_word_route.convert_pdf_to_docx(pdf, out4, target_lang="zh")
    assert convert_calls == 3
    assert out4.read_bytes() == out3.read_bytes()


def test_encryption_probe_fails_closed_without_poisoning_memo(tmp_path, monkeypatch):
    """When every PDF engine fails or is unavailable, encryption probe must fail-closed without memoizing."""
    pdf = _make_sample_pdf(tmp_path / "plain_probe.pdf")
    cache = parse_cache.default_parse_cache()
    sha = cache.hash_file(pdf)

    # 1) pdfium raises a non-password error and PyMuPDF component is unavailable -> fail-closed.
    class _BrokenPdfium:
        @staticmethod
        def PdfDocument(_path: str):
            raise RuntimeError("transient pdfium load error")

    monkeypatch.setattr(pdf_parse_cache, "pdfium", _BrokenPdfium)
    monkeypatch.setattr(pdf_component, "is_available", lambda refresh=False: False)

    assert pdf_parse_cache.is_pdf_encrypted(pdf) is True
    assert parse_cache.disk_cache_allowed(pdf) is False
    assert pdf_parse_cache._lookup_encrypted_sha(sha) is None

    # 2) Both pdfium and PyMuPDF unavailable -> still fail-closed and still not memoized.
    monkeypatch.setattr(pdf_parse_cache, "pdfium", None)
    assert pdf_parse_cache.is_pdf_encrypted(pdf) is True
    assert parse_cache.disk_cache_allowed(pdf) is False
    assert pdf_parse_cache._lookup_encrypted_sha(sha) is None

    # 3) Once pdfium recovers (without clearing memo), probing succeeds and returns False.
    monkeypatch.undo()
    monkeypatch.setenv(parse_cache.PARSE_CACHE_ENV, "1")
    assert pdf_parse_cache.is_pdf_encrypted(pdf) is False
    assert parse_cache.disk_cache_allowed(pdf) is True
    assert pdf_parse_cache._lookup_encrypted_sha(sha) is False


def test_word_docx_missing_source_pdf_fails_closed_zero_l2(tmp_path, monkeypatch):
    """If parent source_pdf is missing on disk, pdf.word_docx must fail-closed (0 bytes to L2)."""
    from docx import Document

    from settings import AppSettings

    enc_orig = _make_sample_pdf(tmp_path / "removable_drive.pdf", encrypt_owner="owner-pw", encrypt_user="")
    seg_pdf = tmp_path / "seg_p1.pdf"
    _extract_pdf_pages(enc_orig, seg_pdf, 1, 1)
    assert pdf_parse_cache.is_pdf_encrypted(seg_pdf) is False
    # Simulate original file removed/moved before Word conversion runs.
    enc_orig.unlink()
    assert not enc_orig.exists()

    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    def fake_convert(_where, _pdf_path, docx_path, _timeout):
        doc = Document()
        doc.add_paragraph("Segment body")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    cache = parse_cache.default_parse_cache()
    pdf_word_route.convert_pdf_to_docx(seg_pdf, tmp_path / "direct.docx", target_lang="zh", source_pdf=enc_orig)
    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(cache.root) == 0

    with patch("core.word_task_runner.WordTaskRunner") as mock_runner_cls:
        mock_runner = mock_runner_cls.return_value
        mock_runner.needs_poll.return_value = False
        mock_runner.batch_stats = None
        pdf_word_route.translate_pdf_via_word(
            seg_pdf,
            tmp_path / "work",
            tmp_path / "final.docx",
            AppSettings(),
            source_lang="en",
            should_stop=lambda: False,
            log=lambda _lvl, _msg: None,
            term_file_paths=[enc_orig],
        )
    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(cache.root) == 0


def test_word_segments_explicit_source_copy_and_pages_keeps_encrypted_off_l2(tmp_path, monkeypatch):
    """_run_word_segments passes source_copy_path + pages so encrypted segments stay off L2 even if source_path is gone."""
    from docx import Document

    from core.formats.pdf.pdf_models import PdfFileRecord, _PreparedPdfFile
    from settings import AppSettings

    enc_orig = _make_sample_pdf(tmp_path / "orig_encrypted.pdf", encrypt_owner="owner-pw", encrypt_user="")
    enc_copy = tmp_path / "task_copy.pdf"
    shutil.copy2(enc_orig, enc_copy)
    # Remove original path while task copy remains intact.
    enc_orig.unlink()

    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    convert_calls = 0

    def fake_convert(_where, _pdf_path, docx_path, _timeout):
        nonlocal convert_calls
        convert_calls += 1
        doc = Document()
        doc.add_paragraph(f"Converted segment {convert_calls}")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    seen_kwargs: list[dict] = []
    orig_translate_word = pdf_word_route.translate_pdf_via_word

    def spy_translate_word(*args, **kwargs):
        seen_kwargs.append(dict(kwargs))
        return orig_translate_word(*args, **kwargs)

    monkeypatch.setattr(pdf_word_route, "translate_pdf_via_word", spy_translate_word)

    item = PdfFileItem(
        path=enc_orig,
        name=enc_orig.name,
        size_kb=1.0,
        page_count=2,
        source_type=SOURCE_TYPE_PDF,
        relative_path=enc_orig.name,
        format="pdf",
    )
    settings = AppSettings()
    settings.pdf.translation_route = "auto"
    runner = PdfImageTranslationRunner([item], settings)
    translated_dir = tmp_path / "translated"
    translated_dir.mkdir()
    record = PdfFileRecord(
        name=enc_orig.name,
        relative_path=enc_orig.name,
        source_path=str(enc_orig),
        source_copy_path=str(enc_copy),
        source_type=SOURCE_TYPE_PDF,
        page_count=2,
    )
    prepared = _PreparedPdfFile(
        item=item,
        relative_pdf=Path(enc_orig.name),
        record=record,
        source_pages_dir=tmp_path / "src_pages",
        translated_pages_dir=translated_dir,
        review_candidates_dir=tmp_path / "review",
        translated_pdf_path=tmp_path / "out.pdf",
        compressed_pdf_path=tmp_path / "out_compressed.pdf",
        app_managed=False,
        final_output_dir=tmp_path,
    )
    monkeypatch.setattr(runner, "_planned_word_pages", lambda _p: [1])
    monkeypatch.setattr(runner, "_image_grid_pages", lambda _p: set())
    monkeypatch.setattr(runner, "_word_segments_possible", lambda: "")
    monkeypatch.setattr(runner, "_shared_document_profile", lambda _s, _p: None)

    cache = parse_cache.default_parse_cache()
    with patch("core.word_task_runner.WordTaskRunner") as mock_runner_cls:
        mock_runner = mock_runner_cls.return_value
        mock_runner.needs_poll.return_value = False
        mock_runner.batch_stats = None
        runner._run_word_segments([prepared], total_pages=2)

    assert len(seen_kwargs) == 1
    assert seen_kwargs[0]["source_pdf"] == enc_copy
    assert seen_kwargs[0]["pages"] == [1]
    assert convert_calls == 1
    assert cache.disk.entry_count() == 0
    assert _l2_file_bytes_total(cache.root) == 0

    # Unencrypted real PDF with explicit source_pdf + pages hits L2 across freshly extracted slices.
    plain_src = PAPER_PDF if PAPER_PDF.is_file() else _make_sample_pdf(tmp_path / "plain_src.pdf")
    seg_a = tmp_path / "plain_seg_a.pdf"
    seg_b = tmp_path / "plain_seg_b.pdf"
    _extract_pdf_pages(plain_src, seg_a, 1, 1)
    _extract_pdf_pages(plain_src, seg_b, 1, 1)
    convert_calls_before = convert_calls
    pdf_word_route.convert_pdf_to_docx(seg_a, tmp_path / "plain_a.docx", target_lang="zh", source_pdf=plain_src, pages=[1])
    assert convert_calls == convert_calls_before + 1
    cache.clear_memory()
    pdf_word_route.convert_pdf_to_docx(seg_b, tmp_path / "plain_b.docx", target_lang="zh", source_pdf=plain_src, pages=[1])
    assert convert_calls == convert_calls_before + 1
    assert (tmp_path / "plain_a.docx").read_bytes() == (tmp_path / "plain_b.docx").read_bytes()


def test_word_docx_cache_restores_formula_pictured_regions_and_clears_stale(tmp_path, monkeypatch):
    """pdf.word_docx warm L2 hits must restore .formula_pictures.json (and remove stale sidecars when empty)."""
    from docx import Document

    from core.formats.pdf.pdf_word_formulas import pictured_regions_path, read_pictured_regions, write_pictured_regions

    pdf_with_formula = _make_sample_pdf(tmp_path / "formula_doc.pdf")
    pdf_plain = _make_sample_pdf(
        tmp_path / "plain_doc.pdf",
        text_lines=["Plain prose document without any standalone formula lines."],
    )
    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    expected_regions = {2: [(477.02, 271.06, 524.89, 284.8), (53.0, 430.68, 183.71, 463.86)]}
    convert_calls = 0

    def fake_convert(_where, _pdf_path, docx_path, _timeout):
        nonlocal convert_calls
        convert_calls += 1
        doc = Document()
        doc.add_paragraph(f"Doc body {convert_calls}")
        doc.save(str(docx_path))

    def fake_picture_formulas(docx_path, pdf_path):
        if Path(pdf_path) == pdf_with_formula:
            write_pictured_regions(docx_path, expected_regions)
            return 2
        write_pictured_regions(docx_path, {})
        return 0

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])
    monkeypatch.setattr(pdf_word_route, "picture_formulas", fake_picture_formulas)

    # 1) Cold conversion produces sidecar; warm L2 hit in fresh dir restores identical regions.
    out_cold = tmp_path / "cold" / "formula.docx"
    out_cold.parent.mkdir()
    pdf_word_route.convert_pdf_to_docx(pdf_with_formula, out_cold, target_lang="zh")
    assert convert_calls == 1
    assert read_pictured_regions(out_cold) == expected_regions

    parse_cache.default_parse_cache().clear_memory()
    out_warm = tmp_path / "warm" / "formula.docx"
    out_warm.parent.mkdir()
    pdf_word_route.convert_pdf_to_docx(pdf_with_formula, out_warm, target_lang="zh")
    assert convert_calls == 1
    assert out_warm.read_bytes() == out_cold.read_bytes()
    assert read_pictured_regions(out_warm) == expected_regions

    # 2) Warm hit of a PDF with no formula pictures removes any pre-existing stale sidecar.
    plain_cold = tmp_path / "plain_cold.docx"
    pdf_word_route.convert_pdf_to_docx(pdf_plain, plain_cold, target_lang="zh")
    assert convert_calls == 2
    assert read_pictured_regions(plain_cold) == {}

    plain_warm = tmp_path / "plain_warm.docx"
    write_pictured_regions(plain_warm, {1: [(10.0, 20.0, 30.0, 40.0)]})
    assert pictured_regions_path(plain_warm).is_file()
    parse_cache.default_parse_cache().clear_memory()
    pdf_word_route.convert_pdf_to_docx(pdf_plain, plain_warm, target_lang="zh")
    assert convert_calls == 2
    assert not pictured_regions_path(plain_warm).exists()
    assert read_pictured_regions(plain_warm) == {}


def test_stable_pdf_content_hash_normalizes_pdfium_trailer_id_across_processes(tmp_path, monkeypatch):
    """PDFium segments from two independent processes (different /CreationDate and trailer /ID) hash identically and hit L2."""
    import subprocess
    import sys

    from docx import Document

    # 1) Chunk-boundary resilience on >1 MiB and <=8 KiB PDFium-like payloads.
    for filler_len in (128, 3900, 1024 * 1024 + 37):
        body = b"X" * filler_len
        p_a = tmp_path / f"syn_a_{filler_len}.pdf"
        p_b = tmp_path / f"syn_b_{filler_len}.pdf"
        p_c = tmp_path / f"syn_c_{filler_len}.pdf"
        p_a.write_bytes(
            b"%PDF-1.7\n<</CreationDate(D:20261217000001)/Creator(PDFium)/Producer(PDFium)>>\n"
            + body
            + b"\ntrailer\r\n<<\r\n/Size 9/ID[<0D3FEA5A4E5A870F3C3538CADCDC593F><AAAA1111BBBB2222CCCC3333DDDD4444>]>>\r\n%%EOF\r\n"
        )
        p_b.write_bytes(
            b"%PDF-1.7\n<</CreationDate(D:20261217000099)/Creator(PDFium)/Producer(PDFium)>>\n"
            + body
            + b"\ntrailer\r\n<<\r\n/Size 9/ID[<76922803877BA1583C3538CADCDC593F><99998888777766665555444433332222>]>>\r\n%%EOF\r\n"
        )
        p_c.write_bytes(
            b"%PDF-1.7\n<</CreationDate(D:20261217000099)/Creator(PDFium)/Producer(PDFium)>>\n"
            + b"Y" + body[1:]
            + b"\ntrailer\r\n<<\r\n/Size 9/ID[<76922803877BA1583C3538CADCDC593F><99998888777766665555444433332222>]>>\r\n%%EOF\r\n"
        )
        assert pdf_parse_cache.stable_pdf_content_hash(p_a) == pdf_parse_cache.stable_pdf_content_hash(p_b)
        assert pdf_parse_cache.stable_pdf_content_hash(p_a) != pdf_parse_cache.stable_pdf_content_hash(p_c)

    if not PAPER_PDF.is_file():
        return

    # 2) Real paper.pdf extracted by two independent subprocesses -> identical hash + L2 cache hit.
    seg1 = tmp_path / "proc1_seg.pdf"
    seg2 = tmp_path / "proc2_seg.pdf"
    extract_cmd = (
        "import sys; from pathlib import Path; "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "from core.formats.pdf.pdf_word_segments import _extract_pdf_pages; "
        "_extract_pdf_pages(Path(sys.argv[1]), Path(sys.argv[2]), 1, 2)"
    )
    subprocess.run([sys.executable, "-c", extract_cmd, str(PAPER_PDF), str(seg1)], check=True)
    subprocess.run([sys.executable, "-c", extract_cmd, str(PAPER_PDF), str(seg2)], check=True)
    assert seg1.read_bytes() != seg2.read_bytes()
    assert pdf_parse_cache.stable_pdf_content_hash(seg1) == pdf_parse_cache.stable_pdf_content_hash(seg2)

    fake_exe = tmp_path / "pdf2docx"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    convert_calls = 0

    def fake_convert(_where, _pdf_path, docx_path, _timeout):
        nonlocal convert_calls
        convert_calls += 1
        doc = Document()
        doc.add_paragraph(f"Segment conversion {convert_calls}")
        doc.save(str(docx_path))

    monkeypatch.setattr(pdf_word_route, "_active_converter", lambda: ("manual", fake_exe))
    monkeypatch.setattr("core.formats.pdf.pdf2docx_plugin.convert_with_plugin", fake_convert)
    monkeypatch.setattr(pdf_word_route, "broken_docx_pages", lambda _d, _p: [])

    out1 = tmp_path / "proc1.docx"
    out2 = tmp_path / "proc2.docx"
    pdf_word_route.convert_pdf_to_docx(seg1, out1, target_lang="zh")
    assert convert_calls == 1
    parse_cache.default_parse_cache().clear_memory()
    pdf_word_route.convert_pdf_to_docx(seg2, out2, target_lang="zh")
    assert convert_calls == 1
    assert out1.read_bytes() == out2.read_bytes()


def test_rotated_scan_page_writes_source_png_once_and_caches_raw_in_l2(tmp_path, monkeypatch):
    """Rotated scan pages write dest_path only once (straightened) across off/cold/warm/encrypted,
    while L2 continues caching the raw unstraightened PNG.
    """
    from settings import AppSettings

    pdf = _make_sample_pdf(tmp_path / "rot_scan.pdf")
    enc_pdf = _make_sample_pdf(tmp_path / "rot_scan_enc.pdf", encrypt_owner="owner-pw", encrypt_user="")

    def _make_runner(target_pdf: Path) -> PdfImageTranslationRunner:
        item = PdfFileItem(
            path=target_pdf,
            name=target_pdf.stem,
            size_kb=1.0,
            page_count=2,
            source_type=SOURCE_TYPE_PDF,
            relative_path=target_pdf.name,
            format="pdf",
        )
        cfg = AppSettings()
        cfg.pdf.translation_route = "image"
        return PdfImageTranslationRunner([item], cfg)

    orig_save = Image.Image.save
    orig_replace = os.replace

    def _run_and_track(
        runner: PdfImageTranslationRunner,
        doc,
        target_pdf: Path,
        out_dir: Path,
        angle: int,
    ):
        dest_save_sizes: list[tuple[int, int]] = []
        dest_replaces: list[Path] = []
        expected_dest = (out_dir / "page_001.png").resolve()

        def spy_save(self_img, fp, *args, **kwargs):
            if isinstance(fp, (str, Path)) and Path(fp).resolve() == expected_dest:
                dest_save_sizes.append(tuple(self_img.size))
            return orig_save(self_img, fp, *args, **kwargs)

        def spy_replace(src, dst, *args, **kwargs):
            if Path(dst).resolve() == expected_dest:
                dest_replaces.append(Path(dst).resolve())
            return orig_replace(src, dst, *args, **kwargs)

        with (
            patch.object(Image.Image, "save", spy_save),
            patch.object(pdf_parse_cache.os, "replace", spy_replace),
            patch.object(runner, "_detect_scan_page_rotation", return_value=angle),
        ):
            rec = runner._render_source_page(
                doc,
                page_index=0,
                page_count=2,
                source_pages_dir=out_dir,
                file_name=target_pdf.name,
                source_pdf=str(target_pdf),
                source_path_key=str(target_pdf),
            )
        return rec, dest_save_sizes, dest_replaces

    doc = _open_pdf_document(pdf)
    try:
        # First get raw unrotated size as baseline (595x842 portrait -> raw_w < raw_h)
        parse_cache.set_parse_cache_enabled(False)
        raw_runner = _make_runner(pdf)
        raw_rec, raw_saves, raw_replaces = _run_and_track(raw_runner, doc, pdf, tmp_path / "raw_base", 0)
        raw_size = (raw_rec.source_width_px, raw_rec.source_height_px)
        raw_bytes = Path(raw_rec.source_image_path).read_bytes()
        assert raw_size[0] < raw_size[1]
        assert raw_saves == [raw_size]
        assert raw_replaces == []

        for angle in (90, 180, 270):
            expected_size = (raw_size[1], raw_size[0]) if angle in {90, 270} else raw_size
            parse_cache.default_parse_cache().clear_all()

            # 1) Cache OFF: exactly 1 write to dest (straightened only)
            parse_cache.set_parse_cache_enabled(False)
            runner_off = _make_runner(pdf)
            rec_off, saves_off, replaces_off = _run_and_track(runner_off, doc, pdf, tmp_path / f"off_{angle}", angle)
            bytes_off = Path(rec_off.source_image_path).read_bytes()
            assert saves_off == [expected_size]
            assert replaces_off == []
            assert runner_off._scan_page_rotations[(str(pdf), 1)] == angle

            # 2) Cache ON (cold): exactly 1 write to dest (straightened only), L2 stores raw PNG
            parse_cache.set_parse_cache_enabled(True)
            render_calls = 0
            orig_get_page = doc.get_page

            def counting_get_page(index: int, _orig=orig_get_page):
                page = _orig(index)
                orig_render = page.render

                def wrapped_render(*args, **kwargs):
                    nonlocal render_calls
                    render_calls += 1
                    return orig_render(*args, **kwargs)

                setattr(page, "render", wrapped_render)
                return page

            setattr(doc, "get_page", counting_get_page)
            try:
                runner_cold = _make_runner(pdf)
                rec_cold, saves_cold, replaces_cold = _run_and_track(
                    runner_cold, doc, pdf, tmp_path / f"cold_{angle}", angle
                )
                bytes_cold = Path(rec_cold.source_image_path).read_bytes()
                assert render_calls == 1
                assert saves_cold == [expected_size]
                assert replaces_cold == []
                assert bytes_cold == bytes_off
                assert runner_cold._scan_page_rotations[(str(pdf), 1)] == angle

                # Verify L2 blob holds the raw (unstraightened) PNG
                blobs = sorted(parse_cache.default_parse_cache().root.rglob("*.png"))
                assert len(blobs) == 1
                l2_bytes = blobs[0].read_bytes()
                assert l2_bytes == raw_bytes
                with Image.open(BytesIO(l2_bytes)) as l2_img:
                    assert l2_img.size == raw_size

                # 3) Cache ON (warm): 0 pdfium renders, exactly 1 write to dest (straightened only)
                runner_warm = _make_runner(pdf)
                rec_warm, saves_warm, replaces_warm = _run_and_track(
                    runner_warm, doc, pdf, tmp_path / f"warm_{angle}", angle
                )
                bytes_warm = Path(rec_warm.source_image_path).read_bytes()
                assert render_calls == 1
                assert saves_warm == [expected_size]
                assert replaces_warm == []
                assert bytes_warm == bytes_off
                assert runner_warm._scan_page_rotations[(str(pdf), 1)] == angle
                assert blobs[0].read_bytes() == raw_bytes
            finally:
                setattr(doc, "get_page", orig_get_page)
    finally:
        doc.close()

    # 4) Cache ON + encrypted PDF (disk-denied): 1 write to dest, 0 bytes to L2
    parse_cache.default_parse_cache().clear_all()
    parse_cache.set_parse_cache_enabled(True)
    enc_doc = _open_pdf_document(enc_pdf)
    try:
        runner_enc = _make_runner(enc_pdf)
        rec_enc, saves_enc, replaces_enc = _run_and_track(runner_enc, enc_doc, enc_pdf, tmp_path / "enc_90", 90)
        assert saves_enc == [(raw_size[1], raw_size[0])]
        assert replaces_enc == []
        assert runner_enc._scan_page_rotations[(str(enc_pdf), 1)] == 90
        assert parse_cache.default_parse_cache().disk.entry_count() == 0
        assert list(parse_cache.default_parse_cache().root.rglob("*.png")) == []
    finally:
        enc_doc.close()


@pytest.mark.timeout(60, method="thread")
def test_render_page_png_transform_fn_corrupt_and_concurrent(tmp_path):
    """transform_fn path invalidates corrupt/wrong-size L2 blobs and isolates concurrent waiters."""
    pdf = _make_sample_pdf(tmp_path / "tx_concurrent.pdf")
    parse_cache.set_parse_cache_enabled(True)
    cache = parse_cache.default_parse_cache()
    cache.clear_all()

    raw_size = (40, 80)
    rot_size = (80, 40)
    render_calls = 0
    started = threading.Event()
    release = threading.Event()

    def slow_render() -> Image.Image:
        nonlocal render_calls
        render_calls += 1
        started.set()
        release.wait(timeout=5.0)
        return Image.new("RGB", raw_size, (12, 34, 56))

    results: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
    errors: list[BaseException] = []

    def worker(name: str, rotate: bool) -> None:
        try:
            dest = tmp_path / f"{name}.png"
            img = pdf_parse_cache.render_page_png(
                pdf,
                page_index=0,
                dpi=150.0,
                dest_path=dest,
                render_fn=slow_render,
                expected_size=raw_size,
                transform_fn=(lambda im: im.rotate(90, expand=True)) if rotate else (lambda _im: None),
            )
            with Image.open(dest) as written:
                results[name] = (img.size, written.size)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("rotated", True))
    t2 = threading.Thread(target=worker, args=("plain", False))
    t1.start()
    assert started.wait(timeout=5.0)
    t2.start()
    time.sleep(0.1)
    release.set()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert not errors
    assert render_calls == 1
    assert results["rotated"] == (rot_size, rot_size)
    assert results["plain"] == (raw_size, raw_size)

    blobs = sorted(cache.root.rglob("*.png"))
    assert len(blobs) == 1
    with Image.open(blobs[0]) as l2_img:
        assert l2_img.size == raw_size

    # Corrupt L2 blob (garbage bytes) is dropped and re-rendered with transform_fn applied.
    blobs[0].write_bytes(b"\x00" * 64)
    fresh_calls = 0

    def fast_render() -> Image.Image:
        nonlocal fresh_calls
        fresh_calls += 1
        return Image.new("RGB", raw_size, (90, 80, 70))

    dest_corrupt = tmp_path / "after_corrupt.png"
    img_after = pdf_parse_cache.render_page_png(
        pdf,
        page_index=0,
        dpi=150.0,
        dest_path=dest_corrupt,
        render_fn=fast_render,
        expected_size=raw_size,
        transform_fn=lambda im: im.rotate(90, expand=True),
    )
    assert fresh_calls == 1
    assert img_after.size == rot_size
    with Image.open(dest_corrupt) as written:
        assert written.size == rot_size

    # Wrong-sized valid PNG in L2 is also dropped and re-rendered.
    blobs = sorted(cache.root.rglob("*.png"))
    assert len(blobs) == 1
    bad_buf = BytesIO()
    Image.new("RGB", (10, 10), (0, 0, 0)).save(bad_buf, format="PNG")
    blobs[0].write_bytes(bad_buf.getvalue())

    dest_wrong_size = tmp_path / "after_wrong_size.png"
    img_after2 = pdf_parse_cache.render_page_png(
        pdf,
        page_index=0,
        dpi=150.0,
        dest_path=dest_wrong_size,
        render_fn=fast_render,
        expected_size=raw_size,
        transform_fn=lambda im: im.rotate(90, expand=True),
    )
    assert fresh_calls == 2
    assert img_after2.size == rot_size
    with Image.open(dest_wrong_size) as written:
        assert written.size == rot_size
