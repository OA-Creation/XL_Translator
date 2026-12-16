"""受管订阅代理组件（CLIProxyAPI）的按需下载、SHA-256 校验与卸载。

本模块负责将固定版本的 ``router-for-me/CLIProxyAPI``（MIT）单文件二进制按需安装到
``<APP_DATA_DIR>/plugins/subscription-proxy/`` 下，并隔离 OAuth 凭据目录
``<APP_DATA_DIR>/subscription-auth/``（绝不读写宿主机 ``~/.cli-proxy-api``）。

每个平台的归档大小与 SHA-256 均固定自官方 ``checksums.txt``，复用
``core.component_download`` 完成下载、校验与原子替换。

本模块在 ``core`` 下，不能从 ``api`` 导入。
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
from loguru import logger

from core.app_paths import get_app_data_dir
from core.component_download import (
    ComponentDownloadError,
    RemoteFile,
    download_files,
    files_fingerprint,
    record_outdated,
    replace_file,
)

COMPONENT_NAME = "订阅登录组件"
MANIFEST_VERSION = "1"
CLIPROXYAPI_VERSION = "8.1.27"
CLIPROXYAPI_TAG = f"v{CLIPROXYAPI_VERSION}"
OFFICIAL_CLIPROXYAPI_URL = "https://github.com/router-for-me/CLIProxyAPI"

BINARY_NAME_POSIX = "cli-proxy-api"
BINARY_NAME_WINDOWS = "cli-proxy-api.exe"
_ALLOWED_BINARY_NAMES = frozenset({BINARY_NAME_POSIX, BINARY_NAME_WINDOWS})

_RELEASE_BASE = (
    f"https://github.com/router-for-me/CLIProxyAPI/releases/download/{CLIPROXYAPI_TAG}/"
)
# 解压后的可执行文件约为压缩包的两倍，留出临时解压空间余量。
_DISK_FACTOR = 3.0
_COPY_CHUNK = 256 * 1024
_PROBE_TIMEOUT_SECONDS = 10.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_VERSION_RE = re.compile(r"CLIProxyAPI\s+Version:\s*([^\s,]+)", re.IGNORECASE)

ProgressFn = Callable[[str, int, int], None]  # (phase, done, total)


def _release_file(name: str, size: int, sha256: str) -> RemoteFile:
    return RemoteFile(name=name, urls=(_RELEASE_BASE + name,), size=size, sha256=sha256)


# 来自 router-for-me/CLIProxyAPI v8.1.27 官方 Release 与 checksums.txt（2026-12-15 核实）。
RELEASES: dict[str, RemoteFile] = {
    "macos-arm64": _release_file(
        "CLIProxyAPI_8.1.27_darwin_aarch64.tar.gz",
        27103152,
        "04b2f0fba8ee619fb6b4cd23322c590f2396328282697a599d7a55eb3b21874d",
    ),
    "macos-x64": _release_file(
        "CLIProxyAPI_8.1.27_darwin_amd64.tar.gz",
        29438872,
        "53ee6c815cd6795a9a2e7e9ed1259e711362629a406cfb7e7fc05bd2fd8aacf8",
    ),
    "windows-x64": _release_file(
        "CLIProxyAPI_8.1.27_windows_amd64.zip",
        29795505,
        "231194088689626e8623e4519cfda6a434a969f900e1b5205a67a6d86661bd42",
    ),
    "windows-arm64": _release_file(
        "CLIProxyAPI_8.1.27_windows_aarch64.zip",
        26526495,
        "9ec11a930b923e1bf1d0b79aec636ed0bd649112256790b1bf0f50c23b788eca",
    ),
    "linux-x64": _release_file(
        "CLIProxyAPI_8.1.27_linux_amd64.tar.gz",
        29489990,
        "ea650c0354225ad82502e95175d5c78eb03cb5ab50136b196b06cbaa3ee5a549",
    ),
    "linux-arm64": _release_file(
        "CLIProxyAPI_8.1.27_linux_aarch64.tar.gz",
        26507931,
        "95752c449c7dc7d7c25ffd32ec1930e6e693b906db568c04920ab6134edc56d9",
    ),
}


class ComponentInstallError(RuntimeError):
    """一键安装没有成功；消息是给用户看的一句话。"""


def platform_key(system: str | None = None, machine: str | None = None) -> str:
    """将操作系统与 CPU 架构映射为清单键（支持测试传入模拟平台）。"""
    raw_sys = (system if system is not None else sys.platform).strip().lower()
    raw_arch = (machine if machine is not None else platform.machine()).strip().lower()

    if raw_arch in ("arm64", "aarch64"):
        arch = "arm64"
    elif raw_arch in ("amd64", "x86_64", "x64"):
        arch = "x64"
    else:
        return ""

    if raw_sys in ("darwin", "macos"):
        return f"macos-{arch}"
    if raw_sys in ("win32", "windows"):
        return f"windows-{arch}"
    if raw_sys.startswith("linux"):
        return f"linux-{arch}"
    return ""


def binary_filename(key: str | None = None) -> str:
    resolved = platform_key() if key is None else key
    return BINARY_NAME_WINDOWS if resolved.startswith("windows-") else BINARY_NAME_POSIX


def manifest_files(key: str | None = None) -> tuple[RemoteFile, ...]:
    """本机一键安装要下载的归档清单；当前系统不支持时为空元组。"""
    resolved = platform_key() if key is None else key
    item = RELEASES.get(resolved)
    return (item,) if item is not None else ()


def download_size(key: str | None = None) -> int:
    return sum(item.size for item in manifest_files(key))


def fingerprint(key: str | None = None) -> str:
    return files_fingerprint(manifest_files(key))


def component_root() -> Path:
    return get_app_data_dir() / "plugins" / "subscription-proxy"


def auth_dir() -> Path:
    """订阅账号 OAuth 凭据隔离目录（随 TRANSLATOR_APP_DATA_DIR 自动隔离）。"""
    return get_app_data_dir() / "subscription-auth"


def tighten_path_permissions(path: Path, *, is_dir: bool = False) -> None:
    """收紧文件或目录权限：POSIX 0700/0600，Windows 调用 icacls 仅限当前用户。"""
    if os.name == "nt":
        from settings import restrict_windows_file_to_owner

        restrict_windows_file_to_owner(path)
        return
    mode = 0o700 if is_dir else 0o600
    try:
        path.chmod(mode)
    except OSError as exc:
        logger.debug(f"[{COMPONENT_NAME}] 收紧权限失败（已忽略）：{exc!r}")


def ensure_auth_dir() -> Path:
    """创建并收紧 OAuth 凭据隔离目录权限。"""
    directory = auth_dir()
    directory.mkdir(parents=True, exist_ok=True)
    tighten_path_permissions(directory, is_dir=True)
    return directory


def _record_path() -> Path:
    return component_root() / "installed.json"


def _read_record() -> dict[str, Any]:
    path = _record_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug(f"[{COMPONENT_NAME}] 没有可用的安装记录：{exc!r}")
        return {}
    return data if isinstance(data, dict) else {}


def _write_record(data: dict[str, Any]) -> None:
    path = _record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        replace_file(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def installed_binary() -> Path | None:
    """返回已安装的 CLIProxyAPI 可执行文件路径；未安装或文件缺失时返回 None。"""
    record = _read_record()
    relative = str(record.get("dir") or "").strip()
    if not relative or "/" in relative or "\\" in relative or relative.startswith("."):
        return None
    binary_name = str(record.get("binary") or "").strip() or binary_filename()
    if binary_name not in _ALLOWED_BINARY_NAMES:
        return None
    candidate = component_root() / relative / binary_name
    return candidate if candidate.is_file() else None


def _is_outdated(record: dict[str, Any]) -> bool:
    if record_outdated(record, MANIFEST_VERSION, fingerprint()):
        return True
    installed_ver = str(record.get("cliproxyapi") or "")
    return not record.get("fingerprint") and bool(installed_ver) and installed_ver != CLIPROXYAPI_VERSION


def installed_info() -> dict[str, Any]:
    record = _read_record()
    binary = installed_binary()
    return {
        "installed": binary is not None,
        "path": str(binary.parent if binary is not None else ""),
        "binary_path": str(binary if binary is not None else ""),
        "version": str(record.get("version") or ""),
        "cliproxyapi": str(record.get("cliproxyapi") or ""),
        "platform": str(record.get("platform") or ""),
        "outdated": binary is not None and _is_outdated(record),
    }


def _check_disk_space(root: Path) -> None:
    needed = int(download_size() * _DISK_FACTOR)
    if needed <= 0:
        return
    probe = root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError as exc:
        logger.debug(f"[{COMPONENT_NAME}] 读不到磁盘剩余空间，照常安装：{exc!r}")
        return
    if free < needed:
        raise ComponentInstallError(
            f"磁盘空间不足：安装需要约 {needed / 1024 ** 2:.0f} MB，"
            f"当前只剩 {free / 1024 ** 2:.0f} MB。"
        )


def _safe_archive_path(raw_name: str) -> PurePosixPath:
    normalized = raw_name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or ".." in path.parts:
        raise ComponentInstallError("组件文件不完整。")
    # 防止 Windows 盘符路径（例如 C:/foo）混入归档成员名。
    if path.parts and ":" in path.parts[0]:
        raise ComponentInstallError("组件文件不完整。")
    return path


def _write_extracted_file(source: Any, destination: Path, *, executable: bool) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        with temporary.open("wb") as handle:
            shutil.copyfileobj(source, handle, _COPY_CHUNK)
        if executable and os.name != "nt":
            temporary.chmod(0o755)
        replace_file(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _extract_zip(archive_path: Path, target_dir: Path, expected_binary: str) -> Path:
    binary_out: Path | None = None
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                safe = _safe_archive_path(info.filename)
                if info.is_dir():
                    continue
                # 拒绝 zip 里的符号链接条目（POSIX S_IFLNK = 0o120000）。
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise ComponentInstallError("组件文件不完整。")
                leaf = safe.name
                if leaf == expected_binary and binary_out is None:
                    dest = target_dir / expected_binary
                    with archive.open(info) as src:
                        _write_extracted_file(src, dest, executable=True)
                    binary_out = dest
                elif leaf == "LICENSE" and not (target_dir / "LICENSE").exists():
                    with archive.open(info) as src:
                        _write_extracted_file(src, target_dir / "LICENSE", executable=False)
    except ComponentInstallError:
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning(f"[{COMPONENT_NAME}] 解压 {archive_path.name} 失败：{exc!r}")
        raise ComponentInstallError("组件文件解压失败。") from exc
    if binary_out is None:
        logger.warning(f"[{COMPONENT_NAME}] 归档 {archive_path.name} 中缺少 {expected_binary}")
        raise ComponentInstallError("组件文件不完整。")
    return binary_out


def _extract_tar_gz(archive_path: Path, target_dir: Path, expected_binary: str) -> Path:
    binary_out: Path | None = None
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            for member in archive.getmembers():
                safe = _safe_archive_path(member.name)
                if member.isdir():
                    continue
                if member.issym() or member.islnk():
                    raise ComponentInstallError("组件文件不完整。")
                if not member.isfile():
                    continue
                leaf = safe.name
                if leaf == expected_binary and binary_out is None:
                    src = archive.extractfile(member)
                    if src is None:
                        raise ComponentInstallError("组件文件不完整。")
                    dest = target_dir / expected_binary
                    with src:
                        _write_extracted_file(src, dest, executable=True)
                    binary_out = dest
                elif leaf == "LICENSE" and not (target_dir / "LICENSE").exists():
                    src = archive.extractfile(member)
                    if src is not None:
                        with src:
                            _write_extracted_file(src, target_dir / "LICENSE", executable=False)
    except ComponentInstallError:
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        logger.warning(f"[{COMPONENT_NAME}] 解压 {archive_path.name} 失败：{exc!r}")
        raise ComponentInstallError("组件文件解压失败。") from exc
    if binary_out is None:
        logger.warning(f"[{COMPONENT_NAME}] 归档 {archive_path.name} 中缺少 {expected_binary}")
        raise ComponentInstallError("组件文件不完整。")
    return binary_out


def extract_archive(archive_path: Path, target_dir: Path, expected_binary: str) -> Path:
    """安全解压 CLIProxyAPI 发布归档（支持 .tar.gz 与 .zip），返回提取后的二进制路径。"""
    lowered = archive_path.name.lower()
    if lowered.endswith(".zip"):
        return _extract_zip(archive_path, target_dir, expected_binary)
    if lowered.endswith((".tar.gz", ".tgz")):
        return _extract_tar_gz(archive_path, target_dir, expected_binary)
    raise ComponentInstallError("组件文件格式不受支持。")


def probe_binary(
    binary_path: Path,
    *,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
) -> tuple[bool, str, str]:
    """试运行二进制的 ``-h``，确认可在本机执行并尽量提取版本号。"""
    if not binary_path.is_file():
        return False, "", "可执行文件不存在"
    try:
        completed = subprocess.run(
            [str(binary_path), "-h"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", f"{type(exc).__name__}: {exc}"

    combined = f"{completed.stdout or ''}\n{completed.stderr or ''}".strip()
    match = _VERSION_RE.search(combined)
    parsed_version = match.group(1).lstrip("v") if match else ""
    if completed.returncode in (0, 2):
        return True, parsed_version, ""
    tail = combined.splitlines()[-1] if combined else f"exit code {completed.returncode}"
    return False, parsed_version, tail[:300]


_INSTALL_LOCK = threading.Lock()


def _http_client() -> httpx.Client | None:
    """测试替换成假的下载客户端；平时由 download_files 自行创建与关闭。"""
    return None


def _discard(path: Path) -> None:
    trash = path.with_name(f".trash-{uuid.uuid4().hex[:8]}")
    try:
        path.replace(trash)
    except OSError as exc:
        logger.debug(f"[{COMPONENT_NAME}] 旧目录挪不走，改为原地删除：{exc!r}")
        trash = path
    shutil.rmtree(trash, ignore_errors=True)


def install(
    *,
    progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """下载、核对 SHA-256、解压并试运行验证，全部通过才切换为已安装。"""
    key = platform_key()
    files = manifest_files(key)
    if not files:
        raise ComponentInstallError("当前系统不支持自动安装订阅登录组件。")
    if not _INSTALL_LOCK.acquire(blocking=False):
        raise ComponentInstallError("组件正在安装，请稍候。")

    root = component_root()
    downloads = root / ".downloads"
    final_dir = root / f"{MANIFEST_VERSION}-{uuid.uuid4().hex[:8]}"
    expected_binary = binary_filename(key)
    installed = False
    try:
        _check_disk_space(root)
        total = download_size(key)

        def on_bytes(done: int, _total: int) -> None:
            if progress:
                progress("download", done, total)

        try:
            downloaded = download_files(
                files,
                downloads,
                progress=on_bytes,
                cancel=cancel,
                client=_http_client(),
            )
            if cancel is not None and cancel.is_set():
                raise ComponentInstallError("安装已取消。")
            if progress:
                progress("extract", 0, 1)
            binary_path = extract_archive(downloaded[0], final_dir, expected_binary)
            if progress:
                progress("extract", 1, 1)
        except ComponentDownloadError as exc:
            raise ComponentInstallError(str(exc)) from exc

        if progress:
            progress("verify", 0, 1)
        ok, detected_version, detail = probe_binary(binary_path)
        if not ok:
            logger.warning(f"[{COMPONENT_NAME}] 安装后试运行失败：{detail}")
            raise ComponentInstallError("组件已下载，但无法在本机运行。")

        old_dirs = [
            path
            for path in root.iterdir()
            if path.is_dir() and path not in (final_dir, downloads) and not path.name.startswith("runtime")
        ]
        _write_record(
            {
                "version": MANIFEST_VERSION,
                "fingerprint": fingerprint(key),
                "dir": final_dir.name,
                "cliproxyapi": detected_version or CLIPROXYAPI_VERSION,
                "binary": expected_binary,
                "platform": key,
            }
        )
        installed = True
        for old in old_dirs:
            _discard(old)
        shutil.rmtree(downloads, ignore_errors=True)
        if progress:
            progress("done", 1, 1)
        return installed_info()
    finally:
        if not installed:
            shutil.rmtree(final_dir, ignore_errors=True)
        _INSTALL_LOCK.release()


def uninstall() -> None:
    """删掉已安装的订阅登录组件（不触碰 OAuth 凭据目录）。"""
    root = component_root()
    _record_path().unlink(missing_ok=True)
    if not root.is_dir():
        return
    for path in list(root.iterdir()):
        if path.is_dir():
            _discard(path)


__all__ = [
    "BINARY_NAME_POSIX",
    "BINARY_NAME_WINDOWS",
    "CLIPROXYAPI_TAG",
    "CLIPROXYAPI_VERSION",
    "COMPONENT_NAME",
    "ComponentInstallError",
    "MANIFEST_VERSION",
    "OFFICIAL_CLIPROXYAPI_URL",
    "RELEASES",
    "auth_dir",
    "binary_filename",
    "component_root",
    "download_size",
    "ensure_auth_dir",
    "extract_archive",
    "fingerprint",
    "install",
    "installed_binary",
    "installed_info",
    "manifest_files",
    "platform_key",
    "probe_binary",
    "tighten_path_permissions",
    "uninstall",
]
