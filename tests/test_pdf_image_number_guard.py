"""PDF 图像重绘路线数字、单位与自造句把关的单元测试与执行器集成测试（零真模型调用）。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from core import pdf_page_text_list as ptl
from core.api_scheduler import WeightedApiScheduler
from core.image_generation import build_pdf_image_translation_prompt
from core.model_roles import (
    ROLE_IMAGE,
    SOURCE_INDEPENDENT,
    resolve_effective_model_config,
)
from core.pdf_image_number_guard import (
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
from core.pdf_image_translation import (
    PDF_OUTPUT_STATE_COMPLETED,
    PDF_OUTPUT_STATE_NEEDS_REVIEW,
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
)
from core.pdf_task_report import (
    _summary_issues,
    _summary_to_report,
    record_review_reasons,
)
from core.pdf_vector import InplaceHooks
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

        from core.pdf_vector.extract import native_rows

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
        # 最多重做一次，绝不烧光剩余重试次数，也不丢页或留白
        self.assertEqual(len(client.calls), 2)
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
        from core.pdf_models import PdfTaskSummary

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
        self.assertEqual(len(client.calls), 2)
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
