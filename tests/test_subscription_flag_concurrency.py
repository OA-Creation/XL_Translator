"""#696 订阅账号的限流/额度/授权新分类只对「订阅连接 + 开关开」生效；API Key 连接、或开关关着时与 main 一致。"""

from __future__ import annotations

import json

import httpx
import pytest

from core import api_concurrency_control as acc
from core import connection_pool as pool
from core.api_scheduler import WeightedApiScheduler
from settings import ModelConnection

_ENV_NAMES = ("TRANSLATOR_ENABLE_SUBSCRIPTION", "TRANSLATOR_SWITCH_SUBSCRIPTION_ACCOUNTS_ENABLED")


def _http_error(status: int, body: dict | str = "", headers: dict[str, str] | None = None) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    text = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else body
    response = httpx.Response(status, headers=headers or {}, text=text, request=request)
    return httpx.HTTPStatusError(f"HTTP {status} {text}", request=request, response=response)


# 新分类会改判的写法：周期额度、OAuth 失效、放宽的限流码、长 Retry-After 等。
CORPUS: list[BaseException] = [
    RuntimeError("model not found"),
    RuntimeError("Error code: 401 Unauthorized"),
    RuntimeError("usage_limit_reached: weekly limit reached"),
    RuntimeError("invalid_grant: refresh token expired"),
    RuntimeError("requires_sign_in: true"),
    RuntimeError('{"error": {"code": 1302, "message": "busy"}}'),
    RuntimeError("rate_limit_exceeded"),
    RuntimeError("Too many requests"),
    RuntimeError("该令牌额度已用尽"),
    RuntimeError("billing hard limit"),
    TimeoutError("timed out"),
    ConnectionError("connection refused"),
    _http_error(401, {"error": {"message": "invalid_grant"}}),
    _http_error(402, "payment required"),
    _http_error(403, {"recovery_stage": "quota_blocked"}),
    _http_error(403, "concurrency limit exceeded"),
    _http_error(429, "", {"Retry-After": "600"}),
    _http_error(429, "", {"Retry-After": "30"}),
    _http_error(429, {"error": {"type": "insufficient_quota"}}),
    _http_error(429, {"error": {"code": "usage_limit_reached"}, "reset_at": 9999999999}),
    _http_error(429, "当前分组上游负载已饱和，请稍后再试"),
    _http_error(429, "rate_limit_exceeded"),
    _http_error(503, "service unavailable"),
]

CLOUD = ModelConnection(label="cloud", connection_mode="cloud", provider="openai", model="gpt-5.4")
SUB = ModelConnection(label="sub", connection_mode="subscription", provider="codex", sub_provider="codex",
                      sub_account_id="acct-1", model="gpt-5.4")


def _legacy(exc: BaseException) -> tuple:
    rejected = acc._legacy_credential_rejection(exc)
    return (
        None if rejected is None else (type(rejected), str(rejected)),
        acc._legacy_is_api_concurrency_limit_error(exc),
        pool._legacy_classify_connection_failure(exc, pool._status_code(exc)),
        acc._parse_retry_after_value(acc._extract_raw_retry_after_seconds(exc)),
    )


def _current(exc: BaseException, *, sub: bool) -> tuple:
    rejected = acc.credential_rejection(exc, subscription=sub)
    return (
        None if rejected is None else (type(rejected), str(rejected)),
        acc.is_api_concurrency_limit_error(exc, subscription=sub),
        pool.classify_connection_failure(exc, connection=SUB if sub else CLOUD),
        acc.extract_retry_after(exc, subscription=sub),
    )


@pytest.fixture
def switch(monkeypatch: pytest.MonkeyPatch):
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    def _set(on: bool) -> None:
        monkeypatch.setenv(_ENV_NAMES[0], "1" if on else "0")

    return _set


@pytest.mark.parametrize("exc", CORPUS, ids=lambda e: str(e)[:40])
@pytest.mark.parametrize("on", [False, True])
def test_api_key_connections_classify_like_main(switch, exc: BaseException, on: bool) -> None:
    switch(on)
    assert _current(exc, sub=False) == _legacy(exc)


@pytest.mark.parametrize("exc", CORPUS, ids=lambda e: str(e)[:40])
def test_subscription_connections_classify_like_main_when_switch_off(switch, exc: BaseException) -> None:
    switch(False)
    assert _current(exc, sub=True) == _legacy(exc)


def test_switch_on_still_uses_new_rules_for_subscription_only(switch) -> None:
    switch(True)
    exc = _http_error(429, {"error": {"code": "usage_limit_reached"}})
    assert isinstance(acc.credential_rejection(exc, subscription=True), acc.SubscriptionQuotaExhaustedError)
    assert pool.classify_connection_failure(exc, connection=SUB) == pool.FAILURE_QUOTA
    assert pool.classify_connection_failure(exc, connection=CLOUD) == pool.FAILURE_TRANSIENT


def test_scheduler_with_subscription_key_follows_main_when_switch_off(switch) -> None:
    switch(False)
    scheduler = WeightedApiScheduler(1)
    scheduler._resource_key = ("subscription", "codex", "acct-1", "")  # type: ignore[attr-defined]
    exc = _http_error(403, {"recovery_stage": "quota_blocked"})
    # main：不是限流 → None，不抛订阅错误，不登记账号冷却。
    assert acc.handle_api_concurrency_limit(
        exc, scheduler=scheduler, request_generation=None, context_label="Excel"
    ) is None
    assert pool.get_subscription_account_health("codex", "acct-1").state == pool.SUBSCRIPTION_ACCOUNT_HEALTHY
    switch(True)
    with pytest.raises(acc.SubscriptionQuotaExhaustedError):
        acc.handle_api_concurrency_limit(exc, scheduler=scheduler, request_generation=None, context_label="Excel")
    pool.clear_subscription_account_health()
