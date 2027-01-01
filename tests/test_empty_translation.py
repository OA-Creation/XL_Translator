"""A local model that answers "" for an item: asked again, and reported when it stays empty."""
from __future__ import annotations

import json

import pytest

from core import engine_dispatcher
from core.batch_errors import ResponseParseError
from engines import ollama_engine
from engines.base_engine import parse_response, parse_response_with_sources
from engines.ollama_engine import OllamaEngine


def _run(monkeypatch, answer) -> tuple[dict[str, str], engine_dispatcher.TranslationBatchRunStats]:
    async def call(self, system: str, user: str) -> str:
        return json.dumps([answer(text) for text in json.loads(user)], ensure_ascii=False)

    async def no_wait(_seconds) -> None:
        return None

    monkeypatch.setattr(OllamaEngine, "_call_ollama", call)
    monkeypatch.setattr(ollama_engine.asyncio, "sleep", no_wait)
    monkeypatch.setattr(engine_dispatcher, "_backoff_sleep", lambda *a, **k: None)
    stats = engine_dispatcher.TranslationBatchRunStats()
    engine = OllamaEngine("m", concurrency=1)
    result = engine_dispatcher.translate_texts(["阀门", "水泵"], engine, "en", "p", 5, 1, stats=stats, review=False)
    return result, stats


def test_an_item_that_stays_empty_is_reported(monkeypatch) -> None:
    result, stats = _run(monkeypatch, lambda text: "Valve" if text == "阀门" else "")
    assert result == {"阀门": "Valve", "水泵": "水泵"}
    assert stats.untranslated_sources == {"水泵"}


def test_a_full_answer_is_taken_as_it_is(monkeypatch) -> None:
    result, stats = _run(monkeypatch, lambda text: {"阀门": "Valve", "水泵": "Pump"}[text])
    assert result == {"阀门": "Valve", "水泵": "Pump"}
    assert stats.untranslated_count == 0


def test_only_an_empty_source_may_come_back_empty() -> None:
    assert parse_response([" "], '[""]') == {" ": ""}
    with pytest.raises(ResponseParseError):
        parse_response(["阀门"], '[" "]')


def test_automatic_source_language_reports_it_too(monkeypatch) -> None:
    """原文语言选「自动」（默认）时走的是另一条解析。"""

    def chat(self, system: str, user: str) -> str:
        answers = {"阀门": "Valve", "水泵": ""}
        return json.dumps(
            [{"translation": answers[text], "source_lang": "zh"} for text in json.loads(user)], ensure_ascii=False
        )

    monkeypatch.setattr(OllamaEngine, "chat", chat)
    monkeypatch.setattr(engine_dispatcher, "_backoff_sleep", lambda *a, **k: None)
    stats = engine_dispatcher.TranslationBatchRunStats()
    result = engine_dispatcher.translate_texts_with_sources(
        ["阀门", "水泵"], OllamaEngine("m", concurrency=1), "en", "p", 5, 1, stats=stats
    )
    assert {text: item.translation for text, item in result.items()} == {"阀门": "Valve", "水泵": "水泵"}
    assert stats.untranslated_sources == {"水泵"}
    assert parse_response_with_sources([""], '[{"translation": "", "source_lang": "zh"}]')[0].translation == ""
