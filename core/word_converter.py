"""Legacy Word document conversion helpers."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from core.user_facing_errors import humanize_error

SUPPORTED_WORD_SUFFIXES = {".docx", ".doc"}


DOCX_FILE_FORMAT = 16
WORD_CONVERSION_TIMEOUT_SECONDS = 180


class WordConversionError(Exception):
    """Raised when a legacy Word document cannot be converted to DOCX."""


@dataclass(frozen=True)
class WordConversionResult:
    path: Path
    method: str
    fallback_messages: list[str] = field(default_factory=list)
    # A legacy .doc converted with Microsoft Word is the only high-fidelity
    # path.  LibreOffice and textutil are useful, but are compatibility paths
    # which must never be selected without an explicit task-level approval.
    fidelity: str = "high_fidelity"


def is_legacy_word_doc(path: str | Path) -> bool:
    """Return whether a path points to an old binary .doc document."""
    return Path(path).suffix.lower() == ".doc"


def _is_valid_docx_quiet(path: Path) -> bool:
    try:
        _validate_docx(path)
        return True
    except Exception as exc:  # noqa: BLE001 - validation probe for cache self-heal
        logger.debug(f"[解析缓存] 缓存 .docx 校验未通过：{exc!r}")
        return False


def convert_doc_to_docx(
    doc_path: str | Path,
    *,
    prefer_native_word: bool = True,
    allow_compatibility_fallback: bool = False,
) -> WordConversionResult:
    """Convert a legacy ``.doc`` to a temporary ``.docx``.

    Microsoft Word is the high-fidelity path.  LibreOffice and macOS
    ``textutil`` can alter layout, fields, drawings or macros, so they are
    considered only when the caller has already recorded the user's explicit
    compatibility-mode confirmation.  This boundary is intentionally here,
    rather than merely in the UI, so a future API/CLI caller cannot silently
    degrade a document.
    """
    source_path = Path(doc_path)
    if not is_legacy_word_doc(source_path):
        raise WordConversionError(f"不是旧版 .doc 文件：{source_path}")

    from core.office_parse_cache import (
        NS_WORD_DOC_CONVERT,
        NS_WORD_DOC_CONVERT_META,
        get_or_build_converted_file,
        word_converter_parser_ver,
    )
    from core.parse_cache import parse_cache_enabled

    if not parse_cache_enabled() or not source_path.is_file():
        return _convert_doc_to_docx_uncached(
            source_path,
            prefer_native_word=prefer_native_word,
            allow_compatibility_fallback=allow_compatibility_fallback,
        )

    opts = {
        "allow_fallback": bool(allow_compatibility_fallback),
        "fidelity_pref": "high" if prefer_native_word else "compat",
    }

    def _build() -> tuple[Path, dict[str, object]]:
        res = _convert_doc_to_docx_uncached(
            source_path,
            prefer_native_word=prefer_native_word,
            allow_compatibility_fallback=allow_compatibility_fallback,
        )
        return res.path, {
            "schema": 1,
            "method": res.method,
            "fidelity": res.fidelity,
            "fallback_messages": list(res.fallback_messages),
        }

    out_path, meta, from_cache = get_or_build_converted_file(
        source_path,
        namespace=NS_WORD_DOC_CONVERT,
        meta_namespace=NS_WORD_DOC_CONVERT_META,
        ext="docx",
        parser_ver=word_converter_parser_ver(),
        opts=opts,
        dest_factory=lambda: _get_temp_docx_path(source_path),
        builder=_build,
        validator=_is_valid_docx_quiet,
        # Only the first-choice path is cached; a fallback after a failure retries next time.
        cacheable=lambda m: not m.get("fallback_messages"),
    )
    method = str(meta.get("method") or "本地 Word")
    fidelity = str(meta.get("fidelity") or "high_fidelity")
    raw_messages = meta.get("fallback_messages")
    fallback_messages = [str(m) for m in raw_messages] if isinstance(raw_messages, list) else []
    if from_cache:
        logger.debug(f".doc 转换命中共用解析缓存：{source_path.name} -> {out_path.name} ({method})")
    return WordConversionResult(
        path=out_path,
        method=method,
        fallback_messages=fallback_messages,
        fidelity=fidelity,
    )


def _convert_doc_to_docx_uncached(
    source_path: Path,
    *,
    prefer_native_word: bool = True,
    allow_compatibility_fallback: bool = False,
) -> WordConversionResult:
    high_fidelity_attempts: list[tuple[str, object]] = []
    if prefer_native_word:
        high_fidelity_attempts.append(("本地 Word", convert_with_native_word))

    compatibility_attempts: list[tuple[str, object]] = []
    if allow_compatibility_fallback:
        compatibility_attempts.append(("LibreOffice", convert_with_libreoffice))
        if platform.system() == "Darwin":
            compatibility_attempts.append(("macOS textutil", convert_with_textutil))

    errors: list[str] = []
    for method_name, converter in high_fidelity_attempts:
        output_path: Path | None = None
        try:
            output_path = converter(source_path)
            _validate_docx(output_path)
            logger.info(f".doc 转换成功：{source_path.name} -> {output_path.name} ({method_name})")
            return WordConversionResult(
                path=output_path,
                method=method_name,
                fallback_messages=list(errors),
                fidelity="high_fidelity",
            )
        except Exception as exc:  # noqa: BLE001 - later path requires consent.
            # 这一份是这次尝试刚落下盘、又被判无效的产物：调用方拿到的是异常，不是
            # 路径，不会有人再来回收它。
            _discard_partial_output(output_path)
            user_message = humanize_error(exc)
            errors.append(f"{method_name} 不可用：{user_message}")
            logger.info(f".doc 转换策略不可用 {source_path.name} ({method_name}): {user_message}")
            logger.debug(f".doc 转换策略不可用 {source_path.name} ({method_name})，原始信息：{exc}")

    if not allow_compatibility_fallback:
        detail = "；".join(errors) if errors else "未启用本机 Microsoft Word 高保真自动化"
        raise WordConversionError(
            "无法使用本机 Microsoft Word 高保真转换 .doc。"
            "未取得兼容转换确认，因此不会自动改用 LibreOffice 或 macOS textutil。"
            "请安装/授权 Microsoft Word 后重试，或在确认可能损失版式、域、图文和宏后明确允许兼容转换。"
            f" 详情：{detail}"
        )

    for method_name, converter in compatibility_attempts:
        output_path: Path | None = None
        try:
            output_path = converter(source_path)
            _validate_docx(output_path)
            logger.info(f".doc 兼容转换成功：{source_path.name} -> {output_path.name} ({method_name})")
            return WordConversionResult(
                path=output_path,
                method=method_name,
                fallback_messages=list(errors),
                fidelity="compatibility",
            )
        except Exception as exc:  # noqa: BLE001 - each opted-in strategy falls through.
            _discard_partial_output(output_path)
            user_message = humanize_error(exc)
            errors.append(f"{method_name} 不可用：{user_message}")
            logger.info(f".doc 兼容转换策略不可用 {source_path.name} ({method_name}): {user_message}")
            logger.debug(f".doc 兼容转换策略不可用 {source_path.name} ({method_name})，原始信息：{exc}")

    detail = "；".join(errors) if errors else "没有可用的转换策略"
    raise WordConversionError(
        "无法将旧版 .doc 转换为 .docx。"
        "请确认本机 Microsoft Word 或 LibreOffice 可用，"
        "或手动另存为 .docx 后再翻译。"
        f" 详情：{detail}"
    )


def get_local_word_automation_availability() -> tuple[bool, str]:
    """Check for a local high-fidelity Word automation path without prompting.

    This is deliberately a conservative availability probe.  TCC permission is
    still checked by the actual conversion, where its failure can be recorded
    against the individual file instead of being mistaken for a successful
    preflight.
    """
    system = platform.system()
    if system == "Darwin":
        osascript_path = shutil.which("osascript") or "/usr/bin/osascript"
        if not Path(osascript_path).exists():
            return False, "本机缺少连接 Word 所需的系统组件。"
        if not Path("/Applications/Microsoft Word.app").exists():
            return False, "未找到 Microsoft Word，可能尚未安装。"
        return True, "已检测到 Microsoft Word；实际转换仍可能要求自动化权限。"
    if system == "Windows":
        try:
            import pythoncom  # noqa: F401
            import win32com.client  # noqa: F401
        except ImportError:
            return False, "本机缺少连接 Word 所需的组件。"
        return True, "已检测到 Windows Word 自动化依赖；实际转换仍会验证 Word 安装状态。"
    logger.debug(f"当前平台 {system} 不支持本机 Microsoft Word 自动化")
    return False, "当前系统不支持使用本机 Word 进行转换。"


def libreoffice_doc_conversion_available() -> bool:
    """本机是否具备 LibreOffice 无头转换 .doc 的能力。"""
    return _find_soffice() is not None


def convert_with_native_word(doc_path: str | Path) -> Path:
    """Convert .doc to .docx with Microsoft Word when supported locally."""
    system = platform.system()
    source_path = Path(doc_path)
    output_path = _get_temp_docx_path(source_path)
    if system == "Windows":
        _convert_with_windows_word(source_path, output_path)
        return output_path
    if system == "Darwin":
        _convert_with_macos_word(source_path, output_path)
        return output_path
    logger.debug(f"当前平台 {system} 暂不支持本地 Word 自动化")
    raise WordConversionError("当前系统不支持使用本机 Word 进行转换。")


def convert_with_libreoffice(doc_path: str | Path) -> Path:
    """Convert .doc to .docx with LibreOffice/soffice when installed.

    每次转换都带一份独立的 ``-env:UserInstallation`` 临时配置目录：两个 soffice
    进程不能共享用户配置目录，用户开着 LibreOffice 图形界面时 headless 会静默
    失败。UNO 编号路径、xls_converter、ppt_converter 都已是这个做法。
    """
    source_path = Path(doc_path)
    soffice_path = _find_soffice()
    if soffice_path is None:
        raise WordConversionError("本机未找到 LibreOffice。")

    output_path = _get_temp_docx_path(source_path)
    work_dir = Path(tempfile.mkdtemp(prefix="word_translator_lo_"))
    profile_dir = work_dir / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        command = [
            str(soffice_path),
            "--headless",
            "--invisible",
            "--nologo",
            "--nofirststartwizard",
            "--norestore",
            "--nodefault",
            f"-env:UserInstallation={profile_dir.as_uri()}",
            "--convert-to",
            "docx",
            "--outdir",
            str(work_dir),
            str(source_path),
        ]
        _run_command(command, timeout=WORD_CONVERSION_TIMEOUT_SECONDS)
        converted_path = work_dir / f"{source_path.stem}.docx"
        if not converted_path.exists():
            candidates = list(work_dir.glob("*.docx"))
            if len(candidates) == 1:
                converted_path = candidates[0]
        if not converted_path.exists():
            raise WordConversionError("LibreOffice 未生成 .docx 输出。")
        shutil.move(str(converted_path), str(output_path))
        return output_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def convert_with_textutil(doc_path: str | Path) -> Path:
    """Convert .doc to .docx with macOS textutil."""
    if platform.system() != "Darwin":
        raise WordConversionError("textutil 仅在 macOS 上可用。")
    textutil_path = shutil.which("textutil") or "/usr/bin/textutil"
    if not Path(textutil_path).exists():
        raise WordConversionError("未找到 textutil。")
    source_path = Path(doc_path)
    output_path = _get_temp_docx_path(source_path)
    command = [
        textutil_path,
        "-convert",
        "docx",
        "-output",
        str(output_path),
        str(source_path),
    ]
    _run_command(command, timeout=WORD_CONVERSION_TIMEOUT_SECONDS)
    return output_path


def _convert_with_windows_word(source_path: Path, output_path: Path) -> None:
    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:
        raise WordConversionError("本机缺少连接 Word 所需的组件。") from exc

    word = None
    document = None
    pythoncom.CoInitialize()
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        try:
            word.AutomationSecurity = 3
        except Exception as exc:
            logger.debug(f"设置 Word 宏安全级别失败，已忽略：{exc!r}")
            pass
        document = word.Documents.Open(
            str(source_path),
            ReadOnly=True,
            AddToRecentFiles=False,
            ConfirmConversions=False,
            NoEncodingDialog=True,
        )
        document.SaveAs2(str(output_path), FileFormat=DOCX_FILE_FORMAT)
    except Exception as exc:  # noqa: BLE001 - converted to user-facing fallback.
        logger.debug(f"使用本地 Word 转换失败原始错误：{exc!r}")
        raise WordConversionError(
            "使用本机 Word 转换失败："
            + humanize_error(exc, fallback="Word 未能完成本次转换。")
        ) from exc
    finally:
        if document is not None:
            try:
                document.Close(False)
            except Exception as exc:
                logger.debug(f"关闭 Word 文档失败，已忽略：{exc!r}")
                pass
        if word is not None:
            try:
                word.Quit()
            except Exception as exc:
                logger.debug(f"退出 Word 程序失败，已忽略：{exc!r}")
                pass
        pythoncom.CoUninitialize()


def _convert_with_macos_word(source_path: Path, output_path: Path) -> None:
    osascript_path = shutil.which("osascript") or "/usr/bin/osascript"
    if not Path(osascript_path).exists():
        raise WordConversionError("未找到 osascript。")

    script = """
on run argv
    set inputPath to POSIX file (item 1 of argv)
    set outputPath to POSIX file (item 2 of argv)
    tell application "Microsoft Word"
        set visible to false
        try
            set display alerts to false
        end try
        try
            set automation security to 3
        end try
        open inputPath
        set activeDoc to active document
        try
            save as activeDoc file name outputPath file format format XML document
        on error errMsg
            -- A failed save must still close the document, or it lingers in
            -- Word and breaks the next conversion of the same file name.
            try
                close activeDoc saving no
            end try
            error errMsg
        end try
        close activeDoc saving no
    end tell
end run
"""
    _run_command(
        [osascript_path, "-e", script, str(source_path), str(output_path)],
        timeout=WORD_CONVERSION_TIMEOUT_SECONDS,
    )


def _find_soffice() -> Path | None:
    # 先看标准安装位置，再退回 PATH：PATH 上的 soffice 常常是包管理器生成的包装脚本
    # （/opt/homebrew/bin/soffice 就是），标准安装位置的才是应用包里的那一个。
    candidates: list[Path] = []
    if platform.system() == "Darwin":
        candidates.append(Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"))
    elif platform.system() == "Windows":
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_name)
            if not base:
                continue
            candidates.append(Path(base) / "LibreOffice" / "program" / "soffice.exe")

    for candidate in candidates:
        if candidate.exists():
            return candidate

    for executable in ("soffice", "libreoffice"):
        found = shutil.which(executable)
        if found:
            return Path(found)
    return None


def _get_temp_docx_path(original_path: Path) -> Path:
    temp_dir = Path(tempfile.gettempdir()) / "word_translator_temp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    return temp_dir / f"{original_path.stem}_{uuid.uuid4().hex[:8]}.docx"


def _discard_partial_output(output_path: Path | None) -> None:
    """删掉本次转换尝试写下的半成品 .docx。

    转换器都是「先落盘、后校验」：校验不过（产物不是有效 docx）或者落盘之后抛了
    异常，那份文件没有任何人会回收——调用方拿到的是异常，不是路径，它既不会被
    后续任务读到，也不在任务结束时的临时文件清理清单上，只会在系统临时目录里
    一直占着与原文同量级的磁盘。和 xls_converter._discard_partial_output 同形。
    """
    if output_path is None:
        return
    try:
        Path(output_path).unlink(missing_ok=True)
    except OSError as exc:
        # 清理失败不该盖住真正的转换异常，记一笔就够了。
        logger.debug(f"清理半成品 .docx 失败（{output_path}）：{exc}")


def _run_command(command: list[str], *, timeout: int) -> None:
    run_kwargs: dict[str, object] = {
        "capture_output": True,
        "check": False,
        "text": True,
        "timeout": timeout,
    }
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if create_no_window:
        run_kwargs["creationflags"] = create_no_window
    result = subprocess.run(command, **run_kwargs)  # type: ignore[call-overload]
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise WordConversionError(detail or f"命令返回码 {result.returncode}")


def _validate_docx(path: Path) -> None:
    if not path.exists() or path.stat().st_size <= 0:
        raise WordConversionError("转换结果为空。")
    from docx import Document  # 用到时再加载（工作包 1.9）

    try:
        Document(str(path))
    except Exception as exc:
        raise WordConversionError(f"转换结果不是有效 .docx：{exc}") from exc
