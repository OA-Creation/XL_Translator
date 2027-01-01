from __future__ import annotations

import platform
from dataclasses import dataclass
from typing import Any

import psutil
from loguru import logger

from core.user_facing_errors import humanize_error


SUPPORTED_LOCAL_EXCEL_PLATFORMS = {"Darwin", "Windows"}


@dataclass
class ExcelThreadState:
    pythoncom: Any | None = None
    com_initialized: bool = False


def local_excel_platform() -> str:
    return platform.system()


def supports_local_excel_automation() -> bool:
    return local_excel_platform() in SUPPORTED_LOCAL_EXCEL_PLATFORMS


def initialize_excel_thread() -> Any | None:
    """Initialize per-thread state required by the platform's Excel bridge."""
    if local_excel_platform() != "Windows":
        return None

    try:
        import pythoncom
    except ImportError as exc:
        raise RuntimeError("本机缺少连接 Excel 所需的组件。") from exc

    pythoncom.CoInitialize()
    return ExcelThreadState(pythoncom=pythoncom, com_initialized=True)


def finalize_excel_thread(thread_state: Any | None) -> None:
    if not getattr(thread_state, "com_initialized", False):
        return

    pythoncom = getattr(thread_state, "pythoncom", None)
    if pythoncom is None:
        return

    try:
        pythoncom.CoUninitialize()
    except Exception as exc:
        logger.debug(f"释放 Excel 线程 COM 环境失败，已忽略：{exc!r}")


def create_excel_app(*, visible: bool = False, add_book: bool = False):
    import xlwings as xw

    app = xw.App(visible=visible, add_book=add_book)
    _disable_macros(app)
    return app


def _disable_macros(app) -> None:
    """用程序打开的文件一律禁用宏（msoAutomationSecurityForceDisable = 3），和 Word、PowerPoint 的转换一致。

    Excel 被程序启动时默认是「启用所有宏」，而这里打开的是别人发来的 .xls / .xlsm。
    """
    try:
        if local_excel_platform() == "Darwin":
            from appscript import k  # pyright: ignore[reportMissingImports]

            app.api.automation_security.set(k.msoAutomationSecurityForceDisable)
        else:
            app.api.AutomationSecurity = 3
    except Exception as exc:
        logger.warning(f"设置 Excel 宏安全级别失败：{exc!r}")


def get_excel_process_pid(app) -> int | None:
    pid = getattr(app, "pid", None)
    if isinstance(pid, int) and pid > 0:
        return pid
    return None


def probe_local_excel_automation() -> tuple[bool, str]:
    """Probe whether local Excel automation is actually usable on this machine."""
    if not supports_local_excel_automation():
        logger.debug(f"当前平台 {local_excel_platform()} 暂不支持本地 Excel 自动化")
        return False, "本机操作系统不支持使用 Excel 转换。"

    try:
        thread_state = initialize_excel_thread()
    except Exception as exc:
        logger.debug(f"初始化本地 Excel 自动化失败原始错误：{exc!r}")
        return False, "未能连接本机 Excel：" + humanize_error(
            exc,
            fallback="本机缺少连接 Excel 所需的组件。",
        )

    app = None
    try:
        try:
            app = create_excel_app(visible=False, add_book=False)
        except ImportError:
            return False, "本机缺少连接 Excel 所需的组件。"
        except Exception as exc:
            logger.debug(f"启动本地 Excel 失败原始错误：{exc!r}")
            return False, "本机 Excel 未能启动：" + humanize_error(
                exc,
                fallback="可能未安装，或未授权本程序控制它。",
            )

        try:
            app.display_alerts = False
        except Exception as exc:
            logger.debug(f"关闭 Excel 弹窗提示失败，已忽略：{exc!r}")
        return True, ""
    finally:
        if app is not None:
            try:
                app.quit()
            except Exception:
                try:
                    app.kill()
                except Exception as exc:
                    logger.debug(f"强制结束 Excel 进程失败，已忽略：{exc!r}")
        finalize_excel_thread(thread_state)


def terminate_process_tree(pid: int | None, *, force: bool = False, timeout: float = 3.0) -> bool:
    """Terminate a process tree by PID on any supported desktop platform."""
    if not pid:
        return False

    try:
        root = psutil.Process(pid)
    except psutil.Error:
        return True

    processes = root.children(recursive=True)
    processes.append(root)

    unique_processes: list[psutil.Process] = []
    seen_pids: set[int] = set()
    for proc in processes:
        if proc.pid in seen_pids:
            continue
        seen_pids.add(proc.pid)
        unique_processes.append(proc)

    for proc in reversed(unique_processes):
        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
        except psutil.Error:
            continue

    _, alive = psutil.wait_procs(unique_processes, timeout=timeout)
    if not alive:
        return True

    if force:
        return False

    for proc in alive:
        try:
            proc.kill()
        except psutil.Error:
            continue

    _, still_alive = psutil.wait_procs(alive, timeout=timeout)
    return not still_alive
