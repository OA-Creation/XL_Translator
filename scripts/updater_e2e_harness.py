"""End-to-end updater test harness for Windows CI and macOS Tart VM.

Drives the real installed Translator app (built with `--features updater-e2e`
and a test-only `--config` override pointing at a throwaway minisign pubkey and
a local HTTP server) through:
  1. Initial install startup & `update_environment()` check.
  2. Negative tests: tampered update payload and wrong minisign signature
     (must be rejected before anything is unzipped or installed).
  3. Positive update(s): real `tauri-plugin-updater` check -> download ->
     verify -> extract/install -> graceful sidecar shutdown with an active
     Word translation task -> relaunch at the new version -> task history
     verified as interrupted.
  4. On Windows, tests BOTH the real release format (self-contained NSIS `.exe`
     + `.exe.sig`) AND a zipped NSIS bundle (`.exe.zip` + `.sig`, exercising
     `zip 9.9.0`'s `ZipArchive::extract` path inside `tauri-plugin-updater`).
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Minimal valid .docx builder (stdlib only)
# ---------------------------------------------------------------------------


def create_sample_docx(path: Path) -> Path:
    """Write a minimal valid Word (.docx) document with Chinese paragraphs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    paragraphs = "\n".join(
        f"<w:p><w:r><w:t>第 {i} 条设备巡检与维保记录：检查主电机轴承温度与润滑状态。</w:t></w:r></w:p>"
        for i in range(1, 31)
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{paragraphs}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("word/document.xml", document_xml)
    return path


# ---------------------------------------------------------------------------
# Local slow fake OpenAI-compatible model server (for active-task test)
# ---------------------------------------------------------------------------


@dataclass
class FakeModelState:
    delay_seconds: float = 45.0
    waiting: int = 0
    stop_event: threading.Event = field(default_factory=threading.Event)


def start_fake_model_server(delay_seconds: float = 45.0) -> tuple[ThreadingHTTPServer, FakeModelState, str]:
    state = FakeModelState(delay_seconds=delay_seconds)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._send_json({"object": "list", "data": [{"id": "fake-model", "object": "model"}]})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body)
            except ValueError:
                body = {}
            user_text = "\n".join(
                msg["content"] if isinstance(msg.get("content"), str) else json.dumps(msg.get("content"), ensure_ascii=False)
                for msg in (body.get("messages") or [])
                if msg.get("role") == "user"
            )
            if "OK" in user_text and len(user_text) < 200:
                content = "OK"
            else:
                state.waiting += 1
                state.stop_event.wait(timeout=state.delay_seconds)
                content = json.dumps([{"id": 1, "action": "translate", "translation": "OK"}], ensure_ascii=False)
            try:
                self._send_json(
                    {
                        "id": "fake-e2e",
                        "object": "chat.completion",
                        "model": "fake-model",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": content},
                            }
                        ],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    }
                )
            except OSError:
                return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    return server, state, url


# ---------------------------------------------------------------------------
# Local update server (serves /latest.json and /artifacts/<name>)
# ---------------------------------------------------------------------------


@dataclass
class UpdateServerState:
    manifest: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, bytes] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def configure(
        self,
        *,
        version: str,
        platform_key: str,
        artifact_name: str,
        artifact_bytes: bytes,
        signature: str,
        port: int,
    ) -> None:
        with self.lock:
            self.artifacts = {artifact_name: artifact_bytes}
            self.manifest = {
                "version": version,
                "notes": "Updater E2E test release",
                "pub_date": "2026-12-15T10:00:00Z",
                "platforms": {
                    platform_key: {
                        "signature": signature.strip(),
                        "url": f"http://127.0.0.1:{port}/artifacts/{artifact_name}",
                    }
                },
            }

    def snapshot_requests(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.requests)


def start_update_server(port: int) -> tuple[ThreadingHTTPServer, UpdateServerState]:
    state = UpdateServerState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _record(self, path: str, status: int, size: int) -> None:
            with state.lock:
                state.requests.append(
                    {
                        "time": time.time(),
                        "method": self.command,
                        "path": path,
                        "status": status,
                        "bytes": size,
                    }
                )

        def do_GET(self) -> None:
            if self.path == "/latest.json":
                with state.lock:
                    raw = json.dumps(state.manifest, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                self._record(self.path, 200, len(raw))
                return

            if self.path.startswith("/artifacts/"):
                name = self.path[len("/artifacts/") :]
                with state.lock:
                    payload = state.artifacts.get(name)
                if payload is not None:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    self._record(self.path, 200, len(payload))
                    return

            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self._record(self.path, 404, 0)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state


# ---------------------------------------------------------------------------
# Sidecar HTTP client & report helpers
# ---------------------------------------------------------------------------


def sidecar_request(
    port: int,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> Any:
    raw_body = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=raw_body,
        method=method,
        headers={"X-Translator-Token": token, "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read()
        return json.loads(data) if data else None


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                events.append(item)
        except ValueError:
            continue
    return events


def wait_for_json_file(path: Path, timeout: float = 60.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):  # noqa: S110 polling until atomic write finishes
                pass
        time.sleep(0.15)
    raise TimeoutError(f"Timed out waiting for JSON file: {path}")


def wait_for_event(
    report_path: Path,
    event_names: set[str],
    timeout: float = 180.0,
    *,
    predicate: Any = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = read_jsonl(report_path)
        for event in events:
            if event.get("event") in event_names and (predicate is None or predicate(event)):
                return event, events
        time.sleep(0.25)
    events = read_jsonl(report_path)
    raise TimeoutError(
        f"Timed out waiting for events {sorted(event_names)} in {report_path}; saw: {events}"
    )


def tamper_bytes(original: bytes) -> bytes:
    if len(original) < 64:
        raise ValueError("Payload too small to tamper safely")
    mutable = bytearray(original)
    idx = len(mutable) // 2
    mutable[idx] ^= 0xFF
    return bytes(mutable)


def start_active_word_task(
    sidecar_info: dict[str, Any],
    model_url: str,
    model_state: FakeModelState,
    sample_docx: Path,
) -> dict[str, Any]:
    port = int(sidecar_info["port"])
    token = str(sidecar_info["token"])
    sidecar_request(
        port,
        token,
        "PUT",
        "/api/models/roles/translation",
        {
            "mode": "cloud",
            "provider": "custom_openai",
            "model": "fake-model",
            "base_url": model_url,
        },
    )
    sidecar_request(
        port,
        token,
        "PUT",
        "/api/keys/custom_openai",
        {"api_key": "fake-e2e-key", "base_url": model_url},
    )
    created = sidecar_request(
        port,
        token,
        "POST",
        "/api/tasks",
        {
            "surface": "word",
            "source_path": str(sample_docx),
            "selected_paths": [str(sample_docx)],
            "source_lang": "zh",
            "target_lang": "fr",
        },
    )
    deadline = time.monotonic() + 45.0
    last_tasks: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last_tasks = sidecar_request(port, token, "GET", "/api/tasks") or {}
        if model_state.waiting >= 1 and int(last_tasks.get("active_work_count") or 0) >= 1:
            return {"created": created, "tasks_snapshot": last_tasks, "model_waiting": model_state.waiting}
        time.sleep(0.25)
    raise RuntimeError(
        f"Active Word task did not reach in-flight model wait; waiting={model_state.waiting}, tasks={last_tasks}"
    )


def check_interrupted_in_history(sidecar_info: dict[str, Any]) -> dict[str, Any]:
    port = int(sidecar_info["port"])
    token = str(sidecar_info["token"])
    listing = sidecar_request(port, token, "GET", "/api/tasks") or {}
    recent = listing.get("recent") or []
    states: list[str] = []
    if isinstance(recent, list):
        for item in recent:
            if isinstance(item, dict):
                value = item.get("state") or item.get("status")
                if value:
                    states.append(str(value))
    has_interrupted = any(s.lower() == "interrupted" for s in states)
    has_clean_terminal = any(s.lower() in {"interrupted", "stopped", "cancelled"} for s in states)
    return {
        "has_interrupted": has_interrupted,
        "has_clean_terminal": has_clean_terminal,
        "statuses": states,
        "active_work_count": listing.get("active_work_count"),
        "raw": listing,
    }


def write_e2e_config(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Windows E2E flow
# ---------------------------------------------------------------------------


def windows_install_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("LOCALAPPDATA is not set")
    return Path(local_app_data) / "Translator"


def windows_temp_updater_dirs(target_version: str) -> set[str]:
    temp_dir = Path(tempfile.gettempdir())
    prefix = f"Translator-{target_version}-updater-"
    try:
        return {entry.name for entry in temp_dir.iterdir() if entry.name.startswith(prefix)}
    except OSError:
        return set()


def windows_kill_leftovers() -> None:
    for image in ("Translator.exe", "translator-sidecar.exe"):
        subprocess.run(
            ["taskkill", "/IM", image, "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def windows_uninstall_silently() -> None:
    windows_kill_leftovers()
    install_dir = windows_install_dir()
    uninstaller = install_dir / "uninstall.exe"
    if uninstaller.is_file():
        subprocess.run([str(uninstaller), "/S"], check=False)
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            if not (install_dir / "Translator.exe").exists():
                break
            time.sleep(0.3)
        time.sleep(1.5)
    if install_dir.exists():
        shutil.rmtree(install_dir, ignore_errors=True)


def windows_install_silently(installer: Path) -> Path:
    install_dir = windows_install_dir()
    exe_path = install_dir / "Translator.exe"
    result = subprocess.run([str(installer), "/S"], check=False)
    if result.returncode != 0:
        raise RuntimeError(f"Silent NSIS install failed with code {result.returncode}: {installer}")
    deadline = time.monotonic() + 90.0
    while time.monotonic() < deadline:
        if exe_path.is_file():
            time.sleep(1.0)
            return exe_path
        time.sleep(0.3)
    raise TimeoutError(f"Translator.exe did not appear at {exe_path} after silent install")


def run_windows_e2e(args: argparse.Namespace) -> dict[str, Any]:
    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = work_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    current_installer = Path(args.current_installer).resolve()
    update_exe = Path(args.update_exe).resolve()
    update_exe_sig = Path(args.update_exe_sig).resolve().read_text(encoding="utf-8").strip()
    update_zip = Path(args.update_zip).resolve()
    update_zip_sig = Path(args.update_zip_sig).resolve().read_text(encoding="utf-8").strip()
    wrong_zip_sig = Path(args.wrong_zip_sig).resolve().read_text(encoding="utf-8").strip()

    update_exe_bytes = update_exe.read_bytes()
    update_zip_bytes = update_zip.read_bytes()

    update_server, update_state = start_update_server(args.port)
    summary: dict[str, Any] = {
        "platform": "windows",
        "current_version": args.current_version,
        "target_version": args.target_version,
        "scenarios": {},
    }

    def run_record_only(name: str, exe_path: Path) -> dict[str, Any]:
        sc_dir = work_dir / name
        report_path = logs_dir / f"{name}.jsonl"
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "record_only",
                "app_data_dir": str(sc_dir / "appdata"),
            },
        )
        proc = subprocess.Popen([str(exe_path), f"--updater-e2e-config={cfg_path}"])
        started, events = wait_for_event(report_path, {"started", "sidecar_start_failed"}, timeout=90.0)
        proc.wait(timeout=45.0)
        return {"exit_code": proc.returncode, "started": started, "events": events}

    try:
        # 1. Clean silent install of current version
        print("[E2E] Step 1: Silent install of current version", flush=True)
        windows_uninstall_silently()
        exe_path = windows_install_silently(current_installer)
        smoke = run_record_only("01_current_smoke", exe_path)
        summary["scenarios"]["current_smoke"] = smoke
        assert smoke["started"].get("event") == "started", f"Start failed: {smoke}"
        assert smoke["started"].get("version") == args.current_version, f"Unexpected version: {smoke}"
        assert smoke["started"].get("sidecar_running") is True, f"Sidecar not running: {smoke}"
        assert smoke["started"]["update_env"]["canSelfUpdate"] is True, f"Cannot self-update: {smoke}"

        # 2. Negative test A: tampered .exe payload with original signature
        print("[E2E] Step 2: Negative test (tampered .exe payload)", flush=True)
        update_state.configure(
            version=args.target_version,
            platform_key="windows-x86_64",
            artifact_name=f"Translator_{args.target_version}_tampered.exe",
            artifact_bytes=tamper_bytes(update_exe_bytes),
            signature=update_exe_sig,
            port=args.port,
        )
        temp_before = windows_temp_updater_dirs(args.target_version)
        sc_dir = work_dir / "02_neg_tampered"
        report_path = logs_dir / "02_neg_tampered.jsonl"
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "negative",
                "target_version": args.target_version,
                "app_data_dir": str(sc_dir / "appdata"),
            },
        )
        proc = subprocess.Popen([str(exe_path), f"--updater-e2e-config={cfg_path}"])
        neg_event, neg_events = wait_for_event(
            report_path, {"negative_rejected", "negative_unexpected_success", "error"}, timeout=120.0
        )
        proc.wait(timeout=45.0)
        temp_after = windows_temp_updater_dirs(args.target_version)
        post_check = run_record_only("02_post_neg_tampered", exe_path)
        summary["scenarios"]["negative_tampered_exe"] = {
            "event": neg_event,
            "events": neg_events,
            "new_temp_dirs": sorted(temp_after - temp_before),
            "post_version": post_check["started"].get("version"),
        }
        assert neg_event["event"] == "negative_rejected", f"Tampered exe was not rejected: {neg_events}"
        assert not (temp_after - temp_before), f"Unexpected temp dirs created on tampered exe: {temp_after - temp_before}"
        assert post_check["started"].get("version") == args.current_version

        # 3. Negative test B: wrong signature on .zip bundle (must not unzip!)
        print("[E2E] Step 3: Negative test (wrong signature on .zip bundle)", flush=True)
        update_state.configure(
            version=args.target_version,
            platform_key="windows-x86_64",
            artifact_name=f"Translator_{args.target_version}_wrongsig.exe.zip",
            artifact_bytes=update_zip_bytes,
            signature=wrong_zip_sig,
            port=args.port,
        )
        temp_before = windows_temp_updater_dirs(args.target_version)
        sc_dir = work_dir / "03_neg_wrong_sig_zip"
        report_path = logs_dir / "03_neg_wrong_sig_zip.jsonl"
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "negative",
                "target_version": args.target_version,
                "app_data_dir": str(sc_dir / "appdata"),
            },
        )
        proc = subprocess.Popen([str(exe_path), f"--updater-e2e-config={cfg_path}"])
        neg_event, neg_events = wait_for_event(
            report_path, {"negative_rejected", "negative_unexpected_success", "error"}, timeout=120.0
        )
        proc.wait(timeout=45.0)
        temp_after = windows_temp_updater_dirs(args.target_version)
        post_check = run_record_only("03_post_neg_wrong_sig", exe_path)
        summary["scenarios"]["negative_wrong_sig_zip"] = {
            "event": neg_event,
            "events": neg_events,
            "new_temp_dirs": sorted(temp_after - temp_before),
            "post_version": post_check["started"].get("version"),
        }
        assert neg_event["event"] == "negative_rejected", f"Wrong-sig zip was not rejected: {neg_events}"
        assert not (temp_after - temp_before), f"Zip extracted despite wrong signature: {temp_after - temp_before}"
        assert post_check["started"].get("version") == args.current_version

        # 4. Positive test A: Real release format (self-contained NSIS .exe + .exe.sig) WITH active Word task
        print("[E2E] Step 4: Positive update (real release NSIS .exe + active Word task)", flush=True)
        update_state.configure(
            version=args.target_version,
            platform_key="windows-x86_64",
            artifact_name=update_exe.name,
            artifact_bytes=update_exe_bytes,
            signature=update_exe_sig,
            port=args.port,
        )
        model_server, model_state, model_url = start_fake_model_server(delay_seconds=60.0)
        sc_dir = work_dir / "04_pos_release_exe"
        report_path = logs_dir / "04_pos_release_exe.jsonl"
        sidecar_info_file = sc_dir / "sidecar_v1.json"
        relaunched_sidecar_file = sc_dir / "sidecar_v2.json"
        wait_before_install = sc_dir / "go_install.flag"
        wait_after_relaunch = sc_dir / "done_relaunch.flag"
        sample_docx = create_sample_docx(sc_dir / "sample.docx")
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "update",
                "target_version": args.target_version,
                "app_data_dir": str(sc_dir / "appdata"),
                "sidecar_info_file": str(sidecar_info_file),
                "relaunched_sidecar_info_file": str(relaunched_sidecar_file),
                "wait_before_install_file": str(wait_before_install),
                "wait_after_relaunch_file": str(wait_after_relaunch),
                "relaunch_after_install": True,
            },
        )
        try:
            subprocess.Popen([str(exe_path), f"--updater-e2e-config={cfg_path}"])
            v1_sidecar = wait_for_json_file(sidecar_info_file, timeout=90.0)
            active_info = start_active_word_task(v1_sidecar, model_url, model_state, sample_docx)
            print(f"[E2E] Active Word task running (waiting={active_info['model_waiting']}); triggering install", flush=True)
            wait_before_install.write_text("go\n", encoding="utf-8")

            relaunch_event, events = wait_for_event(
                report_path, {"relaunched", "error", "sidecar_start_failed"}, timeout=240.0
            )
            assert relaunch_event["event"] == "relaunched", f"Release .exe update failed: {events}"
            assert relaunch_event["version"] == args.target_version

            v2_sidecar = wait_for_json_file(relaunched_sidecar_file, timeout=60.0)
            history_check = check_interrupted_in_history(v2_sidecar)
            wait_after_relaunch.write_text("done\n", encoding="utf-8")
            time.sleep(2.0)

            verify_v2 = run_record_only("04_verify_v2", exe_path)
            summary["scenarios"]["positive_release_exe_active_task"] = {
                "relaunch_event": relaunch_event,
                "events": events,
                "active_task_started": active_info["model_waiting"],
                "history_interrupted": history_check["has_interrupted"],
                "history_statuses": history_check["statuses"],
                "post_version": verify_v2["started"].get("version"),
            }
            assert verify_v2["started"].get("version") == args.target_version
            assert history_check["has_clean_terminal"], (
                f"Expected interrupted/stopped task in history after Windows update, got: {history_check}"
            )
        finally:
            model_state.stop_event.set()
            model_server.shutdown()

        # 5. Positive test B: Zipped NSIS bundle (.exe.zip + .sig -> exercises zip 9.9.0 extract_zip!)
        print("[E2E] Step 5: Positive update (zipped NSIS .exe.zip -> exercises zip 9.9.0)", flush=True)
        windows_uninstall_silently()
        exe_path = windows_install_silently(current_installer)
        pre_zip_check = run_record_only("05_pre_zip_current", exe_path)
        assert pre_zip_check["started"].get("version") == args.current_version

        update_state.configure(
            version=args.target_version,
            platform_key="windows-x86_64",
            artifact_name=update_zip.name,
            artifact_bytes=update_zip_bytes,
            signature=update_zip_sig,
            port=args.port,
        )
        temp_before = windows_temp_updater_dirs(args.target_version)
        sc_dir = work_dir / "05_pos_zipped_nsis"
        report_path = logs_dir / "05_pos_zipped_nsis.jsonl"
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "update",
                "target_version": args.target_version,
                "app_data_dir": str(sc_dir / "appdata"),
                "relaunch_after_install": True,
            },
        )
        subprocess.Popen([str(exe_path), f"--updater-e2e-config={cfg_path}"])
        relaunch_event, events = wait_for_event(
            report_path, {"relaunched", "error", "sidecar_start_failed"}, timeout=240.0
        )
        time.sleep(2.0)
        temp_after = windows_temp_updater_dirs(args.target_version)
        new_dirs = sorted(temp_after - temp_before)
        extracted_files: list[str] = []
        for dirname in new_dirs:
            folder = Path(tempfile.gettempdir()) / dirname
            if folder.is_dir():
                extracted_files.extend(p.name for p in folder.iterdir())
        verify_v2 = run_record_only("05_verify_v2_zip", exe_path)
        summary["scenarios"]["positive_zipped_nsis"] = {
            "relaunch_event": relaunch_event,
            "events": events,
            "new_temp_dirs": new_dirs,
            "extracted_files": extracted_files,
            "post_version": verify_v2["started"].get("version"),
        }
        assert relaunch_event["event"] == "relaunched", f"Zipped NSIS update failed: {events}"
        assert relaunch_event["version"] == args.target_version
        assert verify_v2["started"].get("version") == args.target_version
        assert any(name.lower().endswith(".exe") for name in extracted_files), (
            f"Expected unzipped .exe in temp dir, found: {extracted_files} (dirs={new_dirs})"
        )

        summary["http_requests"] = update_state.snapshot_requests()
        summary["passed"] = True
        return summary
    finally:
        summary["http_requests"] = update_state.snapshot_requests()
        (logs_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        update_server.shutdown()
        windows_uninstall_silently()


# ---------------------------------------------------------------------------
# macOS E2E flow (runs inside Tart VM)
# ---------------------------------------------------------------------------


def macos_bundle_version(app_path: Path) -> str:
    plist_path = app_path / "Contents" / "Info.plist"
    with plist_path.open("rb") as handle:
        info = plistlib.load(handle)
    return str(info.get("CFBundleShortVersionString") or "")


def macos_kill_leftovers() -> None:
    for pattern in ("Translator.app/Contents/MacOS/Translator", "translator-sidecar"):
        subprocess.run(["pkill", "-f", pattern], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def run_macos_e2e(args: argparse.Namespace) -> dict[str, Any]:
    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = work_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    current_app_src = Path(args.current_app).resolve()
    update_archive = Path(args.update_archive).resolve()
    update_sig = Path(args.update_sig).resolve().read_text(encoding="utf-8").strip()
    wrong_sig = Path(args.wrong_sig).resolve().read_text(encoding="utf-8").strip()
    install_dir = Path(args.install_dir).resolve()
    install_dir.mkdir(parents=True, exist_ok=True)
    installed_app = install_dir / "Translator.app"

    archive_bytes = update_archive.read_bytes()
    update_server, update_state = start_update_server(args.port)
    summary: dict[str, Any] = {
        "platform": "macos",
        "current_version": args.current_version,
        "target_version": args.target_version,
        "installed_app": str(installed_app),
        "scenarios": {},
    }

    def install_current_app() -> None:
        macos_kill_leftovers()
        if installed_app.exists():
            shutil.rmtree(installed_app)
        subprocess.run(["ditto", str(current_app_src), str(installed_app)], check=True)
        # Clear any stale single-instance socket before launching
        sock = Path("/tmp/com_klara_graff_translator_si.sock")
        if sock.exists():
            sock.unlink()

    def launch_app(cfg_path: Path, stderr_log: Path) -> subprocess.Popen[bytes]:
        binary = installed_app / "Contents" / "MacOS" / "Translator"
        handle = stderr_log.open("wb")
        return subprocess.Popen(
            [str(binary), f"--updater-e2e-config={cfg_path}"],
            stdout=handle,
            stderr=subprocess.STDOUT,
        )

    def run_record_only(name: str) -> dict[str, Any]:
        sc_dir = work_dir / name
        report_path = logs_dir / f"{name}.jsonl"
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "record_only",
                "app_data_dir": str(sc_dir / "appdata"),
            },
        )
        proc = launch_app(cfg_path, logs_dir / f"{name}.stderr.log")
        started, events = wait_for_event(report_path, {"started", "sidecar_start_failed"}, timeout=90.0)
        proc.wait(timeout=45.0)
        return {
            "exit_code": proc.returncode,
            "started": started,
            "events": events,
            "bundle_version": macos_bundle_version(installed_app),
        }

    try:
        # 1. Install current app and smoke test
        print("[E2E] Step 1: Install current macOS app and verify startup", flush=True)
        install_current_app()
        smoke = run_record_only("01_current_smoke")
        summary["scenarios"]["current_smoke"] = smoke
        assert smoke["started"].get("event") == "started", f"Start failed: {smoke}"
        assert smoke["started"].get("version") == args.current_version
        assert smoke["bundle_version"] == args.current_version
        assert smoke["started"].get("sidecar_running") is True
        assert smoke["started"]["update_env"]["canSelfUpdate"] is True, f"Cannot self-update: {smoke}"
        assert smoke["started"]["update_env"]["installBehavior"] == "in_place"

        # 2. Negative test A: tampered tarball
        print("[E2E] Step 2: Negative test (tampered .app.tar.gz)", flush=True)
        update_state.configure(
            version=args.target_version,
            platform_key="darwin-aarch64",
            artifact_name=f"Translator_macOS_arm64_{args.target_version}_tampered.app.tar.gz",
            artifact_bytes=tamper_bytes(archive_bytes),
            signature=update_sig,
            port=args.port,
        )
        sc_dir = work_dir / "02_neg_tampered"
        report_path = logs_dir / "02_neg_tampered.jsonl"
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "negative",
                "target_version": args.target_version,
                "app_data_dir": str(sc_dir / "appdata"),
            },
        )
        proc = launch_app(cfg_path, logs_dir / "02_neg_tampered.stderr.log")
        neg_event, neg_events = wait_for_event(
            report_path, {"negative_rejected", "negative_unexpected_success", "error"}, timeout=120.0
        )
        proc.wait(timeout=45.0)
        summary["scenarios"]["negative_tampered_tarball"] = {
            "event": neg_event,
            "events": neg_events,
            "bundle_version": macos_bundle_version(installed_app),
        }
        assert neg_event["event"] == "negative_rejected", f"Tampered archive was not rejected: {neg_events}"
        assert macos_bundle_version(installed_app) == args.current_version

        # 3. Negative test B: wrong signature
        print("[E2E] Step 3: Negative test (wrong signature)", flush=True)
        update_state.configure(
            version=args.target_version,
            platform_key="darwin-aarch64",
            artifact_name=f"Translator_macOS_arm64_{args.target_version}_wrongsig.app.tar.gz",
            artifact_bytes=archive_bytes,
            signature=wrong_sig,
            port=args.port,
        )
        sc_dir = work_dir / "03_neg_wrong_sig"
        report_path = logs_dir / "03_neg_wrong_sig.jsonl"
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "negative",
                "target_version": args.target_version,
                "app_data_dir": str(sc_dir / "appdata"),
            },
        )
        proc = launch_app(cfg_path, logs_dir / "03_neg_wrong_sig.stderr.log")
        neg_event, neg_events = wait_for_event(
            report_path, {"negative_rejected", "negative_unexpected_success", "error"}, timeout=120.0
        )
        proc.wait(timeout=45.0)
        summary["scenarios"]["negative_wrong_sig"] = {
            "event": neg_event,
            "events": neg_events,
            "bundle_version": macos_bundle_version(installed_app),
        }
        assert neg_event["event"] == "negative_rejected", f"Wrong signature was not rejected: {neg_events}"
        assert macos_bundle_version(installed_app) == args.current_version

        # 4. Positive test: real in-place update + active Word task + relaunch
        print("[E2E] Step 4: Positive update + active Word task + relaunch", flush=True)
        update_state.configure(
            version=args.target_version,
            platform_key="darwin-aarch64",
            artifact_name=update_archive.name,
            artifact_bytes=archive_bytes,
            signature=update_sig,
            port=args.port,
        )
        model_server, model_state, model_url = start_fake_model_server(delay_seconds=60.0)
        sc_dir = work_dir / "04_pos_update_active_task"
        report_path = logs_dir / "04_pos_update_active_task.jsonl"
        sidecar_info_file = sc_dir / "sidecar_v1.json"
        relaunched_sidecar_file = sc_dir / "sidecar_v2.json"
        wait_before_install = sc_dir / "go_install.flag"
        wait_after_relaunch = sc_dir / "done_relaunch.flag"
        sample_docx = create_sample_docx(sc_dir / "sample.docx")
        cfg_path = write_e2e_config(
            sc_dir / "config.json",
            {
                "report_path": str(report_path),
                "mode": "update",
                "target_version": args.target_version,
                "app_data_dir": str(sc_dir / "appdata"),
                "sidecar_info_file": str(sidecar_info_file),
                "relaunched_sidecar_info_file": str(relaunched_sidecar_file),
                "wait_before_install_file": str(wait_before_install),
                "wait_after_relaunch_file": str(wait_after_relaunch),
                "relaunch_after_install": True,
            },
        )
        try:
            proc = launch_app(cfg_path, logs_dir / "04_pos_update_active_task.stderr.log")
            v1_sidecar = wait_for_json_file(sidecar_info_file, timeout=90.0)
            active_info = start_active_word_task(v1_sidecar, model_url, model_state, sample_docx)
            print(f"[E2E] Active Word task running (waiting={active_info['model_waiting']}); triggering install", flush=True)
            wait_before_install.write_text("go\n", encoding="utf-8")

            relaunch_event, events = wait_for_event(
                report_path, {"relaunched", "error", "sidecar_start_failed"}, timeout=180.0
            )
            assert relaunch_event["event"] == "relaunched", f"macOS update failed: {events}"
            assert relaunch_event["version"] == args.target_version

            v2_sidecar = wait_for_json_file(relaunched_sidecar_file, timeout=60.0)
            history_check = check_interrupted_in_history(v2_sidecar)
            wait_after_relaunch.write_text("done\n", encoding="utf-8")
            proc.wait(timeout=30.0)
            time.sleep(2.0)

            post_version = macos_bundle_version(installed_app)
            summary["scenarios"]["positive_update_active_task"] = {
                "relaunch_event": relaunch_event,
                "events": events,
                "active_task_started": active_info["model_waiting"],
                "history_interrupted": history_check["has_interrupted"],
                "history_statuses": history_check["statuses"],
                "bundle_version": post_version,
            }
            assert post_version == args.target_version
            assert history_check["has_clean_terminal"], (
                f"Expected interrupted/stopped task in history after macOS restart, got: {history_check}"
            )
        finally:
            model_state.stop_event.set()
            model_server.shutdown()

        summary["http_requests"] = update_state.snapshot_requests()
        summary["passed"] = True
        return summary
    finally:
        summary["http_requests"] = update_state.snapshot_requests()
        (logs_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        update_server.shutdown()
        macos_kill_leftovers()


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=["windows", "macos"], required=True)
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--current-version", required=True)
    parser.add_argument("--target-version", required=True)
    parser.add_argument("--work-dir", required=True)

    # Windows options
    parser.add_argument("--current-installer")
    parser.add_argument("--update-exe")
    parser.add_argument("--update-exe-sig")
    parser.add_argument("--update-zip")
    parser.add_argument("--update-zip-sig")
    parser.add_argument("--wrong-zip-sig")

    # macOS options
    parser.add_argument("--current-app")
    parser.add_argument("--update-archive")
    parser.add_argument("--update-sig")
    parser.add_argument("--wrong-sig")
    parser.add_argument("--install-dir")

    args = parser.parse_args()
    if args.platform == "windows":
        summary = run_windows_e2e(args)
    else:
        summary = run_macos_e2e(args)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
