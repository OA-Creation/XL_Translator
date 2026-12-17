"""本机离线回归脚本：验证带水印扫描发票页的贴回与复核页检出效果。

客户原件不得入仓；本脚本完全通过环境变量读取本机临时路径，未设置或文件不存在时自动跳过。

用法示例（务必设置隔离的 TRANSLATOR_APP_DATA_DIR）：
  TRANSLATOR_APP_DATA_DIR=/tmp/xlt-ocr-data \\
  XLT_SOURCE_PDF=/path/to/source.pdf \\
  XLT_REDRAWN_PNG=/path/to/redrawn_page.png \\
  XLT_PAGE_NUMBER=2 \\
  ./.venv/bin/python3 agent/testing/pdf_watermark_invoice_check.py
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

from PIL import Image

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.formats.pdf.pdf_component import require_fitz  # noqa: E402
from core.formats.pdf.pdf_image_number_guard import PageTextCheckContext  # noqa: E402
from core.formats.pdf.pdf_image_ocr_patch import (  # noqa: E402
    _has_faint_watermark,
    replace_mismatched_regions_by_ocr,
)
from core.formats.pdf.pdf_page_text_list import READ_DPI, make_page_pdf, read_rows  # noqa: E402
from core.formats.pdf.ppocr_component import make_reader, shutdown_reader  # noqa: E402


def _render_source_page(pdf_path: Path, page_index: int, out_png: Path, dpi: float = 300.0) -> Path:
    fitz = require_fitz()
    with fitz.open(pdf_path) as doc:
        page = doc[page_index]
        pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), alpha=False)
        Image.frombytes("RGB", (pix.width, pix.height), pix.samples).save(out_png)
    return out_png


def run_single_page_check(
    source_pdf: Path,
    redrawn_png: Path,
    *,
    page_number: int = 2,
    target_lang: str = "zh",
    source_dpi: float = 300.0,
) -> int:
    reader = make_reader()
    if reader is None:
        print("[SKIP] 未在当前隔离数据目录检测到本地 PP-OCR 文字识别组件。")
        return 0
    try:
        page_index = max(0, int(page_number) - 1)
        with tempfile.TemporaryDirectory(prefix="xlt-wm-check-") as tmp:
            root = Path(tmp)
            src_png = _render_source_page(source_pdf, page_index, root / "src.png", dpi=source_dpi)
            page_pdf = make_page_pdf(root / "page.pdf", source_pdf=source_pdf, page_index=page_index)
            fitz = require_fitz()
            with fitz.open(page_pdf) as pdoc:
                rect = pdoc[0].rect
                scale = READ_DPI / 72.0
                page_box_size = (float(rect.width) * scale, float(rect.height) * scale)
            rows, src_lang = read_rows(page_pdf, root / "read", ocr_reader=reader)
            src_texts = [
                str(r.get("source_text") or "").strip()
                for r in rows
                if str(r.get("source_text") or "").strip()
            ]
            src_boxes = [
                {
                    "source_text": str(r.get("source_text") or "").strip(),
                    "display_box": [float(v) for v in r["display_box"]],
                    "display_rotation": int(r.get("display_rotation") or 0),
                    "origin": str(r.get("origin") or "ocr"),
                }
                for r in rows
                if r.get("display_box")
                and len(r["display_box"]) == 4
                and str(r.get("source_text") or "").strip()
            ]
            check_ctx = PageTextCheckContext(
                source_texts=src_texts,
                approved_targets=[],
                pre_read_issues=[],
                unlisted_prose_count=0,
                has_ocr_source=True,
                translation_pairs=[],
                source_boxes=src_boxes,
                source_box_page_size=page_box_size,
            )
            with Image.open(src_png) as sim:
                src_wm = _has_faint_watermark(sim.convert("L"))
            with Image.open(redrawn_png) as rim:
                red_wm = _has_faint_watermark(rim.convert("L"))
            res = replace_mismatched_regions_by_ocr(
                src_png,
                redrawn_png,
                root / "patched.png",
                ocr_reader=reader,
                check_ctx=check_ctx,
                target_lang=target_lang,
                page_number=page_number,
                attempts=1,
            )
            print(
                f"page={page_number} lang={src_lang} src_wm={src_wm} red_wm={red_wm} "
                f"replaced={res.replaced_count} recheck_passed={res.recheck_passed}"
            )
            print(f"replaced_details={res.replaced_details}")
            print(f"review_spots={len(res.review_spots)}")
            for sp in res.review_spots:
                print(
                    f"  #{sp.index:02d} [{sp.severity}] {sp.kind} "
                    f"src={sp.source_value!r} -> dst={sp.printed_value!r} ({sp.reason})"
                )
        return 0
    finally:
        shutdown_reader()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本机离线带水印扫描发票贴回与复核校验（路径经环境变量传入）")
    parser.add_argument("--source-pdf", default=os.environ.get("XLT_SOURCE_PDF", ""))
    parser.add_argument("--redrawn-png", default=os.environ.get("XLT_REDRAWN_PNG", ""))
    parser.add_argument("--page", type=int, default=int(os.environ.get("XLT_PAGE_NUMBER", "2") or "2"))
    parser.add_argument("--target-lang", default=os.environ.get("XLT_TARGET_LANG", "zh"))
    parser.add_argument("--dpi", type=float, default=float(os.environ.get("XLT_SOURCE_DPI", "300") or "300"))
    args = parser.parse_args(argv)

    src_pdf = Path(args.source_pdf) if args.source_pdf else None
    red_png = Path(args.redrawn_png) if args.redrawn_png else None
    if src_pdf is None or red_png is None or not src_pdf.is_file() or not red_png.is_file():
        print("[SKIP] 未提供有效的 XLT_SOURCE_PDF 或 XLT_REDRAWN_PNG，跳过本机离线校验。")
        return 0
    return run_single_page_check(
        src_pdf,
        red_png,
        page_number=args.page,
        target_lang=args.target_lang,
        source_dpi=args.dpi,
    )


if __name__ == "__main__":
    sys.exit(main())
