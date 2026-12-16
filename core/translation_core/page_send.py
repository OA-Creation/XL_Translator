"""统一翻译核心：每页去重的走法把一页的文字送模型（S9），以及请求失败时写进运行日志的话。

原样从 ``core/pdf_vector/classify.py`` 搬来（C4，模块化修复 2026-12-16），行为不变。哪些译文要再问一次
是格式自己的判断，由格式经 ``PageJob.fmt.needs_another_try`` 交进来（PDF：``classify.needs_another_try``）。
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


def request_error_reason(exc: BaseException) -> str:
    """The sentence the run log shows for a failed request (「原位替换：…」).

    It used to read 「ApiKeyTemporarilyUnavailableError: 模型服务持续提示繁忙…」: the
    class name means nothing to the user.  Same rule as the batch notices
    (core.engine_dispatcher.user_facing_batch_reason); the raw error goes to the
    debug log there.
    """
    from core.engine_dispatcher import user_facing_batch_reason
    from core.raw_error_digest import with_raw_digest

    # 这些句子只进运行日志（「原位替换：…」）和这一页的 manifest，括号里带上接口的原话
    # （HTTP 状态码 + 正文开头，已脱敏），反馈 #39 那样的 503 才看得出中转站说了什么。
    return with_raw_digest(user_facing_batch_reason(exc), exc)


def translate_with_retry(texts: list[str], prompt: str, translate: Callable[..., Any], errors: list[str],
                         accepted: dict | None = None, rejected: dict | None = None,
                         drafts: dict | None = None, *,
                         needs_another_try: Callable[[str, str | None], bool], **extra) -> tuple[dict, int]:
    """Texts the service gave up on are left out of the result (the app's
    translate hook drops them, see core/text_translation_service.py); words that
    came back untouched may be a model keeping a name.  Both get one more try
    before we believe it: still missing means "no translation" (review), still
    untouched means the model meant to keep it (company names and addresses
    really do stay).  ``needs_another_try(text, translated)`` is the format's
    own judgement of which ones those are."""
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
            errors.append(request_error_reason(exc))
            return {}, 0
        return res, len(picked)
    try:
        raw = translate(texts, prompt, **extra) or {}
        _collect_review(raw, accepted, rejected, drafts)
        res = dict(raw)
    except Exception as exc:  # noqa: BLE001 - rows stay in review, the page keeps its source
        errors.append(request_error_reason(exc))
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
            errors.append(request_error_reason(exc))
    return res, len(again)
