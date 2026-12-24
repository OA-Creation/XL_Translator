"""PDF 原位替换与截图原位任务结束时的「复核译文」台账持久化。

将轻量产物独立落盘到 ``<APP_DATA_DIR>/review-edits/<task_id>/``，完全脱离会被
``ProcessArtifacts._prune`` 滚动清理的 ``logs/process/``：

- ``ledger.json``：兼容 ``core.review_edit.store`` 与 ``ReviewEditService`` 的译文表，
  附带 ``pdf_scope``、每文件可编辑/图像页码清单、逐页逐块独立主键 ``p{page}:{row_id}``；
- ``pdf_replay.json``：纯 JSON（禁止 pickle）写回与装配映射元数据（含 ``output_page_index``、
  ``output_page_count``、``render_settings`` 与路由标识 ``route``）；
- ``pdf_pages/<file_key>/page_NNNN/manifest.json``：仅复制可编辑页的最终 ``manifest.json``
  （含 ``_rows_that_removed_graphics`` 修正后状态、``math_atoms``、``line_boxes`` 等），
  不复制源 PDF 或整页图像 PNG。

按 ``route`` 分派采集逻辑（当前支持 ``inplace``、``screenshot``），为后续接入
``babeldoc``（段落重排）预留清晰的路由扩展接口。
"""

from __future__ import annotations

from config import DEFAULT_OUTPUT_MODE
import json
import time
from collections.abc import Callable, Mapping
from functools import partial
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from core.drawing import FitSettings, default_fit_settings
from core.output_metadata import metadata_parameters
from core.formats.pdf import pdf_reopen
from core.formats.pdf.pdf_annot_overlay import drawn_pages
from core.formats.pdf.pdf_bilingual import bilingual_page_pairs
from core.formats.pdf.pdf_models import SCREENSHOT_INPLACE_NOTE, SOURCE_TYPE_IMAGE
from core.formats.pdf.pdf_review_positions import page_position as bookmark_page_position
from core.formats.pdf.pdf_scan_numbers import number_page
from core.internal_switches import SCAN_NUMBER_CONFIRM, is_enabled
from core.formats.pdf.review_edit import output_slots
from core.formats.pdf.review_edit.output_slots import PDF_REPLAY_NAME
from core.review_edit.number_choices import save_numbers
from core.review_edit.ledger import _REWRITABLE_STATES, file_key
from core.review_edit.store import (
    LEDGER_NAME,
    SCHEMA_VERSION,
    _atomic_write_bytes,
    delivered_path,
    read_json,
    sha256_of,
    task_dir,
    write_json,
)

PDF_FLOW = "pdf_pages"
PDF_PAGES_DIR = "pdf_pages"

ROUTE_INPLACE = "inplace"
ROUTE_SCREENSHOT = "screenshot"
ROUTE_BABELDOC = "babeldoc"
#: 当前版本已接入的可编辑文字页路由（原位替换、截图原位、段落重排 BabelDOC）。
SUPPORTED_ROUTES: tuple[str, ...] = (ROUTE_INPLACE, ROUTE_SCREENSHOT, ROUTE_BABELDOC)
BABELDOC_BATCHES_DIR = "babeldoc_batches"

#: 物理上不可安全原位擦除的原因 → 清晰的中文不可写回说明。
_UNWRITABLE_REASONS: dict[str, str] = {
    "source_not_removable": "原文位于图片或不可安全擦除区域，无法原位改写",
    "graphics_nearby": "擦掉原文会连带擦掉旁边的图形，无法原位改写",
    "form_field": "表单里填的内容没有翻译，也无法原位改写",
}

#: 复核问题类型优先级（同一行命中多个复核原因时取最靠前的 kind）。
_ISSUE_KIND_PRIORITY: dict[str, int] = {
    "untranslated": 0,
    "skipped": 1,
    "graphics_nearby": 2,
    "review": 3,
    "form_field": 3,
    "term": 4,
    "review_draft": 5,
    "overflow": 6,
    "key_info": 7,
}


@dataclass(frozen=True)
class _CollectedPage:
    """单个可编辑页的采集结果（路由无关的中间结构，便于扩展新路由）。"""

    page_number: int
    route: str
    manifest_bytes: bytes
    rows: list[dict[str, Any]]
    replay_meta: dict[str, Any]
    scene_profile: str = ""
    batch_id: str = ""
    batch_bytes: bytes = b""


PageCollector = Callable[
    [Any, Any, Any, Mapping[str, Any], dict[str, Any] | None],
    _CollectedPage | None,
]


def _read_json_bytes(path: Path) -> tuple[bytes, dict[str, Any]] | None:
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        logger.debug(f"[复核译文] PDF 页记录文件不存在：{path}")
        return None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        logger.warning(f"[复核译文] 读不出 PDF 页记录 {path.name}：{exc!r}")
        return None
    if not isinstance(data, dict):
        logger.warning(f"[复核译文] PDF 页记录格式异常（非对象）：{path}")
        return None
    return raw, data


def _read_writeback_report(manifest_path: Path, explicit_path: str = "") -> dict[str, Any]:
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    sibling = manifest_path.with_name("writeback.json")
    if sibling not in candidates:
        candidates.append(sibling)
    for candidate in candidates:
        parsed = read_json(candidate)
        if parsed is not None:
            return parsed
    return {}


def _is_screenshot_inplace_page(record: Any, page: Any, meta: Mapping[str, Any]) -> bool:
    if str(getattr(record, "source_type", "") or "") != SOURCE_TYPE_IMAGE:
        return False
    if str(getattr(page, "status", "") or "") != "success":
        return False
    if str(meta.get("route") or "") == ROUTE_SCREENSHOT:
        return True
    route_note = str(getattr(page, "route_note", "") or "")
    return route_note.startswith(SCREENSHOT_INPLACE_NOTE)


def _is_inplace_pdf_page(record: Any, page: Any) -> bool:
    if str(getattr(record, "source_type", "") or "") == SOURCE_TYPE_IMAGE:
        return False
    return bool(
        getattr(page, "inplace_requested", False)
        and str(getattr(page, "inplace_status", "") or "") == "done"
    )


def _is_babeldoc_pdf_page(record: Any, page: Any) -> bool:
    if str(getattr(record, "source_type", "") or "") == SOURCE_TYPE_IMAGE:
        return False
    return str(getattr(page, "babeldoc_status", "") or "") == "done"


def _is_image_translation_page(record: Any, page: Any, meta: Mapping[str, Any]) -> bool:
    """判定该页是否属于图像翻译页（像素重绘，不可文本编辑）。"""
    if str(getattr(record, "source_type", "") or "") == SOURCE_TYPE_IMAGE:
        return not _is_screenshot_inplace_page(record, page, meta)
    if getattr(page, "skipped_oversize", False):
        return False
    if getattr(page, "inplace_requested", False):
        return False
    if str(getattr(page, "babeldoc_status", "") or "") == "done":
        return False
    if getattr(page, "word_requested", False) or str(getattr(page, "word_status", "") or "") == "done":
        return False
    return bool(getattr(page, "translated_image_path", ""))


def _page_position(source_path: str, page_number: int, *, is_screenshot: bool) -> dict[str, Any]:
    """生成带页码及可选 PDF 书签章节路径的 ``position`` 对象。"""
    if is_screenshot:
        return {"kind": "page", "page": page_number}
    pos = bookmark_page_position(source_path, page_number)
    if isinstance(pos, dict) and pos.get("kind") == "page":
        return dict(pos)
    return {"kind": "page", "page": page_number}


def _reason_text(reason: str) -> str:
    """延迟读取原位替换原因文案，避免模块导入期拉起 PIL 等任务期依赖。"""
    from core.formats.pdf.pdf_vector.runner import reason_text

    return reason_text(reason)


def listed_fields(items: list[dict[str, Any]]) -> dict[str, Any]:
    """台账行上的两个字段：``listed`` 是这一行现在列着的提示，每次写回后更新；``kept_hint`` 是原文没动时的
    那一条（未获得译文、压在印章上），一直留着，用户填的译文没写进去时用它。"""
    fields: dict[str, Any] = {"listed": items}
    hint = next((item for item in items if item.get("kind") in {"untranslated", "busy_background"}), None)
    if hint:
        fields["kept_hint"] = hint
    return fields


def _append_review_flag(
    reasons: list[str],
    kinds: list[str],
    details: list[str],
    kind: str,
    text: str,
    detail: str = "",
) -> None:
    cleaned = str(text or "").strip()
    if cleaned and cleaned not in reasons:
        reasons.append(cleaned)
    if kind and kind not in kinds:
        kinds.append(kind)
    cleaned_detail = str(detail or "").strip()
    if cleaned_detail and cleaned_detail not in details:
        details.append(cleaned_detail)


def _build_manifest_rows(
    manifest_data: Mapping[str, Any],
    writeback_data: Mapping[str, Any],
    *,
    page_number: int,
    route: str,
    location: str,
    position: dict[str, Any],
) -> list[dict[str, Any]]:
    """将单页 ``manifest.json`` + ``writeback.json`` 整理为台账行列表。

    严格遵循「只放需要复核的」原则：仅未译、复核告警、术语未采用、溢出、未写入及
    紧邻图形/不可擦除等条目 ``review=True``，其余正常行 ``review=False``。
    """
    raw_rows = manifest_data.get("rows")
    if not isinstance(raw_rows, list):
        return []

    written_by_id: dict[str, Mapping[str, Any]] = {}
    for item in writeback_data.get("written") or []:
        if isinstance(item, Mapping) and item.get("id") is not None:
            written_by_id[str(item["id"])] = item

    skipped_by_id: dict[str, str] = {}
    for item in writeback_data.get("skipped") or []:
        if isinstance(item, Mapping) and item.get("id") is not None:
            skipped_by_id[str(item["id"])] = str(item.get("reason") or "")

    from core.formats.pdf.pdf_vector.runner import row_review_items

    has_writeback = bool(writeback_data)
    ledger_rows: list[dict[str, Any]] = []

    for item in raw_rows:
        if not isinstance(item, Mapping):
            continue
        row_id = str(item.get("id") or "").strip()
        if not row_id:
            continue
        source = str(item.get("source_text") or "")
        origin = str(item.get("origin") or "")
        decision = str(item.get("decision") or "")
        decision_reason = str(item.get("decision_reason") or "")
        raw_translation = str(item.get("translation") or "")
        term_review = str(item.get("term_review") or "").strip()
        review_note = str(item.get("review_note") or "").strip()

        written_entry = written_by_id.get(row_id)
        is_written = written_entry is not None
        skip_reason = skipped_by_id.get(row_id, "")

        # 物理不可安全擦除判定
        unwritable_code = ""
        if skip_reason in _UNWRITABLE_REASONS:
            unwritable_code = skip_reason
        elif decision_reason in _UNWRITABLE_REASONS:
            unwritable_code = decision_reason
        # 只有数字的表单框不用复核，但同样写不回去
        form_field = bool(item.get("form_field"))
        writable = not (unwritable_code or form_field)

        # 收集复核标记与原因（对齐 core/pdf_vector/runner.py:translate_page_inplace）
        reasons: list[str] = []
        kinds: list[str] = []
        details: list[str] = []

        if decision == "review":
            if decision_reason == "model_missing":
                _append_review_flag(reasons, kinds, details, "untranslated", _reason_text("model_missing"))
            else:
                _append_review_flag(
                    reasons,
                    kinds,
                    details,
                    "form_field" if decision_reason == "form_field" else "review",
                    _UNWRITABLE_REASONS.get(decision_reason) or _reason_text(decision_reason) or "需要人工复核",
                    review_note,
                )
        elif decision == "write" and has_writeback and not is_written:
            if unwritable_code:
                _append_review_flag(reasons, kinds, details, "skipped", _UNWRITABLE_REASONS[unwritable_code])
            else:
                _append_review_flag(
                    reasons,
                    kinds,
                    details,
                    "skipped",
                    _reason_text(skip_reason) or "未能写入译文，保留原文",
                )
        elif decision_reason == "graphics_nearby":
            _append_review_flag(
                reasons,
                kinds,
                details,
                "graphics_nearby",
                _UNWRITABLE_REASONS["graphics_nearby"],
            )
        elif unwritable_code:
            _append_review_flag(reasons, kinds, details, "skipped", _UNWRITABLE_REASONS[unwritable_code])

        # 已写入但仍需复核的情形（无 writeback.json 时对 decision=="write" 同样兜底检查）
        effectively_written = is_written if has_writeback else (decision == "write")
        if effectively_written:
            if item.get("key_info_review"):
                _append_review_flag(
                    reasons, kinds, details, "key_info",
                    str(item.get("key_info_problem") or _reason_text("key_info")), item["key_info_review"]
                )
            if term_review:
                _append_review_flag(reasons, kinds, details, "term", _reason_text("term_not_applied"), term_review)
            if decision_reason == "model_review_draft":
                _append_review_flag(
                    reasons,
                    kinds,
                    details,
                    "review_draft",
                    _reason_text("model_review_draft"),
                    review_note,
                )
            if written_entry is not None and str(written_entry.get("fit") or "") == "overflow":
                _append_review_flag(reasons, kinds, details, "overflow", _reason_text("overflow"))

        review = bool(kinds)
        reason = "；".join(reasons)
        if not writable and not reason:
            reason = _UNWRITABLE_REASONS[unwritable_code or "form_field"]

        # 译文与 kept（输出 PDF 中该条是否保留了原文）
        if decision == "review" and decision_reason == "model_missing":
            translation = str(item.get("model_output") or "")
            kept = True
        elif decision == "keep_source":
            translation = raw_translation or source
            kept = True
        elif decision == "write":
            translation = raw_translation
            kept = (not is_written) if has_writeback else (translation == source or not translation)
        else:
            translation = raw_translation
            kept = not translation or translation == source

        issue: dict[str, Any] | None = None
        if review:
            primary_kind = min(kinds, key=lambda k: _ISSUE_KIND_PRIORITY.get(k, 99))
            issue = {
                "location_label": location,
                "position": dict(position),
                "problem": reason,
                "kind": primary_kind,
            }
            if "key_info" in kinds:
                issue["kinds"] = list(kinds)
                detail_by_kind = {"term": term_review, "review_draft": review_note}
                issue["reasons"] = {
                    kind: {"reason": title, "detail": detail_by_kind.get(kind, "")}
                    for kind, title in zip(kinds, reasons)
                }
                issue["key_info_detail"] = str(item.get("key_info_review") or "")
                issue["row_id"] = row_id
                issue["ocr_text_original"] = str(item.get("ocr_text_original") or source)
                if item.get("display_box"):
                    issue["position"]["box_px"] = item["display_box"]
            if details:
                issue["detail"] = "；".join(details)

        # 没有写回结果时不知道写成没有，不存；读的时候照旧从 issue 认
        listed = row_review_items(
            dict(item), fit=str(written_entry.get("fit") or "") if written_entry is not None else None,
            skip_reason=skip_reason) if has_writeback else []

        ledger_rows.append({
            "key": f"p{page_number}:{row_id}",
            "page": int(page_number),
            "row_id": row_id,
            "route": route,
            "origin": origin,
            "source": source,
            "translation": translation,
            "review": review,
            "reason": reason,
            "kept": bool(kept),
            "count": 1,
            "location": location,
            "writable": writable,
            "issue": issue,
            **({"form_field": True} if form_field else {}),
            **(listed_fields(listed) if listed else {}),
        })

    return ledger_rows


def _resolve_manifest_path(
    record: Any,
    prepared: Any,
    page: Any,
    meta: Mapping[str, Any],
    *,
    route: str,
) -> Path | None:
    explicit = str(meta.get("manifest_path") or "").strip()
    if explicit:
        candidate = Path(explicit)
        if candidate.is_file():
            return candidate
    if route == ROUTE_SCREENSHOT:
        translated_dir = getattr(prepared, "translated_pages_dir", None)
        if translated_dir:
            candidate = Path(translated_dir) / "screenshot" / "page" / "manifest.json"
            if candidate.is_file():
                return candidate
        return None
    inplace_pdf = str(getattr(page, "inplace_pdf_path", "") or meta.get("inplace_pdf_path") or "").strip()
    if inplace_pdf:
        candidate = Path(inplace_pdf).parent / "manifest.json"
        if candidate.is_file():
            return candidate
    translated_dir = getattr(prepared, "translated_pages_dir", None)
    if translated_dir:
        candidate = Path(translated_dir) / "inplace" / f"page_{int(page.page_number):04d}" / "manifest.json"
        if candidate.is_file():
            return candidate
    return None


def _collect_vector_page(
    record: Any,
    prepared: Any,
    page: Any,
    meta: Mapping[str, Any],
    assembled_map: dict[str, Any] | None,
    *,
    route: str,
) -> _CollectedPage | None:
    manifest_path = _resolve_manifest_path(record, prepared, page, meta, route=route)
    if manifest_path is None:
        logger.debug(
            f"[复核译文] 找不到 {getattr(record, 'name', '')} 第 {getattr(page, 'page_number', 0)} 页的 manifest.json"
        )
        return None
    loaded = _read_json_bytes(manifest_path)
    if loaded is None:
        return None
    manifest_bytes, manifest_data = loaded
    writeback_data = _read_writeback_report(manifest_path, str(meta.get("writeback_path") or ""))

    is_screenshot = route == ROUTE_SCREENSHOT
    page_number = 1 if is_screenshot else int(getattr(page, "page_number", 1) or 1)
    location = "图片文件" if is_screenshot else f"第 {page_number} 页"
    position = _page_position(str(getattr(record, "source_path", "") or ""), page_number, is_screenshot=is_screenshot)

    rows = _build_manifest_rows(
        manifest_data,
        writeback_data,
        page_number=page_number,
        route=route,
        location=location,
        position=position,
    )
    if not rows:
        return None

    output_indices = (assembled_map or {}).get("page_output_indices") or {}
    raw_output_index = output_indices.get(page_number)
    if raw_output_index is None and is_screenshot and str(getattr(record, "translated_image_path", "") or ""):
        raw_output_index = 0
    output_page_index = int(raw_output_index) if isinstance(raw_output_index, int) else None

    raw_summary = manifest_data.get("summary")
    summary: Mapping[str, Any] = raw_summary if isinstance(raw_summary, Mapping) else {}
    scene_profile = str(meta.get("scene_profile") or summary.get("scene_profile") or "").strip()

    replay_meta: dict[str, Any] = {
        "route": route,
        "source_page_index": 0 if is_screenshot else max(0, page_number - 1),
        "output_page_index": output_page_index,
        "paint_raster": bool(meta.get("paint_raster", is_screenshot)),
        "source_lang": str(meta.get("source_lang") or ""),
        "inplace_pdf_path": str(
            getattr(page, "inplace_pdf_path", "") or meta.get("inplace_pdf_path") or ""
        ),
    }
    return _CollectedPage(
        page_number=page_number,
        route=route,
        manifest_bytes=manifest_bytes,
        rows=rows,
        replay_meta=replay_meta,
        scene_profile=scene_profile,
    )


def _collect_inplace_page(
    record: Any,
    prepared: Any,
    page: Any,
    meta: Mapping[str, Any],
    assembled_map: dict[str, Any] | None,
) -> _CollectedPage | None:
    return _collect_vector_page(record, prepared, page, meta, assembled_map, route=ROUTE_INPLACE)


def _collect_screenshot_page(
    record: Any,
    prepared: Any,
    page: Any,
    meta: Mapping[str, Any],
    assembled_map: dict[str, Any] | None,
) -> _CollectedPage | None:
    return _collect_vector_page(record, prepared, page, meta, assembled_map, route=ROUTE_SCREENSHOT)


def _collect_babeldoc_page(
    record: Any,
    prepared: Any,
    page: Any,
    meta: Mapping[str, Any],
    assembled_map: dict[str, Any] | None,
) -> _CollectedPage | None:
    batch_id = str(meta.get("batch_id") or "").strip()
    batch_bytes = meta.get("batch_bytes")
    page_items = meta.get("page_items")
    if not batch_id or not isinstance(batch_bytes, (bytes, bytearray)) or not isinstance(page_items, list) or not page_items:
        return None

    page_number = int(getattr(page, "page_number", 1) or 1)
    location = f"第 {page_number} 页"
    base_position = _page_position(str(getattr(record, "source_path", "") or ""), page_number, is_screenshot=False)

    rows: list[dict[str, Any]] = []
    for item in page_items:
        if not isinstance(item, Mapping):
            continue
        row_key = str(item.get("row_key") or "").strip()
        if not row_key:
            continue
        review = bool(item.get("review", False))
        reason = str(item.get("review_reason") or "").strip()
        position = dict(base_position)
        local_title = str(item.get("local_title") or "").strip()
        if local_title and not position.get("section_path"):
            position["section_path"] = [local_title]
        issue: dict[str, Any] | None = None
        if review:
            issue = {
                "location_label": location,
                "position": position,
                "problem": reason or "需要人工复核",
                "kind": "reflow_review",
            }
        rows.append({
            "key": row_key,
            "page": page_number,
            "pages": list(item.get("pages") or [page_number]),
            "para_index": int(item.get("para_index") or 0),
            "row_id": str(item.get("row_id") or f"B{int(item.get('para_index') or 0):04d}"),
            "route": ROUTE_BABELDOC,
            "batch_id": batch_id,
            "source": str(item.get("plain_source") or ""),
            "translation": str(item.get("plain_translation") or ""),
            "protected_tokens": list(item.get("protected_tokens") or ()),
            "style_ids": list(item.get("style_ids") or ()),
            "has_inline_styles": bool(item.get("has_inline_styles", False)),
            "review": review,
            "reason": reason,
            "kept": bool(item.get("kept", False)),
            "count": 1,
            "location": location,
            "writable": True,
            "issue": issue,
        })
    if not rows:
        return None

    output_indices = (assembled_map or {}).get("page_output_indices") or {}
    raw_output_index = output_indices.get(page_number)
    output_page_index = int(raw_output_index) if isinstance(raw_output_index, int) else None

    replay_meta: dict[str, Any] = {
        "route": ROUTE_BABELDOC,
        "source_page_index": max(0, page_number - 1),
        "output_page_index": output_page_index,
        "batch_id": batch_id,
        "source_lang": str(meta.get("lang_in") or ""),
        "remove_stray_rules": bool(meta.get("remove_stray_rules", False)),
        "initial_check_reasons": [str(r) for r in (meta.get("initial_check_reasons") or ())],
        "babeldoc_pdf_path": str(getattr(page, "babeldoc_pdf_path", "") or ""),
    }
    return _CollectedPage(
        page_number=page_number,
        route=ROUTE_BABELDOC,
        manifest_bytes=b"",
        rows=rows,
        replay_meta=replay_meta,
        batch_id=batch_id,
        batch_bytes=bytes(batch_bytes),
    )


#: 路由采集分派表（原位替换、截图原位、段落重排 BabelDOC）。
_PAGE_COLLECTORS: dict[str, PageCollector] = {
    ROUTE_INPLACE: _collect_inplace_page,
    ROUTE_SCREENSHOT: _collect_screenshot_page,
    ROUTE_BABELDOC: _collect_babeldoc_page,
}


def _detect_editable_route(record: Any, page: Any, meta: Mapping[str, Any]) -> str:
    """判定页面命中的可编辑路由；不可编辑返回空串。"""
    if _is_screenshot_inplace_page(record, page, meta):
        return ROUTE_SCREENSHOT
    if _is_inplace_pdf_page(record, page):
        return ROUTE_INPLACE
    if _is_babeldoc_pdf_page(record, page):
        return ROUTE_BABELDOC
    return ""


def _render_settings_snapshot(settings: Any, target_lang: str) -> dict[str, Any]:
    pdf_settings = getattr(settings, "pdf", None)
    font_style = str(getattr(pdf_settings, "inplace_font", "sans") or "sans")
    overflow_policy = str(
        getattr(pdf_settings, "inplace_overflow_policy", "write_translation") or "write_translation"
    )
    fit_obj: FitSettings | None = None
    inplace_fit_fn = getattr(pdf_settings, "inplace_fit", None)
    if callable(inplace_fit_fn):
        try:
            candidate = inplace_fit_fn(target_lang)
            if isinstance(candidate, FitSettings):
                fit_obj = candidate
        except Exception as exc:  # noqa: BLE001 - 渲染参数读取失败退回默认值
            logger.debug(f"[复核译文] 读取 PDF 原位缩放参数失败，使用默认值：{exc!r}")
    if fit_obj is None:
        fit_obj = default_fit_settings(target_lang)
    fit_norm = fit_obj.normalized()
    return {
        "font_style": font_style,
        "fit": {
            "default_scale": float(fit_norm.default_scale),
            "min_scale": float(fit_norm.min_scale),
        },
        "overflow_policy": overflow_policy,
    }


def _safe_metadata_parameters(settings: Any) -> dict[str, Any]:
    if settings is None:
        return {}
    try:
        params = metadata_parameters(settings, "pdf")
        return dict(params) if isinstance(params, Mapping) else {}
    except Exception as exc:  # noqa: BLE001 - 附带元数据不影响台账保存
        logger.debug(f"[复核译文] 读取 PDF 元数据参数失败：{exc!r}")
        return {}


def _safe_sha256(path_text: str) -> str:
    if not path_text:
        return ""
    try:
        return sha256_of(Path(path_text))
    except OSError as exc:
        logger.debug(f"[复核译文] 计算源文件摘要失败（{path_text}）：{exc!r}")
        return ""


def _runner_page_meta(runner: Any, record: Any, page: Any) -> Mapping[str, Any]:
    store_map = getattr(runner, "_review_inplace_pages", None)
    if not isinstance(store_map, Mapping):
        return {}
    page_number = int(getattr(page, "page_number", 1) or 1)
    source_path = str(getattr(record, "source_path", "") or "")
    entry = store_map.get((source_path, page_number))
    if isinstance(entry, Mapping):
        return entry
    # 独立截图有时通过 page.source_image_path 键入
    source_image = str(getattr(page, "source_image_path", "") or "")
    if source_image:
        entry = store_map.get((source_image, page_number))
        if isinstance(entry, Mapping):
            return entry
    return {}


def _runner_babeldoc_meta(
    runner: Any,
    record: Any,
    prepared: Any,
    page: Any,
    serialized_cache: dict[tuple[str, str], tuple[bytes, dict[int, list[dict[str, Any]]], str]],
) -> dict[str, Any]:
    """从运行期旁路状态提取某 BabelDOC 页所属批次、序列化字节与后处理标记。"""
    batches_by_file = getattr(runner, "_babeldoc_batches", None)
    page_batches = getattr(runner, "_babeldoc_page_batch", None)
    if not isinstance(batches_by_file, Mapping) or not isinstance(page_batches, Mapping):
        return {}

    page_number = int(getattr(page, "page_number", 1) or 1)
    candidate_keys: list[str] = []
    item_path = str(getattr(getattr(prepared, "item", None), "path", "") or "")
    source_path = str(getattr(record, "source_path", "") or "")
    for key in (item_path, source_path):
        if key and key not in candidate_keys:
            candidate_keys.append(key)

    matched_key = ""
    batch_id = ""
    for key in candidate_keys:
        bid = page_batches.get((key, page_number))
        if bid:
            matched_key = key
            batch_id = str(bid)
            break
    if not batch_id:
        return {}

    file_batches = batches_by_file.get(matched_key)
    if not isinstance(file_batches, Mapping):
        return {}
    batch_record = file_batches.get(batch_id)
    if not isinstance(batch_record, Mapping):
        return {}

    cache_key = (matched_key, batch_id)
    cached = serialized_cache.get(cache_key)
    if cached is None:
        from core.formats.pdf.review_edit.pdf_babeldoc_rewrite import serialize_babeldoc_batch

        payload, items_by_page = serialize_babeldoc_batch(batch_record)
        batch_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        cached = (batch_bytes, items_by_page, str(payload.get("lang_in") or ""))
        serialized_cache[cache_key] = cached

    batch_bytes, items_by_page, lang_in = cached
    page_items = items_by_page.get(page_number) or []
    if not page_items:
        return {}

    verdict_reasons_map = getattr(runner, "_babeldoc_verdict_reasons", None)
    initial_reasons: list[str] = []
    if isinstance(verdict_reasons_map, Mapping):
        for key in candidate_keys:
            found = verdict_reasons_map.get((key, page_number))
            if found:
                initial_reasons = [str(r) for r in found]
                break

    stray_set = getattr(runner, "_babeldoc_stray_rules_pages", None)
    remove_stray = False
    if isinstance(stray_set, (set, frozenset)):
        remove_stray = any((key, page_number) in stray_set for key in candidate_keys)

    return {
        "batch_id": batch_id,
        "batch_bytes": batch_bytes,
        "page_items": page_items,
        "lang_in": lang_in,
        "remove_stray_rules": remove_stray,
        "initial_check_reasons": initial_reasons,
    }


def _runner_profile(runner: Any, scene_profiles: list[str]) -> str:
    contexts = getattr(runner, "_document_contexts", None)
    parts: list[str] = []
    if isinstance(contexts, Mapping):
        for value in contexts.values():
            text = str(value or "").strip()
            if text and text not in parts:
                parts.append(text)
    for text in scene_profiles:
        cleaned = str(text or "").strip()
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    return "\n\n".join(parts)[:4000] if parts else ""


def _resolve_output_page_count(record: Any, assembled_map: Mapping[str, Any] | None, *, is_screenshot: bool) -> int:
    if is_screenshot:
        return 1 if str(getattr(record, "translated_image_path", "") or "") else 0
    if isinstance(assembled_map, Mapping):
        value = assembled_map.get("output_page_count")
        if isinstance(value, int) and value > 0:
            return value
    output_pdf = str(getattr(record, "translated_pdf_path", "") or "")
    if output_pdf and Path(output_pdf).is_file():
        try:
            import pypdfium2 as pdfium

            doc = pdfium.PdfDocument(output_pdf)
            try:
                return len(doc)
            finally:
                doc.close()
        except Exception as exc:  # noqa: BLE001 - 回退到 record.page_count
            logger.debug(f"[复核译文] 读取输出 PDF 页数失败：{exc!r}")
    return max(0, int(getattr(record, "page_count", 0) or len(getattr(record, "pages", ()) or ())))


def save(
    runner: Any,
    *,
    task_id: str,
    state: str,
    result: Mapping[str, Any],
) -> Path | None:
    """PDF / 截图任务收尾时落盘复核台账。

    纯旁路写入：任何异常仅记日志，绝不导致已完成的翻译任务失败。
    """
    try:
        return _save(runner, task_id=task_id, state=state, result=result)
    except Exception as exc:  # noqa: BLE001 - 台账是附带的，绝不拖垮主任务
        logger.opt(exception=exc).warning(f"[复核译文] PDF 译文记录没存下：{exc!r}")
        return None


def _save(
    runner: Any,
    *,
    task_id: str,
    state: str,
    result: Mapping[str, Any],
) -> Path | None:
    prepared_files = list(getattr(runner, "_prepared_files", None) or ())
    if not prepared_files:
        save_numbers(task_id, [])
        return None

    settings = getattr(runner, "_settings", None)
    pdf_settings = getattr(settings, "pdf", None)
    target_lang = str(
        getattr(pdf_settings, "target_lang", "")
        or getattr(settings, "target_lang", "")
        or ""
    )
    source_lang = str(getattr(settings, "source_lang", "auto") or "auto")
    assembled_maps = getattr(runner, "_assembled_page_maps", None)
    if not isinstance(assembled_maps, Mapping):
        assembled_maps = {}

    number_pages = []
    collect_numbers = is_enabled(SCAN_NUMBER_CONFIRM)
    total_pages = 0
    editable_pages = 0
    inplace_pages = 0
    babeldoc_pages = 0
    image_pages = 0
    other_uneditable_pages = 0

    ledger_files: list[dict[str, Any]] = []
    # 待写盘的页 manifest：(相对路径, 字节内容, file_key, page_number_str)
    pending_manifests: list[tuple[str, bytes, str, str]] = []
    # 待写盘的 BabelDOC 批次 JSON：(file_key, batch_id) -> (相对路径, 字节内容)
    pending_batches: dict[tuple[str, str], tuple[str, bytes]] = {}
    babeldoc_batch_cache: dict[tuple[str, str], tuple[bytes, dict[int, list[dict[str, Any]]], str]] = {}
    replay_files: dict[str, dict[str, Any]] = {}
    scene_profiles: list[str] = []

    for prepared in prepared_files:
        record = getattr(prepared, "record", None)
        if record is None:
            continue
        is_image_source = str(getattr(record, "source_type", "") or "") == SOURCE_TYPE_IMAGE
        pages = sorted(
            getattr(record, "pages", None) or (),
            key=lambda item: int(getattr(item, "page_number", 0) or 0),
        )
        file_page_count = 1 if is_image_source else max(int(getattr(record, "page_count", 0) or 0), len(pages))
        total_pages += file_page_count

        source_path = str(getattr(record, "source_path", "") or "")
        assembled_map = assembled_maps.get(source_path) if isinstance(assembled_maps.get(source_path), Mapping) else None

        editable_nums: list[int] = []
        image_nums: list[int] = []
        collected_pages: list[_CollectedPage] = []
        accounted = 0

        for page in pages:
            accounted += 1
            meta: Mapping[str, Any] = _runner_page_meta(runner, record, page)
            route = _detect_editable_route(record, page, meta)
            if route == ROUTE_BABELDOC:
                meta = _runner_babeldoc_meta(runner, record, prepared, page, babeldoc_batch_cache)
            collector = _PAGE_COLLECTORS.get(route) if route else None
            collected = (
                collector(record, prepared, page, meta, dict(assembled_map) if assembled_map else None)
                if collector is not None
                else None
            )
            if collected is not None:
                collected_pages.append(collected)
                editable_nums.append(collected.page_number)
                if collected.route == ROUTE_BABELDOC:
                    babeldoc_pages += 1
                else:
                    inplace_pages += 1
                if collected.scene_profile:
                    scene_profiles.append(collected.scene_profile)
                continue
            if _is_image_translation_page(record, page, meta):
                if collect_numbers and (numbers := number_page(runner, record, page)):
                    number_pages.append(numbers)
                image_nums.append(1 if is_image_source else int(getattr(page, "page_number", 1) or 1))
            else:
                other_uneditable_pages += 1

        if file_page_count > accounted:
            other_uneditable_pages += file_page_count - accounted

        editable_pages += len(editable_nums)
        image_pages += len(image_nums)

        if not collected_pages:
            continue

        fkey = file_key(source_path or getattr(record, "name", ""))
        is_screenshot_file = is_image_source and all(item.route == ROUTE_SCREENSHOT for item in collected_pages)
        output_path = (
            str(getattr(record, "translated_image_path", "") or "")
            if is_image_source
            else str(getattr(record, "translated_pdf_path", "") or "")
        )
        compressed_output_path = "" if is_image_source else str(getattr(record, "compressed_pdf_path", "") or "")
        source_sha = _safe_sha256(source_path)

        file_rows: list[dict[str, Any]] = []
        replay_pages: dict[str, dict[str, Any]] = {}
        file_babeldoc_batches: dict[str, dict[str, str]] = {}
        file_can_replay = bool(output_path)

        for item in collected_pages:
            file_rows.extend(item.rows)
            page_key = str(item.page_number)
            if item.route == ROUTE_BABELDOC:
                batch_relpath = f"{PDF_PAGES_DIR}/{fkey}/{BABELDOC_BATCHES_DIR}/{item.batch_id}.json"
                page_replay = dict(item.replay_meta)
                if page_replay.get("output_page_index") is None:
                    file_can_replay = False
                replay_pages[page_key] = page_replay
                file_babeldoc_batches[item.batch_id] = {"relpath": batch_relpath, "sha256": ""}
                pending_batches.setdefault((fkey, item.batch_id), (batch_relpath, item.batch_bytes))
            else:
                relpath = f"{PDF_PAGES_DIR}/{fkey}/page_{item.page_number:04d}/manifest.json"
                page_replay = {
                    **item.replay_meta,
                    "manifest_relpath": relpath,
                    "manifest_sha256": "",
                }
                if page_replay.get("output_page_index") is None:
                    file_can_replay = False
                replay_pages[page_key] = page_replay
                pending_manifests.append((relpath, item.manifest_bytes, fkey, page_key))

        ledger_files.append({
            "key": fkey,
            "name": str(getattr(record, "name", "") or Path(source_path).name),
            "relative_path": str(getattr(record, "relative_path", "") or getattr(record, "name", "")),
            "path": source_path,
            "output_path": output_path,
            "output_name": Path(output_path).name if output_path else "",
            "compressed_output_path": compressed_output_path,
            "source_sha256": source_sha,
            "page_count": file_page_count,
            "editable_page_numbers": sorted(editable_nums),
            "image_page_numbers": sorted(image_nums),
            "rows": file_rows,
        })

        if file_can_replay:
            rfile_entry: dict[str, Any] = {
                "source_type": ROUTE_SCREENSHOT if is_screenshot_file else "pdf",
                "source_path": source_path,
                "source_sha256": source_sha,
                "output_path": output_path,
                "compressed_output_path": compressed_output_path,
                "output_page_count": _resolve_output_page_count(
                    record, assembled_map, is_screenshot=is_screenshot_file
                ),
                "pages": replay_pages,
            }
            if not is_screenshot_file and (written := getattr(runner, "_outputs", None)):
                rfile_entry.update(output_slots.digests(written, record))
            if file_babeldoc_batches:
                rfile_entry["babeldoc_batches"] = file_babeldoc_batches
            bilingual_output_path = "" if is_image_source else str(getattr(record, "bilingual_pdf_path", "") or "")
            if bilingual_output_path:
                # 写回后双语对照版按同一份配对重拼，免得它停在改之前的译文上。
                rfile_entry["bilingual_output_path"] = bilingual_output_path
                rfile_entry["bilingual_source_path"] = str(
                    getattr(record, "source_copy_path", "") or source_path
                )
                rfile_entry["bilingual_drawn_pages"] = drawn_pages(record)
                rfile_entry["bookmark_titles"] = dict(getattr(record, "bookmark_titles", None) or {})
                rfile_entry["bilingual_page_pairs"] = [
                    list(pair)
                    for pair in bilingual_page_pairs(
                        getattr(record, "pages", []) or [],
                        (assembled_map or {}).get("page_output_indices") or {},
                        (assembled_map or {}).get("segment_output_ranges") or {},
                    )
                ]
            replay_files[fkey] = rfile_entry

    can_edit = editable_pages > 0 and bool(ledger_files)
    if (collect_numbers or can_edit) and (outputs := getattr(runner, "_outputs", None)):
        # The files may be changed again after a restart. What was written is known; do not look at the disk now.
        outputs.bind(delivered_path(task_id))
    try:
        if collect_numbers:
            runner._save_number_pages = partial(save_numbers, task_id)
            save_numbers(task_id, number_pages)
            # Also without numbers so far: a failed page gets its numbers when it is generated again.
            pdf_reopen.track(runner, task_id)
    except (OSError, ValueError) as exc:
        logger.warning(f"[PDF] 数字确认记录保存失败：{exc!r}")

    # 0 页可编辑文字页（例如纯图像 PDF / 全部原位失败）不产出可编辑台账
    if not can_edit:
        return None

    reason = ""
    if state not in _REWRITABLE_STATES:
        reason = f"state:{state}"
    elif not replay_files:
        reason = "output_missing"

    directory = task_dir(task_id)
    directory.mkdir(parents=True, exist_ok=True)

    # 先持久化每页 manifest.json、BabelDOC 批次 JSON 与 pdf_replay.json，最后原子写入 ledger.json
    if not reason:
        try:
            for relpath, raw_bytes, fkey, page_key in pending_manifests:
                if fkey not in replay_files:
                    continue
                dest = directory / relpath
                _atomic_write_bytes(dest, raw_bytes)
                replay_files[fkey]["pages"][page_key]["manifest_sha256"] = sha256_of(dest)

            for (fkey, batch_id), (relpath, raw_bytes) in pending_batches.items():
                if fkey not in replay_files:
                    continue
                dest = directory / relpath
                _atomic_write_bytes(dest, raw_bytes)
                replay_files[fkey]["babeldoc_batches"][batch_id]["sha256"] = sha256_of(dest)

            pdf_replay = {
                "schema_version": SCHEMA_VERSION,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "output_mode": str(
                    getattr(getattr(settings, "pdf_output", None), "output_mode", DEFAULT_OUTPUT_MODE)
                    or DEFAULT_OUTPUT_MODE
                ),
                "fallback_used": str(
                    getattr(getattr(runner, "_output_resolution", None), "fallback_used", "") or ""
                ),
                "metadata_parameters": _safe_metadata_parameters(settings),
                "render_settings": _render_settings_snapshot(settings, target_lang),
                "manifest_path": str(
                    result.get("manifest_path") or getattr(runner, "_finished_manifest_path", "") or ""
                ),
                "files": replay_files,
            }
            write_json(directory / PDF_REPLAY_NAME, pdf_replay)
            if getattr(runner, "_outputs", None):
                pdf_reopen.connect_slots(runner, task_id)
        except Exception as exc:  # noqa: BLE001 - 存不下就降级为只读查看
            logger.warning(f"[复核译文] PDF 写回记录存不下，这次任务只能查看：{exc!r}")
            reason = "replay_unsaved"

    pdf_scope: dict[str, Any] = {
        "total_pages": total_pages,
        "editable_pages": editable_pages,
        "image_pages": image_pages,
        "other_uneditable_pages": other_uneditable_pages,
        "supported_routes": list(SUPPORTED_ROUTES),
    }
    if babeldoc_pages > 0:
        pdf_scope["babeldoc_pages"] = babeldoc_pages
        pdf_scope["inplace_pages"] = inplace_pages

    ledger = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "surface": "pdf",
        "flow": PDF_FLOW,
        "target_lang": target_lang,
        "profile": _runner_profile(runner, scene_profiles),
        "created_at": time.time(),
        "output_dir": str(result.get("output_dir") or getattr(runner, "_finished_output_dir", "") or ""),
        "rewritable": not reason,
        "reason": reason,
        "pdf_scope": pdf_scope,
        "files": ledger_files,
        "rewrites": [],
    }
    write_json(directory / LEDGER_NAME, ledger)
    return directory


# ── 读取辅助（供 PR 2 写回引擎与测试复用）───────────────────


def load_pdf_replay(task_id: str) -> dict[str, Any] | None:
    """读取 ``pdf_replay.json``；不存在或损坏时返回 ``None``，被占用时抛 ``RecordBusyError``。"""
    try:
        return read_json(task_dir(task_id) / PDF_REPLAY_NAME, raise_busy=True)
    except ValueError:
        return None


def load_page_manifest(
    task_id: str,
    manifest_relpath: str,
    *,
    expected_sha256: str = "",
) -> dict[str, Any] | None:
    """读取并校验持久化到 ``pdf_pages/`` 下的单页 ``manifest.json``。"""
    try:
        base = task_dir(task_id).resolve()
    except ValueError:
        return None
    target = (base / manifest_relpath).resolve()
    if base not in target.parents:
        logger.warning(f"[复核译文] 拒绝读取台账目录外的 manifest：{manifest_relpath}")
        return None
    if not target.is_file():
        return None
    return read_json(target, raise_busy=True, expected_sha256=expected_sha256)


# ── 服务层校验与导出位置辅助（PR 3a；为 PR 4 预留路由校验扩展）────────

def _validate_babeldoc_row(row: Mapping[str, Any], value: str) -> str | None:
    from core.formats.pdf.pdf_reflow_core import validate_babeldoc_edit

    source = str(row.get("babeldoc_source") or row.get("source") or "")
    raw_style_ids = row.get("style_ids")
    allowed_style_ids = [str(s) for s in raw_style_ids] if isinstance(raw_style_ids, list) else None
    return validate_babeldoc_edit(source, value, allowed_style_ids=allowed_style_ids)


#: 按路由注册的编辑值校验器；返回空串 / ``None`` 表示放行，非空字符串为面向用户的错误提示。
#: ``babeldoc`` 严格拦截缺失/多余/残损 ``{v1}`` 占位符与非法 ``<style>`` 标记。
_ROUTE_VALUE_VALIDATORS: dict[str, Callable[[Mapping[str, Any], str], str | None]] = {
    ROUTE_BABELDOC: _validate_babeldoc_row,
}


def validate_edit_value(row: Mapping[str, Any], value: str) -> str | None:
    """保存单条 PDF 译文修改前的轻量校验挂钩。

    返回 ``None`` 表示校验通过；返回非空提示文本时由服务层拒绝保存。
    """
    route = str(row.get("route") or "").strip()
    validator = _ROUTE_VALUE_VALIDATORS.get(route)
    if validator is None:
        return None
    return validator(row, value) or None


def format_export_location(row: Mapping[str, Any]) -> str:
    """生成 PDF 复核译文 Excel 导出表的「位置」列文案。"""
    route = str(row.get("route") or "").strip()
    row_id = str(row.get("row_id") or "").strip()
    page = row.get("page")
    if route == ROUTE_SCREENSHOT:
        return f"图片文件 · {row_id}" if row_id else "图片文件"
    if page is not None and row_id:
        return f"第 {int(page)} 页 · {row_id}"
    if page is not None:
        return f"第 {int(page)} 页"
    return str(row.get("location") or row.get("key") or "")


def normalize_export_location(text: str) -> str:
    """规范化「位置」列文本，容忍用户编辑 Excel 时的空格与分隔符差异。"""
    cleaned = "".join(str(text or "").split())
    return cleaned.replace("•", "·").replace("・", "·").replace("|", "·").lower()
