"""Wrong-language retries must preserve quantities before writeback and reuse."""

import pytest

from core.internal_switches import env_name
from core.target_language_check import retry_quantities_match
from tests import test_flow_target_language as flow
from tests.test_flow_target_language import memory  # noqa: F401 - pytest fixture

# Preserve the original mm fixtures while replaying expressions without a trailing unit.
EXPRESSIONS = [
    ("(2+3)×4", "2+3×4", False),
    ("2×(3+4)", "(2×3)+4", False),
    ("1/(2+3)", "1/2+3", False),
    ("2mm x 3mm", "2 mm et 3 mm", False),
    ("2⋅3", "2 et 3", False),
    ("2 - 3", "2 et -3", False),
    ("2 + 3", "2 et +3", False),
    ("2:3", "3:2", False),
    ("2 < 3", "2 > 3", False),
    ("5%–10%", "10%–5%", False),
    ("1.234,567", "1234567", False),
    ("1.234.567", "1234,567", False),
    ("1,234,567", "1234,567", False),
    ("∓5", "5", False),
    ("2mm and 3kg", "3 mm et 2 kg", False),
    ("2*3", "2×3", True),
    ("2 x 3", "2 × 3", True),
    ("1/2", "1⁄2", True),
    ("1/2", "1∕2", True),
    ("−5 and 3", "3 et −5", False),
    ("2×3, 4×5", "4×5 et 2×3", False),
]
UNSAFE = [
    ("2 W × 3", "2 W / 3"),
    ("2 A × 3 V", "2 A / 3 V"),
    ("2 A × 3 V", "2 A et 3 V"),
    ("2 W ÷ 3", "2 W × 3"),
    ("2ft × 3ft", "2 ft et 3 ft"),
    ("2 L × 3 L", "2 L et 3 L"),
    ("2 g × 3 g", "2 g et 3 g"),
    ("2 kW × 3", "2 kW / 3"),
    ("2 MW × 3", "2 MW / 3"),
    ("2mmx3mm", "2 et 3 mm"),
    ("≤5 mm", "≥5 mm"),
    ("<5 mm", ">5 mm"),
    ("≥ 5 mm", "5 mm"),
    ("≤5%", "≥5%"),
    ("2(3+4)", "2 et (3+4)"),
    ("(2+3)(4+5)", "(2+3) et (4+5)"),
    ("2 ∙ 3", "2 et 3"),
    ("2✕3", "2 et 3"),
    ("5 MW", "5 mW"),
    ("5 MPa", "5 mPa"),
    ("50 MHz", "50 mHz"),
    ("2 mg", "2 Mg"),
    ("2 L", "2 mL"),
    ("50 kWh", "50 MWh"),
    ("5 m/s", "5 m/h"),
    ("10⁻³ W", "10−3 W"),
    ("2×10⁻³ W", "2×10−3 W"),
    ("1,000 W", "1 W"),
    ("1,500 W", "1.5 W"),
    ("1.500", "1,5"),
    ("2 x 3", "2 / 3"),
    ("2 and 3", "3 et 2"),
]
FORMATTING = [
    ("1 ,5", "1 ，5", False),
    ("5 ,6 mm", "5 ，6 mm", False),
    ("5 .6 mm", "5 ．6 mm", False),
    ("1,5", "1,5。", False),
    (".5 mm", "，5 mm", False),
    (",5 mm", "，5 mm", False),
]
CASES = [
    ("2 × 3", "2 et 3", False),
    ("2 × 3", "2 ÷ 3", False),
    ("1/2", "2/1", False),
    ("1/2", "1 et 2", False),
    ("2 × 3", "2 × 3", True),
    ("1/2", "1/2", True),
    ("．5", "5", False),
    ("，5", "5", False),
    ("5", "．5", False),
    ("5", "，5", False),
    ("5", "５", True),
    (".5", "0,5", False),
    ("0.5", ",5", False),
]
CASES = (
    [(a + " mm", b + " mm", valid) for a, b, valid in CASES]
    + EXPRESSIONS
    + [(a, b, False) for a, b in UNSAFE]
)


@pytest.mark.parametrize(
    "source,retry",
    [
        ("2 x 3", "2 et 3"),
        ("2 × 3 et 4", "2 et 3 × 4"),
        ("1/2 et 3/4", "1/4 et 3/2"),
        ("2 × 3 ÷ 4", "2 ÷ 3 × 4"),
        ("．500", "500"),
        ("5e-3", "5"),
        ("١٫٥٠٠", "١٬٥٠٠"),
        ("2×(-3)", "2 et (-3)"),
        ("1,234,56", "123456"),
    ],
)
def test_changed_relationship(source, retry):
    assert not retry_quantities_match(source, retry)


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("original,retry,valid", CASES + FORMATTING)
@pytest.mark.parametrize("protected", [False, True])
def test_file_retry(tmp_path, monkeypatch, original, retry, valid, protected):
    name = "ACME Corp " if protected else ""
    mask = "⟦R1⟧ " if protected else ""
    power = (original, retry) in UNSAFE and original != "1.500"
    text = f"Rated power {original}" if power else f"Wandstärke {original}"
    # Use the fraction slash in the draft so the ASCII path filter does not skip the retry.
    first = f"The thickness of the wall is {original}".replace("/", "⁄")
    second = f"Épaisseur de la paroi {retry}"
    if power:
        first = f"The rated power of the motor is {original}".replace("/", "⁄")
        second = f"La puissance du moteur est de {retry}"
    token = flow.reflow.activate(flow.reflow._rules() if protected else None)
    try:
        sent, prompts, written, review, saved, finals = flow._review_run(
            tmp_path,
            monkeypatch,
            name + text,
            mask + first,
            mask + (second.removesuffix(retry) + "⟦Q1⟧" if valid else second),
            src="en" if power else "de",
        )
    finally:
        flow.reflow.deactivate(token)
    assert sent == [mask + text, mask + text.removesuffix(original) + "⟦Q1⟧"]
    assert len(prompts) == 2 and "wrong language" in prompts[1]
    assert all("ACME Corp" not in prompt for prompt in prompts)
    assert review is not valid
    if valid:
        assert written == name + second.removesuffix(retry) + original and finals == [written]
        if not protected:
            assert saved == written
    else:
        assert written == name + first and saved is None and not finals


@pytest.mark.parametrize("module", [flow.excel, flow.word], ids=["excel", "word"])
@pytest.mark.parametrize("original,retry,valid", CASES)
def test_office_retry(module, original, retry, valid, monkeypatch, tmp_path):
    monkeypatch.setenv(env_name("task_target_language_check"), "1")
    source = f"给排水设计说明中规定的壁厚为 {original}"
    # Use the fraction slash in the draft so the ASCII path filter does not skip the retry.
    first = f"The thickness of the wall is {original}".replace("/", "⁄")
    second = f"Épaisseur de la paroi {retry}"
    reply = "Épaisseur de la paroi ⟦Q1⟧" if valid else second
    if valid:
        second = f"Épaisseur de la paroi {original}"
    answers = iter([first, reply])
    masked = source.removesuffix(original) + "⟦Q1⟧"
    if module is flow.excel:
        case = module.ExcelCoreFlowTests()
        monkeypatch.setattr(module, "SHEET_A", [[source]])
        options = {"rich": True}
    else:
        case = module.WordFlowHarness()
        monkeypatch.setattr(module, "DOC_A", [(source, None)])
        options = {}

    def answer(text):
        return (
            next(answers)
            if text in (source, masked)
            else "Water supply and drainage design notes"
        )

    monkeypatch.setattr(module, "_answer", answer)
    ledger = tmp_path / "office.jsonl"
    writer = flow.resume_ledger.LedgerWriter(ledger)
    monkeypatch.setattr(
        flow.resume_ledger, "open_for_task", lambda *a, **kw: (writer, None)
    )
    with flow._isolated(case):
        result = case._run(
            run="quantity",
            bilingual=False,
            smart=False,
            auto=False,
            target="fr",
            **options,
        )
    prompts = [
        prompt
        for kind, (texts, prompt) in result["calls"]
        if kind.startswith("batch") and (source in texts or masked in texts)
    ]
    assert len(prompts) == 2 and "wrong language" in prompts[1]
    assert any(masked in texts for kind, (texts, _) in result["calls"] if kind.startswith("batch"))
    assert any(source in str(issue) for issue in result["issues"]) is not valid
    assert [row[1] for row in result["memory"] if row[0] == source] == (
        [second] if valid else []
    )
    finals = flow.resume_ledger.load([ledger]).finals
    assert [rows[source][0] for rows in finals.values() if source in rows] == (
        [second] if valid else []
    )
    xml = b"".join(
        data for files in result["outputs"].values() for data in files.values()
    )
    xml = xml.replace(b"&lt;", b"<").replace(b"&gt;", b">")
    assert (second if valid else first).encode() in xml
    assert (first if valid else second).encode() not in xml


@pytest.mark.parametrize(
    "source,retry",
    [
        ("1.234,567", "1 234,567"),
        ("1.234.567", "1234567"),
        ("1,234,567", "1 234 567"),
        ("١٫٥٠٠", "1.5"),
        ("١٬٥٠٠", "1500"),
        ("1.2e3", "1200"),
        ("2mm x 3mm", "2 mm × 3 mm"),
    ],
)
def test_equivalent_retry_quantities(source, retry):
    assert retry_quantities_match(source, retry)


@pytest.mark.parametrize(
    "source,retry",
    UNSAFE
    + [
        ("2 × 3 and 4 × 5", "4 × 5 et 2 × 3"),
        ("2 mm", "2 millimètres"),
        ("2–3 %", "2 à 3 %"),
        ("5%", "%5"),
        ("2 W/m² × 3", "2 W/m² / 3"),
        ("2 foo × 3", "2 foo / 3"),
        ("1,000 W", "1000 W"),
        ("1,500 W", "1 500 W"),
        ("1,500 W", "1500 W"),
        ("12,34,567", "1234567"),
        ("０．５００", "500"),
        ("٥٪", "5"),
        ("12‰", "12%"),
        ("1.2e-3", "1.2e3"),
        ("١٬٥٠٠", "١٫٥٠٠"),
        ("−5 and 3 mm", "3 et −5 mm"),
        ("2 × 3 and 4 × 5 mm", "4 × 5 et 2 × 3 mm"),
        ("2 foo", "2 foo"),
        ("1,500", "1,500"),
        ("2²", "22"),
        ("5 m²", "5 m2"),
        ("2 × 3", "2 × 3 <"),
        ("2×3", "2?3"),
    ],
)
def test_uncertain_or_changed_tokens(source, retry):
    assert not retry_quantities_match(source, retry)


@pytest.mark.parametrize(
    "source,retry",
    [
        ("1.234,50", "1 234,50"),
        ("1'234", "1234"),
        ("1 234", "1234"),
        ("١٢٣", "123"),
        ("٥٪", "5%"),
        ("＋５", "+5"),
        ("0,500", "0.5"),
        ("2mm", "2 mm"),
        ("2mm", "2mm"),
        ("1,234.50", "1 234,50"),
        ("1’234.50", "1234,50"),
        ("١٫٥", "1.5"),
        ("2 W × 3", "2 W * 3"),
        ("≤5 MW", "<=5 MW"),
        ("2 m/s", "2m/s"),
    ],
)
def test_unambiguous_tokens(source, retry):
    assert retry_quantities_match(source, retry)
