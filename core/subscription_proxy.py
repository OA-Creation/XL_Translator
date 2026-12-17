"""受管 CLIProxyAPI 本地代理进程的生命周期宿主（按需懒启动、健康检查、优雅退出）。

设计要点：
- 懒启动：侧车启动时不拉起子进程，仅在首次需要订阅代理能力时启动；
- 最小暴露面：强制绑定 ``127.0.0.1`` 随机空闲端口，关闭 Web 控制面板与局域网发现；
- 运行期临时密钥：每次启动生成全新的 256-bit ``management_secret`` 与 ``client_api_key``，
  仅写入 ``0600``（Windows 经 ``icacls`` 收紧）的临时配置文件，绝不走命令行参数、绝不写日志、
  绝不出现在状态接口响应中；
- 系统代理透传：通过 ``core.system_proxy`` 读取操作系统与环境变量代理配置，规范化后同时
  写入 ``requests.proxy-url`` 与子进程环境变量，并确保 ``127.0.0.1,localhost,::1`` 在 ``NO_PROXY`` 中；
- 零残留退出：优雅停止并递归清理子进程树，同步删除临时运行目录与临时配置；在 ``atexit``、
  FastAPI lifespan 及 ``api.launcher`` 退出链中均有兜底。

本模块在 ``core`` 下，不能从 ``api`` 导入。
"""

from __future__ import annotations

import atexit
import collections
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psutil
from loguru import logger

from core import subscription_component, subscription_gate, system_proxy

DEFAULT_STARTUP_TIMEOUT_SECONDS = 15.0
DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 3.0
DEFAULT_HEALTH_POLL_INTERVAL_SECONDS = 0.1
DEFAULT_HEALTH_REQUEST_TIMEOUT_SECONDS = 1.5
_MAX_START_ATTEMPTS = 3
_OUTPUT_TAIL_LINES = 40
_OUTPUT_LINE_MAX_CHARS = 400
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})
_PROXY_PROBE_URLS = ("https://api.openai.com", "http://api.openai.com")
_LOOPBACK_NO_PROXY = ("127.0.0.1", "localhost", "::1")
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")
_RUNTIME_DIR_PREFIX = "run-"

# 透传给 CLIProxyAPI 的基础系统环境变量（不透传 Translator 侧车内部环境变量）。
_BASE_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)
_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


class SubscriptionProxyError(RuntimeError):
    """订阅代理进程启动或通信失败。"""


class SubscriptionProxyNotInstalledError(SubscriptionProxyError):
    """订阅登录组件尚未安装。"""


class SubscriptionDisabledError(SubscriptionProxyError):
    """订阅登录开关（internal_switches.subscription_accounts_enabled）关着。"""


@dataclass(frozen=True)
class ProxyEndpoint:
    """运行中受管 CLIProxyAPI 实例的连接信息（repr 不暴露任何密钥）。"""

    base_url: str
    port: int
    api_base_url: str
    management_base_url: str
    api_key: str
    management_secret: str
    pid: int
    auth_dir: Path

    def __repr__(self) -> str:
        return (
            f"ProxyEndpoint(base_url={self.base_url!r}, port={self.port!r}, "
            f"pid={self.pid!r}, auth_dir={str(self.auth_dir)!r})"
        )


def _redact_url_credentials(text: str) -> str:
    return _URL_CREDENTIALS_RE.sub(r"\1[redacted]@", text)


def _redact_text(text: str, secrets_to_hide: tuple[str, ...]) -> str:
    cleaned = _redact_url_credentials(text)
    for secret in secrets_to_hide:
        if secret:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


def resolve_system_proxy_url() -> str:
    """读取当前系统/环境代理并规范化为 CLIProxyAPI 支持的 URL；无代理或不可用时返回空串。"""
    raw = ""
    for target in _PROXY_PROBE_URLS:
        try:
            candidate = system_proxy.proxy_for(target)
        except Exception as exc:  # noqa: BLE001 - 读不到系统代理时按直连处理
            logger.debug(f"[订阅代理] 读取系统代理设置失败，按直连处理：{exc!r}")
            continue
        if candidate:
            raw = candidate.strip()
            break
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    normalized = system_proxy.normalize_proxy_url(raw)
    try:
        parsed = httpx.URL(normalized)
    except Exception as exc:  # noqa: BLE001 - 无法解析的代理地址不透传
        logger.warning(f"[订阅代理] 系统代理地址无法解析，改为直连：{exc!r}")
        return ""
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_PROXY_SCHEMES or not parsed.host:
        logger.warning(
            f"[订阅代理] 系统代理类型不受支持（{_redact_url_credentials(normalized)}），改为直连"
        )
        return ""
    return normalized


def _merge_no_proxy(existing: str) -> str:
    items: list[str] = []
    seen: set[str] = set()
    for part in existing.split(","):
        cleaned = part.strip()
        if cleaned and cleaned.lower() not in seen:
            items.append(cleaned)
            seen.add(cleaned.lower())
    for host in _LOOPBACK_NO_PROXY:
        if host.lower() not in seen:
            items.append(host)
            seen.add(host.lower())
    return ",".join(items)


def build_proxy_environment(
    *,
    proxy_url: str,
    runtime_dir: Path,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """构造 CLIProxyAPI 子进程环境：传递必要系统变量与代理配置，隔离临时目录并保护回环直连。"""
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for key in _BASE_ENV_KEYS:
        value = source.get(key)
        if value:
            env[key] = value
    for key in _PROXY_ENV_KEYS:
        value = source.get(key)
        if value:
            env[key] = system_proxy.normalize_proxy_url(value) if "proxy" in key.lower() and "no" not in key.lower() else value

    # 操作系统图形界面代理（macOS 系统设置 / Windows Internet 选项）不会自动出现在进程环境变量里，
    # 补充写入环境变量可确保 Go 标准库与子进程内所有请求行为一致。
    if proxy_url:
        env.setdefault("HTTPS_PROXY", proxy_url)
        env.setdefault("https_proxy", proxy_url)
        env.setdefault("HTTP_PROXY", proxy_url)
        env.setdefault("http_proxy", proxy_url)
        # 补充系统设置里的 NO_PROXY 排除项
        sys_no_proxy = ""
        try:
            sys_no_proxy = str(urllib.request.getproxies().get("no") or "")
        except Exception as exc:  # noqa: BLE001 - best effort
            logger.debug(f"[订阅代理] 读取系统 NO_PROXY 失败，已忽略：{exc!r}")
        combined_no_proxy = ",".join(
            part for part in (env.get("NO_PROXY") or env.get("no_proxy") or "", sys_no_proxy) if part
        )
        merged = _merge_no_proxy(combined_no_proxy)
    else:
        merged = _merge_no_proxy(env.get("NO_PROXY") or env.get("no_proxy") or "")

    env["NO_PROXY"] = merged
    env["no_proxy"] = merged
    env["TMPDIR"] = str(runtime_dir)
    env["TEMP"] = str(runtime_dir)
    env["TMP"] = str(runtime_dir)
    return env


def _yaml_str(value: str) -> str:
    # JSON 双引号字符串是合法的 YAML 1.2 标量，能正确转义 Windows 路径反斜杠、引号与换行。
    return json.dumps(value, ensure_ascii=False)


def build_proxy_config_yaml(
    *,
    port: int,
    management_secret: str,
    client_api_key: str,
    auth_directory: Path,
    proxy_url: str = "",
    shutdown_timeout_seconds: int = 3,
) -> str:
    """生成受管 CLIProxyAPI v8 临时配置 YAML（不依赖 PyYAML）。"""
    lines = [
        "config-version: 8",
        "server:",
        '  host: "127.0.0.1"',
        f"  port: {int(port)}",
        f"  shutdown-timeout: {max(0, int(shutdown_timeout_seconds))}",
        "  discovery:",
        "    enabled: false",
        "  kv-store:",
        "    disabled: true",
        "management:",
        "  allow-remote: false",
        f"  secret-key: {_yaml_str(management_secret)}",
        "  disable-control-panel: true",
        "  disable-auto-update-panel: true",
        "access:",
        "  api-keys:",
        f"    - {_yaml_str(client_api_key)}",
        "requests:",
        f"  proxy-url: {_yaml_str(proxy_url)}",
        "oauth:",
        f"  auth-dir: {_yaml_str(str(auth_directory))}",
        "observability:",
        "  logs:",
        "    debug: false",
        "    logging-to-file: false",
        "    request-log: false",
        "  usage:",
        "    usage-statistics-enabled: true",
        "plugins:",
        "  enabled: false",
        "",
    ]
    return "\n".join(lines)


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _default_runtime_root() -> Path:
    return subscription_component.component_root() / "runtime"


def _write_private_config(path: Path, content: str) -> None:
    """写入仅本机当前用户可读的临时配置文件（先设权限再写内容，避免短暂暴露密钥）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path.write_text(content, encoding="utf-8")
        subscription_component.tighten_path_permissions(path, is_dir=False)
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
    finally:
        if fd >= 0:
            os.close(fd)
    subscription_component.tighten_path_permissions(path, is_dir=False)


def _probe_healthz(base_url: str, timeout: float) -> bool:
    """直连回环健康检查接口（禁用环境代理，防止走系统代理）。"""
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            response = client.get(f"{base_url}/healthz")
            return response.status_code == 200
    except httpx.HTTPError:
        return False


def _terminate_process_tree_posix(process: subprocess.Popen[str], timeout: float) -> None:
    """POSIX 上利用独立进程组（start_new_session=True）毫秒级优雅停止并回收整个子进程树。"""
    pgid = process.pid

    killpg = getattr(os, "killpg", None)

    def _signal_group(sig: int) -> None:
        if killpg is None:
            if process.poll() is None:
                try:
                    process.terminate() if sig == signal.SIGTERM else process.kill()
                except OSError as inner:
                    logger.debug(f"[订阅代理] 单进程发信号失败：{inner!r}")
            return
        try:
            killpg(pgid, sig)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            logger.debug(f"[订阅代理] 向进程组 {pgid} 发送信号失败，回退单进程：{exc!r}")
            if process.poll() is None:
                try:
                    process.terminate() if sig == signal.SIGTERM else process.kill()
                except OSError as inner:
                    logger.debug(f"[订阅代理] 单进程发信号失败：{inner!r}")
        except OSError as exc:
            logger.debug(f"[订阅代理] 向进程组 {pgid} 发送信号异常：{exc!r}")

    _signal_group(signal.SIGTERM)
    if process.poll() is None:
        try:
            process.wait(timeout=max(0.0, timeout))
        except subprocess.TimeoutExpired:
            logger.warning(f"[订阅代理] 进程 {process.pid} 在 {timeout:.1f}s 内未退出，改为强制终止")
            _signal_group(signal.SIGKILL)
            try:
                process.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                logger.warning(f"[订阅代理] 进程 {process.pid} 强制终止后仍未回收")
    # 兜底清理进程组中可能仍存活的派生孙进程（主进程提前退出时不会产生孤儿）。
    _signal_group(signal.SIGKILL)


def _normalize_windows_path(raw: str | Path | None) -> str:
    if raw is None:
        return ""
    return str(raw).strip().replace("\\", "/").rstrip("/").lower()


def _matches_proxy_process(
    info: dict[str, Any],
    *,
    runtime_dir_norm: str,
    binary_norm: str,
) -> bool:
    """确认候选进程属于本次受管代理实例，防止 Windows PID 复用误杀无关用户进程。"""
    exe_raw = info.get("exe")
    if binary_norm and isinstance(exe_raw, str) and exe_raw.strip():
        if _normalize_windows_path(exe_raw) == binary_norm:
            return True
    cmdline = info.get("cmdline")
    if runtime_dir_norm and isinstance(cmdline, (list, tuple)):
        for arg in cmdline:
            if not isinstance(arg, str) or not arg.strip():
                continue
            arg_norm = _normalize_windows_path(arg)
            if (
                arg_norm == runtime_dir_norm
                or arg_norm.startswith(f"{runtime_dir_norm}/")
                or f"={runtime_dir_norm}/" in arg_norm
            ):
                return True
    return False


def _find_orphaned_windows_children(
    parent_pid: int,
    started_after: float | None,
    *,
    runtime_dir: Path | None = None,
    binary: Path | None = None,
) -> list[psutil.Process]:
    """父进程已先退出时，仅回收 ppid、启动时间与命令行/可执行路径均匹配本次代理的遗留子进程树。"""
    runtime_dir_norm = _normalize_windows_path(runtime_dir)
    binary_norm = _normalize_windows_path(binary)
    if not runtime_dir_norm and not binary_norm:
        return []
    found: dict[int, psutil.Process] = {}
    min_create_time = (started_after - 2.0) if started_after is not None else None
    for proc in psutil.process_iter(["pid", "ppid", "create_time", "cmdline", "exe"]):
        try:
            info = proc.info
            if info.get("ppid") != parent_pid:
                continue
            create_time = info.get("create_time")
            if min_create_time is not None and create_time is not None and float(create_time) < min_create_time:
                continue
            if not _matches_proxy_process(
                info,
                runtime_dir_norm=runtime_dir_norm,
                binary_norm=binary_norm,
            ):
                continue
            found[proc.pid] = proc
            for grandchild in proc.children(recursive=True):
                found[grandchild.pid] = grandchild
        except psutil.Error as exc:
            logger.debug(f"[订阅代理] 扫描遗留子进程失败（已忽略）：{exc!r}")
    return list(found.values())


def _terminate_process_tree_windows(
    process: subprocess.Popen[str],
    timeout: float,
    *,
    started_after: float | None = None,
    runtime_dir: Path | None = None,
    binary: Path | None = None,
) -> None:
    """Windows 上使用 psutil 枚举并回收代理进程及其全部派生子进程。"""
    descendants: list[psutil.Process] = []
    try:
        descendants = psutil.Process(process.pid).children(recursive=True)
    except psutil.NoSuchProcess as exc:
        logger.debug(f"[订阅代理] 主进程 {process.pid} 已退出，改为按父 PID 扫描遗留子进程：{exc!r}")
        descendants = _find_orphaned_windows_children(
            process.pid,
            started_after,
            runtime_dir=runtime_dir,
            binary=binary,
        )
    except psutil.Error as exc:
        logger.debug(f"[订阅代理] 获取子进程树失败（进程可能已退出）：{exc!r}")

    if process.poll() is None:
        try:
            process.terminate()
        except OSError as exc:
            logger.debug(f"[订阅代理] 发送停止信号失败：{exc!r}")
    for child in descendants:
        try:
            child.terminate()
        except psutil.Error as exc:
            logger.debug(f"[订阅代理] 停止孙进程失败（已忽略）：{exc!r}")

    if process.poll() is None:
        try:
            process.wait(timeout=max(0.0, timeout))
        except subprocess.TimeoutExpired:
            logger.warning(f"[订阅代理] 进程 {process.pid} 在 {timeout:.1f}s 内未退出，改为强制终止")
            try:
                process.kill()
            except OSError as exc:
                logger.debug(f"[订阅代理] 强制终止主进程失败：{exc!r}")
            try:
                process.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                logger.warning(f"[订阅代理] 进程 {process.pid} 强制终止后仍未回收")

    remaining: list[psutil.Process] = []
    for proc in descendants:
        try:
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                remaining.append(proc)
        except psutil.Error:
            continue
    if remaining:
        _gone, alive = psutil.wait_procs(remaining, timeout=0.5)
        for proc in alive:
            try:
                proc.kill()
            except psutil.Error as exc:
                logger.debug(f"[订阅代理] 强制终止残余子进程失败：{exc!r}")
        if alive:
            psutil.wait_procs(alive, timeout=1.0)


def _terminate_process_tree(
    process: subprocess.Popen[str],
    timeout: float,
    *,
    started_after: float | None = None,
    runtime_dir: Path | None = None,
    binary: Path | None = None,
) -> None:
    """优雅结束代理进程及其派生的全部子进程，超时后强制结束。"""
    if os.name == "nt":
        _terminate_process_tree_windows(
            process,
            timeout,
            started_after=started_after,
            runtime_dir=runtime_dir,
            binary=binary,
        )
    else:
        _terminate_process_tree_posix(process, timeout)


class SubscriptionProxyHost:
    """管理单个本机受管 CLIProxyAPI 子进程的宿主。"""

    def __init__(
        self,
        *,
        binary_resolver: Callable[[], Path | None] | None = None,
        auth_dir_resolver: Callable[[], Path] | None = None,
        runtime_root_resolver: Callable[[], Path] | None = None,
        proxy_url_resolver: Callable[[], str] | None = None,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
        shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT_SECONDS,
        health_poll_interval: float = DEFAULT_HEALTH_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._binary_resolver = binary_resolver or subscription_component.installed_binary
        self._auth_dir_resolver = auth_dir_resolver or subscription_component.ensure_auth_dir
        self._runtime_root_resolver = runtime_root_resolver or _default_runtime_root
        self._proxy_url_resolver = proxy_url_resolver or resolve_system_proxy_url
        self._startup_timeout = float(startup_timeout)
        self._shutdown_timeout = float(shutdown_timeout)
        self._health_poll_interval = max(0.02, float(health_poll_interval))

        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._endpoint: ProxyEndpoint | None = None
        self._runtime_dir: Path | None = None
        self._started_at: float | None = None
        self._process_started_wall: float | None = None
        self._process_binary: Path | None = None
        self._proxy_configured: bool = False
        self._output_lines: collections.deque[str] = collections.deque(maxlen=_OUTPUT_TAIL_LINES)
        self._reader_thread: threading.Thread | None = None
        self._secrets_to_hide: tuple[str, ...] = ()

    def is_running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    def is_healthy(self, timeout: float = DEFAULT_HEALTH_REQUEST_TIMEOUT_SECONDS) -> bool:
        with self._lock:
            if self._process is None or self._process.poll() is not None or self._endpoint is None:
                return False
            base_url = self._endpoint.base_url
        return _probe_healthz(base_url, timeout)

    def endpoint(self) -> ProxyEndpoint | None:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return self._endpoint
            return None

    def status(self) -> dict[str, Any]:
        """返回安全状态摘要（不触发懒启动，不包含任何密钥或代理口令）。"""
        with self._lock:
            running = self._process is not None and self._process.poll() is None
            endpoint = self._endpoint if running else None
            started_at = self._started_at if running else None
            proxy_configured = self._proxy_configured if running else False
        healthy = _probe_healthz(endpoint.base_url, DEFAULT_HEALTH_REQUEST_TIMEOUT_SECONDS) if endpoint is not None else False
        return {
            "running": running,
            "healthy": healthy,
            "port": endpoint.port if endpoint is not None else None,
            "pid": endpoint.pid if endpoint is not None else None,
            "started_at": started_at,
            "proxy_configured": proxy_configured,
        }

    def recent_output(self) -> list[str]:
        """返回经脱敏的最近子进程输出，用于诊断。"""
        with self._lock:
            return list(self._output_lines)

    def ensure_started(self) -> ProxyEndpoint:
        """按需启动 CLIProxyAPI 并等待健康检查通过；已运行时直接复用。"""
        subscription_gate.require_subscription_enabled(SubscriptionDisabledError)
        with self._lock:
            if self._process is not None and self._process.poll() is None and self._endpoint is not None:
                return self._endpoint
            # 若上次进程异常退出，先清理残留状态与临时配置。
            if self._process is not None or self._runtime_dir is not None:
                self._cleanup_locked(timeout=0.5)

            binary = self._binary_resolver()
            if binary is None or not binary.is_file():
                raise SubscriptionProxyNotInstalledError("订阅登录组件尚未安装，请先安装后再使用。")

            auth_directory = self._auth_dir_resolver()
            runtime_root = self._runtime_root_resolver()
            runtime_root.mkdir(parents=True, exist_ok=True)
            subscription_component.tighten_path_permissions(runtime_root, is_dir=True)
            self._prune_stale_runtime_dirs(runtime_root)

            proxy_url = self._proxy_url_resolver()
            last_error = ""
            for attempt in range(1, _MAX_START_ATTEMPTS + 1):
                try:
                    return self._start_once_locked(
                        binary=binary,
                        auth_directory=auth_directory,
                        runtime_root=runtime_root,
                        proxy_url=proxy_url,
                    )
                except SubscriptionProxyError as exc:
                    last_error = str(exc)
                    self._cleanup_locked(timeout=1.0)
                    if attempt < _MAX_START_ATTEMPTS:
                        logger.warning(f"[订阅代理] 第 {attempt} 次启动未就绪，换端口重试：{last_error}")
                        continue
            raise SubscriptionProxyError(last_error or "订阅代理启动失败。")

    def _prune_stale_runtime_dirs(self, runtime_root: Path) -> None:
        """清理上次侧车异常强退留下的旧临时运行目录。"""
        active = self._runtime_dir
        try:
            entries = list(runtime_root.iterdir())
        except OSError as exc:
            logger.debug(f"[订阅代理] 列出运行目录失败，已忽略：{exc!r}")
            return
        for entry in entries:
            if not entry.is_dir() or not entry.name.startswith(_RUNTIME_DIR_PREFIX):
                continue
            if active is not None and entry == active:
                continue
            shutil.rmtree(entry, ignore_errors=True)

    def _start_output_reader(self, process: subprocess.Popen[str], secrets_to_hide: tuple[str, ...]) -> threading.Thread:
        def _drain() -> None:
            stream = process.stdout
            if stream is None:
                return
            try:
                for raw_line in stream:
                    line = _redact_text(raw_line.rstrip(), secrets_to_hide)[:_OUTPUT_LINE_MAX_CHARS]
                    if not line:
                        continue
                    self._output_lines.append(line)
                    logger.debug(f"[订阅代理] {line}")
            except (OSError, ValueError) as exc:
                logger.debug(f"[订阅代理] 读取输出流结束：{exc!r}")
            finally:
                try:
                    stream.close()
                except OSError as exc:
                    logger.debug(f"[订阅代理] 读线程关闭输出管道失败（已忽略）：{exc!r}")

        thread = threading.Thread(target=_drain, name="subscription-proxy-output", daemon=True)
        thread.start()
        return thread

    def _start_once_locked(
        self,
        *,
        binary: Path,
        auth_directory: Path,
        runtime_root: Path,
        proxy_url: str,
    ) -> ProxyEndpoint:
        port = _allocate_loopback_port()
        management_secret = secrets.token_urlsafe(32)
        client_api_key = secrets.token_urlsafe(32)
        secrets_to_hide = (management_secret, client_api_key)

        run_dir = runtime_root / f"{_RUNTIME_DIR_PREFIX}{uuid.uuid4().hex[:12]}"
        run_dir.mkdir(parents=True, exist_ok=True)
        subscription_component.tighten_path_permissions(run_dir, is_dir=True)
        config_path = run_dir / "config.yaml"
        config_yaml = build_proxy_config_yaml(
            port=port,
            management_secret=management_secret,
            client_api_key=client_api_key,
            auth_directory=auth_directory,
            proxy_url=proxy_url,
            shutdown_timeout_seconds=max(1, int(self._shutdown_timeout)),
        )
        _write_private_config(config_path, config_yaml)

        env = build_proxy_environment(proxy_url=proxy_url, runtime_dir=run_dir)
        command = [str(binary), "-config", str(config_path)]
        self._output_lines.clear()
        self._runtime_dir = run_dir
        self._secrets_to_hide = secrets_to_hide

        popen_kwargs: dict[str, Any] = {
            "cwd": str(run_dir),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "creationflags": _NO_WINDOW,
        }
        if os.name != "nt":
            # POSIX 独立进程组，便于停止时一次性向主进程及全部派生子进程发信号。
            popen_kwargs["start_new_session"] = True
        self._process_started_wall = time.time()
        self._process_binary = binary
        try:
            process = subprocess.Popen(command, **popen_kwargs)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self._process_started_wall = None
            self._process_binary = None
            raise SubscriptionProxyError(f"无法启动订阅代理进程：{exc}") from exc

        self._process = process
        self._reader_thread = self._start_output_reader(process, secrets_to_hide)

        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + self._startup_timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                if self._reader_thread is not None:
                    self._reader_thread.join(timeout=0.5)
                tail = self._output_lines[-1] if self._output_lines else ""
                detail = f"：{tail}" if tail else ""
                raise SubscriptionProxyError(
                    f"订阅代理进程启动后异常退出（退出码 {process.returncode}）{detail}"
                )
            remaining = max(0.05, deadline - time.monotonic())
            if _probe_healthz(base_url, min(0.5, remaining)):
                endpoint = ProxyEndpoint(
                    base_url=base_url,
                    port=port,
                    api_base_url=f"{base_url}/v1",
                    management_base_url=f"{base_url}/v8/management",
                    api_key=client_api_key,
                    management_secret=management_secret,
                    pid=int(process.pid),
                    auth_dir=auth_directory,
                )
                self._endpoint = endpoint
                self._started_at = time.time()
                self._proxy_configured = bool(proxy_url)
                logger.info(
                    f"[订阅代理] 已启动（127.0.0.1:{port}，PID={process.pid}，"
                    f"系统代理={'已配置' if proxy_url else '直连'}）"
                )
                return endpoint
            time.sleep(min(self._health_poll_interval, remaining))

        raise SubscriptionProxyError(f"订阅代理在 {self._startup_timeout:.0f} 秒内未就绪。")

    def _cleanup_locked(self, *, timeout: float) -> None:
        process = self._process
        reader = self._reader_thread
        runtime_dir = self._runtime_dir
        started_after = self._process_started_wall
        binary = self._process_binary
        self._process = None
        self._endpoint = None
        self._started_at = None
        self._process_started_wall = None
        self._process_binary = None
        self._proxy_configured = False
        self._reader_thread = None
        self._runtime_dir = None
        self._secrets_to_hide = ()

        if process is not None:
            _terminate_process_tree(
                process,
                timeout=timeout,
                started_after=started_after,
                runtime_dir=runtime_dir,
                binary=binary,
            )
            if reader is not None and reader.is_alive():
                reader.join(timeout=0.5)
            if process.stdout is not None:
                # Windows 上若读线程仍阻塞在管道 ReadFile 中，主线程同步 close() 会永久死锁；
                # 仅在读线程已结束时关闭，否则由后台守护读线程在管道 EOF 时自行关闭。
                if reader is None or not reader.is_alive():
                    try:
                        process.stdout.close()
                    except OSError as exc:
                        logger.debug(f"[订阅代理] 关闭输出管道失败（已忽略）：{exc!r}")
                else:
                    logger.debug("[订阅代理] 输出读线程尚未退出，跳过同步关闭管道以避免阻塞")

        if runtime_dir is not None:
            shutil.rmtree(runtime_dir, ignore_errors=True)

    def stop(self, timeout: float | None = None) -> None:
        """优雅停止受管 CLIProxyAPI 进程并清理临时配置文件（可重复调用）。"""
        wait = self._shutdown_timeout if timeout is None else max(0.0, float(timeout))
        with self._lock:
            had_process = self._process is not None
            self._cleanup_locked(timeout=wait)
        if had_process:
            logger.info("[订阅代理] 已停止并清理运行文件")


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_PROXY: SubscriptionProxyHost | None = None


def get_default_proxy() -> SubscriptionProxyHost:
    """获取进程级默认受管订阅代理宿主（不立即启动子进程）。"""
    global _DEFAULT_PROXY
    with _DEFAULT_LOCK:
        if _DEFAULT_PROXY is None:
            _DEFAULT_PROXY = SubscriptionProxyHost()
        return _DEFAULT_PROXY


def ensure_proxy_started() -> ProxyEndpoint:
    return get_default_proxy().ensure_started()


def proxy_status() -> dict[str, Any]:
    with _DEFAULT_LOCK:
        host = _DEFAULT_PROXY
    if host is None:
        return {
            "running": False,
            "healthy": False,
            "port": None,
            "pid": None,
            "started_at": None,
            "proxy_configured": False,
        }
    return host.status()


def shutdown_default_proxy(timeout: float | None = None) -> None:
    """关闭默认受管订阅代理（若从未启动则为空操作）。"""
    with _DEFAULT_LOCK:
        host = _DEFAULT_PROXY
    if host is not None:
        host.stop(timeout=timeout)


atexit.register(shutdown_default_proxy)

__all__ = [
    "DEFAULT_HEALTH_POLL_INTERVAL_SECONDS",
    "DEFAULT_HEALTH_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_SHUTDOWN_TIMEOUT_SECONDS",
    "DEFAULT_STARTUP_TIMEOUT_SECONDS",
    "ProxyEndpoint",
    "SubscriptionDisabledError",
    "SubscriptionProxyError",
    "SubscriptionProxyHost",
    "SubscriptionProxyNotInstalledError",
    "build_proxy_config_yaml",
    "build_proxy_environment",
    "ensure_proxy_started",
    "get_default_proxy",
    "proxy_status",
    "resolve_system_proxy_url",
    "shutdown_default_proxy",
]
