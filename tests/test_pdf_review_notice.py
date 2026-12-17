"""Tests for core.pdf_review_notice (named destinations, bookmarks, notice page)."""

from __future__ import annotations

import io
from pathlib import Path

import pymupdf as fitz
import pypdfium2 as pdfium
import pytest

from core.formats.pdf.pdf_review_notice import (
    NOTICE_TITLE,
    add_page_anchor,
    build_notice_page,
    format_entry_title,
)
from tests._pdf_text_norm import normalise_pdf_text


def _make_numbered_pdf(page_count: int) -> fitz.Document:
    doc = fitz.open()
    for idx in range(1, page_count + 1):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 72), f"SOURCE_PAGE_{idx}", fontsize=16)
    return doc


def _page_marker(doc: fitz.Document, page_index: int) -> str:
    return str(doc[page_index].get_text("text")).strip()


def test_format_entry_title_with_and_without_label() -> None:
    assert format_entry_title(2, "发票") == "原文第 2 页：发票"
    assert format_entry_title(2, "  发票  明细 ") == "原文第 2 页：发票 明细"
    assert format_entry_title(4, "") == "原文第 4 页"
    assert format_entry_title(4, "   ") == "原文第 4 页"


def test_named_dest_targets_page_object_and_adds_bookmark(tmp_path: Path) -> None:
    doc = _make_numbered_pdf(5)
    p2_xref = doc[1].xref
    p4_xref = doc[3].xref

    dest2 = add_page_anchor(doc, doc[1], 2, "发票")
    dest4 = add_page_anchor(doc, doc[3], 4, "")

    assert dest2 == "xlt-src-p2"
    assert dest4 == "xlt-src-p4"

    # Verify /Names /Dests references the actual page object xrefs (not integer indices).
    dests_kind, dests_val = doc.xref_get_key(doc.pdf_catalog(), "Names/Dests")
    assert dests_kind == "xref"
    dests_obj = doc.xref_object(int(dests_val.split()[0]))
    assert f"{p2_xref} 0 R" in dests_obj
    assert f"{p4_xref} 0 R" in dests_obj

    pdf_path = tmp_path / "anchors.pdf"
    doc.save(pdf_path)
    doc.close()

    with fitz.open(pdf_path) as reopened:
        resolved = reopened.resolve_names()
        assert resolved[dest2]["page"] == 1
        assert resolved[dest4]["page"] == 3
        assert _page_marker(reopened, resolved[dest2]["page"]) == "SOURCE_PAGE_2"
        assert _page_marker(reopened, resolved[dest4]["page"]) == "SOURCE_PAGE_4"

        toc = reopened.get_toc(simple=False)
        assert len(toc) == 2
        assert toc[0][1] == "原文第 2 页：发票"
        assert toc[0][2] == 2
        assert toc[0][3]["kind"] == fitz.LINK_NAMED
        assert toc[0][3]["nameddest"] == dest2
        assert toc[0][3]["page"] == 1

        assert toc[1][1] == "原文第 4 页"
        assert toc[1][2] == 4
        assert toc[1][3]["kind"] == fitz.LINK_NAMED
        assert toc[1][3]["nameddest"] == dest4
        assert toc[1][3]["page"] == 3

        # Verify outline items reference named GoTo destinations in raw PDF objects.
        item0_obj = reopened.xref_object(toc[0][3]["xref"])
        assert "/S /GoTo" in item0_obj
        assert f"/D ({dest2})" in item0_obj


def test_duplicate_source_page_generates_unique_suffix() -> None:
    doc = _make_numbered_pdf(4)
    d1 = add_page_anchor(doc, doc[1], 2, "发票 A")
    d2 = add_page_anchor(doc, doc[2], 2, "发票 B")
    d3 = add_page_anchor(doc, doc[3], 2, "")

    assert [d1, d2, d3] == ["xlt-src-p2", "xlt-src-p2-2", "xlt-src-p2-3"]
    resolved = doc.resolve_names()
    assert resolved[d1]["page"] == 1
    assert resolved[d2]["page"] == 2
    assert resolved[d3]["page"] == 3
    doc.close()


def test_notice_page_is_page_1_with_source_page_text_and_named_goto_links(tmp_path: Path) -> None:
    doc = _make_numbered_pdf(5)
    dest2 = add_page_anchor(doc, doc[1], 2, "发票")
    dest5 = add_page_anchor(doc, doc[4], 5, "")

    notice_page = build_notice_page(
        doc,
        [
            {"source_page": 2, "label": "发票", "dest_name": dest2},
            {"source_page": 5, "label": "", "dest_name": dest5},
        ],
    )
    assert notice_page.number == 0

    pdf_path = tmp_path / "with_notice.pdf"
    doc.save(pdf_path, deflate=True)
    doc.close()

    # Compact output: font subsetting must keep the PDF well under 250 KB.
    assert pdf_path.stat().st_size < 250_000

    with fitz.open(pdf_path) as reopened:
        assert len(reopened) == 6
        page1_text = normalise_pdf_text(reopened[0].get_text())
        assert NOTICE_TITLE in page1_text
        assert "图像重绘" in page1_text
        assert "数字" in page1_text
        assert "原文" in page1_text
        # Link labels use SOURCE page numbers (2 and 5), not shifted output page numbers (3 and 6).
        assert "原文第 2 页：发票" in page1_text
        assert "原文第 5 页" in page1_text
        assert "原文第 3 页" not in page1_text
        assert "原文第 6 页" not in page1_text

        links = reopened[0].get_links()
        assert len(links) == 2
        assert [lnk["nameddest"] for lnk in links] == [dest2, dest5]
        for lnk, expected_marker in zip(links, ["SOURCE_PAGE_2", "SOURCE_PAGE_5"], strict=True):
            assert lnk["kind"] == fitz.LINK_NAMED
            assert _page_marker(reopened, lnk["page"]) == expected_marker
            annot_obj = reopened.xref_object(lnk["xref"])
            assert "/Subtype /Link" in annot_obj
            assert "/S /GoTo" in annot_obj
            assert f"/D ({lnk['nameddest']})" in annot_obj


def test_delete_other_page_save_reopen_preserves_links_and_bookmarks(tmp_path: Path) -> None:
    # 5 source pages -> anchors on source pages 1, 3, 5 -> notice page inserted at index 0 (6 pages total).
    doc = _make_numbered_pdf(5)
    entries = [
        {"source_page": 1, "label": "封面", "dest_name": add_page_anchor(doc, doc[0], 1, "封面")},
        {"source_page": 3, "label": "发票", "dest_name": add_page_anchor(doc, doc[2], 3, "发票")},
        {"source_page": 5, "label": "汇总表", "dest_name": add_page_anchor(doc, doc[4], 5, "汇总表")},
    ]
    build_notice_page(doc, entries)

    before_path = tmp_path / "before_delete.pdf"
    doc.save(before_path, deflate=True)
    doc.close()

    # Delete original page 2 of 5 (located at index 2 because notice is index 0, source page 1 is index 1).
    after_path = tmp_path / "after_delete.pdf"
    with fitz.open(before_path) as editing:
        assert _page_marker(editing, 2) == "SOURCE_PAGE_2"
        editing.delete_page(2)
        editing.save(after_path, garbage=4, deflate=True)

    with fitz.open(after_path) as reopened:
        assert len(reopened) == 5
        page1_text = normalise_pdf_text(reopened[0].get_text())
        assert NOTICE_TITLE in page1_text
        assert [_page_marker(reopened, i) for i in range(1, 5)] == [
            "SOURCE_PAGE_1",
            "SOURCE_PAGE_3",
            "SOURCE_PAGE_4",
            "SOURCE_PAGE_5",
        ]

        expected_targets = {
            "xlt-src-p1": (1, "SOURCE_PAGE_1", "原文第 1 页：封面"),
            "xlt-src-p3": (2, "SOURCE_PAGE_3", "原文第 3 页：发票"),
            "xlt-src-p5": (4, "SOURCE_PAGE_5", "原文第 5 页：汇总表"),
        }

        resolved = reopened.resolve_names()
        for dest_name, (expected_idx, expected_marker, _) in expected_targets.items():
            assert resolved[dest_name]["page"] == expected_idx
            assert _page_marker(reopened, resolved[dest_name]["page"]) == expected_marker

        links = reopened[0].get_links()
        assert len(links) == 3
        for lnk in links:
            dest_name = lnk["nameddest"]
            expected_idx, expected_marker, expected_text = expected_targets[dest_name]
            assert lnk["kind"] == fitz.LINK_NAMED
            assert lnk["page"] == expected_idx
            assert _page_marker(reopened, lnk["page"]) == expected_marker
            assert expected_text in page1_text

        toc = reopened.get_toc(simple=False)
        assert len(toc) == 3
        for _level, title, page_1based, detail in toc:
            dest_name = detail["nameddest"]
            expected_idx, expected_marker, expected_title = expected_targets[dest_name]
            assert title == expected_title
            assert detail["kind"] == fitz.LINK_NAMED
            assert detail["page"] == expected_idx
            assert page_1based == expected_idx + 1
            assert _page_marker(reopened, detail["page"]) == expected_marker

    # Cross-check deletion via pypdfium2 as well (another PDF engine modifying the file).
    pdoc = pdfium.PdfDocument(str(before_path))
    pdoc.del_page(2)
    buf = io.BytesIO()
    pdoc.save(buf)
    pdoc.close()

    pdoc_after = pdfium.PdfDocument(buf.getvalue())
    pdfium_toc = [(getattr(bm, "title", ""), getattr(bm, "page_index", -1)) for bm in pdoc_after.get_toc()]
    pdoc_after.close()
    assert pdfium_toc == [
        ("原文第 1 页：封面", 1),
        ("原文第 3 页：发票", 2),
        ("原文第 5 页：汇总表", 4),
    ]

    with fitz.open("pdf", buf.getvalue()) as reopened_pdfium:
        links = reopened_pdfium[0].get_links()
        assert [(lnk["nameddest"], lnk["page"]) for lnk in links] == [
            ("xlt-src-p1", 1),
            ("xlt-src-p3", 2),
            ("xlt-src-p5", 4),
        ]


def test_preserves_existing_multilevel_dests_names_and_outlines(tmp_path: Path) -> None:
    doc = _make_numbered_pdf(4)
    doc.set_toc([[1, "原有第一章", 1], [2, "原有 1.1", 2], [1, "原有第二章", 4]])

    # Build an existing multi-level /Names /Dests tree plus another /Names entry (/JavaScript)
    # and an already-occupied "xlt-src-p2" key.
    p1_xref, p3_xref = doc[0].xref, doc[2].xref
    kid1 = doc.get_new_xref()
    doc.update_object(
        kid1,
        f"<< /Limits [(alpha) (beta)] /Names [(alpha) [{p1_xref} 0 R /Fit] (beta) << /D [{p3_xref} 0 R /Fit] >>] >>",
    )
    indirect_dest = doc.get_new_xref()
    doc.update_object(indirect_dest, f"[{p3_xref} 0 R /Fit]")
    kid2 = doc.get_new_xref()
    doc.update_object(
        kid2,
        f"<< /Limits [(xlt-src-p2) (zeta\\(1\\))] "
        f"/Names [(xlt-src-p2) {indirect_dest} 0 R (zeta\\(1\\)) [{p1_xref} 0 R /Fit]] >>",
    )
    dests_root = doc.get_new_xref()
    doc.update_object(dests_root, f"<< /Kids [{kid1} 0 R {kid2} 0 R] >>")
    js_dummy = doc.get_new_xref()
    doc.update_object(js_dummy, "<< /Names [] >>")
    doc.xref_set_key(doc.pdf_catalog(), "Names", f"<< /Dests {dests_root} 0 R /JavaScript {js_dummy} 0 R >>")

    new_dest = add_page_anchor(doc, doc[1], 2, "发票")
    assert new_dest == "xlt-src-p2-2"
    build_notice_page(doc, [{"source_page": 2, "label": "发票", "dest_name": new_dest}])

    pdf_path = tmp_path / "merged.pdf"
    doc.save(pdf_path, deflate=True)
    doc.close()

    with fitz.open(pdf_path) as reopened:
        # Other /Names entries survive intact.
        js_kind, _ = reopened.xref_get_key(reopened.pdf_catalog(), "Names/JavaScript")
        assert js_kind == "xref"

        # Existing named destinations AND the new destination all resolve to the right shifted pages.
        resolved = reopened.resolve_names()
        assert _page_marker(reopened, resolved["alpha"]["page"]) == "SOURCE_PAGE_1"
        assert _page_marker(reopened, resolved["beta"]["page"]) == "SOURCE_PAGE_3"
        assert _page_marker(reopened, resolved["xlt-src-p2"]["page"]) == "SOURCE_PAGE_3"
        assert _page_marker(reopened, resolved["zeta(1)"]["page"]) == "SOURCE_PAGE_1"
        assert _page_marker(reopened, resolved[new_dest]["page"]) == "SOURCE_PAGE_2"

        # Existing bookmarks survive AND the new bookmark is appended at top level.
        toc = reopened.get_toc(simple=False)
        titles = [item[1] for item in toc]
        assert titles == ["原有第一章", "原有 1.1", "原有第二章", "原文第 2 页：发票"]
        assert toc[-1][3]["nameddest"] == new_dest
        assert _page_marker(reopened, toc[-1][3]["page"]) == "SOURCE_PAGE_2"


def test_many_entries_overflow_to_continuation_notice_page(tmp_path: Path) -> None:
    count = 45
    doc = _make_numbered_pdf(count)
    entries = []
    for idx in range(count):
        src_page = idx + 1
        label = f"Facture n° {src_page} — été / façade" if src_page % 2 else f"发票 {src_page}"
        dest = add_page_anchor(doc, doc[idx], src_page, label)
        entries.append({"source_page": src_page, "label": label, "dest_name": dest})

    first_notice = build_notice_page(doc, entries)
    assert first_notice.number == 0

    pdf_path = tmp_path / "many_entries.pdf"
    doc.save(pdf_path, deflate=True)
    doc.close()

    with fitz.open(pdf_path) as reopened:
        notice_pages = len(reopened) - count
        assert notice_pages >= 2
        assert NOTICE_TITLE in normalise_pdf_text(reopened[0].get_text())

        all_links = []
        for idx in range(notice_pages):
            all_links.extend(reopened[idx].get_links())
        assert len(all_links) == count
        for src_page, lnk in enumerate(all_links, start=1):
            assert lnk["kind"] == fitz.LINK_NAMED
            assert lnk["nameddest"] == f"xlt-src-p{src_page}"
            assert _page_marker(reopened, lnk["page"]) == f"SOURCE_PAGE_{src_page}"


def test_notice_page_cjk_fallback_when_no_system_font(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from core.formats.pdf import pdf_review_notice

    monkeypatch.setattr(pdf_review_notice.FontSet, "pick", lambda self, _text: None)

    doc = _make_numbered_pdf(3)
    dest2 = add_page_anchor(doc, doc[1], 2, "发票 / Facture été")
    notice = build_notice_page(doc, [{"source_page": 2, "label": "发票 / Facture été", "dest_name": dest2}])
    assert notice.number == 0

    pdf_path = tmp_path / "fallback_font.pdf"
    doc.save(pdf_path, deflate=True)
    doc.close()

    assert pdf_path.stat().st_size < 100_000
    with fitz.open(pdf_path) as reopened:
        text = normalise_pdf_text(str(reopened[0].get_text("text")))
        assert NOTICE_TITLE in text
        assert "原文第 2 页：发票 / Facture été" in text
        links = reopened[0].get_links()
        assert len(links) == 1
        assert links[0]["nameddest"] == dest2
        assert _page_marker(reopened, links[0]["page"]) == "SOURCE_PAGE_2"


def test_notice_page_empty_entries() -> None:
    doc = _make_numbered_pdf(2)
    try:
        notice = build_notice_page(doc, [])
        assert notice.number == 0
        assert len(doc) == 3
        assert NOTICE_TITLE in normalise_pdf_text(str(doc[0].get_text("text")))
        assert doc[0].get_links() == []
    finally:
        doc.close()


def test_validation_errors() -> None:
    doc = _make_numbered_pdf(2)
    try:
        with pytest.raises(ValueError, match="source_page"):
            add_page_anchor(doc, doc[0], 0, "发票")
        with pytest.raises(ValueError, match="source_page"):
            add_page_anchor(doc, doc[0], True, "发票")
        with pytest.raises(ValueError, match="dest_name"):
            build_notice_page(doc, [{"source_page": 1, "label": "发票", "dest_name": ""}])
    finally:
        doc.close()
