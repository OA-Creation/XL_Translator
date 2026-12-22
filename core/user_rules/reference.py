"""给模型看的参考文字（前后文、文档说明、改稿时附的上一稿和意见）里，「保护片段」怎么遮。

要翻译的正文不在这里：它只在 ``core.user_rules.session.RuleEngine`` 一处换成 ⟦Rn⟧，译后再换回来。
认名称只有 ``core.user_rules.names`` 一条规则；这里管从哪些名称找起、找到以后换成什么。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import TYPE_CHECKING

from core.user_rules.model import KIND_PROTECT, MODE_CONTAINS, MODE_EQUALS
from core.user_rules.names import Found, NameFinder

if TYPE_CHECKING:
    from core.user_rules.session import RuleSession

HIDDEN = "…"


@lru_cache(maxsize=32)
def finder(names: tuple[str, ...]) -> NameFinder:
    """同一组名称只编一次：一份文件里几千段参考文字用的是同一组。"""
    return NameFinder(names)


def written_names(rules: RuleSession) -> list[str]:
    """保护规则里直接写明的名称；正则规则没有，只能看它在文字里命中了什么。"""
    protect = [item.rule.match for item in rules.rules if item.rule.kind == KIND_PROTECT]
    return [match.value for match in protect if match.mode in (MODE_CONTAINS, MODE_EQUALS)]


def rewrite(text: str, found: Iterable[Found], label: Callable[[Found], str]) -> str:
    out, cursor = [], 0
    for item in found:
        out += (text[cursor:item.start], label(item))
        cursor = item.end
    return "".join([*out, text[cursor:]])


def hide_reference(text: str, rules: RuleSession | None, *, also: Iterable[str] = ()) -> str:
    """参考文字里受保护的名称换成「…」，换了写法、只写一部分的也换；没有保护规则时原样返回。

    找的是规则里写明的名称、规则在这段文字里命中的，和 ``also``（调用方知道的，例如这一批原文里遮掉的片段）。
    有保护规则中途停用时没法确认遮得全，返回空串：这段参考文字不要发。"""
    if not text or rules is None or not any(item.rule.kind == KIND_PROTECT for item in rules.rules):
        return text
    hits = rules.protected_names(text)
    if hits is None:
        return ""
    names = tuple(dict.fromkeys([*written_names(rules), *also, *sorted(hits)]))
    return rewrite(text, finder(names).find(text), lambda _found: HIDDEN)
