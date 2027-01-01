"""设了打印区域的表也要能改名：Excel 会在 docProps/app.xml 里记一条「数据!Print_Area」，那不是引用。"""

from __future__ import annotations

import zipfile
from pathlib import Path

import openpyxl

from core.excel_sheet_naming import rename_worksheets

APP = (
    '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
    'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><TitlesOfParts>'
    '<vt:vector size="2" baseType="lpstr"><vt:lpstr>数据</vt:lpstr><vt:lpstr>数据!Print_Area</vt:lpstr></vt:vector>'
    "</TitlesOfParts></Properties>"
)


def test_sheet_with_a_print_area_saved_by_excel_is_renamed(tmp_path: Path) -> None:
    source, plain, output = tmp_path / "a.xlsx", tmp_path / "plain.xlsx", tmp_path / "b.xlsx"
    book = openpyxl.Workbook()
    book.active.title = "数据"
    book.active.print_area = "A1:B5"
    book.save(plain)
    with zipfile.ZipFile(plain) as old, zipfile.ZipFile(source, "w") as new:
        for name in old.namelist():
            new.writestr(name, APP if name == "docProps/app.xml" else old.read(name))

    result = rename_worksheets(source, output, {"数据": "Data"})

    assert (result.status, result.names) == ("renamed", {"数据": "Data"}), result.reason
    assert openpyxl.load_workbook(output)["Data"].print_area == "'Data'!$A$1:$B$5"
