"""反馈包里 task.json 的内容：只留任务的结构、数量和状态代号，不带用户文件里的字。

发送前的预览列出任务日志全文，却不列 task.json，用户核对不到，所以这里不带预览里看不到的内容。
留什么按名单来，名单外的文字只写「[N 字]」：以后任务记录多了新字段，忘了来改这里也不会漏出去。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

# 值是程序里写死的代号、语言代码、编号、单元格位置的字段。值还要长得像代号（_CODE_RE）才留：
# 同名字段里偶尔装的是「图表「各产品销售额」」这样的文字。
_CODE_KEYS = frozenset({
    "action", "category", "cell", "cell_numbering", "conversion_fidelity", "conversion_method", "conversion_mode",
    "display_mode", "doc_conversion_mode", "document_kind", "existing_fill_policy", "existing_highlight_policy",
    "fidelity", "foreign_noise", "format", "highlight_color", "inplace_font", "inplace_overflow_policy", "kind",
    "lang_pair", "layered_default", "layout_mode", "location", "marked_in", "method", "mode", "model_source_reports",
    "numbering_method", "outside_order", "output_format", "output_mode", "output_version", "oversized_page_threshold",
    "phase", "priority", "provider", "quality_flags", "reason", "review_level", "role", "route", "selected_source_lang",
    "severity", "sheet_name_status", "source_lang", "source_langs", "source_type", "spacing", "state", "status",
    "surface", "target_lang", "translated_image_format", "translation_font", "translation_route", "type", "unresolved",
    "xls_conversion_mode",
    "task_id", "file_id", "file_key", "row_id", "connection_id", "pool_connection_id",
})
_CODE_RE = re.compile(r"[A-Za-z0-9_.:#%+,|\[\]-]{1,80}")
_STAGE_KEYS = frozenset({"phase_name", "phases"})  # 阶段名称，程序写的
_FILE_NAME_KEYS = frozenset({"name", "file", "file_name", "source_name"})
_MASKED_NAME_RE = re.compile(r"文件\d+(?:\.\w{1,5})?|\[文件名\]")
# 程序写的说明，里面可能引用了文件里的字。
_MESSAGE_KEYS = frozenset({"error", "issue", "label", "message", "problem", "reason", "report_warning"})
_QUOTED_RE = re.compile(r"「[^」]*」?|“[^”]*”?|《[^》]*》?|（[^）]*）?|\([^)]*\)?|[A-Za-z0-9][\x21-\x7e]*(?: +[\x21-\x7e]+)*")
_FIELD_RE = re.compile(r"[a-z][a-z0-9_]*")
_DROPPED_KEYS = frozenset({"logs", "source_label", "local_operations", "model_snapshot"})
_PATH_LIKE_KEYS = ("path", "paths", "dir", "dirs")


def task_record_outline(record: dict[str, Any], *, mask_names: Callable[[str], str], log_text: str) -> dict[str, Any]:
    """``mask_names`` 把文件名换成「文件1」；``log_text`` 是预览里列出的那份日志。"""

    def clean_text(key: str, value: str) -> str:
        if not value or (key in _CODE_KEYS and _CODE_RE.fullmatch(value)):
            return value
        masked = mask_names(value)
        if key in _STAGE_KEYS or (key in _FILE_NAME_KEYS and _MASKED_NAME_RE.fullmatch(masked)):
            return masked
        if key in _MESSAGE_KEYS:
            return masked if masked in log_text else _QUOTED_RE.sub("…", masked)
        return f"[{len(value)} 字]"

    def clean(key: str, value: Any) -> Any:
        if isinstance(value, dict):
            if key == "sheet_name_changes":  # 键和值都是工作表名称
                return len(value)
            result: dict[str, Any] = {}
            for child_key, child in value.items():
                name = str(child_key)
                lowered = name.lower()
                if lowered in _DROPPED_KEYS or lowered.endswith(_PATH_LIKE_KEYS):
                    continue
                if not _FIELD_RE.fullmatch(name):
                    name = f"[键 {len(result) + 1}]"
                result[name] = clean(lowered, child)
            return result
        if isinstance(value, (list, tuple)):
            return [clean(key, item) for item in value]
        return clean_text(key, value) if isinstance(value, str) else value

    return clean("", record)
