"""scripts/check_import_cycles.py：环里的边和函数内 import 只许减少。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_import_cycles", ROOT / "scripts" / "check_import_cycles.py")
assert _spec and _spec.loader
cic = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cic)

SOURCES = ("pkg",)


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _baseline(tmp_path: Path, files: dict[str, str]) -> Path:
    _write(tmp_path, files)
    baseline = tmp_path / "baseline.json"
    assert cic.check(tmp_path, baseline, SOURCES, update=True) == 0
    return baseline


BASE = {
    "pkg/__init__.py": "",
    "pkg/a.py": "from pkg import b\n",
    "pkg/b.py": "def f():\n    from . import a\n",
    "pkg/c.py": "import pkg.a\n",
}


def test_baseline_counts_function_level_import_cycle(tmp_path: Path) -> None:
    baseline = _baseline(tmp_path, BASE)
    data = json.loads(baseline.read_text(encoding="utf-8"))
    assert data["cycle_edges"] == ["pkg.a -> pkg.b", "pkg.b -> pkg.a"]
    assert data["largest_cycle"] == 2
    assert data["local_import_count"] == 1
    assert cic.check(tmp_path, baseline, SOURCES) == 0


def test_new_cycle_fails_with_file_and_line(tmp_path: Path, capsys) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {"pkg/a.py": "from pkg import b\nfrom pkg import c\n"})
    assert cic.check(tmp_path, baseline, SOURCES) == 1
    out = capsys.readouterr().out
    assert "pkg.a -> pkg.c（pkg/a.py:2）" in out
    assert "pkg.c -> pkg.a（pkg/c.py:1）" in out


def test_new_function_level_import_fails(tmp_path: Path, capsys) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {"pkg/c.py": "import pkg.a\n\ndef g():\n    import json\n"})
    assert cic.check(tmp_path, baseline, SOURCES) == 1
    assert "pkg/c.py：0 → 1 处，行 4" in capsys.readouterr().out


def test_fewer_cycles_pass_and_suggest_update(tmp_path: Path, capsys) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {"pkg/b.py": "def f():\n    return 1\n"})
    assert cic.check(tmp_path, baseline, SOURCES) == 0
    assert "--update-baseline" in capsys.readouterr().out


def test_type_checking_imports_do_not_count(tmp_path: Path) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {
        "pkg/c.py": (
            "import typing\nfrom typing import TYPE_CHECKING\nimport pkg.a\n"
            "if TYPE_CHECKING:\n    from pkg import c\n"
            "if typing.TYPE_CHECKING:\n    import pkg.c\n"
            "def g():\n    if TYPE_CHECKING:\n        from pkg.a import x\n"
        ),
        "pkg/a.py": "from pkg import b\nif TYPE_CHECKING:\n    from pkg import c\n",
    })
    assert cic.check(tmp_path, baseline, SOURCES) == 0


def test_exceptions_are_honored_preserved_and_auto_pruned(tmp_path: Path) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {"pkg/a.py": "from pkg import b\nfrom pkg import c\n"})
    # Without exception, new cycle edges fail.
    assert cic.check(tmp_path, baseline, SOURCES) == 1
    # Adding explicit exception lets those specific edges pass.
    raw = json.loads(baseline.read_text(encoding="utf-8"))
    raw["exceptions"] = [
        {
            "pr": "branch-example",
            "module": "pkg.c",
            "reason": "split from pkg.a",
            "edges": ["pkg.a -> pkg.c", "pkg.c -> pkg.a"],
        }
    ]
    baseline.write_text(json.dumps(raw, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    assert cic.check(tmp_path, baseline, SOURCES) == 0
    # --update-baseline preserves active exceptions.
    assert cic.check(tmp_path, baseline, SOURCES, update=True) == 0
    updated = json.loads(baseline.read_text(encoding="utf-8"))
    assert updated["exceptions"][0]["edges"] == ["pkg.a -> pkg.c", "pkg.c -> pkg.a"]
    # Once the cycle is broken, --update-baseline automatically retires the exception.
    _write(tmp_path, {"pkg/a.py": "from pkg import b\n"})
    assert cic.check(tmp_path, baseline, SOURCES, update=True) == 0
    retired = json.loads(baseline.read_text(encoding="utf-8"))
    assert "exceptions" not in retired


def test_real_repository_matches_baseline() -> None:
    assert cic.check(cic.ROOT, cic.BASELINE) == 0
