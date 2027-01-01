"""质量测试结果分支的清理：对着临时目录里的假远端跑，分支都是编的。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from scripts import clean_bench_branches as cleaner

NOW = 1_800_000_000
DAY = 24 * 60 * 60


def _git(cwd: Path, *args: str, stamp: int = NOW) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_AUTHOR_DATE": f"{stamp} +0000", "GIT_COMMITTER_DATE": f"{stamp} +0000",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


@pytest.fixture
def work(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "--bare", "remote.git")
    _git(tmp_path, "init", "-q", "work")
    repo = tmp_path / "work"
    _git(repo, "remote", "add", "origin", (tmp_path / "remote.git").as_uri())
    _add(repo, "main", 100 * DAY)
    return repo


def _add(repo: Path, branch: str, age: int) -> None:
    tree = _git(repo, "mktree")
    sha = _git(repo, "commit-tree", tree, "-m", branch, stamp=NOW - age)
    _git(repo, "push", "-q", "-f", "origin", f"{sha}:refs/heads/{branch}")


def _left(repo: Path) -> set[str]:
    lines = _git(repo, "ls-remote", "--heads", "origin").splitlines()
    return {line.split("refs/heads/")[1] for line in lines}


def test_deletes_only_expired_result_branches(work: Path) -> None:
    _add(work, "quality-bench-results/101", 7 * DAY + 1)
    _add(work, "quality-bench-results/102", 30 * DAY)
    keep = {
        "main": 100 * DAY,
        "claude/old-work": 30 * DAY,
        "quality-bench-results-old/103": 30 * DAY,
        "other/quality-bench-results/104": 30 * DAY,
        "quality-bench-results/notes": 30 * DAY,
        "quality-bench-results/105/106": 30 * DAY,
        "quality-bench-results/107": 7 * DAY,
        "quality-bench-results/108": 0,
        "quality-bench-results/109": -DAY,
        "quality-bench-results/999": 30 * DAY,  # 本次运行
    }
    for branch, age in keep.items():
        _add(work, branch, age)
    cleaner.clean(work, NOW, "999")
    assert _left(work) == set(keep)


def test_no_result_branches(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cleaner.clean(work, NOW, "999")
    assert _left(work) == {"main"}
    assert "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize("stamp", ["", "0", "-5", "abc"])
def test_unreadable_age_is_kept(stamp: str) -> None:
    assert cleaner.expired(f"abc {stamp} {cleaner.LOCAL_PREFIX}101", NOW, "999") == []


def test_branch_changed_or_gone_after_listing(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for run_id in ("101", "102", "103"):
        _add(work, f"quality-bench-results/{run_id}", 30 * DAY)
    real = cleaner.expired

    def meanwhile(refs: str, now: int, current_run: str) -> list[tuple[str, str]]:
        picked = real(refs, now, current_run)
        _git(work, "push", "-q", "origin", ":refs/heads/quality-bench-results/101")
        _add(work, "quality-bench-results/102", 0)
        return picked

    monkeypatch.setattr(cleaner, "expired", meanwhile)
    cleaner.clean(work, NOW, "999")
    assert _left(work) == {"main", "quality-bench-results/102"}
    assert capsys.readouterr().out.count("::warning::") == 2


def test_unreachable_remote_only_warns(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git(work, "remote", "set-url", "origin", (work.parent / "missing.git").as_uri())
    cleaner.clean(work, NOW, "999")
    assert "::warning::" in capsys.readouterr().out
