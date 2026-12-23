"""Excel 调整行高后换上去的新文件要带着「本软件输出」标记，不然重新扫描会把成品当成新的原文件再翻一遍。"""

from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest

from core import bilingual_writer
from core.output_metadata import build_translation_metadata, is_translation_output, write_translation_metadata


def _book(path: Path, text: str) -> Path:
    book = openpyxl.Workbook()
    book.active["A1"] = text
    book.save(path)
    return path


@pytest.mark.parametrize("marked", [True, False])
def test_autofit_result_keeps_the_marker(tmp_path: Path, marked: bool) -> None:
    output = _book(tmp_path / "成品.xlsx", "旧")
    # Excel 自己存出来的副本是新文件，没有标记。
    resized = _book(tmp_path / "调过行高.xlsx", "新")
    if marked and not write_translation_metadata(output, build_translation_metadata(surface="excel", source_path=output, target_lang="en")):
        pytest.skip("这个磁盘不支持文件属性")

    bilingual_writer._publish_autofit(resized, output)

    assert openpyxl.load_workbook(output).active["A1"].value == "新"
    assert is_translation_output(output, surface="excel") is marked
