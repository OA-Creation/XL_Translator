"""停下后接着翻：剩下的段落和一次翻完的一样保留上标、链接、加粗，编号格式里的字也要译。"""

import re
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.review_edit.replay import Plan, activated
from core.task_runner import DoneMsg
from core.word_document import WordFileItem, write_bilingual_docx
from core.word_task_runner import WordTaskRunner
from settings import AppSettings
from tests import test_word_resume as word_helpers
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.output_mode_pins import pin_task_folder

NS = nsdecls("w")
FIRST = "第一段普通说明文字"
WORDS = {"循环不少于": "At least ", "次后验收": " cycles before acceptance", "请登录": "Log in to the ", "项目网站": "project site",
         "表格内强度": "Strength in the table ", FIRST: "First plain paragraph"}


class _Engine:
    engine_name = "mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):  # noqa: ARG002
        answers = {}
        for text in texts:
            answer = "Article %1" if text == "第%1条" else text
            for word, translation in WORDS.items():
                answer = answer.replace(word, translation)
            answers[text] = answer
        return answers


def _build(path: Path) -> None:
    doc = Document()
    numbering = doc.part.numbering_part.element
    numbering.insert(0, parse_xml(
        f'<w:abstractNum {NS} w:abstractNumId="90"><w:lvl w:ilvl="0"><w:start w:val="1"/>'
        '<w:numFmt w:val="decimal"/><w:lvlText w:val="第%1条"/></w:lvl></w:abstractNum>'
    ))
    numbering.append(parse_xml(f'<w:num {NS} w:numId="90"><w:abstractNumId w:val="90"/></w:num>'))
    doc.add_paragraph(FIRST)
    end = doc.element.body.find(qn("w:sectPr"))
    power = '10</w:t></w:r><w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>5</w:t></w:r>'
    for xml in (
        '<w:p {ns}><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="90"/></w:numPr></w:pPr>'
        "<w:r><w:t>循环不少于" + power + "<w:r><w:t>次后验收</w:t></w:r></w:p>",
        '<w:p {ns}><w:r><w:t>请登录</w:t></w:r><w:hyperlink w:anchor="a"><w:r><w:t>项目网站</w:t></w:r></w:hyperlink></w:p>',
        "<w:tbl {ns}><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid><w:tr><w:tc><w:p><w:r><w:t>表格内强度"
        + power + "</w:p></w:tc></w:tr></w:tbl>",
    ):
        end.addprevious(parse_xml(xml.replace("{ns}", NS)))
    doc.save(str(path))


def _english(path: Path) -> list[str]:
    """译文各段：上标写成 ^{5}，链接写成 [..]。"""
    lines = []
    for paragraph in Document(str(path)).element.body.iter(qn("w:p")):
        line = ""
        for run in paragraph.iter(qn("w:r")):
            text = "".join(node.text or "" for node in run.iter(qn("w:t")))
            if run.find(f"{qn('w:rPr')}/{qn('w:vertAlign')}") is not None:
                text = f"^{{{text}}}"
            line += f"[{text}]" if run.getparent().tag == qn("w:hyperlink") else text
        if line and not re.search(r"[\u4e00-\u9fff]", line):
            lines.append(line)
    return lines


EXPECTED = ["First plain paragraph", "At least 10^{5} cycles before acceptance", "Log in to the [project site]",
            "Strength in the table 10^{5}"]


class ResumeKeepsFormatsTests(IsolatedAppDataTestCase):
    def _resume(self, root: Path, source: Path, *, translation_only: bool) -> Path:
        settings = pin_task_folder(AppSettings(source_lang="zh", target_lang="en"))
        settings.word_output.output_translation_only = translation_only
        runner = WordTaskRunner(
            [WordFileItem(path=source, name=source.name, size_kb=1.0, relative_path=source.name)],
            settings, source_root=root, untranslated_only=True, resume_output_dir=str(root / "previous"),
        )
        with ExitStack() as stack:
            word_helpers.WordResumeTests._runner_patches(self, stack, root=root)
            stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}))
            stack.enter_context(patch("core.word_task_runner.build_engine", return_value=_Engine()))
            runner._run()
        done = next(message for message in runner._queue.queue if isinstance(message, DoneMsg))
        self.assertTrue(done.file_results[0]["success"], done.file_results)
        return Path(done.file_results[0]["output"])

    def test_rest_of_a_stopped_file_keeps_its_formats(self) -> None:
        for translation_only in (False, True):
            with self.subTest(translation_only=translation_only), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "report.docx"
                _build(source)
                write_bilingual_docx(  # 上次停下时只翻好了第一段
                    source_path=source, output_dir=root / "previous", target_lang="en", keep_numbering=True,
                    translations={FIRST: WORDS[FIRST]}, output_translation_only=translation_only,
                    # 只输出译文的那次停在问编号格式之前；双语的已经译好
                    numbering_templates=None if translation_only else {"第%1条": "Article %1"},
                )
                out = self._resume(root, source, translation_only=translation_only)
                self.assertEqual(_english(out), EXPECTED)
                labels = {
                    node.get(qn("w:val"))
                    for node in Document(str(out)).part.numbering_part.element.iter(qn("w:lvlText"))
                }
                self.assertIn("Article %1", labels)
                if translation_only:
                    self.assertNotIn("第%1条", labels)

    def test_updating_an_older_continued_task_does_not_ask_about_numbering(self) -> None:
        """以前续译的任务没问过编号格式：更新译文时不当成「记录里没有」而拒绝写回，编号格式照旧。"""
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "report.docx"
            _build(source)
            item = WordFileItem(path=source, name=source.name, size_kb=1.0, relative_path=source.name)
            runner = WordTaskRunner([item], AppSettings(source_lang="zh", target_lang="en"), untranslated_only=True)
            plan = Plan({"answers": {}, "calls": {}}, {})
            with activated(plan):
                found = runner._numbering_templates(plan.engine(), source, "en", "zh", item, may_be_unrecorded=True)
            self.assertEqual((found, plan.misses), ({}, []))
