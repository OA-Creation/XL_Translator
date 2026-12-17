"""受管订阅代理组件（CLIProxyAPI）安装器与接口单测。"""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import socketserver
import stat
import subprocess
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

import settings as settings_module
from api.app import create_app
from api.routes import subscription_component as route_mod
from core import maintenance, subscription_auth_store, subscription_proxy
from core import subscription_component as comp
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
    monkeypatch.setattr(settings_module, "APP_DATA_DIR", data_dir)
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


def test_auth_dir_single_source_matches_when_only_settings_app_data_dir_patched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """只 patch settings.APP_DATA_DIR（不改环境变量）时，代理写凭据目录与维护页目录完全一致。"""
    env_dir = tmp_path / "env-other"
    patched_dir = tmp_path / "settings-patched"
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(env_dir))
    monkeypatch.setattr(settings_module, "APP_DATA_DIR", patched_dir)
    monkeypatch.setattr(settings_module, "KEYS_PATH", patched_dir / "keys.json")

    expected = patched_dir / "subscription-auth"
    assert comp.auth_dir() == expected
    assert subscription_auth_store.subscription_auth_dir() == expected

    proxy_host = subscription_proxy.SubscriptionProxyHost()
    proxy_auth_dir = proxy_host._auth_dir_resolver()
    assert proxy_auth_dir == expected
    assert proxy_auth_dir.is_dir()

    cred_file = proxy_auth_dir / "codex-patched.json"
    cred_file.write_text('{"access_token": "tok"}', encoding="utf-8")
    assert subscription_auth_store.count_subscription_auth_files() == 1
    overview = maintenance.data_overview()
    keys_cat = next(c for c in overview["categories"] if c["id"] == "keys")
    assert keys_cat["subscription_auth_count"] == 1

    cleared = maintenance.clear_keys()
    assert cleared.removed_count >= 1
    assert subscription_auth_store.count_subscription_auth_files() == 0
    assert not expected.exists()


def test_auth_dir_single_source_matches_under_env_override_and_production_default(
    tmp_path: Path,
) -> None:
    """进程启动前通过 TRANSLATOR_APP_DATA_DIR 覆盖及默认生产路径下，两端目录完全一致。"""
    repo_root = Path(__file__).resolve().parents[1]

    # 1) TRANSLATOR_APP_DATA_DIR 覆盖：代理写凭据目录 == 维护页计数与清理目录 == get_app_data_dir()/subscription-auth
    override_dir = tmp_path / "env-override-app-data"
    override_env = os.environ.copy()
    override_env["TRANSLATOR_APP_DATA_DIR"] = str(override_dir)
    override_env["PYTHONPATH"] = str(repo_root)
    override_script = (
        "import json, os\n"
        "from pathlib import Path\n"
        "env_dir = os.environ.get('TRANSLATOR_APP_DATA_DIR', '')\n"
        f"assert env_dir and Path(env_dir).resolve() == Path({str(override_dir)!r}).resolve()\n"
        "from core import app_paths, maintenance, subscription_auth_store, subscription_component, subscription_proxy\n"
        "expected = app_paths.get_app_data_dir() / 'subscription-auth'\n"
        "assert subscription_component.auth_dir() == expected\n"
        "assert subscription_auth_store.subscription_auth_dir() == expected\n"
        "proxy_dir = subscription_proxy.SubscriptionProxyHost()._auth_dir_resolver()\n"
        "assert proxy_dir == expected\n"
        "(proxy_dir / 'sub.json').write_text(json.dumps({'k': 'v'}), encoding='utf-8')\n"
        "overview = maintenance.data_overview()\n"
        "keys_cat = next(c for c in overview['categories'] if c['id'] == 'keys')\n"
        "assert keys_cat['subscription_auth_count'] == 1\n"
        "maintenance.clear_keys()\n"
        "assert subscription_auth_store.count_subscription_auth_files() == 0\n"
        "assert not expected.exists()\n"
    )
    proc_override = subprocess.run(
        [sys.executable, "-c", override_script],
        cwd=str(repo_root),
        env=override_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc_override.returncode == 0, proc_override.stderr or proc_override.stdout

    # 2) 未设 TRANSLATOR_APP_DATA_DIR（模拟生产默认解析，改写临时 HOME/LOCALAPPDATA/XDG，不触碰真实用户目录）
    fake_home = tmp_path / "fake-home"
    prod_env = os.environ.copy()
    prod_env.pop("TRANSLATOR_APP_DATA_DIR", None)
    prod_env["HOME"] = str(fake_home)
    prod_env["USERPROFILE"] = str(fake_home)
    prod_env["LOCALAPPDATA"] = str(fake_home / "AppData" / "Local")
    prod_env["XDG_DATA_HOME"] = str(fake_home / ".local" / "share")
    prod_env["PYTHONPATH"] = str(repo_root)
    prod_script = (
        "import os\n"
        "from pathlib import Path\n"
        f"fake_root = Path({str(fake_home)!r}).resolve()\n"
        "assert Path.home().resolve() == fake_root\n"
        "assert Path(os.environ['LOCALAPPDATA']).resolve().is_relative_to(fake_root)\n"
        "from core import app_paths, subscription_auth_store, subscription_component\n"
        "expected = app_paths.get_app_data_dir() / 'subscription-auth'\n"
        "assert expected.resolve().is_relative_to(fake_root)\n"
        "assert subscription_component.auth_dir() == expected\n"
        "assert subscription_auth_store.subscription_auth_dir() == expected\n"
    )
    proc_prod = subprocess.run(
        [sys.executable, "-c", prod_script],
        cwd=str(repo_root),
        env=prod_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc_prod.returncode == 0, proc_prod.stderr or proc_prod.stdout


def test_tighten_path_permissions_posix_modes_match_auth_store(
    isolated_app_data: Path,
) -> None:
    """POSIX 上目录 0700、文件 0600 与 origin/main 及 subscription_auth_store 一致。"""
    if os.name == "nt":
        pytest.skip("POSIX chmod mode check only applies off Windows")

    auth_directory = comp.ensure_auth_dir()
    assert auth_directory == isolated_app_data / "subscription-auth"
    assert stat.S_IMODE(auth_directory.stat().st_mode) == 0o700

    auth_directory.chmod(0o755)
    comp.tighten_path_permissions(auth_directory, is_dir=True)
    assert stat.S_IMODE(auth_directory.stat().st_mode) == 0o700

    config_file = auth_directory / "config.yaml"
    config_file.write_text("port: 0\n", encoding="utf-8")
    config_file.chmod(0o644)
    comp.tighten_path_permissions(config_file, is_dir=False)
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600


def test_ensure_auth_dir_and_tighten_permissions_windows_mock_parity(
    isolated_app_data: Path,
    tmp_path: Path,
) -> None:
    """Windows 分支下，component 与 auth_store 走完全一致的 icacls 目录 (OI)(CI)F 与文件 F 调用。"""
    completed = subprocess.CompletedProcess(args=["icacls"], returncode=0, stdout=b"", stderr=b"")
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    secret_file = runtime_dir / "config.yaml"
    secret_file.write_text("k: v\n", encoding="utf-8")

    with (
        patch.object(subscription_auth_store.os, "name", "nt"),
        patch.object(settings_module.os, "name", "nt"),
        patch.dict(os.environ, {"USERNAME": "maple", "USERDOMAIN": "WORKSTATION"}, clear=False),
        patch.object(subprocess, "run", return_value=completed) as run_mock,
    ):
        auth_directory = comp.ensure_auth_dir()
        comp.tighten_path_permissions(runtime_dir, is_dir=True)
        comp.tighten_path_permissions(secret_file, is_dir=False)

    assert auth_directory == isolated_app_data / "subscription-auth"
    assert run_mock.call_count == 3
    auth_cmd = run_mock.call_args_list[0].args[0]
    assert auth_cmd[:4] == ["icacls", str(auth_directory), "/inheritance:r", "/grant:r"]
    assert "WORKSTATION\\maple:(OI)(CI)F" in auth_cmd
    assert "/Q" in auth_cmd
    assert run_mock.call_args_list[0].kwargs.get("stdin") is subprocess.DEVNULL
    assert run_mock.call_args_list[0].kwargs.get("timeout") == 10

    runtime_cmd = run_mock.call_args_list[1].args[0]
    assert runtime_cmd[:4] == ["icacls", str(runtime_dir), "/inheritance:r", "/grant:r"]
    assert "WORKSTATION\\maple:(OI)(CI)F" in runtime_cmd
    assert "/Q" in runtime_cmd
    assert run_mock.call_args_list[1].kwargs.get("stdin") is subprocess.DEVNULL
    assert run_mock.call_args_list[1].kwargs.get("timeout") == 10

    file_cmd = run_mock.call_args_list[2].args[0]
    assert file_cmd[:4] == ["icacls", str(secret_file), "/inheritance:r", "/grant:r"]
    assert "WORKSTATION\\maple:F" in file_cmd
    assert "/Q" in file_cmd
    assert run_mock.call_args_list[2].kwargs.get("stdin") is subprocess.DEVNULL
    assert run_mock.call_args_list[2].kwargs.get("timeout") == 10


def test_icacls_timeout_logs_warning_and_returns_false_without_blocking(tmp_path: Path) -> None:
    """icacls 超时应记 warning 并返回 False，不得抛异常或阻塞。"""
    from loguru import logger

    dir_target = tmp_path / "dir-timeout"
    dir_target.mkdir()
    file_target = dir_target / "secret.json"
    file_target.write_text("{}", encoding="utf-8")

    warnings: list[str] = []
    sink_id = logger.add(lambda msg: warnings.append(str(msg)), level="WARNING")
    try:
        with (
            patch.object(subscription_auth_store.os, "name", "nt"),
            patch.object(settings_module.os, "name", "nt"),
            patch.dict(os.environ, {"USERNAME": "maple", "USERDOMAIN": "WORKSTATION"}, clear=False),
            patch.object(
                subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["icacls"], timeout=10),
            ),
        ):
            assert subscription_auth_store.restrict_windows_dir_to_owner(dir_target) is False
            assert settings_module.restrict_windows_file_to_owner(file_target) is False
    finally:
        logger.remove(sink_id)

    assert any("超时" in line for line in warnings), warnings
    assert len(warnings) >= 2


def test_ensure_auth_dir_upgrades_legacy_acl_in_place_without_losing_data(
    isolated_app_data: Path,
) -> None:
    """已存在且按旧 ACL/宽松权限建的凭据目录，下次调用补设新 ACL，不删不搬已有凭据文件（Windows 与 POSIX 均真跑）。"""
    auth_directory = isolated_app_data / "subscription-auth"
    auth_directory.mkdir(parents=True, exist_ok=True)
    existing = auth_directory / "existing-account.json"
    payload = '{"refresh_token": "keep-existing-credential"}'
    existing.write_text(payload, encoding="utf-8")

    if os.name == "nt":
        # 模拟旧版 component.tighten_path_permissions(..., is_dir=True) 留下的目录 ACL（无 (OI)(CI) 继承）。
        assert settings_module.restrict_windows_file_to_owner(auth_directory) is True
    else:
        auth_directory.chmod(0o755)
        existing.chmod(0o644)

    resolved = comp.ensure_auth_dir()
    assert resolved == auth_directory
    assert existing.is_file()
    assert existing.read_text(encoding="utf-8") == payload
    assert list(auth_directory.iterdir()) == [existing]

    if os.name == "nt":
        inspected = subprocess.run(
            ["icacls", str(auth_directory)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=True,
        )
        assert "(oi)(ci)(f)" in inspected.stdout.lower(), inspected.stdout
    else:
        assert stat.S_IMODE(auth_directory.stat().st_mode) == 0o700


def test_ensure_auth_dir_rejects_symlink_or_junction_directory_without_fallback(
    isolated_app_data: Path,
    tmp_path: Path,
) -> None:
    """凭据目录若是符号链接（含 Windows 目录联接点）应报清晰中文错，不静默改用别处也不改外部目录（Windows 与 POSIX 均真跑）。"""
    isolated_app_data.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-target"
    outside.mkdir(parents=True, exist_ok=True)
    sentinel = outside / "keep.txt"
    sentinel.write_text("do-not-touch", encoding="utf-8")
    if os.name != "nt":
        outside.chmod(0o755)

    link_path = isolated_app_data / "subscription-auth"
    try:
        link_path.symlink_to(outside, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi

        _winapi.CreateJunction(str(outside), str(link_path))

    try:
        with pytest.raises(ValueError, match="符号链接"):
            comp.ensure_auth_dir()

        # 不静默另建目录，也不修改外部目标。
        assert list(isolated_app_data.iterdir()) == [link_path]
        assert list(outside.iterdir()) == [sentinel]
        assert sentinel.read_text(encoding="utf-8") == "do-not-touch"

        # tighten_path_permissions 遇到符号链接/联接点同样不穿透到外部目录。
        comp.tighten_path_permissions(link_path, is_dir=True)
        if os.name != "nt":
            assert stat.S_IMODE(outside.stat().st_mode) == 0o755
    finally:
        if link_path.is_symlink():
            link_path.unlink()
        elif os.name == "nt" and os.path.lexists(link_path):
            os.rmdir(link_path)
