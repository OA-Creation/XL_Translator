"""Translation quality bench (design doc section 1, work package 0a).

    python -m tests.quality_bench build --out DIR          # write the sample files to look at
    python -m tests.quality_bench run --label NAME         # one pass through the app
    python -m tests.quality_bench e0 --label NAME          # three passes + fluctuation (E0)
    python -m tests.quality_bench e0-judge --label NAME    # redo only the judging of a stored E0
    python -m tests.quality_bench compare OLD NEW          # item-by-item comparison + verdict
    python -m tests.quality_bench summary NAME             # the four numbers of one run
    python -m tests.quality_bench rescore NAME…            # score stored translations again (scoring code changed)
    python -m tests.quality_bench merge NAME PART…         # join E0s of one version on different samples
    python -m tests.quality_bench stress --label NAME --tiers 1 3 5   # batch-size stress (E1, batch_stress.py)
    python -m tests.quality_bench e1 --label NAME --tiers 2 3 4 5     # batch-size quality (E1, batch_stress.py)
    python -m tests.quality_bench q4 --label NAME --repeats 2         # last retry round on a stronger model (Q4, q4.py)

The model connection comes from the environment (never from the repo), the
names of maple's GitHub Actions secrets: ``RELAY_BASE_URL`` (OpenAI-compatible
relay), ``RELAY_LUNA_API_KEY`` (translation), ``RELAY_TERRA_API_KEY`` (judge, and
the app's 「基础清洗」 model as in maple's app).  ``QUALITY_BENCH_MODEL``
(default gpt-6-luna) and ``QUALITY_BENCH_JUDGE_MODEL`` (default gpt-6.2-sol)
pick the models.
``--fake`` uses a local stand-in model instead: it proves the bench runs,
and its numbers mean nothing, so fake runs are never stored under results/.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from tests.quality_bench import compare as cmp
from tests.quality_bench.judge import judge_pairs
from tests.quality_bench.render import render
from tests.quality_bench.runner import (
    BASE_URL_ENV,
    JUDGE_KEY_ENV,
    KEY_ENV,
    load_run,
    rescore,
    run_bench,
    save_run,
)
from tests.quality_bench.samples import NEW_DOCS, all_docs, format_docs, fresh_docs, sealed_docs, xlong_docs
from tests.quality_bench.score import items, score_checks, score_terms, summarize

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
SCRATCH = HERE.parents[1] / ".runtime" / "quality-bench"
DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_JUDGE = "gpt-6.1-terra"
DIRECTION_NAMES = {"zh-en": "中译英", "zh-fr": "中译法", "fr-zh": "法译中", "en-zh": "英译中", "all": "合计"}
#: The E0 a comparison takes its noise from unless --ranges names another (no
#: longer "the newest file", which in a fresh checkout is any of them).  The
#: first that exists wins: v10.5.5r is 10.5.5 on the 2026-12-03 samples, v10.5.5r2
#: the same plus the harder questions (hard_h) added later that day.
DEFAULT_RANGES = ("v10.5.5r2", "v10.5.5r", "v10.5.5")
METRIC_NAMES = {"checks": "检查点", "terms": "术语一致", "blind": "盲评", "needs_review": "需复核"}


def runs_dir(fake: bool) -> Path:
    return (SCRATCH if fake else RESULTS) / "runs"


def _connection(args) -> dict:
    if args.fake:
        return {"fake": True}
    key = os.environ.get(KEY_ENV, "").strip()
    judge_key = os.environ.get(JUDGE_KEY_ENV, "").strip()
    base = os.environ.get(BASE_URL_ENV, "").strip()
    if not key or not judge_key or not base:
        raise SystemExit(f"{KEY_ENV}, {JUDGE_KEY_ENV} and {BASE_URL_ENV} must be set (or use --fake)")
    return {
        "fake": False,
        "api_key": key,
        "judge_key": judge_key,
        "base_url": base,
        "model": os.environ.get("QUALITY_BENCH_MODEL", "").strip() or DEFAULT_MODEL,
        "judge": os.environ.get("QUALITY_BENCH_JUDGE_MODEL", "").strip() or DEFAULT_JUDGE,
    }


def _select(names: list[str] | None):
    """Sample ids or groups; ``formats`` / ``pptx`` / ``txt`` / ``dxf`` pick the other file types."""
    docs = all_docs()
    if names:
        if "new" in names:  # the samples added on 2026-12-03 (尺子加固)
            names = [*names, *(d.id for d in NEW_DOCS())]
        docs = [d for d in docs if d.id in names or d.group in names] + [
            d for d in format_docs()
            if d.id in names or d.fmt in names or ("formats" in names and d.fmt != "pdf")
        ] + [d for d in xlong_docs() if d.id in names or "xlong" in names] + [
            d for d in fresh_docs() if d.id in names or "fresh" in names
        ] + [d for d in sealed_docs() if d.id in names or "sealed" in names]
        if not docs:
            raise SystemExit(f"no sample matches {names}")
    return docs


def _one_run(args, label: str, conn: dict) -> dict:
    docs = _select(args.docs)
    if conn["fake"]:
        from tests.quality_bench.fake_model import FakeModelServer

        with FakeModelServer() as server:
            # QUALITY_BENCH_FAKE_MODEL / _CLEANER：假模型也可以叫 gpt-…，这样请求带上和真跑一样的缓存标识、清洗模型那几道工序也走一遍
            # （量提示词缓存前缀用，配合 QUALITY_BENCH_CAPTURE）。
            run = run_bench(docs, label=label, model=os.environ.get("QUALITY_BENCH_FAKE_MODEL", "").strip() or "fake-model",
                            cleaner=os.environ.get("QUALITY_BENCH_FAKE_CLEANER", "").strip(), base_url=server.base_url,
                            api_key="sk-fake", workers=args.workers, fake=True)
    else:
        run = run_bench(docs, label=label, model=conn["model"], cleaner=conn["judge"], base_url=conn["base_url"],
                        api_key=conn["api_key"], judge_key=conn["judge_key"], workers=args.workers, concurrency=args.concurrency)
    if args.docs:
        run["partial"] = sorted(args.docs)
    folder = (SCRATCH / "runs") if conn["fake"] else (RESULTS / "runs")
    path = save_run(run, folder)
    print(f"saved {path}")
    if run["void"]:
        print(f"RUN IS VOID: {'; '.join(run['void'])}", file=sys.stderr)
    return run


def _chat(conn: dict):
    if conn["fake"]:
        def chat(system: str, user: str) -> str:  # every pair a tie: the fake has no opinion
            import re
            ids = re.findall(r"【条目 (\d+)】", user)
            return json.dumps([{"id": i, "better": "平", "reason": "fake"} for i in ids], ensure_ascii=False)
        return chat
    os.environ.setdefault("TRANSLATOR_APP_DATA_DIR", tempfile.mkdtemp(prefix="qb-judge-"))
    sys.path.insert(0, str(HERE.parents[1]))
    from engines.openai_engine import OpenAIEngine

    engine = OpenAIEngine(api_key=conn["judge_key"], model=conn["judge"], base_url=conn["base_url"],
                          model_role="cleaner")
    return engine.chat


def _judgments(old: dict, new: dict, conn: dict, *, fake: bool) -> dict[str, dict]:
    folder = (SCRATCH if fake else RESULTS) / "judgments"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{old['label']}__{new['label']}.json"
    cache: dict[str, dict] = {}
    if path.exists():
        cache = json.loads(path.read_text(encoding="utf-8")).get("cache", {})
    blind = items(all_docs() + format_docs() + xlong_docs() + fresh_docs() + sealed_docs())["blind"]
    pairs = []
    meta = {}
    for entry in blind:
        job = f"{entry['doc']}@{entry['target']}"
        a = ((old["jobs"].get(job) or {}).get("units") or {}).get(entry["unit"])
        b = ((new["jobs"].get(job) or {}).get("units") or {}).get(entry["unit"])
        pairs.append({**entry, "old": a, "new": b})
        meta[entry["key"]] = {"direction": entry["direction"], "half": entry["half"]}
    result = judge_pairs(pairs, _chat(conn), cache=cache,
                         on_progress=lambda n, total: print(f"  judge {n}/{total}", flush=True),
                         log=lambda line: print(line, file=sys.stderr, flush=True))
    for key, verdict in result.items():
        verdict.update(meta[key])
    errors = sum(1 for v in result.values() if v["winner"] == "error")
    path.write_text(json.dumps({"old": old["label"], "new": new["label"], "judge": conn.get("judge", "fake"),
                                "errors": errors, "verdicts": result, "cache": cache},
                               ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    if result and errors > 0.1 * len(result):
        print(f"JUDGING IS VOID: {errors}/{len(result)} pairs did not come back", file=sys.stderr)
    return result


def _print_summary(run: dict, half: str) -> None:
    numbers = summarize(run, half=half)
    print(f"# {run['label']}  ({run['model']}, commit {run['commit'][:7]}, half={half})")
    for d in sorted(numbers, key=lambda x: (x == "all", x)):
        n = numbers[d]
        print(
            f"  {DIRECTION_NAMES.get(d, d)}: 检查点 {n['checks_passed']}/{n['checks_total']} = {n['check_rate']}"
            f"（缺 {n['missing']}）  术语一致 {n['terms_consistent']}/{n['terms_total']} = {n['term_rate']}"
            f"（判不了 {n['terms_unclear']}）  需复核 {n['needs_review']}"
        )


def _report(old: dict, new: dict, result: dict, ranges: dict | None, verdicts: dict | None, half: str) -> str:
    lines = [f"# {old['label']} → {new['label']}（half={half}）", "",
             "| 方向 | 指标 | 新对旧错 | 旧对新错 | 净 | 波动范围 |", "|---|---|---|---|---|---|"]
    for d in sorted(result, key=lambda x: (x == "all", x)):
        for metric in cmp.METRICS:
            m = result[d][metric]
            rng = (ranges or {}).get(d, {}).get(metric, "")
            if metric == "needs_review":
                lines.append(f"| {DIRECTION_NAMES.get(d, d)} | {METRIC_NAMES[metric]}（条数） | 旧 {m['old']} | 新 {m['new']} | {m['net']:+d} | {rng} |")
            else:
                lines.append(f"| {DIRECTION_NAMES.get(d, d)} | {METRIC_NAMES[metric]} | {m['new']} | {m['old']} | {m['net']:+d} | {rng} |")
    if verdicts:
        lines += ["", "| 方向 | 结论 | 变差的指标 | 变好的指标 | 刚好出波动范围 |", "|---|---|---|---|---|"]
        names = {"worse": "变差了", "better": "变好了", "unchanged": "没变差"}
        for d, v in sorted(verdicts.items(), key=lambda x: (x[0] == "all", x[0])):
            lines.append(
                f"| {DIRECTION_NAMES.get(d, d)} | {names[v['verdict']]} | {'、'.join(METRIC_NAMES[m] for m in v['worse']) or '—'}"
                f" | {'、'.join(METRIC_NAMES[m] for m in v['gains']) or '—'} | {'是' if v['marginal'] else '否'} |"
            )
    return "\n".join(lines) + "\n"


def _fluctuation(label: str, runs: list[dict], conn: dict) -> int:
    """Judge every pair of the three runs and store the fluctuation ranges (E0)."""
    judged = {}
    errors = 0
    for i, j in ((0, 1), (0, 2), (1, 2)):
        judged[(i, j)] = _judgments(runs[i], runs[j], conn, fake=conn["fake"])
        errors = max(errors, sum(1 for v in judged[(i, j)].values() if v["winner"] == "error"))
    out = {"label": label, "runs": [r["label"] for r in runs], "model": runs[0]["model"],
           "commit": runs[0]["commit"], "judge_errors_max": errors}
    for half in ("all", "dev", "holdout"):
        out[half] = cmp.fluctuation(runs, judged, half=half)
    folder = (SCRATCH if conn["fake"] else RESULTS) / "fluctuation"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{label}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for run in runs:
        _print_summary(run, "all")
    print(json.dumps(out["all"], ensure_ascii=False, indent=1))
    total = max((len(v) for v in judged.values()), default=0)
    return 1 if total and errors > 0.1 * total else 0


def _rescore(args) -> None:
    """Checkpoints and terms again from each run's stored translations (the jobs' units).

    For when the scoring code changes after a run (a key clash, a wider list of
    accepted renderings).  Translations, needs-review counts and blind
    judgments are kept as they are.
    """
    docs = all_docs() + format_docs() + xlong_docs() + fresh_docs() + sealed_docs()
    folder = runs_dir(args.fake)
    for label in args.labels:
        path = folder / f"{label}.json"
        run = load_run(path)
        jobs = {key for key in run["jobs"]}
        picked = [d for d in docs if any(key.startswith(f"{d.id}@") for key in jobs)]
        translations = {key: job.get("units") or {} for key, job in run["jobs"].items() if job.get("ok")}
        run["checks"] = score_checks(picked, translations)
        run["terms"] = score_terms(picked, translations)
        path.write_text(json.dumps(run, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        _print_summary(run, "all")
    if args.e0:
        base = SCRATCH if args.fake else RESULTS
        fluct = base / "fluctuation" / f"{args.e0}.json"
        out = json.loads(fluct.read_text(encoding="utf-8"))
        runs = [load_run(folder / f"{name}.json") for name in out["runs"]]
        judged = {}
        for i, j in ((0, 1), (0, 2), (1, 2)):
            jpath = base / "judgments" / f"{runs[i]['label']}__{runs[j]['label']}.json"
            judged[(i, j)] = json.loads(jpath.read_text(encoding="utf-8"))["verdicts"]
        for half in ("all", "dev", "holdout"):
            out[half] = cmp.fluctuation(runs, judged, half=half)
        fluct.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps(out["all"], ensure_ascii=False, indent=1))


def _merge(args) -> int:
    """Join the E0s ``args.parts`` (same version, different samples) into one E0 ``args.label``.

    For adding samples without translating the old ones again: run E0 on the
    new samples only, then merge it with the stored E0.  Runs, blind judgments
    and the fluctuation of the joined three runs are written as ``label``.
    """
    base = SCRATCH if args.fake else RESULTS
    folder = runs_dir(args.fake)
    merged = []
    for i in (1, 2, 3):
        parts = [load_run(folder / f"{part}-{i}.json") for part in args.parts]
        jobs: dict[str, dict] = {}
        for part in parts:
            clash = set(jobs) & set(part["jobs"])
            if clash:
                raise SystemExit(f"{part['label']}: {sorted(clash)} already in another part")
            jobs.update(part["jobs"])
        run = {**parts[0], "label": f"{args.label}-{i}", "jobs": jobs, "void": sorted({v for p in parts for v in p["void"]}),
               "merged_from": [p["label"] for p in parts], "commit": parts[0]["commit"]}
        run.pop("partial", None)
        merged.append(rescore(run))
        save_run(merged[-1], folder)
    judged = {}
    for i, j in ((0, 1), (0, 2), (1, 2)):
        verdicts: dict[str, dict] = {}
        cache: dict[str, dict] = {}
        for part in args.parts:
            body = json.loads((base / "judgments" / f"{part}-{i + 1}__{part}-{j + 1}.json").read_text(encoding="utf-8"))
            verdicts.update(body["verdicts"])
            cache.update(body.get("cache", {}))
        judged[(i, j)] = verdicts
        path = base / "judgments" / f"{merged[i]['label']}__{merged[j]['label']}.json"
        path.write_text(json.dumps({"old": merged[i]["label"], "new": merged[j]["label"], "judge": body.get("judge"),
                                    "errors": sum(1 for v in verdicts.values() if v["winner"] == "error"),
                                    "verdicts": verdicts, "cache": cache},
                                   ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    out = {"label": args.label, "runs": [r["label"] for r in merged], "model": merged[0]["model"],
           "commit": merged[0]["commit"], "merged_from": args.parts}
    for half in ("all", "dev", "holdout"):
        out[half] = cmp.fluctuation(merged, judged, half=half)
    (base / "fluctuation" / f"{args.label}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for run in merged:
        _print_summary(run, "all")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.quality_bench", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="write the sample files")
    build.add_argument("--out", type=Path, required=True)
    for name in ("run", "e0"):
        p = sub.add_parser(name)
        p.add_argument("--label", required=True)
        p.add_argument("--fake", action="store_true")
        p.add_argument("--docs", nargs="*",
                       help="only these sample ids or groups; new = the 2026-12-03 samples; formats / pptx / txt / dxf = the other file types; pdf = the PDF in-place samples (not in formats); xlong = the long Q3 sample")
        p.add_argument("--workers", type=int, default=4, help="documents translated at once")
        p.add_argument("--concurrency", type=int, default=0, help="app requests at once per document (default: app)")
    j = sub.add_parser("e0-judge", help="judge and measure the fluctuation of an e0 whose runs are stored")
    j.add_argument("--label", required=True)
    j.add_argument("--fake", action="store_true")
    c = sub.add_parser("compare")
    c.add_argument("old")
    c.add_argument("new")
    c.add_argument("--ranges", help="E0 name under results/fluctuation (default: %s, the first that exists)" % " / ".join(DEFAULT_RANGES))
    c.add_argument("--half", choices=("all", "dev", "holdout"), default="all")
    c.add_argument("--fake", action="store_true")
    r = sub.add_parser("rescore", help="score the stored translations of these runs again, no model calls")
    r.add_argument("labels", nargs="+")
    r.add_argument("--e0", help="also recompute this e0 label's fluctuation from its runs and stored judgments")
    r.add_argument("--fake", action="store_true")
    e1 = sub.add_parser("e1", help="batch-size quality (E1): tier 1 three times, then each tier once, compared")
    e1.add_argument("--label", required=True)
    e1.add_argument("--tiers", nargs="*", type=int, default=[2, 3, 4, 5])
    e1.add_argument("--docs", nargs="*")
    e1.add_argument("--baseline", help="reuse the stored tier-1 runs and fluctuation of this earlier e1 label")
    e1.add_argument(
        "--against",
        help="also compare this label's first tier-1 run with that earlier e1 label's (its ranges), "
        "e.g. E5: the same tier-1 runs with a fixed temperature against the default",
    )
    e1.add_argument("--workers", type=int, default=4)
    e1.add_argument("--fake", action="store_true")
    st = sub.add_parser("stress", help="format failures per batch-size tier (E1, tests/quality_bench/batch_stress.py)")
    st.add_argument("--label", required=True)
    st.add_argument("--tiers", nargs="+", type=int, default=[1, 2, 3, 4, 5])
    st.add_argument("--kinds", nargs="+", default=["para", "cell"], choices=["para", "cell"])
    st.add_argument("--batches", type=int, default=40, help="batches per tier, kind and direction")
    st.add_argument("--seed", type=int, default=1)
    st.add_argument("--legacy", action="store_true", help="old string-array answers (as local models get)")
    st.add_argument("--concurrency", type=int, default=16, help="batches in flight at once")
    st.add_argument("--fake", action="store_true")
    e4 = sub.add_parser("e4", help="full-review window size and reviewer (E4, tests/quality_bench/e4.py)")
    e4.add_argument("--label", required=True)
    e4.add_argument("--models", nargs="+", default=["luna", "sol"], choices=["luna", "sol", "terra", "terra61"])
    e4.add_argument("--sizes", nargs="+", default=["10x3000", "20x6000", "40x12000", "whole"],
                    choices=["10x3000", "20x6000", "40x12000", "whole"])
    e4.add_argument("--variants", type=int, default=11, help="planting rounds per direction")
    e4.add_argument("--workers", type=int, default=4, help="model x size cells at once")
    e4.add_argument("--one-block", action="store_true", help="each document as one long chapter (window sizes differ)")
    e4.add_argument("--fake", action="store_true")
    q4 = sub.add_parser("q4", help="last retry round on a stronger model (Q4, tests/quality_bench/q4.py)")
    q4.add_argument("--label", required=True)
    q4.add_argument("--repeats", type=int, default=2)
    q4.add_argument("--workers", type=int, default=8)
    q4.add_argument("--fake", action="store_true")
    ra = sub.add_parser("review-ask", help="ask-the-model-to-redo in the review window, 30 requests (tests/quality_bench/review_ask.py)")
    ra.add_argument("--label", required=True)
    ra.add_argument("--models", nargs="+", default=["luna", "sol"])
    ra.add_argument("--batches-only", action="store_true", help="only the two fix-these-too batches")
    ra.add_argument("--fake", action="store_true")
    gl = sub.add_parser("gen-long", help="write the text of the long Q3 sample once (tests/quality_bench/gen_long.py)")
    gl.add_argument("--label", required=True)
    gl.add_argument("--workers", type=int, default=8)
    gl.add_argument("--fake", action="store_true")
    gf = sub.add_parser("gen-fuzzy", help="write the synthetic similar-sentence memory once (Q8, tests/quality_bench/fuzzy_tm.py)")
    gf.add_argument("--docs", nargs="*")
    gf.add_argument("--workers", type=int, default=6)
    gf.add_argument("--fake", action="store_true")
    mg = sub.add_parser("merge", help="join E0s of one version on different samples into one E0 (no model calls)")
    mg.add_argument("label")
    mg.add_argument("parts", nargs="+", help="E0 names, e.g. v10.5.5r v10.5.5h")
    mg.add_argument("--fake", action="store_true")
    pr = sub.add_parser("pdf-routes", help="how many pages of each PDF sample end on each route (only measures)")
    pr.add_argument("--label", required=True)
    pr.add_argument("--pages", type=int, default=10, help="first N pages of each sample")
    pr.add_argument("--no-babeldoc", action="store_true", help="without the 段落重排组件 (all text pages go to Word)")
    pr.add_argument("--only", nargs="*", help="sample names (tests/quality_bench/pdf_routes.py SAMPLES)")
    pr.add_argument("--fake", action="store_true")
    s = sub.add_parser("summary")
    s.add_argument("label")
    s.add_argument("--half", choices=("all", "dev", "holdout"), default="all")
    s.add_argument("--fake", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "build":
        for doc in all_docs() + format_docs() + xlong_docs() + fresh_docs() + sealed_docs():
            print(render(doc, args.out))
        return 0
    if args.command == "rescore":
        _rescore(args)
        return 0
    if args.command == "merge":
        return _merge(args)
    if args.command == "summary":
        _print_summary(load_run(runs_dir(args.fake) / f"{args.label}.json"), args.half)
        return 0
    if args.command == "review-ask":
        from tests.quality_bench.review_ask import run_review_ask, table as ask_table

        print(ask_table(run_review_ask(args, (SCRATCH if args.fake else RESULTS) / "review_ask")))
        return 0
    conn = _connection(args)
    if args.command == "pdf-routes":
        return _pdf_routes(args, conn)
    if args.command == "stress":
        from tests.quality_bench.batch_stress import run_stress, table

        result = run_stress(args, conn, (SCRATCH if conn["fake"] else RESULTS) / "stress")
        print(table(result))
        return 0
    if args.command == "e4":
        from tests.quality_bench.e4 import run_e4, table

        result = run_e4(args, conn, (SCRATCH if conn["fake"] else RESULTS) / "e4", _chat(conn))
        print(table(result))
        return 0
    if args.command == "gen-long":
        from tests.quality_bench.gen_long import run_gen, table as gen_table

        print(gen_table(run_gen(args, conn, (SCRATCH if conn["fake"] else RESULTS) / "gen", _chat(conn))))
        return 0
    if args.command == "gen-fuzzy":
        from tests.quality_bench.fuzzy_tm import run_gen as fuzzy_gen, table as fuzzy_table

        out = (SCRATCH / "fuzzy_tm") if conn["fake"] else (RESULTS / "fuzzy_tm")
        print(fuzzy_table(fuzzy_gen(args, _select(args.docs), _chat(conn), out)))
        return 0
    if args.command == "q4":
        from tests.quality_bench.q4 import run_q4, table as q4_table

        print(q4_table(run_q4(args, conn, (SCRATCH if conn["fake"] else RESULTS) / "q4")))
        return 0
    if args.command == "run":
        run = _one_run(args, args.label, conn)
        _print_summary(run, "all")
        return 1 if run["void"] else 0
    if args.command == "e0":
        runs = [_one_run(args, f"{args.label}-{i}", conn) for i in (1, 2, 3)]
        if any(r["void"] for r in runs):
            return 1
        return _fluctuation(args.label, runs, conn)
    if args.command == "e0-judge":
        runs = [load_run(runs_dir(conn["fake"]) / f"{args.label}-{i}.json") for i in (1, 2, 3)]
        return _fluctuation(args.label, runs, conn)
    if args.command == "compare":
        old = load_run(runs_dir(args.fake) / f"{args.old}.json")
        new = load_run(runs_dir(args.fake) / f"{args.new}.json")
        _compare(old, new, conn, args.half, args.ranges)
        return 0
    if args.command == "e1":
        return _e1(args, conn)
    return 2


def _ranges(base: Path, name: str, half: str, jobs: set[str]) -> dict:
    """Fluctuation ranges of the E0 ``name``, measured only on ``jobs`` (``doc@target``).

    A comparison of two runs that translated different sample sets (an old run
    from before the 2026-12-03 samples against a new one) is scored on the
    samples both have; the noise must be measured on that same set, so it is
    computed again from the E0's stored runs and judgments.  When those are
    not there, the stored ranges (measured on all of the E0's samples) are used.
    """
    stored = base / "fluctuation" / f"{name}.json"
    if not stored.exists():
        raise SystemExit(f"波动范围 {name} 不存在（{stored}）")
    out = json.loads(stored.read_text(encoding="utf-8"))
    try:
        runs = [cmp.restrict(load_run(base / "runs" / f"{label}.json"), jobs) for label in out["runs"]]
        judged = {}
        for i, j in ((0, 1), (0, 2), (1, 2)):
            path = base / "judgments" / f"{out['runs'][i]}__{out['runs'][j]}.json"
            judged[(i, j)] = cmp.restrict_judgments(json.loads(path.read_text(encoding="utf-8"))["verdicts"], jobs)
    except (OSError, KeyError, ValueError):
        return out[half]
    return cmp.fluctuation(runs, judged, half=half)


def _compare(old: dict, new: dict, conn: dict, half: str, ranges_name: str | None) -> None:
    judged = _judgments(old, new, conn, fake=conn["fake"])
    result = cmp.compare(old, new, judged, half=half)
    base = SCRATCH if conn["fake"] else RESULTS
    name = ranges_name or next((n for n in DEFAULT_RANGES if (base / "fluctuation" / f"{n}.json").exists()), None)
    ranges = _ranges(base, name, half, set(old["jobs"]) & set(new["jobs"])) if name else None
    verdicts = cmp.verdict(result, ranges) if ranges else None
    text = _report(old, new, result, ranges, verdicts, half)
    if ranges:
        text += f"\n波动范围：{name}（只算这两次都翻了的 {len(set(old['jobs']) & set(new['jobs']))} 份样本）\n"
    print(text)
    if not ranges:
        print("（还没有波动范围：先跑 e0。没有它不下结论。）")
    reports = (SCRATCH if conn["fake"] else RESULTS) / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / f"{old['label']}__{new['label']}__{half}.md").write_text(text, encoding="utf-8")


def _pdf_routes(args, conn: dict) -> int:
    """代码结构审查 2026-12-04 第 4 条：PDF 各路线实际用了几页（tests/quality_bench/pdf_routes.py）。"""
    from tests.quality_bench.fake_model import FakeModelServer
    from tests.quality_bench.pdf_routes import report, run

    folder = (SCRATCH if conn["fake"] else RESULTS) / "pdf-routes"
    folder.mkdir(parents=True, exist_ok=True)
    with FakeModelServer() as server:
        if conn["fake"]:
            os.environ.setdefault(KEY_ENV, "sk-fake")
        data = run(label=args.label, pages=args.pages, babeldoc=not args.no_babeldoc,
                   model="fake-model" if conn["fake"] else conn["model"],
                   cleaner="" if conn["fake"] else conn["judge"],
                   base_url=server.base_url if conn["fake"] else conn["base_url"],
                   key_env=KEY_ENV, judge_key_env=JUDGE_KEY_ENV, only=args.only)
    (folder / f"{args.label}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    text = report(data)
    (folder / f"{args.label}.md").write_text(text, encoding="utf-8")
    print(text)
    return 0


def _e1(args, conn: dict) -> int:
    """批大小的质量那一半（工作包 3b，tests/quality_bench/batch_stress.py 的 raw_run）：
    第 1 档翻三遍量波动，再每一档翻一遍，和第 1 档第一遍比。"""
    from tests.quality_bench.batch_stress import raw_run
    from tests.quality_bench.fake_model import FakeModelServer

    os.environ.setdefault("TRANSLATOR_APP_DATA_DIR", tempfile.mkdtemp(prefix="qb-e1-"))
    docs = [doc for doc in _select(args.docs) if not doc.fmt]
    folder = runs_dir(conn["fake"])
    with FakeModelServer() as server:
        base_url = server.base_url if conn["fake"] else conn["base_url"]

        def one(tier: int, name: str) -> dict:
            print(f"== {name}（第 {tier} 档）", flush=True)
            run = raw_run(docs, label=name, tier=tier, conn=conn, base_url=base_url, workers=args.workers)
            print(f"saved {save_run(run, folder)}")
            _print_summary(run, "all")
            return run

        if args.baseline:
            # 补一轮：第 1 档用已存的三遍和波动范围，只翻要补的档。
            base = [load_run(folder / f"{args.baseline}-t1-{i}.json") for i in (1, 2, 3)]
            ranges = f"{args.baseline}-t1"
        else:
            base = [one(1, f"{args.label}-t1-{i}") for i in (1, 2, 3)]
            _fluctuation(f"{args.label}-t1", base, conn)
            ranges = f"{args.label}-t1"
        if args.against:
            old = load_run(folder / f"{args.against}-t1-1.json")
            for half in ("all", "holdout"):
                _compare(old, base[0], conn, half, f"{args.against}-t1")
        for tier in args.tiers:
            run = one(tier, f"{args.label}-t{tier}")
            for half in ("all", "holdout"):
                _compare(base[0], run, conn, half, ranges)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
