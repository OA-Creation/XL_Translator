"""Decide which path-scoped check groups run in this PR checks run.

Read by the ``changes`` job in ``.github/workflows/pr-checks.yml``. Each group is
one file ``.github/ci-paths/<group>.txt``: one glob per line, ``#`` comments, and an
optional ``#@ when: pr`` or ``#@ when: queue`` line (default ``queue``).

Industry practice this follows (AGENTS.md §2):

- GitHub: a required check skipped by a workflow-level ``paths`` filter stays
  "pending" and blocks the merge queue; a job skipped by an ``if:`` reports success.
  So the groups are jobs inside PR checks, guarded by ``if:``, and the single
  required check ``CI passed`` aggregates them (re-actors/alls-green pattern).
- dorny/paths-filter says which groups the change touches (``CHANGED``).
- Fast checks on the PR, slow checks once in the merge queue.
- fkirc/skip-duplicate-actions: skip a check that already passed on a commit whose
  files under the group's paths are identical. That covers "the PR only merged
  main" and "only docs changed since the last green run", and in the queue it
  skips a check that passed on the PR head unless main changed those paths since.

Each group whose checks ran and passed gets a marker job named
``Ran and passed: <group>``; that check run is what "already passed" looks for.

Outputs ``<group>=true|false`` to ``$GITHUB_OUTPUT`` and a table to the step summary.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

PATHS_DIR = Path(".github/ci-paths")
MARKER_PREFIX = "Ran and passed: "
# Groups that also run on every push to main (as before the merge queue existed).
ALWAYS_ON_PUSH = {"ui-text-fit"}


@dataclass
class Group:
    name: str
    globs: list[str]
    when: str  # "pr" or "queue"


def load_groups(directory: Path = PATHS_DIR) -> list[Group]:
    groups = []
    for path in sorted(directory.glob("*.txt")):
        globs: list[str] = []
        when = "queue"
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            match = re.match(r"#@\s*when:\s*(\w+)", line)
            if match:
                when = match.group(1)
                if when not in ("pr", "queue"):
                    raise ValueError(f"{path}: when must be pr or queue, not {when}")
                continue
            if not line or line.startswith("#"):
                continue
            globs.append(line)
        if not globs:
            raise ValueError(f"{path}: no paths")
        groups.append(Group(path.stem, globs, when))
    return groups


def filters_yaml(groups: list[Group]) -> str:
    """The ``filters`` input for dorny/paths-filter."""
    lines = []
    for group in groups:
        lines.append(f"{group.name}:")
        lines.extend(f"  - {json.dumps(glob)}" for glob in group.globs)
    return "\n".join(lines) + "\n"


def pathspecs(group: Group) -> list[str]:
    return [f":(glob){glob}" for glob in group.globs]


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], check=False, capture_output=True, text=True)


def have_commit(sha: str) -> bool:
    if git("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0:
        return True
    git("fetch", "--quiet", "--no-tags", "origin", sha)
    return git("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def same_files(group: Group, old: str, new: str) -> bool:
    if not (have_commit(old) and have_commit(new)):
        return False
    return git("diff", "--quiet", old, new, "--", *pathspecs(group)).returncode == 0


class GitHub:
    def __init__(self, repo: str, token: str):
        self.repo = repo
        self.token = token

    def get(self, path: str) -> dict:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{self.repo}/{path}",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)

    def passed_on(self, sha: str, check_name: str) -> bool:
        data = self.get(f"commits/{sha}/check-runs?check_name={urllib.parse.quote(check_name)}&per_page=20")
        return any(run.get("conclusion") == "success" for run in data.get("check_runs", []))

    def earlier_pr_heads(self, branch: str, current: str) -> list[str]:
        data = self.get(
            "actions/workflows/pr-checks.yml/runs"
            f"?branch={urllib.parse.quote(branch)}&event=pull_request&per_page=30"
        )
        return _unique(run["head_sha"] for run in data.get("workflow_runs", []) if run["head_sha"] != current)

    def earlier_queue_heads(self, base: str, pr: int, current: str) -> list[str]:
        data = self.get("actions/workflows/pr-checks.yml/runs?event=merge_group&per_page=50")
        prefix = f"gh-readonly-queue/{base}/pr-{pr}-"
        return _unique(
            run["head_sha"]
            for run in data.get("workflow_runs", [])
            if run.get("head_branch", "").startswith(prefix) and run["head_sha"] != current
        )

    def pr_head(self, pr: int) -> tuple[str, str]:
        head = self.get(f"pulls/{pr}")["head"]
        return head["sha"], head["ref"]


def _unique(items) -> list[str]:
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


def already_passed(group: Group, current: str, candidates: list[str], github: GitHub) -> str | None:
    """The earliest-found candidate commit where the group passed with identical files."""
    for sha in candidates[:15]:
        try:
            if github.passed_on(sha, MARKER_PREFIX + group.name) and same_files(group, sha, current):
                return sha
        except (urllib.error.URLError, OSError, KeyError, ValueError) as error:
            print(f"::notice::{group.name}: could not read earlier result for {sha[:7]} ({error}); running it.")
            return None
    return None


def decide(env: dict[str, str]) -> tuple[dict[str, bool], dict[str, str]]:
    groups = load_groups()
    event = env.get("EVENT", "")
    changed = set(json.loads(env.get("CHANGED") or "[]"))
    run: dict[str, bool] = {}
    why: dict[str, str] = {}
    github = GitHub(env.get("REPO", ""), env.get("GH_TOKEN", ""))

    current = ""
    candidates: list[str] = []
    if event == "pull_request":
        current = env.get("PR_HEAD_SHA", "")
    elif event == "merge_group":
        current = env.get("QUEUE_HEAD_SHA", "")

    def lazy_candidates() -> list[str]:
        if candidates or not current:
            return candidates
        try:
            if event == "pull_request":
                candidates.extend(github.earlier_pr_heads(env.get("HEAD_REF", ""), current))
            else:
                match = re.search(r"/pr-(\d+)-", env.get("QUEUE_HEAD_REF", ""))
                if match:
                    pr = int(match.group(1))
                    head_sha, head_ref = github.pr_head(pr)
                    candidates.append(head_sha)
                    # A group skipped on the last PR run ("already passed") left its marker on an earlier head.
                    candidates.extend(github.earlier_pr_heads(head_ref, head_sha))
                    candidates.extend(github.earlier_queue_heads(env.get("QUEUE_BASE_REF", "main"), pr, current))
        except (urllib.error.URLError, OSError, KeyError, ValueError) as error:
            print(f"::notice::Could not list earlier runs ({error}); every touched group runs.")
        return candidates

    for group in groups:
        name = group.name
        if event == "workflow_dispatch":
            run[name], why[name] = True, "手动触发：全部跑"
        elif event == "push":
            run[name] = name in ALWAYS_ON_PUSH
            why[name] = "推到 main 时总是跑" if run[name] else "推到 main 时不跑（合并队列已跑过）"
        elif name not in changed:
            run[name], why[name] = False, "没改到相关文件"
        elif event == "pull_request" and group.when == "queue":
            run[name], why[name] = False, "慢检查：PR 上不跑，合并队列里跑"
        else:
            passed = already_passed(group, current, lazy_candidates(), github)
            if passed:
                run[name], why[name] = False, f"已通过：{passed[:7]} 上跑过，相关文件和现在完全一样"
            else:
                run[name], why[name] = True, "改到相关文件"
    return run, why


def main() -> int:
    if sys.argv[1:] == ["--filters"]:
        sys.stdout.write(filters_yaml(load_groups()))
        return 0
    run, why = decide(dict(os.environ))
    lines = [f"{name}={'true' if value else 'false'}" for name, value in run.items()]
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    table = ["| 检查组 | 跑不跑 | 原因 |", "|---|---|---|"]
    table += [f"| {name} | {'跑' if run[name] else '不跑'} | {why[name]} |" for name in run]
    print("\n".join(table))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write("\n".join(table) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
