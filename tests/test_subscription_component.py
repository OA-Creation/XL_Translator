"""受管订阅代理组件（CLIProxyAPI）安装器与接口单测。"""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import socketserver
import stat
import sys
import tarfile
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from api.routes import subscription_component as route_mod
from core import subscription_component as comp
from core import subscription_proxy
from core.component_download import RemoteFile


@pytest.fixture(autouse=True)
def _subscription_switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # 这些用例测组件和代理本身，打开订阅登录开关（默认关，关时的行为见 test_subscription_flag.py）。
    monkeypatch.setenv("TRANSLATOR_ENABLE_SUBSCRIPTION", "1")


def _make_fake_binary_bytes() -> bytes:
    """生成一个可在本机直接运行的轻量假二进制（POSIX 脚本 / Windows 批处理）。"""
    if os.name == "nt":
        return (
            "@echo off\r\n"
            "echo CLIProxyAPI Version: 8.1.27, Commit: fake123, BuiltAt: 2026-12-15\r\n"
            "exit /b 0\r\n"
        ).encode("utf-8")
    return (
        f"#!{sys.executable}\n"
        "import sys\n"
        "print('CLIProxyAPI Version: 8.1.27, Commit: fake123, BuiltAt: 2026-12-15')\n"
        "sys.exit(0)\n"
    ).encode("utf-8")


def _build_tar_gz(entries: dict[str, bytes], *, symlink_entry: tuple[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
        if symlink_entry is not None:
            link_name, target = symlink_entry
            sym = tarfile.TarInfo(name=link_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = target
            archive.addfile(sym)
    return buf.getvalue()


def _build_zip(entries: dict[str, bytes], *, symlink_entry: tuple[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            info = zipfile.ZipInfo(filename=name)
            info.external_attr = (0o100755 & 0xFFFF) << 16
            archive.writestr(info, data)
        if symlink_entry is not None:
            link_name, target = symlink_entry
            info = zipfile.ZipInfo(filename=link_name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, target.encode("utf-8"))
    return buf.getvalue()


class _FakeAssetServer:
    """基于标准库的本地回环假 HTTP 下载服务器（仅监听 127.0.0.1 随机端口）。"""

    def __init__(self, payloads: dict[str, bytes]) -> None:
        self._payloads = dict(payloads)
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> _FakeAssetServer:
        payloads = self._payloads

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
                data = payloads.get(self.path)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)


@pytest.fixture
def isolated_app_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    data_dir = tmp_path / "app-data"
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(data_dir))
    return data_dir


def test_platform_keys_and_binary_filenames_cover_macos_windows_and_linux() -> None:
    assert comp.platform_key("darwin", "arm64") == "macos-arm64"
    assert comp.platform_key("darwin", "x86_64") == "macos-x64"
    assert comp.platform_key("win32", "AMD64") == "windows-x64"
    assert comp.platform_key("windows", "ARM64") == "windows-arm64"
    assert comp.platform_key("linux", "x86_64") == "linux-x64"
    assert comp.platform_key("linux", "aarch64") == "linux-arm64"
    assert comp.platform_key("freebsd", "amd64") == ""
    assert comp.platform_key("darwin", "armv7l") == ""

    assert comp.binary_filename("macos-arm64") == "cli-proxy-api"
    assert comp.binary_filename("macos-x64") == "cli-proxy-api"
    assert comp.binary_filename("windows-x64") == "cli-proxy-api.exe"
    assert comp.binary_filename("windows-arm64") == "cli-proxy-api.exe"
    assert comp.binary_filename("linux-x64") == "cli-proxy-api"


def test_pinned_release_manifest_integrity() -> None:
    expected_keys = {"macos-arm64", "macos-x64", "windows-x64", "windows-arm64", "linux-x64", "linux-arm64"}
    assert set(comp.RELEASES.keys()) == expected_keys
    for key, item in comp.RELEASES.items():
        assert item.size > 10_000_000
        assert len(item.sha256) == 64
        assert all(ch in "0123456789abcdef" for ch in item.sha256)
        assert item.urls and item.urls[0].startswith("https://github.com/router-for-me/CLIProxyAPI/releases/download/")
        assert comp.CLIPROXYAPI_TAG in item.urls[0]
        if key.startswith("windows-"):
            assert item.name.endswith(".zip")
        else:
            assert item.name.endswith(".tar.gz")


def test_extract_archive_handles_both_tar_gz_and_windows_zip(tmp_path: Path) -> None:
    tar_bytes = _build_tar_gz({"cli-proxy-api": b"posix-bin", "LICENSE": b"MIT"})
    tar_path = tmp_path / "CLIProxyAPI_8.1.27_darwin_aarch64.tar.gz"
    tar_path.write_bytes(tar_bytes)
    posix_out = tmp_path / "posix-out"
    extracted_posix = comp.extract_archive(tar_path, posix_out, "cli-proxy-api")
    assert extracted_posix == posix_out / "cli-proxy-api"
    assert extracted_posix.read_bytes() == b"posix-bin"
    assert (posix_out / "LICENSE").read_bytes() == b"MIT"
    if os.name != "nt":
        assert bool(extracted_posix.stat().st_mode & 0o111)

    zip_bytes = _build_zip({"cli-proxy-api.exe": b"win-bin", "LICENSE": b"MIT"})
    zip_path = tmp_path / "CLIProxyAPI_8.1.27_windows_amd64.zip"
    zip_path.write_bytes(zip_bytes)
    win_out = tmp_path / "win-out"
    extracted_win = comp.extract_archive(zip_path, win_out, "cli-proxy-api.exe")
    assert extracted_win == win_out / "cli-proxy-api.exe"
    assert extracted_win.read_bytes() == b"win-bin"
    assert (win_out / "LICENSE").read_bytes() == b"MIT"


@pytest.mark.parametrize("bad_name", ["../escape", "/abs/path", "C:/drive/path"])
def test_extract_archive_rejects_path_traversal(tmp_path: Path, bad_name: str) -> None:
    tar_path = tmp_path / "bad.tar.gz"
    tar_path.write_bytes(_build_tar_gz({bad_name: b"oops", "cli-proxy-api": b"bin"}))
    with pytest.raises(comp.ComponentInstallError):
        comp.extract_archive(tar_path, tmp_path / "out-tar", "cli-proxy-api")

    zip_path = tmp_path / "bad.zip"
    zip_path.write_bytes(_build_zip({bad_name: b"oops", "cli-proxy-api.exe": b"bin"}))
    with pytest.raises(comp.ComponentInstallError):
        comp.extract_archive(zip_path, tmp_path / "out-zip", "cli-proxy-api.exe")


def test_extract_archive_rejects_symlinks_and_missing_binary(tmp_path: Path) -> None:
    tar_sym = tmp_path / "sym.tar.gz"
    tar_sym.write_bytes(_build_tar_gz({"cli-proxy-api": b"bin"}, symlink_entry=("evil", "/etc/passwd")))
    with pytest.raises(comp.ComponentInstallError):
        comp.extract_archive(tar_sym, tmp_path / "out-sym-tar", "cli-proxy-api")

    zip_sym = tmp_path / "sym.zip"
    zip_sym.write_bytes(_build_zip({"cli-proxy-api.exe": b"bin"}, symlink_entry=("evil", "/etc/passwd")))
    with pytest.raises(comp.ComponentInstallError):
        comp.extract_archive(zip_sym, tmp_path / "out-sym-zip", "cli-proxy-api.exe")

    missing = tmp_path / "missing.tar.gz"
    missing.write_bytes(_build_tar_gz({"README.md": b"hi"}))
    with pytest.raises(comp.ComponentInstallError):
        comp.extract_archive(missing, tmp_path / "out-missing", "cli-proxy-api")


def test_install_verifies_sha256_extracts_probes_and_uninstalls(
    isolated_app_data: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = comp.platform_key()
    assert key
    binary_name = comp.binary_filename(key)
    fake_bin = _make_fake_binary_bytes()
    if key.startswith("windows-"):
        archive_name = "CLIProxyAPI_8.1.27_fake.zip"
        archive_bytes = _build_zip({binary_name: fake_bin, "LICENSE": b"MIT"})
    else:
        archive_name = "CLIProxyAPI_8.1.27_fake.tar.gz"
        archive_bytes = _build_tar_gz({binary_name: fake_bin, "LICENSE": b"MIT"})
    sha256 = hashlib.sha256(archive_bytes).hexdigest()

    with _FakeAssetServer({f"/{archive_name}": archive_bytes}) as server:
        remote = RemoteFile(
            name=archive_name,
            urls=(f"{server.base_url}/{archive_name}",),
            size=len(archive_bytes),
            sha256=sha256,
        )
        monkeypatch.setattr(comp, "manifest_files", lambda _k=None: (remote,))
        monkeypatch.setattr(comp, "_http_client", lambda: httpx.Client(trust_env=False, timeout=10.0))
        if os.name == "nt":
            # Windows 上 .exe 无法以文本批处理直接执行，单测里验证 probe_binary 的接口契约。
            monkeypatch.setattr(comp, "probe_binary", lambda _p: (True, "8.1.27", ""))

        phases: list[str] = []
        info = comp.install(progress=lambda phase, _d, _t: phases.append(phase))

        assert info["installed"] is True
        assert info["cliproxyapi"] == "8.1.27"
        assert info["outdated"] is False
        assert "download" in phases
        assert "extract" in phases
        assert "verify" in phases
        assert "done" in phases

        binary = comp.installed_binary()
        assert binary is not None and binary.is_file()
        assert binary.parent.parent == isolated_app_data / "plugins" / "subscription-proxy"
        assert not (comp.component_root() / ".downloads").exists()

        record = json.loads((comp.component_root() / "installed.json").read_text(encoding="utf-8"))
        assert record["fingerprint"] == comp.fingerprint()

        # 清单哈希变化后，应识别为可更新（outdated=True）。
        newer = RemoteFile(name=archive_name, urls=remote.urls, size=len(archive_bytes), sha256="f" * 64)
        monkeypatch.setattr(comp, "manifest_files", lambda _k=None: (newer,))
        assert comp.installed_info()["outdated"] is True

        # 卸载不得删除 auth_dir 下的 OAuth 凭据。
        auth_directory = comp.ensure_auth_dir()
        token_file = auth_directory / "sample.json"
        token_file.write_text("{}", encoding="utf-8")
        if os.name != "nt":
            assert stat.S_IMODE(auth_directory.stat().st_mode) == 0o700

        comp.uninstall()
        assert comp.installed_binary() is None
        assert comp.installed_info()["installed"] is False
        assert token_file.is_file()


def test_install_rejects_sha256_mismatch(
    isolated_app_data: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive_name = "CLIProxyAPI_8.1.27_bad.tar.gz"
    archive_bytes = _build_tar_gz({"cli-proxy-api": b"tampered"})
    with _FakeAssetServer({f"/{archive_name}": archive_bytes}) as server:
        remote = RemoteFile(
            name=archive_name,
            urls=(f"{server.base_url}/{archive_name}",),
            size=len(archive_bytes),
            sha256="0" * 64,
        )
        monkeypatch.setattr(comp, "manifest_files", lambda _k=None: (remote,))
        monkeypatch.setattr(comp, "_http_client", lambda: httpx.Client(trust_env=False, timeout=10.0))

        with pytest.raises(comp.ComponentInstallError):
            comp.install()

    assert comp.installed_binary() is None
    assert not (isolated_app_data / "plugins" / "subscription-proxy" / "installed.json").exists()


def test_install_respects_cancel_event(
    isolated_app_data: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive_name = "CLIProxyAPI_8.1.27_cancel.tar.gz"
    archive_bytes = _build_tar_gz({"cli-proxy-api": b"bin"})
    sha256 = hashlib.sha256(archive_bytes).hexdigest()
    with _FakeAssetServer({f"/{archive_name}": archive_bytes}) as server:
        remote = RemoteFile(
            name=archive_name,
            urls=(f"{server.base_url}/{archive_name}",),
            size=len(archive_bytes),
            sha256=sha256,
        )
        monkeypatch.setattr(comp, "manifest_files", lambda _k=None: (remote,))
        monkeypatch.setattr(comp, "_http_client", lambda: httpx.Client(trust_env=False, timeout=10.0))

        cancel = threading.Event()
        cancel.set()
        with pytest.raises(comp.ComponentInstallError, match="取消"):
            comp.install(cancel=cancel)
    assert comp.installed_binary() is None


def test_tighten_path_permissions_calls_icacls_helper_on_windows(tmp_path: Path) -> None:
    target = tmp_path / "secret.yaml"
    target.write_text("k: v", encoding="utf-8")
    with (
        patch.object(comp.os, "name", "nt"),
        patch("settings.restrict_windows_file_to_owner", return_value=True) as restrict,
    ):
        comp.tighten_path_permissions(target, is_dir=False)
    restrict.assert_called_once_with(target)


def test_subscription_component_routes_status_install_and_uninstall(
    isolated_app_data: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = comp.platform_key()
    binary_name = comp.binary_filename(key)
    fake_bin = _make_fake_binary_bytes()
    archive_name = "CLIProxyAPI_8.1.27_route.zip" if key.startswith("windows-") else "CLIProxyAPI_8.1.27_route.tar.gz"
    archive_bytes = (
        _build_zip({binary_name: fake_bin})
        if key.startswith("windows-")
        else _build_tar_gz({binary_name: fake_bin})
    )
    sha256 = hashlib.sha256(archive_bytes).hexdigest()

    app = create_app(auth_token="test-sidecar-token")
    headers = {"X-Translator-Token": "test-sidecar-token"}

    with _FakeAssetServer({f"/{archive_name}": archive_bytes}) as server:
        remote = RemoteFile(
            name=archive_name,
            urls=(f"{server.base_url}/{archive_name}",),
            size=len(archive_bytes),
            sha256=sha256,
        )
        monkeypatch.setattr(comp, "manifest_files", lambda _k=None: (remote,))
        monkeypatch.setattr(comp, "_http_client", lambda: httpx.Client(trust_env=False, timeout=10.0))
        if os.name == "nt":
            monkeypatch.setattr(comp, "probe_binary", lambda _p: (True, "8.1.27", ""))

        with TestClient(app) as client:
            # 未携带令牌应被回环鉴权拦截
            assert client.get("/api/plugins/subscription-proxy").status_code == 401

            # 初始状态：未安装、代理未启动（严格懒启动）
            res = client.get("/api/plugins/subscription-proxy", headers=headers)
            assert res.status_code == 200
            status = res.json()
            assert status["state"] == "missing"
            assert status["installed"] is False
            assert status["proxy"]["running"] is False
            assert "management_secret" not in json.dumps(status)

            # 发起后台安装并轮询完成
            start_res = client.post("/api/plugins/subscription-proxy/install", headers=headers)
            assert start_res.status_code == 200

            deadline = time.monotonic() + 10.0
            progress: dict = {}
            while time.monotonic() < deadline:
                progress = client.get("/api/plugins/subscription-proxy/install-progress", headers=headers).json()
                if not progress.get("running"):
                    break
                time.sleep(0.05)
            assert progress.get("phase") == "done", progress

            after = client.get("/api/plugins/subscription-proxy", headers=headers).json()
            assert after["state"] == "connected"
            assert after["installed"] is True
            assert after["version"] == "8.1.27"
            assert after["proxy"]["running"] is False

            # 官方项目页链接
            official = client.post("/api/plugins/subscription-proxy/official-download", headers=headers)
            assert official.status_code == 200
            assert official.json()["url"] == comp.OFFICIAL_CLIPROXYAPI_URL

            # 卸载前应停止受管代理并清理组件
            with patch.object(subscription_proxy, "shutdown_default_proxy") as stop_mock:
                uninstall_res = client.post("/api/plugins/subscription-proxy/uninstall", headers=headers)
            assert uninstall_res.status_code == 200
            assert uninstall_res.json()["state"] == "missing"
            assert uninstall_res.json()["installed"] is False
            stop_mock.assert_called_once()


def test_subscription_component_routes_error_cases(
    isolated_app_data: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app()
    with TestClient(app) as client:
        monkeypatch.setattr(comp, "manifest_files", lambda _k=None: ())
        res = client.post("/api/plugins/subscription-proxy/install")
        assert res.status_code == 422

        monkeypatch.setattr(route_mod._JOB, "running", lambda: True)
        conflict = client.post("/api/plugins/subscription-proxy/uninstall")
        assert conflict.status_code == 409
