"""全部是矢量页（原位替换、段落重排、转 Word、大幅面原样）时不另生成压缩 PDF。

压缩版只对栅格页图做有损压缩，矢量导入的页原样搬过去，压出来和高清版一样大
（maple 2026-12-08：原位替换/重排存 Word 时那份压缩版压不动，不要再生成）。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.formats.pdf.pdf_image_translation import _record_has_raster_pages


def _page(**kw):
    base = dict(word_status="", word_segment=-1, babeldoc_status="", babeldoc_pdf_path="",
                skipped_oversize=False)
    base.update(kw)
    return SimpleNamespace(**base)


class RecordHasRasterPagesTests(unittest.TestCase):
    def test_all_vector_routes_mean_no_raster(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seg = Path(tmp) / "seg.pdf"
            seg.write_bytes(b"%PDF-1.4\n")
            reflow = Path(tmp) / "p2.pdf"
            reflow.write_bytes(b"%PDF-1.4\n")
            record = SimpleNamespace(
                word_segments=[{"segment": 0, "status": "done", "pdf_path": str(seg)}],
                pages=[
                    _page(word_status="done", word_segment=0),
                    _page(babeldoc_status="done", babeldoc_pdf_path=str(reflow)),
                    _page(skipped_oversize=True),  # 原位替换/大幅面页都走这条
                ],
            )
            self.assertFalse(_record_has_raster_pages(record))

    def test_one_image_page_keeps_compressed(self) -> None:
        record = SimpleNamespace(word_segments=[], pages=[_page(skipped_oversize=True), _page()])
        self.assertTrue(_record_has_raster_pages(record))

    def test_missing_vector_output_counts_as_raster(self) -> None:
        # 段落重排结果文件不在了，装配会回落到页图：仍要压缩版。
        record = SimpleNamespace(
            word_segments=[],
            pages=[_page(babeldoc_status="done", babeldoc_pdf_path="/nonexistent/p.pdf")],
        )
        self.assertTrue(_record_has_raster_pages(record))


if __name__ == "__main__":
    unittest.main()
