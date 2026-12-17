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


__all__ = ["PageKind"]
