"""「我的规则」（工作包 6.1，细则 10.8，core.user_rules）：五种规则、出错隔离、翻译主函数里的接线。"""

from __future__ import annotations

import json
import re
import threading

import pytest

from core.engine_dispatcher import TranslationBatchRunStats, translate_texts, translate_texts_with_sources
from core.user_rules import store
from core.user_rules.model import (
    EXEMPT_SAME,
    EXPECT_PRESENT,
    KIND_CHECK,
    KIND_EXEMPT,
    KIND_KEEP,
    KIND_PROTECT,
    KIND_REQUIRE,
    MODE_CONTAINS,
    MODE_EQUALS,
    MODE_PATTERN,
    MODE_REGEX,
    Match,
    Pack,
    Rule,
    RuleError,
    When,
    compile_match,
    document,
    packs_from_document,
    validate_rule,
)
from core.user_rules.session import RULE_TIME_BUDGET, RuleEngine, RuleSession, activate, deactivate


class Engine:
    """假模型：把每段文字变成「T(原文)」；受保护标记原样留着（drop 时丢掉）。"""

    engine_name = "openai/fake"

    def __init__(self, *, drop_tokens: bool = False, plain: set[str] = frozenset(), table: dict[str, str] | None = None):
        self.drop_tokens = drop_tokens
        self.plain = set(plain)
        self.table = dict(table or {})
        self.calls: list[list[str]] = []
        self.prompts: list[str] = []
        self.lock = threading.Lock()

    def _one(self, text: str) -> str:
        if text in self.table:
            return self.table[text]
        if text in self.plain:
            return text
        value = f"T({text})"
        if self.drop_tokens:
            value = re.sub(r"⟦R\d+⟧", "", value)
        return value

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        with self.lock:
            self.calls.append(list(texts))
            self.prompts.append(system_prompt)
        return {text: self._one(text) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        with self.lock:
            self.calls.append(list(texts))
            self.prompts.append(system_prompt)
        return [
            TranslationLanguageResult(source_text=text, translation=self._one(text), source_lang="zh", target_lang="en")
            for text in texts
        ]


def rule(kind: str, value: str, mode: str = MODE_CONTAINS, **extra) -> Rule:
    return Rule(name=extra.pop("name", value), kind=kind, match=Match(mode, value), **extra)


def session(*rules: Rule, target: str = "en", surface: str = "excel", preset: str = "") -> RuleSession:
    return RuleSession.build([Pack(name="我的规则", rules=list(rules))], target_lang=target, surface=surface, preset=preset)


def run(texts, engine, rules: RuleSession | None, **kwargs):
    stats = kwargs.pop("stats", None) or TranslationBatchRunStats()
    result = translate_texts(
        list(texts), engine, "en", "SYSTEM", 10, 1, None, None,
        source_lang="zh", stats=stats, review=False, user_rules=rules, **kwargs,
    )
    return result, stats


# ── 数据和校验 ──


def test_pattern_matches_whole_codes_only():
    pattern = compile_match(Match(MODE_PATTERN, "KX-####"))
    text = "请选用 KX-2041 型号，KX-20A、kx-3310 和 KX-20411 不在此列。"
    assert [m.group(0) for m in pattern.finditer(text)] == ["KX-2041"]


def test_equals_ignores_surrounding_space():
    assert compile_match(Match(MODE_EQUALS, "TerraLink")).search("  TerraLink ")
    assert not compile_match(Match(MODE_EQUALS, "TerraLink")).search("TerraLink 2")


@pytest.mark.parametrize("value", ["(a+)+$", "(\\w*)*x", "(a)\\1", "[abc"])
def test_bad_regex_refused_on_save(value):
    with pytest.raises(RuleError) as caught:
        validate_rule(rule(KIND_KEEP, value, MODE_REGEX))
    assert caught.value.field == "match"


def test_rule_requires_its_own_fields():
    with pytest.raises(RuleError):
        validate_rule(rule(KIND_REQUIRE, "表头"))
    with pytest.raises(RuleError):
        validate_rule(rule(KIND_EXEMPT, "TerraLink"))
    validate_rule(rule(KIND_EXEMPT, "TerraLink", exempt=[EXEMPT_SAME]))


def test_document_round_trip_keeps_unknown_fields():
    raw = document([Pack(name="包", rules=[rule(KIND_KEEP, "A-###", MODE_PATTERN)])])
    raw["packs"][0]["future_field"] = 1
    raw["packs"][0]["rules"][0]["future_rule_field"] = "x"
    packs = packs_from_document(json.loads(json.dumps(raw)))
    again = document(packs)
    assert again["packs"][0]["future_field"] == 1
    assert again["packs"][0]["rules"][0]["future_rule_field"] == "x"


def test_broken_library_is_backed_up_not_blocking(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path))
    (tmp_path / store.FILE_NAME).write_text("{not json", encoding="utf-8")
    library = store.load()
    assert library.packs == []
    assert library.recovered_from and "broken" in library.recovered_from
    store.save([Pack(name="我的规则", rules=[rule(KIND_KEEP, "A-101", MODE_EQUALS)])])
    assert len(store.load().packs) == 1


def test_when_filters_by_target_surface_and_preset():
    r = rule(KIND_KEEP, "X", when=When(target_langs=["zh"], surfaces=["cad"], presets=["建筑图纸"]))
    assert not session(r, target="en", surface="cad", preset="建筑图纸")
    assert not session(r, target="zh", surface="excel", preset="建筑图纸")
    assert not session(r, target="zh", surface="cad", preset="")
    assert session(r, target="zh", surface="cad", preset="建筑图纸")


def test_disabled_pack_and_rule_are_skipped():
    off_rule = rule(KIND_KEEP, "A")
    off_rule.enabled = False
    assert not RuleSession.build([Pack(name="p", rules=[off_rule])], target_lang="en", surface="excel")
    assert not RuleSession.build([Pack(name="p", enabled=False, rules=[rule(KIND_KEEP, "A")])], target_lang="en", surface="excel")


# ── 五种规则经过翻译主函数 ──


def test_no_rules_calls_original_path_unchanged():
    engine = Engine()
    result, _ = run(["你好", "世界"], engine, None)
    assert result == {"你好": "T(你好)", "世界": "T(世界)"}
    assert engine.prompts == ["SYSTEM"]


def test_keep_rule_is_not_sent_and_returned_as_source():
    rules = session(rule(KIND_KEEP, "A-###", MODE_PATTERN))
    engine = Engine()
    result, _ = run(["A-101", "图号 A-101 见附图", "门"], engine, rules)
    assert result["A-101"] == "A-101"
    assert result["图号 A-101 见附图"].startswith("T(")
    assert all("A-101" != text for call in engine.calls for text in call)
    assert rules.keeps_source("A-101")
    assert rules.report()[0]["hits"] == 1


def test_protect_rule_masks_and_restores():
    rules = session(rule(KIND_PROTECT, "KX-####", MODE_PATTERN))
    engine = Engine()
    result, stats = run(["请选用 KX-2041 型号"], engine, rules)
    assert engine.calls[0] == ["请选用 ⟦R1⟧ 型号"]
    assert "⟦R1⟧" in engine.prompts[0]
    assert result["请选用 KX-2041 型号"] == "T(请选用 KX-2041 型号)"
    assert not stats.quality_reset_reasons


def test_protect_rule_dropped_token_keeps_source_and_flags():
    rules = session(rule(KIND_PROTECT, "KX-####", MODE_PATTERN, name="料号"))
    engine = Engine(drop_tokens=True)
    result, stats = run(["请选用 KX-2041 型号"], engine, rules, item_retries=1)
    # 当作没译出：交回原文，记成未译（不会把丢了料号的译文写出去）。
    assert result["请选用 KX-2041 型号"] == "请选用 KX-2041 型号"
    assert "请选用 KX-2041 型号" in stats.untranslated_sources | set(stats.quality_reset_reasons)


def test_protect_checked_again_after_final_text():
    rules = session(rule(KIND_PROTECT, "KX-####", MODE_PATTERN, name="料号"))
    results = {"请选用 KX-2041 型号": "Use model KX-2O41"}
    flagged = rules.verify_protected(results)
    assert results["请选用 KX-2041 型号"] == "请选用 KX-2041 型号"
    assert "料号" in flagged["请选用 KX-2041 型号"]
    assert rules.report()[0]["flagged"] == 1


def test_require_rule_appends_only_to_batches_that_hit():
    rules = session(rule(KIND_REQUIRE, "表头", requirement="表头使用名词短语，不加句号"))
    engine = Engine()
    run(["表头名称"], engine, rules)
    run(["正文"], engine, rules)
    assert "表头使用名词短语" in engine.prompts[0]
    assert engine.prompts[1] == "SYSTEM"


def test_check_rule_failure_goes_through_quality_filter():
    check = rule(
        KIND_CHECK, r"\d{4}年\d{1,2}月\d{1,2}日", MODE_REGEX, name="日期写法",
        expect=Match(MODE_REGEX, r"\d{4}-\d{2}-\d{2}"), expect_kind=EXPECT_PRESENT,
    )
    rules = session(check)
    source = "签订日期 2026年12月2日"
    engine = Engine(table={source: "Signing date: 2 Dec 2026"})
    result, stats = run([source], engine, rules)
    # 译文里没有要求的写法：不能复查（review=False），恢复成原文、记原因。
    assert result[source] == source
    assert "日期写法" in stats.quality_reset_reasons[source]
    row = rules.report()[0]
    assert row["hits"] == 1 and row["flagged"] == 1
    engine = Engine(table={source: "Signing date: 2026-12-02"})
    result, stats = run([source], engine, session(check))
    assert result[source] == "Signing date: 2026-12-02" and not stats.quality_reset_reasons


def test_check_rule_passing_translation_is_kept():
    check = rule(KIND_CHECK, "日期", name="日期", expect=Match(MODE_CONTAINS, "date"))
    rules = session(check)
    engine = Engine(table={"签订日期": "Signing date"})
    result, stats = run(["签订日期"], engine, rules)
    assert result["签订日期"] == "Signing date"
    assert not stats.quality_reset_reasons


def test_exempt_rule_waives_same_as_source():
    engine = Engine(plain={"TerraLink"})
    # 没有规则：英文产品名原样回来，官方检查会拦（中译英时纯外文原样回来是放行的，这里用中文混排）。
    text = "TerraLink 系统"
    engine.table[text] = text
    _, stats_plain = run([text], Engine(table={text: text}), None)
    assert text in stats_plain.quality_reset_reasons
    rules = session(rule(KIND_EXEMPT, "TerraLink", exempt=[EXEMPT_SAME, "residual"]))
    result, stats = run([text], Engine(table={text: text}), rules)
    assert result[text] == text
    assert text not in stats.quality_reset_reasons
    assert rules.keeps_source(text)


def test_priority_keep_wins_over_protect():
    rules = session(rule(KIND_PROTECT, "A-###", MODE_PATTERN), rule(KIND_KEEP, "A-###", MODE_PATTERN))
    engine = Engine()
    result, _ = run(["A-101"], engine, rules)
    assert result["A-101"] == "A-101" and engine.calls == []


def test_with_sources_path_applies_rules():
    rules = session(rule(KIND_KEEP, "A-101", MODE_EQUALS), rule(KIND_PROTECT, "KX-####", MODE_PATTERN))
    engine = Engine()
    results = translate_texts_with_sources(
        ["A-101", "选 KX-2041"], engine, "en", "SYSTEM", 10, 1, user_rules=rules,
    )
    assert results["A-101"].translation == "A-101"
    assert results["选 KX-2041"].translation == "T(选 KX-2041)"
    assert results["选 KX-2041"].source_text == "选 KX-2041"


def test_session_carried_by_context_into_pool_threads():
    from concurrent.futures import ThreadPoolExecutor

    from core.prompt_cache import carry_meter

    rules = session(rule(KIND_KEEP, "A-101", MODE_EQUALS))
    token = activate(rules)
    try:
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(carry_meter(lambda: run(["A-101"], Engine(), None)[0])).result()
    finally:
        deactivate(token)
    assert result == {"A-101": "A-101"}


# ── 出错隔离 ──


def test_rule_error_is_isolated(monkeypatch):
    rules = session(rule(KIND_REQUIRE, "表头", requirement="x"), rule(KIND_KEEP, "A-101", MODE_EQUALS))

    class Boom:
        def search(self, text):
            raise RuntimeError("boom")

        fullmatch = search

    rules.rules[0].pattern = Boom()  # 第一条是保留原文（优先级排序后）
    engine = Engine()
    result, _ = run(["A-101", "表头"], engine, rules)
    assert result["A-101"].startswith("T(")  # 出错的规则停用，翻译照常
    report = {row["kind"]: row for row in rules.report()}
    assert report[KIND_KEEP]["disabled"]


def test_slow_rule_is_disabled(monkeypatch):
    rules = session(rule(KIND_KEEP, "A-101", MODE_EQUALS))
    clock = iter([0.0, RULE_TIME_BUDGET + 1.0] + [100.0] * 20)
    monkeypatch.setattr("core.user_rules.session.time.thread_time", lambda: next(clock))
    rules.split_kept(["A-101"])
    assert rules.report()[0]["disabled"] == "运行超时"
    assert rules.split_kept(["A-101"]) == (["A-101"], [])


def test_rule_engine_delegates_attributes():
    engine = Engine()
    wrapped = RuleEngine(engine, session(rule(KIND_KEEP, "x")))
    assert wrapped.engine_name == "openai/fake"


# ── 混合语言、Word 复查、各格式「未译源文」判断 ─────────────────────────


def test_mixed_language_path_applies_rules(monkeypatch):
    from core import mixed_language

    seen: dict[str, object] = {}

    def plain(texts, *, system_prompt, **kwargs):
        seen["texts"] = list(texts)
        seen["prompt"] = system_prompt
        return {
            text: mixed_language.MixedLanguageResult(
                source=text, action=mixed_language.MIXED_ACTION_TRANSLATE,
                translation="use KX-2041 please" if "KX" in text else "plain sentence",
            )
            for text in texts
        }

    monkeypatch.setattr(mixed_language, "_translate_mixed_language_texts_plain", plain)
    rules = session(
        rule(KIND_KEEP, "A-###", MODE_PATTERN),
        rule(KIND_PROTECT, "KX-####", MODE_PATTERN),
        rule(KIND_REQUIRE, "请", requirement="REQ"),
        rule(KIND_CHECK, "一句话", expect=Match(MODE_CONTAINS, "sentence-x"), expect_kind=EXPECT_PRESENT, hint="须有 sentence-x"),
    )
    token = activate(rules)
    try:
        out = mixed_language.translate_mixed_language_texts(
            ["A-101", "请选用 KX-2041 Model", "普通的一句话 abc"], engine=None, target_lang="en", system_prompt="BASE"
        )
    finally:
        deactivate(token)
    assert seen["texts"] == ["请选用 KX-2041 Model", "普通的一句话 abc"]
    assert "KX-2041" in str(seen["prompt"]) and "REQ" in str(seen["prompt"])
    assert out["A-101"].translation == "A-101" and out["A-101"].has_translation
    assert out["请选用 KX-2041 Model"].translation == "use KX-2041 please"
    assert out["普通的一句话 abc"].action == mixed_language.MIXED_ACTION_UNCERTAIN
    assert {row["name"]: row["flagged"] for row in rules.report()}["一句话"] == 1


def test_word_evaluation_runs_check_and_exempt():
    from core.word_recovery_pool import _evaluate_word_translation

    rules = session(
        rule(KIND_CHECK, "日期", expect=Match(MODE_CONTAINS, "Date"), expect_kind=EXPECT_PRESENT),
        rule(KIND_EXEMPT, "TerraLink", exempt=[EXEMPT_SAME]),
    )
    token = activate(rules)
    try:
        bad = _evaluate_word_translation("日期栏", "time column", source_lang="zh", target_lang="en", allow_recovery=False)
        good = _evaluate_word_translation("日期栏", "Date column", source_lang="zh", target_lang="en", allow_recovery=False)
    finally:
        deactivate(token)
    assert not bad.accepted and bad.validation.issues[0].code == "user_rule"
    assert good.accepted
    # 最终仍没过的才计入「标需复核」：后一稿过了，所以是 0。
    assert {row["name"]: row["flagged"] for row in rules.report()}["日期"] == 0


def test_kept_text_is_not_reported_as_untranslated_source():
    from core.translation_coverage import looks_like_source_text

    rules = session(rule(KIND_KEEP, "图号", MODE_EQUALS))
    assert looks_like_source_text("图号", source_lang="zh", target_lang="en")
    token = activate(rules)
    try:
        rules.split_kept(["图号"])
        assert not looks_like_source_text("图号", source_lang="zh", target_lang="en")
    finally:
        deactivate(token)


def test_word_batches_skip_kept_and_wrap_engine(monkeypatch):
    from core import word_batching

    calls: dict[str, object] = {}

    def plain(texts, engine, *args, **kwargs):
        calls["texts"] = list(texts)
        calls["engine"] = engine
        return {text: f"T({text})" for text in texts}

    monkeypatch.setattr(word_batching, "_translate_word_texts_plain", plain)
    token = activate(session(rule(KIND_KEEP, "图号", MODE_EQUALS)))
    try:
        out = word_batching.translate_word_texts(["图号", "正文"], object(), "en", "", None, 1)
    finally:
        deactivate(token)
    assert calls["texts"] == ["正文"] and isinstance(calls["engine"], RuleEngine)
    assert out == {"图号": "图号", "正文": "T(正文)"}


# ── 规则页接口用的操作（core.user_rules.service）──────────────────────────


@pytest.fixture
def app_data(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "get_app_data_dir", lambda: tmp_path)
    return tmp_path


def test_service_test_and_range_check(app_data):
    from core.user_rules import service

    keep = {"kind": "keep", "match": {"mode": "pattern", "value": "A-###"}}
    result = service.test(keep, "A-101\n图号 A-101")
    assert result["ok"] and result["count"] == 1 and result["lines"][1]["spans"] == []
    assert not service.range_check(keep)["too_wide"]
    assert service.range_check({"kind": "keep", "match": {"mode": "regex", "value": ".*"}})["too_wide"]
    assert service.range_check({"kind": "protect", "match": {"mode": "contains", "value": "的"}})["too_short"]
    assert not service.test({"kind": "keep", "match": {"mode": "regex", "value": "(a+)+"}}, "aaa")["ok"]


def test_service_import_is_new_disabled_pack_and_export_round_trips(app_data):
    from core.user_rules import service

    service.save([{"name": "我的规则", "rules": [{"kind": "keep", "match": {"mode": "equals", "value": "图号"}}]}])
    exported = service.export([])
    assert exported["file_name"].endswith(".xltrules")
    preview = service.import_preview(exported["document"])
    assert preview["ok"] and preview["packs"][0]["rules"][0]["match"]["value"] == "图号"
    view = service.import_packs(exported["document"])
    names = [(pack["name"], pack["enabled"], pack["imported"]) for pack in view["packs"]]
    assert names == [("我的规则", True, False), ("我的规则（2）", False, True)]
    assert view["enabled_count"] == 1
    assert not service.import_preview({"format": "other"})["ok"]


def test_last_task_hits_are_recorded(app_data):
    store.record_last_hits([{"id": "r1", "hits": 3, "flagged": 1}])
    assert store.load_last_hits()["r1"]["hits"] == 3


def test_xltrules_is_detected_as_config_file(tmp_path):
    from core.config_file_detect import KIND_RULES, inspect_config_file

    file = tmp_path / "pack.xltrules"
    file.write_text(json.dumps(document([Pack(name="p", rules=[rule(KIND_KEEP, "A")])])), encoding="utf-8")
    info = inspect_config_file(str(file))
    assert info.kind == KIND_RULES and not info.error
