"""已有译文成对核对协议（中立核心模块，供统一核心规则与格式模块共用）。

将规则层拿不准的「原文 A ↔ 旁边候选外文 B」分批组织成提示词发给对话模型，
解析 JSON 回答并统计请求数、发文字数与确认/否决结果。不依赖任何格式模块。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from core.language_registry import get_target_lang_prompt_name

#: 一次问几对（原文短，一批几十对；整段的外文按编号只发一次）。
BATCH_PAIRS = 40
#: 一段外文最多发多少字（整页说明的法文块很长，前面一段足够判断）。
MAX_CANDIDATE_CHARS = 1200


@dataclass(frozen=True)
class PairCheck:
    """一对要问的：``kind`` 是 ``review``（规则跳过了但拿不准）或 ``near``（规则没认，但紧贴着一段外文）。"""

    unit_id: str
    source: str
    candidate: str
    kind: str


@dataclass
class PairCheckResult:
    #: 模型说「是译文」的、说「不是」的（``unit_id``）；没答上的两边都不在。
    confirmed: set[str] = field(default_factory=set)
    rejected: set[str] = field(default_factory=set)
    asked: int = 0
    requests: int = 0
    failed_requests: int = 0
    #: 发出去的字数（提示词 + 内容），估算费用用。
    sent_chars: int = 0
    answered_by: str = ""

    def report(self) -> dict[str, object]:
        return {
            "asked": self.asked,
            "requests": self.requests,
            "failed_requests": self.failed_requests,
            "sent_chars": self.sent_chars,
            "confirmed": len(self.confirmed),
            "rejected": len(self.rejected),
            "answered_by": self.answered_by,
        }


_SYSTEM = (
    "You check engineering drawings that may already be bilingual. For each numbered item, A is a text in "
    "{source} and the candidate it points to is text in {target} written right next to it on the same drawing. "
    "Decide whether the candidate already contains a translation of A. A long candidate block may translate many "
    "lines; answer yes if A's meaning is among them, even if worded differently, abbreviated or numbered. Answer no "
    "if the candidate is about something else, translates a different line, or only shares numbers. "
    'Reply with JSON only: {{"1": "yes", "2": "no", ...}}, one key for every item.'
)


def _strip_markdown_json(raw: str) -> str:
    text = raw.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if match:
        return match.group(1).strip()
    return text


def build_request(checks: Sequence[PairCheck], *, source_lang: str, target_lang: str) -> tuple[str, str]:
    """一批的提示词：外文按内容去重编号（C1、C2…），每对写「A」和它对应的那段外文的编号。"""
    system = _SYSTEM.format(
        source=get_target_lang_prompt_name(source_lang),
        target=get_target_lang_prompt_name(target_lang),
    )
    ids: dict[str, str] = {}
    lines = ["Candidates:"]
    for check in checks:
        if check.candidate not in ids:
            ids[check.candidate] = f"C{len(ids) + 1}"
            text = check.candidate.strip()
            if len(text) > MAX_CANDIDATE_CHARS:
                text = text[:MAX_CANDIDATE_CHARS] + " …"
            lines.append(f"{ids[check.candidate]}: {json.dumps(text, ensure_ascii=False)}")
    lines.append("")
    lines.append("Items:")
    for number, check in enumerate(checks, 1):
        lines.append(f"{number}. A: {json.dumps(check.source.strip(), ensure_ascii=False)} -> {ids[check.candidate]}")
    return system, "\n".join(lines)


_YES = {"yes", "y", "true", "是", "oui"}
_NO = {"no", "n", "false", "否", "non"}


def parse_answer(raw: str, count: int) -> dict[int, bool]:
    """``{"1": "yes", …}`` → ``{0: True, …}``（从 0 数）；认不出的条目不列，整段读不出抛 ``ValueError``。"""
    text = _strip_markdown_json(str(raw or "")).strip()
    match = re.search(r"\{.*\}", text, re.S)
    if match is None:
        raise ValueError("回答里没有 JSON")
    data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError("回答不是对象")
    answers: dict[int, bool] = {}
    for key, value in data.items():
        try:
            index = int(str(key).strip()) - 1
        except ValueError:
            continue
        word = str(value).strip().casefold() if not isinstance(value, bool) else ("yes" if value else "no")
        if 0 <= index < count and word in _YES | _NO:
            answers[index] = word in _YES
    return answers


def check_pairs(
    checks: Sequence[PairCheck],
    send: Callable[[str, str], str],
    *,
    source_lang: str,
    target_lang: str,
    batch: int = BATCH_PAIRS,
    should_stop: Callable[[], bool] | None = None,
) -> PairCheckResult:
    """分批问；一批请求失败或回答读不出，这批都算没答上（按规则那层办），接着问下一批。"""
    result = PairCheckResult()
    for begin in range(0, len(checks), max(1, batch)):
        if should_stop is not None and should_stop():
            break
        chunk = list(checks[begin:begin + batch])
        system, user = build_request(chunk, source_lang=source_lang, target_lang=target_lang)
        result.requests += 1
        result.asked += len(chunk)
        result.sent_chars += len(system) + len(user)
        try:
            answers = parse_answer(send(system, user), len(chunk))
        except Exception:  # noqa: BLE001 - 模型答不上就按规则那层办，翻译照常
            result.failed_requests += 1
            continue
        for index, is_translation in answers.items():
            (result.confirmed if is_translation else result.rejected).add(chunk[index].unit_id)
    return result


#: ``judge(checks, source_lang=…, target_lang=…, should_stop=…)``：没有能用的模型时返回 ``None``。
Judge = Callable[..., PairCheckResult | None]


__all__ = [
    "BATCH_PAIRS",
    "MAX_CANDIDATE_CHARS",
    "Judge",
    "PairCheck",
    "PairCheckResult",
    "build_request",
    "check_pairs",
    "parse_answer",
]
