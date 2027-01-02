"""「按要求重译」：用户在复核小窗里说一句话，带上下文请文本翻译模型重译这一条（maple 12-06 定稿）。

- 提示词顺序同翻译（core/prompt_cache.py）：内置规则 → 补充要求 → 目标语言说明 → 返回格式 → 文档说明；
  本条内容（原文、现在的译文、复核原因、前后文、词条、之前的要求、用户原话）放在用户消息里，利于缓存；
- 模型只交两样：新译文 + 一句说明，和翻译交译文同一种编号 JSON（``{"1": 新译文, "note": 说明}``）；
  说明缺了只用译文；拿不到译文再要一次，还不行就什么都不改、交回可重试的错误；
- 新译文跑现有检查（数字、残留原文、受保护片段、始终采用词条、我的规则核对），没过的写成黄字提示，照样交回；
- 「一起改」：同一句要求套到多处，每 30 段 1 次请求，同样的编号 JSON。

不自动确定：结果放进「改成」等用户点「确定，下一条」（api/review_ask_service.py）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from core.batch_errors import ResponseParseError
from core.prompt_cache import append_context_block, compose_system

#: 一起改时每次请求最多几段。
BATCH_SIZE = 30
#: 前后各带几段。
NEIGHBOURS = 3

_FORMAT_ONE = (
    "你在帮用户修改一条已经翻好的译文。用户会用一句话提要求（多半是中文）。\n"
    "规则：\n"
    "1. 只按用户的要求改这一条译文，要求没提到的地方保持原样，不要顺手改别的；\n"
    "2. 用户只是提问、没要求改时，译文原样交回，在 note 里回答；\n"
    "3. 译文必须是完整的一整句{target}，保留原文里的数字、编号、符号和格式标记；\n"
    "4. 只输出一个 JSON 对象，不要输出解释或 markdown：{{\"1\": \"新的完整译文\", \"note\": \"一句话说明改了什么\"}}。\n"
    "note 用{note_lang}写，不超过 40 个字。"
)
_FORMAT_MANY = (
    "你在帮用户按同一个要求修改几条已经翻好的译文。\n"
    "规则：\n"
    "1. 只按用户的要求改，要求没提到的地方保持原样；\n"
    "2. 每条译文必须是完整的{target}，保留数字、编号、符号和格式标记；\n"
    "3. 只输出一个 JSON 对象，不要输出解释或 markdown：键是每条的 id，值是这一条的新译文，"
    "例如 {{\"1\": \"……\", \"2\": \"……\"}}。"
)
_RETRY_HINT = "\n\n上一次的回答读不出译文。请只输出 JSON 对象，例如 {\"1\": \"新的完整译文\", \"note\": \"说明\"}。"
_NOTE_LANGS = {"zh": "中文", "en": "English", "fr": "français"}


class AskError(RuntimeError):
    """模型没交回能用的译文（或请求出错）。``message`` 给用户看，界面写成红字并可重试。"""


class PartialAnswersError(AskError):
    """一起改到一半请求出错：``answers`` 是已经拿到的（付过钱的，要留给用户），``cause`` 是原来的错误。"""

    def __init__(self, answers: dict[str, str], cause: Exception) -> None:
        super().__init__(str(cause))
        self.answers = answers
        self.cause = cause


@dataclass
class AskInput:
    source: str
    current: str
    request: str
    target_lang: str
    target_name: str = ""
    reason: str = ""
    before: Sequence[tuple[str, str]] = ()
    after: Sequence[tuple[str, str]] = ()
    terms: Sequence[tuple[str, str]] = ()
    related: Sequence[tuple[str, str]] = ()
    rule_requirements: Sequence[str] = ()
    history: Sequence[Mapping[str, str]] = ()
    profile: str = ""
    ui_lang: str = "zh"


@dataclass
class AskAnswer:
    translation: str
    note: str = ""
    raw: str = ""
    warnings: list[dict[str, Any]] = field(default_factory=list)


def _strip_fence(raw: str) -> str:
    match = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw or "")
    return match.group(1).strip() if match else str(raw or "").strip()


def _load_object(raw: str) -> dict[str, Any] | None:
    text = _strip_fence(raw)
    candidates = [text]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    return None


def parse_one(raw: str) -> tuple[str, str] | None:
    """``{"1": 译文, "note": 说明}`` → (译文, 说明)；读不出译文返回 None。也认 translation / 单元素数组。"""
    value = _load_object(raw)
    if value is None:
        text = _strip_fence(raw)
        try:
            array = json.loads(text)
        except (TypeError, ValueError):
            return None
        if isinstance(array, list) and len(array) == 1 and isinstance(array[0], str) and array[0].strip():
            return array[0].strip(), ""
        return None
    translation = value.get("1", value.get("translation", value.get("text")))
    if isinstance(translation, dict):
        translation = translation.get("text") or translation.get("translation")
    if not isinstance(translation, str) or not translation.strip():
        return None
    note = value.get("note") or value.get("explanation") or ""
    return translation.strip(), str(note).strip() if isinstance(note, str) else ""


def parse_many(raw: str, ids: Sequence[str]) -> dict[str, str]:
    value = _load_object(raw)
    if value is None:
        return {}
    out: dict[str, str] = {}
    for key in ids:
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            out[key] = item.strip()
    return out


def _pairs_block(title: str, pairs: Sequence[tuple[str, str]]) -> str:
    lines = [f"- {a} → {b}" if b else f"- {a}" for a, b in pairs if str(a or "").strip()]
    return f"{title}\n" + "\n".join(lines) if lines else ""


def system_prompt(base: str, *, target_name: str, ui_lang: str, profile: str, many: bool = False) -> str:
    """``base``：这一页的内置规则 + 补充要求 + 目标语言说明（engine_dispatcher.get_system_prompt）。"""
    note_lang = _NOTE_LANGS.get(str(ui_lang or "zh")[:2], "中文")
    instruction = (_FORMAT_MANY if many else _FORMAT_ONE).format(target=target_name or "目标语言", note_lang=note_lang)
    prompt = append_context_block(base, f"文档说明：{profile}") if profile else base
    return compose_system(prompt, instruction)


def user_message(item: AskInput) -> str:
    parts = [
        _pairs_block("前文（原文 → 译文）：", item.before),
        f"原文：\n{item.source}",
        f"现在的译文：\n{item.current}",
        f"复核原因：{item.reason}" if item.reason else "",
        _pairs_block("后文（原文 → 译文）：", item.after),
        _pairs_block("必须采用的词条：", item.terms),
        _pairs_block("记忆库里相关的已有词条：", item.related),
        ("这一句适用的附加要求：\n" + "\n".join(f"- {text}" for text in item.rule_requirements)) if item.rule_requirements else "",
        "\n".join(
            ["之前的要求和结果："]
            + [f"- 要求：{turn.get('request', '')}；结果：{turn.get('translation', '')}" for turn in item.history]
        ) if item.history else "",
        f"用户的要求：\n{item.request}",
    ]
    return "\n\n".join(part for part in parts if part)


def _chat(engine: Any, system: str, user: str) -> str:
    """问一次。回答里没有能用的内容（比如只有思考草稿）算空回答，由调用处再问；别的错误照旧抛出。"""
    try:
        return str(engine.chat(system, user) or "")
    except ResponseParseError:
        logger.info("[按要求重译] 这次回答里没有能用的内容")
        return ""


def ask_one(engine: Any, system: str, item: AskInput) -> AskAnswer:
    """请模型重译一条。拿不到译文再要一次；两次都不行抛 :class:`AskError`。请求出错原样抛给调用方分类。"""
    user = user_message(item)
    raw = _chat(engine, system, user)
    parsed = parse_one(raw)
    if parsed is None:
        logger.info("[按要求重译] 第一次没读出译文，再要一次")
        raw = _chat(engine, system, user + _RETRY_HINT)
        parsed = parse_one(raw)
    if parsed is None:
        raise AskError("模型没有交回能用的译文，这条没有改。可以再试一次，或换个说法。")
    translation, note = parsed
    return AskAnswer(translation=translation, note=note, raw=raw)


def ask_many(
    engine: Any,
    system: str,
    *,
    request: str,
    rows: Sequence[Mapping[str, str]],
    should_stop: Callable[[], bool] = lambda: False,
) -> dict[str, str]:
    """一起改：``rows`` 每项有 key、source、current。每 30 段一次请求，返回 {key: 新译文}（缺的不在里面）。

    中途请求出错就不再往下问：已经拿到一些的抛 :class:`PartialAnswersError`，一条都没有的原样抛出。"""
    out: dict[str, str] = {}
    for start in range(0, len(rows), BATCH_SIZE):
        if should_stop():
            break
        chunk = rows[start:start + BATCH_SIZE]
        ids = [str(index + 1) for index in range(len(chunk))]
        payload = [
            {"id": ident, "text": row["source"], "translation": row["current"]} for ident, row in zip(ids, chunk, strict=True)
        ]
        user = (
            "下面每条是原文（text）和现在的译文（translation）。\n"
            + json.dumps(payload, ensure_ascii=False)
            + f"\n\n用户的要求：\n{request}"
        )
        found: dict[str, str] = {}
        failure: Exception | None = None
        try:
            found.update(parse_many(_chat(engine, system, user), ids))
            missing = [ident for ident in ids if ident not in found]
            if missing and len(missing) < len(ids):
                # 漏了几条：只把漏的再问一次。
                again = [item for item in payload if item["id"] in missing]
                found.update(parse_many(
                    _chat(engine, system, "下面每条是原文和现在的译文。\n" + json.dumps(again, ensure_ascii=False)
                          + f"\n\n用户的要求：\n{request}"),
                    missing,
                ))
            elif missing:
                found.update(parse_many(_chat(engine, system, user + _RETRY_HINT.replace('"note": "说明"', '"2": "……"')), ids))
        except Exception as exc:  # noqa: BLE001 - 先收好这一组已拿到的，下面再抛
            failure = exc
        for ident, row in zip(ids, chunk, strict=True):
            if ident in found:
                out[str(row["key"])] = found[ident]
        if failure is not None:
            if not out:
                raise failure
            raise PartialAnswersError(out, failure) from failure
    return out


# ── 检查 ────────────────────────────────────────────────


def check(
    source: str,
    translation: str,
    *,
    target_lang: str,
    source_lang: str = "auto",
    terms: Sequence[tuple[str, str]] = (),
    rules: Any = None,
    keep_terms: Sequence[str] = (),
    skip_terms: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """新译文没过的现有检查，每项 ``{"text": 带 {0} 的说法, "args": [...]}``（界面 t() 翻译）。

    ``keep_terms``：用户要求保持原文的词（不因「残留原文」「和原文一样」提示）；
    ``skip_terms``：用户这次要求改译法的词（不按记忆库里旧的始终采用词条核对）。"""
    from core.translation_filter import VALIDATION_PROFILE_STRICT, validate_translation

    warnings: list[dict[str, Any]] = []
    try:
        result = validate_translation(
            source, translation, target_lang=target_lang,
            source_lang=source_lang if source_lang and source_lang != "auto" else "zh",
            profile=VALIDATION_PROFILE_STRICT,
        )
        for issue in getattr(result, "issues", ()) or ():
            code = str(getattr(issue, "code", "") or "")
            fragments = [str(f) for f in getattr(issue, "fragments", ()) or () if str(f).strip()]
            if keep_terms and (code == "same_as_source" or code.startswith("residual")):
                continue
            if code == "missing_number":
                warnings.append({"text": "数字和原文对不上：{0}", "args": ["、".join(fragments[:6])]})
            elif code == "same_as_source":
                warnings.append({"text": "译文和原文一样，没有翻译。", "args": []})
            elif code.startswith("residual"):
                warnings.append({"text": "译文里还有没翻的原文：{0}", "args": ["、".join(fragments[:6])]})
            elif code == "empty_translation":
                warnings.append({"text": "译文是空的。", "args": []})
    except Exception as exc:  # noqa: BLE001 - 检查是附带的，出错不挡结果
        logger.debug(f"[按要求重译] 自动检查出错：{exc!r}")
    from core.tm_terms import term_applied

    skip = {str(term).casefold() for term in skip_terms}
    for term_source, term_target in terms:
        if term_source.casefold() in skip or not term_target:
            continue
        if term_applied(translation, term_target, source=term_source, target_lang=target_lang) is False:
            warnings.append({"text": "没有用记忆库里设定的译法：{0} → {1}", "args": [term_source, term_target]})
    if rules is not None:
        try:
            for fragment in rules.protected_fragments(source):
                if fragment and fragment not in translation:
                    warnings.append({"text": "受保护的片段被改了：{0}", "args": [fragment]})
            problem = str(rules.check(source, translation) or "").strip()
            if problem:
                warnings.append({"text": "没过「我的规则」核对：{0}", "args": [problem]})
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[按要求重译] 我的规则核对出错：{exc!r}")
    return warnings
