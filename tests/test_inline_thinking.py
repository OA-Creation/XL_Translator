"""写进正文的思考过程（<think>…</think>）不能当成译文；别的回答一个字不变。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from core import engine_dispatcher, system_proxy
from core.batch_errors import ResponseParseError
from core.text_transport import TRUNCATED_ANSWER, TextTransportError
from engines import ollama_engine, openai_engine
from engines.ollama_engine import OllamaEngine
from engines.openai_engine import OpenAIEngine

SOURCE = "混凝土强度不得低于30MPa。"
DRAFT = json.dumps({"1": "The concrete strength may not exceed 30 MPa."})
RIGHT = "The concrete strength shall not be less than 30 MPa."
FINAL = json.dumps({"1": RIGHT})


def _engine(monkeypatch, *answers) -> OpenAIEngine:
    """``answers``：每次请求回的正文，或要抛的错误；用完后重复最后一个。"""
    left = list(answers)

    def request_text(**_request):
        answer = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(answer, Exception):
            raise answer
        return answer, None

    monkeypatch.setattr(openai_engine, "request_text", request_text)
    return OpenAIEngine("made-up", "m", "https://a.example/v1")


@pytest.mark.parametrize(
    "thinking",
    [
        f"<think>First try: {DRAFT} Wrong.</think>\n",
        f"<think>plan</think>\n<think>{DRAFT}</think>\n",
        f"Sure, as `json`: <think>{DRAFT}</think>",
        f"First try: {DRAFT}\nWrong.\n</think>\n",
        f"{DRAFT}</think> Here is the answer: ",
        f'{{"1": ...}} is the format. {DRAFT}</think>',
    ],
    ids=["one", "several", "words before", "closing mark only", "words after", "broken draft"],
)
def test_the_answer_after_the_thinking_is_used(monkeypatch, thinking):
    assert _engine(monkeypatch, thinking + FINAL).translate_batch([SOURCE], "en", "p") == {SOURCE: RIGHT}


@pytest.mark.parametrize(
    "text",
    [f"<think>{DRAFT}", f"<think>a</think><think>{DRAFT}", f"{DRAFT}</think>\n", f"{DRAFT}</think> I cannot translate this."],
    ids=["never closed", "second never closed", "nothing after", "no answer after"],
)
def test_thinking_without_an_answer_is_never_taken(monkeypatch, text):
    with pytest.raises(Exception) as caught:
        _engine(monkeypatch, text).translate_batch([SOURCE], "en", "p")
    assert "exceed" not in str(caught.value)


@pytest.mark.parametrize("partial", [f"<think>{DRAFT}", f"<think>{DRAFT}</think>", f"{DRAFT}</think> Here"])
@pytest.mark.parametrize("kind", [TRUNCATED_ANSWER, "incomplete"])
def test_cut_off_while_thinking_keeps_no_draft(monkeypatch, partial, kind):
    with pytest.raises(TextTransportError) as caught:
        _engine(monkeypatch, TextTransportError("cut", kind=kind, partial_text=partial)).translate_batch([SOURCE], "en", "p")
    assert "exceed" not in caught.value.partial_text


def test_finished_items_after_the_thinking_are_kept_when_cut_off(monkeypatch):
    partial = f'<think>{DRAFT}</think>{{"1": "one", "2": "tw'
    engine = _engine(
        monkeypatch, TextTransportError("cut", kind=TRUNCATED_ANSWER, partial_text=partial), json.dumps({"2": "two"})
    )
    assert engine.translate_batch(["甲", "乙"], "en", "p") == {"甲": "one", "乙": "two"}


def test_marks_that_are_part_of_the_source_are_kept(monkeypatch):
    source = "请写 <think> 和 </think> 标记。"
    answer = "Write the <think> and </think> marks."
    assert _engine(monkeypatch, json.dumps({"1": answer})).translate_batch([source], "en", "p") == {source: answer}


@pytest.mark.parametrize("text", [FINAL, "  plain words\n", "```json\n" + FINAL + "\n```"])
def test_an_answer_without_marks_is_unchanged(monkeypatch, text):
    assert _engine(monkeypatch, text).chat("s", "u") == text


@pytest.mark.parametrize(("content", "expected"), [(f"<think>{DRAFT}</think>ok", "ok"), ("ok", "ok"), (f"<think>{DRAFT}", None)])
def test_ollama_answers_follow_the_same_rule(monkeypatch, content, expected):
    def reply(_request):
        return httpx.Response(200, json={"message": {"content": content}})

    monkeypatch.setattr(
        system_proxy, "async_client", lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(reply))
    )
    call = OllamaEngine("m", concurrency=1)._call_ollama("s", "u")
    if expected is None:
        with pytest.raises(ResponseParseError):
            asyncio.run(call)
    else:
        assert asyncio.run(call) == expected


def _ollama(monkeypatch, answer):
    """``answer(第几次, 原文列表)`` 给出正文；返回 (引擎, 每次问了几条)。"""
    asked: list[int] = []

    def reply(request):
        texts = json.loads(json.loads(request.content)["messages"][1]["content"])
        asked.append(len(texts))
        return httpx.Response(200, json={"message": {"content": answer(len(asked), texts)}})

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(
        system_proxy, "async_client", lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(reply))
    )
    monkeypatch.setattr(ollama_engine.asyncio, "sleep", no_wait)
    monkeypatch.setattr(engine_dispatcher, "_backoff_sleep", lambda *_a, **_k: None)
    return OllamaEngine("m", concurrency=1), asked


def test_ollama_asks_again_when_there_was_only_thinking(monkeypatch):
    engine, asked = _ollama(monkeypatch, lambda n, texts: "<think>long" if n == 1 else json.dumps(["Valve", "Pump"]))
    assert engine.translate_batch(["阀门", "水泵"], "en", "p") == {"阀门": "Valve", "水泵": "Pump"}
    assert asked == [2, 2]


@pytest.mark.parametrize("route", ["ollama", "openai"])
def test_a_batch_that_only_thinks_is_split(monkeypatch, route):
    """一批太大、思考写满了没写出答案：拆小了就能译出来。"""
    names = {"阀门": "Valve", "水泵": "Pump"}
    if route == "ollama":
        engine, asked = _ollama(
            monkeypatch, lambda _n, texts: "<think>long" if len(texts) > 1 else json.dumps([names[texts[0]]])
        )
    else:
        asked = []

        def request_text(**request):
            items = json.loads(request["user"])
            asked.append(len(items))
            return ("<think>long" if len(items) > 1 else json.dumps({"1": names[items[0]["text"]]})), None

        monkeypatch.setattr(openai_engine, "request_text", request_text)
        monkeypatch.setattr(engine_dispatcher, "_backoff_sleep", lambda *_a, **_k: None)
        engine = OpenAIEngine("made-up", "m", "https://a.example/v1")
    result = engine_dispatcher.translate_texts(list(names), engine, "en", "p", 5, 1, review=False)
    assert result == names
    assert asked[-2:] == [1, 1]
    if route == "ollama":
        assert asked.count(2) % ollama_engine.RETRY_MAX_ATTEMPTS == 0
