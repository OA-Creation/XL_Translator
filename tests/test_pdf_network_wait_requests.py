"""断网时，审核和画图前的读字、翻译请求也等恢复；已付费的图和译文不再付一次。"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from api.surfaces.pdf import _inplace_hooks
from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner
from core.formats.pdf.pdf_network_wait import NETWORK_PAUSED, SERVICE_FAULT_LIMIT, PageRequests
from core.formats.pdf.pdf_review import PdfPageReviewResult
from core.model_roles import SOURCE_INDEPENDENT
from core.network_wait import FAULT_DROPPED, FAULT_UNSENT, network_fault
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
        _until(lambda: _page(runner, 1)["status"] == "pending")
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert client.pages == [1, 2] and reviewer.answered == 2
        assert [_page(runner, n)["review_status"] for n in (1, 2)] == ["passed", "passed"]
        assert (runner._submitted_page_count, runner._completed_page_count) == (2, 2)
        assert not runner._unreviewed_images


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
        assert _page(runner, 1)["placeholder"]  # the old result is back meanwhile
        network.kind = ""
        runner.resume()
        _finish(client, thread)
        assert client.pages == [1, 2, 1]
        assert _page(runner, 1)["review_status"] == "passed"


def test_a_review_that_broke_off_is_not_paid_twice(tmp_path):
    network = _Network()
    client, reviewer = _Client(network), _Reviewer(network)
    reviewer.drop = True
    with _task(tmp_path, client, 1, runner_type=_reviewing(reviewer)) as (runner, thread):
        _finish(client, thread)
        assert reviewer.tries == 1 and client.pages == [1]
        assert _page(runner, 1)["status"] == "success" and _page(runner, 1)["review_status"] == "failed"


class _Engine(TranslationEngine):
    """Speaks like the real text transport: the connection error is the cause of its own error."""

    def __init__(self, network, base_url) -> None:
        self.network = network
        self._base_url = base_url
        self.tries = 0
        self.paid = []
        self.cut_after = 0

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.tries += 1
        if self.network.kind:
            raise TextTransportError("made-up", kind="unreachable") from httpx.ConnectError("made-up")
        self.paid.append(tuple(texts))
        if len(self.paid) == self.cut_after:
            self.network.kind = FAULT_UNSENT
        return {text: "Made-up line " + " of page ".join(re.findall(r"\d+", text)) for text in texts}


LINES = [f"编的第{n:02d}行文字说明" for n in range(1, 41)]


def _translating(engine):
    class Runner(PdfImageTranslationRunner):
        def __init__(self, files, settings, **kwargs) -> None:
            settings.pdf.review_level = "off"
            settings.pdf.target_lang = "en"
            super().__init__(files, settings, page_text_hooks=_inplace_hooks(settings, ()), **kwargs)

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
