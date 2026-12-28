"""审核模型拿到「原文 => 译文」清单，名称、数字、日期对不上的页不算通过。样例均为虚构，全部用假模型。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner
from core.formats.pdf.pdf_page_corrections import review_note
from core.formats.pdf.pdf_review import OpenAICompatiblePdfReviewClient
from core.formats.pdf.pdf_review_list import list_note
from tests.test_pdf_review_levels import _generate, _Images, _reply, _shade

PAIRS = [("Raison sociale", "公司名称"), ("NORVALIS BATIR", "NORVALIS BATIR"),
         ("Délivré le 14 mars 2019", "签发日期：2019年3月14日")]


class _ListReader:
    """只会照清单核对的假审核模型：``drawn`` 是每版译图上印的字。"""

    def __init__(self, *drawn: str) -> None:
        self.drawn, self.notes = list(drawn), []

    def review_page(self, **kwargs):
        from core.formats.pdf.pdf_review import parse_pdf_review_result

        self.notes.append(kwargs.get("user_note", ""))
        printed = self.drawn.pop(0)
        expected = [line.split(" => ")[1] for line in self.notes[-1].splitlines() if " => " in line and "'source" not in line]
        wrong = [("meaning", text) for text in expected if text not in printed]
        return parse_pdf_review_result(_reply(*wrong), level=kwargs["level"])


def _review(tmp_path: Path, reader: _ListReader, pairs=PAIRS, **kwargs):
    with patch.object(PdfImageTranslationRunner, "_page_text_pairs", return_value=list(pairs)):
        return _generate(tmp_path, _Images(100, 200), reader, **kwargs)[1]


def _printed(pairs) -> str:
    return "\n".join(target for _source, target in pairs)


def test_an_invented_company_name_fails_the_page_and_is_redrawn(tmp_path: Path) -> None:
    right = _printed(PAIRS)
    reader = _ListReader(right.replace("NORVALIS BATIR", "建筑公司"), right)
    page = _review(tmp_path, reader)
    assert page.review_attempts == 2 and page.review_status == "passed" and _shade(page) == 200


def test_a_date_that_stays_wrong_never_counts_as_passed(tmp_path: Path) -> None:
    wrong = _printed(PAIRS).replace("3月14日", "8月11日")
    page = _review(tmp_path, _ListReader(wrong, wrong))
    assert page.status == "success" and page.review_status == "failed"
    assert "2019年3月14日" in str(page.review_issues)


def test_a_page_without_a_list_is_reviewed_as_before(tmp_path: Path) -> None:
    reader = _ListReader("")
    page = _review(tmp_path, reader, pairs=[])
    assert reader.notes == [""] and page.review_status == "passed"
    assert list_note([], "standard") == ""


@pytest.mark.parametrize(("level", "name", "number"), [("standard", 'with effect "label"', 'with effect "meaning"'),
                                                       ("strict", "as a blocking issue", "as a blocking issue")])
def test_small_print_nobody_can_read_is_reported(level: str, name: str, number: str) -> None:
    # 看不清的数字和以前一样算没过、要重画；只有看不清的名称才只标「待复核」
    note = list_note(PAIRS, level)
    assert "Say that it cannot be read" in note
    assert f"report a name {name}, and a number, code, date or amount {number}." in note
    assert note.endswith("\nDélivré le 14 mars 2019 => 签发日期：2019年3月14日")


def test_a_correction_the_list_could_not_take_still_wins() -> None:
    # 同一行里 12 出现两次，清单改不准，还留着旧字
    note = review_note([{"value": "15"}])
    text = list_note([("Lot 12, 12 pièces", "第 12 批，12 件")], "standard", corrections=note)
    assert text.startswith(note + "\nThose texts of the user come first")
    assert text.index("override the list below") < text.index("The lines below") < text.index("Lot 12")
    assert list_note([], "standard", corrections=note) == note


def test_the_list_reaches_the_model_in_the_same_request() -> None:
    client = OpenAICompatiblePdfReviewClient()
    with patch.object(client, "read_images", return_value=_reply()) as send:
        client.review_page(source_image_path=Path("a"), translated_image_path=Path("b"), target_language="中文",
                           model_config=SimpleNamespace(model="m", base_url="https://example.test/v1"),  # type: ignore[arg-type]
                           level="standard", user_note=list_note(PAIRS, "standard"))
    assert send.call_count == 1 and "NORVALIS BATIR => NORVALIS BATIR" in send.call_args.kwargs["user_text"]
