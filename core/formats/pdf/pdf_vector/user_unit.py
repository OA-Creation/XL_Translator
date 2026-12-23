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


def take_user_unit(page_pdf: Path) -> float:
    """拿掉单页 PDF ``page_pdf`` 的 /UserUnit，返回它的值；没有、是 1 或写得不对时文件不动，返回 1。"""
    with fitz.open(page_pdf) as doc:
        kind, value = doc.xref_get_key(doc.page_xref(0), "UserUnit")
        if kind == "xref":
            value = doc.xref_object(int(value.split()[0]), compressed=True)
    try:
        unit = float(value)
    except ValueError:
        return 1.0  # 没有，或不是数字：PyMuPDF 都按 1 读
    if unit == 1.0 or not math.isfinite(unit) or unit <= 0:
        return 1.0
    _set_user_unit(page_pdf, "null")
    return unit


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
