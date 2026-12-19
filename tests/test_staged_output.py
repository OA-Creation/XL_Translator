"""发布失败只能移除本次暂存文件，上一版成品必须完整保留。"""

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.bilingual_writer import patch_into_output
from core.formats.pdf import pdf_image_translation as pdf


def fail_write(path):
    Path(path).write_bytes(b"partial")
    raise PermissionError("injected")


def inject_failure(monkeypatch, stage):
    if stage == "copy":
        monkeypatch.setattr(shutil, "copy2", lambda src, dst: fail_write(dst))
    elif stage == "chmod":
        monkeypatch.setattr(Path, "chmod", Mock(side_effect=PermissionError("injected")))
    elif stage == "replace":
        monkeypatch.setattr(os, "replace", Mock(side_effect=PermissionError("injected")))


@pytest.fixture
def output(tmp_path):
    target = tmp_path / "output"
    target.mkdir()
    path = target / "delivered"
    path.write_bytes(b"previous")
    return path


def assert_unchanged(output):
    assert output.read_bytes() == b"previous"
    assert list(output.parent.iterdir()) == [output]


@pytest.mark.parametrize("stage", ["copy", "chmod", "patch", "replace"])
def test_excel_failure(tmp_path, output, monkeypatch, stage):
    source = tmp_path / "source.xlsx"
    source.write_bytes(b"source")
    if stage == "chmod":
        source.chmod(0o444)
    inject_failure(monkeypatch, stage)
    with pytest.raises(PermissionError, match="injected"):
        patch_into_output(source, output, fail_write if stage == "patch" else lambda path: None)
    assert_unchanged(output)


@pytest.mark.parametrize("stage", ["copy", "replace"])
def test_image_failure(tmp_path, output, monkeypatch, stage):
    source = tmp_path / "page.png"
    source.write_bytes(b"image")
    page = SimpleNamespace(page_number=1, translated_image_path=str(source), status="success")
    record = SimpleNamespace(pages=[page], name="diagram", translated_image_path=str(output))
    runner = Mock()
    runner._resolve_image_output_path.return_value = output
    inject_failure(monkeypatch, stage)
    pdf.PdfImageTranslationRunner._finalize_image_record(runner, record, Mock())
    assert record.status == pdf.PDF_OUTPUT_STATE_FAILED
    assert_unchanged(output)


@pytest.mark.parametrize("stage", ["save", "replace"])
def test_pdf_failure(output, monkeypatch, stage):
    pdfium = Mock()
    document = pdfium.PdfDocument.new.return_value
    document.save.side_effect = fail_write if stage == "save" else lambda path: path.write_bytes(b"pdf")
    monkeypatch.setattr(pdf, "_load_pdfium", lambda: pdfium)
    runner = Mock()
    runner._record_page_reviews_for_output.return_value = []
    record = SimpleNamespace(pages=[], word_segments=[])
    inject_failure(monkeypatch, stage)
    with pytest.raises(PermissionError, match="injected"):
        pdf.PdfImageTranslationRunner._assemble_translated_pdf(runner, record, output)
    document.close.assert_called_once()
    assert_unchanged(output)
