"""图层名作翻译上下文（开关 ``cad_layer_context``，默认关）。

图层名多半标着专业（「E-照明」「WS-给水」「A-WALL」）。同一个词在不同专业意思不同：法文 regard
在给排水是检查井、在建筑是观察窗；poste 在电气是变电所、在别处是岗位。这里按图层列出本图要翻的
短标签，随每批翻译请求附上（和表格邻居一样走 ``layout_context``），模型按所在图层的专业理解。

只列短标签（长句自己带着上下文）；图层 0、DEFPOINTS 和纯数字、单个字母的图层名不说明专业，不列。
同一个词在不同图层仍只翻一次（去重键不分图层）：要按专业分开译，得先让写回按图层找译文。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

LAYER_HEADING = (
    "图纸的图层：下面按图层列出本图要翻译的短标签，图层名多半标着专业（建筑、结构、电气、给排水、暖通……）。"
    "同一个词在不同专业意思不同时，按它所在图层的专业理解。这一段只用来理解，不要翻译："
)

# 短标签：不超过这么多字、这么多个词。
_LABEL_CHARS = 16
_LABEL_WORDS = 3
_MAX_LAYERS = 30
_PER_LAYER = 12
_MAX_CHARS = 2000
_PLAIN_LAYER_RE = re.compile(r"^(?:0|DEFPOINTS|\d+|.)$", re.IGNORECASE)


def _layer(records: Sequence[Any], index: int) -> str:
    start = index
    while start > 0 and records[start].code != 0:
        start -= 1
    for record in records[start + 1:]:
        if record.code in {0, 1001}:
            break
        if record.code == 8:
            return record.value.strip()
    return "0"


def _is_label(text: str) -> bool:
    value = " ".join(text.split())
    return bool(value) and len(value) <= _LABEL_CHARS and len(value.split()) <= _LABEL_WORDS


def layer_context_block(
    records: Sequence[Any],
    units: Sequence[Any],
    texts: Sequence[str],
    keys: Mapping[str, str] | None = None,
    plain: Callable[[str], str] = str,
) -> str:
    """按图层列出要翻的短标签，拼成附在提示词后面的一段（没有说明专业的图层就是空串）。

    ``keys``：图上的原文 → 送去翻的那句（汉字间空格去掉的）。
    """
    wanted = {text for text in texts if _is_label(text)}
    if not wanted:
        return ""
    keys = keys or {}
    by_layer: dict[str, dict[str, None]] = {}
    for unit in units:
        if not unit.record_indices:
            continue
        layer = _layer(records, unit.record_indices[0])
        if _PLAIN_LAYER_RE.match(layer):
            continue
        for run in unit.runs or ():
            text = keys.get(run.text, run.text)
            if text in wanted:
                by_layer.setdefault(layer, {})[" ".join(plain(text).split())] = None
        if not unit.runs and keys.get(unit.plain_text, unit.plain_text) in wanted:
            by_layer.setdefault(layer, {})[" ".join(plain(unit.plain_text).split())] = None
    if not by_layer:
        return ""
    lines: list[str] = []
    size = len(LAYER_HEADING)
    for layer, labels in sorted(by_layer.items(), key=lambda item: -len(item[1]))[:_MAX_LAYERS]:
        line = f"{layer}：{'、'.join(list(labels)[:_PER_LAYER])}"
        if size + len(line) + 1 > _MAX_CHARS:
            break
        lines.append(line)
        size += len(line) + 1
    return LAYER_HEADING + "\n" + "\n".join(lines) if lines else ""
