"""A Claude address that never answers in time costs a handful of requests per batch, not hundreds."""
from __future__ import annotations

import json

import httpx
import tenacity

from core import engine_dispatcher, system_proxy, word_batching
from engines.claude_engine import ClaudeEngine
from settings import WordBatchSettings

TEXTS = [f"阀门{i}" for i in range(30)]


def _translate(monkeypatch, handler) -> tuple[int, engine_dispatcher.TranslationBatchRunStats]:
    sent = []

    def counted(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    monkeypatch.setattr(
        system_proxy, "http_client", lambda **kwargs: httpx.Client(transport=httpx.MockTransport(counted))
    )
    monkeypatch.setattr(ClaudeEngine._request_messages.retry, "wait", tenacity.wait_none())
    monkeypatch.setattr(engine_dispatcher, "_backoff_sleep", lambda *a, **k: None)
    stats = engine_dispatcher.TranslationBatchRunStats()
    engine_dispatcher.translate_texts(
        TEXTS, ClaudeEngine("made-up", "claude-sonnet-4", "https://a.example/v1"), "en", "p", 30, 1,
        stats=stats, item_retries=3, review=False,
    )
    return len(sent), stats


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


def test_a_service_that_never_answers_in_time_does_not_multiply_requests(monkeypatch) -> None:
    sent, stats = _translate(monkeypatch, _timeout)
    assert sent == 5
    assert stats.untranslated_count == len(TEXTS)


def test_word_batches_are_halved_once_too(monkeypatch) -> None:
    sent = []

    class NeverAnswers:
        engine_name = "made-up"

        def translate_batch(self, texts, *args, **kwargs):
            sent.append(len(texts))
            exc = httpx.ReadTimeout("timed out")
            exc.kind, exc.no_replay = "read_timeout", True  # type: ignore[attr-defined]
            raise exc

    monkeypatch.setattr(word_batching, "_wait_before_transient_retry", lambda *a, **k: True)
    got = word_batching.translate_word_texts(
        TEXTS, NeverAnswers(), "en", "p", WordBatchSettings(), 1, transient_retries=2  # type: ignore[arg-type]
    )
    assert got == {text: text for text in TEXTS}
    assert sum(sent) == len(TEXTS) * 4  # 每段：整批三次，拆开一次


def test_one_slow_answer_is_still_resent(monkeypatch) -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) == 1:
            return _timeout(request)
        items = json.loads(json.loads(request.content)["messages"][0]["content"])
        text = json.dumps({item["id"]: "Valve" for item in items})
        return httpx.Response(200, json={"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"})

    sent, stats = _translate(monkeypatch, handler)
    assert (sent, stats.untranslated_count) == (2, 0)


def test_a_short_overload_is_still_waited_out(monkeypatch) -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) <= 15:
            return httpx.Response(529, text="overloaded")
        items = json.loads(json.loads(request.content)["messages"][0]["content"])
        text = json.dumps({item["id"]: "Valve" for item in items})
        return httpx.Response(200, json={"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"})

    _sent, stats = _translate(monkeypatch, handler)
    assert stats.untranslated_count == 0
