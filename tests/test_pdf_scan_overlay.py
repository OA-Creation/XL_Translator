"""扫描页没有图像模型时识别后原位覆盖（开关 pdf_scan_overlay_fallback）。

页面是这里用 PIL 画的合成扫描件：黄灰纸面带噪点、轻微模糊、存成 JPEG，上面有标题、一段正文、
压着红色印章的一行、照片上的说明、被蓝色手写划过的一行。识别用假的识别函数（按画字的位置给出各行），
不需要真的文字识别组件，也不用任何真实文件。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from core.internal_switches import PDF_SCAN_OVERLAY_FALLBACK, env_name
from core.formats.pdf.pdf_routes import (
    KIND_SCAN,
    KIND_TEXT,
    ROUTE_IMAGE,
    ROUTE_INPLACE,
    ROUTE_SKIP,
    PageKind,
    fallback_route,
    scan_overlay_page,
)
from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf
from core.formats.pdf.pdf_vector import find_cjk_font
from core.formats.pdf.pdf_vector.common import fitz
from core.formats.pdf.pdf_vector.writeback import busy_ground


def _px(image: Image.Image) -> list:
    get = getattr(image, "get_flattened_data", None) or image.getdata
    return list(get())


PAPER = (236, 231, 214)
INK = (38, 36, 40)
STAMP = (196, 40, 46)
PEN = (36, 62, 168)

TITLE = "Rapport de chantier"
PARAGRAPH = ("Les semelles sont coulées depuis lundi", "et le ferraillage est vérifié par le", "bureau de contrôle.")
STAMPED = "Visa du contrôle technique"
CAPTION = "Photo du chantier"
SCRIBBLED = "Réserve levée le jeudi"
ZH = {TITLE: "工地报告", STAMPED: "技术检查签证", CAPTION: "工地照片", SCRIBBLED: "保留意见已于周四解除",
      " ".join(PARAGRAPH): "基础底板自周一起已浇筑，钢筋已由检查单位核验。"}
for _line in PARAGRAPH:
    ZH[_line] = "（一行）"
EN = {TITLE: "Site report", STAMPED: "Technical inspection visa", CAPTION: "Site photo",
      SCRIBBLED: "Reservation lifted on Thursday",
      " ".join(PARAGRAPH): "The footings have been poured since Monday and the rebar is checked by the inspector."}
for _line in PARAGRAPH:
    EN[_line] = "(one line)"


def _font(size: int):
    return ImageFont.load_default(size)


def _noise(size: tuple[int, int], sigma: float) -> Image.Image:
    return Image.merge("RGB", [Image.effect_noise(size, sigma) for _ in range(3)])


def draw_scan(path: Path, *, width: int = 1100, height: int = 820, size: int = 30,
              rotate: float = 0.0) -> dict[str, tuple[int, int, int, int]]:
    """合成扫描页存成 JPEG；返回各行字的墨迹框（像素，旋转前）。``rotate`` 时框只是大致位置。"""
    im = Image.new("RGB", (width, height), PAPER)
    d = ImageDraw.Draw(im)
    font = _font(size)
    boxes: dict[str, tuple[int, int, int, int]] = {}

    def text(s: str, x: int, y: int, fill=INK, key: str | None = None) -> None:
        d.text((x, y), s, font=font, fill=fill)
        boxes[key or s] = d.textbbox((x, y), s, font=font)

    text(TITLE, 60, 50)
    for i, line in enumerate(PARAGRAPH):
        text(line, 60, 140 + i * round(size * 1.45), key=line)
    # 照片：天空渐变，几栋颜色不一的「楼」和一片「地面」，加噪点；上面一行白字说明
    photo_box = (560, 380, width - 60, height - 60)
    pw, ph = photo_box[2] - photo_box[0], photo_box[3] - photo_box[1]
    grad = Image.linear_gradient("L").resize((pw, ph)).convert("RGB")
    photo = ImageChops.multiply(grad, Image.new("RGB", (pw, ph), (150, 190, 235)))
    pd = ImageDraw.Draw(photo)
    for i, colour in enumerate(((150, 120, 90), (200, 190, 170), (110, 110, 120), (170, 80, 60))):
        x = 20 + i * pw // 4
        pd.rectangle((x, ph // 3 - 25 * i % 70, x + pw // 5, ph), fill=colour)
    pd.rectangle((0, ph * 3 // 4, pw, ph), fill=(120, 105, 80))
    photo = ImageChops.add(photo, _noise((pw, ph), 22), offset=-128).filter(ImageFilter.GaussianBlur(1.2))
    im.paste(photo, photo_box[:2])
    text(CAPTION, photo_box[0] + 30, photo_box[1] + ph // 2, fill=(250, 250, 250))
    # 压着红色印章的一行
    text(STAMPED, 60, 420)
    sx, sy = boxes[STAMPED][2] - 40, boxes[STAMPED][1] + 20
    d.ellipse((sx - 90, sy - 90, sx + 90, sy + 90), outline=STAMP, width=7)
    d.text((sx - 62, sy - 12), "APPROUVÉ", font=_font(24), fill=STAMP)
    # 被蓝色手写划过的一行
    text(SCRIBBLED, 60, 620)
    b = boxes[SCRIBBLED]
    d.line([(x, b[1] + (b[3] - b[1]) * (0.5 + 0.45 * ((x // 9) % 2 * 2 - 1)))
            for x in range(b[0] - 10, b[2] - 60, 9)], fill=PEN, width=4)
    if rotate:
        im = im.rotate(rotate, resample=Image.Resampling.BICUBIC, fillcolor=PAPER)
    im = ImageChops.add(im.filter(ImageFilter.GaussianBlur(0.8)), _noise(im.size, 4.0), offset=-128)
    im.save(path, quality=85)
    return boxes


def _reader(boxes: dict[str, tuple[int, int, int, int]], width: int):
    """假的 PP-OCR：画上去的各行，按识别图的像素给出。"""
    def read(gray, progress=None, **_kw):
        if progress:
            progress(1, 1)
        k = gray.size[0] / width
        return [{"origin": "ocr", "source_text": t, "display_box": [v * k for v in box], "display_rotation": 0,
                 "words": None, "ocr_score": 0.97, "source_passes": ["ppocr_h"], "clipped": False,
                 "engine": "ppocr"} for t, box in boxes.items()]
    read.packs = ()
    return read


def _translate(texts, _prompt, **_kw):
    return {t: ZH.get(t, t) for t in texts}


def _translate_en(texts, _prompt, **_kw):
    return {t: EN.get(t, t) for t in texts}


class ScanOverlayRouteTests(unittest.TestCase):
    def test_fallback_goes_inplace_only_for_overlay_scans(self):
        self.assertEqual(fallback_route(oversized=False, image_available=True, scan_overlay=True), ROUTE_IMAGE)
        self.assertEqual(fallback_route(oversized=False, image_available=False, scan_overlay=True), ROUTE_INPLACE)
        # 大幅面页也行：写的是矢量字，不会画糊
        self.assertEqual(fallback_route(oversized=True, image_available=False, scan_overlay=True), ROUTE_INPLACE)
        self.assertEqual(fallback_route(oversized=False, image_available=False), ROUTE_SKIP)

    def test_switch_and_page_kind(self):
        scan = PageKind(1, KIND_SCAN, False)
        garbled = PageKind(2, KIND_SCAN, False, garbled_text_layer=True)
        text = PageKind(3, KIND_TEXT, False)
        with mock.patch.dict(os.environ, {env_name(PDF_SCAN_OVERLAY_FALLBACK): "0"}):
            self.assertFalse(scan_overlay_page(scan))  # 默认关
        with mock.patch.dict(os.environ, {env_name(PDF_SCAN_OVERLAY_FALLBACK): "1"}):
            self.assertTrue(scan_overlay_page(scan))
            self.assertFalse(scan_overlay_page(garbled))
            self.assertFalse(scan_overlay_page(text))
            self.assertFalse(scan_overlay_page(None))

    def _runner(self, *, image_missing: str, ocr_reader=object(), component: bool = True):
        from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner

        runner = PdfImageTranslationRunner.__new__(PdfImageTranslationRunner)
        runner._settings = SimpleNamespace(pdf=SimpleNamespace(translation_route="auto", target_lang="zh",
                                                               skip_oversized_pages=True))
        runner._image_model_missing = image_missing
        runner._image_model_rejected = False
        runner._inplace_hooks = SimpleNamespace(translate=_translate, ocr_reader=ocr_reader, tesseract=None)
        runner._pdf_component_ok = component
        runner._document_kinds = {"a.pdf": SimpleNamespace(pages=[PageKind(1, KIND_SCAN, False)])}
        runner._log = lambda *_a, **_k: None
        return runner

    def _decide(self, runner, width=595, height=842):
        return runner._decide_page_route(None, page_index=0, width_pt=width, height_pt=height,
                                         source_path="a.pdf", source_pdf="a.pdf")

    def test_a_corrected_text_page_goes_to_the_image_model_when_word_fails(self):
        def decide(missing="", corrections=None, size=(595, 842)):
            runner = self._runner(image_missing=missing)
            runner._document_kinds = {"a.pdf": SimpleNamespace(pages=[PageKind(1, KIND_TEXT, False)])}
            runner._word_pages = {("a.pdf", 1): {"status": "failed", "message": "转不成"}}
            runner._word_inplace_pages = {}
            runner._corrections_in_use = corrections or {}
            with mock.patch.object(runner, "_babeldoc_miss_reason", return_value=""), \
                    mock.patch.object(runner, "_babeldoc_done_entry", return_value=None):
                return self._decide(runner, *size)[0]

        corrections = {("a.pdf", 1): [{"value": "13"}]}
        self.assertEqual(decide(), ROUTE_INPLACE)
        self.assertEqual(decide(corrections=corrections), ROUTE_IMAGE)  # the only one that prints corrections
        self.assertEqual(decide("没有设置图像翻译模型", corrections), ROUTE_INPLACE)
        self.assertEqual(decide(corrections=corrections, size=(842, 1191)), ROUTE_INPLACE)  # A3: never drawn by it

    def test_runner_routes_scan_page_without_image_model(self):
        with mock.patch.dict(os.environ, {env_name(PDF_SCAN_OVERLAY_FALLBACK): "1"}):
            route, reason = self._decide(self._runner(image_missing="没有设置图像翻译模型"))
            self.assertEqual(route, ROUTE_INPLACE)
            self.assertIn("没有设置图像翻译模型", reason)
            # 有图像模型时照旧整页图像翻译
            self.assertEqual(self._decide(self._runner(image_missing=""))[0], ROUTE_IMAGE)
            # 缺文字识别组件、缺 PDF 处理组件：照旧保留原样，原因写清楚
            route, reason = self._decide(self._runner(image_missing="没有设置图像翻译模型", ocr_reader=None))
            self.assertEqual(route, ROUTE_SKIP)
            self.assertIn("未安装「文字识别组件」", reason)
            route, reason = self._decide(self._runner(image_missing="没有设置图像翻译模型", component=False))
            self.assertEqual(route, ROUTE_SKIP)
            self.assertIn("未安装「PDF 处理组件」", reason)
        with mock.patch.dict(os.environ, {env_name(PDF_SCAN_OVERLAY_FALLBACK): "0"}):
            self.assertEqual(self._decide(self._runner(image_missing="没有设置图像翻译模型"))[0], ROUTE_SKIP)


    def test_overlaid_scan_page_is_not_judged_by_its_missing_text_layer(self):
        # 扫描原页没有文字层：段落重排那套逐页检查会把译文里的数字都算「多出来的」，这种页不用它查
        from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord

        runner = self._runner(image_missing="没有设置图像翻译模型")
        record = PdfFileRecord(name="a.pdf", source_path="a.pdf", relative_path="a.pdf")
        page = PdfPageRecord(page_number=1, source_image_path="")
        with mock.patch.dict(os.environ, {env_name(PDF_SCAN_OVERLAY_FALLBACK): "1"}):
            self.assertTrue(runner._scan_overlay_done(record, page))
        with mock.patch.dict(os.environ, {env_name(PDF_SCAN_OVERLAY_FALLBACK): "0"}):
            self.assertFalse(runner._scan_overlay_done(record, page))

    def test_lines_left_uncovered_make_the_file_need_review(self):
        from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
        from core.formats.pdf.pdf_task_report import _summary_issues, record_review_reasons

        record = PdfFileRecord(name="a.pdf", source_path="a.pdf", relative_path="a.pdf")
        page = PdfPageRecord(page_number=2, source_image_path="", inplace_requested=True, inplace_status="done",
                             inplace_written=5, inplace_review=1,
                             inplace_review_items=[{"text": STAMPED, "reason": "x", "kind": "busy_background"}])
        record.pages = [page]
        self.assertIn("第 2 页 1 处压在图片、印章、手写或色块边上，保留了原文", record_review_reasons(record))
        issues = _summary_issues([record])
        self.assertEqual([(i["location_label"], i["severity"]) for i in issues], [("第 2 页", "needs_review")])
        self.assertIn("压在图片、印章、手写或色块边上", issues[0]["problem"])


class ScanOverlayPageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.png = self.dir / "scan.jpg"
        self.boxes = draw_scan(self.png)
        self.pdf = self.dir / "scan.pdf"
        wrap_image_as_pdf(self.png, self.pdf)

    def test_busy_ground_tells_stamp_photo_and_scribble_from_paper(self):
        rgb = Image.open(self.png).convert("RGB")
        self.assertFalse(busy_ground(rgb, self.boxes[TITLE]))
        for line in PARAGRAPH:
            self.assertFalse(busy_ground(rgb, self.boxes[line]), line)
        for line in (STAMPED, CAPTION, SCRIBBLED):
            self.assertTrue(busy_ground(rgb, self.boxes[line]), line)

    def test_heading_against_a_band_edge_is_left_alone(self):
        # 橙色标题带上贴着带边的标题：扫描件上的带边是斜的、有噪点，涂底色会在带边上涂出缺口，所以不盖；
        # 浅色框中间的正文行照常盖
        im = Image.new("RGB", (900, 400), PAPER)
        d = ImageDraw.Draw(im)
        d.rectangle((40, 71, 860, 100), fill=(190, 92, 4))
        d.rectangle((40, 100, 860, 300), fill=(250, 238, 222), outline=(190, 92, 4), width=3)
        font = _font(30)
        d.text((70, 66), "Common mistake", font=font, fill=(30, 12, 0))
        heading = d.textbbox((70, 66), "Common mistake", font=font)
        d.text((70, 180), "Do not confuse the two", font=font, fill=INK)
        body = d.textbbox((70, 180), "Do not confuse the two", font=font)
        im = ImageChops.add(im.rotate(0.4, resample=Image.Resampling.BICUBIC, fillcolor=PAPER),
                            _noise(im.size, 8), offset=-128).filter(ImageFilter.GaussianBlur(0.7))
        self.assertTrue(busy_ground(im, heading))
        self.assertFalse(busy_ground(im, body))

    def _translate_page(self, work: Path, *, target_lang: str = "zh", translate=_translate, **kw):
        from core.formats.pdf.pdf_vector import translate_page_inplace

        return translate_page_inplace(
            self.pdf, 0, work, translate=translate, ocr_reader=_reader(self.boxes, 1100), source_lang="fr",
            target_lang=target_lang, scan_page=True, **kw)

    def _assert_covered_except_busy_lines(self, *, target_lang: str, translate, written: str, gone: str):
        reread_calls = []
        result = self._translate_page(self.dir / "work", target_lang=target_lang, translate=translate,
                                      reread=lambda rows, *_a: reread_calls.append(len(rows)))
        self.assertTrue(result.ok, result.error)
        self.assertEqual(len(reread_calls), 1)
        self.assertGreaterEqual(result.written, 2)  # 标题、正文段落
        self.assertEqual(result.busy_background, 3)
        busy = {item["text"] for item in result.review_items if item.get("kind") == "busy_background"}
        self.assertEqual(busy, {STAMPED, CAPTION, SCRIBBLED})
        with fitz.open(result.output_pdf) as doc:
            text = doc[0].get_text()
            self.assertIn(written, text)
            self.assertNotIn(gone, text)
            pix = doc[0].get_pixmap(matrix=fitz.Matrix(200 / 72, 200 / 72), alpha=False)
        out = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        src = Image.open(self.png).convert("RGB")
        # 印章、照片原样留着（说明那行在照片下部，比对上部）
        stamp = [p for p in _px(out.crop((300, 330, 700, 560))) if p[0] > 150 and p[1] < 110]
        self.assertGreater(len(stamp), 400)
        diff = ImageChops.difference(src.crop((600, 400, 1000, 600)), out.crop((600, 400, 1000, 600)))
        self.assertLessEqual(max(hi for _lo, hi in diff.getextrema()), 40)

    @unittest.skipUnless(find_cjk_font(), "no CJK font on this machine: in place cannot write Chinese")
    def test_scan_page_is_covered_except_busy_lines(self):
        self._assert_covered_except_busy_lines(target_lang="zh", translate=_translate, written="工地报告",
                                               gone="技术检查签证")

    def test_scan_page_is_covered_except_busy_lines_into_english(self):
        # 西文字体各平台都有（Linux 上 DejaVu），CI 没装中文字体时也跑这一条
        self._assert_covered_except_busy_lines(target_lang="en", translate=_translate_en, written="Site report",
                                               gone="Technical inspection visa")

    def test_updating_the_page_later_leaves_busy_lines_alone_and_listed(self):
        """「更新译文」重画扫描页：没改的印章、照片、手写行照旧不盖、照旧列出；用户自己填了译文的行照写。"""
        import json

        from core.formats.pdf.pdf_task_report import inplace_count_problems
        from core.formats.pdf.pdf_vector import writeback
        from core.formats.pdf.review_edit import pdf_ledger, pdf_rewrite

        work = self.dir / "work3"
        self.assertTrue(self._translate_page(work, target_lang="en", translate=_translate_en).ok)
        manifest, report = (json.loads((work / name).read_text(encoding="utf-8"))
                            for name in ("manifest.json", "writeback.json"))
        rows = pdf_ledger._build_manifest_rows(manifest, report, page_number=1, route="inplace", location="第 1 页", position={})
        keys = {row["source"]: row["key"] for row in rows}

        def update(edits: dict[str, str]):
            out = Path(tempfile.mkdtemp(dir=self.dir))
            context = pdf_rewrite.PageRenderContext(
                task_id="t", file_key="f", ledger_file={"path": str(self.pdf)}, replay={"target_lang": "en"},
                replay_file={"source_path": str(self.pdf),
                             "pages": {"1": {"route": "inplace", "output_page_index": 0, "paint_raster": True}}},
                dirty_pages=[1], effective_edits=edits, pending_edits=edits,
                rows_by_key={row["key"]: row for row in rows}, work_dir=out)
            with mock.patch.object(pdf_rewrite, "load_page_manifest", return_value=manifest):
                page = pdf_rewrite._render_inplace_pages(context)[1]
            with fitz.open(page.rendered_pdf) as doc:
                return doc[0].get_text(), page.page_stats

        def problems(stats) -> list[str]:
            return inplace_count_problems(0, 0, stats["inplace_review_items"])

        text, stats = update({keys[TITLE]: "Weekly report"})
        self.assertIn("Weekly report", text)
        self.assertNotIn(EN[STAMPED], text)
        self.assertEqual(problems(stats), ["3 处压在图片、印章、手写或色块边上，保留了原文，需复核"])
        self.assertIn("0 处认不准保留原文；3 处压在图片", stats["inplace_message"])

        text, stats = update({keys[TITLE]: "Weekly report", keys[STAMPED]: "Visa checked"})
        self.assertIn("Visa checked", text)
        self.assertEqual(problems(stats), ["2 处压在图片、印章、手写或色块边上，保留了原文，需复核"])

        # 填的译文没写进去：成品里还是原文，提示也还在；以前改成功过一次的也一样
        def no_font(*args, **kwargs):
            report = real(*args, **kwargs)
            stamped = keys[STAMPED].partition(":")[2]
            report["written"] = [item for item in report["written"] if item["id"] != stamped]
            report["skipped"] = [{"id": stamped, "reason": "font_missing_glyph"},
                                 *(item for item in report["skipped"] if item["id"] != stamped)]
            return report

        real = writeback.run
        for row in rows:
            if row["key"] == keys[STAMPED]:
                row["listed"] = []
        with mock.patch.object(writeback, "run", no_font):
            _text, stats = update({keys[STAMPED]: "Visa 𓀀"})
        self.assertEqual(problems(stats), ["3 处压在图片、印章、手写或色块边上，保留了原文，需复核"])
        self.assertIn("0 处认不准保留原文；3 处压在图片", stats["inplace_message"])
        for row in rows:
            if row["key"] in stats["listed"]:
                row["listed"] = stats["listed"][row["key"]]

        # 只标「没问题」：标了的不再算，其余还在
        stats = pdf_rewrite._compute_confirmed_only_page_stats({"rows": rows}, 1, {keys[CAPTION]: pdf_rewrite.CONFIRMED})
        self.assertEqual(problems(stats), ["2 处压在图片、印章、手写或色块边上，保留了原文，需复核"])

    def test_hidden_text_layer_of_a_searchable_scan_is_dropped(self):
        with fitz.open(self.pdf) as doc:
            doc[0].insert_text((20, 20), "Rapport de chantier", render_mode=3)
            doc.save(self.dir / "searchable.pdf")
        self.pdf = self.dir / "searchable.pdf"
        result = self._translate_page(self.dir / "work2")
        self.assertTrue(result.ok, result.error)
        with fitz.open(result.output_pdf) as doc:
            self.assertNotIn("Rapport", doc[0].get_text())


if __name__ == "__main__":
    unittest.main()
