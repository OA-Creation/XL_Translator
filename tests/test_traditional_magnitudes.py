"""繁体的「萬」「億」和「万」「亿」一样读；数值错了照旧报。例子都是自编的。"""

from __future__ import annotations

import pytest

from core import residual_classifier, translation_filter
from core.formats.cad.cad_translation import cad_rule_problem
from core.translation_coverage import is_unrelated_number
from core.translation_filter import validate_translation

PAIRS = [
    ("造价 1.2{w}元", "Cost: RMB 12,000", True),
    ("投资 3{y}元", "Investment: RMB 300,000,000", True),
    ("造价 1.2{w}元", "Cost: RMB 120,000", False),
    ("造价 1.2{w}元", "Cost: RMB 13,000", False),
    ("投资 3{y}元", "Investment: RMB 30,000,000", False),
    ("共 3 台，1.2{w}元", "RMB 12,000 in total", False),
]


@pytest.mark.parametrize("forms", [{"w": "万", "y": "亿"}, {"w": "萬", "y": "億"}])
@pytest.mark.parametrize(("source", "target", "right"), PAIRS)
def test_both_written_forms_are_read_the_same(source, target, right, forms):
    source = source.format(**forms)
    assert bool(translation_filter.missing_number_tokens(source, target)) is not right
    assert bool(cad_rule_problem(source, target)) is not right
    assert validate_translation(source, target, target_lang="en", source_lang="zh").is_pass is right


@pytest.mark.parametrize("text", ["三萬五千", "三万五千"])
def test_numbers_in_hanzi(text):
    assert residual_classifier.chinese_numeral_values(text) == [35000]
    assert residual_classifier.missing_number_tokens("35000", text) == []
    assert residual_classifier.missing_number_tokens("3500", text)


def test_ten_thousand_to_one_is_not_a_number():
    assert residual_classifier.chinese_numeral_values("以防萬一") == residual_classifier.chinese_numeral_values("以防万一") == []


@pytest.mark.parametrize("unit", ["万", "萬"])
def test_a_number_in_the_source_is_not_unrelated(unit):
    assert not is_unrelated_number(f"5{unit}", "50,000")
    assert is_unrelated_number(f"5{unit}", "500,000")
