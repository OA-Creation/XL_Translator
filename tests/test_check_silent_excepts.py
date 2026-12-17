"""scripts/check_silent_excepts.py：纯重命名不算新增；删掉旧文件不能抵消别处新增。"""
from __future__ import annotations

import ast
import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_silent_excepts", ROOT / "scripts" / "check_silent_excepts.py")
assert _spec and _spec.loader
cse = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cse)

_HAS_RUFF = importlib.util.find_spec("ruff") is not None

_SILENT_PASS = (
    "def f():\n"
    "    try:\n"
    "        return 1 / 0\n"
    "    except Exception:\n"
    "        pass\n"
)
_CLEAN = "def ok():\n    return 1\n"


def _stub_findings(_path: str, source: str) -> list[dict]:
    """Windows 测试环境未装 ruff 时的等价 S110/S112 扫描兜底。"""
    if not source.strip():
        return []
    tree = ast.parse(source)
    hits: list[dict] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and len(node.body) == 1:
            stmt = node.body[0]
            if isinstance(stmt, ast.Pass):
                hits.append({"code": "S110", "location": {"row": stmt.lineno}})
            elif isinstance(stmt, ast.Continue):
                hits.append({"code": "S112", "location": {"row": stmt.lineno}})
    return hits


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


def test_pure_rename_does_not_count_as_new_silent_except(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, base = _init_repo(tmp_path, {"core/legacy.py": _SILENT_PASS})
    (repo / "core" / "formats").mkdir(parents=True)
    _git(repo, "mv", "core/legacy.py", "core/formats/legacy.py")
    monkeypatch.chdir(repo)
    if not _HAS_RUFF:
        monkeypatch.setattr(cse, "_findings", _stub_findings)

    assert cse.main(["check_silent_excepts.py", base]) == 0
    assert "1 → 1 处" in capsys.readouterr().out


def test_deleting_dirty_file_does_not_offset_new_silent_except(tmp_path: Path, monkeypatch, capsys) -> None:
    repo, base = _init_repo(
        tmp_path,
        {"core/legacy.py": _SILENT_PASS, "core/other.py": _CLEAN},
    )
    _git(repo, "rm", "core/legacy.py")
    (repo / "core" / "other.py").write_text(_SILENT_PASS, encoding="utf-8")
    monkeypatch.chdir(repo)
    if not _HAS_RUFF:
        monkeypatch.setattr(cse, "_findings", _stub_findings)

    assert cse.main(["check_silent_excepts.py", base]) == 1
    out = capsys.readouterr().out
    assert "从 0 处变成 1 处" in out
    assert "core/other.py" in out
