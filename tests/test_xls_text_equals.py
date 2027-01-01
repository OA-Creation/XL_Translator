""".xls 兼容转换：以「=」开头的文字仍是文字，不能变成公式（变了就不翻译，Excel 里显示 #NAME?）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
import xlrd

from core.xls_converter import convert_with_fallback


def test_text_that_starts_with_an_equals_sign_stays_text(tmp_path: Path) -> None:
    cells = [
        SimpleNamespace(ctype=xlrd.XL_CELL_TEXT, value="=甲方盖章处"),
        SimpleNamespace(ctype=xlrd.XL_CELL_TEXT, value="#N/A"),
        SimpleNamespace(ctype=xlrd.XL_CELL_ERROR, value=0x2A),
        SimpleNamespace(ctype=xlrd.XL_CELL_NUMBER, value=5.0),
    ]
    sheet = SimpleNamespace(name="数据", visibility=0, nrows=1, row_len=lambda _row: len(cells), cell=lambda _row, col: cells[col])
    book = SimpleNamespace(nsheets=1, datemode=0, sheet_by_index=lambda _index: sheet, release_resources=lambda: None)
    with patch("core.xls_converter._open_xls_with_xlrd", return_value=book):
        converted = convert_with_fallback(tmp_path / "a.xls")
    try:
        row = openpyxl.load_workbook(converted).active[1]
        assert [(cell.data_type, cell.value) for cell in row] == [("s", "=甲方盖章处"), ("s", "#N/A"), ("e", "#N/A"), ("n", 5)]
    finally:
        converted.unlink()
