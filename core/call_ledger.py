"""账本：一个任务里每次模型调用记一行，再加上各阶段用时（细则第二节，工作包 0b）。

为什么要有它：以前只知道一个任务「总共花了多久」，不知道时间花在哪、调用了多少次、
有多少次是白花的（超时、限流、格式不对、条数不对、被截断、规则不过）。之后每一步
提速和质量改动都要拿它对账。

记在哪：任务的过程文件目录（``core.process_artifacts``）里的 ``ledger.jsonl``，
每行一条 JSON，逐行追加（任务被停止或崩溃时已写的不丢），跟着过程文件的保留上限
一起清理。过程目录建好之前的调用先留在内存里，目录一建好就补写进去。

**不记任何原文和译文**，只记次数、字数、token、时间、模型名和主机名：过程文件
可能随反馈包发出来。

怎么接进来（都不改翻译行为）：

- 任务线程（``core.runner_base``）开一本账（:func:`task_ledger`），线程池里的工作线程由
  ``core.prompt_cache.carry_meter`` 带进去；
- 引擎（``engines.base_engine``）的 ``_call_api``、``translate_batch``、
  ``translate_batch_with_sources``、``chat`` 都包了 :func:`ledger_call`：最里层真正发
  请求的那一层记一行，外面几层只在它返回后出错（格式不对、条数不对）时把那一行改成
  「作废」；
- 分批层（``core.engine_dispatcher``、``core.word_batching``）用 :func:`ledger_scope`
  包住「等并发名额、发请求、核对条数」这一整段：条数核对没过的也算作废，排队时间
  由 ``core.api_scheduler`` 的 ``slot()`` 报进来（:func:`note_slot`）；
- 发送层（``core.prompt_cache.record_usage``）把服务商返回的用量报给正在进行的那一行
  （:func:`note_usage`），没返回就按折算字数估，并标明是估的；
- 每段调用的用途由调用的地方用 :func:`ledger_purpose` 标上，没标的翻译请求记「翻译」，
  其它记「其他」。

写账本失败（磁盘满、目录被删）只记一行日志，不影响翻译。
"""

from __future__ import annotations

import itertools
import json
import math
import threading
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

from loguru import logger

from core.active_outage_watch import ACTIVE_WATCH
from core.user_rules.active import ACTIVE_RULES

LEDGER_FILENAME = "ledger.jsonl"
_SERIALS = itertools.count(1)
SCHEMA_VERSION = 1

# ── 用途 ────────────────────────────────────────────────────────────────────
# 账本里写英文代号（稳定、短），给人看的地方用中文名。

PURPOSE_TRANSLATE = "translate"
PURPOSE_OTHER = "other"
PURPOSE_LABELS: dict[str, str] = {
    PURPOSE_TRANSLATE: "翻译",
    "language": "语言识别",
    "profile": "文档说明",
    "terms": "统一用词",
    "scene_note": "场景备注",
    "review": "复查",
    "revise": "改稿",
    "strong_retry": "强模型重译",
    "retranslate": "重译",
    "short_terms": "短句用词统一",
    "heading_review": "标题审校",
    "full_review": "全文审校",
    "review_quiz": "审校小测验",
    "coverage_review": "补译复核",
    "repair": "补译",
    "mixed": "混合语言",
    "marks": "格式标记",
    "numbering": "编号",
    "file_name": "文件名",
    "sheet_name": "工作表名",
    "tm_clean": "记忆库清洗",
    "pdf_page": "PDF 页面",
    "pdf_review": "PDF 页面复查",
    "pdf_read": "PDF 扫描页读字",
    "gap_fill": "补缺条",
    "pair_check": "已有译文核对",
    PURPOSE_OTHER: "其他",
}

# ── 结果和原因 ──────────────────────────────────────────────────────────────

RESULT_ADOPTED = "adopted"  # 采用
RESULT_DISCARDED = "discarded"  # 作废
# 「部分采用」不单独写在调用行上：后来有几条没采用时，另写一行 amend 指回那次调用，
# 汇总时那次调用算部分采用（行是逐行追加的，写出去就不再改）。

REASON_TIMEOUT = "timeout"  # 超时
REASON_RATE_LIMITED = "rate_limited"  # 限流
REASON_BAD_FORMAT = "bad_format"  # 格式不对
REASON_COUNT_MISMATCH = "count_mismatch"  # 条数不对
REASON_TRUNCATED = "truncated"  # 被截断
REASON_RULE_FAILED = "rule_failed"  # 规则不过
REASON_INCOMPLETE = "incomplete"  # 回答读到一半断了
REASON_CANCELLED = "cancelled"  # 停止时打断
REASON_REJECTED = "rejected"  # 密钥被拒、没额度
REASON_SERVER_ERROR = "server_error"  # 服务端 5xx
REASON_ERROR = "error"  # 其他错误

REASON_LABELS: dict[str, str] = {
    REASON_TIMEOUT: "超时",
    REASON_RATE_LIMITED: "限流",
    REASON_BAD_FORMAT: "格式不对",
    REASON_COUNT_MISMATCH: "条数不对",
    REASON_TRUNCATED: "被截断",
    REASON_RULE_FAILED: "规则不过",
    REASON_INCOMPLETE: "回答中断",
    REASON_CANCELLED: "停止时打断",
    REASON_REJECTED: "密钥被拒",
    REASON_SERVER_ERROR: "服务端出错",
    REASON_ERROR: "其他错误",
}


# ── 折算字数 ────────────────────────────────────────────────────────────────


# 汉字、假名、韩文：每个算 1。用正则数（每次调用都要数，逐字判断太慢）。
_CJK_RE = re.compile(
    "[\u1100-\u11ff\u3040-\u30ff\u3130-\u318f\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
    "\uac00-\ud7af\uf900-\ufaff\uff66-\uff9f\U00020000-\U0002fa1f]"
)


def folded_length(text: object) -> int:
    """折算字数（细则 0.2）：汉字、假名、韩文每个算 1，其他文字每 3 个字符算 1（向上取整）。"""
    value = str(text or "")
    if not value:
        return 0
    cjk = len(_CJK_RE.findall(value))
    return cjk + math.ceil((len(value) - cjk) / 3)


def folded_total(texts: Iterable[object]) -> int:
    return sum(folded_length(text) for text in texts)


# ── 一行 ────────────────────────────────────────────────────────────────────


@dataclass
class _Row:
    purpose: str
    model: str = ""
    host: str = ""
    items: int = 0
    chars: int = 0
    queue: float | None = None
    concurrency: int | None = None
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    first_token: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    estimated: bool = False
    prompt_folded: int = 0
    answer_folded: int | None = None
    # 只在服务商没返回用量时才拿来估（数字数要时间）；记完就丢，不写进账本。
    prompt_texts: tuple[str, ...] = ()
    result: str = RESULT_ADOPTED
    reason: str = ""
    row_id: int = 0
    serial: int = field(default_factory=lambda: next(_SERIALS))

    def add_usage(self, input_tokens: int | None, output_tokens: int | None, cached: int | None) -> None:
        # 一次调用里可能发了几次（协议协商、去掉不认的参数重发）：用量加起来。
        if input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + input_tokens
        if output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + output_tokens
        if cached is not None:
            self.cached_tokens = (self.cached_tokens or 0) + cached

    def finish_tokens(self) -> None:
        """服务商没给用量时按折算字数估（细则 2.4）。"""
        if self.input_tokens is None:
            self.input_tokens = self.prompt_folded or sum(folded_length(text) for text in self.prompt_texts)
            self.estimated = True
        self.prompt_texts = ()
        if self.output_tokens is None:
            self.output_tokens = self.answer_folded or 0
            self.estimated = True

    def to_json(self, task_started: float) -> dict[str, Any]:
        end = self.ended if self.ended is not None else time.monotonic()
        row: dict[str, Any] = {
            "id": self.row_id,
            "at": round(self.started - task_started, 3),
            "purpose": self.purpose,
            "model": self.model,
            "host": self.host,
            "items": self.items,
            "chars": self.chars,
            "in": self.input_tokens,
            "out": self.output_tokens,
            "cached": self.cached_tokens,
            "est": self.estimated,
            "queue": None if self.queue is None else round(self.queue, 3),
            "req": round(max(0.0, end - self.started), 3),
            "first": None if self.first_token is None else round(self.first_token - self.started, 3),
            "result": self.result,
            "reason": self.reason,
            "conc": self.concurrency,
        }
        return row


@dataclass
class _Frame:
    """一段「从外面看是一次调用」的范围：分批层的一批，或引擎的一次 translate/chat。"""

    kind: str  # "scope"（分批层）/ "batch" / "chat"
    items: int = 0
    chars: int = 0
    texts: list[str] | None = None
    started: float = field(default_factory=time.monotonic)
    rows: list[_Row] = field(default_factory=list)
    default_purpose: str = PURPOSE_OTHER


# ── 一本账 ──────────────────────────────────────────────────────────────────


class CallLedger:
    """一个任务的账本。线程安全；写盘失败只记一次日志。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clock = time.monotonic
        self.started = self._clock()
        self.started_wall = datetime.now(timezone.utc)
        self._path: Path | None = None
        self._pending: list[dict[str, Any]] = []
        self._write_failed = False
        self._next_id = 0
        # 汇总用（只在内存里）
        self._calls = 0
        self._discarded = 0
        self._reasons: dict[str, int] = {}
        self._by_purpose: dict[str, int] = {}
        # 工序|模型 → [输入, 输出, 缓存命中（读不到为 None）]：看提示词缓存在哪道工序上省了多少。
        self._tokens_by_use: dict[str, list] = {}
        self._tokens_in = 0
        self._tokens_out = 0
        self._tokens_cached = 0
        self._cached_known = False
        self._estimated = False
        self._discarded_tokens = 0
        self._row_tokens: dict[int, int] = {}
        self._row_items: dict[int, int] = {}
        self._intervals: list[tuple[float, float, str]] = []
        # 调用编号 → 后来没采用的条数、原因
        self._amended: dict[int, int] = {}
        self._amend_reason: dict[int, str] = {}
        self._discarded_ids: set[int] = set()
        # 编号 → 全进程唯一的序号（核对「刚才那次」确实是这本账上的那一次）
        self._row_serials: dict[int, int] = {}
        # 条目（只存原文的哈希，不存原文）→ 译出它的那次调用
        self._item_calls: dict[int, int] = {}
        self._phases: list[tuple[str, float]] = []
        self._closed = False
        # 带编号返回（工作包 2b）：几批缺了条、缺了几条、其中几批是被截断的
        self._gaps = {"batches": 0, "items": 0, "truncated": 0}

    # ── 写 ──

    def attach(self, directory: Path | str, **header: Any) -> None:
        """过程目录建好了：之后的行写进去，之前留在内存里的补写进去。

        ``header`` 加进开头那行（任务结束后单页重新生成接着写同一本账时标上 ``rerun_page``）。"""
        with self._lock:
            if self._path is not None:
                return
            self._path = Path(directory) / LEDGER_FILENAME
            pending, self._pending = self._pending, []
            self._append_locked(
                [
                    {
                        "type": "task",
                        "schema": SCHEMA_VERSION,
                        "started": self.started_wall.isoformat(timespec="seconds"),
                        **header,
                    },
                    *pending,
                ]
            )

    @property
    def path(self) -> Path | None:
        return self._path

    def _append_locked(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        if self._path is None:
            self._pending.extend(rows)
            return
        if self._write_failed:
            return
        try:
            with self._path.open("a", encoding="utf-8") as stream:
                for row in rows:
                    stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                    stream.write("\n")
        except OSError as exc:
            self._write_failed = True
            logger.warning(f"账本写入失败，本任务之后的调用不再记账（翻译不受影响）：{exc}")

    def write_event(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._append_locked([row])

    def note_gap(self, missing: int, total: int, *, truncated: bool = False) -> None:
        """一批的回答缺了几条（漏的、空的、截断后面没写的），只补缺的那几条。"""
        with self._lock:
            self._gaps["batches"] += 1
            self._gaps["items"] += int(missing)
            if truncated:
                self._gaps["truncated"] += 1
            self._append_locked(
                [
                    {
                        "type": "gap",
                        "at": round(self._clock() - self.started, 3),
                        "missing": int(missing),
                        "items": int(total),
                        "truncated": bool(truncated),
                    }
                ]
            )

    def _new_id(self) -> int:
        with self._lock:
            self._next_id += 1
            return self._next_id

    def record(self, row: _Row, *, texts: list[str] | None = None) -> None:
        if row.ended is None:
            row.ended = self._clock()
        row.finish_tokens()
        if not row.row_id:
            row.row_id = self._new_id()
        data = row.to_json(self.started)
        tokens = (row.input_tokens or 0) + (row.output_tokens or 0)
        with self._lock:
            self._calls += 1
            self._by_purpose[row.purpose] = self._by_purpose.get(row.purpose, 0) + 1
            self._tokens_in += row.input_tokens or 0
            self._tokens_out += row.output_tokens or 0
            use = self._tokens_by_use.setdefault(f"{row.purpose}|{row.model}", [0, 0, None])
            use[0] += row.input_tokens or 0
            use[1] += row.output_tokens or 0
            if row.cached_tokens is not None:
                use[2] = (use[2] or 0) + row.cached_tokens
            if row.cached_tokens is not None:
                self._tokens_cached += row.cached_tokens
                self._cached_known = True
            self._estimated = self._estimated or row.estimated
            self._intervals.append((row.started, row.ended, row.purpose))
            self._row_tokens[row.row_id] = tokens
            self._row_items[row.row_id] = max(1, row.items)
            self._row_serials[row.row_id] = row.serial
            if row.result == RESULT_DISCARDED:
                self._discarded_ids.add(row.row_id)
                self._discarded += 1
                self._discarded_tokens += tokens
                key = row.reason or REASON_ERROR
                self._reasons[key] = self._reasons.get(key, 0) + 1
            elif texts:
                for text in texts:
                    self._item_calls[hash(text)] = row.row_id
            self._append_locked([data])

    def note_rejected(self, texts: Iterable[str], reason: str = REASON_RULE_FAILED) -> None:
        """这几条后来没采用（规则不过恢复原文、要重译）：指回译出它们的那次调用另记一行。

        汇总时，一次调用里的条目全都没采用就算作废，只有一部分没采用就算部分采用。
        """
        counts: dict[int, int] = {}
        key = reason or REASON_RULE_FAILED
        with self._lock:
            for text in texts:
                row_id = self._item_calls.pop(hash(text), None)
                if row_id is not None:
                    counts[row_id] = counts.get(row_id, 0) + 1
            rows = []
            for row_id, count in counts.items():
                self._amended[row_id] = self._amended.get(row_id, 0) + count
                self._amend_reason.setdefault(row_id, key)
                rows.append({"type": "amend", "call": row_id, "rejected": count, "reason": key})
            self._append_locked(rows)

    def reject_call(self, row_id: int, reason: str, *, row: _Row | None = None) -> None:
        """那次调用的回答在引擎外面才发现用不了（调用方自己解析失败）：整次算作废。"""
        with self._lock:
            if row is not None and self._row_serials.get(row_id) != row.serial:
                return  # 不是这本账上的那一次
            if row_id in self._discarded_ids or row_id not in self._row_items:
                return
            items = self._row_items[row_id]
            if self._amended.get(row_id, 0) >= items:
                return
            self._amended[row_id] = items
            self._amend_reason[row_id] = reason or REASON_BAD_FORMAT
            self._append_locked([{"type": "amend", "call": row_id, "rejected": items, "reason": reason}])

    # ── 阶段 ──

    def mark_phase(self, name: str) -> None:
        """进入一个新阶段（读取文件、翻译、生成文件……）；同名连续出现只算一次。"""
        name = str(name or "").strip()
        if not name:
            return
        with self._lock:
            if self._phases and self._phases[-1][0] == name:
                return
            self._phases.append((name, self._clock()))

    # ── 汇总 ──

    def summary(self, *, close: bool = False) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            total = max(0.0, now - self.started)
            phases = _phase_seconds(self._phases, self.started, now)
            waits = _model_wait(self._intervals)
            # 后来没采用的条目：整次调用都没用上算作废，用上一部分算部分采用。
            reasons = dict(self._reasons)
            discarded = self._discarded
            partial = 0
            wasted_tokens = float(self._discarded_tokens)
            for row_id, rejected in self._amended.items():
                items = self._row_items.get(row_id, rejected)
                share = min(1.0, rejected / max(1, items))
                wasted_tokens += self._row_tokens.get(row_id, 0) * share
                if share >= 1.0:
                    discarded += 1
                else:
                    partial += 1
                reason = self._amend_reason.get(row_id, REASON_RULE_FAILED)
                reasons[reason] = reasons.get(reason, 0) + 1
            all_tokens = self._tokens_in + self._tokens_out
            # 作废部分的占比按 token 算（花费跟着 token 走），不按次数。
            discarded_share = wasted_tokens / all_tokens if all_tokens > 0 else 0.0
            data: dict[str, Any] = {
                "calls": self._calls,
                "discarded": discarded,
                "partial": partial,
                "discarded_share": round(discarded_share, 4),
                "reasons": reasons,
                "by_purpose": dict(self._by_purpose),
                "input_tokens": self._tokens_in,
                "output_tokens": self._tokens_out,
                "cached_tokens": self._tokens_cached if self._cached_known else None,
                "tokens_by_use": {
                    key: {"in": value[0], "out": value[1], "cached": value[2]}
                    for key, value in self._tokens_by_use.items()
                },
                "estimated": self._estimated,
                "seconds": round(total, 3),
                "phases": phases,
                "model_wait": waits,
                "gaps": dict(self._gaps),
            }
            if close and not self._closed:
                self._closed = True
                self._append_locked([{"type": "summary", **data}])
            return data


def _phase_seconds(phases: list[tuple[str, float]], started: float, now: float) -> list[list[Any]]:
    """[[阶段名, 秒], …]，按出现顺序；同名阶段（如翻了两个文件）合并。开头没有阶段的一段叫「准备」。"""
    marks = list(phases)
    if not marks or marks[0][1] - started > 0.0005:
        marks.insert(0, ("准备", started))
    totals: dict[str, float] = {}
    for (name, begin), (_next, end) in zip(marks, [*marks[1:], ("", now)]):
        totals[name] = totals.get(name, 0.0) + max(0.0, end - begin)
    return [[name, round(seconds, 3)] for name, seconds in totals.items()]


def _union_seconds(intervals: Iterable[tuple[float, float]]) -> float:
    total = 0.0
    current_start: float | None = None
    current_end = 0.0
    for start, end in sorted(intervals):
        if current_start is None or start > current_end:
            if current_start is not None:
                total += current_end - current_start
            current_start, current_end = start, end
        else:
            current_end = max(current_end, end)
    if current_start is not None:
        total += current_end - current_start
    return total


def _model_wait(intervals: list[tuple[float, float, str]]) -> dict[str, Any]:
    """等模型的时间：至少有一个请求在路上的时段加起来（并发的请求不重复算），再按用途分。"""
    by_purpose: dict[str, list[tuple[float, float]]] = {}
    for start, end, purpose in intervals:
        by_purpose.setdefault(purpose, []).append((start, end))
    return {
        "total": round(_union_seconds((s, e) for s, e, _p in intervals), 3),
        "by_purpose": {
            purpose: round(_union_seconds(spans), 3) for purpose, spans in by_purpose.items()
        },
    }


# ── 上下文 ──────────────────────────────────────────────────────────────────

_LEDGER: ContextVar[CallLedger | None] = ContextVar("call_ledger", default=None)
_PURPOSE: ContextVar[str] = ContextVar("call_ledger_purpose", default="")
# 下面三个只属于当前线程里正在进行的那一次调用，不带进别的线程。
_FRAME: ContextVar[_Frame | None] = ContextVar("call_ledger_frame", default=None)
_ROW: ContextVar[_Row | None] = ContextVar("call_ledger_row", default=None)
_SLOT: ContextVar[tuple[float, int] | None] = ContextVar("call_ledger_slot", default=None)
# 这个线程最近记下的那次调用（编号），回答在引擎外面才解析失败时用它补记作废。
_LAST_ROW: ContextVar[_Row | None] = ContextVar("call_ledger_last_row", default=None)

# 「我的规则」（core.user_rules）、断线时停任务的那个（core.outage_stop）随任务走，和账本一起带进工作线程。
_CARRIED = (_LEDGER, _PURPOSE, ACTIVE_RULES, ACTIVE_WATCH)


def current_ledger() -> CallLedger | None:
    return _LEDGER.get()


@contextmanager
def task_ledger() -> Iterator[CallLedger]:
    """任务线程开一本账；已经开着时沿用外层的。"""
    existing = _LEDGER.get()
    if existing is not None:
        yield existing
        return
    ledger = CallLedger()
    token = _LEDGER.set(ledger)
    try:
        yield ledger
    finally:
        _LEDGER.reset(token)


def attach_current(directory: Path | str) -> None:
    """过程目录建好时调用（``core.process_artifacts``）；没有账本时什么也不做。"""
    ledger = _LEDGER.get()
    if ledger is not None:
        ledger.attach(directory)


def capture() -> tuple[Any, ...]:
    """当前线程要带进工作线程的值（见 ``core.prompt_cache.carry_meter``）。"""
    return tuple(var.get() for var in _CARRIED)


@contextmanager
def restored(values: tuple[Any, ...]) -> Iterator[None]:
    tokens = [(var, var.set(value)) for var, value in zip(_CARRIED, values, strict=False)]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)  # pyright: ignore[reportArgumentType] 每个变量还回它自己的 token


def has_carried_values(values: tuple[Any, ...]) -> bool:
    return values[0] is not None


def carries_anything(values: tuple[Any, ...]) -> bool:
    """有没有要带进工作线程的东西（账本或这次任务的「我的规则」）。"""
    return any(value is not None and value != "" for value in values)


@contextmanager
def ledger_purpose(purpose: str) -> Iterator[None]:
    """这一段里发出的模型调用记成 ``purpose``（PURPOSE_LABELS 里的代号）。"""
    token = _PURPOSE.set(str(purpose or ""))
    try:
        yield
    finally:
        _PURPOSE.reset(token)


F = TypeVar("F", bound=Callable[..., Any])


_ANSWER_FAILURES = frozenset({REASON_BAD_FORMAT, REASON_COUNT_MISMATCH})


def with_purpose(purpose: str) -> Callable[[F], F]:
    """函数版的 :func:`ledger_purpose`。

    函数因为回答解析不出来（格式不对、条数不对）抛错时，这个函数里最后那次调用补记作废：
    很多调用方用 ``chat`` 拿到文字后自己解析，引擎那一层看不出回答能不能用。
    """

    def decorate(fn: F) -> F:
        @wraps(fn)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            before = _LAST_ROW.get()
            with ledger_purpose(purpose):
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:
                    if _LAST_ROW.get() is not before and classify_failure(exc) in _ANSWER_FAILURES:
                        answer_unusable(exc)
                    raise

        return wrapped  # type: ignore[return-value]

    return decorate


def answer_unusable(reason: BaseException | str = REASON_BAD_FORMAT) -> None:
    """这个线程刚才那次调用的回答用不了：补记作废。"""
    ledger = _LEDGER.get()
    row = _LAST_ROW.get()
    if ledger is None or row is None:
        return
    text = reason if isinstance(reason, str) else classify_failure(reason)
    if text not in _ANSWER_FAILURES:
        text = REASON_BAD_FORMAT
    ledger.reject_call(row.row_id, text, row=row)


@contextmanager
def parsing_answer() -> Iterator[None]:
    """包住「解析刚拿到的回答」那几行：解析失败时那次调用补记作废，错误照常抛出。"""
    try:
        yield
    except Exception as exc:
        answer_unusable(exc)
        raise


def note_plan(*, items: int, batches: int, batch_items: int, batch_chars: int, concurrency: int) -> None:
    """一个分批步骤开始时记一行 plan：共几条、分几批、每批上限、同时发几批。

    回看自适应（并发回升、批大小）有没有乱跳时，拿它和后面各行的条数、并发档位对照。
    """
    ledger = _LEDGER.get()
    if ledger is None:
        return
    ledger.write_event(
        {
            "type": "plan",
            "at": round(time.monotonic() - ledger.started, 3),
            "purpose": _PURPOSE.get() or PURPOSE_TRANSLATE,
            "items": int(items),
            "batches": int(batches),
            "batch_items": int(batch_items),
            "batch_chars": int(batch_chars),
            "conc": int(concurrency),
        }
    )


def note_slot(wait_seconds: float, capacity: int) -> None:
    """``api_scheduler.slot()`` 拿到名额时报进来：排了多久、当时的并发档位。"""
    if _LEDGER.get() is None:
        return
    _SLOT.set((max(0.0, float(wait_seconds)), int(capacity)))


def note_usage(input_tokens: int | None, output_tokens: int | None, cached_tokens: int | None) -> None:
    """发送层读到服务商返回的用量时报进来。"""
    row = _ROW.get()
    if row is not None:
        row.add_usage(input_tokens, output_tokens, cached_tokens)


def note_first_token() -> None:
    """流式接收收到第一个字时报进来（流式接收做完后才会有）。"""
    row = _ROW.get()
    if row is not None and row.first_token is None:
        row.first_token = time.monotonic()


def note_rejected(texts: Iterable[str], reason: str = REASON_RULE_FAILED) -> None:
    ledger = _LEDGER.get()
    if ledger is not None:
        ledger.note_rejected(texts, reason)


def note_gap(missing: int, total: int, *, truncated: bool = False) -> None:
    ledger = _LEDGER.get()
    if ledger is not None:
        ledger.note_gap(missing, total, truncated=truncated)


def mark_phase(name: str) -> None:
    ledger = _LEDGER.get()
    if ledger is not None:
        ledger.mark_phase(name)


# ── 出错原因 ────────────────────────────────────────────────────────────────


def classify_failure(exc: BaseException) -> str:
    reason = getattr(exc, "ledger_reason", "")
    if reason:
        return str(reason)
    if isinstance(exc, json.JSONDecodeError):
        return REASON_BAD_FORMAT
    kind = str(getattr(exc, "kind", "") or "")
    if kind in {"read_timeout", "total_timeout", "connect_timeout"}:
        return REASON_TIMEOUT
    if kind == "truncated":
        return REASON_TRUNCATED
    if kind == "cancelled":
        return REASON_CANCELLED
    if kind == "incomplete":
        return REASON_INCOMPLETE
    if type(exc).__name__ in {"ApiSchedulerAcquireCancelled", "TaskStopped"}:
        return REASON_CANCELLED
    if type(exc).__name__ == "ApiKeyTemporarilyUnavailableError":
        return REASON_RATE_LIMITED
    if type(exc).__name__ in {"TimeoutException", "ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout"}:
        return REASON_TIMEOUT
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    if status == 429:
        return REASON_RATE_LIMITED
    if status in {401, 402, 403}:
        return REASON_REJECTED
    if status is not None and status >= 500:
        return REASON_SERVER_ERROR
    text = str(exc)
    if any(word in text for word in ("条数", "数组长度", "缺少", "返回条数")):
        return REASON_COUNT_MISMATCH
    if any(word in text for word in ("解析失败", "JSON", "json", "格式")):
        return REASON_BAD_FORMAT
    if "截断" in text:
        return REASON_TRUNCATED
    if "超时" in text or "timeout" in text.casefold():
        return REASON_TIMEOUT
    return REASON_ERROR


# ── 引擎和分批层的接入 ──────────────────────────────────────────────────────


def _engine_identity(engine: object) -> tuple[str, str]:
    model = str(getattr(engine, "_model", "") or "")
    if not model:
        name = str(getattr(engine, "engine_name", "") or "")
        model = name.split("/", 1)[1] if "/" in name else name
    base = str(getattr(engine, "_base_url", "") or "")
    host = ""
    if base:
        try:
            host = urlsplit(base if "://" in base else f"http://{base}").hostname or ""
        except ValueError:
            host = ""
    return model, host


def _payload_items(user: object) -> tuple[int, int]:
    """chat 请求的条数和折算字数：发的是 JSON 数组或带 items 的对象就按条算。"""
    text = str(user or "")
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return 1, folded_length(text)
    if isinstance(data, list):
        return len(data), folded_length(text)
    if isinstance(data, Mapping):
        for key in ("items", "texts", "entries"):
            value = data.get(key)
            if isinstance(value, list):
                return len(value), folded_length(text)
    return 1, folded_length(text)


def _new_row(frame: _Frame | None, *, default_purpose: str) -> _Row:
    purpose = _PURPOSE.get() or (frame.default_purpose if frame is not None else default_purpose)
    row = _Row(purpose=purpose)
    slot = _SLOT.get()
    if slot is not None:
        row.queue, row.concurrency = slot
        _SLOT.set(None)
    elif frame is not None and frame.kind == "scope":
        row.queue = max(0.0, row.started - frame.started)
    if frame is not None:
        row.items, row.chars = frame.items, frame.chars
    return row


def _finish_row(row: _Row, frame: _Frame | None, ledger: CallLedger) -> None:
    if frame is not None:
        frame.rows.append(row)
    else:
        ledger.record(row)
        _LAST_ROW.set(row)


def _leaf_call(method: Callable[..., Any], engine: object, args: tuple, kwargs: dict) -> Any:
    ledger = _LEDGER.get()
    if ledger is None or _ROW.get() is not None:
        return method(engine, *args, **kwargs)
    frame = _FRAME.get()
    row = _new_row(frame, default_purpose=PURPOSE_OTHER)
    row.model, row.host = _engine_identity(engine)
    system = args[0] if args else kwargs.get("system", "")
    user = args[1] if len(args) > 1 else kwargs.get("user_msg", kwargs.get("user", ""))
    if frame is None or not frame.items:
        row.items, row.chars = _payload_items(user)
    row.prompt_texts = (str(system or ""), str(user or ""))
    token = _ROW.set(row)
    try:
        answer = method(engine, *args, **kwargs)
    except BaseException as exc:
        row.ended = time.monotonic()
        row.result = RESULT_DISCARDED
        row.reason = classify_failure(exc)
        _ROW.reset(token)
        _finish_row(row, frame, ledger)
        raise
    row.ended = time.monotonic()
    row.answer_folded = folded_length(answer) if isinstance(answer, str) else None
    _ROW.reset(token)
    _finish_row(row, frame, ledger)
    return answer


@contextmanager
def _frame(kind: str, *, items: int, chars: int, texts: list[str] | None, default_purpose: str,
           engine: object | None = None) -> Iterator[None]:
    ledger = _LEDGER.get()
    if ledger is None or _ROW.get() is not None:
        yield
        return
    outer = _FRAME.get()
    own = outer is None
    if outer is None:
        frame = _Frame(kind=kind, items=items, chars=chars, texts=texts, default_purpose=default_purpose)
        token = _FRAME.set(frame)
    else:
        # 包装引擎（记忆库、故障切换、格式标记）转手给里面的引擎：记在同一段里。
        frame, token = outer, None
        if not frame.items and items:
            frame.items, frame.chars = items, chars
            frame.texts = frame.texts or texts
    before = len(frame.rows)
    started = time.monotonic()
    failure: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        if token is not None:
            _FRAME.reset(token)
        if kind != "scope" and len(frame.rows) == before:
            # 引擎自己没有「最里层」（本地 Ollama、扩展引擎）：整段算一次调用。
            row = _new_row(frame, default_purpose=default_purpose)
            row.started, row.ended = started, time.monotonic()
            if engine is not None:
                row.model, row.host = _engine_identity(engine)
            if failure is not None:
                row.result, row.reason = RESULT_DISCARDED, classify_failure(failure)
            frame.rows.append(row)
        if (
            failure is not None
            and not getattr(failure, "partial_adopted", False)
            and len(frame.rows) > before
            and frame.rows[-1].result == RESULT_ADOPTED
        ):
            # 请求本身成功，但回来的东西用不了（格式不对、条数不对）：这次调用作废。
            frame.rows[-1].result = RESULT_DISCARDED
            frame.rows[-1].reason = classify_failure(failure)
        if own:
            _SLOT.set(None)
            last_adopted = None
            for row in frame.rows:
                if row.result == RESULT_ADOPTED:
                    last_adopted = row
            for row in frame.rows:
                ledger.record(row, texts=frame.texts if row is last_adopted else None)
            if frame.rows:
                _LAST_ROW.set(frame.rows[-1])


@contextmanager
def external_call(purpose: str, *, model: str = "", base_url: str = "", items: int = 1) -> Iterator[None]:
    """不走文字引擎的模型调用（PDF 整页出图、整页复查）：整段记一行。"""
    ledger = _LEDGER.get()
    if ledger is None or _ROW.get() is not None:
        yield
        return
    row = _Row(purpose=purpose, items=int(items))
    slot = _SLOT.get()
    if slot is not None:
        row.queue, row.concurrency = slot
        _SLOT.set(None)
    row.model, row.host = _engine_identity(_Identity(model, base_url))
    token = _ROW.set(row)
    try:
        yield
    except BaseException as exc:
        row.result, row.reason = RESULT_DISCARDED, classify_failure(exc)
        raise
    finally:
        _ROW.reset(token)
        row.ended = time.monotonic()
        if row.input_tokens is None and row.output_tokens is None:
            # 出图、看图的用量没法按字数估：留空，汇总时按 0 算并标「估」。
            row.answer_folded = 0
        ledger.record(row)
        _LAST_ROW.set(row)


@dataclass
class _Identity:
    _model: str
    _base_url: str


@contextmanager
def ledger_scope(texts: Iterable[str] | None = None, *, purpose_default: str = PURPOSE_TRANSLATE) -> Iterator[None]:
    """分批层的一批：从等并发名额到核对条数。这里面出的错把那次调用记成作废。"""
    if _LEDGER.get() is None:
        yield
        return
    listed = [str(text) for text in texts] if texts is not None else None
    items = len(listed) if listed is not None else 0
    chars = folded_total(listed) if listed is not None else 0
    with _frame("scope", items=items, chars=chars, texts=listed, default_purpose=purpose_default):
        yield


def ledger_call(kind: str) -> Callable[[F], F]:
    """包引擎方法。``kind``：``leaf``（真正发请求的 ``_call_api``）、``batch``、``chat``。"""

    def decorate(method: F) -> F:
        if getattr(method, "_ledger_wrapped", False):
            return method

        if kind == "leaf":

            @wraps(method)
            def leaf(self, *args: Any, **kwargs: Any) -> Any:
                return _leaf_call(method, self, args, kwargs)

            leaf._ledger_wrapped = True  # type: ignore[attr-defined]
            return leaf  # type: ignore[return-value]

        @wraps(method)
        def outer(self, *args: Any, **kwargs: Any) -> Any:
            if _LEDGER.get() is None:
                return method(self, *args, **kwargs)
            if kind == "batch":
                raw = args[0] if args else kwargs.get("texts", [])
                texts = [str(text) for text in (raw or [])]
                items, chars, default = len(texts), folded_total(texts), PURPOSE_TRANSLATE
            else:
                user = args[1] if len(args) > 1 else kwargs.get("user", "")
                texts = None
                items, chars = _payload_items(user)
                default = PURPOSE_OTHER
            with _frame(kind, items=items, chars=chars, texts=texts, default_purpose=default, engine=self):
                return method(self, *args, **kwargs)

        outer._ledger_wrapped = True  # type: ignore[attr-defined]
        return outer  # type: ignore[return-value]

    return decorate


# ── 给人看的一行 ────────────────────────────────────────────────────────────


def _seconds_text(seconds: float) -> str:
    if seconds >= 100:
        return f"{seconds:.0f}"
    return f"{seconds:.1f}"


def format_usage_summary(data: Mapping[str, Any]) -> str:
    """细则 2.2 的那一行：只给次数和比例，不给金额。没有调用时返回空字符串。"""
    calls = int(data.get("calls") or 0)
    if calls <= 0:
        return ""
    discarded = int(data.get("discarded") or 0)
    partial = int(data.get("partial") or 0)
    share = float(data.get("discarded_share") or 0.0)
    text = f"本次 {calls:,} 次模型调用"
    parts = []
    if discarded:
        parts.append(f"{discarded:,} 次作废")
    if partial:
        parts.append(f"{partial:,} 次部分采用")
    if parts:
        percent = share * 100
        percent_text = "不到 1" if 0 < percent < 1 else f"{percent:.0f}"
        text += f"，其中 {'、'.join(parts)}，作废部分约占 {percent_text}%"
    reasons = data.get("reasons") or {}
    if isinstance(reasons, Mapping) and reasons:
        ranked = sorted(reasons.items(), key=lambda item: (-int(item[1]), str(item[0])))
        text += "（" + "、".join(
            f"{REASON_LABELS.get(str(key), str(key))} {int(count)}" for key, count in ranked
        ) + "）"
    return text + "。"


def format_timing_summary(data: Mapping[str, Any]) -> str:
    """各阶段用时一行，再加「等模型」按用途分开的时间。"""
    phases = data.get("phases") or []
    if not phases:
        return ""
    pieces = [f"{name} {_seconds_text(float(seconds))} 秒" for name, seconds in phases if float(seconds) >= 0.05]
    if not pieces:
        return ""
    text = "各阶段用时：" + "，".join(pieces)
    wait = data.get("model_wait") or {}
    total_wait = float(wait.get("total") or 0.0) if isinstance(wait, Mapping) else 0.0
    if total_wait >= 0.05:
        by_purpose = wait.get("by_purpose") or {}
        ranked = sorted(by_purpose.items(), key=lambda item: -float(item[1]))
        detail = "、".join(
            f"{PURPOSE_LABELS.get(str(purpose), str(purpose))} {_seconds_text(float(seconds))}"
            for purpose, seconds in ranked
            if float(seconds) >= 0.05
        )
        text += f"；其中等模型 {_seconds_text(total_wait)} 秒"
        if detail and len(ranked) > 1:
            text += f"（{detail}）"
    return text + "。"
