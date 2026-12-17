"""PDF 复核项的「位置」第二行：这一页属于哪一章，取 PDF 自带的书签（目录）。

第一行照旧「第 12 页」（页码本来就准）；有书签时第二行写「CHAPITRE 3 › 3.2 Revêtements
muraux」，没有书签就不写——不去猜。只做显示，不碰译文。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from loguru import logger

_TITLE_LIMIT = 80


@lru_cache(maxsize=16)
def _toc(path: str, mtime: float) -> tuple[tuple[int, str, int], ...]:
    import fitz  # PyMuPDF

    del mtime  # 只用来让文件改过后缓存失效
    with fitz.open(path) as doc:
        return tuple(
            (int(level), " ".join(str(title or "").split())[:_TITLE_LIMIT], int(page))
            for level, title, page, *_rest in doc.get_toc(simple=True)
        )


def bookmark_path(pdf_path: str | Path, page_number: int) -> list[str]:
    """第 ``page_number`` 页（1 起）所在的书签路径，从大到小；没有书签返回空列表。"""
    try:
        path = Path(pdf_path)
        if path.suffix.lower() != ".pdf" or not path.is_file():
            return []
        entries = _toc(str(path), path.stat().st_mtime)
    except Exception as exc:  # noqa: BLE001 - 位置只是显示，读不了就不写第二行
        logger.debug(f"[复核位置] 读不了 PDF 书签：{exc!r}")
        return []
    # 取页码不超过这一页、页码最大的那个书签（同页取靠后的，更深一级），再连上它在书签树里
    # 的上级。书签不一定按页码排（附录链接、子书签指向前面的页），所以整棵树都看一遍；
    # 没有目标页的上级（「Annexes」只是个分组）也算在路径里。
    ancestors: dict[int, str] = {}
    best: list[str] = []
    best_page = 0
    for level, title, page in entries:
        for deeper in [key for key in ancestors if key >= level]:
            ancestors.pop(deeper)
        ancestors[level] = title
        if 1 <= page <= page_number and page >= best_page and title:
            best_page = page
            best = [ancestors[key] for key in sorted(ancestors) if ancestors[key]]
    return best


def page_position(pdf_path: str | Path, page_number: int) -> dict | None:
    """复核项的 ``position``：有书签才给，没有返回 None（界面照旧只写页码）。"""
    path = bookmark_path(pdf_path, page_number)
    if not path:
        return None
    return {"kind": "page", "page": page_number, "section_path": path}
