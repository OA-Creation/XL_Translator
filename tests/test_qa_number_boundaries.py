"""数字质检的边界：句子标点不算数字的一部分，真的不一致仍要报。"""

import pytest

from core.translation_core.qa_checks import CODE_CLAUSE_NUMBER
from core.translation_core.rules_qa import CODE_NUMERIC_DECIMAL, deterministic_qa_issues


def _codes(source: str, translation: str) -> list[str]:
    return [issue.code for issue in deterministic_qa_issues(source, translation)]


@pytest.mark.parametrize(
    ("source", "translation"),
    [
        # 句中、句尾的标点紧跟小数
        ("厚度2.5，单位为米", "Thickness 2.5, in metres"),
        ("厚度2.5。单位为米", "Thickness 2.5. Metres"),
        ("厚度2.5", "The thickness is 2.5."),
        ("厚度2.5", "The thickness is 2.5..."),
        ("分别为2.5、3.75和0.05。", "They are 2.5, 3.75, and 0.05."),
        # 千分位、法文和俄文的小数逗号
        ("总价1,234.5元。", "The total is 1,234.5."),
        ("总价1234.5元", "Le total est de 1 234,5, hors taxes."),
        ("Thickness 2.5", "Épaisseur 2,5, en mètres"),
        ("Thickness 2.5", "Толщина 2,5. Метры"),
        # 括号、引号、百分号、紧贴的单位
        ("厚度（2.5）", "Thickness (2.5)."),
        ("厚度“2.5”", 'Thickness "2.5," as marked'),
        ("坡度2.5%，向外", "Slope 2.5%, outward"),
        ("深度2.5m，两层", "Depth 2.5m, two layers"),
        # 版本号、编号、日期和小数同句
        ("版本1.2.3，厚度2.5", "Version 1.2.3, thickness 2.5."),
        ("2026.05.12，厚度2.5", "2026.05.12, thickness 2.5."),
        # 数值相等的写法一直算一致
        ("厚度2.5", "Thickness 2.50"),
        ("厚度2.5", "Thickness 2.50."),
    ],
)
def test_sentence_punctuation_is_not_part_of_the_number(source, translation):
    assert _codes(source, translation) == []


@pytest.mark.parametrize("tail", ["", ",", ".", ", in metres", ". Metres"])
@pytest.mark.parametrize(
    ("source", "wrong"),
    [
        ("厚度2.5", "Thickness 25"),
        ("厚度2.5", "Thickness 0.25"),
        ("厚度2.5", "Thickness 2.05"),
        ("厚度5.0", "Thickness .5"),
        ("总价1,234.5", "Total 12,345"),
        ("总价1,234.5", "Total 1.2345"),
        ("坡度2.5%", "Slope 25%"),
        # 小数只剩在多级编号、日期里，不算保留
        ("厚度2.5", "Item 2.5.1"),
        ("厚度1.2", "Version 1.2.3"),
        ("厚度2.5", "Date 2.5.2026"),
    ],
)
def test_real_mismatch_is_still_reported(source, wrong, tail):
    assert _codes(source, wrong + tail) == [CODE_NUMERIC_DECIMAL]


@pytest.mark.parametrize("translation", ["See Clause 5.1.", "See Clause 5.1. It applies."])
def test_clause_number_at_sentence_end_is_kept(translation):
    assert _codes("见第5.1条", translation) == []


@pytest.mark.parametrize("translation", ["See Clause 5.1.2.", "See Clause 5.1.a.", "See Clause 3.5.1."])
def test_other_clause_number_is_still_reported(translation):
    assert CODE_CLAUSE_NUMBER in _codes("见第5.1条", translation)
