"""「继续上次翻译」时，底稿里已经有的译文不再写一遍（Excel、Word）。

先用假模型翻完一份，把那次任务改成「软件中途退出」但留着输出文件，清掉记忆库，再接着翻。核对已有译文的
请求默认失败：以前这时每一处都会在旁边再写一条一模一样的译文。
"""

from __future__ import annotations

import json
import tracemalloc
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from openpyxl import Workbook, load_workbook

from core.coverage_arbitration import _is_already_there
from core.translation_core.resume_ledger import LEDGER_NAME, LedgerWriter, previous_finals
from core.translation_coverage import TRANSLATION_LABELS, CoverageUnit
from tests.test_resume_ledger_office import OfficeTaskCase
from tests.test_word_numbering import _numbered_doc, _set_num

DRAWING, WELD, CURING = "施工前应核对图纸。", "所有焊缝必须检查。", "混凝土养护不少于七天。"
TRANSLATIONS = {
    DRAWING: "Drawings shall be checked before construction.",
    WELD: "All welds must be inspected.",
    CURING: "Concrete shall be cured for at least seven days.",
}


def _done(source: str) -> str:
    return f"{source}\n{TRANSLATIONS[source]}"


class FakeEngine:
    engine_name = "resume-existing/mock"

    def __init__(self) -> None:
        self.table = dict(TRANSLATIONS)
        self.sent: list[str] = []
        self.reviewed = 0
        self.verdict = ""

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.sent.extend(text for text in texts if text in TRANSLATIONS)  # 工作表名也会送来，不算
        return {text: self.table.get(text, "Site record") for text in texts}

    def chat(self, system: str, user: str) -> str:
        if "existing_translation" not in user:
            return "测试文档"
        self.reviewed += 1
        if not self.verdict:
            raise ValueError("接口故障")
        pairs = json.loads(user)["pairs"]
        return json.dumps({"results": [{"id": pair["id"], "verdict": self.verdict} for pair in pairs]})


class _ResumeCase(OfficeTaskCase):
    __test__ = False
    engine_class = FakeEngine
    surface = suffix = ""

    def setUp(self) -> None:
        super().setUp()
        self.source = self.tmp / "src"
        self.source.mkdir()

    def _translate(self, **options) -> dict:
        from core.tm_manager import clear_entries

        clear_entries()
        self.engine.sent.clear()
        self.engine.reviewed = 0
        status = self._run(self.surface, self.source, **options)
        self.assertNotEqual(status["state"], "failed", status)
        return status

    def _output(self, status: dict) -> Path:
        [output] = Path(status["result"]["output_dir"]).rglob("*" + self.suffix)
        return output

    def _interrupted(self, sources: list[str], *, ledger: bool, left: list[str] | None = None) -> str:
        """翻完一份再改成「中途退出」，返回输出文件夹。``ledger=False`` 去掉续译记录；``left`` 换掉成品内容。"""
        self.write(self.source / ("a" + self.suffix), sources)
        status = self._translate()
        self.assertEqual(self.read(self._output(status)), [_done(text) for text in sources])
        if left is not None:
            self.write(self._output(status), left)
        self._interrupt(status["result"]["output_dir"], ledger=ledger)
        return status["result"]["output_dir"]

    def _interrupt(self, folder: str, *, ledger: bool) -> None:
        run = self._crash(folder, self.surface, keep_files=True)
        if not ledger:
            (run / LEDGER_NAME).unlink()

    @staticmethod
    def _review_issues(status: dict) -> list[dict]:
        problems = ("无法判定", "不对应", "不是这一段的译文")
        return [issue for issue in status["result"].get("issues") or [] if any(text in str(issue.get("problem")) for text in problems)]


class _Cases:
    def test_same_translation_is_not_written_twice(self) -> None:
        for ledger in (True, False):
            with self.subTest(ledger=ledger):
                status = self._translate(resume_dir=self._interrupted([DRAWING, WELD], ledger=ledger))
                self.assertEqual(self.engine.reviewed == 0, ledger)
                self.assertCountEqual(self.engine.sent, [] if ledger else [DRAWING, WELD])
                self.assertEqual(self.read(self._output(status)), [_done(DRAWING), _done(WELD)])
                self.assertEqual(self._review_issues(status), [])

    def test_repeated_sentence_gets_a_translation_at_every_place(self) -> None:
        done = _done(WELD)
        for ledger in (True, False):
            with self.subTest(ledger=ledger):
                folder = self._interrupted([WELD, CURING, WELD], ledger=ledger, left=[done, CURING, WELD])
                self.assertEqual(self.read(self._output(self._translate(resume_dir=folder))), [done, _done(CURING), done])

    def test_second_resume_does_not_repeat_the_added_translation(self) -> None:
        """译文不同的照常并列写上；再接着翻时，两条都认得出。"""
        added = "Every weld shall be examined."
        for ledger in (True, False):
            with self.subTest(ledger=ledger):
                self.engine.table[WELD] = TRANSLATIONS[WELD]
                folder = self._interrupted([WELD], ledger=False)
                self.engine.table[WELD] = added
                second = self._translate(resume_dir=folder)
                self.assertCountEqual(self.read(self._output(second))[0].split("\n"), [WELD, TRANSLATIONS[WELD], added])
                self.assertEqual(len(self._review_issues(second)), 1)
                self._interrupt(second["result"]["output_dir"], ledger=ledger)
                third = self._translate(resume_dir=second["result"]["output_dir"])
                # Word 正文里多出来的那段旧译文对不上源文件，会照旧从头写一份，所以只查没有重复、没有丢。
                lines = self.read(self._output(third))[0].split("\n")
                self.assertEqual(len(lines), len(set(lines)), lines)
                self.assertLessEqual({WELD, added}, set(lines))
                self.assertEqual(self.engine.sent, [] if ledger else [WELD])

    def test_translation_only_still_replaces_the_source(self) -> None:
        from settings import load_settings, save_settings

        folder = self._interrupted([DRAWING, WELD], ledger=True)
        settings = load_settings()
        getattr(settings, f"{self.surface}_output").output_translation_only = True
        save_settings(settings)
        text = "\n".join(self.read(self._output(self._translate(resume_dir=folder))))
        self.assertNotIn(WELD, text)
        self.assertIn(TRANSLATIONS[WELD], text)

    def test_rejected_by_model_stays_in_the_report(self) -> None:
        folder = self._interrupted([DRAWING, WELD], ledger=False)
        self.engine.verdict = "not_equivalent"
        status = self._translate(resume_dir=folder)
        self.assertEqual(self.read(self._output(status)), [_done(DRAWING), _done(WELD)])
        issues = self._review_issues(status)
        self.assertEqual(len(issues), 2)
        self.assertTrue(all("未重复写入" in issue["status"] for issue in issues), issues)
        self.assertEqual(self.marked(self._output(status)), 2)


class ExcelResumeTests(_Cases, _ResumeCase):
    __test__ = True
    surface, suffix = "excel", ".xlsx"

    def write(self, path: Path, items: list[str]) -> None:
        book = Workbook()
        for item in items:
            book.active.append([item])
        book.save(path)

    def read(self, path: Path) -> list[str]:
        return [cell.value for cell in load_workbook(path).worksheets[0]["A"]]

    def marked(self, path: Path) -> int:
        return sum(cell.fill.fill_type == "solid" for cell in load_workbook(path).worksheets[0]["A"])


class WordResumeTests(_Cases, _ResumeCase):
    __test__ = True
    surface, suffix = "word", ".docx"

    def write(self, path: Path, items: list[str]) -> None:
        document = Document()
        for line in "\n".join(items).split("\n"):
            document.add_paragraph(line)
        document.save(path)

    def read(self, path: Path) -> list[str]:
        items: list[str] = []
        for paragraph in Document(path).paragraphs:
            if paragraph.text in TRANSLATIONS or not items:
                items.append(paragraph.text)
            else:
                items[-1] += "\n" + paragraph.text
        return items

    def marked(self, path: Path) -> int:
        paragraphs = Document(path).paragraphs
        return sum(p.text in TRANSLATIONS and any(run.font.highlight_color for run in p.runs) for p in paragraphs)


class WordTableResumeTests(_Cases, _ResumeCase):
    __test__ = True
    surface, suffix = "word", ".docx"
    # 表格单元格行数对不上时写入器一律保留原文、把译文追加在末尾，不适用这一条。
    test_translation_only_still_replaces_the_source = None

    def write(self, path: Path, items: list[str]) -> None:
        document = Document()
        table = document.add_table(rows=len(items), cols=1)
        for row, item in zip(table.rows, items):
            row.cells[0].text, *rest = item.split("\n")
            for line in rest:
                row.cells[0].add_paragraph(line)
        document.save(path)

    def read(self, path: Path) -> list[str]:
        return [row.cells[0].text for row in Document(path).tables[0].rows]

    def marked(self, path: Path) -> int:
        rows = Document(path).tables[0].rows
        return sum(any(run.font.highlight_color for p in row.cells[0].paragraphs for run in p.runs) for row in rows)


class WordNumberedResumeTests(_ResumeCase):
    """译文前面有写成文字的编号：正文第 5 级，和几段带编号的单元格。"""

    __test__ = True
    surface, suffix = "word", ".docx"

    def read(self, path: Path) -> str:
        document = Document(path)
        return "\n".join([paragraph.text for paragraph in document.paragraphs] + [document.tables[0].cell(0, 0).text])

    def test_translations_with_written_numbers_are_recognised(self) -> None:
        self.engine.table.update({"第%1条": "Article %1"})
        sources = (DRAWING, WELD, CURING, "钢筋表面应当清洁。", "模板拆除前应检查强度。")
        self.engine.table.update({sources[3]: "Rebar shall be clean.", sources[4]: "Check strength before stripping."})
        self.engine.table[f"{WELD}\n{CURING}"] = f"{TRANSLATIONS[WELD]}\n{TRANSLATIONS[CURING]}"
        formats = ["第%1条", "%1.%2", "%1.%2.%3", "%1.%2.%3.%4", "(%5)", "", "", "", ""]
        document = _numbered_doc(list(enumerate(sources)), texts=formats, fmt0="chineseCounting")
        cell = document.add_table(rows=1, cols=1).cell(0, 0)
        for paragraph, text in ((cell.paragraphs[0], WELD), (cell.add_paragraph(), CURING)):
            paragraph.text = text
            _set_num(paragraph, "1", 0)
        document.save(self.source / "a.docx")
        for ledger in (True, False):
            with self.subTest(ledger=ledger):
                status = self._translate()
                before, folder = self.read(self._output(status)), status["result"]["output_dir"]
                self.assertIn("(1)\tCheck strength", before)
                self.assertIn(f"Article 2\t{TRANSLATIONS[WELD]}\nArticle 3\t{TRANSLATIONS[CURING]}", before)
                self._interrupt(folder, ledger=ledger)
                status = self._translate(resume_dir=folder)
                self.assertEqual(self.read(self._output(status)), before)
                self.assertEqual(self._review_issues(status), [])
                self.assertEqual(self.engine.reviewed == 0, ledger)

    def test_guessed_number_never_hides_a_new_translation(self) -> None:
        """第 5 级的格式里带字时译好的格式没存进成品，会再写一条（已知问题）；不能把「Not all 」当成编号 a 而漏写新译文。"""
        sources = [DRAWING, WELD, CURING, "钢筋表面应当清洁。", "并非所有焊缝都要检查。"]
        self.engine.table.update({sources[3]: "Rebar shall be clean.", sources[4]: "Not all welds need checks.", "第%5条": "Article %5"})
        document = _numbered_doc(list(enumerate(sources)), texts=["%1.", "%2.", "%3.", "%4.", "第%5条", "", "", "", ""])
        level = document.part.numbering_part.element.findall(".//" + qn("w:lvl"))[4]
        level.find(qn("w:numFmt")).set(qn("w:val"), "lowerLetter")
        level.find(qn("w:lvlText")).addprevious(parse_xml(f'<w:suff {nsdecls("w")} w:val="space"/>'))
        document.add_table(rows=1, cols=1)
        document.save(self.source / "a.docx")
        status = self._translate()
        output = Document(self._output(status))
        output.paragraphs[-1].text = "Not all welds need checks."  # 手工删掉了编号「Article a 」
        output.save(self._output(status))
        self._interrupt(status["result"]["output_dir"], ledger=False)
        self.engine.table[sources[4]] = "welds need checks."
        status = self._translate(resume_dir=status["result"]["output_dir"])
        self.assertIn("第a条 welds need checks.\nNot all welds need checks.", self.read(self._output(status)))


def test_ledger_of_another_language_is_not_used(tmp_path) -> None:
    writer = LedgerWriter(tmp_path / LEDGER_NAME)
    writer.task(surface="excel", target_lang="fr", files=[])
    writer.finals("p", {WELD: "Installation"})
    with patch("core.process_artifacts.latest_resumable", return_value=tmp_path):
        assert previous_finals(tmp_path, kind="excel", target_lang="en") == []
        assert previous_finals(tmp_path, kind="excel", target_lang="fr") == [(WELD, "Installation")]


def test_match_needs_whole_lines_and_stays_small() -> None:
    def there(translation: str, existing: str, labels=()) -> bool:
        data = {TRANSLATION_LABELS: [labels]}
        return _is_already_there(CoverageUnit("原文", "covered", "A1", "", target_text=existing, data=data), translation)

    assert there("Check  the\nwelds.", "Old one.\nCheck the welds.\nAnother.")
    assert not there("Check the welds.", "Check the welds. Twice.")
    assert not there("Fit 1 200 bolts.", "Fit 12 00 bolts.")
    assert not there("Mark it \uf0fe.", "Mark it \uf0a8.")  # 符号字体里的勾和框
    assert there("Check\u200b the\x07 welds.", "Check the welds.")
    assert there("Check the welds.", "1.\tCheck the welds.", ["1.\t"])
    assert there("0 bolts.", "10 bolts.", ["1"]) and not there("0 bolts.", "1 0 bolts.", ["1"])
    assert not there("Check the welds.", "2.\tCheck the welds.", ["1.\t"])
    lines = [f"Line {number} " + "x" * 100 for number in range(300)]
    tracemalloc.start()
    found, peak = there("\n".join(lines[100:200]), "\n".join(lines)), tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert found and peak < 2_000_000
