"""Intact markers must not allow new qualifiers or a subsequent unmasked chat."""

import pytest

from core.internal_switches import env_name
from tests import test_flow_target_language as flow
from tests.test_flow_target_language import memory  # noqa: F401 - pytest fixture
from tests.test_retry_quantity_masks import _send

COST = "The total cost of the order is "
FR_COST = "Le montant de la commande est de "
TEMP = "The temperature of the water is "
FR_TEMP = "La température de l’eau est de "
POWER = "The rated power of the motor is "
FR_POWER = "La puissance du moteur est de "
Q = "⟦Q1⟧"

OFFICE = [
    ("规定的水温为负5", "规定的水温为", TEMP + "minus 5", FR_TEMP + Q),
    (
        "本次订单的费用总额为 50 €",
        "本次订单的费用总额为 ",
        COST + "50 €",
        FR_COST + "moins " + Q,
    ),
    (
        "本次订单的费用总额为美元50",
        "本次订单的费用总额为",
        COST + "USD 50",
        FR_COST + Q,
    ),
    (
        "本次订单的费用总额为美元50",
        "本次订单的费用总额为",
        COST + "USD 50",
        FR_COST + "euros " + Q,
    ),
]
CASES = (
    [
        ("Total cost " + amount, "Total cost ", COST + amount, FR_COST + change + Q)
        for amount, change in [
            ("US $\n50", "HK $\n"),
            ("CN ¥\n50", "JP ¥\n"),
            ("USD,\n50", "EUR,\n"),
            ("USD\n50", "EUR\n"),
            ("−\n50", "+\n"),
            ("50 €", "moins "),
        ]
    ]
    + [
        ("Rated power kVA\n5", "Rated power ", POWER + "kVA\n5", FR_POWER + "VA\n" + Q),
        (
            "Power in watts 5",
            "Power ",
            POWER + "5 watts",
            "La puissance en kilowatts est de " + Q,
        ),
        (
            "Voltage in volts 5",
            "Voltage ",
            "The rated voltage of the motor is 5 volts",
            "La tension en kilovolts est de " + Q,
        ),
        (
            "Total in dollars 50",
            "Total ",
            COST + "50 dollars",
            "Le montant total en euros est de " + Q,
        ),
    ]
    + [
        (
            "Water temperature 5°C",
            "Water temperature ",
            TEMP + "5°C",
            FR_TEMP + word + Q,
        )
        for word in ("moins ", "moins", "modèle")
    ]
)


@pytest.mark.usefixtures("memory")
# Match the review routes. A Latin company on a Chinese source instead
# invokes mixed-language translation before the wrong-language retry.
@pytest.mark.parametrize(
    "protected,source,label,draft,reply",
    [(flag, *row) for row in CASES for flag in (False, True)]
    + [(False, *row) for row in OFFICE],
)
def test_file_changed_qualifier(
    tmp_path, monkeypatch, protected, source, label, draft, reply
):
    name = "ACME Corp " if protected else ""
    mask = "⟦R1⟧ " if protected else ""
    token = flow.reflow.activate(flow.reflow._rules() if protected else None)
    try:
        sent, prompts, written, review, saved, finals = flow._review_run(
            tmp_path,
            monkeypatch,
            name + source,
            mask + draft,
            mask + reply,
            src="en" if source[0].isascii() else "zh",
        )
    finally:
        flow.reflow.deactivate(token)
    assert sent == [mask + source, mask + label + Q]
    assert len(prompts) == 2 and "wrong language" in prompts[1]
    assert all("ACME Corp" not in prompt for prompt in prompts)
    assert written == name + draft
    assert review and saved is None and not finals


@pytest.mark.parametrize("module", [flow.excel, flow.word], ids=["excel", "word"])
@pytest.mark.parametrize("source,label,draft,reply", OFFICE)
def test_office_changed_qualifier(
    tmp_path, monkeypatch, module, source, label, draft, reply
):
    monkeypatch.setenv(env_name("task_target_language_check"), "1")
    if module is flow.excel:
        case = module.ExcelCoreFlowTests()
        monkeypatch.setattr(module, "SHEET_A", [[source]])
        options = {"rich": True}
    else:
        case = module.WordFlowHarness()
        monkeypatch.setattr(module, "DOC_A", [(source, None)])
        options = {}
    answers = {source: draft, label + Q: reply}
    monkeypatch.setattr(
        module,
        "_answer",
        lambda text: answers.get(text, "Water supply and drainage design notes"),
    )
    ledger = tmp_path / "office.jsonl"
    writer = flow.resume_ledger.LedgerWriter(ledger)
    monkeypatch.setattr(
        flow.resume_ledger, "open_for_task", lambda *a, **kw: (writer, None)
    )
    with flow._isolated(case):
        result = case._run(
            run="qualifier",
            bilingual=False,
            smart=False,
            auto=False,
            target="fr",
            **options,
        )
    sent = [
        (text, prompt)
        for kind, (texts, prompt) in result["calls"]
        if kind.startswith("batch")
        for text in texts
        if text in answers
    ]
    assert [text for text, _ in sent] == [source, label + Q]
    assert "wrong language" in sent[1][1]
    assert any(source in str(issue) for issue in result["issues"])
    assert not any(row[0] == source for row in result["memory"])
    assert not any(
        source in rows for rows in flow.resume_ledger.load([ledger]).finals.values()
    )
    xml = b"".join(
        data for files in result["outputs"].values() for data in files.values()
    )
    assert draft.encode() in xml and Q.encode() not in xml


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("candidate", ["5", "⟦Q2⟧", Q + " kg", Q])
def test_styled_retry_never_calls_chat(tmp_path, monkeypatch, candidate):
    chats = []
    monkeypatch.setattr(
        flow.reflow.Engine,
        "chat",
        lambda self, system, user: chats.append((system, user)) or "",
    )
    token = flow.reflow.activate(flow.reflow._rules())
    source = "ACME Corp Dimension <style id='1'>5</style>"
    try:
        sent, prompts, written, review, saved, finals = flow._review_run(
            tmp_path,
            monkeypatch,
            source,
            "⟦R1⟧ The length of the wall is 5",
            f"⟦R1⟧ La longueur du mur est de <g1>{candidate}</g1>",
            src="en",
        )
    finally:
        flow.reflow.deactivate(token)
    assert sent == ["⟦R1⟧ Dimension 5", "⟦R1⟧ Dimension <g1>⟦Q1⟧</g1>"]
    assert len(prompts) == 2 and all("ACME Corp" not in p for p in prompts)
    assert chats == []
    rows = flow.resume_ledger.load([tmp_path / "review.jsonl"]).finals
    if candidate == Q:
        assert written == "ACME Corp La longueur du mur est de <style id='1'>5</style>"
        assert any("ACME Corp Dimension 5" in entries for entries in rows.values())
    else:
        assert written == "ACME Corp The length of the wall is 5"
        assert saved is None and not finals and not any(rows.values())
        assert review


@pytest.mark.parametrize(
    "amount", ["US $\r\n 50", "kVA\t\n5", "5\nMW", "−\n5", "50\nUSD", "moins\n5"]
)
def test_complete_multiline_span(amount):
    source = "Dimension " + amount
    sent = "Dimension " + Q
    assert _send(source, sent, sent) == source
    assert _send(source, sent, "Dimension HK $\n" + Q) is None


@pytest.mark.parametrize(
    "word",
    [
        "moins",
        "plus",
        "au moins",
        "au plus",
        "kilowatts",
        "kilovolts",
        "dollars",
        "euros",
    ],
)
def test_cannot_insert_qualifiers_before_intact_marker(word):
    assert (
        _send("Dimension 5", "Dimension " + Q, f"La longueur est de {word}\n{Q}")
        is None
    )
