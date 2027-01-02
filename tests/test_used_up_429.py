"""没余额发成 429 时（OpenAI、Kimi）和 402 一样：换备用连接，没有备用就说明原因停下。限流照旧等。"""

from __future__ import annotations

import json

import httpx
import pytest

from core.api_concurrency_control import credential_rejection, is_short_limit_429_error, is_used_up_429_error
from core.connection_pool import FAILURE_CREDENTIAL, FAILURE_TRANSIENT, classify_connection_failure
from core.engine_dispatcher import translate_texts
from core.failover_engine import FailoverTranslationEngine
from engines.base_engine import TranslationEngine
from settings import ModelConnection

QUOTA = "You exceeded your current quota, please check your plan and billing details."
OPENAI = {"message": QUOTA, "type": "insufficient_quota", "code": "insufficient_quota"}
KIMI = {"message": "Your account is not active, current quota exceeded, please check your account balance",
        "type": "exceeded_current_quota_error"}
BAILIAN = {**OPENAI, "message": f"{QUOTA} See https://help.aliyun.com/zh/model-studio/error-code#token-limit"}
PER_MINUTE = {"message": "Rate limit reached: 60 requests per minute", "type": "rate_limit_error"}


def _gemini(quota_id: str, message: str = QUOTA) -> dict:
    return {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": message,
            "details": [{"violations": [{"quotaId": quota_id}]}]}


GEMINI_MINUTE = _gemini("GenerateRequestsPerMinutePerProjectPerModel-FreeTier")
GEMINI_FULL = _gemini("GenerateRequestsPerMinutePerProjectPerModel",
                      f"{QUOTA}\n* Quota exceeded for metric: made_up_requests, limit: 10\nPlease retry in 11.7s.")
GEMINI_DAY = _gemini("GenerateRequestsPerDayPerProjectPerModel-FreeTier")


def _error(body: dict) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    response = httpx.Response(429, json={"error": body}, request=request)
    return httpx.HTTPStatusError(f"429 {json.dumps(body)}", request=request, response=response)


@pytest.mark.parametrize("body", [OPENAI, KIMI, GEMINI_DAY], ids=["openai", "kimi", "gemini-per-day"])
def test_a_429_about_credit_counts_as_used_up(body) -> None:
    error = _error(body)
    assert is_used_up_429_error(error)
    assert classify_connection_failure(error) == FAILURE_CREDENTIAL
    assert "余额或额度不足" in str(credential_rejection(error))


@pytest.mark.parametrize("body", [BAILIAN, GEMINI_MINUTE, GEMINI_FULL, PER_MINUTE],
                         ids=["bailian", "gemini-id-only", "gemini", "per-minute"])
def test_a_429_that_passes_in_a_minute_stays_a_short_limit(body) -> None:
    error = _error(body)
    assert is_short_limit_429_error(error)
    assert not is_used_up_429_error(error)
    assert classify_connection_failure(error) == FAILURE_TRANSIENT


class _Engine(TranslationEngine):
    engine_name = "custom_openai/m"

    def __init__(self, error: Exception | None = None) -> None:
        self.error, self.calls = error, 0

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls += 1
        if self.error:
            raise self.error
        return {text: "Hello" for text in texts}


def _translate(*engines: _Engine) -> dict[str, str]:
    pool = [ModelConnection(label=str(n), provider="custom_openai", base_url=f"https://{n}.example.com/v1")
            for n in range(len(engines))]
    by_id = {conn.id: engine for conn, engine in zip(pool, engines)}
    chain = FailoverTranslationEngine(build_engine_for=lambda conn: by_id[conn.id], candidates=pool)
    return translate_texts(["你好"], chain, "en", "p", 1, 1, review=False)


def test_no_credit_moves_to_the_backup() -> None:
    poor, backup = _Engine(_error(OPENAI)), _Engine()
    assert _translate(poor, backup) == {"你好": "Hello"}
    assert (poor.calls, backup.calls) == (1, 1)


def test_no_credit_without_a_backup_stops_with_the_reason() -> None:
    poor = _Engine(_error(KIMI))
    with pytest.raises(RuntimeError, match="余额或额度不足。任务已停止"):
        _translate(poor)
    assert poor.calls == 1
