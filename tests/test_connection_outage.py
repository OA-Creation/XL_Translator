"""主连接连不上时换备用连接（2027-01-02 定）；本地模型不换到这台电脑以外。"""

from __future__ import annotations

import contextlib
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
import pytest

from core import engine_dispatcher
from core.batch_errors import PartialBatchError
from core.connection_outage import never_connected
from core.connection_pool import (
    FAILURE_ENDPOINT,
    FAILURE_TRANSIENT,
    classify_connection_failure,
)
from core.engine_dispatcher import build_role_engine, translate_texts
from core.failover_engine import FailoverTranslationEngine
from core.formats.pdf.pdf_page_text_list import _reader_configs
from core.local_endpoint import switchable_connections
from core.mixed_language import translate_mixed_language_texts
from core.model_roles import ROLE_TRANSLATION, list_effective_role_connections, resolve_effective_model_config
from engines.base_engine import TranslationEngine
from settings import AppSettings, ModelConnection, connection_key_scope, provider_key_overrides


@contextlib.contextmanager
def _server(*, hang_up: bool = False):
    """假模型服务：答一句固定的译文；``hang_up`` 收下请求就断开。"""
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            hits.append(json.dumps(body, ensure_ascii=False))
            if hang_up:
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            raw = json.dumps(_answer(body), ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", hits
    finally:
        server.shutdown()
        server.server_close()


def _answer(_body) -> dict:
    content = json.dumps({"translations": [{"index": 0, "translation": "Hello"}]})
    return {"id": "x", "object": "chat.completion", "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def _closed_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/v1"


def _cloud(label: str, url: str) -> ModelConnection:
    return ModelConnection(
        label=label, connection_mode="cloud", provider="custom_openai", model="fake", base_url=url,
        cloud_provider="custom_openai", cloud_model="fake", cloud_base_url=url, cloud_api_mode="chat_completions",
    )


def _local(label: str, url: str) -> ModelConnection:
    return ModelConnection(
        label=label, connection_mode="local", provider="ollama", model="fake", base_url=url,
        local_provider="ollama", local_model="fake", local_base_url=url,
    )


@pytest.fixture(autouse=True)
def _no_real_waiting(monkeypatch):
    monkeypatch.setattr(engine_dispatcher, "_backoff_sleep", lambda *_a, **_k: None)
    monkeypatch.setattr("engines.ollama_engine.RETRY_MAX_ATTEMPTS", 1)


def _use(owner, pool: list[ModelConnection]) -> None:
    main = pool[0]
    owner.connections, owner.mode, owner.api_mode = pool, main.connection_mode, main.cloud_api_mode
    if hasattr(owner, "source_role"):
        owner.source_role = main.source_role
    for name in ("cloud_provider", "cloud_model", "cloud_base_url", "local_provider", "local_model", "local_base_url"):
        if getattr(main, name):
            setattr(owner, name, getattr(main, name))


def _settings(pool: list[ModelConnection]) -> AppSettings:
    settings = AppSettings()
    _use(settings.engine, pool)
    return settings


def _translate(pool: list[ModelConnection]):
    settings = _settings(pool)
    switches: list[tuple[str, str, str]] = []
    with provider_key_overrides({connection_key_scope(conn.id): "k" for conn in pool}):
        engine = build_role_engine(
            settings, ROLE_TRANSLATION, connection_ids=[conn.id for conn in pool],
            on_switch=lambda old, new, kind, _err: switches.append((old.label, new.label, kind)),
        )
        result = translate_texts(["你好"], engine, "en", "prompt", 1, 1, review=False)
    return result, switches


def test_a_main_connection_that_cannot_be_reached_moves_to_the_backup() -> None:
    with _server() as (url, hits):
        result, switches = _translate([_cloud("主用", _closed_port()), _cloud("备用", url)])
    assert result == {"你好": "Hello"}
    assert switches == [("主用", "备用", "endpoint")]
    assert len(hits) == 1


def test_an_answer_cut_off_halfway_never_moves_to_the_backup() -> None:
    with _server(hang_up=True) as (main, asked), _server() as (url, hits):
        _result, switches = _translate([_cloud("主用", main), _cloud("备用", url)])
    assert asked
    assert (switches, hits) == ([], [])


@pytest.mark.parametrize("main", [_local, _cloud], ids=["local", "loopback-address"])
def test_a_model_on_this_computer_never_moves_elsewhere(main) -> None:
    elsewhere = _cloud("云端", "https://cloud.example.com/v1")
    with patch.object(engine_dispatcher, "build_engine", wraps=engine_dispatcher.build_engine) as built:
        result, switches = _translate([main("本地", _closed_port()), elsewhere])
    assert result == {"你好": "你好"}
    assert switches == []
    assert built.call_args_list
    assert all("example.com" not in str(call.args[0].engine.cloud_base_url) for call in built.call_args_list)


def test_a_model_on_this_computer_may_move_to_another_one_here() -> None:
    with _server() as (url, hits):
        result, switches = _translate([_local("本地", _closed_port()), _cloud("本地备用", url)])
    assert result == {"你好": "Hello"}
    assert [pair[:2] for pair in switches] == [("本地", "本地备用")]
    assert len(hits) == 1


def test_a_short_outage_with_a_refused_backup_key_does_not_stop_the_task() -> None:
    main, backup = _cloud("主用", "https://a.example.com/v1"), _cloud("备用", "https://b.example.com/v1")
    asked: list[str] = []

    class Engine(TranslationEngine):
        engine_name = "custom_openai/m"

        def __init__(self, label: str) -> None:
            self.label = label

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            asked.append(self.label)
            if self.label == "备用":
                request = httpx.Request("POST", "https://b.example.com/v1")
                raise httpx.HTTPStatusError("401", request=request, response=httpx.Response(401, request=request))
            if asked.count("主用") == 1:
                raise httpx.ConnectError("[Errno 111] Connection refused")
            return {text: "Hello" for text in texts}

    engine = FailoverTranslationEngine(build_engine_for=lambda conn: Engine(conn.label), candidates=[main, backup])
    assert translate_texts(["你好"], engine, "en", "p", 1, 1, review=False) == {"你好": "Hello"}
    assert asked == ["主用", "备用", "主用"]


def test_pages_read_from_an_image_follow_the_same_rule() -> None:
    elsewhere, here = _cloud("云端", "https://cloud.example.com/v1"), _cloud("本地二", "http://127.0.0.1:1234/v1")

    checker = _cloud("复核", "https://checker.example.com/v1")

    def read_by(main: ModelConnection) -> list[str]:
        pool = [main, elsewhere, here]
        with provider_key_overrides({connection_key_scope(conn.id): "k" for conn in [*pool, checker]}), \
                patch("core.image_input_check.image_input_verdict", return_value="yes"):
            settings = _settings(pool)
            _use(settings.cleaner_model_role, [checker])
            return [config.base_url for _label, config in _reader_configs(settings)]

    assert read_by(_cloud("本地", "http://127.0.0.1:1111/v1")) == [
        "http://127.0.0.1:1111/v1", "http://127.0.0.1:1234/v1"]
    assert read_by(_cloud("主用", "https://main.example.com/v1")) == [
        "https://main.example.com/v1", "https://checker.example.com/v1",
        "https://cloud.example.com/v1", "http://127.0.0.1:1234/v1"]


def _mixed(pool: list[ModelConnection]):
    settings, text = _settings(pool), "请检查 the main valve before starting"
    with provider_key_overrides({connection_key_scope(conn.id): "k" for conn in pool}):
        engine = build_role_engine(settings, ROLE_TRANSLATION, connection_ids=[conn.id for conn in pool])
        return translate_mixed_language_texts([text], engine=engine, target_lang="en", system_prompt="p",
                                              source_lang="zh", concurrency=1)[text]


def test_mixed_language_text_also_moves_to_the_backup() -> None:
    with _server() as (url, hits):
        _mixed([_cloud("主用", _closed_port()), _cloud("备用", url)])
    assert hits


def test_mixed_language_text_never_leaves_this_computer() -> None:
    elsewhere = _cloud("云端", "https://cloud.example.com/v1")
    with patch.object(engine_dispatcher, "build_engine", wraps=engine_dispatcher.build_engine) as built:
        assert _mixed([_cloud("本地", _closed_port()), elsewhere]).action == "uncertain"
    assert built.call_args_list
    assert all("example.com" not in str(call.args[0].engine.cloud_base_url) for call in built.call_args_list)


def test_asking_for_missing_lines_without_a_connection_keeps_the_paid_ones() -> None:
    error = PartialBatchError("made-up", partial={"第一段": "One"}, missing=["第二段"])
    error.__cause__ = httpx.ConnectError("[Errno 111] Connection refused")
    assert not never_connected(error)
    assert classify_connection_failure(error) == FAILURE_TRANSIENT


def _kept(pool: list[ModelConnection]) -> list[str]:
    settings = _settings(pool)
    chain = list_effective_role_connections(settings, ROLE_TRANSLATION)
    return [conn.label for conn in switchable_connections(
        chain, lambda conn: resolve_effective_model_config(settings, ROLE_TRANSLATION, connection_id=conn.id))]


def test_a_local_backup_without_its_own_address_uses_the_roles_one() -> None:
    assert _kept([_local("本地", "http://localhost:11434"), _local("没填地址", "")]) == ["本地", "没填地址"]
    assert _kept([_local("局域网", "http://192.168.1.20:11434"), _local("没填地址", "")]) == ["局域网"]


def test_a_cloud_main_keeps_every_backup() -> None:
    pool = [_cloud("云端", "https://a.example.com/v1"), _cloud("云端二", "https://b.example.com/v1"),
            _local("本地", "http://localhost:11434")]
    assert _kept(pool) == ["云端", "云端二", "本地"]


@pytest.mark.parametrize("error,unsent", [
    (httpx.ConnectError("[Errno 111] Connection refused"), True),
    (httpx.ConnectError("[Errno -2] Name or service not known"), True),
    (httpx.ConnectTimeout("timed out"), True),
    (httpx.ReadTimeout("timed out"), False),
    (httpx.RemoteProtocolError("Server disconnected without sending a response."), False),
], ids=["refused", "dns", "connect-timeout", "read-timeout", "cut-off"])
def test_only_a_request_that_never_left_counts_as_unreachable(error, unsent) -> None:
    assert never_connected(error) is unsent
    if unsent:
        assert classify_connection_failure(error) == FAILURE_ENDPOINT
    error.no_replay = True
    assert classify_connection_failure(error) == (FAILURE_ENDPOINT if unsent else FAILURE_TRANSIENT)
