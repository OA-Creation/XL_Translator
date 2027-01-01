"""Word 自动编号怎么数：编号写在上层样式里的段落、几个列表共用一份定义的，都按 Word 的规矩数。"""

from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.word_document import (
    _get_paragraph_numbering_info,
    extract_word_segments,
    normalize_docx_automatic_numbering,
    write_bilingual_docx,
)
from core.word_numbering import existing_translation_labels

NS = nsdecls("w")


def _level(index: int) -> str:
    text = ".".join(f"%{number + 1}" for number in range(index + 1))
    return f'<w:lvl w:ilvl="{index}"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="{text}."/></w:lvl>'


def _document(path: Path, content: str, *, styles: str = "") -> Path:
    """numId 90、91 共用一份列表定义，92 也用它但从 1 重新起头。"""
    doc = Document()
    numbering = doc.part.numbering_part.element
    levels = "".join(_level(index) for index in range(6))
    numbering.insert(0, parse_xml(
        f'<w:abstractNum {NS} w:abstractNumId="90"><w:multiLevelType w:val="multilevel"/>{levels}</w:abstractNum>'
    ))
    restart = '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>'
    for num_id, override in ((90, ""), (91, ""), (92, restart)):
        numbering.append(parse_xml(
            f'<w:num {NS} w:numId="{num_id}"><w:abstractNumId w:val="90"/>{override}</w:num>'
        ))
    for style in parse_xml(f"<w:styles {NS}>{styles}</w:styles>"):
        doc.styles.element.append(style)
    end = doc.element.body.find(qn("w:sectPr"))
    for node in list(parse_xml(f"<w:body {NS}>{content}</w:body>")):
        end.addprevious(node)
    doc.save(str(path))
    return path


def _style(style_id: str, base: str, content: str) -> str:
    return (
        f'<w:style w:type="paragraph" w:customStyle="1" w:styleId="{style_id}"><w:name w:val="{style_id}"/>'
        f'<w:basedOn w:val="{base}"/>{content}</w:style>'
    )


def _num_pr(content: str) -> str:
    return f"<w:pPr><w:numPr>{content}</w:numPr></w:pPr>"


STYLES = (
    _style("Clause", "Normal", _num_pr('<w:numId w:val="90"/>'))
    + _style("ClauseBold", "Clause", "<w:rPr><w:b/></w:rPr>")
    + _style("ClauseTwo", "Clause", _num_pr('<w:ilvl w:val="1"/>'))
    + _style("ClausePlain", "Clause", _num_pr('<w:numId w:val="0"/>'))
)
CLAUSES = [
    ("Clause", "甲方责任"), ("ClauseBold", "乙方责任"), ("ClauseTwo", "责任细则"), ("Clause", "丙方责任"),
    ("ClausePlain", "说明文字"),
]


def _clauses(path: Path) -> Path:
    return _document(path, "".join(
        f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>' for style, text in CLAUSES
    ), styles=STYLES)


def _item(num_id: int, text: str, level: int = 0) -> str:
    numbering = f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{num_id}"/></w:numPr>'
    return f"<w:p><w:pPr>{numbering}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def test_numbering_is_read_through_the_style_chain(tmp_path: Path):
    doc = Document(str(_clauses(tmp_path / "source.docx")))
    assert [_get_paragraph_numbering_info(paragraph) for paragraph in doc.paragraphs] == [
        ("90", 0), ("90", 0), ("90", 1), ("90", 0), None,
    ]


@pytest.mark.parametrize("translation_only", [False, True])
def test_clauses_stay_in_one_list(tmp_path: Path, translation_only: bool):
    out = write_bilingual_docx(
        source_path=_clauses(tmp_path / "source.docx"), output_dir=tmp_path / "out",
        translations={text: f"Clause text {index}" for index, (_style_id, text) in enumerate(CLAUSES)},
        target_lang="en", output_translation_only=translation_only, keep_numbering=True,
    )
    found = [_get_paragraph_numbering_info(paragraph) for paragraph in Document(str(out)).paragraphs]
    numbered = [info for info in found if info is not None]
    # 都在同一个列表里，Word 才会 1、2、2.1、3 接着数；双语：原文放 2k 级、译文放 2k+1 级
    assert len({num_id for num_id, _level in numbered}) == 1
    assert [level for _num_id, level in numbered] == ([0, 0, 1, 0] if translation_only else [0, 1, 0, 1, 2, 3, 0, 1])


def test_numbers_written_as_text_continue_across_lists(tmp_path: Path):
    source = _document(
        tmp_path / "source.docx",
        _item(90, "甲") + _item(90, "乙") + _item(91, "丙") + _item(92, "丁") + _item(91, "戊"),
    )
    result = normalize_docx_automatic_numbering(source, tmp_path / "out.docx")
    texts = [paragraph.text for paragraph in Document(str(result.path)).paragraphs]
    assert texts == ["1.\t甲", "2.\t乙", "3.\t丙", "1.\t丁", "2.\t戊"]


def test_deep_translation_numbers_continue_and_are_recognised_again(tmp_path: Path):
    """第 5 级的译文编号写成文字：两个列表接着数，续译时认得出已经写好的那几条。"""
    parents = "".join(_item(90, f"上级标题{level}", level) for level in range(4))
    cell = _item(91, "第一款内容", 4) + _item(91, "第二款内容", 4)
    source = _document(
        tmp_path / "source.docx",
        parents + _item(90, "前面条款", 4) + "<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid>"
        f"<w:tr><w:tc>{cell}</w:tc></w:tr></w:tbl><w:p/>",
    )
    translations = {item.source: f"Text {index}" for index, item in enumerate(extract_word_segments(source, target_lang="en"))}
    translations["第一款内容\n第二款内容"] = "First item\nSecond item"
    out = write_bilingual_docx(
        source_path=source, output_dir=tmp_path / "out", translations=translations, target_lang="en", keep_numbering=True,
    )
    cell = Document(str(out)).tables[0].cell(0, 0)
    written = "1.1.1.1.2.\tFirst item\n1.1.1.1.3.\tSecond item"
    assert cell.paragraphs[-1].text == written
    # 旧版每个 numId 各数各的，从头数起：接着翻旧成品时也要认得
    assert existing_translation_labels(cell.paragraphs[:2]) == [
        ["1.1.1.1.2.\t", "1.1.1.1.3.\t"], ["1.1.1.1.1.\t", "1.1.1.1.2.\t"],
    ]


def test_cell_numbers_written_by_the_older_version_are_recognised(tmp_path: Path):
    """第 1 级：旧版给第二个列表写的是 1、2，现在写 3、4，两种都认。"""
    source = _document(
        tmp_path / "source.docx",
        _item(90, "甲") + _item(90, "乙") + "<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid>"
        f"<w:tr><w:tc>{_item(91, '第一款内容')}{_item(91, '第二款内容')}</w:tc></w:tr></w:tbl><w:p/>",
    )
    out = write_bilingual_docx(
        source_path=source, output_dir=tmp_path / "out", target_lang="en", keep_numbering=True,
        translations={"第一款内容\n第二款内容": "First item\nSecond item"},
    )
    cell = Document(str(out)).tables[0].cell(0, 0)
    assert cell.paragraphs[-1].text == "3.\tFirst item\n4.\tSecond item"
    assert existing_translation_labels(cell.paragraphs[:2]) == [["3.\t", "4.\t"], ["1.\t", "2.\t"]]


def test_cell_with_a_lone_non_breaking_hyphen(tmp_path: Path):
    """只有一个「不断行连字符」（表示「无」）的段落、格子照原样留着，不影响整份文件。"""
    hyphen = "<w:p><w:r><w:noBreakHyphen/></w:r></w:p>"
    table = "<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid><w:tr><w:tc>{}</w:tc><w:tc>{}</w:tc></w:tr></w:tbl>"
    bold = '<w:p><w:r><w:t>强度等级</w:t></w:r><w:r><w:rPr><w:b/></w:rPr><w:t>合格</w:t></w:r></w:p>'
    source = _document(tmp_path / "source.docx", hyphen + table.format(hyphen, bold + hyphen) + hyphen)
    segments = extract_word_segments(source, target_lang="en")
    assert [item.source for item in segments] == ["强度等级合格\n-"]
    marked = segments[0].marked_source
    assert marked == "强度等级<g1>合格</g1>\n-"  # 同一格里别的段落照样带格式标记
    out = write_bilingual_docx(
        source_path=source, output_dir=tmp_path / "out", target_lang="en", output_translation_only=True,
        translations={"强度等级合格\n-": "Strength passed\n-"},
        marked_translations={"强度等级合格\n-": (marked, "Strength <g1>passed</g1>\n-")},
    )
    body = Document(str(out)).element.body
    assert len(list(body.iter(qn("w:noBreakHyphen")))) == 3
    assert "".join(node.text or "" for node in body.iter(qn("w:t"))) == "Strength passed-"


def test_a_list_that_only_changes_the_look_keeps_counting(tmp_path: Path):
    """w:lvlOverride 里只有 w:lvl、没有 w:startOverride：样子换了，号接着数（LibreOffice 也是这样）。"""
    source = _document(tmp_path / "source.docx", _item(90, "甲") + _item(90, "乙") + _item(93, "丙") + _item(90, "丁"))
    doc = Document(str(source))
    look = '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1)"/></w:lvl>'
    doc.part.numbering_part.element.append(parse_xml(
        f'<w:num {NS} w:numId="93"><w:abstractNumId w:val="90"/><w:lvlOverride w:ilvl="0">{look}</w:lvlOverride></w:num>'
    ))
    doc.save(str(source))
    result = normalize_docx_automatic_numbering(source, tmp_path / "out.docx")
    assert [paragraph.text for paragraph in Document(str(result.path)).paragraphs] == ["1.\t甲", "2.\t乙", "3)\t丙", "4.\t丁"]


def test_a_number_written_as_text_stays_with_a_translation_that_has_formats(tmp_path: Path):
    """第 5 级的译文号写成文字：译文里有加粗时，号和加粗都要在。"""
    source = _document(tmp_path / "source.docx", "".join(
        _item(90, text, level) for level, text in enumerate(("甲", "乙", "丙", "丁", "戊项内容"))
    ))
    doc = Document(str(source))
    doc.paragraphs[-1].add_run("加粗").bold = True
    doc.save(str(source))
    translations = {"甲": "A", "乙": "B", "丙": "C", "丁": "D", "戊项内容加粗": "E bold"}
    out = write_bilingual_docx(
        source_path=source, output_dir=tmp_path / "out", translations=translations, target_lang="en", keep_numbering=True,
        marked_translations={"戊项内容加粗": ("戊项内容<g1>加粗</g1>", "E <g1>bold</g1>")},
        formula_flags={"戊项内容加粗": [(0, 2, 6)]},
    )
    last = Document(str(out)).paragraphs[-1]
    assert last.text == "1.1.1.1.1.\tE bold"
    assert [(run.text, bool(run.bold), run.font.highlight_color is not None) for run in last.runs if run.text] == [
        ("1.1.1.1.1.\t", False, False), ("E ", False, False), ("bold", True, True),
    ]
