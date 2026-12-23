"""页面单位放大（/UserUnit）的页：处理时先拿掉，写完再放回去。

/UserUnit 是 2 时，页面里的 1 个单位等于 2 pt。PyMuPDF 读坐标和字号时已经乘上了它，写字时却不乘，
译文就写到了约两倍远、约两倍大的地方。拿掉以后读和写用同一套坐标，放回去以后页面大小和原来一样。
处理时的分辨率也乘上它：字看得和原来一样清楚，行的像素框也和按放大后的页面读出来的一样。没有 /UserUnit 的页一个字节都不变。
"""

from __future__ import annotations

import math
from pathlib import Path

from core.busy_files import replace_file

from .common import fitz

#: 几米大的页按 200 dpi 有几亿像素，MuPDF 不肯画。A0 按 200 dpi 约 6200 万。
_MAX_PIXELS = 100e6
#: PDF 规范（ISO 32000-1 附录 C）给 /UserUnit 的上限是 75000；比 0.0001 还小的页连一个点都不到。范围外的当没设。
_MIN_UNIT, _MAX_UNIT = 0.0001, 75000.0


def take_user_unit(page_pdf: Path) -> float:
    """拿掉单页 PDF ``page_pdf`` 的 /UserUnit，返回它的值；没有、是 1 或写得不对时文件不动，返回 1。"""
    with fitz.open(page_pdf) as doc:
        unit = _read_user_unit(doc)
    if unit == 1.0 or not _MIN_UNIT <= unit <= _MAX_UNIT:
        return 1.0
    _set_user_unit(page_pdf, "null")
    return unit


def _read_user_unit(doc) -> float:
    """第一页的 /UserUnit；没有，或不是数字（字符串 ``(2)`` 也不算）时是 1，和 PyMuPDF 一样。"""
    kind, value = doc.xref_get_key(doc.page_xref(0), "UserUnit")
    try:
        if kind == "xref":
            # 字符串在这里带着括号，float 不认
            return float(doc.xref_object(int(value.split()[0]), compressed=True))
        return float(value) if kind in ("int", "float") else 1.0
    except (RuntimeError, ValueError):  # RuntimeError：引用的对象不存在
        return 1.0


def put_user_unit(page_pdf: Path, unit: float) -> None:
    """把 take_user_unit 拿掉的值放回 ``page_pdf``。"""
    if unit != 1.0:
        _set_user_unit(page_pdf, str(unit))


def working_dpi(page_pdf: Path, unit: float, dpi: int) -> float:
    """拿掉单位以后用的分辨率：和按放大后的页面用 ``dpi`` 看一样清楚；页面太大画不下时降一些。"""
    if unit == 1.0:
        return dpi
    with fitz.open(page_pdf) as doc:
        rect = doc[0].rect
    return min(dpi * unit, 72 * math.sqrt(_MAX_PIXELS / max(1.0, rect.width * rect.height)))


def _set_user_unit(path: Path, value: str) -> None:
    staged = path.with_name(f".{path.name}.unit")
    with fitz.open(path) as doc:
        doc.xref_set_key(doc.page_xref(0), "UserUnit", value)
        doc.save(staged)
    replace_file(staged, path)


def modernize_manifest(manifest: dict, unit: float) -> None:
    """旧版本翻译这种页时记下的坐标和字号是乘过单位的：改成拿掉单位后的（像素框不变，分辨率跟着变）。"""
    if unit == 1.0 or manifest.get("user_unit"):
        return
    manifest["user_unit"] = unit
    manifest["dpi"] = float(manifest.get("dpi", 200)) * unit
    for row in manifest["rows"]:
        if row.get("font_size_pt"):
            row["font_size_pt"] /= unit
        row.pop("math_atoms", None)  # 公式块的位置也是乘过的；去掉后公式按普通文字写
