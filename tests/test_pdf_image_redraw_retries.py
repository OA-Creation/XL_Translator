"""图像重绘最多重试 2 次择优、干净译图与 PageReview/ReviewIssue 结构的单元测试。"""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from core.api_scheduler import WeightedApiScheduler
from core.model_roles import ROLE_IMAGE, SOURCE_INDEPENDENT, resolve_effective_model_config
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_image_ocr_patch import (
    CleanPageResult,
    OcrPatchResult,
    ReviewSpot,
    process_image_page_with_retries,
    replace_mismatched_regions_by_ocr,
    review_issue_score,
)
from core.formats.pdf.pdf_image_translation import (
    PDF_QC_CONTENT_SHRUNK,
    PageQualityResult,
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
    max_page_generation_attempts,
)
from core.formats.pdf.pdf_vector import InplaceHooks
from settings import AppSettings

EXPECTED_PAGE_REVIEW_KEYS = {"source_page", "label", "src_image", "dst_image", "issues", "attempts"}
EXPECTED_ISSUE_KEYS = {"id", "severity", "src_bbox", "src_uncertain", "dst_bbox", "src_text", "dst_text"}


def _solid_page_png(size: tuple[int, int], bg: tuple[int, int, int]) -> bytes:
    """生成带深色横条与边框的合成页图（通过质检且可用背景色区分是哪一轮产物）。"""
    width, height = size
    im = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(im)
    mx, my = int(width * 0.06), int(height * 0.05)
    draw.rectangle([mx, my, width - mx, height - my], outline=(20, 20, 20), width=4)
    for row in range(20):
        y = my * 2 + row * int(height * 0.035)
        draw.rectangle([mx * 2, y, width - mx * 2, y + 8], fill=(30, 30, 30))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _count_marker_pixels(im: Image.Image) -> int:
    """统计整页中红框/浅蓝框高饱和度标注像素数量（干净页必须为 0）。"""
    rgb = im.convert("RGB")
    raw = rgb.tobytes()
    count = 0
    for i in range(0, len(raw), 3):
        r, g, b = raw[i], raw[i + 1], raw[i + 2]
        is_red = r >= 180 and g <= 90 and b <= 80
        is_blue = b >= 170 and (b - r) >= 45 and g >= 120
        if is_red or is_blue:
            count += 1
    return count


def _make_issue(
    issue_id: int,
    severity: str,
    *,
    src_bbox: list[float] | None = None,
    src_uncertain: bool = True,
    dst_bbox: list[float] | None = None,
    src_text: str = "22735",
    dst_text: str = "22738",
) -> dict:
    return {
        "id": issue_id,
        "severity": severity,
        "src_bbox": src_bbox,
        "src_uncertain": src_uncertain,
        "dst_bbox": dst_bbox or [100.0, 200.0, 220.0, 230.0],
        "src_text": src_text,
        "dst_text": dst_text,
    }


class RedrawRetrySelectionTests(unittest.TestCase):
    def test_retry_scores_red_before_blue_and_keeps_fewest_issues_clean_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src.png"
            try1 = root / "try1.png"
            try2 = root / "try2.png"
            try3 = root / "try3.png"
            out = root / "clean.png"
            Image.new("RGB", (400, 500), (245, 245, 245)).save(src)
            Image.new("RGB", (400, 500), (240, 240, 240)).save(try1)
            Image.new("RGB", (400, 500), (235, 242, 235)).save(try2)  # unique tint for attempt 2
            Image.new("RGB", (400, 500), (242, 238, 230)).save(try3)

            redraw_calls: list[tuple[int, str]] = []

            def fake_redraw(attempt_idx: int, feedback: str) -> Path:
                redraw_calls.append((attempt_idx, feedback))
                return try2 if attempt_idx == 2 else try3

            # 轮次 1: 2 红 0 蓝；轮次 2: 1 红 4 蓝（最优，因红优先于蓝）；轮次 3: 2 红 0 蓝
            issues_by_attempt = {
                1: [_make_issue(1, "error"), _make_issue(2, "error")],
                2: [
                    _make_issue(1, "error", src_bbox=[10.0, 20.0, 80.0, 40.0], src_uncertain=False),
                    _make_issue(2, "check"),
                    _make_issue(3, "check"),
                    _make_issue(4, "check"),
                    _make_issue(5, "check"),
                ],
                3: [_make_issue(1, "error"), _make_issue(2, "error")],
            }

            def fake_eval(_src: Path | str, cand: Path | str, idx: int) -> OcrPatchResult:
                iss = issues_by_attempt[idx]
                return OcrPatchResult(
                    applied=True,
                    recheck_passed=False,
                    patched_image_path=str(cand),
                    review_issues=iss,
                    retry_feedback=f"fix round {idx}",
                    message=f"round {idx} has {len(iss)} issues",
                )

            res = process_image_page_with_retries(
                src,
                try1,
                out,
                source_page=2,
                redraw_fn=fake_redraw,
                evaluate_fn=fake_eval,
                page_label="发票",
            )
            self.assertIsInstance(res, CleanPageResult)
            self.assertEqual(res.attempts, 3)
            self.assertEqual(res.score, (1, 4))
            self.assertEqual([c[0] for c in redraw_calls], [2, 3])
            self.assertEqual(redraw_calls[0][1], "fix round 1")
            self.assertEqual(redraw_calls[1][1], "fix round 2")

            # 选中的干净页必须是第 2 轮图像原样（无任何红/蓝标注像素）
            with Image.open(res.clean_image_path) as chosen_im:
                self.assertEqual(chosen_im.getpixel((5, 5)), (235, 242, 235))
                self.assertEqual(_count_marker_pixels(chosen_im), 0)

            # PageReview 与 ReviewIssue 字典结构严格符合约定
            self.assertIsNotNone(res.page_review)
            assert res.page_review is not None
            self.assertEqual(set(res.page_review.keys()), EXPECTED_PAGE_REVIEW_KEYS)
            self.assertEqual(res.page_review["source_page"], 2)
            self.assertEqual(res.page_review["label"], "发票")
            self.assertEqual(res.page_review["src_image"], str(src))
            self.assertEqual(res.page_review["dst_image"], str(out))
            self.assertEqual(res.page_review["attempts"], 3)
            self.assertEqual(len(res.page_review["issues"]), 5)
            for item in res.page_review["issues"]:
                self.assertEqual(set(item.keys()), EXPECTED_ISSUE_KEYS)
                self.assertIn(item["severity"], ("error", "check"))

    def test_retry_breaks_ties_on_light_blue_check_issues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, t1, t2, t3, out = (root / n for n in ("src.png", "t1.png", "t2.png", "t3.png", "out.png"))
            for p, col in ((src, (250, 250, 250)), (t1, (240, 240, 240)), (t2, (230, 230, 230)), (t3, (220, 220, 220))):
                Image.new("RGB", (300, 300), col).save(p)

            # 同为 0 红时：轮次 1 (0,2)、轮次 2 (0,1)、轮次 3 (0,3) -> 保留轮次 2
            by_idx = {
                1: [_make_issue(1, "check"), _make_issue(2, "check")],
                2: [_make_issue(1, "check")],
                3: [_make_issue(1, "check"), _make_issue(2, "check"), _make_issue(3, "check")],
            }
            res = process_image_page_with_retries(
                src,
                t1,
                out,
                source_page=1,
                redraw_fn=lambda idx, _fb: t2 if idx == 2 else t3,
                evaluate_fn=lambda _s, c, idx: OcrPatchResult(
                    applied=True, recheck_passed=False, patched_image_path=str(c), review_issues=by_idx[idx]
                ),
            )
            self.assertEqual(res.attempts, 3)
            self.assertEqual(res.score, (0, 1))
            with Image.open(res.clean_image_path) as im:
                self.assertEqual(im.getpixel((5, 5)), (230, 230, 230))
            assert res.page_review is not None
            self.assertEqual(review_issue_score(res.page_review["issues"]), (0, 1))

    def test_early_stop_at_zero_issues_on_attempt_1_and_attempt_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, t1, t2, out1, out2 = (root / n for n in ("src.png", "t1.png", "t2.png", "out1.png", "out2.png"))
            for p in (src, t1, t2):
                Image.new("RGB", (300, 300), (248, 248, 248)).save(p)

            # 第 1 轮即 0 问题：不调用重绘，不返回 PageReview
            calls_a: list[int] = []
            res1 = process_image_page_with_retries(
                src,
                t1,
                out1,
                source_page=1,
                redraw_fn=lambda idx, _fb: calls_a.append(idx) or t2,  # type: ignore[func-returns-value]
                evaluate_fn=lambda _s, c, _idx: OcrPatchResult(
                    applied=True, recheck_passed=True, patched_image_path=str(c), review_issues=[]
                ),
            )
            self.assertEqual(calls_a, [])
            self.assertEqual(res1.attempts, 1)
            self.assertEqual(res1.score, (0, 0))
            self.assertIsNone(res1.page_review)

            # 第 1 轮有错、第 2 轮 0 问题：在第 2 轮提前停止（不触发第 3 轮），不返回 PageReview
            calls_b: list[int] = []

            def fake_redraw_b(idx: int, _fb: str) -> Path:
                calls_b.append(idx)
                return t2

            res2 = process_image_page_with_retries(
                src,
                t1,
                out2,
                source_page=2,
                redraw_fn=fake_redraw_b,
                evaluate_fn=lambda _s, c, idx: OcrPatchResult(
                    applied=True,
                    recheck_passed=(idx == 2),
                    patched_image_path=str(c),
                    review_issues=[_make_issue(1, "error")] if idx == 1 else [],
                ),
            )
            self.assertEqual(calls_b, [2])
            self.assertEqual(res2.attempts, 2)
            self.assertEqual(res2.score, (0, 0))
            self.assertIsNone(res2.page_review)


class SourcePositionAndUncertaintyTests(unittest.TestCase):
    def test_src_bbox_certain_pair_vs_uncertain_guesses_and_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im = Image.new("RGB", (1200, 1600), (248, 248, 248))
            red_im = Image.new("RGB", (1200, 1600), (248, 248, 248))
            draw = ImageDraw.Draw(red_im)
            draw.text((100, 120), "Invoice", fill=(30, 30, 30), font=ImageFont.load_default(28))
            src_path = root / "src.png"
            red_path = root / "red.png"
            out_path = root / "clean.png"
            src_im.save(src_path)
            red_im.save(red_path)

            src_rows = [
                # 1) 直接配对：22735 -> 22738（差 1 位，若贴回后复检仍为 22738 则有确定源框）
                {"source_text": "Weight: 22735 KG", "display_box": [100.0, 200.0, 360.0, 232.0]},
                # 2) 同标签无直接数字配对：Quantity 列下 27 bags <-> 数量列下 1
                {"source_text": "Quantity", "display_box": [440.0, 420.0, 560.0, 450.0]},
                {"source_text": "27 bags", "display_box": [440.0, 500.0, 560.0, 530.0]},
                # 3) 同行猜测：y=800 处原文有 "Amount 1955.810"，译图同行出现完全不相关的数字 88888
                {"source_text": "1,955.810 KD", "display_box": [780.0, 800.0, 960.0, 830.0]},
                # 4) 相近文字猜测：y=1150 处的原文与 y=1320（不同行）译图相似
                {"source_text": "Polystyrene Resin Grade", "display_box": [100.0, 1150.0, 440.0, 1180.0]},
            ]
            red_rows = [
                {"source_text": "Weight: 22738 KG", "display_box": [100.0, 200.0, 360.0, 232.0]},
                {"source_text": "数量", "display_box": [440.0, 420.0, 520.0, 450.0]},
                {"source_text": "1", "display_box": [460.0, 500.0, 485.0, 530.0]},
                {"source_text": "描述", "display_box": [120.0, 500.0, 220.0, 530.0]},
                {"source_text": "27 袋", "display_box": [650.0, 500.0, 720.0, 530.0]},
                {"source_text": "1,955.810 KD", "display_box": [920.0, 800.0, 1080.0, 830.0]},
                {"source_text": "88888", "display_box": [650.0, 800.0, 740.0, 830.0]},
                # 完全无对应标签、无同行、无相近原文的自造说明句（落在页底 y=1480）
                {"source_text": "（注：此发票仅用于海关目的）", "display_box": [100.0, 1480.0, 520.0, 1510.0]},
            ]

            call_n = {"i": 0}

            def fake_ocr(gray, _progress=None, **_kw):
                call_n["i"] += 1
                sx, sy = gray.size[0] / 1200.0, gray.size[1] / 1600.0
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
                approved_targets=["出口发票", "重量：22735 KG", "数量", "27 袋", "1,955.810 KD"],
                source_boxes=src_rows,
                source_box_page_size=(1200.0, 1600.0),
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                src_path,
                red_path,
                out_path,
                ocr_reader=fake_ocr,
                check_ctx=ctx,
                page_number=2,
            )
            self.assertIsNotNone(res.page_review)
            assert res.page_review is not None
            self.assertEqual(set(res.page_review.keys()), EXPECTED_PAGE_REVIEW_KEYS)
            self.assertEqual(res.page_review["label"], "发票")
            self.assertEqual(res.page_review["source_page"], 2)

            issues = res.page_review["issues"]
            self.assertEqual([it["id"] for it in issues], list(range(1, len(issues) + 1)))
            for it in issues:
                self.assertEqual(set(it.keys()), EXPECTED_ISSUE_KEYS)

            # 1) 直接 OCR 配对（22735 -> 22738）：src_bbox 非空且 src_uncertain=False
            pair_issue = next((it for it in issues if "22738" in it["dst_text"] or "22735" in it["src_text"]), None)
            self.assertIsNotNone(pair_issue, issues)
            assert pair_issue is not None
            self.assertIsNotNone(pair_issue["src_bbox"])
            self.assertFalse(pair_issue["src_uncertain"])

            # 2) 同标签猜测（数量列 "1" -> Quantity 列 "27 bags"）：src_bbox 指向 y≈500，src_uncertain=True
            qty_issue = next((it for it in issues if it["dst_text"] == "1"), None)
            self.assertIsNotNone(qty_issue, issues)
            assert qty_issue is not None
            self.assertIsNotNone(qty_issue["src_bbox"])
            self.assertTrue(qty_issue["src_uncertain"])
            self.assertAlmostEqual(qty_issue["src_bbox"][1], 500.0, delta=15.0)

            # 3) 同行猜测（88888 在 y=800，匹配同行的 1,955.810 KD）：src_bbox 指向 y≈800，src_uncertain=True
            row_issue = next((it for it in issues if it["dst_text"] == "88888"), None)
            self.assertIsNotNone(row_issue, issues)
            assert row_issue is not None
            self.assertIsNotNone(row_issue["src_bbox"])
            self.assertTrue(row_issue["src_uncertain"])
            self.assertAlmostEqual(row_issue["src_bbox"][1], 800.0, delta=15.0)

            # 4) 无匹配自造句（页底 y=1480）：src_bbox 为 None 且 src_uncertain=True
            inv_issue = next((it for it in issues if "海关目的" in it["dst_text"]), None)
            self.assertIsNotNone(inv_issue, issues)
            assert inv_issue is not None
            self.assertIsNone(inv_issue["src_bbox"])
            self.assertTrue(inv_issue["src_uncertain"])

            # 干净译图绝无红/蓝标注框像素
            with Image.open(out_path) as clean_im:
                self.assertEqual(_count_marker_pixels(clean_im), 0)

    def test_nearest_similar_text_fallback_sets_src_uncertain_true(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import OcrItem, _build_review_issues

        src_items = [
            OcrItem(text="Polystyrene Resin 9001", box=(100.0, 200.0, 420.0, 232.0), numbers=("9001",)),
        ]
        # 译图出错位置落在远处的不同行（y=900），无同标签但有相近文字
        red_items = [
            OcrItem(text="Polystyrene Resin 9999", box=(100.0, 900.0, 420.0, 932.0), numbers=("9999",)),
        ]
        spot = ReviewSpot(
            source_value="（原文无此数字）",
            printed_value="9999",
            reason="译图数字未在原文找到",
            box_px=(350.0, 900.0, 420.0, 932.0),
            kind="unverified_number",
            severity="error",
        )
        _, issues = _build_review_issues(
            [spot],
            source_items=src_items,
            redrawn_items=red_items,
            ops=(),
            source_size=(1000, 1200),
            dst_size=(1000, 1200),
        )
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["src_bbox"], [100.0, 200.0, 420.0, 232.0])
        self.assertTrue(issues[0]["src_uncertain"])


class RunnerGenerationRetryIntegrationTests(unittest.TestCase):
    def test_generation_loop_picks_fewest_issues_attempt_and_exposes_page_reviews_on_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            size = (1000, 1400)
            src_img = root / "src_p2.png"
            src_img.write_bytes(_solid_page_png(size, (250, 250, 250)))
            src_pdf = root / "invoice.pdf"
            src_pdf.write_bytes(b"%PDF-1.4\n")

            # 3 轮生成图用不同微弱底色区分（均非红非蓝，干净无标记）
            img_try1 = _solid_page_png(size, (244, 244, 244))
            img_try2 = _solid_page_png(size, (236, 242, 236))  # 第 2 轮最少问题（1 红）
            img_try3 = _solid_page_png(size, (242, 238, 232))

            class _FakeClient:
                def __init__(self) -> None:
                    self.calls: list[dict] = []
                    self.imgs = [img_try1, img_try2, img_try3]

                def generate_page(self, **kwargs):
                    idx = len(self.calls)
                    self.calls.append(kwargs)
                    return self.imgs[min(idx, len(self.imgs) - 1)]

            src_rows = [
                {"source_text": "Invoice No: 26161008573", "display_box": [100.0, 200.0, 480.0, 230.0]},
                {"source_text": "Weight: 22735 KG", "display_box": [100.0, 320.0, 380.0, 350.0]},
            ]
            # 第 1 轮：2 个错数；第 2 轮：1 个错数（22735 已正确，仅 999999 多出）；第 3 轮：3 个错数
            try1_rows = [
                {"source_text": "发票编号：88888888", "display_box": [100.0, 200.0, 460.0, 230.0]},
                {"source_text": "重量：99999 KG", "display_box": [100.0, 320.0, 360.0, 350.0]},
            ]
            try2_rows = [
                {"source_text": "发票编号：26161008573", "display_box": [100.0, 200.0, 480.0, 230.0]},
                {"source_text": "重量：22735 KG", "display_box": [100.0, 320.0, 380.0, 350.0]},
                {"source_text": "999999", "display_box": [600.0, 800.0, 700.0, 830.0]},
            ]
            try3_rows = [
                {"source_text": "发票编号：77777777", "display_box": [100.0, 200.0, 460.0, 230.0]},
                {"source_text": "重量：66666 KG", "display_box": [100.0, 320.0, 360.0, 350.0]},
                {"source_text": "555555", "display_box": [600.0, 800.0, 700.0, 830.0]},
            ]

            def fake_ocr(gray, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                luma = gray.getpixel((5, 5))
                if luma >= 248:
                    rows = src_rows
                elif luma >= 243:
                    rows = try1_rows
                elif luma >= 239:
                    rows = try2_rows
                else:
                    rows = try3_rows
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

            settings = AppSettings(target_lang="zh")
            settings.pdf.target_lang = "zh"
            settings.pdf.review_enabled = False
            settings.output.use_custom_output_dir = True
            settings.output.custom_output_dir = str(root / "out")
            settings.image_model_role.source_role = SOURCE_INDEPENDENT
            settings.image_model_role.cloud_provider = "custom_openai"
            settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
            settings.image_model_role.cloud_base_url = "https://images.example/v1"

            client = _FakeClient()
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            ctx = PageTextCheckContext(
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=["出口发票", "发票编号：26161008573", "重量：22735 KG"],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            key = (str(src_pdf), 2)
            runner._page_text_cache[key] = [("Invoice No: 26161008573", "发票编号：26161008573")]
            runner._page_text_contexts[key] = ctx

            page = PdfPageRecord(
                page_number=2,
                source_image_path=str(src_img),
                file_name="invoice.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595,
                page_height_pt=842,
            )
            with patch("core.model_roles.get_key", return_value="secret"):
                model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                runner._generate_page_attempts(
                    page,
                    2,
                    root / "translated",
                    root / "candidates",
                    3,
                    WeightedApiScheduler(1),
                    WeightedApiScheduler(1),
                    model_cfg,
                    None,
                    page_source=str(src_pdf),
                )

            self.assertEqual(len(client.calls), 3)
            self.assertEqual(page.attempts, 3)
            self.assertEqual(page.status, "success")
            # 交付的译图是第 2 轮的干净图，且无任何红/蓝标注像素
            with Image.open(page.translated_image_path) as out_im:
                self.assertEqual(out_im.getpixel((5, 5)), (236, 242, 236))
                self.assertEqual(_count_marker_pixels(out_im), 0)

            record = PdfFileRecord(
                name="invoice.pdf",
                source_path=str(src_pdf),
                relative_path="invoice.pdf",
                source_copy_path=str(src_pdf),
                page_count=2,
                pages=[page],
            )
            prepared = SimpleNamespace(
                item=SimpleNamespace(path=src_pdf),
                record=record,
                translated_pages_dir=root / "translated",
                translated_pdf_path=root / "out" / "invoice_zh.pdf",
            )
            reviews = runner._repair_image_number_mismatch_pages_for_record(record, prepared)
            self.assertEqual(len(reviews), 1)
            self.assertEqual(prepared.page_reviews, reviews)
            self.assertEqual(record.page_reviews, reviews)
            self.assertEqual(reviews[0]["source_page"], 2)
            self.assertEqual(reviews[0]["attempts"], 3)
            self.assertEqual(len(reviews[0]["issues"]), 1)
            self.assertEqual(reviews[0]["issues"][0]["dst_text"], "999999")

    def test_content_redraws_reach_three_attempts_independent_of_page_retry_attempts(self) -> None:
        size = (1000, 1400)
        img_try1 = _solid_page_png(size, (244, 244, 244))
        img_try2 = _solid_page_png(size, (236, 242, 236))
        img_try3 = _solid_page_png(size, (232, 238, 242))  # 第 3 轮最少问题（1 个错数）

        src_rows = [
            {"source_text": "Invoice No: 26161008573", "display_box": [100.0, 200.0, 480.0, 230.0]},
            {"source_text": "Weight: 22735 KG", "display_box": [100.0, 320.0, 380.0, 350.0]},
        ]
        try1_rows = [
            {"source_text": "发票编号：88888888", "display_box": [100.0, 200.0, 460.0, 230.0]},
            {"source_text": "重量：99999 KG", "display_box": [100.0, 320.0, 360.0, 350.0]},
        ]
        try2_rows = [
            {"source_text": "发票编号：77777777", "display_box": [100.0, 200.0, 460.0, 230.0]},
            {"source_text": "重量：66666 KG", "display_box": [100.0, 320.0, 360.0, 350.0]},
        ]
        try3_rows = [
            {"source_text": "发票编号：26161008573", "display_box": [100.0, 200.0, 480.0, 230.0]},
            {"source_text": "重量：22735 KG", "display_box": [100.0, 320.0, 380.0, 350.0]},
            {"source_text": "999999", "display_box": [600.0, 800.0, 700.0, 830.0]},
        ]

        def fake_ocr(gray, _progress=None, **_kw):
            sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
            luma = gray.getpixel((5, 5))
            if luma >= 248:
                rows = src_rows
            elif luma >= 243:
                rows = try1_rows
            elif luma >= 239:
                rows = try2_rows
            else:
                rows = try3_rows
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

        for page_retry_attempts in (1, 0):
            with self.subTest(page_retry_attempts=page_retry_attempts), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src_img = root / "src_p2.png"
                src_img.write_bytes(_solid_page_png(size, (250, 250, 250)))
                src_pdf = root / "invoice.pdf"
                src_pdf.write_bytes(b"%PDF-1.4\n")

                class _FakeClient:
                    def __init__(self) -> None:
                        self.calls: list[dict] = []
                        self.imgs = [img_try1, img_try2, img_try3]

                    def generate_page(self, **kwargs):
                        idx = len(self.calls)
                        self.calls.append(kwargs)
                        return self.imgs[min(idx, len(self.imgs) - 1)]

                settings = AppSettings(target_lang="zh")
                settings.pdf.target_lang = "zh"
                settings.pdf.review_enabled = False
                settings.pdf.page_retry_attempts = page_retry_attempts
                settings.output.use_custom_output_dir = True
                settings.output.custom_output_dir = str(root / "out")
                settings.image_model_role.source_role = SOURCE_INDEPENDENT
                settings.image_model_role.cloud_provider = "custom_openai"
                settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
                settings.image_model_role.cloud_base_url = "https://images.example/v1"

                client = _FakeClient()
                hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
                runner = PdfImageTranslationRunner(
                    [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
                )
                ctx = PageTextCheckContext(
                    source_texts=[r["source_text"] for r in src_rows],
                    approved_targets=["出口发票", "发票编号：26161008573", "重量：22735 KG"],
                    source_boxes=src_rows,
                    source_box_page_size=(float(size[0]), float(size[1])),
                    has_ocr_source=True,
                )
                key = (str(src_pdf), 2)
                runner._page_text_cache[key] = [("Invoice No: 26161008573", "发票编号：26161008573")]
                runner._page_text_contexts[key] = ctx

                page = PdfPageRecord(
                    page_number=2,
                    source_image_path=str(src_img),
                    file_name="invoice.pdf",
                    status="rendered",
                    source_width_px=size[0],
                    source_height_px=size[1],
                    page_width_pt=595,
                    page_height_pt=842,
                )
                max_attempts = max_page_generation_attempts(settings.pdf.page_retry_attempts)
                with patch("core.model_roles.get_key", return_value="secret"):
                    model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                    runner._generate_page_attempts(
                        page,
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

                self.assertEqual(len(client.calls), 3)
                self.assertEqual(page.attempts, 3)
                self.assertEqual(page.status, "success")
                with Image.open(page.translated_image_path) as out_im:
                    self.assertEqual(out_im.getpixel((5, 5)), (232, 238, 242))

    def test_non_content_failures_keep_page_retry_attempts_budget_unchanged(self) -> None:
        size = (1000, 1400)
        good_png = _solid_page_png(size, (244, 244, 244))

        def _run_case(mode: str, page_retry_attempts: int) -> tuple[int, PdfPageRecord]:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src_img = root / "src_p1.png"
                src_img.write_bytes(_solid_page_png(size, (250, 250, 250)))
                src_pdf = root / "doc.pdf"
                src_pdf.write_bytes(b"%PDF-1.4\n")

                class _CaseClient:
                    def __init__(self) -> None:
                        self.calls = 0

                    def generate_page(self, **_kwargs):
                        self.calls += 1
                        if mode == "network":
                            raise RuntimeError("upstream 502 bad gateway")
                        if mode == "empty":
                            return b""
                        return good_png

                settings = AppSettings(target_lang="zh")
                settings.pdf.target_lang = "zh"
                settings.pdf.review_enabled = False
                settings.pdf.page_retry_attempts = page_retry_attempts
                settings.output.use_custom_output_dir = True
                settings.output.custom_output_dir = str(root / "out")
                settings.image_model_role.source_role = SOURCE_INDEPENDENT
                settings.image_model_role.cloud_provider = "custom_openai"
                settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
                settings.image_model_role.cloud_base_url = "https://images.example/v1"

                client = _CaseClient()
                runner = PdfImageTranslationRunner(
                    [], settings, source_root=root, image_client=client, task_logger_enabled=False
                )
                page = PdfPageRecord(
                    page_number=1,
                    source_image_path=str(src_img),
                    file_name="doc.pdf",
                    status="rendered",
                    source_width_px=size[0],
                    source_height_px=size[1],
                    page_width_pt=595,
                    page_height_pt=842,
                )
                max_attempts = max_page_generation_attempts(settings.pdf.page_retry_attempts)
                shrunk_quality = PageQualityResult(
                    ok=True,
                    status="ok",
                    message="",
                    width=size[0],
                    height=size[1],
                    review_reasons=[PDF_QC_CONTENT_SHRUNK],
                    review_message="译图内容偏小",
                )
                with patch("core.model_roles.get_key", return_value="secret"):
                    model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                    if mode == "shrunk":
                        with patch("core.formats.pdf.pdf_image_translation.check_page_quality", return_value=shrunk_quality):
                            runner._generate_page_attempts(
                                page,
                                1,
                                root / "translated",
                                root / "candidates",
                                max_attempts,
                                WeightedApiScheduler(1),
                                WeightedApiScheduler(1),
                                model_cfg,
                                None,
                                page_source=str(src_pdf),
                            )
                    else:
                        runner._generate_page_attempts(
                            page,
                            1,
                            root / "translated",
                            root / "candidates",
                            max_attempts,
                            WeightedApiScheduler(1),
                            WeightedApiScheduler(1),
                            model_cfg,
                            None,
                            page_source=str(src_pdf),
                        )
                return client.calls, page

        # 默认 page_retry_attempts=1 -> max_attempts=2：网络错误、空白图、缩图均保持 2 次，不扩成 3 次
        for mode in ("network", "empty", "shrunk"):
            with self.subTest(mode=mode, page_retry_attempts=1):
                calls, _page = _run_case(mode, page_retry_attempts=1)
                self.assertEqual(calls, 2)

        # page_retry_attempts=0 -> max_attempts=1：网络错误、空白图、缩图均保持 1 次
        for mode in ("network", "empty", "shrunk"):
            with self.subTest(mode=mode, page_retry_attempts=0):
                calls, _page = _run_case(mode, page_retry_attempts=0)
                self.assertEqual(calls, 1)

    def _run_mixed_redraw_sequence(
        self,
        *,
        outcomes: list[bytes | Exception],
        rows_by_luma: list[tuple[int, list[dict]]],
        page_retry_attempts: int = 1,
    ) -> tuple[list[dict], PdfPageRecord, list[tuple[str, str]], PdfImageTranslationRunner, Path]:
        size = (1000, 1400)
        src_rows = [
            {"source_text": "Invoice No: 26161008573", "display_box": [100.0, 200.0, 480.0, 230.0]},
            {"source_text": "Weight: 22735 KG", "display_box": [100.0, 320.0, 380.0, 350.0]},
        ]

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src_img = root / "src_p2.png"
        src_img.write_bytes(_solid_page_png(size, (250, 250, 250)))
        src_pdf = root / "invoice.pdf"
        src_pdf.write_bytes(b"%PDF-1.4\n")

        class _SequenceClient:
            def __init__(self) -> None:
                self.calls: list[dict] = []

            def generate_page(self, **kwargs):
                idx = len(self.calls)
                self.calls.append(kwargs)
                item = outcomes[min(idx, len(outcomes) - 1)]
                if isinstance(item, Exception):
                    raise item
                return item

        def fake_ocr(gray, _progress=None, **_kw):
            sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
            luma = gray.getpixel((5, 5))
            if luma >= 248:
                rows = src_rows
            else:
                rows = rows_by_luma[-1][1]
                for threshold, candidate_rows in rows_by_luma:
                    if luma >= threshold:
                        rows = candidate_rows
                        break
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

        settings = AppSettings(target_lang="zh")
        settings.pdf.target_lang = "zh"
        settings.pdf.review_enabled = False
        settings.pdf.page_retry_attempts = page_retry_attempts
        settings.output.use_custom_output_dir = True
        settings.output.custom_output_dir = str(root / "out")
        settings.image_model_role.source_role = SOURCE_INDEPENDENT
        settings.image_model_role.cloud_provider = "custom_openai"
        settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
        settings.image_model_role.cloud_base_url = "https://images.example/v1"

        client = _SequenceClient()
        hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
        runner = PdfImageTranslationRunner(
            [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
        )
        logs: list[tuple[str, str]] = []
        original_log = runner._log
        runner._log = lambda level, message, **kw: (logs.append((level, message)), original_log(level, message, **kw))

        ctx = PageTextCheckContext(
            source_texts=[r["source_text"] for r in src_rows],
            approved_targets=["出口发票", "发票编号：26161008573", "重量：22735 KG"],
            source_boxes=src_rows,
            source_box_page_size=(float(size[0]), float(size[1])),
            has_ocr_source=True,
        )
        key = (str(src_pdf), 2)
        runner._page_text_cache[key] = [("Invoice No: 26161008573", "发票编号：26161008573")]
        runner._page_text_contexts[key] = ctx

        page = PdfPageRecord(
            page_number=2,
            source_image_path=str(src_img),
            file_name="invoice.pdf",
            status="rendered",
            source_width_px=size[0],
            source_height_px=size[1],
            page_width_pt=595,
            page_height_pt=842,
        )
        max_attempts = max_page_generation_attempts(settings.pdf.page_retry_attempts)
        with patch("core.model_roles.get_key", return_value="secret"):
            model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
            runner._generate_page_attempts(
                page,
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
        return client.calls, page, logs, runner, src_pdf

    def test_upstream_failure_does_not_eat_content_redraw_budget_and_keeps_clean_pass(self) -> None:
        size = (1000, 1400)
        img_fail1 = _solid_page_png(size, (244, 244, 244))  # luma 244 -> 2 bad numbers
        img_fail2 = _solid_page_png(size, (238, 242, 238))  # luma 240 -> 1 bad number
        img_pass = _solid_page_png(size, (226, 234, 238))   # luma 232 -> 0 issues

        fail1_rows = [
            {"source_text": "发票编号：88888888", "display_box": [100.0, 200.0, 460.0, 230.0]},
            {"source_text": "重量：99999 KG", "display_box": [100.0, 320.0, 360.0, 350.0]},
        ]
        fail2_rows = [
            {"source_text": "发票编号：26161008573", "display_box": [100.0, 200.0, 480.0, 230.0]},
            {"source_text": "重量：22735 KG", "display_box": [100.0, 320.0, 380.0, 350.0]},
            {"source_text": "999999", "display_box": [600.0, 800.0, 700.0, 830.0]},
        ]
        pass_rows = [
            {"source_text": "发票编号：26161008573", "display_box": [100.0, 200.0, 480.0, 230.0]},
            {"source_text": "重量：22735 KG", "display_box": [100.0, 320.0, 380.0, 350.0]},
        ]
        rows_by_luma = [(243, fail1_rows), (237, fail2_rows), (0, pass_rows)]

        # 场景 A：第 1 次核对未通过 -> 第 2 次上游 502 -> 第 3 次核对通过（默认 page_retry_attempts=1）
        with self.subTest(case="fail_then_502_then_pass"):
            calls, page, logs, _runner, _src_pdf = self._run_mixed_redraw_sequence(
                outcomes=[img_fail1, RuntimeError("upstream 502 bad gateway"), img_pass],
                rows_by_luma=rows_by_luma,
                page_retry_attempts=1,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(page.status, "success")
            self.assertEqual(page.quality_flags, [])
            self.assertTrue(calls[2]["review_feedback"])
            with Image.open(page.translated_image_path) as out_im:
                self.assertEqual(out_im.getpixel((5, 5)), (226, 234, 238))
            messages = [m for _lvl, m in logs]
            self.assertTrue(any("第 1/3 次译图核对未通过" in m for m in messages), messages)
            self.assertTrue(any("第 1 次生成失败（网络重试 1/1）" in m for m in messages), messages)
            self.assertTrue(any("第 2/3 次生成成功" in m for m in messages), messages)
            self.assertFalse(any("2/2 次生成失败" in m for m in messages), messages)

        # 场景 B：第 1 次核对未通过 -> 上游 502 -> 第 2 次核对未通过 -> 第 3 次内容重绘通过并保留
        with self.subTest(case="fail_then_502_then_fail_then_third_content_pass"):
            calls, page, logs, _runner, _src_pdf = self._run_mixed_redraw_sequence(
                outcomes=[img_fail1, RuntimeError("upstream 502 bad gateway"), img_fail2, img_pass],
                rows_by_luma=rows_by_luma,
                page_retry_attempts=1,
            )
            self.assertEqual(len(calls), 4)
            self.assertEqual(page.status, "success")
            self.assertEqual(page.quality_flags, [])
            with Image.open(page.translated_image_path) as out_im:
                self.assertEqual(out_im.getpixel((5, 5)), (226, 234, 238))
            messages = [m for _lvl, m in logs]
            self.assertTrue(any("第 1/3 次译图核对未通过" in m for m in messages), messages)
            self.assertTrue(any("第 1 次生成失败（网络重试 1/1）" in m for m in messages), messages)
            self.assertTrue(any("第 2/3 次译图核对未通过" in m for m in messages), messages)
            self.assertTrue(any("第 3/3 次生成成功" in m for m in messages), messages)
            self.assertFalse(any("2/2 次生成失败" in m for m in messages), messages)

        # 场景 C：空图返回也走网络重试配额，不截断内容重绘
        with self.subTest(case="fail_then_empty_image_then_pass"):
            calls, page, logs, _runner, _src_pdf = self._run_mixed_redraw_sequence(
                outcomes=[img_fail1, b"", img_pass],
                rows_by_luma=rows_by_luma,
                page_retry_attempts=1,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(page.status, "success")
            self.assertEqual(page.quality_flags, [])
            with Image.open(page.translated_image_path) as out_im:
                self.assertEqual(out_im.getpixel((5, 5)), (226, 234, 238))
            messages = [m for _lvl, m in logs]
            self.assertTrue(any("第 1 次自动检查未通过（网络重试 1/1）" in m for m in messages), messages)

    def test_repeated_upstream_failures_stop_at_cap_and_keep_best_content_attempt(self) -> None:
        size = (1000, 1400)
        img_fail_worse = _solid_page_png(size, (244, 244, 244))  # luma 244 -> 2 bad numbers
        img_fail_better = _solid_page_png(size, (238, 242, 238))  # luma 240 -> 1 bad number

        worse_rows = [
            {"source_text": "发票编号：88888888", "display_box": [100.0, 200.0, 460.0, 230.0]},
            {"source_text": "重量：99999 KG", "display_box": [100.0, 320.0, 360.0, 350.0]},
        ]
        better_rows = [
            {"source_text": "发票编号：26161008573", "display_box": [100.0, 200.0, 480.0, 230.0]},
            {"source_text": "重量：22735 KG", "display_box": [100.0, 320.0, 380.0, 350.0]},
            {"source_text": "999999", "display_box": [600.0, 800.0, 700.0, 830.0]},
        ]
        rows_by_luma = [(243, worse_rows), (0, better_rows)]

        # page_retry_attempts=1 -> 上游失败上限 2 次；1 次内容失败 + 2 次上游 502 后停在 3 次并保留第 1 次结果
        with self.subTest(case="one_content_fail_then_repeated_502_default_budget"):
            calls, page, logs, _runner, _src_pdf = self._run_mixed_redraw_sequence(
                outcomes=[img_fail_worse, RuntimeError("upstream 502")],
                rows_by_luma=rows_by_luma,
                page_retry_attempts=1,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(page.status, "success")
            with Image.open(page.translated_image_path) as out_im:
                self.assertEqual(out_im.getpixel((5, 5)), (244, 244, 244))
            messages = [m for _lvl, m in logs]
            self.assertTrue(any("第 1 次生成失败（网络重试 1/1）" in m for m in messages), messages)
            self.assertTrue(any("第 2 次生成失败（网络重试 1/1 已用尽）" in m for m in messages), messages)

        # page_retry_attempts=1 -> 总上限 3 + 1 = 4 次；2 次内容失败 + 2 次上游 502 停在 4 次并择优保留第 2 次结果
        with self.subTest(case="two_content_fails_then_repeated_502_hits_total_cap_4"):
            calls, page, _logs, _runner, _src_pdf = self._run_mixed_redraw_sequence(
                outcomes=[img_fail_worse, img_fail_better, RuntimeError("upstream 502")],
                rows_by_luma=rows_by_luma,
                page_retry_attempts=1,
            )
            self.assertEqual(len(calls), 4)
            self.assertEqual(page.status, "success")
            with Image.open(page.translated_image_path) as out_im:
                self.assertEqual(out_im.getpixel((5, 5)), (238, 242, 238))

        # page_retry_attempts=2 -> 总上限 3 + 2 = 5 次；2 次内容失败 + 3 次上游 502 停在 5 次并择优保留第 2 次结果
        with self.subTest(case="two_content_fails_then_repeated_502_hits_total_cap_5"):
            calls, page, _logs, _runner, _src_pdf = self._run_mixed_redraw_sequence(
                outcomes=[img_fail_worse, img_fail_better, RuntimeError("upstream 502")],
                rows_by_luma=rows_by_luma,
                page_retry_attempts=2,
            )
            self.assertEqual(len(calls), 5)
            self.assertEqual(page.status, "success")
            with Image.open(page.translated_image_path) as out_im:
                self.assertEqual(out_im.getpixel((5, 5)), (238, 242, 238))

        # page_retry_attempts=0 -> 0 次网络重试；1 次内容失败 + 1 次上游 502 停在 2 次并保留第 1 次结果
        with self.subTest(case="zero_network_retries_stops_on_first_502"):
            calls, page, logs, _runner, _src_pdf = self._run_mixed_redraw_sequence(
                outcomes=[img_fail_worse, RuntimeError("upstream 502")],
                rows_by_luma=rows_by_luma,
                page_retry_attempts=0,
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(page.status, "success")
            with Image.open(page.translated_image_path) as out_im:
                self.assertEqual(out_im.getpixel((5, 5)), (244, 244, 244))
            messages = [m for _lvl, m in logs]
            self.assertTrue(any("未开启网络重试" in m for m in messages), messages)


class LayoutCompletenessRedrawSelectionTests(unittest.TestCase):
    """T5: 版面结构完整度检测、分层选版打分与结构纠偏 retry_feedback 集成回归测试（完全虚构发票）。"""

    @staticmethod
    def _build_fictional_invoice_fixture() -> tuple[
        tuple[int, int],
        list[dict],
        list[dict],
        list[dict],
        list[dict],
    ]:
        size = (1400, 1800)
        # 源图：抬头 + 中上部收件人段 + 8 列表格 + 表下毛重汇总行 + 底部页脚联系段
        src_rows = [
            {"source_text": "فاتورة تصدير", "display_box": [560.0, 90.0, 820.0, 126.0], "origin": "ocr", "ocr_score": 0.92},
            {"source_text": "Invoice No: 88421009312", "display_box": [860.0, 160.0, 1220.0, 190.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Commercial Reg: 58529", "display_box": [860.0, 210.0, 1180.0, 240.0], "origin": "ocr", "ocr_score": 0.94},
            # 中上部（band 1: y=360..720）收件人段（2 个长编号/电话 + 地址正文）
            {"source_text": "Consignee: Al-Noor Materials Trading Co.", "display_box": [120.0, 390.0, 680.0, 420.0], "origin": "ocr", "ocr_score": 0.88},
            {"source_text": "Address: Industrial Zone, Gulf City", "display_box": [120.0, 440.0, 600.0, 470.0], "origin": "ocr", "ocr_score": 0.90},
            {"source_text": "Civil ID: 9104827361", "display_box": [120.0, 490.0, 440.0, 520.0], "origin": "ocr", "ocr_score": 0.93},
            {"source_text": "Mobile: 501234567", "display_box": [120.0, 540.0, 460.0, 570.0], "origin": "ocr", "ocr_score": 0.91},
            # 中部（band 2: y=720..1080）8 列表格表头与正文行
            {"source_text": "No", "display_box": [110.0, 760.0, 155.0, 788.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Description", "display_box": [190.0, 760.0, 330.0, 788.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Quantity", "display_box": [390.0, 760.0, 485.0, 788.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Unit", "display_box": [525.0, 760.0, 585.0, 788.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Price", "display_box": [625.0, 760.0, 700.0, 788.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Weight", "display_box": [745.0, 760.0, 835.0, 788.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Origin", "display_box": [875.0, 760.0, 960.0, 788.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Total", "display_box": [1010.0, 760.0, 1100.0, 788.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "1", "display_box": [125.0, 825.0, 140.0, 850.0], "origin": "ocr", "ocr_score": 0.95},
            {"source_text": "Polypropylene Resin", "display_box": [185.0, 825.0, 365.0, 850.0], "origin": "ocr", "ocr_score": 0.93},
            {"source_text": "32 كيس / 48.520 طن", "display_box": [385.0, 825.0, 520.0, 850.0], "origin": "ocr", "ocr_score": 0.90},
            {"source_text": "طن", "display_box": [540.0, 825.0, 575.0, 850.0], "origin": "ocr", "ocr_score": 0.90},
            {"source_text": "50.71 USD", "display_box": [615.0, 825.0, 715.0, 850.0], "origin": "ocr", "ocr_score": 0.94},
            {"source_text": "48520 KG", "display_box": [740.0, 825.0, 845.0, 850.0], "origin": "ocr", "ocr_score": 0.94},
            {"source_text": "Gulf City", "display_box": [875.0, 825.0, 965.0, 850.0], "origin": "ocr", "ocr_score": 0.92},
            {"source_text": "2,460.640 USD", "display_box": [1000.0, 825.0, 1140.0, 850.0], "origin": "ocr", "ocr_score": 0.95},
            # 中下部（band 3: y=1080..1440）汇总行（含本地 OCR 低把握 3 位短噪点 127）
            {"source_text": "Total Qty: 32 127", "display_box": [740.0, 1120.0, 1020.0, 1148.0], "origin": "ocr", "ocr_score": 0.78},
            {"source_text": "Gross Weight: 48.520 ton", "display_box": [740.0, 1170.0, 1080.0, 1198.0], "origin": "ocr", "ocr_score": 0.94},
            # 底部页脚（band 4: y=1440..1800）联系地址、电话与传真
            {"source_text": "P.O.Box 612 Gulf City Industrial Zone", "display_box": [140.0, 1540.0, 680.0, 1568.0], "origin": "ocr", "ocr_score": 0.90},
            {"source_text": "Tel: 31804215", "display_box": [140.0, 1590.0, 420.0, 1618.0], "origin": "ocr", "ocr_score": 0.89},
            {"source_text": "Fax: 31809563", "display_box": [620.0, 1590.0, 880.0, 1618.0], "origin": "ocr", "ocr_score": 0.91},
        ]

        # 候选 1（完整版）：8 列完整 + 收件人完整 + 汇总行完整 + 页脚完整，
        # 但页脚电话和杂项被 OCR 拆出 8 条 extra_number 红标（共 9 红标，多于残缺版的 6 红标）
        complete_noisy_rows = [
            {"source_text": "出口发票", "display_box": [560.0, 90.0, 760.0, 126.0]},
            {"source_text": "发票编号：88421009312", "display_box": [860.0, 160.0, 1220.0, 190.0]},
            {"source_text": "商业登记号：58529", "display_box": [860.0, 210.0, 1160.0, 240.0]},
            {"source_text": "收件人：努尔材料贸易公司", "display_box": [120.0, 390.0, 640.0, 420.0]},
            {"source_text": "地址：工业区，海湾城", "display_box": [120.0, 440.0, 560.0, 470.0]},
            {"source_text": "民事登记号：9104827361", "display_box": [120.0, 490.0, 460.0, 520.0]},
            {"source_text": "手机：501234567", "display_box": [120.0, 540.0, 440.0, 570.0]},
            {"source_text": "序号", "display_box": [110.0, 760.0, 160.0, 788.0]},
            {"source_text": "品名", "display_box": [195.0, 760.0, 280.0, 788.0]},
            {"source_text": "数量", "display_box": [395.0, 760.0, 465.0, 788.0]},
            {"source_text": "单位", "display_box": [525.0, 760.0, 585.0, 788.0]},
            {"source_text": "单价", "display_box": [625.0, 760.0, 695.0, 788.0]},
            {"source_text": "重量", "display_box": [745.0, 760.0, 815.0, 788.0]},
            {"source_text": "原产地", "display_box": [875.0, 760.0, 955.0, 788.0]},
            {"source_text": "合计", "display_box": [1015.0, 760.0, 1085.0, 788.0]},
            {"source_text": "1", "display_box": [125.0, 825.0, 140.0, 850.0]},
            {"source_text": "聚丙烯树脂", "display_box": [185.0, 825.0, 340.0, 850.0]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [385.0, 825.0, 520.0, 850.0]},
            {"source_text": "吨", "display_box": [540.0, 825.0, 575.0, 850.0]},
            {"source_text": "50.71 USD", "display_box": [615.0, 825.0, 715.0, 850.0]},
            {"source_text": "48520 KG", "display_box": [740.0, 825.0, 845.0, 850.0]},
            {"source_text": "海湾城", "display_box": [875.0, 825.0, 950.0, 850.0]},
            {"source_text": "2,460.640 USD", "display_box": [1000.0, 825.0, 1140.0, 850.0]},
            {"source_text": "总数量：32 袋", "display_box": [740.0, 1120.0, 960.0, 1148.0]},
            {"source_text": "毛重：48.520 吨", "display_box": [740.0, 1170.0, 1020.0, 1198.0]},
            {"source_text": "信箱 612 海湾城工业区", "display_box": [140.0, 1540.0, 620.0, 1568.0]},
            {"source_text": "电话：31804215", "display_box": [140.0, 1590.0, 420.0, 1618.0]},
            {"source_text": "传真：31809563", "display_box": [620.0, 1590.0, 860.0, 1618.0]},
            # 页脚/印章边缘 OCR 拆出的 8 条短/拆分 extra_number 红标（版面本身完整）
            {"source_text": "8156", "display_box": [140.0, 1640.0, 200.0, 1664.0]},
            {"source_text": "1601", "display_box": [230.0, 1640.0, 290.0, 1664.0]},
            {"source_text": "2482", "display_box": [320.0, 1640.0, 380.0, 1664.0]},
            {"source_text": "2497", "display_box": [410.0, 1640.0, 470.0, 1664.0]},
            {"source_text": "2764", "display_box": [500.0, 1640.0, 560.0, 1664.0]},
            {"source_text": "5013", "display_box": [590.0, 1640.0, 650.0, 1664.0]},
            {"source_text": "6120", "display_box": [680.0, 1640.0, 740.0, 1664.0]},
            {"source_text": "9710", "display_box": [770.0, 1640.0, 830.0, 1664.0]},
        ]

        # 候选 2（严重残缺版）：缺 Weight 列（仅 7 列）+ 删光收件人段（band 1）+ 删光毛重汇总行 + 删光整个页脚（band 4），
        # 但纯按数字比对只有 6 条缺失红标（少于候选 1 的 8 条 OCR 拆块红标）
        truncated_rows = [
            {"source_text": "出口发票", "display_box": [560.0, 90.0, 760.0, 126.0]},
            {"source_text": "发票编号：88421009312", "display_box": [860.0, 160.0, 1220.0, 190.0]},
            {"source_text": "商业登记号：58529", "display_box": [860.0, 210.0, 1160.0, 240.0]},
            # 收件人段整段缺失（band 1 为空）
            # 表格缺「重量」列（仅 7 列）
            {"source_text": "序号", "display_box": [110.0, 760.0, 160.0, 788.0]},
            {"source_text": "品名", "display_box": [195.0, 760.0, 280.0, 788.0]},
            {"source_text": "数量", "display_box": [395.0, 760.0, 465.0, 788.0]},
            {"source_text": "单位", "display_box": [525.0, 760.0, 585.0, 788.0]},
            {"source_text": "单价", "display_box": [645.0, 760.0, 715.0, 788.0]},
            {"source_text": "原产地", "display_box": [860.0, 760.0, 940.0, 788.0]},
            {"source_text": "合计", "display_box": [1015.0, 760.0, 1085.0, 788.0]},
            {"source_text": "1", "display_box": [125.0, 825.0, 140.0, 850.0]},
            {"source_text": "聚丙烯树脂", "display_box": [185.0, 825.0, 340.0, 850.0]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [385.0, 825.0, 520.0, 850.0]},
            {"source_text": "吨", "display_box": [540.0, 825.0, 575.0, 850.0]},
            {"source_text": "50.71 USD", "display_box": [635.0, 825.0, 735.0, 850.0]},
            {"source_text": "48520 KG", "display_box": [745.0, 825.0, 850.0, 850.0]},
            {"source_text": "海湾城", "display_box": [865.0, 825.0, 940.0, 850.0]},
            {"source_text": "2,460.640 USD", "display_box": [1000.0, 825.0, 1140.0, 850.0]},
            # 毛重汇总行缺失、页脚整段缺失（band 4 为空）
            {"source_text": "总数量：32 袋", "display_box": [740.0, 1120.0, 960.0, 1148.0]},
        ]

        # 干净完整版（0 问题）
        clean_complete_rows = [r for r in complete_noisy_rows if r["display_box"][1] < 1630.0] + [
            {"source_text": "127", "display_box": [970.0, 1120.0, 1015.0, 1148.0]},
        ]
        return size, src_rows, complete_noisy_rows, truncated_rows, clean_complete_rows

    @staticmethod
    def _invoice_png_with_boxes(
        size: tuple[int, int], bg: tuple[int, int, int], rows: list[dict], *, mark_source: bool = False
    ) -> bytes:
        """生成带外框和真实深色正文笔迹的合成发票图（避免纯白底框被 _is_watermark_candidate 误判为水印）。"""
        width, height = size
        im = Image.new("RGB", size, bg)
        draw = ImageDraw.Draw(im)
        mx, my = int(width * 0.04), int(height * 0.03)
        draw.rectangle([mx, my, width - mx, height - my], outline=(24, 24, 24), width=4)
        if mark_source:
            draw.rectangle([4, 4, 24, 24], fill=(10, 10, 10))
        for row in rows:
            x0, y0, x1, y1 = (int(v) for v in row["display_box"])
            mid_y = (y0 + y1) // 2
            draw.rectangle([x0 + 3, max(y0 + 2, mid_y - 4), max(x0 + 6, x1 - 3), min(y1 - 2, mid_y + 4)], fill=(25, 25, 25))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()

    def _run_selection_case(
        self,
        *,
        outcomes: list[bytes],
        rows_by_luma: list[tuple[int, list[dict]]],
        src_rows: list[dict],
        size: tuple[int, int],
        source_texts: list[str] | None = None,
    ) -> tuple[list[dict], PdfPageRecord, list[dict]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_img = root / "src_p2.png"
            src_img.write_bytes(self._invoice_png_with_boxes(size, (250, 250, 250), src_rows, mark_source=True))
            src_pdf = root / "export_invoice.pdf"
            src_pdf.write_bytes(b"%PDF-1.4\n")

            class _SequenceImageClient:
                def __init__(self) -> None:
                    self.calls: list[dict] = []

                def generate_page(self, **kwargs):
                    idx = len(self.calls)
                    self.calls.append(kwargs)
                    return outcomes[min(idx, len(outcomes) - 1)]

            def fake_ocr(gray, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                corner = gray.getpixel((10, 10))
                if isinstance(corner, int) and corner < 50:
                    rows = src_rows
                else:
                    luma = gray.getpixel((5, 5))
                    rows = rows_by_luma[-1][1]
                    for threshold, candidate_rows in rows_by_luma:
                        if luma >= threshold:
                            rows = candidate_rows
                            break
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

            settings = AppSettings(target_lang="zh")
            settings.pdf.target_lang = "zh"
            settings.pdf.review_enabled = False
            settings.output.use_custom_output_dir = True
            settings.output.custom_output_dir = str(root / "out")
            settings.image_model_role.source_role = SOURCE_INDEPENDENT
            settings.image_model_role.cloud_provider = "custom_openai"
            settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
            settings.image_model_role.cloud_base_url = "https://images.example/v1"

            client = _SequenceImageClient()
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            ctx = PageTextCheckContext(
                source_texts=source_texts if source_texts is not None else [r["source_text"] for r in src_rows],
                approved_targets=[
                    "出口发票",
                    "发票编号：88421009312",
                    "商业登记号：58529",
                    "聚丙烯树脂",
                    "毛重：48.520 吨",
                ],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            key = (str(src_pdf), 2)
            runner._page_text_cache[key] = [("Invoice No: 88421009312", "发票编号：88421009312")]
            runner._page_text_contexts[key] = ctx

            page = PdfPageRecord(
                page_number=2,
                source_image_path=str(src_img),
                file_name="export_invoice.pdf",
                status="rendered",
                source_width_px=size[0],
                source_height_px=size[1],
                page_width_pt=595,
                page_height_pt=842,
            )
            with patch("core.model_roles.get_key", return_value="secret"):
                model_cfg = resolve_effective_model_config(settings, ROLE_IMAGE)
                runner._generate_page_attempts(
                    page,
                    2,
                    root / "translated",
                    root / "candidates",
                    2,
                    WeightedApiScheduler(1),
                    WeightedApiScheduler(1),
                    model_cfg,
                    None,
                    page_source=str(src_pdf),
                )

            with Image.open(page.translated_image_path) as chosen_im:
                chosen_rgb = chosen_im.getpixel((5, 5))
            page.__dict__["_test_chosen_rgb"] = chosen_rgb
            reviews = runner.get_record_page_reviews(str(src_pdf))
            return client.calls, page, reviews

    def test_redraw_selection_prefers_complete_layout_over_truncated_page_with_fewer_ocr_splits(self) -> None:
        """T5: 残缺页不能因为红标条数少淘汰完整页，且首次缺列/缺页脚必须发送明确结构修复指令而非短噪点 127。"""
        size, src_rows, complete_noisy_rows, truncated_rows, _clean_rows = self._build_fictional_invoice_fixture()
        # 完整但带 8 条 OCR 拆分红标（luma≈246 -> RGB(244, 248, 244)，高于淡灰水印区间）
        img_complete_noisy = self._invoice_png_with_boxes(size, (244, 248, 244), complete_noisy_rows)
        # 严重残缺但只有 6 条数字缺失红标（luma≈239 -> RGB(240, 238, 238)，高于淡灰水印区间）
        img_truncated = self._invoice_png_with_boxes(size, (240, 238, 238), truncated_rows)
        rows_by_luma = [(243, complete_noisy_rows), (0, truncated_rows)]

        # 1) 候选 1（完整 8 列 + 页脚完整，8 条拆分红标）vs 候选 2（缺列 + 缺收件人 + 缺页脚，仅 6 条缺失红标）
        #    最终必须选中候选 1，严禁逆向淘汰
        with self.subTest(case="complete_candidate_beats_truncated_with_fewer_plain_reds"):
            calls, page, _reviews = self._run_selection_case(
                outcomes=[img_complete_noisy, img_truncated, img_truncated],
                rows_by_luma=rows_by_luma,
                src_rows=src_rows,
                size=size,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(page.status, "success")
            self.assertEqual(
                page.__dict__["_test_chosen_rgb"],
                (244, 248, 244),
                "complete layout candidate must beat truncated page even with more OCR-split extra_number marks",
            )

        # 2) 第 1 次产生缺列/缺页脚/缺收件人时：发往第 2 次的 review_feedback 必须有明确结构修复指令，
        #    且绝不能把本地 OCR 低把握 3 位短噪点 127 注入 Keep these source numbers verbatim
        with self.subTest(case="truncated_attempt1_emits_structural_feedback_without_short_ocr_noise"):
            calls, page, _reviews = self._run_selection_case(
                outcomes=[img_truncated, img_complete_noisy, img_truncated],
                rows_by_luma=rows_by_luma,
                src_rows=src_rows,
                size=size,
            )
            self.assertEqual(len(calls), 3)
            fb_round2 = str(calls[1].get("review_feedback") or "")
            self.assertIn("Weight", fb_round2, fb_round2)
            self.assertIn("column", fb_round2.lower(), fb_round2)
            self.assertIn("footer", fb_round2.lower(), fb_round2)
            self.assertNotIn("127", fb_round2, f"low-confidence short local OCR noise 127 must not be injected: {fb_round2}")
            self.assertEqual(page.__dict__["_test_chosen_rgb"], (244, 248, 244))

        # 3) 3 次重绘全部残缺耗尽后，复核页第 1 条必须置顶红标结构提示，明确告知缺失列或区块
        with self.subTest(case="all_truncated_attempts_pin_structural_alert_at_top_of_review"):
            calls, page, reviews = self._run_selection_case(
                outcomes=[img_truncated, img_truncated, img_truncated],
                rows_by_luma=rows_by_luma,
                src_rows=src_rows,
                size=size,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(len(reviews), 1)
            first_issue = reviews[0]["issues"][0]
            self.assertEqual(first_issue["severity"], "error", first_issue)
            self.assertTrue(
                any(k in str(first_issue.get("dst_text") or "") for k in ("缺少", "缺列", "建议单页重译")),
                f"top review item must be structural completeness alert: {first_issue}",
            )

    def test_normal_complete_page_selection_matches_main_behavior(self) -> None:
        """正常完整页（无缺列/缺区域）早停与按错数择优结果与 main 完全一致。"""
        size, src_rows, complete_noisy_rows, _truncated_rows, clean_complete_rows = self._build_fictional_invoice_fixture()
        img_clean = self._invoice_png_with_boxes(size, (244, 248, 244), clean_complete_rows)
        img_noisy = self._invoice_png_with_boxes(size, (240, 238, 238), complete_noisy_rows)
        calls, page, reviews = self._run_selection_case(
            outcomes=[img_clean, img_noisy],
            rows_by_luma=[(243, clean_complete_rows), (0, complete_noisy_rows)],
            src_rows=src_rows,
            size=size,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(page.status, "success")
        self.assertEqual(page.quality_flags, [])
        self.assertEqual(reviews, [])

    def test_watermarked_6col_missing_consignee_candidate_loses_to_complete_8col_candidate(self) -> None:
        """复现第三次候选第 1 轮第 2 页：源页 8 列表头被水印遮掉 3 列，候选 1 仅 6 列且缺收件人（被侧栏顶替）不得胜出。"""
        from core.formats.pdf.pdf_image_ocr_patch import has_layout_completeness_issues

        size = (1400, 1800)
        src_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [740, 260, 1080, 288]},
            {"source_text": "Commercial Reg: 58529", "display_box": [780, 390, 1080, 418]},
            {"source_text": "9104827361", "display_box": [180, 505, 360, 533]},
            {"source_text": "To: Horizon Polymer Factory", "display_box": [680, 500, 1080, 528]},
            {"source_text": "Civil ID: 2039485761", "display_box": [680, 535, 1040, 563]},
            {"source_text": "Tel: +971 501234567", "display_box": [680, 570, 1020, 598]},
            # 源图 8 列表头仅 5 个清晰（Quantity/Unit/Price 表头被斜水印遮住，数据行 8 列完整）
            {"source_text": "No", "display_box": [110, 640, 150, 666]},
            {"source_text": "Description", "display_box": [220, 640, 340, 666]},
            {"source_text": "Weight", "display_box": [835, 640, 915, 666]},
            {"source_text": "Origin", "display_box": [965, 640, 1045, 666]},
            {"source_text": "Total", "display_box": [1120, 640, 1200, 666]},
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "Polypropylene Resin", "display_box": [175, 705, 420, 730]},
            {"source_text": "32 كيس / 48.520 طن", "display_box": [465, 710, 600, 736]},
            {"source_text": "طن", "display_box": [635, 710, 675, 736]},
            {"source_text": "50.71 USD", "display_box": [710, 710, 805, 736]},
            {"source_text": "48520", "display_box": [845, 706, 910, 730]},
            {"source_text": "KG", "display_box": [860, 736, 895, 756]},
            {"source_text": "Gulf City", "display_box": [965, 710, 1050, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1095, 710, 1230, 736]},
        ]
        # 候选 1（第 1/3 次残缺版）：6 列（5 个清晰表头，缺单位+重量）+ 收件人整段缺失（原位被侧栏编号顶替）
        cand1_6col_rows = [
            {"source_text": "发票编号：88421009312", "display_box": [740, 260, 1080, 288]},
            {"source_text": "商业登记号：58529", "display_box": [780, 390, 1080, 418]},
            {"source_text": "409/26/12 : 参考编号", "display_box": [680, 505, 1060, 533]},
            {"source_text": "770219405 : 发票编号", "display_box": [740, 540, 1080, 568]},
            {"source_text": "序号", "display_box": [100, 640, 155, 666]},
            {"source_text": "品名", "display_box": [230, 640, 305, 666]},
            {"source_text": "单价", "display_box": [700, 640, 775, 666]},
            {"source_text": "产地", "display_box": [910, 640, 985, 666]},
            {"source_text": "总计", "display_box": [1110, 640, 1190, 666]},
            {"source_text": "1", "display_box": [118, 710, 134, 734]},
            {"source_text": "聚丙烯树脂", "display_box": [185, 710, 360, 736]},
            {"source_text": "2,460.640", "display_box": [475, 706, 610, 730]},
            {"source_text": "58529", "display_box": [705, 706, 775, 730]},
            {"source_text": "海湾城", "display_box": [915, 710, 985, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1090, 710, 1225, 736]},
        ]
        # 候选 2（完整 8 列 + 收件人完整，但带多条 OCR 拆分 extra_number 红标）
        cand2_complete_rows = [
            {"source_text": "发票编号：88421009312", "display_box": [740, 260, 1080, 288]},
            {"source_text": "商业登记号：58529", "display_box": [780, 390, 1080, 418]},
            {"source_text": "9104827361", "display_box": [180, 505, 360, 533]},
            {"source_text": "收件人：地平线聚合物工厂", "display_box": [680, 500, 1080, 528]},
            {"source_text": "民事登记号：2039485761", "display_box": [680, 535, 1040, 563]},
            {"source_text": "电话：+971 501234567", "display_box": [680, 570, 1020, 598]},
            {"source_text": "序号", "display_box": [110, 640, 155, 666]},
            {"source_text": "品名", "display_box": [220, 640, 290, 666]},
            {"source_text": "重量", "display_box": [835, 640, 910, 666]},
            {"source_text": "产地", "display_box": [965, 640, 1040, 666]},
            {"source_text": "总计", "display_box": [1120, 640, 1190, 666]},
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "聚丙烯树脂", "display_box": [175, 705, 420, 730]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [465, 710, 600, 736]},
            {"source_text": "吨", "display_box": [635, 710, 675, 736]},
            {"source_text": "50.71 USD", "display_box": [710, 710, 805, 736]},
            {"source_text": "48520", "display_box": [845, 706, 910, 730]},
            {"source_text": "KG", "display_box": [860, 736, 895, 756]},
            {"source_text": "海湾城", "display_box": [965, 710, 1050, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1095, 710, 1230, 736]},
            {"source_text": "7001 7002 7003 7004 7005 7006 7007 7008 7009", "display_box": [140, 1460, 900, 1490]},
        ]
        ctx = PageTextCheckContext(
            source_texts=[r["source_text"] for r in src_rows],
            approved_targets=["出口发票", "总计"],
            source_boxes=src_rows,
            source_box_page_size=(float(size[0]), float(size[1])),
            has_ocr_source=True,
        )
        self.assertTrue(has_layout_completeness_issues(cand1_6col_rows, size, ctx))
        self.assertFalse(has_layout_completeness_issues(cand2_complete_rows, size, ctx))

        img_cand1 = self._invoice_png_with_boxes(size, (240, 238, 238), cand1_6col_rows)
        img_cand2 = self._invoice_png_with_boxes(size, (244, 248, 244), cand2_complete_rows)
        calls, page, _reviews = self._run_selection_case(
            outcomes=[img_cand1, img_cand2, img_cand1],
            rows_by_luma=[(243, cand2_complete_rows), (0, cand1_6col_rows)],
            src_rows=src_rows,
            size=size,
        )
        self.assertEqual(len(calls), 3)
        fb_round2 = str(calls[1].get("review_feedback") or "")
        self.assertIn("8 table columns", fb_round2, fb_round2)
        self.assertIn("Weight", fb_round2, fb_round2)
        self.assertIn("consignee", fb_round2.lower(), fb_round2)
        self.assertEqual(
            page.__dict__["_test_chosen_rgb"],
            (244, 248, 244),
            "complete 8-column candidate must beat 6-column + missing-consignee candidate",
        )

    def test_7col_duplicate_header_missing_two_columns_loses_to_complete_8col_candidate(self) -> None:
        """I1(a) 端到端选版：7 列重复表头（「数量」重复）+ 缺单位/重量 + 错列的候选不得胜过完整 8 列候选。"""
        from core.formats.pdf.pdf_image_ocr_patch import has_layout_completeness_issues

        size = (1400, 1800)
        src_rows = [
            {"source_text": "Invoice No: 88421009312", "display_box": [740, 260, 1080, 288]},
            {"source_text": "No", "display_box": [110, 640, 150, 666]},
            {"source_text": "Description", "display_box": [220, 640, 340, 666]},
            {"source_text": "Quantity", "display_box": [455, 640, 540, 666]},
            # Unit 表头被水印遮挡，正文紧邻 Quantity（间距 10px）
            {"source_text": "Price", "display_box": [685, 640, 755, 666]},
            {"source_text": "Weight", "display_box": [835, 640, 915, 666]},
            {"source_text": "Origin", "display_box": [965, 640, 1045, 666]},
            {"source_text": "Total", "display_box": [1120, 640, 1200, 666]},
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "Polypropylene Resin", "display_box": [175, 705, 410, 730]},
            {"source_text": "32 كيس / 48.520 طن", "display_box": [430, 710, 585, 736]},
            {"source_text": "طن", "display_box": [595, 710, 635, 736]},
            {"source_text": "50.71 USD", "display_box": [665, 710, 765, 736]},
            {"source_text": "48520 KG", "display_box": [830, 710, 925, 736]},
            {"source_text": "Gulf City", "display_box": [960, 710, 1055, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1095, 710, 1230, 736]},
        ]
        # 候选 1（残缺 7 列）：表头「序号|货物描述|提量|数量|单价|产地|总计」，缺单位与重量，丢 48520 KG，但普通数字红标较少
        cand_7col_bad = [
            {"source_text": "发票编号：88421009312", "display_box": [740, 260, 1080, 288]},
            {"source_text": "序号", "display_box": [110, 640, 155, 666]},
            {"source_text": "货物描述", "display_box": [220, 640, 340, 666]},
            {"source_text": "提量", "display_box": [460, 640, 520, 666]},
            {"source_text": "数量", "display_box": [600, 640, 665, 666]},
            {"source_text": "单价", "display_box": [745, 640, 810, 666]},
            {"source_text": "产地", "display_box": [910, 640, 975, 666]},
            {"source_text": "总计", "display_box": [1110, 640, 1190, 666]},
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "聚丙烯树脂", "display_box": [200, 710, 360, 736]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [430, 710, 565, 736]},
            {"source_text": "64 USD", "display_box": [595, 710, 675, 736]},
            {"source_text": "海湾城", "display_box": [740, 710, 820, 736]},
            {"source_text": "城", "display_box": [930, 710, 955, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1090, 710, 1225, 736]},
        ]
        # 候选 2（完整 8 列）：结构全齐，但带 8 条 OCR 拆分短数字红标
        cand_8col_complete = [
            {"source_text": "发票编号：88421009312", "display_box": [740, 260, 1080, 288]},
            {"source_text": "序号", "display_box": [110, 640, 155, 666]},
            {"source_text": "货物描述", "display_box": [220, 640, 340, 666]},
            {"source_text": "数量", "display_box": [455, 640, 535, 666]},
            {"source_text": "单位", "display_box": [590, 640, 645, 666]},
            {"source_text": "单价", "display_box": [685, 640, 755, 666]},
            {"source_text": "重量", "display_box": [835, 640, 910, 666]},
            {"source_text": "产地", "display_box": [965, 640, 1040, 666]},
            {"source_text": "总计", "display_box": [1120, 640, 1190, 666]},
            {"source_text": "1", "display_box": [122, 710, 138, 734]},
            {"source_text": "聚丙烯树脂", "display_box": [175, 705, 410, 730]},
            {"source_text": "32 袋 / 48.520 吨", "display_box": [430, 710, 585, 736]},
            {"source_text": "吨", "display_box": [600, 710, 635, 736]},
            {"source_text": "50.71 USD", "display_box": [665, 710, 765, 736]},
            {"source_text": "48520 KG", "display_box": [830, 710, 925, 736]},
            {"source_text": "海湾城", "display_box": [960, 710, 1055, 736]},
            {"source_text": "2,460.640 USD", "display_box": [1095, 710, 1230, 736]},
            {"source_text": "7001 7002 7003 7004 7005 7006 7007 7008", "display_box": [140, 1460, 900, 1490]},
        ]
        ctx = PageTextCheckContext(
            source_texts=[r["source_text"] for r in src_rows],
            approved_targets=["出口发票", "总计"],
            source_boxes=src_rows,
            source_box_page_size=(float(size[0]), float(size[1])),
            has_ocr_source=True,
        )
        self.assertTrue(has_layout_completeness_issues(cand_7col_bad, size, ctx))
        self.assertFalse(has_layout_completeness_issues(cand_8col_complete, size, ctx))

        img_bad = self._invoice_png_with_boxes(size, (240, 238, 238), cand_7col_bad)
        img_good = self._invoice_png_with_boxes(size, (244, 248, 244), cand_8col_complete)
        calls, page, _reviews = self._run_selection_case(
            outcomes=[img_bad, img_good, img_bad],
            rows_by_luma=[(243, cand_8col_complete), (0, cand_7col_bad)],
            src_rows=src_rows,
            size=size,
        )
        self.assertEqual(len(calls), 3)
        self.assertEqual(
            page.__dict__["_test_chosen_rgb"],
            (244, 248, 244),
            "complete 8-column candidate must beat 7-column garbled/missing-weight candidate",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
