"""PDF 图像重绘同行指标值核对的单元测试（core/formats/pdf/pdf_image_metric_check.py）。"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from core.formats.pdf.pdf_image_metric_check import (
    METRIC_VALUE_MISMATCH_KIND,
    check_metric_lines,
)
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_image_ocr_patch import (
    OcrItem,
    ReviewSpot,
    _group_horizontal_rows,
    _labels_match,
    replace_mismatched_regions_by_ocr,
)
from core.internal_switches import PDF_IMAGE_METRIC_LINE_CHECK, env_name, is_enabled

PAGE_SIZE = (1000, 1400)


def _item(
    text: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    label_text: str = "",
    label_key: str = "",
) -> OcrItem:
    return OcrItem(
        text=text,
        box=(x0, y0, x1, y1),
        label_text=label_text,
        label_key=label_key,
    )


def _run_check(
    src: list[OcrItem],
    dst: list[OcrItem],
    *,
    pairs: Sequence[tuple[str, str]] = (),
    src_size: tuple[int, int] = PAGE_SIZE,
    dst_size: tuple[int, int] = PAGE_SIZE,
) -> list[ReviewSpot]:
    return check_metric_lines(
        src,
        dst,
        source_size=src_size,
        redrawn_size=dst_size,
        translation_pairs=pairs,
        group_rows=_group_horizontal_rows,
        labels_match=_labels_match,
        spot_factory=ReviewSpot,
    )


def test_same_row_value_mismatch_caught_even_with_page_collision() -> None:
    """同页同时存在 40 和 10 时，某行 ≥40 误印成 ≥10 仍须检出并落在该行红框。"""
    src = [
        _item("序号", 40, 120, 100, 150),
        _item("检验项目", 160, 120, 320, 150),
        _item("指标", 520, 120, 640, 150),
        _item("检验结果", 720, 120, 860, 150),
        # 第 10 项：两子行分别为 ≥40 (结果 43) 与 ≥40 (结果 53)
        _item("10", 50, 300, 85, 330),
        _item("纵向", 200, 300, 280, 330),
        _item("≥40", 540, 300, 620, 330),
        _item("43", 760, 300, 810, 330),
        _item("横向", 200, 390, 280, 420),
        _item("≥40", 540, 390, 620, 420),
        _item("53", 760, 390, 810, 420),
        # 页面别处合法出现 10
        _item("11", 50, 480, 85, 510),
        _item("厚度", 200, 480, 280, 510),
        _item("≤10", 540, 480, 620, 510),
        _item("8", 760, 480, 810, 510),
    ]
    dst = [
        _item("No.", 40, 120, 100, 150),
        _item("Test item", 160, 120, 320, 150),
        _item("Requirement", 500, 120, 660, 150),
        _item("Test result", 720, 120, 860, 150),
        _item("10", 50, 305, 85, 335),
        _item("Longitudinal", 180, 305, 330, 335),
        _item("≥10", 540, 305, 620, 335),
        _item("43", 760, 305, 810, 335),
        _item("Transverse", 180, 395, 320, 425),
        _item("≥40", 540, 395, 620, 425),
        _item("53", 760, 395, 810, 425),
        _item("11", 50, 485, 85, 515),
        _item("Thickness", 180, 485, 310, 515),
        _item("≤10", 540, 485, 620, 515),
        _item("8", 760, 485, 810, 515),
    ]
    spots = _run_check(src, dst, pairs=[("纵向", "Longitudinal"), ("横向", "Transverse"), ("厚度", "Thickness")])
    assert len(spots) == 1
    sp = spots[0]
    assert isinstance(sp, ReviewSpot)
    assert sp.kind == METRIC_VALUE_MISMATCH_KIND
    assert sp.severity == "error"
    assert sp.source_value == "≥40"
    assert sp.printed_value == "≥10"
    assert sp.box_px == (50.0, 305.0, 810.0, 335.0)
    assert sp.src_box_px == (50.0, 300.0, 810.0, 330.0)
    assert sp.src_uncertain is False


def test_matching_values_and_sign_variants_not_flagged() -> None:
    """≥40 vs ≥40 以及全角/ASCII/斜体等价符号（⩾ >= ＞＝ ⩽ <= +/-）与等价小数不误报。"""
    src = [
        _item("拉伸强度", 120, 200, 260, 230),
        _item("⩾40", 520, 200, 600, 230),
        _item("失重率", 120, 300, 260, 330),
        _item("⩽1.0", 520, 300, 600, 330),
        _item("面积公差", 120, 400, 260, 430),
        _item("10±0.10", 520, 400, 640, 430),
        _item("最小间隙", 120, 500, 260, 530),
        _item("＞＝25", 520, 500, 620, 530),
    ]
    dst = [
        _item("Tensile strength", 120, 200, 320, 230),
        _item(">= 40", 520, 200, 610, 230),
        _item("Mass loss", 120, 300, 280, 330),
        _item("<=1", 520, 300, 600, 330),
        _item("Area tolerance", 120, 400, 320, 430),
        _item("10 +/- 0.1", 520, 400, 660, 430),
        _item("Min gap", 120, 500, 260, 530),
        _item("≥25", 520, 500, 600, 530),
    ]
    assert _run_check(src, dst) == []


def test_sign_mismatch_on_same_number_flagged() -> None:
    """同数值但比较符方向变错（≥40 → ≤40 或 >5 → <5）须检出。"""
    src = [
        _item("强度", 120, 200, 220, 230),
        _item("≥40", 520, 200, 600, 230),
        _item("间距", 120, 320, 220, 350),
        _item(">5", 520, 320, 580, 350),
    ]
    dst = [
        _item("Strength", 120, 200, 260, 230),
        _item("≤40", 520, 200, 600, 230),
        _item("Spacing", 120, 320, 260, 350),
        _item("<5", 520, 320, 580, 350),
    ]
    spots = _run_check(src, dst, pairs=[("强度", "Strength"), ("间距", "Spacing")])
    assert [(sp.source_value, sp.printed_value) for sp in spots] == [("≥40", "≤40"), (">5", "<5")]


def test_reordered_rows_and_small_position_shifts_not_flagged() -> None:
    """行顺序重排（按标签/译文对照配对）或小幅位置偏移（译文行高膨胀）不误报。"""
    src = [
        _item("延伸率", 120, 200, 240, 230),
        _item("≥40", 540, 200, 610, 230),
        _item("剥离强度", 120, 350, 260, 380),
        _item("≥10", 540, 350, 610, 380),
        _item("尺寸变化", 120, 500, 260, 530),
        _item("≤0.7", 540, 500, 620, 530),
    ]
    # 前两行顺序对调，第三行整体下移约 5% 页高并右移 40px
    dst = [
        _item("Peel strength", 120, 205, 300, 235),
        _item("≥10", 560, 205, 630, 235),
        _item("Elongation", 120, 360, 280, 390),
        _item("≥40", 560, 360, 630, 390),
        _item("Dimensional change", 160, 570, 380, 600),
        _item("≤0.7", 580, 570, 660, 600),
    ]
    pairs = [("延伸率", "Elongation"), ("剥离强度", "Peel strength"), ("尺寸变化", "Dimensional change")]
    assert _run_check(src, dst, pairs=pairs) == []


def test_tolerance_mismatch_flagged() -> None:
    """公差符 ±2 错印为 ±3 以及基数公差 10±0.10 错印为 10±0.20 须检出。"""
    src = [
        _item("宽度公差", 120, 220, 260, 250),
        _item("±2", 540, 220, 600, 250),
        _item("长度公差", 120, 340, 260, 370),
        _item("10±0.10", 540, 340, 650, 370),
    ]
    dst = [
        _item("Width tolerance", 120, 225, 320, 255),
        _item("±3", 540, 225, 600, 255),
        _item("Length tolerance", 120, 345, 330, 375),
        _item("10±0.20", 540, 345, 650, 375),
    ]
    spots = _run_check(src, dst, pairs=[("宽度公差", "Width tolerance"), ("长度公差", "Length tolerance")])
    assert len(spots) == 2
    assert {(sp.source_value, sp.printed_value) for sp in spots} == {("±2", "±3"), ("10±0.10", "10±0.20")}


def test_plain_sequence_numbers_without_signs_ignored() -> None:
    """不带符号的普通序号（1、2、10）与非指标列纯数字完全忽略，不产生误报。"""
    src = [
        _item("1", 50, 200, 80, 230),
        _item("项目甲", 160, 200, 280, 230),
        _item("合格", 700, 200, 780, 230),
        _item("2", 50, 300, 80, 330),
        _item("项目乙", 160, 300, 280, 330),
        _item("合格", 700, 300, 780, 330),
        _item("10", 50, 400, 90, 430),
        _item("项目丙 2025", 160, 400, 320, 430),
        _item("合格", 700, 400, 780, 430),
    ]
    dst = [
        _item("1", 50, 200, 80, 230),
        _item("Item A", 160, 200, 280, 230),
        _item("Pass", 700, 200, 780, 230),
        _item("3", 50, 300, 80, 330),
        _item("Item B", 160, 300, 280, 330),
        _item("Pass", 700, 300, 780, 330),
        _item("12", 50, 400, 90, 430),
        _item("Item C 2026", 160, 400, 320, 430),
        _item("Pass", 700, 400, 780, 430),
    ]
    assert _run_check(src, dst) == []


def test_result_column_compact_value_checked_but_lists_and_prose_ignored() -> None:
    """明确结果列内的紧凑单值差异须检出，逗号多值列表与长句正文不误报。"""
    src = [
        _item("检验项目", 140, 120, 300, 150),
        _item("指标", 500, 120, 620, 150),
        _item("检验结果", 720, 120, 860, 150),
        # 单值结果错印：43 → 48
        _item("延伸率", 140, 240, 260, 270),
        _item("≥40", 520, 240, 600, 270),
        _item("43", 760, 240, 810, 270),
        # 多值逗号列表与长句说明：跳过不误报
        _item("外观", 140, 340, 240, 370),
        _item("端面里进外出不得超过10mm", 460, 340, 680, 370),
        _item("3, 5, 4, 2, 6", 710, 340, 880, 370),
    ]
    dst = [
        _item("Test item", 140, 120, 300, 150),
        _item("Requirement", 480, 120, 640, 150),
        _item("Test result", 720, 120, 860, 150),
        _item("Elongation", 140, 240, 280, 270),
        _item("≥40", 520, 240, 600, 270),
        _item("48", 760, 240, 810, 270),
        _item("Appearance", 140, 340, 280, 370),
        _item("Telescoping shall not exceed 12 mm", 450, 340, 690, 370),
        _item("3, 5, 4", 730, 340, 860, 370),
    ]
    spots = _run_check(src, dst, pairs=[("延伸率", "Elongation"), ("外观", "Appearance")])
    assert [(sp.source_value, sp.printed_value) for sp in spots] == [("43", "48")]


def test_split_sign_and_number_boxes_on_same_row() -> None:
    """OCR 将符号与数字拆成相邻两框（'≥' + '40'）时仍能正确拼接比对。"""
    src = [
        _item("拉力", 120, 200, 200, 230),
        _item("≥", 520, 200, 540, 230),
        _item("40", 545, 200, 585, 230),
    ]
    dst = [
        _item("Force", 120, 200, 220, 230),
        _item("≥", 520, 200, 540, 230),
        _item("10", 545, 200, 585, 230),
    ]
    spots = _run_check(src, dst, pairs=[("拉力", "Force")])
    assert len(spots) == 1
    assert (spots[0].source_value, spots[0].printed_value) == ("≥40", "≥10")


def test_switch_default_off_skips_call_and_switch_on_flags_in_ocr_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """开关默认关闭时不调用 check_metric_lines 且不产出复核项；开启时检出同行指标错数。"""
    monkeypatch.delenv(env_name(PDF_IMAGE_METRIC_LINE_CHECK), raising=False)
    assert is_enabled(PDF_IMAGE_METRIC_LINE_CHECK) is False

    src_path = tmp_path / "src.png"
    red_path = tmp_path / "red.png"
    out_off = tmp_path / "out_off.png"
    out_on = tmp_path / "out_on.png"
    Image.new("RGB", (1000, 1400), (255, 255, 255)).save(src_path)
    Image.new("RGB", (1000, 1400), (255, 255, 255)).save(red_path)

    src_rows = [
        {"source_text": "10", "display_box": [50, 300, 85, 330], "display_rotation": 0},
        {"source_text": "纵向", "display_box": [180, 300, 260, 330], "display_rotation": 0},
        {"source_text": "≥40", "display_box": [540, 300, 620, 330], "display_rotation": 0},
        {"source_text": "横向", "display_box": [180, 400, 260, 430], "display_rotation": 0},
        {"source_text": "≥40", "display_box": [540, 400, 620, 430], "display_rotation": 0},
    ]
    dst_rows = [
        {"source_text": "10", "display_box": [50, 300, 85, 330], "display_rotation": 0},
        {"source_text": "Longitudinal", "display_box": [180, 300, 340, 330], "display_rotation": 0},
        {"source_text": "≥10", "display_box": [540, 300, 620, 330], "display_rotation": 0},
        {"source_text": "Transverse", "display_box": [180, 400, 330, 430], "display_rotation": 0},
        {"source_text": "≥40", "display_box": [540, 400, 620, 430], "display_rotation": 0},
    ]
    call_idx = {"n": 0}

    def fake_ocr(image: Image.Image, *args: object, **kwargs: object) -> list[dict[str, object]]:
        call_idx["n"] += 1
        rows = src_rows if call_idx["n"] == 1 else dst_rows
        sx, sy = image.size[0] / 1000.0, image.size[1] / 1400.0
        return [
            {
                **r,
                "display_box": [
                    r["display_box"][0] * sx,
                    r["display_box"][1] * sy,
                    r["display_box"][2] * sx,
                    r["display_box"][3] * sy,
                ],
            }
            for r in rows
        ]

    ctx = PageTextCheckContext(
        source_texts=["10 纵向 ≥40", "横向 ≥40"],
        approved_targets=["10 Longitudinal ≥40", "Transverse ≥40"],
        translation_pairs=[("纵向", "Longitudinal"), ("横向", "Transverse")],
    )

    # 1. 开关关闭：绝不调用 check_metric_lines，且不产生 metric_value_mismatch
    with patch(
        "core.formats.pdf.pdf_image_ocr_patch.check_metric_lines",
        side_effect=AssertionError("must not be called when switch is off"),
    ):
        res_off = replace_mismatched_regions_by_ocr(
            src_path,
            red_path,
            out_off,
            ocr_reader=fake_ocr,
            check_ctx=ctx,
            target_lang="en",
            page_number=5,
        )
    assert res_off.recheck_passed is True
    assert res_off.review_spots == []

    # 2. 开关打开：检出同行 ≥40 vs ≥10 错数并生成 error 级别 ReviewSpot
    monkeypatch.setenv(env_name(PDF_IMAGE_METRIC_LINE_CHECK), "1")
    call_idx["n"] = 0
    res_on = replace_mismatched_regions_by_ocr(
        src_path,
        red_path,
        out_on,
        ocr_reader=fake_ocr,
        check_ctx=ctx,
        target_lang="en",
        page_number=5,
    )
    assert res_on.recheck_passed is False
    metric_spots = [sp for sp in res_on.review_spots if sp.kind == METRIC_VALUE_MISMATCH_KIND]
    assert len(metric_spots) == 1
    assert metric_spots[0].severity == "error"
    assert metric_spots[0].source_value == "≥40"
    assert metric_spots[0].printed_value == "≥10"
    assert res_on.page_review is not None
    assert any(it["src_text"] == "≥40" and it["dst_text"] == "≥10" for it in res_on.page_review["issues"])
