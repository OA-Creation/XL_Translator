"""常驻连接（升级细则 3.6，工作包 1.5）：真实本地套接字上的连接复用、坏连接重发、
代理变更、单个请求取消、引擎退出，以及冷启动 30 路同时开头不再「1 路 + 29 路」两轮。"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx

os.environ.setdefault("TRANSLATOR_APP_DATA_DIR", tempfile.mkdtemp(prefix="xl-translator-pool-"))

from core import http_pool
from core import text_transport as transport



def _chat_body(text: str = "OK") -> bytes:
    return json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": text}}]}).encode()


class _Server:
    """OpenAI 兼容的本地假模型：记下每个请求来自哪条连接（客户端端口）。"""

    def __init__(self, delay: float = 0.0, gather: int = 0):
        outer = self
        self.delay = delay
        # gather > 0：凑齐这么多个在途请求才一起回答；凑不齐就记 gather_failed。
        self.gather = threading.Barrier(gather) if gather else None
        self.gather_failed = False
        self.ports: list[int] = []
        self.lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D401
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0)))
                with outer.lock:
                    outer.ports.append(self.client_address[1])
                if outer.gather is not None:
                    try:
                        outer.gather.wait(10)
                    except threading.BrokenBarrierError:
                        outer.gather_failed = True
                time.sleep(outer.delay)
                data = _chat_body()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        class Server(ThreadingHTTPServer):
            request_queue_size = 128

        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _StaleServer:
    """每条连接答完第 1 个请求后保持连接；收到第 2 个请求就一言不发断开，模拟中转站
    把空闲连接悄悄断掉、客户端复用时才发现。``late`` 秒后才断的用来模拟「处理了半天才断」。"""

    def __init__(self, late: float = 0.0):
        self.late = late
        self.answered = 0
        self.connections = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.base = f"http://127.0.0.1:{self.sock.getsockname()[1]}/v1"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _read_request(conn) -> bool:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                return False
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        while len(body) < length:
            body += conn.recv(65536)
        return True

    def _serve(self, conn):
        with conn:
            for index in range(2):
                if not self._read_request(conn):
                    return
                if index == 1:
                    time.sleep(self.late)
                    return  # 一个字节都不回就断
                data = _chat_body()
                # 先记数再回：回完再记的话，客户端可能已经拿到回答、测试读计数时还没加上。
                self.answered += 1
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                    + f"content-length: {len(data)}\r\n\r\n".encode() + data
                )

    def close(self):
        self.sock.close()


def _ask(base, user="u", **kwargs):
    return transport.request_text(
        base_url=base, api_key="k", model="m", system="s", user=user,
        api_mode=kwargs.pop("api_mode", "chat"), connection_id=kwargs.pop("connection_id", "pool"), **kwargs,
    )


class PersistentConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        transport.clear_protocol_cache()
        http_pool.reset()

    def tearDown(self) -> None:
        transport.clear_protocol_cache()
        http_pool.reset()

    def test_sequential_requests_reuse_one_connection(self) -> None:
        server = _Server()
        try:
            for index in range(5):
                self.assertEqual(_ask(server.base, user=f"u{index}")[0], "OK")
        finally:
            server.close()
        self.assertEqual(len(server.ports), 5)
        self.assertEqual(len(set(server.ports)), 1)

    def test_connection_dropped_on_reuse_is_resent_once_on_a_new_one(self) -> None:
        server = _StaleServer()
        try:
            self.assertEqual(_ask(server.base, user="first")[0], "OK")
            budgets: list[transport.RequestBudget] = []
            real_send = transport._send

            def send(route, api_key, payload, budget):
                budgets.append(budget)
                return real_send(route, api_key, payload, budget)

            with patch.object(transport, "_send", side_effect=send):
                self.assertEqual(_ask(server.base, user="second")[0], "OK")
        finally:
            server.close()
        self.assertEqual(server.answered, 2)
        self.assertEqual(server.connections, 2)
        # 换新连接重发不占重试次数：整个请求只扣了一次。
        self.assertEqual(budgets[0].remaining, transport.MAX_SENDS - 1)

    def test_connection_dropped_after_a_long_wait_is_not_resent(self) -> None:
        server = _StaleServer(late=0.4)
        try:
            self.assertEqual(_ask(server.base, user="first")[0], "OK")
            with patch.object(transport, "STALE_CONNECTION_SECONDS", 0.2):
                with self.assertRaises(transport.TextTransportError) as caught:
                    _ask(server.base, user="second")
        finally:
            server.close()
        self.assertEqual(caught.exception.kind, "incomplete")
        self.assertEqual(server.answered, 1)
        self.assertEqual(server.connections, 1)

    def test_proxy_change_builds_a_new_pool_and_closes_the_old_one_when_idle(self) -> None:
        server = _Server()

        async def same(client):
            return client

        try:
            with patch.object(http_pool, "_proxy_fingerprint", return_value=(("all://", "http://a:1"),)):
                old = http_pool.run(server.base, same, check=lambda: 5.0)
                again = http_pool.run(server.base, same, check=lambda: 5.0)
            with patch.object(http_pool, "_proxy_fingerprint", return_value=()):
                new = http_pool.run(server.base, same, check=lambda: 5.0)
        finally:
            server.close()
        self.assertIs(old, again)
        self.assertIsNot(old, new)
        self.assertEqual(http_pool.pool_count(), 1)
        deadline = time.monotonic() + 2
        while not old.is_closed and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(old.is_closed)
        self.assertFalse(new.is_closed)

    def test_new_key_or_model_does_not_rebuild_the_pool(self) -> None:
        server = _Server()
        try:
            transport.request_text(base_url=server.base, api_key="k1", model="m1", system="s", user="u",
                                   api_mode="chat", connection_id="a")
            transport.request_text(base_url=server.base, api_key="k2", model="m2", system="s", user="u",
                                   api_mode="chat", connection_id="b")
        finally:
            server.close()
        self.assertEqual(len(set(server.ports)), 1)
        self.assertEqual(http_pool.pool_count(), 1)

    def test_stopping_one_request_leaves_the_others_running(self) -> None:
        server = _Server(delay=1.0)
        stop = threading.Event()
        try:
            with ThreadPoolExecutor(2) as pool:
                other = pool.submit(_ask, server.base, user="other")
                time.sleep(0.05)
                started = time.monotonic()
                stopped = pool.submit(_ask, server.base, user="stopped", should_stop=stop.is_set)
                time.sleep(0.2)
                stop.set()
                with self.assertRaises(transport.TextTransportError) as caught:
                    stopped.result(3)
                stop_took = time.monotonic() - started
                self.assertEqual(other.result(3)[0], "OK")
        finally:
            server.close()
        self.assertEqual(caught.exception.kind, "cancelled")
        self.assertLess(stop_took, 0.8)

    def test_close_all_returns_within_two_seconds_and_the_next_request_works(self) -> None:
        server = _Server(delay=5.0)
        try:
            with ThreadPoolExecutor(1) as pool:
                pending = pool.submit(_ask, server.base, user="slow", total_seconds=8)
                time.sleep(0.2)
                started = time.monotonic()
                http_pool.close_all()
                took = time.monotonic() - started
                with self.assertRaises(Exception):
                    pending.result(3)
            server.delay = 0.0
            transport.clear_protocol_cache()
            self.assertEqual(_ask(server.base, user="after")[0], "OK")
        finally:
            server.close()
        self.assertLess(took, 2.2)

    def test_thirty_parallel_first_requests_go_out_together(self) -> None:
        # 评审实测：30 个请求同时发、每个 2 秒，以前 4.23 秒（另外 29 个等第一个回来才出发）。
        # 服务端等 30 个请求全部到齐才回答：有任何一个在等别人先回来，就永远到不齐。
        # 不掐总用时——满载的 Windows 运行器光建 30 条连接就可能多花近 1 秒。auto 和 chat 都一样。
        for mode in ("auto", "chat"):
            transport.clear_protocol_cache()
            server = _Server(gather=30)
            try:
                with ThreadPoolExecutor(30) as pool:
                    answers = list(pool.map(
                        lambda i, m=mode: _ask(server.base, user=f"u{i}", api_mode=m, connection_id=m)[0],
                        range(30),
                    ))
            finally:
                server.close()
            self.assertFalse(server.gather_failed, mode)
            self.assertEqual(answers, ["OK"] * 30)


class RouteSharingTests(unittest.TestCase):
    def setUp(self) -> None:
        transport.clear_protocol_cache()

    def tearDown(self) -> None:
        transport.clear_protocol_cache()

    @staticmethod
    def _status(route, status, body):
        request = httpx.Request("POST", route.url)
        response = httpx.Response(status, json=body, request=request)
        return httpx.HTTPStatusError("x", request=request, response=response)

    def test_route_record_is_renewed_by_every_success(self) -> None:
        def send(route, api_key, payload, budget):
            budget.take()
            return "OK"

        with patch.object(transport, "_send", side_effect=send):
            _ask("https://service.test/v1", user="leader")
            (entry,) = transport._CACHE.values()
            first = entry.expires
            time.sleep(0.05)
            _ask("https://service.test/v1", user="later")
        self.assertGreater(entry.expires, first)

    def test_waiter_on_a_wrong_first_route_uses_the_route_the_leader_found(self) -> None:
        sent: list[tuple[str, str]] = []
        lock = threading.Lock()

        def send(route, api_key, payload, budget):
            budget.take()
            user = json.dumps(payload, ensure_ascii=False)
            user = "leader" if '"leader"' in user else "waiter"
            with lock:
                sent.append((route.mode, str(user)))
            if route.mode == "chat":
                if user == "leader":
                    time.sleep(0.2)
                raise self._status(route, 404, {"error": {"message": "unknown endpoint"}})
            return f"R:{user}"

        with patch.object(transport, "_send", side_effect=send), ThreadPoolExecutor(2) as pool:
            leader = pool.submit(_ask, "https://service.test/v1", user="leader", api_mode="auto")
            time.sleep(0.05)
            waiter = pool.submit(_ask, "https://service.test/v1", user="waiter", api_mode="auto")
            self.assertEqual(leader.result(3), ("R:leader", leader.result()[1]))
            text, route = waiter.result(3)
        self.assertEqual(text, "R:waiter")
        self.assertEqual(route.mode, "responses")
        # 等的那个只在第一条线路上试过一次，然后直接用先发的找到的线路，没有自己再协商一遍。
        self.assertEqual([m for m, u in sent if u == "waiter"], ["chat", "responses"])

    def test_waiter_reprobes_when_the_leader_hits_a_passing_failure(self) -> None:
        calls = {"responses": 0}
        lock = threading.Lock()
        # 先发的那个要等「等的那个」试完第一条线路、进了等待才失败：以前靠 sleep 排先后，
        # 运行器一忙，等的那个还没开始等，先发的就已经失败了，它照收失败（macOS 打包 2026-12-14）。
        waiter_tried_first_route = threading.Event()

        def send(route, api_key, payload, budget):
            budget.take()
            is_waiter = '"waiter"' in json.dumps(payload, ensure_ascii=False)
            if route.mode == "chat":
                time.sleep(0.1)
                if is_waiter:
                    waiter_tried_first_route.set()
                raise self._status(route, 404, {"error": {"message": "unknown endpoint"}})
            with lock:
                calls["responses"] += 1
                first = calls["responses"] == 1
            if first:
                waiter_tried_first_route.wait(2)
                time.sleep(0.1)
                raise self._status(route, 503, {"error": {"message": "busy"}})
            return "OK"

        with patch.object(transport, "_send", side_effect=send), \
                patch.object(transport, "REPROBE_SPREAD_SECONDS", 0.05), ThreadPoolExecutor(2) as pool:
            leader = pool.submit(_ask, "https://service.test/v1", user="leader", api_mode="auto")
            time.sleep(0.02)
            waiter = pool.submit(_ask, "https://service.test/v1", user="waiter", api_mode="auto")
            with self.assertRaises(httpx.HTTPStatusError) as caught:
                leader.result(3)
            self.assertEqual(waiter.result(3)[0], "OK")
        self.assertEqual(caught.exception.response.status_code, 503)

    def test_waiter_still_shares_a_rejected_key(self) -> None:
        calls = 0
        lock = threading.Lock()

        def send(route, api_key, payload, budget):
            nonlocal calls
            budget.take()
            with lock:
                calls += 1
            if route.mode == "chat":
                time.sleep(0.1)
                raise self._status(route, 404, {"error": {"message": "unknown endpoint"}})
            time.sleep(0.1)
            raise self._status(route, 401, {"error": {"message": "bad key"}})

        with patch.object(transport, "_send", side_effect=send), ThreadPoolExecutor(2) as pool:
            leader = pool.submit(_ask, "https://service.test/v1", user="leader", api_mode="auto")
            time.sleep(0.02)
            waiter = pool.submit(_ask, "https://service.test/v1", user="waiter", api_mode="auto")
            for future in (leader, waiter):
                with self.assertRaises(httpx.HTTPStatusError) as caught:
                    future.result(3)
                self.assertEqual(caught.exception.response.status_code, 401)
        # 先发的：chat 404 + responses 401；等的：只试了第一条线路一次，然后照收「密钥被拒」。
        self.assertEqual(calls, 3)


if __name__ == "__main__":
    unittest.main()
