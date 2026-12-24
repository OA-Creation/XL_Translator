"""双图 OCR 定位替换与原位「待复核」标注的单元测试（core/formats/pdf/pdf_image_ocr_patch.py）。

覆盖 maple 定稿的全部要求：
1. 按内容与同标签跨版面配对（差 1–2 位如 36415↔36418、3916482057↔391648205，单位错换 36.415 طن↔36.415 公斤，
   同标签字段值如 发票编号：9042700385↔90427003158），哪怕译图版面大幅偏移也能精准定位；
2. 缺失值（如 3916482057）：在译图找到同标签并按周围字高贴到右侧或下方；找不到标签时不自动回退整页，
   直接原地画「待复核」红框并在页面报告列「原文 vs 译图」；
3. 乱码水印：用 OCR 定位淡灰乱码水印并用源图水印切片替换，重叠深色正文时保留深色译文像素；
4. 无区域数量（> 6 处）与面积（> 20%）上限：能配对的全部替换；
5. 替换后二次 OCR 复检：
   - 全部一致 → 正常输出，清除「需复核」，不画红框；
   - 仍有不一致 → 保留译图并在对应位置画可见「待复核」框、在报告列「原文 vs 译图」、标「需复核」，
     绝不自动调用整页原图覆盖回退（translate_page_inplace 不被调用）；
6. 干净页零介入、零成本。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from core.formats.pdf.pdf_image_number_guard import (
    PDF_QC_NUMBER_MISMATCH,
    PageTextCheckContext,
)
from core.formats.pdf.pdf_image_ocr_patch import (
    PatchOp,
    find_unverified_printed_numbers,
    mark_unverified_numbers_on_page,
    number_pair_distance,
    paste_crop_soft_edge,
    render_review_comparison_image,
    replace_mismatched_regions_by_ocr,
)
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner
from core.formats.pdf.pdf_models import (
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PdfFileRecord,
    PdfPageRecord,
    PdfTaskSummary,
)
from core.formats.pdf.pdf_task_report import _summary_issues, _summary_to_report, record_review_reasons
from core.formats.pdf.pdf_vector.runner import InplaceHooks
from settings import AppSettings


def _draw_text_page(
    size: tuple[int, int],
    entries: list[tuple[str, int, int, tuple[int, int, int], int]],
    *,
    bg: tuple[int, int, int] = (248, 246, 240),
) -> tuple[Image.Image, dict[str, tuple[int, int, int, int]]]:
    im = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(im)
    boxes: dict[str, tuple[int, int, int, int]] = {}
    for text, x, y, fill, fsize in entries:
        font = ImageFont.load_default(fsize)
        draw.text((x, y), text, fill=fill, font=font)
        b = draw.textbbox((x, y), text, font=font)
        boxes[text] = (int(b[0]), int(b[1]), int(b[2]), int(b[3]))
    return im, boxes


def _count_red_pixels(im: Image.Image, box: tuple[int, int, int, int]) -> int:
    rgb = im.convert("RGB")
    w, h = rgb.size
    x0 = max(0, box[0])
    y0 = max(0, box[1])
    x1 = min(w, box[2])
    y1 = min(h, box[3])
    count = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            px = rgb.getpixel((x, y))
            if isinstance(px, tuple) and px[0] >= 180 and px[1] <= 90 and px[2] <= 80:
                count += 1
    return count


def _count_slate_blue_pixels(im: Image.Image, box: tuple[int, int, int, int]) -> int:
    rgb = im.convert("RGB")
    w, h = rgb.size
    x0 = max(0, box[0])
    y0 = max(0, box[1])
    x1 = min(w, box[2])
    y1 = min(h, box[3])
    count = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            px = rgb.getpixel((x, y))
            if isinstance(px, tuple) and px[2] >= 170 and px[2] - px[0] >= 45 and px[1] >= 120:
                count += 1
    return count


class OcrPatchPairingAndPlacementTests(unittest.TestCase):
    def test_number_pair_distance_matches_near_digits_and_rejects_unrelated(self) -> None:
        self.assertEqual(number_pair_distance("36415", "36418"), 1)
        self.assertEqual(number_pair_distance("3916482057", "391648205"), 1)
        self.assertEqual(number_pair_distance("583902741", "583902746"), 1)
        self.assertEqual(number_pair_distance("90427003158", "90427000158"), 1)
        self.assertIsNone(number_pair_distance("36415", "36415"))
        self.assertIsNone(number_pair_distance("36415", "36.413"))
        self.assertEqual(number_pair_distance("36.415", "36.413"), 1)
        self.assertIsNone(number_pair_distance("12", "13"))
        self.assertIsNone(number_pair_distance("36415", "99999"))

    def test_content_and_label_pairing_works_across_shifted_layout_and_recheck_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 源图：36415 KG 在左侧，3916482057 在顶部，Invoice No: 90427003158 在右上，36.415 ton 在中部
            src_im, src_boxes = _draw_text_page(
                (1200, 1600),
                [
                    ("Weight: 36415 KG", 80, 300, (25, 25, 25), 30),
                    ("ID: 3916482057", 80, 420, (25, 25, 25), 30),
                    ("Invoice No: 90427003158", 680, 180, (25, 25, 25), 30),
                    ("Qty: 36.415 ton", 80, 560, (25, 25, 25), 30),
                ],
            )
            # 译图故意大幅移位（偏移 250-400 px！）且四个值都出错：36418、391648205、9042700385、36.415 公斤
            red_im, red_boxes = _draw_text_page(
                (1200, 1600),
                [
                    ("Weight: 36418 KG", 460, 620, (25, 25, 25), 30),
                    ("ID: 391648205", 500, 820, (25, 25, 25), 30),
                    ("Invoice No: 9042700385", 120, 980, (25, 25, 25), 30),
                    ("Qty: 36.415 kg", 420, 1140, (25, 25, 25), 30),
                ],
            )
            src_path = root / "src.png"
            red_path = root / "red.png"
            out_path = root / "patched.png"
            src_im.save(src_path)
            red_im.save(red_path)

            call_idx = {"n": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_idx["n"] += 1
                sx = gray.size[0] / 1200.0
                sy = gray.size[1] / 1600.0
                if call_idx["n"] == 1:
                    return [
                        {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                        for txt, b in src_boxes.items()
                    ]
                if call_idx["n"] == 2:
                    return [
                        {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                        for txt, b in red_boxes.items()
                    ]
                # 第 3 次为替换后二次 OCR：全部数字和单位恢复正确
                fixed_texts = [
                    ("Weight: 36415 KG", red_boxes["Weight: 36418 KG"]),
                    ("ID: 3916482057", red_boxes["ID: 391648205"]),
                    ("Invoice No: 90427003158", red_boxes["Invoice No: 9042700385"]),
                    ("Qty: 36.415 ton", red_boxes["Qty: 36.415 kg"]),
                ]
                return [
                    {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                    for txt, b in fixed_texts
                ]

            ctx = PageTextCheckContext(
                source_texts=list(src_boxes.keys()),
                approved_targets=list(src_boxes.keys()),
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="zh"
            )
            self.assertTrue(res.applied)
            self.assertTrue(res.recheck_passed)
            self.assertEqual(res.replaced_count, 4)
            self.assertEqual(res.review_spots, [])
            self.assertEqual(call_idx["n"], 3)
            # 复检通过时不应画任何红色「待复核」框
            with Image.open(out_path) as out_im:
                self.assertEqual(_count_red_pixels(out_im, (0, 0, 1200, 1600)), 0)

    def test_missing_value_places_after_or_below_label_and_marks_spot_when_label_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) 标签存在（且右侧被另一行文字占住，应自动落到标签正下方）
            src_im, src_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("Customer No:", 80, 200, (25, 25, 25), 28),
                    ("3916482057", 290, 200, (20, 80, 180), 28),
                ],
            )
            red_im, red_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("Customer No:", 120, 400, (25, 25, 25), 28),
                    ("Blocked Right Column Text", 320, 400, (25, 25, 25), 28),
                ],
            )
            src_path = root / "src_m.png"
            red_path = root / "red_m.png"
            out_path = root / "out_m.png"
            src_im.save(src_path)
            red_im.save(red_path)

            call_idx = {"n": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_idx["n"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                if call_idx["n"] == 1:
                    return [
                        {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                        for txt, b in src_boxes.items()
                    ]
                if call_idx["n"] == 2:
                    return [
                        {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                        for txt, b in red_boxes.items()
                    ]
                # 验证蓝色的 3916482057 确实被贴到了标签正下方区域
                lbl_b = red_boxes["Customer No:"]
                return [
                    {"source_text": "Customer No:", "display_box": [lbl_b[0] * sx, lbl_b[1] * sy, lbl_b[2] * sx, lbl_b[3] * sy]},
                    {"source_text": "3916482057", "display_box": [lbl_b[0] * sx, (lbl_b[3] + 10) * sy, (lbl_b[0] + 180) * sx, (lbl_b[3] + 40) * sy]},
                ]

            ctx = PageTextCheckContext(
                source_texts=["Customer No: 3916482057"],
                approved_targets=["Customer No:", "Blocked Right Column Text"],
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx
            )
            self.assertTrue(res.applied)
            self.assertTrue(res.recheck_passed)
            self.assertEqual(res.replaced_count, 1)
            # 确认标签正下方确实出现了源图蓝色数字像素（右侧文字未被破坏）
            with Image.open(out_path) as out_im:
                lbl_b = red_boxes["Customer No:"]
                below_crop = out_im.crop((lbl_b[0], lbl_b[3], lbl_b[0] + 220, lbl_b[3] + 60)).convert("RGB")
                raw = below_crop.tobytes()
                has_blue = any(
                    raw[i + 2] > raw[i] + 40
                    for i in range(0, len(raw), 3)
                )
                self.assertTrue(has_blue, "missing value crop should be placed below label")

            # 2) 标签在译图里完全找不到：不回退整页，原地画「待复核」框并记录 原文 vs 译图
            red_nolbl, red_nolbl_boxes = _draw_text_page(
                (1000, 1000),
                [("Unrelated Header", 120, 400, (25, 25, 25), 28)],
            )
            red_nolbl_path = root / "red_nolbl.png"
            out_nolbl_path = root / "out_nolbl.png"
            red_nolbl.save(red_nolbl_path)

            call2 = {"n": 0}

            def fake_ocr_nolbl(gray, _progress=None, **_kw):
                call2["n"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                if call2["n"] == 1:
                    return [
                        {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                        for txt, b in src_boxes.items()
                    ]
                return [
                    {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                    for txt, b in red_nolbl_boxes.items()
                ]

            res2 = replace_mismatched_regions_by_ocr(
                src_path, red_nolbl_path, out_nolbl_path, ocr_reader=fake_ocr_nolbl, check_ctx=ctx, page_number=1
            )
            self.assertTrue(res2.applied)
            self.assertFalse(res2.recheck_passed)
            self.assertEqual(len(res2.review_spots), 1)
            self.assertEqual(res2.review_spots[0].source_value, "3916482057")
            self.assertEqual(res2.review_spots[0].printed_value, "（缺失）")
            self.assertIsNotNone(res2.review_spots[0].box_px)
            self.assertIsNotNone(res2.page_review)
            assert res2.page_review is not None
            self.assertEqual(len(res2.page_review["issues"]), 1)
            self.assertFalse(res2.page_review["issues"][0]["src_uncertain"])
            self.assertIsNotNone(res2.page_review["issues"][0]["src_bbox"])
            # 干净译图绝不画任何红框或标注文字
            with Image.open(out_nolbl_path) as out_im2:
                self.assertEqual(_count_red_pixels(out_im2, (0, 0, 1000, 1000)), 0)

    def test_no_region_limit_replaces_ten_mismatched_values_and_passes_recheck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 构造 10 个错数（超过旧版 6 处限制），全部应被替换且复检通过
            src_entries = [(f"1000{i}1", 100, 80 + i * 110, (25, 25, 25), 32) for i in range(10)]
            red_entries = [(f"1000{i}9", 500, 80 + i * 110, (25, 25, 25), 32) for i in range(10)]
            src_im, src_boxes = _draw_text_page((1000, 1300), src_entries)
            red_im, red_boxes = _draw_text_page((1000, 1300), red_entries)
            src_path = root / "src10.png"
            red_path = root / "red10.png"
            out_path = root / "out10.png"
            src_im.save(src_path)
            red_im.save(red_path)

            call_idx = {"n": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_idx["n"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1300.0
                if call_idx["n"] == 1:
                    return [
                        {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                        for txt, b in src_boxes.items()
                    ]
                if call_idx["n"] == 2:
                    return [
                        {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                        for txt, b in red_boxes.items()
                    ]
                # 二次复检 10 个数字全部恢复正确
                return [
                    {
                        "source_text": f"1000{i}1",
                        "display_box": [
                            red_boxes[f"1000{i}9"][0] * sx,
                            red_boxes[f"1000{i}9"][1] * sy,
                            red_boxes[f"1000{i}9"][2] * sx,
                            red_boxes[f"1000{i}9"][3] * sy,
                        ],
                    }
                    for i in range(10)
                ]

            ctx = PageTextCheckContext(
                source_texts=[f"1000{i}1" for i in range(10)],
                approved_targets=[f"1000{i}1" for i in range(10)],
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx
            )
            self.assertTrue(res.applied)
            self.assertTrue(res.recheck_passed)
            self.assertEqual(res.replaced_count, 10)
            self.assertEqual(res.review_spots, [])

    def test_watermark_replacement_preserves_dark_body_text(self) -> None:
        # 源图有淡灰蓝色水印（luma ~ 180），译图有淡灰乱码水印且叠着深黑正文
        src_im = Image.new("RGB", (1000, 1000), (250, 250, 250))
        sd = ImageDraw.Draw(src_im)
        sd.text((220, 420), "DRAFT", fill=(180, 195, 220), font=ImageFont.load_default(90))
        src_wm_box = sd.textbbox((220, 420), "DRAFT", font=ImageFont.load_default(90))

        red_im = Image.new("RGB", (1000, 1000), (250, 250, 250))
        rd = ImageDraw.Draw(red_im)
        rd.text((220, 420), "X", fill=(185, 185, 185), font=ImageFont.load_default(90))
        red_wm_box = rd.textbbox((220, 420), "X", font=ImageFont.load_default(90))
        # 深黑正文压在同一区域
        rd.text((230, 450), "Body Text", fill=(15, 15, 15), font=ImageFont.load_default(28))
        body_box = rd.textbbox((230, 450), "Body Text", font=ImageFont.load_default(28))

        op = PatchOp(
            kind="watermark",
            source_value="（原图水印）",
            printed_value="X",
            src_box=(float(src_wm_box[0]), float(src_wm_box[1]), float(src_wm_box[2]), float(src_wm_box[3])),
            dst_box=(float(red_wm_box[0]), float(red_wm_box[1]), float(red_wm_box[2]), float(red_wm_box[3])),
            label="watermark",
            preserve_dark_body=True,
        )
        patched = red_im.copy()
        paste_crop_soft_edge(patched, src_im, op)

        # 深黑正文像素（luma < 60）必须完好保留，没有被水印贴片抹掉
        body_crop = patched.crop((int(body_box[0]), int(body_box[1]), int(body_box[2]), int(body_box[3]))).convert("L")
        dark_pixels = sum(1 for lum in body_crop.tobytes() if lum < 60)
        self.assertGreater(dark_pixels, 20, "dark body text overlapping watermark must be preserved")

    def test_already_present_source_number_never_overwrites_unrelated_near_extra_number(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 源图里只有商业登记号 46418（假设 36415 KG 被水印遮挡未读出）；译图里有 46418 和错数 36418 KG
            src_im, src_boxes = _draw_text_page((1000, 1000), [("Reg: 46418", 100, 120, (25, 25, 25), 30)])
            red_im, red_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("Reg: 46418", 100, 120, (25, 25, 25), 30),
                    ("36418 KG", 480, 520, (25, 25, 25), 30),
                ],
            )
            src_path = root / "src_nomis.png"
            red_path = root / "red_nomis.png"
            out_path = root / "out_nomis.png"
            src_im.save(src_path)
            red_im.save(red_path)

            call_n = {"i": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_n["i"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                boxes = src_boxes if call_n["i"] == 1 else red_boxes
                return [
                    {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                    for txt, b in boxes.items()
                ]

            ctx = PageTextCheckContext(
                source_texts=["Reg: 46418"], approved_targets=["Reg: 46418"], has_ocr_source=True
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            # 46418 未缺失，绝不拿去覆盖 36418 KG；36418 保持原地并被标为 待复核
            self.assertEqual(res.replaced_count, 0)
            self.assertTrue(any(sp.printed_value == "36418" for sp in res.review_spots))

    def test_unit_mismatch_36_415_gongjin_marks_exact_box_not_36415_kg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 模拟：源页只读出 36415 KG 和 36.415（طن 被水印遮挡），
            # 译图同时印有合法的 36415 KG（y=320）和误译的 数量: 36.415 公斤（y=720）
            src_im, src_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("36415 KG", 120, 320, (25, 25, 25), 28),
                    ("36.415", 120, 720, (25, 25, 25), 28),
                ],
            )
            red_im, red_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("36415 KG", 120, 320, (25, 25, 25), 28),
                    ("Qty: 36.415 kg", 120, 720, (25, 25, 25), 28),
                ],
            )
            src_path = root / "src_u.png"
            red_path = root / "red_u.png"
            out_path = root / "out_u.png"
            src_im.save(src_path)
            red_im.save(red_path)

            call_n = {"i": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_n["i"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                if call_n["i"] == 1:
                    return [
                        {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                        for txt, b in src_boxes.items()
                    ]
                # 译图行：上面合法 36415 KG，下面错单位 数量: 36.415 公斤
                b_kg = red_boxes["36415 KG"]
                b_bad = red_boxes["Qty: 36.415 kg"]
                return [
                    {"source_text": "36415 KG", "display_box": [b_kg[0] * sx, b_kg[1] * sy, b_kg[2] * sx, b_kg[3] * sy]},
                    {"source_text": "数量: 36.415 公斤", "display_box": [b_bad[0] * sx, b_bad[1] * sy, b_bad[2] * sx, b_bad[3] * sy]},
                ]

            ctx = PageTextCheckContext(
                source_texts=["36415 KG", "36.415"],
                approved_targets=["36415 KG"],
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            unit_spots = [sp for sp in res.review_spots if sp.kind == "unit_mismatch"]
            self.assertEqual(len(unit_spots), 1)
            self.assertEqual(unit_spots[0].severity, "error")
            self.assertIn("36.415", unit_spots[0].printed_value)
            # 问题框必须精准指向 y≈720 的「数量: 36.415 公斤」，且干净译图上不画任何红框
            b_kg = red_boxes["36415 KG"]
            b_bad = red_boxes["Qty: 36.415 kg"]
            self.assertIsNotNone(unit_spots[0].box_px)
            assert unit_spots[0].box_px is not None
            self.assertGreater(unit_spots[0].box_px[1], b_kg[3])
            self.assertAlmostEqual(unit_spots[0].box_px[1], b_bad[1], delta=20)
            with Image.open(out_path) as clean_im:
                self.assertEqual(_count_red_pixels(clean_im, (0, 0, 1000, 1000)), 0)

    def test_truncated_source_decimal_and_zero_noise_do_not_mispaste_or_flag_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 高分辨率源图（> 2300px）触发 2000px 补读，模拟补读产生 36.41 / 29384 截断噪点与 000 水印杂点
            src_im, _ = _draw_text_page((2400, 1200), [("Total: 36.415 ton", 100, 200, (25, 25, 25), 32)])
            red_im, _ = _draw_text_page((2400, 1200), [("Total: 36.415 ton", 100, 200, (25, 25, 25), 32)])
            src_path = root / "src_trunc.png"
            red_path = root / "red_trunc.png"
            out_path = root / "out_trunc.png"
            src_im.save(src_path)
            red_im.save(red_path)

            def fake_ocr(gray, _progress=None, **kw):
                sx = gray.size[0] / 2400.0
                sy = gray.size[1] / 1200.0
                packs = kw.get("packs") or ()
                # 源图语言包读出完整串；默认数字补读（packs=()）返回落入大框内的截断前缀 36.41 / 29384 和 000
                if packs and gray.size[0] >= 2100:
                    return [
                        {"source_text": "Tel: (+985) 29384750", "display_box": [100 * sx, 900 * sy, 900 * sx, 940 * sy]},
                        {"source_text": "Total: 36.415 ton", "display_box": [100 * sx, 200 * sy, 600 * sx, 240 * sy]},
                    ]
                if not packs and gray.size[0] <= 2050:
                    return [
                        {"source_text": "29384", "display_box": [450 * sx, 902 * sy, 580 * sx, 938 * sy]},
                        {"source_text": "36.41", "display_box": [240 * sx, 202 * sy, 360 * sx, 238 * sy]},
                        {"source_text": "000", "display_box": [1200 * sx, 400 * sy, 1290 * sx, 435 * sy]},
                    ]
                return [
                    {"source_text": "Tel: (+985) 29384750", "display_box": [100 * sx, 900 * sy, 900 * sx, 940 * sy]},
                    {"source_text": "Total: 36.415 ton", "display_box": [100 * sx, 200 * sy, 600 * sx, 240 * sy]},
                ]

            fake_ocr.packs = ("zh", "ar")  # type: ignore[attr-defined]
            ctx = PageTextCheckContext(
                source_texts=["Tel: (+985) 29384750", "Total: 36.415 ton"],
                approved_targets=["Tel: (+985) 29384750", "Total: 36.415 ton"],
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="zh"
            )
            self.assertTrue(res.applied)
            self.assertTrue(res.recheck_passed)
            self.assertEqual(res.replaced_count, 0)
            self.assertEqual(res.review_spots, [])

    def test_two_color_error_vs_cosmetic_markers_and_comparison_legend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1 处真实错误（单价 52.4713 → 13 AED）+ 1 处页脚 OCR 字形噪声（(+985) 被读作 (+98S) 抽成 98）
            src_im, src_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("Price: 52.4713 AED", 100, 300, (25, 25, 25), 28),
                    ("Fax: (+985) 23517642", 100, 820, (25, 25, 25), 28),
                ],
            )
            red_im, red_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("Price: 13 AED", 100, 300, (25, 25, 25), 28),
                    ("Fax: (+98S) 23517642", 100, 820, (25, 25, 25), 28),
                ],
            )
            src_path = root / "src_2c.png"
            red_path = root / "red_2c.png"
            out_path = root / "out_2c.png"
            cmp_path = root / "cmp_2c.png"
            src_im.save(src_path)
            red_im.save(red_path)

            call_n = {"i": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_n["i"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                boxes = src_boxes if call_n["i"] == 1 else red_boxes
                return [
                    {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                    for txt, b in boxes.items()
                ]

            ctx = PageTextCheckContext(
                source_texts=["Price: 52.4713 AED", "Fax: (+985) 23517642"],
                approved_targets=["单价：52.4713 AED", "传真：(+985) 23517642"],
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            err_spots = [sp for sp in res.review_spots if sp.severity == "error"]
            cos_spots = [sp for sp in res.review_spots if sp.severity == "cosmetic"]
            self.assertTrue(any(sp.printed_value == "13" for sp in err_spots), res.review_spots)
            self.assertTrue(any(sp.printed_value == "98" for sp in cos_spots), res.review_spots)

            # 干净译图绝不画红色或浅蓝标注框；ReviewIssue 用 "error" / "check" 区分两档
            self.assertTrue(any(it["severity"] == "error" and it["dst_text"] == "13" for it in res.review_issues))
            self.assertTrue(any(it["severity"] == "check" and it["dst_text"] == "98" for it in res.review_issues))
            with Image.open(out_path) as clean_im:
                self.assertEqual(_count_red_pixels(clean_im, (0, 0, 1000, 1000)), 0)
                self.assertEqual(_count_slate_blue_pixels(clean_im, (0, 0, 1000, 1000)), 0)
                saved = render_review_comparison_image(
                    src_im, clean_im, res.review_spots, cmp_path, title="Test Comparison"
                )
                self.assertTrue(saved.is_file())
                with Image.open(saved) as cmp_im:
                    # 对比图包含底部图例，总高度应明显大于单页高度
                    self.assertGreater(cmp_im.height, clean_im.height + 150)

    def test_mixed_error_and_cosmetic_message_omits_box_color(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im, src_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("Price: 52.4713 AED", 100, 300, (25, 25, 25), 28),
                    ("Fax: (+985) 23517642", 100, 820, (25, 25, 25), 28),
                ],
            )
            red_im, red_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("Price: 13 AED", 100, 300, (25, 25, 25), 28),
                    ("Fax: (+98S) 23517642", 100, 820, (25, 25, 25), 28),
                ],
            )
            src_path = root / "src_msg.png"
            red_path = root / "red_msg.png"
            out_path = root / "out_msg.png"
            src_im.save(src_path)
            red_im.save(red_path)

            call_n = {"i": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_n["i"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                boxes = src_boxes if call_n["i"] == 1 else red_boxes
                return [
                    {"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}
                    for txt, b in boxes.items()
                ]

            ctx = PageTextCheckContext(
                source_texts=["Price: 52.4713 AED", "Fax: (+985) 23517642"],
                approved_targets=["单价：52.4713 AED", "传真：(+985) 23517642"],
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx
            )
            self.assertIn("轻度核对提示", res.message)
            self.assertNotIn("浅蓝核对提示", res.message)


class RunnerOcrPatchIntegrationTests(unittest.TestCase):
    def _make_runner_and_page(
        self,
        root: Path,
        *,
        src_im: Image.Image,
        red_im: Image.Image,
        ocr_reader,
        flags: list[str],
        check_ctx: PageTextCheckContext,
    ) -> tuple[PdfImageTranslationRunner, PdfFileRecord, PdfPageRecord, SimpleNamespace]:
        src_path = root / "source" / "page_001.png"
        red_path = root / "translated" / "page_001.png"
        src_path.parent.mkdir(parents=True, exist_ok=True)
        red_path.parent.mkdir(parents=True, exist_ok=True)
        src_im.save(src_path)
        red_im.save(red_path)
        src_pdf = root / "invoice.pdf"
        src_pdf.write_bytes(b"%PDF-1.4\n")

        settings = AppSettings(target_lang="zh")
        settings.pdf.target_lang = "zh"
        settings.output.use_custom_output_dir = True
        settings.output.custom_output_dir = str(root / "out")

        hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=ocr_reader)
        runner = PdfImageTranslationRunner(
            [], settings, source_root=root, task_logger_enabled=False, page_text_hooks=hooks
        )
        runner._page_text_contexts[(str(src_pdf), 1)] = check_ctx

        page = PdfPageRecord(
            page_number=1,
            source_image_path=str(src_path),
            translated_image_path=str(red_path),
            file_name="invoice.pdf",
            status="success",
            attempts=2,
            quality_flags=list(flags),
            quality_message="译图数字与原文不一致，请核对数字" if flags else "",
            source_width_px=src_im.width,
            source_height_px=src_im.height,
            page_width_pt=595,
            page_height_pt=842,
        )
        record = PdfFileRecord(
            name="invoice.pdf",
            source_path=str(src_pdf),
            relative_path="invoice.pdf",
            source_copy_path=str(src_pdf),
            page_count=1,
            pages=[page],
        )
        prepared = SimpleNamespace(
            item=SimpleNamespace(path=src_pdf),
            record=record,
            translated_pages_dir=red_path.parent,
            translated_pdf_path=root / "out" / "invoice_zh.pdf",
        )
        return runner, record, page, prepared

    def test_recheck_pass_clears_review_flag_and_never_calls_whole_page_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im, src_boxes = _draw_text_page((1000, 1000), [("Weight: 36415 KG", 100, 200, (25, 25, 25), 30)])
            red_im, red_boxes = _draw_text_page((1000, 1000), [("Weight: 36418 KG", 350, 450, (25, 25, 25), 30)])
            calls = {"n": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                calls["n"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                if calls["n"] == 1:
                    b = src_boxes["Weight: 36415 KG"]
                    return [{"source_text": "Weight: 36415 KG", "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}]
                b = red_boxes["Weight: 36418 KG"]
                txt = "Weight: 36418 KG" if calls["n"] == 2 else "Weight: 36415 KG"
                return [{"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}]

            ctx = PageTextCheckContext(
                source_texts=["Weight: 36415 KG"], approved_targets=["Weight: 36415 KG"], has_ocr_source=True
            )
            runner, record, page, prepared = self._make_runner_and_page(
                root, src_im=src_im, red_im=red_im, ocr_reader=fake_ocr, flags=[PDF_QC_NUMBER_MISMATCH], check_ctx=ctx
            )

            with patch("core.formats.pdf.pdf_vector.translate_page_inplace", side_effect=AssertionError("must not call whole-page fallback")):
                runner._repair_image_number_mismatch_pages([prepared])
                runner._refresh_file_record_counts(record)

            # 复检通过：清掉需复核标记，正常输出，不走整页原图覆盖
            self.assertFalse(page.inplace_requested)
            self.assertEqual(page.quality_flags, [])
            self.assertEqual(page.quality_message, "")
            self.assertEqual(page.ocr_patch_review_items, [])
            self.assertEqual(record.quality_flagged_page_count, 0)
            self.assertEqual(record_review_reasons(record), [])
            self.assertEqual(_summary_issues([record]), [])

    def test_the_repair_clears_the_unread_note_only_when_it_read_the_drawing(self) -> None:
        for read in (True, False):
            with self.subTest(read=read), tempfile.TemporaryDirectory() as tmp:
                source, _boxes = _draw_text_page((1000, 1000), [("Total 36415", 100, 200, (25, 25, 25), 30)])
                drawn, _boxes = _draw_text_page((1000, 1000), [("合计 36418", 350, 450, (25, 25, 25), 30)])
                texts = iter(["Total 36415"])

                def ocr(gray, _progress=None, **_kw):
                    text = next(texts, "合计 36418" if read else "")
                    w, h = gray.size
                    return [{"source_text": text, "display_box": [0.1 * w, 0.2 * h, 0.5 * w, 0.24 * h]}] if text else []

                runner, _record, page, prepared = self._make_runner_and_page(
                    Path(tmp), src_im=source, red_im=drawn, ocr_reader=ocr, flags=[PDF_QC_NUMBER_MISMATCH],
                    check_ctx=PageTextCheckContext(source_texts=["Total 36415"], approved_targets=["合计 36415"], has_ocr_source=True))
                page.check_notes = ({"kind": "drawn_unread"},)
                runner._repair_image_number_mismatch_pages([prepared])
                self.assertEqual(page.check_notes, () if read else ({"kind": "drawn_unread"},))

    def test_recheck_fail_draws_marker_writes_report_entry_and_never_calls_whole_page_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im, src_boxes = _draw_text_page((1000, 1000), [("Weight: 36415 KG", 100, 200, (25, 25, 25), 30)])
            red_im, red_boxes = _draw_text_page((1000, 1000), [("Weight: 36418 KG", 350, 450, (25, 25, 25), 30)])
            calls = {"n": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                calls["n"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                if calls["n"] == 1:
                    b = src_boxes["Weight: 36415 KG"]
                    return [{"source_text": "Weight: 36415 KG", "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}]
                # 第 2 次和第 3 次（替换后二次复检）仍读出 36418，模拟替换后仍不一致
                b = red_boxes["Weight: 36418 KG"]
                return [{"source_text": "Weight: 36418 KG", "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}]

            ctx = PageTextCheckContext(
                source_texts=["Weight: 36415 KG"], approved_targets=["Weight: 36415 KG"], has_ocr_source=True
            )
            runner, record, page, prepared = self._make_runner_and_page(
                root, src_im=src_im, red_im=red_im, ocr_reader=fake_ocr, flags=[PDF_QC_NUMBER_MISMATCH], check_ctx=ctx
            )

            with patch("core.formats.pdf.pdf_vector.translate_page_inplace", side_effect=AssertionError("must not call whole-page fallback")):
                runner._repair_image_number_mismatch_pages([prepared])
                runner._refresh_file_record_counts(record)

            # 不自动回退整页；译图上画了可见红框「待复核」，报告列「原文 vs 译图」，页面标「需复核」
            self.assertFalse(page.inplace_requested)
            self.assertIn(PDF_QC_NUMBER_MISMATCH, page.quality_flags)
            self.assertIn("请核对数字", page.quality_message)
            self.assertEqual(record.quality_flagged_page_count, 1)
            self.assertTrue(page.ocr_patch_review_items)
            self.assertTrue(
                any(
                    item.get("source_value") == "36415" or item.get("printed_value") == "36418"
                    for item in page.ocr_patch_review_items
                )
            )
            # 干净译图绝不画红框；PageReview 挂在文件结果与运行器上供输出阶段使用
            with Image.open(page.translated_image_path) as clean_im:
                self.assertEqual(_count_red_pixels(clean_im, (0, 0, 1000, 1000)), 0)
            reviews = runner.get_record_page_reviews(record.source_path)
            self.assertEqual(len(reviews), 1)
            self.assertEqual(prepared.page_reviews, reviews)
            self.assertEqual(reviews[0]["source_page"], 1)
            self.assertTrue(reviews[0]["issues"])

            summary = PdfTaskSummary(
                status=PDF_OUTPUT_STATE_NEEDS_REVIEW,
                output_dir=str(root / "out"),
                target_lang="zh",
                target_lang_label="简体中文",
                started_at="",
                completed_at="",
                elapsed_sec=1.0,
                file_count=1,
                total_page_count=1,
                generated_pdf_count=1,
                placeholder_page_count=0,
                emergency_ratio_normalized_count=0,
                retry_count=1,
                suspect_adopted_page_count=1,
                files=[record],
            )
            report_md = _summary_to_report(summary)
            self.assertIn("待复核数字/单位标记", report_md)
            self.assertIn("36415", report_md)
            self.assertIn("36418", report_md)
            self.assertTrue(any(i["severity"] == "needs_review" for i in _summary_issues([record])))

    def test_clean_page_never_runs_ocr_patch_or_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            im, _ = _draw_text_page((800, 800), [("Clean Page 2026", 100, 100, (25, 25, 25), 28)])
            ocr_calls = {"n": 0}

            def counting_ocr(_gray, _progress=None, **_kw):
                ocr_calls["n"] += 1
                return []

            ctx = PageTextCheckContext(source_texts=["Clean Page 2026"], approved_targets=["Clean Page 2026"])
            runner, record, page, prepared = self._make_runner_and_page(
                root, src_im=im, red_im=im, ocr_reader=counting_ocr, flags=[], check_ctx=ctx
            )
            with patch("core.formats.pdf.pdf_vector.translate_page_inplace", side_effect=AssertionError("must not call fallback")):
                runner._repair_image_number_mismatch_pages([prepared])
                runner._refresh_file_record_counts(record)

            self.assertEqual(ocr_calls["n"], 0)
            self.assertEqual(page.quality_flags, [])
            self.assertEqual(page.ocr_patch_review_items, [])
            self.assertEqual(record_review_reasons(record), [])

    def test_v2_invented_single_digit_1_in_quantity_and_price_columns_both_boxed_red(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 合成表格：原文序号=1，数量=38 袋/36.415 吨，单价=52.4713 AED，总计=1,468.390 AED；
            # 重绘表在「数量」和「单价」两栏各凭空印出单个数字「1」，必须只红框这两处而绝不误框「序号」栏的「1」。
            src_im = Image.new("RGB", (1400, 1800), (248, 248, 248))
            red_im = Image.new("RGB", (1400, 1800), (248, 248, 248))
            src_path = root / "src_v2.png"
            red_path = root / "red_v2.png"
            out_patch = root / "out_v2_patch.png"
            out_mark = root / "out_v2_mark.png"
            src_im.save(src_path)
            red_im.save(red_path)

            src_rows = [
                {"source_text": "No", "display_box": [120, 760, 170, 790]},
                {"source_text": "Quantity", "display_box": [440, 760, 560, 790]},
                {"source_text": "Price", "display_box": [600, 760, 680, 790]},
                {"source_text": "Weight", "display_box": [720, 760, 820, 790]},
                {"source_text": "Total", "display_box": [960, 760, 1080, 790]},
                {"source_text": "1", "display_box": [135, 860, 155, 888]},
                {"source_text": "38 كيس / 36.415 طن", "display_box": [430, 860, 570, 892]},
                {"source_text": "52.4713 AED", "display_box": [595, 860, 695, 888]},
                {"source_text": "36415 KG", "display_box": [720, 860, 825, 888]},
                {"source_text": "1,468.390 AED", "display_box": [950, 860, 1100, 888]},
            ]
            # 译图表格：序号=1（合法）、描述、数量=1（凭空）、单价=1（凭空）、总计=1,468.390 AED
            b_serial = (135, 860, 155, 888)
            b_qty_1 = (490, 860, 510, 888)
            b_price_1 = (630, 860, 650, 888)
            red_rows = [
                {"source_text": "序号", "display_box": [120, 760, 175, 790]},
                {"source_text": "描述", "display_box": [240, 760, 380, 790]},
                {"source_text": "数量", "display_box": [470, 760, 535, 790]},
                {"source_text": "单价", "display_box": [610, 760, 675, 790]},
                {"source_text": "总计", "display_box": [960, 760, 1040, 790]},
                {"source_text": "1", "display_box": list(b_serial)},
                {"source_text": "再生通用聚碳酸酯原料", "display_box": [220, 850, 410, 900]},
                {"source_text": "1", "display_box": list(b_qty_1)},
                {"source_text": "1", "display_box": list(b_price_1)},
                {"source_text": "1,468.390 AED", "display_box": [950, 860, 1110, 888]},
            ]

            call_n = {"i": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_n["i"] += 1
                sx = gray.size[0] / 1400.0
                sy = gray.size[1] / 1800.0
                rows = src_rows if call_n["i"] == 1 else red_rows
                return [
                    {
                        "source_text": r["source_text"],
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
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=["序号", "数量", "单价", "总计", "1,468.390 AED"],
                source_boxes=src_rows,
                source_box_page_size=(1400.0, 1800.0),
                has_ocr_source=True,
            )

            # 1) 完整 replace_mismatched_regions_by_ocr 路径：数量栏与单价栏的「1」都被红框标出，序号栏的「1」不被框
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_patch, ocr_reader=fake_ocr, check_ctx=ctx, page_number=2
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            unverified_ones = [
                sp for sp in res.review_spots if sp.kind == "unverified_number" and sp.printed_value == "1"
            ]
            self.assertEqual(len(unverified_ones), 2, res.review_spots)
            self.assertTrue(all(sp.severity == "error" and sp.source_value == "（原文无此数字）" for sp in unverified_ones))
            # 干净译图不画红框；两个问题框精准指向「数量」「单价」两栏的「1」，不包含「序号」栏
            one_boxes = [sp.box_px for sp in unverified_ones]
            self.assertTrue(any(b is not None and abs(b[0] - b_qty_1[0]) < 10 for b in one_boxes), one_boxes)
            self.assertTrue(any(b is not None and abs(b[0] - b_price_1[0]) < 10 for b in one_boxes), one_boxes)
            self.assertFalse(any(b is not None and abs(b[0] - b_serial[0]) < 10 for b in one_boxes), one_boxes)
            with Image.open(out_patch) as clean_im:
                self.assertEqual(_count_red_pixels(clean_im, (0, 0, 1400, 1800)), 0)

            # 2) mark_unverified_numbers_on_page 路径（未触发重绘异常但缓存了 OCR 框）：同样抓出两处「1」
            mark_res = mark_unverified_numbers_on_page(
                red_path,
                out_mark,
                ocr_rows=red_rows,
                ocr_image_size=(1400, 1800),
                check_ctx=ctx,
                page_number=2,
            )
            self.assertTrue(mark_res.applied)
            self.assertEqual(len(mark_res.review_spots), 2, mark_res.review_spots)

            # 3) 对照：若原文数量栏本身就是 Quantity=1，则译图 数量=1 不得误报
            clean_src_rows = [
                {"source_text": "No", "display_box": [120, 760, 170, 790]},
                {"source_text": "Quantity", "display_box": [440, 760, 560, 790]},
                {"source_text": "1", "display_box": [135, 860, 155, 888]},
                {"source_text": "1", "display_box": [490, 860, 510, 888]},
            ]
            clean_red_rows = [
                {"source_text": "序号", "display_box": [120, 760, 175, 790]},
                {"source_text": "数量", "display_box": [470, 760, 535, 790]},
                {"source_text": "1", "display_box": [135, 860, 155, 888]},
                {"source_text": "1", "display_box": [490, 860, 510, 888]},
            ]
            clean_ctx = PageTextCheckContext(
                source_texts=["No", "Quantity: 1", "1"],
                source_boxes=clean_src_rows,
                source_box_page_size=(1400.0, 1800.0),
            )
            clean_mark = mark_unverified_numbers_on_page(
                red_path,
                root / "out_clean_qty1.png",
                ocr_rows=clean_red_rows,
                ocr_image_size=(1400, 1800),
                check_ctx=clean_ctx,
                page_number=1,
            )
            self.assertFalse(clean_mark.applied)
            self.assertEqual(clean_mark.review_spots, [])

    def test_unverified_number_check_ignores_page_numbers_lists_dates_math_and_ocr_splits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            im = Image.new("RGB", (1200, 1600), (255, 255, 255))
            red_path = root / "clean_academic.png"
            im.save(red_path)

            source_texts = [
                "1 Introduction",
                "Figure 1: Predicted temperature",
                "1. First point",
                "2. Second point",
                "1: lo ← 0, hi ← n - 1",
                "2: while lo <= hi do",
                "Theorem 3.1",
                "1 / (1 - r)",
                "For example {1} ⊆ {1, 2}",
                "Date: 11/10/2026 and 05/03/2026",
                "Total: 1,468.390 AED",
                "Tel: 23570948/9",
            ]
            red_rows = [
                # 章节左编号（孤立单数字 + 右侧标题）
                {"source_text": "1", "display_box": [80, 180, 98, 206]},
                {"source_text": "引言概述", "display_box": [112, 180, 260, 206]},
                # 图表/定理/公式/文献编号
                {"source_text": "图 1：预测温度变化", "display_box": [80, 240, 380, 266]},
                {"source_text": "定理 3.1", "display_box": [80, 290, 200, 316]},
                {"source_text": "(1)", "display_box": [1040, 340, 1080, 366]},
                {"source_text": "[2]", "display_box": [80, 380, 120, 406]},
                # 列表与算法行号
                {"source_text": "1. 第一条结论", "display_box": [80, 430, 320, 456]},
                {"source_text": "2. 第二条结论", "display_box": [80, 470, 320, 496]},
                {"source_text": "1: lo ← 0, hi ← n - 1", "display_box": [80, 520, 420, 546]},
                # 数学分式分子 1（紧邻公式行）
                {"source_text": "1", "display_box": [420, 580, 436, 604]},
                {"source_text": "1 − r", "display_box": [400, 610, 460, 634]},
                # 原文已有日期改写为中文日期
                {"source_text": "2026年10月11日", "display_box": [80, 700, 280, 726]},
                {"source_text": "5月3日", "display_box": [320, 700, 420, 726]},
                # OCR 拆块：1,468.390 拆成 "1" + "468.390 AED"，23570948/9 拆成 "23570948" + "9"
                {"source_text": "1", "display_box": [80, 780, 96, 806]},
                {"source_text": "468.390 AED", "display_box": [104, 780, 240, 806]},
                {"source_text": "23570948", "display_box": [320, 780, 440, 806]},
                {"source_text": "9", "display_box": [450, 780, 466, 806]},
                # 细长竖线边框被误认成 1（宽高比异常）
                {"source_text": "1", "display_box": [700, 820, 706, 940]},
                # 底边距页码（y > 92%）
                {"source_text": "2", "display_box": [590, 1520, 610, 1546]},
            ]
            ctx = PageTextCheckContext(source_texts=source_texts, approved_targets=source_texts)
            res = mark_unverified_numbers_on_page(
                red_path,
                root / "out_academic.png",
                ocr_rows=red_rows,
                ocr_image_size=(1200, 1600),
                check_ctx=ctx,
                page_number=2,
            )
            self.assertFalse(res.applied, res.review_spots)
            self.assertTrue(res.recheck_passed)
            self.assertEqual(res.review_spots, [])
            # 直接调用 find_unverified_printed_numbers 也应返回空
            from core.formats.pdf.pdf_image_ocr_patch import _build_items_from_ocr_rows

            items = _build_items_from_ocr_rows(red_rows, (1200, 1600))
            self.assertEqual(
                find_unverified_printed_numbers(
                    source_texts=source_texts,
                    redrawn_items=items,
                    img_size=(1200, 1600),
                    page_number=2,
                ),
                [],
            )

    def test_unflagged_page_with_invented_table_digit_gets_marked_without_extra_ocr_or_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            im = Image.new("RGB", (1200, 1600), (250, 250, 250))
            ocr_calls = {"n": 0}

            def counting_ocr(_gray, _progress=None, **_kw):
                ocr_calls["n"] += 1
                return []

            ctx = PageTextCheckContext(
                source_texts=["No", "Quantity", "1", "38 bags / 36.415 ton"],
                approved_targets=["序号", "数量"],
                has_ocr_source=True,
            )
            runner, record, page, prepared = self._make_runner_and_page(
                root, src_im=im, red_im=im, ocr_reader=counting_ocr, flags=[], check_ctx=ctx
            )
            # 模拟 _verify_redrawn_page_content 留下的单次 OCR 缓存（无多位数错、仅数量栏凭空多出「1」）
            cached_rows = [
                {"source_text": "序号", "display_box": [120, 400, 180, 430]},
                {"source_text": "数量", "display_box": [420, 400, 480, 430]},
                {"source_text": "1", "display_box": [140, 490, 160, 518]},
                {"source_text": "1", "display_box": [440, 490, 460, 518]},
                {"source_text": "再生塑料", "display_box": [220, 490, 360, 518]},
            ]
            runner._redrawn_ocr_cache = {(str(record.source_path), 1): (cached_rows, (1200, 1600))}

            with patch("core.formats.pdf.pdf_vector.translate_page_inplace", side_effect=AssertionError("must not call fallback")):
                runner._repair_image_number_mismatch_pages([prepared])
                runner._refresh_file_record_counts(record)

            # 零额外 OCR 调用，不回退整页，干净译图不画红框，PageReview 与报告条目准确记录「1」
            self.assertEqual(ocr_calls["n"], 0)
            self.assertFalse(page.inplace_requested)
            self.assertIn(PDF_QC_NUMBER_MISMATCH, page.quality_flags)
            self.assertEqual(len(page.ocr_patch_review_items), 1)
            self.assertEqual(page.ocr_patch_review_items[0]["source_value"], "（原文无此数字）")
            self.assertEqual(page.ocr_patch_review_items[0]["printed_value"], "1")
            with Image.open(page.translated_image_path) as clean_im:
                self.assertEqual(_count_red_pixels(clean_im, (0, 0, 1200, 1600)), 0)
            reviews = runner.get_record_page_reviews(record.source_path)
            self.assertEqual(len(reviews), 1)
            self.assertEqual(reviews[0]["issues"][0]["dst_text"], "1")
            self.assertEqual(reviews[0]["issues"][0]["dst_bbox"], [440.0, 490.0, 460.0, 518.0])

    def test_chinese_date_baseline_reconciles_same_day_and_flags_wrong_day(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import _build_items_from_ocr_rows

        size = (1200, 1600)
        src_texts = ["报告编号：2024B0593", "签发日期：二〇二四年三月十四日"]

        good_items = _build_items_from_ocr_rows(
            [
                {"source_text": "Report No.: 2024B0593", "display_box": [120, 120, 520, 150]},
                {"source_text": "Issue Date: March 14, 2024", "display_box": [120, 1320, 540, 1350]},
            ],
            size,
        )
        self.assertEqual(
            find_unverified_printed_numbers(
                source_texts=src_texts,
                redrawn_items=good_items,
                img_size=size,
                page_number=1,
            ),
            [],
        )

        bad_items = _build_items_from_ocr_rows(
            [
                {"source_text": "Report No.: 2024B0593", "display_box": [120, 120, 520, 150]},
                {"source_text": "Issue Date: March 28, 2024", "display_box": [120, 1320, 540, 1350]},
            ],
            size,
        )
        spots = find_unverified_printed_numbers(
            source_texts=src_texts,
            redrawn_items=bad_items,
            img_size=size,
            page_number=1,
        )
        self.assertEqual([sp.printed_value for sp in spots], ["28"])

    def test_model_read_page_number_overrides_ocr_noise_in_source_texts(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import _is_page_number_box

        size = (1200, 1600)
        self.assertTrue(_is_page_number_box("共5页第2页", (900.0, 205.0, 1080.0, 232.0), 1600))
        self.assertFalse(_is_page_number_box("55", (900.0, 205.0, 960.0, 232.0), 1600))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im = Image.new("RGB", size, (250, 250, 250))
            red_im = Image.new("RGB", size, (250, 250, 250))
            ImageDraw.Draw(src_im).rectangle([4, 4, 24, 24], fill=(10, 10, 10))
            p_src, p_red, p_out = root / "src_p3.png", root / "red_p3.png", root / "out_p3.png"
            src_im.save(p_src)
            red_im.save(p_red)

            # 本地 OCR 把「共5页第2页」误读成「55页第2页」，把「4 10」粘连成「410」
            src_ocr_rows = [
                {"source_text": "报告编号：2024B0593", "display_box": [120, 120, 480, 150]},
                {"source_text": "55页第2页", "display_box": [900, 205, 1080, 232]},
                {"source_text": "符合要求", "display_box": [120, 500, 320, 528]},
                {"source_text": "型号 410 指标", "display_box": [120, 540, 360, 568]},
            ]
            red_ocr_rows = [
                {"source_text": "Report No.: 2024B0593", "display_box": [120, 120, 480, 150]},
                {"source_text": "Page 2 of 5", "display_box": [900, 195, 1080, 222]},
                {"source_text": "Meets model 4 10 requirements.", "display_box": [120, 505, 520, 545]},
            ]

            def fake_ocr(gray, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                px = gray.getpixel((10, 10))
                rows = src_ocr_rows if (isinstance(px, int) and px < 50) else red_ocr_rows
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
                source_texts=["报告编号：2024B0593", "共5页第2页", "符合要求 型号 4 10 指标"],
                approved_targets=["Report No.: 2024B0593", "Page 2 of 5", "Meets model 4 10 requirements."],
                source_boxes=[
                    {
                        "source_text": "报告编号：2024B0593",
                        "display_box": [120, 120, 480, 150],
                        "origin": "model_read",
                    },
                    {
                        "source_text": "共5页第2页",
                        "display_box": [900, 205, 1080, 232],
                        "origin": "model_read",
                    },
                    {
                        "source_text": "符合要求 型号 4 10 指标",
                        "display_box": [115, 496, 370, 574],
                        "origin": "model_read",
                    },
                ],
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )

            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="en", page_number=3
            )
            self.assertTrue(res.recheck_passed, res.review_spots)
            self.assertEqual(res.review_spots, [])

            # 当 model_read 标了 unsure_numeric 或 ocr_vision_digit_conflict 时，仍保留更高位数的本地 OCR 护栏
            from core.formats.pdf.pdf_image_ocr_patch import extract_ocr_items

            def conflict_ocr(_gray, _progress=None, **_kw):
                return [{"source_text": "Reg 3916482057", "display_box": [120.0, 200.0, 420.0, 232.0]}]

            kept_items = extract_ocr_items(
                src_im,
                conflict_ocr,
                extra_rows=[
                    {
                        "source_text": "Reg 391648205",
                        "display_box": [120.0, 200.0, 420.0, 232.0],
                        "origin": "model_read",
                        "ocr_vision_digit_conflict": True,
                    }
                ],
                extra_page_size=(float(size[0]), float(size[1])),
            )
            self.assertTrue(any("3916482057" in it.text for it in kept_items), kept_items)

    def test_duplicate_sentence_locates_real_repeated_row_instead_of_origin(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import _build_items_from_ocr_rows, _locate_sentence_box

        size = (1200, 1600)
        dup_sent = "Standard XY-2024 Synthetic Polymer Membrane Technical Specification"
        items = _build_items_from_ocr_rows(
            [
                {"source_text": "Basis", "display_box": [100, 320, 220, 350]},
                {"source_text": dup_sent, "display_box": [260, 320, 1020, 350]},
                {"source_text": dup_sent, "display_box": [260, 720, 1020, 750]},
            ],
            size,
        )
        box = _locate_sentence_box(f"重复出现「{dup_sent[:30]}」", items, [])
        self.assertIsNotNone(box)
        assert box is not None
        self.assertEqual(box, (260.0, 720.0, 1020.0, 750.0))

        # 端到端：译图只有一条物理行 + 左侧短标签形成逻辑行时零自重复误报
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im = Image.new("RGB", size, (250, 250, 250))
            red_im = Image.new("RGB", size, (250, 250, 250))
            ImageDraw.Draw(src_im).rectangle([4, 4, 24, 24], fill=(10, 10, 10))
            p_src, p_red, p_out = root / "src_dup.png", root / "red_dup.png", root / "out_dup.png"
            src_im.save(p_src)
            red_im.save(p_red)

            src_rows = [
                {"source_text": "判定依据", "display_box": [100, 320, 220, 350]},
                {"source_text": "XY-2024 合成高分子隔音膜技术规范", "display_box": [260, 320, 920, 350]},
            ]
            # 间隙 100px (> 2.5*30px)，触发 _build_logical_sentence_lines 拼出「Basis —— Standard XY-2024...」
            red_rows = [
                {"source_text": "Basis", "display_box": [100, 320, 160, 350]},
                {"source_text": dup_sent, "display_box": [260, 320, 1020, 350]},
            ]

            def fake_ocr(gray, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                px = gray.getpixel((10, 10))
                rows = src_rows if (isinstance(px, int) and px < 50) else red_rows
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
                source_texts=["判定依据", "XY-2024 合成高分子隔音膜技术规范"],
                approved_targets=["Basis", dup_sent],
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="en", page_number=2
            )
            self.assertTrue(res.recheck_passed, res.review_spots)
            self.assertEqual(res.review_spots, [])

            # 端到端：真正重复绘制的两条物理行必须报出，且定位框落在真实重复行（绝非 (0, 0)）
            dup_red_rows = [
                *red_rows,
                {"source_text": dup_sent, "display_box": [260, 720, 1020, 750]},
            ]

            def fake_ocr_dup(gray, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                px = gray.getpixel((10, 10))
                rows = src_rows if (isinstance(px, int) and px < 50) else dup_red_rows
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

            res_dup = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr_dup, check_ctx=ctx, target_lang="en", page_number=2
            )
            self.assertFalse(res_dup.recheck_passed)
            inv_spots = [sp for sp in res_dup.review_spots if sp.kind == "invented_sentence"]
            self.assertEqual(len(inv_spots), 1, res_dup.review_spots)
            self.assertIsNotNone(inv_spots[0].box_px)
            assert inv_spots[0].box_px is not None
            self.assertGreater(inv_spots[0].box_px[1], 700.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
