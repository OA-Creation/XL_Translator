"""工作表登记的数据范围（``<dimension ref>``）写错时，仍按实际有的单元格读。

有些软件流式导出的报表固定写 ``<dimension ref="A1"/>``。openpyxl 的只读模式照着它
截断，3×3 的表只读到 1 格：其余格子保持原文，任务却显示完成。
"""
from __future__ import annotations

import io
import os
import re
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from lxml import etree
from openpyxl import Workbook
from openpyxl.styles import Font

from core import (
    excel_coverage,
    file_scanner,
    post_write_check,
    residual_replay,
    sheet_regions,
    tm_import_parse,
    xlsx_patcher,
)
from core.api_config_check import ApiConfigCheckResult
from core.file_scanner import FileItem
from core.openpyxl_compat import load_workbook
from core.task_runner import DoneMsg, TaskRunner
from settings import AppSettings, EngineSettings
from tests.output_mode_pins import pin_task_folder
from tests.rate_pins import pinned_surface_rate

_TEXTS = [["项目名称", "施工部位", "备注说明"], ["混凝土浇筑", "一层楼板", "加强养护"], ["钢筋绑扎", "二层墙柱", "按图施工"]]
_ALL = [text for row in _TEXTS for text in row]
# 写大、写小、缺失、只有一格、写坏了
_REFS = ["A1:C3", "A1:J40", "A1:B2", None, "A1", "B2", "junk"]


def _set_dimension(path: Path, ref: str | None) -> None:
    source = io.BytesIO(path.read_bytes())
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename.startswith("xl/worksheets/sheet"):
                element = b"" if ref is None else f'<dimension ref="{ref}"/>'.encode()
                data, count = re.subn(rb"<dimension [^>]*/>", element, data)
                assert count == 1
            dst.writestr(info, data)


def _make(path: Path, ref: str | None) -> Path:
    wb = Workbook()
    for row in _TEXTS:
        wb.active.append(row)
    wb.active["A1"].font = Font(bold=True)
    wb.save(path)
    _set_dimension(path, ref)
    return path


class _Engine:
    engine_name = "excel-dimension-test/mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: f"Item {_ALL.index(text) + 1}" for text in texts}

    def chat(self, system: str, user: str) -> str:
        raise NotImplementedError


def _translate(source: Path, root: Path) -> Path:
    settings = AppSettings(
        engine=EngineSettings(
            mode="cloud",
            cloud_provider="custom_openai",
            cloud_model="excel-dimension-test",
            cloud_base_url="https://example.invalid/v1",
        ),
        source_lang="zh",
        target_lang="en",
        excel_domain_preset="无",
        excel_smart_context=False,
    )
    runner = TaskRunner(
        [FileItem(path=source, name=source.stem, size_kb=1.0)], pin_task_folder(settings), source_root=root
    )
    with ExitStack() as stack:
        for target, value in (
            ("TaskLogger", MagicMock(task_id="excel-dimension-test")),
            ("check_translation_api_config", ApiConfigCheckResult(ok=True)),
            ("build_engine", _Engine()),
            ("get_system_prompt", "system"),
            ("resolve_effective_model_config", object()),
        ):
            stack.enter_context(patch(f"core.task_runner.{target}", return_value=value))
        stack.enter_context(
            patch("core.task_runner.resolve_surface_rate", side_effect=pinned_surface_rate(batch_items=20, concurrency=1))
        )
        stack.enter_context(patch("core.task_runner.tm_manager.lookup_batch", return_value={}))
        stack.enter_context(patch("core.task_runner.tm_manager.insert_batch", return_value=0))
        runner._run()
    [done] = [m for m in list(runner._queue.queue) if isinstance(m, DoneMsg)]
    return Path(done.file_results[0]["output_path"])


class ExcelWrongDimension(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {"TRANSLATOR_APP_DATA_DIR": str(self.root / "appdata")})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_every_reader_sees_every_cell(self) -> None:
        for index, ref in enumerate(_REFS):
            with self.subTest(ref=ref):
                path = _make(self.root / f"d{index}.xlsx", ref)
                texts, _sheets = TaskRunner._collect_texts(path, path.stem, target_lang="en")
                self.assertCountEqual(texts, _ALL)
                self.assertEqual(file_scanner._build_xlsx_scan_facts(path)["text_cell_count"], 9)
                facts = file_scanner._build_xlsx_parse_facts(path)
                self.assertEqual(facts["text_cell_count"], 9)
                plan = excel_coverage.build_excel_coverage_plan(path, target_lang="en")
                self.assertCountEqual([unit.source_text for unit in plan.units], _ALL)
                leftover = post_write_check.excel_cells_still_source(path, {t: "x" for t in _ALL})
                self.assertEqual(len(leftover), 9)
                [(_name, grid)] = sheet_regions.read_workbook_grids(path)
                self.assertEqual(len(grid.cells), 9)
                self.assertEqual(residual_replay._pair_xlsx(path, source_lang="zh", target_lang="en"), [])
                table = tm_import_parse.read_table(path.name, path.read_bytes())
                self.assertEqual(table.rows, _TEXTS)

    def test_task_translates_every_cell(self) -> None:
        docs = self.root / "docs"
        docs.mkdir()
        output = _translate(_make(docs / "导出报表.xlsx", "A1"), docs)
        book = load_workbook(output, read_only=True)
        values = [str(v) for row in book.worksheets[0].iter_rows(values_only=True) for v in row]
        book.close()
        self.assertEqual(len(values), 9)
        for number, (source, value) in enumerate(zip(_ALL, values), start=1):
            self.assertIn(source, value)
            self.assertIn(f"Item {number}", value)

    def test_writer_extent_covers_real_cells(self) -> None:
        for index, ref in enumerate(_REFS):
            with self.subTest(ref=ref):
                path = _make(self.root / f"e{index}.xlsx", ref)
                with zipfile.ZipFile(path) as archive:
                    root = etree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
                rows, cols = xlsx_patcher._compute_sheet_extent(root)
                self.assertGreaterEqual(rows, 3)
                self.assertGreaterEqual(cols, 3)

    def test_uneven_and_unordered_rows(self) -> None:
        wb = Workbook()
        ws = wb.active
        ws["A1"], ws["B1"], ws["C1"], ws["A3"] = "甲", "乙", "丙", "丁"
        path = self.root / "uneven.xlsx"
        wb.save(path)
        _set_dimension(path, "A1")
        # 一行里的格子没按列排好时，靠前的大列号不能丢。
        with zipfile.ZipFile(path) as src:
            parts = [(info, src.read(info.filename)) for info in src.infolist()]
        with zipfile.ZipFile(path, "w") as dst:
            for info, data in parts:
                if info.filename.startswith("xl/worksheets/sheet"):
                    data = re.sub(rb'(<c r="A1".*?</c>)(<c r="B1".*?</c>)(<c r="C1".*?</c>)', rb"\3\1\2", data)
                dst.writestr(info, data)
        book = load_workbook(path, read_only=True)
        rows = [[v for v in row] for row in book.active.iter_rows(values_only=True)]
        book.close()
        self.assertEqual(rows, [["甲", "乙", "丙"], [], ["丁"]])
        # 导入表格时补回等宽。
        self.assertEqual(
            tm_import_parse.read_table(path.name, path.read_bytes()).rows,
            [["甲", "乙", "丙"], ["", "", ""], ["丁", "", ""]],
        )


if __name__ == "__main__":
    unittest.main()
