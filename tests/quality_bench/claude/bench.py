"""提示词几个版本的对比：同一个提交，用开关切换，翻译走 Claude（只在测试分支上，不合进 main）。

    python3 bench.py setup --repo 仓库 --new 提交号
    python3 bench.py run   --new 提交号 [--fake] [--docs ...] [选项=值 ...]

选项：model=模型名  arms=名字:开关=值+开关=值,名字:…（各组同时翻）  passes=1,2,3  cap=美元  workers=每组同时几份
judge=旧:新,旧:新（翻完后盲评；passes 留空就只盲评）。工作目录用 BENCH_HOME 指定，账本累计到 cap 就停。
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
JUDGE = "claude-haiku-5-5"  # 所有模型的盲评都用它
DOCS = ["A", "C", "D", "D2", "E", "L", "R", "formats", "pdf", "fresh"]
JUDGE_GUESS = 1.8  # 第一遍后估总价用：盲评的高值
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
    if len(args.new) == 40:  # 候选可能还在 PR 分支上
        sh("git", "-C", repo, "fetch", "-q", "origin", args.new)
    commit = sh("git", "-C", repo, "rev-parse", f"{args.new}^{{commit}}", capture_output=True).stdout.strip()
    for kind, ref in (("new", commit),):
        folder = HOME / kind
        if not folder.exists():
            sh("git", "-C", repo, "worktree", "add", "-q", "--detach", folder, ref)
        else:
            sh("git", "-C", folder, "checkout", "-q", "--force", "--detach", ref)
        if not python_of(kind).exists():
            sh(args.python, "-m", "venv", HOME / f"venv-{kind}")
        sh(python_of(kind), "-m", "pip", "install", "-q", "--constraint", "constraints-release-py311.txt",
           "--requirement", "requirements.txt", "PyMuPDF>=1.24,<2", cwd=folder)
    (HOME / "commit").write_text(commit, encoding="utf-8")
    print(f"准备好了：{commit[:8]}")


def running() -> int:
    """正在跑的主进程号；没有时 0。核对命令行，免得认错被系统复用的进程号。"""
    try:
        pid = int(PID.read_text())
    except (OSError, ValueError):
        return 0
    shown = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout
    return pid if "bench.py" in shown and ("_work" in shown or " run " in shown) else 0


def options(pairs) -> dict:
    opts = {"model": "claude-haiku-5-5", "arms": "off:,on:PROMPT_BRIEF=1", "passes": "1,2,3", "cap": "18", "workers": "4", "judge": ""}
    for pair in pairs:
        name, _, value = pair.partition("=")
        if name not in opts:
            raise SystemExit(f"不认识的选项：{pair}")
        opts[name] = value
    return opts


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


def cost_table(base: Path, cap: str = "") -> str:
    spent, tags = money(base)
    lines = [f"已花（含在途预留）{spent:.2f} 美元，上限 {cap or '见上次运行'} 美元。", "",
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


def work(args) -> int:
    PID.write_text(str(os.getpid()))
    base = area(args.fake)
    commit = args.new
    out = base / (commit[:8] + ("-sample" if args.docs else ""))  # 小样本另放，免得全量时被当成已经翻完
    out.mkdir(parents=True, exist_ok=True)
    docs = args.docs or DOCS
    opts = options(args.options)
    arms = {}
    for arm in filter(None, opts["arms"].split(",")):
        name, _, switches = arm.partition(":")
        arms[name] = {f"TRANSLATOR_SWITCH_{k}": v for k, v in (pair.split("=") for pair in filter(None, switches.split("+")))}
    passes = [int(i) for i in filter(None, opts["passes"].split(","))]
    judged = [pair.split(":") for pair in filter(None, opts["judge"].split(","))]
    children: list[subprocess.Popen] = []

    def on_term(*_):
        raise Finished("收到停止要求")

    signal.signal(signal.SIGTERM, on_term)
    token = secrets.token_hex(24)
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(("TRANSLATOR_", "QUALITY_BENCH_", "ANTHROPIC_", "RELAY_", KEY_ENV))}
    clean.update(BENCH_GATEWAY_TOKEN=token, BENCH_MODEL=opts["model"], BENCH_JUDGE=JUDGE, PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")

    def spawn(command, env, **kwargs):
        child = subprocess.Popen([str(c) for c in command], env=env, stdin=subprocess.DEVNULL, start_new_session=True, **kwargs)
        children.append(child)
        return child

    code = 1
    try:
        ready = base / "gateway.port"
        ready.unlink(missing_ok=True)
        gateway = spawn([python_of("new"), HERE / "gateway.py", "--ledger", base / "ledger.jsonl", "--ready", ready,
                         "--cap", opts["cap"], "--model", opts["model"], *(["--fake"] if args.fake else [])],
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

        def worker(switches, action, *labels):
            return spawn([python_of("new"), HERE / "worker.py", "--app", HOME / "new", "--out", out, "--workers", opts["workers"],
                          "--docs", *docs, "--action", action, *labels], {**app_env, **switches}, cwd=HOME / "new")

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
                procs = [worker(switches, "run", label) for label, switches in pairs]
                codes = [p.wait() for p in procs]
                if set(codes) <= {0, 4} and any(codes) and left and gateway.poll() is None:
                    say(f"{what}：有几份没翻成，补一次")
                    continue
                return wait(what, *procs)

        for i in passes:
            started = time.monotonic()
            say(f"第 {i} 遍：{'、'.join(arms)} 同时翻")
            translate(f"第 {i} 遍", [(f"{name}-{i}", switches) for name, switches in arms.items()])
            say(f"第 {i} 遍完成，用时 {(time.monotonic() - started) / 60:.0f} 分钟，累计 {money(base)[0]:.2f} 美元")
        for old, new in judged:
            say(f"盲评 {old} 对 {new}")
            wait("盲评", worker({}, "judge", old, new))
            report = [f"# {old} 对 {new}，裁判 {JUDGE}", ""]
            for i in (1, 2, 3):
                for half in ("all", "holdout"):
                    report += [(out / "reports" / f"{old}-{i}__{new}-{i}__{half}.md").read_text(encoding="utf-8"), ""]
            (out / f"盲评-{old}-{new}.md").write_text("\n".join(report), encoding="utf-8")
        say(cost_table(base, opts["cap"]))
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
    p = sub.add_parser("run")
    p.add_argument("--new", required=True)
    p.add_argument("--fake", action="store_true")
    p.add_argument("--docs", nargs="*", help="只跑这几份（试跑用）")
    p.add_argument("--options", nargs="*", default=[])
    sub.add_parser("status")
    sub.add_parser("stop")
    args = parser.parse_args()
    return {"setup": setup, "run": run, "status": status, "stop": stop}[args.command](args) or 0


if __name__ == "__main__":
    sys.exit(main())
