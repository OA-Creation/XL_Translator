"""点开始时 PDF 只读勾选的文件，不把整个来源文件夹重读一遍。

来源是「下载」这类上千个 PDF 的文件夹时，以前开始前检查和真正开始各把整个文件夹
读一遍，界面停在「正在启动」两三分钟（11.1.1 反馈）。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fitz

import core.formats.pdf.pdf_image_translation as pit
from api.surfaces.pdf import PdfSurface
from api.task_contracts import TaskOptions


def _write_pdf(path: Path) -> None:
    doc = fitz.open()
    doc.new_page(width=595, height=842)
    doc.save(path)
    doc.close()


class PdfStartScanSelectedTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        for name in ("a.pdf", "b.pdf", "c.pdf"):
            _write_pdf(self.root / name)
        (self.root / "sub").mkdir()
        _write_pdf(self.root / "sub" / "d.pdf")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_surface_honours_selection(self) -> None:
        self.assertTrue(PdfSurface.scan_honours_selection)

    def test_only_selected_files_are_opened(self) -> None:
        real = pit._build_pdf_file_item
        opened: list[str] = []

        def spy(path, *, root):
            opened.append(Path(path).name)
            return real(path, root=root)

        selected = {str(self.root / "b.pdf"), str(self.root / "sub" / "d.pdf")}
        with mock.patch.object(pit, "_build_pdf_file_item", side_effect=spy):
            items = PdfSurface().scan(self.root, TaskOptions(), selected_paths=selected)

        self.assertEqual(sorted(opened), ["b.pdf", "d.pdf"])
        self.assertEqual([Path(item.path).name for item in items], ["b.pdf", "d.pdf"])
        # 子文件夹里的文件保留相对路径，输出文件夹的结构和整夹扫描时一样。
        by_name = {Path(item.path).name: item for item in items}
        full = {Path(item.path).name: item for item in pit.scan_pdf_path(self.root)}
        self.assertEqual(by_name["d.pdf"].relative_path, full["d.pdf"].relative_path)

    def test_missing_or_unsupported_selection_is_dropped(self) -> None:
        (self.root / "note.txt").write_text("x", encoding="utf-8")
        (self.root / "pic.png").write_bytes(b"")
        selected = {
            str(self.root / "gone.pdf"),
            str(self.root / "note.txt"),
            str(self.root / "pic.png"),
            str(self.root / "a.pdf"),
        }
        items = PdfSurface().scan(self.root, TaskOptions(include_images=False), selected_paths=selected)
        self.assertEqual([Path(item.path).name for item in items], ["a.pdf"])

    def test_without_selection_the_whole_folder_is_read(self) -> None:
        items = PdfSurface().scan(self.root, TaskOptions())
        self.assertEqual(sorted(Path(item.path).name for item in items), ["a.pdf", "b.pdf", "c.pdf", "d.pdf"])


if __name__ == "__main__":
    unittest.main()
