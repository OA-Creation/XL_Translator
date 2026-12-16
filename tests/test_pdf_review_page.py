"""Tests for core.pdf_review_page.build_review_page."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from core.pdf_component import require_fitz
from core.pdf_review_page import (
    COLOR_CHECK,
    COLOR_ERROR,
    FOOTER_LINE_1,
    FOOTER_LINE_2_TEMPLATE,
    UNCERTAIN_NOTE,
    build_review_page,
)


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

    text = inserted.get_text()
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

    text = page.get_text()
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

    text = page.get_text()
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

    p1_text = doc[1].get_text()
    p2_text = doc[2].get_text()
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

    monkeypatch.setattr("core.pdf_review_page.find_cjk_font", lambda: None)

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
    text = page.get_text()
    assert "原文第 7 页：平面图" in text
    assert "本页未检出待复核项" in text
    assert FOOTER_LINE_1 in text
    assert FOOTER_LINE_2_TEMPLATE.format(setting_hint="附复核页") in text
    doc.close()
