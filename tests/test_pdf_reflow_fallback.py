"""段落重排排版时查不到定稿的段落也守「我的规则」（pdf_reflow_core.RuledFallback）。

有规则：受保护名称不进请求、译文里还在，附加要求带上，保护标记丢了就保留原文、标需复核，不改用明文再问。
没有规则：发给模型的字和以前一样。BabelDOC 的回答线程里也拿得到这次任务的规则。
"""

from __future__ import annotations

import functools
import queue
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.formats.pdf import babeldoc_component as component
from core.formats.pdf.babeldoc_component import reflow_rules
from core.formats.pdf.pdf_reflow_core import RuledFallback
from core.translation_core import resume_ledger
from core.translation_core.pipeline import translate_late_unit
from core.translation_core.rules_text import _rule_masked
from core.user_rules import model
from core.user_rules.active import ACTIVE_RULES
from core.user_rules.session import RULE_TIME_BUDGET, RuleSession, activate, deactivate
from tests import test_pdf_reflow_core as reflow
from tests.test_pdf_reflow_core import _no_backoff, tm  # noqa: F401 - fixtures

NAME = "ACME Corp"
SIGNED = f"It was signed by {NAME}."
LATE = "A paragraph seen only now."      # 假 BabelDOC 排版那一遍多出来的一段


class Recorder(reflow.Engine):
    """假模型：连提示词一起记；``lose`` 时丢掉「我的规则」的保护标记。"""

    def __init__(self, *, lose: bool = False) -> None:
        super().__init__()
        self.lose = lose
        self.prompts: list[str] = []
        self.chats: list[str] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="en"):
        self.prompts.append(system_prompt)
        out = super().translate_batch(texts, target_lang, system_prompt, source_lang)
        return {text: value.replace("⟦R1⟧", "") for text, value in out.items()} if self.lose else out

    def chat(self, system, user):
        self.chats.append(system + user)
        return ""


def _rule(kind: str, mode: str, value: str, **more) -> model.Rule:
    return model.Rule(name=value, kind=kind, match=model.Match(mode, value), **more)


def _session(*rules: model.Rule) -> RuleSession:
    rules = rules or (
        _rule(model.KIND_PROTECT, model.MODE_CONTAINS, NAME),
        _rule(model.KIND_KEEP, model.MODE_EQUALS, NAME),
        _rule(model.KIND_REQUIRE, model.MODE_CONTAINS, "signed", requirement="EXTRA-REQUIREMENT"),
    )
    return RuleSession.build([model.Pack(name="p", rules=list(rules))], target_lang="zh", surface="pdf")


def _fallback(engine, rules: RuleSession, *, stopped: bool = False, **ledgers) -> RuledFallback:
    calls: list[int] = []
    runner = SimpleNamespace(_stop_event=SimpleNamespace(is_set=lambda: stopped), calls=calls,
                             _record_api_call=lambda: calls.append(1), **ledgers)
    return RuledFallback(runner, translate_late_unit, service=reflow._service(engine), rules=rules,
                         extra_rules=reflow_rules())


def _ask(engine, *texts: str, rules: RuleSession | None = None, kind: str = "plain", **options):
    rules = rules or _session()
    fallback = _fallback(engine, rules, **options)
    token = activate(rules)
    try:
        return [fallback(kind, text) for text in texts], fallback
    finally:
        deactivate(token)


def test_names_are_masked_and_requirements_sent():
    engine = Recorder()
    (answer, other), fallback = _ask(engine, f"{NAME} signed for {{v1}} kN.", "The beam is dry.")
    assert engine.sent == ["⟦R1⟧ signed for ⟦1⟧ kN.", "The beam is dry."]
    assert NAME in answer and "{v1}" in answer and "⟦" not in answer
    first, second = engine.prompts
    assert "EXTRA-REQUIREMENT" in first and "EXTRA-REQUIREMENT" not in second
    assert reflow_rules() in first and reflow_rules() in second
    assert other and fallback.notes == {} and len(fallback._runner.calls) == 2


def test_styles_stay_and_a_name_split_by_a_style_is_still_masked():
    engine = Recorder()
    split = "<style id='1'>ACME</style> Corp"
    (styled, answer, kept), _ = _ask(
        engine, f"{NAME} owns it<style id='3'>2</style> and it is dry.", f"The {split} building is dry.", split)
    assert engine.sent == ["⟦R1⟧ owns it<g3>2</g3> and it is dry.", "The ⟦R1⟧ building is dry."]
    assert NAME in styled and styled.count("<style id='3'>") == styled.count("</style>") == 1
    assert NAME in answer
    assert kept == split     # 「保留原文」：不送模型，样式也留着


def test_a_lost_name_keeps_the_source_and_never_asks_in_the_clear(tmp_path):
    engine, rules = Recorder(lose=True), _session()
    (first,), fallback = _ask(engine, SIGNED, rules=rules)
    asked = len(engine.prompts)
    assert first == fallback("plain", SIGNED) == SIGNED and len(engine.prompts) == asked > 0   # 再问不重复付费
    assert all(NAME not in sent for sent in [*engine.sent, *engine.chats])
    assert list(fallback.notes) == [SIGNED]
    # 没过检查的页再排一次：模型恢复了就补得回来，照样遮着发；核心列过的不重复列
    fallback.listed[SIGNED] = ["未获得译文"]
    fallback.list_reviews("a.pdf", "a.pdf", tmp_path / "a.pdf", [1])
    engine.lose = False
    token = activate(rules)
    try:
        assert NAME in fallback("plain", SIGNED) != SIGNED
    finally:
        deactivate(token)
    assert len(engine.prompts) == asked + 1 and engine.sent[-1] == "It was signed by ⟦R1⟧." and fallback.notes == {}


def test_trial_masking_starts_with_a_fresh_clock(monkeypatch):
    # 试遮用的副本带着原来的卡住时间时，会误记一条「运行超时，本次任务已停用该规则」
    disabled: list[str] = []
    monkeypatch.setattr(RuleSession, "_disable", lambda _self, _item, why: disabled.append(why))
    rules = _session()
    for item in rules.rules:
        item.seconds = item.stuck = RULE_TIME_BUDGET + 1
    assert _rule_masked(rules, SIGNED) == ("It was signed by ⟦R1⟧.", [NAME]) and disabled == []


def test_the_check_rule_is_applied_to_the_answer():
    rule = _rule(model.KIND_CHECK, model.MODE_CONTAINS, "beam", expect=model.Match(model.MODE_CONTAINS, "钢梁"))
    (answer,), fallback = _ask(Recorder(), "The beam is dry.", rules=_session(rule))
    assert fallback.notes["The beam is dry."] and answer == "The beam is dry."


def test_stop_and_whole_prompts_send_nothing():
    engine = Recorder()
    with pytest.raises(RuntimeError, match="已停止"):
        _ask(engine, SIGNED, stopped=True)
    with pytest.raises(RuntimeError, match="不发送"):
        _ask(engine, SIGNED, kind="llm")
    assert engine.sent == engine.chats == []


def test_paid_answers_are_reused_when_the_task_is_resumed(tmp_path):
    ledger, rules, text = tmp_path / resume_ledger.LEDGER_NAME, _session(), f"{SIGNED}<style id='2'>1</style>"
    first, _ = _ask(Recorder(), text, rules=rules, _resume_writer=resume_ledger.LedgerWriter(ledger))
    engine = Recorder()
    second, _ = _ask(engine, text, rules=rules, _resume_replay=resume_ledger.load([ledger]))
    assert second == first and engine.sent == []


def _task(tmp_path, monkeypatch, engine, rules: RuleSession | None):
    from core.formats.pdf.pdf_vector import InplaceHooks
    from tests.test_babeldoc_component import _run_task

    reflow._layout_pages_follow_the_old_route(monkeypatch)
    fake = reflow._CoreRuns(good_pages={1, 2})
    hooks = functools.partial(InplaceHooks, text_service=reflow._service(engine))
    token = activate(rules)
    try:
        with patch("core.formats.pdf.pdf_vector.InplaceHooks", hooks):
            runner, _record, _client, logs, chats, _word = _run_task(tmp_path, fake_babeldoc=fake)
    finally:
        deactivate(token)
    return fake.calls[1]["answers"][2], runner, logs, chats


@pytest.mark.parametrize("rules", [None, RuleSession()], ids=["none", "empty"])
def test_without_rules_the_request_is_unchanged(tm, tmp_path, monkeypatch, rules):  # noqa: F811
    engine = Recorder()
    answer, _runner, _logs, chats = _task(tmp_path, monkeypatch, engine, rules)
    assert chats == [("SYSTEM", (
        "Translate the following text into 简体中文. Keep every placeholder such as "
        "{v1}, <style id='1'> and </style> unchanged and in place. "
        f"{reflow_rules()} Output only the translation, without any explanation.\n\n{LATE}"))]
    assert answer == "你好" and sorted(engine.sent) == sorted(reflow._PARAGRAPHS)


def test_with_rules_the_task_masks_the_late_paragraph_and_lists_it(tm, tmp_path, monkeypatch):  # noqa: F811
    engine = Recorder(lose=True)
    rules = _session(_rule(model.KIND_PROTECT, model.MODE_CONTAINS, "paragraph"))
    answer, runner, logs, chats = _task(tmp_path, monkeypatch, engine, rules)
    assert answer == LATE and chats == [] and "A ⟦R1⟧ seen only now." in engine.sent
    assert all("paragraph" not in text for text in [*engine.sent, *engine.chats])
    assert sum("需复核" in text and LATE in text for _level, text in logs) == 1
    (batch,) = next(iter(runner._babeldoc_batches.values())).values()
    assert batch["review_by_source"][LATE] and batch["fallback_answers"] == {LATE: LATE}


@pytest.mark.parametrize("ruled", [True, False])
def test_the_answer_thread_has_the_rules_of_this_task(tmp_path, monkeypatch, ruled):
    replies: list[str] = []

    class Worker:   # 子进程的样子：要一段译文，收到回话后说排好了
        def __init__(self, job, _path: Path) -> None:
            self.messages, self.output = queue.Queue(), tmp_path / "mono.pdf"
            self.messages.put({"call": {"id": 1, "kind": "plain", "text": SIGNED}})
            self.close = self.kill = self.stderr_tail = lambda: ""

        def reply(self, message) -> None:
            replies.append(message["text"])
            self.output.write_bytes(b"%PDF")
            self.messages.put({"done": {"mono": str(self.output)}})

    monkeypatch.setattr(component, "_Worker", Worker)
    engine, rules = Recorder(), _session() if ruled else None
    ask = _fallback(engine, rules) if rules else lambda _kind, text: f"direct {text}"
    seen: list[tuple[bool, object]] = []

    def translate(kind: str, text: str) -> str:
        seen.append((threading.current_thread() is threading.main_thread(), ACTIVE_RULES.get()))
        return ask(kind, text)

    token = activate(rules)
    try:
        assert component.translate_pdf(tmp_path / "a.pdf", tmp_path, pages=[1], lang_in="en", lang_out="zh",
                                       translate=translate, paths=(tmp_path,) * 3).ok
    finally:
        deactivate(token)
    assert seen == [(False, rules)]
    if ruled:
        assert engine.sent == ["It was signed by ⟦R1⟧."] and "EXTRA-REQUIREMENT" in engine.prompts[0]
        assert NAME in replies[0]
    else:
        assert replies == [f"direct {SIGNED}"]
