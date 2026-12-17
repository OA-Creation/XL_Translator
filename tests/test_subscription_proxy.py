"""受管 CLIProxyAPI 进程宿主单测：懒启动、随机回环端口、临时密钥脱敏、系统代理与零残留退出。"""

from __future__ import annotations

import json
import os
import queue
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch

import httpx
import psutil
import pytest
from fastapi.testclient import TestClient
from loguru import logger

from api.app import create_app
from core import subscription_proxy as proxy_mod
from core import system_proxy

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _subscription_switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # 这些用例测组件和代理本身，打开订阅登录开关（默认关，关时的行为见 test_subscription_flag.py）。
    monkeypatch.setenv("TRANSLATOR_ENABLE_SUBSCRIPTION", "1")


# 假代理子进程使用自定义 server_bind 跳过 HTTPServer.server_bind 默认触发的
# socket.getfqdn("127.0.0.1") 反向 DNS 查询：在 GitHub 托管 macos-15 运行器上，
# 全新子进程冷启动调用 gethostbyaddr("127.0.0.1") 会阻塞 30s+，导致 listen() 永远
# 来不及执行并在启动超时前全部失败（真实 Go 版 CLIProxyAPI 直接 net.Listen，不走反向 DNS）。
_LOOPBACK_HTTP_SERVER_DEF = textwrap.dedent(
    """
    class _LoopbackHTTPServer(http.server.ThreadingHTTPServer):
        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            host, port = self.server_address[:2]
            self.server_name = host
            self.server_port = port
    """
).strip()


def _write_fake_proxy_binary(
    directory: Path,
    *,
    spawn_grandchild: bool = False,
    echo_secret_to_stdout: bool = False,
    fail_immediately: bool = False,
    meta_file: Path | None = None,
) -> Path:
    """构造可在 macOS / Linux / Windows 上直接执行的假 CLIProxyAPI 二进制。"""
    server_def = textwrap.indent(_LOOPBACK_HTTP_SERVER_DEF, "        ")
    script = textwrap.dedent(
        f"""
        import http.server
        import json
        import os
        import signal
        import socketserver
        import subprocess
        import sys
        import time
        from pathlib import Path

        if "-h" in sys.argv or "--help" in sys.argv:
            print("CLIProxyAPI Version: 8.1.27, Commit: test, BuiltAt: 2026-12-15", flush=True)
            sys.exit(0)

        if {fail_immediately!r}:
            print("fatal: simulated startup crash", file=sys.stderr, flush=True)
            sys.exit(2)

        cfg_path = ""
        for idx, arg in enumerate(sys.argv):
            if arg == "-config" and idx + 1 < len(sys.argv):
                cfg_path = sys.argv[idx + 1]
                break
        if not cfg_path or not Path(cfg_path).is_file():
            print("missing -config", file=sys.stderr, flush=True)
            sys.exit(3)

        raw = Path(cfg_path).read_text(encoding="utf-8")
        parsed = {{}}
        api_key = ""
        lines = raw.splitlines()
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("host:"):
                parsed["host"] = json.loads(stripped.split(":", 1)[1].strip())
            elif stripped.startswith("port:"):
                parsed["port"] = int(stripped.split(":", 1)[1].strip())
            elif stripped.startswith("secret-key:"):
                parsed["secret_key"] = json.loads(stripped.split(":", 1)[1].strip())
            elif stripped.startswith("disable-control-panel:"):
                parsed["disable_control_panel"] = stripped.split(":", 1)[1].strip() == "true"
            elif stripped.startswith("allow-remote:"):
                parsed["allow_remote"] = stripped.split(":", 1)[1].strip() == "true"
            elif stripped.startswith("proxy-url:"):
                parsed["proxy_url"] = json.loads(stripped.split(":", 1)[1].strip())
            elif stripped.startswith("auth-dir:"):
                parsed["auth_dir"] = json.loads(stripped.split(":", 1)[1].strip())
            elif stripped == "api-keys:" and i + 1 < len(lines):
                nxt = lines[i + 1].strip()
                if nxt.startswith("- "):
                    api_key = json.loads(nxt[2:].strip())
        parsed["api_key"] = api_key

        if {echo_secret_to_stdout!r}:
            # 故意在子进程日志里打印密钥与代理密码，验证宿主会彻底脱敏。
            print(f"LEAK_CHECK secret={{parsed.get('secret_key')}} key={{api_key}} proxy=http://u:pw123@1.2.3.4:8080", flush=True)

        grandchild = None
        if {spawn_grandchild!r}:
            grandchild = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(120)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        meta_path = {str(meta_file) if meta_file is not None else ''!r}
        if meta_path:
            Path(meta_path).write_text(
                json.dumps(
                    {{
                        "host": parsed.get("host"),
                        "port": parsed.get("port"),
                        "disable_control_panel": parsed.get("disable_control_panel"),
                        "allow_remote": parsed.get("allow_remote"),
                        "proxy_url": parsed.get("proxy_url"),
                        "auth_dir": parsed.get("auth_dir"),
                        "env_https_proxy": os.environ.get("HTTPS_PROXY", ""),
                        "env_no_proxy": os.environ.get("NO_PROXY", ""),
                        "config_path": cfg_path,
                        "grandchild_pid": grandchild.pid if grandchild else None,
                    }},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        secret_expected = parsed.get("secret_key", "")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/healthz":
                    body = b'{{"status":"ok"}}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/v8/management/ping":
                    if self.headers.get("X-Management-Key") == secret_expected:
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b'{{"ok":true}}')
                    else:
                        self.send_response(401)
                        self.end_headers()
                    return
                if self.path == "/management.html":
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                return

{server_def}

        server = _LoopbackHTTPServer((parsed["host"], parsed["port"]), Handler)

        def _handle_stop(_signum, _frame):
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, _handle_stop)
        if hasattr(signal, "SIGINT"):
            signal.signal(signal.SIGINT, _handle_stop)

        try:
            server.serve_forever(poll_interval=0.1)
        except SystemExit:
            pass
        finally:
            server.server_close()
            if grandchild is not None and grandchild.poll() is None:
                grandchild.terminate()
                try:
                    grandchild.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    grandchild.kill()
        """
    ).lstrip()

    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        py_file = directory / "fake_proxy_impl.py"
        py_file.write_text(script, encoding="utf-8")
        bat_file = directory / "cli-proxy-api.cmd"
        bat_file.write_text(f'@echo off\r\n"{sys.executable}" "{py_file}" %*\r\n', encoding="utf-8")
        return bat_file

    bin_path = directory / "cli-proxy-api"
    bin_path.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
    bin_path.chmod(0o755)
    return bin_path


def test_build_proxy_config_yaml_hardens_security_and_escapes_windows_paths() -> None:
    win_auth = Path(r"C:\Users\alice\AppData\Local\Translator\subscription-auth")
    yaml_text = proxy_mod.build_proxy_config_yaml(
        port=43210,
        management_secret="mgmt-secret-xyz",
        client_api_key="client-key-abc",
        auth_directory=win_auth,
        proxy_url="socks5://127.0.0.1:7890",
    )
    assert "config-version: 8" in yaml_text
    assert 'host: "127.0.0.1"' in yaml_text
    assert "port: 43210" in yaml_text
    assert "allow-remote: false" in yaml_text
    assert "disable-control-panel: true" in yaml_text
    assert "disable-auto-update-panel: true" in yaml_text
    assert "enabled: false" in yaml_text  # discovery & plugins
    assert "disabled: true" in yaml_text  # kv-store
    assert 'proxy-url: "socks5://127.0.0.1:7890"' in yaml_text
    # JSON 字符串转义确保 Windows 路径里的反斜杠在 YAML 1.2 中无损还原
    assert f"auth-dir: {json.dumps(str(win_auth))}" in yaml_text


def test_resolve_system_proxy_url_normalizes_socks4_and_redacts_bad_scheme() -> None:
    with patch.object(system_proxy, "proxy_for", return_value="socks4://alice:secretpw@127.0.0.1:1080"):
        assert proxy_mod.resolve_system_proxy_url() == "socks5://alice:secretpw@127.0.0.1:1080"

    with patch.object(system_proxy, "proxy_for", return_value="127.0.0.1:7890"):
        assert proxy_mod.resolve_system_proxy_url() == "http://127.0.0.1:7890"

    captured: list[str] = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        with patch.object(system_proxy, "proxy_for", return_value="ftp://bob:topsecret@proxy.example:21"):
            assert proxy_mod.resolve_system_proxy_url() == ""
    finally:
        logger.remove(sink_id)
    assert all("topsecret" not in line for line in captured)


def test_build_proxy_environment_merges_no_proxy_and_strips_internal_vars(tmp_path: Path) -> None:
    env = proxy_mod.build_proxy_environment(
        proxy_url="http://127.0.0.1:7890",
        runtime_dir=tmp_path,
        base_env={
            "PATH": "/usr/bin",
            "NO_PROXY": "corp.internal,10.0.0.0/8",
            "TRANSLATOR_SIDECAR_PARENT_PID": "99999",
            "OPENAI_API_KEY": "sk-should-not-leak",
        },
    )
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert "corp.internal" in env["NO_PROXY"]
    assert "127.0.0.1" in env["NO_PROXY"]
    assert "localhost" in env["NO_PROXY"]
    assert "::1" in env["NO_PROXY"]
    assert "TRANSLATOR_SIDECAR_PARENT_PID" not in env
    assert "OPENAI_API_KEY" not in env
    assert env["TMPDIR"] == str(tmp_path)


def test_proxy_host_force_kills_unresponsive_child_on_stop(tmp_path: Path) -> None:
    """进程忽略 SIGTERM 时，stop() 超时后应强制终止且不留残留进程与临时目录。"""
    if os.name == "nt":
        pytest.skip("POSIX SIGTERM ignore test")
    server_def = textwrap.indent(_LOOPBACK_HTTP_SERVER_DEF, "        ")
    script = f"#!{sys.executable}\n" + textwrap.dedent(
        f"""
        import http.server
        import signal
        import socketserver
        import sys
        from pathlib import Path

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        cfg_path = sys.argv[sys.argv.index("-config") + 1]
        port = 0
        for line in Path(cfg_path).read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("port:"):
                port = int(line.strip().split(":", 1)[1].strip())

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{{"status":"ok"}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                return

{server_def}

        _LoopbackHTTPServer(("127.0.0.1", port), H).serve_forever()
        """
    ).lstrip()
    stubborn = tmp_path / "stubborn-proxy"
    stubborn.write_text(script, encoding="utf-8")
    stubborn.chmod(0o755)
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    runtime_root = tmp_path / "runtime"
    host = proxy_mod.SubscriptionProxyHost(
        binary_resolver=lambda: stubborn,
        auth_dir_resolver=lambda: auth_dir,
        runtime_root_resolver=lambda: runtime_root,
        proxy_url_resolver=lambda: "",
        startup_timeout=8.0,
        shutdown_timeout=0.4,
    )
    ep = host.ensure_started()
    pid = ep.pid
    host.stop()
    assert host.is_running() is False
    assert not (psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE)
    assert list(runtime_root.glob("run-*")) == []


def test_proxy_host_lazy_start_and_missing_binary_error(tmp_path: Path) -> None:
    host = proxy_mod.SubscriptionProxyHost(
        binary_resolver=lambda: None,
        auth_dir_resolver=lambda: tmp_path / "auth",
        runtime_root_resolver=lambda: tmp_path / "runtime",
        proxy_url_resolver=lambda: "",
    )
    assert host.is_running() is False
    assert host.is_healthy() is False
    assert host.status() == {
        "running": False,
        "healthy": False,
        "port": None,
        "pid": None,
        "started_at": None,
        "proxy_configured": False,
    }
    with pytest.raises(proxy_mod.SubscriptionProxyNotInstalledError):
        host.ensure_started()


def test_proxy_host_full_lifecycle_secret_redaction_proxy_passthrough_and_zero_leftovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta_file = tmp_path / "meta.json"
    fake_bin = _write_fake_proxy_binary(
        tmp_path / "bin",
        spawn_grandchild=True,
        echo_secret_to_stdout=True,
        meta_file=meta_file,
    )
    auth_dir = tmp_path / "subscription-auth"
    auth_dir.mkdir()
    runtime_root = tmp_path / "runtime"
    # 预先放一个模拟上次强退残留的旧运行目录，验证启动时自动清理。
    stale_dir = runtime_root / "run-stale0001"
    stale_dir.mkdir(parents=True)
    (stale_dir / "config.yaml").write_text("stale", encoding="utf-8")

    # 即使环境变量里有一个不可达代理，回环 /healthz 也必须直连成功（trust_env=False）。
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    captured_logs: list[str] = []
    sink_id = logger.add(lambda msg: captured_logs.append(str(msg)), level="DEBUG")

    host = proxy_mod.SubscriptionProxyHost(
        binary_resolver=lambda: fake_bin,
        auth_dir_resolver=lambda: auth_dir,
        runtime_root_resolver=lambda: runtime_root,
        proxy_url_resolver=lambda: "socks5://user:pass999@127.0.0.1:7890",
        startup_timeout=10.0,
        shutdown_timeout=3.0,
    )
    try:
        endpoint = host.ensure_started()
        assert endpoint.base_url == f"http://127.0.0.1:{endpoint.port}"
        assert endpoint.port > 0
        assert host.is_running() is True
        assert host.is_healthy() is True

        # 重复调用 ensure_started 复用同一进程
        same = host.ensure_started()
        assert same == endpoint

        # 旧残留目录已被清理
        assert not stale_dir.exists()

        # repr 与 status 绝不暴露密钥
        assert endpoint.management_secret not in repr(endpoint)
        assert endpoint.api_key not in repr(endpoint)
        status = host.status()
        assert status["running"] is True
        assert status["healthy"] is True
        assert status["port"] == endpoint.port
        assert status["pid"] == endpoint.pid
        assert status["proxy_configured"] is True
        status_json = json.dumps(status)
        assert endpoint.management_secret not in status_json
        assert endpoint.api_key not in status_json
        assert "pass999" not in status_json

        # 核查配置文件与传递参数
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        assert meta["host"] == "127.0.0.1"
        assert meta["port"] == endpoint.port
        assert meta["disable_control_panel"] is True
        assert meta["allow_remote"] is False
        assert meta["proxy_url"] == "socks5://user:pass999@127.0.0.1:7890"
        assert meta["auth_dir"] == str(auth_dir)
        assert "127.0.0.1" in meta["env_no_proxy"]
        assert "localhost" in meta["env_no_proxy"]

        config_path = Path(meta["config_path"])
        assert config_path.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(config_path.stat().st_mode) == 0o600

        # 验证管理接口认证与 Web 控制面板关闭
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            ok_resp = client.get(
                f"{endpoint.management_base_url}/ping",
                headers={"X-Management-Key": endpoint.management_secret},
            )
            assert ok_resp.status_code == 200
            bad_resp = client.get(
                f"{endpoint.management_base_url}/ping",
                headers={"X-Management-Key": "wrong-secret"},
            )
            assert bad_resp.status_code == 401
            panel_resp = client.get(f"{endpoint.base_url}/management.html")
            assert panel_resp.status_code == 404

        pid = endpoint.pid
        grandchild_pid = meta["grandchild_pid"]
        assert grandchild_pid is not None

        # 优雅退出：主进程、孙进程全部退出，临时配置与目录彻底删除
        host.stop()
        assert host.is_running() is False
        assert host.is_healthy() is False
        assert not config_path.exists()
        assert not config_path.parent.exists()
        assert not (psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE)
        assert not (
            psutil.pid_exists(grandchild_pid)
            and psutil.Process(grandchild_pid).status() != psutil.STATUS_ZOMBIE
        )

        # 确认全部日志和缓冲输出中绝不出现密钥或代理密码
        all_text = "\n".join([*captured_logs, *host.recent_output()])
        assert endpoint.management_secret not in all_text
        assert endpoint.api_key not in all_text
        assert "pass999" not in all_text
        assert "pw123" not in all_text
    finally:
        host.stop()
        logger.remove(sink_id)


@pytest.mark.timeout(60, method="thread")
def test_proxy_host_restarts_cleanly_after_unexpected_crash(tmp_path: Path) -> None:
    fake_bin = _write_fake_proxy_binary(tmp_path / "bin")
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    host = proxy_mod.SubscriptionProxyHost(
        binary_resolver=lambda: fake_bin,
        auth_dir_resolver=lambda: auth_dir,
        runtime_root_resolver=lambda: tmp_path / "runtime",
        proxy_url_resolver=lambda: "",
        startup_timeout=10.0,
    )
    try:
        first = host.ensure_started()
        psutil.Process(first.pid).kill()
        psutil.Process(first.pid).wait(timeout=3.0)
        assert host.is_running() is False

        second = host.ensure_started()
        assert second.pid != first.pid
        assert second.management_secret != first.management_secret
        assert second.api_key != first.api_key
        assert host.is_healthy() is True
    finally:
        host.stop()


def test_cleanup_skips_stdout_close_while_reader_thread_alive(tmp_path: Path) -> None:
    """Windows 上读线程仍阻塞在管道 ReadFile 时，主线程不得同步 close() 管道，避免永久死锁。"""
    closed: list[bool] = []

    class _FakeStdout:
        def close(self) -> None:
            closed.append(True)

    class _FakeProcess:
        pid = 999999
        stdout = _FakeStdout()

        def poll(self) -> int:
            return 0

    class _StuckReader:
        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            return

    host = proxy_mod.SubscriptionProxyHost(
        binary_resolver=lambda: None,
        auth_dir_resolver=lambda: tmp_path / "auth",
        runtime_root_resolver=lambda: tmp_path / "runtime",
        proxy_url_resolver=lambda: "",
    )
    host._process = _FakeProcess()  # type: ignore[assignment]
    host._reader_thread = _StuckReader()  # type: ignore[assignment]
    with patch.object(proxy_mod, "_terminate_process_tree"):
        host.stop(timeout=0.1)
    assert closed == []


def test_terminate_process_tree_windows_reaps_orphans_after_parent_exit(tmp_path: Path) -> None:
    """父进程（如 .cmd 包装的 cmd.exe）先退出时，仅回收命令行或可执行路径匹配本次代理的遗留子进程。"""
    terminated: list[int] = []
    run_dir = tmp_path / "runtime" / "run-deadbeef1234"
    proxy_bin = tmp_path / "plugins" / "subscription-proxy" / "cli-proxy-api.exe"

    class _FakeProc:
        def __init__(
            self,
            pid: int,
            ppid: int,
            create_time: float,
            *,
            cmdline: list[str],
            exe: str,
            kids: list[_FakeProc] | None = None,
        ) -> None:
            self.pid = pid
            self.info = {
                "pid": pid,
                "ppid": ppid,
                "create_time": create_time,
                "cmdline": cmdline,
                "exe": exe,
            }
            self._kids = kids or []
            self._running = True

        def children(self, recursive: bool = True) -> list[_FakeProc]:
            return list(self._kids)

        def terminate(self) -> None:
            terminated.append(self.pid)
            self._running = False

        def is_running(self) -> bool:
            return self._running

        def status(self) -> str:
            return psutil.STATUS_RUNNING

    class _ExitedParent:
        pid = 4242

        def poll(self) -> int:
            return 1

    grandchild = _FakeProc(
        pid=4244,
        ppid=4243,
        create_time=1001.0,
        cmdline=["python.exe", "-c", "import time; time.sleep(120)"],
        exe=r"C:\Python311\python.exe",
    )
    child_by_cmdline = _FakeProc(
        pid=4243,
        ppid=4242,
        create_time=1000.5,
        cmdline=["python.exe", "fake_proxy_impl.py", "-config", str(run_dir / "config.yaml")],
        exe=r"C:\Python311\python.exe",
        kids=[grandchild],
    )
    child_by_exe = _FakeProc(
        pid=4245,
        ppid=4242,
        create_time=1000.6,
        cmdline=[str(proxy_bin)],
        exe=str(proxy_bin),
    )
    unrelated_old = _FakeProc(
        pid=4299,
        ppid=4242,
        create_time=900.0,
        cmdline=["python.exe", "-config", str(run_dir / "config.yaml")],
        exe=r"C:\Python311\python.exe",
    )
    # 模拟 Windows 复用父 PID 4242 后由无关用户进程派生的子进程：ppid 与启动时间都匹配，但命令行与 exe 均不匹配。
    unrelated_reused_pid = _FakeProc(
        pid=4300,
        ppid=4242,
        create_time=1001.2,
        cmdline=["notepad.exe", r"C:\Users\alice\Documents\notes.txt"],
        exe=r"C:\Windows\System32\notepad.exe",
    )

    with (
        patch.object(proxy_mod.psutil, "Process", side_effect=psutil.NoSuchProcess(4242)),
        patch.object(
            proxy_mod.psutil,
            "process_iter",
            return_value=[child_by_cmdline, child_by_exe, unrelated_old, unrelated_reused_pid],
        ),
    ):
        proxy_mod._terminate_process_tree_windows(
            _ExitedParent(),  # type: ignore[arg-type]
            timeout=0.2,
            started_after=1000.0,
            runtime_dir=run_dir,
            binary=proxy_bin,
        )

    assert sorted(terminated) == [4243, 4244, 4245]
    assert 4300 not in terminated


def test_find_orphaned_windows_children_never_kills_without_identity_anchor() -> None:
    """既未提供 runtime_dir 也未提供 binary 时，不得仅凭 ppid 匹配回收任何进程。"""
    with patch.object(proxy_mod.psutil, "process_iter") as iter_mock:
        assert proxy_mod._find_orphaned_windows_children(4242, 1000.0) == []
    iter_mock.assert_not_called()


def test_proxy_host_reports_startup_crash_and_cleans_runtime_dir(tmp_path: Path) -> None:
    bad_bin = _write_fake_proxy_binary(tmp_path / "bin", fail_immediately=True)
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    runtime_root = tmp_path / "runtime"
    host = proxy_mod.SubscriptionProxyHost(
        binary_resolver=lambda: bad_bin,
        auth_dir_resolver=lambda: auth_dir,
        runtime_root_resolver=lambda: runtime_root,
        proxy_url_resolver=lambda: "",
        startup_timeout=5.0,
    )
    with pytest.raises(proxy_mod.SubscriptionProxyError, match="异常退出"):
        host.ensure_started()
    assert host.is_running() is False
    # 失败后临时配置目录已被清理
    assert list(runtime_root.glob("run-*")) == []


def test_app_lifespan_shutdown_stops_default_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch.object(proxy_mod, "shutdown_default_proxy") as stop_mock:
        app = create_app()
        with TestClient(app):
            stop_mock.assert_not_called()
        stop_mock.assert_called_once()


def test_fake_proxy_binds_loopback_without_reverse_dns_lookup(tmp_path: Path) -> None:
    """假代理绑定 127.0.0.1 时不得触发 socket.getfqdn / gethostbyaddr 反向 DNS（避免 macos-15 30s 卡死）。"""
    fake_bin = _write_fake_proxy_binary(tmp_path / "bin")
    impl_path = fake_bin.with_name("fake_proxy_impl.py") if os.name == "nt" else fake_bin
    poison = (
        "import socket as _guard_socket\n"
        "def _forbid_reverse_dns(*_args, **_kwargs):\n"
        "    raise AssertionError('fake proxy must not trigger reverse DNS lookup')\n"
        "_guard_socket.getfqdn = _forbid_reverse_dns\n"
        "_guard_socket.gethostbyaddr = _forbid_reverse_dns\n"
    )
    source = impl_path.read_text(encoding="utf-8")
    assert "import http.server\n" in source
    impl_path.write_text(source.replace("import http.server\n", f"import http.server\n{poison}", 1), encoding="utf-8")
    if os.name != "nt":
        impl_path.chmod(0o755)

    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    host = proxy_mod.SubscriptionProxyHost(
        binary_resolver=lambda: fake_bin,
        auth_dir_resolver=lambda: auth_dir,
        runtime_root_resolver=lambda: tmp_path / "runtime",
        proxy_url_resolver=lambda: "",
        startup_timeout=5.0,
        shutdown_timeout=2.0,
    )
    try:
        endpoint = host.ensure_started()
        assert endpoint.port > 0
        assert host.is_healthy() is True
    finally:
        host.stop()


def test_real_sidecar_exit_leaves_zero_proxy_processes(tmp_path: Path) -> None:
    """端到端验证：通过真实 api.launcher 启停侧车，退出后零残留订阅代理进程。"""
    fake_bin = _write_fake_proxy_binary(tmp_path / "bin", spawn_grandchild=True)
    meta_file = tmp_path / "sidecar-proxy-meta.json"
    stderr_file = tmp_path / "sidecar.stderr"
    # 通过一段启动脚本先在侧车里拉起受管代理，再走标准 /api/system/shutdown 关机。
    runner = textwrap.dedent(
        f"""
        import json
        from pathlib import Path
        from core import subscription_proxy

        host = subscription_proxy.get_default_proxy()
        host._binary_resolver = lambda: Path({str(fake_bin)!r})
        host._proxy_url_resolver = lambda: ""
        ep = host.ensure_started()
        Path({str(meta_file)!r}).write_text(json.dumps({{"proxy_pid": ep.pid}}), encoding="utf-8")

        from api import launcher
        launcher.main()
        """
    )
    with tempfile.TemporaryDirectory() as app_data, stderr_file.open("w+", encoding="utf-8") as stderr_handle:
        env = {
            **os.environ,
            "TRANSLATOR_APP_DATA_DIR": app_data,
            "PYTHONUNBUFFERED": "1",
        }
        env.pop("TRANSLATOR_SIDECAR_PARENT_PID", None)
        process = subprocess.Popen(
            [sys.executable, "-c", runner],
            cwd=REPO_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr_handle,
            text=True,
        )
        try:
            assert process.stdout is not None
            line_queue: queue.Queue[str] = queue.Queue(maxsize=1)

            def _read_handshake() -> None:
                assert process.stdout is not None
                line_queue.put(process.stdout.readline())

            reader = threading.Thread(target=_read_handshake, daemon=True)
            reader.start()
            try:
                handshake = line_queue.get(timeout=30.0)
            except queue.Empty as exc:
                stderr_handle.flush()
                stderr_tail = stderr_file.read_text(encoding="utf-8", errors="replace")[-1000:].strip()
                detail = f" (returncode={process.poll()}, stderr={stderr_tail!r})" if stderr_tail else ""
                raise AssertionError(f"sidecar 启动握手在 30s 内未返回{detail}") from exc
            if not handshake.strip():
                stderr_handle.flush()
                stderr_tail = stderr_file.read_text(encoding="utf-8", errors="replace")[-1000:].strip()
                raise AssertionError(
                    f"sidecar 启动握手为空 (returncode={process.poll()}, stderr={stderr_tail!r})"
                )
            fields = dict(part.split("=", 1) for part in handshake.split())
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            proxy_pid = int(meta["proxy_pid"])
            assert psutil.pid_exists(proxy_pid)

            req = urllib.request.Request(
                f"http://127.0.0.1:{fields['PORT']}/api/system/shutdown",
                method="POST",
                headers={"X-Translator-Token": fields["TOKEN"]},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                assert resp.status == 202

            assert process.wait(timeout=30) == 0
            # 给 OS 极短时间回收进程表
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not (psutil.pid_exists(proxy_pid) and psutil.Process(proxy_pid).status() != psutil.STATUS_ZOMBIE):
                    break
                time.sleep(0.05)
            assert not (psutil.pid_exists(proxy_pid) and psutil.Process(proxy_pid).status() != psutil.STATUS_ZOMBIE)
        finally:
            if process.poll() is None:
                try:
                    for child in psutil.Process(process.pid).children(recursive=True):
                        try:
                            child.kill()
                        except psutil.Error:
                            pass
                except psutil.Error:
                    pass
                process.kill()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            if process.stdout is not None:
                process.stdout.close()
