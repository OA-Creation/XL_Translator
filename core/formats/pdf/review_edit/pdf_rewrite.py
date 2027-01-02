"""PDF 原位替换与截图原位「复核译文」无模型单页重渲染与局部页装订写回引擎（PR 2）。

核心原则：
1. **100% 无模型、无 OCR**：仅根据持久化在 ``<APP_DATA_DIR>/review-edits/<task_id>/`` 下的
   ``ledger.json``、``pdf_replay.json`` 与单页 ``manifest.json``，在纯临时目录调用
   ``core/pdf_vector/writeback.py`` + ``qa.py`` 重渲染真实发生文字变动的脏页；
   仅标「没问题（``CONFIRMED``）」的页跳过 PDF/PNG 重渲染与重装；
2. **基于现存输出 PDF 局部页替换装订**：按 ``0 .. output_page_count - 1`` 槽位遍历，
   未改页（图像翻译页、Word 页、BabelDOC 页、跳过页、未改原位页）从现存输出 PDF 原样导入，
   完全不依赖可被滚动清理的 ``logs/process/``；
3. **高清 + 压缩双文件原子事务与回滚**：覆盖前均在 ``previous/`` 留备份；先原子替换高清版，
   再原子替换压缩版；若压缩版替换失败，立即用备份回滚高清版，确保两份产物绝不失步；
4. **可扩展路由分派表 ``_PAGE_RENDERERS``**：当前注册 ``inplace`` 与 ``screenshot``，
   预留按路由批处理接口供 PR 4（``babeldoc``）接入同一轮局部装订与双文件原子提交。
"""

from __future__ import annotations

import copy
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, fields, replace
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger

from core.file_progress import file_progress_id
from core.drawing import FitSettings, default_fit_settings
from core.output_metadata import build_translation_metadata
from core.review_edit import history as review_history
from core.review_edit import memory as review_memory
from core.formats.pdf import pdf_reopen
from core.formats.pdf.pdf_annot_overlay import NAVIGATION_FAILED_NOTE, AnnotationGaps
from core.formats.pdf.pdf_navigation import Placement, carry
from core.formats.pdf.pdf_layers import (
    OLD_LAYERS_WARNING,
    apply_states,
    copy_page,
    layer_states,
    marked_source,
    restore_file,
    restore_then,
    same_name_warning,
)
from core.formats.pdf.review_edit import output_slots, pdf_ledger
from core.review_edit import store
from core.review_edit.number_choices import Changes, settle_changes
from core.formats.pdf.pdf_models import SCREENSHOT_INPLACE_NOTE, PdfFileRecord, PdfPageRecord, form_field_count
from core.formats.pdf.pdf_shared_objects import merge_identical_objects
from core.output_guard import Content, DeliveredOutputs, content_digest, replace_output
from core.review_edit.ledger import file_key as make_file_key
from core.formats.pdf.review_edit.pdf_ledger import (
    PDF_FLOW,
    ROUTE_BABELDOC,
    ROUTE_INPLACE,
    ROUTE_SCREENSHOT,
    load_page_manifest,
    load_pdf_replay,
    validate_edit_value,
)
from core.formats.pdf.pdf_review_positions import page_position as bookmark_page_position
from core.review_edit.rewrite import (
    RewriteError,
    RewriteOutcome,
    WrittenThenFailedError,
    _locked,
    drop_confirmed,
    written_then_failed,
)
from core.review_edit.store import CONFIRMED, KEEP_SOURCE

#: 写回跳过原因 → 面向用户的清晰中文说明（绝不把失败静默标成已更新）。
_SKIP_FAILURE_MESSAGES: dict[str, str] = {
    "no_fit": "修改后的译文空间放不下，这一条仍保留原文，请缩短译文",
    "layout_failed": "修改后的译文空间放不下，这一条仍保留原文，请缩短译文",
    "font_missing_glyph": "本机字体缺少修改译文中的字，这一条仍保留原文",
    "unsupported_script": "修改后的译文需要连写排版，暂不支持原位替换，这一条仍保留原文",
    "source_not_removable": "原文位于图片或不可安全擦除区域，这一条仍保留原文",
    "graphics_nearby": "擦掉原文会连带擦掉旁边的图形，这一条仍保留原文",
}
#: 改之前成品里就有译文的，写不进去时放回去的是那个译文，不是原文。
_RESTORED_MESSAGES: dict[str, str] = {
    "no_fit": "修改后的译文空间放不下，这一条仍是改之前的译文",
    "layout_failed": "修改后的译文空间放不下，这一条仍是改之前的译文",
    "font_missing_glyph": "本机字体缺少修改译文中的字，这一条仍是改之前的译文",
    "unsupported_script": "修改后的译文需要连写排版，暂不支持原位替换，这一条仍是改之前的译文",
}


@dataclass
class PdfRewriteOutcome(RewriteOutcome):
    """PDF 复核写回结构化结果（兼容 ``RewriteOutcome``，附带页级与行级警告）。"""

    #: ``{file_key: [已重渲染的 1-based 页码...]}``
    updated_pages: dict[str, list[int]] = field(default_factory=dict)
    overflow_count: int = 0
    skipped_count: int = 0
    warnings: list[dict[str, Any]] = field(default_factory=list)
    changed_count: int = 0
    edited_count: int = 0
    confirmed_count: int = 0
    manual_count: int = 0
    remembered: int = 0
    log_lines: list[str] = field(default_factory=list)


@dataclass
class PageRenderContext:
    """单文件内同一路由脏页的重渲染上下文（供 ``inplace`` / ``screenshot`` / 未来 ``babeldoc`` 共用）。"""

    task_id: str
    file_key: str
    ledger_file: Mapping[str, Any]
    replay: Mapping[str, Any]
    replay_file: Mapping[str, Any]
    dirty_pages: list[int]
    effective_edits: Mapping[str, str]
    pending_edits: Mapping[str, str]
    rows_by_key: Mapping[str, Mapping[str, Any]]
    work_dir: Path
    stop_requested: Callable[[], bool] | None = None
    #: 手改过、又标了「没问题」的行（这次的和以前的）：写进去了就不再列提示。
    settled: frozenset[str] = frozenset()


@dataclass
class RenderedPage:
    """单页无模型重渲染结果（路由无关，统一交给局部装订、回写与 Runner 同步）。"""

    page_number: int
    route: str
    output_page_index: int
    rendered_pdf: Path | None = None
    rendered_png: Path | None = None
    overflow_count: int = 0
    skipped_count: int = 0
    warnings: list[dict[str, Any]] = field(default_factory=list)
    #: ``{row_key: {"review", "reason", "kept", "issue", "failed_write", "skip_reason"}}``
    row_updates: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 这一页真的写进了译文的行。
    written_keys: set[str] = field(default_factory=set)
    #: 同步内存 ``PdfPageRecord`` 与 ``pdf_translation_manifest.json`` 用的页级统计。
    page_stats: dict[str, Any] = field(default_factory=dict)
    #: 过程目录中对应的单页产物路径（存在时原子覆写，防止后续图像页重生成冲回旧版）。
    process_artifact_path: str = ""
    process_artifact_field: str = ""
    output_width_px: int = 0
    output_height_px: int = 0


RouteRenderer = Callable[[PageRenderContext], dict[int, RenderedPage]]


@dataclass
class _PlannedFile:
    file_key: str
    ledger_file: dict[str, Any]
    rows_by_key: dict[str, dict[str, Any]]
    prev_applied: dict[str, str]
    pending: dict[str, str]
    effective_applied: dict[str, str]
    dirty_pages: list[int]
    confirmed_only_pages: list[int]
    #: 手改过的行又标了「没问题」：译文照旧，只是列着的提示（空间不足……）不再算。
    settled: set[str] = field(default_factory=set)


def _clip(text: str, limit: int = 40) -> str:
    compact = " ".join(str(text or "").split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _check_stop(stop_requested: Callable[[], bool] | None) -> None:
    if stop_requested is not None and stop_requested():
        raise RewriteError("写回已取消，输出文件没有改动。")


def _rendered_state(applied_value: str | None) -> tuple[str, ...]:
    """区分「是否影响 PDF/PNG 渲染文本」的状态：``None`` 与 ``CONFIRMED`` 均沿用原始模型译文。"""
    if applied_value is None or applied_value == CONFIRMED:
        return ("model",)
    if applied_value == KEEP_SOURCE:
        return ("keep_source",)
    return ("edit", str(applied_value))


def _row_pages(row: Mapping[str, Any]) -> list[int]:
    raw_pages = row.get("pages")
    if isinstance(raw_pages, list) and raw_pages:
        result = [int(p) for p in raw_pages if isinstance(p, int) or str(p).isdigit()]
        if result:
            return result
    page = row.get("page")
    return [int(page)] if page is not None else []


def _plan_pdf_edits(
    ledger: Mapping[str, Any],
    pending_edits: Mapping[str, Mapping[str, str]],
) -> list[_PlannedFile]:
    """合并历史已应用修改与本次待写回修改，拦截不可擦除行，并筛选最小脏页集合。"""
    plans: list[_PlannedFile] = []
    for entry in ledger.get("files") or []:
        fkey = str(entry.get("key") or "")
        rows = list(entry.get("rows") or [])
        rows_by_key = {str(row.get("key")): row for row in rows if row.get("key") is not None}
        prev_applied = {
            str(row["key"]): str(row["applied"])
            for row in rows
            if row.get("key") is not None and row.get("applied") is not None
        }
        pending = {
            str(k): str(v)
            for k, v in (pending_edits.get(fkey) or {}).items()
            if str(k) in rows_by_key
        }
        settled = {key for key, value in pending.items() if value == CONFIRMED and key in prev_applied}
        for row_key, value in pending.items():
            if value == CONFIRMED:  # 「没问题」不动译文：写回过的修改照旧（v11.4.2 及更早会存成这样）
                pending[row_key] = prev_applied.get(row_key, CONFIRMED)

        effective = dict(prev_applied)
        dirty_set: set[int] = set()
        touched_set: set[int] = set()

        for row_key, value in pending.items():
            row = rows_by_key[row_key]
            # 不可安全擦除的行仅允许标记「没问题」，禁止修改文本或改为保留原文
            if row.get("writable") is False and value != CONFIRMED:
                reason = str(row.get("reason") or "该处无法原位改写")
                location = str(row.get("location") or f"第 {row.get('page', '?')} 页")
                raise RewriteError(
                    f"{location}「{_clip(str(row.get('source') or ''), 30)}」不可原位改写（{reason}），无法写回。"
                )

            if value not in (CONFIRMED, KEEP_SOURCE):
                validation_error = validate_edit_value(row, value)
                if validation_error:
                    page_num = row.get("page")
                    prefix = f"第 {int(page_num)} 页：" if page_num is not None else ""
                    raise RewriteError(f"{prefix}{validation_error}")

            before_val = prev_applied.get(row_key)
            if value == row.get("translation"):
                effective.pop(row_key, None)
                after_val: str | None = None
            else:
                effective[row_key] = value
                after_val = value

            pages = _row_pages(row)
            touched_set.update(pages)
            if _rendered_state(before_val) != _rendered_state(after_val):
                dirty_set.update(pages)

        confirmed_only = sorted(touched_set - dirty_set)
        plans.append(
            _PlannedFile(
                file_key=fkey,
                ledger_file=entry,
                rows_by_key=rows_by_key,
                prev_applied=prev_applied,
                pending=pending,
                effective_applied=effective,
                dirty_pages=sorted(dirty_set),
                confirmed_only_pages=confirmed_only,
                settled=settled,
            )
        )
    return plans


def _pdf_page_texts(path: Path) -> list[str]:
    from core.formats.pdf.pdf_vector.common import fitz

    try:
        with fitz.open(path) as doc:
            return [page.get_text("text") for page in doc]
    except Exception as exc:
        raise RewriteError(f"无法读取输出 PDF「{path.name}」，可能已损坏或正被占用，无法写回。") from exc


def _misplaced(path: Path, digest: str, rfile: Mapping[str, Any], plan: _PlannedFile, compared: set[Path]) -> str:
    """为什么不能相信记录里的页序；空串表示可以。内容还是记录时的那份就直接相信，否则按页核对文字，并记进 ``compared``。"""
    if rfile.get(digest) and content_digest(path) == rfile[digest]:
        return ""
    compared.add(path)
    texts, expected = _pdf_page_texts(path), int(rfile.get("output_page_count") or 0)
    if len(texts) != expected:
        return f"现在有 {len(texts)} 页，记录是 {expected} 页"
    moved = output_slots.misplaced_page(texts, rfile, plan.rows_by_key, plan.pending, plan.dirty_pages)
    return "" if moved is None else f"第 {moved} 页的译文不在记录的位置，或者分不清是哪一页"


def _misplaced_advice(task_id: str, output_path: Path, rfile: Mapping[str, Any], *, can_regenerate: bool) -> str:
    """原因和办法。旧版软件做的任务没有摘要和写入记录，看不出是谁改的，不说是用户改的。"""
    written = store.delivered_path(task_id)
    if "output_digest" in rfile and written.is_file() and not DeliveredOutputs(written).digest(output_path):
        advice = "文件可能在翻译后手动改过。改过的话请把原来的文件放回原处再试。仍不行，请重新翻译这个文件。"
    else:
        advice = "可能是上次重新生成没写完就中断了，或者用旧版软件重新生成过。" + (
            "可以先把任意一页重新生成一次再试。仍不行，请重新翻译这个文件。" if can_regenerate else "请重新翻译这个文件。")
    return advice + "没写回的修改不会带到新任务，可以先用「导出 Excel」存下来。"


def _validate_dirty_files(
    task_id: str,
    plans: list[_PlannedFile],
    replay: Mapping[str, Any],
    live_runner: Any | None,
) -> tuple[set[str], set[Path]]:
    """写回前置校验：源文件摘要、输出文件存在与页序、文件占用锁、以及脏页 manifest 完整性。

    返回压缩版不能写的文件（它打不开，或者和高清版不是同一次生成的，页序可能不同），以及凭文字核对放行的成品。"""
    outdated: set[str] = set()
    compared: set[Path] = set()
    replay_files = replay.get("files") or {}
    for plan in plans:
        if not plan.dirty_pages:
            continue
        fkey = plan.file_key
        rfile = replay_files.get(fkey)
        name = str(plan.ledger_file.get("name") or fkey)
        if not isinstance(rfile, Mapping):
            raise RewriteError(f"「{name}」缺少写回元数据，无法写回。请重新翻译该文件。")

        source_path = Path(str(rfile.get("source_path") or plan.ledger_file.get("path") or ""))
        if not source_path.is_file():
            raise RewriteError(f"找不到原文件「{name}」，可能已被移动或删除，无法写回。")
        expected_sha = str(rfile.get("source_sha256") or plan.ledger_file.get("source_sha256") or "")
        if expected_sha and store.sha256_of(source_path) != expected_sha:
            raise RewriteError(f"原文件「{name}」在翻译之后改过，译文记录已经对不上。请重新翻译这个文件。")

        output_path = Path(str(rfile.get("output_path") or plan.ledger_file.get("output_path") or ""))
        if not output_path.parent.is_dir():
            raise RewriteError(f"「{name}」的译文所在文件夹已被移动或删除，无法写回。")
        if not output_path.is_file():
            raise RewriteError(f"找不到输出文件「{output_path.name}」，可能已被移动或删除，无法写回。")
        if _locked(output_path):
            raise RewriteError(f"「{output_path.name}」正被 PDF 阅读器或其他程序打开，请先关掉它再写回。")

        source_type = str(rfile.get("source_type") or "pdf")
        expected_pages = int(rfile.get("output_page_count") or 0)
        if source_type != ROUTE_SCREENSHOT:
            if expected_pages <= 0:
                raise RewriteError(f"「{name}」的输出页数记录缺失，无法写回。请重新翻译。")
            if problem := _misplaced(output_path, "output_digest", rfile, plan, compared):
                advice = _misplaced_advice(
                    task_id, output_path, rfile,
                    can_regenerate=live_runner is not None and live_runner.can_regenerate(source_path))
                raise RewriteError(
                    f"「{output_path.name}」和翻译记录对不上：{problem}。{advice}为避免写到别的页上，这次没有写回，输出文件没有改动。")
            comp_text = str(
                rfile.get("compressed_output_path") or plan.ledger_file.get("compressed_output_path") or ""
            )
            comp_path = Path(comp_text) if comp_text else None
            if comp_path is not None and comp_path.is_file():
                try:
                    skip = rfile.get("compressed_digest", "") is None or bool(
                        _misplaced(comp_path, "compressed_digest", rfile, plan, compared))
                except RewriteError:  # unreadable: leave it alone, unless closing another program is all it takes
                    skip = not _locked(comp_path)
                if skip:
                    outdated.add(fkey)
                elif _locked(comp_path):
                    raise RewriteError(f"「{comp_path.name}」正被 PDF 阅读器或其他程序打开，请先关掉它再写回。")

        replay_pages = rfile.get("pages") or {}
        babeldoc_dirty_pages: list[int] = []
        for page_number in plan.dirty_pages:
            page_meta = replay_pages.get(str(page_number))
            if not isinstance(page_meta, Mapping):
                raise RewriteError(f"「{name}」第 {page_number} 页缺少写回记录，无法写回。请重新翻译。")
            route = str(page_meta.get("route") or "")
            if route not in _PAGE_RENDERERS:
                raise RewriteError(f"「{name}」第 {page_number} 页的路由（{route or '未知'}）暂不支持无模型写回。")
            out_idx = page_meta.get("output_page_index")
            if not isinstance(out_idx, int) or out_idx < 0 or (expected_pages > 0 and out_idx >= expected_pages):
                raise RewriteError(f"「{name}」第 {page_number} 页的输出页码映射无效，无法写回。请重新翻译。")
            if route in (ROUTE_INPLACE, ROUTE_SCREENSHOT):
                relpath = str(page_meta.get("manifest_relpath") or "")
                manifest_sha = str(page_meta.get("manifest_sha256") or "")
                manifest = load_page_manifest(task_id, relpath, expected_sha256=manifest_sha) if relpath else None
                if manifest is None or not isinstance(manifest.get("rows"), list):
                    raise RewriteError(
                        f"「{name}」第 {page_number} 页的译文记录已缺失或损坏，无法写回。请重新翻译。"
                    )
            elif route == ROUTE_BABELDOC:
                babeldoc_dirty_pages.append(page_number)

        if babeldoc_dirty_pages and _PAGE_RENDERERS.get(ROUTE_BABELDOC) is _render_babeldoc_pages:
            from core.formats.pdf.review_edit.pdf_babeldoc_rewrite import validate_babeldoc_preflight

            all_routes = {
                str(pm.get("route") or "")
                for rf in replay_files.values()
                if isinstance(rf, Mapping)
                for pm in (rf.get("pages") or {}).values()
                if isinstance(pm, Mapping)
            }
            is_mixed_task = any(r and r != ROUTE_BABELDOC for r in all_routes)
            validate_babeldoc_preflight(
                task_id,
                rfile,
                babeldoc_dirty_pages,
                file_name=name,
                is_mixed_task=is_mixed_task,
            )
    return outdated, compared


# ── 单页无模型重渲染（inplace / screenshot，预留 babeldoc 扩展）───────


def _build_render_params(
    replay: Mapping[str, Any],
) -> tuple[str, Any, Any, str]:
    from core.formats.pdf.pdf_vector.fonts import FontSet

    target_lang = str(replay.get("target_lang") or "zh")
    render_settings = replay.get("render_settings") or {}
    font_style = str(render_settings.get("font_style") or "sans")
    overflow_policy = str(render_settings.get("overflow_policy") or "write_translation")
    default_fit = default_fit_settings(target_lang)
    fit_raw = render_settings.get("fit") or {}
    fit = FitSettings(
        default_scale=float(fit_raw.get("default_scale", default_fit.default_scale)),
        min_scale=float(fit_raw.get("min_scale", default_fit.min_scale)),
    ).normalized()
    fonts = FontSet(target_lang, font_style)
    return target_lang, fonts, fit, overflow_policy


def _apply_edits_to_manifest_rows(
    rows: list[dict[str, Any]],
    *,
    page_number: int,
    effective_edits: Mapping[str, str],
) -> tuple[set[str], set[str]]:
    """按已生效编辑（历史 ``applied`` 合并本次 ``edits``）原地更新临时副本 ``manifest.rows``。

    返回 ``(manual_write_ids, dismissed_ids)``：
    - ``manual_write_ids``：用户改为新译文（且与原文不同）期待写入 PDF 的 ``row_id`` 集合；
    - ``dismissed_ids``：用户标「没问题（``CONFIRMED``）」或手动「保留原文（``KEEP_SOURCE``）」的 ``row_id`` 集合。
    """
    manual_write_ids: set[str] = set()
    dismissed_ids: set[str] = set()
    for row in rows:
        row_id = str(row.get("id") or "")
        if not row_id:
            continue
        row_key = f"p{page_number}:{row_id}"
        if row_key not in effective_edits:
            continue
        value = effective_edits[row_key]
        row.pop("key_info_review", None)
        if value == CONFIRMED:
            dismissed_ids.add(row_id)
            continue
        source_text = str(row.get("source_text") or "")
        if value == KEEP_SOURCE or str(value).strip() == source_text.strip():
            row["decision"] = "keep_source"
            row["translation"] = source_text
            row["decision_reason"] = "manual_keep_source"
            row["translation_source"] = "manual"
            row.pop("term_review", None)
            row.pop("review_note", None)
            dismissed_ids.add(row_id)
            continue
        row["decision"] = "write"
        row["translation"] = str(value)
        row["decision_reason"] = "manual_edit"
        row["translation_source"] = "manual"
        row.pop("term_review", None)
        row.pop("review_note", None)
        manual_write_ids.add(row_id)
    return manual_write_ids, dismissed_ids


def _format_inplace_page_message(
    *,
    written: int,
    kept: int,
    review: int,
    overflow: int,
    untranslated: int,
    term_review: int,
    review_draft: int,
    review_items: list[dict[str, Any]],
    is_screenshot: bool,
) -> str:
    if is_screenshot:
        note = f"{SCREENSHOT_INPLACE_NOTE} {written} 处"
        if review:
            note += f"，{review} 处认不准保留原文"
        return note
    busy = sum(1 for item in review_items if item.get("kind") == "busy_background")
    form = form_field_count(review_items)
    message = (
        f"已替换 {written} 处，数字和编号等 {kept} 处不需要翻译，"
        f"{review - busy - form} 处认不准保留原文"
    )
    if busy:
        message += f"；{busy} 处压在图片、印章、手写或色块边上，没有盖住原文，需复核"
    if form:
        message += f"；{form} 处表单里填的内容没有翻译"
    if overflow:
        message += f"；{overflow} 处空间不足仍写入译文，需复核"
    if untranslated:
        message += f"；{untranslated} 处未获得译文，需复核"
    if term_review:
        message += f"；{term_review} 处未采用记忆库中的设定译法，需复核"
    if review_draft:
        message += f"；{review_draft} 处复查未通过、已写入最后一版译文，需复核"
    return message


def _collect_vector_page_feedback(
    *,
    rows: list[dict[str, Any]],
    rep: Mapping[str, Any],
    harmful: set[str],
    page_number: int,
    route: str,
    location: str,
    rows_by_key: Mapping[str, Mapping[str, Any]],
    pending_edits: Mapping[str, str],
    manual_write_ids: set[str],
    dismissed_ids: set[str],
) -> tuple[int, int, list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    """解析单页 ``writeback.json``，汇总溢出/跳过警告、行级刷新状态、页级统计（``listed`` 是每行列着的提示）。"""
    from core.formats.pdf.pdf_vector.runner import reason_text, row_review_items

    is_screenshot = route == ROUTE_SCREENSHOT
    written_by_id: dict[str, Mapping[str, Any]] = {
        str(item["id"]): item
        for item in rep.get("written") or []
        if isinstance(item, Mapping) and item.get("id") is not None
    }
    skipped_by_id: dict[str, str] = {
        str(item["id"]): str(item.get("reason") or "")
        for item in rep.get("skipped") or []
        if isinstance(item, Mapping) and item.get("id") is not None
    }

    overflow_count = 0
    skipped_count = 0
    warnings: list[dict[str, Any]] = []
    row_updates: dict[str, dict[str, Any]] = {}

    for row in rows:
        row_id = str(row.get("id") or "")
        if not row_id:
            continue
        row_key = f"p{page_number}:{row_id}"
        orig_ledger_row = rows_by_key.get(row_key) or {}
        orig_position = (
            dict(orig_ledger_row["issue"]["position"])
            if isinstance(orig_ledger_row.get("issue"), Mapping)
            and isinstance(orig_ledger_row["issue"].get("position"), Mapping)
            else {"kind": "page", "page": page_number}
        )
        source_text = str(row.get("source_text") or "")
        written_entry = written_by_id.get(row_id)
        is_written = written_entry is not None
        skip_reason = skipped_by_id.get(row_id, "")
        if row_id in harmful and not skip_reason:
            skip_reason = "graphics_nearby"
        is_overflow = is_written and str(written_entry.get("fit") or "") == "overflow"
        pending_val = pending_edits.get(row_key)
        is_pending_text_edit = (
            pending_val is not None
            and pending_val not in (CONFIRMED, KEEP_SOURCE)
            and pending_val != orig_ledger_row.get("translation")
            and str(pending_val).strip() != source_text.strip()
        )
        intended_write = (row_id in manual_write_ids) or (
            row.get("decision") == "write"
            and str(row.get("translation") or "").strip() != source_text.strip()
        )

        # 1) 期待写入却被写回器跳过（no_fit / font_missing_glyph / unsupported_script / graphics_nearby 等）
        if (intended_write or row_id in harmful) and not is_written and skip_reason in _SKIP_FAILURE_MESSAGES:
            msg = _SKIP_FAILURE_MESSAGES[skip_reason]
            skipped_count += 1
            warnings.append(
                {
                    "kind": skip_reason,
                    "page": page_number,
                    "row_key": row_key,
                    "source": source_text,
                    "edited": is_pending_text_edit,
                    "message": f"{location}：{msg}",
                }
            )
            issue_kind = "graphics_nearby" if skip_reason == "graphics_nearby" else "skipped"
            row_updates[row_key] = {
                "failed_write": is_pending_text_edit,
                "skip_reason": skip_reason,
                "review": True,
                "kept": True,
                "reason": msg,
                "issue": {
                    "location_label": location,
                    "position": orig_position,
                    "problem": msg,
                    "kind": issue_kind,
                },
            }
            continue

        # 2) 已写入但空间不足溢出
        if is_overflow and row_id not in dismissed_ids:
            overflow_count += 1
            overflow_msg = reason_text("overflow")
            warnings.append(
                {
                    "kind": "overflow",
                    "page": page_number,
                    "row_key": row_key,
                    "source": source_text,
                    "edited": is_pending_text_edit,
                    "message": f"{location}有译文空间偏紧，已缩小或溢出写入，建议打开检查",
                }
            )
            row_updates[row_key] = {
                "failed_write": False,
                "skip_reason": "",
                "review": True,
                "kept": False,
                "reason": overflow_msg,
                "issue": {
                    "location_label": location,
                    "position": orig_position,
                    "problem": overflow_msg,
                    "kind": "overflow",
                },
            }
            if row.get("key_info_review"):
                fresh = pdf_ledger._build_manifest_rows(
                    {"rows": [row]}, {"written": [written_entry]}, page_number=page_number,
                    route=route, location=location, position=orig_position,
                )[0]
                row_updates[row_key].update(reason=fresh["reason"], issue=fresh["issue"])
            continue

        # 3) 正常写入或手动保留原文或撤回到模型译文：同步最新 kept / review / reason
        if row_key in pending_edits:
            if pending_val == KEEP_SOURCE or (
                pending_val is not None
                and pending_val != CONFIRMED
                and str(pending_val).strip() == source_text.strip()
            ):
                row_updates[row_key] = {
                    "failed_write": False,
                    "skip_reason": "",
                    "kept": True,
                    "preserve_flagged": True,
                }
            elif pending_val == orig_ledger_row.get("translation"):
                # 撤回为模型原译文：根据本次真实写回结果重算复核状态
                rebuilt = pdf_ledger._build_manifest_rows(
                    {"rows": [row]},
                    rep,
                    page_number=page_number,
                    route=route,
                    location=location,
                    position=orig_position,
                )
                if rebuilt:
                    fresh = rebuilt[0]
                    row_updates[row_key] = {
                        "failed_write": False,
                        "skip_reason": "",
                        "review": bool(fresh["review"]),
                        "kept": bool(fresh["kept"]),
                        "reason": str(fresh["reason"] or ""),
                        "issue": fresh["issue"],
                    }
            elif pending_val == CONFIRMED:
                row_updates[row_key] = {
                    "failed_write": False,
                    "skip_reason": "",
                    "kept": not is_written,
                    "preserve_flagged": True,
                }
            elif is_written:
                row_updates[row_key] = {
                    "failed_write": False,
                    "skip_reason": "",
                    "kept": False,
                    "preserve_flagged": True,
                }

    # 重算该页的 PdfPageRecord 统计（对齐 core/pdf_vector/runner.py，并排除用户已确认/手动保留原文的项）
    decided_write = {
        str(r["id"])
        for r in rows
        if r.get("decision") == "write"
        and str(r.get("translation") or "").strip() != str(r.get("source_text") or "").strip()
    }
    written_ids = set(written_by_id)
    missing = {
        str(r["id"])
        for r in rows
        if r.get("decision") == "review"
        and r.get("decision_reason") == "model_missing"
        and str(r["id"]) not in dismissed_ids
    }
    # 每一行的提示原样记下来：这一页的统计用它，也随行存进台账（listed），以后只标「没问题」时直接读。
    listed: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        rid = str(r["id"])
        if rid in dismissed_ids:
            continue
        row_key = f"p{page_number}:{rid}"
        entry = written_by_id.get(rid)
        if entry is None and r.get("decision") == "write" and rid not in decided_write:
            items = []  # 译文和原文一样，本来就不用写
        else:
            items = row_review_items(r, fit=None if entry is None else str(entry.get("fit") or ""),
                                     skip_reason=skipped_by_id.get(rid, ""))
        kept_hint = (rows_by_key.get(row_key) or {}).get("kept_hint")
        if kept_hint and entry is None and rid in manual_write_ids:
            # 用户填的译文（这次的或以前的）没写进去，成品里还是原文：照旧是原来那条提示
            items = [dict(kept_hint)]
            if kept_hint.get("kind") == "untranslated":
                missing.add(rid)
                decided_write.discard(rid)
            else:
                decided_write.add(rid)
        listed[row_key] = items
    # 先列没写进去的，再列写进去了还要看的
    in_order = sorted(listed, key=lambda key: key.partition(":")[2] in written_ids)
    review_items = [item for key in in_order for item in listed[key]]
    kinds = [item.get("kind") for item in review_items]
    term_review_count = kinds.count("term")
    review_draft_count = kinds.count("review_draft")
    overflow_written_count = kinds.count("overflow")

    review_other = sum(
        1
        for r in rows
        if r.get("decision") == "review"
        and str(r["id"]) not in dismissed_ids
        and str(r["id"]) not in missing
    )
    not_written = sum(1 for rid in (decided_write - written_ids) if rid not in dismissed_ids)
    inplace_written = len(written_ids)
    inplace_kept = sum(1 for r in rows if r.get("decision") == "keep_source")
    inplace_review = review_other + not_written
    inplace_untranslated = len(missing)
    inplace_message = _format_inplace_page_message(
        written=inplace_written,
        kept=inplace_kept,
        review=inplace_review,
        overflow=overflow_written_count,
        untranslated=inplace_untranslated,
        term_review=term_review_count,
        review_draft=review_draft_count,
        review_items=review_items,
        is_screenshot=is_screenshot,
    )
    page_stats = {
        "inplace_written": inplace_written,
        "inplace_kept": inplace_kept,
        "inplace_review": inplace_review,
        "inplace_overflow": overflow_written_count,
        "inplace_untranslated": inplace_untranslated,
        "inplace_term_review": term_review_count,
        "inplace_review_items": review_items,
        "inplace_message": inplace_message,
        "listed": listed,
        "is_screenshot": is_screenshot,
    }
    return overflow_count, skipped_count, warnings, row_updates, page_stats


def _render_vector_route_pages(ctx: PageRenderContext, *, route: str) -> dict[int, RenderedPage]:
    """渲染 ``inplace`` 或 ``screenshot`` 路由下的所有脏页（纯临时目录，不调模型、不跑 OCR）。"""
    from core.formats.pdf.pdf_vector import qa, writeback
    from core.formats.pdf.pdf_vector.common import fitz, write_json
    from core.formats.pdf.pdf_vector.runner import _qa_reason, _rows_that_removed_graphics
    from core.formats.pdf.pdf_vector.user_unit import modernize_manifest, put_user_unit, take_user_unit

    is_screenshot = route == ROUTE_SCREENSHOT
    source_path = Path(str(ctx.replay_file.get("source_path") or ctx.ledger_file.get("path") or ""))
    replay_pages = ctx.replay_file.get("pages") or {}
    _target_lang, fonts, fit, overflow_policy = _build_render_params(ctx.replay)
    rendered: dict[int, RenderedPage] = {}

    for page_number in ctx.dirty_pages:
        _check_stop(ctx.stop_requested)
        page_meta = replay_pages[str(page_number)]
        manifest_relpath = str(page_meta.get("manifest_relpath") or "")
        manifest_sha = str(page_meta.get("manifest_sha256") or "")
        raw_manifest = load_page_manifest(ctx.task_id, manifest_relpath, expected_sha256=manifest_sha)
        if raw_manifest is None or not isinstance(raw_manifest.get("rows"), list):
            raise RewriteError(f"第 {page_number} 页的译文记录已缺失或损坏，无法写回。请重新翻译。")

        manifest_data = copy.deepcopy(raw_manifest)
        rows: list[dict[str, Any]] = manifest_data["rows"]
        manual_write_ids, dismissed_ids = _apply_edits_to_manifest_rows(
            rows,
            page_number=page_number,
            effective_edits=ctx.effective_edits,
        )

        page_work = ctx.work_dir / f"{route}_page_{page_number:04d}"
        page_work.mkdir(parents=True, exist_ok=True)
        page_pdf = page_work / "page.pdf"
        source_size: tuple[int, int] = (0, 0)

        if is_screenshot:
            from core.formats.pdf.pdf_screenshot import wrap_image_as_pdf

            source_size = wrap_image_as_pdf(source_path, page_pdf)
        else:
            source_page_index = int(page_meta.get("source_page_index", max(0, page_number - 1)))
            with fitz.open(source_path) as src_doc:
                if source_page_index < 0 or source_page_index >= len(src_doc):
                    raise RewriteError(f"原文件找不到第 {page_number} 页，无法写回。")
                one = fitz.open()
                try:
                    copy_page(src_doc, source_page_index, one)
                    one.save(page_pdf)
                finally:
                    one.close()

        manifest_path = page_work / "manifest.json"
        out_pdf = page_work / "page_inplace.pdf"
        preview_png = page_work / "preview.png"
        report_path = page_work / "writeback.json"
        qa_path = page_work / "qa.json"
        ledger_csv = page_work / "ledger.csv"
        user_unit = 1.0 if is_screenshot else take_user_unit(page_pdf)
        modernize_manifest(manifest_data, user_unit)
        paint_raster = bool(page_meta.get("paint_raster", is_screenshot))
        keep_busy = paint_raster and not is_screenshot  # 扫描页：压在印章、照片上的行和任务里一样不盖
        dpi = float(manifest_data.get("dpi", 200))

        write_json(manifest_path, manifest_data)
        rep = writeback.run(
            page_pdf,
            manifest_path,
            out_pdf,
            preview_png,
            report_path,
            fonts=fonts,
            fit=fit,
            overflow_policy=overflow_policy,
            paint_raster=paint_raster,
            keep_busy=keep_busy,
        )
        check = qa.run(page_pdf, out_pdf, manifest_path, report_path, qa_path, ledger_csv, dpi=dpi)
        harmful = _rows_that_removed_graphics(page_pdf, rows, rep, check, dpi)
        if harmful:
            for row in rows:
                if row.get("id") in harmful:
                    row.update(
                        decision="keep_source",
                        decision_reason="graphics_nearby",
                        translation=row.get("source_text", ""),
                    )
            write_json(manifest_path, manifest_data)
            rep = writeback.run(
                page_pdf,
                manifest_path,
                out_pdf,
                preview_png,
                report_path,
                fonts=fonts,
                fit=fit,
                overflow_policy=overflow_policy,
                paint_raster=paint_raster,
                keep_busy=keep_busy,
            )
            check = qa.run(page_pdf, out_pdf, manifest_path, report_path, qa_path, ledger_csv, dpi=dpi)

        if check.get("status") != "pass":
            reason = _qa_reason(check)
            page_label = "图片" if is_screenshot else f"第 {page_number} 页"
            raise RewriteError(
                f"{page_label}重渲染自检未通过（{reason}），为保护文件安全已取消更新，输出文件未改动。"
            )
        put_user_unit(out_pdf, user_unit)

        rendered_png: Path | None = None
        out_w, out_h = 0, 0
        if is_screenshot:
            from core.formats.pdf.pdf_screenshot import render_pdf_png

            rendered_png = page_work / "screenshot_inplace.png"
            out_w, out_h = render_pdf_png(out_pdf, rendered_png, source_size)

        location = "图片文件" if is_screenshot else f"第 {page_number} 页"
        written_keys = {f"p{page_number}:{item['id']}" for item in rep.get("written") or []}
        overflow_count, skipped_count, warnings, row_updates, page_stats = _collect_vector_page_feedback(
            rows=rows,
            rep=rep,
            harmful=harmful,
            page_number=page_number,
            route=route,
            location=location,
            rows_by_key=ctx.rows_by_key,
            pending_edits=ctx.pending_edits,
            manual_write_ids=manual_write_ids,
            # 没写进去的不算：成品里不是用户看过的那个译文，提示要留着
            dismissed_ids=dismissed_ids | {key.partition(":")[2] for key in written_keys & ctx.settled},
        )
        rendered[page_number] = RenderedPage(
            page_number=page_number,
            route=route,
            output_page_index=int(page_meta["output_page_index"]),
            rendered_pdf=None if is_screenshot else out_pdf,
            rendered_png=rendered_png,
            overflow_count=overflow_count,
            skipped_count=skipped_count,
            warnings=warnings,
            row_updates=row_updates,
            written_keys=written_keys,
            page_stats=page_stats,
            process_artifact_path=str(page_meta.get("inplace_pdf_path") or ""),
            process_artifact_field="inplace_pdf_path",
            output_width_px=out_w,
            output_height_px=out_h,
        )
    return rendered


def _render_and_restore(renderer: RouteRenderer, ctx: PageRenderContext, prev_applied: Mapping[str, str]
                        ) -> dict[int, RenderedPage]:
    """画页。改后的译文写不进去、改之前成品里有译文的，用改之前的再画一次：成品和复核页显示的一致，也不丢译文。"""
    rendered = renderer(ctx)
    given_up: dict[str, dict[str, Any]] = {}
    while True:
        failed = {
            key: (number, update)
            for number, page in rendered.items() for key, update in page.row_updates.items()
            if update.get("failed_write") and key not in given_up
            and (not ctx.rows_by_key[key].get("kept") or prev_applied.get(key, CONFIRMED) != CONFIRMED)
        }
        if not failed:
            return rendered
        _check_stop(ctx.stop_requested)
        given_up.update({key: update for key, (_number, update) in failed.items()})
        numbers = {number for number, _update in failed.values()}
        old_warnings = {
            number: [item for item in rendered[number].warnings if item.get("row_key") in given_up] for number in numbers}
        again = renderer(replace(
            ctx, dirty_pages=sorted(numbers), work_dir=ctx.work_dir / f"restore_{len(given_up)}",
            pending_edits={key: value for key, value in ctx.pending_edits.items() if key not in given_up},
            effective_edits={**{key: value for key, value in ctx.effective_edits.items() if key not in given_up},
                             **{key: prev_applied[key] for key in given_up if key in prev_applied}},
        ))
        for number, page in again.items():
            own = {str(item["row_key"]) for item in old_warnings[number]}
            page.warnings = [item for item in page.warnings if item.get("row_key") not in own]
            for item in old_warnings[number]:
                key, update = str(item["row_key"]), dict(given_up[str(item["row_key"])])
                message = _RESTORED_MESSAGES.get(str(update["skip_reason"]))
                if message and key in page.written_keys:
                    item = {**item, "message": str(item["message"]).replace(update["reason"], message)}
                    update.update(kept=False, reason=message, issue={**update["issue"], "problem": message})
                page.warnings.append(item)
                page.row_updates[key] = update
            page.skipped_count = sum(1 for item in page.warnings if item.get("kind") in _SKIP_FAILURE_MESSAGES)
            page.overflow_count = sum(1 for item in page.warnings if item.get("kind") == "overflow")
        rendered.update(again)


def _render_inplace_pages(ctx: PageRenderContext) -> dict[int, RenderedPage]:
    return _render_vector_route_pages(ctx, route=ROUTE_INPLACE)


def _render_screenshot_pages(ctx: PageRenderContext) -> dict[int, RenderedPage]:
    return _render_vector_route_pages(ctx, route=ROUTE_SCREENSHOT)


def _render_babeldoc_pages(ctx: PageRenderContext) -> dict[int, RenderedPage]:
    from core.formats.pdf.review_edit.pdf_babeldoc_rewrite import render_babeldoc_pages

    return render_babeldoc_pages(ctx)


#: 可扩展路由重渲染分派表（原位替换、截图原位、段落重排 BabelDOC 共用同一装订与原子提交事务）。
_PAGE_RENDERERS: dict[str, RouteRenderer] = {
    ROUTE_INPLACE: _render_inplace_pages,
    ROUTE_SCREENSHOT: _render_screenshot_pages,
    ROUTE_BABELDOC: _render_babeldoc_pages,
}


def register_page_renderer(route: str, renderer: RouteRenderer) -> None:
    """注册或替换某 PDF 路由的无模型重渲染器（供 PR 4 段落重排等扩展路由接入）。"""
    _PAGE_RENDERERS[str(route)] = renderer


# ── 局部页替换装订与双文件原子事务 ───────────────────────────────────


def _assemble_partial_pdf(
    existing_pdf: Path,
    replacements: Mapping[int, Path],
    *,
    expected_page_count: int,
    staged_pdf: Path,
    source_pdf: Path | None = None,
    warnings: list[dict[str, Any]] | None = None,
) -> Content:
    """基于现存输出 PDF 按槽位仅替换脏页，其余页 100% 原样保留，再合并重复字体对象。

    返回读进来的那份内容（先复制到临时目录，摘要和装订用的是同一份）：用户在其余页上的批注会跟着进来，结果不能当成全是本软件写的。

    图层开关以这份输出现在的目录为准（用户可能在阅读器里改过），新换的页也照它，同名的图层按编号对；旧版本的输出没有目录，从原文 ``source_pdf`` 取。"""
    from core.formats.pdf.pdf_vector.common import fitz

    staged_pdf.parent.mkdir(parents=True, exist_ok=True)
    private = staged_pdf.with_suffix(".base.pdf")
    shutil.copyfile(existing_pdf, private)
    # The state is read last: saved again since, it matches no content that was ever there and passes for unknown.
    base = Content.at(os.stat(existing_pdf), content_digest(private))
    with fitz.open(private) as base_doc:
        if len(base_doc) != expected_page_count:
            raise RewriteError(
                f"输出 PDF「{existing_pdf.name}」页数发生变化（当前 {len(base_doc)} 页，"
                f"记录 {expected_page_count} 页），已取消更新。"
            )
        states = layer_states(base_doc)
        unsure: set[str] = set()
        out_doc = fitz.open()
        try:
            for slot in range(expected_page_count):
                replacement = replacements.get(slot)
                if replacement is not None:
                    with fitz.open(replacement) as rep_doc:
                        if len(rep_doc) != 1:
                            raise RewriteError(f"第 {slot + 1} 槽位重渲染结果页数异常（{len(rep_doc)} 页）。")
                        unsure |= apply_states(rep_doc, states)[1]
                        out_doc.insert_pdf(rep_doc, from_page=0, to_page=0)
                else:
                    out_doc.insert_pdf(base_doc, from_page=slot, to_page=slot)
            out_doc.save(staged_pdf)
        finally:
            out_doc.close()
    merge_identical_objects(staged_pdf)
    from_source = not states and source_pdf is not None
    if from_source:
        states = layer_states(source_pdf)
    adopted, more = restore_file(staged_pdf, states)
    unsure |= more
    if adopted and from_source and warnings is not None:
        warnings.append({"kind": "old_layers", "message": f"{existing_pdf.name}：{OLD_LAYERS_WARNING}"})
    if unsure and warnings is not None:
        warnings.append({"kind": "same_name_layers", "message": f"{existing_pdf.name}：{same_name_warning(unsure)}"})
    # 逐页拷的这一份没有书签和页间的链接：照改之前的那份补上，用户自己加的也在里面
    if (not carry(staged_pdf, [(private, [Placement(slot, slot) for slot in range(expected_page_count)])])
            and warnings is not None):
        warnings.append({"kind": "navigation", "message": f"{existing_pdf.name}：{NAVIGATION_FAILED_NOTE}"})
    try:
        private.unlink()
    except OSError as exc:  # the task's temporary folder is removed as a whole later
        logger.debug(f"[复核译文] 装订用的临时副本稍后再清理：{exc!r}")
    return base


def _undo_replaced(task_id: str, before: Mapping[Path, str], cause: BaseException) -> RewriteError:
    """按恢复记录退回，返回给用户看的话。退不回的留在记录里，下次写回、单页重画或启动时先退它。

    ``before``：这次要换的成品和它们上一版的内容摘要。报错的那一份也查：网络盘可能换好了才断开。"""
    try:
        settle_changes(task_id)
    except (OSError, ValueError) as exc:
        logger.error(f"[复核译文] 写回中止后没能全部退回，下次再试：{exc!r}")
    # 看磁盘上的内容：读不出来（例如移动硬盘断开了）也不能说已经退回。
    left = [path.name for path, digest in before.items() if not digest or content_digest(path) != digest]
    if left:
        return RewriteError(
            f"写回没有做完：「{'」「'.join(left)}」没能退回上一版，里面可能已经是新译文；其余输出文件仍是上一版。"
            "修改都还在，请确认文件夹能打开，并关闭打开着这些文件的程序，再更新一次译文。")
    if isinstance(cause, RewriteError):
        return cause
    return RewriteError(f"覆盖输出文件失败（{cause}），已回滚至上一版，输出文件保持一致。")


@dataclass
class _StagedCommit:
    file_key: str
    output_path: Path
    staged_primary: Path
    compressed_path: Path | None
    staged_compressed: Path | None
    source_path: Path
    rendered_pages: dict[int, RenderedPage]
    # The delivered files these were made from. None: made from scratch.
    base: Content | None = None
    compressed_base: Content | None = None


def _output_metadata(replay: Mapping[str, Any], item: _StagedCommit) -> dict[str, Any]:
    return build_translation_metadata(
        surface="pdf",
        source_path=item.source_path,
        target_lang=str(replay.get("target_lang") or ""),
        source_lang=str(replay.get("source_lang") or "auto"),
        parameters=dict(replay.get("metadata_parameters") or {}),
        output_mode=str(replay.get("output_mode") or "task_folder"),
        fallback_used=str(replay.get("fallback_used") or ""),
    )


def _discard_temp_files(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug(f"[复核译文] 清理写回临时文件失败：{path}：{exc!r}")


def _commit_staged_outputs(
    task_id: str,
    commits: list[_StagedCommit],
    replay: Mapping[str, Any],
    outputs: DeliveredOutputs,
) -> list[str]:
    """对所有目标文件执行占用复核、``previous/`` 备份与高清+压缩双文件原子替换（任一失败按恢复记录整体退回）。"""
    # 1) 动手前再统一检查一遍占用锁，防止渲染期间用户打开了 PDF
    for item in commits:
        if _locked(item.output_path):
            raise RewriteError(f"「{item.output_path.name}」正被 PDF 阅读器或其他程序打开，请先关掉它再写回。")
        if item.compressed_path is not None and _locked(item.compressed_path):
            raise RewriteError(
                f"「{item.compressed_path.name}」正被 PDF 阅读器或其他程序打开，请先关掉它再写回。"
            )

    # 2) 先备齐：previous/ 里的上一版、同目录的隐藏新文件和备份；都齐了才写恢复记录
    steps: list[tuple[_StagedCommit, Path, Path, Content | None]] = []
    backups: dict[Path, Path | None] = {}
    digests: dict[Path, str] = {}
    temp_files: list[Path] = []
    changes = Changes(task_id)
    try:
        for item in commits:
            pairs = [(item.file_key, item.output_path, item.staged_primary, item.base)]
            if item.compressed_path is not None and item.staged_compressed is not None:
                pairs.append((f"{item.file_key}:compressed", item.compressed_path,
                              item.staged_compressed, item.compressed_base))
            for key, target, staged, base in pairs:
                store.back_up_previous(task_id, key, target)
                publish = target.with_name(f".{target.name}.review-rewrite")
                temp_files.append(publish)
                shutil.copy2(staged, publish)
                backup = target.with_name(f".{uuid4().hex}.before-rewrite")  # short: long paths fail on Windows
                temp_files.append(backup)
                shutil.copy2(target, backup)
                backups[target] = backup
                digests[target] = content_digest(backup)
                steps.append((item, target, publish, base))
        delivered = set(backups)
        state = pdf_reopen.state_path(task_id)
        if state.is_file():
            backups[state] = state.with_name(f".{uuid4().hex}.before-rewrite")
            temp_files.append(Path(str(backups[state])))
            shutil.copy2(state, Path(str(backups[state])))
        changes.begin("", 0, backups, delivered)
    except BaseException as exc:
        _discard_temp_files(temp_files)
        if isinstance(exc, RewriteError):
            raise
        raise RewriteError(f"准备写入输出文件失败（{exc}），原输出文件未改动。") from exc

    # 3) 原子替换（高清先、压缩后）。恢复记录提交之前出任何错、或软件被杀，都按记录退回
    try:
        # Until the page copies match the new output, no saved state may be used to rebuild it.
        pdf_reopen.forget(task_id)
        for item, target, publish, base in steps:
            replace_output(outputs, publish, target, _output_metadata(replay, item), base=base)
        changes.commit()
    except BaseException as exc:
        logger.warning(f"[复核译文] 写回中止，正在退回：{exc!r}")
        error = _undo_replaced(task_id, digests, exc)
        _discard_temp_files([publish for _item, _target, publish, _base in steps])
        raise error from exc
    try:
        settle_changes(task_id)  # 已提交：只剩删备份
    except (OSError, ValueError) as exc:
        logger.warning(f"[复核译文] 写回用的备份稍后再清理：{exc!r}")

    return [item.output_path.name for item in commits]


def _refresh_bilingual_outputs(
    task_id: str,
    commits: list[_StagedCommit],
    replay_files: Mapping[str, Any],
    outputs: DeliveredOutputs | None = None,
    replay: Mapping[str, Any] | None = None,
    gap_notes: dict[str, list[str]] | None = None,
) -> list[str]:
    """写回改了译文 PDF 之后，按任务当时的页配对重拼双语对照版（最佳努力），返回要写进任务日志的话。

    重拼不成时把旧的双语版删掉：留着一份停在改之前译文上的对照稿，比没有更容易误导。
    删之前存进任务的 ``previous/``：有这一份，说明是我们删的，下次写回再拼；没有就是用户自己删的，不重新生成。"""
    from core.formats.pdf.pdf_bilingual import build_side_by_side_pdf

    outputs = outputs or DeliveredOutputs()
    notes: list[str] = []
    for item in commits:
        rfile = replay_files.get(item.file_key) or {}
        bilingual_text = str(rfile.get("bilingual_output_path") or "")
        pairs_raw = rfile.get("bilingual_page_pairs") or []
        if not bilingual_text:
            continue
        bilingual_path = Path(bilingual_text)
        owed = store.previous_copy(task_id, bilingual_text, bilingual_path) is not None
        if not bilingual_path.is_file() and not owed:
            continue
        source_path = Path(str(rfile.get("bilingual_source_path") or item.source_path))
        try:
            pairs = [
                (
                    None if pair[0] is None else int(pair[0]),
                    None if pair[1] is None else int(pair[1]),
                )
                for pair in pairs_raw
            ]
            metadata = None if replay is None else _output_metadata(replay, item)
            gaps, gap_notes = AnnotationGaps(), {} if gap_notes is None else gap_notes
            gap_notes[item.file_key] = []   # 没拼成的，旧提示也作废
            with marked_source(source_path) as (marked, _closed):
                build_side_by_side_pdf(marked, item.output_path, pairs, bilingual_path,
                                       replace=restore_then(partial(replace_output, outputs, metadata=metadata)),
                                       gaps=gaps, drawn_pages=rfile.get("bilingual_drawn_pages"),
                                       titles=rfile.get("bookmark_titles"))
            store.rebuilt(task_id, bilingual_path)
            if owed:
                notes.append(f"双语对照版已重新生成：{bilingual_path.name}")
            gap_notes[item.file_key] = gaps.notes()
            notes.extend(f"{bilingual_path.name}：{note}" for note in gaps.notes())
        except Exception as exc:  # noqa: BLE001 - 双语版是附带产物，失败不回滚已写回的译文。
            logger.warning(f"[复核译文] 双语对照 PDF 未能按新译文重拼：{bilingual_path.name}：{exc!r}")
            if not bilingual_path.is_file():
                notes.append(f"双语对照版这次仍没能生成，下次改这份文件的译文并更新时会再试：{bilingual_path.name}")
                continue
            try:
                store.back_up_previous(task_id, bilingual_text, bilingual_path)
                outputs.remove(bilingual_path)
                notes.append(f"双语对照版没能按新译文生成，旧的已删除，下次改这份文件的译文并更新时会再试：{bilingual_path.name}")
            except OSError as cleanup_exc:
                store.forget_previous(task_id, bilingual_text, bilingual_path)  # still there: not removed by us
                logger.warning(f"[复核译文] 删除旧双语对照 PDF 失败：{bilingual_path}：{cleanup_exc!r}")
                notes.append(f"双语对照版没能更新，里面还是旧译文，请不要使用；下次改这份文件的译文并更新时会再试：{bilingual_path.name}")
    return notes


# ── 台账、过程产物、内存 Runner 与历史记录刷新 ───────────────────────


def _compute_confirmed_only_page_stats(
    ledger_file: Mapping[str, Any],
    page_number: int,
    final_applied: Mapping[str, str],
) -> dict[str, Any]:
    """仅标「没问题」未重渲染的页：按剩余未处理台账行重算页级复核计数与待复核列表。"""
    page_rows = [row for row in (ledger_file.get("rows") or []) if int(row.get("page") or 0) == page_number]
    if page_rows and all(str(row.get("route") or "") == ROUTE_BABELDOC for row in page_rows):
        return {"route": ROUTE_BABELDOC}
    is_screenshot = any(str(row.get("route") or "") == ROUTE_SCREENSHOT for row in page_rows)
    untranslated = 0
    overflow = 0
    term_review = 0
    review_draft = 0
    review_other = 0
    written = 0
    kept = 0
    review_items: list[dict[str, Any]] = []

    for row in page_rows:
        rkey = str(row.get("key") or "")
        applied = final_applied.get(rkey)
        is_kept = bool(row.get("kept"))
        if is_kept:
            kept += 1
        else:
            written += 1
        if isinstance(row.get("listed"), list):
            dismissed = bool(row.get("settled")) or applied is not None and (
                applied in (CONFIRMED, KEEP_SOURCE) or str(applied).strip() == str(row.get("source") or "").strip())
            row_items = [] if dismissed else [dict(item) for item in row["listed"]]
            review_items += row_items
            row_kinds = [item.get("kind") for item in row_items]
            untranslated += row_kinds.count("untranslated")
            overflow += row_kinds.count("overflow")
            term_review += row_kinds.count("term")
            review_draft += row_kinds.count("review_draft")
            review_other += sum(1 for kind in row_kinds if kind in (None, "busy_background", "form_field"))
            continue
        # 旧任务的台账没存 listed：从 issue 认
        if not row.get("review") or applied is not None:
            continue
        issue = row.get("issue") if isinstance(row.get("issue"), Mapping) else {}
        kind = str(issue.get("kind") or "")
        kinds = issue.get("kinds") or [kind]
        for reason_kind in kinds:
            item: dict[str, Any] = {"text": str(row.get("source") or ""), "reason": str(row.get("reason") or "")}
            if reason_kind:
                item["kind"] = reason_kind
            if issue.get("detail"):
                item["detail"] = str(issue["detail"])
            if "key_info" in kinds:
                item.update(
                    box_px=(issue.get("position") or {}).get("box_px"),
                    row_id=str(issue.get("row_id") or ""),
                )
                item.update((issue.get("reasons") or {}).get(reason_kind, {}))
                if reason_kind == "key_info":
                    item["text"] = str(issue.get("ocr_text_original") or item["text"])
                    item["detail"] = str(issue.get("key_info_detail") or item.get("detail") or "")
            review_items.append(item)
            if reason_kind == "untranslated":
                untranslated += 1
            elif reason_kind == "overflow":
                overflow += 1
            elif reason_kind == "term":
                term_review += 1
            elif reason_kind == "review_draft":
                review_draft += 1
            elif reason_kind != "key_info":
                review_other += 1

    message = _format_inplace_page_message(
        written=written,
        kept=kept,
        review=review_other,
        overflow=overflow,
        untranslated=untranslated,
        term_review=term_review,
        review_draft=review_draft,
        review_items=review_items,
        is_screenshot=is_screenshot,
    )
    return {
        "inplace_written": written,
        "inplace_kept": kept,
        "inplace_review": review_other,
        "inplace_overflow": overflow,
        "inplace_untranslated": untranslated,
        "inplace_term_review": term_review,
        "inplace_review_items": review_items,
        "inplace_message": message,
        "is_screenshot": is_screenshot,
    }


def _atomic_copy_if_parent_exists(src: Path, dst_text: str) -> bool:
    if not dst_text or not src.is_file():
        return False
    dst = Path(dst_text)
    if not dst.parent.is_dir():
        return False
    tmp = dst.with_name(f".{dst.name}.review-sync")
    try:
        shutil.copy2(src, tmp)
        store.replace_file(tmp, dst)
        return True
    except OSError as exc:
        logger.debug(f"[复核译文] 同步过程目录产物失败（{dst}）：{exc!r}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup_exc:
            logger.debug(f"[复核译文] 清理同步临时文件失败：{tmp}：{cleanup_exc!r}")
        return False


def _apply_page_stats_to_record(page: Any, stats: Mapping[str, Any]) -> None:
    page.checked = False  # 「没问题」说的是改之前的那一页
    if str(stats.get("route") or "") == ROUTE_BABELDOC:
        if "babeldoc_message" in stats:
            page.babeldoc_message = str(stats["babeldoc_message"])
        return
    page.inplace_written = int(stats.get("inplace_written", getattr(page, "inplace_written", 0)))
    page.inplace_kept = int(stats.get("inplace_kept", getattr(page, "inplace_kept", 0)))
    page.inplace_review = int(stats.get("inplace_review", getattr(page, "inplace_review", 0)))
    page.inplace_overflow = int(stats.get("inplace_overflow", getattr(page, "inplace_overflow", 0)))
    page.inplace_untranslated = int(
        stats.get("inplace_untranslated", getattr(page, "inplace_untranslated", 0))
    )
    page.inplace_term_review = int(
        stats.get("inplace_term_review", getattr(page, "inplace_term_review", 0))
    )
    if "inplace_review_items" in stats:
        page.inplace_review_items = list(stats["inplace_review_items"])
    if stats.get("is_screenshot"):
        if stats.get("inplace_message"):
            page.route_note = str(stats["inplace_message"])
    elif "inplace_message" in stats:
        page.inplace_message = str(stats["inplace_message"])


def _safe_file_size(path_text: str) -> int:
    if not path_text:
        return 0
    try:
        return Path(path_text).stat().st_size
    except OSError:
        return 0


def _sync_live_runner(
    runner: Any,
    *,
    page_stats_by_file: Mapping[str, Mapping[int, dict[str, Any]]],
    rendered_by_file: Mapping[str, Mapping[int, RenderedPage]],
    output_pages: Mapping[str, int],
    bilingual_notes: Mapping[str, list[str]],
) -> dict[str, Any]:
    """原地同步驻留内存的 ``PdfImageTranslationRunner``，并刷新 manifest / report。"""
    from core.formats.pdf.pdf_models import (
        PDF_OUTPUT_STATE_COMPLETED,
        PDF_OUTPUT_STATE_NEEDS_REVIEW,
    )
    from core.formats.pdf.pdf_task_report import record_review_reasons

    # 先全部记成「副本落后于成品」，同步好一页划掉一页：中途出任何错，都不会拿旧副本重装成品。
    behind = {name: dict(pages) for name, pages in getattr(runner, "_pages_behind", {}).items()}
    for prepared in getattr(runner, "_prepared_files", None) or ():
        fkey = make_file_key(str(getattr(prepared.record, "source_path", "") or getattr(prepared.record, "name", "")))
        for number, page in (rendered_by_file.get(fkey) or {}).items():
            place = ("translated_image_path", None, 0) if page.rendered_pdf is None else (
                page.process_artifact_field, page.output_page_index, output_pages.get(fkey, 0))
            behind.setdefault(prepared.record.relative_path, {})[number] = place
    runner._pages_behind = behind

    lock = getattr(runner, "_page_action_lock", None)
    ctx = lock if lock is not None else nullcontext()
    with ctx:
        for prepared in getattr(runner, "_prepared_files", None) or ():
            record = getattr(prepared, "record", None)
            if record is None:
                continue
            fkey = make_file_key(str(getattr(record, "source_path", "") or getattr(record, "name", "")))
            record.bilingual_notes = bilingual_notes.get(fkey, getattr(record, "bilingual_notes", []))
            stats_map = page_stats_by_file.get(fkey) or {}
            rendered_map = rendered_by_file.get(fkey) or {}
            if not stats_map and not rendered_map:
                continue

            pages_by_num = {int(p.page_number): p for p in getattr(record, "pages", None) or ()}
            for page_num, stats in stats_map.items():
                page_obj = pages_by_num.get(page_num)
                if page_obj is None:
                    continue
                _apply_page_stats_to_record(page_obj, stats)
                rendered = rendered_map.get(page_num)
                if rendered is not None:
                    if rendered.rendered_pdf is not None:
                        target = str(
                            getattr(page_obj, rendered.process_artifact_field, "")
                            or rendered.process_artifact_path
                            or ""
                        )
                        synced = _atomic_copy_if_parent_exists(rendered.rendered_pdf, target)
                    elif rendered.rendered_png is not None:
                        target = str(getattr(page_obj, "translated_image_path", "") or "")
                        synced = _atomic_copy_if_parent_exists(rendered.rendered_png, target)
                        if synced:
                            if rendered.output_width_px:
                                page_obj.output_width_px = rendered.output_width_px
                            if rendered.output_height_px:
                                page_obj.output_height_px = rendered.output_height_px
                    else:
                        continue
                    if synced or not (target and Path(target).is_file()):
                        behind[record.relative_path].pop(page_num, None)
                    else:
                        # 过程目录里还是改之前的那一页：单页重画前会先从成品里取回（_refresh_page_copies）。
                        logger.warning(f"[复核译文] 第 {page_num} 页的单页副本没能更新，单页重画前再补：{record.name}")

            if getattr(record, "translated_pdf_path", ""):
                record.high_quality_pdf_size_bytes = _safe_file_size(record.translated_pdf_path)
            elif getattr(record, "translated_image_path", ""):
                record.high_quality_pdf_size_bytes = _safe_file_size(record.translated_image_path)
            if getattr(record, "compressed_pdf_path", ""):
                record.compressed_pdf_size_bytes = _safe_file_size(record.compressed_pdf_path)

            refresh_counts = getattr(runner, "_refresh_file_record_counts", None)
            if callable(refresh_counts):
                refresh_counts(record)
            if getattr(record, "status", "") in {PDF_OUTPUT_STATE_COMPLETED, PDF_OUTPUT_STATE_NEEDS_REVIEW}:
                record.status = (
                    PDF_OUTPUT_STATE_NEEDS_REVIEW
                    if record_review_reasons(record)
                    else PDF_OUTPUT_STATE_COMPLETED
                )

    rewrite_report = getattr(runner, "_rewrite_finished_report", None)
    if callable(rewrite_report) and getattr(runner, "_finished_output_dir", None) is not None:
        try:
            rewrite_report(extra_elapsed_sec=0.0)
        except Exception as exc:  # noqa: BLE001 - 报告刷新失败不推翻已落盘的 PDF 写回
            logger.warning(f"[复核译文] 刷新 PDF 报告失败：{exc!r}")

    result_patch_fn = getattr(runner, "result_patch", None)
    if callable(result_patch_fn):
        patch = result_patch_fn()
        if isinstance(patch, Mapping):
            return dict(patch)
    return {}


def _sync_detached_manifest(
    replay: Mapping[str, Any],
    *,
    page_stats_by_file: Mapping[str, Mapping[int, dict[str, Any]]],
    rendered_by_file: Mapping[str, Mapping[int, RenderedPage]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Runner 已回收（如重启后）：若原过程目录产物仍在，同步更新对应单页 PDF 与 manifest 节点。

    返回点过「没问题」、这次改了文字所以要重新看的页（清单里的文件和页）：点的时候它们的条目已从任务结果里拿掉。
    """
    for rendered_map in rendered_by_file.values():
        for rendered in rendered_map.values():
            if rendered.rendered_pdf is not None and rendered.process_artifact_path:
                _atomic_copy_if_parent_exists(rendered.rendered_pdf, rendered.process_artifact_path)

    manifest_text = str(replay.get("manifest_path") or "").strip()
    if not manifest_text:
        return []
    manifest_path = Path(manifest_text)
    if not manifest_path.is_file():
        return []
    data = store.read_json(manifest_path)
    if data is None or not isinstance(data.get("files"), list):
        return []

    changed = False
    reopened: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for file_entry in data["files"]:
        if not isinstance(file_entry, dict):
            continue
        fkey = make_file_key(str(file_entry.get("source_path") or file_entry.get("name") or ""))
        stats_map = page_stats_by_file.get(fkey) or {}
        if not stats_map:
            continue
        for page_entry in file_entry.get("pages") or []:
            if not isinstance(page_entry, dict):
                continue
            pnum = int(page_entry.get("page_number") or 0)
            stats = stats_map.get(pnum)
            if stats is None:
                continue
            if page_entry.pop("checked", False):
                changed = True
                reopened.append((file_entry, page_entry))
            if str(stats.get("route") or "") == ROUTE_BABELDOC:
                if "babeldoc_message" in stats:
                    page_entry["babeldoc_message"] = stats["babeldoc_message"]
                    changed = True
                continue
            for field_name in (
                "inplace_written",
                "inplace_kept",
                "inplace_review",
                "inplace_overflow",
                "inplace_untranslated",
                "inplace_term_review",
                "inplace_review_items",
            ):
                if field_name in stats:
                    page_entry[field_name] = stats[field_name]
            if stats.get("is_screenshot"):
                if stats.get("inplace_message"):
                    page_entry["route_note"] = stats["inplace_message"]
            elif "inplace_message" in stats:
                page_entry["inplace_message"] = stats["inplace_message"]
            changed = True

        hd_path = str(file_entry.get("translated_pdf_path") or file_entry.get("translated_image_path") or "")
        if hd_path:
            file_entry["high_quality_pdf_size_bytes"] = _safe_file_size(hd_path)
        comp_path = str(file_entry.get("compressed_pdf_path") or "")
        if comp_path:
            file_entry["compressed_pdf_size_bytes"] = _safe_file_size(comp_path)

    if changed:
        try:
            store.write_json(manifest_path, data)
        except OSError as exc:
            logger.warning(f"[复核译文] 更新历史 manifest 失败（{manifest_path}）：{exc!r}")
    return reopened


def _page_issues(
    file_entry: Mapping[str, Any], page_entry: Mapping[str, Any],
    summary_issues: Callable[[list[PdfFileRecord]], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """清单里这一页自己的复核条目，不含整份文件的那几种。"""
    def known(kind: Any, entry: Mapping[str, Any], **replaced: Any) -> dict[str, Any]:
        names = {item.name for item in fields(kind)}
        return {**{key: value for key, value in entry.items() if key in names}, **replaced}

    page = PdfPageRecord(**known(PdfPageRecord, page_entry))
    record = PdfFileRecord(**known(PdfFileRecord, file_entry, pages=[page]))
    return [issue for issue in summary_issues([record]) if issue.get("location_label") != "整份文件"]


def _drop_confirmed_key_info(
    result: dict[str, Any], confirmed: set[tuple[str, int, str]], sources: set[str] | None = None
) -> dict[str, Any]:
    """Drop only confirmed key-info rows by file, page and row identity."""
    issues = result.get("issues")
    has_issue_list = isinstance(issues, list)
    existing_issues = issues if isinstance(issues, list) else []

    def is_key_info(item: Any) -> bool:
        if not isinstance(item, Mapping):
            return False
        kinds = item.get("kinds") or [item.get("kind")]
        return "key_info" in kinds

    def keep_key_info(item: Any) -> bool:
        return not (
            is_key_info(item)
            and (str(item.get("file_key") or ""), int(item.get("page") or 0),
                 str(item.get("row_id") or "")) in confirmed
        )

    # Generic confirmation matching is source-text based. Temporarily remove key-info
    # entries so an identical excerpt on a different page remains available for review.
    key_issues = [item for item in existing_issues if is_key_info(item)]
    out = dict(result)
    if has_issue_list:
        out["issues"] = [item for item in existing_issues if not is_key_info(item)]
    if sources:
        out = drop_confirmed(out, sources)
    if has_issue_list:
        out["issues"] = [*out["issues"], *(item for item in key_issues if keep_key_info(item))]

    for field_name in ("review_items",):
        entries = result.get(field_name)
        if not isinstance(entries, list):
            continue
        preserved = [item for item in entries if is_key_info(item)]
        ordinary = [item for item in entries if not is_key_info(item)]
        if sources:
            temp = drop_confirmed({field_name: ordinary}, sources)
            ordinary = temp[field_name]
        out[field_name] = [*ordinary, *(item for item in preserved if keep_key_info(item))]

    review = result.get("review")
    if isinstance(review, Mapping) and isinstance(review.get("items"), list):
        review_copy = dict(review)
        preserved = [item for item in review["items"] if is_key_info(item)]
        ordinary = [item for item in review["items"] if not is_key_info(item)]
        if sources:
            temp = drop_confirmed({"review": {"items": ordinary}}, sources)
            ordinary = temp["review"]["items"]
        review_copy["items"] = [*ordinary, *(item for item in preserved if keep_key_info(item))]
        if "total_count" in review_copy:
            review_copy["total_count"] = len(review_copy["items"])
        if isinstance(review_copy.get("counts"), dict):
            counts: dict[str, int] = {}
            for item in review_copy["items"]:
                severity = str(item.get("severity") or "") if isinstance(item, Mapping) else ""
                counts[severity] = counts.get(severity, 0) + 1
            review_copy["counts"] = counts
        out["review"] = review_copy
        kpi = out.get("kpi")
        if isinstance(kpi, Mapping) and isinstance(kpi.get("review_text_count"), int):
            out["kpi"] = {**kpi, "review_text_count": len(review_copy["items"])}
    return out


def _build_detached_result_patch(
    existing_result: Mapping[str, Any],
    ledger: Mapping[str, Any],
    *,
    page_stats_by_file: Mapping[str, Mapping[int, dict[str, Any]]],
    reopened: Iterable[tuple[Mapping[str, Any], Mapping[str, Any]]] = (),
) -> dict[str, Any]:
    """Runner 已回收时，按最新页级统计刷新 ``issues`` 与 ``file_results`` 供 ``apply_review_rewrite`` 入库。"""
    if not existing_result:
        return {}
    from core.formats.pdf.pdf_models import (
        PDF_OUTPUT_STATE_COMPLETED,
        PDF_OUTPUT_STATE_NEEDS_REVIEW,
    )
    from core.formats.pdf.pdf_task_report import (
        inplace_count_problems,
        inplace_problem_severity,
        is_inplace_count_problem,
        summary_issues,
    )

    files_by_key = {
        str(entry.get("key") or ""): entry
        for entry in (ledger.get("files") or [])
        if isinstance(entry, Mapping)
    }
    affected_slots = {
        (key, pnum): (files_by_key[key], pnum, stats)
        for key, pages in page_stats_by_file.items() if key in files_by_key
        for pnum, stats in pages.items() if stats.get("route") != ROUTE_BABELDOC
    }
    by_path = {str(f.get("path")): key for key, f in files_by_key.items() if f.get("path")}
    by_name = {}
    for key, entry in files_by_key.items():
        name = entry.get("name")
        by_name[name] = key if name not in by_name else ""

    def issue_key(item):
        return item.get("file_key") or by_path.get(item.get("source_image_path")) or by_name.get(item.get("file"))

    def page_of(item):  # an image file is page 1 under either label
        label = str(item.get("location_label") or "")
        return str(item.get("page") or ("1" if label == "图片文件" else label.removeprefix("第 ").removesuffix(" 页")))

    patch: dict[str, Any] = {}
    if isinstance(existing_result.get("issues"), list):
        kept_issues: list[dict[str, Any]] = []
        for item in existing_result["issues"]:
            if not isinstance(item, Mapping):
                continue
            key = issue_key(item)
            number = page_of(item)
            if number.isdecimal() and (key, int(number)) in affected_slots and (
                item.get("kind") == "key_info"
                or (item.get("status") == "原位替换" and is_inplace_count_problem(item.get("problem")))
            ):
                continue
            kept_issues.append(dict(item))

        for (_fkey, _pnum), (lfile, pnum, stats) in sorted(
            affected_slots.items(), key=lambda kv: (kv[1][0].get("name"), kv[1][1])
        ):
            fname = str(lfile.get("name") or "")
            loc = "图片文件" if stats.get("is_screenshot") else f"第 {pnum} 页"
            source_path = str(lfile.get("path") or "")
            is_screenshot = bool(stats.get("is_screenshot"))
            position = None if is_screenshot else bookmark_page_position(source_path, pnum)
            untranslated = int(stats.get("inplace_untranslated") or 0)
            overflow = int(stats.get("inplace_overflow") or 0)
            for review_item in stats.get("inplace_review_items") or ():
                if not isinstance(review_item, Mapping) or review_item.get("kind") != "key_info":
                    continue
                issue = {
                    "file": fname,
                    "file_key": str(lfile.get("key") or ""),
                    "location_label": loc,
                    "severity": "needs_review",
                    "problem": str(review_item.get("reason") or "需复核"),
                    "detail": str(review_item.get("detail") or ""),
                    "kind": str(review_item.get("kind") or "review"),
                    "excerpt": str(review_item.get("text") or ""),
                    "box_px": review_item.get("box_px"),
                    "row_id": str(review_item.get("row_id") or ""),
                    "page": pnum,
                    "status": "原位替换",
                    "source_image_path": source_path,
                    "translated_image_path": "",
                }
                if position:
                    issue["position"] = position
                kept_issues.append(issue)
            for problem in inplace_count_problems(untranslated, overflow, stats.get("inplace_review_items") or ()):
                issue: dict[str, Any] = {
                    "file": fname,
                    "location_label": loc,
                    "severity": inplace_problem_severity(problem),
                    "problem": problem,
                    "status": "原位替换",
                    "source_image_path": source_path,
                    "translated_image_path": "",
                }
                if position:
                    issue["position"] = position
                kept_issues.append(issue)
        listed = {(issue_key(item), page_of(item), item.get("problem")) for item in kept_issues}
        kept_issues += [item for pair in reopened for item in _page_issues(*pair, summary_issues)
                        if (issue_key(item), page_of(item), item.get("problem")) not in listed]
        patch["issues"] = kept_issues

    if isinstance(existing_result.get("file_results"), list):
        raw_issues = patch.get("issues") if "issues" in patch else existing_result.get("issues")
        issues_by_file = {issue_key(item) for item in (raw_issues or ())
                          if isinstance(item, Mapping) and item.get("severity") != "info"}
        by_output = {str(f["output_path"]): key for key, f in files_by_key.items() if f.get("output_path")}
        progress_keys = {file_progress_id(path): key for path, key in by_path.items()}
        updated_results: list[dict[str, Any]] = []
        for entry in existing_result["file_results"]:
            if not isinstance(entry, Mapping):
                continue
            item = dict(entry)
            # 重算的编号可能和任务当时记下的不同（见 file_progress_id），放在最后。
            key = (
                item.get("file_key") or by_output.get(str(item.get("output") or ""))
                or by_name.get(item.get("name")) or progress_keys.get(str(item.get("file_id") or ""))
            )
            lfile = files_by_key.get(str(key or ""))
            if lfile is not None:
                out_path = str(lfile.get("output_path") or "")
                comp_path = str(lfile.get("compressed_output_path") or "")
                if out_path:
                    item["high_quality_pdf_size_bytes"] = _safe_file_size(out_path)
                if comp_path:
                    item["compressed_pdf_size_bytes"] = _safe_file_size(comp_path)
                if item.get("status") in {PDF_OUTPUT_STATE_COMPLETED, PDF_OUTPUT_STATE_NEEDS_REVIEW}:
                    item["status"] = (
                        PDF_OUTPUT_STATE_NEEDS_REVIEW
                        if str(lfile.get("key") or "") in issues_by_file
                        else PDF_OUTPUT_STATE_COMPLETED
                    )
            updated_results.append(item)
        patch["file_results"] = updated_results

    return patch


# ── 主入口 ───────────────────────────────────────────────────────────


def rewrite(
    task_id: str,
    *,
    task_manager: Any | None = None,
    stop_requested: Callable[[], bool] | None = None,
    acquire_lock: bool = True,
) -> PdfRewriteOutcome:
    """按「已写回过的 + 这次的」修改执行 PDF 原位替换 / 截图原位无模型局部写回。

    参数：
    - ``task_manager``：可选 ``TranslationTaskManager``。提供时自动与 ``task.rerun_active``
      互斥、原地同步驻留内存的 ``PdfImageTranslationRunner``，并调用 ``apply_review_rewrite``
      刷新任务详情与 ``task_history.json``；
    - ``acquire_lock``：默认为 True（由本函数获取/释放 ``task.rerun_active``）；若调用方
      已在外部占锁（例如 HTTP 入口先占锁再派后台线程），传 False 避免自锁。
    """
    lock_cm: Any = nullcontext(None)
    if task_manager is not None:
        if acquire_lock and callable(getattr(task_manager, "pdf_review_rewrite_lock", None)):
            lock_cm = task_manager.pdf_review_rewrite_lock(task_id)
        elif callable(getattr(task_manager, "live_pdf_runner", None)):
            lock_cm = nullcontext(task_manager.live_pdf_runner(task_id))

    progress = _Progress()
    try:
        with lock_cm as live_runner:
            return _rewrite_locked(
                task_id,
                progress=progress,
                task_manager=task_manager,
                live_runner=live_runner,
                stop_requested=stop_requested,
            )
    except RewriteError:
        raise
    except Exception as exc:
        # TranslationTaskManager.acquire_pdf_review_rewrite 在锁冲突时抛出 TaskConflictError
        if exc.__class__.__name__ == "TaskConflictError":
            raise RewriteError(str(exc)) from exc
        if progress.recorded:
            # 待写回已清空，再更新一次补不了，所以不这样建议。
            raise WrittenThenFailedError(
                f"译文已写回到：{'、'.join(progress.written)}，修改也已记下，但记忆库或任务详情没能更新。请导出诊断信息反馈。"
            ) from exc
        if progress.written:
            raise written_then_failed(progress.written, []) from exc
        raise


@dataclass
class _Progress:
    """写回做到了哪一步：中途出错时照它说明。"""

    written: list[str] = field(default_factory=list)  # 已经换成新译文的成品
    recorded: bool = False  # 台账已写、待写回已清空


def _rewrite_locked(
    task_id: str,
    *,
    progress: _Progress,
    task_manager: Any | None,
    live_runner: Any | None,
    stop_requested: Callable[[], bool] | None,
) -> PdfRewriteOutcome:
    try:
        # An unfinished undo of a number redraw would later overwrite the files written here, and undoes the records read next.
        settle_changes(task_id)
    except (OSError, ValueError) as exc:
        raise RewriteError("上次没写完的文件还没恢复，可能正被其他程序打开。请关闭输出的 PDF 和 Word 后再试。") from exc
    ledger = store.load_ledger(task_id)
    replay = load_pdf_replay(task_id)
    if (
        ledger is None
        or ledger.get("flow") != PDF_FLOW
        or not ledger.get("rewritable")
        or replay is None
    ):
        raise RewriteError("这次任务没有留下可以写回的 PDF 译文记录，请重新翻译后再改。")

    pending_edits = store.load_edits(task_id)
    if not any(pending_edits.values()):
        raise RewriteError("还没有改过译文。")

    plans = _plan_pdf_edits(ledger, pending_edits)
    if not any(plan.pending for plan in plans):
        raise RewriteError("还没有改过译文。")

    outdated, compared = _validate_dirty_files(task_id, plans, replay, live_runner)
    _check_stop(stop_requested)

    replay_files = replay.get("files") or {}
    rendered_by_file: dict[str, dict[int, RenderedPage]] = {}
    updated_pages: dict[str, list[int]] = {}
    overflow_count = 0
    skipped_count = 0
    warnings: list[dict[str, Any]] = []
    written_names: list[str] = []

    # A leftover that cannot be deleted must not turn a finished rewrite into a failure.
    with tempfile.TemporaryDirectory(prefix="xl-pdf-review-rewrite-", ignore_cleanup_errors=True) as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        staged_commits: list[_StagedCommit] = []

        for plan in plans:
            if not plan.dirty_pages:
                continue
            _check_stop(stop_requested)
            fkey = plan.file_key
            rfile = replay_files[fkey]
            replay_pages = rfile.get("pages") or {}

            # 按路由分组渲染（为 PR 4 同次事务混合 inplace + babeldoc 预留清晰边界）
            pages_by_route: dict[str, list[int]] = {}
            for pnum in plan.dirty_pages:
                route = str(replay_pages[str(pnum)]["route"])
                pages_by_route.setdefault(route, []).append(pnum)

            file_work = tmp_root / f"file_{fkey}"
            file_work.mkdir(parents=True, exist_ok=True)
            file_rendered: dict[int, RenderedPage] = {}

            for route, route_pages in pages_by_route.items():
                renderer = _PAGE_RENDERERS[route]
                ctx = PageRenderContext(
                    task_id=task_id,
                    file_key=fkey,
                    ledger_file=plan.ledger_file,
                    replay=replay,
                    replay_file=rfile,
                    dirty_pages=sorted(route_pages),
                    effective_edits=plan.effective_applied,
                    pending_edits=plan.pending,
                    rows_by_key=plan.rows_by_key,
                    work_dir=file_work,
                    stop_requested=stop_requested,
                    settled=frozenset(plan.settled | {
                        key for key, row in plan.rows_by_key.items() if row.get("settled") and key not in plan.pending}),
                )
                rendered_chunk = _render_and_restore(renderer, ctx, plan.prev_applied)
                file_rendered.update(rendered_chunk)

            rendered_by_file[fkey] = file_rendered
            updated_pages[fkey] = sorted(file_rendered)

            for rp in file_rendered.values():
                overflow_count += rp.overflow_count
                skipped_count += rp.skipped_count
                warnings.extend(rp.warnings)

            source_type = str(rfile.get("source_type") or "pdf")
            source_path = Path(str(rfile.get("source_path") or plan.ledger_file.get("path") or ""))
            output_path = Path(str(rfile.get("output_path") or plan.ledger_file.get("output_path") or ""))

            if source_type == ROUTE_SCREENSHOT:
                shot_page = next(iter(file_rendered.values()))
                if shot_page.rendered_png is None or not shot_page.rendered_png.is_file():
                    raise RewriteError(f"「{output_path.name}」未能重新渲染输出图片，原文件未改动。")
                staged_commits.append(
                    _StagedCommit(
                        file_key=fkey,
                        output_path=output_path,
                        staged_primary=shot_page.rendered_png,
                        compressed_path=None,
                        staged_compressed=None,
                        source_path=source_path,
                        rendered_pages=file_rendered,
                    )
                )
            else:
                replacements: dict[int, Path] = {}
                for rp in file_rendered.values():
                    if rp.rendered_pdf is None or not rp.rendered_pdf.is_file():
                        raise RewriteError(f"第 {rp.page_number} 页未能生成重渲染 PDF，原文件未改动。")
                    replacements[rp.output_page_index] = rp.rendered_pdf

                expected_pages = int(rfile.get("output_page_count") or 0)
                staged_hd = file_work / "staged_hd.pdf"
                base = _assemble_partial_pdf(
                    output_path,
                    replacements,
                    expected_page_count=expected_pages,
                    staged_pdf=staged_hd,
                    source_pdf=source_path,
                    warnings=warnings,
                )

                comp_text = str(
                    rfile.get("compressed_output_path")
                    or plan.ledger_file.get("compressed_output_path")
                    or ""
                )
                comp_path = Path(comp_text) if comp_text else None
                staged_comp: Path | None = None
                compressed_base: Content | None = None
                if comp_path is not None and fkey not in outdated and comp_path.is_file():
                    staged_comp = file_work / "staged_compressed.pdf"
                    compressed_base = _assemble_partial_pdf(
                        comp_path,
                        replacements,
                        expected_page_count=expected_pages,
                        staged_pdf=staged_comp,
                        source_pdf=source_path,
                    )
                else:
                    comp_path = None

                staged_commits.append(
                    _StagedCommit(
                        file_key=fkey,
                        output_path=output_path,
                        staged_primary=staged_hd,
                        compressed_path=comp_path,
                        staged_compressed=staged_comp,
                        source_path=source_path,
                        rendered_pages=file_rendered,
                        base=base,
                        compressed_base=compressed_base,
                    )
                )

        _check_stop(stop_requested)
        if live_runner is not None:
            live_runner._number_changes = Changes(task_id)  # a redraw first undoes whatever this leaves unfinished
            live_runner._bilingual_written = partial(store.rebuilt, task_id)
        # With the task still loaded, its runner stores the state itself.
        run_state = pdf_reopen.load(task_id) if live_runner is None else None
        touched = [path for item in staged_commits for path in (
            item.output_path, item.compressed_path,
            (replay_files.get(item.file_key) or {}).get("bilingual_output_path")) if path]
        kept: list[Path] = []
        bilingual_notes: list[str] = []
        gap_notes: dict[str, list[str]] = {}
        # Also with the task still loaded: its own record is stored in the same place.
        outputs = DeliveredOutputs(store.delivered_path(task_id), on_kept=kept.append)
        if staged_commits:
            try:
                for path in touched:
                    outputs.keep(Path(path))
                written_names = _commit_staged_outputs(task_id, staged_commits, replay, outputs)
                progress.written = written_names
                output_slots.rewritten(task_id, outputs, {
                    item.file_key: (item.output_path, item.compressed_path) for item in staged_commits
                    if item.output_path.suffix.lower() == ".pdf"}, compared)
            except BaseException as exc:
                if isinstance(exc, OSError):
                    raise RewriteError("输出文件可能在交付后改动过，但没能先留一份。请检查磁盘空间和文件夹权限，输出文件未改动。") from exc
                raise
            bilingual_notes = _refresh_bilingual_outputs(task_id, staged_commits, replay_files, outputs, replay, gap_notes)

        # ── 更新台账、记忆库、历史与 Runner（必须在临时目录清理前，因需同步单页 PDF 副本）──
        final_applied_by_file: dict[str, dict[str, str]] = {}
        changed: list[dict[str, Any]] = []
        page_stats_by_file: dict[str, dict[int, dict[str, Any]]] = {}

        for plan in plans:
            fkey = plan.file_key
            file_rendered = rendered_by_file.get(fkey) or {}
            rfile = replay_files.get(fkey) or {}
            replay_pages = rfile.get("pages") or {}
            row_updates_all: dict[str, dict[str, Any]] = {}
            listed_all: dict[str, list[dict[str, Any]]] = {}
            for rp in file_rendered.values():
                row_updates_all.update(rp.row_updates)
                listed_all.update(rp.page_stats.get("listed") or {})

            final_applied = dict(plan.effective_applied)
            for row_key, upd in row_updates_all.items():
                if upd.get("failed_write"):
                    # 写回器跳过（no_fit / 缺字等）：绝不静默标成已更新，退回先前已应用态
                    if row_key in plan.prev_applied:
                        final_applied[row_key] = plan.prev_applied[row_key]
                    else:
                        final_applied.pop(row_key, None)
            final_applied_by_file[fkey] = final_applied

            for row in plan.ledger_file.get("rows") or []:
                row_key = str(row.get("key") or "")
                upd = row_updates_all.get(row_key)
                if upd is not None:
                    if "kept" in upd:
                        row["kept"] = bool(upd["kept"])
                    if not upd.get("preserve_flagged"):
                        if "review" in upd:
                            row["review"] = bool(upd["review"])
                        if "reason" in upd:
                            row["reason"] = str(upd["reason"] or "")
                        if "issue" in upd:
                            row["issue"] = upd["issue"]
                if row_key in listed_all:
                    row["listed"] = listed_all[row_key]

                if row_key in plan.settled:
                    row["settled"] = True
                if row_key in listed_all or (row_key in plan.pending and row_key not in plan.settled):
                    row.pop("settled", None)

                if row_key in final_applied:
                    row["applied"] = final_applied[row_key]
                else:
                    row.pop("applied", None)

                if row_key in plan.pending and not (upd and upd.get("failed_write")):
                    page_num = int(row.get("page") or 1)
                    page_meta = replay_pages.get(str(page_num)) or {}
                    changed.append(
                        {
                            "file": plan.ledger_file.get("name"),
                            "path": str(plan.ledger_file.get("path") or ""),
                            "source": row.get("source"),
                            "model": row.get("translation"),
                            "edited": CONFIRMED if row_key in plan.settled else plan.pending[row_key],
                            "reason": row.get("reason"),
                            "source_lang": str(
                                page_meta.get("source_lang") or replay.get("source_lang") or "auto"
                            ),
                        }
                    )

            stats_for_file: dict[int, dict[str, Any]] = {}
            for pnum, rp in file_rendered.items():
                stats_for_file[pnum] = rp.page_stats
            for pnum in plan.confirmed_only_pages:
                stats_for_file[pnum] = _compute_confirmed_only_page_stats(
                    plan.ledger_file, pnum, final_applied
                )
            if stats_for_file:
                page_stats_by_file[fkey] = stats_for_file

        # 单页副本先跟上成品，再写台账：之后出错，单页重画也不会把成品退回旧译文。
        sync = partial(
            _sync_live_runner,
            page_stats_by_file=page_stats_by_file,
            rendered_by_file=rendered_by_file,
            output_pages={key: int(rfile.get("output_page_count") or 0) for key, rfile in replay_files.items()},
            bilingual_notes=gap_notes,
        )
        result_patch: dict[str, Any] = {}
        if live_runner is not None:
            try:
                result_patch = sync(live_runner)
            finally:
                if getattr(live_runner, "_save_run_state", None):
                    live_runner._save_run_state()  # also when the report above could not be written
        else:
            pdf_reopen.update(task_id, run_state, sync)

        manual_count = sum(
            1
            for entry in ledger.get("files") or []
            for row in entry.get("rows") or []
            if row.get("applied") is not None and row.get("applied") != CONFIRMED
        )
        ledger.setdefault("rewrites", []).append(
            {
                "time": time.time(),
                "count": len(changed),
                "files": written_names,
                "updated_pages": updated_pages,
                "overflow_count": overflow_count,
                "skipped_count": skipped_count,
            }
        )
        store.update_ledger(task_id, ledger)
        store.save_edits(task_id, {})
        progress.recorded = bool(written_names)

        # 记忆库与修改历史
        target_lang = str(ledger.get("target_lang") or replay.get("target_lang") or "")
        max_len = review_memory.current_max_len()
        remembered = 0
        by_source_lang: dict[str, list[tuple[str, str, str]]] = {}
        for item in changed:
            slang = str(item.get("source_lang") or replay.get("source_lang") or "auto")
            by_source_lang.setdefault(slang, []).append(
                (str(item["source"] or ""), str(item["edited"] or ""), str(item["path"] or ""))
            )
        for slang, pairs in by_source_lang.items():
            remembered += review_memory.remember(
                pairs,
                source_lang=slang,
                target_lang=target_lang,
                max_len=max_len,
            )
        review_history.append(
            [{k: v for k, v in item.items() if k not in {"path", "source_lang"}} for item in changed],
            surface="pdf",
            target_lang=target_lang,
        )

        # 生成任务日志行
        stamp = time.strftime("%H:%M")
        edited_count = sum(1 for item in changed if item["edited"] != CONFIRMED)
        confirmed_count = len(changed) - edited_count
        head_parts: list[str] = []
        if edited_count:
            head_parts.append(f"手动修改 {edited_count} 条")
        if confirmed_count:
            head_parts.append(f"确认没问题 {confirmed_count} 条")
        head = "、".join(head_parts) or "复核译文更新"
        if written_names:
            first_line = f"{head}（{stamp}），已写回：{'、'.join(written_names)}"
        else:
            first_line = f"{head}（{stamp}），已更新复核状态（输出文件未改动）"
        log_lines = [first_line]
        for item in changed[:50]:
            if item["edited"] == CONFIRMED:
                after = "没问题（复核误报）"
            elif item["edited"] == KEEP_SOURCE:
                after = "保留原文"
            else:
                after = _clip(str(item["edited"] or ""), 40)
            log_lines.append(f"· {_clip(str(item['source'] or ''), 40)} → {after}")
        if len(changed) > 50:
            log_lines.append(f"· 另有 {len(changed) - 50} 条")
        for path in kept:
            log_lines.append(f"输出文件可能在交付后改动过，已原样留了一份：{path.name}")
        log_lines.extend(
            f"压缩版打不开，或者和高清版对不上，所以没有更新，里面还是旧译文，请用高清版：{plan.ledger_file.get('name')}"
            for plan in plans if plan.file_key in outdated)
        log_lines.extend(str(item["message"]) for item in warnings
                         if item.get("kind") in ("old_layers", "same_name_layers", "navigation"))
        log_lines.extend(bilingual_notes)
        if remembered:
            log_lines.append(
                f"已存进记忆库 {remembered} 条（短的始终采用，长句只在整句相同时复用）"
            )
        if overflow_count or skipped_count:
            warn_parts: list[str] = []
            if overflow_count:
                warn_parts.append(f"{overflow_count} 处空间偏紧仍写入译文")
            if skipped_count:
                warn_parts.append(f"{skipped_count} 处未能写入，仍是改之前的内容")
            log_lines.append("提示：" + "，".join(warn_parts) + "，建议打开输出文件检查。")

        # 刷新离线 manifest / task_history
        confirmed_sources = {
            str(row.get("source") or "")
            for entry in ledger.get("files") or []
            for row in entry.get("rows") or []
            if row.get("applied") is not None
            and "key_info" not in ((row.get("issue") or {}).get("kinds") or
                                    [str((row.get("issue") or {}).get("kind") or "")])
        }
        confirmed_key_info = {
            (str(entry.get("key") or ""), int(row.get("page") or 0), str((row.get("issue") or {}).get("row_id") or ""))
            for entry in ledger.get("files") or []
            for row in entry.get("rows") or []
            if row.get("applied") is not None
            and "key_info" in ((row.get("issue") or {}).get("kinds") or
                                [str((row.get("issue") or {}).get("kind") or "")])
        }
        if live_runner is None:
            reopened = _sync_detached_manifest(
                replay,
                page_stats_by_file=page_stats_by_file,
                rendered_by_file=rendered_by_file,
            )
            if task_manager is not None and callable(getattr(task_manager, "task_result_snapshot", None)):
                existing_result = task_manager.task_result_snapshot(task_id)
                result_patch = _build_detached_result_patch(
                    existing_result,
                    ledger,
                    page_stats_by_file=page_stats_by_file,
                    reopened=reopened,
                )

        if result_patch:
            if confirmed_key_info or any(i.get("kind") == "key_info" for i in result_patch.get("issues", [])):
                result_patch = _drop_confirmed_key_info(result_patch, confirmed_key_info, confirmed_sources)
            else:
                result_patch = drop_confirmed(result_patch, confirmed_sources)

        if task_manager is not None and callable(getattr(task_manager, "apply_review_rewrite", None)):
            task_manager.apply_review_rewrite(
                task_id,
                result_patch,
                log_lines,
                manual_count=manual_count,
            )

    return PdfRewriteOutcome(
        written=written_names,
        result=result_patch,
        applied=final_applied_by_file,
        updated_pages=updated_pages,
        overflow_count=overflow_count,
        skipped_count=skipped_count,
        warnings=warnings,
        changed_count=len(changed),
        edited_count=edited_count,
        confirmed_count=confirmed_count,
        manual_count=manual_count,
        remembered=remembered,
        log_lines=log_lines,
    )
