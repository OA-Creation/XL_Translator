"""Isolated credential directory layout and OS permission helpers for OAuth subscriptions.

Phase 1 stores CLIProxyAPI OAuth credential JSON files under
``APP_DATA_DIR/subscription-auth/`` — never under ``~/.cli-proxy-api`` — so
tests automatically stay isolated via ``TRANSLATOR_APP_DATA_DIR`` and
maintenance/reset operations own a single, bounded directory.

Security boundaries enforced here:
- Directory permissions: ``0o700`` on POSIX, owner-only ``icacls`` on Windows.
- File permissions: ``0o600`` on POSIX, owner-only ``icacls`` on Windows.
- Symlinks are never followed when tightening permissions or clearing files.
"""

from __future__ import annotations

import getpass
import os
import shutil
import stat
import subprocess
from pathlib import Path

from loguru import logger

import settings as settings_module

SUBSCRIPTION_AUTH_DIRNAME = "subscription-auth"
SUBSCRIPTION_AUTH_DIR_MODE = stat.S_IRWXU  # 0o700
SUBSCRIPTION_AUTH_FILE_MODE = stat.S_IRUSR | stat.S_IWUSR  # 0o600
_ICACLS_TIMEOUT_SECONDS = 10
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def subscription_auth_dir(app_data_dir: Path | None = None) -> Path:
    """Resolve ``subscription-auth/`` late from ``settings.APP_DATA_DIR``.

    Resolving late (rather than binding a module-level constant at import time)
    keeps ``IsolatedAppDataTestCase`` and monkeypatched test suites pointed at
    their temporary directory instead of the real user profile.
    """
    base = app_data_dir if isinstance(app_data_dir, Path) else (
        Path(app_data_dir) if app_data_dir is not None else settings_module.APP_DATA_DIR
    )
    if not isinstance(base, Path):
        base = Path(base)
    return base / SUBSCRIPTION_AUTH_DIRNAME


def _windows_owner_principal() -> str:
    account = (os.environ.get("USERNAME") or "").strip()
    if not account:
        try:
            account = getpass.getuser().strip()
        except Exception as exc:  # noqa: BLE001 - best-effort OS lookup
            logger.debug(f"读取 Windows 当前用户名失败：{type(exc).__name__}")
            return ""
    if not account:
        return ""
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    return f"{domain}\\{account}" if domain else account


def restrict_windows_dir_to_owner(path: Path) -> bool:
    """Restrict a Windows directory and inherited children to the current user via ``icacls``."""
    if os.name != "nt":
        return False
    principal = _windows_owner_principal()
    if not principal:
        return False
    run_kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "timeout": _ICACLS_TIMEOUT_SECONDS,
        "check": False,
    }
    if _NO_WINDOW:
        run_kwargs["creationflags"] = _NO_WINDOW
    try:
        completed = subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{principal}:(OI)(CI)F",
                "/Q",
            ],
            **run_kwargs,  # pyright: ignore[reportArgumentType,reportCallIssue]
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"未能收紧订阅凭据目录权限（icacls 超时 {_ICACLS_TIMEOUT_SECONDS}s，已跳过）")
        return False
    except Exception as exc:  # noqa: BLE001 - best-effort ACL tightening
        logger.warning(f"未能收紧订阅凭据目录权限（icacls 不可用）：{type(exc).__name__}")
        return False
    if completed.returncode != 0:
        logger.warning(f"未能收紧订阅凭据目录权限：icacls 退出码 {completed.returncode}")
        return False
    return True


def _is_symlink_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a symlink or (on Windows) an NTFS directory junction."""
    if path.is_symlink():
        return True
    if os.name != "nt":
        return False
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            return bool(isjunction(path))
        except OSError as exc:
            logger.debug(f"检查 Windows 目录联接点失败：{type(exc).__name__}")
            return False
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.debug(f"读取路径元数据失败：{type(exc).__name__}")
        return False
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    symlink_tag = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
    return getattr(st, "st_reparse_tag", 0) in (mount_point_tag, symlink_tag)


def restrict_path_to_owner(path: Path) -> bool:
    """Apply owner-only permissions to one regular file or directory (never symlinks)."""
    if _is_symlink_or_junction(path) or not path.exists():
        return False
    if path.is_dir():
        if os.name == "nt":
            return restrict_windows_dir_to_owner(path)
        try:
            path.chmod(SUBSCRIPTION_AUTH_DIR_MODE)
            return True
        except OSError as exc:
            logger.warning(f"未能设置订阅凭据目录权限：{type(exc).__name__}")
            return False
    if os.name == "nt":
        return settings_module.restrict_windows_file_to_owner(path)
    try:
        path.chmod(SUBSCRIPTION_AUTH_FILE_MODE)
        return True
    except OSError as exc:
        logger.warning(f"未能设置订阅凭据文件权限：{type(exc).__name__}")
        return False


def ensure_subscription_auth_dir(app_data_dir: Path | None = None) -> Path:
    """Create ``subscription-auth/`` if absent and tighten its OS permissions."""
    target = subscription_auth_dir(app_data_dir)
    if _is_symlink_or_junction(target):
        raise ValueError("订阅凭据目录不能是符号链接。")
    target.mkdir(parents=True, exist_ok=True)
    restrict_path_to_owner(target)
    return target


def _ensure_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def tighten_subscription_auth_permissions(auth_dir: Path | None = None) -> int:
    """Tighten permissions on ``subscription-auth/`` and every non-symlink entry inside it."""
    root = auth_dir if isinstance(auth_dir, Path) else (
        Path(auth_dir) if auth_dir is not None else subscription_auth_dir()
    )
    if root.is_symlink() or not root.is_dir():
        return 0
    tightened = 0
    if restrict_path_to_owner(root):
        tightened += 1
    for entry in sorted(root.rglob("*")):
        if entry.is_symlink():
            continue
        if not _ensure_within(root, entry):
            continue
        if restrict_path_to_owner(entry):
            tightened += 1
    return tightened


def write_subscription_auth_file(
    filename: str,
    content: str,
    *,
    auth_dir: Path | None = None,
) -> Path:
    """Atomically write one credential file into ``subscription-auth/`` with owner-only permissions."""
    cleaned = str(filename or "").strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or Path(cleaned).name != cleaned
    ):
        raise ValueError("订阅凭据文件名不合法。")
    root = (
        ensure_subscription_auth_dir()
        if auth_dir is None
        else Path(auth_dir)
    )
    if auth_dir is not None:
        if root.is_symlink():
            raise ValueError("订阅凭据目录不能是符号链接。")
        root.mkdir(parents=True, exist_ok=True)
        restrict_path_to_owner(root)
    target = root / cleaned
    if target.is_symlink():
        raise ValueError("订阅凭据文件不能是符号链接。")
    settings_module.write_private_text_file(target, content)
    return target


def list_subscription_auth_files(auth_dir: Path | None = None) -> list[Path]:
    """Return regular, non-symlink credential files inside ``subscription-auth/``."""
    root = auth_dir if isinstance(auth_dir, Path) else (
        Path(auth_dir) if auth_dir is not None else subscription_auth_dir()
    )
    if root.is_symlink() or not root.is_dir():
        return []
    files: list[Path] = []
    for entry in sorted(root.rglob("*")):
        if entry.is_symlink() or not entry.is_file():
            continue
        if not _ensure_within(root, entry):
            continue
        files.append(entry)
    return files


def count_subscription_auth_files(auth_dir: Path | None = None) -> int:
    """Return how many credential files currently exist in ``subscription-auth/``."""
    return len(list_subscription_auth_files(auth_dir))


def clear_subscription_auth_dir(auth_dir: Path | None = None) -> int:
    """Remove all files under ``subscription-auth/`` and remove the directory safely.

    Never follows symlinks outside the credential directory.  Returns the
    number of regular files removed.
    """
    using_default = auth_dir is None
    root = subscription_auth_dir() if using_default else Path(auth_dir)
    if not root.exists() and not root.is_symlink():
        return 0
    if using_default:
        app_root = Path(settings_module.APP_DATA_DIR).resolve()
        try:
            root.parent.resolve().relative_to(app_root.parent)
            if root.parent.resolve() != app_root:
                raise ValueError("outside app data dir")
        except (OSError, ValueError) as exc:
            raise RuntimeError("为安全起见，清理仅删除本程序数据文件夹中的订阅凭据目录。") from exc
    if root.is_symlink():
        root.unlink(missing_ok=True)
        return 0
    if not root.is_dir():
        root.unlink(missing_ok=True)
        return 1

    removed_files = 0
    # Walk bottom-up without following symlinks so a crafted symlink inside
    # subscription-auth/ can never cause rmtree to escape the directory.
    for current, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        current_path = Path(current)
        for name in filenames:
            item = current_path / name
            is_link = item.is_symlink()
            item.unlink(missing_ok=True)
            if not is_link:
                removed_files += 1
        for name in dirnames:
            sub = current_path / name
            if sub.is_symlink():
                sub.unlink(missing_ok=True)
            else:
                shutil.rmtree(sub, ignore_errors=False)
    try:
        root.rmdir()
    except OSError as exc:
        logger.debug(f"移除空订阅凭据目录失败：{exc!r}")
    logger.info("已清理本地订阅凭据目录：removed_files={}", removed_files)
    return removed_files
