"""没有页图的页（原位替换、重新排版、原样保留）：看的时候从源 PDF 和译好的单页 PDF 现转一张。

用 PyMuPDF 转：它转图时不放开 Python 的锁，别的任务正在处理 PDF 也不会撞在一起（PDFium 会）。没装组件就没有图。
转好的图放在这次任务过程文件夹的原页图目录里，文件变了才重转。
"""

from __future__ import annotations

import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any

from loguru import logger

from core.busy_files import replace_file
from core.formats.pdf import pdf_component
from core.formats.pdf.pdf_models import PDF_PAGES_ROOT, SOURCE_TYPE_PDF, PdfFileRecord, PdfPageRecord

_DPI = 200  # 原位替换记的框就是按这个分辨率的（pdf_vector.runner）
_MAX_EDGE = 3400
_MAX_BOX_PIXELS = 100e6  # 再大的页原位替换会降分辨率，框对不上
_FOLDER = ".page_pictures"
_render_lock = threading.Lock()


def _open(path: Path) -> Any:
    """先整份读进内存：Windows 上打开着的文件，正在跑的任务就换不掉。"""
    return pdf_component.require_fitz().open(stream=path.read_bytes(), filetype="pdf")


@lru_cache(maxsize=4096)
def _measure(path: str, _mtime_ns: int, _size: int) -> tuple[int, float, float]:
    with _open(Path(path)) as document:
        return int(document.page_count), float(document[0].rect.width), float(document[0].rect.height)


def _shape(path: Path) -> tuple[int, float, float]:
    """页数，和第一页的宽、高（点，算上放大单位）。读不出来时全是 0。"""
    try:
        stat = path.stat()
        return _measure(str(path), stat.st_mtime_ns, stat.st_size)
    except Exception as exc:  # noqa: BLE001 - PyMuPDF 对坏文件抛各种错；读不出来就是没有图。
        logger.debug(f"[PDF] 读不出这份 PDF，没有页图：{path}：{exc!r}")
        return 0, 0.0, 0.0


@lru_cache(maxsize=1)
def _available(_moment: int) -> bool:
    return pdf_component.is_available()


def _has_component() -> bool:
    """每次都查要读几个小文件，而逐页快照一次要问几百遍：几秒内用同一个答案。"""
    return _available(int(time.monotonic() // 5))


def _word_page(record: PdfFileRecord, page: PdfPageRecord) -> tuple[Path, int, bool] | None:
    """几页连着重新排版，出来的页数可能不同：对不上时给位置最近的一页，第三项为真。"""
    for item in record.word_segments:
        if int(item.get("segment", 0)) != page.word_segment or item.get("status") != "done" or not item.get("pdf_path"):
            continue
        path = Path(str(item["pdf_path"]))
        made = _shape(path)[0] if path.is_file() else 0
        first = int(item.get("first_page") or page.page_number)
        asked = int(item.get("last_page") or first) - first + 1
        if made < 1 or asked < 1:
            return None
        return path, min(made - 1, max(0, page.page_number - first) * made // asked), made != asked
    return None


def _page_in_pdf(record: PdfFileRecord, page: PdfPageRecord, *, source: bool) -> tuple[Path, int, bool] | None:
    own = "" if source else (
        page.babeldoc_pdf_path if page.babeldoc_status == "done"
        else page.inplace_pdf_path if page.inplace_status == "done" else "")
    if own:
        return Path(own), 0, False
    if not source and page.word_status == "done":
        return _word_page(record, page)
    if not source and not own and page.inplace_requested and page.inplace_status != "kept_original":
        return None  # 还没轮到，或停在半路：没有译文可看
    return (Path(record.source_copy_path), page.page_number - 1, False) if record.source_copy_path else None


def picture_source(record: PdfFileRecord, page: PdfPageRecord | None, *, source: bool, inside: Path | None) -> tuple[Path, int, bool] | None:
    """这一页的图从哪个 PDF 的第几页（0 起）转；用不着转、转不了都是 ``None``。只认 ``inside`` 里的文件。"""
    if inside is None or page is None or not page.skipped_oversize or record.source_type != SOURCE_TYPE_PDF or not _has_component():
        return None
    try:
        found = _page_in_pdf(record, page, source=source)
        if found is None:
            return None
        path = found[0].resolve(strict=False)
        return found if inside.resolve(strict=False) in path.parents and path.is_file() else None
    except (AttributeError, OSError, TypeError, ValueError) as exc:  # 清单是磁盘上的文件，内容可能不对。
        logger.debug(f"[PDF] 第 {page.page_number} 页的记录读不出来，没有页图：{exc!r}")
        return None


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:  # Windows 上正在被读：下次文件再变时一起清。
        logger.debug(f"[PDF] 旧页图没删掉：{path}：{exc!r}")


def page_picture(record: PdfFileRecord, page: PdfPageRecord | None, *, source: bool, pictures: Path) -> Path | None:
    """转好的页图，放在原页图目录 ``pictures`` 里；转不出来时是 ``None``。"""
    found = picture_source(record, page, source=source, inside=run_dir(pictures))
    if found is None or page is None:
        return None
    pdf, index, _nearest = found
    folder = pictures / _FOLDER
    stem = f"{page.page_number:05d}_{'source' if source else 'translated'}_"
    staged = folder / f".{uuid.uuid4().hex}.png"
    try:
        stat = pdf.stat()
        target = folder / f"{stem}{stat.st_mtime_ns:x}_{stat.st_size:x}_{index}.png"
        with _render_lock:
            if target.is_file():
                return target
            folder.mkdir(parents=True, exist_ok=True)
            fitz = pdf_component.require_fitz()
            with _open(pdf) as document:
                sheet = document[index]
                zoom = min(_DPI / 72, _MAX_EDGE / max(sheet.rect.width, sheet.rect.height))
                sheet.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False).save(str(staged))
            replace_file(staged, target)
            for old in folder.glob(f"{stem}*.png"):
                if old != target:
                    _remove(old)
            return target
    except Exception as exc:  # noqa: BLE001 - 只是看不到图，记录和译文都不受影响。
        logger.warning(f"[PDF] 第 {page.page_number} 页没能转成图：{exc!r}")
        return None
    finally:
        _remove(staged)


def run_dir(source_pages_dir: Path) -> Path | None:
    """这次任务的过程文件夹：页图目录 ``_pdf_pages`` 的上一层。"""
    return next((folder.parent for folder in (source_pages_dir, *source_pages_dir.parents) if folder.name == PDF_PAGES_ROOT), None)


def picture_entry(record: PdfFileRecord, page: PdfPageRecord | None, *, inside: Path | None) -> dict[str, Any]:
    """逐页快照里和现转的图有关的几项。"""
    source = picture_source(record, page, source=True, inside=inside)
    translated = picture_source(record, page, source=False, inside=inside)
    return {"has_source_image": source is not None, "has_translated_image": translated is not None,
            "nearest_page": bool(translated and translated[2])}


def box_space(page: PdfPageRecord) -> list[float] | None:
    """原位替换记的框是在多大的图上量的：``[宽, 高]``，像素。界面按比例画，和图实际多大无关。"""
    if not page.skipped_oversize or page.inplace_status != "done" or not page.inplace_review_items or not _has_component():
        return None
    # 照译好的那一页量：清单里的页面大小没算放大单位（UserUnit），框是在放大后的页面上量的。
    _count, width, height = _shape(Path(str(page.inplace_pdf_path or "")))
    width, height = width / 72 * _DPI, height / 72 * _DPI
    return [round(width, 1), round(height, 1)] if 0 < width * height <= _MAX_BOX_PIXELS else None
