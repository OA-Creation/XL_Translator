"""PDF 图像翻译复核页渲染器（在洁净译页之后插入原文/译文对照与问题明细页）。

本模块将单页 ``PageReview`` 渲染并插入到已打开的 PyMuPDF 文档指定位置：
- 上半区：左原文图、右洁净译图并排对照；每条 ``ReviewIssue`` 在两侧画同编号框与小标签
  （``error`` 红色、``check`` 浅蓝色；``src_bbox`` 为 ``None`` 时在原文图左侧页边画同编号标记）；
- 下半区：问题明细表（编号、颜色、原文、译文印成，``src_uncertain`` 时注明「原文位置不确定」）；
  放不下时先在本页缩小字号至可读下限，仍放不下时紧随其后追加一页续表（两页紧挨）；
- 底部两行简体中文说明，设置项名称由调用方通过 ``setting_hint`` 传入。
"""

from __future__ import annotations

import html
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from loguru import logger
from PIL import Image

from core.formats.pdf.pdf_component import require_fitz
from core.formats.pdf.pdf_vector.fonts import FontSet, find_cjk_font, needs_shaping

COLOR_ERROR: tuple[float, float, float] = (216 / 255.0, 44 / 255.0, 32 / 255.0)
COLOR_CHECK: tuple[float, float, float] = (74 / 255.0, 144 / 255.0, 217 / 255.0)
_INK_PRIMARY, _INK_MUTED, _INK_UNCERTAIN = (0.12, 0.16, 0.23), (0.38, 0.44, 0.52), (0.62, 0.32, 0.04)
_BORDER_LIGHT, _ROW_RULE, _TABLE_HEADER_BG = (0.82, 0.85, 0.89), (0.89, 0.91, 0.94), (0.94, 0.96, 0.98)
_TABLE_ROW_ALT_BG, _WHITE = (0.98, 0.99, 1.0), (1.0, 1.0, 1.0)

FOOTER_LINE_1 = "以上问题来自图像翻译，受当前模型能力限制。"
FOOTER_LINE_2_TEMPLATE = "如只需了解大意、不需要这些标注，可在设置中关闭「{setting_hint}」，或直接删除本页。"
UNCERTAIN_NOTE = "原文位置不确定"

_A4_PORTRAIT, _A4_LANDSCAPE = (595.28, 841.89), (841.89, 595.28)
_MARGIN_X, _MARGIN_TOP, _MARGIN_BOTTOM = 24.0, 22.0, 18.0
_LEFT_MARKER_GUTTER, _IMAGE_GAP = 22.0, 14.0
_TABLE_FONT_SIZES = (8.5, 7.8, 7.2, 6.5)
_MIN_TABLE_FONT_SIZE = _TABLE_FONT_SIZES[-1]
_TAG_FONT_SIZE, _TAG_HEIGHT, _FOOTER_FONT_SIZE = 6.5, 9.5, 8.0
_CJK_FONT_NAME, _BUILTIN_CJK_FONT_NAME = "XLTReviewCJK", "china-s"
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_RTL_BIDI_TYPES = frozenset({"R", "AL"})
# Keep compound LTR tokens (dates, decimals, ratios, signed numbers, alphanumeric codes)
# in left-to-right order inside RTL paragraphs when shaped by MuPDF's FriBidi engine.
_LTR_TOKEN_RE = re.compile(
    r"(?<![A-Za-z\d])(?:[+\-]?[A-Za-z\d]+(?:[.,:/\-–#_][A-Za-z\d]+)+|[+\-]\d+(?:[.,]\d+)?)%?"
)


@dataclass(frozen=True)
class _Issue:
    issue_id: int
    severity: str
    src_bbox: tuple[float, float, float, float] | None
    src_uncertain: bool
    dst_bbox: tuple[float, float, float, float] | None
    src_text: str
    dst_text: str

    @property
    def color(self) -> tuple[float, float, float]:
        return COLOR_CHECK if self.severity == "check" else COLOR_ERROR

    @property
    def color_label(self) -> str:
        return "浅蓝·核对" if self.severity == "check" else "红·错误"


class _FontSpec(NamedTuple):
    fontname: str
    fontfile: Path | None
    measure_font: Any


class _HtmlFontContext(NamedTuple):
    font_face_css: str
    font_family: str
    archive: Any | None
    rtl_font_path: Path | None


class _CellLayout(NamedTuple):
    lines: list[str]
    rtl_html: str | None
    content_height: float


class _RowLayout(NamedTuple):
    issue: _Issue
    src_cell: _CellLayout
    dst_cell: _CellLayout
    note_lines: list[str]
    height: float


class _TablePlan(NamedTuple):
    first_fs: float
    first_rows: list[_RowLayout]
    cont_fs: float | None
    cont_rows: list[_RowLayout]
    omitted: int


def _resolve_cjk_font(fitz: Any) -> _FontSpec:
    font_path = find_cjk_font()
    if font_path is not None and font_path.is_file():
        try:
            return _FontSpec(_CJK_FONT_NAME, font_path, fitz.Font(fontfile=str(font_path)))
        except Exception as exc:  # noqa: BLE001 - fall back to PyMuPDF built-in CJK font
            logger.debug(f"[PDF 复核页] 加载系统中文字体失败，改用内置字体：{font_path}：{exc!r}")
    return _FontSpec(_BUILTIN_CJK_FONT_NAME, None, fitz.Font(_BUILTIN_CJK_FONT_NAME))


def _has_rtl(text: str) -> bool:
    return any(unicodedata.bidirectional(ch) in _RTL_BIDI_TYPES for ch in text)


def _needs_shaped_cell(text: str) -> bool:
    return bool(text) and (_has_rtl(text) or needs_shaping(text))


def _css_url(name: str) -> str:
    return name.replace("\\", "\\\\").replace('"', '\\"')


def _css_rgb(color: tuple[float, float, float]) -> str:
    r, g, b = (max(0, min(255, round(c * 255))) for c in color)
    return f"rgb({r}, {g}, {b})"


def _resolve_rtl_font_context(fitz: Any, spec: _FontSpec, issues: list[_Issue]) -> _HtmlFontContext | None:
    shaped_texts = [t for i in issues for t in (i.src_text, i.dst_text) if _needs_shaped_cell(t)]
    if not shaped_texts:
        return None
    complex_chars = "".join(
        dict.fromkeys(ch for t in shaped_texts for ch in t if not ch.isspace() and (_has_rtl(ch) or needs_shaping(ch)))
    )
    rtl_path: Path | None = None
    if spec.fontfile is not None and complex_chars:
        try:
            if all(spec.measure_font.has_glyph(ord(ch)) for ch in complex_chars):
                rtl_path = spec.fontfile
        except Exception as exc:  # noqa: BLE001 - fall back to FontSet lookup
            logger.debug(f"[PDF 复核页] 检查中文字体 RTL 字形覆盖失败：{exc!r}")
    if rtl_path is None and complex_chars:
        try:
            font_set = FontSet()
            choice = font_set.pick(complex_chars)
            if choice is None:
                letters = "".join(ch for ch in complex_chars if unicodedata.category(ch).startswith("L"))
                if letters:
                    choice = font_set.pick(letters)
            if choice is not None and choice.path.is_file():
                rtl_path = choice.path
        except Exception as exc:  # noqa: BLE001 - fall back to MuPDF built-in Story fonts
            logger.debug(f"[PDF 复核页] 查找 RTL 字体失败，改用 MuPDF 内置排版字体：{exc!r}")

    rules: list[str] = []
    families: list[str] = []
    archive: Any | None = None
    added_dirs: set[str] = set()

    def _register_font(family: str, path: Path) -> None:
        nonlocal archive
        parent = str(path.parent)
        if archive is None:
            archive = fitz.Archive(parent)
            added_dirs.add(parent)
        elif parent not in added_dirs:
            archive.add(parent)
            added_dirs.add(parent)
        rules.append(f'@font-face {{ font-family: {family}; src: url("{_css_url(path.name)}"); }}')
        families.append(family)

    if rtl_path is not None:
        _register_font("XLTReviewRTL", rtl_path)
    if spec.fontfile is not None and spec.fontfile != rtl_path:
        _register_font("XLTReviewCJK", spec.fontfile)
    families.append("sans-serif")
    return _HtmlFontContext("\n".join(rules), ", ".join(families), archive, rtl_path)


def _build_rtl_html(text: str) -> str:
    paras: list[str] = []
    for para in (text or "").split("\n"):
        if not para:
            paras.append("<div>&nbsp;</div>")
            continue
        protected = _LTR_TOKEN_RE.sub(lambda m: f"\u202a{m.group(0)}\u202c", para) if _has_rtl(para) else para
        paras.append(f'<div dir="auto">{html.escape(protected)}</div>')
    return "".join(paras) or "<div>&nbsp;</div>"


def _rtl_css(ctx: _HtmlFontContext, fs: float, color: tuple[float, float, float]) -> str:
    return (
        f"{ctx.font_face_css}\n"
        f"body {{ font-family: {ctx.font_family}; font-size: {fs:.2f}pt; "
        f"line-height: 1.32; margin: 0; color: {_css_rgb(color)}; }}\n"
        "div { margin: 0; padding: 0; overflow-wrap: break-word; }"
    )


def _measure_rtl_height(fitz: Any, ctx: _HtmlFontContext, html_str: str, fs: float, max_width: float) -> float:
    lh = fs * 1.32
    story = fitz.Story(html=html_str, user_css=_rtl_css(ctx, fs, _INK_PRIMARY), archive=ctx.archive)
    _, filled = story.place(fitz.Rect(0, 0, max(8.0, max_width), 10000.0))
    return max(lh, float(filled[3] - filled[1]) + 0.5)


def _layout_cell(
    fitz: Any, spec: _FontSpec, rtl_ctx: _HtmlFontContext | None, text: str, fs: float, max_width: float,
) -> _CellLayout:
    lh = fs * 1.32
    if rtl_ctx is not None and _needs_shaped_cell(text):
        html_str = _build_rtl_html(text)
        return _CellLayout([], html_str, _measure_rtl_height(fitz, rtl_ctx, html_str, fs, max_width))
    lines = _wrap_text(spec, text, fs, max_width)
    return _CellLayout(lines, None, max(1, len(lines)) * lh)


def _text_width(spec: _FontSpec, text: str, fontsize: float) -> float:
    return float(spec.measure_font.text_length(text, fontsize=fontsize)) if text else 0.0


def _clean_text(value: Any, *, fallback: str = "—") -> str:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    cleaned = _CONTROL_RE.sub("", raw).strip()
    return cleaned if cleaned else fallback


def _wrap_text(spec: _FontSpec, text: str, fontsize: float, max_width: float) -> list[str]:
    if max_width <= 4.0:
        return [text] if text else [""]
    lines: list[str] = []
    for para in (text or "").split("\n"):
        if not para:
            lines.append("")
            continue
        cur = ""
        for ch in para:
            cand = cur + ch
            if cur and _text_width(spec, cand, fontsize) > max_width:
                brk = cur.rfind(" ")
                if brk > 0 and len(cur) - brk <= 18:
                    lines.append(cur[:brk].rstrip())
                    cur = cur[brk + 1 :].lstrip() + ch
                else:
                    lines.append(cur)
                    cur = "" if ch == " " else ch
            else:
                cur = cand
        if cur or not lines:
            lines.append(cur)
    return lines or [""]


def _baseline(y0: float, y1: float, fs: float) -> float:
    return (y0 + y1) / 2.0 + fs * 0.34


def _parse_bbox(raw: Any) -> tuple[float, float, float, float] | None:
    if raw is None or isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence) or len(raw) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return None
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _normalize_issues(raw_issues: Sequence[Mapping[str, Any]] | None) -> list[_Issue]:
    out: list[_Issue] = []
    for idx, item in enumerate(raw_issues or (), 1):
        try:
            issue_id = int(item.get("id", idx))
        except (TypeError, ValueError):
            issue_id = idx
        sev = "check" if str(item.get("severity") or "").strip().lower() == "check" else "error"
        src_bbox, dst_bbox = _parse_bbox(item.get("src_bbox")), _parse_bbox(item.get("dst_bbox"))
        out.append(_Issue(
            issue_id, sev, src_bbox, bool(item.get("src_uncertain")) or src_bbox is None,
            dst_bbox, _clean_text(item.get("src_text")), _clean_text(item.get("dst_text")),
        ))
    return out


def _image_size(path: Path) -> tuple[int, int]:
    with Image.open(path) as img:
        w, h = img.size
    if w <= 0 or h <= 0:
        raise ValueError(f"无效的图片尺寸：{path} ({w}x{h})")
    return int(w), int(h)


def _map_bbox(fitz: Any, bbox: tuple[float, float, float, float], img_size: tuple[int, int], img_rect: Any) -> Any:
    iw, ih = float(img_size[0]), float(img_size[1])
    sx, sy, pad = img_rect.width / iw, img_rect.height / ih, 1.4
    rx0 = max(img_rect.x0, img_rect.x0 + max(0.0, min(iw, bbox[0])) * sx - pad)
    ry0 = max(img_rect.y0, img_rect.y0 + max(0.0, min(ih, bbox[1])) * sy - pad)
    rx1 = min(img_rect.x1, img_rect.x0 + max(0.0, min(iw, bbox[2])) * sx + pad)
    ry1 = min(img_rect.y1, img_rect.y0 + max(0.0, min(ih, bbox[3])) * sy + pad)
    if rx1 - rx0 < 4.0:
        rx0 = max(img_rect.x0, (rx0 + rx1) / 2.0 - 2.0)
        rx1 = min(img_rect.x1, rx0 + 4.0)
    if ry1 - ry0 < 4.0:
        ry0 = max(img_rect.y0, (ry0 + ry1) / 2.0 - 2.0)
        ry1 = min(img_rect.y1, ry0 + 4.0)
    return fitz.Rect(rx0, ry0, rx1, ry1)


def _rect_overlap(a: Any, b: Any) -> float:
    return max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0)) * max(0.0, min(a.y1, b.y1) - max(a.y0, b.y0))


def _place_tag(fitz: Any, box: Any, bounds: Any, tw: float, th: float, occupied: list[Any]) -> Any:
    gap = 1.5
    mid_y = box.y0 + (box.height - th) / 2.0
    box_guard = fitz.Rect(box.x0 - 0.6, box.y0 - 0.6, box.x1 + 0.6, box.y1 + 0.6)
    # 优先级：框上方 → 框左侧 → 框右侧 → 框下方；严禁把标签夹回框内盖住文字。
    raw_candidates = (
        (box.x0, box.y0 - th - gap),
        (box.x1 - tw, box.y0 - th - gap),
        (box.x0 - tw - gap, mid_y),
        (box.x0 - tw - gap, box.y0),
        (box.x1 + gap, mid_y),
        (box.x1 + gap, box.y0),
        (box.x0, box.y1 + gap),
        (box.x1 - tw, box.y1 + gap),
    )

    def _eval(clamp: bool) -> tuple[Any | None, Any | None, float]:
        best_rect, best_overlap = None, float("inf")
        for cx, cy in raw_candidates:
            if clamp:
                x0 = max(bounds.x0, min(bounds.x1 - tw, cx))
                y0 = max(bounds.y0, min(bounds.y1 - th, cy))
            else:
                x0, y0 = max(2.0, cx), max(2.0, cy)
            rect = fitz.Rect(x0, y0, x0 + tw, y0 + th)
            if _rect_overlap(rect, box_guard) > 0.0:
                continue
            ov = sum(_rect_overlap(rect, p) for p in occupied)
            if ov == 0.0:
                return rect, rect, 0.0
            if ov < best_overlap:
                best_overlap, best_rect = ov, rect
        return None, best_rect, best_overlap

    exact, best_in, best_in_ov = _eval(clamp=True)
    if exact is not None:
        occupied.append(exact)
        return exact
    exact_out, best_out, best_out_ov = _eval(clamp=False)
    if exact_out is not None:
        occupied.append(exact_out)
        return exact_out
    chosen = best_in if (best_in is not None and best_in_ov <= best_out_ov) else best_out
    if chosen is None:
        chosen = fitz.Rect(box.x0, max(2.0, box.y0 - th - gap), box.x0 + tw, max(2.0, box.y0 - th - gap) + th)
    occupied.append(chosen)
    return chosen


def _draw_badge(page: Any, rect: Any, text: str, color: tuple[float, float, float], spec: _FontSpec, fs: float) -> None:
    page.draw_rect(rect, color=color, fill=color, width=0.5, radius=0.22)
    tx = rect.x0 + max(0.0, (rect.width - _text_width(spec, text, fs)) / 2.0)
    page.insert_text((tx, _baseline(rect.y0, rect.y1, fs)), text, fontname=spec.fontname, fontsize=fs, color=_WHITE)


def _draw_header(
    page: Any, fitz: Any, spec: _FontSpec, *, page_w: float, title: str, issues: list[_Issue], is_cont: bool,
) -> float:
    title_fs, legend_fs = 11.0, 8.0
    by = _MARGIN_TOP + title_fs
    page.insert_text((_MARGIN_X, by), title, fontname=spec.fontname, fontsize=title_fs, color=_INK_PRIMARY)
    if not is_cont:
        items = [
            (COLOR_ERROR, f"错误 {sum(1 for i in issues if i.severity == 'error')}"),
            (COLOR_CHECK, f"核对 {sum(1 for i in issues if i.severity == 'check')}"),
        ]
        sw, g_sw, g_item = 6.5, 3.5, 10.0
        tot = sum(sw + g_sw + _text_width(spec, t, legend_fs) for _, t in items) + g_item
        lx = max(_MARGIN_X + _text_width(spec, title, title_fs) + 12.0, page_w - _MARGIN_X - tot)
        if lx + tot <= page_w - _MARGIN_X + 1.0:
            sy0 = by - sw + 0.5
            for col, txt in items:
                page.draw_rect(fitz.Rect(lx, sy0, lx + sw, sy0 + sw), color=col, fill=col, width=0.4)
                page.insert_text((lx + sw + g_sw, by), txt, fontname=spec.fontname, fontsize=legend_fs, color=_INK_MUTED)
                lx += sw + g_sw + _text_width(spec, txt, legend_fs) + g_item
    rule_y = by + 6.0
    page.draw_line(fitz.Point(_MARGIN_X, rule_y), fitz.Point(page_w - _MARGIN_X, rule_y), color=_BORDER_LIGHT, width=0.6)
    return rule_y + 6.0


def _draw_footer(
    page: Any, fitz: Any, spec: _FontSpec, *, page_w: float, page_h: float, setting_hint: str, page_note: str = "",
) -> None:
    line1, line2 = FOOTER_LINE_1, FOOTER_LINE_2_TEMPLATE.format(setting_hint=setting_hint)
    usable_w, fs = page_w - 2.0 * _MARGIN_X, _FOOTER_FONT_SIZE
    max_w = max(_text_width(spec, line1, fs), _text_width(spec, line2, fs))
    if max_w > usable_w > 0:
        fs = max(5.5, fs * (usable_w / max_w))
    line2_y, line1_y = page_h - _MARGIN_BOTTOM, page_h - _MARGIN_BOTTOM - fs * 1.42
    rule_y = line1_y - fs - 4.0
    page.draw_line(fitz.Point(_MARGIN_X, rule_y), fitz.Point(page_w - _MARGIN_X, rule_y), color=_BORDER_LIGHT, width=0.6)
    page.insert_text((_MARGIN_X, line1_y), line1, fontname=spec.fontname, fontsize=fs, color=_INK_MUTED)
    page.insert_text((_MARGIN_X, line2_y), line2, fontname=spec.fontname, fontsize=fs, color=_INK_MUTED)
    if page_note:
        page.insert_text((page_w - _MARGIN_X - _text_width(spec, page_note, 7.5), rule_y - 4.0), page_note, fontname=spec.fontname, fontsize=7.5, color=_INK_MUTED)


def _draw_comparison(
    page: Any, fitz: Any, spec: _FontSpec, *, page_w: float, page_h: float, top_y: float,
    source_page: int, src_path: Path, dst_path: Path, src_size: tuple[int, int], dst_size: tuple[int, int],
    issues: list[_Issue],
) -> float:
    cap_fs, left_x0 = 8.0, _MARGIN_X + _LEFT_MARKER_GUTTER
    col_w = (page_w - left_x0 - _MARGIN_X - _IMAGE_GAP) / 2.0
    max_h, img_y0 = (372.0 if page_h >= page_w else 258.0), top_y + cap_fs + 5.0

    def _fit_rect(size: tuple[int, int], col_x0: float) -> Any:
        sc = min(col_w / size[0], max_h / size[1])
        w, h = size[0] * sc, size[1] * sc
        x0 = col_x0 + (col_w - w) / 2.0
        return fitz.Rect(x0, img_y0, x0 + w, img_y0 + h)

    src_rect = _fit_rect(src_size, left_x0)
    dst_rect = _fit_rect(dst_size, left_x0 + col_w + _IMAGE_GAP)
    for rect, path, cap in ((src_rect, src_path, f"原文（第 {source_page} 页）"), (dst_rect, dst_path, "译文（洁净页）")):
        page.insert_text((rect.x0, top_y + cap_fs), cap, fontname=spec.fontname, fontsize=cap_fs, color=_INK_MUTED)
        page.insert_image(rect, filename=str(path), keep_proportion=False)
        page.draw_rect(rect, color=_BORDER_LIGHT, width=0.6)

    # 先映射全部框再排编号小标签，保证标签绝不遮盖相邻问题框里的文字或数字。
    src_boxes = [_map_bbox(fitz, i.src_bbox, src_size, src_rect) if i.src_bbox is not None else None for i in issues]
    dst_boxes = [_map_bbox(fitz, i.dst_bbox, dst_size, dst_rect) if i.dst_bbox is not None else None for i in issues]
    src_occ, dst_occ, margin_y = [b for b in src_boxes if b is not None], [b for b in dst_boxes if b is not None], []

    for idx, (issue, sbox, dbox) in enumerate(zip(issues, src_boxes, dst_boxes, strict=True)):
        tag = str(issue.issue_id)
        tw = max(10.5, _text_width(spec, tag, _TAG_FONT_SIZE) + 4.5)
        if dbox is not None:
            page.draw_rect(dbox, color=issue.color, width=1.25)
            _draw_badge(page, _place_tag(fitz, dbox, dst_rect, tw, _TAG_HEIGHT, dst_occ), tag, issue.color, spec, _TAG_FONT_SIZE)
        if sbox is not None:
            page.draw_rect(sbox, color=issue.color, width=1.25, dashes="[3 2] 0" if issue.src_uncertain else None)
            _draw_badge(page, _place_tag(fitz, sbox, src_rect, tw, _TAG_HEIGHT, src_occ), tag, issue.color, spec, _TAG_FONT_SIZE)
        else:
            pref_y = (
                src_rect.y0 + ((issue.dst_bbox[1] + issue.dst_bbox[3]) / (2.0 * dst_size[1])) * src_rect.height - _TAG_HEIGHT / 2.0
                if issue.dst_bbox is not None
                else src_rect.y0 + 4.0 + idx * (_TAG_HEIGHT + 3.0)
            )
            y0 = max(src_rect.y0, min(src_rect.y1 - _TAG_HEIGHT, pref_y))
            for py0, py1 in sorted(margin_y):
                if not (y0 + _TAG_HEIGHT + 1.5 <= py0 or y0 >= py1 + 1.5):
                    y0 = py1 + 2.0
            y0 = max(src_rect.y0, min(src_rect.y1 - _TAG_HEIGHT, y0))
            margin_y.append((y0, y0 + _TAG_HEIGHT))
            bw, mx1 = min(tw, max(10.5, src_rect.x0 - _MARGIN_X - 4.0)), src_rect.x0 - 3.5
            mrect = fitz.Rect(max(2.0, mx1 - bw), y0, mx1, y0 + _TAG_HEIGHT)
            _draw_badge(page, mrect, tag, issue.color, spec, _TAG_FONT_SIZE)
            mid_y = (mrect.y0 + mrect.y1) / 2.0
            page.draw_line(fitz.Point(mx1, mid_y), fitz.Point(src_rect.x0 - 0.5, mid_y), color=issue.color, width=1.1)
    return max(src_rect.y1, dst_rect.y1) + 10.0


def _column_widths(page_w: float, any_uncertain: bool) -> dict[str, float]:
    col_id, col_color, col_note = 30.0, 64.0, (82.0 if any_uncertain else 0.0)
    rem = max(80.0, page_w - 2.0 * _MARGIN_X - col_id - col_color - col_note)
    return {"id": col_id, "color": col_color, "src": rem * 0.50, "dst": rem - rem * 0.50, "note": col_note}


def _header_height(fs: float) -> float:
    return fs * 1.32 + max(2.2, fs * 0.30) * 2.0


def _measure_rows(
    fitz: Any, spec: _FontSpec, rtl_ctx: _HtmlFontContext | None,
    issues: list[_Issue], col_w: dict[str, float], fs: float, any_uncertain: bool,
) -> list[_RowLayout]:
    pad_x, pad_y, lh = 4.0, max(2.0, fs * 0.28), fs * 1.32
    s_max, d_max = max(20.0, col_w["src"] - 2.0 * pad_x), max(20.0, col_w["dst"] - 2.0 * pad_x)
    n_max = max(20.0, col_w["note"] - 2.0 * pad_x) if any_uncertain else 0.0
    out: list[_RowLayout] = []
    for issue in issues:
        sc = _layout_cell(fitz, spec, rtl_ctx, issue.src_text, fs, s_max)
        dc = _layout_cell(fitz, spec, rtl_ctx, issue.dst_text, fs, d_max)
        nl = _wrap_text(spec, UNCERTAIN_NOTE, fs, n_max) if (any_uncertain and issue.src_uncertain) else [""]
        content_h = max(sc.content_height, dc.content_height, max(1, len(nl)) * lh)
        out.append(_RowLayout(issue, sc, dc, nl, max(content_h + pad_y * 2.0, _TAG_HEIGHT + pad_y * 1.5)))
    return out


def _choose_table_plan(
    fitz: Any, spec: _FontSpec, rtl_ctx: _HtmlFontContext | None, issues: list[_Issue], col_w: dict[str, float],
    *, avail_first: float, avail_first_note: float, avail_cont: float, any_uncertain: bool,
) -> _TablePlan:
    if not issues:
        return _TablePlan(_TABLE_FONT_SIZES[0], [], None, [], 0)
    for fs in _TABLE_FONT_SIZES:
        rows = _measure_rows(fitz, spec, rtl_ctx, issues, col_w, fs, any_uncertain)
        if _header_height(fs) + sum(r.height for r in rows) <= avail_first:
            return _TablePlan(fs, rows, None, [], 0)

    min_fs = _MIN_TABLE_FONT_SIZE
    first_all = _measure_rows(fitz, spec, rtl_ctx, issues, col_w, min_fs, any_uncertain)
    used, split = _header_height(min_fs), 0
    for row in first_all:
        if used + row.height > avail_first_note and split > 0:
            break
        used += row.height
        split += 1
    if split >= len(issues):
        return _TablePlan(min_fs, first_all, None, [], 0)

    rem_issues = issues[split:]
    for fs in _TABLE_FONT_SIZES:
        cont_rows = _measure_rows(fitz, spec, rtl_ctx, rem_issues, col_w, fs, any_uncertain)
        if _header_height(fs) + sum(r.height for r in cont_rows) <= avail_cont:
            return _TablePlan(min_fs, first_all[:split], fs, cont_rows, 0)

    cont_all = _measure_rows(fitz, spec, rtl_ctx, rem_issues, col_w, min_fs, any_uncertain)
    used_c, ov_h, kept = _header_height(min_fs), _header_height(min_fs), []
    for row in cont_all:
        if used_c + row.height + ov_h > avail_cont:
            break
        used_c += row.height
        kept.append(row)
    return _TablePlan(min_fs, first_all[:split], min_fs, kept, len(cont_all) - len(kept))


def _draw_table(
    page: Any, fitz: Any, spec: _FontSpec, rtl_ctx: _HtmlFontContext | None, *, x0: float, y0: float, col_w: dict[str, float],
    any_uncertain: bool, rows: list[_RowLayout], fs: float, omitted: int = 0,
) -> float:
    table_w, pad_x, pad_y, lh, hdr_h = sum(col_w.values()), 4.0, max(2.0, fs * 0.28), fs * 1.32, _header_height(fs)
    x_color, x_src = x0 + col_w["id"], x0 + col_w["id"] + col_w["color"]
    x_dst, x_note = x_src + col_w["src"], x_src + col_w["src"] + col_w["dst"]

    page.draw_rect(fitz.Rect(x0, y0, x0 + table_w, y0 + hdr_h), color=_BORDER_LIGHT, fill=_TABLE_HEADER_BG, width=0.6)
    hdr_y = _baseline(y0, y0 + hdr_h, fs)
    headers = [(x0 + pad_x, "编号"), (x_color + pad_x, "颜色"), (x_src + pad_x, "原文"), (x_dst + pad_x, "译文印成")]
    if any_uncertain:
        headers.append((x_note + pad_x, "说明"))
    for hx, label in headers:
        page.insert_text((hx, hdr_y), label, fontname=spec.fontname, fontsize=fs, color=_INK_PRIMARY)

    cur_y = y0 + hdr_h
    if not rows:
        empty_h = hdr_h + 4.0
        page.draw_rect(fitz.Rect(x0, cur_y, x0 + table_w, cur_y + empty_h), color=_BORDER_LIGHT, width=0.5)
        page.insert_text((x0 + pad_x, _baseline(cur_y, cur_y + empty_h, fs)), "本页未检出待复核项。", fontname=spec.fontname, fontsize=fs, color=_INK_MUTED)
        return cur_y + empty_h

    for idx, row in enumerate(rows):
        if idx % 2 == 1:
            page.draw_rect(fitz.Rect(x0, cur_y, x0 + table_w, cur_y + row.height), color=None, fill=_TABLE_ROW_ALT_BG, width=0)
        page.draw_line(fitz.Point(x0, cur_y + row.height), fitz.Point(x0 + table_w, cur_y + row.height), color=_ROW_RULE, width=0.45)

        id_t, bfs = str(row.issue.issue_id), min(_TAG_FONT_SIZE, fs)
        bh, bw = min(_TAG_HEIGHT, row.height - 2.0), max(10.5, min(col_w["id"] - 6.0, _text_width(spec, id_t, bfs) + 4.5))
        _draw_badge(page, fitz.Rect(x0 + (col_w["id"] - bw) / 2.0, cur_y + (row.height - bh) / 2.0, x0 + (col_w["id"] + bw) / 2.0, cur_y + (row.height + bh) / 2.0), id_t, row.issue.color, spec, bfs)

        dot = min(5.5, fs * 0.72)
        dx, dy = x_color + pad_x, cur_y + (row.height - dot) / 2.0
        page.draw_rect(fitz.Rect(dx, dy, dx + dot, dy + dot), color=row.issue.color, fill=row.issue.color, width=0.3)
        page.insert_text((dx + dot + 3.0, _baseline(cur_y, cur_y + row.height, fs)), row.issue.color_label, fontname=spec.fontname, fontsize=fs, color=row.issue.color)

        ty0 = cur_y + pad_y + fs * 0.92
        for cx, cw, cell, col_color in (
            (x_src, col_w["src"], row.src_cell, _INK_PRIMARY),
            (x_dst, col_w["dst"], row.dst_cell, _INK_PRIMARY),
        ):
            if cell.rtl_html is not None and rtl_ctx is not None:
                cell_rect = fitz.Rect(
                    cx + pad_x, cur_y + pad_y,
                    cx + max(pad_x + 8.0, cw - pad_x), cur_y + row.height - pad_y + 1.5,
                )
                page.insert_htmlbox(
                    cell_rect, cell.rtl_html, css=_rtl_css(rtl_ctx, fs, col_color),
                    archive=rtl_ctx.archive, scale_low=0.85,
                )
            else:
                for li, line in enumerate(cell.lines):
                    page.insert_text((cx + pad_x, ty0 + li * lh), line, fontname=spec.fontname, fontsize=fs, color=col_color)
        if any_uncertain and row.issue.src_uncertain:
            for li, line in enumerate(row.note_lines):
                page.insert_text((x_note + pad_x, ty0 + li * lh), line, fontname=spec.fontname, fontsize=fs, color=_INK_UNCERTAIN)
        cur_y += row.height

    if omitted > 0:
        page.insert_text((x0 + pad_x, _baseline(cur_y, cur_y + hdr_h, fs)), f"… 其余 {omitted} 条未完整列出，请结合译图与任务报告逐项核对。", fontname=spec.fontname, fontsize=fs, color=_INK_MUTED)
        cur_y += hdr_h

    page.draw_rect(fitz.Rect(x0, y0, x0 + table_w, cur_y), color=_BORDER_LIGHT, width=0.6)
    for cx in ([x_color, x_src, x_dst] + ([x_note] if any_uncertain else [])):
        page.draw_line(fitz.Point(cx, y0), fitz.Point(cx, cur_y), color=_ROW_RULE, width=0.45)
    return cur_y


def build_review_page(doc: Any, insert_index: int, review: Mapping[str, Any], setting_hint: str) -> Any:
    """在已打开的 PyMuPDF 文档 ``doc`` 的 ``insert_index`` 处插入复核页并返回该页。

    明细过长在本页最小可读字号下仍放不下时，紧随其后追加一页续表（两页紧挨），
    返回值始终为主复核页（``doc[normalized_index]``）。
    """
    fitz = require_fitz()
    src_path, dst_path = Path(review["src_image"]), Path(review["dst_image"])
    src_size, dst_size = _image_size(src_path), _image_size(dst_path)
    source_page, label = int(review.get("source_page", 1)), str(review.get("label") or "").strip()
    issues = _normalize_issues(review.get("issues"))
    any_uncertain = any(i.src_uncertain for i in issues)
    page_w, page_h = _A4_LANDSCAPE if max(src_size[0] / src_size[1], dst_size[0] / dst_size[1]) > 1.25 else _A4_PORTRAIT
    suffix = f"：{label}" if label else ""
    page_title, cont_title = f"复核页 · 原文第 {source_page} 页{suffix}", f"复核页（续）· 原文第 {source_page} 页{suffix}"
    doc_len = len(doc)
    pno = max(0, doc_len + 1 + insert_index) if insert_index < 0 else min(int(insert_index), doc_len)

    # 先在独立临时文档绘制并子集化中文字体再插入，避免把完整系统字体写进成品 PDF。
    tmp_doc = fitz.open()
    try:
        spec = _resolve_cjk_font(fitz)
        rtl_ctx = _resolve_rtl_font_context(fitz, spec, issues)
        main_page = tmp_doc.new_page(width=page_w, height=page_h)
        if spec.fontfile is not None:
            main_page.insert_font(fontname=spec.fontname, fontfile=str(spec.fontfile))
        body_top = _draw_header(main_page, fitz, spec, page_w=page_w, title=page_title, issues=issues, is_cont=False)
        table_top = _draw_comparison(
            main_page, fitz, spec, page_w=page_w, page_h=page_h, top_y=body_top, source_page=source_page,
            src_path=src_path, dst_path=dst_path, src_size=src_size, dst_size=dst_size, issues=issues,
        )
        footer_res = _MARGIN_BOTTOM + _FOOTER_FONT_SIZE * 1.42 * 2.0 + 14.0
        avail_first = max(40.0, page_h - footer_res - table_top)
        avail_cont = max(60.0, page_h - footer_res - 12.0 - (_MARGIN_TOP + 24.0))
        col_w = _column_widths(page_w, any_uncertain)
        plan = _choose_table_plan(
            fitz, spec, rtl_ctx, issues, col_w, avail_first=avail_first, avail_first_note=max(40.0, avail_first - 12.0),
            avail_cont=avail_cont, any_uncertain=any_uncertain,
        )
        has_cont = bool(plan.cont_rows)
        _draw_footer(main_page, fitz, spec, page_w=page_w, page_h=page_h, setting_hint=setting_hint,
                     page_note="第 1/2 页（下页续表）" if has_cont else "")
        _draw_table(main_page, fitz, spec, rtl_ctx, x0=_MARGIN_X, y0=table_top, col_w=col_w,
                    any_uncertain=any_uncertain, rows=plan.first_rows, fs=plan.first_fs)
        if has_cont and plan.cont_fs is not None:
            cont_page = tmp_doc.new_page(width=page_w, height=page_h)
            if spec.fontfile is not None:
                cont_page.insert_font(fontname=spec.fontname, fontfile=str(spec.fontfile))
            cont_top = _draw_header(cont_page, fitz, spec, page_w=page_w, title=cont_title, issues=issues, is_cont=True)
            _draw_footer(cont_page, fitz, spec, page_w=page_w, page_h=page_h, setting_hint=setting_hint, page_note="第 2/2 页")
            _draw_table(cont_page, fitz, spec, rtl_ctx, x0=_MARGIN_X, y0=cont_top, col_w=col_w,
                        any_uncertain=any_uncertain, rows=plan.cont_rows, fs=plan.cont_fs, omitted=plan.omitted)
        try:
            tmp_doc.subset_fonts()
        except Exception as exc:  # noqa: BLE001 - subsetting is a size optimization only
            logger.debug(f"[PDF 复核页] 中文字体子集化失败，保留完整字体：{exc!r}")
        doc.insert_pdf(tmp_doc, start_at=pno)
    finally:
        tmp_doc.close()
    return doc[pno]
