"""断网等待：多久试一次、等多久算完、睡眠不算、证书只短试；时钟是假的，不真等。"""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from core import image_generation
from core.network_wait import (
    FAULT_CERTIFICATE,
    FAULT_DROPPED,
    FAULT_UNSENT,
    GAVE_UP,
    LEFT,
    READY,
    ImageDownloadError,
    NetworkGate,
    network_fault,
)


class _World:
    """A clock that only moves when the gate sleeps, and a network that is down until ``up_at``."""

    def __init__(self, up_at: float = float("inf"), kind: str = FAULT_UNSENT) -> None:
        self.now = 1000.0
        self.up_at = 1000.0 + up_at
        self.kind = kind
        self.probes: list[float] = []
        self.changes: list[bool] = []
        self.sleep_at: dict[float, float] = {}  # laptop sleep: at this moment, for this long
        self.gate = NetworkGate(self._probe, self.changes.append, clock=lambda: self.now, sleep=self._sleep)

    def _probe(self) -> str:
        self.probes.append(self.now - 1000.0)
        return "" if self.now >= self.up_at else self.kind

    def _sleep(self, seconds: float) -> None:
        self.now += seconds
        for moment, length in list(self.sleep_at.items()):
            if self.now >= 1000.0 + moment:
                del self.sleep_at[moment]
                self.now += length


def test_waits_longer_each_time_and_continues_when_the_network_is_back():
    world = _World(up_at=100)
    world.gate.report(FAULT_UNSENT)
    assert world.gate.wait(lambda: False) == READY
    assert world.probes == [5, 15, 35, 75, 135]
    assert world.changes == [True, False]


def test_gives_up_after_thirty_minutes_and_starts_anew_when_resumed():
    world = _World()
    world.gate.report(FAULT_UNSENT)
    assert world.gate.wait(lambda: False) == GAVE_UP
    assert world.now - 1000 == pytest.approx(1800, abs=1)
    world.gate.reset()
    assert world.gate.wait(lambda: False) == READY
    world.gate.report(FAULT_UNSENT)
    started = world.now
    assert world.gate.wait(lambda: False) == GAVE_UP
    assert world.now - started == pytest.approx(1800, abs=1)


def test_sleep_does_not_count_and_waking_tries_at_once():
    world = _World()
    world.sleep_at = {100: 8 * 3600}
    world.gate.report(FAULT_UNSENT)
    assert world.gate.wait(lambda: False) == GAVE_UP
    woke = 100 + 8 * 3600
    assert min(moment for moment in world.probes if moment > 100) == pytest.approx(woke, abs=1)
    assert world.now - 1000 == pytest.approx(1800 + 8 * 3600, abs=2)


def test_a_bad_certificate_is_only_tried_briefly():
    world = _World(kind=FAULT_CERTIFICATE)
    world.gate.report(FAULT_CERTIFICATE)
    assert world.gate.wait(lambda: False) == GAVE_UP
    assert world.now - 1000 <= 61 and world.gate.kind == FAULT_CERTIFICATE


def test_a_line_that_opens_but_never_answers_still_adds_up():
    """The probe gets through, the real request does not: that must not go on for ever."""
    world = _World(up_at=0)
    outcomes = []
    for _ in range(200):
        world.gate.report(FAULT_UNSENT)
        outcomes.append(world.gate.wait(lambda: False))
        if outcomes[-1] == GAVE_UP:
            break
    assert outcomes[-1] == GAVE_UP and len(outcomes) < 60
    world.gate.connected()
    world.gate.report(FAULT_UNSENT)
    assert world.gate.wait(lambda: False) == READY


def test_stop_or_pause_ends_the_wait():
    world = _World()
    world.gate.report(FAULT_UNSENT)
    assert world.gate.wait(lambda: world.now > 1003) == LEFT


@pytest.mark.parametrize("error, kind", [
    (httpx.ConnectError("[Errno 8] nodename nor servname provided"), FAULT_UNSENT),
    (httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred"), FAULT_UNSENT),
    (httpx.ConnectTimeout("timed out"), FAULT_UNSENT),
    (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate has expired"), FAULT_CERTIFICATE),
    (httpx.RemoteProtocolError("Server disconnected without sending a response."), FAULT_DROPPED),
    (httpx.ReadError("connection reset"), FAULT_DROPPED),
    (ImageDownloadError("made-up"), FAULT_DROPPED),
    (httpx.ReadTimeout("slow model"), ""),
    (httpx.ProxyError("407 Proxy Authentication Required"), ""),
    (RuntimeError("503"), ""),
])
def test_only_network_faults_make_the_task_wait(error, kind):
    assert network_fault(error) == kind


def _pictures(answer):
    return patch.object(image_generation.system_proxy, "http_client",
                        lambda **_: httpx.Client(transport=httpx.MockTransport(answer)))


def test_a_broken_download_is_fetched_again_and_never_generated_again():
    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) < 3:
            raise httpx.ReadError("reset")
        return httpx.Response(200, content=b"picture")

    with patch.object(image_generation.time, "sleep"), _pictures(answer):
        assert image_generation._download("https://images.example/a.png") == b"picture"
        assert calls == ["/a.png"] * 3

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with patch.object(image_generation.time, "sleep") as slept, \
            _pictures(broken):
        with pytest.raises(ImageDownloadError):
            image_generation._download("https://images.example/a.png")
        assert slept.call_count == len(image_generation.DOWNLOAD_RETRY_DELAYS)
