"""带编号返回，缺哪条补哪条（工作包 2b，细则第五节）。

以前一批的请求是字符串数组，回答也必须是等长的数组、按位置对应：模型漏一条、多一条、
并两条，整批作废，对半拆开重发。现在：

- 请求每条带编号：``[{"id": "1", "text": "…"}, …]``；
- 回答是编号到译文的对照：``{"1": "…", "2": "…"}``（每条只比数组多两个 token 左右）；
- 解析时放宽：先认编号对照，再认带编号的对象数组，最后认旧的字符串数组（只在条数完全
  一致时）；夹了解释文字、代码块标记的，从里面把 JSON 抠出来；
- 编号和问的对不上（出现没问过的编号：从 0 编、整体偏移、多出一条；或同一个编号出现两次），译文
  可能整批错位，整份不收、不猜对应关系。整批原样再问一次，还不对就一次只问一条；补问的编号不是从 1
  连着的，模型有时会自己从 1 重新编，直接改成一次只问一条。乱序照编号收；只是缺编号的照下一条补问。
  只问了一条、也只回了一条时没有别的可能，编号不对也收；
- 没有截断却缺最后一个编号：可能只是漏了最后一条，也可能是前面并了两条、后面的编号跟着往前挪，
  单看回答分不出来。整份不收、不猜，对半拆开重新问，直到每一份都答全；
- 对得上编号的先收下；缺的（漏掉的、空的）连同它前后相邻的那条再问一次（同样的提示词）。
  模型把两条并成一条时，并进去的那条译文会明显比单独再问的长，换成单独再问的那一版；
- 回答写到输出上限被截断：把已经完整的几条捞出来收下，剩下的再问；
- 再问之后还缺的，抛 :class:`PartialBatchError`，带着已经拿到的。分批层（``core.engine_dispatcher``、
  ``core.word_batching``）收下拿到的，只把缺的那几条交给原来的拆批和逐条重试。不认识这个
  错误的调用方照旧当成一批失败处理，行为和以前一样。

不认得编号格式的模型（``RETURN_LEGACY``、本地 Ollama）仍走旧的数组格式。
返回的内容是客户文件的原文和译文：报错文字里一律不带。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from core.batch_errors import NumberedParseError as NumberedParseError
from core.batch_errors import PartialBatchError as PartialBatchError
from core.batch_tiers import report_answer, report_error
from core.call_ledger import REASON_COUNT_MISMATCH, ledger_purpose, note_gap
from core.internal_switches import JSON_OUTPUT, is_enabled

# 再问时并进来的嫌疑：第一次的译文比单独再问的长这么多，就当它吞了相邻那条。【初始值】
MERGE_LENGTH_RATIO = 1.6
MERGE_MIN_EXTRA = 3  # 折算字数，至少多出这么多才算（短格子差一两个字不算）
# 单独再问的用途名（账本里「补缺条」）。
PURPOSE_GAP_FILL = "gap_fill"

_WRAPPER_KEYS = ("translations", "translation", "items", "results", "result", "data", "output")
_TRANSLATION_KEYS = ("translation", "text", "target_text", "translated")


def json_output_enabled() -> bool:
    """带编号返回时，兼容 OpenAI 的接口是否加「只返回 JSON」参数。"""
    return is_enabled(JSON_OUTPUT)


_JSON_ANSWER: ContextVar[bool] = ContextVar("numbered_json_answer", default=False)


@contextmanager
def json_answer(enabled: bool = True) -> Iterator[None]:
    """这段里发的翻译请求要服务商「只返回 JSON」（细则 5.4，开关 json_output）。"""
    token = _JSON_ANSWER.set(bool(enabled))
    try:
        yield
    finally:
        _JSON_ANSWER.reset(token)


def json_answer_requested() -> bool:
    return _JSON_ANSWER.get()


_STOP_BETWEEN: ContextVar[Callable[[], bool] | None] = ContextVar("numbered_stop_between", default=None)


@contextmanager
def stop_between_items(should_stop: Callable[[], bool] | None) -> Iterator[None]:
    """这段里编号对不上、要接着再问时，每次之前看一眼要不要停。

    给不掐断在途请求的 Word 分批层用；别的格式停止时，请求本身就会报「已取消」。
    """
    token = _STOP_BETWEEN.set(should_stop)
    try:
        yield
    finally:
        _STOP_BETWEEN.reset(token)


# ── 请求 ────────────────────────────────────────────────────────────────────


def numbered_payload(texts: Sequence[str], ids: Sequence[str]) -> str:
    return json.dumps([{"id": i, "text": t} for i, t in zip(ids, texts)], ensure_ascii=False)


# ── 解析 ────────────────────────────────────────────────────────────────────


class _IdMismatch(NumberedParseError):
    """回答的编号对不上：出现没问过的编号，或同一个编号出现两次。整份不能用。"""


class _Found(dict[str, Any]):
    """收下的 {编号: 值}；``answered`` 记着回答里出现过的编号，值是空的也算。"""

    answered: frozenset[str] = frozenset()


def _may_be_shifted(got: dict[str, Any], wanted: Sequence[str]) -> bool:
    """回答写完了却缺最后一条：可能前面并了条、后面的编号往前挪，收下的译文整体错了位。

    只回了一个编号、又不是第一条的（只回了缺的那一条），是照着问的编号写的，不算。
    """
    if len(wanted) < 2 or wanted[-1] in got:
        return False
    answered = getattr(got, "answered", frozenset())
    return not (len(answered) == 1 and wanted[0] not in answered)


class _Pairs(dict[str, Any]):
    """读出来的 JSON 对象：同一个键取第一次；``repeated`` 记着有没有重复的编号。"""

    repeated = False


def _first_wins(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = _Pairs()
    for key, value in pairs:
        if key in out:
            out.repeated = out.repeated or bool(_numbers([key]))
        else:
            out[key] = value
    return out


def _numbers(keys: Sequence[Any]) -> list[str]:
    return [key for key in (str(item).strip() for item in keys) if re.fullmatch(r"-?[0-9]+", key)]


def _check_ids(keys: Sequence[Any], wanted: set[str], *, repeated: bool = False) -> None:
    """``keys`` 里有没问过的编号，或有重复时抛 :class:`_IdMismatch`。不是数字的键（说明之类）不算编号。"""
    numbers = _numbers(keys)
    if repeated or len(set(numbers)) < len(numbers) or not wanted.issuperset(numbers):
        raise _IdMismatch("响应解析失败：回答的编号和问的对不上", ledger_reason=REASON_COUNT_MISMATCH)


_DECODER = json.JSONDecoder(object_pairs_hook=_first_wins)
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _load(raw: str) -> Any:
    """把回答读成 JSON；夹了解释文字、代码块标记的，抠出第一个完整的对象或数组。"""
    text = str(raw or "").strip()
    fenced = _FENCE_RE.search(text)
    candidates = [fenced.group(1).strip()] if fenced else []
    candidates.append(text)
    for candidate in candidates:
        try:
            return _DECODER.decode(candidate)
        except ValueError:
            pass
        for match in re.finditer(r"[\[{]", candidate):
            try:
                value, _end = _DECODER.raw_decode(candidate, match.start())
            except ValueError:
                continue
            if isinstance(value, (dict, list)) and value:
                return value
    raise NumberedParseError("响应解析失败：回答里没有可用的 JSON")


def _value_ok(value: Any, with_sources: bool) -> Any:
    """一条的值能不能用：能用返回规整后的值，不能用（空的、null、套娃）返回 None。"""
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, dict):
        if with_sources:
            translation = value.get("translation")
            if isinstance(translation, dict):
                translation = translation.get("translation")
            if isinstance(translation, str) and translation.strip():
                return value
            return None
        for key in _TRANSLATION_KEYS:
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner
    return None


def _from_object_list(items: list, wanted: set[str], with_sources: bool) -> dict[str, Any] | None:
    if not items or not all(isinstance(item, dict) and "id" in item for item in items):
        return None
    found: dict[str, Any] = {}
    for item in items:
        key = str(item.get("id")).strip()
        if key not in wanted or key in found:
            continue
        if with_sources:
            value = item if "translation" in item else {**item, "translation": item.get("text")}
        else:
            value = next((item[k] for k in _TRANSLATION_KEYS if isinstance(item.get(k), str)), None)
        value = _value_ok(value, with_sources)
        if value is not None:
            found[key] = value
    return found


def parse_numbered(raw: str, ids: Sequence[str], *, with_sources: bool = False) -> dict[str, Any]:
    """回答 → {编号: 值}。只收对得上编号、值能用的；一条都认不出来时抛 :class:`NumberedParseError`。

    认的顺序：编号对照 → 带编号的对象数组 → 旧的字符串数组（条数完全一致才认）。
    编号有没问过的或重复的，整份不收，抛 :class:`_IdMismatch`。
    """
    wanted = set(ids)
    payload = _load(raw)
    if isinstance(payload, dict) and not (set(map(str, payload)) & wanted):
        # 套了一层（{"translations": {...}}）。
        for key in _WRAPPER_KEYS:
            if isinstance(payload.get(key), (dict, list)):
                payload = payload[key]
                break
    if isinstance(payload, dict):
        keys, repeated = list(payload), getattr(payload, "repeated", False)
    elif isinstance(payload, list):
        keys, repeated = [item["id"] for item in payload if isinstance(item, dict) and "id" in item], False
    else:
        keys, repeated = [], False
    numbers = _numbers(keys)
    if len(ids) == len(numbers) == 1 and numbers[0] not in wanted and not repeated:
        # 只问了一条、只回了一条：编号不对也不会写错位置。
        only = parse_numbered(raw, numbers, with_sources=with_sources)
        return {ids[0]: value for value in only.values()}
    _check_ids(keys, wanted, repeated=repeated)
    answered = frozenset(numbers)
    if isinstance(payload, dict):
        found = _Found()
        found.answered = answered
        for key, value in payload.items():
            key = str(key).strip()
            if key in wanted and key not in found:
                usable = _value_ok(value, with_sources)
                if usable is not None:
                    found[key] = usable
        if found or set(map(str, payload)) & wanted:
            return found
        raise NumberedParseError(
            f"响应解析失败：回答里没有对得上的编号（输入 {len(ids)} 条）", ledger_reason=REASON_COUNT_MISMATCH
        )
    if isinstance(payload, list):
        listed = _from_object_list(payload, wanted, with_sources)
        if listed is not None:
            listed_found = _Found(listed)
            listed_found.answered = answered
            return listed_found
        if len(payload) == len(ids):
            found = _Found()
            for key, value in zip(ids, payload):
                usable = _value_ok(value, with_sources)
                if usable is not None:
                    found[key] = usable
            return found
        raise NumberedParseError(
            f"响应解析失败：返回的是 {len(payload)} 条的数组，输入 {len(ids)} 条", ledger_reason=REASON_COUNT_MISMATCH
        )
    raise NumberedParseError("响应解析失败：回答不是 JSON 对象或数组")


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in " \t\r\n":
        pos += 1
    return pos


def salvage_numbered(partial_text: str, ids: Sequence[str], *, with_sources: bool = False) -> dict[str, Any]:
    """被截断的回答：从头读，读到第一条不完整的为止，前面完整的几条收下。

    一条只有在它后面跟着逗号或结束括号时才算完整：值的引号刚好收住就断了的，不收。
    编号对不上的同 :func:`parse_numbered`，整份不收。
    """
    text = str(partial_text or "")
    starts = [m.start() for m in re.finditer(r"[\[{]", text)]
    if not starts:
        return {}
    wanted = set(ids)
    pos = starts[0]
    opener = text[pos]
    found = _Found()
    seen: list[str] = []
    pos += 1
    try:
        while True:
            pos = _skip_ws(text, pos)
            if pos >= len(text) or text[pos] in "]}":
                break
            if opener == "{":
                key, pos = _DECODER.raw_decode(text, pos)
                pos = _skip_ws(text, pos)
                if pos >= len(text) or text[pos] != ":":
                    break
                value, pos = _DECODER.raw_decode(text, _skip_ws(text, pos + 1))
            else:
                element, pos = _DECODER.raw_decode(text, pos)
                if not isinstance(element, dict) or "id" not in element:
                    break
                key = element.get("id")
                value = element if with_sources else next(
                    (element[k] for k in _TRANSLATION_KEYS if isinstance(element.get(k), str)), None
                )
            pos = _skip_ws(text, pos)
            if pos >= len(text) or text[pos] not in ",]}":
                break
            key = str(key).strip()
            seen.append(key)
            usable = _value_ok(value, with_sources)
            if key in wanted and key not in found and usable is not None:
                found[key] = usable
            if text[pos] != ",":
                break
            pos += 1
    except ValueError:
        pass
    _check_ids(seen, wanted)
    found.answered = frozenset(seen) & wanted
    return found


def _is_closed(partial_text: str) -> bool:
    """最外层的对象或数组有没有写到结束括号。"""
    start = re.search(r"[\[{]", partial_text)
    if start is None:
        return False
    try:
        _DECODER.raw_decode(partial_text, start.start())
    except ValueError:
        return False
    return True


# ── 一批 ────────────────────────────────────────────────────────────────────


def _is_truncated(exc: BaseException) -> bool:
    return getattr(exc, "kind", "") == "truncated"


# 流式接收时回答中途断了、太久没新内容、超了总时长（工作包 3c）：已收到的部分里完整的几条收下，
# 剩下的只补缺的。和截断不同，这不是回答太长，批大小自适应不把它算成格式失败。
_INTERRUPTED_KINDS = frozenset({"incomplete", "read_timeout", "total_timeout"})


def _is_interrupted(exc: BaseException) -> bool:
    return getattr(exc, "kind", "") in _INTERRUPTED_KINDS


def _length(value: Any) -> int:
    from core.call_ledger import folded_length

    if isinstance(value, dict):
        value = value.get("translation")
    return folded_length(value if isinstance(value, str) else "")


def _looks_merged(first: Any, again: Any) -> bool:
    """第一次的译文比单独再问的长出一大截：多半吞了相邻那条。"""
    a, b = _length(first), _length(again)
    return a >= MERGE_LENGTH_RATIO * b and a - b >= MERGE_MIN_EXTRA


def translate_numbered(
    ask: Callable[[str], str],
    texts: Sequence[str],
    *,
    with_sources: bool = False,
    label: str = "",
) -> dict[int, Any]:
    """按编号翻一批。``ask(user_message) -> 回答原文``（提示词由调用方拼好）。

    返回 {下标: 值}，每个下标都有；再问之后仍缺的抛 :class:`PartialBatchError`
    （``partial``、``missing`` 按原文给）。一条都没拿到时抛原来的错误，交给原来的整批处理。
    """
    ids = [str(i + 1) for i in range(len(texts))]
    prefix = f"{label} " if label else ""

    def request(indices: list[int], *, renumber: bool = False) -> tuple[dict[int, Any], BaseException | None, bool]:
        """返回 (收下的, 回答被截断或中途断了时的那个错误, 是不是可能整体错位)。``renumber``：这次从 1 编号，不用原来的编号。"""
        wanted = [ids[n if renumber else i] for n, i in enumerate(indices)]
        index_of = dict(zip(wanted, indices))
        user = numbered_payload([texts[i] for i in indices], wanted)
        try:
            raw = ask(user)
        except Exception as exc:
            partial_text = getattr(exc, "partial_text", "")
            if not ((_is_truncated(exc) or _is_interrupted(exc)) and partial_text):
                raise
            got = salvage_numbered(partial_text, wanted, with_sources=with_sources)
            if not got:
                raise
            # 回答其实写完了（结束括号都在），断的是后面：缺最后一条就不是断出来的，照没断的查错位。
            shifted = _is_closed(partial_text) and _may_be_shifted(got, wanted)
            return {index_of[key]: value for key, value in got.items()}, None if shifted else exc, shifted
        got = parse_numbered(raw, wanted, with_sources=with_sources)
        return {index_of[key]: value for key, value in got.items()}, None, _may_be_shifted(got, wanted)

    def one_by_one(indices: list[int]) -> tuple[dict[int, Any], BaseException | None]:
        """一次只问一条，译文不可能写到别的句子上。认不出来的跳过；请求本身出错（断网、停止、没额度）就停下。"""
        got: dict[int, Any] = {}
        failed: BaseException | None = None
        should_stop = _STOP_BETWEEN.get()
        for i in indices:
            if should_stop is not None and should_stop():
                break
            try:
                got.update(request([i], renumber=True)[0])
            except NumberedParseError as exc:
                failed = exc
            except Exception as exc:  # noqa: BLE001 - keep what we have; the caller retries the rest
                return got, exc
        return got, failed

    def in_halves(indices: list[int]) -> tuple[dict[int, Any], BaseException | None]:
        """对半拆开重新问；只收答全了的那一半，没答全的再拆，拆到一条为止。

        答全了就没有并条后往前挪的余地。漏一条时比逐条问省得多。请求本身出错就停下，已有的留着。
        """
        got: dict[int, Any] = {}
        failed: BaseException | None = None
        should_stop = _STOP_BETWEEN.get()
        middle = (len(indices) + 1) // 2
        for part in (indices[:middle], indices[middle:]):
            if not part or (should_stop is not None and should_stop()):
                break
            try:
                answer, error, _ = request(part, renumber=True)
            except NumberedParseError as exc:
                answer, error = {}, exc
            except Exception as exc:  # noqa: BLE001 - keep what we have; the caller retries the rest
                return got, exc
            if len(part) > 1 and len(answer) < len(part) and (error is None or isinstance(error, NumberedParseError)):
                answer, error = in_halves(part)
            got.update(answer)
            failed = error or failed
            if error is not None and not isinstance(error, NumberedParseError):
                break
        return got, failed

    every = list(range(len(texts)))

    def finish(found: dict[int, Any], error: BaseException | None) -> dict[int, Any]:
        """都有了就交回；还缺的抛 :class:`PartialBatchError`，带着已经拿到的。"""
        still = [i for i in every if i not in found]
        got_texts = {texts[i] for i in found}
        missing_texts = list(dict.fromkeys(texts[i] for i in still if texts[i] not in got_texts))
        if not missing_texts:
            return found  # 都有了，或缺的只是重复的原文，另一处已经译了
        raise PartialBatchError(
            f"{prefix}有 {len(missing_texts)} 条没有返回译文（共 {len(texts)} 条），其余已收下",
            partial={texts[i]: value for i, value in found.items()},
            missing=missing_texts,
        ) from error

    try:
        try:
            found, cut, shifted = request(every)
        except _IdMismatch as exc:
            report_error(exc)  # 批大小看的是第一次回答，后面再报的不算
            should_stop = _STOP_BETWEEN.get()
            if should_stop is not None and should_stop():
                raise
            found, cut, shifted = request(every)  # 多半是偶然编错，再问一次比逐条问省
    except _IdMismatch as exc:
        found, error = one_by_one(every) if len(every) > 1 else ({}, None)
        if not found:
            raise error or exc
        return finish(found, error)
    except Exception as exc:
        report_error(exc)
        raise
    truncated = cut is not None and _is_truncated(cut)
    # 截断和中途断了一样：缺的是末尾一段，不是并条，只问缺的。
    tail_missing = cut is not None
    missing = [i for i in every if i not in found]
    # 批大小自适应（工作包 3b）看的是第一次回答：截断、缺一半以上算格式失败。
    # 中途断了、超时不是回答格式的问题，照原来的算法（这一批不算数）。
    if cut is not None and not truncated:
        report_error(cut)
    else:
        report_answer(len(missing), len(texts), truncated=truncated)
    if not missing:
        return found
    if not found:
        raise NumberedParseError(
            f"{prefix}响应解析失败：{len(texts)} 条一条都没有对上编号", ledger_reason=REASON_COUNT_MISMATCH
        )
    note_gap(len(missing), len(texts), truncated=truncated)
    if shifted:
        with ledger_purpose(PURPOSE_GAP_FILL):
            found, failed = in_halves(every)
        if not found and failed is not None:
            raise failed
        return finish(found, failed)
    # 缺的连同前后相邻的再问一次：模型并条时，吞了别人的那条就在缺的旁边。截断时缺的是末尾
    # 一段，不是并条，只问缺的。
    neighbours: set[int] = set()
    if not tail_missing:
        for i in missing:
            neighbours.update(j for j in (i - 1, i + 1) if j in found)
    again_indices = sorted(set(missing) | neighbours)
    again: dict[int, Any] = {}
    error: BaseException | None = None
    try:
        with ledger_purpose(PURPOSE_GAP_FILL):
            try:
                again, _, shifted = request(again_indices)
                if shifted:
                    again, error = in_halves(again_indices)
            except _IdMismatch:
                again, error = one_by_one(again_indices)
    except Exception as exc:  # noqa: BLE001 - what we already have is kept; the caller retries the rest
        error = exc
    for i in neighbours:
        if i in again and _looks_merged(found[i], again[i]):
            found[i] = again[i]
    for i in missing:
        if i in again:
            found[i] = again[i]
    return finish(found, error)
