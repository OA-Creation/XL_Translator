"""书签和链接：译文 PDF、双语版和「更新译文」后的 PDF 里照样能点。

拼 PDF 时逐页导入，文件级的书签不会跟来；原位替换和整页图像翻译的页也没有原来的链接。所以拼好以后从原来那份里
读出来，按「原来第几页 → 现在第几页、占哪一块」（``Placement``）补上。书签标题换成 ``titles`` 里的译文（怎么来的见
``pdf_bookmark_titles``），没有的保留原文。

只补跳到本文件某一页的和打开网址的；打开别的文件、运行程序、脚本的不带。没有书签和链接的文件，一个字节都不动。
"""
from __future__ import annotations

import ctypes
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from loguru import logger

from core.formats.pdf.pdf_component import require_fitz

_WHOLE = (0.0, 0.0, 1.0, 1.0)
_MAX_DEPTH = 50
_Point = tuple[float, float]


@dataclass(frozen=True)
class Placement:
    """原来的一页（从 0 数）现在在哪页的哪一块：``box`` 是左、下、右、上，占整页的比例，按看到的方向。"""

    source: int
    target: int
    box: tuple[float, float, float, float] = _WHOLE
    #: 转 Word 重新排过版的页，内容不在原位：只当跳转的目的地，不补链接。
    same_layout: bool = True


@dataclass(frozen=True)
class _Goal:
    """去哪：网址，或本文件的一页。``point`` 是页上的位置（占整页的比例），没写明是 None（显示整页）。"""

    uri: bytes = b""
    page: int = -1
    point: _Point | None = None
    zoom: float = 0.0


@dataclass
class _Bookmark:
    level: int
    title: str
    closed: bool
    goal: _Goal | None


@dataclass
class _Navigation:
    bookmarks: list[_Bookmark] = field(default_factory=list)
    links: dict[int, list[tuple[_Point, _Point, _Goal]]] = field(default_factory=dict)


@dataclass(frozen=True)
class _Frame:
    """页面看得见的范围和旋转：PDF 坐标和「占整页的比例」互换。"""

    left: float
    bottom: float
    width: float
    height: float
    rotation: int

    @classmethod
    def of(cls, page: Any) -> _Frame:
        left, bottom, right, top = page.get_bbox()
        return cls(left, bottom, max(right - left, 1e-6), max(top - bottom, 1e-6), page.get_rotation() % 360)

    def share(self, x: float, y: float) -> _Point:
        u, v = (x - self.left) / self.width, (y - self.bottom) / self.height
        return {90: (v, 1 - u), 180: (1 - u, 1 - v), 270: (1 - v, u)}.get(self.rotation, (u, v))

    def place(self, share: _Point) -> _Point:
        u, v = share
        u, v = {90: (1 - v, u), 180: (1 - u, 1 - v), 270: (v, 1 - u)}.get(self.rotation, (u, v))
        return self.left + u * self.width, self.bottom + v * self.height


def segment_placements(first_page: int, last_page: int, start: int, count: int) -> list[Placement]:
    """转 Word 的一段：页数可能变了，按比例对到这一段里的页。页码从 1 数，``start`` 是现在的起始页（从 0 数）。"""
    pages = max(1, last_page - first_page + 1)
    return [Placement(first_page - 1 + offset, start + offset * count // pages, same_layout=False)
            for offset in range(pages)]


def carry(target: Path, parts: Sequence[tuple[Path, Sequence[Placement]]], titles: Mapping[str, str] | None = None) -> bool:
    """给拼好的 ``target`` 补上书签和链接。书签取自第一份有书签的，链接每份都补。补不成返回 False，文件原样不动。

    ``titles``：书签原来的标题 → 要写的标题。"""
    staged = target.with_name(f"{target.name}.links")
    try:
        found = [(_read(path), placements) for path, placements in parts]
        if not any(navigation.bookmarks or navigation.links for navigation, _placements in found):
            return True
        with closing(pdfium.PdfDocument(str(target))) as document:
            frames = [_frame(document, index) for index in range(len(document))]
        with require_fitz().open(str(target), filetype="pdf") as doc:
            for navigation, placements in found:
                _write_links(doc, navigation, placements, frames)
            for navigation, placements in found:
                if navigation.bookmarks:
                    for item in navigation.bookmarks:
                        item.title = (titles or {}).get(item.title, item.title)
                    _write_bookmarks(doc, navigation.bookmarks, _destinations(placements), frames)
                    break
            doc.save(str(staged))
        os.replace(staged, target)
        return True
    except Exception as exc:  # noqa: BLE001 - 没有书签和链接的译文照样能用，调用方会说明
        logger.opt(exception=exc).warning(f"[PDF] 书签和链接没能带过来：{target.name}")
        return False
    finally:
        try:
            staged.unlink(missing_ok=True)
        except OSError as exc:   # Windows 上可能正被杀毒软件占着：不能让译文因此交不出来
            logger.debug(f"[PDF] 补书签用的临时文件没能删掉：{exc!r}")


# ── 读 ─────────────────────────────────────────────


def read_bookmark_pages(document: Any) -> dict[str, int]:
    """每个书签标题跳去第几页（从 1 数），去别处的是 0。标题相同的算第一个。"""
    pages: dict[str, int] = {}
    for item in _read_bookmarks(document, {}):
        pages.setdefault(item.title, item.goal.page + 1 if item.goal else 0)
    return pages


def _frame(document: Any, index: int) -> _Frame:
    with closing(document[index]) as page:
        return _Frame.of(page)


def _read(path: Path) -> _Navigation:
    navigation = _Navigation()
    if path.suffix.lower() != ".pdf":   # 图片文件
        return navigation
    raw = pdfium.raw
    with closing(pdfium.PdfDocument(str(path))) as document:
        frames: dict[int, _Frame] = {}
        navigation.bookmarks = list(_read_bookmarks(document, frames))
        for index in range(len(document)):
            with closing(document[index]) as page:
                frame, position, link = _Frame.of(page), ctypes.c_int(0), raw.FPDF_LINK()
                while raw.FPDFLink_Enumerate(page, position, link):
                    rect = raw.FS_RECTF()
                    if _hidden(page, link) or not raw.FPDFLink_GetAnnotRect(link, rect):
                        continue
                    goal = _goal(document, frames, raw.FPDFLink_GetDest(document, link), raw.FPDFLink_GetAction(link))
                    if goal is not None:
                        navigation.links.setdefault(index, []).append(
                            (frame.share(rect.left, rect.bottom), frame.share(rect.right, rect.top), goal))
    return navigation


def _hidden(page: Any, link: Any) -> bool:
    raw = pdfium.raw
    annot = raw.FPDFLink_GetAnnot(page, link)
    if not annot:
        return False
    try:
        return bool(raw.FPDFAnnot_GetFlags(annot) & (2 | 32))   # 隐藏、屏幕上不显示
    finally:
        raw.FPDFPage_CloseAnnot(annot)


def _read_bookmarks(document: Any, frames: dict[int, _Frame], parent: Any = None, level: int = 1,
                    seen: set[int] | None = None) -> Iterator[_Bookmark]:
    raw, seen = pdfium.raw, set() if seen is None else seen
    item = raw.FPDFBookmark_GetFirstChild(document, parent)
    while item and level <= _MAX_DEPTH:
        address = ctypes.addressof(item.contents)
        if address in seen:   # 坏文件里书签可能互相绕圈
            return
        seen.add(address)
        size = raw.FPDFBookmark_GetTitle(item, None, 0)
        title = ctypes.create_string_buffer(size)
        raw.FPDFBookmark_GetTitle(item, title, size)
        yield _Bookmark(level, title.raw[:max(0, size - 2)].decode("utf-16-le", "replace"),
                        raw.FPDFBookmark_GetCount(item) < 0,
                        _goal(document, frames, raw.FPDFBookmark_GetDest(document, item), raw.FPDFBookmark_GetAction(item)))
        yield from _read_bookmarks(document, frames, item, level + 1, seen)
        item = raw.FPDFBookmark_GetNextSibling(document, item)


def _goal(document: Any, frames: dict[int, _Frame], dest: Any, action: Any) -> _Goal | None:
    raw = pdfium.raw
    kind = raw.FPDFAction_GetType(action) if action else raw.PDFACTION_UNSUPPORTED
    if kind == raw.PDFACTION_URI:
        size = raw.FPDFAction_GetURIPath(document, action, None, 0)
        uri = ctypes.create_string_buffer(size)
        raw.FPDFAction_GetURIPath(document, action, uri, size)
        return _Goal(uri=uri.value) if uri.value else None
    if kind not in (raw.PDFACTION_UNSUPPORTED, raw.PDFACTION_GOTO) or not dest:   # 别的文件、运行程序
        return None
    index = raw.FPDFDest_GetDestPageIndex(document, dest)
    if not 0 <= index < len(document):
        return None
    if index not in frames:
        frames[index] = _frame(document, index)
    x, y, zoom = _position(dest)
    if x is None and y is None:
        return _Goal(page=index)
    frame = frames[index]
    point = frame.share(frame.left if x is None else x, frame.bottom + frame.height if y is None else y)
    return _Goal(page=index, point=point, zoom=zoom)


def _position(dest: Any) -> tuple[float | None, float | None, float]:
    """目的地写明的横、纵位置（PDF 坐标）和放大倍数；没写的是 None 和 0。"""
    raw = pdfium.raw
    has = [ctypes.c_int() for _ in range(3)]
    value = [ctypes.c_float() for _ in range(3)]
    if raw.FPDFDest_GetLocationInPage(dest, *has, *value):
        x, y, zoom = (number.value if flag.value else None for flag, number in zip(has, value, strict=True))
        return x, y, zoom or 0.0
    count, params = ctypes.c_ulong(), (ctypes.c_float * 4)()
    view = raw.FPDFDest_GetView(dest, count, params)
    if view in (raw.PDFDEST_VIEW_FITH, raw.PDFDEST_VIEW_FITBH) and count.value:
        return None, params[0] or None, 0.0   # 写成 null（不指定）的，读出来是 0
    if view in (raw.PDFDEST_VIEW_FITV, raw.PDFDEST_VIEW_FITBV) and count.value:
        return params[0] or None, None, 0.0
    if view == raw.PDFDEST_VIEW_FITR and count.value == 4:
        return params[0], params[3], 0.0
    return None, None, 0.0


# ── 写 ─────────────────────────────────────────────


def _destinations(placements: Sequence[Placement]) -> dict[int, Placement]:
    first: dict[int, Placement] = {}
    for placement in placements:
        first.setdefault(placement.source, placement)
    return first


def _within(box: tuple[float, float, float, float], share: _Point) -> _Point:
    return box[0] + share[0] * (box[2] - box[0]), box[1] + share[1] * (box[3] - box[1])


def _entry(doc: Any, goal: _Goal, places: Mapping[int, Placement], frames: Sequence[_Frame]) -> tuple[str, str] | None:
    """写进书签或链接的那一项；跳去的页没有放进来时是 None。"""
    if goal.uri:
        return "A", f"<</S/URI/URI<{goal.uri.hex()}>>>"
    place = places.get(goal.page)
    if place is None:
        return None
    page = f"{doc.page_xref(place.target)} 0 R"
    if goal.point is None and place.same_layout:
        return "Dest", f"[{page}/Fit]"
    point = goal.point if goal.point is not None and place.same_layout else (0.0, 1.0)
    x, y = frames[place.target].place(_within(place.box, point))
    return "Dest", f"[{page}/XYZ {x:.2f} {y:.2f} {goal.zoom:g}]"


def _write_links(doc: Any, navigation: _Navigation, placements: Sequence[Placement], frames: Sequence[_Frame]) -> None:
    places = _destinations(placements)
    for place in placements:
        links = navigation.links.get(place.source) if place.same_layout else None
        if not links:
            continue
        frame, page_xref = frames[place.target], doc.page_xref(place.target)
        new: list[tuple[list[float], str, str]] = []
        for low, high, goal in links:
            entry = _entry(doc, goal, places, frames)
            if entry is None:
                continue
            (x0, y0), (x1, y1) = (frame.place(_within(place.box, corner)) for corner in (low, high))
            new.append(([min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)], *entry))
        kind, value = doc.xref_get_key(page_xref, "Annots")
        if kind == "xref":
            value = doc.xref_object(int(value.split()[0]), compressed=True)
        old = value.strip()[1:-1] if kind in ("xref", "array") else ""
        for xref in map(int, re.findall(r"(\d+) 0 R", old)):
            # 逐页导入时跟过来的同一条链接：换成新写的，免得留着跳不动的那条
            if doc.xref_get_key(xref, "Subtype")[1] == "/Link" and any(
                    _same(_rect(doc, xref), rect) for rect, _key, _value in new):
                old = re.sub(rf"(?<!\d){xref} 0 R", "", old)
        refs = []
        for rect, key, value in new:
            xref = doc.get_new_xref()
            corners = " ".join(f"{number:.2f}" for number in rect)
            doc.update_object(xref, f"<</Type/Annot/Subtype/Link/Rect[{corners}]/Border[0 0 0]/F 4/{key}{value}>>")
            refs.append(f"{xref} 0 R")
        doc.xref_set_key(page_xref, "Annots", f"[{old} {' '.join(refs)}]")


def _rect(doc: Any, xref: int) -> list[float]:
    """批注的位置；没写或读不出的，数目不是 4，和谁都不一样。"""
    kind, value = doc.xref_get_key(xref, "Rect")
    if kind == "xref":
        value = doc.xref_object(int(value.split()[0]), compressed=True)
    return [float(part) for part in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)", value)]


def _same(one: Sequence[float], other: Sequence[float]) -> bool:
    return len(one) == len(other) and all(abs(a - b) < 1 for a, b in zip(one, other, strict=True))


def _write_bookmarks(doc: Any, bookmarks: Sequence[_Bookmark], places: Mapping[int, Placement],
                     frames: Sequence[_Frame]) -> None:
    doc.set_toc([[item.level, item.title, -1] for item in bookmarks], collapse=0)
    for xref, item in zip(doc.get_outline_xrefs(), bookmarks, strict=True):
        entry = _entry(doc, item.goal, places, frames) if item.goal else None
        for key in ("A", "Dest"):
            doc.xref_set_key(xref, key, entry[1] if entry and entry[0] == key else "null")
        count = doc.xref_get_key(xref, "Count")[1]
        if item.closed and count.isdigit():
            doc.xref_set_key(xref, "Count", f"-{count}")
