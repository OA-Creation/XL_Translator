"""带「万」「亿」的数（金额、数量）翻完再请模型核对一次大小对不对。

换算后的写法太多（126,000、126 000、0.126 million、单位也跟着换），程序按数字比会两头出错：
「12.6 万元 → 126,000」翻对了却被标需复核，「4.8 万元 → 4,800」差十倍却放行（4,800 在法文里能读成 4.8）。
所以程序只负责找出原文里有没有这种数，对不对由模型答：对就不标，不对就带着它说的正确数值重译，
重译后再问一次，仍然不对才标。没问成（引擎不能对话、出错、已停止、模型说拿不准）的，
照旧按程序原来的数字检查处理。发请求的是 ``core.translation_review.AmountReview``。
"""

from __future__ import annotations

import re

from core.translation_core.qa_checks import _clean_text

_DIGITS = r"\d+(?:[,. \u00a0]\d{3})*(?:\.\d+)?"
_CN = "零〇一二两三四五六七八九十百千壹贰叁肆伍陆柒捌玖拾佰仟半"
#: 「12.6 万」「3~5 万」「1亿2000万」「3万5千」「三万五千」「几十万」「贰拾万」。只用来挑出要问的，多挑一条只是多问一次。
_AMOUNT_RE = re.compile(
    rf"(?:{_DIGITS}|[几数]?[{_CN}]+|[几数])"
    rf"(?:\s*[~～\-–—至到]\s*(?:{_DIGITS}|[{_CN}]+))?"
    rf"\s*[十百千拾佰仟]*[余多来]?\s*[万亿萬億]+"
    rf"(?:\s*(?:\d+(?:\.\d+)?\s*[万千百萬仟佰]+|[{_CN}]+[万萬]?[{_CN}]*))*"
)


def amounts_in(text: str) -> list[str]:
    """原文里带「万」「亿」的数，按出现顺序、去重。「千万不要」前面没有写明数字的不算。"""
    found = (m.group(0).strip() for m in _AMOUNT_RE.finditer(_clean_text(text)))
    return list(dict.fromkeys(item for item in found if not (item[0] in "百千佰仟" and item[1:2] in "万亿萬億")))


def without_amounts(text: str) -> str:
    """去掉模型已经核对过的那几个数，剩下的数字照旧由程序核对。"""
    cleaned = _clean_text(text)
    for item in sorted(amounts_in(cleaned), key=len, reverse=True):
        cleaned = cleaned.replace(item, "…")
    return cleaned


_PROMPT = (
    "你是核对译文数值的检查员。每一条的 rule_finding 列出了原文里带「万」「亿」的数。只判断一件事："
    "这几个数在译文里的大小和单位对不对。其他问题（用词、语气、漏译别的内容）一律不管。\n"
    "1 万 = 10,000，1 亿 = 100,000,000。先算出原文每个数等于多少，再在译文里找到对应的那个数，"
    "连同后面的数量级词（thousand、million、billion、mille、million、milliard 等）一起算出它等于多少，两边比较。\n"
    "- equivalent：每个数都一样大，单位或币种也还在。写法不同不要紧：126,000、126 000、126.000（按译文语言的习惯）、"
    "0.126 million 都等于 12.6 万；日文、韩文译文照用「万」「億」，或者译文里留着「万」「亿」没换算，数值也算对；"
    "「约」「几十万」这类概数，译文也是同样的概数就算对；「万」「亿」在原文里其实是名称的一部分、不是数量的，也算对。\n"
    "- not_equivalent：有一个数大小不同（「4.8 万元」写成 4,800 或 4.8 yuan）、漏掉了，或者单位、币种丢了、换成了别的。\n"
    "- uncertain：看不出来。\n"
    "reason 用{language}写一句话；不一致时写明哪个数错了、正确的数值是多少（会原样交给翻译模型重译）。\n"
    "按 id 逐条作答，每个 id 都要回答。只输出一个 JSON 对象，不要输出 markdown 或其他文字。格式："
    '{"results":[{"id":"1","verdict":"equivalent|not_equivalent|uncertain","reason":"一句话"}]}'
)
_LANGUAGES = {"zh": "简体中文", "en": "English", "fr": "français"}


def amount_prompt(reason_lang: str = "zh") -> str:
    """核对用的系统提示词；返回格式和译文复查相同。"""
    return _PROMPT.replace("{language}", _LANGUAGES.get(str(reason_lang or "zh").split("-", 1)[0], "简体中文"))


def amount_hint(source: str, reason: str) -> str:
    """交给重译的要求。"""
    return (
        f"原文「{'、'.join(amounts_in(source))}」在译文里的数值或单位不对（1 万 = 10,000，1 亿 = 100,000,000），"
        f"请算准后改正。核对意见：{reason or '数值和原文不一致'}"
    )


def amount_problem(source: str, reason: str) -> str:
    """写进报告的原因。"""
    return f"「{'、'.join(amounts_in(source))}」的数值或单位与原文不一致" + (f"：{reason}" if reason else "")
