"""短句下面单独一行数字或牌号：翻完再接着翻两次，写出的文件里那一句都有译文，而且只写一遍。"""

import json
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.task_runner import DoneMsg
from core.word_document import WordFileItem
from core.word_task_runner import WordTaskRunner
from settings import AppSettings
from tests import test_word_resume as word_helpers
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.output_mode_pins import pin_task_folder

WORDS = {"付款比例": "Payment ratio", "结尾段落": "Last paragraph", "二氧化碳": "CO2"}
LINES = "<w:p><w:r><w:t>付款比例</w:t></w:r></w:p><w:p><w:r><w:t>15%</w:t></w:r></w:p>"
CELL = f"<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid><w:tr><w:tc>{LINES}</w:tc></w:tr></w:tbl>"
CONTROL = f"<w:sdt><w:sdtContent>{LINES}</w:sdtContent></w:sdt>"
REVISED = LINES.replace("付款比例</w:t></w:r>", '付款</w:t></w:r><w:ins w:id="7" w:author="甲"><w:r><w:t>比例</w:t></w:r></w:ins>')
CASES = {"body": LINES, "cell": CELL, "control": CONTROL, "revised": REVISED}
CASES |= {f"{name} code": content.replace("15%", "HRB400") for name, content in CASES.items()}


class _Engine:
    engine_name = "mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):  # noqa: ARG002
        answers = {}
        for text in texts:
            answers[text] = "\n".join(WORDS.get(line, "Payment" if line == "付款" else line) for line in text.split("\n"))
        return answers

    def chat(self, system_prompt, user_payload):  # noqa: ARG002
        """只答夹杂多种语言的那种请求；别的复查当没问出结果。"""
        items = json.loads(user_payload)
        if not isinstance(items, list) or not all("text" in item for item in items):
            raise NotImplementedError
        answers = self.translate_batch([item["text"] for item in items], "en", "")
        return json.dumps([
            {"id": item["id"], "action": "translate", "translation": answers[item["text"]], "note": ""} for item in items
        ])


def _texts(path: Path) -> list[str]:
    paragraphs = Document(str(path)).element.body.iter(qn("w:p"))
    return [text for p in paragraphs if (text := "".join(node.text or "" for node in p.iter(qn("w:t"))))]


class ResumeNumberLineTests(IsolatedAppDataTestCase):
    def _run(self, root: Path, source: Path, previous: Path | None, *, only: bool, continuing: bool) -> Path:
        settings = pin_task_folder(AppSettings(source_lang="zh", target_lang="en"))
        settings.word_output.output_translation_only = only
        runner = WordTaskRunner(
            [WordFileItem(path=source, name=source.name, size_kb=1.0, relative_path=source.name)],
            settings, source_root=root, untranslated_only=continuing,
            resume_output_dir=str(previous or ""), revision_mode="translate",
        )
        with ExitStack() as stack:
            word_helpers.WordResumeTests._runner_patches(self, stack, root=root)
            stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}))
            stack.enter_context(patch("core.word_task_runner.build_engine", return_value=_Engine()))
            runner._run()
        done = next(message for message in runner._queue.queue if isinstance(message, DoneMsg))
        self.assertTrue(done.file_results[0]["success"], done.file_results)
        return Path(done.file_results[0]["output"])

    def test_the_line_above_a_number_is_translated_every_time(self) -> None:
        for name, content in CASES.items():
            for only in (False, True):
                with self.subTest(name, only=only), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    source = root / "report.docx"
                    doc = Document()
                    end = doc.element.body.find(qn("w:sectPr"))
                    body = f'{content}<w:p><w:r><w:t>结尾段落</w:t></w:r></w:p>'
                    for node in list(parse_xml(f'<w:body {nsdecls("w")}>{body}</w:body>')):
                        end.addprevious(node)
                    doc.save(str(source))
                    first = self._run(root, source, None, only=only, continuing=False)
                    written = _texts(first)
                    self.assertEqual(sum("ratio" in text for text in written), 1, written)
                    second = self._run(root, source, first.parent, only=only, continuing=True)
                    self.assertEqual(_texts(second), written)
                    third = self._run(root, source, second.parent, only=only, continuing=True)
                    self.assertEqual(_texts(third), written)
                    # 没有上次的结果、只补未译
                    self.assertEqual(_texts(self._run(root, source, None, only=only, continuing=True)), written)

    def test_a_translation_that_is_a_code_is_not_written_again(self) -> None:
        """「二氧化碳」译成「CO2」，格子里另有修订、内容控件里也一样：接着翻不越写越多。"""
        plain = "<w:p><w:r><w:t>二氧化碳</w:t></w:r></w:p>"
        added = '<w:p><w:ins w:id="9" w:author="甲"><w:r><w:t>CO2</w:t></w:r></w:ins></w:p>'
        cell = f"<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid><w:tr><w:tc>{plain}{added}</w:tc></w:tr></w:tbl>"
        for name, content in {"body": plain, "control": CONTROL.replace(LINES, plain), "cell": cell}.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "report.docx"
                doc = Document()
                end = doc.element.body.find(qn("w:sectPr"))
                for node in list(parse_xml(f'<w:body {nsdecls("w")}>{content}<w:p/></w:body>')):
                    end.addprevious(node)
                doc.save(str(source))
                output = self._run(root, source, None, only=False, continuing=False)
                written = _texts(output)
                self.assertIn("CO2", written)
                for _again in range(2):
                    output = self._run(root, source, output.parent, only=False, continuing=True)
                    self.assertEqual(_texts(output), written)
