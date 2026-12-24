"""事项 341（G2）回归测试：
1. 正常路径复核页必须带上 check_ctx.pre_read_issues（含退回本地 OCR 的水印提醒），不丢项且不触发无效重绘；
2. 比例兜底路径（裁切/缩放加补白）的 OCR 贴回坐标换算考虑补白偏移与缩放，且替换区域过大（如整块表格）时拒绝贴回并留在复核页。

全部使用完全虚构的合成发票数据，不含任何真实用户文件或客户信息。
"""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from core.formats.pdf.pdf_component import require_fitz
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext, verify_redrawn_page
from core.formats.pdf.pdf_image_ocr_patch import (
    OcrItem,
    plan_ocr_replacements,
    replace_mismatched_regions_by_ocr,
)
from core.model_roles import SOURCE_INDEPENDENT
from settings import AppSettings
from tests.test_pdf_image_patch_guard_regressions import (
    _build_synthetic_ar_en_export_invoice,
    _draw_dark_text_boxes,
    _make_synthetic_invoice_image,
)

WATERMARK_FALLBACK_WARNING = "视觉预读未成功已退回本地文字识别，水印遮挡处数字可能不准，请人工核对"


def _make_source_pdf(path: Path, page_count: int = 2) -> Path:
    fitz = require_fitz()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    try:
        for idx in range(1, page_count + 1):
            pg = doc.new_page(width=595, height=842)
            pg.insert_text((60, 80), f"SYNTH_G2_PAGE_{idx}", fontsize=16)
        doc.save(str(path))
    finally:
        doc.close()
    return path


def _make_settings(root: Path) -> AppSettings:
    settings = AppSettings(target_lang="zh")
    settings.pdf.target_lang = "zh"
    settings.pdf.review_enabled = False
    settings.pdf.page_retry_attempts = 1
    settings.pdf.image_review_pages = True
    settings.output.use_custom_output_dir = True
    settings.output.custom_output_dir = str(root / "out")
    settings.image_model_role.source_role = SOURCE_INDEPENDENT
    settings.image_model_role.cloud_provider = "custom_openai"
    settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
    settings.image_model_role.cloud_base_url = "https://images.example/v1"
    return settings


def _draw_page_png(size: tuple[int, int], bg: tuple[int, int, int]) -> bytes:
    width, height = size
    im = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(im)
    mx, my = int(width * 0.06), int(height * 0.05)
    draw.rectangle([mx, my, width - mx, height - my], outline=(24, 24, 24), width=4)
    for row in range(18):
        y = my * 2 + row * int(height * 0.04)
        draw.rectangle([mx * 2, y, width - mx * 2, y + 8], fill=(32, 32, 32))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class _SequenceImageClient:
    def __init__(self, images: list[bytes]) -> None:
        self._images = list(images)
        self.calls: list[dict] = []

    def generate_page(self, **kwargs) -> bytes:
        idx = len(self.calls)
        self.calls.append(kwargs)
        return self._images[min(idx, len(self._images) - 1)]


class NormalPathPreReadIssuesReviewTests(unittest.TestCase):
    """缺陷 1：正常路径复核页必须带上 check_ctx.pre_read_issues。"""

    def test_replace_mismatched_regions_includes_pre_read_issues_with_and_without_other_errors(self) -> None:
        src_rows, red_rows, size = _build_synthetic_ar_en_export_invoice()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
            _draw_dark_text_boxes(src_im, src_rows)
            red_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
            _draw_dark_text_boxes(red_im, red_rows)
            p_src, p_red, p_out = root / "src.png", root / "red.png", root / "out.png"
            src_im.save(p_src)
            red_im.save(p_red)

            # 子场景 1：正常路径本身已有数字/缺列等其他复核项，仍必须同步带上水印预读提醒
            call_n = {"i": 0}

            def fake_ocr_with_errors(gray, _progress=None, **_kw):
                call_n["i"] += 1
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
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
                approved_targets=[r["source_text"] for r in red_rows],
                pre_read_issues=[WATERMARK_FALLBACK_WARNING],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr_with_errors, check_ctx=ctx, page_number=2
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            self.assertIsNotNone(res.page_review)
            assert res.page_review is not None
            pre_spots = [sp for sp in res.review_spots if sp.kind == "pre_read_issue"]
            self.assertEqual(len(pre_spots), 1, res.review_spots)
            self.assertEqual(pre_spots[0].source_value, WATERMARK_FALLBACK_WARNING)
            self.assertTrue(
                any(
                    it.get("src_text") == WATERMARK_FALLBACK_WARNING and it.get("severity") == "error"
                    for it in res.page_review["issues"]
                ),
                res.page_review["issues"],
            )

            # 子场景 2：全部数字/单位/结构均正确，仅有 pre_read_issues -> 复核页仍须包含该提醒，且不产生重绘反馈
            clean_rows = [
                {"source_text": "Invoice No: 88421009312", "display_box": [120, 200, 520, 232]},
                {"source_text": "Weight: 48520 KG", "display_box": [120, 320, 420, 352]},
            ]
            clean_dst_rows = [
                {"source_text": "发票编号：88421009312", "display_box": [120, 200, 520, 232]},
                {"source_text": "重量：48520 KG", "display_box": [120, 320, 420, 352]},
            ]
            c_src_im = _make_synthetic_invoice_image((1000, 1400), with_diagonal_watermark=False)
            c_red_im = _make_synthetic_invoice_image((1000, 1400), with_diagonal_watermark=False)
            p_csrc, p_cred, p_cout = root / "csrc.png", root / "cred.png", root / "cout.png"
            c_src_im.save(p_csrc)
            c_red_im.save(p_cred)
            call_c = {"i": 0}

            def fake_ocr_clean(gray, _progress=None, **_kw):
                call_c["i"] += 1
                sx, sy = gray.size[0] / 1000.0, gray.size[1] / 1400.0
                rows = clean_rows if call_c["i"] == 1 else clean_dst_rows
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

            ctx_clean = PageTextCheckContext(
                source_texts=[r["source_text"] for r in clean_rows],
                approved_targets=[r["source_text"] for r in clean_dst_rows],
                pre_read_issues=[WATERMARK_FALLBACK_WARNING],
                source_boxes=clean_rows,
                source_box_page_size=(1000.0, 1400.0),
                has_ocr_source=True,
            )
            res_clean = replace_mismatched_regions_by_ocr(
                p_csrc, p_cred, p_cout, ocr_reader=fake_ocr_clean, check_ctx=ctx_clean, page_number=2
            )
            self.assertTrue(res_clean.applied)
            self.assertFalse(res_clean.recheck_passed)
            self.assertEqual(res_clean.retry_feedback, "")
            self.assertIsNotNone(res_clean.page_review)
            assert res_clean.page_review is not None
            self.assertEqual(len(res_clean.page_review["issues"]), 1)
            self.assertEqual(res_clean.page_review["issues"][0]["src_text"], WATERMARK_FALLBACK_WARNING)
            self.assertIsNone(res_clean.page_review["issues"][0]["dst_bbox"])


class RatioFallbackCoordinateAndOversizedPatchTests(unittest.TestCase):
    """缺陷 2：比例兜底路径坐标换算（补白偏移+缩放/裁切）与超大区域（整块表格）拒绝贴回并留复核页。"""

    def test_ratio_fallback_does_not_paste_source_table_onto_shifted_header_and_queues_review(self) -> None:
        # 复现 r2_p3 错贴：源图 1400×1800 在 y=620..920 有完整英文/阿文表格（绘制明显蓝色表格像素作为标记）；
        # 比例兜底图取上部 1400×1400 裁切后居中补上下白边（y=200..1600，偏移 +200px），
        # 上半页抬头/收件人下移到 y=420..880，且覆盖其上的淡灰中文水印形成一个超大框 [200, 600, 1120, 920]。
        size = (1400, 1800)
        src_rows, _, _ = _build_synthetic_ar_en_export_invoice()
        src_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
        src_draw = ImageDraw.Draw(src_im)
        # 在源图表格区域 y=620..920 画真实表格密度的细蓝色网格线与文字条（模拟源图英文/阿文表格像素）
        src_draw.rectangle([210, 620, 1110, 910], outline=(35, 90, 210), width=2)
        for y in (660, 770, 845):
            src_draw.line([(210, y), (1110, y)], fill=(35, 90, 210), width=2)
        for x in (360, 540, 730, 920):
            src_draw.line([(x, 620), (x, 910)], fill=(35, 90, 210), width=2)
        for y in (635, 700, 735, 800, 872):
            src_draw.rectangle([230, y, 480, y + 4], fill=(35, 90, 210))
            src_draw.rectangle([750, y, 1020, y + 4], fill=(35, 90, 210))
        _draw_dark_text_boxes(src_im, src_rows)

        # 构造比例兜底译图：上下 y=0..200 和 y=1600..1800 纯白补白，中间 y=200..1600 为平移 +200 的浅灰底译页
        red_im = Image.new("RGB", size, (255, 255, 255))
        red_draw = ImageDraw.Draw(red_im)
        red_draw.rectangle([0, 200, 1400, 1600], fill=(248, 248, 248))
        # 在上半页收件人区（y=600..920，恰好和源图表格原始像素坐标重合！）绘制浅灰水印笔迹 + 真实细黑中文正文
        red_draw.text((340, 720), "SHUIYIN", fill=(180, 180, 180), font=ImageFont.load_default(72))
        red_draw.rectangle([260, 650, 480, 660], fill=(20, 20, 20))
        red_draw.rectangle([260, 760, 520, 770], fill=(20, 20, 20))

        shifted_red_rows = [
            {"source_text": "出口发票", "display_box": [580, 320, 760, 354]},
            {"source_text": "发票编号：88421009312", "display_box": [860, 420, 1180, 448]},
            {"source_text": "商业登记号：58529", "display_box": [860, 470, 1120, 498]},
            # 上半页收件人区正中出现一块超大淡灰中文水印框（跨越整块表格大小的宽高）
            {"source_text": "海湾商会水印", "display_box": [200, 600, 1120, 920]},
            {"source_text": "重量", "display_box": [755, 820, 840, 846]},
            {"source_text": "48520", "display_box": [765, 882, 835, 906]},
            {"source_text": "KG", "display_box": [782, 912, 816, 932]},
            {"source_text": "2,460.640 USD", "display_box": [1005, 882, 1135, 906]},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_src, p_red, p_out = root / "src.png", root / "red.png", root / "out.png"
            src_im.save(p_src)
            red_im.save(p_red)

            call_n = {"i": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_n["i"] += 1
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                rows = src_rows if call_n["i"] == 1 else shifted_red_rows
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
                approved_targets=["出口发票", "发票编号：88421009312", "商业登记号：58529"],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src,
                p_red,
                p_out,
                ocr_reader=fake_ocr,
                check_ctx=ctx,
                target_lang="zh",
                page_number=2,
                dst_content_rect=(0.0, 200.0, 1400.0, 1600.0),
            )
            # 1. 绝不允许把超大水印/整块表格贴回
            self.assertEqual(res.watermark_replaced_count, 0, res.replaced_details)
            with Image.open(p_out) as out_im:
                crop_rgb = out_im.crop((200, 600, 1120, 920)).convert("RGB")
                raw = crop_rgb.tobytes()
                blue_pixels = sum(
                    1
                    for i in range(0, len(raw), 3)
                    if raw[i + 2] > raw[i] + 60 and raw[i + 2] > 150
                )
                self.assertEqual(blue_pixels, 0, "源图表格区域的蓝色特征像素绝不能被错贴到译图上半页")
            # 2. 被拒绝的超大区域必须留在复核页中供人工核对
            self.assertIsNotNone(res.page_review)
            self.assertTrue(
                any(
                    "替换区域过大" in sp.reason or sp.kind == "oversized_patch"
                    for sp in res.review_spots
                ),
                res.review_spots,
            )

    def test_ratio_fallback_coord_mapping_accounts_for_padding_offset_and_scale(self) -> None:
        # 源图 1000×1400：顶部 y=260..310 为干净淡灰水印，中部 y=460..540 为深色正文表格；
        # 比例兜底图取上部 1000×1000 居中贴到 y=200..1200（偏移 +200px），
        # 锚点 88421009312（y=120->320）与 48520（y=700->900）均平移 +200px，
        # 译图上的小水印位于 y=460..510（按原始坐标会错撞源图表格 y=460..540，按修正坐标应准确映回源图 y=260..310）。
        size = (1000, 1400)
        src_im = Image.new("RGB", size, (250, 250, 250))
        sd = ImageDraw.Draw(src_im)
        sd.rectangle([200, 260, 360, 310], fill=(185, 185, 185))  # 源图淡灰水印（y=260..310）
        sd.rectangle([150, 460, 850, 540], fill=(20, 20, 20))  # 源图深黑表格正文（y=460..540）

        red_im = Image.new("RGB", size, (255, 255, 255))
        rd = ImageDraw.Draw(red_im)
        rd.rectangle([0, 200, 1000, 1200], fill=(250, 250, 250))
        rd.rectangle([200, 460, 360, 510], fill=(185, 185, 185))  # 译图小水印（经 +200 偏移）

        src_items = [
            OcrItem("Invoice No: 88421009312", (100.0, 120.0, 460.0, 150.0), numbers=("88421009312",), label_key="invoice_no"),
            OcrItem("Table Row 99812", (150.0, 470.0, 620.0, 520.0), numbers=("99812",)),
            OcrItem("Weight: 48520 KG", (500.0, 700.0, 780.0, 730.0), numbers=("48520",), unit_kind="kg", label_key="weight"),
        ]
        red_items = [
            OcrItem("发票号：88421009312", (100.0, 320.0, 460.0, 350.0), numbers=("88421009312",), label_key="invoice_no"),
            OcrItem("印章", (200.0, 460.0, 360.0, 510.0), is_watermark=True),
            OcrItem("重量：48520 KG", (500.0, 900.0, 780.0, 930.0), numbers=("48520",), unit_kind="kg", label_key="weight"),
        ]
        verdict = verify_redrawn_page(
            source_texts=["Invoice No: 88421009312", "Weight: 48520 KG"],
            approved_targets=["发票号：88421009312", "重量：48520 KG"],
            output_texts=["发票号：88421009312", "重量：48520 KG"],
            has_ocr_source=True,
        )
        ops, _unfixed = plan_ocr_replacements(
            src_items,
            red_items,
            source_image=src_im,
            redrawn_image=red_im,
            verdict=verdict,
            dst_content_rect=(0.0, 200.0, 1000.0, 1200.0),
        )
        wm_ops = [op for op in ops if op.kind == "watermark"]
        self.assertEqual(len(wm_ops), 1, ops)
        # 源框必须准确映回 y=260..310（绝不落在 y=460..540 的源图表格上！）
        self.assertAlmostEqual(wm_ops[0].src_box[1], 260.0, delta=10.0)
        self.assertAlmostEqual(wm_ops[0].src_box[3], 310.0, delta=10.0)

        # 子场景 2（缩放+补白，非裁切）：整页 1000×1400 等比压进 1000×1000 后贴在 y=200..1200（sy=1000/1400, oy=200），
        # 源图 y=260..310 经缩放补白后落在译图 y=386..421，应准确映回 y=260..310
        red_im_s = Image.new("RGB", size, (255, 255, 255))
        rds = ImageDraw.Draw(red_im_s)
        rds.rectangle([0, 200, 1000, 1200], fill=(250, 250, 250))
        rds.rectangle([200, 386, 360, 421], fill=(185, 185, 185))
        sy_s = 1000.0 / 1400.0
        red_items_s = [
            OcrItem("发票号：88421009312", (100.0, 200.0 + 120.0 * sy_s, 460.0, 200.0 + 150.0 * sy_s), numbers=("88421009312",), label_key="invoice_no"),
            OcrItem("印章", (200.0, 386.0, 360.0, 421.0), is_watermark=True),
            OcrItem("重量：48520 KG", (500.0, 200.0 + 700.0 * sy_s, 780.0, 200.0 + 730.0 * sy_s), numbers=("48520",), unit_kind="kg", label_key="weight"),
        ]
        ops_s, _ = plan_ocr_replacements(
            src_items,
            red_items_s,
            source_image=src_im,
            redrawn_image=red_im_s,
            verdict=verdict,
            dst_content_rect=(0.0, 200.0, 1000.0, 1200.0),
        )
        wm_ops_s = [op for op in ops_s if op.kind == "watermark"]
        self.assertEqual(len(wm_ops_s), 1, ops_s)
        self.assertAlmostEqual(wm_ops_s[0].src_box[1], 260.0, delta=10.0)
        self.assertAlmostEqual(wm_ops_s[0].src_box[3], 310.0, delta=10.0)

    def test_oversized_non_watermark_block_rejected_while_narrow_vertical_strip_allowed(self) -> None:
        size = (1400, 1800)
        src_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)
        red_im = _make_synthetic_invoice_image(size, with_diagonal_watermark=False)

        # 1. 吞并整块多列表格的超大数字框（约 900×360，面积 12.8%）必须拒绝贴回并转入 unfixed
        src_items = [
            OcrItem("Table Block 48520", (180.0, 620.0, 1080.0, 980.0), numbers=("48520",), label_key="weight"),
            # 右侧窄竖排认证条带（宽 46px 仅 3.3% 页宽，高 720px，面积 1.3%）应允许贴回
            OcrItem(
                "735/92/06 845 690384157",
                (1240.0, 260.0, 1286.0, 980.0),
                rotation=90,
                numbers=("735/92/06", "845", "690384157"),
            ),
        ]
        red_items = [
            OcrItem("表格块 58520", (180.0, 620.0, 1080.0, 980.0), numbers=("58520",), label_key="weight"),
            OcrItem(
                "735/92/06 845 690384153",
                (1240.0, 260.0, 1286.0, 980.0),
                rotation=90,
                numbers=("735/92/06", "845", "690384153"),
            ),
        ]
        verdict = verify_redrawn_page(
            source_texts=["Table Block 48520", "735/92/06 845 690384157"],
            approved_targets=[],
            output_texts=["表格块 58520", "735/92/06 845 690384153"],
            has_ocr_source=True,
        )
        ops, unfixed = plan_ocr_replacements(
            src_items, red_items, source_image=src_im, redrawn_image=red_im, verdict=verdict
        )
        # 窄竖排条带允许贴回
        self.assertTrue(any(op.label == "vertical_strip" for op in ops), ops)
        # 超大整块表格绝不允许贴回，必须进入 unfixed 留待复核页
        self.assertFalse(any(op.source_value == "48520" for op in ops), ops)
        self.assertTrue(
            any("48520" in sp.source_value or "58520" in sp.printed_value for sp in unfixed),
            unfixed,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
