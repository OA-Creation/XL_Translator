"""整页图像翻译前，先把这一页的字读准、翻好，「原文 => 译文」清单交给图像模型照着画（#277）。

以前只给图像模型一句「把这页翻成某语言」，它会编工程名称、改数字、漏翻，繁体里夹简体。
2026-12-05/06 的四轮实验（分支 claude/project-thread-rqqh6s 的 exp277/，结论在项目文件
prompt-277/实验结论.md）得出：

- 文本翻译模型先把这页的字翻好，提示词里给清单（core/pdf_image_list_prompt.py），图像模型
  照着画：内容基本全对，编造几乎消失；
- 图像模型几乎照抄清单（故意塞 30 处错，照抄 25–26 处），所以清单里的原文必须读准：
  - 有文字层的字：直接取文字层；
  - 扫描页、画成线条的字：本地文字识别（PP-OCR）只找出每行字在哪，再请能看图的模型逐框读
    （先文本翻译模型，它不收图就用统一与复核模型）。重度模糊页上逐框读错字 1–3%，本地识别
    3–7%，让模型看整页自己读 12–26% 还会编，所以不整页读；
  - 都不能看图时用本地识别读到的字，只用识别把握大的（core.pdf_vector.classify 判断）。
- 读出的字走和原位替换同一套正式翻译（统一核心：记忆库、术语、我的规则、检查和复查）。

maple 12-06：这是固定步骤，不设开关、不给用户选项。读不出字、文本翻译模型不可用时，这一页照旧
只给图像模型翻译要求。

PdfPageTextListMixin 由 PdfImageTranslationRunner 用；用到的 core.pdf_image_translation 模块级
名字写成 ``_pit.名字``（与其它 mixin 相同）。
"""

# pyright: reportGeneralTypeIssues=false

from __future__ import annotations

import copy
import html
import math
import json
import re
import shutil
import threading
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from loguru import logger
from PIL import Image, ImageDraw, ImageFont

from config import normalize_cloud_base_url
from core import prompt_v2
from core.internal_switches import PAGE_KEY_INFO, PAGE_TARGET_LANGUAGE_CHECK, SCAN_NUMBER_CONFIRM, is_enabled
from core.network_wait import LEFT, READY, engines_wait, network_fault
from core.task_runner_messages import StatusMsg
from core.formats.pdf.pdf_layers import copy_page
from core.formats.pdf.pdf_unseen_text import text_layer_is_invisible
from core.formats.pdf.pdf_scan_numbers import corrected_lines, remember_numbers
from core.formats.pdf.pdf_image_list_prompt import one_line
from core.formats.pdf.pdf_number_forms import comma_decimals_to_points, same_number_check, uses_decimal_comma
from core.formats.pdf.pdf_network_wait import PageRequests, service_url
from core.formats.pdf.pdf_page_check_notes import rows_left_out
from core.formats.pdf.pdf_parse_cache import get_or_build_pdf_page_extract

if TYPE_CHECKING:
    from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner, PdfPageRecord  # noqa: F401

# 读页面用的分辨率（与原位替换相同：行的坐标按这个分辨率的像素算）
READ_DPI = 200.0
# 发给看图模型的页图长边上限：恢复为 2048px（#756 降到 1600px 后四次预读全超时，既未提速也没有
# 证据表明对小字/水印数字准确度无害）。格式保留高质量 4:4:4 JPEG（quality=90, subsampling=0）：
# 扫描页 2048px 体积可从无损 PNG 的 ~2–4 MB 降到 ~0.8–1.3 MB，同时不降色度分辨率，避免 boxes.jpg
# 上的细红框与红字编号发虚。
READ_IMAGE_LONG_SIDE = 2048
READ_IMAGE_JPEG_QUALITY = 90
# 实测模型成功看图读字的耗时基线（含安全余量）：
# 来源：v11.4.1 第二次候选复测日志（#756 之前，单次 240s），第 1 页视觉预读两次均成功——
# Run 1 为 23:24:45→23:27:46（预读+预翻 181s），Run 2 为 23:39:31→~23:42:46（预读+预翻 ~195s，
# 扣预翻后纯看图读字实测约 143–183s）。按最长成功读字耗时 183s 留约 20% 余量定为 220s，
# 首次等待的实际生效值不得低于此值，防止后续改动再次像 #756（120s）那样截断慢模型请求。
OBSERVED_VISION_READ_MIN_WAIT_SECONDS = 220.0
# 首次看图读字等待上限：恢复到 240s（与 PDF_REVIEW_TIMEOUT_SECONDS / IMAGE_GENERATION_TIMEOUT_SECONDS
# 一致，且高于实测基线 220s）。若首次请求发生超时，不再用更短时间重试同一个慢模型，直接退回本地 OCR。
READ_TIMEOUT_SECONDS = 240.0
# 仅对 5xx / 连接中断 / 响应中断或格式异常这类瞬态错误重试 1 次（非超时），重试仍给足读字窗口并受总预算封顶。
READ_RETRY_TIMEOUT_SECONDS = 240.0
# 单页视觉预读总耗时硬上限（不含后续 translate_rows 预翻）：
# - 首次超时时不重试，视觉预读总耗时 = 240s（加预翻 ~12–50s 合计 ~252–290s，与第二次候选 ~290s 持平）；
# - 首次遇快速 5xx/断连并重试 1 次时，总视觉预读严格封顶 260s（加预翻最坏 ~272–310s，仅多 ~20s）。
READ_TOTAL_BUDGET_SECONDS = 260.0
_READ_MIN_REMAINING_SECONDS = 15.0
# read_boxes_with_model 读好一行后写上的几项
_READING_FIELDS = ("ocr_text", "source_text", "origin", "model_read_unsure", "unsure_numeric", "ocr_vision_digit_conflict")
_WATERMARK_INK_LUMA_CUTOFF = 155
_FAINT_WATERMARK_PIXEL_RATIO = 0.14
_WATERMARK_FALLBACK_ISSUE = "视觉预读未成功已退回本地文字识别，水印遮挡处数字可能不准，请人工核对"
# 看图逐框读一次最多问这么多个框（实验里重度模糊的报告页约 100 行一次问完，1–2.5 分钟）；行更多的
# 页（图纸）分组同时问，免得一次超时
MAX_BOXES_PER_READ = 120
# 清单太长时截断（gpt-image 的提示词上限约 3 万字符，留出规则的位置）
MAX_LIST_CHARS = 24000
# 原样退回的一行不超过这么长才当作名称，见 _read_name
MAX_NAME_CHARS = 80
MAX_NAME_WORDS = 8
# 中文、日文、泰文等词间没有空格，数不出词数，用更短的字数
MAX_UNSPACED_NAME_CHARS = 20
_UNSPACED_RE = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
_SENTENCE_END_RE = re.compile(r"[。！？!?；;]")

READ_BOXES_PROMPT = (
    "You are an OCR engine for scanned documents. Image 1 is the page. Image 2 is the same page with numbered red "
    "boxes around each detected text line. For every box id, write exactly the text printed inside that box on the "
    "page (use image 1 to read it; image 2 only shows where the box is). A local OCR reading is given for each box "
    "as a hint; it may be wrong. Copy characters exactly; do not translate or convert Simplified/Traditional Chinese. "
    "Never guess, extrapolate, or borrow digits from another box to fill characters hidden by a watermark, stamp, or "
    "line. Set \"unsure\": true when you cannot read it with confidence or any digit/word is obstructed. Return only "
    "JSON: {\"boxes\": [{\"id\": 1, \"text\": \"...\", \"unsure\": false}, ...]}\nBoxes (id: local reading):\n"
)

# PyMuPDF 和文字识别子进程不宜多线程同时用：本地读页这一段一次一页（发请求、翻译不锁）
_LOCAL_LOCK = threading.Lock()

AskFn = Callable[[str, str, list[Path]], str]


# ── 读这一页的字 ─────────────────────────────────────────────────────────────


def make_page_pdf(dest: Path, *, source_pdf: Path | None = None, page_index: int = 0,
                  image_path: Path | None = None) -> Path:
    """这一页单独存成一页 PDF：PDF 取第 page_index 页；单独的图片包成一页（core.pdf_screenshot）。"""
    from core.formats.pdf.pdf_vector.common import fitz

    dest.parent.mkdir(parents=True, exist_ok=True)
    if image_path is not None:
        from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf

        wrap_image_as_pdf(image_path, dest)
        return dest
    with fitz.open(source_pdf) as src:
        one = fitz.open()
        try:
            copy_page(src, page_index, one)
            one.save(dest)
        finally:
            one.close()
    return dest


def read_rows(page_pdf: Path, work_dir: Path, *, ocr_reader: Any = None, tesseract: str | None = None,
              tesseract_languages: list[str] | None = None, source_pdf: Path | None = None,
              page_index: int = 0) -> tuple[list[dict], str]:
    """这一页的行（文字层 + 识别出的线条字、扫描字，段落已合并）和看出来的原文语言。

    识别组件的用法与原位替换相同（core.pdf_vector.runner.translate_page_inplace）。"""
    import os

    from core.formats.pdf.pdf_vector import extract
    from core.formats.pdf.pdf_vector.common import fitz
    from core.formats.pdf.pdf_vector.runner import _PACKS, _READER_SCRIPTS, NON_LATIN_LANGS, guess_language, ocr_languages

    with fitz.open(page_pdf) as doc:
        page_lang = guess_language([doc[0].get_text()], fallback="")
    source_lang = page_lang or "fr"
    available = frozenset(getattr(ocr_reader, "packs", None) or ())
    if not page_lang:
        packs: tuple[str, ...] = tuple(sorted(available))
        own = ""
    else:
        packs = (_PACKS[page_lang],) if _PACKS.get(page_lang) in available else ()
        own = packs[0] if packs else ""
    latin_source = source_lang not in NON_LATIN_LANGS
    use_reader = ocr_reader is not None and (latin_source or source_lang in _READER_SCRIPTS or bool(packs))
    # 与原位替换相同：reader(gray, progress) 调识别组件，只用这一页语言的识别包
    reader = partial(ocr_reader, packs=packs, own=own) if use_reader and ocr_reader is not None else None
    langs = ""
    if tesseract and latin_source and not use_reader:
        langs = ocr_languages(source_lang, tesseract_languages)
    exe = tesseract if langs else None
    cache_source = source_pdf if source_pdf is not None else page_pdf
    cache_page_index = int(page_index) if source_pdf is not None else 0
    info = get_or_build_pdf_page_extract(
        cache_source,
        page_index=cache_page_index,
        page_pdf=page_pdf,
        dpi=READ_DPI,
        ocr_reader=ocr_reader if use_reader else None,
        tesseract=exe,
        ocr_packs=packs,
        ocr_own=own,
        ocr_langs=langs or "eng",
        rotations=(0, 90, 270),
        scan_page=False,
        builder=lambda: extract.run(
            page_pdf,
            work_dir / "extract",
            READ_DPI,
            langs or "eng",
            (0, 90, 270),
            max(2, (os.cpu_count() or 4) - 2),
            exe,
            reader=reader,
        ),
    )
    rows = list(info.get("rows") or [])
    if use_reader and not page_lang:
        # 文字层看不出语言（扫描页）：按识别出来的字定
        source_lang = guess_language([r.get("source_text", "") for r in rows], fallback=source_lang)
    if _text_layer_is_invisible(page_pdf):
        # 扫描仪做过文字识别的「可搜索 PDF」：看得见的是图，文字层是扫描仪认的字，可能认错。标出来，
        # 有看图模型时和本地识别的行一样逐框再读（_build_page_text_pairs）
        for row in rows:
            if row.get("origin") == "native":
                row["invisible_text"] = True
    return rows, source_lang


def _text_layer_is_invisible(page_pdf: Path) -> bool:
    from core.formats.pdf.pdf_vector.common import fitz

    with fitz.open(page_pdf) as doc:
        return text_layer_is_invisible(doc[0])


def _line_box(page, textpage, start: int, length: int) -> list[float] | None:
    # get_bbox() is the visible intersection of the MediaBox and CropBox.
    x0, y0, x1, y1 = page.get_bbox()
    boxes = []
    for index in range(start, start + length):
        left, bottom, right, top = textpage.get_charbox(index)
        left, bottom = max(left, x0), max(bottom, y0)
        right, top = min(right, x1), min(top, y1)
        if right > left and top > bottom:
            boxes.append((left, bottom, right, top))
    if not boxes:
        return None
    left = min(b[0] for b in boxes)
    bottom = min(b[1] for b in boxes)
    right = max(b[2] for b in boxes)
    top = max(b[3] for b in boxes)
    bounds = {
        0: (left - x0, y1 - top, right - x0, y1 - bottom),
        90: (bottom - y0, left - x0, top - y0, right - x0),
        180: (x1 - right, bottom - y0, x1 - left, top - y0),
        270: (y1 - top, x1 - right, y1 - bottom, x1 - left),
    }
    return [v * READ_DPI / 72 for v in bounds[page.get_rotation()]]


def text_layer_rows(source_pdf: Path, page_index: int) -> list[dict]:
    """没装「PDF 处理组件」时的保底：只取这一页的文字层（PDF 库 pdfium），一行一条。

    pdfium 不能在两个线程里同时用（任务线程同时在渲染页面），所以只在任务线程里调
    （PdfPageTextListMixin._prefetch_page_text_layer），不在出图的线程里调。"""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(source_pdf))
    try:
        page = doc[page_index]
        try:
            textpage = page.get_textpage()
            try:
                text = textpage.get_text_bounded()
                rows = []
                start = 0
                numbers = is_enabled(SCAN_NUMBER_CONFIRM)
                short = prompt_v2.short_labels()
                check = numbers or short or is_enabled(PAGE_KEY_INFO) or is_enabled(PAGE_TARGET_LANGUAGE_CHECK)
                for line in str(text or "").splitlines():
                    cleaned = line.strip()
                    if cleaned:
                        row: dict[str, Any] = {"source_text": cleaned, "origin": "native", "display_rotation": 0}
                        if short:
                            row["unseen_text"] = True  # 找到字框、确认看得见才去掉，见 classify 的短格子
                        if check:
                            # Bounded text omits cropped headers. Search in page character
                            # order so hidden text and repeated lines don't shift the box.
                            search = textpage.search(cleaned, index=start, match_case=True)
                            try:
                                while match := search.get_next():
                                    box = _line_box(page, textpage, *match)
                                    if box:
                                        row["display_box"] = box
                                        hidden = (numbers or short) and pdfium.raw.FPDFText_GetTextRenderMode(textpage, match[0]) == 3
                                        if not hidden:
                                            row.pop("unseen_text", None)
                                        if numbers and hidden:
                                            row["scan_size"] = tuple(v * READ_DPI / 72 for v in page.get_size())
                                            angle = pdfium.raw.FPDFText_GetCharAngle(textpage, match[0])
                                            row["display_rotation"] = (round(math.degrees(angle) / 90) * 90 - page.get_rotation()) % 360
                                        start = match[0] + match[1]
                                        break
                            finally:
                                search.close()
                        rows.append(row)
            finally:
                textpage.close()
        finally:
            page.close()
    finally:
        doc.close()
    return rows


# ── 看图模型逐框读 ───────────────────────────────────────────────────────────


def box_images(page_pdf: Path, rows: list[dict], work_dir: Path,
               long_side: int = READ_IMAGE_LONG_SIDE) -> tuple[Path, Path]:
    """给看图模型的两张图：这一页，和同一页上框出每行字并标了号（从 1 起，与 rows 的顺序一致）。"""
    from core.formats.pdf.pdf_vector.common import fitz

    with fitz.open(page_pdf) as doc:
        page = doc[0]
        longest_pt = max(page.rect.width, page.rect.height) or 1.0
        dpi = min(READ_DPI, long_side * 72.0 / longest_pt)
        pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), alpha=False)
        image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    work_dir.mkdir(parents=True, exist_ok=True)
    page_jpg = work_dir / "page.jpg"
    boxes_jpg = work_dir / "boxes.jpg"
    image.save(page_jpg, format="JPEG", quality=READ_IMAGE_JPEG_QUALITY, subsampling=0, optimize=True)
    scale = dpi / READ_DPI
    marked = image.copy()
    draw = ImageDraw.Draw(marked)
    font_size = max(12, round(18 * scale * 1.2))
    font = ImageFont.load_default(size=font_size)
    for number, row in enumerate(rows, 1):
        x0, y0, x1, y1 = (float(v) * scale for v in row["display_box"])
        draw.rectangle([x0, y0, x1, y1], outline=(230, 0, 0), width=2)
        draw.text((x0, max(0.0, y0 - font_size - 2)), str(number), fill=(230, 0, 0), font=font)
    marked.save(boxes_jpg, format="JPEG", quality=READ_IMAGE_JPEG_QUALITY, subsampling=0, optimize=True)
    return page_jpg, boxes_jpg


def parse_box_reply(text: str) -> dict[int, tuple[str, bool]]:
    """看图模型的回答 → {框号: (读出的字, 读不准)}；解析不出来时为空。"""
    reply = str(text or "").strip()
    # 整段就是 JSON；不是时取其中最外层的 {...}，再不行取 [...]（模型有时在前后加话、加代码块）
    candidates = [reply] + [m.group(0) for m in (re.search(r"\{.*\}", reply, re.S), re.search(r"\[.*\]", reply, re.S))
                            if m]
    data: Any = None
    for candidate in candidates:
        try:
            data = json.loads(candidate)
            break
        except (ValueError, TypeError) as exc:
            logger.debug(f"[PDF] 看图读字的回答不是 JSON：{exc!r}")
    items = data.get("boxes") if isinstance(data, dict) else data
    out: dict[int, tuple[str, bool]] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, (int, str)):
            continue
        try:
            number = int(raw_id)
        except ValueError:
            logger.debug(f"[PDF] 看图读字的回答里框号不是数字：{raw_id!r}")
            continue
        out[number] = (str(item.get("text") or ""), bool(item.get("unsure")))
    return out


def read_boxes_with_model(rows: list[dict], page_pdf: Path, work_dir: Path, ask: AskFn,
                          *, long_side: int = READ_IMAGE_LONG_SIDE) -> int:
    """识别出来的行（origin 为 ocr）请看图模型逐框再读一遍，读出的字换掉本地识别的。返回换了几行。

    「读不准」的也采用：实验里逐框读标了读不准的行，字仍有 94–99% 是对的，比交给图像模型自己
    看强（它看不清就编）。行多的页（图纸）分成每组最多 MAX_BOXES_PER_READ 个框同时问。有一组没
    答上来（超时、答非所问）时，答上来的组照样换上，再抛出那一组的错，调用方换下一个模型读剩下的。"""
    targets = [r for r in rows if r.get("origin") == "ocr" and str(r.get("source_text") or "").strip()
               and r.get("display_box")]
    groups = [targets[start:start + MAX_BOXES_PER_READ] for start in range(0, len(targets), MAX_BOXES_PER_READ)]
    if not groups:
        return 0
    images: list[tuple[Path, Path]] = []
    with _LOCAL_LOCK:
        for number, group in enumerate(groups, 1):
            images.append(box_images(page_pdf, group, work_dir / f"boxes{number}", long_side=long_side))

    def read(index: int) -> dict[int, tuple[str, bool]]:
        hints = "\n".join(f"{number}: {one_line(r['source_text'])}" for number, r in enumerate(groups[index], 1))
        readings = parse_box_reply(ask(READ_BOXES_PROMPT + hints, "Read every box.", list(images[index])))
        if not readings:
            raise ValueError("看图模型没有按要求逐框回答")
        return readings

    from core.formats.pdf.pdf_image_number_guard import has_ocr_vision_digit_conflict
    from core.prompt_cache import carry_meter

    native_count = sum(1 for r in rows if r.get("origin") == "native")
    mostly_native = native_count > len(targets)

    replaced = 0
    failure: BaseException | None = None
    with ThreadPoolExecutor(max_workers=min(len(groups), 4)) as pool:
        # 账本和计数器随线程带过去（线程池不继承 ContextVar）
        futures = [pool.submit(carry_meter(read), index) for index in range(len(groups))]
        for group, future in zip(groups, futures):
            try:
                readings = future.result()
            except Exception as exc:  # noqa: BLE001 - keep the groups that were read, report the first failure
                logger.debug(f"[PDF] 看图读字有一组没读成：{exc!r}")
                failure = failure or exc
                continue
            for number, row in enumerate(group, 1):
                text, unsure = readings.get(number, ("", False))
                text = _unescape_reading(text, str(row.get("source_text") or ""))
                text = logical_rtl_numbers(text)
                if not text.strip():
                    continue
                ocr_text = str(row.get("source_text") or "")
                ocr_score = float(row.get("ocr_score") or 0.0)
                cleaned = text.strip()
                row["ocr_text"] = ocr_text
                row["source_text"] = cleaned
                # 不再是「识别出来的」：按文字层的字一样判断要不要翻（core.pdf_vector.classify）
                row["origin"] = "model_read"
                # 电子排版 PDF（主体是文字层）里，本地 OCR 偶发框住的 1–2 字符无数字矢量符号
                # （如公式里的 '=' / '_' / '□' / '二' / '一'）不是水印数字，不升级为页面级数字存疑警告。
                tiny_graphic_ocr = mostly_native and len(ocr_text.strip()) <= 2 and not re.search(r"\d{2,}", ocr_text)
                if unsure:
                    row["model_read_unsure"] = True
                    if not tiny_graphic_ocr and (
                        re.search(r"\d[.,]\d|\d{2,}", cleaned) or re.search(r"\d[.,]\d|\d{2,}", ocr_text)
                    ):
                        row["unsure_numeric"] = True
                if not tiny_graphic_ocr and has_ocr_vision_digit_conflict(
                    ocr_text, cleaned, ocr_score=ocr_score, unsure=unsure
                ):
                    row["ocr_vision_digit_conflict"] = True
                replaced += 1
    if failure is not None:
        raise failure
    return replaced


_HTML_ENTITY = re.compile(r"&(?:[a-zA-Z]{2,8}|#\d{1,6}|#x[0-9a-fA-F]{1,6});")


def _unescape_reading(text: str, hint: str) -> str:
    """看图模型读出的字里有 HTML 转义（「Method ……&nbsp;61」，GB50204 目录，事项 178）时还原成字，不换行空格
    换成普通空格；本地识别读到的字本来就有这个转义的不动。开关 ``pdf_inplace_toc_entries``。"""
    if "&" not in text or not _HTML_ENTITY.search(text):
        return text
    from core.internal_switches import PDF_INPLACE_TOC_ENTRIES, is_enabled

    if not is_enabled(PDF_INPLACE_TOC_ENTRIES):
        return text
    return _HTML_ENTITY.sub(lambda m: m.group(0) if m.group(0) in hint
                            else html.unescape(m.group(0)).replace("\u00a0", " "), text)


# 从右往左的行（阿文、希伯来文）里，看图读字把夹在中间的数字照「看上去」的样子写出来，归属不明的符号（中性字符）
# 落错一边：页面上的「+986 512340987」读成「986 512340987+」，页面印成「1000/390」的辅币分式（阿文排版把
# 390/1000 显示成这样，同页英文写 390/1000）照抄。这两样会进「原文 => 译文」清单、图像模型照抄。样例均为虚构。
# 只还原逻辑位置无歧义的三种：国际电话的「+」在号码前；百分号在数字后；分母 100/1000 的辅币分式分母在后。
# 连字符「-」不动（列表编号「1-」、区间、编号里的「-」分不清）；日期等三段斜杠串不动。
_RTL_TRAILING_PLUS_RE = re.compile(r"(?<![\d+])(\d[\d \-]{5,}\d)\s*\+(?![\s\-]*\d)")
_RTL_LEADING_PERCENT_RE = re.compile(r"(?<![\d.,%\u066a-\u066c])([%\u066a])\s?(\d+(?:[.,\u066b]\d+)?)(?![\d%\u066a])")
_RTL_FRACTION_RE = re.compile(r"(?<![\d/.,])(100|1000)(\s*/\s*)(\d{1,3})(?![\d/.,])")


def _has_rtl_letters(text: str) -> bool:
    return any(unicodedata.bidirectional(ch) in ("R", "AL") for ch in text)


def _swap_fraction(m: re.Match[str]) -> str:
    den, num = m.group(1), m.group(3)
    if len(num) != len(den) - 1 or int(num) >= int(den):
        return m.group(0)
    return f"{num}{m.group(2)}{den}"


def logical_rtl_numbers(text: str) -> str:
    """含从右往左字母的一行读字结果：把数字两侧落错边的「+」「%」和倒着的辅币分式还原成逻辑顺序，其余字不动。"""
    if not text or not _has_rtl_letters(text):
        return text
    fixed = _RTL_TRAILING_PLUS_RE.sub(lambda m: f"+{m.group(1)}", text)
    fixed = _RTL_LEADING_PERCENT_RE.sub(lambda m: f"{m.group(2)}{m.group(1)}", fixed)
    fixed = _RTL_FRACTION_RE.sub(_swap_fraction, fixed)
    if fixed != text:
        logger.debug(f"[PDF] 从右往左的行里数字按逻辑顺序还原：{text!r} → {fixed!r}")
    return fixed


# ── 翻译 ────────────────────────────────────────────────────────────────────


def translate_rows(rows: list[dict], *, translate: Any, profile: Any, source_lang: str, target_lang: str,
                   memory: Any = None, memory_file: Path | str | None = None, memory_location: str = "",
                   log: Any = None) -> list[tuple[str, str]]:
    """和原位替换同一套正式翻译（统一核心），返回「原文 => 译文」清单：只收译好写回的行，同一原文只一条。

    没译好的（review）和已是目标语言的字不进清单。数字、编号（keep_source）只在是从图上读出来的（扫描页逐框读、
    本地识别）时以「原文 => 原文」进清单：模糊页上图像模型自己看会画错（#277 实验：门号 M0921 画成 M1021），
    文字层页上的照原图就准，不放。看图模型读出、翻译模型定了照抄的名称（``_read_name``）同样进清单：提示词说
    清单外的字由图像模型自己翻，证书页的公司名漏在外面就可能被换成别的字。名称只用译文剩下的篇幅。"""
    from core.formats.pdf.pdf_image_number_guard import check_translation_row
    from core.formats.pdf.pdf_vector.classify import classify_and_translate

    same_numbers = same_number_check([str(row.get("source_text") or "") for row in rows])
    classify_and_translate(rows, translate=translate, profile=profile, source_lang=source_lang or "fr",
                           memory=memory, memory_file=memory_file, memory_location=memory_location, log=log,
                           target_lang=target_lang, same_numbers=same_numbers)
    # 错语首稿仅用于原位写回和人工复核。同文的 OCR 行也不能让首稿进入重绘清单。
    flagged = {row["model_input"] for row in rows if row.get("language_review")}
    if flagged:
        for row in rows:
            if row.get("model_input") in flagged:
                row["exclude_from_redraw"] = True
    listed: list[tuple[int, str, str]] = []
    names: list[tuple[int, str]] = []
    seen: set[str] = set()
    used = 0
    for at, row in enumerate(rows):
        if row.get("exclude_from_redraw"):
            continue
        source = one_line(row.get("source_text", ""))
        if row.get("unsure_numeric") or row.get("ocr_vision_digit_conflict"):
            # 水印遮挡/识别存疑或与高置信度 OCR 数字冲突的行不进权威清单，免得图像模型照抄错数。
            if row.get("decision") == "write" or _has_digits(source):
                row.update(
                    translation=row.get("source_text", ""),
                    translation_source="none",
                    decision="review",
                    decision_reason="unsure_numeric",
                )
            continue
        if _read_literal(row):
            target = source
        elif row.get("decision") == "write":
            target = one_line(row.get("translation", ""))
            if source == target:
                continue
            # 兜底：双向核对数字（缺失/改位/凭空多出）、吨↔公斤单位错换、凭空加注释句。
            # 没过的改标需复核、不写入对照清单，避免图像模型照抄错数/错单位/自造句。
            guard_issue = check_translation_row(
                source,
                target,
                allow_review_accepted_digits=(
                    row.get("decision_reason") == "model_review_accepted"
                    # 复查没通过的末稿没核对过比较符号，仍按字面
                    or (row.get("decision_reason") != "model_review_draft" and same_numbers(source, target))),
            )
            if guard_issue is not None:
                row.update(
                    translation=row.get("source_text", ""),
                    translation_source="none",
                    decision="review",
                    decision_reason=guard_issue.reason,
                    review_note=guard_issue.detail,
                )
                continue
        else:
            if _read_name(row):
                names.append((at, source))
            continue
        if not source or not target or source in seen:
            continue
        used += len(source) + len(target) + 4
        if used > MAX_LIST_CHARS:
            break
        seen.add(source)
        listed.append((at, source, target))
    for at, name in names:
        size = 2 * len(name) + 4
        if name in seen or used + size > MAX_LIST_CHARS:
            continue
        used += size
        seen.add(name)
        listed.append((at, name, name))
    pairs = [(source, target) for _at, source, target in sorted(listed)]
    accepted = {(one_line(source), one_line(target)) for source, target in pairs}
    for row in rows:
        if row.get("key_info_review") and not row.get("language_review") and (
            one_line(row.get("source_text", "")), one_line(row.get("translation", ""))
        ) not in accepted:
            row.pop("key_info_review", None)
    return pairs


def _has_digits(text: str) -> bool:
    from core.formats.pdf.pdf_vector.common import numbers

    return bool(numbers(text, dates=True))


def _read_literal(row: dict) -> bool:
    """从图上读出来的纯数字、编号（原样保留的那几类）。单个字母、圈号（轴号、识别的杂点）不放。
    水印遮挡或识别存疑/冲突的数字不写入权威对照清单，避免图像模型按错数照抄。"""
    if row.get("model_read_unsure") or row.get("unsure_numeric") or row.get("ocr_vision_digit_conflict"):
        return False
    text = str(row.get("source_text") or "").strip()
    return (len(text) >= 2 and any(ch.isdigit() for ch in text)
            and row.get("decision") == "keep_source"
            and row.get("decision_reason") in {"retained_numeric", "retained_identifier"}
            and row.get("origin") in {"model_read", "ocr"})


def _read_name(row: dict) -> bool:
    """看图模型读清楚、翻译模型一字不差退回的名称（公司、人名）。

    答成别的语言、加注译名的不算（多半是普通标签）；长句原样退回多半是没译成，也不放：
    放了就等于叫图像模型留着原文。"""
    if (row.get("origin") != "model_read" or row.get("model_read_unsure")
            or row.get("decision") != "keep_source" or row.get("decision_reason") != "retained_by_model"
            or not row.get("model_output") or row["model_output"] != row.get("model_input")):
        return False
    text = one_line(row.get("source_text", ""))
    limit = MAX_UNSPACED_NAME_CHARS if _UNSPACED_RE.search(text) else MAX_NAME_CHARS
    return len(text) <= limit and len(text.split()) <= MAX_NAME_WORDS and not _SENTENCE_END_RE.search(text)


_RETRYABLE_READ_ERRORS = (
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.ConnectError,
)


def _is_retryable_read_error(exc: BaseException) -> bool:
    """仅对 5xx/429、连接中断、响应中断或空/格式异常回包这类瞬态失败重试一次；
    客户端超时不再用更短时间重试同一个慢模型。"""
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return False
    if isinstance(exc, _RETRYABLE_READ_ERRORS):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    if isinstance(exc, ValueError):
        return str(getattr(exc, "kind", "") or "") in {"", "incomplete"}
    return False


def _describe_read_failure(exc: BaseException, *, retried: bool = False) -> str:
    """将看图读字异常归类为脱敏中文原因（不暴露密钥或完整请求地址）。"""
    kind = str(getattr(exc, "kind", "") or "")
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)) or kind in {"read_timeout", "total_timeout"}:
        return "重试后仍请求超时" if retried else "请求超时"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"接口返回 HTTP {exc.response.status_code}"
    if kind == "incomplete":
        return "响应中断"
    if isinstance(exc, ValueError):
        return "模型回答格式异常"
    return "网络连接中断" if isinstance(exc, httpx.HTTPError) else "看图请求失败"


def _image_has_faint_watermark(image: Image.Image) -> bool:
    """按与 pdf_image_ocr_patch 相同的灰度直方图口径检测淡灰水印/底纹。"""
    gray = image.convert("L")
    w, h = gray.size
    if w <= 0 or h <= 0:
        return False
    long_edge = max(w, h)
    if long_edge > 600:
        scale = 600.0 / long_edge
        gray = gray.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.BILINEAR)
    hist = gray.histogram()[:256]
    total = sum(hist)
    return bool(total and (sum(hist[_WATERMARK_INK_LUMA_CUTOFF:236]) / float(total)) >= _FAINT_WATERMARK_PIXEL_RATIO)


def _page_has_faint_watermark(page_pdf: Path, work_dir: Path, source_image_path: Path | None = None,
                              *, fitz_mod: Any = None) -> bool:
    """视觉预读退回本地 OCR 时检测源页是否含淡灰水印（优先复用已有源图或刚渲染的预读图）。"""
    try:
        paths = [source_image_path] if source_image_path else []
        paths += [work_dir / rel for rel in ("read1/boxes1/page.jpg", "read2/boxes1/page.jpg", "boxes1/page.jpg")]
        for path in paths:
            if path is not None and path.is_file():
                with Image.open(path) as im:
                    return _image_has_faint_watermark(im)
        if fitz_mod is not None and page_pdf.is_file():
            with _LOCAL_LOCK, fitz_mod.open(page_pdf) as doc:
                page = doc[0]
                dpi = min(READ_DPI, 600.0 * 72.0 / (max(page.rect.width, page.rect.height) or 1.0))
                pix = page.get_pixmap(matrix=fitz_mod.Matrix(dpi / 72.0, dpi / 72.0), alpha=False)
                im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            return _image_has_faint_watermark(im)
    except Exception as exc:  # noqa: BLE001 - optional watermark warning fallback
        logger.debug(f"[PDF] 检测源图水印失败，已跳过：{exc!r}")
    return False


def _same_numbers_in_model_output(source: str, row: dict, compare: Callable[..., Any]) -> bool:
    """这一行没进清单，但模型的译文里数字其实都对，只是写法不同（58 000 000 / 5800万）：不算数字不一致。"""
    output = one_line(row.get("model_output", ""))
    if not output:
        return False
    # m2、m3 的上标不是数值
    plain = re.sub(r"(?<=[a-z])[23](?![\dA-Za-z])", "", unicodedata.normalize("NFKC", source))
    return compare(plain, output) == ([], [])


def _build_check_context(
    rows: list[dict],
    *,
    translation_pairs: list[tuple[str, str]] | None = None,
    page_box_size: tuple[float, float] = (0.0, 0.0),
    watermark_fallback: bool = False,
    read_locally: bool = False,
) -> Any:
    """把预读与预翻结果整理成重绘后核对用的基线（可靠原文、定稿句、预检疑点、未列清单的正文行数与源框）。"""
    from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext, compare_numbers

    source_texts: list[str] = []
    approved_targets: list[str] = []
    source_boxes: list[dict[str, Any]] = []
    unlisted_prose = 0
    num_bad = 0
    unit_bad = 0
    invented_bad = 0
    unsure_bad = 0

    compared: set[int] = set()
    for at, row in enumerate(rows):
        source = one_line(row.get("source_text", ""))
        if not source:
            continue
        origin = row.get("origin")
        decision = row.get("decision")
        reason = row.get("decision_reason")
        unsure_num = bool(row.get("unsure_numeric") or row.get("ocr_vision_digit_conflict"))
        compared.add(at)
        display_box = row.get("display_box")
        if display_box and len(display_box) == 4:
            source_boxes.append(
                {
                    "source_text": source,
                    "display_box": [float(v) for v in display_box],
                    "display_rotation": int(row.get("display_rotation") or 0),
                    "origin": str(origin or "ocr"),
                    "unsure_numeric": bool(row.get("unsure_numeric")),
                    "ocr_vision_digit_conflict": bool(row.get("ocr_vision_digit_conflict")),
                }
            )

        if origin == "native":
            source_texts.append(source)
        elif origin == "model_read" and not unsure_num:
            source_texts.append(source)
        elif origin == "ocr" and decision in {"write", "keep_source"} and float(row.get("ocr_score") or 0.0) >= 0.75:
            source_texts.append(source)
        else:
            compared.discard(at)

        if row.get("exclude_from_redraw"):
            unlisted_prose += 1
            continue
        if _read_literal(row):
            approved_targets.append(source)
        elif decision == "write":
            target = one_line(row.get("translation", ""))
            if target:
                approved_targets.append(target)
        elif decision == "keep_source" and reason in {"already_target", "retained_by_model", "retained_numeric", "retained_identifier"}:
            approved_targets.append(source)

        told = num_bad + unit_bad + invented_bad + unsure_bad
        if decision == "review":
            if reason == "numeric_mismatch":
                num_bad += not _same_numbers_in_model_output(source, row, compare_numbers)
            elif reason == "unit_mismatch":
                unit_bad += 1
            elif reason == "invented_text":
                invented_bad += 1
            elif reason == "unsure_numeric" or unsure_num:
                unsure_bad += 1
            if reason not in {"ocr_garbage", "ocr_short_fragment"} and sum(c.isalpha() for c in source) >= 6:
                unlisted_prose += 1
        elif unsure_num:
            unsure_bad += 1
        if num_bad + unit_bad + invented_bad + unsure_bad > told:
            compared.add(at)   # 已经作为疑点说过，不再算没核对的行

    pre_issues: list[str] = []
    if num_bad:
        pre_issues.append(f"有 {num_bad} 处译文数字与原文不一致")
    if unit_bad:
        pre_issues.append(f"有 {unit_bad} 处单位（吨/公斤）与原文不一致")
    if invented_bad:
        pre_issues.append(f"有 {invented_bad} 处译文多出原文没有的说明句")
    if unsure_bad:
        pre_issues.append(f"有 {unsure_bad} 处水印遮挡或识别存疑的数字")
    if watermark_fallback and _WATERMARK_FALLBACK_ISSUE not in pre_issues:
        pre_issues.append(_WATERMARK_FALLBACK_ISSUE)

    decimal_comma = uses_decimal_comma(source_texts + [box["source_text"] for box in source_boxes])
    if decimal_comma:
        source_texts = [comma_decimals_to_points(text) for text in source_texts]
        for box in source_boxes:
            box["source_text"] = comma_decimals_to_points(box["source_text"])

    ocr_like = sum(1 for r in rows if r.get("origin") in {"ocr", "model_read"})
    native_like = sum(1 for r in rows if r.get("origin") == "native")

    return PageTextCheckContext(
        source_texts=source_texts,
        approved_targets=approved_targets,
        pre_read_issues=pre_issues,
        unlisted_prose_count=unlisted_prose,
        has_ocr_source=(ocr_like > 0 and ocr_like >= native_like),
        translation_pairs=list(translation_pairs or ()),
        source_boxes=source_boxes,
        source_box_page_size=page_box_size,
        decimal_comma=decimal_comma,
        read_locally=read_locally,
        rows_left_out=rows_left_out(rows, compared),
        review_sources=[one_line(r.get("source_text", "")) for r in rows if r.get("key_info_review")
                        or r.get("term_review") or r.get("decision_reason") == "model_review_draft"],
    )


# ── 任务里怎么用 ─────────────────────────────────────────────────────────────


class PdfPageTextListMixin:
    def _page_text_pairs(self: PdfImageTranslationRunner, page: PdfPageRecord, page_source: str, source_type: str,
                         work_root: Path) -> list[tuple[str, str]]:
        """这一页的「原文 => 译文」清单；读不出字、文本翻译模型不可用时为空（照旧只给翻译要求）。

        同一页（用户点重新生成、截图原位替换不成改用图像模型）翻好过就不再读、不再翻；没翻出清单
        （出错、请求失败、任务停下）时不记，下次用到再试。"""
        if not page_source or self._stop_event.is_set():
            return []
        key = (page_source, int(page.page_number))
        with self._page_text_lock:
            cached = self._page_text_cache.get(key)
            cached_reviews = self._page_text_review_cache.get(key, [])
        if cached is not None:
            page.inplace_review_items = [item for item in page.inplace_review_items if item.get("kind") != "key_info"] + [dict(item) for item in cached_reviews]
            # 单页重新生成、截图原位替换不成改用图像模型时走这里：不再读、不再翻，但运行日志里也要看得到
            self._log("INFO", f"{self._page_log_prefix(page)}沿用之前读好、翻好的 {len(cached)} 处文字，"
                      "交给图像模型照着画")
            return cached
        work_dir = Path(work_root) / "page_text" / f"p{int(page.page_number):04d}"
        requests = self._text_requests_of(page, str(page_source))
        try:
            with engines_wait(requests) if requests else nullcontext():
                pairs = self._build_page_text_pairs(page, Path(page_source), source_type, work_dir, requests)
        except Exception as exc:  # noqa: BLE001 - the page still goes to the image model with the plain request
            if requests is not None and requests.left:
                return []  # 等网络时暂停了：不是没成功，恢复后接着做（_page_text_after_outage）
            logger.debug(f"[PDF] 第 {page.page_number} 页先翻文字失败：{exc!r}")
            self._log("INFO", f"{self._page_log_prefix(page)}先读字、翻好再画没有成功，"
                      "这一页照旧只给图像模型翻译要求：" + _pit.user_facing_reason(exc, fallback="读字或翻译时出错。"))
            return []
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            # 没读到字、出错的页也要交上（空的），等着写整份说明的页才不会白等（core/pdf_scan_scene.py）
            if not (requests and requests.left):
                self._scan_scene_offer(page_source, page)
            elif requests.put_off:
                self._scan_scene_withdraw(page_source, page)
        # 不缓存缺少错语行的半页清单，重新生成时仍可重新翻译。
        if pairs and not self._stop_event.is_set() and not (requests and requests.left) and not any(
            item.get("language_review") for item in page.inplace_review_items
        ):
            with self._page_text_lock:
                self._page_text_cache[key] = pairs
                self._page_text_layer_rows.pop(key, None)
                self._page_text_review_cache[key] = [dict(item) for item in page.inplace_review_items if item.get("kind") == "key_info"]
        return pairs

    def _prefetch_page_text_layer(self: PdfImageTranslationRunner, page: PdfPageRecord, page_source: str,
                                  source_type: str) -> None:
        """在任务线程里（交给出图线程之前）读好这一页的文字层：只在没装「PDF 处理组件」、要用 pdfium
        保底时用。pdfium 不能两个线程同时用，任务线程同时在渲染别的页。"""
        if (source_type != _pit.SOURCE_TYPE_PDF or not page_source or self._page_text_component_ready()
                or (self._inplace_hooks or self._page_text_hooks) is None):
            return
        key = (str(page_source), int(page.page_number))
        with self._page_text_lock:
            if key in self._page_text_cache or key in self._page_text_layer_rows:
                return
        try:
            rows = text_layer_rows(Path(page_source), int(page.page_number) - 1)
        except Exception as exc:  # noqa: BLE001 - the page then goes to the image model with the plain request
            logger.debug(f"[PDF] 第 {page.page_number} 页读文字层失败：{exc!r}")
            return
        with self._page_text_lock:
            self._page_text_layer_rows[key] = rows

    def _build_page_text_pairs(self: PdfImageTranslationRunner, page: PdfPageRecord, source: Path,
                               source_type: str, work_dir: Path,
                               requests: PageRequests | None = None) -> list[tuple[str, str]]:
        from core.formats.pdf.pdf_vector.runner import guess_language, key_info_item

        hooks = self._inplace_hooks or self._page_text_hooks
        if hooks is None or hooks.translate is None:
            return []
        image_source = source_type == _pit.SOURCE_TYPE_IMAGE
        prefix = self._page_log_prefix(page)
        component_ready = self._page_text_component_ready()
        if component_ready or not image_source:
            # 扫描页逐框读字可能要几分钟：开头先说一声，运行日志不会长时间没动静、像出图卡住了
            self._log("INFO", f"{prefix}先读这一页的字、翻好，再交给图像模型照着画……")
        page_box_size: tuple[float, float] = (0.0, 0.0)
        watermark_fallback = read_locally = False
        if component_ready:
            fitz_mod: Any = None
            with _LOCAL_LOCK:
                page_pdf = make_page_pdf(
                    work_dir / "page.pdf",
                    source_pdf=None if image_source else source,
                    page_index=int(page.page_number) - 1,
                    image_path=Path(page.source_image_path) if image_source else None,
                )
                try:
                    from core.formats.pdf.pdf_vector.common import fitz as fitz_mod

                    with fitz_mod.open(page_pdf) as _pdoc:
                        rect = _pdoc[0].rect
                        scale = READ_DPI / 72.0
                        page_box_size = (float(rect.width) * scale, float(rect.height) * scale)
                except Exception as exc:  # noqa: BLE001 - optional box coordinate metadata
                    logger.debug(f"[PDF] 读取单页边界尺寸失败：{exc!r}")
                rows, source_lang = read_rows(
                    page_pdf, work_dir, ocr_reader=getattr(hooks, "ocr_reader", None),
                    tesseract=getattr(hooks, "tesseract", None),
                    tesseract_languages=getattr(hooks, "tesseract_languages", None),
                    source_pdf=Path(page.source_image_path) if image_source else source,
                    page_index=0 if image_source else int(page.page_number) - 1,
                )
            hidden = [r for r in rows if r.get("invisible_text") and r.get("display_box")]
            for row in hidden:
                row["origin"] = "ocr"
            had_ocr_rows = any(r.get("origin") == "ocr" for r in rows)
            had_readers = bool(self._page_text_readers())
            # 前面的页上报过不收图的模型已经停用：后面的页同样是退回本地识别，照样要说。
            wanted_model = had_readers or bool(self._page_text_reader_configs)
            read_by = self._read_scanned_rows(rows, page_pdf, work_dir, log_prefix=prefix, requests=requests)
            if read_by:
                self._cache_page_reread_rows(str(source), int(page.page_number), rows)
            elif had_ocr_rows and had_readers and not (requests and requests.left):
                self._mark_page_reread_failed(str(source), int(page.page_number))
            read_locally = not read_by and had_ocr_rows and wanted_model and not self._stop_event.is_set()
            for row in hidden:
                if row.get("origin") == "ocr":
                    # 没有看图模型读：扫描仪认的字仍比让图像模型自己看准（实验里整页自己读错 12–26%）
                    row["origin"] = "native"
            if not read_by and had_ocr_rows and any(r.get("origin") == "ocr" for r in rows) and not self._stop_event.is_set():
                src_img = Path(page.source_image_path) if page.source_image_path else None
                watermark_fallback = _page_has_faint_watermark(page_pdf, work_dir, src_img, fitz_mod=fitz_mod)
        elif not image_source:
            with self._page_text_lock:
                # 留着，译好了才丢（_page_text_pairs）：断网没译成的页恢复后还要用。
                rows = copy.deepcopy(self._page_text_layer_rows.get((str(source), int(page.page_number)))) or []
            # PDFium boxes are only for review. Layout prompts and image QA must
            # see the same unpositioned rows as when the check is disabled.
            for row in rows:
                if "display_box" in row:
                    row["review_box"] = row.pop("display_box")
                if "scan_size" in row:
                    page_box_size = row["scan_size"]
            source_lang = guess_language([r["source_text"] for r in rows], fallback="fr")
            read_by = ""
        else:
            return []
        if not rows or self._stop_event.is_set() or (requests and requests.left):
            return []
        native = sum(1 for r in rows if r.get("origin") == "native")
        # 扫描件：前几页读完字后写一份整份说明，这一页等它写好再翻（core/pdf_scan_scene.py）
        scene = self._scan_scene_after_reading(source, page, rows)
        if requests and requests.left:
            return []
        pairs = translate_rows(
            rows,
            translate=_pit._with_stop(hooks.translate, self._stop_event.is_set),
            # 「自动识别场景」的说明与原位替换页同一规则（整份文件就是这一页时沿用，否则这一页自己写）
            profile=(lambda _texts, scene=scene: scene) if scene else _pit._reuse_profile(
                self._shared_document_profile(str(source), [page.page_number]), hooks.profile),
            source_lang=source_lang,
            target_lang=str(self._settings.pdf.target_lang or "zh"),
            memory=getattr(hooks, "memory", None),
            memory_file=source,
            memory_location=f"第 {page.page_number} 页",
            log=lambda level, message: self._log(level, f"{prefix}{message}", visible=False),
        )
        if requests and requests.left:
            return []
        remember_numbers(self, (str(source), int(page.page_number)), rows, page_box_size)
        # 只映射到复核清单，不进入生成反馈，避免改变图像请求或触发重绘。
        key_items = [dict(key_info_item(row), language_review=True) for row in rows if row.get("language_review")]
        key_items += [key_info_item(row) for row in rows
                     if row.get("key_info_review") and row.get("decision") == "write"
                     and (one_line(row.get("source_text", "")), one_line(row.get("translation", "")))
                     in {(one_line(src), one_line(dst)) for src, dst in pairs}]
        if key_items or page.inplace_review_items:
            page.inplace_review_items = [
                item for item in page.inplace_review_items if item.get("kind") != "key_info"
            ] + key_items
        how = "文字层" if native == len(rows) and not read_by else read_by or "本地文字识别"
        check_ctx = _build_check_context(rows, translation_pairs=pairs, page_box_size=page_box_size,
                                         watermark_fallback=watermark_fallback, read_locally=read_locally)
        with self._page_text_lock:
            self._page_text_contexts[(str(source), int(page.page_number))] = check_ctx
        if check_ctx.pre_read_issues:
            regular = [item for item in check_ctx.pre_read_issues if item != _WATERMARK_FALLBACK_ISSUE]
            if regular:
                self._log("WARN", f"{prefix}{'；'.join(regular)}，已标为需复核，未写入对照清单")
            if _WATERMARK_FALLBACK_ISSUE in check_ctx.pre_read_issues:
                self._log("WARN", f"{prefix}{_WATERMARK_FALLBACK_ISSUE}")
        self._log(
            "INFO",
            f"{prefix}先读出 {len(rows)} 处文字（{how}），翻好 {len(pairs)} 处，交给图像模型照着画",
        )
        return pairs

    def _confirmed_page_text(self: PdfImageTranslationRunner, key: tuple[str, int], snapshot: dict) -> tuple:
        pairs = self._page_text_cache.get(key, [])
        context = self._page_text_contexts.get(key)
        saved = getattr(self, "_scan_number_lines", {}).get(key)
        if not saved:
            return pairs, context
        lines, bindings, size = saved
        rows, corrected = corrected_lines(lines, bindings, snapshot, pairs)
        if context is not None:
            original = context
            context = _build_check_context(
                rows, translation_pairs=corrected, page_box_size=size,
                watermark_fallback=_WATERMARK_FALLBACK_ISSUE in context.pre_read_issues,
                read_locally=context.read_locally,
            )
            context.number_readings = original.number_readings
        return corrected, context

    def _page_text_check_context(self: PdfImageTranslationRunner, page: PdfPageRecord, page_source: str) -> Any:
        """取回这一页预读字阶段留下的数字/单位/定稿句核对基线，没有时返回 None。"""
        if not page_source:
            return None
        key = (str(page_source), int(page.page_number))
        with self._page_text_lock:
            return self._page_text_contexts.get(key)

    def _mark_page_reread_failed(
        self: PdfImageTranslationRunner, source_path: str, page_number: int
    ) -> None:
        """记录预读字阶段看图逐框读字已失败的页，回退原图覆盖时避免重复等待同一次超时。"""
        failed = getattr(self, "_page_reread_failed", None)
        if failed is None:
            return
        with self._page_text_lock:
            failed.add((str(source_path), int(page_number)))

    def _reread_already_failed(
        self: PdfImageTranslationRunner, source_path: str, page_number: int
    ) -> bool:
        failed = getattr(self, "_page_reread_failed", None)
        if failed is None:
            return False
        with self._page_text_lock:
            return (str(source_path), int(page_number)) in failed

    def _cache_page_reread_rows(
        self: PdfImageTranslationRunner, source_path: str, page_number: int, rows: list[dict]
    ) -> None:
        """把扫描页看图逐框读出的结果缓存起来，供重绘失败回退到原图覆盖时零额外调用复用。"""
        cache = getattr(self, "_page_reread_cache", None)
        if cache is None:
            return
        entries: list[dict[str, Any]] = []
        for row in rows:
            if row.get("origin") != "model_read" or not row.get("display_box"):
                continue
            entries.append(
                {
                    "box": tuple(float(v) for v in row["display_box"]),
                    "ocr_text": str(row.get("ocr_text") or ""),
                    "source_text": str(row.get("source_text") or ""),
                    "model_read_unsure": bool(row.get("model_read_unsure")),
                    "unsure_numeric": bool(row.get("unsure_numeric")),
                    "ocr_vision_digit_conflict": bool(row.get("ocr_vision_digit_conflict")),
                }
            )
        if entries:
            with self._page_text_lock:
                cache[(str(source_path), int(page_number))] = entries

    def _apply_cached_reread(
        self: PdfImageTranslationRunner, source_path: str, page_number: int, rows: list[dict]
    ) -> bool:
        """如果这一页在图像重绘前已经用看图模型逐框读过，直接按框复用读字结果，不重复花一次视觉调用。"""
        cache = getattr(self, "_page_reread_cache", None)
        if cache is None:
            return False
        with self._page_text_lock:
            entries = list(cache.get((str(source_path), int(page_number))) or ())
        if not entries:
            return False
        targets = [
            row
            for row in rows
            if row.get("origin") == "ocr" and str(row.get("source_text") or "").strip() and row.get("display_box")
        ]
        if not targets:
            return True
        used: set[int] = set()
        matched = 0
        for row in targets:
            box = tuple(float(v) for v in row["display_box"])
            ocr_text = str(row.get("source_text") or "")
            best_idx = -1
            for idx, entry in enumerate(entries):
                if idx in used or entry["ocr_text"] != ocr_text:
                    continue
                eb = entry["box"]
                if len(eb) == 4 and len(box) == 4 and all(abs(a - b) <= 6.0 for a, b in zip(box, eb)):
                    best_idx = idx
                    break
            if best_idx < 0:
                continue
            used.add(best_idx)
            entry = entries[best_idx]
            row["ocr_text"] = ocr_text
            row["source_text"] = entry["source_text"]
            row["origin"] = "model_read"
            if entry["model_read_unsure"]:
                row["model_read_unsure"] = True
            if entry["unsure_numeric"]:
                row["unsure_numeric"] = True
            if entry["ocr_vision_digit_conflict"]:
                row["ocr_vision_digit_conflict"] = True
            matched += 1
        return matched > 0 and matched >= max(1, int(len(targets) * 0.8))

    def _read_scanned_rows(self: PdfImageTranslationRunner, rows: list[dict], page_pdf: Path,
                           work_dir: Path, *, log_prefix: str = "", requests: PageRequests | None = None) -> str:
        """``_ask_readers``；断网暂停后重来的页，上次读好的框（已付费）直接用，只问还没读的。"""
        if requests is None:
            read_by, failure = self._ask_readers(self._page_text_readers(), rows, page_pdf, work_dir, log_prefix, None)
            self._tell_reading_failed(failure, log_prefix)
            return read_by
        for row in rows:
            if row.get("origin") == "ocr":
                row.update(requests.readings.get(_box_key(row, "source_text"), {}))
        if not requests.read_by:
            try:
                requests.read_by = self._ask_readers_in_time(rows, page_pdf, work_dir, log_prefix, requests)
            finally:
                requests.readings.update(
                    (_box_key(row, "ocr_text"), {name: row[name] for name in _READING_FIELDS if name in row})
                    for row in rows if row.get("origin") == "model_read")
        return requests.read_by

    def _ask_readers_in_time(self: PdfImageTranslationRunner, rows: list[dict], page_pdf: Path,
                             work_dir: Path, log_prefix: str, requests: PageRequests) -> str:
        """读字的服务断了、又没有别的能读：这一页先放回去，让不用读字的页先翻；再轮到它时等一等，
        等满时间才用本地识别的字（见 pdf_reader_rest.py；不想等，``HOLD_LIMIT_SECONDS`` 改成 0）。"""
        if not any(row.get("origin") == "ocr" and str(row.get("source_text") or "").strip() and row.get("display_box")
                   for row in rows):
            return ""  # 没有要读的字：不等
        failure: tuple[str, str] | None = None
        while readers := [item for item in self._page_text_readers() if item[0] not in requests.readers_spent]:
            read_by, failure = self._ask_readers(readers, rows, page_pdf, work_dir, log_prefix, requests)
            if self._stop_event.is_set() or requests.left:
                return read_by
            if not read_by and any(not self._reader_rest.resting(host) for host in requests.hosts_skipped):
                requests.forget_failed_reads()
                continue  # 问备用连接的这会儿，别的页已经试通了它：回头问它
            # 本机的模型没有地址，不歇也不等。
            resting = {host for label, config in readers if (host := _reader_host((label, config)))
                       and self._reader_rest.resting(host) and label not in requests.readers_spent}
            preferred = self._preferred_reader_host()
            if (preferred and self._reader_rest.resting(preferred)) or (resting and not read_by):
                self._tell_reader_rests(read_by)
            if read_by:
                return read_by
            if not resting or not self._reader_rest.can_hold():
                break
            requests.forget_failed_reads()
            if self._pages_left and requests.put_back_at != self._completed_page_count:
                requests.put_back_at = self._completed_page_count
                requests.put_off = requests.left = True
                return ""
            outcome = self._hold_for_readers(resting, requests)
            if outcome == LEFT:
                requests.put_off = requests.left = True
                return ""
            if outcome != READY:
                break
        # 连接断了已经说过一次，不再逐页说。
        self._tell_reading_failed(failure, log_prefix, visible=not self._reader_rest.resting())
        return ""

    def _ask_readers(self: PdfImageTranslationRunner, readers: list[tuple[str, Any]], rows: list[dict], page_pdf: Path,
                     work_dir: Path, log_prefix: str, requests: PageRequests | None) -> tuple[str, tuple[str, str] | None]:
        """识别出来的行请看图模型逐框再读：先文本翻译模型，不收图或连不上就换下一个（见 ``_reader_configs``），
        连不上的地址，这一页不再问同一地址的下一个。返回（读字的模型，最后一次失败）；
        首次请求给足等待时间（超时不再用更短时间重试同一慢模型），仅对 5xx/连接中断等瞬态失败重试一次，
        都用不了时记 WARN 并留本地识别读到的字。"""
        if not any(r.get("origin") == "ocr" for r in rows):
            return "", None
        deadline = time.monotonic() + READ_TOTAL_BUDGET_SECONDS
        last_failure: tuple[str, str] | None = None
        dead: set[str] = set()
        if requests is not None:
            requests.hosts_skipped.clear()
        for reader_idx, (label, config) in enumerate(readers):
            if self._stop_event.is_set():
                return "", None
            host = _reader_host((label, config))
            if host and host in dead:
                continue
            rests = requests is not None and bool(host) and self._reader_rest.resting(host)
            if requests is not None and rests and not self._reader_rest.ask(host):
                requests.hosts_skipped.add(host)
                last_failure = last_failure or (label, "网络连接中断")
                continue
            attempts = (
                (READ_IMAGE_LONG_SIDE, READ_TIMEOUT_SECONDS, work_dir / "read1"),
                (READ_IMAGE_LONG_SIDE, READ_RETRY_TIMEOUT_SECONDS, work_dir / "read2"),
            )
            if rests:
                attempts = attempts[:1]  # 只是试一下通没通
            for attempt_idx, (long_side, step_timeout, attempt_dir) in enumerate(attempts):
                remaining = deadline - time.monotonic()
                if (self._stop_event.is_set() or remaining <= 0
                        or ((attempt_idx > 0 or reader_idx > 0) and remaining < _READ_MIN_REMAINING_SECONDS)):
                    break
                timeout_seconds = max(1.0, min(step_timeout, remaining))
                lost: list[float] = []

                def ask(instructions: str, user_text: str, images: list[Path],
                        config: Any = config, timeout_seconds: float = timeout_seconds,
                        label: str = label, lost: list[float] = lost) -> str:
                    from core import call_ledger
                    from core.formats.pdf.pdf_review import OpenAICompatiblePdfReviewClient

                    # 预读保持非流式：第 1/2 次候选非流式 180–195s 稳定成功且 0 次断流；
                    # 第 3 次候选改用 stream=True 未提速，反而在第 2 轮第 2 页引入 32s 流式响应中断。
                    client = OpenAICompatiblePdfReviewClient(timeout_seconds=timeout_seconds, stream=False)

                    def send() -> str:
                        with call_ledger.external_call(
                            "pdf_read", model=config.model, base_url=str(getattr(config, "base_url", "") or "")
                        ):
                            return client.read_images(model_config=config, instructions=instructions,
                                                      user_text=user_text, images=images)

                    if requests is None:
                        return send()
                    return requests.call(("read", label, instructions), service_url(config), send, lost=lost)

                try:
                    read_boxes_with_model(rows, page_pdf, attempt_dir, ask, long_side=long_side)
                    if requests is not None and self._reader_rest.answered(host, self._preferred_reader_host()):
                        self._log("INFO", "读字的连接已恢复。")
                        self._queue.put(StatusMsg("状态：读字的连接已恢复。"))
                    return label, None
                except Exception as exc:  # noqa: BLE001 - retry transient error once, then try the next model
                    if requests is not None and requests.left:
                        if rests:
                            self._reader_rest.tried(host)
                        return "", None
                    deadline += max(lost, default=0.0)  # 等网络的时间不算进读字的总时长
                    logger.debug(f"[PDF] {label}看图读字失败（第 {attempt_idx + 1} 次，长边 {long_side}px）：{exc!r}")
                    if self._reader_refuses_images(exc):
                        with self._page_text_lock:
                            self._page_text_readers_off.add(label)
                        self._log("INFO", f"{label}不能识别图片，扫描页的字改由下一个能看图的模型读。", visible=False)
                        last_failure = (label, "模型不支持图片输入或当前不可用")
                        break
                    reason = _describe_read_failure(exc, retried=(attempt_idx > 0))
                    last_failure = (label, reason)
                    if (attempt_idx + 1 == len(attempts) or not _is_retryable_read_error(exc)
                            or self._stop_event.is_set() or (deadline - time.monotonic()) < _READ_MIN_REMAINING_SECONDS):
                        cut = bool(network_fault(exc))
                        if cut:
                            dead.add(host)
                            # 和图像模型同一个地址的，由断网等待管；本机的模型不歇。
                            if requests is not None and host and host != self._network_host:
                                self._reader_rest.failed(host)
                        if requests is not None and (not cut or "备用连接" in label):
                            requests.readers_spent.add(label)  # 可能已收费：等别的服务恢复时，不为这一页再问它
                        break
                    self._log("INFO", f"{log_prefix}{label}看图读字{reason}，重试一次……", visible=False)
            if rests:
                self._reader_rest.tried(host)  # 没等到结论（超时等）也算试过了；已有结论时什么都不做
        return "", last_failure

    def _tell_reading_failed(self: PdfImageTranslationRunner, failure: tuple[str, str] | None, log_prefix: str,
                             *, visible: bool = True) -> None:
        if failure is not None and not self._stop_event.is_set():
            fail_label, fail_reason = failure
            self._log("WARN", f"{log_prefix}{fail_label}看图读字未成功（{fail_reason}），已退回本地文字识别", visible=visible)

    def _hold_for_readers(self: PdfImageTranslationRunner, resting: set[str], requests: PageRequests) -> str:
        while self._network is not None:
            outcome = self._reader_rest.hold(
                resting, lambda: self._leaves_reading(requests) or self._network_down(), self._network.check)
            if outcome != LEFT or self._leaves_reading(requests):
                return outcome
            # 整个网络都断了：换成等网络，这段时间不算进读字等的 10 分钟。
            if self._wait_for_network(requests.page) != READY:
                return LEFT
        return LEFT

    def _preferred_reader_host(self: PdfImageTranslationRunner) -> str:
        return next(map(_reader_host, self._page_text_readers()), "")

    def _leaves_reading(self: PdfImageTranslationRunner, requests: PageRequests) -> bool:
        return self._stopping_page_attempts() or self._pause_event.is_set() or self._retry_withdrawn(requests.page)

    def _tell_reader_rests(self: PdfImageTranslationRunner, read_by: str) -> None:
        """每次断开只说一次，不逐页说；备用连接后来也断了，情况变了才再说一次。"""
        if read_by:
            kind, text = "other", "读字的连接断了，已改用设置里的另一个连接；恢复后自动用回来。"
        elif self._reader_rest.can_hold():
            kind, text = "none", "读字的连接断了，扫描页最多等它 10 分钟，之后先用本机识别的字；其他页照常翻译。"
        else:
            kind, text = "none", "读字的连接断了，扫描页先用本机识别的字，可能不够准；恢复后自动用回来。"
        if self._reader_rest.tell(kind):
            self._log("WARN", text)
            self._queue.put(StatusMsg(f"状态：{text}"))

    @staticmethod
    def _reader_refuses_images(exc: BaseException) -> bool:
        from core.image_input_check import looks_like_no_image_input
        from core.formats.pdf.pdf_review import PdfReviewModelUnavailableError

        return isinstance(exc, PdfReviewModelUnavailableError) or looks_like_no_image_input(exc)

    def _page_text_readers(self: PdfImageTranslationRunner) -> list[tuple[str, Any]]:
        """能看图读字的模型，按先后：文本翻译模型（一般便宜、量大）→ 统一与复核模型 → 这两个用途的备用连接。

        不支持看图的服务商、设置里测出「不能识别图片」的、这次任务里报过不收图的都跳过。"""
        with self._page_text_lock:
            if self._page_text_reader_configs is None:
                self._page_text_reader_configs = _reader_configs(self._settings)
            return [(label, config) for label, config in self._page_text_reader_configs
                    if label not in self._page_text_readers_off]

    def _page_text_component_ready(self: PdfImageTranslationRunner) -> bool:
        """读页面要用的 PyMuPDF（「PDF 处理组件」）能不能用。只查一次；没装时只取文字层。"""
        with self._page_text_lock:
            if self._page_text_component_ok is None:
                from core.formats.pdf.pdf_component import is_available

                self._page_text_component_ok = bool(is_available(refresh=False))
            return self._page_text_component_ok


def _reader_configs(settings: Any) -> list[tuple[str, Any]]:
    """两个用途的主连接在前，用户给它们设的备用连接在后：主连接读不成才用备用。

    某个用途的主连接是本地模型时，它的备用连接只用同在这台电脑上的，不把页面发到别处。
    不想用备用连接时，``entries`` 只留前两项。"""
    from core.image_input_check import IMAGE_INPUT_NO, IMAGE_INPUT_UNSEEN, image_input_verdict
    from core.model_roles import (
        ROLE_CLEANER,
        ROLE_TRANSLATION,
        list_effective_role_connections,
        provider_supports_capability,
        resolve_effective_model_config,
    )

    roles = ((ROLE_TRANSLATION, "文本翻译模型"), (ROLE_CLEANER, "统一与复核模型"))
    entries = [(role, label, "") for role, label in roles]
    entries += [(role, f"{label}备用连接 {number}", connection.id) for role, label in roles
                for number, connection in enumerate(
                    _pit.switchable_connections(
                        list_effective_role_connections(settings, role),
                        lambda conn: resolve_effective_model_config(
                            settings, role, connection_id=conn.id, check_capability=False),
                    )[1:], start=1)]
    configs: list[tuple[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for role, label, connection_id in entries:
        try:
            config = resolve_effective_model_config(settings, role, connection_id=connection_id)
        except Exception as exc:  # noqa: BLE001 - this connection is simply not available for reading
            logger.debug(f"[PDF] 看图读字：{label}的设置不可用：{exc!r}")
            continue
        mode = getattr(config, "mode", "cloud")
        if role == ROLE_CLEANER and mode != "cloud":
            continue
        if not config.model or not provider_supports_capability(config.provider, "vision_text"):
            continue
        if (mode == "cloud" and not config.api_key) or (connection_id and mode != "cloud"):
            continue
        if image_input_verdict(settings, config) in (IMAGE_INPUT_NO, IMAGE_INPUT_UNSEEN):
            continue
        # 地址留空和写全服务商默认地址是同一个；本机的地址照原样比。
        address = str(config.base_url or "")
        if mode == "cloud":
            address = normalize_cloud_base_url(config.provider, address)
        same = (address, str(config.model or ""), str(config.api_key or ""))
        if same in seen:
            # 审核模型跟随文本翻译模型时是同一个，不必再试一遍
            continue
        seen.add(same)
        configs.append((label, config))
    # 先读的那个在这台电脑上时，另一个用途的也一样：不接着发给别处的。
    return _pit.switchable_connections(configs, lambda entry: entry[1])


def _box_key(row: dict, text: str) -> tuple[str, str]:
    return str(row.get(text) or ""), repr(row.get("display_box"))


def _reader_host(reader: tuple[str, Any]) -> str:
    return urlsplit(service_url(reader[1])).netloc


import core.formats.pdf.pdf_image_translation as _pit  # noqa: E402  (mixin 读宿主模块的名字，与其它 mixin 相同)
