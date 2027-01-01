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
    "category", "cell_numbering", "conversion_fidelity", "conversion_method", "conversion_mode",
    "display_mode", "doc_conversion_mode", "document_kind", "existing_fill_policy", "existing_highlight_policy",
    "fidelity", "foreign_noise", "format", "highlight_color", "inplace_font", "inplace_overflow_policy",
    "lang_pair", "layered_default", "layout_mode", "marked_in", "method", "mode", "model_source_reports",
    "numbering_method", "outside_order", "output_format", "output_mode", "output_version", "oversized_page_threshold",
    "phase", "priority", "provider", "quality_flags", "review_level", "role", "route", "selected_source_lang",
    "severity", "sheet_name_status", "source_lang", "source_langs", "source_type", "spacing", "state",
    "surface", "target_lang", "translated_image_format", "translation_font", "translation_route",
    "xls_conversion_mode",
    "task_id", "file_id", "file_key", "row_id", "connection_id", "pool_connection_id",
})
_CODE_RE = re.compile(r"[A-Za-z0-9_.:#%+,|\[\]-]{1,80}")
# 这几个字段有时装代号，有时装模型的意见、译文、形状名或工作表名，光看长相分不清：
# 一个英文词的原文也像代号。所以只留下面列出的代号，位置只留「A1」「body.paragraph[3]」这种写法。
_MIXED_KEYS = frozenset({"action", "kind", "reason", "status", "type"})
_KNOWN_CODES = frozenset({
    "active", "api_unavailable", "bilingual_omitted", "bilingual_outside_frame", "cell", "cell_text_truncated",
    "completed", "completed_with_issues", "content_control", "content_lost", "deferred", "document", "done", "edited",
    "emergency_normalized", "end_paused", "endnote", "failed", "footer", "footnote", "form_field", "formula_position",
    "header", "heading_style_normalized", "heading_style_outliers", "hidden_content", "kept", "kept_original",
    "key_info", "layout_overflow", "listed_only", "marked_fill", "model_not_found", "model_review_accepted",
    "model_review_draft", "needs_review", "none", "output_version_fallback", "overflow", "page", "paragraph",
    "pending", "placeholder_pending", "post_write_untranslated", "rate_limited_partial", "replacement_characters",
    "residual_foreign_text", "residual_numbering_autofixed", "residual_quantity_unit", "residual_repaired",
    "residual_source_language", "review_draft", "revision", "sheet_rename_preserved", "sidecar_restarted", "slide",
    "stopped", "succeeded", "success", "table_cell", "term_not_applied", "textbox", "textbox_overflow",
    "tm_write_failed", "toc_field", "tracked_change", "translated", "unbound_control", "unresolved", "unstarted",
    "unsupported_entities", "untranslated",
})
_POSITION_RES = {
    "cell": re.compile(r"[A-Z]{1,3}[0-9]{1,7}"),
    "location": re.compile(r"[a-z_]+\[[0-9]+\](?:\.[a-z_]+\[[0-9]+\])*|body(?:\.[a-z_]+\[[0-9]+\])+|document"),
}
# 自己加的目标语言，代号里编着用户起的名字，能还原（core/language_registry.py）。
_CUSTOM_LANG_RE = re.compile(r"(x-custom)-[A-Za-z0-9_=-]+")
_STAGE_KEYS = frozenset({"phase_name", "phases"})  # 阶段名称，程序写的
_FILE_NAME_KEYS = frozenset({"name", "file", "file_name", "source_name"})
_MASKED_NAME_RE = re.compile(r"文件\d+(?:\.\w{1,5})?|\[文件名\]")
# 说明和报错。里面常有文件里的字，有的还是模型写的整句意见，挑不干净：日志里已经有的整句才留。
_MESSAGE_KEYS = frozenset({"error", "issue", "label", "message", "problem", "reason", "report_warning"})
_FIELD_RE = re.compile(r"[a-z][a-z0-9_]*")
_DROPPED_KEYS = frozenset({"logs", "source_label", "local_operations", "model_snapshot"})
_PATH_LIKE_KEYS = ("path", "paths", "dir", "dirs")


def task_record_outline(record: dict[str, Any], *, mask_names: Callable[[str], str], log_text: str) -> dict[str, Any]:
    """``mask_names`` 把文件名换成「文件1」；``log_text`` 是预览里列出的那份日志。"""

    def clean_text(key: str, value: str) -> str:
        if not value or (key in _CODE_KEYS and _CODE_RE.fullmatch(value)):
            return _CUSTOM_LANG_RE.sub(r"\1", value)
        if key in _MIXED_KEYS and value in _KNOWN_CODES:
            return value
        if key in _POSITION_RES and _POSITION_RES[key].fullmatch(value):
            return value
        masked = mask_names(value)
        if key in _STAGE_KEYS or (key in _FILE_NAME_KEYS and _MASKED_NAME_RE.fullmatch(masked)):
            return masked
        if key in _MESSAGE_KEYS and masked in log_text:
            return masked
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
