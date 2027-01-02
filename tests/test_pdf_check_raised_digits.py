"""检查译文页的数字：数右上角的注号、次方和前面的数分开数，原文页和译文页用同一条规则。"""
from __future__ import annotations

from pathlib import Path

import pytest

fitz = pytest.importorskip("fitz")

from core.formats.pdf.pdf_babeldoc_check import REASON_NUMBERS, check_pages  # noqa: E402

WORDS = "further words of the body text stand here"


def _raised(text):
    return text, 6.4, 3.8


def _small(text):
    return text, 6.4, 0


def _page(path: Path, parts) -> Path:
    """一行字，每截是普通的字，或（字，字号，抬高几磅）。"""
    doc = fitz.open()
    page = doc.new_page()
    x = 72.0
    for part in parts:
        text, size, up = (part, 11, 0) if isinstance(part, str) else part
        page.insert_text((x, 100 - up), text, fontsize=size, fontname="helv" if text.isascii() or "\u7684" not in text else "china-s")
        x += fitz.get_text_length(text, fontsize=size)
    page.insert_text((72, 140), WORDS, fontsize=11)
    doc.save(path)
    return path


NOTE = ("Total 48", _raised("1"), " piles")
AREA = ("area 120 m", _raised("2"), " and 30 m", _raised("2"))


@pytest.mark.parametrize("source, output, fine", [
    (NOTE, ("Ensemble 48\u00b9 pieux",), True),
    (NOTE, ("Ensemble 48", _raised("1"), " pieux"), True),
    (NOTE, ("Ensemble 48", _small("1"), " pieux"), True),  # 段落重排挪过来的注号没有抬高
    (NOTE, ("Ensemble 48 (1) pieux",), True),
    (NOTE, ("Ensemble 481 pieux",), False),  # 真印成了 481
    (NOTE, ("Ensemble 48 pieux",), False),
    (NOTE, ("Ensemble ", _raised("1"), " pieux"), False),
    (("about 10", _raised("5"), " cycles"), ("environ 105 cycles",), False),
    (AREA, ("surface 120 m\u00b2 et 30 m\u00b2",), True),
    (AREA, ("surface 120 m2 et 30 m2",), True),
    (AREA, ("surface 120 square metres et 30 square metres",), True),
    (AREA, ("surface 120 mq2 et 30 mq2",), True),  # 单位换成了别的字母，次方还在
    (("surface 120 mq2 et 30 mq2",), ("area 120 m\u00b2 and 30 m\u00b2",), True),
    (AREA, ("surface 120 m\u00b2 et 35 m\u00b2",), False),
    (("delivered in 2 weeks",), ("livraison en quelques semaines",), False),  # 「in 2」不是平方英寸
    (("2 pumps, area 120 m\u00b2",), ("pompes, surface 120 m\u00b2",), False),  # m² 的 2 不能抵掉少了的 2
    (("120m\u00b2\u7684\u573a\u5730",), ("a site of 120 square metres",), True),
])
def test_raised_digits_are_counted_apart(tmp_path, source, output, fine):
    verdict = check_pages(_page(tmp_path / "a.pdf", source), _page(tmp_path / "b.pdf", output), [1], target_lang="fr")[1]
    assert (REASON_NUMBERS not in verdict.reasons) is fine, verdict.details
