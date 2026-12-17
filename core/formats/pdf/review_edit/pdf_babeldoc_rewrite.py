"""PDF 段落重排（BabelDOC）复核台账批次编解码与无模型确定性写回引擎（PR 4）。

职责边界：
1. 批次元数据序列化与校验加载（``pdf_pages/<file_key>/babeldoc_batches/<batch_id>.json``），
   彻底脱离会被滚动清理的 ``logs/process/``；
2. 两档无失配窗口策略：
   - **Tier 1 快路径**：脏页 + 所属批次直接左右邻页（消除 BabelDOC ``rebuild_cross_page_inputs``
     合并相邻页字体表引起的 ``<style>`` / ``{vN}`` 偏移，写回后丢弃邻页只取脏页）；
   - **Tier 2 全批次兜底**：若 Tier 1 发生 miss 或单页异常且 ``W != B``，自动用原批次 ``B`` 重跑一次
     （仍 100% 无模型）；若仍 miss 立即硬熔断报错，绝不调模型、绝不覆盖输出；
3. ``_remove_stray_rules`` 孤立公式横线后处理自动重放；
4. 写回期 ``check_pages`` 分级安全闸门：硬拦截缺页/残留标记/新增图文丢失，
   放行手动编辑引起的数字/语言/上下标变化（上下标压平、缩字、重叠等附清晰中文警告）。
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from core.formats.pdf.pdf_babeldoc_check import (
    REASON_COLUMNS,
    REASON_FIGURES,
    REASON_FRAMES,
    REASON_LIST,
    REASON_MARKUP,
    REASON_MISSING_PAGE,
    REASON_NUMBERS,
    REASON_OVERLAP,
    REASON_ROWS,
    REASON_RULES,
    REASON_SCRIPT,
    REASON_SHORT,
    REASON_SUBSCRIPTS,
    REASON_TINY,
    REASON_UNTRANSLATED,
)
from core.formats.pdf.pdf_reflow_core import (
    StrictAnswerLookup,
    extract_formula_tokens,
    extract_style_ids,
    reapply_babeldoc_styles,
    strip_babeldoc_styles,
    validate_babeldoc_edit,
)
from core.review_edit.rewrite import RewriteError
from core.review_edit.store import CONFIRMED, KEEP_SOURCE, read_json, sha256_of, task_dir

if TYPE_CHECKING:
    from core.formats.pdf.review_edit.pdf_rewrite import PageRenderContext, RenderedPage

ROUTE_BABELDOC = "babeldoc"
BABELDOC_BATCHES_DIR = "babeldoc_batches"
BATCH_SCHEMA_VERSION = 1

#: 组件缺失时不同场景的面向用户中文提示文案。
BABELDOC_MISSING_READONLY_REASON = (
    "未安装「段落重排组件」，当前只能查看译文。请在「扩展 → PDF 组件」安装后再更新译文。"
)
BABELDOC_MISSING_ROW_REASON = (
    "未安装「段落重排组件」，请先在「扩展 → PDF 组件」安装后再修改此类页面"
)
BABELDOC_MISSING_MIXED_REWRITE_REASON = (
    "修改了段落重排页，但当前未安装「段落重排组件」。请先安装组件，或撤销对段落重排页的修改后再更新。"
)

#: 写回期 ``check_pages`` 手动编辑豁免原因（尊重用户改数字、保留外文、精简译文）。
_MANUAL_EXEMPT_REASONS: frozenset[str] = frozenset({
    REASON_NUMBERS,
    REASON_UNTRANSLATED,
    REASON_SHORT,
    REASON_SCRIPT,
})

#: 写回期 ``check_pages`` 始终硬拦截原因（中止写回，不改动任何输出文件）。
_ALWAYS_HARD_BLOCK_REASONS: frozenset[str] = frozenset({
    REASON_MISSING_PAGE,
    REASON_MARKUP,
})

#: 写回期 ``check_pages`` 仅在「新增」（原页初检不含该原因）时硬拦截的结构损坏原因。
_NEW_ONLY_HARD_BLOCK_REASONS: frozenset[str] = frozenset({
    REASON_FIGURES,
    REASON_FRAMES,
})

#: 写回期软警告文案映射（放行写入，通过 ``RewriteOutcome.warnings`` 提醒用户打开检查）。
_SOFT_WARNING_TEMPLATES: dict[str, tuple[str, str]] = {
    REASON_SUBSCRIPTS: ("babeldoc_subscripts", "第 {page} 页修改段落的原行内上下标已转为正文样式，建议打开 PDF 检查"),
    REASON_TINY: ("babeldoc_tiny", "第 {page} 页改后空间偏紧，部分字号缩小，建议打开 PDF 检查"),
    REASON_OVERLAP: ("babeldoc_overlap", "第 {page} 页改后检测到文字重叠，建议打开 PDF 检查"),
    REASON_COLUMNS: ("babeldoc_columns", "第 {page} 页改后表格文字可能压到表格线，建议打开 PDF 检查"),
    REASON_LIST: ("babeldoc_list", "第 {page} 页改后列表排版有变化，建议打开 PDF 检查"),
    REASON_ROWS: ("babeldoc_rows", "第 {page} 页改后短行可能被合并，建议打开 PDF 检查"),
    REASON_RULES: ("babeldoc_rules", "第 {page} 页检测到公式横线偏移并已自动清理，建议打开 PDF 检查"),
}


# ── 批次元数据持久化与加载 ──────────────────────────────────────────────


def serialize_babeldoc_batch(
    batch_record: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[int, list[dict[str, Any]]]]:
    """将运行期记录的 BabelDOC 批次转换为持久化 JSON 结构及按页分组的条目表。

    返回 ``(batch_payload, items_by_page)``；每条主键严格按 ``p{page}:B{para_index:04d}`` 唯一编号。
    """
    batch_id = str(batch_record.get("batch_id") or "main")
    batch_pages = sorted({int(p) for p in (batch_record.get("batch_pages") or ()) if int(p) > 0})
    answers: Mapping[str, str] = batch_record.get("answers") or {}
    fallback_answers: Mapping[str, str] = batch_record.get("fallback_answers") or {}
    review_by_source: Mapping[str, Sequence[str]] = batch_record.get("review_by_source") or {}
    untranslated_sources: set[str] = {str(s) for s in (batch_record.get("untranslated_sources") or ())}

    raw_items = list(batch_record.get("collected_items") or ())
    raw_items.sort(
        key=lambda it: (
            int(getattr(it, "page", 0) if not isinstance(it, Mapping) else (it.get("page") or 0)),
            int(getattr(it, "para_index", 0) if not isinstance(it, Mapping) else (it.get("para_index") or 0)),
            int(getattr(it, "seq", 0) if not isinstance(it, Mapping) else (it.get("seq") or 0)),
        )
    )

    used_indices_by_page: dict[int, set[int]] = {}
    serialized_items: list[dict[str, Any]] = []
    items_by_page: dict[int, list[dict[str, Any]]] = {}

    for raw in raw_items:
        is_map = isinstance(raw, Mapping)
        page = int(raw.get("page") or 0) if is_map else int(getattr(raw, "page", 0) or 0)
        if page <= 0:
            continue
        raw_para_index = int(raw.get("para_index") or 0) if is_map else int(getattr(raw, "para_index", 0) or 0)
        used = used_indices_by_page.setdefault(page, set())
        para_index = max(0, raw_para_index)
        while para_index in used:
            para_index += 1
        used.add(para_index)

        raw_pages = (raw.get("pages") if is_map else getattr(raw, "pages", None)) or [page]
        pages_list = [int(p) for p in raw_pages if int(p) > 0]
        if page not in pages_list:
            pages_list = [page, *pages_list]

        babeldoc_source = str(raw.get("text") or raw.get("babeldoc_source") or "") if is_map else str(getattr(raw, "text", "") or "")
        if not babeldoc_source:
            continue
        fallback_source = str(raw.get("fallback_input") or raw.get("fallback_source") or "") if is_map else str(getattr(raw, "fallback_input", "") or "")
        seq = int(raw.get("seq") or 0) if is_map else int(getattr(raw, "seq", 0) or 0)
        batch_kind = str(raw.get("batch_kind") or "page") if is_map else str(getattr(raw, "batch_kind", "page") or "page")
        layout_label = str(raw.get("layout_label") or "") if is_map else str(getattr(raw, "layout_label", "") or "")
        local_title = str(raw.get("local_title") or "") if is_map else str(getattr(raw, "local_title", "") or "")
        raw_inputs = (raw.get("batch_inputs") if is_map else getattr(raw, "batch_inputs", None)) or []
        batch_inputs = [str(x) for x in raw_inputs]
        batch_pos = int(raw.get("batch_pos") or 0) if is_map else int(getattr(raw, "batch_pos", 0) or 0)

        # 译文定稿来源：优先 CoreFlow 译文，其次排版期 fallback 真实译文，最后退回原文。
        used_fallback = False
        if babeldoc_source in answers:
            styled_translation = str(answers[babeldoc_source])
        elif babeldoc_source in fallback_answers:
            styled_translation = str(fallback_answers[babeldoc_source])
            used_fallback = True
        elif fallback_source and fallback_source in fallback_answers:
            styled_translation = str(fallback_answers[fallback_source])
            used_fallback = True
        else:
            styled_translation = babeldoc_source

        plain_source = strip_babeldoc_styles(babeldoc_source)
        plain_translation = strip_babeldoc_styles(styled_translation)
        protected_tokens = extract_formula_tokens(babeldoc_source)
        style_ids = extract_style_ids(babeldoc_source)

        # 严格遵守「只放需要复核的」：仅 CoreFlow 标复核、未译或兜底回退段落置 review=True。
        reasons = [str(r).strip() for r in (review_by_source.get(babeldoc_source) or ()) if str(r).strip()]
        if babeldoc_source in untranslated_sources and not reasons:
            if used_fallback and plain_translation.strip() != plain_source.strip():
                reasons.append("统一核心未通过复查，排版时由直接模型补译")
            else:
                reasons.append("未获得译文，保留原文")
        elif used_fallback and not reasons:
            reasons.append("排版时与取段未对齐，由直接模型补译")

        review = bool(reasons)
        review_reason = "；".join(reasons)
        row_id = f"B{para_index:04d}"
        row_key = f"p{page}:{row_id}"

        entry: dict[str, Any] = {
            "row_key": row_key,
            "row_id": row_id,
            "seq": seq,
            "page": page,
            "pages": pages_list,
            "para_index": para_index,
            "batch_kind": batch_kind,
            "layout_label": layout_label,
            "local_title": local_title,
            "batch_inputs": batch_inputs,
            "batch_pos": batch_pos,
            "babeldoc_source": babeldoc_source,
            "fallback_source": fallback_source,
            "plain_source": plain_source,
            "styled_translation": styled_translation,
            "plain_translation": plain_translation,
            "protected_tokens": protected_tokens,
            "style_ids": style_ids,
            "has_inline_styles": bool(style_ids),
            "review": review,
            "review_reason": review_reason,
            "kept": (not plain_translation.strip()) or (plain_translation.strip() == plain_source.strip()),
        }
        serialized_items.append(entry)
        items_by_page.setdefault(page, []).append(entry)

    payload: dict[str, Any] = {
        "schema_version": BATCH_SCHEMA_VERSION,
        "batch_id": batch_id,
        "batch_pages": batch_pages,
        "lang_in": str(batch_record.get("lang_in") or "en"),
        "lang_out": str(batch_record.get("lang_out") or "zh"),
        "font_family": str(batch_record.get("font_family") or ""),
        "babeldoc_version": str(batch_record.get("babeldoc_version") or ""),
        "url_gaps_enabled": bool(batch_record.get("url_gaps_enabled", True)),
        "items": serialized_items,
        "fallback_answers": {str(k): str(v) for k, v in fallback_answers.items()},
    }
    return payload, items_by_page


def load_babeldoc_batch(
    task_id: str,
    batch_relpath: str,
    *,
    expected_sha256: str = "",
) -> dict[str, Any] | None:
    """读取并校验持久化在 ``pdf_pages/<file_key>/babeldoc_batches/`` 下的批次 JSON。"""
    if not batch_relpath:
        return None
    try:
        base = task_dir(task_id).resolve()
    except ValueError:
        return None
    target = (base / batch_relpath).resolve()
    if base not in target.parents:
        logger.warning(f"[复核译文] 拒绝读取台账目录外的 BabelDOC 批次文件：{batch_relpath}")
        return None
    if not target.is_file():
        return None
    if expected_sha256:
        try:
            actual = sha256_of(target)
        except OSError as exc:
            logger.warning(f"[复核译文] 校验 BabelDOC 批次摘要失败：{exc!r}")
            return None
        if actual != expected_sha256:
            logger.warning(f"[复核译文] BabelDOC 批次摘要不匹配：{batch_relpath}")
            return None
    data = read_json(target)
    if data is None or not isinstance(data.get("items"), list):
        return None
    return data


# ── 两档窗口选择与有效译文计算 ──────────────────────────────────────────


def compute_tier1_window(batch_pages: Sequence[int], dirty_pages: Collection[int]) -> list[int]:
    """计算 Tier 1 最小无失配窗口：每个脏页纳入其在原批次 ``B`` 中的直接左邻与右邻。

    数学性质：任意脏页 ``p`` 在窗口 ``W`` 中的左右邻居与原批次 ``B`` 完全一致，
    因此 BabelDOC ``rebuild_cross_page_inputs`` 合并的 ``PageFontMaps`` 与原批次逐字节等价。
    短批次（<= 4 页）或窗口覆盖 >= 70% 时直接返回全批次 ``B``。
    """
    ordered = sorted({int(p) for p in batch_pages if int(p) > 0})
    if len(ordered) <= 4:
        return ordered
    dirty = {int(p) for p in dirty_pages}
    index_by_page = {p: idx for idx, p in enumerate(ordered)}
    window: set[int] = set()
    for p in dirty:
        idx = index_by_page.get(p)
        if idx is None:
            continue
        window.add(ordered[idx])
        if idx > 0:
            window.add(ordered[idx - 1])
        if idx + 1 < len(ordered):
            window.add(ordered[idx + 1])
    if not window or len(window) >= 0.7 * len(ordered):
        return ordered
    return sorted(window)


def build_effective_answers(
    batch_data: Mapping[str, Any],
    effective_edits: Mapping[str, str],
) -> dict[str, str]:
    """按已生效编辑计算批内每条实例的最终无模型查表译文，并在启动子进程前复验全部编辑。"""
    answers: dict[str, str] = {}
    for item in batch_data.get("items") or ():
        if not isinstance(item, Mapping):
            continue
        row_key = str(item.get("row_key") or "")
        if not row_key:
            continue
        babeldoc_source = str(item.get("babeldoc_source") or "")
        styled_translation = str(item.get("styled_translation") or "")
        page_num = int(item.get("page") or 0)
        edit = effective_edits.get(row_key)
        if edit is None or edit == CONFIRMED:
            answers[row_key] = styled_translation
            continue
        if edit == KEEP_SOURCE:
            answers[row_key] = babeldoc_source
            continue
        error = validate_babeldoc_edit(babeldoc_source, str(edit))
        if error:
            raise RewriteError(f"第 {page_num} 页：{error}")
        answers[row_key] = reapply_babeldoc_styles(styled_translation, str(edit))
    return answers


# ── 分级 check_pages 写回闸门 ──────────────────────────────────────────


def evaluate_rewrite_verdict(
    page_number: int,
    verdict: Any,
    *,
    initial_check_reasons: Collection[str] = (),
) -> list[dict[str, Any]]:
    """按 PR 4 分级豁免策略评估重排单页的 ``PageVerdict``。

    - 命中硬拦截原因（缺页 / 残留标记 / 新增图或框线丢失）立即抛 ``RewriteError``；
    - 命中手动编辑豁免原因（数字 / 漏翻 / 偏少 / 异语种）静默放行；
    - 命中版式软警告原因（上下标压平 / 缩字 / 重叠 / 表格线 / 列表 / 短行 / 孤立横线）放行并返回警告。
    """
    reasons = [str(r) for r in (getattr(verdict, "reasons", None) or ())]
    if not reasons:
        return []
    baseline = {str(r) for r in initial_check_reasons}
    hard_reasons: list[str] = []
    warnings: list[dict[str, Any]] = []

    for reason in reasons:
        if reason in _ALWAYS_HARD_BLOCK_REASONS:
            hard_reasons.append(reason)
            continue
        if reason in _NEW_ONLY_HARD_BLOCK_REASONS and reason not in baseline:
            hard_reasons.append(reason)
            continue
        if reason in _MANUAL_EXEMPT_REASONS:
            continue
        soft = _SOFT_WARNING_TEMPLATES.get(reason)
        if soft is not None:
            kind, template = soft
            warnings.append({
                "kind": kind,
                "page": int(page_number),
                "message": template.format(page=int(page_number)),
            })

    if hard_reasons:
        raise RewriteError(
            f"第 {page_number} 页重新排版后检测到异常（{'、'.join(hard_reasons)}），"
            "为保护文件安全已取消更新，原 PDF 未改动。"
        )
    return warnings


# ── 前置校验与无模型写回主渲染器 ────────────────────────────────────────


def validate_babeldoc_preflight(
    task_id: str,
    replay_file: Mapping[str, Any],
    dirty_pages: Sequence[int],
    *,
    file_name: str,
    is_mixed_task: bool,
) -> None:
    """写回前置快速检查（<10ms）：验证段落重排组件在位与批次元数据完整性。"""
    from core.formats.pdf.babeldoc_component import component_paths

    if component_paths() is None:
        raise RewriteError(
            BABELDOC_MISSING_MIXED_REWRITE_REASON if is_mixed_task else BABELDOC_MISSING_READONLY_REASON
        )
    replay_pages = replay_file.get("pages") or {}
    batches_index = replay_file.get("babeldoc_batches") or {}
    checked_batches: set[str] = set()
    for page_number in dirty_pages:
        page_meta = replay_pages.get(str(page_number))
        if not isinstance(page_meta, Mapping):
            raise RewriteError(f"「{file_name}」第 {page_number} 页缺少写回记录，无法写回。请重新翻译。")
        batch_id = str(page_meta.get("batch_id") or "")
        batch_ref = batches_index.get(batch_id) if isinstance(batches_index, Mapping) else None
        if not batch_id or not isinstance(batch_ref, Mapping):
            raise RewriteError(f"「{file_name}」第 {page_number} 页缺少段落重排批次记录，无法写回。请重新翻译。")
        if batch_id in checked_batches:
            continue
        batch_data = load_babeldoc_batch(
            task_id,
            str(batch_ref.get("relpath") or ""),
            expected_sha256=str(batch_ref.get("sha256") or ""),
        )
        if batch_data is None:
            raise RewriteError(
                f"「{file_name}」第 {page_number} 页的段落重排记录已缺失或损坏，无法写回。请重新翻译。"
            )
        checked_batches.add(batch_id)


def _installed_babeldoc_version() -> str:
    try:
        from core.formats.pdf.babeldoc_component_install import installed_info

        return str(installed_info().get("babeldoc") or "")
    except Exception as exc:  # noqa: BLE001 - 读不到版本号不阻断正常错误回报
        logger.debug(f"[复核译文] 读取已安装 BabelDOC 版本失败：{exc!r}")
        return ""


def _extract_single_page(source_pdf: Path, target_pdf: Path, page_number: int) -> None:
    from core.formats.pdf.pdf_vector.common import fitz

    with fitz.open(source_pdf) as doc:
        if page_number < 1 or page_number > len(doc):
            raise RewriteError(f"段落重排输出 PDF 缺少第 {page_number} 页，为保护文件安全已取消更新，原 PDF 未改动。")
        single = fitz.open()
        try:
            single.insert_pdf(doc, from_page=page_number - 1, to_page=page_number - 1)
            target_pdf.parent.mkdir(parents=True, exist_ok=True)
            single.save(target_pdf)
        finally:
            single.close()


def _format_babeldoc_failure(result_error: str, batch_data: Mapping[str, Any]) -> str:
    old_ver = str(batch_data.get("babeldoc_version") or "").strip()
    new_ver = _installed_babeldoc_version().strip()
    lower = str(result_error or "").lower()
    is_lookup_miss = any(
        token in lower for token in ("strict_lookup_miss", "ambiguous_lookup", "unexpected_")
    )
    if is_lookup_miss and old_ver and new_ver and old_ver != new_ver:
        return (
            f"「段落重排组件」已从 {old_ver} 升级到 {new_ver}，段落拆分与原任务不一致，"
            "无法无模型写回（原输出文件未改动）。请重新翻译该文件。"
        )
    if is_lookup_miss:
        return "段落重排写回时段落未能与原任务对齐，为保护译文安全已中止（原输出文件未改动）。请重新翻译该文件。"
    detail = str(result_error or "").strip()
    if detail:
        return f"段落重排写回失败（{detail}），原输出文件未改动。"
    return "段落重排写回失败，原输出文件未改动。"


def _collect_babeldoc_row_updates(
    *,
    page_number: int,
    batch_items: Sequence[Mapping[str, Any]],
    rows_by_key: Mapping[str, Mapping[str, Any]],
    pending_edits: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    updates: dict[str, dict[str, Any]] = {}
    for item in batch_items:
        if int(item.get("page") or 0) != page_number:
            continue
        row_key = str(item.get("row_key") or "")
        if row_key not in pending_edits:
            continue
        pending_val = pending_edits[row_key]
        orig_row = rows_by_key.get(row_key) or {}
        plain_source = str(item.get("plain_source") or orig_row.get("source") or "")
        if pending_val == KEEP_SOURCE or (
            pending_val != CONFIRMED and str(pending_val).strip() == plain_source.strip()
        ):
            updates[row_key] = {
                "failed_write": False,
                "skip_reason": "",
                "kept": True,
                "preserve_flagged": True,
            }
        elif pending_val == orig_row.get("translation"):
            updates[row_key] = {
                "failed_write": False,
                "skip_reason": "",
                "review": bool(item.get("review", False)),
                "kept": bool(item.get("kept", False)),
                "reason": str(item.get("review_reason") or ""),
                "issue": orig_row.get("issue") if item.get("review") else None,
            }
        elif pending_val == CONFIRMED:
            updates[row_key] = {
                "failed_write": False,
                "skip_reason": "",
                "kept": bool(orig_row.get("kept", False)),
                "preserve_flagged": True,
            }
        else:
            updates[row_key] = {
                "failed_write": False,
                "skip_reason": "",
                "kept": False,
                "preserve_flagged": True,
            }
    return updates


def _run_babeldoc_window_attempt(
    *,
    source_path: Path,
    batch_work: Path,
    batch_data: Mapping[str, Any],
    answers_by_row_key: Mapping[str, str],
    dirty_set: set[int],
    batch_pages: list[int],
    target_lang: str,
    stop_requested: Any,
    pages_to_run: list[int],
    label: str,
) -> Any:
    from core.formats.pdf.babeldoc_component import translate_pdf

    lookup = StrictAnswerLookup(
        items=list(batch_data.get("items") or ()),
        answers_by_row_key=answers_by_row_key,
        dirty_pages=dirty_set,
        window_pages=pages_to_run,
        batch_pages=batch_pages,
        fallback_answers=batch_data.get("fallback_answers") or {},
    )
    return translate_pdf(
        source_path,
        batch_work / label,
        pages=pages_to_run,
        lang_in=str(batch_data.get("lang_in") or "en"),
        lang_out=str(batch_data.get("lang_out") or target_lang),
        translate=lookup,
        workers=1,
        plain_only=True,
        strict_abort_on_error=True,
        font_family=str(batch_data.get("font_family") or ""),
        should_stop=stop_requested,
        url_gaps=bool(batch_data.get("url_gaps_enabled", True)),
    )


def render_babeldoc_pages(ctx: PageRenderContext) -> dict[int, RenderedPage]:
    """无模型重渲染单文件内所有脏 ``babeldoc`` 页（Tier 1 窗口 → 必要时 Tier 2 原批次 → 严格硬熔断）。"""
    from core.formats.pdf.babeldoc_component import component_paths
    from core.formats.pdf.pdf_babeldoc_check import check_pages
    from core.formats.pdf.pdf_route_pick import _remove_stray_rules
    from core.formats.pdf.review_edit.pdf_rewrite import RenderedPage

    if ctx.stop_requested is not None and ctx.stop_requested():
        raise RewriteError("写回已取消，输出文件没有改动。")

    replay_pages = ctx.replay_file.get("pages") or {}
    all_routes = {str(meta.get("route") or "") for meta in replay_pages.values() if isinstance(meta, Mapping)}
    is_mixed = any(r and r != ROUTE_BABELDOC for r in all_routes)
    if component_paths() is None:
        raise RewriteError(
            BABELDOC_MISSING_MIXED_REWRITE_REASON if is_mixed else BABELDOC_MISSING_READONLY_REASON
        )

    source_path = Path(str(ctx.replay_file.get("source_path") or ctx.ledger_file.get("path") or ""))
    batches_index = ctx.replay_file.get("babeldoc_batches") or {}
    target_lang = str(ctx.replay.get("target_lang") or "zh")

    # 按 batch_id 分组：同批次的多个脏页合并为单次子进程调用，仅付 1 次 ONNX 冷启动开销
    pages_by_batch: dict[str, list[int]] = {}
    for pnum in ctx.dirty_pages:
        page_meta = replay_pages.get(str(pnum)) or {}
        batch_id = str(page_meta.get("batch_id") or "")
        if not batch_id:
            raise RewriteError(f"第 {pnum} 页缺少段落重排批次记录，无法写回。请重新翻译。")
        pages_by_batch.setdefault(batch_id, []).append(int(pnum))

    rendered: dict[int, RenderedPage] = {}

    for batch_id, dirty_in_batch in pages_by_batch.items():
        if ctx.stop_requested is not None and ctx.stop_requested():
            raise RewriteError("写回已取消，输出文件没有改动。")

        batch_ref = batches_index.get(batch_id) if isinstance(batches_index, Mapping) else None
        if not isinstance(batch_ref, Mapping):
            raise RewriteError(f"缺少段落重排批次「{batch_id}」的持久化记录，无法写回。请重新翻译。")
        batch_data = load_babeldoc_batch(
            ctx.task_id,
            str(batch_ref.get("relpath") or ""),
            expected_sha256=str(batch_ref.get("sha256") or ""),
        )
        if batch_data is None:
            raise RewriteError(f"段落重排批次「{batch_id}」记录已缺失或损坏，无法写回。请重新翻译。")

        answers_by_row_key = build_effective_answers(batch_data, ctx.effective_edits)
        batch_pages = sorted({int(p) for p in (batch_data.get("batch_pages") or ()) if int(p) > 0})
        if not batch_pages:
            batch_pages = sorted(dirty_in_batch)
        dirty_set = set(dirty_in_batch)
        tier1_pages = compute_tier1_window(batch_pages, dirty_set)
        batch_work = ctx.work_dir / f"babeldoc_batch_{batch_id}"
        batch_work.mkdir(parents=True, exist_ok=True)

        result = _run_babeldoc_window_attempt(
            source_path=source_path,
            batch_work=batch_work,
            batch_data=batch_data,
            answers_by_row_key=answers_by_row_key,
            dirty_set=dirty_set,
            batch_pages=batch_pages,
            target_lang=target_lang,
            stop_requested=ctx.stop_requested,
            pages_to_run=tier1_pages,
            label="tier1",
        )
        if not result.ok:
            if result.stopped:
                raise RewriteError("写回已取消，输出文件没有改动。")
            if tier1_pages != batch_pages:
                logger.info(
                    f"[复核译文] BabelDOC 批次 {batch_id} Tier 1 窗口 {tier1_pages} 未通过"
                    f"（{result.error}），自动切入 Tier 2 原批次 {batch_pages} 无模型重试。"
                )
                result = _run_babeldoc_window_attempt(
                    source_path=source_path,
                    batch_work=batch_work,
                    batch_data=batch_data,
                    answers_by_row_key=answers_by_row_key,
                    dirty_set=dirty_set,
                    batch_pages=batch_pages,
                    target_lang=target_lang,
                    stop_requested=ctx.stop_requested,
                    pages_to_run=batch_pages,
                    label="tier2",
                )
                if not result.ok:
                    if result.stopped:
                        raise RewriteError("写回已取消，输出文件没有改动。")
                    raise RewriteError(_format_babeldoc_failure(result.error, batch_data))
            else:
                raise RewriteError(_format_babeldoc_failure(result.error, batch_data))

        output_pdf = Path(str(result.output_pdf or ""))
        if not output_pdf.is_file():
            raise RewriteError("段落重排写回没有生成输出 PDF，原输出文件未改动。")

        batch_items = list(batch_data.get("items") or ())
        for pnum in sorted(dirty_in_batch):
            if ctx.stop_requested is not None and ctx.stop_requested():
                raise RewriteError("写回已取消，输出文件没有改动。")
            page_meta = replay_pages[str(pnum)]
            single_pdf = batch_work / f"page_{pnum:04d}.pdf"
            # 仅提取脏页，邻居上下文页（W \ D）直接丢弃不进入输出 PDF
            _extract_single_page(output_pdf, single_pdf, pnum)

            stray_already_cleaned = False
            if page_meta.get("remove_stray_rules"):
                try:
                    _remove_stray_rules(source_path, pnum, single_pdf)
                    stray_already_cleaned = True
                except Exception as exc:  # noqa: BLE001 - 清理孤立横线失败不覆盖原输出前记日志
                    logger.warning(f"[复核译文] 第 {pnum} 页重放 _remove_stray_rules 失败：{exc!r}")

            verdict = check_pages(
                source_path,
                single_pdf,
                [pnum],
                target_lang=str(batch_data.get("lang_out") or target_lang),
                output_pages={pnum: 1},
            )[pnum]

            if REASON_RULES in verdict.reasons and not stray_already_cleaned:
                try:
                    _remove_stray_rules(source_path, pnum, single_pdf)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[复核译文] 第 {pnum} 页自动清理孤立横线失败：{exc!r}")

            page_warnings = evaluate_rewrite_verdict(
                pnum,
                verdict,
                initial_check_reasons=page_meta.get("initial_check_reasons") or (),
            )

            row_updates = _collect_babeldoc_row_updates(
                page_number=pnum,
                batch_items=batch_items,
                rows_by_key=ctx.rows_by_key,
                pending_edits=ctx.pending_edits,
            )
            rendered[pnum] = RenderedPage(
                page_number=pnum,
                route=ROUTE_BABELDOC,
                output_page_index=int(page_meta["output_page_index"]),
                rendered_pdf=single_pdf,
                warnings=page_warnings,
                row_updates=row_updates,
                page_stats={"route": ROUTE_BABELDOC},
                process_artifact_path=str(page_meta.get("babeldoc_pdf_path") or ""),
                process_artifact_field="babeldoc_pdf_path",
            )

    return rendered
