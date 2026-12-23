"""智能标记（w:smartTag）、自定义 XML（w:customXml）、书写方向（w:dir / w:bdo）里的字照常翻译
（core/markup_wrappers.py）。

主要的判断办法：同一份文档，一份套上智能标记和自定义 XML、一份不套，抽出来的原文和写出来的成品
必须逐字节一样；书写方向的外壳则和直接写了方向控制字符的文档一样。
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
from lxml import etree

from core.parse_cache import clear_all_parse_caches
from core.review_edit import store
from core.word_coverage import build_word_coverage_plan, write_untranslated_docx
from core.word_document import extract_word_segments, write_bilingual_docx
from core.word_inline_marks import paragraph_marks
from core.markup_wrappers import has_wrapper_tags, unwrap_root, unwrap_wrapper_tags
from tests.test_review_edit import CALLS, ReviewEditHarness, _parts
from tests.test_word_embedded_text import build_document
from tests.test_word_inline_marks import _add_hyperlink

DATED = "本工程自2008年5月1日起开工，混凝土厚度为150毫米。"
DATED_EN = "Works start on 1 May 2008; the concrete is 150 mm thick."
WHOLE = "北京市朝阳区建国路"


def _plain_document(path: Path) -> None:
    """正文、表格、链接、文本框、脚注尾注、页眉页脚都有字的文档（没有外壳）。"""
    build_document(path, cy=3 * 914400)
    doc = Document(str(path))
    paragraph = doc.add_paragraph("本工程自")
    paragraph.add_run("2008年5月1日").bold = True
    paragraph.add_run("起开工，混凝土厚度为")
    paragraph.add_run("150毫米")
    paragraph.add_run("。")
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


def _wrapped_copy(source: Path, target: Path) -> None:
    """每个 run 都套上智能标记，正文里的段落和表格再套上自定义 XML。"""
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        for name in old.namelist():
            blob = old.read(name)
            if name.startswith("word/") and name.endswith(".xml") and b"<w:r>" in blob:
                root = parse_xml(blob)
                for run in list(root.iter(qn("w:r"))):
                    _wrap(run, "smartTag")
                if name == "word/document.xml":
                    for block in list(root[0])[:-1]:
                        _wrap(block, "customXml")
                blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
            new.writestr(name, blob)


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
        _wrapped_copy(self.plain, self.wrapped)

    def test_extracts_the_same_sources_in_the_same_places(self) -> None:
        kwargs = {"target_lang": "en", "include_headers_footers": True}
        segments = extract_word_segments(self.wrapped, **kwargs)
        self.assertEqual(segments, extract_word_segments(self.plain, **kwargs))
        sources = {segment.source for segment in segments}
        self.assertLessEqual(
            {DATED, WHOLE, "详见项目网站说明", "施工日期安排", "负极材料项目", "施工组织设计", "图例说明", "脚注正文"}, sources
        )

    def test_written_files_match_the_document_without_wrappers(self) -> None:
        translations = _translations(self.plain)
        doc = unwrap_wrapper_tags(Document(str(self.wrapped)))
        dated = next(p for p in doc.paragraphs if p.text == DATED)
        marks = paragraph_marks(dated)
        assert marks is not None
        self.assertEqual(marks.marked_text, "本工程自<g1>2008年5月1日</g1>起开工，混凝土厚度为150毫米。")
        marked = {DATED: (marks.marked_text, "Works start on <g1>1 May 2008</g1>; the concrete is 150 mm thick.")}
        for only in (False, True):
            outputs = [
                write_bilingual_docx(
                    source_path=source,
                    output_dir=source.parent / f"out{only}",
                    translations=dict(translations),
                    target_lang="en",
                    translate_headers_footers=True,
                    output_translation_only=only,
                    marked_translations=marked,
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
            outputs.append(
                write_untranslated_docx(
                    source_path=source,
                    output_dir=source.parent / "filled",
                    plan=plan,
                    translations=dict(translations),
                    target_lang="en",
                    source_lang="zh",
                )
            )
        self.assertEqual(_parts(outputs[1]), _parts(outputs[0]))

    def test_direction_wrappers_become_the_equivalent_control_characters(self) -> None:
        """书写方向决定显示顺序：拆外壳时换成标准规定的等效字符，原文、双语、仅译文都不丢字也不乱序。"""

        def run(text: str) -> str:
            return f"<w:r><w:t>{text}</w:t></w:r>"

        nested = f'<w:bdo w:val="rtl">{run("12")}{run("34")}</w:bdo>'
        shells = f'<w:dir w:val="rtl">{nested}{run("号门")}</w:dir>'
        chars = "".join(run(text) for text in ("\u202b", "\u202e", "12", "34", "\u202c", "号门", "\u202c"))
        for name, inner in (("wrapped", shells), ("plain", chars)):
            doc = Document()
            doc.element.body.insert(0, parse_xml(f'<w:p {nsdecls("w")}>{run("安装在")}{inner}{run("旁边。")}</w:p>'))
            doc.save(str(self.root / name / "d.docx"))
        source = "安装在\u202b\u202e1234\u202c号门\u202c旁边。"
        for only in (False, True):
            outputs = []
            for name in ("wrapped", "plain"):
                path = self.root / name / "d.docx"
                self.assertEqual([item.source for item in extract_word_segments(path, target_lang="en")], [source])
                outputs.append(
                    write_bilingual_docx(
                        source_path=path,
                        output_dir=self.root / name / f"out{only}",
                        translations={source: "Next to the gate."},
                        target_lang="en",
                        output_translation_only=only,
                    )
                )
            self.assertEqual(_parts(outputs[0]), _parts(outputs[1]))
            texts = [paragraph.text for paragraph in Document(str(outputs[0])).paragraphs]
            self.assertEqual([text for text in texts if text], ["Next to the gate."] if only else [source, "Next to the gate."])

    def test_direction_characters_stay_outside_fields_textboxes_and_revisions(self) -> None:
        """控制字符写在外壳原来的首尾，不写进域的结果、文本框、修订里的字；半截的域不动。"""
        run = "<w:r><w:t>{}</w:t></w:r>".format
        mark = '<w:r><w:fldChar w:fldCharType="{}"/></w:r>'.format
        begin = mark("begin") + "<w:r><w:instrText>PAGE</w:instrText></w:r>" + mark("separate") + run("3")
        box = f'<w:r><w:pict><w:txbxContent><w:p>{run("框")}</w:p></w:txbxContent></w:pict></w:r>'
        cases = {
            "field": begin + mark("end"),
            "textbox": run("甲") + box,
            "revision": f'<w:ins w:id="1" w:author="a">{run("甲")}</w:ins>{run("乙")}',
        }
        for name, inner in cases.items():
            with self.subTest(name):
                shell = f'<w:p {nsdecls("w")}>{{}}</w:p>'.format
                wrapped = parse_xml(shell(f'<w:dir w:val="rtl">{inner}</w:dir>{run("后文")}'))
                self.assertTrue(unwrap_root(wrapped))
                expected = parse_xml(shell(run("\u202b") + inner + run("\u202c") + run("后文")))
                self.assertEqual(etree.tostring(wrapped), etree.tostring(expected))
        for inner in (begin, mark("end") + run("中") + begin):
            half = parse_xml(f'<w:p {nsdecls("w")}><w:dir w:val="rtl">{inner}</w:dir>{mark("end")}</w:p>')
            before = etree.tostring(half)
            unwrap_root(half)
            self.assertEqual(etree.tostring(half), before)

    def test_recognises_wrappers_in_any_part_of_an_older_output(self) -> None:
        self.assertFalse(has_wrapper_tags(self.plain))
        for part in ("word/document.xml", "word/footnotes.xml", "word/header1.xml"):
            with self.subTest(part):
                target = self.root / "one.docx"
                with zipfile.ZipFile(self.plain) as old, zipfile.ZipFile(target, "w") as new:
                    for name in old.namelist():
                        blob = old.read(name)
                        if name == part:
                            root = parse_xml(blob)
                            _wrap(next(root.iter(qn("w:r"))), "smartTag")
                            blob = etree.tostring(root)
                        new.writestr(name, blob)
                self.assertTrue(has_wrapper_tags(target))

    def test_document_without_wrappers_is_not_touched(self) -> None:
        doc = Document(str(self.plain))
        before = etree.tostring(doc.element)
        with patch("core.markup_wrappers.etree.strip_tags") as strip:
            self.assertIs(unwrap_wrapper_tags(doc), doc)
        strip.assert_not_called()
        self.assertEqual(etree.tostring(doc.element), before)


class WrapperTagTaskTests(ReviewEditHarness):
    def test_whole_task_and_review_rewrite_match_the_plain_document(self) -> None:
        """整条任务（含编号预处理、按标记送翻）跑一遍，再从「复核译文」改一条写回。"""
        outputs = []
        for name in ("plain", "wrapped"):
            folder = self.root / name
            folder.mkdir()
            path = folder / "a.docx"
            _plain_document(path)
            if name == "wrapped":
                _wrapped_copy(self.root / "plain" / "a.docx", path)
            task_id = self._run("word", path)["task_id"]
            file_key, row = self._row(self._page(task_id), DATED)
            self._edit(task_id, file_key, row["key"], value=DATED_EN)
            state = self._rewrite(task_id)
            self.assertTrue(state.get("ok"), state)
            ledger = store.load_ledger(task_id)
            assert ledger is not None
            output = Path(ledger["files"][0]["output_path"])
            self.assertIn(DATED_EN, [p.text for p in Document(str(output)).paragraphs])
            outputs.append(_parts(output))
            self._clear_memory()
        self.assertEqual(outputs[1], outputs[0])

    def test_continuing_an_older_output_translates_the_whole_sentence_again(self) -> None:
        """旧版本的成品译文缺字又看不出来：继续上次翻译时不拿它当底稿，整份重新翻。"""
        path = self.root / "a.docx"
        _plain_document(path)
        doc = Document(str(path))
        _wrap(next(p for p in doc.paragraphs if p.text == DATED).runs[1]._r, "smartTag")
        doc.save(str(path))
        with patch("core.markup_wrappers._ANNOTATIONS", ("{none}none",)):
            first = self._run("word", path)
        clear_all_parse_caches()
        self._clear_memory()
        CALLS.clear()
        body = {"surface": "word", "source_path": str(path), "target_lang": "fr", "source_lang": "zh"}
        body |= {"untranslated_only": True, "resume_output_dir": first["result"]["output_dir"]}
        task_id = self.client.post("/api/tasks", json=body).json()["task_id"]
        deadline = time.monotonic() + 60
        while not (status := self.client.get(f"/api/tasks/{task_id}").json()).get("terminal"):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertTrue(any("本次将完整翻译" in line["message"] for line in status["logs"]), status["logs"])
        self.assertTrue(any("2008年5月1日" in text for text in CALLS), CALLS)

    def test_task_from_an_older_version_is_refused_and_the_output_is_kept(self) -> None:
        """旧版读不到智能标记里的字，记录里是缺字的原文：写回要拒绝，不能把那一段退回原文。"""
        # 第二种：缺了字以后正好和别处的一段相同，光看「旧原文还读不读得到」查不出来。
        for name, plain, source in (("a", None, "本工程自起开工，混凝土厚度为。"), ("b", "施工日期安排", "施工日期安排")):
            with self.subTest(name):
                self._check_older_task(self.root / f"{name}.docx", plain, source)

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
        with patch("core.markup_wrappers._ANNOTATIONS", ("{none}none",)):
            task_id = self._run("word", path)["task_id"]
        clear_all_parse_caches()  # 换了版本，以前读文件的结果不再用
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        output = Path(ledger["files"][0]["output_path"])
        before = output.read_bytes()
        file_key, row = self._row(self._page(task_id), source)
        self._edit(task_id, file_key, row["key"], value=DATED_EN)
        state = self._rewrite(task_id)
        self.assertFalse(state.get("ok"), state)
        self.assertEqual(output.read_bytes(), before)
        self.assertIn("原文和翻译时的记录对不上", state["message"])
        self.assertEqual(self._page(task_id)["totals"]["pending"], 1)


if __name__ == "__main__":
    unittest.main()
