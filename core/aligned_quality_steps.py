"""扩展格式（PPT、文本、字幕）和 CAD 补齐的几道质量工序，Excel、Word 早就有。

工序编号对应 ``docs/UNIFIED_CORE_STEP_INVENTORY_2026-12-02.md``。这几道在 Excel、Word 里
是各自执行器内联的；扩展格式和 CAD 走 ``TextTranslationService``，把同样的规则收在这里，
两边各调一次，统一核心（工作包 5.1 起）搬家时直接登记成接入规则：

- :func:`repair_residuals`：R6.2 残留修复阶梯。序号这种能确定修的直接改，改不了的带着残留
  片段请模型补译（``core.residual_repair.run_repair_ladder``，护栏、并发、熔断与 Excel、Word
  同一处），验收不过绝不覆盖原译文；
- :func:`store_final_sentences`：R9.1 / R9.2 整句最终译文存进记忆库，入库口照样用
  ``sanitize_tm_pairs`` 拦带残留的。

每道各有一个内部开关（``core.internal_switches``），调用方先看开关再调。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from loguru import logger

from core import tm_manager
from core.call_ledger import with_purpose
from core.fit_shorten import ShortenItem, shorten_to_fit
from core.residual_pipeline import ResidualUnitReport, run_residual_pass
from core.residual_repair import (
    DEFAULT_REPAIR_BREAKER_THRESHOLD,
    DEFAULT_REPAIR_MAX_UNITS,
    REPAIR_METHOD_LABELS,
    run_repair_ladder,
)
from core.tm_hygiene import sanitize_tm_pairs, tm_hygiene_log_lines
from core.translation_protocol import should_store_translation_in_tm
from core.user_facing_errors import user_facing_reason

if TYPE_CHECKING:
    from core.cad_pair_check import PairCheck, PairCheckResult

Log = Callable[[str, str], None]


def _no_log(_level: str, _message: str) -> None:
    return None


# ── R6.2 残留修复阶梯 ──────────────────────────────────────────────────────


@dataclass
class ResidualRepairResult:
    """一份文件（一张图纸）的残留体检加修复结果。"""

    #: 原文 → 改好的译文（确定性修复和模型补译验收通过的），调用方直接更新译文表。
    fixes: dict[str, str] = field(default_factory=dict)
    #: 仍带残留、要标需复核的原文 → 残留片段（报告里写给人看）。
    remaining: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: 只留了「万」「亿」这类数量单位的（12万 m²）：放行，记一笔。
    released: list[ResidualUnitReport] = field(default_factory=list)
    #: 确定性修复（序号前缀）的条数。
    auto_fixed: int = 0
    #: 模型补译验收通过的条数，按方法分。
    repaired: dict[str, int] = field(default_factory=dict)
    #: 本次发出的补译请求数（每条最多两次：局部修正、整句重译）。
    requests: int = 0
    #: 停止时还没轮到补译的条数。
    stopped: int = 0
    convention: str = ""


def repair_residuals(
    pairs: Iterable[tuple[str, str]],
    *,
    target_lang: str,
    engine: object | None,
    document_note: str = "",
    concurrency: int = 1,
    api_scheduler: object | None = None,
    should_stop: Callable[[], bool] | None = None,
    log: Log = _no_log,
    label: str = "",
) -> ResidualRepairResult:
    """残留体检 + 确定性序号修复 + 修复阶梯（与 Excel、Word 的 ``rules_task.run_residual_repair`` 同一套阶梯）。

    ``engine`` 不能对话（``chat``）或为空时只做确定性修复，其余照旧标需复核。
    """
    result = ResidualRepairResult()
    residual = run_residual_pass(list(pairs), target_lang=target_lang)
    result.convention = residual.convention
    result.fixes.update(residual.fixes)
    result.auto_fixed = len(residual.auto_fixed)
    result.released = list(residual.released_notes)
    pending = list(residual.needs_review)
    prefix = f"{label}：" if label else ""
    if residual.auto_fixed:
        log("INFO", f"{prefix}残留序号已自动修复 {len(residual.auto_fixed)} 段")
    send = getattr(engine, "chat", None) if engine is not None else None
    if pending and callable(send) and not (should_stop is not None and should_stop()):
        counted: list[int] = [0]

        def counting_send(system: str, user: str):
            counted[0] += 1
            return send(system, user)

        log("INFO", f"{prefix}{len(pending)} 段译文中仍夹着原文，正在请模型补译")
        ladder = run_repair_ladder(
            pending,
            target_lang=target_lang,
            send=counting_send,
            convention=residual.convention,
            document_note=document_note,
            max_units=DEFAULT_REPAIR_MAX_UNITS,
            breaker_threshold=DEFAULT_REPAIR_BREAKER_THRESHOLD,
            should_stop=should_stop,
            max_workers=max(1, int(concurrency or 1)),
            api_scheduler=api_scheduler,
        )
        result.requests = counted[0]
        result.fixes.update(ladder.accepted)
        result.repaired = dict(ladder.method_counts)
        result.stopped = ladder.stopped_count
        pending = list(ladder.remaining)
        repaired = sum(ladder.method_counts.values())
        if repaired:
            detail = "、".join(
                f"{REPAIR_METHOD_LABELS.get(method, method)} {count} 处"
                for method, count in sorted(ladder.method_counts.items())
            )
            log("OK", f"{prefix}已自动补译 {repaired} 处遗留的原文（{detail}）")
        if ladder.over_cap_count:
            log(
                "WARN",
                f"{prefix}遗留原文的译文超出单次自动补译上限（{DEFAULT_REPAIR_MAX_UNITS} 条），"
                f"超出的 {ladder.over_cap_count} 条本次未自动补译，已标为需复核",
            )
        if ladder.breaker_tripped:
            log("WARN", f"{prefix}自动补译连续 {DEFAULT_REPAIR_BREAKER_THRESHOLD} 次失败，已停止，剩下的已标为需复核")
    for unit in pending:
        result.remaining[unit.source_text] = tuple(unit.spans)
    return result


def residual_reason(spans: Iterable[str], base: str) -> str:
    """需复核原因：「译文中仍有原文：«…»、«…»」。"""
    shown = "、".join(f"«{span}»" for span in list(spans)[:3])
    return f"{base}：{shown}" if shown else base


# ── R9.1 / R9.2 整句最终译文存进记忆库 ─────────────────────────────────────


def store_final_sentences(
    pairs: Mapping[str, str],
    *,
    pair_for_text: Callable[[str], str | None],
    target_lang: str,
    max_len: int,
    engine_name: str = "",
    task_id: str = "",
    convention: str = "",
    log: Log = _no_log,
) -> tuple[int, str | None]:
    """把 ``{原文: 最终译文}`` 按语言对存进记忆库，返回（存了几条, 出错时给用户看的一句话）。

    调用方先排除不该存的（需复核的、复查后才采用的、写最后一版的、夹杂多种语言的、
    「自动识别场景」下离开上下文会译错的短词）。这里再过两道与 Excel、Word 相同的门：
    ``should_store_translation_in_tm``（空的、与原文相同的不存）和 ``sanitize_tm_pairs``
    （仍带残留的不存，序号和标题写法统一）。``pair_for_text`` 判断不了语言对的不存。

    写记忆库失败不影响已经翻好的文件，只返回一句提示。
    """
    candidates = [
        (str(source), str(target))
        for source, target in pairs.items()
        if should_store_translation_in_tm(str(source), str(target or ""))
    ]
    if not candidates:
        return 0, None
    try:
        hygiene = sanitize_tm_pairs(candidates, target_lang=target_lang, convention=convention)
        for level, message in tm_hygiene_log_lines(hygiene):
            log(level, message)
        grouped: dict[str, list[tuple[str, str]]] = {}
        for source, target in hygiene.pairs:
            lang_pair = pair_for_text(source)
            if lang_pair:
                grouped.setdefault(lang_pair, []).append((source, target))
        written = 0
        for lang_pair, items in grouped.items():
            written += tm_manager.insert_batch(
                items, lang_pair, max_len, engine_name, sync_reverse=False, task_id=task_id
            )
    except Exception as exc:  # noqa: BLE001 - never lose a translated file over the memory
        logger.warning(f"记忆库写入失败原始错误：{exc!r}")
        return 0, "记忆库写入失败。本次译文不受影响，但译文未保存到记忆库：" + user_facing_reason(
            exc, fallback="记忆库暂时无法写入。"
        )
    if written:
        log("INFO", f"已存入记忆库 {written} 条")
    return written, None


# ── 接到 TextTranslationService 上 ─────────────────────────────────────────


class ServiceQualitySteps:
    """用一个 ``TextTranslationService``（扩展格式、CAD）的引擎、速率和记忆库设置跑上面两道工序。"""

    def __init__(self, service: object) -> None:
        self._service = service

    def _engine(self) -> object | None:
        try:
            return self._service.engine()  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - optional step, translation goes on
            logger.warning(f"取不到翻译引擎，跳过补译：{exc!r}")
            return None

    def repair_residuals(
        self,
        pairs: Iterable[tuple[str, str]],
        *,
        target_lang: str,
        document_note: str = "",
        should_stop: Callable[[], bool] | None = None,
        log: Log = _no_log,
        label: str = "",
    ) -> ResidualRepairResult:
        service = self._service
        rate = getattr(service, "rate", None)
        engine = self._engine()
        return repair_residuals(
            pairs,
            target_lang=target_lang,
            engine=engine if engine is not None and callable(getattr(engine, "chat", None)) else None,
            document_note=document_note,
            # 补译按翻译的并发设置同时修；本地模型一次一个（与 Excel 相同）。
            concurrency=1 if getattr(rate, "mode", "") == "local" else int(getattr(rate, "concurrency", 1) or 1),
            api_scheduler=getattr(service, "api_scheduler", None),
            should_stop=should_stop,
            log=log,
            label=label,
        )

    def shorten_to_fit(
        self,
        items: Iterable[ShortenItem],
        *,
        target_lang: str,
        document_note: str = "",
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, str]:
        """R6.9：放不下的短标签请模型按字数改短（``core.fit_shorten``）；引擎不能对话时什么都不做。"""
        engine = self._engine()
        chat = getattr(engine, "chat", None) if engine is not None else None
        if not callable(chat):
            return {}

        def send(system: str, user: str) -> str:
            return str(chat(system, user) or "")

        return shorten_to_fit(
            items, target_lang=target_lang, send=send, document_note=document_note, should_stop=should_stop,
        )

    def judge_translation_pairs(
        self,
        checks: Sequence[PairCheck],
        *,
        source_lang: str,
        target_lang: str,
        should_stop: Callable[[], bool] | None = None,
    ) -> PairCheckResult | None:
        """CAD 图上拿不准的「旁边这段是不是已有译文」，批量问「统一与复核」的模型（没配用文本翻译模型）。

        两个模型都不能对话时返回 ``None``（按规则那一层的结果办）。
        """
        from core.cad_pair_check import check_pairs
        from core.document_terms import cleaner_engine_factory

        settings = getattr(self._service, "settings", None)
        engine = None
        answered_by = "cleaner"
        if settings is not None:
            try:
                engine = cleaner_engine_factory(settings)()
            except Exception as exc:  # noqa: BLE001 - optional step, the rule layer's result stands
                logger.warning(f"统一与复核模型建不起来，改用文本翻译模型核对已有译文：{exc!r}")
                engine = None
        if engine is None or not callable(getattr(engine, "chat", None)):
            engine = self._engine()
            answered_by = "translation"
        chat = getattr(engine, "chat", None) if engine is not None else None
        if not callable(chat):
            return None

        @with_purpose("pair_check")
        def send(system: str, user: str) -> str:
            return str(chat(system, user) or "")

        result = check_pairs(
            checks, send, source_lang=source_lang, target_lang=target_lang, should_stop=should_stop,
        )
        result.answered_by = answered_by
        return result

    def store_sentences(
        self,
        pairs: Mapping[str, str],
        *,
        pair_for_text: Callable[[str], str | None],
        target_lang: str,
        convention: str = "",
        log: Log = _no_log,
    ) -> int:
        settings = getattr(self._service, "settings", None)
        tm_settings = getattr(settings, "tm", None)
        if tm_settings is None or not pairs:
            return 0
        engine = self._engine()
        written, error = store_final_sentences(
            pairs,
            pair_for_text=pair_for_text,
            target_lang=target_lang,
            max_len=int(getattr(tm_settings, "max_len", 0) or 0),
            engine_name=str(getattr(engine, "engine_name", "") or ""),
            convention=convention,
            log=log,
        )
        if error:
            log("WARN", error)
        return written


__all__ = [
    "ResidualRepairResult",
    "ServiceQualitySteps",
    "repair_residuals",
    "residual_reason",
    "store_final_sentences",
]
