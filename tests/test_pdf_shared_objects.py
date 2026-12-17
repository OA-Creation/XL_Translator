"""拼装好的译文 PDF 里，内容相同的字体、图片只存一份（ICAO 132 页：1.7 MB 的原文拼出 105 MB）。

段落重排的每一页是从整份结果里拆出来的单页 PDF，都带着整份文档共用的那套中文字体；
pdfium 每导入一页又复制一份。"""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

import pytest

fitz = pytest.importorskip("fitz")

_CJK_FONT = Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")
# 文件标识的第二段每次存盘都重新生成，比字节时去掉。MuPDF 按内容把它写成 <十六进制> 或 (字面串)，
# 随机字节里可打印的多时是后者，以前只认前者，CI 上偶发对不上。
_ID_PART = rb"(?:<[0-9A-Fa-f]*>|\((?:\\.|[^\\)])*\))"
_FILE_ID = re.compile(rb"/ID\s*\[\s*" + _ID_PART + rb"\s*" + _ID_PART + rb"\s*\]", re.DOTALL)


def _same_as_garbage4(test: unittest.TestCase, path: Path) -> None:
    """merge_identical_objects 存出的文件和 PyMuPDF garbage=4 存的逐字节相同（/ID 除外）。"""
    from core.formats.pdf.pdf_shared_objects import merge_identical_objects

    expected = path.with_name("garbage4.pdf")
    with fitz.open(str(path), filetype="pdf") as doc:
        doc.save(str(expected), garbage=4, deflate=True)
    test.assertTrue(merge_identical_objects(path))
    test.assertEqual(_FILE_ID.sub(b"", path.read_bytes()), _FILE_ID.sub(b"", expected.read_bytes()))


def _font() -> Path | None:
    for path in (_CJK_FONT, Path("/System/Library/Fonts/PingFang.ttc"), Path("C:/Windows/Fonts/msyh.ttc")):
        if path.is_file():
            return path
    return None


@unittest.skipUnless(_font(), "no CJK font on this machine")
class MergeIdenticalObjectsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        doc = fitz.open()
        text = "".join(chr(code) for code in range(0x4E00, 0x4E00 + 1200))
        for index in range(12):
            page = doc.new_page()
            page.insert_font(fontname="cjk", fontfile=str(_font()))
            page.insert_textbox(fitz.Rect(50, 50, 550, 800), text[index * 60:(index + 1) * 60] + f" {index}",
                                fontname="cjk", fontsize=11)
        doc.subset_fonts()
        self.whole = self.dir / "whole.pdf"
        doc.save(str(self.whole), garbage=4, deflate=True)
        doc.close()

    def _assembled(self) -> Path:
        from core.formats.pdf.pdf_image_translation import _load_pdfium
        from core.formats.pdf.pdf_word_segments import _extract_pdf_pages

        pdfium = _load_pdfium()
        out = pdfium.PdfDocument.new()
        try:
            for number in range(1, 13):
                single = self.dir / f"page_{number}.pdf"
                _extract_pdf_pages(self.whole, single, number, number)  # 段落重排拆单页的那一步
                part = pdfium.PdfDocument(str(single))
                try:
                    out.import_pages(part, pages=[0])
                finally:
                    part.close()
            target = self.dir / ".out.pdf.building"  # 装配时的临时文件名，没有 .pdf 后缀
            out.save(str(target))
        finally:
            out.close()
        return target

    def test_each_page_no_longer_carries_its_own_copy_of_the_font(self):
        from core.formats.pdf.pdf_shared_objects import merge_identical_objects

        assembled = self._assembled()
        before = assembled.stat().st_size
        whole = self.whole.stat().st_size
        self.assertGreater(before, 6 * whole)  # 12 页各带一份
        self.assertTrue(merge_identical_objects(assembled))
        self.assertLess(assembled.stat().st_size, 1.5 * whole)
        with fitz.open(str(assembled), filetype="pdf") as merged, fitz.open(str(self.whole)) as source:
            self.assertEqual(merged.page_count, 12)
            for index in range(12):
                self.assertEqual(merged[index].get_text(), source[index].get_text())

    def test_same_bytes_as_garbage4(self):
        _same_as_garbage4(self, self._assembled())

    def test_nothing_to_merge_leaves_the_file_alone(self):
        from core.formats.pdf.pdf_shared_objects import merge_identical_objects

        copy = self.dir / "copy.pdf"
        copy.write_bytes(self.whole.read_bytes())
        if merge_identical_objects(copy):
            # 用的字体随系统不同（Windows 上是微软雅黑），重存一遍有时还能省下几百字节；
            # 那也只许变小、内容不变，不能变成别的东西。
            self.assertLess(copy.stat().st_size, self.whole.stat().st_size)
            self.assertGreater(copy.stat().st_size, 0.95 * self.whole.stat().st_size)
            with fitz.open(str(copy)) as merged, fitz.open(str(self.whole)) as source:
                self.assertEqual([page.get_text() for page in merged], [page.get_text() for page in source])
        else:
            self.assertEqual(copy.read_bytes(), self.whole.read_bytes())

    def test_a_broken_file_is_left_as_it_is(self):
        from core.formats.pdf.pdf_shared_objects import merge_identical_objects

        broken = self.dir / "broken.pdf"
        broken.write_bytes(b"not a pdf")
        self.assertFalse(merge_identical_objects(broken))
        self.assertEqual(broken.read_bytes(), b"not a pdf")
        self.assertFalse(broken.with_name("broken.pdf.merged").exists())


class MergeKeyOrderTests(unittest.TestCase):
    def test_same_dict_in_another_key_order_is_merged_like_garbage4(self):
        """pdfium 存的字典键排好序，PyMuPDF 新建的按加入先后：键的先后不同照样算相同（MuPDF 也这么算）。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mixed.pdf"
            doc = fitz.open()
            for index in range(4):
                page = doc.new_page()
                for key, body in (("A", "<</Kind/Note/Size 1.5/Text (a b)/Box[1 2.25 3]>>"),
                                  ("B", "<</Box[1 2.25 3]/Text (a b)/Size 1.5/Kind/Note>>")):
                    xref = doc.get_new_xref()
                    doc.update_object(xref, body if index % 2 else body.replace("Note", f"Note{index}"))
                    doc.xref_set_key(page.xref, key, f"{xref} 0 R")
            doc.save(str(path))
            doc.close()
            _same_as_garbage4(self, path)


if __name__ == "__main__":
    unittest.main()
