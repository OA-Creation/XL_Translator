"""正文里夹着索引项（XE）或页码引用（PAGEREF）的句子照常翻译，域留在原位；自动目录的行照旧不翻。"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.word_document import extract_word_segments, write_bilingual_docx
from tests import test_word_resume_number_line as runner_helpers
from tests.test_word_cell_fields import _field, _run

INDEX = _field('XE "Page date 混凝土"')
PAGE = _field(r"PAGEREF _Ref100 \h", "12")
SENTENCES = {
    "混凝土养护不少于七天。": ("Cure the concrete for at least seven days.", _run("混凝土") + INDEX + _run("养护不少于七天。")),
    "养护方法详见第12页的说明。": ("See the notes on page 12 for curing.", _run("养护方法详见第") + PAGE + _run("页的说明。")),
    "钢筋": ("Rebar", INDEX + _run("钢筋")),
    "验收标准见附录，第12": ("Acceptance criteria: annex, page 12", _run("验收标准见附录，第") + PAGE),
}
PLAIN = ("施工前完成技术交底。", "Hold the technical briefing first.")
TRANSLATIONS = {source: target for source, (target, _xml) in SENTENCES.items()} | {PLAIN[0]: PLAIN[1]}
_NAMES = ('XE "Page date 混凝土"', r"PAGEREF _Ref100 \h")
CODES = [*_NAMES, *_NAMES]


def _document(path: Path, *paragraphs: str) -> Path:
    doc = Document()
    for content in paragraphs:
        doc.element.body.insert(len(doc.element.body) - 1, parse_xml(f"<w:p {nsdecls('w')}>{content}</w:p>"))
    doc.save(str(path))
    return path


def _source(path: Path) -> Path:
    return _document(path, *(xml for _target, xml in SENTENCES.values()), _run(PLAIN[0]))


def _codes(doc) -> list[str]:
    return [node.text.strip() for node in doc.element.body.iter(qn("w:instrText"))]


def _lines(path: Path) -> list[str]:
    return [paragraph.text for paragraph in Document(str(path)).paragraphs if paragraph.text]


def _write(source: Path, folder: Path, translations: dict[str, str], only: bool) -> Path:
    return write_bilingual_docx(source_path=source, output_dir=folder, translations=translations, target_lang="en",
                                source_lang="zh", output_translation_only=only)


def _expected(only: bool) -> list[str]:
    return [line for source, target in TRANSLATIONS.items() for line in ((target,) if only else (source, target))]


def test_the_sentences_are_sent(tmp_path):
    found = extract_word_segments(_source(tmp_path / "a.docx"), target_lang="en", source_lang="zh")
    assert [segment.source for segment in found] == list(TRANSLATIONS)


@pytest.mark.parametrize("only", [False, True])
def test_the_translation_is_written_once_and_the_fields_stay(tmp_path, only):
    output = _write(_source(tmp_path / "a.docx"), tmp_path / "out", TRANSLATIONS, only)
    assert _lines(output) == _expected(only)
    doc = Document(str(output))
    assert _codes(doc) == CODES
    if only:  # 页码夹在译文中间，索引项还在自己那一段
        page = doc.paragraphs[1]._p
        shown = [child for child in page if child.tag == qn("w:r")]
        assert "".join(node.text or "" for node in shown[0].iter(qn("w:t"))) == "See the notes on page "
        assert "".join(node.text or "" for node in shown[-1].iter(qn("w:t"))) == " for curing."


def test_lines_of_a_contents_list_stay_as_they_are(tmp_path):
    tab = "<w:r><w:tab/></w:r>"
    opening = (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> TOC \\o "1-3" \\h </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
    )
    source = _document(
        tmp_path / "a.docx",
        opening + _run("第一章 工程概况") + tab + PAGE,
        _run("第二章 施工准备工作") + tab + PAGE,
        f'<w:hyperlink w:anchor="_Toc3">{_run("第三章 质量保证措施")}{tab}{PAGE}</w:hyperlink>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>',
        _run("第四章 安全文明施工 ") + PAGE,
        _run("第五章 竣工验收资料") + tab + PAGE.replace("PAGEREF", 'PAGE</w:instrText></w:r><w:r><w:instrText>REF'),
        _run("本页共") + _field("PAGE", "3") + _run("页，请逐页核对签字"),
    )
    assert extract_word_segments(source, target_lang="en", source_lang="zh") == []


ADDED = f'<w:ins w:id="5" w:author="甲">{_run("养护")}</w:ins>'


class ContinueTests(runner_helpers.IsolatedAppDataTestCase):
    _run = runner_helpers.ResumeNumberLineTests._run

    def test_an_older_result_is_completed_and_nothing_is_written_twice(self) -> None:
        for only in (False, True):
            with self.subTest(only=only), tempfile.TemporaryDirectory() as temporary, \
                    patch.dict(runner_helpers.WORDS, TRANSLATIONS):
                root = Path(temporary)
                source = _source(root / "report.docx")
                with patch("core.word_document._GENERATED_BLOCK_FIELD_RE", re.compile(r"\b(?:XE|PAGEREF)\b")), \
                        patch("core.word_document._INDEX_ENTRY_RE", re.compile("(?!)")):  # 旧版本整段跳过
                    output = self._run(root, source, None, only=only, continuing=False)
                self.assertEqual(_lines(output), [*SENTENCES, *([PLAIN[1]] if only else PLAIN)])
                for _again in range(3):
                    output = self._run(root, source, output.parent, only=only, continuing=True)
                    self.assertEqual(_lines(output), _expected(only))
                    self.assertEqual(_codes(Document(str(output))), CODES)

    def test_tracked_changes_around_an_index_entry(self) -> None:
        content = _run("混凝土") + INDEX + ADDED + _run("不少于七天。")
        with tempfile.TemporaryDirectory() as temporary, \
                patch.dict(runner_helpers.WORDS, TRANSLATIONS | {"混凝土不少于七天。": "At least seven days."}):
            root = Path(temporary)
            source = _document(root / "report.docx", content, _run(PLAIN[0]))
            output = self._run(root, source, None, only=False, continuing=False)
            written = runner_helpers._texts(output)
            self.assertEqual(sum("seven days" in text for text in written), 1, written)
            self.assertEqual(_codes(Document(str(output))), CODES[:1])
            again = self._run(root, source, output.parent, only=False, continuing=True)
            self.assertEqual(runner_helpers._texts(again), written)
