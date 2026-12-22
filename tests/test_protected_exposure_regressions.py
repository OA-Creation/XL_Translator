"""Regression probes for protected text in auxiliary model requests."""

from __future__ import annotations

import json
import re
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core import tm_manager
from core.context_pack import ContextEngine, ContextPack
from core.document_profile import request_document_profile
from core.engine_dispatcher import TranslationBatchRunStats, _retranslate_one, _ReviewContext, translate_texts
from core.internal_switches import FILE_TARGET_LANGUAGE_CHECK, TASK_TARGET_LANGUAGE_CHECK, is_enabled
from core.language_preflight import preflight_file_source_languages
from core.text_translation_service import TextTranslationService
from core.translation_core import resume_ledger
from core.translation_core.rules_page import deterministic_qa as page_deterministic_qa
from core.translation_core.rules_qa import self_heal_deterministic_qa
from core.unit_order import UnitOrder
from core.user_rules.model import (
    KIND_PROTECT,
    KIND_REQUIRE,
    MODE_CONTAINS,
    MODE_EQUALS,
    MODE_REGEX,
    Match,
    Pack,
    Rule,
)
from core.user_rules.session import PROTECT_HINT, RULE_TIME_BUDGET, RuleEngine, RuleSession, activate, deactivate
from settings import AppSettings
from tests import test_pdf_reflow_core as reflow


def _session() -> RuleSession:
    rule = Rule(
        name="company name",
        kind=KIND_PROTECT,
        match=Match(MODE_CONTAINS, "ACME Corp"),
    )
    return RuleSession.build([Pack(name="test", rules=[rule])], target_lang="fr", surface="excel")


class _RecordingEngine:
    engine_name = "openai/fake"

    def __init__(self, response: str = "⟦R1⟧ équipement 2 mm") -> None:
        self.calls: list[tuple[list[str], str]] = []
        self.response = response

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls.append((list(texts), system_prompt))
        return {text: self.response for text in texts}


def test_context_request_masks_protected_neighbor_text() -> None:
    rules = _session()
    token = activate(rules)
    try:
        pack = ContextPack()
        pack.note("待检修", near_left="ACME Corp Pump 2 mm")
        engine = _RecordingEngine()
        ContextEngine(engine, pack).translate_batch(["待检修"], "fr", "SYSTEM")
    finally:
        deactivate(token)

    sent, prompt = engine.calls[0]
    assert sent == ["待检修"]
    assert "ACME Corp" not in prompt
    assert "…" in prompt and "⟦R" not in prompt
    assert rules.report()[0]["hits"] == 0


def test_profile_request_masks_protected_sample_text() -> None:
    rules = _session()
    token = activate(rules)
    seen: list[tuple[str, str]] = []
    try:
        request_document_profile(
            lambda system, user: seen.append((system, user)) or "机械设备说明。",
            ["ACME Corp Pump 2 mm"],
            target_language="French",
            neighbor_rows=["ACME Corp Pump 2 mm"],
        )
    finally:
        deactivate(token)

    assert "ACME Corp" not in seen[0][1]
    assert "…" in seen[0][1] and "⟦R" not in seen[0][1]
    assert rules.report()[0]["hits"] == 0


def test_source_language_preflight_masks_protected_samples() -> None:
    rules = _session()
    token = activate(rules)
    seen: list[tuple[str, str]] = []
    try:
        preflight_file_source_languages(
            ["ACME Corp pump instructions"],
            target_lang="fr",
            request=lambda system, user: seen.append((system, user)) or {"source_langs": ["en"]},
        )
    finally:
        deactivate(token)

    payload = json.loads(seen[0][1])
    assert "ACME Corp" not in seen[0][1]
    assert payload["samples"][0] == "… pump instructions"
    assert rules.report()[0]["hits"] == 0


def test_deterministic_qa_repair_masks_source_and_previous_draft() -> None:
    rules = _session()
    token = activate(rules)
    engine = _RecordingEngine()
    try:
        result = self_heal_deterministic_qa(
            {"ACME Corp equipment 2 mm": "ACME Corp équipement 3 mm"},
            target_lang="fr",
            source_lang="en",
            engine=engine,
            system_prompt="SYSTEM",
            max_attempts=1,
        )
    finally:
        deactivate(token)

    assert result.fixed == {"ACME Corp equipment 2 mm": "ACME Corp équipement 2 mm"}
    sent, prompt = engine.calls[0]
    assert "ACME Corp" not in " ".join(sent)
    assert "ACME Corp" not in prompt
    assert rules.report()[0]["hits"] == 0


def test_deterministic_qa_translate_function_masks_source_and_previous_draft() -> None:
    rules = _session()
    seen: list[tuple[list[str], str]] = []

    def translate_fn(texts, prompt):
        seen.append((list(texts), prompt))
        return {texts[0]: "⟦R1⟧ équipement 2 mm"}

    result = self_heal_deterministic_qa(
        {"ACME Corp equipment 2 mm": "ACME Corp équipement 3 mm"},
        target_lang="fr",
        source_lang="en",
        translate_fn=translate_fn,
        system_prompt="SYSTEM",
        max_attempts=1,
        user_rules=rules,
    )

    assert result.fixed == {"ACME Corp equipment 2 mm": "ACME Corp équipement 2 mm"}
    sent, prompt = seen[0]
    assert "ACME Corp" not in " ".join(sent)
    assert "ACME Corp" not in prompt
    assert rules.report()[0]["hits"] == 0


def test_deterministic_qa_masks_protected_values_in_issue_hints() -> None:
    rules = _session()
    protected_number = Rule(
        name="protected number",
        kind=KIND_PROTECT,
        match=Match(MODE_CONTAINS, "2"),
    )
    rules.rules.extend(
        RuleSession.build([Pack(name="number", rules=[protected_number])], target_lang="fr", surface="excel").rules
    )
    token = activate(rules)
    engine = _RecordingEngine("⟦R1⟧ wall thickness ⟦R2⟧ mm")
    source = "ACME Corp thickness 2 mm"
    try:
        result = self_heal_deterministic_qa(
            {source: "ACME Corp thickness 4 inches"},
            target_lang="fr",
            source_lang="en",
            engine=engine,
            system_prompt="SYSTEM",
            max_attempts=1,
        )
    finally:
        deactivate(token)

    assert result.fixed == {source: "ACME Corp wall thickness 2 mm"}
    sent, prompt = engine.calls[0]
    assert "ACME Corp" not in " ".join(sent) + prompt
    assert " 2 " not in prompt
    assert "⟦R" in prompt


def test_quality_review_retranslation_masks_previous_draft() -> None:
    rules = _session()
    token = activate(rules)
    inner = _RecordingEngine()
    review = _ReviewContext(
        engine=RuleEngine(inner, rules),
        system_prompt="SYSTEM",
        api_scheduler=None,
        should_stop=None,
        error_callback=None,
        rounds=1,
        concurrency=1,
        extra_check=None,
        reason_lang="en",
        context_label="test",
    )
    try:
        result = _retranslate_one(
            "ACME Corp equipment 2 mm",
            "ACME Corp équipement 3 mm",
            "number mismatch",
            review=review,
            target_lang="fr",
            source_lang="en",
        )
    finally:
        deactivate(token)

    assert result == "ACME Corp équipement 2 mm"
    sent, prompt = inner.calls[0]
    assert sent == ["⟦R1⟧ equipment 2 mm"]
    assert "ACME Corp" not in prompt
    assert "⟦R1⟧" in prompt


def test_quality_review_retranslation_masks_raw_engine_source() -> None:
    rules = _session()
    token = activate(rules)
    engine = _RecordingEngine()
    review = _ReviewContext(
        engine=engine,
        system_prompt="SYSTEM",
        api_scheduler=None,
        should_stop=None,
        error_callback=None,
        rounds=1,
        concurrency=1,
        extra_check=None,
        reason_lang="en",
        context_label="test",
    )
    try:
        result = _retranslate_one(
            "ACME Corp equipment 2 mm",
            "ACME Corp équipement 3 mm",
            "number mismatch",
            review=review,
            target_lang="fr",
            source_lang="en",
        )
    finally:
        deactivate(token)

    assert result == "ACME Corp équipement 2 mm"
    sent, prompt = engine.calls[0]
    assert sent == ["⟦R1⟧ equipment 2 mm"]
    assert "ACME Corp" not in prompt
    assert "⟦R1⟧" in prompt


def test_qa_reuses_source_marker_identities_when_party_order_changes() -> None:
    party_rule = Rule(name="parties", kind=KIND_PROTECT, match=Match(MODE_REGEX, "ALPHA|BRAVO"))
    rules = RuleSession.build([Pack(name="test", rules=[party_rule])], target_lang="fr", surface="pdf")
    engine = _RecordingEngine("⟦R2⟧ est fourni par ⟦R1⟧ 2 mm x 3 mm")
    source = "ALPHA liefert an BRAVO 2 mm x 3 mm"
    token = activate(rules)
    try:
        result = self_heal_deterministic_qa(
            {source: "BRAVO est fourni par ALPHA 2 mm x 2 mm"},
            target_lang="fr",
            source_lang="de",
            engine=engine,
            max_attempts=1,
        )
    finally:
        deactivate(token)

    assert result.fixed == {source: "BRAVO est fourni par ALPHA 2 mm x 3 mm"}
    sent, prompt = engine.calls[0]
    assert sent == ["⟦R1⟧ liefert an ⟦R2⟧ 2 mm x 3 mm"]
    assert "上一版译文：⟦R2⟧ est fourni par ⟦R1⟧" in prompt


def test_qa_rejects_swapped_protected_markers_and_keeps_original_draft() -> None:
    party_rule = Rule(name="parties", kind=KIND_PROTECT, match=Match(MODE_REGEX, "ALPHA|BRAVO"))
    rules = RuleSession.build([Pack(name="test", rules=[party_rule])], target_lang="fr", surface="pdf")
    source = "ALPHA liefert an BRAVO 2 mm x 3 mm"
    original_draft = "BRAVO est fourni par ALPHA 2 mm x 2 mm"
    engine = _RecordingEngine("⟦R1⟧ est fourni par ⟦R2⟧ 2 mm x 3 mm")
    token = activate(rules)
    try:
        result = self_heal_deterministic_qa(
            {source: original_draft},
            target_lang="fr",
            source_lang="de",
            engine=engine,
            max_attempts=1,
        )
    finally:
        deactivate(token)

    assert result.fixed == {}
    assert source in result.flagged
    sent, prompt = engine.calls[0]
    assert sent == ["⟦R1⟧ liefert an ⟦R2⟧ 2 mm x 3 mm"]
    assert "上一版译文：⟦R2⟧ est fourni par ⟦R1⟧" in prompt


def test_swapped_qa_markers_never_reach_pdf_saved_final(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TRANSLATOR_SWITCH_FILE_TARGET_LANGUAGE_CHECK", "0")
    monkeypatch.setenv("TRANSLATOR_SWITCH_TASK_TARGET_LANGUAGE_CHECK", "0")
    assert not is_enabled(FILE_TARGET_LANGUAGE_CHECK)
    assert not is_enabled(TASK_TARGET_LANGUAGE_CHECK)

    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()

    party_rule = Rule(name="parties", kind=KIND_PROTECT, match=Match(MODE_REGEX, "ALPHA|BRAVO"))
    rules = RuleSession.build([Pack(name="test", rules=[party_rule])], target_lang="fr", surface="pdf")
    source = "ALPHA liefert an BRAVO 2mm x 3mm"
    engine = reflow.Engine()
    calls: list[tuple[list[str], str]] = []

    def translate(texts, target_lang, system_prompt, source_lang="zh"):
        calls.append((list(texts), system_prompt))
        if "【自动质检纠错要求】" in system_prompt:
            previous = re.search(r"上一版译文：([^\n]*)", system_prompt).group(1)
            reply = previous.replace("2mm x 2mm", "2 mm x 3 mm")
            reply = reply.replace("⟦R1⟧", "⟦SWAP⟧").replace("⟦R2⟧", "⟦R1⟧").replace("⟦SWAP⟧", "⟦R2⟧")
        else:
            reply = "⟦R2⟧ est fourni par ⟦R1⟧ 2mm x 2mm"
        return {text: reply for text in texts}

    engine.translate_batch = translate
    service = TextTranslationService(
        AppSettings(source_lang="de", target_lang="fr"),
        surface_key="pdf",
        rate_surface="pdf_text",
        source_lang="de",
        target_lang="fr",
        smart_mode=False,
    )
    ledger = tmp_path / "review.jsonl"
    token = activate(rules)
    try:
        with (
            patch("core.engine_dispatcher.build_role_engine", return_value=engine),
            patch("core.full_review_step.run_step", return_value=None),
        ):
            result = reflow.translate_paragraphs(
                [source],
                name="review.pdf",
                source_path=tmp_path / "review.pdf",
                work_dir=tmp_path / "core",
                service=service,
                term_memory=service.term_memory(),
                target_lang="fr",
                source_lang="de",
                extra_rules="",
                stop_event=threading.Event(),
                log=lambda *_: None,
                progress=lambda _: None,
                wait_if_paused=lambda: True,
                add_api_calls=lambda _: None,
                resume_writer=resume_ledger.LedgerWriter(ledger),
            )
    finally:
        deactivate(token)

    saved = tm_manager.lookup_batch([source], "de-fr").get(source)
    finals = [rows[source][0] for rows in resume_ledger.load([ledger]).finals.values() if source in rows]
    assert len(calls) >= 2
    assert calls[0][0] == ["⟦R1⟧ liefert an ⟦R2⟧ 2mm x 3mm"]
    assert all("ALPHA" not in " ".join(texts) + prompt and "BRAVO" not in " ".join(texts) + prompt for texts, prompt in calls)
    assert "上一版译文：⟦R2⟧ est fourni par ⟦R1⟧ 2mm x 2mm" in calls[1][1]
    assert source in result.review_by_source
    assert result.answers[source] == "BRAVO est fourni par ALPHA 2mm x 2mm"
    assert saved is None
    assert finals == []


def test_qa_rejects_reply_with_missing_protected_marker() -> None:
    rules = _session()
    engine = _RecordingEngine("équipement 2 mm")
    source = "ACME Corp equipment 2 mm"
    token = activate(rules)
    try:
        result = self_heal_deterministic_qa(
            {source: "ACME Corp équipement 3 mm"},
            target_lang="fr",
            source_lang="en",
            engine=engine,
            max_attempts=1,
        )
    finally:
        deactivate(token)

    assert source not in result.fixed
    assert source in result.flagged


def test_qa_hint_does_not_repeat_a_protected_number_from_a_changed_span() -> None:
    number_rule = Rule(name="dimension", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, "97463 mm"))
    rules = RuleSession.build([Pack(name="test", rules=[number_rule])], target_lang="fr", surface="pdf")
    engine = _RecordingEngine("appareil ⟦R1⟧")
    source = "device 97463 mm"
    token = activate(rules)
    try:
        result = self_heal_deterministic_qa(
            {source: "appareil 500 mm"},
            target_lang="fr",
            source_lang="en",
            engine=engine,
            max_attempts=1,
        )
    finally:
        deactivate(token)

    assert result.fixed == {source: "appareil 97463 mm"}
    sent, prompt = engine.calls[0]
    assert sent == ["device ⟦R1⟧"]
    assert "97463" not in prompt


def test_quality_retry_keeps_user_requirement_and_masks_review_reason_without_ambient_session() -> None:
    protect = Rule(name="company name", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, "ACME Corp"))
    require = Rule(
        name="formal French",
        kind=KIND_REQUIRE,
        match=Match(MODE_CONTAINS, "ACME Corp"),
        requirement="Use formal French and preserve ACME Corp.",
    )
    rules = RuleSession.build([Pack(name="test", rules=[protect, require])], target_lang="fr", surface="excel")
    engine = _RecordingEngine("⟦R1⟧ Veuillez entrer.")
    review = _ReviewContext(
        engine=engine,
        system_prompt="SYSTEM",
        api_scheduler=None,
        should_stop=None,
        error_callback=None,
        rounds=1,
        concurrency=1,
        extra_check=None,
        reason_lang="en",
        context_label="test",
    )
    import core.engine_dispatcher as dispatcher

    token = dispatcher._RULES.set(rules)
    try:
        first = RuleEngine(engine, rules).translate_batch(
            ["ACME Corp 请进"], "fr", "SYSTEM", source_lang="zh"
        )
        result = _retranslate_one(
            "ACME Corp 请进",
            "ACME Corp Entre !",
            "retain ACME Corp",
            review=review,
            target_lang="fr",
            source_lang="zh",
        )
    finally:
        dispatcher._RULES.reset(token)

    assert first == {"ACME Corp 请进": "ACME Corp Veuillez entrer."}
    assert result == "ACME Corp Veuillez entrer."
    assert len(engine.calls) == 2
    for sent, prompt in engine.calls:
        assert sent == ["⟦R1⟧ 请进"]
        assert "Use formal French and preserve ⟦R1⟧." in prompt
        assert "ACME Corp" not in prompt
    assert next(row["hits"] for row in rules.report() if row["name"] == "formal French") == 2


def test_quality_retry_rejects_swapped_party_markers_from_previous_draft() -> None:
    party_rule = Rule(name="parties", kind=KIND_PROTECT, match=Match(MODE_REGEX, "ALPHA|BRAVO"))
    rules = RuleSession.build([Pack(name="test", rules=[party_rule])], target_lang="fr", surface="pdf")
    engine = _RecordingEngine("⟦R1⟧ est fourni par ⟦R2⟧ 2 mm x 3 mm")
    review = _ReviewContext(
        engine=engine,
        system_prompt="SYSTEM",
        api_scheduler=None,
        should_stop=None,
        error_callback=None,
        rounds=1,
        concurrency=1,
        extra_check=None,
        reason_lang="en",
        context_label="test",
    )
    token = activate(rules)
    try:
        result = _retranslate_one(
            "ALPHA liefert an BRAVO 2 mm x 3 mm",
            "BRAVO est fourni par ALPHA 2 mm x 2 mm",
            "number mismatch",
            review=review,
            target_lang="fr",
            source_lang="de",
        )
    finally:
        deactivate(token)

    assert result is None
    sent, prompt = engine.calls[0]
    assert sent == ["⟦R1⟧ liefert an ⟦R2⟧ 2 mm x 3 mm"]
    assert "上一稿译文：⟦R2⟧ est fourni par ⟦R1⟧" in prompt


def test_auxiliary_fields_are_masked_before_normalization_and_clipping() -> None:
    protected = "ACME\u00a0Corp"
    rule = Rule(name="company", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, protected))
    rules = RuleSession.build([Pack(name="test", rules=[rule])], target_lang="fr", surface="excel")
    token = activate(rules)
    profile_calls: list[tuple[str, str]] = []
    preflight_calls: list[tuple[str, str]] = []
    context_engine = _RecordingEngine()
    try:
        request_document_profile(
            lambda system, user: profile_calls.append((system, user)) or "equipment",
            ["x" * 155 + " " + protected + " device"],
            target_language="French",
        )
        preflight_file_source_languages(
            ["x" * 235 + " " + protected + " pump"],
            target_lang="fr",
            request=lambda system, user: preflight_calls.append((system, user)) or {"source_langs": ["en"]},
        )
        pack = ContextPack()
        pack.note("current", near_left="x" * 82 + " " + protected + " device")
        ContextEngine(context_engine, pack).translate_batch(["current"], "fr", "SYSTEM")
    finally:
        deactivate(token)

    prompts = [profile_calls[0][1], preflight_calls[0][1], context_engine.calls[0][1]]
    for prompt in prompts:
        assert protected not in prompt
        assert "ACME Corp" not in prompt


def test_exact_protection_masks_normalized_office_auxiliary_text() -> None:
    protected = "ACME\u00a0Corp"
    rule = Rule(name="company", kind=KIND_PROTECT, match=Match(MODE_EQUALS, protected))
    rules = RuleSession.build([Pack(name="test", rules=[rule])], target_lang="fr", surface="excel")
    token = activate(rules)
    profile_calls: list[tuple[str, str]] = []
    preflight_calls: list[tuple[str, str]] = []
    context_engine = _RecordingEngine()
    try:
        request_document_profile(
            lambda system, user: profile_calls.append((system, user)) or "equipment",
            [protected],
            target_language="French",
        )
        preflight_file_source_languages(
            [protected],
            target_lang="fr",
            request=lambda system, user: preflight_calls.append((system, user)) or {"source_langs": ["en"]},
        )
        pack = ContextPack()
        pack.note("current", near_left=protected)
        ContextEngine(context_engine, pack).translate_batch(["current"], "fr", "SYSTEM")
    finally:
        deactivate(token)

    # 样本整段受保护：认语种、写文档说明都没有可看的字，不发请求。
    assert preflight_calls == [] and profile_calls == []
    for prompt in (context_engine.calls[0][1],):
        assert "ACME" not in prompt
        assert "Corp" not in prompt
        assert "…" in prompt and "⟦R" not in prompt


def test_existing_marker_does_not_skip_masking_in_auxiliary_requests_and_qa() -> None:
    rules = _session()
    source = "Inspect ⟦R1⟧ and ACME Corp device"
    token = activate(rules)
    profile_calls: list[tuple[str, str]] = []
    preflight_calls: list[tuple[str, str]] = []
    context_engine = _RecordingEngine()
    qa_engine = _RecordingEngine("Inspecter ⟦R1⟧ et l'appareil ⟦R2⟧")
    try:
        request_document_profile(
            lambda system, user: profile_calls.append((system, user)) or "equipment",
            [source],
            target_language="French",
        )
        preflight_file_source_languages(
            [source],
            target_lang="fr",
            request=lambda system, user: preflight_calls.append((system, user)) or {"source_langs": ["en"]},
        )
        pack = ContextPack()
        pack.note("current", near_left=source)
        ContextEngine(context_engine, pack).translate_batch(["current"], "fr", "SYSTEM")
        result = self_heal_deterministic_qa(
            {source: "Inspect ⟦R1⟧ and ACME Corp device ("},
            target_lang="fr",
            source_lang="en",
            engine=qa_engine,
            max_attempts=1,
        )
    finally:
        deactivate(token)

    assert result.fixed == {source: "Inspecter ⟦R1⟧ et l'appareil ACME Corp"}
    for prompt in (profile_calls[0][1], preflight_calls[0][1], context_engine.calls[0][1]):
        assert "ACME Corp" not in prompt
        assert "…" in prompt and "⟦R" not in prompt
    sent, prompt = qa_engine.calls[0]
    assert sent == ["Inspect ⟦R1⟧ and ⟦R2⟧ device"]
    assert "ACME Corp" not in prompt
    assert "上一版译文：Inspect ⟦R1⟧ and ⟦R2⟧ device (" in prompt


def test_format_placeholder_inside_protected_rule_is_masked_as_one_span() -> None:
    rule = Rule(name="part number", kind=KIND_PROTECT, match=Match(MODE_CONTAINS, "ACME{v7}Corp"))
    rules = RuleSession.build([Pack(name="test", rules=[rule])], target_lang="fr", surface="pdf")

    masked, fragments = rules.mask("ACME⟦1⟧Corp Wandstärke 2mm x 3mm")

    assert masked == "⟦R1⟧ Wandstärke 2mm x 3mm"
    assert fragments == ["ACME⟦1⟧Corp"]

    source = "ACME⟦1⟧Corp Wandstärke (2 mm x 3 mm)"
    engine = _RecordingEngine("⟦R1⟧ épaisseur de paroi (2 mm x 3 mm)")
    token = activate(rules)
    try:
        result = self_heal_deterministic_qa(
            {source: "ACME⟦1⟧Corp Wandstärke (2 mm x 3 mm"},
            target_lang="fr",
            source_lang="de",
            engine=engine,
            max_attempts=1,
        )
    finally:
        deactivate(token)

    assert result.fixed == {source: "ACME⟦1⟧Corp épaisseur de paroi (2 mm x 3 mm)"}
    sent, prompt = engine.calls[0]
    assert sent == ["⟦R1⟧ Wandstärke (2 mm x 3 mm)"]
    assert "ACME" not in prompt
    assert "Corp" not in prompt
    assert "上一版译文：⟦R1⟧ Wandstärke (2 mm x 3 mm" in prompt


def _protect(value: str, *, mode: str = MODE_CONTAINS, extra: list[Rule] | None = None) -> RuleSession:
    rule = Rule(name="protected", kind=KIND_PROTECT, match=Match(mode, value))
    return RuleSession.build([Pack(name="test", rules=[rule, *(extra or [])])], target_lang="fr", surface="pdf")


def test_qa_retries_without_a_draft_holding_a_protected_value_the_source_lacks() -> None:
    rules = _protect("ACME France")
    engine = _RecordingEngine("Livré par ACME Allemagne avec 2 mm x 3 mm")
    source = "Wird von ACME Frankreich geliefert mit 2 mm x 3 mm"
    result = self_heal_deterministic_qa(
        {source: "Livré par ACME France avec 2 mm x 2 mm"},
        target_lang="fr", source_lang="de", engine=engine, max_attempts=1, user_rules=rules,
    )
    # 上一稿不送（里面有原文对不上的受保护内容），但照样从原文重译。
    [(sent, prompt)] = engine.calls
    assert sent == [source]
    assert "ACME France" not in prompt
    assert "上一版译文：" not in prompt
    assert "⟦R" not in prompt
    assert result.fixed == {source: "Livré par ACME Allemagne avec 2 mm x 3 mm"}


def test_reply_with_a_marker_the_source_never_had_is_rejected() -> None:
    rules = _protect("ACME France")
    engine = _RecordingEngine("Pompe livrée par ⟦R1⟧")
    assert RuleEngine(engine, rules).translate_batch(["Pumpe"], "fr", "SYSTEM") == {}
    result = self_heal_deterministic_qa(
        {"Pumpe 2 mm": "Pompe 3 mm"},
        target_lang="fr", source_lang="de", engine=_RecordingEngine("⟦R1⟧ 2 mm"), max_attempts=1, user_rules=rules,
    )
    assert result.fixed == {}


def test_batch_requirement_lines_carry_no_marker_and_no_protected_name() -> None:
    require = Rule(
        name="article", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "公司"), requirement="Beta SA 前加 la société"
    )
    rules = RuleSession.build(
        [Pack(name="test", rules=[
            Rule(name="names", kind=KIND_PROTECT, match=Match(MODE_REGEX, "ACME Corp|Beta SA")), require,
        ])],
        target_lang="fr", surface="excel",
    )
    engine = _RecordingEngine("⟦R1⟧ société")
    RuleEngine(engine, rules).translate_batch(["ACME Corp 公司", "Beta SA 公司"], "fr", "SYSTEM")
    _sent, prompt = engine.calls[0]
    assert "… 前加 la société" in prompt
    assert "Beta SA" not in prompt
    assert "⟦R2⟧" not in prompt


def test_context_dependent_rule_is_masked_in_draft_and_reason() -> None:
    rules = _protect(r"(?<=客户：)\S+", mode=MODE_REGEX)
    source = "客户：张三丰 设备 2 mm"
    draft = "Client : 张三丰 équipement 3 mm"
    engine = _RecordingEngine("Client : ⟦R1⟧ équipement 2 mm")
    result = self_heal_deterministic_qa(
        {source: draft}, target_lang="fr", source_lang="zh", engine=engine, max_attempts=1, user_rules=rules
    )
    assert result.fixed == {source: "Client : 张三丰 équipement 2 mm"}
    review = _ReviewContext(
        engine=engine, system_prompt="SYSTEM", api_scheduler=None, should_stop=None, error_callback=None,
        rounds=1, concurrency=1, extra_check=None, reason_lang="zh", context_label="test",
    )
    token = activate(rules)
    try:
        _retranslate_one(source, draft, "客户张三丰写错了", review=review, target_lang="fr", source_lang="zh")
    finally:
        deactivate(token)
    assert len(engine.calls) == 2
    for sent, prompt in engine.calls:
        assert "张三丰" not in " ".join(sent) + prompt


def test_literal_marker_in_source_and_draft_keeps_its_identity() -> None:
    rules = _session()
    source = "ACME Corp see ⟦R1⟧ 2 mm"
    engine = _RecordingEngine("⟦R1⟧ voir ⟦R2⟧ 2 mm")
    result = self_heal_deterministic_qa(
        {source: "ACME Corp voir ⟦R1⟧ 3 mm"},
        target_lang="fr", source_lang="en", engine=engine, max_attempts=1, user_rules=rules,
    )
    assert result.fixed == {source: "ACME Corp voir ⟦R1⟧ 2 mm"}


def test_qa_retry_keeps_a_requirement_that_matches_protected_words() -> None:
    require = Rule(
        name="formal", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "ACME Corp"), requirement="Use formal French."
    )
    rules = _protect("ACME Corp", extra=[require])
    seen: list[str] = []

    def translate_fn(texts, prompt):
        seen.append(prompt)
        return {texts[0]: "⟦R1⟧ appareil 2 mm"}

    self_heal_deterministic_qa(
        {"ACME Corp device 2 mm": "ACME Corp appareil 3 mm"},
        target_lang="fr", source_lang="en", translate_fn=translate_fn, max_attempts=1, user_rules=rules,
    )
    assert "Use formal French." in seen[0]


def _review(engine) -> _ReviewContext:
    return _ReviewContext(
        engine=engine, system_prompt="SYSTEM", api_scheduler=None, should_stop=None, error_callback=None,
        rounds=1, concurrency=1, extra_check=None, reason_lang="en", context_label="test",
    )


def _retranslate(rules: RuleSession, engine, source: str, previous: str, reason: str) -> str | None:
    token = activate(rules)
    try:
        return _retranslate_one(
            source, previous, reason, review=_review(engine), target_lang="en", source_lang="zh"
        )
    finally:
        deactivate(token)


def test_quality_retry_does_not_take_the_word_it_for_the_protected_name() -> None:
    engine = _RecordingEngine("The ⟦R1⟧ system must be earthed and it must be de-energised")
    result = _retranslate(
        _protect("IT"), engine,
        "IT系统必须接地，且它必须断电", "The IT system must be grounded and it must be off", "wrong term",
    )
    assert result == "The IT system must be earthed and it must be de-energised"
    [(sent, prompt)] = engine.calls
    assert sent == ["⟦R1⟧系统必须接地，且它必须断电"]
    assert "上一稿译文：The ⟦R1⟧ system must be grounded and it must be off" in prompt


def test_qa_does_not_take_the_word_it_for_the_protected_name() -> None:
    source = "IT系统接地 2 mm，且它必须断电"
    engine = _RecordingEngine("The ⟦R1⟧ system is grounded 2 mm and it must be off")
    result = self_heal_deterministic_qa(
        {source: "The IT system is grounded 3 mm and it must be off"},
        target_lang="en", source_lang="zh", engine=engine, max_attempts=1, user_rules=_protect("IT"),
    )
    assert result.fixed == {source: "The IT system is grounded 2 mm and it must be off"}
    assert "上一版译文：The ⟦R1⟧ system is grounded 3 mm and it must be off" in engine.calls[0][1]


def test_quality_retry_translates_an_echoed_source_with_a_repeated_protected_number() -> None:
    engine = _RecordingEngine("Model ⟦R1⟧ length 2 mm stainless steel")
    source = "型号2 长度 2 mm 不锈钢"
    result = _retranslate(_protect(r"(?<=型号)\d+", mode=MODE_REGEX), engine, source, source, "still Chinese")
    assert result == "Model 2 length 2 mm stainless steel"
    [(sent, prompt)] = engine.calls
    assert sent == ["型号⟦R1⟧ 长度 2 mm 不锈钢"]
    assert "【重译要求】" in prompt and "译文：" not in prompt
    assert "still Chinese" in prompt


def test_qa_retries_without_the_draft_when_a_protected_number_repeats() -> None:
    source = "型号2 长度 2 mm"
    engine = _RecordingEngine("Model ⟦R1⟧ length 2 mm")
    result = self_heal_deterministic_qa(
        {source: "Model 2 length 2 inch"},
        target_lang="en", source_lang="zh", engine=engine, max_attempts=1,
        user_rules=_protect(r"(?<=型号)\d+", mode=MODE_REGEX),
    )
    assert result.fixed == {source: "Model 2 length 2 mm"}
    assert "上一版译文：" not in engine.calls[0][1]


def test_quality_retry_survives_a_protected_name_inside_a_longer_word() -> None:
    engine = _RecordingEngine("⟦R1⟧ pipe per the standard")
    result = _retranslate(_protect("PE"), engine, "PE管按规范", "PE pipe per SPEC", "wrong term")
    assert result == "PE pipe per the standard"
    assert "SPEC" not in engine.calls[0][1]


def test_dropped_draft_values_do_not_come_back_through_the_review_reason() -> None:
    rules = _protect(r"(?<=Client : )\S+", mode=MODE_REGEX)
    engine = _RecordingEngine("Client: Zhang San, equipment 2 mm")
    _retranslate(rules, engine, "客户 设备 2 mm", "Client : Dupont equipment", "Dupont is not in the source")
    assert len(engine.calls) == 1
    assert "Dupont" not in engine.calls[0][1]


def test_literal_matching_follows_the_case_setting_of_the_rule() -> None:
    def session(ignore_case: bool) -> RuleSession:
        # 只在「型号：」后面才命中，正文里别处的同一个词只能靠片段本身去找。
        rule = Rule(
            name="model", kind=KIND_PROTECT, match=Match(MODE_REGEX, r"(?<=型号：)[A-Z]+", ignore_case=ignore_case)
        )
        return RuleSession.build([Pack(name="test", rules=[rule])], target_lang="en", surface="pdf")

    exact, loose = session(False), session(True)
    for rules, expected in ((exact, "Model ⟦R1⟧ and cat"), (loose, "Model ⟦R1⟧ and ⟦R2⟧")):
        fragments = rules.mask("型号：CAT")[1]
        assert rules.mask_related("Model CAT and cat", fragments) == expected


def test_requirement_line_keeps_an_ordinary_word_that_differs_only_in_case() -> None:
    require = Rule(
        name="tone", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "系统"), requirement="Keep it formal"
    )
    rules = _protect("IT", extra=[require])
    engine = _RecordingEngine("⟦R1⟧ system")
    RuleEngine(engine, rules).translate_batch(["IT系统"], "en", "SYSTEM")
    RuleEngine(engine, rules).translate_batch(["IT系统", "IT系统二"], "en", "SYSTEM")
    assert all("- Keep it formal" in prompt for _sent, prompt in engine.calls)


def test_qa_tells_a_raw_engine_to_keep_the_markers() -> None:
    engine = _RecordingEngine("⟦R1⟧ équipement 2 mm")
    for source, draft, hinted in (
        ("ACME Corp equipment 2 mm", "ACME Corp équipement 3 mm", True),
        ("equipment 2 mm", "équipement 3 mm", False),
    ):
        engine.calls.clear()
        self_heal_deterministic_qa(
            {source: draft}, target_lang="fr", source_lang="en", engine=engine, max_attempts=1, user_rules=_session()
        )
        assert (PROTECT_HINT in engine.calls[0][1]) is hinted


def test_known_translation_of_a_header_is_kept_and_masked() -> None:
    rules = _protect(r"(?<=客户：)\S+", mode=MODE_REGEX)
    header = "客户：张三丰"
    token = activate(rules)
    try:
        pack = ContextPack()
        pack.note("待检修", header=header)
        pack.learn({header: "Client : 张三丰"})
        block = pack.block(["待检修"])
    finally:
        deactivate(token)
    assert "客户：…（已定译文：Client : …）" in block
    assert "张三丰" not in block


# ── 受保护标记换顺序：只有上一稿是原文、或没带上一稿时才允许，而且要标需复核 ──

_PAY = "ALPHA向BRAVO付款 2 mm x 3 mm"


def _parties() -> RuleSession:
    rule = Rule(name="parties", kind=KIND_PROTECT, match=Match(MODE_REGEX, "ALPHA|BRAVO"))
    return RuleSession.build([Pack(name="test", rules=[rule])], target_lang="en", surface="pdf")


def _heal(source: str, draft: str, reply: str, rules: RuleSession):
    engine = _RecordingEngine(reply)
    result = self_heal_deterministic_qa(
        {source: draft}, target_lang="en", source_lang="zh", engine=engine, max_attempts=1, user_rules=rules
    )
    return result, engine


class _ReviewedEngine(_RecordingEngine):
    """先答 ``replies[0]``，之后依次；复查员按 ``verdicts`` 依次判。"""

    def __init__(self, replies: list[str], verdicts: list[str]) -> None:
        super().__init__()
        self.replies = replies
        self.verdicts = verdicts

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.response = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return super().translate_batch(texts, target_lang, system_prompt, source_lang)

    def chat(self, _system, user):
        verdict = self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]
        return json.dumps({"results": [
            {"id": item["id"], "verdict": verdict, "reason": "wrong"} for item in json.loads(user)["items"]
        ]})


def _translate_reviewed(source: str, replies: list[str], verdicts: list[str], rounds: int = 1):
    engine = _ReviewedEngine(replies, verdicts)
    stats = TranslationBatchRunStats()
    results = translate_texts(
        [source], engine, "en", "SYSTEM", 10, 1, stats=stats, item_retries=rounds, user_rules=_parties()
    )
    return results, stats, engine


def test_echoed_source_then_reordered_reply_is_accepted_and_marked_for_review() -> None:
    results, stats, engine = _translate_reviewed(
        "ALPHA向BRAVO付款", ["⟦R1⟧向⟦R2⟧付款", "⟦R2⟧ is paid by ⟦R1⟧"], ["not_equivalent"]
    )
    # 好译文照样写进文件（不恢复成原文），同时标需复核、不进记忆库。
    assert results == {"ALPHA向BRAVO付款": "BRAVO is paid by ALPHA"}
    assert "【重译要求】" in engine.calls[-1][1]
    assert set(stats.review_drafts) == set(results)
    assert not stats.quality_reset_reasons


def test_same_order_reply_after_an_echo_is_accepted_without_a_mark() -> None:
    results, stats, _engine = _translate_reviewed(
        "ALPHA向BRAVO付款", ["⟦R1⟧向⟦R2⟧付款", "⟦R1⟧ pays ⟦R2⟧"], ["not_equivalent"]
    )
    assert results == {"ALPHA向BRAVO付款": "ALPHA pays BRAVO"}
    assert not stats.review_drafts and not stats.quality_reset_reasons


def test_two_names_swapped_after_an_echo_are_marked_for_review() -> None:
    # 程序分不清「正常调语序」和「两个名字写反」：都写入译文并标需复核。
    results, stats, _engine = _translate_reviewed(
        "ALPHA向BRAVO付款", ["⟦R1⟧向⟦R2⟧付款", "⟦R2⟧ pays ⟦R1⟧"], ["not_equivalent"]
    )
    assert results == {"ALPHA向BRAVO付款": "BRAVO pays ALPHA"}
    assert set(stats.review_drafts) == set(results)


def test_review_mark_survives_a_later_partial_revision() -> None:
    results, stats, engine = _translate_reviewed(
        "ALPHA向BRAVO付款共3笔",
        ["⟦R1⟧向⟦R2⟧付款共3笔", "⟦R2⟧ pays ⟦R1⟧", "⟦R2⟧ pays ⟦R1⟧ in 3 parts"],
        ["not_equivalent"],
        rounds=2,
    )
    assert "【改稿要求】" in engine.calls[-1][1]
    assert results == {"ALPHA向BRAVO付款共3笔": "BRAVO pays ALPHA in 3 parts"}
    assert set(stats.review_drafts) == set(results)


def test_reversed_draft_is_not_corrected_by_a_partial_revision_but_is_marked() -> None:
    # 上一稿把付款方、收款方写反了：改稿不许换顺序，所以改正稿被退回，写入上一稿并标需复核。
    results, stats, engine = _translate_reviewed(
        "ALPHA向BRAVO付款共3笔", ["⟦R2⟧ pays ⟦R1⟧", "⟦R1⟧ pays ⟦R2⟧ in 3 parts"], ["not_equivalent"]
    )
    assert "【改稿要求】" in engine.calls[-1][1]
    assert results == {"ALPHA向BRAVO付款共3笔": "BRAVO pays ALPHA"}
    assert set(stats.review_drafts) == set(results)


def test_echo_retry_still_needs_every_marker_exactly_once() -> None:
    for reply in ("⟦R2⟧ is paid", "⟦R2⟧ is paid by ⟦R1⟧ and ⟦R1⟧", "⟦R2⟧ is paid by ⟦R1⟧ and ⟦R3⟧"):
        engine = _RecordingEngine(reply)
        source = "ALPHA向BRAVO付款"
        assert _retranslate(_parties(), engine, source, source, "still Chinese") is None
        echo, _ = _heal(_PAY, _PAY.replace("3 mm", "4 mm"), reply + " 2 mm x 3 mm", _parties())
        fresh, _ = _heal(_PAY, "BRAVO and BRAVO 2 mm x 2 mm", reply + " 2 mm x 3 mm", _parties())
        assert echo.fixed == {} and fresh.fixed == {}
        assert _PAY in echo.flagged and _PAY in fresh.flagged


def test_partial_revision_keeps_the_order_of_the_markers_the_draft_still_has() -> None:
    # 上一稿丢了一个名字，也是改稿：剩下的名字不能换顺序。
    rules = _protect("ALPHA|BRAVO|CARGO", mode=MODE_REGEX)
    source = "ALPHA向BRAVO付款，CARGO收货 2 mm x 3 mm"
    draft = "ALPHA pays BRAVO 2 mm x 2 mm"
    for reply, accepted in (
        ("⟦R2⟧ pays ⟦R1⟧, ⟦R3⟧ receives 2 mm x 3 mm", False),
        ("⟦R3⟧ receives, ⟦R1⟧ pays ⟦R2⟧ 2 mm x 3 mm", True),
    ):
        healed, _ = _heal(source, draft, reply, rules)
        assert bool(healed.fixed) is accepted
        revised = _retranslate(rules, _RecordingEngine(reply), source, draft, "one party is missing")
        assert (revised is not None) is accepted


def test_qa_reordered_full_retranslation_is_fixed_and_marked_for_review() -> None:
    # 「BRAVO」多出一处，上一稿不能送：没带上一稿，允许换顺序。
    result, engine = _heal(
        _PAY, "BRAVO and BRAVO 2 mm x 2 mm", "⟦R2⟧ is paid by ⟦R1⟧ 2 mm x 3 mm", _parties()
    )
    assert "上一版译文：" not in engine.calls[0][1]
    assert result.fixed == {_PAY: "BRAVO is paid by ALPHA 2 mm x 3 mm"}
    assert _PAY in result.flagged and _PAY in result.flagged_issues

    same, _ = _heal(_PAY, "BRAVO and BRAVO 2 mm x 2 mm", "⟦R1⟧ pays ⟦R2⟧ 2 mm x 3 mm", _parties())
    assert same.fixed and not same.flagged


def test_qa_echoed_source_then_reordered_reply_is_fixed_and_marked_for_review() -> None:
    source = "ALPHA向BRAVO付款（2 mm）"
    result, _ = _heal(source, "ALPHA向BRAVO付款（2 mm", "⟦R2⟧ is paid by ⟦R1⟧ (2 mm)", _parties())
    assert result.fixed == {source: "BRAVO is paid by ALPHA (2 mm)"}
    assert source in result.flagged


def test_pdf_page_writes_a_reordered_qa_translation_and_lists_it_for_review() -> None:
    row = {
        "source_text": _PAY, "model_input": _PAY, "translation": "BRAVO and BRAVO 2 mm x 2 mm",
        "translation_source": "model", "decision": "write", "decision_reason": "model_translation",
    }
    job = SimpleNamespace(
        to_model=[row], target_lang="en", source_lang="zh", strong_retry=None, prompt="SYSTEM", log=None,
        translate=lambda texts, _prompt: {texts[0]: "⟦R2⟧ is paid by ⟦R1⟧ 2 mm x 3 mm"},
        fmt=SimpleNamespace(clean_text=str, norm_text=str),
    )
    token = activate(_parties())
    try:
        page_deterministic_qa(job)
    finally:
        deactivate(token)
    assert row["translation"] == "BRAVO is paid by ALPHA 2 mm x 3 mm"
    assert row["decision"] == "write"
    assert row["key_info_review"]


def _pdf_row_after_qa(reply: str) -> dict:
    row = {
        "source_text": _PAY, "model_input": _PAY, "translation": "ALPHA pays BRAVO 2 mm x 2 mm",
        "translation_source": "model", "decision": "write", "decision_reason": "model_translation",
    }
    job = SimpleNamespace(
        to_model=[row], target_lang="en", source_lang="zh", strong_retry=None, prompt="SYSTEM", log=None,
        translate=lambda texts, _prompt: {texts[0]: reply},
        fmt=SimpleNamespace(clean_text=str, norm_text=str),
    )
    token = activate(_parties())
    try:
        page_deterministic_qa(job)
    finally:
        deactivate(token)
    return row


def test_pdf_page_keeps_the_draft_when_a_revision_is_refused_only_for_marker_order() -> None:
    row = _pdf_row_after_qa("⟦R2⟧ is paid by ⟦R1⟧ 2 mm x 3 mm")
    assert row["translation"] == "ALPHA pays BRAVO 2 mm x 2 mm"
    assert row["decision"] == "write"
    assert row["key_info_review"]


def test_pdf_page_still_restores_the_source_when_the_reply_is_otherwise_unusable() -> None:
    # 缺标记、重复标记，或换了顺序且数字仍错：照旧退回原文。
    for reply in (
        "⟦R2⟧ is paid 2 mm x 3 mm",
        "⟦R2⟧ is paid by ⟦R1⟧ and ⟦R1⟧ 2 mm x 3 mm",
        "⟦R2⟧ is paid by ⟦R1⟧ 2 mm x 2 mm",
    ):
        row = _pdf_row_after_qa(reply)
        assert row["translation"] == _PAY, reply
        assert row["decision"] == "review", reply


def test_broad_regex_rule_leaves_numbers_in_requirement_lines_alone() -> None:
    require = Rule(
        name="short", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "设备"), requirement="不超过8个词"
    )
    rules = _protect(r"\d+", mode=MODE_REGEX, extra=[require])
    for texts in (["设备 2 台"], ["设备 2 台", "设备 3 台"]):
        engine = _RecordingEngine("x")
        RuleEngine(engine, rules).translate_batch(texts, "en", "SYSTEM")
        assert "不超过8个词" in engine.calls[0][1]


def test_literal_name_only_in_a_requirement_line_is_not_sent() -> None:
    require = Rule(
        name="who", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "设备"), requirement="Write for ACME Corp."
    )
    for mode in (MODE_CONTAINS, MODE_EQUALS):
        rules = _protect("ACME Corp", mode=mode, extra=[require])
        for texts in (["设备 甲"], ["设备 甲", "设备 乙"]):
            engine = _RecordingEngine("x")
            RuleEngine(engine, rules).translate_batch(texts, "en", "SYSTEM")
            prompt = engine.calls[0][1]
            assert "ACME" not in prompt and "Write for …." in prompt


# ── 遮参考文字不占翻译请求的时间上限 ──

_COMPANY = r"[\u4e00-\u9fa5（）()A-Za-z0-9]+(?:有限公司|集团|设计院|研究院)"


class _CountingPattern:
    """包住编译好的正则：数每段文字被找过几次；``fail_on`` 命中的文字报错。"""

    flags = 0

    def __init__(self, pattern: re.Pattern[str], fail_on=lambda _text: False) -> None:
        self.pattern = pattern
        self.fail_on = fail_on
        self.seen: list[str] = []

    def finditer(self, text: str):
        self.seen.append(text)
        if self.fail_on(text):
            raise RecursionError("boom")
        return self.pattern.finditer(text)

    def search(self, text: str):
        return self.pattern.search(text)


class _MarkerEngine(_RecordingEngine):
    """把标记原样留在译文里的假模型。"""

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls.append((list(texts), system_prompt))
        return {
            text: f"Texte {index} " + " ".join(re.findall(r"⟦R\d+⟧", text)) for index, text in enumerate(texts)
        }

    def sent(self) -> str:
        return "\n".join([*(text for texts, _ in self.calls for text in texts), *(prompt for _, prompt in self.calls)])


def _per_thread_clock(step: float):
    """每看一次表走一格，各线程各走各的：一次匹配正好算一格，和机器快慢、线程抢占无关。"""
    local = threading.local()

    def tick() -> float:
        local.now = getattr(local, "now", 0.0) + step
        return local.now

    return SimpleNamespace(perf_counter=tick, thread_time=tick)


def test_large_table_keeps_the_rule_on_and_leaks_nothing(monkeypatch) -> None:
    rows = 12000
    names = ["华东" + "".join("甲乙丙丁戊己庚辛壬癸"[int(d)] for d in f"{row:05d}") + "机电安装工程有限公司" for row in range(rows)]
    items = [f"第{name[2:7]}项外观检查" for name in names]
    firms = [f"{item}：{name}" for item, name in zip(items, names)]
    rules = _protect(_COMPANY, mode=MODE_REGEX)
    order, pack = UnitOrder(), ContextPack()
    texts = [*items, *firms]
    # main 每条原文找两次（送出时、定稿核对时）；上限只留三次的量，参考文字占进来就会超。
    monkeypatch.setattr("core.user_rules.session.time", _per_thread_clock(RULE_TIME_BUDGET / (3 * len(texts))))
    engine = _MarkerEngine()
    token = activate(rules)
    try:
        for header, column in (("检查项目", items), ("供应单位", firms)):
            for item, text in zip(items, column):
                pack.note(text, place=("工作表「清单」",), header=header, row=item, cross_blocks=False)
                order.add(text, file=0, block=(0, 1), parent=(0,), kind="table_cell")
        pack.attach_order(order)
        result = translate_texts(
            texts, engine, "fr", "SYSTEM", 40, 16, None, None,
            source_lang="zh", review=False, unit_order=order, context_pack=pack,
        )
    finally:
        deactivate(token)

    assert rules.report()[0]["disabled"] == "" and not rules.rules[0].aux_off
    assert "有限公司" not in engine.sent()
    assert any("前文：" in prompt for _, prompt in engine.calls)
    assert all(result[firm] != firm and name in result[firm] for firm, name in zip(firms, names))


def test_auxiliary_masking_looks_at_each_text_once_and_never_spends_the_request_budget() -> None:
    rules = _protect(_COMPANY, mode=MODE_REGEX)
    pattern = rules.rules[0].pattern = _CountingPattern(rules.rules[0].pattern)
    token = activate(rules)
    try:
        pack = ContextPack()
        for _ in range(3):
            pack.note("外观检查", place=("华东机电集团",), header="供应单位", row="江南设计院")
        for _ in range(3):
            pack.block(["外观检查"])
            preflight_file_source_languages(["江南设计院图纸"], target_lang="fr", request=lambda *_: {})
            request_document_profile(lambda *_: "", ["江南设计院图纸"], target_language="fr")
    finally:
        deactivate(token)

    assert len(pattern.seen) == len(set(pattern.seen))
    assert rules.rules[0].seconds == 0.0


def test_auxiliary_cache_is_bounded_and_belongs_to_one_session(monkeypatch) -> None:
    monkeypatch.setattr("core.user_rules.session.AUX_CACHE_SIZE", 2500)
    first, second = _protect("ACME Corp"), _protect("Globex")
    for index in range(100):
        assert first.redact(f"ACME Corp {index}") == f"… {index}"
    assert 0 < len(first._aux_cache) < 10
    assert first._aux_size == sum(first._aux_cost(*entry) for entry in first._aux_cache.items()) <= 2500
    assert second.redact("ACME Corp 99") == "ACME Corp 99"


def _broken_auxiliary(monkeypatch, failure: str, source: str, *extra: Rule) -> RuleSession:
    """遮参考文字超时或报错、遮要翻译的原文正常的一份规则。"""
    rules = _protect("ACME Corp", extra=list(extra))
    if failure == "timeout":
        monkeypatch.setattr("core.user_rules.session.AUX_TIME_BUDGET", -1.0)
    else:
        item = next(item for item in rules.rules if item.rule.kind == KIND_PROTECT)
        item.pattern = _CountingPattern(item.pattern, lambda text: text != source)
    return rules


@pytest.mark.parametrize("failure", ["timeout", "error"])
def test_failed_auxiliary_masking_drops_the_text_and_keeps_protecting_requests(monkeypatch, failure) -> None:
    source = "ACME Corp pump"
    require = Rule(name="r", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "pump"), requirement="Write ACME Corp in full")
    rules = _broken_auxiliary(monkeypatch, failure, source, require)
    seen: list[str] = []

    def request(system, user):
        seen.append(system + user)
        return {"source_langs": ["en"]}

    order, pack = UnitOrder(), ContextPack()
    neighbours = ["Supplied by ACME Corp", source, "Checked by ACME Corp"]
    engine = _MarkerEngine()
    token = activate(rules)
    try:
        for text in neighbours:
            pack.note(text, place=("ACME Corp site",), header="ACME Corp list", row="ACME Corp row")
            pack.note(text, place=("ACME Corp site",), header="ACME Corp list")
            order.add(text, file=0, block=(0, 1), parent=(0,), kind="paragraph")
        pack.attach_order(order)
        pack.learn({"Supplied by ACME Corp": "Fourni par ACME Corp"})
        result = translate_texts(
            [source], engine, "fr", "SYSTEM", 10, 1, None, None,
            source_lang="en", review=False, unit_order=order, context_pack=pack,
        )
        request_document_profile(request, neighbours, target_language="fr", neighbor_rows=neighbours)
        preflight_file_source_languages(neighbours, target_lang="fr", request=request)
        contexts = pack.review_contexts(neighbours)
    finally:
        deactivate(token)

    assert "ACME" not in engine.sent()
    assert "ACME" not in "\n".join([*seen, *contexts.values()])
    assert result == {source: "Texte 0 ACME Corp"}
    assert not any(row["disabled"] for row in rules.report())


@pytest.mark.parametrize("failure", ["timeout", "error"])
def test_failed_auxiliary_masking_sends_no_draft_or_reason_when_retrying(monkeypatch, failure) -> None:
    source = "ACME Corp equipment 2 mm"
    rules = _broken_auxiliary(monkeypatch, failure, source)
    engine = _RecordingEngine()
    result = self_heal_deterministic_qa(
        {source: "ACME Corp équipement 3 mm"}, target_lang="fr", source_lang="en",
        engine=engine, system_prompt="SYSTEM", max_attempts=1, user_rules=rules,
    )
    assert result.fixed == {source: "ACME Corp équipement 2 mm"}
    assert _retranslate(rules, engine, source, "ACME Corp équipement", "ACME Corp is wrong") == "ACME Corp équipement 2 mm"
    assert len(engine.calls) == 2
    assert all("ACME" not in "".join(texts) + prompt for texts, prompt in engine.calls)


def test_quality_retry_still_works_after_the_rule_is_disabled_for_requests() -> None:
    rules = _protect("ACME Corp")
    rules.rules[0].disabled = "运行超时"
    engine = _RecordingEngine("Pompe ACME Corp")
    assert _retranslate(rules, engine, "ACME Corp pump", "ACME Corp x", "wrong") == "Pompe ACME Corp"
    assert "ACME" not in engine.calls[0][1] and "⟦R" not in engine.calls[0][1]


def test_repeated_text_is_masked_before_it_is_clipped() -> None:
    rules = _protect("华东机电设备安装工程有限公司")
    token = activate(rules)
    try:
        order, pack = UnitOrder(), ContextPack()
        for text in ("外观检查", "华东机电设备安装工程有限公司"):
            pack.note(text, place=("清单",))
            pack.note(text, place=("清单",))
            order.add(text, file=0, block=(0, 1), parent=(0,), kind="paragraph")
        pack.attach_order(order)
        block = pack.block(["华东机电设备安装工程有限公司"])
    finally:
        deactivate(token)
    assert "出现不止一处" in block and "华东" not in block


# ── 附加要求：每个带上它的请求入口 ──

_CODE = r"[A-Z]{3}-\d{4}"


def _with_note(extra_requirement: str = "编号写成 No. ABC-1234 的样子") -> RuleSession:
    require = Rule(
        name="style", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "设备"), requirement=extra_requirement
    )
    return _protect(_CODE, mode=MODE_REGEX, extra=[require])


def test_page_self_heal_through_translate_texts_hides_the_source_value_in_requirements() -> None:
    from core.engine_dispatcher import translate_texts

    rules = _with_note()
    engine = _RecordingEngine("⟦R1⟧ 安装说明（甲区）")

    def translate_fn(texts, prompt):
        return translate_texts(texts, engine, "en", prompt, 5, 1, user_rules=rules)

    source = "设备ABC-1234安装说明（甲区）"
    self_heal_deterministic_qa(
        {source: "ABC-1234 manual (area A"}, target_lang="en", source_lang="zh",
        translate_fn=translate_fn, max_attempts=1, user_rules=rules,
    )
    assert engine.calls
    for sent, prompt in engine.calls:
        assert "ABC-1234" not in " ".join(sent) + prompt
        assert "编号写成 No. … 的样子" in prompt


def test_premasked_text_without_source_fragments_hides_every_protected_value() -> None:
    rules = _with_note()
    for method in ("translate_batch", "translate_batch_with_sources"):
        engine = _RecordingEngine("x")
        engine.translate_batch_with_sources = lambda texts, lang, prompt, source_lang="auto", engine=engine: (
            engine.calls.append((list(texts), prompt)) or []
        )
        for text in ("设备⟦R1⟧说明", "设备⟦1⟧说明"):
            getattr(RuleEngine(engine, rules), method)([text], "en", "SYSTEM")
        assert len(engine.calls) == 2
        for _sent, prompt in engine.calls:
            assert "ABC-1234" not in prompt and "编号写成" in prompt


def test_disabled_protection_rule_still_hides_values_in_requirements() -> None:
    rules = _with_note()
    next(item for item in rules.rules if item.rule.kind == KIND_PROTECT).disabled = True
    engine = _RecordingEngine("x")
    RuleEngine(engine, rules).translate_batch(["设备说明"], "en", "SYSTEM")
    assert "ABC-1234" not in engine.calls[0][1]


def test_office_language_retry_hides_requirement_values() -> None:
    from core.translation_core.rules_task import _retry_sentence as office_retry
    from tests.test_flow_target_language import ENGLISH, FRENCH, _office_job

    require = Rule(name="who", kind=KIND_REQUIRE, match=Match(MODE_REGEX, r"\S"), requirement="Ecrire pour ACME Corp.")
    job = _office_job(ENGLISH, FRENCH)
    token = activate(_protect("ACME Corp", mode=MODE_EQUALS, extra=[require]))
    try:
        office_retry(job, ENGLISH)
    finally:
        deactivate(token)
    calls = job.shell.engine.translate_batch.call_args_list
    assert calls
    for call in calls:
        assert "Ecrire pour …." in call.args[2]
        assert "Ecrire pour ACME" not in call.args[2]


def test_page_language_retry_hides_requirement_values() -> None:
    from core.translation_core.rules_page import _retry_sentence as page_retry

    require = Rule(name="who", kind=KIND_REQUIRE, match=Match(MODE_CONTAINS, "设备"), requirement="Ecrire pour ACME Corp.")
    rules = _protect("ACME Corp", mode=MODE_EQUALS, extra=[require])
    seen: list[str] = []

    def sender(texts, prompt):
        seen.append(prompt)
        return {texts[0]: "Équipement"}

    job = SimpleNamespace(
        translate=sender, session=None, target_lang="fr", source_lang="zh", errors=[],
        fmt=SimpleNamespace(prompt="SYSTEM", named_source=False, clean_text=str, error_reason=str),
    )
    token = activate(rules)
    try:
        page_retry(job, "设备安装说明", [], lambda t, _f: (t, []), lambda t, _f: t)
    finally:
        deactivate(token)
    assert seen
    assert all("Ecrire pour …." in prompt and "ACME" not in prompt for prompt in seen)
