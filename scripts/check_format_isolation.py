#!/usr/bin/env python3
"""格式隔离棘轮检查：违规只许减少，不许增加（AGENTS.md §2「Format isolation」）。

三条规则（maple 2026-12-16）：
1. core_imports_format：核心（core/translation_core/ 及中立核心模块）不准 import 格式模块。
2. cross_format_import：CAD、PDF、Office（及独立格式适配器）互不引用，共用的放中立模块。
3. format_boundary：每个格式只开放公开入口，格式外代码（含 api/、cli/）不准 import 非入口
   内部模块，也不准 import 格式模块的下划线私有名。

另单独记一项「格式内部私有名」（internal_private_imports）：同一格式内跨模块 import
下划线私有名，同样只许减不许增，不计入规则 3 违规数。

口径：含函数内 import；`if TYPE_CHECKING:` 下不算。
用法：python scripts/check_format_isolation.py [--update-baseline]
退出码：0 通过，1 有新增。
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "format_isolation_baseline.json"
SOURCES = (
    "app_meta.py", "config.py", "settings.py", "settings_migrations.py",
    "adapters", "api", "cli", "core", "engines", "translator_adapter",
)

# 格式归属表（按 docs/ARCHITECTURE.md 与实际 import 整理）：
# - 以 "_" 结尾按前缀匹配；其余按精确模块或子包匹配（避免 core.task_runner 误匹配 core.task_runner_messages）。
# - 两及以上格式共用的模块（bilingual_writer、drawing、grid_context、math_words 等）归中立核心；
#   word_inline_marks、word_batching 暂留 office 以暴露核心反向依赖。
FORMAT_RULES: dict[str, tuple[str, ...]] = {
    "cad": ("core.cad_", "core.oda_component_install"),
    "pdf": (
        "core.pdf_", "core.pdf2docx_", "core.babeldoc_", "core.ocr_", "core.ppocr_",
        "core.wrapped_lines", "core.review_edit.pdf_",
    ),
    "office": (
        "core.word_", "core.docx_", "core.excel_", "core.xls_", "core.xlsx_",
        "core.ppt_", "core.pptx_", "core.office_", "core.ooxml_", "core.opc_package",
        "core.openpyxl_compat", "core.legacy_office_converter", "core.drawingml_marks",
        "core.file_scanner", "core.sheet_regions", "core.slide_review_positions",
        "core.header_footer_channel", "core.font_metrics", "core.text_box_fit",
        "core.task_runner", "adapters.pptx",
    ),
    "text": ("adapters.text",),
    "subtitle": ("adapters.subtitle",),
}

# 各格式当前被任务调度 / surfaces 实际调用的公开入口（入口数 > 1 的后续收成一个）。
PUBLIC_ENTRIES: dict[str, tuple[str, ...]] = {
    "cad": ("core.cad_task_runner", "core.cad_translation"),
    "pdf": (
        "core.pdf_image_translation", "core.pdf_vector", "core.pdf_babeldoc_pages",
        "core.pdf_word_route", "core.pdf_routes",
    ),
    "office": ("core.task_runner", "core.word_task_runner", "adapters.pptx.adapter"),
    "text": ("adapters.text.adapter",),
    "subtitle": ("adapters.subtitle.adapter",),
}
SHELL_PREFIXES = ("api", "cli")  # 格式外外壳层：只受规则 3 约束，不受规则 1、2 约束。

RULE_CORE_FORMAT = "core_imports_format"
RULE_CROSS_FORMAT = "cross_format_import"
RULE_BOUNDARY = "format_boundary"
RULES = (RULE_CORE_FORMAT, RULE_CROSS_FORMAT, RULE_BOUNDARY)
RULE_LABELS = {
    RULE_CORE_FORMAT: "规则 1（核心不用格式内部）",
    RULE_CROSS_FORMAT: "规则 2（格式互不引用）",
    RULE_BOUNDARY: "规则 3（格式外只走公开入口且不用私有名）",
}


def _match(module: str, pattern: str) -> bool:
    return module.startswith(pattern) if pattern.endswith("_") else (
        module == pattern or module.startswith(pattern + ".")
    )


def format_of(module: str, format_rules: dict[str, tuple[str, ...]] = FORMAT_RULES) -> str | None:
    for fmt, patterns in format_rules.items():
        if any(_match(module, pat) for pat in patterns):
            return fmt
    return None


def _is_private(name: str | None) -> bool:
    return bool(name) and name.startswith("_") and not name.startswith("__")


def _module_files(root: Path, sources: tuple[str, ...]) -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for source in sources:
        path = root / source
        if not path.exists():
            continue
        files = [path] if path.is_file() else sorted(path.rglob("*.py"))
        for file in files:
            if "__pycache__" in file.parts:
                continue
            parts = list(file.relative_to(root).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            modules[".".join(parts)] = file
    return modules


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _imports(tree: ast.Module):
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
            continue
        children = list(node.orelse) if (isinstance(node, ast.If) and _is_type_checking(node.test)) else list(ast.iter_child_nodes(node))
        stack.extend(children)


def _resolve(name: str, modules: dict[str, Path]) -> str | None:
    while name:
        if name in modules:
            return name
        name = name.rpartition(".")[0]
    return None


def _import_pairs(
    node: ast.Import | ast.ImportFrom, module: str, is_package: bool, modules: dict[str, Path],
) -> list[tuple[str, str | None]]:
    pairs: list[tuple[str, str | None]] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            dest = _resolve(alias.name, modules)
            if dest and dest != module:
                pairs.append((dest, None))
        return pairs
    base = node.module or ""
    if node.level:
        package = module.split(".") if is_package else module.split(".")[:-1]
        package = package[: max(0, len(package) - (node.level - 1))]
        base = ".".join([*package, base] if base else package)
    if not base:
        return pairs
    for alias in node.names:
        full = f"{base}.{alias.name}"
        dest = _resolve(full, modules)
        if dest and dest != module:
            pairs.append((dest, alias.name if dest != full else None))
    return pairs


def _split_loc(source: str) -> tuple[str, int]:
    file, _, line = source.rpartition(":")
    return file, int(line) if line.isdigit() else 0


def scan(
    root: Path,
    sources: tuple[str, ...] = SOURCES,
    format_rules: dict[str, tuple[str, ...]] = FORMAT_RULES,
    public_entries: dict[str, tuple[str, ...]] = PUBLIC_ENTRIES,
    shell_prefixes: tuple[str, ...] = SHELL_PREFIXES,
) -> dict:
    modules = _module_files(root, sources)
    violations: list[dict[str, str]] = []
    internal_private: list[dict[str, str]] = []
    for module, file in sorted(modules.items()):
        rel = file.relative_to(root).as_posix()
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=rel)
        src_fmt = format_of(module, format_rules)
        src_shell = any(_match(module, p) for p in shell_prefixes)
        is_pkg = file.name == "__init__.py"
        for node in _imports(tree):
            loc = f"{rel}:{node.lineno}"
            seen: set[tuple[str, str]] = set()
            for dest, sym in _import_pairs(node, module, is_pkg, modules):
                dst_fmt = format_of(dest, format_rules)
                if not dst_fmt:
                    continue
                priv = _is_private(sym) or _is_private(dest.rsplit(".", 1)[-1])
                target = f"{dest}.{sym}" if sym else dest
                if src_fmt == dst_fmt:
                    if priv:
                        internal_private.append({"source": loc, "target": target, "format": dst_fmt})
                    continue
                if not src_shell and src_fmt is None:
                    if (RULE_CORE_FORMAT, dest) not in seen:
                        violations.append({"source": loc, "target": dest, "rule": RULE_CORE_FORMAT})
                        seen.add((RULE_CORE_FORMAT, dest))
                    if priv:
                        violations.append({"source": loc, "target": target, "rule": RULE_BOUNDARY})
                elif src_fmt is not None:
                    if (RULE_CROSS_FORMAT, dest) not in seen:
                        violations.append({"source": loc, "target": dest, "rule": RULE_CROSS_FORMAT})
                        seen.add((RULE_CROSS_FORMAT, dest))
                    if priv:
                        violations.append({"source": loc, "target": target, "rule": RULE_BOUNDARY})
                else:
                    if priv:
                        violations.append({"source": loc, "target": target, "rule": RULE_BOUNDARY})
                    elif dest not in public_entries.get(dst_fmt, ()) and (RULE_BOUNDARY, dest) not in seen:
                        violations.append({"source": loc, "target": dest, "rule": RULE_BOUNDARY})
                        seen.add((RULE_BOUNDARY, dest))
    violations.sort(key=lambda r: (r["rule"], *_split_loc(r["source"]), r["target"]))
    internal_private.sort(key=lambda r: (r["format"], *_split_loc(r["source"]), r["target"]))
    counts = {rule: sum(1 for v in violations if v["rule"] == rule) for rule in RULES}
    by_fmt = Counter(item["format"] for item in internal_private)
    return {
        "counts": counts,
        "internal_private_count": len(internal_private),
        "internal_private_by_format": dict(sorted(by_fmt.items())),
        "violations": violations,
        "internal_private_imports": internal_private,
    }


def _diff_records(old_rows: list[dict], new_rows: list[dict], key_field: str) -> list[dict]:
    old_counts = Counter((r[key_field], _split_loc(r["source"])[0], r["target"]) for r in old_rows)
    grouped: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for row in new_rows:
        grouped[(row[key_field], _split_loc(row["source"])[0], row["target"])].append(row)
    added: list[dict] = []
    for key, rows in sorted(grouped.items()):
        extra = len(rows) - old_counts.get(key, 0)
        if extra > 0:
            added.extend(rows[-extra:])
    return added


def compare(baseline: dict, data: dict) -> list[str]:
    problems = [
        f"{RULE_LABELS.get(r['rule'], r['rule'])}：{r['source']} -> {r['target']}"
        for r in _diff_records(baseline.get("violations", []), data["violations"], "rule")
    ]
    problems.extend(
        f"格式内部私有名（{r['format']}）：{r['source']} -> {r['target']}"
        for r in _diff_records(
            baseline.get("internal_private_imports", []), data["internal_private_imports"], "format",
        )
    )
    return problems


def check(
    root: Path,
    baseline_path: Path,
    sources: tuple[str, ...] = SOURCES,
    update: bool = False,
    format_rules: dict[str, tuple[str, ...]] = FORMAT_RULES,
    public_entries: dict[str, tuple[str, ...]] = PUBLIC_ENTRIES,
    shell_prefixes: tuple[str, ...] = SHELL_PREFIXES,
) -> int:
    data = scan(root, sources, format_rules, public_entries, shell_prefixes)
    if update:
        baseline_path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"已写回名单：{baseline_path.name}")
        return 0
    baseline = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path.exists() else {}
    problems = compare(baseline, data)
    c = data["counts"]
    numbers = (
        f"规则1（核心→格式）{c[RULE_CORE_FORMAT]} 处，"
        f"规则2（跨格式）{c[RULE_CROSS_FORMAT]} 处，"
        f"规则3（格式外入口/私有名）{c[RULE_BOUNDARY]} 处；"
        f"格式内部私有名 {data['internal_private_count']} 处"
    )
    if problems:
        print("格式隔离违规变多了：\n" + "\n".join(problems))
        print(f"\n现状：{numbers}。\n改法：共用逻辑挪到中立模块；格式外只调公开入口；不跨模块 import 下划线私有名。")
        return 1
    print(f"通过：{numbers}，没有变多。")
    old_c = baseline.get("counts", {})
    if any(c[r] < old_c.get(r, 0) for r in RULES) or (
        data["internal_private_count"] < baseline.get("internal_private_count", 0)
    ):
        print("比名单少了，运行 `python scripts/check_format_isolation.py --update-baseline` 把名单收紧。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update-baseline", action="store_true", help="把现状写回名单")
    args = parser.parse_args(argv)
    return check(ROOT, BASELINE, update=args.update_baseline)


if __name__ == "__main__":
    sys.exit(main())
