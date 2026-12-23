"""Maintenance operations bounded to the current Translator data directory."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from config import APP_DATA_DIR, KEYS_PATH, LOG_PATH, SETTINGS_PATH
from core import diagnostics, feedback, parse_cache, process_artifacts, process_cleanup, review_quiz, tm_manager
from core.review_edit import cleanup as review_cleanup
from core.engine_client import SPAWN_LOG_NAME
from core.engine_file import engine_file_path
from core.review_edit.cleanup import _unlink
from core.subscription_auth_store import (
    clear_subscription_auth_dir,
    count_subscription_auth_files,
    subscription_auth_dir,
)
from core.task_history import TASK_HISTORY_RECOVERY_SCOPE, TaskHistoryStore, default_history_path
from core.task_history_archive import archive_files
from core.task_logger import clear_log_files
import settings as settings_module
from settings import (
    KEYS_RECOVERY_SCOPE,
    SETTINGS_RECOVERY_SCOPE,
    TM_RECOVERY_SCOPE,
    AppSettings,
    clear_recovery_record,
    get_settings_schema_status,
    read_recovery_record,
    recover_settings_file_if_needed,
    save_settings,
)


API_HEALTH_STATE_PATH = APP_DATA_DIR / "api_health_state.json"
_TASK_HISTORY_LIMIT = 200
_LOG_FILE_LIMIT = 5
_LOG_FILE_SIZE_LIMIT = 5 * 1024 * 1024


class MaintenanceError(RuntimeError):
    """A requested destructive maintenance operation cannot safely proceed."""


@dataclass(frozen=True)
class MaintenanceResult:
    category: str
    removed_count: int
    outputs_affected: bool = False
    restart_required: bool = False
    left_count: int = 0  # 完整重置：被占用、没删掉的文件

    def as_dict(self) -> dict[str, object]:
        return {
            "category": self.category,
            "removed_count": self.removed_count,
            "outputs_affected": self.outputs_affected,
            "restart_required": self.restart_required,
            **({"left_count": self.left_count} if self.left_count else {}),
        }


def data_overview(*, active_task_count: int = 0) -> dict[str, Any]:
    """Describe owned local data without exposing credentials or external paths."""
    categories = [
        _category("settings", "设置", [SETTINGS_PATH], clearable=True),
        _category("keys", "API 密钥", [KEYS_PATH, subscription_auth_dir()], clearable=True),
        _category("tm", "记忆库", _tm_paths(), clearable=True),
        _category("task_history", "任务记录", [default_history_path(), *archive_files(default_history_path())], clearable=True),
        _category("logs", "运行日志", _log_paths(), clearable=True),
        _category("diagnostics", "诊断记录", [diagnostics.DIAGNOSTICS_DIR], clearable=True),
    ]
    categories[0]["schema"] = get_settings_schema_status()
    categories[1]["key_count"] = _key_count()
    categories[1]["subscription_auth_count"] = count_subscription_auth_files()
    categories[2]["entry_count"] = _tm_entry_count()
    categories[2]["schema"] = tm_manager.get_schema_status()
    categories[3]["retention_limit"] = _TASK_HISTORY_LIMIT
    categories[4]["retention"] = {
        "max_files": _LOG_FILE_LIMIT,
        "max_file_bytes": _LOG_FILE_SIZE_LIMIT,
    }
    categories[5]["retention"] = diagnostics.diagnostic_overview()
    review = review_cleanup.usage()
    categories.insert(4, {
        **_category("review_data", "复核数据", [], clearable=True),
        "count": review.tasks, "size_bytes": review.size_bytes, "kept_versions": review.kept_versions,
    })
    return {
        "app_data_dir": str(APP_DATA_DIR),
        "categories": categories,
        # 任务过程文件（logs/process）的两类保留上限和当前占用，上限可在维护页调整。
        "process_retention": process_artifacts.retention_overview(),
        # 共用解析缓存（cache/parse-v1 与旧 cache/cad-dxf-v1）的占用与配额概览；
        # 顶层独立暴露（与 process_retention 同例），避免在设置页独立 UI PR 落地前渲染出未配文案的清理行。
        "parse_cache": _parse_cache_overview(),
        "active_task_count": max(0, int(active_task_count)),
        "activity_guarded_categories": [
            "keys",
            "tm",
            "task_history",
            "logs",
            "diagnostics",
            "review_data",
            "parse_cache",
            "reset_full",
        ],
        "outputs_protected": True,
    }


def data_health() -> dict[str, Any]:
    """Report how the local data files were opened, and repair them if needed.

    Reading this is what guarantees the three reported states are true rather
    than guessed: it inspects first, then runs the same idempotent open path
    the rest of the app uses, so a settings file or memory database that would
    otherwise block every write is fixed the moment the UI asks about it.

    Two states are worth a banner.  ``recreated`` is where the user lost the
    contents of a file and needs to be told where the backup is.
    ``unreadable`` is where the file is still there but the app cannot open
    it — nothing was destroyed, and nothing can be saved either, so saying
    "current" would leave the user watching every write fail with a healthy
    looking page in front of them.  ``adopted`` and ``upgraded`` kept
    everything and need no attention.
    """
    settings_before = get_settings_schema_status()
    tm_before = tm_manager.get_schema_status()

    # Inspect before repairing: the TM upgrade lands immediately, so asking
    # afterwards would only ever answer "current".
    try:
        recover_settings_file_if_needed()
    except Exception as exc:  # noqa: BLE001 - health must not fail on settings trouble
        logger.warning(f"设置文件自检失败：{exc}")
    try:
        tm_manager.init_db()
    except Exception as exc:  # noqa: BLE001 - health must not fail on TM trouble
        logger.warning(f"翻译记忆库自检失败：{exc}")

    history_status = TaskHistoryStore().health_status()
    record = read_recovery_record()
    return {
        "task_history": (
            {**history_status, "backup_path": ""}
            if history_status["state"] == "unreadable"
            else _health_entry(
                history_status,
                record.get(TASK_HISTORY_RECOVERY_SCOPE),
                kept_state="__history_never_kept__",
                after=history_status,
            )
        ),
        "settings": _health_entry(
            settings_before,
            record.get(SETTINGS_RECOVERY_SCOPE),
            kept_state="adopted",
            after=get_settings_schema_status(),
        ),
        "tm": _health_entry(
            tm_before,
            record.get(TM_RECOVERY_SCOPE),
            kept_state="upgraded",
            after=tm_manager.get_schema_status(),
        ),
        # keys.json 没有 settings/tm 那种「启动时主动自检」的环节——它只在保存
        # 或删除一把 Key 时惰性自愈（settings.py::_load_keys_unlocked），所以
        # 这里不重新检查一次文件状态，只是把已经发生过的恢复事件（如果有）翻
        # 出来给用户看。没有事件时退化成「current」，不存在 unreadable 分支：
        # 读不出来的 keys.json 在写入路径上是直接拒绝，不会落到这条自愈分支。
        "keys": _health_entry(
            {"current_version": 1, "state": "current"},
            record.get(KEYS_RECOVERY_SCOPE),
            kept_state="__keys_never_kept__",
            after={"state": "current"},
        ),
    }


def dismiss_recovery_notice(scopes: list[str] | None = None) -> dict[str, Any]:
    """Clear the recovery notice after the user acknowledges it.

    scopes 由前端传入「横幅上真正展示过的作用域」；None 维持整份清除的旧语义。
    """
    return {"cleared": clear_recovery_record(scopes)}


def _health_entry(
    status: dict[str, object],
    event: object,
    *,
    kept_state: str,
    after: dict[str, object],
) -> dict[str, Any]:
    current_version = status.get("current_version")
    if isinstance(event, dict):
        return {
            "state": "recreated",
            "stored_version": event.get("stored_version"),
            "current_version": current_version,
            "backup_path": str(event.get("backup_path") or ""),
        }
    # Read the state *after* the repair attempt for this one: a file that is
    # still unreadable is the case where the repair could not run, and it is
    # the only remaining state the user has to be told about.
    if str(after.get("state") or "") == "unreadable":
        return {
            "state": "unreadable",
            "stored_version": after.get("stored_version"),
            "current_version": current_version,
            "backup_path": "",
        }
    state = str(status.get("state") or "")
    return {
        "state": kept_state if state == kept_state else "current",
        "stored_version": status.get("stored_version"),
        "current_version": current_version,
        "backup_path": "",
    }


def reset_settings() -> MaintenanceResult:
    """Replace settings only, leaving keys and TM untouched."""
    save_settings(AppSettings(), replace_incompatible=True)
    return MaintenanceResult(category="settings", removed_count=1)


def clear_keys() -> MaintenanceResult:
    from settings import delete_all_keys

    removed_keys = delete_all_keys()
    removed_sub_auth = clear_subscription_auth_dir()
    return MaintenanceResult(category="keys", removed_count=removed_keys + removed_sub_auth)


def clear_task_history(history: TaskHistoryStore | None = None) -> MaintenanceResult:
    removed = (history or TaskHistoryStore()).clear()
    return MaintenanceResult(category="task_history", removed_count=removed)


def clear_logs() -> MaintenanceResult:
    return MaintenanceResult(category="logs", removed_count=clear_log_files())


def clear_diagnostics() -> MaintenanceResult:
    return MaintenanceResult(category="diagnostics", removed_count=diagnostics.clear_diagnostic_records())


def clear_parse_cache() -> MaintenanceResult:
    """Clear L2 parse cache (including legacy cad-dxf-v1) and L1 process parse caches."""
    return MaintenanceResult(
        category="parse_cache",
        removed_count=parse_cache.clear_all_parse_caches(),
    )


def delete_diagnostic(record_id: str) -> MaintenanceResult:
    if not diagnostics.delete_diagnostic_record(record_id):
        raise MaintenanceError("找不到这条诊断记录，可能已被清除。")
    return MaintenanceResult(category="diagnostics", removed_count=1)


def clear_tm(*, lang_pair: str | None = None) -> MaintenanceResult:
    try:
        tm_manager.init_db()
    except tm_manager.TmSchemaError:
        # A database that cannot be opened is exactly what this button is the
        # way out of, so clearing all of it deletes the file instead of
        # failing on it.  One language pair still needs a readable database —
        # there is no way to keep the rest of it otherwise.
        if lang_pair:
            raise
        tm_manager.discard_database()
        tm_manager.init_db()
        return MaintenanceResult(category="tm", removed_count=0)
    removed = tm_manager.clear_entries(lang_pair=lang_pair)
    return MaintenanceResult(category="tm", removed_count=removed)


def reset_all_local_data() -> MaintenanceResult:
    """Remove known current-baseline data, never sources or user output folders.

    A file that cannot be deleted (in use) is counted in ``left_count``; everything else still goes.
    """
    removed = left = 0
    try:
        clear_log_files()  # 先关掉自己开着的 app.log，Windows 上开着的文件删不掉
    except OSError as exc:
        logger.warning(f"完整重置：运行日志现在删不掉：{exc!r}")
    try:
        left += process_cleanup.remove_all()  # 放在前面：中途退出时标记已经放好，下次启动能接着删
    except OSError as exc:
        left += 1
        logger.warning(f"完整重置：任务过程文件夹读不了，没有清：{exc!r}")
    for path in _reset_paths():
        try:
            removed += _remove_owned_path(path)
        except (OSError, MaintenanceError) as exc:  # MaintenanceError：换成了指到外面的链接，不跟过去删
            remaining = max(1, _path_count(path))
            left += remaining
            logger.warning(f"完整重置：{path.name} 还剩 {remaining} 个文件删不掉：{exc!r}")
    parse_cache.clear_process_memory_caches()
    return MaintenanceResult(
        category="reset_full",
        removed_count=removed,
        restart_required=True,
        left_count=left,
    )


def _category(
    category_id: str,
    label: str,
    paths: list[Path],
    *,
    clearable: bool,
) -> dict[str, object]:
    return {
        "id": category_id,
        "label": label,
        "size_bytes": sum(_path_size(path) for path in paths),
        "count": sum(_path_count(path) for path in paths),
        "clearable": clearable,
        "contains_user_output": False,
    }


def _tm_paths() -> list[Path]:
    base = tm_manager.DB_PATH
    # Same sidecar list the TM itself backs up and removes: WAL mode leaves the
    # first two behind, rollback-journal mode (the fallback on a filesystem
    # that cannot do WAL) the third.  Missing one here would leave it behind
    # after a reset and under-report the size on the maintenance page.
    return [base, *tm_manager.db_sidecar_paths(base)]


def _log_paths() -> list[Path]:
    return [path for path in LOG_PATH.parent.glob(f"{LOG_PATH.name}*") if path.is_file()]


def _parse_cache_paths() -> list[Path]:
    # 晚读 settings.APP_DATA_DIR：与任务历史和旧缓存目录一致，测试只 patch settings.APP_DATA_DIR 时也能同步生效。
    return [
        parse_cache.default_parse_cache_root(),
        *parse_cache.registered_legacy_cache_dirs(),
    ]


def _parse_cache_overview() -> dict[str, Any]:
    legacy_dirs = parse_cache.registered_legacy_cache_dirs()
    info = _category(
        "parse_cache",
        "解析缓存",
        [parse_cache.default_parse_cache_root(), *legacy_dirs],
        clearable=True,
    )
    disk_overview = parse_cache.default_parse_cache().disk.overview()
    legacy_count = sum(_path_count(path) for path in legacy_dirs if path.exists())
    info["entry_count"] = int(disk_overview["entry_count"]) + legacy_count
    info["enabled"] = parse_cache.parse_cache_enabled()
    info["retention"] = {
        "total_max_bytes": disk_overview["total_max_bytes"],
        "tier_a": disk_overview["tier_a"],
        "tier_b": disk_overview["tier_b"],
    }
    return info


def _task_history_temp_paths() -> list[Path]:
    """任务历史落盘中途崩溃可能留下的临时文件。

    命名规则必须和 ``TaskHistoryStore._write_locked``（隐藏点前缀 + 随机 uuid +
    ``.tmp`` 后缀）保持一致——之前这里用的是 ``TASK_HISTORY_PATH.with_suffix(".tmp")``，
    算出来的路径和真正的临时文件名从不相同，「完整重置」因而从没真的清过它。

    路径本身也改走 ``default_history_path()``（同 ``TaskHistoryStore`` 的默认路径
    解析函数）而不是本模块曾经维护的 ``TASK_HISTORY_PATH`` 常量：那个常量在模块
    导入时就从 ``config.APP_DATA_DIR`` 定死，只在测试显式 patch 它本身时才会跟着
    变；而任务历史库自己是按 ``settings.APP_DATA_DIR`` 现读现算的——只 patch
    ``settings.APP_DATA_DIR``（常见测试写法）时两边会读到不同目录，「维护」清的
    和「历史库」写的对不上。
    """
    history_path = default_history_path()
    return list(history_path.parent.glob(f".{history_path.name}.*.tmp"))


#: 完整重置后有意留下的（相对数据目录）。数据目录里新加写入位置时，要么进 ``_reset_paths``，要么写到这里并说明理由，
#: 否则 tests/test_full_reset_leftovers.py 会失败。
KEPT_AFTER_RESET = {
    # 用户手写的规则，删了找不回来；确认框里写明会留下，可以在规则页删。
    "user_rules.json": "用户手写的「我的规则」",
    "user_rules.broken-*.json": "读不出来的旧规则，内容是用户写的",
    "user_rules_last_task.json": "规则页显示的命中次数，跟着规则留",
    "review-edits/*/previous/*": "更新译文前的旧版，证明不了是软件写的就可能有用户手改的内容",
    "plugins/*": "装好的组件和扩展，不含用户内容，重装要重新下载",
    "cache/extensions-index.json": "公开的扩展目录",
    "cache/extension-downloads/*": "下载好的扩展安装包",
    "run/engine.json": "正在运行的引擎的端口和口令，退出时自己删",
    "logs/process/.store.lock": "空的锁文件",
}


def _reset_paths() -> list[Path]:
    return [
        SETTINGS_PATH,
        SETTINGS_PATH.with_name(f".{SETTINGS_PATH.name}.lock"),
        KEYS_PATH,
        KEYS_PATH.with_name(f".{KEYS_PATH.name}.lock"),
        # 密钥的来源标记（哪些 Key 是从别人的配置导入来的）跟着密钥一起清，
        # 不然恢复出厂后还留着一份指向不存在密钥的标记。同样读得晚：测试会把
        # settings 模块的密钥路径指到临时目录。
        settings_module.key_origins_path(),
        # 保存或导入中途被打断时留下的临时文件和留底。
        *(path for kind in ("tmp", "rollback") for path in KEYS_PATH.parent.glob(f".*.json.*.{kind}")),
        # 订阅账号 OAuth 凭据目录跟着密钥与恢复出厂一起清理。读得晚，理由同上。
        subscription_auth_dir(),
        *_tm_paths(),
        default_history_path(),
        *archive_files(default_history_path()),
        *_task_history_temp_paths(),
        *_log_paths(),
        diagnostics.DIAGNOSTICS_DIR,
        # 启动自检模块已经删掉，现在没有任何代码再写这个文件；旧版本装过的机器上
        # 它还躺着，恢复出厂得连它一起清，所以这条留着。
        API_HEALTH_STATE_PATH,
        # 反馈页记住的邮箱，恢复出厂后不该再自动填上。读得晚，理由同上。
        feedback.saved_contact_path(),
        feedback.saved_contact_path().with_name(f".{feedback.saved_contact_path().name}.tmp"),
        # 各个模型的审校小测验结果。
        review_quiz._path(),
        review_quiz._path().with_suffix(".tmp"),
        # 命令行、MCP 自己启动引擎时的全部调试日志：有原文、文件名和路径，平时打开软件不会重写它。
        engine_file_path().with_name(SPAWN_LOG_NAME),
        # 很旧的版本从更旧的数据目录搬过来的日志和诊断包，现在没有代码再写。
        APP_DATA_DIR / "legacy_support",
        APP_DATA_DIR / "migration.json",
        # Read late: tests point the settings module at a temporary directory.
        settings_module.RECOVERY_PATH,
        settings_module.RECOVERY_PATH.with_name(
            f".{settings_module.RECOVERY_PATH.name}.lock"
        ),
        # 备份目录里躺着损坏文件的原文（settings/tm/keys，其中 keys 是明文
        # Key）。恢复出厂承诺「回到首次启动状态」，必须连它一起清。
        settings_module.BACKUPS_DIR,
        # 共用解析缓存（cache/parse-v1）及旧版 CAD 转换缓存（cache/cad-dxf-v1）里
        # 存有客户文件的解析/转换派生数据，完整重置必须一并清除。
        *_parse_cache_paths(),
    ]


def _remove_owned_path(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return False
    try:
        path.resolve().relative_to(APP_DATA_DIR.resolve())
    except (OSError, ValueError) as exc:
        raise MaintenanceError("为安全起见，清理仅删除本程序数据文件夹中的内容。") from exc
    if path.is_dir() and not path.is_symlink():
        errors: list[BaseException] = []
        shutil.rmtree(path, onerror=lambda _call, _path, info: errors.append(info[1]))  # 删不掉的跳过，其余照删
        if errors and path.exists():
            raise OSError(f"{len(errors)} 处删不掉：{errors[0]!r}") from errors[0]
    elif not _unlink(path):
        raise OSError(f"{path.name} 正被占用，或没有权限删")
    return True


def _path_size(path: Path) -> int:
    try:
        if path.is_file() or path.is_symlink():
            return path.stat().st_size
        if path.is_dir():
            return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
    except OSError:
        return 0
    return 0


def _path_count(path: Path) -> int:
    try:
        if path.is_file() or path.is_symlink():
            return 1
        if path.is_dir():
            return sum(1 for item in path.rglob("*") if item.is_file())
    except OSError:
        return 0
    return 0


def _key_count() -> int:
    try:
        from settings import load_keys

        return len(load_keys())
    except Exception:
        return 0


def _tm_entry_count() -> int:
    try:
        return tm_manager.count_entries()
    except Exception:
        return 0
