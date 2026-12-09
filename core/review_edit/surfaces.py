"""哪些类型的任务能「复核译文」。

- Word、Excel、扩展格式（PPT、字幕、文本和用户装的扩展）走通用录制与通用写回
  （``uses_generic_review_recorder``）；
- CAD 的对照表（``core.cad_review``）并进同一套复核页面接口；
- PDF 原位替换与截图原位页走专用 PDF 台账（``core.review_edit.pdf_ledger``）与无模型
  局部页重渲染写回（``core.review_edit.pdf_rewrite``）；PDF 图像翻译页的字画在图片里，
  不进入文字复核台账，纯图像 PDF 任务不会开放「复核译文」入口。
"""

from __future__ import annotations

#: 走通用录制与通用写回的类型。
GENERIC_SURFACES = frozenset({"word", "excel"})
#: 走专用 PDF 台账与无模型局部页写回的类型。
PDF_SURFACES = frozenset({"pdf"})


def uses_generic_review_recorder(surface: str) -> bool:
    """该任务类型是否挂载通用 ``ReviewRecorder``（Word / Excel / 扩展格式）。"""
    value = str(surface or "")
    return value in GENERIC_SURFACES or value.startswith("ext:")


def review_edit_supported(surface: str) -> bool:
    """该任务类型是否支持经由 ``ReviewEditService`` 复核译文。"""
    value = str(surface or "")
    return uses_generic_review_recorder(value) or value in PDF_SURFACES
