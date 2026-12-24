"""Lightweight diagnostic archives for failed translation tasks."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import zipfile
from dataclasses import asdict, is_dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from loguru import logger

from config import APP_DATA_DIR, APP_VERSION
from core.output_dir_names import is_generated_output_dir_name

DIAGNOSTICS_DIR = APP_DATA_DIR / "diagnostics"
DIAGNOSTIC_RECORDS_DIR = DIAGNOSTICS_DIR / "records"

_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret|password"
    r"|authorization|credential|x[_-]?management[_-]?key|management[_-]?key|oauth"
    r"|sub_account_(?:id|label|email)|account_email)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_JSON_SECRET_RE = re.compile(
    r'("(?:[^"]*(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret'
    r'|password|authorization|x[_-]?management[_-]?key|management[_-]?key|credential'
    r'|sub_account_(?:id|label|email)))"\s*:\s*")[^"]*(")',
    re.IGNORECASE,
)
_ASSIGNMENT_SECRET_RE = re.compile(
    r"((?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret[_-]?key|secret"
    r"|password|x[_-]?management[_-]?key|management[_-]?key)\s*[=:]\s*)[^\s,;\"']+",
    re.IGNORECASE,
)
_URL_SECRET_RE = re.compile(
    r"([?&](?:api[_-]?key|key|access_token|refresh_token|id_token|token|secret|password"
    r"|x-management-key|management_key)=)[^&\s]+",
    re.IGNORECASE,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_SUBSCRIPTION_AUTH_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|/)?[^\s'\"<>]*subscription-auth(?:[\\/][^\s'\"<>]*)?",
    re.IGNORECASE,
)
_SOURCE_EXCERPT_LIMIT = 220
_APP_LOG_TAIL_CHARS = 160_000
_DIAGNOSTIC_MAX_RECORDS = 80
_DIAGNOSTIC_MAX_TOTAL_BYTES = 256 * 1024 * 1024
# PDF 输出包里清单和报告的文件名是固定的，不含任何用户信息；诊断摘要只记这两个名字，
# 不记它们所在的目录（诊断记录承诺不含绝对路径，见 _is_current_safe_manifest）。
_PDF_MANIFEST_FILENAME = "pdf_translation_manifest.json"
_PDF_REPORT_FILENAME = "pdf_translation_report.md"
# 从 PDF 清单里抄进诊断摘要的页级统计。清单是权威口径：同样这几个数，逐文件结果只
# 记得下每份文件自己的，清单里还有整任务的页数和降速/重试次数。
_PDF_SUMMARY_MANIFEST_KEYS = (
    "status",
    "file_count",
    "total_page_count",
    "generated_page_count",
    "generated_pdf_count",
    "placeholder_page_count",
    "emergency_ratio_normalized_count",
    "retry_count",
    "rate_limit_reduction_count",
    "partial_artifacts_available",
)
# 必须与 core/word_task_runner.py 里 _WordRecoveryPool 写进运行日志的原文同步。
_WORD_RUNTIME_EVENT_MARKERS = (
    "正在单独重译",
    "重译成功",
    "重译未成功",
    "正在复查译文意思",
    "复查通过",
    "复查未通过",
    "保留原文，需复核",
)


def archive_task_diagnostics(
    *,
    surface: str,
    phase: str,
    task_id: str,
    settings: Any,
    selected_files: list[Any],
    logs: list[dict[str, Any]],
    done: Any | None = None,
    error_message: str = "",
    source_root: str | Path | None = None,
    status: str = "",
    progress: Any | None = None,
    task_artifacts: dict[str, Any] | None = None,
    safe_error_code: str | None = None,
) -> Path:
    """Persist a strictly anonymous support record.

    Diagnostics deliberately do not contain document names, paths, cell or
    paragraph locations, source/target content, prompts, model responses, API
    keys, or a copied ``app.log``.  User-facing reports remain the only local
    files that may retain document-specific positioning information.

    ``safe_error_code``, when given, is trusted as an already-bounded caller
    identifier (e.g. the update checker's own ``diagnostic_code``) and used
    as-is instead of being re-derived from ``error_message`` — running it
    back through ``_safe_error_code``'s coarse keyword buckets would collapse
    a specific code like ``checksum_invalid`` into the generic
    ``task_failed``, throwing away the one detail a support triage needs.
    """
    del source_root
    record_dir = _unique_record_dir(surface=surface, task_id=task_id)
    (record_dir / "environment").mkdir(parents=True, exist_ok=True)

    done_payload = _json_safe(done)
    file_results = list(done_payload.get("file_results") or []) if isinstance(done_payload, dict) else []
    quality_issues = list(done_payload.get("issues") or []) if isinstance(done_payload, dict) else []
    failure_count = sum(1 for item in file_results if not bool(item.get("success")))
    metrics = {
        "file_count": len(selected_files),
        "failed_file_count": failure_count,
        "quality_issue_count": len(quality_issues),
        "runtime_log_count": len(logs),
        "progress_event_count": 1 if progress is not None else 0,
        "log_levels": _count_log_levels(logs),
    }
    surface_key = _safe_category(surface, fallback="task")
    content_categories = [
        "runtime",
        "task_type_and_stage",
        "anonymous_counts",
        "redacted_connection_summary",
    ]
    pdf_summary: dict[str, Any] = {}
    if surface_key == "pdf":
        # PDF 的输出目录、清单/报告、页级统计单独记一份：中止和失败的任务在归档
        # 时没有别的页级明细，只有清单里这几个数是「跑到第几页、几页是占位」的
        # 唯一答案。只摘要文件名和计数，不复制 PDF/PNG。
        artifacts = dict(task_artifacts or {})
        if isinstance(done_payload, dict):
            # 终态消息（DoneMsg / StoppedMsg / ErrorMsg）本来就带着这两个路径，调用
            # 方不必再单独转交一份；显式传入的 task_artifacts 优先。
            for key in ("manifest_path", "report_path"):
                if not artifacts.get(key) and done_payload.get(key):
                    artifacts[key] = str(done_payload[key])
        pdf_summary = _build_pdf_diagnostic_summary(
            output_dir=str(done_payload.get("output_dir") or "") if isinstance(done_payload, dict) else "",
            file_results=file_results,
            quality_issues=quality_issues,
            artifacts=artifacts,
        )
        content_categories.append("pdf_output_summary")
    manifest = {
        "record_id": record_dir.name,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "surface": surface_key,
        "phase": _safe_category(phase, fallback="unknown"),
        "anonymous_locator": _anonymous_locator(task_id),
        "status": _safe_category(status, fallback="unknown"),
        "error_code": (
            _safe_category(safe_error_code, fallback="task_failed")
            if safe_error_code is not None
            else _safe_error_code(error_message)
        ),
        **metrics,
        "content_categories": content_categories,
    }
    if pdf_summary:
        # 摘要里的 ``status``/``file_count`` 是 PDF 输出包的口径，和诊断记录自己的
        # 任务状态、扫描文件数不是一回事。嵌套一层，免得后者被前者顶掉。
        manifest["pdf_summary"] = pdf_summary

    _write_json(record_dir / "manifest.json", manifest)
    _write_json(record_dir / "metrics.json", metrics)
    if pdf_summary:
        _write_json(record_dir / "pdf_summary.json", pdf_summary)
    _write_json(
        record_dir / "environment" / "runtime.json",
        {
            **_build_runtime_payload(),
            "connection_summary": _connection_summary(settings),
        },
    )

    prune_diagnostic_records()

    return record_dir


def list_diagnostic_records() -> list[dict[str, Any]]:
    """Return archived diagnostic records, newest first."""
    records: list[dict[str, Any]] = []
    if not DIAGNOSTIC_RECORDS_DIR.exists():
        return records

    for manifest_path in DIAGNOSTIC_RECORDS_DIR.glob("*/manifest.json"):
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug(f"读取诊断记录清单失败，已忽略：{exc!r}")
            continue
        if not _is_current_safe_manifest(payload):
            # A prior format may contain document-specific locations.  Keep
            # it on disk until the user explicitly clears diagnostics, but
            # never surface or export it through the current application.
            continue
        payload["record_dir"] = str(manifest_path.parent)
        payload["size_bytes"] = estimate_record_size(manifest_path.parent)
        records.append(payload)

    records.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return records


def public_diagnostic_records() -> list[dict[str, Any]]:
    """Return diagnostic summaries that are safe to render or expose over API."""
    allowed = {
        "record_id",
        "created_at",
        "surface",
        "phase",
        "anonymous_locator",
        "status",
        "error_code",
        "file_count",
        "failed_file_count",
        "quality_issue_count",
        "runtime_log_count",
        "size_bytes",
        "content_categories",
    }
    return [
        {key: value for key, value in record.items() if key in allowed}
        for record in list_diagnostic_records()
    ]


def diagnostic_overview() -> dict[str, Any]:
    records = list_diagnostic_records()
    return {
        "count": len(records),
        "total_size_bytes": sum(int(item.get("size_bytes") or 0) for item in records),
        "max_records": _DIAGNOSTIC_MAX_RECORDS,
        "max_total_bytes": _DIAGNOSTIC_MAX_TOTAL_BYTES,
        "content_categories": [
            "runtime",
            "task_type_and_stage",
            "anonymous_counts",
            "redacted_connection_summary",
        ],
    }


def find_diagnostic_record(record_id: str) -> dict[str, Any] | None:
    return next(
        (item for item in list_diagnostic_records() if item.get("record_id") == record_id),
        None,
    )


def delete_diagnostic_record(record_id: str) -> bool:
    record = find_diagnostic_record(record_id)
    if record is None:
        return False
    record_dir = Path(str(record.get("record_dir") or ""))
    if not _is_record_directory(record_dir):
        return False
    shutil.rmtree(record_dir, ignore_errors=False)
    return True


def clear_diagnostic_records() -> int:
    removed = 0
    if not DIAGNOSTIC_RECORDS_DIR.exists():
        return removed
    for candidate in DIAGNOSTIC_RECORDS_DIR.iterdir():
        if not candidate.is_dir() or not _is_record_directory(candidate):
            continue
        shutil.rmtree(candidate, ignore_errors=False)
        removed += 1
    return removed


def _is_current_safe_manifest(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    required = {"record_id", "anonymous_locator", "content_categories"}
    # ``pdf_manifest_path``/``pdf_report_path`` 只存固定文件名，可以留在当前格式里；
    # ``output_dir`` 那种整条路径仍然禁止——那是旧诊断格式，读出来会泄露用户路径。
    forbidden = {
        "source_root",
        "output_dir",
        "error_message",
        "task_id",
        "manifest_path",
        "report_path",
    }
    return required.issubset(payload) and not any(key in payload for key in forbidden)


def record_system_diagnostic(*, phase: str, error_code: str) -> Path:
    """Record a non-task failure such as a release check without raw details.

    Replaces its own previous record for the same ``phase`` instead of
    stacking a fresh one every time.  Without this, an offline machine that
    fails the same background update check on every launch fills the entire
    80-slot diagnostics history with copies of one failure and evicts every
    real task record before the user ever gets to export one.
    """
    _discard_system_diagnostics(phase=phase)
    return archive_task_diagnostics(
        surface="system",
        phase=phase,
        task_id=f"system-{phase}",
        settings={},
        selected_files=[],
        logs=[],
        status="error",
        error_message=error_code,
        safe_error_code=error_code,
    )


def _discard_system_diagnostics(*, phase: str) -> None:
    """Remove this phase's existing system diagnostic before a new one lands."""
    safe_phase = _safe_category(phase, fallback="unknown")
    for record in list_diagnostic_records():
        if record.get("surface") != "system" or record.get("phase") != safe_phase:
            continue
        record_dir = Path(str(record.get("record_dir") or ""))
        if _is_record_directory(record_dir):
            shutil.rmtree(record_dir, ignore_errors=True)


def prune_diagnostic_records(
    *,
    max_records: int = _DIAGNOSTIC_MAX_RECORDS,
    max_total_bytes: int = _DIAGNOSTIC_MAX_TOTAL_BYTES,
) -> None:
    """Keep diagnostic history bounded while preserving the newest record."""
    records = list_diagnostic_records()
    kept_size = 0
    for index, record in enumerate(records):
        record_dir = Path(str(record.get("record_dir") or ""))
        size = int(record.get("size_bytes") or 0)
        keep_by_count = index < max_records
        keep_by_size = kept_size + size <= max_total_bytes
        if index == 0 or (keep_by_count and keep_by_size):
            kept_size += size
            continue
        if record_dir.exists():
            shutil.rmtree(record_dir, ignore_errors=True)


def build_diagnostic_zip_bytes(record_dir: str | Path) -> tuple[bytes, str]:
    """Build one diagnostic record zip in memory."""
    root = Path(record_dir)
    if not root.exists():
        raise FileNotFoundError(f"诊断归档不存在：{root}")
    filename = f"{root.name}.zip"
    return _zip_directory(root, prefix=root.name), filename


def build_diagnostics_history_zip_bytes() -> tuple[bytes, str, int]:
    """Build a single zip containing all persisted diagnostic records."""
    records = list_diagnostic_records()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"xl_translator_diagnostics_history_{timestamp}.zip"
    buffer = BytesIO()

    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        summary_rows = []
        for record in records:
            record_dir = Path(str(record.get("record_dir") or ""))
            if not record_dir.exists():
                continue
            summary_rows.append(
                {
                    "record_id": record.get("record_id", record_dir.name),
                    "created_at": record.get("created_at", ""),
                    "surface": record.get("surface", ""),
                    "phase": record.get("phase", ""),
                    "failed_file_count": record.get("failed_file_count", 0),
                    "quality_issue_count": record.get("quality_issue_count", 0),
                    "size_bytes": record.get("size_bytes", 0),
                }
            )
            _add_directory_to_zip(zf, record_dir, Path("records") / record_dir.name)

        # 组件一键安装失败的原因（core.install_failures 写的，已脱敏）。
        install_failures = DIAGNOSTICS_DIR / "component_install_failures.json"
        if install_failures.is_file():
            zf.write(install_failures, install_failures.name)

        zf.writestr(
            "history_summary.csv",
            _csv_text(
                summary_rows,
                [
                    "record_id",
                    "created_at",
                    "surface",
                    "phase",
                    "failed_file_count",
                    "quality_issue_count",
                    "size_bytes",
                ],
            ),
        )

    return buffer.getvalue(), filename, len(records)


def estimate_record_size(record_dir: str | Path) -> int:
    """Return the total size of files under a diagnostic record directory."""
    root = Path(record_dir)
    if not root.exists():
        return 0
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _unique_record_dir(*, surface: str, task_id: str) -> Path:
    DIAGNOSTIC_RECORDS_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_surface = _safe_filename(surface or "task")
    base = f"{timestamp}_{safe_surface}_{_anonymous_locator(task_id)}"
    candidate = DIAGNOSTIC_RECORDS_DIR / base
    suffix = 2
    while candidate.exists():
        candidate = DIAGNOSTIC_RECORDS_DIR / f"{base}_{suffix}"
        suffix += 1
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def _safe_filename(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "").strip())
    return cleaned.strip("._")[:80] or "diagnostic"


def _safe_category(value: object, *, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip().lower())
    return cleaned.strip("_")[:48] or fallback


def _anonymous_locator(task_id: object) -> str:
    raw = str(task_id or "").encode("utf-8", errors="ignore")
    return hashlib.sha256(raw).hexdigest()[:16]


def _safe_error_code(message: object) -> str:
    """Persist a bounded category instead of an exception or provider response."""
    raw = str(message or "").strip().lower()
    if not raw:
        return "none"
    if "429" in raw or "rate" in raw:
        return "rate_limited"
    if "timeout" in raw or "timed out" in raw:
        return "timeout"
    if "auth" in raw or "401" in raw or "403" in raw:
        return "authentication"
    if "network" in raw or "connect" in raw:
        return "network"
    if "schema" in raw or "json" in raw:
        return "data_validation"
    return "task_failed"


def _count_log_levels(logs: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for log in logs:
        level = _safe_category(log.get("level") if isinstance(log, dict) else "", fallback="info")
        counts[level] = counts.get(level, 0) + 1
    return counts


def _connection_summary(settings: Any) -> list[dict[str, str]]:
    """Keep provider role labels, never model names, endpoints, or credentials."""
    result: list[dict[str, str]] = []
    roles = (
        ("translation", getattr(settings, "engine", None)),
        ("cleaner", getattr(settings, "cleaner_model_role", None)),
        ("image", getattr(settings, "image_model_role", None)),
        ("pdf_review", getattr(settings, "pdf_review_model_role", None)),
        ("light_review", getattr(settings, "light_review_model_role", None)),
    )
    for role, value in roles:
        if value is None:
            continue
        mode = _safe_category(getattr(value, "mode", "cloud"), fallback="unknown")
        if mode == "subscription":
            connections = list(getattr(value, "connections", None) or ())
            primary = connections[0] if connections else None
            raw_provider = getattr(primary, "sub_provider", "") or getattr(primary, "provider", "")
        else:
            raw_provider = getattr(value, "cloud_provider", "")
        result.append(
            {
                "role": role,
                "mode": mode,
                "provider": _safe_category(
                    raw_provider,
                    fallback="unknown",
                ),
            }
        )
    return result


def _is_record_directory(path: Path) -> bool:
    try:
        return path.resolve().parent == DIAGNOSTIC_RECORDS_DIR.resolve()
    except OSError:
        return False


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value):
        return _json_safe(asdict(value))
    if hasattr(value, "model_dump"):
        try:
            return _json_safe(value.model_dump(mode="json"))
        except TypeError:
            return _json_safe(value.model_dump())
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if _SECRET_KEY_RE.search(str(key)):
                result[key] = "***" if item else ""
            else:
                result[key] = _redact(item)
        return result
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        text = _BEARER_RE.sub(r"\1***", value)
        text = _JSON_SECRET_RE.sub(r"\1***\2", text)
        text = _ASSIGNMENT_SECRET_RE.sub(r"\1***", text)
        text = _URL_SECRET_RE.sub(r"\1***", text)
        text = _JWT_RE.sub("***", text)
        return _SUBSCRIPTION_AUTH_PATH_RE.sub("[redacted:subscription-auth]", text)
    return value


def _pdf_diagnostic_filename(path: str, default: str) -> str:
    """Only the fixed file name of a package file, never the folder around it.

    清单和报告的名字是程序写死的 ``pdf_translation_manifest.json`` /
    ``pdf_translation_report.md``；调用方传进来的却是整条绝对路径。诊断记录承诺
    不含用户文件路径（D8C-05），所以这里只留文件名，还能顺手核对一下确实是这两份。
    """
    name = Path(str(path or "")).name
    return name if name == default else ""


def _pdf_output_summary(output_dir: str) -> dict[str, Any]:
    """What can be recorded about the delivery folder without naming where it is."""
    if not output_dir:
        return {"output_dir_present": False}
    # 目录名是「源文件夹名_翻译输出_时间戳」，源文件夹名可能带客户名，所以只记
    # 「有没有」「是不是本程序建的」，不记号名、更不记整条路径。
    return {
        "output_dir_present": True,
        "output_dir_is_app_managed": is_generated_output_dir_name(Path(output_dir).name),
    }


def _build_pdf_diagnostic_summary(
    *,
    output_dir: str,
    file_results: list[dict[str, Any]],
    quality_issues: list[dict[str, Any]],
    artifacts: dict[str, Any],
) -> dict[str, Any]:
    """PDF-only counts and package references for the diagnostic manifest.

    只写摘要：清单/报告记文件名，输出目录只记「有没有、是不是本程序建的」，
    页级统计优先用清单里的整任务口径，清单读不到就按逐文件结果加总。不复制
    源 PDF、译文 PDF 或任何页图。
    """
    manifest_name = _pdf_diagnostic_filename(
        str(artifacts.get("manifest_path") or ""), _PDF_MANIFEST_FILENAME
    )
    report_name = _pdf_diagnostic_filename(
        str(artifacts.get("report_path") or ""), _PDF_REPORT_FILENAME
    )
    package_manifest: dict[str, Any] = {}
    raw_manifest = str(artifacts.get("manifest_path") or "")
    if raw_manifest and Path(raw_manifest).is_file():
        try:
            loaded = json.loads(Path(raw_manifest).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a broken package manifest is just "no summary".
            loaded = {}
        if isinstance(loaded, dict):
            package_manifest = loaded

    summary: dict[str, Any] = {
        **_pdf_output_summary(output_dir),
        "pdf_manifest_path": manifest_name,
        "pdf_report_path": report_name,
        "generated_pdf_count": sum(1 for item in file_results if item.get("success")),
        "placeholder_page_count": sum(
            int(item.get("placeholder_page_count") or 0) for item in file_results
        ),
        "emergency_ratio_normalized_count": sum(
            int(item.get("emergency_ratio_normalized_count") or 0)
            for item in file_results
        ),
        "quality_issue_count": len(quality_issues),
    }
    for key in _PDF_SUMMARY_MANIFEST_KEYS:
        if key in package_manifest:
            summary[key] = package_manifest[key]
    return _redact(summary)


def _build_runtime_payload() -> dict[str, Any]:
    return {
        "app_version": APP_VERSION,
        "platform": _runtime_platform_label(),
        "python_version": platform.python_version(),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }


def _runtime_platform_label() -> str:
    if os.name == "nt":
        get_windows_version = getattr(sys, "getwindowsversion", None)
        if get_windows_version is None:
            return "Windows"
        version = get_windows_version()
        return f"Windows-{version.major}.{version.minor}.{version.build}"
    return platform.platform()


def _build_summary(
    manifest: dict[str, Any],
    file_results: list[dict[str, Any]],
    quality_issues: list[dict[str, Any]],
) -> str:
    surface_label = {
        "excel": "Excel",
        "word": "Word",
        "pdf": "PDF",
    }.get(str(manifest.get("surface") or ""), "任务")
    lines = [
        f"# {surface_label} 翻译诊断摘要",
        "",
        f"- 归档时间：{manifest.get('created_at', '')}",
        f"- 任务 ID：{manifest.get('task_id', '')}",
        f"- 阶段：{manifest.get('phase', '')}",
        f"- 源路径：{manifest.get('source_root', '')}",
        f"- 输出目录：{manifest.get('output_dir', '')}",
        f"- 文件数：{manifest.get('file_count', 0)}",
        f"- 失败文件数：{manifest.get('failed_file_count', 0)}",
        f"- 质量/API 提示数：{manifest.get('quality_issue_count', 0)}",
    ]
    if manifest.get("error_message"):
        lines.append(f"- 最近错误：{manifest['error_message']}")
    lines.extend(["", "## 失败文件", ""])
    failed = [item for item in file_results if not item.get("success")]
    if failed:
        for item in failed:
            lines.append(f"- {item.get('name') or item.get('file') or '未知文件'}：{item.get('error') or ''}")
    else:
        lines.append("无失败文件。")
    lines.extend(["", "## 质量/API 提示", ""])
    if quality_issues:
        for issue in quality_issues:
            message = issue.get("message") or issue.get("problem") or "未记录"
            lines.append(f"- {message}")
    else:
        lines.append("无质量/API 提示。")
    lines.append("")
    return "\n".join(str(_redact(line)) for line in lines)


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(_redact(_json_safe(payload)), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _csv_text(rows: list[dict[str, Any]], fieldnames: list[str]) -> str:
    buffer = BytesIO()
    text_buffer = _TextBuffer(buffer)
    writer = csv.DictWriter(text_buffer, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: _redact(_json_safe(row.get(key, ""))) for key in fieldnames})
    return buffer.getvalue().decode("utf-8")


class _TextBuffer:
    """Small text adapter over BytesIO for csv.DictWriter."""

    def __init__(self, buffer: BytesIO):
        self._buffer = buffer

    def write(self, text: str) -> int:
        data = text.encode("utf-8")
        self._buffer.write(data)
        return len(text)


def _source_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:16]


def _zip_directory(root: Path, *, prefix: str) -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        _add_directory_to_zip(zf, root, Path(prefix))
    return buffer.getvalue()


def _add_directory_to_zip(zf: zipfile.ZipFile, root: Path, prefix: Path) -> None:
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if "subscription-auth" in path.parts:
            continue
        zf.write(path, prefix / path.relative_to(root))
