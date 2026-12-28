"""画出来的几版都不是整页（只有一角、几乎空白、标题或图没了）：不采用，这一页算翻译失败，PDF 里先放原文。

maple 2026-12-28 看图定的。只管 PDF 的页：图片文件没有别的页要顾，照旧交出最好的一版、标「待复核」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from core.formats.pdf.pdf_page_check_notes import model_checked

INCOMPLETE_PAGE_ERROR = "画出来的图不完整，没有采用。PDF 里这一页先放原文。"
RETRY_KEPT_ERROR = "本页未能重新生成，已保留上一版。"
_BANNER_TEXT = "未翻译（第 {0} 页）  ·  Not translated"
_BANNER_SHARE = 0.03
_RED = (178, 34, 34)


def usable(page: Any) -> bool:
    """这一页手上有没有能交的译图。"""
    return bool(page is not None and page.status in {"success", "emergency_normalized"}
                and page.translated_image_path and not page.placeholder)


def mark_incomplete(page: Any, failed_image: Path, review_issues: list[dict[str, Any]]) -> None:
    """这一页手上只有没画全的图：算翻译失败，等文件收尾时放原页（``_finalize_placeholders``）。"""
    page.status = "placeholder_pending"
    page.placeholder = page.incomplete = True
    page.review_status = "failed"
    page.review_issues = review_issues
    page.review_minor_suggestions = []
    page.quality_flags, page.quality_message = [], ""
    page.final_candidate_attempt = 0
    page.translated_image_path = str(failed_image)
    page.error = INCOMPLETE_PAGE_ERROR
    model_checked(page)


def write_untranslated_page(source_image: Path | str, target: Path, *, page_number: int, load_font: Any) -> tuple[int, int]:
    """原页整页缩一点，上面让出一条写「未翻译」：不盖住原文，尺寸和原页一样。"""
    with Image.open(source_image) as opened:
        source = opened.convert("RGB")
    width, height = source.size
    banner = max(24, round(height * _BANNER_SHARE))
    scale = (height - banner) / height
    small = source.resize((max(1, round(width * scale)), height - banner), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (width, height), "white")
    canvas.paste(small, ((width - small.width) // 2, banner))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, width, banner), fill=_RED)
    text = _BANNER_TEXT.format(page_number)
    size = max(12, round(banner * 0.6))
    font = load_font(size, bold=True)
    room = width - banner
    if draw.textlength(text, font=font) > room:
        font = load_font(max(8, int(size * room / draw.textlength(text, font=font))), bold=True)
    draw.text((banner // 2, banner // 2), text, fill="white", font=font, anchor="lm")
    target.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(target, format="PNG")
    return width, height
