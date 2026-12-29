"""Update a published old Translator to the newest release inside the app, on a clean Windows runner.

The published installer is used unchanged. Real buttons are pressed through the WebView2
debugging port, which WebView2 opens because of an environment variable. Made-up data only.
"""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import websocket

from common import (
    PROXY, REPO, TARGET, Engine, compare, direct, fetch_release, model_log, probe, read_log, report, seed, start_model, start_proxy, step, use_kept_key,
    wait_for_quota, wait_until_gone,
)

CDP = 9222
INSTALL_DIR = Path(os.environ["LOCALAPPDATA"]) / "Translator"
EXE = INSTALL_DIR / "Translator.exe"
# ---------- the app: window (debugging port) and engine (its local API) ----------
class Page:
    def __init__(self, wait: float):
        end = time.time() + wait
        while True:
            try:
                targets = json.load(direct(f"http://127.0.0.1:{CDP}/json"))
                target = next(t for t in targets if t["type"] == "page" and "tauri" in t["url"])
                self.ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=30, suppress_origin=True,
                                                      http_no_proxy=["127.0.0.1"])
                self.number = 0
                break
            except (OSError, StopIteration, ValueError, websocket.WebSocketException):
                if time.time() > end:
                    raise TimeoutError("the app window did not open its debugging port") from None
                time.sleep(1)

    def call(self, method: str, **params):
        self.number += 1
        self.ws.send(json.dumps({"id": self.number, "method": method, "params": params}))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == self.number:
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message["result"]

    def js(self, code: str):
        result = self.call("Runtime.evaluate", expression=code, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(str(result["exceptionDetails"])[:400])
        return result["result"].get("value")

    def text(self) -> str:
        return self.js("document.body.innerText") or ""

    def shot(self, path: Path) -> None:
        path.write_bytes(base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"]))

    def click(self, label: str, wait: float = 40) -> str:
        """Press the visible control with exactly this label with real mouse events."""
        find = """(label => {
          const seen = [...document.querySelectorAll('button,a,[role=button],[role=tab],li,nav *,.side-item,span,div')].filter(e => {
            const r = e.getBoundingClientRect();
            return !e.disabled && r.width && r.height && e.innerText && e.innerText.trim().split('\\n')[0].trim() === label });
          seen.reverse();
          const real = seen.filter(x => x.matches('button,a,[role=button],[role=tab]'));
          const e = real.find(x => x.closest('dialog,[role=dialog],.modal')) || real[real.length - 1] || seen[0] || null;
          if (!e) return null;
          e.scrollIntoView({block: 'center'});
          const r = e.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;
          const hit = document.elementFromPoint(x, y);
          window.__e2e = e;
          return {x, y, reach: !!hit && (e.contains(hit) || hit.contains(e))};
        })(%s)""" % json.dumps(label)
        end = time.time() + wait
        while time.time() < end:
            spot = self.js(find)
            if spot:
                if spot["reach"]:
                    for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                        self.call("Input.dispatchMouseEvent", type=kind, x=spot["x"], y=spot["y"], button="left", clickCount=1)
                    return "mouse"
                self.js("window.__e2e.click()")
                return "script (covered)"
            time.sleep(0.5)
        raise TimeoutError(f"no visible control 「{label}」; page: {self.text()[:1200]}")

    def wait_text(self, pattern: str, wait: float) -> str:
        end = time.time() + wait
        while time.time() < end:
            match = re.search(pattern, self.text())
            if match:
                return match.group(0)
            time.sleep(0.5)
        raise TimeoutError(f"text /{pattern}/ did not show; page: {self.text()[:1200]}")


class App(Engine):
    def __init__(self, wait: float = 120):
        self.page = Page(wait)
        end = time.time() + wait
        while True:
            try:
                info = self.page.js("window.__TAURI_INTERNALS__.invoke('sidecar_info')")
                self.base, self.token = f"http://127.0.0.1:{info['port']}", info["token"]
                self.api("GET", "/api/settings")
                return
            except (RuntimeError, OSError, TypeError):
                if time.time() > end:
                    raise
                time.sleep(1)

# ---------- system ----------
def shell(command: str) -> str:
    return subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True).stdout.strip()


def exe_version() -> str:
    return shell(f"(Get-Item '{EXE}').VersionInfo.ProductVersion")


def app_pids() -> list[str]:
    return shell("(Get-Process Translator -ErrorAction SilentlyContinue).Id").split()


def stop_app() -> None:
    subprocess.run(["taskkill", "/IM", "Translator.exe"], capture_output=True)
    end = time.time() + 40
    while app_pids() and time.time() < end:
        time.sleep(1)
    if app_pids():
        subprocess.run(["taskkill", "/F", "/T", "/IM", "Translator.exe"], capture_output=True)
        report["forced_close"] = True


def diagnose(out: Path) -> None:
    print("processes:\n" + shell("Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'Translator|translator|msedgewebview2|setup' } | ForEach-Object { $_.Name + ' ' + $_.CommandLine }")[:6000])
    print("webview2:", shell("(Get-ItemProperty 'HKLM:\\SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}').pv"))
    print("ports:", shell(f"Get-NetTCPConnection -LocalPort {CDP} -ErrorAction SilentlyContinue | Out-String"))
    try:
        print("targets:", direct(f"http://127.0.0.1:{CDP}/json").read().decode()[:1500])
    except OSError as error:
        print("targets:", error)
    shell("Add-Type -AssemblyName System.Windows.Forms,System.Drawing; $b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
          "$i=New-Object System.Drawing.Bitmap $b.Width,$b.Height; [System.Drawing.Graphics]::FromImage($i).CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size); "
          f"$i.Save('{out / 'desktop.png'}')")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--mode", choices=("update", "counter", "live", "rehearse"), required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    out = Path(args.out).resolve()
    work = out.parent / "e2e-work"
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    report.update(version=args.version, mode=args.mode, system=shell("(Get-CimInstance Win32_OperatingSystem).Caption"))
    log, mode_file = out / "proxy_log.jsonl", work / "mode.txt"
    mode_file.write_text("normal")
    live = args.mode in ("live", "rehearse")  # no proxy; the installer was fetched before the deletion
    name = f"Translator_Windows_x64_{args.version}_Setup.exe"
    installer = work / name if live else fetch_release(args.version, work, name)
    if args.mode == "live" and not wait_until_gone(args.version, 0):
        return 1

    start_model()

    proxy = None
    app_env = {"WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": f"--remote-debugging-port={CDP}"}
    if not live:
        proxy, authority, bundle = start_proxy(out, work, log, mode_file)
        trusted = subprocess.run(["certutil", "-addstore", "-f", "Root", str(authority)], capture_output=True, text=True)
        step("test certificate added to the system store", trusted.returncode == 0)
        app_env.update({"HTTPS_PROXY": f"http://127.0.0.1:{PROXY}", "NO_PROXY": "127.0.0.1,localhost", "SSL_CERT_FILE": str(bundle)})
        os.environ["SSL_CERT_FILE"] = str(bundle)
    for name, value in app_env.items():  # the installer reopens the app through the desktop shell, which reads these
        shell(f"[Environment]::SetEnvironmentVariable('{name}', '{value}', 'User')")
    arguments = app_env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"]
    for hive in ("HKLM", "HKCU"):  # an elevated app ignores the environment variable, not the machine policy
        subprocess.run(["reg", "add", rf"{hive}\Software\Policies\Microsoft\Edge\WebView2\AdditionalBrowserArguments",
                        "/v", "Translator.exe", "/t", "REG_SZ", "/d", arguments, "/f"], capture_output=True)

    old_url = f"https://github.com/{REPO}/releases/download/v{args.version}/Translator_Windows_x64_{args.version}_Setup.exe"
    if not live:
        step("proxy answers 404 for the old installer", probe(old_url) == 404)
        step("proxy lets the new release through", probe(f"https://github.com/{REPO}/releases/download/v{TARGET}/Translator_Windows_x64_{TARGET}_Setup.exe.sha256") == 200)

    installed = subprocess.run([str(installer), "/S"]).returncode
    end = time.time() + 90
    while not EXE.exists() and time.time() < end:
        time.sleep(1)
    time.sleep(3)
    if not step("old version installed", EXE.exists() and exe_version().startswith(args.version), {"code": installed, "version": exe_version()}):
        return 1

    def start() -> App:
        subprocess.Popen([str(EXE)], env={**os.environ, **app_env}, cwd=str(INSTALL_DIR))
        try:
            return App(75)
        except TimeoutError:
            diagnose(out)
            raise

    app = start()
    step("old version starts", True, app.api("GET", "/api/updates/state"))

    before, task = seed(app, work, out)

    # the button a user presses
    app.page.call("Page.reload")
    time.sleep(6)
    app = App()
    page = app.page
    pressed = {}

    def open_about():
        for _ in range(3):
            if "更新与关于" in page.text():
                break
            page.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
            pressed["设置"] = page.click("设置")
            time.sleep(1.5)
        pressed["更新与关于"] = page.click("更新与关于")
        time.sleep(1.5)

    def check_now():
        """The button is called 重新检查 once a check has been made, also by the app itself at start."""
        if live:
            wait_for_quota()
        for label in ("检查更新", "重新检查"):
            try:
                pressed[label] = page.click(label, 5)
                return
            except TimeoutError:
                continue

    try:
        open_about()
        check_now()
        page.wait_text("下载并安装", 60)
        offered = page.text()
        page.shot(out / "1_offered.png")
        step(f"old version offers {TARGET}", TARGET in offered, {"pressed": dict(pressed), "shown": re.findall("当前版本：.*", offered)})
        seen = read_log(log)
        if not live:
            step("proxy saw the Python update check", any(r.get("client") == "python-check" and r["host"] == "api.github.com" and r["status"] in (200, 301) for r in seen),
             [r for r in seen if r.get("client") == "python-check"][-3:])

        def press_install(label: str):
            pressed[label] = page.click(label)
            pressed["仍然安装"] = page.click("仍然安装")

        if args.mode == "counter":
            mode_file.write_text("block-all")
            press_install("下载并安装")
            message = page.wait_text("无法自动更新|下载失败|安装失败", 120)
            page.shot(out / "2_blocked_all.png")
            step("counter-test, every new file blocked: fails with a message", True, message)
            mode_file.write_text("block-exe")
            press_install("重试")
            time.sleep(2)
            message = page.wait_text("无法自动更新|下载失败|安装失败", 120)
            page.shot(out / "3_blocked_installer.png")
            step("counter-test, only the new installer blocked: fails with a message", message == "下载失败", message)
            seen = read_log(log)
            stopped = [r for r in seen if r.get("blocked") == "counter-test" and r["client"] != "probe"]
            step("the blocked requests came from the updater, through the proxy", len(stopped) >= 2, [[r["mode"], r["agent"], r["path"]] for r in stopped])
            step("version unchanged", exe_version().startswith(args.version), exe_version())
            stop_app()
            app = start()
            app.page.shot(out / "4_after_restart.png")
            step("old version still starts after the failed update", True, app.api("GET", "/api/updates/state"))
            compare(before, app.snapshot(task), "after the failed update")
        else:
            old_pids = app_pids()
            press_install("下载并安装")
            print("pressed", pressed, flush=True)
            end, last = time.time() + 300, ""
            while time.time() < end:
                pids = app_pids()
                if pids and not set(pids) & set(old_pids) and exe_version().startswith(TARGET):
                    break
                try:
                    last = page.text()[-1500:]
                except Exception:  # noqa: BLE001 - the window closes during the update
                    pass
                time.sleep(2)
            version = exe_version()
            pids = app_pids()
            if not step(f"installed version is {TARGET}", version.startswith(TARGET), {"version": version, "last page text": "" if version.startswith(TARGET) else last}):
                return 1
            step("the installer reopened the app by itself", bool(pids) and not set(pids) & set(old_pids), {"old": old_pids, "new": pids})
            try:
                app = App(60)
                report["reopened_window_checked"] = True
            except TimeoutError:
                report["reopened_window_checked"] = False
                stop_app()
                app = start()
            time.sleep(4)
            app.page.shot(out / "2_after_update.png")
            compare(before, app.snapshot(task), "after the update")
            use_kept_key(app, work)
            page = app.page
            open_about()
            check_now()
            time.sleep(8)
            page.shot(out / "3_about_new.png")
            shown = page.wait_text("当前版本：.*", 20)
            step("the app itself shows the new version, and nothing newer", f"当前版本：{TARGET}" in shown and "已是最新" in page.text(), shown)
            seen = read_log(log)
            updater = [r for r in seen if r.get("client") == "tauri-updater"]
            if not live:
                step("proxy saw the updater fetch latest.json and the installer",
                 any(r["path"].endswith("latest.json") for r in updater) and any(r["path"].endswith(f"{TARGET}_Setup.exe") for r in updater),
                 [[r["agent"], r["host"], r["path"], r["status"]] for r in updater])
        seen = read_log(log)
        old = [r for r in seen if r.get("blocked") == "old-release" and r["client"] != "probe"]
        if not live:
            step("the app asked for no file of an old release", not old, old)
            step("no refused certificate or proxy error", not [r for r in seen if r.get("tls_failed") or r.get("error")], [r for r in seen if r.get("tls_failed") or r.get("error")][:6])
    except Exception as error:  # noqa: BLE001 - keep evidence, then fail
        step("run finished", False, f"{type(error).__name__}: {error}")
        for r in read_log(log)[-12:]:
            print("  request", r.get("client"), r.get("status"), r.get("host"), r.get("path"), r.get("error", ""), flush=True)
        try:
            page.shot(out / "error.png")
        except Exception:  # noqa: BLE001
            pass
    finally:
        report["requests"] = [f"{r.get('client')} {r.get('status')} {r.get('blocked') or '-'} {r.get('host')}{r.get('path')}" for r in read_log(log)]
        print("\n".join(report["requests"]))
        stop_app()
        if proxy:
            proxy.terminate()
        report["passed"] = all(s["ok"] for s in report["steps"])
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), "utf-8")
        (out / "model_requests.json").write_text(json.dumps(model_log, ensure_ascii=False, indent=1), "utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        print("RESULT", "PASSED" if code == 0 else "FAILED", flush=True)
        sys.stdout.flush()
    os._exit(code)
