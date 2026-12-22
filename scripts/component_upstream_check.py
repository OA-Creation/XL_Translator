"""每周查一次插件（一键安装的组件）在上游有没有新版本（.github/workflows/component-updates.yml）。

用户端从不直接拉上游最新版：只装我们测过、锁了大小和 SHA-256 的那一套（core/*_component_install.py）。
这个脚本只负责发现「上游出新版了」，升级照旧走 PR、跑全套测试：

- 段落重排组件（BabelDOC）：有生成清单的脚本（scripts/babeldoc_component_manifest.py），工作流自动
  改版本号、重新生成清单、开升级 PR；
- 其他组件（PDF 处理组件、文字识别组件、Tesseract）的清单是手工挑的 wheel / conda 包，工作流开（或更新）
  issue「插件上游有新版本（每周检查）」，列出要升哪几个包。

故意不跟的写在 HOLD 里（例如 ONNX Runtime 停在还支持 macOS 12 的最后一版）。

    python scripts/component_upstream_check.py              # 打印 Markdown 表
    python scripts/component_upstream_check.py --json out.json
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 故意不跟上游的包：名字 -> 原因（写进报告，免得每周都当成要升的）。只跳过某一版的写「名字==版本」。
HOLD = {
    "onnxruntime": "停在还支持 macOS 12 的最后一版（1.19.2）",
    "numpy": "和安装包自带的版本对齐（constraints-release-py311.txt），随安装包一起升",
    "opencv-python-headless": "和安装包、测试依赖对齐（requirements-test.txt），随它们一起升",
    "tesseract": "软件里已经没有安装它的入口（点「更新」会换成 PP-OCR 并删掉它），升了用户也拿不到",
    "rapidocr==3.10.1": "我们只取的两个识别模型和 3.10.0 逐字节相同，升了没有变化",
}


def _pinned() -> list[tuple[str, str, str]]:
    """(组件, 包名, 现在锁的版本)。BabelDOC 组件只看 babeldoc 本身：依赖由生成脚本按它重新解出。"""
    from core.formats.pdf import pdf_component_install, ppocr_component_install
    from core.formats.pdf.babeldoc_component_manifest import BABELDOC_VERSION

    rows: dict[tuple[str, str], str] = {("段落重排组件", "babeldoc"): BABELDOC_VERSION}
    for component, manifest in (("PDF 处理组件", pdf_component_install.MANIFEST),
                                ("文字识别组件（PP-OCR）", ppocr_component_install.MANIFEST)):
        for files in manifest.values():
            for item in files:
                if not item.name.endswith(".whl"):
                    continue
                name, version, _build, _tags = parse_wheel_filename(item.name)
                rows[(component, str(name))] = str(version)
    return [(component, name, version) for (component, name), version in sorted(rows.items())]


def _get_json(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "xl-translator-component-check"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def _pypi_latest(name: str) -> str:
    """PyPI 上最新的正式版（跳过预发布和撤回的）。"""
    data = _get_json(f"https://pypi.org/pypi/{name}/json")
    best: Version | None = None
    for text, files in (data.get("releases") or {}).items():
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        if version.is_prerelease or not files or all(item.get("yanked") for item in files):
            continue
        if best is None or version > best:
            best = version
    return str(best) if best else ""


def _conda_latest(name: str) -> str:
    data = _get_json(f"https://api.anaconda.org/package/conda-forge/{name}")
    return str(data.get("latest_version") or "")


def check() -> list[dict]:
    from core.formats.pdf.ocr_component_install import TESSERACT_VERSION

    rows = [{"component": c, "package": n, "pinned": v, "source": "pypi"} for c, n, v in _pinned()]
    rows.append({"component": "文字识别组件（Tesseract）", "package": "tesseract", "pinned": TESSERACT_VERSION,
                 "source": "conda-forge"})
    for row in rows:
        try:
            latest = (_pypi_latest if row["source"] == "pypi" else _conda_latest)(row["package"])
        except Exception as exc:  # noqa: BLE001 - 一个包查不到不影响别的，写进报告
            row.update(latest="", status="error", note=f"查不到：{exc!r}")
            continue
        row["latest"] = latest
        name = str(canonicalize_name(row["package"]))
        hold = HOLD.get(name) or HOLD.get(f"{name}=={latest}")
        try:
            newer = bool(latest) and Version(latest) > Version(row["pinned"])
        except InvalidVersion:
            newer = bool(latest) and latest != row["pinned"]
        if not newer:
            row.update(status="current", note="")
        elif hold:
            row.update(status="held", note=hold)
        else:
            row.update(status="newer", note="")
    return rows


def markdown(rows: list[dict]) -> str:
    label = {"newer": "有新版", "held": "故意不跟", "current": "已是最新", "error": "没查到"}
    lines = ["| 组件 | 包 | 现在 | 上游最新 | 状态 |", "| --- | --- | --- | --- | --- |"]
    for row in rows:
        status = label[row["status"]] + (f"：{row['note']}" if row.get("note") else "")
        lines.append(f"| {row['component']} | {row['package']} | {row['pinned']} | {row.get('latest') or '—'} | {status} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", type=Path, help="把结果写成 JSON")
    args = parser.parse_args()
    rows = check()
    if args.json:
        args.json.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(markdown(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
