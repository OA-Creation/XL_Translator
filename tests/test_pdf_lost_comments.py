"""转 Word 重新排过版的页丢了批注：日志、报告和任务详情写一行提示，不标需复核。例子全部现造。"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from core.formats.pdf.pdf_annot_overlay import pages_with_comments
from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_models import PdfFileRecord, PdfPageRecord
from core.formats.pdf.pdf_task_report import _review_reason_lines, _summary_issues, record_review_reasons
from settings import AppSettings

fitz = pytest.importorskip("fitz")

LINE = "译文 PDF 第 {} 页重新排过版，原文上的批注（便笺、高亮、图章等）没有带过来，请查看原文件。"


def _source(path: Path) -> Path:
    """1 没有批注；2 便笺；3 高亮；4 图章；5 只有链接和表单框；6 隐藏的批注；7 便笺（不转 Word）。"""
    doc = fitz.open()
    for _ in range(7):
        doc.new_page(width=300, height=400).insert_text((30, 40), "BODY", fontsize=14)
    pages = [doc[index] for index in range(7)]
    pages[1].add_text_annot((60, 60), "note")
    pages[2].add_highlight_annot(fitz.Rect(30, 28, 80, 44))
    pages[3].add_stamp_annot(fitz.Rect(30, 90, 150, 130))
    pages[4].insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(30, 30, 80, 44), "uri": "https://example.com"})
    widget = fitz.Widget()
    widget.field_type, widget.field_name = fitz.PDF_WIDGET_TYPE_TEXT, "a"
    widget.rect, widget.field_value = fitz.Rect(30, 60, 200, 80), "x"
    pages[4].add_widget(widget)
    hidden = pages[5].add_text_annot((60, 60), "hidden")
    hidden.set_flags(2)
    hidden.update()
    pages[6].add_text_annot((60, 60), "note")
    doc.save(path)
    return path


def test_only_visible_comments_count(tmp_path):
    source = _source(tmp_path / "a.pdf")
    assert pages_with_comments(source, list(range(1, 8))) == [2, 3, 4, 7]
    assert pages_with_comments(source, []) == []
    assert pages_with_comments(tmp_path / "missing.pdf", [1]) == []


def _finish(source: Path, redone: set[int]) -> tuple[PdfFileRecord, list[tuple[str, str]]]:
    logs: list[tuple[str, str]] = []
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=source, name=source.stem, size_kb=1.0, page_count=7)], AppSettings(target_lang="en"),
        source_root=source.parent, image_client=object(), task_logger_enabled=False)
    runner._log = lambda level, message: logs.append((level, message))
    [prepared] = runner._prepare_pdf_files(output_dir=source.parent / "out", app_managed=True)
    record = prepared.record
    record.pages = [
        PdfPageRecord(number, "", status="success", translated_image_path="" if number in redone else "p.png",
                      word_requested=number in redone, word_status="done" if number in redone else "")
        for number in range(1, 8)
    ]
    with patch.object(runner, "_deliver_new_pdf_set", return_value=(False, True, 0)), \
            patch("core.formats.pdf.pdf_image_translation._record_has_usable_translated_pages", return_value=True):
        runner._finalize_file_record(prepared, should_assemble=True)
    return record, logs


def test_redone_pages_are_named_once_as_information(tmp_path):
    record, logs = _finish(_source(tmp_path / "a.pdf"), {1, 2, 3, 5, 6})
    line = LINE.format("2–3")
    assert [(level, text) for level, text in logs if "批注" in text] == [("INFO", f"[{record.name}] {line}")]
    assert [item["severity"] for item in _summary_issues([record]) if item["problem"] == line] == ["info"]
    assert f"  - {line}" in _review_reason_lines(record)
    assert not any("批注" in reason for reason in record_review_reasons(record))


def test_nothing_is_said_when_no_redone_page_had_comments(tmp_path):
    record, logs = _finish(_source(tmp_path / "a.pdf"), {1, 5, 6})
    assert record.comments_lost_pages == [] and not any("批注" in text for _level, text in logs)
