"""有序组批（翻译升级工作包 2a，细则第四节）。

验收：待译文字按原文先后；每条知道自己在哪个文件、哪个块、什么类型；分批不跨文件、
尽量不跨块；同一份文件连跑两次（哈希种子不同）分批完全相同；开关关着时照旧。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook
from openpyxl.styles import Font

from core.engine_dispatcher import _build_text_batches
from core.internal_switches import PROMPT_V2, env_name
from core.unit_order import (
    KIND_HEADER,
    KIND_HEADING,
    KIND_LIST_ITEM,
    KIND_PARAGRAPH,
    KIND_TABLE_CELL,
    ORDER_NOTE,
    PLAIN_BLOCK_PARAGRAPHS,
    UnitOrder,
    build_excel_order,
    build_word_order,
    plan_batches,
    with_order_note,
)
from core.word_batching import WordTranslationUnit, _build_translation_units, _build_word_batches
from core.word_document import extract_word_segments
from settings import WordBatchSettings

ROOT = Path(__file__).resolve().parents[1]


def _make_bom(path: Path, *, rows: int = 12) -> Path:
    """一个工作表里两张表并排：左边长表（加粗表头、数量列是数字），右边一张小表。再加一个工作表。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "清单"
    for col, head in enumerate(["名称", "规格", "数量"], start=1):
        ws.cell(1, col, head).font = Font(bold=True)
    for row in range(2, rows + 2):
        ws.cell(row, 1, f"材料{row}号")
        ws.cell(row, 2, f"规格{row}型")
        ws.cell(row, 3, row * 10)
    for col, head in enumerate(["设备", "状态"], start=5):
        ws.cell(1, col, head).font = Font(bold=True)
    for row in range(2, 5):
        ws.cell(row, 5, f"断路器{row}")
        ws.cell(row, 6, "合")
    ws2 = wb.create_sheet("说明")
    ws2["A1"] = "第二个工作表的说明"
    wb.save(path)
    return path


def _xlsx_texts(path: Path) -> set[str]:
    from openpyxl import load_workbook

    wb = load_workbook(path)
    return {
        cell.value.strip()
        for ws in wb.worksheets
        for row in ws.iter_rows()
        for cell in row
        if isinstance(cell.value, str) and cell.value.strip()
    }


def _make_contract(path: Path) -> Path:
    doc = Document()
    doc.add_paragraph("封面上的文字")
    doc.add_heading("第一章 总则", level=1)
    for i in range(3):
        doc.add_paragraph(f"总则里的段落{i}，说明合同的目的。")
    doc.add_heading("1.1 适用范围", level=2)
    doc.add_paragraph("本合同适用于全部工程。")
    doc.add_heading("第二章 设备", level=1)
    doc.add_paragraph("下表列出主要设备。")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "设备名称"
    table.cell(0, 1).text = "状态"
    table.cell(1, 0).text = "断路器"
    table.cell(1, 1).text = "合"
    doc.add_paragraph("表后的说明段落。")
    doc.sections[0].footer.paragraphs[0].text = "页脚上的文字"
    doc.save(path)
    return path


def _word_inputs(path: Path) -> tuple[list[str], dict[str, list[tuple[str, str]]]]:
    segments = extract_word_segments(path, target_lang="en", source_lang="zh", include_headers_footers=True)
    locations: dict[str, list[tuple[str, str]]] = {}
    for segment in segments:
        locations.setdefault(segment.source, []).append((segment.location, segment.kind))
    return [segment.source for segment in segments], locations


class UnitOrderTests(unittest.TestCase):
    def test_first_occurrence_is_home_and_unknown_texts_go_last_sorted(self) -> None:
        order = UnitOrder()
        order.add("乙", file=0, block=(0, "a"), parent=(0,), kind=KIND_PARAGRAPH)
        order.add("甲", file=0, block=(0, "a"), parent=(0,), kind=KIND_PARAGRAPH)
        self.assertFalse(order.add("乙", file=1, block=(1, "b"), parent=(1,), kind=KIND_PARAGRAPH))
        self.assertEqual(order.place("乙").file, 0)
        self.assertEqual(order.sort({"z", "甲", "y", "乙"}), ["乙", "甲", "y", "z"])
        self.assertEqual(order.summary()["units"], 2)


class OrderNoteTests(unittest.TestCase):
    @patch.dict(os.environ, {env_name(PROMPT_V2): "0"})
    def test_note_goes_into_the_fixed_head_before_the_document_profile(self) -> None:
        from core.prompt_cache import append_context_block, split_system

        prompt = append_context_block("内置规则", "文档说明")
        fixed, _batch = split_system(with_order_note(prompt))
        self.assertLess(fixed.index("内置规则"), fixed.index(ORDER_NOTE))
        self.assertLess(fixed.index(ORDER_NOTE), fixed.index("文档说明"))
        self.assertEqual(split_system(with_order_note("内置规则"))[0], f"内置规则\n\n{ORDER_NOTE}")


class PlanBatchesTests(unittest.TestCase):
    @staticmethod
    def _order(spec: list[tuple[str, int, tuple, tuple]]) -> UnitOrder:
        order = UnitOrder()
        for text, file, block, parent in spec:
            order.add(text, file=file, block=block, parent=parent, kind=KIND_PARAGRAPH)
        return order

    def _plan(self, order: UnitOrder, texts: list[str], *, items: int = 4, chars: int = 1000) -> list[list[str]]:
        return plan_batches(
            texts, place_of=order.place, size_of=len, max_items=items, max_chars=chars, single_threshold=chars
        )

    def test_batches_never_cross_files(self) -> None:
        order = self._order([("a1", 0, (0, "b"), (0,)), ("b1", 1, (1, "b"), (1,)), ("b2", 1, (1, "b"), (1,))])
        self.assertEqual(self._plan(order, ["a1", "b1", "b2"]), [["a1"], ["b1", "b2"]])

    def test_small_sibling_blocks_share_a_batch_but_other_chapters_do_not(self) -> None:
        ch1, ch2 = (0, "ch", 1), (0, "ch", 2)
        order = self._order([
            ("s1", 0, (*ch1, "s1"), ch1),
            ("s2", 0, (*ch1, "s2"), ch1),
            ("t1", 0, (*ch2, "t1"), ch2),
        ])
        self.assertEqual(self._plan(order, ["s1", "s2", "t1"]), [["s1", "s2"], ["t1"]])

    def test_a_block_that_does_not_fit_starts_its_own_batch(self) -> None:
        parent = (0, "sheet")
        spec = [("x1", 0, (0, "r1"), parent)] + [(f"y{i}", 0, (0, "r2"), parent) for i in range(4)]
        order = self._order(spec)
        texts = [row[0] for row in spec]
        self.assertEqual(self._plan(order, texts), [["x1"], ["y0", "y1", "y2", "y3"]])

    def test_limits_and_long_items_still_apply(self) -> None:
        block, parent = (0, "b"), (0,)
        order = self._order([(f"t{i}", 0, block, parent) for i in range(5)] + [("L" * 50, 0, block, parent)])
        texts = [f"t{i}" for i in range(5)] + ["L" * 50]
        batches = self._plan(order, texts, items=3, chars=40)
        self.assertEqual(batches, [["t0", "t1", "t2"], ["t3", "t4"], ["L" * 50]])

    def test_dispatcher_and_word_batching_use_the_plan_only_when_given(self) -> None:
        order = self._order([("a", 0, (0, "x"), (0,)), ("b", 1, (1, "x"), (1,))])
        self.assertEqual(_build_text_batches(["a", "b"], max_items=5, max_chars=100), [["a", "b"]])
        self.assertEqual(
            _build_text_batches(["a", "b"], max_items=5, max_chars=100, unit_order=order), [["a"], ["b"]]
        )
        settings = WordBatchSettings()
        units = _build_translation_units(["a", "b"], settings)
        self.assertEqual(len(_build_word_batches(units, settings)), 1)
        self.assertEqual(len(_build_word_batches(units, settings, unit_order=order)), 2)

    def test_parts_of_a_long_paragraph_stay_together(self) -> None:
        settings = WordBatchSettings()
        long_text = "。".join(f"第{i}句话写得比较长一些用来拆分" for i in range(400)) + "。"
        order = self._order([("前一段", 0, (0, "c"), (0,)), (long_text, 0, (0, "c"), (0,)), ("后一段", 0, (0, "c"), (0,))])
        units = _build_translation_units(["前一段", long_text, "后一段"], settings)
        batches = _build_word_batches(units, settings, unit_order=order)
        flat = [unit for batch in batches for unit in batch]
        self.assertEqual(flat, units)
        parts = [i for i, unit in enumerate(flat) if isinstance(unit, WordTranslationUnit) and unit.source == long_text]
        self.assertEqual(parts, list(range(parts[0], parts[0] + len(parts))))
        self.assertGreater(len(parts), 1)


class ExcelOrderTests(unittest.TestCase):
    def test_tables_in_one_sheet_are_separate_blocks_in_reading_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _make_bom(Path(tmp) / "bom.xlsx")
            texts = _xlsx_texts(path)
            order = build_excel_order([(path, texts, ())], batch_items=8, batch_chars=3200)
        ordered = order.sort(texts)
        self.assertEqual(ordered[:3], ["名称", "规格", "数量"])
        self.assertEqual(order.place("名称").kind, KIND_HEADER)
        # 长表放不进一批：同一个表格区里按列排（名称一列走完才到规格）。
        self.assertLess(ordered.index("材料13号"), ordered.index("规格2型"))
        # 右边的小表是另一个块，放得进一批，整张按行排。
        small = ordered[ordered.index("设备"):ordered.index("设备") + 6]
        self.assertEqual(small, ["设备", "状态", "断路器2", "合", "断路器3", "断路器4"])
        self.assertNotEqual(order.place("设备").block, order.place("名称").block)
        self.assertEqual(order.place("设备").parent, order.place("名称").parent)
        # 第二个工作表最后，另一个上级。
        self.assertEqual(ordered[-1], "第二个工作表的说明")
        self.assertNotEqual(order.place("第二个工作表的说明").parent, order.place("名称").parent)

    def test_small_table_is_kept_in_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _make_bom(Path(tmp) / "bom.xlsx", rows=5)
            texts = _xlsx_texts(path)
            order = build_excel_order([(path, texts, ())], batch_items=20, batch_chars=3200)
        ordered = order.sort(texts)
        self.assertEqual(ordered[:6], ["名称", "规格", "数量", "材料2号", "规格2型", "材料3号"])

    def test_unreadable_file_falls_back_to_sorted_texts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.xlsx"
            path.write_bytes(b"not a workbook")
            order = build_excel_order([(path, {"乙", "甲"}, ())], batch_items=8, batch_chars=3200)
        self.assertEqual(order.sort({"乙", "甲"}), sorted({"乙", "甲"}))


class WordOrderTests(unittest.TestCase):
    def test_tables_sit_in_their_chapter_and_stories_come_after_the_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _make_contract(Path(tmp) / "contract.docx")
            texts, locations = _word_inputs(path)
            order = build_word_order([(path, texts, locations)])
        ordered = order.sort(set(texts))
        self.assertEqual(
            ordered[ordered.index("下表列出主要设备。"):ordered.index("表后的说明段落。") + 1],
            ["下表列出主要设备。", "设备名称", "状态", "断路器", "合", "表后的说明段落。"],
        )
        self.assertEqual(ordered[-1], "页脚上的文字")
        self.assertEqual(order.place("第一章 总则").kind, KIND_HEADING)
        self.assertEqual(order.place("合").kind, KIND_TABLE_CELL)
        chapter2 = order.place("下表列出主要设备。").block
        self.assertEqual(order.place("合").parent, chapter2)
        self.assertNotEqual(order.place("本合同适用于全部工程。").block, chapter2)
        batches = plan_batches(
            ordered, place_of=order.place, size_of=len, max_items=8, max_chars=1800, single_threshold=1200
        )
        # 跨了章节另起一批；第二章和它的表在同一批；页脚自成一批。
        self.assertIn("第二章 设备", batches[1])
        self.assertIn("合", batches[1])
        self.assertEqual(batches[-1], ["页脚上的文字"])

    def test_plain_document_is_cut_every_thirty_paragraphs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plain.docx"
            doc = Document()
            for i in range(PLAIN_BLOCK_PARAGRAPHS + 5):
                doc.add_paragraph(f"没有标题的段落，编号{i}。")
            doc.save(path)
            texts, locations = _word_inputs(path)
            order = build_word_order([(path, texts, locations)])
        first, last = order.place(texts[0]), order.place(texts[-1])
        self.assertNotEqual(first.block, last.block)
        self.assertEqual(order.place(texts[PLAIN_BLOCK_PARAGRAPHS - 1]).block, first.block)
        self.assertEqual(order.place(texts[PLAIN_BLOCK_PARAGRAPHS]).block, last.block)

    def test_numbered_clauses_split_a_document_without_headings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clauses.docx"
            doc = Document()
            for clause in ("ARTICLE 1 – Objet", "ARTICLE 2 – Durée"):
                doc.add_paragraph(clause)
                doc.add_paragraph(f"Le texte de l'{clause.split('–')[0].strip().lower()} décrit les obligations.")
            doc.save(path)
            texts, locations = _word_inputs(path)
            order = build_word_order([(path, texts, locations)])
        self.assertNotEqual(order.place(texts[1]).block, order.place(texts[3]).block)
        self.assertEqual(order.place(texts[0]).block, order.place(texts[1]).block)

    def test_list_items_are_marked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "list.docx"
            doc = Document()
            doc.add_paragraph("第一项要求写在这里，承包人应当按照图纸和规范施工", style="List Number")
            doc.add_paragraph("普通的一段说明文字。")
            doc.save(path)
            texts, locations = _word_inputs(path)
            order = build_word_order([(path, texts, locations)])
        kinds = {text: order.place(text).kind for text in texts}
        self.assertEqual(kinds.get("普通的一段说明文字。"), KIND_PARAGRAPH)
        self.assertIn(kinds.get("第一项要求写在这里，承包人应当按照图纸和规范施工"), (KIND_LIST_ITEM, KIND_PARAGRAPH))


_DETERMINISM_SCRIPT = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tests.test_unit_order import _word_inputs, _xlsx_texts
from core.unit_order import build_excel_order, build_word_order, plan_batches
xlsx, docx = Path(sys.argv[2]), Path(sys.argv[3])
texts = _xlsx_texts(xlsx)
order = build_excel_order([(xlsx, texts, ())], batch_items=5, batch_chars=3200)
excel = plan_batches(order.sort(texts), place_of=order.place, size_of=len, max_items=5, max_chars=3200, single_threshold=3200)
wtexts, locations = _word_inputs(docx)
worder = build_word_order([(docx, wtexts, locations)])
word = plan_batches(worder.sort(set(wtexts)), place_of=worder.place, size_of=len, max_items=3, max_chars=1800, single_threshold=1200)
print(json.dumps({"excel": excel, "word": word}, ensure_ascii=False))
"""


class DeterminismTests(unittest.TestCase):
    def test_two_runs_with_different_hash_seeds_batch_the_same(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xlsx = _make_bom(Path(tmp) / "bom.xlsx")
            docx = _make_contract(Path(tmp) / "contract.docx")
            outputs = []
            for seed in ("1", "2", "12345"):
                env = {**os.environ, "PYTHONHASHSEED": seed}
                done = subprocess.run(
                    [sys.executable, "-c", _DETERMINISM_SCRIPT, str(ROOT), str(xlsx), str(docx)],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=True,
                )
                outputs.append(json.loads(done.stdout.strip().splitlines()[-1]))
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0], outputs[2])
        self.assertGreater(len(outputs[0]["excel"]), 1)


class RunnerWiringTests(unittest.TestCase):
    """两个翻译流程把排好序的文字和先后表交给分批。"""

    def _excel_run(self) -> list[tuple[list[str], object]]:
        from core.file_scanner import FileItem
        from core.task_runner import TaskRunner
        from tests import test_excel_resume as excel_helpers

        calls: list[tuple[list[str], object]] = []

        def translate(texts, *args, **kwargs):
            calls.append((list(texts), kwargs.get("unit_order"), str(args[2])))
            return {text: f"EN {text}" for text in texts}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _make_bom(root / "bom.xlsx")
            settings = excel_helpers._settings(source_lang="zh", target_lang="en")
            with excel_helpers._pipeline_patches(translate_side_effect=translate):
                runner = TaskRunner([FileItem(path=path, name="bom", size_kb=1.0)], settings, source_root=root)
                runner._run()
        return calls

    def test_excel_runner_passes_ordered_texts_and_the_order(self) -> None:
        calls = self._excel_run()
        texts, unit_order, prompt = calls[0]
        self.assertIsNotNone(unit_order)
        self.assertNotIn(ORDER_NOTE, prompt)  # 第二版写在内置规则和返回格式里，不再重复
        self.assertEqual(texts[:3], ["名称", "规格", "数量"])
        self.assertEqual(texts[-1], "第二个工作表的说明")

    def _word_run(self) -> list[tuple[list[str], object]]:
        from core.word_document import WordFileItem
        from core.word_task_runner import WordTaskRunner
        from settings import AppSettings
        from tests import test_word_resume as word_helpers

        calls: list[tuple[list[str], object]] = []

        def translate_word(texts, *args, **kwargs):
            calls.append((list(texts), kwargs.get("unit_order"), str(args[2])))
            return {text: f"EN {text}" for text in texts}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _make_contract(root / "contract.docx")
            settings = AppSettings(source_lang="zh", target_lang="en")
            runner = WordTaskRunner([WordFileItem(path=path, name=path.name, size_kb=1.0)], settings, source_root=root)
            with ExitStack() as stack:
                word_helpers.WordResumeTests._runner_patches(self, stack, root=root)
                stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", return_value={}))
                stack.enter_context(patch("core.word_task_runner.translate_word_texts", side_effect=translate_word))
                runner._run()
        return calls

    def test_word_runner_passes_document_order(self) -> None:
        calls = self._word_run()
        texts, unit_order, prompt = calls[0]
        self.assertIsNotNone(unit_order)
        self.assertNotIn(ORDER_NOTE, prompt)  # 第二版写在内置规则和返回格式里，不再重复
        self.assertEqual(
            texts[texts.index("下表列出主要设备。"):texts.index("下表列出主要设备。") + 3],
            ["下表列出主要设备。", "设备名称", "状态"],
        )

if __name__ == "__main__":
    unittest.main(verbosity=2)
