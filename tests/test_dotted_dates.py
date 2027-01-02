"""「17.03.2031」这类点号日期译对了不报缺数字，改错了照旧报。例子都是自编的。"""

from __future__ import annotations

import pytest

from core import residual_classifier, translation_filter
from core.translation_core.rules_qa import deterministic_qa_issues
from core.translation_filter import validate_translation


def _missing(source, target):
    found = [item.token.strip() for item in translation_filter.missing_number_tokens(source, target)]
    assert bool(found) == bool(residual_classifier.missing_number_tokens(source, target))
    return found


@pytest.mark.parametrize(("source", "target"), [
    ("Date: 17.03.2031", "日期：17.03.2031"),
    ("Date: 17.03.2031", "日期：2031年3月17日"),
    ("Date: 17.03.2031", "日期：2031 年 03 月 17 日"),
    ("Date: 17.03.2031.", "日期：2031-03-17。"),
    ("Delivered 05.08.27 to the store", "05.08.27 送到仓库"),
    ("Delivered 05.08.27 to the store", "2027年8月5日送到仓库"),
    ("Le 05.08.2027, 3 lots", "2027年8月5日，3 个标段"),
    ("Date: 03.17.2031", "日期：2031年3月17日"),
    ("Date: 2031.03.17", "日期：2031年3月17日"),
    ("From 01.06.2031 to 03.07.2031", "2031年6月1日至2031年7月3日"),
    ("Le 17.03.2031", "On 17 March 2031"),
    ("Le 17.03.2031", "On March 17, 2031"),
])
def test_a_right_date_is_not_reported(source, target):
    assert _missing(source, target) == []
    assert deterministic_qa_issues(source, target) == []
    if "年" in target or "日期" in target:
        assert validate_translation(source, target, target_lang="zh", source_lang="en").is_pass


@pytest.mark.parametrize("target", [
    "日期：18.03.2031", "日期：2031年3月18日",  # 日
    "日期：17.05.2031", "日期：2031年5月17日",  # 月
    "日期：17.03.2032", "日期：2032年3月17日",  # 年
    "日期：03.17.2031", "日期：2031年17月3日",  # 日月对调
    "日期：2031年3月", "日期：见附件",
])
def test_a_wrong_date_is_reported(target):
    assert _missing("Date: 17.03.2031", target)
    assert validate_translation("Date: 17.03.2031", target, target_lang="zh", source_lang="en").is_fail


@pytest.mark.parametrize("target", ["08.05.27 送到", "2027年5月8日送到", "2028年8月5日送到", "Delivered May 8, 2027"])
def test_day_and_month_swapped_is_reported_when_both_could_be_months(target):
    assert _missing("Delivered 05.08.27", target)


@pytest.mark.parametrize(("source", "target", "lost"), [
    ("17.03.2031 and 17.03.2031", "2031年3月17日", ["17.03"]),  # 两个只剩一个
    ("Date 17.03.2031, 5 items", "日期 2031年3月17日", ["5"]),
    ("Pressure 17.03 bar", "压力 17.30 bar", ["17.03"]),
])
def test_a_kept_date_does_not_excuse_another_number(source, target, lost):
    assert set(lost) <= set(_missing(source, target))


@pytest.mark.parametrize("target", ["日期：05.08.2027", "日期：05.08.2028"])
def test_a_short_year_written_out_wrong_is_reported(target):
    assert _missing("Date: 05.08.20", target)


def test_a_short_year_written_out_right_is_kept():
    assert _missing("Date: 05.08.27", "日期：05.08.2027") == []
