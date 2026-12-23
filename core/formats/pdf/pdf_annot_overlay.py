"""表单里填的内容和批注：画进双语对照版。

拼双语版时每页整页做成表单对象（Form XObject），只带页面内容，填进表单的字和批注不算页面内容，
会两边一起丢。这里把原文页在屏幕上看得见的那些单独画成一层，盖到两边。原文件和单语译文都不改。

画法：原文页导进一份临时文档，删掉页面内容，只留批注，再让 pdfium 把批注压成页面内容。
没有表单和批注的页不加这一层。

放不上去的一律记进 ``AnnotationGaps``，由任务日志、报告和「复核译文」写回时说出来：
- 译文页上没有原文的这些批注（转 Word 重新排过版、整页图像翻译、没有对应的译文页）：
  右边不盖，因为不知道该放在哪；
- pdfium 画不出来（文件里没存样子，又不是它会补画的种类），或挂在图层上（看不出图层
  开没开，画了可能露出关掉的内容）：两边都不画。
"""
from __future__ import annotations

import ctypes
import io
import re
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_layers import has_layers, is_marked

# PDF 的批注标志：隐藏（2）、屏幕上不显示（32）。看不见（1）只对不认识的种类有用。
_UNKNOWN_UNSEEN, _UNSEEN_FLAGS = 1, 2 | 32
# 页面资源里挂在图层上的记号（只用来比多少）。
_ON_LAYER = re.compile(rb"/(?:OC|Properties)\b")

# 绘图指令里真的画出东西的，和其中画出字的（Do 是引用另一段，里面多半有字）。
_TEXT = re.compile(r"\bT[jJ]\b|\bDo\b|[)]\s*['\"]")
_PAINTS = re.compile(_TEXT.pattern + r"|(?<!\S)(?:[fFBbSs]\*?|sh)(?!\S)")

Mark = tuple[int, ...]


@dataclass
class AnnotationGaps:
    """双语版里没放上去的表单内容和批注，按原文页号（1 起）。"""

    left_only: list[int] = field(default_factory=list)   # 只在左边原文上
    missing: list[int] = field(default_factory=list)     # 两边都没画出来

    def notes(self) -> list[str]:
        notes = []
        if self.left_only:
            pages = "、".join(map(str, sorted(set(self.left_only))))
            notes.append(f"双语对照版第 {pages} 页：表单里填的内容或批注只在左边原文上显示，"
                         "右边译文上没有，请对照左边查看。")
        if self.missing:
            pages = "、".join(map(str, sorted(set(self.missing))))
            notes.append(f"双语对照版第 {pages} 页：有表单内容或批注没能画出来，请查看原文件。")
        return notes


@dataclass
class PageAnnotations:
    """一页上看得见的表单和批注。"""

    keep: list[int] = field(default_factory=list)        # 能画的，按批注序号
    marks: set[Mark] = field(default_factory=set)        # 种类、位置和页框：用来认译文页上是不是同一批
    has_fields: bool = False
    undrawn: bool = False                                # 有看得见但画不出来的


def visible_annotations(pdfium: Any, page: Any) -> PageAnnotations:
    """链接和弹出框本身不画出东西，不算；空着的表单框只记位置。"""
    raw = pdfium.raw
    found = PageAnnotations()
    # 转过、裁过的页，同一个位置落在别处：看得见的范围和方向也要相同。
    frame = (page.get_rotation(), *map(round, page.get_bbox()))
    for index in range(raw.FPDFPage_GetAnnotCount(page)):
        annot = raw.FPDFPage_GetAnnot(page, index)
        if not annot:
            continue
        try:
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
        finally:
            raw.FPDFPage_CloseAnnot(annot)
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


class AnnotationOverlays:
    """一份原文 PDF 的批注层。自己另开一份原文（表单环境会改内存里的页），不碰拼页用的那份。"""

    def __init__(self, pdfium: Any, source_pdf: Path) -> None:
        self._pdfium = pdfium
        self._doc = pdfium.PdfDocument(str(source_pdf))
        # 带记号的图层，拼完会把开关补回去（pdf_layers）；没有记号的看不出开没开，要避开。
        self._check_layers = has_layers(source_pdf) and not is_marked(source_pdf)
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
        if self._check_layers and self._uses_layers(index):
            found.undrawn = True
            return None, found
        layer = self._pdfium.PdfDocument.new()
        try:
            layer.import_pages(self._doc, pages=[index])
            self._flatten(layer, found)
        except BaseException:
            layer.close()
            raise
        return layer, found

    def _uses_layers(self, index: int) -> bool:
        """批注的样子里面有没有挂在图层上的内容：去掉批注以后，图层记号变少就是有。"""
        raw = self._pdfium.raw
        with closing(self._pdfium.PdfDocument.new()) as alone:
            alone.import_pages(self._doc, pages=[index])
            before = self._layer_marks(alone)
            with closing(alone[0]) as page:
                while raw.FPDFPage_GetAnnotCount(page) and raw.FPDFPage_RemoveAnnot(page, 0):
                    pass
            return before != self._layer_marks(alone)

    def _layer_marks(self, doc: Any) -> int:
        with closing(self._pdfium.PdfDocument.new()) as copy, io.BytesIO() as data:
            copy.import_pages(doc)   # 再拷一次，只带走还用得到的对象
            copy.save(data)   # 存出来的对象都不压缩
            return len(_ON_LAYER.findall(data.getvalue()))

    def _flatten(self, layer: Any, found: PageAnnotations) -> None:
        raw = self._pdfium.raw
        with closing(layer[0]) as page:
            # 从后往前删，序号不会错位。
            for annot_index in reversed(range(raw.FPDFPage_GetAnnotCount(page))):
                if annot_index not in found.keep and not raw.FPDFPage_RemoveAnnot(page, annot_index):
                    raise RuntimeError("不该显示的批注没能分开。")
            for annot_index in range(raw.FPDFPage_GetAnnotCount(page)):
                annot = raw.FPDFPage_GetAnnot(page, annot_index)   # 带「看不见」标志的，压平会跳过
                raw.FPDFAnnot_SetFlags(annot, raw.FPDFAnnot_GetFlags(annot) & ~_UNKNOWN_UNSEEN)
                raw.FPDFPage_CloseAnnot(annot)
            for object_index in reversed(range(raw.FPDFPage_CountObjects(page))):
                item = raw.FPDFPage_GetObject(page, object_index)
                if raw.FPDFPage_RemoveObject(page, item):
                    raw.FPDFPageObj_Destroy(item)
            page.gen_content()
            if self._has_blank(page):
                # 压平只认存好的样子。高亮、下划线、方框这些没存样子的，pdfium 渲染一次就会补上。
                page.render(scale=0.05).close()
                found.undrawn = found.undrawn or self._has_blank(page)
            if raw.FPDFPage_Flatten(page, raw.FLAT_NORMALDISPLAY) == raw.FLATTEN_FAIL:
                raise RuntimeError("表单和批注没能画进页面。")

    def _has_blank(self, page: Any) -> bool:
        raw = self._pdfium.raw
        annots = [raw.FPDFPage_GetAnnot(page, index) for index in range(raw.FPDFPage_GetAnnotCount(page))]
        try:
            return not all(_drawing(raw, annot) for annot in annots)
        finally:
            for annot in annots:
                raw.FPDFPage_CloseAnnot(annot)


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
