"""全文审校接进翻译流程的那一步（工作包 4，细则 9.8）：Word 和 Excel 共用。

放在标题用词审校之后、页码和标题写法归一、关键信息核对之前。按 ``core.unit_order`` 的先后表
取出每条原文（一条原文只在它第一次出现的位置出现一次：只翻一次、处处相同），连同
``core.context_pack`` 记下的位置和表头、记忆库里定下的术语，交给 ``core.full_review``。

- 记忆库整段命中的译文、已标需复核的、原样保留的：只读或不进窗口（细则 9.4）。
- 模型第一次被用来审校时先过小测验（``core.review_quiz``），不及格就不做窗口审校。
- 审校出错、被停止：译文保持原样，任务照常往下走（细则 9.9）。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from loguru import logger

from core.full_review import (
    FullReviewResult,
    ReviewUnit,
    WindowSize,
    make_reviser,
    run_full_review,
)
from translator_adapter import labels

#: 先后表里的类型 → 审校用的类型（相同的直接沿用）
_FOLD_KIND = {"cell": labels.TABLE_CELL, "label": labels.FORM_LABEL}


def _term_pairs(term_session: Any, text: str) -> tuple[tuple[str, str], ...]:
    """这一条里「始终采用」的记忆库词条和本文档定下的统一用词：(原文, 译法)。"""
    index = getattr(term_session, "index", None)
    if index is None:
        return ()
    from core.tm_terms import USAGE_ALWAYS, USAGE_DOCUMENT

    try:
        hits = index.scan(text, include_scene=False)
    except Exception as exc:  # noqa: BLE001 - terms only tighten the gate; without them it still works
        logger.debug(f"全文审校：取术语失败：{exc!r}")
        return ()
    return tuple(
        (hit.source, hit.expected)
        for hit in hits
        if not hit.whole and hit.expected and hit.usage in (USAGE_ALWAYS, USAGE_DOCUMENT)
    )


def build_units(
    *,
    translations: Mapping[str, Any],
    unit_order: Any,
    context_pack: Any = None,
    occurrences: Callable[[str], int] = lambda _text: 1,
    readonly: Iterable[str] = (),
    skip: Iterable[str] = (),
    term_session: Any = None,
) -> list[ReviewUnit]:
    from core.translation_protocol import is_replace_translation
    from core.translation_review import is_kept_as_is

    readonly = set(readonly)
    skip = set(skip)
    units: list[ReviewUnit] = []
    for text, place in unit_order.entries():
        value = translations.get(text)
        if not isinstance(value, str) or text in skip or not value.strip() or is_replace_translation(value):
            continue
        facts = context_pack.facts(text) if context_pack is not None else None
        where = " > ".join(facts.place) if facts is not None and facts.place else ""
        header = " ｜ ".join(
            part for part in ((facts.header or "", facts.row or "") if facts is not None else ()) if part
        )
        units.append(
            ReviewUnit(
                id=str(place.seq),
                source=text,
                translation=value,
                block=tuple(place.block) if isinstance(place.block, tuple) else (place.block,),
                parent=tuple(place.parent) if isinstance(place.parent, tuple) else (place.parent,),
                kind=_FOLD_KIND.get(place.kind or "", place.kind or ""),
                place=where,
                header=header,
                occurrences=max(1, int(occurrences(text) or 1)),
                editable=text not in readonly and not is_kept_as_is(text, value),
                terms=_term_pairs(term_session, text),
            )
        )
    return units


def rule_problem_for(source_lang: str, target_lang: str) -> Callable[[str, str], str]:
    """把关用的规则检查：严格档（和 Excel 现在的放行规则同一档），返回问题代码，空串 = 通过。"""
    from core.translation_filter import validate_translation

    def problem(source: str, translation: str) -> str:
        result = validate_translation(source, translation, target_lang=target_lang, source_lang=source_lang)
        return "" if result.is_pass else ",".join(sorted({issue.code for issue in result.issues}))

    return problem


def run_step(
    *,
    engine: Any,
    translations: dict[str, Any],
    unit_order: Any,
    context_pack: Any = None,
    occurrences: Callable[[str], int] = lambda _text: 1,
    readonly: Iterable[str] = (),
    skip: Iterable[str] = (),
    term_session: Any = None,
    source_lang: str,
    target_lang: str,
    document_note: str = "",
    retry_prompt: str = "",
    api_scheduler: Any = None,
    should_stop: Callable[[], bool] | None = None,
    concurrency: int = 1,
    reason_lang: str = "zh",
    log: Callable[[str, str], None] = lambda _level, _message: None,
) -> FullReviewResult | None:
    """审校并把采用的改动写回 ``translations``。没做（没有先后表、模型不能对话、
    没过小测验、被停止）返回 ``None`` 或带 ``skipped_reason`` 的结果。"""
    from core.zh_hant import fix_translation
    from engines.base_engine import engine_supports_chat

    if unit_order is None or not engine_supports_chat(engine):
        return None
    if should_stop is not None and should_stop():
        return None
    units = build_units(
        translations=translations,
        unit_order=unit_order,
        context_pack=context_pack,
        occurrences=occurrences,
        readonly=readonly,
        skip=skip,
        term_session=term_session,
    )
    from core.full_review import too_short

    if too_short(units):
        logger.info("[全文审校] 文档很短，不做窗口审校")
        return FullReviewResult(skipped_reason="too_short")

    from core.review_quiz import model_can_review

    passed, record = model_can_review(engine, api_scheduler=api_scheduler, should_stop=should_stop)
    if passed is None:
        if should_stop is not None and should_stop():
            return None
        # 不能静默少一步（2026-12-03 中转站忙时尺子 12 份里 9 份没审）：WARN 进运行日志，任务详情也写一句。
        log(
            "WARN",
            "全文审校这次没有做：模型服务繁忙，审校前的小测验多次请求都没成功，没能确认这个模型能否胜任审校。"
            "译文已照常完成各道检查；下次翻译会重新测。",
        )
        return FullReviewResult(skipped_reason="quiz_unfinished")
    if (record or {}).get("reused_stale"):
        log("INFO", "全文审校：模型服务繁忙，审校前的小测验没跑完，沿用这个模型上次的测验结论。")
    if not passed:
        found = (record or {}).get("found")
        wrong = (record or {}).get("wrong")
        log(
            "WARN",
            f"全文审校：当前模型没有通过审校小测验（{found}/{wrong} 处错误被查出），不做全文审校；"
            "换一个更强的模型可以开启。",
        )
        return FullReviewResult(skipped_reason="quiz_failed")

    log("INFO", "正在进行全文审校：按段通读译文，检查指代、前后连贯和用词是否一致…")
    result = run_full_review(
        units,
        engine=engine,
        source_lang=source_lang,
        target_lang=target_lang,
        document_note=document_note,
        size=WindowSize(),
        rule_problem=rule_problem_for(source_lang, target_lang),
        revise=make_reviser(engine, system_prompt=retry_prompt, source_lang=source_lang, target_lang=target_lang)
        if retry_prompt
        else None,
        normalize=lambda text: str(fix_translation(text, target_lang)),
        api_scheduler=api_scheduler,
        should_stop=should_stop,
        concurrency=concurrency,
        reason_lang=reason_lang,
    )
    for source, change in result.adopted_by_source().items():
        translations[source] = change.translation
    adopted = len(result.adopted)
    if adopted:
        log("OK", f"全文审校完成：改了 {adopted} 处译文。")
    else:
        log("INFO", "全文审校完成：没有需要修改的译文。")
    if result.failed:
        log("WARN", f"全文审校：有 {result.failed} 段没有审校完成，保持原译文。")
    return result


def report(result: FullReviewResult | None, *, location: Callable[[str], str] = lambda _source: "") -> dict | None:
    """任务结果里的「审校改动」一节：每处改动的位置、原文、改前、改后、类型、理由，加上统计。
    没做审校返回 ``None``。"""
    if result is None:
        return None
    changes = [
        {
            "location": location(source),
            "source": source,
            "kind": change.kind,
            "reason": change.reason,
            "before": change.previous,
            "after": change.translation,
        }
        for source, change in result.adopted_by_source().items()
    ]
    summary = result.summary()
    return {
        "changes": changes,
        "windows": summary["windows"],
        "failed_windows": summary["failed"],
        "rejected": summary["rejected"],
        "skipped_reason": summary["skipped_reason"],
        "too_many_changes": result.too_many_changes,
    }
