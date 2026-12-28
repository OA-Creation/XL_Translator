"""第二版翻译提示词（core/prompt_v2.py，开关 prompt_brief，默认关）。"""

from __future__ import annotations

import json

import pytest

from config import CORE_TRANSLATION_PROMPT
from core import prompt_v2
from core.context_pack import with_context_note
from core.document_profile import append_profile, request_document_profile
from core.engine_dispatcher import get_system_prompt
from core.internal_switches import PROMPT_V2, env_name, is_enabled
from core.prompt_cache import append_batch_block, split_system
from core.residual_repair import build_surgical_repair_messages
from core.translation_core.rules_qa import QaIssue, build_qa_correction_prompt
from core.translation_review import ReviewItem, build_review_prompt, retranslation_hint, review_translations
from core.unit_order import with_order_note
from core.word_task_runner import _build_word_batch_prompt, _build_word_retry_prompt
from engines.base_engine import TranslationEngine, translation_system
from settings import AppSettings


@pytest.fixture
def v2(monkeypatch):
    monkeypatch.setenv(env_name(PROMPT_V2), "1")


class _Engine(TranslationEngine):
    def __init__(self, answer: str = "{}") -> None:
        self.answer = answer
        self.calls: list[tuple[str, str]] = []

    @property
    def engine_name(self) -> str:
        return "openai/test"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {}

    def chat(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        return self.answer


def test_off_by_default():
    assert not is_enabled(PROMPT_V2)
    assert get_system_prompt(AppSettings(), target_lang="fr", source_lang="zh") == CORE_TRANSLATION_PROMPT
    assert "document_note" not in retranslation_hint("上一稿", ["漏译"])
    assert prompt_v2.brief_of(append_profile("规则", "说明")) == ""


def test_core_rules_fit_the_language_pair(v2):
    to_french = get_system_prompt(AppSettings(), target_lang="fr", source_lang="zh")
    to_chinese = get_system_prompt(AppSettings(), target_lang="zh", source_lang="fr")
    assert "「万」「亿」" in to_french and "音译（原文）" not in to_french
    assert "「万」「亿」" not in to_chinese and "音译（原文）" in to_chinese
    # 原文语言还没定时，中文原文的规则也要在
    assert "「万」「亿」" in get_system_prompt(AppSettings(), target_lang="en", source_lang="auto")


def test_every_template_formats():
    names = {"source_lang_name": "中文", "target_lang_name": "法文"}
    numbered = prompt_v2.TASK_NUMBERED.format(**names)
    assert '{"1": "……", "2": "……"}' in numbered
    for template in (prompt_v2.TASK_ARRAY, prompt_v2.TASK_NUMBERED_WITH_SOURCE, prompt_v2.TASK_ARRAY_WITH_SOURCE):
        text = template.format(**names)
        assert "翻译为法文" in text and "{{" not in text
    assert "法文" in prompt_v2.PROFILE_SYSTEM.format(target="法文")


def test_word_prompts_repeat_nothing_and_keep_the_fixed_part(v2):
    base = append_profile(with_context_note(with_order_note("规则")), "说明")
    assert _build_word_batch_prompt(base) == base
    stable, _ = split_system(base)
    retry_stable, retry_batch = split_system(_build_word_retry_prompt(base))
    assert retry_stable == stable
    assert retry_batch == prompt_v2.WORD_RETRY


def test_revisions_stay_out_of_the_cached_part(v2):
    base = append_profile("规则", "说明")
    stable, _ = split_system(translation_system(base, "格式", "fr"))
    qa = build_qa_correction_prompt(base, "旧译文", [QaIssue("unit", "", "单位漏了")])
    for prompt in (qa, base + retranslation_hint("旧译文", ["单位漏了"], source="原文")):
        fixed, batch = split_system(translation_system(prompt, "格式", "fr"))
        assert fixed == stable
        assert "旧译文" in batch and "单位漏了" in batch
        assert batch.rstrip().endswith("不要写成英文或别的语言。")


def test_reviewers_get_the_conventions_and_the_brief(v2):
    prompt = append_batch_block(append_profile("规则", "乙方 = 承包商"), "本批词条")
    brief = prompt_v2.brief_of(prompt)
    assert "乙方 = 承包商" in brief and "本批词条" not in brief
    assert prompt_v2.REVIEW_CONVENTIONS in build_review_prompt()
    engine = _Engine('{"results":[{"id":"1","verdict":"equivalent","reason":"","problems":[]}]}')
    review_translations(
        engine, [ReviewItem("1", "乙方", "Contractor", "")], source_lang="zh", target_lang="en", document_note=brief
    )
    assert json.loads(engine.calls[0][1])["document_note"] == brief


def test_surgical_repair_does_not_assume_chinese(v2):
    system, _ = build_surgical_repair_messages("原文", "译文", ["reste"], "zh")
    assert "中文源文" not in system and '{"repaired"' in system


def test_profile_sample_keeps_document_order_and_definitions(v2):
    short = ["第二条", "第一条", "第二条", "12"]
    assert prompt_v2.profile_sample(short) == ["第二条", "第一条"]
    texts = [f"第{i}段普通文字" + "内容" * 40 for i in range(300)]
    texts[200] = "丙方（以下简称服务商）负责供货" + "内容" * 40
    sample = prompt_v2.profile_sample(texts)
    assert sum(len(line) + 1 for line in sample) <= 6000
    positions = [texts.index(line) for line in sample]
    assert positions == sorted(positions) and 200 in positions and positions[-1] > 250


def test_profile_request_uses_the_structured_brief(v2):
    engine = _Engine("文档：合同\n各方：乙方 → contractor\n" + "很长" * 700)
    note = request_document_profile(engine.chat, ["甲方", "乙方"], target_language="英文")
    assert "各方：" in engine.calls[0][0] and engine.calls[0][1] == "甲方\n乙方"
    assert len(note) == prompt_v2.PROFILE_MAX_CHARS + 1


def test_profile_items_without_a_translation_are_dropped():
    text = "文档：合同\n**各方**：乙方；监理\n短词：钝 → blunt；C30 → C30；松\n- 术语：盘车 → hand winding。"
    assert prompt_v2.tidy_profile(text) == "文档：合同\n短词：钝 → blunt\n术语：盘车 → hand winding"
    assert prompt_v2.tidy_profile("简称：procès-verbal → PV；OS → 开工令（ordre）", "中文") == "简称：OS → 开工令（ordre）"
    kept = "各方：乙方 → contractor（承包商；服务方）；监理 → supervisor"
    assert prompt_v2.tidy_profile(kept, "英文") == kept
    assert prompt_v2.tidy_profile("各方：乙方 → 承包商；监理 → supervisor（监理）", "英文") == "各方：监理 → supervisor（监理）"


def test_adapter_prompts_move_to_the_second_version(v2):
    scene = "\n这是演示文稿里的文字。"
    slides = get_system_prompt(
        AppSettings(), target_lang="en", source_lang="zh", page_key="ext:pptx", default_core_prompt=CORE_TRANSLATION_PROMPT + scene
    )
    assert "一个字符都不能改动" not in slides and "汉语拼音" in slides and "这是演示文稿里的文字。" in slides
    own = get_system_prompt(
        AppSettings(), target_lang="zh", source_lang="en", page_key="ext:foo", default_core_prompt="只译台词。"
    )
    assert own.startswith("只译台词。") and "所有数值不变" in own and "音译（原文）" in own


def test_mixed_sources_keep_the_chinese_rules(monkeypatch):
    assert prompt_v2.rules_language(["fr", "zh"]) == "fr"  # 开关关着：照旧按第一种
    monkeypatch.setenv(env_name(PROMPT_V2), "1")
    assert prompt_v2.rules_language(["fr", "zh"]) == "zh"
    assert prompt_v2.rules_language(["fr", "en"]) == "fr"


def test_reading_order(monkeypatch):
    called = []
    assert prompt_v2.reading_order(["a", "b"], lambda: called.append(1) or ["b"]) == ["a", "b"] and not called
    monkeypatch.setenv(env_name(PROMPT_V2), "1")
    assert prompt_v2.reading_order(["a", "b", "c"], lambda: ["c", "x", "a"]) == ["c", "a", "b"]
