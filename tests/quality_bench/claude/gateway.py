"""本机转发站：把软件和裁判的 Claude 请求转给 Anthropic 官方接口，顺便记账、到上限就停。

为什么要它：
- key 只给这个进程，不写进软件的设置文件、翻译进程的环境变量或日志；
- 新旧两版软件都不用改代码，请求内容原样转发；
- 每次请求先按最坏情况预留费用，预留后会超过上限就不发，所以不会冲过上限。

只听 127.0.0.1，要带本次随机口令，只放行指定的一个模型。账本只记次数、token、金额，不记原文、译文和 key。
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HOST = "claude-bench.invalid"  # 不存在的域名：请求只能经 HTTP_PROXY 到这里，软件也不会当成「本机模型」降速
UPSTREAM = "https://api.anthropic.com"
MODEL = "claude-haiku-5-5"
# 美元 / 百万 token，https://platform.claude.com/docs/en/about-claude/pricing （2026-12-23 查）
PRICE = {"in": 0.10, "write": 0.125, "read": 0.01, "out": 0.50}
LONG_PROMPT, LONG_FACTOR = 100_000, 5  # 提示超过 10 万 token，整次贵 5 倍
KEY_ENV = "BENCH_ANTHROPIC_KEY"
KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT = "translator-claude-quality-test", "translator-test"
RETRY_STATUS = {429, 500, 502, 503, 529}
RETRY_SECONDS = 60  # 忙的时候在这里等着重试的总时长；软件一次请求最多等 120 秒


def read_key() -> str:
    """GitHub Actions 上由步骤的环境变量给；Mac 上从钥匙串读。"""
    key = os.environ.pop(KEY_ENV, "").strip()
    if key:
        return key
    keychain = os.environ.get("KEYCHAIN_FILE") or str(Path.home() / "Library/Keychains/login.keychain-db")
    done = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w", keychain],
        capture_output=True, text=True, timeout=30, check=False,
    )
    key = done.stdout.strip()
    if done.returncode != 0 or not key:
        raise SystemExit("钥匙串里没有测试 key，或钥匙串锁着。先让 maple 运行 claude_key.sh。")
    return key


def cost_of(usage: dict) -> float:
    fresh = int(usage.get("input_tokens") or 0)
    write = int(usage.get("cache_creation_input_tokens") or 0)
    read = int(usage.get("cache_read_input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    dollars = (fresh * PRICE["in"] + write * PRICE["write"] + read * PRICE["read"] + out * PRICE["out"]) / 1e6
    return dollars * (LONG_FACTOR if fresh + write + read > LONG_PROMPT else 1)


def worst_case(body: bytes, max_tokens: int) -> float:
    tokens = len(body) * 0.6 + 500  # 汉字 3 字节按 1.8 token，英文按实际的两倍算
    dollars = (tokens * PRICE["write"] + max_tokens * PRICE["out"]) / 1e6
    return dollars * (LONG_FACTOR if tokens > LONG_PROMPT else 1)


class Ledger:
    """逐行追加、每行落盘。预留了没结清的（中途断电、被杀）按预留全额算。"""

    def __init__(self, path: Path, cap: float) -> None:
        self.path, self.cap = path, cap
        self.stop_file = path.with_name("STOPPED")
        self.lock = threading.Lock()
        self.spent, self.open, self.serial = 0.0, {}, 0
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # 断电时写了一半的最后一行
                self.serial = max(self.serial, row["id"])
                if row["kind"] == "reserve":
                    self.open[row["id"]] = row["usd"]
                else:
                    self.open.pop(row["id"], None)
                    self.spent += row["usd"]
            self.spent += sum(self.open.values())
            for number, usd in list(self.open.items()):
                self._write({"kind": "settle", "id": number, "usd": usd, "tag": "unfinished", "status": "unknown"})
            self.open.clear()
        self.stream = None

    def _write(self, row: dict) -> None:
        with open(self.path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": round(time.time(), 1), **row}, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def reserve(self, usd: float) -> int | None:
        with self.lock:
            if self.stop_file.exists():
                return None
            if self.spent + sum(self.open.values()) + usd > self.cap:
                self.stop_file.write_text(f"已用 {self.spent:.2f} 美元，下一次请求可能超过上限 {self.cap:.2f}，已停。\n",
                                          encoding="utf-8")
                return None
            self.serial += 1
            self.open[self.serial] = usd
            self._write({"kind": "reserve", "id": self.serial, "usd": usd})
            return self.serial

    def settle(self, number: int, usd: float, **info) -> None:
        with self.lock:
            self.open.pop(number, None)
            self.spent += usd
            self._write({"kind": "settle", "id": number, "usd": usd, **info})


def fake_reply(payload: dict) -> tuple[int, bytes]:
    from tests.quality_bench.fake_model import _answer

    system = payload.get("system") or ""
    if isinstance(system, list):
        system = "\n\n".join(block["text"] for block in system)
    user = payload["messages"][0]["content"]
    if "【条目 " in user:
        import re

        text = json.dumps([{"id": i, "better": "平", "reason": "假模型"} for i in re.findall(r"【条目 (\d+)】", user)],
                          ensure_ascii=False)
    else:
        text = _answer(system, user)
    return 200, json.dumps({
        "id": "fake", "type": "message", "role": "assistant", "model": payload["model"], "stop_reason": "end_turn",
        "content": [{"type": "thinking", "thinking": "", "signature": "fake"}, {"type": "text", "text": text}],
        "usage": {"input_tokens": len(user), "cache_creation_input_tokens": 0, "cache_read_input_tokens": len(system),
                  "output_tokens": len(text)},
    }, ensure_ascii=False).encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        return

    def _send(self, status: int, data: bytes, retry_after: str = "") -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if retry_after:
                self.send_header("Retry-After", retry_after)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # 软件先断开了；费用照样已经记上

    def _refuse(self, status: int, message: str) -> None:
        self._send(status, json.dumps({"type": "error", "error": {"type": "bench_gateway", "message": message}},
                                      ensure_ascii=False).encode())

    def do_CONNECT(self) -> None:
        self._refuse(403, "bench gateway: https tunnel refused")

    def do_GET(self) -> None:
        self._refuse(404, "bench gateway: not served")

    def do_POST(self) -> None:
        srv = self.server
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = urlsplit(self.path)
        token, _, tag = (self.headers.get("x-api-key") or "").partition(".")
        if not hmac.compare_digest(token.encode(), srv.token.encode()):
            return self._refuse(401, "bench gateway: wrong token")
        if (url.hostname or HOST) != HOST or url.path != "/v1/messages":
            return self._refuse(404, "bench gateway: not served")
        try:
            payload = json.loads(raw)
            max_tokens = int(payload["max_tokens"])
        except (ValueError, KeyError, TypeError):
            return self._refuse(400, "bench gateway: bad request")
        if tag.startswith("probe-fix-"):
            raw = with_language_line(payload, raw)
        if payload.get("model") != MODEL or payload.get("stream"):
            return self._refuse(403, "bench gateway: only the test model, no streaming")
        with srv.slots:
            number = srv.ledger.reserve(worst_case(raw, max_tokens))
            if number is None:
                # 403 在两版软件里都不重试；软件会把这些句子留原文，所以这份样本作废、续跑时重翻。
                return self._refuse(403, "bench gateway: stopped at the spending limit")
            status, data, retry_after, tries = self._forward(raw, payload)
        info = {"tag": tag, "status": status, "tries": tries}
        usd = 0.0
        if status == 200:
            try:
                reply = json.loads(data)
                usage = reply["usage"]
                usd = cost_of(usage)
                info.update(stop=reply.get("stop_reason"), **{k: int(usage.get(v) or 0) for k, v in (
                    ("in", "input_tokens"), ("write", "cache_creation_input_tokens"),
                    ("read", "cache_read_input_tokens"), ("out", "output_tokens"))})
            except (ValueError, KeyError, TypeError):
                usd = worst_case(raw, max_tokens)
                info["note"] = "no usage, charged worst case"
        elif status == 504:  # 等不到回答：可能已经计费，按最坏算
            usd = worst_case(raw, max_tokens)
        elif status in (400, 401, 403, 404):
            try:  # 官方报错的种类和说明，不含请求内容
                info["error"] = str(json.loads(data)["error"]["message"])[:200]
            except (ValueError, KeyError, TypeError):
                pass
        srv.ledger.settle(number, usd, **info)
        if status == 200 and tag.startswith("probe-") and os.environ.get("BENCH_TRACE"):
            # 只给 lang_probe.py 用：样本是合成的，留下请求和回答（不含请求头，也就没有口令和 key）。
            with srv.ledger.lock, open(os.environ["BENCH_TRACE"], "a", encoding="utf-8") as stream:
                stream.write(json.dumps({"tag": tag, "request": payload, "reply": json.loads(data)["content"]},
                                        ensure_ascii=False) + "\n")
        self._send(status, data, retry_after)

    def _forward(self, raw: bytes, payload: dict) -> tuple[int, bytes, str, int]:
        srv = self.server
        if srv.client is None:
            status, data = fake_reply(payload)
            return status, data, "", 1
        import httpx

        headers = {"x-api-key": srv.key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        deadline = time.monotonic() + RETRY_SECONDS
        tries = 0
        while True:
            tries += 1
            wait = min(2.0 ** tries, 15)
            try:
                reply = srv.client.post(f"{UPSTREAM}/v1/messages", content=raw, headers=headers)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                status, data, retry_after = 503, b'{"type":"error","error":{"type":"bench_gateway","message":"cannot connect"}}', ""
            except httpx.HTTPError:
                return 504, b'{"type":"error","error":{"type":"bench_gateway","message":"no answer"}}', "", tries
            else:
                status, data, retry_after = reply.status_code, reply.content, reply.headers.get("retry-after", "")
                try:
                    wait = max(wait, float(retry_after))
                except ValueError:
                    pass
            if status not in RETRY_STATUS or time.monotonic() + wait > deadline:
                return status, data, retry_after, tries
            time.sleep(wait)


def with_language_line(payload: dict, raw: bytes) -> bytes:
    """lang_probe.py fix 用：翻译请求的最后补一句译文语言，等于先试改法甲，不动软件代码。"""
    system = payload.get("system")
    blocks = [{"type": "text", "text": system}] if isinstance(system, str) else list(system or [])
    found = re.search(r"你的任务是将以下 JSON 数组中[^\n]*?翻译为([^，。\n]+)[，。]", "\n".join(b["text"] for b in blocks))
    if not found:
        return raw
    name = found.group(1)
    other = "别的语言" if name in ("英文", "英语") else "英文或别的语言"
    blocks.append({"type": "text", "text": f"译文语言：{name}。这一批的每一条译文都必须写成{name}，不要写成{other}。"})
    payload["system"] = blocks
    return json.dumps(payload, ensure_ascii=False).encode()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--ready", type=Path, required=True, help="启动好后把端口写进这个文件")
    parser.add_argument("--cap", type=float, required=True)
    parser.add_argument("--slots", type=int, default=12, help="同时最多几个请求；这把 key 也给 PR 检查用，别占满")
    parser.add_argument("--fake", action="store_true")
    args = parser.parse_args()
    server = Server(("127.0.0.1", 0), Handler)
    server.token = os.environ["BENCH_GATEWAY_TOKEN"]
    server.slots = threading.BoundedSemaphore(args.slots)
    server.client = server.key = None
    if not args.fake:
        import httpx

        server.key = read_key()
        server.client = httpx.Client(timeout=httpx.Timeout(110, connect=10),
                                     limits=httpx.Limits(max_connections=args.slots + 4))
        # 不花钱的检查：key 能不能用、模型在不在。
        try:
            reply = server.client.get(f"{UPSTREAM}/v1/models/{MODEL}",
                                      headers={"x-api-key": server.key, "anthropic-version": "2023-06-01"})
        except httpx.HTTPError as error:
            raise SystemExit(f"连不上 Anthropic：{type(error).__name__}") from None
        if reply.status_code != 200:
            raise SystemExit(f"key 或模型检查没过：HTTP {reply.status_code}")
    server.ledger = Ledger(args.ledger, args.cap)
    tmp = args.ready.with_suffix(".tmp")
    tmp.write_text(str(server.server_address[1]), encoding="utf-8")
    tmp.replace(args.ready)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
