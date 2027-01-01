"""仅译文：用「插入 → 符号」写的字符（w:sym：☑、≥）不能随原文一起被清掉。"""

from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.word_document import write_bilingual_docx

SYMBOL = '<w:r><w:sym w:font="Wingdings" w:char="F0FE"/></w:r>'


def _run(text: str) -> str:
    return f"<w:r><w:t>{text}</w:t></w:r>"


def _paragraph(*runs: str) -> str:
    return f"<w:p>{''.join(runs)}</w:p>"


CONTROL = "<w:sdt><w:sdtPr/><w:sdtContent>{}</w:sdtContent></w:sdt>"
CELL = "<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid><w:tr><w:tc>{}</w:tc></w:tr></w:tbl>"


@pytest.mark.parametrize(
    ("holder", "runs", "source"),
    [
        ("{}", (SYMBOL, _run("同意以上条款")), "同意以上条款"),
        ("{}", (_run("同意以上条款"), SYMBOL), "同意以上条款"),
        (CELL, (SYMBOL, _run("合格产品")), "合格产品"),
        (CONTROL, (_run("强度大于"), SYMBOL, _run("三十兆帕")), "强度大于三十兆帕"),
    ],
)
def test_symbol_survives_translation_only(tmp_path: Path, holder: str, runs: tuple[str, ...], source: str):
    doc = Document()
    content = parse_xml(f'<w:body {nsdecls("w")}>{holder.format(_paragraph(*runs))}</w:body>')
    doc.element.body.insert(0, content[0])
    doc.save(str(tmp_path / "source.docx"))
    out = write_bilingual_docx(
        source_path=tmp_path / "source.docx",
        output_dir=tmp_path / "out",
        translations={source: "Translated text"},
        target_lang="en",
        output_translation_only=True,
    )
    body = Document(str(out)).element.body
    assert [node.get(qn("w:char")) for node in body.iter(qn("w:sym"))] == ["F0FE"]
    assert "".join(node.text or "" for node in body.iter(qn("w:t"))) == "Translated text"
