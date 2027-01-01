"""转 Word 的正文段：pdf2docx 转坏了的页，以及转回 PDF 后页数暴增的段。

maple 2026-10-31 的地勘报告：322 页整本转 Word，转回 2581 页，页码全部错开。两种转坏：
- 钻孔柱状图（一张大图上叠着表格线）：pdf2docx 把整张图往表格的每个格子里各塞一份，
  一页里同一张图出现 360–564 次，转回 PDF 一页变成几十页；
- 岩芯图：拆成一千多个浮动碎块（wp:anchor），在 Word 里叠成几页残线。
正常页里同一张图至多出现 4 次，浮动块至多 21 个。

第一种多数在转换前就认得出来（core.pdf_routes 的 image_grid）；这里在转完、翻译之前逐页
再查一次，查出的页抽出来按保底方式处理，其余页重新转。最后一道：整段转回的 PDF 页数
比原文多出太多，就不拼进成品。
"""
from __future__ import annotations

import re
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from loguru import logger
from lxml import etree

from core.formats.pdf.pdf_component import require_fitz

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A_BLIP = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
_V_IMAGEDATA = "{urn:schemas-microsoft-com:vml}imagedata"
_WP_ANCHOR = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}anchor"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

#: 一页里同一张图被引用超过这么多次，算转坏了（正常页 ≤4，转坏的页 ≥360）。
MAX_SAME_IMAGE_PER_PAGE = 50
#: 一页里的浮动块超过这么多个，算转坏了（正常页 ≤21，转坏的页 ≥1011）。
MAX_ANCHORS_PER_PAGE = 300
#: 转回的 PDF 最多可以比原文多几页：中文换行后表格、照片挤到下一页是常事
#: （实测 260 页正文转回 292 页），多出一半以上就是转坏了。
SEGMENT_PAGE_GROWTH = 1.5
SEGMENT_PAGE_SLACK = 3

#: 页面路线说明里的原因（后面接「，改用整页图像翻译」）。界面按原文查 i18n 词条。
REASON_IMAGE_GRID = "整页图片上叠有表格线，不适合转成 Word"
REASON_BROKEN_PAGE = "转成 Word 后版面出错"
REASON_PAGE_GROWTH = "转回的 PDF 页数比原文多出太多"
#: 找得到每页原文在转回的 PDF 里的位置时，逐页看：一页原文缩到最小字号仍占了不止一页
#: （2026-11-29 起，以前整段多出一半才退，拼进去后面的页码全错开）。
REASON_PAGE_SPLIT = "转回后一页变成了几页"
#: 转回的页逐页和原文比没通过（core.pdf_babeldoc_check：上下标压平、图和框线丢了……），后面括号里写原因。
WORD_CHECK_FAILED = "经 Word 重新排版没通过检查"


def _section_starts_page(sect_pr) -> bool:
    kind = sect_pr.find(f"{_W}type")
    value = kind.get(f"{_W}val") if kind is not None else "nextPage"
    return value in ("nextPage", "oddPage", "evenPage")


def docx_page_stats(docx_path: Path) -> list[tuple[int, int]]:
    """转出的 .docx 每一页的（同一张图最多被引用几次, 浮动块个数）。

    pdf2docx 每页开一个「新页」分节，页内的分栏是「连续」分节；分节的开始方式记在
    结束这一节的 sectPr 里。逐个顶层块流式读，166 MB 的文件也不整份载入。"""
    sections: list[tuple[bool, Counter, int]] = []
    refs: Counter = Counter()
    anchors = 0
    with zipfile.ZipFile(docx_path) as archive, archive.open("word/document.xml") as stream:
        for _event, element in etree.iterparse(stream, events=("end",)):
            parent = element.getparent()
            if parent is None or parent.tag != f"{_W}body":
                continue
            for blip in element.iter(_A_BLIP):
                refs[blip.get(f"{_R}embed") or blip.get(f"{_R}link") or ""] += 1
            for image in element.iter(_V_IMAGEDATA):
                refs[image.get(f"{_R}id") or ""] += 1
            anchors += sum(1 for _ in element.iter(_WP_ANCHOR))
            sect_pr = element if element.tag == f"{_W}sectPr" else element.find(f"{_W}pPr/{_W}sectPr")
            if sect_pr is not None:
                sections.append((_section_starts_page(sect_pr), refs, anchors))
                refs, anchors = Counter(), 0
            element.clear()
            while element.getprevious() is not None:
                del parent[0]
    if refs or anchors:
        sections.append((False, refs, anchors))
    pages: list[tuple[Counter, int]] = []
    for index, (starts_page, section_refs, section_anchors) in enumerate(sections):
        if index == 0 or starts_page or not pages:
            pages.append((Counter(), 0))
        page_refs, page_anchors = pages[-1]
        page_refs.update(section_refs)
        pages[-1] = (page_refs, page_anchors + section_anchors)
    return [(max(page_refs.values(), default=0), page_anchors) for page_refs, page_anchors in pages]


def broken_docx_pages(docx_path: Path, page_count: int) -> list[int]:
    """转坏了的页（从 1 数，按这一段的页序）。分节对不上原文页数时认不出是哪页，返回空，
    交给最后一道页数检查。"""
    try:
        stats = docx_page_stats(docx_path)
    except Exception as exc:  # noqa: BLE001 - an unreadable file is the converter's failure, not ours
        logger.warning(f"[PDF] 检查转出的 Word 失败：{exc!r}")
        return []
    if len(stats) != page_count:
        logger.info(f"[PDF] 转出的 Word 有 {len(stats)} 个分页节，原文 {page_count} 页，不逐页检查")
        return []
    return [index for index, (same_image, anchors) in enumerate(stats, start=1)
            if same_image > MAX_SAME_IMAGE_PER_PAGE or anchors > MAX_ANCHORS_PER_PAGE]


def lost_text_pages(docx_path: Path, pdf_path: Path) -> list[int]:
    """有字没转出来的页（从 1 数）。pdf2docx 只转平排和从下往上排的字，别的方向直接不要，也不说：整页横放的页一个字
    不剩，在段首时连这一页也没有。有倒着、从上往下排的字的页、整页的行都不见了的页，都算；斜着的字（水印）不算。"""
    def plain(text: str) -> str:
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))

    try:
        parts = []
        with zipfile.ZipFile(docx_path) as archive:
            for name in archive.namelist():
                if re.fullmatch(r"word/(?:document|header\d*|footer\d*)\.xml", name):
                    parts += [node.text or "" for node in etree.fromstring(archive.read(name)).iter(f"{_W}t")]
        converted = plain("".join(parts))
        dropped: set[int] = set()
        pages: list[set[str]] = []
        fitz = require_fitz()
        with fitz.open(str(pdf_path)) as doc:
            for number, page in enumerate(doc, start=1):
                turn = fitz.Matrix(*tuple(page.rotation_matrix)[:4], 0, 0)  # 读出的方向没算页面自己的旋转
                pages.append(set())
                for line in (line for block in page.get_text("dict")["blocks"] for line in block.get("lines", ())):
                    text, (dx, dy) = plain("".join(span["text"] for span in line["spans"])), fitz.Point(line["dir"]) * turn
                    letters = sum(ch.isalpha() for ch in text)
                    if abs(dy) < 0.01 < dx or abs(dx) < 0.01 < -dy:
                        if letters >= 4:
                            pages[-1].add(text)
                    elif letters >= 2 and min(abs(dx), abs(dy)) < 0.01:
                        dropped.add(number)
        seen = Counter(text for lines in pages for text in lines)
        missing = {text for text in seen if text not in converted and text[::-1] not in converted}
        if converted and len(missing) == len(seen):
            return sorted(dropped)  # 转出了字、平排的行却一行都对不上：两边写法不同，比不了
        own = [{text for text in lines if seen[text] == 1} for lines in pages]  # 别的页也有的行说明不了这一页还在
        return sorted(dropped | {number for number, lines in enumerate(own, start=1) if lines and lines <= missing})
    except Exception as exc:  # noqa: BLE001 - an unreadable file is the converter's failure, not ours
        logger.warning(f"[PDF] 核对转出的 Word 少没少字失败：{exc!r}")
        return []


def watermarked_pages(pdf_path: Path, pages: list[int]) -> list[int]:
    """``pages``（从 1 数）里有斜向水印的。pdf2docx 不转斜着的字。只认字排得长的（页面短边的五分之一以上）和同一句
    重复三次以上的：图里斜着的小标签随图截成了图片，没有丢。"""
    found: list[int] = []
    try:
        with require_fitz().open(str(pdf_path)) as doc:
            for number in pages:
                page = doc[number - 1]
                long_enough = min(page.rect.width, page.rect.height) / 5
                slanted: Counter[str] = Counter()
                for line in (line for block in page.get_text("dict")["blocks"] for line in block.get("lines", ())):
                    text, (dx, dy) = "".join(span["text"] for span in line["spans"]).strip(), line["dir"]
                    if min(abs(dx), abs(dy)) < 0.05 or sum(ch.isalpha() for ch in text) < 2:
                        continue
                    x0, y0, x1, y1 = line["bbox"]
                    slanted[text] += 3 if max(x1 - x0, y1 - y0) >= long_enough else 1
                if any(count >= 3 for count in slanted.values()):
                    found.append(number)
    except Exception as exc:  # noqa: BLE001 - only a log line depends on it
        logger.warning(f"[PDF] 没能查看原文有没有斜向水印：{exc!r}")
    return found


def note_lost_watermarks(log: Callable[[str, str], None], name: str, pdf_path: Path, pages: list[int]) -> None:
    if lost := watermarked_pages(pdf_path, pages):
        log("WARN", f"[{name}] 第 {'、'.join(str(number) for number in lost)} 页的斜向水印经 Word 重新排版后没有保留。")


def segment_grew_too_much(source_pages: int, output_pages: int) -> bool:
    """整段转回 PDF 的页数是不是多得不正常。"""
    return output_pages > max(source_pages * SEGMENT_PAGE_GROWTH, source_pages + SEGMENT_PAGE_SLACK)


def page_spans(starts: list[int], output_pages: int) -> list[int]:
    """每页原文在转回的 PDF 里占了几页。``starts``：每页原文从第几页开始（从 0 数，
    core.pdf_word_fit.page_starts）。"""
    return [end - start for start, end in zip(starts, [*starts[1:], output_pages])]


class BrokenPagesError(Exception):
    """pdf2docx 把这一段里的某几页转坏了；``pages`` 从 1 数，按这一段的页序。"""

    def __init__(self, pages: list[int]):
        super().__init__(f"broken pages: {pages}")
        self.pages = pages
