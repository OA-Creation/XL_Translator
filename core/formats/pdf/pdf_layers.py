"""PDF 里默认关着的图层：翻译时不读、不送翻，译文 PDF 里照样关着，内容不删。

图层（可选内容组，OCG）开着还是关着写在整份文件的目录里，不在页面里。逐页拷贝（PyMuPDF 的 insert_pdf、
pdfium 的 import_pages 和 page_as_xobject）只带走页面，不带目录，拷出来的那一页上关着的图层就全都显示出来，
作者故意藏的字跟着被翻译、被看见。

做法：动手之前在每个图层对象上记下它原来开还是关（_STATE）。图层对象会跟着页面一起拷走，拷完按这个记号把
目录补回去。没有关着的图层的文件不加记号，一个字节都不变。

没装「PDF 处理组件」（PyMuPDF）时补不了目录：有关着的图层的页，换成它显示出来的样子（一张图），见
picture_closed_pages。
"""

from __future__ import annotations

import io
import mmap
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_component import PdfComponentMissing, require_fitz

#: 图层对象上的记号，值是 /ON 或 /OFF。
_STATE = "XLTLayerState"
_REF = re.compile(r"(\d+) \d+ R\b")
_COMPARE_MAX_PIXELS = 4_000_000
#: 把 pdfium 的一页画成图，加到另一份 pdfium 文档末尾。
AddPicture = Callable[[Any, Any], None]


def _refs(text: str) -> list[int]:
    return [int(number) for number in _REF.findall(text)]


def _usage_states(doc: Any) -> dict[int, bool]:
    """图层自己写明「看的时候开/关」、并且目录要求照办（/AS 里的 View）的那些。"""
    states: dict[int, bool] = {}
    kind, value = doc.xref_get_key(doc.pdf_catalog(), "OCProperties/D/AS")
    if kind == "xref":
        value = doc.xref_object(_refs(value)[0], compressed=True)
    elif kind != "array":
        return states
    # 数组里的每一项可能又是引用，展开一层
    parts = re.findall(r"<<.*?>>", value, re.DOTALL)
    parts += [doc.xref_object(xref, compressed=True) for xref in _refs(re.sub(r"<<.*?>>", "", value, flags=re.DOTALL))]
    for part in parts:
        if not re.search(r"/Event\s*/View\b", part):
            continue
        for xref in _refs(part):
            state = doc.xref_get_key(xref, "Usage/View/ViewState")[1]
            if state in ("/ON", "/OFF"):
                states[xref] = state == "/ON"
    return states


def _negative_membership(doc: Any) -> set[int]:
    """「某个图层开着时反而不显示」的组合条件（OCMD）：图层全开着，里面的内容也可能是藏着的。"""
    found = set()
    for xref in range(1, doc.xref_length()):
        if doc.xref_get_key(xref, "Type")[1] == "/OCMD" and (
                doc.xref_get_key(xref, "P")[1] in ("/AllOff", "/AnyOff") or doc.xref_get_key(xref, "VE")[0] != "null"):
            found.add(xref)
    return found


def mark_layers(doc: Any) -> bool:
    """在 ``doc``（PyMuPDF 文档，只改内存）的图层上记下开关；没有藏着的内容时不动，返回 False。

    记过的不再记：译文 PDF 里的图层带着原来的记号。"""
    if doc.pdf_catalog() <= 0 or doc.xref_get_key(doc.pdf_catalog(), "OCProperties")[0] == "null":
        return False
    layers = doc.get_ocgs()
    if any(doc.xref_get_key(xref, _STATE)[0] != "null" for xref in layers):
        return True
    usage = _usage_states(doc)
    # get_ocgs 里的 on 掺了图层自己写的状态，不能用
    default = doc.get_layer() if doc.xref_get_key(doc.pdf_catalog(), "OCProperties/D")[0] != "null" else {}
    base_off = default.get("basestate") == "OFF"

    def shown(xref: int) -> bool:
        return xref not in default.get("off", ()) and (not base_off or xref in default.get("on", ()))

    # 只为设计用途（Intent 不含 View）的图层不影响显示
    closed = {xref for xref, info in layers.items()
              if not usage.get(xref, shown(xref)) and {"View", "All"} & set(info.get("intent") or ["View"])}
    if not closed and not _negative_membership(doc):
        return False
    for xref in layers:
        shut = xref in closed
        doc.xref_set_key(xref, _STATE, "/OFF" if shut else "/ON")
        if doc.xref_get_key(xref, "Usage/View/ViewState")[0] != "null":
            # MuPDF 和 pdfium 不管目录要不要求，都先看这一项：写成和真正的开关一致
            doc.xref_set_key(xref, "Usage/View/ViewState", "/OFF" if shut else "/ON")
    return True


def restore_layers(doc: Any) -> bool:
    """按记号把图层开关写回 ``doc`` 的目录；没有带记号的图层时不动，返回 False。"""
    on, off = [], []
    for xref in range(1, doc.xref_length()):
        state = doc.xref_get_key(xref, _STATE)[1]
        if state == "/OFF":
            off.append(xref)
        elif state == "/ON":
            on.append(xref)
    if not on and not off:
        return False

    def array(xrefs: list[int]) -> str:
        return "[" + " ".join(f"{xref} 0 R" for xref in xrefs) + "]"

    doc.xref_set_key(doc.pdf_catalog(), "OCProperties",
                     f"<</OCGs{array(on + off)}/D<</BaseState/ON/OFF{array(off)}/Order{array(on + off)}>>>>")
    return True


def copy_page(source: Any, index: int, target: Any) -> None:
    """把 ``source`` 的第 ``index`` 页（从 0 数）拷到 ``target`` 末尾，关着的图层照样关着。"""
    marked = mark_layers(source)
    target.insert_pdf(source, from_page=index, to_page=index)
    if marked:
        restore_layers(target)


def is_marked(path: Path) -> bool:
    """文件里有没有带记号的图层。记号所在的对象从不压缩（本软件存盘、pdfium 存盘都是），直接找字节。"""
    with open(path, "rb") as stream:
        if not os.fstat(stream.fileno()).st_size:
            return False
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return data.find(_STATE.encode()) >= 0


def restore_file(path: Path) -> None:
    """pdfium 拼好的 ``path`` 里有带记号的图层时，把开关补回目录。补不成就抛异常：不能交出一份露着的。"""
    if not is_marked(path):
        return
    with require_fitz().open(str(path), filetype="pdf") as doc:
        if restore_layers(doc):
            _save_over(doc, path)


def restore_then(replace: Callable[[Path, Path], None]) -> Callable[[Path, Path], None]:
    """拼好的文件换到交付位置之前，先把图层开关补回去。"""
    def run(staged: Path, target: Path) -> None:
        restore_file(staged)
        replace(staged, target)

    return run


def _save_over(doc: Any, path: Path) -> None:
    if doc.can_save_incrementally():
        doc.saveIncr()
        return
    staged = path.with_name(f"{path.name}.layers")
    try:
        doc.save(str(staged), encryption=1)  # PDF_ENCRYPT_KEEP
        doc.close()  # Windows 上开着的文件换不掉
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _pages_with_closed_layers(doc: Any) -> set[int]:
    """用到了藏着的图层的页（从 1 数）。顺着页面资源的引用找。"""
    wanted = _negative_membership(doc) | {
        xref for xref in doc.get_ocgs() if doc.xref_get_key(xref, _STATE)[1] == "/OFF"}
    links: dict[int, list[int]] = {}
    found = set()
    for index in range(doc.page_count):
        node = doc.page_xref(index)
        kind, value = doc.xref_get_key(node, "Resources")
        while kind == "null":  # 资源可以写在上一级
            kind, value = doc.xref_get_key(node, "Parent")
            if kind != "xref":
                break
            node = _refs(value)[0]
            kind, value = doc.xref_get_key(node, "Resources")
        waiting, seen = _refs(value), set()
        while waiting:
            xref = waiting.pop()
            if xref in seen:
                continue
            seen.add(xref)
            if xref in wanted:
                found.add(index + 1)
                break
            if xref not in links:
                links[xref] = _refs(doc.xref_object(xref, compressed=True))
            waiting.extend(links[xref])
    return found


def prepare_source(path: Path, add_picture: AddPicture) -> set[int]:
    """翻译前处理过程文件夹里的原文副本 ``path``；返回有关着的图层的页（从 1 数）。没有时文件不变。"""
    try:
        fitz = require_fitz()
    except PdfComponentMissing as exc:
        logger.debug(f"[PDF] 没有 PDF 处理组件，关着的图层按显示的样子换成图：{exc}")
        return picture_closed_pages(path, add_picture)
    with fitz.open(str(path), filetype="pdf") as doc:
        if doc.needs_pass or not mark_layers(doc):
            return set()
        pages = _pages_with_closed_layers(doc)
        _save_over(doc, path)
    return pages


def picture_closed_pages(path: Path, add_picture: AddPicture) -> set[int]:
    """没装组件时：拷出来和原来显示得不一样的页（有关着的图层），在 ``path`` 里换成它显示出来的样子。"""
    import pypdfium2 as pdfium

    source = pdfium.PdfDocument(str(path))
    result = pdfium.PdfDocument.new()
    changed: set[int] = set()
    staged = path.with_name(f"{path.name}.layers")
    try:
        plain = io.BytesIO()
        source.save(plain)  # 存出来的对象都不压缩
        if b"/OCProperties" not in plain.getvalue():
            return changed
        for index in range(len(source)):
            result.import_pages(source, pages=[index])
            page, copy = source[index], result[index]
            width, height = page.get_size()
            scale = min(1.0, (_COMPARE_MAX_PIXELS / max(1.0, width * height)) ** 0.5)
            same = _pixels(page, scale) == _pixels(copy, scale)
            copy.close()
            if not same:
                changed.add(index + 1)
                result.del_page(index)
                add_picture(page, result)
            page.close()
        if changed:
            result.save(str(staged))
    finally:
        result.close()
        source.close()
    if changed:
        os.replace(staged, path)
    return changed


def _pixels(page: Any, scale: float) -> bytes:
    bitmap = page.render(scale=scale, may_draw_forms=False, draw_annots=False)
    try:
        return bytes(bitmap.buffer)
    finally:
        bitmap.close()


def visible_text_lines(path: Path, max_pages: int) -> list[str] | None:
    """有关着的图层的文件（prepare_source 处理过的副本）里看得见的字，按行；别的文件返回 None，照原来的办法读。"""
    if not is_marked(path):
        return None
    with require_fitz().open(str(path), filetype="pdf") as doc:
        texts = [doc[index].get_text() for index in range(min(doc.page_count, max_pages))]
    return [line.strip() for text in texts for line in text.splitlines() if line.strip()]
