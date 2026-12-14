"""每张图纸去重的走法里登记的规则（工作包 5.5，CAD）。

每个函数收一个 :class:`~core.translation_core.drawing_job.DrawingJob`。实现就是图纸执行器
（``core.cad_translation.CadTranslationPipeline``）上原来那几段，原样抽成方法（``tests/test_drawing_core_cad.py``）。
和另外三种走法同编号的工序是各自的写法（清单里的 ◐），拉齐会改译文，要单独开关、尺子量过（细则 10.6）。

几道和记忆库有关的（R5.11、R9.3、R9.1）在这张图纸没开记忆库会话时什么都不做，这个条件只有开工后才
知道，写在方法里，不写成登记表的条件。
"""

from __future__ import annotations

from core.document_profile import is_context_sensitive
from core import typography_step
from core.aligned_quality_steps import residual_reason
from core.fit_shorten import ShortenItem
from core.internal_switches import (
    ALIGN_CAD_KEY_INFO,
    ALIGN_RESIDUAL_REPAIR,
    ALIGN_STORE_SENTENCES,
    CAD_SHORTEN_TO_FIT,
    is_enabled,
)
from core.target_language_check import wrong_target_language
from core.key_info_check import REVIEW_PROBLEM as KEY_INFO_PROBLEM
from core.language_registry import get_target_lang_display
from core.key_info_check import find_key_info_issues, review_detail
from core.review_context import neighbour_contexts
from core.translation_core.drawing_job import DrawingJob
from core.translation_core.rules_memory import final_for_session
from core.translation_core.wording import REASON_RESIDUAL, REASON_SHORTENED, REASON_WRONG_LANGUAGE

#: 重译后仍不是目标语言的需复核那一类（``quality_review`` 的 kind）。
WRONG_LANGUAGE = "wrong_language"
#: 改短的需复核那一类（``quality_review`` 的 kind）。
SHORTENED = "shortened"
# 只给这么短的标签改短：长句改短会丢意思，交给排版缩、放不下进报告。
_SHORT_LABEL_CHARS = 30
# 上限比当前译文短这么多以上（要砍掉六成五以上）就不问了：靠缩写也放不下，问了只会丢意思。
_MIN_KEEP = 0.35

# ── ③ 上下文 ──


def review_neighbours(job: DrawingJob) -> None:
    """R3.2：复查时带前后各 3 条文字（按图纸里文字实体的先后取）。

    取法和按文件走、Word 是同一份（``core.review_context``）；图纸不分块，整张图一块。
    """
    job.shell._review_contexts = neighbour_contexts(job.texts)


# ── ⑤ 收下模型译文 ──


def receive(job: DrawingJob) -> None:
    """R5.9：逐条收下，数字对不上、有乱码的不用；复查看过的只查硬伤。"""
    job.shell._drawing_receive(job)


def confirm_language(job: DrawingJob) -> None:
    """R5.6：拿不准语种的请模型翻并回报语种，回报的就是目标语言时保留原文、不标复核。"""
    job.shell._drawing_confirm_language(job)


# ── ⑥ 修复 ──


def repair_residuals(job: DrawingJob) -> None:
    """R6.2：译文里还夹着原文的，带着残留片段请模型补译（内部开关 align_residual_repair）。

    阶梯和按文件走是同一份（``aligned_quality_steps.repair_residuals``）。补译改好的直接更新译文，
    但只收这张图纸自己的数字检查也过得了的（图纸格式的规矩，``shell._check_translation``）。
    """
    shell = job.shell
    translations, found, source = job.translations, job.quality_review, job.source
    model_texts = job.model_texts
    if shell.quality_steps is None or not model_texts or not is_enabled(ALIGN_RESIDUAL_REPAIR):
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

    记忆库、术语表套用的也查：4# 给排水图签译成英文的原因没查实，记忆库里存了英文译法是怀疑点之一。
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
        else:
            job.quality_review[text] = (WRONG_LANGUAGE, REASON_WRONG_LANGUAGE)


def shorten_to_fit(job: DrawingJob) -> None:
    """R6.9：放不下的短标签请模型按字数改短（内部开关 cad_shorten_to_fit，只在仅译文时）。

    格式按原图给出每段文字能用多宽（``shell._drawing_fit_needs``）。这次模型译的短标签里，要缩到默认比例
    以下才放得下的，把可用宽度折成最多几个字符，带原文、当前译文、上限请模型改短一次（``core.fit_shorten``）。
    改短的版本过了图纸的数字检查、关键信息核对、确实更放得下才采用，列需复核写明原译文；不进记忆库。
    """
    shell = job.shell
    steps = shell.quality_steps
    if steps is None or not job.model_texts or not is_enabled(CAD_SHORTEN_TO_FIT):
        return
    if not callable(getattr(steps, "shorten_to_fit", None)):
        return
    default_scale, needs = shell._drawing_fit_needs(job)
    if not needs:
        return
    translations, found = job.translations, job.quality_review
    strip_fn = getattr(shell, "_strip_controls", None)
    items: list[ShortenItem] = []
    for text in job.model_texts:
        fit = needs.get(text)
        value = translations.get(text, "")
        if fit is None or not value or text in found or len(text) > _SHORT_LABEL_CHARS or "\n" in value:
            continue
        # 带 CAD 控制码（%%c、\U+…）的不交模型改：控制码数不清字符，也容易被改坏。
        if callable(strip_fn) and (strip_fn(text) != text or strip_fn(value) != value):
            continue
        ratio = fit(value)
        if ratio >= default_scale - 1e-9:
            continue
        max_chars = int(len(value) * ratio / default_scale)
        if max_chars < 3 or max_chars < _MIN_KEEP * len(value):
            continue
        items.append(ShortenItem(text, value, max_chars))
    if not items:
        return
    shell._check_stop()
    log = lambda level, message: shell._emit("translate", 1, 1, message, fraction=1.0, level=level)  # noqa: E731
    log("INFO", f"{len(items)} 处短标签译文太长、要缩得很小才放得下，正在请模型按字数改短")
    shortened = steps.shorten_to_fit(
        items, target_lang=job.options.target_lang, document_note=shell.document_profile,
        should_stop=shell.stop_requested,
    )
    taken = 0
    for item in items:
        value = shortened.get(item.source)
        if value is None:
            continue
        valid, _reason = shell._check_translation(item.source, value)
        if not valid:
            continue
        if find_key_info_issues({item.source: value}, source_lang=job.options.source_lang,
                                target_lang=job.options.target_lang):
            continue
        fit = needs[item.source]
        if fit(value) <= fit(item.current):
            continue
        translations[item.source] = value
        found[item.source] = (SHORTENED, f"{REASON_SHORTENED}：原译文「{item.current}」")
        taken += 1
    if taken:
        log("OK", f"已把 {taken} 处短标签的译文改短，报告里标了「{REASON_SHORTENED}」，请核对")


def typography(job: DrawingJob) -> None:
    """Q7 排印规则（内部开关 typography_rules）：残留修复之后、关键信息核对之前，只动这次模型译的。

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
    """R5.12：证件号、日期、人名与原文对不上的标需复核（内部开关 align_cad_key_info）。

    判断和另外几种走法是同一份（``key_info_check.find_key_info_issues``）。有记忆库会话时经会话核对，
    记忆库里设定过译法的人名以用户的写法为准（与 Excel、Word 相同）。核对前先剥离 CAD 控制码，
    防止 ``%%133``、``\\U+00B2``、``%<\\Ac...>%`` 里的数字或字母触发编号误报。
    """
    shell = job.shell
    if not is_enabled(ALIGN_CAD_KEY_INFO) or shell.trust_translations:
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
    # 为放下而改短的（R6.9）只在这张图的这个位置用，不当以后复用的译法。
    finals = {
        text: value for text, value in final_for_session(job).items()
        if job.quality_review.get(text, ("", ""))[0] != SHORTENED
    }
    occurrences: dict[str, int] = {}
    for unit in job.candidates:
        for text in [run.text for run in unit.runs] if unit.runs else [unit.plain_text]:
            if isinstance(text, str):
                text = job.text_keys.get(text, text)
            occurrences[text] = occurrences.get(text, 0) + 1
    shell.term_memory.close(session, finals, counts=occurrences)


def store_sentences(job: DrawingJob) -> None:
    """R9.1：整句最终译文存进记忆库（内部开关 align_store_sentences），下次翻同一张图直接复用。

    存法和按文件走是同一份（``aligned_quality_steps.store_final_sentences``，R9.2 入库口照样拦）。
    不存：复查后才采用的、写最后一版的、术语没照用的、有质量问题的、保留原文的、与原文相同的，
    以及「自动识别场景」下离开上下文会译错的短词（它们另存成带备注的词条）。
    """
    shell = job.shell
    session = shell._term_session
    if session is None or shell.quality_steps is None or shell.term_memory is None:
        return
    if not is_enabled(ALIGN_STORE_SENTENCES):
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
