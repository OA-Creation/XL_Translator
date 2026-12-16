"""受管订阅代理组件（CLIProxyAPI）的安装、状态与卸载接口。"""

from __future__ import annotations

import platform
import sys
from typing import Any

from fastapi import FastAPI, HTTPException

from api.component_install_job import InstallJob
from core import internal_switches
from core import subscription_component as installer
from core import subscription_proxy


def _on_install_success() -> None:
    # 升级或重装完成后停止旧版代理实例，让下次使用按需拉起新版本二进制。
    subscription_proxy.shutdown_default_proxy()


_JOB = InstallJob(
    installer.COMPONENT_NAME,
    lambda: installer.install,
    lambda: installer.ComponentInstallError,
    _on_install_success,
)


def install_progress() -> dict[str, Any]:
    return _JOB.progress()


def _unsupported_reason() -> str:
    if installer.manifest_files():
        return ""
    return (
        "当前系统暂不支持自动安装订阅登录组件，"
        f"当前平台为 {sys.platform} {platform.machine().lower()}。"
    )


def probe_status() -> dict[str, Any]:
    """查询组件安装状态与代理运行态（不会触发代理懒启动，不返回任何密钥）。"""
    info = installer.installed_info()
    reason = _unsupported_reason()
    return {
        "enabled": internal_switches.subscription_accounts_enabled(),
        "state": "connected" if info["installed"] else "missing",
        "installed": bool(info["installed"]),
        "version": str(info.get("cliproxyapi") or ""),
        "latest_version": installer.CLIPROXYAPI_VERSION,
        "outdated": bool(info.get("outdated")),
        "path": str(info.get("path") or ""),
        "platform": str(info.get("platform") or installer.platform_key()),
        "one_click_supported": not reason,
        "one_click_reason": reason,
        "download_bytes": installer.download_size(),
        "install": install_progress(),
        "proxy": subscription_proxy.proxy_status(),
    }


def start_install() -> dict[str, Any]:
    """在后台启动按需下载与安装；已在安装中时返回当前进度。开关关着时拒绝。"""
    if not internal_switches.subscription_accounts_enabled():
        raise subscription_proxy.SubscriptionDisabledError(internal_switches.SUBSCRIPTION_DISABLED_MESSAGE)
    reason = _unsupported_reason()
    if reason:
        raise ValueError(reason)
    return _JOB.start(installer.download_size())


def cancel_install() -> dict[str, Any]:
    return _JOB.cancel()


def uninstall() -> dict[str, Any]:
    """先停止受管代理进程（释放 Windows 可执行文件占用），再卸载组件。"""
    if _JOB.running():
        raise ValueError("组件正在安装，请稍候。")
    subscription_proxy.shutdown_default_proxy()
    installer.uninstall()
    return probe_status()


def register(app: FastAPI) -> None:
    """Register the managed subscription-proxy component routes on ``app``."""

    @app.get("/api/plugins/subscription-proxy")
    def subscription_proxy_status() -> dict[str, Any]:
        return probe_status()

    @app.post("/api/plugins/subscription-proxy/install")
    def install_subscription_proxy() -> dict[str, Any]:
        """Download and install CLIProxyAPI in the background; poll install-progress."""
        try:
            return start_install()
        except subscription_proxy.SubscriptionDisabledError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/plugins/subscription-proxy/install-progress")
    def subscription_proxy_install_progress() -> dict[str, Any]:
        return install_progress()

    @app.post("/api/plugins/subscription-proxy/cancel-install")
    def cancel_subscription_proxy_install() -> dict[str, Any]:
        return cancel_install()

    @app.post("/api/plugins/subscription-proxy/uninstall")
    def uninstall_subscription_proxy() -> dict[str, Any]:
        try:
            return uninstall()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/plugins/subscription-proxy/official-download")
    def official_subscription_proxy_download() -> dict[str, str]:
        """Return the upstream CLIProxyAPI repository URL without downloading."""
        url = installer.OFFICIAL_CLIPROXYAPI_URL
        return {"authorization_url": url, "url": url}


__all__ = [
    "cancel_install",
    "install_progress",
    "probe_status",
    "register",
    "start_install",
    "uninstall",
]
