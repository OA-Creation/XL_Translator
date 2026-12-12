"""放不下的短标签请模型按字数改短（不分格式；CAD 先用，内部开关 ``cad_shorten_to_fit``）。

图纸、表格里有明确边界的短标签（格子里的名称、「标签：数值」里的标签），译文比原文长很多时，排版只能
把字缩小，缩到默认比例以下就开始难认。这一步在写回之前，把格式算出来的可用宽度折成「最多几个字符」，
带原文、当前译文、上限再问模型一次：先去冠词、虚词，不够再用目标语言图纸上通行的缩写。

模型交回的只在这几样都对时才采用（:func:`check_shortened`）：不超上限、比原来短、数字和代号一个不少、
不带原文里没有的东西。调用方另外再按自己格式的规矩核一遍（数字检查、关键信息）。没采用的照旧用原译文，
排版照常缩，放不下进报告。

思路参考 dxft、CadTranslatePlugin 的「按长度预算重译」，两者都没有许可证，这里只按思路重写，没有搬代码。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from loguru import logger

from core.language_registry import get_target_lang_display

Send = Callable[[str, str], str]

#: 一次请求最多带几条。
BATCH = 40
# 数字（含小数点、千分位）、带数字的代号（M20、DN100、C30），改短时一个都不能丢。
_KEPT_TOKEN_RE = re.compile(r"[A-Za-z]*\d+(?:[.,]\d+)*[A-Za-z]*")

_SYSTEM = """你是工程图纸的译审。图纸上有些短标签的译文太长，放不进原来的位置，请把译文改短。

每条给你原文（source）、当前的{lang}译文（current）和最多能放几个字符（max_chars，空格也算）。
每条写一个不超过 max_chars 个字符、意思不变的{lang}译文：
1. 先去掉图纸标签用不着的冠词、介词和虚词；
2. 还是太长，再用{lang}图纸上通行的标准缩写（不许自己编缩写）；
3. 当前译文里的数字、单位、符号、代号和专有名词一个字都不许改。
不许加原文里没有的内容。改短后意思会丢的，原样交回当前译文。

只交回 JSON，格式：{{"items": [{{"id": 1, "text": "..."}}]}}"""


@dataclass(frozen=True)
class ShortenItem:
    """一条要改短的：原文、现在的译文、最多几个字符。"""

    source: str
    current: str
    max_chars: int


def _user_message(items: list[ShortenItem], document_note: str) -> str:
    payload = [
        {"id": number, "source": item.source, "current": item.current, "max_chars": item.max_chars}
        for number, item in enumerate(items, 1)
    ]
    note = f"图纸说明：{document_note.strip()}\n\n" if document_note.strip() else ""
    return note + json.dumps({"items": payload}, ensure_ascii=False)


def parse_reply(reply: str) -> dict[int, str]:
    """模型交回的 ``{"items": [{"id", "text"}]}`` → 编号 → 改短的译文；看不懂的部分丢掉。"""
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(reply[start:end + 1])
    except json.JSONDecodeError as exc:
        logger.debug(f"改短：模型交回的不是 JSON：{exc}")
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    out: dict[int, str] = {}
    for entry in items if isinstance(items, list) else ():
        if not isinstance(entry, dict):
            continue
        number, text = entry.get("id"), entry.get("text")
        if isinstance(number, int) and isinstance(text, str) and text.strip():
            out[number] = text.strip()
    return out


def check_shortened(item: ShortenItem, value: str) -> str:
    """模型交回的改短版本能不能用：能用返回空字符串，不能用返回原因。"""
    value = value.strip()
    if not value:
        return "空的"
    if len(value) > item.max_chars:
        return f"还有 {len(value)} 个字符，超过上限 {item.max_chars}"
    if len(value) >= len(item.current.strip()):
        return "没有变短"
    if "\n" in value:
        return "多出了换行"
    missing = [token for token in _KEPT_TOKEN_RE.findall(item.current) if token not in value]
    if missing:
        return f"少了数字或代号：{'、'.join(missing[:3])}"
    extra = [token for token in _KEPT_TOKEN_RE.findall(value) if token not in item.current]
    if extra:
        return f"多出了数字或代号：{'、'.join(extra[:3])}"
    return ""


def shorten_to_fit(
    items: Iterable[ShortenItem],
    *,
    target_lang: str,
    send: Send,
    document_note: str = "",
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, str]:
    """请模型把 ``items`` 改短，返回 原文 → 通过 :func:`check_shortened` 的改短译文。

    请求出错的那一批照旧用原译文（记一笔日志），不影响别的批。"""
    pending = list(items)
    system = _SYSTEM.format(lang=get_target_lang_display(target_lang) or target_lang)
    accepted: dict[str, str] = {}
    for offset in range(0, len(pending), BATCH):
        if should_stop is not None and should_stop():
            break
        batch = pending[offset:offset + BATCH]
        try:
            reply = send(system, _user_message(batch, document_note))
        except Exception as exc:  # noqa: BLE001 — 改短是锦上添花，出错照旧用原译文
            logger.warning(f"改短请求失败，这 {len(batch)} 条照旧用原译文：{exc!r}")
            continue
        answers = parse_reply(str(reply or ""))
        for number, item in enumerate(batch, 1):
            value = answers.get(number)
            if value is None:
                continue
            problem = check_shortened(item, value)
            if problem:
                logger.debug(f"改短没采用「{item.current}」→「{value}」：{problem}")
                continue
            accepted[item.source] = value.strip()
    return accepted


__all__ = ["BATCH", "ShortenItem", "check_shortened", "parse_reply", "shorten_to_fit"]
