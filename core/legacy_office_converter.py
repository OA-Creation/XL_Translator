"""老旧 Office 格式（.xls / .doc）静默无损自动转换协调模块（A-07）。

优先级：本机 Microsoft Office / WPS（仅 Windows 无头 COM） → 本机 LibreOffice ``soffice --headless``。
只要具备任一可用转换器，即在工作目录内静默无损转为 ``.xlsx`` / ``.docx``，不弹长篇阻断警告、
且严禁抢夺前台窗口焦点；仅当两种转换工具均缺失时才给出简短轻提示。
"""

from __future__ import annotations

import platform
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from loguru import logger

from core.word_converter import (
    WordConversionError,
    convert_with_libreoffice as convert_doc_with_libreoffice,
    convert_with_native_word,
    convert_with_textutil,
    get_local_word_automation_availability,
    libreoffice_doc_conversion_available,
)
from core.xls_converter import (
    convert_with_excel,
    convert_with_fallback as convert_xls_with_fallback,
    convert_with_libreoffice as convert_xls_with_libreoffice,
    get_local_excel_availability,
    libreoffice_xls_conversion_available,
)

LegacyKind = Literal["xls", "doc"]


@dataclass(frozen=True)
class LegacyConverterAvailability:
    """老格式（.xls / .doc）本机无损转换器的探测结论。"""

    available: bool
    engine: str  # "office" | "wps" | "libreoffice" | ""
    native_available: bool
    libreoffice_available: bool
    reason: str = ""


@dataclass(frozen=True)
class LegacyConversionResult:
    """一次老格式静默转换的产出路径与方式。"""

    path: Path
    engine: str
    lossless: bool
    notes: tuple[str, ...] = ()


def _windows_wps_progid_available(progids: tuple[str, ...]) -> bool:
    """Windows 下仅查注册表 ProgID 探测 WPS COM，绝不拉起任何可见窗口。"""
    if platform.system() != "Windows":
        return False
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return False
    for progid in progids:
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid):
                return True
        except OSError:
            continue
    return False


def probe_legacy_office_converter(kind: LegacyKind) -> LegacyConverterAvailability:
    """按「本机 Office / WPS → LibreOffice」顺序探测老格式无损转换能力。"""
    if kind == "xls":
        native_ok, native_reason = get_local_excel_availability()
        if native_ok:
            return LegacyConverterAvailability(
                available=True,
                engine="office",
                native_available=True,
                libreoffice_available=libreoffice_xls_conversion_available(),
                reason="",
            )
        if _windows_wps_progid_available(("ket.Application", "et.Application")):
            return LegacyConverterAvailability(
                available=True,
                engine="wps",
                native_available=True,
                libreoffice_available=libreoffice_xls_conversion_available(),
                reason="",
            )
        lo_ok = libreoffice_xls_conversion_available()
        if lo_ok:
            return LegacyConverterAvailability(
                available=True,
                engine="libreoffice",
                native_available=False,
                libreoffice_available=True,
                reason="已检测到本机 LibreOffice，将静默转换为 .xlsx。",
            )
        return LegacyConverterAvailability(
            available=False,
            engine="",
            native_available=False,
            libreoffice_available=False,
            reason=native_reason or "本机未安装 Microsoft Excel 或 LibreOffice。",
        )

    native_ok, native_reason = get_local_word_automation_availability()
    if native_ok:
        return LegacyConverterAvailability(
            available=True,
            engine="office",
            native_available=True,
            libreoffice_available=libreoffice_doc_conversion_available(),
            reason="",
        )
    if _windows_wps_progid_available(("kwps.Application", "wps.Application")):
        return LegacyConverterAvailability(
            available=True,
            engine="wps",
            native_available=True,
            libreoffice_available=libreoffice_doc_conversion_available(),
            reason="",
        )
    lo_ok = libreoffice_doc_conversion_available()
    if lo_ok:
        return LegacyConverterAvailability(
            available=True,
            engine="libreoffice",
            native_available=False,
            libreoffice_available=True,
            reason="已检测到本机 LibreOffice，将静默转换为 .docx。",
        )
    return LegacyConverterAvailability(
        available=False,
        engine="",
        native_available=False,
        libreoffice_available=False,
        reason=native_reason or "本机未安装 Microsoft Word 或 LibreOffice。",
    )


def _stage_into_work_dir(converted: Path, source: Path, work_dir: Path | None) -> Path:
    if work_dir is None:
        return converted
    work_dir.mkdir(parents=True, exist_ok=True)
    target = work_dir / f"{source.stem}{converted.suffix}"
    if target.resolve() != converted.resolve():
        shutil.move(str(converted), str(target))
        return target
    return converted


def convert_legacy_office_silent(
    source_path: str | Path,
    *,
    work_dir: Path | None = None,
    allow_lossy_fallback: bool = False,
) -> LegacyConversionResult:
    """将老旧 .xls / .doc 静默无损转为 .xlsx / .docx（Office → LibreOffice，全程无头不抢焦点）。"""
    source = Path(source_path)
    suffix = source.suffix.lower()
    notes: list[str] = []

    if suffix == ".xls":
        native_ok, _ = get_local_excel_availability()
        if native_ok:
            from core.excel_automation import create_excel_app, finalize_excel_thread, initialize_excel_thread

            thread_state = None
            app = None
            try:
                thread_state = initialize_excel_thread()
                app = create_excel_app(visible=False, add_book=False)
                out = convert_with_excel(app, source)
                return LegacyConversionResult(
                    path=_stage_into_work_dir(out, source, work_dir),
                    engine="office",
                    lossless=True,
                )
            except Exception as exc:  # noqa: BLE001 - fall back to LibreOffice headless
                logger.info(f"[老格式静默转换] 本机 Excel 转换 {source.name} 失败，尝试 LibreOffice：{exc!r}")
                notes.append(f"本机 Excel 不可用，已回退 LibreOffice：{exc}")
            finally:
                if app is not None:
                    try:
                        app.quit()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(f"[老格式静默转换] 关闭 Excel 实例失败：{exc!r}")
                finalize_excel_thread(thread_state)
        if libreoffice_xls_conversion_available():
            out = convert_xls_with_libreoffice(source)
            return LegacyConversionResult(
                path=_stage_into_work_dir(out, source, work_dir),
                engine="libreoffice",
                lossless=True,
                notes=tuple(notes),
            )
        if allow_lossy_fallback:
            out = convert_xls_with_fallback(source)
            return LegacyConversionResult(
                path=_stage_into_work_dir(out, source, work_dir),
                engine="xlrd_fallback",
                lossless=False,
                notes=tuple(notes),
            )
        raise RuntimeError(
            "本机未找到 Microsoft Excel 或 LibreOffice，无法无损转换 .xls；"
            "建议安装任一工具或先另存为 .xlsx 后翻译。"
        )

    if suffix == ".doc":
        native_ok, _ = get_local_word_automation_availability()
        if native_ok:
            try:
                out = convert_with_native_word(source)
                return LegacyConversionResult(
                    path=_stage_into_work_dir(out, source, work_dir),
                    engine="office",
                    lossless=True,
                )
            except Exception as exc:  # noqa: BLE001 - fall back to LibreOffice headless
                logger.info(f"[老格式静默转换] 本机 Word 转换 {source.name} 失败，尝试 LibreOffice：{exc!r}")
                notes.append(f"本机 Word 不可用，已回退 LibreOffice：{exc}")
        if libreoffice_doc_conversion_available():
            out = convert_doc_with_libreoffice(source)
            return LegacyConversionResult(
                path=_stage_into_work_dir(out, source, work_dir),
                engine="libreoffice",
                lossless=True,
                notes=tuple(notes),
            )
        if allow_lossy_fallback and platform.system() == "Darwin":
            out = convert_with_textutil(source)
            return LegacyConversionResult(
                path=_stage_into_work_dir(out, source, work_dir),
                engine="textutil",
                lossless=False,
                notes=tuple(notes),
            )
        raise WordConversionError(
            "本机未找到 Microsoft Word 或 LibreOffice，无法无损转换 .doc；"
            "建议安装任一工具或先另存为 .docx 后翻译。"
        )

    raise ValueError(f"不支持的老格式后缀：{source.suffix}")
