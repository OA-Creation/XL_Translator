"""批大小压力测试（实验 E1 的「格式失败率」那一半，工作包 3b，细则 7.6）。

尺子的样本文件小，一份只有两三批，量不出「格式失败率不超过 1%」。这里把尺子样本的原文
（全部是合成文本）按来源语言连成长串，每一遍打乱段落先后，按某一档的条数和字数切批，
直接交给应用的翻译引擎（和应用里同样的提示词、同样的带编号返回），数每一批第一次回答：

- 格式失败（解析不了、缺一半以上、被截断，同 core.batch_tiers）
- 缺条（缺一两条，靠补问补上的那种）
- 每批用时、每条的输入输出 token

两种批：段落（Word 的档位，第 1 档 8 段 / 1,000 字）和格子（Excel 的档位，第 1 档 20 格 / 1,000 字）。
三个方向：中译英、中译法、法译中。

    python -m tests.quality_bench stress --label e1-luna --tiers 1 2 3 4 5 --batches 40

结果存 ``results/stress/<label>.json``，表格打到标准输出。模型连接同尺子（``RELAY_*`` 环境变量）；
``--fake`` 用本地假模型只验证流程能跑。
"""

from __future__ import annotations

import contextvars
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIRECTIONS = (("zh", "en"), ("zh", "fr"), ("fr", "zh"))
KINDS = {"para": ("word", 8, 1000), "cell": ("excel", 20, 1000)}
DIRECTION_NAMES = {"zh-en": "中译英", "zh-fr": "中译法", "fr-zh": "法译中"}
KIND_NAMES = {"para": "段落", "cell": "格子"}


def corpus(source: str, kind: str) -> list[str]:
    """尺子样本里这个来源语言的原文：段落取 Word 样本，格子取 Excel 样本。"""
    from tests.quality_bench.samples import all_docs

    want = "docx" if kind == "para" else "xlsx"
    texts: list[str] = []
    for doc in all_docs():
        if doc.source == source and doc.base_kind == want:
            texts.extend(unit.text for unit in doc.units() if unit.text.strip())
    return list(dict.fromkeys(texts))


def plan(source: str, kind: str, tier: int, batches: int, seed: int) -> list[list[str]]:
    """切出 ``batches`` 批：原文每一遍打乱先后，接着切，直到够数。"""
    from core.batch_tiers import FixedSizer, text_feed

    _surface, items, chars = KINDS[kind]
    texts = corpus(source, kind)
    rng = random.Random(f"{seed}-{source}-{kind}")
    out: list[list[str]] = []
    while len(out) < batches:
        stream = texts[:]
        rng.shuffle(stream)
        feed = text_feed(stream, sizer=FixedSizer(items, chars, tier))
        for _index, batch, _tier in feed:
            # 一批里同一句只出现一次（应用里也是去重后才分批）。
            out.append(list(dict.fromkeys(batch)))
            if len(out) >= batches:
                break
    return out


def _one_batch(engine, batch: list[str], source: str, target: str, prompt: str) -> dict:
    from core.batch_tiers import watching_batch
    from core.numbered_batch import PartialBatchError

    started = time.monotonic()
    row: dict = {"items": len(batch), "chars": sum(len(t) for t in batch)}
    with watching_batch() as probe:
        try:
            engine.translate_batch(batch, target, prompt, source_lang=source)
            row["still_missing"] = 0
        except PartialBatchError as exc:
            row["still_missing"] = len(exc.missing)
        except Exception as exc:  # noqa: BLE001 - recorded, the run goes on
            row["error"] = type(exc).__name__
            row["error_kind"] = str(getattr(exc, "kind", "") or getattr(exc, "ledger_reason", "") or "")
    row["failed"] = probe.failed
    row["missing"] = probe.missing
    row["truncated"] = probe.truncated
    row["seconds"] = round(time.monotonic() - started, 2)
    return row


def worker(args) -> dict:
    """在已经指向临时 app-data 的进程里跑（settings 在导入时读 app-data 的位置）。"""
    from core.call_ledger import task_ledger
    from core.engine_dispatcher import build_engine, get_system_prompt
    from settings import load_settings

    settings = load_settings()
    engine = build_engine(settings)
    if args.legacy:
        # 旧的字符串数组格式：和本地模型、RETURN_LEGACY 模型一样（engines.base_engine.numbered_for）。
        engine._numbered_return = False
    cells: dict = {}
    for tier in args.tiers:
        for kind in args.kinds:
            surface = KINDS[kind][0]
            for source, target in DIRECTIONS:
                prompt = get_system_prompt(settings, target_lang=target, source_lang=source, page_key=surface)
                batches = plan(source, kind, tier, args.batches, args.seed)
                with task_ledger() as ledger:
                    context = contextvars.copy_context()

                    def run(batch, context=context, prompt=prompt, source=source, target=target):
                        return context.copy().run(_one_batch, engine, batch, source, target, prompt)

                    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                        rows = list(pool.map(run, batches))
                    usage = ledger.summary()
                key = f"t{tier}|{kind}|{source}-{target}"
                cells[key] = {
                    "tier": tier,
                    "kind": kind,
                    "direction": f"{source}-{target}",
                    "rows": rows,
                    "calls": usage.get("calls"),
                    "input_tokens": usage.get("input_tokens"),
                    "output_tokens": usage.get("output_tokens"),
                }
                print(f"  {key}: {_line(cells[key])}", flush=True)
    return cells


def _stats(cell: dict) -> dict:
    rows = cell["rows"]
    judged = [r for r in rows if r.get("failed") is not None]
    items = sum(r["items"] for r in rows) or 1
    secs = sorted(r["seconds"] for r in rows)
    return {
        "batches": len(rows),
        "judged": len(judged),
        "failed": sum(1 for r in judged if r["failed"]),
        "truncated": sum(1 for r in rows if r.get("truncated")),
        "gap_batches": sum(1 for r in rows if r.get("missing")),
        "missing_items": sum(r.get("missing") or 0 for r in rows),
        "still_missing": sum(r.get("still_missing") or 0 for r in rows),
        "errors": sum(1 for r in rows if r.get("error")),
        "items": items,
        "median_seconds": secs[len(secs) // 2] if secs else 0,
        "calls": cell.get("calls"),
        "in_per_item": round((cell.get("input_tokens") or 0) / items, 1),
        "out_per_item": round((cell.get("output_tokens") or 0) / items, 1),
    }


def _line(cell: dict) -> str:
    s = _stats(cell)
    return (
        f"{s['batches']} 批，格式失败 {s['failed']}/{s['judged']}，截断 {s['truncated']}，"
        f"缺条的批 {s['gap_batches']}（{s['missing_items']} 条，补完仍缺 {s['still_missing']}），"
        f"出错 {s['errors']}，每批中位 {s['median_seconds']} 秒，"
        f"每条 token 入 {s['in_per_item']} 出 {s['out_per_item']}，请求 {s['calls']} 次"
    )


def table(result: dict) -> str:
    lines = [
        f"# 批大小压力测试 {result['label']}（{result['model']}，返回格式 {result['format']}）",
        "",
        "| 档 | 批 | 方向 | 批数 | 格式失败 | 截断 | 缺条的批 | 缺的条 | 补完仍缺 | 出错 | 每批中位秒 | 每条 token 入/出 | 请求 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for cell in result["cells"].values():
        s = _stats(cell)
        lines.append(
            f"| {cell['tier']} | {KIND_NAMES[cell['kind']]} | {DIRECTION_NAMES[cell['direction']]} | {s['batches']} |"
            f" {s['failed']}/{s['judged']} | {s['truncated']} | {s['gap_batches']} | {s['missing_items']} |"
            f" {s['still_missing']} | {s['errors']} | {s['median_seconds']} | {s['in_per_item']}/{s['out_per_item']} |"
            f" {s['calls']} |"
        )
    return "\n".join(lines) + "\n"


def run_stress(args, conn: dict, out_dir: Path) -> dict:
    """在临时 app-data 里配好模型，起一个子进程跑 ``worker``，存结果。"""
    from tests.quality_bench.fake_model import FakeModelServer
    from tests.quality_bench.runner import KEY_ENV, _seed

    with tempfile.TemporaryDirectory(prefix="qb-stress-") as tmp, FakeModelServer() as fake_server:
        app_data = Path(tmp) / "app-data"
        env = {**os.environ, "TRANSLATOR_APP_DATA_DIR": str(app_data)}
        if conn.get("fake"):
            model, base_url = "fake-model", fake_server.base_url
            env[KEY_ENV] = "sk-fake"
        else:
            model, base_url = conn["model"], conn["base_url"]
            env[KEY_ENV] = conn["api_key"]
        _seed(app_data, env, model=model, cleaner="", base_url=base_url, concurrency=args.concurrency)
        out = Path(tmp) / "cells.json"
        cmd = [sys.executable, "-m", "tests.quality_bench.batch_stress", "--out", str(out),
               "--tiers", *map(str, args.tiers), "--kinds", *args.kinds,
               "--batches", str(args.batches), "--seed", str(args.seed), "--concurrency", str(args.concurrency),
               *(["--legacy"] if args.legacy else [])]
        subprocess.run(cmd, cwd=ROOT, env=env, check=True, timeout=4 * 3600)
        cells = json.loads(out.read_text(encoding="utf-8"))
    result = {
        "label": args.label,
        "model": model,
        "format": "legacy" if args.legacy else "numbered",
        "tiers": args.tiers,
        "batches_per_cell": args.batches,
        "seed": args.seed,
        "cells": cells,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{args.label}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / f"{args.label}.md").write_text(table(result), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--tiers", nargs="+", type=int, default=[1])
    parser.add_argument("--kinds", nargs="+", default=list(KINDS))
    parser.add_argument("--batches", type=int, default=40)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--legacy", action="store_true")
    args = parser.parse_args(argv)
    cells = worker(args)
    Path(args.out).write_text(json.dumps(cells, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ---------------------------------------------------------------------------
# 质量那一半：只换批的大小，译文过尺子（实验 E1，命令 e1）
# ---------------------------------------------------------------------------
#
# 尺子样本走应用的整套流程时，批是按章节、表格区切的，样本的章节和表格都比第 1 档还小，
# 换档切出来的批完全一样（2026-12-02 用假模型核过：第 1 档和第 3 档请求数都是 116），量不出差别。
# 所以这里绕过整套流程，只留「按档位切批、带编号翻、缺的补问」这一段：每份样本按原文先后、
# 不分章节地按某一档切批，直接交给翻译引擎（应用里同样的提示词加有序组批的说明），译文按
# 样本的单元编号存成尺子的结果文件，检查点、术语、盲评都照尺子的办法算。


def _translate_job(engine, doc, target: str, tier: int) -> dict:
    from core.batch_tiers import FixedSizer, text_feed, watching_batch
    from core.call_ledger import task_ledger
    from core.engine_dispatcher import get_system_prompt
    from core.numbered_batch import PartialBatchError
    from core.unit_order import with_order_note
    from settings import AppSettings
    from tests.quality_bench.score import direction

    started = time.monotonic()
    surface, items, chars = KINDS["para" if doc.base_kind == "docx" else "cell"]
    units = doc.units()
    texts = list(dict.fromkeys(unit.text for unit in units if unit.text.strip()))
    prompt = with_order_note(
        get_system_prompt(AppSettings(), target_lang=target, source_lang=doc.source, page_key=surface)
    )
    job = {"doc": doc.id, "target": target, "direction": direction(doc.source, target), "ok": False}

    def single(text: str) -> str | None:
        try:
            return engine.translate_batch([text], target, prompt, source_lang=doc.source).get(text)
        except Exception:  # noqa: BLE001 - counted as missing
            return None

    def one_batch(batch: list[str]) -> tuple[dict[str, str | None], bool | None]:
        with watching_batch() as probe:
            try:
                got: dict[str, str | None] = dict(engine.translate_batch(batch, target, prompt, source_lang=doc.source))
            except PartialBatchError as exc:
                got = {text: str(value) for text, value in exc.partial.items()}
            except Exception:  # noqa: BLE001 - fall back to one at a time, as the app does
                got = {}
        for text in batch:
            if not got.get(text):
                got[text] = single(text)
        return got, probe.failed

    try:
        with task_ledger() as ledger:
            batches = [batch for _index, batch, _tier in text_feed(texts, sizer=FixedSizer(items, chars, tier))]
            context = contextvars.copy_context()
            with ThreadPoolExecutor(max_workers=8) as pool:
                answers = list(pool.map(lambda b: context.copy().run(one_batch, b), batches))
            usage = ledger.summary()
        found: dict[str, str | None] = {}
        for got, _failed in answers:
            found.update(got)
        job["units"] = {unit.id: found.get(unit.text) for unit in units if unit.text.strip()}
        job["needs_review"] = 0
        job["review_items"] = []
        job["api_call_count"] = usage.get("calls")
        job["ledger"] = {key: usage.get(key) for key in ("calls", "input_tokens", "output_tokens", "gaps")}
        job["batches"] = len(batches)
        job["format_failures"] = sum(1 for _got, failed in answers if failed)
        job["ok"] = True
    except Exception as error:  # noqa: BLE001 - one broken job must not sink the run
        job["error"] = f"{type(error).__name__}: {error}"[-600:]
    job["elapsed_sec"] = round(time.monotonic() - started, 1)
    return job


def raw_run(docs, *, label: str, tier: int, conn: dict, base_url: str, workers: int = 4, log=print) -> dict:
    """尺子样本只换批的大小翻一遍，存成尺子的结果格式。"""
    from engines.openai_engine import OpenAIEngine
    from tests.quality_bench.runner import assemble_run

    engine = OpenAIEngine(api_key=conn.get("api_key") or "sk-fake", model=conn.get("model") or "fake-model",
                          base_url=base_url)
    todo = [(doc, target) for doc in docs if not doc.fmt for target in doc.targets]
    jobs: dict[str, dict] = {}

    def one(pair):
        doc, target = pair
        job = _translate_job(engine, doc, target, tier)
        log(f"  {doc.id}@{target}: {'ok' if job['ok'] else job.get('error', '')[:200]}"
            f" ({job.get('batches', 0)} 批，格式失败 {job.get('format_failures', 0)}，{job['elapsed_sec']} s)")
        return f"{doc.id}@{target}", job

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for key, job in pool.map(one, todo):
            jobs[key] = job
    run = assemble_run([doc for doc in docs if not doc.fmt], jobs, label=label, model=engine._model, cleaner="",
                       concurrency=8, fake=bool(conn.get("fake")))
    run["raw_tier"] = tier
    return run
