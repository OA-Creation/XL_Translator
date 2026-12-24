"""Update a published old Translator to the newest release inside the app, on a clean Windows runner.

The published installer is used unchanged. Real buttons are pressed through the WebView2
debugging port, which WebView2 opens because of an environment variable. Made-up data only.
"""
import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import certifi
import websocket

REPO = "OA-Creation/XL_Translator"
TARGET = "11.5.1"
CDP, PROXY, MODEL = 9222, 8899, 18080
KEY = "made-up-placeholder-not-a-real-key"
SOURCES = {"a": ["检查主电机轴承温度", "记录润滑油的液位"], "b": ["更换空气过滤器", "清洁设备外壳"]}
NOTE = "自编的升级测试要求"
INSTALL_DIR = Path(os.environ["LOCALAPPDATA"]) / "Translator"
EXE = INSTALL_DIR / "Translator.exe"
report: dict = {"steps": []}


def step(name: str, ok: bool, detail="") -> bool:
    report["steps"].append({"name": name, "ok": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + name + " | " + json.dumps(detail, ensure_ascii=False)[:1500], flush=True)
    return bool(ok)


# ---------- made-up model server ----------
model_log: list[dict] = []


class Model(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.answer({"object": "list", "data": [{"id": "fake-model", "object": "model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        parts = []
        for message in body.get("messages") or []:
            if message.get("role") == "user":
                content = message.get("content")
                parts.append(content if isinstance(content, str) else " ".join(p.get("text", "") for p in content))
        user = "\n".join(parts)
        model_log.append({"key_ok": self.headers.get("Authorization") == f"Bearer {KEY}", "user": user[:700]})
        content = json.dumps({"source_langs": ["zh"]})
        if "OK" in user and len(user) < 200:
            content = "OK"
        else:
            match = re.search(r"(\[\s*\{.*\}\s*\])", user, re.S)
            try:
                items = json.loads(match.group(1)) if match else json.loads(user)
                if isinstance(items, list):
                    content = json.dumps([
                        {"id": item.get("id"), "action": "translate", "translation": translate(item.get("text") or item.get("source") or "")}
                        if isinstance(item, dict) else translate(str(item)) for item in items
                    ])
            except (ValueError, AttributeError):
                pass
        self.answer({"id": "x", "object": "chat.completion", "model": "fake-model",
                     "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
                     "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


ENGLISH = {"检查主电机轴承温度": "Check the temperature of the main motor bearing", "记录润滑油的液位": "Record the lubricating oil level",
           "更换空气过滤器": "Replace the air filter", "清洁设备外壳": "Clean the equipment housing"}


def translate(text: str) -> str:
    return ENGLISH.get(text.strip(), "Sample text")


def make_docx(path: Path, lines: list[str]) -> None:
    ns = 'xmlns="http://schemas.openxmlformats.org/package/2006/'
    word = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", f'<?xml version="1.0" encoding="UTF-8"?><Types {ns}content-types">'
                         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                         f'<Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="{word}"/></Types>')
        archive.writestr("_rels/.rels", f'<?xml version="1.0" encoding="UTF-8"?><Relationships {ns}relationships"><Relationship Id="rId1" '
                         'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        archive.writestr("word/document.xml", '<?xml version="1.0" encoding="UTF-8"?><w:document '
                         'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                         + "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in lines) + "</w:body></w:document>")


# ---------- the app: window (debugging port) and engine (its local API) ----------
def direct(url: str, timeout: float = 5, **kwargs):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(urllib.request.Request(url, **kwargs), timeout=timeout)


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
          const seen = [...document.querySelectorAll('button,a,[role=button],[role=tab],li,nav *')].filter(e => {
            const r = e.getBoundingClientRect();
            return !e.disabled && r.width && r.height && e.innerText && e.innerText.trim().split('\\n')[0].trim() === label });
          const e = seen.reverse().find(x => x.closest('dialog,[role=dialog],.modal')) || seen[seen.length - 1] || null;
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


class App:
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

    def api(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        try:
            with direct(self.base + path, 90, method=method, data=data,
                        headers={"X-Translator-Token": self.token, "Content-Type": "application/json"}) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{method} {path}: {error.code} {error.read()[:400]!r}") from None
        return json.loads(raw) if raw else None

    def translate(self, name: str, work: Path) -> dict:
        source = work / f"sample_{name}.docx"
        make_docx(source, SOURCES[name])
        task = self.api("POST", "/api/tasks", {"surface": "word", "source_path": str(source), "selected_paths": [str(source)],
                                                "source_lang": "zh", "target_lang": "en"})["task_id"]
        end = time.time() + 120
        while time.time() < end:
            status = self.api("GET", f"/api/tasks/{task}")
            if status.get("terminal"):
                return status
            time.sleep(0.5)
        raise TimeoutError("the sample task did not finish")

    def snapshot(self, task: str) -> dict:
        recent = {item["task_id"]: item["state"] for item in self.api("GET", "/api/tasks")["recent"]}
        return {
            "settings": self.api("GET", "/api/settings"),
            "keys": self.api("GET", "/api/keys")["keys"],
            "memory": sorted([e["source_text"], e["target_text"], e.get("note") or ""]
                             for e in self.api("GET", "/api/tm/entries?lang_pair=" + urllib.request.quote("zh→en"))["entries"]),
            "tasks": recent, "task_opens": bool(self.api("GET", f"/api/tasks/{task}")),
        }


def flat(value, prefix="") -> dict:
    if isinstance(value, dict):
        return {k: v for key, item in value.items() for k, v in flat(item, f"{prefix}{key}.").items()}
    return {prefix[:-1]: value}


def compare(before: dict, after: dict, label: str) -> bool:
    old, new = flat(before["settings"]), flat(after["settings"])
    changed = {k: [old[k], new.get(k, "(gone)")] for k in old if new.get(k, "(gone)") != old[k]}
    ours = {k: new.get(k) for k in ("target_lang", "appearance.theme", "rate.excel.concurrency", "custom_prompt")}
    ok = step(f"{label}: the settings we changed are still there", all(new.get(k) == old[k] for k in ours), ours)
    report.setdefault("settings_changed", {})[label] = {k: str(v)[:200] for k, v in changed.items()}
    print("other settings that differ:", json.dumps(report["settings_changed"][label], ensure_ascii=False)[:3000])
    ok &= step(f"{label}: key entry still there", bool(before["keys"]) and before["keys"] == after["keys"], after["keys"])
    missing = [e for e in before["memory"] if e not in after["memory"]]
    ok &= step(f"{label}: memory entries still there", bool(before["memory"]) and not missing, {"before": len(before["memory"]), "after": len(after["memory"]), "missing": missing})
    kept = all(after["tasks"].get(k) == v for k, v in before["tasks"].items())
    ok &= step(f"{label}: finished task still there and opens", bool(before["tasks"]) and kept and after["task_opens"], {"before": before["tasks"], "after": after["tasks"]})
    return ok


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


def read_log(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()] if path.exists() else []


def probe(url: str) -> int:
    request = urllib.request.Request(url, headers={"User-Agent": "e2e-probe"}, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": f"http://127.0.0.1:{PROXY}"}))
    try:
        with opener.open(request, timeout=60) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def fetch_release(version: str, folder: Path) -> Path:
    base = f"https://github.com/{REPO}/releases/download/v{version}/Translator_Windows_x64_{version}_Setup.exe"
    data = urllib.request.urlopen(base, timeout=300).read()
    published = urllib.request.urlopen(base + ".sha256", timeout=60).read().decode().split()[0].lower()
    actual = hashlib.sha256(data).hexdigest()
    if not step("published old installer matches its .sha256", published == actual, {"sha256": actual, "bytes": len(data)}):
        raise SystemExit(1)
    path = folder / f"old_{version}_Setup.exe"
    path.write_bytes(data)
    return path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--mode", choices=("update", "counter"), required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    out = Path(args.out).resolve()
    work = out.parent / "e2e-work"
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    report.update(version=args.version, mode=args.mode, system=shell("(Get-CimInstance Win32_OperatingSystem).Caption"))
    log, mode_file = out / "proxy_log.jsonl", work / "mode.txt"
    mode_file.write_text("normal")
    installer = fetch_release(args.version, work)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", MODEL), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    env = {**os.environ, "E2E_LOG": str(log), "E2E_MODE_FILE": str(mode_file)}
    proxy = subprocess.Popen([sys.executable, "-c", "from mitmproxy.tools.main import mitmdump; mitmdump()", "-q", "-s", str(Path(__file__).with_name("proxy_addon.py")),
                              "--listen-host", "127.0.0.1", "-p", str(PROXY), "--set", "stream_large_bodies=1m"],
                             env=env, stdout=(out / "mitmdump.txt").open("w"), stderr=subprocess.STDOUT)
    authority = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"
    for _ in range(60):
        if authority.exists():
            break
        time.sleep(0.5)
    time.sleep(2)
    trusted = subprocess.run(["certutil", "-addstore", "-f", "Root", str(authority)], capture_output=True, text=True)
    step("test certificate added to the system store", trusted.returncode == 0)
    bundle = work / "ca-bundle.pem"
    bundle.write_text(Path(certifi.where()).read_text() + "\n" + authority.read_text())
    app_env = {
        "HTTPS_PROXY": f"http://127.0.0.1:{PROXY}", "NO_PROXY": "127.0.0.1,localhost", "SSL_CERT_FILE": str(bundle),
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": f"--remote-debugging-port={CDP}",
    }
    for name, value in app_env.items():  # the installer reopens the app through the desktop shell, which reads these
        shell(f"[Environment]::SetEnvironmentVariable('{name}', '{value}', 'User')")
    arguments = app_env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"]
    for hive in ("HKLM", "HKCU"):  # an elevated app ignores the environment variable, not the machine policy
        subprocess.run(["reg", "add", rf"{hive}\\Software\\Policies\\Microsoft\\Edge\\WebView2\\AdditionalBrowserArguments",
                        "/v", "Translator.exe", "/t", "REG_SZ", "/d", arguments, "/f"], capture_output=True)
    os.environ["SSL_CERT_FILE"] = str(bundle)

    old_url = f"https://github.com/{REPO}/releases/download/v{args.version}/Translator_Windows_x64_{args.version}_Setup.exe"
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

    # made-up data
    base_url = f"http://127.0.0.1:{MODEL}/v1"
    settings = app.api("GET", "/api/settings")
    settings["target_lang"], settings["custom_prompt"] = "fr", NOTE
    settings["appearance"].update(theme="dark", ui_language="zh")
    settings["rate"]["excel"]["concurrency"] = 7
    app.api("PUT", "/api/settings", settings)
    app.api("PUT", "/api/models/roles/translation", {"mode": "cloud", "provider": "custom_openai", "model": "fake-model", "base_url": base_url})
    app.api("PUT", "/api/keys/custom_openai", {"api_key": KEY, "base_url": base_url})
    app.api("POST", "/api/tm/entries", {"source_text": "自编词条", "target_text": "made-up entry", "lang_pair": "zh→en", "note": "自编备注"})
    status = app.translate("a", work)
    (out / "model_requests.json").write_text(json.dumps(model_log, ensure_ascii=False, indent=1), "utf-8")
    step("sample task finished in the old version", status["state"] in ("done", "completed_with_issues"), status["state"])
    step("old version sent the made-up key to the model", bool(model_log) and all(m["key_ok"] for m in model_log), len(model_log))
    task = status["task_id"]
    before = app.snapshot(task)
    (out / "before.json").write_text(json.dumps(before, ensure_ascii=False, indent=1), "utf-8")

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

    try:
        open_about()
        for label in ("检查更新", "重新检查"):
            try:
                pressed[label] = page.click(label, 8)
                break
            except TimeoutError:
                continue
        page.wait_text("下载并安装", 60)
        offered = page.text()
        page.shot(out / "1_offered.png")
        step(f"old version offers {TARGET}", TARGET in offered, pressed)
        seen = read_log(log)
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
            state = app.api("GET", "/api/updates/state")
            step("the app itself reports the new version", TARGET in json.dumps(state), state)
            compare(before, app.snapshot(task), "after the update")
            sent = len(model_log)
            status = app.translate("b", work)
            fresh = model_log[sent:]
            step("new version translates with the kept key", status["state"] in ("done", "completed_with_issues") and bool(fresh) and all(m["key_ok"] for m in fresh), {"state": status["state"], "requests": len(fresh)})
            page = app.page
            open_about()
            page.click("检查更新", 10) if "检查更新" in page.text() else page.click("重新检查", 10)
            time.sleep(8)
            page.shot(out / "3_about_new.png")
            seen = read_log(log)
            updater = [r for r in seen if r.get("client") == "tauri-updater"]
            step("proxy saw the updater fetch latest.json and the installer",
                 any(r["path"].endswith("latest.json") for r in updater) and any(r["path"].endswith(f"{TARGET}_Setup.exe") for r in updater),
                 [[r["agent"], r["host"], r["path"], r["status"]] for r in updater])
        seen = read_log(log)
        old = [r for r in seen if r.get("blocked") == "old-release" and r["client"] != "probe"]
        step("the app asked for no file of an old release", not old, old)
        step("no refused certificate or proxy error", not [r for r in seen if r.get("tls_failed") or r.get("error")], [r for r in seen if r.get("tls_failed") or r.get("error")][:6])
    except Exception as error:  # noqa: BLE001 - keep evidence, then fail
        step("run finished", False, f"{type(error).__name__}: {error}")
        try:
            page.shot(out / "error.png")
        except Exception:  # noqa: BLE001
            pass
    finally:
        report["requests"] = [f"{r.get('client')} {r.get('status')} {r.get('blocked') or '-'} {r.get('host')}{r.get('path')}" for r in read_log(log)]
        print("\n".join(report["requests"]))
        stop_app()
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
