"""PDF 图像翻译「自动修正页面比例」兜底路径的回归测试。

验证：
1. 比例不符的输出算作一次重绘失败尝试，先用尽重绘上限（MAX_IMAGE_REDRAW_ATTEMPTS=3）再走兜底；
2. 兜底修正比例后必须跑完数字校验、OCR 贴回与复检，检出缺列/缺行/漏数；
3. 预读阶段与之前收集的需复核项（如水印遮挡/识别存疑数字）不得丢失；
4. 兜底本身必记一条复核项，确保输出 PDF 附复核页（关闭复核页时进入开头说明页）；
5. 正常路径输出与原图逐字节一致、不附复核页。
"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

from core.api_scheduler import WeightedApiScheduler
from core.formats.pdf.pdf_component import require_fitz
from core.formats.pdf.pdf_image_generation import (
    EMERGENCY_RATIO_REVIEW_TEXT,
    PDF_QC_EMERGENCY_RATIO_NORMALIZED,
)
from core.formats.pdf.pdf_image_number_guard import (
    PDF_QC_NUMBER_MISMATCH,
    PageTextCheckContext,
)
from core.formats.pdf.pdf_image_ocr_patch import MAX_IMAGE_REDRAW_ATTEMPTS
from core.formats.pdf.pdf_image_translation import (
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
    max_page_generation_attempts,
    normalize_image_to_source_ratio,
)
from core.formats.pdf.pdf_review_notice import NOTICE_TITLE
from core.formats.pdf.pdf_vector import InplaceHooks
from core.model_roles import ROLE_IMAGE, SOURCE_INDEPENDENT, resolve_effective_model_config
from settings import AppSettings
from tests._pdf_text_norm import normalise_pdf_text


def _draw_page_png(size: tuple[int, int], bg: tuple[int, int, int]) -> bytes:
    """生成带边框与深色横条的合成页图（通过非空白质检，且可用背景色区分源图与译图）。"""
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


def _make_source_pdf(path: Path, page_count: int = 2) -> Path:
    fitz = require_fitz()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    try:
        for idx in range(1, page_count + 1):
            pg = doc.new_page(width=595, height=842)
            pg.insert_text((60, 80), f"SYNTH_SRC_PAGE_{idx}", fontsize=16)
        doc.save(str(path))
    finally:
        doc.close()
    return path


def _make_settings(root: Path, *, page_retry_attempts: int = 1, image_review_pages: bool = True) -> AppSettings:
    settings = AppSettings(target_lang="zh")
    settings.pdf.target_lang = "zh"
    settings.pdf.review_enabled = False
    settings.pdf.page_retry_attempts = page_retry_attempts
    settings.pdf.image_review_pages = image_review_pages
    settings.output.use_custom_output_dir = True
    settings.output.custom_output_dir = str(root / "out")
    settings.image_model_role.source_role = SOURCE_INDEPENDENT
    settings.image_model_role.cloud_provider = "custom_openai"
    settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
    settings.image_model_role.cloud_base_url = "https://images.example/v1"
    return settings


class _SequenceImageClient:
    def __init__(self, images: list[bytes]) -> None:
        self._images = list(images)
        self.calls: list[dict] = []

    def generate_page(self, **kwargs) -> bytes:
        idx = len(self.calls)
        self.calls.append(kwargs)
        return self._images[min(idx, len(self._images) - 1)]


class PdfEmergencyAspectFallbackTests(unittest.TestCase):
    def test_normalize_image_to_source_ratio_upscales_square_to_fill_edge_without_four_sided_margins(self) -> None:
        fill_color = (40, 80, 120)
        sq_im = Image.new("RGB", (1024, 1024), fill_color)
        sq_buf = io.BytesIO()
        sq_im.save(sq_buf, format="PNG")
        square_bytes = sq_buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. 竖版 A4（2481×3508）：1024×1024 应等比放大到 2481×2481，左右贴满无白边、仅上下补白
            portrait_out = root / "a4_portrait.png"
            w, h = normalize_image_to_source_ratio(
                square_bytes,
                source_width=2481,
                source_height=3508,
                output_path=portrait_out,
            )
            self.assertEqual((w, h), (2481, 3508))
            with Image.open(portrait_out) as im:
                self.assertEqual(im.size, (2481, 3508))
                mid_y = h // 2
                mid_x = w // 2
                # 左右边贴满内容，无白边
                self.assertEqual(im.getpixel((0, mid_y)), fill_color)
                self.assertEqual(im.getpixel((w - 1, mid_y)), fill_color)
                # 仅上下补白，且非白内容高度恰好为 2481（居中）
                self.assertEqual(im.getpixel((mid_x, 0)), (255, 255, 255))
                self.assertEqual(im.getpixel((mid_x, h - 1)), (255, 255, 255))
                pad_y = (h - w) // 2
                self.assertEqual(im.getpixel((mid_x, pad_y - 1)), (255, 255, 255))
                self.assertEqual(im.getpixel((mid_x, pad_y)), fill_color)
                self.assertEqual(im.getpixel((mid_x, pad_y + w - 1)), fill_color)
                self.assertEqual(im.getpixel((mid_x, pad_y + w)), (255, 255, 255))

            # 2. 横版 A4（3508×2481）：1024×1024 应等比放大到 2481×2481，上下贴满无白边、仅左右补白
            landscape_out = root / "a4_landscape.png"
            lw, lh = normalize_image_to_source_ratio(
                square_bytes,
                source_width=3508,
                source_height=2481,
                output_path=landscape_out,
            )
            self.assertEqual((lw, lh), (3508, 2481))
            with Image.open(landscape_out) as im:
                mid_y = lh // 2
                mid_x = lw // 2
                self.assertEqual(im.getpixel((mid_x, 0)), fill_color)
                self.assertEqual(im.getpixel((mid_x, lh - 1)), fill_color)
                self.assertEqual(im.getpixel((0, mid_y)), (255, 255, 255))
                self.assertEqual(im.getpixel((lw - 1, mid_y)), (255, 255, 255))
                pad_x = (lw - lh) // 2
                self.assertEqual(im.getpixel((pad_x - 1, mid_y)), (255, 255, 255))
                self.assertEqual(im.getpixel((pad_x, mid_y)), fill_color)
                self.assertEqual(im.getpixel((pad_x + lh - 1, mid_y)), fill_color)
                self.assertEqual(im.getpixel((pad_x + lh, mid_y)), (255, 255, 255))

            # 3. 更大的正方形输入（2000×2000 → 1000×1400）：等比缩小到 1000×1000，同样左右贴满、仅上下补白
            big_sq = Image.new("RGB", (2000, 2000), fill_color)
            big_buf = io.BytesIO()
            big_sq.save(big_buf, format="PNG")
            down_out = root / "downscaled.png"
            dw, dh = normalize_image_to_source_ratio(
                big_buf.getvalue(),
                source_width=1000,
                source_height=1400,
                output_path=down_out,
            )
            self.assertEqual((dw, dh), (1000, 1400))
            with Image.open(down_out) as im:
                self.assertEqual(im.getpixel((0, 700)), fill_color)
                self.assertEqual(im.getpixel((999, 700)), fill_color)
                self.assertEqual(im.getpixel((500, 0)), (255, 255, 255))
                self.assertEqual(im.getpixel((500, 1399)), (255, 255, 255))

    def test_square_outputs_exhaust_redraw_cap_then_run_ocr_patch_keep_preread_and_attach_review_page(self) -> None:
        size = (1000, 1400)
        square_size = (800, 800)
        src_bg = (250, 250, 250)
        dst_bg = (232, 238, 244)
        src_png = _draw_page_png(size, src_bg)
        # 在源图编号值区域放置一个深色像素标记，贴回后可在译图对应位置检测到真实贴片像素。
        with Image.open(io.BytesIO(src_png)) as _src_im:
            _draw = ImageDraw.Draw(_src_im)
            _draw.rectangle([280, 244, 476, 271], fill=(20, 20, 20))
            _buf = io.BytesIO()
            _src_im.save(_buf, format="PNG")
            src_png = _buf.getvalue()
        square_png = _draw_page_png(square_size, dst_bg)
        # 译图编号区域清空为纯浅色背景，避免误命中深色条纹；800×800 等比放大到 1000×1000 后居中贴进 1000×1400
        # （y 偏移 +200，缩放 1.25×），所以画布 y=340..375 对应 800×800 里的 y=112..140。
        with Image.open(io.BytesIO(square_png)) as _sq_im:
            _draw = ImageDraw.Draw(_sq_im)
            _draw.rectangle([70, 108, 400, 146], fill=dst_bg)
            _buf = io.BytesIO()
            _sq_im.save(_buf, format="PNG")
            square_png = _buf.getvalue()

        src_rows = [
            {"source_text": "Order No: 8104296357", "display_box": [100.0, 240.0, 480.0, 275.0]},
            {"source_text": "Gross Weight: 14820 KG", "display_box": [560.0, 460.0, 880.0, 495.0]},
            {"source_text": "Total Amount: 67300", "display_box": [100.0, 960.0, 480.0, 995.0]},
            {"source_text": "Footer Ref: 504912", "display_box": [100.0, 1260.0, 460.0, 1295.0]},
        ]
        # 正方形图经等比放大并居中补上下白边后：编号少一位（810429635），且缺失重量列、汇总行与页脚。
        dst_unpatched_rows = [
            {"source_text": "订单编号：810429635", "display_box": [100.0, 340.0, 460.0, 375.0]},
        ]
        dst_patched_rows = [
            {"source_text": "订单编号：8104296357", "display_box": [100.0, 340.0, 460.0, 375.0]},
        ]
        preread_issue = "有 2 处水印遮挡或识别存疑的数字"

        for page_retry_attempts in (1, 0):
            with self.subTest(page_retry_attempts=page_retry_attempts), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src_pdf = _make_source_pdf(root / "sample.pdf", page_count=2)
                src_p1 = root / "src_p1.png"
                src_p2 = root / "src_p2.png"
                src_p1.write_bytes(src_png)
                src_p2.write_bytes(src_png)

                ocr_calls: list[str] = []

                def fake_ocr(gray, _progress=None, **_kw):
                    sx = gray.size[0] / float(size[0])
                    sy = gray.size[1] / float(size[1])
                    # 源图四周背景灰度为 250；补白边后的译图在正中央 y=700 处背景灰度约为 237，顶部白边为 255。
                    top_luma = gray.getpixel((5, 5))
                    if top_luma < 253:
                        ocr_calls.append("src")
                        rows = src_rows
                    else:
                        # 检查编号值框内部是否出现源图贴回的深色墨迹（贴回前为纯浅色背景 dst_bg）。
                        patch_crop = gray.crop((int(260 * sx), int(342 * sy), int(460 * sx), int(373 * sy)))
                        if int(patch_crop.getextrema()[0]) < 140:
                            ocr_calls.append("dst_patched")
                            rows = dst_patched_rows
                        else:
                            ocr_calls.append("dst_raw")
                            rows = dst_unpatched_rows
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

                settings = _make_settings(root, page_retry_attempts=page_retry_attempts, image_review_pages=True)
                client = _SequenceImageClient([square_png, square_png, square_png])
                hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
                runner = PdfImageTranslationRunner(
                    [],
                    settings,
                    source_root=root,
                    image_client=client,
                    task_logger_enabled=False,
                    page_text_hooks=hooks,
                )

                ctx = PageTextCheckContext(
                    source_texts=[r["source_text"] for r in src_rows],
                    approved_targets=["发票", "订单编号：8104296357", "毛重：14820 KG", "合计：67300", "页脚编号：504912"],
                    pre_read_issues=[preread_issue],
                    source_boxes=src_rows,
                    source_box_page_size=(float(size[0]), float(size[1])),
                    has_ocr_source=True,
                )
                key = (str(src_pdf), 2)
                runner._page_text_cache[key] = [("Order No: 8104296357", "订单编号：8104296357")]
                runner._page_text_contexts[key] = ctx

                p1_out = root / "translated" / "page_001.png"
                p1_out.parent.mkdir(parents=True, exist_ok=True)
                p1_out.write_bytes(src_png)
                page1 = PdfPageRecord(
                    page_number=1,
                    source_image_path=str(src_p1),
                    translated_image_path=str(p1_out),
                    file_name="sample.pdf",
                    status="success",
                    source_width_px=size[0],
                    source_height_px=size[1],
                    output_width_px=size[0],
                    output_height_px=size[1],
                    page_width_pt=595.0,
                    page_height_pt=842.0,
                )
                page2 = PdfPageRecord(
                    page_number=2,
                    source_image_path=str(src_p2),
                    file_name="sample.pdf",
                    status="rendered",
                    source_width_px=size[0],
                    source_height_px=size[1],
                    page_width_pt=595.0,
                    page_height_pt=842.0,
                )

                max_attempts = max_page_generation_attempts(settings.pdf.page_retry_attempts)
                with patch("core.model_roles.get_key", return_value="secret"):
                    model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                    runner._generate_page_attempts(
                        page2,
                        2,
                        root / "translated",
                        root / "candidates",
                        max_attempts,
                        WeightedApiScheduler(1),
                        WeightedApiScheduler(1),
                        model_cfg,
                        None,
                        page_source=str(src_pdf),
                    )

                # 1. 重绘上限必须先用尽（3 次），且重试带比例纠偏反馈
                self.assertEqual(len(client.calls), MAX_IMAGE_REDRAW_ATTEMPTS)
                self.assertEqual(page2.attempts, MAX_IMAGE_REDRAW_ATTEMPTS)
                self.assertIsNone(client.calls[0]["review_feedback"])
                self.assertIn("aspect ratio", str(client.calls[1]["review_feedback"]))
                self.assertIn("aspect ratio", str(client.calls[2]["review_feedback"]))

                # 2. 兜底状态与尺寸修正正确（800×800 等比放大贴满宽边，左右无白边，仅上下有白边）
                self.assertEqual(page2.status, "emergency_normalized")
                self.assertTrue(page2.emergency_ratio_normalized)
                self.assertEqual((page2.output_width_px, page2.output_height_px), size)
                with Image.open(page2.translated_image_path) as norm_im:
                    self.assertEqual(norm_im.getpixel((0, 700)), dst_bg)
                    self.assertEqual(norm_im.getpixel((size[0] - 1, 700)), dst_bg)
                    self.assertEqual(norm_im.getpixel((size[0] // 2, 0)), (255, 255, 255))
                    self.assertEqual(norm_im.getpixel((size[0] // 2, size[1] - 1)), (255, 255, 255))
                self.assertIn(PDF_QC_EMERGENCY_RATIO_NORMALIZED, page2.quality_flags)
                self.assertIn(PDF_QC_NUMBER_MISMATCH, page2.quality_flags)
                self.assertIn(EMERGENCY_RATIO_REVIEW_TEXT, page2.quality_message)
                self.assertIn(preread_issue, page2.quality_message)

                # 3. 完整 OCR 数字校验、贴回与二次复检全部执行过（编号少一位被贴回修好并复检确认）
                self.assertIn("src", ocr_calls)
                self.assertIn("dst_raw", ocr_calls)
                self.assertIn("dst_patched", ocr_calls)

                # 4. 复核清单保留预读项、加了兜底项，并检出缺失的重量/汇总/页脚数字
                review_items = page2.ocr_patch_review_items
                self.assertTrue(any(it.get("kind") == "emergency_ratio_normalized" for it in review_items), review_items)
                self.assertTrue(any(preread_issue in str(it.get("source_value", "")) for it in review_items), review_items)
                all_src_vals = {str(it.get("source_value", "")) for it in review_items}
                for missing_num in ("14820", "67300", "504912"):
                    self.assertTrue(
                        any(missing_num in val for val in all_src_vals),
                        f"缺失数字 {missing_num} 未进入复核项：{review_items}",
                    )

                # 5. PageReview 已登记且后置修复收口不会清掉它
                record = PdfFileRecord(
                    name="sample.pdf",
                    source_path=str(src_pdf),
                    relative_path="sample.pdf",
                    source_copy_path=str(src_pdf),
                    page_count=2,
                    pages=[page1, page2],
                )
                prepared = SimpleNamespace(
                    item=SimpleNamespace(path=src_pdf),
                    record=record,
                    translated_pages_dir=root / "translated",
                    translated_pdf_path=root / "out" / "sample_zh.pdf",
                )
                post_reviews = runner._repair_image_number_mismatch_pages_for_record(record, prepared)
                self.assertEqual(len(post_reviews), 1)
                self.assertEqual(post_reviews[0]["source_page"], 2)
                issue_texts = [
                    f"{iss.get('src_text', '')} {iss.get('dst_text', '')}"
                    for iss in post_reviews[0]["issues"]
                ]
                self.assertTrue(any(EMERGENCY_RATIO_REVIEW_TEXT in t for t in issue_texts), issue_texts)
                self.assertTrue(any(preread_issue in t for t in issue_texts), issue_texts)
                for missing_num in ("14820", "67300", "504912"):
                    self.assertTrue(any(missing_num in t for t in issue_texts), issue_texts)

                # 6. 开启复核页时：输出 PDF 紧随第 2 页插入复核页
                fitz = require_fitz()
                out_review_pdf = root / "out" / "sample_review_on.pdf"
                runner._assemble_translated_pdf(record, out_review_pdf)
                with fitz.open(out_review_pdf) as doc:
                    self.assertEqual(len(doc), 3)
                    review_text = normalise_pdf_text(doc[2].get_text())
                    review_text_flat = review_text.replace("\n", "")
                    self.assertIn("复核页 · 原文第 2 页", review_text)
                    self.assertIn(EMERGENCY_RATIO_REVIEW_TEXT, review_text_flat)
                    self.assertIn(preread_issue, review_text_flat)
                    self.assertIn("14820", review_text_flat)
                    self.assertIn("67300", review_text_flat)
                    self.assertIn("504912", review_text_flat)

                # 7. 关闭复核页时：进入输出 PDF 开头的说明页并带跳转书签
                settings.pdf.image_review_pages = False
                out_notice_pdf = root / "out" / "sample_review_off.pdf"
                runner._assemble_translated_pdf(record, out_notice_pdf)
                with fitz.open(out_notice_pdf) as doc:
                    self.assertEqual(len(doc), 3)
                    notice_text = normalise_pdf_text(doc[0].get_text())
                    self.assertIn(NOTICE_TITLE, notice_text)
                    self.assertIn("原文第 2 页", notice_text)
                    toc = doc.get_toc(simple=False)
                    self.assertEqual([item[1] for item in toc], ["原文第 2 页：发票"])
                    self.assertEqual(toc[0][3]["page"], 2)

    def test_square_then_valid_ratio_recovers_before_fallback(self) -> None:
        size = (1000, 1400)
        src_png = _draw_page_png(size, (250, 250, 250))
        square_png = _draw_page_png((1000, 1000), (235, 240, 245))
        good_png = _draw_page_png(size, (226, 234, 238))

        src_rows = [{"source_text": "Order No: 8104296357", "display_box": [100.0, 200.0, 480.0, 235.0]}]
        good_rows = [{"source_text": "订单编号：8104296357", "display_box": [100.0, 200.0, 480.0, 235.0]}]

        def fake_ocr(gray, _progress=None, **_kw):
            sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
            rows = src_rows if gray.getpixel((5, 5)) >= 248 else good_rows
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

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_pdf = _make_source_pdf(root / "recover.pdf", page_count=1)
            src_img = root / "src_p1.png"
            src_img.write_bytes(src_png)

            settings = _make_settings(root, page_retry_attempts=1)
            client = _SequenceImageClient([square_png, square_png, good_png])
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            key = (str(src_pdf), 1)
            runner._page_text_cache[key] = [("Order No: 8104296357", "订单编号：8104296357")]
            runner._page_text_contexts[key] = PageTextCheckContext(
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=["订单编号：8104296357"],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            page = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_img),
                file_name="recover.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595.0,
                page_height_pt=842.0,
            )

            with patch("core.model_roles.get_key", return_value="secret"):
                model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                runner._generate_page_attempts(
                    page,
                    1,
                    root / "translated",
                    root / "candidates",
                    max_page_generation_attempts(settings.pdf.page_retry_attempts),
                    WeightedApiScheduler(1),
                    WeightedApiScheduler(1),
                    model_cfg,
                    None,
                    page_source=str(src_pdf),
                )

            self.assertEqual(len(client.calls), 3)
            self.assertEqual(page.status, "success")
            self.assertFalse(page.emergency_ratio_normalized)
            self.assertEqual(page.quality_flags, [])
            self.assertEqual(runner.get_record_page_reviews(str(src_pdf)), [])

    def test_emergency_fallback_without_check_ctx_still_detects_missing_ocr_numbers(self) -> None:
        size = (1000, 1400)
        src_png = _draw_page_png(size, (250, 250, 250))
        square_png = _draw_page_png((1000, 1000), (232, 238, 244))

        src_rows = [
            {"source_text": "Weight: 14820 KG", "display_box": [560.0, 460.0, 860.0, 495.0]},
            {"source_text": "Total: 67300", "display_box": [100.0, 960.0, 420.0, 995.0]},
        ]
        dst_rows = [{"source_text": "合计页", "display_box": [100.0, 340.0, 280.0, 375.0]}]

        def fake_ocr(gray, _progress=None, **_kw):
            sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
            rows = src_rows if gray.getpixel((5, 5)) < 253 else dst_rows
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

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_pdf = _make_source_pdf(root / "no_ctx.pdf", page_count=1)
            src_img = root / "src_p1.png"
            src_img.write_bytes(src_png)

            settings = _make_settings(root, page_retry_attempts=1)
            client = _SequenceImageClient([square_png, square_png, square_png])
            hooks = InplaceHooks(translate=None, ocr_reader=fake_ocr)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            page = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_img),
                file_name="no_ctx.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595.0,
                page_height_pt=842.0,
            )

            with patch("core.model_roles.get_key", return_value="secret"):
                model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                runner._generate_page_attempts(
                    page,
                    1,
                    root / "translated",
                    root / "candidates",
                    max_page_generation_attempts(settings.pdf.page_retry_attempts),
                    WeightedApiScheduler(1),
                    WeightedApiScheduler(1),
                    model_cfg,
                    None,
                    page_source=str(src_pdf),
                )

            self.assertEqual(len(client.calls), MAX_IMAGE_REDRAW_ATTEMPTS)
            self.assertEqual(page.status, "emergency_normalized")
            self.assertTrue(page.emergency_ratio_normalized)
            reviews = runner.get_record_page_reviews(str(src_pdf))
            self.assertEqual(len(reviews), 1)
            joined = " ".join(f"{iss['src_text']} {iss['dst_text']}" for iss in reviews[0]["issues"])
            self.assertIn(EMERGENCY_RATIO_REVIEW_TEXT, joined)
            self.assertIn("14820", joined)
            self.assertIn("67300", joined)

    def test_emergency_fallback_without_ocr_keeps_preread_and_initial_items_and_attaches_review_page(self) -> None:
        size = (1000, 1400)
        src_png = _draw_page_png(size, (250, 250, 250))
        square_png = _draw_page_png((1000, 1000), (232, 238, 244))
        preread_issue = "有 3 处水印遮挡或识别存疑的数字"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_pdf = _make_source_pdf(root / "no_ocr.pdf", page_count=1)
            src_img = root / "src_p1.png"
            src_img.write_bytes(src_png)

            settings = _make_settings(root, page_retry_attempts=1, image_review_pages=True)
            client = _SequenceImageClient([square_png, square_png, square_png])
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False
            )
            key = (str(src_pdf), 1)
            runner._page_text_cache[key] = [("Total: 67300", "合计：67300")]
            runner._page_text_contexts[key] = PageTextCheckContext(
                source_texts=["Total: 67300"],
                approved_targets=["合计：67300"],
                pre_read_issues=[preread_issue],
                has_ocr_source=True,
            )
            page = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_img),
                file_name="no_ocr.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595.0,
                page_height_pt=842.0,
                ocr_patch_review_items=[
                    {
                        "source_value": "预存疑点 10086",
                        "printed_value": "请核对",
                        "reason": "预检留存复核项",
                        "kind": "number",
                        "severity": "error",
                    }
                ],
            )

            with patch("core.model_roles.get_key", return_value="secret"):
                model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                runner._generate_page_attempts(
                    page,
                    1,
                    root / "translated",
                    root / "candidates",
                    max_page_generation_attempts(settings.pdf.page_retry_attempts),
                    WeightedApiScheduler(1),
                    WeightedApiScheduler(1),
                    model_cfg,
                    None,
                    page_source=str(src_pdf),
                )

            self.assertEqual(len(client.calls), MAX_IMAGE_REDRAW_ATTEMPTS)
            self.assertEqual(page.status, "emergency_normalized")
            self.assertIn(PDF_QC_EMERGENCY_RATIO_NORMALIZED, page.quality_flags)
            self.assertIn(PDF_QC_NUMBER_MISMATCH, page.quality_flags)
            reviews = runner.get_record_page_reviews(str(src_pdf))
            self.assertEqual(len(reviews), 1)
            joined = " ".join(f"{iss['src_text']} {iss['dst_text']}" for iss in reviews[0]["issues"])
            self.assertIn(EMERGENCY_RATIO_REVIEW_TEXT, joined)
            self.assertIn(preread_issue, joined)
            self.assertIn("预存疑点 10086", joined)

            record = PdfFileRecord(
                name="no_ocr.pdf",
                source_path=str(src_pdf),
                relative_path="no_ocr.pdf",
                source_copy_path=str(src_pdf),
                page_count=1,
                pages=[page],
            )
            out_pdf = root / "out" / "no_ocr_zh.pdf"
            runner._assemble_translated_pdf(record, out_pdf)
            fitz = require_fitz()
            with fitz.open(out_pdf) as doc:
                self.assertEqual(len(doc), 2)
                review_text = normalise_pdf_text(doc[1].get_text()).replace("\n", "")
                self.assertIn(EMERGENCY_RATIO_REVIEW_TEXT, review_text)
                self.assertIn(preread_issue, review_text)
                self.assertIn("预存疑点 10086", review_text)

    def test_normal_path_output_is_byte_identical_and_without_review_page(self) -> None:
        size = (1000, 1400)
        src_png = _draw_page_png(size, (250, 250, 250))
        normal_png = _draw_page_png(size, (230, 236, 242))

        src_rows = [{"source_text": "Order No: 8104296357", "display_box": [100.0, 200.0, 480.0, 235.0]}]
        dst_rows = [{"source_text": "订单编号：8104296357", "display_box": [100.0, 200.0, 480.0, 235.0]}]

        def fake_ocr(gray, _progress=None, **_kw):
            sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
            rows = src_rows if gray.getpixel((5, 5)) >= 248 else dst_rows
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

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_pdf = _make_source_pdf(root / "normal.pdf", page_count=1)
            src_img = root / "src_p1.png"
            src_img.write_bytes(src_png)

            settings = _make_settings(root, page_retry_attempts=1, image_review_pages=True)
            client = _SequenceImageClient([normal_png])
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            key = (str(src_pdf), 1)
            runner._page_text_cache[key] = [("Order No: 8104296357", "订单编号：8104296357")]
            runner._page_text_contexts[key] = PageTextCheckContext(
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=["订单编号：8104296357"],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            page = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_img),
                file_name="normal.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595.0,
                page_height_pt=842.0,
            )

            with patch("core.model_roles.get_key", return_value="secret"):
                model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                runner._generate_page_attempts(
                    page,
                    1,
                    root / "translated",
                    root / "candidates",
                    max_page_generation_attempts(settings.pdf.page_retry_attempts),
                    WeightedApiScheduler(1),
                    WeightedApiScheduler(1),
                    model_cfg,
                    None,
                    page_source=str(src_pdf),
                )

            self.assertEqual(len(client.calls), 1)
            self.assertEqual(page.status, "success")
            self.assertFalse(page.emergency_ratio_normalized)
            self.assertEqual(page.quality_flags, [])
            self.assertEqual(Path(page.translated_image_path).read_bytes(), normal_png)
            self.assertEqual(runner.get_record_page_reviews(str(src_pdf)), [])

            record = PdfFileRecord(
                name="normal.pdf",
                source_path=str(src_pdf),
                relative_path="normal.pdf",
                source_copy_path=str(src_pdf),
                page_count=1,
                pages=[page],
            )
            out_pdf = root / "out" / "normal_zh.pdf"
            runner._assemble_translated_pdf(record, out_pdf)
            fitz = require_fitz()
            with fitz.open(out_pdf) as doc:
                self.assertEqual(len(doc), 1)

    def test_upstream_failure_does_not_reduce_ratio_redraw_attempts_and_valid_content_best_wins(self) -> None:
        size = (1000, 1400)
        src_png = _draw_page_png(size, (250, 250, 250))
        square_png = _draw_page_png((1000, 1000), (232, 238, 244))
        bad_num_png = _draw_page_png(size, (238, 242, 238))

        src_rows = [{"source_text": "Order No: 8104296357", "display_box": [100.0, 200.0, 480.0, 235.0]}]
        bad_rows = [{"source_text": "订单编号：9999999999", "display_box": [100.0, 200.0, 480.0, 235.0]}]

        def fake_ocr(gray, _progress=None, **_kw):
            sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
            rows = src_rows if gray.getpixel((5, 5)) >= 248 else bad_rows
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

        class _MixedClient:
            def __init__(self, outcomes: list[bytes | Exception]) -> None:
                self._outcomes = outcomes
                self.calls: list[dict] = []

            def generate_page(self, **kwargs) -> bytes:
                idx = len(self.calls)
                self.calls.append(kwargs)
                item = self._outcomes[min(idx, len(self._outcomes) - 1)]
                if isinstance(item, Exception):
                    raise item
                return item

        # 场景 1：比例失败夹杂一次上游 502，仍须用满 3 次重绘（共 4 次调用）再走比例兜底
        with self.subTest(case="ratio_with_upstream_502"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_pdf = _make_source_pdf(root / "mix1.pdf", page_count=1)
            src_img = root / "src_p1.png"
            src_img.write_bytes(src_png)
            settings = _make_settings(root, page_retry_attempts=1)
            client = _MixedClient([square_png, RuntimeError("upstream 502"), square_png, square_png])
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            page = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_img),
                file_name="mix1.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595.0,
                page_height_pt=842.0,
            )
            with patch("core.model_roles.get_key", return_value="secret"):
                model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                runner._generate_page_attempts(
                    page,
                    1,
                    root / "translated",
                    root / "candidates",
                    max_page_generation_attempts(settings.pdf.page_retry_attempts),
                    WeightedApiScheduler(1),
                    WeightedApiScheduler(1),
                    model_cfg,
                    None,
                    page_source=str(src_pdf),
                )
            self.assertEqual(len(client.calls), 4)
            self.assertEqual(page.status, "emergency_normalized")
            self.assertTrue(runner.get_record_page_reviews(str(src_pdf)))

        # 场景 2：第 1 次比例正常但数字有错（进入 content_best），第 2、3 次比例不对 -> 优先保留第 1 次正常比例候选
        with self.subTest(case="valid_content_best_beats_ratio_fallback"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_pdf = _make_source_pdf(root / "mix2.pdf", page_count=1)
            src_img = root / "src_p1.png"
            src_img.write_bytes(src_png)
            settings = _make_settings(root, page_retry_attempts=1)
            client = _MixedClient([bad_num_png, square_png, square_png])
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            key = (str(src_pdf), 1)
            runner._page_text_cache[key] = [("Order No: 8104296357", "订单编号：8104296357")]
            runner._page_text_contexts[key] = PageTextCheckContext(
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=["订单编号：8104296357"],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            page = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_img),
                file_name="mix2.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595.0,
                page_height_pt=842.0,
            )
            with patch("core.model_roles.get_key", return_value="secret"):
                model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                runner._generate_page_attempts(
                    page,
                    1,
                    root / "translated",
                    root / "candidates",
                    max_page_generation_attempts(settings.pdf.page_retry_attempts),
                    WeightedApiScheduler(1),
                    WeightedApiScheduler(1),
                    model_cfg,
                    None,
                    page_source=str(src_pdf),
                )
            self.assertEqual(len(client.calls), 3)
            self.assertEqual(page.status, "success")
            self.assertFalse(page.emergency_ratio_normalized)
            self.assertTrue(runner.get_record_page_reviews(str(src_pdf)))

    def test_diag_force_emergency_ratio_off_by_default_keeps_normal_page_unchanged(self) -> None:
        size = (1000, 1400)
        src_png = _draw_page_png(size, (250, 250, 250))
        normal_png = _draw_page_png(size, (230, 236, 242))

        src_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [100.0, 200.0, 480.0, 235.0]},
            {"source_text": "Weight: 48520 KG", "display_box": [560.0, 520.0, 860.0, 555.0]},
        ]
        dst_rows = [
            {"source_text": "发票号：88421009312", "display_box": [100.0, 200.0, 480.0, 235.0]},
            {"source_text": "重量：48520 KG", "display_box": [560.0, 520.0, 860.0, 555.0]},
        ]

        def fake_ocr(gray, _progress=None, **_kw):
            sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
            rows = src_rows if gray.getpixel((5, 5)) >= 248 else dst_rows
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

        for label, env_val in (("unset", None), ("empty", "")):
            with self.subTest(env_case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src_pdf = _make_source_pdf(root / "diag_off.pdf", page_count=2)
                src_img = root / "src_p2.png"
                src_img.write_bytes(src_png)

                settings = _make_settings(root, page_retry_attempts=1, image_review_pages=True)
                client = _SequenceImageClient([normal_png])
                hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
                runner = PdfImageTranslationRunner(
                    [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
                )
                logged: list[tuple[str, str]] = []
                orig_log = runner._log

                def _capture_log(level: str, message: str, *args, **kwargs):
                    logged.append((level, message))
                    return orig_log(level, message, *args, **kwargs)

                runner._log = _capture_log  # type: ignore[method-assign]
                key = (str(src_pdf), 2)
                runner._page_text_cache[key] = [("Invoice No: 88421009312", "发票号：88421009312")]
                runner._page_text_contexts[key] = PageTextCheckContext(
                    source_texts=[r["source_text"] for r in src_rows],
                    approved_targets=["发票号：88421009312", "重量：48520 KG"],
                    source_boxes=src_rows,
                    source_box_page_size=(float(size[0]), float(size[1])),
                    has_ocr_source=True,
                )
                page2 = PdfPageRecord(
                    page_number=2,
                    source_image_path=str(src_img),
                    file_name="diag_off.pdf",
                    status="rendered",
                    source_width_px=size[0],
                    source_height_px=size[1],
                    page_width_pt=595.0,
                    page_height_pt=842.0,
                )

                env_patch = {} if env_val is None else {"TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO": env_val}
                with patch.dict(os.environ, env_patch, clear=False):
                    if env_val is None:
                        os.environ.pop("TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO", None)
                    with patch("core.model_roles.get_key", return_value="secret"):
                        model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                        runner._generate_page_attempts(
                            page2,
                            2,
                            root / "translated",
                            root / "candidates",
                            max_page_generation_attempts(settings.pdf.page_retry_attempts),
                            WeightedApiScheduler(1),
                            WeightedApiScheduler(1),
                            model_cfg,
                            None,
                            page_source=str(src_pdf),
                        )

                self.assertEqual(len(client.calls), 1)
                self.assertEqual(page2.status, "success")
                self.assertFalse(page2.emergency_ratio_normalized)
                self.assertEqual(page2.quality_flags, [])
                self.assertEqual(Path(page2.translated_image_path).read_bytes(), normal_png)
                self.assertEqual(runner.get_record_page_reviews(str(src_pdf)), [])
                self.assertFalse(
                    any("TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO" in msg for _lvl, msg in logged),
                    logged,
                )

    def test_diag_force_emergency_ratio_page_2_triggers_short_edge_pad_warn_and_review_page(self) -> None:
        size = (1000, 1400)
        src_bg = (250, 250, 250)
        dst_bg = (232, 238, 244)
        src_png = _draw_page_png(size, src_bg)
        normal_png = _draw_page_png(size, dst_bg)

        src_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [100.0, 200.0, 480.0, 235.0]},
            {"source_text": "Weight: 48520 KG", "display_box": [560.0, 520.0, 860.0, 555.0]},
            {"source_text": "Footer Ref: 54819", "display_box": [100.0, 1260.0, 420.0, 1295.0]},
        ]
        # 第 1 页正常走完；第 2 页经诊断开关上部正方形裁切并居中补上下白边后，底部页脚 54819 缺失。
        dst_p1_rows = [
            {"source_text": "发票号：88421009312", "display_box": [100.0, 200.0, 480.0, 235.0]},
            {"source_text": "重量：48520 KG", "display_box": [560.0, 520.0, 860.0, 555.0]},
            {"source_text": "页脚编号：54819", "display_box": [100.0, 1260.0, 420.0, 1295.0]},
        ]
        dst_p2_cropped_rows = [
            {"source_text": "发票号：88421009312", "display_box": [100.0, 400.0, 480.0, 435.0]},
            {"source_text": "重量：48520 KG", "display_box": [560.0, 720.0, 860.0, 755.0]},
        ]
        preread_issue = "有 1 处水印遮挡或识别存疑的数字"

        def fake_ocr(gray, _progress=None, **_kw):
            sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
            corner = gray.getpixel((5, 5))
            if corner >= 253:
                # 顶部有白边（255）的是第 2 页比例兜底补白后的译图
                rows = dst_p2_cropped_rows
            elif corner >= 248:
                rows = src_rows
            else:
                rows = dst_p1_rows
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

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_pdf = _make_source_pdf(root / "diag_p2.pdf", page_count=2)
            src_p1 = root / "src_p1.png"
            src_p2 = root / "src_p2.png"
            src_p1.write_bytes(src_png)
            src_p2.write_bytes(src_png)

            settings = _make_settings(root, page_retry_attempts=1, image_review_pages=True)
            # 模型每次都返回正常 1000×1400 比例译图，验证仅由诊断环境变量驱动第 2 页进入比例兜底。
            client = _SequenceImageClient([normal_png, normal_png, normal_png, normal_png])
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            logged: list[tuple[str, str]] = []
            orig_log = runner._log

            def _capture_log(level: str, message: str, *args, **kwargs):
                logged.append((level, message))
                return orig_log(level, message, *args, **kwargs)

            runner._log = _capture_log  # type: ignore[method-assign]

            for page_no in (1, 2):
                key = (str(src_pdf), page_no)
                runner._page_text_cache[key] = [("Invoice No: 88421009312", "发票号：88421009312")]
                runner._page_text_contexts[key] = PageTextCheckContext(
                    source_texts=[r["source_text"] for r in src_rows],
                    approved_targets=["出口发票", "发票号：88421009312", "重量：48520 KG", "页脚编号：54819"],
                    pre_read_issues=[preread_issue] if page_no == 2 else [],
                    source_boxes=src_rows,
                    source_box_page_size=(float(size[0]), float(size[1])),
                    has_ocr_source=True,
                )

            page1 = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_p1),
                file_name="diag_p2.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595.0,
                page_height_pt=842.0,
            )
            page2 = PdfPageRecord(
                page_number=2,
                source_image_path=str(src_p2),
                file_name="diag_p2.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595.0,
                page_height_pt=842.0,
            )

            max_attempts = max_page_generation_attempts(settings.pdf.page_retry_attempts)
            with patch.dict(os.environ, {"TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO": "2"}, clear=False):
                with patch("core.model_roles.get_key", return_value="secret"):
                    model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                    runner._generate_page_attempts(
                        page1,
                        2,
                        root / "translated",
                        root / "candidates",
                        max_attempts,
                        WeightedApiScheduler(1),
                        WeightedApiScheduler(1),
                        model_cfg,
                        None,
                        page_source=str(src_pdf),
                    )
                    p1_calls = len(client.calls)
                    p1_diag_warns = [
                        (lvl, msg)
                        for lvl, msg in logged
                        if lvl == "WARN" and "TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO" in msg
                    ]
                    runner._generate_page_attempts(
                        page2,
                        2,
                        root / "translated",
                        root / "candidates",
                        max_attempts,
                        WeightedApiScheduler(1),
                        WeightedApiScheduler(1),
                        model_cfg,
                        None,
                        page_source=str(src_pdf),
                    )

            # 1. 第 1 页未命中 "2"，完全不受影响且不打诊断 WARN
            self.assertEqual(p1_calls, 1)
            self.assertEqual(page1.status, "success")
            self.assertFalse(page1.emergency_ratio_normalized)
            self.assertEqual(Path(page1.translated_image_path).read_bytes(), normal_png)
            self.assertEqual(p1_diag_warns, [])

            # 2. 第 2 页命中 "2"，走满重绘上限，每次生效都写 WARN 日志，并进入 emergency_ratio_normalized
            self.assertEqual(len(client.calls) - p1_calls, MAX_IMAGE_REDRAW_ATTEMPTS)
            diag_warns = [
                msg
                for lvl, msg in logged
                if lvl == "WARN" and "TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO" in msg
            ]
            self.assertEqual(len(diag_warns), MAX_IMAGE_REDRAW_ATTEMPTS, logged)
            self.assertEqual(page2.status, "emergency_normalized")
            self.assertTrue(page2.emergency_ratio_normalized)
            self.assertIn(PDF_QC_EMERGENCY_RATIO_NORMALIZED, page2.quality_flags)
            self.assertIn(EMERGENCY_RATIO_REVIEW_TEXT, page2.quality_message)

            # 3. 验证只在短边（上下）补白，左右贴满无白边
            self.assertEqual((page2.output_width_px, page2.output_height_px), size)
            with Image.open(page2.translated_image_path) as norm_im:
                self.assertEqual(norm_im.size, size)
                self.assertEqual(norm_im.getpixel((0, 700)), dst_bg)
                self.assertEqual(norm_im.getpixel((size[0] - 1, 700)), dst_bg)
                self.assertEqual(norm_im.getpixel((size[0] // 2, 0)), (255, 255, 255))
                self.assertEqual(norm_im.getpixel((size[0] // 2, size[1] - 1)), (255, 255, 255))
                self.assertEqual(norm_im.getpixel((5, 199)), (255, 255, 255))
                self.assertEqual(norm_im.getpixel((5, 200)), dst_bg)
                self.assertEqual(norm_im.getpixel((5, 1199)), dst_bg)
                self.assertEqual(norm_im.getpixel((5, 1200)), (255, 255, 255))

            # 4. 装订输出 PDF 后，第 2 页后紧跟复核页，且包含比例异常提示、预读存疑项和裁掉的页脚数字
            record = PdfFileRecord(
                name="diag_p2.pdf",
                source_path=str(src_pdf),
                relative_path="diag_p2.pdf",
                source_copy_path=str(src_pdf),
                page_count=2,
                pages=[page1, page2],
            )
            out_pdf = root / "out" / "diag_p2_zh.pdf"
            runner._assemble_translated_pdf(record, out_pdf)
            fitz = require_fitz()
            with fitz.open(out_pdf) as doc:
                self.assertEqual(len(doc), 3)
                review_text = normalise_pdf_text(doc[2].get_text())
                review_text_flat = review_text.replace("\n", "")
                self.assertIn("复核页 · 原文第 2 页", review_text)
                self.assertIn(EMERGENCY_RATIO_REVIEW_TEXT, review_text_flat)
                self.assertIn(preread_issue, review_text_flat)
                self.assertIn("54819", review_text_flat)


if __name__ == "__main__":
    unittest.main(verbosity=2)
