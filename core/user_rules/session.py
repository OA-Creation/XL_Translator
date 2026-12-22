"""一次任务里怎么用「我的规则」（细则 10.8 第一、四、五条）。

任务开始时取定规则（之后改规则不影响已经开始的任务），只留适用范围满足的、启用着的规则。
翻译主函数（``core.engine_dispatcher.translate_texts``，各格式都经过它）在四处调这里：

- 送翻译前：「保留原文」命中的整段不送，原样交回；
- 每批送出时（``RuleEngine`` 包住引擎）：「保护片段」遮成 ⟦R1⟧ 再发、译后换回，没原样回来的
  这一条当作没译出，交给原有的单条重发；「附加要求」命中的这一批，提示词后面多一句；
- 规则检查时：「核对」不符合的和官方检查一样交模型复查、重译，仍不行的保留原文、标需复核；
  「免于复核」命中的不因指定的那几项检查标需复核；
- 全部定稿后：受保护片段再核对一遍（复查重译可能改动过），不在的保留原文、标需复核。

出错隔离：每条规则累计用时有上限，超时或出错的在这次任务里停用、记一行日志，翻译照常跑完。
用户规则不许让一次翻译失败。
"""

from __future__ import annotations

import contextvars
import dataclasses
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from core.user_rules import store
from core.user_rules.active import ACTIVE_RULES, kept_by_user_rules  # noqa: F401 - 对外仍从这里取
from core.user_rules.model import (
    EXEMPT_NUMBERS,
    EXEMPT_RESIDUAL,
    EXEMPT_SAME,
    EXPECT_ABSENT,
    KIND_CHECK,
    KIND_EXEMPT,
    KIND_KEEP,
    KIND_PRIORITY,
    KIND_PROTECT,
    KIND_REQUIRE,
    MODE_CONTAINS,
    MODE_EQUALS,
    MODE_PATTERN,
    MODE_REGEX,
    Pack,
    Rule,
    RuleError,
    compile_match,
)

#: 一条规则在一次任务里最多用多少秒（累计）。超了就停用这一条。
RULE_TIME_BUDGET = 3.0
#: 遮只供参考的文字（前后文、文档说明、预检样本、改稿提示）另有一份同样长的上限，按本线程的
#: 处理器时间算（多线程互相等的时间不算）。用完只是不再附这些文字，翻译请求的保护不受影响。
AUX_TIME_BUDGET = 3.0
#: 上面这些文字遮好的结果记住多少（按字数加每条的固定开销粗算），超了先丢最久没用的。
AUX_CACHE_SIZE = 32_000_000
_AUX_ENTRY_OVERHEAD = 200
#: 太长的文字只看前面这么多字（防止一段很长的文字拖慢正则）。
MAX_SCAN_CHARS = 20000

#: 受保护片段的占位写法。和格式自己的 ⟦n⟧ 分开（R2.3），互不干扰。
TOKEN_FORMAT = "⟦R{0}⟧"
TOKEN_RE = re.compile(r"⟦R(\d+)⟧")
#: 文字里已经有遮盖标记（本模块的 ⟦R1⟧ 或格式层的 ⟦1⟧）：不是原文，从它认不全受保护的值
_PREMASKED_RE = re.compile(r"⟦R?\d+⟧")

#: 官方检查的问题代码 → 免于复核里的哪一项（core.translation_filter.validate_translation）。
ISSUE_EXEMPT: dict[str, str] = {
    "same_as_source": EXEMPT_SAME,
    "source_non_chinese_only": EXEMPT_SAME,
    "residual_chinese_blocking": EXEMPT_RESIDUAL,
    "residual_chinese_light": EXEMPT_RESIDUAL,
    "residual_cn_date_unit": EXEMPT_RESIDUAL,
    "missing_target_chinese": EXEMPT_RESIDUAL,
    "missing_number": EXEMPT_NUMBERS,
    "weak_ocr_number": EXEMPT_NUMBERS,
}

#: 重译时受保护片段换了先后：可能是正常调语序，也可能是两个名字写反，程序分不清，交给人看。
REASON_REORDERED = "受保护片段的先后顺序和原文不同，请核对有没有互换（例如付款方和收款方）"

PROTECT_HINT = "文本中形如 ⟦R1⟧ 的标记是必须原样保留的片段，请把标记原样留在译文中对应的位置，不要翻译、删除或改动。"

KEEP_LIST_HINT = "下列片段必须原样保留在译文中，不要翻译、删除或改动：{0}"
MAX_LISTED_FRAGMENTS = 20

REASON_PROTECT = "受保护片段未原样保留（我的规则「{0}」）"
REASON_CHECK = "译文不符合规则「{0}」"
#: 「我的规则」没过时给官方检查结果用的问题代码（Word 的复查重译按它走）。
USER_RULE_ISSUE = "user_rule"

_current = ACTIVE_RULES

#: 一段文字里要遮的片段：(起, 止, 命中的规则)。
_Spans = list[tuple[int, int, "_Live"]]


@dataclass
class _Live:
    rule: Rule
    pack: str
    pattern: re.Pattern[str]
    expect: re.Pattern[str] | None = None
    hits: int = 0
    seconds: float = 0.0
    disabled: str = ""
    #: 最终保留原文、标需复核的条数（保护片段没回来、核对复查后仍不符合）。
    flagged: int = 0
    #: 核对：已经计过命中的原文（复查前后会核对好几次，命中只按原文计一次）。
    seen: set[str] = field(default_factory=set)
    #: 只供参考的文字单独计时；``aux_off`` 之后这类文字不再送出（和 ``disabled`` 互不影响）。
    aux_seconds: float = 0.0
    aux_off: bool = False


@dataclass
class RuleSession:
    """一次任务的规则快照和命中计数。线程安全（分批是并发的）。"""

    rules: list[_Live] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    #: 「保留原文」整段交回的原文：各格式的「原样退回」检查据此不标需复核。
    kept: set[str] = field(default_factory=set)
    #: 「免于复核」放行「译文与原文相同」的原文。
    echo_ok: set[str] = field(default_factory=set)
    #: 最终保留原文、标需复核的原文 → 原因。
    flagged: dict[str, str] = field(default_factory=dict)
    #: 自己做复查重译的格式（Word）：最近一稿没过的原文 → 没过的规则；后来过了就删掉。
    pending: dict[str, tuple[_Live, ...]] = field(default_factory=dict)
    #: 不区分大小写的规则遮过的片段：在相关文字里找同一片段时也不区分大小写。
    _any_case: set[str] = field(default_factory=set, repr=False)
    #: 调用方先遮过原文再送翻时，登记「遮好的文字 → 真实原文片段」（:meth:`remember_source`）
    _masked_sources: dict[str, set[str]] = field(default_factory=dict, repr=False)
    #: 只供参考的文字 → (要遮的片段, 遮成「…」的文字)。跟着这一次任务的规则，任务完就没了。
    _aux_cache: OrderedDict[str, tuple[_Spans, str]] = field(default_factory=OrderedDict, repr=False)
    _aux_size: int = field(default=0, repr=False)

    # ── 建 ──

    @classmethod
    def build(
        cls,
        packs: Iterable[Pack],
        *,
        target_lang: str,
        surface: str,
        preset: str = "",
        file_paths: Iterable[object] | None = None,
    ) -> RuleSession:
        live: list[_Live] = []
        for pack in packs:
            if not pack.enabled:
                continue
            for rule in pack.rules:
                if not rule.enabled or not rule.when.holds(
                    target_lang=target_lang, surface=surface, preset=preset, file_paths=file_paths
                ):
                    continue
                try:
                    pattern = compile_match(rule.match)
                    expect = compile_match(rule.expect) if rule.kind == KIND_CHECK else None
                except RuleError as exc:
                    logger.warning(f"我的规则：「{rule.display_name()}」写法有误，本次不用（{exc.message}）")
                    continue
                live.append(_Live(rule, pack.name, pattern, expect))
        # 同一种按列表先后；不同种按 保留原文 > 保护片段 > 核对 > 免于复核 > 附加要求。
        live.sort(key=lambda item: KIND_PRIORITY.get(item.rule.kind, 9))
        return cls(live)

    def __bool__(self) -> bool:
        return bool(self.rules)

    def _of(self, kind: str) -> list[_Live]:
        return [item for item in self.rules if item.rule.kind == kind and not item.disabled]

    # ── 出错隔离 ──

    def _run(self, item: _Live, work: Callable[[], Any], fallback: Any) -> Any:
        if item.disabled:
            return fallback
        start = time.perf_counter()
        try:
            return work()
        except Exception as exc:  # noqa: BLE001 - 用户规则出错不能让翻译失败
            self._disable(item, f"运行出错（{type(exc).__name__}）")
            return fallback
        finally:
            elapsed = time.perf_counter() - start
            with self._lock:
                item.seconds += elapsed
                over = item.seconds > RULE_TIME_BUDGET and not item.disabled
            if over:
                self._disable(item, "运行超时")

    def _run_aux(self, item: _Live, work: Callable[[], _Spans]) -> _Spans | None:
        """同 :meth:`_run`，但用只供参考的文字自己的上限；出错、超时返回 None，之后也不再试。"""
        if item.aux_off:
            return None
        why = ""
        found: _Spans | None = None
        start = time.thread_time()
        try:
            found = work()
        except Exception as exc:  # noqa: BLE001 - 用户规则出错不能让翻译失败
            why = f"运行出错（{type(exc).__name__}）"
        elapsed = time.thread_time() - start
        with self._lock:
            item.aux_seconds += elapsed
            if not why and item.aux_seconds > AUX_TIME_BUDGET:
                why = "运行超时"
            first = bool(why) and not item.aux_off
            item.aux_off = item.aux_off or bool(why)
        if first:
            logger.warning(f"我的规则：「{item.rule.display_name()}」处理前后文等参考文字时{why}，本次任务不再附带这些文字")
        return None if why else found

    def _disable(self, item: _Live, why: str) -> None:
        with self._lock:
            if item.disabled:
                return
            item.disabled = why
        logger.warning(f"我的规则：「{item.rule.display_name()}」{why}，本次任务已停用该规则，翻译照常进行")

    def _hit(self, item: _Live, count: int = 1) -> None:
        with self._lock:
            item.hits += count

    @staticmethod
    def _scan(text: str) -> str:
        return text if len(text) <= MAX_SCAN_CHARS else text[:MAX_SCAN_CHARS]

    def _matches(self, item: _Live, text: str) -> bool:
        return bool(self._run(item, lambda: item.pattern.search(self._scan(text)) is not None, False))

    @staticmethod
    def _protect_patterns(item: _Live) -> tuple[re.Pattern[str], ...]:
        """Also recognize a literal format placeholder after the format layer has tokenized it."""
        match = item.rule.match
        if match.mode not in (MODE_CONTAINS, MODE_EQUALS) or not re.search(r"\{[^{}]+\}", match.value):
            return (item.pattern,)
        parts = re.split(r"(\{[^{}]+\})", match.value)
        expression = "".join(
            rf"(?:{re.escape(part)}|⟦\d+⟧)" if part.startswith("{") and part.endswith("}") else re.escape(part)
            for part in parts
        )
        if match.mode == MODE_EQUALS:
            expression = r"\A\s*" + expression + r"\s*\Z"
        try:
            variant = re.compile(expression, item.pattern.flags)
        except re.error:
            logger.debug("我的规则：含格式占位符的保护匹配式无法扩展，继续使用原匹配式")
            return (item.pattern,)
        return item.pattern, variant

    def shapes_translation(self, text: str) -> bool:
        """有没有会影响这段译文的规则命中它（保护片段、附加要求、核对）。不记命中数。

        命中的句子不直接复用记忆库里自动存的旧整句（core/term_session.py）。"""
        return any(
            self._matches(item, text)
            for item in self.rules
            if item.rule.kind in (KIND_PROTECT, KIND_REQUIRE, KIND_CHECK)
        )

    # ── ① 保留原文 ──

    def split_kept(self, texts: list[str]) -> tuple[list[str], list[str]]:
        """(要送翻译的, 保留原文的)。"""
        keep_rules = self._of(KIND_KEEP)
        if not keep_rules:
            return list(texts), []
        send: list[str] = []
        kept: list[str] = []
        for text in texts:
            hit = next((item for item in keep_rules if self._keeps(item, text)), None)
            if hit is None:
                send.append(text)
                continue
            self._hit(hit)
            kept.append(text)
        if kept:
            with self._lock:
                self.kept.update(kept)
        return send, kept

    def _keeps(self, item: _Live, text: str) -> bool:
        if item.rule.match.mode in (MODE_PATTERN, MODE_REGEX):
            # 格式匹配、正则：整段（去掉两头空白）都要符合才算这一段是「这种写法」。
            stripped = text.strip()
            return bool(self._run(item, lambda: item.pattern.fullmatch(self._scan(stripped)) is not None, False))
        return self._matches(item, text)

    def keeps_source(self, source: str) -> bool:
        """这一段原文按「我的规则」保留原文（或免于「译文与原文相同」）：原样写回是对的，不标需复核。"""
        with self._lock:
            return source in self.kept or source in self.echo_ok

    # ── ② 保护片段 ──

    def _protection_spans(self, text: str, reserved: Sequence[tuple[int, int]] = ()) -> _Spans:
        """翻译和补标记共用：按规则顺序选不重叠的片段，再按原文位置编号。

        ``reserved`` 是已经占住的位置（原文里本来就有的 ⟦Rn⟧），规则命中和它重叠的不遮。
        """
        spans: _Spans = []
        for item in self._of(KIND_PROTECT):
            self._add_spans(spans, self._run(item, self._finder(item, text), []), reserved)
        spans.sort(key=lambda span: span[:2])
        return spans

    def _finder(self, item: _Live, text: str) -> Callable[[], _Spans]:
        scan = self._scan(text)
        patterns = self._protect_patterns(item)
        return lambda: [
            (m.start(), m.end(), item) for pattern in patterns for m in pattern.finditer(scan) if m.end() > m.start()
        ]

    @staticmethod
    def _add_spans(spans: _Spans, found: _Spans, reserved: Sequence[tuple[int, int]]) -> None:
        for start, end, item in found:
            if any(start < e and end > s for s, e in reserved) or any(start < e and end > s for s, e, _ in spans):
                continue  # 和更靠前的规则或已有标记重叠的不重复遮
            spans.append((start, end, item))

    @property
    def protection_disabled(self) -> bool:
        """有「保护片段」规则在翻译请求上停用了：送出去的原文不一定遮过。"""
        return any(item.disabled and item.rule.kind == KIND_PROTECT for item in self.rules)

    def _aux(self, text: str) -> tuple[_Spans, str] | None:
        """只供参考的文字：(要遮的片段, 遮成「…」的文字)。每段不同的文字只算一次。

        遮不了（规则出错、超时）返回 None，这段文字不能送。两个线程同时算同一段，结果一样，不用等。
        """
        with self._lock:
            known = self._aux_cache.get(text)
            if known is not None:
                self._aux_cache.move_to_end(text)
                return known
        markers = [match.span() for match in TOKEN_RE.finditer(text)]
        spans: _Spans = []
        for item in self.rules:
            if item.rule.kind != KIND_PROTECT:
                continue
            found = self._run_aux(item, self._finder(item, text))
            if found is None:
                return None
            self._add_spans(spans, found, markers)
        spans.sort(key=lambda span: span[:2])
        fragments = self._replace(text, spans)[1]
        entry = (spans, TOKEN_RE.sub("…", self._mask_known(text, fragments, spans)))
        with self._lock:
            if text not in self._aux_cache:
                self._aux_cache[text] = entry
                self._aux_size += self._aux_cost(text, entry)
                while self._aux_size > AUX_CACHE_SIZE:
                    self._aux_size -= self._aux_cost(*self._aux_cache.popitem(last=False))
        return entry

    @staticmethod
    def _aux_cost(text: str, entry: tuple[_Spans, str]) -> int:
        return len(text) + len(entry[1]) + _AUX_ENTRY_OVERHEAD * (1 + len(entry[0]))

    def placement_spans(self, text: str) -> list[tuple[int, int]] | None:
        """补标记不再计命中。规则中途停用时无法确认翻译时遮了哪些片段。"""
        spans = self._protection_spans(text, [match.span() for match in TOKEN_RE.finditer(text)])
        if self.protection_disabled:
            return None
        return [(start, end) for start, end, _ in spans]

    def mask(self, text: str, *, count_hits: bool = True) -> tuple[str, list[str]]:
        """把受保护的片段换成 ⟦R1⟧…；返回 (换过的文字, 片段)。没有命中时原样返回、片段为空。

        原文里本来就有的 ⟦Rn⟧ 也当作片段换号，换回时原样还原。
        用的是翻译请求的时间上限；只给模型参考的文字用 :meth:`mask_aux`。``count_hits=False`` 不记命中数。
        """
        protected = self._protection_spans(text, [match.span() for match in TOKEN_RE.finditer(text)])
        if count_hits:
            for _start, _end, item in protected:
                self._hit(item)
        return self._replace(text, protected)

    def mask_aux(self, text: str) -> tuple[str, list[str]] | None:
        """同 :meth:`mask`，给只供参考的文字用：不计命中、不占翻译请求的时间上限；遮不了返回 None。"""
        entry = self._aux(text)
        return None if entry is None else self._replace(text, entry[0])

    def _replace(self, text: str, protected: _Spans) -> tuple[str, list[str]]:
        spans: list[tuple[int, int, _Live | None]] = [*protected]
        spans.extend((*match.span(), None) for match in TOKEN_RE.finditer(text))
        spans.sort(key=lambda span: span[:2])
        if not spans:
            return text, []
        fragments: list[str] = []
        out: list[str] = []
        cursor = 0
        for start, end, item in spans:
            out.append(text[cursor:start])
            fragments.append(text[start:end])
            out.append(TOKEN_FORMAT.format(len(fragments)))
            cursor = end
            if item is not None and item.pattern.flags & re.IGNORECASE:
                with self._lock:
                    self._any_case.add(fragments[-1])
        out.append(text[cursor:])
        return "".join(out), fragments

    def mask_related(self, text: str, fragments: list[str]) -> str | None:
        """Mask a related prompt field with the same identities as its source.

        Every literal occurrence of a source fragment is masked even when the
        rule that found it depends on surrounding text the related field does
        not have, ignoring case only if that rule does. Each gets the source
        marker for the same fragment. An extra value (or a literal marker the
        source does not have) gets an out-of-range marker: see :meth:`mask_draft`.
        ``None`` when a rule failed or ran out of time: the text must not be sent.
        """
        entry = self._aux(text)
        return None if entry is None else self._mask_known(text, fragments, entry[0])

    def _mask_known(self, text: str, fragments: list[str], spans: _Spans) -> str:
        markers = [(m.start(), m.end()) for m in TOKEN_RE.finditer(text)]
        found: list[tuple[int, int]] = []
        for fragment in set(fragments):
            left = r"(?<![A-Za-z0-9])" if re.match(r"[A-Za-z0-9]", fragment) else ""
            right = r"(?![A-Za-z0-9])" if re.search(r"[A-Za-z0-9]$", fragment) else ""
            flags = re.IGNORECASE if fragment in self._any_case else 0
            pattern = re.compile(left + re.escape(fragment) + right, flags)
            found.extend(m.span() for m in pattern.finditer(text))
        found.extend((start, end) for start, end, _ in spans)
        chosen = list(markers)
        for start, end in sorted(found, key=lambda span: (span[0] - span[1], span[0])):
            if not any(start < e and end > s for s, e in chosen):
                chosen.append((start, end))
        if not chosen:
            return text
        chosen.sort()
        used: set[int] = set()
        next_extra = len(fragments) + 1
        out: list[str] = []
        cursor = 0
        for start, end in chosen:
            piece = text[start:end]
            free = [(number, value) for number, value in enumerate(fragments, 1) if number not in used]
            marker = next((number for number, value in free if value == piece), None)
            if marker is None:
                marker = next((number for number, value in free if value.casefold() == piece.casefold()), None)
            if marker is None:
                marker = next_extra
                next_extra += 1
            used.add(marker)
            out.append(text[cursor:start])
            out.append(TOKEN_FORMAT.format(marker))
            cursor = end
        out.append(text[cursor:])
        return "".join(out)

    def remember_source(self, masked: str, fragments: list[str]) -> None:
        """``masked`` 是调用方自己遮好的原文：之后它经 :class:`RuleEngine` 送出时，按这些片段遮附加要求。"""
        with self._lock:
            # 不同原文可能遮成同一段文字：片段取并集，只会多遮。
            self._masked_sources.setdefault(masked, set()).update(fragments)

    def request_fragments(self, texts: Sequence[str], found: list[str]) -> tuple[list[str] | None, bool]:
        """这一批附加要求要按哪些原文片段遮：(片段, 里面有没有调用方先遮过的文字)。

        片段为 None 表示拿不到真实原文片段（文字里已经有标记但没登记过，或保护规则停用了）：全部遮住。
        """
        real = list(found)
        premasked = False
        for text in texts:
            if not _PREMASKED_RE.search(text):
                continue
            premasked = True
            with self._lock:
                known = self._masked_sources.get(text)
            if known is None:
                return None, True
            real.extend(known)
        return (None if self.protection_disabled else real), premasked

    def requirement_line(self, line: str, fragments: list[str] | None, *, markers: bool = True) -> str:
        """用户写的「附加要求」里要遮的：本批原文里出现过的受保护值，和用户逐字填写的保护名称。

        ``fragments`` 为 None（拿不到真实原文片段）：所有保护规则都在这句话上找，全部换成「…」。
        正则、格式匹配的规则不在要求这句话上找：宽规则（如 \\d+）会把「不超过8个词」改没。
        ``markers``：和原文对得上的保留同一个标记；否则（批量请求）一律换成「…」。
        """
        literal: _Spans = []
        for item in self.rules:
            match = item.rule.match
            if item.rule.kind != KIND_PROTECT or match.mode not in (MODE_CONTAINS, MODE_EQUALS):
                continue
            value = match.value.strip() if match.mode == MODE_EQUALS else match.value
            if value:
                found = re.finditer(re.escape(value), line, item.pattern.flags)
                literal.extend((m.start(), m.end(), item) for m in found)
        masked = self._mask_known(line, fragments or [], literal)
        keep = len(fragments) if markers and fragments is not None else 0
        hidden = TOKEN_RE.sub(lambda m: m.group(0) if 1 <= int(m.group(1)) <= keep else "…", masked)
        return hidden if fragments is not None else self.redact(hidden)

    def mask_draft(self, draft: str, fragments: list[str]) -> tuple[str | None, list[str]]:
        """遮好的上一稿；有对不上原文的受保护内容时不能送，返回 (None, 上一稿里的受保护片段)，改为不带上一稿重译。"""
        masked = self.mask_related(draft, fragments)
        if masked is None:
            return None, [draft]  # 分不清哪些受保护：提示里提到上一稿任何一个词的都不带
        if all(1 <= int(m.group(1)) <= len(fragments) for m in TOKEN_RE.finditer(masked)):
            return masked, []
        found = self.mask_aux(draft)
        return None, [draft] if found is None else found[1]

    def redact(self, text: str, fragments: list[str] | None = None) -> str:
        """给只供参考的文字（前后文、文档说明、批量里的附加要求）：受保护片段换成「…」。

        这些文字里不能出现 ⟦Rn⟧：模型照抄下来，换回时对不上任何原文。
        规则出错或超时、遮不了时返回空串：宁可不带这段，也不送原文。
        """
        if not fragments:
            entry = self._aux(text)
            return "" if entry is None else entry[1]
        return TOKEN_RE.sub("…", self.mask_related(text, fragments) or "")

    def scrub(self, text: str, fragments: list[str], extra: list[str] | None = None) -> str:
        """和原文对得上的保留同一个标记，对不上的（含 ``extra`` 里的片段）换成「…」。遮不了时返回空串。"""
        if extra:
            text = self.redact(text, extra)
        masked = self.mask_related(text, fragments) or ""
        return TOKEN_RE.sub(lambda m: m.group(0) if 1 <= int(m.group(1)) <= len(fragments) else "…", masked)

    @staticmethod
    def contains_protected_piece(text: str, fragments: list[str]) -> bool:
        """Whether generated feedback names a word or number from a protected span."""
        folded = str(text or "").casefold()
        for fragment in fragments:
            pieces = re.findall(r"\d+|[^\W\d_]+", fragment, flags=re.UNICODE)
            for piece in pieces:
                if len(piece) < 3 and not piece.isdigit():
                    continue
                if re.search(rf"(?<!\w){re.escape(piece.casefold())}(?!\w)", folded):
                    return True
        return False

    @staticmethod
    def unmask(translation: str, fragments: list[str]) -> str | None:
        """⟦Rn⟧ 换回原片段；有标记没回来、多出来、重复的返回 None（这一条当作没译出）。"""
        found = [int(m.group(1)) for m in TOKEN_RE.finditer(translation)]
        if sorted(found) != list(range(1, len(fragments) + 1)):
            return None
        return TOKEN_RE.sub(lambda m: fragments[int(m.group(1)) - 1], translation)

    def protected_fragments(self, source: str) -> list[str]:
        """这段原文里受保护的片段（定稿后核对用；不计命中次数）。"""
        protect_rules = self._of(KIND_PROTECT)
        if not protect_rules:
            return []
        scan = self._scan(source)
        found: list[str] = []
        for item in protect_rules:
            found.extend(self._run(item, lambda item=item: [m.group(0) for m in item.pattern.finditer(scan) if m.group(0)], []))
        return found

    def verify_protected(self, results: dict[str, str], *, skip: Iterable[str] = ()) -> dict[str, str]:
        """定稿后核对受保护片段都在译文里；不在的改回原文，返回 {原文: 原因}。"""
        if not self._of(KIND_PROTECT):
            return {}
        skipped = set(skip)
        flagged: dict[str, str] = {}
        for source, translation in list(results.items()):
            if source in skipped or translation == source:
                continue
            missing = [frag for frag in self.protected_fragments(source) if frag not in str(translation or "")]
            if not missing:
                continue
            rule = next((item for item in self._of(KIND_PROTECT) if item.pattern.search(missing[0])), None)
            reason = REASON_PROTECT.format(rule.rule.display_name() if rule else missing[0])
            results[source] = source
            flagged[source] = reason
            if rule is not None:
                with self._lock:
                    rule.flagged += 1
        if flagged:
            with self._lock:
                self.flagged.update(flagged)
        return flagged

    def note_protected(self, texts: Iterable[str]) -> list[str]:
        """不遮标记、只提醒的那条路（混合语言）：记命中，返回要点名保留的片段（去重，最多 20 个）。"""
        protect_rules = self._of(KIND_PROTECT)
        if not protect_rules:
            return []
        listed: list[str] = []
        for text in texts:
            scan = self._scan(text)
            for item in protect_rules:
                found = self._run(
                    item,
                    lambda item=item, scan=scan: [m.group(0) for m in item.pattern.finditer(scan) if m.group(0)],
                    [],
                )
                if found:
                    self._hit(item, len(found))
                for frag in found:
                    if frag not in listed and len(listed) < MAX_LISTED_FRAGMENTS:
                        listed.append(frag)
        return listed

    # ── ④ 附加要求 ──

    def requirements_for(self, texts: Iterable[str]) -> list[str]:
        """这一批里有命中的「附加要求」（按列表先后，去重）。"""
        require_rules = self._of(KIND_REQUIRE)
        if not require_rules:
            return []
        batch = list(texts)
        lines: list[str] = []
        for item in require_rules:
            if any(self._matches(item, text) for text in batch):
                self._hit(item)
                line = item.rule.requirement.strip()
                if line and line not in lines:
                    lines.append(line)
        return lines

    # ── ⑤ 核对、免于复核 ──

    def check(self, source: str, translation: str) -> str:
        """「核对」：返回给模型看的一句话；都符合时返回空串。"""
        problems: list[str] = []
        for item in self._of(KIND_CHECK):
            if not self._matches(item, source):
                continue
            with self._lock:
                first = source not in item.seen
                item.seen.add(source)
            if first:
                self._hit(item)
            expect = item.expect
            if expect is None:
                continue
            present = bool(self._run(item, lambda expect=expect: expect.search(self._scan(translation)) is not None, True))
            ok = (not present) if item.rule.expect_kind == EXPECT_ABSENT else present
            if ok:
                continue
            hint = item.rule.hint.strip() or REASON_CHECK.format(item.rule.display_name())
            if hint not in problems:
                problems.append(hint)
        return "；".join(problems)

    def judge(self, source: str, translation: str) -> str:
        """自己做复查重译的格式（Word）用：受保护片段和「核对」都看，返回没过的原因；都过了返回空串。

        最终仍没过的计入「标需复核」（报告时按 ``pending`` 算）。
        """
        failed: list[_Live] = []
        problems: list[str] = []
        text = str(translation or "")
        for frag in self.protected_fragments(source):
            if frag not in text:
                item = next((it for it in self._of(KIND_PROTECT) if it.pattern.search(frag)), None)
                if item is not None and item not in failed:
                    failed.append(item)
                    problems.append(REASON_PROTECT.format(item.rule.display_name()))
        for item in self._of(KIND_CHECK):
            if not self._matches(item, source):
                continue
            with self._lock:
                first = source not in item.seen
                item.seen.add(source)
            if first:
                self._hit(item)
            expect = item.expect
            if expect is None:
                continue
            present = bool(self._run(item, lambda expect=expect: expect.search(self._scan(text)) is not None, True))
            if present != (item.rule.expect_kind == EXPECT_ABSENT):
                continue
            failed.append(item)
            hint = item.rule.hint.strip() or REASON_CHECK.format(item.rule.display_name())
            if hint not in problems:
                problems.append(hint)
        with self._lock:
            if failed:
                self.pending[source] = tuple(failed)
            else:
                self.pending.pop(source, None)
        return "；".join(problems)

    def exempted(self, source: str) -> frozenset[str]:
        """这段原文免于哪几项检查。"""
        found: set[str] = set()
        for item in self._of(KIND_EXEMPT):
            if self._matches(item, source):
                found.update(item.rule.exempt)
        return frozenset(found)

    def waive(self, source: str, issue_codes: Iterable[str]) -> bool:
        """官方检查报的问题是否都被「免于复核」放行了。放行时计命中。"""
        codes = set(issue_codes)
        if not codes:
            return False
        allowed = self.exempted(source)
        if not allowed:
            return False
        needed = {ISSUE_EXEMPT.get(code, "") for code in codes}
        if "" in needed or not needed <= allowed:
            return False
        for item in self._of(KIND_EXEMPT):
            if set(item.rule.exempt) & needed and self._matches(item, source):
                self._hit(item)
                break
        if EXEMPT_SAME in needed:
            with self._lock:
                self.echo_ok.add(source)
        return True

    def compose_check(self, extra_check: Callable[[str, str], str] | None) -> Callable[[str, str], str] | None:
        """把「核对」接在格式自己的 extra_check 后面。"""
        if not self._of(KIND_CHECK):
            return extra_check

        def combined(source: str, translation: str) -> str:
            parts = [str(extra_check(source, translation) or "").strip()] if extra_check is not None else []
            parts.append(self.check(source, translation))
            return "；".join(part for part in parts if part)

        return combined

    def note_check_failures(self, reset: Mapping[str, str]) -> None:
        """定稿后：核对仍没通过、已经恢复成原文的计进「标需复核」。"""
        for item in self._of(KIND_CHECK):
            hint = item.rule.hint.strip() or REASON_CHECK.format(item.rule.display_name())
            for source, reason in reset.items():
                if hint in str(reason or "") and source in item.seen:
                    with self._lock:
                        if source not in self.flagged:
                            self.flagged[source] = str(reason)
                            item.flagged += 1

    # ── 报告 ──

    def report(self) -> list[dict[str, Any]]:
        """任务详情「我的规则」一节：每条规则命中几次、怎么处理的。不带规则内容。"""
        rows: list[dict[str, Any]] = []
        with self._lock:
            for source, items in self.pending.items():
                if source in self.flagged:
                    continue
                self.flagged[source] = "pending"
                for item in items:
                    item.flagged += 1
        for item in self.rules:
            rows.append({
                "id": item.rule.id,
                "name": item.rule.display_name(),
                "pack": item.pack,
                "kind": item.rule.kind,
                "hits": item.hits,
                "flagged": item.flagged,
                "disabled": item.disabled,
            })
        return rows


def marker_order(text: str) -> list[int]:
    """文字里 ⟦Rn⟧ 的编号，按出现先后。"""
    return [int(match.group(1)) for match in TOKEN_RE.finditer(text)]


def keeps_marker_order(reply: str, expected: Sequence[int]) -> bool:
    """改稿不许换顺序：上一稿里有的标记（``expected``），在回答里先后不变；上一稿丢了的可以补在任何位置。"""
    return [number for number in marker_order(reply) if number in expected] == list(expected)


def markers_moved(reply: str, fragments: Sequence[str]) -> bool:
    """换回之后片段的先后和原文不同（内容一样的片段互换不算）。``reply`` 的标记须已核对齐全。"""
    return [fragments[number - 1] for number in marker_order(reply)] != list(fragments)


class RuleEngine:
    """包住翻译引擎：每批送出前遮住受保护片段、按命中附加要求，译后换回。放在最外层，看到的是原文。"""

    _delegates_capabilities = True

    def __init__(self, inner: Any, session: RuleSession) -> None:
        self.inner = inner
        self.session = session

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _prompt(self, texts: list[str], system_prompt: str, fragments: list[str]) -> str:
        """``fragments``：这一批原文里遮掉的片段。"""
        from core.prompt_cache import append_batch_block

        lines = self.session.requirements_for(texts)
        if lines:
            # 每一条各自从 ⟦R1⟧ 编号：只有单条请求能在要求里用标记，批量里一律换成「…」。
            real, premasked = self.session.request_fragments(texts, fragments)
            markers = len(texts) == 1 and not premasked
            lines = [self.session.requirement_line(line, real, markers=markers) for line in lines]
            lines = [line for line in lines if line]
        if fragments:
            lines = [PROTECT_HINT, *lines]
        if not lines:
            return system_prompt
        block = "【用户规则】\n" + "\n".join(f"- {line}" for line in lines)
        return append_batch_block(system_prompt, block)

    def _send(self, texts: list[str], system_prompt: str) -> tuple[list[str], dict[str, tuple[str, list[str]]], str]:
        sent: list[str] = []
        back: dict[str, tuple[str, list[str]]] = {}
        found: list[str] = []
        for text in texts:
            masked, fragments = self.session.mask(text)
            sent.append(masked)
            back[masked] = (text, fragments)
            found.extend(fragments)
        return sent, back, self._prompt(list(texts), system_prompt, found)

    def _restore(
        self,
        masked: str,
        value: str,
        back: dict[str, tuple[str, list[str]]],
        expected_marker_order: Sequence[int] | None = None,
        moved: set[str] | None = None,
    ) -> tuple[str, str | None]:
        """(原文, 换回后的译文)；受保护片段没原样回来时译文为 None。"""
        original, fragments = back.get(masked, (masked, []))
        if not fragments:
            if TOKEN_RE.search(str(value or "")):
                logger.debug("我的规则：译文里出现了原文没有的标记，这一条重发")
                return original, None
            return original, value
        if expected_marker_order is not None and not keeps_marker_order(str(value or ""), expected_marker_order):
            logger.debug("我的规则：复查重译改动了受保护片段的顺序，这一条保留原稿")
            return original, None
        restored = self.session.unmask(str(value or ""), fragments)
        if restored is None:
            logger.debug("我的规则：受保护片段没有原样回来，这一条重发")
        elif moved is not None and markers_moved(str(value or ""), fragments):
            moved.add(original)
        return original, restored

    def translate_batch(
        self,
        texts,
        target_lang,
        system_prompt,
        source_lang="zh",
        *,
        expected_marker_order: Mapping[str, Sequence[int]] | None = None,
        moved: set[str] | None = None,
    ):
        """``expected_marker_order``：改稿时各条上一稿的标记顺序，换了的不收。``moved``：片段先后和原文不同的原文记进去。"""
        sent, back, prompt = self._send(list(texts), system_prompt)
        partial = self.inner.translate_batch(sent, target_lang, prompt, source_lang=source_lang)
        out: dict[str, str] = {}
        for masked, value in dict(partial or {}).items():
            expected = expected_marker_order.get(masked) if expected_marker_order is not None else None
            original, restored = self._restore(masked, value, back, expected, moved)
            if restored is not None:
                # 没原样回来的不交：这一条当作没译出，交给原有的单条重发；最后仍不行的按未译处理。
                out[original] = restored
        return out

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        sent, back, prompt = self._send(list(texts), system_prompt)
        items = self.inner.translate_batch_with_sources(sent, target_lang, prompt, source_lang=source_lang)
        out = []
        for item in list(items or []):
            original, restored = self._restore(item.source_text, item.translation, back)
            if restored is None:
                continue  # 条数对不上，原有的拆小重发接手
            if original != item.source_text or restored != item.translation:
                item = dataclasses.replace(item, source_text=original, translation=restored)
            out.append(item)
        return out


# ── 这一次任务用哪一份 ──────────────────────────────────────────────────


def current() -> RuleSession | None:
    return _current.get()


def activate(session: RuleSession | None) -> contextvars.Token:
    return _current.set(session)


def deactivate(token: contextvars.Token) -> None:
    _current.reset(token)


def start_session(
    *, target_lang: str, surface: str, preset: str = "", use: bool = True, file_paths: Iterable[object] | None = None
) -> RuleSession | None:
    """任务开始时取定规则。这次不用、没有适用的规则时返回 None。"""
    if not use:
        return None
    try:
        library = store.load()
    except Exception:  # noqa: BLE001 - 规则库读不出不能让任务开始不了
        logger.opt(exception=True).warning("我的规则：规则库读取失败，本次任务不用")
        return None
    # 有生效范围的规则：这次任务里有文件在范围内才用（一次任务几份文件时整个任务都用，按任务取定）。
    session = RuleSession.build(
        library.packs, target_lang=target_lang, surface=surface, preset=preset, file_paths=file_paths
    )
    if not session:
        return None
    logger.info(f"我的规则：本次任务使用 {len(session.rules)} 条")
    return session
