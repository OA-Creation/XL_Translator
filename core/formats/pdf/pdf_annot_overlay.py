"""表单里填的内容和批注：画进双语对照版。

拼双语版时每页整页做成表单对象（Form XObject），只带页面内容，填进表单的字和批注
（它们挂在页面旁边，不算页面内容）会两边一起丢。这里把原文页在屏幕上看得见的那些
单独画成一层，盖到原文那半和译文那半上。原文件和单语译文都不改。

画法：原文页导进一份临时文档，删掉页面内容，只留批注，再让 pdfium 把批注压成页面内容。
单独成层，原文页本身的拼法不变；没有表单和批注的页不加这一层。

放不上去的一律记进 ``AnnotationGaps``，由任务日志、报告和「复核译文」写回时说出来：
- 译文页上没有原文的这些批注（转 Word 重新排过版、整页图像翻译、没有对应的译文页）：
  右边不盖，因为不知道该放在哪；
- pdfium 画不出来（文件里没存样子，又不是它会补画的种类），或挂在图层上（看不出图层
  开没开，画了可能露出关掉的内容）：两边都不画。
"""
from __future__ import annotations

import ctypes
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

# PDF 的批注标志：看不见（1）、隐藏（2）、屏幕上不显示（32）。
_UNSEEN_FLAGS = 1 | 2 | 32

Mark = tuple[int, int, int, int, int]


@dataclass
class AnnotationGaps:
    """双语版里没放上去的表单内容和批注，按原文页号（1 起）。"""

    left_only: list[int] = field(default_factory=list)   # 只在左边原文上
    missing: list[int] = field(default_factory=list)     # 两边都没画出来

    def notes(self) -> list[str]:
        notes = []
        if self.left_only:
            notes.append(f"双语对照版第 {_numbers(self.left_only)} 页：表单里填的内容或批注只在左边原文上显示，"
                         "右边译文上没有，请对照左边查看。")
        if self.missing:
            notes.append(f"双语对照版第 {_numbers(self.missing)} 页：有表单内容或批注没能画出来，请查看原文件。")
        return notes


def _numbers(pages: Iterable[int]) -> str:
    return "、".join(str(number) for number in sorted(set(pages)))


@dataclass
class PageAnnotations:
    """一页上看得见的表单和批注。"""

    keep: list[int] = field(default_factory=list)        # 能画的，按批注序号
    marks: set[Mark] = field(default_factory=set)        # 种类和位置：用来认译文页上是不是同一批
    has_fields: bool = False
    undrawn: bool = False                                # 有看得见但画不出来的


def visible_annotations(pdfium: Any, page: Any) -> PageAnnotations:
    """链接和弹出框本身不画出东西，不算；空着又没有样子的表单框也不算。"""
    raw = pdfium.raw
    found = PageAnnotations()
    for index in range(raw.FPDFPage_GetAnnotCount(page)):
        annot = raw.FPDFPage_GetAnnot(page, index)
        if not annot:
            continue
        try:
            subtype = raw.FPDFAnnot_GetSubtype(annot)
            if (subtype in (raw.FPDF_ANNOT_LINK, raw.FPDF_ANNOT_POPUP)
                    or raw.FPDFAnnot_GetFlags(annot) & _UNSEEN_FLAGS):
                continue
            is_field = subtype == raw.FPDF_ANNOT_WIDGET
            if is_field and not _has_appearance(raw, annot):
                if _has_value(raw, page, annot):
                    found.undrawn = True
                continue
            if raw.FPDFAnnot_HasKey(annot, b"OC"):
                found.undrawn = True
                continue
            rect = raw.FS_RECTF()
            raw.FPDFAnnot_GetRect(annot, rect)
            found.marks.add((subtype, round(rect.left), round(rect.bottom), round(rect.right), round(rect.top)))
            found.keep.append(index)
            found.has_fields = found.has_fields or is_field
        finally:
            raw.FPDFPage_CloseAnnot(annot)
    return found


def _has_appearance(raw: Any, annot: Any) -> bool:
    # 样子可以直接写在批注里，也可以引用另一个对象。
    return raw.FPDFAnnot_GetValueType(annot, b"AP") in (raw.FPDF_OBJECT_DICTIONARY, raw.FPDF_OBJECT_REFERENCE)


def _has_value(raw: Any, page: Any, annot: Any) -> bool:
    if raw.FPDFAnnot_HasKey(annot, b"V"):
        return True
    # 值可能写在上级字段里，要靠表单环境查；返回的长度含结尾的两个字节。
    return bool(page.formenv) and raw.FPDFAnnot_GetFormFieldValue(page.formenv, annot, None, 0) > 2


class AnnotationOverlays:
    """一份原文 PDF 的批注层。自己另开一份原文（表单环境会改内存里的页），不碰拼页用的那份。"""

    def __init__(self, pdfium: Any, source_pdf: Path) -> None:
        self._pdfium = pdfium
        self._doc = pdfium.PdfDocument(str(source_pdf))
        try:
            # 填了值但没带外观的表单，由表单环境按值补出来。要在打开任何一页之前。
            self._doc.init_forms()
        except Exception as exc:  # noqa: BLE001 - 存了外观的照样能画，没存的会记成没画出来。
            logger.warning(f"[PDF 双语] 表单环境没能打开：{exc!r}")

    def close(self) -> None:
        self._doc.close()

    def layer(self, index: int) -> tuple[Any | None, PageAnnotations]:
        """第 ``index`` 页的批注层：一份只有一页的临时文档（用完要关），没有可画的是 None。"""
        page = self._doc[index]
        try:
            found = visible_annotations(self._pdfium, page)
        finally:
            page.close()
        if not found.keep:
            return None, found
        layer = self._pdfium.PdfDocument.new()
        try:
            layer.import_pages(self._doc, pages=[index])
            self._flatten(layer, found)
        except BaseException:
            layer.close()
            raise
        return layer, found

    def _flatten(self, layer: Any, found: PageAnnotations) -> None:
        raw = self._pdfium.raw
        page = layer[0]
        try:
            # 从后往前删，序号不会错位。
            for annot_index in reversed(range(raw.FPDFPage_GetAnnotCount(page))):
                if annot_index not in found.keep and not raw.FPDFPage_RemoveAnnot(page, annot_index):
                    raise RuntimeError("不该显示的批注没能分开。")
            for object_index in reversed(range(raw.FPDFPage_CountObjects(page))):
                item = raw.FPDFPage_GetObject(page, object_index)
                if raw.FPDFPage_RemoveObject(page, item):
                    raw.FPDFPageObj_Destroy(item)
            page.gen_content()
            if self._without_appearance(page):
                # 压平只认存好的样子。高亮、下划线、方框这些没存样子的，pdfium 渲染一次就会补上。
                page.render(scale=0.05).close()
                found.undrawn = found.undrawn or self._without_appearance(page)
            if raw.FPDFPage_Flatten(page, raw.FLAT_NORMALDISPLAY) == raw.FLATTEN_FAIL:
                raise RuntimeError("表单和批注没能画进页面。")
        finally:
            page.close()

    def _without_appearance(self, page: Any) -> bool:
        raw = self._pdfium.raw
        for index in range(raw.FPDFPage_GetAnnotCount(page)):
            annot = raw.FPDFPage_GetAnnot(page, index)
            try:
                if raw.FPDFAnnot_GetSubtype(annot) != raw.FPDF_ANNOT_POPUP and not _has_appearance(raw, annot):
                    return True
            finally:
                raw.FPDFPage_CloseAnnot(annot)
        return False


def is_translated_image(pdfium: Any, page: Any) -> bool:
    """这一页译文是不是整页图像翻译出来的：只有一张铺满整页的图、没有批注。

    这种页的图是从带批注的原文页渲染、翻译的，再盖一层原文会压住译文。表单里填的内容不在图里。
    """
    raw = pdfium.raw
    if raw.FPDFPage_GetAnnotCount(page) or raw.FPDFPage_CountObjects(page) != 1:
        return False
    item = raw.FPDFPage_GetObject(page, 0)
    if raw.FPDFPageObj_GetType(item) != raw.FPDF_PAGEOBJ_IMAGE:
        return False
    left, bottom, right, top = (ctypes.c_float() for _ in range(4))
    raw.FPDFPageObj_GetBounds(item, left, bottom, right, top)
    width, height = page.get_size()
    return left.value <= 1 and bottom.value <= 1 and right.value >= width - 1 and top.value >= height - 1
