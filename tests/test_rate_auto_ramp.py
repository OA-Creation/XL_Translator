"""The 「自动」 rate preset: no fixed value, climbs from a start to a ceiling.

maple 2026-12-13, after Lantern's ``src-tauri/src/ai/rate_limit.rs``: cloud
text starts at 20 and climbs to at most 64; image-model requests run in their
own lanes inside the pool (reviewing page images at most 32, generating pages 16,
at most 32 page workers in all); local models stay at a fixed 3.  One pool
per upstream: the same Base URL and key share one budget, image requests
have sub-limits inside it.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import core.adaptive_concurrency as ac
from core.adaptive_concurrency import AdaptiveConcurrency, forget_stable_levels
from core.api_scheduler import (
    API_CONCURRENCY_ACTION_REDUCED,
    ApiSchedulerAcquireCancelled,
    WeightedApiScheduler,
)
from core.model_roles import ROLE_CLEANER, ROLE_IMAGE, ROLE_PDF_REVIEW, ROLE_TRANSLATION
from core.model_api_identity import (
    api_group_signature_from_config,
    task_api_context_for_page,
    upstream_url_key,
)
from core.rate_lanes import (
    LANE_IMAGE_ALL,
    LANE_IMAGE_GEN,
    LANE_TEXT,
    LANE_VISION,
    role_lane,
)
from core.surface_rate import (
    rate_overview,
    resolve_pdf_page_concurrency,
    resolve_pdf_page_concurrency_start,
    resolve_pdf_page_workers,
    resolve_pdf_review_concurrency,
    resolve_pdf_review_concurrency_start,
    resolve_surface_rate,
)
from core.task_resources import TaskResourceRegistry
from settings import AppSettings, set_cloud_provider_config

CONNECTION = ("openai", "relay.example", "key-a")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(ac, "_now", fake)
    forget_stable_levels()
    yield fake
    forget_stable_levels()


def _busy_round(scheduler) -> None:
    """Fill every slot at once, then finish them all (a fully used level)."""
    capacity = scheduler.capacity
    leases = [scheduler.acquire_lease(1) for _ in range(capacity)]
    for lease in leases:
        scheduler.release(lease)
        scheduler.record_success(lease)
    # Twice the level must finish before a raise (same rule as recovery).
    leases = [scheduler.acquire_lease(1) for _ in range(capacity)]
    for lease in leases:
        scheduler.release(lease)
        scheduler.record_success(lease)


def _idle_round(scheduler, count: int) -> None:
    """Requests one after another: the level is never full."""
    for _ in range(count):
        with scheduler.slot(1):
            pass


def _cloud_settings() -> AppSettings:
    settings = AppSettings()
    settings.engine.mode = "cloud"
    settings.engine.cloud_provider = "custom_openai"
    set_cloud_provider_config(
        settings.engine,
        "custom_openai",
        cloud_model="ramp-model",
        cloud_base_url="https://ramp.example/v1",
    )
    return settings


# -- the defaults ---------------------------------------------------------------


def test_auto_text_starts_at_twenty_and_may_reach_sixty_four() -> None:
    rate = resolve_surface_rate(_cloud_settings(), "excel")
    assert (rate.concurrency_start, rate.concurrency) == (20, 64)


def test_a_typed_value_is_still_a_fixed_value() -> None:
    settings = _cloud_settings()
    settings.rate.excel.concurrency = 12
    rate = resolve_surface_rate(settings, "excel")
    assert (rate.concurrency_start, rate.concurrency) == (None, 12)


def test_image_lanes_climb_slower_and_stop_lower() -> None:
    settings = _cloud_settings()
    assert (
        resolve_pdf_page_concurrency_start(settings, mode="cloud"),
        resolve_pdf_page_concurrency(settings, mode="cloud"),
    ) == (10, 16)
    assert (
        resolve_pdf_review_concurrency_start(settings, mode="cloud"),
        resolve_pdf_review_concurrency(settings, mode="cloud"),
    ) == (10, 32)


def test_page_workers_cover_generation_and_review_but_stay_at_thirty_two() -> None:
    settings = _cloud_settings()
    settings.pdf.review_enabled = True
    page = resolve_pdf_page_concurrency(settings, mode="cloud")
    review = resolve_pdf_review_concurrency(settings, mode="cloud")
    assert resolve_pdf_page_workers(settings, page, review_concurrency=review) == 32
    assert resolve_pdf_page_workers(settings, page) == 16
    settings.pdf.review_enabled = False
    assert resolve_pdf_page_workers(settings, page, review_concurrency=review) == 16
    settings.pdf.review_enabled = True
    settings.pdf.page_generation_concurrency = 6
    assert resolve_pdf_page_workers(settings, 6, review_concurrency=review) == 6


def test_the_overview_tells_the_settings_page_the_auto_range() -> None:
    overview = rate_overview(_cloud_settings())
    assert overview["surfaces"]["excel"]["auto"] == {"concurrency": [20, 64]}
    pdf_image = overview["surfaces"]["pdf_image"]["auto"]
    assert pdf_image == {
        "page_generation_concurrency": [10, 16],
        "review_concurrency": [10, 32],
    }


def test_local_models_stay_at_a_fixed_three() -> None:
    settings = AppSettings()
    settings.engine.mode = "local"
    rate = resolve_surface_rate(settings, "excel")
    assert (rate.concurrency_start, rate.concurrency) == (None, 3)
    assert resolve_pdf_review_concurrency_start(settings, mode="local") is None
    overview = rate_overview(settings)
    assert overview["surfaces"]["excel"]["auto"] is None
    # 生图只走云端，所以生图那一道仍是自动档；看图审核跟着本地模型走固定值。
    assert "review_concurrency" not in (overview["surfaces"]["pdf_image"]["auto"] or {})


# -- one pool per upstream (same URL + same key) -------------------------------


def _config(
    base_url: str,
    key: str,
    *,
    provider: str = "custom_openai",
    role: str = ROLE_TRANSLATION,
):
    return SimpleNamespace(
        mode="cloud", provider=provider, base_url=base_url, api_key=key, role=role
    )


def test_same_url_and_key_is_one_pool_whatever_the_provider_type() -> None:
    a = api_group_signature_from_config(_config("https://relay.example/v1", "sk-a"))
    b = api_group_signature_from_config(
        _config("https://relay.example/v1", "sk-a", provider="openai_compatible")
    )
    assert a == b


def test_url_spelling_does_not_split_a_pool() -> None:
    base = api_group_signature_from_config(_config("https://relay.example/v1", "sk-a"))
    for spelling in (
        "https://relay.example/v1/",
        "HTTPS://Relay.Example/v1",
        "https://relay.example/v1/chat/completions",
        "https://relay.example",
    ):
        assert api_group_signature_from_config(_config(spelling, "sk-a")) == base, (
            spelling
        )


def test_another_url_or_key_is_another_pool() -> None:
    base = api_group_signature_from_config(_config("https://relay.example/v1", "sk-a"))
    assert (
        api_group_signature_from_config(_config("https://relay.example/v1", "sk-b"))
        != base
    )
    assert (
        api_group_signature_from_config(_config("https://other.example/v1", "sk-a"))
        != base
    )


def test_the_pool_identity_holds_no_key() -> None:
    signature = api_group_signature_from_config(
        _config("https://relay.example/v1", "sk-secret-123")
    )
    assert "sk-secret-123" not in repr(signature)


def test_upstream_url_key_keeps_the_path_of_a_relay() -> None:
    assert (
        upstream_url_key("https://relay.example/openai/v1/")
        == "https://relay.example/openai/v1"
    )
    assert upstream_url_key("") == ""


def test_text_and_image_roles_get_their_lanes() -> None:
    assert role_lane(ROLE_TRANSLATION) == LANE_TEXT
    assert role_lane(ROLE_CLEANER) == LANE_TEXT
    assert role_lane(ROLE_PDF_REVIEW) == LANE_VISION
    assert role_lane(ROLE_IMAGE) == LANE_IMAGE_GEN


def test_a_pdf_task_on_one_relay_shares_one_pool_with_image_sub_limits() -> None:
    settings = _cloud_settings()
    settings.pdf.translation_route = "image"
    settings.pdf.review_enabled = True
    for role_settings, model in (
        (settings.image_model_role, "image-model"),
        (settings.pdf_review_model_role, "review-model"),
    ):
        role_settings.source_role = "independent"
        role_settings.cloud_provider = "custom_openai"
        set_cloud_provider_config(
            role_settings,
            "custom_openai",
            cloud_model=model,
            cloud_base_url="https://ramp.example/v1",
        )
    with patch("core.model_roles.get_key", return_value="sk-shared"):
        context = task_api_context_for_page(settings, "pdf_translate")
    groups = set(context.role_groups.values())
    assert len(groups) == 1
    group = groups.pop()
    assert context.group_concurrency[group] <= 64
    assert context.group_starts[group] == min(20, context.group_concurrency[group])
    caps = context.group_lane_caps[group]
    assert caps[LANE_IMAGE_GEN] == 16
    assert caps[LANE_VISION] == 32
    assert caps[LANE_IMAGE_ALL] == 32


def test_text_auto_pool_is_twenty_to_sixty_four() -> None:
    with patch("core.model_roles.get_key", return_value="sk-shared"):
        context = task_api_context_for_page(_cloud_settings(), "excel_translate")
    (group,) = set(context.role_groups.values())
    assert (context.group_starts[group], context.group_concurrency[group]) == (20, 64)
    assert group not in context.group_lane_caps


def _pool(clock: FakeClock, lane_caps=None):
    registry = TaskResourceRegistry()
    attempt = registry.reserve_task(
        owner_key="pdf-1",
        owner_label="pdf-1",
        task_type="pdf",
        group_capacities={CONNECTION: 64},
        group_starts={CONNECTION: 64},
        group_lane_caps={CONNECTION: lane_caps or {}},
    )
    assert attempt.lease is not None
    base = attempt.lease.scheduler_for(CONNECTION)
    assert base is not None
    return attempt.lease, base


def test_image_generation_stops_at_its_sub_limit_and_text_still_gets_in(
    clock: FakeClock,
) -> None:
    lease, base = _pool(
        clock, {LANE_IMAGE_GEN: 16, LANE_VISION: 32, LANE_IMAGE_ALL: 32}
    )
    gen = base.for_lane(LANE_IMAGE_GEN)
    vision = base.for_lane(LANE_VISION)
    text = base.for_lane(LANE_TEXT)
    gen_leases = [gen.acquire_lease(1) for _ in range(16)]
    with pytest.raises(ApiSchedulerAcquireCancelled):
        gen.acquire_lease(1, should_stop=lambda: True)
    vision_leases = [vision.acquire_lease(1) for _ in range(16)]
    # Vision + generation together are at 32: no more image requests.
    with pytest.raises(ApiSchedulerAcquireCancelled):
        vision.acquire_lease(1, should_stop=lambda: True)
    # Text still has the rest of the pool.
    text_leases = [text.acquire_lease(1) for _ in range(32)]
    assert base.snapshot().active_total_weight == 64
    for item in gen_leases + vision_leases + text_leases:
        base.release(item)
    assert base.snapshot().active_total_weight == 0
    # Released by lane: generation has its 16 again.
    again = [gen.acquire_lease(1) for _ in range(16)]
    for item in again:
        gen.release(item)
    lease.release()


def test_a_limit_from_image_requests_slows_the_whole_pool(clock: FakeClock) -> None:
    lease, base = _pool(clock, {LANE_IMAGE_GEN: 16})
    gen = base.for_lane(LANE_IMAGE_GEN)
    text = base.for_lane(LANE_TEXT)
    before = text.capacity
    gen.register_concurrency_limit_hit(None)
    assert text.capacity == gen.capacity < before
    lease.release()


def test_another_task_can_go_while_the_first_waits_on_its_image_limit(
    clock: FakeClock,
) -> None:
    registry = TaskResourceRegistry()
    first = registry.reserve_task(
        owner_key="pdf-1",
        owner_label="pdf-1",
        task_type="pdf",
        group_capacities={CONNECTION: 30},
        group_lane_caps={CONNECTION: {LANE_IMAGE_GEN: 1}},
    ).lease
    second = registry.reserve_task(
        owner_key="excel-1",
        owner_label="excel-1",
        task_type="excel",
        group_capacities={CONNECTION: 30},
    ).lease
    assert first is not None and second is not None
    gen = first.scheduler_for(CONNECTION).for_lane(LANE_IMAGE_GEN)
    held = gen.acquire_lease(1)
    waiting = threading.Thread(
        target=lambda: gen.release(gen.acquire_lease(1)), daemon=True
    )
    waiting.start()
    time.sleep(0.2)  # the first task's second image request is now queued
    text = second.scheduler_for(CONNECTION)
    got = text.acquire_lease(1, should_stop=lambda: False)
    text.release(got)
    gen.release(held)
    waiting.join(timeout=5)
    assert not waiting.is_alive()
    first.release()
    second.release()


# -- the climb itself ------------------------------------------------------------


def test_climbs_from_the_start_when_every_slot_is_used(clock: FakeClock) -> None:
    scheduler = WeightedApiScheduler(64, start=20)
    assert scheduler.capacity == 20
    levels = [scheduler.capacity]
    for _ in range(20):
        clock.advance(16)
        _busy_round(scheduler)
        levels.append(scheduler.capacity)
    assert levels[:4] == [20, 25, 31, 38]
    assert levels == sorted(levels)
    # Never past the ceiling.
    assert scheduler.capacity == 64
    clock.advance(16)
    _busy_round(scheduler)
    assert scheduler.capacity == 64


def test_does_not_climb_while_slots_go_unused(clock: FakeClock) -> None:
    scheduler = WeightedApiScheduler(64, start=20)
    for _ in range(5):
        clock.advance(16)
        _idle_round(scheduler, 60)
    assert scheduler.capacity == 20


def test_a_fixed_value_starts_at_the_value(clock: FakeClock) -> None:
    scheduler = WeightedApiScheduler(30)
    assert scheduler.capacity == 30


def test_a_limit_backs_off_and_the_climb_starts_again(clock: FakeClock) -> None:
    scheduler = WeightedApiScheduler(64, start=20)
    for _ in range(3):
        clock.advance(16)
        _busy_round(scheduler)
    assert scheduler.capacity == 38
    clock.advance(31)  # past probation: an ordinary step down
    lease = scheduler.acquire_lease(1)
    scheduler.release(lease)
    decision = scheduler.register_concurrency_limit_hit(lease.generation)
    assert decision.action == API_CONCURRENCY_ACTION_REDUCED
    assert scheduler.capacity == 26  # floor(38 × 0.7)
    # Right after the limit nothing climbs, however busy.
    _busy_round(scheduler)
    assert scheduler.capacity == 26
    clock.advance(16)
    _busy_round(scheduler)
    assert scheduler.capacity == 32


def test_a_limit_right_after_a_climb_goes_back_one_step(clock: FakeClock) -> None:
    scheduler = WeightedApiScheduler(64, start=20)
    clock.advance(16)
    _busy_round(scheduler)
    assert scheduler.capacity == 25
    scheduler.register_concurrency_limit_hit(None)
    assert scheduler.capacity == 20


def test_raising_the_ceiling_does_not_jump_to_it(clock: FakeClock) -> None:
    scheduler = WeightedApiScheduler(32, start=10)
    scheduler.set_capacity(64)
    assert scheduler.capacity == 10


def test_policy_needs_the_slots_used_since_the_last_change(clock: FakeClock) -> None:
    policy = AdaptiveConcurrency(64, start=20, ramp=True)
    clock.advance(16)
    assert policy.record_success(40, 20) is None
    policy.note_saturated()
    assert policy.record_success(1, 20) == 25
    clock.advance(16)
    # The raise used up the saturation mark.
    assert policy.record_success(50, 25) is None


# -- across tasks on one connection ------------------------------------------------


def _reserve(
    registry: TaskResourceRegistry, owner: str, capacity: int, start: int | None
):
    attempt = registry.reserve_task(
        owner_key=owner,
        owner_label=owner,
        task_type=owner.split("-")[0],
        group_capacities={CONNECTION: capacity},
        group_starts={CONNECTION: start} if start is not None else None,
    )
    assert attempt.lease is not None
    scheduler = attempt.lease.scheduler_for(CONNECTION)
    assert scheduler is not None
    return attempt.lease, scheduler


def test_group_starts_low_and_climbs_to_the_ceiling(clock: FakeClock) -> None:
    registry = TaskResourceRegistry()
    lease, scheduler = _reserve(registry, "excel-1", 64, 20)
    assert scheduler.capacity == 20
    for _ in range(20):
        clock.advance(16)
        _busy_round(scheduler)
    assert scheduler.capacity == 64
    lease.release()


def test_next_task_starts_where_the_last_one_climbed_to(clock: FakeClock) -> None:
    registry = TaskResourceRegistry()
    lease, scheduler = _reserve(registry, "excel-1", 64, 20)
    for _ in range(20):
        clock.advance(16)
        _busy_round(scheduler)
    assert scheduler.capacity == 64
    lease.release()
    clock.advance(60)
    lease, scheduler = _reserve(registry, "word-1", 64, 20)
    assert scheduler.capacity == 64
    lease.release()


def test_a_second_task_joining_keeps_the_level(clock: FakeClock) -> None:
    registry = TaskResourceRegistry()
    lease_a, excel = _reserve(registry, "excel-1", 64, 20)
    clock.advance(16)
    _busy_round(excel)
    assert excel.capacity == 25
    lease_b, word = _reserve(registry, "word-1", 64, 20)
    assert excel.capacity == word.capacity == 25
    lease_a.release()
    assert word.capacity == 25
    lease_b.release()


def test_a_fixed_task_on_the_same_connection_keeps_its_old_behaviour(
    clock: FakeClock,
) -> None:
    registry = TaskResourceRegistry()
    lease, scheduler = _reserve(registry, "excel-1", 30, None)
    assert scheduler.capacity == 30
    lease.release()
