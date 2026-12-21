"""Regression probes for protected text in auxiliary model requests."""

from __future__ import annotations

import json

from core.context_pack import ContextEngine, ContextPack
from core.document_profile import request_document_profile
from core.engine_dispatcher import _retranslate_one, _ReviewContext
from core.language_preflight import preflight_file_source_languages
from core.translation_core.rules_qa import self_heal_deterministic_qa
from core.user_rules.model import KIND_PROTECT, MODE_CONTAINS, Match, Pack, Rule
from core.user_rules.session import RuleEngine, RuleSession, activate, deactivate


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
    assert "⟦R1⟧" in prompt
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
    assert "⟦R1⟧" in seen[0][1]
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
    assert "⟦R1⟧" in payload["samples"][0]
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
    token = activate(rules)
    seen: list[tuple[list[str], str]] = []

    def translate_fn(texts, prompt):
        seen.append((list(texts), prompt))
        return {texts[0]: "⟦R1⟧ équipement 2 mm"}

    try:
        result = self_heal_deterministic_qa(
            {"ACME Corp equipment 2 mm": "ACME Corp équipement 3 mm"},
            target_lang="fr",
            source_lang="en",
            translate_fn=translate_fn,
            system_prompt="SYSTEM",
            max_attempts=1,
        )
    finally:
        deactivate(token)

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
