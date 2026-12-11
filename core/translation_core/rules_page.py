"""每页去重的走法里登记的规则（工作包 5.4，PDF 原位替换）。

每个函数收一个 :class:`~core.translation_core.page_job.PageJob`，读写它的字段和这一页的行。实现原样
从 ``core/pdf_vector/classify.py`` 的 ``classify_and_translate`` 里搬出来，顺序和旧流程一字不差
（``tests/test_page_core_pdf.py``）。和按文件走、整个任务去重那两份同编号的工序是各自的写法（清单里的
◐），拉齐会改译文，要单独开关、尺子量过（细则 10.6）。

页面那边的模块（OCR、字形、几何）很重，这里用到时才导入：登记表在应用启动时就会读。
"""

from __future__ import annotations

import re

from core.translation_core.page_job import PageJob

# ── ④ 附加要求 ────────────────────────────────────────────────────────────


def literal_rules(job: PageJob) -> None:
    """P4.1：字面值（人名地名、示例数据、日期、代码）不许改，和段落重排是同一条规矩。"""
    from core.babeldoc_component import LITERAL_RULES

    job.prompt = job.prompt + LITERAL_RULES


# ── ③ 上下文 ─────────────────────────────────────────────────────────────


def neighbours(job: PageJob) -> None:
    """P3.1：短文字附上它在页面上和相邻文字连起来的样子，只供理解（「Xtra」不再被译成「额外」）。"""
    from core.pdf_vector.neighbours import neighbour_block
    from core.prompt_cache import append_context_block

    block = neighbour_block(job.rows, job.to_model)
    if block:
        job.prompt = append_context_block(job.prompt, block)


# ── ⑤ 收下模型译文 ─────────────────────────────────────────────────────────


def receive(job: PageJob) -> None:
    """R5.8：逐行收下。没拿到译文的、复查没确认的列复核；模型原样还回（或括号里注原文）的保留原文；
    复查后采用的、写最后一版的写回；译文里还夹着原文的列复核；其余先写回，交给后面的核对。"""
    from core.pdf_vector.classify import translation_problem
    from core.pdf_vector.common import clean_text, norm_text

    res, target_lang = job.res, job.target_lang
    for r in job.to_model:
        # 比对、检查用规整过的（全角半角归一）；写到页上的是模型给的原样（中文标点保持全角）
        dst = norm_text(res.get(r["model_input"]) or "")
        written = clean_text(res.get(r["model_input"]) or "") or dst
        r["model_output"] = dst or None
        problem = translation_problem(r["model_input"], dst, target_lang) if dst else ""
        if not dst and r["model_input"] in job.review_rejected:
            r.update(decision="review", decision_reason="check_failed",
                     review_note=job.review_rejected[r["model_input"]])
        elif not dst:
            r.update(decision="review", decision_reason="model_missing")
        elif problem == "retained_by_model":
            r.update(decision="keep_source", decision_reason="retained_by_model", translation_source="retained_by_model")
        elif r["model_input"] in job.review_drafts:
            # 写回最后一版译文，列给用户复核（带复查意见和修改建议）；不存进记忆库
            r.update(translation=written, translation_source="model", decision="write",
                     decision_reason="model_review_draft", review_note=job.review_drafts[r["model_input"]])
        elif r["model_input"] in job.review_accepted:
            # 写回，不列复核；报告里记一行。这次可以用，但不存进记忆库。
            r.update(translation=written, translation_source="model", decision="write",
                     decision_reason="model_review_accepted", review_note=job.review_accepted[r["model_input"]])
        elif problem:
            r.update(decision="review", decision_reason=problem)
        else:
            if r["model_input"] in job.from_memory:
                r.update(translation=written, translation_source="memory", decision="write", decision_reason="memory")
            elif r["model_input"] in job.from_resume:
                r.update(translation=written, translation_source="resume", decision="write", decision_reason="resume")
            else:
                r.update(translation=written, translation_source="model", decision="write", decision_reason="model_translation")


#: 收下时「先写回」的行：复查过的（采用、最后一版）不再拿规则否决。
_PLAIN_WRITE = ("memory", "model_translation")


def numbers_and_operators(job: PageJob) -> None:
    """R5.9：原文里的数字、比较符号（< > ≤ ≥ = ±）在译文里对不上：保留原文、列复核。

    核对用规整过的译文，在排印归一之前（归一不动数字）。"""
    from core.pdf_vector.common import numbers

    for r in job.to_model:
        if r["decision"] != "write" or r["decision_reason"] not in _PLAIN_WRITE:
            continue
        dst = r["model_output"]
        if any(n not in numbers(dst, dates=True) for n in numbers(r["source_text"], dates=True)):
            reason = "numeric_mismatch"
        elif sorted(re.findall(r"[<>≤≥=±]", r["source_text"])) != sorted(re.findall(r"[<>≤≥=±]", dst)):
            reason = "operator_mismatch"
        else:
            continue
        r.update(translation=r["source_text"], translation_source="none", decision="review", decision_reason=reason)
    deterministic_qa(job)


def deterministic_qa(job: PageJob) -> None:
    """R5.17：页面流统一确定性 QA（小数点、物理单位禁换算、成对括号、条款号）与自愈，仍不过标需复核。"""
    from core.pdf_vector.common import clean_text, norm_text
    from core.translation_core.rules_qa import self_heal_deterministic_qa

    pairs: dict[str, str] = {}
    for row in job.to_model:
        if row.get("decision") == "write" and row.get("decision_reason") == "model_translation":
            src = str(row.get("model_input") or "")
            dst = str(row.get("translation") or "")
            if src and dst:
                pairs.setdefault(src, dst)
    if not pairs:
        return
    outcome = self_heal_deterministic_qa(
        pairs,
        target_lang=job.target_lang,
        source_lang=job.source_lang,
        translate_fn=job.translate,
        strong_retry=job.strong_retry,
        system_prompt=job.prompt,
        log=job.log,
    )
    if not outcome.fixed and not outcome.flagged:
        return
    for row in job.to_model:
        if row.get("decision") != "write" or row.get("decision_reason") != "model_translation":
            continue
        key = str(row.get("model_input") or "")
        if key in outcome.fixed:
            repaired = clean_text(outcome.fixed[key]) or norm_text(outcome.fixed[key])
            row["translation"] = repaired
            row["model_output"] = norm_text(repaired)
        elif key in outcome.flagged:
            row.update(
                translation=row["source_text"],
                translation_source="none",
                decision="review",
                decision_reason="qa_mismatch",
                review_note=outcome.flagged[key],
            )


def terms_not_applied(job: PageJob) -> None:
    """R5.11：「始终采用」的词条重译后仍没采用：照样写回（和 Excel / Word 一样），列复核。"""
    session = job.session
    if session is None:
        return
    not_applied = session.not_applied_texts()
    for r in job.to_model:
        if r["decision"] == "write" and r["decision_reason"] in _PLAIN_WRITE and r["model_input"] in not_applied:
            r["term_review"] = session.not_applied_detail(r["model_input"])


# ── ⑥ 修复 ───────────────────────────────────────────────────────────────


def typography(job: PageJob) -> None:
    """Q7：写回前按目标语言把标点和空格归一，只动这次模型译的（记忆库、词表里拿来的不碰）。"""
    from core import typography_step

    for r in job.to_model:
        if r["decision"] == "write" and r["translation_source"] == "model":
            r["translation"] = typography_step.normalize_one(
                r["translation"], job.target_lang, source_text=r["model_input"])


# ── ⑨ 进不进记忆库 ─────────────────────────────────────────────────────────


def short_words(job: PageJob) -> None:
    """R9.5：这一页学到的短词存进记忆库。只收 PDF 文字层读出来的（OCR 认错的字不能变成词条），
    复查后采用、写最后一版的不当标准译法（R9.3）。"""
    from core.pdf_vector.classify import _reason

    session = job.session
    if session is None:
        return
    learned = {r["model_input"]: r["translation"] for r in job.to_model
               if r["decision"] == "write" and r["translation_source"] == "model" and r.get("origin") != "ocr"
               and r["decision_reason"] not in {"model_review_accepted", "model_review_draft"}}
    counts: dict[str, int] = {}
    for r in job.to_model:
        counts[r["model_input"]] = counts.get(r["model_input"], 0) + 1
    try:
        job.memory.close(session, learned, counts=counts)
    except Exception as exc:  # noqa: BLE001
        job.errors.append(_reason(exc))
