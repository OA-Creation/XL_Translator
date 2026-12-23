"""PR #951 的新旧对比：两个提交同时各翻一遍样本，请求都经过这里的转发站记账，到上限就停。不合进 main。

    python3 luna_ab.py --repo 仓库 --old 提交 --new 提交 --name small --docs zh-a2 [--cap 2.7] [--fake]

转发站只听本机，密钥只在这个进程里；翻译进程拿到的是一次性口令。按 OpenAI 公开价记账（中转站实际收费查不到）。
"""

from __future__ import annotations

import argparse
import collections
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HOST = "relay-bench.invalid"
PRICE = {"luna": (0.10, 0.01, 0.50), "terra": (1.00, 0.05, 5.00)}  # 输入、命中缓存、输出，美元 / 百万 token
KEYS = {"luna": "RELAY_LUNA_API_KEY", "terra": "RELAY_TERRA_API_KEY"}
MODELS = {"gpt-6-luna": "luna", "gpt-6.1-terra": "terra"}
OUT_GUESS = {"luna": 3000, "terra": 3000}  # 预留用
NO_MONEY = re.compile(r"insufficient|quota|balance|billing|余额|额度|欠费", re.IGNORECASE)


class Ledger:
    def __init__(self, folder: Path, cap: float) -> None:
        self.path, self.stop_file, self.cap = folder / "ledger.jsonl", folder / "STOPPED", cap
        self.lock, self.spent, self.held = threading.Lock(), 0.0, 0.0
        if self.path.exists():
            self.spent = sum(json.loads(line)["usd"] for line in self.path.read_text(encoding="utf-8").splitlines())

    def stop(self, why: str) -> None:
        if not self.stop_file.exists():
            self.stop_file.write_text(why + "\n", encoding="utf-8")
            print("停：" + why, flush=True)

    def reserve(self, usd: float) -> bool:
        with self.lock:
            if self.stop_file.exists():
                return False
            if self.spent + self.held + usd > self.cap:
                self.stop(f"已记 {self.spent:.2f} 美元，下一次可能超过 {self.cap} 美元")
                return False
            self.held += usd
            return True

    def settle(self, held: float, row: dict) -> None:
        with self.lock:
            self.held -= held
            self.spent += row["usd"]
            with open(self.path, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def usage_in(data: bytes) -> dict | None:
    """普通回答或流式回答里最后一次报的用量。"""
    found = None
    text = data.decode("utf-8", "replace")
    chunks = [text] if text.lstrip().startswith("{") else [x[5:] for x in text.splitlines() if x.startswith("data:")]
    for chunk in chunks:
        try:
            body = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(body, dict):
            usage = body.get("usage") or (body.get("response") or {}).get("usage")
            found = usage if isinstance(usage, dict) else found
    return found


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        return

    def refuse(self, status: int, message: str) -> None:
        data = json.dumps({"error": {"message": message, "type": "bench_gateway"}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_CONNECT(self) -> None:
        self.refuse(403, "bench gateway: https tunnel refused")

    def do_GET(self) -> None:
        self.refuse(404, "bench gateway: not served")

    def do_POST(self) -> None:
        import httpx

        srv = self.server
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        token, _, arm = (self.headers.get("Authorization") or "").removeprefix("Bearer ").partition(".")
        if not hmac.compare_digest(token.encode(), srv.token.encode()):
            return self.refuse(401, "bench gateway: wrong token")
        url = urlsplit(self.path)
        if url.hostname != HOST or url.path not in ("/v1/chat/completions", "/v1/responses"):
            return self.refuse(404, "bench gateway: not served")
        kind = MODELS.get(json.loads(raw).get("model"))
        if not kind:
            return self.refuse(403, "bench gateway: model not allowed")
        price = PRICE[kind]
        guess_in = len(raw) // 2 + 4000
        held = (guess_in * price[0] + OUT_GUESS[kind] * price[2]) / 1e6
        if not srv.ledger.reserve(held):
            return self.refuse(403, "bench gateway: stopped at the spending limit")
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "authorization", "content-length", "connection", "proxy-connection",
                                        "accept-encoding", "transfer-encoding")}
        headers.update({"Authorization": f"Bearer {srv.keys[kind]}", "Accept-Encoding": "identity"})
        status, kept, started = 599, b"", False
        try:
            with srv.client.stream("POST", srv.upstream + url.path.removeprefix("/v1"), content=raw, headers=headers) as reply:
                status = reply.status_code
                self.send_response(status)
                for name in ("content-type", "retry-after"):
                    if reply.headers.get(name):
                        self.send_header(name, reply.headers[name])
                self.end_headers()  # 不写长度，以关闭连接结束，流式照样一段段给
                started = True
                for part in reply.iter_bytes():
                    kept += part
                    try:
                        self.wfile.write(part)
                        self.wfile.flush()
                    except OSError:
                        pass  # 软件先断开了；接着读完，好记上用量
        except httpx.HTTPError as error:
            status = 598
            print("转发出错：", type(error).__name__, flush=True)
            if not started:
                self.refuse(502, "bench gateway: relay not reachable")
        usage = usage_in(kept) or {}
        got_in = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        got_out = usage.get("completion_tokens") or usage.get("output_tokens") or 0
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
        cached = min(got_in, details.get("cached_tokens") or 0)
        usd = ((got_in - cached) * price[0] + cached * price[1] + got_out * price[2]) / 1e6
        note = ""
        if not usage and status in (200, 598):
            usd, note = held, "没报用量，按预留算"
        srv.ledger.settle(held, {"arm": arm, "model": kind, "status": status, "in": got_in, "cached": cached,
                                 "out": got_out, "usd": usd, **({"note": note} if note else {})})
        if status == 402 or status in (400, 401, 403, 429) and NO_MONEY.search(kept.decode("utf-8", "replace")):
            srv.ledger.stop(f"中转站说额度或余额不够（HTTP {status}）")


def table(folder: Path) -> str:
    sums: dict = collections.defaultdict(collections.Counter)
    path = folder / "ledger.jsonl"
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
        row = json.loads(line)
        c = sums[row["arm"], row["model"]]
        c.update({k: row[k] for k in ("in", "cached", "out", "usd")})
        c["calls"] += 1
        c["failed"] += row["status"] != 200
        c["guessed"] += "note" in row
    lines = ["| 部分 | 模型 | 请求 | 失败 | 没报用量 | 输入 | 其中命中缓存 | 输出 | 公开价折算美元 |", "|---|---|---|---|---|---|---|---|---|"]
    lines += [f"| {a} | {m} | {c['calls']} | {c['failed']} | {c['guessed']} | {c['in']:,} | {c['cached']:,} | {c['out']:,} | {c['usd']:.3f} |"
              for (a, m), c in sorted(sums.items())]
    return "\n".join(lines + ["", f"合计 {sum(c['usd'] for c in sums.values()):.3f} 美元"])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--old", required=True)
    parser.add_argument("--new", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--docs", nargs="+", required=True)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--cap", type=float, default=2.7)
    parser.add_argument("--fake", action="store_true")
    args = parser.parse_args()
    import httpx

    home = args.home.resolve()
    out = home / "luna-ab"  # 账本跨小样本和全量累计
    out.mkdir(parents=True, exist_ok=True)
    (out / "STOPPED").unlink(missing_ok=True)
    for arm, commit in (("old", args.old), ("new", args.new)):
        folder = home / f"ab-{arm}"
        if not folder.exists():
            subprocess.run(["git", "-C", str(args.repo), "worktree", "add", "-q", "--detach", str(folder), commit], check=True)
    # 尺子两边用同一份
    shutil.rmtree(home / "ab-new/tests/quality_bench")
    shutil.copytree(home / "ab-old/tests/quality_bench", home / "ab-new/tests/quality_bench",
                    ignore=shutil.ignore_patterns("results", "__pycache__"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.token = secrets.token_hex(24)
    server.ledger = Ledger(out, args.cap)
    fake = None
    if args.fake:
        sys.path.insert(0, str(home / "ab-old"))
        from tests.quality_bench.fake_model import FakeModelServer

        fake = FakeModelServer().__enter__()
        server.upstream, server.keys = fake.base_url, {"luna": "x", "terra": "x"}
    else:
        server.upstream = os.environ.pop("RELAY_BASE_URL").strip().rstrip("/")
        server.keys = {kind: os.environ.pop(name).strip() for kind, name in KEYS.items()}
    server.client = httpx.Client(timeout=httpx.Timeout(300, connect=15), limits=httpx.Limits(max_connections=200),
                                 trust_env=not args.fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proxy = f"http://127.0.0.1:{server.server_address[1]}"
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("RELAY_", "ANTHROPIC_", "BENCH_", "TRANSLATOR_"))
             and k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    clean.update({k: proxy for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")})
    procs = []
    for arm in ("old", "new"):
        app = home / f"ab-{arm}"
        scratch = home / f"scratch-{arm}"
        scratch.mkdir(exist_ok=True)
        key = f"{server.token}.{args.name}-{arm}"
        env = {**clean, "RELAY_BASE_URL": f"http://{HOST}/v1", "RELAY_LUNA_API_KEY": key, "RELAY_TERRA_API_KEY": key,
               "TRANSLATOR_APP_DATA_DIR": str(scratch), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}
        procs.append(subprocess.Popen([sys.executable, "-m", "tests.quality_bench", "run", "--label", f"{args.name}-{arm}",
                                       "--workers", "4", "--docs", *args.docs], cwd=app, env=env, stdin=subprocess.DEVNULL))
    while any(p.poll() is None for p in procs):
        time.sleep(2)
        if (out / "STOPPED").exists():
            for p in procs:
                p.terminate()
            break
    codes = [p.wait() for p in procs]
    for arm in ("old", "new"):
        saved = home / f"ab-{arm}/tests/quality_bench/results/runs/{args.name}-{arm}.json"
        if saved.exists():
            shutil.copy(saved, out)
    server.shutdown()
    (out / "用量.md").write_text(table(out) + "\n", encoding="utf-8")
    print(table(out))
    print("退出码", codes)
    return 3 if (out / "STOPPED").exists() else int(any(codes))


if __name__ == "__main__":
    sys.exit(main())
