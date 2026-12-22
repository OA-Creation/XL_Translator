"""复查后改稿的请求里不出现「保护片段」的名称（core/user_rules/revision.py）。"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager

import pytest

from core.call_ledger import ACTIVE_RULES
from core.context_pack import ContextPack
from core.engine_dispatcher import TranslationBatchRunStats, translate_texts
from core.unit_order import UnitOrder
from core.user_rules.model import KIND_PROTECT, KIND_REQUIRE, MODE_CONTAINS, MODE_REGEX, Match, Pack, Rule
from core.user_rules.reference import hide_reference
from core.user_rules.revision import OMITTED_NOTE
from core.user_rules.session import PROTECT_HINT, REASON_REORDERED, REASON_WITHHELD, RuleSession

_FIRM = "华东机电安装有限公司"
_PAY = "ALPHA向BRAVO付款共3笔"


def _protect(value: str, mode: str = MODE_CONTAINS, *requirements: tuple[str, str]) -> RuleSession:
    rules = [Rule(name="protected", kind=KIND_PROTECT, match=Match(mode, value)), *(
        Rule(name=text, kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, word), requirement=text)
        for word, text in requirements
    )]
    return RuleSession.build([Pack(name="test", rules=rules)], target_lang="en", surface="pdf")


def _checks_only() -> RuleSession:
    rule = Rule(name="style", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "台"), requirement="Be formal.")
    return RuleSession.build([Pack(name="test", rules=[rule])], target_lang="en", surface="pdf")


def _parties() -> RuleSession:
    return _protect("ALPHA|BRAVO", MODE_REGEX)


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

    def __init__(self, *replies: str, reason: str = "wrong") -> None:
        self.replies, self.reason, self.calls = list(replies), reason, []

    def translate_batch(self, texts, _target, prompt, source_lang="zh"):
        self.calls.append((list(texts), prompt))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return {text: reply for text in texts}

    def chat(self, _system, user):
        return json.dumps({"results": [
            {"id": item["id"], "verdict": "not_equivalent", "reason": self.reason} for item in json.loads(user)["items"]
        ]})

    def sent(self) -> str:
        return "\n".join("\n".join([*texts, prompt]) for texts, prompt in self.calls)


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


@pytest.mark.parametrize(
    ("name", "source", "reason", "absent", "present"),
    [
        (_FIRM, f"由{_FIRM}供货3台水泵", "缺少数字（公司3台），华东机电的", "公司|华东", "问题：缺少数字（…3台），…的"),
        ("ACME Corp", "由ACME Corp供货3台水泵", "ACMEpump、由ACME Cor 供货的3台漏了", "ACME|Cor", "问题：…pump、由… 供货的3台漏了"),
    ],
)
def test_part_of_a_name_in_a_review_note_is_hidden_and_the_rest_is_kept(name, source, reason, absent, present) -> None:
    engine = _Engine("⟦R1⟧ pumps", "⟦R1⟧ 3 pumps", reason=reason)
    value, marked = _translate(source, _protect(name), engine)
    assert value == f"{name} 3 pumps"
    prompt = engine.calls[1][1]
    assert not re.search(absent, prompt) and present in prompt and "上一稿译文：⟦R1⟧ pumps" in prompt
    assert marked == REASON_WITHHELD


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
    for nothing in (None, _checks_only()):
        assert hide_reference("ACME Corp 2 台", nothing) == "ACME Corp 2 台"
    rules._disable(rules.rules[0], "运行超时")
    assert hide_reference("ACME Corp 2 台", rules) == ""


def test_a_marker_the_model_made_up_changes_nothing_when_no_rule_hits() -> None:
    sent = []
    for rules in (_protect("ACME"), None):
        engine = _Engine("⟦R1⟧ pumps", "3 pumps", reason="漏了数量")
        assert _translate("水泵3台", rules, engine) == ("3 pumps", "")
        sent.append(engine.calls)
    assert sent[0] == sent[1]


@pytest.mark.parametrize(
    ("rules", "source", "replies", "reason", "sent", "expected"),
    [  # 数字和名称里的一样，意见不丢；名称紧挨别的词；原文没有的名称不带上一稿
        (_protect("Block 2"), "Block 2 不得在2 天内拆模", ["⟦R1⟧ is removed", "⟦R1⟧ shall not be removed within 2 days"],
         "应为不得在 2 天内拆模", "问题：应为不得在 2 天内拆模", ("Block 2 shall not be removed within 2 days", "")),
        (_protect(r"\bACME\b", MODE_REGEX), "由 ACME 供货3台水泵", ["⟦R1⟧pumps", "⟦R1⟧ 3 pumps"],
         "漏了数量", "上一稿译文：⟦R1⟧pumps", ("ACME 3 pumps", "")),
        (_protect("ACME France"), "ACME 的法国公司 2 台", ["by ACME France", "by ACME of France, 2 sets"],
         "ACME France 不对", "【重译要求】", ("by ACME of France, 2 sets", REASON_WITHHELD)),
    ],
)
def test_the_draft_and_note_are_kept_when_they_can_be_masked(rules, source, replies, reason, sent, expected) -> None:
    engine = _Engine(*replies, reason=reason)
    assert _translate(source, rules, engine) == expected
    prompt = engine.calls[1][1]
    assert sent in prompt and not re.search("ACME|Block|France", prompt)


def test_after_a_rule_is_disabled_the_draft_and_notes_are_left_out() -> None:
    rules = _protect("ACME Corp")
    rules._disable(rules.rules[0], "运行超时")
    engine = _Engine("ACME Corp pump", "ACME Corp pump, 2 sets", reason="ACME Corp 漏了数量")
    value, marked = _translate("ACME Corp 水泵 2 台", rules, engine)
    assert (value, marked) == ("ACME Corp pump, 2 sets", REASON_WITHHELD)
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


@pytest.mark.parametrize(
    ("replies", "written", "marked"),
    [
        (["⟦R2⟧ pays ⟦R1⟧", "⟦R1⟧ pays ⟦R2⟧ in 3 parts"], "ALPHA pays BRAVO in 3 parts", REASON_REORDERED),  # 改对了
        (["⟦R1⟧ pays ⟦R2⟧", "⟦R2⟧ pays ⟦R1⟧ in 3 parts"], "BRAVO pays ALPHA in 3 parts", REASON_REORDERED),  # 改反了
        (["⟦R2⟧ is paid by ⟦R1⟧", "⟦R2⟧ is paid by ⟦R1⟧ in 3 parts"], "BRAVO is paid by ALPHA in 3 parts", ""),
        (["⟦R1⟧向⟦R2⟧付款共3笔", "⟦R1⟧ pays ⟦R2⟧ in 3 parts"], "ALPHA pays BRAVO in 3 parts", ""),  # 照抄原文后重译
    ],
)
def test_a_revision_that_reorders_names_is_written_and_marked(replies, written, marked) -> None:
    assert _translate(_PAY, _parties(), _Engine(*replies)) == (written, marked)
