"""每张图纸去重的走法里登记的规则（工作包 5.5，CAD）。

每个函数收一个 :class:`~core.translation_core.drawing_job.DrawingJob`。实现就是图纸执行器
（``core.cad_translation.CadTranslationPipeline``）上原来那几段，原样抽成方法（``tests/test_drawing_core_cad.py``）。
和另外三种走法同编号的工序是各自的写法（清单里的 ◐），拉齐会改译文，要单独开关、尺子量过（细则 10.6）。

几道和记忆库有关的（R5.11、R9.3、R9.1）在这张图纸没开记忆库会话时什么都不做，这个条件只有开工后才
知道，写在方法里，不写成登记表的条件。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from core.document_profile import is_context_sensitive
from core import typography_step
from core.aligned_quality_steps import residual_reason
from core.target_language_check import wrong_target_language
from core.key_info_check import REVIEW_PROBLEM as KEY_INFO_PROBLEM
from core.language_registry import get_target_lang_display
from core.key_info_check import find_key_info_issues, review_detail
from core.review_context import neighbour_contexts
from core.translation_core.amounts import amount_hint, amount_problem, amounts_in, without_amounts
from core.translation_core.drawing_job import DrawingJob
from core.translation_core.kept_units import unit_reported, with_unit_verdict
from core.translation_core.pair_check import PairCheckResult, check_pairs
from core.translation_core.qa_checks import QaIssue, check_text, qa_problem_summary
from core.translation_core.rules_memory import final_for_session
from core.translation_core.wording import REASON_NUMBER, REASON_RESIDUAL, REASON_WRONG_LANGUAGE

if TYPE_CHECKING:
    from core.translation_review import ReviewVerdict

#: 重译后仍不是目标语言的需复核那一类（``quality_review`` 的 kind）。
WRONG_LANGUAGE = "wrong_language"

# ── ① 每条单元：翻不翻 ──


def check_existing_translations(job: DrawingJob) -> None:
    """R1.16：双语图纸已有译文三层识别的第 2 层（开关 cad_layout_units）。

    规则层（``core.cad_layout_units.find_existing_translations``）拿不准的原文/候选译文对放在
    ``job.pair_checks``，这里批量问「统一与复核」模型（没配用文本翻译模型），结果写回
    ``job.pair_check_result``。没有要问的或没有能对话的模型时不发请求。
    """
    job.pair_check_result = None
    checks = job.pair_checks
    steps = job.shell.quality_steps
    if not checks or steps is None:
        return
    options = job.options
    judge = getattr(steps, "judge_translation_pairs", None)
    result: PairCheckResult | None
    if callable(judge):
        raw_result: Any = judge(
            checks,
            source_lang=options.source_lang,
            target_lang=options.target_lang,
            should_stop=job.shell.stop_requested,
        )
        result = raw_result
    else:
        cleaner_chat = getattr(steps, "cleaner_chat", None)
        if not callable(cleaner_chat):
            return
        chosen: Any = cleaner_chat(
            purpose="pair_check",
            fallback_log="统一与复核模型建不起来，改用文本翻译模型核对已有译文",
        )
        if chosen is None:
            return
        send, answered_by = chosen
        result = check_pairs(
            checks,
            send,
            source_lang=options.source_lang,
            target_lang=options.target_lang,
            should_stop=job.shell.stop_requested,
        )
        result.answered_by = answered_by
    job.pair_check_result = result
    if result is not None:
        job.shell._emit(
            "scan", 1, 1,
            f"拿不准的 {result.asked} 处已有译文请模型核对（{result.requests} 次请求）："
            f"{len(result.confirmed)} 处是译文、{len(result.rejected)} 处不是"
            + (f"，{result.failed_requests} 次没答上、按原判断办" if result.failed_requests else ""),
        )


# ── ③ 上下文 ──


def review_neighbours(job: DrawingJob) -> None:
    """R3.2：复查时带前后各 3 条文字（按图纸里文字实体的先后取）。

    取法和按文件走、Word 是同一份（``core.review_context``）；图纸不分块，整张图一块。
    """
    job.shell._review_contexts = neighbour_contexts(job.texts)


# ── ⑤ 收下模型译文 ──


def receive(job: DrawingJob) -> None:
    """R5.9：逐条收下，有乱码的不用，数字对不上的照写并标需复核；复查看过的只查硬伤。"""
    job.shell._drawing_receive(job)


def confirm_language(job: DrawingJob) -> None:
    """R5.6：拿不准语种的请模型翻并回报语种，回报的就是目标语言时保留原文、不标复核。"""
    job.shell._drawing_confirm_language(job)


# ── ⑥ 修复 ──


def repair_residuals(job: DrawingJob) -> None:
    """R6.2：译文里还夹着原文的，带着残留片段请模型补译。

    阶梯和按文件走是同一份（``aligned_quality_steps.repair_residuals``）。补译改好的直接更新译文，
    但只收这张图纸自己的数字检查也过得了的（图纸格式的规矩，``shell._check_translation``）。
    """
    shell = job.shell
    translations, found, source = job.translations, job.quality_review, job.source
    model_texts = job.model_texts
    if shell.quality_steps is None or not model_texts:
        return
    shell._check_stop()
    repaired = shell.quality_steps.repair_residuals(
        [(text, translations[text]) for text in model_texts],
        target_lang=job.options.target_lang,
        document_note=shell.document_profile,
        should_stop=shell.stop_requested,
        log=lambda level, message: shell._emit("translate", 1, 1, message, fraction=1.0, level=level),
        label=source.name,
    )
    for text, value in repaired.fixes.items():
        valid, _reason = shell._check_translation(text, value)
        if valid:
            translations[text] = value
        elif text not in repaired.remaining:
            found[text] = ("residual", f"{REASON_RESIDUAL}：补译后的译文没有通过图纸的数字检查")
    for text, spans in repaired.remaining.items():
        found[text] = ("residual", residual_reason(spans, REASON_RESIDUAL))
    for item in repaired.released:
        found.setdefault(item.source_text, ("residual", REASON_RESIDUAL))


def check_target_language(job: DrawingJob) -> None:
    """R6.10：译文明显不是目标语言的（中译法译成了英文），带着「必须译成目标语言」重译一次（开关
    cad_target_language_check）。重译的是目标语言就用新的；还不是就照旧写回、列需复核，不进记忆库。

    记忆库、术语表套用的也查：图 C 的图签译成英文的原因没查实，记忆库里存了英文译法是怀疑点之一。
    """
    shell = job.shell
    target = job.options.target_lang
    wrong = [
        text for text in job.texts
        if text in job.translations and text not in job.kept_texts
        and wrong_target_language(text, job.translations[text], target)
    ]
    if not wrong:
        return
    shell._check_stop()
    language = get_target_lang_display(target)
    shell._emit(
        "translate", 1, 1, f"{len(wrong)} 条译文不是{language}，带着「必须译成{language}」重译一次",
        fraction=1.0, level="WARN",
    )
    fixed = shell._drawing_retranslate(
        job, wrong,
        extra_context=(
            f"Translate into {language} ({target}) only. Earlier answers for these items came back in another "
            f"language; every translation must be written in {language}."
        ),
    )
    for text in wrong:
        value = fixed.get(text, "")
        if value and not wrong_target_language(text, value, target):
            job.translations[text] = value
            job.memory_hits.pop(text, None)
            job.glossary_hits.pop(text, None)
            if text in job.number_review:  # 新译文的数字已经核对过
                job.number_review.discard(text)
                job.quality_review.pop(text, None)
        else:
            job.quality_review[text] = (WRONG_LANGUAGE, REASON_WRONG_LANGUAGE)


def check_amounts(job: DrawingJob) -> None:
    """R6.14：带「万」「亿」的数请模型核对大小（``amounts``）。不对的带着正确数值重译一次、再核对一次，
    仍然不对才标需复核；没问成的照旧按图纸自己的数字检查。

    收下译文时因为数字标了需复核的（R5.9，「3.2 亿元 → 320 million」）也问：这几个数对、其余的数字也对，就取消那个标记。"""
    shell, translations = job.shell, job.translations
    make = getattr(shell.quality_steps, "amount_review", None)
    texts = [
        text for text in (*job.model_texts, *(text for text in job.texts if text in job.number_review))
        if text in translations and job.quality_review.get(text, ("number", ""))[0] == "number"
        and text not in job.review_accepted and amounts_in(text)
    ]
    if not texts or not callable(make):
        return
    shell._check_stop()
    options, strip = job.options, shell._strip_controls
    review: Any = make(
        source_lang=options.source_lang, target_lang=options.target_lang, should_stop=shell.stop_requested)
    if review is None:
        return

    def ask(values: dict[str, str]) -> dict[str, ReviewVerdict]:
        return review.check(
            (text, strip(text, replacement=" ").strip(), strip(value, replacement=" ").strip()) for text, value in values.items())

    verdicts = ask({text: translations[text] for text in texts})
    wrong = {text: verdict.objection for text, verdict in verdicts.items() if not verdict.equivalent}

    def settle(text: str) -> None:
        job.amounts_right.add(text)
        if text in job.number_review and shell._other_numbers_right(text, translations[text]):
            job.number_review.discard(text)
            job.quality_review.pop(text, None)
            job.model_texts.append(text)  # 和别的译文一样整理标点

    for text in verdicts:
        if text not in wrong:
            settle(text)
    if wrong:
        shell._check_stop()
        fixed = shell._drawing_retranslate(
            job, list(wrong), extra_context="\n".join(amount_hint(text, reason) for text, reason in wrong.items()),
            amounts_checked_later=True)
        again = ask(fixed) if fixed else {}
        for text, reason in wrong.items():
            verdict = again.get(text)
            if verdict is not None and verdict.equivalent:
                translations[text] = fixed[text]
                settle(text)
            else:
                job.quality_review[text] = ("number", f"{REASON_NUMBER}：{amount_problem(text, reason)}")
    shell._emit(
        "translate", 1, 1,
        f"{job.source.name}：「万」「亿」数值核对：{len(texts)} 处请模型核对（{review.requests} 次请求），"
        f"{len(wrong)} 处不对，其中 {sum(text in job.amounts_right for text in wrong)} 处已自动改正"
        + (f"；{len(texts) - len(verdicts)} 处没有得到答复，按原来的检查处理" if len(verdicts) < len(texts) else ""),
        fraction=1.0,
    )


def typography(job: DrawingJob) -> None:
    """Q7 排印规则：残留修复之后、关键信息核对之前，只动这次模型译的。

    规则和另外几种走法是同一份（``core.typography_step``）；图纸的 SHX 字体里常没有不换行空格，
    加进来的空格一律用普通空格。CAD 控制码先冻结再归一，防止法文分号/百分号空格破坏控制码。
    """
    translations = job.translations
    own = {text: translations[text] for text in job.model_texts if text in translations}
    apply_fn = getattr(job.shell, "_apply_typography", None)
    changed: list[str] = (
        list(apply_fn(own, job.options.target_lang))  # pyright: ignore[reportArgumentType]
        if callable(apply_fn)
        else typography_step.apply(own, job.options.target_lang, plain_spaces=True)
    )
    if changed:
        for text in changed:
            translations[text] = own[text]
        job.shell._emit(
            "translate", 1, 1, f"{job.source.name}：{typography_step.log_line(len(changed))}",
            fraction=1.0,
        )


# ── ⑤ 定稿后的检查 ──


def key_info(job: DrawingJob) -> None:
    """R5.12：证件号、日期、人名与原文对不上的标需复核。

    判断和另外几种走法是同一份（``key_info_check.find_key_info_issues``）。有记忆库会话时经会话核对，
    记忆库里设定过译法的人名以用户的写法为准（与 Excel、Word 相同）。核对前先剥离 CAD 控制码，
    防止 ``%%133``、``\\U+00B2``、``%<\\Ac...>%`` 里的数字或字母触发编号误报。
    """
    shell = job.shell
    if shell.trust_translations:
        return
    translations, found, options = job.translations, job.quality_review, job.options
    strip_fn = getattr(shell, "_strip_controls", None)
    raw_final = {text: translations[text] for text in job.checked_texts if text in translations and text not in found}
    buckets: list[tuple[dict[str, str], dict[str, list[str]]]] = []
    for text, value in raw_final.items():
        clean_src = str(strip_fn(text)) if callable(strip_fn) else text
        clean_tgt = str(strip_fn(value)) if callable(strip_fn) else value
        if not clean_src.strip() or not clean_tgt.strip():
            continue
        placed = False
        for mapping, origins in buckets:
            if clean_src not in mapping or mapping[clean_src] == clean_tgt:
                mapping[clean_src] = clean_tgt
                origins.setdefault(clean_src, []).append(text)
                placed = True
                break
        if not placed:
            buckets.append(({clean_src: clean_tgt}, {clean_src: [text]}))
    session = shell._term_session
    total_issues = 0
    for final, cleaned_to_originals in buckets:
        if session is not None:
            issues = session.check_key_info(final, source_lang=options.source_lang)
        else:
            issues = find_key_info_issues(final, source_lang=options.source_lang, target_lang=options.target_lang)
        for clean_src, items in issues.items():
            detail = f"{KEY_INFO_PROBLEM}：{review_detail(items)}"
            for original in cleaned_to_originals.get(clean_src, [clean_src]):
                if original not in found:
                    found[original] = ("key_info", detail)
                    total_issues += 1
    if session is None and total_issues:
        shell._emit(
            "translate", 1, 1,
            f"有 {total_issues} 处译文中的证件号、日期或人名与原文对不上，已在译文对照表中标记需复核",
            fraction=1.0, level="WARN",
        )


def terms_not_applied(job: DrawingJob) -> None:
    """R5.11：「始终采用」的词条重译后仍没采用：照常写进图纸、在对照表里标需复核。

    判断和另外几种走法是同一份（记忆库会话的 ``not_applied_texts`` / ``not_applied_detail``）。
    """
    session = job.shell._term_session
    if session is None:
        return
    for text in sorted(session.not_applied_texts()):
        detail = session.not_applied_detail(text)
        if text in job.translations:
            job.term_review[text] = detail
            continue
        for original in job.masked_to_originals.get(text, ()):
            if original in job.translations:
                job.term_review[original] = detail
    job.stats.term_not_applied = len(job.term_review)


# 排版开关和换行码之后可以另起编号。其余工程符号用非空白符占位，
# 避免把行首直径 %%c16）清成列表编号 16）。
_LIST_BOUNDARY = re.compile(r"%%[UuOoKk]|\\(?:[PLlOoKkNX]|[fFhHwWcCaAtTqQp][^;]*;)")


def deterministic_qa(job: DrawingJob) -> None:
    """R5.17：沿用图纸原有的数字判断，只补单位、括号和条款号，不重译。

    程序说丢了单位的先请模型看一眼（``kept_units``），单位还在的不标；没问成的照旧标。"""
    if job.shell.trust_translations:
        return
    strip = job.shell._strip_controls
    found: dict[str, tuple[str, str, list[QaIssue]]] = {}
    for text in job.checked_texts:
        if text in job.quality_review or text in job.review_drafts or text in job.invalid_reasons:
            continue
        value = job.translations.get(text)
        if not value:
            continue
        plain, written = strip(text, replacement=" "), strip(value, replacement=" ")
        issues = check_text(
            without_amounts(plain) if text in job.amounts_right else plain, written,
            bracket_count_mode=True,
            bracket_texts=(
                strip(_LIST_BOUNDARY.sub("\n", text), replacement="|"),
                strip(_LIST_BOUNDARY.sub("\n", value), replacement="|"),
            ),
        )
        if issues:
            found[text] = (plain.strip(), written.strip(), issues)
    doubtful = [(text, plain, written) for text, (plain, written, issues) in found.items() if unit_reported(issues)]
    make = getattr(getattr(job.shell, "quality_steps", None), "amount_review", None) if doubtful else None
    review: Any = make(
        source_lang=job.options.source_lang, target_lang=job.options.target_lang, should_stop=job.shell.stop_requested,
    ) if callable(make) else None
    verdicts: dict[str, ReviewVerdict] = review.for_units().check(doubtful) if review is not None else {}
    for text, (plain, _written, issues) in found.items():
        if left := with_unit_verdict(plain, issues, verdicts.get(text)):
            job.quality_review[text] = ("deterministic_qa", qa_problem_summary(left))


# ── ⑨ 进不进记忆库 ──


def close_memory(job: DrawingJob) -> None:
    """R9.3：收尾记忆库会话，模型新译的短词在「自动识别场景」下自动保存（R9.5）。

    交给会话的译文和按文件走的是同一个挑法（:func:`rules_memory.final_for_session`）；
    次数按图纸里每段文字（MTEXT 按格式分开的每一截）出现几次数。
    """
    shell = job.shell
    session = shell._term_session
    if session is None:
        return
    shell._term_stage = "translate"
    # 需复核的一律不学，和下面整句入库同一个口径。
    finals = {
        text: value for text, value in final_for_session(job).items()
        if text not in job.quality_review and text not in job.term_review
    }
    occurrences: dict[str, int] = {}
    for unit in job.candidates:
        for text in [run.text for run in unit.runs] if unit.runs else [unit.plain_text]:
            if isinstance(text, str):
                text = job.text_keys.get(text, text)
            occurrences[text] = occurrences.get(text, 0) + 1
    shell.term_memory.close(session, finals, counts=occurrences)


def store_sentences(job: DrawingJob) -> None:
    """R9.1：整句最终译文存进记忆库，下次翻同一张图直接复用。

    存法和按文件走是同一份（``aligned_quality_steps.store_final_sentences``，R9.2 入库口照样拦）。
    不存：复查后才采用的、写最后一版的、术语没照用的、有质量问题的、保留原文的、与原文相同的，
    以及「自动识别场景」下离开上下文会译错的短词（它们另存成带备注的词条）。
    """
    shell = job.shell
    session = shell._term_session
    if session is None or shell.quality_steps is None or shell.term_memory is None:
        return
    smart = bool(getattr(shell.term_memory, "smart_mode", False))
    kept = {
        text: value
        for text, value in final_for_session(job).items()
        if text not in job.term_review
        and text not in job.quality_review
        and text not in job.kept_texts
        and value
        and value.strip() != text.strip()
        and not (smart and is_context_sensitive(text))
    }
    if kept:
        shell.quality_steps.store_sentences(
            kept,
            pair_for_text=shell.term_memory.pair_for(session),
            target_lang=job.options.target_lang,
            log=shell._term_log,
        )
