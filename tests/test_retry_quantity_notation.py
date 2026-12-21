"""Follow-up to #825. All earlier rows remain in the two existing retry suites."""

import pytest

from core.target_language_check import retry_quantities_match
from tests import test_flow_target_language as flow
from tests import test_retry_quantities as quantities
from tests.test_flow_target_language import memory  # noqa: F401 - pytest fixture


PRECEDENCE = [
    ("¾^2", "3/4^2"),
    ("4^¾", "4^3/4"),
    ("2/½", "2/1/2"),
    ("¾!", "3/4!"),
]
FACTORIALS = [
    ("5!", "5"),
    ("2 × 4!", "2 × 4"),
    ("2 × 5", "2 × 5!"),
    ("3! × 2", "3 × 2"),
]
FRACTIONS = [
    ("1 127/128 in", "1127/128 in"),
    ("1127/128 in", "1 127/128 in"),
    ("1 125/128", "1125/128"),
    ("1125/128", "1 125/128"),
    ("2 101/128", "2101/128"),
    ("2 1/2", "21/2"),
    ("1½", "12"),
    ("1 ½", "1"),
    ("1½", "1¼"),
    ("½", "2"),
]
UNITS = [
    ("kVA 5", "VA 5"),
    ("kVA 5", "5"),
    ("psi 5–10", "bar 5–10"),
    ("kcal 5", "cal 5"),
    ("mmHg 5", "cmHg 5"),
    ("rpm 50", "rps 50"),
]
QUALIFIED_CURRENCIES = [
    ("US $50", "HK $50"),
    ("HK $-50", "US $-50"),
    ("CN ¥50", "JP ¥50"),
    ("US $50–75", "HK $50–75"),
    ("US $ 50 × 10%", "HK $ 50 × 10%"),
    ("USD, 50", "EUR, 50"),
    ("USD. 50", "EUR. 50"),
    ("USD net 50", "EUR net 50"),
]
PREFIXES = [
    ("USD 50", "EUR 50"),
    ("USD 500", "500"),
    ("USD50", "EUR50"),
    ("JPY 600", "CNY 600"),
    ("MW 5", "mW 5"),
    ("mm 5", "cm 5"),
    ("max. 5 mm", "min. 5 mm"),
    ("$50", "€50"),
    ("50 USD", "50 EUR"),
    ("50€", "50$"),
    ("50", "USD 50"),
    ("50", "50 GBP"),
    ("50 CAD", "50"),
    ("£50", "50"),
]


@pytest.mark.parametrize(
    "original,retry",
    FACTORIALS
    + FRACTIONS
    + PREFIXES
    + [
        ("5!!", "5!"),
        ("5!", "5 !"),
        ("1 127⁄128", "1127⁄128"),
        ("1 127 / 128", "1127 / 128"),
        ("1 127∕128", "1127/128"),
        ("Total USD50", "Total 50"),
        ("USD 50", "50 USD"),
        ("成本USD50", "成本EUR50"),
        ("USD -50", "EUR -50"),
        ("USD $50", "CAD $50"),
        ("USD ≤50", "EUR ≤50"),
        ("max. USD 50", "min. USD 50"),
        ("Total ₹50", "Total ₽50"),
        ("50 JPY", "50 CNY"),
    ],
)
def test_reject_changed_notation(original, retry):
    assert not retry_quantities_match(original, retry)


@pytest.mark.parametrize(
    "original,retry",
    [
        ("5!", "5！"),
        ("3! × 2", "3! * 2"),
        ("1 500", "1500"),
        ("1 234 567", "1234567"),
        ("1 1/2", "1½"),
        ("1 ½", "1 1⁄2"),
        ("½", "½"),
        ("USD50", "USD 50"),
        ("50 EUR", "50EUR"),
        ("€ 50", "€50"),
        ("50¥", "50 ¥"),
        ("MW 5", "MW 5"),
        ("mm 5", "mm 5"),
    ],
)
def test_preserve_notation(original, retry):
    assert retry_quantities_match(original, retry)


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize(
    "original,retry",
    FACTORIALS + FRACTIONS + PREFIXES + UNITS + QUALIFIED_CURRENCIES + PRECEDENCE,
)
def test_file_notation(tmp_path, monkeypatch, protected, original, retry):
    if (original, retry) in UNITS:
        label, draft, candidate = (
            "Rated power",
            "The rated power of the motor is",
            "La puissance du moteur est de",
        )
    elif (original, retry) in FACTORIALS:
        label, draft, candidate = (
            "Permutations",
            "The number of possible permutations is",
            "Le nombre de permutations est de",
        )
    elif (original, retry) in FRACTIONS + PRECEDENCE:
        label, draft, candidate = (
            "Dimension",
            "The length of the wall is",
            "La longueur du mur est de",
        )
    else:
        label, draft, candidate = (
            "Total cost",
            "The total cost of the order is",
            "Le montant de la commande est de",
        )
    name = "ACME Corp " if protected else ""
    mask = "⟦R1⟧ " if protected else ""
    text = f"{label} {original}"
    first = f"{draft} {original}".replace("/", "⁄")
    token = flow.reflow.activate(flow.reflow._rules() if protected else None)
    try:
        sent, prompts, written, review, saved, finals = flow._review_run(
            tmp_path,
            monkeypatch,
            name + text,
            mask + first,
            f"{mask}{candidate} {retry}",
            src="en",
        )
    finally:
        flow.reflow.deactivate(token)
    assert sent == [mask + text, mask + label + " ⟦Q1⟧"]
    assert len(prompts) == 2 and "wrong language" in prompts[1]
    assert all("ACME Corp" not in prompt for prompt in prompts)
    assert review and saved is None and not finals
    assert written == name + first


@pytest.mark.parametrize("module", [flow.excel, flow.word], ids=["excel", "word"])
@pytest.mark.parametrize("original,retry", FACTORIALS + FRACTIONS + UNITS + PRECEDENCE)
def test_office_notation(module, original, retry, monkeypatch, tmp_path):
    quantities.test_office_retry(module, original, retry, False, monkeypatch, tmp_path)
