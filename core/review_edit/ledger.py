"""任务结束时把记录整理成两份：给界面看的译文表（``ledger.json``）和写回用的（``replay.pickle``）。"""

from __future__ import annotations

import hashlib
import pickle
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from core import output_guard
from core.review_edit import core_state
from core.review_edit.record import Recorder
from core.review_edit.store import delivered_path, save_ledger, sha256_of

#: 复核标记的类型 → 给人看的原因（Excel 的复核记在标记上，问题清单里没有原文）。
MARK_REASONS = {
    "unresolved": "没有拿到有效译文，输出里是原文",
    "foreign_noise": "原文里夹着可疑的外文",
    "term_not_applied": "没有用记忆库里设定的译法",
    "language_retried": "已自动重译，请核对意思",
    "language_retried_key_info": "已自动重译，请核对意思；数字、日期、人名等关键信息和原文对不上",
    "key_info": "数字、日期、人名等关键信息和原文对不上",
}
#: 能写回的状态：完成、有需复核的完成。停止、出错的只能看。
_REWRITABLE_STATES = frozenset({"completed", "completed_with_issues", "done", "needs_review", "succeeded"})


def file_key(path: str | Path) -> str:
    """文件在界面上的标识（不给界面看原文件的路径）。"""
    return hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]


def _load(data: bytes | None, default: Any) -> Any:
    if data is None:
        return default
    try:
        return pickle.loads(data)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[复核译文] 记录读不出：{exc!r}")
        return default


def _issue_reason(issue: Mapping[str, Any]) -> str:
    for key in ("problem", "issue", "reason", "message", "type"):
        value = issue.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def outputs_by_source(result: Mapping[str, Any], source_root: Path) -> dict[str, str]:
    """结果里每个文件的输出路径，按原文件路径查。"""
    out: dict[str, str] = {}
    for entry in result.get("file_results") or result.get("files") or []:
        if not isinstance(entry, Mapping):
            continue
        output = str(entry.get("output_path") or entry.get("output") or "")
        if not output:
            continue
        success = entry.get("success")
        if success is False or str(entry.get("status") or "") in {"failed", "error"}:
            continue
        for key in ("source_path", "source"):
            value = entry.get(key)
            if value:
                out[str(Path(str(value)))] = output
        relative = entry.get("source_relative_path")
        if relative:
            out[str(source_root / str(relative))] = output
        name = entry.get("name")
        if name:
            out.setdefault(f"name:{name}", output)
    return out


def register_outputs(task_id: str, result: Mapping[str, Any]) -> None:
    """任务结束时存下这次写出的成品的摘要：更新译文前凭它认出用户后来改过的文件。存不下只是以后多留一份。"""
    try:
        entries = [*(result.get("file_results") or ()), *(result.get("files") or ())]
        outputs = {str(entry.get("output_path") or entry.get("output") or "") for entry in entries if isinstance(entry, Mapping)}
        output_guard.register(delivered_path(task_id), sorted(outputs - {""}))
    except Exception as exc:  # noqa: BLE001 - 记录是附带的，不能让任务收不了尾
        logger.warning(f"[复核译文] 成品的写入记录没存下：{exc!r}")


def _result_issues(result: Mapping[str, Any]) -> list[Any]:
    review = result.get("review")
    items = review.get("items") if isinstance(review, Mapping) else None
    return [*(result.get("issues") or []), *(items or [])]


def _task_rows(recorder: Recorder, paths: list[Path], result: Mapping[str, Any]) -> list[list[dict[str, Any]]]:
    core = recorder.task_core or {}
    job = {**(core.get("all_job") or {}), **(core.get("job") or {})}
    shell = {**(core.get("shell") or {}), **(core.get("layout") or {})}
    translations: dict[str, str] = _load(job.get("translations"), {})
    ordered: list[str] = _load(job.get("ordered"), []) or sorted(_load(job.get("texts"), set()))
    marks: dict[str, str] = _load(job.get("marks"), {})
    issues = core_state.IssueIndex([*_result_issues(result), *_load(job.get("issues"), [])])
    file_texts: list[set[str]] = _load(shell.get("file_texts"), [])
    locations: dict[str, list[Any]] = _load(shell.get("segment_locations"), {})
    known = set(ordered)
    ordered = ordered + sorted(text for text in translations if text not in known)
    per_file: list[list[dict[str, Any]]] = []
    for index, _path in enumerate(paths):
        texts = file_texts[index] if index < len(file_texts) else set(ordered)
        rows = []
        for source in ordered:
            if source not in texts:
                continue
            translation = translations.get(source)
            matched = issues.first(source)
            issue = dict(matched) if matched is not None else None
            mark = marks.get(source, "")
            reason = (_issue_reason(issue) if issue else "") or MARK_REASONS.get(mark, "")
            kept = translation is None or translation == source
            where = locations.get(source) or []
            rows.append({
                "key": source,
                "source": source,
                "translation": "" if translation is None else translation,
                "review": bool(issue or mark),
                "reason": reason,
                "kept": kept,
                "count": len(where) or None,
                "location": str(where[0].get("location") or "") if where and isinstance(where[0], Mapping) else "",
                "issue": issue,
            })
        per_file.append(rows)
    return per_file


def _file_rows(recorder: Recorder, path: Path) -> list[dict[str, Any]]:
    entry = recorder.file_cores.get(str(path)) or {}
    written = entry.get("written") or []
    sent: dict[str, str] = entry.get("sent") or {}
    reasons: dict[str, str] = entry.get("reasons") or {}
    rows: dict[str, dict[str, Any]] = {}
    for unit_id, text, translation, status in written:
        key = sent.get(unit_id)
        if key is None:
            continue
        row = rows.get(key)
        if row is not None:
            row["count"] += 1
            continue
        review = status in {"needs_review", "untranslated"}
        rows[key] = {
            "key": key,
            "source": text,
            "translation": translation,
            "review": review,
            "reason": reasons.get(key, "") if review else "",
            "kept": translation == text,
            "count": 1,
            "location": "",
            "issue": None,
        }
    return list(rows.values())


def _profile(recorder: Recorder) -> str:
    """这次任务的文档说明（「自动识别场景」写的）；没有时空串。"""
    try:
        jobs = [(recorder.task_core or {}).get("job") or {}]
        jobs += [(entry or {}).get("job") or {} for entry in recorder.file_cores.values()]
        for job in jobs:
            value = _load(job.get("profile"), "")
            if isinstance(value, str) and value.strip():
                return value.strip()[:4000]
    except Exception as exc:  # noqa: BLE001 - 附带的
        logger.debug(f"[复核译文] 文档说明没取到：{exc!r}")
    return ""


def save(
    recorder: Recorder,
    *,
    task_id: str,
    state: str,
    result: Mapping[str, Any],
    files: list[Any],
    request: Mapping[str, Any],
) -> None:
    """任务结束时调用。出任何错都只记日志：这份记录是附带的，不能让任务收不了尾。"""
    try:
        _save(recorder, task_id=task_id, state=state, result=result, files=files, request=request)
    except Exception as exc:  # noqa: BLE001 - 记录是附带的
        logger.opt(exception=exc).warning(f"[复核译文] 译文记录没存下：{exc!r}")


def _save(recorder: Recorder, *, task_id: str, state: str, result: Mapping[str, Any], files: list[Any],
          request: Mapping[str, Any]) -> None:
    flow = recorder.flow
    if not flow:
        return  # 一段都没翻（全部失败、没有要翻的文字）
    source_root = Path(str(request.get("source_root") or ""))
    paths = [Path(str(getattr(item, "path", ""))) for item in files]
    names = [path.name for path in paths]
    outputs = outputs_by_source(result, source_root)
    reason = recorder.failed
    if not reason and state not in _REWRITABLE_STATES:
        reason = f"state:{state}"
    if not reason and request.get("untranslated_only"):
        reason = "resume"
    rows_by_file = _task_rows(recorder, paths, result) if flow == "task" else [_file_rows(recorder, path) for path in paths]
    entries = []
    for path, rows in zip(paths, rows_by_file, strict=False):
        output = outputs.get(str(path)) or ""
        if not output and names.count(path.name) == 1:  # 不同文件夹里的同名文件不能只按名字认
            output = outputs.get(f"name:{path.name}") or outputs.get(f"name:{path.stem}") or ""
        if flow == "file" and str(path) not in recorder.file_cores:
            continue
        try:
            digest = sha256_of(path)
        except OSError:
            digest = ""
        entries.append({
            "key": file_key(path),
            "name": path.name,
            "path": str(path),
            "output_path": output,
            "output_name": Path(output).name if output else "",
            "source_sha256": digest,
            "rows": rows,
        })
    ledger = {
        "task_id": task_id,
        # 「按要求重译」请模型时带上文档说明（自动识别场景写的那段）；只多存一份，不改译文。
        "profile": _profile(recorder),
        "surface": request.get("surface"),
        "flow": flow,
        "target_lang": request.get("target_lang") or "",
        "created_at": time.time(),
        "output_dir": str(result.get("output_dir") or ""),
        "rewritable": not reason,
        "reason": reason,
        "files": entries,
        "rewrites": [],
    }
    replay = None
    if not reason:
        replay = {
            "flow": flow,
            "request": dict(request),
            "files": files,
            "calls": dict(recorder.calls),
            "answers": dict(recorder.answers),
            "languages": recorder.languages,
            "task_core": recorder.task_core,
            "file_cores": recorder.file_cores,
            "after_marks": recorder.after_marks,
            "engine_name": recorder.engine_name,
            "chat_capable": recorder.chat_capable,
        }
    save_ledger(task_id, ledger, replay)
