"""The retry may translate prose but has to copy the quantity markers verbatim."""

from unittest.mock import Mock

import pytest

from core.target_language_check import QuantityRetryEngine
from tests import test_flow_target_language as flow
from tests import test_retry_quantities as quantities
from tests.test_flow_target_language import memory  # noqa: F401 - pytest fixture


def _send(source, sent, response):
    engine = Mock()
    engine.translate_batch.return_value = {sent: response}
    sender = QuantityRetryEngine(engine)
    result = sender.translate_batch([source], "fr", "Translate", source_lang="en")
    engine.translate_batch.assert_called_once()
    assert engine.translate_batch.call_args.args[0] == [sent]
    return result.get(source)


@pytest.mark.parametrize(
    "amount",
    [
        "¾^2",
        "4^¾",
        "2/½",
        "¾!",
        "1 127/128 in",
        "2 W × 3",
        "≤−1.2e-3 MW",
        "HK $-50",
        "US $ 50 × 10%",
        "USD net 50",
        "kVA 5",
        "mmHg 5",
        "psi 5–10",
        "−.5%",
        "，5 mm",
        "2×10⁻³ W",
        "1,234,567",
        "CHF ５００",
        "USD before tax 50",
        "Ω 5",
    ],
)
def test_restore_literal_span(amount):
    source = f"⟦R1⟧ <g1>Dimension {amount}</g1> ⟦1⟧"
    sent = "⟦R1⟧ <g1>Dimension ⟦Q1⟧</g1> ⟦1⟧"
    assert _send(source, sent, sent.replace("Dimension", "Longueur")) == source.replace(
        "Dimension", "Longueur"
    )


@pytest.mark.parametrize(
    "response",
    [
        "⟦Q2⟧; ⟦Q1⟧",
        "⟦Q1⟧; ⟦Q1⟧",
        "⟦Q1⟧; ⟦Q02⟧",
        "⟦Q1⟧; ⟦Q 2⟧",
        "⟦Q1⟧; ⟦Q2⟧ ⟦Q3⟧",
    ],
)
def test_distinct_markers_for_identical_spans(response):
    source = "Dimension 5; 5"
    sent = "Dimension ⟦Q1⟧; ⟦Q2⟧"
    assert _send(source, sent, sent) == source
    assert _send(source, sent, response) is None


def test_existing_quantity_marker_fails_closed():
    engine = Mock()
    sender = QuantityRetryEngine(engine)
    assert not sender.translate_batch(["Dimension ⟦Q1⟧ 5"], "fr", "")
    engine.translate_batch.assert_not_called()


BAD = [
    "",
    "5",
    "⟦Q2⟧",
    "⟦Q1⟧ ⟦Q1⟧",
    "⟦Q1⟧ ⟦Q2⟧",
    "⟦ Q1 ⟧",
    "⟦Q1⟧!",
    "HK $⟦Q1⟧",
    "VA ⟦Q1⟧",
    "⟦Q1⟧ kg",
    "−⟦Q1⟧",
    "⟦Q1⟧ × 10",
]


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("candidate", BAD)
def test_file_bad_marker(tmp_path, monkeypatch, candidate):
    token = flow.reflow.activate(flow.reflow._rules())
    try:
        sent, prompts, written, review, saved, finals = flow._review_run(
            tmp_path,
            monkeypatch,
            "ACME Corp Dimension 5",
            "⟦R1⟧ The length of the wall is 5",
            f"⟦R1⟧ La longueur du mur est de {candidate}",
            src="en",
        )
    finally:
        flow.reflow.deactivate(token)
    assert sent == ["⟦R1⟧ Dimension 5", "⟦R1⟧ Dimension ⟦Q1⟧"]
    assert len(prompts) == 2 and "wrong language" in prompts[1]
    assert "ACME Corp" not in prompts[1]
    assert written == "ACME Corp The length of the wall is 5"
    assert review and saved is None and not finals


@pytest.mark.parametrize("module", [flow.excel, flow.word], ids=["excel", "word"])
@pytest.mark.parametrize("candidate", BAD)
def test_office_bad_marker(module, candidate, monkeypatch, tmp_path):
    quantities.test_office_retry(module, "5", candidate, False, monkeypatch, tmp_path)


def test_inline_split_keeps_prefix_and_operator_protected():
    source = "Dimension <g1>kVA</g1> 5 <g2>×</g2> 3"
    sent = "Dimension <g1>⟦Q1⟧</g1> ⟦Q2⟧ <g2>⟦Q3⟧</g2> ⟦Q4⟧"
    assert _send(source, sent, sent) == source
    assert _send(source, sent, sent.replace("⟦Q3⟧", "÷")) is None


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("amount", ["¾^2", "US $50", "kVA 5"])
def test_file_reuses_only_restored_quantity(tmp_path, monkeypatch, amount):
    source = f"Dimension {amount}"
    sent, _, written, review, saved, finals = flow._review_run(
        tmp_path,
        monkeypatch,
        source,
        f"The length of the wall is {amount}",
        "La longueur du mur est de ⟦Q1⟧",
        src="en",
    )
    assert sent == [source, "Dimension ⟦Q1⟧"]
    assert not review
    assert written == saved == f"La longueur du mur est de {amount}"
    assert finals == [written]
