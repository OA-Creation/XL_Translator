"""Background, cancellable TM-cleaning runner for the unified task center."""

from __future__ import annotations

import queue
import threading
import time
from typing import Any

from loguru import logger

from core.engine_dispatcher import build_engine
from core.model_roles import ROLE_CLEANER, resolve_effective_model_config, settings_for_text_role
from core.model_throughput import get_model_throughput
from core.runner_base import BaseTaskRunner
from core.task_runner_messages import (
    DoneMsg,
    ErrorMsg,
    LogMsg,
    ProgressMsg,
    StatusMsg,
    StoppedMsg,
)
from core.user_facing_errors import user_facing_reason
from core.tm_cleaner import TmCleaningBatchError, run_cleaning
from core.tm_conflict_judge import ConflictJudgeError, run_conflict_judging
from settings import AppSettings


class TmCleaningTaskRunner(BaseTaskRunner):
    """Turn suggestion-only TM cleaning into a normal managed background task."""

    def __init__(
        self,
        *,
        lang_pair: str,
        settings: AppSettings,
        job: str = "clean",
        key_overrides: dict[str, str] | None = None,
        api_scheduler: Any = None,
    ) -> None:
        self._lang_pair = str(lang_pair or "").strip()
        # clean：清洗出建议；conflicts：一键让模型裁决待裁决冲突（core/tm_conflict_judge.py）。
        self._job = "conflicts" if job == "conflicts" else "clean"
        self._settings = settings
        self._key_overrides = dict(key_overrides or {})
        self._api_scheduler = api_scheduler
        self._queue: queue.Queue[Any] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def _run(self) -> None:
        if self._job == "conflicts":
            self._run_conflict_judging()
            return
        started_at = time.monotonic()
        try:
            self._queue.put(StatusMsg("状态：正在准备记忆库清洗建议…"))
            effective = resolve_effective_model_config(self._settings, ROLE_CLEANER)
            throughput = get_model_throughput(self._settings, effective)
            clean_settings = settings_for_text_role(self._settings, ROLE_CLEANER)
            suggestions = run_cleaning(
                self._lang_pair,
                build_engine(clean_settings),
                batch_size=throughput.batch_size or clean_settings.engine.batch_size,
                concurrency=throughput.concurrency,
                extra_prompt=self._settings.cleaner_prompt_extras.get(self._lang_pair, ""),
                full_override_prompt=self._settings.cleaner_full_prompt_overrides.get(
                    self._lang_pair, ""
                ),
                custom_target_langs=self._settings.custom_target_langs,
                cancel_event=self._stop_event,
                api_scheduler=self._api_scheduler,
                progress_callback=self._on_progress,
            )
            elapsed = time.monotonic() - started_at
            if self._stop_event.is_set():
                self._queue.put(
                    StoppedMsg(
                        message="记忆库清洗已停止，未写入任何建议。",
                        kpi={"suggestion_count": len(suggestions), "elapsed_sec": elapsed},
                    )
                )
                return
            # Suggestions themselves include TM source/target contents and
            # must remain in the dedicated TM review workflow, not task logs.
            self._queue.put(
                DoneMsg(
                    output_dir="",
                    file_results=[],
                    elapsed_sec=elapsed,
                    tm_hit_count=0,
                    api_call_count=0,
                    kpi={"suggestion_count": len(suggestions), "elapsed_sec": elapsed},
                    language={"lang_pair": self._lang_pair},
                )
            )
        except TmCleaningBatchError as exc:
            message = str(exc)
            if exc.partial_suggestions:
                # 0 API 的惯例归一建议、以及失败前成功批次的模型建议都已写进建议表——
                # 说清楚它们没受失败影响，用户现在就能在建议列表里看到
                from_model = sum(1 for s in exc.partial_suggestions if s in exc.model_suggestions)
                detail = f"，其中 {from_model} 条来自模型" if from_model else "（均按固定规则自动生成，未调用模型）"
                message += (
                    f"（已生成并保存 {len(exc.partial_suggestions)} 条建议{detail}，可在清洗建议列表中查看）"
                )
            self._queue.put(ErrorMsg(message=message))
        except Exception as exc:  # noqa: BLE001 - report via managed task SSE.
            logger.opt(exception=exc).warning(f"[记忆库清洗] 任务失败：{exc!r}")
            self._queue.put(
                ErrorMsg(
                    message="记忆库清洗未能完成："
                    + user_facing_reason(exc, fallback="发生意外问题，请重试。")
                )
            )

    def _run_conflict_judging(self) -> None:
        started_at = time.monotonic()
        try:
            self._queue.put(StatusMsg("状态：正在让模型裁决记忆库冲突…"))
            # 冲突通常只有几条到几十条，20 条一批串行即可，不按吞吐设置并发。
            judge_settings = settings_for_text_role(self._settings, ROLE_CLEANER)
            summary = run_conflict_judging(
                self._lang_pair,
                build_engine(judge_settings),
                custom_target_langs=self._settings.custom_target_langs,
                cancel_event=self._stop_event,
                api_scheduler=self._api_scheduler,
                progress_callback=self._on_progress,
            )
            elapsed = time.monotonic() - started_at
            kpi = {
                "conflict_total": int(summary.get("total") or 0),
                "conflict_applied": int(summary.get("applied") or 0),
                "conflict_suggested": int(summary.get("suggested") or 0),
                "conflict_unsure": int(summary.get("unsure") or 0)
                + int(summary.get("no_answer") or 0),
                "conflict_closed": int(summary.get("closed_without_model") or 0),
                "elapsed_sec": elapsed,
            }
            if self._stop_event.is_set():
                self._queue.put(
                    StoppedMsg(message="冲突裁决已停止；已完成的结论可在记忆库页撤销。", kpi=kpi)
                )
                return
            self._queue.put(
                DoneMsg(
                    output_dir="",
                    file_results=[],
                    elapsed_sec=elapsed,
                    tm_hit_count=0,
                    api_call_count=0,
                    kpi=kpi,
                    language={"lang_pair": self._lang_pair},
                )
            )
        except ConflictJudgeError as exc:
            self._queue.put(
                ErrorMsg(
                    message="冲突裁决未能完成："
                    + user_facing_reason(exc, fallback="模型没有返回可用结论，请稍后重试。")
                )
            )
        except Exception as exc:  # noqa: BLE001 - report via managed task SSE.
            logger.opt(exception=exc).warning(f"[记忆库冲突裁决] 任务失败：{exc!r}")
            self._queue.put(
                ErrorMsg(
                    message="冲突裁决未能完成："
                    + user_facing_reason(exc, fallback="发生意外问题，请重试。")
                )
            )

    def _on_progress(self, payload: dict[str, Any]) -> None:
        self._queue.put(
            ProgressMsg(
                phase_index=1,
                phase_total=1,
                phase_name="记忆库冲突裁决" if self._job == "conflicts" else "记忆库清洗",
                step_done=int(payload.get("done") or 0),
                step_total=max(1, int(payload.get("total") or 1)),
            )
        )
        self._queue.put(LogMsg(level="INFO", message="记忆库清洗进度已更新", visible=False))
