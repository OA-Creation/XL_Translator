"""大表格里「保护片段」不能因为累计用时中途停用：一停用，后面的名称就原样发出去。"""

from __future__ import annotations

import itertools
import re
import threading
from types import SimpleNamespace

from core.call_ledger import ACTIVE_RULES
from core.engine_dispatcher import translate_texts
from core.user_rules.model import KIND_CHECK, KIND_PROTECT, MODE_CONTAINS, MODE_REGEX, Match, Pack, Rule
from core.user_rules.session import RULE_SECONDS_PER_CHAR, RULE_TIME_BUDGET, RuleSession

_COMPANY = r"[一-龥]+有限公司"


def _protect(*extra: Rule) -> RuleSession:
    rule = Rule(name="protected", kind=KIND_PROTECT, match=Match(MODE_REGEX, _COMPANY))
    return RuleSession.build([Pack(name="test", rules=[rule, *extra])], target_lang="en", surface="excel")


def _clock(monkeypatch, *, cpu: float, wall: float = 0.0) -> None:
    """每看一次钟前进固定的量，每个线程各算各的，和机器快慢无关。"""
    local = threading.local()

    def tick(name: str, step: float) -> float:
        value = getattr(local, name, 0.0) + step
        setattr(local, name, value)
        return value

    monkeypatch.setattr("core.user_rules.session.time", SimpleNamespace(
        thread_time=lambda: tick("cpu", cpu), perf_counter=lambda: tick("wall", wall or cpu),
    ))


class _Counting:
    """数一数规则在每段文字上跑了几次。"""

    def __init__(self, pattern: re.Pattern[str]) -> None:
        self.pattern, self.seen = pattern, []

    def finditer(self, text):
        self.seen.append(text)
        return self.pattern.finditer(text)

    def search(self, text):
        return self.pattern.search(text)


def test_a_large_table_never_sends_the_name_in_clear(monkeypatch) -> None:
    texts = [f"第{index:05d}项外观检查及压力试验记录：" + "工" * 80 + "机电安装有限公司" for index in range(2000)]
    rules = _protect()
    # 每段用掉允许时间的九成，加起来超过 3 秒：只有固定的 3 秒时，中途就会停用。
    each = 0.9 * len(texts[0]) * RULE_SECONDS_PER_CHAR
    assert each * len(texts) > RULE_TIME_BUDGET
    _clock(monkeypatch, cpu=each)
    sent: list[str] = []

    class Engine:
        engine_name = "openai/fake"

        def translate_batch(self, texts, _target, _prompt, source_lang="zh"):
            sent.extend(texts)
            return {text: f"Item {len(text)} " + " ".join(re.findall(r"⟦R\d+⟧", text)) for text in texts}

    token = ACTIVE_RULES.set(rules)
    try:
        result = translate_texts(texts, Engine(), "en", "SYSTEM", 40, 16, source_lang="zh", review=False)
    finally:
        ACTIVE_RULES.reset(token)
    assert rules.report()[0]["disabled"] == ""
    assert len(sent) >= len(texts) and not any("有限公司" in text for text in sent)
    assert all("有限公司" in result[text] for text in texts)


def test_waiting_for_other_threads_does_not_count(monkeypatch) -> None:
    rules = _protect()
    _clock(monkeypatch, cpu=1e-6, wall=RULE_TIME_BUDGET)
    for index in range(50):
        assert rules.mask(f"{index}：机电安装有限公司")[1]
    assert rules.report()[0]["disabled"] == ""


def test_a_rule_that_is_slow_on_ordinary_text_is_still_disabled(monkeypatch) -> None:
    rules = _protect()
    _clock(monkeypatch, cpu=0.5)
    masked = [bool(rules.mask(f"{index}：机电安装有限公司")[1]) for index in range(20)]
    assert rules.report()[0]["disabled"] == "运行超时"
    assert masked[0] and not masked[-1]
    # 停用以后和以前一样：正文照原样发，补标记也不猜当时遮了什么。
    assert rules.mask("0：机电安装有限公司") == ("0：机电安装有限公司", [])
    assert rules.protected_fragments("0：机电安装有限公司") == []
    assert rules.placement_spans("0：机电安装有限公司") is None


def test_ordinary_text_before_it_does_not_let_a_stuck_rule_run_longer(monkeypatch) -> None:
    rules = _protect()
    _clock(monkeypatch, cpu=1e-6)
    for index in range(5000):
        rules.mask(f"{index}：" + "工" * 80)
    _clock(monkeypatch, cpu=0.5)
    stuck = 0
    while not rules.report()[0]["disabled"]:
        rules.mask(f"卡住 {stuck}")
        stuck += 1
        assert stuck < 10
    assert stuck == 7  # 每段 0.5 秒，和从头就卡住时一样


def test_a_stuck_text_every_few_hundred_ordinary_ones_still_disables_the_rule(monkeypatch) -> None:
    rules = _protect()
    now = [0.0]
    monkeypatch.setattr("core.user_rules.session.time", SimpleNamespace(thread_time=lambda: now[0]))

    class Pattern:
        def finditer(self, text):
            now[0] += 0.6 if text.startswith("卡住") else 1e-5
            return iter(())

    rules.rules[0].pattern = Pattern()
    stuck = 0
    while not rules.report()[0]["disabled"]:
        rules.mask(f"卡住 {stuck}")
        stuck += 1
        assert stuck < 10
        for index in range(400):
            rules.mask(f"{index}：" + "工" * 80)
    assert stuck == 6  # 每段 0.6 秒，中间的普通文字不抵扣


def test_many_rules_search_each_text_no_more_than_once_per_step() -> None:
    names = [f"第{index}公司" for index in range(300)]
    protect = [Rule(name=name, kind=KIND_PROTECT, match=Match(MODE_CONTAINS, name)) for name in names]
    rules = RuleSession.build([Pack(name="test", rules=protect)], target_lang="en", surface="excel")
    counting = [_Counting(item.pattern) for item in rules.rules]
    for item, pattern in zip(rules.rules, counting):
        item.pattern = pattern
    text = "由第7公司供货"
    masked, fragments = rules.mask(text)
    assert (masked, fragments) == ("由⟦R1⟧供货", ["第7公司"])
    assert rules.verify_protected({text: "Supplied by 第7公司"}) == {}
    assert all(pattern.seen == [text, text] for pattern in counting)  # 发出时一次，定稿核对时一次


def test_a_coarse_clock_does_not_disable_an_ordinary_rule(monkeypatch) -> None:
    """Windows 的处理器时间约 16 毫秒才跳一次：偶尔一段显得很慢，平均下来并不慢。"""
    rules = _protect()
    calls = itertools.count()
    text = "工" * 80
    # 每段实际用两成允许的时间，时钟攒够 15.6 毫秒才跳一次。
    each, step = 0.2 * len(text) * RULE_SECONDS_PER_CHAR, 0.0156
    monkeypatch.setattr("core.user_rules.session.time", SimpleNamespace(
        thread_time=lambda: (next(calls) * each) // step * step
    ))
    for index in range(20000):
        rules.mask(f"{index}{text}")
    assert rules.report()[0]["disabled"] == ""


def test_a_missing_translation_disables_the_check_instead_of_failing() -> None:
    check = Rule(name="check", kind=KIND_CHECK, match=Match(MODE_CONTAINS, "日期"), expect=Match(MODE_CONTAINS, "date"))
    rules = _protect(check)
    assert rules.check("日期", None) == ""
    assert [row["disabled"] for row in rules.report() if row["kind"] == KIND_CHECK] == ["运行出错（TypeError）"]
