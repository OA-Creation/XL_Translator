"""mitmproxy addon: stands in for deleted installers, logs every address.

Mode file (E2E_MODE_FILE) is read on every request:
  normal     block every /releases/download/ file of v10.3.0 to v11.5.0
  block-all  also block every v11.5.1 release file
  block-exe  also block only the v11.5.1 installers
Query strings are never logged (signed storage addresses carry tokens).
"""
import json
import os
import re
import time

from mitmproxy import http

LOG = os.environ["E2E_LOG"]
MODE_FILE = os.environ["E2E_MODE_FILE"]
OLD_ASSET_IDS = set(json.loads(os.environ.get("E2E_OLD_ASSET_IDS", "[]")))
TARGET = (11, 5, 1)
DOWNLOAD = re.compile(r"/releases/download/v(\d+)\.(\d+)\.(\d+)/([^/?]+)", re.I)
ASSET_API = re.compile(r"/releases/assets/(\d+)")
INSTALLER = re.compile(r"\.(exe|dmg|app\.tar\.gz)$", re.I)


def verdict(path: str, mode: str) -> str:
    match = DOWNLOAD.search(path)
    if match:
        version = tuple(int(match.group(i)) for i in (1, 2, 3))
        name = match.group(4)
        if (10, 3, 0) <= version < TARGET:
            return "old-release"
        if version == TARGET and mode == "block-all":
            return "counter-test"
        if version == TARGET and mode == "block-exe" and INSTALLER.search(name):
            return "counter-test"
    match = ASSET_API.search(path)
    if match and int(match.group(1)) in OLD_ASSET_IDS:
        return "old-release"
    return ""


def client_kind(agent: str) -> str:
    low = agent.lower()
    if low.startswith("translator-updater"):
        return "python-check"
    if "tauri" in low:
        return "tauri-updater"
    if low.startswith("e2e-probe"):
        return "probe"
    return "other"


def write(record: dict) -> None:
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


class Gate:
    def request(self, flow: http.HTTPFlow) -> None:
        with open(MODE_FILE, encoding="utf-8") as handle:
            mode = handle.read().strip()
        reason = verdict(flow.request.path, mode)
        flow.metadata["mode"], flow.metadata["reason"] = mode, reason
        if reason:
            flow.response = http.Response.make(404, b"Not Found", {"Content-Type": "text/plain"})
            self.log(flow)

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        if not flow.metadata.get("reason"):
            self.log(flow)

    def error(self, flow: http.HTTPFlow) -> None:
        self.log(flow, str(flow.error))

    def tls_failed_client(self, data) -> None:
        write({"time": time.time(), "tls_failed": str(data.context.server.address), "error": str(data.conn.error)})

    def log(self, flow: http.HTTPFlow, error: str = "") -> None:
        agent = flow.request.headers.get("user-agent", "")
        response = flow.response
        write({
            "time": time.time(), "mode": flow.metadata.get("mode"), "client": client_kind(agent), "agent": agent[:80],
            "method": flow.request.method, "host": flow.request.pretty_host, "path": flow.request.path.split("?")[0],
            "status": response.status_code if response else None, "blocked": flow.metadata.get("reason") or "",
            "length": response.headers.get("content-length") if response else None, "error": error,
        })


addons = [Gate()]
