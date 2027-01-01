"""装配译文 PDF：图像页先存成一页的小 PDF 再拼；重新生成一页时，没换过图的页不重新压缩。"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pypdfium2 as pdfium
import pytest
from PIL import Image

fitz = pytest.importorskip("fitz")

from core.formats.pdf import pdf_image_translation as pdf  # noqa: E402
from core.formats.pdf import pdf_page_files as page_files  # noqa: E402
from core.formats.pdf.pdf_models import PdfPageRecord  # noqa: E402
from core.formats.pdf.pdf_page_files import PageFiles  # noqa: E402

COLOURS = ("red", "green", "blue")


@pytest.fixture
def made(tmp_path, monkeypatch):
    """三页图像页的任务；``built`` 记下真正画过的页图。"""
    pages = []
    for number, colour in enumerate(COLOURS, start=1):
        path = tmp_path / f"page_{number}.png"
        Image.new("RGB", (60, 80), colour).save(path)
        pages.append(PdfPageRecord(page_number=number, source_image_path=str(path), translated_image_path=str(path),
                                   page_width_pt=300.0, page_height_pt=400.0))
    runner = Mock()
    runner._record_page_reviews_for_output.return_value = []
    runner._page_files = PageFiles()
    runner._scan_page_rotations = {}
    runner._assembled_page_maps = {}
    runner._page_status_lock = threading.Lock()
    runner._page_picture_file = lambda *args, **more: pdf.PdfImageTranslationRunner._page_picture_file(
        runner, *args, **more)
    monkeypatch.setattr(pdf, "replace_output", lambda _outputs, new, target, _meta: os.replace(new, target))
    built: list[str] = []
    real = pdf._append_pdf_image_page

    def append(*args, image_path, **more):
        built.append(Path(image_path).name)
        real(*args, image_path=image_path, **more)

    monkeypatch.setattr(pdf, "_append_pdf_image_page", append)
    record = SimpleNamespace(pages=pages, word_segments=[], name="sample", source_path=str(tmp_path / "sample.pdf"),
                             source_copy_path="")

    def assemble(compressed: bool = False) -> list[tuple[int, int, int]]:
        built.clear()
        output = tmp_path / f"out_{compressed}.pdf"
        pdf.PdfImageTranslationRunner._assemble_translated_pdf(runner, record, output, compressed=compressed)
        with fitz.open(output) as doc:
            assert [(page.rect.width, page.rect.height) for page in doc] == [(300.0, 400.0)] * 3
            return [page.get_pixmap(dpi=30).pixel(5, 5) for page in doc]

    return SimpleNamespace(pages=pages, runner=runner, built=built, assemble=assemble, source=record.source_path)


def test_a_regenerated_page_does_not_build_the_others_again(made):
    first = made.assemble()
    assert len(made.built) == 3
    assert first == [(255, 0, 0), (0, 128, 0), (0, 0, 255)]
    assert made.assemble() == first  # 第二次装配起才留
    Image.new("RGB", (60, 80), "yellow").save(made.pages[1].translated_image_path)
    assert made.assemble() == [(255, 0, 0), (255, 255, 0), (0, 0, 255)]
    assert made.built == ["page_2.png"]
    made.pages[1].translated_image_path = made.pages[0].translated_image_path  # 换回另一张图
    assert made.assemble() == [(255, 0, 0), (255, 0, 0), (0, 0, 255)]


def test_the_small_version_and_the_full_one_are_kept_apart(made):
    for _ in range(2):
        full, small = made.assemble(), made.assemble(compressed=True)
    assert made.assemble() == full and made.built == []
    assert made.assemble(compressed=True) == small and made.built == []


def test_a_page_turned_back_is_built_again(made):
    made.assemble(), made.assemble()
    made.runner._scan_page_rotations[(made.source, 1)] = 180
    made.assemble()
    assert made.built == ["page_0001_restored.png"]


def test_a_page_that_could_not_be_made_small_is_tried_again(made, monkeypatch):
    made.assemble(compressed=True)
    real = pdf._write_compressed_page_jpeg
    monkeypatch.setattr(pdf, "_write_compressed_page_jpeg", Mock(side_effect=OSError("disk")))
    made.assemble(compressed=True)
    monkeypatch.setattr(pdf, "_write_compressed_page_jpeg", real)
    made.assemble(compressed=True)
    assert len(made.built) == 3


def test_a_page_file_that_could_not_be_put_away_never_replaces_another_page(made, monkeypatch):
    made.assemble(), made.assemble()
    Image.new("RGB", (60, 80), "yellow").save(made.pages[1].translated_image_path)
    real = page_files.os.replace
    monkeypatch.setattr(page_files, "os", SimpleNamespace(replace=Mock(side_effect=PermissionError("busy"))))
    wanted = [(255, 0, 0), (255, 255, 0), (0, 0, 255)]
    assert made.assemble() == wanted
    monkeypatch.setattr(page_files, "os", SimpleNamespace(replace=real))
    assert made.assemble() == wanted and made.assemble() == wanted


def test_raw_pixels_do_not_stay_in_memory_while_the_file_is_put_together(made, monkeypatch):
    """整份文件里只拼进已经压缩好的一页，不直接放图。"""
    joined = []

    def opened(path):
        document = pdfium.PdfDocument(path)
        joined.append(len(document))
        return document

    monkeypatch.setattr(pdf, "_open_pdf_document", opened)
    made.assemble()
    assert joined == [1, 1, 1]
