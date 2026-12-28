"""把随包分发的 Rust、npm 库和 Python 本身的许可全文收成一个文件，打包时生成，放进安装包。

Python 库的许可文件在各自的 dist-info 里（packaging/sidecar/translator_sidecar.spec），这里不重复。
名单取自当前平台的 Cargo.lock 和 ui/package-lock.json，所以库升级后不用手工改。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "src-tauri" / "resources" / "sidecar" / "THIRD_PARTY_LICENSES.txt"

_LICENSE_NAME = re.compile(r"^(licen[cs]e|copying|notice|unlicense|copyright)", re.I)


def license_texts(folder: Path) -> list[str]:
    files = [path for path in folder.iterdir() if _LICENSE_NAME.match(path.name)]
    for path in [path for path in files if path.is_dir()]:
        files += path.iterdir()
    return [path.read_text(encoding="utf-8", errors="replace").strip() for path in sorted(files) if path.is_file()]


def rust_packages() -> list[tuple[str, str, list[str]]]:
    host = re.search(r"^host: (\S+)$", subprocess.check_output(["rustc", "-vV"], text=True), re.M)
    if host is None:
        raise RuntimeError("rustc did not report its host platform")
    metadata = json.loads(subprocess.check_output(
        ["cargo", "metadata", "--format-version", "1", "--locked", "--filter-platform", host[1],
         "--manifest-path", str(ROOT / "src-tauri" / "Cargo.toml")],
        encoding="utf-8",
    ))
    return [
        (f"{package['name']} {package['version']}",
         f"{package['license'] or '-'} | {', '.join(package['authors']) or '-'} | "
         f"https://crates.io/crates/{package['name']}/{package['version']}",
         license_texts(Path(package["manifest_path"]).parent))
        for package in metadata["packages"] if package["source"]
    ]


def npm_packages() -> list[tuple[str, str, list[str]]]:
    lock = json.loads((ROOT / "ui" / "package-lock.json").read_text(encoding="utf-8"))
    found = []
    for location, package in lock["packages"].items():
        if not location or package.get("dev") or package.get("optional"):
            continue
        name = location.rpartition("node_modules/")[2]
        found.append((f"{name} {package['version']}",
                      f"{package.get('license', '-')} | https://www.npmjs.com/package/{name}",
                      license_texts(ROOT / "ui" / location)))
    return found


def python_license() -> list[tuple[str, str, list[str]]]:
    base = Path(sys.base_prefix)
    candidates = (base / "LICENSE.txt", base / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "LICENSE.txt")
    texts = [path.read_text(encoding="utf-8", errors="replace").strip() for path in candidates if path.is_file()][:1]
    return [(f"Python {sys.version.split()[0]}", "PSF-2.0 | https://www.python.org", texts)]


def render(packages: list[tuple[str, str, list[str]]]) -> str:
    """相同的许可全文只印一次，前面列出用它的库。"""
    users: dict[str, list[str]] = {}
    lines = ["Third-party software distributed with Translator", ""]
    for name, about, texts in sorted(packages):
        lines.append(f"- {name} | {about}" + ("" if texts else " | the package carries no license file; see its source"))
        for text in texts:
            users.setdefault(text, []).append(name)
    for text, names in users.items():
        lines += ["", "=" * 80, ", ".join(dict.fromkeys(names)), "-" * 80, text]
    return "\n".join(lines) + "\n"


def write_licenses(output: Path = OUTPUT) -> Path:
    rust, npm = rust_packages(), npm_packages()
    if not rust or not npm:
        raise RuntimeError("No Rust or npm packages found; refusing to write an incomplete license file")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render(python_license() + rust + npm), encoding="utf-8")
    return output


if __name__ == "__main__":
    print(write_licenses())
