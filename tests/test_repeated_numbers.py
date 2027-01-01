"""合并「Total Total」这类重复词时，挨着的两个数不能合并：1 1/2 英寸会变成 1/2 英寸。"""

import pytest

from core.mixed_language import collapse_echoed_repeat


@pytest.mark.parametrize(
    ("source", "translation"),
    [
        ("1寸半PVC管", "1 1/2 inch PVC pipe"),
        ("两根2芯YJV电缆", "2 2-core YJV cables"),
        ("1-1/2寸PVC管", "1 1/2 inch PVC pipe"),
    ],
)
def test_two_numbers_side_by_side_are_kept(source, translation):
    assert collapse_echoed_repeat(translation, source) == translation


def test_a_repeated_word_is_still_joined():
    assert collapse_echoed_repeat("Total Total", "合计 Total") == "Total"
    assert collapse_echoed_repeat("DN100 DN100 pipe", "管 DN100") == "DN100 pipe"
