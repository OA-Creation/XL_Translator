"""图像重绘「整页未翻译」硬拦截与选版回归测试（完全虚构发票与纯数字夹具）。"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext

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
        {"source_text": "Tel: 40672385 - Fax: 40683174", "display_box": [120, 1455, 580, 1483]},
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
        {"source_text": "电话：40672385 - 传真：40683174", "display_box": [120, 1455, 580, 1483]},
    ]

    # 已译成中文但存在结构残缺（缺收件人段 + 缺页脚 + 少重量列）（合成）
    truncated_zh_rows = [
        r
        for r in clean_zh_rows
        if not any(
            kw in r["source_text"]
            for kw in ("收件人", "民事登记号", "501234567", "重量", "信箱", "40672385")
        )
    ]

    # 原样未翻译但带 1 处轻微 OCR 差异（还原第 2/3 次未译原页：0 结构缺陷、红标极少）
    untranslated_minor_diff_rows = [
        {**r, "source_text": "Commercial Reg: 58528"} if "58529" in r["source_text"] else dict(r)
        for r in src_rows
    ]
    return size, src_rows, clean_zh_rows, truncated_zh_rows, untranslated_minor_diff_rows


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
            "ألواح بولي كربونات للاستخدام العام",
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

    def test_residual_chinese_sentence_and_date_field_flagged_severe_and_ranked_lower(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import (
            OcrItem,
            RESIDUAL_SOURCE_SPOT_KIND,
            ReviewSpot,
            candidate_rank_score,
            detect_residual_source_blocks,
        )

        size = (1200, 1600)
        # 构造带红色印章压住「签发日期」以及正文表格备注行残留中文句的合成译图
        red_im = Image.new("RGB", size, (250, 250, 250))
        rd = ImageDraw.Draw(red_im)
        # 红章压在签发日期上方（按 section 六 item 3 选项 1，签发日期仍须纳入校验）
        rd.ellipse([660, 1180, 960, 1340], outline=(215, 45, 45), width=8)
        rd.rectangle([680, 1245, 950, 1278], fill=(215, 45, 45))

        items = [
            OcrItem("Report No: NS-2026-44108", (140.0, 140.0, 520.0, 172.0), numbers=("2026", "44108")),
            OcrItem("Remarks", (120.0, 820.0, 240.0, 852.0)),
            # 故意标为 is_watermark=True 以验证贴回后残留检测绝不因 is_watermark 跳过正文行
            OcrItem(
                "注：耐候性老化试验按委托方提供的工况时长执行。",
                (260.0, 820.0, 1020.0, 854.0),
                is_watermark=True,
            ),
            OcrItem("签发日期：二〇二六年五月十二日", (680.0, 1245.0, 950.0, 1278.0)),
        ]
        spots = detect_residual_source_blocks(
            items,
            img_size=size,
            target_lang="en",
            source_texts=[
                "报告编号：NS-2026-44108",
                "备注",
                "注：耐候性老化试验按委托方提供的工况时长执行。",
                "签发日期：二〇二六年五月十二日",
            ],
            approved_targets=[
                "Report No: NS-2026-44108",
                "Remarks",
                "Note: Weathering aging tests were performed according to the duration specified by the client.",
                "Date of Issue: May 12, 2026",
            ],
            redrawn_image=red_im,
        )
        self.assertGreaterEqual(len(spots), 2, spots)
        self.assertTrue(all(sp.kind == RESIDUAL_SOURCE_SPOT_KIND and sp.severity == "error" for sp in spots))
        joined_printed = "\n".join(sp.printed_value for sp in spots)
        self.assertIn("耐候性老化试验", joined_printed)
        self.assertIn("签发日期", joined_printed)

        # 选版打分：含 1 条局部源语言残留（severe_cnt=1）必须严格劣于仅有 1 条普通非严重红标的候选
        residual_score = candidate_rank_score([spots[0]])
        minor_score = candidate_rank_score([ReviewSpot("12", "13", "minor", kind="extra_number", severity="error")])
        self.assertGreaterEqual(residual_score[1], 1, residual_score)
        self.assertGreater(residual_score, minor_score)

    def test_seal_edge_riding_fragment_ring_text_and_signature_not_flagged(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import (
            OcrItem,
            detect_residual_source_blocks,
            replace_mismatched_regions_by_ocr,
        )

        size = (1200, 1600)
        red_im = Image.new("RGB", size, (250, 250, 250))
        rd = ImageDraw.Draw(red_im)
        # 圆形红章外圈环字区域
        rd.ellipse([780, 1080, 960, 1260], outline=(215, 45, 45), width=10)
        rd.rectangle([800, 1140, 940, 1180], fill=(215, 45, 45))
        # 右边缘骑缝章残字
        rd.rectangle([1135, 760, 1190, 920], fill=(210, 50, 50))
        # 正文与签字栏深黑像素
        rd.rectangle([140, 180, 560, 212], fill=(24, 24, 24))
        rd.rectangle([140, 320, 860, 354], fill=(24, 24, 24))
        rd.rectangle([700, 1410, 850, 1442], fill=(24, 24, 24))
        rd.rectangle([865, 1410, 960, 1442], fill=(24, 24, 24))

        items = [
            OcrItem("Report No: NS-2026-44108", (140.0, 180.0, 560.0, 212.0), numbers=("2026", "44108")),
            OcrItem("All test parameters conform to the technical specification.", (140.0, 320.0, 860.0, 354.0)),
            # 页边旋转骑缝章残字
            OcrItem("检验骑缝章", (1135.0, 760.0, 1190.0, 920.0), rotation=90),
            # 页边横向短残字
            OcrItem("检测专用", (1120.0, 620.0, 1190.0, 654.0)),
            # 红色公章外圈环字
            OcrItem("质检专用章", (800.0, 1140.0, 940.0, 1180.0)),
            # 页尾手写签名（紧邻 Approved by: 标签）
            OcrItem("Approved by:", (700.0, 1410.0, 850.0, 1442.0)),
            OcrItem("林志远", (865.0, 1410.0, 960.0, 1442.0)),
        ]
        spots = detect_residual_source_blocks(
            items,
            img_size=size,
            target_lang="en",
            source_texts=["报告编号：NS-2026-44108", "所有检验参数符合技术规范要求。"],
            approved_targets=[
                "Report No: NS-2026-44108",
                "All test parameters conform to the technical specification.",
                "Approved by:",
            ],
            redrawn_image=red_im,
        )
        self.assertEqual(spots, [], f"seal fragments and handwritten signatures must be exempt, got {spots}")

        # 同时验证 replace_mismatched_regions_by_ocr 整链 0 误报
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_im = Image.new("RGB", size, (250, 250, 250))
            ImageDraw.Draw(src_im).rectangle([2, 2, 14, 14], fill=(10, 10, 10))
            p_src, p_red, p_out = root / "s.png", root / "r.png", root / "o.png"
            src_im.save(p_src)
            red_im.save(p_red)
            src_rows = [
                {"source_text": "报告编号：NS-2026-44108", "display_box": [140, 180, 560, 212]},
                {"source_text": "所有检验参数符合技术规范要求。", "display_box": [140, 320, 860, 354]},
            ]
            red_rows = [
                {"source_text": it.text, "display_box": list(it.box), "display_rotation": it.rotation}
                for it in items
            ]

            def fake_ocr(gray: Image.Image, _progress=None, **_kw):
                sx, sy = gray.size[0] / float(size[0]), gray.size[1] / float(size[1])
                rows = src_rows if int(gray.getpixel((6, 6))) < 100 else red_rows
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
                source_texts=[r["source_text"] for r in src_rows],
                approved_targets=[
                    "Report No: NS-2026-44108",
                    "All test parameters conform to the technical specification.",
                    "Approved by:",
                ],
                source_boxes=src_rows,
                source_box_page_size=(float(size[0]), float(size[1])),
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=fake_ocr, check_ctx=ctx, target_lang="en", page_number=7
            )
            self.assertTrue(res.recheck_passed, res.review_spots)
            self.assertEqual(res.review_spots, [])

    def test_en_to_zh_kept_english_company_address_not_flagged_as_residual(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import (
            OcrItem,
            detect_residual_source_blocks,
            has_residual_source_blocks,
        )

        size = (1200, 1600)
        en_address = "Northstar Polymer Materials Trading Limited Industrial Park West Avenue"
        items = [
            OcrItem("出口检验报告", (240.0, 100.0, 760.0, 136.0)),
            OcrItem("报告编号：NS-2026-44108", (140.0, 200.0, 540.0, 232.0), numbers=("2026", "44108")),
            OcrItem(en_address, (140.0, 320.0, 1040.0, 354.0)),
        ]
        ctx = PageTextCheckContext(
            source_texts=["Export Test Report", "Report No: NS-2026-44108", en_address],
            approved_targets=["出口检验报告", "报告编号：NS-2026-44108", "北方聚合物材料贸易有限公司"],
            has_ocr_source=True,
        )
        self.assertEqual(
            detect_residual_source_blocks(
                items,
                img_size=size,
                target_lang="zh",
                source_texts=ctx.source_texts,
                approved_targets=ctx.approved_targets,
            ),
            [],
        )
        rows = [{"source_text": it.text, "display_box": list(it.box)} for it in items]
        self.assertFalse(has_residual_source_blocks(rows, size, ctx, target_lang="zh"))


if __name__ == "__main__":
    assert os.environ.get("TRANSLATOR_APP_DATA_DIR"), "TRANSLATOR_APP_DATA_DIR must be set"
    unittest.main(verbosity=2)
