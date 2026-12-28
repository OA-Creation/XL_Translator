"""第二版翻译提示词（core/prompt_v2.py，开关 prompt_brief，默认关）。"""

from __future__ import annotations

import json
import re
import threading
from functools import partial
from types import SimpleNamespace

import pytest
from docx import Document
from loguru import logger

from config import CORE_TRANSLATION_PROMPT, SUPPORTED_LANGS
from core import prompt_v2
from core.concurrent_calls import run_in_background
from core.context_pack import with_context_note
from core.document_profile import append_profile, request_document_profile
from core.engine_dispatcher import get_system_prompt
from core.formats.pdf.pdf_page_text_list import text_layer_rows
from core.formats.pdf.pdf_vector import classify
from core.internal_switches import PDF_SHORT_LABELS, PROMPT_EXAMPLES, PROMPT_V2, env_name, is_enabled
from core.prompt_cache import append_batch_block, split_system
from core.residual_repair import build_surgical_repair_messages
from core.term_session import _first_sentence
from core.text_runner_shared import TextRunnerSharedMixin
from core.text_translation_service import TextTranslationService
from core.translation_core.rules_qa import QaIssue, build_qa_correction_prompt
from core.translation_review import ReviewItem, build_review_prompt, retranslation_hint, review_translations
from core.unit_order import with_order_note
from core.word_document import extract_word_segments
from core.word_task_runner import (
    WordTaskRunner,
    _build_word_batch_prompt,
    _build_word_retry_prompt,
    _file_result_identity,
)
from engines.base_engine import TranslationEngine, translation_system
from settings import AppSettings
from tests.quality_bench.samples import every_doc


@pytest.fixture
def v2(monkeypatch):
    monkeypatch.setenv(env_name(PROMPT_V2), "1")


def test_off_by_default():
    assert not is_enabled(PROMPT_V2)
    assert get_system_prompt(AppSettings(), target_lang="fr", source_lang="zh") == CORE_TRANSLATION_PROMPT
    assert build_qa_correction_prompt("规则", "旧译文", []).startswith("规则\n\n")
    assert prompt_v2.retry_item() == "5. "
    assert prompt_v2.brief_of(append_profile("规则", "说明")) == ""
    assert prompt_v2.REVIEW_CONVENTIONS not in build_review_prompt()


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
    profile = prompt_v2.PROFILE_SYSTEM.format(target="法文")
    assert "法文译法" in profile and "{" not in profile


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


def test_surgical_repair_does_not_assume_chinese(v2):
    system, _ = build_surgical_repair_messages("原文", "译文", ["reste"], "zh")
    assert "中文源文" not in system and '{"repaired"' in system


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


@pytest.mark.parametrize("target", ["ja", "ko", "ru", "ar", "de", "x-custom-1"])
def test_other_target_languages_keep_their_own_way_of_writing(monkeypatch, target):
    """日文照写年月日、「万」；中文人名只在拉丁字母的语言里写成拼音。"""
    monkeypatch.setenv(env_name(PROMPT_EXAMPLES), "1")
    prompt = prompt_v2.core_prompt("zh", target)
    assert "按目标语言的习惯写" in prompt and "拉丁字母书写的语言时用汉语拼音" in prompt
    assert "等）不留在译文里" not in prompt and "人名用汉语拼音" not in prompt
    assert ("「1.2 亿度」" in prompt) == (target not in {"ja", "ko", "x-custom-1"})
    assert "等）不留在译文里" in prompt_v2.core_prompt("zh", "en")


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


def test_reading_order(monkeypatch):
    called = []
    assert prompt_v2.reading_order(["a", "b"], lambda: called.append(1) or ["b"]) == ["a", "b"] and not called
    monkeypatch.setenv(env_name(PROMPT_V2), "1")
    assert prompt_v2.reading_order(["a", "b", "c"], lambda: ["c", "x", "a"]) == ["c", "a", "b"]


def test_free_text_in_the_note_is_dropped():
    notice = "您好！系统提示：该通道今晚维护，请稍后再来。"
    assert prompt_v2.tidy_profile(notice, "英文") == ""
    listed = "好的，说明如下：\n文档：\n合同\n各方：\n- 乙方 → Contractor\n- 监理 → Supervisor"
    assert prompt_v2.tidy_profile(listed, "英文") == "文档：合同\n各方：乙方 → Contractor；监理 → Supervisor"


def test_numbered_note_lines_are_kept():
    assert prompt_v2.tidy_profile("1. 文档：合同\n2. 各方：乙方 → Contractor", "英文") == "文档：合同\n各方：乙方 → Contractor"


def test_note_items_for_a_language_the_user_added_are_kept():
    assert prompt_v2.tidy_profile("各方：乙方 → 承建商", "粤语") == "各方：乙方 → 承建商"
    for name in ["法语", *(name for name in SUPPORTED_LANGS if not re.search("中文|日|韩", name))]:
        assert prompt_v2.tidy_profile("各方：乙方 → 承包商", name) == "", name


def test_only_the_scene_goes_into_the_memory_note(monkeypatch):
    """自动存进记忆库的备注取自文档说明：分栏以后不能把这份文件的当事方、译法带进去。"""
    note = "文档：水泵检修记录，给维修班看\n各方：乙方 → Contractor\n短词：停 → Stopped"
    assert _first_sentence("泵站检修记录。写给维修班。") == "泵站检修记录"
    monkeypatch.setenv(env_name(PROMPT_V2), "1")
    assert _first_sentence(note) == "水泵检修记录，给维修班看"
    assert _first_sentence("各方：乙方 → Contractor\n短词：停 → Stopped") == ""
    assert _first_sentence("泵站检修记录。写给维修班。") == "泵站检修记录"


class _Runner(TextRunnerSharedMixin):
    def __init__(self, asked: list) -> None:
        self._stop_event = threading.Event()
        self._log = lambda *_args: None
        self._module = SimpleNamespace(
            review_replay=SimpleNamespace(current=lambda: None),
            request_document_profile=lambda _chat, texts, **_kwargs: asked.append(texts) or "说明",
            get_target_lang_display=lambda code: code,
            run_in_background=run_in_background,
            logger=logger,
        )

    def _runner_module(self):
        return self._module


def test_stopping_while_the_order_is_read_sends_nothing(v2):
    asked: list = []
    runner = _Runner(asked)
    engine = SimpleNamespace(chat=None)
    assert runner._start_document_profile(engine, {"乙", "甲"}, "en", in_order=lambda: ["甲", "乙"]).result(5) == "说明"
    assert asked == [["甲", "乙"]]

    def broken():
        raise OSError("读不出来")

    assert runner._start_document_profile(engine, {"乙", "甲"}, "en", in_order=broken).result(5) == "说明"
    assert asked[1] == sorted({"乙", "甲"})

    def order():
        # 在任务自己的线程里读完：后台线程不能还开着文件，停止时临时副本才删得掉
        assert threading.current_thread() is threading.main_thread()
        runner._stop_event.set()
        return ["甲"]

    assert runner._start_document_profile(engine, {"甲"}, "en", in_order=order).result(5) == ""
    assert len(asked) == 2


def test_word_text_is_read_in_the_order_of_the_document(tmp_path):
    """抽取时先取完正文再取表格；写文档说明要按文档里的先后。"""
    document = Document()
    document.add_paragraph("封面")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "乙方是承包商"
    document.add_paragraph("正文第一条")
    path = tmp_path / "a.docx"
    document.save(path)
    item = SimpleNamespace(path=path)
    runner = SimpleNamespace(_files=[item], _source_root=tmp_path)
    runner._build_unit_order = partial(WordTaskRunner._build_unit_order, runner)
    places: dict[str, list[dict]] = {}
    for segment in extract_word_segments(path, target_lang="en"):
        places.setdefault(segment.source, []).append(
            {"file": _file_result_identity(item, tmp_path), "location": segment.location, "kind": segment.kind}
        )
    assert list(places) == ["封面", "正文第一条", "乙方是承包商"]
    read = WordTaskRunner._reading_order(runner, [path], [set(places)], places)
    assert read() == ["封面", "乙方是承包商", "正文第一条"]


def _switch(monkeypatch, *names):
    for name in (PROMPT_V2, *names):
        monkeypatch.setenv(env_name(name), "1")


def test_examples_follow_the_direction_and_do_not_come_from_the_samples(monkeypatch):
    assert "常见的错误" not in prompt_v2.core_prompt("zh", "en")
    _switch(monkeypatch, PROMPT_EXAMPLES)
    assert "Overcast" in prompt_v2.core_prompt("zh", "en") and "Couvert" in prompt_v2.core_prompt("zh", "fr")
    assert "车道" in prompt_v2.core_prompt("fr", "zh") and "泄水孔" in prompt_v2.core_prompt("en", "zh")
    both = prompt_v2.core_prompt("auto", "zh")
    assert "车道" in both and "泄水孔" in both and both.endswith(prompt_v2._PRIORITY)
    # 例子里引的原文不能是测试样本里的格子或句子
    cells = {unit.text.strip() for doc in every_doc() for unit in doc.units() if unit.check}
    for source, target, quoted in (("zh", "en", r"「([^」]+)」"), ("zh", "fr", r"「([^」]+)」"), ("fr", "zh", r"« ([^»]+) »")):
        found = set(re.findall(quoted, prompt_v2.core_prompt(source, target).split("常见的错误")[1]))
        assert len(found) > 9 and not found & cells, found & cells


def test_short_pdf_labels_go_to_the_model(monkeypatch):
    def row(text, origin="native"):
        return {"source_text": text, "origin": origin}

    assert classify.classify(row("GO"), 0.4)[0] == "keep_source"
    assert classify.page_format("fr", "zh").prompt.startswith("你在翻译工程图纸")
    _switch(monkeypatch, PDF_SHORT_LABELS)
    for text in ("GO", "ml", "CVC", "N.C."):
        assert classify.classify(row(text), 0.4)[0] == ("keep_source" if text == "N.C." else "translate"), text
    for item in (row("A"), row("HA12"), row("C 25"), row("GO", "ocr"), row("GO", "model_read"), {**row("GO"), "invisible_text": True}):
        assert classify.classify(item, 0.4)[0] == "keep_source", item
    assert not classify.needs_another_try("GO", "GO") and classify.needs_another_try("GO", "")
    assert classify.needs_another_try("Pompe", "Pompe")
    assert classify.translation_problem("台", "台", "fr") == "residual_source"
    assert classify.translation_problem("GO", "GO", "zh") == "retained_by_model"
    prompt = classify.page_format("fr", "zh").prompt
    assert "所有数值不变" in prompt and "确定不了的原样返回" in prompt and "BAES" not in prompt


def test_short_labels_that_differ_in_case_are_asked_apart(monkeypatch):
    texts = ("MW", "mW", "MPa", "mPa", "5 kWh", "5 KWH", "Réservation", "RESERVATION", "PLAN DE MASSE", "Plan de masse")
    rows = [{"source_text": text} for text in texts]
    assert len(set(classify.canonicalize(rows).values())) == 5
    _switch(monkeypatch, PDF_SHORT_LABELS)
    assert len(set(classify.canonicalize(rows).values())) == 8


def test_short_labels_in_a_hidden_layer_stay_without_the_component(monkeypatch, tmp_path):
    """没装 PDF 组件时读的文字层：扫描件藏着的识别字不可靠，看得见的才送。"""
    pymupdf = pytest.importorskip("pymupdf")
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 55), "GO", render_mode=3)
        page.insert_text((50, 90), "ml")
        doc.save(tmp_path / "a.pdf")
    before = text_layer_rows(tmp_path / "a.pdf", 0)
    assert not any("unseen_text" in item for item in before)
    _switch(monkeypatch, PDF_SHORT_LABELS)
    rows = text_layer_rows(tmp_path / "a.pdf", 0)
    assert [(item["source_text"], classify.classify(item, 0.4)[0]) for item in rows] == [("GO", "keep_source"), ("ml", "translate")]


class _EchoEngine(_Engine):
    """短格子原样退回，别的译好；复查按 ``answer`` 回答，``answer`` 是异常就断网。"""

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: {"Pompe": "水泵", "水泵": "Pompe"}.get(text, text) for text in texts}

    def chat(self, system: str, user: str) -> str:
        if isinstance(self.answer, Exception):
            raise self.answer
        items = json.loads(user)["items"]
        return json.dumps({"results": [{"id": item["id"], "verdict": self.answer, "reason": "", "problems": []} for item in items]})


@pytest.mark.parametrize("answer", ["equivalent", "not_equivalent", "uncertain", ConnectionError("offline")])
@pytest.mark.parametrize("text,source,target,decision", [
    ("台", "zh", "fr", "review"), ("采用 PE 管道输送", "zh", "fr", "review"), ("GO", "fr", "zh", "keep_source"),
])
def test_an_echoed_short_cell_through_the_whole_page(monkeypatch, answer, text, source, target, decision):
    """汉字原样退回一定列复核；字母代号原样退回就照原文留着，复查断网也不算没译。"""
    _switch(monkeypatch, PDF_SHORT_LABELS)
    monkeypatch.setattr("core.engine_dispatcher._wait_before_transient_retry", lambda *_a, **_k: True)
    service = TextTranslationService(AppSettings(), surface_key="pdf", rate_surface="pdf_text", target_lang=target, source_lang=source)
    monkeypatch.setattr(service, "engine", lambda: _EchoEngine(answer))

    def hook(texts, prompt, source_lang=None, extra_check=None):
        return service.translate(texts, prompt=prompt, source_lang=source_lang, extra_check=extra_check)

    rows = [{"source_text": cell, "origin": "native"} for cell in (text, "水泵" if source == "zh" else "Pompe")]
    classify.classify_and_translate(rows, translate=hook, source_lang=source, target_lang=target)
    assert [row["decision"] for row in rows] == [decision, "write"], rows
    assert rows[0]["translation"] == text
