"""仅译文：放在超链接里的图片（点图标打开网页）不能随「清空的链接」一起删掉。"""

from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.word_document import extract_word_segments, write_bilingual_docx

PICTURE = "<w:drawing><wp:inline><wp:extent cx='1' cy='1'/><wp:docPr id='1' name='logo'/></wp:inline></w:drawing>"


@pytest.mark.parametrize("linked", [False, True])  # 不带链接的图片是对照：一直留着
def test_linked_picture_survives_translation_only(tmp_path: Path, linked: bool):
    picture = f"<w:r>{PICTURE}</w:r>"
    if linked:
        picture = f'<w:hyperlink w:anchor="top">{picture}</w:hyperlink>'
    doc = Document()
    doc.element.body.insert(
        0, parse_xml(f'<w:p {nsdecls("w", "wp")}>{picture}<w:r><w:t>公司标志说明</w:t></w:r></w:p>')
    )
    doc.save(str(tmp_path / "source.docx"))
    out = write_bilingual_docx(
        source_path=tmp_path / "source.docx",
        output_dir=tmp_path / "out",
        translations={"公司标志说明": "About the logo"},
        target_lang="en",
        output_translation_only=True,
    )
    body = Document(str(out)).element.body
    assert len(list(body.iter(qn("w:drawing")))) == 1
    assert len(list(body.iter(qn("w:hyperlink")))) == int(linked)
    assert "".join(node.text or "" for node in body.iter(qn("w:t"))) == "About the logo"


def test_emptied_text_link_is_still_removed(tmp_path: Path):
    doc = Document()
    doc.element.body.insert(0, parse_xml(
        f'<w:p {nsdecls("w")}><w:r><w:t>请登录</w:t></w:r>'
        '<w:hyperlink w:anchor="a"><w:r><w:t>网站</w:t></w:r></w:hyperlink></w:p>'
    ))
    doc.save(str(tmp_path / "source.docx"))
    out = write_bilingual_docx(
        source_path=tmp_path / "source.docx", output_dir=tmp_path / "out",
        translations={"请登录网站": "Log in"}, target_lang="en", output_translation_only=True,
    )
    assert not list(Document(str(out)).element.body.iter(qn("w:hyperlink")))


@pytest.mark.parametrize("picture_first", [True, False])
def test_linked_picture_keeps_its_link_next_to_formatted_text(tmp_path: Path, picture_first: bool):
    """段里有加粗、按标记写回时，图片还在原来的链接里。"""
    link = f'<w:hyperlink w:anchor="top"><w:r>{PICTURE}</w:r></w:hyperlink>'
    words = "<w:r><w:t>公司标志</w:t></w:r>"
    content = (link + words if picture_first else words + link) + "<w:r><w:rPr><w:b/></w:rPr><w:t>说明</w:t></w:r>"
    doc = Document()
    doc.element.body.insert(0, parse_xml(f'<w:p {nsdecls("w", "wp")}>{content}</w:p>'))
    doc.save(str(tmp_path / "source.docx"))
    segment = extract_word_segments(tmp_path / "source.docx", target_lang="en")[0]
    translated = segment.marked_source.replace("公司标志", "Logo ").replace("说明", "note")
    out = write_bilingual_docx(
        source_path=tmp_path / "source.docx", output_dir=tmp_path / "out", translations={"公司标志说明": "Logo note"},
        marked_translations={"公司标志说明": (segment.marked_source, translated)},
        target_lang="en", output_translation_only=True,
    )
    body = Document(str(out)).element.body
    links = list(body.iter(qn("w:hyperlink")))
    assert [len(list(item.iter(qn("w:drawing")))) for item in links] == [1]
    assert links[0].get(qn("w:anchor")) == "top"
    assert "".join(node.text or "" for node in body.iter(qn("w:t"))) == "Logo note"
