"""用域写的超链接（HYPERLINK）上显示的字照常翻译，链接不变（core/markup_links.py）。"""

from __future__ import annotations

import time
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import qn
from lxml import etree

from core.word_inline_marks import strip_marks
from core.markup_wrappers import output_may_miss_text, save_document, unwrap_wrapper_tags
from core.parse_cache import clear_all_parse_caches
from core.review_edit import store
from core.word_document import extract_word_segments, normalize_docx_automatic_numbering, write_bilingual_docx
from tests.test_review_edit import CALLS, ReviewEditHarness
from tests.test_word_embedded_text import build_document
from tests.test_word_inline_controls import RUBY, W, _control, _run, _text

URL = "https://example.com/a"
CODE = f'HYPERLINK "{URL}" \\o "提示"'
WHOLE = "整段都是链接的说明文字"
MIXED = "详细要求请访问公司网站说明"
IN_CONTROL = "控件里的链接"


def _mark(kind: str) -> str:
    return f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>'


def _field(shown: str, code: str = CODE, *, cut: int = 0) -> str:
    """``cut``：域代码从第几个字起拆到下一个 run（Word 改过的文档常这样）。"""
    pieces = [code[:cut], code[cut:]] if cut else [code]
    codes = "".join(f'<w:r><w:instrText xml:space="preserve">{piece}</w:instrText></w:r>' for piece in pieces)
    return _mark("begin") + codes + _mark("separate") + shown + _mark("end")


def _simple(shown: str) -> str:
    return f'<w:fldSimple w:instr="HYPERLINK &quot;{URL}&quot;">{shown}</w:fldSimple>'


def _save(path: Path, *paragraphs: str) -> Path:
    doc = Document()
    for index, inner in enumerate(paragraphs):
        doc.element.body.insert(index, parse_xml(f"<w:p {W}>{inner}</w:p>"))
    doc.save(str(path))
    return path


def _links(doc) -> list[tuple[str, str]]:
    return [
        (_text(link), doc.part.rels[link.get(qn("r:id"))].target_ref if link.get(qn("r:id")) else link.get(qn("w:anchor")))
        for link in doc.element.body.iter(qn("w:hyperlink"))
    ]


class LinkFieldTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "a.docx"

    def _sources(self) -> list[str]:
        return [segment.source for segment in extract_word_segments(self.source, target_lang="en")]

    def test_a_link_that_ends_at_the_start_of_the_next_paragraph(self) -> None:
        """在链接末尾按回车，结束标记会落到下一段开头：两段都照常翻译，链接还在。"""
        field = _field(_run(WHOLE))
        end = _mark("end")
        _save(self.source, _run("请看：") + field.removesuffix(end), end + _run(MIXED))
        self.assertEqual(self._sources(), ["请看：" + WHOLE, MIXED])
        self.assertEqual(_links(unwrap_wrapper_tags(Document(str(self.source)))), [(WHOLE, URL)])

        # 没结束的是目录：不动
        toc = _mark("begin") + '<w:r><w:instrText>TOC \\o "1-3"</w:instrText></w:r>' + _mark("separate")
        _save(self.source, toc + field, end + _run(MIXED))
        body = unwrap_wrapper_tags(Document(str(self.source))).element.body
        self.assertIsNotNone(body[1].find(qn("w:r") + "/" + qn("w:fldChar")))


    def _write(self, translations: dict[str, str], *, only: bool, marked=None):
        self.output = write_bilingual_docx(
            source_path=self.source, output_dir=self.root / f"out{only}", translations=translations,
            target_lang="en", output_translation_only=only, marked_translations=marked,
        )
        return Document(str(self.output))

    def test_link_text_is_translated_and_the_link_still_works(self) -> None:
        _save(
            self.source,
            _field(_run("整段都是链接") + _run("的说明文字"), cut=5),
            _run("详细要求请访问") + _field(_run("公司网站说明")),
            _simple(_run("另一种写法的链接")),
            _control(_field(_run(IN_CONTROL))),
        )
        sources = [WHOLE, MIXED, "另一种写法的链接", IN_CONTROL]
        self.assertEqual(self._sources(), sources)
        translations = {text: f"English {index}" for index, text in enumerate(sources)}
        doc = self._write(translations, only=False)
        self.assertEqual(_links(doc)[:1], [(WHOLE, URL)])
        self.assertEqual([link for link in _links(doc) if link[0] in ("公司网站说明", "另一种写法的链接", IN_CONTROL)],
                         [("公司网站说明", URL), ("另一种写法的链接", URL), (IN_CONTROL, URL)])
        self.assertEqual(next(doc.element.body.iter(qn("w:hyperlink"))).get(qn("w:tooltip")), "提示")
        self.assertEqual(_text(next(doc.element.body.iter(qn("w:sdt")))), IN_CONTROL)
        for text in translations.values():
            self.assertIn(text, [_text(p) for p in doc.element.body.iter(qn("w:p"))])
        doc = self._write(translations, only=True)
        self.assertEqual([_text(p) for p in doc.element.body.iter(qn("w:p"))][:4], list(translations.values()))
        # 模型没带标记、又找不到对应的字：整句写在链接里，链接还能点
        self.assertEqual(_links(doc), [(text, URL) for text in translations.values()])

    def test_links_survive_a_translation_without_marks(self) -> None:
        """页眉、脚注等处的译文不带标记：网址原地留着，几个链接找不到位置时照旧留着原来的字；书签不丢。"""
        mail, seq = _field(_run("a@b.com"), 'HYPERLINK "mailto:a@b.com"'), _field(_run("1"), "SEQ 图")
        bookmark = '<w:bookmarkStart w:id="7" w:name="_Ref7"/>'
        for inner, source, translated, expected, links in (
            (_run("邮箱：") + mail + _run("，欢迎来信。"), "邮箱：a@b.com，欢迎来信。", "Mail: a@b.com, write to us.",
             "Mail: a@b.com, write to us.", [("a@b.com", "mailto:a@b.com")]),
            (_run("请看") + _field(_run("网站甲")) + _run("以及") + _field(_run("网站乙")), "请看网站甲以及网站乙", "See A and B",
             "See A and B网站甲网站乙", [("网站甲", URL), ("网站乙", URL)]),
            (_field(_run("网站甲")) + _field(_run("网站乙")), "网站甲网站乙", "A B", "A B网站甲网站乙", [("网站甲", URL), ("网站乙", URL)]),
            (_run("示意图例") + seq + _run("来自") + _field(_run("公司网站")), "示意图例1来自公司网站", "Figure 1 from the site",
             "Figure 1 from the site1公司网站", [("公司网站", URL)]),
            (_run("参见") + _field(bookmark + _run("第三章的说明") + '<w:bookmarkEnd w:id="7"/>'), "参见第三章的说明", "See chapter 3",
             "See chapter 3", [("See chapter 3", URL)]),
        ):
            with self.subTest(source):
                _save(self.source, inner)
                doc = self._write({source: translated}, only=True)
                paragraph = doc.element.body[0]
                self.assertEqual((_text(paragraph), _links(doc)), (expected, links))
                self.assertEqual("_Ref7" in paragraph.xml, "_Ref7" in inner)
                self.assertNotIn("translatorField", paragraph.xml)

    def test_links_survive_the_working_copy(self) -> None:
        _save(self.source, '<w:pPr><w:pStyle w:val="ListNumber"/></w:pPr>' + _field(_run(WHOLE)))
        self.source = Path(normalize_docx_automatic_numbering(self.source, output_path=self.root / "numbered.docx").path)
        source = self._sources()[0]
        self.assertRegex(source, rf"^1\W+{WHOLE}$")
        self.assertEqual(_links(self._write({source: "1. English"}, only=True)), [("1. English", URL)])

    def test_ordinary_links_are_written_as_before(self) -> None:
        _save(self.source, f'<w:hyperlink w:anchor="z">{_run(WHOLE)}</w:hyperlink>')
        self.assertEqual(_links(self._write({WHOLE: "English"}, only=True)), [])

    def test_translated_link_text_is_clickable(self) -> None:
        """只输出译文时，句子中间的链接按标记放回译文里对应的字上。"""
        _save(self.source, _run("详细要求请访问") + _field(_run("公司网站说明")) + _run("，谢谢。"))
        segment = extract_word_segments(self.source, target_lang="en")[0]
        marked = segment.marked_source
        for old, new in (("详细要求请访问", "See "), ("公司网站说明", "the site"), ("，谢谢。", ", thanks.")):
            marked = marked.replace(old, new)
        doc = self._write(
            {segment.source: "See the site, thanks."}, only=True, marked={segment.source: (segment.marked_source, marked)}
        )
        self.assertEqual(_links(doc), [("the site", URL)])
        self.assertEqual(_text(doc.element.body[0]), "See the site, thanks.")

    def test_addresses(self) -> None:
        for code, expected in (
            (f"HYPERLINK {URL}", URL),
            ('hyperlink "https://example.com/a b%20c%" \\h', "https://example.com/a%20b%20c%25"),
            (r'HYPERLINK "C:\\资料\\说 明.doc"', r"file:///C:\资料\说%20明.doc"),
            ('HYPERLINK \\l "第一节"', "第一节"),
            ("HYPERLINK \\l _Ref12", "_Ref12"),
        ):
            with self.subTest(code):
                doc = unwrap_wrapper_tags(Document(str(_save(self.source, _field(_run("文字"), code)))))
                self.assertEqual(_links(doc), [("文字", expected)])
                save_document(doc, self.root / "saved.docx")
                self.assertEqual(_links(Document(str(self.root / "saved.docx"))), [("文字", expected)])

    def test_everything_else_is_left_alone(self) -> None:
        page = _field(_run("3"), "PAGEREF _Toc1 \\h")
        inserted = f'<w:ins w:id="1" w:author="a">{_field(_run("修订里的链接"))}</w:ins>'
        toc = _mark("begin") + '<w:r><w:instrText>TOC \\o "1-3" \\h</w:instrText></w:r>' + _mark("separate")
        for name, paragraphs in {
            "目录条目": [_field(_run("第一章总则") + page, 'HYPERLINK \\l "_Toc1"')],
            "目录条目不带引号": [_field(_run("第一章总则"), "HYPERLINK \\l _Toc1")],
            "目录域里的条目": [toc + _run("第一章总则"), _field(_run("第二章范围"), 'HYPERLINK \\l "bm2"'), _mark("end")],
            "显示的字里套着域": [_field(_run("见第") + page + _run("页的说明"))],
            "域代码里套着域": [_field(_run("外面")).replace("提示", f'</w:instrText></w:r>{page}<w:r><w:instrText>')],
            "套在别的域里": [_field(_field(_run("里面")), "IF 1 = 1")],
            "没有地址": [_field(_run("字"), "HYPERLINK")],
            "目录和条目在同一段": [toc + _simple(_run("第二章范围")) + _mark("end")],
            "两个地址": [_field(_run("字"), "HYPERLINK C:/a b.doc")],
            "别的域": [_field(_run("字"), 'REF "a"')],
            "没有结尾": [_field(_run("字")).removesuffix(_mark("end")), _field(_run("后面的链接"))],
            "几个标记在一个 run": [_field(_run("字")).replace("</w:r><w:r>", "", 1)],
            "图片": [_field("<w:r><w:pict/></w:r>" + _run("图"))],
            "注音": [_field(RUBY)],
            "修订": [inserted],
        }.items():
            with self.subTest(name):
                doc = Document(str(_save(self.source, *paragraphs)))
                before = etree.tostring(doc.element)
                self.assertEqual(etree.tostring(unwrap_wrapper_tags(doc).element), before)
                self.assertFalse(output_may_miss_text(self.source))

    def test_link_after_another_field(self) -> None:
        _save(self.source, _run("图") + _field(_run("1"), "SEQ 图") + _field(_run("来源说明网站")))
        doc = unwrap_wrapper_tags(Document(str(self.source)))
        self.assertEqual(_links(doc), [("来源说明网站", URL)])
        self.assertIn("SEQ 图", doc.element.body[0].xml)

    def test_footnote(self) -> None:
        build_document(self.source, cy=3 * 914400)
        with zipfile.ZipFile(self.source) as package:
            items = {name: package.read(name) for name in package.namelist()}
        old = '<w:r><w:t xml:space="preserve"> 脚注正文</w:t></w:r>'.encode()
        self.assertIn(old, items["word/footnotes.xml"])
        items["word/footnotes.xml"] = items["word/footnotes.xml"].replace(old, _field(_run(WHOLE)).encode())
        with zipfile.ZipFile(self.source, "w") as package:
            for name, blob in items.items():
                package.writestr(name, blob)
        doc = self._write({text: "English note" if text == WHOLE else "x" for text in self._sources()}, only=False)
        notes = next(part for part in doc.part.package.iter_parts() if str(part.partname) == "/word/footnotes.xml")
        self.assertIn("English note", _text(parse_xml(notes.blob)))
        self.assertEqual([rel.target_ref for rel in notes.rels.values()], [URL])

    def test_only_older_outputs_that_hide_missing_text(self) -> None:
        for paragraph, expected in (
            (_run("请访问") + _field(_run("公司网站")), True),
            (_run("请访问") + _simple(_run("公司网站")), True),
            (_field(_run(WHOLE)), False),  # 整段没翻，补译会补上
            (_run("网址：") + _field(_run("https://example.com/a")), False),
            (_run("网址：") + _simple(_run("https://example.com/a")), True),
            (_run("邮箱：") + _field(_run("a@example.com")), False),
        ):
            with self.subTest(paragraph):
                self.assertEqual(output_may_miss_text(_save(self.source, paragraph)), expected)
        doc = Document()
        doc.add_table(rows=1, cols=1).cell(0, 0)._tc.append(parse_xml(f"<w:p {W}>{_field(_run(WHOLE))}</w:p>"))
        doc.save(str(self.source))
        self.assertTrue(output_may_miss_text(self.source))


class OlderTaskTests(ReviewEditHarness):
    def _older(self, name: str, *paragraphs: str) -> tuple[Path, dict]:
        (self.root / name).mkdir()
        path = _save(self.root / name / "a.docx", *paragraphs)
        with patch("core.markup_wrappers.convert_link_fields", lambda *_args: []):
            first = self._run("word", path)
        clear_all_parse_caches()
        CALLS.clear()
        return path, first

    def _continue(self, path: Path, first: dict) -> tuple[str, dict]:
        body = {"surface": "word", "source_path": str(path), "target_lang": "fr", "source_lang": "zh"}
        body |= {"untranslated_only": True, "resume_output_dir": first["result"]["output_dir"]}
        task_id = self.client.post("/api/tasks", json=body).json()["task_id"]
        deadline = time.monotonic() + 60
        while not (status := self.client.get(f"/api/tasks/{task_id}").json()).get("terminal"):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        return "".join(line["message"] for line in status["logs"]), status

    def test_continuing_an_older_output(self) -> None:
        """整段是链接的，在上次的成品上只补这一段；链接夹在句子里的，整份重新翻。"""
        path, first = self._older("whole", _run("普通的一段文字。"), _field(_run(WHOLE)))
        logs, status = self._continue(path, first)
        self.assertIn("在上次翻译结果的基础上补译", logs)
        self.assertIn(WHOLE, "".join(CALLS))
        output = Path(store.load_ledger(status["task_id"])["files"][0]["output_path"])
        texts = [_text(p) for p in Document(str(output)).element.body.iter(qn("w:p"))]
        self.assertEqual(len([text for text in texts if text]), 4, texts)

        path, first = self._older("mixed", _run("详细要求请访问") + _simple(_run("公司网站说明")))
        logs, _status = self._continue(path, first)
        self.assertIn("本次将完整翻译", logs)
        self.assertIn(MIXED, strip_marks("".join(CALLS)))  # 链接字带着标记送翻，和从头翻时一样

    def test_updating_an_older_task(self) -> None:
        """「更新译文」：句子里的链接字以前就送翻了，照常更新；整段是链接的以前没翻，记录对不上，拒绝且成品不动。"""
        for name, inner, updated in (
            ("mixed", _run("详细要求请访问") + _field(_run("公司网站说明")), True), ("whole", _field(_run(WHOLE)), False),
        ):
            _path, first = self._older(name, _run("普通的一段文字。"), inner)
            output = Path(store.load_ledger(first["task_id"])["files"][0]["output_path"])
            before = output.read_bytes()
            file_key, row = self._row(self._page(first["task_id"]), "普通的一段文字。")
            self._edit(first["task_id"], file_key, row["key"], value="Edited text.")
            state = self._rewrite(first["task_id"])
            self.assertEqual(bool(state.get("ok")), updated, state)
            self.assertEqual(output.read_bytes() != before, updated)
            if not updated:
                self.assertIn("对不上", state["message"])


if __name__ == "__main__":
    unittest.main()
