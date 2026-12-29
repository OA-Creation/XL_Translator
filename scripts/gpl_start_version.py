"""从哪个版本起按 GPL-3.0 发布：版本号只填在这里的 START_VERSION，两份 README 由它生成。

版本号由 maple 定。定下后把 START_VERSION 填好，运行 ``python scripts/gpl_start_version.py --write``。
打标签前 release.yml 用 ``--release X.Y.Z`` 核对：没填、填得比要发的版本新、README 没跟着改，都不让打标签。
这一版的发布说明也要写明，见 docs/TAURI_DISTRIBUTION_WORKFLOW.md「发版步骤」。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

START_VERSION = "11.6.0"

_BLOCK = re.compile(r"(<!-- gpl-start -->).*?(<!-- /gpl-start -->)", re.S)


def sentences(version: str) -> dict[str, str]:
    zh = f"V{version} " if version else " V11.5.2 之后的第一个版本"
    en = f"V{version}" if version else "the first version after V11.5.2"
    return {
        "README.md": f"从{' ' if version else ''}{zh}起按 GPL-3.0 发布；更早的版本仍按 MIT 发布，许可不变。",
        "README.en.md": f"GPL-3.0 applies from {en} on. Earlier versions were released under MIT and stay under MIT.",
    }


def filled(text: str, sentence: str) -> str:
    result, count = _BLOCK.subn(lambda match: match[1] + sentence + match[2], text)
    if count != 1:
        raise ValueError("README 里应当正好有一处 gpl-start 标记")
    return result


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def problems(release: str | None = None, *, start: str = START_VERSION, root: Path = ROOT) -> list[str]:
    found = []
    for name, sentence in sentences(start).items():
        text = (root / name).read_text(encoding="utf-8")
        if filled(text, sentence) != text:
            found.append(f"{name} 和 START_VERSION 不一致，运行 python scripts/gpl_start_version.py --write")
    if release is not None:
        if not start:
            found.append("还没填从哪个版本起按 GPL-3.0 发布（scripts/gpl_start_version.py 的 START_VERSION）")
        elif _numbers(start) > _numbers(release):
            found.append(f"START_VERSION 是 {start}，比要发布的 {release} 还新")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="按 START_VERSION 改写两份 README")
    parser.add_argument("--release", help="将要发布的版本号，例如 12.0.0")
    args = parser.parse_args()
    if args.write:
        for name, sentence in sentences(START_VERSION).items():
            path = ROOT / name
            path.write_text(filled(path.read_text(encoding="utf-8"), sentence), encoding="utf-8")
    found = problems(args.release)
    for problem in found:
        print(problem, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
