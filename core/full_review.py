"""全文审校（翻译升级工作包 4，细则第九节）。

翻译、规则检查、复查改稿、统一用词都做完以后，把译文按「窗口」交给模型通读一遍：一次看
一小段（默认最多 10 条、原文加译文合计 3,000 折算字），连同前面 2 条定稿、后面 1 条原文、
这一段里的已定术语。模型只回需要改的条目：编号、问题类型、一句话理由、改好的整句译文。

管的是单看一条看不出来、放在一段里才看得出的问题：指代接错、和上文不连贯、这一段里用词
不一、漏句、多句、标题和正文说法不一、否定丢了、明显的错字和重复。相隔很远的前后不一致
不靠模型的记性，由翻译前定词、翻译后核对（全文层，已有）管。

改动要过把关（:func:`gate_change`）才采用：规则检查、数字串、行内标记、既定术语、长度、
行数、不是只改标点。没过的带着审校意见改一次稿，再过一遍把关；还不过就放弃，保留审校前的
译文（它本来就过了规则检查，所以最坏是「没变」，不是「变差」）。审校请求出错、超时、被停止，
那个窗口就跳过，译文照旧。

本模块只认翻译单元、类型标签和块，不出现文件格式的名字，不引用任何执行器（细则 14.3 第 9 条）。
"""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from loguru import logger

from core import prompt_v2
from core.call_ledger import folded_length, parsing_answer, with_purpose
from core.prompt_cache import carry_meter
from translator_adapter import labels

#: 窗口的起步大小（细则 9.3【初始值】，E4 校准）
WINDOW_MAX_ITEMS = 10
WINDOW_MAX_CHARS = 3000
#: 只读的上文、下文
BEFORE_ITEMS = 2
BEFORE_CHARS = 200
AFTER_CHARS = 120
#: 表格里的格子、表单标签：短于这个折算字数的不进窗口（短标签由全文层管）
TABLE_MIN_CHARS = 12
#: 一个窗口里超过这个比例的条被要求改，多半是审校没看明白（9.5「防止审校乱改」）
WINDOW_CHANGE_RATIO = 0.3
#: 整个任务里审校改动超过这个比例，报告提醒抽查
TASK_CHANGE_RATIO = 0.2
#: 改动后折算字数在改前的这个倍数范围内
LENGTH_RATIO = (0.5, 2.0)
#: 很短的文档不审（9.9）
MIN_UNITS = 3
MIN_CHARS = 200
_MAX_LIMIT_RETRIES = 6
#: 一个窗口没审成（读超时、服务端出错、答案读不出）隔多少秒再问，
#: 几项就是最多再问几次。限流不算在内（``_ask_window`` 里按共享退避重发）。
WINDOW_RETRY_DELAYS: tuple[float, ...] = (5.0, 15.0)

#: 问题类型：只采用窗口层该管的这几种（9.5）。其余类型的意见不采用。
CHANGE_KINDS = ("指代", "连贯", "用词不一", "漏译", "多译", "标题与正文", "否定", "错字重复")
_KIND_ALIASES = {
    "指代接错": "指代", "不连贯": "连贯", "与上文不连贯": "连贯", "用词不一致": "用词不一", "术语不一": "用词不一",
    "术语不一致": "用词不一", "漏句": "漏译", "漏翻": "漏译", "多句": "多译", "多写": "多译", "标题正文不一": "标题与正文",
    "标题与正文不一致": "标题与正文", "否定丢失": "否定", "错字": "错字重复", "重复": "错字重复",
}

_TABLE_KINDS = frozenset({labels.TABLE_CELL, labels.TABLE_HEADER, labels.FORM_LABEL})
_DIGITS_RE = re.compile(r"\d+")
_MARK_RE = re.compile(r"<\s*/?\s*[gx]\s*\d+\s*/?\s*>|\{\d+\}|⟦[^⟧]*⟧", re.IGNORECASE)
_REASON_LANGUAGES = {"zh": "简体中文", "en": "English", "fr": "français"}

#: 结果里每条建议的去向
ADOPTED = "adopted"  # 直接采用
REVISED = "revised"  # 把关没过，改稿后采用
REJECTED = "rejected"  # 没采用，保留审校前的译文


@dataclass(frozen=True)
class ReviewUnit:
    """要审的一条：按原文在文档里第一次出现的先后给。"""

    id: str
    source: str
    translation: str
    block: tuple = ()
    parent: tuple = ()
    kind: str = labels.PARAGRAPH
    #: 位置（标题路径、表名）
    place: str = ""
    #: 表头、行标题（只读的说明）
    header: str = ""
    #: 全文出现几次（只翻一次、处处相同；改一处等于改所有位置）
    occurrences: int = 1
    #: False：只给模型看，不许改（记忆库里定的译法、原样保留的条）
    editable: bool = True
    #: 这一条里出现的既定术语 (原文, 译法)：改动后既定译法不能不见
    terms: tuple[tuple[str, str], ...] = ()
    #: 一份文档混着几种语言时，这一条的源语言
    source_lang: str = ""


@dataclass(frozen=True)
class WindowSize:
    max_items: int = WINDOW_MAX_ITEMS
    max_chars: int = WINDOW_MAX_CHARS
    #: E4「整章不切」：一个块一个窗口，不看上限
    whole_block: bool = False

    @property
    def long_limit(self) -> int:
        """单条比这还长的不审（翻译阶段的拆块不在这一层）。"""
        return max(6000, 2 * self.max_chars)

    def label(self) -> str:
        return "whole" if self.whole_block else f"{self.max_items}x{self.max_chars}"


@dataclass
class Window:
    units: list[ReviewUnit]
    before: list[ReviewUnit] = field(default_factory=list)
    after: ReviewUnit | None = None

    def size(self) -> int:
        return sum(_unit_size(unit) for unit in self.units)


@dataclass(frozen=True)
class Suggestion:
    """模型提的一条改动。``position`` 是它在窗口里的位置：start / middle / end（E4 用）。"""

    id: str
    kind: str
    reason: str
    translation: str
    position: str = ""


@dataclass(frozen=True)
class ChangeOutcome:
    id: str
    kind: str
    reason: str
    previous: str
    translation: str  # 采用时是新译文；没采用时是模型的建议
    status: str
    problem: str = ""  # 没采用的原因

    @property
    def adopted(self) -> bool:
        return self.status in {ADOPTED, REVISED}


@dataclass
class FullReviewResult:
    windows: int = 0
    reviewed: int = 0
    failed: int = 0
    #: 改动太多、对半切开后还是太多，整个丢掉的窗口
    dropped: int = 0
    split: int = 0
    units: int = 0
    skipped_long: int = 0
    stopped: bool = False
    #: 不审的原因（很短的文档、没有可审的条、模型没过小测验……）
    skipped_reason: str = ""
    outcomes: list[ChangeOutcome] = field(default_factory=list)
    #: 进入把关的建议（被「改动过多」丢掉的窗口不在其中）
    suggestions: list[Suggestion] = field(default_factory=list)
    #: 条的 id → 原文
    sources: dict[str, str] = field(default_factory=dict)
    #: 模型第一次看每个窗口时提的全部建议（切开、丢掉之前；E4 量查出率和误改率用）
    raw: list[Suggestion] = field(default_factory=list)

    @property
    def adopted(self) -> dict[str, ChangeOutcome]:
        return {o.id: o for o in self.outcomes if o.adopted}

    def adopted_by_source(self) -> dict[str, ChangeOutcome]:
        """{原文: 采用的改动}"""
        return {self.sources[o.id]: o for o in self.outcomes if o.adopted and o.id in self.sources}

    @property
    def rejected(self) -> list[ChangeOutcome]:
        return [o for o in self.outcomes if not o.adopted]

    @property
    def change_ratio(self) -> float:
        return len(self.adopted) / self.units if self.units else 0.0

    @property
    def too_many_changes(self) -> bool:
        return self.units >= 10 and self.change_ratio > TASK_CHANGE_RATIO

    def summary(self) -> dict:
        """过程记录用，不含文字。"""
        return {
            "windows": self.windows,
            "reviewed": self.reviewed,
            "failed": self.failed,
            "dropped": self.dropped,
            "split": self.split,
            "units": self.units,
            "skipped_long": self.skipped_long,
            "suggested": len(self.suggestions),
            "adopted": len(self.adopted),
            "rejected": len(self.rejected),
            "stopped": self.stopped,
            "skipped_reason": self.skipped_reason,
            "kinds": dict(Counter(o.kind for o in self.outcomes if o.adopted)),
        }


# ── 切窗口 ────────────────────────────────────────────────────────────────


def _unit_size(unit: ReviewUnit) -> int:
    return folded_length(unit.source) + folded_length(unit.translation)


def reviewable(unit: ReviewUnit) -> bool:
    """进不进窗口：有原文、有译文；表格里的短格子不进（全文层管）。"""
    if not str(unit.source or "").strip() or not str(unit.translation or "").strip():
        return False
    return not (unit.kind in _TABLE_KINDS and folded_length(unit.source.strip()) < TABLE_MIN_CHARS)


def _related(a: ReviewUnit, b: ReviewUnit) -> bool:
    """两个块能不能并进同一个窗口：同一上级，或者一个是另一个的上级（不跨上级标题）。"""
    if a.block == b.block:
        return True
    return a.parent == b.parent or a.block == b.parent or b.block == a.parent


def _sections(units: Sequence[ReviewUnit]) -> list[list[ReviewUnit]]:
    out: list[list[ReviewUnit]] = []
    for unit in units:
        if out and out[-1][-1].block == unit.block:
            out[-1].append(unit)
        else:
            out.append([unit])
    return out


def build_windows(units: Sequence[ReviewUnit], size: WindowSize = WindowSize()) -> tuple[list[Window], int]:
    """按先后切窗口（细则 9.3）。返回 (窗口, 太长没审的条数)。

    - 一个块放得下就整块一个窗口；放不下在条与条之间切成连续的几个。
    - 很短的块（不到 3 条）和同一上级下相邻的块并在一起，直到凑满或碰到上级的边界。
    - 单独一条就超过上限的自成一个窗口；超过 ``long_limit`` 的不审。
    - 每个窗口带紧挨在前面的 2 条（只读）和后面 1 条原文。
    """
    sequence = [unit for unit in units if reviewable(unit)]
    long_skipped = 0
    max_items = 10**9 if size.whole_block else max(1, int(size.max_items))
    max_chars = 10**12 if size.whole_block else max(1, int(size.max_chars))
    groups: list[list[ReviewUnit]] = []
    current: list[ReviewUnit] = []
    current_chars = 0

    def flush() -> None:
        nonlocal current, current_chars
        if current:
            groups.append(current)
        current, current_chars = [], 0

    for section in _sections(sequence):
        section_chars = sum(_unit_size(u) for u in section)
        fits = len(current) + len(section) <= max_items and current_chars + section_chars <= max_chars
        if current and fits and _related(current[-1], section[0]) and (len(current) < 3 or len(section) < 3):
            current.extend(section)
            current_chars += section_chars
            continue
        flush()
        for unit in section:
            unit_chars = _unit_size(unit)
            if unit_chars > size.long_limit and not size.whole_block:
                flush()
                long_skipped += 1
                continue
            if unit_chars >= max_chars:
                flush()
                groups.append([unit])
                continue
            if current and (len(current) >= max_items or current_chars + unit_chars > max_chars):
                flush()
            current.append(unit)
            current_chars += unit_chars
        if size.whole_block or len(section) >= 3:
            flush()
    flush()

    index = {unit.id: i for i, unit in enumerate(sequence)}
    windows = [_with_context(group, sequence, index) for group in groups]
    return windows, long_skipped


def _with_context(group: list[ReviewUnit], sequence: list[ReviewUnit], index: Mapping[str, int]) -> Window:
    first, last = index[group[0].id], index[group[-1].id]
    before = sequence[max(0, first - BEFORE_ITEMS):first]
    after = sequence[last + 1] if last + 1 < len(sequence) else None
    return Window(list(group), list(before), after)


def split_window(window: Window, sequence_of: Callable[[], list[ReviewUnit]] | None = None) -> list[Window]:
    """对半切开。后一半的上文是前一半的最后 2 条，前一半的下文是后一半的第一条。"""
    units = window.units
    if len(units) < 2:
        return [window]
    middle = len(units) // 2
    head, tail = units[:middle], units[middle:]
    return [
        Window(head, list(window.before), tail[0]),
        Window(tail, head[-BEFORE_ITEMS:], window.after),
    ]


# ── 提示词和请求 ──────────────────────────────────────────────────────────


def build_prompt(reason_lang: str = "zh") -> str:
    reason_language = _REASON_LANGUAGES.get(str(reason_lang or "zh").split("-", 1)[0], "简体中文")
    return prompt_v2.review_prompt(
        "你是严谨的译审，负责通读一段已经翻译好的文档，找出只有把前后几句放在一起读才看得出的问题。"
        "items 是按原文先后排的几条原文和译文；before 是紧挨在前面、已经定稿的几条，after 是紧挨在后面的一条原文，"
        "这两部分只供理解，不要审，也不要改。terms 是本文档已经定下的术语译法，必须照用。\n"
        "逐条对照原文和上下文核对下面几类问题：\n"
        "1. 指代：代词、「其」「该」「上述」、法文的 il/elle/celui-ci 等指的对象，译文是否和原文指的是同一个；\n"
        "2. 连贯：和上文接不上、前后矛盾、逻辑关系（因为、但是、除非）译反或丢了；\n"
        "3. 用词不一：这一段里同一个原文词、同一个名称，译法前后不一致；或者没有照用 terms 里的译法；\n"
        "4. 漏译：原文的一句话或一部分在译文里没有了；\n"
        "5. 多译：译文多出原文没有的一句话或内容（包括把前后条的内容写进了这一条）；\n"
        "6. 标题与正文：标题和它下面正文对同一件事的说法不一致；\n"
        "7. 否定：不、无、禁止、除外、not、ne…pas 等在译文里丢了或多了；\n"
        "8. 错字重复：明显的错字、同一个词多写一遍。\n"
        "规则：\n"
        "- 只列真正有问题、需要改的条目；没有问题的不要列。拿不准就不改。\n"
        "- 不要为了文字更好看去润色；不要改数字、编号、单位、标点格式；行内标记（如 <g1>、</g1>、<x2/>）原样保留在原处。\n"
        "- 有 \"readonly\": true 的条目只读：可以用来发现别的条目的问题，但不要改它。\n"
        "- 有 \"occurs\" 的条目在全文出现了好几次，各处共用一个译文，改动后的译文要放在每一处都成立。\n"
        "- translation 写改好后的整句完整译文（不是片段，不要加说明），其余部分保持原样，只改有问题的地方。\n"
        "- 原文有几行，译文也保持几行。\n"
        f"- type 取 {'、'.join(CHANGE_KINDS)} 之一；reason 用{reason_language}写一句话，说清楚错在哪里。\n"
        "只输出一个 JSON 对象，不要输出 markdown 或其他文字。格式："
        '{"changes":[{"id":"3","type":"指代","reason":"一句话","translation":"改好的整句译文"}]}；'
        '没有要改的输出 {"changes":[]}。'
    )


def _clip(text: str, limit: int) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if folded_length(value) <= limit:
        return value
    out = ""
    for char in value:
        if folded_length(out + char) > limit:
            break
        out += char
    return out.rstrip() + "…"


def window_payload(
    window: Window,
    *,
    source_lang: str,
    target_lang: str,
    document_note: str = "",
) -> tuple[str, dict[str, ReviewUnit]]:
    """请求正文和 {窗口里的编号: 条}。编号从 1 起，只在这个窗口里用。"""
    ids: dict[str, ReviewUnit] = {}
    items = []
    terms: dict[str, str] = {}
    langs = {unit.source_lang for unit in window.units if unit.source_lang}
    for number, unit in enumerate(window.units, 1):
        key = str(number)
        ids[key] = unit
        item: dict = {"id": key, "source": unit.source, "translation": unit.translation}
        if unit.place:
            item["place"] = _clip(unit.place, 60)
        if unit.header:
            item["header"] = _clip(unit.header, 60)
        if unit.kind in (labels.HEADING, labels.TITLE):
            item["type"] = "标题"
        if unit.occurrences > 1:
            item["occurs"] = unit.occurrences
        if not unit.editable:
            item["readonly"] = True
        if len(langs) > 1 and unit.source_lang:
            item["source_language"] = unit.source_lang
        items.append(item)
        for term_source, term_target in unit.terms:
            terms.setdefault(term_source, term_target)
    payload: dict = {"source_language": source_lang, "target_language": target_lang}
    if document_note:
        payload["document_note"] = document_note
    if terms:
        payload["terms"] = [{"source": s, "translation": t} for s, t in list(terms.items())[:40]]
    if window.before:
        payload["before"] = [
            {"source": _clip(u.source, BEFORE_CHARS), "translation": _clip(u.translation, BEFORE_CHARS)}
            for u in window.before
        ]
    payload["items"] = items
    if window.after is not None:
        payload["after"] = {"source": _clip(window.after.source, AFTER_CHARS)}
    return json.dumps(payload, ensure_ascii=False), ids


def _normalize_kind(value: object) -> str:
    kind = str(value or "").strip()
    kind = _KIND_ALIASES.get(kind, kind)
    return kind if kind in CHANGE_KINDS else ""


def parse_changes(raw: str, ids: Mapping[str, ReviewUnit]) -> list[tuple[str, str, str, str]]:
    """[(窗口编号, 类型, 理由, 译文)]。编号不在窗口里的、只读的、没给译文的丢掉；类型不认识的类型记空。"""
    from engines.base_engine import strip_markdown_json

    payload = json.loads(strip_markdown_json(raw))
    rows = payload.get("changes") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("审校回答里没有 changes")  # noqa: TRY004 - a bad answer, not a bad argument
    out: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = str(row.get("id", "")).strip()
        unit = ids.get(key)
        translation = str(row.get("translation") or "").strip()
        if unit is None or key in seen or not translation:
            continue
        seen.add(key)
        if not unit.editable:
            continue
        out.append((key, _normalize_kind(row.get("type")), str(row.get("reason") or "").strip(), translation))
    return out


def _retryable(exc: BaseException) -> bool:
    text = repr(exc)
    return "429" in text or "Too Many Requests" in text or "timeout" in text.lower()


def _pause(seconds: float, stopped: Callable[[], bool]) -> bool:
    """歇 ``seconds`` 秒，期间被停止就提前返回 True。"""
    deadline = time.monotonic() + seconds
    while True:
        if stopped():
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(0.5, left))


def _is_local(engine) -> bool:
    return str(getattr(engine, "engine_name", "") or "").startswith(("ollama/", "local_openai/"))


def _ask_window(
    engine,
    window: Window,
    *,
    system_prompt: str,
    source_lang: str,
    target_lang: str,
    document_note: str = "",
    api_scheduler=None,
    should_stop: Callable[[], bool] | None = None,
    context_label: str = "全文审校",
) -> list[Suggestion] | None:
    """审一个窗口。返回模型提的改动（编号换回条的 id）；请求失败、被停止返回 ``None``。"""
    from core.api_concurrency_control import (
        ApiKeyTemporarilyUnavailableError,
        handle_api_concurrency_limit,
    )
    from core.api_scheduler import (
        API_REQUEST_CATEGORY_RECOVERY,
        ApiSchedulerAcquireCancelled,
    )
    from core.word_batching import estimate_api_request_weight

    payload, ids = window_payload(window, source_lang=source_lang, target_lang=target_lang, document_note=document_note)
    weight = estimate_api_request_weight([payload], system_prompt)
    for _attempt in range(_MAX_LIMIT_RETRIES + 1):
        if should_stop is not None and should_stop():
            return None
        generation: int | None = None
        try:
            if api_scheduler is None:
                raw = engine.chat(system_prompt, payload)
            else:
                with api_scheduler.slot(
                    weight, category=API_REQUEST_CATEGORY_RECOVERY, should_stop=should_stop
                ) as lease:
                    generation = getattr(lease, "generation", None)
                    raw = engine.chat(system_prompt, payload)
            with parsing_answer():
                rows = parse_changes(raw, ids)
            break
        except ApiKeyTemporarilyUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed review leaves the translations as they are
            if isinstance(exc, ApiSchedulerAcquireCancelled) or (should_stop is not None and should_stop()):
                return None
            if api_scheduler is None and _attempt < 3 and _retryable(exc):
                # 没有调度器（实验脚本直接调用）时，限流和超时自己退避重试；应用里由调度器管。
                time.sleep(4 * (2**_attempt))
                continue
            if api_scheduler is not None and not _is_local(engine):
                decision = handle_api_concurrency_limit(
                    exc,
                    scheduler=api_scheduler,
                    request_generation=generation,
                    context_label=context_label,
                    error_callback=None,
                    should_stop=should_stop,
                )
                if decision is not None:
                    continue
            logger.info(f"{context_label}：一个窗口审校失败，保持原译文：{exc!r}")
            return None
    else:
        return None
    count = len(window.units)
    out = []
    for key, kind, reason, translation in rows:
        index = int(key) - 1
        third = count / 3
        position = "start" if index < third else ("end" if index >= count - third else "middle")
        out.append(Suggestion(ids[key].id, kind, reason, translation, position))
    return out


# ── 把关 ──────────────────────────────────────────────────────────────────


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text or "")).casefold()).strip()


def _letters(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", str(text or "")).casefold() if ch.isalnum())


def _lines(text: str) -> int:
    return len([line for line in str(text or "").split("\n") if line.strip()])


#: 审一个窗口（账本里记「全文审校」）；小测验用 ``quiz_ask_window``（记「审校小测验」）。
ask_window = with_purpose("full_review")(_ask_window)
quiz_ask_window = with_purpose("review_quiz")(_ask_window)


def gate_change(
    unit: ReviewUnit,
    candidate: str,
    *,
    rule_problem: Callable[[str, str], str] | None = None,
) -> str:
    """一条改动能不能采用（细则 9.5 把关六条，加上行数）。返回不能采用的原因，空串 = 能。"""
    previous = str(unit.translation or "")
    candidate = str(candidate or "").strip()
    if not candidate:
        return "建议的译文为空"
    if _letters(candidate) == _letters(previous):
        return "只改了标点或空格"
    if Counter(_DIGITS_RE.findall(_MARK_RE.sub(" ", candidate))) != Counter(
        _DIGITS_RE.findall(_MARK_RE.sub(" ", previous))
    ):
        return "数字和改前不一致"
    if Counter(m.group(0).replace(" ", "").lower() for m in _MARK_RE.finditer(candidate)) != Counter(
        m.group(0).replace(" ", "").lower() for m in _MARK_RE.finditer(previous)
    ):
        return "行内标记和改前不一致"
    folded_candidate, folded_previous = _fold(candidate), _fold(previous)
    for term_source, term_target in unit.terms:
        target = _fold(term_target)
        if target and target in folded_previous and target not in folded_candidate:
            return f"既定术语「{term_source}」的译法「{term_target}」不见了"
    before, after = folded_length(previous), folded_length(candidate)
    if before and not (LENGTH_RATIO[0] * before <= after <= LENGTH_RATIO[1] * before):
        return "长度和改前相差太多"
    if _lines(candidate) != _lines(previous):
        return "行数和改前不一致"
    if rule_problem is not None:
        problem = str(rule_problem(unit.source, candidate) or "").strip()
        if problem and problem != str(rule_problem(unit.source, previous) or "").strip():
            return problem
    return ""


# ── 整个任务 ──────────────────────────────────────────────────────────────


def too_short(units: Sequence[ReviewUnit]) -> bool:
    usable = [u for u in units if reviewable(u)]
    return len(usable) < MIN_UNITS or sum(folded_length(u.source) for u in usable) < MIN_CHARS


def _too_many(suggestions: Sequence[Suggestion], window: Window) -> bool:
    editable = sum(1 for unit in window.units if unit.editable)
    return len(suggestions) > max(1.0, WINDOW_CHANGE_RATIO * editable)


def run_full_review(
    units: Sequence[ReviewUnit],
    *,
    engine,
    source_lang: str,
    target_lang: str,
    document_note: str = "",
    size: WindowSize = WindowSize(),
    rule_problem: Callable[[str, str], str] | None = None,
    revise: Callable[[ReviewUnit, str], str | None] | None = None,
    normalize: Callable[[str], str] | None = None,
    api_scheduler=None,
    should_stop: Callable[[], bool] | None = None,
    concurrency: int = 1,
    reason_lang: str = "zh",
    on_progress: Callable[[int, int], None] | None = None,
    min_size: bool = True,
) -> FullReviewResult:
    """审校整份文档。``units`` 按先后给；返回每条建议的去向（采用的在 ``result.adopted``）。

    ``revise(条, 审校意见)`` 把关没过时改一次稿，返回新译文；``normalize`` 是写进文件前对译文
    做的同一道整理（繁体中文改漏出来的简体字等）。``min_size`` 关掉「很短的文档不审」（E4 用）。
    """
    result = FullReviewResult()
    if min_size and too_short(units):
        result.skipped_reason = "too_short"
        return result
    windows, result.skipped_long = build_windows(units, size)
    result.windows = len(windows)
    result.units = sum(1 for w in windows for u in w.units if u.editable)
    if not windows:
        result.skipped_reason = "nothing_to_review"
        return result
    prompt = build_prompt(reason_lang)
    lock = threading.Lock()
    done = 0

    delays = WINDOW_RETRY_DELAYS

    def stopped() -> bool:
        return should_stop is not None and should_stop()

    def ask(window: Window) -> list[Suggestion] | None:
        for delay in (0.0, *delays):
            if delay:
                if _pause(delay, stopped):
                    return None
                logger.info(f"全文审校：一个窗口没审成，{delay:g} 秒后再问一次")
            found = ask_window(
                engine,
                window,
                system_prompt=prompt,
                source_lang=source_lang,
                target_lang=target_lang,
                document_note=document_note,
                api_scheduler=api_scheduler,
                should_stop=should_stop,
            )
            if found is not None or stopped():
                return found
        return None

    def review(window: Window) -> tuple[list[Suggestion] | None, int, int, list[Suggestion]]:
        """(建议, 切开次数, 丢掉的窗口数, 第一次的建议)；超过三成的对半切开各审一次，还是这样就丢掉。"""
        nonlocal done
        found = ask(window)
        first = list(found or [])
        split = dropped = 0
        if found is not None and _too_many(found, window) and len(window.units) >= 2:
            split = 1
            found = []
            for half in split_window(window):
                part = ask(half)
                if part is None:
                    continue
                if _too_many(part, half):
                    dropped += 1
                    logger.info(f"全文审校：一个窗口改动过多（{len(part)}/{len(half.units)}），放弃这个窗口的改动")
                    continue
                found.extend(part)
        elif found is not None and _too_many(found, window):
            dropped = 1
            found = []
        with lock:
            done += 1
            if on_progress is not None:
                on_progress(done, len(windows))
        return found, split, dropped, first

    workers = 1 if _is_local(engine) else max(1, min(int(concurrency or 1), len(windows)))
    if workers == 1:
        answers = [review(window) for window in windows]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            answers = list(pool.map(carry_meter(review), windows))

    by_id = {unit.id: unit for window in windows for unit in window.units}
    result.sources = {unit_id: unit.source for unit_id, unit in by_id.items()}
    suggestions: list[Suggestion] = []
    for found, split, dropped, first in answers:
        result.raw.extend(first)
        result.split += split
        result.dropped += dropped
        if found is None:
            result.failed += 1
            continue
        result.reviewed += 1
        suggestions.extend(found)
    result.suggestions = suggestions
    result.stopped = should_stop is not None and should_stop()

    def settle(suggestion: Suggestion) -> ChangeOutcome:
        unit = by_id[suggestion.id]
        candidate = suggestion.translation
        if normalize is not None:
            candidate = str(normalize(candidate) or "").strip()
        if not suggestion.kind:
            return ChangeOutcome(unit.id, "", suggestion.reason, unit.translation, candidate, REJECTED, "问题类型不归审校管")
        problem = gate_change(unit, candidate, rule_problem=rule_problem)
        if not problem:
            return ChangeOutcome(unit.id, suggestion.kind, suggestion.reason, unit.translation, candidate, ADOPTED)
        if problem == "只改了标点或空格" or revise is None or (should_stop is not None and should_stop()):
            return ChangeOutcome(unit.id, suggestion.kind, suggestion.reason, unit.translation, candidate, REJECTED, problem)
        try:
            revised = revise(unit, suggestion.reason or suggestion.kind)
        except Exception as exc:  # noqa: BLE001 - a failed revision keeps the reviewed translation
            logger.info(f"全文审校：改稿失败，保持原译文：{exc!r}")
            revised = None
        revised = str(revised or "").strip()
        if revised and normalize is not None:
            revised = str(normalize(revised) or "").strip()
        second = gate_change(unit, revised, rule_problem=rule_problem) if revised else "改稿没有结果"
        if not second:
            return ChangeOutcome(unit.id, suggestion.kind, suggestion.reason, unit.translation, revised, REVISED)
        return ChangeOutcome(unit.id, suggestion.kind, suggestion.reason, unit.translation, candidate, REJECTED, problem)

    if suggestions:
        if workers == 1 or revise is None:
            result.outcomes = [settle(s) for s in suggestions]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                result.outcomes = list(pool.map(carry_meter(settle), suggestions))
    logger.info(f"[全文审校] {result.summary()}")
    return result


def make_reviser(
    engine,
    *,
    system_prompt: str,
    source_lang: str,
    target_lang: str,
) -> Callable[[ReviewUnit, str], str | None]:
    """默认的改稿：带着审校意见请翻译模型在原译文上只改指出的问题（core.translation_review 的改稿方式）。"""
    from core.translation_review import retranslation_hint

    @with_purpose("revise")
    def revise(unit: ReviewUnit, reason: str) -> str | None:
        prompt = system_prompt + retranslation_hint(unit.translation, [f"全文审校：{reason}"], source=unit.source)
        result = engine.translate_batch([unit.source], target_lang, prompt, source_lang=source_lang)
        if isinstance(result, Mapping):
            value = result.get(unit.source)
        elif isinstance(result, Sequence) and not isinstance(result, str) and result:
            value = result[0]
        else:
            value = None
        return str(value or "").strip() or None

    return revise
