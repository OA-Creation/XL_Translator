"""复核表「位置」第二行：Excel 列名行名、PDF 书签章节、PPT 幻灯片标题。"""

from __future__ import annotations

from openpyxl import Workbook
from openpyxl.styles import Font

from core.excel_review_positions import attach_excel_positions


def _workbook(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Devis"
    headers = ["Désignation", "Unité", "Quantité", "Prix"]
    for column, text in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=column, value=text)
        cell.font = Font(bold=True)
    rows = [
        ("Carrelage mural", "m2", 120, 35),
        ("Plinthes", "ml", 80, 12),
        ("Faïence cuisine", "m2", 30, 40),
        ("Joint époxy", "kg", 15, 9),
    ]
    for r, values in enumerate(rows, start=2):
        for c, value in enumerate(values, start=1):
            ws.cell(row=r, column=c, value=value)
    wb.save(path)
    return path


def test_excel_review_item_gets_column_and_row_names(tmp_path):
    path = _workbook(tmp_path / "devis.xlsx")
    items = [
        {"worksheet": "Devis", "cell": "B3", "category": "unresolved"},
        {"worksheet": "Devis", "cell": "A1", "category": "unresolved"},  # 表头本身不写
        {"worksheet": "Autre", "cell": "B3"},  # 没有这个工作表
        {"worksheet": "Devis", "cell": "not-a-cell"},
    ]
    assert attach_excel_positions(items, [tmp_path / "missing.xlsx", path]) == 1
    assert items[0]["position"] == {"kind": "cell", "column_header": "Unité", "row_header": "Plinthes"}
    assert all("position" not in item for item in items[1:])


def test_pdf_page_section_comes_from_bookmarks(tmp_path):
    import fitz

    from core.formats.pdf.pdf_review_positions import bookmark_path, page_position

    path = tmp_path / "cps.pdf"
    doc = fitz.open()
    for _ in range(6):
        doc.new_page()
    doc.set_toc([[1, "CHAPITRE 3", 2], [2, "3.2 Revêtements muraux", 3], [2, "3.3 Garde-corps", 5]])
    doc.save(str(path))
    doc.close()
    assert bookmark_path(path, 1) == []
    assert bookmark_path(path, 4) == ["CHAPITRE 3", "3.2 Revêtements muraux"]
    assert page_position(path, 6) == {"kind": "page", "page": 6, "section_path": ["CHAPITRE 3", "3.3 Garde-corps"]}
    assert page_position(path, 1) is None


def test_pdf_bookmarks_out_of_page_order_and_page_less_parents(monkeypatch, tmp_path):
    """书签不按页码排、上级书签没有目标页时，也取「这一页之前最近的那个」连上它的上级。"""
    from core.formats.pdf import pdf_review_positions

    path = tmp_path / "annexes.pdf"
    path.write_bytes(b"%PDF")
    entries = [
        [1, "Annexes", -1],  # 只是分组，没有目标页
        [2, "Annexe A", 9],
        [1, "1 Objet", 2],
        [2, "1.1 Portée", 3],
        [1, "Renvoi vers la page 1", 1],  # 排在后面但指向更前的页
    ]
    monkeypatch.setattr(pdf_review_positions, "_toc", lambda *_args: entries)
    assert pdf_review_positions.bookmark_path(path, 10) == ["Annexes", "Annexe A"]
    assert pdf_review_positions.bookmark_path(path, 4) == ["1 Objet", "1.1 Portée"]
    assert pdf_review_positions.bookmark_path(path, 1) == ["Renvoi vers la page 1"]


def test_pdf_without_bookmarks_gives_no_position(tmp_path):
    import fitz

    from core.formats.pdf.pdf_review_positions import page_position

    path = tmp_path / "plain.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(str(path))
    doc.close()
    assert page_position(path, 1) is None
    assert page_position(tmp_path / "missing.pdf", 1) is None


def test_slide_position_and_title():
    from pathlib import Path

    from core.slide_review_positions import SlideTitles

    sample = Path(__file__).resolve().parents[1] / "adapters" / "pptx" / "samples" / "项目进展汇报.pptx"
    titles = SlideTitles()
    assert titles.position(sample, "第 2 页 · Content Placeholder 2 · 第 1 段") == {
        "kind": "slide", "slide": 2, "title": "项目概况", "paragraph": 1,
    }
    assert titles.position(sample, "第 2 页备注 · 第 1 段") == {
        "kind": "slide", "slide": 2, "notes": True, "title": "项目概况", "paragraph": 1,
    }
    assert titles.position(sample, "第 2 页 · 表格 1 · 第 3 行第 2 列") == {
        "kind": "slide", "slide": 2, "title": "项目概况", "row": 3, "column": 2,
    }
    assert titles.position(sample, "第 4 页 · 文本框") == {"kind": "slide", "slide": 4}
    assert titles.position(sample, "母版 1 · 标题") is None
    assert titles.position(sample.with_suffix(".ppt"), "第 2 页 · 标题") is None
