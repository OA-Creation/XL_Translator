"""全文审校接进「按文件」的走法（R7.7，``core.translation_core.rules_text.full_review``；整体审查 12-05 第 6 条）。

用假模型把一份文本（``ext:text``）真的翻一遍：
- 审校改动写进成品，任务详情的「全文审校改动」一节有位置；记忆库命中的只读不改；
- 「复核译文」写回时不再审校（不调模型），没改时输出逐字节相同。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import zlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from core import tm_manager
from core.api_config_check import ApiConfigCheckResult
from core.review_edit import store
from core.translation_core.hooks import DedupScope, Position
from core.translation_core.registry import REGISTRY, check_registry
from tests.app_data_isolation import IsolatedAppDataTestCase

# 这个文件测的就是全文审校本身：不让 tests/conftest.py 把 run_step 换掉。
pytestmark = pytest.mark.full_review

REVIEWER = "你是严谨的译审"
PARAGRAPHS = [
    f"{word}：这是一段用来测试全文审校的说明文字，内容足够长，前后几段讲的是同一件事情。"
    for word in ("钢筋", "栏杆", "混凝土", "扶手", "横杆", "墙面")
]
CALLS: list[str] = []


_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _en(text: str) -> str:
    return f"Paragraph {_LETTERS[zlib.crc32(text.encode()) % 26]} explains the same matter as the others."


class ReviewEngine:
    """确定的假模型：翻译加前缀；全文审校时把每个窗口里第一条能改的加上「(rev)」。"""

    engine_name = "full-review-by-file/mock"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        CALLS.extend(texts)
        return {text: _en(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        CALLS.extend(texts)
        return [TranslationLanguageResult(t, _en(t), source_lang="zh", target_lang=target_lang) for t in texts]

    def chat(self, system: str, user: str) -> str:
        CALLS.append(f"chat:{system[:6]}")
        try:
            payload = json.loads(user)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and "items" in payload and str(system).startswith(REVIEWER):
            first = next((item for item in payload["items"] if not item.get("readonly")), None)
            changes = [] if first is None else [
                {"id": first["id"], "type": "用词不一", "reason": "前后不一", "translation": f"{first['translation']} (rev)"}
            ]
            return json.dumps({"changes": changes}, ensure_ascii=False)
        if isinstance(payload, dict) and "items" in payload:
            return json.dumps({"results": [{"id": i["id"], "verdict": "same", "reason": ""} for i in payload["items"]]})
        return "测试文档"


class FullReviewByFileTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        CALLS.clear()
        ok = ApiConfigCheckResult(ok=True)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("api.surfaces.base.check_translation_api_config", return_value=ok))
        stack.enter_context(patch("core.engine_dispatcher.build_role_engine", return_value=ReviewEngine()))
        # 小测验的结论按模型存在应用数据里；这里当它已通过。
        stack.enter_context(patch("core.review_quiz.model_can_review", return_value=(True, {})))
        self.stack = stack
        from api.app import create_app

        self.client = stack.enter_context(TestClient(create_app()))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _source(self, name: str = "a.txt") -> Path:
        path = self.root / name
        path.write_text("\n\n".join(PARAGRAPHS) + "\n", encoding="utf-8")
        return path

    def _run(self, path: Path) -> dict:
        response = self.client.post(
            "/api/tasks",
            json={"surface": "ext:text", "source_path": str(path), "options": {"target_lang": "en", "source_lang": "zh"}},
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

    def _output(self, status: dict) -> Path:
        ledger = store.load_ledger(status["task_id"])
        assert ledger is not None
        return Path(ledger["files"][0]["output_path"])

    def _clear_memory(self) -> None:
        with sqlite3.connect(self.app_data_dir / "tm.db") as connection:
            connection.execute("DELETE FROM tm_entries")

    def test_writes_review_changes_and_reports_them(self) -> None:
        status = self._run(self._source())
        self.assertTrue(any(call.startswith(f"chat:{REVIEWER[:6]}") for call in CALLS))
        text = self._output(status).read_text(encoding="utf-8")
        self.assertIn("(rev)", text)
        section = status["result"]["full_review"]
        self.assertTrue(section["changes"])
        self.assertTrue(all(change["location"] for change in section["changes"]))
        self.assertEqual(sum("(rev)" in change["after"] for change in section["changes"]), len(section["changes"]))

    def test_memory_hits_are_read_only(self) -> None:
        tm_manager.insert_batch([(PARAGRAPHS[0], "Memory first paragraph")], "zh-en", 500, engine_name="seed")
        status = self._run(self._source())
        text = self._output(status).read_text(encoding="utf-8")
        self.assertIn("Memory first paragraph", text)
        self.assertNotIn("Memory first paragraph (rev)", text)

    def test_review_edit_rewrite_replays_without_the_model(self) -> None:
        status = self._run(self._source())
        output = self._output(status)
        before = output.read_bytes()
        self.assertIn(b"(rev)", before)
        from core.review_edit.rewrite import rewrite

        CALLS.clear()
        rewrite(status["task_id"], build_runner=self.client.app.state.task_manager.build_review_runner)
        self.assertEqual(CALLS, [], "写回不能调用模型（审校也不再做）")
        self.assertEqual(output.read_bytes(), before)


def test_registered_for_the_file_flow() -> None:
    assert check_registry() == []
    rows = [rule for rule in REGISTRY if rule.id == "R7.7"]
    assert {rule.scope for rule in rows} == {DedupScope.TASK, DedupScope.FILE}
    by_file = next(rule for rule in rows if rule.scope is DedupScope.FILE)
    assert by_file.position is Position.WHOLE
    assert by_file.when.switch is None
    # 修复（含排印规则）之后、定稿检查之前。
    file_rules = [rule.id for rule in REGISTRY if rule.scope is DedupScope.FILE]
    assert file_rules.index("Q7") < file_rules.index("R7.7") < file_rules.index("R5.11")


def test_rewrite_run_waits_for_runner_thread_cleanup_before_returning() -> None:
    """写回收到 DoneMsg 后要等执行器线程跑完 finally 收尾，避免 Windows 删除临时目录撞上 .store.lock。"""
    import queue
    import threading

    from core.review_edit.rewrite import _run
    from core.task_runner_messages import DoneMsg

    finished = threading.Event()

    class _SlowFinallyRunner:
        def __init__(self) -> None:
            self._queue: queue.Queue[object] = queue.Queue()
            self._thread: threading.Thread | None = None

        def start(self) -> None:
            def _worker() -> None:
                self._queue.put(
                    DoneMsg(
                        output_dir="",
                        file_results=[],
                        elapsed_sec=0.0,
                        tm_hit_count=0,
                        api_call_count=0,
                    )
                )
                time.sleep(0.08)
                finished.set()

            self._thread = threading.Thread(target=_worker, daemon=True)
            self._thread.start()

        def stop(self) -> None:
            return

        def needs_poll(self) -> bool:
            return (self._thread is not None and self._thread.is_alive()) or not self._queue.empty()

        def get_message(self, timeout: float = 0.05):
            try:
                return self._queue.get(timeout=timeout)
            except queue.Empty:
                return None

    msg = _run(_SlowFinallyRunner(), stop_requested=None)
    assert isinstance(msg, DoneMsg)
    assert finished.is_set()
