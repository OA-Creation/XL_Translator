"""Cross-surface name settings and Excel's actual file-write integration."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from core.file_scanner import FileItem
from core.excel_sheet_naming import rename_worksheets
from core.output_name_translation import (
    avoid_bilingual_name_collision,
    translate_names,
    translate_output_stem,
)
from core.formats.pdf.pdf_image_translation import (
    PdfFileItem,
    PdfFileRecord,
    PdfImageTranslationRunner,
)
from core.task_runner import TaskRunner
from settings import AppSettings
from tests.test_excel_resume import (
    _fake_translate,
    _make_xlsx,
    _pipeline_patches,
    _run_and_get_done,
    _settings,
)


class _NameEngine:
    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: {"报告": "Report", "数据": "Data"}.get(text, text) for text in texts}


class OutputNameTranslationTests(unittest.TestCase):
    def test_defaults_and_translation_helper(self):
        settings = AppSettings()
        self.assertFalse(settings.excel_output.translate_output_filename)
        self.assertTrue(settings.excel_output.translate_sheet_names)
        self.assertFalse(settings.word_output.translate_output_filename)
        self.assertFalse(settings.pdf_output.translate_output_filename)
        self.assertEqual(translate_output_stem(_NameEngine(), "报告", "en", "zh"), "Report")
        self.assertEqual(translate_output_stem(_NameEngine(), " 报告 ", "en", "zh"), "Report")
        self.assertEqual(translate_names(_NameEngine(), ["数据"], "en", "zh"), {"数据": "Data"})

    def test_excel_task_writes_translated_file_and_sheet_names(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = _make_xlsx(root / "报告.xlsx", {"A1": "你好"}, sheet_name="数据")
            settings = _settings()
            settings.excel_output.translate_output_filename = True
            settings.excel_output.translate_sheet_names = True
            with _pipeline_patches(translate_side_effect=_fake_translate([])):
                with patch(
                    "core.task_runner.translate_names",
                    side_effect=lambda _engine, names, *_args, **_kwargs: {
                        name: {"报告": "Report", "数据": "Data"}.get(name, name)
                        for name in names
                    },
                ):
                    runner = TaskRunner(
                        [FileItem(path=source, name="报告", size_kb=1.0)],
                        settings,
                        source_root=root,
                    )
                    done = _run_and_get_done(runner)
            result = done.file_results[0]
            self.assertTrue(result.get("success"), result)
            output = Path(result["output_path"])
            self.assertEqual(output.name, "Report_英文_双语.xlsx")
            book = load_workbook(output)
            try:
                self.assertIn("Data", book.sheetnames)
                self.assertIn("数据_原文", book.sheetnames)
                self.assertEqual(book["Data"]["A1"].value, "你好\nT:你好")
            finally:
                book.close()

    def test_excel_batches_repeated_sheet_names_across_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            files = [
                _make_xlsx(root / f"{stem}.xlsx", {"A1": "你好"}, sheet_name="数据")
                for stem in ("报告", "日志")
            ]
            settings = _settings()
            settings.excel_output.translate_output_filename = True
            settings.excel_output.translate_sheet_names = True
            calls: list[tuple[str, list[str]]] = []

            def translate_batch(_engine, names, _target, _source, *, kind):
                calls.append((kind, list(names)))
                wanted = {"报告": "Report", "日志": "Log", "数据": "Data"}
                return {name: wanted.get(name, name) for name in names}

            with _pipeline_patches(translate_side_effect=_fake_translate([])):
                with patch("core.task_runner.translate_names", side_effect=translate_batch):
                    runner = TaskRunner(
                        [FileItem(path=path, name=path.stem, size_kb=1.0) for path in files],
                        settings,
                        source_root=root,
                    )
                    done = _run_and_get_done(runner)
            self.assertTrue(all(result["success"] for result in done.file_results))
            self.assertEqual(
                calls,
                [
                    ("输出文件名", ["报告", "日志"]),
                    ("工作表名称", ["数据"]),
                ],
            )
            for result in done.file_results:
                workbook = load_workbook(result["output_path"])
                try:
                    self.assertIn("Data", workbook.sheetnames)
                finally:
                    workbook.close()

    def test_renaming_in_place_closes_the_file_before_replacing_it(self):
        # 任务里源和目标是同一个文件。Windows 上开着的文件不能被替换（拒绝访问），以前
        # 每份要改工作表名的 Excel 在 Windows 上都写不出来。这里在任何平台上都查：
        # 替换发生时，源文件不能还开着。
        from core import excel_sheet_naming

        open_sources: list[object] = []
        real_zipfile = excel_sheet_naming.ZipFile

        class _TrackedZipFile(real_zipfile):
            def __init__(self, file, mode="r", *args, **kwargs):
                super().__init__(file, mode, *args, **kwargs)
                self._tracked = mode == "r" and Path(file) == output
                if self._tracked:
                    open_sources.append(self)

            def close(self):
                if getattr(self, "_tracked", False) and self in open_sources:
                    open_sources.remove(self)
                super().close()

        real_replace = Path.replace

        def _replace(path, target):
            self.assertFalse(open_sources, "替换目标文件时源文件还开着")
            return real_replace(path, target)

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output.xlsx"
            workbook = Workbook()
            workbook.active.title = "数据"
            workbook.save(output)
            workbook.close()
            with patch.object(excel_sheet_naming, "ZipFile", _TrackedZipFile), patch.object(Path, "replace", _replace):
                result = rename_worksheets(output, output, {"数据": "Data"})
            self.assertEqual(result.status, "renamed")
            saved = load_workbook(output)
            try:
                self.assertEqual(saved.sheetnames, ["Data"])
            finally:
                saved.close()

    def test_names_with_surrounding_spaces_keep_exact_workbook_keys(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.xlsx"
            output = root / "output.xlsx"
            workbook = Workbook()
            workbook.active.title = " 数据 "
            workbook.create_sheet("Summary")["A1"] = "=' 数据 '!A1"
            workbook.save(source)
            workbook.close()

            translated = translate_names(_NameEngine(), [" 数据 "], "en", "zh")
            self.assertEqual(translated, {" 数据 ": "Data"})
            result = rename_worksheets(source, output, translated)
            self.assertEqual(result.status, "renamed")
            saved = load_workbook(output)
            try:
                self.assertIn("Data", saved.sheetnames)
                self.assertEqual(saved["Summary"]["A1"].value, "='Data'!A1")
            finally:
                saved.close()

    def test_long_translated_sheet_title_is_cut_at_a_word_boundary(self):
        # 宣传视频回放：「给排水工程」的法文名 32 个字符，硬截成了
        # 「Plomberie et évacuation des eau」——截在单词中间。
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.xlsx"
            output = root / "output.xlsx"
            workbook = Workbook()
            workbook.active.title = "给排水工程"
            workbook.create_sheet("土建工程")
            workbook.create_sheet("给水")
            workbook.save(source)
            workbook.close()

            result = rename_worksheets(source, output, {
                "给排水工程": "Plomberie et évacuation des eaux",
                "土建工程": "Bill of Quantities (Civil Works and Structure)",
                "给水": "给水给水给水给水给水给水给水给水给水给水给水给水给水给水给水给水",
            })
            self.assertEqual(result.status, "renamed")
            saved = load_workbook(output)
            try:
                self.assertEqual(saved.sheetnames, [
                    # 截掉半个词，再去掉挂在末尾的虚词 des
                    "Plomberie et évacuation",
                    # 截了一半的括号整个不要
                    "Bill of Quantities",
                    # 不用空格分词的名称没有词边界，仍按 31 个字符截
                    "给水给水给水给水给水给水给水给水给水给水给水给水给水给水给水给",
                ])
            finally:
                saved.close()

    def test_sheet_name_prompt_asks_for_a_title_that_fits(self):
        prompts = []

        class _Recording(_NameEngine):
            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                prompts.append(system_prompt)
                return super().translate_batch(texts, target_lang, system_prompt, source_lang)

        translate_names(_Recording(), ["数据"], "fr", "zh", kind="工作表名称")
        translate_names(_Recording(), ["报告"], "fr", "zh", kind="输出文件名")
        self.assertIn("不超过 31 个字符", prompts[0])
        self.assertNotIn("31", prompts[1])

    def test_pdf_output_paths_use_translated_stem_only_when_enabled(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "报告.pdf"
            source.write_bytes(b"%PDF-1.4\n")
            item = PdfFileItem(path=source, name=source.name, size_kb=1.0)
            settings = AppSettings()
            settings.pdf_output.translate_output_filename = True
            settings.pdf.target_lang = "en"
            runner = PdfImageTranslationRunner([item], settings, source_root=root)
            record = PdfFileRecord(
                name=item.name,
                source_path=str(source),
                relative_path=item.name,
                source_copy_path=str(root / "output" / item.name),
            )
            with patch("core.engine_dispatcher.build_engine", return_value=_NameEngine()):
                prepared = runner._prepared_file_shell(
                    item,
                    relative_pdf=Path(item.name),
                    record=record,
                    output_dir=root / "output",
                    app_managed=False,
                )
            self.assertEqual(prepared.translated_pdf_path.name, "Report_英文.pdf")
            self.assertEqual(prepared.compressed_pdf_path.name, "Report_英文_压缩.pdf")
            self.assertEqual(record.source_copy_path, str(root / "output" / "报告.pdf"))

    def test_identical_translated_file_names_get_distinct_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "Report_英文_双语.xlsx").touch()
            self.assertEqual(
                avoid_bilingual_name_collision(output, "Report.xlsx", "en"),
                "Report_2.xlsx",
            )

    def test_excel_dynamic_reference_keeps_entire_original_sheet_set(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = _make_xlsx(root / "报告.xlsx", {"A1": "你好"}, sheet_name="数据")
            book = load_workbook(source)
            book.create_sheet("Summary")["A1"] = '=INDIRECT("数据!A1")'
            book.save(source)
            book.close()
            settings = _settings()
            settings.excel_output.translate_sheet_names = True
            settings.excel_output.formula_display_value_backfill = False
            with _pipeline_patches(translate_side_effect=_fake_translate([])):
                with patch(
                    "core.task_runner.translate_names",
                    return_value={"数据": "Data", "Summary": "Summary"},
                ):
                    runner = TaskRunner(
                        [FileItem(path=source, name="报告", size_kb=1.0)],
                        settings,
                        source_root=root,
                    )
                    done = _run_and_get_done(runner)
            result = done.file_results[0]
            self.assertTrue(result["success"], result)
            self.assertEqual(result["sheet_name_status"], "preserved")
            self.assertTrue(any(issue.get("type") == "sheet_rename_preserved" for issue in done.issues))
            output = load_workbook(result["output_path"])
            try:
                self.assertIn("数据", output.sheetnames)
                self.assertIn("Summary", output.sheetnames)
                self.assertNotIn("Data", output.sheetnames)
            finally:
                output.close()

    def test_hyperlink_formula_text_reference_blocks_sheet_rename(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.xlsx"
            output = root / "output.xlsx"
            book = Workbook()
            book.active.title = "数据"
            book.create_sheet("Summary")["A1"] = '=HYPERLINK("#数据!A1","Open")'
            book.save(source)
            book.close()
            result = rename_worksheets(source, output, {"数据": "Data"})
            self.assertEqual(result.status, "preserved")
            self.assertIn("HYPERLINK", result.reason)
            self.assertEqual(source.read_bytes(), output.read_bytes())


if __name__ == "__main__":
    unittest.main()
