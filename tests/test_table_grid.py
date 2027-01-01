"""竖向合并的长表：逐行取格子和 python-docx 一样，行数再多也读得出来。"""

from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from core import unit_order
from core.residual_replay import _pair_docx
from core.table_grid import table_row_cells
from core.word_document import extract_word_segments, write_bilingual_docx
from core.word_positions import _table_cell_positions


def _merge(tc, value: str | None) -> None:
    mark = OxmlElement("w:vMerge")
    if value:
        mark.set(qn("w:val"), value)
    tc.get_or_add_tcPr().append(mark)


def _long_table(rows: int) -> Document:
    """第一列从头到尾合并成一格，第二列每行一句。"""
    doc = Document()
    table = doc.add_table(rows=rows, cols=2)
    for index, tr in enumerate(table._tbl.tr_lst):
        first, second = tr.tc_lst
        _merge(first, None if index else "restart")
        second.p_lst[0].add_r().text = f"第{index + 1}项施工内容"
    table._tbl.tr_lst[0].tc_lst[0].p_lst[0].add_r().text = "土建工程部分"
    return doc


def _elements(rows) -> list[list]:
    return [[cell._tc for cell in cells] for cells in rows]


def test_same_cells_as_python_docx():
    table = Document().add_table(rows=5, cols=5)
    table.cell(0, 0).merge(table.cell(3, 1))  # 横竖都合并
    table.cell(1, 3).merge(table.cell(2, 3))
    table.cell(3, 3).merge(table.cell(4, 3))  # 紧接着上一处合并
    table.cell(4, 0).merge(table.cell(4, 2))
    # 最后一行从第二列开始
    last = table._tbl.tr_lst[4]
    before = OxmlElement("w:gridBefore")
    before.set(qn("w:val"), "1")
    last.get_or_add_trPr().append(before)
    last.tc_lst[0].grid_span = 2
    assert _elements(table_row_cells(table)) == _elements(row.cells for row in table.rows)


def test_merged_cell_with_nothing_above_is_read_on_its_own():
    table = Document().add_table(rows=1, cols=2)
    _merge(table._tbl.tr_lst[0].tc_lst[0], None)
    assert _elements(table_row_cells(table)) == [table._tbl.tr_lst[0].tc_lst]


def test_long_vertical_merge_is_read_and_written(tmp_path: Path):
    rows = 1200
    source = tmp_path / "source.docx"
    _long_table(rows).save(str(source))
    segments = extract_word_segments(source, target_lang="en")
    assert len(segments) == rows + 1
    out = write_bilingual_docx(
        source_path=source, output_dir=tmp_path / "out", target_lang="en", output_translation_only=True,
        translations={item.source: f"Item {index}" for index, item in enumerate(segments)},
    )
    doc = Document(str(out))
    texts = [node.text for node in doc.element.body.iter(qn("w:t"))]
    assert texts == [f"Item {index}" for index in range(rows + 1)]
    positions = _table_cell_positions(doc.tables[0]._tbl)
    assert positions[:3] == [(1, 1), (1, 2), (2, 2)] and len(positions) == rows + 1
    assert _pair_docx(out, source_lang="zh", target_lang="en") is not None


def test_merged_text_is_read_once_for_the_context(tmp_path: Path, monkeypatch):
    from core import word_document

    calls = []
    original = word_document._cell_source_text
    monkeypatch.setattr(word_document, "_cell_source_text", lambda cell: calls.append(1) or original(cell))
    _long_table(1200).save(str(tmp_path / "source.docx"))
    layout = unit_order.word_body_layout(tmp_path / "source.docx", 0, with_context=True)
    assert len(calls) == 1201
    assert len(layout.cell_facts) == 1201
