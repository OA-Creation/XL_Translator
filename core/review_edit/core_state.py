"""核心定稿那一刻的状态：怎么拍下来、写回时怎么原样放回去。

核心（``core.translation_core``）翻完以后，执行器往下走写文件、成品体检、报告，读的都是核心留下的
东西：任务（或文件）上的译文表和来源、复核标记、质量报告条目，核心向执行器要过的那几个集合，
执行器自己身上被改过的计数，还有段内格式标记的记录。这里不去一个个认它们，而是：

- 任务、文件状态：凡是能存下来的字段都拍下；
- 核心那层壳：凡是能存下来的字段都拍下（集合、字典和执行器共用，放回时原地换内容）；
- 执行器：核心前后对比，变了的字段拍下；
- 段内格式标记引擎：只拍它记下的那几张表，不拍里面包着的模型。

写回时核心不再翻译，把这些放回去，再按用户的修改改译文、去掉那一段的复核标记。
"""

from __future__ import annotations

import pickle
import re
from collections.abc import Iterable, Mapping
from typing import Any

from loguru import logger

#: 不拍的字段：对象引用、会话、模型、锁。
_SKIP = frozenset({
    "shell", "runner", "job", "engine", "session", "term_session", "mark_engine", "host", "service",
    "term_memory", "settings", "stop_event", "scheduler", "shared_scheduler", "api_scheduler",
    "batch_sizer", "model_config", "strong_retry", "model_source_results_lock", "note_stop",
    "note_stop_without_discarding", "on_recovery_pool", "context_pack", "unit_order", "item", "units",
    "rate_limited", "_queue", "_thread", "_stop_event", "_lock", "_inline_mark_engine",
})
_PLAIN = (dict, set, frozenset, list, tuple, str, int, float, bool, type(None))
#: 段内格式标记引擎（core.word_inline_marks.InlineMarkEngine）里要拍的表。
MARK_ENGINE_FIELDS = (
    "_marked_sources", "marked_translations", "partial_translations", "outcomes", "parts", "_part_texts",
    "_part_results",
)


def _dumps(value: Any) -> bytes | None:
    try:
        return pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception as exc:  # noqa: BLE001 - 拍不下的字段不是数据（引擎、线程、文件句柄）
        logger.trace(f"[复核译文] 跳过拍不下的字段：{exc!r}")
        return None


def _fields(obj: Any) -> Mapping[str, Any]:
    state = getattr(obj, "__dict__", None)
    return state if isinstance(state, dict) else {}


def capture(obj: Any, *, plain_only: bool = False) -> dict[str, bytes]:
    """``obj`` 上能存下来的字段（拍成字节，后面比较、存盘都用它）。"""
    out: dict[str, bytes] = {}
    for name, value in list(_fields(obj).items()):
        if name in _SKIP or callable(value) and not isinstance(value, _PLAIN):
            continue
        if plain_only and not isinstance(value, _PLAIN):
            continue
        data = _dumps(value)
        if data is not None:
            out[name] = data
    return out


def changed(before: Mapping[str, bytes], after: Mapping[str, bytes]) -> dict[str, bytes]:
    return {name: data for name, data in after.items() if before.get(name) != data}


def restore(obj: Any, fields: Mapping[str, bytes]) -> None:
    """放回去。集合、字典、列表原地换内容：执行器手里拿着的是同一个对象。"""
    state = _fields(obj)
    for name, data in fields.items():
        value = pickle.loads(data)
        current = state.get(name)
        if isinstance(current, (set, dict, list)) and type(current) is type(value):
            current.clear()
            if isinstance(current, list):
                current.extend(value)
            else:
                current.update(value)
        else:
            setattr(obj, name, value)


def capture_mark_engine(engine: Any) -> dict[str, Any] | None:
    if engine is None:
        return None
    state = _fields(engine)
    out = {}
    for name in MARK_ENGINE_FIELDS:
        if name in state:
            out[name] = pickle.loads(pickle.dumps(state[name]))
    return out


def restore_mark_engine(engine: Any, snapshot: Mapping[str, Any] | None, edited: Iterable[str]) -> None:
    if engine is None or not snapshot:
        return
    edited = set(edited)
    state = _fields(engine)
    for name, value in snapshot.items():
        value = pickle.loads(pickle.dumps(value))
        if isinstance(value, dict):
            pieces = {piece for source in edited for piece, _marked in (snapshot.get("parts") or {}).get(source, ())}
            for key in list(value):
                if key in edited or key in pieces:
                    value.pop(key, None)
        current = state.get(name)
        if isinstance(current, (set, dict)) and type(current) is type(value):
            current.clear()
            current.update(value)
        else:
            setattr(engine, name, value)


# ── 改过的那几段：译文换掉，复核记号去掉 ─────────────────


def _issue_source(issue: Mapping[str, Any]) -> str:
    for key in ("source", "source_text", "text"):
        value = issue.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


_ELLIPSIS_RE = re.compile(r"…+|\.{3,}")


def issue_is_about(issue: Any, source: str) -> bool:
    if not isinstance(issue, Mapping):
        return False
    if _issue_source(issue) == source:
        return True
    snippet = str(issue.get("snippet") or issue.get("excerpt") or "")
    if not snippet:
        return False
    if snippet == source:
        return True
    # 摘录是「开头……结尾」（Excel 用「……」，Word 报告用「......」）：开头、结尾都对得上就是这段。
    parts = [part for part in _ELLIPSIS_RE.split(snippet) if part.strip()]
    if len(parts) >= 2:
        compact = " ".join(source.split())
        head = " ".join(parts[0].split())
        tail = " ".join(parts[-1].split())
        return bool(head) and compact.startswith(head) and compact.endswith(tail)
    stem = snippet.rstrip("…").rstrip(".").rstrip()
    return snippet != stem and len(stem) >= 8 and source.startswith(stem)


class IssueIndex:
    """``issues`` 里第一条 :func:`issue_is_about` 认得这段原文的，不必每段都把整张清单扫一遍。

    任务结束存译文表时每段原文都要找一次（几千段 × 几千条复核项，逐条比要几十秒，任务一直挂在
    「生成文件」后面收不了尾）。这里先按 :func:`issue_is_about` 能对上的几样东西给每条建索引：原文、
    整段摘录、「开头……结尾」摘录的开头和结尾、「开头…」摘录的开头。一段原文只取这几张表里的候选，
    再按清单先后用 :func:`issue_is_about` 本身确认，所以选中的和逐条扫的是同一条。
    """

    def __init__(self, issues: Iterable[Any]) -> None:
        self._issues = list(issues)
        self._exact: dict[str, int] = {}  # 原文或整段摘录 → 最早那条
        self._ends: dict[tuple[int, int], dict[tuple[str, str], list[int]]] = {}  # (开头长, 结尾长) → (开头, 结尾) → 各条
        self._stems: dict[int, dict[str, list[int]]] = {}  # 开头长 → 开头 → 各条
        for index, issue in enumerate(self._issues):
            if not isinstance(issue, Mapping):
                continue
            key = _issue_source(issue)
            if key:
                self._exact.setdefault(key, index)
            snippet = str(issue.get("snippet") or issue.get("excerpt") or "")
            if not snippet:
                continue
            self._exact.setdefault(snippet, index)
            parts = [part for part in _ELLIPSIS_RE.split(snippet) if part.strip()]
            if len(parts) >= 2:
                head, tail = " ".join(parts[0].split()), " ".join(parts[-1].split())
                self._ends.setdefault((len(head), len(tail)), {}).setdefault((head, tail), []).append(index)
                continue
            stem = snippet.rstrip("…").rstrip(".").rstrip()
            if snippet != stem and len(stem) >= 8:
                self._stems.setdefault(len(stem), {}).setdefault(stem, []).append(index)

    def first(self, source: str) -> Any | None:
        if not source:  # 空原文：没写原文的条目都算对得上，照逐条扫的老办法
            return next((issue for issue in self._issues if issue_is_about(issue, source)), None)
        found = set()
        exact = self._exact.get(source)
        if exact is not None:
            found.add(exact)
        if self._ends:
            compact = " ".join(source.split())
            for (head_size, tail_size), table in self._ends.items():
                found.update(table.get((compact[:head_size], compact[-tail_size:]), ()))
        for size, table in self._stems.items():
            found.update(table.get(source[:size], ()))
        for index in sorted(found):
            if issue_is_about(self._issues[index], source):
                return self._issues[index]
        return None


#: 装着「这段要复核 / 没翻出来」的集合，名字里带这些词。只动这些：别的集合（全部原文、已答过的）不碰。
_REVIEW_WORDS = ("review", "unresolved", "fallback", "unfinished", "echoed", "failed")


def drop_from_collections(obj: Any, sources: set[str]) -> None:
    """``obj`` 上装着「要复核 / 没翻出来」原文的集合里去掉改过的那几段。"""
    for name, value in list(_fields(obj).items()):
        if name in _SKIP or not any(word in name for word in _REVIEW_WORDS):
            continue
        if isinstance(value, set):
            value.difference_update(sources)
        elif isinstance(value, dict):
            for source in sources:
                value.pop(source, None)
