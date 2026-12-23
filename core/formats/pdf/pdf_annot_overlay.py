"""表单里填的内容和批注：画进双语对照版，和送给图像模型的页图。

拼双语版时每页整页做成表单对象（Form XObject），只带页面内容，填进表单的字和批注
（它们挂在页面旁边，不算页面内容）会两边一起丢。这里把原文页上看得见、打印得出来的那些
单独画成一层，盖到原文那半和译文那半上。原文件和单语译文都不改。

画法：原文页导进一份临时文档，删掉页面内容，只留批注，再让 pdfium 把批注压成页面内容。
单独成层，原文页本身的拼法不变；没有表单和批注的页完全不走这里。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

# 按 PDF 的批注标志：看不见（1）、隐藏（2）、屏幕上不显示（32）的不画；不打印的也不画。
_UNSEEN_FLAGS = 1 | 2 | 32
_PRINT_FLAG = 4


class AnnotationOverlays:
    """一份原文 PDF 的批注层。自己另开一份原文（表单环境会改内存里的页），不碰拼页用的那份。"""

    def __init__(self, pdfium: Any, source_pdf: Path) -> None:
        self._pdfium = pdfium
        self._doc = pdfium.PdfDocument(str(source_pdf))
        try:
            # 填了值但没带外观的表单，由表单环境按值补出来。要在打开任何一页之前。
            self._doc.init_forms()
        except BaseException:
            self._doc.close()
            raise

    def close(self) -> None:
        self._doc.close()

    def _wanted(self, page: Any) -> tuple[list[int], int]:
        """要画的批注序号和批注总数。链接和弹出框本身不画出东西。"""
        raw = self._pdfium.raw
        total = raw.FPDFPage_GetAnnotCount(page)
        keep: list[int] = []
        for index in range(total):
            annot = raw.FPDFPage_GetAnnot(page, index)
            if not annot:
                continue
            try:
                subtype = raw.FPDFAnnot_GetSubtype(annot)
                flags = raw.FPDFAnnot_GetFlags(annot)
            finally:
                raw.FPDFPage_CloseAnnot(annot)
            if subtype in (raw.FPDF_ANNOT_LINK, raw.FPDF_ANNOT_POPUP):
                continue
            if flags & _UNSEEN_FLAGS or not flags & _PRINT_FLAG:
                continue
            keep.append(index)
        return keep, total

    def has_any(self, index: int) -> bool:
        page = self._doc[index]
        try:
            return bool(self._wanted(page)[0])
        finally:
            page.close()

    def render_with_fields(self, index: int, scale: float) -> Any | None:
        """第 ``index`` 页连表单内容一起渲染成图（送给图像模型）；没有要画的表单返回 None。

        批注本来就会画进图里，这里不动它们；只把不该露出来的表单先在内存里这一页上藏起来。
        """
        raw = self._pdfium.raw
        page = self._doc[index]
        try:
            wanted, total = self._wanted(page)
            fields: list[int] = []
            others: list[int] = []
            for annot_index in range(total):
                annot = raw.FPDFPage_GetAnnot(page, annot_index)
                if not annot:
                    continue
                try:
                    if raw.FPDFAnnot_GetSubtype(annot) == raw.FPDF_ANNOT_WIDGET:
                        (fields if annot_index in wanted else others).append(annot_index)
                finally:
                    raw.FPDFPage_CloseAnnot(annot)
            if not fields:
                return None
            for annot_index in reversed(others):
                annot = raw.FPDFPage_GetAnnot(page, annot_index)
                try:
                    # 标成隐藏（从页上删掉没用：表单层照样画它）。
                    if not raw.FPDFAnnot_SetFlags(annot, raw.FPDF_ANNOT_FLAG_HIDDEN):
                        raise RuntimeError(f"第 {index + 1} 页不该显示的表单没能藏起来。")
                finally:
                    raw.FPDFPage_CloseAnnot(annot)
            bitmap = page.render(scale=scale, rev_byteorder=True)
            try:
                return bitmap.to_pil().copy()
            finally:
                bitmap.close()
        finally:
            page.close()

    def layer(self, index: int) -> Any | None:
        """第 ``index`` 页的批注层：一份只有一页的临时文档（用完要关）；没有可画的返回 None。"""
        raw = self._pdfium.raw
        page = self._doc[index]
        try:
            keep, total = self._wanted(page)
            if not keep:
                return None
            layer = self._pdfium.PdfDocument.new()
            try:
                layer.import_pages(self._doc, pages=[index])
                copy = layer[0]
                try:
                    # 从后往前删，序号不会错位。
                    for annot_index in reversed(range(total)):
                        if annot_index not in keep and not raw.FPDFPage_RemoveAnnot(copy, annot_index):
                            raise RuntimeError(f"第 {index + 1} 页的批注没能分开。")
                    for object_index in reversed(range(raw.FPDFPage_CountObjects(copy))):
                        item = raw.FPDFPage_GetObject(copy, object_index)
                        if raw.FPDFPage_RemoveObject(copy, item):
                            raw.FPDFPageObj_Destroy(item)
                    copy.gen_content()
                    if raw.FPDFPage_Flatten(copy, raw.FLAT_NORMALDISPLAY) == raw.FLATTEN_FAIL:
                        raise RuntimeError(f"第 {index + 1} 页的表单和批注没能画进页面。")
                finally:
                    copy.close()
            except BaseException:
                layer.close()
                raise
            return layer
        finally:
            page.close()


def baked_into_image(pdfium: Any, translated_doc: Any, index: int) -> bool:
    """这一页译文是不是整页图像翻译出来的：只有一张图、没有批注。

    这种页的图是从带批注和表单内容的原文页渲染、翻译的，再盖一层原文会压住译文。
    """
    raw = pdfium.raw
    page = translated_doc[index]
    try:
        if raw.FPDFPage_GetAnnotCount(page) or raw.FPDFPage_CountObjects(page) != 1:
            return False
        return raw.FPDFPageObj_GetType(raw.FPDFPage_GetObject(page, 0)) == raw.FPDF_PAGEOBJ_IMAGE
    finally:
        page.close()
