"""scripts/check_format_isolation.py：三条格式隔离规则与格式内部私有名只许减少。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_format_isolation", ROOT / "scripts" / "check_format_isolation.py")
assert _spec and _spec.loader
cfi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cfi)

SOURCES = ("api", "core")
FORMAT_RULES = {
    "cad": ("core.cad_",),
    "pdf": ("core.pdf_",),
    "office": ("core.word_",),
}
PUBLIC_ENTRIES = {
    "cad": ("core.cad_entry",),
    "pdf": ("core.pdf_entry",),
    "office": ("core.word_entry",),
}
SHELL_PREFIXES = ("api",)

BASE = {
    "api/__init__.py": "",
    "api/surface.py": "from core.cad_entry import run_cad\n",
    "core/__init__.py": "",
    "core/neutral.py": "def ok():\n    return 1\n",
    "core/cad_entry.py": "def run_cad():\n    return 1\n\ndef _cad_secret():\n    return 2\n",
    "core/cad_helper.py": "def helper():\n    return 1\n\ndef _priv():\n    return 2\n",
    "core/pdf_entry.py": "def run_pdf():\n    return 1\n",
    "core/pdf_internal.py": "def internal():\n    return 1\n",
    "core/word_entry.py": "def run_word():\n    return 1\n",
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _check(root: Path, baseline: Path, *, update: bool = False) -> int:
    return cfi.check(
        root,
        baseline,
        SOURCES,
        update=update,
        format_rules=FORMAT_RULES,
        public_entries=PUBLIC_ENTRIES,
        shell_prefixes=SHELL_PREFIXES,
    )


def _baseline(tmp_path: Path, files: dict[str, str]) -> Path:
    _write(tmp_path, files)
    baseline = tmp_path / "baseline.json"
    assert _check(tmp_path, baseline, update=True) == 0
    return baseline


def test_clean_package_and_public_entry_pass(tmp_path: Path) -> None:
    baseline = _baseline(tmp_path, BASE)
    data = json.loads(baseline.read_text(encoding="utf-8"))
    assert data["counts"] == {
        cfi.RULE_CORE_FORMAT: 0,
        cfi.RULE_CROSS_FORMAT: 0,
        cfi.RULE_BOUNDARY: 0,
    }
    assert data["internal_private_count"] == 0
    assert _check(tmp_path, baseline) == 0


def test_rule1_core_imports_format_fails_including_function_local(tmp_path: Path, capsys) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {"core/neutral.py": "def bad():\n    from core.cad_entry import run_cad\n    return run_cad()\n"})
    assert _check(tmp_path, baseline) == 1
    out = capsys.readouterr().out
    assert "core/neutral.py:2 -> core.cad_entry" in out
    assert "规则 1" in out


def test_rule2_cross_format_import_fails(tmp_path: Path, capsys) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {"core/pdf_entry.py": "from core.cad_helper import helper\n"})
    assert _check(tmp_path, baseline) == 1
    out = capsys.readouterr().out
    assert "core/pdf_entry.py:1 -> core.cad_helper" in out
    assert "规则 2" in out


def test_rule3_non_entry_and_private_from_outside_fail(tmp_path: Path, capsys) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {
        "api/surface.py": (
            "from core.cad_entry import run_cad, _cad_secret\n"
            "from core.pdf_internal import internal\n"
        ),
    })
    assert _check(tmp_path, baseline) == 1
    out = capsys.readouterr().out
    assert "api/surface.py:1 -> core.cad_entry._cad_secret" in out
    assert "api/surface.py:2 -> core.pdf_internal" in out
    assert "规则 3" in out


def test_internal_private_tracked_separately_and_ratcheted(tmp_path: Path, capsys) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {"core/cad_entry.py": "from core.cad_helper import _priv\n\ndef run_cad():\n    return _priv()\n"})
    data = cfi.scan(tmp_path, SOURCES, FORMAT_RULES, PUBLIC_ENTRIES, SHELL_PREFIXES)
    assert data["counts"][cfi.RULE_BOUNDARY] == 0
    assert data["internal_private_count"] == 1
    assert _check(tmp_path, baseline) == 1
    out = capsys.readouterr().out
    assert "格式内部私有名（cad）：core/cad_entry.py:1 -> core.cad_helper._priv" in out


def test_fewer_violations_pass_and_suggest_update(tmp_path: Path, capsys) -> None:
    dirty = {
        **BASE,
        "core/neutral.py": "from core.word_entry import run_word\n",
        "core/pdf_entry.py": "from core.cad_helper import helper\n",
        "api/surface.py": "from core.pdf_internal import internal\n",
    }
    baseline = _baseline(tmp_path, dirty)
    _write(tmp_path, {"core/neutral.py": "def ok():\n    return 1\n"})
    assert _check(tmp_path, baseline) == 0
    assert "--update-baseline" in capsys.readouterr().out


def test_line_shift_without_new_violation_passes(tmp_path: Path) -> None:
    dirty = {**BASE, "core/neutral.py": "from core.word_entry import run_word\n"}
    baseline = _baseline(tmp_path, dirty)
    _write(tmp_path, {"core/neutral.py": "# comment\n\nfrom core.word_entry import run_word\n"})
    assert _check(tmp_path, baseline) == 0


def test_type_checking_imports_do_not_count(tmp_path: Path) -> None:
    baseline = _baseline(tmp_path, BASE)
    _write(tmp_path, {
        "core/neutral.py": (
            "import typing\nfrom typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n    from core.cad_helper import _priv\n"
            "if typing.TYPE_CHECKING:\n    import core.pdf_internal\n"
            "def f():\n    if TYPE_CHECKING:\n        from core.word_entry import run_word\n"
        ),
        "core/pdf_entry.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from core.cad_helper import helper\n",
        "api/surface.py": (
            "from typing import TYPE_CHECKING\n"
            "from core.cad_entry import run_cad\n"
            "if TYPE_CHECKING:\n    from core.cad_entry import _cad_secret\n    from core.pdf_internal import internal\n"
        ),
    })
    assert _check(tmp_path, baseline) == 0


def test_core_drawing_is_neutral_and_does_not_match_drawingml() -> None:
    assert cfi.format_of("core.drawing") is None
    assert cfi.format_of("core.drawing.fit") is None
    assert cfi.format_of("core.drawingml_marks") == "office"


def test_core_formats_packages_classify_cad_and_pdf() -> None:
    assert cfi.format_of("core.formats") is None
    assert cfi.format_of("core.formats.cad") == "cad"
    assert cfi.format_of("core.formats.cad.cad_translation") == "cad"
    assert cfi.format_of("core.formats.cad.oda_component_install") == "cad"
    assert cfi.format_of("core.formats.pdf") == "pdf"
    assert cfi.format_of("core.formats.pdf.pdf_image_translation") == "pdf"
    assert cfi.format_of("core.formats.pdf.pdf_vector.classify") == "pdf"
    assert cfi.format_of("core.formats.pdf.review_edit.pdf_ledger") == "pdf"
    assert cfi.format_of("core.review_edit.ledger") is None


def test_real_repository_matches_baseline() -> None:
    assert cfi.check(cfi.ROOT, cfi.BASELINE) == 0
