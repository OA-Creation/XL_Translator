"""整份任务翻完才换公式里的文字（core/task_runner.py 的 _swap_formula_texts），走真的执行器。"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from xml.sax.saxutils import escape

import openpyxl
import pytest
from lxml import etree
from openpyxl.workbook.defined_name import DefinedName

from core import bilingual_writer, task_runner
from core.engine_dispatcher import TranslationBatchRunStats
from core.file_scanner import FileItem
from core.language_preflight import LanguagePreflightResult, TranslationLanguageResult
from core.output_metadata import is_translation_output, write_translation_metadata
from core.resume_detection import baseline_missing_source_texts, count_untranslated_in_output
from core.task_runner import TaskRunner
from core.xls_converter import xls_sheet_names
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.office_chart_samples import excel_with_chart
from tests.test_excel_resume import _pipeline_patches, _run_and_get_done, _settings
from tests.test_xlsx_embedded_text import build_workbook
from tests.test_xlsx_formula_swap import _save_results

ENGLISH = {
    "合格": "Passed", "不合格": "Failed", "水泵运行正常": "The pump is running normally",
    "单元格原文": "Cell text", "有批注": "Has a comment", "图例说明": "Legend notes", "红色表示待施工区域": "Red marks the area to be built",
    "这里要核对": "Check this", "产品": "Product", "销售额": "Sales", "苹果": "Apple", "香蕉": "Banana", "橙子": "Orange",
    "各产品销售额": "Sales by product", "品名": "Item", "营业额": "Turnover", "目标值": "Target", "金额（万元）": "Amount (10,000 yuan)",
}
FORMULA = '=COUNTIF(A:A,"合格")'


class SwapAfterTheWholeTaskTests(IsolatedAppDataTestCase):
    @pytest.fixture(autouse=True)
    def _folder(self, tmp_path: Path) -> None:
        self.root = tmp_path

    def _translate(self, *cells: list[str], answers: dict[str, str] | None = None, auto: bool = False, **kwargs):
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
        return self._run(files, answers, auto=auto, **kwargs)

    def _run(self, files: list[FileItem], answers: dict[str, str], *, auto: bool = False, during_write=None, sheet_names=None, keep_original_sheets=True, record=None, memory=None):
        """``sheet_names``：开着翻译工作表名称时，模型给的译名；``record``：改这次翻译的统计；``memory``：记忆库里有的译文。"""

        def with_sources(texts, _engine, target_lang, *_args, **_kwargs):
            return {
                t: TranslationLanguageResult(t, answers.get(t, t), source_lang="en" if t.isascii() else "zh", target_lang=target_lang)
                for t in texts
            }

        settings = _settings(source_lang="auto" if auto else "zh")
        settings.excel_output.translate_comments = True
        settings.excel_output.keep_original_sheets = keep_original_sheets
        settings.excel_output.translate_sheet_names = sheet_names is not None
        runner = TaskRunner(files, settings, source_root=self.root)
        write = bilingual_writer.write_bilingual_file

        def writing(*args, **kwargs):
            if during_write is not None:
                during_write(runner, Path(kwargs["source_path"]).stem)
            return write(*args, **kwargs)

        def translate(texts, *_args, stats, **_kwargs):
            if record is not None:
                record(stats)
            return {t: answers.get(t, t) for t in texts}

        with (
            _pipeline_patches(
                translate_side_effect=translate,
                preflight_result={str(f.path): LanguagePreflightResult(source_langs=("zh", "en"), requested=True) for f in files} if auto else {},
                translate_with_sources_side_effect=with_sources,
            ),
            patch.object(bilingual_writer, "write_bilingual_file", writing),
            patch("core.task_runner.tm_manager.lookup_batch", return_value=memory or {}),
            patch.object(task_runner, "translate_names", lambda _engine, names, *_args, **_kwargs: {n: (sheet_names or {}).get(n, n) for n in names}),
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

    def test_swapped_output_is_still_marked_as_ours(self) -> None:
        """换字时成品整份换成新文件；标记丢了，重新扫描会把它当成新的原文件再翻一遍。"""
        probe = self.root / "probe"
        probe.touch()
        if not write_translation_metadata(probe, {}):
            self.skipTest("这个磁盘不支持文件属性")
        (result,) = self._translate(["合格"])
        self._check(result, swapped=True)
        self.assertTrue(is_translation_output(result["output_path"], surface="excel"))

    def test_a_cell_the_model_sent_back_unchanged_keeps_that_file_resumable(self) -> None:
        text = "水泵运行正常"
        results = self._translate(["合格", text], ["合格"], answers={text: text})
        self.assertEqual(
            count_untranslated_in_output("excel", results[0]["output_path"], source_path=results[0]["source_path"], target_lang="en", source_lang="zh"), 1
        )
        self._check(results[0], swapped=False)
        self.assertTrue(self._resumable(results[0]))
        self._check(results[1], swapped=True)  # 另一份没翻完不连累这份

    def test_cells_confirmed_as_correct_unchanged_count_as_translated(self) -> None:
        """「DCF」「PVC」这样的缩写，模型复查认可原样保留：那一格留着原文也是翻完了。没拿到译文的不算。"""
        text = "水泵运行正常"
        for record, swapped in (
            (lambda stats: stats.record_review_accepted(text, "缩写"), True),
            (lambda stats: stats.record_review_accepted(text, "复查说要译", overruled=True), False),
            (lambda stats: stats.record_untranslated([text], "超时"), False),
        ):
            with self.subTest(swapped=swapped):
                (result,) = self._translate(["合格", text], answers={text: text}, record=record)
                self._check(result, swapped=swapped)
                cell = openpyxl.load_workbook(result["output_path"]).worksheets[0]["A2"]
                self.assertEqual((cell.value, cell.fill.fill_type), (text, None if swapped else "solid"))  # 认可的不标需复核

    def test_a_mixed_cell_that_got_no_usable_answer_is_not_finished(self) -> None:
        """原文下面已经有一段外文的格子单独请求；没拿到能用的结果就留原文，不能当成已有双语。"""
        (result,) = self._translate(["合格", "水泵运行正常\nThe pump is running normally"])
        self._check(result, swapped=False)

    def test_an_unchanged_answer_from_the_memory_library_counts_as_translated(self) -> None:
        text = "水泵运行正常"
        (result,) = self._translate(["合格", text], memory={text: text})
        self._check(result, swapped=True)

    def test_a_later_file_that_cannot_be_written_does_not_stop_the_earlier_one(self) -> None:
        def fail(_runner, name: str) -> None:
            if name == "1":
                raise OSError("disk full")

        first, second = self._translate(["合格"], ["合格"], during_write=fail)
        self.assertFalse(second["success"])
        self._check(first, swapped=True)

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

    def test_stopping_while_finished_files_are_checked_swaps_nothing(self) -> None:
        check = TaskRunner._collect_embedded_texts

        def stop(runner, *args, **kwargs):
            if kwargs.get("checking") is not None and "1" in Path(args[0]).stem[:1]:
                runner._stop_event.set()
            return check(runner, *args, **kwargs)

        with patch.object(TaskRunner, "_swap_in_output") as swap, patch.object(TaskRunner, "_collect_embedded_texts", stop):
            self.assertRaises(AssertionError, self._translate, ["合格"], ["合格"])  # 停止的任务没有「完成」消息
        swap.assert_not_called()

    def test_an_unchanged_answer_kept_from_the_last_run_counts_as_translated(self) -> None:
        text = "水泵运行正常"

        def resume(_flow, job) -> None:
            job.resumed[text] = text

        with patch("core.translation_core.task_flow.TaskCoreFlow._resume", resume):
            (result,) = self._translate(["合格", text])
        self._check(result, swapped=True)

    def test_bilingual_cells_that_could_not_be_translated_whole_are_unfinished(self) -> None:
        """仅译文时，原来就是双语的格子整格再翻；没翻成的成品看着像翻过了，要另外记着。"""
        runner = TaskRunner([], _settings())
        runner._rate = MagicMock()

        def fail(texts, *_args, stats, **_kwargs):
            stats.record_untranslated(texts[:1], "超时")
            stats.quality_reset_reasons[texts[1]] = "数字对不上"
            return {text: text for text in texts}

        texts = ["合格\nPassed", "不合格\nFailed 3", "苹果\nApple"]
        options = dict.fromkeys(("engine", "target_lang", "system_prompt", "batch_size", "concurrency", "source_lang", "shared_scheduler", "error_callback"))
        with patch.object(task_runner, "translate_texts", fail):
            runner._translate_kept_bilingual(texts, api_translations={}, batch_stats=TranslationBatchRunStats(), **options)
        self.assertEqual(runner._unanswered, set(texts[:2]))

    def test_cells_already_in_the_target_language_do_not_count_as_unfinished(self) -> None:
        (result,) = self._translate(["合格", "Total amount", "不合格"], auto=True)
        self._check(result, swapped=True)

    def _with_formula(self, build, **kwargs) -> FileItem:
        path = self.root / "drawn.xlsx"
        build(path, **kwargs)
        # 直接改分表的 XML 加公式：用 openpyxl 再存一次会丢掉文本框。
        with zipfile.ZipFile(path) as package:
            items = {name: package.read(name) for name in package.namelist()}
        if chart := items.get("xl/charts/chart1.xml"):
            # 图表里有一处译好，续译就整张跳过；去掉和单元格同文的字，才造得出整张没译的图表。
            chart = re.sub(rb"<c:cat>.*?</c:cat>", b"", chart, flags=re.S)
            items["xl/charts/chart1.xml"] = chart.replace(">产品<".encode(), ">品名<".encode()).replace(">销售额<".encode(), ">营业额<".encode())
        part = "xl/worksheets/sheet1.xml"
        rows = f'<row r="9"><c r="A9" t="inlineStr"><is><t>合格</t></is></c><c r="C9"><f>{escape(FORMULA[1:])}</f></c></row></sheetData>'
        items[part] = re.sub(rb"<dimension [^>]*/>", b"", items[part]).replace(b"</sheetData>", rows.encode())
        with zipfile.ZipFile(path, "w") as package:
            for name, data in items.items():
                package.writestr(name, data)
        return FileItem(path=path, name=path.stem, size_kb=1.0)

    def _sheets(self, sheets: dict[str, list[str]], answers: dict[str, str] | None = None, *, sheet_names=None) -> dict:
        """每张分表一列文字，C1 都是同一条公式。"""
        book = openpyxl.Workbook()
        book.remove(book.active)
        for name, column in sheets.items():
            sheet = book.create_sheet(name)
            for text in column:
                sheet.append([text])
            sheet["C1"] = FORMULA
        path = self.root / "sheets.xlsx"
        book.save(path)
        return self._run([FileItem(path=path, name=path.stem, size_kb=1.0)], {**ENGLISH, **(answers or {})}, sheet_names=sheet_names)[0]

    def _formulas(self, result: dict) -> dict[str, str]:
        return {sheet.title: sheet["C1"].value for sheet in openpyxl.load_workbook(result["output_path"])}

    def test_an_untranslated_cell_in_a_sheet_the_file_itself_names_like_a_copy(self) -> None:
        text = "水泵运行正常"
        result = self._sheets({"数据": ["合格"], "数据_原文": ["合格", text]}, {text: text})
        self.assertEqual(self._formulas(result), {"数据": FORMULA, "数据_原文": FORMULA})
        self.assertEqual([i["severity"] for i in result["review_items"] if str(i["category"]).startswith("formula_text")], ["needs_review"] * 2)
        self.assertTrue(self._resumable(result))

    def test_a_translated_sheet_name_that_looks_like_a_copy(self) -> None:
        text = "水泵运行正常"
        result = self._sheets({"数据": ["合格"], "备注": ["合格", text]}, {text: text}, sheet_names={"数据": "Data", "备注": "Data_原文"})
        self.assertEqual(self._formulas(result), dict.fromkeys(("Data", "Data_原文", "数据_原文", "备注_原文"), FORMULA))

    def test_translating_our_own_output_again_swaps_nothing(self) -> None:
        first = self._sheets({"数据": ["合格"]})
        swapped = '=COUNTIF(A:A,"合格\nPassed")'
        self.assertEqual(self._formulas(first), {"数据": swapped, "数据_原文": FORMULA})
        again = Path(first["output_path"]).rename(self.root / "again.xlsx")
        (second,) = self._run([FileItem(path=again, name="again", size_kb=1.0)], ENGLISH)
        self.assertEqual(self._formulas(second), {"数据": swapped, "数据_原文": FORMULA})

    def test_a_defined_name_still_means_the_same_cells_when_sheets_are_renamed(self) -> None:
        """写单元格时分表还是原名，全部写完才改名：名称指的始终是原来那张。"""
        book = openpyxl.Workbook()
        book.active.title = "数据"
        for text in ("合格", "不合格"):
            book.active.append([text])
        book.create_sheet("备注")["C1"] = '=COUNTIF(状态列,"合格")'
        book.defined_names["状态列"] = DefinedName("状态列", attr_text="数据!$A$1:$A$2")
        path = self.root / "named.xlsx"
        book.save(path)
        (result,) = self._run([FileItem(path=path, name="named", size_kb=1.0)], ENGLISH, sheet_names={"数据": "Data", "备注": "List"})
        written = openpyxl.load_workbook(result["output_path"])
        self.assertEqual(written["List"]["C1"].value, '=COUNTIF(状态列,"合格\nPassed")')
        self.assertEqual(written.defined_names["状态列"].attr_text.replace("'", ""), "Data!$A$1:$A$2")

    def test_fixed_values_wait_until_everything_is_translated(self) -> None:
        """翻完才改成原来的数；没翻完时公式不动，还能接着翻。"""
        text, formula = "水泵运行正常", "=LEN(A1)"
        for answer, expected in ((text, formula), (ENGLISH[text], 2)):
            with self.subTest(answer=answer):
                path = self.root / f"{expected}.xlsx"
                book = openpyxl.Workbook()
                for value in ("合格", text):
                    book.active.append([value])
                book.active["C1"], book.active["C2"] = formula, "=C1*3"
                book.save(path)
                _save_results(path, C1="2", C2="6")
                (result,) = self._run([FileItem(path=path, name=path.stem, size_kb=1.0)], {**ENGLISH, text: answer})
                sheet = openpyxl.load_workbook(result["output_path"]).worksheets[0]
                self.assertEqual((sheet["C1"].value, sheet["C2"].value), (expected, "=C1*3"))
                self.assertEqual(self._resumable(result), answer == text)
                fixed = [item for item in result["review_items"] if item["category"] == "formula_value_fixed"]
                self.assertEqual([item["worksheet"] for item in fixed], ["Sheet"] if expected == 2 else [])
                self.assertEqual(result["review_count"], len([item for item in result["review_items"] if item.get("severity") != "info"]))

    def test_kept_copies_of_renamed_and_long_sheet_names_do_not_stop_the_swap(self) -> None:
        long = "很" * 31
        result = self._sheets({"数据": ["合格"], long: ["合格"]}, sheet_names={"数据": "Data", long: "Long"})
        formulas = self._formulas(result)
        self.assertEqual(list(formulas), ["Data", "Long", "数据_原文", long[:29] + "_2"])
        self.assertEqual(list(formulas.values()), ['=COUNTIF(A:A,"合格\nPassed")'] * 2 + [FORMULA] * 2)

    def test_an_xls_whose_chart_sheet_is_missing_from_the_names_read_back(self) -> None:
        """xlrd 不列图表页，名单比成品短：末尾自己的分表会被错当成后面加的副本。"""
        text = "水泵运行正常"
        for second, names in (("数据_原文", None), ("备注", {"图": "Chart", "数据": "Data", "备注": "Data_原文"}), ("备注", None)):
            for charts, answer, swapped in ((1, text, False), (0, ENGLISH[text], second == "备注" and names is None)):
                with self.subTest(second=second, charts=charts):
                    converted = self.root / "converted.xlsx"
                    book = openpyxl.Workbook()
                    book.active.title = "图"
                    for name, column in (("数据", ["合格"]), (second, [text])):
                        sheet = book.create_sheet(name)
                        for value in column:
                            sheet.append([value])
                        sheet["C1"] = FORMULA
                    book.save(converted)
                    source = self.root / "old.xls"
                    source.write_bytes(b"xls")
                    listed = ["图", "数据", second][charts:]
                    sheets = [SimpleNamespace(name=name, nrows=0) for name in listed]
                    old = SimpleNamespace(_all_sheets_count=3, sheet_names=lambda listed=listed: listed, sheets=lambda sheets=sheets: sheets, release_resources=lambda: None)
                    with (
                        patch("core.xls_converter._open_xls_with_xlrd", return_value=old),
                        patch("core.xls_converter.convert_xls_cached", lambda *_args, **_kwargs: (converted, "libreoffice_conversion")),
                    ):
                        (result,) = self._run([FileItem(path=source, name="old", size_kb=1.0)], {**ENGLISH, text: answer}, sheet_names=names, keep_original_sheets=False)
                    self.assertEqual(any("Passed" in str(f) for f in self._formulas(result).values()), swapped)

    def test_reading_xls_sheet_names_lets_go_of_the_file(self) -> None:
        for total in (1, 2):  # 2：有一张 xlrd 不列出的表，抛错时也要放开
            book = MagicMock(_all_sheets_count=total)
            book.sheet_names.return_value = ["数据"]
            with self.subTest(total=total), patch("core.xls_converter._open_xls_with_xlrd", return_value=book):
                if total == 1:
                    self.assertEqual(xls_sheet_names(self.root / "old.xls"), ["数据"])
                else:
                    self.assertRaises(ValueError, xls_sheet_names, self.root / "old.xls")
                book.release_resources.assert_called_once()

    def _formula_in(self, result: dict) -> str:
        with zipfile.ZipFile(result["output_path"]) as package:
            sheet = etree.fromstring(package.read("xl/worksheets/sheet1.xml"))
        return "".join(sheet.xpath("//*[local-name()='c'][@r='C9']/*[local-name()='f']/text()"))

    def _drawn(self, build, kept: str = "", **kwargs) -> dict:
        """单元格都翻好；``kept`` 这一段模型原样返回。"""
        (result,) = self._run([self._with_formula(build, **kwargs)], {**ENGLISH, kept: kept})
        cells = count_untranslated_in_output("excel", result["output_path"], source_path=result["source_path"], target_lang="en", source_lang="zh")
        self.assertEqual(cells, 0)
        return result

    def _check_kept(self, result: dict) -> None:
        self.assertEqual(self._formula_in(result), FORMULA[1:])
        self.assertTrue(self._resumable(result))

    def test_a_text_box_sent_back_unchanged(self) -> None:
        self._check_kept(self._drawn(build_workbook, "红色表示待施工区域", threaded=False))

    def test_a_comment_sent_back_unchanged(self) -> None:
        self._check_kept(self._drawn(build_workbook, "这里要核对", threaded=False))

    def test_a_chart_sent_back_unchanged(self) -> None:
        self.assertIn("Passed", self._formula_in(self._drawn(excel_with_chart, series_ref=False)))
        answers = {text: text for text in ("各产品销售额", "品名", "营业额", "目标值", "金额（万元）")}
        with patch.dict(ENGLISH, answers):
            self._check_kept(self._drawn(excel_with_chart, series_ref=False))

    def test_text_boxes_and_comments_translated(self) -> None:
        self.assertIn("Passed", self._formula_in(self._drawn(build_workbook, threaded=False)))

    def test_text_boxes_or_charts_that_cannot_be_read_back(self) -> None:
        for module, name in ((task_runner, "collect_embedded_units"), (task_runner.xlsx_charts, "collect_chart_units")):
            real = getattr(module, name)

            def read(path, *args, real=real, **kwargs):
                if Path(path).stem != "drawn":  # 成品
                    raise OSError("unreadable")
                return real(path, *args, **kwargs)

            with self.subTest(name), patch.object(module, name, read):
                self._check_kept(self._drawn(build_workbook, threaded=False))

    def test_a_sheet_name_kept_or_sent_back_unchanged(self) -> None:
        """分表名没译不算没翻完：缩写照抄、公式引用着而有意保留都很常见。"""
        for names in ({"表1": "Table 1"}, {}):
            with self.subTest(names):
                (result,) = self._run([self._with_formula(build_workbook, threaded=False)], ENGLISH, sheet_names=names)
                self.assertIn("Passed", self._formula_in(result))

    def test_sheet_names_kept_because_of_indirect(self) -> None:
        book = openpyxl.Workbook()
        book.active.title = "汇总"
        book.create_sheet("数据")["A1"] = "合格"
        for cell, formula in (("A1", "=LEN(数据!A1)"), ("A2", '=INDIRECT("数据!A1")')):
            book["汇总"][cell] = formula
        path = self.root / "indirect.xlsx"
        book.save(path)
        _save_results(path, A1="2", A2="合格")
        (result,) = self._run([FileItem(path=path, name="indirect", size_kb=1.0)], ENGLISH, sheet_names={"汇总": "Summary", "数据": "Data"})
        written = openpyxl.load_workbook(result["output_path"])
        self.assertEqual((written.sheetnames[:2], written["汇总"]["A1"].value), (["汇总", "数据"], 2))
