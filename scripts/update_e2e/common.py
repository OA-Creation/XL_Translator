"""Shared by the Windows and macOS update tests: made-up model, data, proxy, comparison."""
import hashlib
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import certifi

REPO = "OA-Creation/XL_Translator"
TARGET = "11.6.0"
PROXY, MODEL = 8899, 18080
KEY = "made-up-placeholder-not-a-real-key"
SOURCES = {"a": ["检查主电机轴承温度", "记录润滑油的液位"], "b": ["更换空气过滤器", "清洁设备外壳"]}
NOTE = "自编的升级测试要求"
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


def start_model() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", MODEL), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()


# ---------- the app's engine, through its local API ----------
def direct(url: str, timeout: float = 5, **kwargs):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(urllib.request.Request(url, **kwargs), timeout=timeout)


class Engine:
    base = token = ""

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
    ours = {k: new.get(k) for k in ("target_lang", "appearance.theme", "rate.excel.concurrency", "custom_prompt") if k in old}
    if "word_custom_prompt" in old and old["word_custom_prompt"]:  # from 9.x
        ours.pop("custom_prompt", None)
        named = [json.dumps(after["settings"].get(k), ensure_ascii=False) for k in ("word_custom_prompt", "word_domain_custom_prompts")]
        ok = step(f"{label}: the Word requirement is still there", any(NOTE + " Word" in text for text in named), named)
    else:
        ok = True
    ok &= step(f"{label}: the settings we changed are still there", all(new.get(k) == old[k] for k in ours), ours)
    report.setdefault("settings_changed", {})[label] = {k: str(v)[:200] for k, v in changed.items()}
    print("other settings that differ:", json.dumps(report["settings_changed"][label], ensure_ascii=False)[:3000])
    ok &= step(f"{label}: key entry still there", bool(before["keys"]) and before["keys"] == after["keys"], after["keys"])
    missing = [e for e in before["memory"] if e not in after["memory"]]
    ok &= step(f"{label}: memory entries still there", bool(before["memory"]) and not missing, {"before": len(before["memory"]), "after": len(after["memory"]), "missing": missing})
    kept = all(after["tasks"].get(k) == v for k, v in before["tasks"].items())
    ok &= step(f"{label}: finished task still there and opens", bool(before["tasks"]) and kept and after["task_opens"], {"before": before["tasks"], "after": after["tasks"]})
    return ok


def seed(app: Engine, work: Path, out: Path) -> tuple[dict, str]:
    """Made-up settings, key, memory entry and one finished task."""
    base_url = f"http://127.0.0.1:{MODEL}/v1"
    settings = app.api("GET", "/api/settings")
    settings["target_lang"], settings["custom_prompt"] = "fr", NOTE
    if "rate" not in settings:  # 9.x: each page has its own requirement, which later versions keep as a named one
        settings["word_custom_prompt"] = NOTE + " Word"
    settings["appearance"].update(theme="dark", ui_language="zh")
    if "rate" in settings:  # not in 9.x
        settings["rate"]["excel"]["concurrency"] = 7
    settings["onboarding"]["quick_start_completed"] = True  # a user who has finished the first-use guide
    # the image model must be set up on its own before the settings can be saved; it is never called here
    settings["image_model_role"].update(source_role="independent", cloud_provider="custom_openai", cloud_model="image-model",
                                        cloud_base_url="https://images.invalid/v1")
    app.api("PUT", "/api/settings", settings)
    app.api("PUT", "/api/models/roles/translation", {"mode": "cloud", "provider": "custom_openai", "model": "fake-model", "base_url": base_url})
    app.api("PUT", "/api/keys/custom_openai", {"api_key": KEY, "base_url": base_url})
    app.api("POST", "/api/tm/entries", {"source_text": "自编词条", "target_text": "made-up entry", "lang_pair": "zh→en", "note": "自编备注"})
    status = app.translate("a", work)
    (out / "model_requests.json").write_text(json.dumps(model_log, ensure_ascii=False, indent=1), "utf-8")
    step("sample task finished in the old version", status["state"] in ("done", "completed_with_issues"), status["state"])
    step("old version sent the made-up key to the model", bool(model_log) and all(m["key_ok"] for m in model_log), len(model_log))
    before = app.snapshot(status["task_id"])
    (out / "before.json").write_text(json.dumps(before, ensure_ascii=False, indent=1), "utf-8")
    return before, status["task_id"]


def use_kept_key(app: Engine, work: Path) -> bool:
    sent = len(model_log)
    status = app.translate("b", work)
    fresh = model_log[sent:]
    ok = status["state"] in ("done", "completed_with_issues") and bool(fresh) and all(m["key_ok"] for m in fresh)
    return step("new version translates with the kept key", ok, {"state": status["state"], "requests": len(fresh)})


def start_proxy(out: Path, work: Path, log: Path, mode_file: Path) -> tuple[subprocess.Popen, Path, Path]:
    env = {**os.environ, "E2E_LOG": str(log), "E2E_MODE_FILE": str(mode_file)}
    command = [sys.executable, "-c", "from mitmproxy.tools.main import mitmdump; mitmdump()", "-q",
               "-s", str(Path(__file__).with_name("proxy_addon.py")), "--listen-host", "127.0.0.1", "-p", str(PROXY),
               "--set", "stream_large_bodies=1m"]
    proxy = subprocess.Popen(command, env=env, stdout=(out / "mitmdump.txt").open("w"), stderr=subprocess.STDOUT)
    authority = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"
    for _ in range(60):
        if authority.exists():
            break
        time.sleep(0.5)
    time.sleep(2)
    bundle = work / "ca-bundle.pem"
    bundle.write_text(Path(certifi.where()).read_text() + "\n" + authority.read_text())
    return proxy, authority, bundle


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


def fetch_release(version: str, folder: Path, name: str) -> Path:
    base = f"https://github.com/{REPO}/releases/download/v{version}/{name}"
    data = urllib.request.urlopen(base, timeout=300).read()
    published = urllib.request.urlopen(base + ".sha256", timeout=60).read().decode().split()[0].lower()
    actual = hashlib.sha256(data).hexdigest()
    if not step("published old installer matches its .sha256", published == actual, {"sha256": actual, "bytes": len(data)}):
        raise SystemExit(1)
    path = folder / name
    path.write_bytes(data)
    return path


# ---------- live mode: the installers are really deleted, nothing stands between the app and GitHub ----------
def installer_names(version: str) -> list[str]:
    return [f"Translator_Windows_x64_{version}_Setup.exe", f"Translator_macOS_arm64_{version}.dmg", f"Translator_macOS_arm64_{version}.app.tar.gz"]


def public_status(version: str, name: str) -> int:
    url = f"https://github.com/{REPO}/releases/download/v{version}/{name}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=60) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def wait_until_gone(version: str, minutes: float) -> bool:
    end = time.time() + minutes * 60
    while True:
        found = {name: public_status(version, name) for name in installer_names(version)}
        if set(found.values()) == {404}:
            return step("the old installers are deleted from GitHub", True, found)
        if time.time() > end:
            return step("the old installers are deleted from GitHub", False, found)
        time.sleep(10)


def wait_for_quota() -> None:
    """GitHub allows 60 unsigned requests an hour for each address, and cloud machines share addresses."""
    for _ in range(20):
        with urllib.request.urlopen("https://api.github.com/rate_limit", timeout=60) as answer:
            left = json.load(answer)["resources"]["core"]["remaining"]
        print("requests left:", left, flush=True)
        if left >= 6:
            return
        time.sleep(30)


if __name__ == "__main__":  # python common.py fetch|wait <version> <installer name> <folder>
    action, wanted, installer_name, target_folder = sys.argv[1:]
    if action == "fetch":
        Path(target_folder).mkdir(parents=True, exist_ok=True)
        fetch_release(wanted, Path(target_folder), installer_name)
    elif not wait_until_gone(wanted, 12):
        raise SystemExit(1)
