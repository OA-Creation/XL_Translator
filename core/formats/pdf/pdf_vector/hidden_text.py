"""扫描件「可搜索 PDF」里看不见的文字层（开关 pdf_scan_hidden_text，core/internal_switches.py）。

扫描仪、识别软件给扫描页叠一层文字，让 PDF 能搜索、能复制。这层字看不见，看得见的字是图里的像素。
常见的三种藏法：

- 渲染模式 3（不画字）：ocrmypdf、Acrobat、多数扫描仪；
- 字照常画，但整页扫描图画在字的上面把它盖住（ABBYY FineReader「文字在页面图像下面」等）；
- 字照常画，透明度为 0。

页面分类（core/pdf_routes.py）把这几种都不算看得见的字，这一页就按扫描页处理；扫描页走盖字时
（core/pdf_vector/runner.py 的 scan_page）只拿掉这层字，真正看得见的字（扫描后另加的页脚、编号、水印字）留着。

「盖住」只认画在字后面、占页面一半以上、不带透明蒙版的图：带透明蒙版的整页图多是叠在正文上的水印，
字还看得见。用图的透明度（/ca）叠的水印这里看不出来，会被当成盖住（少见）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from loguru import logger

from core.formats.pdf.pdf_text_operators import keep_text_when_redacting

from .common import fitz

# 盖住文字的图至少占页面多少（扫描页的图铺满整页；页眉的徽标、正文里的插图不算）。
COVER_MIN_PAGE_SHARE = 0.5
# 一段字有多少落在后画的图里才算被盖住。
_COVER_MIN_SHARE = 0.9
_TEXT_TYPES = ("fill-text", "stroke-text", "ignore-text", "clip-text", "clip-stroke-text")


@dataclass
class TextVisibility:
    """一页文字层里看得见、看不见的字各有多少。``spans``：(看不见, 框, 这段的字)。"""

    visible: int = 0
    hidden: int = 0
    covered: int = 0
    unmapped: int = 0
    spans: list[tuple[bool, tuple[float, float, float, float], int]] = field(default_factory=list)


def _area(rect) -> float:
    return max(0.0, rect.x1 - rect.x0) * max(0.0, rect.y1 - rect.y0)


def _overlap(a, b) -> float:
    """a 落在 b 里的比例（a 没有面积时看中心点在不在 b 里）。"""
    whole = _area(a)
    if whole <= 0:
        cx, cy = (a.x0 + a.x1) / 2, (a.y0 + a.y1) / 2
        return 1.0 if b.x0 <= cx <= b.x1 and b.y0 <= cy <= b.y1 else 0.0
    return _area(fitz.Rect(a) & b) / whole


def _unmapped(cp: int) -> bool:
    return (cp in (0, 0xFFFD) or 0xE000 <= cp <= 0xF8FF or 0xF0000 <= cp <= 0xFFFFD
            or (cp < 0x20 and cp not in (9, 10, 13, 12, 11)))


def _paint_log(page) -> list:
    """页上各次绘制按先后的 (种类, 框)；读不出来时返回空表（不判盖住）。"""
    try:
        return list(page.get_bboxlog())
    except Exception as exc:  # noqa: BLE001 - old PyMuPDF / unreadable page: no cover test
        logger.debug(f"读取页面绘制顺序失败，不判文字是否被图盖住：{exc!r}")
        return []


_ALPHA = re.compile(rb"/ca\s+(-?[0-9.]+)")


def _fill_alpha_below_one(page) -> bool:
    """页面资源里有半透明的填充（/ca < 1）：后画的图可能是半透明水印，字仍看得见，不判盖住。"""
    doc = page.parent
    try:
        kind, value = doc.xref_get_key(page.xref, "Resources/ExtGState")
        if kind == "xref":
            value = doc.xref_object(int(value.split()[0]), compressed=True)
        text = value.encode("latin-1", "replace")
        for ref in re.findall(rb"(\d+) 0 R", text):
            text += doc.xref_object(int(ref), compressed=True).encode("latin-1", "replace")
    except Exception as exc:  # noqa: BLE001 - cannot tell: play safe
        logger.debug(f"读取页面透明度设置失败，不判文字是否被图盖住：{exc!r}")
        return True
    for raw in _ALPHA.findall(text):
        try:
            if float(raw) < 0.999:
                return True
        except ValueError:
            continue
    return False


def big_cover_images(page, log: list | None = None) -> list[tuple[int, object]]:
    """页上可能盖住文字的大图：(画的先后序号, 框)。"""
    if log is None:
        log = _paint_log(page)
    page_rect = page.rect
    floor = COVER_MIN_PAGE_SHARE * _area(page_rect)
    images = [(index, fitz.Rect(box)) for index, (kind, box) in enumerate(log)
              if kind == "fill-image" and _area(fitz.Rect(box) & page_rect) >= floor]
    if not images or _fill_alpha_below_one(page):
        return []
    try:
        masked = [fitz.Rect(info["bbox"]) for info in page.get_image_info() if info.get("has-mask")]
    except Exception as exc:  # noqa: BLE001 - cannot tell masks: keep every big image
        logger.debug(f"读取图片蒙版失败：{exc!r}")
        masked = []
    return [(index, box) for index, box in images
            if not any(_overlap(box, m) > 0.95 and _overlap(m, box) > 0.95 for m in masked)]


def text_visibility(page, *, check_cover: bool) -> TextVisibility:
    """数这一页看得见、看不见的字。``check_cover``：也认「字照常画、被后画的整页图盖住」的
    （开关 pdf_scan_hidden_text）；不开时和以前一样只认渲染模式 3 和透明度 0。"""
    out = TextVisibility()
    try:
        trace = page.get_texttrace()
    except Exception as exc:  # noqa: BLE001 - unreadable text layer counts as none
        logger.debug(f"读取页面文字层失败，按没有文字算：{exc!r}")
        return out
    log = _paint_log(page) if check_cover and trace else []
    images = big_cover_images(page, log) if log else []
    text_entries = [(index, fitz.Rect(box)) for index, (kind, box) in enumerate(log) if kind in _TEXT_TYPES]
    for span in trace:
        chars = span.get("chars", ())
        box = fitz.Rect(span.get("bbox", (0, 0, 0, 0)))
        hidden = span.get("type") == 3 or span.get("opacity", 1) <= 0
        covered = False
        if not hidden and images:
            order = _paint_order(span, box, log, text_entries)
            covered = order is not None and any(
                index > order and _overlap(box, image) >= _COVER_MIN_SHARE for index, image in images)
        if hidden or covered:
            out.hidden += len(chars)
            out.covered += len(chars) if covered else 0
        else:
            out.visible += len(chars)
            out.unmapped += sum(1 for ch in chars if ch and _unmapped(int(ch[0])))
        out.spans.append((hidden or covered, (box.x0, box.y0, box.x1, box.y1), len(chars)))
    return out


def _paint_order(span, box, log, text_entries) -> int | None:
    """这段字是第几个画的（get_bboxlog 里的序号）。texttrace 的 seqno 通常就是它；对不上时按框找最像的。"""
    seq = span.get("seqno")
    if isinstance(seq, int) and 0 <= seq < len(log) and log[seq][0] in _TEXT_TYPES:
        if _overlap(box, fitz.Rect(log[seq][1])) >= 0.5:
            return seq
    best, best_score = None, 0.5
    for index, rect in text_entries:
        score = min(_overlap(box, rect), _overlap(rect, box))
        if score > best_score:
            best, best_score = index, score
    return best


def largest_image_area(page) -> float:
    """页上最大的一张图占了多大面积（落在页面里的部分）。"""
    try:
        boxes = [fitz.Rect(info["bbox"]) & page.rect for info in page.get_image_info()]
    except Exception as exc:  # noqa: BLE001 - unreadable images: nothing to judge by
        logger.debug(f"读取页面图片失败：{exc!r}")
        return 0.0
    return max((_area(box) for box in boxes if not box.is_empty), default=0.0)


def searchable_scan(vis: TextVisibility, page_area: float, cover_area: float) -> bool:
    """扫描页叠着看不见的文字层，上面另有少量看得见的字（扫描后加的页脚、页码、水印字「Scanned with ...」）：
    仍按扫描页处理。要求：看不见的字至少 20 个、比看得见的多三倍以上，最大的一张图占页面一半以上。"""
    return (vis.hidden >= 20 and vis.visible * 4 <= vis.hidden
            and page_area > 0 and cover_area >= COVER_MIN_PAGE_SHARE * page_area)


def drop_hidden_text(page, *, check_cover: bool) -> int:
    """只拿掉看不见的那层字，看得见的字留着。返回拿掉了几段。页上没有看得见的字时整页拿（和以前一样）。"""
    vis = text_visibility(page, check_cover=check_cover)
    if not vis.hidden:
        return 0
    keep_text_when_redacting(page)
    if not vis.visible:
        page.add_redact_annot(page.rect, fill=False)
    else:
        for hidden, (x0, y0, x1, y1), _chars in vis.spans:
            if not hidden:
                continue
            # 只划这段字中间一条：上下挨着的看得见的字不会被一起删掉
            mid, half = (y0 + y1) / 2, max(0.2, (y1 - y0) * 0.15)
            page.add_redact_annot(fitz.Rect(x0 + 0.2, mid - half, x1 - 0.2, mid + half), fill=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                          text=fitz.PDF_REDACT_TEXT_REMOVE)
    return sum(1 for hidden, _box, _chars in vis.spans if hidden)
