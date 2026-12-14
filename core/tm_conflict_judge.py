"""一键让模型裁决记忆库里的待裁决冲突。

同一原文，记忆库里已有译法 A，后来某次翻译又给出 B，B 就挂成一条「待裁决冲突」。
以前只能逐条手点「保留当前 / 采用候选 / 拒绝」；这里把冲突连同这条原文已有的全部
译法（备注、采用方式、生效范围、来源、是否固定）一起交给「统一与复核」那个角色
配置的模型，让它从五种结论里选一个，并写一句中文理由：

- ``keep``     保留当前：候选是错的或不如当前；
- ``use``      采用候选：候选更准；
- ``split``    两个都对、场景不同：拆成两条，各写一句能区分的备注；
- ``rewrite``  两个都不好：给出第三种译法；
- ``unsure``   拿不准：不动，留给用户。

怎么落地（方案 2026-12-14 第七节，用户 10:25 确认）：

- 自动保存、未固定的条目：直接按结论执行，结论和理由留在列表里，可整批或逐条撤销；
- 手动维护、固定的条目：只给建议（``suggested``），用户点了才执行；
- 拿不准：只记理由，冲突原样留着。

撤销按「执行时写进去的值还在」来判断：撤销前词条又被人改过，就不覆盖，报给用户。
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable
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
from core.tm_case import same_target_ignoring_initial_case
from core.tm_text import normalize_tm_text_for_storage
from engines.base_engine import TranslationEngine, strip_markdown_json

DECISION_KEEP = "keep"
DECISION_USE = "use"
DECISION_SPLIT = "split"
DECISION_REWRITE = "rewrite"
DECISION_UNSURE = "unsure"
DECISIONS = (DECISION_KEEP, DECISION_USE, DECISION_SPLIT, DECISION_REWRITE, DECISION_UNSURE)

# 裁决记录的状态：applied 已执行（可撤销）；suggested 只给了建议（手动维护 /
# 固定的条目，或拿不准）；undone 已撤销；dismissed 建议被用户自己处理掉了。
STATE_APPLIED = "applied"
STATE_SUGGESTED = "suggested"
STATE_UNDONE = "undone"
STATE_DISMISSED = "dismissed"

JUDGE_BATCH_SIZE = 20
_MAX_REASON_CHARS = 120
_MAX_NOTE_CHARS = 60
# 送给模型的同一原文其他译法最多几条：同一原文上百条场景译法时 prompt 不至于失控。
_MAX_SIBLINGS = 12


def as_int(value: object) -> int:
    """数据库行、模型回答和汇总里的数字一律宽松转成 int；转不了按 0。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, (float, str)):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


class ConflictJudgeError(RuntimeError):
    """部分或全部批次没拿到可用结论；已拿到的结论照样落地。"""

    def __init__(self, message: str, summary: dict[str, Any]):
        super().__init__(message)
        self.summary = summary


@dataclass
class ConflictCase:
    candidate_id: int
    entry_id: int
    source_text: str
    lang_pair: str
    current: dict[str, object]
    candidate_target: str
    siblings: list[dict[str, object]] = field(default_factory=list)


@dataclass
class ConflictVerdict:
    candidate_id: int
    decision: str
    reason: str
    new_target: str = ""
    current_note: str = ""
    candidate_note: str = ""


# ── 提示词 ────────────────────────────────────────────────────────────────────

_JUDGE_PROMPT = """你是{lang}翻译记忆库的审校。记忆库保存「原文 → 译文」，翻译时会把匹配的译法交给翻译模型照用。

每条输入是一处冲突：同一原文，记忆库里当前生效的译文是 current，后来一次翻译给出了不同的 candidate。others 是同一原文已有的其他条目（各自带备注，表示适用场景）。
current 里的字段：target 译文；note 备注（适用场景，空表示通用）；usage 采用方式（always 始终采用 / scene 按场景选用 / segment 仅整段相同时复用）；scope 生效范围；origin 来源（manual 用户维护 / auto 自动保存）；pinned 是否固定。

逐条判断，decision 只能是下面五个之一：
- keep：保留当前。candidate 有错、不如 current，或两者只差大小写、标点、空格。
- use：采用候选。candidate 明显更准确、更符合{lang}的专业习惯。
- split：两个译法都对，但用在不同场景（例如图纸标题栏里的简称和正文里的完整说法）。这时给 current_note 和 candidate_note 各写一句具体场景，让翻译模型能据此选对译法；两句不能相同，不能写「另一种译法」「其他场景」这类空话。只有确实存在两种场景时才选 split，同义换说法不算。
- rewrite：两个都不好。在 new_target 给出更好的译法。
- unsure：信息不够、无法判断。宁可选 unsure，不要猜。

reason 用一句简短中文说明理由（不超过 40 字），写给用户看。
只输出一个 JSON 数组，不要任何解释或代码块标记，每个元素：
{{"id": 冲突编号, "decision": "keep|use|split|rewrite|unsure", "reason": "…", "new_target": "仅 rewrite 填", "current_note": "仅 split 填", "candidate_note": "仅 split 填"}}
每个输入都必须有一条结论，id 照抄输入。"""


def build_judge_system_prompt(lang_pair: str, custom_target_langs=None) -> str:
    lang = get_target_lang_display_from_lang_pair(lang_pair, custom_target_langs) or "目标语言"
    prompt = _JUDGE_PROMPT.format(lang=lang)
    return append_prompt_block(
        prompt, build_target_lang_note_block_from_lang_pair(lang_pair, custom_target_langs)
    )


def _entry_brief(row: dict[str, object]) -> dict[str, object]:
    return {
        "target": str(row.get("target_text") or ""),
        "note": str(row.get("note") or ""),
        "usage": str(row.get("effective_usage") or ""),
        "scope": str(row.get("scope") or ""),
        "origin": str(row.get("origin") or ""),
        "pinned": bool(row.get("pinned")),
    }


def _case_payload(case: ConflictCase) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": case.candidate_id,
        "source": case.source_text,
        "current": _entry_brief(case.current),
        "candidate": case.candidate_target,
    }
    if case.siblings:
        payload["others"] = [
            {"target": str(row.get("target_text") or ""), "note": str(row.get("note") or "")}
            for row in case.siblings[:_MAX_SIBLINGS]
        ]
    return payload


# ── 收集待裁决的冲突 ──────────────────────────────────────────────────────────


def collect_conflict_cases(lang_pair: str) -> tuple[list[ConflictCase], int]:
    """取出这个语言对下要交给模型的冲突，顺手关掉不必再问模型的。

    返回 (要裁决的冲突, 不调用模型就关掉的条数)。不必再问模型的有三种：
    词条已被删除（候选无处落地）、词条现在的译文已经就是候选、两者只差首字母大小写。
    """
    pending = tm_manager.list_conflict_candidates(lang_pair)
    if not pending:
        return [], 0
    cases: list[ConflictCase] = []
    closed = 0
    with tm_manager._get_conn() as conn:
        for item in pending:
            candidate_id = as_int(item["id"])
            entry_id = as_int(item.get("entry_id"))
            candidate_target = str(item.get("candidate_target") or "")
            row = tm_manager._fetch_entry(conn, entry_id) if entry_id else None
            if row is None:
                _set_candidate_status(conn, candidate_id, "rejected")
                closed += 1
                continue
            current = tm_manager.entry_public_dict(row)
            current_target = str(current.get("target_text") or "")
            if current_target == candidate_target:
                _set_candidate_status(conn, candidate_id, "accepted")
                closed += 1
                continue
            if same_target_ignoring_initial_case(current_target, candidate_target):
                _set_candidate_status(conn, candidate_id, "keep_existing")
                closed += 1
                continue
            sibling_rows = conn.execute(
                "SELECT * FROM tm_entries WHERE lang_pair = ? AND source_hash = ? AND id != ? "
                "ORDER BY id",
                [row["lang_pair"], row["source_hash"], entry_id],
            ).fetchall()
            cases.append(
                ConflictCase(
                    candidate_id=candidate_id,
                    entry_id=entry_id,
                    source_text=str(row["source_text"] or ""),
                    lang_pair=str(row["lang_pair"] or lang_pair),
                    current=current,
                    candidate_target=candidate_target,
                    siblings=[tm_manager.entry_public_dict(item) for item in sibling_rows],
                )
            )
    return cases, closed


def _set_candidate_status(conn, candidate_id: int, status: str, *, from_status: str = "pending") -> bool:
    cursor = conn.execute(
        "UPDATE tm_conflict_candidates SET status = ?, updated_at = CURRENT_TIMESTAMP "
        "WHERE id = ? AND status = ?",
        [status, candidate_id, from_status],
    )
    return cursor.rowcount == 1


# ── 解析模型结论 ──────────────────────────────────────────────────────────────


def _clip(text: object, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value[:limit]


def parse_verdicts(raw: str, cases: list[ConflictCase]) -> list[ConflictVerdict]:
    """把模型回复解析成结论；不认识的 id、不合规的结论一律当作「拿不准」。"""
    text = strip_markdown_json(str(raw or "").strip())
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        logger.warning(f"冲突裁决响应解析失败：{text[:300]}")
        return []
    if isinstance(items, dict):
        items = items.get("results") or items.get("items") or [items]
    if not isinstance(items, list):
        return []
    by_id = {case.candidate_id: case for case in cases}
    verdicts: dict[int, ConflictVerdict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        candidate_id = as_int(item.get("id"))
        if not candidate_id:
            continue
        case = by_id.get(candidate_id)
        if case is None or candidate_id in verdicts:
            continue
        verdicts[candidate_id] = _normalize_verdict(item, case)
    return list(verdicts.values())


def _normalize_verdict(item: dict, case: ConflictCase) -> ConflictVerdict:
    decision = str(item.get("decision") or "").strip().lower()
    reason = _clip(item.get("reason"), _MAX_REASON_CHARS)
    verdict = ConflictVerdict(candidate_id=case.candidate_id, decision=decision, reason=reason)
    current_target = str(case.current.get("target_text") or "")
    if decision == DECISION_REWRITE:
        new_target = normalize_tm_text_for_storage(item.get("new_target") or "")
        if not new_target or new_target == case.source_text:
            return _unsure(verdict, "模型说两个都不好，但没给出新译法")
        if same_target_ignoring_initial_case(new_target, current_target):
            verdict.decision = DECISION_KEEP
        elif same_target_ignoring_initial_case(new_target, case.candidate_target):
            verdict.decision = DECISION_USE
        else:
            verdict.new_target = new_target
        return verdict
    if decision == DECISION_SPLIT:
        current_note = _clip(item.get("current_note"), _MAX_NOTE_CHARS)
        candidate_note = _clip(item.get("candidate_note"), _MAX_NOTE_CHARS)
        existing_note = tm_manager.normalize_entry_note(case.current.get("note"))
        if existing_note:
            # 当前条目已有备注就沿用，不让模型改掉用户或上次写下的场景说明。
            current_note = existing_note
        current_note = tm_manager.normalize_entry_note(current_note)
        candidate_note = tm_manager.normalize_entry_note(candidate_note)
        sibling_notes = {
            tm_manager.normalize_entry_note(row.get("note")) for row in case.siblings
        }
        if not current_note or not candidate_note or current_note == candidate_note:
            return _unsure(verdict, "模型说要按场景拆开，但没写出两句能区分的场景")
        if candidate_note in sibling_notes or current_note in sibling_notes:
            return _unsure(verdict, "模型给的场景和已有条目重复")
        verdict.current_note = current_note
        verdict.candidate_note = candidate_note
        return verdict
    if decision in (DECISION_KEEP, DECISION_USE, DECISION_UNSURE):
        return verdict
    return _unsure(verdict, "模型的结论无法识别")


def _unsure(verdict: ConflictVerdict, why: str) -> ConflictVerdict:
    verdict.decision = DECISION_UNSURE
    verdict.new_target = ""
    verdict.current_note = ""
    verdict.candidate_note = ""
    verdict.reason = why if not verdict.reason else f"{verdict.reason}（{why}）"
    return verdict


@with_purpose("tm_clean")
def judge_batch_sync(
    cases: list[ConflictCase],
    engine: TranslationEngine,
    system_prompt: str,
) -> list[ConflictVerdict]:
    user_msg = json.dumps([_case_payload(case) for case in cases], ensure_ascii=False)
    raw = engine.chat(system=system_prompt, user=user_msg)
    return parse_verdicts(raw, cases)


# ── 落地与撤销 ────────────────────────────────────────────────────────────────


def _auto_editable(row) -> bool:
    return row is not None and tm_manager.entry_origin(row) == tm_manager.ORIGIN_AUTO


def _insert_verdict(conn, *, batch_id: str, case: ConflictCase, verdict: ConflictVerdict,
                    state: str, undo: dict[str, object] | None) -> int:
    cursor = conn.execute(
        """
        INSERT INTO tm_conflict_verdicts (
            batch_id, candidate_id, entry_id, lang_pair, source_text, current_target,
            candidate_target, decision, reason, new_target, current_note, candidate_note,
            state, undo_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            batch_id,
            case.candidate_id,
            case.entry_id,
            case.lang_pair,
            case.source_text,
            str(case.current.get("target_text") or ""),
            case.candidate_target,
            verdict.decision,
            verdict.reason,
            verdict.new_target,
            verdict.current_note,
            verdict.candidate_note,
            state,
            json.dumps(undo, ensure_ascii=False) if undo else "",
        ],
    )
    return int(cursor.lastrowid or 0)


def _execute(conn, *, case: ConflictCase, verdict: ConflictVerdict) -> dict[str, object] | None:
    """按结论改记忆库；返回撤销所需的信息，条件不满足（词条已变）返回 None。"""
    row = tm_manager._fetch_entry(conn, case.entry_id)
    if row is None:
        return None
    current_target = str(case.current.get("target_text") or "")
    if str(row["target_text"] or "") != current_target:
        return None
    undo: dict[str, object] = {
        "entry_id": case.entry_id,
        "old_target": current_target,
        "old_note": str(row["note"] or ""),
    }
    decision = verdict.decision
    if decision == DECISION_KEEP:
        if not _set_candidate_status(conn, case.candidate_id, "keep_existing"):
            return None
        undo["candidate_status"] = "keep_existing"
        return undo
    if decision in (DECISION_USE, DECISION_REWRITE):
        new_target = case.candidate_target if decision == DECISION_USE else verdict.new_target
        updated = conn.execute(
            "UPDATE tm_entries SET target_text = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND target_text = ?",
            [new_target, case.entry_id, current_target],
        )
        if updated.rowcount != 1:
            return None
        status = "accepted" if decision == DECISION_USE else "rejected"
        if not _set_candidate_status(conn, case.candidate_id, status):
            raise _Rollback()
        undo.update({"new_target": new_target, "candidate_status": status})
        return undo
    if decision == DECISION_SPLIT:
        source_hash = str(row["source_hash"] or "")
        taken = conn.execute(
            "SELECT 1 FROM tm_entries WHERE lang_pair = ? AND source_hash = ? AND id != ? "
            "AND note IN (?, ?)",
            [case.lang_pair, source_hash, case.entry_id, verdict.current_note, verdict.candidate_note],
        ).fetchone()
        if taken is not None:
            return None
        conn.execute(
            "UPDATE tm_entries SET note = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            [verdict.current_note, case.entry_id],
        )
        cursor = conn.execute(
            """
            INSERT INTO tm_entries (
                source_text, source_hash, target_text, lang_pair, word_type,
                source_engine, pinned, note
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            [
                str(row["source_text"]),
                source_hash,
                case.candidate_target,
                case.lang_pair,
                tm_manager.AUTO_WORD_TYPE,
                "conflict_judge",
                verdict.candidate_note,
            ],
        )
        if not _set_candidate_status(conn, case.candidate_id, "accepted"):
            raise _Rollback()
        undo.update(
            {
                "new_note": verdict.current_note,
                "created_entry_id": int(cursor.lastrowid or 0),
                "created_target": case.candidate_target,
                "candidate_status": "accepted",
            }
        )
        return undo
    return None


class _Rollback(Exception):
    """在事务里中途放弃这一条：候选状态已被别处改掉。"""


def apply_verdicts(
    cases: list[ConflictCase],
    verdicts: list[ConflictVerdict],
    *,
    batch_id: str,
) -> dict[str, int]:
    """把一批结论落地；返回各类计数。没拿到结论的冲突原样留着。"""
    by_id = {verdict.candidate_id: verdict for verdict in verdicts}
    summary = {"applied": 0, "suggested": 0, "unsure": 0, "skipped": 0}
    for case in cases:
        verdict = by_id.get(case.candidate_id)
        if verdict is None:
            continue
        try:
            with tm_manager._get_conn() as conn:
                row = tm_manager._fetch_entry(conn, case.entry_id)
                if verdict.decision == DECISION_UNSURE:
                    _insert_verdict(conn, batch_id=batch_id, case=case, verdict=verdict,
                                    state=STATE_SUGGESTED, undo=None)
                    summary["unsure"] += 1
                    continue
                if not _auto_editable(row):
                    # 手动维护、固定的条目：只给建议，等用户点。
                    _insert_verdict(conn, batch_id=batch_id, case=case, verdict=verdict,
                                    state=STATE_SUGGESTED, undo=None)
                    summary["suggested"] += 1
                    continue
                undo = _execute(conn, case=case, verdict=verdict)
                if undo is None:
                    summary["skipped"] += 1
                    conn.rollback()
                    continue
                _insert_verdict(conn, batch_id=batch_id, case=case, verdict=verdict,
                                state=STATE_APPLIED, undo=undo)
                summary["applied"] += 1
        except _Rollback:
            summary["skipped"] += 1
    return summary


def apply_suggested_verdict(verdict_id: int) -> bool:
    """用户点「照建议做」：手动维护 / 固定条目上的建议，由用户确认后执行。"""
    with tm_manager._get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM tm_conflict_verdicts WHERE id = ?", [int(verdict_id)]
        ).fetchone()
        if row is None or row["state"] != STATE_SUGGESTED or row["decision"] == DECISION_UNSURE:
            return False
        entry = tm_manager._fetch_entry(conn, int(row["entry_id"] or 0))
        if entry is None:
            return False
        case = ConflictCase(
            candidate_id=int(row["candidate_id"]),
            entry_id=int(row["entry_id"]),
            source_text=str(row["source_text"]),
            lang_pair=str(row["lang_pair"]),
            current=tm_manager.entry_public_dict(entry),
            candidate_target=str(row["candidate_target"]),
        )
        if str(entry["target_text"] or "") != str(row["current_target"] or ""):
            return False
        verdict = ConflictVerdict(
            candidate_id=case.candidate_id,
            decision=str(row["decision"]),
            reason=str(row["reason"]),
            new_target=str(row["new_target"] or ""),
            current_note=str(row["current_note"] or ""),
            candidate_note=str(row["candidate_note"] or ""),
        )
        try:
            undo = _execute(conn, case=case, verdict=verdict)
        except _Rollback:
            conn.rollback()
            return False
        if undo is None:
            conn.rollback()
            return False
        if verdict.decision in (DECISION_USE, DECISION_REWRITE):
            # 用户亲手确认的译法，和手动「采用候选」一样记成手动维护。
            conn.execute(
                "UPDATE tm_entries SET word_type = ? WHERE id = ?",
                [tm_manager.MANUAL_WORD_TYPE, case.entry_id],
            )
        conn.execute(
            "UPDATE tm_conflict_verdicts SET state = ?, undo_json = ?, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            [STATE_APPLIED, json.dumps(undo, ensure_ascii=False), int(verdict_id)],
        )
    return True


def undo_verdicts(*, batch_id: str = "", verdict_ids: list[int] | None = None) -> dict[str, int]:
    """撤销已执行的裁决。执行后词条又被改过的，不覆盖，计入 skipped。"""
    where = ["state = ?"]
    params: list[object] = [STATE_APPLIED]
    if verdict_ids:
        ids = [int(value) for value in verdict_ids][:500]
        where.append(f"id IN ({', '.join('?' for _ in ids)})")
        params.extend(ids)
    elif batch_id:
        where.append("batch_id = ?")
        params.append(batch_id)
    else:
        return {"undone": 0, "skipped": 0}
    summary = {"undone": 0, "skipped": 0}
    with tm_manager._get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM tm_conflict_verdicts WHERE " + " AND ".join(where) + " ORDER BY id DESC",
            params,
        ).fetchall()
    for row in rows:
        with tm_manager._get_conn() as conn:
            if _undo_one(conn, row):
                conn.execute(
                    "UPDATE tm_conflict_verdicts SET state = ?, updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = ?",
                    [STATE_UNDONE, int(row["id"])],
                )
                summary["undone"] += 1
            else:
                conn.rollback()
                summary["skipped"] += 1
    return summary


def _undo_one(conn, row) -> bool:
    try:
        undo = json.loads(str(row["undo_json"] or "{}"))
    except json.JSONDecodeError:
        return False
    entry_id = int(undo.get("entry_id") or 0)
    entry = tm_manager._fetch_entry(conn, entry_id) if entry_id else None
    if entry is None:
        return False
    decision = str(row["decision"])
    if decision in (DECISION_USE, DECISION_REWRITE):
        restored = conn.execute(
            "UPDATE tm_entries SET target_text = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND target_text = ?",
            [undo.get("old_target"), entry_id, undo.get("new_target")],
        )
        if restored.rowcount != 1:
            return False
    elif decision == DECISION_SPLIT:
        created_id = int(undo.get("created_entry_id") or 0)
        created = tm_manager._fetch_entry(conn, created_id) if created_id else None
        if (
            created is None
            or str(created["target_text"] or "") != str(undo.get("created_target") or "")
            or tm_manager.entry_origin(created) != tm_manager.ORIGIN_AUTO
            or str(entry["note"] or "") != str(undo.get("new_note") or "")
        ):
            return False
        conn.execute("DELETE FROM tm_entries WHERE id = ?", [created_id])
        conn.execute(
            "UPDATE tm_entries SET note = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            [undo.get("old_note") or "", entry_id],
        )
    elif decision != DECISION_KEEP:
        return False
    return _set_candidate_status(
        conn,
        int(row["candidate_id"]),
        "pending",
        from_status=str(undo.get("candidate_status") or ""),
    )


def dismiss_suggestions_for_resolved_candidates(lang_pair: str = "") -> None:
    """用户自己处理掉冲突后，挂在上面的建议不再显示。"""
    with tm_manager._get_conn() as conn:
        conn.execute(
            f"""
            UPDATE tm_conflict_verdicts SET state = '{STATE_DISMISSED}', updated_at = CURRENT_TIMESTAMP
            WHERE state = '{STATE_SUGGESTED}'
              AND candidate_id IN (SELECT id FROM tm_conflict_candidates WHERE status != 'pending')
              AND (? = '' OR lang_pair = ?)
            """,
            [lang_pair, lang_pair],
        )


def list_verdicts(lang_pair: str = "", *, limit: int = 200) -> dict[str, object]:
    """列出最近一批裁决（界面展示结论、理由和撤销按钮用），外加仍挂着的建议。"""
    dismiss_suggestions_for_resolved_candidates(lang_pair)
    with tm_manager._get_conn() as conn:
        latest = conn.execute(
            "SELECT batch_id FROM tm_conflict_verdicts WHERE (? = '' OR lang_pair = ?) "
            "ORDER BY id DESC LIMIT 1",
            [lang_pair, lang_pair],
        ).fetchone()
        batch_id = str(latest["batch_id"]) if latest is not None else ""
        rows = conn.execute(
            """
            SELECT id, batch_id, candidate_id, entry_id, lang_pair, source_text, current_target,
                   candidate_target, decision, reason, new_target, current_note, candidate_note,
                   state, created_at
            FROM tm_conflict_verdicts
            WHERE (? = '' OR lang_pair = ?) AND (batch_id = ? OR state = ?)
            ORDER BY id LIMIT ?
            """,
            [lang_pair, lang_pair, batch_id, STATE_SUGGESTED, int(limit)],
        ).fetchall()
    return {"batch_id": batch_id, "verdicts": [dict(row) for row in rows]}


def verdicts_for_candidates(candidate_ids: list[int]) -> dict[int, dict[str, object]]:
    """每条仍待裁决的冲突上挂着的最新建议（模型给了结论但还要用户点的）。"""
    ids = [int(value) for value in candidate_ids][:900]
    if not ids:
        return {}
    with tm_manager._get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM tm_conflict_verdicts WHERE state = ? AND candidate_id IN "
            f"({', '.join('?' for _ in ids)}) ORDER BY id",
            [STATE_SUGGESTED, *ids],
        ).fetchall()
    return {int(row["candidate_id"]): dict(row) for row in rows}


# ── 整体流程 ──────────────────────────────────────────────────────────────────


def run_conflict_judging(
    lang_pair: str,
    engine: TranslationEngine,
    *,
    batch_size: int = JUDGE_BATCH_SIZE,
    custom_target_langs=None,
    cancel_event: threading.Event | None = None,
    api_scheduler=None,
    progress_callback: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, Any]:
    """裁决一个语言对下全部待裁决冲突。分批串行：冲突通常只有几条到几十条。"""
    tm_manager.init_db()
    cases, closed = collect_conflict_cases(lang_pair)
    batch_id = uuid.uuid4().hex
    summary: dict[str, Any] = {
        "batch_id": batch_id,
        "total": len(cases),
        "closed_without_model": closed,
        "applied": 0,
        "suggested": 0,
        "unsure": 0,
        "skipped": 0,
        "no_answer": 0,
        "failed_batches": 0,
    }
    if not cases:
        return summary
    system_prompt = build_judge_system_prompt(lang_pair, custom_target_langs)
    size = max(1, int(batch_size or JUDGE_BATCH_SIZE))
    batches = [cases[index:index + size] for index in range(0, len(cases), size)]
    first_error = ""
    done = 0
    for batch in batches:
        if cancel_event is not None and cancel_event.is_set():
            break
        try:
            verdicts = _judge_with_scheduler(batch, engine, system_prompt, api_scheduler, cancel_event)
        except Exception as exc:  # noqa: BLE001 - one failed batch must not drop the others.
            logger.warning(f"冲突裁决批次失败（{len(batch)} 条）：{exc}")
            summary["failed_batches"] = int(summary["failed_batches"]) + 1
            first_error = first_error or str(exc)
            verdicts = []
        counts = apply_verdicts(batch, verdicts, batch_id=batch_id)
        for key, value in counts.items():
            summary[key] = int(summary[key]) + value
        summary["no_answer"] = int(summary["no_answer"]) + len(batch) - len(verdicts)
        done += len(batch)
        if progress_callback is not None:
            progress_callback({"done": done, "total": len(cases)})
    logger.info(
        "冲突裁决完成：{} 条，已执行 {}，待你确认 {}，拿不准 {}，跳过 {}，未答 {}".format(
            len(cases), summary["applied"], summary["suggested"], summary["unsure"],
            summary["skipped"], summary["no_answer"],
        )
    )
    if int(summary["failed_batches"]) and int(summary["failed_batches"]) == len(batches):
        raise ConflictJudgeError(first_error or "模型没有返回可用结论", summary)
    return summary


def _judge_with_scheduler(batch, engine, system_prompt, api_scheduler, cancel_event):
    should_stop = (lambda: bool(cancel_event and cancel_event.is_set())) if cancel_event else None
    while True:
        generation = None
        try:
            if api_scheduler is None:
                return judge_batch_sync(batch, engine, system_prompt)
            with api_scheduler.slot(1, category=API_REQUEST_CATEGORY_NORMAL, should_stop=should_stop) as lease:
                generation = lease.generation
                return judge_batch_sync(batch, engine, system_prompt)
        except Exception as exc:
            if api_scheduler is None:
                raise
            decision = handle_api_concurrency_limit(
                exc,
                scheduler=api_scheduler,
                request_generation=generation,
                context_label="记忆库冲突裁决",
                should_stop=should_stop,
            )
            if decision is None or not decision.should_retry:
                raise
