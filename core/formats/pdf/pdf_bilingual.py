"""PDF 双语对照输出：原文页和译文页并排拼成一页（maple 2026-12-12）。

在最终装配之后做，只读两份成品：复制到输出目录的源 PDF，和刚装配好的译文 PDF。
所以和每页走的是哪种翻译方式（原位替换、段落重排、转 Word、整页图像翻译、大幅面原样）
无关，也不依赖 BabelDOC 自带的双语功能。

拼法：每页左边是原文、右边是译文，两边各自整页作为矢量表单对象（Form XObject）放进去，
不栅格化，文字仍可选可搜。表单里填的内容和批注不在页面内容里，另画一层盖到两边
（见 ``pdf_annot_overlay``）。pdfium 的 ``FPDF_NewXObjectFromPage`` 已经按页面的旋转和裁切框
把内容摆到 ``[0, 宽] x [0, 高]``（宽高是显示尺寸），这里只需缩放和平移。

两边高度对齐到同一个高度（取原文页的显示高度），译文页尺寸不同时（转 Word 回来的 A4 页）
等比缩放到这个高度。转 Word 的段可能页数和原文不同，多出来的一边留白，页序不乱。
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import closing
from itertools import zip_longest
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf import pdf_component
from core.formats.pdf.pdf_annot_overlay import AnnotationGaps, AnnotationOverlays, load_pdfium, visible_annotations
from core.formats.pdf.pdf_shared_objects import merge_identical_objects

# 文件名里的变体后缀，和「压缩」同一个位置：原文名_语言_双语.pdf
BILINGUAL_VARIANT_LABEL = "双语"  # i18n-ignore 文件名后缀，和「压缩」一致不随界面语言变

# 两半之间留的空白（pt），中间画一条浅灰分隔线，审图时一眼分得清左右。
GUTTER_PT = 18.0
DIVIDER_GRAY = 200
DIVIDER_WIDTH_PT = 0.75

# 每拼几页换一份新的临时文档，拼好整块导入成品（maple 2026-12-14 同意，输出字节会变、渲染不变）。
# pdfium 把一页做成表单对象时要复制它用到的字体、图片；往同一份越来越大的文档里一直加，
# 每页越来越慢（200 页 69 s，页数翻倍约慢三倍）。每页放进一份新文档再整块导入，
# 每页的耗时不随页数变（200 页约 8 s）；实测一块 1 页最快，块越大越慢。
PAGES_PER_BLOCK = 1

PagePair = tuple[int | None, int | None]

#: 双语版一个书签里「译文 / 原文」最多这么宽（汉字算 2）：阅读器的书签栏再宽就看不全，只写译文。
TITLE_WIDTH = 40
_NUMBER = re.compile(
    r"(?:\(?(?:\d+|[A-Za-z]|[IVXLC]+|[ivxlc]+)(?:[.\-]\d+)*[.):、]|\d+(?:[.\-]\d+)*|[A-Z](?:[.\-]\d+)+)\s+(?=\S)")


def split_number(title: str) -> tuple[str, str]:
    """标题前面的编号（连同空格）和后面的文字。"""
    match = _NUMBER.match(title)
    return (title[:match.end()], title[match.end():]) if match else ("", title)


def bilingual_titles(titles: Mapping[str, str]) -> dict[str, str]:
    """双语版的书签标题：「译文 / 原文」，两边相同的编号只写一次；太宽时只写译文。"""
    both = {}
    for source, translation in titles.items():
        plain = " ".join(source.split())
        number, rest = split_number(plain)
        joined = f"{translation} / {rest if translation.startswith(number) else plain}"
        wide = sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in joined) > TITLE_WIDTH
        both[source] = translation if wide or " ".join(translation.split()) == plain else joined
    return both


def bilingual_page_pairs(
    pages: Iterable[Any],
    page_output_indices: Mapping[int, int],
    segment_output_ranges: Mapping[int, tuple[int, int]] | None = None,
) -> list[PagePair]:
    """按原文页序列出「原文第几页（0 起） ↔ 译文第几页（0 起）」。

    ``pages`` 是文件记录里的页（要有 ``page_number``，转 Word 段的页还要有
    ``word_status`` / ``word_segment``）。``page_output_indices`` 和
    ``segment_output_ranges`` 来自装配：前者是一页对一页的页，后者是转 Word 段
    在译文里占的起始页和页数。段内原文页和译文页按顺序一一配对，多出来的一边为 None。
    """
    segment_output_ranges = dict(segment_output_ranges or {})
    pairs: list[PagePair] = []
    done_segments: set[int] = set()
    ordered = sorted(pages, key=lambda item: int(getattr(item, "page_number", 0) or 0))
    for page in ordered:
        page_number = int(getattr(page, "page_number", 0) or 0)
        if page_number <= 0:
            continue
        segment = getattr(page, "word_segment", None)
        if (
            getattr(page, "word_status", "") == "done"
            and segment is not None
            and int(segment) in segment_output_ranges
        ):
            segment = int(segment)
            if segment in done_segments:
                continue
            done_segments.add(segment)
            source_numbers = sorted(
                int(getattr(item, "page_number", 0) or 0)
                for item in ordered
                if getattr(item, "word_status", "") == "done"
                and getattr(item, "word_segment", None) is not None
                and int(getattr(item, "word_segment")) == segment
            )
            start, count = segment_output_ranges[segment]
            outputs = list(range(int(start), int(start) + int(count)))
            for source_number, output_index in zip_longest(source_numbers, outputs):
                pairs.append(
                    (
                        None if source_number is None else source_number - 1,
                        output_index,
                    )
                )
            continue
        output_index = page_output_indices.get(page_number)
        if output_index is None:
            # 装配没给这一页出译文页（不应发生）：原文照放，右边留白，页序不乱。
            logger.debug(f"[PDF 双语] 第 {page_number} 页没有对应的译文页，右侧留白")
            pairs.append((page_number - 1, None))
            continue
        pairs.append((page_number - 1, int(output_index)))
    return pairs


def _display_size(doc: Any, index: int | None) -> tuple[float, float] | None:
    if index is None:
        return None
    # 按页号取显示尺寸（已按旋转、裁切框算好，和打开页面再取一样），不用加载整页：
    # 加载一页会解析它用到的字体，大字体的译文页每页要十几毫秒。
    width, height = doc.get_page_size(index)
    width, height = float(width), float(height)
    if width <= 0 or height <= 0:
        return None
    return width, height


def _place_page(pdfium: Any, out_doc: Any, out_page: Any, src_doc: Any, index: int,
                *, scale: float, left: float, bottom: float) -> None:
    xobject = src_doc.page_as_xobject(index, out_doc)
    page_object = xobject.as_pageobject()
    matrix = pdfium.PdfMatrix().scale(scale, scale).translate(left, bottom)
    page_object.transform(matrix)
    out_page.insert_obj(page_object)
    # 表单对象已经挂到新页上；包装对象挂在原文档下，先关掉，免得关文档时顺序打架。
    xobject.close()


def _draw_divider(pdfium: Any, out_page: Any, x: float, height: float) -> None:
    raw = pdfium.raw
    path = raw.FPDFPageObj_CreateNewPath(x, 0.0)
    raw.FPDFPath_LineTo(path, x, height)
    raw.FPDFPageObj_SetStrokeColor(path, DIVIDER_GRAY, DIVIDER_GRAY, DIVIDER_GRAY, 255)
    raw.FPDFPageObj_SetStrokeWidth(path, DIVIDER_WIDTH_PT)
    raw.FPDFPath_SetDrawMode(path, raw.FPDF_FILLMODE_NONE, True)
    raw.FPDFPage_InsertObject(out_page, path)


def _place_annotations(pdfium: Any, overlays: AnnotationOverlays, block_doc: Any, out_page: Any, source_index: int,
                       translated_doc: Any, translated_index: int | None, *,
                       scale: float, right_left: float, drawn: bool, gaps: AnnotationGaps) -> None:
    """原文页的表单和批注盖到两边；放不上去的记进 ``gaps``，不影响页面本身。"""
    layer = None
    left_done = right_done = False
    try:
        layer, found = overlays.layer(source_index)
        if found.undrawn:
            gaps.missing.append(source_index + 1)
        if layer is None:
            return
        _place_page(pdfium, block_doc, out_page, layer, 0, scale=scale, left=0.0, bottom=0.0)
        left_done = True
        if translated_index is not None:
            with closing(translated_doc[translated_index]) as page:
                # 译文页上还带着原文的批注，说明它是在原文页上改的，位置对得上。别的页（转 Word
                # 重新排过版的）不猜位置。
                same_page = bool(found.marks & visible_annotations(pdfium, page).marks)
            if same_page:
                _place_page(pdfium, block_doc, out_page, layer, 0, scale=scale, left=right_left, bottom=0.0)
            # 整页图像翻译的图里已经有批注，没有表单里填的内容。
            right_done = same_page or (drawn and not found.has_fields)
        if not right_done:
            gaps.left_only.append(source_index + 1)
    except Exception as exc:  # noqa: BLE001 - 这一页照样有原文和译文，只少了批注，要说出来。
        logger.warning(f"[PDF 双语] 第 {source_index + 1} 页的表单和批注没能画上：{exc!r}")
        (gaps.left_only if left_done else gaps.missing).append(source_index + 1)
    finally:
        if layer is not None:
            layer.close()


def build_side_by_side_pdf(
    source_pdf: Path,
    translated_pdf: Path,
    pairs: Sequence[PagePair],
    output_pdf: Path,
    *,
    replace: Callable[[Path, Path], None] = os.replace,
    gaps: AnnotationGaps | None = None,
    drawn_pages: Collection[int] | None = None,
    titles: Mapping[str, str] | None = None,
) -> int:
    """把 ``pairs`` 里的每一对拼成一页写到 ``output_pdf``，返回页数。

    没放上去的表单内容和批注记进 ``gaps``，调用方要告诉用户。
    ``drawn_pages`` 见 ``pdf_annot_overlay.drawn_pages``；是 None 时不放表单和批注。
    ``titles``：原文书签的标题 → 译文；写成什么样见 ``bilingual_titles``。

    先写同目录的临时文件，整份写成了再用 ``replace`` 原子替换：拼到一半出错时，上一份双语版原样留着。
    """
    from core.formats.pdf.pdf_navigation import Placement, carry  # 它要用 pdfium，启动时不能加载

    pdfium = load_pdfium()
    if not pairs:
        raise ValueError("没有可拼接的页面。")
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    temp_pdf = output_pdf.with_name(f".{output_pdf.name}.building")
    source_doc = pdfium.PdfDocument(str(source_pdf))
    translated_doc = pdfium.PdfDocument(str(translated_pdf))
    out_doc = pdfium.PdfDocument.new()
    overlays: AnnotationOverlays | None = None
    gaps = AnnotationGaps() if gaps is None else gaps
    block_doc: Any = None
    block_pages = 0
    page_count = 0
    lefts: list[Placement] = []
    rights: list[Placement] = []

    def flush_block() -> None:
        # 一块拼好后整块导入成品：导入一次只是挂上对象，几乎不花时间。
        nonlocal block_doc, block_pages
        if block_doc is None:
            return
        try:
            if block_pages:
                out_doc.import_pages(block_doc)
        finally:
            block_doc.close()
            block_doc = None
            block_pages = 0

    try:
        gaps.withheld = drawn_pages is None or not pdf_component.is_available()
        overlays = None if gaps.withheld else AnnotationOverlays(pdfium, source_pdf)
        source_total = len(source_doc)
        translated_total = len(translated_doc)
        for source_index, translated_index in pairs:
            if source_index is not None and not 0 <= source_index < source_total:
                raise ValueError(f"原文没有第 {source_index + 1} 页。")
            if translated_index is not None and not 0 <= translated_index < translated_total:
                raise ValueError(f"译文没有第 {translated_index + 1} 页。")
            source_size = _display_size(source_doc, source_index)
            translated_size = _display_size(translated_doc, translated_index)
            if source_size is None and translated_size is None:
                continue
            # 两半等高：以原文页为准；只有一边时用那一边的尺寸，空出的那半照它的宽度留白。
            reference = source_size or translated_size
            assert reference is not None
            height = reference[1]
            left_width = source_size[0] * height / source_size[1] if source_size else reference[0]
            right_width = (
                translated_size[0] * height / translated_size[1] if translated_size else reference[0]
            )
            page_width = left_width + GUTTER_PT + right_width
            if source_size is not None and source_index is not None:
                lefts.append(Placement(source_index, page_count, (0.0, 0.0, left_width / page_width, 1.0)))
            if translated_size is not None and translated_index is not None:
                rights.append(Placement(translated_index, page_count, (1 - right_width / page_width, 0.0, 1.0, 1.0)))
            if block_doc is None:
                block_doc = pdfium.PdfDocument.new()
            out_page = block_doc.new_page(page_width, height)
            try:
                if source_size is not None and source_index is not None:
                    _place_page(
                        pdfium, block_doc, out_page, source_doc, source_index,
                        scale=height / source_size[1], left=0.0, bottom=0.0,
                    )
                if translated_size is not None and translated_index is not None:
                    _place_page(
                        pdfium, block_doc, out_page, translated_doc, translated_index,
                        scale=height / translated_size[1], left=left_width + GUTTER_PT, bottom=0.0,
                    )
                if overlays and drawn_pages is not None and source_size is not None and source_index is not None:
                    _place_annotations(pdfium, overlays, block_doc, out_page, source_index,
                                       translated_doc, translated_index if translated_size else None,
                                       scale=height / source_size[1], right_left=left_width + GUTTER_PT,
                                       drawn=source_index + 1 in drawn_pages, gaps=gaps)
                _draw_divider(pdfium, out_page, left_width + GUTTER_PT / 2, height)
                out_page.gen_content()
            finally:
                out_page.close()
            block_pages += 1
            page_count += 1
            if block_pages >= PAGES_PER_BLOCK:
                flush_block()
        flush_block()
        if page_count == 0:
            raise ValueError("没有可拼接的页面。")
        out_doc.save(str(temp_pdf))
    except BaseException:
        try:
            temp_pdf.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug(f"[PDF 双语] 清理未完成的临时文件失败：{temp_pdf}：{exc!r}")
        raise
    finally:
        # 先关拼到一半的块和两份来源（它们名下挂着指向新文档的表单对象），最后关成品。
        if block_doc is not None:
            block_doc.close()
        if overlays is not None:
            overlays.close()
        translated_doc.close()
        source_doc.close()
        out_doc.close()
    # 两边各自带着字体，同一份原文的页反复引用同一套字体：合并相同对象，体积不翻倍。
    try:
        merge_identical_objects(temp_pdf)
    except Exception as exc:  # noqa: BLE001 - 合并只为省体积，失败不影响结果。
        logger.debug(f"[PDF 双语] 合并相同对象失败，保留未合并版：{exc!r}")
    # 书签照原文的：旧任务的译文 PDF 里可能只有复核说明页的书签
    gaps.navigation_lost = not carry(temp_pdf, [(source_pdf, lefts), (translated_pdf, rights)], bilingual_titles(titles or {}))
    try:
        replace(temp_pdf, output_pdf)
    except BaseException:
        temp_pdf.unlink(missing_ok=True)
        raise
    return page_count
