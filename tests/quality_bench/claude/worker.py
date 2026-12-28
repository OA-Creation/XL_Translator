# ruff: noqa: E402
"""在一个版本的检出目录里翻一遍样本，或者做盲评。由 bench.py 调用。

用仓库自己的尺子（tests/quality_bench），只在本进程里换三处，不改仓库文件：
连接改成软件自带的「Anthropic · Claude」；每份样本翻完就存盘，中断后只补没翻的；裁判走同一个转发站。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--app", type=Path, required=True)
parser.add_argument("--out", type=Path, required=True)
parser.add_argument("--workers", type=int, default=4)
parser.add_argument("--docs", nargs="*", required=True)
parser.add_argument("--action", nargs="+", required=True, help="run 名字 或 judge 旧 新")

args = parser.parse_args()
args.action, *args.labels = args.action
os.chdir(args.app)
sys.path.insert(0, str(args.app))

from tests.quality_bench import __main__ as bench
from tests.quality_bench import runner

MODEL = os.environ["BENCH_MODEL"]
JUDGE = os.environ["BENCH_JUDGE"]
TOKEN = os.environ["BENCH_GATEWAY_TOKEN"]
BASE = "http://claude-bench.invalid/v1"
STOP = args.out.parent / "STOPPED"
bench.RESULTS = args.out

if Path(runner.ROOT).resolve() != args.app.resolve():
    raise SystemExit(f"尺子不是从 {args.app} 载入的")


# 图像模型默认跟随翻译模型，而 Claude 不能生成图片，软件会直接拒绝翻 PDF。这几份 PDF 样本只走原位替换、
# 用不到图像模型，所以给图像用途填一个连不通的占位连接（以前的批测里它也是翻不了图的中转站连接）。
IMAGE_ROLE = """
from settings import AppSettings, load_settings, save_key, save_settings
s = load_settings()
for role in (s.image_model_role, s.pdf_review_model_role):
    role.source_role, role.mode, role.cloud_provider = "independent", "cloud", "custom_openai"
    role.cloud_base_url, role.cloud_model, role.connections = "http://not-tested.invalid/v1", "not-tested", []
save_settings(AppSettings(**s.model_dump()))
save_key("custom_openai", "not-a-key", "http://not-tested.invalid/v1")
"""


def seed(app_data, env, *, model, cleaner, base_url, concurrency) -> None:
    command = [sys.executable, "agent/testing/seed_test_model.py", "--target", str(app_data), "--provider", "claude",
               "--model", model, "--base-url", base_url, "--key-env", runner.KEY_ENV,
               "--cleaner-model", cleaner, "--cleaner-key-env", runner.JUDGE_KEY_ENV]
    done = subprocess.run(command, cwd=runner.ROOT, env=env, capture_output=True, text=True, timeout=120, check=False)
    if done.returncode == 0:
        done = subprocess.run([sys.executable, "-c", IMAGE_ROLE], cwd=runner.ROOT, capture_output=True, text=True,
                              env={**env, "TRANSLATOR_APP_DATA_DIR": str(app_data)}, timeout=120, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"seeding failed: {done.stderr[-800:]}")


original_run_job = runner.run_job


def run_job(doc, target, **kwargs):
    path = args.out / "jobs" / LABEL / f"{doc.id}@{target}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    if STOP.exists():
        return {"doc": doc.id, "target": target, "direction": runner.direction(doc.source, target), "ok": False,
                "error": "stopped at the spending limit", "elapsed_sec": 0}
    job = original_run_job(doc, target, **kwargs)
    if STOP.exists():  # 翻到一半停的：里面有留原文的句子，不能算
        job = {**job, "ok": False, "error": "stopped at the spending limit"}
    if job["ok"]:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    return job


def judge_chat(conn):
    import httpx

    client = httpx.Client(timeout=130)

    def chat(system: str, user: str) -> str:
        if STOP.exists():
            raise RuntimeError("stopped at the spending limit")
        reply = client.post(f"{BASE}/messages", headers={"x-api-key": f"{TOKEN}.judge"}, json={
            "model": JUDGE, "max_tokens": 16000, "output_config": {"effort": "high"},
            "system": system, "messages": [{"role": "user", "content": user}],
        })
        reply.raise_for_status()
        body = reply.json()
        if body.get("stop_reason") != "end_turn":
            raise RuntimeError(f"judge stopped: {body.get('stop_reason')}")
        return "".join(block["text"] for block in body["content"] if block.get("type") == "text")

    return chat


runner._seed = seed
runner.run_job = run_job
bench._chat = judge_chat
conn = {"fake": False, "model": MODEL, "judge": JUDGE, "base_url": BASE}


def load(label: str) -> dict:
    return bench.load_run(args.out / "runs" / f"{label}.json")


def check_stop() -> None:
    if STOP.exists():
        print(STOP.read_text(encoding="utf-8").strip())
        sys.exit(3)


if args.action == "run":
    LABEL = args.labels[0]
    if (args.out / "runs" / f"{LABEL}.json").exists():
        sys.exit(0)
    key = f"{TOKEN}.{LABEL}"
    run = runner.run_bench(bench._select(args.docs), label=LABEL, model=MODEL, cleaner=MODEL, base_url=BASE,
                           api_key=key, judge_key=key, workers=args.workers)
    check_stop()
    failed = [name for name, job in run["jobs"].items() if not job["ok"]]
    if failed:
        # 不存这一遍：再运行一次只补这几份。
        print(f"{LABEL}: {len(failed)} 份没翻成：{', '.join(failed)}")
        sys.exit(4)
    runner.save_run(run, args.out / "runs")
    bench._print_summary(run, "all")
else:
    old, new = args.labels
    code = 0
    for label in (old, new):
        code = bench._fluctuation(label, [load(f"{label}-{i}") for i in (1, 2, 3)], conn) or code
        check_stop()
    for i in (1, 2, 3):
        for half in ("all", "holdout"):  # 盲评结果有缓存，第二次不再问模型
            bench._compare(load(f"{old}-{i}"), load(f"{new}-{i}"), conn, half, old)
            check_stop()
    sys.exit(5 if code else 0)
