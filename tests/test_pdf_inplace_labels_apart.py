"""原位替换：只差货币符号、‰、次方的两条是两条，不能共用一条译文。"""
from __future__ import annotations

import pytest

from core.formats.pdf.pdf_vector.classify import canonicalize


def _row(text: str, origin: str = "native") -> dict:
    return {"source_text": text, "origin": origin, "ocr_score": None if origin == "native" else 0.95}


@pytest.mark.parametrize("origin", ["native", "ocr"])
@pytest.mark.parametrize(("one", "other"), [
    ("Monthly fee: $50", "Monthly fee: €50"), ("Price €", "Price $"), ("Slope 5%", "Slope 5‰"),
    ("Load on the slab 10⁵ N", "Load on the slab 10⁶ N"),
])
def test_labels_that_differ_in_a_sign_are_asked_apart(one, other, origin):
    canon = canonicalize([_row(one, origin), _row(one, origin), _row(other, origin)])
    assert (canon[one], canon[other]) == (one, other)


def test_the_same_label_is_still_asked_once():
    canon = canonicalize([_row("PLAN DE TOITURE"), _row("Plan de toiture")])
    assert canon["PLAN DE TOITURE"] == canon["Plan de toiture"]
    ocr = canonicalize([_row("Réservation", "ocr"), _row("Réservation", "ocr"), _row("Reservation", "ocr")])
    assert ocr["Reservation"] == "Réservation"
