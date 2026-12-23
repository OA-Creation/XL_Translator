"""PDF 里默认关着的图层：翻译时不读、不送翻，译文 PDF 里照样关着，内容不删。

图层（可选内容组，OCG）开着还是关着写在整份文件的目录里，不在页面里。逐页拷贝（PyMuPDF 的 insert_pdf、
pdfium 的 import_pages 和 page_as_xobject）只带走页面，不带目录，拷出来的那一页上关着的图层就全都显示出来，
作者故意藏的字跟着被翻译、被看见。

做法：动手之前在每个图层对象上记下它原来开还是关（_STATE）。图层对象会跟着页面一起拷走，拷完按这个记号把
目录补回去。没有关着的图层的文件不加记号，一个字节都不变。

译文 PDF 里留着记号，用户可以在阅读器里再改开关，所以只要文件有目录就按目录重新记，旧记号不算数。以前的版本拼出来的
译文既没有目录也没有记号，按图层名从原文取回开关（layer_states）。

没装「PDF 处理组件」（PyMuPDF）时补不了目录：有关着的图层的页，换成它显示出来的样子（一张图），见
picture_closed_pages。
"""

from __future__ import annotations

import io
import mmap
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from loguru import logger

from core.formats.pdf.pdf_component import PdfComponentMissing, require_fitz

#: 图层对象上的记号，值是 /ON 或 /OFF。
_STATE = "XLTLayerState"
_REF = re.compile(r"(\d+) \d+ R\b")
_NEGATIVE = re.compile(r"/P\s*/(?:AllOff|AnyOff)\b|/VE\b")
OLD_LAYERS_WARNING = ("这份译文有几页是旧版本翻的，原文里关着的图层现在已经重新关上；但旧版本可能把里面的字也译了出来，"
                      "写在页面上。要去掉这些字，请把整份文件重新翻译一次。")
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


def _negative_membership(doc: Any, xrefs: Iterable[int]) -> set[int]:
    """「某个图层开着时反而不显示」的组合条件（OCMD）写在哪些对象里：图层全开着，里面的内容也可能是藏着的。

    条件可以是单独的对象，也可以直接写在页面资源里，所以看整个对象的文字。"""
    found = set()
    for xref in xrefs:
        text = doc.xref_object(xref, compressed=True)
        if "/OCMD" in text and _NEGATIVE.search(text):
            found.add(xref)
    return found


def _has_catalog(doc: Any) -> bool:
    return doc.pdf_catalog() > 0 and doc.xref_get_key(doc.pdf_catalog(), "OCProperties")[0] != "null"


def _set_state(doc: Any, xref: int, shown: bool) -> None:
    state = "/ON" if shown else "/OFF"
    doc.xref_set_key(xref, _STATE, state)
    if doc.xref_get_key(xref, "Usage/View/ViewState")[0] != "null":
        # MuPDF 和 pdfium 不管目录要不要求，都先看这一项：写成和真正的开关一致
        doc.xref_set_key(xref, "Usage/View/ViewState", state)


def mark_layers(doc: Any, *, negative: bool = False) -> bool:
    """按目录里现在的开关，在 ``doc``（PyMuPDF 文档，只改内存）的图层上重新记下开关。

    没有关着的图层时去掉旧记号，返回 False。``negative``：有反过来的组合条件，图层全开着也要记。"""
    if not _has_catalog(doc):
        return False
    layers = doc.get_ocgs()
    usage = _usage_states(doc)
    # get_ocgs 里的 on 掺了图层自己写的状态，不能用
    default = doc.get_layer() if doc.xref_get_key(doc.pdf_catalog(), "OCProperties/D")[0] != "null" else {}
    base_off = default.get("basestate") == "OFF"

    def shown(xref: int) -> bool:
        return xref not in default.get("off", ()) and (not base_off or xref in default.get("on", ()))

    # 只为设计用途（Intent 不含 View）的图层不影响显示
    closed = {xref for xref, info in layers.items()
              if not usage.get(xref, shown(xref)) and {"View", "All"} & set(info.get("intent") or ["View"])}
    if not closed and not negative:
        _forget_marks(doc, layers)
        return False
    for xref in layers:
        _set_state(doc, xref, xref not in closed)
    return True


def _forget_marks(doc: Any, xrefs: Iterable[int]) -> bool:
    old = [xref for xref in xrefs if doc.xref_get_key(xref, _STATE)[0] != "null"]
    for xref in old:
        doc.xref_set_key(xref, _STATE, "null")
    return bool(old)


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
    before = target.xref_length()
    marked = mark_layers(source)
    target.insert_pdf(source, from_page=index, to_page=index)
    if not marked and _has_catalog(source):
        # 图层全开着：反过来的组合条件只在拷来的这一页里找，不必每页把整份原文扫一遍
        new = range(before, target.xref_length())
        if _negative_membership(target, new):
            marked = True
            for xref in new:
                if _type(target, xref) == "/OCG":
                    _set_state(target, xref, True)
    if marked:
        restore_layers(target)


def _type(doc: Any, xref: int) -> str:
    return doc.xref_get_key(xref, "Type")[1]


def layer_states(source: Path | Any) -> dict[str, bool]:
    """``source``（路径，或已打开的文档：会在内存里重新记号）的图层名 → 现在开不开。没有目录时是空的。

    同名的图层有一个关着就算关着：宁可少显示，不能把藏的露出来。"""
    if isinstance(source, Path):
        try:
            fitz = require_fitz()
        except PdfComponentMissing as exc:
            logger.debug(f"[PDF] 没有 PDF 处理组件，读不了图层：{exc}")
            return {}
        with fitz.open(str(source), filetype="pdf") as doc:
            return layer_states(doc)
    if not _has_catalog(source):
        return {}
    mark_layers(source, negative=bool(_negative_membership(source, range(1, source.xref_length()))))
    states: dict[str, bool] = {}
    for xref in source.get_ocgs():
        name = source.xref_get_key(xref, "Name")[1]
        states[name] = states.get(name, True) and source.xref_get_key(xref, _STATE)[1] != "/OFF"
    return states


def apply_states(doc: Any, states: dict[str, bool], *, unmarked_only: bool = False) -> int:
    """按图层名给 ``doc`` 里的图层记号，返回记了几个。"""
    count = 0
    if states:
        for xref in range(1, doc.xref_length()):
            if _type(doc, xref) != "/OCG" or unmarked_only and doc.xref_get_key(xref, _STATE)[0] != "null":
                continue
            shown = states.get(doc.xref_get_key(xref, "Name")[1])
            if shown is not None:
                _set_state(doc, xref, shown)
                count += 1
    return count


def is_marked(path: Path) -> bool:
    """文件里有没有带记号的图层。记号所在的对象从不压缩（本软件存盘、pdfium 存盘都是），直接找字节。"""
    with open(path, "rb") as stream:
        if not os.fstat(stream.fileno()).st_size:
            return False
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return data.find(_STATE.encode()) >= 0


def has_layers(path: Path) -> bool:
    """PDF 的目录里有没有图层；确认不了时当作有。"""
    try:
        with require_fitz().open(str(path), filetype="pdf") as doc:
            if doc.pdf_catalog() > 0:
                return _has_catalog(doc)
    except Exception as exc:  # noqa: BLE001 - 没装组件或文件有损坏，换 pdfium 再看一次
        logger.debug(f"[PDF] 用 pdfium 查有没有图层：{exc!r}")
    try:
        return b"/OCProperties" in _plain_bytes(path)
    except Exception as exc:  # noqa: BLE001 - 确认不了就不能说没有
        logger.debug(f"[PDF] 两边都打不开，直接看文件内容有没有图层：{exc!r}")
        # 目录要么明写在文件里，要么在压缩的对象流里；加密不影响这些名字
        raw = path.read_bytes()
        return b"/OCProperties" in raw or b"/ObjStm" in raw


def _plain_bytes(path: Path) -> bytes:
    """pdfium 重新存一遍的内容：对象都不压缩，可以直接找字节。"""
    import pypdfium2 as pdfium

    source = pdfium.PdfDocument(str(path))
    try:
        plain = io.BytesIO()
        source.save(plain)
        return plain.getvalue()
    finally:
        source.close()


def restore_file(path: Path, states: dict[str, bool] | None = None) -> bool:
    """拼好的 ``path`` 里有带记号的图层时，把开关补回目录。补不成就抛异常：不能交出一份露着的。

    ``states``：原文的图层开关（layer_states），给以前的版本拷出来、没有记号的图层用。用上了返回 True：
    那几页是旧版本翻的，藏着的字可能已经翻出来写在了页面上。"""
    states = states or {}
    if not is_marked(path) and all(states.values()):
        return False
    adopted = 0

    def restore(doc: Any) -> bool:
        nonlocal adopted
        adopted = apply_states(doc, states, unmarked_only=True)
        return restore_layers(doc)

    _edit(path, restore)
    return adopted > 0


def restore_then(replace: Callable[[Path, Path], None]) -> Callable[[Path, Path], None]:
    """拼好的文件换到交付位置之前，先把图层开关补回去。"""
    def run(staged: Path, target: Path) -> None:
        restore_file(staged)
        replace(staged, target)

    return run


def _edit(path: Path, change: Callable[[Any], bool]) -> None:
    """打开 ``path``，``change`` 返回 True 就存回去。

    能增量存就增量存；不能时（交叉引用表坏了等）另存一份，等文件关上再换：Windows 上开着的文件换不掉。"""
    staged = path.with_name(f"{path.name}.layers")
    try:
        with require_fitz().open(str(path), filetype="pdf") as doc:
            if not change(doc):
                return
            if doc.can_save_incrementally():
                doc.saveIncr()
                return
            doc.save(str(staged), encryption=1)  # PDF_ENCRYPT_KEEP
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _pages_with_closed_layers(doc: Any, negative: set[int]) -> set[int]:
    """用到了藏着的图层的页（从 1 数）。顺着页面资源的引用找。"""
    wanted = negative | {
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
        if node in wanted:  # 组合条件直接写在这一页的资源里
            found.add(index + 1)
            continue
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
        require_fitz()
    except PdfComponentMissing as exc:
        logger.debug(f"[PDF] 没有 PDF 处理组件，关着的图层按显示的样子换成图：{exc}")
        return picture_closed_pages(path, add_picture)
    pages: set[int] = set()

    def prepare(doc: Any) -> bool:
        old = is_marked(path)
        if doc.needs_pass or not _has_catalog(doc) and not old:
            return False
        every = range(1, doc.xref_length())
        stale = old and _forget_marks(doc, every)
        negative = _negative_membership(doc, every)
        if not mark_layers(doc, negative=bool(negative)):
            return stale
        pages.update(_pages_with_closed_layers(doc, negative))
        return True

    _edit(path, prepare)
    return pages


def _no_picture(_page: Any, _document: Any) -> None:
    raise PdfComponentMissing("没有「PDF 处理组件」，关着的图层补不回去。")


@contextmanager
def marked_source(path: Path, add_picture: AddPicture = _no_picture) -> Iterator[tuple[Path, set[int]]]:
    """拿来拼页的原文和其中有关着的图层的页。有图层的原文按目录重新记号，记在临时副本里：

    以前的版本留下的副本没有记号，用户自己的原文不能改。"""
    if path.suffix.lower() != ".pdf" or not path.is_file() or not has_layers(path):
        yield path, set()
        return
    with tempfile.TemporaryDirectory(prefix="xl-translator-layers-") as folder:
        copy = Path(folder) / "source.pdf"
        shutil.copyfile(path, copy)
        yield copy, prepare_source(copy, add_picture)


def picture_closed_pages(path: Path, add_picture: AddPicture) -> set[int]:
    """没装组件时：拷出来和原来显示得不一样的页（有关着的图层），在 ``path`` 里换成它显示出来的样子。"""
    import pypdfium2 as pdfium

    source = pdfium.PdfDocument(str(path))
    result = pdfium.PdfDocument.new()
    changed: set[int] = set()
    staged = path.with_name(f"{path.name}.layers")
    try:
        plain = _plain_bytes(path)
        stale = _STATE.encode() in plain  # 原文是我们自己的译文
        if b"/OCProperties" not in plain and not stale:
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
        if changed or stale:
            result.save(str(staged))
    finally:
        result.close()
        source.close()
    if stale:
        # 藏着的内容已经不在了，旧记号作废：改成一样长的别的名字，文件里的位置都不变
        staged.write_bytes(staged.read_bytes().replace(_STATE.encode(), _STATE[::-1].encode()))
    if changed or stale:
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
