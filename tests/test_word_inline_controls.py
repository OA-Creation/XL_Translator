"""行内和页眉页脚里的内容控件（w:sdt）里的字照常翻译（core/markup_wrappers.py）。"""

from __future__ import annotations

import re
import time
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from lxml import etree

from core.markup_wrappers import _INLINE_PARENTS, output_may_miss_text, save_document, unwrap_wrapper_tags
from core.parse_cache import clear_all_parse_caches
from core.word_document import (
    detect_hidden_word_content,
    extract_word_segments,
    normalize_docx_automatic_numbering,
    write_bilingual_docx,
)
from core.word_layout_fixes import join_wrapped_line_breaks_in_file
from tests.test_review_edit import ReviewEditHarness
from tests.test_word_embedded_text import build_document

W = nsdecls("w")
DATED = "签订日期为2008年5月1日，合同生效。"
TITLE = "页眉里绑定的标题"
HINT = "单击此处输入文字"
NOTE = "脚注控件里的说明"


def _run(text: str) -> str:
    return f"<w:r><w:t>{text}</w:t></w:r>"


def _text(element) -> str:
    text = "".join(node.text or "" for node in element.iter(qn("w:t")))
    return re.sub("[\u202a-\u202e]", "", text)  # 书写方向换成的控制字符


def _control(inner: str, properties: str = "<w:date/>") -> str:
    return f"<w:sdt><w:sdtPr>{properties}</w:sdtPr><w:sdtContent>{inner}</w:sdtContent></w:sdt>"


RUBY = f"<w:r><w:ruby><w:rubyPr/><w:rt>{_run('zhu')}</w:rt><w:rubyBase>{_run('注音')}</w:rubyBase></w:ruby></w:r>"
W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
DIRECTED = f'<w:bdo w:val="rtl">{_run("甲乙")}</w:bdo>'
BINDING = '<w:dataBinding w:xpath="/a" w:storeItemID="{6C3C8BC8-F283-45AE-878A-BAB7291924A1}"/>'


def _one_paragraph(path: Path, inner: str) -> Path:
    doc = Document()
    doc.element.body.insert(0, parse_xml(f"<w:p {W}>{inner}</w:p>"))
    doc.save(str(path))
    return path


def _document(path: Path) -> None:
    doc = Document()
    end = doc.element.body[-1]
    for inner in (
        # 控件里再套控件
        _run("签订日期为") + _control(_control(_run("2008年")) + _run("5月1日")) + _run("，合同生效。"),
        _run("项目名称：") + _control(_run(HINT), "<w:showingPlcHdr/>"),
        _run("前面的字") + RUBY,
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
        issues: list[dict] = []
        self.output = write_bilingual_docx(
            source_path=self.source,
            output_dir=self.root / f"out{only}",
            translations={source: f"EN {index}" for index, source in enumerate(self._sources())},
            target_lang="en",
            translate_headers_footers=True,
            output_translation_only=only,
            issue_callback=issues.append,
        )
        self.assertEqual(issues, [{"kind": "unbound_control", "count": 1}])
        return Document(str(self.output))

    def _en(self, source: str) -> str:
        return f"EN {self._sources().index(source)}"

    def test_text_in_controls_is_sent_in_place(self) -> None:
        sources = self._sources()
        for text in (DATED, TITLE, "页眉普通文字", "编号页眉行内控件"):
            self.assertEqual(sources.count(text), 1, text)
        self.assertFalse([text for text in sources if HINT in text or text.startswith("第 ")])

    def test_what_is_still_left_out_is_reported(self) -> None:
        report = detect_hidden_word_content(self.source)
        self.assertEqual((report.inline_control_count, report.ruby_count, report.total), (1, 1, 2))
        self.assertEqual((report.with_headers().total, report.header_control_count), (3, 1))
        self.assertEqual(report.describe(), "内容控件 1 处、带注音的文字 1 处")

    def test_bilingual_keeps_the_controls_around_the_source(self) -> None:
        doc = self._write(only=False)
        paragraphs = list(doc.element.body.iter(qn("w:p")))
        self.assertEqual([_text(p) for p in paragraphs[:2]], [DATED, self._en(DATED)])
        self.assertEqual([_text(control) for control in paragraphs[0].iter(qn("w:sdt"))], ["2008年5月1日", "2008年"])
        header = doc.sections[0].header._element
        self.assertIn(f"{TITLE} / {self._en(TITLE)}", [_text(p) for p in header.iter(qn("w:p"))])
        # 译文写进了绑定属性的控件：解除绑定，Word 打开时才不会盖掉译文
        self.assertIsNone(next(header.iter(qn("w:dataBinding")), None))

    def test_translation_only_leaves_no_source_behind(self) -> None:
        doc = self._write(only=True)
        texts = [_text(p) for p in doc.element.body.iter(qn("w:p"))]
        self.assertEqual(texts[0], self._en(DATED))
        self.assertIn(HINT, texts[1])
        self.assertIn("注音", texts[2])  # 报告说保持原文，就不能删掉
        header = [_text(p) for p in doc.sections[0].header._element.iter(qn("w:p"))]
        self.assertEqual(header[:3], [self._en(t) for t in ("页眉普通文字", TITLE, "编号页眉行内控件")])

    def test_opening_and_saving_puts_every_control_back(self) -> None:
        def parts(path: Path) -> list[bytes]:
            doc = Document(str(path))
            return [etree.tostring(root, method="c14n") for root in (doc.element, doc.sections[0].header._element)]

        saved = self.root / "saved.docx"
        save_document(unwrap_wrapper_tags(Document(str(self.source))), saved)
        self.assertEqual(parts(saved), parts(self.source))

    def test_preparing_the_source_keeps_the_controls(self) -> None:
        """翻译前把自动编号写成文字、合并句中折行，控件都还在。"""
        inserted = f'<w:ins w:id="1" w:author="a">{_run("插入")}</w:ins>'
        for first in ("", '<w:proofErr w:type="spellStart"/>', '<w:bookmarkStart w:id="5" w:name="x"/><w:bookmarkEnd w:id="5"/>',
                      f'<w:hyperlink w:anchor="z">{_run("链接")}</w:hyperlink>', inserted, _control(_run("里层")),
                      _control(_run(HINT), "<w:showingPlcHdr/>"), RUBY, DIRECTED):
            for inner in (_control(first + _run("选项")), first + _control(_run("选项"))):
                if inner.startswith("<w:ins"):
                    continue  # 段首是修订：编号的位置和没有控件时一样，不归这里
                with self.subTest(inner):
                    numbered = _one_paragraph(self.source, '<w:pPr><w:pStyle w:val="ListNumber"/></w:pPr>' + inner + _run("后面"))
                    before = Document(str(numbered)).element.body[0]
                    result = normalize_docx_automatic_numbering(numbered, output_path=self.root / "numbered.docx")
                    after = Document(str(result.path)).element.body[0]
                    self.assertRegex(_text(after), rf"^1\W+{_text(before)}$")
                    self.assertEqual(*([_text(control) for control in p.iter(qn("w:sdt"))] for p in (before, after)))

        broken = "<w:r><w:t>The contractor shall submit the</w:t><w:br/><w:t>detailed programme of works.</w:t></w:r>"
        wrapped = _one_paragraph(self.source, _control(broken))
        self.assertEqual(join_wrapped_line_breaks_in_file(wrapped), 1)
        control = Document(str(wrapped)).element.body[0].find(qn("w:sdt"))
        self.assertEqual(_text(control), "The contractor shall submit the detailed programme of works.")

    def test_controls_in_a_text_box_and_a_footnote(self) -> None:
        build_document(self.source, cy=3 * 914400)
        with zipfile.ZipFile(self.source) as package:
            items = {name: package.read(name) for name in package.namelist()}
        box = "<w:txbxContent>"
        items["word/document.xml"] = items["word/document.xml"].replace(
            box.encode(), (box + _control(f"<w:p>{_run(TITLE)}</w:p>", BINDING) + _control(f"<w:p>{_run(HINT)}</w:p>", "<w:showingPlcHdr/>")).encode()
        )
        items["word/footnotes.xml"] = items["word/footnotes.xml"].replace(
            '<w:r><w:t xml:space="preserve"> 脚注正文</w:t></w:r>'.encode(), _control(_run(NOTE)).encode()
        )
        with zipfile.ZipFile(self.source, "w") as package:
            for name, blob in items.items():
                package.writestr(name, blob)
        for only in (False, True):
            output = self._write(only=only)
            self.assertIn(self._en(TITLE), _text(output.element.body))
            self.assertNotIn(HINT, self._sources())
            self.assertIsNone(next(output.element.body.iter(qn("w:dataBinding")), None))
            notes = next(p for p in output.part.package.iter_parts() if str(p.partname) == "/word/footnotes.xml")
            self.assertIn(self._en(NOTE), _text(parse_xml(notes.blob)))
            self.assertEqual([_text(c) for c in parse_xml(notes.blob).iter(qn("w:sdt"))], [] if only else [NOTE])
            self.assertFalse(output_may_miss_text(self.output))
        self.assertTrue(output_may_miss_text(self.source))
        with zipfile.ZipFile(self.source, "w") as package:  # 文档构建基块不读，里面的控件不算
            package.writestr("word/glossary/document.xml", items["word/footnotes.xml"])
        self.assertFalse(output_may_miss_text(self.source))

    def test_translating_revisions_leaves_hints_and_readings_alone(self) -> None:
        hint = _control(_run(HINT), "<w:showingPlcHdr/>")
        inserted = f'<w:ins w:id="1" w:author="a">{_run("新增的说明")}</w:ins>'
        path = _one_paragraph(self.source, _run("前面的字") + hint + RUBY + _control(_run("控件内容")) + inserted)
        sources = [s.source for s in extract_word_segments(path, target_lang="en", revision_mode="translate")]
        self.assertEqual(sources, ["前面的字控件内容", "前面的字控件内容新增的说明"])
        for only in (False, True):
            output = write_bilingual_docx(
                source_path=path, output_dir=self.root, translations={text: f"EN {len(text)}" for text in sources},
                target_lang="en", output_translation_only=only, revision_mode="translate",
            )
            body = Document(str(output)).element.body
            self.assertEqual(_text(body.find(f".//{qn('w:showingPlcHdr')}").getparent().getparent()), HINT)
            self.assertEqual([_text(ruby) for ruby in body.iter(qn("w:ruby"))], ["zhu注音"])
            self.assertEqual("前面的字" in _text(body), not only)

    def test_block_controls_with_revisions(self) -> None:
        """绑定数据、显示着提示文字的整段控件里有修订：照样原样留着。w15 绑定的照常翻译并解除绑定；
        控件里只剩删除的字时，删除的字也要送翻。"""
        inserted = f'<w:ins w:id="1" w:author="a">{_run("新增")}</w:ins>'
        deleted = '<w:del w:id="2" w:author="a"><w:r><w:delText>一百万元</w:delText></w:r></w:del>'
        rich = f'<w15:dataBinding xmlns:w15="{W15}" w:xpath="/a"/>'
        doc = Document()
        for index, properties in enumerate((BINDING, "<w:showingPlcHdr/>", rich)):
            block = _control(f"<w:p>{_run(f'整段控件{index}')}{inserted}</w:p>", properties)
            doc.element.body.insert(index, parse_xml(f"<w:body {W}>{block}</w:body>")[0])
        doc.element.body.insert(0, parse_xml(f"<w:p {W}>{_run('金额为')}{_control(deleted)}{_run('整')}</w:p>"))
        doc.save(str(self.source))
        for mode in ("skip", "translate"):
            segments = extract_word_segments(self.source, target_lang="en", revision_mode=mode)
            sources = [segment.source for segment in segments]
            self.assertFalse([text for text in sources if "控件0" in text or "控件1" in text])
            self.assertEqual("金额为一百万元整" in sources, mode == "translate")
            issues: list[dict] = []
            output = write_bilingual_docx(
                source_path=self.source, output_dir=self.root, translations={text: "EN" for text in sources},
                target_lang="en", output_translation_only=True, revision_mode=mode, issue_callback=issues.append,
            )
            self.assertEqual(issues, [{"kind": "unbound_control", "count": 1}])
            blocks = [_text(block) for block in Document(str(output)).element.body.iterchildren(qn("w:sdt"))]
            self.assertEqual(blocks[:2], ["整段控件0新增", "整段控件1新增"])

    def test_whole_paragraph_controls_left_as_they_are_are_reported(self) -> None:
        doc = Document()
        for properties in ("<w:showingPlcHdr/>", BINDING, "<w:text/>"):
            block = parse_xml(f"<w:body {W}>{_control(f'<w:p>{_run(HINT)}</w:p>', properties)}</w:body>")[0]
            doc.element.body.insert(0, block)
        doc.save(str(self.source))
        self.assertEqual(detect_hidden_word_content(self.source).total, 2)


class ContinueTaskTests(ReviewEditHarness):
    def test_only_an_older_output_is_translated_again(self) -> None:
        """旧版本的成品译文缺控件里的字：不拿来当底稿。新版本的成品里控件也在，照常接着用。"""
        for name, parents, expected in (
            ("old", frozenset(), "本次将完整翻译"), ("new", _INLINE_PARENTS, "在上次翻译结果的基础上补译"),
        ):
            path = self.root / name / "a.docx"
            path.parent.mkdir()
            _one_paragraph(path, _run("详见") + _control(_run("项目网站")) + _run("说明"))
            with patch("core.markup_wrappers._INLINE_PARENTS", parents):
                first = self._run("word", path)
            clear_all_parse_caches()
            body = {"surface": "word", "source_path": str(path), "target_lang": "fr", "source_lang": "zh"}
            body |= {"untranslated_only": True, "resume_output_dir": first["result"]["output_dir"]}
            task_id = self.client.post("/api/tasks", json=body).json()["task_id"]
            deadline = time.monotonic() + 60
            while not (status := self.client.get(f"/api/tasks/{task_id}").json()).get("terminal"):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            self.assertIn(expected, "".join(line["message"] for line in status["logs"]))


if __name__ == "__main__":
    unittest.main()
