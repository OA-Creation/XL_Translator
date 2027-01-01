"""记忆库按需读取（细则 3.7，工作包 1.8）：只按整段用的普通自动词条留在库里，查到哪段原文再取。

质量证明：同一个库、同一批文字，按需读取和整表读入的每一个判断都相同——整段套用、
交给模型选的候选、句中扫描、生效范围、人名写法、手动词条数，以及最后送给模型的
提示词和写出的文件。
"""

from __future__ import annotations

import os
import random
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import tm_manager
from core.tm_terms import TermIndex, build_prompt_block, on_demand_enabled, whole_key
from core.tm_text import normalize_tm_text_for_compare
from engines.base_engine import TranslationEngine
from tests.output_mode_pins import pin_task_folder

WORDS = "混凝土 钢筋 模板 管道 阀门 电缆 桥架 风管 水泵 配电箱 甲 乙 FM 留 详 Door B".split()


class _TmCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for patcher in (
            patch.object(tm_manager, "DB_PATH", self.root / "tm.db"),
            patch.object(tm_manager, "BACKUPS_DIR", self.root / "backups"),
            # 测试库只有几百条：把「库小就整表读」的门槛降到 0，按需读取这条路一定走到。
            patch.object(tm_manager, "ON_DEMAND_MIN_ROWS", 0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        tm_manager.init_db()
        # 旧库会有同一原文重复的行（唯一索引建不起来时退成普通索引）：测试库也允许。
        conn = sqlite3.connect(str(tm_manager.DB_PATH))
        conn.execute("DROP INDEX IF EXISTS idx_hash_lang_note_scope")
        conn.execute(tm_manager._PLAIN_ENTRY_INDEX_SQL)
        conn.commit()
        conn.close()

    def _insert(self, rows: list[dict[str, object]]) -> None:
        conn = sqlite3.connect(str(tm_manager.DB_PATH))
        try:
            for row in rows:
                source = str(row["source_text"])
                pair = str(row.get("lang_pair", "zh-en"))
                conn.execute(
                    "INSERT INTO tm_entries (source_text, source_hash, target_text, lang_pair, word_type,"
                    " pinned, note, usage, scope) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        source,
                        # 旧库里有的行哈希和现在的算法对不上：按需读取不能靠哈希。
                        row.get("hash") or tm_manager._match_hash(source, pair),
                        row.get("target_text", f"T({source})"),
                        pair,
                        row.get("word_type", "auto"),
                        row.get("pinned", 0),
                        row.get("note", ""),
                        row.get("usage", ""),
                        row.get("scope", ""),
                    ],
                )
            conn.commit()
        finally:
            conn.close()


def _random_rows(rng: random.Random, count: int) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    variants = [
        {},
        {},
        {},
        {"usage": "segment"},
        {"note": "防火门的耐火等级"},
        {"word_type": "manual"},
        {"word_type": "import"},
        {"word_type": " Manual"},
        {"word_type": "reviewed"},
        {"word_type": "cleaning_locked"},
        {"word_type": "legacy-sentence"},
        {"pinned": 1},
        {"usage": "always"},
        {"usage": "scene"},
        {"usage": " Always "},
        {"usage": "bogus"},
        {"note": "   "},
        {"scope": "plan"},
        {"scope": "其他项目"},
        {"lang_pair": "fr-en"},
        {"lang_pair": "zh-fr"},
        {"target_text": "   "},
        {"hash": "legacy-hash"},
    ]
    shapes = [
        lambda s: s,
        lambda s: s,
        lambda s: s.replace("管道", "管道\n"),
        lambda s: s + " ",
        lambda s: " " + s,
        lambda s: s.replace("阀门", "阀门  "),
        lambda s: s.replace("电缆", "电\u200b缆"),
        lambda s: s.replace("风管", "风管\u00a0"),
        lambda s: s.replace("水泵", "水泵\t"),
        lambda s: s.replace("桥架", "桥架\u3000"),
    ]
    for index in range(count):
        if rng.random() < 0.3:
            text = rng.choice(WORDS)
        else:
            text = " ".join(rng.choice(WORDS) for _ in range(rng.randint(1, 4)))
        source = rng.choice(shapes)(text) or text
        row: dict[str, object] = {"source_text": source, **rng.choice(variants)}
        if rng.random() < 0.05:
            row["target_text"] = f"alt {index}"
        rows.append(row)
    return rows


def _index_view(index: TermIndex, texts: list[str], probes: list[str]) -> dict[str, object]:
    """一个词条表对外的全部判断（按需读取和整表读入要逐项相同）。"""
    text_pairs = {text: {"zh-en", "zh-fr"} if i % 3 == 0 else {"zh-en"} for i, text in enumerate(texts)}
    for has_profile in (False, True):
        resolution = index.resolve_whole(text_pairs, has_profile=has_profile)
    resolution = index.resolve_whole(text_pairs, has_profile=False)
    view: dict[str, object] = {
        "hits": resolution.hits,
        "entry_ids": resolution.entry_ids,
        "usage": resolution.usage_by_text,
        "scene": sorted(resolution.scene_texts),
        "has_entries": index.has_entries,
        "manual": index.manual_entry_count,
        "in_sentence": index.in_sentence_term_count,
        # 读进内存的词条本来就少了；手动维护和「始终采用」的（人名写法、统计都看它们）要一条不少。
        "fixed": [(e.id, e.source, e.target, e.usage) for e in index.entries if e.origin == "manual" or e.usage == "always"],
    }
    for text in [*texts, *probes]:
        view[f"whole:{text}"] = [(e.id, e.target, e.usage) for e in index.whole_rows(text)]
        view[f"whole-en:{text}"] = [e.id for e in index.whole_rows(text, ["zh-en"])]
        view[f"scope:{text}"] = whole_key(text) in index.out_of_scope_keys
        view[f"scan:{text}"] = index.scan(text)
        view[f"scan-noscene:{text}"] = index.scan(text, include_scene=False)
        view[f"has:{text}"] = index.has_sentence_term(text)
    view["prompt"] = build_prompt_block([index.scan(text) for text in [*texts, *probes]], "English")
    return view


class OnDemandIndexMatchesFullLoadTests(_TmCase):
    def _compare(self, seed: int, *, profile: str = "", file_paths=("D:/项目/plan_A.xlsx",)) -> None:
        rng = random.Random(seed)
        self._insert(_random_rows(rng, 500))
        texts = sorted({str(row["source_text"]) for row in _random_rows(rng, 200)})
        # 长段落拆出的片段、和词条只差空白的写法、任务里没有的文字：整段查找都要和整表读入一样。
        probes = [text[: max(1, len(text) // 2)] for text in texts[:40]]
        probes += [" ".join(text.split()) for text in texts[:40]] + ["完全不在库里的文字", "甲", "FM"]
        kwargs = {"lang_pairs": ["zh-en", "zh-fr"], "file_paths": list(file_paths), "profile": profile}
        full = TermIndex.load("en", **kwargs)
        lazy = TermIndex.load("en", on_demand=True, **kwargs)
        self.assertIsNotNone(lazy._plain_source)
        self.assertLess(len(lazy.entries), len(full.entries))
        lazy_view, full_view = _index_view(lazy, texts, probes), _index_view(full, texts, probes)
        self.assertEqual(sorted(lazy_view), sorted(full_view))
        for key in full_view:
            self.assertEqual(lazy_view[key], full_view[key], key)

    def test_random_libraries_give_identical_decisions(self) -> None:
        for seed in range(6):
            with self.subTest(seed=seed):
                conn = sqlite3.connect(str(tm_manager.DB_PATH))
                conn.execute("DELETE FROM tm_entries")
                conn.commit()
                conn.close()
                self._compare(seed)

    def test_with_a_document_profile_and_other_files(self) -> None:
        self._compare(11, profile="消防工程图纸，防火门耐火等级说明", file_paths=("D:/其他项目/图纸.dwg",))

    def test_an_entry_saved_during_the_task_is_seen_by_the_next_lookup(self) -> None:
        self._insert([{"source_text": "配电箱"}])
        index = TermIndex.load("en", lang_pairs=["zh-en"], on_demand=True)
        self.assertEqual(index.whole_rows("新加的句子"), [])
        self._insert([{"source_text": "后来加的句子"}])
        self.assertEqual([e.target for e in index.whole_rows("后来加的句子")], ["T(后来加的句子)"])

    def test_has_entries_when_only_plain_entries_exist(self) -> None:
        self._insert([{"source_text": "配电箱"}])
        index = TermIndex.load("en", lang_pairs=["zh-en"], on_demand=True)
        self.assertEqual(index.entries, [])
        self.assertTrue(index.has_entries)
        out_of_scope = TermIndex.load("en", lang_pairs=["zh-en"], on_demand=True, file_paths=["x.docx"])
        self.assertTrue(out_of_scope.has_entries)
        self._insert([{"source_text": "只在别的项目", "scope": "别的项目", "lang_pair": "zh-de"}])
        other = TermIndex.load("de", lang_pairs=["zh-de"], on_demand=True, file_paths=["x.docx"])
        self.assertFalse(other.has_entries)

    def test_a_lookup_failure_only_loses_whole_segment_reuse(self) -> None:
        self._insert([{"source_text": "配电箱"}, {"source_text": "甲", "word_type": "manual"}])
        index = TermIndex.load("en", lang_pairs=["zh-en"], on_demand=True)
        with patch.object(index._plain_source, "fetch", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(index.whole_rows("配电箱"), [])
        self.assertEqual([e.source for e in index.entries], ["甲"])


class OnDemandSwitchTests(_TmCase):
    def test_small_libraries_are_read_whole_as_before(self) -> None:
        self._insert([{"source_text": "配电箱"}])
        with patch.object(tm_manager, "ON_DEMAND_MIN_ROWS", 2000):
            index = TermIndex.load("en", lang_pairs=["zh-en"], on_demand=True)
        self.assertIsNone(index._plain_source)
        self.assertEqual([e.source for e in index.entries], ["配电箱"])

    def test_environment_switch(self) -> None:
        with patch.dict(os.environ, {"TRANSLATOR_TM_ON_DEMAND": "0"}):
            self.assertFalse(on_demand_enabled())
        with patch.dict(os.environ, {"TRANSLATOR_TM_ON_DEMAND": ""}):
            self.assertTrue(on_demand_enabled())


class PlainConditionTests(_TmCase):
    def test_every_irregular_character_is_caught_by_the_sql_condition(self) -> None:
        import sys

        # 条件里只列了 U+3000 以内的空白：Python 认作空白的字符确实都在这个范围里。
        self.assertEqual([c for c in range(0x3001, sys.maxunicode + 1) if chr(c).isspace()], [])
        glob = tm_manager._irregular_source_glob()
        conn = sqlite3.connect(":memory:")
        candidates = [chr(c) for c in range(0x3001) if chr(c).isspace()] + list("\u200b\u200c\u200d\u2060\ufeff\u00ad")
        for ch in candidates:
            text = f"甲{ch}乙"
            irregular = normalize_tm_text_for_compare(text) != text
            caught = conn.execute("SELECT ? GLOB ? OR ? GLOB '*  *'", [text, glob, text]).fetchone()[0]
            if irregular:
                self.assertTrue(caught, repr(ch))

    def test_rows_on_the_plain_side_compare_equal_to_their_source(self) -> None:
        rng = random.Random(5)
        self._insert(_random_rows(rng, 400))
        conn = sqlite3.connect(str(tm_manager.DB_PATH))
        conn.row_factory = sqlite3.Row
        condition, params = tm_manager._plain_whole_sql(tm_manager._plain_word_types(conn))
        rows = conn.execute(f"SELECT * FROM tm_entries WHERE {condition}", params).fetchall()
        self.assertTrue(rows)
        for row in rows:
            public = tm_manager.entry_public_dict(row)
            self.assertEqual(whole_key(row["source_text"]), row["source_text"])
            self.assertEqual(public["origin"], "auto")
            self.assertEqual(str(public["note"]).strip(), "")
            self.assertIn(public["effective_usage"], {"segment", "scene"})


# ── 整条流程：Excel / Word 送给模型的内容和写出的文件逐字节相同 ─────────────────


class RecordingEngine(TranslationEngine):
    engine_name = "test/recording"

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls.append((system_prompt, tuple(texts)))
        return {text: f"EN[{text}]" for text in texts}

    def chat(self, system, user):
        raise NotImplementedError


def _seed_library(path: Path, paragraphs: list[str]) -> None:
    rows = []
    rng = random.Random(3)
    for index in range(2600):
        rows.append((f"{rng.choice(WORDS)}{rng.choice(WORDS)}第{index}条", f"old {index}"))
    rows += [(text, f"TM {i}") for i, text in enumerate(paragraphs) if text in {"混凝土垫层", "水泵基础", "最后一句"}]
    tm_manager.insert_batch(rows, "zh-en", 400, "seed", task_id="seed")
    tm_manager.insert_manual_entry_detailed("配电箱", "distribution box", "zh-en")
    tm_manager.insert_manual_entry_detailed("阀门", "valve", "zh-en")


def _zip_parts(path: Path) -> dict[str, bytes]:
    import zipfile

    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in sorted(archive.namelist())}


class EndToEndOutputsMatchTests(unittest.TestCase):
    PARAGRAPHS = [
        "配电箱安装在阀门旁边",
        "管道敷设完成后进行压力试验",
        "混凝土垫层",
        "电缆桥架穿墙处做防火封堵，" * 30 + "最后一句",
        "风管保温",
        "甲",
        "桥架支架间距不大于两米",
        "水泵基础",
        "阀门",
        "模板拆除",
    ] * 3

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.seed_db = self.root / "seed" / "tm.db"
        self.seed_db.parent.mkdir()
        with patch.object(tm_manager, "DB_PATH", self.seed_db), patch.object(
            tm_manager, "BACKUPS_DIR", self.root / "seed" / "backups"
        ):
            tm_manager.init_db()
            _seed_library(self.seed_db, list(dict.fromkeys(self.PARAGRAPHS)))

    def _isolated(self, stack: ExitStack, name: str, on_demand: bool) -> Path:
        run_dir = self.root / name
        (run_dir / "data").mkdir(parents=True)
        shutil.copy(self.seed_db, run_dir / "data" / "tm.db")
        stack.enter_context(patch.object(tm_manager, "DB_PATH", run_dir / "data" / "tm.db"))
        stack.enter_context(patch.object(tm_manager, "BACKUPS_DIR", run_dir / "data" / "backups"))
        stack.enter_context(patch.dict(os.environ, {"TRANSLATOR_TM_ON_DEMAND": "1" if on_demand else "0"}))
        original = tm_manager.PlainWholeSource.fetch
        self.fetches = 0

        def counted(source, sources):
            self.fetches += 1
            return original(source, sources)

        stack.enter_context(patch.object(tm_manager.PlainWholeSource, "fetch", counted))
        return run_dir

    def _run_word(self, on_demand: bool):
        from docx import Document

        from core.word_document import WordFileItem
        from core.word_task_runner import WordTaskRunner
        from settings import AppSettings
        from tests.test_word_resume import WordResumeTests

        engine = RecordingEngine()
        with ExitStack() as stack:
            run_dir = self._isolated(stack, f"word-{on_demand}", on_demand)
            source = run_dir / "plan_A.docx"
            document = Document()
            for text in self.PARAGRAPHS:
                document.add_paragraph(text)
            document.save(source)
            settings = pin_task_folder(AppSettings(source_lang="zh", target_lang="en"))
            runner = WordTaskRunner([WordFileItem(path=source, name=source.name, size_kb=1.0)], settings, source_root=run_dir)
            WordResumeTests._runner_patches(SimpleNamespace(), stack, root=run_dir)
            stack.enter_context(patch("core.word_task_runner.build_engine", return_value=engine))
            stack.enter_context(patch("core.word_task_runner.tm_manager.lookup_batch", wraps=tm_manager.lookup_batch))
            runner._run()
            outputs = sorted((run_dir / "out").rglob("*.docx"))
            self.assertEqual(len(outputs), 1, outputs)
            parts = _zip_parts(outputs[0])
        return engine.calls, parts

    def _run_excel(self, on_demand: bool):
        from openpyxl import Workbook

        from core.file_scanner import FileItem
        from core.task_runner import TaskRunner
        from tests import test_excel_resume as excel_helpers

        engine = RecordingEngine()
        with ExitStack() as stack:
            run_dir = self._isolated(stack, f"excel-{on_demand}", on_demand)
            source = run_dir / "plan_A.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            for row, text in enumerate(self.PARAGRAPHS, start=1):
                sheet.cell(row=row, column=1, value=text)
            workbook.save(source)
            settings = excel_helpers._settings(source_lang="zh", target_lang="en")
            settings.excel_output.keep_original_sheets = False
            stack.enter_context(patch("core.task_runner.TaskLogger", return_value=MagicMock(task_id="on-demand")))
            stack.enter_context(
                patch(
                    "core.task_runner.check_translation_api_config",
                    return_value=excel_helpers.ApiConfigCheckResult(ok=True),
                )
            )
            stack.enter_context(patch("core.task_runner.build_engine", return_value=engine))
            stack.enter_context(patch("core.task_runner.get_system_prompt", return_value="system"))
            stack.enter_context(patch("core.task_runner.resolve_effective_model_config", return_value=object()))
            stack.enter_context(
                patch(
                    "core.task_runner.resolve_surface_rate",
                    side_effect=excel_helpers.pinned_surface_rate(batch_items=20, concurrency=1),
                )
            )
            runner = TaskRunner([FileItem(path=source, name="plan_A", size_kb=1.0)], settings, source_root=run_dir)
            runner._run()
            outputs = sorted(p for p in run_dir.rglob("*.xlsx") if p != source)
            self.assertEqual(len(outputs), 1, outputs)
            parts = _zip_parts(outputs[0])
        return engine.calls, parts

    def _assert_same(self, run) -> None:
        calls_off, parts_off = run(False)
        self.assertEqual(self.fetches, 0)
        calls_on, parts_on = run(True)
        self.assertGreater(self.fetches, 0)
        self.assertTrue(calls_off)
        # 残留修复等收尾请求会并发发出，先后顺序每次可能不同；比较内容，不比较顺序。
        self.assertEqual(sorted(calls_on), sorted(calls_off))
        # 文件属性里的保存时间每次都不同，其余部分逐字节相同。
        parts_on.pop("docProps/core.xml", None)
        parts_off.pop("docProps/core.xml", None)
        self.assertEqual(parts_on, parts_off)
        # 记忆库确实用上了：整段套用的不送模型，手动词条随批附上。
        sent = {text for _prompt, texts in calls_on for text in texts}
        self.assertNotIn("混凝土垫层", sent)
        self.assertTrue(any("distribution box" in prompt for prompt, _texts in calls_on))

    def test_word(self) -> None:
        self._assert_same(self._run_word)

    def test_excel(self) -> None:
        self._assert_same(self._run_excel)


if __name__ == "__main__":
    unittest.main()


class FilterCountsMatchTests(_TmCase):
    """记忆库页筛选按钮上的数字：数据库里分组计数和逐条判断结果相同。"""

    def _random_library(self, rng: random.Random, count: int) -> None:
        from datetime import datetime, timedelta

        now = datetime(2026, 12, 2, 8, 30, 15)
        def stamp(days: float) -> str:
            return (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

        times = [
            None, "", stamp(1), stamp(6.99999), stamp(7), stamp(7.00001), stamp(364.9999), stamp(365),
            stamp(400), stamp(-2), stamp(3) + ".123", stamp(500).replace(" ", "T"), stamp(500)[:10],
            "2026-1-2 00:00:00", "garbage", "0000-01-01 00:00:00", "2025-02-30 00:00:00",
            "2025-01-01 23:59:60",
        ]
        sources = [
            "甲", "乙方", "甲乙丙", "FM", "Rev.", "TYP", "Door", "B", " fm ", "M1523", "配电箱", "设备基坑",
            "（甲）", "甲 、", "䷀䷁䷂", "a　", " 甲", "ab c", "混凝土垫层12", "FM.", "abcdef",
        ]
        notes = ["", "", "", "防火门", "  ", "　", "\t\n", "x"]
        usages = ["", "", "segment", "always", "scene", " Scene ", "bogus"]
        word_types = ["auto", "auto", "manual", "import", "reviewed", "cleaning_locked", " Manual", "other"]
        conn = sqlite3.connect(str(tm_manager.DB_PATH))
        try:
            for index in range(count):
                pair = rng.choice(["zh-en", "zh-en", "zh-fr"])
                source = rng.choice(sources) + ("" if rng.random() < 0.7 else str(index))
                conn.execute(
                    "INSERT INTO tm_entries (source_text, source_hash, target_text, lang_pair, word_type, pinned,"
                    " note, usage, created_at, updated_at, last_used_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        source, f"h{index}", f"t{index}", pair, rng.choice(word_types),
                        rng.choice([0, 0, 0, 1, "1", "0", ""]), rng.choice(notes), rng.choice(usages),
                        rng.choice(times), rng.choice(times), rng.choice(times) or "",
                    ],
                )
            conn.commit()
        finally:
            conn.close()
        return now

    def test_counts_match_row_by_row_judgement(self) -> None:
        for seed in range(4):
            with self.subTest(seed=seed):
                conn = sqlite3.connect(str(tm_manager.DB_PATH))
                conn.execute("DELETE FROM tm_entries")
                conn.commit()
                conn.close()
                now = self._random_library(random.Random(seed), 800)
                with patch.object(tm_manager, "_utc_now", return_value=now):
                    for keyword in ("", "甲", "t1"):
                        with patch.dict(os.environ, {"TRANSLATOR_TM_ON_DEMAND": "0"}):
                            expected = tm_manager.get_filter_counts("zh-en", keyword)
                        actual = tm_manager.get_filter_counts("zh-en", keyword)
                        self.assertEqual(actual, expected, keyword)
                        self.assertGreater(expected["all"], 0)
