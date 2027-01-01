"""旧版本写的双语成品没翻移动修订：「修订一起翻译」接着翻时不能拿它当底稿，不然移动的字漏翻、旁边的译文写两遍。"""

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
from core.word_revisions import paragraph_versions
from core.word_task_runner import WordTaskRunner
from settings import AppSettings
from tests import test_word_resume as word_helpers
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.output_mode_pins import pin_task_folder

WORDS = {"表格甲方内容": "First cell text", "格内挪来的字": "Text moved here", "第一句话留下。": "First one stays. ",
         "第二句话挪走。": "Second one moves. ", "另一段开头。": "Another paragraph starts. ",
         "开头普通段落": "Opening paragraph", "M20螺栓": "M20 bolt", "C30混凝土": "C30混凝土",
         "待定": "To be decided"}


def _run(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def _moved(tag: str, number: int, text: str) -> str:
    return f'<w:{tag} w:id="{number}" w:author="甲">{_run(text)}</w:{tag}>'


def _cell(*paragraphs: str) -> str:
    content = "".join(f"<w:p>{item}</w:p>" for item in paragraphs)
    return f"<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid><w:tr><w:tc>{content}</w:tc></w:tr></w:tbl><w:p/>"


CELL = (_run("表格甲方内容"), _moved("moveTo", 71, "格内挪来的字"))
FROM = _run("第一句话留下。") + _moved("moveFrom", 72, "第二句话挪走。")
TO = _run("另一段开头。") + _moved("moveTo", 73, "第二句话挪走。")
# 名字 → (原文, 旧版本的双语成品)
CASES = {
    "cell": (_cell(*CELL), _cell(*CELL, _run("First cell text"))),
    "sentence": (f"<w:p>{FROM}</w:p><w:p>{TO}</w:p>",
                 f"<w:p>{FROM}</w:p><w:p>{_run('First one stays.')}</w:p>"
                 f"<w:p>{TO}</w:p><w:p>{_run('Another paragraph starts.')}</w:p>"),
}
EXPECTED = {
    "cell": ["表格甲方内容", "First cell text", "格内挪来的字", "Text moved here"],
    "sentence": ["第一句话留下。", "First one stays.", "另一段开头。第二句话挪走。",
                 "Another paragraph starts. Second one moves."],
}


# 夹着字母的短标签走另一条路翻（core/mixed_language.py），没翻成时记在别处
LABELS = {
    "moved label": f"<w:p>{_run('开头普通段落')}</w:p><w:p>{_moved('moveTo', 74, 'M20螺栓')}</w:p>",
    "added label": f"<w:p>{_run('开头普通段落')}</w:p><w:p>{_moved('ins', 75, 'M20螺栓')}</w:p>",
    "added label in a cell": _cell(_run("开头普通段落"), _moved("ins", 76, "M20螺栓")),
}


class _Engine:
    engine_name = "mock"

    def __init__(self, failing: str = "") -> None:
        self.failing = failing

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):  # noqa: ARG002
        if self.failing and any(self.failing in text for text in texts):
            raise RuntimeError("mock request failed")
        answers = {}
        for text in texts:
            answers[text] = text
            for word, translation in WORDS.items():
                answers[text] = answers[text].replace(word, translation).strip()
        return answers

    def chat(self, system_prompt, user_payload):  # noqa: ARG002
        """只答夹杂多种语言的那种请求；别的复查当没问出结果。"""
        items = json.loads(user_payload)
        if not isinstance(items, list) or not all(item.get("text") in WORDS for item in items):
            raise NotImplementedError
        if self.failing and any(self.failing in item["text"] for item in items):
            raise RuntimeError("mock request failed")
        return json.dumps([
            {"id": item["id"], "action": "translate", "translation": WORDS[item["text"]], "note": ""}
            for item in items
        ])


def _write(path: Path, content: str) -> None:
    doc = Document()
    end = doc.element.body.find(qn("w:sectPr"))
    for node in list(parse_xml(f'<w:body {nsdecls("w")}>{content}</w:body>')):
        end.addprevious(node)
    path.parent.mkdir(exist_ok=True)
    doc.save(str(path))


def _accepted(path: Path) -> list[str]:
    """接受全部修订后，各段是什么字。"""
    texts = [paragraph_versions(item)[1] for item in Document(str(path)).element.body.iter(qn("w:p"))]
    return [text for text in texts if text]


class ResumeTrackedMovesTests(IsolatedAppDataTestCase):
    def _continue(self, root: Path, source: Path, previous: Path | None, *, failing: str = "", only: bool = False) -> tuple[Path, str]:
        settings = pin_task_folder(AppSettings(source_lang="zh", target_lang="en"))
        settings.word_output.output_translation_only = only
        runner = WordTaskRunner(
            [WordFileItem(path=source, name=source.name, size_kb=1.0, relative_path=source.name)],
            settings, source_root=root, untranslated_only=previous is not None,
            resume_output_dir=str(previous or ""), revision_mode="translate",
        )
        with ExitStack() as stack:
            word_helpers.WordResumeTests._runner_patches(self, stack, root=root)
            stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}))
            stack.enter_context(patch("core.word_task_runner.build_engine", return_value=_Engine(failing)))
            runner._run()
        messages = list(runner._queue.queue)
        done = next(message for message in messages if isinstance(message, DoneMsg))
        self.assertTrue(done.file_results[0]["success"], done.file_results)
        self.reported = {
            item.get("source_text") or item.get("source") or item.get("snippet")
            for item in done.issues if item.get("severity") == "needs_review"
        }
        return Path(done.file_results[0]["output"]), "\n".join(map(str, messages))

    def test_a_moved_text_whose_request_failed_is_filled_in_once(self) -> None:
        for name, failing in (("cell", "格内"), ("sentence", "第二句")):
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "report.docx"
                _write(source, CASES[name][0])
                out, _log = self._continue(root, source, None, failing=failing)
                first = _accepted(out)
                self.assertEqual(len(first), len(set(first)), first)  # 没翻成的原文不当译文再写一遍
                left_out = EXPECTED[name][2]
                self.assertIn(left_out, self.reported)  # 报告里列着待复核，不会悄悄漏掉
                out, _log = self._continue(root, source, out.parent)
                self.assertEqual(_accepted(out), EXPECTED[name])

    def test_a_label_with_letters_whose_request_failed_is_filled_in_once(self) -> None:
        for name, content in LABELS.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "report.docx"
                _write(source, content)
                out, _log = self._continue(root, source, None, failing="M20")
                self.assertEqual(_accepted(out), ["开头普通段落", "Opening paragraph", "M20螺栓"])
                self.assertIn("M20螺栓", self.reported)
                for _again in range(2):
                    out, _log = self._continue(root, source, out.parent)
                    self.assertEqual(
                        _accepted(out), ["开头普通段落", "Opening paragraph", "M20螺栓", "M20 bolt"]
                    )
                    self.assertNotIn("M20螺栓", self.reported)

    def test_older_output_without_the_moved_text_is_not_reused(self) -> None:
        for name, (content, older) in CASES.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "report.docx"
                _write(source, content)
                _write(root / "previous" / "report_英文_双语.docx", older)
                out, log = self._continue(root, source, root / "previous")
                self.assertIn("本次将完整翻译", log)
                self.assertEqual(_accepted(out), EXPECTED[name])
                # 新版本写的成品认得出来：再接着翻就用它当底稿，不多写一份
                again, log = self._continue(root, source, out.parent)
                self.assertNotIn("本次将完整翻译", log)
                self.assertEqual(_accepted(again), EXPECTED[name])

    def test_text_that_stays_the_same_is_never_written_again(self) -> None:
        """编号、日期，还有模型原样还回来的标签：译文就是原文，不在下面再写一份，接着翻也不越写越多。"""
        for tag in ("moveTo", "ins"):
            for text in ("M20", "2026-01-01", "C30混凝土"):
                for cell in (False, True):
                    with self.subTest(text, tag=tag, cell=cell), tempfile.TemporaryDirectory() as temporary:
                        root = Path(temporary)
                        source = root / "report.docx"
                        parts = (_run("开头普通段落"), _moved(tag, 77, text))
                        _write(source, _cell(*parts) if cell else "".join(f"<w:p>{item}</w:p>" for item in parts))
                        out, _log = self._continue(root, source, None)
                        expected = ["开头普通段落", "Opening paragraph", text]
                        self.assertEqual(_accepted(out), expected)
                        for _again in range(2):
                            out, _log = self._continue(root, source, out.parent)
                            self.assertEqual(_accepted(out), expected)

    def test_words_replaced_by_a_date_are_written_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "report.docx"
            change = (
                '<w:del w:id="78" w:author="甲"><w:r><w:delText>待定</w:delText></w:r></w:del>'
                + _moved("ins", 79, "2026-01-01")
            )
            _write(source, f"<w:p>{_run('开头普通段落')}</w:p><w:p>{change}</w:p>")
            out, _log = self._continue(root, source, None)
            expected = ["开头普通段落", "Opening paragraph", "2026-01-01", "2026-01-01"]
            self.assertEqual(_accepted(out), expected)
            for _again in range(2):
                out, _log = self._continue(root, source, out.parent)
                self.assertEqual(_accepted(out), expected)

    def test_continuing_as_translation_only_does_not_double_the_change(self) -> None:
        """上次是双语，这次改成只输出译文；段落里带域的，只输出译文时也写在下面。"""
        field = '<w:fldSimple w:instr=" SEQ 表 "><w:r><w:t>1</w:t></w:r></w:fldSimple>'
        moved = _moved("moveFrom", 80, "第二句话挪走。")
        for name, content, first_only in (
            ("bilingual first", f"<w:p>{moved}</w:p><w:p>{_moved('moveTo', 81, '第二句话挪走。')}</w:p>", False),
            ("with a field", f"<w:p>{field}{moved}</w:p>", True),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "report.docx"
                _write(source, content)
                out, _log = self._continue(root, source, None, only=first_only)
                for _again in range(2):
                    out, _log = self._continue(root, source, out.parent, only=True)
                    texts = [paragraph_versions(item) for item in Document(str(out)).element.body.iter(qn("w:p"))]
                    before = [old for old, _new in texts if "Second one moves." in old]
                    self.assertEqual(len(before), 1, texts)

    def test_continuing_a_translation_only_output_keeps_the_change_translated(self) -> None:
        """只输出译文的成品当不了底稿，接着翻会整份重翻：后面那段刚换成译文，不能当成这段修订的译文。"""
        change = f'<w:p>{_run("第一句话留下。")}{_moved("ins", 82, "第二句话挪走。")}</w:p>'
        plain = f"<w:p>{_run('开头普通段落')}</w:p>"
        control = f"<w:sdt><w:sdtContent>{change}{plain}</w:sdtContent></w:sdt>"
        box = (
            '<w:p><w:r><w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml" style="width:300pt;height:200pt">'
            f"<v:textbox><w:txbxContent>{change}{plain}</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>"
        )
        for name, content in (("body", change + plain), ("content control", control), ("text box", plain + box)):
            for first_only in (True, False):  # 上次是双语的，底稿里已有的译文也不能再写一遍
                with self.subTest(name, first_only=first_only), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    source = root / "report.docx"
                    _write(source, content)
                    out, _log = self._continue(root, source, None, only=first_only)
                    first = _accepted(out)
                    for _again in range(2):
                        out, _log = self._continue(root, source, out.parent, only=True)
                        texts = _accepted(out)
                        self.assertEqual(sum("Second one moves." in text for text in texts), 1, texts)
                        if first_only:
                            self.assertEqual(texts, first)
