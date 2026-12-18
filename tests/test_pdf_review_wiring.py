"""Tests for wiring PDF image review pages / notice page into final PDF output and task reports."""

from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

from core.formats.pdf.pdf_component import require_fitz
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner
from core.formats.pdf.pdf_inplace_pages import PDF_IMAGE_REVIEW_SETTING_HINT
from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
from core.formats.pdf.pdf_review_notice import NOTICE_TITLE
from core.formats.pdf.pdf_review_page import (
    COLOR_ERROR,
    _place_tag,
    build_review_page,
)
from core.formats.pdf.pdf_task_report import (
    _file_record_to_result,
    _ocr_patch_review_lines,
    _summary_to_report,
    _task_image_review,
)
from core.task_runner_messages import DoneMsg
from settings import AppSettings
from tests._pdf_id_norm import strip_pdf_id
from tests._pdf_text_norm import normalise_pdf_text

_PDF_DATE_RE = re.compile(rb"/(CreationDate|ModDate)\s*\(D:[^)]*\)")


def _normalise_pdf_bytes(data: bytes) -> bytes:
    """Normalise per-save PDF metadata (/ID, /CreationDate, /ModDate) for byte comparison."""
    return _PDF_DATE_RE.sub(rb"/\1()", strip_pdf_id(data))


def _make_distinct_png(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (400, 560)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, size[0] - 20, size[1] - 20], outline=(80, 90, 100), width=4)
    img.save(path, format="PNG")
    return path


def _make_source_pdf(path: Path, page_count: int) -> Path:
    fitz = require_fitz()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    try:
        for num in range(1, page_count + 1):
            pg = doc.new_page(width=595, height=842)
            pg.insert_text((60, 80), f"SRC_PAGE_{num}", fontsize=18)
        doc.save(str(path))
    finally:
        doc.close()
    return path


def _make_vector_single_page_pdf(path: Path, marker: str) -> Path:
    fitz = require_fitz()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    try:
        pg = doc.new_page(width=595, height=842)
        pg.insert_text((60, 120), marker, fontsize=18)
        doc.save(str(path))
    finally:
        doc.close()
    return path


def _build_fixture(
    root: Path,
    *,
    image_review_pages: bool = True,
    generate_bilingual_pdf: bool = False,
    with_reviews: bool = True,
    with_word_segment: bool = False,
) -> tuple[PdfImageTranslationRunner, PdfFileRecord, SimpleNamespace]:
    settings = AppSettings()
    settings.pdf.image_review_pages = image_review_pages
    settings.pdf.generate_bilingual_pdf = generate_bilingual_pdf
    runner = PdfImageTranslationRunner([], settings, task_logger_enabled=False)

    source_pdf = _make_source_pdf(root / "sample.pdf", 4)
    pages: list[PdfPageRecord] = []
    word_segments: list[dict] = []

    if with_word_segment:
        # Source pages 1-2 collapse into a 1-page Word segment PDF, shifting page 3->idx 1, page 4->idx 2.
        seg_pdf = _make_vector_single_page_pdf(root / "seg1.pdf", "WORD_SEGMENT_1_2")
        word_segments.append({
            "segment": 1,
            "first_page": 1,
            "last_page": 2,
            "status": "done",
            "pdf_path": str(seg_pdf),
        })

    for num in range(1, 5):
        src_png = _make_distinct_png(root / "src" / f"p{num}.png", (245, 245, 240))
        dst_png = _make_distinct_png(root / "dst" / f"p{num}.png", (200 + num * 10, 220, 235))
        # Give each clean page a unique marker PDF via inplace_pdf_path for pages 1 & 3,
        # and raster image (plus a distinguishable corner color) or vector marker for flagged pages 2 & 4.
        if with_word_segment and num in {1, 2}:
            pages.append(
                PdfPageRecord(
                    page_number=num,
                    status="success",
                    source_image_path=str(src_png),
                    translated_image_path=str(dst_png),
                    page_width_pt=595.0,
                    page_height_pt=842.0,
                    word_requested=True,
                    word_segment=1,
                    word_status="done",
                )
            )
            continue

        marker_pdf = _make_vector_single_page_pdf(root / "pages" / f"clean_{num}.pdf", f"CLEAN_OUT_{num}")
        pages.append(
            PdfPageRecord(
                page_number=num,
                status="success",
                source_image_path=str(src_png),
                translated_image_path=str(dst_png),
                page_width_pt=595.0,
                page_height_pt=842.0,
                # Use vector single-page PDF for easy text inspection on clean pages when testing page order,
                # except when verifying pure raster path (covered in dedicated clean-file test).
                inplace_status="done",
                inplace_pdf_path=str(marker_pdf),
            )
        )

    record = PdfFileRecord(
        name="sample.pdf",
        source_path=str(source_pdf),
        relative_path="sample.pdf",
        source_copy_path=str(source_pdf),
        page_count=4,
        word_segments=word_segments,
        pages=pages,
    )

    if with_reviews:
        flagged = [3, 4] if with_word_segment else [2, 4]
        labels = {2: "发票", 3: "明细表", 4: "装箱单"}
        reviews_map: dict[tuple[str, int], dict] = {}
        for sp in flagged:
            page_rec = next(p for p in pages if p.page_number == sp)
            reviews_map[(str(source_pdf), sp)] = {
                "source_page": sp,
                "label": labels[sp],
                "src_image": page_rec.source_image_path,
                "dst_image": page_rec.translated_image_path,
                "attempts": 2,
                "issues": [
                    {
                        "id": 1,
                        "severity": "error",
                        "src_bbox": [60, 120, 180, 160],
                        "src_uncertain": False,
                        "dst_bbox": [60, 120, 180, 160],
                        "src_text": f"SRC-{sp}00",
                        "dst_text": f"DST-{sp}99",
                    },
                ],
            }
        runner.__dict__["_image_page_reviews"] = reviews_map
        record.__dict__["page_reviews"] = runner.get_record_page_reviews(str(source_pdf))

    prepared = SimpleNamespace(
        item=SimpleNamespace(path=source_pdf),
        record=record,
        translated_pages_dir=root / "translated_pages",
        translated_pdf_path=root / "out" / "sample_zh.pdf",
        compressed_pdf_path=root / "out" / "sample_zh_compressed.pdf",
        bilingual_pdf_path=root / "out" / "sample_zh_双语.pdf",
    )
    return runner, record, prepared


def test_setting_on_inserts_review_pages_after_flagged_pages_with_bookmarks_and_report(tmp_path: Path) -> None:
    fitz = require_fitz()
    runner, record, prepared = _build_fixture(tmp_path, image_review_pages=True, with_reviews=True)

    runner._assemble_translated_pdf(record, prepared.translated_pdf_path)

    with fitz.open(prepared.translated_pdf_path) as doc:
        # 4 clean pages + 2 review pages = 6 pages in exact order:
        # [clean1, clean2, review(p2), clean3, clean4, review(p4)]
        assert len(doc) == 6
        assert "CLEAN_OUT_1" in doc[0].get_text()
        assert "CLEAN_OUT_2" in doc[1].get_text()
        review_p2_text = normalise_pdf_text(doc[2].get_text())
        assert "复核页 · 原文第 2 页：发票" in review_p2_text
        assert PDF_IMAGE_REVIEW_SETTING_HINT in review_p2_text
        assert "CLEAN_OUT_3" in doc[3].get_text()
        assert "CLEAN_OUT_4" in doc[4].get_text()
        review_p4_text = normalise_pdf_text(doc[5].get_text())
        assert "复核页 · 原文第 4 页：装箱单" in review_p4_text
        assert PDF_IMAGE_REVIEW_SETTING_HINT in review_p4_text

        # Bookmarks exist in ascending order and point to the clean pages (indices 1 and 4).
        toc = doc.get_toc(simple=False)
        assert [item[1] for item in toc] == ["原文第 2 页：发票", "原文第 4 页：装箱单"]
        assert toc[0][3]["kind"] == fitz.LINK_NAMED
        assert toc[0][3]["page"] == 1
        assert toc[1][3]["kind"] == fitz.LINK_NAMED
        assert toc[1][3]["page"] == 4

        # Deleting the first review page keeps the second bookmark pointing to clean page 4.
        doc.delete_page(2)
        trimmed = tmp_path / "trimmed.pdf"
        doc.save(str(trimmed))

    with fitz.open(trimmed) as reopened:
        assert len(reopened) == 5
        toc_after = reopened.get_toc(simple=False)
        assert toc_after[1][3]["page"] == 3
        assert "CLEAN_OUT_4" in reopened[toc_after[1][3]["page"]].get_text()

    # Assembled page map tracks clean pages' post-insertion indices.
    page_map = runner._assembled_page_maps[record.source_path]
    assert page_map["output_page_count"] == 6
    assert page_map["page_output_indices"] == {1: 0, 2: 1, 3: 3, 4: 4}

    # Report fields (per-file + task-level + DoneMsg payload).
    expected_report = {"mode": "review_pages", "source_pages": [2, 4]}
    assert _file_record_to_result(record)["image_review"] == expected_report
    assert _task_image_review([record]) == expected_report
    done = DoneMsg(
        output_dir=str(tmp_path / "out"),
        file_results=[_file_record_to_result(record)],
        elapsed_sec=1.0,
        tm_hit_count=0,
        api_call_count=1,
        image_review=_task_image_review([record]),
    )
    assert asdict(done)["image_review"] == expected_report


def test_setting_on_respects_word_segment_page_offset(tmp_path: Path) -> None:
    fitz = require_fitz()
    runner, record, prepared = _build_fixture(
        tmp_path, image_review_pages=True, with_reviews=True, with_word_segment=True
    )

    runner._assemble_translated_pdf(record, prepared.translated_pdf_path)

    with fitz.open(prepared.translated_pdf_path) as doc:
        # Clean doc has 3 pages: [word_seg(1-2), clean3, clean4]; reviews after clean3 and clean4 -> 5 pages.
        assert len(doc) == 5
        assert "WORD_SEGMENT_1_2" in doc[0].get_text()
        assert "CLEAN_OUT_3" in doc[1].get_text()
        assert "复核页 · 原文第 3 页：明细表" in normalise_pdf_text(doc[2].get_text())
        assert "CLEAN_OUT_4" in doc[3].get_text()
        assert "复核页 · 原文第 4 页：装箱单" in normalise_pdf_text(doc[4].get_text())

        toc = doc.get_toc(simple=False)
        assert [item[1] for item in toc] == ["原文第 3 页：明细表", "原文第 4 页：装箱单"]
        assert toc[0][3]["page"] == 1
        assert toc[1][3]["page"] == 3

    page_map = runner._assembled_page_maps[record.source_path]
    assert page_map["segment_output_ranges"] == {1: (0, 1)}
    assert page_map["page_output_indices"] == {3: 1, 4: 3}
    assert _task_image_review([record]) == {"mode": "review_pages", "source_pages": [3, 4]}


def test_setting_off_prepends_notice_page_with_working_named_dest_links(tmp_path: Path) -> None:
    fitz = require_fitz()
    runner, record, prepared = _build_fixture(tmp_path, image_review_pages=False, with_reviews=True)

    runner._assemble_translated_pdf(record, prepared.translated_pdf_path)

    with fitz.open(prepared.translated_pdf_path) as doc:
        # 1 notice page + 4 clean pages = 5 pages; no review pages inserted.
        assert len(doc) == 5
        notice_text = normalise_pdf_text(doc[0].get_text())
        assert NOTICE_TITLE in notice_text
        assert "原文第 2 页：发票" in notice_text
        assert "原文第 4 页：装箱单" in notice_text
        # Clean 0-issue pages (1 and 3) are not listed.
        assert "原文第 1 页" not in notice_text
        assert "原文第 3 页" not in notice_text

        for idx, num in enumerate(range(1, 5), start=1):
            assert f"CLEAN_OUT_{num}" in doc[idx].get_text()
            assert "复核页" not in doc[idx].get_text()

        # Named-destination links on page 1 resolve to clean page 2 (idx 2) and clean page 4 (idx 4).
        links = doc[0].get_links()
        assert len(links) == 2
        assert all(lnk["kind"] == fitz.LINK_NAMED for lnk in links)
        assert [lnk["page"] for lnk in links] == [2, 4]
        assert "CLEAN_OUT_2" in doc[links[0]["page"]].get_text()
        assert "CLEAN_OUT_4" in doc[links[1]["page"]].get_text()

        # Bookmarks also point to the shifted clean pages.
        toc = doc.get_toc(simple=False)
        assert [item[1] for item in toc] == ["原文第 2 页：发票", "原文第 4 页：装箱单"]
        assert [item[3]["page"] for item in toc] == [2, 4]

    page_map = runner._assembled_page_maps[record.source_path]
    assert page_map["output_page_count"] == 5
    assert page_map["page_output_indices"] == {1: 1, 2: 2, 3: 3, 4: 4}

    expected_report = {"mode": "notice_page", "source_pages": [2, 4]}
    assert _file_record_to_result(record)["image_review"] == expected_report
    assert _task_image_review([record]) == expected_report


def test_clean_file_is_unchanged_and_skips_review_pipeline(tmp_path: Path) -> None:
    fitz = require_fitz()
    settings = AppSettings()
    settings.pdf.image_review_pages = True
    runner = PdfImageTranslationRunner([], settings, task_logger_enabled=False)

    src_pdf = _make_source_pdf(tmp_path / "clean.pdf", 2)
    pages = []
    for num in (1, 2):
        src_png = _make_distinct_png(tmp_path / f"s{num}.png", (245, 245, 245))
        dst_png = _make_distinct_png(tmp_path / f"d{num}.png", (220, 230, 240))
        pages.append(
            PdfPageRecord(
                page_number=num,
                status="success",
                source_image_path=str(src_png),
                translated_image_path=str(dst_png),
                page_width_pt=595.0,
                page_height_pt=842.0,
            )
        )
    record = PdfFileRecord(
        name="clean.pdf",
        source_path=str(src_pdf),
        relative_path="clean.pdf",
        source_copy_path=str(src_pdf),
        page_count=2,
        pages=pages,
    )
    out_on = tmp_path / "clean_on.pdf"
    out_off = tmp_path / "clean_off.pdf"

    with patch.object(runner, "_apply_image_review_pages") as mock_apply:
        runner._assemble_translated_pdf(record, out_on)
        settings.pdf.image_review_pages = False
        runner._assemble_translated_pdf(record, out_off)
        mock_apply.assert_not_called()

    # PDFium writes a wall-clock /CreationDate (1-second precision) and trailer /ID on save;
    # normalise those per-save fields so crossing a second boundary does not cause flakes.
    assert _normalise_pdf_bytes(out_on.read_bytes()) == _normalise_pdf_bytes(out_off.read_bytes())
    with fitz.open(out_on) as doc:
        assert len(doc) == 2
        assert doc.get_toc() == []
        assert doc.resolve_names() == {}

    assert "image_review" not in _file_record_to_result(record)
    assert _task_image_review([record]) == {}


def test_bilingual_pdf_has_no_review_or_notice_pages(tmp_path: Path) -> None:
    fitz = require_fitz()

    for setting_on, expected_main_pages in ((True, 6), (False, 5)):
        sub = tmp_path / ("on" if setting_on else "off")
        runner, record, prepared = _build_fixture(
            sub,
            image_review_pages=setting_on,
            generate_bilingual_pdf=True,
            with_reviews=True,
        )
        runner._assemble_translated_pdf(record, prepared.translated_pdf_path)
        runner._write_bilingual_pdf(record, prepared)

        assert record.bilingual_pdf_path == str(prepared.bilingual_pdf_path)
        with fitz.open(prepared.translated_pdf_path) as main_doc:
            assert len(main_doc) == expected_main_pages

        with fitz.open(prepared.bilingual_pdf_path) as bi_doc:
            assert len(bi_doc) == 4
            for idx, num in enumerate(range(1, 5)):
                txt = normalise_pdf_text(bi_doc[idx].get_text())
                assert f"SRC_PAGE_{num}" in txt
                assert f"CLEAN_OUT_{num}" in txt
                assert "复核页" not in txt
                assert NOTICE_TITLE not in txt


def test_place_tag_never_overlaps_boxed_text_including_top_left_corner(tmp_path: Path) -> None:
    fitz = require_fitz()
    bounds = fitz.Rect(46.0, 50.0, 280.0, 420.0)
    tw, th = 12.0, 9.5

    # Case 1: Box flush at top-left corner (where clamping used to push tag onto "ACME").
    top_left_box = fitz.Rect(46.0, 50.0, 110.0, 64.0)
    occ = [top_left_box]
    tag = _place_tag(fitz, top_left_box, bounds, tw, th, occ)
    assert not tag.intersects(top_left_box), f"tag {tag} overlapped top-left box {top_left_box}"
    # Above and left are outside bounds, so right side of box is picked.
    assert tag.x0 > top_left_box.x1

    # Case 2: Box near top edge with space to its left -> left is chosen over right/below.
    top_mid_box = fitz.Rect(140.0, 50.0, 210.0, 64.0)
    occ2 = [top_mid_box]
    tag2 = _place_tag(fitz, top_mid_box, bounds, tw, th, occ2)
    assert not tag2.intersects(top_mid_box)
    assert tag2.x1 < top_mid_box.x0

    # Case 3: Normal box in interior -> above is chosen.
    mid_box = fitz.Rect(120.0, 160.0, 200.0, 176.0)
    occ3 = [mid_box]
    tag3 = _place_tag(fitz, mid_box, bounds, tw, th, occ3)
    assert not tag3.intersects(mid_box)
    assert tag3.y1 < mid_box.y0

    # Case 4: Full-page render with an issue box at the very top-left ("ACME"): badge must not overlap box.
    src = _make_distinct_png(tmp_path / "acme_src.png", (250, 250, 248), size=(800, 1120))
    dst = _make_distinct_png(tmp_path / "acme_dst.png", (248, 251, 255), size=(800, 1120))
    doc = fitz.open()
    try:
        review = {
            "source_page": 1,
            "label": "抬头",
            "src_image": str(src),
            "dst_image": str(dst),
            "attempts": 2,
            "issues": [
                {
                    "id": 3,
                    "severity": "error",
                    "src_bbox": [2, 2, 160, 42],
                    "src_uncertain": False,
                    "dst_bbox": [2, 2, 160, 42],
                    "src_text": "ACME Corp",
                    "dst_text": "ACNE Corp",
                },
            ],
        }
        page = build_review_page(doc, 0, review, PDF_IMAGE_REVIEW_SETTING_HINT)
        img_rects = sorted((info["bbox"] for info in page.get_image_info(xrefs=False)), key=lambda r: r[0])
        src_img_rect = fitz.Rect(*img_rects[0])
        drawings = page.get_drawings()

        def _close(actual: object, expected: tuple[float, float, float]) -> bool:
            if not actual or not isinstance(actual, (list, tuple)) or len(actual) != 3:
                return False
            return all(abs(float(a) - e) <= 0.04 for a, e in zip(actual, expected, strict=True))

        # Stroked issue boxes inside source image area (not table).
        boxes = [
            d["rect"] for d in drawings
            if _close(d.get("color"), COLOR_ERROR)
            and d.get("fill") is None
            and d["rect"].y1 <= src_img_rect.y1 + 5
            and d["rect"].x1 <= src_img_rect.x1 + 5
        ]
        # Filled tag badges in the comparison image band (not table or legend).
        tags = [
            d["rect"] for d in drawings
            if _close(d.get("fill"), COLOR_ERROR)
            and d["rect"].y0 >= src_img_rect.y0 - 20
            and d["rect"].y1 <= src_img_rect.y1 + 20
            and d["rect"].x1 <= src_img_rect.x1 + 20
        ]
        assert boxes and tags
        for box_rect in boxes:
            for tag_rect in tags:
                assert not tag_rect.intersects(box_rect), f"tag {tag_rect} overlapped box {box_rect}"
    finally:
        doc.close()


def test_report_ocr_patch_review_wording_follows_image_review_pages_setting(tmp_path: Path) -> None:
    from datetime import datetime

    def _make_record_with_items(source_pdf: Path) -> PdfFileRecord:
        page = PdfPageRecord(
            page_number=2,
            source_image_path=str(tmp_path / "src_p2.png"),
            translated_image_path=str(tmp_path / "dst_p2.png"),
            status="success",
            ocr_patch_review_items=[
                {
                    "index": 1,
                    "source_value": "22735",
                    "printed_value": "22738",
                    "reason": "二次 OCR 复检数字与原文仍不一致",
                    "severity": "error",
                },
                {
                    "index": 2,
                    "source_value": "965",
                    "printed_value": "96S",
                    "reason": "OCR 轻度字形疑点",
                    "severity": "cosmetic",
                },
            ],
        )
        return PdfFileRecord(
            name="invoice.pdf",
            source_path=str(source_pdf),
            relative_path="invoice.pdf",
            page_count=2,
            translated_pdf_path=str(tmp_path / "out" / "invoice_zh.pdf"),
            pages=[page],
        )

    src_pdf = tmp_path / "invoice.pdf"
    src_pdf.write_bytes(b"%PDF-1.4\n")

    # Setting ON: boxes are on the review page right after that page, never on the translated image.
    settings_on = AppSettings()
    settings_on.pdf.image_review_pages = True
    runner_on = PdfImageTranslationRunner([], settings_on, task_logger_enabled=False)
    rec_on = _make_record_with_items(src_pdf)
    summary_on = runner_on._build_summary(
        output_dir=tmp_path / "out",
        started=datetime(2026, 12, 16, 10, 0, 0),
        file_records=[rec_on],
        stopped=False,
        fatal_error="",
    )
    report_on = _summary_to_report(summary_on)
    assert "已在紧随该页的复核页用红框标出「待复核」" in report_on
    assert "已在紧随该页的复核页用浅蓝框标出「核对提示」" in report_on
    assert "已在译图对应位置用红框标出" not in report_on
    assert "译图用浅蓝框标出" not in report_on

    # Setting OFF: point to the notice page at the start of the output PDF; no boxes mentioned.
    settings_off = AppSettings()
    settings_off.pdf.image_review_pages = False
    runner_off = PdfImageTranslationRunner([], settings_off, task_logger_enabled=False)
    rec_off = _make_record_with_items(src_pdf)
    summary_off = runner_off._build_summary(
        output_dir=tmp_path / "out",
        started=datetime(2026, 12, 16, 10, 0, 0),
        file_records=[rec_off],
        stopped=False,
        fatal_error="",
    )
    report_off = _summary_to_report(summary_off)
    assert "详见输出 PDF 开头的提示页" in report_off
    assert "红框" not in report_off
    assert "浅蓝框" not in report_off
    assert "已在译图" not in report_off

    # Direct helper respects record.image_review mode when image_review_pages is not passed explicitly.
    rec_off.__dict__["image_review"] = {"mode": "notice_page", "source_pages": [2]}
    direct_off = "\n".join(_ocr_patch_review_lines(rec_off))
    assert "详见输出 PDF 开头的提示页" in direct_off
    assert "红框" not in direct_off
    assert "浅蓝框" not in direct_off

    rec_on.__dict__["image_review"] = {"mode": "review_pages", "source_pages": [2]}
    direct_on = "\n".join(_ocr_patch_review_lines(rec_on))
    assert "已在紧随该页的复核页用红框标出「待复核」" in direct_on
    assert "已在紧随该页的复核页用浅蓝框标出「核对提示」" in direct_on
