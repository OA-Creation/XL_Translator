"""原位替换译成中文以外的语言，以及读中文原文（2026-10-21）。

规则与 CAD「译文写回」一致：放不下先压窄、再缩小（初始比例 → 每档 0.1 → 最小比例），
最小比例仍放不下才往下方空白处换行；译文字体按目标语言挑电脑自带的字体。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pytest

from core.drawing import DEFAULT_FIT_SETTINGS, DEFAULT_FIT_SETTINGS_ZH, FitSettings
from core.formats.pdf.pdf_vector import classify as ct
from core.formats.pdf.pdf_vector.common import norm_text, numbers
from core.formats.pdf.pdf_vector.fonts import FontSet, find_cjk_font, looks_bold, looks_serif, needs_shaping, target_supported
from core.formats.pdf.pdf_vector.runner import guess_language
from core.prompt_v2 import drawing_prompt
from core.translation_core.page_send import translate_with_retry
from settings import PdfSettings

fitz = pytest.importorskip("fitz")

FR_EN = {
    "Plan de toiture": "Roof plan",
    "Mur coupe feu 1 heure": "1-hour fire wall",
    "Détection automatique d'incendie": "Automatic fire detection",
}
ZH_FR = {
    "设备基坑": "Fosse d'équipement",
    "坑底标高": "Cote du fond de fosse",
    "一层平面图": "Plan du rez-de-chaussée",
}


def _latin_font() -> Path | None:
    return FontSet("en").pick("Roof plan é") and FontSet("en").pick("Roof plan é").path


def _fake(mapping, prompts=None):
    table = {norm_text(k): v for k, v in mapping.items()}

    def translate(texts, prompt, **_extra):
        if prompts is not None:
            prompts.append(prompt)
        return {t: table.get(norm_text(t), t) for t in texts}

    return translate


class _PageCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _run(self, build, mapping, target, **kwargs):
        from core.formats.pdf.pdf_vector import translate_page_inplace

        source = self.root / "source.pdf"
        doc = fitz.open()
        page = doc.new_page(width=842, height=595)
        build(page)
        doc.save(source)
        prompts: list[str] = []
        result = translate_page_inplace(source, 0, self.root / "work", translate=_fake(mapping, prompts),
                                        source_lang="auto", target_lang=target, **kwargs)
        return result, prompts


@unittest.skipUnless(_latin_font(), "no Latin font on this machine")
class FrenchToEnglishTests(_PageCase):
    OVERFLOW_TRANSLATION = "RoofTranslationThatCannotFitInAnyVerifiedBlankSlot" * 8
    def _build(self, page):
        page.insert_text((60, 60), "Plan de toiture", fontsize=20)
        page.draw_rect(fitz.Rect(55, 90, 230, 130), color=(0, 0, 0), width=0.8)
        page.insert_text((60, 115), "Mur coupe feu 1 heure", fontsize=11)
        page.insert_text((60, 170), "Détection automatique d'incendie", fontsize=11)
        page.draw_line((40, 200), (800, 200), color=(1, 0, 0), width=1)

    def test_english_replaces_french_and_keeps_the_drawing(self):
        result, prompts = self._run(self._build, FR_EN, "en")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.written, 3)
        self.assertEqual(result.source_lang, "fr")
        self.assertIn(drawing_prompt("fr", "en"), prompts[0])
        with fitz.open(result.output_pdf) as out:
            text = out[0].get_text()
            fonts = {f[3] for f in out[0].get_fonts(full=True)}
            self.assertEqual(len(out[0].get_drawings()), 2)   # the frame and the red line survive
        for english in FR_EN.values():
            self.assertIn(english, text)
        self.assertNotIn("Plan de toiture", text)
        # 西文译文用西文字体写，不用中文黑体
        self.assertFalse(any("Hei" in name or "CJK" in name for name in fonts), fonts)

    def test_lines_already_in_the_target_language_are_kept(self):
        def build(page):
            page.insert_text((60, 60), "Plan de toiture", fontsize=20)
            page.insert_text((60, 120), "Coupe A-A", fontsize=11)

        result, _prompts = self._run(build, FR_EN, "fr")
        # 译成法文：法文标注本来就是目标语言，一处不换，这一页保留原样
        self.assertEqual(result.written, 0)
        self.assertEqual(result.kept, 2)

    def test_a_label_packed_against_a_code_leaves_the_code_whole(self):
        # 行距 8 磅、字号 10 磅：两行的字框（Helvetica 高 1.37 个字号）叠进对方三分之一，
        # 换掉标注时型号曾整行被删（macOS 上 Arial Unicode 的中文标注同样如此）
        mapping = {"Capacité 500 portes": "Capacity 500 doors"}
        for above, below in (("5*TN3000", "Capacité 500 portes"), ("Capacité 500 portes", "5*TN3000")):
            with self.subTest(above=above):
                def build(page, above=above, below=below):
                    page.insert_text((100, 100), above, fontsize=10)
                    page.insert_text((100, 108), below, fontsize=10)

                result, _prompts = self._run(build, mapping, "en")
                self.assertEqual(result.written, 1, result.review_items)
                with fitz.open(result.output_pdf) as out:
                    text = out[0].get_text()
                self.assertIn("5*TN3000", text)
                self.assertIn("Capacity 500 doors", text)
                self.assertNotIn("Capacité", text)

    def test_text_layer_reads_plain_spaces_and_hyphens(self):
        # Arial on macOS draws the space and U+00A0, the hyphen and U+00AD with one glyph each;
        # MuPDF's map then read 「1\xadhour\xa0fire\xa0wall」.  Same map on the font here.
        from core.formats.pdf.pdf_vector.writeback import set_to_unicode

        path, text = _latin_font(), "1-hour fire wall"
        font = fitz.Font(fontfile=str(path))
        doc = fitz.open()
        page = doc.new_page()
        page.insert_font(fontname="XLT0", fontfile=str(path))
        page.insert_text((50, 100), text, fontname="XLT0", fontsize=12)
        xref = next(f[0] for f in page.get_fonts(full=True) if f[4] == "XLT0")
        mac = {" ": "\xa0", "-": "\xad"}
        pairs = "\n".join(f"<{font.has_glyph(ord(c)):04x}> <{ord(mac.get(c, c)):04x}>" for c in sorted(set(text)))
        bad = ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CMapName /Adobe-Identity-UCS def\n"
               "/CMapType 2 def\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
               f"{len(set(text))} beginbfchar\n{pairs}\nendbfchar\nendcmap\n"
               "CMapName currentdict /CMap defineresource pop\nend\nend\n")
        doc.update_stream(int(doc.xref_get_key(xref, "ToUnicode")[1].split()[0]), bad.encode())

        def read(d):
            with fitz.open("pdf", d.tobytes()) as copy:
                return copy[0].get_text().strip()

        self.assertEqual(read(doc), "1\xadhour\xa0fire\xa0wall")
        set_to_unicode(doc, page, {"XLT0": (font, set(text))})
        self.assertEqual(read(doc), text)

    def _build_tight_label(self, page):
        page.draw_rect(fitz.Rect(55, 50, 160, 82), color=(0, 0, 0), fill=(0, 0, 0), width=0.8)
        page.insert_text((60, 70), "Plan de toiture", fontsize=10, color=(1, 1, 1))

    def test_default_overflow_policy_writes_translation_and_marks_review(self):
        result, _prompts = self._run(self._build_tight_label, {"Plan de toiture": self.OVERFLOW_TRANSLATION}, "en",
                                     fit=FitSettings(0.4, 0.4))
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.written, 1)
        self.assertEqual(result.overflow_written, 1)
        self.assertEqual(result.not_written, 0)
        self.assertEqual(result.review_items[0]["kind"], "overflow")
        with fitz.open(result.output_pdf) as out:
            self.assertIn(self.OVERFLOW_TRANSLATION, out[0].get_text())
            self.assertNotIn("Plan de toiture", out[0].get_text())

    def test_preserve_original_policy_keeps_translation_when_it_does_not_fit(self):
        result, _prompts = self._run(self._build_tight_label, {"Plan de toiture": self.OVERFLOW_TRANSLATION}, "en",
                                     fit=FitSettings(0.4, 0.4), overflow_policy="preserve_original")
        self.assertEqual(result.written, 0)
        self.assertEqual(result.overflow_written, 0)
        self.assertEqual(result.not_written, 1)
        self.assertEqual(result.review_items[0]["reason"], "空间不够，放不下译文")
        with fitz.open(result.output_pdf) as out:
            self.assertIn("Plan de toiture", out[0].get_text())
            self.assertNotIn(self.OVERFLOW_TRANSLATION, out[0].get_text())


@unittest.skipUnless(find_cjk_font() and _latin_font(), "no CJK or Latin font on this machine")
class ChineseToFrenchTests(_PageCase):
    def _build(self, page):
        page.insert_font(fontname="zh", fontfile=str(find_cjk_font()))
        for x in (60, 200, 340):
            page.draw_line((x, 80), (x, 160), color=(0, 0, 0), width=0.8)
        for y in (80, 120, 160):
            page.draw_line((60, y), (340, y), color=(0, 0, 0), width=0.8)
        page.insert_text((70, 105), "设备基坑", fontname="zh", fontsize=12)
        page.insert_text((210, 105), "坑底标高", fontname="zh", fontsize=12)
        page.insert_text((70, 145), "-0.090", fontsize=10)
        page.insert_text((400, 60), "一层平面图", fontname="zh", fontsize=20)

    def test_chinese_text_layer_is_translated_into_french(self):
        result, prompts = self._run(self._build, ZH_FR, "fr", tesseract="/no/tesseract/here")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.written, 3)
        self.assertEqual(result.kept, 1)                     # -0.090
        self.assertEqual(result.source_lang, "zh")
        self.assertFalse(result.ocr_used)                    # no Latin OCR over Chinese strokes
        self.assertTrue(result.ocr_skipped_cjk)
        self.assertIn(drawing_prompt("zh", "fr"), prompts[0])
        with fitz.open(result.output_pdf) as out:
            text = out[0].get_text()
        self.assertIn("Fosse d'équipement", text)
        self.assertIn("Plan du rez-de-chaussée", text)
        self.assertNotIn("设备基坑", text)

    def test_a_translation_still_holding_chinese_is_not_written(self):
        result, _prompts = self._run(self._build, {**ZH_FR, "设备基坑": "Fosse 设备"}, "fr")
        self.assertEqual(result.written, 2)
        self.assertEqual(result.review, 1)
        self.assertEqual(result.review_items[0]["reason"], "译文中仍有原文")

    def test_removing_a_label_leaves_the_code_right_above_it(self):
        # 型号和容量叠得很紧（行距小于字框高）：换掉「500门」不能把上一行型号的字一起删掉
        def build(page):
            page.insert_font(fontname="zh", fontfile=str(find_cjk_font()))
            page.insert_text((100, 100), "5*TN3000", fontsize=10)
            page.insert_text((100, 108), "500门", fontname="zh", fontsize=10)

        result, _prompts = self._run(build, {"500门": "Capacité : 500"}, "fr")
        self.assertEqual(result.written, 1, result.review_items)
        with fitz.open(result.output_pdf) as out:
            text = out[0].get_text()
        self.assertIn("5*TN3000", text)
        # 排印规则（Q7）：冒号前写的是不换行空格。有的系统字体（macOS 的 Arial）里不换行空格
        # 和普通空格共用一个字形，文字层只能读回其中一个，读回的是普通空格（set_to_unicode）。
        font = fitz.Font(fontfile=str(_latin_font()))
        shared = font.has_glyph(0xA0) == font.has_glyph(0x20)
        self.assertIn("Capacité : 500" if shared else "Capacité\u00a0: 500", text)
        self.assertNotIn("门", text)

    def test_dates_written_with_month_names_are_written(self):
        def build(page):
            page.insert_font(fontname="zh", fontfile=str(find_cjk_font()))
            page.insert_text((60, 100), "2026年3月24日", fontname="zh", fontsize=10)
            page.insert_text((60, 160), "2026年4月1日", fontname="zh", fontsize=10)

        result, _prompts = self._run(build, {"2026年3月24日": "24 mars 2026", "2026年4月1日": "1er avril 2026"}, "fr")
        self.assertEqual(result.written, 2, result.review_items)

    def test_chinese_target_keeps_chinese_labels(self):
        result, _prompts = self._run(self._build, ZH_FR, "zh")
        self.assertEqual(result.written, 0)
        self.assertEqual(result.kept, 4)


def _strokes(page, x, y, chars, size=12):
    """画成线条的字：每个字几笔短线（没有文字层），像 CAD 导出的图纸。"""
    for n in range(chars):
        x0 = x + n * size
        page.draw_line((x0 + 1, y + 2), (x0 + size - 1, y + 2), color=(0, 0, 0), width=0.6)
        page.draw_line((x0 + size / 2, y + 1), (x0 + size / 2, y + size - 1), color=(0, 0, 0), width=0.6)
        page.draw_line((x0 + 2, y + size - 2), (x0 + size - 2, y + size - 2), color=(0, 0, 0), width=0.6)


def _ocr_row(text, x, y, size=12, score=0.98, dpi=200):
    """PP-OCR 读出的一行（core.pdf_vector.cjk_ocr 的格式，显示像素，默认 200 dpi）。"""
    k = dpi / 72
    words = [{"text": ch, "score": score, "box": [(x + n * size) * k, y * k, (x + (n + 1) * size) * k, (y + size) * k],
              "sp": False} for n, ch in enumerate(text)]
    return {"origin": "ocr", "source_text": text, "display_box": [x * k, y * k, (x + len(text) * size) * k, (y + size) * k],
            "display_rotation": 0, "words": words, "ocr_score": score, "source_passes": ["ppocr_h"],
            "clipped": False, "engine": "ppocr"}


def _raster_dpi(gray, page_width=842):
    """识别模型看到的图的分辨率（原位替换给它的图比整页更清楚，见 extract.OCR_DPI）。"""
    return gray.size[0] * 72 / page_width


class ChineseLetteringReadByTheComponentTests(_PageCase):
    """线条字由文字识别组件里的 PP-OCR 读（#20：Windows 上中文图纸认成一串西文乱码）。"""

    LABELS = (("设备基坑", 100, 100), ("坑底标高", 100, 160))

    def _build(self, page, title=""):
        if title:
            page.insert_text((600, 560), title, fontsize=9)
        for text, x, y in self.LABELS:
            _strokes(page, x, y, len(text))
        page.draw_line((40, 300), (800, 300), color=(1, 0, 0), width=1)

    def _reader(self, calls):
        def read(gray, progress=None):
            calls.append(gray.size)
            if progress:
                progress(1, 1)
            return [_ocr_row(text, x, y, dpi=_raster_dpi(gray)) for text, x, y in self.LABELS]

        return read

    @unittest.skipUnless(_latin_font(), "no Latin font on this machine")
    def test_chinese_strokes_are_read_and_translated(self):
        calls: list = []
        # 文字层只有图框里一行英文：以前按英文去认，中文线条读成乱码
        result, prompts = self._run(lambda page: self._build(page, "DRAWING NO. E-101 SCALE 1:100"), ZH_FR, "fr",
                                    tesseract="/no/tesseract/here", ocr_reader=self._reader(calls))
        self.assertTrue(result.ok, result.error)
        # 线条字按 300 dpi 读（比整页的 200 dpi 清楚），读出的框再换回 200 dpi
        sharp = (fitz.Rect(0, 0, 842, 595) * fitz.Matrix(300 / 72, 300 / 72)).irect
        self.assertEqual(calls, [(sharp.width, sharp.height)])
        self.assertEqual(result.source_lang, "zh")
        self.assertTrue(result.ocr_used)
        self.assertFalse(result.ocr_skipped_cjk)
        self.assertEqual(result.written, 2, result.review_items)
        self.assertIn(drawing_prompt("zh", "fr"), prompts[0])
        with fitz.open(result.output_pdf) as out:
            text = out[0].get_text()
            lines = [d for d in out[0].get_drawings() if d["rect"].width > 500]
            strokes = [d for d in out[0].get_drawings() if fitz.Rect(95, 95, 155, 177).contains(d["rect"])]
        self.assertIn("Fosse d'équipement", text)
        self.assertIn("Cote du fond de fosse", text)
        self.assertEqual(len(lines), 1)   # the red line crossing the sheet survives
        self.assertEqual(strokes, [])     # the Chinese strokes are gone

    @unittest.skipUnless(_latin_font(), "no Latin font on this machine")
    def test_a_letter_spaced_label_is_translated_as_one_word(self):
        def build(page):
            _strokes(page, 100, 100, 1)
            _strokes(page, 130, 100, 1)

        def read(gray, progress=None):
            return [_ocr_row("姓", 100, 100, dpi=_raster_dpi(gray)), _ocr_row("名", 130, 100, dpi=_raster_dpi(gray))]

        seen: list = []

        def translate(texts, prompt, **_extra):
            seen.extend(texts)
            return {t: {"姓名": "Nom"}.get(t, t) for t in texts}

        from core.formats.pdf.pdf_vector import translate_page_inplace

        source = self.root / "source.pdf"
        doc = fitz.open()
        build(doc.new_page(width=842, height=595))
        doc.save(source)
        result = translate_page_inplace(source, 0, self.root / "work", translate=translate, source_lang="zh",
                                        target_lang="fr", ocr_reader=read)
        self.assertEqual(seen, ["姓名"])
        self.assertEqual(result.written, 1, result.review_items)

    def test_an_unsure_character_is_kept_for_review(self):
        def read(gray, progress=None):
            row = _ocr_row("设备基坑", 100, 100, dpi=_raster_dpi(gray))
            row["words"][2]["score"] = 0.2
            return [row]

        result, _prompts = self._run(self._build, ZH_FR, "fr", ocr_reader=read)
        self.assertEqual(result.written, 0)
        self.assertEqual(result.review, 1)

    def test_korean_pages_are_not_given_to_the_reader(self):
        calls: list = []

        def build(page):
            self._build(page)
            font = find_cjk_font()
            if font:
                page.insert_font(fontname="ko", fontfile=str(font))
            page.insert_text((400, 60), "도면 번호", fontname="ko" if font else "helv", fontsize=12)

        result, _prompts = self._run(build, {}, "fr", ocr_reader=self._reader(calls))
        if result.source_lang != "ko":
            self.skipTest("no font with Hangul on this machine")
        self.assertEqual(calls, [])
        self.assertFalse(result.ocr_used)
        self.assertTrue(result.ocr_skipped_cjk)

    def test_russian_and_arabic_strokes_are_not_read_as_latin_look_alikes(self):
        # 识别模型和 Tesseract 都只认拉丁字母：俄文 ОХРАНА 会读成 OXPAHA（把握满分）拿去乱翻。
        from core.formats.pdf.pdf_vector import translate_page_inplace

        source = self.root / "source.pdf"
        doc = fitz.open()
        self._build(doc.new_page(width=842, height=595))
        doc.save(source)
        for lang in ("ru", "ar", "el"):
            calls: list = []
            with self.subTest(lang=lang):
                result = translate_page_inplace(source, 0, self.root / f"work-{lang}", translate=_fake({}, []),
                                                source_lang=lang, target_lang="zh", ocr_reader=self._reader(calls),
                                                tesseract="/no/tesseract/here")
                self.assertEqual(calls, [])
                self.assertFalse(result.ocr_used)
                self.assertTrue(result.ocr_skipped_cjk)

    def _pack_reader(self, calls, rows, packs=("arabic", "cyrillic", "korean")):
        def read(gray, progress=None, packs=(), own=""):
            calls.append(tuple(packs))
            self.owns.append(own)
            return [_ocr_row(text, x, y, dpi=_raster_dpi(gray)) for text, x, y in rows]

        read.packs = frozenset(packs)
        return read

    @unittest.skipUnless(_latin_font(), "no Latin font on this machine")
    def test_with_the_language_pack_russian_strokes_are_read_and_translated(self):
        calls: list = []
        rows = (("ОХРАНА", 100, 100), ("ВХОД", 100, 160))
        source = self.root / "source.pdf"
        doc = fitz.open()
        page = doc.new_page(width=842, height=595)
        for text, x, y in rows:
            _strokes(page, x, y, len(text))
        doc.save(source)
        from core.formats.pdf.pdf_vector import translate_page_inplace

        prompts: list[str] = []
        self.owns: list = []
        result = translate_page_inplace(source, 0, self.root / "work-ru", source_lang="ru", target_lang="en",
                                        translate=_fake({"ОХРАНА": "Guard", "ВХОД": "Entry"}, prompts),
                                        ocr_reader=self._pack_reader(calls, rows))
        # 只带上俄文要的那个语言包，它就是原文语言的
        self.assertEqual(calls, [("cyrillic",)])
        self.assertEqual(self.owns, ["cyrillic"])
        self.assertTrue(result.ocr_used)
        self.assertFalse(result.ocr_skipped_cjk)
        self.assertEqual(result.written, 2, result.review_items)
        self.assertIn(drawing_prompt("ru", "en"), prompts[0])
        self.assertEqual(result.source_lang, "ru")

    def test_language_packs_follow_the_source_language(self):
        source = self.root / "source.pdf"
        doc = fitz.open()
        self._build(doc.new_page(width=842, height=595))
        doc.save(source)
        from core.formats.pdf.pdf_vector import translate_page_inplace

        def packs_for(lang, have=("arabic", "cyrillic", "korean")):
            calls: list = []
            self.owns = []
            translate_page_inplace(source, 0, self.root / f"work-{lang}-{len(have)}", translate=_fake({}, []),
                                   source_lang=lang, target_lang="en",
                                   ocr_reader=self._pack_reader(calls, self.LABELS, have))
            return calls

        self.assertEqual(packs_for("ko"), [("korean",)])
        self.assertEqual(packs_for("uk"), [("cyrillic",)])
        self.assertEqual(packs_for("fa"), [("arabic",)])
        # 中文、日文、拉丁字母语言不带语言包：结果和速度都和以前一样
        self.assertEqual(packs_for("zh"), [()])
        self.assertEqual(packs_for("fr"), [()])
        # 「自动」而这一页没有文字层：什么文字都可能，装了的语言包都读
        self.assertEqual(packs_for("auto"), [("arabic", "cyrillic", "korean")])
        # 旧版组件没有这个语言包：不读（不再读成长得像的拉丁字母）
        self.assertEqual(packs_for("ru", have=("korean",)), [])

    def test_cyrillic_and_arabic_text_layers_name_their_language(self):
        from core.formats.pdf.pdf_vector.runner import guess_language

        self.assertEqual(guess_language(["ПЛАН ПЕРВОГО ЭТАЖА", "M 1:100"]), "ru")
        self.assertEqual(guess_language(["مخطط الطابق الأرضي", "A-101"]), "ar")
        self.assertEqual(guess_language(["Plan de toiture", "Mur coupe feu de la cage"]), "fr")

    def test_the_page_note_says_what_would_read_the_strokes(self):
        from types import SimpleNamespace

        from core.formats.pdf.pdf_image_translation import _inplace_nothing_written_message

        def message(lang):
            result = SimpleNamespace(review_items=[], kept=0, source_lang=lang)
            return _inplace_nothing_written_message(result, cjk_ocr_skipped=True)

        # 中文、日文：装上（或更新）文字识别组件就能读；韩文、俄文等：识别模型不认
        self.assertIn("安装或更新「文字识别组件」", message("zh"))
        self.assertIn("安装或更新「文字识别组件」", message("ja"))
        # 韩文、俄文、阿拉伯文：组件里有语言包，更新组件就能读；希腊文等：还没有
        self.assertIn("画成线条的韩语未识别", message("ko"))
        self.assertIn("安装或更新「文字识别组件」", message("ru"))
        self.assertIn("希腊语暂不能识别", message("el"))
        self.assertNotIn("韩语", message("zh"))

    def test_auto_source_with_only_the_old_latin_ocr_is_flagged(self):
        # 只装了旧 Tesseract、原文「自动识别」：结果要带上标记，页面说明据此提示更新组件。
        from unittest.mock import patch

        from core.formats.pdf.pdf_vector import extract

        real_run = extract.run

        def run_without_tesseract(*args, **kwargs):
            seen.append(args[6])           # 实际交给识别的程序
            return real_run(*args[:6], None, *args[7:], **kwargs)

        def build(page):
            page.insert_text((60, 60), "PLAN DE MASSE", fontsize=14)

        seen: list = []
        with patch("core.formats.pdf.pdf_vector.runner.ocr_languages", return_value="fra"), \
                patch.object(extract, "run", side_effect=run_without_tesseract):
            result, _prompts = self._run(build, {"PLAN DE MASSE": "总平面图"}, "zh", tesseract="/old/tesseract")
        self.assertEqual(seen, ["/old/tesseract"])
        self.assertTrue(result.ocr_latin_only)
        # 有新识别模型时不标
        with patch("core.formats.pdf.pdf_vector.runner.ocr_languages", return_value="fra"):
            result, _prompts = self._run(build, {"PLAN DE MASSE": "总平面图"}, "zh", tesseract="/old/tesseract",
                                         ocr_reader=lambda gray, progress=None: [])
        self.assertFalse(result.ocr_latin_only)


class SharperRasterTests(unittest.TestCase):
    """线条字从更清楚的图上读（真实图纸上 200 dpi 漏掉的淡灰小字，300 dpi 能找到）。"""

    def test_resolution_is_300_dpi_up_to_an_a0_sheet_and_capped_beyond(self):
        from core.formats.pdf.pdf_vector import extract

        a3 = fitz.open().new_page(width=1191, height=842)
        a0 = fitz.open().new_page(width=2384, height=3370)
        huge = fitz.open().new_page(width=4768, height=3370)
        self.assertEqual(extract.ocr_resolution(a3, 200), 300)
        self.assertEqual(extract.ocr_resolution(a0, 200), 300)
        capped = extract.ocr_resolution(huge, 200)
        self.assertLess(capped, 300)
        self.assertLessEqual(4768 / 72 * capped * 3370 / 72 * capped, extract.OCR_MAX_PIXELS * 1.0001)
        # never coarser than the page itself
        self.assertEqual(extract.ocr_resolution(fitz.open().new_page(width=40000, height=40000), 200), 200)

    def test_rows_come_back_in_page_pixels(self):
        from core.formats.pdf.pdf_vector import extract

        page = fitz.open().new_page(width=842, height=595)
        seen = []

        def read(gray, progress=None):
            seen.append(gray.size)
            return [_ocr_row("设备", 100, 100, dpi=_raster_dpi(gray))]

        rows = extract.read_outlines(page, 200, read)
        self.assertGreater(seen[0][0], 842 * 200 / 72)
        want = _ocr_row("设备", 100, 100)
        for got, exp in zip(rows[0]["display_box"], want["display_box"]):
            self.assertAlmostEqual(got, exp, delta=0.5)
        for gw, ew in zip(rows[0]["words"], want["words"]):
            for got, exp in zip(gw["box"], ew["box"]):
                self.assertAlmostEqual(got, exp, delta=0.5)


class LetterSpacedLabelTests(unittest.TestCase):
    """图签里拉开字距的「姓　名」「给 排 水」：检测时一个字一个框，单独翻译意思就变了。"""

    def _join(self, rows, V=(), Hs=(), others=()):
        from core.formats.pdf.pdf_vector.extract import join_spaced_cjk

        return sorted(join_spaced_cjk(rows, list(others), list(V), list(Hs)), key=lambda r: r["display_box"][0])

    def test_characters_spaced_out_on_one_line_are_one_label(self):
        rows = self._join([_ocr_row("姓", 100, 100), _ocr_row("名", 130, 100, score=0.96)])
        self.assertEqual([r["source_text"] for r in rows], ["姓名"])
        self.assertEqual(rows[0]["display_rotation"], 0)
        self.assertEqual(rows[0]["ocr_score"], 0.96)
        self.assertEqual([w["text"] for w in rows[0]["words"]], ["姓", "名"])
        rows = self._join([_ocr_row("给", 100, 100), _ocr_row("排", 125, 100), _ocr_row("水", 150, 100)])
        self.assertEqual([r["source_text"] for r in rows], ["给排水"])

    def test_a_table_wall_other_text_or_a_wide_gap_keeps_them_apart(self):
        k = 200 / 72
        pair = [_ocr_row("是", 100, 100), _ocr_row("否", 130, 100)]
        wall = [(121 * k, 95 * k, 118 * k)]          # x, from y, to y: runs across the line
        self.assertEqual(len(self._join(pair, V=wall)), 2)
        self.assertEqual(len(self._join(pair, others=[_ocr_row("KL1", 116, 100, size=4)])), 2)
        self.assertEqual(len(self._join([_ocr_row("上", 100, 100), _ocr_row("下", 160, 100)])), 2)
        # two words side by side are two labels; joining needs a lone character
        self.assertEqual(len(self._join([_ocr_row("建筑", 100, 100), _ocr_row("结构", 140, 100)])), 2)
        # another size or another line
        self.assertEqual(len(self._join([_ocr_row("姓", 100, 100), _ocr_row("名", 130, 100, size=24)])), 2)
        self.assertEqual(len(self._join([_ocr_row("姓", 100, 100), _ocr_row("名", 130, 140)])), 2)

    def test_characters_stacked_in_a_narrow_column_read_top_down(self):
        rows = self._join([_ocr_row("计", 100, 130), _ocr_row("设", 100, 100)])
        self.assertEqual([r["source_text"] for r in rows], ["设计"])
        self.assertEqual(rows[0]["display_rotation"], 90)
        self.assertTrue(rows[0]["vertical_column"])
        self.assertIsNone(rows[0]["words"])


@unittest.skipUnless(find_cjk_font() and _latin_font(), "no CJK or Latin font on this machine")
class FitTests(_PageCase):
    LONG = {"配电室": "Local de distribution électrique basse tension", "水泵房": "Salle des pompes"}

    def _build(self, page):
        page.insert_font(fontname="zh", fontfile=str(find_cjk_font()))
        for x in (60, 150, 240):
            page.draw_line((x, 80), (x, 200), color=(0, 0, 0), width=0.8)
        for y in (80, 200):
            page.draw_line((60, y), (240, y), color=(0, 0, 0), width=0.8)
        page.insert_text((70, 110), "配电室", fontname="zh", fontsize=12)
        page.insert_text((160, 110), "水泵房", fontname="zh", fontsize=12)

    def _written(self):
        import json

        return {w["source_text"]: w for w in json.loads((self.root / "work" / "writeback.json").read_text("utf-8"))["written"]}

    def test_shrinks_by_cad_tiers_then_wraps(self):
        result, _ = self._run(self._build, self.LONG, "fr", fit=DEFAULT_FIT_SETTINGS)
        self.assertTrue(result.ok, result.error)
        written = self._written()
        pumps = written["水泵房"]
        # 一行放不下：直接缩到初始比例 70%，先只压窄（字高不变）
        self.assertEqual(pumps["fit"], "shrunk")
        self.assertEqual(pumps["scale"], 0.7)
        self.assertEqual(pumps["width_factor"], 0.7)
        self.assertEqual(pumps["fontsize"], pumps["target_fontsize"])
        power = written["配电室"]
        # 缩到最小比例一行仍放不下：往格子里下方的空白处换行，取放得下的最大一档
        self.assertEqual(power["fit"], "wrapped_into_blank")
        self.assertGreater(len(power["lines"]), 1)
        self.assertGreaterEqual(power["scale"], DEFAULT_FIT_SETTINGS.min_scale)

    def test_minimum_scale_is_respected(self):
        # 最小比例设成 100%：放不下的不缩，只换行；换行也放不下的保留原文、列进复核
        result, _ = self._run(self._build, {"配电室": "Local de distribution électrique basse tension "
                                                     "et salle des transformateurs principaux du bâtiment"},
                              "fr", fit=FitSettings(1.0, 1.0), overflow_policy="preserve_original")
        self.assertEqual(result.written, 0)
        self.assertEqual(result.not_written, 1)
        self.assertEqual(result.review_items[0]["reason"], "空间不够，放不下译文")


class ClassifyTests(unittest.TestCase):
    def _row(self, text, origin="native"):
        return {"source_text": text, "origin": origin}

    def test_chinese_rows_are_translated_unless_the_target_is_chinese(self):
        self.assertEqual(ct.classify(self._row("设备基坑"), 0.45, "zh", target_lang="fr"), ("translate", "candidate"))
        self.assertEqual(ct.classify(self._row("设备基坑"), 0.45, "zh", target_lang="zh"), ("keep_source", "already_target"))
        self.assertEqual(ct.classify(self._row("Q235钢板"), 0.45, "zh", target_lang="zh"), ("keep_source", "already_target"))
        self.assertEqual(ct.classify(self._row("PLAN DE MASSE"), 0.45, "fr", target_lang="fr"),
                         ("keep_source", "already_target"))
        self.assertEqual(ct.classify(self._row("Door schedule"), 0.45, "en", target_lang="fr"), ("translate", "candidate"))
        self.assertEqual(ct.classify(self._row("KL1"), 0.45, "zh", target_lang="fr"), ("keep_source", "retained_identifier"))

    def test_two_chinese_labels_one_character_apart_stay_separate(self):
        rows = [self._row("一层平面图（东区）给排水"), self._row("一层平面图（西区）给排水")]
        canon = ct.canonicalize(rows)
        self.assertEqual(len(set(canon.values())), 2)
        # OCR 读出来的近似写法照旧合并
        ocr = [self._row("Réservation pour gaine technique", "ocr"), self._row("Reservation pour gaine techniqu", "ocr")]
        self.assertEqual(len(set(ct.canonicalize(ocr).values())), 1)

    def test_translation_checks_follow_the_target(self):
        self.assertEqual(ct.translation_problem("Plan", "平面图", "zh"), "")
        self.assertEqual(ct.translation_problem("Plan", "Plan", "zh"), "retained_by_model")
        self.assertEqual(ct.translation_problem("Plan", "Floor plan", "zh"), "retained_by_model")
        self.assertEqual(ct.translation_problem("设备基坑", "Fosse d'équipement", "fr"), "")
        self.assertEqual(ct.translation_problem("设备基坑", "Fosse 设备", "fr"), "residual_source")
        self.assertEqual(ct.translation_problem("Plan", "План", "ru"), "")
        self.assertEqual(ct.translation_problem("Plan", "Plan view", "ru"), "retained_by_model")

    def test_missing_chinese_translation_gets_another_try(self):
        calls = []

        def translate(texts, _prompt):
            calls.append(list(texts))
            return {} if len(calls) == 1 else {t: "Fosse" for t in texts}

        res, retried = translate_with_retry(
            ["设备基坑"], "p", translate, [], needs_another_try=ct.needs_another_try, error_reason=ct.request_error_reason
        )
        self.assertEqual(retried, 1)
        self.assertEqual(res, {"设备基坑": "Fosse"})

    def test_the_page_source_language_reaches_the_engine(self):
        seen = []

        def translate(texts, _prompt, source_lang=None):
            seen.append(source_lang)
            return {t: "Fosse d'équipement" for t in texts}

        ct.classify_and_translate([self._row("设备基坑")], translate=translate, source_lang="zh", target_lang="fr")
        self.assertEqual(seen, ["zh"])   # the engine is told "from Chinese", not "from auto"
        rows = [self._row("设备基坑")]
        ct.classify_and_translate(rows, translate=lambda texts, _prompt: {t: "Fosse" for t in texts},
                                  source_lang="zh", target_lang="fr")
        self.assertEqual(rows[0]["translation"], "Fosse")   # hooks without the keyword still work

    def test_dates_count_as_day_month_year_however_written(self):
        def outcome(source, translation):
            rows = [self._row(source)]
            ct.classify_and_translate(rows, translate=lambda texts, _p: {t: translation for t in texts},
                                      source_lang="zh", target_lang="fr")
            return rows[0]["decision"], rows[0]["decision_reason"]

        for translation in ("24 mars 2026", "24/03/2026", "24.03.2026", "March 24, 2026", "2026-03-24"):
            self.assertEqual(outcome("2026年3月24日", translation), ("write", "model_translation"), translation)
        # a wrong day or month is still caught
        self.assertEqual(outcome("2026年3月24日", "25 mars 2026"), ("review", "numeric_mismatch"))
        self.assertEqual(outcome("2026年3月24日", "24 avril 2026"), ("review", "numeric_mismatch"))
        # a word that only looks like a month counts only next to a number
        self.assertEqual(numbers("Le mur mai", dates=True), [])

    def test_normalize_dates_preserves_non_dates_and_normalizes_date_variants(self):
        from core.formats.pdf.pdf_vector.common import normalize_dates

        self.assertEqual(numbers("06 décembre 2026", dates=True), ["6", "12", "2026"])
        self.assertEqual(numbers("December 06, 2026", dates=True), ["12", "6", "2026"])
        self.assertEqual(numbers("Dated 24.03.2026.", dates=True), ["24", "3", "2026"])
        self.assertEqual(numbers("2026 年 12 月 06 日", dates=True), ["2026", "12", "6"])
        self.assertEqual(numbers("Section 3 may apply.", dates=True), ["3"])
        self.assertEqual(numbers("Page 2\nMay be revised.", dates=True), ["2"])
        self.assertEqual(numbers("1. May be omitted.", dates=True), ["1"])
        # 非日期编号的前导零与非日期词组不被改写
        self.assertEqual(normalize_dates("SFID 02"), "SFID 02")
        self.assertEqual(normalize_dates("02 日本"), "02 日本")
        self.assertEqual(normalize_dates("Section 3 may apply."), "Section 3 may apply.")
        self.assertEqual(normalize_dates("2026 年 12 月 06 日"), "2026 年 12 月 6 日")
        # 汉字日期（仅完整 年…月…日 / 年…月 / 月…日 语境）归一为阿拉伯数字日期，非日期语境不变
        self.assertEqual(normalize_dates("二〇二四年三月十四日"), "2024年3月14日")
        self.assertEqual(normalize_dates("二O二四年三月十四日"), "2024年3月14日")
        self.assertEqual(normalize_dates("二零二六年十二月三十一日"), "2026年12月31日")
        self.assertEqual(normalize_dates("二〇二四年八月"), "2024年8月")
        self.assertEqual(normalize_dates("三月十四日"), "3月14日")
        self.assertEqual(normalize_dates("二〇二五年十月一日"), "2025年10月1日")
        self.assertEqual(normalize_dates("八月"), "八月")
        self.assertEqual(normalize_dates("三年五月"), "三年五月")
        self.assertEqual(normalize_dates("二十日"), "二十日")
        self.assertEqual(normalize_dates("二〇二五年"), "二〇二五年")

    def test_chinese_lettering_read_by_the_component_is_judged_by_its_scores(self):
        def decide(text, score=0.98, char=0.98, rotation=0):
            row = _ocr_row(text, 100, 100, score=score)
            row["display_rotation"] = rotation
            for word in row["words"]:
                word["score"] = min(word["score"], char)
            return ct.classify(row, 0.45, "zh", target_lang="fr")

        self.assertEqual(decide("低压配电间"), ("translate", "candidate"))
        # 真实图纸上整行把握不到 0.9 的大多读错了，有一个字不到 0.6 的多是形近字
        self.assertEqual(decide("低压配电间", score=0.85), ("review", "low_ocr_confidence"))
        self.assertEqual(decide("压实度", char=0.5), ("review", "low_ocr_confidence"))
        # 一个像图例符号的字（方框、十字、箭头）当作符号保留；别的单字要读得很准才翻
        self.assertEqual(decide("口"), ("keep_source", "retained_identifier"))
        self.assertEqual(decide("个"), ("keep_source", "retained_identifier"))
        self.assertEqual(decide("井", score=0.93), ("review", "ocr_short_fragment"))
        self.assertEqual(decide("井"), ("translate", "candidate"))
        self.assertEqual(decide("风管≥800", char=0.8), ("review", "ocr_operator_uncertain"))
        self.assertEqual(decide("竖排说明", score=0.7, rotation=90), ("review", "low_ocr_confidence"))
        self.assertEqual(decide("竖排说明", rotation=90), ("translate", "candidate"))

    def test_lettering_read_by_a_language_pack_is_judged_by_its_scores_too(self):
        # 韩文、俄文、阿拉伯文查不了词表：和中日文一样看模型自己的把握（公开样张实测
        # 2026-12：整行 0.9、单字 0.6 时放行的行韩文 106 行错 2 行、俄文 93 行错 7 行）
        def decide(text, lang, score=0.98, char=0.98):
            row = _ocr_row(text, 100, 100, score=score)
            for word in row["words"]:
                word["score"] = min(word["score"], char)
            return ct.classify(row, 0.45, lang, target_lang="zh")

        for text, lang in (("기계실", "ko"), ("ОХРАНА", "ru"), ("المدخل الرئيسي", "ar")):
            with self.subTest(text=text):
                self.assertEqual(decide(text, lang), ("translate", "candidate"))
                self.assertEqual(decide(text, lang, score=0.85), ("review", "low_ocr_confidence"))
                self.assertEqual(decide(text, lang, char=0.5), ("review", "low_ocr_confidence"))

    def test_chinese_words_join_without_spaces(self):
        from core.formats.pdf.pdf_vector.common import join_words

        words = [{"text": "配", "sp": False}, {"text": "电", "sp": False}, {"text": "TN3000", "sp": True}]
        self.assertEqual(join_words(words), "配电 TN3000")
        # Tesseract 的词没有 sp：照旧用空格隔开
        self.assertEqual(join_words([{"text": "Plan"}, {"text": "de"}, {"text": "masse"}]), "Plan de masse")

    def test_target_name_in_the_prompt(self):
        self.assertEqual(ct.target_language_name("zh"), "简体中文")
        self.assertEqual(ct.target_language_name("fr"), "法文")
        self.assertEqual(ct.target_language_name("en"), "英文")


class LanguageAndFontTests(unittest.TestCase):
    def test_source_language_by_script(self):
        self.assertEqual(guess_language(["一层平面图 设备基坑 KL1 C30"]), "zh")
        self.assertEqual(guess_language(["Plan de masse des bâtiments 设备"]), "fr")
        self.assertEqual(guess_language([""], fallback="en"), "en")

    def test_targets_that_need_shaping_are_not_supported(self):
        for code in ("ar", "he", "th", "hi"):
            self.assertFalse(target_supported(code), code)
        for code in ("zh", "en", "fr", "ru", "ja", "ko", "vi", "el"):
            self.assertTrue(target_supported(code), code)
        self.assertTrue(needs_shaping("مخطط"))
        self.assertFalse(needs_shaping("Plan du rez-de-chaussée"))

    def test_font_style_names(self):
        self.assertTrue(looks_serif("ABCDEF+TimesNewRomanPSMT"))
        self.assertTrue(looks_serif("SimSun"))
        self.assertFalse(looks_serif("ArialMT"))
        self.assertFalse(looks_serif("romans"))       # AutoCAD's single-stroke Roman Simplex is a sans
        # subset fonts named only 「CIDFont+F1」 go by the font's serif flag; a known name wins
        self.assertTrue(looks_serif("CIDFont+F1", 4))
        self.assertFalse(looks_serif("CIDFont+F1", 0))
        self.assertFalse(looks_serif("ArialMT", 4))
        self.assertTrue(looks_bold("Arial-BoldMT"))
        self.assertTrue(looks_bold("SimHei", 16))
        self.assertFalse(looks_bold("SimHei"))

    @unittest.skipUnless(_latin_font(), "no Latin font on this machine")
    def test_a_font_with_every_glyph_is_picked(self):
        fonts = FontSet("fr")
        choice = fonts.pick("Œuvre côté façade")
        self.assertIsNotNone(choice)
        font = fitz.Font(fontfile=str(choice.path))
        self.assertTrue(all(font.has_glyph(ord(c)) for c in "Œôç"))
        self.assertIsNone(FontSet("fr", forced=choice.path).pick("\U0001d400\U0001d401"))  # math letters: nothing fits

    def test_decimal_comma_is_the_same_number(self):
        self.assertEqual(numbers("épaisseur 0,5 m"), numbers("厚 0.5 m"))


class SettingsTests(unittest.TestCase):
    def test_defaults_follow_cad_per_target(self):
        pdf = PdfSettings()
        self.assertEqual(pdf.inplace_font, "sans")
        self.assertEqual(pdf.inplace_overflow_policy, "write_translation")
        self.assertEqual(pdf.inplace_fit("zh"), DEFAULT_FIT_SETTINGS_ZH)
        self.assertEqual(pdf.inplace_fit("fr"), DEFAULT_FIT_SETTINGS)

    def test_out_of_range_values_are_clamped_and_unknown_font_reset(self):
        pdf = PdfSettings.model_validate({"inplace_font": "comic", "inplace_fit_default_scale": 3,
                                          "inplace_fit_min_scale": 0.05, "inplace_fit_min_scale_zh": 0.9,
                                          "inplace_fit_default_scale_zh": 0.6})
        self.assertEqual(pdf.inplace_font, "sans")
        self.assertEqual((pdf.inplace_fit_default_scale, pdf.inplace_fit_min_scale), (1.0, 0.3))
        self.assertEqual((pdf.inplace_fit_default_scale_zh, pdf.inplace_fit_min_scale_zh), (0.6, 0.6))

    def test_old_settings_files_get_the_defaults(self):
        pdf = PdfSettings.model_validate({"target_lang": "fr", "translation_route": "auto"})
        self.assertEqual(pdf.inplace_fit(), DEFAULT_FIT_SETTINGS)

    def test_overflow_policy_accepts_preserve_original(self):
        pdf = PdfSettings.model_validate({"inplace_overflow_policy": "preserve_original"})
        self.assertEqual(pdf.inplace_overflow_policy, "preserve_original")
