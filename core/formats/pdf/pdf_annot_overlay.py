"""表单里填的内容和批注：画进双语对照版。

拼双语版时每页整页做成表单对象（Form XObject），只带页面内容，填进表单的字和批注不算页面内容，
会两边一起丢。这里把原文页在屏幕上看得见的那些单独画成一层，盖到两边。原文件和单语译文都不改。

画法：原文页导进一份临时文档，只留批注，再让 pdfium 把批注压成页面内容。没有的页不加这一层。

放不上去的一律记进 ``AnnotationGaps``，由任务日志和报告说出来（软件重启后再写回的，只写任务日志）：
- 译文页上没有原文的这些批注（转 Word 重新排过版、整页图像翻译、没有译文页）：右边不盖；
- pdfium 画不出来（文件里没存样子，又不是它会补画的种类），或批注自己挂在图层上
  （压平后就不受图层管了）：两边都不画；
- 没装「PDF 处理组件」：看不准哪些批注在关着的图层上，整份都不画。旧版本翻的任务没记下当时装没装，也不画。
  装了组件的，关着的图层拼之前已经记了号，拼完会照样关上（``pdf_layers``）。
"""
from __future__ import annotations

import ctypes
import re
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

# 放在这里不放 pdf_navigation：软件启动时会加载这个文件，不能连带加载 pdfium
NAVIGATION_FAILED_NOTE = "原文的书签和链接没能带过来（没装「PDF 处理组件」时带不了），译文内容不受影响。"
# PDF 的批注标志：隐藏（2）、屏幕上不显示（32）。看不见（1）只对不认识的种类有用。
_UNKNOWN_UNSEEN, _UNSEEN_FLAGS = 1, 2 | 32

# 绘图指令里真的画出东西的（BI 是直接写在里面的图片；前后可以紧挨着分隔符），和其中画出字的（Do 是引用另一段，里面多半有字）。
_TEXT = re.compile(r"\bT[jJ]\b|\bDo\b|[)]\s*['\"]")
_PAINTS = re.compile(_TEXT.pattern + r"|(?<![^\s\])>])(?:[fFBbSs]\*?|sh|BI)(?![^\s/\[(<%])")


def load_pdfium() -> Any:
    """用到时才加载：软件启动时会加载这个文件。"""
    import pypdfium2

    return pypdfium2


@dataclass
class AnnotationGaps:
    """双语版里没放上去的表单内容和批注，按原文页号（1 起）。"""

    left_only: list[int] = field(default_factory=list)   # 只在左边原文上
    missing: list[int] = field(default_factory=list)     # 两边都没画出来
    withheld: bool = False                               # 没装组件或是旧任务，整份都没放
    navigation_lost: bool = False                        # 书签和链接没能带过来

    def notes(self) -> list[str]:
        notes = ["双语对照版可能缺少表单里填的内容和批注：没装「PDF 处理组件」，或任务是旧版本翻的，这些不会放进来。"
                 "原文里有的话，请查看原文件，或装好组件后重新翻译。"] if self.withheld else []
        left_only, missing = ("、".join(map(str, sorted(set(pages)))) for pages in (self.left_only, self.missing))
        if left_only:
            notes.append(f"双语对照版第 {left_only} 页：表单里填的内容或批注只在左边原文上显示，"
                         "右边译文上没有，请对照左边查看。")
        if missing:
            notes.append(f"双语对照版第 {missing} 页：有表单内容或批注没能画出来，请查看原文件。")
        if self.navigation_lost:
            notes.append(f"双语对照版：{NAVIGATION_FAILED_NOTE}")
        return notes


@dataclass
class PageAnnotations:
    keep: list[int] = field(default_factory=list)        # 能画的，按批注序号
    marks: set[tuple[int, ...]] = field(default_factory=set)        # 种类、位置和页框：用来认译文页上是不是同一批
    has_fields: bool = False
    undrawn: bool = False                                # 有看得见但画不出来的


def _annots(raw: Any, page: Any) -> Iterator[tuple[int, Any]]:
    for index in range(raw.FPDFPage_GetAnnotCount(page)):
        if annot := raw.FPDFPage_GetAnnot(page, index):
            try:
                yield index, annot
            finally:
                raw.FPDFPage_CloseAnnot(annot)


def visible_annotations(pdfium: Any, page: Any) -> PageAnnotations:
    """链接和弹出框本身不画出东西，不算；空着的表单框只记位置。"""
    raw = pdfium.raw
    found = PageAnnotations()
    # 转过、裁过的页，同一个位置落在别处：看得见的范围和方向也要相同。
    frame = (page.get_rotation(), *map(round, page.get_bbox()))
    for index, annot in _annots(raw, page):
        subtype = raw.FPDFAnnot_GetSubtype(annot)
        unseen = _UNSEEN_FLAGS | (_UNKNOWN_UNSEEN if subtype == raw.FPDF_ANNOT_UNKNOWN else 0)
        if subtype in (raw.FPDF_ANNOT_LINK, raw.FPDF_ANNOT_POPUP) or raw.FPDFAnnot_GetFlags(annot) & unseen:
            continue
        # 先记下它在哪，再看画不画得出：原文开了表单环境会补样子，译文没开，记号要对得上。
        rect = raw.FS_RECTF()
        raw.FPDFAnnot_GetRect(annot, rect)
        found.marks.add((subtype, *map(round, (rect.left, rect.bottom, rect.right, rect.top)), *frame))
        if raw.FPDFAnnot_HasKey(annot, b"OC"):
            found.undrawn = True
            continue
        if subtype == raw.FPDF_ANNOT_WIDGET:
            drawing = _drawing(raw, annot)
            found.undrawn = found.undrawn or _value_not_drawn(raw, page, annot, drawing)
            if not _PAINTS.search(drawing):
                continue
            found.has_fields = True
        found.keep.append(index)
    return found


def _drawing(raw: Any, annot: Any) -> str:
    """批注存好的样子（绘图指令）；没存、存的是空的，都是空串。"""
    size = raw.FPDFAnnot_GetAP(annot, raw.FPDF_ANNOT_APPEARANCEMODE_NORMAL, None, 0)
    buffer = ctypes.create_string_buffer(size + 2)
    raw.FPDFAnnot_GetAP(annot, raw.FPDF_ANNOT_APPEARANCEMODE_NORMAL,
                        ctypes.cast(buffer, ctypes.POINTER(raw.FPDF_WCHAR)), size)
    return buffer.raw[:size].decode("utf-16-le", "replace").rstrip("\0")


def _value_not_drawn(raw: Any, page: Any, annot: Any, drawing: str) -> bool:
    """填了值，样子里却没有它。看不见的签名不算。"""
    kind = raw.FPDFAnnot_GetFormFieldType(page.formenv, annot) if page.formenv else raw.FPDF_FORMFIELD_UNKNOWN
    if kind == raw.FPDF_FORMFIELD_UNKNOWN:
        return raw.FPDFAnnot_HasKey(annot, b"V") and not drawing
    if kind in (raw.FPDF_FORMFIELD_CHECKBOX, raw.FPDF_FORMFIELD_RADIOBUTTON):
        if drawing:   # 没写现在是哪一种（AS）的，压平时会被跳过。
            return raw.FPDFAnnot_GetValueType(annot, b"AS") != raw.FPDF_OBJECT_NAME
        return bool(raw.FPDFAnnot_IsChecked(page.formenv, annot))
    # 值可能写在上级字段里，要靠表单环境查；返回的长度含结尾的两个字节。
    return (kind in (raw.FPDF_FORMFIELD_TEXTFIELD, raw.FPDF_FORMFIELD_COMBOBOX, raw.FPDF_FORMFIELD_LISTBOX)
            and raw.FPDFAnnot_GetFormFieldValue(page.formenv, annot, None, 0) > 2 and not _TEXT.search(drawing))


def pages_with_comments(source_pdf: Path, page_numbers: list[int]) -> list[int]:
    """``page_numbers``（1 起）里有批注（便笺、高亮、图章等）的页。链接、弹出框、表单框和隐藏的不算；读不了的当没有。"""
    if not page_numbers:
        return []
    pdfium = load_pdfium()
    raw = pdfium.raw
    other = (raw.FPDF_ANNOT_UNKNOWN, raw.FPDF_ANNOT_LINK, raw.FPDF_ANNOT_POPUP, raw.FPDF_ANNOT_WIDGET)
    found = []
    try:
        with closing(pdfium.PdfDocument(str(source_pdf))) as doc:
            for number in page_numbers:
                with closing(doc[number - 1]) as page:
                    if any([raw.FPDFAnnot_GetSubtype(annot) not in other
                            and not raw.FPDFAnnot_GetFlags(annot) & _UNSEEN_FLAGS for _index, annot in _annots(raw, page)]):
                        found.append(number)
    except Exception as exc:  # noqa: BLE001 - 只少一行说明，译文照常交付。
        logger.warning(f"[PDF] 查不了原文页上的批注：{exc!r}")
    return found


def drawn_pages(record: Any) -> list[int] | None:
    """译文是整页图像翻译的页（1 起），占位页不算。原文副本不是装着组件处理的，或旧记录里没写，是 None。"""
    if not record.annotations_readable:
        return None
    return [page.page_number for page in record.pages
            if page.translated_image_path and not (page.placeholder or page.skipped_oversize)
            and "done" not in (page.word_status, page.babeldoc_status, page.inplace_status)]


class AnnotationOverlays:
    """一份原文 PDF 的批注层。自己另开一份原文（表单环境会改内存里的页），不碰拼页用的那份。"""

    def __init__(self, pdfium: Any, source_pdf: Path) -> None:
        self._pdfium, self._doc = pdfium, pdfium.PdfDocument(str(source_pdf))
        try:
            # 填了值但没带外观的表单，由表单环境按值补出来。要在打开任何一页之前。
            self._doc.init_forms()
        except Exception as exc:  # noqa: BLE001 - 存了外观的照样能画，没存的会记成没画出来。
            logger.warning(f"[PDF 双语] 表单环境没能打开：{exc!r}")

    def close(self) -> None:
        self._doc.close()

    def layer(self, index: int) -> tuple[Any | None, PageAnnotations]:
        """第 ``index`` 页的批注层：一份只有一页的临时文档（用完要关），没有可画的是 None。"""
        with closing(self._doc[index]) as page:
            found = visible_annotations(self._pdfium, page)
        if not found.keep:
            return None, found
        layer = self._pdfium.PdfDocument.new()
        try:
            self._flatten(layer, index, found)
        except BaseException:
            layer.close()
            raise
        return layer, found

    def _flatten(self, layer: Any, index: int, found: PageAnnotations) -> None:
        raw = self._pdfium.raw
        layer.import_pages(self._doc, pages=[index])
        with closing(self._doc[index]) as original, closing(layer[0]) as page:
            total = raw.FPDFPage_GetAnnotCount(original)
            if raw.FPDFPage_GetAnnotCount(page) != total:   # 批注列表里有坏引用时，pdfium 拷页会整个丢掉
                raise RuntimeError("批注没能跟着页面拷过来。")
            for annot_index in reversed(range(total)):   # 从后往前删，序号不会错位
                if annot_index not in found.keep and not raw.FPDFPage_RemoveAnnot(page, annot_index):
                    raise RuntimeError("不该显示的批注没能分开。")
            for _index, annot in _annots(raw, page):   # 带「看不见」标志的，压平会跳过
                raw.FPDFAnnot_SetFlags(annot, raw.FPDFAnnot_GetFlags(annot) & ~_UNKNOWN_UNSEEN)
            for item in list(page.get_objects(max_depth=1)):
                page.remove_obj(item)
            page.gen_content()
            if self._has_blank(page):
                # 压平只认存好的样子。高亮、下划线、方框这些没存样子的，pdfium 渲染一次就会补上。
                page.render(scale=0.05).close()
                found.undrawn = found.undrawn or self._has_blank(page)
            if raw.FPDFPage_Flatten(page, raw.FLAT_NORMALDISPLAY) != raw.FLATTEN_SUCCESS:
                raise RuntimeError("表单和批注没能画进页面。")

    def _has_blank(self, page: Any) -> bool:
        return not all([_drawing(self._pdfium.raw, annot) for _index, annot in _annots(self._pdfium.raw, page)])
