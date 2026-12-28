"""Word 接进统一核心（工作包 5.3，core/translation_core/task_flow.py）。

接入时（5.3）假模型下新流程（核心「整个任务去重」的走法）和旧流程（``WordTaskRunner._run`` 里原来那一段）
跑同一批文档，输出文件、运行日志、发给模型的每一次请求、结果报告、记忆库逐字节相同（细则 10.3 的验收）。
旧流程在 5.6 删掉了；这里留下这些场景，钉住每道工序都还走得到、同样的输入两遍逐字节相同。场景覆盖：记忆库命中、夹杂多种
语言、残留修复（重译三轮仍不过）、关键信息、标题写法、段内格式、短句统一用词、标题用词复查、全文审校、
页眉页脚（专用通道、页码统一）、表格一格对行、排印规则、「自动识别场景」（文档说明、统一译法、
短词入库）、双语和仅译文、自动识别原文语言、两个文件共用的句子。

另外钉住登记表里 Word 这几行的规矩。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import zipfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from docx import Document

from core import tm_manager
from core.api_config_check import ApiConfigCheckResult
from core.task_runner import DoneMsg, LogMsg
from core.translation_core.hooks import DedupScope
from core.translation_core.registry import TaskFacts, check_registry, step_sheet
from core.word_document import WordFileItem
from core.word_task_runner import WordTaskRunner
from settings import AppSettings, EngineSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.rate_pins import pinned_surface_rate

# 有的场景要真的跑全文审校（review=True）；不审的场景在 _run 里把 run_step 换成「没做」。
pytestmark = pytest.mark.full_review

_CJK = re.compile(r"[㐀-鿿豈-﫿]")

DOC_A = [
    ("第一章 总则", "Heading 1"),
    ("本工程位于城市中心。", None),
    ("名称", None),
    ("防火门", None),
    ("Door 门", None),
    ("残留测试", None),
    ("2024年5月6日 合同号 HT-2024-001", None),
    ("第二节 总则说明", "Heading 2"),
    ("防火门应符合规范要求。", None),
    ("第3节 施工", "Heading 2"),
]
DOC_B = [
    ("第二章 材料", "Heading 1"),
    ("本工程位于城市中心。", None),
    ("防火门", None),
    ("水泥用量见下表。", None),
]


def _letters(number: int) -> str:
    """数字写成字母（假译文里不能凭空多出数字，页码统一、数字核对才看得准）。"""
    out = ""
    while True:
        out += chr(ord("a") + number % 26)
        number //= 26
        if not number:
            return out


def _answer(text: str) -> str:
    """假译文：每个汉字换成一个英文词，数字、拉丁字母和标记原样留着（数字核对能过）。"""
    words = []
    for ch in text:
        if _CJK.match(ch):
            words.append("w" + _letters(ord(ch) % 997))
        elif ch.strip():
            words.append(ch)
        else:
            words.append(" ")
    return re.sub(r"\s+", " ", "".join(f"{w} " if w.startswith("w") else w for w in words)).strip()


class _Engine:
    """确定的假模型：记下每一次请求，答案只由请求内容决定。"""

    engine_name = "core-word-test/mock"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[tuple[str, Any]] = []

    def _translate(self, text: str) -> str:
        if text == "残留测试":
            return "residual 测试"  # 残留原文 → 修复阶梯
        if text == "第2页 共3页":
            return "Sheet 2 of 3"  # 页脚只差页码、写法却不一样 → 页码按第一页的写法统一
        if text == "防火门":
            return "Fire door"  # 单独成段的短句和长段里的译法不一 → 短句统一用词
        if "HT-2024-001" in text:
            return "2024-05-07 contract HT-2024-001"  # 日期对不上 → 关键信息核对
        if text.startswith("第") and ("节" in text or "章" in text):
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
        if isinstance(payload, list) and payload and all(isinstance(item, dict) and "text" in item for item in payload):
            # 夹杂多种语言的那一路：「Door 门」当已有双语（仅译文时整体再翻一遍），其余照常翻。
            return json.dumps(
                [
                    {"id": item["id"], "action": "existing_bilingual", "translation": ""}
                    if item["text"] == "Door 门"
                    else {"id": item["id"], "action": "translate", "translation": self._translate(item["text"])}
                    for item in payload
                ],
                ensure_ascii=False,
            )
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
        return "文档：工程报告。"


def _document(path: Path, paragraphs, *, table: bool, header: str | None, footer: str, bold: bool) -> Path:
    doc = Document()
    for text, style in paragraphs:
        doc.add_paragraph(text, style=style) if style else doc.add_paragraph(text)
    if bold:
        paragraph = doc.add_paragraph()
        paragraph.add_run("重要").bold = True
        paragraph.add_run("提示内容，请注意。")
    if table:
        grid = doc.add_table(rows=2, cols=2)
        grid.cell(0, 0).text = "名称"
        grid.cell(0, 1).text = "数量"
        cell = grid.cell(1, 0)
        cell.text = "门"
        cell.add_paragraph("窗户")
        grid.cell(1, 1).text = "共3扇"
    if header:
        section = doc.sections[0]
        section.header.paragraphs[0].text = header
        section.footer.paragraphs[0].text = footer
    doc.save(path)
    return path


_STAMP = re.compile(rb"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z?")
#: 输出文件夹名里的时间（「docs_翻译输出_20261203_194541」）。
_RUN_STAMP = re.compile(r"_\d{8}_\d{6}")


def _zip_members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as package:
        # 写出时间（docProps/core.xml、文件属性）每次不同，比较前抹掉；其余逐字节比。
        return {name: _STAMP.sub(b"<time>", package.read(name)) for name in package.namelist()}


#: 每批用了几秒（运行日志里「用时 0.1 秒」）。
_SECONDS = re.compile(r"用时 \d+(\.\d+)? 秒")


def _drop_timing_fields(value: Any) -> Any:
    """恢复池在后台线程里逐段重译、复查；机器忙的时候「重译三轮仍不过」那段的检查结果有时带着残留
    片段（review_fragments）、有时不带。同一条流程自己连跑两遍也会这样，比较前去掉。"""
    if isinstance(value, dict):
        return {k: _drop_timing_fields(v) for k, v in value.items() if k != "review_fragments"}
    if isinstance(value, list):
        return [_drop_timing_fields(v) for v in value]
    return value


def _scrub(value: Any, root: Path) -> Any:
    """两遍放在不同的临时目录里，比较前把目录、时间换成同一个占位。"""
    text = json.dumps(value, ensure_ascii=False, default=str)
    text = _RUN_STAMP.sub("_<stamp>", text.replace(json.dumps(str(root))[1:-1], "<root>"))
    text = _SECONDS.sub("用时 <t> 秒", text)
    return _drop_timing_fields(json.loads(text))


class WordFlowHarness(IsolatedAppDataTestCase):
    maxDiff = None

    def _run(
        self, *, run: str, bilingual: bool, smart: bool, auto: bool, review: bool = False,
        target: str = "en", headers: bool = True,
    ) -> dict[str, Any]:
        tag = f"{run}-{int(bilingual)}{int(smart)}{int(auto)}{int(review)}{int(headers)}{target}"
        base = self.app_data_dir.parent / tag
        root = base / "docs"
        root.mkdir(parents=True)
        files = [
            _document(root / "报告A.docx", DOC_A, table=True, header="工程报告 第1页" if headers else None,
                      footer="第1页 共3页", bold=True),
            _document(root / "报告B.docx", DOC_B, table=False, header="工程报告 第2页" if headers else None,
                      footer="第2页 共3页", bold=False),
        ]
        settings = AppSettings(
            engine=EngineSettings(
                mode="cloud",
                cloud_provider="custom_openai",
                cloud_model="core-word-test",
                cloud_base_url="https://example.invalid/v1",
                concurrency=1,
                batch_size=4,
            ),
            source_lang="auto" if auto else "zh",
            target_lang=target,
            word_domain_preset="无",
            word_smart_context=smart,
        )
        settings.word_output.output_translation_only = not bilingual
        settings.word_output.use_custom_output_dir = True
        settings.word_output.custom_output_dir = str(base / "out")
        # 记忆库里已有一条：「名称」整段命中。
        db_path = base / "tm.db"
        stack_db = patch.object(tm_manager, "DB_PATH", db_path)
        stack_db.start()
        self.addCleanup(stack_db.stop)
        tm_manager.insert_batch([("名称", "Name")], "zh-en", 200, engine_name="seed")
        engine = _Engine()
        runner = WordTaskRunner(
            [WordFileItem(path=path, name=path.name, size_kb=1.0) for path in files],
            settings,
            source_root=root,
            translate_headers_footers=headers,
        )
        with ExitStack() as stack:
            if not review:
                stack.enter_context(patch("core.full_review_step.run_step", return_value=None))
            # 全文审校的小测验结果按模型存在应用数据里，两遍共用会让请求次数不同；这里当它已通过。
            stack.enter_context(patch("core.review_quiz.model_can_review", return_value=(True, {})))
            stack.enter_context(patch("core.full_review.too_short", return_value=False))
            stack.enter_context(patch("core.word_task_runner.TaskLogger", return_value=MagicMock(task_id="core-word")))
            stack.enter_context(
                patch("core.word_task_runner.check_translation_api_config", return_value=ApiConfigCheckResult(ok=True))
            )
            stack.enter_context(patch("core.word_task_runner.build_engine", return_value=engine))
            stack.enter_context(patch("core.word_task_runner.get_system_prompt", return_value="system"))
            stack.enter_context(patch("core.word_task_runner.resolve_effective_model_config", return_value=object()))
            stack.enter_context(
                patch(
                    "core.word_task_runner.resolve_surface_rate",
                    side_effect=pinned_surface_rate(batch_items=4, concurrency=1),
                )
            )
            runner._run()
        messages = list(runner._queue.queue)
        done = [m for m in messages if isinstance(m, DoneMsg)]
        self.assertEqual(len(done), 1, [m for m in messages if isinstance(m, LogMsg)])
        result = done[0]
        outputs = {
            Path(item["output"]).name: _zip_members(Path(item["output"]))
            for item in result.file_results
            if item.get("output")
        }
        with sqlite3.connect(db_path) as db:
            memory = sorted(
                db.execute(
                    "SELECT source_text, target_text, lang_pair, word_type, source_engine, pinned, note, usage, scope, use_count FROM tm_entries"
                ).fetchall(),
                key=repr,
            )
        stack_db.stop()
        issues = _scrub(result.issues, base)
        file_results = _scrub(
            [{k: v for k, v in item.items() if "sec" not in k and "elapsed" not in k} for item in result.file_results],
            base,
        )
        logs = [(m.level, m.message) for m in messages if isinstance(m, LogMsg)]
        return {
            "outputs": outputs,
            "memory": memory,
            "issues": issues,
            "file_results": file_results,
            "logs": _scrub(logs, base),
            "calls": engine.calls,
            "kpi": _scrub(
                {k: v for k, v in (result.kpi or {}).items() if "sec" not in k and "elapsed" not in k and k != "output_dir"},
                base,
            ),
        }


SCENARIOS: dict[str, dict[str, Any]] = {
    "bilingual_plain": dict(bilingual=True, smart=False, auto=False),
    "translation_only_smart": dict(bilingual=False, smart=True, auto=False),
    "auto_source_smart": dict(bilingual=True, smart=True, auto=True),
    "full_review": dict(bilingual=True, smart=True, auto=False, review=True),
    "french_typography": dict(bilingual=True, smart=False, auto=False, target="fr"),
    "translation_only_auto": dict(bilingual=False, smart=False, auto=True),
    "no_headers": dict(bilingual=False, smart=False, auto=False, headers=False),
}


class WordCoreFlowTests(WordFlowHarness):
    def _compare(self, name: str) -> dict[str, Any]:
        scenario = SCENARIOS[name]
        # 同一场景跑两遍：两遍逐字节相同（假模型是确定性的），返回第一遍。
        first = self._run(run="first", **scenario)
        second = self._run(run="second", **scenario)
        self.assertTrue(first["outputs"], scenario)
        self.assertEqual(first["outputs"].keys(), second["outputs"].keys(), scenario)
        for file_name in first["outputs"]:
            self.assertEqual(first["outputs"][file_name], second["outputs"][file_name], (scenario, file_name))
        for key in ("memory", "issues", "kpi", "file_results"):
            self.assertEqual(first[key], second[key], (scenario, key))
        # 送模型那一步里，普通批和夹杂多种语言的那一路同时在跑，两路的日志和
        # 请求先后不固定；比的是同样的日志、同样的请求一条不多一条不少。
        for key in ("logs", "calls"):
            self.assertEqual(sorted(map(repr, first[key])), sorted(map(repr, second[key])), (scenario, key))
        return first

    def test_bilingual_plain(self) -> None:
        new = self._compare("bilingual_plain")
        # 场景真的走到了：记忆库命中、残留修复、复核标记、存记忆库、页眉页脚通道。
        text = json.dumps(new["issues"], ensure_ascii=False)
        self.assertTrue(new["memory"])
        self.assertTrue(any(kind == "chat" for kind, _ in new["calls"]))
        self.assertIn("残留测试", text)
        self.assertIn("needs_review", text)

    def test_review_items_carry_readable_positions(self) -> None:
        # 复核表「位置」的章节写法（core/word_positions.py）：在删工作副本前补上，界面那份也带着。
        new = self._run(run="positions", **SCENARIOS["bilingual_plain"])
        residual = [issue for issue in new["issues"] if "残留测试" in str(issue.get("snippet"))]
        self.assertTrue(residual, new["issues"])
        located = [issue for issue in residual if issue.get("position")]
        self.assertTrue(located, residual)
        position = located[0]["position"]
        self.assertEqual(position.get("section_path"), ["第一章 总则"])
        if not position.get("output"):
            self.assertEqual(position.get("paragraph"), 5)

    def test_translation_only_smart(self) -> None:
        self._compare("translation_only_smart")

    def test_auto_source_smart(self) -> None:
        self._compare("auto_source_smart")

    def test_full_review(self) -> None:
        new = self._compare("full_review")
        # 全文审校真的走到了，而且改动写进了文件。
        self.assertTrue(any("(rev)".encode() in data for files in new["outputs"].values() for data in files.values()))

    def test_french_typography(self) -> None:
        new = self._compare("french_typography")
        # 排印规则（Q7）真的走到了：法文冒号、问号前换成不换行空格（没有就至少跑通）。
        self.assertTrue(new["outputs"])

    def test_translation_only_auto(self) -> None:
        self._compare("translation_only_auto")

    def test_no_headers(self) -> None:
        self._compare("no_headers")


# ── 登记表里 Word 这几行的规矩 ─────────────────────────────────────────────────


def _word_sheet(**facts: Any) -> list[str]:
    base: dict[str, Any] = dict(
        target_lang="fr",
        source_lang="zh",
        mode="translation_only",
        smart=True,
        labels=frozenset({"paragraph", "table_cell", "header_footer"}),
        fmt="word",
    )
    base.update(facts)
    return step_sheet(TaskFacts(**base), scope=DedupScope.TASK).ids()


def test_word_sheet_follows_the_old_word_order() -> None:
    # 旧流程的先后：分流 → 记忆库 → 上下文/提示词 → 统一译法 → 送模型（含未采用词条的落账）→ 残留修复
    # → 短句统一用词 → 标题用词复查 → 全文审校 → 页码统一 → 表格一格对行 → 标题归一 → 排印
    # → 关键信息 → 存记忆库 → 短词入库。页眉页脚专用通道在核心交回之后由 Word 自己做。
    assert _word_sheet() == [
        "R1.4", "R3.5", "R4.9", "R4.10", "R7.1", "R6.2", "R7.2", "R7.3", "R7.7",
        "R7.4", "R6.8", "R7.5", "Q7", "R6.12", "R5.12", "R9.1", "R9.5",
    ]  # fmt: skip


def test_word_only_rows_follow_labels_and_mode() -> None:
    # 表格一格对行：只在仅译文、文档里有表格格子时；页码统一：只在有页眉页脚时（旧流程里这两步碰到
    # 别的情况本来就什么都不做）。
    assert "R6.8" not in _word_sheet(mode="bilingual")
    assert "R6.8" not in _word_sheet(labels=frozenset({"paragraph", "header_footer"}))
    assert "R7.4" not in _word_sheet(labels=frozenset({"paragraph", "table_cell"}))


def test_excel_never_gets_the_word_rows_and_word_never_gets_the_excel_rows() -> None:
    word = set(_word_sheet())
    excel = set(_word_sheet(fmt="excel", labels=frozenset()))
    assert not {"R7.2", "R7.3", "R7.4", "R6.8"} & excel
    assert not {"R5.11", "R5.8", "R2.2"} & word
    assert check_registry() == []
