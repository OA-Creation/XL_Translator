"""看标签和约束的规则（细则 10.6 第二类）：格式贴了标签、声明了约束就生效。

这里只认翻译单元上的约束（``locked``、``protected``、``marked``）和格式写回后交回的
``OutputFile``，不认任何文件类型（契约测试 ``tests/test_translation_core_contracts.py`` 盯着）。
"""

from __future__ import annotations

import re
from pathlib import Path

from loguru import logger

from core.format_adapter import AdapterError
from core.post_write_check import PROBLEM_UNIT, STATUS_TEXT, missing_translations, source_pieces
from core.translation_core.job import FileJob
from core.typography_step import same_but_spaces
from core.translation_core.wording import PROTECT_HINT, REASON_PROTECTED
from core.user_rules.session import TOKEN_FORMAT, TOKEN_RE as RULE_TOKEN_RE, current as current_rules
from core.word_inline_marks import PLACE_MARKS_BATCH, InlineMarkEngine, place_marks, strip_marks
from engines.base_engine import engine_supports_chat
from translator_adapter import READ_BACK_OPTION, STATUS_MEMORY, STATUS_TRANSLATED, TextUnit

_TOKEN_RE = re.compile(r"⟦\s*(\d+)\s*⟧")
#: 代表公式的占位符（``<x1/>``），去掉后不留文字。
_SLOT_RE = re.compile(r"<\s*x\s*\d+\s*/\s*>", re.IGNORECASE)
_CONTROL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def has_text(value: str) -> bool:
    return any(char.isalpha() for char in value)


def same_text(left: str, right: str) -> bool:
    return " ".join(left.split()).casefold() == " ".join(right.split()).casefold()


def unit_label(unit: TextUnit) -> str:
    # context 是格式写给人看的位置（「第 3 行」）；没写才退回内部 id。
    return unit.context or unit.id


# ── 受保护片段（R2.3 遮和还、R4.4 说明、R5.10 核对） ──────────────────────────


def mask_protected(text: str, fragments: list[str]) -> tuple[str, list[str]]:
    """把 ``fragments`` 在 ``text`` 里的每一处换成 ``⟦i⟧``，返回（换好的文字, 第 i 处的原片段）。

    原文里本来就有 ``⟦`` ``⟧`` 时不做替换（标记会认错），由调用方事后核对片段是否保留。
    """
    if not fragments or "⟦" in text or "⟧" in text:
        return text, []
    pattern = re.compile("|".join(re.escape(item) for item in sorted(set(fragments), key=len, reverse=True)))
    found: list[str] = []

    def replace(match: re.Match[str]) -> str:
        found.append(match.group(0))
        return f"⟦{len(found)}⟧"

    return pattern.sub(replace, text), found


def unmask_protected(translation: str, found: list[str]) -> str | None:
    """把 ``⟦i⟧`` 换回原片段；有标记丢失、重复或多出来时返回 None。"""
    if not found:
        return translation
    seen = [int(match.group(1)) for match in _TOKEN_RE.finditer(translation)]
    if sorted(seen) != list(range(1, len(found) + 1)):
        return None
    return _TOKEN_RE.sub(lambda match: found[int(match.group(1)) - 1], translation)


def _mask_placement(
    source: str, marked: str, translation: str, spans: list[tuple[int, int]] | None,
) -> tuple[str, str, list[str]] | None:
    """按翻译时胜出的片段遮住补标记的两栏。不能确认全部遮住时不发请求。"""
    if spans is None:
        return None
    if not spans:
        return marked, translation, []
    if any("⟦R" in text for text in (source, marked, translation)):
        return None

    values = {source[start:end] for start, end in spans}
    pattern = re.compile("|".join(re.escape(item) for item in sorted(values, key=len, reverse=True)))
    # 同一个值也可能出现在规则未命中的位置。沿用全部遮住的做法，但必须覆盖每个胜出的原文位置。
    if not set(spans).issubset(match.span() for match in pattern.finditer(source)):
        return None

    def mask_field(text: str) -> tuple[str, list[str]]:
        found: list[str] = []

        def replace(match: re.Match[str]) -> str:
            found.append(match.group(0))
            return TOKEN_FORMAT.format(len(found))

        return pattern.sub(replace, text), found

    masked_source, found = mask_field(source)
    masked_marked, marked_found = mask_field(marked)
    masked_translation, translation_found = mask_field(translation)
    if not (found == marked_found == translation_found) or strip_marks(masked_marked) != masked_source:
        return None
    # 最后核对两栏正文。split 的奇数项是占位符编号，不能当成外露的数字。
    for field in (masked_source, masked_translation):
        if any(pattern.search(part) for part in RULE_TOKEN_RE.split(field)[::2]):
            return None
    return masked_marked, masked_translation, found


# ── ① 每条单元：翻不翻 ──────────────────────────────────────────────────────


def skip_locked_or_empty(job: FileJob, unit: TextUnit) -> bool:
    """R1.14：格式标为锁定的、没有文字的，原样写回。"""
    if unit.locked:
        job.skipped[unit.id] = "locked"
        return True
    if not has_text(unit.text):
        job.skipped[unit.id] = "no_text"
        return True
    return False


# ── ② 每条单元：送出前 ──────────────────────────────────────────────────────


def mask_unit(job: FileJob, unit: TextUnit) -> bool:
    """R2.3：受保护片段换成 ``⟦i⟧``。"""
    masked, found = mask_protected(unit.text, unit.protected)
    job.sent[unit.id] = masked
    if found:
        job.masks[unit.id] = found
    return False


def mark_unit(job: FileJob, unit: TextUnit) -> bool:
    """R2.1：段内格式标记随原文发出。受保护片段跨在格式标记两边时换不成同样的 ``⟦i⟧``，这一段就不带标记。"""
    masked = job.sent[unit.id]
    if unit.marked and strip_marks(unit.marked) == unit.text:
        marked, marked_found = mask_protected(unit.marked, unit.protected)
        if marked_found == job.masks.get(unit.id, []) and strip_marks(marked) == masked:
            job.marked[unit.id] = marked
            job.mark_sources.setdefault(masked, marked)
    return False


# ── ④ 提示词 ───────────────────────────────────────────────────────────────


def wrap_marks_engine(job: FileJob) -> None:
    """R4.5 / R2.1：有带段内格式的原文时，引擎换成带标记发出、收回的那一层。"""
    if job.mark_sources:
        job.mark_engine = InlineMarkEngine(job.shell.service.engine(), job.mark_sources)


def protect_hint(job: FileJob) -> None:
    """R4.4：有换了标记的受保护片段时，告诉模型标记要原样留着。"""
    if job.masks:
        job.prompt = f"{job.prompt}\n{PROTECT_HINT}"


# ── ② 每条单元：换回 ────────────────────────────────────────────────────────


def restore_protected(job: FileJob, unit: TextUnit, sent: str, value: str | None) -> str | None:
    """R2.3 换回 + R5.10 核对：标记没原样回来的，保留原文、计入需复核。"""
    if value is not None and job.masks.get(unit.id):
        value = unmask_protected(value, job.masks[unit.id])
        if value is None:
            job.reasons[sent] = REASON_PROTECTED
    elif value is not None and unit.protected and not job.masks.get(unit.id):
        # 原文里有 ⟦ ⟧ 没法换标记：事后核对片段是否都在。
        if any(fragment not in value for fragment in unit.protected):
            value = None
            job.reasons[sent] = REASON_PROTECTED
    return value


def marked_settled(marked: str, translation: str) -> bool:
    """带标记的译文去掉标记后是不是定稿译文；带占位符的不计较空格（``same_but_spaces``）。"""
    plain = strip_marks(marked).strip()
    return plain == translation or (_SLOT_RE.search(marked) is not None and same_but_spaces(plain, translation))


def _place_requests(missing: list[tuple[str, str, str]]) -> list[list[tuple[str, str, str]]]:
    """补标记的请求：[(单元 id, 带标记原文, 译文)] → ``place_marks`` 的几批 [(键, 带标记原文, 译文)]。

    带占位符的，``place_marks`` 要用去掉标记的原文当键，才认得出每个占位符代表什么；同一批里键不能重复，
    原文一样的几处（译文可能不同）分到几批。没有占位符的照旧用单元 id。
    """
    rounds: list[list[tuple[str, str, str]]] = []
    used: list[set[str]] = []
    for unit_id, marked, translation in missing:
        key = strip_marks(marked) if _SLOT_RE.search(marked) else unit_id
        index = next((number for number, keys in enumerate(used) if key not in keys), len(rounds))
        if index == len(rounds):
            rounds.append([])
            used.append(set())
        rounds[index].append((key, marked, translation))
        used[index].add(key)
    return rounds


def attach_marks(job: FileJob) -> None:
    """R2.2：给带段内格式的单元填 ``marked_translation``。

    模型带回、去掉标记与定稿一字不差的直接用；其余（记忆库命中、另走一路翻的、标记没完整
    回来的、修复改过的）让模型只补标记（``place_marks``，与 Word 同一个），补不上的留空。
    保留原文的单元就是带标记的原文。
    """
    if not job.marked:
        return
    shell = job.shell
    by_id = {unit.id: unit for unit in job.units}
    known = job.mark_engine.marked_translations if job.mark_engine is not None else {}
    missing: list[tuple[str, str, str]] = []
    rule_masks: dict[str, list[str]] = {}
    rules = current_rules()
    for unit in job.written:
        marked_sent = job.marked.get(unit.id)
        if marked_sent is None:
            continue
        source = by_id[unit.id]
        if unit.translation == unit.text:
            unit.marked_translation = source.marked
            continue
        entry = known.get(job.sent[unit.id])
        candidate = None
        if entry is not None and entry[0] == marked_sent:
            masks = job.masks.get(unit.id)
            candidate = unmask_protected(entry[1], masks) if masks else entry[1]
        if candidate is not None and marked_settled(candidate, unit.translation):
            unit.marked_translation = candidate.strip()
        elif job.sent[unit.id] not in job.local_marks_only:
            masks = job.masks.get(unit.id, [])
            if source.protected and not masks:
                logger.info(f"[{shell.label or '扩展'}] 段内格式：受保护片段无法遮住，跳过补标记请求")
                continue
            masked_translation, found = mask_protected(unit.translation, source.protected)
            if found != masks:
                logger.info(f"[{shell.label or '扩展'}] 段内格式：保护标记无法对齐，跳过补标记请求")
                continue
            request_marked, marked_found = mask_protected(source.marked, source.protected)
            if marked_found != masks or request_marked != marked_sent:
                logger.info(f"[{shell.label or '扩展'}] 段内格式：原文标记无法对齐，跳过补标记请求")
                continue
            request_source = job.sent[unit.id]
            request_translation = masked_translation
            if rules is not None:
                # 与翻译请求一致，先遮格式占位符，再匹配可能跨过占位符的用户规则。
                masked = _mask_placement(
                    request_source, request_marked, request_translation, rules.placement_spans(request_source),
                )
                if masked is None:
                    logger.info(f"[{shell.label or '扩展'}] 段内格式：用户规则保护片段无法对齐，跳过补标记请求")
                    continue
                request_marked, request_translation, rule_masks[unit.id] = masked
            missing.append((unit.id, request_marked, request_translation))
    if not missing or shell.stop_event.is_set():
        return
    engine = shell.service.engine()
    label = shell.label or "扩展"
    requests = {unit_id: (marked, translation) for unit_id, marked, translation in missing}
    results: dict[tuple[str, str], str] = {}
    for items in _place_requests(missing):
        if shell.stop_event.is_set():
            break
        items = [item for item in items if item[1:] not in results]
        if not items:
            continue
        if engine_supports_chat(engine):
            shell.add_api_calls(-(-len(items) // PLACE_MARKS_BATCH))
        answers = place_marks(
            engine,
            items,
            should_stop=shell.stop_event.is_set,
            log=lambda message: logger.info(f"[{label}] {message}"),
        )
        results.update({(marked, text): answers[key][1] for key, marked, text in items if key in answers})
    placed = {unit_id: results[request] for unit_id, request in requests.items() if request in results}
    for unit in job.written:
        if unit.id in placed:
            result = placed[unit.id]
            if rules is not None and rule_masks.get(unit.id):
                result = rules.unmask(result, rule_masks[unit.id])
                if result is None:
                    logger.info(f"[{label}] 段内格式：补标记后无法还原用户规则保护片段")
                    continue
            masks = job.masks.get(unit.id)
            candidate = unmask_protected(result, masks) if masks else result
            if candidate is None:
                logger.info(f"[{label}] 段内格式：补标记后无法还原受保护片段")
                continue
            unit.marked_translation = candidate
    logger.info(f"[{label}] 段内格式：补标记 {len(placed)}/{len(missing)} 处")


# ── ⑤ 写出以后 ─────────────────────────────────────────────────────────────


def adapter_review(job: FileJob) -> None:
    """R5.16：格式写回时自己报的需复核，逐条进需复核清单（写进去的是译文）。

    标成 ``note`` 的只是说明（译文能用），列出来但不算需复核。只给了 ``review_count`` 的旧格式照旧只计数；两样都给时取大的。
    """
    shell, output = job.shell, job.output
    by_id = {unit.id: unit for unit in job.units}
    for item in output.review_items:
        unit = by_id.get(item.id)
        where = item.context or (unit_label(unit) if unit is not None else "")
        add = shell.add_review_note if item.note else shell.add_review
        add(job.path, where, unit.text if unit is not None else "", item.reason, kept_source=False)
    notes = sum(1 for item in output.review_items if item.note)
    job.extra_review_count += max(0, int(output.review_count) - notes, len(output.review_items) - notes)


def post_write_check(job: FileJob) -> None:
    """R5.15：重新取出写好的文件里的文字，拿到了译文却在文件里找不到的，计入需复核。

    需复核的、保留原文的已经在清单里，不再重复报。读不了成品只记一行日志，不影响交付。
    """
    shell, output = job.shell, job.output
    candidates = [
        # 有的格式写不进控制字符，写出时去掉了。
        (unit.id, _CONTROL_RE.sub("", unit.translation))
        for unit in job.written
        if unit.status in (STATUS_TRANSLATED, STATUS_MEMORY) and not same_text(unit.translation, unit.text)
    ]
    if not candidates:
        return
    try:
        # READ_BACK_OPTION：格式可以把平时不算单元、却可能写进了译文的文字（字幕里只剩数字的一条）
        # 作为锁定单元一并交回，体检按成品里真实的文字和顺序核对；不影响翻译时的取字。
        output_units = shell.host.extract(Path(output.path), {**shell.options, READ_BACK_OPTION: True})
    except (AdapterError, OSError) as exc:
        logger.warning(f"[{shell.label or '扩展'}] 成品体检读不了 {Path(output.path).name}：{exc!r}")
        shell.log("WARN", f"{job.name}：未能重新读取写好的文件做体检，请打开文件核对译文是否完整")
        return
    by_id = {unit.id: unit for unit in job.units}
    # 用 marked 把一句话拆到几处写回的单元（字幕跨条），双语成品里整句译文被各处原文隔开，按处核对。
    pieces = {unit_id: source_pieces(by_id[unit_id].marked) for unit_id, _ in candidates if unit_id in by_id}
    missing = set(
        missing_translations((_CONTROL_RE.sub("", unit.text) for unit in output_units), candidates, pieces=pieces)
    )
    if not missing:
        return
    for unit in job.written:
        if unit.id in missing:
            source = by_id[unit.id]
            shell.add_review(
                job.path, unit_label(source), source.text, f"{PROBLEM_UNIT}：{STATUS_TEXT}", kept_source=True
            )
    shell.log("WARN", f"{job.name}：写出后的文件里有 {len(missing)} 段找不到译文，已列入需复核清单")
    job.extra_review_count += len(missing)
