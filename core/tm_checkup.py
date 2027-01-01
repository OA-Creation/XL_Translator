"""记忆库体检：按原文分组，让「统一与复核」那个角色的模型综合判断每组词条。

以前的「清洗」只看一条条「原文 → 译文」，只会改译文。体检把同一原文的全部译法
（备注、采用方式、生效范围、来源）连同它的待裁决冲突、包含它或被它包含的相关
术语一起送给模型，一组一组判断（方案 2026-12-14 第八节，用户 10:25 确认）：

1. 该不该留在记忆库（不该留 → 删除）；
2. 自动保存、未固定条目的译文 / 备注 / 采用方式 / 生效范围是否合适；
3. 同一原文多种译法的划分会不会给翻译模型打架的提示（合并、改备注、拆分）；
4. 写法规范、跨条目一致、包含关系。

结果只是建议，进记忆库页的「体检建议」，按类型分组，有把握的默认勾选；用户采纳才写。
写之前整库备份一次；每次采纳记下改动前的样子，「撤销这次修改」能一键还原，删掉的
条目也能找回。手动维护和固定的条目默认不送；勾了「也检查手动维护的」才送，而且
建议一律默认不勾。固定的条目永远不改。

0 次调用的规则先跑：原文和译文一样（没翻）、原文只是编号/数字、原文混进了现成译文、
「第 X 节」写法不统一。命中删除的条目不再送模型。

「只查新的」：每条体检过的词条记下当时的指纹（原文、译文、备注、采用方式、范围），
下次只送指纹变了或新增的条目所在的组；「全部重查」不看指纹。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from core import tm_manager
from core.api_concurrency_control import handle_api_concurrency_limit
from core.api_scheduler import API_REQUEST_CATEGORY_NORMAL
from core.call_ledger import with_purpose
from core.language_registry import (
    append_prompt_block,
    build_target_lang_note_block_from_lang_pair,
    get_target_lang_display_from_lang_pair,
)
from core.prompt_cache import carry_meter
from core.residual_classifier import check_heading_consistency, is_section_heading_source
from core.tm_case import same_target_ignoring_initial_case
from core.tm_conflict_judge import as_int
from core.tm_text import normalize_tm_text_for_compare, normalize_tm_text_for_storage
from engines.base_engine import TranslationEngine, strip_markdown_json

ACTION_DELETE = "delete"
ACTION_MERGE = "merge"
ACTION_FIX_TARGET = "fix_target"
ACTION_FIX_NOTE = "fix_note"
ACTION_SPLIT = "split"
ACTION_FIX_USAGE = "fix_usage"
ACTION_FIX_SCOPE = "fix_scope"
# 界面按这个顺序分组显示。
ACTIONS = (
    ACTION_DELETE,
    ACTION_MERGE,
    ACTION_FIX_TARGET,
    ACTION_FIX_NOTE,
    ACTION_SPLIT,
    ACTION_FIX_USAGE,
    ACTION_FIX_SCOPE,
)
# 同一次采纳里先改字段、再拆分，最后才删：删掉的条目上不能再改别的。
_APPLY_ORDER = {
    ACTION_FIX_TARGET: 0,
    ACTION_FIX_NOTE: 1,
    ACTION_FIX_USAGE: 2,
    ACTION_FIX_SCOPE: 3,
    ACTION_SPLIT: 4,
    ACTION_MERGE: 5,
    ACTION_DELETE: 6,
}

STATUS_PENDING = "pending"
STATUS_APPLIED = "applied"
STATUS_DISMISSED = "dismissed"
STATUS_STALE = "stale"
STATUS_UNDONE = "undone"

ORIGIN_RULE = "rule"
ORIGIN_MODEL = "model"

GROUPS_PER_BATCH = 20
# 一组最多送这么多条译法、这么多条相关术语：再多就是噪声，也会把一批撑得很大。
_MAX_ENTRIES_PER_GROUP = 12
_MAX_RELATED = 6
# 「术语」：够短、能被别的原文包含的条目。
_TERM_MAX_LEN = 15

_CJK_RE = re.compile(r"[㐀-鿿豈-﫿]")
_LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)
_DIGITS_RE = re.compile(r"\d+(?:[.,]\d+)?")


class CheckupError(RuntimeError):
    """全部模型批次都失败了；规则建议和成功批次的建议照样保留。"""

    def __init__(self, message: str, summary: dict[str, Any]):
        super().__init__(message)
        self.summary = summary


@dataclass
class CheckupGroup:
    gid: int
    source_text: str
    source_hash: str
    entries: list[dict[str, Any]]
    conflicts: list[str] = field(default_factory=list)
    related: list[dict[str, str]] = field(default_factory=list)

    def editable(self) -> list[dict[str, Any]]:
        return [entry for entry in self.entries if entry["editable"]]


@dataclass
class Finding:
    entry_id: int
    action: str
    source_text: str
    old: dict[str, str]
    new: dict[str, Any]
    reason: str
    confident: bool
    origin: str
    manual: bool


# ── 读库、分组、指纹 ──────────────────────────────────────────────────────────


def _fingerprint(row: dict[str, Any]) -> str:
    raw = "\x1f".join(
        str(row.get(key) or "")
        for key in ("source_text", "target_text", "note", "usage", "scope", "pinned")
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _snapshot(row: dict[str, Any]) -> dict[str, str]:
    """体检时这条词条的样子；采纳时逐字段核对，对不上就作废。"""
    return {
        "target": str(row.get("target_text") or ""),
        "note": str(row.get("note") or ""),
        "usage": str(row.get("usage") or ""),
        "scope": str(row.get("scope") or ""),
    }


def _load_entries(lang_pair: str, include_manual: bool) -> list[dict[str, Any]]:
    with tm_manager._get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM tm_entries WHERE lang_pair = ? ORDER BY id", [lang_pair]
        ).fetchall()
    entries: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        manual = tm_manager.entry_origin(row) == tm_manager.ORIGIN_MANUAL
        item["manual"] = manual
        item["effective_usage"] = tm_manager.effective_usage(row)
        # 固定的永远不动；手动维护的只有用户勾了「也检查手动维护的」才动。
        item["editable"] = not int(item.get("pinned") or 0) and (include_manual or not manual)
        item["fingerprint"] = _fingerprint(item)
        entries.append(item)
    return entries


def _load_marks(lang_pair: str) -> dict[int, str]:
    with tm_manager._get_conn() as conn:
        rows = conn.execute(
            "SELECT entry_id, fingerprint FROM tm_checkup_marks WHERE lang_pair = ?", [lang_pair]
        ).fetchall()
    return {int(row["entry_id"]): str(row["fingerprint"]) for row in rows}


def _group_entries(entries: list[dict[str, Any]]) -> list[CheckupGroup]:
    by_hash: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        key = str(entry.get("source_hash") or "") or str(entry.get("source_text") or "")
        by_hash.setdefault(key, []).append(entry)
    groups: list[CheckupGroup] = []
    for gid, (source_hash, items) in enumerate(by_hash.items(), start=1):
        groups.append(
            CheckupGroup(
                gid=gid,
                source_text=str(items[0].get("source_text") or ""),
                source_hash=source_hash,
                entries=items,
            )
        )
    return groups


def _is_new(group: CheckupGroup, marks: dict[int, str]) -> bool:
    return any(marks.get(int(entry["id"])) != entry["fingerprint"] for entry in group.editable())


def _attach_context(groups: list[CheckupGroup], lang_pair: str) -> None:
    """给每组挂上待裁决冲突和相关术语（包含它或被它包含的短词条）。"""
    conflicts: dict[int, list[str]] = {}
    for item in tm_manager.list_conflict_candidates(lang_pair):
        entry_id = as_int(item.get("entry_id"))
        target = str(item.get("candidate_target") or "")
        if entry_id and target:
            conflicts.setdefault(entry_id, []).append(target)
    terms: list[tuple[str, str]] = []
    for group in groups:
        source = group.source_text.strip()
        if 2 <= len(source) <= _TERM_MAX_LEN:
            best = _preferred_entry(group.entries)
            if best is not None:
                terms.append((source, str(best.get("target_text") or "")))
    terms.sort(key=lambda item: -len(item[0]))
    for group in groups:
        for entry in group.entries:
            group.conflicts.extend(conflicts.get(int(entry["id"]), []))
        source = group.source_text.strip()
        related: list[dict[str, str]] = []
        for term, target in terms:
            if len(related) >= _MAX_RELATED:
                break
            if term != source and term in source:
                related.append({"source": term, "target": target})
        if len(source) <= _TERM_MAX_LEN and len(related) < _MAX_RELATED:
            longer = [
                other for other in groups
                if other is not group and source and source in other.source_text
            ]
            longer.sort(key=lambda other: len(other.source_text))
            for other in longer[: _MAX_RELATED - len(related)]:
                best = _preferred_entry(other.entries)
                if best is not None:
                    related.append(
                        {"source": other.source_text, "target": str(best.get("target_text") or "")}
                    )
        group.related = related


def _preferred_entry(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """一组里最有代表性的译法：固定 > 手动 > 没备注的通用条 > 最早的。"""
    if not entries:
        return None
    return sorted(
        entries,
        key=lambda e: (
            -int(e.get("pinned") or 0),
            0 if e.get("manual") else 1,
            1 if str(e.get("note") or "") else 0,
            int(e.get("id") or 0),
        ),
    )[0]


def collect_groups(
    lang_pair: str, *, include_manual: bool = False, only_new: bool = True
) -> tuple[list[CheckupGroup], dict[str, int]]:
    """要体检的组，以及给确认框用的数字。"""
    entries = _load_entries(lang_pair, include_manual)
    groups = [group for group in _group_entries(entries) if group.editable()]
    marks = _load_marks(lang_pair)
    new_groups = [group for group in groups if _is_new(group, marks)]
    stats = {
        "groups_all": len(groups),
        "groups_new": len(new_groups),
        "entries_all": sum(len(group.editable()) for group in groups),
        "entries_new": sum(len(group.editable()) for group in new_groups),
        "checked_before": int(bool(marks)),
    }
    return (new_groups if only_new else groups), stats


def checkup_scope(lang_pair: str, *, include_manual: bool = False) -> dict[str, int]:
    tm_manager.init_db()
    _, stats = collect_groups(lang_pair, include_manual=include_manual, only_new=True)
    stats["batches_all"] = -(-stats["groups_all"] // GROUPS_PER_BATCH)
    stats["batches_new"] = -(-stats["groups_new"] // GROUPS_PER_BATCH)
    return stats


# ── 0 次调用的规则 ────────────────────────────────────────────────────────────


def _only_code(source: str) -> bool:
    """原文只是编号、数字、单位或代号：照抄就行，不需要记忆。"""
    if _CJK_RE.search(source):
        return False
    letters = _LETTER_RE.findall(source)
    return bool(re.search(r"\d", source)) and len(letters) <= 3


def rule_findings(groups: list[CheckupGroup], lang_pair: str) -> list[Finding]:
    findings: list[Finding] = []
    deleted: set[int] = set()
    for group in groups:
        for entry in group.editable():
            source = str(entry.get("source_text") or "")
            target = str(entry.get("target_text") or "")
            reason = ""
            confident = True
            if _only_code(source):
                reason = "原文只是编号、数字或代号，翻译时照抄即可，不需要记忆。"
            elif normalize_tm_text_for_compare(source) == normalize_tm_text_for_compare(target):
                reason = "译文和原文一模一样，像是没翻译。"
                confident = bool(_CJK_RE.search(source))
            elif (
                _CJK_RE.search(source)
                and len(target) >= 4
                and not _CJK_RE.search(target)
                and normalize_tm_text_for_compare(target) in normalize_tm_text_for_compare(source)
            ):
                reason = "原文里已经带着这条译文（双语单元格），不是干净的原文。"
            if not reason:
                continue
            deleted.add(int(entry["id"]))
            findings.append(
                _finding(entry, ACTION_DELETE, {}, reason, confident, ORIGIN_RULE)
            )
    heading_entries = [
        entry
        for group in groups
        for entry in group.editable()
        if int(entry["id"]) not in deleted and is_section_heading_source(str(entry["source_text"]))
    ]
    if len(heading_entries) >= 2:
        target_lang = lang_pair.split("-", 1)[1] if "-" in lang_pair else ""
        result = check_heading_consistency(
            ((e["source_text"], e["target_text"], e["id"]) for e in heading_entries),
            target_lang=target_lang,
        )
        by_id = {int(e["id"]): e for e in heading_entries}
        for entry_id, fixed in result.fixes.items():
            entry = by_id.get(int(entry_id))
            if entry is None:
                continue
            if normalize_tm_text_for_compare(fixed) == normalize_tm_text_for_compare(
                str(entry["target_text"])
            ):
                continue
            findings.append(
                _finding(
                    entry,
                    ACTION_FIX_TARGET,
                    {"target": fixed},
                    "「第 X 节」的写法和库里多数条目不一致。",
                    True,
                    ORIGIN_RULE,
                )
            )
    return findings


def _finding(
    entry: dict[str, Any],
    action: str,
    new: dict[str, Any],
    reason: str,
    confident: bool,
    origin: str,
) -> Finding:
    manual = bool(entry.get("manual"))
    return Finding(
        entry_id=int(entry["id"]),
        action=action,
        source_text=str(entry.get("source_text") or ""),
        old=_snapshot(entry),
        new=new,
        reason=reason.strip()[:120],
        # 手动维护的条目：建议一律默认不勾，用户自己决定。
        confident=bool(confident) and not manual,
        origin=origin,
        manual=manual,
    )


# ── 模型 ────────────────────────────────────────────────────────────────────

_CHECKUP_PROMPT = """你是{lang}翻译记忆库的体检医生。记忆库保存「原文 → 译文」，翻译时把匹配的译法交给翻译模型照用；不合适的条目会让译文出错，同一原文几条译法场景说不清，会给翻译模型打架的提示，译文就不稳定。

输入是一个 JSON 数组，每个元素是一组：同一原文 source 的全部条目 entries。每条条目：
- id 编号；target 译文；note 备注（适用场景，空表示通用）；
- usage 采用方式：always 始终采用（整段相同或在句中出现都用）、scene 按场景选用（模型对照备注判断）、segment 仅整段相同时复用；
- scope 生效范围（文件名或文件夹名里要包含的文字，空表示全部）；
- origin 来源（auto 自动保存 / manual 用户维护）；used 被复用过的次数；
- locked 为 true 的条目只供参考，不能对它出任何动作。
conflicts 是还没裁决的其他译法；related 是包含这个原文或被它包含的其他词条及译法，用来检查一致性。

逐组检查，维度：
1. 该不该留在记忆库：原文混进了现成译文、原文只是编号/数字/代号、译文没翻或被截断且无法修正、带具体日期/金额/人名/文号的一次性整句（以后不会再出现）→ delete。
2. 译文：准确、符合{lang}的工程专业习惯；编号、规格、单位、型号、括号里的有效信息一律不能改动。只在明显更好时才 fix_target。
3. 备注：泛泛的「通用」「其他场景」改写成能区分的具体场景，或改成空（fix_note）。
4. 采用方式：长句子不该是 always/scene，改 segment；真正的术语短词是 segment 的，改 always（只有一个译法）或 scene（多场景）。
5. 生效范围：只绑了某个具体文件名、明显太窄的，清空（fix_scope 给空字符串）。
6. 同一原文多条译法：场景重叠或没有备注 → merge（把 id 并入 into，id 那条删掉）或 fix_note 改得互斥；一条备注其实混了两个场景 → split。
7. 写法：术语条目存词典形（不带冠词、用单数，本身是复数概念的除外）；首字母大小写不要来回改。
8. 一致性：related 里同一个术语译法不同、短词条是长词条的一部分时，两者译法要一致；不一致就对本组条目 fix_target，并在理由里点名。

动作（action）只能是：
- {{"action":"delete","id":…}}
- {{"action":"merge","id":…,"into":同组另一条的 id}}
- {{"action":"fix_target","id":…,"value":"新译文"}}
- {{"action":"fix_note","id":…,"value":"新备注，可为空"}}
- {{"action":"fix_usage","id":…,"value":"always|scene|segment"}}
- {{"action":"fix_scope","id":…,"value":"新范围，可为空"}}
- {{"action":"split","id":…,"note":"这条保留的场景","new_target":"另一场景的译法","new_note":"另一场景"}}
每个动作都要带 "reason"（一句中文，不超过 40 字，写给用户看）和 "sure"（true 有把握 / false 没把握）。没把握就写 false，宁可不出动作也不要猜。
没问题的组不用出动作。只输出一个 JSON 数组，不要任何解释或代码块标记：
[{{"group": 组编号, "actions": [ … ]}}]"""


def build_checkup_system_prompt(
    lang_pair: str, extra_prompt: str = "", custom_target_langs=None
) -> str:
    lang = get_target_lang_display_from_lang_pair(lang_pair, custom_target_langs) or "目标语言"
    prompt = _CHECKUP_PROMPT.format(lang=lang)
    if str(extra_prompt or "").strip():
        # 用户在「清洗附加要求」里写的话照样带上（整段替换的提示词不适用：输出格式不同）。
        prompt = append_prompt_block(prompt, "[用户附加要求]\n" + str(extra_prompt).strip())
    return append_prompt_block(
        prompt, build_target_lang_note_block_from_lang_pair(lang_pair, custom_target_langs)
    )


def _group_payload(group: CheckupGroup, skip_ids: set[int]) -> dict[str, Any]:
    entries = [entry for entry in group.entries if int(entry["id"]) not in skip_ids]
    entries = sorted(entries, key=lambda e: (0 if e["editable"] else 1, int(e["id"])))
    payload: dict[str, Any] = {
        "group": group.gid,
        "source": group.source_text,
        "entries": [
            {
                "id": int(entry["id"]),
                "target": str(entry.get("target_text") or ""),
                "note": str(entry.get("note") or ""),
                "usage": str(entry.get("effective_usage") or ""),
                "scope": str(entry.get("scope") or ""),
                "origin": "manual" if entry.get("manual") else "auto",
                "used": int(entry.get("use_count") or 0),
                "locked": not entry["editable"],
            }
            for entry in entries[:_MAX_ENTRIES_PER_GROUP]
        ],
    }
    if group.conflicts:
        payload["conflicts"] = list(dict.fromkeys(group.conflicts))[:5]
    if group.related:
        payload["related"] = group.related
    return payload


def _clean_text(value: object) -> str:
    return normalize_tm_text_for_storage(str(value or "")).strip()


def _digits(text: str) -> list[str]:
    return sorted(_DIGITS_RE.findall(text))


def parse_actions(raw: str, groups: list[CheckupGroup]) -> list[Finding]:
    """把模型回答变成建议；对不上号、越权、自相矛盾的一律丢掉。"""
    try:
        data = json.loads(strip_markdown_json(str(raw or "")).strip())
    except json.JSONDecodeError:
        logger.warning(f"体检回答不是 JSON，丢掉这批：{str(raw)[:200]}")
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    by_gid = {group.gid: group for group in groups}
    findings: list[Finding] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        group = by_gid.get(as_int(item.get("group")))
        actions = item.get("actions")
        if group is None or not isinstance(actions, list):
            continue
        findings.extend(_group_findings(group, [a for a in actions if isinstance(a, dict)]))
    return findings


def _group_findings(group: CheckupGroup, actions: list[dict[str, Any]]) -> list[Finding]:
    by_id = {int(entry["id"]): entry for entry in group.entries}
    notes_in_group = {str(entry.get("note") or "") for entry in group.entries}
    targets_in_group = {
        normalize_tm_text_for_compare(str(entry.get("target_text") or "")) for entry in group.entries
    }
    findings: list[Finding] = []
    seen: set[tuple[int, str]] = set()
    removed: set[int] = set()
    for action in actions:
        kind = str(action.get("action") or "").strip().lower()
        entry = by_id.get(as_int(action.get("id")))
        if kind not in ACTIONS or entry is None or not entry["editable"]:
            continue
        entry_id = int(entry["id"])
        if (entry_id, kind) in seen or entry_id in removed:
            continue
        reason = str(action.get("reason") or "").strip()
        sure = action.get("sure") is True
        new: dict[str, Any] = {}
        if kind == ACTION_DELETE:
            pass
        elif kind == ACTION_MERGE:
            into = by_id.get(as_int(action.get("into")))
            if into is None or int(into["id"]) == entry_id or int(into["id"]) in removed:
                continue
            new = {"into": int(into["id"]), "into_target": str(into.get("target_text") or "")}
        elif kind == ACTION_FIX_TARGET:
            current = str(entry.get("target_text") or "")
            value = _clean_text(action.get("value"))
            if not value or normalize_tm_text_for_compare(value) == normalize_tm_text_for_compare(current):
                continue
            if same_target_ignoring_initial_case(value, current):
                continue  # 只差首字母大小写：使用时再按位置调，不来回改。
            if _digits(value) != _digits(current):
                sure = False
                reason = (reason + "（数字和原译文不一致，请核对）").strip()
            new = {"target": value}
        elif kind == ACTION_FIX_NOTE:
            value = tm_manager.normalize_entry_note(action.get("value"))
            if value == str(entry.get("note") or "") or value in notes_in_group:
                continue
            new = {"note": value}
        elif kind == ACTION_FIX_USAGE:
            value = tm_manager.normalize_entry_usage(action.get("value"))
            if not value or value == str(entry.get("effective_usage") or ""):
                continue
            new = {"usage": value}
        elif kind == ACTION_FIX_SCOPE:
            value = tm_manager.normalize_entry_scope(action.get("value"))
            if value == str(entry.get("scope") or ""):
                continue
            new = {"scope": value}
        elif kind == ACTION_SPLIT:
            keep_note = tm_manager.normalize_entry_note(action.get("note"))
            new_note = tm_manager.normalize_entry_note(action.get("new_note"))
            new_target = _clean_text(action.get("new_target"))
            if not new_note or not new_target:
                continue
            if normalize_tm_text_for_compare(new_target) in targets_in_group:
                continue
            others = notes_in_group - {str(entry.get("note") or "")}
            if new_note in others or new_note == keep_note or (keep_note and keep_note in others):
                continue
            new = {"note": keep_note, "new_target": new_target, "new_note": new_note}
        seen.add((entry_id, kind))
        if kind in (ACTION_DELETE, ACTION_MERGE):
            removed.add(entry_id)
        findings.append(_finding(entry, kind, new, reason, sure, ORIGIN_MODEL))
    # 删掉或并掉的条目，其他动作就没意义了。
    return [
        f for f in findings
        if f.action in (ACTION_DELETE, ACTION_MERGE) or f.entry_id not in removed
    ]


@with_purpose("tm_clean")
def checkup_batch_sync(
    groups: list[CheckupGroup],
    engine: TranslationEngine,
    system_prompt: str,
    skip_ids: set[int],
) -> list[Finding]:
    payload = [_group_payload(group, skip_ids) for group in groups]
    raw = engine.chat(system=system_prompt, user=json.dumps(payload, ensure_ascii=False))
    return parse_actions(raw, groups)


def _checkup_with_scheduler(groups, engine, system_prompt, skip_ids, api_scheduler, cancel_event):
    should_stop = (lambda: bool(cancel_event and cancel_event.is_set())) if cancel_event else None
    while True:
        generation = None
        try:
            if api_scheduler is None:
                return checkup_batch_sync(groups, engine, system_prompt, skip_ids)
            with api_scheduler.slot(1, category=API_REQUEST_CATEGORY_NORMAL, should_stop=should_stop) as lease:
                generation = lease.generation
                return checkup_batch_sync(groups, engine, system_prompt, skip_ids)
        except Exception as exc:
            if api_scheduler is None:
                raise
            decision = handle_api_concurrency_limit(
                exc,
                scheduler=api_scheduler,
                request_generation=generation,
                context_label="记忆库体检",
                should_stop=should_stop,
            )
            if decision is None or not decision.should_retry:
                raise


# ── 落库 ────────────────────────────────────────────────────────────────────


def _persist(findings: Iterable[Finding], *, batch_id: str, lang_pair: str,
             groups: list[CheckupGroup]) -> int:
    """写入建议，并把 groups 记成这次查过：这些组以前留下的待处理建议作废（这次的
    规则建议除外），体检标记刷新。模型批次失败的组不进 groups，旧建议和标记都不动。"""
    entry_ids = [int(entry["id"]) for group in groups for entry in group.entries]
    rows = list(findings)
    with tm_manager._get_conn() as conn:
        for chunk in _chunks(entry_ids, 400):
            marks = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE tm_checkup_findings SET status = ?, updated_at = CURRENT_TIMESTAMP "
                f"WHERE status = ? AND batch_id != ? AND entry_id IN ({marks})",
                [STATUS_DISMISSED, STATUS_PENDING, batch_id, *chunk],
            )
        for finding in rows:
            conn.execute(
                """
                INSERT INTO tm_checkup_findings (
                    batch_id, lang_pair, entry_id, source_text, action, old_json, new_json,
                    reason, confident, origin, manual
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    batch_id,
                    lang_pair,
                    finding.entry_id,
                    finding.source_text,
                    finding.action,
                    json.dumps(finding.old, ensure_ascii=False),
                    json.dumps(finding.new, ensure_ascii=False),
                    finding.reason,
                    int(finding.confident),
                    finding.origin,
                    int(finding.manual),
                ],
            )
        for group in groups:
            for entry in group.editable():
                conn.execute(
                    """
                    INSERT INTO tm_checkup_marks (entry_id, lang_pair, fingerprint, checked_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(entry_id) DO UPDATE SET
                        lang_pair = excluded.lang_pair,
                        fingerprint = excluded.fingerprint,
                        checked_at = CURRENT_TIMESTAMP
                    """,
                    [int(entry["id"]), lang_pair, entry["fingerprint"]],
                )
    return len(rows)


def _chunks(items: list[int], size: int) -> Iterable[list[int]]:
    for index in range(0, len(items), size):
        yield items[index:index + size]


# ── 跑一次体检 ────────────────────────────────────────────────────────────────


def run_checkup(
    lang_pair: str,
    engine: TranslationEngine,
    *,
    include_manual: bool = False,
    only_new: bool = True,
    groups_per_batch: int = GROUPS_PER_BATCH,
    concurrency: int = 3,
    extra_prompt: str = "",
    custom_target_langs=None,
    cancel_event: threading.Event | None = None,
    api_scheduler=None,
    progress_callback: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, Any]:
    tm_manager.init_db()
    groups, stats = collect_groups(lang_pair, include_manual=include_manual, only_new=only_new)
    batch_id = uuid.uuid4().hex
    summary: dict[str, Any] = {
        "batch_id": batch_id,
        "groups": len(groups),
        "entries": sum(len(group.editable()) for group in groups),
        "rule_findings": 0,
        "model_findings": 0,
        "batches": 0,
        "failed_batches": 0,
        **{f"scope_{key}": value for key, value in stats.items()},
    }
    if not groups:
        return summary
    _attach_context(groups, lang_pair)

    rules = rule_findings(groups, lang_pair)
    deleted_by_rule = {f.entry_id for f in rules if f.action == ACTION_DELETE}
    model_groups = [
        group for group in groups
        if any(int(e["id"]) not in deleted_by_rule for e in group.editable())
    ]
    model_gids = {group.gid for group in model_groups}
    rule_only = [group for group in groups if group.gid not in model_gids]
    # 规则已经说了算的组现在就记成查过；要送模型的组等模型回来再记。
    summary["rule_findings"] = _persist(
        rules, batch_id=batch_id, lang_pair=lang_pair, groups=rule_only
    )

    size = max(1, int(groups_per_batch or GROUPS_PER_BATCH))
    batches = [model_groups[i:i + size] for i in range(0, len(model_groups), size)]
    summary["batches"] = len(batches)
    total_groups = len(groups)
    done_groups = len(rule_only)
    if progress_callback is not None:
        progress_callback({"done": done_groups, "total": total_groups})
    if not batches:
        return summary

    system_prompt = build_checkup_system_prompt(lang_pair, extra_prompt, custom_target_langs)
    first_error = ""
    workers = max(1, int(concurrency or 1))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        pending: dict[Any, list[CheckupGroup]] = {}
        batch_iter = iter(batches)

        def submit_next() -> None:
            if cancel_event is not None and cancel_event.is_set():
                return
            batch = next(batch_iter, None)
            if batch is None:
                return
            future = executor.submit(
                carry_meter(_checkup_with_scheduler),
                batch, engine, system_prompt, deleted_by_rule, api_scheduler, cancel_event,
            )
            pending[future] = batch

        for _ in range(min(workers, len(batches))):
            submit_next()
        while pending:
            done, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
            for future in done:
                batch = pending.pop(future)
                try:
                    findings = future.result()
                except Exception as exc:  # noqa: BLE001 - one failed batch must not drop the others.
                    logger.warning(f"体检批次失败（{len(batch)} 组）：{exc}")
                    summary["failed_batches"] += 1
                    first_error = first_error or str(exc)
                else:
                    summary["model_findings"] += _persist(
                        findings, batch_id=batch_id, lang_pair=lang_pair, groups=batch
                    )
                done_groups += len(batch)
                if progress_callback is not None:
                    progress_callback({"done": done_groups, "total": total_groups})
                submit_next()
    logger.info(
        "记忆库体检完成：{} 组 {} 条，规则建议 {}，模型建议 {}，失败批次 {}/{}".format(
            summary["groups"], summary["entries"], summary["rule_findings"],
            summary["model_findings"], summary["failed_batches"], summary["batches"],
        )
    )
    if summary["failed_batches"] and summary["failed_batches"] == summary["batches"]:
        raise CheckupError(first_error or "模型没有返回可用结论", summary)
    return summary


# ── 列表、采纳、撤销 ──────────────────────────────────────────────────────────


def _row_public(row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "batch_id": str(row["batch_id"]),
        "entry_id": int(row["entry_id"]),
        "source_text": str(row["source_text"]),
        "action": str(row["action"]),
        "old": _loads(row["old_json"]),
        "new": _loads(row["new_json"]),
        "reason": str(row["reason"] or ""),
        "confident": bool(row["confident"]),
        "origin": str(row["origin"] or ""),
        "manual": bool(row["manual"]),
        "status": str(row["status"]),
    }


def _loads(raw: object) -> dict[str, Any]:
    try:
        value = json.loads(str(raw or "") or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _still_matches(row, finding_old: dict[str, Any], action: str) -> bool:
    """词条还是体检时的样子吗（只看这个动作要动的字段）。"""
    fields = {
        ACTION_FIX_TARGET: ("target",),
        ACTION_FIX_NOTE: ("note",),
        ACTION_FIX_USAGE: ("usage",),
        ACTION_FIX_SCOPE: ("scope",),
        ACTION_SPLIT: ("note",),
        ACTION_DELETE: ("target", "note"),
        ACTION_MERGE: ("target", "note"),
    }[action]
    now = _snapshot(dict(row))
    return all(now[name] == str(finding_old.get(name) or "") for name in fields)


def expire_stale_findings(lang_pair: str | None = None) -> int:
    """对应词条已被删、被固定或被改过的待处理建议作废，免得勾了才发现写不进去。"""
    where = "status = ?"
    params: list[object] = [STATUS_PENDING]
    if lang_pair:
        where += " AND lang_pair = ?"
        params.append(lang_pair)
    expired = 0
    with tm_manager._get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, entry_id, action, old_json FROM tm_checkup_findings WHERE {where}", params
        ).fetchall()
        for row in rows:
            entry = tm_manager._fetch_entry(conn, int(row["entry_id"]))
            if (
                entry is None
                or int(entry["pinned"] or 0)
                or not _still_matches(entry, _loads(row["old_json"]), str(row["action"]))
            ):
                conn.execute(
                    "UPDATE tm_checkup_findings SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    [STATUS_STALE, int(row["id"])],
                )
                expired += 1
    return expired


def list_findings(lang_pair: str = "", *, limit: int = 2000) -> dict[str, Any]:
    tm_manager.init_db()
    expire_stale_findings(lang_pair or None)
    where = "status = ?"
    params: list[object] = [STATUS_PENDING]
    if lang_pair:
        where += " AND lang_pair = ?"
        params.append(lang_pair)
    with tm_manager._get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM tm_checkup_findings WHERE {where} ORDER BY id LIMIT ?",
            [*params, int(limit)],
        ).fetchall()
        last = conn.execute(
            "SELECT apply_id, COUNT(*) AS n FROM tm_checkup_findings "
            "WHERE status = ? AND apply_id != ''" + (" AND lang_pair = ?" if lang_pair else "")
            + " GROUP BY apply_id ORDER BY MAX(updated_at) DESC, MAX(id) DESC LIMIT 1",
            [STATUS_APPLIED, *([lang_pair] if lang_pair else [])],
        ).fetchone()
    findings = [_row_public(row) for row in rows]
    findings.sort(key=lambda f: (ACTIONS.index(f["action"]) if f["action"] in ACTIONS else 99, f["id"]))
    return {
        "findings": findings,
        "last_apply": (
            {"apply_id": str(last["apply_id"]), "count": int(last["n"])} if last is not None else None
        ),
    }


def dismiss_findings(finding_ids: list[int]) -> int:
    ids = [int(item) for item in finding_ids if int(item) > 0]
    if not ids:
        return 0
    changed = 0
    with tm_manager._get_conn() as conn:
        for chunk in _chunks(ids, 400):
            marks = ",".join("?" * len(chunk))
            cursor = conn.execute(
                f"UPDATE tm_checkup_findings SET status = ?, updated_at = CURRENT_TIMESTAMP "
                f"WHERE status = ? AND id IN ({marks})",
                [STATUS_DISMISSED, STATUS_PENDING, *chunk],
            )
            changed += int(cursor.rowcount or 0)
    return changed


def _execute(conn, finding_row, entry) -> tuple[str, dict[str, Any]]:
    """执行一条建议；返回（结果, 撤销需要的信息）。"""
    action = str(finding_row["action"])
    new = _loads(finding_row["new_json"])
    before = dict(entry)
    entry_id = int(entry["id"])
    # 采纳只改建议里的那一项，不改条目的来源：自动条目仍算自动（不会变成「手动维护」，
    # 生效方式的默认值也不跟着变）；体检标记会在采纳后刷新，下次「只查新增」不会重查它。
    word_type = str(entry["word_type"] or "")
    if action in (ACTION_DELETE, ACTION_MERGE):
        if action == ACTION_MERGE and tm_manager._fetch_entry(conn, as_int(new.get("into"))) is None:
            return "stale", {}
        conn.execute("DELETE FROM tm_entries WHERE id = ?", [entry_id])
        return "applied", {"before": before}
    if action == ACTION_SPLIT:
        new_note = str(new.get("new_note") or "")
        keep_note = str(new.get("note") or "")
        new_target = str(new.get("new_target") or "")
        lang_pair = str(entry["lang_pair"])
        source = str(entry["source_text"])
        if tm_manager._fetch_entry_by_source(conn, source, lang_pair, new_note) is not None:
            return "conflict", {}
        if keep_note != str(entry["note"] or ""):
            if tm_manager._fetch_entry_by_source(conn, source, lang_pair, keep_note) is not None:
                return "conflict", {}
            conn.execute(
                "UPDATE tm_entries SET note = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                [keep_note, entry_id],
            )
        cursor = conn.execute(
            """
            INSERT INTO tm_entries (
                source_text, source_hash, target_text, lang_pair, word_type,
                source_engine, pinned, note, usage, scope
            ) VALUES (?, ?, ?, ?, ?, 'checkup', 0, ?, ?, ?)
            """,
            [source, str(entry["source_hash"] or ""), new_target, lang_pair,
             word_type, new_note, str(entry["usage"] or ""),
             str(entry["scope"] or "")],
        )
        return "applied", {
            "before": before,
            "after": {"note": keep_note},
            "inserted_id": int(cursor.lastrowid or 0),
            "inserted": {"target": new_target, "note": new_note},
        }
    column, key = {
        ACTION_FIX_TARGET: ("target_text", "target"),
        ACTION_FIX_NOTE: ("note", "note"),
        ACTION_FIX_USAGE: ("usage", "usage"),
        ACTION_FIX_SCOPE: ("scope", "scope"),
    }[action]
    value = str(new.get(key) or "")
    if action == ACTION_FIX_TARGET:
        value = normalize_tm_text_for_storage(value)
        if not value:
            return "invalid", {}
    if action == ACTION_FIX_NOTE and tm_manager._fetch_entry_by_source(
        conn, str(entry["source_text"]), str(entry["lang_pair"]), value
    ) is not None:
        return "conflict", {}
    if action == ACTION_FIX_SCOPE:
        same = tm_manager._fetch_entry_by_source(
            conn, str(entry["source_text"]), str(entry["lang_pair"]), str(entry["note"] or ""), value
        )
        if same is not None and int(same["id"]) != entry_id:
            return "conflict", {}
    conn.execute(
        f"UPDATE tm_entries SET {column} = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        [value, entry_id],
    )
    return "applied", {"before": before, "after": {key: value}}


def apply_findings(finding_ids: list[int]) -> dict[str, Any]:
    """采纳勾选的建议。先整库备份；逐条核对词条还是体检时的样子才写。"""
    ids = list(dict.fromkeys(int(item) for item in finding_ids if int(item) > 0))
    result: dict[str, Any] = {"apply_id": "", "applied": 0, "skipped": 0, "outcomes": [], "backup": ""}
    if not ids:
        return result
    tm_manager.init_db()
    try:
        result["backup"] = tm_manager.backup_database("tm_before_checkup")
    except Exception as exc:  # noqa: BLE001 - 撤销记录仍在，备份失败不拦着写。
        logger.warning(f"体检采纳前备份记忆库失败（每条改动仍可撤销）：{exc}")
    apply_id = uuid.uuid4().hex
    result["apply_id"] = apply_id
    with tm_manager._get_conn() as conn:
        rows = []
        for chunk in _chunks(ids, 400):
            marks = ",".join("?" * len(chunk))
            rows.extend(
                conn.execute(f"SELECT * FROM tm_checkup_findings WHERE id IN ({marks})", chunk).fetchall()
            )
    rows.sort(key=lambda row: (_APPLY_ORDER.get(str(row["action"]), 9), int(row["id"])))
    for row in rows:
        outcome = _apply_one(row, apply_id)
        result["outcomes"].append({"id": int(row["id"]), "outcome": outcome})
        if outcome == "applied":
            result["applied"] += 1
        else:
            result["skipped"] += 1
    if not result["applied"]:
        result["apply_id"] = ""
    if result["skipped"]:
        logger.info(f"体检建议跳过 {result['skipped']} 条（词条已改过、已固定或已删除）")
    return result


def _apply_one(row, apply_id: str) -> str:
    if str(row["status"]) != STATUS_PENDING:
        return "done"
    with tm_manager._get_conn() as conn:
        entry = tm_manager._fetch_entry(conn, int(row["entry_id"]))
        if entry is None:
            outcome = "missing"
        elif int(entry["pinned"] or 0):
            outcome = "pinned"
        elif not _still_matches(entry, _loads(row["old_json"]), str(row["action"])):
            outcome = "stale"
        else:
            outcome, undo = _execute(conn, row, entry)
            if outcome == "applied":
                conn.execute(
                    "UPDATE tm_checkup_findings SET status = ?, apply_id = ?, undo_json = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    [STATUS_APPLIED, apply_id, json.dumps(undo, ensure_ascii=False), int(row["id"])],
                )
                _refresh_mark(conn, int(row["entry_id"]), str(row["lang_pair"]))
                if undo.get("inserted_id"):
                    _refresh_mark(conn, int(undo["inserted_id"]), str(row["lang_pair"]))
                return outcome
        if outcome in ("missing", "pinned", "stale"):
            conn.execute(
                "UPDATE tm_checkup_findings SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                [STATUS_STALE, int(row["id"])],
            )
    return outcome


def _refresh_mark(conn, entry_id: int, lang_pair: str) -> None:
    """体检自己改的条目不算「新的」：下次只查新的时不再送。"""
    entry = tm_manager._fetch_entry(conn, entry_id)
    if entry is None:
        conn.execute("DELETE FROM tm_checkup_marks WHERE entry_id = ?", [entry_id])
        return
    conn.execute(
        """
        INSERT INTO tm_checkup_marks (entry_id, lang_pair, fingerprint, checked_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(entry_id) DO UPDATE SET fingerprint = excluded.fingerprint,
            checked_at = CURRENT_TIMESTAMP
        """,
        [entry_id, lang_pair, _fingerprint(dict(entry))],
    )


_COLUMN_FOR = {"target": "target_text", "note": "note", "usage": "usage", "scope": "scope"}


def undo_apply(apply_id: str = "", finding_ids: list[int] | None = None) -> dict[str, int]:
    """撤销一次采纳（或其中几条）：倒着来，词条还是当时写进去的样子才还原。"""
    tm_manager.init_db()
    where = "status = ?"
    params: list[object] = [STATUS_APPLIED]
    if apply_id:
        where += " AND apply_id = ?"
        params.append(apply_id)
    elif finding_ids:
        ids = [int(item) for item in finding_ids]
        where += f" AND id IN ({','.join('?' * len(ids))})"
        params.extend(ids)
    else:
        return {"undone": 0, "skipped": 0}
    undone = skipped = 0
    with tm_manager._get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM tm_checkup_findings WHERE {where} ORDER BY updated_at DESC, id DESC",
            params,
        ).fetchall()
    # 采纳顺序是「先改字段、后删」，撤销反过来：先把删掉的找回来，再还原字段。
    rows.sort(key=lambda row: (-_APPLY_ORDER.get(str(row["action"]), 0), -int(row["id"])))
    for row in rows:
        if _undo_one(row):
            undone += 1
        else:
            skipped += 1
    return {"undone": undone, "skipped": skipped}


def _undo_one(row) -> bool:
    undo = _loads(row["undo_json"])
    before = undo.get("before")
    if not isinstance(before, dict):
        return False
    action = str(row["action"])
    entry_id = int(row["entry_id"])
    try:
        with tm_manager._get_conn() as conn:
            entry = tm_manager._fetch_entry(conn, entry_id)
            if action in (ACTION_DELETE, ACTION_MERGE):
                if entry is not None:
                    return False
                columns = [name for name in before if name]
                conn.execute(
                    f"INSERT INTO tm_entries ({', '.join(columns)}) "
                    f"VALUES ({', '.join('?' * len(columns))})",
                    [before[name] for name in columns],
                )
            else:
                if entry is None:
                    return False
                after = undo.get("after") or {}
                now = _snapshot(dict(entry))
                if any(now.get(key) != str(value) for key, value in after.items()):
                    return False
                if action == ACTION_SPLIT:
                    inserted_id = as_int(undo.get("inserted_id"))
                    inserted = undo.get("inserted") or {}
                    added = tm_manager._fetch_entry(conn, inserted_id) if inserted_id else None
                    if added is not None:
                        if (
                            str(added["target_text"]) != str(inserted.get("target") or "")
                            or str(added["note"] or "") != str(inserted.get("note") or "")
                        ):
                            return False
                        conn.execute("DELETE FROM tm_entries WHERE id = ?", [inserted_id])
                assignments = [f"{_COLUMN_FOR[key]} = ?" for key in after]
                values = [before.get(_COLUMN_FOR[key], "") for key in after]
                conn.execute(
                    f"UPDATE tm_entries SET {', '.join(assignments + ['word_type = ?', 'updated_at = ?'])} "
                    "WHERE id = ?",
                    [*values, before.get("word_type", ""), before.get("updated_at", ""), entry_id],
                )
            conn.execute(
                "UPDATE tm_checkup_findings SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                [STATUS_UNDONE, int(row["id"])],
            )
            _refresh_mark(conn, entry_id, str(row["lang_pair"]))
        return True
    except Exception as exc:  # noqa: BLE001 - 一条还原不了（例如同原文同备注已被重建）不拦其他条。
        logger.warning(f"体检撤销跳过一条（id={int(row['id'])}）：{exc}")
        return False
