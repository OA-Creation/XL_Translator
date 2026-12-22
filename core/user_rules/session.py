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
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from core.user_rules import revision, store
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
    MODE_PATTERN,
    MODE_REGEX,
    Pack,
    Rule,
    RuleError,
    compile_match,
)

#: 一条规则在一次任务里最多超时多少秒（累计）。超了就停用这一条。只算本线程真正在算的处理器时间。
RULE_TIME_BUDGET = 3.0
#: 每看一个字允许用的时间，比这多才算超时：几万行的表格加起来也要用好几秒，中途停用「保护片段」会让
#: 名称原样发出去。普通正则每个字用 0.5 到 5 微秒。
RULE_SECONDS_PER_CHAR = 20e-6
#: 一段文字超时超过这么多秒，算卡住：单独累计，别的文字看得快也不抵扣。Windows 的处理器时间约 16 毫秒
#: 才跳一次，比这小的超时可能只是时钟不准，允许抵扣。
RULE_STUCK_SECONDS = 0.1
#: 太长的文字只看前面这么多字（防止一段很长的文字拖慢正则）。
MAX_SCAN_CHARS = 20000

#: 受保护片段的占位写法。和格式自己的 ⟦n⟧ 分开（R2.3），互不干扰。
TOKEN_FORMAT = revision.TOKEN_FORMAT
TOKEN_RE = revision.TOKEN_RE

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

PROTECT_HINT = "文本中形如 ⟦R1⟧ 的标记是必须原样保留的片段，请把标记原样留在译文中对应的位置，不要翻译、删除或改动。"

KEEP_LIST_HINT = "下列片段必须原样保留在译文中，不要翻译、删除或改动：{0}"
MAX_LISTED_FRAGMENTS = 20

REASON_PROTECT = "受保护片段未原样保留（我的规则「{0}」）"
REASON_CHECK = "译文不符合规则「{0}」"
#: 改稿的译文照用，但程序看不出对不对的两种情况。
REASON_REORDERED = "重译后受保护片段的先后顺序变了，请核对有没有互换（例如付款方和收款方）"
REASON_WITHHELD = "重译时有一部分复查意见或上一稿因为含受保护内容没有发给模型，请核对这条译文"
#: 「我的规则」没过时给官方检查结果用的问题代码（Word 的复查重译按它走）。
USER_RULE_ISSUE = "user_rule"

_current = ACTIVE_RULES


@dataclass
class _Live:
    rule: Rule
    pack: str
    pattern: re.Pattern[str]
    expect: re.Pattern[str] | None = None
    hits: int = 0
    #: 小的超时累计多少秒；后面看得快会抵掉，最低到 0。
    seconds: float = 0.0
    #: 卡住的文字累计超时多少秒，不抵扣。
    stuck: float = 0.0
    disabled: str = ""
    #: 最终保留原文、标需复核的条数（保护片段没回来、核对复查后仍不符合）。
    flagged: int = 0
    #: 核对：已经计过命中的原文（复查前后会核对好几次，命中只按原文计一次）。
    seen: set[str] = field(default_factory=set)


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
    #: 改过稿的原文 → 遮了哪里；规则中途停用后这几条照旧遮。
    _pinned: dict[str, list[tuple[int, int, _Live]]] = field(default_factory=dict, repr=False)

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

    def _run(self, item: _Live, text: str, work: Callable[[str], Any], fallback: Any) -> Any:
        """在 ``text``（太长只取前面一段）上跑一次规则。"""
        if item.disabled:
            return fallback
        allowed = min(len(str(text or "")), MAX_SCAN_CHARS) * RULE_SECONDS_PER_CHAR
        # 不用 perf_counter：几十个请求同时跑时，它把等别的线程的时间也算进来。
        start = time.thread_time()
        try:
            return work(self._scan(text))
        except Exception as exc:  # noqa: BLE001 - 用户规则出错不能让翻译失败
            self._disable(item, f"运行出错（{type(exc).__name__}）")
            return fallback
        finally:
            overtime = time.thread_time() - start - allowed
            with self._lock:
                if overtime > RULE_STUCK_SECONDS:
                    item.stuck += overtime
                else:
                    item.seconds = max(0.0, item.seconds + overtime)
                over = max(item.stuck, item.seconds) > RULE_TIME_BUDGET and not item.disabled
            if over:
                self._disable(item, "运行超时")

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
        return bool(self._run(item, text, lambda scan: item.pattern.search(scan) is not None, False))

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
            return bool(self._run(item, text.strip(), lambda scan: item.pattern.fullmatch(scan) is not None, False))
        return self._matches(item, text)

    def keeps_source(self, source: str) -> bool:
        """这一段原文按「我的规则」保留原文（或免于「译文与原文相同」）：原样写回是对的，不标需复核。"""
        with self._lock:
            return source in self.kept or source in self.echo_ok

    # ── ② 保护片段 ──

    def _protection_spans(self, text: str) -> list[tuple[int, int, _Live]]:
        """翻译和补标记共用：按规则顺序选不重叠的片段，再按原文位置编号。"""
        spans: list[tuple[int, int, _Live]] = []
        for item in self._of(KIND_PROTECT):
            found = self._run(item, text, lambda scan, item=item: [(m.start(), m.end()) for m in item.pattern.finditer(scan) if m.end() > m.start()], [])
            for start, end in found:
                if any(start < e and end > s for s, e, _ in spans):
                    continue  # 和更靠前的规则重叠的不重复遮
                spans.append((start, end, item))
        spans.sort()
        return spans

    def placement_spans(self, text: str) -> list[tuple[int, int]] | None:
        """补标记不再计命中。规则中途停用时无法确认翻译时遮了哪些片段。"""
        spans = self._protection_spans(text)
        if any(item.disabled and item.rule.kind == KIND_PROTECT for item in self.rules):
            return None
        return [(start, end) for start, end, _ in spans]

    def protected_names(self, text: str) -> set[str] | None:
        """保护规则在这段文字里命中的片段，不计命中；有规则停用了时为 None。长文字分段看，不只看开头。"""
        found: set[str] = set()
        for start in range(0, max(len(text) - MAX_SCAN_CHARS // 2, 1), MAX_SCAN_CHARS // 2):
            part = text[start:start + MAX_SCAN_CHARS]
            spans = self.placement_spans(part)
            if spans is None:
                return None
            found.update(part[a:b] for a, b in spans)
        return found

    def mask(self, text: str, *, count: bool = True, pin: bool = False) -> tuple[str, list[str]]:
        """把受保护的片段换成 ⟦R1⟧…；返回 (换过的文字, 片段)。没有命中时原样返回、片段为空。

        ``count=False``：不计命中（改稿、自愈时重发的同一段）。``pin``：记住这一段遮了哪里，以后照旧。上一稿
        已经写成 ⟦R1⟧，正文还在排队时规则停用了，正文也得是 ⟦R1⟧，否则标记换不回来。"""
        if "⟦R" in text:
            return text, []
        spans = self._pinned.get(text)
        if spans is None:
            spans = self._protection_spans(text)
            if pin:
                with self._lock:
                    spans = self._pinned.setdefault(text, spans)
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
            if count:
                self._hit(item)
        out.append(text[cursor:])
        return "".join(out), fragments

    def revision(
        self, source: str, draft: str, notes: Sequence[str], *, filled_only: bool = False
    ) -> revision.Revision:
        """改稿提示里的 (原文, 上一稿, 意见)，受保护片段遮好（见 :mod:`core.user_rules.revision`）。"""
        if not any(item.rule.kind == KIND_PROTECT for item in self.rules):
            return revision.Revision(source, draft, list(notes))
        shown = revision.mask_revision(
            source, draft, notes, lambda text: self.protected_names(text) or set(),
            lambda text: self.mask(text, count=False, pin=True), filled_only=filled_only,
        )
        unclear = "⟦R" in source + draft and any(self.protected_names(text) for text in (source, draft, *notes))
        if unclear or self.placement_spans("") is None:
            # 原文自带标记，或有规则停用了：没法确认遮得对，上一稿和意见都不带。
            return shown._replace(draft="", notes=[revision.OMITTED_NOTE], withheld=True)
        return shown

    def revision_doubt(self, source: str, before: str, after: str, *, withheld: bool) -> str:
        """改稿后的译文照用，但要标「需复核」的原因；不用标时为空串。"""
        if before == after:
            return ""
        if revision.order_changed(self.mask(source, count=False)[1], source, before, after):
            return REASON_REORDERED
        return REASON_WITHHELD if withheld else ""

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
        found: list[str] = []
        for item in protect_rules:
            found.extend(self._run(item, source, lambda scan, item=item: [m.group(0) for m in item.pattern.finditer(scan) if m.group(0)], []))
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
            for item in protect_rules:
                found = self._run(item, text, lambda scan, item=item: [m.group(0) for m in item.pattern.finditer(scan) if m.group(0)], [])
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
            present = bool(self._run(item, translation, lambda scan, expect=expect: expect.search(scan) is not None, True))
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
            present = bool(self._run(item, text, lambda scan, expect=expect: expect.search(scan) is not None, True))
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


class RuleEngine:
    """包住翻译引擎：每批送出前遮住受保护片段、按命中附加要求，译后换回。放在最外层，看到的是原文。"""

    _delegates_capabilities = True

    def __init__(self, inner: Any, session: RuleSession, *, protect_only: bool = False) -> None:
        """``protect_only``：只遮保护片段，不附「附加要求」、不计命中（质量自愈，和以前一样不带）。"""
        self.inner = inner
        self.session = session
        self.protect_only = protect_only

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _prompt(self, texts: list[str], system_prompt: str, masked: bool) -> str:
        from core.prompt_cache import append_batch_block

        lines = [] if self.protect_only else self.session.requirements_for(texts)
        if masked:
            lines = [PROTECT_HINT, *lines]
        if not lines:
            return system_prompt
        block = "【用户规则】\n" + "\n".join(f"- {line}" for line in lines)
        return append_batch_block(system_prompt, block)

    def _send(self, texts: list[str], system_prompt: str) -> tuple[list[str], dict[str, tuple[str, list[str]]], str]:
        sent: list[str] = []
        back: dict[str, tuple[str, list[str]]] = {}
        for text in texts:
            masked, fragments = self.session.mask(text, count=not self.protect_only)
            sent.append(masked)
            back[masked] = (text, fragments)
        any_masked = any(fragments for _, fragments in back.values())
        return sent, back, self._prompt(list(texts), system_prompt, any_masked)

    def _restore(self, masked: str, value: str, back: dict[str, tuple[str, list[str]]]) -> tuple[str, str | None]:
        """(原文, 换回后的译文)；受保护片段没原样回来时译文为 None。"""
        original, fragments = back.get(masked, (masked, []))
        if not fragments:
            return original, value
        restored = self.session.unmask(str(value or ""), fragments)
        if restored is None:
            logger.debug("我的规则：受保护片段没有原样回来，这一条重发")
        return original, restored

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        sent, back, prompt = self._send(list(texts), system_prompt)
        partial = self.inner.translate_batch(sent, target_lang, prompt, source_lang=source_lang)
        out: dict[str, str] = {}
        for masked, value in dict(partial or {}).items():
            original, restored = self._restore(masked, value, back)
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
