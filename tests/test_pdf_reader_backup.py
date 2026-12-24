"""看图读字：主连接读不成时，用用户给同一用途设的备用连接；不用别的。"""

from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from core.formats.pdf import pdf_page_text_list
from core.formats.pdf.pdf_network_wait import PageRequests
from tests.test_pdf_network_wait import _Client, _Network, _task
from tests.test_pdf_running_page_actions import _finish


def _read(tmp_path, hosts, down=(), slow=()):
    """Read one made-up scanned page; ``down`` drop every connection, ``slow`` never answer in time."""
    readers = [(f"reader {n}", SimpleNamespace(mode="cloud", provider="custom_openai", model=str(n),
                                               base_url=f"https://{host}/v1")) for n, host in enumerate(hosts)]
    sent = []

    def read_images(_client, *, model_config, **_kwargs):
        sent.append(int(model_config.model))
        if hosts[sent[-1]] in slow:
            raise httpx.ReadTimeout("made-up")
        if hosts[sent[-1]] in down:
            raise httpx.RemoteProtocolError("made-up: dropped")
        return "answer"

    client = _Client(_Network(), gated={1})
    rows = [{"origin": "ocr", "source_text": "x", "display_box": [0, 0, 1, 1]}]
    with _task(tmp_path, client, 1) as (runner, thread):
        assert client.started[1].wait(5)
        with patch.object(runner, "_page_text_readers", lambda: readers), \
                patch.object(pdf_page_text_list, "service_url", lambda config: config.base_url), \
                patch.object(pdf_page_text_list, "read_boxes_with_model",
                             lambda _rows, _pdf, _dir, ask, **_k: ask("read", "", [])), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images", read_images):
            read_by = runner._read_scanned_rows(rows, tmp_path, tmp_path)
        client.gates[1].set()
        _finish(client, thread)
    return read_by, sent


@pytest.mark.parametrize(("hosts", "down", "slow", "read_by", "sent"), [
    (["main.example", "backup.example"], [], [], "reader 0", [0]),
    (["main.example", "backup.example"], ["main.example"], [], "reader 1", [0, 0, 1]),
    # Another entry at the address that just dropped is not asked.
    (["main.example", "main.example", "backup.example"], ["main.example"], [], "reader 2", [0, 0, 2]),
    # Everything is down: each address gets its one retry, no more.
    (["main.example", "backup.example"], ["main.example", "backup.example"], [], "", [0, 0, 1, 1]),
    # Slow is not down: the next one at the same address may still answer.
    (["main.example", "main.example"], [], ["main.example"], "", [0, 1]),
])
def test_who_is_asked_and_how_often(tmp_path, hosts, down, slow, read_by, sent):
    assert _read(tmp_path, hosts, down, slow) == (read_by, sent)


def _status(code):
    request = httpx.Request("POST", "https://main.example/v1")
    return httpx.HTTPStatusError("made-up", request=request, response=httpx.Response(code, request=request))


def _groups_page(tmp_path, answer, runs):
    """Read a page of three groups of boxes ``runs`` times, as after pauses. ``answer(model, group)`` raises or not."""
    readers = [(f"reader {n}", SimpleNamespace(mode="cloud", provider="custom_openai", model=str(n),
                                               base_url=f"https://{host}/v1"))
               for n, host in enumerate(("main.example", "backup.example"))]
    paid = []

    def read_images(_client, *, model_config, instructions, **_kwargs):
        lines = [line.split(": made-up line ") for line in instructions.splitlines() if ": made-up line " in line]
        answer(int(model_config.model), {int(line) for _box, line in lines})
        paid.extend(int(line) for _box, line in lines)
        return json.dumps([{"id": int(box), "text": f"read {line}"} for box, line in lines])

    client = _Client(_Network(), gated={1})
    with _task(tmp_path, client, 1) as (runner, thread):
        assert client.started[1].wait(5)
        runner._page_text_reader_configs = readers
        requests = PageRequests(runner, runner._prepared_files[0].record.pages[0])
        with patch.object(pdf_page_text_list, "service_url", lambda config: config.base_url), \
                patch.object(pdf_page_text_list, "box_images", lambda *_a, **_k: (tmp_path, tmp_path)), \
                patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images", read_images):
            for run in range(runs):
                answer.run = run
                rows = [{"origin": "ocr", "source_text": f"made-up line {n}", "display_box": [n, 0, 9, 9]}
                        for n in range(1, 301)]
                requests.begin(requests._page)
                read_by = runner._read_scanned_rows(rows, tmp_path, tmp_path, requests=requests)
                yield runner, requests, rows, read_by, paid
        client.gates[1].set()
        _finish(client, thread)


@pytest.mark.parametrize("fault", [_status(503), httpx.ReadError("made-up"), httpx.ReadTimeout("made-up")])
def test_a_page_read_by_two_models_is_not_paid_again(tmp_path, fault):
    def answer(model, group):
        if answer.run == 0 and model == 0 and 121 in group:
            raise fault

    for _runner, _requests, rows, read_by, paid in _groups_page(tmp_path, answer, 3):
        assert read_by == "reader 1" and sorted(paid) == list(range(1, 301))
        assert [row["source_text"] for row in rows] == [f"read {n}" for n in range(1, 301)]


def test_a_partly_read_page_only_asks_for_the_rest(tmp_path):
    def answer(model, group):
        if answer.run == 0 and (241 in group or (model == 0 and 121 in group)):
            raise _status(503)

    runs = _groups_page(tmp_path, answer, 2)
    _runner, _requests, _rows, read_by, paid = next(runs)
    assert not read_by and sorted(paid) == list(range(1, 241))
    _runner, _requests, rows, read_by, paid = next(runs)
    assert read_by == "reader 0" and sorted(paid) == list(range(1, 301))
    assert {row["origin"] for row in rows} == {"model_read"}
    assert not list(runs)


def test_a_page_read_by_a_model_turned_off_since_is_not_read_again(tmp_path):
    for runner, _requests, _rows, read_by, paid in _groups_page(tmp_path, lambda *_: None, 2):
        assert read_by == "reader 0" and len(paid) == 300
        runner._page_text_readers_off.add("reader 0")


def test_backups_come_from_the_users_own_connections_after_the_main_one():
    from core.image_input_check import IMAGE_INPUT_NO, IMAGE_INPUT_UNSEEN, set_image_input_verdict
    from core.model_roles import ROLE_TRANSLATION, resolve_effective_model_config
    from settings import AppSettings, ModelConnection

    def connection(name, provider="custom_openai"):
        return ModelConnection(id=name, provider=provider, model=f"model-{name}",
                               cloud_provider=provider, cloud_model=f"model-{name}",
                               cloud_base_url=f"https://{name}.example/v1")

    settings = AppSettings()
    names = ["main", "one", "blind", "unseen", "nokey", "same"]
    settings.engine.cloud_provider, settings.engine.cloud_model = "custom_openai", "model-main"
    settings.engine.cloud_base_url = "https://main.example/v1"
    settings.engine.connections = [connection(name) for name in names]
    keys = {"main": "k1", "one": "k2", "blind": "k3", "unseen": "k4", "same": "k1"}
    resolve = resolve_effective_model_config

    def resolved(current, role, *, connection_id="", **kwargs):
        config = resolve(current, role, connection_id=connection_id, **kwargs)
        config = replace(config, api_key=keys.get(config.connection_id, ""))
        if config.connection_id == "same":  # the main connection once more, its address written another way
            config = replace(config, model="model-main", base_url="https://main.example/v1/")
        return config

    with patch("core.model_roles.resolve_effective_model_config", resolved):
        for name, verdict in (("blind", IMAGE_INPUT_NO), ("unseen", IMAGE_INPUT_UNSEEN)):
            set_image_input_verdict(settings, resolved(settings, ROLE_TRANSLATION, connection_id=name), verdict, "", "")
        found = pdf_page_text_list._reader_configs(settings)
    translation = [config.connection_id for label, config in found if label.startswith("文本翻译模型")]
    assert translation == ["main", "one"]
    assert len({label for label, _config in found}) == len(found)
