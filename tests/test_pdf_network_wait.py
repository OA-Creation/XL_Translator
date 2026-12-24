"""图像翻译的 PDF 任务断网：等恢复再接着翻，不白白用掉重试次数，也不多付钱。"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import httpx

from core import network_wait
from core.formats.pdf import pdf_network_wait
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner
from core.formats.pdf.pdf_network_wait import CERTIFICATE_PAUSED, NETWORK_PAUSED
from core.network_wait import FAULT_CERTIFICATE, FAULT_UNSENT
from core.task_runner import DoneMsg
from core.task_runner_messages import PausedMsg, StatusMsg
from tests.test_pdf_image_translation import _drain_all_messages, _png_bytes
from tests.test_pdf_running_page_actions import KEY, _finish, _GatedClient, _page, _running, _until


class _Network:
    def __init__(self, kind: str = "") -> None:
        self.kind = kind


class _Client(_GatedClient):
    """Fails like a dead line while the network is down; ``pages`` then only holds requests that got out."""

    def __init__(self, network: _Network, fail=frozenset(), gated=frozenset()) -> None:
        super().__init__(set(fail), set(gated))
        self.network = network
        self.dropped = 0
        self.tries = 0

    def generate_page(self, **kwargs):
        self.tries += 1
        if self.dropped:
            self.dropped -= 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if self.network.kind == FAULT_CERTIFICATE:
            raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] made-up")
        if self.network.kind:
            raise httpx.ConnectError("[Errno 8] nodename nor servname provided")
        return super().generate_page(**kwargs)


@contextmanager
def _task(tmp_path, client, pages, *, limit=1800.0, **options):
    """The real gate with short waits; the probe answers what the made-up network does."""
    with patch.object(network_wait, "RETRY_DELAYS", (0.05,)), patch.object(network_wait, "_TICK_SECONDS", 0.01), \
            patch.object(network_wait, "WAIT_LIMIT_SECONDS", limit), \
            patch.object(network_wait, "CERTIFICATE_LIMIT_SECONDS", 0.2), \
            patch.object(pdf_network_wait, "normalize_cloud_base_url", lambda *_: "https://model.example/v1"), \
            patch.object(pdf_network_wait, "probe", lambda _url: client.network.kind), \
            _running(tmp_path, client, pages, **options) as running:
        yield running


def _messages(runner, kind):
    return [message for message in _drain_all_messages(runner) if isinstance(message, kind)]


def test_an_outage_costs_no_page_and_no_retry(tmp_path):
    network = _Network(FAULT_UNSENT)
    client = _Client(network)
    with _task(tmp_path, client, 3) as (runner, thread):
        _until(lambda: client.tries >= 1 and runner._network and runner._network.closed)
        assert client.pages == []
        network.kind = ""
        _finish(client, thread)
        assert client.pages == [1, 2, 3]  # page_retry_attempts is 0 here: one counted fault would lose the page
        messages = _drain_all_messages(runner)
        assert any(isinstance(m, StatusMsg) and "网络断开，正在等待恢复" in m.phase_desc for m in messages)
        assert any(isinstance(m, DoneMsg) for m in messages)
        assert (runner._submitted_page_count, runner._completed_page_count) == (3, 3)


def test_a_request_that_broke_off_counts_as_an_attempt(tmp_path):
    client = _Client(_Network())
    client.dropped = 1
    with _task(tmp_path, client, 2) as (runner, thread):
        _finish(client, thread)
        assert client.tries == 2 and client.pages == [2]
        assert _page(runner, 1)["placeholder"]


def _wait_for_own_pause(runner, sentence):
    _until(lambda: runner._pause_event.is_set())
    assert runner._pause_reason == sentence


def test_too_long_an_outage_pauses_the_task_and_resume_goes_on(tmp_path):
    network = _Network(FAULT_UNSENT)
    client = _Client(network)
    with _task(tmp_path, client, 3, limit=0.3, workers=2) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: not runner._submitted_page_count)
        assert [_page(runner, n)["status"] for n in (1, 2, 3)] == ["pending"] * 3
        assert [m.reason for m in _messages(runner, PausedMsg)] == [NETWORK_PAUSED]
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert sorted(client.pages) == [1, 2, 3]
        assert (runner._submitted_page_count, runner._completed_page_count) == (3, 3)


def test_a_bad_certificate_pauses_with_its_own_sentence(tmp_path):
    client = _Client(_Network(FAULT_CERTIFICATE))
    with _task(tmp_path, client, 1) as (runner, _thread):
        _wait_for_own_pause(runner, CERTIFICATE_PAUSED)


def test_pause_and_resume_during_an_outage_loses_no_page(tmp_path):
    network = _Network(FAULT_UNSENT)
    client = _Client(network)
    with _task(tmp_path, client, 3, workers=2) as (runner, thread):
        _until(lambda: client.tries >= 1)
        runner.pause()
        runner.resume()  # at once: before the pages have come back
        network.kind = ""
        _finish(client, thread)
        assert sorted(client.pages) == [1, 2, 3]


def test_stop_during_an_outage_ends_the_task_without_failed_pages(tmp_path):
    client = _Client(_Network(FAULT_UNSENT))
    with _task(tmp_path, client, 2) as (runner, thread):
        _until(lambda: client.tries >= 1)
        runner.stop()
        _finish(client, thread)
        assert client.pages == []
        assert [_page(runner, n)["status"] for n in (1, 2)] == ["pending"] * 2


def test_a_retry_caught_by_an_outage_keeps_its_old_page_and_stays_queued(tmp_path):
    network = _Network()
    client = _Client(network, fail={1}, gated={2})
    with _task(tmp_path, client, 2) as (runner, thread):
        assert client.started[2].wait(5)
        runner.request_page_regenerate(**KEY, page_number=1)
        network.kind = FAULT_UNSENT
        client.gates[2].set()
        _until(lambda: runner._requeued_pages and runner._network.closed)
        _until(lambda: not _page(runner, 1)["retry_active"])  # nothing was sent, so it can still be cancelled
        assert _page(runner, 1)["pending_action"] == "regenerate"
        runner.pause()
        _until(lambda: not runner._requeued_pages and runner._pending_page_actions)
        page = _page(runner, 1)
        assert page["placeholder"] and page["pending_action"] == "regenerate"
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert client.pages == [1, 2, 1] and not _page(runner, 1)["placeholder"]
        assert (runner._submitted_page_count, runner._completed_page_count) == (2, 2)


def test_text_that_failed_in_the_outage_is_read_again_with_its_checks(tmp_path):
    network = _Network(FAULT_UNSENT)
    client = _Client(network)
    seen = []

    class Runner(PdfImageTranslationRunner):
        def _page_text_pairs(self, *_args):
            return [] if network.kind else [("made-up", "编的")]

        def _page_text_check_context(self, *_args):
            seen.append(network.kind)

    generate = client.generate_page
    client.generate_page = lambda **kwargs: (seen.append(kwargs.get("page_translations")), generate(**kwargs))[1]
    with _task(tmp_path, client, 1, runner_type=Runner) as (runner, thread):
        _until(lambda: client.tries >= 1)
        network.kind = ""
        _finish(client, thread)
        assert seen[:2] == [FAULT_UNSENT, None]
        assert seen[-2:] == ["", [("made-up", "编的")]]


def test_a_page_with_attempts_left_is_not_failed_by_a_pause_in_the_outage(tmp_path):
    network = _Network()
    client = _Client(network)
    wide = _png_bytes(1600, 400)
    answers = []

    def generate(**kwargs):
        if not answers:
            answers.append(1)
            network.kind = FAULT_UNSENT
            return wide
        return _GatedClient.generate_page(client, **kwargs) if not network.kind else _Client.generate_page(client, **kwargs)

    client.generate_page = generate
    with patch("core.formats.pdf.pdf_image_generation._is_siliconflow_ratio_reject", lambda *args: args[2].status == "ratio_error"), \
            _task(tmp_path, client, 1, retries=1) as (runner, thread):
        _until(lambda: runner._network is not None and runner._network.closed)
        runner.pause()
        _until(lambda: _page(runner, 1)["status"] == "pending")
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert _page(runner, 1)["status"] == "success"


def test_a_late_message_does_not_pause_a_resumed_task(tmp_path):
    client = _Client(_Network(FAULT_UNSENT))
    with _task(tmp_path, client, 1, limit=0.2) as (runner, _thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        assert runner.paused_itself()
        runner.resume()
        runner.pause()
        assert not runner.paused_itself()
