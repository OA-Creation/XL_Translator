"""程序说「缺失工程物理单位」时，请模型看一眼单位到底在不在。

单位留在译文里的写法太多：紧挨数字（「5mm」）、译文语言自己的写法、全称。程序按固定写法找，会把译对的
当成丢了；放宽写法又会放过真丢的单位、正负号和分母。所以程序照旧查，查不过的才问模型：单位都在就不标，
不在就带着它的意见重译，重译后再问一次。没问成的、答拿不准的，照旧按程序的结果处理。
问的是这一条里每个带单位的数，不只程序没找到的那个：「5mm，3 m²」里丢了 m² 也要查出来。
发请求的是 ``core.translation_review.AmountReview.for_units``。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from core.translation_core.qa_checks import QaIssue, missing_unit_issue, quantities_in

if TYPE_CHECKING:
    from core.translation_review import ReviewVerdict

_PROMPT = (
    "你是核对译文单位的检查员。每一条的 rule_finding 列出了原文里带单位的数。只判断一件事："
    "这几个数连同各自完整的单位，在译文里是不是都还在。其他问题（用词、语气、漏译别的内容）一律不管。\n"
    "逐个在译文里找到对应的那个数，看它的单位和原文是不是同一个；单位要看完整：平方、立方、"
    "「/」后面的分母、数字前面的正负号都算。\n"
    "- equivalent：每个数都在，单位也都是原来那个。写法不同不要紧：数字和单位之间有没有空格"
    "（5mm 和 5 mm）、写成译文语言自己的符号或全称（millimetres、мм、毫米），都算保留；"
    "几个数共用一个单位的（200×300 mm），译文也这样共用就算保留。\n"
    "- not_equivalent：有一个数的单位没写、换成了别的单位（换算过、数值相等也不行）、"
    "少了平方、立方或分母，或者正负号丢了。\n"
    "- uncertain：看不出来。\n"
    "reason 用{language}写一句话，说明哪个单位不对（会原样交给翻译模型重译）；不一致时 problems 里逐个列出"
    "有问题的数，source 照抄 rule_finding 里的写法。\n"
    "按 id 逐条作答，每个 id 都要回答。只输出一个 JSON 对象，不要输出 markdown 或其他文字。格式："
    '{"results":[{"id":"1","verdict":"equivalent|not_equivalent|uncertain","reason":"一句话",'
    '"problems":[{"type":"数字","source":"5 mm","suggestion":""}]}]}'
)
_LANGUAGES = {"zh": "简体中文", "en": "English", "fr": "français"}


def unit_prompt(reason_lang: str = "zh") -> str:
    """核对用的系统提示词；返回格式和译文复查相同。"""
    return _PROMPT.replace("{language}", _LANGUAGES.get(str(reason_lang or "zh").split("-", 1)[0], "简体中文"))


def unit_reported(issues: Iterable[QaIssue]) -> bool:
    """程序是不是说缺了单位（换成英制单位的不算，那一种不问模型）。"""
    return any(issue.missing_unit for issue in issues)


def with_unit_verdict(source: str, issues: list[QaIssue], verdict: ReviewVerdict | None) -> list[QaIssue]:
    """单位在不在听模型的，其余问题不动；模型没看过时照程序的结果。"""
    if verdict is None:
        return issues
    others = [issue for issue in issues if not issue.missing_unit]
    if verdict.equivalent:
        return others
    quantities = quantities_in(source)
    named = ["".join(problem.source.split()) for problem in verdict.problems]
    wrong = [item for item in quantities if "".join(item.split()) in named]
    return [*others, missing_unit_issue(wrong or quantities, verdict.objection)]
