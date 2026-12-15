"""双图 OCR 定位替换与原位「待复核」标注的单元测试（core/pdf_image_ocr_patch.py）。

覆盖 maple 定稿的全部要求：
1. 按内容与同标签跨版面配对（差 1–2 位如 22735↔22738、7027185045↔702718504，单位错换 22.735 طن↔22.735 公斤，
   同标签字段值如 发票编号：2616100006↔26161008573），哪怕译图版面大幅偏移也能精准定位；
2. 缺失值（如 7027185045）：在译图找到同标签并按周围字高贴到右侧或下方；找不到标签时不自动回退整页，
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

from core.pdf_image_number_guard import (
    PDF_QC_NUMBER_MISMATCH,
    PageTextCheckContext,
)
from core.pdf_image_ocr_patch import (
    PatchOp,
    number_pair_distance,
    paste_crop_soft_edge,
    replace_mismatched_regions_by_ocr,
)
from core.pdf_image_translation import PdfImageTranslationRunner
from core.pdf_models import (
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PdfFileRecord,
    PdfPageRecord,
    PdfTaskSummary,
)
from core.pdf_task_report import _summary_issues, _summary_to_report, record_review_reasons
from core.pdf_vector.runner import InplaceHooks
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


class OcrPatchPairingAndPlacementTests(unittest.TestCase):
    def test_number_pair_distance_matches_near_digits_and_rejects_unrelated(self) -> None:
        self.assertEqual(number_pair_distance("22735", "22738"), 1)
        self.assertEqual(number_pair_distance("7027185045", "702718504"), 1)
        self.assertEqual(number_pair_distance("260148503", "260148505"), 1)
        self.assertEqual(number_pair_distance("26161008573", "26161000573"), 1)
        self.assertIsNone(number_pair_distance("22735", "22735"))
        self.assertIsNone(number_pair_distance("22735", "22.733"))
        self.assertEqual(number_pair_distance("22.735", "22.733"), 1)
        self.assertIsNone(number_pair_distance("12", "13"))
        self.assertIsNone(number_pair_distance("22735", "99999"))

    def test_content_and_label_pairing_works_across_shifted_layout_and_recheck_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 源图：22735 KG 在左侧，7027185045 在顶部，Invoice No: 26161008573 在右上，22.735 ton 在中部
            src_im, src_boxes = _draw_text_page(
                (1200, 1600),
                [
                    ("Weight: 22735 KG", 80, 300, (25, 25, 25), 30),
                    ("ID: 7027185045", 80, 420, (25, 25, 25), 30),
                    ("Invoice No: 26161008573", 680, 180, (25, 25, 25), 30),
                    ("Qty: 22.735 ton", 80, 560, (25, 25, 25), 30),
                ],
            )
            # 译图故意大幅移位（偏移 250-400 px！）且四个值都出错：22738、702718504、2616100006、22.735 公斤
            red_im, red_boxes = _draw_text_page(
                (1200, 1600),
                [
                    ("Weight: 22738 KG", 460, 620, (25, 25, 25), 30),
                    ("ID: 702718504", 500, 820, (25, 25, 25), 30),
                    ("Invoice No: 2616100006", 120, 980, (25, 25, 25), 30),
                    ("Qty: 22.735 kg", 420, 1140, (25, 25, 25), 30),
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
                    ("Weight: 22735 KG", red_boxes["Weight: 22738 KG"]),
                    ("ID: 7027185045", red_boxes["ID: 702718504"]),
                    ("Invoice No: 26161008573", red_boxes["Invoice No: 2616100006"]),
                    ("Qty: 22.735 ton", red_boxes["Qty: 22.735 kg"]),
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
                    ("7027185045", 290, 200, (20, 80, 180), 28),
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
                # 验证蓝色的 7027185045 确实被贴到了标签正下方区域
                lbl_b = red_boxes["Customer No:"]
                return [
                    {"source_text": "Customer No:", "display_box": [lbl_b[0] * sx, lbl_b[1] * sy, lbl_b[2] * sx, lbl_b[3] * sy]},
                    {"source_text": "7027185045", "display_box": [lbl_b[0] * sx, (lbl_b[3] + 10) * sy, (lbl_b[0] + 180) * sx, (lbl_b[3] + 40) * sy]},
                ]

            ctx = PageTextCheckContext(
                source_texts=["Customer No: 7027185045"],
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
                src_path, red_nolbl_path, out_nolbl_path, ocr_reader=fake_ocr_nolbl, check_ctx=ctx
            )
            self.assertTrue(res2.applied)
            self.assertFalse(res2.recheck_passed)
            self.assertEqual(len(res2.review_spots), 1)
            self.assertEqual(res2.review_spots[0].source_value, "7027185045")
            self.assertEqual(res2.review_spots[0].printed_value, "（缺失）")
            self.assertIsNotNone(res2.review_spots[0].box_px)
            with Image.open(out_nolbl_path) as out_im2:
                b = res2.review_spots[0].box_px
                assert b is not None
                self.assertGreater(
                    _count_red_pixels(out_im2, (int(b[0]) - 20, int(b[1]) - 40, int(b[2]) + 40, int(b[3]) + 40)),
                    30,
                )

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
            # 源图里只有商业登记号 32738（假设 22735 KG 被水印遮挡未读出）；译图里有 32738 和错数 22738 KG
            src_im, src_boxes = _draw_text_page((1000, 1000), [("Reg: 32738", 100, 120, (25, 25, 25), 30)])
            red_im, red_boxes = _draw_text_page(
                (1000, 1000),
                [
                    ("Reg: 32738", 100, 120, (25, 25, 25), 30),
                    ("22738 KG", 480, 520, (25, 25, 25), 30),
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
                source_texts=["Reg: 32738"], approved_targets=["Reg: 32738"], has_ocr_source=True
            )
            res = replace_mismatched_regions_by_ocr(
                src_path, red_path, out_path, ocr_reader=fake_ocr, check_ctx=ctx
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            # 32738 未缺失，绝不拿去覆盖 22738 KG；22738 保持原地并被标为 待复核
            self.assertEqual(res.replaced_count, 0)
            self.assertTrue(any(sp.printed_value == "22738" for sp in res.review_spots))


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
            src_im, src_boxes = _draw_text_page((1000, 1000), [("Weight: 22735 KG", 100, 200, (25, 25, 25), 30)])
            red_im, red_boxes = _draw_text_page((1000, 1000), [("Weight: 22738 KG", 350, 450, (25, 25, 25), 30)])
            calls = {"n": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                calls["n"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                if calls["n"] == 1:
                    b = src_boxes["Weight: 22735 KG"]
                    return [{"source_text": "Weight: 22735 KG", "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}]
                b = red_boxes["Weight: 22738 KG"]
                txt = "Weight: 22738 KG" if calls["n"] == 2 else "Weight: 22735 KG"
                return [{"source_text": txt, "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}]

            ctx = PageTextCheckContext(
                source_texts=["Weight: 22735 KG"], approved_targets=["Weight: 22735 KG"], has_ocr_source=True
            )
            runner, record, page, prepared = self._make_runner_and_page(
                root, src_im=src_im, red_im=red_im, ocr_reader=fake_ocr, flags=[PDF_QC_NUMBER_MISMATCH], check_ctx=ctx
            )

            with patch("core.pdf_vector.translate_page_inplace", side_effect=AssertionError("must not call whole-page fallback")):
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

    def test_recheck_fail_draws_marker_writes_report_entry_and_never_calls_whole_page_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im, src_boxes = _draw_text_page((1000, 1000), [("Weight: 22735 KG", 100, 200, (25, 25, 25), 30)])
            red_im, red_boxes = _draw_text_page((1000, 1000), [("Weight: 22738 KG", 350, 450, (25, 25, 25), 30)])
            calls = {"n": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                calls["n"] += 1
                sx = gray.size[0] / 1000.0
                sy = gray.size[1] / 1000.0
                if calls["n"] == 1:
                    b = src_boxes["Weight: 22735 KG"]
                    return [{"source_text": "Weight: 22735 KG", "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}]
                # 第 2 次和第 3 次（替换后二次复检）仍读出 22738，模拟替换后仍不一致
                b = red_boxes["Weight: 22738 KG"]
                return [{"source_text": "Weight: 22738 KG", "display_box": [b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy]}]

            ctx = PageTextCheckContext(
                source_texts=["Weight: 22735 KG"], approved_targets=["Weight: 22735 KG"], has_ocr_source=True
            )
            runner, record, page, prepared = self._make_runner_and_page(
                root, src_im=src_im, red_im=red_im, ocr_reader=fake_ocr, flags=[PDF_QC_NUMBER_MISMATCH], check_ctx=ctx
            )

            with patch("core.pdf_vector.translate_page_inplace", side_effect=AssertionError("must not call whole-page fallback")):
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
                    item.get("source_value") == "22735" or item.get("printed_value") == "22738"
                    for item in page.ocr_patch_review_items
                )
            )
            b = red_boxes["Weight: 22738 KG"]
            with Image.open(page.translated_image_path) as marked_im:
                self.assertGreater(
                    _count_red_pixels(marked_im, (b[0] - 25, b[1] - 45, b[2] + 35, b[3] + 35)),
                    30,
                    "visible 待复核 marker must be drawn right at the mismatched box",
                )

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
            self.assertIn("22735", report_md)
            self.assertIn("22738", report_md)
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
            with patch("core.pdf_vector.translate_page_inplace", side_effect=AssertionError("must not call fallback")):
                runner._repair_image_number_mismatch_pages([prepared])
                runner._refresh_file_record_counts(record)

            self.assertEqual(ocr_calls["n"], 0)
            self.assertEqual(page.quality_flags, [])
            self.assertEqual(page.ocr_patch_review_items, [])
            self.assertEqual(record_review_reasons(record), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
