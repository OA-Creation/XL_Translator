"""PR 检查：改过的文件里，类型检查（pyright）报的错不许变多。

全项目现在约 700 处类型错误，一次改完不现实，所以和 check_silent_excepts.py 一样只看增量：
PR 改过的业务代码文件（不含 tests/、scripts/）加在一起和基线比，总数没变多就通过
（按总数比，是为了把代码搬到新文件时不被误拦）。
老错误碰到时顺手修，不强制。

基线的做法：在临时目录里 `git worktree add` 出 PR 的基线提交，对同一批文件跑一次 pyright。

用法（仓库根目录）：
    python scripts/check_type_errors.py <基线提交>
退出码：0 通过，1 有文件的错误变多，2 检查本身出错。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections import Counter

SKIP_PREFIXES = ("tests/", "scripts/", "ui/", "src-tauri/", "docs/", "packaging/", "agent/")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _changed_python_files(base: str) -> tuple[list[str], list[str], dict[str, str]]:
    """返回 (now_paths, before_paths, new_to_old_rename_map)。

    用 `-M --name-status --diff-filter=AMR` 仅跟踪新增/修改/重命名（删除文件 D 不计入基线，
    避免删掉老文件抵消别处新增的类型错误）：把业务文件重命名到新路径时，在基线工作树里按
    旧路径查 pyright，避免把原样带过去的老错误误算成新增。
    """
    out = _git("diff", "-M", "--name-status", "--diff-filter=AMR", base, "--", "*.py")
    now_paths: list[str] = []
    before_paths: list[str] = []
    rename_map: dict[str, str] = {}
    for line in out.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            old, new = parts[1], parts[2]
            if not new.startswith(SKIP_PREFIXES):
                now_paths.append(new)
                if not old.startswith(SKIP_PREFIXES):
                    before_paths.append(old)
                    rename_map[new] = old
        elif status == "A" and len(parts) >= 2:
            if not parts[1].startswith(SKIP_PREFIXES):
                now_paths.append(parts[1])
        elif len(parts) >= 2:
            if not parts[1].startswith(SKIP_PREFIXES):
                before_paths.append(parts[1])
                now_paths.append(parts[1])
    return now_paths, before_paths, rename_map


def _errors(root: str, files: list[str]) -> dict[str, list[dict]]:
    present = [path for path in files if os.path.exists(os.path.join(root, path))]
    if not present:
        return {}
    result = subprocess.run(
        [sys.executable, "-m", "pyright", "--pythonpath", sys.executable, "--outputjson", *present],
        cwd=root,
        capture_output=True,
        text=True,
    )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        print(f"pyright 没有输出结果：\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        raise SystemExit(2)
    # 0 是没有错误，1 是有错误；其余是 pyright 自己没跑成，它也会输出一份「0 处错误」。
    # 有文件没查到同样不算数，否则「没查」会被当成「没有错误」放过去。
    checked = payload.get("summary", {}).get("filesAnalyzed", 0)
    if result.returncode not in (0, 1) or checked < len(present):
        print(f"pyright 没有查完：退出码 {result.returncode}，{len(present)} 个文件里只查了 {checked} 个。\n"
              f"{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
        raise SystemExit(2)
    by_file: dict[str, list[dict]] = {path: [] for path in present}
    prefix = os.path.realpath(root) + os.sep
    prefix_norm = os.path.normcase(prefix)
    for item in payload.get("generalDiagnostics", []):
        if item.get("severity") != "error":
            continue
        path = os.path.realpath(item["file"])
        rel = path[len(prefix):] if os.path.normcase(path).startswith(prefix_norm) else path
        rel = rel.replace("\\", "/")
        if rel in by_file:
            by_file[rel].append(item)
    return by_file


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    base = _git("merge-base", argv[1], "HEAD").strip()
    now_files, before_files, rename_map = _changed_python_files(base)
    if not now_files and not before_files:
        print("通过：没有改到业务代码文件。")
        return 0
    now = _errors(os.getcwd(), now_files)
    total_now = sum(len(now.get(path, [])) for path in now_files)
    if not total_now:
        # 0 处不可能比基线多，不用再查一遍基线：基线里很慢的旧文件会让 CI 超时。
        print(f"通过：改过的 {len(now_files)} 个文件里没有类型错误。")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        worktree = os.path.join(tmp, "base")
        _git("worktree", "add", "--detach", worktree, base)
        try:
            before = _errors(worktree, before_files)
        finally:
            _git("worktree", "remove", "--force", worktree)
    # 比的是这批文件的总数：把代码从一个文件搬到新文件（含 git mv 重命名）时，带过去的老错误不算新增。
    total_before = sum(len(before.get(path, [])) for path in before_files)
    if total_now > total_before:
        print(f"改过的 {len(now_files)} 个文件里，类型错误从 {total_before} 处变成 {total_now} 处：")
        for path in now_files:
            old_path = rename_map.get(path, path)
            old_keys = Counter((e.get("rule"), e.get("message")) for e in before.get(old_path, []))
            for item in now.get(path, []):
                key = (item.get("rule"), item.get("message"))
                if old_keys[key] > 0:
                    old_keys[key] -= 1
                    continue
                line = item["range"]["start"]["line"] + 1
                print(f"  {path} 第 {line} 行 {item.get('rule', '')}：{item['message'].splitlines()[0]}")
        print(
            "\n上面是和基线相比多出来的（搬家带过来的也会列出，以总数为准）。修好再推；"
            "确实是误报的，在那一行写 `# pyright: ignore[<规则名>]`。"
        )
        return 1
    print(f"通过：改过的 {len(now_files)} 个文件里类型错误 {total_before} → {total_now} 处，没有变多。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
