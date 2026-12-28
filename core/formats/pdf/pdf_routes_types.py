"""Shared PDF page classification data types (leaf module to avoid import cycles)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PageKind:
    page_number: int
    kind: str
    oversized: bool
    words: int = 0
    vector_items: int = 0
    slanted_items: int = 0
    # 文字页里「整页大图上叠着表格线」的页：不转 Word（见 core.pdf_routes._IMAGE_GRID_MIN_AREA）。
    image_grid: bool = False
    # 正文行占页面的比例（见 core.pdf_routes._PROSE_MIN_SHARE）；有字、放得进 Word 的页都算
    # （PyMuPDF 判断时；pdfium 那边只在线条密到够判图纸时算）。
    prose_share: float = 0.0
    # 版式页：成段的正文很少（幻灯片、宣传页、封面），见 core.pdf_routes._LAYOUT_MAX_PROSE。
    # 只在用 PyMuPDF 判断时才标；按页自动选择译成中日韩时这类页先原位替换（page_route）。
    layout: bool = False
    # 伪乱码文本层（缺失 ToUnicode / PUA / 控制符乱码，Item 103 A-04）：静默降级为扫描/OCR 路线。
    garbled_text_layer: bool = False
    garbled_reason: str = ""
    # 看得见的字多半画成了曲线、文字层只有一小条（core.formats.pdf.pdf_outlined_text）：按图纸处理并识别文字；
    # 或是版式页（layout）上另有几行画成了曲线：还是版式页，原位替换时识别文字。
    # 只在用 PyMuPDF 判断时才标（原位替换和识别都要用「PDF 处理组件」）。
    outlined_text: bool = False


__all__ = ["PageKind"]
