#!/usr/bin/env python3
"""循环依赖检查：环里的 import 和函数内 import 只许减少，不许增加（AGENTS.md §2「Import cycles」）。

口径（cola 2026-12-16）：
- 扫业务代码（SOURCES），函数内的 import 也算一条依赖；`if TYPE_CHECKING:` 下的不算。
- 用模块依赖图算强连通分量（互相能走到的一组模块就是一个环），记下环里的每条边。
- 另数函数内 import 的总数：新代码不许靠函数内 import 绕开环。

做法是「只许减少」：现状记在 scripts/import_cycles_baseline.json。
- 环里出现名单上没有的边，或函数内 import 总数变多，就报红，并打印新边和 文件:行号。
- 变少了不报红；运行 `python scripts/check_import_cycles.py --update-baseline` 把名单收紧。

用法：python scripts/check_import_cycles.py [--update-baseline]
退出码：0 通过，1 有新增。
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "import_cycles_baseline.json"
SOURCES = (
    "app_meta.py", "config.py", "settings.py", "settings_migrations.py",
    "adapters", "api", "cli", "core", "engines", "translator_adapter",
)

Where = tuple[str, int]  # (文件, 行号)


def _module_files(root: Path, sources: tuple[str, ...]) -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for source in sources:
        path = root / source
        files = [path] if path.is_file() else sorted(path.rglob("*.py"))
        for file in files:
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
    """逐个给出 (import 节点, 是否在函数里)，跳过 TYPE_CHECKING 分支。"""
    stack: list[tuple[ast.AST, bool]] = [(tree, False)]
    while stack:
        node, in_function = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node, in_function
            continue
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            children: list[ast.AST] = list(node.orelse)
        else:
            children = list(ast.iter_child_nodes(node))
        inner = in_function or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        stack.extend((child, inner) for child in children)


def _resolve(name: str, modules: dict[str, Path]) -> str | None:
    """取 name 本身或最近的上级里属于业务代码的那个模块。"""
    while name:
        if name in modules:
            return name
        name = name.rpartition(".")[0]
    return None


def _targets(node: ast.Import | ast.ImportFrom, module: str, is_package: bool) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    base = node.module or ""
    if node.level:
        package = module.split(".") if is_package else module.split(".")[:-1]
        package = package[: len(package) - (node.level - 1)]
        base = ".".join([*package, base] if base else package)
    return [f"{base}.{alias.name}" for alias in node.names] if base else []


def scan(root: Path, sources: tuple[str, ...] = SOURCES):
    """返回 (依赖边 -> 出现位置, 每个文件里函数内 import 的行号)。"""
    modules = _module_files(root, sources)
    edges: dict[tuple[str, str], list[Where]] = defaultdict(list)
    local: dict[str, list[int]] = {}
    for module, file in modules.items():
        rel = file.relative_to(root).as_posix()
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=rel)
        lines: list[int] = []
        for node, in_function in _imports(tree):
            if in_function:
                lines.append(node.lineno)
            for target in _targets(node, module, file.name == "__init__.py"):
                dest = _resolve(target, modules)
                if dest and dest != module:
                    edges[(module, dest)].append((rel, node.lineno))
        if lines:
            local[rel] = sorted(lines)
    return dict(edges), local


def strongly_connected(edges) -> list[list[str]]:
    """Tarjan 算法（不递归），只返回不止一个模块的分量。"""
    graph: dict[str, list[str]] = defaultdict(list)
    for src, dst in edges:
        graph[src].append(dst)
        graph.setdefault(dst, [])
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    result: list[list[str]] = []
    for start in sorted(graph):
        if start in index:
            continue
        work = [(start, iter(graph[start]))]
        index[start] = low[start] = len(index)
        stack.append(start)
        on_stack.add(start)
        while work:
            node, children = work[-1]
            child = next(children, None)
            if child is None:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[node])
                if low[node] == index[node]:
                    component = []
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        component.append(member)
                        if member == node:
                            break
                    if len(component) > 1:
                        result.append(sorted(component))
            elif child not in index:
                index[child] = low[child] = len(index)
                stack.append(child)
                on_stack.add(child)
                work.append((child, iter(graph[child])))
            elif child in on_stack:
                low[node] = min(low[node], index[child])
    return sorted(result, key=lambda c: (-len(c), c))


def measure(root: Path, sources: tuple[str, ...] = SOURCES) -> dict:
    edges, local = scan(root, sources)
    components = strongly_connected(edges)
    group = {module: i for i, component in enumerate(components) for module in component}
    cycle_edges = {
        f"{src} -> {dst}": where for (src, dst), where in edges.items()
        if src in group and group[src] == group.get(dst)
    }
    return {
        "largest_cycle": len(components[0]) if components else 0,
        "cycles": len(components),
        "cycle_edges": cycle_edges,
        "local_imports": local,
    }


def _summary(data: dict) -> dict:
    return {
        "largest_cycle": data["largest_cycle"],
        "cycles": data["cycles"],
        "cycle_edge_count": len(data["cycle_edges"]),
        "local_import_count": sum(len(v) for v in data["local_imports"].values()),
        "cycle_edges": sorted(data["cycle_edges"]),
    }


def _exception_edges(baseline: dict) -> set[str]:
    edges: set[str] = set()
    for entry in baseline.get("exceptions", []):
        if isinstance(entry, dict):
            edges.update(str(edge) for edge in entry.get("edges", []))
    return edges


def _prune_exceptions(existing: object, active_edges: set[str]) -> list[dict]:
    if not isinstance(existing, list):
        return []
    kept: list[dict] = []
    for entry in existing:
        if not isinstance(entry, dict):
            continue
        remaining = [edge for edge in entry.get("edges", []) if edge in active_edges]
        if remaining:
            kept.append({**entry, "edges": remaining})
    return kept


def compare(baseline: dict, data: dict) -> list[str]:
    problems: list[str] = []
    known = set(baseline.get("cycle_edges", [])) | _exception_edges(baseline)
    for edge, where in sorted(data["cycle_edges"].items()):
        if edge not in known:
            places = "，".join(f"{file}:{line}" for file, line in where)
            problems.append(f"环里多了一条依赖 {edge}（{places}）")
    now = _summary(data)["local_import_count"]
    before = baseline.get("local_import_count", 0)
    if now > before:
        problems.append(f"函数内 import 从 {before} 处变成 {now} 处；下面这些文件里有函数内 import：")
        old = baseline.get("local_imports_per_file", {})
        for file, lines in sorted(data["local_imports"].items()):
            if len(lines) > old.get(file, 0):
                problems.append(f"  {file}：{old.get(file, 0)} → {len(lines)} 处，行 {', '.join(map(str, lines))}")
    return problems


def check(root: Path, baseline_path: Path, sources: tuple[str, ...] = SOURCES, update: bool = False) -> int:
    data = measure(root, sources)
    summary = _summary(data)
    summary["local_imports_per_file"] = {f: len(v) for f, v in sorted(data["local_imports"].items())}
    if update:
        if baseline_path.exists():
            previous = json.loads(baseline_path.read_text(encoding="utf-8"))
            exceptions = _prune_exceptions(previous.get("exceptions"), set(summary["cycle_edges"]))
            if exceptions:
                summary["exceptions"] = exceptions
        baseline_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"已写回名单：{baseline_path.name}")
        return 0
    baseline = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path.exists() else {}
    problems = compare(baseline, data)
    numbers = (
        f"最大环 {summary['largest_cycle']} 个模块，共 {summary['cycles']} 个环，"
        f"环里 {summary['cycle_edge_count']} 条边，函数内 import {summary['local_import_count']} 处"
    )
    if problems:
        print("循环依赖变多了：\n" + "\n".join(problems))
        print(
            f"\n现状：{numbers}。\n改法：把共用的类型或函数挪到更底层的模块，让依赖只朝一个方向；"
            "不要用函数内 import 绕开环。"
        )
        return 1
    print(f"通过：{numbers}，没有变多。")
    if any(summary[key] < baseline.get(key, 0) for key in ("cycle_edge_count", "local_import_count")):
        print("比名单少了，运行 `python scripts/check_import_cycles.py --update-baseline` 把名单收紧。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update-baseline", action="store_true", help="把现状写回名单")
    args = parser.parse_args(argv)
    return check(ROOT, BASELINE, update=args.update_baseline)


if __name__ == "__main__":
    sys.exit(main())
