"""截图改走「文字识别 + 原位替换」（core/formats/pdf/pdf_screenshot.py），图像模型保底。

图都是在这里用 PIL 画的合成截图，识别用假的识别函数（按画字的位置给出各行），
不需要真的文字识别组件，也不用任何真实文件。"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw, ImageFont

from core.formats.pdf.pdf_screenshot import (
    PdfScreenshotPagesMixin,
    looks_like_screenshot,
    render_pdf_png,
    too_many_problems,
    wrap_image_as_pdf,
)
from core.formats.pdf.pdf_vector.common import fitz
from core.formats.pdf.pdf_vector.fonts import find_cjk_font
from core.formats.pdf.pdf_vector.writeback import line_ground, mend_line, sample_color, text_colour


GROUND = (255, 255, 255)
HIGHLIGHT = (199, 199, 199)
BAND = (40, 290, 900, 350)          # a gray bar just around one line, white above and below
PARA_BAND = (40, 390, 900, 500)     # a gray block around a two-line paragraph
PHOTO_BOX = (40, 560, 700, 860)
# (text, x, y, colour); fontsize 34
LINES = (
    ("Les semelles sont coulées", 60, 80, (17, 27, 33)),
    ("Plan de coffrage niveau 2", 60, 300, (60, 60, 60)),     # on the gray bar
    ("Il faut bien vérifier le ferraillage", 60, 402, (17, 27, 33)),  # paragraph on the gray block
    ("avant demain matin.", 60, 448, (17, 27, 33)),
    ("Photo du chantier", 80, 790, (255, 255, 255)),          # on the photo
)
SQUIGGLED = {"Il faut bien vérifier le ferraillage", "avant demain matin.", "Les semelles sont coulées"}
ZH = {"Les semelles sont coulées": "基础底板（已浇筑）", "Plan de coffrage niveau 2": "2层模板图",
      "Il faut bien vérifier le ferraillage avant demain matin.": "明天上午之前要检查钢筋。",
      "Il faut bien vérifier le ferraillage": "要检查钢筋", "avant demain matin.": "明天上午之前。",
      "Photo du chantier": "工地照片"}


def _squiggle(d, x0, x1, y):
    """A spell checker's red wavy underline."""
    pts = [(x, y + (2 if (x // 3) % 2 else -1)) for x in range(x0, x1, 3)]
    d.line(pts, fill=(230, 30, 30), width=2)


def _font(size=34):
    """Pillow 自带的字体，各系统一样宽。以前用 Linux 的 DejaVu，macOS 上没有就换成这款，
    原文变窄，段落框跟着变窄，译文折成两行，同一个测试只在 Mac 上失败。"""
    return ImageFont.load_default(size)


def _screenshot(path: Path) -> dict[str, tuple[int, int, int, int]]:
    """Chat-like screenshot: plain ground, a gray highlight band, a noisy photo with a caption.
    Returns each line's ink box (source px)."""
    im = Image.new("RGB", (1000, 900), GROUND)
    d = ImageDraw.Draw(im)
    d.rectangle(BAND, fill=HIGHLIGHT)
    d.rectangle(PARA_BAND, fill=HIGHLIGHT)
    photo = Image.effect_noise((PHOTO_BOX[2] - PHOTO_BOX[0], PHOTO_BOX[3] - PHOTO_BOX[1]), 70).convert("RGB")
    im.paste(photo, PHOTO_BOX[:2])
    boxes = {}
    for text, x, y, colour in LINES:
        d.text((x, y), text, font=_font(), fill=colour)
        boxes[text] = d.textbbox((x, y), text, font=_font())
        if text in SQUIGGLED:
            _squiggle(d, boxes[text][0], boxes[text][2], boxes[text][3] + 4)
    im.save(path)
    return boxes


def _reader(boxes, source_width):
    """Fake PP-OCR: the drawn lines, in the reader raster's pixels."""
    def read(gray, progress=None, **_kw):
        if progress:
            progress(1, 1)
        k = gray.size[0] / source_width
        return [{"origin": "ocr", "source_text": text, "display_box": [v * k for v in box], "display_rotation": 0,
                 "words": None, "ocr_score": 0.98, "source_passes": ["ppocr_h"], "clipped": False, "engine": "ppocr"}
                for text, box in boxes.items()]
    return read


def _px(image):
    return list(image.get_flattened_data() if hasattr(image, "get_flattened_data") else image.getdata())


def _translate(texts, _prompt, **_kw):
    return {t: ZH.get(t, t) for t in texts}


class LooksLikeScreenshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_screenshot_png_and_jpeg(self):
        _screenshot(self.dir / "s.png")
        self.assertTrue(looks_like_screenshot(self.dir / "s.png"))
        Image.open(self.dir / "s.png").save(self.dir / "s.jpg", quality=70)
        self.assertTrue(looks_like_screenshot(self.dir / "s.jpg"))

    def test_photo_and_noisy_scan_are_not(self):
        Image.effect_noise((1200, 900), 60).convert("RGB").save(self.dir / "photo.jpg")
        self.assertFalse(looks_like_screenshot(self.dir / "photo.jpg"))
        # 白纸黑字的扫描件：纸面有噪点（标准差约 3 级）
        page = Image.new("L", (1240, 1754), 240)
        ImageDraw.Draw(page).text((100, 200), "Rapport de chantier", font=_font(40), fill=30)
        noisy = Image.blend(page, Image.effect_noise(page.size, 30).point(lambda v: v), 0.1)
        noisy.convert("RGB").save(self.dir / "scan.jpg", quality=85)
        self.assertFalse(looks_like_screenshot(self.dir / "scan.jpg"))

    def test_camera_exif_is_not(self):
        _screenshot(self.dir / "s.png")
        exif = Image.Exif()
        exif[0x010F] = "Canon"
        Image.open(self.dir / "s.png").save(self.dir / "cam.jpg", quality=95, exif=exif)
        self.assertFalse(looks_like_screenshot(self.dir / "cam.jpg"))

    def test_unreadable_is_not(self):
        (self.dir / "bad.png").write_bytes(b"not an image")
        self.assertFalse(looks_like_screenshot(self.dir / "bad.png"))


class GroundColourTests(unittest.TestCase):
    def test_ground_is_taken_inside_the_line(self):
        # 灰条只比字高一点、上下都是白底：底色按行框里面算，是灰色不是白色
        im = Image.new("RGB", (200, 100), GROUND)
        ImageDraw.Draw(im).rectangle((0, 28, 200, 68), fill=HIGHLIGHT)
        ImageDraw.Draw(im).text((20, 30), "Plan", font=_font(30), fill=(60, 60, 60))
        box = ImageDraw.Draw(im).textbbox((20, 30), "Plan", font=_font(30))
        colour, share = line_ground(im, box)
        self.assertEqual(colour, HIGHLIGHT)
        self.assertGreater(share, 0.4)
        noisy = Image.effect_noise((200, 100), 70).convert("RGB")
        self.assertLess(line_ground(noisy, (15, 25, 120, 75))[1], 0.4)

    def test_mending_takes_out_letters_only(self):
        im = Image.new("RGB", (200, 100), GROUND)
        ImageDraw.Draw(im).rectangle((0, 28, 200, 68), fill=HIGHLIGHT)
        ImageDraw.Draw(im).text((20, 30), "Plan", font=_font(30), fill=(60, 60, 60))
        _squiggle(ImageDraw.Draw(im), 20, 110, 64)
        area = (10, 18, 120, 78)   # reaches past the bar into the white above and below
        mended = mend_line(im, area, HIGHLIGHT, 36)
        px = _px(mended)
        w = mended.width
        for i, p in enumerate(px):
            y = i // w + area[1]
            expected = HIGHLIGHT if 28 <= y <= 68 else GROUND
            # 字、抗锯齿浅边、红色波浪线都清干净；灰条外的白底不动
            self.assertLessEqual(sum(abs(a - b) for a, b in zip(p, expected)), 20, (i % w, y, p))

    def test_text_colour_measured_against_the_ground(self):
        # 灰色底上的深灰字；行框伸到灰条外的白底里，白色不能当成字的颜色（Mac 实测写成了白字）
        im = Image.new("RGB", (300, 60), GROUND)
        ImageDraw.Draw(im).rectangle((0, 0, 200, 60), fill=HIGHLIGHT)
        ImageDraw.Draw(im).text((10, 10), "Plan de", font=_font(34), fill=(60, 60, 60))
        colour = text_colour(im, [(5, 5, 290, 55)], HIGHLIGHT)
        self.assertLess(max(colour), 0.35)
        # 深色屏幕上的白字：以前写回成黑字
        dark = Image.new("RGB", (200, 60), (18, 18, 18))
        ImageDraw.Draw(dark).text((10, 10), "Plan de", font=_font(34), fill=(240, 240, 240))
        self.assertGreater(min(text_colour(dark, [(5, 5, 190, 55)], (18, 18, 18))), 0.8)
        self.assertEqual(sample_color(dark, (5, 5, 190, 55)), (0.0, 0.0, 0.0))  # without the ground: black
        # 字和底色几乎一样（对比度不到 3:1）：浅底用黑字
        faint = Image.new("RGB", (200, 60), HIGHLIGHT)
        ImageDraw.Draw(faint).text((10, 10), "Plan de", font=_font(34), fill=(170, 170, 170))
        self.assertEqual(text_colour(faint, [(5, 5, 190, 55)], HIGHLIGHT), (0.0, 0.0, 0.0))


@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class ScreenshotInplaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.png = self.dir / "chat.png"
        self.boxes = _screenshot(self.png)

    def _run(self):
        from core.formats.pdf.pdf_vector import translate_page_inplace

        pdf = self.dir / "chat.pdf"
        size = wrap_image_as_pdf(self.png, pdf)
        result = translate_page_inplace(pdf, 0, self.dir / "work", translate=_translate,
                                        ocr_reader=_reader(self.boxes, size[0]), source_lang="fr",
                                        target_lang="zh", paint_raster=True)
        out = self.dir / "out.png"
        out_size = render_pdf_png(result.output_pdf, out, size)
        return result, size, out, out_size

    def test_lines_on_plain_ground_are_covered_and_written(self):
        result, size, out, out_size = self._run()
        self.assertTrue(result.ok, result.error)
        self.assertEqual(out_size, (size[0] * 2, size[1] * 2))
        # 白底、灰条、灰色段落里的都写进去了，压在照片上的那行也译了（不再漏翻）
        self.assertEqual(result.written, 4, result.review_items)
        self.assertEqual(result.review_items, [])
        with fitz.open(result.output_pdf) as doc:
            text = doc[0].get_text()
        self.assertIn("基础底板（已浇筑）", text)  # 中文标点保持全角，不变成半角
        self.assertIn("2层模板图", text)
        self.assertIn("明天上午之前要检查钢筋", text)
        self.assertIn("工地照片", text)
        self.assertNotIn("Photo", text)
        self.assertEqual(Image.open(out).size, out_size)
        with fitz.open(result.output_pdf) as doc:  # one pixel per source pixel
            pix = doc[0].get_pixmap(matrix=fitz.Matrix(200 / 72, 200 / 72), alpha=False)
            rendered = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        self.assertEqual(rendered.size, size)
        source = Image.open(self.png).convert("RGB")
        # 原文所在的地方：一半以上的像素成了底色（剩下的是译文）
        for text, ground in (("Les semelles sont coulées", GROUND), ("Plan de coffrage niveau 2", HIGHLIGHT),
                             ("avant demain matin.", HIGHLIGHT)):
            box = self.boxes[text]
            crop = list(_px(rendered.crop(box)))
            plain = sum(1 for p in crop if sum(abs(a - b) for a, b in zip(p, ground)) <= 30)
            self.assertGreater(plain / len(crop), 0.6, text)
        # 灰条、灰色段落的形状不变：里面没有涂白的地方，上下的白底没有涂灰
        for band in (BAND, PARA_BAND):
            inside = _px(rendered.crop((band[0] + 1, band[1] + 1, band[2], band[3])))
            self.assertFalse([p for p in inside if min(p) > 235], band)
            for y in (band[1] - 3, band[3] + 3):
                edge = _px(rendered.crop((band[0], y, band[2], y + 1)))
                self.assertTrue(all(min(p) > 245 for p in edge), (band, y))
            self.assertEqual(_px(rendered.crop((band[0], band[1] + 1, band[0] + 15, band[3]))),
                             _px(source.crop((band[0], band[1] + 1, band[0] + 15, band[3]))))
        # 段落第二行那里没写译文：原字连淡淡的残影都没有（与灰底差超过 20 的像素为 0）
        b = self.boxes["avant demain matin."]
        ghost = [p for p in _px(rendered.crop((b[0] - 5, b[1] - 5, b[2] + 5, b[3] + 12)))
                 if sum(abs(x - y) for x, y in zip(p, HIGHLIGHT)) > 20]
        self.assertEqual(ghost, [])
        # 红色拼写波浪线都清掉了（Mac 实测每行都留着）
        self.assertEqual([p for p in _px(rendered.crop((0, 0, size[0], PHOTO_BOX[1])))
                          if p[0] > 180 and p[1] < 110 and p[2] < 110], [])
        # 照片只动了说明文字那一条：上面的部分一点没动
        ph = (PHOTO_BOX[0], PHOTO_BOX[1], PHOTO_BOX[2], self.boxes["Photo du chantier"][1] - 20)
        self.assertEqual(_px(rendered.crop(ph)), _px(source.crop(ph)))

    def test_report_carries_the_paint_flag(self):
        import json

        result, *_ = self._run()
        rep = json.loads((self.dir / "work" / "writeback.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["paint_raster"])
        # 灰底上的译文是深色字，不是和灰底差不多的灰色
        for item in rep["written"]:
            if item["source_text"] == "Photo du chantier":
                self.assertGreater(min(item["color"]), 0.8)  # white caption stays white
            else:
                self.assertLess(max(item["color"]), 0.4, item["source_text"])
        qa = json.loads((self.dir / "work" / "qa.json").read_text(encoding="utf-8"))
        self.assertEqual(qa["status"], "pass")


class _Runner(PdfScreenshotPagesMixin):
    def __init__(self, *, route="auto", hooks="default", rerun=None):
        self._settings = SimpleNamespace(pdf=SimpleNamespace(translation_route=route, target_lang="zh"))
        self._inplace_hooks = (SimpleNamespace(translate=_translate, ocr_reader=object(), tesseract=None)
                               if hooks == "default" else hooks)
        self._rerun_page_key = rerun
        self._screenshot_tried: set[str] = set()
        self._stop_event = threading.Event()
        self.logs: list[tuple[str, str]] = []
        self.generated: list = []

    def _log(self, level, message, **_kw):
        self.logs.append((level, message))

    def _pdf_component_ready(self):
        return True

    def _generate_page_with_retries(self, page, *args, **kwargs):
        self.generated.append((args, kwargs))
        page.status = "success"
        page.translated_image_path = "model.png"
        return page


class RouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.png = self.dir / "chat.png"
        _screenshot(self.png)
        self.photo = self.dir / "photo.jpg"
        Image.effect_noise((600, 400), 60).convert("RGB").save(self.photo)

    def _prepared(self, path):
        return SimpleNamespace(item=SimpleNamespace(path=path), record=SimpleNamespace(source_type="image", name=path.name))

    def _page(self, path):
        return SimpleNamespace(source_image_path=str(path), status="rendered", route_note="", translated_image_path="")

    def test_wanted_only_for_screenshots_in_auto_route_once(self):
        runner = _Runner()
        self.assertTrue(runner._screenshot_inplace_wanted(self._prepared(self.png), self._page(self.png)))
        # 一次任务只试一次
        self.assertFalse(runner._screenshot_inplace_wanted(self._prepared(self.png), self._page(self.png)))
        self.assertFalse(_Runner()._screenshot_inplace_wanted(self._prepared(self.photo), self._page(self.photo)))
        self.assertFalse(_Runner(route="image")._screenshot_inplace_wanted(self._prepared(self.png), self._page(self.png)))
        self.assertFalse(_Runner(hooks=None)._screenshot_inplace_wanted(self._prepared(self.png), self._page(self.png)))
        no_ocr = SimpleNamespace(translate=_translate, ocr_reader=None, tesseract=None)
        self.assertFalse(_Runner(hooks=no_ocr)._screenshot_inplace_wanted(self._prepared(self.png), self._page(self.png)))
        # 单页「重新生成」直接用图像模型
        rerun = _Runner(rerun=("chat.png", 1))
        self.assertFalse(rerun._screenshot_inplace_wanted(self._prepared(self.png), self._page(self.png)))
        # 有用户的改正：只有图像模型会照着写
        corrected = _Runner()
        corrected._corrections_in_use = {(str(self.png), 1): [{"value": "13"}]}
        prepared, page = self._prepared(self.png), self._page(self.png)
        prepared.record.source_path, page.page_number = str(self.png), 1
        self.assertFalse(corrected._screenshot_inplace_wanted(prepared, page))
        pdf = SimpleNamespace(item=SimpleNamespace(path=self.png), record=SimpleNamespace(source_type="pdf", name="a"))
        self.assertFalse(_Runner()._screenshot_inplace_wanted(pdf, self._page(self.png)))

    def test_failure_falls_back_to_the_image_model(self):
        runner = _Runner()
        page = self._page(self.png)
        with mock.patch.object(_Runner, "_translate_screenshot", return_value="截图原位替换自检没有通过"):
            out = runner._screenshot_or_generate(page, 1, self.dir, "rev", screenshot_name="chat.png",
                                                 source_type="image")
        self.assertEqual(out.translated_image_path, "model.png")
        self.assertEqual(runner.generated, [((1, self.dir, "rev"), {"source_type": "image"})])
        self.assertIn("改用图像翻译模型", page.route_note)

    def test_error_falls_back_too(self):
        runner = _Runner()
        page = self._page(self.png)
        with mock.patch.object(_Runner, "_translate_screenshot", side_effect=RuntimeError("boom")):
            runner._screenshot_or_generate(page, 1, self.dir, screenshot_name="chat.png")
        self.assertEqual(len(runner.generated), 1)

    def test_success_does_not_call_the_image_model(self):
        runner = _Runner()
        page = self._page(self.png)

        def done(self_, page_, _dir, _name):
            page_.status = "success"
            return ""

        with mock.patch.object(_Runner, "_translate_screenshot", done):
            runner._screenshot_or_generate(page, 1, self.dir, screenshot_name="chat.png")
        self.assertEqual(runner.generated, [])

    def test_too_many_problems(self):
        self.assertTrue(too_many_problems(SimpleNamespace(written=0, review=0, untranslated=0, not_written=0)))
        self.assertTrue(too_many_problems(SimpleNamespace(written=4, review=2, untranslated=1, not_written=0)))
        self.assertFalse(too_many_problems(SimpleNamespace(written=4, review=1, untranslated=1, not_written=0)))


@unittest.skipUnless(find_cjk_font(), "no CJK font on this machine")
class ScreenshotTaskTests(unittest.TestCase):
    """整个 PDF/图片任务里走一遍：截图不送图像模型，照片照旧送。"""

    def _run(self, image: Path, hooks):
        from core.api_scheduler import WeightedApiScheduler
        from core.model_roles import ROLE_IMAGE, SOURCE_INDEPENDENT, resolve_effective_model_config
        from core.formats.pdf.pdf_image_translation import (
            PdfFileItem,
            PdfImageTranslationRunner,
            max_page_generation_attempts,
        )
        from settings import AppSettings, PdfSettings
        from tests.test_pdf_image_translation import _png_bytes, _RecordingImageClient

        root = image.parent
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": "auto"})
        settings.image_model_role.source_role = SOURCE_INDEPENDENT
        settings.image_model_role.cloud_provider = "custom_openai"
        settings.image_model_role.cloud_model = "image-model"
        settings.image_model_role.cloud_base_url = "https://images.example/v1"
        with Image.open(image) as im:
            size = im.size
        client = _RecordingImageClient(_png_bytes(*size))
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=image, name=image.name, size_kb=1.0, page_count=1, source_type="image")],
            settings, source_root=root, image_client=client, task_logger_enabled=False, inplace_hooks=hooks,
        )
        with mock.patch("core.model_roles.get_key", return_value="secret"):
            prepared = runner._prepare_pdf_files(output_dir=root / "out", app_managed=True)[0]
            runner._total_page_count = 1
            runner._process_prepared_pages(
                [prepared], max_attempts=max_page_generation_attempts(0), scheduler=WeightedApiScheduler(1),
                review_scheduler=WeightedApiScheduler(1),
                model_config=resolve_effective_model_config(settings, ROLE_IMAGE),
                review_model_config=None, concurrency=1, total_pages=1,
            )
            runner._finalize_file_record(prepared, should_assemble=True)
        return runner, prepared.record, client

    def _hooks(self, boxes, width, translate=_translate):
        from core.formats.pdf.pdf_vector import InplaceHooks

        return InplaceHooks(translate=translate, profile=None, tesseract=None, tesseract_languages=None,
                            ocr_reader=_reader(boxes, width), source_lang="fr", ocr_wanted=True)

    def test_screenshot_is_translated_in_place_without_the_image_model(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        png = Path(tmp.name) / "chat.png"
        boxes = _screenshot(png)
        runner, record, client = self._run(png, self._hooks(boxes, 1000))
        self.assertEqual(client.calls, [])
        self.assertEqual(record.status, "completed", record.error)
        page = record.pages[0]
        self.assertEqual(page.status, "success")
        self.assertIn("截图：文字识别后原位替换 4 处", page.route_note)
        with Image.open(record.translated_image_path) as out:
            self.assertEqual(out.size, (2000, 1800))
        # 文件结果不说「改用图像翻译」：截图是按首选方式译好的
        from core.formats.pdf.pdf_task_report import _file_record_to_result

        self.assertNotIn("改用图像翻译", str(_file_record_to_result(record)))

    def test_failed_screenshot_goes_to_the_image_model(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        png = Path(tmp.name) / "chat.png"
        boxes = _screenshot(png)
        # 文本翻译一个字都没译出来：交给图像模型；假 OCR 桩对原图返回法文、对图像模型返回的译图（纯白测试图）返回已译中文
        src_reader = _reader(boxes, 1000)
        dst_reader = _reader({ZH.get(t, t): box for t, box in boxes.items()}, 1000)

        def _split_reader(gray, progress=None, **kw):
            return dst_reader(gray, progress, **kw) if gray.getextrema() == (255, 255) else src_reader(gray, progress, **kw)

        hooks = self._hooks(boxes, 1000, translate=lambda texts, _p, **_k: {})
        hooks.ocr_reader = _split_reader
        runner, record, client = self._run(png, hooks)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(record.pages[0].status, "success")
        self.assertIn("改用图像翻译模型", record.pages[0].route_note)
        from core.formats.pdf.pdf_task_report import _file_record_to_result

        self.assertIn("1 页改用图像翻译", str(_file_record_to_result(record)))

    def test_photo_goes_to_the_image_model(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        photo = Path(tmp.name) / "photo.png"
        Image.effect_noise((600, 400), 60).convert("RGB").save(photo)
        runner, record, client = self._run(photo, self._hooks({}, 600))
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(record.pages[0].route_note, "")


if __name__ == "__main__":
    unittest.main()
