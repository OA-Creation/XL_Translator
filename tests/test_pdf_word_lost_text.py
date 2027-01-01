"""PDF 转 Word：pdf2docx 不转倒着、从上往下排的字，整页横放的页会整页没有；这几页要改走别的方式。"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

fitz = pytest.importorskip("fitz")

from core.formats.pdf.pdf_word_guard import BrokenPagesError, watermarked_pages  # noqa: E402

NAMES = ("First", "Second", "Third")


def _source(path: Path, *, sideways: int | None = None, watermark: tuple[int, ...] = (), label: int | None = None) -> Path:
    doc = fitz.open()
    for index, name in enumerate(NAMES):
        page = doc.new_page()
        for line in range(12):
            page.insert_text((72, 80 + 20 * line), f"{name} page, clause number {line} of the agreement", fontsize=11)
        if index == label:
            page.insert_text((40, 500), "Vertical margin label", fontsize=11, rotate=90)
        if index in watermark:
            point = fitz.Point(150, 500)
            page.insert_text(point, "DRAFT", fontsize=40, color=(0.8, 0.8, 0.8), morph=(point, fitz.Matrix(-45)))
        if index == sideways:
            page.set_rotation(90)
    doc.save(path)
    return path


def _convert(source: Path, target: Path) -> None:
    pytest.importorskip("pdf2docx")
    from core.formats.pdf import pdf_word_route as route

    code = "import sys; from pdf2docx import Converter; c = Converter(sys.argv[1]); c.convert(sys.argv[2]); c.close()"
    command = [sys.executable, "-c", code, str(source), str(target)]
    with patch.object(route, "_active_converter", return_value=("managed", target.parent)), \
            patch("core.formats.pdf.pdf_component.managed_convert_command", return_value=command):
        route.convert_pdf_to_docx(source, target, target_lang="zh")


@pytest.mark.parametrize(("damage", "pages"), [({"sideways": 0}, [1]), ({"sideways": 1}, [2]), ({"sideways": 1, "watermark": (1, 2)}, [2])])
def test_pages_whose_text_did_not_come_across_are_sent_back(tmp_path, damage, pages):
    with pytest.raises(BrokenPagesError) as error:
        _convert(_source(tmp_path / "source.pdf", **damage), tmp_path / "out.docx")
    assert error.value.pages == pages


@pytest.mark.parametrize("extra", [{"label": 1}, {"watermark": (1,)}, {"watermark": (0, 1, 2)}])
def test_ordinary_pages_side_labels_and_watermarks_still_go_through_word(tmp_path, extra):
    _convert(_source(tmp_path / "source.pdf", **extra), tmp_path / "out.docx")
    assert (tmp_path / "out.docx").is_file()


@pytest.mark.parametrize("left", ["12", "No. of sheets"])
def test_a_single_page_with_only_a_page_number_left_is_sent_back(tmp_path, left):
    """整页的字从上往下排，只有页码（或几个短词）是正的。"""
    doc = fitz.open()
    page = doc.new_page()
    for line in range(12):
        page.insert_text((500 - 20 * line, 72), f"Clause number {line} of the agreement", fontsize=11, rotate=270)
    page.insert_text((300, 800), left, fontsize=11)
    doc.save(tmp_path / "source.pdf")
    with pytest.raises(BrokenPagesError) as error:
        _convert(tmp_path / "source.pdf", tmp_path / "out.docx")
    assert error.value.pages == [1]


def test_a_sideways_page_with_an_upright_footer_is_sent_back(tmp_path):
    doc = fitz.open(_source(tmp_path / "plain.pdf", sideways=0))
    doc[0].insert_text((560, 500), "Page 1 of 3", fontsize=11, rotate=90)
    doc.save(tmp_path / "source.pdf")
    with pytest.raises(BrokenPagesError) as error:
        _convert(tmp_path / "source.pdf", tmp_path / "out.docx")
    assert error.value.pages == [1]


def test_a_turned_page_that_reads_upright_still_goes_through_word(tmp_path):
    doc = fitz.open()
    page = doc.new_page()
    for line in range(12):
        page.insert_text((500 - 20 * line, 72), f"Clause number {line} of the agreement", fontsize=11, rotate=270)
    page.set_rotation(270)
    doc.save(tmp_path / "source.pdf")
    _convert(tmp_path / "source.pdf", tmp_path / "out.docx")
    assert (tmp_path / "out.docx").is_file()


def test_only_real_watermarks_are_found(tmp_path):
    source = _source(tmp_path / "source.pdf", watermark=(1,), label=2)
    with fitz.open(source) as doc:
        def slanted(number: int, text: str, x: float, y: float) -> None:
            doc[number].insert_text((x, y), text, fontsize=9, morph=(fitz.Point(x, y), fitz.Matrix(-30)))

        slanted(0, "Spring", 100, 600)  # labels of a chart, they stay in its picture
        slanted(0, "Summer", 200, 600)
        for x in (100, 250, 400):
            slanted(2, "Internal", x, 600)
        doc.save(tmp_path / "marked.pdf")
    assert watermarked_pages(tmp_path / "marked.pdf", [1, 2, 3]) == [2, 3]
    assert watermarked_pages(tmp_path / "marked.pdf", [1, 3]) == [3]
    assert watermarked_pages(tmp_path / "missing.pdf", [1]) == []
