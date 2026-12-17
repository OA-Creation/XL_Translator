"""PR 检查：改过的文件里，「出错被兜住后什么都不做」的地方不许变多。

指的是 ruff 的两条规则：
  S110  try … except …: pass
  S112  try … except …: continue
兜住错误时至少记一行日志；确实可以忽略的，在那一行写
`# noqa: S110 <为什么可以忽略>`。

只比较这次 PR 改过的业务代码文件（不含 tests/、scripts/），加在一起和基线比：
总数没变多就通过，所以老代码不用一次改完，碰到时顺手补；把代码搬到新文件也不会被误拦。

用法（仓库根目录）：
    python scripts/check_silent_excepts.py <基线提交>
退出码：0 通过，1 有文件变多。
"""

from __future__ import annotations

import json
import subprocess
import sys

RULES = "S110,S112"
SKIP_PREFIXES = ("tests/", "scripts/", "ui/", "src-tauri/", "docs/")


def _merge_base(base: str) -> str:
    return subprocess.run(
        ["git", "merge-base", base, "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def _changed_python_files(base: str) -> tuple[list[str], list[str], dict[str, str]]:
    """返回 (now_paths, before_paths, new_to_old_rename_map)。

    用 `-M --name-status --diff-filter=AMRD` 跟踪纯重命名（`git mv`）和删除：
    把老文件原样搬到新路径时，基线里按旧路径计旧数、现况里按新路径计新数，不把旧错误误算成新增。
    """
    out = subprocess.run(
        ["git", "diff", "-M", "--name-status", "--diff-filter=AMRD", base, "--", "*.py"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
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
            if not old.startswith(SKIP_PREFIXES):
                before_paths.append(old)
            if not new.startswith(SKIP_PREFIXES):
                now_paths.append(new)
                if not old.startswith(SKIP_PREFIXES):
                    rename_map[new] = old
        elif status == "D" and len(parts) >= 2:
            if not parts[1].startswith(SKIP_PREFIXES):
                before_paths.append(parts[1])
        elif status == "A" and len(parts) >= 2:
            if not parts[1].startswith(SKIP_PREFIXES):
                now_paths.append(parts[1])
        elif len(parts) >= 2:
            if not parts[1].startswith(SKIP_PREFIXES):
                before_paths.append(parts[1])
                now_paths.append(parts[1])
    return now_paths, before_paths, rename_map


def _findings(path: str, source: str) -> list[dict]:
    result = subprocess.run(
        [
            sys.executable, "-m", "ruff", "check", "--select", RULES,
            "--output-format", "json", "--stdin-filename", path, "-",
        ],
        input=source,
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        raise SystemExit(f"ruff 运行失败：{path}\n{result.stderr}")
    return json.loads(result.stdout or "[]")


def _base_source(base: str, path: str) -> str:
    result = subprocess.run(["git", "show", f"{base}:{path}"], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else ""


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    base = _merge_base(argv[1])
    # 比的是这批文件的总数：把代码从一个文件搬到新文件（含 git mv 重命名）时，带过去的老写法不算新增。
    now_paths, before_paths, rename_map = _changed_python_files(base)
    before_by_path: dict[str, list[dict]] = {
        path: _findings(path, _base_source(base, path)) for path in before_paths
    }
    total_before = sum(len(items) for items in before_by_path.values())
    total_now = 0
    report: list[str] = []
    for path in now_paths:
        with open(path, encoding="utf-8") as handle:
            now = _findings(path, handle.read())
        old_path = rename_map.get(path, path)
        before = before_by_path.get(old_path, [])
        total_now += len(now)
        if len(now) > len(before):
            report.append(f"{path}：{len(before)} 处 → {len(now)} 处")
            report.extend(f"  第 {item['location']['row']} 行 {item['code']}" for item in now)
    if total_now > total_before:
        print(f"改过的文件里，出错后什么都不做的地方从 {total_before} 处变成 {total_now} 处：")
        print("\n".join(report))
        print(
            "\n兜住错误时至少记一行日志（logger.debug 也行）；"
            "确实可以忽略的，在那一行写 `# noqa: S110 <原因>`。"
        )
        return 1
    print(f"通过：改过的文件里「出错后什么都不做」{total_before} → {total_now} 处，没有变多。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
