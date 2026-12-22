"""复查后改稿的请求里不出现「保护片段」的名称（core/user_rules/revision.py）。"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.call_ledger import ACTIVE_RULES
from core.context_pack import ContextPack
from core.engine_dispatcher import TranslationBatchRunStats, translate_texts
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.language_preflight import TranslationLanguageResult
from core.mixed_language import MIXED_ACTION_EXISTING_BILINGUAL
from core.text_translation_service import TextTranslationService, TranslationResults
from core.translation_core import resume_ledger, rules_drawing, rules_text
from core.translation_core.drawing_flow import attach_resume_ledger
from core.unit_order import UnitOrder
from core.user_rules.model import KIND_CHECK, KIND_PROTECT, KIND_REQUIRE, MODE_CONTAINS, MODE_REGEX, Match, Pack, Rule
from core.user_rules.reference import hide_reference
from core.user_rules.revision import OMITTED_NOTE
from core.user_rules.session import PROTECT_HINT, REASON_REORDERED, REASON_WITHHELD, RuleSession
from settings import AppSettings

_FIRM = "华东机电安装有限公司"
_PAY = "ALPHA向BRAVO付款共3笔"


def _protect(value: str, mode: str = MODE_CONTAINS, *requirements: tuple[str, str]) -> RuleSession:
    rules = [Rule(name="protected", kind=KIND_PROTECT, match=Match(mode, value)), *(
        Rule(name=text, kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, word), requirement=text)
        for word, text in requirements
    )]
    return RuleSession.build([Pack(name="test", rules=rules)], target_lang="en", surface="pdf")


@contextmanager
def _active(rules: RuleSession | None):
    token = ACTIVE_RULES.set(rules)
    try:
        yield
    finally:
        ACTIVE_RULES.reset(token)


class _Engine:
    """依次答 ``replies``（最后一个一直用），复查一律判不一致；记下每次翻译请求。"""

    engine_name = "openai/fake"

    def __init__(self, *replies: str, reason: str = "wrong", then: str = "not_equivalent") -> None:
        self.replies, self.reason, self.calls = list(replies), reason, []
        self.then = then  # 改过稿以后复查怎么判

    def translate_batch(self, texts, _target, prompt, source_lang="zh"):
        self.calls.append((list(texts), prompt))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return {text: reply for text in texts}

    def chat(self, _system, user):
        verdict = self.then if len(self.calls) > 1 else "not_equivalent"
        return json.dumps({"results": [
            {"id": item["id"], "verdict": verdict, "reason": self.reason} for item in json.loads(user)["items"]
        ]})


def _translate(source: str, rules: RuleSession | None, engine: _Engine, *, rounds: int = 1, pack=None):
    stats = TranslationBatchRunStats()
    with _active(rules):
        results = translate_texts(
            [source], engine, "en", "SYSTEM", 10, 1, stats=stats, item_retries=rounds, context_pack=pack
        )
    return results[source], stats.review_drafts.get(source, "")


def test_a_revision_hides_the_name_and_keeps_context_requirements_and_hits() -> None:
    source = "ACME Corp 水泵安装说明 25 台"
    sent = {}
    for name, shown in (("ACME Corp", "⟦R1⟧"), ("没有这个词", "ACME Corp")):
        rules = _protect(name, MODE_CONTAINS, ("ACME Corp", "Be formal."), ("安装", "Use imperative."))
        order, pack = UnitOrder(), ContextPack()
        for text in ("前一条", source):
            pack.note(text, header="说明")
            order.add(text, file=0, block=(0, 1), parent=(0,), kind="paragraph")
        pack.attach_order(order)
        engine = sent[shown] = _Engine(
            f"{shown} pump", f"{shown} pump manual, 24", f"{shown} pump manual, 25 sets", reason="ACME Corp 漏了 25 台"
        )
        assert _translate(source, rules, engine, rounds=2, pack=pack) == ("ACME Corp pump manual, 25 sets", "")
        assert [row["hits"] for row in rules.report() if row["kind"] == KIND_REQUIRE] == [3, 3]
    for (texts, prompt), (_texts, plain) in zip(sent["⟦R1⟧"].calls, sent["ACME Corp"].calls, strict=True):
        assert texts == ["⟦R1⟧ 水泵安装说明 25 台"]
        assert "本批的前后文" in prompt and "- Be formal.\n- Use imperative." in prompt
        assert prompt.replace(f"- {PROTECT_HINT}\n", "") == plain.replace("ACME Corp", "⟦R1⟧")


@pytest.mark.parametrize(("name", "source", "reason", "absent", "present"), [
    (_FIRM, f"由{_FIRM}供货3台水泵", "缺少数字（公司3台），华东机电的", "公司|华东", "问题：缺少数字（…3台），…的"),
    ("ACME Corp", "由ACME Corp供货3台水泵", "ACMEpump、由ACME Cor 供货的3台漏了", "ACME|Cor", "问题：…pump、由… 供货的3台漏了"),
])
def test_part_of_a_name_in_a_review_note_is_hidden_and_the_rest_is_kept(name, source, reason, absent, present) -> None:
    engine = _Engine("⟦R1⟧ pumps", "⟦R1⟧ 3 pumps", reason=reason)
    assert _translate(source, _protect(name), engine) == (f"{name} 3 pumps", REASON_WITHHELD)
    prompt = engine.calls[1][1]
    assert not re.search(absent, prompt) and present in prompt and "上一稿译文：⟦R1⟧ pumps" in prompt


def test_a_name_written_differently_gets_the_same_marker_and_nothing_is_withheld() -> None:
    engine = _Engine("⟦R1⟧ pumps", "⟦R1⟧ 3 pumps", reason="acme corp、ACMECorp、ＡＣＭＥ-Corps 漏了数量")
    assert _translate("由ACME Corp供货3台水泵", _protect("ACME Corp"), engine) == ("ACME Corp 3 pumps", "")
    assert "问题：⟦R1⟧、⟦R1⟧、⟦R1⟧s 漏了数量" in engine.calls[1][1]


def test_reference_text_hides_names_that_are_written_out_matched_or_given() -> None:
    rules = _protect("ACME Corp")
    assert hide_reference("acme corps、ACMEpump、⟦R1⟧ 25 台", rules) == "…s、…pump、⟦R1⟧ 25 台"
    assert hide_reference("华东机电 2 台", rules, also=[_FIRM]) == "… 2 台"
    serial = _protect(r"\bKX-\d+\b", MODE_REGEX)
    assert hide_reference("水泵 " * 9000 + "KX-2041", serial) == "水泵 " * 9000 + "…"
    assert hide_reference("ACME Corp 2 台", None) == hide_reference("ACME Corp 2 台", RuleSession()) == "ACME Corp 2 台"
    rules._disable(rules.rules[0], "运行超时")
    assert hide_reference("ACME Corp 2 台", rules) == ""


def test_a_marker_the_model_made_up_changes_nothing_when_no_rule_hits() -> None:
    sent = []
    for rules in (_protect("ACME"), None):
        engine = _Engine("⟦R1⟧ pumps", "3 pumps", reason="漏了数量")
        assert _translate("水泵3台", rules, engine) == ("3 pumps", "")
        sent.append(engine.calls)
    assert sent[0] == sent[1]


def test_a_draft_with_a_name_the_source_does_not_have_is_left_out() -> None:
    engine = _Engine("by ACME France", "by ACME of France, 2 sets", reason="ACME France 不对，应为 2 台")
    value = _translate("ACME 的法国公司 2 台", _protect("ACME France"), engine)
    assert value == ("by ACME of France, 2 sets", REASON_WITHHELD)
    assert "【重译要求】" in engine.calls[1][1] and "问题：… 不对，应为 2 台" in engine.calls[1][1]


def test_names_of_other_rules_are_hidden_however_the_note_writes_them() -> None:
    rules = RuleSession.build([Pack(name="test", rules=[
        Rule(name=name, kind=KIND_PROTECT, match=Match(MODE_CONTAINS, name)) for name in (_FIRM, "北方第四工程集团", "ACME Corp")
    ])], target_lang="en", surface="pdf")
    engine = _Engine("⟦R1⟧ pumps", "⟦R1⟧ 3 pumps", reason="漏了3台；供货方是华东机电、ACMECorp、华东机电安装 有限公司")
    assert _translate("由北方第四工程集团供货3台水泵", rules, engine) == ("北方第四工程集团 3 pumps", REASON_WITHHELD)
    assert "上一稿译文：⟦R1⟧ pumps\n问题：漏了3台；供货方是…、…、…" in engine.calls[1][1]


def test_words_the_source_sends_anyway_stay_and_an_ellipsis_in_a_name_is_not_miscounted() -> None:
    rules = _protect("上海浦东…银行")
    shown = rules.revision("由上海浦东…银行（上海浦东）付款", "⟦x⟧上海浦东…银行 (上海浦东)", ["上海浦东漏了"])
    assert (shown.draft, shown.notes, shown.withheld) == ("⟦x⟧⟦R1⟧ (上海浦东)", ["上海浦东漏了"], False)
    shown = rules.revision("由上海浦东…银行付款", "ok", ["上海…浦东漏了"])
    assert (shown.draft, shown.notes, shown.withheld) == ("ok", ["…漏了"], True)


def test_the_same_draft_returned_after_a_shortened_note_is_still_marked() -> None:
    engine = _Engine("⟦R1⟧ pumps", reason="公司没有错，漏的是台数", then="equivalent")
    assert _translate(f"由{_FIRM}供货3台水泵", _protect(_FIRM), engine) == (f"{_FIRM} pumps", REASON_WITHHELD)


def test_a_text_retranslated_after_the_language_was_reported_carries_the_mark() -> None:
    source = "由ACME Corp供货3台水泵"
    rules = _protect("ACME Corp")
    rules.rules.append(RuleSession.build([Pack(name="test", rules=[Rule(
        name="term", kind=KIND_CHECK, match=Match(MODE_CONTAINS, "水泵"), expect=Match(MODE_CONTAINS, "pump"),
    )])], target_lang="en", surface="pdf").rules[0])
    engine = _Engine("⟦R1⟧ 3 sets", "⟦R1⟧ 3 pumps", reason="ACME 的水泵没有译")
    engine.translate_batch_with_sources = lambda texts, target, _prompt, **_kwargs: [
        TranslationLanguageResult(text, "⟦R1⟧ 3 sets", source_lang="zh", target_lang=target) for text in texts
    ]
    service = TextTranslationService(AppSettings(), surface_key="cad", rate_surface="cad", target_lang="en")
    with _active(rules), patch.object(service, "engine", lambda: engine), patch.object(service, "strong_retry", lambda: None):
        result = service.translate_with_sources([source])
    assert (dict(result), result.drafts) == ({source: ("ACME Corp 3 pumps", "zh")}, {source: REASON_WITHHELD})


def test_the_mark_survives_the_paths_that_translate_a_text_again(tmp_path) -> None:
    """程序拿不准语种的、译错语言重译的（CAD），和「已有双语」整体再翻的（按文件走的格式）。"""
    def again(texts, *_args, **_kwargs):
        value = {text: "SECTION" for text in texts}
        return TranslationResults(value, drafts=dict.fromkeys(texts, REASON_WITHHELD))

    def with_language(texts, *_args, **_kwargs):
        return TranslationResults({text: ("SECTION", "fr") for text in texts}, drafts=dict.fromkeys(texts, REASON_WITHHELD))

    drawing = tmp_path / "plan.dxf"
    drawing.write_text("0\nTEXT\n1\nSection B\n0\nEOF\n", encoding="utf-8")
    pipeline = CadTranslationPipeline(converter=None, translator=again, language_translator=with_language)
    ledger = tmp_path / "ledger.jsonl"
    attach_resume_ledger(pipeline, writer=resume_ledger.LedgerWriter(ledger), replay=None)
    options = CadPipelineOptions(source_lang="auto", target_lang="en")
    done = pipeline.translate_file(drawing, tmp_path / "plan_en.dxf", options=options)
    assert [row["reason"] for row in done.review_drafts] == [REASON_WITHHELD]
    assert "SECTION" not in ledger.read_text(encoding="utf-8")  # 续译时重新翻，不会丢掉标记

    source = "由ACME Corp供货3台水泵 pumps"
    bilingual = SimpleNamespace(action=MIXED_ACTION_EXISTING_BILINGUAL)
    file_job = SimpleNamespace(shell=MagicMock(), mixed=[source], translations={}, origins={}, reasons={}, review_drafts={})
    file_job.shell.stop_event.is_set.return_value = False
    file_job.shell.service.rate.batch_chars = file_job.shell.service.rate.batch_items = 100
    with patch("core.translation_core.rules_text.translate_mixed_language_texts", lambda *_a, **_k: {source: bilingual}):
        rules_text.translate_mixed(file_job, prompt="", progress=None, on_error=None, retranslate=again)
    assert (file_job.translations, file_job.review_drafts) == ({source: "SECTION"}, {source: REASON_WITHHELD})

    job = SimpleNamespace(
        shell=pipeline, options=SimpleNamespace(target_lang="en"), texts=["剖面图"], translations={"剖面图": "Vue en coupe"},
        kept_texts=set(), memory_hits={}, glossary_hits={}, quality_review={}, review_drafts={}, glossary={}, masked_to_originals={}, sent=0,
        translate_seconds=0.0,
    )
    with patch("core.translation_core.rules_drawing.wrong_target_language", lambda _s, value, _t: value != "SECTION"):
        rules_drawing.check_target_language(job)
    assert (job.translations, job.review_drafts) == ({"剖面图": "SECTION"}, {"剖面图": REASON_WITHHELD})


def test_after_a_rule_is_disabled_the_draft_and_notes_are_left_out() -> None:
    rules = _protect("ACME Corp")
    rules._disable(rules.rules[0], "运行超时")
    engine = _Engine("ACME Corp pump", "ACME Corp pump, 2 sets", reason="ACME Corp 漏了数量")
    assert _translate("ACME Corp 水泵 2 台", rules, engine) == ("ACME Corp pump, 2 sets", REASON_WITHHELD)
    assert "ACME" not in engine.calls[1][1] and OMITTED_NOTE in engine.calls[1][1]


@pytest.mark.parametrize(("pinned", "expected"), [
    (True, ("ACME Corp supplies 3 pumps", "")), (False, ("ACME Corp supplies pumps", "漏了台数")),
])
def test_a_rule_disabled_while_the_revision_waits_leaves_no_marker(pinned, expected) -> None:
    """上一稿已经写成 ⟦R1⟧，请求还没发出时规则停用。正文没能照旧遮住（``pinned=False``）时，这一轮算失败。"""
    rules, engine = _protect("ACME Corp"), _Engine("⟦R1⟧ supplies pumps", "⟦R1⟧ supplies 3 pumps", reason="漏了台数")
    revision = rules.revision

    def then_disabled(*args, **kwargs):
        shown = revision(*args, **kwargs)
        rules._disable(rules.rules[0], "运行超时")
        if not pinned:
            rules._pinned.clear()
        return shown

    rules.revision = then_disabled
    assert _translate("由ACME Corp供货3台水泵", rules, engine) == expected


@pytest.mark.parametrize(("replies", "written", "marked"), [
    (["⟦R2⟧ pays ⟦R1⟧", "⟦R1⟧ pays ⟦R2⟧ in 3 parts"], "ALPHA pays BRAVO in 3 parts", REASON_REORDERED),  # 改对了
    (["⟦R1⟧ pays ⟦R2⟧", "⟦R2⟧ pays ⟦R1⟧ in 3 parts"], "BRAVO pays ALPHA in 3 parts", REASON_REORDERED),  # 改反了
    (["⟦R2⟧ is paid by ⟦R1⟧", "⟦R2⟧ is paid by ⟦R1⟧ in 3 parts"], "BRAVO is paid by ALPHA in 3 parts", ""),
    (["⟦R1⟧向⟦R2⟧付款共3笔", "⟦R1⟧ pays ⟦R2⟧ in 3 parts"], "ALPHA pays BRAVO in 3 parts", ""),  # 照抄原文后重译
])
def test_a_revision_that_reorders_names_is_written_and_marked(replies, written, marked) -> None:
    assert _translate(_PAY, _protect("ALPHA|BRAVO", MODE_REGEX), _Engine(*replies)) == (written, marked)
