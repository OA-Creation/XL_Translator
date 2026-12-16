"""
任务日志模块。

每次翻译任务实例化一个 TaskLogger，通过 LoggerAdapter 注入 task_id。
关闭时所有方法立即返回，零开销。

日志文件：平台原生应用数据目录下的 app.log
轮转策略：RotatingFileHandler，5 MB / 文件，保留 4 个备份（加当前文件共 5 个）
"""
import logging
import logging.handlers
import re
from datetime import datetime
from pathlib import Path

import settings as app_settings
from core.language_registry import get_target_lang_display


# ── 日志路径：统一写入用户数据目录 app.log ───────────────────────────────
def task_log_path() -> Path:
    """Resolve app.log when a handler is installed, not at import time.

    Tests isolate app data by patching ``settings.APP_DATA_DIR``; a path bound
    at import would write, rotate and delete the real user's app.log.
    """
    return Path(app_settings.APP_DATA_DIR) / "app.log"

# ── 全局 logger（仅初始化一次）───────────────────────────────────────────
_LOGGER_NAME = "xl_translator.task"
_handler_installed = False
_installed_log_path: Path | None = None

# 路径要以盘符、UNC 或“前面不是词字符”的斜杠开头：否则 “（1/3）”“3/9 批”
# 这类进度计数会被整段当成路径吃掉，日志面板就只剩下 [path]。
#
# POSIX 根路径还要再多一道：斜杠后面必须再跟至少一段“目录/”，否则 “已完成 0 / 4 页”
# 里那个孤立的斜杠会被当成整条路径，界面上就出现「已完成 0 [path] 4 页」。代价是
# “/tmp” 这种单段根路径不再脱敏——它本身不含用户信息，比吃掉分隔符划算。
_ABSOLUTE_PATH_RE = re.compile(
    r"(?<![\w:])(?:"
    r"(?:[A-Za-z]:[\\/]|\\\\[^\s'\"<>]+[\\/])(?:[^\s'\"<>]+[\\/])*[^\s'\"<>]*"
    r"|/(?:[^\s'\"<>]+[\\/])+[^\s'\"<>]*"
    r")"
)
_URL_RE = re.compile(r"\b(?:https?|wss?)://[^\s'\"<>]+", re.IGNORECASE)
_API_SECRET_RE = re.compile(
    r"(?i)(?:bearer\s+|sk-[a-z0-9_-]{8,}|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}"
    r"|(?:api[_ -]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|x[_-]?management[_-]?key)\s*[:=]\s*)"
    r"[^\s,;\"']*"
    r"|(?:[A-Za-z]:[\\/]|/)?[^\s'\"<>]*subscription-auth(?:[\\/][^\s'\"<>]*)?"
)
_CONTENT_MARKER_RE = re.compile(
    r"(?i)(?:source(?:_text)?|target(?:_text)?|translation|translated|"
    r"prompt|response|content|text)\s*[:=]"
)
# 这句话是对用户的承诺，必须与日志实际内容一致。运行日志**故意**保留一小段原文摘录
# （word_batching 的重试/仲裁行），否则「哪一段出了问题」根本定位不了；所以这里不能再写
# 「正文未写入日志」那种一刀切的说法——承诺一旦对不上，用户就再也不会信任其它承诺。
CONTENT_WITHHELD_MESSAGE = (
    "任务事件已记录；日志仅保留用于排查问题的少量原文摘录，不写入完整正文、译文、提示词和模型响应。"
)


def redact_absolute_paths(message: str) -> str:
    """Hide filesystem paths while leaving provider URLs readable."""
    urls: list[str] = []

    def protect_url(match: re.Match[str]) -> str:
        urls.append(match.group(0))
        return f"__TRANSLATOR_URL_{len(urls) - 1}__"

    protected = _URL_RE.sub(protect_url, message)
    redacted = _ABSOLUTE_PATH_RE.sub("[path]", protected)
    for index, url in enumerate(urls):
        redacted = redacted.replace(f"__TRANSLATOR_URL_{index}__", url)
    return redacted


def sanitize_task_log_message(message: str) -> str:
    """Keep an operational event readable while dropping user/model payloads.

    Only the parts that can carry private data are removed — credentials,
    absolute paths, and lines that quote source/target text or model output.
    Phase names, file names, counts and timings survive, because a log panel
    that shows nothing but "已脱敏" tells the user nothing about progress.
    """
    sanitized = _API_SECRET_RE.sub("[redacted]", str(message or ""))
    sanitized = redact_absolute_paths(sanitized)
    sanitized = " ".join(sanitized.split())[:500]
    if _CONTENT_MARKER_RE.search(sanitized):
        return CONTENT_WITHHELD_MESSAGE
    return sanitized or "任务事件已记录。"


def setup_file_handler() -> None:
    """
    初始化 RotatingFileHandler，应用启动时调用一次。
    重复调用安全（幂等）。
    """
    global _handler_installed, _installed_log_path
    log_path = task_log_path()
    if _handler_installed and _installed_log_path == log_path:
        return

    # 数据目录变了就换文件：应用运行期不会发生，但测试隔离时第一个装上的
    # handler 否则会把后续所有任务日志钉死在它当初解析到的那个文件上。
    if _handler_installed:
        _remove_file_handlers()

    log_path.parent.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger(_LOGGER_NAME)
    root_logger.setLevel(logging.DEBUG)

    # 避免重复添加 handler（热重载场景）
    if any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root_logger.handlers):
        _handler_installed = True
        _installed_log_path = log_path
        return

    handler = logging.handlers.RotatingFileHandler(
        filename=str(log_path),
        maxBytes=5 * 1024 * 1024,   # 5 MB
        backupCount=4,               # 保留 4 个备份，加当前共 5 个
        encoding="utf-8",
    )
    handler.setLevel(logging.DEBUG)
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)-5s] [task:%(task_id)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    root_logger.addHandler(handler)
    root_logger.propagate = False   # 不向上冒泡，避免与 loguru 重复
    _handler_installed = True
    _installed_log_path = log_path


def app_event_logger(tag: str) -> logging.LoggerAdapter:
    """A logger for app.log lines that belong to no translation task.

    The lines carry ``[task:<tag>]`` (for example ``[task:feedback]``), so they
    can be found the same way as a task's own lines. Callers write only what
    is safe to keep: no user text, addresses, file names or paths.
    """
    setup_file_handler()
    return logging.LoggerAdapter(logging.getLogger(_LOGGER_NAME), extra={"task_id": tag})


def _remove_file_handlers() -> None:
    """Detach and close the rotating handlers this module installed."""
    global _handler_installed, _installed_log_path
    root_logger = logging.getLogger(_LOGGER_NAME)
    for handler in list(root_logger.handlers):
        if not isinstance(handler, logging.handlers.RotatingFileHandler):
            continue
        root_logger.removeHandler(handler)
        handler.close()
    _handler_installed = False
    _installed_log_path = None


def clear_log_files() -> int:
    """Close active rotating handlers and remove only Translator log rotations."""
    _remove_file_handlers()
    removed = 0
    log_path = task_log_path()
    for path in log_path.parent.glob(f"{log_path.name}*"):
        if not path.is_file():
            continue
        path.unlink(missing_ok=True)
        removed += 1
    return removed


# ── TaskLogger ───────────────────────────────────────────────────────────

class TaskLogger:
    """
    单次翻译任务的日志记录器。

    用法：
        logger = TaskLogger(enabled=True, task_id="20260329_143201")
        logger.task_start(files, settings)
        logger.info("[文件 1/3] 待翻译文本收集完成")
        logger.task_end(elapsed=12.3, results=[...])

    enabled=False 时所有方法立即返回，调用方无需判断。
    """

    def __init__(self, enabled: bool, task_id: str | None = None):
        self.enabled = enabled
        self.task_id = task_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        self._adapter: logging.LoggerAdapter | None = None

        if enabled:
            setup_file_handler()
            base = logging.getLogger(_LOGGER_NAME)
            self._adapter = logging.LoggerAdapter(
                base, extra={"task_id": self.task_id}
            )

    # ── 基础日志方法 ─────────────────────────────────────────────────────

    def info(self, msg: str) -> None:
        if self.enabled and self._adapter:
            self._adapter.info(sanitize_task_log_message(msg))

    def warning(self, msg: str) -> None:
        if self.enabled and self._adapter:
            self._adapter.warning(sanitize_task_log_message(msg))

    def error(self, msg: str, exc_info: bool = False) -> None:
        if not self.enabled or not self._adapter:
            return
        # Exceptions may embed source text, prompts, raw provider responses,
        # credentials, and absolute paths.  Keep an event, never that detail.
        suffix = "；异常堆栈未写入日志。" if exc_info else "。"
        self._adapter.error("任务处理发生错误，原始错误详情未写入日志" + suffix)

    # ── 结构化埋点方法（全局阶段）─────────────────────────────────────────

    def global_collected(self, total_unique: int, file_count: int, elapsed: float) -> None:
        """全局待翻译文本收集完成。"""
        self.info(
            f"[全局] 待翻译文本收集完成 | 文件数={file_count} | 位置计数={total_unique} | 耗时={elapsed:.3f}s"
        )

    def global_tm_result(self, hits: int, misses: int) -> None:
        """全局 TM 查询结果。"""
        self.info(f"[全局] 记忆库命中={hits} | 待接口翻译={misses}")

    def global_api_done(self, returned: int, elapsed: float) -> None:
        """全局接口翻译完成。"""
        self.info(f"[全局] 接口翻译完成 | 返回={returned} 处 | 耗时={elapsed:.3f}s")

    # ── 结构化埋点方法（单文件 / 任务级）──────────────────────────────────

    def excel_policy_decided(
        self,
        excel_policy: str,
        xls_file_count: int,
        total_sheet_count: int,
        raw_text_count: int,
        reason: str,
    ) -> None:
        """Record the Excel reuse/split policy decision for later tuning."""
        self.info(
            "[GLOBAL] Excel policy decided | "
            f"excel_policy={excel_policy} | "
            f"xls_file_count={xls_file_count} | "
            f"total_sheet_count={total_sheet_count} | "
            f"raw_text_count={raw_text_count} | "
            f"reason={reason}"
        )

    def task_start(
        self,
        files: list,
        engine_name: str,
        target_lang: str,
        keep_original_sheets: bool,
        formula_display_value_backfill: bool,
        enable_excel_autofit: bool,
        lock_row_height: bool = False,
        output_translation_only: bool = False,
    ) -> None:
        """记录任务启动段落。"""
        if not self.enabled:
            return
        sep = "=" * 60
        self.info(sep)
        self.info(f"===== TASK START [{self.task_id}] =====")
        self.info(
            f"文件数={len(files)} | 引擎={engine_name} | "
            f"目标语言={get_target_lang_display(target_lang)}"
        )
        self.info(
            f"保留原始表格={keep_original_sheets} | 仅显示译文={output_translation_only} | 公式显示值回填={formula_display_value_backfill} | "
            f"ExcelAutoFit={enable_excel_autofit} | "
            f"锁定行高缩字号={lock_row_height}"
        )
        for index, _file in enumerate(files, 1):
            self.info(f"  [文件 {index}] 已加入任务")

    def task_end(
        self,
        elapsed_sec: float,
        file_results: list[dict],
    ) -> None:
        """记录任务结束段落。"""
        if not self.enabled:
            return
        success = sum(1 for r in file_results if r.get("success"))
        failed  = len(file_results) - success
        self.info(
            f"===== TASK END | 总耗时={elapsed_sec:.2f}s "
            f"| 成功={success} 失败={failed} ====="
        )
        self.info("=" * 60)

    def file_collected(self, filename: str, count: int, elapsed: float) -> None:
        """单文件待翻译文本收集完成。"""
        del filename
        self.info(f"文件待翻译文本收集完成 | 位置计数={count} | 耗时={elapsed:.3f}s")

    def file_write_done(self, filename: str, elapsed: float) -> None:
        """回填写入完成。"""
        del filename
        self.info(f"文件回填写入完成 | 耗时={elapsed:.3f}s")

    def file_done(
        self,
        filename: str,
        elapsed: float,
        tm_hits: int,
        api_calls: int,
    ) -> None:
        """单文件处理完成。"""
        del filename
        self.info(
            f"文件完成 | 总耗时={elapsed:.3f}s | TM命中={tm_hits} | API调用={api_calls}"
        )

    def file_error(self, filename: str, error: str) -> None:
        """单文件处理失败。"""
        del filename, error
        self.error("文件处理失败", exc_info=True)
