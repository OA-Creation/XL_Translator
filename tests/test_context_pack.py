"""上下文包（翻译升级工作包 3a，细则第六节）。

验收清单（细则 6.1–6.5）：
- 每批带位置；Excel 把握高的表明说表头和行，把握中只说附近的格子，把握低只带位置；
- 一条文字出现多处时只带各处都成立的上下文（表头各处一样才带，行标题不带）；
- 前后文最多 3 条、2 条，合计有上限，超了按「后文、前文、表头、位置」依次减；
- 档位 1 不带前后文；档位 0 什么都不带，请求和以前一字不差；
- 先翻骨架：标题、表头先发，全部回来后才发正文，正文批里带它们的已定译文；
- Word 超长段落拆成的几块互为前后文；
- Excel 复查带位置、表头（#423 留下的一项）；
- 带指代词的原文不自动存记忆库；
- 带前后文的批格式出错偏多时自动降一档。
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook
from openpyxl.styles import Font

from core.context_pack import (
    DOWNGRADE_MIN_BATCHES,
    LEVEL_FULL,
    LEVEL_NONE,
    LEVEL_PLACE,
    TOTAL_LIMIT,
    ContextEngine,
    ContextPack,
    clip_head,
    clip_tail,
    has_anaphora,
    split_skeleton,
)
from core.batch_tiers import BatchFeed, FixedSizer, WaveFeed
from core.call_ledger import folded_length
from core.numbered_batch import NumberedParseError
from core.prompt_cache import split_system
from core.prompt_v2 import CONTEXT_NOTE
from core.unit_order import build_excel_order, build_word_order
from core.word_document import extract_word_segments

ROOT = Path(__file__).resolve().parents[1]


def _equipment(path: Path, *, autofilter: bool = True) -> tuple[Path, list[str]]:
    """一张设备表：表名、加粗表头、四行数据；「同上」在备注列出现两次，「正常」在状态列出现两次。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "设备清单"
    ws["A1"] = "泵类设备一览"
    for col, head in enumerate(["设备", "状态", "备注"], start=1):
        ws.cell(3, col, head).font = Font(bold=True)
    rows = [
        ("离心泵 P-101", "正常", "已更换密封"),
        ("换热器 E-203", "合", "待检修"),
        ("冷却塔 C-1", "正常", "同上"),
        ("循环泵 P-102", "停", "同上"),
    ]
    for r, row in enumerate(rows, start=4):
        for c, value in enumerate(row, start=1):
            ws.cell(r, c, value)
    if autofilter:
        ws.auto_filter.ref = "A3:C7"
    wb.save(path)
    texts = ["泵类设备一览", "设备", "状态", "备注"] + [v for row in rows for v in row]
    return path, list(dict.fromkeys(texts))


def _excel_pack(tmp: Path, level: int = LEVEL_FULL, **kwargs) -> ContextPack:
    path, texts = _equipment(tmp / "t.xlsx", **kwargs)
    pack = ContextPack(level, skeleton_first=True)
    build_excel_order([(path, texts, ())], batch_items=20, batch_chars=2000, pack=pack)
    return pack


def _manual(path: Path) -> Path:
    doc = Document()
    doc.add_heading("3 设备安装", level=1)
    doc.add_heading("3.2 管道", level=2)
    doc.add_paragraph("管道安装前应清理内部杂物。")
    doc.add_paragraph("其坡度应符合设计要求。")
    doc.add_paragraph("焊接完成后进行压力试验。")
    table = doc.add_table(rows=3, cols=2)
    for (r, c), text in {
        (0, 0): "项目",
        (0, 1): "要求",
        (1, 0): "坡度",
        (1, 1): "不小于千分之三",
        (2, 0): "试验压力",
        (2, 1): "1.5 倍工作压力",
    }.items():
        table.cell(r, c).text = text
    for cell in table.rows[0].cells:
        for run in cell.paragraphs[0].runs:
            run.bold = True
    doc.add_heading("4 调试", level=1)
    doc.add_paragraph("同上")
    doc.add_paragraph("调试前检查全部阀门。")
    doc.add_paragraph("同上")
    doc.save(path)
    return path


def _word_pack(tmp: Path, level: int = LEVEL_FULL) -> ContextPack:
    path = _manual(tmp / "m.docx")
    segments = extract_word_segments(path, target_lang="en", source_lang="zh", include_headers_footers=True)
    locations: dict[str, list[tuple[str, str]]] = {}
    for segment in segments:
        locations.setdefault(segment.source, []).append((segment.location, segment.kind))
    pack = ContextPack(level, skeleton_first=True)
    build_word_order([(path, [s.source for s in segments], locations)], pack=pack)
    return pack


class ExcelTableContextTests(unittest.TestCase):
    def test_high_confidence_table_names_the_column_and_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _excel_pack(Path(tmp))
        block = pack.block(["已更换密封", "待检修"])
        self.assertIn("位置：工作表「设备清单」 > 表「泵类设备一览」", block)
        self.assertIn("本批所在的列：备注", block)
        self.assertIn("「已更换密封」 → 离心泵 P-101", block)
        self.assertIn("「待检修」 → 换热器 E-203", block)
        # 表格不带前后几格：表头比上一格有用。
        self.assertNotIn("前文", block)

    def test_a_batch_only_partly_in_the_column_names_it_per_item(self) -> None:
        # 一批里有的条不在这一列（表名、旁边另一张小表）：不能说「本批所在的列」，
        # 不然模型会把那几条也当成这一列的字（尺子 2026-12-03：「合」被当成备注列 → Conforme）。
        with tempfile.TemporaryDirectory() as tmp:
            pack = _excel_pack(Path(tmp))
        self.assertIsNone(pack.facts("泵类设备一览").header)
        block = pack.block(["已更换密封", "泵类设备一览"])
        self.assertNotIn("本批所在的列", block)
        self.assertIn("各条所在的列：「已更换密封」 → 备注", block)

    def test_repeated_text_keeps_the_shared_header_but_no_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _excel_pack(Path(tmp))
        self.assertEqual(pack.facts("同上").count, 2)
        block = pack.block(["同上"])
        self.assertIn("本批所在的列：备注", block)
        self.assertNotIn("所在的行", block)

    def test_medium_confidence_only_mentions_nearby_cells(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _excel_pack(Path(tmp), autofilter=False)
            facts = pack.facts("待检修")
        if facts.header:  # 没有筛选时仍被认作把握高，就不是这条要测的情形
            self.skipTest("table detected with high confidence")
        block = pack.block(["待检修"])
        self.assertNotIn("本批所在的列", block)
        if facts.near_top or facts.near_left:
            self.assertIn("仅供参考，可能和这一条无关", block)

    def test_known_translations_of_headers_ride_along(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _excel_pack(Path(tmp))
        pack.learn({"备注": "Remarks"})
        self.assertIn("本批所在的列：备注（已定译文：Remarks）", pack.block(["待检修"]))

    def test_headers_and_titles_are_the_skeleton(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _excel_pack(Path(tmp))
        self.assertTrue(all(pack.is_skeleton(t) for t in ("泵类设备一览", "设备", "状态", "备注")))
        self.assertFalse(pack.is_skeleton("待检修"))

    def test_review_contexts_carry_place_and_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _excel_pack(Path(tmp))
        contexts = pack.review_contexts(["待检修", "同上"])
        self.assertIn("所在的列：备注", contexts["待检修"])
        self.assertIn("所在的行：换热器 E-203", contexts["待检修"])
        self.assertNotIn("所在的行", contexts["同上"])


class WordContextTests(unittest.TestCase):
    def test_paragraph_gets_heading_path_and_neighbours(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _word_pack(Path(tmp))
        block = pack.block(["其坡度应符合设计要求。"])
        self.assertIn("位置：3 设备安装 > 3.2 管道", block)
        self.assertIn("前文：", block)
        self.assertIn("「管道安装前应清理内部杂物。」", block)
        self.assertIn("后文：「焊接完成后进行压力试验。」", block)

    def test_a_heading_is_placed_under_its_parent_and_sees_what_follows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _word_pack(Path(tmp))
        block = pack.block(["3.2 管道"])
        self.assertIn("位置：3 设备安装\n", block)
        self.assertIn("后文：「管道安装前应清理内部杂物。」「其坡度应符合设计要求。」", block)

    def test_bold_first_row_is_the_table_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _word_pack(Path(tmp))
        block = pack.block(["不小于千分之三", "1.5 倍工作压力"])
        self.assertIn("本批所在的列：要求", block)
        self.assertIn("「不小于千分之三」 → 坡度", block)
        self.assertTrue(pack.is_skeleton("要求"))
        self.assertTrue(pack.is_skeleton("3.2 管道"))

    def test_text_repeated_in_two_places_is_flagged_and_loses_the_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _word_pack(Path(tmp))
        facts = pack.facts("同上")
        self.assertEqual(facts.count, 2)
        block = pack.block(["同上"])
        self.assertIn("出现不止一处", block)
        self.assertIn("位置：4 调试", block)  # 两处都在「4 调试」下

    def test_parts_of_a_long_paragraph_are_each_others_context(self) -> None:
        pack = ContextPack(LEVEL_FULL)
        pack.alias_parts("甲句。乙句。丙句。", ["甲句。", "乙句。", "丙句。"])
        block = pack.block(["乙句。"])
        self.assertIn("前文：「甲句。」（同一段的前一部分）", block)
        self.assertIn("后文：「丙句。」（同一段的后一部分）", block)


class LevelAndLimitTests(unittest.TestCase):
    def test_level_one_has_no_neighbours_and_level_zero_has_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            place_only = _word_pack(Path(tmp), LEVEL_PLACE)
            nothing = _word_pack(Path(tmp), LEVEL_NONE)
        block = place_only.block(["其坡度应符合设计要求。"])
        self.assertIn("位置：", block)
        self.assertNotIn("前文", block)
        self.assertEqual(nothing.block(["其坡度应符合设计要求。"]), "")

    def test_total_stays_under_the_cap_and_drops_the_far_end_first(self) -> None:
        pack = ContextPack(LEVEL_FULL)

        class _Order:
            def __init__(self, texts):
                from core.unit_order import UnitOrder

                self.inner = UnitOrder()
                for text in texts:
                    self.inner.add(text, file=0, block=(0, "body", ()), parent=(0,), kind="paragraph")

        long_texts = [f"第{i}段" + "很长的说明文字" * 40 for i in range(8)]
        order = _Order(long_texts).inner
        for text in long_texts:
            pack.note(text, place=("第一章",))
        pack.attach_order(order)
        block = pack.block([long_texts[4]])
        body = folded_length(long_texts[4])
        limit = min(TOTAL_LIMIT, max(300, body // 2))
        lines = block.split("\n")[1:]
        self.assertLessEqual(sum(folded_length(line) for line in lines), limit)
        self.assertIn("位置：第一章", block)
        # 前文离得最近的一条留着（结尾一头）。
        self.assertIn(clip_tail(long_texts[3], 120), block)

    def test_clipping_keeps_the_end_near_the_batch(self) -> None:
        self.assertTrue(clip_tail("开头" + "中" * 300 + "结尾", 20).endswith("结尾"))
        self.assertTrue(clip_head("开头" + "中" * 300 + "结尾", 20).startswith("开头"))

    def test_a_task_starts_at_the_full_level(self) -> None:
        self.assertEqual(ContextPack().level, LEVEL_FULL)


class AnaphoraTests(unittest.TestCase):
    def test_words_that_point_elsewhere(self) -> None:
        for text in ("同上", "该设备应接地。", "上述条款无效。", "其坡度应符合要求。", "See the above table.",
                     "It shall be tested.", "Ledit contrat prend effet.", "Ce document est confidentiel."):
            self.assertTrue(has_anaphora(text), text)

    def test_ordinary_words_are_not_flagged(self) -> None:
        for text in ("其他费用", "应该按时付款。", "因此延期交付。", "设备基坑", "Pump P-101", "Item list",
                     "Contrat de vente"):
            self.assertFalse(has_anaphora(text), text)


class _RecordingEngine:
    engine_name = "Fake"

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []
        self.lock = threading.Lock()

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        with self.lock:
            self.calls.append((list(texts), system_prompt))
        return {text: f"EN {text}" for text in texts}


class EngineAndWaveTests(unittest.TestCase):
    def test_context_goes_into_the_batch_section_not_the_fixed_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = _excel_pack(Path(tmp))
        inner = _RecordingEngine()
        engine = pack.wrap(inner)
        self.assertIsInstance(engine, ContextEngine)
        engine.translate_batch(["待检修"], "en", "固定指令")
        stable, volatile = split_system(inner.calls[0][1])
        self.assertEqual(stable, "固定指令")
        self.assertIn("本批所在的列：备注", volatile)

    def test_level_zero_leaves_the_engine_alone(self) -> None:
        inner = _RecordingEngine()
        self.assertIs(ContextPack(LEVEL_NONE).wrap(inner), inner)

    def test_format_failures_drop_one_level(self) -> None:
        pack = ContextPack(LEVEL_FULL)
        pack.note("一", place=("章",))

        class _Broken(_RecordingEngine):
            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                raise NumberedParseError("bad")

        engine = pack.wrap(_Broken())
        for _ in range(DOWNGRADE_MIN_BATCHES):
            with self.assertRaises(NumberedParseError):
                engine.translate_batch(["一"], "en", "p")
        self.assertEqual(pack.level, LEVEL_PLACE)

    def test_wave_feed_holds_the_body_until_the_skeleton_is_back(self) -> None:
        def make(part):
            return BatchFeed(part, sizer=FixedSizer(1, 1000), size_of=len)

        gate = WaveFeed([make(["h1", "h2"]), make(["b1", "b2"])])
        self.assertEqual(gate.total, 4)
        self.assertEqual(gate.take(), (1, ["h1"], 1))
        self.assertEqual(gate.take(), (2, ["h2"], 1))
        self.assertIsNone(gate.take())
        gate.finish(1)
        self.assertIsNone(gate.take())
        gate.finish(2)
        self.assertEqual(gate.take(), (3, ["b1"], 1))
        self.assertEqual(gate.take(), (4, ["b2"], 1))
        self.assertTrue(gate.exhausted)
        self.assertTrue(gate.in_first_wave(2) and not gate.in_first_wave(3))
        # 单线程按顺序跑：每批回来后才取下一批，不会卡在第一波。
        in_order = WaveFeed([make(["h1"]), make(["b1", "b2"])])
        self.assertEqual([index for index, _batch, _tier in in_order], [1, 2, 3])

    def test_split_skeleton_needs_both_kinds(self) -> None:
        pack = ContextPack(LEVEL_FULL, skeleton_first=True)
        pack.note("标题", skeleton=True)
        pack.note("正文")
        self.assertEqual(split_skeleton(["正文", "标题"], pack), (["标题"], ["正文"]))
        self.assertEqual(split_skeleton(["标题"], pack), ([], ["标题"]))
        self.assertEqual(split_skeleton(["正文", "标题"], ContextPack(LEVEL_FULL, skeleton_first=False)),
                         ([], ["正文", "标题"]))

    def test_translate_texts_sends_the_skeleton_first_and_reuses_its_translation(self) -> None:
        from core.engine_dispatcher import translate_texts

        with tempfile.TemporaryDirectory() as tmp:
            path, texts = _equipment(Path(tmp) / "t.xlsx")
            pack = ContextPack(LEVEL_FULL, skeleton_first=True)
            order = build_excel_order([(path, texts, ())], batch_items=3, batch_chars=2000, pack=pack)
        inner = _RecordingEngine()
        result = translate_texts(
            order.sort(texts), inner, "en", "固定指令", batch_size=3, concurrency=4,
            unit_order=order, context_pack=pack, review=False,
        )
        self.assertEqual(set(result), set(texts))
        skeleton = {"泵类设备一览", "设备", "状态", "备注"}
        first_body = next(i for i, (batch, _p) in enumerate(inner.calls) if not set(batch) <= skeleton)
        self.assertTrue(all(set(batch) <= skeleton for batch, _p in inner.calls[:first_body]))
        self.assertTrue(all(not (set(batch) & skeleton) for batch, _p in inner.calls[first_body:]))
        remark_batch = next(prompt for batch, prompt in inner.calls if "待检修" in batch)
        self.assertIn("（已定译文：EN 备注）", remark_batch)

    def test_word_batching_also_waits_for_the_skeleton(self) -> None:
        from core.word_batching import translate_word_texts
        from settings import WordBatchSettings

        with tempfile.TemporaryDirectory() as tmp:
            pack = _word_pack(Path(tmp))
        texts = [text for text, _place in pack._order.entries()]
        inner = _RecordingEngine()
        result = translate_word_texts(
            texts, inner, "en", "固定指令", WordBatchSettings(), 4, unit_order=pack._order, context_pack=pack
        )
        self.assertEqual(set(result), set(texts))
        heads = {t for t in texts if pack.is_skeleton(t)}
        first_body = next(i for i, (batch, _p) in enumerate(inner.calls) if not set(batch) <= heads)
        self.assertTrue(all(not (set(batch) & heads) for batch, _p in inner.calls[first_body:]))
        body_prompt = next(prompt for batch, prompt in inner.calls if "其坡度应符合设计要求。" in batch)
        self.assertIn("3.2 管道（已定译文：EN 3.2 管道）", body_prompt)


class RunnerWiringTests(unittest.TestCase):
    """两个流程都建上下文包、交给分批、提示词带固定说明。"""

    def _excel_run(self):
        from core.file_scanner import FileItem
        from core.task_runner import TaskRunner
        from tests import test_excel_resume as excel_helpers
        from tests.test_unit_order import _make_bom

        calls: list[dict] = []

        def translate(texts, *args, **kwargs):
            calls.append({"texts": list(texts), "prompt": str(args[2]), **kwargs})
            return {text: f"EN {text}" for text in texts}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _make_bom(root / "bom.xlsx")
            settings = excel_helpers._settings(source_lang="zh", target_lang="en")
            with excel_helpers._pipeline_patches(translate_side_effect=translate):
                runner = TaskRunner([FileItem(path=path, name="bom", size_kb=1.0)], settings, source_root=root)
                runner._run()
        return calls

    def test_excel_runner_builds_the_pack_and_review_contexts(self) -> None:
        calls = self._excel_run()
        pack = calls[0]["context_pack"]
        self.assertIsInstance(pack, ContextPack)
        self.assertIn(CONTEXT_NOTE, calls[0]["prompt"])
        self.assertTrue(calls[0]["review_contexts"])

    def _word_run(self):
        from core.word_document import WordFileItem
        from core.word_task_runner import WordTaskRunner
        from settings import AppSettings
        from tests import test_word_resume as word_helpers
        from tests.test_unit_order import _make_contract

        calls: list[dict] = []

        def translate_word(texts, *args, **kwargs):
            calls.append({"texts": list(texts), "prompt": str(args[2]), **kwargs})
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

    def test_word_runner_builds_the_pack(self) -> None:
        calls = self._word_run()
        pack = calls[0]["context_pack"]
        self.assertIsInstance(pack, ContextPack)
        self.assertEqual(pack.level, LEVEL_FULL)
        self.assertIn(CONTEXT_NOTE, calls[0]["prompt"])
        self.assertIn("位置：第二章 设备", pack.block(["表后的说明段落。"]))

if __name__ == "__main__":
    unittest.main(verbosity=2)
