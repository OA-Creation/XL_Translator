"""scripts/ci_scope.py: which path-scoped check groups run (pr-checks.yml `changes` job)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ci_scope", ROOT / "scripts" / "ci_scope.py")
assert spec and spec.loader
ci_scope = importlib.util.module_from_spec(spec)
sys.modules["ci_scope"] = ci_scope
spec.loader.exec_module(ci_scope)


def test_every_repo_path_list_loads_and_names_a_called_job():
    groups = ci_scope.load_groups(ROOT / ".github" / "ci-paths")
    names = {g.name for g in groups}
    assert {"app-icon", "ui-text-fit", "windows-exit-probe"} <= names
    workflow = (ROOT / ".github" / "workflows" / "pr-checks.yml").read_text(encoding="utf-8")
    for group in groups:
        assert group.when in ("pr", "queue")
        # Each group has a job output, a guarded job and a marker in pr-checks.yml.
        assert f"{group.name}: ${{{{ steps.scope.outputs.{group.name} }}}}" in workflow
        assert f"needs.changes.outputs.{group.name} == 'true'" in workflow
        assert f'name: "Ran and passed: {group.name}"' in workflow
        assert f"passed-{group.name}" in workflow


def test_filters_yaml_quotes_globs(tmp_path):
    (tmp_path / "a.txt").write_text("# note\n#@ when: pr\nsrc/**\n\nx*.py\n", encoding="utf-8")
    groups = ci_scope.load_groups(tmp_path)
    assert groups[0].when == "pr"
    assert ci_scope.filters_yaml(groups) == 'a:\n  - "src/**"\n  - "x*.py"\n'


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / ".github" / "ci-paths").mkdir(parents=True)
    (tmp_path / ".github" / "ci-paths" / "icon.txt").write_text("#@ when: pr\nicons/**\n", encoding="utf-8")
    (tmp_path / ".github" / "ci-paths" / "slow.txt").write_text("core/**\n", encoding="utf-8")
    (tmp_path / "icons").mkdir()
    (tmp_path / "icons" / "a.svg").write_text("1", encoding="utf-8")
    (tmp_path / "README.md").write_text("1", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "one")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _commit(repo: Path, path: str, text: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", path)
    return _git(repo, "rev-parse", "HEAD")


class FakeGitHub:
    def __init__(self, passed: dict[str, set[str]], pr_heads: list[str], pr_head: str = ""):
        self.passed = passed
        self.pr_heads = pr_heads
        self.head = pr_head

    def passed_on(self, sha, check_name):
        return check_name in self.passed.get(sha, set())

    def earlier_pr_heads(self, branch, current):
        return [s for s in self.pr_heads if s != current]

    def earlier_queue_heads(self, base, pr, current):
        return []

    def pr_head(self, pr):
        return self.head, "branch"


def _decide(monkeypatch, fake, **env):
    monkeypatch.setattr(ci_scope, "GitHub", lambda repo, token: fake)
    return ci_scope.decide(env)


def test_pr_runs_fast_group_and_leaves_slow_one_for_the_queue(repo, monkeypatch):
    head = _commit(repo, "icons/a.svg", "2")
    run, why = _decide(
        monkeypatch, FakeGitHub({}, []), EVENT="pull_request", CHANGED=json.dumps(["icon", "slow"]), PR_HEAD_SHA=head
    )
    assert run == {"icon": True, "slow": False}
    assert "合并队列" in why["slow"]


def test_pr_skips_group_already_passed_when_only_docs_changed(repo, monkeypatch):
    green = _commit(repo, "icons/a.svg", "2")
    head = _commit(repo, "README.md", "docs only")
    fake = FakeGitHub({green: {"Ran and passed: icon"}}, [green])
    run, why = _decide(monkeypatch, fake, EVENT="pull_request", CHANGED='["icon"]', PR_HEAD_SHA=head)
    assert run["icon"] is False
    assert why["icon"].startswith("已通过") and green[:7] in why["icon"]


def test_pr_reruns_when_the_group_files_changed_since_the_green_run(repo, monkeypatch):
    green = _commit(repo, "icons/a.svg", "2")
    head = _commit(repo, "icons/a.svg", "3")
    fake = FakeGitHub({green: {"Ran and passed: icon"}}, [green])
    run, _ = _decide(monkeypatch, fake, EVENT="pull_request", CHANGED='["icon"]', PR_HEAD_SHA=head)
    assert run["icon"] is True


def test_queue_skips_when_pr_head_passed_and_main_left_the_files_alone(repo, monkeypatch):
    pr_head = _commit(repo, "icons/a.svg", "2")
    queue_head = _commit(repo, "core/x.py", "main moved on elsewhere")
    fake = FakeGitHub({pr_head: {"Ran and passed: icon"}}, [], pr_head=pr_head)
    run, _ = _decide(
        monkeypatch,
        fake,
        EVENT="merge_group",
        CHANGED='["icon", "slow"]',
        QUEUE_HEAD_SHA=queue_head,
        QUEUE_HEAD_REF=f"refs/heads/gh-readonly-queue/main/pr-12-{queue_head}",
    )
    assert run == {"icon": False, "slow": True}


def test_queue_finds_the_pass_on_an_earlier_pr_head(repo, monkeypatch):
    green = _commit(repo, "icons/a.svg", "2")
    pr_head = _commit(repo, "README.md", "docs only, group skipped as already passed")
    queue_head = _commit(repo, "core/x.py", "main moved on elsewhere")
    fake = FakeGitHub({green: {"Ran and passed: icon"}}, [pr_head, green], pr_head=pr_head)
    run, _ = _decide(
        monkeypatch,
        fake,
        EVENT="merge_group",
        CHANGED='["icon"]',
        QUEUE_HEAD_SHA=queue_head,
        QUEUE_HEAD_REF=f"refs/heads/gh-readonly-queue/main/pr-12-{queue_head}",
    )
    assert run["icon"] is False


def test_push_to_main_and_manual_runs(repo, monkeypatch):
    run, _ = _decide(monkeypatch, FakeGitHub({}, []), EVENT="workflow_dispatch")
    assert run == {"icon": True, "slow": True}
    run, _ = _decide(monkeypatch, FakeGitHub({}, []), EVENT="push")
    assert run == {"icon": False, "slow": False}
