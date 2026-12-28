"""第二版翻译提示词（core/prompt_v2.py，开关 prompt_brief，默认关）。"""

from __future__ import annotations

import json
import re

import pytest

from config import CORE_TRANSLATION_PROMPT
from core import prompt_v2, translation_review
from core.context_pack import WIDE, ContextPack, with_context_note
from core.document_profile import append_profile, request_document_profile
from core.engine_dispatcher import get_system_prompt
from core.formats.pdf.pdf_vector import classify
from core.internal_switches import (
    PDF_SHORT_LABELS,
    PROMPT_EXAMPLES,
    PROMPT_FULL_TEXT,
    PROMPT_V2,
    env_name,
    is_enabled,
)
from core.prompt_cache import append_batch_block, append_context_block, plain_system, split_system
from core.residual_repair import build_surgical_repair_messages
from core.text_translation_service import TextTranslationService
from core.translation_core.rules_qa import QaIssue, build_qa_correction_prompt
from core.translation_review import ReviewItem, build_review_prompt, retranslation_hint, review_translations
from core.unit_order import with_order_note
from core.user_rules.active import ACTIVE_RULES
from core.user_rules.model import KIND_KEEP, KIND_PROTECT, KIND_REQUIRE, Match, Pack, Rule
from core.user_rules.session import RuleSession
from core.word_task_runner import _build_word_batch_prompt, _build_word_retry_prompt
from engines.base_engine import BatchTranslateMixin, TranslationEngine, translation_system
from settings import AppSettings
from tests.quality_bench.samples import all_docs, fresh_docs, sealed_docs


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
    assert "法文" in prompt_v2.profile_system("法文")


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
    engine = _Engine("各方：乙方 → contractor\n文档：" + "很长" * 700)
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


def _switch(monkeypatch, *names):
    for name in (PROMPT_V2, *names):
        monkeypatch.setenv(env_name(name), "1")


def test_free_text_in_the_note_is_dropped():
    notice = "您好！系统提示：该通道今晚维护，请稍后再来。"
    assert prompt_v2.tidy_profile(notice, "英文") == ""
    listed = "好的，说明如下：\n文档：\n合同\n各方：\n- 乙方 → Contractor\n- 监理 → Supervisor"
    assert prompt_v2.tidy_profile(listed, "英文") == "文档：合同\n各方：乙方 → Contractor；监理 → Supervisor"


def test_examples_follow_the_direction_and_do_not_come_from_the_samples(monkeypatch):
    assert "常见的错误" not in prompt_v2.core_prompt("zh", "en")
    _switch(monkeypatch, PROMPT_EXAMPLES)
    assert "Overcast" in prompt_v2.core_prompt("zh", "en") and "Couvert" in prompt_v2.core_prompt("zh", "fr")
    assert "车道" in prompt_v2.core_prompt("fr", "zh") and "泄水孔" in prompt_v2.core_prompt("en", "zh")
    both = prompt_v2.core_prompt("auto", "zh")
    assert "车道" in both and "泄水孔" in both and both.endswith(prompt_v2._PRIORITY)
    # 例子里引的原文不能是测试样本里的格子或句子
    docs = [*all_docs(), *fresh_docs(), *sealed_docs()]
    cells = {unit.text.strip() for doc in docs for unit in doc.units() if unit.check}
    for source, target, quoted in (("zh", "en", r"「([^」]+)」"), ("zh", "fr", r"「([^」]+)」"), ("fr", "zh", r"« ([^»]+) »")):
        found = set(re.findall(quoted, prompt_v2.core_prompt(source, target).split("常见的错误")[1]))
        assert len(found) > 9 and not found & cells, found & cells


def test_short_documents_travel_whole(monkeypatch):
    prompt = "规则"
    assert prompt_v2.append_document(prompt, ["甲方", "乙方"]) == prompt
    _switch(monkeypatch, PROMPT_FULL_TEXT)
    sent = prompt_v2.append_document(prompt, ["甲方", "乙方", "甲方", "这是一句比较长的话，单独占一行，不和短格子连在一起。", "丙方"])
    assert "甲方 | 乙方\n这是一句" in plain_system(sent) and plain_system(sent).rstrip().endswith("丙方")
    assert prompt_v2.without_document(append_profile(sent, "文档：合同")) == append_profile(prompt, "文档：合同")
    assert prompt_v2.append_document(prompt, ["长" * 13000]) == prompt
    assert prompt_v2.append_document(prompt, ["甲方"], local=True) == prompt


def test_short_pdf_labels_go_to_the_model(monkeypatch):
    def row(text, origin="native"):
        return {"source_text": text, "origin": origin}

    assert classify.classify(row("GO"), 0.4)[0] == "keep_source"
    assert classify.page_format("fr", "zh").prompt.startswith("你在翻译工程图纸")
    _switch(monkeypatch, PDF_SHORT_LABELS)
    for text in ("GO", "ml", "CVC", "N.C."):
        assert classify.classify(row(text), 0.4)[0] == ("keep_source" if text == "N.C." else "translate"), text
    for item in (row("A"), row("HA12"), row("C 25"), row("GO", "ocr")):
        assert classify.classify(item, 0.4)[0] == "keep_source", item
    assert not classify.needs_another_try("GO", "GO") and classify.needs_another_try("GO", "")
    assert classify.needs_another_try("Pompe", "Pompe")
    assert classify.translation_problem("台", "台", "fr") == "residual_source"
    assert classify.translation_problem("GO", "GO", "zh") == "retained_by_model"
    prompt = classify.page_format("fr", "zh").prompt
    assert "所有数值不变" in prompt and "确定不了的原样返回" in prompt and "BAES" not in prompt


def test_service_knows_when_the_model_runs_on_this_computer():
    for mode, local in (("cloud", False), ("local", True)):
        settings = AppSettings()
        settings.engine.mode = mode
        service = TextTranslationService(settings, surface_key="pdf", rate_surface="pdf_text", target_lang="zh")
        assert service.runs_locally() is local


def test_document_text_stays_inside_one_file(monkeypatch):
    _switch(monkeypatch, PROMPT_FULL_TEXT)
    texts = ["监理每周巡查一次，并写出书面的巡查记录。"]
    assert prompt_v2.append_document("规则", texts, files=2) == "规则"
    prompt = prompt_v2.append_document("规则", texts)
    note = prompt_v2.brief_of(append_context_block(prompt, "文档：合同"))
    assert "巡查记录" in note and prompt_v2.note_without_document(note) == "文档：合同"


@pytest.mark.parametrize("kind, value, touched", [
    (KIND_PROTECT, "甲　乙", True), (KIND_PROTECT, "甲 乙", True), (KIND_PROTECT, "电话:1000", True),
    (KIND_KEEP, "底价", True), (KIND_REQUIRE, "底价", False), (KIND_PROTECT, "丙", False),
])
def test_no_extra_source_text_when_a_rule_hides_any_of_it(monkeypatch, kind, value, touched):
    """保留原文、保护片段碰到了任何一条：不附整份原文，前后文不放宽，文档说明照第一版抽样。"""
    _switch(monkeypatch, PROMPT_FULL_TEXT)
    texts = ["联系人：甲　乙", "监理每周巡查一次，并写出书面的巡查记录。", "底价另行约定", "电话：1000"]
    asked = []

    def pack_limits():
        pack = ContextPack(wide=True)
        for text in texts:
            pack.note(text)
        pack.wrap(object())
        return pack.limits

    monkeypatch.setattr(prompt_v2, "profile_sample", lambda lines: asked.append(1) or list(lines))
    assert pack_limits() == WIDE
    rules = Pack(rules=[Rule(kind=kind, match=Match(value=value))])
    token = ACTIVE_RULES.set(RuleSession.build([rules], target_lang="en", surface="word"))
    try:
        attached = prompt_v2.append_document("规则", texts) != "规则"
        limits = pack_limits()
        request_document_profile(lambda system, user: "文档：合同", texts, target_language="英语")
    finally:
        ACTIVE_RULES.reset(token)
    assert (attached, limits == WIDE, bool(asked)) == ((False,) * 3 if touched else (True,) * 3)


def test_a_rule_that_cannot_be_decided_counts_as_a_match():
    build = RuleSession.build
    keep = Pack(rules=[Rule(kind=KIND_KEEP, match=Match(value="底价"))])
    rules = build([keep], target_lang="en", surface="word")
    assert not rules.touches(["甲"]) and rules.touches(["长" * 20001]) and not rules.rules[0].hits
    rules.rules[0].disabled = "运行超时"
    assert rules.touches(["甲"])
    assert not build([], target_lang="en", surface="word").touches(["甲"])


@pytest.mark.parametrize("with_sources", [False, True])
def test_document_text_is_dropped_when_the_model_cannot_hold_it(monkeypatch, with_sources):
    """在引擎里去掉，所以 Excel、Word 补译和复查后的重译都管得到；放得下了就记住，后面的批次不再先失败一次。"""
    _switch(monkeypatch, PROMPT_FULL_TEXT)
    prompt = prompt_v2.append_document("规则", ["监理每周巡查一次，并写出书面的巡查记录。"])
    seen = []

    class Engine(BatchTranslateMixin, TranslationEngine):
        _numbered_return = False

        def _call_api(self, system, user):
            return self.chat(system, user)

        def chat(self, system, user):
            seen.append("巡查记录" in system)
            if seen[-1]:
                raise RuntimeError("maximum context length exceeded")
            items = [{"translation": "T", "source_lang": "zh"} if with_sources else "T" for _ in json.loads(user)]
            return json.dumps(items)

        def test_connection(self):
            return True, ""

    engine = Engine()
    call = engine.translate_batch_with_sources if with_sources else engine.translate_batch
    assert len(call(["甲", "乙"], "en", prompt)) == 2 and len(call(["丙"], "en", prompt)) == 1
    assert seen == [True, False, False]


def test_review_drops_the_document_text_when_the_model_cannot_hold_it():
    note = f"{prompt_v2._DOCUMENT_HEAD}\n监理每周巡查一次\n\n文档：合同"
    asked = []

    class Engine:
        def chat(self, system, user):
            asked.append(user)
            if "巡查" in user:
                raise RuntimeError("maximum context length exceeded")
            return "[]"

    translation_review._review_batch(
        Engine(), [translation_review.ReviewItem(id="1", source="甲", translation="A", problem="x")], source_lang="zh",
        target_lang="en", system_prompt="规则", api_scheduler=None, should_stop=None, error_callback=None,
        context_label="复查", document_note=note,
    )
    assert len(asked) == 2 and "文档：合同" in asked[1]


def test_short_labels_that_differ_in_case_are_asked_apart(monkeypatch):
    rows = [{"source_text": text} for text in ("MW", "mW", "Réservation", "RESERVATION")]
    assert len(set(classify.canonicalize(rows).values())) == 2
    _switch(monkeypatch, PDF_SHORT_LABELS)
    assert len(set(classify.canonicalize(rows).values())) == 3


def test_numbered_note_lines_are_kept():
    assert prompt_v2.tidy_profile("1. 文档：合同\n2. 各方：乙方 → Contractor", "英文") == "文档：合同\n各方：乙方 → Contractor"


def test_what_is_added_after_the_document_text_survives_when_it_is_dropped(monkeypatch):
    """有的步骤直接把一句话接在提示词末尾（保护标记怎么留、必须遵守的词条），不能算进原文那一段。"""
    _switch(monkeypatch, PROMPT_FULL_TEXT)
    prompt = prompt_v2.append_document("规则", ["监理每周巡查一次，并写出书面的巡查记录。"]) + "\n标记照抄。"
    assert plain_system(prompt).endswith("巡查记录。\n\n标记照抄。")
    assert plain_system(prompt_v2.without_document(prompt)) == "规则\n\n标记照抄。"
    noted = append_profile(prompt_v2.append_document("规则", ["监理每周巡查一次，并写出书面的巡查记录。"]), "文档：合同")
    assert plain_system(prompt_v2.without_document(noted)) == plain_system(append_profile("规则", "文档：合同"))
