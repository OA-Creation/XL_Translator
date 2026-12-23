"""整份任务翻完才换公式里的文字（core/task_runner.py 的 _swap_formula_texts），走真的执行器。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import openpyxl
import pytest

from core import bilingual_writer
from core.file_scanner import FileItem
from core.language_preflight import LanguagePreflightResult, TranslationLanguageResult
from core.resume_detection import baseline_missing_source_texts, count_untranslated_in_output
from core.task_runner import TaskRunner
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_excel_resume import _pipeline_patches, _run_and_get_done, _settings

ENGLISH = {"合格": "Passed", "不合格": "Failed", "水泵运行正常": "The pump is running normally"}
FORMULA = '=COUNTIF(A:A,"合格")'


class SwapAfterTheWholeTaskTests(IsolatedAppDataTestCase):
    @pytest.fixture(autouse=True)
    def _folder(self, tmp_path: Path) -> None:
        self.root = tmp_path

    def _translate(self, *cells: list[str], answers: dict[str, str] | None = None, auto: bool = False, during_write=None):
        """每个参数是一份文件的 A 列。返回（任务, 逐文件结果）。"""
        answers = {**ENGLISH, **(answers or {})}
        files = []
        for number, column in enumerate(cells):
            book = openpyxl.Workbook()
            for text in column:
                book.active.append([text])
            book.active["C1"] = FORMULA
            path = self.root / f"{number}.xlsx"
            book.save(path)
            files.append(FileItem(path=path, name=path.stem, size_kb=1.0))

        def with_sources(texts, _engine, target_lang, *_args, **_kwargs):
            return {
                t: TranslationLanguageResult(t, answers.get(t, t), source_lang="en" if t.isascii() else "zh", target_lang=target_lang)
                for t in texts
            }

        runner = TaskRunner(files, _settings(source_lang="auto" if auto else "zh"), source_root=self.root)
        write = bilingual_writer.write_bilingual_file

        def writing(*args, **kwargs):
            if during_write is not None:
                during_write(runner, Path(kwargs["source_path"]).stem)
            return write(*args, **kwargs)

        with (
            _pipeline_patches(
                translate_side_effect=lambda texts, *_args, **_kwargs: {t: answers.get(t, t) for t in texts},
                preflight_result={str(f.path): LanguagePreflightResult(source_langs=("zh", "en"), requested=True) for f in files} if auto else {},
                translate_with_sources_side_effect=with_sources,
            ),
            patch.object(bilingual_writer, "write_bilingual_file", writing),
        ):
            done = _run_and_get_done(runner)
        return done.file_results

    def _check(self, result: dict, *, swapped: bool) -> None:
        sheet = openpyxl.load_workbook(result["output_path"]).worksheets[0]
        self.assertEqual(sheet["C1"].value, '=COUNTIF(A:A,"合格\nPassed")' if swapped else FORMULA)
        found = [i["severity"] for i in result["review_items"] if str(i["category"]).startswith("formula_text")]
        self.assertEqual(found, ["info" if swapped else "needs_review"])
        self.assertEqual(result["review_count"], len([i for i in result["review_items"] if i.get("severity") != "info"]))

    def _resumable(self, result: dict) -> bool:
        kwargs = {"target_lang": "en", "source_lang": "zh"}
        return baseline_missing_source_texts(result["source_path"], result["output_path"], surface="excel", **kwargs) == []

    def test_everything_translated(self) -> None:
        for result in self._translate(["合格", "不合格"], ["合格", "水泵运行正常"]):
            self._check(result, swapped=True)

    def test_a_cell_the_model_sent_back_unchanged_keeps_every_file_resumable(self) -> None:
        text = "水泵运行正常"
        results = self._translate(["合格", text], ["合格"], answers={text: text})
        self.assertEqual(
            count_untranslated_in_output("excel", results[0]["output_path"], source_path=results[0]["source_path"], target_lang="en", source_lang="zh"), 1
        )
        for result in results:
            self._check(result, swapped=False)
            self.assertTrue(self._resumable(result))

    def test_a_later_file_that_cannot_be_written_keeps_the_earlier_one_resumable(self) -> None:
        def fail(_runner, name: str) -> None:
            if name == "1":
                raise OSError("disk full")

        first, second = self._translate(["合格"], ["合格"], during_write=fail)
        self.assertFalse(second["success"])
        self._check(first, swapped=False)
        self.assertTrue(self._resumable(first))

    def test_stopping_while_files_are_written_swaps_nothing(self) -> None:
        def stop(runner, name: str) -> None:
            if name == "1":
                runner._stop_event.set()

        with patch.object(TaskRunner, "_swap_in_output") as swap:
            try:
                self._translate(["合格"], ["合格"], during_write=stop)
            except AssertionError:  # 停止的任务没有「完成」消息
                pass
        swap.assert_not_called()

    def test_cells_already_in_the_target_language_do_not_count_as_unfinished(self) -> None:
        (result,) = self._translate(["合格", "Total amount", "不合格"], auto=True)
        self._check(result, swapped=True)
