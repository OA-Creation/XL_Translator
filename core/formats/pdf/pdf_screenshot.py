"""截图（手机、电脑屏幕截下来的图片）改走「文字识别 + 原位替换」，图像模型做保底。

单独的图片没有文字层，以前一律交给图像翻译模型重画整张图。截图上的字清楚、底色平，
文字识别几乎不会认错（PP-OCR 把握 0.97 以上），文本翻译模型的译文也比图像模型准
（图像模型把 semelles 画成了「种子层」）。所以按页自动选择时：

1. 判断这张图像不像截图（looks_like_screenshot）：大片颜色完全一样的平坦区域。照片、
   扫描件到处都有细小的噪点，不算；
2. 把图包成一页 PDF（wrap_image_as_pdf），交给原位替换（core.pdf_vector）：认出各行字，
   用文本翻译模型翻译，把原文所在的地方涂成周围的底色（writeback 的 paint_raster），
   写上译文；底色不是一种颜色的行（压在照片上的字）保留原文；
3. 成功就把结果渲染成 PNG 当译图；没写成、自检不过、认不准的行太多时，这一页照旧交给
   图像模型。单页「重新生成」直接用图像模型。

PdfScreenshotPagesMixin 由 PdfImageTranslationRunner 用；本文件里用到的
core.pdf_image_translation 模块级名字写成 ``_pit.名字``（与其它 mixin 相同）。
"""

# pyright: reportGeneralTypeIssues=false

from __future__ import annotations

import threading
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageOps

from core.formats.pdf.deep_gray import is_deep_gray, to_8bit_gray

if TYPE_CHECKING:
    from core.formats.pdf.pdf_image_translation import (  # noqa: F401
        PdfImageTranslationRunner,
        PdfPageRecord,
        _PreparedPdfFile,
    )

# 判断截图：长边缩到这么多像素（最近邻取样，不把噪点抹平）再看
SAMPLE_LONG_SIDE = 800
# 3×3 邻域里最亮和最暗差不超过这么多级灰度的像素算「平坦」。自造样例实测（缩到 800 像素后）：
# 聊天截图 PNG 77%、存成 JPEG（质量 60–80）71–72%；扫描件噪点标准差 1.5 级时 13%、2 级时 2%
FLAT_RANGE = 1
# 平坦像素占到这么多才算截图（聊天、网页、表格截图通常七八成以上；照片、扫描件远不到）
FLAT_SHARE = 0.5
# 包成 PDF 时每个像素多大：原位替换按 200 dpi 读页面，这样读到的正好是原图的像素
WRAP_DPI = 200.0
# 译图按原图的 2 倍渲染（译文是矢量字，放大后更清楚）；原图长边超过这么多像素就按原大小
OUTPUT_SCALE = 2.0
OUTPUT_SCALE_MAX_LONG_SIDE = 2500
# 认不准、没译出、放不下而保留原文的行超过写进去的一半时，整张交给图像模型
MAX_PROBLEM_SHARE = 0.5

# PDF 库不宜多线程同时用，识别组件也是一个子进程：同一时间只做一张截图
_LOCK = threading.Lock()


def looks_like_screenshot(path: Path | str) -> bool:
    """这张图像不像屏幕截图：一半以上的像素落在颜色完全平坦的区域里。

    相机照片、扫描件有传感器噪点，平坦区域很少；带照片的聊天截图，照片以外的
    界面仍是大片平色。读不了的图返回 False（交给图像模型，和以前一样）。"""
    try:
        with Image.open(path) as image:
            if _camera_made(image):
                return False
            gray = to_8bit_gray(image).convert("L")
    except Exception:  # noqa: BLE001 - unreadable: the image model decides
        return False
    long_side = max(gray.size)
    if long_side <= 0:
        return False
    if long_side > SAMPLE_LONG_SIDE:
        k = SAMPLE_LONG_SIDE / long_side
        gray = gray.resize((max(1, round(gray.width * k)), max(1, round(gray.height * k))), Image.Resampling.NEAREST)
    return flat_share(gray) >= FLAT_SHARE


def _camera_made(image: Image.Image) -> bool:
    """图里记着相机或扫描仪的厂商、型号（EXIF Make / Model）：是拍的、扫的，不是截图。"""
    try:
        exif = image.getexif()
    except Exception:  # noqa: BLE001 - no readable EXIF: decide by the pixels
        return False
    return bool(str(exif.get(0x010F, "") or "").strip() or str(exif.get(0x0110, "") or "").strip())


def flat_share(gray: Image.Image) -> float:
    """3×3 邻域里灰度差不超过 FLAT_RANGE 的像素占多少。"""
    from PIL import ImageChops, ImageFilter

    if gray.width < 3 or gray.height < 3:
        return 0.0
    spread = ImageChops.subtract(gray.filter(ImageFilter.MaxFilter(3)), gray.filter(ImageFilter.MinFilter(3)))
    inner = spread.crop((1, 1, gray.width - 1, gray.height - 1))
    hist = inner.histogram()
    total = inner.width * inner.height
    return sum(hist[: FLAT_RANGE + 1]) / total if total else 0.0


def wrap_image_as_pdf(image_path: Path | str, pdf_path: Path) -> tuple[int, int]:
    """把图包成一页 PDF：整页就是这张图，按 WRAP_DPI 读页面时一个像素对一个像素。返回图的像素尺寸。"""
    from core.formats.pdf.pdf_vector.common import fitz

    picture: dict = {"filename": str(image_path)}
    with Image.open(image_path) as opened:
        # 写回时传进来的是用户的原图：和翻译时一样先按 EXIF 方向转正，不然整张图是横的、译文写错地方
        turned = opened.getexif().get(0x0112, 1) != 1
        image = ImageOps.exif_transpose(opened)
        width, height = image.size
        if is_deep_gray(image):
            # 写回时传进来的是用户的原图；PDF 库只取高 8 位，只用到低位的图会发黑
            buffer = BytesIO()
            to_8bit_gray(image).convert("L").save(buffer, format="PNG")
            picture = {"stream": buffer.getvalue()}
        elif turned:
            buffer = BytesIO()
            image.convert("RGBA").save(buffer, format="PNG")
            picture = {"stream": buffer.getvalue()}
    k = 72.0 / WRAP_DPI
    doc = fitz.open()
    try:
        page = doc.new_page(width=width * k, height=height * k)
        page.insert_image(page.rect, **picture)
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(pdf_path)
    finally:
        doc.close()
    return width, height


def render_pdf_png(pdf_path: Path | str, png_path: Path, source_size: tuple[int, int]) -> tuple[int, int]:
    """把原位替换后的单页 PDF 渲染成译图 PNG；返回译图的像素尺寸。"""
    from core.formats.pdf.pdf_vector.common import fitz

    scale = OUTPUT_SCALE if max(source_size) <= OUTPUT_SCALE_MAX_LONG_SIDE else 1.0
    zoom = WRAP_DPI / 72.0 * scale
    with fitz.open(pdf_path) as doc:
        pix = doc[0].get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        png_path.parent.mkdir(parents=True, exist_ok=True)
        pix.save(str(png_path))
        return pix.width, pix.height


def too_many_problems(result: Any) -> bool:
    """写进去的太少：保留原文待复核的行（认不准、没译出、放不下、删不掉）超过写进去的一半。"""
    written = int(getattr(result, "written", 0) or 0)
    problems = (int(getattr(result, "review", 0) or 0) + int(getattr(result, "untranslated", 0) or 0)
                + int(getattr(result, "not_written", 0) or 0))
    return written <= 0 or problems > MAX_PROBLEM_SHARE * written


class PdfScreenshotPagesMixin:
    def _screenshot_inplace_wanted(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile,
                                   page: PdfPageRecord) -> bool:
        """这张图片先试截图原位替换：按页自动选择、有文本翻译和文字识别、像截图、这次还没试过，
        也不是单页「重新生成」（那时用户要的就是图像模型再画一次），也没有用户的改正（只有图像模型会照着写）。"""
        hooks = self._inplace_hooks
        corrections = getattr(self, "_corrections_in_use", None)
        if (prepared.record.source_type != _pit.SOURCE_TYPE_IMAGE
                or getattr(self._settings.pdf, "translation_route", "image") == "image"
                or hooks is None or hooks.translate is None
                or not (getattr(hooks, "ocr_reader", None) or getattr(hooks, "tesseract", None))
                or getattr(self, "_rerun_page_key", None) is not None
                or (corrections and (str(prepared.record.source_path), page.page_number) in corrections)
                or not page.source_image_path):
            return False
        key = str(prepared.item.path)
        if key in self._screenshot_tried:
            return False
        self._screenshot_tried.add(key)
        if not _pit.inplace_target_supported(self._settings.pdf.target_lang):
            return False
        if not looks_like_screenshot(prepared.item.path):
            return False
        return self._pdf_component_ready()

    def _screenshot_or_generate(self: PdfImageTranslationRunner, page_record: PdfPageRecord, *args: Any,
                                screenshot_name: str = "", screenshot_source_path: str = "",
                                **kwargs: Any) -> PdfPageRecord:
        """先试截图原位替换，不成再交图像模型（``_generate_page_with_retries``，参数原样转过去）。"""
        translated_pages_dir = Path(args[1])
        note = ""
        try:
            note = self._translate_screenshot(page_record, translated_pages_dir, screenshot_name)
        except Exception as exc:  # noqa: BLE001 - the image model is the fallback
            _pit.logger.debug(f"[PDF] 截图原位替换出错：{exc!r}")
            note = "截图原位替换出错：" + _pit.user_facing_reason(exc, fallback="处理这张图时出错。")
        if page_record.status == "success":
            if screenshot_source_path and screenshot_source_path != page_record.source_image_path:
                meta_map = getattr(self, "_review_inplace_pages", None)
                record_meta = getattr(self, "_record_inplace_review_meta", None)
                if isinstance(meta_map, dict) and callable(record_meta):
                    existing = meta_map.get((str(page_record.source_image_path), 1))
                    if isinstance(existing, dict):
                        record_meta(screenshot_source_path, 1, **existing)
            return page_record
        self._log("INFO", f"[{screenshot_name}] {note}，改用图像翻译模型。")
        page_record.route_note = f"{note}，改用图像翻译模型"
        return self._generate_page_with_retries(page_record, *args, **kwargs)

    def _translate_screenshot(self: PdfImageTranslationRunner, page: PdfPageRecord, translated_pages_dir: Path,
                              name: str) -> str:
        """截图原位替换。成功时把页记录改成 success、译图指向渲染好的 PNG；不成时返回原因（一句话）。"""
        from core.formats.pdf.pdf_vector import translate_page_inplace

        hooks = self._inplace_hooks
        pdf_settings = self._settings.pdf
        target_lang = str(pdf_settings.target_lang or "zh")
        work = translated_pages_dir / "screenshot"
        self._log("INFO", f"[{name}] 看起来是截图：先用文字识别 + 原位替换翻译。")
        with _LOCK:
            if self._stop_event.is_set():
                return "任务已停止"
            if not self._claim_retry(page_record=page):
                return "已取消重试"
            source_pdf = work / "screenshot.pdf"
            size = wrap_image_as_pdf(page.source_image_path, source_pdf)
            result = translate_page_inplace(
                source_pdf, 0, work / "page",
                translate=_pit._with_stop(hooks.translate, self._stop_event.is_set),
                profile=_pit._reuse_profile(None if self._profile_requester is not None else "", hooks.profile),
                tesseract=hooks.tesseract,
                tesseract_languages=hooks.tesseract_languages,
                ocr_reader=getattr(hooks, "ocr_reader", None),
                source_lang=hooks.source_lang,
                log=self._log,
                native_only=False,
                memory=getattr(hooks, "memory", None),
                memory_file=Path(page.source_image_path),
                memory_location=name,
                target_lang=target_lang,
                font_style=str(getattr(pdf_settings, "inplace_font", "sans") or "sans"),
                fit=pdf_settings.inplace_fit(target_lang),
                overflow_policy=str(getattr(pdf_settings, "inplace_overflow_policy", "write_translation")
                                    or "write_translation"),
                paint_raster=True,
                ocr_rotations=(0,),  # 截图上的字都是正的
            )
            if not result.ok:
                return "截图原位替换自检没有通过"
            if too_many_problems(result):
                if not result.written:
                    return "截图里没有认出可以替换的文字"
                return (f"截图里只替换了 {result.written} 处，"
                        f"{result.review + result.untranslated + result.not_written} 处认不准或放不下")
            out_png = translated_pages_dir / "screenshot_inplace.png"
            out_w, out_h = render_pdf_png(result.output_pdf, out_png, size)
        page.translated_image_path = str(out_png)
        page.status = "success"
        page.attempts = 1
        page.output_width_px = out_w
        page.output_height_px = out_h
        page.inplace_written = result.written
        page.inplace_kept = result.kept
        page.inplace_review = result.review + result.not_written
        page.inplace_untranslated = int(result.untranslated or 0)
        page.inplace_overflow = int(getattr(result, "overflow_written", 0) or 0)
        page.inplace_term_review = int(getattr(result, "term_review", 0) or 0)
        page.inplace_answered = int(getattr(result, "answered", 0) or 0)
        page.inplace_review_items = result.review_items
        record_meta = getattr(self, "_record_inplace_review_meta", None)
        if callable(record_meta):
            page_work = work / "page"
            record_meta(
                page.source_image_path,
                1,
                route="screenshot",
                manifest_path=str(page_work / "manifest.json"),
                writeback_path=str(page_work / "writeback.json"),
                paint_raster=True,
                source_lang=str(getattr(result, "source_lang", "") or ""),
                inplace_pdf_path=str(result.output_pdf or ""),
                scene_profile=str(getattr(result, "scene_profile", "") or ""),
            )
        page.route_note = f"{_pit.SCREENSHOT_INPLACE_NOTE} {result.written} 处"
        if page.inplace_review:
            page.route_note += f"，{page.inplace_review} 处认不准保留原文"
        self._log("OK", f"[{name}] {page.route_note}。")
        return ""


# 放在文件末尾：先定义好上面的类，再取原模块，两边谁先被导入都不会循环导入失败。
import core.formats.pdf.pdf_image_translation as _pit  # noqa: E402
