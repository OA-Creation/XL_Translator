"""PDF 转 Word 后，已是标准字符却标着 Symbol 字体的项目符号改用正文字体（反馈 #38：圆点成了小方框）。"""
from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from core.formats.pdf.pdf_word_symbol_fonts import unicode_out_of_symbol_fonts

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _run(text: str, font: str) -> str:
    return (f'<w:r><w:rPr><w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:eastAsia="Microsoft YaHei"/></w:rPr>'
            f'<w:t xml:space="preserve">{text}</w:t></w:r>')


def _docx(path: Path, paragraphs: list[list[tuple[str, str]]]) -> Path:
    doc = Document()
    final = doc.element.body[-1]
    for runs in paragraphs:
        body = "".join(_run(text, font) for text, font in runs)
        final.addprevious(parse_xml(f'<w:p {nsdecls("w")}>{body}</w:p>'))
    doc.save(str(path))
    return path


def _fonts(path: Path) -> list[list[tuple[str, str | None]]]:
    return [[("".join(t.text or "" for t in r.iter(f"{W}t")), r.find(f"{W}rPr/{W}rFonts").get(f"{W}ascii"))
             for r in p.iter(f"{W}r")] for p in Document(str(path)).element.body.iter(f"{W}p") if len(p)]


def test_unicode_bullet_takes_the_text_font_but_symbol_encoded_ones_stay(tmp_path):
    path = _docx(tmp_path / "a.docx", [
        [("•", "Symbol"), ("One set of 3 DRCT", "Times New Roman")],   # 标准圆点：换成正文字体
        [("", "Symbol"), ("One set", "Times New Roman")],            # Symbol 自己编码的圆点：不动
        [("l", "Wingdings"), ("Item", "Arial")],                           # Wingdings 的实心圆点：不动
        [("•", "Symbol")],                                            # 没有正文：去掉符号字体
    ])
    assert unicode_out_of_symbol_fonts(path) == 2
    assert _fonts(path) == [
        [("•", "Times New Roman"), ("One set of 3 DRCT", "Times New Roman")],
        [("", "Symbol"), ("One set", "Times New Roman")],
        [("l", "Wingdings"), ("Item", "Arial")],
        [("•", None)],
    ]
