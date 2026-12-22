"""带数字的错语句不重译：模型若给出坏的数字占位符，也不会进译文、记忆库和续译定稿。"""

import pytest

from tests import test_flow_target_language as flow
from tests import test_retry_quantities as quantities
from tests.test_flow_target_language import memory  # noqa: F401 - pytest fixture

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
    assert sent == ["⟦R1⟧ Dimension 5"] and "ACME Corp" not in prompts[0]
    assert written == "ACME Corp The length of the wall is 5"
    assert review and saved is None and not finals


@pytest.mark.parametrize("module", [flow.excel, flow.word], ids=["excel", "word"])
@pytest.mark.parametrize("candidate", BAD)
def test_office_bad_marker(module, candidate, monkeypatch, tmp_path):
    quantities.test_office_retry(module, "5", candidate, False, monkeypatch, tmp_path)


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("amount", ["¾^2", "US $50", "kVA 5"])
def test_file_never_reuses_a_quantity_draft(tmp_path, monkeypatch, amount):
    source = f"Dimension {amount}"
    sent, _, written, review, saved, finals = flow._review_run(
        tmp_path,
        monkeypatch,
        source,
        f"The length of the wall is {amount}",
        "La longueur du mur est de ⟦Q1⟧",
        src="en",
    )
    assert sent == [source]
    assert review and written == f"The length of the wall is {amount}"
    assert saved is None and not finals
