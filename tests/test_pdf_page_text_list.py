"""整页图像翻译前先读字、翻好，「原文 => 译文」清单交给图像模型照着画（#277，core/formats/pdf/pdf_page_text_list.py）。

全部用假模型：文本翻译是按原文给译文的函数，看图读字是固定回答，图像模型只记下收到的参数。
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from PIL import Image, ImageDraw, ImageFont

from core.formats.pdf import pdf_page_text_list as ptl
from core.image_generation import (
    PDF_IMAGE_TRANSLATION_BASE_PROMPT,
    _pdf_image_translation_language_rule,
    build_pdf_image_translation_prompt,
)
from core.model_roles import SOURCE_INDEPENDENT
from core.formats.pdf.pdf_image_list_prompt import LIST_LANGUAGE_RULES, LIST_SECTION, build_list_prompt, one_line
from core.formats.pdf.pdf_image_translation import (
    SOURCE_TYPE_IMAGE,
    SOURCE_TYPE_PDF,
    PdfFileItem,
    PdfImageTranslationRunner,
    PdfPageRecord,
)
from core.formats.pdf.pdf_review import PdfReviewModelUnavailableError
from core.formats.pdf.pdf_vector import InplaceHooks
from settings import AppSettings

try:
    import fitz  # noqa: F401  (「PDF 处理组件」里的 PyMuPDF：读页面、画框要用)

    HAVE_FITZ = True
except ImportError:  # pragma: no cover - requirements-test.txt 装了它
    HAVE_FITZ = False


def _pdf_with_text(lines: list[str]) -> bytes:
    """一页带文字层的最小 PDF（Helvetica，ASCII，612×792 pt）。"""
    content = "BT /F1 12 Tf 72 720 Td 14 TL " + " ".join(f"({line}) Tj T*" for line in lines) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1")
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode("latin-1")
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("latin-1")
    return out


def _png_bytes(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _settings(root: Path, target: str = "zh") -> AppSettings:
    settings = AppSettings(target_lang=target)
    settings.pdf.translation_route = "image"
    settings.pdf.target_lang = target
    settings.pdf.review_enabled = False
    settings.output.use_custom_output_dir = True
    settings.output.custom_output_dir = str(root / "out")
    settings.pdf.page_generation_concurrency = 1
    settings.image_model_role.source_role = SOURCE_INDEPENDENT
    settings.image_model_role.cloud_provider = "custom_openai"
    settings.image_model_role.cloud_model = "image-model"
    settings.image_model_role.cloud_base_url = "https://images.example/v1"
    return settings


class _Translator:
    """按原文给译文的假文本翻译模型，记下每次送来的原文。"""

    def __init__(self, answers: dict[str, str] | None = None, *, fail: bool = False) -> None:
        self.answers = dict(answers or {})
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, texts, prompt, **_extra):
        self.calls.append(list(texts))
        if self.fail:
            raise RuntimeError("HTTP 503 upstream busy")
        return {t: self.answers.get(t, f"译文{len(self.calls)}-{t}") for t in texts}


class _RecordingImageClient:
    def __init__(self, image_bytes: bytes) -> None:
        self.image_bytes = image_bytes
        self.kwargs: list[dict] = []

    def generate_page(self, **kwargs):
        self.kwargs.append(kwargs)
        return self.image_bytes


def _runner(root: Path, source: Path, *, hooks=None, inplace_hooks=None, image_client=None,
            target: str = "zh") -> PdfImageTranslationRunner:
    return PdfImageTranslationRunner(
        [PdfFileItem(path=source, name=source.stem, size_kb=1.0, page_count=1)],
        _settings(root, target),
        source_root=root,
        image_client=image_client or _RecordingImageClient(_png_bytes(1224, 1584)),
        task_logger_enabled=False,
        inplace_hooks=inplace_hooks,
        page_text_hooks=hooks,
    )


class ListPromptTests(unittest.TestCase):
    def test_without_a_list_the_old_prompt_is_unchanged(self) -> None:
        for code, name in (("en", "English"), ("zh", "Simplified Chinese"), ("zh-TW", "Traditional Chinese"),
                           ("ar", "Arabic"), ("de", "German")):
            old = " ".join((
                PDF_IMAGE_TRANSLATION_BASE_PROMPT.format(target_language=name),
                _pdf_image_translation_language_rule(name, target_lang_code=code),
            )).strip()
            self.assertEqual(build_pdf_image_translation_prompt(name, target_lang_code=code), old)
            self.assertEqual(build_pdf_image_translation_prompt(name, target_lang_code=code, page_translations=[]), old)
            self.assertEqual(
                build_pdf_image_translation_prompt(name, target_lang_code=code, document_context="门窗图。"),
                f"{old} Document context, summarized from the whole document's text before translation; use it "
                "to interpret terms, single characters and abbreviations on this page:\n门窗图。",
            )

    def test_list_prompt_carries_rules_and_one_line_per_text(self) -> None:
        prompt = build_pdf_image_translation_prompt(
            "简体中文", target_lang_code="zh",
            page_translations=[("FIRE DOOR\nSCHEDULE", "防火门\n明细表"), ("Class A", "甲级")],
        )
        self.assertIn("all of its text translated into Simplified Chinese", prompt)
        self.assertIn(LIST_LANGUAGE_RULES["zh"], prompt)
        self.assertIn(LIST_SECTION.format(lang="Simplified Chinese"), prompt)
        self.assertTrue(prompt.endswith("\nFIRE DOOR SCHEDULE => 防火门明细表\nClass A => 甲级"), prompt[-200:])
        # 旧提示词的句子不再出现
        self.assertNotIn(PDF_IMAGE_TRANSLATION_BASE_PROMPT.format(target_language="简体中文"), prompt)

    def test_literal_note_only_when_the_list_has_identical_lines(self) -> None:
        from core.formats.pdf.pdf_image_list_prompt import LIST_LITERAL_NOTE

        plain = build_list_prompt("English", "en", [("出口", "Exit")])
        self.assertNotIn(LIST_LITERAL_NOTE, plain)
        with_codes = build_list_prompt("English", "en", [("出口", "Exit"), ("M0921", "M0921")])
        self.assertIn(LIST_SECTION.format(lang="English") + " " + LIST_LITERAL_NOTE, with_codes)
        self.assertTrue(with_codes.endswith("\n出口 => Exit\nM0921 => M0921"))

    def test_traditional_codes_use_the_traditional_rule(self) -> None:
        for code in ("zh-TW", "zh_Hant", "zh-hant"):
            prompt = build_pdf_image_translation_prompt("繁體中文", target_lang_code=code,
                                                        page_translations=[("门", "門")])
            self.assertIn(LIST_LANGUAGE_RULES["zh_hant"], prompt)
            self.assertIn("translated into Traditional Chinese", prompt)

    def test_other_languages_use_the_display_name(self) -> None:
        prompt = build_list_prompt("German", "de", [("出口", "Ausgang")])
        self.assertIn("translated into German", prompt)
        self.assertIn("Language: use natural, concise German", prompt)
        self.assertTrue(prompt.endswith("\n出口 => Ausgang"))

    def test_context_and_review_feedback_start_on_their_own_lines(self) -> None:
        prompt = build_pdf_image_translation_prompt(
            "English", target_lang_code="en", page_translations=[("出口", "Exit")],
            document_context="Door schedule.", review_feedback="Row 3 is missing.",
        )
        self.assertIn("\n出口 => Exit\nDocument context, summarized", prompt)
        self.assertIn("\nDoor schedule.\nPrevious candidate review found blocking issues.", prompt)
        self.assertTrue(prompt.endswith("Row 3 is missing."))

    def test_one_line_joins_cjk_without_spaces(self) -> None:
        self.assertEqual(one_line("防火\n门"), "防火门")
        self.assertEqual(one_line("FIRE\n DOOR \n\n"), "FIRE DOOR")
        self.assertEqual(one_line("Class\n甲级"), "Class 甲级")


class BoxReplyTests(unittest.TestCase):
    def test_reply_in_a_code_fence_is_read(self) -> None:
        reply = '```json\n{"boxes": [{"id": 1, "text": "Porte", "unsure": false}, {"id": "2", "text": "Sortie", ' \
                '"unsure": true}, {"id": "x", "text": "?"}, "junk"]}\n```'
        self.assertEqual(ptl.parse_box_reply(reply), {1: ("Porte", False), 2: ("Sortie", True)})

    def test_a_bare_list_is_read(self) -> None:
        self.assertEqual(ptl.parse_box_reply('[{"id": 3, "text": "Mur"}]'), {3: ("Mur", False)})

    def test_text_that_is_not_json_gives_nothing(self) -> None:
        self.assertEqual(ptl.parse_box_reply("I cannot read this page."), {})
        self.assertEqual(ptl.parse_box_reply(""), {})


def _ocr_row(text: str, box: tuple[int, int, int, int], **extra) -> dict:
    return {"source_text": text, "origin": "ocr", "engine": "ppocr", "ocr_score": 0.8,
            "display_box": list(box), "display_rotation": 0, **extra}


class LogicalRtlNumbersTests(unittest.TestCase):
    """从右往左的行里看图读字把数字两侧的符号放错边（#43 第 1 页）；样本均为虚构。"""

    def test_rtl_lines_get_numbers_in_logical_order(self) -> None:
        cases = {
            "رقم الجوال: 971 501234567+": "رقم الجوال: +971 501234567",
            "טלפון: 972 541234567+": "טלפון: +972 541234567",
            "المبلغ 3,412.250 د.إ و 1000/250 فلس فقط": "المبلغ 3,412.250 د.إ و 250/1000 فلس فقط",
            "و 100/75 هللة": "و 75/100 هللة",
            "نسبة الخصم %12.5 من الإجمالي": "نسبة الخصم 12.5% من الإجمالي",
            "الضريبة ٪5 فقط": "الضريبة 5٪ فقط",
        }
        for read, expected in cases.items():
            with self.subTest(read=read):
                self.assertEqual(ptl.logical_rtl_numbers(read), expected)

    def test_already_logical_and_ambiguous_runs_are_kept(self) -> None:
        for text in (
            "رقم الجوال: +971 501234567",          # 已是逻辑顺序：再跑一遍不变
            "و 250/1000 فلس",
            "نسبة 12.5% من الإجمالي",
            "التاريخ : 2026/01/15",                 # 日期、三段斜杠串不动
            "التاريخ : 15/01/2026 09:30:00",
            "رقم المرجع : 862/53/04",
            "المجموع 4,321.075 د.إ",                 # 小数、千分位不动
            "الشارع 7 - مبنى 14",                    # 连字符不动
            "البند 1- التوريد",
            "قياس 1000/1200 مم",                     # 分母不是 100/1000 的分式写法不动
            "Model GX-200 مع ملحق",                  # 阿文与拉丁混排
        ):
            with self.subTest(text=text):
                self.assertEqual(ptl.logical_rtl_numbers(text), text)

    def test_ltr_lines_are_unchanged(self) -> None:
        for text in ("Call 44 712345678+", "Ratio 1000/250", "Discount %12", "Tel.: (+985) 2357123/4", ""):
            with self.subTest(text=text):
                self.assertEqual(ptl.logical_rtl_numbers(text), text)


@unittest.skipUnless(HAVE_FITZ, "需要 PyMuPDF")
class ReadBoxesTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.page_pdf = self.root / "page.pdf"
        self.page_pdf.write_bytes(_pdf_with_text(["Porte coupe-feu"]))

    def test_only_recognised_lines_are_sent_and_replaced(self) -> None:
        rows = [
            {"source_text": "Porte coupe-feu", "origin": "native", "display_box": [200, 200, 600, 240]},
            _ocr_row("P0rte", (200, 300, 400, 340)),
            _ocr_row("Sort1e\nde secours", (200, 400, 500, 480)),
            _ocr_row("Mur", (200, 500, 300, 540)),
        ]
        asked: list[tuple[str, str, list[Path]]] = []

        def ask(instructions: str, user_text: str, images: list[Path]) -> str:
            asked.append((instructions, user_text, images))
            for image in images:
                self.assertTrue(image.is_file())
            return json.dumps({"boxes": [
                {"id": 1, "text": "Porte", "unsure": False},
                {"id": 2, "text": "Sortie de secours", "unsure": True},
                {"id": 3, "text": "  ", "unsure": True},
            ]})

        replaced = ptl.read_boxes_with_model(rows, self.page_pdf, self.root / "read", ask)

        self.assertEqual(replaced, 2)
        self.assertEqual(len(asked), 1)
        instructions = asked[0][0]
        self.assertTrue(instructions.startswith(ptl.READ_BOXES_PROMPT))
        self.assertTrue(instructions.endswith("1: P0rte\n2: Sort1e de secours\n3: Mur"))
        self.assertEqual([p.name for p in asked[0][2]], ["page.jpg", "boxes.jpg"])
        for img_path in asked[0][2]:
            with Image.open(img_path) as im:
                self.assertEqual(im.format, "JPEG")
        self.assertEqual(rows[0]["source_text"], "Porte coupe-feu")
        self.assertEqual(rows[0]["origin"], "native")
        self.assertEqual((rows[1]["source_text"], rows[1]["ocr_text"], rows[1]["origin"]), ("Porte", "P0rte", "model_read"))
        self.assertNotIn("model_read_unsure", rows[1])
        # 「读不准」的也采用（实验里这些行 94–99% 是对的）
        self.assertEqual(rows[2]["source_text"], "Sortie de secours")
        self.assertTrue(rows[2]["model_read_unsure"])
        # 读出空白的行留本地识别的字
        self.assertEqual((rows[3]["source_text"], rows[3]["origin"]), ("Mur", "ocr"))

    def test_rtl_line_reading_is_restored_to_logical_number_order(self) -> None:
        rows = [_ocr_row("هاتف: 44 712345678", (200, 300, 600, 340), ocr_score=0.95),
                _ocr_row("و 1000/250 فلس", (200, 400, 600, 440), ocr_score=0.95)]
        reply = json.dumps({"boxes": [{"id": 1, "text": "هاتف: 44 712345678+"},
                                      {"id": 2, "text": "و 1000/250 فلس"}]})

        self.assertEqual(ptl.read_boxes_with_model(rows, self.page_pdf, self.root / "read", lambda *_a: reply), 2)

        self.assertEqual(rows[0]["source_text"], "هاتف: +44 712345678")
        self.assertEqual(rows[1]["source_text"], "و 250/1000 فلس")
        self.assertEqual(rows[1]["ocr_text"], "و 1000/250 فلس")
        # 只换了数字的前后位置，不算与本地识别的数字冲突
        self.assertFalse(any(r.get("ocr_vision_digit_conflict") for r in rows))

    def test_page_without_recognised_lines_asks_nothing(self) -> None:
        rows = [{"source_text": "Porte", "origin": "native", "display_box": [0, 0, 10, 10]}]

        def ask(*_args):
            raise AssertionError("不该请求看图模型")

        self.assertEqual(ptl.read_boxes_with_model(rows, self.page_pdf, self.root / "read", ask), 0)

    def test_an_answer_that_is_not_json_raises(self) -> None:
        rows = [_ocr_row("P0rte", (200, 300, 400, 340))]
        with self.assertRaises(ValueError):
            ptl.read_boxes_with_model(rows, self.page_pdf, self.root / "read", lambda *_a: "Sorry, no image.")
        self.assertEqual((rows[0]["source_text"], rows[0]["origin"]), ("P0rte", "ocr"))

    def test_many_lines_are_read_in_groups_and_a_later_model_reads_only_what_is_left(self) -> None:
        rows = [_ocr_row(f"L1gne {i}", (100, 20 + i * 12, 400, 30 + i * 12)) for i in range(5)]
        asked: list[list[str]] = []

        def answer(instructions: str) -> str:
            hints = instructions.split("Boxes (id: local reading):\n")[1].split("\n")
            asked.append(hints)
            return json.dumps({"boxes": [{"id": n, "text": hint.split(": ")[1].replace("L1gne", "Ligne")}
                                         for n, hint in enumerate(hints, 1)]})

        def times_out_after_the_first_group(instructions: str, _user: str, _images: list[Path]) -> str:
            if "L1gne 0" not in instructions:
                raise TimeoutError("read timed out")
            return answer(instructions)

        with patch.object(ptl, "MAX_BOXES_PER_READ", 2):
            with self.assertRaises(TimeoutError):
                ptl.read_boxes_with_model(rows, self.page_pdf, self.root / "read", times_out_after_the_first_group)
            # 答上来的那组照样换上
            self.assertEqual([r["origin"] for r in rows], ["model_read"] * 2 + ["ocr"] * 3)
            asked.clear()
            replaced = ptl.read_boxes_with_model(rows, self.page_pdf, self.root / "read2",
                                                 lambda instructions, _u, _i: answer(instructions))
        # 换下一个模型时只读剩下的 3 行，分两组（2 + 1）
        self.assertEqual(replaced, 3)
        self.assertEqual(sorted(asked), [["1: L1gne 2", "2: L1gne 3"], ["1: L1gne 4"]])
        self.assertEqual([r["source_text"] for r in rows], [f"Ligne {i}" for i in range(5)])

    def test_box_images_are_scaled_to_the_long_side(self) -> None:
        rows = [_ocr_row("P0rte", (200, 300, 400, 340))]
        page_png, boxes_png = ptl.box_images(self.page_pdf, rows, self.root / "img", long_side=1000)
        with Image.open(page_png) as page, Image.open(boxes_png) as boxes:
            self.assertEqual(max(page.size), 1000)
            self.assertEqual(page.size, boxes.size)


class TranslateRowsTests(unittest.TestCase):
    def test_only_written_lines_go_into_the_list_once(self) -> None:
        rows = [
            {"source_text": "Porte coupe-feu", "origin": "native", "display_rotation": 0},
            {"source_text": "Porte coupe-feu", "origin": "native", "display_rotation": 0},
            {"source_text": "PT-101", "origin": "native", "display_rotation": 0},
            {"source_text": "2,50 m", "origin": "native", "display_rotation": 0},
            {"source_text": "防火门", "origin": "native", "display_rotation": 0},
            {"source_text": "Sortie\nde secours", "origin": "native", "display_rotation": 0},
        ]
        translate = _Translator({"Porte coupe-feu": "防火门", "Sortie de secours": "安全出口"})
        pairs = ptl.translate_rows(rows, translate=translate, profile=None, source_lang="fr", target_lang="zh")
        self.assertEqual(pairs, [("Porte coupe-feu", "防火门"), ("Sortie de secours", "安全出口")])
        # 编号、数字、已是中文的字不送去翻译
        self.assertEqual(sorted(t for call in translate.calls for t in call),
                         ["Porte coupe-feu", "Sortie de secours"])

    def test_codes_read_from_the_image_go_in_unchanged(self) -> None:
        # 扫描页逐框读出的门号、日期原样进清单；轴号单字母、文字层页上的编号不进。
        rows = [
            {"source_text": "防火门", "origin": "model_read", "display_rotation": 0},
            {"source_text": "M0921", "origin": "model_read", "display_rotation": 0},
            {"source_text": "2026.11", "origin": "ocr", "ocr_score": 0.99, "display_rotation": 0},
            {"source_text": "A", "origin": "model_read", "display_rotation": 0},
            {"source_text": "PT-101", "origin": "native", "display_rotation": 0},
        ]
        translate = _Translator({"防火门": "Fire door"})
        pairs = ptl.translate_rows(rows, translate=translate, profile=None, source_lang="zh", target_lang="en")
        self.assertEqual(pairs, [("防火门", "Fire door"), ("M0921", "M0921"), ("2026.11", "2026.11")])
        self.assertEqual([t for call in translate.calls for t in call], ["防火门"])

    def test_names_the_model_keeps_go_in_unchanged_when_read_from_the_image(self) -> None:
        # 证书页：公司名原样退回，以前漏在清单外，图像模型会自己给它编一个。样例均为虚构。
        long_text = "Cette phrase entière est revenue sans aucune traduction du modèle"
        rows = [
            {"source_text": "Raison sociale", "origin": "model_read", "display_rotation": 0},
            {"source_text": "NORVALIS BATIR SARL", "origin": "model_read", "display_rotation": 0},
            {"source_text": "Duvernoy et Fils", "origin": "model_read", "model_read_unsure": True, "display_rotation": 0},
            {"source_text": "Atelier Belmont", "origin": "native", "display_rotation": 0},
            {"source_text": long_text, "origin": "model_read", "display_rotation": 0},
            {"source_text": "Délivré le 14 mars 2019", "origin": "model_read", "display_rotation": 0},
        ]
        answers = {row["source_text"]: row["source_text"] for row in rows}
        answers |= {"Raison sociale": "公司名称", "Délivré le 14 mars 2019": "签发日期：2019年3月14日"}
        pairs = ptl.translate_rows(rows, translate=_Translator(answers), profile=None, source_lang="fr",
                                   target_lang="zh")
        # 读不准的、文字层的、整句没译成的都不放
        self.assertEqual(pairs, [("Raison sociale", "公司名称"), ("NORVALIS BATIR SARL", "NORVALIS BATIR SARL"),
                                 ("Délivré le 14 mars 2019", "签发日期：2019年3月14日")])

    def test_only_a_name_that_came_back_letter_for_letter_is_listed(self) -> None:
        def listed(source: str, answer: str, lang: str) -> bool:
            rows = [{"source_text": source, "origin": "model_read", "display_rotation": 0}]
            return bool(ptl.translate_rows(rows, translate=_Translator({source: answer}), profile=None,
                                           source_lang=lang, target_lang="zh"))

        self.assertTrue(listed("Belmont SARL", "Belmont SARL", "fr"))
        self.assertFalse(listed("Plan", "Floor plan", "fr"))  # 答成了别的语言
        self.assertFalse(listed("Plan", "平面图(Plan)", "fr"))  # 加注译名
        japanese = "このページにはたくさんのことがかいてありますがまだほんやくされていません"
        self.assertFalse(listed(japanese, japanese, "ja"))  # 没有空格的整句

    def test_names_never_push_a_translation_out_of_a_full_list(self) -> None:
        rows = [{"source_text": text, "origin": "model_read", "display_rotation": 0}
                for text in ("NORVALIS BATIR SARL", "Raison sociale")]
        translate = _Translator({"NORVALIS BATIR SARL": "NORVALIS BATIR SARL", "Raison sociale": "公司名称"})
        with patch.object(ptl, "MAX_LIST_CHARS", 30):
            pairs = ptl.translate_rows(rows, translate=translate, profile=None, source_lang="fr", target_lang="zh")
        self.assertEqual(pairs, [("Raison sociale", "公司名称")])

    def test_simplified_chinese_goes_into_the_list_for_traditional_target(self) -> None:
        # 简体页译成繁體中文：简体字不能算「已是目标语言」，否则清单是空的、图像模型自己转繁体（实测常不转）。
        rows = [
            {"source_text": "委托单位", "origin": "native", "display_rotation": 0},
            {"source_text": "委託單位", "origin": "native", "display_rotation": 0},
        ]
        translate = _Translator({"委托单位": "委託單位"})
        pairs = ptl.translate_rows(rows, translate=translate, profile=None, source_lang="auto",
                                   target_lang="zh_hant")
        self.assertEqual(pairs, [("委托单位", "委託單位")])

    def test_lines_without_a_translation_stay_out(self) -> None:
        rows = [{"source_text": "Porte coupe-feu", "origin": "native", "display_rotation": 0}]
        pairs = ptl.translate_rows(rows, translate=_Translator(fail=True), profile=None, source_lang="fr",
                                   target_lang="zh")
        self.assertEqual(pairs, [])

    def test_a_long_list_is_cut(self) -> None:
        rows = [{"source_text": f"Ligne numero {i} du tableau", "origin": "native", "display_rotation": 0}
                for i in range(40)]
        with patch.object(ptl, "MAX_LIST_CHARS", 200):
            pairs = ptl.translate_rows(rows, translate=_Translator(), profile=None, source_lang="fr",
                                       target_lang="zh")
        self.assertGreater(len(pairs), 0)
        self.assertLess(len(pairs), 40)
        self.assertLessEqual(sum(len(s) + len(t) + 4 for s, t in pairs), 200)

    def test_dropped_number_in_rtl_segment_is_flagged_for_review_not_listed(self) -> None:
        from core.formats.pdf.pdf_vector.common import numbers

        rows = [
            {"source_text": "الوزن الصافي: 14.250 كجم.", "origin": "model_read", "display_rotation": 0},
            {"source_text": "الكمية: 18 صندوق.", "origin": "model_read", "display_rotation": 0},
        ]
        translate = _Translator({
            "الوزن الصافي: 14.250 كجم.": "净重：",
            "الكمية: 18 صندوق.": "数量：18 箱。",
        })
        pairs = ptl.translate_rows(rows, translate=translate, profile=None, source_lang="ar", target_lang="zh")
        self.assertEqual(pairs, [("الكمية: 18 صندوق.", "数量：18 箱。")])
        self.assertEqual(rows[0]["decision"], "review")
        self.assertEqual(rows[0]["decision_reason"], "numeric_mismatch")
        # 阿拉伯-印度数字（١٤٫٢٥٠）和西文数字（14.250）核对时等价，漏译也会被拦下
        self.assertEqual(numbers("الوزن الصافي: ١٤٫٢٥٠ كجم.", dates=True), ["14.250"])

    def test_review_draft_missing_source_number_is_flagged_for_review_not_listed(self) -> None:
        class _DraftResults(dict):
            def __init__(self, data: dict[str, str], drafts: dict[str, str]) -> None:
                super().__init__(data)
                self.drafts = drafts

        src = "الوزن الصافي: 14.250 كجم."
        rows = [{"source_text": src, "origin": "model_read", "display_rotation": 0}]

        def translate_with_draft(texts, prompt, **_extra):
            return _DraftResults({src: "净重："}, {src: "译文缺少数值"})

        pairs = ptl.translate_rows(rows, translate=translate_with_draft, profile=None, source_lang="ar", target_lang="zh")
        self.assertEqual(pairs, [])
        self.assertEqual(rows[0]["decision"], "review")
        self.assertEqual(rows[0]["decision_reason"], "numeric_mismatch")

    def test_review_draft_reformatting_thousands_separator_is_not_false_alarm(self) -> None:
        class _DraftResults(dict):
            def __init__(self, data: dict[str, str], drafts: dict[str, str]) -> None:
                super().__init__(data)
                self.drafts = drafts

        src = "Total amount: 1,450.250 USD"
        rows = [{"source_text": src, "origin": "model_read", "display_rotation": 0}]

        def translate_with_draft(texts, prompt, **_extra):
            return _DraftResults({src: "总金额：1450.250 美元"}, {src: "单位写法可调整"})

        pairs = ptl.translate_rows(rows, translate=translate_with_draft, profile=None, source_lang="en", target_lang="zh")
        self.assertEqual(pairs, [(src, "总金额：1450.250 美元")])
        self.assertEqual(rows[0]["decision"], "write")


@unittest.skipUnless(HAVE_FITZ, "需要 PyMuPDF")
class RunnerTextLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "doors.pdf"
        self.source.write_bytes(_pdf_with_text(["FIRE DOOR SCHEDULE", "Class A fire door", "Door 101"]))
        self.page = PdfPageRecord(page_number=1, source_image_path="")

    def test_text_layer_is_translated_once_per_page(self) -> None:
        translate = _Translator({"FIRE DOOR SCHEDULE": "防火门明细表", "Class A fire door": "甲级防火门",
                                 "Door 101": "门 101"})
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=translate))
        pairs = runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "work")
        self.assertEqual(pairs, [("FIRE DOOR SCHEDULE", "防火门明细表"), ("Class A fire door", "甲级防火门"),
                                 ("Door 101", "门 101")])
        # 重新生成这一页时不再读、不再翻
        again = runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "work")
        self.assertEqual(again, pairs)
        self.assertEqual(len(translate.calls), 1)
        # 读页面的临时文件删掉了
        self.assertFalse(any(p.is_file() for p in (self.root / "work").rglob("*")))

    def test_a_failed_translation_is_tried_again_next_time(self) -> None:
        translate = _Translator(fail=True)
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=translate))
        self.assertEqual(runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "w"), [])
        tried = len(translate.calls)
        translate.fail = False
        self.assertEqual(len(runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF,
                                                     self.root / "w")), 3)
        self.assertGreater(len(translate.calls), tried)

    def test_inplace_hooks_are_used_when_the_route_has_them(self) -> None:
        translate = _Translator()
        runner = _runner(self.root, self.source, inplace_hooks=InplaceHooks(translate=translate))
        self.assertEqual(len(runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF,
                                                     self.root / "work")), 3)

    def test_without_the_pdf_component_the_text_layer_is_read_with_pdfium_in_the_task_thread(self) -> None:
        translate = _Translator()
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=translate))
        runner._page_text_component_ok = False
        # 出图线程里不碰 pdfium（任务线程同时在渲染）：没预先读好就不先翻
        with patch.object(ptl, "text_layer_rows", side_effect=AssertionError("出图线程里用了 pdfium")):
            self.assertEqual(runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "w"), [])
        runner._prefetch_page_text_layer(self.page, str(self.source), SOURCE_TYPE_PDF)
        with patch.object(ptl, "text_layer_rows", side_effect=AssertionError("出图线程里用了 pdfium")):
            pairs = runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "work")
        self.assertEqual([s for s, _t in pairs], ["FIRE DOOR SCHEDULE", "Class A fire door", "Door 101"])

    def test_the_whole_task_without_the_component_reads_the_text_layer_before_handing_the_page_over(self) -> None:
        image_client = _RecordingImageClient(_png_bytes(1224, 1584))
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=_Translator()), image_client=image_client)
        runner._page_text_component_ok = False
        with patch("core.model_roles.get_key", return_value="secret"):
            runner._run()
        self.assertEqual(len(image_client.kwargs[0].get("page_translations") or []), 3)

    def test_with_the_component_nothing_is_read_in_the_task_thread(self) -> None:
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=_Translator()))
        with patch.object(ptl, "text_layer_rows", side_effect=AssertionError("装了组件不用 pdfium 读")):
            runner._prefetch_page_text_layer(self.page, str(self.source), SOURCE_TYPE_PDF)
        self.assertEqual(runner._page_text_layer_rows, {})

    def test_no_hooks_or_failed_translation_gives_no_list(self) -> None:
        runner = _runner(self.root, self.source)
        self.assertEqual(runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "w"), [])
        failing = _runner(self.root, self.source, hooks=InplaceHooks(translate=_Translator(fail=True)))
        self.assertEqual(failing._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "w"), [])
        broken = _runner(self.root, self.source, hooks=InplaceHooks(translate=_Translator()))
        with patch.object(ptl, "read_rows", side_effect=RuntimeError("boom")):
            self.assertEqual(broken._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF,
                                                     self.root / "w"), [])
        # 老的调用方不给 page_source：照旧
        self.assertEqual(broken._page_text_pairs(self.page, "", SOURCE_TYPE_PDF, self.root / "w"), [])

    def test_the_whole_task_hands_the_list_to_the_image_model(self) -> None:
        translate = _Translator({"FIRE DOOR SCHEDULE": "防火门明细表", "Class A fire door": "甲级防火门",
                                 "Door 101": "门 101"})
        image_client = _RecordingImageClient(_png_bytes(1224, 1584))
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=translate), image_client=image_client)
        with patch("core.model_roles.get_key", return_value="secret"):
            runner._run()
        self.assertEqual(len(image_client.kwargs), 1)
        self.assertEqual(image_client.kwargs[0].get("page_translations"),
                         [("FIRE DOOR SCHEDULE", "防火门明细表"), ("Class A fire door", "甲级防火门"),
                          ("Door 101", "门 101")])

    def test_without_a_list_the_image_client_gets_no_new_argument(self) -> None:
        image_client = _RecordingImageClient(_png_bytes(1224, 1584))
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=_Translator(fail=True)),
                         image_client=image_client)
        with patch("core.model_roles.get_key", return_value="secret"):
            runner._run()
        self.assertEqual(len(image_client.kwargs), 1)
        self.assertNotIn("page_translations", image_client.kwargs[0])


def _visible_log_entries(runner: PdfImageTranslationRunner) -> list[tuple[str, str]]:
    """运行日志（界面上看得到的 (级别, 文案)）；取过的消息不放回。"""
    from core.task_runner_messages import LogMsg

    entries: list[tuple[str, str]] = []
    while not runner._queue.empty():
        message = runner._queue.get_nowait()
        if isinstance(message, LogMsg) and message.visible:
            entries.append((message.level, message.message))
    return entries


def _visible_logs(runner: PdfImageTranslationRunner) -> list[str]:
    """运行日志（界面上看得到的那些行）；取过的消息不放回。"""
    return [message for _level, message in _visible_log_entries(runner)]


def _synthetic_watermarked_invoice_image(size: tuple[int, int]) -> Image.Image:
    """完全虚构的带淡灰波纹与斜向水印合成发票底图（不含任何真实客户信息）。"""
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
    return overlay


class _LedgerImageClient(_RecordingImageClient):
    """像真的出图接口一样记一行账（core.image_generation 里是 external_call("pdf_page")）。"""

    def generate_page(self, **kwargs):
        from core import call_ledger

        with call_ledger.external_call("pdf_page", model="image-model"):
            return super().generate_page(**kwargs)


class RunLogTests(unittest.TestCase):
    """先读字、翻好再画要在运行日志里看得到（maple 12-07：以前只进 app.log，以为没走这一步）。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "doors.pdf"
        self.source.write_bytes(_pdf_with_text(["FIRE DOOR SCHEDULE", "Class A fire door", "Door 101"]))
        self.page = PdfPageRecord(page_number=1, source_image_path="")

    def test_reading_first_shows_in_the_run_log_and_a_reused_list_says_so(self) -> None:
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=_Translator()))
        runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "work")
        first = _visible_logs(runner)
        self.assertTrue(any("先读这一页的字、翻好" in line for line in first), first)
        self.assertTrue(any("先读出 3 处文字" in line and "交给图像模型照着画" in line for line in first), first)
        runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "work")
        again = _visible_logs(runner)
        self.assertTrue(any("沿用之前读好、翻好的 3 处文字" in line for line in again), again)

    def test_a_failed_reading_shows_in_the_run_log(self) -> None:
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=_Translator()))
        with patch.object(ptl, "read_rows", side_effect=RuntimeError("boom")):
            runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "w")
        self.assertTrue(any("先读字、翻好再画没有成功" in line for line in _visible_logs(runner)))

    def test_report_names_the_pages_drawn_from_a_list(self) -> None:
        from core.formats.pdf.pdf_task_report import _route_summary_lines

        page = PdfPageRecord(page_number=2, source_image_path="", status="success", page_text_pairs=5)
        plain = PdfPageRecord(page_number=3, source_image_path="", status="success")
        record = SimpleNamespace(document_kind="text", pages=[page, plain])
        lines = _route_summary_lines(record)
        self.assertIn("  - 图像翻译：2 页（第 2–3 页）", lines)
        self.assertIn("    - 其中先读字、翻好再画：1 页（第 2 页）", lines)

    def test_a_page_rerun_after_the_task_writes_to_the_ledger_and_logs_the_reused_list(self) -> None:
        import time

        from core.call_ledger import LEDGER_FILENAME

        image_client = _LedgerImageClient(_png_bytes(1224, 1584))
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=_Translator()), image_client=image_client)
        with patch("core.model_roles.get_key", return_value="secret"):
            runner._run()
            _visible_logs(runner)
            ledger = runner._process_work_dir / LEDGER_FILENAME
            before = ledger.read_text(encoding="utf-8").splitlines() if ledger.is_file() else []
            runner.rerun_page(relative_path=self.source.name, page_number=1)
            deadline = time.monotonic() + 20
            while runner.page_rerun_state()["active"] and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(runner.page_rerun_state()["error"], "")
        self.assertEqual(len(image_client.kwargs), 2)
        self.assertTrue(any("沿用之前读好、翻好的 3 处文字" in line for line in _visible_logs(runner)))
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()[len(before):]]
        self.assertEqual(rows[0].get("rerun_page"), 1)
        self.assertTrue(any(row.get("purpose") == "pdf_page" for row in rows[1:]), rows)


def _searchable_scan_pdf(path: Path, lines: list[str]) -> None:
    """扫描仪做的「可搜索 PDF」：页面是图，上面叠一层看不见的文字（渲染模式 3）。"""
    image = path.with_suffix(".png")
    Image.new("RGB", (1224, 1584), "white").save(image)
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_image(page.rect, filename=str(image))
    for i, line in enumerate(lines):
        page.insert_text((72, 100 + i * 40), line, fontsize=14, render_mode=3)
    doc.save(path)
    doc.close()


@unittest.skipUnless(HAVE_FITZ, "需要 PyMuPDF")
class SearchableScanTests(unittest.TestCase):
    """扫描件上叠的文字层是扫描仪认的字，可能认错：有看图模型时逐框再读，没有时照用。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "scan.pdf"
        _searchable_scan_pdf(self.source, ["Porte coupe-feu classe A", "Sortie de secours"])
        self.page = PdfPageRecord(page_number=1, source_image_path="")

    def test_invisible_text_is_marked(self) -> None:
        page_pdf = ptl.make_page_pdf(self.root / "one.pdf", source_pdf=self.source, page_index=0)
        rows, _lang = ptl.read_rows(page_pdf, self.root / "read")
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row.get("invisible_text") for row in rows))
        visible = self.root / "visible.pdf"
        visible.write_bytes(_pdf_with_text(["Porte coupe-feu classe A", "Sortie de secours"]))
        page_pdf = ptl.make_page_pdf(self.root / "two.pdf", source_pdf=visible, page_index=0)
        rows, _lang = ptl.read_rows(page_pdf, self.root / "read2")
        self.assertFalse(any(row.get("invisible_text") for row in rows))

    def test_a_reader_model_reads_the_scanner_text_again(self) -> None:
        translate = _Translator({"Porte coupe-feu classe A": "甲级防火门", "Sortie de secours": "安全出口"})
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=translate))
        runner._page_text_reader_configs = [("文本翻译模型", _reader_config("luna"))]
        hints: list[str] = []

        def read_images(_client, *, model_config, instructions, user_text, images):
            hints.append(instructions.split("Boxes (id: local reading):\n")[1])
            return json.dumps({"boxes": [{"id": 1, "text": "Porte coupe-feu classe A"},
                                         {"id": 2, "text": "Sortie de secours"}]})

        with patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images", autospec=True,
                   side_effect=read_images):
            pairs = runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "w")
        self.assertEqual(hints, ["1: Porte coupe-feu classe A\n2: Sortie de secours"])
        self.assertEqual(pairs, [("Porte coupe-feu classe A", "甲级防火门"), ("Sortie de secours", "安全出口")])

    def test_without_a_reader_the_scanner_text_is_used(self) -> None:
        translate = _Translator({"Porte coupe-feu classe A": "甲级防火门", "Sortie de secours": "安全出口"})
        runner = _runner(self.root, self.source, hooks=InplaceHooks(translate=translate))
        runner._page_text_reader_configs = []
        pairs = runner._page_text_pairs(self.page, str(self.source), SOURCE_TYPE_PDF, self.root / "w")
        self.assertEqual(pairs, [("Porte coupe-feu classe A", "甲级防火门"), ("Sortie de secours", "安全出口")])


def _reader_config(name: str):
    return SimpleNamespace(model=name, base_url=f"https://{name}.example/v1", provider="custom_openai",
                           api_key="k", mode="cloud")


@unittest.skipUnless(HAVE_FITZ, "需要 PyMuPDF")
class ScannedPageTests(unittest.TestCase):
    """扫描页：本地识别只找行在哪，看图模型逐框读；先文本翻译模型，不收图换审核模型，都不行留本地读的。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / "scan.png"
        Image.new("RGB", (1224, 1584), "white").save(self.image)
        self.page = PdfPageRecord(page_number=1, source_image_path=str(self.image))
        self.rows = [_ocr_row("P0rte coupe-feu", (200, 300, 700, 340), ocr_score=0.3),
                     _ocr_row("Sort1e de secours", (200, 400, 700, 440), ocr_score=0.3)]
        self.translate = _Translator({"Porte coupe-feu": "防火门", "Sortie de secours": "安全出口"})
        self.runner = _runner(self.root, self.image, hooks=InplaceHooks(translate=self.translate, ocr_reader=None))
        self.runner._page_text_reader_configs = [("文本翻译模型", _reader_config("luna")),
                                                 ("图像翻译审核模型", _reader_config("terra"))]
        self.asked: list[str] = []

    def _read_images(self, refuse: set[str]):
        good = json.dumps({"boxes": [{"id": 1, "text": "Porte coupe-feu"},
                                     {"id": 2, "text": "Sortie de secours", "unsure": True}]})

        def read_images(_client, *, model_config, instructions, user_text, images):
            self.asked.append(model_config.model)
            if model_config.model in refuse:
                raise PdfReviewModelUnavailableError("这个模型不能识别图片")
            return good

        return read_images

    def _pairs(self, refuse: set[str]):
        rows = [dict(row) for row in self.rows]
        with patch.object(ptl, "read_rows", return_value=(rows, "fr")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=self._read_images(refuse)):
            return self.runner._build_page_text_pairs(self.page, self.image, SOURCE_TYPE_IMAGE, self.root / "w")

    def test_the_translation_model_reads_first(self) -> None:
        self.assertEqual(self._pairs(set()), [("Porte coupe-feu", "防火门"), ("Sortie de secours", "安全出口")])
        self.assertEqual(self.asked, ["luna"])

    def test_a_scanned_certificate_gives_the_image_model_its_company_name(self) -> None:
        self.rows = [_ocr_row("Raison sociale", (200, 300, 700, 340)), _ocr_row("N0RVALIS BATIR", (200, 400, 700, 440))]
        self.translate.answers = {"Raison sociale": "公司名称", "NORVALIS BATIR": "NORVALIS BATIR"}
        reply = json.dumps({"boxes": [{"id": 1, "text": "Raison sociale"}, {"id": 2, "text": "NORVALIS BATIR"}]})
        with patch.object(self, "_read_images", return_value=lambda _client, **_kwargs: reply):
            pairs = self._pairs(set())
        prompt = build_pdf_image_translation_prompt("简体中文", target_lang_code="zh", page_translations=pairs)
        self.assertIn("\nNORVALIS BATIR => NORVALIS BATIR", prompt)
        self.assertIn("numbers, codes and names", prompt)

    def test_a_model_that_refuses_images_is_skipped_for_the_rest_of_the_task(self) -> None:
        self.assertEqual(self._pairs({"luna"}), [("Porte coupe-feu", "防火门"), ("Sortie de secours", "安全出口")])
        self.assertEqual(self.asked, ["luna", "terra"])
        self.asked.clear()
        self._pairs({"luna"})
        self.assertEqual(self.asked, ["terra"])

    def test_without_a_reader_only_confident_local_readings_are_used(self) -> None:
        # 两个都不收图：留本地识别的字；把握不大的（0.3）不进清单，由图像模型自己看
        self.assertEqual(self._pairs({"luna", "terra"}), [])
        self.assertEqual(self.translate.calls, [])
        self.rows[0]["ocr_score"] = 0.97
        self.rows[0]["source_text"] = "Porte coupe-feu"
        self.runner._page_text_readers_off.clear()
        self.assertEqual(self._pairs({"luna", "terra"}), [("Porte coupe-feu", "防火门")])

    def _read_locally(self) -> bool:
        self._pairs({"luna", "terra"})
        return self.runner._page_text_contexts[(str(self.image), 1)].read_locally

    def test_every_page_says_that_no_model_read_it(self) -> None:
        for row in self.rows:
            row["ocr_score"] = 0.97
        self.assertTrue(self._read_locally())
        self.asked.clear()
        self.assertTrue(self._read_locally())   # 两个都已停用，这一页没有再问
        self.assertEqual(self.asked, [])

    def test_a_hidden_text_layer_no_model_read_says_so_too(self) -> None:
        for row in self.rows:
            row.update(invisible_text=True, origin="native")
        self.assertTrue(self._read_locally())

    def test_an_image_without_the_pdf_component_gets_no_list(self) -> None:
        self.runner._page_text_component_ok = False
        self.assertEqual(self.runner._build_page_text_pairs(self.page, self.image, SOURCE_TYPE_IMAGE,
                                                            self.root / "w"), [])

    def test_a_scanned_image_is_wrapped_as_a_page_for_reading(self) -> None:
        seen: list[Path] = []

        def fake_read_rows(page_pdf, work_dir, **_kwargs):
            seen.append(page_pdf)
            with fitz.open(page_pdf) as doc:
                self.assertEqual(doc.page_count, 1)
            return [], "fr"

        with patch.object(ptl, "read_rows", side_effect=fake_read_rows):
            self.assertEqual(self.runner._build_page_text_pairs(self.page, self.image, SOURCE_TYPE_IMAGE,
                                                                self.root / "w"), [])
        self.assertEqual(len(seen), 1)

    def test_vision_read_timeout_does_not_retry_short_and_transient_error_retries_with_watermark_warn(self) -> None:
        # 使用完全虚构的阿/英出口发票数据（Al-Noor Materials Trading Co. / 88421009312 / 48520 KG）
        # 子场景 1：瞬态连接中断（RemoteProtocolError）会保持 2048px JPEG 重试一次并成功返回，不写退回本地 OCR 告警。
        hi_res = self.root / "synthetic_invoice_hires.png"
        Image.new("RGB", (1800, 2400), "white").save(hi_res)
        page_hi = PdfPageRecord(page_number=2, source_image_path=str(hi_res))
        invoice_rows = [
            _ocr_row("Invoice No: 88421009312", (120, 140, 760, 190), ocr_score=0.92),
            _ocr_row("Weight: 48520 KG", (120, 320, 620, 370), ocr_score=0.92),
        ]
        translate = _Translator({
            "Invoice No: 88421009312": "发票号：88421009312",
            "Weight: 48520 KG": "重量：48520 公斤",
        })
        runner = _runner(self.root, hi_res, hooks=InplaceHooks(translate=translate, ocr_reader=None))
        runner._page_text_reader_configs = [("统一与复核模型", _reader_config("terra"))]

        fake_now = [500.0]
        attempts: list[dict] = []

        def transient_then_ok(client, *, model_config, instructions, user_text, images):
            specs = []
            for img_path in images:
                with Image.open(img_path) as im:
                    specs.append((img_path.suffix.lower(), im.format, max(im.size)))
            attempts.append({"timeout": client.timeout_seconds, "stream": client.stream, "images": specs})
            if len(attempts) == 1:
                fake_now[0] += 8.0
                raise httpx.RemoteProtocolError("upstream connection reset")
            fake_now[0] += 60.0
            return json.dumps({
                "boxes": [
                    {"id": 1, "text": "Invoice No: 88421009312", "unsure": False},
                    {"id": 2, "text": "Weight: 48520 KG", "unsure": False},
                ]
            })

        with patch.object(ptl.time, "monotonic", side_effect=lambda: fake_now[0]), \
                patch.object(ptl, "read_rows", return_value=([dict(r) for r in invoice_rows], "en")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=transient_then_ok):
            pairs = runner._build_page_text_pairs(page_hi, hi_res, SOURCE_TYPE_IMAGE, self.root / "w_retry")

        self.assertEqual(len(attempts), 2)
        for attempt in attempts:
            self.assertIs(attempt["stream"], False)
            self.assertEqual(len(attempt["images"]), 2)
            for suffix, fmt, long_edge in attempt["images"]:
                self.assertEqual(suffix, ".jpg")
                self.assertEqual(fmt, "JPEG")
                self.assertEqual(long_edge, 2048)
        self.assertGreaterEqual(attempts[0]["timeout"], 240.0)
        self.assertGreaterEqual(attempts[1]["timeout"], 240.0)
        self.assertEqual(
            pairs,
            [("Invoice No: 88421009312", "发票号：88421009312"), ("Weight: 48520 KG", "重量：48520 公斤")],
        )
        retry_warns = [msg for lvl, msg in _visible_log_entries(runner) if lvl == "WARN" and "本地文字识别" in msg]
        self.assertEqual(retry_warns, [])

        # 子场景 2：带斜水印虚构发票首次请求超时 -> 不再用更短时间重试同一慢模型（只请求 1 次），
        # 直接退回本地 OCR，任务日志写 WARN 说明原因（不泄露 URL/密钥）+ pre_read_issues 注入水印存疑提醒。
        wm_path = self.root / "synthetic_invoice_watermark.png"
        _synthetic_watermarked_invoice_image((1400, 1800)).save(wm_path)
        page_wm = PdfPageRecord(page_number=2, source_image_path=str(wm_path))
        runner_wm = _runner(self.root, wm_path, hooks=InplaceHooks(translate=translate, ocr_reader=None))
        runner_wm._page_text_reader_configs = [("统一与复核模型", _reader_config("terra"))]
        wm_calls = 0

        def always_timeout(client, *, model_config, instructions, user_text, images):
            nonlocal wm_calls
            wm_calls += 1
            raise httpx.ReadTimeout("timed out against https://terra.example/v1?key=secret_token")

        with patch.object(ptl, "read_rows", return_value=([dict(r) for r in invoice_rows], "en")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=always_timeout):
            runner_wm._build_page_text_pairs(page_wm, wm_path, SOURCE_TYPE_IMAGE, self.root / "w_wm")

        self.assertEqual(wm_calls, 1)
        wm_logs = _visible_log_entries(runner_wm)
        fallback_warns = [msg for lvl, msg in wm_logs if lvl == "WARN" and "本地文字识别" in msg]
        self.assertTrue(fallback_warns, wm_logs)
        self.assertTrue(any("超时" in msg for msg in fallback_warns), fallback_warns)
        self.assertFalse(any("secret_token" in msg or "https://" in msg for _lvl, msg in wm_logs), wm_logs)
        wm_ctx = runner_wm._page_text_check_context(page_wm, str(wm_path))
        self.assertIsNotNone(wm_ctx)
        self.assertTrue(
            any("水印" in issue and "本地文字识别" in issue for issue in wm_ctx.pre_read_issues),
            wm_ctx.pre_read_issues,
        )

        # 子场景 3（对照）：无水印白底源图超时退回本地 OCR -> 只请求 1 次、有 WARN，但不误报水印存疑提醒。
        clean_path = self.root / "synthetic_invoice_clean.png"
        Image.new("RGB", (1400, 1800), "white").save(clean_path)
        page_clean = PdfPageRecord(page_number=2, source_image_path=str(clean_path))
        runner_clean = _runner(self.root, clean_path, hooks=InplaceHooks(translate=translate, ocr_reader=None))
        runner_clean._page_text_reader_configs = [("统一与复核模型", _reader_config("terra"))]
        clean_calls = 0

        def always_timeout_clean(client, *, model_config, instructions, user_text, images):
            nonlocal clean_calls
            clean_calls += 1
            raise httpx.ReadTimeout("timed out")

        with patch.object(ptl, "read_rows", return_value=([dict(r) for r in invoice_rows], "en")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=always_timeout_clean):
            runner_clean._build_page_text_pairs(page_clean, clean_path, SOURCE_TYPE_IMAGE, self.root / "w_clean")
        self.assertEqual(clean_calls, 1)
        clean_logs = _visible_log_entries(runner_clean)
        self.assertTrue(any(lvl == "WARN" and "本地文字识别" in msg for lvl, msg in clean_logs), clean_logs)
        clean_ctx = runner_clean._page_text_check_context(page_clean, str(clean_path))
        self.assertIsNotNone(clean_ctx)
        self.assertFalse(any("水印" in issue for issue in clean_ctx.pre_read_issues), clean_ctx.pre_read_issues)

        # 子场景 4：瞬态错误发生很晚、剩余总预算不足时不再重试，确保单页总预读耗时严格受总预算封顶。
        late_now = [2000.0]
        late_calls = 0
        runner_late = _runner(self.root, clean_path, hooks=InplaceHooks(translate=translate, ocr_reader=None))
        runner_late._page_text_reader_configs = [("统一与复核模型", _reader_config("terra"))]

        def late_504(client, *, model_config, instructions, user_text, images):
            nonlocal late_calls
            late_calls += 1
            late_now[0] += ptl.READ_TOTAL_BUDGET_SECONDS - 5.0
            req = httpx.Request("POST", "https://terra.example/v1/responses")
            resp = httpx.Response(504, text="Gateway Timeout", request=req)
            raise httpx.HTTPStatusError("504", request=req, response=resp)

        with patch.object(ptl.time, "monotonic", side_effect=lambda: late_now[0]), \
                patch.object(ptl, "read_rows", return_value=([dict(r) for r in invoice_rows], "en")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=late_504):
            runner_late._build_page_text_pairs(page_clean, clean_path, SOURCE_TYPE_IMAGE, self.root / "w_late")
        self.assertEqual(late_calls, 1)

    def test_504_retries_once_and_non_timeout_path_is_unchanged(self) -> None:
        # 正常不超时路径：仅请求 1 次，不写退回本地 OCR 的 WARN，不注入水印兜底
        wm_path = self.root / "wm_ok.png"
        _synthetic_watermarked_invoice_image((1400, 1800)).save(wm_path)
        page_wm = PdfPageRecord(page_number=2, source_image_path=str(wm_path))
        rows = [_ocr_row("Weight: 48520 KG", (120, 320, 620, 370), ocr_score=0.9)]
        translate = _Translator({"Weight: 48520 KG": "重量：48520 公斤"})
        runner_ok = _runner(self.root, wm_path, hooks=InplaceHooks(translate=translate, ocr_reader=None))
        runner_ok._page_text_reader_configs = [("统一与复核模型", _reader_config("terra"))]
        calls = 0

        def ok_first_try(_client, *, model_config, instructions, user_text, images):
            nonlocal calls
            calls += 1
            return json.dumps({"boxes": [{"id": 1, "text": "Weight: 48520 KG", "unsure": False}]})

        with patch.object(ptl, "read_rows", return_value=([dict(r) for r in rows], "en")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=ok_first_try):
            pairs = runner_ok._build_page_text_pairs(page_wm, wm_path, SOURCE_TYPE_IMAGE, self.root / "w_ok")
        self.assertEqual(calls, 1)
        self.assertEqual(pairs, [("Weight: 48520 KG", "重量：48520 公斤")])
        ctx_ok = runner_ok._page_text_check_context(page_wm, str(wm_path))
        self.assertIsNotNone(ctx_ok)
        self.assertEqual(ctx_ok.pre_read_issues, [])

        # HTTP 504 网关超时也会降分辨率重试一次并成功
        runner_504 = _runner(self.root, wm_path, hooks=InplaceHooks(translate=translate, ocr_reader=None))
        runner_504._page_text_reader_configs = [("统一与复核模型", _reader_config("terra"))]
        calls_504 = 0

        def fail_504_once(_client, *, model_config, instructions, user_text, images):
            nonlocal calls_504
            calls_504 += 1
            if calls_504 == 1:
                req = httpx.Request("POST", "https://terra.example/v1/responses")
                resp = httpx.Response(504, text="Gateway Timeout", request=req)
                raise httpx.HTTPStatusError("504", request=req, response=resp)
            return json.dumps({"boxes": [{"id": 1, "text": "Weight: 48520 KG", "unsure": False}]})

        with patch.object(ptl, "read_rows", return_value=([dict(r) for r in rows], "en")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=fail_504_once):
            pairs_504 = runner_504._build_page_text_pairs(page_wm, wm_path, SOURCE_TYPE_IMAGE, self.root / "w_504")
        self.assertEqual(calls_504, 2)
        self.assertEqual(pairs_504, [("Weight: 48520 KG", "重量：48520 公斤")])

    def test_slow_vision_model_returning_after_150s_succeeds_without_timeout_fallback(self) -> None:
        # 复现 #756 预读回退：实测模型看图读字需要 120s 以上（第二次候选第 1 页实测 ~143–183s）。
        # 用假时钟模拟 150s 返回的慢模型，预读必须成功，不能超时退回本地 OCR。
        hi_res = self.root / "synthetic_invoice_slow_150s.png"
        Image.new("RGB", (1800, 2400), "white").save(hi_res)
        page_hi = PdfPageRecord(page_number=1, source_image_path=str(hi_res))
        invoice_rows = [
            _ocr_row("Invoice No: 88421009312", (120, 140, 760, 190), ocr_score=0.3),
            _ocr_row("Weight: 48520 KG", (120, 320, 620, 370), ocr_score=0.3),
        ]
        translate = _Translator({
            "Invoice No: 88421009312": "发票号：88421009312",
            "Weight: 48520 KG": "重量：48520 公斤",
        })
        runner = _runner(self.root, hi_res, hooks=InplaceHooks(translate=translate, ocr_reader=None))
        runner._page_text_reader_configs = [("统一与复核模型", _reader_config("terra"))]

        fake_now = [1000.0]
        calls: list[dict] = []
        model_latency_seconds = 150.0

        def slow_model_read(client, *, model_config, instructions, user_text, images):
            specs = []
            for img_path in images:
                with Image.open(img_path) as im:
                    specs.append((img_path.suffix.lower(), im.format, max(im.size)))
            calls.append({
                "timeout": client.timeout_seconds,
                "stream": client.stream,
                "images": specs,
            })
            if client.timeout_seconds < model_latency_seconds:
                fake_now[0] += client.timeout_seconds
                raise httpx.ReadTimeout(f"model still reading at {client.timeout_seconds:.0f}s")
            fake_now[0] += model_latency_seconds
            return json.dumps({
                "boxes": [
                    {"id": 1, "text": "Invoice No: 88421009312", "unsure": False},
                    {"id": 2, "text": "Weight: 48520 KG", "unsure": False},
                ]
            })

        with patch.object(ptl.time, "monotonic", side_effect=lambda: fake_now[0]), \
                patch.object(ptl, "read_rows", return_value=([dict(r) for r in invoice_rows], "en")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=slow_model_read):
            pairs = runner._build_page_text_pairs(page_hi, hi_res, SOURCE_TYPE_IMAGE, self.root / "w_slow150")

        self.assertEqual(len(calls), 1)
        self.assertGreaterEqual(calls[0]["timeout"], 240.0)
        self.assertIs(calls[0]["stream"], False)
        self.assertEqual(calls[0]["images"][0][1], "JPEG")
        self.assertEqual(calls[0]["images"][0][2], 2048)
        self.assertEqual(
            pairs,
            [("Invoice No: 88421009312", "发票号：88421009312"), ("Weight: 48520 KG", "重量：48520 公斤")],
        )
        fallback_warns = [msg for lvl, msg in _visible_log_entries(runner) if lvl == "WARN" and "本地文字识别" in msg]
        self.assertEqual(fallback_warns, [])

    def test_first_vision_read_wait_never_shorter_than_observed_model_read_time(self) -> None:
        # 守门测试（防止以后再次像 #756 一样把首次等待调到低于实测模型读字时间）：
        # 按实际运行时生效给 OpenAICompatiblePdfReviewClient 的 timeout_seconds 断言（覆盖多常量组合结果）。
        observed_floor = ptl.OBSERVED_VISION_READ_MIN_WAIT_SECONDS
        self.assertGreaterEqual(observed_floor, 180.0)

        sample = self.root / "synthetic_invoice_floor.png"
        Image.new("RGB", (1400, 1800), "white").save(sample)
        page_sample = PdfPageRecord(page_number=1, source_image_path=str(sample))
        rows = [_ocr_row("Weight: 48520 KG", (120, 320, 620, 370), ocr_score=0.9)]
        runner = _runner(
            self.root,
            sample,
            hooks=InplaceHooks(translate=_Translator({"Weight: 48520 KG": "重量：48520 公斤"}), ocr_reader=None),
        )
        runner._page_text_reader_configs = [("统一与复核模型", _reader_config("terra"))]

        effective_timeouts: list[float] = []

        def capture_timeout(client, *, model_config, instructions, user_text, images):
            effective_timeouts.append(float(client.timeout_seconds))
            return json.dumps({"boxes": [{"id": 1, "text": "Weight: 48520 KG", "unsure": False}]})

        with patch.object(ptl, "read_rows", return_value=([dict(r) for r in rows], "en")), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      autospec=True, side_effect=capture_timeout):
            runner._build_page_text_pairs(page_sample, sample, SOURCE_TYPE_IMAGE, self.root / "w_floor")

        self.assertEqual(len(effective_timeouts), 1)
        effective_first_wait = effective_timeouts[0]
        self.assertGreaterEqual(effective_first_wait, observed_floor)
        self.assertGreaterEqual(effective_first_wait, 240.0)
        self.assertGreaterEqual(ptl.READ_TOTAL_BUDGET_SECONDS, effective_first_wait)
        self.assertLessEqual(ptl.READ_TOTAL_BUDGET_SECONDS, 290.0)


class ImageRequestsAndVisionStreamTests(unittest.TestCase):
    def test_image_data_url_detects_jpeg_and_keeps_png(self) -> None:
        from core.image_requests import build_vision_payload, image_data_url

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jpg_path = root / "sample.jpg"
            png_path = root / "sample.png"
            Image.new("RGB", (8, 8), "white").save(jpg_path, format="JPEG", quality=85)
            Image.new("RGB", (8, 8), "white").save(png_path, format="PNG")
            self.assertTrue(image_data_url(jpg_path).startswith("data:image/jpeg;base64,"))
            self.assertTrue(image_data_url(png_path).startswith("data:image/png;base64,"))
            default_payload = build_vision_payload("chat", model="m", instructions="sys", user_text="hi", images=[jpg_path])
            self.assertIs(default_payload["stream"], False)
            self.assertTrue(default_payload["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
            stream_payload = build_vision_payload(
                "responses", model="m", instructions="sys", user_text="hi", images=[jpg_path], stream=True
            )
            self.assertIs(stream_payload["stream"], True)

    def test_review_client_stream_chat_responses_json_and_unsupported_fallback(self) -> None:
        from core.formats.pdf.pdf_review import OpenAICompatiblePdfReviewClient
        from core.model_roles import EffectiveModelConfig

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "p.jpg"
            Image.new("RGB", (8, 8), "white").save(img, format="JPEG", quality=85)

            # 1) chat SSE 流式回包
            chat_sse = (
                'data: {"choices":[{"delta":{"content":"{\\"boxes\\":"}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"[]}"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
            cfg_chat = EffectiveModelConfig(
                role="pdf_review", label="统一与复核模型", capability="vision_text", mode="cloud",
                provider="custom_openai", model="vision-m", api_key="k",
                base_url="https://relay.example/v1", api_mode="chat",
            )
            transport_chat = httpx.MockTransport(
                lambda _req: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=chat_sse)
            )
            with patch("core.system_proxy.http_client", side_effect=lambda **_kw: httpx.Client(transport=transport_chat)):
                reply = OpenAICompatiblePdfReviewClient(timeout_seconds=30.0, stream=True).read_images(
                    model_config=cfg_chat, instructions="sys", user_text="hi", images=[img]
                )
            self.assertEqual(reply, '{"boxes":[]}')

            # 2) responses SSE 流式回包
            resp_sse = (
                'data: {"type":"response.output_text.delta","delta":"{\\"boxes\\":[]"}\n\n'
                'data: {"type":"response.completed","response":{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"{\\"boxes\\":[]}"}]}]}}\n\n'
            )
            cfg_resp = EffectiveModelConfig(
                role="pdf_review", label="统一与复核模型", capability="vision_text", mode="cloud",
                provider="custom_openai", model="vision-m", api_key="k",
                base_url="https://relay.example/v1", api_mode="responses",
            )
            transport_resp = httpx.MockTransport(
                lambda _req: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=resp_sse)
            )
            with patch("core.system_proxy.http_client", side_effect=lambda **_kw: httpx.Client(transport=transport_resp)):
                reply_resp = OpenAICompatiblePdfReviewClient(timeout_seconds=30.0, stream=True).read_images(
                    model_config=cfg_resp, instructions="sys", user_text="hi", images=[img]
                )
            self.assertEqual(reply_resp, '{"boxes":[]}')

            # 3) 上游忽略 stream=True 直接回 application/json
            transport_json = httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={"choices": [{"finish_reason": "stop", "message": {"content": '{"boxes":[{"id":1,"text":"JSON"}]}'}}]},
                )
            )
            with patch("core.system_proxy.http_client", side_effect=lambda **_kw: httpx.Client(transport=transport_json)):
                reply_json = OpenAICompatiblePdfReviewClient(timeout_seconds=30.0, stream=True).read_images(
                    model_config=cfg_chat, instructions="sys", user_text="hi", images=[img]
                )
            self.assertEqual(reply_json, '{"boxes":[{"id":1,"text":"JSON"}]}')

            # 4) 上游拒收 stream 参数（400 unsupported parameter: stream）时自动退回非流式
            seen_streams: list[bool] = []

            def fallback_handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                seen_streams.append(bool(body.get("stream")))
                if body.get("stream"):
                    return httpx.Response(
                        400,
                        json={"error": {"message": "unsupported parameter: stream", "param": "stream"}},
                    )
                return httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "stop", "message": {"content": '{"boxes":[{"id":1,"text":"OK"}]}'}}]},
                )

            transport_fb = httpx.MockTransport(fallback_handler)
            with patch("core.system_proxy.http_client", side_effect=lambda **_kw: httpx.Client(transport=transport_fb)):
                reply_fb = OpenAICompatiblePdfReviewClient(timeout_seconds=30.0, stream=True).read_images(
                    model_config=cfg_chat, instructions="sys", user_text="hi", images=[img]
                )
            self.assertEqual(seen_streams, [True, False])
            self.assertEqual(reply_fb, '{"boxes":[{"id":1,"text":"OK"}]}')


class ReaderConfigTests(unittest.TestCase):
    def _settings(self) -> AppSettings:
        settings = AppSettings(target_lang="zh")
        settings.engine.mode = "cloud"
        settings.engine.cloud_provider = "custom_openai"
        settings.engine.cloud_model = "luna"
        settings.engine.cloud_base_url = "https://relay.example/v1"
        # 图像翻译审核模型默认跟随文本翻译模型
        return settings

    def test_review_model_that_follows_the_translation_model_is_tried_once(self) -> None:
        with patch("core.model_roles.get_key", return_value="secret"):
            configs = ptl._reader_configs(self._settings())
        self.assertEqual([(label, config.model) for label, config in configs], [("文本翻译模型", "luna")])

    def test_a_model_tested_without_image_input_is_skipped(self) -> None:
        from core.image_input_check import IMAGE_INPUT_NO, set_image_input_verdict
        from core.model_roles import ROLE_TRANSLATION, resolve_effective_model_config

        settings = self._settings()
        with patch("core.model_roles.get_key", return_value="secret"):
            config = resolve_effective_model_config(settings, ROLE_TRANSLATION)
            set_image_input_verdict(settings, config, IMAGE_INPUT_NO, "不能识别图片", "2026-12-06T00:00:00")
            self.assertEqual(ptl._reader_configs(settings), [])

    def test_a_model_without_a_key_is_skipped(self) -> None:
        with patch("core.model_roles.get_key", return_value=""):
            self.assertEqual(ptl._reader_configs(self._settings()), [])



class SurfaceTests(unittest.TestCase):
    def test_image_route_gets_the_text_hooks_and_the_auto_route_keeps_its_own(self) -> None:
        from api.surfaces.base import RunnerRequest
        from api.surfaces.pdf import PdfSurface
        from api.task_contracts import TaskOptions

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = _settings(root)
            request = RunnerRequest(files=[], settings=settings, source_root=root, options=TaskOptions(),
                                    source_lang="auto", key_overrides={})
            runner = PdfSurface().build_runner(request)
            self.assertIsNone(runner._inplace_hooks)
            self.assertIsNotNone(runner._page_text_hooks)
            self.assertTrue(callable(runner._page_text_hooks.translate))

            settings.pdf.translation_route = "auto"
            runner = PdfSurface().build_runner(request)
            self.assertIsNotNone(runner._inplace_hooks)
            self.assertIsNone(runner._page_text_hooks)


if __name__ == "__main__":
    unittest.main(verbosity=2)
