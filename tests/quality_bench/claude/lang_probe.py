"""查「中译法整段译成英语」用的小实验，和 bench.py 共用转发站、账本。不合进 main。

    python3 lang_probe.py trace  --repo 仓库 [--fake]   # 三个版本真翻三份样本，留下请求和回答
    python3 lang_probe.py fix    --repo 仓库 [--fake]   # 全部样本翻两遍，请求最后补一句译文语言
    python3 lang_probe.py replay --repo 仓库 [--fake]   # 把留下的翻译请求改一处重发，数译成英语的批

样本都是仓库里的合成样本，所以请求和回答可以留在结果里。这里另有一道 2 美元的上限。
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench

DOCS = ["zh-c2", "zh-a1", "zh-l1"]
MID_REF = "v11.4.2"
START, BUDGET = 2.52, 2.0  # 全量测试结束时已花的，和这次最多再花的
TRACE_RUNS = [("new", "probe-new-1"), ("mid", "probe-mid-1"), ("old", "probe-old-1"),
              ("new", "probe-new-2"), ("mid", "probe-mid-2"), ("mid", "probe-mid-3")]


def prepare_mid(repo: Path) -> None:
    folder = bench.HOME / "mid"
    if not folder.exists():
        bench.sh("git", "-C", repo, "fetch", "-q", "origin", f"refs/tags/{MID_REF}:refs/tags/{MID_REF}")
        bench.sh("git", "-C", repo, "worktree", "add", "-q", "--detach", folder, MID_REF)
    shutil.rmtree(folder / "tests/quality_bench", ignore_errors=True)
    shutil.copytree(bench.HOME / "new/tests/quality_bench", folder / "tests/quality_bench",
                    ignore=shutil.ignore_patterns("results", "__pycache__"))
    shutil.copy(bench.HOME / "new/agent/testing/seed_test_model.py", folder / "agent/testing/seed_test_model.py")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["trace", "replay", "fix"])
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--fake", action="store_true")
    parser.add_argument("--times", type=int, default=8)
    args = parser.parse_args()
    base = bench.area(args.fake)
    out = base / "lang-probe"
    out.mkdir(parents=True, exist_ok=True)
    (base / "STOPPED").unlink(missing_ok=True)
    prepare_mid(args.repo.resolve())
    token = secrets.token_hex(24)
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(("TRANSLATOR_", "QUALITY_BENCH_", "ANTHROPIC_", "RELAY_", bench.KEY_ENV))}
    clean.update(BENCH_GATEWAY_TOKEN=token, BENCH_MODEL=bench.MODEL, PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
    ready = base / "gateway.port"
    ready.unlink(missing_ok=True)
    python = str(bench.python_of("new"))
    key = {bench.KEY_ENV: os.environ[bench.KEY_ENV]} if os.environ.get(bench.KEY_ENV) and not args.fake else {}
    gateway = subprocess.Popen(
        [python, str(bench.HERE / "gateway.py"), "--ledger", str(base / "ledger.jsonl"), "--ready", str(ready),
         "--cap", str(min(bench.CAP, START + BUDGET))] + ["--fake"] * args.fake,
        env={**clean, "PYTHONPATH": str(bench.HOME / "new"), "BENCH_TRACE": str(out / "trace.jsonl"), **key},
        stdin=subprocess.DEVNULL)
    try:
        for _ in range(240):
            if ready.exists() or gateway.poll() is not None:
                break
            time.sleep(0.5)
        if not ready.exists():
            raise SystemExit("转发站没起来")
        proxy = f"http://127.0.0.1:{ready.read_text()}"
        env = {k: v for k, v in clean.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
        env.update({name: proxy for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")})
        scratch = base / "scratch-app-data"
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir()
        env["TRANSLATOR_APP_DATA_DIR"] = str(scratch)
        if args.action == "replay":
            return subprocess.run([python, str(bench.HERE / "lang_replay.py"), str(out), str(args.times)], env=env, check=False).returncode

        jobs = [("new", "probe-fix-1"), ("new", "probe-fix-2")] if args.action == "fix" else TRACE_RUNS
        docs = bench.DOCS if args.action == "fix" else DOCS

        def one(job):
            kind, label = job
            app = bench.HOME / kind
            runner = str(bench.python_of("old" if kind == "old" else "new"))
            return subprocess.run([runner, str(bench.HERE / "worker.py"), "--app", str(app), "--out", str(out), "run", label,
                                   "--docs", *docs], env=env, cwd=app, stdin=subprocess.DEVNULL, check=False).returncode

        with ThreadPoolExecutor(3) as pool:
            codes = list(pool.map(one, jobs))
        print("退出码", codes)
        return int(any(codes))
    finally:
        gateway.terminate()
        gateway.wait(timeout=10)
        print(bench.cost_table(base))


if __name__ == "__main__":
    sys.exit(main())
