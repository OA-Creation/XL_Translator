"""删掉超过 7 天的质量测试结果分支（quality-bench-results/<run_id>），由 quality-bench.yml 每次跑完调用。

只认 quality-bench-results/ 加纯数字的分支。时间看分支最后一次提交；读不出时间的留着，本次运行的分支也留着。
清理出任何问题都只报警告、照常退出：没删掉的下次运行再删。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import time
from pathlib import Path

REMOTE_PREFIX = "refs/heads/quality-bench-results/"
LOCAL_PREFIX = "refs/bench-cleanup/"
MAX_AGE_SECONDS = 7 * 24 * 60 * 60


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


def expired(refs: str, now: int, current_run: str) -> list[tuple[str, str]]:
    """从「提交号 时间 引用名」的清单里挑出要删的 (run_id, 提交号)。"""
    picked = []
    for line in refs.splitlines():
        parts = line.split(" ")
        if len(parts) != 3:
            continue
        sha, stamp, ref = parts
        run_id = ref.removeprefix(LOCAL_PREFIX)
        if not re.fullmatch(r"[0-9]+", run_id) or run_id == current_run:
            continue
        # 时间读不出来时 git 给空值或 0：留着。
        if not re.fullmatch(r"[0-9]+", stamp) or int(stamp) == 0:
            continue
        if now - int(stamp) > MAX_AGE_SECONDS:
            picked.append((run_id, sha))
    return picked


def clean(repo: Path, now: int, current_run: str) -> None:
    # 一个结果分支都没有时，带 --depth 的通配 fetch 会以 1 退出，所以先问一声有没有。
    remote = _git(repo, "ls-remote", "origin", f"{REMOTE_PREFIX}*")
    if remote.returncode == 0 and not remote.stdout.strip():
        print("没有结果分支，不用清理")
        return
    fetched = _git(
        repo, "fetch", "-q", "--prune", "--no-tags", "--depth=1", "--filter=tree:0", "origin",
        f"+{REMOTE_PREFIX}*:{LOCAL_PREFIX}*",
    )
    if fetched.returncode != 0:
        print(f"::warning::读不到结果分支，这次不清理：{fetched.stderr.strip()[-300:]!r}")
        return
    listed = _git(
        repo, "for-each-ref", "--format=%(objectname) %(committerdate:unix) %(refname)", LOCAL_PREFIX
    )
    if listed.returncode != 0:
        print(f"::warning::列不出结果分支，这次不清理：{listed.stderr.strip()[-300:]!r}")
        return
    old = expired(listed.stdout, now, current_run)
    print(f"超过 7 天的结果分支：{len(old)} 个")
    for run_id, sha in old:
        # 带上刚才看到的提交号：分支后来又有新提交，或已被同时在跑的另一次运行删掉，这里就不删。
        ref = REMOTE_PREFIX + run_id
        pushed = _git(repo, "push", "-q", f"--force-with-lease={ref}:{sha}", "origin", f":{ref}")
        if pushed.returncode == 0:
            print(f"已删 {ref}")
        else:
            print(f"::warning::没删 {ref}（可能已被另一次运行删掉）：{pushed.stderr.strip()[-300:]!r}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current-run", required=True, help="本次运行的编号，它的分支不删")
    clean(Path.cwd(), int(time.time()), parser.parse_args().current_run)
