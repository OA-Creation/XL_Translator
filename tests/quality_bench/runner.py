"""One bench run: every sample through the shipped app, translations read back.

Each (document, target) job gets its own throwaway app-data directory, so
nothing one job saves to the translation memory leaks into another job or
into a later run (a second run reading the first run's memory would show no
fluctuation at all).  The app is driven through its own command line
(``python -m cli translate``) exactly like ``scripts/live_model_smoke.py``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.quality_bench.extract import extract
from tests.quality_bench.formats import RUN_OPTIONS
from tests.quality_bench.render import render
from tests.quality_bench.score import direction, score_checks, score_terms

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = 1
#: maple's relay keys (GitHub Actions secrets, maple 12-02): one per model group.
KEY_ENV = "RELAY_LUNA_API_KEY"
JUDGE_KEY_ENV = "RELAY_TERRA_API_KEY"
BASE_URL_ENV = "RELAY_BASE_URL"
#: Design 1.4: a run where more than a tenth of the jobs or scored units did
#: not come back is void and must be rerun.
MAX_MISSING_SHARE = 0.10


def _git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=10, check=False
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _seed(app_data: Path, env: dict[str, str], *, model: str, cleaner: str, base_url: str, concurrency: int) -> None:
    """Translation model on the luna key; 「基础清洗」 on the sol key (as in maple's app)."""
    args = [
        sys.executable, "agent/testing/seed_test_model.py",
        "--target", str(app_data), "--provider", "custom_openai",
        "--model", model, "--base-url", base_url, "--key-env", KEY_ENV,
    ]
    if cleaner:
        args += ["--cleaner-model", cleaner]
        if env.get(JUDGE_KEY_ENV):
            args += ["--cleaner-key-env", JUDGE_KEY_ENV]
    if concurrency:
        args += ["--concurrency", str(concurrency)]
    done = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"seeding failed: {done.stderr[-800:]}")


def _task_record(app_data: Path) -> dict:
    try:
        history = json.loads((app_data / "task_history.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return history[0] if isinstance(history, list) and history else {}


def review_of(result: dict) -> tuple[int, list[dict]]:
    """需复核几处、前 50 条（位置、片段、问题）。

    Word / Excel / 扩展格式填 ``review``（或每个文件的 ``review_count``）；CAD 不填，需复核的
    放在 ``issues`` 里（severity=needs_review）。以前只读前两样，CAD 一律读成 0：一批请求失败、
    10 格原文留在图纸里，尺子却显示「需复核 0」（51-on）。
    """
    review = result.get("review") or {}
    issues = [item for item in result.get("issues") or [] if item.get("severity") == "needs_review"]
    count = int(review.get("total_count") or 0) or sum(
        int(f.get("review_count") or 0) for f in result.get("file_results") or []
    ) or sum(int(item.get("count") or 1) for item in issues)
    items = [
        {k: item.get(k) for k in ("location", "snippet", "problem")} for item in review.get("items") or []
    ] or [
        {"location": item.get("file"), "snippet": item.get("source"), "problem": item.get("problem")}
        for item in issues
    ]
    return count, items[:50]


def _term_log(app_data: Path) -> list[str]:
    """运行日志里「统一用词」「全文审校」那几行（几轮、各用了多久，审校做没做），最多 16 行。"""
    lines: list[str] = []
    for path in sorted(app_data.rglob("*")):
        if not path.is_file() or path.suffix not in {".log", ".txt", ".jsonl", ".json"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if ("统一用词" in line or "全文审校" in line or "相似句参考" in line) and len(lines) < 16:
                lines.append(line.strip()[:300])
    return lines


def run_job(doc, target: str, *, model: str, cleaner: str, base_url: str, api_key: str,
            judge_key: str = "", concurrency: int = 0, timeout: int = 3600) -> dict:
    started = time.monotonic()
    # 长样本（zh-x2 一千多段）一份要翻半小时以上：每段多给 5 秒。
    timeout = max(timeout, 5 * len(doc.units()))
    job = {"doc": doc.id, "target": target, "direction": direction(doc.source, target), "ok": False}
    with tempfile.TemporaryDirectory(prefix=f"qb-{doc.id}-{target}-") as tmp:
        tmp_path = Path(tmp)
        app_data = tmp_path / "app-data"
        env = {**os.environ, "TRANSLATOR_APP_DATA_DIR": str(app_data), KEY_ENV: api_key, JUDGE_KEY_ENV: judge_key}
        env.pop("TRANSLATOR_SIDECAR_PARENT_PID", None)
        try:
            _seed(app_data, env, model=model, cleaner=cleaner, base_url=base_url, concurrency=concurrency)
            from tests.quality_bench import fuzzy_tm

            if fuzzy_tm.enabled():  # Q8: a synthetic memory of similar sentences, in off and on runs alike
                job["fuzzy_seeded"] = fuzzy_tm.seed(app_data, env, doc.id, target, ROOT)
            source = render(doc, tmp_path / "in")
            options = [arg for value in RUN_OPTIONS.get(doc.fmt, ()) for arg in ("--option", value)]
            done = subprocess.run(
                [sys.executable, "-m", "cli", "translate", str(source), "--from", doc.source, "--to", target,
                 *options, "--wait", "--yes", "--json"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout, check=False,
            )
            if done.returncode != 0:
                job["error"] = f"CLI exited {done.returncode}: {(done.stdout + done.stderr)[-600:]}"
                return job
            body = json.loads(done.stdout)
            files = (body.get("result") or {}).get("files") or []
            if not files or not files[0].get("output"):
                job["error"] = "no output file"
                return job
            record = _task_record(app_data)
            result = record.get("result") or {}
            sheet_names: dict[str, str] = {}
            for f in result.get("file_results") or []:
                sheet_names.update(f.get("sheet_name_changes") or {})
            job["needs_review"], job["review_items"] = review_of(result)
            job["api_call_count"] = result.get("api_call_count")
            # 账本汇总（工作包 0b）：调用次数、作废几次为什么、缺条（2b）、用量和用时。
            ledger = result.get("ledger") or {}
            job["ledger"] = {
                key: ledger.get(key)
                for key in ("calls", "discarded", "partial", "reasons", "by_purpose", "gaps",
                            "input_tokens", "output_tokens", "cached_tokens", "tokens_by_use", "seconds")
                if key in ledger
            }
            job["units"] = extract(doc, Path(files[0]["output"]), sheet_names)
            job["term_log"] = _term_log(app_data)
            job["ok"] = True
        except Exception as error:  # noqa: BLE001 - one broken job must not sink the run
            job["error"] = f"{type(error).__name__}: {error}"[-600:]
        finally:
            job["elapsed_sec"] = round(time.monotonic() - started, 1)
    return job


def run_bench(docs, *, label: str, model: str, cleaner: str, base_url: str, api_key: str,
              judge_key: str = "", workers: int = 4, concurrency: int = 0, fake: bool = False, log=print) -> dict:
    jobs_todo = [(doc, target) for doc in docs for target in doc.targets]
    log(f"{len(jobs_todo)} jobs, {workers} at a time …")
    jobs: dict[str, dict] = {}

    def one(pair):
        doc, target = pair
        job = run_job(doc, target, model=model, cleaner=cleaner, base_url=base_url, api_key=api_key,
                      judge_key=judge_key, concurrency=concurrency)
        state = "ok" if job["ok"] else f"FAILED {job.get('error', '')[:200]}"
        log(f"  {doc.id}@{target}: {state} ({job['elapsed_sec']} s)")
        return f"{doc.id}@{target}", job

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for key, job in pool.map(one, jobs_todo):
            jobs[key] = job
    return assemble_run(docs, jobs, label=label, model=model, cleaner=cleaner, concurrency=concurrency, fake=fake)


def assemble_run(docs, jobs: dict[str, dict], *, label: str, model: str, cleaner: str, concurrency: int,
                 fake: bool) -> dict:
    """Score the jobs' translations and wrap them as a stored run."""
    translations = {key: job.get("units") or {} for key, job in jobs.items() if job["ok"]}
    checks = score_checks(docs, translations)
    terms = score_terms(docs, translations)
    failed_jobs = sum(1 for job in jobs.values() if not job["ok"])
    missing = sum(1 for c in checks.values() if c["pass"] is None)
    void_reasons = []
    if failed_jobs > MAX_MISSING_SHARE * len(jobs):
        void_reasons.append(f"{failed_jobs}/{len(jobs)} jobs failed")
    if checks and missing > MAX_MISSING_SHARE * len(checks):
        void_reasons.append(f"{missing}/{len(checks)} checked units missing")
    return {
        "schema": SCHEMA,
        "label": label,
        "commit": _git_commit(),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "fake": fake,
        "model": model,
        "cleaner_model": cleaner,
        "concurrency": concurrency or "app default",
        # Internal switches set for this run (core/internal_switches.py); the app reads them from the environment.
        "switches": {k: v for k, v in sorted(os.environ.items()) if k.startswith("TRANSLATOR_SWITCH_")},
        "void": void_reasons,
        "jobs": jobs,
        "checks": checks,
        "terms": terms,
    }


def save_run(run: dict, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{run['label']}.json"
    if path.exists():
        raise FileExistsError(f"{path} exists; pick another --label")
    path.write_text(json.dumps(run, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    return path


def load_run(path: Path) -> dict:
    run = json.loads(Path(path).read_text(encoding="utf-8"))
    if run.get("schema") != SCHEMA:
        raise ValueError(f"{path}: schema {run.get('schema')} (this code reads {SCHEMA})")
    return rescore(run)


def rescore(run: dict) -> dict:
    """Score the stored translations again with the checks as they are now.

    Checkpoints and term variant lists get widened after calibration (a faithful
    rendering we had not listed).  Scoring every stored run with the current
    lists keeps old and new runs comparable; the translations themselves are
    never changed.
    """
    from tests.quality_bench.samples import all_docs, format_docs, fresh_docs, sealed_docs, xlong_docs

    # format_docs too: without them, loading a run with PPT / text / CAD samples
    # silently dropped their checkpoints and terms (found 2026-12-03).
    ids = {job.split("@")[0] for job in run.get("jobs", {})}
    docs = [doc for doc in all_docs() + format_docs() + xlong_docs() + fresh_docs() + sealed_docs() if doc.id in ids]
    translations = {key: job.get("units") or {} for key, job in run.get("jobs", {}).items() if job.get("ok")}
    return {**run, "checks": score_checks(docs, translations), "terms": score_terms(docs, translations)}
