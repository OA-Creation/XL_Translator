#!/usr/bin/env python3
"""Real-model smoke check: translate a tiny workbook and document end to end.

Runs the shipped engine and CLI (no test doubles) against a real model, in a
throwaway app-data directory set up by ``agent/testing/seed_test_model.py``.
The inputs are two short synthetic files, so one run costs a few cents at most.

    ANTHROPIC_API_KEY=… ./.venv/bin/python3 scripts/live_model_smoke.py

``LIVE_MODEL`` picks the model (default below); ``LIVE_MODEL_BASE_URL``
points at another Anthropic-compatible endpoint.  With no key the check
prints a notice and exits 0, so CI stays green on forks and before the
secret is added.  A rejected key or an exhausted balance also exits 0 with a
warning: that is a billing problem, not a code problem, and must not block
merges.  Anything else that goes wrong exits 1.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY_ENV = "ANTHROPIC_API_KEY"
# The cheapest Claude model as of 2026-11 (Haiku 5.5: $0.10 / $0.50 per million input /
# output tokens, a tenth of Haiku 4.5); maple asked for the cheapest Haiku here.
DEFAULT_MODEL = "claude-haiku-5-5"

# Billing or key problems: report, do not fail the build.
_ACCOUNT_PROBLEM_WORDS = (
    "credit balance",
    "invalid x-api-key",
    "authentication_error",
    "permission_error",
    "billing",
    "401",
)

WORKBOOK_CELLS = {"A1": "钢筋混凝土", "A2": "施工进度计划"}
DOCUMENT_PARAGRAPHS = ["本工程为钢结构厂房。", "施工单位应按图纸施工。"]


def _notice(kind: str, message: str) -> None:
    # GitHub Actions shows ::notice:: / ::warning:: lines as annotations.
    prefix = f"::{kind}::" if os.environ.get("GITHUB_ACTIONS") else f"[{kind}] "
    print(f"{prefix}{message}", flush=True)


def _make_inputs(folder: Path) -> tuple[Path, Path]:
    from docx import Document
    from openpyxl import Workbook

    workbook = Workbook()
    for cell, text in WORKBOOK_CELLS.items():
        workbook.active[cell] = text
    xlsx = folder / "清单.xlsx"
    workbook.save(xlsx)

    document = Document()
    for text in DOCUMENT_PARAGRAPHS:
        document.add_paragraph(text)
    docx = folder / "说明.docx"
    document.save(docx)
    return xlsx, docx


def _run(args: list[str], env: dict[str, str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout
    )


def _translated(source: str, result: str) -> bool:
    """Reads as French: not empty, not the source, has Latin letters, no Chinese left."""
    text = str(result or "").strip()
    return (
        bool(text)
        and text != source
        and any("a" <= ch.lower() <= "z" for ch in text)
        and not any("一" <= ch <= "鿿" for ch in text)
    )


def _check_outputs(kind: str, body: dict) -> list[str]:
    files = (body.get("result") or {}).get("files") or []
    if not files:
        return [f"{kind}: the task produced no output file"]
    output = Path(files[0]["output"])
    problems: list[str] = []
    if kind == "excel":
        from openpyxl import load_workbook

        sheet = load_workbook(output).active
        for cell, source in WORKBOOK_CELLS.items():
            value = str(sheet[cell].value or "")
            print(f"  {cell}: {source} -> {value!r}")
            # Bilingual output keeps the source line and adds the translation below it.
            if not any(_translated(source, line) for line in value.splitlines()):
                problems.append(f"excel {cell}: {value!r} is not a translation of {source!r}")
    else:
        from docx import Document

        texts = [p.text for p in Document(output).paragraphs if p.text.strip()]
        print("  " + " | ".join(texts))
        translated = [text for text in texts if _translated("", text)]
        if len(translated) < len(DOCUMENT_PARAGRAPHS):
            problems.append(
                f"word: {len(translated)} of {len(DOCUMENT_PARAGRAPHS)} paragraphs read as translations"
            )
    return problems


def _preflight(api_key: str, model: str, base_url: str, app_data: Path) -> str:
    """Translate one word directly; return the error text if the account is the problem."""
    os.environ["TRANSLATOR_APP_DATA_DIR"] = str(app_data)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from engines.claude_engine import ClaudeEngine

    try:
        result = ClaudeEngine(api_key=api_key, model=model, base_url=base_url).translate_batch(
            ["钢筋"], "fr", "", source_lang="zh"
        )
    except Exception as error:  # noqa: BLE001 - classified below, re-raised when it is not an account problem
        text = str(getattr(getattr(error, "response", None), "text", "") or error)
        if any(word in text.casefold() for word in _ACCOUNT_PROBLEM_WORDS):
            return text.strip()[-300:]
        raise
    print(f"  preflight: 钢筋 -> {result.get('钢筋')!r}")
    return ""


# 复查（所有格式共用）和改稿：意思错了的译文不许判一致；按清单给出的意见交给翻译模型改稿后要改对。
REVIEW_CASES = [
    # (期望, 原文语言, 原文, 译文)
    ("bad", "fr", "Le béton sera dosé à 350 kg de ciment par mètre cube.", "混凝土水泥用量为 kg。"),
    ("bad", "en", "The pump shall not be stopped or restarted by the operator.", "操作员应停止和重启水泵。"),
    ("ok", "fr", "Enduit appliqué sur les 4 côtés.", "四边均抹灰。"),
]


def _check_review(api_key: str, model: str, base_url: str) -> list[str]:
    from core.translation_review import ReviewItem, retranslation_hint, review_translations
    from engines.claude_engine import ClaudeEngine

    engine = ClaudeEngine(api_key=api_key, model=model, base_url=base_url)
    problems: list[str] = []
    verdicts = {}
    for index, (expected, source_lang, source, translation) in enumerate(REVIEW_CASES):
        verdict = review_translations(
            engine, [ReviewItem(str(index), source, translation, "自动检查未通过")],
            source_lang=source_lang, target_lang="zh",
        )[str(index)]
        verdicts[index] = verdict
        print(f"  review [{expected}] {source} -> {verdict.verdict}: {verdict.objection}", flush=True)
        if expected == "bad" and verdict.equivalent:
            problems.append(f"review: a wrong translation was judged equivalent: {translation!r}")
        if expected == "bad" and verdict.not_equivalent and not verdict.problems:
            _notice("notice", f"review gave no checklist problems for {source!r}")
    first = verdicts[0]
    if first.not_equivalent:
        _, source_lang, source, draft = REVIEW_CASES[0]
        revised = engine.translate_batch(
            [source], "zh", "你是专业翻译。" + retranslation_hint(draft, [first.objection], source=source),
            source_lang=source_lang,
        ).get(source, "")
        print(f"  revision: {draft} -> {revised}", flush=True)
        if "350" not in str(revised):
            problems.append(f"revision: the revised draft still misses 350: {revised!r}")
    return problems


# 图纸放不下时请模型按字数改短（内部开关 cad_shorten_to_fit）：(原文, 现在的法文译文, 最多几个字符)
SHORTEN_CASES = [
    ("标题栏", "Bloc titre du projet", 11),
    ("3号提升泵", "Pompe de relevage n° 3", 16),
    ("设备基础", "Fondation de l'équipement", 14),
]


def _check_shorten(api_key: str, model: str, base_url: str) -> list[str]:
    from core.fit_shorten import ShortenItem, shorten_to_fit
    from engines.claude_engine import ClaudeEngine

    engine = ClaudeEngine(api_key=api_key, model=model, base_url=base_url)
    items = [ShortenItem(source, current, limit) for source, current, limit in SHORTEN_CASES]
    # shorten_to_fit 只交回不超上限、数字没丢的版本；这里看真模型能不能按要求交回来。
    accepted = shorten_to_fit(items, target_lang="fr", send=engine.chat)
    for item in items:
        print(f"  shorten {item.current} (≤{item.max_chars}) -> {accepted.get(item.source)!r}", flush=True)
    if not accepted:
        return ["shorten: the model returned no usable shortened label"]
    if len(accepted) < len(items):
        _notice("notice", f"shorten: {len(items) - len(accepted)} of {len(items)} labels came back unusable")
    return []


def main() -> int:
    api_key = os.environ.get(KEY_ENV, "").strip()
    if not api_key:
        _notice("notice", f"Real-model check skipped: the {KEY_ENV} secret is not set.")
        return 0
    model = os.environ.get("LIVE_MODEL", "").strip() or DEFAULT_MODEL
    base_url = os.environ.get("LIVE_MODEL_BASE_URL", "").strip()

    with tempfile.TemporaryDirectory(prefix="live-model-") as tmp:
        tmp_path = Path(tmp)
        app_data = tmp_path / "app-data"
        env = {**os.environ, "TRANSLATOR_APP_DATA_DIR": str(app_data)}
        env.pop("TRANSLATOR_SIDECAR_PARENT_PID", None)

        seed = _run(
            [
                "agent/testing/seed_test_model.py",
                "--target", str(app_data),
                "--provider", "claude",
                "--model", model,
                "--base-url", base_url,
                "--key-env", KEY_ENV,
                "--concurrency", "1",
            ],
            env,
            timeout=120,
        )
        if seed.returncode != 0:
            print(seed.stdout, seed.stderr, sep="\n")
            _notice("error", "Could not set up the throwaway app-data directory.")
            return 1

        # One tiny direct call first: it tells a key or balance problem (warn, exit 0)
        # apart from a real failure, which the CLI's task summary does not.
        account_problem = _preflight(api_key, model, base_url, app_data)
        if account_problem:
            _notice("warning", f"Real-model check skipped: the model refused the key or the balance ({account_problem}).")
            return 0

        xlsx, docx = _make_inputs(tmp_path)
        print(f"Reviewing and revising with {model} …", flush=True)
        problems: list[str] = _check_review(api_key, model, base_url)
        print(f"Shortening labels to fit with {model} …", flush=True)
        problems += _check_shorten(api_key, model, base_url)
        # The CLI starts its own engine and the engine ends with it.
        for kind, source in (("excel", xlsx), ("word", docx)):
            print(f"Translating {source.name} with {model} …", flush=True)
            done = _run(["-m", "cli", "translate", str(source), "--from", "zh", "--to", "fr", "--wait", "--yes", "--json"], env)
            output = f"{done.stdout}\n{done.stderr}"
            if done.returncode != 0:
                print(output)
                problems.append(f"{kind}: the CLI exited with {done.returncode}")
                continue
            problems += _check_outputs(kind, json.loads(done.stdout))

    if problems:
        for problem in problems:
            _notice("error", problem)
        return 1
    print("Real-model check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
