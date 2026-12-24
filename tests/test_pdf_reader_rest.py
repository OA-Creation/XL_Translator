"""读字的服务自己断了：先用备用连接，没有就先翻别的页、最多等一阵，恢复后用回来。"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from core.formats.pdf import pdf_page_text_list, pdf_reader_rest
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner
from core.formats.pdf.pdf_reader_rest import ReaderRest
from core.formats.pdf.pdf_network_wait import NETWORK_PAUSED, PageRequests
from core.network_wait import FAULT_UNSENT, GAVE_UP, LEFT, READY
from tests.test_pdf_network_wait import _Client, _messages, _Network, _task, _wait_for_own_pause
from tests.test_pdf_running_page_actions import KEY, _finish, _page, _until
from core.task_runner_messages import LogMsg

SCANNED = {1, 2}


def _config(host):
    return SimpleNamespace(mode="cloud", provider="custom_openai", base_url=f"https://{host}/v1", model=host)


class _Services:
    """Made-up reading services; ``down``: these drop every connection, ``slow``: these never answer in time."""

    def __init__(self, *hosts, down=(), slow=()):
        self.readers = [(f"模型{hosts[0]}", _config(hosts[0]))] + [
            (f"模型备用连接 {host}", _config(host)) for host in hosts[1:]]
        self.down, self.slow = set(down), set(slow)
        self.sent = []

    def read(self, _client, *, model_config, **_kwargs):
        host = model_config.model
        self.sent.append(host)
        if host in self.slow:
            raise httpx.ReadTimeout("made-up")
        if host in self.down:
            raise httpx.RemoteProtocolError("made-up: dropped")
        return "answer"


class _Drawn:
    def __init__(self):
        self.read_by = {}


def _runner_type(drawn, scanned):
    class Runner(PdfImageTranslationRunner):
        def _build_page_text_pairs(self, page, _source, _type, work_dir, requests=None):
            is_scan = page.page_number in scanned
            rows = [{"origin": "ocr" if is_scan else "native", "source_text": "x", "display_box": [0, 0, 1, 1]}]
            label = self._read_scanned_rows(rows, work_dir, work_dir, requests=requests)
            if is_scan and not (requests and requests.left):
                drawn.read_by[page.page_number] = label
            return []

        def _page_text_pairs(self, page, page_source, *args):
            return super()._page_text_pairs(page, page_source or "made-up.pdf", *args)

    return Runner


def _reading(tmp_path, services, pages, *, hold=600.0, retry=0.05, scanned=SCANNED, gated=frozenset(),
             fail=frozenset(), **options):
    network = _Network()
    client, drawn = _Client(network, fail=fail, gated=gated), _Drawn()

    class _All:
        def __enter__(self):
            self.patches = [
                patch.object(pdf_reader_rest, "RETRY_AFTER_SECONDS", (retry,)),
                patch.object(pdf_reader_rest, "_TICK_SECONDS", 0.01),
                patch.object(pdf_reader_rest, "_CHECK_SECONDS", 0.05),
                patch.object(pdf_reader_rest, "HOLD_LIMIT_SECONDS", hold),
                patch.object(pdf_page_text_list, "_reader_configs", lambda _settings: services.readers),
                patch.object(pdf_page_text_list, "service_url", lambda config:
                             "" if config.model == "localhost" else config.base_url),
                patch.object(pdf_page_text_list, "read_boxes_with_model",
                             lambda _rows, _pdf, _dir, ask, **_k: ask("read", "", [])),
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images",
                      lambda client, **kwargs: services.read(client, **kwargs)),
            ]
            for item in self.patches:
                item.start()
            self.task = _task(tmp_path, client, pages, runner_type=_runner_type(drawn, scanned), **options)
            runner, thread = self.task.__enter__()
            return runner, thread, client, drawn

        def __exit__(self, *exc):
            try:
                return self.task.__exit__(*exc)
            finally:
                for item in reversed(self.patches):
                    item.stop()

    return _All()


def _notices(runner):
    return [m.message for m in _messages(runner, LogMsg) if m.message.startswith("读字的连接")]


def test_a_backup_reads_when_the_main_service_is_down(tmp_path):
    services = _Services("main.example", "backup.example", down={"main.example"})
    with _reading(tmp_path, services, 3, retry=600.0, scanned={1, 2, 3}) as (runner, thread, client, drawn):
        _finish(client, thread)
        assert set(drawn.read_by.values()) == {services.readers[1][0]} and len(drawn.read_by) == 3
        assert client.pages == [1, 2, 3]
        assert services.sent.count("main.example") == 2  # then it rests
        notices = _notices(runner)
        assert len(notices) == 1 and "另一个连接" in notices[0]


def test_without_a_backup_other_pages_go_first_and_the_service_is_used_again(tmp_path):
    services = _Services("main.example", down={"main.example"})
    with _reading(tmp_path, services, 4) as (runner, thread, client, drawn):
        _until(lambda: set(client.pages) >= {3, 4})
        assert not drawn.read_by
        services.down.clear()
        _finish(client, thread)
        assert set(drawn.read_by) == SCANNED and all(drawn.read_by.values())
        assert client.pages[:2] == [3, 4] and sorted(client.pages) == [1, 2, 3, 4]
        assert (runner._submitted_page_count, runner._completed_page_count) == (4, 4)
        notices = _notices(runner)
        assert len(notices) == 2 and "10 分钟" in notices[0] and "已恢复" in notices[1]


def test_after_the_limit_pages_go_on_with_what_was_recognised_here(tmp_path):
    services = _Services("main.example", down={"main.example"})
    with _reading(tmp_path, services, 4, hold=0.3, retry=0.1) as (runner, thread, client, drawn):
        _finish(client, thread)
        assert drawn.read_by == {1: "", 2: ""} and sorted(client.pages) == [1, 2, 3, 4]
        assert all(_page(runner, n)["status"] == "success" for n in range(1, 5))
        assert len(_notices(runner)) == 1


def test_a_backup_that_fails_too_is_not_paid_again_for_the_page(tmp_path):
    services = _Services("main.example", "backup.example", down={"main.example", "backup.example"})
    with _reading(tmp_path, services, 1, hold=0.3, scanned={1}) as (_runner, thread, client, drawn):
        _finish(client, thread)
        assert services.sent.count("backup.example") == 2 and services.sent.count("main.example") > 2
        assert drawn.read_by == {1: ""}


def test_a_backup_that_is_too_slow_is_asked_once(tmp_path):
    services = _Services("main.example", "backup.example", down={"main.example"}, slow={"backup.example"})
    with _reading(tmp_path, services, 1, hold=0.3, scanned={1}) as (_runner, thread, client, _drawn):
        _finish(client, thread)
        assert services.sent.count("backup.example") == 1


def test_a_pause_leaves_the_wait_and_its_time_still_counts(tmp_path):
    services = _Services("main.example", down={"main.example"})
    with _reading(tmp_path, services, 1, scanned={1}, retry=600.0) as (runner, thread, client, drawn):
        _until(lambda: runner._reader_rest._waited > 0.05)
        runner.pause()
        _until(lambda: not runner._submitted_page_count)
        waited = runner._reader_rest._waited
        assert _page(runner, 1)["status"] == "pending" and waited > 0.05
        services.down.clear()
        runner.resume()
        _finish(client, thread)
        assert drawn.read_by == {1: services.readers[0][0]}
        assert runner._reader_rest._waited >= waited


def test_stop_ends_the_wait(tmp_path):
    services = _Services("main.example", down={"main.example"})
    with _reading(tmp_path, services, 1, scanned={1}, retry=600.0) as (runner, thread, client, drawn):
        _until(lambda: runner._reader_rest._waited > 0.02)
        runner.stop()
        _finish(client, thread)
        assert not client.pages and not drawn.read_by


@pytest.mark.parametrize("workers", [1, 2])
def test_a_task_with_only_scanned_pages(tmp_path, workers):
    services = _Services("main.example", down={"main.example"})
    with _reading(tmp_path, services, 3, scanned={1, 2, 3}, workers=workers) as (runner, thread, client, drawn):
        _until(lambda: runner._reader_rest._waited > 0.05)
        assert not client.pages
        services.down.clear()
        _finish(client, thread)
        assert sorted(client.pages) == [1, 2, 3] and set(drawn.read_by.values()) == {services.readers[0][0]}
        assert (runner._submitted_page_count, runner._completed_page_count) == (3, 3)


def test_the_whole_network_going_away_is_not_counted_as_waiting_for_the_reader(tmp_path):
    services = _Services("main.example", down={"main.example"})
    with _reading(tmp_path, services, 1, scanned={1}, retry=600.0) as (runner, thread, client, drawn):
        _until(lambda: runner._reader_rest._waited > 0.02)
        client.network.kind = FAULT_UNSENT
        _until(lambda: runner._network.closed)  # found by the free check, nothing else is sent
        time.sleep(0.05)
        waited = runner._reader_rest._waited
        time.sleep(0.3)
        assert runner._reader_rest._waited == waited and not drawn.read_by
        client.network.kind = ""  # the held page itself finds out: nobody else is asking
        _until(lambda: not runner._network.closed and runner._reader_rest._waited > waited)
        services.down.clear()
        runner._reader_rest.resume()
        _finish(client, thread)
        assert drawn.read_by == {1: services.readers[0][0]} and client.pages == [1]


def test_a_network_that_stays_away_pauses_the_task_from_the_wait(tmp_path):
    services = _Services("main.example", down={"main.example"})
    with _reading(tmp_path, services, 1, scanned={1}, retry=600.0, limit=0.3) as (runner, thread, client, drawn):
        _until(lambda: runner._reader_rest._waited > 0.02)
        client.network.kind = FAULT_UNSENT
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: _page(runner, 1)["status"] == "pending")
        client.network.kind = ""
        services.down.clear()
        runner.resume()
        _finish(client, thread)
        assert drawn.read_by == {1: services.readers[0][0]} and client.pages == [1]


def test_waiting_pages_do_not_take_the_place_of_the_others_after_a_pause(tmp_path):
    services = _Services("main.example", down={"main.example"})
    with _reading(tmp_path, services, 6, retry=600.0, gated={2}) as (runner, thread, client, drawn):
        assert client.started[2].wait(5)  # page 4: pages 1 and 2 were put back
        runner.pause()
        client.gates[2].set()
        _until(lambda: runner._submitted_page_count == 2)
        runner.resume()
        _until(lambda: set(client.pages) == {3, 4, 5, 6})
        assert not drawn.read_by
        services.down.clear()
        runner._reader_rest.resume()
        _finish(client, thread)
        assert sorted(client.pages) == [1, 2, 3, 4, 5, 6] and len(drawn.read_by) == 2


def test_a_users_retry_that_waits_lets_the_other_pages_go_first(tmp_path):
    services = _Services("main.example")
    with _reading(tmp_path, services, 5, retry=600.0, scanned={1}, gated={2}) as (runner, thread, client, drawn):
        assert client.started[2].wait(5)
        services.down.add("main.example")
        with runner._page_text_lock:
            runner._page_text_cache.clear()
        runner.request_page_regenerate(**KEY, page_number=1)
        client.gates[2].set()
        _until(lambda: client.pages == [1, 2, 3, 4, 5])
        _until(lambda: runner._reader_rest._waited > 0.02)
        services.down.clear()
        runner._reader_rest.resume()
        _finish(client, thread)
        assert client.pages == [1, 2, 3, 4, 5, 1]


def test_a_waiting_retry_changed_to_a_skip_does_not_keep_a_stopped_task_alive(tmp_path):
    services = _Services("main.example")
    with _reading(tmp_path, services, 5, retry=600.0, scanned={1}, gated={2, 3}, fail={1}) as (runner, thread, client, drawn):
        assert client.started[2].wait(5)
        services.down.add("main.example")
        with runner._page_text_lock:
            runner._page_text_cache.clear()
        runner.request_page_regenerate(**KEY, page_number=1)
        client.gates[2].set()
        assert client.started[3].wait(5)
        assert runner._retries_for_reader
        runner.request_page_skip(**KEY, page_number=1)
        runner.stop()
        _finish(client, thread)
        assert client.pages == [1, 2, 3] and not runner._pending_page_actions


def test_a_service_that_comes_back_while_the_backup_is_asked_reads_the_page(tmp_path):
    services = _Services("main.example", "backup.example", down={"main.example"})
    with _reading(tmp_path, services, 2, retry=600.0, gated={1}) as (runner, thread, client, drawn):
        assert client.started[1].wait(5) and drawn.read_by[1] == services.readers[1][0]
        read = services.read

        def back_meanwhile(client_, *, model_config, **kwargs):
            if model_config.model == "backup.example":
                services.down.clear()
                services.slow.add("backup.example")
                runner._reader_rest.answered("main.example", "main.example")
            return read(client_, model_config=model_config, **kwargs)

        services.read = back_meanwhile
        _finish(client, thread)
        assert drawn.read_by[2] == services.readers[0][0]
        assert services.sent[-1] == "main.example"


def test_a_local_model_that_is_not_running_does_not_cut_the_wait_short(tmp_path):
    services = _Services("localhost", "main.example", down={"localhost", "main.example"})
    services.readers[1] = ("统一与复核模型main.example", services.readers[1][1])
    with _reading(tmp_path, services, 2, hold=0.3, retry=600.0, scanned={1}) as (runner, thread, client, drawn):
        _finish(client, thread)
        assert drawn.read_by == {1: ""} and runner._reader_rest._waited >= 0.3
        assert services.sent.count("localhost") <= 6 and services.sent.count("main.example") == 2


def test_a_backup_already_asked_is_not_asked_again_after_a_pause_in_a_try():
    requests = PageRequests(None, SimpleNamespace(page_number=1))
    requests.readers_spent.add("x")
    requests.left = True
    requests.begin(requests.page)
    assert requests.readers_spent == {"x"}
    requests.begin(requests.page)
    assert not requests.readers_spent


def test_reading_at_the_image_services_own_address_is_not_held(tmp_path):
    services = _Services("model.example", down={"model.example"})
    with _reading(tmp_path, services, 2) as (runner, thread, client, drawn):
        _finish(client, thread)
        assert client.pages == [1, 2] and drawn.read_by == {1: "", 2: ""}
        assert not _notices(runner)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_one_page_at_a_time_tries_a_resting_service():
    clock = _Clock()
    rest = ReaderRest(clock=clock, sleep=clock.sleep)
    assert rest.ask("a")
    rest.failed("a")
    for wait in (60, 120, 300, 300):
        clock.now += wait - 1
        assert not rest.ask("a")
        clock.now += 1
        assert rest.ask("a") and not rest.ask("a")
        rest.failed("a")
    rest.answered("a", "a")
    assert rest.ask("a") and rest.ask("a")


def test_what_is_said_about_an_outage():
    rest = ReaderRest()
    rest.failed("main")
    rest.failed("backup")
    assert rest.tell("none") and not rest.tell("none")
    assert not rest.answered("backup", "main")  # better, but the main one is still away
    assert rest.tell("other")
    assert rest.answered("main", "main") and not rest.answered("main", "main")
    rest.failed("backup")
    assert not rest.answered("main", "main")  # nobody was told about the backup
    rest.failed("main")
    assert rest.tell("none")  # the next outage is told again


def test_the_wait_is_ten_minutes_for_the_whole_task_and_sleep_is_not_counted():
    clock = _Clock()
    rest = ReaderRest(clock=clock, sleep=clock.sleep)
    rest.failed("a")
    started = clock.now
    assert rest.hold({"a"}, lambda: False) == READY and clock.now - started == pytest.approx(60, abs=1)
    clock.now += 5000  # the computer slept, or nobody waited
    rest._resting["a"].due = clock.now + 9999
    left = iter([False] * 20)
    assert rest.hold({"a"}, lambda: next(left, True)) == LEFT
    started = clock.now
    assert rest.hold({"a"}, lambda: False) == GAVE_UP
    assert clock.now - started == pytest.approx(600 - 60 - 10, abs=2)
    assert not rest.can_hold()
