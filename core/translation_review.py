"""规则没通过的译文交给模型复查（所有模式共用一份）。

规则（数字、和原文一样、没译成目标语言……）只负责「放行」：通过的直接用，没通过的
不再直接丢掉，而是攒起来请文本翻译模型看一遍：

* 意思一致 → 采用（不涂复核底色，报告里列一行「复查后采用」，不进记忆库）；
* 不一致   → 带着模型指出的问题重译，重译结果过了规则就用，没过再复查一次，
             最多重译「单段重试次数」轮；
* 拿不准、请求出错、超时、模型漏答 → 一律当作拿不准，按各模式原来的办法处理。
  **绝不会因为复查出错就放行一条译文。**
* 例外只有一种：译文就是原文（模型原样还回，只差大小写、空白、标点），模型复查也答了、
  答的是拿不准。这时文件里留下的本来就是原文，采用和不采用写进去的字一模一样，差别只在
  要不要涂需复核、重译三轮；复查没指出哪里没翻，就不该当失败（「Ai」这种单独的变量名，
  离开上下文谁也说不准）。请求出错、模型漏答的照旧不算。
* 原样还回、复查判「不一致」（复查认为这里要译）：照常带着复查的理由重译。翻译模型看过
  理由还是原样还回，就原样保留，不再算失败。两个模型意见相左时，以看过对方理由的一方为准；
  真没翻的句子，看到「整句没有翻译」这样的具体指正就会译出来。只对一开始就是原样还回的
  条目这样处理：上一稿是译文、重译却交回原文的，照旧不算。

* 原样还回的是一段话（至少两个词），复查判「意思一致」：先带着「和原文一字不差」的意见重译一次，
  重译还是原样还回才采用（反馈 #34：被拆开的半条参考文献原样还回，复查说都是名字就放行了）。

分批：每批最多 10 条、合计约 3000 字，很长的一段单独一批；按编号对答案，漏答的
单独再问一次，还没答就算拿不准。请求走 ``API_REQUEST_CATEGORY_RECOVERY``、同一个
调度器和限流降速；按了停止就不再发请求。``ApiKeyTemporarilyUnavailableError``
照旧往上抛（那是「这个 key 暂时不能用」的调度信号）。

本模块不依赖 ``core.engine_dispatcher``（那边反过来调用这里）。
"""

from __future__ import annotations

import copy
import json
import math
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from loguru import logger

from core import prompt_v2
from core.call_ledger import parsing_answer, with_purpose
from core.prompt_cache import carry_meter
from core.strong_retry import is_final_round
from core.api_concurrency_control import (
    ApiKeyTemporarilyUnavailableError,
    handle_api_concurrency_limit,
)
from core.api_scheduler import (
    API_REQUEST_CATEGORY_RECOVERY,
    ApiSchedulerAcquireCancelled,
)
from core.translation_core.amounts import amount_prompt, amounts_in
from core.translation_core.kept_units import unit_prompt
from core.translation_core.qa_checks import quantities_in
from engines.base_engine import engine_supports_chat, strip_markdown_json

VERDICT_EQUIVALENT = "equivalent"
VERDICT_NOT_EQUIVALENT = "not_equivalent"
VERDICT_UNCERTAIN = "uncertain"
_VERDICTS = frozenset({VERDICT_EQUIVALENT, VERDICT_NOT_EQUIVALENT, VERDICT_UNCERTAIN})

#: 每批最多几条、合计多少字（原文 + 译文）。内部数值，不是设置（maple 2026-10-31）。
REVIEW_BATCH_MAX_ITEMS = 10
REVIEW_BATCH_MAX_CHARS = 3000
#: 限流降速后同一批最多重发几次，防止在一直限流的服务上空转。
_MAX_LIMIT_RETRIES = 6

#: 复查的结果：采用复查意见（意思一致）、重译后通过了规则、仍不能用。
OUTCOME_ACCEPTED = "accepted"
OUTCOME_FIXED = "fixed"
OUTCOME_REJECTED = "rejected"

#: 译文里出现就算乱码的字符（显示不出的 �、方框 □）。所有文件类型都只通过
#: :func:`has_garbled_chars` 判断，不在各处另写一份。
REPLACEMENT_CHARS = frozenset({"\ufffd", "□"})
_REASON_LANGUAGES = {"zh": "简体中文", "en": "English", "fr": "français"}


@dataclass(frozen=True)
class ReviewItem:
    """一条要复查的译文。``problem`` 是规则发现的问题（一句话，给模型看）。"""

    id: str
    source: str
    translation: str
    problem: str = ""
    #: 这一条在文档里前后紧挨着的原文（core/review_context），只用来看清它是什么。
    context: str = ""
    #: 前几轮复查对之前译稿提的意见（按先后）。复查先核对这些是否已改正，不提相反的要求。
    history: tuple[str, ...] = ()


#: 复查清单的问题类型（给模型的说法，也原样写进日志和报告）。
REVIEW_PROBLEM_TYPES = ("数字", "单位", "否定", "并列", "义务主体", "条件范围", "漏译", "重复", "其他")


#: 意见写进报告、日志时的说法，跟着复查理由的语言（界面语言）走。
_PROBLEM_WORDING = {
    "zh": {"kinds": {}, "source": "原文「{0}」", "suggestion": "建议：{0}", "join": "，"},
    "en": {
        "kinds": {"数字": "Number", "单位": "Unit", "否定": "Negation", "并列": "And/or", "义务主体": "Obligation",
                  "条件范围": "Condition/scope", "漏译": "Omission", "重复": "Repetition", "其他": "Other"},
        "source": "source “{0}”", "suggestion": "suggested: {0}", "join": ", ",
    },
    "fr": {
        "kinds": {"数字": "Nombre", "单位": "Unité", "否定": "Négation", "并列": "Et/ou", "义务主体": "Obligation",
                  "条件范围": "Condition/portée", "漏译": "Omission", "重复": "Répétition", "其他": "Autre"},
        "source": "source « {0} »", "suggestion": "suggestion : {0}", "join": ", ",
    },
}


@dataclass(frozen=True)
class ReviewProblem:
    """复查按清单指出的一处问题：类型、原文里对应的片段、建议的改法。"""

    kind: str = ""
    source: str = ""
    suggestion: str = ""
    #: 写成哪种语言的说法（复查理由的语言）
    lang: str = "zh"

    def describe(self) -> str:
        wording = _PROBLEM_WORDING.get(self.lang, _PROBLEM_WORDING["zh"])
        kind = wording["kinds"].get(self.kind, self.kind)
        head = f"[{kind}] " if kind else ""
        body = wording["source"].format(self.source) if self.source else ""
        if self.suggestion:
            body += (wording["join"] if body else "") + wording["suggestion"].format(self.suggestion)
        return (head + body).strip()


@dataclass(frozen=True)
class ReviewVerdict:
    verdict: str = VERDICT_UNCERTAIN
    reason: str = ""
    #: 模型真的答了这一条。出错、超时、漏答、已停止时补上的「拿不准」是 False。
    answered: bool = False
    #: 判「不一致」时按清单列出的问题（类型、原文片段、修改建议）
    problems: tuple[ReviewProblem, ...] = ()

    @property
    def objection(self) -> str:
        """交给重译、写进日志和报告的意见：一句话理由，后面接逐条问题和建议。"""
        return objection_text(self.reason, self.problems)

    @property
    def equivalent(self) -> bool:
        return self.verdict == VERDICT_EQUIVALENT

    @property
    def not_equivalent(self) -> bool:
        return self.verdict == VERDICT_NOT_EQUIVALENT


def objection_text(reason: str, problems: Sequence[ReviewProblem] = ()) -> str:
    parts = [str(reason or "").strip().rstrip("。")] if str(reason or "").strip() else []
    for problem in problems:
        line = problem.describe()
        if line and line not in parts:
            parts.append(line)
    return "；".join(parts)


def is_kept_as_is(source: str, translation: str) -> bool:
    """译文就是原文：只差大小写、空白、标点（「xyz,」还回「xyz，」也算）。"""

    def letters(text: str) -> str:
        return "".join(ch for ch in unicodedata.normalize("NFKC", str(text or "")).casefold() if ch.isalnum())

    source_letters = letters(source)
    if source_letters:
        return source_letters == letters(translation)
    return str(source or "").strip() == str(translation or "").strip() != ""


#: 原样还回的一段话，复查判「意思一致」时，重译一次用的意见（反馈 #34：参考文献被拆开的后半条
#: 「Metropolitan Policing, Cambridge, MA: Ballinger.」原样还回，复查说都是名字、意思一致，就采用了）。
ECHO_OBJECTION = (
    "上一稿译文和原文一字不差，等于没有翻译。请把这一段完整译成目标语言；"
    "只有人名、机构名、地名、出版社名、代号这类按惯例不译的词才保留原文。"
)


def echo_needs_retry(source: str, translation: str) -> bool:
    """译文就是原文、原文又是一段话（至少两个三个字母以上的词）：复查判意思一致也先带着 ECHO_OBJECTION
    重译一次，重译还是原样还回才采用。单独一个词、公式和变量名（「Pump」「xiy + c」「(as −a′s) bs」）
    不在此列。"""
    return is_kept_as_is(source, translation) and len(re.findall(r"[^\W\d_]{3,}", str(source or ""))) >= 2


def review_accepts(source: str, translation: str, verdict: ReviewVerdict | None) -> bool:
    """复查认可这条译文：模型判意思一致；或者原样还回的、模型答了拿不准（见模块说明）。
    没拿到模型的回答（``None``，或出错、漏答、已停止时补上的拿不准）一律不认可。"""
    if verdict is None:
        return False
    if verdict.equivalent:
        return True
    return verdict.answered and verdict.verdict == VERDICT_UNCERTAIN and is_kept_as_is(source, translation)


def kept_after_objection_reason(objection: str) -> str:
    note = "原样保留：翻译模型看过复查意见后仍原样保留"
    return f"{note}（复查：{objection}）" if objection else note


def accepted_reason(verdict: ReviewVerdict) -> str:
    if verdict.equivalent:
        return verdict.reason
    note = "原样保留：复查没有指出要翻译的内容"
    return f"{note}（{verdict.reason}）" if verdict.reason else note


@dataclass(frozen=True)
class RuleFailure:
    """规则没通过的一条：原文、当前译文、规则说的问题。"""

    source: str
    translation: str
    problem: str


@dataclass(frozen=True)
class RepairOutcome:
    """``status``：``accepted``（复查判一致，采用 ``translation``）、``fixed``（重译后的
    ``translation`` 过了规则）、``rejected``（仍不能用，``translation`` 是最后一稿）。
    ``reason`` 是模型的理由或规则的问题；``rounds`` 是重译了几轮。"""

    status: str
    translation: str
    reason: str = ""
    rounds: int = 0
    #: ``accepted`` 时：复查说要译，翻译模型重译后还是原样还回。复查认可原样保留的不算。
    overruled: bool = False
    #: ``rejected`` 时：``translation`` 是复查看过、模型也答了的一版真正的译文（不是原文、没有硬伤）。
    #: 调用方写入这一版并标需复核、意见进报告，不再整条写回原文（maple 2026-12-01）。
    draft: bool = False

    @property
    def usable(self) -> bool:
        return self.status in {OUTCOME_ACCEPTED, OUTCOME_FIXED}


# ── 规则这一侧 ────────────────────────────────────────────────────────────


def has_garbled_chars(translation: str, source: str) -> bool:
    """译文里有原文没有的乱码字符（�、□）：各文件类型共用这一条规则。

    原文本来就有的符号照抄进译文不算乱码，只有比原文多出来的才算：设计说明里「□有 □无」
    这类勾选框就是 □，译文保留它才对。以前只要译文里有 □ 就判乱码、整段不用，原文带
    勾选框的段落永远译不出来。``source`` 必须给：不带原文就没法判断哪些是原文本来有的。
    """
    value = str(translation or "")
    original = str(source or "")
    return any(value.count(char) > original.count(char) for char in REPLACEMENT_CHARS)


def hard_failure(translation: str, source: str) -> str:
    """不值得问模型的硬伤：译文为空、有乱码。返回原因，没有硬伤时为空串。

    ``source`` 是原文：原文本来有的 □ 等字符译文照抄不算乱码（见 :func:`has_garbled_chars`）。
    """
    value = str(translation or "").strip()
    if not value:
        return "译文为空"
    if has_garbled_chars(value, source):
        return "译文中有乱码"
    return ""


def describe_validation(result) -> str:
    """``TranslationValidationResult`` → 给模型看的一句话（含规则找到的片段）。"""
    parts: list[str] = []
    for issue in getattr(result, "issues", ()) or ():
        message = str(getattr(issue, "message", "") or "").strip().rstrip("。")
        fragments = [str(f) for f in getattr(issue, "fragments", ()) or () if str(f).strip()]
        if fragments:
            message += "（" + "、".join(fragments[:6]) + "）"
        if message:
            parts.append(message)
    return "；".join(parts)


def _missing_numbers(source: str, translation: str) -> list[str]:
    from core.translation_filter import missing_number_tokens

    values = (token.token.strip() for token in missing_number_tokens(str(source or ""), str(translation or "")))
    return list(dict.fromkeys(value for value in values if value))


def number_problem(source: str, translation: str) -> str:
    """公共数字规则（不分语种）：原文里的每个数在译文里都要找得到。

    按「数值」比：2.5 与 2,5、1500 与 1 500 是同一个数，换了位置也算；月份写成月份名
    也算。CAD、PDF 原位替换用它代替以前各自按顺序逐字比的写法。
    """
    missing = _missing_numbers(source, translation)
    return "原文中的数字在译文里没找到：" + "、".join(missing[:6]) if missing else ""


def number_difference(source: str, translation: str) -> tuple[list[str], list[str]]:
    """两边对不上的数：``(只在原文里的, 只在译文里的)``，判断和 :func:`number_problem` 相同。"""
    return _missing_numbers(source, translation), _missing_numbers(translation, source)


# ── 复查请求 ──────────────────────────────────────────────────────────────


def build_review_prompt(reason_lang: str = "zh") -> str:
    reason_language = _REASON_LANGUAGES.get(str(reason_lang or "zh").split("-", 1)[0], "简体中文")
    return prompt_v2.review_prompt(
        "你是严谨的翻译质量复查员。下面每一条译文都没有通过程序的自动检查，"
        "rule_finding 写了程序发现的问题。程序的检查很死板，经常误判，请你逐条判断"
        "译文是否完整、准确地传达了原文的全部实质信息。\n"
        "判定为 equivalent（意思一致）的情况，以下都算一致：\n"
        "- 数字按目标语言习惯书写：小数点写成逗号（2.5 → 2,5）、千分位用空格或点"
        "（1500 → 1 500）、写成单词或汉字（3 → three、50% → 百分之五十）、日期换成目标语言写法、"
        "数字的先后顺序随语序调整；\n"
        "- 专有名词、品牌、公司名、代号、型号、单位按惯例原样保留（这时译文可以和原文一样）；\n"
        "- 公式、变量、程序标识符等本来就没有要翻译的文字，原样保留（这时译文可以和原文一样）。\n"
        "判定为 not_equivalent（不一致）的情况：\n"
        "- 数字、日期、金额、比例或事实被改动或遗漏；\n"
        "- 整句或其中一部分没有翻译、只翻了一部分、只是摘要；\n"
        "- 译文夹杂既不属于原文也不属于目标语言的其他语言文字；\n"
        "- 遗漏主体、义务、条件、范围或关键限制；\n"
        "- 同一个词或片段多写了一遍（如「胡塞马大区大区行政机构」），原文没有这样的重复。\n"
        "不要只看大意，按下面的清单逐项核对每一条：\n"
        "1. 数字：数值、编号、日期、金额、比例（写法不同但数值相同算一致）；\n"
        "2. 单位：单位和计量对象是否齐全、正确；\n"
        "3. 否定：不、无、禁止、除外等是否保留；\n"
        "4. 并列：「或」与「和」「及」等是否原样保留、没有互换；\n"
        "5. 义务主体：谁来做，「必须／应当／可以」的强弱；\n"
        "6. 条件范围：条件、范围、期限和限制；\n"
        "7. 漏译：有没有整句或部分没翻、只是摘要；\n"
        "8. 重复：有没有把同一个词或片段多写一遍（目标语言里正常的叠词，如「研究研究」，不算）。\n"
        "判定为 not_equivalent 时，在 problems 里逐条列出发现的问题：type 取"
        + "、".join(REVIEW_PROBLEM_TYPES)
        + "之一；source 原样摘录原文里对应的片段；suggestion 给出建议改成的译文写法"
        "（用目标语言，只写需要改的那一处）。\n"
        "有 earlier_findings 的条目：那是前几轮复查对之前译稿提出的问题，译文已按它们改过。"
        "先逐条核对是否已经改正；已改正的不要再提，也不要提出和之前相反的要求。\n"
        "有 context 的条目，context 是这一条在文档里前后紧挨着的原文，只用来看清这一条是什么"
        "（下标变量、编号、名称，还是要翻译的词）；context 本身不用复查，也不要求译文包含它。\n"
        "无法确定时判定为 uncertain。\n"
        f"reason 用{reason_language}写一句话：一致时说明为什么程序的提示是误判，"
        "不一致时说清楚具体错在哪里（会原样交给翻译模型重译）。\n"
        "按 id 逐条作答，每个 id 都要回答。只输出一个 JSON 对象，不要输出 markdown 或其他文字。格式："
        '{"results":[{"id":"1","verdict":"equivalent|not_equivalent|uncertain","reason":"一句话",'
        '"problems":[{"type":"单位","source":"原文片段","suggestion":"建议的译法"}]}]}'
        "（一致或拿不准时 problems 为空数组）"
    )


def build_review_batches(
    items: Sequence[ReviewItem],
    *,
    max_items: int = REVIEW_BATCH_MAX_ITEMS,
    max_chars: int = REVIEW_BATCH_MAX_CHARS,
) -> list[list[ReviewItem]]:
    """按条数和字数分批；单条就超过字数上限的（合同里一整段）单独一批。"""
    batches: list[list[ReviewItem]] = []
    current: list[ReviewItem] = []
    current_chars = 0
    max_items = max(1, int(max_items))
    for item in items:
        size = len(item.source) + len(item.translation) + len(item.context) + sum(len(h) for h in item.history)
        if size >= max_chars:
            batches.append([item])
            continue
        if current and (len(current) >= max_items or current_chars + size > max_chars):
            batches.append(current)
            current, current_chars = [], 0
        current.append(item)
        current_chars += size
    if current:
        batches.append(current)
    return batches


def _request_weight(texts: Sequence[str], system_prompt: str) -> int:
    # 与 engine_dispatcher._estimate_api_request_weight 同一个尺度：输入 + 提示词 +
    # 很短的输出，约每 4000 字一个调度槽位。
    chars = sum(len(t) for t in texts) + min(len(system_prompt), 4000) + 80 * max(1, len(texts) // 2)
    return max(1, int(math.ceil(chars / 4000)))


def _is_local(engine) -> bool:
    return str(getattr(engine, "engine_name", "") or "").startswith(("ollama/", "local_openai/"))


def _parse_verdicts(raw: str, ids: set[str], reason_lang: str = "zh") -> dict[str, ReviewVerdict]:
    payload = json.loads(strip_markdown_json(raw))
    if isinstance(payload, dict):
        rows = payload.get("results")
        if rows is None and "verdict" in payload:
            rows = [payload]
    elif isinstance(payload, list):
        rows = payload
    else:
        rows = None
    if not isinstance(rows, list):
        return {}
    verdicts: dict[str, ReviewVerdict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id = str(row.get("id", "")).strip()
        if not item_id and len(ids) == 1:
            item_id = next(iter(ids))
        if item_id not in ids or item_id in verdicts:
            continue
        verdict = str(row.get("verdict") or "").strip().lower()
        if verdict not in _VERDICTS:
            verdict = VERDICT_UNCERTAIN
        verdicts[item_id] = ReviewVerdict(
            verdict,
            str(row.get("reason") or "").strip(),
            answered=True,
            problems=_parse_problems(row.get("problems"), reason_lang) if verdict == VERDICT_NOT_EQUIVALENT else (),
        )
    return verdicts


def _parse_problems(rows, reason_lang: str = "zh") -> tuple[ReviewProblem, ...]:
    if not isinstance(rows, list):
        return ()
    problems: list[ReviewProblem] = []
    for row in rows[:8]:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("type") or "").strip()
        problem = ReviewProblem(
            kind=kind if kind in REVIEW_PROBLEM_TYPES else ("其他" if kind else ""),
            source=str(row.get("source") or "").strip(),
            suggestion=str(row.get("suggestion") or "").strip(),
            lang=str(reason_lang or "zh").split("-", 1)[0],
        )
        if problem.source or problem.suggestion:
            problems.append(problem)
    return tuple(problems)


@with_purpose("review")
def _review_batch(
    engine,
    batch: Sequence[ReviewItem],
    *,
    source_lang: str,
    target_lang: str,
    system_prompt: str,
    api_scheduler,
    should_stop,
    error_callback,
    context_label: str,
    reason_lang: str = "zh",
    document_note: str = "",
) -> dict[str, ReviewVerdict]:
    """一次请求复查一批；只返回模型答了的条目。出错返回空（调用方按拿不准处理）。"""
    payload = json.dumps(
        {
            "source_language": source_lang,
            "target_language": target_lang,
            **({"document_note": document_note} if document_note else {}),
            "items": [
                {
                    "id": item.id,
                    "source": item.source,
                    "translation": item.translation,
                    "rule_finding": item.problem,
                    **({"context": item.context} if item.context else {}),
                    **({"earlier_findings": list(item.history)} if item.history else {}),
                }
                for item in batch
            ],
        },
        ensure_ascii=False,
    )
    weight = _request_weight([payload], system_prompt)
    ids = {item.id for item in batch}
    for _attempt in range(_MAX_LIMIT_RETRIES + 1):
        if should_stop is not None and should_stop():
            return {}
        generation: int | None = None
        try:
            if api_scheduler is None:
                raw = engine.chat(system_prompt, payload)
            else:
                with api_scheduler.slot(
                    weight, category=API_REQUEST_CATEGORY_RECOVERY, should_stop=should_stop
                ) as lease:
                    generation = lease.generation
                    raw = engine.chat(system_prompt, payload)
            with parsing_answer():
                return _parse_verdicts(raw, ids, reason_lang)
        except ApiKeyTemporarilyUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - a review that fails means "unsure", never "accept"
            if isinstance(exc, ApiSchedulerAcquireCancelled) or (should_stop is not None and should_stop()):
                return {}
            if api_scheduler is not None and not _is_local(engine):
                decision = handle_api_concurrency_limit(
                    exc,
                    scheduler=api_scheduler,
                    request_generation=generation,
                    context_label=context_label,
                    error_callback=error_callback,
                    should_stop=should_stop,
                )
                if decision is not None:
                    continue
            logger.debug(f"{context_label}：复查请求失败原始错误：{exc!r}")
            if error_callback is not None:
                error_callback(
                    f"  → {context_label}：有 {len(batch)} 条未通过自动检查的译文复查没有完成，按原来的办法处理。"
                )
            return {}
    return {}


def review_translations(
    engine,
    items: Sequence[ReviewItem],
    *,
    source_lang: str,
    target_lang: str,
    api_scheduler=None,
    should_stop: Callable[[], bool] | None = None,
    error_callback: Callable[[str], None] | None = None,
    context_label: str = "复查",
    reason_lang: str = "zh",
    concurrency: int = 1,
    max_items: int = REVIEW_BATCH_MAX_ITEMS,
    max_chars: int = REVIEW_BATCH_MAX_CHARS,
    system_prompt: str | None = None,
    document_note: str = "",
) -> dict[str, ReviewVerdict]:
    """复查 ``items``，返回 ``{id: ReviewVerdict}``；每个 id 都有结果（拿不准也算一个结果）。

    ``system_prompt`` 给了就用它代替默认的复查提示词（返回格式须相同）。
    """
    items = [item for item in items if item.id]
    if not items:
        return {}
    unsure = {item.id: ReviewVerdict(VERDICT_UNCERTAIN, "") for item in items}
    if not engine_supports_chat(engine) or (should_stop is not None and should_stop()):
        return unsure
    prompt = system_prompt or build_review_prompt(reason_lang)

    def run(batch: Sequence[ReviewItem]) -> dict[str, ReviewVerdict]:
        return _review_batch(
            engine,
            batch,
            source_lang=source_lang,
            target_lang=target_lang,
            system_prompt=prompt,
            api_scheduler=api_scheduler,
            should_stop=should_stop,
            error_callback=error_callback,
            context_label=context_label,
            reason_lang=reason_lang,
            document_note=document_note,
        )

    def run_all(batches: list[list[ReviewItem]]) -> dict[str, ReviewVerdict]:
        found: dict[str, ReviewVerdict] = {}
        workers = 1 if _is_local(engine) else max(1, min(int(concurrency or 1), len(batches)))
        if workers == 1:
            for batch in batches:
                found.update(run(batch))
            return found
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for part in pool.map(carry_meter(run), batches):
                found.update(part)
        return found

    answered = run_all(build_review_batches(items, max_items=max_items, max_chars=max_chars))
    # 模型漏答的那几条单独再问一次；请求失败的那一批不重问（失败已经是「拿不准」）。
    missing = [item for item in items if item.id not in answered]
    if missing and len(missing) < len(items) and not (should_stop is not None and should_stop()):
        answered.update(run_all([[item] for item in missing]))
    unsure.update(answered)
    return unsure


# ── 带「万」「亿」的数 ────────────────────────────────────────────────────


class _CountingEngine:
    """只数发了几次请求，其余原样转手。"""

    _delegates_capabilities = True

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[None] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["inner"], name)

    def chat(self, system: str, user: str) -> str:
        self.calls.append(None)
        return self.inner.chat(system, user)


class AmountReview:
    """带「万」「亿」的数请模型核对大小（``core.translation_core.amounts``）。

    ``review({原文: 译文})`` → 模型答了对或不对的那几条；没问成的、答拿不准的不在结果里。
    """

    def __init__(
        self,
        engine: Any,
        *,
        source_lang: str,
        target_lang: str,
        api_scheduler: Any = None,
        should_stop: Callable[[], bool] | None = None,
        concurrency: int = 1,
        reason_lang: str = "zh",
    ) -> None:
        self._engine = _CountingEngine(engine)
        self._options: dict[str, Any] = {
            "source_lang": source_lang,
            "target_lang": target_lang,
            "api_scheduler": api_scheduler,
            "should_stop": should_stop,
            "concurrency": concurrency,
            "reason_lang": reason_lang,
        }
        self._prompt = amount_prompt(reason_lang)
        self._find: Callable[[str], list[str]] = amounts_in
        self._label = "「万」「亿」数值核对"

    def for_units(self) -> AmountReview:
        """同一个模型、同样的并发，改问带单位的数（``core.translation_core.kept_units``）；请求数另外计。"""
        twin = copy.copy(self)
        twin._engine = _CountingEngine(self._engine.inner)
        twin._prompt = unit_prompt(self._options["reason_lang"])
        twin._find = quantities_in
        twin._label = "工程单位核对"
        return twin

    @property
    def requests(self) -> int:
        return len(self._engine.calls)

    def __call__(self, pairs: Mapping[str, str]) -> dict[str, ReviewVerdict]:
        return self.check((source, source, translation) for source, translation in pairs.items())

    def check(self, rows: Iterable[tuple[str, str, str]]) -> dict[str, ReviewVerdict]:
        """``(键, 原文, 译文)`` 逐条核对，结果按键给出（图纸去掉控制码后，几段原文可能变成同一句）。"""
        keys: dict[str, str] = {}
        items: list[ReviewItem] = []
        for name, source, translation in rows:
            amounts = self._find(source)
            if amounts and translation:
                key = str(len(items) + 1)
                keys[key] = name
                items.append(ReviewItem(key, source, translation, "、".join(amounts)))
        if not items:
            return {}
        try:
            verdicts = review_translations(
                self._engine, items, system_prompt=self._prompt, context_label=self._label, **self._options
            )
        except ApiKeyTemporarilyUnavailableError as exc:
            # 译文已经拿到，只是没核对成：不为这一步停掉任务。
            logger.info(f"{self._label}没有做成，按原来的检查处理：{exc!r}")
            return {}
        return {
            keys[key]: verdict for key, verdict in verdicts.items()
            if verdict.answered and verdict.verdict != VERDICT_UNCERTAIN
        }


# ── 复查 + 重译 ───────────────────────────────────────────────────────────


def retranslation_hint(previous: str, reasons: str | Sequence[str], *, source: str = "") -> str:
    """接在翻译提示词后面：上一稿和复查历轮指出的问题（按先后）。

    上一稿是真正的译文时是「改稿」：在上一稿上只改指出的问题，其余不动——从头重译等于
    再抽一次奖，上一轮已经对了的地方也可能被改坏。上一稿就是原文（模型原样还回）时没有
    可改的，照旧要求完整翻译。
    """
    history = [reasons] if isinstance(reasons, str) else list(reasons)
    history = [str(item).strip() for item in history if str(item or "").strip()]
    revise = bool(previous) and not (source and is_kept_as_is(source, previous))
    if prompt_v2.on():
        return prompt_v2.with_revision("", history, previous=previous if revise else "")
    if revise:
        lines = [
            "",
            "",
            "【改稿要求】这一段上一稿的译文没有通过复查。请以上一稿为基础，只改正下面复查指出的问题，"
            "其余已经正确的部分保持原样；输出改好后的完整译文，不要输出说明。",
            f"上一稿译文：{previous}",
        ]
    else:
        lines = ["", "", "【重译要求】这一段上一次的译文复查没有通过，请重新完整翻译，改正下面指出的问题。"]
        if previous:
            lines.append(f"上一次的译文：{previous}")
    if len(history) == 1:
        lines.append(f"问题：{history[0]}")
    elif history:
        lines.append("复查意见（按先后，前面的意见也要继续满足）：")
        lines.extend(f"第 {index} 轮：{item}" for index, item in enumerate(history, 1))
    return "\n".join(lines)


def review_and_repair(
    failures: Sequence[RuleFailure],
    *,
    engine,
    rule_problem: Callable[[str, str], str],
    retranslate: Callable[[str, str, Sequence[str]], str | None] | None,
    max_rounds: int,
    source_lang: str,
    target_lang: str,
    api_scheduler=None,
    should_stop: Callable[[], bool] | None = None,
    error_callback: Callable[[str], None] | None = None,
    context_label: str = "复查",
    reason_lang: str = "zh",
    concurrency: int = 1,
    contexts: Mapping[str, str] | None = None,
    final_retranslate: Callable[[str, str, Sequence[str]], str | None] | None = None,
    document_note: str = "",
) -> dict[str, RepairOutcome]:
    """规则没过的条目：复查 → 采用 / 带着问题重译 / 按老办法。返回 ``{原文: RepairOutcome}``。

    ``final_retranslate`` 给了时，至少 2 轮重译里的最后一轮先交给它（换更强的模型，
    core.strong_retry）；它没交回译文就照旧用 ``retranslate``。

    ``contexts`` 是 ``{原文: 前后文}``（core/review_context），复查时随条目给模型看。

    ``rule_problem(原文, 译文)`` 是这一处用的规则（空串 = 通过）；``retranslate(原文,
    上一稿, 历轮意见)`` 返回新译文，失败时为 ``None``。历轮意见按先后排，最后一条是这一轮的
    （交给 ``retranslation_hint`` 做改稿）。重译最多 ``max_rounds`` 轮；重译稿没过规则时
    再复查一次（复查也看得到历轮意见），最后一稿复查仍不一致就按「仍不能用」交回。
    """
    outcomes: dict[str, RepairOutcome] = {}
    pending: dict[str, tuple[str, str]] = {}
    for failure in failures:
        if failure.source and failure.source not in pending:
            pending[failure.source] = (failure.translation, failure.problem)
    rounds = 0
    max_rounds = max(0, int(max_rounds or 0))
    #: 原样还回、复查判一致后先重译了一次的：{原文: 复查采用的理由}
    echo_retried: dict[str, str] = {}
    #: 每条历轮的复查意见（按先后）：重译时全部带上，复查时也给它看
    history: dict[str, list[str]] = {}
    while pending:
        sources = list(pending)
        ids = {source: str(index + 1) for index, source in enumerate(sources)}
        verdicts = review_translations(
            engine,
            [
                ReviewItem(
                    ids[s], s, pending[s][0], pending[s][1],
                    history=tuple(history.get(s, ())),
                    context=str((contexts or {}).get(s, "") or ""),
                )
                for s in sources
            ],
            source_lang=source_lang,
            target_lang=target_lang,
            api_scheduler=api_scheduler,
            should_stop=should_stop,
            error_callback=error_callback,
            context_label=context_label,
            reason_lang=reason_lang,
            concurrency=concurrency,
            document_note=document_note,
        )
        stopped = should_stop is not None and should_stop()
        redo: dict[str, tuple[str, str]] = {}
        for source in sources:
            translation, problem = pending[source]
            verdict = verdicts.get(ids[source], ReviewVerdict())
            if review_accepts(source, translation, verdict):
                if (source not in echo_retried and echo_needs_retry(source, translation)
                        and retranslate is not None and rounds < max_rounds and not stopped):
                    echo_retried[source] = accepted_reason(verdict)
                    redo[source] = (translation, ECHO_OBJECTION)
                    continue
                outcomes[source] = RepairOutcome(OUTCOME_ACCEPTED, translation, accepted_reason(verdict), rounds)
            elif verdict.not_equivalent and retranslate is not None and rounds < max_rounds and not stopped:
                redo[source] = (translation, verdict.objection or problem)
            else:
                outcomes[source] = RepairOutcome(
                    OUTCOME_REJECTED, translation, _rejection_reason(problem, verdict.objection), rounds,
                    draft=verdict.answered and _usable_draft(source, translation),
                )
        if not redo:
            break
        rounds += 1

        for source, (_previous, reason) in redo.items():
            if reason:
                history.setdefault(source, []).append(reason)

        final = final_retranslate is not None and is_final_round(rounds, max_rounds)

        def again(source: str) -> str | None:
            previous, reason = redo[source]
            if should_stop is not None and should_stop():
                return None
            reasons = list(history.get(source) or [reason])
            if final and final_retranslate is not None:
                value = final_retranslate(source, previous, reasons)
                if str(value or "").strip():
                    return value
                if should_stop is not None and should_stop():
                    return None
            return retranslate(source, previous, reasons)

        redo_sources = list(redo)
        workers = 1 if _is_local(engine) else max(1, min(int(concurrency or 1), len(redo_sources)))
        if workers == 1:
            new_values = [again(source) for source in redo_sources]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                new_values = list(pool.map(carry_meter(again), redo_sources))
        pending = {}
        for source, value in zip(redo_sources, new_values):
            previous, reason = redo[source]
            candidate = str(value or "").strip()
            if not candidate or hard_failure(candidate, source):
                # 上一稿复查判过「不一致」（所以才重译），这一版是复查看过的
                outcomes[source] = RepairOutcome(
                    OUTCOME_REJECTED, previous, reason, rounds, draft=_usable_draft(source, previous)
                )
                continue
            if is_kept_as_is(source, previous) and is_kept_as_is(source, candidate):
                # 翻译模型原样还回，复查说要译，翻译模型带着复查的理由重译还是原样还回（见模块说明）。
                kept = echo_retried.get(source) or kept_after_objection_reason(reason)
                outcomes[source] = RepairOutcome(OUTCOME_ACCEPTED, candidate, kept, rounds, overruled=source not in echo_retried)
                continue
            problem = rule_problem(source, candidate)
            if not problem:
                outcomes[source] = RepairOutcome(OUTCOME_FIXED, candidate, reason, rounds)
            else:
                pending[source] = (candidate, problem)
    return outcomes


def _usable_draft(source: str, translation: str) -> bool:
    """能当「最后一版」写进文件的：有字、没有乱码、不是原样还回的原文。"""
    return bool(str(translation or "").strip()) and not hard_failure(translation, source) and not is_kept_as_is(
        source, translation
    )


def _rejection_reason(problem: str, review_reason: str) -> str:
    """退回时报告里写什么：规则发现的问题，模型说了理由的再附上。"""
    problem, review_reason = str(problem or "").strip(), str(review_reason or "").strip()
    if problem and review_reason and review_reason != problem:
        return f"{problem}（复查：{review_reason}）"
    return problem or review_reason


def summarize_outcomes(outcomes: Mapping[str, RepairOutcome]) -> tuple[int, int, int]:
    """``(复查后采用, 重译后通过, 仍不能用)`` 的条数。"""
    accepted = sum(1 for o in outcomes.values() if o.status == OUTCOME_ACCEPTED)
    fixed = sum(1 for o in outcomes.values() if o.status == OUTCOME_FIXED)
    return accepted, fixed, len(outcomes) - accepted - fixed


_WS_RE = re.compile(r"\s+")
