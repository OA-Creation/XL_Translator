"""PDF 翻译方式（Beta 分支）：每一页走哪条路线。

五种处理：
- image   —— 整页图像翻译（原来的做法）：整页交给图像模型重新生成。
- babeldoc —— 段落重排（「段落重排组件」BabelDOC）：在原 PDF 上按段落排入译文，公式、图、
             表格线原样保留；逐页检查不过的页改走 word。
- inplace —— 原位替换（保留矢量）：在原 PDF 上删掉原文字形，按原位置写译文。
- word    —— 转成 Word 再翻译：连续几页可提取文字的页转成 .docx，走 Word 翻译
             流程，再转回 PDF 拼回原位；输出始终是 PDF（可另存一份 Word）。
- skip    —— 原样保留，不翻译。

设置只有两种（maple 2026-11-28）：「整页图像翻译」，或「按页自动选择」——程序逐页按类型选方式，
用户不再挑：可提取文字的页段落重排（没装组件、没通过检查的页转 Word），图纸和大幅面页原位
替换，扫描页整页图像翻译。首选在这一页用不了时（没有图像模型、原位替换不支持目标语言、转
Word 失败、本机没有 Word……）程序自己选保底：能用整页图像翻译就用，否则原样保留。

页面类型只看 PDF 本身（可见文字、矢量密度、页面尺寸），不调用模型。先看内容再看尺寸
（maple 2026-10-21）：扫描页不论多大都是扫描页；可提取文字的页放得进 Word 就按文字页
处理；线条密集、字都是零散标注的图纸页，以及大到放不进 Word 的文字页，才算「图纸和
大图」。成段正文配一张插图的页线条再密也是文字页（_PROSE_MIN_SHARE，反馈 #34）。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from core.parse_cache import register_memory_cache_clearer

ROUTE_IMAGE = "image"
ROUTE_INPLACE = "inplace"
ROUTE_WORD = "word"
# 段落重排（BabelDOC，见 core/pdf_babeldoc_pages.py）：可提取文字的页在原 PDF 上按段落排入译文；
# 没装组件或没通过逐页检查的页改走转 Word。
ROUTE_BABELDOC = "babeldoc"
ROUTE_SKIP = "skip"

KIND_TEXT = "text"          # 文字文档
KIND_DRAWING = "drawing"    # 图纸（大幅面，或字都是零散短标签）
KIND_SCAN = "scan"          # 扫描件（取不到可见文字）
KIND_MIXED = "mixed"
KIND_BLANK = "blank"

# 小页面上的图纸：CAD 出的图有成千上万段斜线和曲线（尺寸、填充、圆弧、符号），
# 文字文档只有表格线、下划线，加上 logo 也不过几十段。
_DRAWING_SLANTED_ITEMS = 1000
_DRAWING_ITEMS = 8000
_VISIBLE_MIN_CHARS = 20
# 一页正文配一张插图（流程图、函数曲线）：插图自己就有上千段曲线，只数线条会把整页判成
# 图纸，选了「图纸和大图：原样保留」时整页正文都不翻（反馈 #34，每页约 300 词正文配一张
# 1000 来段曲线的流程图）。图纸上的字是零散的短标注，说明栏那几行长字在整张图上只占一小块；
# 正文页的正文成段成行，占掉页面一大块。所以线条再密，正文行占到页面 15% 的页仍是文字页。
# 正文行：一行至少 20 个字母或汉字（「FIRE DOOR FD-1」「LEVEL +3.500」这类标注都不够）；
# 面积按行长 × 字号算。自造样例实测：165×242 mm 页配流程图，正文 300 词 25%、200 词约 16%、
# 150 词 12%；整页流程图配三行图注 2%；A4、A3 图纸带 15–30 行总说明 4–5%，说明写满整个
# 右栏（40 行）10–12%（pypdfium2 会把同一行上的几个标注连成一段，量得略多）。
_PROSE_LINE_MIN_LETTERS = 20
_PROSE_MIN_SHARE = 0.15
# 版式页：正文行占页面不到 12%。maple 12-07 的 63 页公开样本（pdf-routes cmp-now /
# cmp-inplace）：两栏论文 15%–44%，原位替换把段落拆碎、挤小字，段落重排好；幻灯片、宣传页、封面 2%–10%，原位替换
# 留着原来的字体和位置，更像原文。讲义、清单页 5%–11% 两种方式检查结果一样。
_LAYOUT_MAX_PROSE = 0.12
# 整页大图上叠着表格线的页（地勘报告的钻孔柱状图：一张位图铺满大半页，表头和分栏线
# 画在图上）：pdf2docx 把这张图往表格的每个格子里各复制一遍，一页转出几十页
# （maple 2026-10-31，322 页的报告转回 2581 页）。图上的字都在位图里，转 Word 也翻
# 不到。实测 60 页柱状图大图占 44–64%、压在图上的直线 41–152 条；正常页的大图上
# 至多零星几条线（个别页 102 条，误判只是改走保底方式）。
_IMAGE_GRID_MIN_AREA = 0.4
_IMAGE_GRID_MIN_LINES = 30
# 开关 pdf_scan_mixed_page（反馈 #43 第 2 页）：整页/大面积底图里嵌入大块扫描文档、顶层只叠少量可见文字。
# 结构门槛（零渲染开销）：可见字数 20–400、可见正文面积占比 <8%、最大图片 ≥50% 页面积且扣除可见文字后仍 ≥45%。
# 通过后再在 420px 灰度渲染图上掩码掉可见文字、裁掉 4% 边框，检查是否含白底黑字多行文档墨迹（≥6 条独立文本行带、
# 占高 ≥8%、白底 ≥55%、黑墨 1%–35%），避免把纯色/花边底图、渐变封面照片、柱状图误判为扫描页。
_MIXED_SCAN_MAX_VISIBLE = 400
_MIXED_SCAN_MAX_PROSE = 0.08
_MIXED_SCAN_MIN_IMAGE_SHARE = 0.50
_MIXED_SCAN_MIN_UNCOVERED_SHARE = 0.45
_MIXED_SCAN_RENDER_WIDTH = 420
_MIXED_SCAN_MARGIN = 0.04
_MIXED_SCAN_BRIGHT_MIN = 195
_MIXED_SCAN_DARK_MAX = 155
_MIXED_SCAN_CLEAR_MIN = 185
_MIXED_SCAN_MIN_BRIGHT_SHARE = 0.55
_MIXED_SCAN_MIN_DARK_SHARE = 0.01
_MIXED_SCAN_MAX_DARK_SHARE = 0.35
_MIXED_SCAN_ROW_BRIGHT_SHARE = 0.45
_MIXED_SCAN_ROW_TRANSITIONS = 10
_MIXED_SCAN_MIN_ROW_SHARE = 0.08
_MIXED_SCAN_MIN_BANDS = 6
# Word 的页面最大 22 英寸（55.88 cm）。长边超过它的文字页转不了 Word，按图纸处理。
WORD_MAX_PAGE_EDGE_PT = 22 * 72


#: 原位替换写不了这种目标语言时，页面改用保底方式的原因。
INPLACE_TARGET_UNSUPPORTED = "原位替换暂不支持该目标语言（文字需连写排版）"


def inplace_target_supported(target_lang: str) -> bool:
    """原位替换能不能译成这种语言：阿拉伯文、泰文、印度各文字等要连写或从右往左排的不能
    （见 core.pdf_vector.fonts）；中文、日文、韩文和用拉丁、西里尔、希腊字母的都可以。"""
    from core.pdf_vector.fonts import target_supported

    return target_supported(str(target_lang or ""))


def exceeds_word_page(width_pt: float, height_pt: float) -> bool:
    """这一页放不进 Word 的页面（A2 及更大的页都放不下）。"""
    return max(float(width_pt), float(height_pt)) > WORD_MAX_PAGE_EDGE_PT + 0.5


@dataclass
class PageKind:
    page_number: int
    kind: str
    oversized: bool
    words: int = 0
    vector_items: int = 0
    slanted_items: int = 0
    # 文字页里「整页大图上叠着表格线」的页：不转 Word（见 _IMAGE_GRID_MIN_AREA）。
    image_grid: bool = False
    # 正文行占页面的比例（见 _PROSE_MIN_SHARE）；有字、放得进 Word 的页都算（PyMuPDF 判断时；pdfium 那边只在
    # 线条密到够判图纸时算）。
    prose_share: float = 0.0
    # 版式页：成段的正文很少（幻灯片、宣传页、封面），见 _LAYOUT_MAX_PROSE。只在用 PyMuPDF
    # 判断时才标；按页自动选择译成中日韩时这类页先原位替换（page_route）。
    layout: bool = False
    # 伪乱码文本层（缺失 ToUnicode / PUA / 控制符乱码，Item 103 A-04）：静默降级为扫描/OCR 路线。
    garbled_text_layer: bool = False
    garbled_reason: str = ""


@dataclass
class DocumentKind:
    kind: str
    pages: list[PageKind] = field(default_factory=list)
    error: str = ""

    @property
    def page_count(self) -> int:
        return len(self.pages)

    def count(self, kind: str) -> int:
        return sum(1 for page in self.pages if page.kind == kind)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _dense_lines(items: int, slanted: int) -> bool:
    """线条密到像图纸（还要看正文占多少，见 _PROSE_MIN_SHARE）。"""
    return slanted >= _DRAWING_SLANTED_ITEMS or items >= _DRAWING_ITEMS


def prose_share_of(lines, page_area: float) -> float:
    """正文行占页面的比例。lines: (这一行的字母和汉字数, 这一行的面积)。"""
    if page_area <= 0:
        return 0.0
    area = sum(line_area for letters, line_area in lines if letters >= _PROSE_LINE_MIN_LETTERS)
    return min(1.0, max(0.0, area / page_area))


def _kind_from_counts(page_number: int, *, oversized: bool, visible: int, has_ink: bool,
                     words: int, items: int, slanted: int, prose_share: float = 0.0) -> PageKind:
    """Content first, size second: see the module docstring."""
    dense = _dense_lines(items, slanted)
    if visible < _VISIBLE_MIN_CHARS:
        # 没有看得见的文字：字画成线条的图纸（矢量密）还是图纸，其余是扫描件或空白页。
        if dense:
            return PageKind(page_number, KIND_DRAWING, oversized, words, items, slanted)
        return PageKind(page_number, KIND_SCAN if has_ink else KIND_BLANK, oversized, words, items, slanted)
    # 线条密、正文又少的才是图纸；成段正文配一张插图的页还是文字页（见 _PROSE_MIN_SHARE）。
    drawing = dense and prose_share < _PROSE_MIN_SHARE
    kind = KIND_DRAWING if drawing or oversized else KIND_TEXT
    return PageKind(page_number, kind, oversized, words, items, slanted, prose_share=prose_share)


def kept_by_setting_reason(*, short_mm: float, long_mm: float) -> str:
    """按设置原样保留的页（不是出了问题）：只剩整页图像翻译开着「跳过 A3 及更大的页面」这一种。

    按页自动选择没有「这类页原样保留」的选项（2026-11-28）：它保留的页都是用不了的（kept_reason）
    或空白页（blank_page），各有说明。"""
    return f"为大幅面（{short_mm:.0f}×{long_mm:.0f} mm），已开启「跳过 A3 及更大的页面」"


def needs_ocr(page: PageKind) -> bool:
    """原位替换这一页要不要跑文字识别（找画成线条、嵌在图片里的字）。

    能直接读到文字、线条也不密的页（文字页，或只因为放不进 Word 才算图纸的大页面）不跑：
    BitCloud E-001 这类大图纸上识别只认出符号乱码和公司标志，却要在慢电脑上多等几分钟
    （maple 2026-10-21）。线条密的图纸常有画成线条的字，读不到文字的页只能靠识别。
    """
    if page.kind == KIND_TEXT:
        return False
    dense = _dense_lines(page.vector_items, page.slanted_items)
    return not (page.kind == KIND_DRAWING and page.words > 0 and not dense)


def classify_page(page, page_number: int, *, oversized: bool) -> PageKind:
    """page: a PyMuPDF page.  ``oversized``: too large for a Word page (exceeds_word_page)."""
    from core.internal_switches import PDF_SCAN_HIDDEN_TEXT, PDF_SCAN_MIXED_PAGE, is_enabled
    from core.pdf_vector.hidden_text import largest_image_area, searchable_scan, text_visibility

    # 扫描件「可搜索 PDF」叠的隐形文字层（渲染模式 3、透明度 0）不算：看得见的字是像素。开关
    # pdf_scan_hidden_text 开着时，被后画的整页扫描图盖住的字也不算；扫描图上另加几个看得见的字
    # （页脚、水印字）的页仍是扫描页（core/pdf_vector/hidden_text.py）。
    hidden_scan = is_enabled(PDF_SCAN_HIDDEN_TEXT)
    mixed_scan = is_enabled(PDF_SCAN_MIXED_PAGE)
    vis = text_visibility(page, check_cover=hidden_scan)
    visible, unmapped = vis.visible, vis.unmapped
    searchable = False
    if hidden_scan and visible >= _VISIBLE_MIN_CHARS and searchable_scan(vis, abs(page.rect), largest_image_area(page)):
        searchable = True
        visible = 0
    garbled_text_layer = False
    garbled_reason = ""
    if visible >= _VISIBLE_MIN_CHARS:
        from core.pdf_vector.classify import assess_text_layer_health

        try:
            page_text = str(page.get_text("text") or "")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"读取页面文本层用于健康度检查失败：{exc!r}")
            page_text = ""
        health = assess_text_layer_health(
            page_text,
            unmapped_glyph_ratio=(unmapped / visible) if visible > 0 else 0.0,
        )
        if health.is_garbled:
            garbled_text_layer = True
            garbled_reason = health.reason
            visible = 0
            logger.info(f"[PDF] 第 {page_number} 页检出伪乱码文本层（{health.reason}），静默改道扫描/OCR 管线")
    items = slanted = 0
    drawings = []
    try:
        drawings = page.get_drawings()
        for path in drawings:
            for item in path["items"]:
                items += 1
                if item[0] == "c":
                    slanted += 1
                elif item[0] == "l" and abs(item[1].x - item[2].x) > 0.5 and abs(item[1].y - item[2].y) > 0.5:
                    slanted += 1
            if items >= _DRAWING_ITEMS or slanted >= _DRAWING_SLANTED_ITEMS:
                break  # 已经够判成图纸了，大图纸不必数完
    except Exception as exc:  # noqa: BLE001 - cannot read the vectors: judge by the text
        logger.debug(f"读取页面矢量线条失败，已忽略：{exc!r}")
        pass
    has_ink = bool(drawings) or garbled_text_layer
    image_grid = visible >= _VISIBLE_MIN_CHARS and _lines_over_big_image(page, drawings) >= _IMAGE_GRID_MIN_LINES
    if visible < _VISIBLE_MIN_CHARS and not has_ink:
        try:
            has_ink = searchable or bool(page.get_images(full=False))
        except Exception:  # noqa: BLE001
            has_ink = False
    words = (sum(1 for word in page.get_text("words") if any(ch.isalpha() for ch in word[4]))
             if visible >= _VISIBLE_MIN_CHARS else 0)
    prose_share = 0.0
    if words and (not oversized or mixed_scan):
        prose_share = prose_share_of(_text_lines(page), abs(page.rect))
    if (mixed_scan and visible >= _VISIBLE_MIN_CHARS and not _dense_lines(items, slanted)
            and is_mixed_scan_page_fitz(page, visible=visible, prose_share=prose_share, vis=vis)):
        visible = 0
        has_ink = True
        words = 0
        prose_share = 0.0
    kind = _kind_from_counts(page_number, oversized=oversized, visible=visible, has_ink=has_ink,
                             words=words, items=items, slanted=slanted, prose_share=prose_share)
    kind.image_grid = image_grid and kind.kind == KIND_TEXT
    kind.layout = (kind.kind == KIND_TEXT and not kind.image_grid and not oversized
                   and prose_share < _LAYOUT_MAX_PROSE)
    kind.garbled_text_layer = garbled_text_layer
    kind.garbled_reason = garbled_reason
    return kind


def _text_lines(page) -> list[tuple[int, float]]:
    """PyMuPDF 这一页每行文字：(字母和汉字数, 行宽 × 字号)。面积按字号算，不按字体自带的
    行高：各家字体的行高差得多，pdfium 那边量出来的也不一样（见 classify_page_pdfium）。"""
    lines: list[tuple[int, float]] = []
    for block in page.get_text("dict").get("blocks", ()):
        for line in block.get("lines", ()):
            spans = line.get("spans", ())
            letters = sum(1 for span in spans for ch in str(span.get("text", "")) if ch.isalpha())
            size = max((float(span.get("size", 0) or 0) for span in spans), default=0.0)
            x0, y0, x1, y1 = line.get("bbox", (0, 0, 0, 0))
            dir_x, dir_y = line.get("dir", (1, 0))
            # 竖排的行（dir 朝下）取高当行长
            length = abs(x1 - x0) if abs(dir_x) >= abs(dir_y) else abs(y1 - y0)
            lines.append((letters, length * size))
    return lines


def _lines_over_big_image(page, drawings: list) -> int:
    """页上最大的一张图占页面 ≥40% 时，压在这张图上的直线有几条；没有这样的图返回 0。

    只数直线（"l"）：柱状图的表头、分栏线都是直线；矩形是正文表格自己的格子。"""
    page_area = abs(page.rect)
    if page_area <= 0:
        return 0
    try:
        boxes = [page.rect & item["bbox"] for item in page.get_image_info()]
    except Exception:  # noqa: BLE001 - unreadable images: nothing to judge by
        return 0
    boxes = [box for box in boxes if not box.is_empty]
    if not boxes:
        return 0
    big = max(boxes, key=abs)
    if abs(big) < _IMAGE_GRID_MIN_AREA * page_area:
        return 0
    lines = 0
    for path in drawings:
        for item in path["items"]:
            if item[0] == "l" and big.contains((item[1] + item[2]) * 0.5):
                lines += 1
    return lines


def classify_page_pdfium(page, page_number: int, *, oversized: bool) -> PageKind:
    """没装「PDF 处理组件」时用随安装包分发的 pypdfium2 判断，规则同 classify_page。

    计数口径和 PyMuPDF 不完全一样（矩形按几条边计），但只用来分扫描页、空白页、可提取
    文字的页和图纸：没有组件时后两种都改用保底方式，差别不影响结果。
    """
    import ctypes

    import pypdfium2.raw as pdfium_c

    from core.internal_switches import PDF_SCAN_HIDDEN_TEXT, PDF_SCAN_MIXED_PAGE, is_enabled

    hidden_scan = is_enabled(PDF_SCAN_HIDDEN_TEXT)
    mixed_scan = is_enabled(PDF_SCAN_MIXED_PAGE)
    has_ink = False
    visible = items = slanted = curve_points = 0
    x, y = ctypes.c_float(), ctypes.c_float()
    # 开关 pdf_scan_hidden_text：看得见的字 (先后, 框, 字数) 和整页大图 (先后, 框)，用来认被后画的扫描图盖住的字。
    texts: list[tuple[int, tuple[float, float, float, float], int]] = []
    visible_boxes: list[tuple[float, float, float, float]] = []
    hidden = 0
    images: list[tuple[int, tuple[float, float, float, float], Any]] = []
    max_image_area = 0.0
    top_box: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    width, height = page.get_size()
    textpage = page.get_textpage()
    try:
        for order, obj in enumerate(page.get_objects(max_depth=8)):
            kind = obj.type
            if (hidden_scan or mixed_scan) and obj.level == 0:
                # 表单里的对象框是表单自己的坐标：整个表单按它在页上的框算
                top_box = _pdfium_box(obj)
            if kind == pdfium_c.FPDF_PAGEOBJ_FORM:
                continue
            if kind == pdfium_c.FPDF_PAGEOBJ_TEXT:
                # 扫描件「可搜索 PDF」叠的隐形文字层不算：看得见的字是像素。
                if pdfium_c.FPDFTextObj_GetTextRenderMode(obj.raw) != pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE:
                    # 返回的是 UTF-16 字节数，含结尾的两个零字节。
                    size = pdfium_c.FPDFTextObj_GetText(obj.raw, textpage.raw, None, 0)
                    count = max(0, (int(size) - 2) // 2)
                    if hidden_scan and _pdfium_transparent(obj):
                        hidden += count
                    else:
                        visible += count
                        if hidden_scan:
                            texts.append((order, top_box, count))
                        if mixed_scan and count > 0:
                            visible_boxes.append(_pdfium_box(obj) if obj.level == 0 else top_box)
                elif hidden_scan:
                    hidden += max(0, (int(pdfium_c.FPDFTextObj_GetText(obj.raw, textpage.raw, None, 0)) - 2) // 2)
                continue
            if mixed_scan and kind == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                box = _pdfium_box(obj) if obj.level == 0 else top_box
                clipped = (max(0.0, box[0]), max(0.0, box[1]), min(float(width), box[2]), min(float(height), box[3]))
                max_image_area = max(max_image_area, _box_area(clipped))
            if (hidden_scan and kind == pdfium_c.FPDF_PAGEOBJ_IMAGE
                    and _box_area(top_box) >= _COVER_PAGE_SHARE * width * height
                    and not pdfium_c.FPDFPageObj_HasTransparency(obj.raw)):
                images.append((order, top_box, obj))
            has_ink = True
            if kind != pdfium_c.FPDF_PAGEOBJ_PATH or items >= _DRAWING_ITEMS or slanted >= _DRAWING_SLANTED_ITEMS:
                continue
            last = None
            for index in range(pdfium_c.FPDFPath_CountSegments(obj.raw)):
                segment = pdfium_c.FPDFPath_GetPathSegment(obj.raw, index)
                if not segment or not pdfium_c.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y)):
                    continue
                point = (x.value, y.value)
                seg_type = pdfium_c.FPDFPathSegment_GetType(segment)
                if seg_type == pdfium_c.FPDF_SEGMENT_LINETO:
                    items += 1
                    if last is not None and abs(point[0] - last[0]) > 0.5 and abs(point[1] - last[1]) > 0.5:
                        slanted += 1
                elif seg_type == pdfium_c.FPDF_SEGMENT_BEZIERTO:
                    curve_points += 1
                    if curve_points % 3 == 0:  # 一段曲线三个点
                        items += 1
                        slanted += 1
                last = point
        if hidden_scan and images and texts:
            opaque: dict[int, bool] = {}

            def covers(later: int, image_box, image_obj, order: int, box) -> bool:
                if later <= order or not _box_inside(box, image_box):
                    return False
                if later not in opaque:
                    opaque[later] = _pdfium_image_opaque(page, image_obj)
                return opaque[later]

            covered = sum(count for order, box, count in texts
                          if any(covers(later, image_box, image_obj, order, box)
                                 for later, image_box, image_obj in images))
            visible -= covered
            hidden += covered
        if hidden_scan and visible >= _VISIBLE_MIN_CHARS and hidden >= 20 and visible * 4 <= hidden and images:
            # 扫描页叠着看不见的文字层，上面另有少量看得见的字（页脚、水印字）：仍是扫描页
            visible = 0
            has_ink = True
        text = textpage.get_text_bounded() if visible >= _VISIBLE_MIN_CHARS else ""
        garbled_text_layer = False
        garbled_reason = ""
        if visible >= _VISIBLE_MIN_CHARS and text:
            from core.pdf_vector.classify import assess_text_layer_health

            health = assess_text_layer_health(text)
            if health.is_garbled:
                garbled_text_layer = True
                garbled_reason = health.reason
                visible = 0
                has_ink = True
                text = ""
                logger.info(f"[PDF] 第 {page_number} 页检出伪乱码文本层（{health.reason}），静默改道扫描/OCR 管线")
        prose_share = 0.0
        want_mixed_prose = (mixed_scan and visible >= _VISIBLE_MIN_CHARS and visible <= _MIXED_SCAN_MAX_VISIBLE
                            and max_image_area >= _MIXED_SCAN_MIN_IMAGE_SHARE * float(width) * float(height))
        if text and ((not oversized and _dense_lines(items, slanted)) or want_mixed_prose):
            # 一行文字一个矩形；高按这行中间那个字的字号算（loose box 的高就是字号），与 PyMuPDF 同口径。
            lines = []
            box = pdfium_c.FS_RECTF()
            for index in range(textpage.count_rects()):
                left, bottom, right, top = textpage.get_rect(index)
                letters = sum(1 for ch in textpage.get_text_bounded(left, bottom, right, top) if ch.isalpha())
                char = pdfium_c.FPDFText_GetCharIndexAtPos(textpage.raw, (left + right) / 2, (bottom + top) / 2,
                                                           abs(right - left) / 2 + 1, abs(top - bottom) / 2 + 1)
                size = abs(top - bottom)
                if char >= 0 and pdfium_c.FPDFText_GetLooseCharBox(textpage.raw, char, ctypes.byref(box)):
                    size = abs(box.top - box.bottom) or size
                lines.append((letters, max(0.0, right - left) * size))
            prose_share = prose_share_of(lines, float(width) * float(height))
    finally:
        textpage.close()
    if (mixed_scan and visible >= _VISIBLE_MIN_CHARS and not _dense_lines(items, slanted)
            and _is_mixed_scan_page_pdfium(page, width=float(width), height=float(height), visible=visible,
                                           prose_share=prose_share, large_image_area=max_image_area,
                                           visible_boxes=visible_boxes)):
        visible = 0
        has_ink = True
        text = ""
        prose_share = 0.0
    words = sum(1 for token in (text or "").split() if any(ch.isalpha() for ch in token))
    result = _kind_from_counts(page_number, oversized=oversized, visible=visible, has_ink=has_ink,
                               words=words, items=items, slanted=slanted, prose_share=prose_share)
    result.garbled_text_layer = garbled_text_layer
    result.garbled_reason = garbled_reason
    return result


_COVER_PAGE_SHARE = 0.5  # 同 core/pdf_vector/hidden_text.py 的 COVER_MIN_PAGE_SHARE


def _mixed_scan_candidates_ok(
    *, visible: int, prose_share: float, page_area: float, large_image_area: float, text_area: float
) -> bool:
    """混合扫描页的快速结构门槛（零渲染开销）。"""
    if page_area <= 0 or visible < _VISIBLE_MIN_CHARS or visible > _MIXED_SCAN_MAX_VISIBLE:
        return False
    if prose_share >= _MIXED_SCAN_MAX_PROSE:
        return False
    if large_image_area < _MIXED_SCAN_MIN_IMAGE_SHARE * page_area:
        return False
    uncovered = max(0.0, large_image_area - min(text_area, page_area))
    return uncovered >= _MIXED_SCAN_MIN_UNCOVERED_SHARE * page_area


def image_has_scanned_text(image: Any, text_boxes_norm: Sequence[tuple[float, float, float, float]] = ()) -> bool:
    """掩码掉顶层可见文字后，页面渲染图内是否仍有白底黑字的多行扫描文档墨迹（开关 pdf_scan_mixed_page）。

    ``text_boxes_norm``：顶层可见文字框，左上原点归一化坐标 ``(x0, y0, x1, y1)`` ∈ [0, 1]。
    过滤：纯色/纸纹底图（dark ≈ 0）、花边边框（裁掉 4% 外缘后 dark < 1%）、封面照片/渐变（bright < 55%）、
    简单柱状图/色块（无多条由空白分隔的文本行带，bands < 6）。"""
    from PIL import Image, ImageDraw

    if image is None or image.width <= 0 or image.height <= 0:
        return False
    if image.mode == "RGBA":
        canvas = Image.new("RGB", image.size, (255, 255, 255))
        canvas.paste(image, mask=image.split()[3])
        image = canvas
    target_w = _MIXED_SCAN_RENDER_WIDTH
    target_h = max(1, int(round(image.height * (target_w / max(1, image.width)))))
    gray = image.convert("L").resize((target_w, target_h), Image.Resampling.BILINEAR)
    if text_boxes_norm:
        draw = ImageDraw.Draw(gray)
        for nx0, ny0, nx1, ny1 in text_boxes_norm:
            px0 = max(0, int(nx0 * target_w) - 3)
            py0 = max(0, int(ny0 * target_h) - 3)
            px1 = min(target_w, int(nx1 * target_w) + 3)
            py1 = min(target_h, int(ny1 * target_h) + 3)
            if px1 > px0 and py1 > py0:
                draw.rectangle((px0, py0, px1, py1), fill=255)
    mx = max(2, int(target_w * _MIXED_SCAN_MARGIN))
    my = max(2, int(target_h * _MIXED_SCAN_MARGIN))
    if target_w - 2 * mx <= 10 or target_h - 2 * my <= 10:
        return False
    crop = gray.crop((mx, my, target_w - mx, target_h - my))
    cw, ch = crop.size
    data = crop.tobytes()
    total_px = cw * ch
    if total_px <= 0:
        return False
    bright_share = sum(1 for px in data if px >= _MIXED_SCAN_BRIGHT_MIN) / total_px
    if bright_share < _MIXED_SCAN_MIN_BRIGHT_SHARE:
        return False
    dark_share = sum(1 for px in data if px <= _MIXED_SCAN_DARK_MAX) / total_px
    if dark_share < _MIXED_SCAN_MIN_DARK_SHARE or dark_share > _MIXED_SCAN_MAX_DARK_SHARE:
        return False
    text_rows: list[int] = []
    min_row_bright = _MIXED_SCAN_ROW_BRIGHT_SHARE * cw
    for row_y in range(ch):
        row = data[row_y * cw:(row_y + 1) * cw]
        if sum(1 for px in row if px >= _MIXED_SCAN_BRIGHT_MIN) < min_row_bright:
            continue
        in_ink = False
        transitions = 0
        for px in row:
            if not in_ink and px <= _MIXED_SCAN_DARK_MAX:
                in_ink = True
                transitions += 1
            elif in_ink and px >= _MIXED_SCAN_CLEAR_MIN:
                in_ink = False
                transitions += 1
        if transitions >= _MIXED_SCAN_ROW_TRANSITIONS:
            text_rows.append(row_y)
    if len(text_rows) / ch < _MIXED_SCAN_MIN_ROW_SHARE:
        return False
    bands = 0
    prev_y = -999
    for row_y in text_rows:
        if row_y - prev_y > 2:
            bands += 1
        prev_y = row_y
    return bands >= _MIXED_SCAN_MIN_BANDS


def is_mixed_scan_page_fitz(page, *, visible: int, prose_share: float, vis: Any = None) -> bool:
    """PyMuPDF 路径：判断带少量可见文字的页面是否在底层大图中嵌入了大块扫描文档（开关 pdf_scan_mixed_page）。"""
    from PIL import Image

    from core.pdf_component import require_fitz
    from core.pdf_vector.hidden_text import largest_image_area

    rect = page.rect
    width, height = float(rect.width), float(rect.height)
    page_area = abs(rect)
    large_image = largest_image_area(page)
    spans = [box for hidden, box, chars in (getattr(vis, "spans", None) or ()) if not hidden and chars > 0]
    if not spans:
        try:
            spans = [
                tuple(float(v) for v in (line.get("bbox") or (0, 0, 0, 0)))
                for block in page.get_text("dict").get("blocks", ())
                for line in block.get("lines", ())
            ]
        except Exception as exc:  # noqa: BLE001 - unreadable spans: play safe
            logger.debug(f"读取混合扫描页文字框失败：{exc!r}")
            return False
    text_area = sum(max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1]) for b in spans)
    if not _mixed_scan_candidates_ok(
        visible=visible, prose_share=prose_share, page_area=page_area, large_image_area=large_image, text_area=text_area
    ):
        return False
    try:
        fitz = require_fitz()
        scale = _MIXED_SCAN_RENDER_WIDTH / max(1.0, width)
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    except Exception as exc:  # noqa: BLE001 - cannot render: stay text page
        logger.debug(f"渲染混合扫描页低清预览失败：{exc!r}")
        return False
    ox, oy = float(rect.x0), float(rect.y0)
    norm_boxes = [((b[0] - ox) / width, (b[1] - oy) / height, (b[2] - ox) / width, (b[3] - oy) / height)
                  for b in spans if b[2] > b[0] and b[3] > b[1]]
    return image_has_scanned_text(image, norm_boxes)


def _is_mixed_scan_page_pdfium(
    page,
    *,
    width: float,
    height: float,
    visible: int,
    prose_share: float,
    large_image_area: float,
    visible_boxes: list[tuple[float, float, float, float]],
) -> bool:
    """pypdfium2 路径：判断带少量可见文字的页面是否在底层大图中嵌入了大块扫描文档（开关 pdf_scan_mixed_page）。"""
    page_area = float(width) * float(height)
    text_area = sum(_box_area(box) for box in visible_boxes)
    if not _mixed_scan_candidates_ok(
        visible=visible, prose_share=prose_share, page_area=page_area,
        large_image_area=large_image_area, text_area=text_area,
    ):
        return False
    try:
        bitmap = page.render(scale=_MIXED_SCAN_RENDER_WIDTH / max(1.0, width))
        try:
            image = bitmap.to_pil()
        finally:
            bitmap.close()
    except Exception as exc:  # noqa: BLE001 - cannot render: stay text page
        logger.debug(f"pdfium 渲染混合扫描页低清预览失败：{exc!r}")
        return False
    norm_boxes = [(b[0] / width, (height - b[3]) / height, b[2] / width, (height - b[1]) / height)
                  for b in visible_boxes if b[2] > b[0] and b[3] > b[1]]
    return image_has_scanned_text(image, norm_boxes)


def _pdfium_box(obj) -> tuple[float, float, float, float]:
    try:
        left, bottom, right, top = obj.get_pos()
    except Exception as exc:  # noqa: BLE001 - no bounds: the object covers nothing
        logger.debug(f"读取页面对象的框失败：{exc!r}")
        return (0.0, 0.0, 0.0, 0.0)
    return (float(left), float(bottom), float(right), float(top))


def _box_area(box: tuple[float, float, float, float]) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _box_inside(inner: tuple[float, float, float, float], outer: tuple[float, float, float, float]) -> bool:
    """inner 至少九成落在 outer 里（没有面积时看中心点）。"""
    whole = _box_area(inner)
    if whole <= 0:
        cx, cy = (inner[0] + inner[2]) / 2, (inner[1] + inner[3]) / 2
        return outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]
    both = (max(inner[0], outer[0]), max(inner[1], outer[1]), min(inner[2], outer[2]), min(inner[3], outer[3]))
    return _box_area(both) >= 0.9 * whole


def _pdfium_image_opaque(page, obj) -> bool:
    """这张图画出来不透明（不带透明蒙版）：半透明的整页水印图叠在正文上，字还看得见，不算盖住。
    pdfium 没有直接问蒙版的接口，按蒙版画一遍看有没有透明的像素（只在图压着字时才画）。"""
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    try:
        raw = pdfium_c.FPDFImageObj_GetRenderedBitmap(page.pdf.raw, page.raw, obj.raw)
        if not raw:
            return False
        bitmap = pdfium.PdfBitmap.from_raw(raw)
        try:
            if bitmap.format != pdfium_c.FPDFBitmap_BGRA:
                return True
            data = bytes(bitmap.buffer)
            row = bitmap.width * 4
            alpha = (data[3::4] if bitmap.stride == row
                     else b"".join(data[y * bitmap.stride + 3:y * bitmap.stride + row:4] for y in range(bitmap.height)))
            return not alpha or min(alpha) >= 250
        finally:
            bitmap.close()
    except Exception as exc:  # noqa: BLE001 - cannot tell: count the text as seen
        logger.debug(f"读取图片透明度失败：{exc!r}")
        return False


def _pdfium_transparent(obj) -> bool:
    """字的填充色透明度为 0（看不见）。"""
    import ctypes

    import pypdfium2.raw as pdfium_c

    r, g, b, a = (ctypes.c_uint() for _ in range(4))
    try:
        ok = pdfium_c.FPDFPageObj_GetFillColor(obj.raw, ctypes.byref(r), ctypes.byref(g), ctypes.byref(b),
                                               ctypes.byref(a))
    except Exception as exc:  # noqa: BLE001 - cannot tell: count it as seen
        logger.debug(f"读取文字颜色失败：{exc!r}")
        return False
    return bool(ok) and a.value == 0


def _classify_with_pdfium_and_sizes(
    path: str | Path,
    *,
    is_oversized,
) -> tuple[list[tuple[float, float]], list[PageKind], bool]:
    import pypdfium2 as pdfium

    from core.pdf_parse_cache import is_pdfium_doc_encrypted

    doc = pdfium.PdfDocument(str(path))
    try:
        doc_encrypted = is_pdfium_doc_encrypted(doc)
        sizes: list[tuple[float, float]] = []
        pages: list[PageKind] = []
        for index in range(len(doc)):
            page = doc[index]
            try:
                width, height = page.get_size()
                sizes.append((float(width), float(height)))
                pages.append(classify_page_pdfium(page, index + 1, oversized=is_oversized(width, height)))
            finally:
                page.close()
        return sizes, pages, doc_encrypted
    finally:
        doc.close()


def _classify_with_pdfium(path: str | Path, *, is_oversized) -> list[PageKind]:
    _sizes, pages, _encrypted = _classify_with_pdfium_and_sizes(path, is_oversized=is_oversized)
    return pages


def classify_pdfium_document_cached(path: str | Path) -> tuple[list[tuple[float, float]], list[PageKind]]:
    """Classify every page with pypdfium2 using the shared ``pdf.doc_kinds`` parse cache."""
    from core.pdf_parse_cache import get_or_build_pdf_doc_kinds

    return get_or_build_pdf_doc_kinds(
        path,
        engine="pdfium",
        builder=lambda: _classify_with_pdfium_and_sizes(path, is_oversized=exceeds_word_page),
    )


def classify_document(path: str | Path, *, is_oversized) -> DocumentKind:
    """Sort one PDF into text document / drawing / scan / mixed.

    ``is_oversized(width_pt, height_pt)``: pages too large for Word (text there counts as a drawing).
    """
    from core.parse_cache import parse_cache_enabled
    from core.pdf_component import is_available, require_fitz
    from core.pdf_parse_cache import get_or_build_pdf_doc_kinds, is_fitz_doc_encrypted

    use_cache = parse_cache_enabled() and is_oversized is exceeds_word_page
    try:
        if not is_available(refresh=True):
            if use_cache:
                _sizes, pages = classify_pdfium_document_cached(path)
            else:
                pages = _classify_with_pdfium(path, is_oversized=is_oversized)
        elif use_cache:
            def _build_fitz() -> tuple[list[tuple[float, float]], list[PageKind], bool]:
                fitz = require_fitz()
                with fitz.open(path) as doc:
                    doc_encrypted = is_fitz_doc_encrypted(doc)
                    sizes = [(float(page.rect.width), float(page.rect.height)) for page in doc]
                    classified = [
                        classify_page(
                            page,
                            index + 1,
                            oversized=exceeds_word_page(sizes[index][0], sizes[index][1]),
                        )
                        for index, page in enumerate(doc)
                    ]
                    return sizes, classified, doc_encrypted

            _sizes, pages = get_or_build_pdf_doc_kinds(path, engine="fitz", builder=_build_fitz)
        else:
            fitz = require_fitz()
            with fitz.open(path) as doc:
                pages = [
                    classify_page(page, index + 1, oversized=is_oversized(page.rect.width, page.rect.height))
                    for index, page in enumerate(doc)
                ]
    except Exception as exc:  # noqa: BLE001 - unreadable: let the page route handle it
        return DocumentKind(KIND_MIXED, [], error=str(exc))
    kinds = {page.kind for page in pages if page.kind != KIND_BLANK}
    if not kinds:
        kind = KIND_SCAN
    elif len(kinds) == 1:
        kind = next(iter(kinds))
    else:
        kind = KIND_MIXED
    return DocumentKind(kind, pages)


def page_route(pdf_settings, *, oversized_a3: bool, oversized: bool, page_kind: str, layout: bool = False) -> str:
    """The preferred route of one page of a file that is handled page by page.

    oversized_a3: the fixed A3 test behind the original 「跳过 A3 及更大的页面」.
    oversized:    too large for a Word page (exceeds_word_page).
    page_kind:    classify_page() of this page (text / drawing / scan / blank).
    layout:       PageKind.layout（版式页）：译成中日韩时先原位替换。

    Whether the preferred route can actually be used on this machine (image
    model set, target language, Word available...) is the runner's call; when it
    cannot, the page takes ``fallback_route``.
    """
    route = getattr(pdf_settings, "translation_route", ROUTE_IMAGE)
    if route == "auto":
        # 先看内容再看尺寸：扫描页不论多大都按扫描页；文字页放不进 Word 才按图纸。
        if page_kind == KIND_DRAWING or (page_kind == KIND_TEXT and oversized):
            return ROUTE_INPLACE
        if page_kind == KIND_TEXT:
            if layout and layout_inplace_first(pdf_settings):
                # 版式页先原位替换，没过检查再段落重排（PdfLayoutFirstMixin，core/pdf_layout_first.py）
                return ROUTE_INPLACE
            # 没装段落重排组件、没通过逐页检查的页由 runner 改走转 Word（core/pdf_babeldoc_pages.py）。
            return ROUTE_BABELDOC
        if page_kind == KIND_SCAN:
            return ROUTE_IMAGE
        return ROUTE_SKIP  # 空白页：原样放进去，不花钱
    # image: the original behaviour
    if oversized_a3 and bool(getattr(pdf_settings, "skip_oversized_pages", True)):
        return ROUTE_SKIP
    return ROUTE_IMAGE


def layout_inplace_first(pdf_settings) -> bool:
    """版式页先原位替换：只在译成中日韩时。拉丁文字比中文长，原位替换只能把字
    缩到一半左右（12-07 实测中译英约 48%），照旧先段落重排。"""
    from core.tm_terms import is_cjk_target

    return is_cjk_target(str(getattr(pdf_settings, "target_lang", "") or ""))


def fallback_route(*, oversized: bool, image_available: bool, scan_overlay: bool = False) -> str:
    """保底：首选用不了时，能用整页图像翻译就用；没有图像模型，或是大幅面页（会画糊），保留原样。

    scan_overlay：这一页是扫描页、可以识别后原位覆盖（scan_overlay_page）。这时用不了整页图像翻译就改走
    原位替换：识别出各行字、盖住原文、写上译文。不论页面多大：原位替换写的是矢量字，不会画糊。"""
    if image_available and not oversized:
        return ROUTE_IMAGE
    if scan_overlay:
        return ROUTE_INPLACE
    return ROUTE_SKIP


def scan_overlay_page(page: PageKind | None) -> bool:
    """扫描页没有图像模型时可以识别后原位覆盖（开关 pdf_scan_overlay_fallback）：只看真正的扫描页。

    文字层是乱码的页（字其实是画出来的字形，不是图片）不算，照旧保留原样；没判断过类型的页也不算。"""
    from core.internal_switches import PDF_SCAN_OVERLAY_FALLBACK, is_enabled

    return (page is not None and page.kind == KIND_SCAN and not page.garbled_text_layer
            and is_enabled(PDF_SCAN_OVERLAY_FALLBACK))


@dataclass(frozen=True)
class PageKindCounts:
    """按页自动选择会怎样处理一份 PDF：各类页几页（空白页不算）。图纸含放不进 Word 的大页，
    与 page_route 同一口径。"""

    text: int = 0
    drawing: int = 0
    scan: int = 0


_PAGE_KIND_CACHE: dict[tuple[str, int, int], PageKindCounts] = {}
_PAGE_KIND_CACHE_MAX = 256


def _clear_page_kind_cache() -> int:
    removed = len(_PAGE_KIND_CACHE)
    _PAGE_KIND_CACHE.clear()
    return removed


register_memory_cache_clearer(_clear_page_kind_cache)


def count_page_kinds(path: str | Path) -> PageKindCounts:
    """逐页分类，数出文字页、图纸、扫描页。用随安装包分发的 pypdfium2（没装组件时任务里也是
    这样判断的），不渲染、不调用模型。同一份文件（内容未变）复用共用解析缓存。
    读不了时抛异常，由调用方决定怎么说。"""
    from core.parse_cache import parse_cache_enabled

    file = Path(path)
    if parse_cache_enabled():
        _sizes, pages = classify_pdfium_document_cached(file)
        text = drawing = scan = 0
        for page in pages:
            if page.kind == KIND_DRAWING or (page.kind == KIND_TEXT and page.oversized):
                drawing += 1
            elif page.kind == KIND_TEXT:
                text += 1
            elif page.kind == KIND_SCAN:
                scan += 1
        return PageKindCounts(text=text, drawing=drawing, scan=scan)

    import pypdfium2 as pdfium

    stat = file.stat()
    key = (str(file), stat.st_size, stat.st_mtime_ns)
    cached = _PAGE_KIND_CACHE.get(key)
    if cached is not None:
        return cached
    text = drawing = scan = 0
    doc = pdfium.PdfDocument(str(file))
    try:
        for index in range(len(doc)):
            page = doc[index]
            try:
                width, height = page.get_size()
                oversized = exceeds_word_page(width, height)
                kind = classify_page_pdfium(page, index + 1, oversized=oversized).kind
            finally:
                page.close()
            if kind == KIND_DRAWING or (kind == KIND_TEXT and oversized):
                drawing += 1
            elif kind == KIND_TEXT:
                text += 1
            elif kind == KIND_SCAN:
                scan += 1
    finally:
        doc.close()
    counts = PageKindCounts(text=text, drawing=drawing, scan=scan)
    if len(_PAGE_KIND_CACHE) >= _PAGE_KIND_CACHE_MAX:
        _PAGE_KIND_CACHE.pop(next(iter(_PAGE_KIND_CACHE)))
    _PAGE_KIND_CACHE[key] = counts
    return counts
