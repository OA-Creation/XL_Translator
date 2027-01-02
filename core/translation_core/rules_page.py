"""每页去重的走法里登记的规则（工作包 5.4，PDF 原位替换）。

每个函数收一个 :class:`~core.translation_core.page_job.PageJob`，读写它的字段和这一页的行。实现原样
从 ``core/pdf_vector/classify.py`` 的 ``classify_and_translate`` 里搬出来，顺序和旧流程一字不差
（``tests/test_page_core_pdf.py``）。和按文件走、整个任务去重那两份同编号的工序是各自的写法（清单里的
◐），拉齐会改译文，要单独开关、尺子量过（细则 10.6）。

这一页格式专属的判断（文字规整、数字、译文算不算原样退回、相邻文字、失败提示）从 ``job.fmt`` 拿，不 import 格式模块。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from core.key_info_check import FixedNameIndex, find_key_info_issues, review_detail
from core.internal_switches import is_enabled, PAGE_REVIEW_CONTEXT
from core.language_retry_guard import LanguageRetryGuard, RetryBudget
from core.literal_rules import LITERAL_RULES
from core.residual_classifier import NUMBER_TOKEN_PATTERN
from core.target_language_check import has_quantity, obvious_wrong_sentence, retry_target_language
from core.translation_core.page_job import PageJob, single_attempt, trusted_native
from core.translation_core.page_send import takes_source_lang
from core.translation_core.qa_checks import check_text
from core.translation_core.rules_qa import deterministic_qa_issues
from core.translation_core.wording import PROBLEM_LANGUAGE_RETRIED, PROTECT_HINT as LITERAL_HINT
from core.translation_core.wording import REASON_LANGUAGE_FAILED, REASON_LANGUAGE_RETRIED
from core.user_rules.session import MAX_SCAN_CHARS, PROTECT_HINT, current as current_rules

# ── ④ 附加要求 ────────────────────────────────────────────────────────────


def literal_rules(job: PageJob) -> None:
    """P4.1：字面值（人名地名、示例数据、日期、代码）不许改，和段落重排是同一条规矩。"""
    job.prompt = job.prompt + LITERAL_RULES


# ── ③ 上下文 ─────────────────────────────────────────────────────────────


def neighbours(job: PageJob) -> None:
    """P3.1：短文字附上它在页面上和相邻文字连起来的样子，只供理解（「Xtra」不再被译成「额外」）。"""
    from core.prompt_cache import append_context_block

    block = job.fmt.neighbour_block(job.rows, job.to_model)
    if block:
        job.prompt = append_context_block(job.prompt, block)


class _SingleRound:
    """沿用文档的候选排名和筛选，长页也只问第一轮。"""

    def __init__(self, factory, should_stop, claim):
        self.factory = factory
        self.should_stop = should_stop
        self.claim = claim
        self.engine_name = ""

    def __call__(self, candidates, *, profile, log):
        if not candidates or self.should_stop() or not self.claim():
            return []
        picker = self.factory()
        if self.should_stop():
            return []
        terms = picker(candidates, profile=profile, log=log)
        self.engine_name = picker.engine_name
        return terms

    def pick_rounds(self, rounds, *, profile, log, should_stop):
        return self(rounds[0], profile=profile, log=log) if rounds else []


def document_terms(job: PageJob) -> None:
    """R7.1：仅选可信文字层。等查库和续译都结束，再由发送钩子交回实际待译句。"""
    trusted = {
        row["model_input"] for row in job.to_model
        if trusted_native(row)
    }
    if not trusted:
        return
    # 原位替换的地点含文件名，重绘前读字的地点只有页码。两者可能是同一页。
    match = re.search(r"第 (\d+) 页$", job.memory_location)
    key = (str(job.memory_file), match[1] if match else job.memory_location) if job.memory_file and job.memory_location else None
    used = False

    def prepare(texts: list[str], session: Any, factory: Callable, should_stop: Callable, claim: Callable) -> None:
        nonlocal used
        if used or session is None or should_stop():
            return
        used = True
        pending = [text for text in texts if text in trusted]
        if pending:
            picker = _SingleRound(factory, should_stop, lambda: key is None or claim(key))
            session.add_document_terms(pending, picker, should_stop=should_stop)

    job.prepare_terms = prepare


# ── ⑤ 收下模型译文 ─────────────────────────────────────────────────────────


def receive(job: PageJob) -> None:
    """R5.8：逐行收下。没拿到译文的、复查没确认的列复核；模型原样还回（或括号里注原文）的保留原文；
    复查后采用的、写最后一版的写回；译文里还夹着原文的列复核；其余先写回，交给后面的核对。"""
    res, fmt = job.res, job.fmt
    for r in job.to_model:
        # 比对、检查用规整过的（全角半角归一）；写到页上的是模型给的原样（中文标点保持全角）
        dst = fmt.norm_text(res.get(r["model_input"]) or "")
        written = fmt.clean_text(res.get(r["model_input"]) or "") or dst
        r["model_output"] = dst or None
        problem = fmt.translation_problem(r["model_input"], dst) if dst else ""
        if not dst and r["model_input"] in job.review_rejected and fmt.keeps_unconfirmed(r["model_input"]):
            r.update(decision="keep_source", decision_reason="retained_by_model", translation_source="retained_by_model")
        elif not dst and r["model_input"] in job.review_rejected:
            r.update(decision="review", decision_reason="check_failed",
                     review_note=job.review_rejected[r["model_input"]])
        elif not dst:
            r.update(decision="review", decision_reason="model_missing")
        elif problem == "retained_by_model":
            r.update(decision="keep_source", decision_reason="retained_by_model", translation_source="retained_by_model")
        elif problem == "residual_source" and dst.casefold() == fmt.norm_text(r["model_input"]).casefold():
            # 汉字原样退回：复查采用了也不算译好，列复核
            r.update(decision="review", decision_reason=problem)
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
    numbers = job.fmt.numbers
    for r in job.to_model:
        if r["decision"] != "write" or r["decision_reason"] not in _PLAIN_WRITE:
            continue
        dst = r["model_output"]
        if (any(n not in numbers(dst, dates=True) for n in numbers(r["source_text"], dates=True))
                and not (job.same_numbers and job.same_numbers(r["source_text"], dst))):
            reason = "numeric_mismatch"
        elif sorted(re.findall(r"[<>≤≥=±]", r["source_text"])) != sorted(re.findall(r"[<>≤≥=±]", dst)):
            reason = "operator_mismatch"
        else:
            continue
        r.update(translation=r["source_text"], translation_source="none", decision="review", decision_reason=reason)
    deterministic_qa(job)


def deterministic_qa(job: PageJob) -> None:
    """R5.17：页面流统一确定性 QA（小数点、物理单位禁换算、成对括号、条款号）与自愈，仍不过标需复核。"""
    from core.translation_core.rules_qa import self_heal_deterministic_qa

    pairs: dict[str, str] = {}
    for row in job.to_model:
        if row.get("decision") == "write" and row.get("decision_reason") == "model_translation":
            src = str(row.get("model_input") or "")
            dst = str(row.get("translation") or "")
            # 数字逐个相等、只是写法不同的，另外三项（括号、单位、条款号）也没问题就不用再问模型
            if job.same_numbers and job.same_numbers(src, dst) and not check_text(src, dst, check_numbers=lambda _s, _d: []):
                continue
            if src and dst:
                pairs.setdefault(src, dst)
    if not pairs:
        return
    # 核对「万」「亿」数值的模型挂在发送钩子上（api.surfaces.pdf._inplace_hooks），没挂的不核对。
    review_amounts: Callable[..., Any] | None = getattr(job.translate, "amount_review", None)
    outcome = self_heal_deterministic_qa(
        pairs,
        target_lang=job.target_lang,
        source_lang=job.source_lang,
        translate_fn=job.translate,
        strong_retry=job.strong_retry,
        system_prompt=job.prompt,
        log=job.log,
        review_amounts=review_amounts(source_lang=job.source_lang, target_lang=job.target_lang,
                                      should_stop=_stop_signal(job)) if callable(review_amounts) else None,
    )
    if not outcome.fixed and not outcome.flagged:
        return
    for row in job.to_model:
        if row.get("decision") != "write" or row.get("decision_reason") != "model_translation":
            continue
        key = str(row.get("model_input") or "")
        if key in outcome.fixed:
            repaired = job.fmt.clean_text(outcome.fixed[key]) or job.fmt.norm_text(outcome.fixed[key])
            row["translation"] = repaired
            row["model_output"] = job.fmt.norm_text(repaired)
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

_MARK = re.compile(r"⟦[^⟧]*⟧|</?g\d+>|<x\d+\s*/>")


# 仅提取需原样保留的片段。带数字的句子不重译，见 has_quantity。
_NUMBER = rf"[+−-]?(?:{NUMBER_TOKEN_PATTERN}|[.,]\d+)"
_ATOM = rf"(?:[A-Za-zΑ-ω][A-Za-z0-9_]*|{_NUMBER})"
_LITERAL = re.compile(
    r"`[^`\n]+`|(?:https?://|www\.)\S+|[\w.+-]+@[\w.-]+\.\w+"
    r"|\$?\{[^{}\n]+\}|</?[A-Za-z][^<>\n]*>"
    r"|%[-+#0 ]*\d*(?:\.\d+)?[A-Za-z]|%%(?:[A-Za-z]|\d{3})\d*|\\[A-Za-z][^;\s]*;?"
    rf"|(?<![A-Za-z])[(\[]*{_ATOM}(?:[)\]]*\s*[=<>≥≤±×÷*/+−^-]+\s*[(\[]*{_ATOM})+[)\]]*"
    r"|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_.-]*\d)(?=[A-Za-z0-9_.-]*[A-Za-z])[A-Za-z0-9_]+(?:[-.][A-Za-z0-9_]+)*"
    rf"|(?:[<>≥≤=±]+\s*)?{_NUMBER}\s*"
    r"(?:[%‰‱]|[°µμΩA-Za-z]+[²³]?(?:/[A-Za-z]+[²³]?)?|毫米|厘米|公斤|千克|米)"
    rf"|{_NUMBER}"
)


def _literals(text: str) -> list[str]:
    return [m.group() for m in _LITERAL.finditer(text)]


Mask = Callable[[str, list[str]], tuple[str, list[str]]]
Unmask = Callable[[str, list[str]], str | None]


def _stop_signal(job: PageJob) -> Callable[[], bool]:
    """任务的停止信号挂在发送钩子上（``pdf_image_translation._with_stop``）；没挂的当作没停。"""
    signal = getattr(job.translate, "should_stop", None)
    return lambda: callable(signal) and signal() is True


def _answering(job: PageJob, guard: LanguageRetryGuard) -> Callable[..., Any]:
    """逐句重译用的发送：页面的翻译服务断网、报错时不抛异常，只是结果里没有这一句。

    这里把那次的错误抛出来，护栏才分得清断网和答得不能用。复查退回的（``rejected``）是有答复，不算。
    限流也一样抛出来（``single_attempt`` 时服务自己不等），由护栏按整份文件的额度等。"""
    sender = job.translate
    assert sender is not None

    def send(texts: list[str], prompt: str, **extra: Any) -> Any:
        result = sender(texts, prompt, **extra)
        rejected = getattr(result, "rejected", None) or {}
        if any(text not in (result or {}) and text not in rejected for text in texts):
            guard.limited_by = getattr(result, "request_limit", None)
            raise getattr(result, "request_error", None) or RuntimeError("重译请求没有拿到译文。")
        return result

    return send


def _retry_sentence(
    job: PageJob, source: str, rows: list[dict], mask_protected: Mask, unmask_protected: Unmask,
    guard: LanguageRetryGuard,
) -> str | None:
    sender = job.translate
    rules = current_rules()
    if sender is None or len(source) > MAX_SCAN_CHARS or (rules and rules.keeps_source(source)):
        return None
    # 页面回调不一定包过 RuleEngine。先遮片段，提示只用静态要求，不带页面邻文或场景。
    if "⟦" in source or "⟧" in source:
        return None
    literals = _literals(source)
    protected = rules.protected_fragments(source) if rules else []
    if literals:
        masked, fragments = mask_protected(source, literals + protected)
    else:
        masked, fragments = rules.mask(source) if rules else (source, [])
    visible = _MARK.sub("", masked)
    # 仍有未配对的公式、控制符或数字时不能确认遮盖完整。
    if re.search(r"[=×÷±%{}<>^*/\\]|\d", visible) or any(part in visible for part in protected + literals):
        return None
    index = getattr(job.session, "index", None)
    hits = index.scan(source, include_scene=False) if index is not None else []
    target = job.target_lang
    fmt = job.fmt

    def translate(_text: str, hint: str) -> str | None:
        prompt = fmt.prompt + LITERAL_RULES + "\n" + hint
        if hits:
            prompt += "\n固定术语（必须遵守）："
        for hit in hits:
            prompt += f"\n{hit.source} = {hit.expected}"
        if rules:
            for requirement in rules.requirements_for([source]):
                prompt += "\n" + requirement
            if len(prompt) > MAX_SCAN_CHARS:
                return None
            for part in rules.protected_fragments(prompt):
                prompt = prompt.replace(part, "…")
        if fragments:
            prompt += "\n" + (LITERAL_HINT if literals else PROTECT_HINT)
            for part in protected + literals:
                prompt = prompt.replace(part, "…")
        extra = {"source_lang": job.source_lang} if fmt.named_source and takes_source_lang(sender) else {}
        try:
            token = single_attempt.set(True)
            try:
                result = guard.run(lambda: _answering(job, guard)([masked], prompt, **extra))
            finally:
                single_attempt.reset(token)
            if guard.last_error is not None:
                job.errors.append(fmt.error_reason(guard.last_error))
                return None
            if any(masked in (getattr(result, key, None) or {}) for key in ("drafts", "rejected", "review_accepted")):
                return None
            value = (result or {}).get(masked)
            if not isinstance(value, str):
                return None
            clean = fmt.clean_text(value)
            if _MARK.findall(clean) != _MARK.findall(masked):
                return None
            # 标记之前、之间或之后原本没有正文的位置不能插入解释、操作符或变量。
            for before, after in zip(_MARK.split(masked), _MARK.split(clean)):
                if not before.strip() and after.strip():
                    return None
                if any(after.count(ch) > before.count(ch) for ch in "=×÷±%{}<>^*/+−-"):
                    return None
                if re.search(r"[\r\n]", value) and "\n" not in source:
                    return None
                if len(re.findall(r"[。！？!?]|[.](?:\s|$)", after)) > len(re.findall(r"[。！？!?]|[.](?:\s|$)", before)):
                    return None
            if literals:
                return unmask_protected(clean, fragments)
            return rules.unmask(clean, fragments) if rules else clean
        except Exception as exc:  # noqa: BLE001 - 与页面首轮相同，保留可写的上一版
            job.errors.append(fmt.error_reason(exc))
            return None

    def validate(value: str) -> bool:
        if rules and (rules.verify_protected({source: value}) or rules.check(source, value)):
            return False
        if Counter(_MARK.findall(source)) != Counter(_MARK.findall(value)) or "⟦" in value or "⟧" in value:
            return False
        if any(hit.applied(value, target) is not True for hit in hits):
            return False
        dst = fmt.norm_text(value)
        if fmt.translation_problem(source, dst):
            return False
        for original in {fmt.norm_text(row["source_text"]) for row in rows} | {source}:
            if (fmt.page_rule_problem(original, dst)
                    or _literals(original) != _literals(dst)
                    or deterministic_qa_issues(original, dst, target_lang=target, source_lang=job.source_lang)):
                return False
        return True

    return retry_target_language(
        source, target, translate=translate, validate=validate, protected=protected + literals,
    )


def retry_wrong_language(job: PageJob, *, mask: Mask, unmask: Unmask) -> None:
    """R6.13：同一模型输入只问一次，只改可信文字层。已原样重发的错语直接列复核。"""
    groups: dict[str, list[dict]] = {}
    for row in job.to_model:
        if (row["decision_reason"] == "model_translation" and trusted_native(row)
                and not row.get("review_note")
                and not row.get("term_review") and not row.get("key_info_review")
                and row["model_input"] not in job.review_rejected):
            groups.setdefault(row["model_input"], []).append(row)
    # 每页一个护栏，条数、连续失败次数和限流等待整份文件共用。
    budgets = getattr(job.memory, "language_retry_budgets", {})
    budget = budgets.setdefault(str(job.memory_file), RetryBudget())
    guard = LanguageRetryGuard(should_stop=_stop_signal(job), budget=budget)
    for source, rows in groups.items():
        # 分数线不是网址。仅排除原文中已有的数字算式。
        answer = rows[0]["translation"]
        if "/" in answer:
            for part in _literals(source):
                if "/" in part and part[0].isdigit():
                    answer = answer.replace(part, " ")
        if not obvious_wrong_sentence(source, answer, job.target_lang):
            continue
        # 带数字的句子不重译，直接留给人工复核（理由见 has_quantity）。
        quantity = has_quantity(source, rows[0]["translation"], *(str(row["source_text"]) for row in rows))
        blocked = quantity or source in job.resent_inputs or not guard.open
        fixed = None if blocked else _retry_sentence(job, source, rows, mask, unmask, guard)
        # 不可信的同文行保留首版。只允许可信行提供定稿，失败时整组不可复用。
        job.language_finals[source] = rows[0] if fixed else None
        if fixed:
            # 同一句还有不可信的一份（识别出来的）：它仍是第一次的错语，照样写回并标复核，不给重绘用。
            for row in job.to_model:
                if (row["model_input"] == source and row not in rows and row["decision"] == "write"
                        and row["translation"] == rows[0]["translation"]):
                    row.update(exclude_from_redraw=True, key_info_review="；".join(
                        filter(None, (row.get("key_info_review"), REASON_LANGUAGE_FAILED))))
            for row in rows:
                row.update(translation=fixed, model_output=job.fmt.norm_text(fixed),
                           key_info_review=REASON_LANGUAGE_RETRIED, key_info_problem=PROBLEM_LANGUAGE_RETRIED)
        else:
            for row in rows:
                row["language_review"] = True
                row["key_info_review"] = REASON_LANGUAGE_FAILED


def typography(job: PageJob) -> None:
    """Q7：写回前按目标语言把标点和空格归一，只动这次模型译的（记忆库、词表里拿来的不碰）。"""
    from core import typography_step

    for r in job.to_model:
        if r["decision"] == "write" and r["translation_source"] == "model":
            r["translation"] = typography_step.normalize_one(
                r["translation"], job.target_lang, source_text=r["model_input"])


def key_info(job: PageJob) -> None:
    """只核对最终写回的译文。沿用强 OCR 行的门槛，逐处标记，不改写回决定。"""
    trusted = [
        row for row in job.to_model
        if row["decision"] == "write"
        and not any(row.get(k) for k in ("model_read_unsure", "unsure_numeric", "ocr_vision_digit_conflict"))
        and (row.get("origin") != "ocr" or float(row.get("ocr_score") or 0) >= 0.9)
    ]
    fixed = FixedNameIndex(job.session.fixed_names) if job.session is not None else None
    for row in trusted:
        source = str(row.get("ocr_text_original") or row["source_text"])
        translated = str(row.get("model_output") or row["translation"])
        pairs = {source: translated}
        if job.session is not None:
            found = job.session.check_key_info(pairs, source_lang=job.source_lang, fixed_name_index=fixed)
        else:
            found = find_key_info_issues(pairs, source_lang=job.source_lang, target_lang=job.target_lang)
        if issues := found.get(source):
            row.pop("key_info_problem", None)  # 还有别的对不上，用通用的标题
            row["key_info_review"] = "；".join(filter(None, (row.get("key_info_review"), review_detail(issues))))


# ── ⑨ 进不进记忆库 ─────────────────────────────────────────────────────────


def short_words(job: PageJob) -> None:
    """R9.5：这一页学到的短词存进记忆库。只收 PDF 文字层读出来的（OCR 认错的字不能变成词条），
    复查后采用、写最后一版的不当标准译法（R9.3）。"""
    session = job.session
    if session is None:
        return
    finals = job.language_finals
    learned = {r["model_input"]: r["translation"] for r in job.to_model
               if r["decision"] == "write" and r["translation_source"] == "model" and r.get("origin") != "ocr"
               and not r.get("key_info_review")
               and finals.get(r["model_input"], r) is r
               and r["decision_reason"] not in {"model_review_accepted", "model_review_draft"}}
    counts: dict[str, int] = {}
    for r in job.to_model:
        counts[r["model_input"]] = counts.get(r["model_input"], 0) + 1
    try:
        job.memory.close(session, learned, counts=counts)
    except Exception as exc:  # noqa: BLE001
        job.errors.append(job.fmt.error_reason(exc))


def review_neighbours(job: PageJob) -> None:
    """Attach geometry-derived neighbours to review only, independently of the translation prompt."""
    if not is_enabled(PAGE_REVIEW_CONTEXT) or job.fmt.review_contexts is None:
        return
    job.review_context_map = job.fmt.review_contexts(job.rows, job.to_model)
