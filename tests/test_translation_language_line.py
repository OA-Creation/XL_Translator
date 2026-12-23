"""翻译请求的最后都写一次译文语言：带编号返回的长提示词里只说一次时，Claude Haiku 会整批译成英语。"""

from __future__ import annotations

import pytest

from core.language_registry import build_custom_target_lang_code
from core.prompt_cache import append_batch_block, append_context_block, split_system
from engines.base_engine import BatchTranslateMixin, TranslationEngine, translation_system
from engines.ollama_engine import OllamaEngine
from tests.fixtures.model_answers import reply, texts_of

FRENCH = "译文语言：法文。这一批的每一条译文都必须写成法文，不要写成英文或别的语言。"
PROMPT = append_batch_block(append_context_block("规则", "文档说明"), "本批的前后文")


class _Engine(BatchTranslateMixin, TranslationEngine):
    def __init__(self, numbered: bool) -> None:
        self._numbered_return = numbered
        self.systems: list[str] = []

    def _call_api(self, system: str, user_msg: str) -> str:
        self.systems.append(system)
        return reply(user_msg, [f"T{i}" for i, _ in enumerate(texts_of(user_msg))])

    def chat(self, system: str, user: str) -> str:
        self.systems.append(system)
        return reply(user, [{"translation": "Bonjour", "source_lang": "zh"} for _ in texts_of(user)])


@pytest.mark.parametrize("numbered", [True, False])
@pytest.mark.parametrize("method", ["translate_batch", "translate_batch_with_sources"])
def test_every_batch_request_ends_with_the_target_language(numbered, method):
    engine = _Engine(numbered)
    getattr(engine, method)(["你好", "工期"], "fr", PROMPT)
    assert engine.systems
    for system in engine.systems:
        stable, volatile = split_system(system)
        assert volatile == f"本批的前后文\n\n{FRENCH}"
        assert "译文语言：" not in stable  # 缓存的固定段不变
        assert stable.endswith("文档说明")


def test_ollama_requests_end_with_the_target_language(monkeypatch):
    systems = []

    async def call(self, system, user_msg):
        systems.append(system)
        return reply(user_msg, ["Bonjour" for _ in texts_of(user_msg)])

    monkeypatch.setattr(OllamaEngine, "_call_ollama", call)
    OllamaEngine(concurrency=1).translate_batch(["你好"], "fr", PROMPT)
    assert [split_system(s)[1].endswith(FRENCH) for s in systems] == [True]


@pytest.mark.parametrize("target, name", [("en", "英文"), (build_custom_target_lang_code("美式英语"), "美式英语")])
def test_a_target_that_may_be_english_is_never_told_to_avoid_english(target, name):
    line = split_system(translation_system("规则", "格式", target))[1]
    assert line == f"译文语言：{name}。这一批的每一条译文都必须写成{name}，不要写成别的语言。"


@pytest.mark.parametrize("target", ["EN", "English", "英语", "英文", " en ", "en-US", "en_US"])
def test_english_aliases_are_not_told_to_avoid_english(target):
    line = split_system(translation_system("规则", "格式", target))[1]
    assert line.endswith("不要写成别的语言。")


def test_traditional_chinese_uses_its_short_name():
    line = split_system(translation_system("规则", "格式", "zh-Hant"))[1]
    assert line.startswith("译文语言：繁體中文。")
