"""PDF 图像重绘路线数字、单位与自造句把关的单元测试与执行器集成测试（零真模型调用）。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from core.formats.pdf import pdf_page_text_list as ptl
from core.api_scheduler import WeightedApiScheduler
from core.image_generation import build_pdf_image_translation_prompt
from core.model_roles import (
    ROLE_IMAGE,
    SOURCE_INDEPENDENT,
    resolve_effective_model_config,
)
from core.formats.pdf.pdf_image_number_guard import (
    PDF_QC_INVENTED_TEXT,
    PDF_QC_NUMBER_MISMATCH,
    PDF_QC_UNIT_MISMATCH,
    PageTextCheckContext,
    check_page_invented_sentences,
    check_page_units,
    check_row_invented_note,
    check_row_unit_swap,
    check_translation_row,
    compare_numbers,
    has_ocr_vision_digit_conflict,
    merge_ocr_rows_to_lines,
    verify_redrawn_page,
)
from core.formats.pdf.pdf_image_translation import (
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
)
from core.formats.pdf.pdf_task_report import (
    _summary_issues,
    _summary_to_report,
    record_review_reasons,
)
from core.formats.pdf.pdf_vector import InplaceHooks
from settings import AppSettings

A4 = (1240, 1754)


def _page_png(size=A4) -> bytes:
    """生成带边框与横条内容的合成页图（通过常规空白/尺寸/缩图质检）。"""
    width, height = size
    img = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(img)
    mx, my = int(width * 0.06), int(height * 0.05)
    draw.rectangle([mx, my, width - mx, height - my], outline="black", width=4)
    for row in range(25):
        y = my * 2 + row * int(height * 0.03)
        draw.rectangle([mx * 2, y, width - mx * 2, y + 8], fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class DigitPreservationTests(unittest.TestCase):
    def test_7027185045_vs_702718504_caught_in_row_and_page(self) -> None:
        issue = check_translation_row("الرقم الوطني الموحد: 7027185045", "统一国家编号：702718504")
        self.assertIsNotNone(issue)
        assert issue is not None
        self.assertEqual(issue.reason, "numeric_mismatch")
        self.assertIn("7027185045", issue.detail)
        self.assertIn("702718504", issue.detail)

        verdict = verify_redrawn_page(
            source_texts=["7027185045"],
            approved_targets=["7027185045"],
            output_texts=["702718504"],
        )
        self.assertTrue(verdict.has_issues)
        self.assertIn(PDF_QC_NUMBER_MISMATCH, verdict.flags)
        self.assertEqual(verdict.missing_numbers, ["7027185045"])
        self.assertEqual(verdict.extra_numbers, ["702718504"])
        self.assertIn("请核对数字", verdict.message)
        self.assertIn("7027185045", verdict.retry_feedback)

    def test_22735_vs_22738_caught_in_row_and_page(self) -> None:
        issue = check_translation_row("Weight: 22735 KG", "重量：22738 KG")
        self.assertIsNotNone(issue)
        assert issue is not None
        self.assertEqual(issue.reason, "numeric_mismatch")

        verdict = verify_redrawn_page(
            source_texts=["22735 KG"],
            approved_targets=["22735 KG"],
            output_texts=["22738 KG"],
        )
        self.assertTrue(verdict.has_issues)
        self.assertIn(PDF_QC_NUMBER_MISMATCH, verdict.flags)
        self.assertEqual(verdict.missing_numbers, ["22735"])
        self.assertEqual(verdict.extra_numbers, ["22738"])
        self.assertIn("请核对数字", verdict.message)

    def test_invented_invoice_number_2616100006_caught(self) -> None:
        issue = check_translation_row("HS code: 450200100006", "发票编号：2616100006")
        self.assertIsNotNone(issue)
        assert issue is not None
        self.assertEqual(issue.reason, "numeric_mismatch")

        # 即使原文被水印遮挡成无数字前缀，译文凭空编出 2616100006 也会被拦下
        issue_no_src_num = check_translation_row("HS code", "发票编号：2616100006")
        self.assertIsNotNone(issue_no_src_num)
        assert issue_no_src_num is not None
        self.assertEqual(issue_no_src_num.reason, "numeric_mismatch")

        verdict = verify_redrawn_page(
            source_texts=["فاتورة رقم: 26161008573", "HS code: ...0100006"],
            approved_targets=["发票编号：26161008573"],
            output_texts=["发票编号：26161008573", "发票编号：2616100006"],
        )
        self.assertIn(PDF_QC_NUMBER_MISMATCH, verdict.flags)
        self.assertIn("2616100006", verdict.extra_numbers)

    def test_garbled_vertical_native_strip_numbers_caught(self) -> None:
        src = [
            "رقم الفاتورة : 260148503 رقم التسجيل : 473 رقم المرجع : 307/26/11",
            "التاريخ : 14:04:44 10/12/2026",
            "رقم الفاتورة : 26161008573",
        ]
        out = [
            "编号：2661-8853 · 发票：2661486573",
            "307/28/23111 130449 10/6H0/722/2006",
        ]
        verdict = verify_redrawn_page(source_texts=src, approved_targets=src, output_texts=out)
        self.assertIn(PDF_QC_NUMBER_MISMATCH, verdict.flags)
        self.assertIn("260148503", verdict.missing_numbers)
        self.assertIn("473", verdict.missing_numbers)
        self.assertIn("2661486573", verdict.extra_numbers)

    def test_repeated_source_number_on_page_is_not_flagged_as_extra(self) -> None:
        # 原页 OCR 漏扫了其中一处重复总价/数量，重绘页把真实数字画全了，不应误判为多出/编造数字
        missing, extra = compare_numbers(
            "1,955.810 KD\n27 كيس",
            "1,955.810 KD\n1955.810 KD\n27 袋\n总数量：27 袋",
            page_level=True,
        )
        self.assertEqual((missing, extra), ([], []))

    def test_merge_ocr_rows_rejoins_split_section_and_decimal_numbers(self) -> None:
        rows = [
            {"source_text": "Theorem", "display_box": [240.0, 242.0, 338.0, 260.0], "display_rotation": 0},
            {"source_text": "3", "display_box": [341.0, 242.0, 362.0, 260.0], "display_rotation": 0},
            {"source_text": ".1", "display_box": [347.0, 242.0, 372.0, 260.0], "display_rotation": 0},
            # 远距离右侧列不应并成同一行
            {"source_text": "1,955.810 KD", "display_box": [900.0, 242.0, 1080.0, 260.0], "display_rotation": 0},
        ]
        lines = merge_ocr_rows_to_lines(rows)
        self.assertEqual(lines, ["Theorem 3.1", "1,955.810 KD"])

    def test_arabic_rtl_ocr_missing_digits_recovered_by_vision_is_not_conflict(self) -> None:
        # 反馈 #43 第 1 页：本地阿文 OCR 漏掉了 22.735（ocr_score=0.85），看图模型清晰补出（unsure=False）
        self.assertFalse(
            has_ocr_vision_digit_conflict(
                "الوزن الإجمالي",
                "الوزن الإجمالي: 22.735 طن.",
                ocr_score=0.85,
                unsure=False,
            )
        )
        self.assertFalse(
            has_ocr_vision_digit_conflict(
                "فاتورة رقم",
                "فاتورة رقم: 26161008573",
                ocr_score=0.97,
                unsure=False,
            )
        )
        # 但本地高置信度 OCR 明确读出长数字串且看图模型改错/丢位时仍必须拦截
        self.assertTrue(
            has_ocr_vision_digit_conflict(
                "7027185045",
                "702718504",
                ocr_score=0.98,
                unsure=False,
            )
        )
        # 看图模型自己标 unsure 且多出数字时仍拦截
        self.assertTrue(
            has_ocr_vision_digit_conflict(
                "HS code",
                "HS code: 2616100006",
                ocr_score=0.70,
                unsure=True,
            )
        )

    def test_incomplete_scan_ocr_does_not_tell_retry_to_delete_unboxed_valid_numbers(self) -> None:
        src = [f"Line {i}" for i in range(10)] + ["260148503", "26161008573"]
        # 重绘页认出 25 行（原页 OCR 漏检了许多被水印遮挡的框，含 22.735、22735、27）
        out = [f"行 {i}" for i in range(20)] + [
            "26161008573",
            "22.735 吨",
            "22735 KG",
            "27 袋",
            "26014850",  # 260148503 被截断成 26014850（疑似改位）
        ]
        verdict = verify_redrawn_page(
            source_texts=src,
            approved_targets=src,
            output_texts=out,
            has_ocr_source=True,
        )
        self.assertIn(PDF_QC_NUMBER_MISMATCH, verdict.flags)
        self.assertIn("请核对数字", verdict.message)
        self.assertIn("260148503", verdict.retry_feedback)
        self.assertIn("26014850", verdict.retry_feedback)
        # 绝不能让重试指令删掉原页漏框的合法数字 22.735 / 22735 / 27
        self.assertNotIn("22.735", verdict.retry_feedback)
        self.assertNotIn("22735", verdict.retry_feedback)
        self.assertNotIn("27", verdict.retry_feedback)

    def test_math_set_comma_spacing_is_not_flagged_as_decimal(self) -> None:
        # math.pdf 第 1/3/5 页：原文 `{1, 2}`，重绘页 `{1,2}`（逗号后无空格）绝不能误判为小数 1.2
        missing, extra = compare_numbers(
            "For example {1} ⊆ {1, 2} but {1} ∉ {1, 2}.",
            "例如 {1} ⊆ {1,2}，但 {1} ∉ {1,2}。",
            page_level=True,
        )
        self.assertEqual((missing, extra), ([], []))

    def test_tiny_graphic_ocr_symbol_on_native_page_does_not_flag_unsure_numeric(self) -> None:
        # math.pdf 第 4/5 页主体是文字层，本地 OCR 偶发框住的 '=' / '_' / '二' 矢量符号标 unsure 时不应误报存疑数字
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page_pdf = root / "page.pdf"
            import pymupdf as fitz

            doc = fitz.open()
            doc.new_page(width=612, height=792)
            doc.save(page_pdf)
            doc.close()

            rows = [
                {"source_text": f"Theorem line {i}", "origin": "native", "display_rotation": 0}
                for i in range(10)
            ] + [
                {
                    "source_text": "二",
                    "origin": "ocr",
                    "engine": "ppocr",
                    "ocr_score": 0.81,
                    "display_box": [100, 100, 120, 115],
                    "display_rotation": 0,
                }
            ]

            def ask(_instructions, _user, _images):
                return json.dumps({"boxes": [{"id": 1, "text": "= 1/2", "unsure": True}]})

            ptl.read_boxes_with_model(rows, page_pdf, root / "read", ask)
            self.assertFalse(rows[-1].get("unsure_numeric"))
            self.assertFalse(rows[-1].get("ocr_vision_digit_conflict"))

    def test_clean_formatting_variants_have_zero_false_alarms(self) -> None:
        clean_pairs = [
            ("Total: 1,955.810 KD", "总计：1955.810 KD"),
            ("التاريخ : 14:04:44 10/12/2026", "日期：2026年12月10日 14:04:44"),
            ("2026 / 12 / 10", "2026年12月10日"),
            ("الوزن الإجمالي: ٢٢٫٧٣٥ طن", "毛重：22.735 吨"),
            ("+966 565659839", "+966565659839"),
            (
                "One Thousand Nine Hundred Fifty-Five Kuwaiti Dinars and 810/1000 Fils only.",
                "壹仟玖佰伍拾伍科威特第纳尔810/1000菲尔斯整。",
            ),
        ]
        for src, dst in clean_pairs:
            with self.subTest(src=src):
                self.assertIsNone(check_translation_row(src, dst))
                missing, extra = compare_numbers(src, dst, page_level=True)
                self.assertEqual((missing, extra), ([], []))

    def test_chinese_character_date_reconciles_exact_and_flags_wrong_day(self) -> None:
        self.assertEqual(
            compare_numbers("签发日期：二〇二五年七月十六日", "Issue Date: July 16, 2025", page_level=True),
            ([], []),
        )
        self.assertEqual(
            compare_numbers("签发日期：二〇二五年七月十六日", "Issue Date: July 16, 2025", page_level=False),
            ([], []),
        )
        missing, extra = compare_numbers(
            "签发日期：二〇二五年七月十六日",
            "Issue Date: July 11, 2025",
            page_level=True,
        )
        self.assertIn("16", missing)
        self.assertIn("11", extra)

    def test_space_split_number_reconciliation_requires_same_line_adjacent_order(self) -> None:
        # 紧邻同行同序空格拆分对账通过（含小数与 3–4 位整数，及拆出项已出现在别处导致 extra 为空的场景）
        self.assertEqual(compare_numbers("Spec A 4.010", "Spec A 4.0 10", page_level=True), ([], []))
        self.assertEqual(compare_numbers("Spec A 4.010", "Spec A 4.0 10", page_level=False), ([], []))
        self.assertEqual(compare_numbers("Type B 410 req", "Type B 4 10 req", page_level=True), ([], []))
        self.assertEqual(compare_numbers("Type B 410 req", "Type B 4 10 req", page_level=False), ([], []))
        self.assertEqual(
            compare_numbers(
                "Spec A 4.010\nThickness 4.0\nLength 10",
                "Spec A 4.0 10\nThickness 4.0\nLength 10",
                page_level=True,
            ),
            ([], []),
        )

        # 跨行、倒序、不紧邻均不得对账，必须继续报缺
        for src, dst in (
            ("Spec A 4.010", "Spec A 4.0\n10"),
            ("Spec A 4.010", "Spec A 10 4.0"),
            ("Spec A 4.010", "Spec A 4.0 mm 10"),
            ("Type B 410", "Type B 4\n10"),
            ("Type B 410", "Type B 10 4"),
            ("Type B 410", "Type B 4 mm 10"),
            ("Spec A 4.010", "Spec A 4.020"),
            ("Spec A 4.010", "Spec A 4.0"),
        ):
            with self.subTest(src=src, dst=dst):
                missing, _extra = compare_numbers(src, dst, page_level=True)
                self.assertTrue(missing, f"expected mismatch for {src!r} vs {dst!r}")

    def test_logical_lines_do_not_trigger_self_duplicate_while_true_duplicates_still_flagged(self) -> None:
        std_phrase = "Standard XY-2024 Synthetic Polymer Membrane Technical Specification"
        conclusion = (
            f"Inspection passed according to {std_phrase} Grade II Class B requirements."
        )
        # 独立 logical_lines 不参与重复句计数，避免物理行与逻辑拼接行自己和自己判重
        flagged = check_page_invented_sentences(
            source_texts=["判定依据", std_phrase],
            approved_targets=["Basis", std_phrase],
            output_texts=["Basis", std_phrase],
            logical_lines=[f"Basis —— {std_phrase}"],
        )
        self.assertEqual(flagged, [])

        # 标准短语既独立出现、又作为子串出现在另一段 approved_targets 中时，译图两行合法出现不误报
        flagged_sub = check_page_invented_sentences(
            source_texts=["判定依据", std_phrase, conclusion],
            approved_targets=["Basis", std_phrase, conclusion],
            output_texts=["Basis", std_phrase, std_phrase],
        )
        self.assertEqual(flagged_sub, [])

        # 真正重复绘制的两条物理行仍必须标出
        flagged_dup = check_page_invented_sentences(
            source_texts=["判定依据", std_phrase],
            approved_targets=["Basis", std_phrase],
            output_texts=["Basis", std_phrase, std_phrase],
            logical_lines=[f"Basis —— {std_phrase}"],
        )
        self.assertTrue(any("重复出现" in s for s in flagged_dup), flagged_dup)

        # 逻辑拼接行仍能拦截跨间隔拆分的自造声明句
        flagged_note = check_page_invented_sentences(
            source_texts=["Export Invoice"],
            approved_targets=["出口发票"],
            output_texts=["出口发票", "本单据", "仅供海关清关用途"],
            logical_lines=["本单据 —— 仅供海关清关用途"],
        )
        self.assertTrue(any("仅供海关清关用途" in s for s in flagged_note), flagged_note)


class UnitPreservationTests(unittest.TestCase):
    def test_ton_to_kg_caught_in_row(self) -> None:
        for src, dst in (
            ("22.735 طن", "22.735 公斤"),
            ("27 كيس / 22.735 طن", "27 袋 / 22.735 公斤"),
            ("Quantity: 22.735 ton", "数量：22.735 kg"),
            ("طن", "公斤"),
            ("22735 KG", "22735 吨"),
        ):
            with self.subTest(src=src, dst=dst):
                self.assertTrue(check_row_unit_swap(src, dst))
                issue = check_translation_row(src, dst)
                self.assertIsNotNone(issue)
                assert issue is not None
                self.assertEqual(issue.reason, "unit_mismatch")

    def test_ton_to_kg_caught_on_page_that_also_has_kg_column(self) -> None:
        source_texts = ["27 كيس / 22.735 طن", "22735 KG"]
        bad_output = ["27 袋 / 22.735 公斤", "22735 KG"]
        issues = check_page_units(source_texts, bad_output)
        self.assertTrue(issues)
        self.assertTrue(any("22.735" in item and "吨" in item for item in issues), issues)

        verdict = verify_redrawn_page(
            source_texts=source_texts,
            approved_targets=["27 袋 / 22.735 吨", "22735 KG"],
            output_texts=bad_output,
        )
        self.assertIn(PDF_QC_UNIT_MISMATCH, verdict.flags)
        self.assertIn("请核对数字", verdict.message)

        good_output = ["27 袋 / 22.735 吨", "22735 KG"]
        self.assertEqual(check_page_units(source_texts, good_output), [])
        clean = verify_redrawn_page(
            source_texts=source_texts,
            approved_targets=good_output,
            output_texts=good_output,
        )
        self.assertFalse(clean.has_issues)

    def test_french_mt_medium_voltage_with_kg_is_not_false_alarm(self) -> None:
        self.assertEqual(check_row_unit_swap("Cellule MT 50 kg", "中压开关柜 50 公斤"), "")

    def test_22735_kg_and_22_735_gongjin_caught_even_when_source_ton_occluded(self) -> None:
        # 场景 A：#43 第 2 页源页 طن 被水印遮挡（src_pairs 为空），译图既有竖排 22735/KG 又有「数量: 22.735 公斤」
        issues_a = check_page_units(
            ["فاتورة رقم: 26161008573", "22.735"],
            ["22735", "KG", "总数量: 27 袋", "数量: 22.735 公斤"],
        )
        self.assertTrue(issues_a, "1000x ton->kg contradiction must be caught even when src_pairs is empty")
        self.assertTrue(any("22.735" in item and "公斤" in item for item in issues_a), issues_a)
        verdict_a = verify_redrawn_page(
            source_texts=["فاتورة رقم: 26161008573", "22.735"],
            approved_targets=["发票编号：26161008573"],
            output_texts=["22735", "KG", "总数量: 27 袋", "数量: 22.735 公斤"],
        )
        self.assertIn(PDF_QC_UNIT_MISMATCH, verdict_a.flags)

        # 场景 B：源页仅读出 22735 KG，译图把 22735 错写成 22738 KG 且把 22.735 吨误译为 22.735 公斤
        issues_b = check_page_units(["22735 KG"], ["22738 KG", "数量: 22.735 公斤"])
        self.assertTrue(any("22.735" in item for item in issues_b), issues_b)

        # 场景 C：源页窄表格把 22.735 与 طن 拆成相邻两行
        issues_c = check_page_units(["22.735", "طن"], ["22735 KG", "数量: 22.735 公斤"])
        self.assertTrue(any("22.735" in item and "吨" in item for item in issues_c), issues_c)

        # 场景 D：src_pairs 为空，但译图自身同页既有 22.735 吨又有 22.735 公斤（不再被空 src_pairs 提前 return 放过）
        issues_d = check_page_units(["22.735"], ["22.735 吨", "数量: 22.735 公斤"])
        self.assertTrue(any("22.735" in item for item in issues_d), issues_d)

        # 场景 E：源页只有无歧义吨词 طن（未和数字同行），译图丢掉全部吨单位却把 22.735 写成公斤
        issues_e = check_page_units(["الوزن الإجمالي", "طن"], ["数量: 22.735 公斤"])
        self.assertTrue(any("22.735" in item for item in issues_e), issues_e)

        # 干净页零误报：正常 22.735 吨 + 22735 KG、常规 0.5 kg + 500 kg 清单、法语物主代词 ton + 2.5 kg
        self.assertEqual(check_page_units(["22.735"], ["22.735 吨", "22735 KG"]), [])
        self.assertEqual(check_page_units(["Item A", "Item B"], ["0.5 kg", "500 kg"]), [])
        self.assertEqual(check_page_units(["Vérifie ton compte"], ["核对你的账户", "2.5 kg"]), [])


class InventedSentenceTests(unittest.TestCase):
    def test_invented_customs_note_caught_in_row_and_page(self) -> None:
        self.assertTrue(check_row_invented_note("وتفضلوا بقبول فائق الإحترام،،،", "（注：此发票仅用于海关目的）"))
        issue = check_translation_row("وتفضلوا بقبول فائق الإحترام،،،", "（注：此发票仅用于海关目的）")
        self.assertIsNotNone(issue)
        assert issue is not None
        self.assertEqual(issue.reason, "invented_text")

        verdict = verify_redrawn_page(
            source_texts=["فاتورة تصدير", "وتفضلوا بقبول فائق الإحترام،،،"],
            approved_targets=["出口发票", "此致敬礼。"],
            output_texts=["出口发票", "（注：此发票仅用于海关目的）", "此致敬礼。"],
        )
        self.assertIn(PDF_QC_INVENTED_TEXT, verdict.flags)
        self.assertTrue(any("海关目的" in s for s in verdict.invented_sentences))

    def test_legitimate_source_note_not_flagged(self) -> None:
        self.assertEqual(check_row_invented_note("Note: for customs clearance", "（注：用于海关清关）"), "")
        verdict = verify_redrawn_page(
            source_texts=["Note: for customs clearance"],
            approved_targets=["（注：用于海关清关）"],
            output_texts=["（注：用于海关清关）"],
        )
        self.assertFalse(verdict.has_issues)

    def test_duplicated_origin_certification_sentence_caught(self) -> None:
        cert_src = "تشهد بأن البضاعة المدونة في هذه الفاتورة هي من منشأ الكويت"
        cert_zh = "兹证明本发票所列货物原产于科威特。"
        verdict = verify_redrawn_page(
            source_texts=["وتفضلوا بقبول فائق الإحترام،،،", cert_src],
            approved_targets=["此致敬礼。", cert_zh],
            output_texts=[cert_zh, cert_zh],
        )
        self.assertIn(PDF_QC_INVENTED_TEXT, verdict.flags)
        self.assertTrue(any("重复出现" in s for s in verdict.invented_sentences))

        # 原页只出现一次、译图也只出现一次时零误报
        clean = verify_redrawn_page(
            source_texts=["وتفضلوا بقبول فائق الإحترام،،،", cert_src],
            approved_targets=["此致敬礼。", cert_zh],
            output_texts=["此致敬礼。", cert_zh],
        )
        self.assertFalse(clean.has_issues)

    def test_paraphrased_extra_origin_attestation_caught(self) -> None:
        cert_src = "تشهد بأن البضاعة المدونة في هذه الفاتورة هي من منشأ الكويت"
        cert_zh = "兹证明本发票所载货物原产于科威特"
        verdict = verify_redrawn_page(
            source_texts=["وتفضلوا بقبول فائق الإحترام،،،", cert_src],
            approved_targets=["顺致崇高敬意", cert_zh],
            output_texts=[
                "特此证明：上述货物在科威特境内生产。",
                cert_zh,
            ],
            unlisted_prose_count=2,
        )
        self.assertIn(PDF_QC_INVENTED_TEXT, verdict.flags)
        self.assertTrue(
            any("上述货物在科威特境内生产" in s for s in verdict.invented_sentences),
            verdict.invented_sentences,
        )
        self.assertNotIn(cert_zh, verdict.invented_sentences)

    def test_document_context_bleed_through_caught(self) -> None:
        verdict = verify_redrawn_page(
            source_texts=["Export Invoice", "Weight: 22735 KG"],
            approved_targets=["出口发票", "重量：22735 KG"],
            output_texts=[
                "出口发票",
                "货物：通用型聚苯乙烯模板 - 生产国 - 科威特",
                "重量：22735 KG",
            ],
            document_context="本文件为科威特出口发票，货物：通用型聚苯乙烯模板，生产国：科威特。",
        )
        self.assertIn(PDF_QC_INVENTED_TEXT, verdict.flags)

    def test_similar_numbered_paragraphs_not_flagged_as_duplicates(self) -> None:
        lines = [
            "Paragraph 1: the limit of f(x) approaches zero along the boundary.",
            "Paragraph 2: the limit of f(x) approaches zero along the boundary.",
            "Paragraph 3: the limit of f(x) approaches zero along the boundary.",
        ]
        self.assertEqual(check_page_invented_sentences(lines, lines, lines), [])

    def test_repo_pdf_regression_pages_produce_zero_false_alarms_when_clean(self) -> None:
        import pymupdf as fitz

        from core.formats.pdf.pdf_vector.extract import native_rows

        root = Path(__file__).resolve().parents[1]
        fixtures = [
            root / "tests" / "quality_bench" / "readme_samples" / "paper.pdf",
            root / "agent" / "testing" / "samples" / "fb28-general" / "code.pdf",
            root / "agent" / "testing" / "samples" / "fb28-general" / "math.pdf",
        ]
        checked_pages = 0
        for pdf_path in fixtures:
            if not pdf_path.is_file():
                continue
            with fitz.open(pdf_path) as doc:
                for idx in range(len(doc)):
                    checked_pages += 1
                    texts = [
                        row["source_text"]
                        for row in native_rows(doc[idx], 200.0)
                        if row.get("source_text")
                    ]
                    verdict = verify_redrawn_page(
                        source_texts=texts,
                        approved_targets=texts,
                        output_texts=texts,
                    )
                    self.assertFalse(
                        verdict.has_issues,
                        f"{pdf_path.name} p{idx + 1} 误报：{verdict.flags} {verdict.message}",
                    )
        self.assertGreaterEqual(checked_pages, 1)


class PreReadAndPromptTests(unittest.TestCase):
    def test_translate_rows_blocks_mutated_digits_unit_swap_invented_note_and_unsure_digits(self) -> None:
        rows = [
            {"source_text": "7027185045", "origin": "model_read", "display_rotation": 0, "model_read_unsure": True, "unsure_numeric": True},
            {"source_text": "الرقم الوطني: 7027185045", "origin": "model_read", "display_rotation": 0},
            {"source_text": "22.735 طن", "origin": "model_read", "display_rotation": 0},
            {"source_text": "وتفضلوا بقبول فائق الإحترام،،،", "origin": "model_read", "display_rotation": 0},
            {"source_text": "الوزن: 22735 KG", "origin": "model_read", "display_rotation": 0},
            {"source_text": "المصدر: شركة الأشغال", "origin": "model_read", "display_rotation": 0},
        ]

        def fake_translate(texts, prompt, **_extra):
            mapping = {
                "الرقم الوطني: 7027185045": "统一编号：702718504",
                "22.735 طن": "22.735 公斤",
                "وتفضلوا بقبول فائق الإحترام،،،": "（注：此发票仅用于海关目的）",
                "الوزن: 22735 KG": "重量：22738 KG",
                "المصدر: شركة الأشغال": "发件人：工程公司",
            }
            return {t: mapping[t] for t in texts if t in mapping}

        pairs = ptl.translate_rows(rows, translate=fake_translate, profile=None, source_lang="ar", target_lang="zh")
        self.assertEqual(pairs, [("المصدر: شركة الأشغال", "发件人：工程公司")])
        self.assertEqual(rows[0]["decision_reason"], "unsure_numeric")
        self.assertEqual(rows[1]["decision_reason"], "numeric_mismatch")
        self.assertEqual(rows[2]["decision_reason"], "unit_mismatch")
        self.assertEqual(rows[3]["decision_reason"], "invented_text")
        self.assertEqual(rows[4]["decision_reason"], "numeric_mismatch")

    def test_ocr_vision_digit_conflict_marks_row_and_keeps_it_out_of_pairs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page_pdf = root / "page.pdf"
            import pymupdf as fitz

            doc = fitz.open()
            doc.new_page(width=612, height=792)
            doc.save(page_pdf)
            doc.close()

            rows = [
                {
                    "source_text": "7027185045",
                    "origin": "ocr",
                    "engine": "ppocr",
                    "ocr_score": 0.96,
                    "display_box": [100, 100, 300, 130],
                    "display_rotation": 0,
                }
            ]

            def ask(_instructions, _user, _images):
                return json.dumps({"boxes": [{"id": 1, "text": "702718504", "unsure": False}]})

            ptl.read_boxes_with_model(rows, page_pdf, root / "read", ask)
            self.assertTrue(rows[0].get("ocr_vision_digit_conflict"))
            pairs = ptl.translate_rows(rows, translate=lambda ts, _p, **_: {}, profile=None, source_lang="en", target_lang="zh")
            self.assertEqual(pairs, [])
            self.assertEqual(rows[0]["decision"], "review")
            self.assertEqual(rows[0]["decision_reason"], "unsure_numeric")

    def test_prompts_forbid_invented_text_and_context_rendering(self) -> None:
        self.assertIn("watermark", ptl.READ_BOXES_PROMPT)
        prompt = build_pdf_image_translation_prompt(
            "简体中文",
            target_lang_code="zh",
            page_translations=[("22.735 طن", "22.735 吨")],
            document_context="科威特出口发票，货物为聚苯乙烯。",
        )
        self.assertIn("never draw, print, or add any wording from this context", prompt)
        self.assertIn("Never convert or swap measurement units", prompt)
        self.assertIn("duplicate a sentence into another region", prompt)


class _SequenceImageClient:
    def __init__(self, results: list) -> None:
        self.results = list(results)
        self.calls: list[dict] = []

    def generate_page(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results[min(len(self.calls) - 1, len(self.results) - 1)]
        if isinstance(result, Exception):
            raise result
        return result


class RunnerPostRedrawIntegrationTests(unittest.TestCase):
    def _run_page(
        self,
        *,
        image_results: list,
        ocr_outputs: list[list[str]] | None,
        check_ctx: PageTextCheckContext,
        max_attempts: int = 3,
        document_context: str = "",
    ) -> tuple[PdfPageRecord, _SequenceImageClient, PdfImageTranslationRunner]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        settings = AppSettings(target_lang="zh")
        settings.pdf.target_lang = "zh"
        settings.pdf.review_enabled = False
        settings.output.use_custom_output_dir = True
        settings.output.custom_output_dir = str(root / "out")
        settings.pdf.page_generation_concurrency = 1
        settings.image_model_role.source_role = SOURCE_INDEPENDENT
        settings.image_model_role.cloud_provider = "custom_openai"
        settings.image_model_role.cloud_model = "gpt-image-2.6-flare"
        settings.image_model_role.cloud_base_url = "https://images.example/v1"

        ocr_call = {"i": 0}
        ocr_reader = None
        if ocr_outputs is not None:
            def _fake_ocr(_gray):
                idx = min(ocr_call["i"], len(ocr_outputs) - 1)
                ocr_call["i"] += 1
                return [{"source_text": line} for line in ocr_outputs[idx]]

            ocr_reader = _fake_ocr

        client = _SequenceImageClient(image_results)
        hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=ocr_reader)
        runner = PdfImageTranslationRunner(
            [],
            settings,
            source_root=root,
            image_client=client,
            task_logger_enabled=False,
            page_text_hooks=hooks,
        )
        source_img = root / "page_002.png"
        source_img.write_bytes(_page_png())
        source_pdf = root / "invoice.pdf"
        source_pdf.write_bytes(b"%PDF-1.4\n")

        # 预填预读基线与缓存清单，直接测重绘后把关与一次重试/兜底流程
        key = (str(source_pdf), 2)
        runner._page_text_cache[key] = [("22.735 طن", "22.735 吨"), ("22735 KG", "22735 KG")]
        runner._page_text_contexts[key] = check_ctx

        record = PdfPageRecord(
            page_number=2,
            source_image_path=str(source_img),
            file_name="invoice.pdf",
            status="rendered",
            source_width_px=A4[0],
            source_height_px=A4[1],
            page_width_pt=595,
            page_height_pt=842,
        )
        with patch("core.model_roles.get_key", return_value="secret"):
            model_config = resolve_effective_model_config(settings, ROLE_IMAGE)
            runner._generate_page_attempts(
                record,
                2,
                root / "translated",
                root / "candidates",
                max_attempts,
                WeightedApiScheduler(1),
                WeightedApiScheduler(1),
                model_config,
                None,
                document_context=document_context,
                page_source=str(source_pdf),
            )
        return record, client, runner

    def test_bad_digits_retry_once_and_clean_retry_ships_without_flags(self) -> None:
        ctx = PageTextCheckContext(
            source_texts=["7027185045", "22.735 طن", "22735 KG"],
            approved_targets=["7027185045", "22.735 吨", "22735 KG"],
        )
        img1 = _page_png()
        img2 = _page_png()
        page, client, _runner = self._run_page(
            image_results=[img1, img2],
            ocr_outputs=[
                ["702718504", "22.735 公斤", "22738 KG", "（注：此发票仅用于海关目的）"],
                ["7027185045", "22.735 吨", "22735 KG"],
            ],
            check_ctx=ctx,
            max_attempts=3,
        )
        self.assertEqual(len(client.calls), 2)
        self.assertIn("7027185045", client.calls[1]["review_feedback"])
        self.assertIn("22735", client.calls[1]["review_feedback"])
        self.assertIn("22738", client.calls[1]["review_feedback"])
        self.assertEqual(page.status, "success")
        self.assertFalse(page.placeholder)
        self.assertEqual(page.quality_flags, [])

    def test_persistent_mismatch_stops_after_one_retry_keeps_page_and_flags_review(self) -> None:
        ctx = PageTextCheckContext(
            source_texts=["7027185045", "22.735 طن", "22735 KG"],
            approved_targets=["7027185045", "22.735 吨", "22735 KG"],
        )
        bad_ocr = ["702718504", "22.735 公斤", "22738 KG", "发票编号：2616100006"]
        page, client, runner = self._run_page(
            image_results=[_page_png(), _page_png(), _page_png()],
            ocr_outputs=[bad_ocr, bad_ocr],
            check_ctx=ctx,
            max_attempts=3,
        )
        # 最多重绘 2 次（共最多 3 次尝试），绝不丢页或留白
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(page.attempts, 3)
        self.assertEqual(page.status, "success")
        self.assertFalse(page.placeholder)
        self.assertTrue(Path(page.translated_image_path).is_file())
        self.assertIn(PDF_QC_NUMBER_MISMATCH, page.quality_flags)
        self.assertIn(PDF_QC_UNIT_MISMATCH, page.quality_flags)
        self.assertIn("请核对数字", page.quality_message)

        # 文件级计数、复核原因、报告与任务中心摘要全部可见「需复核」与「请核对数字」
        file_rec = PdfFileRecord(
            name="invoice.pdf",
            source_path="invoice.pdf",
            relative_path="invoice.pdf",
            page_count=1,
            translated_pdf_path="invoice_zh.pdf",
            pages=[page],
        )
        runner._refresh_file_record_counts(file_rec)
        self.assertEqual(file_rec.quality_flagged_page_count, 1)
        self.assertEqual(file_rec.suspect_adopted_page_count, 1)
        self.assertTrue(record_review_reasons(file_rec))
        issues = _summary_issues([file_rec])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["severity"], "needs_review")
        self.assertIn("请核对数字", issues[0]["problem"])
        from core.formats.pdf.pdf_models import PdfTaskSummary

        summary = PdfTaskSummary(
            status=PDF_OUTPUT_STATE_NEEDS_REVIEW,
            output_dir="out",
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
            files=[file_rec],
        )
        report = _summary_to_report(summary)
        self.assertIn("请核对数字", report)

    def test_retry_error_falls_back_to_first_image_with_notice(self) -> None:
        ctx = PageTextCheckContext(
            source_texts=["22735 KG"],
            approved_targets=["22735 KG"],
        )
        page, client, _runner = self._run_page(
            image_results=[_page_png(), RuntimeError("upstream 502")],
            ocr_outputs=[["22738 KG"]],
            check_ctx=ctx,
            max_attempts=2,
        )
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(page.status, "success")
        self.assertFalse(page.placeholder)
        self.assertIn(PDF_QC_NUMBER_MISMATCH, page.quality_flags)
        self.assertIn("请核对数字", page.quality_message)

    def test_clean_page_gets_no_flag_and_no_retry(self) -> None:
        ctx = PageTextCheckContext(
            source_texts=["7027185045", "22.735 طن", "22735 KG", "1,955.810 KD"],
            approved_targets=["7027185045", "22.735 吨", "22735 KG", "1,955.810 KD"],
        )
        page, client, runner = self._run_page(
            image_results=[_page_png()],
            ocr_outputs=[["7027185045", "22.735 吨", "22735 KG", "1955.810 KD"]],
            check_ctx=ctx,
            max_attempts=3,
        )
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(page.status, "success")
        self.assertEqual(page.quality_flags, [])
        file_rec = PdfFileRecord(
            name="invoice.pdf",
            source_path="invoice.pdf",
            relative_path="invoice.pdf",
            page_count=1,
            translated_pdf_path="invoice_zh.pdf",
            status=PDF_OUTPUT_STATE_COMPLETED,
            pages=[page],
        )
        runner._refresh_file_record_counts(file_rec)
        self.assertEqual(file_rec.quality_flagged_page_count, 0)
        self.assertEqual(file_rec.suspect_adopted_page_count, 0)
        self.assertEqual(record_review_reasons(file_rec), [])

    def test_pre_read_unsure_digits_surface_notice_without_wasting_retry_when_no_ocr(self) -> None:
        ctx = PageTextCheckContext(
            source_texts=["فاتورة رقم: 26161008573"],
            approved_targets=["发票编号：26161008573"],
            pre_read_issues=["有 2 处水印遮挡或识别存疑的数字"],
        )
        page, client, _runner = self._run_page(
            image_results=[_page_png()],
            ocr_outputs=None,
            check_ctx=ctx,
            max_attempts=3,
        )
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(page.status, "success")
        self.assertIn(PDF_QC_NUMBER_MISMATCH, page.quality_flags)
        self.assertIn("请核对数字", page.quality_message)


class WatermarkPromptAndScanOverlayFallbackTests(unittest.TestCase):
    def test_both_image_prompts_forbid_translating_or_redrawing_watermarks(self) -> None:
        list_prompt = build_pdf_image_translation_prompt(
            "简体中文",
            target_lang_code="zh",
            page_translations=[("Export Invoice", "出口发票")],
        )
        plain_prompt = build_pdf_image_translation_prompt(
            "简体中文",
            target_lang_code="zh",
        )
        for prompt in (list_prompt, plain_prompt):
            self.assertIn("background or diagonal watermarks", prompt)
            self.assertIn("never translate, redraw, or turn watermarks", prompt)

    def test_cached_reread_reuses_vision_readings_without_second_call(self) -> None:
        settings = AppSettings(target_lang="zh")
        runner = PdfImageTranslationRunner([], settings, task_logger_enabled=False)
        first_rows = [
            {
                "origin": "model_read",
                "ocr_text": "702718504",
                "source_text": "7027185045",
                "display_box": [100.0, 200.0, 260.0, 224.0],
                "model_read_unsure": True,
                "unsure_numeric": True,
                "ocr_vision_digit_conflict": True,
            },
            {
                "origin": "model_read",
                "ocr_text": "فاتورة تصدير",
                "source_text": "فاتورة تصدير",
                "display_box": [300.0, 120.0, 480.0, 148.0],
            },
        ]
        runner._cache_page_reread_rows("/tmp/invoice.pdf", 2, first_rows)

        fresh_rows = [
            {
                "origin": "ocr",
                "source_text": "702718504",
                "display_box": [101.0, 200.0, 260.0, 224.0],
            },
            {
                "origin": "ocr",
                "source_text": "فاتورة تصدير",
                "display_box": [300.0, 121.0, 480.0, 148.0],
            },
        ]
        applied = runner._apply_cached_reread("/tmp/invoice.pdf", 2, fresh_rows)
        self.assertTrue(applied)
        self.assertEqual(fresh_rows[0]["origin"], "model_read")
        self.assertEqual(fresh_rows[0]["source_text"], "7027185045")
        self.assertTrue(fresh_rows[0].get("unsure_numeric"))
        self.assertTrue(fresh_rows[0].get("ocr_vision_digit_conflict"))
        self.assertEqual(fresh_rows[1]["origin"], "model_read")

    def test_scan_overlay_keeps_original_pixels_for_numbers_and_unsure_rows(self) -> None:
        from PIL import ImageChops, ImageFont

        from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf
        from core.formats.pdf.pdf_vector import find_cjk_font, translate_page_inplace
        from core.formats.pdf.pdf_vector.common import fitz

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img_path = root / "invoice_scan.png"
            pdf_path = root / "invoice_scan.pdf"
            im = Image.new("RGB", (1100, 800), (248, 248, 248))
            draw = ImageDraw.Draw(im)
            font = ImageFont.load_default(30)
            lines = [
                ("Export Invoice", 80, 70),
                ("22735 KG", 80, 200),
                ("7027185045", 80, 330),
                ("Quantity 22.735 ton", 80, 460),
            ]
            boxes: dict[str, tuple[float, float, float, float]] = {}
            for text, x, y in lines:
                draw.text((x, y), text, font=font, fill=(20, 20, 20))
                boxes[text] = draw.textbbox((x, y), text, font=font)
            im.save(img_path)
            wrap_image_as_pdf(img_path, pdf_path)

            def fake_ocr(gray, progress=None, **_kw):
                k = gray.size[0] / 1100.0
                return [
                    {
                        "origin": "ocr",
                        "source_text": text,
                        "display_box": [v * k for v in box],
                        "display_rotation": 0,
                        "words": None,
                        "ocr_score": 0.98,
                        "source_passes": ["ppocr_h"],
                        "clipped": False,
                        "engine": "ppocr",
                    }
                    for text, box in boxes.items()
                ]

            def fake_reread(rows, _page_pdf, _work_dir):
                for row in rows:
                    if row["source_text"] == "7027185045":
                        row["origin"] = "model_read"
                        row["unsure_numeric"] = True
                        row["model_read_unsure"] = True

            target_lang = "zh" if find_cjk_font() else "en"
            expected_title = "出口发票" if target_lang == "zh" else "Commercial Invoice"

            def fake_translate(texts, _prompt, **_kw):
                out = {}
                for t in texts:
                    if "Export Invoice" in t:
                        out[t] = expected_title
                    elif "22.735" in t:
                        # 故意返回错误单位 公斤，验证 scan_page 把关会拦下并保留原文像素
                        out[t] = "数量 22.735 公斤" if target_lang == "zh" else "Quantity 22.735 kg"
                    else:
                        out[t] = t
                return out

            result = translate_page_inplace(
                pdf_path,
                0,
                root / "work",
                translate=fake_translate,
                ocr_reader=fake_ocr,
                source_lang="en",
                target_lang=target_lang,
                scan_page=True,
                reread=fake_reread,
            )
            self.assertTrue(result.ok, result.error)
            self.assertEqual(result.written, 1)
            with fitz.open(result.output_pdf) as doc:
                text = doc[0].get_text()
                self.assertIn(expected_title, text)
                self.assertNotIn("公斤", text)
                self.assertNotIn("22.735 kg", text)
                pix = doc[0].get_pixmap(matrix=fitz.Matrix(1100.0 / doc[0].rect.width, 800.0 / doc[0].rect.height), alpha=False)
            rendered = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).resize(im.size)
            # 纯数字 22735 KG、存疑数字 7027185045、单位错换被拦下的 22.735 ton 均保持原图底像素
            for kept_key in ("22735 KG", "7027185045", "Quantity 22.735 ton"):
                bx = boxes[kept_key]
                diff = ImageChops.difference(im.crop(bx), rendered.crop(bx))
                max_diff = max(
                    int(item[1]) if isinstance(item, tuple) else int(item)
                    for item in diff.getextrema()
                )
                self.assertLessEqual(
                    max_diff,
                    25,
                    f"{kept_key} pixels should stay untouched",
                )

    def test_runner_falls_back_to_scan_overlay_when_number_mismatch_persists_and_assembles_it(self) -> None:
        from types import SimpleNamespace

        from core.formats.pdf.pdf_models import PdfTaskSummary
        from core.formats.pdf.pdf_routes import KIND_SCAN, PageKind
        from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf
        from core.formats.pdf.pdf_vector.runner import InplaceResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_img = root / "src_p2.png"
            src_img.write_bytes(_page_png())
            src_pdf = root / "invoice.pdf"
            wrap_image_as_pdf(src_img, src_pdf)
            overlay_pdf = root / "overlay_p2.pdf"
            wrap_image_as_pdf(src_img, overlay_pdf)
            # 给 overlay_pdf 写入唯一标识文本，用来证明最终装配的 PDF 导入了原图覆盖页而不是错误重绘图
            import pymupdf as fitz

            with fitz.open(overlay_pdf) as d:
                d[0].insert_text((60, 60), "OVERLAY_KEPT_22735_KG", fontsize=14)
                d.save(overlay_pdf.with_name("overlay_marked.pdf"))
            overlay_marked = overlay_pdf.with_name("overlay_marked.pdf")

            bad_redrawn = root / "translated" / "page_002.png"
            bad_redrawn.parent.mkdir(parents=True, exist_ok=True)
            bad_redrawn.write_bytes(_page_png())

            settings = AppSettings(target_lang="zh")
            settings.pdf.target_lang = "zh"
            settings.output.use_custom_output_dir = True
            settings.output.custom_output_dir = str(root / "out")

            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=lambda _g, **_kw: [])
            runner = PdfImageTranslationRunner(
                [],
                settings,
                source_root=root,
                task_logger_enabled=False,
                page_text_hooks=hooks,
            )
            runner._document_kinds[str(src_pdf)] = SimpleNamespace(pages=[PageKind(1, KIND_SCAN, False)])

            page = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_img),
                translated_image_path=str(bad_redrawn),
                file_name="invoice.pdf",
                status="success",
                attempts=2,
                quality_flags=[PDF_QC_NUMBER_MISMATCH],
                quality_message="译图数字与原文不一致（缺失 22735；多出或改动 22738），请核对数字",
                source_width_px=A4[0],
                source_height_px=A4[1],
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
                translated_pages_dir=bad_redrawn.parent,
                translated_pdf_path=root / "out" / "invoice_zh.pdf",
            )
            prepared.translated_pdf_path.parent.mkdir(parents=True, exist_ok=True)

            called_kwargs: list[dict] = []

            def fake_inplace(*_args, **kwargs):
                called_kwargs.append(kwargs)
                return InplaceResult(ok=True, output_pdf=str(overlay_marked), written=6, kept=4)

            with (
                patch("core.formats.pdf.pdf_vector.translate_page_inplace", side_effect=fake_inplace),
                patch.object(runner, "_pdf_component_ready", return_value=True),
            ):
                runner._fallback_image_number_mismatch_pages([prepared])

            self.assertEqual(len(called_kwargs), 1)
            self.assertTrue(called_kwargs[0]["scan_page"])
            self.assertTrue(page.inplace_requested)
            self.assertEqual(page.inplace_status, "done")
            self.assertEqual(page.inplace_pdf_path, str(overlay_marked))
            self.assertEqual(page.previous_image_path, str(bad_redrawn))
            self.assertTrue(Path(page.translated_image_path).is_file())
            self.assertIn(PDF_QC_NUMBER_MISMATCH, page.quality_flags)
            self.assertIn("请核对数字", page.quality_message)
            self.assertIn("原图覆盖", page.quality_message)
            self.assertTrue(runner._scan_overlay_done(record, page))

            # 装配出来的最终 PDF 必须导入原图覆盖单页（包含 OVERLAY_KEPT_22735_KG），而非错误重绘图
            runner._assemble_translated_pdf(record, prepared.translated_pdf_path)
            with fitz.open(prepared.translated_pdf_path) as out_doc:
                self.assertEqual(len(out_doc), 1)
                self.assertIn("OVERLAY_KEPT_22735_KG", out_doc[0].get_text())

            runner._refresh_file_record_counts(record)
            self.assertEqual(record.quality_flagged_page_count, 1)
            self.assertEqual(record.suspect_adopted_page_count, 1)
            self.assertTrue(record_review_reasons(record))
            issues = _summary_issues([record])
            self.assertTrue(any(i["severity"] == "needs_review" and "请核对数字" in i["problem"] for i in issues))
            summary = PdfTaskSummary(
                status=PDF_OUTPUT_STATE_NEEDS_REVIEW,
                output_dir="out",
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
            self.assertIn("请核对数字", _summary_to_report(summary))

    def test_overlay_fallback_failure_rolls_back_to_flagged_redrawn_image_and_clean_page_is_untouched(self) -> None:
        from types import SimpleNamespace

        from core.formats.pdf.pdf_routes import KIND_SCAN, PageKind
        from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf
        from core.formats.pdf.pdf_vector.runner import InplaceResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_img = root / "src.png"
            src_img.write_bytes(_page_png())
            src_pdf = root / "invoice.pdf"
            wrap_image_as_pdf(src_img, src_pdf)
            redrawn_p1 = root / "translated" / "page_001.png"
            redrawn_p2 = root / "translated" / "page_002.png"
            redrawn_p1.parent.mkdir(parents=True, exist_ok=True)
            redrawn_p1.write_bytes(_page_png())
            redrawn_p2.write_bytes(_page_png())

            settings = AppSettings(target_lang="zh")
            settings.pdf.target_lang = "zh"
            hooks = InplaceHooks(translate=lambda ts, _p, **_: {}, ocr_reader=lambda _g, **_kw: [])
            runner = PdfImageTranslationRunner(
                [],
                settings,
                source_root=root,
                task_logger_enabled=False,
                page_text_hooks=hooks,
            )
            runner._document_kinds[str(src_pdf)] = SimpleNamespace(
                pages=[PageKind(1, KIND_SCAN, False), PageKind(2, KIND_SCAN, False)]
            )

            clean_p1 = PdfPageRecord(
                page_number=1,
                source_image_path=str(src_img),
                translated_image_path=str(redrawn_p1),
                file_name="invoice.pdf",
                status="success",
                attempts=1,
                quality_flags=[],
                quality_message="",
            )
            bad_p2 = PdfPageRecord(
                page_number=2,
                source_image_path=str(src_img),
                translated_image_path=str(redrawn_p2),
                file_name="invoice.pdf",
                status="success",
                attempts=2,
                quality_flags=[PDF_QC_NUMBER_MISMATCH],
                quality_message="译图数字与原文不一致（缺失 22735），请核对数字",
            )
            record = PdfFileRecord(
                name="invoice.pdf",
                source_path=str(src_pdf),
                relative_path="invoice.pdf",
                source_copy_path=str(src_pdf),
                page_count=2,
                pages=[clean_p1, bad_p2],
            )
            prepared = SimpleNamespace(
                item=SimpleNamespace(path=src_pdf),
                record=record,
                translated_pages_dir=redrawn_p1.parent,
            )

            calls: list[int] = []

            def fail_inplace(_src, page_idx, *_args, **_kw):
                calls.append(page_idx)
                return InplaceResult(ok=False, error="自检没有通过")

            with (
                patch("core.formats.pdf.pdf_vector.translate_page_inplace", side_effect=fail_inplace),
                patch.object(runner, "_pdf_component_ready", return_value=True),
            ):
                runner._fallback_image_number_mismatch_pages([prepared])

            # 干净的第 1 页完全不触碰；第 2 页覆盖失败后回滚到带复核标记的重绘页，绝不丢页
            self.assertEqual(calls, [1])
            self.assertFalse(clean_p1.inplace_requested)
            self.assertEqual(clean_p1.quality_flags, [])
            self.assertFalse(bad_p2.inplace_requested)
            self.assertEqual(bad_p2.inplace_status, "")
            self.assertEqual(bad_p2.translated_image_path, str(redrawn_p2))
            self.assertIn(PDF_QC_NUMBER_MISMATCH, bad_p2.quality_flags)
            self.assertIn("请核对数字", bad_p2.quality_message)

    def test_scan_overlay_keeps_unconfirmed_rtl_ocr_rows_untouched_and_allows_vision_confirmed_rows(self) -> None:
        from PIL import Image, ImageChops, ImageDraw, ImageFont

        from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf
        from core.formats.pdf.pdf_vector import find_cjk_font, translate_page_inplace
        from core.formats.pdf.pdf_vector.common import fitz

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            im = Image.new("RGB", (1100, 800), (242, 238, 228))
            draw = ImageDraw.Draw(im)
            font = ImageFont.load_default(30)
            boxes: dict[str, tuple[int, int, int, int]] = {}

            def put(key: str, text: str, x: int, y: int) -> None:
                draw.text((x, y), text, font=font, fill=(30, 30, 30))
                b = draw.textbbox((x, y), text, font=font)
                boxes[key] = (int(b[0]), int(b[1]), int(b[2]), int(b[3]))

            # 模拟阿拉伯文 OCR 漏读了数字 26161008573 与 27（但框覆盖了原图数字像素）
            put("title", "Commercial Invoice", 80, 70)
            put("rtl_inv", "26161008573 Invoice", 80, 210)
            put("rtl_qty", "Total 27 Bags", 80, 340)
            put("rtl_confirmed", "Total 27 Confirmed", 80, 470)

            img_path = root / "scan_rtl.jpg"
            im.save(img_path, quality=92)
            pdf_path = root / "scan_rtl.pdf"
            wrap_image_as_pdf(img_path, pdf_path)

            def fake_reader(gray, progress=None, **_kw):
                if progress:
                    progress(1, 1)
                k = gray.size[0] / 1100.0
                return [
                    {
                        "origin": "ocr",
                        "source_text": "Commercial Invoice",
                        "display_box": [v * k for v in boxes["title"]],
                        "display_rotation": 0,
                        "words": None,
                        "ocr_score": 0.98,
                        "source_passes": ["ppocr_h"],
                        "clipped": False,
                        "engine": "ppocr",
                    },
                    {
                        "origin": "ocr",
                        "source_text": "فاتورة رقم",
                        "display_box": [v * k for v in boxes["rtl_inv"]],
                        "display_rotation": 0,
                        "words": None,
                        "ocr_score": 0.97,
                        "source_passes": ["ppocr_h"],
                        "clipped": False,
                        "engine": "ppocr",
                    },
                    {
                        "origin": "ocr",
                        "source_text": "إجمالي الكميةكيس",
                        "display_box": [v * k for v in boxes["rtl_qty"]],
                        "display_rotation": 0,
                        "words": None,
                        "ocr_score": 0.94,
                        "source_passes": ["ppocr_h"],
                        "clipped": False,
                        "engine": "ppocr",
                    },
                    {
                        "origin": "ocr",
                        "source_text": "إجمالي الكميةكيس مؤكد",
                        "display_box": [v * k for v in boxes["rtl_confirmed"]],
                        "display_rotation": 0,
                        "words": None,
                        "ocr_score": 0.94,
                        "source_passes": ["ppocr_h"],
                        "clipped": False,
                        "engine": "ppocr",
                    },
                ]

            fake_reader.packs = frozenset({"arabic"})  # type: ignore[attr-defined]

            def fake_reread(rows, _page_pdf, _work_dir):
                # 模拟仅第 4 行获得看图模型逐框确认（读出 27），第 2/3 行未确认（仍为 ocr）
                for r in rows:
                    if r["source_text"] == "إجمالي الكميةكيس مؤكد":
                        r["source_text"] = "إجمالي الكمية: 27 كيس."
                        r["origin"] = "model_read"

            target_lang = "zh" if find_cjk_font() else "en"
            mapping = (
                {
                    "Commercial Invoice": "商业发票",
                    "فاتورة رقم": "发票编号",
                    "إجمالي الكميةكيس": "总数量 袋",
                    "إجمالي الكمية: 27 كيس.": "总数量：27 袋。",
                }
                if target_lang == "zh"
                else {
                    "Commercial Invoice": "Export Invoice",
                    "فاتورة رقم": "Invoice Number",
                    "إجمالي الكميةكيس": "Total Qty Bags",
                    "إجمالي الكمية: 27 كيس.": "Total: 27 Bags.",
                }
            )

            def fake_translate(texts, _prompt, **_kw):
                return {t: mapping.get(t, t) for t in texts}

            result = translate_page_inplace(
                pdf_path,
                0,
                root / "work",
                translate=fake_translate,
                ocr_reader=fake_reader,
                source_lang="ar",
                target_lang=target_lang,
                scan_page=True,
                reread=fake_reread,
            )
            self.assertTrue(result.ok)
            with fitz.open(result.output_pdf) as doc:
                text = doc[0].get_text()
                self.assertIn(mapping["Commercial Invoice"], text)
                self.assertIn(mapping["إجمالي الكمية: 27 كيس."], text)
                self.assertNotIn(mapping["فاتورة رقم"], text)
                self.assertNotIn(mapping["إجمالي الكميةكيس"], text)
                pix = doc[0].get_pixmap(
                    matrix=fitz.Matrix(1100.0 / doc[0].rect.width, 800.0 / doc[0].rect.height),
                    alpha=False,
                )
            rendered = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).resize(im.size)
            for kept_key in ("rtl_inv", "rtl_qty"):
                bx = boxes[kept_key]
                diff = ImageChops.difference(im.crop(bx), rendered.crop(bx))
                max_diff = max(
                    int(item[1]) if isinstance(item, tuple) else int(item)
                    for item in diff.getextrema()
                )
                self.assertLessEqual(max_diff, 25, f"{kept_key} original pixels must not be erased")

    def test_scan_overlay_catches_unread_digits_in_packed_non_rtl_ocr_box(self) -> None:
        from PIL import Image, ImageChops, ImageDraw, ImageFont

        from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf
        from core.formats.pdf.pdf_vector import find_cjk_font, translate_page_inplace
        from core.formats.pdf.pdf_vector.common import fitz

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            im = Image.new("RGB", (1100, 700), (242, 238, 228))
            draw = ImageDraw.Draw(im)
            font = ImageFont.load_default(30)
            boxes: dict[str, tuple[int, int, int, int]] = {}
            for key, text, y in (("clean", "Description", 80), ("packed", "Invoice number 26161008573", 240)):
                draw.text((80, y), text, font=font, fill=(30, 30, 30))
                b = draw.textbbox((80, y), text, font=font)
                boxes[key] = (int(b[0]), int(b[1]), int(b[2]), int(b[3]))

            img_path = root / "scan_pack.jpg"
            im.save(img_path, quality=92)
            pdf_path = root / "scan_pack.pdf"
            wrap_image_as_pdf(img_path, pdf_path)

            clean_w = boxes["clean"][2] - boxes["clean"][0]
            packed_w = boxes["packed"][2] - boxes["packed"][0]
            with fitz.open(pdf_path) as d_tmp:
                k200 = (d_tmp[0].rect.width * 200.0 / 72.0) / 1100.0

            def fake_reader(gray, progress=None, packs=(), own=""):
                if progress:
                    progress(1, 1)
                if packs:
                    # 模拟带语言包整页 OCR 漏掉了第 2 行的数字 26161008573
                    k = gray.size[0] / 1100.0
                    return [
                        {
                            "origin": "ocr",
                            "source_text": "Description",
                            "display_box": [v * k for v in boxes["clean"]],
                            "display_rotation": 0,
                            "words": None,
                            "ocr_score": 0.98,
                            "source_passes": ["ppocr_h"],
                            "clipped": False,
                            "engine": "ppocr",
                        },
                        {
                            "origin": "ocr",
                            "source_text": "Invoice label",
                            "display_box": [v * k for v in boxes["packed"]],
                            "display_rotation": 0,
                            "words": None,
                            "ocr_score": 0.96,
                            "source_passes": ["ppocr_h"],
                            "clipped": False,
                            "engine": "ppocr",
                        },
                    ]
                # 默认西文/数字 OCR 复检单行裁剪框时：宽框（Invoice number 26161008573）检出未读出数字
                threshold = ((clean_w + packed_w) / 2.0) * k200 + 64
                return [{"source_text": "26161008573"}] if gray.size[0] > threshold else [{"source_text": "Description"}]

            fake_reader.packs = frozenset({"arabic"})  # type: ignore[attr-defined]

            target_lang = "zh" if find_cjk_font() else "en"
            mapping = (
                {"Description": "货物描述", "Invoice label": "发票标签"}
                if target_lang == "zh"
                else {"Description": "Goods Info", "Invoice label": "Invoice Tag"}
            )

            def fake_translate(texts, _prompt, **_kw):
                return {t: mapping.get(t, t) for t in texts}

            result = translate_page_inplace(
                pdf_path,
                0,
                root / "work",
                translate=fake_translate,
                ocr_reader=fake_reader,
                source_lang="auto",
                target_lang=target_lang,
                scan_page=True,
            )
            self.assertTrue(result.ok)
            with fitz.open(result.output_pdf) as doc:
                text = doc[0].get_text()
                self.assertIn(mapping["Description"], text)
                self.assertNotIn(mapping["Invoice label"], text)
                pix = doc[0].get_pixmap(
                    matrix=fitz.Matrix(1100.0 / doc[0].rect.width, 700.0 / doc[0].rect.height),
                    alpha=False,
                )
            rendered = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).resize(im.size)
            diff = ImageChops.difference(im.crop(boxes["packed"]), rendered.crop(boxes["packed"]))
            max_diff = max(
                int(item[1]) if isinstance(item, tuple) else int(item)
                for item in diff.getextrema()
            )
            self.assertLessEqual(max_diff, 25, "packed OCR box with unread digits must keep original pixels")

    def test_reread_scan_rows_skips_duplicate_vision_call_after_preread_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = AppSettings(target_lang="zh")
            runner = PdfImageTranslationRunner([], settings, source_root=root, task_logger_enabled=False)
            runner._mark_page_reread_failed("doc.pdf", 2)
            rows = [{"origin": "ocr", "source_text": "فاتورة رقم", "display_box": [10, 10, 100, 30]}]
            with patch.object(runner, "_read_scanned_rows", side_effect=AssertionError("should skip")) as mocked:
                runner._reread_scan_rows("[doc.pdf] 第 2 页：", rows, root / "p.pdf", root / "w",
                                         source_path="doc.pdf", page_number=2)
                mocked.assert_not_called()


class UnitFrequencyAndDateFieldGuardTests(unittest.TestCase):
    """覆盖带单位数值频次、指标列频次与日期字段核对（全虚构样本）。"""

    @staticmethod
    def _mk_item(text: str, box: tuple[float, float, float, float], *, origin: str = "ocr", is_watermark: bool = False):
        from core.formats.pdf.pdf_image_ocr_patch import OcrItem, _extract_number_tokens

        return OcrItem(
            text=text,
            box=box,
            numbers=_extract_number_tokens(text),
            origin=origin,
            is_watermark=is_watermark,
        )

    def test_dropped_duplicated_unit_value_is_flagged(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import find_unverified_printed_numbers

        src_items = [
            self._mk_item("指标", (600.0, 200.0, 820.0, 230.0)),
            self._mk_item("检验结果", (860.0, 200.0, 1080.0, 230.0)),
            self._mk_item("边缘偏差不得超过10mm", (600.0, 420.0, 840.0, 455.0)),
            self._mk_item("距芯部1000mm内不应有10mm以上裂纹", (600.0, 560.0, 840.0, 595.0)),
            self._mk_item("每段长度不应少于1000mm并加长150mm", (600.0, 740.0, 840.0, 775.0)),
        ]
        # 译图丢掉了第 2 处的 10mm 与第 2 处的 1000mm（同页仍各保留 1 处）
        dst_items = [
            self._mk_item("Requirement", (600.0, 200.0, 820.0, 230.0)),
            self._mk_item("Test Result", (860.0, 200.0, 1080.0, 230.0)),
            self._mk_item("Edge deviation shall not exceed 10mm", (600.0, 420.0, 840.0, 455.0)),
            self._mk_item("At 1000 mm from the core, free of defects", (600.0, 560.0, 840.0, 595.0)),
            self._mk_item("Each segment cut neat and extended by 150 mm", (600.0, 740.0, 840.0, 775.0)),
        ]
        spots = find_unverified_printed_numbers(
            source_texts=[it.text for it in src_items],
            source_items=src_items,
            redrawn_items=dst_items,
            img_size=(1200, 1600),
            source_size=(1200, 1600),
        )
        missing_unit = [sp for sp in spots if sp.kind == "missing_unit_value"]
        flagged_vals = {sp.source_value for sp in missing_unit}
        self.assertIn("10mm", flagged_vals)
        self.assertIn("1000mm", flagged_vals)
        self.assertEqual(len(missing_unit), 2)

    def test_unit_value_moved_within_same_row_is_not_flagged(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import find_unverified_printed_numbers

        src_items = [
            self._mk_item("边缘偏差不得超过10mm", (580.0, 420.0, 840.0, 455.0)),
            self._mk_item("距芯部1000mm内不应有10mm以上裂纹", (580.0, 560.0, 840.0, 595.0)),
            self._mk_item("每段长度不应少于1000mm并加长150mm", (580.0, 740.0, 840.0, 775.0)),
        ]
        # 译图在同行内调整了语序与横向位置，但全部重复带单位数值完整保留
        dst_items = [
            self._mk_item("10 mm maximum edge deviation", (540.0, 424.0, 860.0, 458.0)),
            self._mk_item("No cracks over 10 mm beyond 1000 mm from core", (540.0, 566.0, 860.0, 600.0)),
            self._mk_item("Extended by 150 mm, minimum segment length 1000 mm", (540.0, 746.0, 860.0, 780.0)),
        ]
        spots = find_unverified_printed_numbers(
            source_texts=[it.text for it in src_items],
            source_items=src_items,
            redrawn_items=dst_items,
            img_size=(1200, 1600),
            source_size=(1200, 1600),
        )
        self.assertEqual([sp for sp in spots if sp.kind == "missing_unit_value"], [])

    def test_incomplete_issue_date_vs_chinese_date_is_flagged_even_when_split_near_seal(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import find_unverified_printed_numbers

        src_items = [
            self._mk_item("到样日期", (700.0, 600.0, 840.0, 630.0)),
            self._mk_item("2025-06-04", (900.0, 600.0, 1060.0, 630.0)),
            self._mk_item("检验结束日期", (700.0, 680.0, 860.0, 710.0)),
            self._mk_item("2025-07-11", (900.0, 680.0, 1060.0, 710.0)),
            self._mk_item("签发日期：二〇二五年七月十六日", (720.0, 1280.0, 1080.0, 1315.0), origin="model_read"),
        ]
        # 模拟公章横穿导致译图签发日期拆成 3 个相邻框，且丢失日号 16 印成 "2025 Year July Day"
        dst_items = [
            self._mk_item("Sample Receipt Date", (700.0, 600.0, 860.0, 630.0)),
            self._mk_item("2025-06-04", (900.0, 600.0, 1060.0, 630.0)),
            self._mk_item("Inspection End Date", (700.0, 680.0, 860.0, 710.0)),
            self._mk_item("2025-07-11", (900.0, 680.0, 1060.0, 710.0)),
            self._mk_item("Issue Date:", (720.0, 1280.0, 835.0, 1310.0)),
            self._mk_item("2025 Year", (842.0, 1282.0, 948.0, 1308.0)),
            self._mk_item("July Day", (972.0, 1282.0, 1075.0, 1312.0), is_watermark=True),
        ]
        spots = find_unverified_printed_numbers(
            source_texts=[it.text for it in src_items],
            source_items=src_items,
            redrawn_items=dst_items,
            img_size=(1200, 1600),
            source_size=(1200, 1600),
        )
        date_spots = [sp for sp in spots if sp.kind == "date_mismatch"]
        self.assertEqual(len(date_spots), 1)
        self.assertEqual(date_spots[0].source_value, "2025-07-16")
        self.assertIn("July Day", date_spots[0].printed_value)

        # 即使源页公章遮挡导致本地 OCR 没读出 16，译图 "2025 Year July Day" 残缺占位仍须标出
        occ_src_items = [
            *src_items[:-1],
            self._mk_item("签发日期：二〇二五年七月  日", (720.0, 1280.0, 1080.0, 1315.0)),
        ]
        occ_spots = find_unverified_printed_numbers(
            source_texts=[it.text for it in occ_src_items],
            source_items=occ_src_items,
            redrawn_items=dst_items,
            img_size=(1200, 1600),
            source_size=(1200, 1600),
        )
        self.assertTrue(any(sp.kind == "date_mismatch" for sp in occ_spots))

    def test_valid_english_date_matching_chinese_numeral_date_is_not_flagged(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import find_unverified_printed_numbers

        src_items = [
            self._mk_item("到样日期", (700.0, 600.0, 840.0, 630.0)),
            self._mk_item("2025-06-04", (900.0, 600.0, 1060.0, 630.0)),
            self._mk_item("签发日期：二〇二五年七月十六日", (720.0, 1280.0, 1080.0, 1315.0), origin="model_read"),
        ]
        for valid_dst in ("Issue Date: July 16, 2025", "Date of Issue: 16 July 2025"):
            dst_items = [
                self._mk_item("Sample Receipt Date", (700.0, 600.0, 860.0, 630.0)),
                self._mk_item("2025-06-04", (900.0, 600.0, 1060.0, 630.0)),
                self._mk_item(valid_dst, (720.0, 1280.0, 1080.0, 1315.0)),
            ]
            spots = find_unverified_printed_numbers(
                source_texts=[it.text for it in src_items],
                source_items=src_items,
                redrawn_items=dst_items,
                img_size=(1200, 1600),
                source_size=(1200, 1600),
            )
            self.assertEqual([sp for sp in spots if sp.kind == "date_mismatch"], [], valid_dst)

    def test_changed_day_month_or_year_in_date_field_is_flagged(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import find_unverified_printed_numbers

        src_items = [
            self._mk_item("到样日期 2025-06-04", (700.0, 600.0, 1060.0, 630.0)),
            self._mk_item("检验结束日期 2025-07-11", (700.0, 680.0, 1060.0, 710.0)),
            self._mk_item("签发日期：二〇二五年七月十六日", (720.0, 1280.0, 1080.0, 1315.0), origin="model_read"),
        ]
        for bad_date in ("Issue Date: July 11, 2025", "Issue Date: June 16, 2025", "Issue Date: July 16, 2024"):
            dst_items = [
                self._mk_item("Sample Receipt Date 2025-06-04", (700.0, 600.0, 1060.0, 630.0)),
                self._mk_item("Inspection End Date 2025-07-11", (700.0, 680.0, 1060.0, 710.0)),
                self._mk_item(bad_date, (720.0, 1280.0, 1080.0, 1315.0)),
            ]
            spots = find_unverified_printed_numbers(
                source_texts=[it.text for it in src_items],
                source_items=src_items,
                redrawn_items=dst_items,
                img_size=(1200, 1600),
                source_size=(1200, 1600),
            )
            self.assertTrue(any(sp.kind == "date_mismatch" for sp in spots), bad_date)

    def test_seal_ring_text_stays_exempt_while_date_field_near_seal_is_checked(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import detect_residual_source_blocks, find_unverified_printed_numbers

        im = Image.new("RGB", (1200, 1600), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        # 在印章区域画红墨（公章环字）
        draw.ellipse((780, 1180, 1040, 1380), outline=(210, 30, 30), width=6)
        ring_item = self._mk_item("某某检测认证检验检测专用章", (800.0, 1190.0, 1020.0, 1230.0))
        ok_date_item = self._mk_item("Date of Issue: July 16, 2025", (740.0, 1280.0, 1060.0, 1315.0))
        # 印章环字在残留原文与日期核对中均保持豁免
        residual = detect_residual_source_blocks(
            [ring_item, ok_date_item],
            img_size=(1200, 1600),
            target_lang="en",
            source_texts=["签发日期：二〇二五年七月十六日"],
            redrawn_image=im,
        )
        self.assertEqual(residual, [])
        spots = find_unverified_printed_numbers(
            source_texts=["签发日期：二〇二五年七月十六日"],
            source_items=[self._mk_item("签发日期：二〇二五年七月十六日", (740.0, 1280.0, 1060.0, 1315.0))],
            redrawn_items=[ring_item, ok_date_item],
            img_size=(1200, 1600),
            source_size=(1200, 1600),
        )
        self.assertEqual(spots, [])

    def test_768_regressions_glued_ocr_and_page_numbers_remain_clean(self) -> None:
        from core.formats.pdf.pdf_image_ocr_patch import find_unverified_printed_numbers

        src_items = [
            self._mk_item("共5页第2页", (960.0, 180.0, 1120.0, 210.0)),
            self._mk_item("型号 SBS 4.010mm", (600.0, 420.0, 900.0, 455.0), origin="ocr"),
        ]
        dst_items = [
            self._mk_item("Page 2 of 5", (960.0, 175.0, 1120.0, 205.0)),
            self._mk_item("Model SBS 4.0 10 mm", (600.0, 420.0, 900.0, 455.0)),
        ]
        spots = find_unverified_printed_numbers(
            source_texts=[it.text for it in src_items],
            source_items=src_items,
            redrawn_items=dst_items,
            img_size=(1200, 1600),
            source_size=(1200, 1600),
        )
        self.assertEqual([sp for sp in spots if sp.kind in {"missing_unit_value", "date_mismatch"}], [])


class WrittenNumberAndSealDateGuardTests(unittest.TestCase):
    """汉字/大写金额、辅币分式、「+」号位置与公章下签发日期的核对（全虚构样本）。"""

    _mk_item = staticmethod(UnitFrequencyAndDateFieldGuardTests._mk_item)

    def _spots(self, src_items, dst_items, *, source_texts=None):
        from core.formats.pdf.pdf_image_ocr_patch import find_unverified_printed_numbers

        return find_unverified_printed_numbers(
            source_texts=[it.text for it in src_items] if source_texts is None else source_texts,
            source_items=src_items,
            redrawn_items=dst_items,
            img_size=(1200, 1600),
            source_size=(1200, 1600),
        )

    def test_capital_amount_and_subunit_fraction_count_as_present(self) -> None:
        src = "Two Thousand Seven Hundred Thirty-Six Dirhams and 450/1000 Fils only. Total 2,736.450\nفلس 1000/450 درهم"
        dst = "贰仟柒佰叁拾陆迪拉姆零肆佰伍拾菲尔斯整 总计 2,736.450\n二千七百三十六迪拉姆四百五十菲尔斯"
        self.assertEqual(compare_numbers(src, dst, page_level=True), ([], []))

    def test_subunit_fraction_with_dropped_numerator_is_still_missing(self) -> None:
        missing, _ = compare_numbers("Total 2,736.450 and 45/100 cents", "总计 2,736.450", page_level=True)
        self.assertEqual(sorted(missing), ["100", "45"])

    def test_chinese_amount_with_dropped_digits_is_flagged(self) -> None:
        src = [self._mk_item("Total 2,736.450 AED", (700.0, 600.0, 1000.0, 630.0))]
        dst = [
            self._mk_item("贰仟柒佰叁迪拉姆零肆佰伍拾菲尔斯整", (100.0, 600.0, 600.0, 630.0)),
            self._mk_item("金额（二千七百三十迪拉姆）", (100.0, 700.0, 600.0, 730.0)),
            self._mk_item("总计 2,736.450 迪拉姆（贰仟柒佰叁拾陆）", (700.0, 600.0, 1000.0, 630.0)),
            self._mk_item("三百名员工，两千克样品", (100.0, 800.0, 600.0, 830.0)),
        ]
        hits = [(sp.source_value, sp.printed_value) for sp in self._spots(src, dst) if sp.kind == "unverified_number"]
        self.assertEqual(hits, [("2736", "贰仟柒佰叁"), ("2736", "二千七百三十")])

    def test_capital_amount_with_non_numeral_char_in_digit_slot_is_flagged(self) -> None:
        src = [self._mk_item("Total 2,736.450 AED", (700.0, 600.0, 1000.0, 630.0))]
        dst = [
            self._mk_item("贰仟钦佰叁拾陆迪拉姆整", (100.0, 600.0, 600.0, 630.0)),
            self._mk_item("总计 2,736.450（贰仟柒佰叁拾陆）", (700.0, 600.0, 1000.0, 630.0)),
        ]
        hits = [(sp.source_value, sp.printed_value) for sp in self._spots(src, dst) if sp.kind == "unverified_number"]
        self.assertEqual(hits, [("2736", "贰仟钦佰叁拾陆")])

    def test_plus_sign_moved_to_end_of_phone_number_is_flagged(self) -> None:
        src = [self._mk_item("Tel: +971 501234567", (100.0, 300.0, 500.0, 330.0))]
        bad = self._spots(src, [self._mk_item("电话: 971 501234567+", (100.0, 300.0, 500.0, 330.0))])
        self.assertEqual([(sp.source_value, sp.printed_value) for sp in bad], [("+971 501234567", "971 501234567+")])
        self.assertEqual(self._spots(src, [self._mk_item("电话: +971 501234567", (100.0, 300.0, 500.0, 330.0))]), [])

    def test_plus_moved_to_end_is_flagged_when_rtl_source_reading_also_ends_with_plus(self) -> None:
        # 阿文行看图读字记成「971 501234567+」（书写方向造成），译图照抄到中文行里仍要标出
        src = [self._mk_item("رقم الهاتف: 971 501234567+", (600.0, 300.0, 1100.0, 330.0))]
        bad = self._spots(src, [self._mk_item("电话：971 501234567+", (600.0, 300.0, 1100.0, 330.0))])
        self.assertEqual([(sp.source_value, sp.printed_value) for sp in bad], [("+971 501234567", "971 501234567+")])
        self.assertEqual(self._spots(src, [self._mk_item("电话：+971 501234567", (600.0, 300.0, 1100.0, 330.0))]), [])

    def test_plus_at_end_in_ltr_source_line_is_not_flagged(self) -> None:
        src = [self._mk_item("Tel: 971 501234567+", (100.0, 300.0, 500.0, 330.0))]
        self.assertEqual(self._spots(src, [self._mk_item("电话: 971 501234567+", (100.0, 300.0, 500.0, 330.0))]), [])

    def test_swapped_subunit_fraction_is_flagged(self) -> None:
        src = [
            self._mk_item("Total 2,736.450 AED", (700.0, 600.0, 1000.0, 630.0)),
            self._mk_item("المبلغ: 2,736.450 درهم و 1000/450 فلس فقط", (100.0, 700.0, 1100.0, 730.0)),
        ]
        bad = [
            self._mk_item("总计 2,736.450 迪拉姆", (700.0, 600.0, 1000.0, 630.0)),
            self._mk_item("金额：2,736.450 迪拉姆（又 1000/450 菲尔斯）", (100.0, 700.0, 1100.0, 730.0)),
        ]
        hits = [(sp.source_value, sp.printed_value) for sp in self._spots(src, bad)]
        self.assertEqual(hits, [("450/1000", "1000/450")])

    def test_correct_subunit_fraction_from_rtl_source_line_is_not_flagged(self) -> None:
        # 原文阿文行看着是 1000/450，译文按正确读序写成 450/1000：不报；阿文译文行照原样写也不报
        src = [
            self._mk_item("Total 2,736.450 AED", (700.0, 600.0, 1000.0, 630.0)),
            self._mk_item("المبلغ: 2,736.450 درهم و 1000/450 فلس فقط", (100.0, 700.0, 1100.0, 730.0)),
        ]
        for line in ("金额：2,736.450 迪拉姆（又 450/1000 菲尔斯）", "المبلغ: 2,736.450 درهم و 1000/450 فلس فقط"):
            dst = [
                self._mk_item("总计 2,736.450 迪拉姆", (700.0, 600.0, 1000.0, 630.0)),
                self._mk_item(line, (100.0, 700.0, 1100.0, 730.0)),
            ]
            self.assertEqual([sp.printed_value for sp in self._spots(src, dst) if sp.kind == "unverified_number"], [], line)

    def _seal_page(self, dst_issue_items):
        src = [
            self._mk_item("检验结束日期", (100.0, 500.0, 300.0, 530.0)),
            self._mk_item("2024-03-08", (400.0, 500.0, 600.0, 530.0)),
            self._mk_item("检验检测专用章", (700.0, 1240.0, 950.0, 1280.0)),
        ]
        dst = [
            self._mk_item("Inspection End", (100.0, 500.0, 300.0, 530.0)),
            self._mk_item("2024-03-08", (400.0, 500.0, 600.0, 530.0)),
            self._mk_item("Inspection & Testing Seal", (700.0, 1240.0, 950.0, 1280.0)),
            *dst_issue_items,
        ]
        return [sp for sp in self._spots(src, dst) if sp.kind == "date_mismatch"]

    def test_issue_date_under_seal_copied_from_other_field_is_flagged(self) -> None:
        spots = self._seal_page([self._mk_item("Date of Issue: 2024-03-08", (600.0, 1200.0, 900.0, 1230.0))])
        self.assertEqual([sp.printed_value for sp in spots], ["2024-03-08"])

    def test_issue_date_cut_to_stray_digit_by_seal_is_flagged(self) -> None:
        spots = self._seal_page([
            self._mk_item("Date of Issue", (500.0, 1200.0, 680.0, 1230.0)),
            self._mk_item("2", (900.0, 1200.0, 915.0, 1230.0)),
        ])
        self.assertEqual([sp.printed_value for sp in spots], ["2"])

    def test_unverifiable_but_distinct_issue_date_is_not_flagged(self) -> None:
        self.assertEqual(self._seal_page([self._mk_item("Date of Issue: 2024-03-15", (600.0, 1200.0, 900.0, 1230.0))]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
