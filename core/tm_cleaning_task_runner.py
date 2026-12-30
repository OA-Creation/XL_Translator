"""Background, cancellable TM-cleaning runner for the unified task center."""

from __future__ import annotations

import queue
import threading
import time
from typing import Any

from loguru import logger

from core.engine_dispatcher import build_engine
from core.model_roles import ROLE_CLEANER, connection_key_overrides, resolve_effective_model_config, settings_for_text_role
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
from core.tm_checkup import CheckupError, run_checkup
from core.tm_conflict_judge import ConflictJudgeError, as_int, run_conflict_judging
from settings import AppSettings, current_key_overrides, provider_key_overrides


def _build_cleaner_engine(settings: AppSettings, cleaner_settings: AppSettings):
    """同一个地址可能有几把密钥，这里要用统一与复核自己那把。"""
    config = resolve_effective_model_config(settings, ROLE_CLEANER)
    with provider_key_overrides({**(current_key_overrides() or {}), **connection_key_overrides(config)}):
        return build_engine(cleaner_settings)


class TmCleaningTaskRunner(BaseTaskRunner):
    """Turn suggestion-only TM cleaning into a normal managed background task."""

    def __init__(
        self,
        *,
        lang_pair: str,
        settings: AppSettings,
        job: str = "clean",
        include_manual: bool = False,
        only_new: bool = True,
        key_overrides: dict[str, str] | None = None,
        api_scheduler: Any = None,
    ) -> None:
        self._lang_pair = str(lang_pair or "").strip()
        # clean：旧的清洗（只改译文）；conflicts：一键让模型裁决待裁决冲突
        # （core/tm_conflict_judge.py）；checkup：记忆库体检（core/tm_checkup.py）。
        self._job = job if job in ("conflicts", "checkup") else "clean"
        self._include_manual = bool(include_manual)
        self._only_new = bool(only_new)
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
        if self._job == "checkup":
            self._run_checkup()
            return
        started_at = time.monotonic()
        try:
            self._queue.put(StatusMsg("状态：正在准备记忆库清洗建议…"))
            effective = resolve_effective_model_config(self._settings, ROLE_CLEANER)
            throughput = get_model_throughput(self._settings, effective)
            clean_settings = settings_for_text_role(self._settings, ROLE_CLEANER)
            suggestions = run_cleaning(
                self._lang_pair,
                _build_cleaner_engine(self._settings, clean_settings),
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
            self._queue.put(StatusMsg("状态：正在让模型判断记忆库冲突…"))
            # 冲突通常只有几条到几十条，20 条一批串行即可，不按吞吐设置并发。
            judge_settings = settings_for_text_role(self._settings, ROLE_CLEANER)
            summary = run_conflict_judging(
                self._lang_pair,
                _build_cleaner_engine(self._settings, judge_settings),
                custom_target_langs=self._settings.custom_target_langs,
                cancel_event=self._stop_event,
                api_scheduler=self._api_scheduler,
                progress_callback=self._on_progress,
            )
            elapsed = time.monotonic() - started_at
            kpi = {
                "conflict_total": as_int(summary.get("total")),
                "conflict_applied": as_int(summary.get("applied")),
                "conflict_suggested": as_int(summary.get("suggested")),
                "conflict_unsure": as_int(summary.get("unsure"))
                + as_int(summary.get("no_answer")),
                "conflict_closed": as_int(summary.get("closed_without_model")),
                "elapsed_sec": elapsed,
            }
            if self._stop_event.is_set():
                self._queue.put(
                    StoppedMsg(message="冲突判断已停止；已完成的结论可在记忆库页撤销。", kpi=kpi)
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
                    message="冲突判断未能完成："
                    + user_facing_reason(exc, fallback="模型没有返回可用结论，请稍后重试。")
                )
            )
        except Exception as exc:  # noqa: BLE001 - report via managed task SSE.
            logger.opt(exception=exc).warning(f"[记忆库冲突判断] 任务失败：{exc!r}")
            self._queue.put(
                ErrorMsg(
                    message="冲突判断未能完成："
                    + user_facing_reason(exc, fallback="发生意外问题，请重试。")
                )
            )

    def _run_checkup(self) -> None:
        started_at = time.monotonic()
        try:
            self._queue.put(StatusMsg("状态：正在给记忆库做体检…"))
            effective = resolve_effective_model_config(self._settings, ROLE_CLEANER)
            throughput = get_model_throughput(self._settings, effective)
            checkup_settings = settings_for_text_role(self._settings, ROLE_CLEANER)
            summary = run_checkup(
                self._lang_pair,
                _build_cleaner_engine(self._settings, checkup_settings),
                include_manual=self._include_manual,
                only_new=self._only_new,
                concurrency=throughput.concurrency,
                extra_prompt=self._settings.cleaner_prompt_extras.get(self._lang_pair, ""),
                custom_target_langs=self._settings.custom_target_langs,
                cancel_event=self._stop_event,
                api_scheduler=self._api_scheduler,
                progress_callback=self._on_progress,
            )
            elapsed = time.monotonic() - started_at
            kpi = self._checkup_kpi(summary, elapsed)
            if self._stop_event.is_set():
                self._queue.put(
                    StoppedMsg(message="记忆库体检已停止；已查完的组的建议可在记忆库页查看。", kpi=kpi)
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
        except CheckupError as exc:
            self._queue.put(
                ErrorMsg(
                    message="记忆库体检未能完成："
                    + user_facing_reason(exc, fallback="模型没有返回可用结论，请稍后重试。")
                    + "（按固定规则找到的建议已保存）"
                )
            )
        except Exception as exc:  # noqa: BLE001 - report via managed task SSE.
            logger.opt(exception=exc).warning(f"[记忆库体检] 任务失败：{exc!r}")
            self._queue.put(
                ErrorMsg(
                    message="记忆库体检未能完成："
                    + user_facing_reason(exc, fallback="发生意外问题，请重试。")
                )
            )

    @staticmethod
    def _checkup_kpi(summary: dict[str, Any], elapsed: float) -> dict[str, Any]:
        return {
            "checkup_groups": as_int(summary.get("groups")),
            "checkup_entries": as_int(summary.get("entries")),
            "suggestion_count": as_int(summary.get("rule_findings"))
            + as_int(summary.get("model_findings")),
            "checkup_failed_batches": as_int(summary.get("failed_batches")),
            "elapsed_sec": elapsed,
        }

    def _on_progress(self, payload: dict[str, Any]) -> None:
        self._queue.put(
            ProgressMsg(
                phase_index=1,
                phase_total=1,
                phase_name={
                    "conflicts": "记忆库冲突判断",
                    "checkup": "记忆库体检",
                }.get(self._job, "记忆库清洗"),
                step_done=int(payload.get("done") or 0),
                step_total=max(1, int(payload.get("total") or 1)),
            )
        )
        self._queue.put(LogMsg(level="INFO", message="记忆库清洗进度已更新", visible=False))
