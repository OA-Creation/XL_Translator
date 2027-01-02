"""任务详情「复核译文」背后的服务：译文列表、改一条存一条、撤销、导出导入 Excel、按修改写回。

Word、Excel 和扩展格式（PPT、字幕、文本……）走通用的记录（``core.review_edit``）；PDF 原位替换
与截图原位走专用台账与无模型单页重渲染写回（``core.review_edit.pdf_ledger`` / ``pdf_rewrite``）；
CAD 的对照表（``api.cad_review_service``）接到同一套接口上，界面只认这一套。写回不调用模型、不花钱，
所以不占任务资源组，只是同一个任务同时只能有一次写回。
"""

from __future__ import annotations

import io
import threading
import time
from collections.abc import Mapping
from typing import Any

from loguru import logger

from api.task_contracts import TaskConflictError, TaskInputError
from core.review_edit import history as review_history
from core.review_edit import memory as review_memory
from core.review_edit import store, term_diff, workbook_changes
from core.review_edit.ask_terms import default_scope
from core.review_edit.cleanup import DATA_LOCK, is_clearing
from core.review_edit.rewrite import (
    RewriteError,
    RewriteOutcome,
    WrittenThenFailedError,
    current_values,
    drop_confirmed,
    drop_confirmed_in_files,
    rewrite,
    written_then_failed,
)
from core.review_edit.surfaces import review_edit_supported

#: 界面上「保留原文」那一格。
KEEP_SOURCE = store.KEEP_SOURCE
CONFIRMED = store.CONFIRMED
_FAILED_OR_CANCELLED_STATES = frozenset({"error", "failed", "cancelled", "canceled", "stopped", "interrupted"})
_CANCELLED_STATES = frozenset({"cancelled", "canceled", "stopped"})
_UNAVAILABLE = {
    "state": "这次任务没有完成（停止或出错），只能查看，不能写回。请重新翻译后再改。",
    "resume": "这次是「接着上次继续」翻的，译文记录不完整，只能查看。请完整翻译一次后再改。",
    "babeldoc_component_missing": "未安装「段落重排组件」，当前只能查看译文。请在「扩展 → PDF 组件」安装后再更新译文。",
}
_EXPORT_HEADERS = ("文件", "原文", "模型译文", "改成", "复核原因", "出现次数")
_PDF_EXPORT_HEADERS = ("文件", "位置", "原文", "模型译文", "改成", "复核原因", "出现次数")
_PDF_FLOW = "pdf_pages"
_CONTEXT_ITEMS = 2
_SHEET_REVIEW = "需复核"
_SHEET_ALL = "全部译文"


def _is_failed_or_cancelled(status: Mapping[str, Any]) -> bool:
    return str(status.get("state") or "").strip().lower() in _FAILED_OR_CANCELLED_STATES


def _failed_empty_reason(status: Mapping[str, Any]) -> str:
    state = str(status.get("state") or "").strip().lower()
    if state in _CANCELLED_STATES:
        return "任务在生成译文前取消，暂无可复核内容。"
    return "任务在生成译文前失败，暂无可复核内容。"


def _has_valid_output(status: Mapping[str, Any], ledger: Mapping[str, Any] | None) -> bool:
    if isinstance(ledger, Mapping):
        for entry in ledger.get("files") or []:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("output_path") or entry.get("output_name") or "").strip():
                return True
    result = status.get("result")
    if isinstance(result, Mapping):
        for key in ("succeeded_files", "translated_files", "generated_files", "written_files", "completed_files", "ok_files", "succeeded"):
            value = result.get(key)
            if isinstance(value, (int, float)) and value > 0:
                return True
        for list_key in ("file_results", "files", "outputs"):
            entries = result.get(list_key)
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, Mapping):
                    continue
                if item.get("success") is False or str(item.get("status") or "").lower() in {"failed", "error", "cancelled", "canceled"}:
                    continue
                if str(item.get("output_path") or item.get("output") or "").strip():
                    return True
    return False


def _clip(text: str, limit: int = 80) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class ReviewEditService:
    def __init__(self, task_manager: Any, cad_review: Any) -> None:
        self._tasks = task_manager
        self._cad = cad_review
        self._lock = threading.Lock()
        self._rewrites: dict[str, dict[str, Any]] = {}
        getattr(task_manager, "review_rewrite_sources", []).append(self._active_rewrites)
        from api.review_ask_service import ReviewAskService

        #: 「按要求重译」（api/review_ask_service.py）。
        self.asks = ReviewAskService(self)

    # ── 找到任务 ─────────────────────────────────────────

    def _status(self, task_id: str) -> dict[str, Any]:
        status = self._tasks.task_status(task_id)
        if not status.get("terminal"):
            raise TaskConflictError("任务还没有结束，请等它结束后再复核译文。", reason="task_not_terminal")
        return status

    @staticmethod
    def _is_cad(status: Mapping[str, Any]) -> bool:
        return status.get("surface") == "cad"

    def _ledger(self, task_id: str, status: Mapping[str, Any] | None = None) -> dict[str, Any]:
        ledger = None if is_clearing(task_id) else store.load_ledger(task_id)
        if ledger is None:
            if status is not None and _is_failed_or_cancelled(status) and not _has_valid_output(status, None):
                raise TaskInputError(_failed_empty_reason(status))
            raise TaskInputError("这次任务没有留下译文记录（可能是旧版本翻译的，或复核数据已清空），请重新翻译后再复核。")
        return ledger

    def _ensure_idle(self, task_id: str) -> None:
        with self._lock:
            if (self._rewrites.get(task_id) or {}).get("active"):
                raise TaskConflictError("正在按修改写回，请等它完成后再改。", reason="review_rewrite_active")

    def _active_rewrites(self) -> set[str]:
        with self._lock:
            return {task_id for task_id, state in self._rewrites.items() if state.get("active")}

    # ── 译文列表 ─────────────────────────────────────────

    def page(self, task_id: str) -> dict[str, Any]:
        status = self._status(task_id)
        if self._is_cad(status):
            return self._cad_page(task_id, status)
        if not review_edit_supported(str(status.get("surface") or "")):
            raise TaskInputError("这类任务还不能在这里复核译文。")
        ledger = self._ledger(task_id, status)
        is_pdf = ledger.get("flow") == _PDF_FLOW
        pdf_scope: dict[str, Any] | None = None
        has_babeldoc_rows = False
        has_non_babeldoc_rows = False
        babeldoc_installed = True
        babeldoc_row_reason = ""
        if is_pdf:
            raw_scope_obj = ledger.get("pdf_scope")
            raw_scope: Mapping[str, Any] = raw_scope_obj if isinstance(raw_scope_obj, Mapping) else {}
            pdf_scope = {
                "total_pages": int(raw_scope.get("total_pages") or 0),
                "editable_pages": int(raw_scope.get("editable_pages") or 0),
                "image_pages": int(raw_scope.get("image_pages") or 0),
                "other_uneditable_pages": int(raw_scope.get("other_uneditable_pages") or 0),
                "supported_routes": [str(item) for item in raw_scope.get("supported_routes") or ()],
            }
            if pdf_scope["editable_pages"] <= 0:
                raise TaskInputError("这次 PDF 任务没有可文字编辑的页面，无法打开复核译文。")
            for f_entry in ledger.get("files") or []:
                for r_entry in f_entry.get("rows") or []:
                    if str(r_entry.get("route") or "") == "babeldoc":
                        has_babeldoc_rows = True
                    else:
                        has_non_babeldoc_rows = True
            if has_babeldoc_rows or int(raw_scope.get("babeldoc_pages") or 0) > 0:
                from core.formats.pdf.babeldoc_component import component_paths
                from core.formats.pdf.review_edit.pdf_babeldoc_rewrite import (
                    BABELDOC_MISSING_ROW_REASON,
                )

                babeldoc_installed = component_paths() is not None
                babeldoc_row_reason = BABELDOC_MISSING_ROW_REASON
                if "babeldoc_pages" in raw_scope:
                    pdf_scope["babeldoc_pages"] = int(raw_scope.get("babeldoc_pages") or 0)
                if "inplace_pages" in raw_scope:
                    pdf_scope["inplace_pages"] = int(raw_scope.get("inplace_pages") or 0)
                pdf_scope["babeldoc_component_installed"] = babeldoc_installed
        edits = store.load_edits(task_id)
        written = current_values(ledger, {})
        shown = current_values(ledger, edits, store.load_edit_order(task_id))
        asks = self.asks.states(task_id)
        files = []
        totals = {"rows": 0, "review": 0, "pending": 0, "applied": 0}
        for entry in ledger.get("files") or []:
            pending = edits.get(str(entry.get("key"))) or {}
            in_output = written[str(entry.get("key"))]
            values = shown[str(entry.get("key"))]
            rows = []
            sources = [str(row.get("source") or "") for row in entry.get("rows") or []]
            for index, row in enumerate(entry.get("rows") or []):
                key = str(row.get("key"))
                applied = in_output.get(key)
                value = values.get(key)
                confirmed = value == CONFIRMED or (  # PDF：手改过的译文也能标，译文照旧
                    is_pdf and (pending[key] == CONFIRMED if key in pending else bool(row.get("settled"))))
                current, kept = _shown_text(row, value)
                review = bool(row.get("review")) and applied is None
                item: dict[str, Any] = {
                    "key": key,
                    "source": row.get("source") or "",
                    "model": row.get("translation") or "",
                    "current": current,
                    "kept": kept,
                    "pending": key in pending,
                    "applied": applied is not None,
                    # 有改过的译文，不论是在哪个文件里改的；``edited_here`` 是在这一行亲手改的。
                    "edited": value not in (None, CONFIRMED, row.get("translation")),
                    "edited_here": key in pending or row.get("applied") is not None,
                    "review": review,
                    # 翻译时被标成需复核（写回以后也保留，复核页列表靠它列出这一条）。
                    "flagged": bool(row.get("review")),
                    "confirmed": confirmed,
                    "reason": row.get("reason") or "",
                    "count": row.get("count"),
                    "issue": row.get("issue"),
                    "location": row.get("location") or "",
                    "before": [_clip(text) for text in sources[max(0, index - _CONTEXT_ITEMS):index]],
                    "after": [_clip(text) for text in sources[index + 1:index + 1 + _CONTEXT_ITEMS]],
                    "order": index,
                    "ask": asks.get(f"{entry.get('key')}\u0000{key}"),
                }
                if is_pdf:
                    row_route = str(row.get("route") or "")
                    item["page"] = int(row.get("page") or 1)
                    item["row_id"] = str(row.get("row_id") or "")
                    item["route"] = row_route
                    row_writable = bool(row.get("writable", True))
                    if row_route == "babeldoc":
                        if row.get("protected_tokens"):
                            item["protected_tokens"] = list(row.get("protected_tokens") or ())
                        if row.get("has_inline_styles") is not None:
                            item["has_inline_styles"] = bool(row.get("has_inline_styles"))
                        if not babeldoc_installed:
                            row_writable = False
                            item["unwritable_reason"] = babeldoc_row_reason
                            if not item["reason"]:
                                item["reason"] = babeldoc_row_reason
                    item["writable"] = row_writable
                    if row.get("form_field"):
                        item["form_field"] = True
                rows.append(item)
                totals["review"] += int(review)
                totals["pending"] += int(key in pending)
                totals["applied"] += int(applied is not None)
            totals["rows"] += len(rows)
            file_item: dict[str, Any] = {
                "key": entry.get("key"),
                "name": entry.get("name"),
                "output_name": entry.get("output_name"),
                "memory_scope": default_scope(str(entry.get("path") or "")),
                "rows": rows,
            }
            if is_pdf:
                file_item["page_count"] = int(entry.get("page_count") or 0)
                file_item["editable_page_numbers"] = [int(p) for p in entry.get("editable_page_numbers") or ()]
                file_item["image_page_numbers"] = [int(p) for p in entry.get("image_page_numbers") or ()]
            files.append(file_item)
        with self._lock:
            rewrite_state = dict(self._rewrites.get(task_id) or {"active": False})
        rewrite_active = bool(rewrite_state.get("active"))
        if not rewrite_active and totals["rows"] <= 0:
            if _is_failed_or_cancelled(status):
                raise TaskInputError(_failed_empty_reason(status))
            if is_pdf:
                raise TaskInputError("这次 PDF 任务没有可文字编辑的页面，无法打开复核译文。")
            raise TaskInputError("这次任务暂无可复核的译文内容。")
        rewritable = bool(ledger.get("rewritable"))
        reason = str(ledger.get("reason") or "")
        if is_pdf and rewritable:
            from core.formats.pdf.review_edit import pdf_ledger

            if pdf_ledger.load_pdf_replay(task_id) is None:
                rewritable = False
                reason = "replay_missing"
            elif has_babeldoc_rows and not has_non_babeldoc_rows and not babeldoc_installed:
                # 纯 BabelDOC 任务在组件被卸载时降级为只读查看；混合任务保持 rewritable=True 不影响原位页。
                rewritable = False
                reason = "babeldoc_component_missing"
        result: dict[str, Any] = {
            "task_id": task_id,
            "kind": "pdf" if is_pdf else "generic",
            "target_lang": ledger.get("target_lang") or "",
            "rewritable": rewritable,
            "reason": "" if rewritable else _UNAVAILABLE.get(reason.split(":", 1)[0], "这次任务的译文记录不完整，只能查看，不能写回。"),
            "files": files,
            "totals": totals,
            "rewrite": rewrite_state,
            "last_rewrite": (ledger.get("rewrites") or [None])[-1],
            "max_len": review_memory.current_max_len(),
            "asking": sum(1 for item in asks.values() if item.get("state") == "running"),
        }
        if is_pdf and pdf_scope is not None:
            result["pdf_scope"] = pdf_scope
        return result

    def summary(self, task_id: str) -> dict[str, Any]:
        """任务详情标题行用：能不能打开「复核译文」、改了几条。打不开时 available=False。

        记录暂时读不了照样抛出去：那不是打不开，界面会过一会儿再问。
        """
        try:
            page = self.page(task_id)
        except (TaskInputError, TaskConflictError, LookupError) as exc:
            return {"available": False, "reason": str(exc)}
        out: dict[str, Any] = {
            "available": True,
            "kind": page["kind"],
            "rewritable": page["rewritable"],
            "reason": page["reason"],
            "totals": page["totals"],
            "rewrite": page["rewrite"],
            "max_len": review_memory.current_max_len(),
        }
        if page["kind"] == "pdf":
            out["pdf_scope"] = page["pdf_scope"]
            out["editable_pages_by_file"] = {
                str(file["key"]): list(file.get("editable_page_numbers") or [])
                for file in page["files"]
            }
            if page.get("last_rewrite") is not None:
                out["last_rewrite"] = page["last_rewrite"]
        return out

    # ── 改一条 / 撤销 ───────────────────────────────────

    def save(self, task_id: str, file_key: str, key: str, value: str | None) -> dict[str, Any]:
        """改一条（``value``），``None`` 是撤销这条，``KEEP_SOURCE`` 是保留原文。马上存盘。"""
        with DATA_LOCK:  # 从确认任务还在到写完：中间不能删记录，否则会把目录又建回来
            return self._save(task_id, file_key, key, value)

    def _save(self, task_id: str, file_key: str, key: str, value: str | None) -> dict[str, Any]:
        status = self._status(task_id)
        self._ensure_idle(task_id)
        if (store.load_asks(task_id).get(f"{file_key}\u0000{key}") or {}).get("state") == "running":
            raise TaskConflictError("这一条正在按要求重译，请等它回来或先取消。", reason="review_ask_running")
        if self._is_cad(status):
            return self._cad_save(task_id, file_key, {key: value})
        ledger = self._ledger(task_id, status)
        entry = next((item for item in ledger.get("files") or [] if str(item.get("key")) == file_key), None)
        row = next((item for item in (entry or {}).get("rows") or [] if str(item.get("key")) == key), None)
        if entry is None or row is None:
            raise TaskInputError("找不到这一条，请刷新后重试。")
        edits = store.load_edits(task_id)
        pending = dict(edits.get(file_key) or {})
        prev_val = current_values(ledger, edits, store.load_edit_order(task_id))[file_key].get(key)
        previous_text = (
            str(row.get("translation") or "")
            if prev_val is None or prev_val == CONFIRMED
            else ("" if prev_val == KEEP_SOURCE else str(prev_val))
        )
        baseline = current_values(ledger, {})[file_key].get(key, row.get("translation"))
        cleaned = None if value is None else (value if value in (KEEP_SOURCE, CONFIRMED) else str(value).strip())
        if cleaned == CONFIRMED and (
            pending.get(key, CONFIRMED) != CONFIRMED or (
                prev_val not in (None, CONFIRMED, row.get("translation"))
                # PDF 手改后还列着提示（空间不足……）的能标：只清提示，译文照旧
                and not (ledger.get("flow") == _PDF_FLOW and (row.get("listed") or row.get("review"))
                         and not row.get("settled")))
        ):
            return {"pending": sum(len(item) for item in edits.values())}  # 「没问题」不动译文：改过的句子照旧
        # Word、Excel 同一句在几个文件里只有一个译文：别的文件里有没写回的修改时，改回现在的译文也算一次修改。
        elsewhere = ledger.get("flow") == "task" and any(key in item for name, item in edits.items() if name != file_key)
        if cleaned is None or cleaned == "" or (cleaned == baseline and not elsewhere):
            pending.pop(key, None)
        else:
            if row.get("writable") is False and cleaned != CONFIRMED:
                raise TaskInputError(
                    str(row.get("reason") or "原文位于图片或不可安全擦除区域，无法原位改写")
                )
            if ledger.get("flow") == _PDF_FLOW and str(row.get("route") or "") == "babeldoc" and cleaned != CONFIRMED:
                from core.formats.pdf.babeldoc_component import component_paths
                from core.formats.pdf.review_edit.pdf_babeldoc_rewrite import (
                    BABELDOC_MISSING_ROW_REASON,
                )

                if component_paths() is None:
                    raise TaskInputError(BABELDOC_MISSING_ROW_REASON)
            if ledger.get("flow") == _PDF_FLOW and cleaned not in (KEEP_SOURCE, CONFIRMED):
                from core.formats.pdf.review_edit import pdf_ledger

                validation_error = pdf_ledger.validate_edit_value(row, cleaned)
                if validation_error:
                    raise TaskInputError(validation_error)
            pending[key] = cleaned
        edits[file_key] = pending
        store.save_edits(task_id, edits, latest=(file_key, key))
        after_save = current_values(ledger, edits, store.load_edit_order(task_id))
        current, kept = _shown_text(row, after_save[file_key].get(key))
        # 存完以后这条的译文：撤销会回到上次写回的或别的文件里改的，界面自己猜不出来。
        out: dict[str, Any] = {
            "pending": sum(len(item) for item in edits.values()), "current": current or "", "kept": kept,
        }
        if cleaned is not None and cleaned not in ("", KEEP_SOURCE, CONFIRMED) and previous_text and cleaned != previous_text:
            try:
                replay = store.load_replay(task_id) or {}
            except store.RecordBusyError as exc:
                logger.debug(f"[复核译文] 修改已存好，只是提示里认不出原文语言：{exc!r}")
                replay = {}
            request = replay.get("request") if isinstance(replay, Mapping) else None
            source_lang = str((request or {}).get("source_lang") or "auto") if isinstance(request, Mapping) else "auto"
            hint = term_diff.build_term_hint(
                before=previous_text,
                after=cleaned,
                source=str(row.get("source") or ""),
                file_path=str(entry.get("path") or ""),
                files=ledger.get("files") or [],
                edits=after_save,
                exclude_file=file_key,
                exclude_key=key,
                source_lang=source_lang,
                target_lang=str(ledger.get("target_lang") or ""),
                max_len=review_memory.current_max_len(),
            )
            if hint is not None:
                out["term_hint"] = hint
        return out

    def replace_term_in_task(
        self,
        task_id: str,
        old_frag: str,
        new_frag: str,
        *,
        exclude_file: str = "",
        exclude_key: str = "",
    ) -> dict[str, Any]:
        """0 模型确定性批量替换本任务其余含有 old_frag 的可编辑条目并标记待写回（B-01）。"""
        status = self._status(task_id)
        self._ensure_idle(task_id)
        if self._is_cad(status):
            review = self._cad.review(task_id)
            replaced = 0
            changed: dict[str, dict[str, str]] = {}
            for file in review.get("files") or []:
                fkey = str(file.get("key") or "")
                changes: dict[str, str] = {}
                for row in file.get("rows") or []:
                    rkey = str(row.get("source") or "")
                    if fkey == exclude_file and rkey == exclude_key:
                        continue
                    current = str(row.get("translation") or "")
                    updated, count = term_diff.replace_fragment_in_text(current, old_frag, new_frag)
                    if count > 0 and updated != current:
                        changes[rkey] = updated
                if changes:
                    self._cad.save(task_id, fkey, changes)
                    changed[fkey] = changes
                    replaced += len(changes)
            return {"replaced": replaced, "pending": _cad_pending(review, changed)}
        ledger = self._ledger(task_id, status)
        edits = store.load_edits(task_id)
        matches = term_diff.find_task_matches(
            ledger.get("files") or [],
            current_values(ledger, edits, store.load_edit_order(task_id)),
            old_frag,
            new_frag,
            exclude_file=exclude_file,
            exclude_key=exclude_key,
        )
        replaced = 0
        pending = sum(len(item) for item in edits.values())
        for match in matches:
            try:
                pending = self.save(task_id, str(match["file"]), str(match["key"]), str(match["after"]))["pending"]
                replaced += 1
            except (TaskInputError, TaskConflictError) as exc:
                logger.debug(f"[复核短词替换] 跳过条目 {match['file']}:{match['key']}：{exc}")
        return {"replaced": replaced, "pending": pending}

    def undo_all(self, task_id: str) -> dict[str, Any]:
        with DATA_LOCK:
            return self._undo_all(task_id)

    def _undo_all(self, task_id: str) -> dict[str, Any]:
        status = self._status(task_id)
        self._ensure_idle(task_id)
        if self._is_cad(status):
            review = self._cad.review(task_id)
            for file in review.get("files") or []:
                changes = {row["source"]: "" for row in file.get("rows") or [] if row.get("edited")}
                if changes:
                    self._cad.save(task_id, str(file["key"]), changes)
            return {"pending": 0}
        store.save_edits(task_id, {})
        return {"pending": 0}

    # ── 按修改写回 ───────────────────────────────────────

    def rewrite(self, task_id: str) -> dict[str, Any]:
        status = self._status(task_id)
        asking = self.asks.running_count(task_id)
        if asking:
            # 有请求在等时不写回（maple 12-06）：回来了、还没确定的本来就不在修改里，不会写进文件。
            raise TaskConflictError(f"还有 {asking} 条在重译，等它回来再更新译文。", reason="review_ask_running")
        if self._is_cad(status):
            review = self._cad.review(task_id)
            keys = [str(file["key"]) for file in review.get("files") or [] if file.get("rewritable")]
            return self._cad.rewrite(task_id, keys)
        page = self.page(task_id)
        if not page.get("rewritable"):
            raise TaskInputError(page["reason"])
        if not any(store.load_edits(task_id).values()):
            raise TaskInputError("还没有改过译文。")
        with DATA_LOCK, self._lock:
            self._status(task_id)
            if (self._rewrites.get(task_id) or {}).get("active"):
                raise TaskConflictError("正在按修改写回，请等它完成。", reason="review_rewrite_active")
            self._rewrites[task_id] = {"active": True, "message": ""}
        threading.Thread(
            target=self._run_rewrite, args=(task_id,), daemon=True, name=f"review-rewrite-{task_id[:8]}"
        ).start()
        return {"accepted": True, "rewrite": {"active": True}}

    def _run_rewrite(self, task_id: str) -> None:
        state: dict[str, Any] = {"active": False, "ok": False, "message": ""}
        try:
            state.update(self._rewrite_now(task_id))
        except RewriteError as exc:
            if isinstance(exc, WrittenThenFailedError):
                logger.opt(exception=exc).warning(f"[复核译文] 写回中途出错：{exc.__cause__!r}")
            state["message"] = str(exc)
        except store.RecordBusyError as exc:  # 只在动手之前读记录，输出文件还没碰
            state["message"] = str(exc)
        except Exception as exc:  # noqa: BLE001 - 写回出错不能让界面一直转圈
            logger.opt(exception=exc).warning(f"[复核译文] 写回失败：{exc!r}")
            state["message"] = "写回时出错，输出文件没有改动。请导出诊断信息反馈。"
        state["finished_at"] = time.time()
        with self._lock:
            self._rewrites[task_id] = state

    def _rewrite_now(self, task_id: str) -> dict[str, Any]:
        ledger = self._ledger(task_id)
        if ledger.get("flow") == _PDF_FLOW:
            from core.formats.pdf.review_edit import pdf_rewrite

            shutdown = getattr(self._tasks, "_shutdown", None)
            shutdown_is_set = getattr(shutdown, "is_set", None)
            stop_requested = (lambda: bool(shutdown_is_set())) if callable(shutdown_is_set) else None
            outcome = pdf_rewrite.rewrite(
                task_id,
                task_manager=self._tasks,
                stop_requested=stop_requested,
                acquire_lock=True,
            )
            return {
                "ok": True,
                "message": "",
                "count": outcome.changed_count,
                "files": outcome.written,
                "remembered": outcome.remembered,
                "updated_pages": outcome.updated_pages,
                "overflow_count": outcome.overflow_count,
                "skipped_count": outcome.skipped_count,
                "warnings": outcome.warnings,
            }
        pending = store.load_edits(task_id)
        # 记账要用的也在动手之前读好：成品换掉以后再读不到，就补不回来了。
        request = (store.load_replay(task_id) or {}).get("request") or {}
        outcome = rewrite(
            task_id,
            build_runner=self._tasks.build_review_runner,
            task_result=self._status(task_id).get("result"),
        )
        # 从这里起成品已经是新的：后面再出错，不能说「输出文件没有改动」。
        try:
            changed, manual = self._record_rewrite(task_id, ledger, pending, outcome)
        except Exception as exc:
            # 待写回的修改还在，再更新一次会重写同样的内容并补上记录。
            raise written_then_failed(outcome.written, []) from exc
        try:
            remembered = self._finish_rewrite(task_id, ledger, request, changed, manual, outcome)
        except Exception as exc:
            # 待写回已清空，再更新一次补不了，所以不这样建议。
            raise WrittenThenFailedError(
                f"译文已写回到：{'、'.join(outcome.written)}，修改也已记下，但记忆库或任务详情没能更新。请导出诊断信息反馈。"
            ) from exc
        return {
            "ok": True, "message": "", "count": len(changed), "files": outcome.written,
            "remembered": remembered, "skipped_files": outcome.skipped,
        }

    @staticmethod
    def _record_rewrite(
        task_id: str, ledger: dict[str, Any], pending: Mapping[str, Mapping[str, str]], outcome: RewriteOutcome
    ) -> tuple[list[dict[str, Any]], int]:
        """写台账、清空待写回；返回这次的修改和「手动修改」的条数。"""
        # 记录里写下这次写回：已写回的修改成为新的底稿，待写回的清空。
        changed: list[dict[str, Any]] = []
        for entry in ledger.get("files") or []:
            applied = outcome.applied.get(str(entry.get("key"))) or {}
            mine = pending.get(str(entry.get("key"))) or {}
            for row in entry.get("rows") or []:
                key = str(row.get("key"))
                # 同一句后来又在别的文件里改过的，没有写进成品，不算这次的修改（也不进记忆库）。
                if key in mine and mine[key] == applied.get(key, row.get("translation")):
                    changed.append({
                        "file": entry.get("name"),
                        "path": str(entry.get("path") or ""),
                        "source": row.get("source"),
                        "model": row.get("translation"),
                        "edited": mine[key],
                        "reason": row.get("reason"),
                    })
                if key in applied:
                    row["applied"] = applied[key]
                else:
                    row.pop("applied", None)
        # 「手动修改」只数真改了的；「没问题」（误报）译文没变，不算。
        manual = sum(
            1
            for entry in ledger.get("files") or []
            for row in entry.get("rows") or []
            if row.get("applied") is not None and row.get("applied") != CONFIRMED
        )
        ledger.setdefault("rewrites", []).append({"time": time.time(), "count": len(changed), "files": outcome.written})
        store.update_ledger(task_id, ledger)
        store.save_edits(task_id, {})
        return changed, manual

    def _finish_rewrite(
        self,
        task_id: str,
        ledger: Mapping[str, Any],
        request: Mapping[str, Any],
        changed: list[dict[str, Any]],
        manual: int,
        outcome: RewriteOutcome,
    ) -> int:
        """存记忆库和修改历史，更新任务详情；返回存进记忆库的条数。"""
        stamp = time.strftime("%H:%M")
        settings = request.get("settings")
        max_len = int(getattr(getattr(settings, "tm", None), "max_len", 0) or 25)
        remembered = review_memory.remember(
            ((item["source"], item["edited"], item["path"]) for item in changed),
            source_lang=str(request.get("source_lang") or "auto"),
            target_lang=str(ledger.get("target_lang") or ""),
            max_len=max_len,
        )
        review_history.append([{k: v for k, v in item.items() if k != "path"} for item in changed], surface=str(ledger.get("surface") or ""), target_lang=str(ledger.get("target_lang") or ""))
        edited_count = sum(1 for item in changed if item["edited"] != CONFIRMED)
        confirmed_count = len(changed) - edited_count
        head = f"手动修改 {edited_count} 条" + (f"、确认没问题 {confirmed_count} 条" if confirmed_count else "")
        lines = [f"{head}（{stamp}），已写回：{'、'.join(outcome.written)}"]
        for item in changed[:50]:
            if item["edited"] == CONFIRMED:
                after = "没问题（复核误报）"
            else:
                after = "保留原文" if item["edited"] == KEEP_SOURCE else _clip(item["edited"], 40)
            lines.append(f"· {_clip(item['source'], 40)} → {after}")
        if len(changed) > 50:
            lines.append(f"· 另有 {len(changed) - 50} 条")
        lines += [f"输出文件可能在交付后改动过，已原样留了一份：{name}" for name in outcome.kept]
        if outcome.skipped:
            lines.append(f"翻译时没有生成译文文件，这次跳过：{'、'.join(outcome.skipped)}")
        if remembered:
            lines.append(f"已存进记忆库 {remembered} 条（短的始终采用，长句只在整句相同时复用）")
        confirmed = {
            str(row.get("source") or "")
            for entry in ledger.get("files") or []
            for row in entry.get("rows") or []
            if row.get("applied") is not None
        }
        result = drop_confirmed_in_files(drop_confirmed(outcome.result, confirmed), confirmed)
        self._tasks.apply_review_rewrite(task_id, result, lines, manual_count=manual)
        return remembered

    # ── Excel 导出 / 导入 ────────────────────────────────

    def export(self, task_id: str) -> bytes:
        status = self._status(task_id)
        if self._is_cad(status):
            return self._cad.export(task_id)
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        page = self.page(task_id)
        is_pdf = page["kind"] == "pdf"
        format_location = None
        if is_pdf:
            from core.formats.pdf.review_edit import pdf_ledger

            format_location = pdf_ledger.format_export_location
        workbook = Workbook()
        # 两张表（maple 12-05）：「需复核」只放被标出来的；「全部译文」放全部，需复核的标黄排在前面。
        # 两张表都能改，导回时都读；同一句两张表改得不一样，以「需复核」那张为准。
        review_sheet = workbook.create_sheet(_SHEET_REVIEW, 0)
        all_sheet = workbook.create_sheet(_SHEET_ALL, 1)
        for extra in workbook.worksheets[2:]:
            workbook.remove(extra)
        fill = PatternFill("solid", fgColor="FFF2CC")
        headers = _PDF_EXPORT_HEADERS if is_pdf else _EXPORT_HEADERS
        for sheet in (review_sheet, all_sheet):
            sheet.append(list(headers))
            for cell in sheet[1]:
                cell.font = Font(bold=True)
        exported: list[tuple[str, str, str, str]] = []
        labels = self._file_labels(task_id)
        for file in page["files"]:
            label = labels[str(file["key"])]
            for row in sorted(file["rows"], key=lambda item: (not item["review"], item["order"])):
                if is_pdf:
                    writable = row.get("writable", True) is not False
                    edited = "" if not writable else (row["current"] if row["edited_here"] else "")
                    reason = str(row.get("reason") or "")
                    if not writable:
                        if not reason:
                            reason = "原文位于图片或不可安全擦除区域，无法原位改写"
                        elif "不可" not in reason and "无法" not in reason:
                            reason = f"不可原位改写：{reason}"
                    location_label = format_location(row) if format_location is not None else ""
                    values = [
                        label,
                        location_label,
                        row["source"],
                        row["model"],
                        edited,
                        reason,
                        row["count"] or "",
                    ]
                else:
                    edited = row["current"] if row["edited_here"] else ""
                    values = [label, row["source"], row["model"], edited, row["reason"], row["count"] or ""]
                if row["review"] or row.get("flagged"):
                    review_sheet.append(values)
                all_sheet.append(values)
                exported.append((file["key"], row["key"], edited, row["current"] or ""))
                if row["review"]:
                    for cell in all_sheet[all_sheet.max_row]:
                        cell.fill = fill
        columns = "ABCDEFG" if is_pdf else "ABCDEF"
        widths = (24, 18, 48, 48, 48, 30, 10) if is_pdf else (24, 48, 48, 48, 28, 10)
        wrap_slice = slice(2, 6) if is_pdf else slice(1, 5)
        freeze = "C2" if is_pdf else "B2"
        for sheet in (review_sheet, all_sheet):
            for column, width in zip(columns, widths, strict=True):
                sheet.column_dimensions[column].width = width
            workbook_changes.keep_as_text(sheet, "改成")
            for row in sheet.iter_rows(min_row=2):
                for cell in row[wrap_slice]:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
            sheet.freeze_panes = freeze
        workbook_changes.write_record(workbook, exported)
        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def _file_labels(self, task_id: str) -> dict[str, str]:
        files = self._ledger(task_id).get("files") or []
        return workbook_changes.file_labels(
            (str(entry.get("key")), str(entry.get("name") or ""), str(entry.get("path") or "")) for entry in files
        )

    def import_workbook(self, task_id: str, payload: bytes) -> dict[str, Any]:
        status = self._status(task_id)
        self._ensure_idle(task_id)
        if self._is_cad(status):
            return self._cad.import_workbook(task_id, payload)
        from openpyxl import load_workbook

        try:
            workbook = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
        except Exception as exc:
            raise TaskInputError("读不出这个文件，请选择从这里导出、改好后保存的 Excel 文件（.xlsx）。") from exc
        page = self.page(task_id)
        is_pdf = page["kind"] == "pdf"
        labels = self._file_labels(task_id)
        by_name = {labels[str(file["key"])]: file for file in page["files"]}
        twins = {str(file["name"]).strip() for file in page["files"]} - set(by_name)
        loc_indices: dict[str, dict[str, dict[str, Any]]] = {}
        normalize_loc = None
        if is_pdf:
            from core.formats.pdf.review_edit import pdf_ledger

            normalize_loc = pdf_ledger.normalize_export_location
            for file in page["files"]:
                index_map: dict[str, dict[str, Any]] = {}
                for file_row in file["rows"]:
                    index_map[normalize_loc(pdf_ledger.format_export_location(file_row))] = file_row
                    index_map[normalize_loc(str(file_row["key"]))] = file_row
                loc_indices[str(file["key"])] = index_map
        changes: dict[tuple[str, str], str] = {}
        compared = workbook_changes.Changes(workbook, store.load_imported(task_id))
        skipped_unwritable = 0
        matched = False
        # 先读「需复核」再读「全部译文」（老版本导出的只有一张表也能读）；同一句以先读到的修改为准。
        for sheet in sorted(workbook.worksheets, key=lambda item: item.title != _SHEET_REVIEW):
            sheet.reset_dimensions()  # 登记的数据范围写错时照实际格子读
            rows = sheet.iter_rows(values_only=True)
            header = [str(value or "").strip() for value in next(rows, ())]
            try:
                name_col, source_col, edit_col = (header.index(name) for name in ("文件", "原文", "改成"))
            except ValueError:
                continue
            loc_col = header.index("位置") if "位置" in header else None
            need_cols = max(name_col, source_col, edit_col, loc_col if loc_col is not None else 0) + 1
            matched = True
            for values in rows:
                cells = list(values or ())
                if len(cells) < need_cols:
                    cells.extend([None] * (need_cols - len(cells)))
                name, source = str(cells[name_col] or "").strip(), str(cells[source_col] or "")
                edited = str(cells[edit_col] or "").strip()
                file = by_name.get(name)
                if edited and name in twins:  # 以前导出的表：分不清是哪一份，猜错会写进另一份，一条都不导入
                    workbook.close()
                    raise TaskInputError(workbook_changes.same_name_refusal(name))
                if not file or not edited:
                    continue
                row: dict[str, Any] | None = None
                loc_raw = str(cells[loc_col] or "").strip() if loc_col is not None else ""
                if is_pdf and loc_raw and normalize_loc is not None:
                    row = (loc_indices.get(str(file["key"])) or {}).get(normalize_loc(loc_raw))
                else:
                    candidates = [item for item in file["rows"] if item["source"] == source]
                    row = next((item for item in candidates if item.get("writable") is not False), None)
                    if row is None and candidates:
                        row = candidates[0]
                if row is None:
                    continue
                if row.get("writable") is False:
                    skipped_unwritable += 1
                    continue
                current = str(row["current"] or "").strip()
                if not compared.is_change(sheet.title, str(file["key"]), str(row["key"]), edited, current):
                    continue
                changes.setdefault((str(file["key"]), row["key"]), edited)
        if not matched:
            workbook.close()
            raise TaskInputError("表头不对：需要「文件」「原文」「改成」三列，请用从这里导出的表格修改。")
        count = 0
        for (file_key, row_key), edited in changes.items():
            self.save(task_id, file_key, row_key, edited)
            count += 1
        if compared.cells:
            with DATA_LOCK:
                self._status(task_id)  # 记录可能刚被删掉：不能把目录又建回来
                store.save_imported(task_id, compared.export_id, compared.cells)
        workbook.close()
        result: dict[str, Any] = {"rows": count}
        if skipped_unwritable:
            result["skipped"] = skipped_unwritable
        return result

    # ── CAD：接到同一套接口上 ───────────────────────────

    def _cad_page(self, task_id: str, status: Mapping[str, Any] | None = None) -> dict[str, Any]:
        review = self._cad.review(task_id)
        asks = self.asks.states(task_id)
        files = []
        totals = {"rows": 0, "review": 0, "pending": 0, "applied": 0}
        reasons = {"unresolved": "没有拿到有效译文，图上是原文", "review": "没有用记忆库里设定的译法"}
        for file in review.get("files") or []:
            sources = [str(row.get("source") or "") for row in file.get("rows") or []]
            rows = []
            for index, row in enumerate(file.get("rows") or []):
                row_status = str(row.get("status") or "")
                review_row = row_status in {"unresolved", "review"} or bool(row.get("crowded"))
                reason = str(row.get("reason") or "") or reasons.get(row_status, "")
                if row.get("crowded") and not reason:
                    reason = "图上放不下，可能压到别的文字"
                rows.append({
                    "key": row["source"],
                    "source": row["source"],
                    "model": row.get("original") or "",
                    "current": row.get("translation") or "",
                    "kept": row_status == "kept" and not row.get("edited"),
                    "pending": bool(row.get("edited")),
                    "applied": False,
                    "review": review_row and not row.get("edited"),
                    "flagged": review_row,
                    "confirmed": False,
                    "reason": reason,
                    "count": row.get("count"),
                    "issue": None,
                    "before": [_clip(text) for text in sources[max(0, index - _CONTEXT_ITEMS):index]],
                    "after": [_clip(text) for text in sources[index + 1:index + 1 + _CONTEXT_ITEMS]],
                    "order": index,
                    "ask": asks.get(f"{file['key']}\u0000{row['source']}"),
                })
                totals["review"] += int(rows[-1]["review"])
                totals["pending"] += int(rows[-1]["pending"])
            totals["rows"] += len(rows)
            files.append({
                "key": file["key"], "name": file.get("name"), "output_name": file.get("output_name"),
                "memory_scope": default_scope(str(file.get("source_path") or "")), "rows": rows,
            })
        rewrite_state = review.get("rewrite") or {"active": False}
        rewrite_active = bool(rewrite_state.get("active"))
        if not rewrite_active and totals["rows"] <= 0:
            if status is not None and _is_failed_or_cancelled(status):
                raise TaskInputError(_failed_empty_reason(status))
            raise TaskInputError("这次任务暂无可复核的译文内容。")
        unwritable = [file for file in review.get("files") or [] if not file.get("rewritable")]
        return {
            "task_id": task_id,
            "kind": "cad",
            "target_lang": review.get("target_lang") or "",
            "rewritable": len(unwritable) < len(review.get("files") or []),
            "reason": str(unwritable[0].get("reason") or "") if unwritable else "",
            "files": files,
            "totals": totals,
            "rewrite": rewrite_state,
            "last_rewrite": None,
            "max_len": review_memory.current_max_len(),
            "asking": sum(1 for item in asks.values() if item.get("state") == "running"),
        }

    def _cad_save(self, task_id: str, file_key: str, changes: Mapping[str, str | None]) -> dict[str, Any]:
        if CONFIRMED in changes.values():
            raise TaskInputError("CAD 图纸还不能标「没问题」，请直接改译文或保留原文。")
        values = {key: ("" if value is None else (key if value == KEEP_SOURCE else value)) for key, value in changes.items()}
        review = self._cad.review(task_id)
        self._cad.save(task_id, file_key, values)
        out: dict[str, Any] = {"pending": _cad_pending(review, {file_key: values})}
        file = next((item for item in review.get("files") or [] if str(item.get("key")) == file_key), {})
        for row in file.get("rows") or []:
            if row["source"] in values:
                out["current"] = values[row["source"]].strip() or row.get("original") or ""
        return out


def _shown_text(row: Mapping[str, Any], value: str | None) -> tuple[Any, bool]:
    """这一条现在的译文、是不是保留原文；``value`` 是 current_values 里的值，没动过为 ``None``。"""
    untouched = value is None or value == CONFIRMED
    current = row.get("translation") if untouched else value
    if current == KEEP_SOURCE:
        return row.get("source"), True
    return current, untouched and bool(row.get("kept"))


def _cad_pending(review: Mapping[str, Any], changes: Mapping[str, Mapping[str, str]]) -> int:
    """存好这些修改后还有几条没写回。用保存前读到的算：存好以后不再读，免得读不了时把已存好的报成失败。"""
    count = 0
    for file in review.get("files") or []:
        changed = changes.get(str(file.get("key") or ""), {})
        for row in file.get("rows") or []:
            value = str(changed.get(row["source"], row.get("translation") if row.get("edited") else "") or "").strip()
            count += bool(value) and value != row.get("original")
    return count
