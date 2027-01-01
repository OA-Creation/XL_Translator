"""样式名里碰巧带着 t-o-c 三个字母（Protocole、Stock）的正文不是目录，要翻译。"""

from pathlib import Path

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE

from core.word_document import extract_word_segments


@pytest.mark.parametrize(
    ("style", "translated"),
    [("Protocole", True), ("Stock liste", True), ("toc 1", False), ("TOC2", False), ("TOC Entry Heading", False),
     ("My_TOC_1", False), ("TOCHeading", False), ("MyTOC1", False), ("PROTOCOLE", True), ("TOC标题1", False), ("目录 2", False)],
)
def test_only_real_contents_styles_are_skipped(tmp_path: Path, style: str, translated: bool):
    doc = Document()
    doc.styles.add_style(style, WD_STYLE_TYPE.PARAGRAPH)
    doc.add_paragraph("本段是正文说明", style=style)
    doc.add_paragraph("普通样式的正文")
    doc.save(str(tmp_path / "source.docx"))
    sources = [item.source for item in extract_word_segments(tmp_path / "source.docx", target_lang="en")]
    assert sources == (["本段是正文说明"] if translated else []) + ["普通样式的正文"]
