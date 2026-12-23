"""「继续上次翻译」时，底稿里已经有的译文不再写一遍（Excel、Word）。

先用假模型翻完一份，把那次任务改成「软件中途退出」但留着输出文件，清掉记忆库，再接着翻。核对已有译文的
请求默认失败：以前这时每一处都会在旁边再写一条一模一样的译文。
"""

from __future__ import annotations

import json
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from core.api_config_check import ApiConfigCheckResult
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.output_mode_pins import save_task_folder_settings

DRAWING, WELD, CURING = "施工前应核对图纸。", "所有焊缝必须检查。", "混凝土养护不少于七天。"
TRANSLATIONS = {
    DRAWING: "Drawings shall be checked before construction.",
    WELD: "All welds must be inspected.",
    CURING: "Concrete shall be cured for at least seven days.",
}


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


class _ResumeCase(IsolatedAppDataTestCase):
    __test__ = False
    surface = ""
    suffix = ""

    def setUp(self) -> None:
        super().setUp()
        self.engine = FakeEngine()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch("api.surfaces.base.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
        )
        for target in (
            "core.engine_dispatcher.build_role_engine",
            "core.task_runner.build_role_engine",
            "core.task_runner.build_engine",
            "core.word_task_runner.build_engine",
        ):
            stack.enter_context(patch(target, return_value=self.engine))
        from api.app import create_app

        save_task_folder_settings()
        self.client = stack.enter_context(TestClient(create_app()))
        url = "http://127.0.0.1:9/v1"
        role = {"mode": "cloud", "provider": "custom_openai", "model": "fake-model", "base_url": url}
        self.assertLess(self.client.put("/api/models/roles/translation", json=role).status_code, 300)
        key = {"api_key": "fake-key", "base_url": url}
        self.assertLess(self.client.put("/api/keys/custom_openai", json=key).status_code, 300)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name) / "src"
        self.source.mkdir()

    # ── 各格式自己的读写：一处原文连同它的译文算一项 ──
    def write(self, path: Path, items: list[str]) -> None:
        raise NotImplementedError

    def read(self, path: Path) -> list[str]:
        raise NotImplementedError

    def raw(self, path: Path) -> str:
        """第一张表（正文）里的全部文字。"""
        if self.suffix == ".xlsx":
            return "\n".join(str(cell.value) for cell in load_workbook(path).worksheets[0]["A"])
        document = Document(path)
        cells = [row.cells[0].text for table in document.tables for row in table.rows]
        return "\n".join([paragraph.text for paragraph in document.paragraphs] + cells)

    def marked(self, path: Path) -> int:
        """有几处带复核标记。"""
        raise NotImplementedError

    def _run(self, **options) -> dict:
        from core.tm_manager import clear_entries

        clear_entries()
        self.engine.sent.clear()
        self.engine.reviewed = 0
        body = {"surface": self.surface, "source_path": str(self.source), "target_lang": "en", "source_lang": "zh"}
        response = self.client.post("/api/tasks", json={**body, **options})
        self.assertLess(response.status_code, 300, response.text)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            status = self.client.get(f"/api/tasks/{response.json()['task_id']}").json()
            if status.get("terminal"):
                self.assertNotEqual(status["state"], "failed", status)
                return status
            time.sleep(0.05)
        self.fail("task did not finish")

    def _output(self, status: dict) -> Path:
        files = sorted(Path(status["result"]["output_dir"]).rglob("*" + self.suffix))
        self.assertEqual(len(files), 1)
        return files[0]

    def _interrupted(self, sources: list[str], *, ledger: bool, left: list[str] | None = None) -> str:
        """翻完一份再改成「中途退出」，返回输出文件夹。``ledger=False`` 去掉续译记录；``left`` 换掉成品内容。"""
        self.write(self.source / ("a" + self.suffix), sources)
        status = self._run()
        output = self._output(status)
        self.assertEqual(self.read(output), [f"{text}\n{TRANSLATIONS[text]}" for text in sources])
        if left is not None:
            self.write(output, left)
        self._interrupt(status["result"]["output_dir"], ledger=ledger)
        return status["result"]["output_dir"]

    def _interrupt(self, folder: str, *, ledger: bool) -> None:
        from core import process_artifacts
        from core.translation_core.resume_ledger import LEDGER_NAME

        run = process_artifacts.find_process_dirs(Path(folder), self.surface)[0]
        marker = run / process_artifacts.METADATA_FILENAME
        data = json.loads(marker.read_text(encoding="utf-8"))
        data.update(status="active", category="active", resumable=False)
        marker.write_text(json.dumps(data), encoding="utf-8")
        if not ledger:
            (run / LEDGER_NAME).unlink()

    def _resume(self, folder: str) -> dict:
        return self._run(resume_output_dir=folder, untranslated_only=True)

    @staticmethod
    def _review_issues(status: dict) -> list[dict]:
        problems = ("无法判定", "不对应", "不是这一段的译文")
        issues = status["result"].get("issues") or []
        return [issue for issue in issues if any(text in str(issue.get("problem")) for text in problems)]


class _Cases:
    def test_previous_finals_confirm_existing_translations(self) -> None:
        folder = self._interrupted([DRAWING, WELD], ledger=True)
        status = self._resume(folder)
        self.assertEqual(self.read(self._output(status)), [f"{t}\n{TRANSLATIONS[t]}" for t in (DRAWING, WELD)])
        self.assertEqual(self.engine.reviewed, 0)
        self.assertEqual(self.engine.sent, [])

    def test_same_translation_is_not_written_twice(self) -> None:
        folder = self._interrupted([DRAWING, WELD], ledger=False)
        status = self._resume(folder)
        self.assertGreater(self.engine.reviewed, 0)
        self.assertCountEqual(self.engine.sent, [DRAWING, WELD])
        self.assertEqual(self.read(self._output(status)), [f"{t}\n{TRANSLATIONS[t]}" for t in (DRAWING, WELD)])
        self.assertEqual(self._review_issues(status), [])

    def test_repeated_sentence_gets_a_translation_at_every_place(self) -> None:
        done = f"{WELD}\n{TRANSLATIONS[WELD]}"
        for ledger in (True, False):
            with self.subTest(ledger=ledger):
                folder = self._interrupted([WELD, CURING, WELD], ledger=ledger, left=[done, CURING, WELD])
                status = self._resume(folder)
                self.assertEqual(
                    self.read(self._output(status)), [done, f"{CURING}\n{TRANSLATIONS[CURING]}", done]
                )

    def test_different_translation_is_still_added(self) -> None:
        folder = self._interrupted([DRAWING, WELD], ledger=False)
        self.engine.table[WELD] = "Every weld shall be examined."
        status = self._resume(folder)
        drawing, weld = self.read(self._output(status))
        self.assertEqual(drawing, f"{DRAWING}\n{TRANSLATIONS[DRAWING]}")
        self.assertCountEqual(weld.split("\n"), [WELD, TRANSLATIONS[WELD], "Every weld shall be examined."])
        self.assertEqual(len(self._review_issues(status)), 1)

    def test_second_resume_does_not_repeat_the_added_translation(self) -> None:
        """上次续译已经并列写过一条新译文，再接着翻时也认得出它。"""
        added = "Every weld shall be examined."
        for ledger in (True, False):
            with self.subTest(ledger=ledger):
                self.engine.table[WELD] = TRANSLATIONS[WELD]
                folder = self._interrupted([WELD], ledger=False)
                self.engine.table[WELD] = added
                second = self._resume(folder)
                self.assertCountEqual(self.read(self._output(second))[0].split("\n"), [WELD, TRANSLATIONS[WELD], added])
                self._interrupt(second["result"]["output_dir"], ledger=ledger)
                third = self._resume(second["result"]["output_dir"])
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
        text = self.raw(self._output(self._resume(folder)))
        self.assertNotIn(WELD, text)
        self.assertIn(TRANSLATIONS[WELD], text)

    def test_rejected_by_model_stays_in_the_report(self) -> None:
        folder = self._interrupted([DRAWING, WELD], ledger=False)
        self.engine.verdict = "not_equivalent"
        status = self._resume(folder)
        self.assertEqual(self.read(self._output(status)), [f"{t}\n{TRANSLATIONS[t]}" for t in (DRAWING, WELD)])
        issues = self._review_issues(status)
        self.assertEqual(len(issues), 2)
        self.assertTrue(all("未重复写入" in issue["status"] for issue in issues), issues)
        self.assertEqual(self.marked(self._output(status)), 2)

    def test_without_resume_nothing_changes(self) -> None:
        self.write(self.source / ("a" + self.suffix), [f"{WELD}\n{TRANSLATIONS[WELD]}"])
        status = self._run(untranslated_only=True)
        self.assertEqual(self.read(self._output(status)), [f"{WELD}\n{TRANSLATIONS[WELD]}\n{TRANSLATIONS[WELD]}"])


class ExcelResumeTests(_Cases, _ResumeCase):
    __test__ = True
    surface, suffix = "excel", ".xlsx"

    def write(self, path: Path, items: list[str]) -> None:
        book = Workbook()
        for row, item in enumerate(items, start=1):
            book.active.cell(row=row, column=1, value=item)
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
        for item in items:
            for line in item.split("\n"):
                document.add_paragraph(line)
        document.save(path)

    def read(self, path: Path) -> list[str]:
        items: list[str] = []
        for paragraph in Document(path).paragraphs:
            if paragraph.text in TRANSLATIONS:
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
            first, *rest = item.split("\n")
            row.cells[0].text = first
            for line in rest:
                row.cells[0].add_paragraph(line)
        document.save(path)

    def read(self, path: Path) -> list[str]:
        return [row.cells[0].text for row in Document(path).tables[0].rows]

    def marked(self, path: Path) -> int:
        cells = [row.cells[0] for row in Document(path).tables[0].rows]
        return sum(any(run.font.highlight_color for p in cell.paragraphs for run in p.runs) for cell in cells)
