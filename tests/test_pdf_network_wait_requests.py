"""断网时，审核和画图前的读字、翻译请求也等恢复；已付费的图和译文不再付一次。"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from api.surfaces.pdf import _document_profile_requester, _inplace_hooks
from core.batch_errors import PartialBatchError
from core.formats.pdf.pdf_image_translation import ImageModelUnavailableError, PdfImageTranslationRunner
from core.formats.pdf.pdf_network_wait import NETWORK_PAUSED, SERVICE_FAULT_LIMIT, PageRequests
from core.formats.pdf.pdf_review import PdfPageReviewResult, PdfReviewIssue
from core.formats.pdf.pdf_scan_scene import ScanSceneGate
from core.model_roles import SOURCE_INDEPENDENT
from core.network_wait import FAULT_DROPPED, FAULT_UNSENT, NetworkWaitLeft, network_fault
from core.text_transport import TextTransportError
from engines.base_engine import TranslationEngine
from tests.test_pdf_network_wait import _Client, _Network, _task, _wait_for_own_pause
from tests.test_pdf_running_page_actions import KEY, _finish, _page, _until


class _Reviewer:
    def __init__(self, network) -> None:
        self.network = network
        self.tries = 0
        self.answered = 0
        self.drop = False

    def review_page(self, **_kwargs):
        self.tries += 1
        if self.drop:
            raise httpx.ReadError("made-up: broke off")
        if self.network.kind:
            raise httpx.ConnectError("made-up: no route")
        self.answered += 1
        return PdfPageReviewResult(passed=True, summary="可采用")


def _reviewing(reviewer):
    class Runner(PdfImageTranslationRunner):
        def __init__(self, files, settings, **kwargs) -> None:
            role = settings.pdf_review_model_role
            settings.pdf.review_enabled = True
            role.source_role = SOURCE_INDEPENDENT
            role.cloud_provider, role.cloud_model = "custom_openai", "review-model"
            role.cloud_base_url = "https://model.example/v1"
            super().__init__(files, settings, review_client=reviewer, **kwargs)

    return Runner


class _CutAfterDrawing(_Client):
    """The network goes down right after the first picture arrives."""

    def generate_page(self, **kwargs):
        image = super().generate_page(**kwargs)
        if len(self.pages) == 1:
            self.network.kind = FAULT_UNSENT
        return image


def test_a_review_waits_for_the_network(tmp_path):
    network = _Network()
    client, reviewer = _CutAfterDrawing(network), _Reviewer(network)
    with _task(tmp_path, client, 2, runner_type=_reviewing(reviewer)) as (runner, thread):
        _until(lambda: reviewer.tries >= 1 and runner._network.closed)
        network.kind = ""
        _finish(client, thread)
        assert client.pages == [1, 2] and reviewer.answered == 2
        assert [_page(runner, n)["review_status"] for n in (1, 2)] == ["passed", "passed"]


def test_a_picture_waiting_for_review_is_not_drawn_again_after_a_pause(tmp_path):
    network = _Network()
    client, reviewer = _CutAfterDrawing(network), _Reviewer(network)
    with _task(tmp_path, client, 2, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: runner._pending_page_actions)
        assert (_page(runner, 1)["status"], _page(runner, 1)["check_state"]) == ("success", "not_run")  # shown meanwhile
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert client.pages == [1, 2] and reviewer.answered == 2
        assert [_page(runner, n)["review_status"] for n in (1, 2)] == ["passed", "passed"]
        assert (runner._submitted_page_count, runner._completed_page_count) == (2, 2)
        assert not runner._unreviewed_images


def test_a_corrected_page_waiting_for_review_is_not_drawn_again_after_a_pause(tmp_path):
    network = _Network()
    client, reviewer = _Client(network, gated={2}), _BreaksOff(network, 1, cut=True)
    reviewer.times = 0  # nothing breaks off before the corrected page is drawn
    fix = {"source": "", "value": "Pont B", "printed": "", "source_box": None, "box": [0.1, 0.1, 0.4, 0.2]}
    with _task(tmp_path, client, 2, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        assert client.started[2].wait(5)
        runner._find_prepared_file("source.pdf").record.pages[0].corrections = [fix]
        runner.request_page_regenerate(**KEY, page_number=1)
        _until(lambda: reviewer.sent == 1)
        inner = reviewer.review_page

        def cut_on_page_1(**kwargs):
            if client.pages == [1, 2, 1]:
                reviewer.times = 99 if not network.kind and not runner._reviews_resent else 0
            return inner(**kwargs)

        reviewer.review_page = cut_on_page_1
        client.gates[2].set()
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: runner._pending_page_actions)
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert client.pages == [1, 2, 1]
        page = next(item for item in runner._find_prepared_file("source.pdf").record.pages if item.page_number == 1)
        assert (page.review_status, page.corrections) == ("passed", [fix])


def test_a_users_retry_keeps_its_picture_through_a_pause(tmp_path):
    network = _Network()
    client, reviewer = _Client(network, fail={1}, gated={2}), _Reviewer(network)
    with _task(tmp_path, client, 2, runner_type=_reviewing(reviewer)) as (runner, thread):
        assert client.started[2].wait(5)
        runner.request_page_regenerate(**KEY, page_number=1)
        reviewed = reviewer.review_page

        def cut_on_page_1(**kwargs):
            if client.pages == [1, 2, 1] and not reviewer.tries_cut:
                reviewer.tries_cut = True
                network.kind = FAULT_UNSENT
            return reviewed(**kwargs)

        reviewer.tries_cut = False
        reviewer.review_page = cut_on_page_1
        client.gates[2].set()
        _until(lambda: reviewer.tries_cut and runner._network.closed)
        runner.pause()
        _until(lambda: not runner._requeued_pages and runner._pending_page_actions)
        assert not _page(runner, 1)["placeholder"] and _page(runner, 1)["check_state"] == "not_run"  # the paid picture shows
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert client.pages == [1, 2, 1]
        assert _page(runner, 1)["review_status"] == "passed"


class _BreaksOff(_Reviewer):
    """Its first reviews break off after they were sent; ``cut``: the network is down afterwards."""

    def __init__(self, network, times, cut=False) -> None:
        super().__init__(network)
        self.times, self.cut, self.sent = times, cut, 0

    def review_page(self, **kwargs):
        if self.network.kind:
            return super().review_page(**kwargs)  # never gets out: free
        self.sent += 1
        if self.sent > self.times:
            return super().review_page(**kwargs)
        if self.cut:
            self.network.kind = FAULT_UNSENT
        raise httpx.ReadError("made-up: broke off")


def test_a_review_that_broke_off_is_sent_once_more(tmp_path):
    network = _Network()
    client, reviewer = _Client(network), _BreaksOff(network, 1)
    with _task(tmp_path, client, 1, runner_type=_reviewing(reviewer)) as (runner, thread):
        _finish(client, thread)
        assert reviewer.sent == 2 and client.pages == [1]
        assert _page(runner, 1)["review_status"] == "passed"


def test_a_review_that_breaks_off_again_is_left_to_the_user(tmp_path):
    network = _Network()
    client, reviewer = _Client(network), _BreaksOff(network, 9)
    with _task(tmp_path, client, 1, runner_type=_reviewing(reviewer)) as (runner, thread):
        _finish(client, thread)
        assert reviewer.sent == 2 and client.pages == [1]
        assert _page(runner, 1)["status"] == "success" and _page(runner, 1)["review_status"] == "skipped"


@pytest.mark.parametrize(("times", "status"), [(1, "passed"), (9, "skipped")])
def test_a_pause_does_not_give_a_page_another_resend(tmp_path, times, status):
    network = _Network()
    client, reviewer = _Client(network), _BreaksOff(network, times, cut=True)
    with _task(tmp_path, client, 1, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: runner._pending_page_actions)
        # Delivered meanwhile, so that ending the task here would lose nothing.
        assert _page(runner, 1)["status"] == "success" and _page(runner, 1)["review_status"] == "skipped"
        assert reviewer.sent == 1
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert reviewer.sent == 2 and client.pages == [1]
        assert _page(runner, 1)["review_status"] == status


@pytest.mark.parametrize("ending", ["redrawn", "fatal"])
def test_a_page_reviewed_after_a_pause_fails_when_it_is_only_a_part(tmp_path, ending):
    """The page delivered during the outage is the picture that turns out to be a crop: it must not come back."""
    network = _Network()
    client, reviewer = _Client(network), _BreaksOff(network, 1, cut=True)
    inner = reviewer.review_page

    def review_page(**kwargs):
        inner(**kwargs)
        return PdfPageReviewResult(passed=False, whole_page=False, blocking_issues=[PdfReviewIssue(problem="only a crop")])

    reviewer.review_page = review_page
    with _task(tmp_path, client, 1, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: runner._pending_page_actions)
        assert _page(runner, 1)["status"] == "success"
        if ending == "fatal":
            def gone(**_kwargs):
                raise ImageModelUnavailableError("made-up: model gone")

            client.generate_page = gone
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        page = runner._prepared_files[0].record.pages[0]
        assert page.incomplete and page.placeholder and page.review_issues[0]["problem"] == "only a crop"


@pytest.mark.parametrize("late", ["partial", "partial, then fatal", "partial, offline twice", "passed", "stopped"])
def test_the_good_page_survives_a_retry_reviewed_after_a_pause(tmp_path, late):
    network = _Network()
    client, reviewer = _Client(network, gated={2}), _BreaksOff(network, 0, cut=True)
    inner, cuts = reviewer.review_page, []

    def review_page(**kwargs):
        cut = client.pages == [1, 2, 1] and not cuts
        cuts.extend([True] if cut else [])
        reviewer.times = 99 if cut else 0
        result = inner(**kwargs)
        if late.startswith("partial") and runner._requeued_pages:
            return PdfPageReviewResult(passed=False, whole_page=False, blocking_issues=[PdfReviewIssue(problem="only a crop")])
        return result

    reviewer.review_page = review_page
    with _task(tmp_path, client, 2, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        assert client.started[2].wait(5)
        first = Path(runner._prepared_files[0].record.pages[0].translated_image_path)
        first.write_bytes(good := first.read_bytes() + b"the good one")
        runner.request_page_regenerate(**KEY, page_number=1)
        client.gates[2].set()
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: any(action.page_number == 1 for action in runner._pending_page_actions))
        assert _page(runner, 1)["review_status"] == "skipped" and runner._before_late_review
        if late.endswith("fatal"):
            def gone(**_kwargs):
                raise ImageModelUnavailableError("made-up: model gone")

            client.generate_page = gone
        if late.endswith("twice"):
            runner.resume()
            _until(lambda: not runner._pending_page_actions)
            _wait_for_own_pause(runner, NETWORK_PAUSED)
            _until(lambda: any(action.page_number == 1 for action in runner._pending_page_actions))
            assert runner._before_late_review
        network.kind = ""
        if late == "stopped":
            runner.stop()
        else:
            runner.resume()
        _finish(client, thread)
        page = next(item for item in runner._prepared_files[0].record.pages if item.page_number == 1)
        assert page.status == "success" and not page.incomplete
        assert (Path(page.translated_image_path).read_bytes() == good) is late.startswith("partial")
        assert not list(first.parent.glob(".rerun_backup.*")) and not runner._before_late_review


def _delivered_unreviewed(runner, client, reviewer):
    assert reviewer.sent == 1 and client.pages == [1]
    page = runner._prepared_files[0].record.pages[0]
    assert (page.status, page.review_status) == ("success", "skipped") and page.translated_image_path


def test_a_stop_while_the_resend_waits_keeps_the_paid_picture(tmp_path):
    network = _Network()
    client, reviewer = _Client(network), _BreaksOff(network, 1, cut=True)
    with _task(tmp_path, client, 1, runner_type=_reviewing(reviewer)) as (runner, thread):
        _until(lambda: runner._reviews_resent and runner._network.closed)
        runner.stop()
        _finish(client, thread)
        _delivered_unreviewed(runner, client, reviewer)


def test_a_review_that_breaks_off_after_the_stop_keeps_the_paid_picture(tmp_path):
    network = _Network()
    client, reviewer = _Client(network), _BreaksOff(network, 1)
    inner = reviewer.review_page
    with _task(tmp_path, client, 1, runner_type=_reviewing(reviewer)) as (runner, thread):
        reviewer.review_page = lambda **kwargs: (runner.stop(), inner(**kwargs))[1]
        _finish(client, thread)
        _delivered_unreviewed(runner, client, reviewer)


def test_ending_the_paused_task_keeps_the_paid_picture(tmp_path):
    network = _Network()
    client, reviewer = _Client(network), _BreaksOff(network, 1, cut=True)
    with _task(tmp_path, client, 1, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: runner._pending_page_actions)
        runner.stop()
        _finish(client, thread)
        _delivered_unreviewed(runner, client, reviewer)


@pytest.mark.parametrize("resumed", [False, True])
def test_ending_the_task_keeps_a_picture_whose_review_never_got_out(tmp_path, resumed):
    network = _Network()
    client, reviewer = _CutAfterDrawing(network), _Reviewer(network)
    with _task(tmp_path, client, 1, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: runner._pending_page_actions)
        if resumed:
            runner.resume()
            _wait_for_own_pause(runner, NETWORK_PAUSED)
        runner.stop()
        _finish(client, thread)
        page = _page(runner, 1)
        assert client.pages == [1] and page["status"] == "success"
        assert (page["review_status"], page["check_state"]) == ("skipped", "not_run")


@pytest.mark.parametrize("resumed", [False, True])
def test_a_retry_after_cancelling_the_resend_draws_a_new_picture(tmp_path, resumed):
    network = _Network()
    client, reviewer = _Client(network), _BreaksOff(network, 1, cut=True)
    with _task(tmp_path, client, 1, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: runner._pending_page_actions)
        if resumed:  # still no network: the page comes back a second time
            runner.resume()
            _wait_for_own_pause(runner, NETWORK_PAUSED)
            _until(lambda: runner._pending_page_actions)
            assert reviewer.sent == 1 and _page(runner, 1)["review_status"] == "skipped"
        assert runner.cancel_page_action(**KEY, page_number=1)["cancelled"]
        runner.request_page_regenerate(**KEY, page_number=1)
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert client.pages == [1, 1] and _page(runner, 1)["review_status"] == "passed"


@pytest.mark.parametrize("workers", [1, 2])
def test_each_page_has_its_own_resend(tmp_path, workers):
    network = _Network()
    client, reviewer = _Client(network), _Reviewer(network)
    reviewer.drop = True
    with _task(tmp_path, client, 2, runner_type=_reviewing(reviewer), workers=workers) as (runner, thread):
        _finish(client, thread)
        assert reviewer.tries == 4 and sorted(client.pages) == [1, 2]


def test_a_retry_of_the_page_does_not_get_another_resend(tmp_path):
    network = _Network()
    client, reviewer = _Client(network, gated={2}), _Reviewer(network)
    reviewer.drop = True
    with _task(tmp_path, client, 2, runner_type=_reviewing(reviewer)) as (runner, thread):
        assert client.started[2].wait(5)
        assert reviewer.tries == 2
        runner.request_page_regenerate(**KEY, page_number=1)
        client.gates[2].set()
        _finish(client, thread)
        assert client.pages == [1, 2, 1] and reviewer.tries == 2 + 2 + 1


def test_a_review_without_an_answer_in_time_is_not_sent_again(tmp_path):
    network = _Network()
    client, reviewer = _Client(network), _Reviewer(network)
    sent = []

    def slow(**_kwargs):
        sent.append(1)
        raise httpx.ReadTimeout("made-up")

    reviewer.review_page = slow
    with _task(tmp_path, client, 1, runner_type=_reviewing(reviewer)) as (runner, thread):
        _finish(client, thread)
        assert sent == [1] and _page(runner, 1)["review_status"] == "skipped"


def test_a_broken_review_service_of_its_own_is_not_asked_twice(tmp_path):
    client = _Client(_Network(), gated={1})
    with _task(tmp_path, client, 1) as (runner, thread):
        assert client.started[1].wait(5)
        url, error = "https://review.example/v1", httpx.ReadError("made-up")
        assert runner._may_resend_review(error, url, ("a", 1)) and not runner._may_resend_review(error, url, ("a", 1))
        runner._service_faults["review.example"] = SERVICE_FAULT_LIMIT + 1
        assert not runner._may_resend_review(error, url, ("a", 2))
        client.gates[1].set()
        _finish(client, thread)


class _Engine(TranslationEngine):
    """Speaks like the real text transport: the connection error is the cause of its own error."""

    def __init__(self, network, base_url) -> None:
        self.network = network
        self._base_url = base_url
        self.tries = 0
        self.paid = []
        self.cut_after = 0
        self.chats = 0

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.tries += 1
        if self.network.kind:
            raise TextTransportError("made-up", kind="unreachable") from httpx.ConnectError("made-up")
        self.paid.append(tuple(texts))
        if len(self.paid) == self.cut_after:
            self.network.kind = FAULT_UNSENT
        return {text: "Made-up line " + " of page ".join(re.findall(r"\d+", text)) for text in texts}


    def chat(self, system, user):
        self.chats += 1
        if self.network.kind:
            raise TextTransportError("made-up", kind="unreachable") from httpx.ConnectError("made-up")
        return "文档：A made-up site report."


LINES = [f"编的第{n:02d}行文字说明" for n in range(1, 41)]


def _translating(engine, smart=False):
    class Runner(PdfImageTranslationRunner):
        def __init__(self, files, settings, **kwargs) -> None:
            settings.pdf.review_level = "off"
            settings.pdf.target_lang = "en"
            settings.pdf.smart_context = smart
            requester = {"profile_requester": _document_profile_requester(settings, ())} if smart else {}
            super().__init__(files, settings, page_text_hooks=_inplace_hooks(settings, ()), **requester, **kwargs)

        def _page_text_component_ready(self):
            return False

        def _prefetch_page_text_layer(self, page, page_source, _source_type):
            self._page_text_layer_rows[(str(page_source), page.page_number)] = [
                {"source_text": f"{line}{page.page_number}", "origin": "native", "display_rotation": 0} for line in LINES]

    return patch("core.engine_dispatcher.build_role_engine", lambda *_a, **_k: engine), Runner


def _record_lists(client):
    lists = []
    generate = client.generate_page
    client.generate_page = lambda **kwargs: (lists.append(kwargs.get("page_translations") or []), generate(**kwargs))[1]
    return lists


def test_text_waits_for_the_network_before_the_page_is_drawn(tmp_path):
    network = _Network(FAULT_UNSENT)
    client, engine = _Client(network), _Engine(network, "https://model.example/v1")
    lists = _record_lists(client)
    engines, runner_type = _translating(engine)
    with engines, _task(tmp_path, client, 1, runner_type=runner_type) as (runner, thread):
        _until(lambda: engine.tries >= 1 and runner._network.closed)
        network.kind = ""
        _finish(client, thread)
        assert client.tries == 1 and [len(pairs) for pairs in lists] == [len(LINES)]
        assert not runner._page_text_requests


def test_a_retry_after_cancelling_a_review_that_never_got_out_draws_a_new_picture(tmp_path):
    network = _Network()
    client, reviewer = _CutAfterDrawing(network), _Reviewer(network)
    with _task(tmp_path, client, 1, limit=0.3, runner_type=_reviewing(reviewer)) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: runner._pending_page_actions)
        assert runner.cancel_page_action(**KEY, page_number=1)["cancelled"]
        runner.request_page_regenerate(**KEY, page_number=1)
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert client.pages == [1, 1] and _page(runner, 1)["review_status"] == "passed"


def test_text_already_paid_for_is_not_asked_again_after_a_pause(tmp_path):
    network = _Network()
    client, engine = _Client(network), _Engine(network, "https://model.example/v1")
    engine.cut_after = 1
    lists = _record_lists(client)
    engines, runner_type = _translating(engine)
    with engines, _task(tmp_path, client, 1, limit=0.3, runner_type=runner_type) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: _page(runner, 1)["status"] == "pending")
        assert engine.paid and not client.tries
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        asked = [text for batch in engine.paid for text in batch]
        assert len(asked) == len(set(asked)) == len(LINES)
        assert [len(pairs) for pairs in lists] == [len(LINES)]


def test_a_dead_text_service_does_not_hold_up_the_task(tmp_path):
    """The image service answers, only the text service does not: after a few tries it is that service, not the network."""
    network = _Network()
    client, engine = _Client(network), _Engine(_Network(FAULT_UNSENT), "https://text.example/v1")
    lists = _record_lists(client)
    engines, runner_type = _translating(engine)
    with engines, _task(tmp_path, client, 1, runner_type=runner_type) as (runner, thread):
        _finish(client, thread)
        assert client.pages == [1] and lists == [[]]
        assert runner._service_faults["text.example"] > SERVICE_FAULT_LIMIT
        assert not runner.paused_itself()


def test_a_text_service_that_answers_does_not_wait_for_the_image_service(tmp_path):
    network = _Network(FAULT_UNSENT)
    client, engine = _Client(network), _Engine(_Network(), "https://text.example/v1")
    engines, runner_type = _translating(engine)
    with engines, _task(tmp_path, client, 2, runner_type=runner_type, workers=2) as (runner, thread):
        _until(lambda: runner._network and runner._network.closed)
        _until(lambda: len({text[-1] for batch in engine.paid for text in batch}) == 2)
        assert network.kind
        network.kind = ""
        _finish(client, thread)


def test_the_shared_description_waits_and_survives_a_pause(tmp_path):
    network = _Network(FAULT_UNSENT)
    client, engine = _Client(network), _Engine(network, "https://model.example/v1")
    engines, runner_type = _translating(engine, smart=True)
    with engines, _task(tmp_path, client, 2, limit=0.3, workers=2, runner_type=runner_type) as (runner, thread):
        _wait_for_own_pause(runner, NETWORK_PAUSED)
        _until(lambda: not runner._submitted_page_count)
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert list(runner._document_contexts.values()) == ["文档：A made-up site report."]
        assert sorted(client.pages) == [1, 2]


def test_a_page_that_comes_back_is_counted_once_in_the_scan_gate():
    gate = ScanSceneGate(3)
    gate.expect(1)
    gate.offer(1, [])
    gate.expect(1)
    gate.close()
    started = time.monotonic()
    assert gate.contribute(1, ["x"], write=lambda pages: str(pages), should_stop=lambda: False, timeout=5) == "[(1, ['x'])]"
    assert time.monotonic() - started < 2


def test_a_page_made_again_after_the_task_never_loops(tmp_path):
    network = _Network()
    client, engine = _Client(network), _Engine(network, "https://model.example/v1")
    engines, runner_type = _translating(engine)
    with engines, _task(tmp_path, client, 1, runner_type=runner_type) as (runner, thread):
        _finish(client, thread)
        assert not runner._page_text_requests and not runner._unreviewed_images
        page = runner._prepared_files[0].record.pages[0]
        source = str(tmp_path / "source.pdf")
        stale = runner._page_text_requests[(source, 1)] = PageRequests(runner, page)
        stale.left = True
        found = []
        threading.Thread(target=lambda: found.append(
            runner._page_text_after_outage(page, source, "pdf", tmp_path)), daemon=True).start()
        _until(lambda: found)
        assert engine.paid


def test_kept_answers_come_back_in_order_and_only_once(tmp_path):
    client = _Client(_Network())
    with _task(tmp_path, client, 1) as (runner, thread):
        requests = PageRequests(runner, SimpleNamespace(page_number=1))
        partial = PartialBatchError("made-up", partial={"a": "b"}, missing=["c"])

        def fail():
            raise partial

        assert [requests.call("k", "", lambda n=n: n) for n in (1, 2)] == [1, 2]
        with pytest.raises(PartialBatchError):
            requests.call("p", "", fail)
        assert requests.claim("page", lambda _key: True)
        requests.begin(requests._page)
        assert [requests.call("k", "", lambda: 9) for _ in range(3)] == [1, 2, 9]
        with pytest.raises(PartialBatchError):
            requests.call("p", "", lambda: "asked again")
        assert requests.claim("page", lambda _key: False) and not requests.claim("other", lambda _key: False)
        _finish(client, thread)


def test_a_partly_paid_batch_is_not_sent_again_in_full(tmp_path):
    client = _Client(_Network(), gated={1})
    with _task(tmp_path, client, 1) as (runner, thread):
        assert client.started[1].wait(5)
        requests = PageRequests(runner, runner._prepared_files[0].record.pages[0])
        sent = []

        def partly():
            sent.append(1)
            raise PartialBatchError("made-up", partial={"a": "b"}, missing=["c"]) from httpx.ConnectError("made-up")

        with pytest.raises(PartialBatchError):
            requests.call("k", "https://model.example/v1", partly)
        assert sent == [1] and runner._network.closed
        _finish(client, thread)


def test_nothing_more_is_paid_once_a_request_was_given_up(tmp_path):
    client = _Client(_Network())
    with _task(tmp_path, client, 1) as (runner, thread):
        requests = PageRequests(runner, SimpleNamespace(page_number=1))
        requests.left = True
        with pytest.raises(NetworkWaitLeft):
            requests.call("k", "https://text.example/v1", lambda: pytest.fail("sent"))
        requests.begin(requests._page)
        assert requests.call("k", "https://text.example/v1", lambda: 1) == 1
        _finish(client, thread)


def test_a_page_that_leaves_before_the_description_is_written_starts_over(tmp_path):
    network = _Network(FAULT_UNSENT)
    client = _Client(network)
    with _task(tmp_path, client, 1) as (runner, thread):
        _until(lambda: runner._network and runner._network.closed)
        runner.pause()
        page = SimpleNamespace(page_number=7)
        runner._scan_scene_gates["made-up.pdf"] = ScanSceneGate(3)
        requests = runner._page_text_requests[("made-up.pdf", 7)] = PageRequests(runner, page)
        assert runner._scan_scene_after_reading("made-up.pdf", page, [{"source_text": "x"}]) == ""
        assert requests.left
        network.kind = ""
        runner.resume()
        _finish(client, thread)


def test_reading_a_scan_waits_and_the_wait_is_not_counted(tmp_path):
    network = _Network()
    client = _Client(network, gated={1})
    config = SimpleNamespace(mode="cloud", provider="custom_openai", base_url="https://model.example/v1", model="made-up")
    rows = [{"origin": "ocr", "source_text": "x", "display_box": [0, 0, 1, 1]}]
    tries = []

    def read_images(*_args, **_kwargs):
        tries.append(1)
        if len(tries) < 4:
            raise httpx.ConnectError("made-up")
        return "answer"

    with _task(tmp_path, client, 1) as (runner, thread):
        assert client.started[1].wait(5)
        page = runner._prepared_files[0].record.pages[0]
        with patch.object(runner, "_page_text_readers", lambda: [("made-up", config)]), \
                patch("core.formats.pdf.pdf_page_text_list.READ_TOTAL_BUDGET_SECONDS", 0.05), \
                patch("core.formats.pdf.pdf_page_text_list.read_boxes_with_model",
                      lambda _rows, _pdf, _dir, ask, **_k: ask("read", "", [])), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images", read_images):
            assert runner._read_scanned_rows(rows, tmp_path, tmp_path, requests=PageRequests(runner, page)) == "made-up"
        assert len(tries) == 4
        _finish(client, thread)


def test_the_text_transports_errors_are_told_apart():
    def raised(cause, kind):
        error = TextTransportError("made-up", kind=kind)
        error.__cause__ = cause
        return error

    assert network_fault(raised(httpx.ConnectTimeout("x"), "connect_timeout")) == FAULT_UNSENT
    assert network_fault(raised(httpx.ReadError("x"), "incomplete")) == FAULT_DROPPED
    assert network_fault(raised(None, "incomplete")) == ""  # the answer was cut short by the service
    assert network_fault(raised(None, "unreachable")) == FAULT_UNSENT
    assert network_fault(raised(httpx.ReadTimeout("x"), "read_timeout")) == ""
