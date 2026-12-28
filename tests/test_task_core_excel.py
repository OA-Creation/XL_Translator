"""Excel 接进统一核心（工作包 5.2，core/translation_core/task_flow.py）。

接入时（5.2）假模型下新流程（核心「整个任务去重」的走法）和旧流程（``TaskRunner._run`` 里原来那一段）
跑同一批表格，输出文件、运行日志、发给模型的每一次请求、结果报告、记忆库逐字节相同（细则 10.3 的验收）。
旧流程在 5.6 删掉了；这里留下这些场景，钉住每道工序都还走得到、同样的输入两遍逐字节相同。场景覆盖：记忆库命中、夹杂多种
语言、残留修复、原样还回、关键信息、标题归一、段内格式、「自动识别场景」（文档说明、统一译法、
短词入库）、双语和仅译文、自动识别原文语言、两个文件共用的句子。

另外钉住登记表里这一段的规矩。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import zipfile
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from openpyxl import Workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont

from core import tm_manager
from core.api_config_check import ApiConfigCheckResult
from core.file_scanner import FileItem
from core.task_runner import DoneMsg, LogMsg, StoppedMsg, TaskRunner
from core.translation_core.hooks import TASK_POSITION_ORDER, DedupScope, Hook
from core.translation_core.registry import FORMAT_EXCEPTIONS, REGISTRY, TaskFacts, check_registry, step_sheet
from settings import AppSettings, EngineSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.rate_pins import pinned_surface_rate

# 有的场景要真的跑全文审校（review=True）；不审的场景在 _run 里把 run_step 换成「没做」。
pytestmark = pytest.mark.full_review

_CJK = re.compile(r"[㐀-鿿豈-﫿]")

#: 一份工程清单：标题、表头、带日期编号的、夹杂外文的、反复出现的短词。
SHEET_A = [
    ["第一节 总则", None],
    ["名称", "数量"],
    ["门", "共3扇"],
    ["窗户", "2024年5月6日 合同号 HT-2024-001"],
    ["Door 门", "防火门"],
    ["第二节 材料", None],
    ["水泥", "残留测试"],
    ["原样", "门"],
    ["第3节 施工", "照抄"],
]
SHEET_B = [
    ["名称", "单价"],
    ["门", "100元"],
    ["钢筋", "防火门"],
    ["是否安装？", "注意：门"],
]


def _answer(text: str) -> str:
    """假译文：每个汉字换成一个英文词，数字和拉丁字母原样留着（数字核对能过）。"""
    words = []
    for ch in text:
        if _CJK.match(ch):
            words.append(f"w{ord(ch) % 997}")
        elif ch.strip():
            words.append(ch)
        else:
            words.append(" ")
    return re.sub(r"\s+", " ", "".join(f"{w} " if w.startswith("w") else w for w in words)).strip()


class _Engine:
    """确定的假模型：记下每一次请求，答案只由请求内容决定。"""

    engine_name = "core-excel-test/mock"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[tuple[str, Any]] = []

    def _translate(self, text: str) -> str:
        if text == "残留测试":
            return "residual 测试"  # 残留原文 → 修复阶梯
        if text == "原样":
            return "原样"  # 原样还回
        if text == "照抄":
            return "照抄"
        if "HT-2024-001" in text:
            return "Window 2024-05-07 HT-2024-001"  # 日期对不上 → 关键信息核对
        if text.startswith("第") and "节" in text:
            return _answer(text).replace("w", "Section ", 1)
        return _answer(text)

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        with self.lock:
            self.calls.append(("batch", (tuple(texts), system_prompt)))
        return {text: self._translate(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        with self.lock:
            self.calls.append(("batch_sources", (tuple(texts), system_prompt)))
        return [
            TranslationLanguageResult(text, self._translate(text), source_lang="zh", target_lang=target_lang)
            for text in texts
        ]

    def chat(self, system: str, user: str) -> str:
        with self.lock:
            self.calls.append(("chat", (system, user)))
        try:
            payload = json.loads(user)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and "items" in payload and str(system).startswith("你是严谨的译审"):
            # 全文审校：每个窗口改第一条能改的（加个后缀，能看出来改没改上）。
            first = next((item for item in payload["items"] if not item.get("readonly")), None)
            changes = [] if first is None else [
                {"id": first["id"], "type": "用词不一", "reason": "前后不一", "translation": f"{first['translation']} (rev)"}
            ]
            return json.dumps({"changes": changes}, ensure_ascii=False)
        if isinstance(payload, dict) and "items" in payload:
            return json.dumps(
                {"results": [{"id": item["id"], "verdict": "uncertain", "reason": "拿不准"} for item in payload["items"]]},
                ensure_ascii=False,
            )
        if "residual" in str(user) or "测试" in str(user):
            return "residual test"
        return "文档：工程清单。"


_QA_SOURCE = "水泵(备用)"


class _NumberEngine(_Engine):
    """前 ``wrong_answers`` 次把 ``_QA_SOURCE`` 的译文漏掉右括号；第 ``stop_on`` 次回答时按下停止。"""

    def __init__(self, *, wrong_answers: int, stop_on: int = 0) -> None:
        super().__init__()
        self.wrong_answers = wrong_answers
        self.stop_on = stop_on
        self.asked = 0
        self.stop: Any = None

    def chat(self, system: str, user: str) -> str:
        if "source_langs" in system:  # 「自动」原文语言的预检
            return '{"source_langs": ["zh"]}'
        return super().chat(system, user)

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        results = super().translate_batch_with_sources(texts, target_lang, system_prompt, source_lang)
        return [replace(item, tm_eligible=True) for item in results]

    def _translate(self, text: str) -> str:
        if text != _QA_SOURCE:
            return super()._translate(text)
        self.asked += 1
        if self.asked == self.stop_on:
            self.stop()
        return super()._translate(text.replace(")", "") if self.asked <= self.wrong_answers else text)


def _workbook(path: Path, rows: list[list[Any]], *, rich: bool = False) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "清单"
    for r, row in enumerate(rows, start=1):
        for c, value in enumerate(row, start=1):
            if value is not None:
                ws.cell(row=r, column=c, value=value)
    if rich:
        ws.cell(row=len(rows) + 1, column=1).value = CellRichText(
            TextBlock(InlineFont(b=True), "重要"), "提示内容"
        )
    wb.save(path)
    return path


_STAMP = re.compile(rb"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z?")
_TASK_ID = re.compile(r"[0-9a-f]{8,}-?[0-9a-f-]*")


def _normalize_log(message: str) -> str:
    return re.sub(r"用时 \d+(?:\.\d+)? 秒", "用时 <t> 秒", message)


def test_batch_log_ignores_only_elapsed_time() -> None:
    slow = _normalize_log("第 3/6 批已返回：4 处，用时 0.3 秒")
    assert slow == _normalize_log("第 3/6 批已返回：4 处，用时 0.0 秒")
    assert slow != _normalize_log("第 3/6 批已返回：3 处，用时 0.3 秒")


def _zip_members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as package:
        # 写出时间（docProps/core.xml、文件属性）每次不同，比较前抹掉；其余逐字节比。
        return {name: _STAMP.sub(b"<time>", package.read(name)) for name in package.namelist()}


class ExcelCoreFlowTests(IsolatedAppDataTestCase):
    maxDiff = None

    def _run(
        self, *, run: str, bilingual: bool, smart: bool, auto: bool, rich: bool, review: bool = False,
        target: str = "en", sheets: tuple[list[list[Any]], ...] | None = None, engine: _Engine | None = None,
    ) -> dict[str, Any]:
        tag = f"{run}-{int(bilingual)}{int(smart)}{int(auto)}{int(rich)}{int(review)}{target}"
        root = self.app_data_dir.parent / tag / "docs"
        root.mkdir(parents=True)
        sheet_a, sheet_b = sheets or (SHEET_A, SHEET_B)
        files = [
            _workbook(root / "清单A.xlsx", sheet_a, rich=rich),
            _workbook(root / "清单B.xlsx", sheet_b),
        ]
        settings = AppSettings(
            engine=EngineSettings(
                mode="cloud",
                cloud_provider="custom_openai",
                cloud_model="core-excel-test",
                cloud_base_url="https://example.invalid/v1",
                concurrency=1,
                batch_size=4,
            ),
            source_lang="auto" if auto else "zh",
            target_lang=target,
            excel_domain_preset="无",
            excel_smart_context=smart,
        )
        settings.excel_output.enable_excel_autofit = False
        settings.excel_output.output_translation_only = not bilingual
        settings.excel_output.use_custom_output_dir = True
        settings.excel_output.custom_output_dir = str(root.parent / "out")
        # 记忆库里已有一条：「名称」整段命中。
        db_path = root.parent / "tm.db"
        stack_db = patch.object(tm_manager, "DB_PATH", db_path)
        stack_db.start()
        self.addCleanup(stack_db.stop)
        tm_manager.insert_batch([("名称", "Name")], "zh-en", 200, engine_name="seed")
        engine = engine or _Engine()
        runner = TaskRunner(
            [FileItem(path=path, name=path.stem, size_kb=1.0) for path in files], settings, source_root=root
        )
        with ExitStack() as stack:
            if not review:
                stack.enter_context(patch("core.full_review_step.run_step", return_value=None))
            # 全文审校的小测验结果按模型存在应用数据里，两遍共用会让请求次数不同；这里当它已通过。
            stack.enter_context(patch("core.review_quiz.model_can_review", return_value=(True, {})))
            stack.enter_context(patch("core.full_review.too_short", return_value=False))
            stack.enter_context(patch("core.task_runner.TaskLogger", return_value=MagicMock(task_id="core-excel")))
            stack.enter_context(
                patch("core.task_runner.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
            )
            stack.enter_context(patch("core.task_runner.build_engine", return_value=engine))
            stack.enter_context(patch("core.task_runner.get_system_prompt", return_value="system"))
            stack.enter_context(patch("core.task_runner.resolve_effective_model_config", return_value=object()))
            stack.enter_context(
                patch(
                    "core.task_runner.resolve_surface_rate",
                    side_effect=pinned_surface_rate(batch_items=4, concurrency=1),
                )
            )
            if isinstance(engine, _NumberEngine):
                engine.stop = runner._stop_event.set
            runner._run()
        messages = list(runner._queue.queue)
        ending = StoppedMsg if getattr(engine, "stop_on", 0) else DoneMsg
        done = [m for m in messages if isinstance(m, ending)]
        self.assertEqual(len(done), 1, [m for m in messages if isinstance(m, LogMsg)])
        result = done[0]
        outputs = {
            Path(item["output_path"]).name: _zip_members(Path(item["output_path"]))
            for item in getattr(result, "file_results", [])  # 停止的任务没有
            if item.get("output_path")
        }
        with sqlite3.connect(db_path) as db:
            memory = sorted(db.execute("SELECT source_text, target_text, lang_pair, word_type, source_engine, pinned, note, usage, scope, use_count FROM tm_entries").fetchall(), key=repr)
        stack_db.stop()
        issues = json.loads(json.dumps(result.issues, ensure_ascii=False, default=str))
        logs = [(m.level, _normalize_log(m.message)) for m in messages if isinstance(m, LogMsg)]
        return {
            "outputs": outputs,
            "memory": memory,
            "issues": issues,
            "logs": logs,
            "calls": engine.calls,
            "kpi": {k: v for k, v in (result.kpi or {}).items() if "sec" not in k and "elapsed" not in k and k != "output_dir"},
        }

    def _compare(self, **scenario: bool) -> dict[str, Any]:
        """同一场景跑两遍：两遍逐字节相同（假模型是确定性的），返回第一遍。"""
        first = self._run(run="first", **scenario)
        second = self._run(run="second", **scenario)
        self.assertTrue(first["outputs"], scenario)
        self.assertEqual(first["outputs"].keys(), second["outputs"].keys(), scenario)
        for name in first["outputs"]:
            self.assertEqual(first["outputs"][name], second["outputs"][name], (scenario, name))
        for key in ("memory", "issues", "kpi"):
            self.assertEqual(first[key], second[key], (scenario, key))
        # 送模型那一步里，普通批和夹杂多种语言的那一路同时在跑，两路的日志和
        # 请求先后不固定；比的是同样的日志、同样的请求一条不多一条不少。
        for key in ("logs", "calls"):
            self.assertEqual(sorted(map(repr, first[key])), sorted(map(repr, second[key])), (scenario, key))
        return first

    # ── 质量自愈没改好的译文不进记忆库 ──

    def _run_qa(self, engine: "_NumberEngine", *, auto: bool = False) -> tuple[dict[str, str], str]:
        """同一句出现在两个文件的三个格子里；返回（记忆库 {原文: 译文}, 两个输出文件里的文字）。"""
        sheets = ([[_QA_SOURCE, "钢筋"], [_QA_SOURCE, None]], [[_QA_SOURCE, "钢筋"]])
        with patch("core.strong_retry.strong_retry_for", return_value=None):
            result = self._run(
                run="qa", bilingual=True, smart=False, auto=auto, rich=False, sheets=sheets, engine=engine
            )
        stored = {row[0]: row[1] for row in result["memory"]}
        self.assertIn("钢筋", stored)  # 别的句子照常存
        text = b"".join(data for files in result["outputs"].values() for data in files.values()).decode("utf-8", "ignore")
        self.issues = json.dumps(result["issues"], ensure_ascii=False)
        return stored, text

    def test_qa_healed_translation_is_stored(self) -> None:
        engine = _NumberEngine(wrong_answers=1)
        stored, text = self._run_qa(engine)
        self.assertEqual(engine.asked, 2)
        self.assertIn(")", stored[_QA_SOURCE])
        self.assertIn(stored[_QA_SOURCE], text)

    def test_qa_flagged_translation_is_not_stored(self) -> None:
        for auto in (False, True):
            with self.subTest(auto=auto):
                engine = _NumberEngine(wrong_answers=99)
                stored, text = self._run_qa(engine, auto=auto)
                self.assertEqual(engine.asked, 3)  # 首译 + 两次自愈
                self.assertNotIn(_QA_SOURCE, stored)
                # 成品和需复核标记不变：错的那版照样写进格子。
                self.assertIn(_Engine()._translate(_QA_SOURCE.replace(")", "")), text)
                self.assertIn(_QA_SOURCE, self.issues)

    def test_qa_flagged_translation_is_not_stored_after_cancel(self) -> None:
        engine = _NumberEngine(wrong_answers=99, stop_on=2)
        stored, _text = self._run_qa(engine)
        self.assertEqual(engine.asked, 2)  # 取消后不再发第二次自愈
        self.assertNotIn(_QA_SOURCE, stored)

    def test_bilingual_plain(self) -> None:
        new = self._compare(bilingual=True, smart=False, auto=False, rich=True)
        # 场景真的走到了：记忆库命中、残留修复、复核标记、存记忆库。
        text = json.dumps(new["issues"], ensure_ascii=False)
        self.assertTrue(new["memory"])
        self.assertTrue(any(kind == "chat" for kind, _ in new["calls"]))
        self.assertIn("residual", text)

    def test_translation_only_smart(self) -> None:
        self._compare(bilingual=False, smart=True, auto=False, rich=False)

    def test_auto_source_smart_rich(self) -> None:
        self._compare(bilingual=True, smart=True, auto=True, rich=True)

    def test_full_review(self) -> None:
        new = self._compare(bilingual=True, smart=True, auto=False, rich=True, review=True)
        # 全文审校真的走到了，而且改动写进了文件。
        self.assertTrue(any("(rev)".encode() in data for files in new["outputs"].values() for data in files.values()))

    def test_french_typography(self) -> None:
        new = self._compare(bilingual=True, smart=False, auto=False, rich=True, target="fr")
        # 排印规则（Q7）真的走到了：法文冒号前换成不换行空格。
        self.assertTrue(any("\xa0: ".encode() in data for files in new["outputs"].values() for data in files.values()))

    def test_translation_only_auto(self) -> None:
        self._compare(bilingual=False, smart=False, auto=True, rich=True)


# ── 登记表里「整个任务去重」这一段的规矩 ─────────────────────────────────────────


def _task_rules():
    return [rule for rule in REGISTRY if rule.scope is DedupScope.TASK]


def test_task_rows_keep_the_registry_rules() -> None:
    assert check_registry() == []
    rules = _task_rules()
    assert rules, "Excel 这一段的工序要登记在表里"
    assert all(rule.position in TASK_POSITION_ORDER for rule in rules)
    # 写了文件类型的只有例外清单里那几条（Excel、Word 各有一套写法的工序，见 test_translation_core）。
    assert all(rule.id in FORMAT_EXCEPTIONS for rule in rules if rule.when.formats)


def _excel_sheet_ids(**facts: Any) -> list[str]:
    """Excel 的本次工序单（Excel 不报类型标签）：把登记表里 Excel 用得上的都列出来。"""
    base = dict(target_lang="fr", source_lang="zh", mode="translation_only", smart=True, fmt="excel")
    base.update(facts)
    return step_sheet(TaskFacts(**base), scope=DedupScope.TASK).ids()


def test_task_rows_follow_the_old_excel_order() -> None:
    ids = _excel_sheet_ids()
    # 旧流程的先后：分流 → 记忆库 → 上下文/提示词 → 统一译法 → 送模型 → 未采用词条、原样还回
    # → 残留修复 → 全文审校 → 标题归一 → 排印 → 关键信息 → 存记忆库 → 补标记。
    expected = ["R1.4", "R3.5", "R4.9", "R4.10", "R7.1", "R5.11", "R5.8", "R6.2", "R7.7", "R7.5", "Q7", "R6.12", "R5.12", "R9.1", "R9.5", "R2.2"]
    assert ids == expected
    key_info = next(rule for rule in _task_rules() if rule.id == "R5.12")
    assert key_info.hook is Hook.CHECK


def test_task_sheet_only_lists_task_rows() -> None:
    facts = TaskFacts.of((), target_lang="en", source_lang="zh", mode="bilingual", smart=False)
    task_ids = step_sheet(facts, scope=DedupScope.TASK).ids()
    file_ids = step_sheet(facts).ids()
    assert "R1.14" in file_ids and "R1.14" not in task_ids
    assert task_ids == [rule.id for rule in _task_rules() if rule.when.holds(facts)]
    assert "R7.7" in task_ids
