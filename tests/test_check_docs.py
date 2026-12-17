"""scripts/check_docs.py：core/、api/、engines/ 模块登记检查。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_docs", ROOT / "scripts" / "check_docs.py")
assert _spec and _spec.loader
cd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cd)


def _write(root: Path, files: dict[str, str]) -> list[str]:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return sorted(files)


def test_unregistered_module_reports_architecture_hint(tmp_path: Path) -> None:
    files = _write(
        tmp_path,
        {
            "core/registered.py": "",
            "core/brand_new.py": "",
            "api/new_helper.py": "",
            "engines/new_vendor.py": "",
            "docs/ARCHITECTURE.md": "| `core/registered.py` | 已登记 |\n",
        },
    )
    problems = cd.check_modules(files, ["docs/ARCHITECTURE.md"], root=tmp_path)
    assert len(problems) == 3
    joined = "\n".join(problems)
    assert "core/brand_new.py" in joined
    assert "api/new_helper.py" in joined
    assert "engines/new_vendor.py" in joined
    assert "core/registered.py" not in joined
    assert all("docs/ARCHITECTURE.md" in p for p in problems)


def test_glob_and_subpackage_directory_cover_modules(tmp_path: Path) -> None:
    files = _write(
        tmp_path,
        {
            "core/cad_scan.py": "",
            "core/cad_text_merge.py": "",
            "core/cad_parse_cache.py": "",
            "core/cad_sub/nested.py": "",
            "core/review_edit/__init__.py": "",
            "core/review_edit/replay.py": "",
            "core/review_edit/deep/sub.py": "",
            "engines/foo_engine.py": "",
            "docs/ARCHITECTURE.md": (
                "| `core/cad_*.py` | CAD 辅助 |\n"
                "| `core/*_parse_cache.py` | 解析缓存 |\n"
                "| `core/review_edit/` | 复核写回 |\n"
                "| `engines/*_engine.py` | 引擎封装 |\n"
            ),
        },
    )
    problems = cd.check_modules(files, ["docs/ARCHITECTURE.md"], root=tmp_path)
    # 单星通配不跨目录，因此 core/cad_sub/nested.py 仍应报未登记；其余均已覆盖。
    assert len(problems) == 1
    assert problems[0].startswith("core/cad_sub/nested.py:")


def test_top_level_dirs_and_catchall_globs_do_not_cover_modules(tmp_path: Path) -> None:
    files = _write(
        tmp_path,
        {
            "core/secret.py": "",
            "core/subpkg/nested.py": "",
            "api/secret.py": "",
            "engines/secret.py": "",
            "docs/ARCHITECTURE.md": (
                "放在 `core/`、`api/`、`engines/` 里，也不要用 "
                "`core/*.py`、`core/**/*.py`、`api/*`、`engines/*.py` 兜底。\n"
            ),
        },
    )
    problems = cd.check_modules(files, ["docs/ARCHITECTURE.md"], root=tmp_path)
    reported = {p.split(":", 1)[0] for p in problems}
    assert reported == {"core/secret.py", "core/subpkg/nested.py", "api/secret.py", "engines/secret.py"}


def test_top_level_init_ignored_but_subpackage_init_checked(tmp_path: Path) -> None:
    files = _write(
        tmp_path,
        {
            "core/__init__.py": "",
            "api/__init__.py": "",
            "engines/__init__.py": "",
            "core/zh_hant/__init__.py": "",
            "docs/ARCHITECTURE.md": "# 空文档\n",
        },
    )
    problems = cd.check_modules(files, ["docs/ARCHITECTURE.md"], root=tmp_path)
    assert [p.split(":", 1)[0] for p in problems] == ["core/zh_hant/__init__.py"]

    (tmp_path / "docs/ARCHITECTURE.md").write_text("| `core/zh_hant/` | 繁体中文 |\n", encoding="utf-8")
    assert cd.check_modules(files, ["docs/ARCHITECTURE.md"], root=tmp_path) == []


def test_fenced_code_blocks_and_narrative_docs_do_not_count(tmp_path: Path) -> None:
    narrative_doc = next(iter(cd.NARRATIVE))
    files = _write(
        tmp_path,
        {
            "core/in_fence.py": "",
            "core/in_narrative.py": "",
            "docs/ARCHITECTURE.md": "```text\n`core/in_fence.py`\n```\n",
            narrative_doc: "历史记录里提过 `core/in_narrative.py`。\n",
        },
    )
    problems = cd.check_modules(files, ["docs/ARCHITECTURE.md", narrative_doc], root=tmp_path)
    reported = {p.split(":", 1)[0] for p in problems}
    assert reported == {"core/in_fence.py", "core/in_narrative.py"}


def test_markdown_relative_link_and_symbol_reference_cover_module(tmp_path: Path) -> None:
    files = _write(
        tmp_path,
        {
            "core/linked.py": "",
            "core/sym_mod.py": "",
            "core/subpkg/a.py": "",
            "docs/ARCHITECTURE.md": (
                "见 [linked](../core/linked.py)、`core/sym_mod.helper` 和 [subpkg](../core/subpkg/)。\n"
            ),
        },
    )
    assert cd.check_modules(files, ["docs/ARCHITECTURE.md"], root=tmp_path) == []


def test_real_repository_passes_module_registration() -> None:
    files = cd.tracked()
    docs = cd.current_docs(files)
    assert cd.check_modules(files, docs) == []
