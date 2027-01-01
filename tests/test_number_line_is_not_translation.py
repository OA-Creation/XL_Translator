"""短句后面单独一行数字（「付款比例」「15%」）不是它的译文：接着翻、只补未译时照样要翻。"""

from __future__ import annotations

from types import SimpleNamespace

import openpyxl
import pytest
from docx import Document
from docx.oxml.ns import qn

from core.excel_coverage import build_excel_coverage_plan
from core.office_graphics import looks_translated
from core.resume_detection import baseline_missing_source_texts
from core.translation_coverage import (
    COVERAGE_COVERED,
    COVERAGE_SOURCE_ONLY,
    is_unrelated_number,
    split_existing_bilingual_text,
)
from core.word_coverage import build_word_coverage_plan
from core.word_embedded_text import _already_translated
from core.word_revisions import _unit_already_translated
from core.xlsx_embedded_text import _is_pending

LANGS = {"source_lang": "zh", "target_lang": "en"}


def _word(path, texts, *, cell=False, control=False):
    doc = Document()
    holder = doc.add_table(rows=1, cols=1).cell(0, 0) if cell else doc
    for index, text in enumerate(texts):
        paragraph = holder.paragraphs[0] if cell and index == 0 else holder.add_paragraph()
        paragraph.add_run(text)
    if control:
        sdt = doc.element.body.makeelement(qn("w:sdt"), {})
        content = sdt.makeelement(qn("w:sdtContent"), {})
        sdt.append(content)
        doc.element.body.insert(0, sdt)
        for paragraph in list(doc.paragraphs):
            content.append(paragraph._p)
    doc.save(str(path))
    return path


def _units(path):
    return [
        (unit.source_text, unit.target_text, unit.status)
        for unit in build_word_coverage_plan(path, **LANGS).units
        if unit.status in (COVERAGE_COVERED, COVERAGE_SOURCE_ONLY)
    ]


@pytest.mark.parametrize("number", ["120", "3.2", "15%", "120 mm"])
@pytest.mark.parametrize("control", [False, True])
def test_word_paragraph_before_a_number_still_needs_translation(tmp_path, number, control) -> None:
    path = _word(tmp_path / "a.docx", ["付款比例", number, "结尾段落"], control=control)
    assert _units(path) == [("付款比例", "", COVERAGE_SOURCE_ONLY), ("结尾段落", "", COVERAGE_SOURCE_ONLY)]


@pytest.mark.parametrize(
    ("source", "number"),
    [("一百二十", "120"), ("百分之十五", "15%"), ("壹佰元整", "100"), ("三点二", "3.2"), ("第3条", "3"), ("一千二百", "1,200"), ("5万", "50,000"), ("5万元", "50000"), ("1.2亿", "120,000,000"), ("长度120毫米", "120 mm")],
)
def test_a_translation_that_is_only_a_number_is_still_recognised(tmp_path, source, number) -> None:
    assert _units(_word(tmp_path / "a.docx", [source, number])) == [(source, number, COVERAGE_COVERED)]
    assert split_existing_bilingual_text(f"{source}\n{number}", **LANGS) == (source, number)


@pytest.mark.parametrize("text", ["数量\n120", "数量\n120\n库存\n120", "数量\n120\n120"])
def test_every_label_in_a_cell_needs_translation(tmp_path, text) -> None:
    lines = text.split("\n")
    assert _units(_word(tmp_path / "a.docx", lines, cell=True)) == [(text, "", COVERAGE_SOURCE_ONLY)]
    output = _word(tmp_path / "b.docx", [*lines, text.replace("数量", "Quantity").replace("库存", "Stock")], cell=True)
    assert baseline_missing_source_texts(tmp_path / "a.docx", output, surface="word", **LANGS) == []


@pytest.mark.parametrize(("number", "written"), [("3.2", "3,2"), ("15%", "15 %"), ("120mm", "120 mm"), ("1200", "1.200")])
def test_number_line_written_the_french_way_is_the_same_line(tmp_path, number, written) -> None:
    langs = {"source_lang": "zh", "target_lang": "fr"}
    source = _word(tmp_path / "a.docx", ["数量", number], cell=True)
    output = _word(tmp_path / "b.docx", ["数量", number, f"Quantité\n{written}"], cell=True)
    assert baseline_missing_source_texts(source, output, surface="word", **langs) == []
    source = _excel(tmp_path / "a.xlsx", f"数量\n{number}")
    output = _excel(tmp_path / "b.xlsx", f"数量\n{number}\nQuantité\n{written}")
    assert baseline_missing_source_texts(source, output, surface="excel", **langs) == []


def test_cell_translated_paragraph_by_paragraph_is_accepted(tmp_path) -> None:
    """「修订一起翻译」在格子里逐段写：译文紧跟自己那一段，数字行不动。"""
    source = _word(tmp_path / "a.docx", ["数量", "120", "库存", "120"], cell=True)
    output = _word(tmp_path / "b.docx", ["数量", "Quantity", "120", "库存", "Stock", "120"], cell=True)
    assert baseline_missing_source_texts(source, output, surface="word", **LANGS) == []


def test_units_and_symbols_are_still_translations() -> None:
    for source, target in (("序号", "N°"), ("平方米", "m²"), ("公司", "ONEE")):
        assert not is_unrelated_number(source, target)
        assert split_existing_bilingual_text(f"{source}\n{target}", **LANGS) == (source, target)


@pytest.mark.parametrize("cell", [False, True])
def test_word_output_is_accepted_for_continuing(tmp_path, cell) -> None:
    source = _word(tmp_path / "a.docx", ["付款比例", "15%"], cell=cell)
    written = ["付款比例", "15%", "Payment ratio\n15%"] if cell else ["付款比例", "Payment ratio", "15%"]
    output = _word(tmp_path / "a_out.docx", written, cell=cell)
    assert baseline_missing_source_texts(source, output, surface="word", **LANGS) == []
    assert [unit[2] for unit in _units(output)] == [COVERAGE_COVERED]


def _excel(path, text):
    book = openpyxl.Workbook()
    book.active["A1"] = text
    book.save(path)
    return path


def test_excel_cell_with_a_number_line(tmp_path) -> None:
    source = _excel(tmp_path / "a.xlsx", "付款比例\n15%")
    output = _excel(tmp_path / "a_out.xlsx", "付款比例\n15%\nPayment ratio\n15%")
    (unit,) = build_excel_coverage_plan(source, **LANGS).units
    assert (unit.source_text, unit.status) == ("付款比例\n15%", COVERAGE_SOURCE_ONLY)
    (unit,) = build_excel_coverage_plan(output, **LANGS).units
    assert (unit.source_text, unit.target_text, unit.status) == (
        "付款比例\n15%", "Payment ratio\n15%", COVERAGE_COVERED,
    )
    assert baseline_missing_source_texts(source, output, surface="excel", **LANGS) == []


def test_text_boxes_revisions_and_charts() -> None:
    assert _is_pending("付款比例", "15%", coverage=("zh", "en"))
    assert not _is_pending("付款比例", "Payment ratio", coverage=("zh", "en"))

    def translated(*texts):
        return _already_translated([SimpleNamespace(text=text) for text in texts], 0, **LANGS)

    assert not translated("付款比例", "15%")
    assert not translated("付款比例（15%）")
    assert translated("付款比例（Payment ratio）")

    def graphic(*texts):
        return SimpleNamespace(units=lambda: [SimpleNamespace(text=text) for text in texts])

    assert not looks_translated(graphic("产量", "2026", "2027"), **LANGS)
    assert looks_translated(graphic("Output", "2026", "2027"), **LANGS)


def test_revised_paragraph_before_a_number() -> None:
    def translated(following):
        doc = Document()
        paragraph = doc.add_paragraph("付款比例")
        doc.add_paragraph(following)
        unit = SimpleNamespace(paragraph=paragraph._p, after="付款比例")
        return _unit_already_translated(unit, **LANGS)

    assert not translated("15%")
    assert translated("Payment ratio")
