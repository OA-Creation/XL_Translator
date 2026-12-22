from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document

from core.formats.pdf.pdf_image_translation import (
    PDF_OUTPUT_STATE_COMPLETED,
    PdfFileItem,
    PdfImageTranslationRunner,
    PdfPageRecord,
)
from core.formats.pdf.pdf_task_report import _file_record_to_result
from core.output_metadata import is_translation_output
from core.task_runner import LogMsg
from settings import AppSettings
from tests.test_pdf_image_translation import (
    _drain_messages,
    _png_bytes,
    _write_multi_page_pdf,
)


def _prepare(root, names, *, managed=False):
    settings = AppSettings()
    settings.pdf.target_lang = "en"
    settings.pdf.translation_route = "image"
    settings.pdf.also_save_word = True
    settings.pdf.generate_compressed_pdf = True
    settings.pdf.generate_bilingual_pdf = True
    items = []
    for name in names:
        source = root / name
        _write_multi_page_pdf(source, [{"media_box": (0, 0, 120, 160)}])
        items.append(PdfFileItem(path=source, name=name, size_kb=1.0, page_count=1))
    runner = PdfImageTranslationRunner(
        items, settings, source_root=root, task_logger_enabled=False
    )
    files = runner._prepare_pdf_files(output_dir=root / "out", app_managed=managed)
    for index, prepared in enumerate(files):
        image = root / f"{index}.png"
        image.write_bytes(_png_bytes(120, 160, ["red", "blue"][index]))
        prepared.record.pages = [
            PdfPageRecord(
                page_number=1,
                status="success",
                source_image_path=str(image),
                translated_image_path=str(image),
                page_width_pt=120,
                page_height_pt=160,
            )
        ]
        doc = Document()
        doc.add_paragraph(f"export {index}")
        export = root / f"{index}.docx"
        doc.save(export)
        prepared.record.word_segments = [
            dict(
                status="done",
                segment=1,
                docx_path=str(export),
                first_page=1,
                last_page=1,
            )
        ]
        runner._document_kinds[str(prepared.item.path)] = SimpleNamespace(
            pages=[SimpleNamespace(page_number=1, kind="text")]
        )
    return runner, files


def _finish(runner, prepared, revision, index=0):
    runner._finalize_file_record(prepared, should_assemble=True)
    record = prepared.record
    assert record.status == PDF_OUTPUT_STATE_COMPLETED, record.error
    paths = [
        Path(p)
        for p in (
            record.translated_pdf_path,
            record.compressed_pdf_path,
            record.bilingual_pdf_path,
            record.translated_docx_path,
        )
    ]
    result = _file_record_to_result(record)
    assert [
        result[k]
        for k in ("output", "compressed_output", "bilingual_output", "word_output")
    ] == list(map(str, paths))
    assert paths[:3] == [
        prepared.translated_pdf_path,
        prepared.compressed_pdf_path,
        prepared.bilingual_pdf_path,
    ]
    assert [p.name for p in paths] == [
        f"报价_英文{variant}{revision}.{ext}"
        for variant, ext in [
            ("", "pdf"),
            ("_压缩", "pdf"),
            ("_双语", "pdf"),
            ("", "docx"),
        ]
    ]
    logs = [
        msg.message
        for msg in _drain_messages(runner, LogMsg)
        if "已生成双语对照 PDF" in msg.message
    ]
    assert logs == [f"[{record.name}] 已生成双语对照 PDF（1 页）：{paths[2].name}"]
    assert Document(paths[-1]).paragraphs[0].text == f"export {index}"
    return {p: p.read_bytes() for p in paths}


@pytest.mark.parametrize("late", [False, True])
def test_word_conflict_preserves_draft_and_numbers_whole_set(tmp_path, late):
    draft = tmp_path / "out" / "报价_英文.docx"
    draft.parent.mkdir()
    doc = Document()
    doc.add_paragraph("draft")
    if not late:
        doc.save(draft)
    runner, (prepared,) = _prepare(tmp_path, ["报价.pdf"])
    if late:
        doc.save(draft)
    else:
        assert prepared.translated_pdf_path.stem == "报价_英文_R1"
    _finish(runner, prepared, "_R1")
    assert Document(draft).paragraphs[0].text == "draft"


def test_same_batch_reserves_names_before_assembly(tmp_path):
    runner, (first, second) = _prepare(
        tmp_path, ["报价.pdf", "报价..pdf"], managed=True
    )
    assert first.translated_pdf_path != second.translated_pdf_path
    originals = _finish(runner, first, "")
    _finish(runner, second, "_R1", 1)
    assert all(p.read_bytes() == data for p, data in originals.items())


def test_late_conflict_skips_other_reserved_set_and_rolls_back(tmp_path, monkeypatch):
    runner, (first, second) = _prepare(tmp_path, ["报价.pdf", "报价..pdf"])
    target = first.bilingual_pdf_path
    target.write_bytes(b"external")

    def unsupported(*args):
        raise OSError("no hard links")

    monkeypatch.setattr("core.formats.pdf.pdf_output_publish.os.link", unsupported)
    _finish(runner, first, "_R2")
    assert target.read_bytes() == b"external"
    assert not (target.parent / "报价_英文.pdf").exists()
    assert not (target.parent / "报价_英文_压缩.pdf").exists()
    _finish(runner, second, "_R1", 1)


def test_managed_output_keeps_existing_primary_in_place(tmp_path):
    existing = tmp_path / "out" / "报价_英文.pdf"
    existing.parent.mkdir()
    existing.write_bytes(b"original")
    runner, (prepared,) = _prepare(tmp_path, ["报价.pdf"], managed=True)
    _finish(runner, prepared, "_R1")
    assert existing.read_bytes() == b"original"


@pytest.mark.parametrize("links", [True, False])
def test_every_output_carries_the_mark_that_keeps_it_out_of_later_scans(tmp_path, monkeypatch, links):
    if not links:
        def unsupported(*args):
            raise OSError("no hard links")

        monkeypatch.setattr("core.formats.pdf.pdf_output_publish.os.link", unsupported)
    runner, (prepared,) = _prepare(tmp_path, ["报价.pdf"])
    _finish(runner, prepared, "")
    record = prepared.record
    word = Path(record.translated_docx_path)
    outputs = [Path(record.translated_pdf_path), Path(record.compressed_pdf_path), Path(record.bilingual_pdf_path), word]
    assert [is_translation_output(path) for path in outputs] == [True] * 4
    assert [runner._outputs.keep(path) for path in outputs] == [None] * 4

    # A redraw that makes the Word copy only now.
    word.unlink()
    record.translated_docx_path = ""
    runner._save_word_copy(record, prepared)
    assert record.translated_docx_path == str(word)
    assert is_translation_output(word) and runner._outputs.keep(word) is None
