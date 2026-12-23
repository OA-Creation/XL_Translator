"""PDF 表单里填的内容（输入框、下拉框、按钮上的字）：和页面自己的字分开取。

表单的字画在表单框自己的外观里，不在页面内容里，原位替换擦不掉也写不进去。以前照样送去翻译、照样花钱，
译文页上还是原文。现在这些行带上 ``form_field``，要翻译的不送翻，列成「表单里填的内容没有翻译」；识别、看图读字、
「按要求重译」的前后文也不带它们。只用在原位替换：整页图像翻译会重画整页，表单里的字照常翻译。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .common import fitz


def has_form_fields(source: Path) -> bool:
    """单页 PDF ``source`` 上有没有表单框。"""
    with fitz.open(source) as doc:
        return any(kind == fitz.PDF_ANNOT_WIDGET for _xref, kind, _name in doc[0].annot_xrefs())


def without_form_fields(source: Path) -> Any:
    """单页 PDF ``source`` 的内存副本，去掉表单框，别的批注留着。"""
    return _keep_annotations(source, form=False)


def only_form_fields(source: Path) -> Any:
    """单页 PDF ``source`` 的内存副本，只留表单框。"""
    doc = _keep_annotations(source, form=True)
    doc.xref_set_key(doc.page_xref(0), "Contents", "null")
    return fitz.open("pdf", doc.tobytes())


def _keep_annotations(source: Path, *, form: bool) -> Any:
    with fitz.open(source) as original:
        doc = fitz.open("pdf", original.tobytes())
    kept = [xref for xref, kind, _name in doc[0].annot_xrefs() if (kind == fitz.PDF_ANNOT_WIDGET) == form]
    doc.xref_set_key(doc.page_xref(0), "Annots", "[" + " ".join(f"{xref} 0 R" for xref in kept) + "]")
    return fitz.open("pdf", doc.tobytes())
