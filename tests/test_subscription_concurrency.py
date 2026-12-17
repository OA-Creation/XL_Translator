"""Tests for Issue #661 PR-3: per-account subscription concurrency pools and 429/quota classifier."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

from core.adaptive_concurrency import forget_stable_levels
from core.api_concurrency_control import (
    ApiCredentialRejectedError,
    ApiKeyTemporarilyUnavailableError,
    UPSTREAM_RETRY_AFTER_MAX_SECONDS,
    handle_api_concurrency_limit,
    reset_minimum_capacity_watch,
)
from core.api_scheduler import API_CONCURRENCY_ACTION_REDUCED, WeightedApiScheduler
from core.connection_pool import (
    FAILURE_AUTH_INVALID,
    FAILURE_CREDENTIAL,
    FAILURE_ENDPOINT,
    FAILURE_QUOTA,
    FAILURE_TRANSIENT,
    allocate_connection,
    classify_connection_failure,
    endpoint_identity,
    failover_candidates,
    should_switch_connection,
)
from core.subscription_concurrency import (
    ERROR_CLASS_AUTH_INVALID,
    ERROR_CLASS_NONE,
    ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED,
    ERROR_CLASS_SHORT_RATE_LIMIT,
    SUBSCRIPTION_ACCOUNT_COOLING_DOWN,
    SUBSCRIPTION_ACCOUNT_HEALTHY,
    SUBSCRIPTION_ACCOUNT_RATE_LIMITED,
    SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED,
    SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS,
    SubscriptionAuthInvalidError,
    SubscriptionQuotaExhaustedError,
    classify_upstream_error,
    clear_subscription_account_health,
    credential_rejection,
    extract_retry_after,
    get_subscription_account_health,
    is_api_concurrency_limit_error,
    mark_subscription_account_cooling_down,
    mark_subscription_account_healthy,
    mark_subscription_account_sign_in_required,
    record_subscription_account_failure,
    record_subscription_account_success,
    subscription_account_cap,
    subscription_effective_concurrency,
    wait_for_upstream_retry_after,
)
from core.engine_dispatcher import TranslationBatchRunStats, translate_texts
from core.failover_engine import FailoverTranslationEngine
from core.local_endpoint import (
    config_runs_locally,
    is_this_computer_url,
    runtime_mode,
    settings_runs_locally,
)
from core.model_api_identity import (
    api_group_signature_from_config,
    task_api_context_for_page,
)
from core.model_roles import (
    EffectiveModelConfig,
    ROLE_CLEANER,
    ROLE_TRANSLATION,
    add_role_connection,
    resolve_effective_model_config,
    update_role_connection,
)
from core.surface_rate import (
    rate_overview,
    resolve_surface_rate,
    task_role_rate,
    task_role_start,
)
from core.task_resources import TaskResourceRegistry
from engines.base_engine import TranslationEngine
from settings import AppSettings, ModelConnection, set_cloud_provider_config


@pytest.fixture(autouse=True)
def _subscription_switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # 这些用例测订阅账号的新分类，打开订阅登录开关（默认关，关时的行为见 test_subscription_flag_concurrency.py）。
    monkeypatch.setenv("TRANSLATOR_ENABLE_SUBSCRIPTION", "1")


def _http_error(
    status: int,
    *,
    headers: dict[str, str] | None = None,
    body: dict | str = "",
) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://127.0.0.1:18317/v1/chat/completions")
    text = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else body
    response = httpx.Response(status, headers=headers or {}, text=text, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


def _sub_settings(
    *,
    sub_provider: str = "codex",
    sub_account_id: str = "acct_alice",
    sub_max_concurrency: int = 10,
    model: str = "gpt-5.4",
) -> AppSettings:
    settings = AppSettings()
    primary_id = settings.engine.connections[0].id
    update_role_connection(
        settings,
        ROLE_TRANSLATION,
        primary_id,
        connection_mode="subscription",
        sub_provider=sub_provider,
        sub_account_id=sub_account_id,
        sub_max_concurrency=sub_max_concurrency,
        model=model,
    )
    return settings


def _sub_conn(
    label: str,
    *,
    sub_provider: str = "codex",
    sub_account_id: str = "acct_alice",
    sub_max_concurrency: int = 10,
    model: str = "gpt-5.4",
) -> ModelConnection:
    return ModelConnection(
        label=label,
        connection_mode="subscription",
        provider=sub_provider,
        sub_provider=sub_provider,
        sub_account_id=sub_account_id,
        sub_max_concurrency=sub_max_concurrency,
        model=model,
        sub_model=model,
    )


def _cloud_conn(label: str, url: str = "https://api.openai.com/v1") -> ModelConnection:
    return ModelConnection(
        label=label,
        connection_mode="cloud",
        provider="openai",
        base_url=url,
        model="gpt-5.4",
    )


class LocalEndpointExemptionTests(unittest.TestCase):
    def test_subscription_loopback_endpoint_is_exempt_from_local_model_pacing(self) -> None:
        loopback_url = "http://127.0.0.1:18317/v1"
        self.assertTrue(is_this_computer_url(loopback_url))

        config = EffectiveModelConfig(
            role=ROLE_TRANSLATION,
            label="文本翻译模型",
            capability="text",
            mode="subscription",
            provider="codex",
            model="gpt-5.4",
            base_url=loopback_url,
            api_key="",
            sub_provider="codex",
            sub_account_id="acct_alice",
            sub_max_concurrency=10,
        )
        self.assertFalse(config_runs_locally(config))
        self.assertEqual(runtime_mode(config), "subscription")

        conn = _sub_conn("ChatGPT Plus")
        conn.base_url = "http://localhost:18317/v1"
        self.assertFalse(config_runs_locally(conn))

    def test_subscription_settings_never_report_local_even_with_remembered_loopback_cloud_url(
        self,
    ) -> None:
        settings = AppSettings()
        set_cloud_provider_config(
            settings.engine,
            "custom_openai",
            cloud_model="qwen2.5:7b",
            cloud_base_url="http://127.0.0.1:11434/v1",
        )
        self.assertTrue(settings_runs_locally(settings))

        primary_id = settings.engine.connections[0].id
        update_role_connection(
            settings,
            ROLE_TRANSLATION,
            primary_id,
            connection_mode="subscription",
            sub_provider="codex",
            sub_account_id="acct_alice",
            model="gpt-5.4",
        )
        self.assertFalse(settings_runs_locally(settings))

    def test_cloud_loopback_and_local_ollama_still_run_locally(self) -> None:
        cloud_loopback = EffectiveModelConfig(
            role=ROLE_TRANSLATION,
            label="文本翻译模型",
            capability="text",
            mode="cloud",
            provider="custom_openai",
            model="qwen2.5:7b",
            base_url="http://127.0.0.1:11434/v1",
            api_key="x",
        )
        self.assertTrue(config_runs_locally(cloud_loopback))
        self.assertEqual(runtime_mode(cloud_loopback), "local")


class SubscriptionPoolSignatureAndConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        forget_stable_levels()
        clear_subscription_account_health()

    def tearDown(self) -> None:
        forget_stable_levels()
        clear_subscription_account_health()
        super().tearDown()

    def test_same_account_across_roles_shares_one_pool_signature_and_budget(self) -> None:
        settings = _sub_settings(
            sub_provider="codex",
            sub_account_id="acct_alice",
            sub_max_concurrency=12,
        )
        # Cleaner explicitly configured with the same subscription account.
        cleaner_primary_id = settings.cleaner_model_role.connections[0].id
        update_role_connection(
            settings,
            ROLE_CLEANER,
            cleaner_primary_id,
            connection_mode="subscription",
            sub_provider="codex",
            sub_account_id="acct_alice",
            sub_max_concurrency=12,
            model="gpt-5.4-mini",
        )

        trans_ctx = task_api_context_for_page(settings, "excel_translate")
        clean_ctx = task_api_context_for_page(settings, "tm_clean")

        expected_sig = ("subscription", "codex", "acct_alice", "")
        self.assertEqual(trans_ctx.role_groups[ROLE_TRANSLATION], expected_sig)
        self.assertEqual(clean_ctx.role_groups[ROLE_CLEANER], expected_sig)
        self.assertEqual(trans_ctx.api_groups, clean_ctx.api_groups)
        self.assertEqual(trans_ctx.group_concurrency[expected_sig], 12)
        self.assertEqual(trans_ctx.group_starts[expected_sig], 10)
        self.assertEqual(clean_ctx.group_concurrency[expected_sig], 12)
        self.assertEqual(clean_ctx.group_starts[expected_sig], 10)
        # Snapshot must never expose the raw sub_account_id.
        self.assertNotIn("acct_alice", repr(trans_ctx.model_snapshot))

        registry = TaskResourceRegistry()
        r1 = registry.reserve_task(
            owner_key="excel-1",
            owner_label="Excel",
            task_type="excel",
            group_capacities=trans_ctx.group_concurrency,
            group_starts=trans_ctx.group_starts,
        )
        r2 = registry.reserve_task(
            owner_key="clean-1",
            owner_label="TM Clean",
            task_type="tm_clean",
            group_capacities=clean_ctx.group_concurrency,
            group_starts=clean_ctx.group_starts,
        )
        assert r1.lease is not None and r2.lease is not None
        s1 = r1.lease.scheduler_for(expected_sig)
        s2 = r2.lease.scheduler_for(expected_sig)
        assert s1 is not None and s2 is not None
        # Shared pool starts smoothly at 10 (not 12+12=24, not cloud auto 20).
        self.assertEqual(s1.snapshot().capacity, 10)
        self.assertEqual(s2.snapshot().capacity, 10)
        self.assertEqual(s1.snapshot().initial_capacity, 12)
        # 429 on one task reduces the shared pool for both roles.
        decision = s1.register_concurrency_limit_hit(None)
        self.assertEqual(decision.action, API_CONCURRENCY_ACTION_REDUCED)
        self.assertEqual(s2.snapshot().capacity, decision.current_capacity)
        r1.lease.release()
        r2.lease.release()

    def test_cleaner_following_translation_subscription_shares_pool(self) -> None:
        settings = _sub_settings(
            sub_provider="codex",
            sub_account_id="acct_shared",
            sub_max_concurrency=15,
        )
        cleaner_primary_id = settings.cleaner_model_role.connections[0].id
        update_role_connection(
            settings,
            ROLE_CLEANER,
            cleaner_primary_id,
            connection_mode="follow",
            source_role=ROLE_TRANSLATION,
            model="gpt-5.4-mini",
        )
        trans_cfg = resolve_effective_model_config(settings, ROLE_TRANSLATION)
        clean_cfg = resolve_effective_model_config(settings, ROLE_CLEANER)
        self.assertEqual(
            api_group_signature_from_config(trans_cfg),
            ("subscription", "codex", "acct_shared", ""),
        )
        self.assertEqual(
            api_group_signature_from_config(trans_cfg),
            api_group_signature_from_config(clean_cfg),
        )

    def test_two_subscription_accounts_on_same_loopback_proxy_get_separate_pools(self) -> None:
        settings = _sub_settings(
            sub_provider="codex",
            sub_account_id="acct_alice",
            sub_max_concurrency=10,
        )
        bob = add_role_connection(
            settings,
            ROLE_TRANSLATION,
            label="ChatGPT Pro Bob",
            connection_mode="subscription",
            sub_provider="codex",
            sub_account_id="acct_bob",
            sub_max_concurrency=30,
            model="gpt-5.4",
        )
        settings.spread_tasks_across_connections = True

        ctx1 = task_api_context_for_page(settings, "excel_translate")
        ctx2 = task_api_context_for_page(
            settings,
            "word_translate",
            busy_connection_ids=frozenset(ctx1.role_connection_ids.values()),
        )
        sig_alice = ("subscription", "codex", "acct_alice", "")
        sig_bob = ("subscription", "codex", "acct_bob", "")
        self.assertEqual(ctx1.role_groups[ROLE_TRANSLATION], sig_alice)
        self.assertEqual(ctx2.role_groups[ROLE_TRANSLATION], sig_bob)
        self.assertEqual(ctx2.role_connection_ids[ROLE_TRANSLATION], bob.id)
        self.assertEqual(ctx1.group_concurrency[sig_alice], 10)
        self.assertEqual(ctx1.group_starts[sig_alice], 10)
        self.assertEqual(ctx2.group_concurrency[sig_bob], 30)
        self.assertEqual(ctx2.group_starts[sig_bob], 10)

        registry = TaskResourceRegistry()
        r1 = registry.reserve_task(
            owner_key="excel-1",
            owner_label="Excel",
            task_type="excel",
            group_capacities=ctx1.group_concurrency,
            group_starts=ctx1.group_starts,
        )
        r2 = registry.reserve_task(
            owner_key="word-1",
            owner_label="Word",
            task_type="word",
            group_capacities=ctx2.group_concurrency,
            group_starts=ctx2.group_starts,
        )
        assert r1.lease is not None and r2.lease is not None
        s_alice = r1.lease.scheduler_for(sig_alice)
        s_bob = r2.lease.scheduler_for(sig_bob)
        assert s_alice is not None and s_bob is not None

        # Throttling Alice must not reduce Bob's pool.
        s_alice.register_concurrency_limit_hit(None)
        self.assertLess(s_alice.snapshot().capacity, 10)
        self.assertEqual(s_bob.snapshot().capacity, 10)
        r1.lease.release()
        r2.lease.release()

    def test_per_account_cap_and_smooth_ramp_rules(self) -> None:
        self.assertEqual(subscription_effective_concurrency(64, 10), (10, 10))
        self.assertEqual(subscription_effective_concurrency(64, 30), (30, 10))
        self.assertEqual(subscription_effective_concurrency(64, 50), (50, 10))
        self.assertEqual(subscription_effective_concurrency(6, 30), (6, 6))
        self.assertEqual(subscription_effective_concurrency(25, 30), (25, 10))
        self.assertEqual(subscription_effective_concurrency(999, 999), (50, 10))
        self.assertEqual(subscription_account_cap(None), 10)

        # Default cap 10 with Auto rate (64) -> 10 ceiling, 10 start, cloud batches preserved.
        settings = _sub_settings(sub_max_concurrency=10)
        rate = resolve_surface_rate(settings, "excel")
        self.assertEqual(rate.mode, "subscription")
        self.assertEqual(rate.concurrency, 10)
        self.assertEqual(rate.concurrency_start, 10)
        self.assertEqual(rate.initial_concurrency, 10)
        self.assertEqual((rate.batch_items, rate.batch_chars), (20, 1000))

        # High cap 50 with Auto rate -> 50 ceiling, smooth start at 10.
        settings_50 = _sub_settings(sub_max_concurrency=50)
        rate_50 = resolve_surface_rate(settings_50, "word")
        self.assertEqual(rate_50.concurrency, 50)
        self.assertEqual(rate_50.concurrency_start, 10)
        self.assertEqual(rate_50.initial_concurrency, 10)
        self.assertEqual((rate_50.batch_items, rate_50.batch_chars), (8, 1000))

        # Manual lower translation param wins: min(6, 50) = 6, start = 6.
        settings_50.rate.excel.concurrency = 6
        rate_low = resolve_surface_rate(settings_50, "excel")
        self.assertEqual((rate_low.concurrency, rate_low.concurrency_start), (6, 6))

        # Hidden OA unlock code never pushes subscription above 50.
        settings_50.engine.concurrency_unlocked = True
        settings_50.rate.excel.concurrency = 999
        rate_unlocked = resolve_surface_rate(settings_50, "excel")
        self.assertEqual((rate_unlocked.concurrency, rate_unlocked.concurrency_start), (50, 10))

        # Extension surface and task_role_rate / task_role_start stay consistent.
        ext_rate = resolve_surface_rate(settings_50, "ext:markdown")
        self.assertEqual(ext_rate.mode, "subscription")
        self.assertLessEqual(ext_rate.concurrency, 50)
        self.assertEqual(ext_rate.concurrency_start, min(10, ext_rate.concurrency))
        cfg = resolve_effective_model_config(settings_50, ROLE_TRANSLATION)
        self.assertEqual(task_role_rate(settings_50, "excel_translate", cfg), (50, 20))
        self.assertEqual(task_role_start(settings_50, "excel_translate", cfg), 10)

        # rate_overview keeps cloud mode for the Translation Parameters UI.
        overview = rate_overview(settings_50)
        self.assertEqual(overview["mode"], "cloud")

    def test_smooth_ramp_up_climbs_from_10_to_account_cap_without_cold_start_spike(self) -> None:
        settings = _sub_settings(
            sub_provider="codex",
            sub_account_id="acct_pro",
            sub_max_concurrency=30,
        )
        ctx = task_api_context_for_page(settings, "excel_translate")
        sig = ("subscription", "codex", "acct_pro", "")
        self.assertEqual(ctx.group_concurrency[sig], 30)
        self.assertEqual(ctx.group_starts[sig], 10)

        clock = [100.0]
        with patch("core.adaptive_concurrency._now", lambda: clock[0]):
            registry = TaskResourceRegistry()
            res = registry.reserve_task(
                owner_key="excel-1",
                owner_label="Excel",
                task_type="excel",
                group_capacities=ctx.group_concurrency,
                group_starts=ctx.group_starts,
            )
            assert res.lease is not None
            scheduler = res.lease.scheduler_for(sig)
            assert scheduler is not None
            try:
                self.assertEqual(scheduler.snapshot().capacity, 10)
                # Saturate at 10 slots, advance quiet clock past 15s, complete 2*10 weights -> climbs smoothly.
                leases = [scheduler.acquire_lease(1) for _ in range(10)]
                for lease in leases:
                    scheduler.release(lease)
                clock[0] += 20.0
                for _ in range(20):
                    scheduler.record_success(1)
                climbed = scheduler.snapshot().capacity
                self.assertGreater(climbed, 10)
                self.assertLess(climbed, 30)
            finally:
                res.lease.release()


class ThreeWayErrorClassifierTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        clear_subscription_account_health()

    def tearDown(self) -> None:
        clear_subscription_account_health()
        super().tearDown()

    def test_short_rate_limit_signals_and_subscription_retry_after_cap(self) -> None:
        cases = [
            _http_error(429, headers={"Retry-After": "45"}, body={"error": {"code": "rate_limit_exceeded"}}),
            _http_error(429, body={"error": {"code": "1302", "message": "速率限制"}}),
            _http_error(429, body={"error": {"code": "1305", "message": "平台过载"}}),
            _http_error(429, body={"base_resp": {"status_code": 2046, "status_msg": "rate limit"}}),
            _http_error(429, body={"error": {"message": "Quota exceeded for quota metric 'requests per minute'"}}),
        ]
        for exc in cases:
            with self.subTest(exc=str(exc.response.text)):
                result = classify_upstream_error(exc, subscription=True)
                self.assertEqual(result.kind, ERROR_CLASS_SHORT_RATE_LIMIT)
                self.assertTrue(is_api_concurrency_limit_error(exc, subscription=True))

        # Retry-After cap: 30s for cloud, 90s for subscription.
        exc_60 = _http_error(429, headers={"Retry-After": "60"}, body="Too Many Requests")
        self.assertEqual(extract_retry_after(exc_60), UPSTREAM_RETRY_AFTER_MAX_SECONDS)
        self.assertEqual(extract_retry_after(exc_60, subscription=True), 60.0)
        exc_120 = _http_error(429, headers={"Retry-After": "120"}, body="Too Many Requests")
        self.assertEqual(
            extract_retry_after(exc_120, subscription=True),
            SUBSCRIPTION_RETRY_AFTER_MAX_SECONDS,
        )

        slept: list[float] = []
        with patch("core.api_concurrency_control._interruptible_sleep", lambda d, _s: slept.append(d)):
            waited = wait_for_upstream_retry_after(exc_60, subscription=True)
        self.assertEqual(waited, 60.0)
        self.assertEqual(slept, [60.0])

    def test_subscription_short_429_reduces_concurrency_and_respects_extended_grace(self) -> None:
        registry = TaskResourceRegistry()
        sig = ("subscription", "codex", "acct_alice", "")
        res = registry.reserve_task(
            owner_key="excel-1",
            owner_label="Excel",
            task_type="excel",
            group_capacities={sig: 10},
            group_starts={sig: 10},
        )
        assert res.lease is not None
        scheduler = res.lease.scheduler_for(sig)
        assert scheduler is not None
        try:
            exc = _http_error(429, headers={"Retry-After": "45"}, body={"error": {"code": "rate_limit_exceeded"}})
            decision = handle_api_concurrency_limit(
                exc,
                scheduler=scheduler,
                request_generation=None,
                context_label="Excel",
            )
            self.assertIsNotNone(decision)
            assert decision is not None
            self.assertEqual(decision.action, API_CONCURRENCY_ACTION_REDUCED)
            self.assertEqual(decision.current_capacity, 7)
            health = get_subscription_account_health("codex", "acct_alice")
            self.assertEqual(health.state, SUBSCRIPTION_ACCOUNT_RATE_LIMITED)
            self.assertFalse(health.is_unavailable())

            # Walk down to floor (1) and verify 45s Retry-After + 180s grace window apply.
            while scheduler.snapshot().capacity > 1:
                scheduler.register_concurrency_limit_hit(None)
            reset_minimum_capacity_watch(scheduler)
            delays: list[float] = []
            clock = [1000.0]
            with patch("core.api_concurrency_control.time.monotonic", lambda: clock[0]), \
                 patch("core.api_concurrency_control.MINIMUM_CAPACITY_BASE_DELAY", 0.01), \
                 patch("core.api_concurrency_control.MINIMUM_CAPACITY_MAX_DELAY", 0.01), \
                 patch("core.api_concurrency_control._interruptible_sleep", lambda d, _s: delays.append(d)):
                handle_api_concurrency_limit(
                    exc, scheduler=scheduler, request_generation=None, context_label="Excel"
                )
                # At 150s (> cloud 120s grace, < subscription 180s grace) it still retries.
                clock[0] += 75.0
                handle_api_concurrency_limit(
                    exc, scheduler=scheduler, request_generation=None, context_label="Excel"
                )
                clock[0] += 75.0
                retry_decision = handle_api_concurrency_limit(
                    exc, scheduler=scheduler, request_generation=None, context_label="Excel"
                )
                self.assertIsNotNone(retry_decision)
                # Past 180s subscription grace it escalates.
                clock[0] += 40.0
                with self.assertRaises(ApiKeyTemporarilyUnavailableError):
                    handle_api_concurrency_limit(
                        exc, scheduler=scheduler, request_generation=None, context_label="Excel"
                    )
            self.assertGreaterEqual(delays[0], 45.0)
        finally:
            res.lease.release()

    def test_period_quota_exhausted_signals_and_reset_time_extraction(self) -> None:
        now = 1_800_000_000.0
        future_iso = datetime.fromtimestamp(now + 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        cases = [
            _http_error(429, body={"error": {"code": "usage_limit_reached", "reset_at": future_iso}}),
            _http_error(429, body={"recovery_stage": "quota_blocked", "cooldown_until": future_iso}),
            _http_error(403, body={"error": {"code": "insufficient_quota", "cooldown_until": now + 1800}}),
            _http_error(429, headers={"Retry-After": "7200"}, body="Too Many Requests"),
        ]
        for exc in cases:
            with self.subTest(text=exc.response.text or exc.response.headers):
                result = classify_upstream_error(exc, subscription=True, now=now)
                self.assertEqual(result.kind, ERROR_CLASS_PERIOD_QUOTA_EXHAUSTED)
                self.assertIsNotNone(result.reset_at)
                self.assertFalse(is_api_concurrency_limit_error(exc, subscription=True))

                rejected = credential_rejection(exc, subscription=True)
                self.assertIsInstance(rejected, SubscriptionQuotaExhaustedError)
                assert rejected is not None
                self.assertIn("周期额度已用尽", str(rejected))
                self.assertNotIn("API 密钥余额不足", str(rejected))

    def test_auth_invalid_signals_mark_relogin_required(self) -> None:
        cases = [
            _http_error(401, body={"error": "invalid_grant"}),
            _http_error(401, body={"requires_sign_in": True}),
            RuntimeError("OAuth refresh_token_expired: requires_sign_in=true"),
        ]
        for exc in cases:
            with self.subTest(exc=str(exc)):
                result = classify_upstream_error(exc, subscription=True)
                self.assertEqual(result.kind, ERROR_CLASS_AUTH_INVALID)
                self.assertTrue(result.requires_sign_in)
                self.assertFalse(is_api_concurrency_limit_error(exc, subscription=True))
                rejected = credential_rejection(exc, subscription=True)
                self.assertIsInstance(rejected, SubscriptionAuthInvalidError)
                assert rejected is not None
                self.assertIn("重新登录", str(rejected))

    def test_cloud_error_classification_remains_compatible(self) -> None:
        self.assertEqual(
            classify_upstream_error(RuntimeError("model not found")).kind,
            ERROR_CLASS_NONE,
        )
        cloud_401 = _http_error(401, body="Unauthorized")
        rejected = credential_rejection(cloud_401)
        self.assertIsInstance(rejected, ApiCredentialRejectedError)
        self.assertNotIsInstance(rejected, SubscriptionAuthInvalidError)
        self.assertIn("API 密钥", str(rejected))

        # Non-subscription scheduler leaves non-limit errors alone.
        scheduler = WeightedApiScheduler(1)
        self.assertIsNone(
            handle_api_concurrency_limit(
                cloud_401,
                scheduler=scheduler,
                request_generation=None,
                context_label="Excel",
            )
        )


class SubscriptionFailoverAndCooldownTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        clear_subscription_account_health()

    def tearDown(self) -> None:
        clear_subscription_account_health()
        super().tearDown()

    def test_period_quota_cools_down_account_and_fails_over_to_backup_api_key(self) -> None:
        sub_alice = _sub_conn("ChatGPT Alice", sub_provider="codex", sub_account_id="acct_alice")
        backup_api = _cloud_conn("OpenAI API Backup")
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        quota_exc = _http_error(
            429,
            body={"error": {"code": "usage_limit_reached", "reset_at": future_iso}},
        )

        class _Stub(TranslationEngine):
            def __init__(self, label: str, exc: Exception | None = None) -> None:
                self._label = label
                self._exc = exc
                self.calls = 0

            @property
            def engine_name(self) -> str:
                return f"stub/{self._label}"

            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                self.calls += 1
                if self._exc is not None:
                    raise self._exc
                return {text: f"{self._label}:{text}" for text in texts}

        engines = {
            sub_alice.id: _Stub("sub_alice", quota_exc),
            backup_api.id: _Stub("backup_api"),
        }
        switches: list[tuple[str, str, str]] = []
        failover = FailoverTranslationEngine(
            build_engine_for=lambda conn: engines[conn.id],
            candidates=[sub_alice, backup_api],
            on_switch=lambda old, new, kind, _err: switches.append((old.label, new.label, kind)),
        )

        self.assertEqual(
            failover.translate_batch(["hello"], "en", "prompt"),
            {"hello": "backup_api:hello"},
        )
        self.assertEqual(switches, [("ChatGPT Alice", "OpenAI API Backup", FAILURE_QUOTA)])
        self.assertEqual(failover.current_connection.id, backup_api.id)
        self.assertEqual(engines[sub_alice.id].calls, 1)

        # Account is now cooling down in the health registry.
        health = get_subscription_account_health("codex", "acct_alice")
        self.assertEqual(health.state, SUBSCRIPTION_ACCOUNT_COOLING_DOWN)
        self.assertTrue(health.is_cooling_down())
        self.assertIsNotNone(health.reset_at)

        # A subsequent task allocation skips the cooling-down subscription account.
        allocation = allocate_connection([sub_alice, backup_api], spread=False)
        self.assertEqual(allocation.connection.id, backup_api.id)

        # After cooldown expires, the account automatically becomes healthy and selectable again.
        assert health.reset_at is not None
        after_reset = health.reset_at + 1.0
        self.assertEqual(
            get_subscription_account_health("codex", "acct_alice", now=after_reset).state,
            SUBSCRIPTION_ACCOUNT_HEALTHY,
        )
        re_alloc = allocate_connection([sub_alice, backup_api], spread=False, now=after_reset)
        self.assertEqual(re_alloc.connection.id, sub_alice.id)

    def test_auth_invalid_marks_relogin_required_and_causes_no_retry_storm(self) -> None:
        auth_exc = _http_error(401, body={"error": "invalid_grant", "requires_sign_in": True})
        calls = [0]

        class _InvalidAuthEngine(TranslationEngine):
            @property
            def engine_name(self) -> str:
                return "subscription/codex"

            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                calls[0] += 1
                raise auth_exc

        registry = TaskResourceRegistry()
        sig = ("subscription", "codex", "acct_alice", "")
        res = registry.reserve_task(
            owner_key="excel-1",
            owner_label="Excel",
            task_type="excel",
            group_capacities={sig: 10},
            group_starts={sig: 10},
        )
        assert res.lease is not None
        scheduler = res.lease.scheduler_for(sig)
        assert scheduler is not None
        try:
            with self.assertRaises(SubscriptionAuthInvalidError):
                translate_texts(
                    ["a", "b", "c", "d"],
                    _InvalidAuthEngine(),
                    "en",
                    "prompt",
                    batch_size=4,
                    concurrency=4,
                    api_scheduler=scheduler,
                    stats=TranslationBatchRunStats(),
                )
            # Single request, immediately halted — zero retry storm or batch bisection.
            self.assertEqual(calls[0], 1)
            health = get_subscription_account_health("codex", "acct_alice")
            self.assertEqual(health.state, SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED)
            self.assertTrue(health.is_unavailable())
        finally:
            res.lease.release()

        # Re-login clears the state explicitly.
        mark_subscription_account_healthy("codex", "acct_alice")
        self.assertEqual(
            get_subscription_account_health("codex", "acct_alice").state,
            SUBSCRIPTION_ACCOUNT_HEALTHY,
        )

    def test_period_quota_without_backup_stops_cleanly_with_no_retry_storm(self) -> None:
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
        quota_exc = _http_error(
            429,
            body={"recovery_stage": "quota_blocked", "cooldown_until": future_iso},
        )
        calls = [0]

        class _QuotaExhaustedEngine(TranslationEngine):
            @property
            def engine_name(self) -> str:
                return "subscription/codex"

            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                calls[0] += 1
                raise quota_exc

        registry = TaskResourceRegistry()
        sig = ("subscription", "codex", "acct_quota", "")
        res = registry.reserve_task(
            owner_key="excel-1",
            owner_label="Excel",
            task_type="excel",
            group_capacities={sig: 10},
            group_starts={sig: 10},
        )
        assert res.lease is not None
        scheduler = res.lease.scheduler_for(sig)
        assert scheduler is not None
        try:
            with self.assertRaises(SubscriptionQuotaExhaustedError) as caught:
                translate_texts(
                    ["a", "b", "c", "d"],
                    _QuotaExhaustedEngine(),
                    "en",
                    "prompt",
                    batch_size=4,
                    concurrency=4,
                    api_scheduler=scheduler,
                    stats=TranslationBatchRunStats(),
                )
            self.assertEqual(calls[0], 1)
            self.assertIn("周期额度已用尽", str(caught.exception))
            self.assertIsNotNone(caught.exception.reset_at)
            health = get_subscription_account_health("codex", "acct_quota")
            self.assertEqual(health.state, SUBSCRIPTION_ACCOUNT_COOLING_DOWN)
        finally:
            res.lease.release()

    def test_auth_invalid_fails_over_to_backup_without_retrying_failed_account(self) -> None:
        sub_alice = _sub_conn("ChatGPT Alice", sub_provider="codex", sub_account_id="acct_alice")
        backup_api = _cloud_conn("OpenAI API Backup")
        auth_exc = _http_error(401, body={"requires_sign_in": True})

        class _Stub(TranslationEngine):
            def __init__(self, label: str, exc: Exception | None = None) -> None:
                self._label = label
                self._exc = exc
                self.calls = 0

            @property
            def engine_name(self) -> str:
                return f"stub/{self._label}"

            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                self.calls += 1
                if self._exc is not None:
                    raise self._exc
                return {text: f"{self._label}:{text}" for text in texts}

        engines = {
            sub_alice.id: _Stub("sub_alice", auth_exc),
            backup_api.id: _Stub("backup_api"),
        }
        switches: list[tuple[str, str, str]] = []
        failover = FailoverTranslationEngine(
            build_engine_for=lambda conn: engines[conn.id],
            candidates=[sub_alice, backup_api],
            on_switch=lambda old, new, kind, _err: switches.append((old.label, new.label, kind)),
        )
        self.assertEqual(
            failover.translate_batch(["hello"], "en", "prompt"),
            {"hello": "backup_api:hello"},
        )
        self.assertEqual(switches, [("ChatGPT Alice", "OpenAI API Backup", FAILURE_AUTH_INVALID)])
        self.assertEqual(engines[sub_alice.id].calls, 1)
        self.assertEqual(
            get_subscription_account_health("codex", "acct_alice").state,
            SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED,
        )

    def test_short_429_does_not_fail_over_subscription_connection(self) -> None:
        sub_alice = _sub_conn("ChatGPT Alice", sub_provider="codex", sub_account_id="acct_alice")
        backup_api = _cloud_conn("OpenAI API Backup")
        short_429 = _http_error(429, headers={"Retry-After": "10"}, body={"error": {"code": "rate_limit_exceeded"}})
        self.assertEqual(classify_connection_failure(short_429, connection=sub_alice), FAILURE_TRANSIENT)
        self.assertFalse(should_switch_connection(FAILURE_TRANSIENT))
        self.assertTrue(should_switch_connection(FAILURE_QUOTA))
        self.assertTrue(should_switch_connection(FAILURE_AUTH_INVALID))
        self.assertTrue(should_switch_connection(FAILURE_CREDENTIAL))
        self.assertTrue(should_switch_connection(FAILURE_ENDPOINT))

        record_subscription_account_failure(sub_alice, short_429)
        self.assertEqual(
            get_subscription_account_health("codex", "acct_alice").state,
            SUBSCRIPTION_ACCOUNT_RATE_LIMITED,
        )
        # A subsequent success clears transient rate-limit status.
        record_subscription_account_success(sub_alice)
        self.assertEqual(
            get_subscription_account_health("codex", "acct_alice").state,
            SUBSCRIPTION_ACCOUNT_HEALTHY,
        )

        # Sibling success must NOT wipe an active cooling_down or sign_in_required state.
        mark_subscription_account_cooling_down("codex", "acct_alice", cooldown_seconds=1800)
        record_subscription_account_success(sub_alice)
        self.assertEqual(
            get_subscription_account_health("codex", "acct_alice").state,
            SUBSCRIPTION_ACCOUNT_COOLING_DOWN,
        )
        mark_subscription_account_sign_in_required("codex", "acct_alice")
        record_subscription_account_success(sub_alice)
        self.assertEqual(
            get_subscription_account_health("codex", "acct_alice").state,
            SUBSCRIPTION_ACCOUNT_SIGN_IN_REQUIRED,
        )
        self.assertEqual(backup_api.connection_mode, "cloud")

    def test_failover_candidates_skip_duplicate_account_but_keep_other_account_and_api_key(
        self,
    ) -> None:
        alice_1 = _sub_conn("Alice GPT-5.4", sub_provider="codex", sub_account_id="acct_alice", model="gpt-5.4")
        alice_2 = _sub_conn("Alice Mini", sub_provider="codex", sub_account_id="acct_alice", model="gpt-5.4-mini")
        bob = _sub_conn("Bob GPT-5.4", sub_provider="codex", sub_account_id="acct_bob", model="gpt-5.4")
        claude = _sub_conn("Claude Pro", sub_provider="claude", sub_account_id="acct_claude", model="claude-sonnet")
        backup_api = _cloud_conn("OpenAI API Backup")

        # Quota failure on Alice skips both Alice entries, keeps Bob, Claude, and API backup.
        remaining_quota = failover_candidates(
            [alice_1, alice_2, bob, claude, backup_api],
            failed_connection_id=alice_1.id,
            failure_kind=FAILURE_QUOTA,
        )
        self.assertEqual([c.label for c in remaining_quota], ["Bob GPT-5.4", "Claude Pro", "OpenAI API Backup"])

        # Endpoint outage on codex skips all codex subscription entries, keeps Claude and OpenAI API backup.
        self.assertEqual(endpoint_identity(alice_1), "subscription:codex")
        self.assertEqual(endpoint_identity(claude), "subscription:claude")
        self.assertEqual(endpoint_identity(backup_api), "https://api.openai.com/v1")
        remaining_endpoint = failover_candidates(
            [alice_1, bob, claude, backup_api],
            failed_connection_id=alice_1.id,
            failure_kind=FAILURE_ENDPOINT,
        )
        self.assertEqual([c.label for c in remaining_endpoint], ["Claude Pro", "OpenAI API Backup"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
