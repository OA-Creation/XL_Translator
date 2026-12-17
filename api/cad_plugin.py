"""Built-in CAD adapter and external drawing-converter discovery.

The CAD translation adapter ships with Translator.  The ODA converter remains
a separately licensed dependency that is never bundled: the user either installs
it and selects it through the connector endpoint, or confirms ODA's terms and
lets ``core.oda_component_install`` download it from ODA's own site into the
app data directory (「一键安装」).  The legacy install/uninstall functions are
retained as no-op compatibility shims for older clients; they never install or
remove the built-in adapter or the user's converter.
"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any, Iterator

from loguru import logger

from api.component_install_job import InstallJob
from app_meta import APP_VERSION
from config import APP_DATA_DIR
from core.formats.cad import oda_component_install as oda_installer

PLUGIN_ID = "cad-support"
PLUGIN_VERSION = "0.1.0"
# Open the Chinese ODA page by default; it still contains the same converter
# downloads while avoiding an extra language switch for Chinese users.
OFFICIAL_DOWNLOAD_URL = "https://www.opendesign.com/cn/guestfiles/oda_file_converter"
_REQUIRED_CONVERTER_NAMES = ("ODAFileConverter", "ODAFileConverter.exe")
# 安装出错时对外只说这两句；具体哪条校验没过写进日志文件。
PACKAGE_INVALID_MESSAGE = "此插件包不完整或已被修改，请重新下载。"
NOT_CONVERTER_MESSAGE = "所选程序不是图纸转换工具。"


def _package_error(detail: str) -> ValueError:
    logger.warning(f"[CAD 插件] 插件包校验未通过：{detail}")
    return ValueError(PACKAGE_INVALID_MESSAGE)
_MANIFEST_KEYS = {
    "id",
    "version",
    "adapter",
    "sha256",
    "min_os",
    "min_core_version",
    "max_core_version",
    "compatible_core",
}
_SUPPORTED_MAC_ARCHES = {"arm64", "x86_64", "amd64"}
_SUPPORTED_WINDOWS_ARCHES = {"amd64", "x86_64"}
_PKG_LOCK = threading.RLock()
_LOCK_STATE = threading.local()


def _app_data_dir() -> Path:
    value = str(os.environ.get("TRANSLATOR_APP_DATA_DIR") or "").strip()
    return Path(value).expanduser() if value else Path(APP_DATA_DIR)


def plugin_root() -> Path:
    return _app_data_dir() / "plugins" / PLUGIN_ID


def _oda_config_path(root: Path | None = None) -> Path:
    return (root or plugin_root()) / "oda.json"


def _lock_path() -> Path:
    return plugin_root().parent / f".{PLUGIN_ID}.lock"


@contextlib.contextmanager
def _plugin_lock() -> Iterator[None]:
    """Serialize lifecycle changes in this process and across processes."""
    with _PKG_LOCK:
        depth = int(getattr(_LOCK_STATE, "depth", 0))
        if depth:
            _LOCK_STATE.depth = depth + 1
            try:
                yield
            finally:
                _LOCK_STATE.depth = depth
            return
        _LOCK_STATE.depth = 1
        lock_path = _lock_path()
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = lock_path.open("a+b")
        except Exception:
            _LOCK_STATE.depth = 0
            raise
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()
            _LOCK_STATE.depth = 0


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _platform_info() -> dict[str, str]:
    system = platform.system().lower()
    arch = platform.machine().lower()
    version = platform.release().lower()
    if system == "darwin":
        version = str(platform.mac_ver()[0] or version)
    return {"system": system, "arch": arch, "version": version}


def _version_tuple(value: str) -> tuple[int, ...]:
    values = re.findall(r"\d+", str(value or ""))
    return tuple(int(item) for item in values[:4]) or (0,)


def _platform_supported(info: dict[str, str]) -> bool:
    if info.get("system") == "darwin":
        return info.get("arch") in _SUPPORTED_MAC_ARCHES and _version_tuple(info.get("version", "")) >= (13,)
    if info.get("system") == "windows":
        return info.get("arch") in _SUPPORTED_WINDOWS_ARCHES and _version_tuple(info.get("version", "")) >= (10,)
    return False


def _platform_search_paths(info: dict[str, str]) -> list[Path]:
    """Return narrow, known vendor install locations; never scan a home tree."""
    if info.get("system") == "darwin":
        application_dirs = [Path("/Applications"), Path.home() / "Applications", Path.home() / "Downloads"]
        candidates: list[Path] = []
        for applications in application_dirs:
            candidates.extend(path / "Contents" / "MacOS" / "ODAFileConverter" for path in sorted(applications.glob("ODA*.app")))
            candidates.extend(path / "Contents" / "MacOS" / "ODAFileConverter" for path in sorted(applications.glob("ODAFileConverter*.app")))
        return candidates
    if info.get("system") == "windows":
        roots: list[Path] = []
        for variable in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            value = str(os.environ.get(variable) or "").strip()
            if value and Path(value) not in roots:
                roots.append(Path(value))
        paths: list[Path] = []
        for root in roots:
            # ODA's installer names vary by release, but remain one level below
            # Program Files. This deliberately avoids recursive user scanning.
            for directory in sorted(root.glob("ODA*")):
                if directory.is_dir():
                    paths.extend((directory / "ODAFileConverter.exe", directory / "bin" / "ODAFileConverter.exe"))
            paths.append(root / "ODAFileConverter.exe")
        return paths
    return []


def _run_discovery_command(args: list[str], *, timeout: float = 5.0) -> list[str]:
    """Run an OS discovery helper without invoking any candidate executable.

    Discovery is deliberately best-effort: a missing helper, timeout, or
    permission error simply leaves the caller to try its other search sources.
    Keeping this in one small function also makes the platform search easy to
    exercise without touching the host filesystem in tests.
    """
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _indexed_search_paths(info: dict[str, str]) -> list[Path]:
    """Return converter candidates found by native OS indexes.

    The user may install ODA anywhere. Native indexes are therefore tried
    after the saved path and known vendor locations, while the manual chooser
    remains available for machines with indexing disabled.
    """
    system = info.get("system")
    if system == "darwin":
        paths: list[Path] = []
        for query in (
            "kMDItemFSName == 'ODAFileConverter.app'cd",
            "kMDItemFSName == 'ODAFileConverter'cd",
        ):
            for value in _run_discovery_command(["mdfind", query]):
                path = Path(value).expanduser()
                if path.name == "ODAFileConverter.app":
                    paths.append(path / "Contents" / "MacOS" / "ODAFileConverter")
                else:
                    paths.append(path)
        return paths
    if system == "windows":
        paths = [Path(value) for value in _run_discovery_command(["where", "ODAFileConverter.exe"])]
        # The uninstall registry is a source of the install directory, not an
        # executable to launch. Read it only on Windows and tolerate missing
        # keys (portable installs do not create one).
        if os.name == "nt":
            try:
                import winreg

                for hive, subkey in (
                    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                    (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                ):
                    try:
                        with winreg.OpenKey(hive, subkey) as uninstall:
                            for index in range(winreg.QueryInfoKey(uninstall)[0]):
                                try:
                                    name = winreg.EnumKey(uninstall, index)
                                    with winreg.OpenKey(uninstall, name) as entry:
                                        display = str(winreg.QueryValueEx(entry, "DisplayName")[0])
                                        if "oda" not in display.lower() or "converter" not in display.lower():
                                            continue
                                        location = str(winreg.QueryValueEx(entry, "InstallLocation")[0] or "").strip()
                                        if location:
                                            root = Path(location)
                                            paths.extend((root / "ODAFileConverter.exe", root / "bin" / "ODAFileConverter.exe"))
                                except (OSError, ValueError, TypeError):
                                    continue
                    except OSError:
                        continue
            except ImportError:
                pass
        return paths
    return []


def _mach_o(path: Path) -> bool:
    try:
        magic = path.read_bytes()[:4]
    except OSError:
        return False
    return magic in {
        b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
    }


def _windows_version_metadata(path: Path) -> str | None:
    """Read a Windows file version without launching the executable."""
    if os.name == "nt":
        try:
            version = ctypes.windll.version
            size = version.GetFileVersionInfoSizeW(str(path), None)
            if not size:
                return None
            buffer = ctypes.create_string_buffer(size)
            if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
                return None
            pointer = ctypes.c_void_p()
            length = ctypes.wintypes.UINT()
            if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
                return None
            # VS_FIXEDFILEINFO has dwFileVersionMS/LS at byte offsets 8/12.
            raw = ctypes.string_at(pointer, length.value)
            if len(raw) >= 16:
                file_version_ms = int.from_bytes(raw[8:12], "little")
                file_version_ls = int.from_bytes(raw[12:16], "little")
                major = file_version_ms >> 16
                minor = file_version_ms & 0xFFFF
                build = file_version_ls >> 16
                revision = file_version_ls & 0xFFFF
                return f"{major}.{minor}.{build}.{revision}"
        except (AttributeError, OSError, ValueError):
            return None
    # Test fixtures and Wine exports often retain the string table in UTF-16.
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    for encoding in ("utf-16le", "utf-8", "latin-1"):
        try:
            text = raw.decode(encoding, errors="ignore")
        except (LookupError, UnicodeError):
            continue
        match = re.search(r"(?:FileVersion|ProductVersion)[^0-9]{0,24}(\d+(?:\.\d+){1,3})", text, re.I)
        if match:
            return match.group(1)
    return None


def _pe_executable(path: Path) -> bool:
    try:
        raw = path.read_bytes()
        if len(raw) < 64 or raw[:2] != b"MZ":
            return False
        offset = int.from_bytes(raw[0x3C:0x40], "little")
        return offset + 4 <= len(raw) and raw[offset:offset + 4] == b"PE\0\0"
    except (OSError, ValueError):
        return False


def _validate_converter(path: Path, info: dict[str, str] | None = None) -> tuple[bool, str | None, str]:
    info = info or _platform_info()
    try:
        if not path.is_file() or path.is_symlink() or path.name not in _REQUIRED_CONVERTER_NAMES:
            return False, None, NOT_CONVERTER_MESSAGE
    except OSError:
        return False, None, "无法读取所选的图纸转换工具，请检查访问权限。"
    if info.get("system") == "darwin":
        valid = _mach_o(path)
        return valid, None, "所选文件不是可在此 Mac 上运行的图纸转换工具。" if not valid else ""
    if info.get("system") == "windows":
        if not _pe_executable(path):
            return False, None, "所选文件不是可在 Windows 上运行的图纸转换工具。"
        version = _windows_version_metadata(path)
        if not version:
            return False, None, "无法读取所选图纸转换工具的版本信息，该工具可能已损坏，请重新安装。"
        return True, version, ""
    return False, None, "当前系统不支持图纸转换工具。"


def _find_converter(root: Path | None = None, info: dict[str, str] | None = None) -> Path | None:
    info = info or _platform_info()
    candidates: list[Path] = []
    if root is not None and root.exists():
        # A user-selected package directory is permitted only at its known shape.
        if root.is_file():
            candidates.append(root)
        elif root.name.endswith(".app") and info.get("system") == "darwin":
            candidates.append(root / "Contents" / "MacOS" / "ODAFileConverter")
        elif root.is_dir() and info.get("system") == "windows":
            candidates.extend((root / "ODAFileConverter.exe", root / "bin" / "ODAFileConverter.exe"))
    candidates.extend(_platform_search_paths(info))
    candidates.extend(_indexed_search_paths(info))
    for candidate in candidates:
        valid, _, _ = _validate_converter(candidate, info)
        if valid:
            return candidate.resolve()
    return None


def _configured_converter() -> Path | None:
    try:
        value = json.loads(_oda_config_path().read_text(encoding="utf-8")).get("path", "")
    except (OSError, ValueError, TypeError):
        return None
    path = Path(str(value)).expanduser()
    if not path.is_absolute() or path.is_symlink():
        return None
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    # Never accept an ODA binary copied inside the first-party plugin package.
    try:
        if resolved == plugin_root().resolve() or plugin_root().resolve() in resolved.parents:
            return None
    except OSError:
        return None
    return resolved if resolved.name in _REQUIRED_CONVERTER_NAMES else None


def _converter_candidate(info: dict[str, str]) -> tuple[Path | None, str | None, bool, str]:
    """Return (converter, version, valid, source); source is "configured", "managed" or "discovered"."""
    configured = _configured_converter()
    if configured is not None:
        valid, version, detail = _validate_converter(configured, info)
        if valid:
            return configured, version, True, "configured"
        # A previously saved path can become stale after an upgrade or uninstall.
        # Keep probing the known installation locations so the user does not have
        # to choose the same converter again manually.
    managed = oda_installer.installed_executable()
    if managed is not None:
        valid, version, _ = _validate_converter(managed, info)
        if valid:
            return managed.resolve(), version or oda_installer.installed_info()["version"] or None, True, "managed"
    discovered = _find_converter(info=info)
    if discovered is not None:
        valid, version, _ = _validate_converter(discovered, info)
        if valid:
            return discovered, version, True, "discovered"
    return None, None, False, ""


def _persist_discovered_converter(converter: Path | None) -> None:
    """Remember a newly discovered converter for the next status probe."""
    if converter is None:
        return
    try:
        current = _configured_converter()
        if current and current == converter:
            return
        _atomic_write(_oda_config_path(), json.dumps({"path": str(converter)}, ensure_ascii=False, indent=2))
    except (OSError, TypeError, ValueError):
        # Discovery remains useful even when the settings directory is read-only.
        return


def _manifest(root: Path) -> dict[str, Any] | None:
    try:
        value = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) and value.get("id") == PLUGIN_ID else None


def _core_compatible(manifest: dict[str, Any]) -> bool:
    current = _version_tuple(APP_VERSION)
    minimum = manifest.get("min_core_version")
    maximum = manifest.get("max_core_version")
    compatible = manifest.get("compatible_core")
    if minimum and current < _version_tuple(str(minimum)):
        return False
    if maximum and current > _version_tuple(str(maximum)):
        return False
    if isinstance(compatible, dict):
        if compatible.get("min") and current < _version_tuple(str(compatible["min"])):
            return False
        if compatible.get("max") and current > _version_tuple(str(compatible["max"])):
            return False
    elif isinstance(compatible, (list, tuple, set)):
        if APP_VERSION not in {str(item) for item in compatible}:
            return False
    elif compatible and str(compatible) not in {APP_VERSION, "*"}:
        return False
    return True


def probe_status() -> dict[str, Any]:
    with _plugin_lock():
        root = plugin_root()
        manifest = _manifest(root)
        info = _platform_info()
        supported = _platform_supported(info)
        converter, converter_version, converter_valid, source = _converter_candidate(info)
        if source == "discovered":
            _persist_discovered_converter(converter)
        oda_invalid = converter is not None and not converter_valid
        # CAD translation support is part of Translator itself.  Older builds
        # wrote a manifest and an ``.enabled`` marker, but those files describe
        # an obsolete lifecycle and must not gate readiness anymore.
        plugin_state = "enabled"
        detail: list[str] = []
        oda_state = "missing"
        if not supported:
            detail.append("当前平台仅支持 macOS 13+（Apple Silicon/Intel）或 Windows 10 x64。")
        elif oda_invalid:
            oda_state = "incompatible"
            detail.append("之前连接的图纸转换工具已不可用，请重新安装或重新选择。")
        elif converter is not None:
            oda_state = "connected"
        enabled = oda_state == "connected" and supported
        if not supported:
            message = "当前平台不支持图纸转换工具。"
        elif oda_state == "connected":
            message = "图纸转换工具已连接。"
        elif oda_state == "incompatible":
            message = "已找到图纸转换工具，但当前版本不可用。"
        else:
            message = "未检测到图纸转换工具。"
        return {
            "plugin_id": PLUGIN_ID,
            "version": str(manifest.get("version") if manifest else PLUGIN_VERSION),
            "installed": plugin_state == "enabled",
            "enabled": enabled,
            "plugin": plugin_state,
            "oda": oda_state,
            "platform": info,
            "platform_supported": supported,
            "root": str(root),
            "converter": str(converter) if converter else None,
            "converter_path": str(converter) if converter else None,
            "converter_found": oda_state == "connected",
            "converter_version": converter_version if oda_state == "connected" else None,
            "converter_arch": info.get("arch") if oda_state == "connected" else None,
            "official_download_url": OFFICIAL_DOWNLOAD_URL,
            "license_action": "user_provided_oda",
            "oda_bundled": False,
            # managed = 一键安装的那一份（可卸载）；external = 用户自己装的（只连接，绝不删除）。
            "source": ("managed" if source == "managed" else "external") if oda_state == "connected" else "",
            "managed_installed": oda_installer.installed_executable() is not None,
            "one_click_supported": supported and oda_installer.supported(),
            "install": install_progress(),
            "message": message,
            "detail": detail,
        }


def _validate_manifest(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise _package_error("plugin.json 无法读取。") from exc
    if not isinstance(value, dict) or value.get("id") != PLUGIN_ID:
        raise _package_error("插件 ID 不匹配。")
    if (
        not isinstance(value.get("version"), str)
        or not re.match(r"^\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?$", value["version"].strip())
    ):
        raise _package_error("plugin.json 缺少有效 version。")
    if value.get("adapter") != "builtin":
        raise _package_error("adapter 不是 builtin。")
    unknown = set(value) - _MANIFEST_KEYS
    if unknown:
        raise _package_error("plugin.json 含未知字段：" + ", ".join(sorted(unknown)))
    checksums = value.get("sha256", {})
    if not isinstance(checksums, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in checksums.items()):
        raise _package_error("plugin.json 的 sha256 必须是文件名到摘要的映射。")
    return value


def _package_files(src: Path) -> list[Path]:
    files: list[Path] = []
    for path in src.rglob("*"):
        if path.is_symlink():
            raise _package_error("插件包包含符号链接。")
        if path.is_file():
            files.append(path)
    return files


def _validate_package_checksums(src: Path, manifest: dict[str, Any]) -> None:
    checksums = manifest.get("sha256", {})
    files = _package_files(src)
    for path in files:
        relative = path.relative_to(src)
        if path.name in _REQUIRED_CONVERTER_NAMES or "ODAFileConverter.app" in relative.parts:
            raise _package_error("插件包包含 ODA 转换器。")
    actual_names = {path.relative_to(src).as_posix() for path in files if path.name != "plugin.json"}
    declared_names = set(checksums)
    if actual_names != declared_names:
        missing = sorted(actual_names - declared_names)
        extra = sorted(declared_names - actual_names)
        raise _package_error(f"插件包没有为全部文件提供 sha256（缺少：{missing}，多余：{extra}）。")
    for relative, expected in checksums.items():
        relative_path = Path(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise _package_error(f"插件包路径越界：{relative}")
        file_path = (src / relative_path).resolve()
        if src.resolve() not in file_path.parents or not file_path.is_file() or file_path.is_symlink():
            raise _package_error(f"校验文件不存在：{relative}")
        actual = hashlib.sha256(file_path.read_bytes()).hexdigest()
        if actual.lower() != expected.lower():
            raise _package_error(f"插件校验失败：{relative}")


def install_from_directory(source: str) -> dict[str, Any]:
    with _plugin_lock():
        src = Path(source).expanduser().resolve()
        dst = plugin_root().resolve()
        if not src.is_dir():
            raise ValueError("找不到该插件包文件夹。")
        if src == dst or dst in src.parents or src in dst.parents:
            raise ValueError("无法从程序自身的插件文件夹安装，请选择已下载的插件包。")
        manifest = _validate_manifest(src / "plugin.json")
        if not _core_compatible(manifest):
            raise ValueError("此插件包与当前版本的程序不兼容，请下载对应版本。")
        _validate_package_checksums(src, manifest)
        dst.parent.mkdir(parents=True, exist_ok=True)
        staging = dst.with_name(f"{dst.name}.installing-{uuid.uuid4().hex}")
        backup = dst.with_name(f"{dst.name}.previous-{uuid.uuid4().hex}")
        old_oda: bytes | None = None
        old_oda_exists = False
        try:
            old_oda_path = _oda_config_path(dst)
            if old_oda_path.is_file() and not old_oda_path.is_symlink():
                old_oda = old_oda_path.read_bytes()
                old_oda_exists = True
            shutil.copytree(src, staging, symlinks=False)
            marker = {
                "plugin_id": PLUGIN_ID,
                "plugin_version": manifest["version"],
                "core_version": APP_VERSION,
                "core_version_sha256": hashlib.sha256(APP_VERSION.encode("utf-8")).hexdigest(),
                "core_version_hash": hashlib.sha256(APP_VERSION.encode("utf-8")).hexdigest(),
                "wrapper_sha256": hashlib.sha256((staging / "plugin.json").read_bytes()).hexdigest(),
                "wrapper_hash": hashlib.sha256((staging / "plugin.json").read_bytes()).hexdigest(),
            }
            _atomic_write(staging / ".enabled", json.dumps(marker, ensure_ascii=False, indent=2))
            if old_oda_exists and old_oda is not None:
                _atomic_write(staging / "oda.json", old_oda.decode("utf-8"))
            if dst.exists():
                os.replace(dst, backup)
            os.replace(staging, dst)
            shutil.rmtree(backup, ignore_errors=True)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            if not dst.exists() and backup.exists():
                os.replace(backup, dst)
            raise
        return probe_status()


def install_builtin() -> dict[str, Any]:
    """Legacy compatibility shim: CAD support is already built in."""
    return probe_status()


def connect_oda(path: str) -> dict[str, Any]:
    with _plugin_lock():
        candidate = Path(path).expanduser()
        if candidate.is_dir():
            candidate = _find_converter(candidate) or candidate
        try:
            candidate = candidate.resolve(strict=True)
        except OSError as exc:
            logger.info(f"[CAD 插件] 选中的转换工具路径不存在：{exc!r}")
            raise ValueError(NOT_CONVERTER_MESSAGE) from exc
        info = _platform_info()
        valid, _, detail = _validate_converter(candidate, info)
        if not valid:
            raise ValueError(detail or NOT_CONVERTER_MESSAGE)
        # A converter supplied inside our package would turn a separately licensed
        # dependency into a bundled component, which is prohibited.
        try:
            if plugin_root().resolve() in candidate.parents:
                raise ValueError("图纸转换工具不能位于本程序的插件文件夹中，请安装到其他位置后重新选择。")
        except OSError:
            pass
        root = plugin_root()
        root.mkdir(parents=True, exist_ok=True)
        _atomic_write(_oda_config_path(root), json.dumps({"path": str(candidate)}, ensure_ascii=False, indent=2))
        return probe_status()


def uninstall() -> dict[str, Any]:
    """Legacy compatibility shim: never remove built-in support or ODA config."""
    return probe_status()


def _forget_configured_converter() -> None:
    """一键装好就用装好的：之前连接（或自动找到并记下）的位置不再优先。"""
    try:
        _oda_config_path().unlink(missing_ok=True)
    except OSError:
        pass


_JOB = InstallJob("图纸转换工具", lambda: oda_installer.install, lambda: oda_installer.ComponentInstallError,
                  _forget_configured_converter)


def install_progress() -> dict[str, Any]:
    return _JOB.progress()


def start_install() -> dict[str, Any]:
    """后台开始一键安装（用户已在界面上确认 ODA 的使用条款）；进度用 install_progress() 查。"""
    if not _platform_supported(_platform_info()) or not oda_installer.supported():
        raise ValueError("当前系统不支持一键安装，可从 ODA 官网下载安装后选择它的安装位置。")
    return _JOB.start(0)


def cancel_install() -> dict[str, Any]:
    return _JOB.cancel()


def remove_managed() -> dict[str, Any]:
    """卸载一键安装的转换工具；用户自己装的从不删除。"""
    if _JOB.running():
        raise ValueError("组件正在安装，请稍候。")
    with _plugin_lock():
        oda_installer.uninstall()
    return probe_status()
