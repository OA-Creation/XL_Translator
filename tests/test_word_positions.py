"""复核表「位置」的章节写法（core/word_positions.py）。"""

from __future__ import annotations

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from core.internal_switches import WORD_HEADING_SENTENCE_RULE, env_name
from core.word_document import _collect_numbering_labels, _detect_heading_level
from core.word_positions import (
    WordPositionFinder,
    attach_word_positions,
    describe_position_zh,
    section_number,
)

_V = 'xmlns:v="urn:schemas-microsoft-com:vml"'


def _add_textbox(paragraph, text: str) -> None:
    run = parse_xml(
        f"<w:r {nsdecls('w')} {_V}><w:pict><v:shape><v:textbox><w:txbxContent>"
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"
        "</w:txbxContent></v:textbox></v:shape></w:pict></w:r>"
    )
    paragraph._p.append(run)


def _contract(path):
    doc = Document()
    cover = doc.add_paragraph("Marché de travaux")
    _add_textbox(cover, "BUREAU D'ETUDE : CIVISAFE")
    doc.add_heading("CHAPITRE 3 REVETEMENTS", level=1)
    doc.add_paragraph("Intro chapitre.")
    doc.add_heading("3.2 Revêtements muraux en carrelage", level=2)
    doc.add_paragraph("")
    doc.add_paragraph("Premier paragraphe.")
    doc.add_paragraph("7 pattes à scellement.")
    doc.add_paragraph("Deuxième paragraphe.")
    doc.add_paragraph("Murs en carreaux de faïence.")
    doc.add_heading("3.3 Garde-corps", level=2)
    doc.add_paragraph("Un.")
    doc.add_paragraph("Deux.")
    doc.add_paragraph("Les modules sont en partie haute.")
    table = doc.add_table(rows=4, cols=2)
    table.cell(0, 0).text = "Désignation"
    table.cell(0, 1).text = "Qté"
    table.cell(1, 0).merge(table.cell(1, 1))
    table.cell(1, 0).text = "Fusion"
    table.cell(2, 0).text = "Plinthes"
    table.cell(2, 1).text = "12"
    _add_textbox(doc.sections[0].header.paragraphs[0], "ROYAUME DU MAROC")
    doc.save(str(path))
    return path


def test_sentence_ending_digit_line_is_not_a_chapter(tmp_path):
    finder = WordPositionFinder(_contract(tmp_path / "c.docx"))
    # 「7 pattes à scellement.」以前被当成第 7 章，后面整段挂错章。
    pos = finder.locate("body.paragraph[8]")
    assert pos["section_number"] == "3.2"
    assert pos["paragraph"] == 4  # 空段不算
    assert pos["section_path"] == ["CHAPITRE 3 REVETEMENTS", "3.2 Revêtements muraux en carrelage"]
    assert describe_position_zh(pos) == "3.2 节 · 第 4 段"
    assert describe_position_zh(finder.locate("body.paragraph[3]")) == "3.2 节 · 本节标题"
    assert describe_position_zh(finder.locate("body.paragraph[12]")) == "3.3 节 · 第 3 段"


def test_table_cell_row_and_column_with_merged_cells(tmp_path):
    finder = WordPositionFinder(_contract(tmp_path / "c.docx"))
    merged = finder.locate("table[0].cell[2]")
    assert (merged["table"], merged["row"], merged["column"]) == (1, 2, 1)
    plinthes = finder.locate("table[0].cell[3]")
    assert (plinthes["row"], plinthes["column"]) == (3, 1)
    assert plinthes["section_number"] == "3.3"
    assert describe_position_zh(finder.locate("table[0].cell[4]")) == "3.3 节 · 表 1 第 3 行 第 2 列"


def test_cover_and_header_textboxes(tmp_path):
    finder = WordPositionFinder(_contract(tmp_path / "c.docx"))
    cover = finder.locate("textbox[0].paragraph[0]")
    assert cover["kind"] == "textbox" and cover["before_first_heading"] is True
    assert describe_position_zh(cover) == "封面 · 文本框"
    header = finder.locate("header[header1].textbox[0].paragraph[0]")
    assert describe_position_zh(header) == "页眉 · 文本框"
    assert describe_position_zh(finder.locate("footer[footer1].paragraph[0]")) == "页脚"


def test_document_without_headings_counts_text_paragraphs(tmp_path):
    doc = Document()
    doc.add_paragraph("Un.")
    doc.add_paragraph("")
    doc.add_paragraph("Deux.")
    doc.add_paragraph("Trois.")
    path = tmp_path / "plain.docx"
    doc.save(str(path))
    pos = WordPositionFinder(path).locate("body.paragraph[2]")
    assert (pos["paragraph"], pos["paragraph_total"]) == (2, 3)
    assert describe_position_zh(pos) == "第 2 段（共 3 段）"


def test_unknown_locations_return_none(tmp_path):
    finder = WordPositionFinder(_contract(tmp_path / "c.docx"))
    assert finder.locate("body.paragraph[999]") is None
    assert finder.locate("something.else") is None
    assert finder.locate("") is None


def test_attach_positions_in_place_and_output_drops_paragraph(tmp_path):
    path = _contract(tmp_path / "c.docx")
    issues = [
        {"file": "c.docx", "location": "body.paragraph[8]", "location_label": "正文段落 10"},
        {"file": "c.docx", "location": "body.paragraph[8]", "location_label": "输出正文段落 10"},
        {"file": "c.docx", "location": "document", "location_label": "整篇文档"},
        {"file": "other.docx", "location": "body.paragraph[1]", "location_label": "正文段落 2"},
    ]
    assert attach_word_positions(issues, {"c.docx": path}, {"c.docx": path}) == 2
    assert issues[0]["position"]["paragraph"] == 4
    assert "paragraph" not in issues[1]["position"] and issues[1]["position"]["output"] is True
    assert "position" not in issues[2] and "position" not in issues[3]
    # 合并键不动
    assert issues[0]["location_label"] == "正文段落 10"


def test_section_number():
    assert section_number("3.2 Revêtements") == "3.2"
    assert section_number("1．1 概述") == "1.1"
    assert section_number("12. Généralités") == "12"
    assert section_number("CHAPITRE 3") == ""
    assert section_number("2026年计划") == ""


def test_heading_switch_off_keeps_old_rule(tmp_path, monkeypatch):
    doc = Document()
    paragraph = doc.add_paragraph("7 pattes à scellement.")
    labels = _collect_numbering_labels(doc, list(doc.paragraphs))
    monkeypatch.setenv(env_name(WORD_HEADING_SENTENCE_RULE), "0")
    assert _detect_heading_level(paragraph, labels) == 1  # 关掉：旧判定
    monkeypatch.delenv(env_name(WORD_HEADING_SENTENCE_RULE), raising=False)
    assert _detect_heading_level(paragraph, labels) is None  # 默认开（批测第 3 批）
    assert _detect_heading_level(paragraph, labels, sentence_rule=True) is None
    heading = doc.add_paragraph("1 概述")
    assert _detect_heading_level(heading, labels, sentence_rule=True) == 1


def test_column_follows_the_visible_grid_after_a_horizontal_merge(tmp_path):
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    for column, text in enumerate(("A", "B", "C")):
        table.cell(0, column).text = text
    table.cell(1, 0).merge(table.cell(1, 1))
    table.cell(1, 0).text = "AB"
    table.cell(1, 2).text = "c"
    path = tmp_path / "grid.docx"
    doc.save(str(path))
    # 摊平序号：A B C AB c → c 是第 4 个（从 0 起），在第 2 行第 3 列（不是第 2 列）。
    pos = WordPositionFinder(path).locate("table[0].cell[4]")
    assert (pos["row"], pos["column"]) == (2, 3)


def test_cells_counted_across_tables_by_the_coverage_plan(tmp_path):
    doc = Document()
    first = doc.add_table(rows=2, cols=2)
    first.cell(0, 0).text = "x"
    second = doc.add_table(rows=2, cols=2)
    second.cell(1, 0).text = "Plinthes"
    path = tmp_path / "two.docx"
    doc.save(str(path))
    finder = WordPositionFinder(path)
    # 补译计划、成品体检全文连着数：第一张表 4 格，第二张表第 2 行第 1 列是第 6 格（下标 6）。
    across = finder.locate("table[1].cell[6]", cells_across_tables=True)
    assert (across["table"], across["row"], across["column"]) == (2, 2, 1)
    per_table = finder.locate("table[1].cell[2]")
    assert (per_table["row"], per_table["column"]) == (2, 1)


def test_bilingual_output_keeps_the_source_heading_as_the_section(tmp_path):
    doc = Document()
    doc.add_heading("3.2 Revêtements muraux", level=2)
    doc.add_heading("3.2 墙面饰面", level=2)
    doc.add_paragraph("Texte.")
    doc.add_paragraph("正文。")
    path = tmp_path / "bi.docx"
    doc.save(str(path))
    pos = WordPositionFinder(path, bilingual_output=True).locate("body.paragraph[3]")
    assert pos["section_path"] == ["3.2 Revêtements muraux"]


def test_colon_ended_numbered_line_is_still_a_heading(tmp_path):
    doc = Document()
    paragraph = doc.add_paragraph("5 Généralités :")
    labels = _collect_numbering_labels(doc, list(doc.paragraphs))
    assert _detect_heading_level(paragraph, labels, sentence_rule=True) == 1


def test_switch_on_keeps_numbered_sentences_out_of_the_extracted_section_path(monkeypatch, tmp_path):
    """开关打开后，抽取给组批、上下文包用的章节路径不再被「7 pattes à scellement.」截断。"""
    from docx import Document

    from core.word_document import extract_word_segments

    path = tmp_path / "cps.docx"
    doc = Document()
    doc.add_paragraph("3.2 Garde-corps", style="Heading 2")
    doc.add_paragraph("Les garde-corps comprennent :")
    doc.add_paragraph("7 pattes à scellement.")
    doc.add_paragraph("Les modules sont constitués de lisses horizontales.")
    doc.save(path)

    def paths():
        segments = extract_word_segments(path, target_lang="zh", source_lang="fr")
        return {segment.source: segment.section_path for segment in segments}

    monkeypatch.setenv(env_name(WORD_HEADING_SENTENCE_RULE), "0")
    old = paths()
    monkeypatch.delenv(env_name(WORD_HEADING_SENTENCE_RULE), raising=False)
    new = paths()
    last = "Les modules sont constitués de lisses horizontales."
    assert "7 pattes" in old[last]
    assert "7 pattes" not in new[last] and "3.2 Garde-corps" in new[last]
