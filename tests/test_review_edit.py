"""「复核译文」：翻完以后改译文、按修改写回（core/review_edit、api/review_edit_service）。

用假模型把 Word、Excel、字幕真的翻一遍，再在任务详情里改、写回，核对：
- 没改时写回，输出和第一次逐字节相同（XML 部分；docProps 里有生成时间）；
- 改了以后写回的输出，和「直接用改后的译文翻译」的输出相同；
- 写回不调用模型；原文件改过时拒绝写回；撤销、日志追加、统计「手动修改 N」；
- 记忆库：短的存成始终采用，长句只整段复用；选「保留原文」的不存。
"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import zipfile
import zlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from core.api_config_check import ApiConfigCheckResult
from core.review_edit import memory as review_memory
from core.review_edit import store
from core.review_edit.replay import remask
from tests.app_data_isolation import IsolatedAppDataTestCase
from translator_adapter import TextUnit

LONG = "模块由镀锌钢管横杆、竖向栏杆以及顶部扶手组成，安装时按照图纸要求固定在混凝土墙上。"
OVERRIDE: dict[str, str] = {}
CALLS: list[str] = []


def fake(text: str) -> str:
    CALLS.append(text)
    return OVERRIDE.get(text) or f"Text {zlib.crc32(text.encode()) % 100000}"


class FakeEngine:
    engine_name = "fake"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: fake(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        return [TranslationLanguageResult(t, fake(t), source_lang="zh", target_lang=target_lang) for t in texts]

    def chat(self, system: str, user: str) -> str:
        raise NotImplementedError


def _parts(path: Path) -> object:
    if path.suffix in {".docx", ".xlsx", ".pptx"}:
        with zipfile.ZipFile(path) as package:
            return {name: package.read(name) for name in sorted(package.namelist()) if not name.startswith("docProps/")}
    return path.read_bytes()


def _make_docx(path: Path) -> None:
    document = Document()
    document.add_heading("第一章 总则", 1)
    paragraph = document.add_paragraph("钢筋")
    paragraph.add_run("混凝土").bold = True
    paragraph.add_run("结构")
    document.add_paragraph(LONG)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "栏杆"
    table.cell(0, 1).text = LONG
    document.save(path)


def _make_xlsx(path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "清单"
    sheet["A1"] = "钢筋混凝土"
    sheet["A2"] = "栏杆"
    sheet["B2"] = "栏杆"
    workbook.save(path)


def _make_srt(path: Path) -> None:
    path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n你好世界\n\n2\n00:00:03,000 --> 00:00:04,000\n栏杆很高。\n\n",
        encoding="utf-8",
    )


class ReviewEditHarness(IsolatedAppDataTestCase):
    """假模型 + 真接口：翻译、改、写回的公共步骤（别的测试文件也用）。"""

    def setUp(self) -> None:
        super().setUp()
        OVERRIDE.clear()
        CALLS.clear()
        ok = ApiConfigCheckResult(ok=True)
        engine = FakeEngine()
        stack = ExitStack()
        self.addCleanup(stack.close)
        for target, value in (
            ("api.surfaces.base.check_translation_api_config", ok),
            ("core.task_runner.check_translation_api_config", ok),
            ("core.task_runner.build_engine", engine),
            ("core.task_runner.resolve_effective_model_config", object()),
            ("core.word_task_runner.check_translation_api_config", ok),
            ("core.word_task_runner.build_engine", engine),
            ("core.word_task_runner.resolve_effective_model_config", object()),
            ("core.engine_dispatcher.build_role_engine", engine),
        ):
            stack.enter_context(patch(target, return_value=value))
        from api.app import create_app

        self.client = stack.enter_context(TestClient(create_app()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    # ── helpers ──

    def _run(self, surface: str, path: Path) -> dict:
        response = self.client.post(
            "/api/tasks",
            json={"surface": surface, "source_path": str(path), "options": {"target_lang": "en", "source_lang": "zh"}},
        )
        self.assertLess(response.status_code, 300, response.text)
        task_id = response.json()["task_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = self.client.get(f"/api/tasks/{task_id}").json()
            if status.get("terminal"):
                return status
            time.sleep(0.05)
        self.fail("task did not finish")

    def _page(self, task_id: str) -> dict:
        response = self.client.get(f"/api/tasks/{task_id}/review-edit")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _edit(self, task_id: str, file_key: str, key: str, **body) -> None:
        response = self.client.put(f"/api/tasks/{task_id}/review-edit/edits", json={"file": file_key, "key": key, **body})
        self.assertEqual(response.status_code, 200, response.text)

    def _rewrite(self, task_id: str) -> dict:
        response = self.client.post(f"/api/tasks/{task_id}/review-edit/rewrite")
        self.assertEqual(response.status_code, 200, response.text)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = self._page(task_id)["rewrite"]
            if not state.get("active"):
                return state
            time.sleep(0.05)
        self.fail("rewrite did not finish")

    def _clear_memory(self) -> None:
        with sqlite3.connect(self.app_data_dir / "tm.db") as connection:
            connection.execute("DELETE FROM tm_entries")

    def _row(self, page: dict, source: str) -> tuple[str, dict]:
        for file in page["files"]:
            for row in file["rows"]:
                if row["source"] == source:
                    return file["key"], row
        self.fail(f"no row for {source!r}: {[r['source'] for f in page['files'] for r in f['rows']]}")


class ReviewEditEndToEndTests(ReviewEditHarness):
    def _check_format(self, surface: str, name: str, make, source: str, edited: str) -> str:
        path = self.root / name
        make(path)
        status = self._run(surface, path)
        task_id = status["task_id"]
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        output = Path(ledger["files"][0]["output_path"])
        first = _parts(output)

        file_key, row = self._row(self._page(task_id), source)
        self._edit(task_id, file_key, row["key"], value=edited)
        page = self._page(task_id)
        self.assertEqual(page["totals"]["pending"], 1)
        CALLS.clear()
        state = self._rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        self.assertEqual(CALLS, [], "写回不能调用模型")
        rewritten = _parts(output)
        self.assertNotEqual(rewritten, first)
        page = self._page(task_id)
        self.assertEqual(page["totals"]["pending"], 0)
        self.assertTrue(self._row(page, source)[1]["applied"])

        # 直接用改后的译文翻译一次：输出应该和写回的一样
        self._clear_memory()
        OVERRIDE[row["key"]] = edited
        direct = self._run(surface, path)
        direct_output = Path(store.load_ledger(direct["task_id"])["files"][0]["output_path"])
        self.assertEqual(rewritten, _parts(direct_output))

        # 任务详情：多一格「手动修改」，日志末尾追加
        task = self.client.get(f"/api/tasks/{task_id}").json()
        self.assertEqual(task["result"]["kpi"]["manual_edit_count"], 1)
        self.assertTrue(any("手动修改 1 条" in line["message"] for line in task["logs"]), task["logs"][-3:])
        # 上一版留了备份
        self.assertIsNotNone(store.previous_copy(task_id, file_key, output))
        return task_id

    def test_word_rewrite_matches_direct_translation(self) -> None:
        self._check_format("word", "a.docx", _make_docx, LONG, "Les modules sont des tubes en acier galvanisé.")

    def test_excel_rewrite_matches_direct_translation(self) -> None:
        task_id = self._check_format("excel", "b.xlsx", _make_xlsx, "栏杆", "Railing")
        # 同一句出现两处，一起改了
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        workbook = load_workbook(ledger["files"][0]["output_path"])
        values = [str(cell.value or "") for row in workbook.active.iter_rows() for cell in row]
        self.assertEqual(sum("Railing" in value for value in values), 2)

    def test_excel_formula_text_follows_every_rewrite(self) -> None:
        """公式里写死的文字每次更新都从原文件重新判断：跟着改、撞车时改成原文件里的数、再改又跟上。"""
        from tests.test_xlsx_formula_swap import _save_results
        from settings import load_settings, save_settings

        settings = load_settings()
        settings.excel_output.output_translation_only = True
        save_settings(settings)
        path = self.root / "f.xlsx"
        book = Workbook()
        for text in ("栏杆", "模板", "栏杆"):
            book.active.append([text])
        book.active["C1"] = '=COUNTIF(A:A,"栏杆")'
        book.save(path)
        _save_results(path, C1="2")
        task_id = self._run("excel", path)["task_id"]
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        output = ledger["files"][0]["output_path"]

        def state() -> tuple[object, list[str]]:
            sheet = load_workbook(output).active
            items = self.client.get(f"/api/tasks/{task_id}").json()["result"]["review"]["items"]
            swapped = sheet["C1"].value == f'=COUNTIF(A:A,"{sheet["A1"].value}")'
            return swapped or sheet["C1"].value, [item["category"] for item in items if str(item.get("category")).startswith("formula")]

        self.assertEqual(state(), (True, ["formula_text_replaced"]))
        for edits, expected in (
            ({"栏杆": "Railing"}, (True, ["formula_text_replaced"])),
            ({"模板": "Railing"}, (2, ["formula_value_fixed"])),
            ({"栏杆": "Handrail", "模板": "Formwork"}, (True, ["formula_text_replaced"])),
        ):
            for source, value in edits.items():
                file_key, row = self._row(self._page(task_id), source)
                self._edit(task_id, file_key, row["key"], value=value)
            self.assertTrue(self._rewrite(task_id).get("ok"))
            self.assertEqual(state(), expected)

    def test_excel_chart_text_is_translated_and_replayed(self) -> None:
        """图表标题走同一条翻译流程，改了以后写回图表也跟着改。"""
        from tests.office_chart_samples import chart_part, excel_with_chart

        task_id = self._check_format(
            "excel", "c.xlsx", lambda path: excel_with_chart(path), "各产品销售额", "Sales by product"
        )
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        chart = chart_part(Path(ledger["files"][0]["output_path"]), "xl/charts/chart1.xml").decode()
        self.assertIn("Sales by product", chart)
        # 类别缓存和格子一致（格子是「苹果」加假译文）。
        workbook = load_workbook(ledger["files"][0]["output_path"])
        self.assertIn(f"<c:v>{workbook.worksheets[0]['A2'].value}</c:v>", chart)

    def test_word_chart_and_smartart_are_translated_and_replayed(self) -> None:
        """Word 里图表标题、SmartArt 走同一条翻译流程，改了以后写回也跟着改。"""
        from tests.office_chart_samples import chart_part, word_with_chart

        task_id = self._check_format(
            "word", "c.docx", lambda path: word_with_chart(path), "需求调研", "Requirements"
        )
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        output = Path(ledger["files"][0]["output_path"])
        self.assertIn("Requirements", chart_part(output, "word/diagrams/data1.xml").decode())
        # 图表标题也翻了（假模型的译文是「Text 数字」）。
        self.assertIn("<a:t>Text ", chart_part(output, "word/charts/chart1.xml").decode())

    def test_chart_text_left_untranslated_is_listed_for_review(self) -> None:
        """模型没翻成（交回原文）的图表文字：Excel、Word 都要进需复核，位置写到图表那一处。"""
        from tests.office_chart_samples import excel_with_chart, word_with_chart

        OVERRIDE["金额（万元）"] = "金额（万元）"
        for surface, path in (
            ("excel", excel_with_chart(self.root / "r.xlsx")),
            ("word", word_with_chart(self.root / "r.docx")),
        ):
            with self.subTest(surface=surface):
                status = self._run(surface, path)
                _key, row = self._row(self._page(status["task_id"]), "金额（万元）")
                self.assertTrue(row["review"])
                # 复核表（Excel 按工作表 + 位置列，Word 按段落问题）里能看到是图表哪一处。
                places = [item.get("cell") for item in status["result"]["review"]["items"]]
                places.append(row["location"])
                self.assertIn("图表「各产品销售额」 · 坐标轴标题", places)

    def test_subtitle_rewrite_writes_the_edit_without_the_model(self) -> None:
        path = self.root / "c.srt"
        _make_srt(path)
        task_id = self._run("ext:subtitle", path)["task_id"]
        file_key, row = self._row(self._page(task_id), "你好世界栏杆很高。")
        self._edit(task_id, file_key, row["key"], value="Hello world. The railing is high.")
        CALLS.clear()
        self.assertTrue(self._rewrite(task_id).get("ok"))
        self.assertEqual(CALLS, [])
        output = Path(store.load_ledger(task_id)["files"][0]["output_path"])
        text = output.read_text(encoding="utf-8")
        self.assertIn("railing is high", text)
        self.assertIn("00:00:03,000 --> 00:00:04,000", text)

    def test_a_record_cut_differently_by_an_older_version_is_refused(self) -> None:
        """升级后字幕的分段变了：旧记录对不上现在的段，拒绝写回，已有的成品不动。"""
        path = self.root / "old.srt"
        path.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\n你好世界\n\n下半\n\n2\n00:00:03,000 --> 00:00:04,000\n栏杆很高。\n",
            encoding="utf-8",
        )
        # 旧版：空行后的不读，前半条和下一条拼成一句。
        with patch("core.adapter_parse_cache.parse_cache_enabled", return_value=False), patch(
            "core.format_adapter.InProcessAdapterHost.extract",
            return_value=[TextUnit(id="c1-2", text="你好世界栏杆很高。", context="第 1–2 条")],
        ):
            task_id = self._run("ext:subtitle", path)["task_id"]
        output = Path(store.load_ledger(task_id)["files"][0]["output_path"])
        before = output.read_bytes()
        file_key, row = self._row(self._page(task_id), "你好世界栏杆很高。")
        self._edit(task_id, file_key, row["key"], value="Hello world. The railing is high.")
        state = self._rewrite(task_id)
        self.assertFalse(state.get("ok"))
        self.assertIn("请重新翻译", state["message"])
        self.assertEqual(output.read_bytes(), before)

    def test_unchanged_rewrite_is_identical(self) -> None:
        for surface, name, make in (("word", "u.docx", _make_docx), ("excel", "u.xlsx", _make_xlsx)):
            with self.subTest(surface=surface):
                path = self.root / name
                make(path)
                task_id = self._run(surface, path)["task_id"]
                ledger = store.load_ledger(task_id)
                output = Path(ledger["files"][0]["output_path"])
                before = _parts(output)
                from core.review_edit.rewrite import rewrite

                rewrite(task_id, build_runner=self.client.app.state.task_manager.build_review_runner)
                self.assertEqual(_parts(output), before)

    def test_source_changed_after_translation_is_refused(self) -> None:
        path = self.root / "s.docx"
        _make_docx(path)
        task_id = self._run("word", path)["task_id"]
        file_key, row = self._row(self._page(task_id), "栏杆")
        self._edit(task_id, file_key, row["key"], value="Railing")
        document = Document(str(path))
        document.add_paragraph("新加的一段")
        document.save(str(path))
        state = self._rewrite(task_id)
        self.assertFalse(state.get("ok"))
        self.assertIn("翻译之后改过", state["message"])

    def test_recording_does_not_change_the_translation(self) -> None:
        # 留译文记录只是旁听：同一份文件，记和不记，输出逐字节相同（XML 部分）。
        from api.task_manager import TranslationTaskManager

        for surface, name, make in (("word", "r.docx", _make_docx), ("excel", "r.xlsx", _make_xlsx), ("ext:subtitle", "r.srt", _make_srt)):
            with self.subTest(surface=surface):
                path = self.root / name
                make(path)
                recorded = self._run(surface, path)
                ledger = store.load_ledger(recorded["task_id"])
                assert ledger is not None
                with_record = _parts(Path(ledger["files"][0]["output_path"]))
                self._clear_memory()
                with patch.object(TranslationTaskManager, "_attach_review_recorder", lambda *_a, **_k: None):
                    plain = self._run(surface, path)
                self.assertIsNone(store.load_ledger(plain["task_id"]))
                outputs = [
                    Path(item.get("output_path") or item.get("output"))
                    for item in plain["result"].get("files") or []
                    if isinstance(item, dict) and (item.get("output_path") or item.get("output"))
                ]
                self.assertTrue(outputs, plain["result"].get("files"))
                self.assertEqual(with_record, _parts(outputs[0]))
                self._clear_memory()

    def test_keep_source_clears_the_review_item(self) -> None:
        # 模型原样返回长句 → 「保留原文，待复核」；用户选「保留原文」写回后，这一条不再算需复核。
        OVERRIDE[LONG] = LONG
        path = self.root / "k.docx"
        _make_docx(path)
        status = self._run("word", path)
        task_id = status["task_id"]

        def pending_reviews(result: dict) -> list[dict]:
            items = [*(result.get("review") or {}).get("items", [])]
            return [item for item in items if item.get("severity") == "needs_review"]

        before = pending_reviews(status["result"])
        self.assertTrue(before, status["result"].get("review"))
        file_key, row = self._row(self._page(task_id), LONG)
        self.assertTrue(row["review"])
        self._edit(task_id, file_key, row["key"], keep_source=True)
        state = self._rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        after = pending_reviews(self.client.get(f"/api/tasks/{task_id}").json()["result"])
        self.assertLess(len(after), len(before), after)

    def test_export_has_a_review_sheet_and_an_all_sheet(self) -> None:
        # 导出两张表：「需复核」只放被标出来的，「全部译文」放全部；两张表改的都能导回，
        # 同一句两张表改得不一样以「需复核」为准。
        import base64
        from io import BytesIO

        from openpyxl import load_workbook

        OVERRIDE[LONG] = LONG
        path = self.root / "x.docx"
        _make_docx(path)
        task_id = self._run("word", path)["task_id"]
        page = self._page(task_id)
        response = self.client.get(f"/api/tasks/{task_id}/review-edit/export")
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        visible = [sheet.title for sheet in workbook.worksheets if sheet.sheet_state == "visible"]
        self.assertEqual(visible, ["需复核", "全部译文"])
        review_sources = [row[1].value for row in workbook["需复核"].iter_rows(min_row=2)]
        all_sources = [row[1].value for row in workbook["全部译文"].iter_rows(min_row=2)]
        flagged = [row["source"] for file in page["files"] for row in file["rows"] if row["review"] or row["flagged"]]
        self.assertEqual(sorted(review_sources), sorted(flagged))
        self.assertIn(LONG, review_sources)
        self.assertEqual(len(all_sources), sum(len(file["rows"]) for file in page["files"]))
        self.assertGreater(len(all_sources), len(review_sources))
        for row in workbook["需复核"].iter_rows(min_row=2):
            if row[1].value == LONG:
                row[3].value = "复核表里改的"
        for row in workbook["全部译文"].iter_rows(min_row=2):
            if row[1].value == LONG:
                row[3].value = "全部表里改的"
            elif row[1].value == "栏杆":
                row[3].value = "扶手"
        buffer = BytesIO()
        workbook.save(buffer)
        result = self.client.post(
            f"/api/tasks/{task_id}/review-edit/import",
            json={"data": base64.b64encode(buffer.getvalue()).decode()},
        ).json()
        self.assertEqual(result["rows"], 2, result)
        page = self._page(task_id)
        self.assertEqual(self._row(page, LONG)[1]["current"], "复核表里改的")
        self.assertEqual(self._row(page, "栏杆")[1]["current"], "扶手")

    def test_confirm_marks_a_false_positive_without_changing_the_text(self) -> None:
        # 「没问题」：复核是误报。译文不变、不存记忆库、不算手动修改，写回后不再算需复核。
        OVERRIDE[LONG] = LONG
        path = self.root / "c.docx"
        _make_docx(path)
        status = self._run("word", path)
        task_id = status["task_id"]
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        output = Path(ledger["files"][0]["output_path"])
        before_text = [p.text for p in Document(str(output)).paragraphs]
        file_key, row = self._row(self._page(task_id), LONG)
        self._edit(task_id, file_key, row["key"], confirm=True)
        page_row = self._row(self._page(task_id), LONG)[1]
        self.assertTrue(page_row["confirmed"] and page_row["pending"] and page_row["flagged"])
        self.assertEqual(page_row["current"], row["model"])
        state = self._rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        self.assertEqual([p.text for p in Document(str(output)).paragraphs], before_text)
        task = self.client.get(f"/api/tasks/{task_id}").json()
        self.assertEqual(task["result"]["kpi"]["manual_edit_count"], 0)
        self.assertTrue(any("确认没问题 1 条" in line["message"] for line in task["logs"]), task["logs"][-3:])
        pending = [i for i in task["result"]["review"]["items"] if i.get("severity") == "needs_review"]
        self.assertFalse(any(LONG[:10] in str(i.get("snippet")) for i in pending), pending)
        row_after = self._row(self._page(task_id), LONG)[1]
        self.assertTrue(row_after["flagged"] and row_after["applied"] and row_after["confirmed"])
        self.assertFalse(row_after["review"])
        with sqlite3.connect(self.app_data_dir / "tm.db") as connection:
            stored = connection.execute("SELECT COUNT(*) FROM tm_entries WHERE source_text = ?", (LONG,)).fetchone()[0]
        self.assertEqual(stored, 0)

    def test_undo_one_and_undo_all(self) -> None:
        path = self.root / "u.xlsx"
        _make_xlsx(path)
        task_id = self._run("excel", path)["task_id"]
        page = self._page(task_id)
        file_key, row = self._row(page, "栏杆")
        _key2, row2 = self._row(page, "钢筋混凝土")
        self._edit(task_id, file_key, row["key"], value="Railing")
        self._edit(task_id, file_key, row2["key"], value="Reinforced concrete")
        self.assertEqual(self._page(task_id)["totals"]["pending"], 2)
        # 任务详情标题行用的摘要：一结束就能问到（译文记录赶在终态之前存好）
        summary = self.client.get(f"/api/tasks/{task_id}/review-edit/summary").json()
        self.assertTrue(summary["available"])
        self.assertEqual(summary["totals"]["pending"], 2)
        self.assertEqual(self.client.get("/api/tasks/no-such-task/review-edit/summary").json()["available"], False)
        self._edit(task_id, file_key, row["key"], undo=True)
        self.assertEqual(self._page(task_id)["totals"]["pending"], 1)
        self.assertEqual(self.client.delete(f"/api/tasks/{task_id}/review-edit/edits").status_code, 200)
        self.assertEqual(self._page(task_id)["totals"]["pending"], 0)
        # 改回模型译文 = 没改
        self._edit(task_id, file_key, row["key"], value=row["model"])
        self.assertEqual(self._page(task_id)["totals"]["pending"], 0)

    def test_memory_short_always_long_segment_keep_source_not_stored(self) -> None:
        path = self.root / "m.docx"
        _make_docx(path)
        task_id = self._run("word", path)["task_id"]
        self._clear_memory()
        page = self._page(task_id)
        file_key, short = self._row(page, "栏杆")
        _file, long = self._row(page, LONG)
        _file, kept = self._row(page, "第一章 总则")
        long_text = "The modules consist of galvanized steel tube rails, vertical bars and a handrail on top."
        self._edit(task_id, file_key, short["key"], value="Railing")
        self._edit(task_id, file_key, long["key"], value=long_text)
        self._edit(task_id, file_key, kept["key"], keep_source=True)
        self.assertTrue(self._rewrite(task_id).get("ok"))
        with sqlite3.connect(self.app_data_dir / "tm.db") as connection:
            rows = dict(connection.execute("SELECT source_text, usage FROM tm_entries").fetchall())
        self.assertEqual(rows.get("栏杆"), "always")
        self.assertEqual(rows.get(LONG), "segment")
        self.assertNotIn("第一章 总则", rows)


class ReviewEditUnitTests(IsolatedAppDataTestCase):
    def test_usage_rule(self) -> None:
        self.assertEqual(review_memory.usage_for("栏杆", 25), "always")
        self.assertEqual(review_memory.usage_for("模" * 26, 25), "segment")

    def test_remask_keeps_protected_fragments_in_original_numbering(self) -> None:
        found = ["`a()`", "http://x"]
        self.assertEqual(remask("see http://x and `a()`", found), "see ⟦2⟧ and ⟦1⟧")
        self.assertEqual(remask("plain", []), "plain")

    def test_issue_index_picks_the_same_issue_as_a_linear_scan(self) -> None:
        from core.review_edit import core_state

        long_a = "Le titulaire fournira les armatures de nuance B500B dans un délai de 12 jours."
        long_b = "Le titulaire fournira les plans d'exécution au maître d'œuvre en trois exemplaires."
        issues = [
            "not a mapping",
            {"snippet": "Le titulaire fourn……trois exemplaires."},  # 「开头……结尾」，只对得上 long_b
            {"source": long_a, "problem": "first"},
            {"snippet": "Le titulaire fourn......12 jours."},  # 也对得上 long_a，但排在后面
            {"excerpt": "Le titulaire fournira les…"},  # 「开头…」，两段都对得上
            {"snippet": "Sans objet"},
            {"text": "Néant"},
        ]
        index = core_state.IssueIndex(issues)
        for source in (long_a, long_b, "Sans objet", "Néant", "Le titulaire fournira les", "autre", ""):
            expected = next((item for item in issues if core_state.issue_is_about(item, source)), None)
            self.assertIs(index.first(source), expected, source)
        self.assertEqual(index.first(long_a)["problem"], "first")
