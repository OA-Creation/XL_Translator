"""Tests for core.pdf_review_page.build_review_page."""

from __future__ import annotations

import itertools
import unicodedata
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from core.formats.pdf.pdf_component import require_fitz
from core.formats.pdf.pdf_review_page import (
    COLOR_CHECK,
    COLOR_ERROR,
    FOOTER_LINE_1,
    FOOTER_LINE_2_TEMPLATE,
    UNCERTAIN_NOTE,
    _Issue,
    _resolve_cjk_font,
    _resolve_rtl_font_context,
    build_review_page,
)
from core.formats.pdf.pdf_vector.fonts import FontSet
from tests._pdf_text_norm import normalise_pdf_text


def _make_synthetic_png(path: Path, size: tuple[int, int] = (800, 1120), bg: tuple[int, int, int] = (250, 250, 248)) -> Path:
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle([30, 30, w - 30, h - 30], outline=(180, 185, 195), width=2)
    draw.rectangle([50, 70, w - 50, 150], fill=(235, 240, 248), outline=(170, 180, 195), width=2)
    for row in range(6):
        y0 = 200 + row * 95
        draw.line([(50, y0), (w - 50, y0)], fill=(205, 210, 218), width=2)
    img.save(path, format="PNG")
    return path


def _color_close(actual: Any, expected: tuple[float, float, float], tol: float = 0.04) -> bool:
    if not actual or len(actual) != 3:
        return False
    return all(abs(float(a) - float(e)) <= tol for a, e in zip(actual, expected, strict=True))


def _image_rects(page: Any) -> list[Any]:
    rects = []
    for info in page.get_image_info(xrefs=False):
        bbox = info.get("bbox")
        if bbox:
            rects.append(bbox)
    rects.sort(key=lambda r: r[0])
    return rects


def test_renders_zero_uncertain_and_returns_inserted_page(tmp_path: Path) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png", bg=(248, 251, 255))

    doc = fitz.open()
    doc.new_page(width=595, height=842).insert_text((50, 50), "CLEAN-PAGE-1")
    doc.new_page(width=595, height=842).insert_text((50, 50), "NEXT-PAGE-2")

    setting_hint = "图像翻译附复核页"
    review = {
        "source_page": 2,
        "label": "发票",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 2,
        "issues": [
            {
                "id": 1,
                "severity": "error",
                "src_bbox": [80, 210, 260, 265],
                "src_uncertain": False,
                "dst_bbox": [85, 215, 265, 270],
                "src_text": "22735",
                "dst_text": "22738",
            },
            {
                "id": 2,
                "severity": "check",
                "src_bbox": [420, 310, 660, 370],
                "src_uncertain": False,
                "dst_bbox": [425, 315, 665, 375],
                "src_text": "22.735 t",
                "dst_text": "22.735 吨",
            },
        ],
    }

    inserted = build_review_page(doc, 1, review, setting_hint)

    assert len(doc) == 3
    assert inserted.number == 1
    assert "CLEAN-PAGE-1" in doc[0].get_text()
    assert "NEXT-PAGE-2" in doc[2].get_text()

    rects = _image_rects(inserted)
    assert len(rects) == 2
    assert rects[0][2] < rects[1][0]  # source on the left, translated on the right

    text = normalise_pdf_text(inserted.get_text())
    assert "原文第 2 页：发票" in text
    assert "编号" in text and "原文" in text and "译文印成" in text
    assert "22735" in text and "22738" in text
    assert "22.735 t" in text and "22.735 吨" in text
    assert UNCERTAIN_NOTE not in text
    assert FOOTER_LINE_1 in text
    assert FOOTER_LINE_2_TEMPLATE.format(setting_hint=setting_hint) in text
    doc.close()


def test_renders_some_uncertain_and_none_src_bbox_margin_marker(tmp_path: Path) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png")

    doc = fitz.open()
    review = {
        "source_page": 5,
        "label": "报价单",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 3,
        "issues": [
            {
                "id": 1,
                "severity": "error",
                "src_bbox": [90, 210, 270, 260],
                "src_uncertain": False,
                "dst_bbox": [95, 210, 275, 260],
                "src_text": "INV-8821",
                "dst_text": "INV-8827",
            },
            {
                "id": 2,
                "severity": "check",
                "src_bbox": [110, 410, 320, 470],
                "src_uncertain": True,
                "dst_bbox": [115, 415, 325, 475],
                "src_text": "Ref 404",
                "dst_text": "参考 404",
            },
            {
                "id": 3,
                "severity": "error",
                "src_bbox": None,
                "src_uncertain": True,
                "dst_bbox": [450, 620, 690, 680],
                "src_text": "",
                "dst_text": "99812.00",
            },
        ],
    }

    page = build_review_page(doc, 0, review, "生成复核页")
    assert len(doc) == 1
    assert page.number == 0

    text = normalise_pdf_text(page.get_text())
    # Two issues are uncertain (#2 best guess, #3 None bbox)
    assert text.count(UNCERTAIN_NOTE) == 2

    src_rect, _dst_rect = _image_rects(page)
    # Issue #3 must have a red filled badge in the left margin of the source image
    margin_red_fills = [
        d for d in page.get_drawings()
        if _color_close(d.get("fill"), COLOR_ERROR)
        and d["rect"].x1 < src_rect[0]
        and src_rect[1] - 2 <= d["rect"].y0 <= src_rect[3]
    ]
    assert margin_red_fills, "expected red marker badge in the left margin of the source image"

    words = page.get_text("words")
    margin_digits = [
        w[4] for w in words
        if w[2] < src_rect[0] and src_rect[1] - 2 <= w[1] <= src_rect[3]
    ]
    assert "3" in margin_digits

    # Uncertain best-guess source box (#2) uses dashed stroke in light blue
    dashed_blue = [
        d for d in page.get_drawings()
        if _color_close(d.get("color"), COLOR_CHECK)
        and d["rect"].x1 <= src_rect[2] + 2
        and d["rect"].x0 >= src_rect[0] - 2
        and bool(d.get("dashes")) and "[]" not in str(d.get("dashes"))
    ]
    assert dashed_blue, "expected dashed light-blue box for uncertain best-guess src_bbox"
    doc.close()


def test_colours_by_severity_and_numbers_on_both_sides(tmp_path: Path) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png")

    doc = fitz.open()
    review = {
        "source_page": 1,
        "label": "",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 2,
        "issues": [
            {
                "id": 1,
                "severity": "error",
                "src_bbox": [80, 220, 280, 280],
                "src_uncertain": False,
                "dst_bbox": [80, 220, 280, 280],
                "src_text": "10050",
                "dst_text": "10080",
            },
            {
                "id": 2,
                "severity": "check",
                "src_bbox": [420, 500, 680, 565],
                "src_uncertain": False,
                "dst_bbox": [420, 500, 680, 565],
                "src_text": "14/06/2026",
                "dst_text": "2026-06-14",
            },
        ],
    }

    page = build_review_page(doc, 0, review, "图像翻译附复核页")
    src_rect, dst_rect = _image_rects(page)
    drawings = page.get_drawings()

    def _has_stroked_box(rect_bounds: Any, expected_color: tuple[float, float, float]) -> bool:
        x0, y0, x1, y1 = rect_bounds
        return any(
            _color_close(d.get("color"), expected_color)
            and d.get("fill") is None
            and d["rect"].x0 >= x0 - 2
            and d["rect"].x1 <= x1 + 2
            and d["rect"].y0 >= y0 - 2
            and d["rect"].y1 <= y1 + 2
            and d["rect"].width >= 10
            for d in drawings
        )

    assert _has_stroked_box(src_rect, COLOR_ERROR)
    assert _has_stroked_box(dst_rect, COLOR_ERROR)
    assert _has_stroked_box(src_rect, COLOR_CHECK)
    assert _has_stroked_box(dst_rect, COLOR_CHECK)

    words = page.get_text("words")

    def _digits_in_region(x0: float, y0: float, x1: float, y1: float) -> set[str]:
        return {
            w[4] for w in words
            if w[0] >= x0 - 3 and w[2] <= x1 + 3 and w[1] >= y0 - 3 and w[3] <= y1 + 3
        }

    src_digits = _digits_in_region(*src_rect)
    dst_digits = _digits_in_region(*dst_rect)
    table_digits = _digits_in_region(0, max(src_rect[3], dst_rect[3]), page.rect.width, page.rect.height)

    assert {"1", "2"}.issubset(src_digits)
    assert {"1", "2"}.issubset(dst_digits)
    assert {"1", "2"}.issubset(table_digits)

    text = normalise_pdf_text(page.get_text())
    assert "红·错误" in text
    assert "浅蓝·核对" in text
    doc.close()


def test_adjacent_issue_tags_avoid_covering_neighbor_box(tmp_path: Path) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png")

    doc = fitz.open()
    review = {
        "source_page": 2,
        "label": "发票",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 2,
        "issues": [
            {
                "id": 1,
                "severity": "error",
                "src_bbox": [200, 200, 420, 240],
                "src_uncertain": False,
                "dst_bbox": [200, 200, 420, 240],
                "src_text": "INV-1",
                "dst_text": "INV-2",
            },
            {
                "id": 2,
                "severity": "check",
                "src_bbox": [200, 250, 420, 290],
                "src_uncertain": False,
                "dst_bbox": [200, 250, 420, 290],
                "src_text": "14/06",
                "dst_text": "06-14",
            },
        ],
    }
    page = build_review_page(doc, 0, review, "图像翻译附复核页")
    src_rect, _ = _image_rects(page)
    drawings = page.get_drawings()
    red_boxes = [
        d["rect"] for d in drawings
        if _color_close(d.get("color"), COLOR_ERROR) and d.get("fill") is None
        and d["rect"].x0 >= src_rect[0] - 2 and d["rect"].x1 <= src_rect[2] + 2
    ]
    blue_tags = [
        d["rect"] for d in drawings
        if _color_close(d.get("fill"), COLOR_CHECK)
        and d["rect"].x0 >= src_rect[0] - 2 and d["rect"].x1 <= src_rect[2] + 2
    ]
    assert red_boxes and blue_tags
    for rbox in red_boxes:
        for btag in blue_tags:
            assert not rbox.intersects(btag), f"tag {btag} overlapped neighbor box {rbox}"
    doc.close()


def test_long_list_shrinks_then_goes_to_one_continuation_page(tmp_path: Path) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png")

    doc = fitz.open()
    doc.new_page(width=595, height=842).insert_text((50, 50), "BEFORE")
    doc.new_page(width=595, height=842).insert_text((50, 50), "AFTER")

    issues = [
        {
            "id": i,
            "severity": "error" if i % 2 else "check",
            "src_bbox": None if i % 9 == 0 else [60 + (i % 4) * 140, 180 + (i % 7) * 110, 180 + (i % 4) * 140, 225 + (i % 7) * 110],
            "src_uncertain": (i % 9 == 0),
            "dst_bbox": [60 + (i % 4) * 140, 180 + (i % 7) * 110, 180 + (i % 4) * 140, 225 + (i % 7) * 110],
            "src_text": f"SRC-TOKEN-{i:02d} value {1000 + i}",
            "dst_text": f"DST-TOKEN-{i:02d} 译文印成 {2000 + i}",
        }
        for i in range(1, 41)
    ]
    review = {
        "source_page": 3,
        "label": "长明细表",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 3,
        "issues": issues,
    }

    inserted = build_review_page(doc, 1, review, "图像翻译附复核页")

    # Keeps primary review page and single continuation page strictly adjacent
    assert len(doc) == 4
    assert inserted.number == 1
    assert "BEFORE" in doc[0].get_text()
    assert "AFTER" in doc[3].get_text()

    p1_text = normalise_pdf_text(doc[1].get_text())
    p2_text = normalise_pdf_text(doc[2].get_text())
    assert "复核页 · 原文第 3 页：长明细表" in p1_text
    assert "复核页（续）· 原文第 3 页：长明细表" in p2_text
    assert FOOTER_LINE_1 in p1_text
    assert FOOTER_LINE_1 in p2_text

    # Every issue 1..40 appears on either page 1 or page 2, with non-empty split
    on_p1 = [i for i in range(1, 41) if f"SRC-TOKEN-{i:02d}" in p1_text]
    on_p2 = [i for i in range(1, 41) if f"SRC-TOKEN-{i:02d}" in p2_text]
    assert on_p1 and on_p2
    assert set(on_p1).isdisjoint(set(on_p2))
    assert on_p1 + on_p2 == list(range(1, 41))
    doc.close()


def test_empty_issues_landscape_and_builtin_font_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "wide_src.png", size=(1200, 700))
    dst = _make_synthetic_png(tmp_path / "wide_dst.png", size=(1200, 700))

    monkeypatch.setattr("core.formats.pdf.pdf_review_page.find_cjk_font", lambda: None)

    doc = fitz.open()
    review = {
        "source_page": 7,
        "label": "平面图",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 1,
        "issues": [],
    }
    page = build_review_page(doc, 0, review, "附复核页")

    assert len(doc) == 1
    assert page.number == 0
    assert page.rect.width > page.rect.height
    text = normalise_pdf_text(page.get_text())
    assert "原文第 7 页：平面图" in text
    assert "本页未检出待复核项" in text
    assert FOOTER_LINE_1 in text
    assert FOOTER_LINE_2_TEMPLATE.format(setting_hint="附复核页") in text
    doc.close()


def _normalized_text(page: Any) -> str:
    raw = unicodedata.normalize("NFKC", page.get_text()).replace("\xad", "-")
    return " ".join(raw.split())


def _raw_spans(page: Any) -> list[tuple[tuple[float, float, float, float], list[dict[str, Any]], str]]:
    out: list[tuple[tuple[float, float, float, float], list[dict[str, Any]], str]] = []
    for block in page.get_text("rawdict").get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                chars = span.get("chars") or []
                if not chars:
                    continue
                nfkc = unicodedata.normalize("NFKC", "".join(c["c"] for c in chars)).replace("\xad", "-")
                out.append((tuple(span["bbox"]), chars, nfkc))
    return out


def test_arabic_cells_render_shaped_rtl_and_extract_in_logical_order(tmp_path: Path) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png")

    doc = fitz.open()
    review = {
        "source_page": 1,
        "label": "阿语发票",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 2,
        "issues": [
            {
                "id": 1,
                "severity": "error",
                "src_bbox": [80, 210, 260, 265],
                "src_uncertain": False,
                "dst_bbox": [85, 215, 265, 270],
                "src_text": "كيس 127",
                "dst_text": "128 袋",
            },
            {
                "id": 2,
                "severity": "check",
                "src_bbox": [80, 310, 260, 365],
                "src_uncertain": False,
                "dst_bbox": [85, 315, 265, 370],
                "src_text": "رقم الفاتورة",
                "dst_text": "الوزن الصافي",
            },
        ],
    }
    page = build_review_page(doc, 0, review, "图像翻译附复核页")
    norm = _normalized_text(page)

    assert "كيس 127" in norm
    assert "سيك" not in norm
    assert "ةروتافلا" not in norm
    if FontSet().pick("رقم الفاتورة") is not None:
        assert "رقم الفاتورة" in norm
        assert "الوزن الصافي" in norm

    spans = _raw_spans(page)
    bag_spans = [(bbox, chars, txt) for bbox, chars, txt in spans if "كيس" in txt and "127" in txt]
    assert bag_spans, f"expected shaped Arabic+digits span for 'كيس 127', got {[t for _, _, t in spans]}"
    _, chars, _ = bag_spans[0]
    by_norm = {unicodedata.normalize("NFKC", c["c"]): c for c in chars}
    # RTL visual order: ك (rightmost) > ي > س (leftmost); digits LTR: 1 < 2 < 7
    assert by_norm["ك"]["bbox"][0] > by_norm["ي"]["bbox"][0] > by_norm["س"]["bbox"][0]
    assert by_norm["1"]["bbox"][0] < by_norm["2"]["bbox"][0] < by_norm["7"]["bbox"][0]
    # Shaped Arabic letters use presentation forms (joined glyphs), not raw isolated U+06xx codepoints
    assert any("\ufb50" <= by_norm[ch]["c"] <= "\ufeff" for ch in ("ك", "ي", "س"))
    doc.close()


def _visible_glyph_xs(chars: list[dict[str, Any]]) -> tuple[str, list[float]]:
    visible: list[tuple[str, float]] = []
    for c in chars:
        ch = unicodedata.normalize("NFKC", c["c"]).replace("\xad", "-")
        if not ch or ch.isspace() or all(unicodedata.category(g) == "Cf" for g in ch):
            continue
        visible.append((ch, float(c["bbox"][0])))
    return "".join(ch for ch, _ in visible), [x for _, x in visible]


def _assert_visible_ltr(chars: list[dict[str, Any]], expected: str) -> None:
    text, xs = _visible_glyph_xs(chars)
    assert text == expected, f"expected visible glyphs {expected!r}, got {text!r}"
    assert all(a < b for a, b in itertools.pairwise(xs)), (
        f"visible glyphs of {expected!r} must increase strictly left-to-right, got x={xs}"
    )


def test_arabic_mixed_digits_dates_and_latin_codes_preserve_order(tmp_path: Path) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png")

    doc = fitz.open()
    review = {
        "source_page": 2,
        "label": "混排测试",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 2,
        "issues": [
            {
                "id": 1,
                "severity": "error",
                "src_bbox": [80, 200, 320, 250],
                "src_uncertain": False,
                "dst_bbox": [80, 200, 320, 250],
                "src_text": "رقم الفاتورة: INV-2026-4819",
                "dst_text": "发票编号：INV-2026-4816",
            },
            {
                "id": 2,
                "severity": "check",
                "src_bbox": [80, 280, 320, 330],
                "src_uncertain": False,
                "dst_bbox": [80, 280, 320, 330],
                "src_text": "تاريخ الإصدار: 2026-06-14 إلى 14/06/2026",
                "dst_text": "日期：2026-06-14",
            },
            {
                "id": 3,
                "severity": "check",
                "src_bbox": [80, 360, 320, 410],
                "src_uncertain": False,
                "dst_bbox": [80, 360, 320, 410],
                "src_text": "الوزن الصافي: 22.735 طن — رمز 127-A و 2026-INV-01",
                "dst_text": "净重 22.735 吨",
            },
        ],
    }
    page = build_review_page(doc, 0, review, "图像翻译附复核页")
    norm = _normalized_text(page)

    for token in ("INV-2026-4819", "2026-06-14", "14/06/2026", "22.735", "127-A", "2026-INV-01"):
        assert token in norm, f"expected {token!r} in extracted text: {norm!r}"

    # Verify visual left-to-right x-ordering of compound date and alphanumeric tokens inside RTL cells
    spans = _raw_spans(page)
    date_spans = [chars for _, chars, txt in spans if txt.strip() == "2026-06-14"]
    assert date_spans, "expected dedicated LTR span for '2026-06-14'"
    _assert_visible_ltr(date_spans[0], "2026-06-14")

    code_spans = [chars for _, chars, txt in spans if txt.strip() == "127-A"]
    assert code_spans, "expected dedicated LTR span for '127-A'"
    _assert_visible_ltr(code_spans[0], "127-A")
    doc.close()


def test_visible_ltr_order_check_rejects_reversed_date_and_code() -> None:
    def _chars(pairs: list[tuple[str, float]]) -> list[dict[str, Any]]:
        return [{"c": ch, "bbox": (x, 0.0, x + 5.0, 10.0)} for ch, x in pairs]

    # Leading/trailing invisible space glyphs from LRE/PDF (\u202a/\u202c) may sit ~0.0085 pt
    # right of the first visible glyph after MuPDF's integer TJ width-cancel adjustment.
    date_xs = [240.6984, 246.1044, 251.5104, 256.9164, 262.3224, 265.3824, 270.7884, 276.1944, 279.2544, 284.6604]
    date_with_bidi_spaces = _chars([("\xa0", 240.7069), *zip("2026-06-14", date_xs, strict=True), ("\xa0", 290.0664)])
    _assert_visible_ltr(date_with_bidi_spaces, "2026-06-14")

    code_xs = [210.0934, 214.8194, 219.5454, 224.2714, 227.1019]
    code_with_bidi_spaces = _chars([("\xa0", 210.1019), *zip("127-A", code_xs, strict=True), ("\xa0", 232.7629)])
    _assert_visible_ltr(code_with_bidi_spaces, "127-A")

    # Negative cases: reversed date (descending x or reversed chars) must fail.
    with pytest.raises(AssertionError):
        _assert_visible_ltr(_chars(list(zip("2026-06-14", reversed(date_xs), strict=True))), "2026-06-14")
    with pytest.raises(AssertionError):
        _assert_visible_ltr(_chars(list(zip("14-06-2026", date_xs, strict=True))), "2026-06-14")

    # Negative cases: reversed '127-A' (descending x or reversed chars) must fail.
    with pytest.raises(AssertionError):
        _assert_visible_ltr(_chars(list(zip("127-A", reversed(code_xs), strict=True))), "127-A")
    with pytest.raises(AssertionError):
        _assert_visible_ltr(_chars(list(zip("A-721", code_xs, strict=True))), "127-A")

    # Strict ordering on visible glyphs: even a tiny reversal between real digits must fail.
    swapped_date_xs = [240.6984, 240.6900, *date_xs[2:]]
    with pytest.raises(AssertionError):
        _assert_visible_ltr(_chars(list(zip("2026-06-14", swapped_date_xs, strict=True))), "2026-06-14")


def test_arabic_long_text_wraps_within_column_and_expands_row_height(tmp_path: Path) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png")

    doc = fitz.open()
    long_ar = (
        "الوزن الإجمالي الصافي للبضاعة المشحونة في الحاوية رقم 2026-06-14 "
        "هو 22.735 طن متري مع فحص الجودة قبل الشحن النهائي"
    )
    review = {
        "source_page": 3,
        "label": "阿语换行",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 2,
        "issues": [
            {
                "id": 1,
                "severity": "check",
                "src_bbox": [80, 210, 420, 270],
                "src_uncertain": False,
                "dst_bbox": [80, 210, 420, 270],
                "src_text": long_ar,
                "dst_text": "简短译文",
            },
            {
                "id": 2,
                "severity": "error",
                "src_bbox": [80, 320, 280, 370],
                "src_uncertain": False,
                "dst_bbox": [80, 320, 280, 370],
                "src_text": "كيس 127",
                "dst_text": "127 袋",
            },
        ],
    }
    page = build_review_page(doc, 0, review, "图像翻译附复核页")
    # Locate table src column bounds using header labels
    words = page.get_text("words")
    src_hdr = next(w for w in words if w[4] == "原文")
    dst_hdr = next(w for w in words if w[4] == "译文印成")
    src_x0, src_x1, hdr_y1 = src_hdr[0] - 5.0, dst_hdr[0] - 3.0, src_hdr[3]

    spans = _raw_spans(page)
    bag_span = next((bbox for bbox, _, txt in spans if "كيس" in txt and "127" in txt), None)
    assert bag_span is not None
    # All spans belonging to row 1 in the src column lie above row 2 ("كيس 127")
    row1_src_spans = [
        bbox for bbox, _, _ in spans
        if bbox[1] > hdr_y1 and bbox[3] < bag_span[1] + 1.0 and bbox[0] >= src_x0 and bbox[0] < src_x1
    ]
    assert row1_src_spans
    distinct_lines = sorted({round(b[1], 0) for b in row1_src_spans})
    assert len(distinct_lines) >= 2, f"expected wrapped multi-line Arabic row, got line y={distinct_lines}"
    # No span in row 1 src column overflows horizontally into the dst column
    assert all(b[2] <= src_x1 + 1.5 for b in row1_src_spans)
    # Row 2 starts strictly below the last wrapped line of row 1
    assert bag_span[1] > max(b[1] for b in row1_src_spans) + 5.0
    doc.close()


def test_arabic_picks_arabic_font_when_cjk_font_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fitz = require_fitz()
    src = _make_synthetic_png(tmp_path / "src.png")
    dst = _make_synthetic_png(tmp_path / "dst.png")

    monkeypatch.setattr("core.formats.pdf.pdf_review_page.find_cjk_font", lambda: None)

    spec = _resolve_cjk_font(fitz)
    assert spec.fontfile is None
    probe_issue = _Issue(1, "error", None, True, None, "كيس 127", "127 袋")
    rtl_ctx = _resolve_rtl_font_context(fitz, spec, [probe_issue])
    assert rtl_ctx is not None
    if FontSet().pick("كيس") is not None:
        assert rtl_ctx.rtl_font_path is not None and rtl_ctx.rtl_font_path.is_file()

    doc = fitz.open()
    review = {
        "source_page": 4,
        "label": "无中文字体回退",
        "src_image": str(src),
        "dst_image": str(dst),
        "attempts": 1,
        "issues": [
            {
                "id": 1,
                "severity": "error",
                "src_bbox": [80, 210, 260, 265],
                "src_uncertain": False,
                "dst_bbox": [85, 215, 265, 270],
                "src_text": "كيس 127",
                "dst_text": "127 bags",
            },
        ],
    }
    page = build_review_page(doc, 0, review, "附复核页")
    norm = _normalized_text(page)
    assert "كيس 127" in norm
    assert "سيك" not in norm
    doc.close()


def test_normalise_pdf_text_handles_windows_cmap_aliases() -> None:
    assert normalise_pdf_text("原文第\xa02\xa0页：发票") == "原文第 2 页：发票"
    assert normalise_pdf_text("红∙错误") == "红·错误"
    assert normalise_pdf_text("浅蓝∙核对") == "浅蓝·核对"
    assert normalise_pdf_text("复核页\xa0∙\xa0原文第\xa03\xa0页：长明细表") == "复核页 · 原文第 3 页：长明细表"
    assert normalise_pdf_text("复核页（续）∙\xa0原文第\xa03\xa0页：长明细表") == "复核页（续）· 原文第 3 页：长明细表"
    assert (
        normalise_pdf_text("翻译参数\xa0→\xa0PDF\xa0→\xa0图像翻译页附复核页")
        == "翻译参数 → PDF → 图像翻译页附复核页"
    )
    assert normalise_pdf_text("22.735\xa0t\n22.735\u202f吨") == "22.735 t\n22.735 吨"
    # Preserves fullwidth Chinese punctuation and unrelated characters strictly.
    assert normalise_pdf_text("原文（第 1 页）：「发票」") == "原文（第 1 页）：「发票」"
