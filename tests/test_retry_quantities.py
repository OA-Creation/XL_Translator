"""Wrong-language retries must preserve quantities before writeback and reuse."""

import pytest

from core.internal_switches import env_name
from core.target_language_check import retry_quantities_match
from tests import test_flow_target_language as flow
from tests.test_flow_target_language import memory  # noqa: F401 - pytest fixture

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


@pytest.mark.parametrize(
    "source,retry",
    [
        ("2 x 3", "2 et 3"),
        ("2 × 3 et 4", "2 et 3 × 4"),
        ("1/2 et 3/4", "1/4 et 3/2"),
        ("2 × 3 ÷ 4", "2 ÷ 3 × 4"),
        ("．500", "500"),
    ],
)
def test_changed_relationship(source, retry):
    assert not retry_quantities_match(source, retry)


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("original,retry,valid", CASES)
@pytest.mark.parametrize("protected", [False, True])
def test_file_retry(tmp_path, monkeypatch, original, retry, valid, protected):
    name = "ACME Corp " if protected else ""
    mask = "⟦R1⟧ " if protected else ""
    text = f"Wandstärke {original} mm"
    # Use the fraction slash in the draft so the ASCII path filter does not skip the retry.
    first = f"The thickness of the wall is {original} mm".replace("/", "⁄")
    second = f"Épaisseur de la paroi {retry} mm"
    token = flow.reflow.activate(flow.reflow._rules() if protected else None)
    try:
        sent, prompts, written, review, saved, finals = flow._review_run(
            tmp_path, monkeypatch, name + text, mask + first, mask + second
        )
    finally:
        flow.reflow.deactivate(token)
    assert sent == [mask + text] * 2
    assert len(prompts) == 2 and "wrong language" in prompts[1]
    assert all("ACME Corp" not in prompt for prompt in prompts)
    assert review is not valid
    if valid:
        assert written == name + second.replace("５", "5") and finals == [written]
        if not protected:
            assert saved == written
    else:
        assert written == name + first and saved is None and not finals


@pytest.mark.parametrize("module", [flow.excel, flow.word], ids=["excel", "word"])
@pytest.mark.parametrize("original,retry,valid", CASES)
def test_office_retry(module, original, retry, valid, monkeypatch):
    monkeypatch.setenv(env_name("task_target_language_check"), "1")
    source = f"给排水设计说明中规定的壁厚为 {original} mm"
    # Use the fraction slash in the draft so the ASCII path filter does not skip the retry.
    first = f"The thickness of the wall is {original} mm".replace("/", "⁄")
    second = f"Épaisseur de la paroi {retry} mm"
    answers = iter([first, second])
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
            if text == source
            else "Water supply and drainage design notes"
        )

    monkeypatch.setattr(module, "_answer", answer)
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
        if kind.startswith("batch") and source in texts
    ]
    assert len(prompts) == 2 and "wrong language" in prompts[1]
    assert any(source in str(issue) for issue in result["issues"]) is not valid
    assert [row[1] for row in result["memory"] if row[0] == source] == (
        [second] if valid else []
    )
    xml = b"".join(
        data for files in result["outputs"].values() for data in files.values()
    )
    assert (second if valid else first).encode() in xml
    assert (first if valid else second).encode() not in xml
