"""行内和页眉页脚里的内容控件（w:sdt）、用域写的超链接里的字照常翻译（core/markup_wrappers.py）。"""

from __future__ import annotations

import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from lxml import etree

from core.markup_wrappers import save_document, unwrap_wrapper_tags
from core.word_document import (
    detect_hidden_word_content,
    extract_word_segments,
    normalize_docx_automatic_numbering,
    write_bilingual_docx,
)
from core.word_layout_fixes import join_wrapped_line_breaks_in_file
from tests.test_word_embedded_text import build_document

W = nsdecls("w")
DATED = "签订日期为2008年5月1日，合同生效。"
TITLE = "页眉里绑定的标题"
LINKED = "整段都是链接的说明文字"
MIXED = "详细要求请访问公司网站说明"
HINT = "单击此处输入文字"


def _run(text: str) -> str:
    return f"<w:r><w:t>{text}</w:t></w:r>"


def _text(element) -> str:
    return "".join(node.text or "" for node in element.iter(qn("w:t")))


def _control(inner: str, properties: str = "<w:date/>") -> str:
    return f"<w:sdt><w:sdtPr>{properties}</w:sdtPr><w:sdtContent>{inner}</w:sdtContent></w:sdt>"


def _link_field(text: str, code: str = 'HYPERLINK "https://example.com/a" \\o "提示"') -> str:
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f"<w:r><w:instrText> {code} </w:instrText></w:r>"
        f'<w:r><w:fldChar w:fldCharType="separate"/></w:r>{_run(text)}<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


BINDING = '<w:dataBinding w:xpath="/a" w:storeItemID="{6C3C8BC8-F283-45AE-878A-BAB7291924A1}"/>'


def _document(path: Path) -> None:
    doc = Document()
    end = doc.element.body[-1]
    for inner in (
        # 控件里再套控件
        _run("签订日期为") + _control(_control(_run("2008年")) + _run("5月1日")) + _run("，合同生效。"),
        _run("项目名称：") + _control(_run(HINT), "<w:showingPlcHdr/>"),
        _link_field(LINKED),
        _run("详细要求请访问") + _link_field("公司网站说明"),
        _link_field("第一章总则", 'HYPERLINK \\l "_Toc123"'),
        _run("前面的字") + "<w:r><w:ruby><w:rubyPr/><w:rt><w:r><w:t>zhu</w:t></w:r></w:rt>"
        f"<w:rubyBase>{_run('注音')}</w:rubyBase></w:ruby></w:r>",
    ):
        end.addprevious(parse_xml(f"<w:p {W}>{inner}</w:p>"))
    header = doc.sections[0].header
    header.paragraphs[0].text = "页眉普通文字"
    for block in (
        _control(f"<w:p>{_run(TITLE)}</w:p>", BINDING),
        f"<w:p>{_run('编号')}{_control(_run('页眉行内控件'))}</w:p>",
        _control('<w:p><w:r><w:t>第 </w:t></w:r><w:fldSimple w:instr="PAGE"><w:r><w:t>1</w:t></w:r></w:fldSimple></w:p>', "<w:docPartObj/>"),
        _control(f"<w:p>{_run(HINT)}</w:p>", "<w:showingPlcHdr/>"),
    ):
        root = parse_xml(f"<w:hdr {W}>{block}</w:hdr>")
        header._element.append(root[0])
    doc.save(str(path))


class InlineControlTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "a.docx"
        _document(self.source)

    def _sources(self) -> list[str]:
        return [s.source for s in extract_word_segments(self.source, target_lang="en", include_headers_footers=True)]

    def _write(self, *, only: bool):
        output = write_bilingual_docx(
            source_path=self.source,
            output_dir=self.root / f"out{only}",
            translations={source: f"EN {index}" for index, source in enumerate(self._sources())},
            target_lang="en",
            translate_headers_footers=True,
            output_translation_only=only,
        )
        return Document(str(output))

    def _en(self, source: str) -> str:
        return f"EN {self._sources().index(source)}"

    def test_text_in_controls_and_link_fields_is_sent_in_place(self) -> None:
        sources = self._sources()
        for text in (DATED, LINKED, MIXED, TITLE, "页眉普通文字", "编号页眉行内控件"):
            self.assertEqual(sources.count(text), 1, text)
        self.assertFalse([text for text in sources if HINT in text or "第一章" in text or text.startswith("第 ")])

    def test_what_is_still_left_out_is_reported(self) -> None:
        report = detect_hidden_word_content(self.source)
        self.assertEqual((report.inline_control_count, report.ruby_count, report.total), (1, 1, 2))
        self.assertEqual((report.with_headers().total, report.header_control_count), (3, 1))
        self.assertEqual(report.describe(), "内容控件 1 处、带注音的文字 1 处")

    def test_bilingual_keeps_the_controls_around_the_source(self) -> None:
        doc = self._write(only=False)
        paragraphs = list(doc.element.body.iter(qn("w:p")))
        first = paragraphs[0]
        self.assertEqual(_text(first), DATED)
        outer = first.find(qn("w:sdt"))
        self.assertEqual(_text(outer), "2008年5月1日")
        self.assertEqual(_text(outer.find(f"{qn('w:sdtContent')}/{qn('w:sdt')}")), "2008年")
        self.assertEqual(_text(paragraphs[1]), self._en(DATED))
        header = doc.sections[0].header._element
        texts = [_text(p) for p in header.iter(qn("w:p"))]
        self.assertIn(f"{TITLE} / {self._en(TITLE)}", texts)
        # 译文写进了绑定属性的控件：解除绑定，Word 打开时才不会盖掉译文
        self.assertIsNone(next(header.iter(qn("w:dataBinding")), None))

    def test_translation_only_leaves_no_source_behind(self) -> None:
        doc = self._write(only=True)
        texts = [_text(p) for p in doc.element.body.iter(qn("w:p"))]
        self.assertEqual(texts[0], self._en(DATED))
        self.assertEqual(texts[2:4], [self._en(LINKED), self._en(MIXED)])
        self.assertIn(HINT, texts[1])
        self.assertIn("注音", texts[5])  # 报告说保持原文，就不能删掉
        header = [_text(p) for p in doc.sections[0].header._element.iter(qn("w:p"))]
        self.assertEqual(header[:3], [self._en(t) for t in ("页眉普通文字", TITLE, "编号页眉行内控件")])

    def test_link_field_becomes_the_same_link(self) -> None:
        doc = self._write(only=False)
        links = list(doc.element.body.iter(qn("w:hyperlink")))
        self.assertEqual([_text(link) for link in links], [LINKED, "公司网站说明"])
        for link in links:
            self.assertEqual(doc.part.rels[link.get(qn("r:id"))].target_ref, "https://example.com/a")
            self.assertEqual(link.get(qn("w:tooltip")), "提示")

    def test_opening_and_saving_puts_every_control_back(self) -> None:
        def body(path: Path) -> bytes:
            with zipfile.ZipFile(path) as package:
                root = etree.fromstring(package.read("word/header1.xml"))
                document = etree.fromstring(package.read("word/document.xml"))
            return etree.tostring(root, method="c14n") + etree.tostring(document[0][0], method="c14n")

        saved = self.root / "saved.docx"
        save_document(unwrap_wrapper_tags(Document(str(self.source))), saved)
        self.assertEqual(body(saved), body(self.source))

    def _one_paragraph(self, inner: str) -> Path:
        doc = Document()
        doc.element.body.insert(0, parse_xml(f"<w:p {W}>{inner}</w:p>"))
        path = self.root / "one.docx"
        doc.save(str(path))
        return path

    def test_preparing_the_source_keeps_the_controls(self) -> None:
        """翻译前把自动编号写成文字、合并句中折行，控件都还在。"""
        numbered = self._one_paragraph(
            '<w:pPr><w:pStyle w:val="ListNumber"/></w:pPr>' + _control(_run("下拉选项内容"), "<w:dropDownList/>") + _run("后面的字")
        )
        result = normalize_docx_automatic_numbering(numbered, output_path=self.root / "numbered.docx")
        self.assertEqual(result.stats.labels_prepended, 1)
        paragraph = Document(str(result.path)).element.body[0]
        self.assertEqual(_text(paragraph.find(qn("w:sdt"))), "下拉选项内容")
        self.assertRegex(_text(paragraph), r"^1\W+下拉选项内容后面的字$")

        wrapped = self._one_paragraph(
            _control("<w:r><w:t>The contractor shall submit the</w:t><w:br/><w:t>detailed programme of works.</w:t></w:r>", "<w:text/>")
        )
        self.assertEqual(join_wrapped_line_breaks_in_file(wrapped), 1)
        control = Document(str(wrapped)).element.body[0].find(qn("w:sdt"))
        self.assertEqual(_text(control), "The contractor shall submit the detailed programme of works.")

    def test_bound_control_in_a_text_box_and_link_field_in_a_footnote(self) -> None:
        build_document(self.source, cy=3 * 914400)
        with zipfile.ZipFile(self.source) as package:
            items = {name: package.read(name) for name in package.namelist()}
        box = "<w:txbxContent>"
        items["word/document.xml"] = items["word/document.xml"].replace(
            box.encode(), (box + _control(f"<w:p>{_run(TITLE)}</w:p>", BINDING)).encode()
        )
        items["word/footnotes.xml"] = items["word/footnotes.xml"].replace(
            '<w:r><w:t xml:space="preserve"> 脚注正文</w:t></w:r>'.encode(), _link_field(LINKED).encode()
        )
        with zipfile.ZipFile(self.source, "w") as package:
            for name, blob in items.items():
                package.writestr(name, blob)
        for only in (False, True):
            output = self._write(only=only)
            self.assertIn(self._en(TITLE), _text(output.element.body))
            self.assertIsNone(next(output.element.body.iter(qn("w:dataBinding")), None))
            notes = next(p for p in output.part.package.iter_parts() if str(p.partname) == "/word/footnotes.xml")
            self.assertIn(self._en(LINKED), _text(parse_xml(notes.blob)))
            self.assertEqual(LINKED in _text(parse_xml(notes.blob)), not only)
            if not only:
                self.assertEqual([rel.target_ref for rel in notes.rels.values()], ["https://example.com/a"])

    def test_whole_paragraph_controls_left_as_they_are_are_reported(self) -> None:
        doc = Document()
        for properties in ("<w:showingPlcHdr/>", BINDING, "<w:text/>"):
            block = parse_xml(f"<w:body {W}>{_control(f'<w:p>{_run(HINT)}</w:p>', properties)}</w:body>")[0]
            doc.element.body.insert(0, block)
        doc.save(str(self.source))
        self.assertEqual(detect_hidden_word_content(self.source).total, 2)

    def test_unusual_fields_are_left_alone(self) -> None:
        nested = _link_field("外面").replace("HYPERLINK", 'HYPERLINK </w:instrText></w:r><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>', 1)
        for inner in (nested, _link_field("字", "HYPERLINK"), _link_field("字", 'REF "a"'), _link_field("字").rsplit("<w:r>", 1)[0]):
            doc = Document()
            doc.element.body.insert(0, parse_xml(f"<w:p {W}>{inner}</w:p>"))
            before = etree.tostring(doc.element)
            unwrap_wrapper_tags(doc)
            self.assertEqual(etree.tostring(doc.element), before)


if __name__ == "__main__":
    unittest.main()
