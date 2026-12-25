"""Release end-to-end run on made-up files with real models. Throwaway: never merged into main.

    run.py                     real relay + Anthropic (keys from the environment)
    E2E_FAKE=1 run.py          no network: made-up answers, the "drawn" page is the source page

A small local gateway holds the keys and counts requests and tokens, so no key or relay address reaches
the app, its logs or the published results.
"""
from __future__ import annotations

import base64, json, os, re, shutil, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OUT = ROOT / "tests/quality_bench/results/release-e2e"
FAKE = bool(os.environ.get("E2E_FAKE"))
PORT = 18990
LUNA, TERRA, HAIKU, IMAGE = "gpt-6-luna", "gpt-6.1-terra", "claude-haiku-5-5", "gpt-image-2.6-sunburst"
MAX_IMAGES = 3  # stop well before a loop could burn the credit
LEDGER: list[dict] = []
LOCK = threading.Lock()


def usage_from(raw: bytes) -> dict:
    best: dict = {}
    for part in re.findall(rb'"usage"\s*:\s*(\{(?:[^{}]|\{[^{}]*\})*\})', raw):
        try:
            for key, value in json.loads(part).items():
                if isinstance(value, int):
                    best[key] = max(value, best.get(key, 0))
        except ValueError:
            pass
    return best


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *_a): pass

    def do_GET(self): self.forward(b"")

    def do_POST(self): self.forward(self.rfile.read(int(self.headers.get("Content-Length") or 0)))

    def forward(self, body: bytes) -> None:
        import httpx

        claude = self.path.startswith("/claude")
        found = re.search(rb'"model"\s*:\s*"([^"]+)"|name="model"\r\n\r\n([^\r]+)', body)
        model = (found.group(1) or found.group(2)).decode() if found else ""
        row = {"t": round(time.time(), 1), "path": self.path.split("?")[0], "model": model, "phase": os.environ.get("E2E_PHASE", "")}
        started = time.monotonic()
        with LOCK:
            LEDGER.append(row)
            images = sum("images" in r["path"] for r in LEDGER)
        if "images" in self.path and images > MAX_IMAGES:
            return self.reply(400, b'{"error":{"message":"e2e image cap reached"}}')
        if FAKE:
            return self.fake(body)
        if "images" in self.path:  # the relay ignores the size today: hand back the page it drew in run 51711157072
            row["replayed"] = True
            return self.reply(200, json.dumps({"data": [{"b64_json": base64.b64encode((HERE / "drawn_page.png").read_bytes()).decode()}]}).encode())
        headers = {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "accept", "anthropic-version", "anthropic-beta")}
        if claude:
            url = "https://api.anthropic.com" + self.path[len("/claude"):]
            headers["x-api-key"] = os.environ["ANTHROPIC_API_KEY"]
        else:
            url = re.sub(r"/v1/?$", "", os.environ["RELAY_BASE_URL"].rstrip("/")) + self.path
            headers["Authorization"] = "Bearer " + os.environ["RELAY_TERRA_API_KEY" if model == TERRA else "RELAY_LUNA_API_KEY"]
        raw = b""
        try:
            with httpx.stream(self.command, url, content=body, headers=headers, timeout=600) as answer:
                self.send_response(answer.status_code)
                self.send_header("Content-Type", answer.headers.get("content-type", "application/json"))
                self.send_header("Connection", "close")
                self.end_headers()
                row["status"] = answer.status_code
                for chunk in answer.iter_bytes():
                    raw += chunk
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except Exception as error:  # noqa: BLE001 - noted, the app sees a broken connection
            row["error"] = type(error).__name__
        row.update(seconds=round(time.monotonic() - started, 1), usage=usage_from(raw))
        self.close_connection = True

    def reply(self, code: int, data: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def fake(self, body: bytes) -> None:
        if "images" in self.path:
            image = re.search(rb'Content-Type: image/\w+\r\n\r\n(.*?)\r\n--', body, re.S)
            return self.reply(200, json.dumps({"data": [{"b64_json": base64.b64encode(image.group(1)).decode()}]}).encode())
        from tests.quality_bench.fake_model import _answer

        data = json.loads(body or b"{}")
        system = str(data.get("system") or "") + "".join(str(m["content"]) for m in data.get("messages", []) if m["role"] == "system")
        user = "".join(m["content"] if isinstance(m["content"], str) else "" for m in data.get("messages", []) if m["role"] == "user")
        text = _answer(system, user)
        if '"pass"' in json.dumps(data, ensure_ascii=False).replace("\\", ""):
            text = '{"pass": "Y", "issues": []}'
        if self.path.startswith("/claude"):
            return self.reply(200, json.dumps({"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}}).encode())
        self.reply(200, json.dumps({"choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode())


# ── the app side: every phase is its own process, like closing and opening the app ──
def app_client():
    from fastapi.testclient import TestClient

    from api.app import create_app

    if FAKE:
        import core.image_input_check

        core.image_input_check.reply_has_code = lambda *_a: True
    return TestClient(create_app())


def wait_done(client, task: str, limit: float = 2400) -> dict:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        state = client.get(f"/api/tasks/{task}").json()
        if state.get("terminal"):
            return state
        time.sleep(1)
    raise SystemExit("task did not end")


def start(client, surface: str, path: Path, target: str, **extra) -> dict:
    body = {"surface": surface, "source_path": str(path), "selected_paths": [str(path)], "target_lang": target, "apply_saved_defaults": True, **extra}
    answer = client.post("/api/tasks", json=body)
    if answer.status_code >= 300:
        raise SystemExit(f"start refused: {answer.status_code} {answer.text[:600]}")
    if "task_id" not in answer.json():
        raise SystemExit(f"start needs something: {answer.text[:800]}")
    return wait_done(client, answer.json()["task_id"])


def keep(name: str, state: dict, client) -> None:
    folder = OUT / name
    folder.mkdir(parents=True, exist_ok=True)
    result = state.get("result") or {}
    (folder / "task.json").write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    for item in (result.get("files") or []) + (result.get("file_results") or []):
        for value in item.values() if isinstance(item, dict) else []:
            if isinstance(value, str) and value.startswith("/") and Path(value).is_file() and Path(value).stat().st_size < 20_000_000:
                shutil.copy2(value, folder / Path(value).name)
    report = result.get("report_path")
    if report and Path(report).is_file():
        shutil.copy2(report, folder / ("report" + Path(report).suffix))
    pages = client.get(f"/api/tasks/{state['task_id']}/pdf-pages")
    if pages.status_code == 200:
        (folder / "pages.json").write_text(json.dumps(pages.json(), ensure_ascii=False, indent=1), "utf-8")
        for file in pages.json()["files"]:
            for page in file["pages"]:
                for kind in ("translated", "previous"):
                    image = client.get(f"/api/tasks/{state['task_id']}/pdf-pages/image", params={"file": file["relative_path"], "page": page["page_number"], "kind": kind})
                    if image.status_code == 200:
                        (folder / f"page{page['page_number']}_{kind}.png").write_bytes(image.content)


def brief(state: dict) -> dict:
    return {k: state.get(k) for k in ("state", "task_id")} | {"message": str((state.get("result") or {}).get("message") or "")[:300]}


def phase_setup(client, work: Path) -> dict:
    from core.formats.pdf import babeldoc_component_install, pdf_component_install, ppocr_component_install

    done = {}
    for name, module in (("pdf", pdf_component_install), ("reflow", babeldoc_component_install), ("ocr", ppocr_component_install)):
        try:
            module.install()
            done[name] = "installed"
        except Exception as error:  # noqa: BLE001
            done[name] = f"{type(error).__name__}: {error}"[:300]
    import settings

    done["fresh_review_level"] = settings.load_settings().pdf.review_level
    for role in ("light_review", "cleaner", "translation"):
        effective = next((r for r in client.get("/api/models/roles").json()["roles"].values() if r.get("role") == role), {})
        done[role] = {k: effective.get(k) for k in ("mode", "provider", "model")}
    return done


def phase_word(client, work: Path) -> dict:
    state = start(client, "word", work / "sample_zh.docx", "fr", source_lang="zh")
    keep("word_zh_fr", state, client)
    return brief(state)


def phase_scan_default(client, work: Path) -> dict:
    """Light review never set: page review follows the translation model."""
    state = start(client, "pdf", work / "sample_fr_scan.pdf", "zh")
    keep("scan_fr_zh_haiku", state, client)
    return brief(state)


def phase_light(client, work: Path) -> dict:
    """Set 轻度复核模型 through the same calls the model page uses."""
    roles = client.get("/api/models/roles").json()["roles"]
    first = roles["light_review"]["connections"][0]["id"]
    answer = client.put(f"/api/models/roles/light_review/connections/{first}", json={
        "connection_mode": "cloud", "source_role": "independent", "provider": "claude", "model": HAIKU,
        "base_url": f"http://e2e.test:{PORT}/claude/v1", "api_key": "dummy-claude"})
    test = client.post("/api/models/connectivity/light_review", json={"connection_id": first})
    return {"save": answer.status_code, "test": test.status_code, "answer": answer.text[:300] if answer.status_code >= 300 else "", "test_answer": test.text[:500]}


def phase_mixed(client, work: Path) -> dict:
    state = start(client, "pdf", work / "sample_zh_mixed.pdf", "fr")
    keep("mixed_zh_fr", state, client)
    (work / "mixed.json").write_text(json.dumps({"task": state["task_id"], "result": state.get("result")}, ensure_ascii=False, default=str))
    return brief(state)


def phase_correct(client, work: Path) -> dict:
    """After a restart: open the finished task, correct one code on page 3, mark a page, go back and forth."""
    task = json.loads((work / "mixed.json").read_text())["task"]
    file = client.get(f"/api/tasks/{task}/pdf-pages").json()["files"][0]
    name = file["relative_path"]
    page = file["pages"][2]
    answer = client.post(f"/api/tasks/{task}/pdf-pages/rerun", json={"file": name, "page": 3, "version": page["version"],
                         "corrections": [{"find": "GP-07", "value": "GP-09"}]})
    out: dict = {"rerun": answer.status_code, "detail": answer.text[:400] if answer.status_code >= 300 else ""}
    end = time.monotonic() + 900
    while time.monotonic() < end:
        time.sleep(1)
        view = client.get(f"/api/tasks/{task}/pdf-pages").json()
        if not view["rerun"].get("active"):
            break
    out["rerun_state"] = view["rerun"]
    row = view["files"][0]["pages"][3]
    check = client.post(f"/api/tasks/{task}/pdf-pages/check", json={"file": name, "page": 4, "checked": True, "version": row["version"]})
    out["check"] = [check.status_code, check.text[:200] if check.status_code >= 300 else ""]
    sync = client.post(f"/api/tasks/{task}/pdf-pages/review-pages", json={"file": name})
    out["sync"] = [sync.status_code, sync.text[:200] if sync.status_code >= 300 else ""]
    keep("mixed_corrected", client.get(f"/api/tasks/{task}").json(), client)
    return out


def phase_resume(client, work: Path) -> dict:
    """接着翻 after a restart: finished pages must be reused, no new image."""
    import settings

    current = settings.load_settings()
    current.pdf.target_lang = "fr"  # the page saves the language that was picked
    settings.save_settings(current)
    path = work / "sample_zh_mixed.pdf"
    scan = client.post("/api/sources/scan", json={"surface": "pdf", "path": str(path), "paths": [str(path)]}).json()
    previous = scan.get("previous_output") or {}
    folder = previous.get("selected_dir")
    out = {"found": bool(folder), "summary": previous.get("summary")}
    if folder:
        state = start(client, "pdf", path, "fr", resume_output_dir=folder)
        keep("mixed_resumed", state, client)
        out |= brief(state)
    return out


PHASES = {n[6:]: f for n, f in list(globals().items()) if n.startswith("phase_")}


def main() -> int:
    if len(sys.argv) > 1:
        sys.path.insert(0, str(ROOT))
        client = app_client()
        print("@@" + json.dumps(PHASES[sys.argv[1]](client, Path(sys.argv[2])), ensure_ascii=False, default=str))
        sys.stdout.flush()
        os._exit(0)
    sys.path.insert(0, str(ROOT))
    OUT.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Gateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    work = Path(tempfile.mkdtemp(prefix="release-e2e-"))
    for sample in (HERE / "samples").iterdir():
        shutil.copy2(sample, work)
    data = work / "app-data"
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY") and k != "RELAY_BASE_URL"} | {
        "TRANSLATOR_APP_DATA_DIR": str(data), "K1": "dummy-luna", "K2": "dummy-terra"}
    base = f"http://e2e.test:{PORT}/v1"
    seeded = subprocess.run([sys.executable, "agent/testing/seed_test_model.py", "--target", str(data), "--provider", "custom_openai", "--model", LUNA,
                    "--base-url", base, "--key-env", "K1", "--image-model", IMAGE, "--cleaner-model", TERRA, "--cleaner-key-env", "K2"], cwd=ROOT, env=env, capture_output=True, text=True)
    if seeded.returncode:
        print(seeded.stderr[-1500:]); return 1
    summary, failed = {}, 0
    for phase in ("setup", "light", "scan_default"):
        os.environ["E2E_PHASE"] = phase
        began = time.monotonic()
        done = subprocess.run([sys.executable, str(Path(__file__).resolve()), phase, str(work)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=3600)
        line = next((x[2:] for x in done.stdout.splitlines() if x.startswith("@@")), "")
        failed += not line
        rows = [r for r in LEDGER if r["phase"] == phase]
        use: dict = {}
        for r in rows:
            u = use.setdefault(f"{r['model']} {'image' if 'images' in r['path'] else 'text'}", {"calls": 0, "failed": 0, "in": 0, "out": 0})
            t = r.get("usage") or {}
            u["calls"] += 1
            u["failed"] += r.get("status", 200) != 200 or "error" in r
            u["in"] += t.get("prompt_tokens", t.get("input_tokens", 0))
            u["out"] += t.get("completion_tokens", t.get("output_tokens", 0))
        summary[phase] = {"seconds": round(time.monotonic() - began), "result": json.loads(line) if line else done.stderr[-2500:], "use": use}
        print(phase, json.dumps(summary[phase], ensure_ascii=False)[:3000], flush=True)
        (OUT / f"{phase}.log").write_text(done.stderr[-300000:], "utf-8")
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), "utf-8")
    (OUT / "ledger.jsonl").write_text("\n".join(json.dumps(r) for r in LEDGER), "utf-8")
    from urllib.parse import urlsplit

    secrets = [v for k, v in os.environ.items() if (k.endswith("_API_KEY") or k == "RELAY_BASE_URL") and v]
    host = urlsplit(os.environ.get("RELAY_BASE_URL", "")).hostname or ""
    domain = ".".join(host.split(".")[-2:]) if host else ""
    for path in OUT.rglob("*"):
        if path.is_file() and path.suffix in {".json", ".jsonl", ".log", ".md", ".txt", ".html"}:
            text = path.read_text("utf-8", errors="replace")
            for word in [*secrets, host, domain]:
                text = text.replace(word, "<hidden>") if word else text
            path.write_text(re.sub(r"https?://(?!e2e\.test)[^\s\"')]+", "<url>", text), "utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
