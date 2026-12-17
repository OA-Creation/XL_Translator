"""发版前巡检：一条命令把所有规范检查跑一遍，再出一张界面总览图。

用法（仓库根目录）::

    python scripts/pre_release_check.py                 # 全部检查 + 总览图
    python scripts/pre_release_check.py --quick         # 界面只查简体中文常用窗口（约 2 分钟）
    python scripts/pre_release_check.py --with-pytest   # 再加跑整套 pytest（慢，PR 检查里本来就跑）
    python scripts/pre_release_check.py --out 目录      # 报告和总览图放哪（默认 .runtime/pre-release）

每项检查都是 PR 检查里已有的那一条，这里只是按顺序一起跑并汇总，不另立标准。
某一项红了不会停，全部跑完后列出红项，退出码 1。总览图在「输出目录/界面总览.png」，
发版线程把它贴给 maple 过目（AGENTS.md §8）。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUFF_TARGETS = "config.py settings.py api cli core engines translator_adapter adapters scripts tests".split()


def steps(args: argparse.Namespace, out: Path) -> list[tuple[str, list[str], Path]]:
    py = sys.executable
    node = shutil.which("node") or "node"
    npm = shutil.which("npm") or "npm"
    fit = [node, "scripts/ui_text_fit_check.mjs", "--out", str(out / "界面文字"), "--all-shots"]
    if args.quick:
        fit += ["--locales", "zh", "--sizes", "std", "--no-pseudo"]
    plan: list[tuple[str, list[str], Path]] = [
        ("代码风格（ruff）", [py, "-m", "ruff", "check", *RUFF_TARGETS], ROOT),
        ("文档和代码一致", [py, "scripts/check_docs.py"], ROOT),
        ("界面规范（写死的值、页面自写弹窗）", [py, "scripts/check_ui_rules.py"], ROOT),
        ("循环依赖（只许减少）", [py, "scripts/check_import_cycles.py"], ROOT),
        ("格式隔离（只许减少）", [py, "scripts/check_format_isolation.py"], ROOT),
        ("界面词表（三种语言齐全）", [py, "scripts/check_i18n.py"], ROOT),
        ("架构规范（规则只经统一核心调用）", [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_architecture_rules.py"], ROOT),
        ("界面类型检查", [npm, "run", "check"], ROOT / "ui"),
        ("界面语言引擎", [node, "tests/i18n_engine.test.mjs"], ROOT),
        ("中文按词换行", [node, "tests/word_wrap.test.mjs"], ROOT),
        ("界面文字放得下 + 存下每个画面", fit, ROOT),
        ("弹出层再点收起", [node, "scripts/ui_popup_toggle_check.mjs", "--out", str(out / "弹出层")], ROOT),
        ("界面总览图", [node, "scripts/ui_overview.mjs", "--shots", str(out / "界面文字" / "shots"), "--out", str(out / "界面总览.png")], ROOT),
    ]
    if args.with_pytest:
        plan.append(("整套测试（pytest）", [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "auto", "tests"], ROOT))
    return plan


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--with-pytest", action="store_true")
    parser.add_argument("--out", default=str(ROOT / ".runtime" / "pre-release"))
    args = parser.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    results: list[tuple[str, bool, float]] = []
    for name, command, cwd in steps(args, out):
        print(f"\n━━ {name}", flush=True)
        started = time.monotonic()
        log = out / f"{name.split('（')[0]}.log"
        with log.open("w", encoding="utf-8") as handle:
            code = subprocess.run(command, cwd=cwd, stdout=handle, stderr=subprocess.STDOUT, check=False).returncode
        took = time.monotonic() - started
        tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-(3 if code == 0 else 25):]
        print("\n".join(tail))
        results.append((name, code == 0, took))

    print("\n━━ 汇总")
    for name, ok, took in results:
        print(f"{'✓' if ok else '✗'} {name}（{took:.0f} 秒）")
    failed = [name for name, ok, _ in results if not ok]
    overview = out / "界面总览.png"
    if overview.exists():
        print(f"\n界面总览图：{overview}")
    if failed:
        print(f"\n红项 {len(failed)} 处：{'、'.join(failed)}。日志在 {out}。")
        return 1
    print(f"\n全部 {len(results)} 项通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
