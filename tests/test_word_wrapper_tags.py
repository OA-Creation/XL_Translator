"""智能标记（w:smartTag）、自定义 XML（w:customXml）、书写方向（w:dir / w:bdo）里的字照常翻译
（core/markup_wrappers.py）。

主要的判断办法：同一份文档，一份套上智能标记和自定义 XML、一份不套，抽出来的原文和写出来的成品
必须逐字节一样；书写方向的外壳则在成品的原文里换成方向控制字符，送翻的文字里没有。
"""

from __future__ import annotations

import time
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.text.paragraph import Paragraph
from lxml import etree

from core.parse_cache import clear_all_parse_caches
from core.review_edit import store
from core.word_coverage import build_word_coverage_plan, write_untranslated_docx
from core.word_document import _prepend_paragraph_text, extract_word_segments, write_bilingual_docx
from core.word_inline_marks import paragraph_marks
from core.markup_wrappers import drop_direction_marks, fill_direction_marks, output_may_miss_text, unwrap_root, unwrap_wrapper_tags
from tests.test_review_edit import CALLS, ReviewEditHarness, _parts
from tests.test_word_embedded_text import build_document
from tests.test_word_inline_marks import _add_hyperlink

DATED = "本工程自2008年5月1日起开工，混凝土厚度为150毫米。"
DATED_EN = "Works start on 1 May 2008; the concrete is 150 mm thick."
WHOLE = "北京市朝阳区建国路"
CONTROLS = "\u202a\u202b\u202c\u202d\u202e"
RUN = "<w:r><w:t>{}</w:t></w:r>".format


def _plain_document(path: Path) -> None:
    """正文、表格、链接、文本框、脚注尾注、页眉页脚都有字的文档（没有外壳）。"""
    build_document(path, cy=3 * 914400)
    doc = Document(str(path))
    paragraph = doc.add_paragraph("本工程自")
    paragraph.add_run("2008年5月1日").bold = True
    for text in ("起开工，混凝土厚度为", "150毫米", "。"):
        paragraph.add_run(text)
    doc.add_paragraph(WHOLE)
    linked = doc.add_paragraph("详见")
    _add_hyperlink(linked, "项目网站说明", "https://example.com")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "施工日期安排"
    table.cell(0, 1).text = "栏杆高度要求"
    doc.sections[0].header.paragraphs[0].text = "负极材料项目"
    doc.sections[0].footer.paragraphs[0].text = "施工组织设计"
    doc.save(str(path))


def _wrap(element, tag: str) -> None:
    """给 element 套两层外壳，各带自己的属性节点。"""
    for depth in ("inner", "outer"):
        shell = parse_xml(
            f'<w:{tag} {nsdecls("w")} w:uri="urn:schemas-microsoft-com:office:smarttags" w:element="{depth}">'
            f'<w:{tag}Pr><w:attr w:name="Year" w:val="2008"/></w:{tag}Pr></w:{tag}>'
        )
        element.addprevious(shell)
        shell.append(element)
        element = shell


def _changed_copy(source: Path, target: Path, change) -> None:
    """另存一份，每个有文字的部件先交给 change(部件名, 根节点) 改。"""
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        for name in old.namelist():
            blob = old.read(name)
            if name.startswith("word/") and name.endswith(".xml") and b"<w:r>" in blob:
                root = parse_xml(blob)
                change(name, root)
                blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
            new.writestr(name, blob)


def _wrap_everything(name: str, root) -> None:
    for run in list(root.iter(qn("w:r"))):
        _wrap(run, "smartTag")
    if name == "word/document.xml":
        for block in list(root[0])[:-1]:
            _wrap(block, "customXml")


def _bdo_everything(_name: str, root) -> None:
    for run in [run for run in root.iter(qn("w:r")) if run.find(qn("w:t")) is not None]:
        shell = parse_xml(f'<w:bdo {nsdecls("w")} w:val="rtl"/>')
        run.addprevious(shell)
        shell.append(run)


def _text(root) -> str:
    return "".join(node.text or "" for node in root.iter(qn("w:t")))


def _translations(path: Path) -> dict[str, str]:
    sources = [segment.source for segment in extract_word_segments(path, target_lang="en", include_headers_footers=True)]
    return {source: DATED_EN if source == DATED else f"Text {index}" for index, source in enumerate(sources)}


class WrapperTagTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name in ("plain", "wrapped"):
            (self.root / name).mkdir()
        self.plain = self.root / "plain" / "a.docx"
        self.wrapped = self.root / "wrapped" / "a.docx"
        _plain_document(self.plain)
        _changed_copy(self.plain, self.wrapped, _wrap_everything)

    def _assert_same_segments(self) -> None:
        kwargs = {"target_lang": "en", "include_headers_footers": True}
        self.assertEqual(extract_word_segments(self.wrapped, **kwargs), extract_word_segments(self.plain, **kwargs))

    def _marked_translation(self) -> dict:
        doc = unwrap_wrapper_tags(Document(str(self.wrapped)))
        marks = paragraph_marks(next(p for p in doc.paragraphs if p.text == DATED))
        assert marks is not None
        self.assertEqual(marks.marked_text, "本工程自<g1>2008年5月1日</g1>起开工，混凝土厚度为150毫米。")
        return {DATED: (marks.marked_text, "Works start on <g1>1 May 2008</g1>; the concrete is 150 mm thick.")}

    def test_extracts_the_same_sources_in_the_same_places(self) -> None:
        self._assert_same_segments()
        sources = set(_translations(self.wrapped))
        self.assertLessEqual({DATED, WHOLE, "详见项目网站说明", "施工日期安排", "负极材料项目", "图例说明", "脚注正文"}, sources)

    def test_written_files_match_the_document_without_wrappers(self) -> None:
        translations = _translations(self.plain)
        marked = self._marked_translation()
        for only in (False, True):
            outputs = [
                write_bilingual_docx(
                    source_path=source, output_dir=source.parent / f"out{only}", translations=dict(translations),
                    target_lang="en", translate_headers_footers=True, output_translation_only=only, marked_translations=marked,
                )
                for source in (self.plain, self.wrapped)
            ]
            self.assertEqual(_parts(outputs[1]), _parts(outputs[0]))
            paragraphs = Document(str(outputs[1])).paragraphs
            translated = next(p for p in paragraphs if p.text == DATED_EN)
            self.assertEqual([run.text for run in translated.runs if run.bold], ["1 May 2008"])
            self.assertEqual(any(p.text == DATED for p in paragraphs), not only)

    def test_fills_only_the_missing_paragraph_when_continuing(self) -> None:
        translations = _translations(self.plain)
        outputs = []
        for source in (self.plain, self.wrapped):
            plan = build_word_coverage_plan(source, target_lang="en", source_lang="zh")
            self.assertIn(DATED, {unit.source_text for unit in plan.units})
            filled = {"output_dir": source.parent / "filled", "plan": plan, "translations": dict(translations)}
            outputs.append(write_untranslated_docx(source_path=source, target_lang="en", source_lang="zh", **filled))
        self.assertEqual(_parts(outputs[1]), _parts(outputs[0]))

    def test_direction_stays_with_the_source_and_out_of_the_translation(self) -> None:
        """书写方向决定显示顺序：成品里的原文换成标准规定的等效控制字符；送翻的原文和译文里都没有。"""
        nested = f'<w:bdo w:val="rtl">{RUN("12")}{RUN("34")}</w:bdo>'
        shells = f'<w:dir w:val="rtl">{nested}{RUN("号门")}</w:dir>'
        doc = Document()
        for inner in (shells + RUN("旁边。"), f'<w:ins w:id="7" w:author="a">{shells}</w:ins>'):
            doc.element.body.insert(0, parse_xml(f'<w:p {nsdecls("w")}>{RUN("安装在")}{inner}</w:p>'))
        doc.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]._p.append(
            parse_xml(f'<w:dir {nsdecls("w")} w:val="rtl">{RUN("栏杆高度要求")}</w:dir>')
        )
        path = self.root / "d.docx"
        doc.save(str(path))
        source, shown = "安装在1234号门旁边。", "安装在\u202b\u202e1234\u202c号门\u202c旁边。"
        sources = [item.source for item in extract_word_segments(path, target_lang="en")]
        self.assertIn(source, sources)
        self.assertFalse(set("".join(sources)) & set(CONTROLS))
        for only in (False, True):
            output = write_bilingual_docx(
                source_path=path, output_dir=self.root / f"out{only}", target_lang="en", output_translation_only=only,
                translations={source: "Next to the gate.", "栏杆高度要求": "Handrail height"},
            )
            texts = [_text(p) for p in Document(str(output)).element.body.iter(qn("w:p"))]
            self.assertEqual(texts.count("Next to the gate."), 1)
            self.assertIn("Handrail height", texts)
            self.assertEqual(shown in texts, not only)
            self.assertEqual("\u202b栏杆高度要求\u202c" in texts, not only)
            again = extract_word_segments(output, target_lang="en")
            self.assertFalse(set("".join(item.source for item in again)) & set(CONTROLS))
            self.assertFalse(output_may_miss_text(output))

    def test_direction_with_local_format_note_header_and_number(self) -> None:
        """段内格式标记、脚注、页眉同一行、自动编号转文字：控制字符都只包住原文那一截。"""
        _changed_copy(self.plain, self.wrapped, _bdo_everything)
        self._assert_same_segments()
        marked = self._marked_translation()
        translations = _translations(self.plain)
        for only in (False, True):
            output = write_bilingual_docx(
                source_path=self.wrapped, output_dir=self.root / f"out{only}", translations=dict(translations),
                target_lang="en", translate_headers_footers=True, output_translation_only=only, marked_translations=marked,
            )
            with zipfile.ZipFile(output) as package:
                for name in ("word/document.xml", "word/header1.xml", "word/footnotes.xml"):
                    text = _text(parse_xml(package.read(name)))
                    self.assertEqual("\u202e" in text, not only, name)
                    self.assertNotRegex(text, "\u202e[^\u202c]*(Text|Works)")
                    self.assertEqual(text.count("\u202e"), text.count("\u202c"))
        bdo, link = '<w:bdo w:val="rtl">{}</w:bdo>'.format, "<w:hyperlink>{}</w:hyperlink>".format
        for inner in (bdo(RUN("甲乙")), bdo(link(RUN("甲乙"))), link(bdo(RUN("甲乙")))):
            paragraph = parse_xml(f'<w:p {nsdecls("w")}>{inner}</w:p>')
            unwrap_root(paragraph)
            self.assertTrue(_prepend_paragraph_text(Paragraph(paragraph, None), "1."))
            fill_direction_marks(paragraph)
            self.assertEqual([node.text for node in paragraph.iter(qn("w:t"))], ["1. ", "\u202e", "甲乙", "\u202c"])
            self.assertEqual(paragraph[0].tag, qn("w:r"))

    def test_direction_characters_stay_outside_fields_textboxes_and_revisions(self) -> None:
        """控制字符写在外壳原来的首尾，不写进域的结果、文本框、修订里的字；半截的域不动。"""
        mark = '<w:r><w:fldChar w:fldCharType="{}"/></w:r>'.format
        begin = mark("begin") + "<w:r><w:instrText>PAGE</w:instrText></w:r>" + mark("separate") + RUN("3")
        field = begin + mark("end")
        outer = mark("begin") + "<w:r><w:instrText>IF</w:instrText></w:r>" + field + mark("separate") + RUN("甲") + mark("end")
        box = f'<w:r><w:pict><w:txbxContent><w:p>{RUN("框")}</w:p></w:txbxContent></w:pict></w:r>'
        revision = f'<w:ins w:id="1" w:author="a">{RUN("甲")}</w:ins>{RUN("乙")}'
        paragraph = f'<w:p {nsdecls("w")}>{{}}</w:p>'.format
        for inner in (field, outer, RUN("甲") + box, revision):
            with self.subTest(inner):
                wrapped = parse_xml(paragraph(f'<w:dir w:val="rtl">{inner}</w:dir>{RUN("后文")}'))
                self.assertTrue(unwrap_root(wrapped))
                fill_direction_marks(wrapped)
                marks = wrapped.findall(qn("w:smartTag"))
                self.assertEqual([node.text for m in marks for node in m.iter(qn("w:t"))], ["\u202b", "\u202c"])
                self.assertEqual(marks, [wrapped[0], wrapped[-2]])
                drop_direction_marks(wrapped)
                self.assertEqual(etree.tostring(wrapped), etree.tostring(parse_xml(paragraph(inner + RUN("后文")))))
        # 域跨段落时，每一段里的外壳都只有半截
        for inner in (begin, mark("end") + RUN("中") + begin, field + mark("separate") + RUN("中") + mark("end")):
            half = parse_xml(paragraph(f'<w:dir w:val="rtl">{inner}</w:dir>'))
            unwrap_root(half)
            self.assertEqual(etree.tostring(half), etree.tostring(parse_xml(paragraph(f'<w:dir w:val="rtl">{inner}</w:dir>'))))
        unwrap_root(empty := parse_xml(paragraph('<w:dir w:val="rtl"/><w:smartTag w:element="x"/>')))
        self.assertFalse(len(empty))

    def test_only_outputs_that_may_miss_text_are_translated_again(self) -> None:
        def inline(root) -> None:
            _wrap(next(node for node in root.iter(qn("w:t")) if node.text.strip()).getparent(), "smartTag")
        def empty(root) -> None:
            next(root.iter(qn("w:p"))).append(parse_xml(f'<w:smartTag {nsdecls("w")} w:element="x"/>'))
        def block(root) -> None:  # 旧版本整段没翻，原文还在，补译会补上
            _wrap(next(root.iter(qn("w:p"))), "customXml")
        def in_cell(root) -> None:  # 单元格整格判断，漏了其中一段看不出来
            cell = next(root.iter(qn("w:tc")))
            cell.append(parse_xml(f'<w:p {nsdecls("w")}>{RUN("乙段")}</w:p>'))
            _wrap(cell[-1], "customXml")

        target = self.root / "one.docx"
        for part in ("word/document.xml", "word/footnotes.xml", "word/header1.xml"):
            for change, expected in ((inline, True), (empty, False), (block, False), (len, False)):
                with self.subTest(part=part, change=change.__name__):
                    _changed_copy(self.plain, target, lambda name, root: change(root) if name == part else None)
                    with zipfile.ZipFile(target, "a") as package:  # 不翻译的部件里有外壳不算
                        shell = f'<w:smartTag w:element="x">{RUN("甲")}</w:smartTag>'
                        package.writestr("word/glossary/document.xml", f'<w:p {nsdecls("w")}>{shell}</w:p>')
                    self.assertEqual(output_may_miss_text(target), expected)
        _changed_copy(self.plain, target, lambda name, root: in_cell(root) if name == "word/document.xml" else None)
        self.assertTrue(output_may_miss_text(target))

    def test_document_without_wrappers_is_not_touched(self) -> None:
        doc = Document(str(self.plain))
        before = etree.tostring(doc.element)
        self.assertEqual(etree.tostring(unwrap_wrapper_tags(doc).element), before)


class WrapperTagTaskTests(ReviewEditHarness):
    def _run_as_older_version(self, path: Path) -> dict:
        with patch("core.markup_wrappers._ANNOTATIONS", ("{none}none",)):
            status = self._run("word", path)
        clear_all_parse_caches()  # 换了版本，以前读文件的结果不再用
        return status

    def _output(self, task_id: str) -> Path:
        return Path((store.load_ledger(task_id) or {})["files"][0]["output_path"])

    def test_whole_task_and_review_rewrite_match_the_plain_document(self) -> None:
        """整条任务（含编号预处理、按标记送翻）跑一遍，再从「复核译文」改一条写回。"""
        outputs = []
        for name in ("plain", "wrapped"):
            path = self.root / name / "a.docx"
            path.parent.mkdir()
            _plain_document(path)
            if name == "wrapped":
                _changed_copy(self.root / "plain" / "a.docx", path, _wrap_everything)
            task_id = self._run("word", path)["task_id"]
            file_key, row = self._row(self._page(task_id), DATED)
            self._edit(task_id, file_key, row["key"], value=DATED_EN)
            state = self._rewrite(task_id)
            self.assertTrue(state.get("ok"), state)
            output = self._output(task_id)
            self.assertIn(DATED_EN, [p.text for p in Document(str(output)).paragraphs])
            outputs.append(_parts(output))
            self._clear_memory()
        self.assertEqual(outputs[1], outputs[0])

    def test_continuing_an_older_output_translates_the_whole_sentence_again(self) -> None:
        """旧版本的成品译文缺字又看不出来：继续上次翻译时不拿它当底稿，整份重新翻。"""
        path, plain = self.root / "a.docx", self.root / "plain.docx"
        _plain_document(plain)
        _changed_copy(plain, path, _wrap_everything)
        first = self._run_as_older_version(path)
        self._clear_memory()
        CALLS.clear()
        body = {"surface": "word", "source_path": str(path), "target_lang": "fr", "source_lang": "zh"}
        body |= {"untranslated_only": True, "resume_output_dir": first["result"]["output_dir"]}
        task_id = self.client.post("/api/tasks", json=body).json()["task_id"]
        deadline = time.monotonic() + 60
        while not (status := self.client.get(f"/api/tasks/{task_id}").json()).get("terminal"):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertTrue(any("译文可能缺字。本次将完整翻译" in line["message"] for line in status["logs"]), status["logs"])
        self.assertIn("2008年5月1日", "".join(CALLS))

    def test_task_from_an_older_version_is_refused_and_the_output_is_kept(self) -> None:
        """旧版读不到智能标记里的字，记录里是缺字的原文：写回要拒绝，不能把那一段退回原文。"""
        self._check_older_task(self.root / "a.docx", None, "本工程自起开工，混凝土厚度为。")
        self._check_older_task(self.root / "b.docx", "施工日期安排", "施工日期安排")  # 缺字后正好和别处相同

    def _check_older_task(self, path: Path, plain: str | None, source: str) -> None:
        _plain_document(path)
        body = Document(str(path))
        dated = next(p for p in body.paragraphs if p.text == DATED)
        if plain is not None:
            for run in dated.runs[1:]:
                run.text = ""
            dated.runs[0].text = plain
            dated.runs[1].text = "2008年5月1日"
        for run in dated.runs[1::2]:
            _wrap(run._r, "smartTag")
        body.save(str(path))
        task_id = self._run_as_older_version(path)["task_id"]
        output = self._output(task_id)
        before = output.read_bytes()
        file_key, row = self._row(self._page(task_id), source)
        self._edit(task_id, file_key, row["key"], value=DATED_EN)
        state = self._rewrite(task_id)
        self.assertFalse(state.get("ok"), state)
        self.assertEqual(output.read_bytes(), before)
        self.assertIn("原文和翻译时的记录对不上", state["message"])
        self.assertEqual(self._page(task_id)["totals"]["pending"], 1)
