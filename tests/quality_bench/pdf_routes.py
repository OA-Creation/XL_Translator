"""PDF 文字页实际走了哪条路线（只量，不改程序）。

代码结构审查 2026-12-04 第 4 条：「经 Word」路线（PDF 转 Word 再翻、再转回 PDF）约 1 万行，
是维护最重的一块。按页自动选择时，可提取文字的页先走段落重排（BabelDOC），没通过逐页
检查的页才转 Word；转 Word 也没过的页和原位替换比，用问题少的那个。这里数每份样本各有
几页落在哪条路线，交给 maple 定这条路线还留不留。

用法（GitHub Actions，quality-bench.yml 的 ``command=pdf-routes``）::

    python -m tests.quality_bench pdf-routes --label pdf-routes-1 [--pages 10] [--no-babeldoc]

样本只用公开文件（仓库里的 PDF、仓库尺子的 Word 样本用 LibreOffice 转成的 PDF、网上公开
的论文和 ICAO 9303），用户发来的文件不上 GitHub。``--no-babeldoc``：不装段落重排组件，
看没装组件的用户（文字页全部转 Word）是什么样。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: (样本名, 原文语言, 目标语言, 来源)。来源：仓库里的路径、http(s) 地址，或 ``bench:<尺子样本名>``
#: （尺子的 Word 样本，用 LibreOffice 转成 PDF）。
SAMPLES: tuple[tuple[str, str, str, str], ...] = (
    ("readme-paper", "en", "zh", "tests/quality_bench/readme_samples/paper.pdf"),
    ("lecture-math", "en", "zh", "agent/testing/samples/fb28-general/math.pdf"),
    ("lecture-code", "en", "zh", "agent/testing/samples/fb28-general/code.pdf"),
    ("arxiv-attention", "en", "zh", "https://arxiv.org/pdf/1706.03762"),
    ("arxiv-resnet", "en", "zh", "https://arxiv.org/pdf/1512.03385"),
    ("icao-9303-p3", "en", "zh", "https://www.icao.int/publications/Documents/9303_p3_cons_en.pdf"),
    ("bench-zh-a1", "zh", "en", "bench:zh-a1"),
    ("bench-zh-c1", "zh", "en", "bench:zh-c1"),
    ("bench-zh-l1", "zh", "en", "bench:zh-l1"),
    ("bench-fr-a1", "fr", "zh", "bench:fr-a1"),
    ("bench-fr-c1", "fr", "zh", "bench:fr-c1"),
    ("bench-en-c1", "en", "zh", "bench:en-c1"),
    # 公开的摩洛哥 RTCM 法文宣传页、规范说明（maple 12-07 翻译示例用过第一份）：多栏、色块、图文混排
    ("rtcm-depliant", "fr", "zh", "https://energypedia.info/images/e/e0/210707_D01_-_Depliant_RTCM_MA.pdf"),
    ("rtcm-bee", "fr", "zh",
     "https://energypedia.info/images/5/5f/B%C3%A2timent_%C3%89nerg%C3%A9tiquement_Performant_et_RTCM.pdf"),
    ("rtcm-outils", "fr", "zh",
     "https://energypedia.info/images/c/c8/R%C3%A8glement_Thermique_de_Construction_au_Maroc_et_Outils_Informatiques_de_Mise_en_Oeuvre.pdf"),
)

#: 设了这个环境变量（目录）就把每份样本的原文和译文 PDF 拷进去，给对比脚本用（maple 12-07 原位替换优先实验）。
KEEP_ENV = "QUALITY_BENCH_PDF_KEEP"

#: 每页归到哪一类（报告里的列，按这个顺序）。
BUCKETS = (
    ("babeldoc", "段落重排"),
    ("word", "经 Word（用上了）"),
    ("word_tried", "试了 Word 没用上→原位替换"),
    ("inplace", "原位替换（图纸、大页）"),
    ("image", "整页图像"),
    ("skip", "原样保留/空白"),
)


def classify(page: dict) -> str:
    """一页最后用了哪条路线。``route_note`` 里写着首选为什么没用上（见 core/formats/pdf/pdf_image_translation.py）。"""
    note = str(page.get("route_note") or "")
    if page.get("babeldoc_status") == "done":
        return "babeldoc"
    if page.get("word_requested") and page.get("word_status") == "done":
        return "word"
    if page.get("inplace_requested"):
        # 图纸、大页直接原位替换，不写说明；文字页先段落重排、再转 Word，都没成才落到原位替换，说明里写着原因。
        return "word_tried" if note else "inplace"
    if page.get("blank_page") or page.get("kept_reason") or page.get("kept_by_setting"):
        return "skip"
    if page.get("status") == "skipped_oversize":
        return "skip"
    return "image"


def _pages(manifest: dict) -> list[dict]:
    files = manifest.get("files") or []
    return [page for f in files for page in (f.get("pages") or [])]


def _fetch(source: str, folder: Path, name: str) -> Path:
    path = folder / f"{name}.pdf"
    if source.startswith(("http://", "https://")):
        request = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0 (quality-bench)"})
        with urllib.request.urlopen(request, timeout=120) as response:
            path.write_bytes(response.read())
    elif source.startswith("bench:"):
        from tests.quality_bench.__main__ import _select
        from tests.quality_bench.render import render

        doc = _select([source[len("bench:"):]])[0]
        docx = render(doc, folder / f"{name}-src")
        subprocess.run(
            ["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(docx.parent), str(docx)],
            check=True, capture_output=True, timeout=300,
        )
        docx.with_suffix(".pdf").replace(path)
    else:
        path.write_bytes((ROOT / source).read_bytes())
    return path


def _trim(path: Path, pages: int) -> int:
    import pymupdf

    with pymupdf.open(path) as doc:
        total = doc.page_count
        if total <= pages:
            return total
        doc.select(list(range(pages)))
        doc.save(path.with_suffix(".trim.pdf"))
    path.with_suffix(".trim.pdf").replace(path)
    return pages


def run(*, label: str, pages: int, babeldoc: bool, model: str, cleaner: str, base_url: str,
        key_env: str, judge_key_env: str, only: list[str] | None = None) -> dict:
    out: dict = {"label": label, "pages_per_sample": pages, "babeldoc": babeldoc, "model": model, "samples": []}
    with tempfile.TemporaryDirectory(prefix="qb-pdf-routes-") as tmp:
        tmp_path = Path(tmp)
        app_data = tmp_path / "app-data"
        env = {**os.environ, "TRANSLATOR_APP_DATA_DIR": str(app_data)}
        env.pop("TRANSLATOR_SIDECAR_PARENT_PID", None)
        seed = [sys.executable, "agent/testing/seed_test_model.py", "--target", str(app_data),
                "--provider", "custom_openai", "--model", model, "--base-url", base_url, "--key-env", key_env]
        if cleaner:
            seed += ["--cleaner-model", cleaner] + (["--cleaner-key-env", judge_key_env] if env.get(judge_key_env) else [])
        subprocess.run(seed, cwd=ROOT, env=env, check=True, capture_output=True, timeout=120)
        if babeldoc:
            code = ("from core.formats.pdf.babeldoc_component_install import install, installed_dirs; "
                    "install(); assert installed_dirs(), 'BabelDOC not installed'")
            done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True,
                                  text=True, timeout=1800, check=False)
            if done.returncode != 0:
                raise SystemExit(f"段落重排组件装不上：{(done.stdout + done.stderr)[-800:]}")
        for name, src_lang, target, source in SAMPLES:
            if only and name not in only:
                continue
            sample: dict = {"name": name, "direction": f"{src_lang}-{target}", "source": source}
            started = time.monotonic()
            try:
                folder = tmp_path / "in" / name
                folder.mkdir(parents=True)
                pdf = _fetch(source, folder, name)
                sample["pages"] = _trim(pdf, pages)
                done = subprocess.run(
                    [sys.executable, "-m", "cli", "translate", str(pdf), "--from", src_lang, "--to", target,
                     "--wait", "--yes", "--json"],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=3600, check=False,
                )
                if done.returncode != 0:
                    raise RuntimeError(f"CLI exited {done.returncode}: {(done.stdout + done.stderr)[-500:]}")
                history = json.loads((app_data / "task_history.json").read_text(encoding="utf-8"))
                manifest_path = ((history[0] if history else {}).get("result") or {}).get("manifest_path")
                manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
                rows = _pages(manifest)
                keep = os.environ.get(KEEP_ENV)
                if keep:
                    import shutil

                    kept = Path(keep) / label
                    kept.mkdir(parents=True, exist_ok=True)
                    shutil.copy(pdf, kept / f"{name}.src.pdf")
                    for f in manifest.get("files") or []:
                        out_pdf = Path(str(f.get("translated_pdf_path") or ""))
                        if not out_pdf.is_absolute():
                            out_pdf = Path(manifest_path).parent / out_pdf
                        if out_pdf.is_file() and out_pdf.suffix == ".pdf":
                            shutil.copy(out_pdf, kept / f"{name}.out.pdf")
                    (kept / f"{name}.manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                                                 encoding="utf-8")
                sample["routes"] = dict(Counter(classify(page) for page in rows))
                sample["notes"] = [
                    {"page": page.get("page_number"), "route": classify(page), "note": str(page.get("route_note") or "")[:300],
                     "babeldoc": str(page.get("babeldoc_message") or "")[:200]}
                    for page in rows
                ]
            except Exception as error:  # noqa: BLE001 - one broken sample must not sink the run
                sample["error"] = f"{type(error).__name__}: {error}"[-600:]
            sample["elapsed_sec"] = round(time.monotonic() - started, 1)
            print(json.dumps({k: v for k, v in sample.items() if k != "notes"}, ensure_ascii=False), flush=True)
            out["samples"].append(sample)
    return out


def report(data: dict) -> str:
    head = "| 样本 | 方向 | 页数 | " + " | ".join(title for _key, title in BUCKETS) + " |"
    lines = [f"# PDF 各路线页数：{data['label']}", "",
             (f"模型 {data['model']}；每份最多 {data['pages_per_sample']} 页；段落重排组件"
              f"{'已装' if data['babeldoc'] else '没装'}。"), "", head, "|" + "---|" * (len(BUCKETS) + 3)]
    total: Counter = Counter()
    total_pages = 0
    for sample in data["samples"]:
        if "error" in sample:
            lines.append(f"| {sample['name']} | {sample['direction']} | 出错：{sample['error'][:80]} |")
            continue
        routes = Counter(sample.get("routes") or {})
        total.update(routes)
        total_pages += sample.get("pages", 0)
        lines.append(f"| {sample['name']} | {sample['direction']} | {sample.get('pages', 0)} | "
                     + " | ".join(str(routes.get(key, 0)) for key, _t in BUCKETS) + " |")
    lines.append(f"| **合计** | | {total_pages} | " + " | ".join(
        f"{total.get(key, 0)}（{total.get(key, 0) / total_pages:.0%}）" if total_pages else "0" for key, _t in BUCKETS) + " |")
    lines += ["", "## 每页为什么", ""]
    for sample in data["samples"]:
        for note in sample.get("notes") or []:
            if note["note"] or note["babeldoc"]:
                lines.append(f"- {sample['name']} 第 {note['page']} 页（{note['route']}）：{note['note'] or note['babeldoc']}")
    return "\n".join(lines) + "\n"
