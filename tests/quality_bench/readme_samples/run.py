"""README「翻译效果」用的真实翻译：用中转站真模型把本目录的合成样本各翻一遍。

在 macOS 运行器上跑（quality-bench.yml 的 command=readme）：PDF 的「段落重排组件」和
「PDF 处理组件」只有 macOS / Windows 的一键安装包。输出放进 tests/quality_bench/results/readme/，
由工作流推到 quality-bench-results/<run_id> 分支，再在云端渲染成 README 的对照图。

样本都是合成的（paper.tex 自写的论文、make_boq.py 生成的清单、示例平面图），不含用户文件。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OUT = ROOT / "tests" / "quality_bench" / "results" / "readme"

# (样本, 源语言, 目标语言, 额外选项)
JOBS = [
    ("paper.docx", "en", "zh", ()),
    ("paper.pdf", "en", "zh", ()),
    ("boq.xlsx", "zh", "fr", ()),
    ("floor_plan.dxf", "zh", "fr", ("cad_display_mode=translation",)),
    # 英文版 README 的对照图：英文样本译成中文（make_boq_en.py、make_floor_plan_en.py 生成）
    ("boq_en.xlsx", "en", "zh", ()),
    ("floor_plan_en.dxf", "en", "zh", ("cad_display_mode=translation",)),
]


if os.environ.get("README_ONLY") == "urlprobe":  # 临时：封面网址试排
    subprocess.run([sys.executable, str(HERE / "url_probe.py")], check=False)
    sys.exit(0)
if os.environ.get("README_ONLY") == "showcase":  # 临时：翻译示例（摩洛哥 RTCM 宣传单页，公开）
    JOBS = [("rtcm_depliant.pdf", "fr", "zh", ())]
    os.environ["README_ONLY"] = ""


def run(cmd: list[str], env: dict[str, str], timeout: int = 3600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout, check=False)


def main() -> int:
    base_url = os.environ["RELAY_BASE_URL"]
    model = os.environ.get("README_MODEL", "gpt-6-luna")
    cleaner = os.environ.get("README_CLEANER", "gpt-6.2-sol")
    OUT.mkdir(parents=True, exist_ok=True)
    summary: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="readme-samples-") as tmp:
        work = Path(tmp)
        app_data = work / "app-data"
        env = {**os.environ, "TRANSLATOR_APP_DATA_DIR": str(app_data)}
        env.pop("TRANSLATOR_SIDECAR_PARENT_PID", None)
        env["TRANSLATOR_BABELDOC_DUMP"] = str(app_data / "babeldoc_requests.jsonl")
        # switches 输入里的 TRANSLATOR_SWITCH_X=1 等，按环境变量传给翻译（看开关后面的效果）
        for pair in os.environ.get("README_ENV", "").replace(",", " ").split():
            key, _, value = pair.partition("=")
            if key.startswith("TRANSLATOR_") and value:
                env[key] = value
        seeded = run([
            sys.executable, "agent/testing/seed_test_model.py", "--target", str(app_data),
            "--provider", "custom_openai", "--model", model, "--base-url", base_url,
            "--key-env", "RELAY_LUNA_API_KEY", "--cleaner-model", cleaner, "--cleaner-key-env", "RELAY_SOL_API_KEY",
        ], env, timeout=120)
        if seeded.returncode != 0:
            print(seeded.stderr[-1500:])
            return 1
        installer = (
            "import sys\nfrom core import pdf_component_install as p, babeldoc_component_install as b\n"
            "for name, mod in (('pdf', p), ('babeldoc', b)):\n"
            "    try:\n        mod.install(); print(name, 'installed')\n"
            "    except Exception as e:\n        print(name, 'FAILED', type(e).__name__, e)\n"
        )
        done = run([sys.executable, "-c", installer], env, timeout=1800)
        print(done.stdout[-1500:], done.stderr[-800:] if done.returncode else "")
        for name, src, dst, options in JOBS:
            only = os.environ.get("README_ONLY", "").split()
            if only and name not in only:
                continue
            job_dir = work / name.replace(".", "_")
            job_dir.mkdir()
            source = job_dir / name
            shutil.copy2(HERE / name, source)
            started = time.monotonic()
            args = [sys.executable, "-m", "cli", "translate", str(source), "--from", src, "--to", dst,
                    *[x for o in options for x in ("--option", o)], "--wait", "--yes", "--json"]
            done = run(args, env)
            item = {"sample": name, "from": src, "to": dst, "seconds": round(time.monotonic() - started, 1),
                    "exit": done.returncode}
            try:
                body = json.loads(done.stdout)
                files = (body.get("result") or {}).get("files") or []
                outputs = []
                for f in files:
                    output = f.get("output")
                    if output and Path(output).exists():
                        target = OUT / f"{Path(name).stem}_{dst}{Path(output).suffix}"
                        shutil.copy2(output, target)
                        outputs.append(target.name)
                item["outputs"] = outputs
            except ValueError:
                item["error"] = (done.stdout + done.stderr)[-1500:]
            history = app_data / "task_history.json"
            if history.exists():
                record = json.loads(history.read_text(encoding="utf-8"))[0]
                result = record.get("result") or {}
                item["state"] = record.get("state")
                item["detail"] = [f.get("detail") for f in result.get("file_results") or []]
                item["review"] = (result.get("review") or {}).get("total_count")
                item["api_calls"] = result.get("api_call_count")
                report = result.get("report_path")
                if report and Path(report).exists():
                    shutil.copy2(report, OUT / f"{Path(name).stem}_{dst}_report.md")
            # 查问题用：这一份的运行日志、段落重排接统一核心时的段落定稿（开关 pdf_reflow_core）
            stem = f"{Path(name).stem}_{dst}"
            (OUT / f"{stem}_stderr.log").write_text(done.stderr[-400000:], encoding="utf-8")
            engine_log = app_data / "run" / "cli-engine.log"  # 翻译引擎进程的 stderr（诊断细节在这里）
            if engine_log.is_file():
                shutil.copy2(engine_log, OUT / f"{stem}_engine.log")
            if (app_data / "app.log").is_file():
                shutil.copy2(app_data / "app.log", OUT / f"{stem}_task.log")
            dump = app_data / "babeldoc_requests.jsonl"
            if dump.is_file():
                shutil.move(str(dump), OUT / f"{stem}_babeldoc_requests.jsonl")
            for index, found in enumerate(sorted(app_data.rglob("candidates/page_*.pdf"))):
                shutil.copy2(found, OUT / f"{stem}_reflow_{index}_{found.name}")  # 段落重排没过检查的那一页
            # 原位替换那页的结果和写回记录（段落重排没过、改走原位替换时，看原位替换为什么也没过）
            for found in sorted(app_data.rglob("page_inplace.pdf")):
                for part in ("page_inplace.pdf", "writeback.json", "qa.json"):
                    if (found.parent / part).is_file():
                        shutil.copy2(found.parent / part, OUT / f"{stem}_inplace_{found.parent.name}_{part}")
            for index, found in enumerate(sorted(app_data.rglob("*_paragraphs.json"))):
                shutil.copy2(found, OUT / f"{stem}_paragraphs_{index}.json")
            print(json.dumps(item, ensure_ascii=False))
            summary.append(item)
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if all(item.get("outputs") for item in summary) else 1


if __name__ == "__main__":
    sys.exit(main())
