"""Excel、Word 的续译记账（整体审查 12-05 第 15 条①）。

用假模型翻一份表格、一份文档，把那次任务改成「软件中途退出」（过程目录状态停在 active），再拿那次的输出
文件夹「继续上次翻译」：记过的句子一个都不再问模型，输出和上次逐字节相同的内容。
"""

from __future__ import annotations

import json
import tempfile
import time
import zlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
from core.api_config_check import ApiConfigCheckResult
from core.batch_errors import PartialBatchError
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.output_mode_pins import save_task_folder_settings

TEXTS = ["主体结构采用钢筋混凝土。", "施工前应核对图纸。", "所有焊缝必须检查。", "混凝土养护不少于七天。"]
SENT: list[str] = []
# 额度用完的场景：一批里漏了 GONE 这句，补问它时没额度了。
GONE = TEXTS[1]
QUOTA = {"out": False}
_WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"]


def _en(text: str) -> str:
    return f"Sentence {_WORDS[zlib.crc32(text.encode()) % len(_WORDS)]} is translated here."


class FakeEngine:
    engine_name = "resume-ledger-office/mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        if QUOTA["out"]:
            if list(texts) == [GONE]:
                raise ApiKeyTemporarilyUnavailableError("额度用完")
            if GONE in texts:
                raise PartialBatchError("缺", partial={text: _en(text) for text in texts if text != GONE}, missing=[GONE])
        SENT.extend(texts)
        return {text: _en(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        SENT.extend(texts)
        return [TranslationLanguageResult(text, _en(text), source_lang="zh", target_lang=target_lang) for text in texts]

    def chat(self, system: str, user: str) -> str:
        return "测试文档"


class OfficeTaskCase(IsolatedAppDataTestCase):
    """起一个接假模型的软件，跑 Excel、Word 任务（tests/test_resume_existing_translations.py 也用）。"""

    engine_class: type = FakeEngine

    def setUp(self) -> None:
        super().setUp()
        SENT.clear()
        QUOTA["out"] = False
        self.engine = self.engine_class()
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

        # 这组看的是「单独的翻译文件夹」布局（两次输出在不同文件夹里逐字节比较）。
        save_task_folder_settings()
        self.client = stack.enter_context(TestClient(create_app()))
        # Excel、Word 开始前要看模型填没填（引擎本身已换成假模型）。
        for url, body in (
            ("/api/models/roles/translation", {"mode": "cloud", "provider": "custom_openai", "model": "fake-model", "base_url": "http://127.0.0.1:9/v1"}),
            ("/api/keys/custom_openai", {"api_key": "fake-key", "base_url": "http://127.0.0.1:9/v1"}),
        ):
            self.assertLess(self.client.put(url, json=body).status_code, 300)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)

    def _run(self, surface: str, source: Path, *, resume_dir: str | None = None, **options) -> dict:
        body: dict = {"surface": surface, "source_path": str(source), "target_lang": "en", "source_lang": "zh", **options}
        if resume_dir:
            body["resume_output_dir"] = resume_dir
            body["untranslated_only"] = True
        response = self.client.post("/api/tasks", json=body)
        self.assertLess(response.status_code, 300, response.text)
        task_id = response.json()["task_id"]
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            status = self.client.get(f"/api/tasks/{task_id}").json()
            if status.get("terminal"):
                return status
            time.sleep(0.05)
        self.fail("task did not finish")

    @staticmethod
    def _output_dir(status: dict) -> str:
        return str((status.get("result") or {}).get("output_dir") or "")

    def _crash(self, output_dir: str, kind: str, *, keep_files: bool = False) -> Path:
        """把那次任务改成「软件中途退出」：状态停在 active，输出文件夹清空（来不及写出）。返回过程目录。"""
        from core import process_artifacts

        runs = [d for d in process_artifacts.find_process_dirs(Path(output_dir), kind)]
        self.assertTrue(runs)
        marker = runs[0] / process_artifacts.METADATA_FILENAME
        data = json.loads(marker.read_text(encoding="utf-8"))
        data.update(status="active", category="active", resumable=False)
        marker.write_text(json.dumps(data), encoding="utf-8")
        for path in [] if keep_files else Path(output_dir).rglob("*"):
            if path.is_file():
                path.unlink()
        return runs[0]


class OfficeResumeTests(OfficeTaskCase):
    def _check(self, surface: str, kind: str, source: Path, reader, *, answers_only: bool = False) -> None:
        first = self._run(surface, source)
        self.assertTrue(all(text in SENT for text in TEXTS), SENT)
        expected = reader(Path(self._output_dir(first)))
        self._crash(self._output_dir(first), kind)
        if answers_only:
            # 退出时还没走到定稿：记录里只有模型的回答。照样交回、照常过检查，不再付费。
            from core import process_artifacts
            from core.translation_core.resume_ledger import LEDGER_NAME

            ledger = process_artifacts.find_process_dirs(Path(self._output_dir(first)), kind)[0] / LEDGER_NAME
            lines = [line for line in ledger.read_text(encoding="utf-8").splitlines() if '"k":"final"' not in line]
            ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # 输出文件没写出来：扫描时读续译记录，照样弹「继续上次翻译」，交回的是上次的输出文件夹。
        scanned = self.client.post("/api/sources/scan", json={"surface": surface, "path": str(source)}).json()
        previous = scanned["previous_output"]
        assert previous is not None, scanned
        self.assertEqual(previous["selected_dir"], str(Path(self._output_dir(first)).resolve()))
        self.assertEqual(previous["ledger"]["done"], len(TEXTS))
        self.assertEqual(previous["summary"]["partial"], 1)

        # 第一次翻好的整句存进了记忆库；清掉，才看得出是续译记录在起作用。
        from core.tm_manager import clear_entries

        clear_entries()
        SENT.clear()
        second = self._run(surface, source, resume_dir=self._output_dir(first))
        self.assertEqual([text for text in SENT if text in TEXTS], [])
        self.assertEqual(reader(Path(self._output_dir(second))), expected)
        logs = [str(line.get("message")) for line in second.get("logs") or []]
        if not answers_only:
            self.assertTrue(any("上次已经翻好，接着用" in line for line in logs), logs)

    def test_excel(self) -> None:
        from openpyxl import Workbook, load_workbook

        source = self.tmp / "src-x"
        source.mkdir()
        book = Workbook()
        for row, text in enumerate(TEXTS, start=1):
            book.active.cell(row=row, column=1, value=text)
        book.save(source / "a.xlsx")

        def read(folder: Path) -> list:
            files = sorted(folder.rglob("*.xlsx"))
            self.assertEqual(len(files), 1)
            sheet = load_workbook(files[0]).worksheets[-1]
            return [cell.value for cell in sheet["A"]]

        self._check("excel", "excel", source, read)

    def test_word(self) -> None:
        from docx import Document

        source = self.tmp / "src-w"
        source.mkdir()
        document = Document()
        for text in TEXTS:
            document.add_paragraph(text)
        document.save(source / "a.docx")

        def read(folder: Path) -> list:
            files = sorted(folder.rglob("*.docx"))
            self.assertEqual(len(files), 1)
            return [p.text for p in Document(files[0]).paragraphs]

        self._check("word", "word", source, read)

    def test_excel_with_answers_only(self) -> None:
        from openpyxl import Workbook, load_workbook

        source = self.tmp / "src-xa"
        source.mkdir()
        book = Workbook()
        for row, text in enumerate(TEXTS, start=1):
            book.active.cell(row=row, column=1, value=text)
        book.save(source / "a.xlsx")

        def read(folder: Path) -> list:
            sheet = load_workbook(sorted(folder.rglob("*.xlsx"))[0]).worksheets[-1]
            return [cell.value for cell in sheet["A"]]

        self._check("excel", "excel", source, read, answers_only=True)

    def _check_gap_quota(self, surface: str, source: Path, reader) -> None:
        """漏了一句、补问时额度用完：续译只付漏掉的那一句，成品和一口气翻完的相同。"""
        from core.tm_manager import clear_entries

        QUOTA["out"] = True
        self._run(surface, source)
        scanned = self.client.post("/api/sources/scan", json={"surface": surface, "path": str(source)}).json()
        previous = scanned["previous_output"]
        assert previous is not None, scanned
        self.assertEqual(previous["ledger"]["done"], len(TEXTS) - 1)
        clear_entries()
        QUOTA["out"] = False
        SENT.clear()
        second = self._run(surface, source, resume_dir=previous["selected_dir"])
        self.assertEqual([text for text in SENT if text in TEXTS], [GONE])
        resumed = reader(Path(self._output_dir(second)))
        clear_entries()
        self.assertEqual(resumed, reader(Path(self._output_dir(self._run(surface, source)))))

    def test_excel_quota_out_while_filling_a_gap(self) -> None:
        from openpyxl import Workbook, load_workbook

        source = self.tmp / "src-xq"
        source.mkdir()
        book = Workbook()
        for row, text in enumerate(TEXTS, start=1):
            book.active.cell(row=row, column=1, value=text)
        book.save(source / "a.xlsx")
        self._check_gap_quota(
            "excel", source, lambda folder: [c.value for c in load_workbook(next(folder.rglob("*.xlsx"))).worksheets[-1]["A"]]
        )

    def test_word_quota_out_while_filling_a_gap(self) -> None:
        from docx import Document

        source = self.tmp / "src-wq"
        source.mkdir()
        document = Document()
        for text in TEXTS:
            document.add_paragraph(text)
        document.save(source / "a.docx")
        self._check_gap_quota(
            "word", source, lambda folder: [p.text for p in Document(str(next(folder.rglob("*.docx")))).paragraphs]
        )
