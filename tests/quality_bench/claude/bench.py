"""v11.5.0 发版前的翻译质量测试：新版对 10.5.5，翻译和裁判都用 Claude Haiku。

    python3 bench.py setup  --repo 仓库 --new 提交号     # 准备两个版本的目录和依赖，不花钱
    python3 bench.py start  --new 提交号 [--fake]        # 后台开跑；中断后用同一条命令接着跑
    python3 bench.py run    --new 提交号 [--fake]        # 同 start，但在前台跑（GitHub Actions 用）
    python3 bench.py status                              # 进度和已花的钱
    python3 bench.py stop                                # 停下，已翻完的都留着

工作目录默认 ~/Creation/xl-claude-bench，用 BENCH_HOME 改。账本所有真跑共用，累计到 18 美元就停。
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("BENCH_HOME") or Path.home() / "Creation/xl-claude-bench").resolve()
CAP = 18.0
MODEL = "claude-haiku-5-5"
OLD_REF = "v10.5.5"
DOCS = ["A", "C", "D", "D2", "E", "L", "R", "formats", "pdf"]  # 47 份，和以前的批测一样
JUDGE_GUESS = 1.8  # 第一遍后估总价用：盲评的高值
PREVIOUS = "aa31d0f6"  # 上次测过的新版：旧版和它的译文、盲评直接沿用（两次之间样本和打分代码没变）
PID = HOME / "bench.pid"
KEY_ENV = "BENCH_ANTHROPIC_KEY"  # 只交给转发站；没有时转发站读 Mac 钥匙串


def sh(*command, **kwargs):
    return subprocess.run([str(c) for c in command], check=True, text=True, **kwargs)


def python_of(kind: str) -> Path:
    return HOME / f"venv-{kind}" / "bin" / "python"


def area(fake: bool) -> Path:
    return HOME / ("fake" if fake else "real")


def say(message: str) -> None:
    print(f"[{time.strftime('%m-%d %H:%M:%S')}] {message}", flush=True)


def setup(args) -> None:
    if running():
        raise SystemExit("测试还在跑，先 stop。")
    repo = Path(args.repo).resolve()
    HOME.mkdir(parents=True, exist_ok=True)
    sh("git", "-C", repo, "fetch", "-q", "origin", "main")
    sh("git", "-C", repo, "fetch", "-q", "origin", f"refs/tags/{OLD_REF}:refs/tags/{OLD_REF}")
    if len(args.new) == 40:  # 候选可能还在 PR 分支上
        sh("git", "-C", repo, "fetch", "-q", "origin", args.new)
    commit = sh("git", "-C", repo, "rev-parse", f"{args.new}^{{commit}}", capture_output=True).stdout.strip()
    for kind, ref in (("new", commit), ("old", OLD_REF)):
        folder = HOME / kind
        if not folder.exists():
            sh("git", "-C", repo, "worktree", "add", "-q", "--detach", folder, ref)
        else:
            sh("git", "-C", folder, "checkout", "-q", "--force", "--detach", ref)
        if not python_of(kind).exists():
            sh(args.python, "-m", "venv", HOME / f"venv-{kind}")
        sh(python_of(kind), "-m", "pip", "install", "-q", "--constraint", "constraints-release-py311.txt",
           "--requirement", "requirements.txt", "PyMuPDF>=1.24,<2", cwd=folder)
    # 和 quality-bench.yml 的 app_ref 一样：旧程序翻译，样本和打分用新版的尺子。
    shutil.rmtree(HOME / "old/tests/quality_bench", ignore_errors=True)
    shutil.copytree(HOME / "new/tests/quality_bench", HOME / "old/tests/quality_bench",
                    ignore=shutil.ignore_patterns("results", "__pycache__"))
    shutil.copy(HOME / "new/agent/testing/seed_test_model.py", HOME / "old/agent/testing/seed_test_model.py")
    (HOME / "commit").write_text(commit, encoding="utf-8")
    print(f"准备好了：新版 {commit[:8]}，旧版 {OLD_REF}")


def running() -> int:
    """正在跑的主进程号；没有时 0。核对命令行，免得认错被系统复用的进程号。"""
    try:
        pid = int(PID.read_text())
    except (OSError, ValueError):
        return 0
    shown = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout
    return pid if "bench.py" in shown and ("_work" in shown or " run " in shown) else 0


def ready_to_run(args) -> tuple[str, Path]:
    if running():
        raise SystemExit("已经在跑了，用 status 看进度。")
    commit = (HOME / "commit").read_text().strip() if (HOME / "commit").exists() else ""
    if not commit or not args.new or len(args.new) < 7 or not commit.startswith(args.new):
        raise SystemExit("还没有为这个提交号跑过 setup（提交号至少写 7 位）。")
    base = area(args.fake)
    base.mkdir(parents=True, exist_ok=True)
    (base / "STOPPED").unlink(missing_ok=True)
    return commit, base


def run(args) -> int:
    args.new, _ = ready_to_run(args)
    return work(args)


def start(args) -> None:
    commit, base = ready_to_run(args)
    command = [sys.executable, str(HERE / "bench.py"), "_work", "--new", commit]
    command += ["--fake"] * args.fake + ["--go-on"] * args.go_on + (["--docs", *args.docs] if args.docs else [])
    if shutil.which("caffeinate"):
        command = ["caffeinate", "-i", *command]  # 只防空闲休眠，屏幕照常会关
    with open(base / "log.txt", "a", encoding="utf-8") as log:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                         env={**os.environ, "BENCH_HOME": str(HOME)})
    print(f"已在后台开跑。日志：{base / 'log.txt'}")


def money(base: Path) -> tuple[float, dict]:
    spent, tags = 0.0, collections.defaultdict(collections.Counter)
    opened: dict[int, float] = {}
    path = base / "ledger.jsonl"
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row["kind"] == "reserve":
            opened[row["id"]] = row["usd"]
            continue
        opened.pop(row["id"], None)
        spent += row["usd"]
        c = tags[row.get("tag", "")]
        c["usd"] += row["usd"]
        c["calls"] += 1
        for k in ("in", "write", "read", "out"):
            c[k] += row.get(k, 0)
        if row["status"] != 200:
            c["failed"] += 1
        elif row.get("stop") not in ("end_turn", None):
            c[f"stop:{row['stop']}"] += 1
    return spent + sum(opened.values()), tags


def cost_table(base: Path) -> str:
    spent, tags = money(base)
    lines = [f"已花（含在途预留）{spent:.2f} 美元，上限 {CAP:.0f} 美元。", "",
             "| 部分 | 请求 | 失败 | 截断 | 拒答 | 新输入 | 写缓存 | 读缓存 | 输出 | 美元 |", "|---|---|---|---|---|---|---|---|---|---|"]
    for tag, c in sorted(tags.items()):
        lines.append(f"| {tag} | {c['calls']} | {c['failed']} | {c['stop:max_tokens']} | {c['stop:refusal']} | {c['in']:,} |"
                     f" {c['write']:,} | {c['read']:,} | {c['out']:,} | {c['usd']:.3f} |")
    return "\n".join(lines)


def status(args) -> None:
    print("正在跑" if running() else "没在跑")
    for fake in (False, True):
        base = area(fake)
        if not (base / "log.txt").exists():
            continue
        print(f"\n== {'假模型' if fake else '真跑'}\n{cost_table(base)}\n\n日志最后几行：")
        print("\n".join((base / "log.txt").read_text(encoding="utf-8").splitlines()[-6:]))


def stop(args) -> None:
    pid = running()
    if not pid:
        print("没在跑。")
        return
    os.kill(pid, signal.SIGTERM)
    for _ in range(40):
        if not running():
            break
        time.sleep(0.5)
    print("还没停下，过一会再看 status。" if running() else "已停。翻完的都在，再运行 start 就接着跑。")


class Finished(Exception):
    pass


def carry_over(base: Path, out: Path, old: str) -> None:
    """把上次的旧版和新版结果搬进这次的目录；已经有的不覆盖，所以续跑时没有影响。"""
    source = base / PREVIOUS
    if source == out or not source.exists():
        return
    prefixes = (old, f"new-{PREVIOUS}", "probe-old")
    for folder in ("runs", "jobs", "judgments", "fluctuation"):
        for item in sorted((source / folder).glob("*")):
            names = item.name.removesuffix(".json").split("__")
            if not all(n.startswith(prefixes) for n in names) or (out / folder / item.name).exists():
                continue
            (out / folder).mkdir(parents=True, exist_ok=True)
            (shutil.copytree if item.is_dir() else shutil.copy)(item, out / folder / item.name)


def work(args) -> int:
    PID.write_text(str(os.getpid()))
    base = area(args.fake)
    commit = args.new
    out = base / (commit[:8] + ("-sample" if args.docs else ""))  # 小样本另放，免得全量时被当成已经翻完
    out.mkdir(parents=True, exist_ok=True)
    docs = args.docs or DOCS
    old, new = "v10.5.5", f"new-{commit[:8]}"
    previous = f"new-{PREVIOUS}"
    if not args.docs:
        carry_over(base, out, old)
    compare_previous = (out / "runs" / f"{previous}-1.json").exists() and previous != new
    children: list[subprocess.Popen] = []

    def on_term(*_):
        raise Finished("收到停止要求")

    signal.signal(signal.SIGTERM, on_term)
    token = secrets.token_hex(24)
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(("TRANSLATOR_", "QUALITY_BENCH_", "ANTHROPIC_", "RELAY_", KEY_ENV))}
    clean.update(BENCH_GATEWAY_TOKEN=token, BENCH_MODEL=MODEL, PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")

    def spawn(command, env, **kwargs):
        child = subprocess.Popen([str(c) for c in command], env=env, stdin=subprocess.DEVNULL, start_new_session=True, **kwargs)
        children.append(child)
        return child

    code = 1
    try:
        ready = base / "gateway.port"
        ready.unlink(missing_ok=True)
        gateway = spawn([python_of("new"), HERE / "gateway.py", "--ledger", base / "ledger.jsonl", "--ready", ready,
                         "--cap", CAP, *(["--fake"] if args.fake else [])],
                        {**clean, "PYTHONPATH": str(HOME / "new"),
                         **({KEY_ENV: os.environ[KEY_ENV]} if os.environ.get(KEY_ENV) and not args.fake else {})})
        for _ in range(240):
            if ready.exists() or gateway.poll() is not None:
                break
            time.sleep(0.5)
        if not ready.exists():
            raise Finished("转发站没起来，原因见上一行")
        proxy = f"http://127.0.0.1:{ready.read_text()}"
        app_env = {k: v for k, v in clean.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
        # https 也指到转发站（它一律拒绝）：测试期间软件连不出去，不会碰更新、反馈这些服务。
        app_env.update({name: proxy for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")})
        # 盲评和存任务历史之类万一没带临时目录，也不会落到真实数据里；每份样本另有自己的临时目录。
        scratch = base / "scratch-app-data"
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir()
        app_env["TRANSLATOR_APP_DATA_DIR"] = str(scratch)

        def worker(kind, action, *labels, picked=docs):
            return spawn([python_of(kind), HERE / "worker.py", "--app", HOME / kind, "--out", out, action, *labels,
                          "--docs", *picked], app_env, cwd=HOME / kind)

        def wait(what, *procs):
            codes = [p.wait() for p in procs]
            if gateway.poll() is not None:
                raise Finished("转发站中途退出")
            if (base / "STOPPED").exists():
                raise Finished((base / "STOPPED").read_text(encoding="utf-8").strip())
            if any(codes):
                raise Finished(f"{what} 没完成（退出码 {codes}），原因见上面")

        def translate(what, pairs):
            """有几份没翻成时只补那几份，最多补两次。"""
            for left in (2, 1, 0):
                procs = [worker(kind, "run", label) for kind, label in pairs]
                codes = [p.wait() for p in procs]
                if set(codes) <= {0, 4} and any(codes) and left and gateway.poll() is None:
                    say(f"{what}：有几份没翻成，补一次")
                    continue
                return wait(what, *procs)

        if not (out / "runs" / "probe-new.json").exists() or not (out / "runs" / "probe-old.json").exists():
            say("先用一份小样本试两版（几分钱以内）")
            wait("小样本", worker("old", "run", "probe-old", picked=["zh-a2"]), worker("new", "run", "probe-new", picked=["zh-a2"]))
        for i in (1, 2, 3):
            started = time.monotonic()
            say(f"第 {i} 遍：两版同时翻")
            translate(f"第 {i} 遍", (("old", f"{old}-{i}"), ("new", f"{new}-{i}")))
            spent, tags = money(base)
            say(f"第 {i} 遍完成，用时 {(time.monotonic() - started) / 60:.0f} 分钟，累计 {spent:.2f} 美元")
            if i == 1:
                guess = spent + 2 * ((0 if compare_previous else tags[f"{old}-1"]["usd"]) + tags[f"{new}-1"]["usd"]) + JUDGE_GUESS
                say(f"照第一遍估，全部做完约 {guess:.1f} 美元")
                if guess > CAP and not args.go_on:
                    raise Finished("会超过上限，先停在第一遍。要接着跑就在 start 后面加 --go-on")
        say("盲评：两版各自三遍互比，再新旧对比三次")
        wait("盲评", worker("new", "judge", old, new))
        pairs = [(old, new)]
        if compare_previous:
            say(f"盲评：和上次的 {PREVIOUS} 比三次")
            wait("盲评（和上次比）", worker("new", "judge", previous, new))
            pairs.append((previous, new))
        report = [f"# {OLD_REF} 对 {commit[:8]}", "", "翻译和裁判：" + MODEL + ("（假模型，数字没有意义）" if args.fake else ""), ""]
        for a, b in pairs:
            for i in (1, 2, 3):
                for half in ("all", "holdout"):
                    report += [(out / "reports" / f"{a}-{i}__{b}-{i}__{half}.md").read_text(encoding="utf-8"), ""]
        report += ["# 花费", "", cost_table(base), ""]
        (out / "总报告.md").write_text("\n".join(report), encoding="utf-8")
        say(f"全部完成。报告：{out / '总报告.md'}")
        code = 0
    except Finished as reason:
        say(f"停在这里：{reason}")
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        # 先停翻译再停转发站，在途请求的费用才记得上；每个子进程自成一组，连它开的命令行一起停。
        for child in reversed(children):
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(child.pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    continue
        PID.unlink(missing_ok=True)
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("setup")
    p.add_argument("--repo", required=True)
    p.add_argument("--new", required=True)
    p.add_argument("--python", default="python3.11")
    for name in ("start", "run", "_work"):
        p = sub.add_parser(name)
        p.add_argument("--new", required=True)
        p.add_argument("--fake", action="store_true")
        p.add_argument("--go-on", action="store_true", help="第一遍后估价超上限也接着跑，到上限照样停")
        p.add_argument("--docs", nargs="*", help="只跑这几份（试跑用）")
    sub.add_parser("status")
    sub.add_parser("stop")
    args = parser.parse_args()
    return {"setup": setup, "start": start, "run": run, "status": status, "stop": stop, "_work": work}[args.command](args) or 0


if __name__ == "__main__":
    sys.exit(main())
