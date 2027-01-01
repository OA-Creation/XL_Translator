"""排印规则（Q7）接进各格式流程的那一步：对一份「原文 → 译文」词典整体做归一。

规则本身在 ``core.typography_rules``；这里只管「对哪些条做、模型带回的段内格式版本跟着改、
改了几条」。统一核心（``core.translation_core.rules_text.typography``）、Excel、Word、PDF 原位替换、
CAD 都调这一份。

接入点：⑥ 修复的最后一步，所有改写译文的工序（残留修复、全文审校、标题写法归一……）之后，
关键信息核对、写进记忆库之前。记忆库里已有的译文不碰（那是用户自己定过、或上次定稿的写法）。

本模块只收文字和语言代码，不出现任何文件格式的名字（细则 14.3 第 9 条）。
"""

from __future__ import annotations

import difflib
from collections.abc import Collection, MutableMapping

from core.typography_rules import normalize_typography, pack_for

#: 不换行空格（法文 ; : ! ? 前、« » 里）。有的字体里没有这两个字（CAD 的 SHX 字体），
#: 调用方可以要求换成普通空格。
_NARROW_SPACES = {" ": " ", " ": " "}


def same_but_spaces(left: str, right: str) -> bool:
    """除了空格（含不换行空格）一字不差。句中的公式写成占位符时，两边的空格在纯文字里连在一起，
    归一和收整空格后会和带占位符的那一版不同，其余文字相同就还是同一句译文。"""
    return "".join(left.split()) == "".join(right.split())


def enabled(target_lang: str | None) -> bool:
    """本次任务要不要做排印归一：目标语言有规则包。"""
    return pack_for(target_lang) is not None


def normalize_one(value: str, target_lang: str | None, *, source_text: str = "", plain_spaces: bool = False) -> str:
    """归一一条译文；不需要改就原样返回。``plain_spaces``：加进来的不换行空格换成普通空格。"""
    result = normalize_typography(value, target_lang, source_text=source_text)
    if not result.changed:
        return value
    text = result.text
    if plain_spaces:
        # 只换这次新加的：原来就有的不换行空格（原文或模型给的）留着。
        text = _plain_new_spaces(value, text)
    return text


def apply(
    translations: MutableMapping[str, str],
    target_lang: str | None,
    *,
    skip: Collection[str] = (),
    marked: MutableMapping[str, tuple[str, str]] | None = None,
    plain_spaces: bool = False,
) -> list[str]:
    """把 ``translations`` 里的译文按目标语言归一，返回改了的原文（按词典顺序）。

    ``skip``：不碰的原文（记忆库里拿来的、已标需复核要用户看原样的……）。
    ``marked``：模型带回的段内格式版本（原文 → (发出的带标记原文, 带标记的译文)），
    纯文字版做了的条同样归一，免得两边对不上又去请模型补标记。
    """
    if not enabled(target_lang):
        return []
    skipped = set(skip)
    changed: list[str] = []
    done: list[str] = []
    for source, value in list(translations.items()):
        if source in skipped or not isinstance(value, str):
            continue
        done.append(source)
        fixed = normalize_one(value, target_lang, source_text=source, plain_spaces=plain_spaces)
        if fixed != value:
            translations[source] = fixed
            changed.append(source)
    if marked:
        for source in done:
            entry = marked.get(source)
            if not entry:
                continue
            marked_sent, marked_value = entry
            fixed = normalize_one(marked_value, target_lang, source_text=marked_sent, plain_spaces=plain_spaces)
            if fixed != marked_value:
                marked[source] = (marked_sent, fixed)
    return changed


def log_line(count: int) -> str:
    return f"{count} 段译文按目标语言的标点和空格习惯做了归一"


def _plain_new_spaces(before: str, after: str) -> str:
    if not any(ch in after for ch in _NARROW_SPACES):
        return after
    kept = sum(before.count(ch) for ch in _NARROW_SPACES)
    if not kept:
        return "".join(_NARROW_SPACES.get(ch, ch) for ch in after)
    # 原来就有不换行空格时按差异逐个换，留下原来的那几个。
    out: list[str] = []
    matcher = difflib.SequenceMatcher(a=before, b=after, autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        piece = after[j1:j2]
        if tag != "equal":
            piece = "".join(_NARROW_SPACES.get(ch, ch) for ch in piece)
        out.append(piece)
    return "".join(out)
