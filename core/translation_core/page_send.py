"""统一翻译核心：每页去重的走法把一页的文字送模型（S9）。

原样从 ``core/pdf_vector/classify.py`` 搬来（C4，模块化修复 2026-12-16），行为不变。哪些译文要再问一次、
请求失败时运行日志里写哪句话，是格式自己的判断，由格式经 ``PageJob.fmt`` 交进来
（PDF：``classify.needs_another_try``、``classify.request_error_reason``）。
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable
from typing import Any


def takes_extra_check(fn) -> bool:
    """The translate hook takes ``extra_check`` (this page's own rules, reviewed by the
    model together with the shared ones); a wrapper says so with an attribute."""
    if fn is None:
        return False
    if getattr(fn, "takes_extra_check", False):
        return True
    try:
        return "extra_check" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _collect_review(result, accepted: dict | None, rejected: dict | None, drafts: dict | None = None) -> None:
    """The app's service hands back what the model review decided (TranslationResults)."""
    if accepted is not None:
        accepted.update(getattr(result, "review_accepted", None) or {})
    if rejected is not None:
        rejected.update(getattr(result, "rejected", None) or {})
    if drafts is not None:
        drafts.update(getattr(result, "drafts", None) or {})


def supports_resend_unchanged(fn) -> bool:
    """The translate hook takes ``resend_unchanged`` (see translate_with_retry); a
    wrapper that passes it through says so with a ``resends_unchanged`` attribute."""
    if fn is None:
        return False
    if getattr(fn, "resends_unchanged", False):
        return True
    try:
        return "resend_unchanged" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def takes_wrap_engine(fn) -> bool:
    """The translate hook takes ``wrap_engine`` (a function put around the engine each
    batch goes through), so paid answers are kept batch by batch."""
    if fn is None:
        return False
    if getattr(fn, "takes_wrap_engine", False):
        return True
    try:
        return "wrap_engine" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def takes_source_lang(fn) -> bool:
    """The translate hook takes ``source_lang`` (the page's own source language, so the
    engine's request says "from Chinese" rather than "from auto"); a wrapper that
    passes it through says so with a ``takes_source_lang`` attribute."""
    if fn is None:
        return False
    if getattr(fn, "takes_source_lang", False):
        return True
    try:
        return "source_lang" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def translate_with_retry(texts: list[str], prompt: str, translate: Callable[..., Any], errors: list[str],
                         accepted: dict | None = None, rejected: dict | None = None,
                         drafts: dict | None = None, *,
                         needs_another_try: Callable[[str, str | None], bool],
                         error_reason: Callable[[BaseException], str], **extra) -> tuple[dict, int]:
    """Texts the service gave up on are left out of the result (the app's
    translate hook drops them, see core/text_translation_service.py); words that
    came back untouched may be a model keeping a name.  Both get one more try
    before we believe it: still missing means "no translation" (review), still
    untouched means the model meant to keep it (company names and addresses
    really do stay).  ``needs_another_try(text, translated)`` is the format's
    own judgement of which ones those are; ``error_reason(exc)`` is the sentence
    its run log shows for a failed request."""
    if supports_resend_unchanged(translate):
        # The app's service resends a batch's untouched words as soon as that batch
        # returns, instead of waiting here for the slowest batch first.
        picked: set[str] = set()
        lock = threading.Lock()

        def pick(text: str, translated: str | None) -> bool:
            if not needs_another_try(text, translated):
                return False
            with lock:
                picked.add(text)
            return True

        try:
            raw = translate(texts, prompt, resend_unchanged=pick, **extra) or {}
            _collect_review(raw, accepted, rejected, drafts)
            res = dict(raw)
        except Exception as exc:  # noqa: BLE001 - rows stay in review, the page keeps its source
            errors.append(error_reason(exc))
            return {}, 0
        return res, len(picked)
    try:
        raw = translate(texts, prompt, **extra) or {}
        _collect_review(raw, accepted, rejected, drafts)
        res = dict(raw)
    except Exception as exc:  # noqa: BLE001 - rows stay in review, the page keeps its source
        errors.append(error_reason(exc))
        return {}, 0
    # 规则没过、复查也没确认的不再问第二次：那不是「没拿到译文」。
    again = [t for t in texts if needs_another_try(t, res.get(t)) and t not in (rejected or {})]
    if again:
        try:
            raw = translate(again, prompt, **extra) or {}
            got = {k: v for k, v in raw.items() if v}
            res.update(got)
            if accepted is not None:
                accepted.update({k: v for k, v in (getattr(raw, "review_accepted", None) or {}).items()})
            if drafts is not None:
                drafts.update(getattr(raw, "drafts", None) or {})
            if rejected is not None:
                for k in got:
                    rejected.pop(k, None)
        except Exception as exc:  # noqa: BLE001
            errors.append(error_reason(exc))
    return res, len(again)


def takes_review_contexts(fn) -> bool:
    """Whether a page translation hook accepts review-only context."""
    if fn is None:
        return False
    if getattr(fn, "takes_review_contexts", False):
        return True
    try:
        return "review_contexts" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
