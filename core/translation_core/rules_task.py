"""整个任务去重的走法里登记的规则（工作包 5.2，Excel）。

每个函数收一个 :class:`~core.translation_core.task_job.TaskJob`，读写它的字段。只要翻译单元的
几步写在这里；残留修复、标题归一、存记忆库、补标记这几步的实现暂时还在 Excel、Word
执行器里（``core/task_runner.py``、``core/word_task_runner.py`` 的 ``_ExcelCoreShell`` / ``_WordCoreShell``），
经 ``job.shell`` 调到，顺序由登记表定。代码结构审查（2026-12-04）之后一道一道搬进核心、和别的走法
合成一份：判断写在核心里只此一份，执行器只留「怎么写进需复核清单」这类格式自己的事。已搬：R5.12
关键信息核对（判断在 ``key_info_check.find_key_info_issues``）。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from config import (
    REVIEW_MARK_KEY_INFO,
    REVIEW_MARK_LANGUAGE_RETRIED,
    REVIEW_MARK_LANGUAGE_RETRIED_KEY_INFO,
    REVIEW_MARK_TERM_NOT_APPLIED,
)
from core.context_pack import with_context_note
from core.document_terms import make_term_picker
from core.key_info_check import KeyInfoIssue
from core.language_retry_guard import LanguageRetryGuard
from core.mixed_language import MIXED_MARK_UNRESOLVED, split_mixed_language_sources
from core.residual_pipeline import ResidualPassResult, ResidualUnitReport, run_residual_pass
from core.residual_repair import (
    DEFAULT_REPAIR_BREAKER_THRESHOLD,
    DEFAULT_REPAIR_MAX_UNITS,
    REPAIR_METHOD_LABELS,
    run_repair_ladder,
)
from core.target_language_check import (
    has_quantity,
    obvious_wrong_sentence,
    retry_target_language,
)
from core.translation_core.rules_qa import deterministic_qa_issues
from core.translation_core.task_job import TaskJob
from core.translation_core.wording import (
    PROBLEM_LANGUAGE_FAILED,
    PROBLEM_LANGUAGE_RETRIED,
    REASON_LANGUAGE_FAILED,
    REASON_LANGUAGE_RETRIED,
)
from core.unit_order import with_order_note
from core.user_rules.session import MAX_SCAN_CHARS, PROTECT_HINT, current as current_rules
from engines.base_engine import engine_supports_chat

# ── ① 去重后的原文：走不走专门通道 ─────────────────────────────────────────


def route_mixed(job: TaskJob) -> None:
    """R1.4：按原文先后排好，夹杂多种语言的分出来单独翻、不用记忆库（免得旧词条污染）。"""
    shell = job.shell
    job.ordered = job.unit_order.sort(job.texts) if job.unit_order is not None else list(job.texts)
    job.normal, job.mixed = split_mixed_language_sources(
        job.ordered,
        target_lang=shell.target_lang,
        source_lang=shell.source_lang,
    )
    if job.mixed:
        shell.log("INFO", f"有 {len(job.mixed)} 处内容夹杂多种语言，会单独翻译，不使用记忆库。")


# ── ③ 上下文 ─────────────────────────────────────────────────────────────


def context_learns_memory(job: TaskJob) -> None:
    """R3.5：前后文和表头里碰到记忆库已有的，附上它的既定译法（细则 6.2）。"""
    if job.context_pack is not None:
        job.context_pack.learn(job.hits)


# ── ④ 提示词 ─────────────────────────────────────────────────────────────


def order_note(job: TaskJob) -> None:
    """R4.9：按原文先后组批时，告诉模型批里的条目是连着的（2a）。"""
    if job.unit_order is not None:
        job.prompt = with_order_note(job.prompt)


def context_note(job: TaskJob) -> None:
    """R4.10：带前后文时，告诉模型前后文只供参考、不要翻（3a）。"""
    if job.context_pack is not None and job.context_pack.level > 0:
        job.prompt = with_context_note(job.prompt)


# ── ⑦ 翻译前看全文 ─────────────────────────────────────────────────────────


def document_terms(job: TaskJob) -> None:
    """R7.1：「自动识别场景」时，文中反复出现的词先请模型定统一译法，随批附上。

    免得同一个词在并发的各批里译成几种说法（core/document_terms.py）。中途停止时不再请求。
    """
    shell = job.shell
    if not (shell.smart_mode and job.misses) or shell.stop_event.is_set():
        return
    job.term_session.add_document_terms(
        job.misses,
        make_term_picker(shell.settings, shell.engine, target_lang=shell.target_lang),
        should_stop=shell.stop_event.is_set,
        on_request=lambda: shell.status("正在为反复出现的词确定统一译法…"),
    )


# ── ⑤ 收下模型译文 ─────────────────────────────────────────────────────────


def terms_not_applied(job: TaskJob) -> None:
    """R5.11：「始终采用」的词条重译后仍没采用的，标需复核（底色同「需复核」），不进记忆库。"""
    for text in job.term_session.not_applied_texts():
        job.shell.mark(text, REVIEW_MARK_TERM_NOT_APPLIED)
    job.term_session.log_not_applied()


def mark_echoes(job: TaskJob) -> None:
    """R5.8：定下来的译文和原文一样（不分大小写）的，标需复核。

    复查认可原样保留的（PVC、品牌名）、记忆库里就是这样的、上次已经定稿的不标。
    复查说要译、翻译模型仍原样还回的，照标。
    """
    runner = getattr(job.shell, "runner", None)
    settled = {*(getattr(runner, "_review_accepted_sources", None) or ()), *job.hits, *job.resumed} - (getattr(runner, "_unanswered", None) or set())
    for source, translation in job.translations.items():
        if source in settled:
            continue
        if str(source or "").strip().lower() == str(translation or "").strip().lower():
            job.shell.mark(source, MIXED_MARK_UNRESOLVED)


# ── ⑥ 修复、⑦ 全文级、⑤ 定稿后检查、⑨ 记忆库、② 补标记：实现还在执行器里 ──────────


@dataclass
class ResidualRepairOutcome:
    """R6.2 跑完的结果。改好的已经写回译文表；怎么写进需复核清单是格式的事（``shell.report_residuals``）。"""

    #: 残留体检（含 R6.1 确定性修复的序号惯例，存记忆库时还要用）。
    residual: ResidualPassResult
    #: 补译后仍带残留、要标需复核的。
    still_needs_review: list[ResidualUnitReport]
    #: 模型补译验收通过的原文，按通过的先后。
    accepted_sources: list[str] = field(default_factory=list)
    #: 补译通过的条数，按方法分。
    method_counts: dict[str, int] = field(default_factory=dict)
    #: 补译没通过的理由，跟着原文走（需复核清单里逐条写明为什么没修上）。
    reject_reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: 超出单次补译上限、这次没试的条数。
    over_cap_count: int = 0
    #: 连续失败熔断了。
    breaker_tripped: bool = False
    #: 停止时还有没轮到补译的（不是补译失败）。
    stopped_by_user: bool = False

    @property
    def repaired_total(self) -> int:
        return sum(self.method_counts.values())

    def method_desc(self) -> str:
        return "、".join(
            f"{REPAIR_METHOD_LABELS.get(method, method)} {count} 处" for method, count in sorted(self.method_counts.items())
        )


def run_residual_repair(
    translations: dict[str, str],
    *,
    target_lang: str,
    engine: Any,
    should_stop: Callable[[], bool],
    on_progress: Callable[[int, int], None],
    log: Callable[[str, str], None],
    allowed: bool = True,
    repair_concurrency: int = 1,
    document_note: str = "",
    api_scheduler: Any = None,
) -> ResidualRepairOutcome:
    """R6.2（含 R5.13 体检、R6.1 确定性修复）的整段流程，Excel 和 Word 只此一份。

    体检 → 序号这种能确定改的直接改 → 其余带着残留片段请模型补译（外科修补 → 带反馈重译，验收不过
    绝不覆盖原译文；上限、熔断、并发、进度护栏在 ``run_repair_ladder``）。``allowed`` 为假（Excel 这次
    碰上了额度用尽）时不补译。改好的直接写回 ``translations``。
    """
    residual_result = run_residual_pass(translations.items(), target_lang=target_lang)
    if residual_result.fixes:
        translations.update(residual_result.fixes)
        logger.info(f"残留序号确定性修复 {len(residual_result.fixes)} 条（序号惯例：{residual_result.convention}）")
        log("OK", f"已自动修正 {len(residual_result.fixes)} 处未翻译的编号。")
    outcome = ResidualRepairOutcome(residual_result, list(residual_result.needs_review))
    still_needs_review = outcome.still_needs_review
    if still_needs_review and engine_supports_chat(engine) and allowed:
        on_progress(0, min(len(still_needs_review), DEFAULT_REPAIR_MAX_UNITS))
        ladder = run_repair_ladder(
            still_needs_review,
            target_lang=target_lang,
            send=engine.chat,
            convention=residual_result.convention,
            document_note=document_note,
            max_units=DEFAULT_REPAIR_MAX_UNITS,
            breaker_threshold=DEFAULT_REPAIR_BREAKER_THRESHOLD,
            should_stop=should_stop,
            on_progress=on_progress,
            max_workers=repair_concurrency,
            api_scheduler=api_scheduler,
        )
        if ladder.over_cap_count:
            log(
                "WARN",
                f"遗留原文的译文有 {len(still_needs_review)} 条，超出单次自动补译上限（{DEFAULT_REPAIR_MAX_UNITS} 条），"
                f"超出的 {ladder.over_cap_count} 条本次未自动补译，已标为待复核。",
            )
        if ladder.breaker_tripped:
            log("WARN", f"自动补译连续 {DEFAULT_REPAIR_BREAKER_THRESHOLD} 次失败，已停止自动补译，剩下的已标为待复核。")
        translations.update(ladder.accepted)
        outcome.accepted_sources = list(ladder.accepted.keys())
        outcome.method_counts = ladder.method_counts
        outcome.reject_reasons = ladder.reject_reasons
        outcome.over_cap_count = ladder.over_cap_count
        outcome.breaker_tripped = ladder.breaker_tripped
        outcome.still_needs_review = list(ladder.remaining)
        # 停止导致的「没来得及修」和超限、熔断是不同的成因，可能同时出现。判据用阶梯逐条记的
        # stopped_count，不事后探停止标志：停止落在最后一条请求进行中时，事后探会把归因算反。
        outcome.stopped_by_user = ladder.stopped_count > 0
    if outcome.repaired_total:
        log("OK", f"已自动补译 {outcome.repaired_total} 处遗留的原文（{outcome.method_desc()}）")
    return outcome


def repair_residuals(job: TaskJob) -> None:
    """R6.2（含 R6.1）：残留体检，能确定改的直接改，其余带着残留片段请模型补译，补不上的标需复核。"""
    shell = job.shell

    def on_progress(done: int, total: int) -> None:
        # done 是已经修完（拿到回复）的条数；几条同时在修，按返回的算。
        shell.progress("repair", done, total)
        shell.status(f"正在补译遗留的原文（{done}/{total}）…")

    outcome = run_residual_repair(
        job.translations,
        target_lang=shell.target_lang,
        engine=shell.engine,
        should_stop=shell.stop_event.is_set,
        on_progress=on_progress,
        log=shell.log,
        allowed=not job.rate_limited,
        repair_concurrency=shell.repair_concurrency(),
        document_note=job.profile,
        api_scheduler=shell.scheduler,
    )
    shell.report_residuals(job, outcome)
    job.residual = outcome.residual


def full_review(job: TaskJob) -> None:
    """R7.7：全文审校（工作包 4）。按窗口通读成句的格子，只改窗口里看得出的问题；短标签不进窗口；
    改动过了把关才采用。已标需复核的、记忆库命中的不改。限流时不做。"""
    if not job.rate_limited:
        job.shell.full_review(job)


def heading_style(job: TaskJob) -> None:
    """R7.5：章节标题写法全篇按多数派归一。"""
    job.heading_majority = job.shell.heading_style(job)


def typography(job: TaskJob) -> None:
    """Q7：按目标语言把标点和空格归一；记忆库命中的不碰，段内格式版本跟着改。"""
    job.shell.typography(job)


_INLINE_MARK = re.compile(r"⟦|<\s*/?\s*[gx]\s*\d+\s*/?\s*>", re.I)


def _retry_sentence(job: TaskJob, source: str, guard: LanguageRetryGuard) -> str | None:
    shell = job.shell
    target = shell.target_lang
    rules = current_rules()
    if rules and (len(source) > MAX_SCAN_CHARS or rules.keeps_source(source)):
        return None
    index = job.term_session.index
    hits = index.scan(source, include_scene=False) if index is not None else []

    def translate(text: str, hint: str) -> str | None:
        # 不重走批量术语重试。提示中也可能有保护片段（文档说明、术语、用户要求）。
        masked, fragments = rules.mask(text) if rules else (text, [])
        lines = [job.prompt, *(f"{hit.source} = {hit.expected}" for hit in hits)]
        if rules:
            lines.extend(rules.requirements_for([text]))
            if fragments:
                lines.append(PROTECT_HINT)
        prompt = "\n".join([*lines, hint])
        if rules:
            if len(prompt) > MAX_SCAN_CHARS:
                return None
            for fragment in rules.protected_fragments(prompt):
                prompt = prompt.replace(fragment, "…")
            if any(part in masked or part in prompt for part in rules.protected_fragments(text)):
                return None

        def request() -> str | None:
            job.api_call_count += 1
            result = shell.engine.translate_batch([masked], target, prompt, source_lang=shell.source_lang)
            return (result or {}).get(masked)

        value = guard.run(request)
        if not isinstance(value, str):
            return None
        return rules.unmask(value, fragments) if rules else value

    def validate(value: str) -> bool:
        if _INLINE_MARK.search(value):
            return False
        # 按定稿核对实际会看到的原文和译文再验一次，避免触发另一轮未遮盖的数字修复。
        if deterministic_qa_issues(source, value, target_lang=target, source_lang=shell.source_lang):
            return False
        if rules and (rules.verify_protected({source: value}) or rules.check(source, value)):
            return False
        return all(hit.applied(value, target) is True for hit in hits)

    return retry_target_language(
        source, target, translate=translate, validate=validate,
        protected=rules.protected_fragments(source) if rules else (),
    )


def _reviewed_sources(job: TaskJob) -> set[str]:
    reviewed = set(job.shell.kept_out_of_memory())
    runner = getattr(job.shell, "runner", None)
    reviewed.update(getattr(runner, "_review_accepted_sources", ()) or ())
    reviewed.update(getattr(runner, "_review_draft_sources", ()) or ())
    return reviewed


_NAME_CONNECTORS = frozenset(
    {"of", "the", "and", "for", "a", "an", "in", "on", "at", "by"}
)
_NAME_VERBS = frozenset(
    {
        "is",
        "are",
        "was",
        "were",
        "be",
        "close",
        "open",
        "keep",
        "hold",
        "stop",
        "turn",
        "use",
        "must",
        "should",
        "shall",
        "submit",
        "provide",
        "install",
        "check",
        "ensure",
        "maintain",
    }
)


def _office_wrong_sentence(source: str, translation: str, target_lang: str) -> bool:
    if not obvious_wrong_sentence(source, translation, target_lang):
        return False
    cjk_source = len(re.findall(r"[\u3400-\u9fff]", source))
    words = [word.strip(".,!?;:()[]{}'’\"") for word in translation.split()]
    words = [word for word in words if word.isalpha()]
    content = [word for word in words if word.casefold() not in _NAME_CONNECTORS]
    lowercase_name_shape = (
        0 < cjk_source <= 6
        and len(content) <= 3
        and not any(word.casefold() in _NAME_VERBS for word in words)
    )
    return not lowercase_name_shape


def retry_wrong_language(job: TaskJob) -> None:
    """R6.12：全文改写结束后只查本次普通模型回答，段内格式和已有复核结论不动。"""
    shell = job.shell
    runner = getattr(shell, "runner", None)
    skip = _reviewed_sources(job)
    skip.update(getattr(runner, "_marked_sources", ()))
    skip.update(getattr(shell, "already_target_sources", ()))
    skip.update(getattr(shell, "identity_fallback_sources", ()))
    skip.update(job.term_session.not_applied_texts())
    skip.update(job.term_session.key_info_review)
    retried: list[str] = []
    failed: list[str] = []
    guard = LanguageRetryGuard(
        should_stop=shell.stop_event.is_set, scheduler=getattr(shell, "scheduler", None), log=shell.log,
    )
    for source in job.misses:
        if source not in job.api_translations or source in job.hits or source in job.resumed:
            continue
        value = job.translations.get(source)
        if not value or source in skip or source in job.marks or _INLINE_MARK.search(source) or _INLINE_MARK.search(value):
            continue
        if re.fullmatch(r"[a-zA-Z0-9_.:/@\-]+", source.strip()):
            continue
        if not _office_wrong_sentence(source, value, shell.target_lang):
            continue
        # 带数字的句子不重译，直接留给人工复核（理由见 has_quantity）。
        blocked = has_quantity(source, value) or job.rate_limited or not guard.open
        fixed = None if blocked else _retry_sentence(job, source, guard)
        if fixed:
            job.translations[source] = fixed
            retried.append(source)
        else:
            failed.append(source)
    # 重译成功的先拦下复用，等 R5.12 核对完再写进清单：同一句还有编号、日期对不上的，两条原因写在一起。
    job.language_retried.update(retried)
    job.term_session.key_info_review.update({source: _language_issue(REASON_LANGUAGE_RETRIED) for source in retried})
    _flag_language(job, failed, PROBLEM_LANGUAGE_FAILED, REASON_LANGUAGE_FAILED)


def _language_issue(reason: str) -> list[KeyInfoIssue]:
    return [KeyInfoIssue("wrong_language", reason)]


def _flag_language(job: TaskJob, sources: list[str], problem: str, reason: str) -> None:
    """标需复核，并拦下整句、场景短词和续译定稿。沿用格子汇总和逐段定位，替换默认的证件号提示。"""
    if not sources:
        return
    found = {source: _language_issue(reason) for source in sources}
    job.term_session.key_info_review.update(found)
    start = len(job.issues)
    job.shell.record_key_info(job, found)
    for issue in job.issues[start:]:
        if "problem" in issue:
            issue["problem"] = problem
        if "message" in issue:
            subject = "" if reason.startswith("译文") else "译文"
            issue["message"] = f"{len(found)} 条{subject}{reason}，请对照原文核对。"


def key_info(job: TaskJob) -> None:
    """R5.12：放在所有改写之后、存记忆库之前；先执行统一确定性 QA 自愈，再核对证件号/日期/人名。

    判断只有一份（``key_info_check.find_key_info_issues``，经记忆库会话带上设定过译法的人名）；
    怎么写进需复核清单是格式的事（Excel 按格汇总成一行，Word 逐个位置列出）。
    """
    deterministic_qa(job)
    found = job.term_session.check_key_info(job.translations, source_lang=job.shell.source_lang)
    both = {source: _language_issue(REASON_LANGUAGE_RETRIED) + found.pop(source)
            for source in list(found) if source in job.language_retried}
    if found:
        job.shell.record_key_info(job, found)
    if both:
        job.term_session.key_info_review.update(both)
        start = len(job.issues)
        job.shell.record_key_info(job, both)
        for issue in job.issues[start:]:
            if "problem" in issue:
                issue["problem"] = f"{PROBLEM_LANGUAGE_RETRIED}；{issue['problem']}"
        _retype_marks(job, both, start, REVIEW_MARK_LANGUAGE_RETRIED_KEY_INFO)
    retried = [source for source in job.misses if source in job.language_retried and source not in both]
    start = len(job.issues)
    _flag_language(job, retried, PROBLEM_LANGUAGE_RETRIED, REASON_LANGUAGE_RETRIED)
    _retype_marks(job, retried, start, REVIEW_MARK_LANGUAGE_RETRIED)


def _retype_marks(job: TaskJob, sources: Iterable[str], start: int, mark: str) -> None:
    """Excel 的格子按标记类型显示原因，不能只写「关键信息需核对」。Word 用的是另一种标记，不受影响。"""
    for source in sources:
        key = source.strip()
        if job.marks.get(key) == REVIEW_MARK_KEY_INFO:
            job.marks[key] = mark
    for issue in job.issues[start:]:
        if issue.get("type") == REVIEW_MARK_KEY_INFO:
            issue["type"] = mark


def deterministic_qa(job: TaskJob) -> None:
    """R5.17：统一确定性 QA（数字与小数点守恒、物理单位禁换算、成对括号、条款序号）与最后一轮换强模型自愈。"""
    from core.strong_retry import strong_retry_for
    from core.translation_core.rules_qa import self_heal_deterministic_qa

    shell = job.shell
    if job.rate_limited:
        max_attempts = 0
    else:
        max_attempts = 2
    already_reviewed = _reviewed_sources(job)
    pairs = {
        text: value
        for text, value in job.translations.items()
        if text not in job.hits
        and text not in job.marks
        and text not in already_reviewed
        and isinstance(value, str)
        and value
    }
    if not pairs:
        return
    strong = strong_retry_for(getattr(shell, "settings", None), log=shell.log)
    make_review: Callable[..., Any] | None = getattr(shell, "amount_review", None)
    outcome = self_heal_deterministic_qa(
        pairs,
        target_lang=shell.target_lang,
        source_lang=shell.source_lang,
        engine=getattr(shell, "engine", None),
        strong_retry=strong,
        system_prompt=job.prompt,
        should_stop=shell.stop_event.is_set,
        log=shell.log,
        max_attempts=max_attempts,
        review_amounts=make_review() if callable(make_review) and not job.rate_limited else None,
    )
    if outcome.fixed:
        job.translations.update(outcome.fixed)
    if outcome.flagged_issues:
        converted = {
            source: [KeyInfoIssue(issue.code, issue.message) for issue in issues]
            for source, issues in outcome.flagged_issues.items()
        }
        # 和需复核标记一起记进会话：整句记忆库、场景短词都靠它拦下。
        job.term_session.key_info_review.update(converted)
        job.shell.record_key_info(job, converted)


def store_sentences(job: TaskJob) -> None:
    """R9.1：存「文件最终译文」。停止信号不拦：译文已经付费拿到，带残留的由入库口拦下（R9.2）。"""
    job.shell.store_sentences(job)


def short_words(job: TaskJob) -> None:
    """R9.5：「自动识别场景」下短词在本文档场景里的译法，存成带备注的新词条。

    Excel、Word 同一份：已标需复核的（``marks``，含仍有残留的）、复查后才采用的、写最后一版的不交；语言对怎么定、一段文字在文件里出现几次
    （Excel 数格子，Word 数段落位置）是格式的事。
    """
    shell = job.shell
    skip = _reviewed_sources(job) | set(job.marks)
    job.term_session.auto_save_short_words(
        shell.engine,
        {text: job.translations.get(text, "") for text in job.misses if text not in skip},
        pair_for_text=shell.term_pair_for_text,
        counts=shell.occurrence_counts(job),
        engine_name=shell.engine.engine_name,
    )


def place_marks(job: TaskJob) -> None:
    """R2.2：限流时不再为补标记发请求，这些格的译文写成一个片段，原文格式照样保留。"""
    if not job.rate_limited:
        job.shell.place_marks(job)


# ── Word 先有的几步（工作包 5.3）：实现还在 Word 执行器里，经 ``job.shell`` 调到 ──────────


def unify_short_terms(job: TaskJob) -> None:
    """R7.2：同一句短文字（标题、表头）在别的段落里译法不一的，按同一译法重译那几段。"""
    job.shell.unify_short_terms(job)


def review_title_terms(job: TaskJob) -> None:
    """R7.3：标题、页眉页脚里含同一个词的几句，请模型复查译法是否一致；改动过了把关才采用。"""
    job.shell.review_title_terms(job)


def unify_page_numbers(job: TaskJob) -> None:
    """R7.4：页眉页脚里只差页码的几行（各页页码），按第一页的写法统一，不调模型。"""
    job.shell.unify_page_numbers(job)


def realign_cell_lines(job: TaskJob) -> None:
    """R6.8：仅译文时表格一格的译文行数和原文段数对不上，写回只能保留原文、追加译文（成了双语）。
    写回前先单独重译、要求逐行对应；仍对不上的请模型复查意思，一致的整格写译文。"""
    job.shell.realign_cell_lines(job)
