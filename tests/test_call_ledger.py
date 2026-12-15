"""账本（core.call_ledger，细则第二节 / 工作包 0b）。

验收条目就是这里的测试：
  - 每次模型调用一行：用途、模型和主机、条数、折算字数、输入/输出/缓存 token、
    排队和请求时间、结果（采用 / 作废 + 原因）、当时的并发档位；
  - 服务商不返回用量时按折算字数估，并标明是估的；
  - 回答用不了（格式不对、条数不对）的调用记作废；规则没过、后来没采用的几条另记
    一行，汇总时那次调用算「只采用了一部分」；
  - 线程池里发的调用也记进同一本账；包装引擎转手只记一次；故障切换两次都记；
  - 不记任何原文和译文；
  - 写盘失败不影响翻译；过程目录建好之前的调用补写进去；
  - 各阶段用时、等模型的时间（并发的请求不重复算）。
"""

from __future__ import annotations

import json
import queue
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from core import call_ledger
from core.api_scheduler import WeightedApiScheduler
from core.call_ledger import (
    LEDGER_FILENAME,
    CallLedger,
    folded_length,
    format_timing_summary,
    format_usage_summary,
    ledger_purpose,
    task_ledger,
)
from core.engine_dispatcher import translate_texts
from core.prompt_cache import carry_meter, record_usage
from core.runner_base import BaseTaskRunner
from core.task_runner_messages import DoneMsg, ProgressMsg
from core.text_transport import TextTransportError
from engines.base_engine import BatchTranslateMixin, TranslationEngine


@pytest.fixture(autouse=True)
def _legacy_array_format(monkeypatch):
    """这里的假模型按旧格式（字符串数组）回答，账本的各种算法也按旧格式写死了条数。
    带编号返回（工作包 2b）下账本记缺条、不把收下一部分的那次算作废，见 tests/test_numbered_batch.py。"""
    monkeypatch.setattr("engines.base_engine.numbered_for", lambda _engine: False)

SECRET_SOURCE = "机密原文甲乙丙"
SECRET_ANSWER = "TOP-SECRET-ANSWER"


class _FakeHttpEngine(BatchTranslateMixin, TranslationEngine):
    """像 OpenAI 引擎一样：``_call_api`` 发一次请求，返回原始文字。"""

    _response_label = "Fake"

    def __init__(self, answer=None, *, usage=None, error=None, delay=0.0, model="gpt-6-luna",
                 base_url="https://relay.example.com/v1"):
        self._model = model
        self._base_url = base_url
        self.answer = answer
        self.usage = usage
        self.error = error
        self.delay = delay
        self.calls = 0
        self.lock = threading.Lock()

    def _call_api(self, system: str, user_msg: str) -> str:
        with self.lock:
            self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if self.usage is not None:
            record_usage(self.usage)
        if callable(self.answer):
            return self.answer(json.loads(user_msg))
        if self.answer is not None:
            return self.answer
        texts = json.loads(user_msg)
        return json.dumps([f"T:{text}" for text in texts], ensure_ascii=False)

    def chat(self, system: str, user: str) -> str:
        return self._call_api(system, user)


class _Wrapper(TranslationEngine):
    """转手给里面引擎的包装引擎（记忆库、格式标记那种）。"""

    def __init__(self, inner):
        self.inner = inner

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return self.inner.translate_batch(texts, target_lang, system_prompt, source_lang=source_lang)


class _Failover(TranslationEngine):
    """第一个连接出错就换第二个（core.failover_engine 那种）。"""

    def __init__(self, first, second):
        self.first, self.second = first, second

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        try:
            return self.first.translate_batch(texts, target_lang, system_prompt, source_lang=source_lang)
        except Exception:  # noqa: BLE001 - the test double fails over on anything
            return self.second.translate_batch(texts, target_lang, system_prompt, source_lang=source_lang)


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _calls(path: Path) -> list[dict]:
    return [row for row in _rows(path) if "type" not in row]


class LedgerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)

    def open_ledger(self) -> CallLedger:
        context = task_ledger()
        ledger = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        ledger.attach(self.dir)
        return ledger

    @property
    def path(self) -> Path:
        return self.dir / LEDGER_FILENAME


class FoldedLengthTests(unittest.TestCase):
    def test_cjk_counts_one_each_and_other_scripts_three_to_one(self) -> None:
        self.assertEqual(folded_length("中文"), 2)
        self.assertEqual(folded_length("かなカナ한국"), 6)
        self.assertEqual(folded_length("abc"), 1)
        self.assertEqual(folded_length("abcd"), 2)
        self.assertEqual(folded_length("水泥 cement"), 2 + 3)  # 空格也算一个字符
        self.assertEqual(folded_length(""), 0)
        self.assertEqual(folded_length(None), 0)


class OneRowPerCallTests(LedgerTestCase):
    def test_a_call_records_usage_model_host_items_and_no_text(self) -> None:
        ledger = self.open_ledger()
        engine = _FakeHttpEngine(
            usage={"prompt_tokens": 120, "completion_tokens": 30, "prompt_tokens_details": {"cached_tokens": 64}}
        )
        result = engine.translate_batch([SECRET_SOURCE, "门"], "en", "system")
        self.assertEqual(result[SECRET_SOURCE], f"T:{SECRET_SOURCE}")

        (row,) = _calls(self.path)
        self.assertEqual(row["purpose"], "translate")
        self.assertEqual(row["model"], "gpt-6-luna")
        self.assertEqual(row["host"], "relay.example.com")
        self.assertEqual(row["items"], 2)
        self.assertEqual(row["chars"], folded_length(SECRET_SOURCE) + 1)
        self.assertEqual((row["in"], row["out"], row["cached"]), (120, 30, 64))
        self.assertFalse(row["est"])
        self.assertEqual(row["result"], "adopted")
        self.assertEqual(row["reason"], "")
        self.assertGreaterEqual(row["req"], 0)
        self.assertEqual(ledger.summary()["calls"], 1)
        # 不记任何原文和译文
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET_SOURCE, text)
        self.assertNotIn("T:", text)

    def test_missing_usage_is_estimated_from_folded_length_and_marked(self) -> None:
        self.open_ledger()
        engine = _FakeHttpEngine(answer=json.dumps([SECRET_ANSWER]))
        engine.translate_batch(["门窗"], "en", "系统")

        (row,) = _calls(self.path)
        self.assertTrue(row["est"])
        self.assertGreater(row["in"], 0)
        self.assertEqual(row["out"], folded_length(json.dumps([SECRET_ANSWER])))
        self.assertIsNone(row["cached"])
        self.assertNotIn(SECRET_ANSWER, self.path.read_text(encoding="utf-8"))

    def test_output_tokens_from_responses_and_anthropic_shapes(self) -> None:
        self.open_ledger()
        _FakeHttpEngine(usage={"input_tokens": 50, "output_tokens": 7,
                               "input_tokens_details": {"cached_tokens": 10}}).translate_batch(["a"], "en", "s")
        _FakeHttpEngine(usage={"input_tokens": 5, "cache_read_input_tokens": 40, "output_tokens": 9}).translate_batch(
            ["b"], "en", "s"
        )
        first, second = _calls(self.path)
        self.assertEqual((first["in"], first["out"], first["cached"]), (50, 7, 10))
        self.assertEqual((second["in"], second["out"], second["cached"]), (45, 9, 40))

    def test_no_ledger_means_no_effect(self) -> None:
        engine = _FakeHttpEngine()
        self.assertEqual(engine.translate_batch(["a"], "en", "s"), {"a": "T:a"})
        self.assertFalse(self.path.exists())


class DiscardedCallTests(LedgerTestCase):
    def test_unparseable_answer_is_discarded_as_bad_format(self) -> None:
        self.open_ledger()
        with self.assertRaises(ValueError):
            _FakeHttpEngine(answer="this is not json").translate_batch(["a", "b"], "en", "s")
        (row,) = _calls(self.path)
        self.assertEqual((row["result"], row["reason"]), ("discarded", "bad_format"))

    def test_wrong_number_of_entries_is_discarded_as_count_mismatch(self) -> None:
        self.open_ledger()
        with self.assertRaises(ValueError):
            _FakeHttpEngine(answer='["only one"]').translate_batch(["a", "b"], "en", "s")
        (row,) = _calls(self.path)
        self.assertEqual((row["result"], row["reason"]), ("discarded", "count_mismatch"))

    def test_transport_failures_are_named(self) -> None:
        self.open_ledger()
        request = httpx.Request("POST", "https://relay.example.com/v1/chat/completions")
        failures = [
            (TextTransportError("slow", kind="read_timeout"), "timeout"),
            (TextTransportError("cut", kind="truncated"), "truncated"),
            (httpx.HTTPStatusError("429", request=request, response=httpx.Response(429, request=request)),
             "rate_limited"),
            (httpx.HTTPStatusError("502", request=request, response=httpx.Response(502, request=request)),
             "server_error"),
            (httpx.HTTPStatusError("401", request=request, response=httpx.Response(401, request=request)),
             "rejected"),
        ]
        for error, _reason in failures:
            with self.assertRaises(Exception):
                _FakeHttpEngine(error=error).translate_batch(["a"], "en", "s")
        self.assertEqual([row["reason"] for row in _calls(self.path)], [reason for _e, reason in failures])
        self.assertTrue(all(row["result"] == "discarded" for row in _calls(self.path)))

    def test_wrapper_engine_counts_once_and_failover_counts_both(self) -> None:
        self.open_ledger()
        _Wrapper(_FakeHttpEngine()).translate_batch(["a"], "en", "s")
        self.assertEqual(len(_calls(self.path)), 1)

        broken = _FakeHttpEngine(answer="garbage", model="first-model")
        working = _FakeHttpEngine(model="second-model")
        self.assertEqual(_Failover(broken, working).translate_batch(["a"], "en", "s"), {"a": "T:a"})
        rows = _calls(self.path)[1:]
        self.assertEqual([(r["model"], r["result"], r["reason"]) for r in rows],
                         [("first-model", "discarded", "bad_format"), ("second-model", "adopted", "")])


class PurposeTests(LedgerTestCase):
    def test_purpose_defaults_and_overrides(self) -> None:
        self.open_ledger()
        engine = _FakeHttpEngine(answer='{"ok": true}')
        engine.chat("s", '{"items": [1, 2, 3]}')
        with ledger_purpose("review"):
            engine.chat("s", "plain question")
        first, second = _calls(self.path)
        self.assertEqual((first["purpose"], first["items"]), ("other", 3))
        self.assertEqual((second["purpose"], second["items"]), ("review", 1))

    def test_purpose_and_ledger_follow_into_worker_threads(self) -> None:
        self.open_ledger()
        engine = _FakeHttpEngine()

        def work():
            engine.translate_batch(["x"], "en", "s")

        with ledger_purpose("repair"):
            thread = threading.Thread(target=carry_meter(work))
            thread.start()
            thread.join()
        (row,) = _calls(self.path)
        self.assertEqual(row["purpose"], "repair")


class DispatcherTests(LedgerTestCase):
    def test_concurrent_batches_each_get_a_row_with_queue_and_concurrency(self) -> None:
        ledger = self.open_ledger()
        engine = _FakeHttpEngine(delay=0.02)
        texts = [f"条目{index}" for index in range(12)]
        scheduler = WeightedApiScheduler(3)
        result = translate_texts(texts, engine, "en", "system", batch_size=2, concurrency=3,
                                 api_scheduler=scheduler, review=False)
        self.assertEqual(len(result), 12)
        rows = _rows(self.path)
        plans = [row for row in rows if row.get("type") == "plan"]
        calls = _calls(self.path)
        self.assertEqual(len(calls), engine.calls)
        self.assertEqual(len(calls), 6)
        self.assertEqual(plans[0]["batches"], 6)
        self.assertEqual(plans[0]["batch_items"], 2)
        self.assertEqual(plans[0]["conc"], 3)
        self.assertTrue(all(row["conc"] == 3 for row in calls))
        self.assertTrue(all(row["queue"] is not None for row in calls))
        summary = ledger.summary()
        # 三批同时在路上：等模型的时间按「至少一个在路上」算，比六次请求时间加起来短
        total_requests = sum(row["req"] for row in calls)
        self.assertLess(summary["model_wait"]["total"], total_requests)
        self.assertGreater(summary["model_wait"]["total"], 0)

    def test_split_after_bad_answer_records_the_discarded_attempt(self) -> None:
        ledger = self.open_ledger()
        state = {"first": True}

        def answer(texts):
            if state["first"]:
                state["first"] = False
                return json.dumps(texts[:1])  # 条数不对
            return json.dumps([f"T:{t}" for t in texts], ensure_ascii=False)

        engine = _FakeHttpEngine(answer=answer)
        with patch("core.engine_dispatcher._backoff_sleep"):
            result = translate_texts(["甲", "乙"], engine, "en", "s", batch_size=5, concurrency=1, review=False)
        self.assertEqual(result, {"甲": "T:甲", "乙": "T:乙"})
        calls = _calls(self.path)
        self.assertEqual([(r["result"], r["reason"]) for r in calls],
                         [("discarded", "count_mismatch"), ("adopted", ""), ("adopted", "")])
        summary = ledger.summary()
        self.assertEqual((summary["calls"], summary["discarded"]), (3, 1))
        self.assertEqual(summary["reasons"], {"count_mismatch": 1})
        self.assertGreater(summary["discarded_share"], 0)

    def test_rule_failure_makes_the_call_partly_adopted(self) -> None:
        ledger = self.open_ledger()
        bad = "坏掉的门窗"
        engine = _FakeHttpEngine(answer=lambda texts: json.dumps(
            [t if t == bad else f"T:{t}" for t in texts], ensure_ascii=False))
        result = translate_texts(["好", bad], engine, "en", "s", batch_size=5, concurrency=1, review=False)
        self.assertEqual(result[bad], bad)  # 规则没过（原样退回），恢复原文：原来的行为不变
        amends = [row for row in _rows(self.path) if row.get("type") == "amend"]
        self.assertEqual(len(amends), 1)
        self.assertEqual((amends[0]["rejected"], amends[0]["reason"]), (1, "rule_failed"))
        summary = ledger.summary()
        self.assertEqual((summary["calls"], summary["discarded"], summary["partial"]), (1, 0, 1))
        self.assertAlmostEqual(summary["discarded_share"], 0.5, places=2)
        line = format_usage_summary(summary)
        self.assertIn("1 次部分采用", line)
        self.assertIn("规则不过 1", line)


class FileTests(LedgerTestCase):
    def test_calls_before_the_process_directory_are_written_once_it_exists(self) -> None:
        with task_ledger() as ledger:
            _FakeHttpEngine().translate_batch(["a"], "en", "s")
            self.assertFalse(self.path.exists())
            ledger.attach(self.dir)
            _FakeHttpEngine().translate_batch(["b"], "en", "s")
        rows = _rows(self.path)
        self.assertEqual(rows[0]["type"], "task")
        self.assertEqual(rows[0]["schema"], 1)
        self.assertEqual([row["id"] for row in rows[1:]], [1, 2])

    def test_a_write_failure_never_breaks_translation(self) -> None:
        with task_ledger() as ledger:
            ledger.attach(self.dir / "missing" / "deeper")
            result = _FakeHttpEngine().translate_batch(["a"], "en", "s")
            self.assertEqual(result, {"a": "T:a"})
            self.assertEqual(ledger.summary()["calls"], 1)

    def test_row_is_small(self) -> None:
        self.open_ledger()
        _FakeHttpEngine(usage={"prompt_tokens": 1200, "completion_tokens": 300}).translate_batch(
            ["一段比较长的原文" * 20], "en", "s"
        )
        line = [line for line in self.path.read_text(encoding="utf-8").splitlines() if '"purpose"' in line][0]
        self.assertLess(len(line.encode("utf-8")), 300)


class SummaryFormatTests(unittest.TestCase):
    def test_usage_line(self) -> None:
        data = {"calls": 486, "discarded": 12, "partial": 0, "discarded_share": 0.031,
                "reasons": {"timeout": 8, "count_mismatch": 4}}
        self.assertEqual(
            format_usage_summary(data),
            "本次 486 次模型调用，其中 12 次作废，作废部分约占 3%（超时 8、条数不对 4）。",
        )
        self.assertEqual(format_usage_summary({"calls": 3}), "本次 3 次模型调用。")
        self.assertEqual(format_usage_summary({"calls": 0}), "")

    def test_timing_line(self) -> None:
        data = {
            "phases": [["读取文件", 3.21], ["翻译", 180.4], ["生成文件", 12.0]],
            "model_wait": {"total": 170.2, "by_purpose": {"translate": 150.1, "review": 15.0, "profile": 5.1}},
        }
        self.assertEqual(
            format_timing_summary(data),
            "各阶段用时：读取文件 3.2 秒，翻译 180 秒，生成文件 12.0 秒；"
            "其中等模型 170 秒（翻译 150、复查 15.0、文档说明 5.1）。",
        )

    def test_phase_seconds_and_wait_union(self) -> None:
        ledger = CallLedger()
        start = ledger.started
        ledger._phases = [("读取文件", start + 1.0), ("翻译", start + 3.0), ("读取文件", start + 5.0),
                          ("翻译", start + 6.0)]
        ledger._intervals = [(start + 3.0, start + 4.0, "translate"), (start + 3.5, start + 4.5, "translate"),
                             (start + 4.0, start + 4.2, "review")]
        with patch.object(ledger, "_clock", return_value=start + 8.0):
            data = ledger.summary()
        self.assertEqual(data["phases"], [["准备", 1.0], ["读取文件", 3.0], ["翻译", 4.0]])
        self.assertEqual(data["model_wait"]["total"], 1.5)
        self.assertEqual(data["model_wait"]["by_purpose"], {"translate": 1.5, "review": 0.2})


class _DemoRunner(BaseTaskRunner):
    def __init__(self, work_dir: Path, engine) -> None:
        self._init_runner_shell()
        self._key_overrides = {}
        self.work_dir = work_dir
        self.engine = engine

    def _run(self) -> None:
        from core.process_artifacts import ProcessArtifacts

        self._queue.put(ProgressMsg(1, 2, "读取文件", 0, 1))
        time.sleep(0.05)
        ProcessArtifacts.create("excel", self.work_dir, "demo")
        self._queue.put(ProgressMsg(2, 2, "翻译", 0, 1))
        self.engine.translate_batch(["门"], "en", "s")
        self._queue.put(DoneMsg(output_dir="", file_results=[], elapsed_sec=0.1, tm_hit_count=0, api_call_count=1))


class RunnerTests(LedgerTestCase):
    def _pump(self, runner) -> list:
        messages = []
        runner.start()
        while runner.needs_poll():
            message = runner.get_message(timeout=0.05)
            if message is not None:
                messages.append(message)
        return messages

    def test_runner_writes_the_ledger_into_its_process_directory_and_the_result(self) -> None:
        app_data = self.dir / "app"
        with patch("core.process_artifacts.APP_DATA_DIR", str(app_data)):
            runner = _DemoRunner(self.dir, _FakeHttpEngine(usage={"prompt_tokens": 10, "completion_tokens": 2}))
            messages = self._pump(runner)
        done = [m for m in messages if isinstance(m, DoneMsg)][0]
        self.assertEqual(done.ledger["calls"], 1)
        self.assertEqual(done.ledger["input_tokens"], 10)
        phase_names = [name for name, _seconds in done.ledger["phases"]]
        self.assertEqual([name for name in phase_names if name != "准备"], ["读取文件", "翻译"])
        (ledger_file,) = list((app_data / "logs" / "process").glob(f"*/{LEDGER_FILENAME}"))
        rows = _rows(ledger_file)
        self.assertEqual(rows[0]["type"], "task")
        self.assertEqual(rows[-1]["type"], "summary")
        self.assertEqual(len([row for row in rows if "type" not in row]), 1)

    def test_a_runner_started_inside_another_task_records_into_the_outer_ledger(self) -> None:
        outer_engine = _FakeHttpEngine()
        inner_engine = _FakeHttpEngine()
        app_data = self.dir / "app"
        with patch("core.process_artifacts.APP_DATA_DIR", str(app_data)), task_ledger() as outer:
            outer.attach(self.dir)
            outer_engine.translate_batch(["外"], "en", "s")
            inner = _DemoRunner(self.dir, inner_engine)
            messages = self._pump(inner)
            done = [m for m in messages if isinstance(m, DoneMsg)][0]
            self.assertEqual(done.ledger, {})  # 外层任务收尾时才汇总
            self.assertEqual(outer.summary()["calls"], 2)


class RealTransportTests(LedgerTestCase):
    """真的走 core.text_transport 发 HTTP（本机假服务），用量从响应里读。"""

    def test_openai_engine_over_http(self) -> None:
        from engines.openai_engine import OpenAIEngine

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length))
                texts = json.loads(body["messages"][-1]["content"])
                payload = {
                    "choices": [{"message": {"content": json.dumps([f"T:{t}" for t in texts])},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 77, "completion_tokens": 11,
                              "prompt_tokens_details": {"cached_tokens": 0}},
                }
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}/v1"
        self.open_ledger()
        with patch.dict("os.environ", {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}):
            engine = OpenAIEngine(api_key="k", model="relay-model", base_url=base, api_mode="chat")
            self.assertEqual(engine.translate_batch(["门"], "en", "s"), {"门": "T:门"})
        (row,) = _calls(self.path)
        self.assertEqual((row["model"], row["host"], row["in"], row["out"], row["cached"], row["est"]),
                         ("relay-model", "127.0.0.1", 77, 11, 0, False))


class ContextIsolationTests(unittest.TestCase):
    def test_slot_info_does_not_leak_without_a_ledger(self) -> None:
        call_ledger.note_slot(1.0, 4)
        self.assertIsNone(call_ledger._SLOT.get())

    def test_queue_message_types_unchanged(self) -> None:
        # 旧消息照样能构造；新字段有默认值
        self.assertEqual(DoneMsg("", [], 0.0, 0, 0).ledger, {})
        self.assertIsInstance(queue.Queue(), queue.Queue)


class AnswerParsedOutsideTheEngineTests(LedgerTestCase):
    def test_a_chat_answer_the_caller_cannot_parse_is_discarded(self) -> None:
        ledger = self.open_ledger()
        engine = _FakeHttpEngine(answer="not json at all")

        @call_ledger.with_purpose("mixed")
        def ask():
            raw = engine.chat("s", "q")
            json.loads(raw)

        with self.assertRaises(ValueError):
            ask()
        with call_ledger.ledger_purpose("review"):
            raw = engine.chat("s", "q")
            with self.assertRaises(ValueError), call_ledger.parsing_answer():
                json.loads(raw)
        summary = ledger.summary()
        self.assertEqual((summary["calls"], summary["discarded"]), (2, 2), self.path.read_text())
        self.assertEqual(summary["reasons"], {"bad_format": 2})
        amends = [row for row in _rows(self.path) if row.get("type") == "amend"]
        self.assertEqual([row["call"] for row in amends], [1, 2])

    def test_an_unrelated_error_does_not_discard_the_last_call(self) -> None:
        ledger = self.open_ledger()
        engine = _FakeHttpEngine(answer="{}")

        @call_ledger.with_purpose("terms")
        def work():
            engine.chat("s", "q")
            raise RuntimeError("disk full")

        with self.assertRaises(RuntimeError):
            work()
        self.assertEqual(ledger.summary()["discarded"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
