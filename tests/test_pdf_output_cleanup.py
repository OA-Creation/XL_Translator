from pathlib import Path

import pytest

from core.formats.pdf.pdf_image_translation import (
    PDF_OUTPUT_STATE_COMPLETED,
    PdfFileItem,
    PdfImageTranslationRunner,
    PdfPageRecord,
)
from settings import AppSettings
from tests.test_pdf_image_translation import _png_bytes, _write_multi_page_pdf


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("recorded", [False, True])
def test_cleanup_preserves_unrecorded_pdf_outputs(tmp_path: Path, paused: bool, recorded: bool) -> None:
    source = tmp_path / "source.pdf"
    _write_multi_page_pdf(source, [{"media_box": (0, 0, 120, 160)}])
    settings = AppSettings()
    settings.pdf.translation_route = "image"
    settings.pdf.generate_compressed_pdf = False
    settings.pdf.generate_bilingual_pdf = False
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=source, name="source", size_kb=1.0, page_count=1)],
        settings,
        source_root=tmp_path,
        task_logger_enabled=False,
    )
    prepared = runner._prepare_pdf_files(output_dir=tmp_path / "out", app_managed=False)[0]
    record = prepared.record
    assert record.compressed_pdf_path == record.bilingual_pdf_path == ""
    # 选名后、首次装配前才出现的同名文件，只有任务记录里的才是上一版产物。
    assert prepared.bilingual_pdf_path is not None
    extras = (prepared.compressed_pdf_path, prepared.bilingual_pdf_path)
    for path in extras:
        path.write_bytes(b"%PDF-1.4 sample")
    if recorded:
        record.compressed_pdf_path, record.bilingual_pdf_path = map(str, extras)

    if paused:
        runner._clear_generated_pdf_outputs([prepared])
    else:
        image = tmp_path / "page.png"
        image.write_bytes(_png_bytes(120, 160))
        record.pages = [
            PdfPageRecord(
                page_number=1, status="success", source_image_path=str(image),
                translated_image_path=str(image), page_width_pt=120, page_height_pt=160,
            )
        ]
        runner._finalize_file_record(prepared, should_assemble=True)
        assert record.status == PDF_OUTPUT_STATE_COMPLETED, record.error

    assert record.compressed_pdf_path == record.bilingual_pdf_path == ""
    assert [path.exists() for path in extras] == [not recorded, not recorded]
    if not recorded:
        assert all(path.read_bytes() == b"%PDF-1.4 sample" for path in extras)
