"""A model on this computer is reached directly while a system proxy is on (real sockets)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core import http_pool, network_wait, system_proxy, text_transport
from core.connectivity_check import _check_ollama_model
from core.model_catalog import clear_model_catalog_cache, fetch_ollama_models, fetch_openai_compatible_models
from engines.claude_engine import ClaudeEngine
from engines.ollama_engine import OllamaEngine
from engines.openai_engine import OpenAIEngine


class _Server:
    def __init__(self, status: int) -> None:
        self.paths: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.paths.append(self.path)
                body = json.dumps({
                    "message": {"content": "OK"},
                    "content": [{"type": "text", "text": "OK"}],
                    "choices": [{"finish_reason": "stop", "message": {"content": "OK"}}],
                    "models": [{"name": "m"}],
                    "data": [{"id": "m"}],
                }).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_HEAD = do_POST

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def servers(monkeypatch):
    model, proxy = _Server(200), _Server(502)
    # What Windows and macOS report for a system proxy: no bypass list.
    found = {"http": proxy.url, "https": proxy.url}
    monkeypatch.setattr("urllib.request.getproxies", lambda: found)
    monkeypatch.setattr("httpx._utils.getproxies", lambda: found)
    text_transport.clear_protocol_cache()
    clear_model_catalog_cache()
    yield model, proxy
    http_pool.reset()
    model.close()
    proxy.close()


CALLS = {
    "ollama": lambda url: OllamaEngine("m", base_url=url).chat("s", "u") == "OK",
    "lm_studio": lambda url: OpenAIEngine("made-up", "m", f"{url}/v1", provider="lm_studio").chat("s", "u") == "OK",
    "claude_format": lambda url: ClaudeEngine("made-up", "m", base_url=url).chat("s", "u") == "OK",
    "connection_test": lambda url: _check_ollama_model("m", base_url=url).ok,
    "ollama_models": lambda url: fetch_ollama_models(base_url=url).models == ["m"],
    "openai_models": lambda url: fetch_openai_compatible_models(
        provider="lm_studio", api_key="", base_url=f"{url}/v1"
    ).models == ["m"],
    "network_probe": lambda url: network_wait.probe(url) == "",
}


@pytest.mark.parametrize("name", CALLS)
def test_local_model_is_not_sent_through_the_proxy(servers, name) -> None:
    model, proxy = servers
    assert CALLS[name](model.url)
    assert len(model.paths) == 1
    assert proxy.paths == []


def test_other_addresses_keep_the_proxy(servers) -> None:
    model, proxy = servers
    assert network_wait.probe("http://a.example/v1") == ""
    fetch_openai_compatible_models(provider="custom_openai", api_key="made-up", base_url="http://a.example/v1")
    assert proxy.paths == ["http://a.example/v1", "http://a.example/v1/models"]
    assert model.paths == []


@pytest.mark.parametrize("url", [
    "http://localhost:11434", "http://LOCALHOST/v1", "http://127.0.0.1:1234/v1", "http://127.9.0.1", "http://[::1]:8080",
])
def test_this_computer(url) -> None:
    assert not system_proxy.uses_proxy_settings(url)


@pytest.mark.parametrize("url", [
    "https://a.example/v1", "http://192.168.1.5:11434", "http://localhost.a.example", "http://127.0.0.1.a.example",
    "http://localhost@a.example/v1", "http://a.example/?u=http://localhost", "http://a.localhost", "localhost:1", "",
])
def test_anything_not_certainly_this_computer(url) -> None:
    assert system_proxy.uses_proxy_settings(url)
