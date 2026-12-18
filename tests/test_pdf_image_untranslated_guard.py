"""图像重绘「整页未翻译」硬拦截与选版回归测试（完全虚构发票与纯数字夹具）。"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from core.api_scheduler import WeightedApiScheduler
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext
from core.formats.pdf.pdf_image_translation import (
    PdfImageTranslationRunner,
    PdfPageRecord,
)
from core.formats.pdf.pdf_vector import InplaceHooks
from core.model_roles import ROLE_IMAGE, SOURCE_INDEPENDENT, resolve_effective_model_config
from settings import AppSettings

_EXPECTED_UNTRANSLATED_NOTICE = "本页模型未完成翻译，请单页重译"


def _draw_fictional_page_png(
    size: tuple[int, int],
    bg: tuple[int, int, int],
    rows: list[dict],
    *,
    tag_pixel: tuple[int, int, int] | None = None,
    border_inset: int = 40,
) -> bytes:
    """绘制完全虚构的合成页面图（像素清晰、无客户数据）。"""
    width, height = size
    im = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(im)
    draw.rectangle(
        [border_inset, border_inset, width - border_inset, height - border_inset],
        outline=(30, 30, 30),
        width=4,
    )
    font = ImageFont.load_default(20)
    for row in rows:
        bx0, by0, bx1, by1 = row["display_box"]
        draw.rectangle([bx0, by0, bx1, by1], fill=(45, 45, 45))
        ascii_label = "".join(ch if 32 <= ord(ch) < 127 else "#" for ch in str(row["source_text"]))[:26]
        if ascii_label:
            draw.text((bx0 + 4, max(0, by0 - 2)), ascii_label, fill=(230, 230, 230), font=font)
    if tag_pixel is not None:
        draw.rectangle([0, 0, 14, 14], fill=tag_pixel)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _build_fictional_ar_en_invoice_fixture() -> tuple[
    tuple[int, int], list[dict], list[dict], list[dict], list[dict]
]:
    """构造完全虚构的阿/英出口发票及对应中文译页（正常完整、带结构残缺、未译原页）。"""
    size = (1200, 1600)
    src_rows = [
        {"source_text": "AL-NOOR MATERIALS TRADING CO.", "display_box": [80, 90, 560, 122]},
        {"source_text": "Export Invoice - فاتورة تصدير", "display_box": [420, 170, 780, 204]},
        {"source_text": "Invoice No: 88421009312", "display_box": [720, 240, 1060, 270]},
        {"source_text": "Commercial Reg: 58529", "display_box": [720, 285, 1040, 315]},
        {"source_text": "To: Horizon Polymer Factory", "display_box": [120, 360, 560, 390]},
        {"source_text": "Civil ID: 2039485761", "display_box": [120, 405, 460, 435]},
        {"source_text": "Tel: +971 501234567", "display_box": [120, 450, 460, 480]},
        {"source_text": "No", "display_box": [90, 560, 130, 588]},
        {"source_text": "Description", "display_box": [170, 560, 330, 588]},
        {"source_text": "Quantity", "display_box": [390, 560, 495, 588]},
        {"source_text": "Unit", "display_box": [530, 560, 595, 588]},
        {"source_text": "Price", "display_box": [635, 560, 715, 588]},
        {"source_text": "Weight", "display_box": [760, 560, 850, 588]},
        {"source_text": "Origin", "display_box": [890, 560, 975, 588]},
        {"source_text": "Total", "display_box": [1020, 560, 1110, 588]},
        {"source_text": "1", "display_box": [102, 625, 122, 650]},
        {"source_text": "Polypropylene Resin Grade A", "display_box": [165, 625, 370, 652]},
        {"source_text": "32 كيس / 48.520 طن", "display_box": [390, 625, 515, 652]},
        {"source_text": "طن", "display_box": [545, 625, 580, 652]},
        {"source_text": "50.71 USD", "display_box": [625, 625, 730, 652]},
        {"source_text": "48520 KG", "display_box": [755, 625, 860, 652]},
        {"source_text": "Gulf City", "display_box": [888, 625, 980, 652]},
        {"source_text": "2,460.640 USD", "display_box": [1005, 625, 1125, 652]},
        {"source_text": "Total Quantity: 32 bags", "display_box": [620, 770, 960, 798]},
        {"source_text": "Gross Weight: 48.520 ton", "display_box": [620, 815, 960, 843]},
        {"source_text": "P.O.Box 612 Gulf City Industrial Area", "display_box": [120, 1410, 620, 1438]},
        {"source_text": "Tel: 31804215 - Fax: 31809563", "display_box": [120, 1455, 580, 1483]},
    ]

    clean_zh_rows = [
        {"source_text": "努尔材料贸易公司", "display_box": [80, 90, 420, 122]},
        {"source_text": "出口发票", "display_box": [480, 170, 640, 204]},
        {"source_text": "发票编号：88421009312", "display_box": [720, 240, 1060, 270]},
        {"source_text": "商业登记号：58529", "display_box": [720, 285, 1020, 315]},
        {"source_text": "收件人：地平线聚合物工厂", "display_box": [120, 360, 560, 390]},
        {"source_text": "民事登记号：2039485761", "display_box": [120, 405, 480, 435]},
        {"source_text": "电话：+971 501234567", "display_box": [120, 450, 460, 480]},
        {"source_text": "序号", "display_box": [90, 560, 140, 588]},
        {"source_text": "品名", "display_box": [180, 560, 260, 588]},
        {"source_text": "数量", "display_box": [395, 560, 465, 588]},
        {"source_text": "单位", "display_box": [530, 560, 595, 588]},
        {"source_text": "单价", "display_box": [635, 560, 705, 588]},
        {"source_text": "重量", "display_box": [765, 560, 835, 588]},
        {"source_text": "原产地", "display_box": [890, 560, 975, 588]},
        {"source_text": "合计", "display_box": [1025, 560, 1095, 588]},
        {"source_text": "1", "display_box": [102, 625, 122, 650]},
        {"source_text": "A级聚丙烯树脂", "display_box": [165, 625, 360, 652]},
        {"source_text": "32 袋 / 48.520 吨", "display_box": [390, 625, 515, 652]},
        {"source_text": "吨", "display_box": [545, 625, 580, 652]},
        {"source_text": "50.71 USD", "display_box": [625, 625, 730, 652]},
        {"source_text": "48520 KG", "display_box": [755, 625, 860, 652]},
        {"source_text": "海湾城", "display_box": [892, 625, 972, 652]},
        {"source_text": "2,460.640 USD", "display_box": [1005, 625, 1125, 652]},
        {"source_text": "总数量：32 袋", "display_box": [620, 770, 880, 798]},
        {"source_text": "毛重：48.520 吨", "display_box": [620, 815, 900, 843]},
        {"source_text": "信箱 612 海湾城工业区", "display_box": [120, 1410, 520, 1438]},
        {"source_text": "电话：31804215 - 传真：31809563", "display_box": [120, 1455, 580, 1483]},
    ]

    # 已译成中文但存在结构残缺（缺收件人段 + 缺页脚 + 少重量列），还原反馈 #43 第 1/3 次候选
    truncated_zh_rows = [
        r
        for r in clean_zh_rows
        if not any(
            kw in r["source_text"]
            for kw in ("收件人", "民事登记号", "501234567", "重量", "信箱", "31804215")
        )
    ]

    # 原样未翻译但带 1 处轻微 OCR 差异（还原第 2/3 次未译原页：0 结构缺陷、红标极少）
    untranslated_minor_diff_rows = [
        {**r, "source_text": "Commercial Reg: 58528"} if "58529" in r["source_text"] else dict(r)
        for r in src_rows
    ]
    return size, src_rows, clean_zh_rows, truncated_zh_rows, untranslated_minor_diff_rows


class UntranslatedRedrawGuardTests(unittest.TestCase):
    def _run_page_attempts(
        self,
        *,
        size: tuple[int, int],
        src_bytes: bytes,
        outcomes: list[bytes],
        src_rows: list[dict],
        rows_by_tag_r: list[tuple[int, list[dict]]],
        target_lang: str = "zh",
        approved_targets: list[str] | None = None,
        pre_read_issues: list[str] | None = None,
        use_ocr: bool = True,
    ) -> tuple[list[dict], PdfPageRecord, list[dict], list[tuple[str, str]], tuple[int, int, int]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_img = root / "src_p2.png"
            src_img.write_bytes(src_bytes)
            src_pdf = root / "fictional_export.pdf"
            src_pdf.write_bytes(b"%PDF-1.4\n")

            class _SeqClient:
                def __init__(self) -> None:
                    self.calls: list[dict] = []

                def generate_page(self, **kwargs):
                    idx = len(self.calls)
                    self.calls.append(kwargs)
                    return outcomes[min(idx, len(outcomes) - 1)]

            def fake_ocr(gray, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                probe = int(gray.getpixel((5, 5)))
                rows = rows_by_tag_r[-1][1]
                for threshold, cand_rows in rows_by_tag_r:
                    if probe >= threshold:
                        rows = cand_rows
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

            settings = AppSettings(target_lang=target_lang)
            settings.pdf.target_lang = target_lang
            settings.pdf.review_enabled = False
            settings.output.use_custom_output_dir = True
            settings.output.custom_output_dir = str(root / "out")
            settings.image_model_role.source_role = SOURCE_INDEPENDENT
            settings.image_model_role.cloud_provider = "custom_openai"
            settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
            settings.image_model_role.cloud_base_url = "https://images.example/v1"

            client = _SeqClient()
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=fake_ocr if use_ocr else None)
            runner = PdfImageTranslationRunner(
                [], settings, source_root=root, image_client=client, task_logger_enabled=False, page_text_hooks=hooks
            )
            logs: list[tuple[str, str]] = []
            orig_log = runner._log
            runner._log = lambda level, msg, **kw: (logs.append((level, msg)), orig_log(level, msg, **kw))

            ctx = PageTextCheckContext(
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=list(approved_targets) if approved_targets is not None else [],
                pre_read_issues=list(pre_read_issues or ()),
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            key = (str(src_pdf), 2)
            runner._page_text_cache[key] = [("Export Invoice", "出口发票")]
            runner._page_text_contexts[key] = ctx

            page = PdfPageRecord(
                page_number=2,
                source_image_path=str(src_img),
                file_name="fictional_export.pdf",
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

            with Image.open(page.translated_image_path) as out_im:
                chosen_tag = out_im.convert("RGB").getpixel((5, 5))
            reviews = runner.get_record_page_reviews(str(src_pdf))
            return client.calls, page, reviews, logs, chosen_tag

    def test_a_untranslated_source_copy_is_blocked_and_never_beats_translated_candidate(self) -> None:
        """(a) 译图 = 原图（未翻译）必须被拦截，哪怕结构完整且错误数更少，也绝不能击败已译候选。"""
        size, src_rows, clean_zh_rows, truncated_zh_rows, untranslated_diff_rows = (
            _build_fictional_ar_en_invoice_fixture()
        )
        # 源图（tag luma = 250），未译原图直接复用源图字节
        src_bytes = _draw_fictional_page_png(size, (250, 250, 250), src_rows, tag_pixel=(250, 250, 250))
        # 已译中文但结构残缺的候选（tag luma = 220）
        img_truncated_zh = _draw_fictional_page_png(
            size, (246, 248, 246), truncated_zh_rows, tag_pixel=(220, 220, 220)
        )
        # 已译中文完整无错候选（tag luma = 180）
        img_clean_zh = _draw_fictional_page_png(size, (244, 246, 248), clean_zh_rows, tag_pixel=(180, 180, 180))
        # 像素与原图明显不同但依然全页未译（0 个中文字符，tag luma = 140）
        img_rerendered_untranslated = _draw_fictional_page_png(
            size, (235, 232, 225), src_rows, tag_pixel=(140, 140, 140), border_inset=60
        )
        approved = ["出口发票", "发票编号：88421009312", "商业登记号：58529", "A级聚丙烯树脂", "毛重：48.520 吨"]

        # 子场景 a1：复现反馈 #43 第 1 轮第 2 页 —— 候选 1 译成中文但缺列/缺收件人/缺页脚，
        # 候选 2 直接原样返回未翻译原页（0 结构缺陷且数字几乎全对）-> 候选 2 绝不能胜出！
        with self.subTest(case="untranslated_copy_never_beats_translated_even_with_layout_defects"):
            calls, page, _reviews, _logs, chosen_tag = self._run_page_attempts(
                size=size,
                src_bytes=src_bytes,
                outcomes=[img_truncated_zh, src_bytes, img_truncated_zh],
                src_rows=src_rows,
                rows_by_tag_r=[(240, untranslated_diff_rows), (200, truncated_zh_rows), (0, clean_zh_rows)],
                approved_targets=approved,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(page.status, "success")
            self.assertEqual(
                chosen_tag,
                (220, 220, 220),
                "translated candidate must beat untranslated copy even when translated candidate has layout defects",
            )

        # 子场景 a2：第 1 次就原样返回未翻译原图（0 数字差异）-> 绝不能早停交付，必须重绘并选中第 2 次中文译图
        with self.subTest(case="identical_untranslated_attempt1_must_not_early_stop"):
            calls, page, reviews, _logs, chosen_tag = self._run_page_attempts(
                size=size,
                src_bytes=src_bytes,
                outcomes=[src_bytes, img_clean_zh],
                src_rows=src_rows,
                rows_by_tag_r=[(240, src_rows), (0, clean_zh_rows)],
                approved_targets=approved,
            )
            self.assertEqual(len(calls), 2, "untranslated attempt 1 must trigger redraw rather than early-stopping")
            self.assertEqual(chosen_tag, (180, 180, 180))
            self.assertEqual(reviews, [])

        # 子场景 a3：译图像素不同但依然未译成目标语言（0 中文字符）-> 目标语占比硬拦截必须触发重绘
        with self.subTest(case="visually_different_but_zero_target_script_is_blocked"):
            calls, _page, reviews, _logs, chosen_tag = self._run_page_attempts(
                size=size,
                src_bytes=src_bytes,
                outcomes=[img_rerendered_untranslated, img_clean_zh],
                src_rows=src_rows,
                rows_by_tag_r=[(240, src_rows), (160, clean_zh_rows), (0, src_rows)],
                approved_targets=approved,
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(chosen_tag, (180, 180, 180))
            self.assertEqual(reviews, [])

    def test_b_normal_translated_page_and_same_language_page_never_false_positive(self) -> None:
        """(b) 正常翻译的页面及源/目标同语种页面不误报。"""
        size, src_rows, clean_zh_rows, _trunc, _diff = _build_fictional_ar_en_invoice_fixture()
        src_bytes = _draw_fictional_page_png(size, (250, 250, 250), src_rows, tag_pixel=(250, 250, 250))
        img_clean_zh = _draw_fictional_page_png(size, (246, 248, 246), clean_zh_rows, tag_pixel=(180, 180, 180))
        approved = ["出口发票", "发票编号：88421009312", "商业登记号：58529", "A级聚丙烯树脂", "毛重：48.520 吨"]

        with self.subTest(case="normal_translated_zh_page"):
            calls, page, reviews, logs, chosen_tag = self._run_page_attempts(
                size=size,
                src_bytes=src_bytes,
                outcomes=[img_clean_zh],
                src_rows=src_rows,
                rows_by_tag_r=[(240, src_rows), (0, clean_zh_rows)],
                approved_targets=approved,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(page.quality_flags, [])
            self.assertEqual(reviews, [])
            self.assertEqual(chosen_tag, (180, 180, 180))
            self.assertFalse(any(_EXPECTED_UNTRANSLATED_NOTICE in msg for _lvl, msg in logs))

        with self.subTest(case="same_language_zh_to_zh_no_false_positive"):
            zh_src_bytes = _draw_fictional_page_png(size, (250, 250, 250), clean_zh_rows, tag_pixel=(250, 250, 250))
            calls, page, reviews, logs, _tag = self._run_page_attempts(
                size=size,
                src_bytes=zh_src_bytes,
                outcomes=[zh_src_bytes],
                src_rows=clean_zh_rows,
                rows_by_tag_r=[(0, clean_zh_rows)],
                target_lang="zh",
                approved_targets=[r["source_text"] for r in clean_zh_rows],
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(page.quality_flags, [])
            self.assertEqual(reviews, [])
            self.assertFalse(any(_EXPECTED_UNTRANSLATED_NOTICE in msg for _lvl, msg in logs))

    def test_c_all_three_attempts_untranslated_pins_top_review_notice_and_logs_warning(self) -> None:
        """(c) 三次都未翻译时，复核页顶部必须有醒目提示「本页模型未完成翻译，请单页重译」且日志打 WARNING。"""
        size, src_rows, _clean_zh, _trunc, _diff = _build_fictional_ar_en_invoice_fixture()
        src_bytes = _draw_fictional_page_png(size, (250, 250, 250), src_rows, tag_pixel=(250, 250, 250))
        approved = ["出口发票", "发票编号：88421009312", "商业登记号：58529", "A级聚丙烯树脂", "毛重：48.520 吨"]
        watermark_warn = "视觉预读未成功已退回本地文字识别，水印遮挡处数字可能不准，请人工核对"

        calls, page, reviews, logs, _chosen_tag = self._run_page_attempts(
            size=size,
            src_bytes=src_bytes,
            outcomes=[src_bytes, src_bytes, src_bytes],
            src_rows=src_rows,
            rows_by_tag_r=[(0, src_rows)],
            approved_targets=approved,
            pre_read_issues=[watermark_warn],
        )
        self.assertEqual(len(calls), 3)
        self.assertIn("untranslated_page", page.quality_flags)
        self.assertEqual(len(reviews), 1, "all-untranslated page must produce a review page")
        first_issue = reviews[0]["issues"][0]
        self.assertEqual(first_issue["severity"], "error", first_issue)
        self.assertEqual(first_issue["dst_text"], _EXPECTED_UNTRANSLATED_NOTICE, first_issue)
        self.assertTrue(
            any(lvl == "WARN" and _EXPECTED_UNTRANSLATED_NOTICE in msg for lvl, msg in logs),
            f"expected WARN log with untranslated notice, got: {logs}",
        )

    def test_d_pure_numeric_page_never_false_positives(self) -> None:
        """(d) 纯数字与短单位/编号页不误报，即便译图与原图相同且无中文字符也不拦截。"""
        size = (1200, 1600)
        numeric_rows = [
            {"source_text": "88421009312", "display_box": [120, 200, 380, 230]},
            {"source_text": "58529", "display_box": [120, 260, 260, 290]},
            {"source_text": "10/12/2026", "display_box": [620, 200, 820, 230]},
            {"source_text": "32 / 48.520", "display_box": [120, 420, 340, 450]},
            {"source_text": "48520 KG", "display_box": [420, 420, 600, 450]},
            {"source_text": "2,460.640 USD", "display_box": [680, 420, 920, 450]},
            {"source_text": "+971 501234567", "display_box": [120, 620, 400, 650]},
            {"source_text": "31804215 - 31809563", "display_box": [120, 1380, 480, 1410]},
        ]
        src_bytes = _draw_fictional_page_png(size, (250, 250, 250), numeric_rows, tag_pixel=(250, 250, 250))

        calls, page, reviews, logs, _tag = self._run_page_attempts(
            size=size,
            src_bytes=src_bytes,
            outcomes=[src_bytes],
            src_rows=numeric_rows,
            rows_by_tag_r=[(0, numeric_rows)],
            approved_targets=[r["source_text"] for r in numeric_rows],
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(page.quality_flags, [])
        self.assertEqual(reviews, [])
        self.assertFalse(any(_EXPECTED_UNTRANSLATED_NOTICE in msg for _lvl, msg in logs))

    def test_e_no_ocr_pixel_similarity_guard_and_review_page_pdf_rendering(self) -> None:
        """无本地 OCR 时仅靠像素差也能拦住原样未译页，且生成的 PDF 复核页明确渲染置顶提示。"""
        from core.formats.pdf.pdf_component import require_fitz
        from core.formats.pdf.pdf_review_page import build_review_page

        size, src_rows, clean_zh_rows, _trunc, _diff = _build_fictional_ar_en_invoice_fixture()
        src_bytes = _draw_fictional_page_png(size, (250, 250, 250), src_rows, tag_pixel=(250, 250, 250))
        approved = ["出口发票", "发票编号：88421009312", "商业登记号：58529", "A级聚丙烯树脂", "毛重：48.520 吨"]

        # 1) 无 OCR（use_ocr=False）且三次原样返回未译原图 -> 靠像素相似度拦截 3 次、置顶提示、打 WARNING
        calls, page, reviews, logs, _tag = self._run_page_attempts(
            size=size,
            src_bytes=src_bytes,
            outcomes=[src_bytes, src_bytes, src_bytes],
            src_rows=src_rows,
            rows_by_tag_r=[(0, src_rows)],
            approved_targets=approved,
            use_ocr=False,
        )
        self.assertEqual(len(calls), 3)
        self.assertIn("untranslated_page", page.quality_flags)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["issues"][0]["dst_text"], _EXPECTED_UNTRANSLATED_NOTICE)
        self.assertTrue(any(lvl == "WARN" and _EXPECTED_UNTRANSLATED_NOTICE in msg for lvl, msg in logs))

        # 2) 用 PyMuPDF 实际渲染复核页，验证 PDF 文本包含醒目提示语
        fitz = require_fitz()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s_path = root / "src.png"
            d_path = root / "dst.png"
            s_path.write_bytes(src_bytes)
            d_path.write_bytes(src_bytes)
            review_dict = dict(reviews[0], src_image=str(s_path), dst_image=str(d_path))
            doc = fitz.open()
            try:
                doc.new_page(width=595, height=842)
                build_review_page(doc, 1, review_dict, "翻译参数 → PDF → 图像翻译页附复核页")
                self.assertGreaterEqual(len(doc), 2)
                review_text = doc[1].get_text()
                self.assertIn(_EXPECTED_UNTRANSLATED_NOTICE, review_text)
            finally:
                doc.close()

        # 3) 源/译图片明显不同（正常重绘中文）且无 OCR 时，像素差大不误报
        shifted_zh_rows = [
            {**r, "display_box": [r["display_box"][0] + 20, r["display_box"][1] + 20, r["display_box"][2] + 20, r["display_box"][3] + 20]}
            for r in clean_zh_rows
        ]
        img_diff_zh = _draw_fictional_page_png(size, (220, 224, 228), shifted_zh_rows, tag_pixel=(180, 180, 180))
        calls2, page2, reviews2, _logs2, _tag2 = self._run_page_attempts(
            size=size,
            src_bytes=src_bytes,
            outcomes=[img_diff_zh],
            src_rows=src_rows,
            rows_by_tag_r=[(0, clean_zh_rows)],
            approved_targets=approved,
            use_ocr=False,
        )
        self.assertEqual(len(calls2), 1)
        self.assertEqual(page2.quality_flags, [])
        self.assertEqual(reviews2, [])


class UntranslatedDetectorAndRankScoreUnitTests(unittest.TestCase):
    def test_candidate_rank_score_untranslated_always_loses_to_translated(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import (
            OcrPatchResult,
            ReviewSpot,
            UNTRANSLATED_PAGE_REVIEW_SRC_TEXT,
            UNTRANSLATED_PAGE_REVIEW_TEXT,
            UNTRANSLATED_PAGE_SPOT_KIND,
            candidate_rank_score,
        )

        # 已译候选：2 处严重结构缺失 + 15 条红标
        translated_bad = OcrPatchResult(
            applied=True,
            review_spots=[
                ReviewSpot("表格结构", "缺列，建议单页重译", "缺列", kind="missing_table_column", severity="error"),
                ReviewSpot("页脚区域", "缺失页脚，建议单页重译", "缺页脚", kind="missing_page_region", severity="error"),
                *(ReviewSpot(f"8800{i}", "（缺失）", "缺失", kind="missing_number", severity="error") for i in range(15)),
            ],
            review_issues=[{"id": i + 1, "severity": "error"} for i in range(17)],
        )
        # 未译候选：仅 1 条未翻译红标，0 结构缺失、0 数字缺失
        untranslated = OcrPatchResult(
            applied=True,
            review_spots=[
                ReviewSpot(
                    UNTRANSLATED_PAGE_REVIEW_SRC_TEXT,
                    UNTRANSLATED_PAGE_REVIEW_TEXT,
                    "未翻译",
                    kind=UNTRANSLATED_PAGE_SPOT_KIND,
                    severity="error",
                )
            ],
            review_issues=[
                {
                    "id": 1,
                    "severity": "error",
                    "src_text": UNTRANSLATED_PAGE_REVIEW_SRC_TEXT,
                    "dst_text": UNTRANSLATED_PAGE_REVIEW_TEXT,
                }
            ],
        )
        self.assertEqual(candidate_rank_score(translated_bad)[0], 0)
        self.assertEqual(candidate_rank_score(untranslated)[0], 1)
        self.assertLess(candidate_rank_score(translated_bad), candidate_rank_score(untranslated))

        # 仅传 review_issues 字典（无 review_spots）时同样把未翻译排在最差档
        dict_only_untrans = OcrPatchResult(applied=True, review_issues=list(untranslated.review_issues))
        self.assertEqual(candidate_rank_score(dict_only_untrans)[0], 1)
        self.assertLess(candidate_rank_score(translated_bad), candidate_rank_score(dict_only_untrans))

    def test_detect_untranslated_page_language_and_exemption_matrix(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import detect_untranslated_page

        # 1) 阿文源页未译且中文 OCR 仅读出数字（未读出阿文字母）-> 仍由目标语占比拦住
        ar_src = [
            "شركة النور لتجارة المواد التجارية",
            "فاتورة تصدير رقم 88421009312",
            "قوالب بوليسترين للاستخدام العام",
            "الوزن الإجمالي 48.520 طن",
        ]
        issue_ar = detect_untranslated_page(
            source_texts=ar_src,
            redrawn_texts=["88421009312", "48.520", "48520 KG"],
            target_lang="zh",
        )
        self.assertIsNotNone(issue_ar)
        assert issue_ar is not None
        self.assertEqual(issue_ar.reason, "low_target_language_ratio")

        # 2) 中译英未翻译（仍为中文，0 英文词）-> 拦截
        zh_src = ["出口发票", "努尔材料贸易公司", "商业登记号：58529", "聚丙烯树脂等级", "总数量：32 袋", "毛重：48.520 吨"]
        issue_zh_en = detect_untranslated_page(
            source_texts=zh_src,
            redrawn_texts=zh_src,
            target_lang="en",
        )
        self.assertIsNotNone(issue_zh_en)
        # 正常中译英 -> 不误报
        self.assertIsNone(
            detect_untranslated_page(
                source_texts=zh_src,
                redrawn_texts=["Export Invoice", "Al-Noor Materials Trading Co.", "Polypropylene Resin", "Gross Weight: 48.520 ton"],
                target_lang="en",
            )
        )

        # 3) 英译法未翻译（同属拉丁字母）-> 文本高相似且仍判外语 -> 拦截
        en_src = [
            "Export Invoice for Industrial Supply and Shipment",
            "This document certifies the goods shown below are for building and concrete floor work",
            "Gross Weight and Total Amount must match the bill of lading",
        ]
        issue_en_fr = detect_untranslated_page(
            source_texts=en_src,
            redrawn_texts=en_src,
            target_lang="fr",
        )
        self.assertIsNotNone(issue_en_fr)
        # 英译英（源目标同语种）-> 豁免不误报
        self.assertIsNone(
            detect_untranslated_page(
                source_texts=en_src,
                redrawn_texts=en_src,
                target_lang="en",
            )
        )
        # 正常英译法 -> 不误报
        self.assertIsNone(
            detect_untranslated_page(
                source_texts=en_src,
                redrawn_texts=[
                    "Facture d'exportation pour les fournitures et travaux de béton",
                    "Ce document certifie les marchandises ci-dessous selon la commande",
                    "Le poids brut et le montant total doivent correspondre",
                ],
                target_lang="fr",
            )
        )

    def test_process_image_page_with_retries_logs_warning_when_all_attempts_untranslated(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import (
            OcrPatchResult,
            ReviewSpot,
            UNTRANSLATED_PAGE_REVIEW_SRC_TEXT,
            UNTRANSLATED_PAGE_REVIEW_TEXT,
            UNTRANSLATED_PAGE_SPOT_KIND,
            process_image_page_with_retries,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, cand, out = root / "src.png", root / "cand.png", root / "out.png"
            Image.new("RGB", (300, 400), (245, 245, 245)).save(src)
            Image.new("RGB", (300, 400), (245, 245, 245)).save(cand)

            def fake_eval(_s: Path | str, c: Path | str, _idx: int) -> OcrPatchResult:
                sp = ReviewSpot(
                    UNTRANSLATED_PAGE_REVIEW_SRC_TEXT,
                    UNTRANSLATED_PAGE_REVIEW_TEXT,
                    "未翻译",
                    kind=UNTRANSLATED_PAGE_SPOT_KIND,
                    severity="error",
                )
                return OcrPatchResult(
                    applied=True,
                    recheck_passed=False,
                    patched_image_path=str(c),
                    review_spots=[sp],
                    review_issues=[
                        {
                            "id": 1,
                            "severity": "error",
                            "src_bbox": None,
                            "src_uncertain": True,
                            "dst_bbox": None,
                            "src_text": UNTRANSLATED_PAGE_REVIEW_SRC_TEXT,
                            "dst_text": UNTRANSLATED_PAGE_REVIEW_TEXT,
                        }
                    ],
                    retry_feedback="Translate all visible text.",
                    message=UNTRANSLATED_PAGE_REVIEW_TEXT,
                )

            with self.assertLogs("core.formats.pdf.pdf_image_ocr_patch", level="WARNING") as captured:
                res = process_image_page_with_retries(
                    src,
                    cand,
                    out,
                    source_page=2,
                    redraw_fn=lambda _idx, _fb: cand,
                    evaluate_fn=fake_eval,
                )
            self.assertEqual(res.attempts, 3)
            self.assertIsNotNone(res.page_review)
            assert res.page_review is not None
            self.assertEqual(res.page_review["issues"][0]["dst_text"], _EXPECTED_UNTRANSLATED_NOTICE)
            self.assertTrue(any(_EXPECTED_UNTRANSLATED_NOTICE in msg for msg in captured.output))


if __name__ == "__main__":
    assert os.environ.get("TRANSLATOR_APP_DATA_DIR"), "TRANSLATOR_APP_DATA_DIR must be set"
    unittest.main(verbosity=2)
