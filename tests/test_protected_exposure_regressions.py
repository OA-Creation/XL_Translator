"""Regression probes for protected text in auxiliary model requests."""

from __future__ import annotations

import json
import re
import threading
from types import SimpleNamespace
from unittest.mock import patch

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
from core.user_rules.session import PROTECT_HINT, RuleEngine, RuleSession, activate, deactivate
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
