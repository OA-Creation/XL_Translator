"""合成带水印发票回归测试：覆盖数字错贴防护、小数/整数严格区分、去水印深墨补检、
多列表格竖排单位归并、幻觉句检测与方案 B 精准逐项兜底。

所有测试数据均为完全虚构的合成发票内容，不含任何真实用户文件或客户信息。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from core.formats.pdf.pdf_image_number_guard import (
    PageTextCheckContext,
    check_page_invented_sentences,
    check_page_units,
    compare_numbers,
)
from core.formats.pdf.pdf_image_ocr_patch import (
    _build_items_from_ocr_rows,
    _detect_unit_kind,
    find_unverified_printed_numbers,
    plan_ocr_replacements,
    replace_mismatched_regions_by_ocr,
)


def _make_synthetic_invoice_image(
    size: tuple[int, int],
    *,
    with_diagonal_watermark: bool = False,
) -> Image.Image:
    im = Image.new("RGB", size, (250, 250, 250))
    if with_diagonal_watermark:
        # 绘制覆盖大面积的淡灰背景波纹与斜向水印，模拟带水印扫描票据（faint 比例 > 14%）
        overlay = Image.new("RGB", size, (250, 250, 250))
        draw = ImageDraw.Draw(overlay)
        w, h = size
        for y in range(20, h, 14):
            draw.line([(0, y), (w, y)], fill=(210, 210, 210), width=4)
        wm_layer = Image.new("RGBA", size, (0, 0, 0, 0))
        wm_draw = ImageDraw.Draw(wm_layer)
        wm_font = ImageFont.load_default(72)
        for offset in range(-h, w + h, 260):
            wm_draw.text((offset, h // 2), "SAMPLE CHAMBER WATERMARK", fill=(185, 185, 185, 220), font=wm_font)
        rotated = wm_layer.rotate(38, expand=False)
        overlay.paste(rotated, (0, 0), rotated)
        im = overlay
    return im


def _draw_dark_text_boxes(im: Image.Image, rows: list[dict]) -> None:
    """在合成发票的文本框内绘制深色文字笔迹，模拟真实票据（深墨正文叠在淡灰斜水印之上）。"""
    draw = ImageDraw.Draw(im)
    for row in rows:
        x0, y0, x1, y1 = (int(v) for v in row["display_box"])
        mid_y = (y0 + y1) // 2
        draw.rectangle([x0 + 3, max(y0 + 2, mid_y - 4), max(x0 + 6, x1 - 3), min(y1 - 2, mid_y + 4)], fill=(28, 28, 28))


def _is_ink_cleaned_image(gray: Image.Image) -> bool:
    """判断传入 fake_ocr 的灰度图是否经过去淡灰水印深墨阈值处理（淡灰区间像素极少）。"""
    hist = gray.histogram()[:256]
    total = sum(hist) or 1
    faint = sum(hist[155:236]) / total
    return faint < 0.01


class StrictDecimalAndUnitGuardTests(unittest.TestCase):
    def test_compare_numbers_never_treats_three_digit_decimal_as_same_as_integer(self) -> None:
        # 54812（整数公斤）与 54.812（小数吨）绝不能互相抵消
        missing, extra = compare_numbers("Weight: 54812 KG\nQty: 54.812 ton", "总重: 54.812 吨", page_level=True)
        self.assertIn("54812", missing)
        self.assertEqual(extra, [])

        missing_row, extra_row = compare_numbers("54812 KG", "54.812 吨", page_level=False)
        self.assertIn("54812", missing_row)
        self.assertIn("54.812", extra_row)

        # 合法千分位写法依然保持兼容（不产生误报）
        m_ok, e_ok = compare_numbers("Total: 1,250.450 USD / 3,400 pcs", "总计：1250.450 USD / 3400 件", page_level=True)
        self.assertEqual(m_ok, [])
        self.assertEqual(e_ok, [])

    def test_ton_unit_regex_ignores_t_inside_alphanumeric_code(self) -> None:
        self.assertEqual(_detect_unit_kind("8842100931T3: 发票编号"), "")
        self.assertEqual(_detect_unit_kind("54.812 t"), "ton")

    def test_check_page_units_catches_one_digit_mutated_decimal_unit_swap(self) -> None:
        # 既覆盖有显式吨参照、也覆盖水印遮挡导致源图 KG/吨 均漏读仅剩 1000 倍整数+小数（54812 与 54.812）时的单位错换
        issues = check_page_units(
            ["数量 54.812 吨", "总计 1,250.450 USD"],
            ["数量 54.816 公斤", "总计 1,250.450 USD"],
        )
        self.assertTrue(issues, "54.812 吨 错印为 54.816 公斤 时必须报单位错误")
        issues_hidden = check_page_units(
            ["54.812", "54812", "1,250.450 USD"],
            ["54.816 公斤", "1,250.450 USD"],
        )
        self.assertTrue(issues_hidden, "源图单位被水印遮挡仅剩 54812 与 54.812 时仍须抓出 54.816 公斤")


class AntiWrongPatchTests(unittest.TestCase):
    def test_ambiguous_or_label_conflicting_or_overwide_source_never_mispastes(self) -> None:
        src_im = _make_synthetic_invoice_image((1200, 1600))
        red_im = _make_synthetic_invoice_image((1200, 1600))

        # 源图：右上角 64819（含未识别外文标签的超宽框 320x36, aspect=8.9），中部表格 Weight 列 54812（紧凑框 66x22）
        src_rows = [
            {"source_text": "64819", "display_box": [780, 260, 1100, 296]},
            {"source_text": "Weight", "display_box": [620, 620, 690, 644]},
            {"source_text": "54812", "display_box": [622, 680, 688, 702]},
            {"source_text": "KG", "display_box": [636, 712, 672, 732]},
            {"source_text": "54.812", "display_box": [480, 860, 560, 884]},
        ]
        # 译图：右上角 64819 错成 64817；表格 Weight 格 54812 错成 54819（与 64819、54812 均差 1 位！）
        red_rows = [
            {"source_text": "商业登记号：64817", "display_box": [780, 260, 1020, 290]},
            {"source_text": "Weigh", "display_box": [620, 620, 688, 644]},
            {"source_text": "54819", "display_box": [620, 680, 692, 704]},
            {"source_text": "KG", "display_box": [636, 712, 672, 732]},
            {"source_text": "54.812", "display_box": [480, 860, 560, 884]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, src_im.size)
        red_items = _build_items_from_ocr_rows(red_rows, red_im.size)

        from core.formats.pdf.pdf_image_number_guard import verify_redrawn_page

        verdict = verify_redrawn_page(
            source_texts=[r["source_text"] for r in src_rows],
            approved_targets=[],
            output_texts=[r["source_text"] for r in red_rows],
            has_ocr_source=True,
        )
        self.assertIn("54812", verdict.missing_numbers)
        ops, unfixed = plan_ocr_replacements(
            src_items, red_items, source_image=src_im, redrawn_image=red_im, verdict=verdict
        )
        # 绝不把 64819 贴进 Weight 格，也绝不复用 64819 贴两处，且超宽带标签源框 64819 不强贴
        self.assertFalse(
            any(op.source_value == "64819" and op.printed_value == "54819" for op in ops),
            f"64819 must never patch into Weight cell 54819: {ops}",
        )
        self.assertLessEqual(sum(1 for op in ops if op.source_value == "64819"), 0, ops)
        # 54819 存在歧义（64819 与 54812 同为 dist=1 且译图表头 Weigh 未匹配到 weight）时宁可不贴、交复核标红
        self.assertFalse(
            any(op.printed_value == "54819" for op in ops),
            f"ambiguous 54819 without matched label must not be patched: {ops}",
        )
        self.assertTrue(any(sp.printed_value == "54819" for sp in unfixed), unfixed)

    def test_label_conflict_blocks_single_candidate_cross_region_patch(self) -> None:
        src_im = _make_synthetic_invoice_image((1200, 1600))
        red_im = _make_synthetic_invoice_image((1200, 1600))
        # 假设源图 54812 被漏读，只有右上角商业登记号 64819；译图表格 Weight 格写成了 54819 KG
        src_rows = [{"source_text": "Commercial Reg: 64819", "display_box": [820, 220, 1120, 252]}]
        red_rows = [
            {"source_text": "Weight", "display_box": [620, 620, 690, 646]},
            {"source_text": "54819 KG", "display_box": [610, 680, 710, 706]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, src_im.size)
        red_items = _build_items_from_ocr_rows(red_rows, red_im.size)

        from core.formats.pdf.pdf_image_number_guard import verify_redrawn_page

        verdict = verify_redrawn_page(
            source_texts=["Commercial Reg: 64819"],
            approved_targets=[],
            output_texts=["Weight", "54819 KG"],
            has_ocr_source=True,
        )
        ops, unfixed = plan_ocr_replacements(
            src_items, red_items, source_image=src_im, redrawn_image=red_im, verdict=verdict
        )
        self.assertEqual(ops, [], f"conflicting labels reg_no vs weight must not patch: {ops}")
        self.assertTrue(any(sp.printed_value == "54819" for sp in unfixed), unfixed)

    def test_ocr_truncated_source_never_overwrites_complete_redrawn_number(self) -> None:
        src_im = _make_synthetic_invoice_image((1200, 1600))
        red_im = _make_synthetic_invoice_image((1200, 1600))
        # 源图 OCR 截断少读末位（884210093），译图实际画对了完整 10 位编号（8842100931）
        src_rows = [{"source_text": "Tax ID: 884210093", "display_box": [180, 320, 420, 348], "origin": "ocr"}]
        red_rows = [{"source_text": "税号：8842100931", "display_box": [180, 320, 420, 348], "origin": "ocr"}]
        src_items = _build_items_from_ocr_rows(src_rows, src_im.size)
        red_items = _build_items_from_ocr_rows(red_rows, red_im.size)

        from core.formats.pdf.pdf_image_number_guard import verify_redrawn_page

        verdict = verify_redrawn_page(
            source_texts=["Tax ID: 884210093"],
            approved_targets=[],
            output_texts=["税号：8842100931"],
            has_ocr_source=True,
        )
        ops, _unfixed = plan_ocr_replacements(
            src_items, red_items, source_image=src_im, redrawn_image=red_im, verdict=verdict
        )
        self.assertFalse(
            any(op.source_value == "884210093" and op.printed_value == "8842100931" for op in ops),
            f"OCR truncated source must never overwrite longer redrawn number: {ops}",
        )


class WatermarkInkOcrAndSyntheticInvoiceTests(unittest.TestCase):
    def test_watermark_ink_pass_triggers_only_on_watermarked_pages_and_recovers_hidden_cell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) 无水印干净页：深墨通道绝不触发
            clean_src = _make_synthetic_invoice_image((1000, 1200), with_diagonal_watermark=False)
            clean_red = _make_synthetic_invoice_image((1000, 1200), with_diagonal_watermark=False)
            p_csrc, p_cred, p_cout = root / "c_src.png", root / "c_red.png", root / "c_out.png"
            clean_src.save(p_csrc)
            clean_red.save(p_cred)

            ink_calls_clean = {"n": 0}

            def clean_ocr(gray, _progress=None, **_kw):
                if _is_ink_cleaned_image(gray):
                    ink_calls_clean["n"] += 1
                sx, sy = gray.size[0] / 1000.0, gray.size[1] / 1200.0
                return [{"source_text": "Weight: 54812 KG", "display_box": [100 * sx, 200 * sy, 360 * sx, 232 * sy]}]

            ctx_clean = PageTextCheckContext(
                source_texts=["Weight: 54812 KG"], approved_targets=["重量：54812 KG"], has_ocr_source=True
            )
            res_clean = replace_mismatched_regions_by_ocr(
                p_csrc, p_cred, p_cout, ocr_reader=clean_ocr, check_ctx=ctx_clean, page_number=1
            )
            self.assertTrue(res_clean.recheck_passed)
            # 纯白底页面本身淡灰占比 < 0.01，不应触发额外深墨补检（共 2 次 OCR：源图 + 译图 + 复检 = 3，而不是 6）
            self.assertLessEqual(ink_calls_clean["n"], 3)

            # 2) 带斜向水印合成发票 + 固定重绘图（同时复现 3 类问题）
            # 在源图左上角画一块小深色定位标记，供 fake_ocr 区分源图与重绘图（无论触发多少次深墨/多尺度通道）
            wm_src = _make_synthetic_invoice_image((1400, 1800), with_diagonal_watermark=True)
            ImageDraw.Draw(wm_src).rectangle([4, 4, 24, 24], fill=(10, 10, 10))
            wm_red = _make_synthetic_invoice_image((1400, 1800), with_diagonal_watermark=True)
            p_src, p_red, p_out = root / "wm_src.png", root / "wm_red.png", root / "wm_out.png"

            # 模拟真实水印页 OCR 行为：
            # - 普通灰度图下，译图斜水印压住了 54.816 / 公斤 / 92.5 USD，主通道读不出；
            # - 去水印深墨图下（faint < 0.01），54.816 / 公斤 / 92.5 USD 被清晰读出！
            def _scale_rows(rows: list[dict], gray: Image.Image) -> list[dict]:
                sx, sy = gray.size[0] / 1400.0, gray.size[1] / 1800.0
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

            src_main_rows = [
                {"source_text": "Invoice No: 88421009312", "display_box": [820, 260, 1140, 288]},
                {"source_text": "64819", "display_box": [860, 360, 1180, 396]},  # 超宽带未识别外文标签框
                {"source_text": "No", "display_box": [120, 620, 160, 646]},
                {"source_text": "Description", "display_box": [220, 620, 360, 646]},
                {"source_text": "Quantity", "display_box": [440, 620, 540, 646]},
                {"source_text": "Price", "display_box": [580, 620, 660, 646]},
                {"source_text": "Weight", "display_box": [720, 620, 810, 646]},
                {"source_text": "Total", "display_box": [940, 620, 1020, 646]},
                {"source_text": "1", "display_box": [132, 680, 146, 704]},
                {"source_text": "Polypropylene Resin", "display_box": [210, 680, 390, 706]},
                {"source_text": "54.812", "display_box": [456, 682, 524, 704]},
                {"source_text": "ton", "display_box": [474, 712, 506, 732]},
                {"source_text": "92.50 USD", "display_box": [582, 682, 676, 704]},
                {"source_text": "54812", "display_box": [732, 682, 796, 704]},
                {"source_text": "KG", "display_box": [750, 712, 782, 732]},
                {"source_text": "1,250.450 USD", "display_box": [920, 682, 1060, 704]},
                {"source_text": "Gross Weight: 54.812 ton", "display_box": [760, 860, 1060, 886]},
                {"source_text": "420/1000 cents only", "display_box": [220, 910, 480, 936]},
            ]
            # 固定重绘图：
            # 1) 右上角 64819 改错为 64817；表格 Weight 格 54812 错为 54819（与 64819、54812 同距离，绝不可被 64819 错贴！）
            # 2) 表格数量格 54.812 ton 被斜水印压住且错印成 54.816（上）+ 公斤（下），仅深墨通道能读出！
            # 3) 3 句幻觉句：破折号拆成 3 短框的无数字句 + 海关第(420)号法令句 + (注: ...) 注释句！
            red_main_rows = [
                {"source_text": "发票编号：88421009312", "display_box": [820, 260, 1140, 288]},
                {"source_text": "商业登记号：64817", "display_box": [860, 360, 1080, 390]},
                {"source_text": "品名：聚丙烯颗粒", "display_box": [240, 560, 440, 586]},
                {"source_text": "原产地：海湾港", "display_box": [510, 560, 680, 586]},
                {"source_text": "仅供工业用途", "display_box": [760, 560, 910, 586]},
                {"source_text": "序号", "display_box": [120, 620, 165, 646]},
                {"source_text": "货物描述", "display_box": [220, 620, 340, 646]},
                {"source_text": "数量", "display_box": [450, 620, 520, 646]},
                {"source_text": "单价", "display_box": [590, 620, 650, 646]},
                {"source_text": "Weigh", "display_box": [725, 620, 800, 646]},
                {"source_text": "合计", "display_box": [940, 620, 1010, 646]},
                {"source_text": "1", "display_box": [132, 680, 146, 704]},
                {"source_text": "聚丙烯树脂颗粒", "display_box": [210, 680, 380, 706]},
                {"source_text": "54819", "display_box": [730, 682, 798, 704]},
                {"source_text": "KG", "display_box": [750, 712, 782, 732]},
                {"source_text": "1,250.450 USD", "display_box": [920, 682, 1060, 704]},
                {"source_text": "毛重：54.812", "display_box": [760, 860, 960, 886]},
                {"source_text": "根据海关规定：根据第（420）号法令", "display_box": [380, 920, 820, 948]},
                {"source_text": "（注：本单据于2028年5月18日签发、随附文件为单据）", "display_box": [320, 975, 920, 1004]},
            ]
            red_ink_extra_rows = [
                {"source_text": "54.816", "display_box": [456, 682, 524, 704]},
                {"source_text": "公斤", "display_box": [468, 712, 514, 736]},
            ]
            _draw_dark_text_boxes(wm_src, src_main_rows)
            _draw_dark_text_boxes(wm_red, red_main_rows + red_ink_extra_rows)
            wm_src.save(p_src)
            wm_red.save(p_red)

            call_log: list[tuple[bool, tuple[str, ...]]] = []

            def wm_ocr(gray, _progress=None, **kw):
                is_ink = _is_ink_cleaned_image(gray)
                packs = tuple(kw.get("packs") or ())
                call_log.append((is_ink, packs))
                px = gray.getpixel((10, 10))
                is_source = isinstance(px, int) and px < 50
                if is_source:
                    return _scale_rows(src_main_rows, gray)
                rows = list(red_main_rows)
                if is_ink:
                    rows.extend(red_ink_extra_rows)
                return _scale_rows(rows, gray)

            ctx = PageTextCheckContext(
                source_texts=[r["source_text"] for r in src_main_rows],
                approved_targets=[
                    "发票编号：88421009312",
                    "聚丙烯树脂颗粒",
                    "毛重：54.812 吨",
                ],
                unlisted_prose_count=2,  # 模拟扫描页有未列清单的存疑行
                has_ocr_source=True,
            )
            res = replace_mismatched_regions_by_ocr(
                p_src, p_red, p_out, ocr_reader=wm_ocr, check_ctx=ctx, target_lang="zh", page_number=2
            )
            self.assertTrue(res.applied)
            self.assertFalse(res.recheck_passed)
            self.assertTrue(any(is_ink for is_ink, _ in call_log), "watermarked page must trigger ink OCR pass")

            # 1) 绝没有把 64819 错贴进 Weight 格 54819；54812 缺失与 54819 错数都必须被标出
            self.assertFalse(any("64819->54819" in d for d in res.replaced_details), res.replaced_details)
            self.assertTrue(any(sp.source_value == "54812" for sp in res.review_spots), res.review_spots)
            self.assertTrue(any(sp.printed_value == "54819" for sp in res.review_spots), res.review_spots)

            # 2) 被水印压住的 54.816 与 公斤 单位错换都必须被检出
            self.assertTrue(any(sp.printed_value == "54.816" for sp in res.review_spots), res.review_spots)
            self.assertTrue(any(sp.kind == "unit_mismatch" for sp in res.review_spots), res.review_spots)

            # 3) 3 句幻觉句（含破折号拆框的无数字句、海关法令句、注释句）全部被检出
            inv_spots = [sp for sp in res.review_spots if sp.kind == "invented_sentence"]
            inv_joined = "\n".join(sp.printed_value for sp in inv_spots)
            self.assertIn("仅供工业用途", inv_joined, inv_spots)
            self.assertIn("法令", inv_joined, inv_spots)
            self.assertIn("2028年5月18日", inv_joined, inv_spots)
            # 复核页 issue 中，自造句原文绝不被数字模糊匹配覆写成 420/1000
            for issue in res.review_issues:
                if any(k in issue["dst_text"] for k in ("仅供工业用途", "法令", "2028年5月18日")):
                    self.assertEqual(issue["src_text"], "（原文无此句）", issue)
                    self.assertIsNone(issue["src_bbox"], issue)


class InventedSentenceAndFallbackBTests(unittest.TestCase):
    def test_invented_sentences_caught_even_with_unlisted_prose_and_no_digits(self) -> None:
        flagged = check_page_invented_sentences(
            source_texts=[
                "Invoice No: 88421009312",
                "Address: Harbor Industrial Area, Block 4 / المنطقة الصناعية",
                "Description: General Purpose Polypropylene",
                "Origin: Gulf Port",
                "420/1000 cents only",
            ],
            approved_targets=[
                "发票编号：88421009312",
                "货物描述：通用聚丙烯",
                "原产地：海湾港",
                "金额：肆佰贰拾分整",
                "发件人：北星物流有限公司",
            ],
            output_texts=[
                "发票编号：88421009312",
                "货物描述：通用聚丙烯",
                "品名：聚丙烯颗粒 —— 原产地：海湾港 —— 仅供工业用途",
                "根据海关规定：根据第（420）号法令",
                "本批货物须于抵达港口后七日内完成质量检验手续。",
            ],
            unlisted_prose_count=1,
        )
        joined = "\n".join(flagged)
        self.assertIn("仅供工业用途", joined, flagged)
        self.assertIn("法令", joined, flagged)
        self.assertIn("质量检验手续", joined, flagged)

    def test_fallback_b_catches_excess_occurrences_and_cross_location_truncation_without_comma_false_alarms(self) -> None:
        # 1) 原文只有 1 处 64819，译图却出现 2 处（右上角 + 表格错贴）→ 必须标出多余那处
        src_rows = [
            {"source_text": "Commercial Reg: 64819", "display_box": [820, 220, 1100, 250]},
            {"source_text": "54.812 ton", "display_box": [440, 680, 560, 706]},
            {"source_text": "Interval [0, 1] and set {1, 2}", "display_box": [120, 920, 560, 948]},
        ]
        red_rows = [
            {"source_text": "商业登记号：64819", "display_box": [820, 220, 1080, 250]},
            {"source_text": "64819", "display_box": [720, 680, 790, 706]},  # 多余重复！
            {"source_text": "54.81", "display_box": [440, 680, 520, 706]},  # 表格内残缺截断小数！
            {"source_text": "54.812", "display_box": [760, 860, 850, 886]},  # 底部完整小数（不同位置，不能豁免上面 54.81）
            {"source_text": "区间 [0,1] 与集合 {1,2}", "display_box": [120, 920, 540, 948]},
        ]
        src_items = _build_items_from_ocr_rows(src_rows, (1400, 1800))
        red_items = _build_items_from_ocr_rows(red_rows, (1400, 1800))

        spots = find_unverified_printed_numbers(
            source_texts=[r["source_text"] for r in src_rows],
            source_items=src_items,
            redrawn_items=red_items,
            img_size=(1400, 1800),
            page_number=1,
        )
        printed = [sp.printed_value for sp in spots]
        # 多余重复的 64819 必须被标出，且框指向表格位置 y≈680 而非右上角 y≈220
        dup_spots = [sp for sp in spots if sp.printed_value == "64819"]
        self.assertEqual(len(dup_spots), 1, spots)
        assert dup_spots[0].box_px is not None
        self.assertGreater(dup_spots[0].box_px[1], 500.0)
        # 跨位置残缺小数 54.81 必须被标出
        self.assertIn("54.81", printed, spots)
        # 集合/区间逗号无空格 [0,1] / {1,2} 绝不误报
        self.assertNotIn("0,1", printed, spots)
        self.assertNotIn("1,2", printed, spots)


if __name__ == "__main__":
    unittest.main(verbosity=2)
