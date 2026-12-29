"""Update a published old Translator to the newest release inside the app, in a disposable macOS VM.

Runs INSIDE the virtual machine, never on a person's Mac: it trusts a test certificate and
opens the app in front. Buttons are pressed through the macOS accessibility interface.
Made-up data only. See README.md next to this file.
"""
import argparse
import json
import os
import plistlib
import re
import signal
import subprocess
import time
from pathlib import Path

from ApplicationServices import (
    AXIsProcessTrusted, AXUIElementCopyAttributeValue, AXUIElementCreateApplication, AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
)

from common import (
    PROXY, REPO, TARGET, Engine, compare, fetch_release, probe, read_log, report, seed, start_model, start_proxy, step, use_kept_key,
    wait_for_quota, wait_until_gone,
)

APP = Path("/Applications/Translator.app")
SIDECAR = APP / "Contents/Resources/sidecar/translator-sidecar/translator-sidecar"
BINARY = str(APP / "Contents/MacOS/")
FAILED = "无法自动更新|下载失败|安装失败"


def run(*command: str, check: bool = True) -> str:
    done = subprocess.run(command, capture_output=True, text=True)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(command)[:200]}: {done.stderr[:400]}")
    return (done.stdout + done.stderr).strip()


def require_disposable_vm() -> None:
    """Refuse to run on real hardware or where the app already has data."""
    model = run("sysctl", "-n", "hw.model")
    if not model.startswith("VirtualMac"):
        raise SystemExit(f"refused: this is {model}, not a virtual machine")
    if (Path.home() / "Library/Application Support/Translator").exists() or APP.exists():
        raise SystemExit("refused: Translator or its data is already here; clone a clean machine")


def bundle_version() -> str:
    try:
        return plistlib.loads((APP / "Contents/Info.plist").read_bytes())["CFBundleShortVersionString"]
    except (OSError, ValueError, KeyError):
        return ""


def app_pids() -> list[int]:
    return [int(p) for p in run("pgrep", "-f", f"^{BINARY}", check=False).split() if p.isdigit()]


def stop_app() -> None:
    for pid in app_pids():
        os.kill(pid, signal.SIGTERM)
    end = time.time() + 40
    while app_pids() and time.time() < end:
        time.sleep(1)
    for pid in app_pids():
        os.kill(pid, signal.SIGKILL)
        report["forced_close"] = True


class StandaloneEngine(Engine):
    """The engine of the installed app, started alone while the window is closed, with the app's own data folder."""

    def __init__(self):
        if app_pids():
            raise RuntimeError("close the window first; two engines must not share the data folder")
        self.process = subprocess.Popen([str(SIDECAR)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=str(SIDECAR.parent),
                                        env={**os.environ, "TRANSLATOR_SIDECAR_PARENT_PID": str(os.getpid())})
        match = re.search(r"PORT=(\d+) TOKEN=(\S+)", self.process.stdout.readline())
        if not match:
            raise RuntimeError("the engine did not start")
        self.base, self.token = f"http://127.0.0.1:{match.group(1)}", match.group(2)
        for attempt in range(40):
            try:
                self.api("GET", "/api/settings")
                return
            except OSError:
                time.sleep(0.5)
        raise RuntimeError("the engine did not answer")

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.process.terminate()
        self.process.wait(timeout=40)


# ---------- the window, through accessibility ----------
def squeeze(text: str) -> str:
    """Newer versions wrap Chinese by word, so accessibility hands the text out in pieces; compare without spaces."""
    return re.sub(r"\s+", "", text)


def attribute(element, name: str):
    code, value = AXUIElementCopyAttributeValue(element, name, None)
    return value if code == 0 else None


class Window:
    def __init__(self, wait: float = 90):
        end = time.time() + wait
        while time.time() < end:
            pids = app_pids()
            if pids:
                self.pid = pids[0]
                self.root = AXUIElementCreateApplication(self.pid)
                AXUIElementSetAttributeValue(self.root, "AXManualAccessibility", True)
                if attribute(self.root, "AXWindows") and len(self.text()) > 40:
                    return
            time.sleep(1)
        raise TimeoutError("the app window did not appear")

    def elements(self):
        stack = list(attribute(self.root, "AXWindows") or [])
        count = 0
        while stack and count < 6000:
            element = stack.pop()
            count += 1
            yield element
            stack.extend(reversed(list(attribute(element, "AXChildren") or [])))

    def text(self) -> str:
        found = []
        for element in self.elements():
            for name in ("AXValue", "AXTitle", "AXDescription"):
                value = attribute(element, name)
                if isinstance(value, str) and value.strip():
                    found.append(value.strip())
        return "\n".join(found)

    def label(self, element, depth: int = 0) -> str:
        for name in ("AXTitle", "AXDescription"):
            value = attribute(element, name)
            if isinstance(value, str) and value.strip():
                return squeeze(value)
        value = attribute(element, "AXValue")
        if isinstance(value, str) and value.strip():
            return squeeze(value)
        if depth > 6:
            return ""
        return "".join(self.label(child, depth + 1) for child in attribute(element, "AXChildren") or [])

    def click(self, label: str, wait: float = 40) -> None:
        end = time.time() + wait
        while time.time() < end:
            matches = [e for e in self.elements()
                       if attribute(e, "AXRole") in ("AXButton", "AXLink", "AXRadioButton", "AXMenuItem")
                       and self.label(e) == label and attribute(e, "AXEnabled") is not False]
            if matches and AXUIElementPerformAction(matches[-1], "AXPress") == 0:
                return
            time.sleep(1)
        raise TimeoutError(f"no control 「{label}」; page: {self.text()[:1500]}")

    def wait_text(self, pattern: str, wait: float) -> str:
        end = time.time() + wait
        while time.time() < end:
            match = re.search(pattern, squeeze(self.text()))
            if match:
                return match.group(0)
            time.sleep(1)
        raise TimeoutError(f"text /{pattern}/ did not show; page: {self.text()[:1500]}")


def shot(path: Path) -> None:
    run("screencapture", "-x", str(path), check=False)


def open_app() -> Window:
    run("open", "-a", str(APP))
    return Window()


def open_about(window: Window) -> None:
    if "更新与关于" not in squeeze(window.text()):
        window.click("设置")
        time.sleep(2)
    window.click("更新与关于")
    time.sleep(2)


def check_now(window: Window, live: bool = False) -> None:
    """The button is called 重新检查 once a check has been made, also by the app itself at start."""
    if live:
        wait_for_quota()
    for label in ("检查更新", "重新检查"):
        try:
            window.click(label, 5)
            return
        except TimeoutError:
            continue


def signature(label: str) -> None:
    verify = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(APP)], capture_output=True, text=True)
    gate = subprocess.run(["spctl", "-a", "-vv", str(APP)], capture_output=True, text=True)
    step(f"{label}: signature is intact", verify.returncode == 0, verify.stderr[-300:])
    step(f"{label}: macOS accepts the app", gate.returncode == 0 and "Notarized Developer ID" in gate.stderr,
         [line for line in gate.stderr.splitlines() if "source=" in line or "accepted" in line or "rejected" in line])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--mode", choices=("update", "counter", "live", "rehearse"), required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    require_disposable_vm()
    if not AXIsProcessTrusted():
        raise SystemExit("refused: no accessibility right in this machine; see README.md, section 'If something stops'")
    out = Path(args.out).resolve()
    work = Path.home() / "e2e-work"
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    report.update(version=args.version, mode=args.mode, system="macOS " + run("sw_vers", "-productVersion"))
    log, mode_file = out / "proxy_log.jsonl", work / "mode.txt"
    mode_file.write_text("normal")
    live = args.mode in ("live", "rehearse")  # no proxy; the installer was fetched before the deletion
    name = f"Translator_macOS_arm64_{args.version}.dmg"
    image = work / name if live else fetch_release(args.version, work, name)
    if args.mode == "live" and not wait_until_gone(args.version, 0):
        return 1

    start_model()
    proxy = None
    if not live:
        proxy, authority, bundle = start_proxy(out, work, log, mode_file)
        # the command from the mitmproxy manual; if macOS asks for a person here, the test stops
        trusted = subprocess.run(["sudo", "security", "add-trusted-cert", "-d", "-p", "ssl", "-p", "basic", "-k",
                                  "/Library/Keychains/System.keychain", str(authority)], capture_output=True, text=True, timeout=60)
        if not step("macOS took the test certificate", trusted.returncode == 0, trusted.stderr[-300:]):
            return 1
        step("test certificate added to the system store", subprocess.run(["security", "verify-cert", "-l", "-c", str(authority)], capture_output=True).returncode == 0)
        for name, value in {"HTTPS_PROXY": f"http://127.0.0.1:{PROXY}", "NO_PROXY": "127.0.0.1,localhost", "SSL_CERT_FILE": str(bundle)}.items():
            run("launchctl", "setenv", name, value)  # every app opened later in this login reads these, also after a restart
            os.environ[name] = value

        base = f"https://github.com/{REPO}/releases/download"
        step("proxy answers 404 for the old installer", probe(f"{base}/v{args.version}/Translator_macOS_arm64_{args.version}.app.tar.gz") == 404)
        step("proxy lets the new release through", probe(f"{base}/v{TARGET}/Translator_macOS_arm64_{TARGET}.dmg.sha256") == 200)

    mount = work / "mount"
    run("hdiutil", "attach", str(image), "-nobrowse", "-readonly", "-mountpoint", str(mount))
    run("ditto", str(mount / "Translator.app"), str(APP))
    run("hdiutil", "detach", str(mount))
    if not step("old version installed", bundle_version() == args.version, bundle_version()):
        return 1
    signature("old version")

    # first start by the window, so that the app makes its own data folder; then made-up data with the window closed
    open_app()
    step("old version starts", True)
    stop_app()
    with StandaloneEngine() as engine:
        before, task = seed(engine, work, out)

    try:
        window = open_app()
        open_about(window)
        check_now(window, live)
        window.wait_text("下载并安装", 60)
        shot(out / "1_offered.png")
        shown = re.findall(r"当前版本.{0,30}", squeeze(window.text()))[:2]
        step(f"old version offers {TARGET}", TARGET in " ".join(shown), shown)
        python_check = [r for r in read_log(log) if r.get("client") == "python-check"]
        if not live:
            step("proxy saw the Python update check", any(r["host"] == "api.github.com" and r["status"] in (200, 301) for r in python_check), python_check[-3:])
        old_pids = app_pids()

        if args.mode == "counter":
            mode_file.write_text("block-all")
            window.click("下载并安装")
            message = window.wait_text(FAILED, 120)
            shot(out / "2_blocked_all.png")
            step("counter-test, every new file blocked: fails with a message", True, message)
            mode_file.write_text("block-exe")
            window.click("重试")
            time.sleep(3)
            message = window.wait_text(FAILED, 120)
            shot(out / "3_blocked_installer.png")
            step("counter-test, only the new installer blocked: fails with a message", message == "下载失败", message)
            stopped = [r for r in read_log(log) if r.get("blocked") == "counter-test" and r["client"] != "probe"]
            step("the blocked requests came from the updater, through the proxy", len(stopped) >= 2, [[r["mode"], r["agent"], r["path"]] for r in stopped])
            stop_app()
            open_app()
            shot(out / "4_after_restart.png")
            step("old version still starts after the failed update", bundle_version() == args.version, bundle_version())
            stop_app()
            with StandaloneEngine() as engine:
                compare(before, engine.snapshot(task), "after the failed update")
        else:
            window.click("下载并安装")
            window.wait_text(f"已安装完成|{FAILED}", 300)
            shot(out / "2_installed.png")
            if not step(f"installed version is {TARGET}", bundle_version() == TARGET, {"version": bundle_version(), "page": window.text()[-800:]}):
                return 1
            signature("new version")
            window.click("立即重启")
            end = time.time() + 90
            while time.time() < end and (not app_pids() or set(app_pids()) & set(old_pids)):
                time.sleep(1)
            step("the app restarted by itself", bool(app_pids()) and not set(app_pids()) & set(old_pids), {"old": old_pids, "new": app_pids()})
            window = Window()
            open_about(window)
            check_now(window, live)
            time.sleep(8)
            shot(out / "3_about_new.png")
            shown = squeeze(window.text())
            step("the app itself shows the new version, and nothing newer", TARGET in shown and "已是最新" in shown, re.findall(r"当前版本.{0,30}", shown)[:2])
            updater = [r for r in read_log(log) if r.get("client") == "tauri-updater"]
            if not live:
                step("proxy saw the updater fetch latest.json and the update file",
                 any(r["path"].endswith("latest.json") for r in updater) and any(r["path"].endswith(f"{TARGET}.app.tar.gz") for r in updater),
                 [[r["agent"], r["host"], r["path"], r["status"]] for r in updater])
            stop_app()
            with StandaloneEngine() as engine:
                compare(before, engine.snapshot(task), "after the update")
                use_kept_key(engine, work)
        seen = read_log(log)
        old = [r for r in seen if r.get("blocked") == "old-release" and r["client"] != "probe"]
        if not live:
            step("the app asked for no file of an old release", not old, old)
        problems = [r for r in seen if r.get("tls_failed") or r.get("error")]
        if not live:
            step("no refused certificate or proxy error", not problems, problems[:6])
    except Exception as error:  # noqa: BLE001 - keep evidence, then fail
        step("run finished", False, f"{type(error).__name__}: {error}")
        for r in read_log(log)[-12:]:
            print("  request", r.get("client"), r.get("status"), r.get("host"), r.get("path"), r.get("error", ""), flush=True)
        shot(out / "error.png")
    finally:
        report["requests"] = [f"{r.get('client')} {r.get('status')} {r.get('blocked') or '-'} {r.get('host')}{r.get('path')}" for r in read_log(log)]
        print("\n".join(report["requests"]))
        stop_app()
        if proxy:
            proxy.terminate()
        report["passed"] = all(s["ok"] for s in report["steps"])
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), "utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        print("RESULT", "PASSED" if code == 0 else "FAILED", flush=True)
    os._exit(code)
