"""scripts/check_type_errors.py：纯重命名不算新增；删掉旧文件不能抵消别处新增。"""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_type_errors", ROOT / "scripts" / "check_type_errors.py")
assert _spec and _spec.loader
cte = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cte)

_TYPE_ERR = 'x: int = "not-an-int"\n'
_CLEAN = "y: int = 1\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_pure_rename_does_not_count_as_new_type_error(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, base = _init_repo(tmp_path, {"core/legacy.py": _TYPE_ERR})
    (repo / "core" / "formats").mkdir(parents=True)
    _git(repo, "mv", "core/legacy.py", "core/formats/legacy.py")
    monkeypatch.chdir(repo)

    assert cte.main(["check_type_errors.py", base]) == 0
    assert "1 → 1 处" in capsys.readouterr().out


def test_deleting_dirty_file_does_not_offset_new_type_error(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, base = _init_repo(
        tmp_path,
        {"core/legacy.py": _TYPE_ERR, "core/other.py": _CLEAN},
    )
    _git(repo, "rm", "core/legacy.py")
    (repo / "core" / "other.py").write_text('y: int = "bad"\n', encoding="utf-8")
    monkeypatch.chdir(repo)

    assert cte.main(["check_type_errors.py", base]) == 1
    out = capsys.readouterr().out
    assert "从 0 处变成 1 处" in out
    assert "core/other.py" in out


def test_clean_files_pass_without_checking_the_base(tmp_path: Path, monkeypatch) -> None:
    repo, base = _init_repo(tmp_path, {"core/legacy.py": _TYPE_ERR})
    (repo / "core" / "legacy.py").write_text(_CLEAN, encoding="utf-8")
    monkeypatch.chdir(repo)
    roots: list[str] = []
    errors = cte._errors
    monkeypatch.setattr(cte, "_errors", lambda root, files: roots.append(root) or errors(root, files))

    assert cte.main(["check_type_errors.py", base]) == 0
    assert roots == [str(repo)]


def test_files_that_were_not_checked_do_not_pass(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, base = _init_repo(tmp_path, {"core/legacy.py": _CLEAN})
    (repo / "core" / "legacy.py").write_text(_TYPE_ERR, encoding="utf-8")
    monkeypatch.chdir(repo)
    run = subprocess.run
    for code, files in ((0, 0), (3, 1)):
        def stopped(command, *args, _result=(code, files), **kwargs):
            if "pyright" not in command:
                return run(command, *args, **kwargs)
            payload = {"generalDiagnostics": [], "summary": {"filesAnalyzed": _result[1]}}
            return subprocess.CompletedProcess(command, _result[0], json.dumps(payload), "")

        monkeypatch.setattr(cte.subprocess, "run", stopped)
        with pytest.raises(SystemExit) as stop:
            cte.main(["check_type_errors.py", base])
        assert stop.value.code == 2 and "没有查完" in capsys.readouterr().out
