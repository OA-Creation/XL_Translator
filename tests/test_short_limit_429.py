"""A 429 that says "wait a few seconds" is retried even when its text mentions quota or billing."""
from __future__ import annotations

import json

import httpx
import pytest

from core import api_concurrency_control, engine_dispatcher
from core.api_concurrency_control import is_api_concurrency_limit_error
from core.image_generation import _image_edit_http_error, is_model_unavailable_error
from core.text_transport import _sanitize_error
from engines.base_engine import TranslationEngine

PER_MINUTE = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": (
    "You exceeded your current quota, please check your plan and billing details.\n"
    "* Quota exceeded for metric: generate_content_free_tier_requests, limit: 10\nPlease retry in 2.1s."
)}}
TRY_AGAIN = {"error": {"code": "rate_limit_exceeded", "message": (
    "Limit: 3 / min. Please try again in 20s. Please add a payment method. Visit https://a.example/account/billing"
)}}
RATE_LIMIT = {"error": {"message": "Rate limit reached. See https://a.example/account/billing"}}
# help.aliyun.com/zh/model-studio/error-code: this 429 is the token-per-minute limit, not an empty account.
NO_QUOTA = {"error": {"code": "insufficient_quota", "message": (
    "You exceeded your current quota, please check your plan and billing details."
)}}
BAILIAN_HOST = "dashscope.aliyuncs.com"


def _error(body: object, host: str = "a.example") -> Exception:
    request = httpx.Request("POST", f"https://{host}/v1/chat/completions")
    response = httpx.Response(429, text=json.dumps(body), request=request)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        response.raise_for_status()
    return _sanitize_error(caught.value, "made-up")


@pytest.mark.parametrize(
    ("body", "host"),
    [(PER_MINUTE, "a.example"), (TRY_AGAIN, "a.example"), (RATE_LIMIT, "a.example"), (NO_QUOTA, BAILIAN_HOST)],
)
def test_the_batch_is_sent_again_and_translated(body, host, monkeypatch) -> None:
    monkeypatch.setattr(engine_dispatcher, "_backoff_sleep", lambda *a, **k: None)
    monkeypatch.setattr(api_concurrency_control, "_interruptible_sleep", lambda *a, **k: None)

    class Engine(TranslationEngine):
        engine_name = "custom_openai/m"
        calls = 0

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            self.calls += 1
            if self.calls == 1:
                raise _error(body, host)
            return {text: "Valve" for text in texts}

    engine, stats = Engine(), engine_dispatcher.TranslationBatchRunStats()
    result = engine_dispatcher.translate_texts(["阀门"], engine, "en", "p", 3, 1, stats=stats, review=False)
    assert result == {"阀门": "Valve"}
    assert stats.untranslated_count == 0


@pytest.mark.parametrize(
    ("body", "host"),
    [
        (NO_QUOTA, "a.example"),
        ({"error": {"type": "rate_limit_error", "message": "Insufficient balance"}}, "a.example"),
        ({"error": {"type": "rate_limit_error", "message": "Account balance is insufficient"}}, "a.example"),
        ({"error": {"type": "rate_limit_error", "message": "余额不足，请充值"}}, "a.example"),
        ({"error": {"type": "rate_limit_error", "message": "Invalid API key"}}, "a.example"),
        ({"error": {"message": "Please check your billing details"}}, "a.example"),
        ({"error": {"type": "rate_limit_error", "message": "Monthly quota exceeded"}}, "a.example"),
        ({"error": {"message": "Quota exceeded for metric: requests_per_day. Please retry in 9h"}}, "a.example"),
        ({"error": {"message": "month allocated quota exceeded"}}, BAILIAN_HOST),
        ({"error": {"code": "insufficient_quota", "message": "Free allocated quota exceeded."}}, BAILIAN_HOST),
    ],
)
def test_used_up_credit_is_still_not_a_short_limit(body, host) -> None:
    assert not is_api_concurrency_limit_error(_error(body, host))


@pytest.mark.parametrize(
    ("body", "host", "unavailable"),
    [(PER_MINUTE, "a.example", False), (TRY_AGAIN, "a.example", False), (RATE_LIMIT, "a.example", False),
     (NO_QUOTA, BAILIAN_HOST, False), (NO_QUOTA, "a.example", True)],
)
def test_pdf_image_pages_wait_too_instead_of_ending_the_task(body, host, unavailable) -> None:
    sent = _error(body, host)
    response = httpx.Response(
        429, text=json.dumps(body), request=httpx.Request("POST", f"https://{host}/v1/images/edits")
    )
    with pytest.raises(httpx.HTTPStatusError) as caught:
        response.raise_for_status()
    raw = caught.value
    with pytest.raises(RuntimeError) as wrapped:
        raise _image_edit_http_error(raw) from raw  # 图像编辑接口的报错多包一层
    for error in (sent, raw, wrapped.value):
        assert is_model_unavailable_error(error) is unavailable
        assert is_api_concurrency_limit_error(error) is not unavailable
