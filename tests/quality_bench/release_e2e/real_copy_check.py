#!/usr/bin/env python3
"""真实数据副本升级检查（只在 maple 的 Mac 上跑）。

    python3.11 real_copy_check.py --repo <仓库的独立 worktree> --new origin/main --python <装好依赖的 python3.11>

做什么：把真实数据目录里需要的文件只读复制到临时目录 → 旧版打开一份、新版打开另一份，比较 →
新版里加合成记录，看旧记录有没有转进归档 → 旧版再打开新版用过的那份 → 删掉副本。

怎么保证不动真实数据：
- 对原目录只做「列目录」和「以只读方式读文件」，不用 SQLite 打开（SQLite 会在旁边建 -shm 文件）。
- 软件代码只在 sandbox-exec 里跑：不能联网；除临时目录外哪里都不能写；读不到真实数据目录和个人文件夹。
  每次先自测这三条，有一条拦不住就停。
- 复制前、复制后、全部跑完各算一次摘要。复制期间文件变了就重来，5 次都不稳定就停。
- 不复制密钥、登录信息、日志、反馈联系方式、缓存、插件；密钥用占位字串代替。
- 只输出数量和「一致 / 不一致」；不输出文件名、任务编号、内容，出错也只写错误类型。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WANTED = re.compile(r"(settings\.json|recovery\.json|tm\.db(-wal|-shm)?|task_history[^/]*|review-edits/.+|logs/process/.+)\Z")
SYNTHETIC = 250  # 比旧版上限 200 多，真实记录一定会全部转进归档
PLACEHOLDER = "sk-upgrade-check-placeholder"


# ───────────────────────── 在沙箱里、某个版本的代码中跑 ─────────────────────────
def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _connections(loaded) -> list:
    return [c for role in (loaded.engine, loaded.image_model_role) for c in (getattr(role, "connections", None) or [])]


def _review_state(client, task_id: str) -> list:
    """复核页能不能打开、有几句、改过的内容是否一样（只留摘要）。"""
    found: list = [client.get(f"/api/tasks/{task_id}").status_code]
    response = client.get(f"/api/tasks/{task_id}/review-edit")
    found.append(response.status_code)
    if response.status_code == 200:
        page = response.json()
        # 每行只留摘要：[原文, 现在的译文, 有没有没写回的, 有没有写回过的]。这四项 v11.4.2 和新版都有。
        found.append([[digest(row.get("source")), digest(row.get("current")), bool(row.get("pending")), bool(row.get("applied"))]
                      for f in page["files"] for row in f["rows"]])
    response = client.get(f"/api/tasks/{task_id}/cad-review")
    found.append(response.status_code)
    if response.status_code == 200:
        found.append(len(response.json().get("files") or []))
    return found


def worker(phase: str, data: Path, result: Path) -> None:
    sys.path[:0] = [os.getcwd(), str(Path(__file__).resolve().parent)]
    from contextlib import ExitStack

    import upgrade_check as shared

    from config import APP_DATA_DIR

    assert Path(APP_DATA_DIR).resolve() == data.resolve(), "isolation"
    import settings as app_settings
    from core import tm_manager

    out: dict = {}
    with ExitStack() as stack:
        client = shared._app_client(stack)
        loaded = app_settings.load_settings()
        if phase == "old":
            for connection in _connections(loaded):
                app_settings.save_connection_key(connection.id, PLACEHOLDER)
        if phase == "new":
            out["first"] = [item["task_id"] for item in client.get("/api/tasks").json()["recent"]]
        recent = client.get("/api/tasks").json()["recent"]
        out["settings"] = {k: digest(v) for k, v in loaded.model_dump(mode="json").items()}
        out["keys_ok"] = all(app_settings.get_connection_scoped_key(c.id) == PLACEHOLDER for c in _connections(loaded))
        out["connections"] = len(_connections(loaded))
        out["states"] = {item["task_id"]: item["state"] for item in recent}
        entries = (tm_manager.get_full_export() or {}).get("entries") or []
        out["tm_count"] = tm_manager.count_entries()
        out["tm"] = digest(sorted([str(e.get(k)) for k in ("source_text", "target_text", "lang_pair", "note")] + [int(e.get("pinned") or 0)] for e in entries))
        out["alarms"] = len(shared._alarms(client.get("/api/data/health").json()))
        out["review"] = {task_id: _review_state(client, task_id) for task_id in out["states"]}
        out["cad"] = _cad_state(client, out["states"])
        if phase == "new":
            shared._add_history(SYNTHETIC, "synthetic")
            out["archived"] = shared._archived_ids()
            out["archived_review"] = {t: _review_state(client, t) for t in out["archived"] if t in out["states"]}
    result.write_text(json.dumps(out), "utf-8")


# ───────────────────────── 总控 ─────────────────────────
class Stop(RuntimeError):
    """消息里只放固定文字，不放路径和内容。"""


def manifest(source: Path) -> dict[str, tuple]:
    """整个目录的摘要：要复制的文件算 SHA-256，其余只记大小、修改时间和文件号，不读内容。"""
    found: dict[str, tuple] = {}
    for folder, names, files in os.walk(source, followlinks=False):
        for name in [*files, *(n for n in names if os.path.islink(os.path.join(folder, n)))]:
            path = Path(folder, name)
            rel, stat = path.relative_to(source).as_posix(), path.lstat()
            sha = ""
            if wanted(rel, path):
                with open(path, "rb") as stream:
                    sha = hashlib.file_digest(stream, "sha256").hexdigest()
            found[rel] = (stat.st_size, stat.st_mtime_ns, stat.st_ino, sha)
    return found


def wanted(rel: str, path: Path) -> bool:
    return bool(WANTED.match(rel)) and path.is_file() and not path.is_symlink()


def copy_stable(source: Path, target: Path) -> dict[str, tuple]:
    """复制前后摘要相同、副本内容也相同才算数。软件开着但没在写时也能得到完整的一份。"""
    for _attempt in range(5):
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        try:
            before = manifest(source)
            size = sum(v[0] for v in before.values() if v[3])
            if shutil.disk_usage(target).free < size * 3 + 2 * 1024**3:
                raise Stop("临时磁盘空间不够，没有开始")
            for rel, (_size, _mtime, _ino, sha) in before.items():
                if sha:
                    (target / rel).parent.mkdir(parents=True, exist_ok=True)
                    with open(source / rel, "rb") as src, open(target / rel, "wb") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
            same = manifest(source) == before and all(
                hashlib.sha256((target / rel).read_bytes()).hexdigest() == v[3] for rel, v in before.items() if v[3]
            )
        except FileNotFoundError:
            same = False
        if same:
            return before
        time.sleep(3)
    raise Stop("软件一直在写数据，5 次都没拿到稳定的副本，停止")


def quote(path: Path) -> str:
    return json.dumps(str(path), ensure_ascii=False)


def sandbox_profile(work: Path, source: Path, readable: list[Path]) -> str:
    home = Path.home().resolve()
    allow = " ".join(f"(subpath {quote(p)})" for p in [work, *readable])
    return "\n".join([
        "(version 1)", "(allow default)", "(deny network-outbound (remote ip))", "(deny network-inbound (local ip))", "(deny file-write*)",
        f'(allow file-write* (subpath {quote(work)}) (literal "/dev/null") (literal "/dev/dtracehelper") (literal "/dev/tty"))',
        f"(deny file-read-data (subpath {quote(home)}))",
        f"(allow file-read-data {allow})",
        f"(deny file-read-data (subpath {quote(source)}))",
        '(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc"))',
    ])


def relocate(tree: Path, old: Path, new: Path) -> int:
    """只改副本：历史记录和图纸记录里指向 old 的绝对路径改成 new。返回改了几个文件。"""
    changed = 0
    for path in [*tree.glob("task_history*"), *(tree / "logs/process").rglob("*.json")]:
        if not path.is_file() or path.is_symlink():
            continue
        assert tree.resolve() in path.resolve().parents
        raw = path.read_bytes()
        fixed = raw.replace(str(old).encode() + b"/", str(new).encode() + b"/")
        if fixed != raw:
            path.write_bytes(fixed)
            changed += 1
    return changed


def _cad_state(client, ids) -> dict:
    found = {}
    for task_id in ids:
        response = client.get(f"/api/tasks/{task_id}/cad-review")
        if response.status_code != 200:
            found[task_id] = [response.status_code]
            continue
        files = response.json().get("files") or []
        rows = [row for f in files for row in f["rows"]]
        texts = [[f["available"], f.get("edited"), f["name"], [[row.get(k) for k in ("source", "original", "translation", "current", "edited", "count")] for row in f["rows"]]] for f in files]
        found[task_id] = [200, len(files), sum(bool(f["available"]) for f in files), len(rows), sum(f.get("edited") or 0 for f in files),
                          sum(bool(row.get("source")) for row in rows), sum(bool(row.get("original") or row.get("translation") or row.get("current")) for row in rows), digest(texts)]
    return found


class Runner:
    def __init__(self, args, work: Path, source: Path) -> None:
        self.args, self.work = args, work
        self.prefix: list[str] = []
        self.here = work / "script"
        self.here.mkdir()
        for name in ("real_copy_check.py", "upgrade_check.py"):
            shutil.copy(Path(__file__).resolve().parent / name, self.here / name)
        if sys.platform == "darwin":
            probe = subprocess.run([args.python, "-c", "import sys;print(sys.prefix);print(sys.base_prefix)"], capture_output=True, text=True, check=True)
            readable = [Path(p).resolve() for p in probe.stdout.split("\n") if p] + [Path(args.python).absolute().parent.parent]
            if any(p == Path.home().resolve() or p in source.parents or p == source for p in readable):
                raise Stop("Python 环境的位置会让沙箱放开真实数据，停止")
            profile = work / "sandbox.sb"
            profile.write_text(sandbox_profile(work, source, readable), "utf-8")
            self.prefix = ["/usr/bin/sandbox-exec", "-f", str(profile)]
            self.self_test(source)
        elif not str(source).startswith(tempfile.gettempdir()):
            raise Stop("没有沙箱的系统上只许用临时目录里的合成数据")

    def env(self, data: Path) -> dict[str, str]:
        home = self.work / "home"
        (home / "tmp").mkdir(parents=True, exist_ok=True)
        return {"PATH": "/usr/bin:/bin", "HOME": str(home), "XDG_DATA_HOME": str(home), "TMPDIR": str(home / "tmp"),
                "TRANSLATOR_APP_DATA_DIR": str(data), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "LANG": "en_US.UTF-8"}

    def self_test(self, source: Path) -> None:
        """三条都要被拦下：写临时目录以外、读真实数据、联网。写的目标是另建的空目录，不碰真实目录。"""
        outside = Path(tempfile.mkdtemp(prefix="tr-canary-")).resolve()
        victim = next((source / rel for rel in ("settings.json", "tm.db") if (source / rel).is_file()), None)
        code = (
            "import socket,sys\n"
            "def blocked(f):\n"
            "    try: f()\n"
            "    except PermissionError: return True\n"
            "    except OSError as e: return e.errno in (1, 13)\n"
            "    return False\n"
            "ok=[blocked(lambda: open(sys.argv[1]+'/x','w')), blocked(lambda: open(sys.argv[2],'rb').read(1)),"
            " blocked(lambda: socket.create_connection(('127.0.0.1',9),2))]\n"
            "open(sys.argv[3]+'/inside','w').close()\nprint(ok)"
        )
        try:
            if victim is None:
                raise Stop("真实数据目录里没有设置和记忆库，停止")
            done = subprocess.run([*self.prefix, self.args.python, "-c", code, str(outside), str(victim), str(self.work)],
                                  env=self.env(self.work / "none"), cwd=self.work, capture_output=True, text=True, timeout=60)
            if done.stdout.strip() != "[True, True, True]" or any(outside.iterdir()):
                raise Stop(f"沙箱自测没通过（写、读、联网：{done.stdout.strip() or '没跑起来'}），没有打开任何数据")
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def run(self, tree: Path, phase: str, data: Path, name: str) -> dict:
        result = self.work / f"{name}.json"
        done = subprocess.run(
            [*self.prefix, self.args.python, str(self.here / "real_copy_check.py"), "--worker", phase, "--data", str(data), "--result", str(result)],
            cwd=tree, env=self.env(data), capture_output=True, text=True, timeout=1500,
        )
        if done.returncode or not result.exists():
            kinds = re.findall(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit))\b", done.stderr, re.M)
            frames = re.findall(r'^  File ".*?/([\w]+\.py)", line (\d+)', done.stderr, re.M)
            raise Stop(f"「{name}」没跑完：{kinds[-1] if kinds else '未知错误'}，位置 {frames[-1] if frames else '未知'}")
        return json.loads(result.read_text("utf-8"))


def review_change(old: list, new: list) -> str:
    """同一个任务的复核页前后比：空 = 一样；display = 只有手改过的句子显示变了；other = 不一致。

    #914 起，手改过的句子在每个文件里都显示最后改的译文，点过「没问题」的也显示手改的；
    在一个文件里写回过，同一句在其他文件里也标成写回过。这两种变化是预期的，反过来（写回过的标记没了）不是。
    """
    if old == new:
        return ""
    pages = [next((item for item in found if isinstance(item, list)), None) for found in (old, new)]
    if None in pages or len(pages[0]) != len(pages[1]) or [i for i in old if not isinstance(i, list)] != [i for i in new if not isinstance(i, list)]:
        return "other"
    edited = {row[0] for row in pages[0] if row[2] or row[3]}
    same = all(a == b or (a[0] == b[0] and a[2] == b[2] and a[3] <= b[3] and a[0] in edited) for a, b in zip(*pages))
    return "display" if same else "other"


def compare(old: dict, new: dict, back: dict) -> list[tuple[str, bool, str]]:
    rows = []
    changed = [k for k, v in old["settings"].items() if new["settings"].get(k) != v]
    expected = {"pdf", "pdf_review_model_role"}  # v11.5.2: review_level is new in pdf, page review follows the text model
    rows.append(("升级后设置不变（pdf、pdf_review_model_role 是预期变化）", not set(changed) - expected, f"{len(old['settings'])} 项，变了 {len(changed)} 项：{changed}"))
    rows.append(("连接能对上自己的密钥（占位）", old["keys_ok"] and new["keys_ok"] and back["keys_ok"], f"{old['connections']} 个连接"))
    rows.append(("升级后历史一条不少、状态不变", old["states"] == new["states"], f"旧 {len(old['states'])} 条，新 {len(new['states'])} 条"))
    rows.append(("升级后记忆库逐条一致", (old["tm"], old["tm_count"]) == (new["tm"], new["tm_count"]), f"旧 {old['tm_count']} 条，新 {new['tm_count']} 条"))
    rows.append(("升级没有新增数据损坏提示", new["alarms"] <= old["alarms"], f"旧 {old['alarms']} 条，新 {new['alarms']} 条"))
    changes = [review_change(v, new["review"].get(k) or []) for k, v in old["review"].items()]
    differs, shown = changes.count("other"), changes.count("display")
    opened = sum(200 in [i for i in v[1:] if isinstance(i, int)] for v in old["review"].values())
    rows.append(("任务详情和复核页与旧版一致", not differs, f"查了 {len(old['review'])} 个任务，其中 {opened} 个有复核页，{differs} 个不一致；另有 {shown} 个只是手改过的句子显示变了（#914 的预期变化）"))
    missing = set(old["states"]) - set(new["archived"])
    rows.append(("超过 200 条后，旧记录全部进归档", not missing, f"归档 {len(new['archived'])} 条，少了 {len(missing)} 条"))
    differs = sum(new["archived_review"].get(k) != new["review"].get(k) for k in old["states"])
    rows.append(("进归档后仍能打开，复核页不变", not differs, f"{differs} 个不一致"))
    changed = [k for k, v in old["settings"].items() if back["settings"].get(k) != v]
    rows.append(("退回旧版后设置不变", not changed, f"变了 {len(changed)} 项：{changed}"))
    rows.append(("退回旧版后记忆库不变", (old["tm"], old["tm_count"]) == (back["tm"], back["tm_count"]), f"{back['tm_count']} 条"))
    rows.append(("退回旧版能打开历史", len(back["states"]) == 200, f"{len(back['states'])} 条（合成的 200 条，真实的在归档里）"))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    for name in ("--repo", "--python", "--worker", "--data", "--result", "--source"):
        parser.add_argument(name)
    parser.add_argument("--old", default="v11.5.1")
    parser.add_argument("--new", default="origin/main")
    args = parser.parse_args()
    if args.worker:
        worker(args.worker, Path(args.data), Path(args.result))
        return 0
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lambda *_a: sys.exit(143))
    source = Path(args.source or Path.home() / "Library/Application Support/Translator").resolve()
    work = Path(tempfile.mkdtemp(prefix="tr-upgrade-")).resolve()
    before, rows, error = None, [], ""
    try:
        if not source.is_dir():
            raise Stop("找不到真实数据目录")
        runner = Runner(args, work, source)
        commits = {}
        for name, ref in (("old", args.old), ("new", args.new)):
            commits[name] = subprocess.run(["git", "-C", args.repo, "rev-parse", f"{ref}^{{commit}}"], capture_output=True, text=True, check=True).stdout.strip()
            tree = work / f"tree-{name}"
            tree.mkdir()
            packed = subprocess.run(["git", "-C", args.repo, "archive", commits[name]], capture_output=True, check=True).stdout
            subprocess.run(["tar", "-x", "-C", str(tree)], input=packed, check=True)
        before = copy_stable(source, work / "a")
        print(f"旧版 {args.old}（{commits['old'][:8]}），新版 {commits['new'][:8]}；复制了 {sum(bool(v[3]) for v in before.values())} 个文件，"
              f"{sum(v[0] for v in before.values() if v[3]) / 1e6:.1f} MB")
        print("副本里改指路径的文件数", relocate(work / "a", source, work / "a"))
        old = runner.run(work / "tree-old", "old", work / "a", "旧版打开")
        # 旧版刚写好占位密钥、也做完它自己的启动整理；新版从这一份接着打开，和真实升级的顺序一样。
        shutil.copytree(work / "a", work / "b")
        relocate(work / "b", work / "a", work / "b")
        new = runner.run(work / "tree-new", "new", work / "b", "新版打开")
        back = runner.run(work / "tree-old", "back", work / "b", "退回旧版")
        rows = compare(old, new, back)
        good = [v for v in old["cad"].values() if v[0] == 200]
        rows.append(("图纸对照表逐句一致", old["cad"] == new["cad"], f"{len(good)} 个对照表，{sum(v[1] for v in good)} 张图纸，{sum(v[3] for v in good)} 句，改过 {sum(v[4] for v in good)} 句"))
    except Stop as stop:
        error = str(stop)
    except Exception as exc:  # noqa: BLE001 - 不把路径和内容带进输出
        error = f"出错：{type(exc).__name__}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for name, ok, detail in rows:
        print(f"{'✓' if ok else '✗'} {name}：{detail}")
    untouched = None
    if before is not None:
        after = manifest(source)
        moved = {k for k in {*before, *after} if before.get(k) != after.get(k)}
        untouched = not moved
        core = sum(bool((before.get(k) or after.get(k))[3]) for k in moved)
        print(f"{'✓' if untouched else '✗'} 真实数据目录前后摘要一致：{len(before)} 个文件，变了 {len(moved)} 个（其中检查用到的 {core} 个）"
              + ("" if untouched else "。检查程序写不进这个目录；软件若开着，是它自己写的，关掉后可再核对"))
    print(f"{'✓' if not work.exists() else '✗'} 副本已删除" + ("" if not work.exists() else f"，还剩：{work}"))
    if error:
        print(f"✗ {error}")
    return 0 if rows and all(r[1] for r in rows) and untouched and not work.exists() else 1


if __name__ == "__main__":
    raise SystemExit(main())
