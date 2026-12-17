#!/usr/bin/env python3
"""文档检查：现行文档不许指向不存在的文件，改了关键代码要同步改对应文档。

为什么要有：文档没人盯就会过时，过时的文档会把后面的任务带偏（2026-12-04 才发现架构说明落后了一个月）。
规则写在 AGENTS.md 的「Documents」一节，这里是它的把关。

查六件事：
1. 现行文档里用反引号或链接写的仓库路径必须存在（`core/x.py`、[text](docs/X.md)）。
   用户数据文件名、占位写法、仓库外路径不查，见 scripts/docs_check_allowlist.txt。
2. docs/ 顶层的每份文档开头要有一行「现行文档」说明它管什么；按日期命名的记录不该留在顶层
   （做完就移到 docs/archive/）。
3. 生成的表（架构说明里的界面文件速查）和代码一致：`--fix` 会重写它。
4. 联动（给了 --base 才查）：改了下面 LINKED 里的代码而对应文档一个字没动，报红。
   确实不用改文档时，在任一提交说明里写一行 `docs-ok: <原因>` 放行。
5. 帮助页、快速开始里列文件类型的句子（前一行注释写「类型清单：」）要列全左边栏默认显示的翻译类型：
   内置的 Excel、Word、PDF、CAD，加上随应用提供、默认显示的扩展（adapters/*/adapter.json 里
   visible_by_default 为 true 的，用它的中文名，如 PPT）。以后加新类型忘了改帮助就报红。
6. core/、api/、engines/ 下的每个 .py 模块（含子包，不含这三个顶层 __init__.py）必须被某份现行文档
   （不含 NARRATIVE）里的具体路径、子包目录或通配（如 `core/cad_*.py`、`core/review_edit/`）覆盖；
   没覆盖就报红并提示在 docs/ARCHITECTURE.md 登记。

历史文档（docs/archive/）、发布说明、更新日志、尺子报告不查：它们是当时的记录。

用法：python scripts/check_docs.py [--base origin/main] [--fix]
退出码：0 通过，1 有问题。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 不查的文档：历史记录和按版本、按次生成的东西。
SKIP_PREFIXES = (
    "docs/archive/",
    "docs/release-notes/",
    "docs/adr/",
    "tests/quality_bench/results/",
    "adapters/",
    "node_modules/",
    "ui/node_modules/",
)
SKIP_FILES = {"docs/CHANGELOG.md", "THIRD_PARTY_NOTICES.md"}

# docs/ 顶层允许按日期命名的现行设计文档（仍在指导开发，AGENTS.md 引用着）。新增要在这里登记并说明理由。
DATED_BUT_CURRENT = {
    "docs/TRANSLATION_UPGRADE_DESIGN_2026-12-02.md",  # 升级细则：开关删除时机、合并标准仍以它为准
    "docs/UNIFIED_CORE_STEP_INVENTORY_2026-12-02.md",  # 工序清单，脚本生成
    "docs/PERF_ARCH_REVIEW_2026-12-01.md",  # 性能评审的结果记录仍被细则引用
}
# 上面三份是带叙述的设计记录，里面提到的旧文件名是在讲「原来在哪」，不查路径，只查开头说明。
NARRATIVE = DATED_BUT_CURRENT

HEADER_MARK = "现行文档"

# 联动：左边任一路径变了，右边至少一份文档要跟着动。
LINKED: list[tuple[tuple[str, ...], tuple[str, ...], str]] = [
    (("core/internal_switches.py",), ("docs/VERIFICATION_BATCHES.md", "docs/TRANSLATION_UPGRADE_DESIGN_2026-12-02.md"), "内部开关"),
    (("translator_adapter/protocol.py",), ("docs/EXTENSIONS.md", "docs/ARCHITECTURE.md"), "扩展协议"),
    (("ui/src/styles/tokens.css",), ("docs/UI_DESIGN.md",), "界面档位（颜色、时长、圆角）"),
    ((".github/workflows/release.yml",), ("AGENTS.md", "docs/TAURI_DISTRIBUTION_WORKFLOW.md"), "发版流程"),
]

PATH_EXT = r"(?:py|ts|css|md|mjs|cjs|json|yml|yaml|sh|ps1|rs|toml|html|txt|command)"
CODE_SPAN = re.compile(r"`([^`\n]+)`")
MD_LINK = re.compile(r"\]\(([^)\s]+)\)")
LOOKS_LIKE_PATH = re.compile(rf"^[\w.@\-/一-鿿]+\.{PATH_EXT}$|^[\w.@\-]+(?:/[\w.@\-一-鿿]+)+/?$")
VIEWS_BEGIN = "<!-- 界面文件速查：由 scripts/check_docs.py --fix 生成，不要手改 -->"
VIEWS_END = "<!-- 界面文件速查结束 -->"
MISSING_SUMMARY = "（文件开头没有说明）"

MODULE_PREFIXES = ("core/", "api/", "engines/")
TOP_LEVEL_INITS = {f"{prefix}__init__.py" for prefix in MODULE_PREFIXES}
_CATCHALL_PROBES = tuple(
    probe
    for prefix in MODULE_PREFIXES
    for probe in (
        f"{prefix}__unregistered_module_probe__.py",
        f"{prefix}__subpkg_probe__/__unregistered_module_probe__.py",
    )
)


def git(*args: str) -> str:
    return subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=ROOT, capture_output=True, text=True, check=False).stdout


def tracked() -> list[str]:
    return [line for line in git("ls-files").splitlines() if line]


def load_allowlist() -> set[str]:
    path = ROOT / "scripts" / "docs_check_allowlist.txt"
    if not path.exists():
        return set()
    return {line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines() if line.split("#", 1)[0].strip()}


def current_docs(files: list[str]) -> list[str]:
    return [f for f in files if f.endswith(".md") and f not in SKIP_FILES and not f.startswith(SKIP_PREFIXES)]


def check_refs(files: list[str], docs: list[str]) -> list[str]:
    allow = load_allowlist()
    file_set = set(files)
    dir_set = {str(Path(f).parent).replace("\\", "/") for f in files}
    for d in list(dir_set):
        parts = d.split("/")
        dir_set.update("/".join(parts[:i]) for i in range(1, len(parts)))
    basenames = {Path(f).name for f in files}
    problems: list[str] = []
    for doc in docs:
        if doc in NARRATIVE:
            continue
        base = Path(doc).parent
        in_fence = False
        for lineno, line in enumerate((ROOT / doc).read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            candidates = CODE_SPAN.findall(line) + [m for m in MD_LINK.findall(line) if "://" not in m and not m.startswith(("#", "mailto:"))]
            for raw in candidates:
                token = raw.strip().split("#", 1)[0]
                token = re.sub(r":\d+(?:-\d+)?$", "", token)
                if not token or token in allow or Path(token).name in allow or "..." in token:
                    continue
                if not LOOKS_LIKE_PATH.match(token) or token.startswith(("~", "/", ".runtime", "http")) or ".." in token.split("/")[:0]:
                    continue
                rel = token.rstrip("/")
                if rel.startswith("./"):
                    rel = rel[2:]
                options = {rel, str((base / rel)).replace("\\", "/")}
                try:
                    options.add(str((ROOT / base / rel).resolve().relative_to(ROOT)).replace("\\", "/"))
                except ValueError:
                    pass
                if any(opt in file_set or opt in dir_set for opt in options):
                    continue
                # 「core/x.函数名」：模块文件在，并且里面有这个名字。
                module, _, name = rel.rpartition(".")
                if module and "/" in module and (module + ".py") in file_set:
                    if re.search(rf"\b{re.escape(name)}\b", (ROOT / (module + ".py")).read_text(encoding="utf-8")):
                        continue
                    problems.append(f"{doc}:{lineno}: `{raw}`：{module}.py 里已经没有 {name}")
                    continue
                if "/" not in rel and rel in basenames:
                    continue
                # 「a/b.py」写成相对某个没写出来的上级目录（如 views/x.ts）：仓库里有以它结尾的文件就算对。
                if any(f.endswith("/" + rel) for f in file_set) or any(d.endswith("/" + rel) for d in dir_set):
                    continue
                first = rel.split("/", 1)[0]
                if "/" in rel and first not in dir_set and first not in file_set and not rel.endswith(tuple("." + e for e in PATH_EXT.strip("(?:)").split("|"))):
                    continue  # 不是仓库路径的斜杠写法（「是/否」「输入/输出」这类）
                problems.append(f"{doc}:{lineno}: 指向的 `{raw}` 在仓库里找不到")
    return problems


def check_headers(docs: list[str]) -> list[str]:
    problems: list[str] = []
    for doc in docs:
        if not re.fullmatch(r"docs/[^/]+\.md", doc):
            continue
        head = "\n".join((ROOT / doc).read_text(encoding="utf-8").splitlines()[:12])
        if HEADER_MARK not in head:
            problems.append(f"{doc}: 开头 12 行内要有一行「> **{HEADER_MARK}** · 管什么 · 对应哪些代码」；已经做完的记录请移到 docs/archive/")
        if re.search(r"\d{4}-\d{2}(-\d{2})?", Path(doc).name) and doc not in DATED_BUT_CURRENT:
            problems.append(f"{doc}: 按日期命名的记录不放在 docs/ 顶层。做完的移到 docs/archive/；仍在指导开发的在 scripts/check_docs.py 的 DATED_BUT_CURRENT 登记")
    return problems


def view_summary(path: Path) -> str:
    """取文件开头注释的第一句当说明。"""
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\s*(?://[^\n]*\n)+", text) or re.match(r"\s*/\*+(.*?)\*/", text, re.S)
    if not match:
        return ""
    body = match.group(0)
    lines = [re.sub(r"^\s*(?://+|/\*+|\*+/?)\s?", "", ln).strip() for ln in body.splitlines()]
    joined = " ".join(ln for ln in lines if ln)
    first = re.split(r"(?<=[。.；;])\s|。", joined, maxsplit=1)[0].strip()
    first = first.replace("|", "／")
    return first[:90] + ("…" if len(first) > 90 else "")


def views_table(files: list[str]) -> str:
    rows = ["| 文件 | 管什么 |", "|---|---|"]
    for f in sorted(files):
        if re.fullmatch(r"ui/src/(views/)?[\w\-]+\.ts", f) and not f.endswith(".d.ts"):
            rows.append(f"| `{f}` | {view_summary(ROOT / f) or MISSING_SUMMARY} |")
    return "\n".join(rows)


def check_generated(files: list[str], fix: bool) -> list[str]:
    doc = ROOT / "docs" / "ARCHITECTURE.md"
    text = doc.read_text(encoding="utf-8")
    if VIEWS_BEGIN not in text or VIEWS_END not in text:
        return [f"docs/ARCHITECTURE.md: 找不到界面文件速查的标记（{VIEWS_BEGIN}）"]
    before, rest = text.split(VIEWS_BEGIN, 1)
    old, after = rest.split(VIEWS_END, 1)
    new = "\n" + views_table(files) + "\n"
    missing = [line.split("`")[1] for line in new.splitlines() if MISSING_SUMMARY in line]
    if missing:
        return [f"{name}: 文件开头要有一行注释说明它管什么（会进架构说明的界面文件速查）" for name in missing]
    if old == new:
        return []
    if fix:
        doc.write_text(before + VIEWS_BEGIN + new + VIEWS_END + after, encoding="utf-8")
        print("已重写 docs/ARCHITECTURE.md 的界面文件速查。")
        return []
    return ["docs/ARCHITECTURE.md: 界面文件速查和 ui/src 里的文件对不上（加了、删了文件，或改了文件开头的说明）。运行 python scripts/check_docs.py --fix"]


def check_linked(base: str) -> list[str]:
    changed = set(git("diff", "--name-only", f"{base}...HEAD").splitlines())
    if not changed:
        return []
    messages = git("log", "--format=%B", f"{base}..HEAD")
    if re.search(r"^\s*docs-ok\s*[:：]\s*\S", messages, re.M):
        return []
    problems: list[str] = []
    for sources, docs, label in LINKED:
        touched = [s for s in sources if s in changed]
        if touched and not any(d in changed for d in docs):
            problems.append(
                f"改了 {', '.join(touched)}（{label}），但 {' 或 '.join(docs)} 没有跟着改。"
                "请同步文档；确实不用改时在提交说明里写一行「docs-ok: 原因」。"
            )
    return problems


TYPE_LIST_FILES = ("ui/src/views/help.ts", "ui/src/quickstart.ts")
TYPE_LIST_MARK = "类型清单："
BUILTIN_TYPE_NAMES = ("Excel", "Word", "PDF", "CAD")
T_CALL = re.compile(r't\(\s*"((?:[^"\\]|\\.)*)"')


def sidebar_type_names() -> list[str]:
    """左边栏默认显示的翻译类型在中文界面里的名字。"""
    names = list(BUILTIN_TYPE_NAMES)
    for manifest in sorted((ROOT / "adapters").glob("*/adapter.json")):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if data.get("visible_by_default"):
            label = data.get("label")
            names.append(label.get("zh") if isinstance(label, dict) else str(label or data.get("id")))
    return names


def check_type_lists() -> list[str]:
    names = sidebar_type_names()
    problems: list[str] = []
    for rel in TYPE_LIST_FILES:
        source = (ROOT / rel).read_text(encoding="utf-8")
        marks = [m.end() for m in re.finditer(re.escape(TYPE_LIST_MARK), source)]
        if not marks:
            problems.append(f"{rel}: 找不到「{TYPE_LIST_MARK}」注释（列文件类型的句子前要有，check_docs.py 靠它查）")
        for end in marks:
            call = T_CALL.search(source, end)
            line = source.count("\n", 0, end) + 1
            if not call:
                problems.append(f"{rel}:{line}: 「{TYPE_LIST_MARK}」后面没有 t(\"…\")")
                continue
            missing = [name for name in names if name not in call.group(1)]
            if missing:
                problems.append(f"{rel}:{line}: 列文件类型的句子少了 {'、'.join(missing)}（左边栏默认有 {'、'.join(names)}）")
    return problems


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """把路径通配（* 不跨目录，** 跨目录，? 单字符）转成正则。"""
    parts = pattern.split("**")
    regex_parts = [re.escape(part).replace(r"\*", "[^/]*").replace(r"\?", "[^/]") for part in parts]
    return re.compile("^" + ".*".join(regex_parts) + "$")


def _extract_doc_path_tokens(doc: str, root: Path) -> list[str]:
    base = Path(doc).parent
    resolved_root = root.resolve()
    tokens: list[str] = []
    in_fence = False
    for line in (root / doc).read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        candidates = CODE_SPAN.findall(line) + [
            m for m in MD_LINK.findall(line) if "://" not in m and not m.startswith(("#", "mailto:"))
        ]
        for raw in candidates:
            token = raw.strip().split("#", 1)[0]
            token = re.sub(r":\d+(?:-\d+)?$", "", token)
            if token.startswith("./"):
                token = token[2:]
            if not token:
                continue
            if token.startswith(".."):
                had_slash = token.endswith("/")
                try:
                    token = str((root / base / token).resolve().relative_to(resolved_root)).replace("\\", "/")
                except ValueError:
                    continue  # noqa: S112 路径超出仓库根目录
                if had_slash and not token.endswith("/"):
                    token += "/"
            tokens.append(token)
    return tokens


def check_modules(files: list[str], docs: list[str], root: Path = ROOT) -> list[str]:
    """检查 core/、api/、engines/ 下的 .py 模块是否都在现行文档里登记。"""
    modules = sorted(
        f for f in files if f.startswith(MODULE_PREFIXES) and f.endswith(".py") and f not in TOP_LEVEL_INITS
    )
    module_set = set(modules)
    exact: set[str] = set()
    subdirs: set[str] = set()
    globs: list[re.Pattern[str]] = []

    for doc in docs:
        if doc in NARRATIVE:
            continue
        for token in _extract_doc_path_tokens(doc, root):
            if not token.startswith(MODULE_PREFIXES):
                continue
            if "*" in token or "?" in token:
                rx = _glob_to_regex(token)
                if any(rx.match(probe) for probe in _CATCHALL_PROBES):
                    continue
                globs.append(rx)
            elif token.endswith("/"):
                if token not in MODULE_PREFIXES:
                    subdirs.add(token)
            elif token.endswith(".py"):
                exact.add(token)
            elif (token + ".py") in module_set:
                exact.add(token + ".py")
            elif token.count("/") >= 1 and any(m.startswith(token + "/") for m in modules):
                subdirs.add(token + "/")
            else:
                mod_part, _, _ = token.rpartition(".")
                if mod_part and (mod_part + ".py") in module_set:
                    exact.add(mod_part + ".py")

    problems: list[str] = []
    for mod in modules:
        if mod in exact or any(mod.startswith(sd) for sd in subdirs) or any(rx.match(mod) for rx in globs):
            continue
        problems.append(
            f"{mod}: 模块未在现行文档中登记，请在 docs/ARCHITECTURE.md 登记（可写具体路径、子包目录或通配如 `core/cad_*.py`）"
        )
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="和哪个提交比（如 origin/main）。给了才查联动。")
    parser.add_argument("--fix", action="store_true", help="重写生成的表")
    args = parser.parse_args()
    files = tracked()
    docs = current_docs(files)
    problems = (
        check_generated(files, args.fix)
        + check_refs(files, docs)
        + check_headers(docs)
        + check_type_lists()
        + check_modules(files, docs)
    )
    if args.base:
        problems += check_linked(args.base)
    for problem in problems:
        print(problem)
    print(f"查了 {len(docs)} 份现行文档，{len(problems)} 处问题。")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
