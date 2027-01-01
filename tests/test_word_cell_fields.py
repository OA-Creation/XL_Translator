"""仅译文：表格单元格里的域（公式、复选框、交叉引用）和正文里的一样要留着。"""

from pathlib import Path

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.word_document import write_bilingual_docx


def _run(text: str) -> str:
    return f"<w:r><w:t>{text}</w:t></w:r>"


def _field(code: str, result: str = "", data: str = "") -> str:
    shown = f'<w:r><w:fldChar w:fldCharType="separate"/></w:r>{_run(result)}' if result else ""
    return (
        f'<w:r><w:fldChar w:fldCharType="begin">{data}</w:fldChar></w:r>'
        f'<w:r><w:instrText xml:space="preserve"> {code} </w:instrText></w:r>{shown}'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


CHECKBOX = _field("FORMCHECKBOX", data='<w:ffData><w:checkBox><w:default w:val="1"/></w:checkBox></w:ffData>')
SUM = _field("=SUM(ABOVE)", "1200")


def _write(tmp_path: Path, content: str, translations: dict[str, str], *, in_cell: bool, whole=()):
    doc = Document()
    paragraphs = f'<w:p {nsdecls("w")}>{content}</w:p>'
    if in_cell:
        cell = doc.add_table(rows=1, cols=1).cell(0, 0)._tc
        cell.replace(cell.find(qn("w:p")), parse_xml(paragraphs))
    else:
        doc.element.body.insert(0, parse_xml(paragraphs))
    doc.save(str(tmp_path / "source.docx"))
    out = write_bilingual_docx(
        source_path=tmp_path / "source.docx",
        output_dir=tmp_path / "out",
        translations=translations,
        target_lang="en",
        output_translation_only=True,
        layout_only_cells=set(whole),
    )
    body = Document(str(out)).element.body
    codes = ["".join((node.text or "").split()) for node in body.iter(qn("w:instrText"))]
    return codes, "".join(node.text or "" for node in body.iter(qn("w:t"))), body


def test_formula_in_a_cell_stays_a_formula(tmp_path):
    content = _run("合计金额") + SUM + _run("元整")
    for in_cell in (False, True):  # 正文段落是对照：一直是对的
        codes, text, _body = _write(
            tmp_path, content, {"合计金额1200元整": "Total 1200 yuan"}, in_cell=in_cell
        )
        assert codes == ["=SUM(ABOVE)"]
        assert text == "Total 1200 yuan"


def test_checkboxes_in_a_cell_survive(tmp_path):
    content = CHECKBOX + _run("同意") + CHECKBOX + _run("不同意")
    codes, text, body = _write(tmp_path, content, {"同意不同意": "Agree Disagree"}, in_cell=True)
    assert codes == ["FORMCHECKBOX"] * 2
    assert len(list(body.iter(qn("w:ffData")))) == 2
    assert text == "Agree Disagree"


def test_whole_cell_replacement_keeps_the_field(tmp_path):
    content = _run("合计金额") + SUM + _run("元整")
    codes, _text, _body = _write(
        tmp_path, content, {"合计金额1200元整": "Total\n1200 yuan"}, in_cell=True, whole=["合计金额1200元整"]
    )
    assert codes == ["=SUM(ABOVE)"]
