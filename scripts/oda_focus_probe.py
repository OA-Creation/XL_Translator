"""真机量「转换图纸时 ODA 会不会抢到前台 / 露出窗口」。

在 macOS / Windows 的 GitHub 运行器上跑（.github/workflows/oda-focus-probe.yml）：从 ODA 官网
装一份到临时目录，先让另一个程序待在前台，再用几种启动方式各转一张小图纸，转换期间每
几十毫秒看一次前台是谁、ODA 有没有可见窗口。每种方式打一行结果，最后写 JSON 报告。

    python scripts/oda_focus_probe.py --report oda-focus.json [--strict]

--strict：软件实际用的那种方式（SubprocessCadConverter）抢了前台（Windows 上还有露了窗口）就退出 1。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---- 看前台 ----

_MAC_WATCH_SWIFT = r"""
import AppKit
import CoreGraphics
// 每 15 ms 看一次：前台程序、ODA 的屏上窗口（位置大小、透明度、在所有普通窗口里排第几）。
// 有变化才打一行，标准输入关掉就退出。
var last = ""
setvbuf(stdout, nil, _IOLBF, 0)
DispatchQueue.global().async { while readLine() != nil {}; exit(0) }
while true {
  let front = NSWorkspace.shared.frontmostApplication?.localizedName ?? ""
  var parts: [String] = []
  let opts = CGWindowListOption(arrayLiteral: .optionOnScreenOnly, .excludeDesktopElements)
  if let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] {
    var rank = 0
    for w in list {
      let layer = w[kCGWindowLayer as String] as? Int ?? 0
      if layer != 0 { continue }
      rank += 1
      let owner = w[kCGWindowOwnerName as String] as? String ?? ""
      if owner.contains("ODA") || owner == "TextEdit" {
        let b = w[kCGWindowBounds as String] as? [String: Any] ?? [:]
        let alpha = w[kCGWindowAlpha as String] as? Double ?? -1
        parts.append("\(owner)#\(rank) \(b["Width"] ?? 0)x\(b["Height"] ?? 0)@\(b["X"] ?? 0),\(b["Y"] ?? 0) a=\(alpha)")
      }
    }
  }
  let oda = NSWorkspace.shared.runningApplications.filter { ($0.localizedName ?? "").contains("ODA") }
    .map { "policy=\($0.activationPolicy.rawValue) hidden=\($0.isHidden)" }
  let line = "front=\(front) | \(parts.joined(separator: "; ")) | apps=\(oda)"
  if line != last { print(line); last = line }
  usleep(15000)
}
"""


class MacWatch:
    """一个常驻的 swift 小程序采样，比每次起 lsappinfo 快得多，不会漏掉一闪而过的前台切换。"""

    def __init__(self, binary: Path, shot: Path | None) -> None:
        self.binary = binary
        self.shot = shot
        self.lines: list[str] = []

    def __enter__(self) -> Self:
        self.process = subprocess.Popen([str(self.binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.t0 = time.monotonic()

        def read() -> None:
            for line in iter(self.process.stdout.readline, ""):  # type: ignore[union-attr]
                self.lines.append(f"{time.monotonic() - self.t0:.2f}s {line.strip()}")

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        time.sleep(0.5)
        if self.shot is not None:
            self.shooter = threading.Thread(target=self._shoot, daemon=True)
            self.shooter.start()
        return self

    def _shoot(self) -> None:
        # 转换开始后约 0.8 秒截一张全屏，看 ODA 窗口是不是真的盖在前台程序上面。
        time.sleep(1.3)
        subprocess.run(["screencapture", "-x", str(self.shot)], check=False, timeout=20)

    def __exit__(self, *_: object) -> None:
        time.sleep(0.5)
        self.process.stdin.close()  # type: ignore[union-attr]
        self.process.wait(timeout=10)
        self.reader.join(timeout=5)
        self.fronts = [line.split(" | ")[0] for line in self.lines]
        self.lines = [line.split(" | apps=")[0] for line in self.lines]

    def stole(self) -> bool:
        return any("ODA" in line.split(" | ")[0] for line in self.lines)

    def windows(self) -> list[str]:
        return sorted({line.split(" | ")[1] for line in self.lines if "ODA" in line.split(" | ")[1]})


def _mac_watch_binary(work: Path) -> Path:
    source = work / "oda_watch.swift"
    binary = work / "oda_watch"
    source.write_text(_MAC_WATCH_SWIFT, encoding="utf-8")
    subprocess.run(["swiftc", "-O", str(source), "-o", str(binary)], check=True)
    return binary


def _win_sampler() -> Callable[[], dict[str, Any]]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def exe_of(pid: int) -> str:
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return Path(buffer.value).name
            return ""
        finally:
            kernel32.CloseHandle(handle)

    def sample() -> dict[str, Any]:
        visible: list[str] = []

        def callback(hwnd: int, _: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                name = exe_of(pid.value)
                if "ODA" in name.upper():
                    title = ctypes.create_unicode_buffer(256)
                    user32.GetWindowTextW(hwnd, title, 256)
                    visible.append(f"{name}:{title.value!r}")
            return True

        user32.EnumWindows(enum_proc(callback), 0)
        front = user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        if front:
            user32.GetWindowThreadProcessId(front, ctypes.byref(pid))
        return {"front": exe_of(pid.value) if front else "", "windows": visible}

    return sample


class Watch:
    """转换期间后台不停采样，记下前台出现过谁、ODA 露过什么窗口。"""

    def __init__(self, sample: Callable[[], dict[str, Any]]) -> None:
        self.sample = sample
        self.fronts: list[str] = []
        self.windows: set[str] = set()
        self.kinds: set[str] = set()
        self.count = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                data = self.sample()
            except Exception as exc:  # noqa: BLE001 - probe only
                data = {"error": repr(exc)}
            self.count += 1
            front = str(data.get("front") or "")
            if not self.fronts or self.fronts[-1] != front:
                self.fronts.append(front)
            self.windows.update(data.get("windows") or [])
            self.kinds.update(data.get("kinds") or [])
            time.sleep(0.02)

    def __enter__(self) -> Self:
        self._thread.start()
        time.sleep(0.3)
        return self

    def __exit__(self, *_: object) -> None:
        time.sleep(0.5)
        self._stop.set()
        self._thread.join()

    def stole(self) -> bool:
        return any("ODA" in front.upper() for front in self.fronts)


# ---- 各种启动方式 ----

def _convert_with(runner: Callable[[list[str]], None], sample_dxf: Path, work: Path, version: str) -> bool:
    """按 SubprocessCadConverter._run 的参数格式转一张图：DXF → DWG。"""
    in_dir = Path(tempfile.mkdtemp(prefix="in-", dir=work))
    out_dir = Path(tempfile.mkdtemp(prefix="out-", dir=work))
    shutil.copy2(sample_dxf, in_dir / sample_dxf.name)
    runner([str(in_dir), str(out_dir), version, "DWG", "0", "1"])
    produced = out_dir / f"{sample_dxf.stem}.dwg"
    return produced.is_file() and produced.read_bytes()[:4] == b"AC10"


def _app_code_runner(executable: Path) -> Callable[[list[str]], None]:
    """软件实际用的那条路：SubprocessCadConverter。"""

    def app_code(args: list[str]) -> None:
        from core.formats.cad.cad_translation import SubprocessCadConverter

        converter = SubprocessCadConverter(executable, timeout=180)
        sample = Path(args[0]) / next(iter(os.listdir(args[0])))
        converter.dxf_to_dwg(sample, Path(args[1]) / f"{sample.stem}.dwg")

    return app_code


def _mac_variants(executable: Path) -> dict[str, Callable[[list[str]], None]]:
    def direct(args: list[str]) -> None:
        # 对照：直接运行 ODA 本体（不经 open -g），会抢到前台。
        subprocess.run([str(executable), *args], check=True, timeout=180, capture_output=True)

    return {"app_code": _app_code_runner(executable), "direct exec (control)": direct}


def _win_variants(executable: Path) -> dict[str, Callable[[list[str]], None]]:
    def plain(args: list[str]) -> None:
        # 对照：不带隐藏窗口参数直接运行，会弹窗抢前台。
        subprocess.run([str(executable), *args], check=True, timeout=180, capture_output=True)

    return {"app_code": _app_code_runner(executable), "plain (control)": plain}


def _bring_other_app_forward() -> None:
    if sys.platform == "darwin":
        subprocess.run(["open", "-a", "TextEdit"], check=False)
        time.sleep(3)
        subprocess.run(["osascript", "-e", 'tell application "TextEdit" to activate'], check=False, timeout=20)
        time.sleep(1)
    else:
        subprocess.Popen(["notepad.exe"])
        time.sleep(2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", default="oda-focus.json")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--shots", default="oda-focus-shots")
    options = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    os.environ["TRANSLATOR_APP_DATA_DIR"] = tempfile.mkdtemp(prefix="oda-focus-")
    from core.formats.cad import oda_component_install as oda
    from core.formats.cad.cad_translation import DWG_DEFAULT_OUTPUT

    info = oda.install()
    executable = oda.installed_executable()
    assert executable is not None
    print(f"ODA installed: {info}")
    work = Path(tempfile.mkdtemp(prefix="oda-focus-work-"))
    sample = work / "focus-sample.dxf"
    sample.write_text(oda._SAMPLE_DXF, encoding="ascii")

    shots = Path(options.shots)
    shots.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        binary = _mac_watch_binary(work)
        variants = _mac_variants(executable)
    else:
        sample_fn = _win_sampler()
        variants = _win_variants(executable)

    results: list[dict[str, Any]] = []
    for name, runner in variants.items():
        for round_no in range(options.rounds):
            _bring_other_app_forward()
            started = time.monotonic()
            error = ""
            if sys.platform == "darwin":
                slug = "".join(ch if ch.isalnum() else "_" for ch in name)
                watch: Any = MacWatch(binary, shots / f"{slug}_{round_no}.png")
            else:
                watch = Watch(sample_fn)
            with watch:
                try:
                    ok = _convert_with(runner, sample, work, DWG_DEFAULT_OUTPUT)
                except Exception as exc:  # noqa: BLE001 - probe only
                    ok, error = False, repr(exc)[-400:]
            row = {
                "variant": name, "round": round_no, "converted": ok, "error": error,
                "seconds": round(time.monotonic() - started, 2),
                "stole_front": watch.stole(),
                "oda_windows": watch.windows() if sys.platform == "darwin" else sorted(watch.windows),
                "trace": getattr(watch, "lines", None) or watch.fronts,
            }
            results.append(row)
            print(json.dumps(row, ensure_ascii=False))
    Path(options.report).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    app_rows = [row for row in results if row["variant"] == "app_code"]
    # Windows：不许抢前台，也不许露窗口。macOS：不许抢前台；ODA 转换时会在前台程序后面画出
    # 自己的窗口，外面藏不掉（它转换时不处理任何事件），这一项只记录不判失败。
    bad = [row for row in app_rows if not row["converted"] or row["stole_front"]
           or (sys.platform != "darwin" and row["oda_windows"])]
    print("APP CODE:", "BAD" if bad else "OK")
    return 1 if options.strict and bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
