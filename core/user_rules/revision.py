"""改稿时附的上一稿和意见里，「保护片段」怎么遮。

要翻译的正文只在 ``core.user_rules.session.RuleEngine`` 一处遮，上面各层一直拿原文：前后文、「附加要求」、
命中数都按原文找。上一稿和意见是另外拼进提示词的，在拼的那一刻由这里遮。

和正文同一个片段用同一个 ⟦Rn⟧，模型才对得上。对不上的：上一稿整个不带，意见里就地换成「…」；这两种情况
模型看到的比以前少，``withheld`` 为真，调用方把改好的译文标「需复核」。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from typing import NamedTuple

from core.user_rules.names import Found
from core.user_rules.reference import HIDDEN, finder, rewrite

TOKEN_FORMAT = "⟦R{0}⟧"
TOKEN_RE = re.compile(r"⟦R(\d+)⟧")

OMITTED_NOTE = "上一稿没有通过检查。请对照原文逐项核对数字、单位、名称和漏译后重新翻译。"

#: 质量自愈的意见是固定文案，从原文、译文取来的内容都在括号里。
_FILLED_RE = re.compile(r"（[^）]*）")


class Revision(NamedTuple):
    source: str
    draft: str
    notes: list[str]
    #: 上一稿没带，或意见里有内容被换成了「…」。
    withheld: bool = False
    #: 请求里有 ⟦Rn⟧：交回的译文还带着它，就是没换回来，不能用。
    marked: bool = False


def has_marker(translation: str) -> bool:
    return TOKEN_RE.search(translation) is not None


def mask_revision(
    source: str, draft: str, notes: Sequence[str], hits: Callable[[str], Collection[str]],
    mask: Callable[[str], tuple[str, list[str]]], *, filled_only: bool = False,
) -> Revision:
    """遮好的 (原文, 上一稿, 意见)。``hits`` 找规则在一段文字里命中的片段，``mask`` 和遮正文是同一个。

    ``filled_only``：意见是程序的固定文案，只看括号里填进去的内容（保护「中铁工程局」不动「工程物理单位」）。"""
    masked, fragments = mask(source)
    parts = [part for note in notes for part in (_FILLED_RE.findall(note) if filled_only else [note])]
    others = {hit for text in (draft, *parts) for hit in hits(text)}
    if fragments:  # 原文里的片段换了写法的，认成原文那一个
        known = finder(tuple(fragments))
        others = {hit for hit in others if [(f.start, f.end) for f in known.find(hit) if f.name is not None] != [(0, len(hit))]}
    if not fragments and not others:
        return Revision(source, draft, list(notes))
    names = (*fragments, *sorted(others))
    find = finder(names).find
    used: set[int] = set()

    def in_draft(found: Found) -> str:
        """同样的片段有几个时依次用；原文里没有、比原文多、只写了一部分的都对不上。"""
        same = [] if found.name is None else [n for n, name in enumerate(fragments) if name == names[found.name]]
        number = next((n for n in same if n not in used), None)
        if number is None:
            return HIDDEN
        used.add(number)
        return TOKEN_FORMAT.format(number + 1)

    def in_note(found: Found) -> str:
        return HIDDEN if found.name is None or found.name >= len(fragments) else TOKEN_FORMAT.format(found.name + 1)

    def conceal(part: str) -> str:
        return rewrite(part, find(part), in_note)

    shown = rewrite(draft, find(draft), in_draft)
    if shown.count(HIDDEN) > draft.count(HIDDEN):
        shown = ""
    withheld = bool(draft) and not shown
    safe: list[str] = []
    for note in notes:
        hidden = _FILLED_RE.sub(lambda match: conceal(match.group(0)), note) if filled_only else conceal(note)
        withheld = withheld or hidden.count(HIDDEN) > note.count(HIDDEN)
        safe.append(hidden)
    return Revision(masked, shown, safe, withheld, bool(fragments))


def order_changed(fragments: Sequence[str], source: str, before: str, after: str) -> bool:
    """改稿后受保护片段的先后变了：可能是正常调语序，也可能是两个名称写反，程序分不清。

    和上一稿比；上一稿的片段不齐时和原文比。内容一样的片段互换不算。
    """
    if len(set(fragments)) < 2 or before == after:
        return False
    find = finder(tuple(fragments)).find
    wanted, had, now = ([fragments[f.name] for f in find(text) if f.name is not None] for text in (source, before, after))
    return now != (had if sorted(had) == sorted(wanted) else wanted)
