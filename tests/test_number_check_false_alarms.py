"""数字核对：写法不同但数值没变的译文不报；真错（改了数字、挪了小数点、丢了单位）照样报。"""

import pytest

from core.translation_core.rules_qa import deterministic_qa_issues, self_heal_deterministic_qa

# 每行：正确的一对，后面是同一句的几种真错。
CASES = [
    # 一百万以上的千分位整数
    ("合计1,234,567元", "Total: 1,234,567 yuan", ["1,234,568", "1,234.567", "123,456.7", "12,345,670", "1,234"]),
    ("合计1,234,567元", "Total : 1 234 567 yuans", ["1 234 576", "1 234,567", "1 234"]),
    ("合计1,234,567元", "Insgesamt 1.234.567 Yuan", ["1.234.568", "1.234"]),
    ("Total 12,345,678 USD", "总计 12345678 美元", ["1234567.8", "12345687"]),
    # 窄不换行空格、撇号千分位
    ("合计1,234.50元", "Total : 1\u202f234,50 yuans", ["1\u202f234,05", "12\u202f345,0", "1\u202f234"]),
    ("Total 12\u202f345,60 DH", "总计 12,345.60 迪拉姆", ["12,345.06", "1,234.56"]),
    ("Total CHF 1'234.50", "总计 1,234.50 瑞士法郎", ["1,234.05", "12,345.0"]),
]


@pytest.mark.parametrize(("source", "right", "_wrong"), CASES)
def test_the_same_value_written_another_way_is_not_reported(source, right, _wrong):
    assert deterministic_qa_issues(source, right) == []


@pytest.mark.parametrize(("source", "wrong"), [(source, item) for source, _right, wrong in CASES for item in wrong])
def test_a_wrong_number_or_unit_is_still_reported(source, wrong):
    assert deterministic_qa_issues(source, f"Text {wrong}")


def test_a_clause_number_before_a_heading_is_still_checked():
    assert deterministic_qa_issues("3.5 施工要求", "Construction requirements")
    assert deterministic_qa_issues("3.5 施工要求", "3,5 Construction requirements")


@pytest.mark.parametrize(
    ("source", "translation", "source_lang"),
    [
        ("Gewicht 1.500 kg", "重量 1500 公斤", "de"),
        ("Gewicht 1.500 kg", "Poids 1 500 kg", "de-DE"),
        ("Peso 12.500 kg", "重量 12500 公斤", "it"),
    ],
)
def test_dot_grouping_is_read_by_the_source_language(source, translation, source_lang):
    assert deterministic_qa_issues(source, translation, source_lang=source_lang) == []


@pytest.mark.parametrize(
    ("source", "wrong", "source_lang"),
    [
        ("Pressure 12.500 MPa", "压力 12500 MPa", "en"),
        ("压力12.500MPa", "Pressure 12500 MPa", "zh"),
        ("Poids 1.500 kg", "重量 1500 公斤", "fr"),
        ("Weight 1.500 kg", "重量 1500 公斤", "auto"),  # 没认出原文语言：拿不准，照旧交给模型
        ("Weight 1.500 kg", "重量 1500 公斤", ""),
        ("Gewicht 1.500 kg", "重量 150 公斤", "de"),
        ("Dicke 0.125 mm", "厚度 125 mm", "de"),
        ("Dicke 1,500 mm", "厚度 15 mm", "de"),
    ],
)
def test_a_moved_decimal_point_is_still_reported(source, wrong, source_lang):
    assert deterministic_qa_issues(source, wrong, source_lang=source_lang)


@pytest.mark.parametrize(
    ("source", "translation", "source_lang"),
    [
        ("合计1,234,567元", "Total: 1,234,567 yuan", "zh"),
        ("Gewicht 1.500 kg", "重量 1500 公斤", "de"),
    ],
)
def test_a_right_translation_is_not_asked_again(source, translation, source_lang):
    asked = []
    result = self_heal_deterministic_qa(
        {source: translation},
        target_lang="en",
        source_lang=source_lang,
        translate_fn=lambda texts, prompt: asked.append(texts) or {},
    )
    assert asked == [] and result.fixed == {} and result.flagged == {}


@pytest.mark.parametrize("wrong", ["Thickness 5", "Thickness 5 cm", "Thickness 50 mm", "Thickness 5 inches"])
def test_a_lost_or_changed_unit_is_still_reported(wrong):
    assert deterministic_qa_issues("钢板厚度5mm", wrong)
